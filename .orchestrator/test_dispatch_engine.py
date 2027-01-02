from __future__ import annotations

import collections
import contextlib
import copy
import ctypes
import errno
import functools
import gc
import itertools
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from collections.abc import Iterable, Mapping
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from unittest import mock
from urllib.parse import parse_qs

THIS_DIR = Path(__file__).resolve().parent
ROOT_DIR = THIS_DIR.parent
SCRIPTS_DIR = ROOT_DIR / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import adapters.base
import common
import dispatch_engine
import dispatch_policy
import github_bus
import multi_repo_registry
import runtime_state
import supervisor
import supervisor_watchdog
import task_archive
import task_reality
import worker_failure_policy
import worker_lifecycle
import worker_workspace
import worktree_cleanliness


class RunningAssignmentPredicateTests(unittest.TestCase):
    """Running eligibility stays strict; a finished handoff is proven elsewhere."""

    CONFIG: dict[str, Any] = {"agents": {"claude": {"display_name": "Claude"}, "codex": {"display_name": "Codex"}}}

    def _matches(self, agent: str, **task: Any) -> bool:
        record = {"id": "T-1", "owner": "Claude", "reviewer": "Codex", **task}
        worker = {"task_id": "T-1", "agent_id": agent, "logical_agent_id": agent}
        return dispatch_engine.worker_matches_current_assignment(self.CONFIG, worker, {"T-1": record})

    def test_blocked_is_never_running_eligible_for_either_role(self) -> None:
        self.assertFalse(self._matches("claude", status="blocked", waiting_for="Claude"))
        self.assertFalse(self._matches("codex", status="blocked", waiting_for="Codex"))

    def test_other_statuses_keep_their_role_binding(self) -> None:
        self.assertTrue(self._matches("claude", status="in_progress"))
        self.assertTrue(self._matches("claude", status="review_approved"))
        self.assertTrue(self._matches("codex", status="review"))
        self.assertFalse(self._matches("codex", status="in_progress"))
        self.assertFalse(self._matches("claude", status="review"))
        self.assertFalse(self._matches("claude", status="done"))


class PausedOwnerFailoverPreferenceTests(unittest.TestCase):
    """Check native candidate ranking and independence without an automatic reassignment."""

    PREFERENCE = {
        "enabled": True,
        "preferred_providers": ["antigravity"],
        "task_classes": ["implementation", "remediation", "documentation"],
    }

    def setUp(self) -> None:
        self.tmpdir = tempfile.TemporaryDirectory()
        self.root = Path(self.tmpdir.name)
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
            "ready_dispatcher": {
                "review_statuses": ["review"],
                "finalize_statuses": ["review_approved"],
                "owned_statuses": ["in_progress", "todo"],
                "active_worker_statuses": ["running"],
            },
            "providers": {
                "claude": {"delivery_mode": "claude_cli"},
                "codex": {
                    "delivery_mode": "codex",
                    "codex": {"codex_home": str(self.root / "codex-home")},
                },
                "codex_lupin": {
                    "delivery_mode": "codex",
                    "codex": {"codex_home": str(self.root / "codex-home")},
                },
                # An agy lane whose provider key is not spelled "antigravity".
                # Only the configured delivery mode says what runs the work.
                "agy_pool_b": {"delivery_mode": "antigravity"},
            },
            "agents": {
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
                "codex2": {
                    "display_name": "Codex2",
                    "provider": "codex_lupin",
                    "adapter": "codex",
                    "account_pool": "codex_lupin",
                },
                "agy_b": {
                    "display_name": "AgyB",
                    "provider": "agy_pool_b",
                    "adapter": "antigravity",
                    "account_pool": "agy_b_pool",
                },
                "agy_b_slot_1": {
                    "display_name": "agy_b_slot_1",
                    "provider": "agy_pool_b",
                    "adapter": "antigravity",
                    "account_pool": "agy_b_pool",
                    "dispatch_slot_for_pool": "agy_b_pool",
                },
            },
            "account_pools": {
                "claude_main": {"enabled": True, "max_concurrent": 1},
                "codex_bjoe": {"enabled": True, "max_concurrent": 1},
                "codex_lupin": {"enabled": True, "max_concurrent": 1},
                "agy_b_pool": {"enabled": True, "max_concurrent": 1},
            },
        }
        if preference == "default":
            preference = dict(self.PREFERENCE)
        if preference is not None:
            config["ready_dispatcher"]["owner_provider_preference"] = preference
        return config

    @staticmethod
    def _paused_codex_state() -> dict[str, Any]:
        return {
            "workers": {},
            "queue": {"events": {}},
            "provider_guardrails": {
                "dispatch_pauses": {
                    "codex": {
                        "provider": "codex",
                        "blocked_until": "2099-01-01T00:00:00Z",
                        "reason": "Codex usage limit reached",
                    }
                }
            },
        }

    @staticmethod
    def _owned_task(**overrides: Any) -> dict[str, Any]:
        """Owned implementation work whose owner is still a live choice.

        This used to be `review_approved`, which is the one owner state the
        preference must never touch: that status pins an exact reviewed head
        and closeout from it is read-only, so "which lane should implement
        this" is already answered. The preference is about work that is still
        to be written, so the fixture states work that is still to be written.
        """
        task = {
            "id": "T-1",
            "status": "in_progress",
            "owner": "Codex",
            "reviewer": "Claude",
            "task_class": "implementation",
        }
        task.update(overrides)
        return {"tasks": [task]}

    def _candidate(self, config: dict[str, Any], state: dict[str, Any], status: dict[str, Any]) -> str | None:
        """Exercise the advisory ranking with a Supervisor-supplied list, without mutating the board."""
        task, = status["tasks"]
        role = "reviewer" if task["status"] == "review" else "owner"
        ordered = [supervisor.display_name_for(config, lane) for lane in supervisor.dispatch_loop_agent_ids(config)]
        return supervisor.first_viable_agent(
            config, ordered, {task["reviewer"], task["owner"]}, state=state,
            role=role, task=task, status=status,
        )

    def test_candidate_order_without_the_preference_puts_codex_first(self) -> None:
        """Baseline: the dispatch loop ranks the agy lane last by provider name."""
        self.assertEqual(
            supervisor.dispatch_loop_agent_ids(self._config()),
            ["claude", "codex", "codex2", "agy_b"],
        )
        candidate = self._candidate(
            self._config(preference=None), self._paused_codex_state(), self._owned_task()
        )
        self.assertEqual(candidate, "Codex2")

    def test_paused_owner_candidate_prefers_configured_provider(self) -> None:
        status = self._owned_task()
        candidate = self._candidate(self._config(), self._paused_codex_state(), status)
        self.assertIsNotNone(candidate)
        self.assertEqual(candidate, "AgyB")
        self.assertEqual(status["tasks"][0]["reviewer"], "Claude")

    def test_saturated_preferred_lane_falls_back_to_the_existing_order(self) -> None:
        """Its one slot is running, so preferring it would only queue the task."""
        state = self._paused_codex_state()
        state["workers"]["run-1"] = {
            "status": "running",
            "agent_id": "agy_b_slot_1",
            "logical_agent_id": "agy_b",
            "quota_group": "agy_b_pool",
            "task_id": "T-OTHER",
            "request_snapshot": {"reason": "owned_ready_dispatch"},
        }
        candidate = self._candidate(self._config(), state, self._owned_task())
        self.assertEqual(candidate, "Codex2")

    def test_pending_delivery_on_the_shared_pool_also_saturates_the_lane(self) -> None:
        """A queued-but-undelivered event holds the pool's only slot too.

        Nothing is running, so the preference's old per-agent load reads zero
        and the active-only quota guard lets the lane through -- yet the one
        slot this account owns is already spoken for.
        """
        queue_path = self.root / "event_queue.jsonl"
        queue_path.write_text(
            json.dumps(
                {
                    "event_id": "evt-1",
                    "target_agent": "AgyB",
                    "target_display_name": "AgyB",
                    "provider": "agy_pool_b",
                    "reason": "owned_ready_dispatch",
                    "message": "queued but not delivered",
                }
            )
            + "\n",
            encoding="utf-8",
        )
        status = self._owned_task()
        candidate = self._candidate(self._config(), self._paused_codex_state(), status)
        self.assertEqual(candidate, "Codex2")

    def test_frozen_closeout_states_keep_the_existing_candidate_order(self) -> None:
        """The preferred lane is free and the class is eligible; it still loses.

        A `review_approved` head, a recorded `approved_head`, or a task already
        on a merge route is owned by whoever wrote the reviewed commit. Failing
        an unavailable owner over is a control-plane repair either way, but it
        must land wherever the pre-preference order put it, not on the lane the
        implementation policy would rather use.
        """
        for label, overrides in (
            ("review_approved", {"status": "review_approved"}),
            ("approved_head", {"approved_head": "a" * 40}),
            ("merge_route", {"merge_route": {"route": "queued", "head": "a" * 40}}),
        ):
            with self.subTest(label=label):
                status = self._owned_task(id=f"T-{label}", **overrides)
                with_preference = self._candidate(self._config(), self._paused_codex_state(), status)
                without_preference = self._candidate(
                    self._config(preference=None), self._paused_codex_state(), status
                )
                self.assertEqual(
                    with_preference,
                    without_preference,
                )
                self.assertEqual(with_preference, "Codex2")

    def test_deployment_task_classes_keep_the_existing_order(self) -> None:
        candidate = self._candidate(
            self._config(),
            self._paused_codex_state(),
            self._owned_task(id="T-3", task_class="runtime_release"),
        )
        self.assertEqual(candidate, "Codex2")

    def _git(self, *args: str) -> str:
        return subprocess.run(
            ["git", "-c", "commit.gpgsign=false", *args],
            cwd=self.root, check=True, capture_output=True, text=True,
        ).stdout.strip()

    def _submitted_review(self, *authors: str, submitted_by: str = "Claude", **overrides: Any) -> dict[str, Any]:
        """A review over a real synthetic range, with the provenance `submit_review` records.

        The config's status root is this checkout, so the registry's own
        `pantheon` repository is the repository the range is written to: each
        of `authors` commits on the task branch, then `submitted_by` merges an
        advanced `dev` back in as the finalizer's base advance.
        """
        if not (self.root / ".git").exists():
            self._git("init", "-q", "-b", "dev")
            self._git("config", "user.email", "worker@pantheon.local")
            self._git("config", "user.name", "Worker")
            self._git("commit", "-q", "--allow-empty", "-m", "bootstrap")
        self._git("checkout", "-q", "-B", "task/T-2", "dev")
        for index, author in enumerate(authors):
            reviewer = "Claude" if author != "Claude" else "Codex2"
            self._git(
                "commit", "-q", "--allow-empty", "-m",
                f"T-2: change {index}\n\nLLM-Agent: {author}\nTask-ID: T-2\nReviewer: {reviewer}\n",
            )
        self._git("checkout", "-q", "dev")
        self._git("commit", "-q", "--allow-empty", "-m", "OTHER-1: unrelated dev work")
        self._git("update-ref", "refs/remotes/origin/dev", "dev")
        self._git("checkout", "-q", "task/T-2")
        self._git("merge", "--no-ff", "-q", "-m", f"Merge dev into task/T-2\n\nLLM-Agent: {submitted_by}\n", "dev")
        head = self._git("rev-parse", "HEAD")
        task = {
            "id": "T-2",
            "status": "review",
            "owner": "Claude",
            "reviewer": "Codex",
            "task_class": "implementation",
            "review_submission": {
                "pr_number": 12,
                "branch": "task/T-2",
                "base_branch": "dev",
                "remote_sha": head,
                "source_head": head,
                "source_base": self._git("rev-parse", "dev"),
                "source_authors": list(authors),
                "submitted_by": submitted_by,
            },
        }
        task.update(overrides)
        return {"tasks": [task]}

    @staticmethod
    def _busy_codex_state() -> dict[str, Any]:
        return {
            "workers": {
                "run-other": {
                    "status": "running",
                    "agent_id": "codex",
                    "logical_agent_id": "codex",
                    "quota_group": "codex_bjoe",
                    "task_id": "T-OTHER",
                    "request_snapshot": {"reason": "review_ready_dispatch"},
                }
            },
            "queue": {"events": {}},
        }

    def test_temporary_pool_occupancy_preserves_both_assigned_roles(self) -> None:
        config = self._config()
        state = self._busy_codex_state()
        self.assertEqual(
            supervisor.agent_auto_dispatch_block_reason(config, state, "codex"),
            "quota group codex_bjoe already has 1/1 active worker(s)",
        )
        for status in (
            self._owned_task(),
            self._owned_task(status="review_approved"),
            self._submitted_review("Claude"),
        ):
            with self.subTest(status=status["tasks"][0]["status"]):
                before = copy.deepcopy(status)
                self._candidate(config, state, status)
                self.assertEqual(status, before)

    def test_busy_reviewer_candidate_excludes_the_author(self) -> None:
        for label, authors, overrides in (
            ("source_author", ("Claude", "Codex"), {}),
            ("submitter", ("Claude",), {"submitted_by": "Codex"}),
            ("owner_pool", ("Codex",), {"owner": "Codex"}),
        ):
            with self.subTest(label=label):
                candidate = self._candidate(
                    self._config(), self._busy_codex_state(),
                    self._submitted_review(*authors, **overrides),
                )
                self.assertEqual(candidate, "Codex2")

    def _review_tick(
        self, config: dict[str, Any], state: dict[str, Any], status: dict[str, Any],
        *, ci: str = "success",
    ) -> list[dict[str, Any]]:
        """Run the real dispatcher; fake only board I/O and remote reads."""
        queued: list[dict[str, Any]] = []
        head = status["tasks"][0]["review_submission"]["remote_sha"]
        with contextlib.ExitStack() as stack:
            enter = stack.enter_context
            for name, value in (
                ("repair_open_task_metadata", False),
                ("repair_unsubmitted_review_tasks", False),
                ("release_dead_helper_claims", (False, True)),
                ("reassign_tasks_after_review_churn", False),
                ("normalize_task_assignment_integrity", False),
                ("normalize_mainline_task_assignment", False),
            ):
                enter(mock.patch.object(supervisor, name, return_value=value))
            enter(mock.patch.object(supervisor, "load_status", return_value=status))
            enter(mock.patch.object(supervisor, "load_event_queue", return_value=[]))
            enter(mock.patch.object(supervisor, "scan_live_worker_pids_by_agent", return_value={}))
            enter(mock.patch.object(supervisor, "queue_delivery_event", side_effect=lambda _c, e: queued.append(e) or True))
            persist = enter(mock.patch.object(supervisor, "persist_task_reassignment", return_value=True))
            enter(mock.patch.object(supervisor, "write_activity_log"))
            enter(mock.patch.object(supervisor, "console_log"))
            enter(mock.patch.object(dispatch_engine, "task_reality_reconcile_is_due", return_value=False))
            enter(mock.patch.object(dispatch_engine, "_commit_advisory_status_transition", return_value=True))
            enter(mock.patch.object(supervisor.runtime_ai_status, "resolve_task_sha", return_value=head))
            enter(mock.patch.object(supervisor.runtime_ai_status, "task_pr_ci_status", return_value=("OPEN", ci)))
            supervisor.dispatch_ready_tasks(config, state, provider_report={})
            persist.assert_not_called()
        return queued

    def test_original_reviewer_dispatches_only_after_pool_release_and_green_ci(self) -> None:
        config = self._config()
        status = self._submitted_review("Claude")
        state = self._busy_codex_state()
        self.assertEqual(self._review_tick(config, state, status), [])
        self.assertEqual(status["tasks"][0]["reviewer"], "Codex")

        state["workers"].clear()
        for label, ci, overrides in (
            ("pending_ci", "pending", {}),
            ("failed_ci", "failure", {}),
            ("unknown_ci", "unknown", {}),
            ("approved_head", "success", {"approved_head": "a" * 40}),
            ("merge_route", "success", {"merge_route": {}}),
        ):
            with self.subTest(label=label):
                guarded = copy.deepcopy(status)
                guarded["tasks"][0].update(overrides)
                self.assertEqual(self._review_tick(config, copy.deepcopy(state), guarded, ci=ci), [])

        events = self._review_tick(config, state, status)
        self.assertEqual(
            [(e["task_id"], e["target_agent"], e["reason"]) for e in events],
            [("T-2", "Codex", "review_ready_dispatch")],
        )
        self.assertEqual(status["tasks"][0]["reviewer"], "Codex")

    def test_reviewer_candidate_order_is_unchanged(self) -> None:
        """The reviewer branch is not an implementation-owner decision."""
        candidate = self._candidate(self._config(), self._paused_codex_state(), self._submitted_review("Claude"))
        self.assertIsNotNone(candidate)
        self.assertEqual(candidate, "Codex2")

    def test_reviewer_candidate_excludes_every_source_pool(self) -> None:
        """Codex2 is next in order, but it wrote part of the range."""
        candidate = self._candidate(
            self._config(), self._paused_codex_state(), self._submitted_review("Claude", "Codex2")
        )
        self.assertIsNotNone(candidate)
        self.assertEqual(candidate, "AgyB")

    def test_reviewer_candidate_refuses_missing_or_unknown_source(self) -> None:
        """Without validated source evidence no replacement is independent."""
        missing = self._submitted_review("Claude")
        missing["tasks"][0].pop("review_submission")
        unknown = self._submitted_review("Codex-Root")
        stale = self._submitted_review("Claude")
        stale["tasks"][0]["review_submission"]["source_head"] = "c" * 40
        # Same real head, base and remote; Codex2 wrote part of the range, but
        # the record is rewritten to leave it out. Read from the record, Codex2
        # would be the next independent reviewer.
        rewritten = self._submitted_review("Claude", "Codex2")
        rewritten["tasks"][0]["review_submission"]["source_authors"] = ["Claude"]
        for label, status in (
            ("missing", missing),
            ("unknown", unknown),
            ("stale", stale),
            ("rewritten", rewritten),
        ):
            with self.subTest(label=label):
                for state in (self._paused_codex_state(), self._busy_codex_state()):
                    self.assertIsNone(self._candidate(self._config(), state, status))


class ReviewDispatchStateReloadTests(unittest.TestCase):
    """One dispatch tick reads the board once, not once per review task.

    Every review-eligibility check asked `resolve_task_sha` and
    `task_pr_ci_status` for a task whose record the dispatcher already held,
    and each of them reloaded and re-normalized the whole ai-status state just
    to find that record's branch and repository again. On the live board that
    is ~1.5 s per call, so a tick with twenty review tasks spent minutes there.
    The record is passed now; the origin read it guards is not cached by it.
    """

    HEADS = {"R-1": "1" * 40, "R-2": "2" * 40, "R-3": "3" * 40, "R-4": "4" * 40}

    def setUp(self) -> None:
        self.tmpdir = tempfile.TemporaryDirectory()
        self.root = Path(self.tmpdir.name)
        (self.root / "event_queue.jsonl").write_text("", encoding="utf-8")
        supervisor.runtime_ai_status.clear_ai_status_caches()
        self.addCleanup(supervisor.runtime_ai_status.clear_ai_status_caches)

    def tearDown(self) -> None:
        self.tmpdir.cleanup()

    def _config(self) -> dict[str, Any]:
        agents = {
            "claude": ("Claude", "claude", "claude_main"),
            "codex": ("Codex", "codex", "codex_bjoe"),
            "codex2": ("Codex2", "codex_lupin", "codex_lupin"),
        }
        return {
            "paths": {
                "event_queue": str(self.root / "event_queue.jsonl"),
                "status_file": str(self.root / "ai-status.json"),
                "activity_log": str(self.root / "activity.jsonl"),
            },
            "ready_dispatcher": {
                "review_statuses": ["review"],
                "finalize_statuses": ["review_approved"],
                "owned_statuses": ["in_progress", "todo"],
                "active_worker_statuses": ["running"],
                "max_dispatches_per_tick": 10,
            },
            "providers": {
                "claude": {"delivery_mode": "claude_cli"},
                "codex": {"delivery_mode": "codex", "codex": {"codex_home": str(self.root / "codex-home")}},
                "codex_lupin": {"delivery_mode": "codex", "codex": {"codex_home": str(self.root / "codex-home")}},
            },
            "agents": {
                agent_id: {
                    "display_name": display,
                    "provider": provider,
                    "adapter": "claude_cli" if provider == "claude" else "codex",
                    "account_pool": pool,
                }
                for agent_id, (display, provider, pool) in agents.items()
            },
            "account_pools": {
                pool: {"enabled": True, "max_concurrent": 1}
                for _display, _provider, pool in agents.values()
            },
        }

    def _status(self) -> dict[str, Any]:
        def review(task_id: str, owner: str, reviewer: str, **extra: Any) -> dict[str, Any]:
            task = {
                "id": task_id,
                "status": "review",
                "owner": owner,
                "reviewer": reviewer,
                "task_class": "implementation",
                "review_submission": {
                    "pr_number": int(task_id[-1]),
                    "branch": str(extra.get("branch") or f"task/{task_id}"),
                    "base_branch": "dev",
                    "remote_sha": self.HEADS[task_id],
                    "submitted_by": owner,
                },
            }
            task.update(extra)
            return task

        return {
            "tasks": [
                review("R-1", "Claude", "Codex"),
                review("R-2", "Claude", "Codex2"),
                # Reimported from an existing PR: only the record names its branch.
                review("R-3", "Codex", "Claude", branch="imported/r3-from-pr"),
                # Origin moved past the submitted head: never review-ready.
                review("R-4", "Codex", "Codex2"),
            ]
        }

    def _tick(self, *, pass_records: bool) -> dict[str, Any]:
        """Run one dispatch tick against faked origin and GitHub reads."""
        status = self._status()
        on_disk = copy.deepcopy(status)
        origin = {
            "refs/heads/task/R-1": self.HEADS["R-1"],
            "refs/heads/task/R-2": self.HEADS["R-2"],
            "refs/heads/imported/r3-from-pr": self.HEADS["R-3"],
            "refs/heads/task/R-4": "f" * 40,
        }
        ls_remote_refs: list[tuple[str, ...]] = []
        loads: list[int] = []
        queued: list[dict[str, Any]] = []
        real_run = subprocess.run
        real_resolve = supervisor.runtime_ai_status.resolve_task_sha
        real_ci = supervisor.runtime_ai_status.task_pr_ci_status

        def fake_run(cmd: Any, *args: Any, **kwargs: Any) -> subprocess.CompletedProcess[str]:
            argv = [str(part) for part in cmd] if isinstance(cmd, (list, tuple)) else [str(cmd)]
            if "ls-remote" not in argv:
                return real_run(cmd, *args, **kwargs)
            refs = tuple(a for a in argv if a.startswith("refs/heads/"))
            ls_remote_refs.append(refs)
            out = "".join(f"{origin[ref]}\t{ref}\n" for ref in refs if ref in origin)
            return subprocess.CompletedProcess(argv, 0, out, "")

        def load_state() -> dict[str, Any]:
            loads.append(1)
            return copy.deepcopy(on_disk)

        def gh_pr(args: list[str], *, cwd: Any = None) -> dict[str, Any]:
            submission = next((task["review_submission"] for task in on_disk["tasks"]
                               if str(task["review_submission"]["pr_number"]) == args[2]), {})
            return {
                "state": "OPEN",
                "headRefOid": self.HEADS.get(f"R-{args[2]}"),
                "headRefName": submission.get("branch"),
                "baseRefName": submission.get("base_branch"),
                "statusCheckRollup": [
                    {"__typename": "CheckRun", "name": name, "status": "COMPLETED", "conclusion": "SUCCESS"}
                    for name in ("orchestrator", "product", "product-e2e-gate")
                ],
            }

        def resolve_from_disk(task_id: str, *args: Any, task: Any = None, **kwargs: Any) -> Any:
            return real_resolve(task_id, *args, **kwargs)

        def ci_from_disk(task_id: str, *args: Any, task: Any = None, **kwargs: Any) -> Any:
            return real_ci(task_id, *args, **kwargs)

        config = self._config()
        runtime = supervisor.runtime_ai_status
        with contextlib.ExitStack() as stack:
            enter = stack.enter_context
            enter(mock.patch.object(subprocess, "run", side_effect=fake_run))
            enter(mock.patch.object(runtime, "load_state", side_effect=load_state))
            enter(mock.patch.object(runtime, "status_runtime_config", return_value=config))
            enter(mock.patch.object(runtime, "run_gh_json_command", side_effect=gh_pr))
            if not pass_records:
                # The pre-change shape: every check finds its record on disk again.
                enter(mock.patch.object(runtime, "resolve_task_sha", side_effect=resolve_from_disk))
                enter(mock.patch.object(runtime, "task_pr_ci_status", side_effect=ci_from_disk))
            enter(mock.patch.object(supervisor, "load_status", return_value=status))
            enter(mock.patch.object(supervisor, "load_event_queue", return_value=[]))
            enter(mock.patch.object(supervisor, "queue_delivery_event", side_effect=lambda _c, e: queued.append(e) or True))
            # Source provenance is read from Git commits and is not what this measures.
            enter(mock.patch.object(supervisor, "review_source_block_reason", return_value=None))
            # Board repairs ahead of candidate selection have their own tests;
            # here they would only rewrite the fixture before the checks run.
            for name, value in (
                ("repair_open_task_metadata", False),
                ("repair_unsubmitted_review_tasks", False),
                ("release_dead_helper_claims", (False, True)),
                ("reassign_tasks_after_review_churn", False),
                ("normalize_task_assignment_integrity", False),
                ("normalize_mainline_task_assignment", False),
            ):
                enter(mock.patch.object(supervisor, name, return_value=value))
            enter(mock.patch.object(dispatch_engine, "task_reality_reconcile_is_due", return_value=False))
            enter(mock.patch.object(supervisor, "write_activity_log"))
            enter(mock.patch.object(supervisor, "console_log"))
            enter(mock.patch.object(dispatch_engine, "_commit_advisory_status_transition", return_value=True))
            supervisor.dispatch_ready_tasks(config, {"queue": {"events": {}}, "workers": {}}, provider_report={})

        return {
            "loads": len(loads),
            "ls_remote_refs": ls_remote_refs,
            "review_dispatches": sorted(
                (event["task_id"], event["target_agent"])
                for event in queued
                if event.get("reason") == "review_ready_dispatch"
            ),
            "next": {task["id"]: task.get("next") for task in status["tasks"]},
        }

    def test_one_tick_does_not_reload_state_per_review_task(self) -> None:
        before = self._tick(pass_records=False)
        after = self._tick(pass_records=True)

        self.assertGreaterEqual(before["loads"], len(self.HEADS))
        self.assertEqual(after["loads"], 0)
        self.assertEqual(
            after["review_dispatches"],
            [("R-1", "Codex"), ("R-2", "Codex2"), ("R-3", "Claude")],
        )
        self.assertEqual(after["review_dispatches"], before["review_dispatches"])
        self.assertEqual(after["next"], before["next"])
        self.assertIn("drifted", str(after["next"]["R-4"]))

    def test_origin_is_still_asked_for_every_review_head(self) -> None:
        """Passing the record replaces the board read, not the forced origin read."""
        after = self._tick(pass_records=True)
        asked = {ref for refs in after["ls_remote_refs"] for ref in refs}
        self.assertLessEqual(
            {
                "refs/heads/task/R-1",
                "refs/heads/task/R-2",
                "refs/heads/imported/r3-from-pr",
                "refs/heads/task/R-4",
            },
            asked,
        )
        # The recorded branch is authoritative; the conventional name is not probed.
        self.assertNotIn("refs/heads/task/R-3", asked)

    def test_passed_record_binds_branch_and_repository(self) -> None:
        runtime = supervisor.runtime_ai_status
        record = {"id": "R-3", "branch": "imported/r3-from-pr", "repository": "pantheon"}
        disk = {"tasks": [{"id": "R-3", "branch": "task/R-3-stale"}]}
        refs: list[str] = []

        def fake_run(cmd: Any, *args: Any, **kwargs: Any) -> subprocess.CompletedProcess[str]:
            asked = [str(a) for a in cmd if str(a).startswith("refs/heads/")]
            refs.extend(asked)
            return subprocess.CompletedProcess(cmd, 0, f"{'3' * 40}\t{asked[0]}\n", "")

        binding = mock.Mock(resolved=True, root=self.root)
        with (
            mock.patch.object(runtime, "status_runtime_config", return_value=self._config()),
            mock.patch.object(runtime, "load_state", return_value=disk) as load_state,
            mock.patch.object(runtime, "resolve_task_repository", return_value=binding) as resolve_repo,
            mock.patch.object(runtime.subprocess, "run", side_effect=fake_run) as run,
        ):
            self.assertEqual(runtime.resolve_task_sha("R-3", force_refresh=True, task=record), "3" * 40)
            load_state.assert_not_called()
            self.assertIs(resolve_repo.call_args.args[1], record)
            self.assertEqual(run.call_args.kwargs["cwd"], self.root)
            self.assertEqual(refs, ["refs/heads/imported/r3-from-pr"])

            # A record for some other task is not this task's binding: the
            # canonical lookup decides, exactly as when nothing is passed.
            refs.clear()
            runtime.resolve_task_sha("R-3", force_refresh=True, task={"id": "R-9", "branch": "other"})
            load_state.assert_called_once()
            self.assertEqual(refs, ["refs/heads/task/R-3-stale"])

    def _isolate_supervisor_status_paths(self) -> None:
        """Keep a full dispatch tick off the checkout's coordination files.

        ai_status binds STATUS_FILE / LOG_FILE / CURRENT_WORK_FILE to the
        status root at import, so they are pointed at this case's temporary
        root for its duration. Only the Git reader behind the source-author
        rule is stood in for: synthetic heads have no repository behind them,
        and the rest of the rule -- binding to the submitted head and base,
        registration and every account pool -- still judges each path.
        """

        def git_finds_the_recorded_authors(
            _config: Any, _task: Any, submission: dict[str, Any]
        ) -> tuple[Any, None]:
            return tuple(str(author).strip() for author in submission.get("source_authors") or ()), None

        runtime = supervisor.runtime_ai_status
        self.enterContext(mock.patch.object(runtime, "STATUS_FILE", self.root / "ai-status.json"))
        self.enterContext(mock.patch.object(runtime, "LOG_FILE", self.root / "ai-activity-log.jsonl"))
        self.enterContext(mock.patch.object(runtime, "CURRENT_WORK_FILE", self.root / "current-work.md"))
        self.enterContext(
            mock.patch.object(dispatch_policy, "immutable_review_source_authors", git_finds_the_recorded_authors)
        )

    def test_persisted_dispatch_cursor_prevents_review_starvation(self) -> None:
        self._isolate_supervisor_status_paths()
        config = {
            "schema": {
                "tasks_path": "tasks",
                "task_id_field": "id",
                "assignee_field": "owner",
                "reviewer_field": "reviewer",
            },
            "ready_dispatcher": {
                "enabled": True,
                "review_statuses": ["review"],
                "owned_statuses": ["in_progress", "todo"],
                "active_worker_statuses": ["running"],
                "max_dispatches_per_tick": 1,
            },
            "agents": {
                "antigravity": {
                    "id": "antigravity",
                    "display_name": "Antigravity",
                    "provider": "antigravity",
                },
                "codex": {
                    "id": "codex",
                    "display_name": "Codex",
                    "provider": "codex",
                },
            },
            "providers": {},
        }
        status = {
            "tasks": [
                {
                    "id": "OWNER-FIRST",
                    "status": "todo",
                    "owner": "Antigravity",
                    "reviewer": "Codex",
                    "depends_on": [],
                },
                {
                    "id": "REVIEW-LATER",
                    "status": "review",
                    "owner": "Antigravity",
                    "reviewer": "Codex",
                    "depends_on": [],
                    # The source provenance `submit_review` binds: the
                    # validated range's `LLM-Agent` authors and the finalizer.
                    "review_submission": {
                        "pr_number": 7,
                        "remote_sha": "a" * 40,
                        "source_head": "a" * 40,
                        "source_base": "b" * 40,
                        "source_authors": ["Antigravity"],
                        "submitted_by": "Antigravity",
                    },
                },
            ]
        }
        state = runtime_state.default_state()
        first_round: list[dict[str, Any]] = []
        second_round: list[dict[str, Any]] = []

        common_patches = (
            mock.patch.object(supervisor, "load_status", return_value=status),
            mock.patch.object(supervisor, "load_event_queue", return_value=[]),
            mock.patch.object(
                supervisor,
                "outstanding_delivery_indexes",
                return_value=(set(), set(), set()),
            ),
            mock.patch.object(supervisor, "scan_live_worker_pids_by_agent", return_value={}),
            mock.patch.object(supervisor, "agent_auto_dispatch_block_reason", return_value=None),
            mock.patch.object(supervisor, "normalize_mainline_task_assignment", return_value=False),
            mock.patch.object(
                supervisor,
                "utc_now",
                return_value="2026-07-31T12:00:00Z",
            ),
            mock.patch("ai_status.resolve_task_sha", return_value="a" * 40),
            mock.patch("ai_status.task_pr_ci_status", return_value=("OPEN", "success")),
        )
        with contextlib.ExitStack() as stack:
            for patcher in common_patches:
                stack.enter_context(patcher)
            stack.enter_context(
                mock.patch.object(
                    supervisor,
                    "queue_delivery_event",
                    side_effect=lambda _config, event: first_round.append(event) or True,
                )
            )
            self.assertTrue(supervisor.dispatch_ready_tasks(config, state, provider_report={}))

        self.assertEqual(first_round[0]["task_id"], "OWNER-FIRST")
        self.assertEqual(state["ready_dispatcher"]["dispatch_cursor"], 1)
        self.assertEqual(state["ready_dispatcher"]["dispatch_cursor_revision"], 1)

        # Simulate the end-of-loop save/reload boundary that previously erased
        # the cursor and restarted every round from Antigravity.
        state = runtime_state.migrate_state(copy.deepcopy(state))
        with contextlib.ExitStack() as stack:
            for patcher in (
                mock.patch.object(supervisor, "load_status", return_value=status),
                mock.patch.object(supervisor, "load_event_queue", return_value=[]),
                mock.patch.object(
                    supervisor,
                    "outstanding_delivery_indexes",
                    return_value=(set(), set(), set()),
                ),
                mock.patch.object(supervisor, "scan_live_worker_pids_by_agent", return_value={}),
                mock.patch.object(supervisor, "agent_auto_dispatch_block_reason", return_value=None),
                mock.patch.object(supervisor, "normalize_mainline_task_assignment", return_value=False),
                mock.patch.object(
                    supervisor,
                    "utc_now",
                    return_value="2026-07-31T12:00:00Z",
                ),
                mock.patch("ai_status.resolve_task_sha", return_value="a" * 40),
                mock.patch("ai_status.task_pr_ci_status", return_value=("OPEN", "success")),
                mock.patch.object(
                    supervisor,
                    "queue_delivery_event",
                    side_effect=lambda _config, event: second_round.append(event) or True,
                ),
            ):
                stack.enter_context(patcher)
            self.assertTrue(supervisor.dispatch_ready_tasks(config, state, provider_report={}))

        self.assertEqual(second_round[0]["task_id"], "REVIEW-LATER")
        self.assertEqual(second_round[0]["target_agent"], "Codex")
        self.assertEqual(second_round[0]["reason"], "review_ready_dispatch")
        self.assertEqual(state["ready_dispatcher"]["dispatch_cursor"], 0)
        self.assertEqual(state["ready_dispatcher"]["dispatch_cursor_revision"], 2)
        self.assertEqual(
            state["ready_dispatcher"]["dispatch_cursor_updated_at"],
            "2026-07-31T12:00:00Z",
        )

    def test_dispatcher_fails_closed_on_owner_self_review(self) -> None:
        self._isolate_supervisor_status_paths()
        config = {
            "schema": {
                "tasks_path": "tasks",
                "task_id_field": "id",
                "assignee_field": "owner",
                "reviewer_field": "reviewer",
            },
            "ready_dispatcher": {
                "enabled": True,
                "review_statuses": ["review"],
                "active_worker_statuses": ["running"],
                "helper_claim": {"enabled": False},
            },
            "agents": {
                "codex": {
                    "id": "codex",
                    "display_name": "Codex",
                    "provider": "codex",
                }
            },
            "providers": {},
        }
        status = {
            "tasks": [
                {
                    "id": "INVALID-SELF-REVIEW",
                    "status": "review",
                    "priority": "P1",
                    "owner": "Codex",
                    "reviewer": "Codex",
                    "depends_on": [],
                }
            ]
        }
        state = runtime_state.default_state()

        with (
            mock.patch.object(supervisor, "load_status", return_value=status),
            mock.patch.object(supervisor, "load_event_queue", return_value=[]),
            mock.patch.object(
                supervisor,
                "outstanding_delivery_indexes",
                return_value=(set(), set(), set()),
            ),
            mock.patch.object(supervisor, "scan_live_worker_pids_by_agent", return_value={}),
            mock.patch.object(supervisor, "agent_auto_dispatch_block_reason", return_value=None),
            mock.patch.object(supervisor, "normalize_mainline_task_assignment", return_value=False),
            mock.patch.object(supervisor, "queue_delivery_event") as queue_delivery_event,
        ):
            changed = supervisor.dispatch_ready_tasks(
                config,
                state,
                provider_report={},
                agent_ids_override=["codex"],
            )

        self.assertFalse(changed)
        queue_delivery_event.assert_not_called()

    def test_direct_review_dispatch_binds_observed_source_and_deduplicates_by_full_tuple(self) -> None:
        self._isolate_supervisor_status_paths()
        config: dict[str, Any] = {
            "schema": {
                "tasks_path": "tasks",
                "task_id_field": "id",
                "assignee_field": "owner",
                "reviewer_field": "reviewer",
            },
            "ready_dispatcher": {
                "enabled": True,
                "review_statuses": ["review"],
                "owned_statuses": ["in_progress", "todo"],
                "finalize_statuses": ["review_approved"],
                "active_worker_statuses": ["running"],
                "helper_claim": {"enabled": False},
                "max_dispatches_per_tick": 4,
            },
            "agents": {
                "antigravity": {"id": "antigravity", "display_name": "Antigravity", "provider": "antigravity"},
                "codex": {"id": "codex", "display_name": "Codex", "provider": "codex"},
            },
            "providers": {},
        }
        base_1 = "1" * 40
        base_2 = "2" * 40
        head_1 = "a" * 40
        head_2 = "b" * 40
        ts_1 = "2027-01-02T01:00:00Z"
        ts_2 = "2027-01-02T01:05:00Z"
        runtime = supervisor.runtime_ai_status

        def make_review_task(
            task_id: str = "REV-SRC-1",
            *,
            remote_sha: str | None = head_1,
            source_base: str | None = base_1,
            source_head: str | None = head_1,
            merged: bool = False,
            pre_review_at: str | None = None,
            pre_review_stale: bool = False,
        ) -> dict[str, Any]:
            submission: dict[str, Any] = {
                "pr_number": 2259,
                "branch": f"task/{task_id}",
                "base_branch": "dev",
                "verified_at": "2027-01-02T00:50:00Z",
                "source_authors": ["Antigravity"],
                "submitted_by": "Antigravity",
            }
            if remote_sha is not None:
                submission["remote_sha"] = remote_sha
            if source_base is not None:
                submission["source_base"] = source_base
            if source_head is not None:
                submission["source_head"] = source_head
            if merged:
                submission["merged_at"] = "2027-01-02T00:55:00Z"
                submission["merge_commit"] = "9" * 40
            task: dict[str, Any] = {
                "id": task_id,
                "status": "review",
                "owner": "Antigravity",
                "reviewer": "Codex",
                "depends_on": [],
                "branch": f"task/{task_id}",
                "review_submission": submission,
            }
            if pre_review_at is not None:
                binding = runtime.pre_review_binding(task)
                if binding is not None and pre_review_stale:
                    binding = {**binding, "remote_sha": "f" * 40}
                task["pre_review"] = {
                    "binding": binding,
                    "at": pre_review_at,
                    "message": "pre-review note",
                }
            return task

        def queue_envelope(event: dict[str, Any], event_id: str = "evt-1") -> dict[str, Any]:
            return {
                "event_id": event_id,
                "event_key": event["key"],
                "task_id": event["task_id"],
                "target_agent": "codex",
                "target_display_name": "Codex",
                "reason": event["reason"],
                "metadata": {"task": copy.deepcopy(event["task"])},
            }

        def run_two_ticks(task: dict[str, Any], *, branch_head: str | None) -> list[dict[str, Any]]:
            queued: list[dict[str, Any]] = []
            seen_keys: set[str] = set()
            state = runtime_state.default_state()
            status = {"tasks": [task]}
            with (
                mock.patch.object(supervisor, "load_status", return_value=status),
                mock.patch.object(supervisor, "load_event_queue", return_value=[]),
                mock.patch.object(
                    supervisor,
                    "outstanding_delivery_indexes",
                    side_effect=lambda _cfg, _st: (set(), set(), set(seen_keys)),
                ),
                mock.patch.object(supervisor, "scan_live_worker_pids_by_agent", return_value={}),
                mock.patch.object(supervisor, "agent_auto_dispatch_block_reason", return_value=None),
                mock.patch.object(supervisor, "normalize_mainline_task_assignment", return_value=False),
                mock.patch.object(supervisor, "resolve_task_progress_head", return_value=branch_head),
                mock.patch.object(runtime, "resolve_task_sha", return_value=branch_head),
                mock.patch.object(runtime, "task_pr_ci_status", return_value=("OPEN", "success")),
                mock.patch.object(dispatch_engine, "task_reality_reconcile_is_due", return_value=False),
                mock.patch.object(supervisor, "write_activity_log"),
                mock.patch.object(supervisor, "console_log"),
                mock.patch.object(
                    supervisor,
                    "queue_delivery_event",
                    side_effect=lambda _cfg, evt: (queued.append(evt), seen_keys.add(evt["key"])) and True,
                ),
            ):
                self.assertTrue(supervisor.dispatch_ready_tasks(config, state, provider_report={}))
                self.assertFalse(supervisor.dispatch_ready_tasks(config, state, provider_report={}))
            return queued

        # 1. Same version (no pre-review): explicit pre_review_at=None, no branch_head in signature,
        #    dispatches once across two ticks, lease block matches, and wake is not stale.
        task_open = make_review_task()
        task_map_open = {task_open["id"]: task_open}
        with (
            mock.patch.object(supervisor, "resolve_task_progress_head", return_value=head_1),
            mock.patch.object(runtime, "resolve_task_sha", return_value=head_1),
            mock.patch.object(runtime, "task_pr_ci_status", return_value=("OPEN", "success")),
        ):
            evt_open = dispatch_engine.build_dispatch_event(
                task_open, "Codex", dispatch_policy.REASON_REVIEW_READY, task_map_open
            )
            sig_open = dispatch_engine.ready_dispatch_signature(
                task_open, dispatch_policy.REASON_REVIEW_READY, task_map_open
            )
            parsed_sig_open = json.loads(sig_open)
            self.assertEqual(evt_open["task"]["review_head"], head_1)
            self.assertEqual(evt_open["task"]["source_base"], base_1)
            self.assertEqual(evt_open["task"]["source_head"], head_1)
            self.assertIn("pre_review_at", evt_open["task"])
            self.assertIsNone(evt_open["task"]["pre_review_at"])
            self.assertNotIn("branch_head", parsed_sig_open)
            self.assertEqual(parsed_sig_open["review_head"], head_1)
            self.assertEqual(parsed_sig_open["source_base"], base_1)
            self.assertEqual(parsed_sig_open["source_head"], head_1)
            self.assertIn("pre_review_at", parsed_sig_open)
            self.assertIsNone(parsed_sig_open["pre_review_at"])
            self.assertIsNone(
                supervisor.stale_dispatch_skip_message(config, queue_envelope(evt_open), task_map_open)
            )
            block_state = {
                "worker_worktree_lease_blocks": {
                    common.normalize_agent_id(task_open["id"]): {
                        "dispatch_signature": sig_open,
                        "last_at": common.isoformat_utc(datetime.now(UTC)),
                        "refresh_status": "dirty",
                    }
                }
            }
            self.assertTrue(
                dispatch_engine.worktree_block_still_matches_dispatch(
                    block_state, task_open, dispatch_policy.REASON_REVIEW_READY, task_map_open
                )
            )
        queued_open = run_two_ticks(task_open, branch_head=head_1)
        self.assertEqual(len(queued_open), 1)
        self.assertEqual(queued_open[0]["key"], evt_open["key"])

        # 2. Deleted / merged branch: pre_review_binding is None and branch_head is None,
        #    yet observed source is preserved and key matches regardless of branch_head.
        task_merged = make_review_task(merged=True)
        task_map_merged = {task_merged["id"]: task_merged}
        self.assertIsNone(runtime.pre_review_binding(task_merged))
        with mock.patch.object(supervisor, "resolve_task_progress_head", return_value=None):
            evt_merged_none = dispatch_engine.build_dispatch_event(
                task_merged, "Codex", dispatch_policy.REASON_REVIEW_READY, task_map_merged
            )
        with mock.patch.object(supervisor, "resolve_task_progress_head", return_value=head_1):
            evt_merged_head = dispatch_engine.build_dispatch_event(
                task_merged, "Codex", dispatch_policy.REASON_REVIEW_READY, task_map_merged
            )
        self.assertEqual(evt_merged_none["key"], evt_merged_head["key"])
        self.assertEqual(evt_merged_none["task"]["review_head"], head_1)
        self.assertEqual(evt_merged_none["task"]["source_base"], base_1)
        self.assertEqual(evt_merged_none["task"]["source_head"], head_1)
        self.assertIn("pre_review_at", evt_merged_none["task"])
        self.assertIsNone(evt_merged_none["task"]["pre_review_at"])
        self.assertEqual(evt_merged_none["key"], evt_open["key"])
        queued_merged = run_two_ticks(task_merged, branch_head=None)
        self.assertEqual(len(queued_merged), 1)
        self.assertEqual(queued_merged[0]["key"], evt_merged_none["key"])

        # 3. Base-only change (both deleted-branch and open-branch): new key, stale old event,
        #    and previous lease block invalidated.
        for label, is_merged, bhead in (("deleted_branch", True, None), ("open_branch", False, head_1)):
            with self.subTest(case="base_only_change", mode=label):
                t_before = make_review_task(merged=is_merged, source_base=base_1)
                t_after = make_review_task(merged=is_merged, source_base=base_2)
                with (
                    mock.patch.object(supervisor, "resolve_task_progress_head", return_value=bhead),
                    mock.patch.object(runtime, "resolve_task_sha", return_value=bhead),
                    mock.patch.object(runtime, "task_pr_ci_status", return_value=("OPEN", "success")),
                ):
                    e_before = dispatch_engine.build_dispatch_event(
                        t_before, "Codex", dispatch_policy.REASON_REVIEW_READY, {t_before["id"]: t_before}
                    )
                    e_after = dispatch_engine.build_dispatch_event(
                        t_after, "Codex", dispatch_policy.REASON_REVIEW_READY, {t_after["id"]: t_after}
                    )
                    s_before = dispatch_engine.ready_dispatch_signature(
                        t_before, dispatch_policy.REASON_REVIEW_READY, {t_before["id"]: t_before}
                    )
                    self.assertNotEqual(e_before["key"], e_after["key"])
                    self.assertEqual(e_after["task"]["source_base"], base_2)
                    self.assertIsNotNone(
                        supervisor.stale_dispatch_skip_message(
                            config, queue_envelope(e_before), {t_after["id"]: t_after}
                        )
                    )
                    b_state = {
                        "worker_worktree_lease_blocks": {
                            common.normalize_agent_id(t_after["id"]): {
                                "dispatch_signature": s_before,
                                "last_at": common.isoformat_utc(datetime.now(UTC)),
                                "refresh_status": "dirty",
                            }
                        }
                    }
                    self.assertFalse(
                        dispatch_engine.worktree_block_still_matches_dispatch(
                            b_state, t_after, dispatch_policy.REASON_REVIEW_READY, {t_after["id"]: t_after}
                        )
                    )

        # 4. Commit change: new key, old event stale, old lease block invalidated.
        t_head2 = make_review_task(remote_sha=head_2, source_head=head_2)
        with (
            mock.patch.object(supervisor, "resolve_task_progress_head", return_value=head_2),
            mock.patch.object(runtime, "resolve_task_sha", return_value=head_2),
            mock.patch.object(runtime, "task_pr_ci_status", return_value=("OPEN", "success")),
        ):
            evt_head2 = dispatch_engine.build_dispatch_event(
                t_head2, "Codex", dispatch_policy.REASON_REVIEW_READY, {t_head2["id"]: t_head2}
            )
            self.assertNotEqual(evt_open["key"], evt_head2["key"])
            self.assertEqual(evt_head2["task"]["review_head"], head_2)
            self.assertEqual(evt_head2["task"]["source_head"], head_2)
            self.assertIsNotNone(
                supervisor.stale_dispatch_skip_message(
                    config, queue_envelope(evt_open), {t_head2["id"]: t_head2}
                )
            )
            self.assertFalse(
                dispatch_engine.worktree_block_still_matches_dispatch(
                    block_state, t_head2, dispatch_policy.REASON_REVIEW_READY, {t_head2["id"]: t_head2}
                )
            )

        # 5. Pre-review transitions (None -> ts_1 -> ts_2 -> None) and stale pre_review stays None.
        t_pre_1 = make_review_task(pre_review_at=ts_1)
        t_pre_2 = make_review_task(pre_review_at=ts_2)
        t_pre_stale = make_review_task(pre_review_at=ts_1, pre_review_stale=True)
        with (
            mock.patch.object(supervisor, "resolve_task_progress_head", return_value=head_1),
            mock.patch.object(runtime, "resolve_task_sha", return_value=head_1),
            mock.patch.object(runtime, "task_pr_ci_status", return_value=("OPEN", "success")),
        ):
            evt_pre_1 = dispatch_engine.build_dispatch_event(
                t_pre_1, "Codex", dispatch_policy.REASON_REVIEW_READY, {t_pre_1["id"]: t_pre_1}
            )
            evt_pre_2 = dispatch_engine.build_dispatch_event(
                t_pre_2, "Codex", dispatch_policy.REASON_REVIEW_READY, {t_pre_2["id"]: t_pre_2}
            )
            evt_pre_stale = dispatch_engine.build_dispatch_event(
                t_pre_stale, "Codex", dispatch_policy.REASON_REVIEW_READY, {t_pre_stale["id"]: t_pre_stale}
            )
            self.assertEqual(evt_pre_1["task"]["pre_review_at"], ts_1)
            self.assertEqual(evt_pre_2["task"]["pre_review_at"], ts_2)
            self.assertIn("pre_review_at", evt_pre_stale["task"])
            self.assertIsNone(evt_pre_stale["task"]["pre_review_at"])
            self.assertEqual(evt_pre_stale["key"], evt_open["key"])
            self.assertEqual(len({evt_open["key"], evt_pre_1["key"], evt_pre_2["key"]}), 3)
            self.assertIsNotNone(
                supervisor.stale_dispatch_skip_message(
                    config, queue_envelope(evt_open), {t_pre_1["id"]: t_pre_1}
                )
            )
            self.assertIsNotNone(
                supervisor.stale_dispatch_skip_message(
                    config, queue_envelope(evt_pre_1), {t_pre_2["id"]: t_pre_2}
                )
            )
            self.assertIsNotNone(
                supervisor.stale_dispatch_skip_message(
                    config, queue_envelope(evt_pre_1), task_map_open
                )
            )
            self.assertFalse(
                dispatch_engine.worktree_block_still_matches_dispatch(
                    block_state, t_pre_1, dispatch_policy.REASON_REVIEW_READY, {t_pre_1["id"]: t_pre_1}
                )
            )

        # 6. Single-observation atomicity: build_dispatch_event queries current_pre_review once.
        seen_calls = 0

        def flip_pre_review(_task: dict[str, Any]) -> dict[str, Any] | None:
            nonlocal seen_calls
            seen_calls += 1
            return {"at": ts_1 if seen_calls == 1 else ts_2}

        with mock.patch.object(runtime, "current_pre_review", side_effect=flip_pre_review):
            evt_atomic = dispatch_engine.build_dispatch_event(
                task_open, "Codex", dispatch_policy.REASON_REVIEW_READY, task_map_open
            )
        self.assertEqual(seen_calls, 1)
        self.assertEqual(evt_atomic["task"]["pre_review_at"], ts_1)
        sig_payload = json.loads(evt_atomic["key"].split(":", 4)[4])
        self.assertEqual(sig_payload["pre_review_at"], ts_1)

        # 7. Missing/blank source fields remain None (never fabricated from pre_review_binding
        #    or branch_head) and are rejected by stale_dispatch_skip_message.
        missing_cases = [
            ("missing_source_base", make_review_task(source_base=None), ("source_base",)),
            ("missing_source_head", make_review_task(source_head=None), ("source_head",)),
            ("missing_remote_sha", make_review_task(remote_sha=None), ("review_head",)),
            ("blank_source_base", make_review_task(source_base="   "), ("source_base",)),
            ("blank_source_head", make_review_task(source_head=""), ("source_head",)),
            ("blank_remote_sha", make_review_task(remote_sha="  "), ("review_head",)),
            (
                "absent_submission",
                {
                    "id": "REV-NO-SUB",
                    "status": "review",
                    "owner": "Antigravity",
                    "reviewer": "Codex",
                    "depends_on": [],
                    "branch": "task/REV-NO-SUB",
                },
                ("review_head", "source_base", "source_head"),
            ),
        ]
        for label, bad_task, expected_none_fields in missing_cases:
            with self.subTest(case="missing_source", label=label):
                if label in {"missing_source_base", "blank_source_base"}:
                    self.assertIsNotNone(runtime.pre_review_binding(bad_task))
                with (
                    mock.patch.object(supervisor, "resolve_task_progress_head", return_value=head_1),
                    mock.patch.object(runtime, "resolve_task_sha", return_value=head_1),
                    mock.patch.object(runtime, "task_pr_ci_status", return_value=("OPEN", "success")),
                ):
                    evt_bad = dispatch_engine.build_dispatch_event(
                        bad_task, "Codex", dispatch_policy.REASON_REVIEW_READY, {bad_task["id"]: bad_task}
                    )
                    for field in expected_none_fields:
                        self.assertIn(field, evt_bad["task"])
                        self.assertIsNone(evt_bad["task"][field])
                    self.assertIn("pre_review_at", evt_bad["task"])
                    self.assertIsNone(evt_bad["task"]["pre_review_at"])
                    self.assertIsNotNone(
                        supervisor.stale_dispatch_skip_message(
                            config, queue_envelope(evt_bad), {bad_task["id"]: bad_task}
                        )
                    )
                    self.assertIsNotNone(
                        dispatch_engine.stale_dispatch_skip_message(
                            config, queue_envelope(evt_bad), {bad_task["id"]: bad_task}
                        )
                    )

        # 8. Non-review events stay on branch_head and do not emit review source fields.
        non_review_cases = [
            ("owned_ready_dispatch", "todo", "Antigravity", {}),
            ("owned_in_progress_dispatch", "in_progress", "Antigravity", {}),
            ("owned_finalize_dispatch", "review_approved", "Antigravity", {"approved_head": head_1}),
            (
                "helper_claim_dispatch",
                "in_progress",
                "Codex",
                {
                    "helper_execution_lease": {
                        "claimed_by": "Codex",
                        "original_owner": "Antigravity",
                        "generation": 1,
                        "claimed_at": ts_1,
                        "lease_expires_at": "2027-01-02T03:00:00Z",
                    }
                },
            ),
        ]
        for reason, status_val, target, extra in non_review_cases:
            with self.subTest(case="non_review", reason=reason):
                nr_task: dict[str, Any] = {
                    "id": f"NR-{reason}",
                    "status": status_val,
                    "owner": "Antigravity",
                    "reviewer": "Codex",
                    "depends_on": [],
                    **extra,
                }
                with mock.patch.object(supervisor, "resolve_task_progress_head", return_value=head_1):
                    evt_1 = dispatch_engine.build_dispatch_event(nr_task, target, reason, {nr_task["id"]: nr_task})
                    sig_1 = json.loads(
                        dispatch_engine.ready_dispatch_signature(nr_task, reason, {nr_task["id"]: nr_task})
                    )
                with mock.patch.object(supervisor, "resolve_task_progress_head", return_value=head_2):
                    sig_2 = json.loads(
                        dispatch_engine.ready_dispatch_signature(nr_task, reason, {nr_task["id"]: nr_task})
                    )
                self.assertEqual(sig_1["branch_head"], head_1)
                self.assertEqual(sig_2["branch_head"], head_2)
                self.assertNotEqual(sig_1, sig_2)
                for review_field in ("review_head", "source_base", "source_head", "pre_review_at"):
                    self.assertNotIn(review_field, evt_1["task"])
                    self.assertNotIn(review_field, sig_1)


class FirstPushRuntimeIntegrationTests(unittest.TestCase):
    """End-to-end first-push lifecycle across real dispatcher, queue, and boot recovery.

    Uses an isolated local bare ``origin``, an isolated canonical board driven
    through ``scripts/ai-status.sh`` -> ``scripts/ai_status.py``, real isolated
    Git worktrees/leases, and a local sleeping provider script launched through
    ``CodexAdapter``. Reality reconciliation is never disabled.

    Parent card ``ODP-ORCH-FIRST-PUSH-STATUS-261227``:
    ``launch_first_dispatch_before_first_push`` establishes the exact live
    first-dispatch / active-lease / unpushed-branch state in which a card's
    progress must survive every poll until its first push.
    """

    REPO_SLUG = "synthetic-owner/synthetic-repo"
    PROVIDER_REPORT: dict[str, Any] = {}
    # The whole chain, with the real dashboard after every warning.
    REDRAWS_THE_DASHBOARD = frozenset({
        "test_first_dispatch_two_poll_rounds_no_redispatch_and_first_push_continuity",
        "test_first_execution_interrupted_two_boots_and_two_dispatch_rounds_takeover_once",
        "test_first_push_clears_only_exact_obsolete_warning_through_dispatch_entry",
    })

    def setUp(self) -> None:
        self.tmpdir = tempfile.TemporaryDirectory()
        self.tmp_path = Path(self.tmpdir.name)
        self.origin_path = self.tmp_path / "synthetic-owner" / "synthetic-repo.git"
        self.origin_path.parent.mkdir(parents=True, exist_ok=True)
        self.repo_root = self.tmp_path / "checkout"
        self.repo_root.mkdir()
        # Unify board_dir with the isolated repo checkout so common.ROOT,
        # TASK_BRIEFS_DIR, EVIDENCE_DIR, and ai_status.STATUS_ROOT share one
        # canonical isolated root (matching real single-root execution).
        self.board_dir = self.repo_root
        self.board_orch_dir = self.board_dir / ".orchestrator"
        self.task_briefs_dir = self.board_orch_dir / "task-briefs"
        self.evidence_dir = self.board_orch_dir / "evidence"
        self.docs_site_dir = self.board_dir / "docs-site"
        self.scripts_dir = self.board_dir / "scripts"
        self.worktrees_root = self.tmp_path / "worktrees"
        self.logs_dir = self.tmp_path / "logs"
        self.codex_home = self.tmp_path / "codex-home"
        self.bin_dir = self.tmp_path / "bin"
        self.provider_ready_dir = self.tmp_path / "provider-ready"
        for directory in (
            self.board_orch_dir,
            self.task_briefs_dir,
            self.evidence_dir,
            self.docs_site_dir,
            self.scripts_dir,
            self.worktrees_root,
            self.logs_dir,
            self.codex_home,
            self.bin_dir,
            self.provider_ready_dir,
        ):
            directory.mkdir(parents=True, exist_ok=True)

        self._checkout_briefs_dir = ROOT_DIR / ".orchestrator" / "task-briefs"
        self._checkout_evidence_dir = ROOT_DIR / ".orchestrator" / "evidence"
        self._preexisting_checkout_briefs = self._dir_entries(self._checkout_briefs_dir)
        self._preexisting_checkout_evidence = self._dir_entries(self._checkout_evidence_dir)

        self.status_path = self.board_dir / "ai-status.json"
        self.activity_log_path = self.board_dir / "ai-activity-log.jsonl"
        self.current_work_path = self.board_dir / "current-work.md"
        self.dashboard_bundle_path = self.board_dir / "dashboard-bundle.json"
        self.config_path = self.board_orch_dir / "config.json"
        self.state_path = self.board_orch_dir / "state.json"
        self.event_queue_path = self.board_orch_dir / "event-queue.jsonl"
        self.approval_queue_path = self.board_orch_dir / "approval-queue.json"
        self.planning_state_path = self.board_orch_dir / "planning-state.json"
        self.git_config_global = self.tmp_path / "gitconfig"
        self.git_config_global.write_text("", encoding="utf-8")

        # Owned process registry: runner_pid -> live Popen + pgid + run_id + status_path + child_pid.
        # Entries are removed as soon as exit is confirmed so cleanup never signals
        # an exited (or OS-reused) numeric PID or PGID.
        self._active_workers: dict[int, dict[str, Any]] = {}
        self._stack = contextlib.ExitStack()
        self.addCleanup(self._cleanup_all)

        # Isolate Git repository/config env and status paths BEFORE git init runs
        # so neither setup nor spawned workers can see caller GIT_DIR / global config.
        self._stack.enter_context(
            mock.patch.dict(os.environ, self._isolated_git_env(), clear=True)
        )

        self._git_init_isolated_repo()
        self.launcher = self._create_isolated_status_launcher()
        self.fake_codex = self._create_fake_codex_cli()

        self.activity_log_path.write_text("", encoding="utf-8")
        self.event_queue_path.write_text("", encoding="utf-8")
        self.approval_queue_path.write_text(json.dumps({"pending": [], "resolved": []}) + "\n", encoding="utf-8")
        self.write_board(
            {
                "project": "Synthetic",
                "sprint": "Synthetic",
                "objective": "Isolated first-push integration test",
                "updated_at": "2026-12-27T00:00:00Z",
                "tasks": [],
                "agents": [],
                "handoffs": [],
                "blockers": [],
            }
        )

        self.config: dict[str, Any] = {
            "schema": {
                "tasks_path": "tasks",
                "handoffs_path": "handoffs",
                "task_id_field": "id",
                "status_field": "status",
                "assignee_field": "owner",
                "reviewer_field": "reviewer",
                "artifacts_field": "artifacts",
                "next_field": "next",
                "last_update_field": "last_update",
            },
            "paths": {
                "status_file": str(self.status_path),
                "activity_log": str(self.activity_log_path),
                "current_work": str(self.current_work_path),
                "dashboard": str(self.docs_site_dir / "index.html"),
                "state_file": str(self.state_path),
                "event_queue": str(self.event_queue_path),
                "approval_queue": str(self.approval_queue_path),
                "evidence_dir": str(self.evidence_dir),
                "github_bus_state": str(self.board_orch_dir / "github-bus-state.json"),
                "github_relay_state": str(self.board_orch_dir / "github-relay-state.json"),
                "provider_capabilities": str(self.board_orch_dir / "provider_capabilities.json"),
            },
            "branch_workflow": {
                "dev_branch": "dev",
                "task_branch_prefix": "task/",
                "task_pr": {"auto_merge": False},
            },
            "github_bus": {"repo": None},
            "coordination": {
                "repositories": {
                    "pantheon": {
                        "repo": self.REPO_SLUG,
                        "local_path": str(self.repo_root),
                        "default_branch": "dev",
                    }
                }
            },
            "worker_worktrees": {
                "root": str(self.worktrees_root),
                "git_network_timeout_seconds": 15,
            },
            "providers": {
                "codex": {
                    "delivery_mode": "codex",
                    "codex": {
                        "cli": str(self.fake_codex),
                        "codex_home": str(self.codex_home),
                    },
                },
                "claude": {
                    "delivery_mode": "claude_cli",
                },
            },
            "agents": {
                "codex": {
                    "id": "codex",
                    "display_name": "Codex",
                    "provider": "codex",
                    "adapter": "codex",
                    "account_pool": "codex_main",
                    "worker_slots": ["codex_slot_1", "codex_slot_2", "codex_slot_3"],
                    "wake_template": str(ROOT_DIR / ".orchestrator" / "templates" / "wakeup.txt"),
                },
                **{
                    slot_id: {
                        "id": slot_id,
                        "display_name": "Codex",
                        "provider": "codex",
                        "adapter": "codex",
                        "account_pool": "codex_main",
                        "dispatch_slot_for": "codex",
                        "dispatch_slot_for_pool": "codex_main",
                        "slot_id": slot_id,
                        "wake_template": str(ROOT_DIR / ".orchestrator" / "templates" / "wakeup.txt"),
                    }
                    for slot_id in ("codex_slot_1", "codex_slot_2", "codex_slot_3")
                },
                "claude": {
                    "id": "claude",
                    "display_name": "Claude",
                    "provider": "claude",
                    "adapter": "claude_cli",
                    "account_pool": "claude_main",
                    "wake_template": str(ROOT_DIR / ".orchestrator" / "templates" / "wakeup.txt"),
                },
            },
            "account_pools": {
                "codex_main": {"enabled": True, "max_concurrent": 3},
                "claude_main": {"enabled": True, "max_concurrent": 1},
            },
            "ready_dispatcher": {
                "enabled": True,
                "review_statuses": ["review"],
                "finalize_statuses": ["review_approved"],
                "owned_statuses": ["in_progress", "todo"],
                "active_worker_statuses": ["running"],
                "max_dispatches_per_tick": 4,
                "helper_execution_lease": {"enabled": False},
            },
            "supervisor": {
                "external_command_timeout_seconds": 30,
            },
        }
        validated = common.validate_config(copy.deepcopy(self.config), source=self.config_path)
        self.config_path.write_text(json.dumps(validated, indent=2) + "\n", encoding="utf-8")

        real_spawn = common.spawn_background_process

        def _tracking_spawn(*args: Any, **kwargs: Any) -> tuple[subprocess.Popen[str], Path]:
            process, log_path = real_spawn(*args, **kwargs)
            runner_pid = int(process.pid)
            try:
                pgid = os.getpgid(runner_pid)
            except OSError:
                pgid = runner_pid
            status_path = kwargs.get("status_path")
            if status_path is None and kwargs.get("run_id"):
                status_path = log_path.with_suffix(log_path.suffix + ".status.json")
            self._active_workers[runner_pid] = {
                "process": process,
                "pid": runner_pid,
                "pgid": pgid,
                "run_id": kwargs.get("run_id"),
                "status_path": Path(status_path) if status_path is not None else None,
                "child_pid": None,
            }
            return process, log_path

        self._pr_record_stub = mock.Mock(return_value=None)
        self._gh_json_stub = mock.Mock(return_value={})
        self._gh_bus_json_stub = mock.Mock(return_value=None)
        self._read_pr_merge_admission_stub = mock.Mock(return_value=None)
        self._pr_merge_admission_stub = mock.Mock(return_value=("unknown", None))
        self._stack.enter_context(mock.patch.object(common, "ROOT", self.repo_root))
        self._stack.enter_context(mock.patch.object(common, "TASK_BRIEFS_DIR", self.task_briefs_dir))
        self._stack.enter_context(mock.patch.object(common, "EVIDENCE_DIR", self.evidence_dir))
        self._stack.enter_context(
            mock.patch.object(supervisor, "PLANNING_STATE_FILE", self.planning_state_path)
        )
        self._stack.enter_context(
            mock.patch.object(common, "spawn_background_process", side_effect=_tracking_spawn)
        )
        self._stack.enter_context(
            mock.patch.object(adapters.base, "spawn_background_process", side_effect=_tracking_spawn)
        )
        self._stack.enter_context(
            mock.patch.object(supervisor, "spawn_background_process", side_effect=_tracking_spawn)
        )
        self._stack.enter_context(
            mock.patch.object(worker_failure_policy, "spawn_background_process", side_effect=_tracking_spawn)
        )
        self._stack.enter_context(
            mock.patch.object(common, "runtime_log_path", side_effect=self._isolated_log_path)
        )
        self._stack.enter_context(
            mock.patch.object(adapters.base, "runtime_log_path", side_effect=self._isolated_log_path)
        )
        archive_dir = self.board_dir / "ai-task-archive"
        self._stack.enter_context(mock.patch.object(task_archive, "ROOT", self.repo_root))
        self._stack.enter_context(mock.patch.object(task_archive, "STATUS_ROOT", self.board_dir))
        self._stack.enter_context(mock.patch.object(task_archive, "ARCHIVE_DIR", archive_dir))
        self._stack.enter_context(mock.patch.object(task_archive, "ARCHIVE_TASKS_DIR", archive_dir / "tasks"))
        self._stack.enter_context(
            mock.patch.object(task_archive, "ARCHIVE_CORRECTIONS_DIR", archive_dir / "corrections")
        )
        self._stack.enter_context(mock.patch.object(task_archive, "ARCHIVE_INDEX_FILE", archive_dir / "index.json"))

        ai_status_mod = supervisor.runtime_ai_status
        self._stack.enter_context(mock.patch.object(ai_status_mod, "ROOT", self.repo_root))
        self._stack.enter_context(mock.patch.object(ai_status_mod, "STATUS_ROOT", self.board_dir))
        self._stack.enter_context(mock.patch.object(ai_status_mod, "STATUS_FILE", self.status_path))
        self._stack.enter_context(mock.patch.object(ai_status_mod, "LOG_FILE", self.activity_log_path))
        self._stack.enter_context(mock.patch.object(ai_status_mod, "CURRENT_WORK_FILE", self.current_work_path))
        self._stack.enter_context(mock.patch.object(ai_status_mod, "DOCS_SITE_DIR", self.docs_site_dir))
        self._stack.enter_context(mock.patch.object(ai_status_mod, "CONFIG_FILE", self.config_path))
        self._stack.enter_context(
            mock.patch.object(
                ai_status_mod,
                "STATUS_ROOT_CONFIG_LOCAL_FILE",
                self.board_orch_dir / "config.local.json",
            )
        )
        self._stack.enter_context(mock.patch.object(ai_status_mod, "PLANNING_STATE_FILE", self.planning_state_path))
        self._stack.enter_context(mock.patch.object(ai_status_mod, "ORCHESTRATOR_STATE_FILE", self.state_path))
        self._stack.enter_context(mock.patch.object(ai_status_mod, "APPROVAL_QUEUE_FILE", self.approval_queue_path))
        self._stack.enter_context(mock.patch.object(ai_status_mod, "DASHBOARD_BUNDLE_FILE", self.dashboard_bundle_path))
        self._stack.enter_context(
            mock.patch.object(supervisor, "scan_live_worker_pids_by_agent", return_value={})
        )
        self.real_pull_request_record = dispatch_engine._pull_request_record
        self._stack.enter_context(
            mock.patch.object(dispatch_engine, "_pull_request_record", self._pr_record_stub)
        )
        self._stack.enter_context(
            mock.patch.object(ai_status_mod, "run_gh_json_command", self._gh_json_stub)
        )
        self._stack.enter_context(
            mock.patch.object(github_bus, "gh_json", self._gh_bus_json_stub)
        )
        self._stack.enter_context(
            mock.patch.object(
                github_bus, "read_pr_merge_admission", self._read_pr_merge_admission_stub
            )
        )
        self._stack.enter_context(
            mock.patch.object(github_bus, "pr_merge_admission", self._pr_merge_admission_stub)
        )

        real_run_gh_process = self.real_run_gh_process = github_bus.run_gh_process

        def _run_gh_process(args: list[str], **kwargs: Any) -> Any:
            prefix = f"repos/{self.REPO_SLUG}/activity?"
            if args[0] != "api" or not args[1].startswith(prefix):
                return real_run_gh_process(args, **kwargs)
            query = parse_qs(args[1][len(prefix):])
            explicit_host = kwargs.get("host")
            if explicit_host is None and "--hostname" in args:
                idx = args.index("--hostname")
                explicit_host = args[idx + 1] if idx + 1 < len(args) else ""
            effective_host = (
                str(explicit_host or os.environ.get("GH_HOST") or self.default_gh_host).strip().lower()
            )
            self.activity_reads.append(query)
            self.activity_hosts.append(effective_host)
            if effective_host != "github.com" and self.foreign_activity is not None:
                if self.foreign_activity == "unreadable":
                    return subprocess.CompletedProcess(args, 1, "", "foreign outage")
                updates = list(self.foreign_activity)
                if "ref" in query:
                    updates = [update for update in updates if update["ref"] == query["ref"][0]]
                return subprocess.CompletedProcess(args, 0, json.dumps(updates[: int(query["per_page"][0])]), "")
            if self.activity == "unreadable":
                return subprocess.CompletedProcess(args, 1, "", "synthetic outage")
            lines = self.origin_activity_path.read_text().splitlines() if self.origin_activity_path.exists() else []
            now = common.utc_now()
            zero_oid = "0" * 40
            updates = []
            for line in reversed(lines):
                parts = line.split()
                if len(parts) < 3:
                    continue
                old_sha, new_sha, ref = parts[0], parts[1], parts[2]
                event_ts = parts[3] if len(parts) >= 4 else now
                if new_sha == zero_oid:
                    activity_type = "branch_deletion"
                elif old_sha == zero_oid:
                    activity_type = "branch_creation"
                else:
                    activity_type = "push"
                updates.append(
                    {
                        "ref": ref,
                        "before": old_sha,
                        "after": new_sha,
                        "activity_type": activity_type,
                        "timestamp": event_ts,
                    }
                )
            updates.append(
                {
                    "ref": "refs/heads/dev",
                    "before": zero_oid,
                    "after": "1" * 40,
                    "activity_type": "branch_creation",
                    "timestamp": "2026-01-01T00:00:00Z",
                }
            )
            if self.activity == "too recent":
                updates = [
                    {
                        "ref": "refs/heads/dev",
                        "before": zero_oid,
                        "after": "1" * 40,
                        "activity_type": "branch_creation",
                        "timestamp": "2099-01-01T00:00:00Z",
                    }
                ]
            elif self.activity == "undated":
                updates[-1].pop("timestamp")
            if self.activity == "empty":
                updates = []
            if "ref" in query:
                updates = [update for update in updates if update["ref"] == query["ref"][0]]
            return subprocess.CompletedProcess(args, 0, json.dumps(updates[: int(query["per_page"][0])]), "")

        # Time enough on a loaded host; what the deadline does is tested with its own.
        self._stack.enter_context(
            mock.patch.object(dispatch_engine, "TASK_REALITY_RECHECK_BUDGET_SECONDS", 240.0)
        )
        # What GitHub's record of branch updates answers; "complete" is the truth.
        self.activity = "complete"
        self.activity_reads: list[dict[str, list[str]]] = []
        self.activity_hosts: list[str] = []
        self.default_gh_host = "github.com"
        self.foreign_activity: list[dict[str, Any]] | str | None = None
        self._stack.enter_context(mock.patch.object(github_bus, "run_gh_process", side_effect=_run_gh_process))

        real_origin_remote_urls = self.real_origin_remote_urls = dispatch_engine._origin_remote_urls
        expected_origin_path = self.origin_path.resolve()
        synthetic_github_url = f"https://github.com/{self.REPO_SLUG}.git"

        def _origin_remote_urls_stub(
            repo_root: Path, **kwargs: Any
        ) -> tuple[tuple[str, ...], tuple[str, ...]] | None:
            urls = real_origin_remote_urls(repo_root, **kwargs)
            if urls is None:
                return None
            fetch_urls, push_urls = urls
            if len(fetch_urls) == 1 and len(push_urls) == 1:
                try:
                    if (
                        Path(fetch_urls[0]).resolve() == expected_origin_path
                        and Path(push_urls[0]).resolve() == expected_origin_path
                    ):
                        return (synthetic_github_url,), (synthetic_github_url,)
                except (OSError, RuntimeError, ValueError):
                    pass
            return urls

        self._origin_remote_urls_patcher = mock.patch.object(
            dispatch_engine, "_origin_remote_urls", side_effect=_origin_remote_urls_stub
        )
        self._stack.enter_context(self._origin_remote_urls_patcher)
        real_origin_url = dispatch_engine._origin_url

        def _origin_url_stub() -> str | None:
            url = real_origin_url()
            return synthetic_github_url if url and Path(url).resolve() == expected_origin_path else url

        self._stack.enter_context(mock.patch.object(dispatch_engine, "_origin_url", _origin_url_stub))
        # The same for the network: what is asked of that GitHub URL, the bare repository answers.
        real_network = github_bus.run_git_network_process
        self._stack.enter_context(
            mock.patch.object(
                github_bus, "run_git_network_process",
                side_effect=lambda args, **kwargs: real_network(
                    [arg.replace(synthetic_github_url, str(self.origin_path)) for arg in args], **kwargs
                ),
            )
        )
        # A new process that redraws the dashboard after every warning: most of a
        # round's time, and nothing the rounds decide on.
        if self._testMethodName not in self.REDRAWS_THE_DASHBOARD:
            self._stack.enter_context(mock.patch.object(supervisor, "sync_status_pipeline", return_value=True))

        dispatch_engine._sync_supervisor_scope()
        ai_status_mod._MERGED_CONFIG_CACHE.clear()
        ai_status_mod.clear_ai_status_caches()

    @staticmethod
    def _dir_entries(path: Path) -> set[str]:
        if not path.exists():
            return set()
        return {entry.name for entry in path.iterdir()}

    def _assert_no_checkout_leakage(self) -> None:
        self.assertEqual(
            self._dir_entries(self._checkout_briefs_dir) - self._preexisting_checkout_briefs,
            set(),
            msg="Unexpected task brief leaked into checkout .orchestrator/task-briefs/",
        )
        self.assertEqual(
            self._dir_entries(self._checkout_evidence_dir) - self._preexisting_checkout_evidence,
            set(),
            msg="Unexpected evidence file leaked into checkout .orchestrator/evidence/",
        )

    def _pid_owned_by_fixture(self, pid: int, *, expected_pgid: int | None = None) -> bool:
        if not pid or int(pid) <= 0:
            return False
        pid_int = int(pid)
        try:
            raw_cmdline = Path(f"/proc/{pid_int}/cmdline").read_bytes()
        except OSError:
            return False
        if not raw_cmdline:
            return False
        cmdline = raw_cmdline.decode("utf-8", errors="ignore")
        if str(self.tmp_path) not in cmdline:
            return False
        if expected_pgid is not None:
            try:
                if os.getpgid(pid_int) != int(expected_pgid):
                    return False
            except OSError:
                return False
        return True

    _ISOLATED_GIT_ENV_STRIP_KEYS = frozenset(
        {
            "GIT_DIR",
            "GIT_WORK_TREE",
            "GIT_COMMON_DIR",
            "GIT_INDEX_FILE",
            "GIT_OBJECT_DIRECTORY",
            "GIT_ALTERNATE_OBJECT_DIRECTORIES",
            "GIT_NAMESPACE",
            "GIT_PREFIX",
            "GIT_SUPER_PREFIX",
            "GIT_CEILING_DIRECTORIES",
            "GIT_DISCOVERY_ACROSS_FILESYSTEM",
            "GIT_CONFIG",
            "GIT_CONFIG_SYSTEM",
            "GIT_CONFIG_PARAMETERS",
            "GIT_CONFIG_COUNT",
            "GIT_TEMPLATE_DIR",
        }
    )

    def _isolated_git_env(self, base_env: Mapping[str, str] | None = None) -> dict[str, str]:
        source = os.environ if base_env is None else base_env
        env = {
            key: value
            for key, value in source.items()
            if key not in self._ISOLATED_GIT_ENV_STRIP_KEYS
            and not key.startswith("GIT_CONFIG_KEY_")
            and not key.startswith("GIT_CONFIG_VALUE_")
        }
        env.update(
            {
                "GIT_CONFIG_GLOBAL": str(self.git_config_global),
                "GIT_CONFIG_NOSYSTEM": "1",
                "GIT_ATTR_NOSYSTEM": "1",
                "ORCH_CONFIG_PATH": str(self.config_path),
                "PANTHEON_CONFIG_PATH": str(self.config_path),
                "ORCH_STATUS_ROOT": str(self.board_dir),
                "PANTHEON_STATUS_ROOT": str(self.board_dir),
            }
        )
        return env

    def _find_owned_pids_in_pgid(
        self, pgid: int, *, exclude_pids: set[int] | frozenset[int] = frozenset()
    ) -> list[int]:
        pgid_int = int(pgid)
        found: list[int] = []
        proc_dir = Path("/proc")
        if not proc_dir.is_dir():
            return found
        for entry in proc_dir.iterdir():
            if not entry.name.isdigit():
                continue
            pid = int(entry.name)
            if pid in exclude_pids:
                continue
            try:
                if os.getpgid(pid) != pgid_int:
                    continue
            except OSError:
                continue
            if self._pid_owned_by_fixture(pid, expected_pgid=pgid_int):
                found.append(pid)
        return sorted(found)

    def _discover_owned_children(self, entry: dict[str, Any]) -> list[int]:
        runner_pid = int(entry["pid"])
        pgid = int(entry["pgid"])
        candidates: set[int] = set()
        child_pid = entry.get("child_pid")
        if isinstance(child_pid, int) and child_pid > 0 and child_pid != runner_pid:
            candidates.add(child_pid)
        status_path = entry.get("status_path")
        if status_path is not None:
            try:
                status_data = json.loads(Path(status_path).read_text(encoding="utf-8"))
                status_child_pid = status_data.get("child_pid")
                if (
                    isinstance(status_child_pid, int)
                    and status_child_pid > 0
                    and status_child_pid != runner_pid
                ):
                    candidates.add(status_child_pid)
            except (OSError, json.JSONDecodeError, ValueError):
                pass
        run_id = str(entry.get("run_id") or "").strip()
        if run_id:
            ready_path = self.provider_ready_dir / f"{run_id}.ready.json"
            try:
                ready_data = json.loads(ready_path.read_text(encoding="utf-8"))
                ready_pid = ready_data.get("pid")
                if isinstance(ready_pid, int) and ready_pid > 0 and ready_pid != runner_pid:
                    candidates.add(ready_pid)
            except (OSError, json.JSONDecodeError, ValueError):
                pass
        candidates.update(self._find_owned_pids_in_pgid(pgid, exclude_pids={runner_pid}))
        return sorted(
            pid for pid in candidates if self._pid_owned_by_fixture(pid, expected_pgid=pgid)
        )

    def _cleanup_active_workers(
        self, *, timeout: float = 2.0, runner_pids: set[int] | None = None
    ) -> None:
        diagnostics: list[str] = []
        for runner_pid, entry in list(self._active_workers.items()):
            if runner_pids is not None and runner_pid not in runner_pids:
                continue
            process = entry["process"]
            pgid = int(entry["pgid"])
            # Discover children BEFORE stopping the runner, including the pre-readiness
            # Popen/publish failure window. Signal individual, re-verified owners only:
            # a shared/reused numeric process group is not proof of ownership.
            targets = self._discover_owned_children(entry)
            if process.poll() is None:
                targets.append(runner_pid)
            for pid in targets:
                if self._pid_owned_by_fixture(pid, expected_pgid=pgid):
                    try:
                        os.kill(pid, signal.SIGKILL)
                    except ProcessLookupError:
                        pass
                    except OSError as exc:
                        diagnostics.append(f"run={entry['run_id']} pid={pid} signal: {exc!r}")
            try:
                process.wait(timeout=timeout)
            except subprocess.TimeoutExpired as exc:
                diagnostics.append(f"run={entry['run_id']} runner={runner_pid} wait: {exc!r}")
            # Popen may run after the first scan but before the runner receives
            # SIGKILL. Once wait confirms runner exit, no new child can appear:
            # reclaim that final generation, rechecking each PID's ownership.
            if process.poll() is not None:
                for pid in self._discover_owned_children(entry):
                    if pid not in targets:
                        targets.append(pid)
                    if self._pid_owned_by_fixture(pid, expected_pgid=pgid):
                        try:
                            os.kill(pid, signal.SIGKILL)
                        except ProcessLookupError:
                            pass
                        except OSError as exc:
                            diagnostics.append(f"run={entry['run_id']} pid={pid} signal: {exc!r}")
            for pid in targets:
                if not self._wait_for_fixture_pid_gone(pid, timeout=timeout):
                    diagnostics.append(f"run={entry['run_id']} pid={pid} still owned after {timeout}s")
            remaining = self._discover_owned_children(entry)
            if process.poll() is None or self._pid_owned_by_fixture(runner_pid) or remaining:
                diagnostics.append(
                    f"run={entry['run_id']} runner={runner_pid} pgid={pgid} "
                    f"exit={process.poll()} owned_children={remaining} status={entry['status_path']}"
                )
            else:
                self._active_workers.pop(runner_pid, None)
        if diagnostics:
            report = self.tmp_path / "cleanup-failure.txt"
            report.write_text("\n".join(diagnostics) + "\n", encoding="utf-8")
            self.fail(f"Fixture process cleanup failed; diagnostics retained at {report}: {diagnostics}")

    def _cleanup_all(self) -> None:
        try:
            self._cleanup_active_workers()
        except BaseException:
            # Do not let TemporaryDirectory's GC finalizer destroy orphan diagnostics.
            self.tmpdir._finalizer.detach()
            raise
        else:
            self.tmpdir.cleanup()
        finally:
            self._stack.close()
            supervisor.runtime_ai_status._MERGED_CONFIG_CACHE.clear()
            supervisor.runtime_ai_status.clear_ai_status_caches()

    def _isolated_log_path(self, prefix: str, target: str) -> Path:
        slug = common.normalize_agent_id(target) or "unknown"
        return self.logs_dir / f"{prefix}-{slug}-{time.monotonic_ns()}.log"

    def _git(self, *args: Any, cwd: Path | None = None, env: Mapping[str, str] | None = None) -> str:
        return subprocess.run(
            ["git", "-c", "commit.gpgsign=false", "-c", "core.hooksPath=/dev/null", *map(str, args)],
            cwd=cwd or self.repo_root,
            env=self._isolated_git_env(env),
            check=True,
            capture_output=True,
            text=True,
        ).stdout.strip()

    def _git_init_isolated_repo(self) -> None:
        self._git("init", "--bare", self.origin_path, cwd=self.tmp_path)
        # GitHub keeps a record of every branch update, also after the branch is
        # deleted. This origin writes the same record from its own real pushes.
        self.origin_activity_path = self.origin_path / "activity.log"
        hook = self.origin_path / "hooks" / "post-receive"
        hook.parent.mkdir(exist_ok=True)
        hook.write_text(
            '#!/bin/sh\n'
            'ts="$(date -u +%Y-%m-%dT%H:%M:%SZ)"\n'
            'while read -r old new ref; do\n'
            '  printf \'%s %s %s %s\\n\' "$old" "$new" "$ref" "$ts" >> "$GIT_DIR/activity.log"\n'
            'done\n',
            encoding="utf-8",
        )
        hook.chmod(0o755)
        self._git("init", "-b", "dev")
        self._git("config", "user.email", "synthetic@example.invalid")
        self._git("config", "user.name", "Synthetic Test")
        (self.repo_root / "README.md").write_text("seed\n", encoding="utf-8")
        (self.repo_root / ".gitignore").write_text(
            "\n".join(
                [
                    "ai-status.json",
                    "ai-status.json.lock",
                    "ai-activity-log.jsonl",
                    "*.json.lock",
                    "*.jsonl.lock",
                    "current-work.md",
                    "dashboard-bundle.json",
                    "AI_COLLABORATION_GUIDE.md",
                    "docs-site/",
                    ".orchestrator/",
                    "scripts/ai-status.sh",
                    "",
                ]
            ),
            encoding="utf-8",
        )
        policy_path = self.repo_root / ".github" / "branch-protection" / "policy.json"
        policy_path.parent.mkdir(parents=True, exist_ok=True)
        policy_path.write_text(
            json.dumps(
                {
                    "required_status_checks": [
                        "orchestrator",
                        "product",
                        "product-e2e-gate",
                        "task-review-gate",
                    ]
                },
                indent=2,
            )
            + "\n",
            encoding="utf-8",
        )
        self._git("add", "README.md", ".gitignore", ".github/branch-protection/policy.json")
        self._git("commit", "-m", "seed dev")
        self._git("remote", "add", "origin", self.origin_path)
        self._git("push", "-u", "origin", "dev")

    def _create_isolated_status_launcher(self) -> Path:
        ai_status_py = ROOT_DIR / "scripts" / "ai_status.py"
        launcher = self.scripts_dir / "ai-status.sh"
        common.config_validator()
        run = (
            f'import sys; sys.argv[0] = "{ai_status_py}"; sys.path.insert(0, "{ai_status_py.parent}"); '
            "import ai_status, jsonschema; "
            "jsonschema.Draft202012Validator.check_schema = lambda *_args, **_kwargs: None; "
            "raise SystemExit(ai_status.main(sys.argv))"
        )
        launcher.write_text(
            "#!/bin/bash\n"
            "set -euo pipefail\n"
            "unset GIT_DIR GIT_WORK_TREE GIT_COMMON_DIR GIT_INDEX_FILE "
            "GIT_OBJECT_DIRECTORY GIT_ALTERNATE_OBJECT_DIRECTORIES "
            "GIT_CONFIG GIT_CONFIG_SYSTEM GIT_CONFIG_PARAMETERS GIT_CONFIG_COUNT\n"
            f'export GIT_CONFIG_GLOBAL="{self.git_config_global}"\n'
            "export GIT_CONFIG_NOSYSTEM=1\n"
            "export GIT_ATTR_NOSYSTEM=1\n"
            f'export ORCH_CONFIG_PATH="{self.config_path}"\n'
            f'export PANTHEON_CONFIG_PATH="{self.config_path}"\n'
            f'export ORCH_STATUS_ROOT="{self.board_dir}"\n'
            f'export PANTHEON_STATUS_ROOT="{self.board_dir}"\n'
            # As a module, so that Python compiles its many lines once and not for each call. The
            # shape of the config schema itself, which this process checked, is not checked again.
            f"exec \"{sys.executable}\" -c '{run}' \"$@\"\n",
            encoding="utf-8",
        )
        launcher.chmod(0o755)
        return launcher

    def _create_fake_codex_cli(self) -> Path:
        cli = self.bin_dir / "fake-codex"
        ready_dir = str(self.provider_ready_dir)
        cli.write_text(
            f"#!{sys.executable}\n"
            "import json, os, pathlib, signal, sys, tempfile, time\n"
            "signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))\n"
            "run_id = os.environ.get('ORCH_RUN_ID', '').strip()\n"
            f"ready_dir = pathlib.Path({ready_dir!r})\n"
            "ready_dir.mkdir(parents=True, exist_ok=True)\n"
            "if run_id:\n"
            "    payload = json.dumps({'run_id': run_id, 'pid': os.getpid()}) + '\\n'\n"
            "    fd, tmp_name = tempfile.mkstemp(dir=str(ready_dir), suffix='.tmp')\n"
            "    with os.fdopen(fd, 'w', encoding='utf-8') as handle:\n"
            "        handle.write(payload)\n"
            "        handle.flush()\n"
            "        os.fsync(handle.fileno())\n"
            "    os.replace(tmp_name, ready_dir / f'{run_id}.ready.json')\n"
            "while True:\n"
            "    time.sleep(0.2)\n",
            encoding="utf-8",
        )
        cli.chmod(0o755)
        return cli

    @staticmethod
    def _green_ci_rollup() -> list[dict[str, Any]]:
        return [
            {
                "__typename": "CheckRun",
                "name": name,
                "status": "COMPLETED",
                "conclusion": "SUCCESS",
            }
            for name in ("orchestrator", "product", "product-e2e-gate")
        ]

    def _configure_sha_bound_prs(self, pr_map: dict[int, dict[str, Any]]) -> None:
        normalized_map = {int(number): copy.deepcopy(record) for number, record in pr_map.items()}
        wanted_repo = self.REPO_SLUG.lower()

        def _lookup_pr(selector: str) -> dict[str, Any] | None:
            raw = str(selector or "").strip()
            if raw.isdigit():
                return normalized_map.get(int(raw))
            for record in normalized_map.values():
                if str(record.get("headRefName") or "") == raw:
                    return record
            return None

        def _fake_pr_record(pr_number: int, repository: str, **_limits: Any) -> dict[str, Any] | None:
            if str(repository or "").strip().lower() != wanted_repo:
                return None
            record = normalized_map.get(int(pr_number))
            if record is None:
                return None
            state = str(record.get("state") or "").strip().upper()
            merged_at = record.get("mergedAt")
            return {
                "number": int(record["number"]),
                "state": state,
                "mergedAt": merged_at,
                "headRefName": str(record.get("headRefName") or ""),
                "merged": state == "MERGED" and bool(str(merged_at or "").strip()),
            }

        def _fake_gh_json(args: list[str], *, cwd: Path | None = None) -> dict[str, Any]:
            # Match the same isolated repository as reality and merge admission,
            # not just a PR number which can also exist in a different repo.
            if cwd is None or Path(cwd).resolve() != self.repo_root.resolve():
                return {}
            if args.count("--repo") != 1:
                return {}
            repo_index = args.index("--repo") + 1
            if repo_index >= len(args) or args[repo_index].strip().lower() != wanted_repo:
                return {}
            if len(args) >= 3 and args[0] == "pr" and args[1] == "view":
                record = _lookup_pr(str(args[2]))
                if record is not None:
                    return copy.deepcopy(record)
            return {}

        def _fake_read_admission(
            repo: str, number: int, expected: dict[str, Any] | None = None
        ) -> dict[str, Any] | None:
            if str(repo or "").strip().lower() != wanted_repo:
                return None
            record = normalized_map.get(int(number))
            if record is None:
                return None
            admission = {
                "number": int(record["number"]),
                "state": str(record.get("state") or ""),
                "headRefOid": str(record.get("headRefOid") or ""),
                "headRefName": str(record.get("headRefName") or ""),
                "baseRefName": str(record.get("baseRefName") or ""),
            }
            if expected is not None and not github_bus.pr_admission_identity_matches(expected, admission):
                return None
            return admission

        def _fake_pr_merge_admission(
            repo: str, number: int, pr: dict[str, Any]
        ) -> tuple[str, dict[str, Any] | None]:
            if str(repo or "").strip().lower() != wanted_repo:
                return ("unknown", None)
            record = normalized_map.get(int(number))
            if record is None or str(record.get("state") or "").strip().upper() != "OPEN":
                return ("unknown", None)
            if not isinstance(pr, dict) or not github_bus.pr_admission_identity_matches(record, pr):
                return ("unknown", None)
            return ("queued", None)

        self._pr_record_stub.reset_mock()
        self._gh_json_stub.reset_mock()
        self._read_pr_merge_admission_stub.reset_mock()
        self._pr_merge_admission_stub.reset_mock()
        self._pr_record_stub.side_effect = _fake_pr_record
        self._gh_json_stub.side_effect = _fake_gh_json
        self._read_pr_merge_admission_stub.side_effect = _fake_read_admission
        self._pr_merge_admission_stub.side_effect = _fake_pr_merge_admission

    def _reset_pr_stubs(self) -> None:
        self._pr_record_stub.side_effect = None
        self._pr_record_stub.return_value = None
        self._gh_json_stub.side_effect = None
        self._gh_json_stub.return_value = {}
        self._read_pr_merge_admission_stub.side_effect = None
        self._read_pr_merge_admission_stub.return_value = None
        self._pr_merge_admission_stub.side_effect = None
        self._pr_merge_admission_stub.return_value = ("unknown", None)
        self._pr_record_stub.reset_mock()
        self._gh_json_stub.reset_mock()
        self._read_pr_merge_admission_stub.reset_mock()
        self._pr_merge_admission_stub.reset_mock()

    def _wait_for_fixture_pid_gone(self, pid: int, *, timeout: float = 5.0) -> bool:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if not self._pid_owned_by_fixture(pid):
                return True
            time.sleep(0.05)
        return not self._pid_owned_by_fixture(pid)

    def _terminate_tracked_worker(
        self, runner_pid: int, child_pid: int | None = None, *, timeout: float = 5.0
    ) -> None:
        self._cleanup_active_workers(timeout=timeout, runner_pids={int(runner_pid)})
        self._wait_for_worker_stopped(runner_pid, child_pid, timeout=timeout)

    def _wait_for_worker_ready(self, worker: dict[str, Any], *, timeout: float = 5.0) -> int:
        """Wait until the runner reports running and the fake provider confirms readiness."""
        run_id = str(worker["run_id"])
        runner_pid = int(worker["pid"])
        status_path = Path(worker["runner_status_path"])
        heartbeat_path = Path(worker["heartbeat_path"])
        ready_path = self.provider_ready_dir / f"{run_id}.ready.json"
        deadline = time.monotonic() + timeout
        last_reason = "not started"
        while time.monotonic() < deadline:
            try:
                status_data = json.loads(status_path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                last_reason = f"runner status unreadable: {status_path}"
                time.sleep(0.05)
                continue
            try:
                hb_data = json.loads(heartbeat_path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                last_reason = f"heartbeat unreadable: {heartbeat_path}"
                time.sleep(0.05)
                continue
            try:
                ready_data = json.loads(ready_path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                last_reason = f"provider ready marker unreadable: {ready_path}"
                time.sleep(0.05)
                continue
            child_pid = status_data.get("child_pid")
            if (
                status_data.get("run_id") == run_id
                and status_data.get("status") == "running"
                and status_data.get("pid") == runner_pid
                and isinstance(child_pid, int)
                and child_pid > 0
                and hb_data.get("run_id") == run_id
                and hb_data.get("status") == "running"
                and hb_data.get("child_pid") == child_pid
                and ready_data.get("run_id") == run_id
                and ready_data.get("pid") == child_pid
                and supervisor.pid_is_alive(runner_pid)
                and supervisor.pid_is_alive(child_pid)
                and self._pid_owned_by_fixture(runner_pid)
                and self._pid_owned_by_fixture(child_pid)
            ):
                entry = self._active_workers.get(runner_pid)
                self.assertIsNotNone(
                    entry,
                    msg=f"Worker {run_id} (runner_pid={runner_pid}) missing from active ownership registry",
                )
                assert entry is not None
                entry["run_id"] = run_id
                entry["child_pid"] = child_pid
                return child_pid
            last_reason = (
                f"status={status_data.get('status')!r}, hb={hb_data.get('status')!r}, "
                f"child_pid={child_pid!r}, ready={ready_data!r}"
            )
            time.sleep(0.05)
        self.fail(f"Worker {run_id} (pid={runner_pid}) did not become ready within {timeout}s: {last_reason}")

    def _wait_for_worker_stopped(
        self, runner_pid: int, child_pid: int | None, *, timeout: float = 5.0
    ) -> None:
        entry = self._active_workers.get(int(runner_pid))
        if entry is not None:
            process = entry["process"]
            with contextlib.suppress(subprocess.TimeoutExpired):
                process.wait(timeout=timeout)
            self.assertIsNotNone(
                process.poll(),
                msg=f"Runner process {runner_pid} is still running after {timeout}s",
            )
        self.assertTrue(
            self._wait_for_fixture_pid_gone(int(runner_pid), timeout=timeout),
            msg=f"Fixture-owned runner pid {runner_pid} is still alive after {timeout}s",
        )
        if child_pid is not None:
            self.assertTrue(
                self._wait_for_fixture_pid_gone(int(child_pid), timeout=timeout),
                msg=f"Fixture-owned provider child pid {child_pid} is still alive after {timeout}s",
            )
        if entry is not None:
            self.assertEqual(self._discover_owned_children(entry), [], msg=f"Owned children remain: {entry}")
        self._active_workers.pop(int(runner_pid), None)

    def _push_new_commit_to_origin_branch(self, branch: str, filename: str, content: str) -> str:
        """Create and push a commit to ``origin/<branch>`` via a temporary detached worktree."""
        temp_wt = self.tmp_path / f"push-wt-{time.monotonic_ns()}"
        self._git("worktree", "add", "--detach", temp_wt, "dev")
        try:
            (temp_wt / filename).write_text(content, encoding="utf-8")
            self._git("add", filename, cwd=temp_wt)
            self._git("commit", "-m", f"commit {filename} for {branch}", cwd=temp_wt)
            sha = self._git("rev-parse", "HEAD", cwd=temp_wt)
            self._git("push", "-f", "origin", f"HEAD:refs/heads/{branch}", cwd=temp_wt)
            return sha
        finally:
            self._git("worktree", "remove", "--force", temp_wt)

    def _run_supervisor_boot_cycle(self) -> tuple[dict[str, Any], dict[str, Any], bool]:
        """Run real ``supervisor.run_once`` so its pre-reconcile save boundary is exercised."""
        real_reconcile = supervisor.reconcile_runtime_on_boot
        real_prune = supervisor.prune_event_queue
        captured: dict[str, Any] = {}

        def _prune_spy(config: dict[str, Any], state: dict[str, Any]) -> bool:
            captured["pre_prune_state"] = copy.deepcopy(state)
            captured["pre_prune_jsonl"] = self.event_queue_path.read_text(encoding="utf-8")
            captured["pre_prune_logs"] = self.read_logs()
            return real_prune(config, state)

        def _reconcile_spy(config: dict[str, Any], state: dict[str, Any]) -> bool:
            captured["pre_reconcile_workers"] = copy.deepcopy(state.get("workers") or {})
            captured["pre_reconcile_jsonl"] = self.event_queue_path.read_text(encoding="utf-8")
            reconciled = real_reconcile(config, state)
            captured["reconciled"] = reconciled
            captured["post_reconcile_state"] = copy.deepcopy(state)
            return reconciled

        non_boot_stubs: dict[str, Any] = {
            "continue_or_skip_empty": None,
            "load_provider_report": self.PROVIDER_REPORT,
            "sync_coordination_files": False,
            "auto_materialize_discussion_planning": False,
            "sync_github_bus": False,
            "check_branch_drift": False,
            "prune_orphan_worktrees": False,
            "maintain_worker_scratch": False,
            "maybe_auto_commit_archive": False,
            "refresh_dashboard_runtime_artifacts": None,
            "log_runtime_summary": None,
            "runtime_provenance": {"code_sha": "fixture", "config_digest": "fixture"},
            "loaded_runtime_provenance": {"code_sha": "fixture", "config_digest": "fixture"},
            "check_control_plane": False,
        }
        with contextlib.ExitStack() as stack:
            for name, value in non_boot_stubs.items():
                if hasattr(supervisor, name):
                    stack.enter_context(mock.patch.object(supervisor, name, return_value=value))
            stack.enter_context(
                mock.patch.object(
                    supervisor.release_lease_integration,
                    "process_release_lease_issuance",
                    return_value=False,
                )
            )
            stack.enter_context(mock.patch.object(supervisor, "_BOOT_RECONCILED", False))
            reconcile_mock = stack.enter_context(
                mock.patch.object(supervisor, "reconcile_runtime_on_boot", side_effect=_reconcile_spy)
            )
            stage_spies = {
                name: stack.enter_context(mock.patch.object(
                    supervisor, name,
                    side_effect=_prune_spy if name == "prune_event_queue" else getattr(supervisor, name),
                ))
                for name in ("poll_workers", "reconcile_queue_records", "prune_event_queue",
                             "dispatch_ready_tasks", "process_queue")
            }
            supervisor.run_once(self.config, watch=False, quiet=True, once=True)
            self.assertEqual(reconcile_mock.call_count, 1)
            for name, spy in stage_spies.items():
                self.assertEqual(spy.call_count, 1, msg=f"Real boot did not run {name}")
        return (
            json.loads(self.state_path.read_text(encoding="utf-8")),
            captured,
            bool(captured["reconciled"]),
        )

    def _remote_heads(self) -> set[str]:
        out = self._git("ls-remote", "--heads", "origin")
        heads: set[str] = set()
        for line in out.splitlines():
            _, _, ref = line.partition("\t")
            ref = ref.strip()
            if ref.startswith("refs/heads/"):
                heads.add(ref[len("refs/heads/") :])
        return heads

    def run_ai_status(self, actor: str, *args: str) -> subprocess.CompletedProcess[str]:
        env = self._isolated_git_env()
        env["AI_NAME"] = actor
        proc = subprocess.run(
            [str(self.launcher), *args],
            cwd=self.board_dir,
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(proc.returncode, 0, msg=f"ai-status.sh {args} failed: {proc.stderr or proc.stdout}")
        return proc

    def read_board(self) -> dict[str, Any]:
        return json.loads(self.status_path.read_text(encoding="utf-8"))

    def write_board(self, payload: dict[str, Any]) -> None:
        self.status_path.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")

    def task_record(self, task_id: str) -> dict[str, Any]:
        return next(t for t in self.read_board()["tasks"] if t["id"] == task_id)

    def read_events(self) -> list[dict[str, Any]]:
        lines = self.event_queue_path.read_text(encoding="utf-8").split("\n")
        return [json.loads(line) for line in lines if line.strip()]

    def read_logs(self) -> list[dict[str, Any]]:
        lines = self.activity_log_path.read_text(encoding="utf-8").splitlines()
        return [json.loads(line) for line in lines if line.strip()]

    def _make_task(self, task_id: str, **overrides: Any) -> dict[str, Any]:
        record: dict[str, Any] = {
            "id": task_id,
            "title": f"Synthetic {task_id}",
            "phase": "Synthetic",
            "owner": "Codex",
            "reviewer": "Claude",
            "status": "todo",
            "branch": f"task/{task_id}",
            "depends_on": [],
            "artifacts": [".orchestrator/test_dispatch_engine.py"],
            "acceptance": ["Synthetic isolated verification"],
            "next": "Assignment created",
            "last_update": "2026-12-27T00:00:00Z",
        }
        record.update(overrides)
        return record

    def _seed_tasks(self, *tasks: dict[str, Any]) -> None:
        board = self.read_board()
        board["tasks"].extend(tasks)
        self.write_board(board)

    def run_dispatch_round(
        self,
        state: dict[str, Any],
        *,
        force_reality_due: bool = True,
    ) -> tuple[bool, bool]:
        if force_reality_due:
            state.pop("task_reality_reconciled_at", None)
        dispatched = supervisor.dispatch_ready_tasks(
            self.config, state, provider_report=self.PROVIDER_REPORT
        )
        processed = worker_lifecycle.process_queue(
            self.config, state, provider_report=self.PROVIDER_REPORT
        )
        return dispatched, processed

    def _exact_missing_branch_warning(self, task_id: str, branch: str | None = None) -> str:
        probe_task = self._make_task(
            task_id,
            status="in_progress",
            branch=branch or f"task/{task_id}",
        )
        findings = task_reality.task_reality_findings(
            probe_task, pull_request=None, branch_exists=False
        )
        return task_reality.unrepairable_summary(task_id, findings)

    def launch_first_dispatch_before_first_push(
        self,
        task_id: str,
        *,
        progress_note: str | None = None,
        state: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Dispatch a fresh todo task through real entries without pushing its branch."""
        branch = f"task/{task_id}"
        if state is None:
            state = runtime_state.default_state()
        self._seed_tasks(self._make_task(task_id, status="todo", branch=branch))
        self.assertNotIn(branch, self._remote_heads())

        # Step 1: dispatch_ready_tasks with reality reconcile active leaves todo clean.
        state.pop("task_reality_reconciled_at", None)
        self.assertTrue(
            supervisor.dispatch_ready_tasks(self.config, state, provider_report=self.PROVIDER_REPORT)
        )
        events = [e for e in self.read_events() if e.get("task_id") == task_id]
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0]["reason"], "owned_ready_dispatch")
        event_id = events[0]["event_id"]
        self.assertEqual(self.task_record(task_id)["status"], "todo")
        self.assertEqual(self.task_record(task_id)["next"], "Assignment created")

        # Step 2: process_queue leases real isolated worktree, launches real local CLI, and runs native start.
        self.assertTrue(
            worker_lifecycle.process_queue(self.config, state, provider_report=self.PROVIDER_REPORT)
        )

        lease = state["worker_worktrees"]["leases"][task_id]
        worktree_path = Path(lease["path"])
        self.assertTrue(worktree_path.is_dir())
        self.assertEqual(lease["branch"], branch)
        self.assertEqual(lease["last_queue_event_id"], event_id)
        self.assertEqual(self._git("rev-parse", "--abbrev-ref", "HEAD", cwd=worktree_path), branch)

        q_record = state["queue"]["events"][event_id]
        self.assertEqual(q_record["status"], "started")
        run_id = q_record["run_id"]
        worker = state["workers"][run_id]
        self.assertEqual(worker["status"], "running")
        child_pid = self._wait_for_worker_ready(worker, timeout=30.0)

        started_record = self.task_record(task_id)
        self.assertEqual(started_record["status"], "in_progress")
        self.assertIn("Supervisor auto-started", str(started_record.get("next") or ""))
        self.assertNotIn(branch, self._remote_heads())

        # Record native worker progress note before first push when requested.
        # Note: under production `worker_reassignment.review_churn.enabled=True`,
        # an undecided `note` event from a worker that later crashes hands the
        # card to Orchestrator (`review_churn_supervisor_decision_wait`) instead
        # of auto-redispatching; crash-recovery callers leave `progress_note=None`.
        if progress_note is not None:
            self.run_ai_status("Codex", "note", task_id, progress_note)
            self.assertEqual(self.task_record(task_id)["next"], progress_note)

        return {
            "task_id": task_id,
            "event_id": event_id,
            "run_id": run_id,
            "pid": worker["pid"],
            "child_pid": child_pid,
            "worktree_path": worktree_path,
            "branch": branch,
            "progress_note": progress_note if progress_note is not None else started_record["next"],
            "state": state,
        }

    def test_first_dispatch_two_poll_rounds_no_redispatch_and_first_push_continuity(self) -> None:
        # Verify isolated writer, supervisor, evidence, and brief paths all match one root.
        runtime_paths = supervisor.runtime_ai_status.status_runtime_config()["paths"]
        for key in ("status_file", "activity_log", "state_file", "event_queue", "approval_queue"):
            self.assertEqual(runtime_paths[key], self.config["paths"][key])
        self.assertEqual(common.evidence_dir(self.config), self.evidence_dir)
        self.assertEqual(common.evidence_dir({}), self.evidence_dir)

        progress_before_push = "Local implementation underway before first push"
        ctx = self.launch_first_dispatch_before_first_push(
            "T-FIRST-PUSH",
            progress_note=progress_before_push,
        )
        state = ctx["state"]
        task_id = ctx["task_id"]
        branch = ctx["branch"]
        event_id = ctx["event_id"]
        run_id = ctx["run_id"]
        pid = ctx["pid"]
        child_pid = ctx["child_pid"]
        worktree_path: Path = ctx["worktree_path"]

        self.assertTrue((self.task_briefs_dir / "t_first_push.md").is_file())
        self._assert_no_checkout_leakage()
        self.assertIsNone(supervisor.runtime_ai_status.resolve_task_sha(task_id, force_refresh=True))

        # Verify free capacity in the same codex_main pool (max_concurrent=3, 3 worker slots).
        self.assertEqual(
            len(
                dispatch_engine.takeover_readiness(
                    self.config, state, "codex", provider_report=self.PROVIDER_REPORT
                ).free_slots
            ),
            2,
        )

        # Positive control task proves codex_main genuinely accepts and dispatches new work
        # while leaving yet another slot free during both consecutive poll rounds.
        ctrl_task_id = "T-CTRL-FIRST-PUSH"
        ctrl_branch = f"task/{ctrl_task_id}"
        self._seed_tasks(self._make_task(ctrl_task_id, status="todo", branch=ctrl_branch))

        # Poll round 1: control task MUST dispatch; T-FIRST-PUSH MUST NOT redispatch.
        self.run_dispatch_round(state, force_reality_due=True)
        ctrl_events = [e for e in self.read_events() if e.get("task_id") == ctrl_task_id]
        self.assertEqual(len(ctrl_events), 1)
        self.assertEqual(ctrl_events[0]["reason"], "owned_ready_dispatch")
        ctrl_event_id = ctrl_events[0]["event_id"]
        ctrl_run_id = state["queue"]["events"][ctrl_event_id]["run_id"]
        ctrl_worker = state["workers"][ctrl_run_id]
        self.assertEqual(ctrl_worker["status"], "running")
        ctrl_child_pid = self._wait_for_worker_ready(ctrl_worker, timeout=5.0)
        self.assertEqual(state["worker_worktrees"]["leases"][ctrl_task_id]["branch"], ctrl_branch)
        self.assertEqual(
            len(
                dispatch_engine.takeover_readiness(
                    self.config, state, "codex", provider_report=self.PROVIDER_REPORT
                ).free_slots
            ),
            1,
        )

        # Verify T-FIRST-PUSH continuity after round 1 and poll round 2 (with 1 free slot).
        for round_idx in range(2):
            if round_idx == 1:
                self.assertEqual(
                    len(
                        dispatch_engine.takeover_readiness(
                            self.config, state, "codex", provider_report=self.PROVIDER_REPORT
                        ).free_slots
                    ),
                    1,
                )
                self.run_dispatch_round(state, force_reality_due=True)
                self.assertEqual(
                    len(
                        dispatch_engine.takeover_readiness(
                            self.config, state, "codex", provider_report=self.PROVIDER_REPORT
                        ).free_slots
                    ),
                    1,
                )
            self.assertEqual(
                [e["event_id"] for e in self.read_events() if e.get("task_id") == task_id],
                [event_id],
            )
            self.assertEqual(
                [e["event_id"] for e in self.read_events() if e.get("task_id") == ctrl_task_id],
                [ctrl_event_id],
            )
            task_runs = [rid for rid, w in state["workers"].items() if w.get("task_id") == task_id]
            self.assertEqual(task_runs, [run_id])
            ctrl_runs = [rid for rid, w in state["workers"].items() if w.get("task_id") == ctrl_task_id]
            self.assertEqual(ctrl_runs, [ctrl_run_id])
            worker = state["workers"][run_id]
            self.assertEqual(worker["status"], "running")
            self.assertEqual(worker["pid"], pid)
            self.assertTrue(supervisor.pid_is_alive(pid))
            self.assertTrue(supervisor.pid_is_alive(child_pid))
            self.assertTrue(supervisor.pid_is_alive(ctrl_worker["pid"]))
            self.assertTrue(supervisor.pid_is_alive(ctrl_child_pid))
            lease = state["worker_worktrees"]["leases"][task_id]
            self.assertEqual(lease["branch"], branch)
            self.assertEqual(Path(lease["path"]), worktree_path)
            self.assertEqual(lease["last_queue_event_id"], event_id)
            task = self.task_record(task_id)
            self.assertEqual(task["status"], "in_progress")
            self.assertEqual(task["branch"], branch)
            self.assertFalse(task_reality.task_has_delivery_evidence(task))
            self.assertEqual(task["next"], progress_before_push)
            self.assertIn("Supervisor auto-started", self.task_record(ctrl_task_id)["next"])

        # A first local commit is still unpublished: the next poll keeps the note.
        (worktree_path / "work.txt").write_text("first push\n", encoding="utf-8")
        self._git("add", "work.txt", cwd=worktree_path)
        self._git("commit", "-m", "T-FIRST-PUSH: initial work", cwd=worktree_path)
        pushed_sha = self._git("rev-parse", "HEAD", cwd=worktree_path)
        progress_after_commit = "First commit ready locally, push pending"
        self.run_ai_status("Codex", "note", task_id, progress_after_commit)
        self.run_dispatch_round(state, force_reality_due=True)
        self.assertNotIn(branch, self._remote_heads())
        self.assertEqual(self.task_record(task_id)["next"], progress_after_commit)
        self.assertEqual(
            [e for e in self.read_logs() if e["type"].startswith("task_reality_")], []
        )
        self._git("push", "-u", "origin", f"HEAD:refs/heads/{branch}", cwd=worktree_path)
        self.assertIn(branch, self._remote_heads())
        supervisor.runtime_ai_status.clear_ai_status_caches()
        self.assertEqual(
            supervisor.runtime_ai_status.resolve_task_sha(task_id, force_refresh=True),
            pushed_sha,
        )

        # Two more rounds after first push (still 1 free codex_main slot): no missing-branch warning and no redispatch.
        for _ in range(2):
            self.assertEqual(
                len(
                    dispatch_engine.takeover_readiness(
                        self.config, state, "codex", provider_report=self.PROVIDER_REPORT
                    ).free_slots
                ),
                1,
            )
            self.run_dispatch_round(state, force_reality_due=True)
            self.assertEqual(
                [e["event_id"] for e in self.read_events() if e.get("task_id") == task_id],
                [event_id],
            )
            self.assertEqual(
                [rid for rid, w in state["workers"].items() if w.get("task_id") == task_id],
                [run_id],
            )
            self.assertTrue(supervisor.pid_is_alive(pid))
            self.assertTrue(supervisor.pid_is_alive(child_pid))
            self.assertEqual(self.task_record(task_id)["next"], progress_after_commit)

        # Post-push native note must survive a subsequent reconcile + dispatch round.
        post_push_note = "First push verified on origin"
        self.run_ai_status("Codex", "note", task_id, post_push_note)
        self.run_dispatch_round(state, force_reality_due=True)
        self.assertEqual(self.task_record(task_id)["next"], post_push_note)
        self.assertEqual(
            [e["event_id"] for e in self.read_events() if e.get("task_id") == task_id],
            [event_id],
        )
        self._terminate_tracked_worker(ctrl_worker["pid"], ctrl_child_pid, timeout=5.0)
        self._terminate_tracked_worker(pid, child_pid, timeout=5.0)
        self._assert_no_checkout_leakage()

    def test_event_with_unicode_line_breaks_is_dispatched_once(self) -> None:
        task_id, title = "T-UNICODE-BREAKS", "one\u2028two\u2029three\x85four"
        self._seed_tasks(self._make_task(task_id, status="todo", title=title))
        state = runtime_state.load_runtime_state(self.config)
        self.assertTrue(
            supervisor.dispatch_ready_tasks(self.config, state, provider_report=self.PROVIDER_REPORT)
        )
        [event] = [e for e in self.read_events() if e.get("task_id") == task_id]
        # The characters are in the file as they are, not escaped.
        self.assertIn(title, self.event_queue_path.read_text(encoding="utf-8"))
        self.assertEqual(runtime_state.load_event_queue(self.config), [event])

        # Saved, compacted and read back, the queue still holds the same event.
        runtime_state.save_runtime_state(self.config, state)
        runtime_state.replace_event_queue(self.config, original_events=[event], retained_events=[event])
        state = runtime_state.load_runtime_state(self.config)
        self.assertEqual(state["queue"]["events"][event["event_id"]]["status"], "queued")

        self.assertTrue(
            worker_lifecycle.process_queue(self.config, state, provider_report=self.PROVIDER_REPORT)
        )
        [run] = state["workers"].values()
        self._wait_for_worker_ready(run, timeout=30.0)
        note = "Working before the first push"
        self.run_ai_status("Codex", "note", task_id, note)
        for _ in range(2):
            self.run_dispatch_round(state)
            runtime_state.save_runtime_state(self.config, state)
            state = runtime_state.load_runtime_state(self.config)
            self.assertEqual(runtime_state.load_event_queue(self.config), [event])
            self.assertEqual(list(state["workers"]), [run["run_id"]])
            self.assertEqual(state["queue"]["events"][event["event_id"]]["run_id"], run["run_id"])
            self.assertTrue(supervisor.pid_is_alive(run["pid"]))
            self.assertEqual(self.task_record(task_id)["next"], note)
        self._cleanup_active_workers(timeout=5.0)
        self._assert_no_checkout_leakage()

    def test_every_first_execution_fact_is_required_to_keep_unpublished_progress(self) -> None:
        note = "Working towards the first push"
        ctx = self.launch_first_dispatch_before_first_push("T-FACTS", progress_note=note)
        task_id, run_id, event_id, branch = (ctx[key] for key in ("task_id", "run_id", "event_id", "branch"))
        worktree_path: Path = ctx["worktree_path"]
        board_text = self.status_path.read_text(encoding="utf-8")
        queue_text = self.event_queue_path.read_text(encoding="utf-8")
        warning, heads = self._exact_missing_branch_warning(task_id), self._remote_heads()

        def reconciled_next(edit_state=None, edit_event=None, edit_board=None, *, with_state: bool = True) -> str:
            """One reconcile of the real board, queue, origin and checkout with one fact changed."""
            state = copy.deepcopy(ctx["state"])
            event = json.loads(queue_text)
            board = json.loads(board_text)
            if edit_state:
                edit_state(state)
            if edit_event:
                event = edit_event(event)
            if edit_board:
                edit_board(next(t for t in board["tasks"] if t["id"] == task_id), board)
            self.event_queue_path.write_text(
                "".join(json.dumps(item) + "\n" for item in ([event] if event else [])), encoding="utf-8"
            )
            self.write_board(board)
            supervisor.runtime_ai_status.clear_ai_status_caches()
            status = supervisor.load_status(self.config)
            # Only the final canonical write is left out: other cases here cover it.
            # Both names: a dispatch entry copies the supervisor's over its own.
            # Nobody pushes here, so what origin lists is asked for once.
            with (
                mock.patch.object(supervisor, "commit_canonical_task_transition") as commit,
                mock.patch.object(dispatch_engine, "commit_canonical_task_transition", commit),
                mock.patch.object(dispatch_engine, "_remote_branch_names", return_value=heads),
            ):
                changed = dispatch_engine.reconcile_task_reality(
                    self.config, status, *((state,) if with_state else ())
                )
            self.event_queue_path.write_text(queue_text, encoding="utf-8")
            self.status_path.write_text(board_text, encoding="utf-8")
            self.assertEqual(commit.called, changed)
            return next(t for t in status["tasks"] if t["id"] == task_id)["next"]

        def worker(**fields):
            return lambda state: state["workers"][run_id].update(fields)

        def lease(**fields):
            return lambda state: state["worker_worktrees"]["leases"][task_id].update(fields)

        def record(**fields):
            return lambda state: state["queue"]["events"][event_id].update(fields)

        def request(**fields):
            return lambda state: state["workers"][run_id]["request_snapshot"]["metadata"].update(fields)

        def dispatched(**fields):
            return lambda state: state["workers"][run_id]["request_snapshot"].update(fields)

        def event_with(**fields):
            return lambda event: {**event, **fields}

        def everywhere(**fields):
            return both(lease(**fields), worker(**fields), request(**fields))

        def both(*edits):
            return lambda *args: [edit(*args) for edit in edits]

        def queued(**fields):
            def edit(event):
                event["metadata"]["task"].update(fields)
                return event
            return edit

        def second_run(state):
            state["workers"]["run-earlier"] = {**state["workers"][run_id], "run_id": "run-earlier", "status": "failed"}

        def open_blocker(_task, board):
            board["blockers"].append(
                {"task_id": task_id, "status": "open", "owner": "Codex", "waiting_for": "Human/Ops", "message": "x"}
            )

        def unfinished_dependency(task, board):
            board["tasks"].append(self._make_task("T-DEP", status="todo"))
            task["depends_on"] = ["T-DEP"]

        def other_finished_dependency(task, board):
            board["tasks"].append(self._make_task("T-DEP", status="done"))
            task["depends_on"] = ["T-DEP"]

        def board_task(**fields):
            return lambda task, _board: task.update(fields)

        def without_key(event):
            return {name: value for name, value in event.items() if name != "event_key"}

        launch_head = self._git("rev-parse", "HEAD", cwd=worktree_path)
        past = "2020-01-01T00:00:00Z"
        future = "2099-01-01T00:00:00Z"
        naive = "2099-01-01T00:00:00"
        started_at = runtime_state._proven_time(ctx["state"]["workers"][run_id]["started_at"])
        after_start = common.isoformat_utc(started_at + timedelta(seconds=1))
        self.assertEqual(reconciled_next(), note)
        refusals: dict[str, dict[str, Any]] = {
            "caller passes no runtime state": {"with_state": False},
            # Event: pruned, another one, not the first dispatch, or stale.
            "event pruned": {"edit_event": lambda _event: None},
            "event replaced": {"edit_event": lambda event: {**event, "event_id": "evt-other"}},
            "event for another task": {"edit_event": lambda event: {**event, "task_id": "T-OTHER"}},
            "event is a takeover": {"edit_event": lambda event: {**event, "reason": "owned_in_progress_dispatch"}},
            "event key drifted": {"edit_event": lambda event: {**event, "event_key": "dispatcher:other"}},
            "event key missing": {"edit_event": without_key},
            "event key empty": {"edit_event": lambda event: {**event, "event_key": ""}},
            "event for another agent": {
                "edit_event": lambda event: {**event, "target_agent": "claude", "target_display_name": "Claude"}
            },
            # One field alone contradicts the rest of the same event and run.
            "event launches another agent under this name": {"edit_event": event_with(target_agent="claude")},
            "event names no agent": {"edit_event": event_with(target_agent="")},
            "event names another agent than it launches": {"edit_event": event_with(target_display_name="Claude")},
            "event has no agent name": {"edit_event": event_with(target_display_name=None)},
            "run belongs to another agent": {"edit_state": worker(logical_agent_id="claude")},
            "run was launched for another agent": {"edit_state": request(logical_agent_id="claude")},
            "run was launched under another name": {"edit_state": request(target_display_name="Claude")},
            "run was launched for another task": {"edit_state": dispatched(task_id="T-OTHER")},
            "event carries another task": {"edit_event": queued(id="T-OTHER")},
            "event and run carry different tasks": {"edit_event": queued(title="Another card")},
            "event queued after its run started": {"edit_event": event_with(created_at=after_start)},
            "event queued in the future": {"edit_event": event_with(created_at=future)},
            "event queue time is malformed": {"edit_event": event_with(created_at="soon")},
            "event queue time has no time zone": {"edit_event": event_with(created_at="2020-01-01T00:00:00")},
            "attempted before it was queued": {"edit_state": record(last_attempt_at=past)},
            "attempt time unknown": {"edit_state": record(last_attempt_at=None)},
            "started before it was attempted": {"edit_state": worker(started_at=past)},
            "started in the future": {"edit_state": worker(started_at=future)},
            "leased before it started": {"edit_state": record(lease_acquired_at=past)},
            "every time in the future": {
                "edit_event": event_with(created_at=future),
                "edit_state": both(worker(started_at=future), record(last_attempt_at=future, lease_acquired_at=future)),
            },
            "queued after the task had started": {"edit_event": queued(status="in_progress")},
            "queued with a published head": {"edit_event": queued(head="a" * 40)},
            # Run and queue record.
            "run is gone": {"edit_state": lambda state: state["workers"].pop(run_id)},
            "an earlier run exists": {"edit_state": second_run},
            "run is a retry child": {"edit_state": worker(parent_run_id="run-earlier")},
            "run already failed": {"edit_state": worker(status="failed")},
            "runner process is dead": {"edit_state": worker(pid=None)},
            "run is fenced": {"edit_state": worker(pending_fence={"reason": "x"})},
            "run lease has no expiry": {"edit_state": worker(lease_expires_at=None)},
            "run lease expiry is malformed": {"edit_state": worker(lease_expires_at="soon")},
            "run lease expiry has no time zone": {"edit_state": worker(lease_expires_at=naive)},
            "run lease expired": {
                "edit_state": worker(lease_expires_at=past, last_heartbeat_at=past)
            },
            "run lease expired under a fresh heartbeat": {"edit_state": worker(lease_expires_at=past)},
            "second attempt": {"edit_state": both(record(attempt_count=2), worker(attempt_count=2))},
            "attempts disagree": {"edit_state": worker(attempt_count=2)},
            "attempt count unknown": {"edit_state": record(attempt_count=None)},
            "event was requeued": {"edit_state": record(requeued_at=past)},
            "run holds another event": {"edit_state": worker(queue_event_id="evt-other")},
            "queue record gone": {"edit_state": lambda state: state["queue"]["events"].pop(event_id)},
            "queue record settled": {"edit_state": record(status="failed")},
            "queue record moved": {"edit_state": record(run_id="run-other", lease_owner="run-other")},
            "queue record held by two names": {"edit_state": record(lease_owner=event_id)},
            "queue lease expiry is malformed": {"edit_state": record(lease_expires_at="soon")},
            "queue lease expired": {"edit_state": record(lease_expires_at=past)},
            # Worktree lease.
            "lease gone": {"edit_state": lambda state: state["worker_worktrees"]["leases"].pop(task_id)},
            "lease from another event": {"edit_state": lease(last_queue_event_id="evt-other")},
            "lease on another branch": {"edit_state": lease(branch="task/OTHER")},
            "lease on another path": {"edit_state": lease(path=str(self.repo_root))},
            "run on another branch": {"edit_state": worker(workspace_branch="task/OTHER")},
            "run on another path": {"edit_state": worker(workspace_path=str(self.repo_root))},
            "launched on another branch": {"edit_state": request(workspace_branch="task/OTHER")},
            "launched on another path": {"edit_state": request(workspace_path=str(self.repo_root))},
            **{
                f"{name} {field} drifted": {"edit_state": edit(**{field: value})}
                for field, value in (
                    ("repository_id", "another-repository"), ("base_ref", "origin/main"), ("base_sha", "b" * 40),
                )
                for name, edit in (("lease", lease), ("run", worker), ("request", request))
            },
            "repository unknown everywhere": {"edit_state": everywhere(repository_id=None)},
            "another repository everywhere": {"edit_state": everywhere(repository_id="another-repository")},
            "launch head unproven": {"edit_state": lease(workspace_launch_head=None)},
            "request launch head unproven": {"edit_state": request(workspace_launch_head=None)},
            "lease launch head drifted": {"edit_state": lease(workspace_launch_head="b" * 40)},
            "request launch head drifted": {"edit_state": request(workspace_launch_head="b" * 40)},
            # All four agree, on something that names no commit of this checkout.
            **{
                f"launch commits all {name}": {
                    "edit_state": both(
                        everywhere(base_sha=value), lease(workspace_launch_head=value),
                        request(workspace_launch_head=value),
                    )
                }
                for name, value in (
                    ("malformed", "not-a-commit"),
                    ("a ref name", "HEAD"),
                    ("abbreviated", launch_head[:12]),
                    ("nonexistent", "b" * 40),
                    ("a tree", self._git("rev-parse", "HEAD^{tree}", cwd=worktree_path)),
                    ("from other work", self._git("commit-tree", "HEAD^{tree}", "-m", "unrelated")),
                    ("empty", ""),
                )
            },
            "branch had earlier work": {
                "edit_state": both(lease(workspace_launch_head="b" * 40), request(workspace_launch_head="b" * 40))
            },
            "branch was seen on origin": {"edit_state": lease(remote_branch_observed_at=past)},
            # Lease identity, generation, and event-id timestamp cross-checks.
            "lease task_id drifted": {"edit_state": lease(task_id="T-OTHER")},
            "lease task_id missing": {"edit_state": lease(task_id=None)},
            "lease workspace_task_id drifted": {"edit_state": lease(workspace_task_id="T-OTHER")},
            "lease workspace_task_id missing": {"edit_state": lease(workspace_task_id=None)},
            "request workspace_task_id drifted": {"edit_state": request(workspace_task_id="T-OTHER")},
            "lease allocation id drifted": {"edit_state": lease(lease_allocation_id="wlease-other")},
            "lease allocation id missing": {"edit_state": lease(lease_allocation_id=None)},
            "lease allocation id empty": {"edit_state": lease(lease_allocation_id="")},
            "request allocation id drifted": {"edit_state": request(lease_allocation_id="wlease-other")},
            "request allocation id missing": {"edit_state": request(lease_allocation_id=None)},
            "lease registration identity drifted": {
                "edit_state": lease(
                    worktree_registration_identity={
                        "admin": "/nonexistent",
                        "device": 0,
                        "inode": 0,
                        "checkout_inode": 0,
                    }
                )
            },
            "lease registration identity missing": {
                "edit_state": lease(worktree_registration_identity=None)
            },
            "request registration identity drifted": {
                "edit_state": request(
                    worktree_registration_identity={
                        "admin": "/nonexistent",
                        "device": 0,
                        "inode": 0,
                        "checkout_inode": 0,
                    }
                )
            },
            "request registration identity missing": {
                "edit_state": request(worktree_registration_identity=None)
            },
            "worker created_at drifted from started_at": {"edit_state": worker(created_at=past)},
            "lease last_used_at before created_at": {"edit_state": lease(last_used_at=past)},
            "event_id without timestamp": {
                "edit_event": event_with(event_id="evt-custom"),
                "edit_state": both(
                    worker(queue_event_id="evt-custom"),
                    lease(last_queue_event_id="evt-custom"),
                    lambda st: st["queue"]["events"].__setitem__("evt-custom", st["queue"]["events"].pop(event_id)),
                ),
            },
            "event created_at drifted inside ordering window": {
                "edit_event": lambda event: {
                    **event,
                    "created_at": common.isoformat_utc(
                        runtime_state._proven_time(event["created_at"]) + timedelta(seconds=2)
                    ),
                },
                "edit_state": lambda st: (
                    lambda base: (
                        st["worker_worktrees"]["leases"][task_id].update(
                            last_used_at=common.isoformat_utc(base + timedelta(seconds=5))
                        ),
                        st["queue"]["events"][event_id].update(
                            last_attempt_at=common.isoformat_utc(base + timedelta(seconds=5)),
                            lease_acquired_at=common.isoformat_utc(base + timedelta(seconds=5)),
                        ),
                        st["workers"][run_id].update(
                            created_at=common.isoformat_utc(base + timedelta(seconds=5)),
                            started_at=common.isoformat_utc(base + timedelta(seconds=5)),
                        ),
                    )
                )(runtime_state._proven_time(json.loads(queue_text)["created_at"])),
            },
            # Board.
            "owner moved": {"edit_board": board_task(owner="Claude", reviewer="Codex")},
            "reviewer moved": {"edit_board": board_task(reviewer="Codex2")},
            "record names another branch": {"edit_board": board_task(branch="task/OTHER")},
            "dependency unfinished": {"edit_board": unfinished_dependency},
            "another finished dependency": {"edit_board": other_finished_dependency},
            "another finished dependency, no event key": {
                "edit_board": other_finished_dependency, "edit_event": without_key
            },
            "open board blocker": {"edit_board": open_blocker},
            "waiting for Human/Ops": {"edit_board": board_task(waiting_for="Human/Ops")},
            "reopened after a submission": {"edit_board": board_task(last_reopened_at=past)},
            "delivery evidence": {"edit_board": board_task(review_gate_sha="c" * 40)},
            "blocked": {"edit_board": board_task(status="blocked")},
            "in review": {"edit_board": board_task(status="review")},
        }
        for name, edits in refusals.items():
            with self.subTest(refused=name):
                expected = (
                    self._exact_missing_branch_warning(task_id, "task/OTHER")
                    if name == "record names another branch"
                    else warning
                )
                self.assertEqual(reconciled_next(**edits), expected)

        # GitHub's record: only one that provably covers this execution clears the branch.
        for self.activity in ("unreadable", "empty", "too recent", "undated"):
            with self.subTest(refused=f"history {self.activity}"):
                self.assertEqual(reconciled_next(), warning)
                for edit in (open_blocker, board_task(review_gate_sha="c" * 40), board_task(status="blocked")):
                    self.assertEqual(reconciled_next(edit_board=edit), warning)
        self.activity = "complete"

        # Checkout: an unreadable record is no proof, and either trace of a push refuses.
        with self.subTest(refused="proof raises"), mock.patch.object(
            supervisor, "load_event_queue", side_effect=OSError("unreadable")
        ):
            self.assertEqual(reconciled_next(), warning)
        head = self._git("rev-parse", "HEAD", cwd=worktree_path)
        with self.subTest(refused="remote-tracking ref"):
            self._git("update-ref", f"refs/remotes/origin/{branch}", head)
            self.assertEqual(reconciled_next(), warning)
            self._git("update-ref", "-d", f"refs/remotes/origin/{branch}")
        with self.subTest(refused="upstream"):
            self._git("config", f"branch.{branch}.remote", "origin")
            self._git("config", f"branch.{branch}.merge", f"refs/heads/{branch}")
            self.assertEqual(reconciled_next(), warning)
            self._git("config", "--unset", f"branch.{branch}.merge")
            self._git("config", "--unset", f"branch.{branch}.remote")
        with self.subTest(refused="detached checkout"):
            self._git("checkout", "--detach", cwd=worktree_path)
            self.assertEqual(reconciled_next(), warning)
            self._git("checkout", branch, cwd=worktree_path)
        self.assertEqual(reconciled_next(), note)
        self._terminate_tracked_worker(ctx["pid"], ctx["child_pid"], timeout=5.0)
        with self.subTest(refused="real process exited"):
            self.assertEqual(reconciled_next(), warning)
        self._assert_no_checkout_leakage()

    def _reality_round(self, state: dict[str, Any]) -> None:
        supervisor.runtime_ai_status.clear_ai_status_caches()
        dispatch_engine.reconcile_task_reality(self.config, supervisor.load_status(self.config), state)

    def _watched_round(
        self,
        state: dict[str, Any],
        *,
        before: dict[str, Any] | None = None,
        after: dict[str, Any] | None = None,
        unanswered: Iterable[str] = (),
    ) -> tuple[list[str], dict[str, tuple[bool | None, bool]]]:
        """One reality round: its remote reads in order, and ``(branch exists, unpublished)`` per card.

        ``before`` and ``after`` name what happens right before or after a read:
        "list 1", "list 2", "branch <name>" and "recent". Those in ``unanswered``
        get no answer.
        """
        reads: list[str] = []
        judged: dict[str, tuple[bool | None, bool]] = {}
        real_lists, real_gh = dispatch_engine._remote_branch_names, github_bus.run_gh_process
        real_findings = task_reality.reconcile_tasks

        def read(name: str, ask, nothing):
            reads.append(name)
            for happens in filter(None, [(before or {}).get(name)]):
                happens()
            answer = nothing if name in unanswered else ask()
            for happens in filter(None, [(after or {}).get(name)]):
                happens()
            return answer

        def lists(*args):
            number = sum(name.startswith("list") for name in reads) + 1
            return read(f"list {number}", lambda: real_lists(*args), None)

        def gh(args, **kwargs):
            ref = parse_qs(args[1].partition("?")[2]).get("ref")
            name = f"branch {ref[0].removeprefix('refs/heads/')}" if ref else "recent"
            failed = subprocess.CompletedProcess(args, 1, "", "no answer")
            return read(name, lambda: real_gh(args, **kwargs), failed)

        def findings(tasks, *, probe):
            def judge(task):
                reality = probe(task)
                judged[task["id"]] = (reality["branch_exists"], reality["unpublished_initial_execution"])
                return reality

            return real_findings(tasks, probe=judge)

        with (
            mock.patch.object(dispatch_engine, "_remote_branch_names", side_effect=lists),
            mock.patch.object(github_bus, "run_gh_process", side_effect=gh),
            mock.patch.object(task_reality, "reconcile_tasks", side_effect=findings),
        ):
            self._reality_round(state)
        return reads, judged

    @staticmethod
    def _write_unrelated(place: Path, times: int = 1) -> None:
        """What other checkouts do all the time in directories that are watched for something else."""
        locks = [place / "index.lock", place / "ORIG_HEAD.lock"]
        for _ in range(times):
            for path in locks:
                os.close(os.open(path, os.O_CREAT | os.O_WRONLY))
        for path in locks:
            path.unlink()

    def _forget_pushes(self, *contexts: dict[str, Any]) -> None:
        """Back to branches that nobody ever pushed, on origin, in its record and in their checkouts."""
        if not self.origin_activity_path.exists():
            return
        heads = self._remote_heads()
        for ctx in contexts:
            branch = ctx["branch"]
            if branch in heads:
                self._git("push", "origin", f":refs/heads/{branch}")
            self._git("update-ref", "-d", f"refs/remotes/origin/{branch}")
            subprocess.run(
                ["git", "-C", str(ctx["worktree_path"]), "config", "--remove-section", f"branch.{branch}"],
                env=self._isolated_git_env(), capture_output=True, check=False,
            )
        self.origin_activity_path.unlink(missing_ok=True)

    def test_push_racing_the_poll_never_reports_an_unknown_branch_as_missing(self) -> None:
        note = "Pushing now"
        ctx = self.launch_first_dispatch_before_first_push("T-RACE", progress_note=note)
        task_id, branch, state = ctx["task_id"], ctx["branch"], ctx["state"]
        lease = state["worker_worktrees"]["leases"][task_id]
        warning = self._exact_missing_branch_warning(task_id)
        stale_heads = self._remote_heads()
        self.assertNotIn(branch, stale_heads)
        untouched = copy.deepcopy(state)

        def push() -> None:
            if branch not in self._remote_heads():
                self._git("push", "origin", f"HEAD:refs/heads/{branch}", cwd=ctx["worktree_path"])

        # The push lands right after the poll read the local traces of one.
        real_git_output = worker_workspace._git_output

        def git_output_then_push(path, *args, **kwargs):
            result = real_git_output(path, *args, **kwargs)
            if args[:1] == ("config",) and args[-1] == f"branch.{branch}.merge":
                push()
            return result

        # Both names: an entry of that module copies the supervisor's over its own.
        with (
            mock.patch.object(supervisor, "_git_output", side_effect=git_output_then_push) as patched,
            mock.patch.object(worker_workspace, "_git_output", patched),
        ):
            self._reality_round(state)
        self.assertIn(branch, self._remote_heads())
        self.assertEqual(self.task_record(task_id)["next"], note)
        self.assertTrue(lease["remote_branch_observed_at"])

        # The second list decides. Without one, the first does for a push that it
        # was late enough to show, and not for one that came after it.
        time.sleep(1.1)
        board = self.read_board()
        blocker = {"task_id": task_id, "status": "open", "owner": "Codex", "waiting_for": "Human/Ops", "message": "x"}
        for name, reread, before, blockers, after, *status in (
            ("lookup failed", None, note, [], warning),
            ("lookup failed, blocked card", None, note, [blocker], warning, "blocked"),
            ("confirmed present, blocked card", {branch}, note, [blocker], note, "blocked"),
            ("confirmed absent, blocked card", set(), note, [blocker], warning, "blocked"),
            ("lookup failed, open blocker", None, note, [blocker], warning),
            ("confirmed present", {branch}, note, [], note),
            ("confirmed present, old warning", {branch}, warning, [], None),
            ("confirmed present, old warning, open blocker", {branch}, warning, [blocker], warning),
            ("confirmed absent", set(), note, [], warning),
            # These push anew, so they come last.
            ("lookup failed, pushed since", None, note, [], note),
            ("lookup failed, pushed since, open blocker", None, note, [blocker], note),
            ("lookup failed, pushed since, old warning", None, warning, [], warning),
        ):
            with self.subTest(name):
                case_state = copy.deepcopy(untouched)
                case_board = copy.deepcopy(board)
                record = next(t for t in case_board["tasks"] if t["id"] == task_id)
                record.update(next=before, status=status[0] if status else "in_progress")
                case_board["blockers"] = blockers
                self.write_board(case_board)
                answers = iter([stale_heads, reread])

                def lists(*_args, _since="pushed since" in name, _answers=answers):
                    answer = next(_answers)
                    if _since and answer is stale_heads:
                        self._forget_pushes(ctx)
                        push()
                    return answer

                with mock.patch.object(dispatch_engine, "_remote_branch_names", side_effect=lists) as reads:
                    self._reality_round(case_state)
                self.assertEqual(reads.call_count, 2)
                self.assertEqual(self.task_record(task_id).get("next"), after)
                self.assertEqual(self.read_board()["blockers"], blockers)
                # GitHub's record knows the push as well. It is read for a card whose
                # progress a first execution may excuse, never for a blocked one.
                self.assertEqual(
                    "remote_branch_observed_at" in case_state["worker_worktrees"]["leases"][task_id],
                    reread == {branch} or not status,
                )
        self._terminate_tracked_worker(ctx["pid"], ctx["child_pid"], timeout=5.0)
        self._assert_no_checkout_leakage()

    def test_a_first_execution_must_still_hold_when_its_excuse_is_used(self) -> None:
        note = "Working towards the first push"
        ctx = self.launch_first_dispatch_before_first_push("T-DURING", progress_note=note)
        task_id, branch, run_id, event_id = (ctx[key] for key in ("task_id", "branch", "run_id", "event_id"))
        warning = self._exact_missing_branch_warning(task_id)
        board_text = self.status_path.read_text(encoding="utf-8")
        own_record = f"branch {branch}"

        def push(_state=None) -> None:
            self._git("push", "origin", f"HEAD:refs/heads/{branch}", cwd=ctx["worktree_path"])

        def push_and_delete(_state=None) -> None:
            push()
            self._git("push", "origin", f":refs/heads/{branch}")
            self._git("update-ref", "-d", f"refs/remotes/origin/{branch}")

        def run_field(**fields):
            return lambda state: state["workers"][run_id].update(fields)

        def record_field(**fields):
            return lambda state: state["queue"]["events"][event_id].update(fields)

        def second_holder(state) -> None:
            state["workers"]["run-second"] = {**state["workers"][run_id], "run_id": "run-second"}

        def new_lease(state) -> None:
            state["worker_worktrees"]["leases"][task_id]["workspace_launch_head"] = "b" * 40

        def leave_branch(_state) -> None:
            self._git("checkout", "--detach", cwd=ctx["worktree_path"])

        def nothing(_state) -> None:
            return None

        def new_allocation(state) -> None:
            state["worker_worktrees"]["leases"][task_id][runtime_state.LEASE_ALLOCATION_ID_FIELD] = "wlease-other"

        queue_text = self.event_queue_path.read_text(encoding="utf-8")

        def prune_event(_state) -> None:
            kept = [event for event in self.read_events() if event["event_id"] != event_id]
            self.event_queue_path.write_text("".join(json.dumps(event) + "\n" for event in kept), encoding="utf-8")

        # What ``resume_claude_worker`` leaves: the same run, its id on a later
        # runner's command line, and a new lease.
        later = subprocess.Popen(
            [sys.executable, "-c", "import time; time.sleep(600)", "/later/worker_runner.py", "--run-id", run_id]
        )
        self.addCleanup(later.wait)
        self.addCleanup(later.kill)

        def replaced_process(**fields):
            return run_field(
                pid=later.pid, lease_acquired_at=common.isoformat_utc(datetime.now(UTC)),
                lease_expires_at="2099-01-01T00:00:00Z", **fields,
            )

        real_queue, real_checkout, real_open = supervisor.load_event_queue, worker_workspace._checkout_state, Path.open

        def poll(
            at: str, change, *, activity: str = "complete", unanswered: tuple[str, ...] = (), late: str = "",
            at_last=nothing,
        ) -> tuple[str, bool]:
            """One poll in which ``change`` happens right before the named remote read.

            The last proof does not get the answer named by ``late`` in time, and
            ``at_last`` happens before it.
            """
            state = copy.deepcopy(ctx["state"])
            self.status_path.write_text(board_text, encoding="utf-8")
            self.activity = activity
            last: list[bool] = []
            put_away: list[bool] = []

            def open_then_replace(path: Path, *args, **kwargs):
                handle = real_open(path, *args, **kwargs)
                if last and late == "replaced" and path == self.event_queue_path and not put_away:
                    put_away.append(True)
                    events = self.read_events()
                    runtime_state.replace_event_queue(
                        self.config, original_events=events,
                        retained_events=[event for event in events if event["event_id"] != event_id],
                    )
                return handle

            def in_time(name: str, read):
                def answer(*args, **kwargs):
                    if last and late == name:
                        raise TimeoutError(name)
                    return read(*args, **kwargs)

                return answer

            with (
                mock.patch.object(supervisor, "load_event_queue", in_time("queue", real_queue)),
                mock.patch.object(worker_workspace, "_checkout_state", in_time("checkout", real_checkout)),
                mock.patch.object(Path, "open", open_then_replace),
            ):
                reads, _judged = self._watched_round(
                    state, before={at: lambda: change(state)},
                    after={"recent": lambda: (at_last(state), last.append(True))},
                    unanswered=unanswered,
                )
            self.assertEqual(reads, ["list 1", own_record, "list 2", "recent"])
            self.assertEqual(bool(put_away), late == "replaced")
            observed = "remote_branch_observed_at" in state["worker_worktrees"]["leases"][task_id]
            # Back to a branch nobody ever pushed.
            self.event_queue_path.write_text(queue_text, encoding="utf-8")
            if change is leave_branch:
                self._git("checkout", branch, cwd=ctx["worktree_path"])
            self._forget_pushes(ctx)
            return self.task_record(task_id)["next"], observed

        self.assertEqual(poll("never", nothing), (note, False))
        past = "2020-01-01T00:00:00Z"
        for name, change in (
            ("run lease expired", run_field(lease_expires_at=past)),
            ("queue lease expired", record_field(lease_expires_at=past)),
            ("process exited", run_field(pid=None)),
            # The number of the run's process belongs to another one now.
            ("process number reused", run_field(pid=os.getpid())),
            ("event moved to another run", record_field(run_id="run-other", lease_owner="run-other")),
            ("a second run holds the event", second_holder),
            ("the worktree was leased anew", new_lease),
            ("the lease is another allocation", new_allocation),
            ("the event was pruned", prune_event),
            ("another process under the same run id", replaced_process()),
            ("another process under the same run id, as old as it", run_field(pid=later.pid)),
            ("the run was resumed", run_field(resume_count=1)),
            ("the checkout left the branch", leave_branch),
        ):
            for at in (own_record, "list 2", "recent") if name == "process exited" else ("recent",):
                with self.subTest(name, during=at):
                    self.assertEqual(poll(at, change), (warning, False))
            # Without a record or a second list, the first list stands for a card
            # whose first execution is not proven to go on.
            if name not in {"queue lease expired", "the event was pruned"}:
                continue
            with self.subTest(name, unanswered="list 2"):
                self.assertEqual(
                    poll("recent", change, activity="unreadable", unanswered=("list 2",)), (warning, False)
                )
        # A last proof that ran out of time excuses nothing by what the first one
        # read: the queue must have confirmed the event again. Once it has, a late
        # checkout leaves the card open.
        for late, unanswered, change, left in (
            ("queue", (), nothing, warning),
            ("queue", (), prune_event, warning),
            ("queue", ("list 2",), prune_event, warning),
            # It opened the queue before the event was taken off, and read it in time.
            ("replaced", (), nothing, warning),
            ("replaced", ("list 2",), nothing, warning),
            ("checkout", (), nothing, note),
            ("checkout", (), prune_event, warning),
            ("checkout", ("list 2",), prune_event, warning),
        ):
            with self.subTest("last proof out of time", late=late, unanswered=unanswered, change=change.__name__):
                self.assertEqual(poll("recent", change, unanswered=unanswered, late=late), (left, False))
        # Pushed and deleted at any moment before the record's last answer: it
        # was published, it is gone, and the lease remembers that.
        for at in (own_record, "list 2", "recent"):
            with self.subTest("pushed and deleted", during=at):
                self.assertEqual(poll(at, push_and_delete), (warning, True))
        with self.subTest("pushed and deleted, history unreadable"):
            self.assertEqual(poll(own_record, push_and_delete, activity="unreadable"), (warning, False))
        # Pushed and still there is never called missing, whatever the record says.
        for at in (own_record, "list 2", "recent"):
            for activity in ("complete", "unreadable"):
                with self.subTest("pushed", during=at, activity=activity):
                    seen = at != "recent" or activity == "complete"
                    self.assertEqual(poll(at, push, activity=activity), (note, seen))
        with self.subTest("pushed, and leased anew before origin said so"):
            # Origin and GitHub were asked for the first allocation: the later one learns nothing.
            self.assertEqual(
                poll("recent", lambda state: (push(), new_allocation(state)))[1], False
            )
            self.assertEqual(poll("list 2", push, at_last=new_allocation), (note, False))
        with self.subTest("neither a record nor a second list"):
            self.assertEqual(poll("never", nothing, activity="unreadable", unanswered=("list 2",)), (note, False))

        # The same with nothing simulated: a process that exits while the remote is being read.
        with self.subTest("process exited for real"):
            self.assertEqual(
                poll(
                    "recent",
                    lambda _state: self._terminate_tracked_worker(ctx["pid"], ctx["child_pid"], timeout=5.0),
                ),
                (warning, False),
            )
        self._assert_no_checkout_leakage()

    def test_remote_reads_share_one_deadline_however_many_first_executions_are_live(self) -> None:
        # Every real list that Git reads from a remote for this process and its children
        # goes through this wrapper, whichever helper starts it. `--get-url` reads none.
        calls, hang_from = self.tmp_path / "ls-remote.log", self.tmp_path / "hang-from"
        wrapper = self.bin_dir / "git"
        real_git = shutil.which("git")
        wrapper.write_text(
            "#!/bin/sh\n"
            'case " $* " in *" ls-remote --get-url "*);; *" ls-remote "*)\n'
            f'  echo "$*" >> "{calls}"\n'
            f'  if [ -f "{hang_from}" ] && [ "$(wc -l < "{calls}")" -ge "$(cat "{hang_from}")" ]; then sleep 120; fi;;\n'
            "esac\n"
            f'exec "{real_git}" "$@"\n',
            encoding="utf-8",
        )
        wrapper.chmod(0o755)
        slots = [f"codex_slot_{index}" for index in range(1, 6)]
        self.config["account_pools"]["codex_main"]["max_concurrent"] = len(slots)
        self.config["agents"]["codex"]["worker_slots"] = slots
        for slot in slots[3:]:
            self.config["agents"][slot] = {**self.config["agents"]["codex_slot_1"], "id": slot, "slot_id": slot}
        validated = common.validate_config(copy.deepcopy(self.config), source=self.config_path)
        self.config_path.write_text(json.dumps(validated, indent=2) + "\n", encoding="utf-8")

        note = "Working towards the first push"
        first = self.launch_first_dispatch_before_first_push("T-LIVE-1", progress_note=note)
        state = first["state"]
        live = ["T-LIVE-1"]
        # Cards without a run add no read at all. They are on the board only while
        # it is reconciled: a dispatch round would start the ones in progress.
        dead = [f"T-MISSING-{index}" for index in range(12)]
        real_gh = github_bus.run_gh_process
        real_reconcile = dispatch_engine.reconcile_task_reality
        hang = self.tmp_path / "hang.sh"
        hang.write_text("#!/bin/sh\nsleep 120\n", encoding="utf-8")
        hang.chmod(0o755)
        # The budget covers the local proofs as well as the remote reads, so it is
        # measured from a round that gets its answers on this host; a hung remote
        # sleeps far longer.
        measured: dict[str, Any] = {}

        def reconcile(git_hangs_from: int | None, gh_hangs: bool, *args: Any) -> bool:
            """The real reconcile, with its own remote reads slow and counted."""
            calls.write_text("", encoding="utf-8")
            self.activity_reads.clear()
            hung_gh: list[float] = []

            def gh(gh_args: list[str], *, timeout_seconds: float, **kwargs: Any) -> Any:
                if not gh_hangs:
                    return real_gh(gh_args, timeout_seconds=timeout_seconds, **kwargs)
                hung_gh.append(timeout_seconds)
                return subprocess_with_deadline([], timeout_seconds=timeout_seconds, gh_binary=str(hang))

            if git_hangs_from:
                hang_from.write_text(str(git_hangs_from), encoding="utf-8")
            started = time.monotonic()
            try:
                with mock.patch.object(github_bus, "run_gh_process", side_effect=gh):
                    return real_reconcile(*args)
            finally:
                measured.update(
                    seconds=time.monotonic() - started,
                    lists=len(calls.read_text(encoding="utf-8").splitlines()),
                    history=len(hung_gh) if gh_hangs else len(self.activity_reads),
                )
                hang_from.unlink(missing_ok=True)

        subprocess_with_deadline = self.real_run_gh_process
        self._stack.enter_context(
            mock.patch.dict(os.environ, {"PATH": f"{self.bin_dir}{os.pathsep}{os.environ['PATH']}"})
        )
        self.assertEqual(shutil.which("git"), str(wrapper))

        def run_ids() -> dict[str, list[str]]:
            return {
                card: [run for run, worker in state["workers"].items() if worker.get("task_id") == card] for card in live
            }

        def seed_board_with_dead_cards() -> None:
            self.status_path.write_text(board_text, encoding="utf-8")
            self._seed_tasks(
                *(
                    self._make_task(card, status="blocked" if index % 2 else "in_progress")
                    for index, card in enumerate(dead)
                )
            )

        shares: list[int] = []
        real_prove = dispatch_engine._InitialExecutions.prove

        def prove(pass_: Any, task: dict[str, Any], waiting: int) -> Any:
            shares.append(waiting)
            return real_prove(pass_, task, waiting)

        self._stack.enter_context(mock.patch.object(dispatch_engine._InitialExecutions, "prove", prove))
        slowest: dict[tuple[int, str], float] = {}
        for count in (1, 3):
            while len(live) < count:
                card = f"T-LIVE-{len(live) + 1}"
                self._seed_tasks(self._make_task(card, status="todo"))
                live.append(card)
                self.run_dispatch_round(state)
                worker = next(w for w in state["workers"].values() if w.get("task_id") == card)
                self._wait_for_worker_ready(worker, timeout=30.0)
                self.assertEqual(self.task_record(card)["status"], "in_progress")
            board_text = self.status_path.read_text(encoding="utf-8")
            launched = run_ids()
            self.assertEqual([len(runs) for runs in launched.values()], [1] * count)
            progress = {card: self.task_record(card)["next"] for card in live}
            with self.subTest("answering", live=count):
                seed_board_with_dead_cards()
                supervisor.runtime_ai_status.clear_ai_status_caches()
                shares.clear()
                reconcile(None, False, self.config, supervisor.load_status(self.config), state)
                self.assertEqual((measured["lists"], measured["history"]), (2, count + 1))
                for card in live:
                    self.assertEqual(self.task_record(card)["next"], progress[card])
                # Cards without a run have nothing to wait for.
                for card in dead:
                    self.assertEqual(self.task_record(card)["next"], self._exact_missing_branch_warning(card))
                # Nor do they take a part of the time that the others have.
                self.assertEqual(shares[:count], list(range(count, 0, -1)))
                slowest[count, "answering"] = measured["seconds"]
            self.status_path.write_text(board_text, encoding="utf-8")
        with self.subTest("no live run"):
            seed_board_with_dead_cards()
            no_runs = copy.deepcopy(state)
            no_runs["workers"].clear()
            no_runs["worker_worktrees"]["leases"].clear()
            reconcile(None, False, self.config, supervisor.load_status(self.config), no_runs)
            self.assertEqual((measured["lists"], measured["history"]), (2, 0))
            for card in (*live, *dead):
                self.assertEqual(self.task_record(card)["next"], self._exact_missing_branch_warning(card))
            self.status_path.write_text(board_text, encoding="utf-8")
        # A whole tick with three live executions: the history hangs, and so does the
        # remote from the second list on. A hung read spends its card's share, the next
        # card has its own, and the tick still starts new work and stamps its heartbeat.
        budget = min(40.0, max(7.0, 6 * slowest[len(live), "answering"]))
        control = "T-NEXT"
        self._seed_tasks(
            self._make_task(control, status="todo"), *(self._make_task(card, status="blocked") for card in dead)
        )
        state.pop("task_reality_reconciled_at", None)
        runtime_state.save_runtime_state(self.config, state)
        started_at = datetime.now(UTC).replace(microsecond=0)
        measured.clear()
        with (
            mock.patch.object(dispatch_engine, "TASK_REALITY_RECHECK_BUDGET_SECONDS", budget),
            mock.patch.object(
                dispatch_engine, "reconcile_task_reality", side_effect=functools.partial(reconcile, 2, True)
            ) as slow,
        ):
            after, _capture, _reconciled = self._run_supervisor_boot_cycle()
        self.assertEqual(slow.call_count, 1)
        self.assertEqual((measured["lists"], measured["history"]), (2, len(live) + 1))
        slowest[len(live), "history and second list hang in a tick"] = measured["seconds"]
        print("reconcile seconds:", {f"{count} live, {name}": round(value, 1) for (count, name), value in slowest.items()})
        for (count, name), seconds in slowest.items():
            with self.subTest("bounded", live=count, remote=name):
                # The budget, and the local reads of a loaded host on top of it.
                self.assertLess(seconds, budget + max(6.0, 4 * slowest[count, "answering"]))
        for card in live:
            self.assertEqual(self.task_record(card)["next"], progress[card])
        for card in dead:
            self.assertEqual(self.task_record(card)["next"], self._exact_missing_branch_warning(card))
        started = [run for run in after["workers"].values() if run.get("task_id") == control]
        self.assertEqual([run["status"] for run in started], ["running"])
        self.assertGreaterEqual(runtime_state._proven_time(after["supervisor"]["last_heartbeat_at"]), started_at)
        state = after
        self.assertEqual(run_ids(), launched)
        self._wait_for_worker_ready(started[0], timeout=30.0)
        self._cleanup_active_workers(timeout=5.0)
        self._assert_no_checkout_leakage()

    def test_a_published_branch_that_vanished_is_reported_whoever_saw_it(self) -> None:
        note = "Working towards the first push"
        ctx = self.launch_first_dispatch_before_first_push("T-VANISHED", progress_note=note)
        task_id, branch, state = ctx["task_id"], ctx["branch"], ctx["state"]
        warning = self._exact_missing_branch_warning(task_id)
        runtime_state.save_runtime_state(self.config, state)
        old_writer = runtime_state.load_runtime_state(self.config)
        old_watchdog = json.loads(self.state_path.read_text(encoding="utf-8"))
        unseen = copy.deepcopy(state)
        board_text = self.status_path.read_text(encoding="utf-8")

        def assert_no_local_trace() -> None:
            self.assertNotIn(branch, self._remote_heads())
            self.assertEqual(self._git("for-each-ref", f"refs/remotes/origin/{branch}"), "")
            self.assertNotIn(f"branch.{branch}.merge", self._git("config", "--list"))

        # Without `-u` a deletion leaves no upstream, and here no tracking ref.
        self._git("push", "origin", f"HEAD:refs/heads/{branch}", cwd=ctx["worktree_path"])
        self.run_dispatch_round(state, force_reality_due=True)
        self.assertEqual(self.task_record(task_id)["next"], note)
        seen_at = state["worker_worktrees"]["leases"][task_id]["remote_branch_observed_at"]
        self._git("update-ref", "-d", f"refs/remotes/origin/{branch}")
        self._git("push", "origin", f":refs/heads/{branch}")
        assert_no_local_trace()

        # No poll saw it, and GitHub's record cannot say: the branch list did
        # answer twice, so the branch is missing and nothing excuses that.
        for self.activity in ("unreadable", "empty"):
            self._reality_round(unseen)
            self.assertEqual(self.task_record(task_id)["next"], warning)
            self.assertNotIn("remote_branch_observed_at", unseen["worker_worktrees"]["leases"][task_id])
            self.status_path.write_text(board_text, encoding="utf-8")

        # GitHub's record still knows it. That answer is kept on the lease like a
        # poll's own sight, so it survives older snapshots, a reload and the
        # record becoming unreadable or empty afterwards.
        self.activity = "complete"
        self._reality_round(unseen)
        self.assertEqual(self.task_record(task_id)["next"], warning)
        learned_at = unseen["worker_worktrees"]["leases"][task_id]["remote_branch_observed_at"]
        first_save = self.state_path.read_text(encoding="utf-8")
        runtime_state.save_runtime_state(self.config, unseen)
        runtime_state.save_runtime_state(self.config, copy.deepcopy(old_writer))
        supervisor_watchdog.enter_watchdog_safe_mode(
            self.config, copy.deepcopy(old_watchdog), datetime.now(UTC), {"safe_mode_seconds": 60}, "fixture"
        )
        for self.activity in ("unreadable", "empty"):
            self.status_path.write_text(board_text, encoding="utf-8")
            learned = runtime_state.load_runtime_state(self.config)
            self.assertEqual(
                learned["worker_worktrees"]["leases"][task_id]["remote_branch_observed_at"], learned_at
            )
            self.activity_reads.clear()
            self._reality_round(learned)
            self.assertEqual(self.task_record(task_id)["next"], warning)
            self.assertEqual(self.activity_reads, [])
        self.state_path.write_text(first_save, encoding="utf-8")

        # A poll saw it: older snapshots saved afterwards do not take that back.
        self.status_path.write_text(board_text, encoding="utf-8")
        runtime_state.save_runtime_state(self.config, state)
        runtime_state.save_runtime_state(self.config, old_writer)
        supervisor_watchdog.enter_watchdog_safe_mode(
            self.config, old_watchdog, datetime.now(UTC), {"safe_mode_seconds": 60}, "fixture"
        )
        reloaded = runtime_state.load_runtime_state(self.config)
        self.assertEqual(reloaded["worker_worktrees"]["leases"][task_id]["remote_branch_observed_at"], seen_at)
        self.activity = "unreadable"
        self.run_dispatch_round(reloaded, force_reality_due=True)
        self.assertEqual(self.task_record(task_id)["next"], warning)
        self.assertEqual(reloaded["workers"][ctx["run_id"]]["status"], "running")
        self.assertEqual([e["event_id"] for e in self.read_events()], [ctx["event_id"]])
        self._terminate_tracked_worker(ctx["pid"], ctx["child_pid"], timeout=5.0)
        self._assert_no_checkout_leakage()

    def test_boot_requeue_of_the_same_event_is_a_takeover_not_a_first_execution(self) -> None:
        ctx = self.launch_first_dispatch_before_first_push("T-REQUEUED")
        task_id, event_id, first_run_id = ctx["task_id"], ctx["event_id"], ctx["run_id"]
        warning = self._exact_missing_branch_warning(task_id)
        blocked_id = "T-REQUEUED-BLOCKED"
        self._seed_tasks(self._make_task(blocked_id, status="in_progress"))
        self._git("push", "origin", f"HEAD:refs/heads/task/{blocked_id}")
        self.run_ai_status("Codex", "blocker", blocked_id, "Awaiting an operator", "Human/Ops")
        kept_fields = ("status", "owner", "reviewer", "branch", "next", "waiting_for")
        blocked_record = {key: self.task_record(blocked_id)[key] for key in kept_fields}
        open_blockers = self.read_board()["blockers"]

        # The first run is gone from the history; its started event is not.
        runtime_state.save_runtime_state(self.config, ctx["state"])
        self._terminate_tracked_worker(ctx["pid"], ctx["child_pid"], timeout=5.0)
        raw = json.loads(self.state_path.read_text(encoding="utf-8"))
        raw["workers"].pop(first_run_id)
        self.state_path.write_text(json.dumps(raw), encoding="utf-8")

        state, _capture, reconciled = self._run_supervisor_boot_cycle()
        self.assertTrue(reconciled)
        runs = [run for run in state["workers"].values() if run.get("task_id") == task_id]
        self.assertEqual(len(runs), 1)
        second = runs[0]
        child_pid = self._wait_for_worker_ready(second, timeout=30.0)
        self.assertNotEqual(second["run_id"], first_run_id)
        # The run itself looks like a first one: same todo event, no parent run.
        self.assertEqual((second["queue_event_id"], second.get("parent_run_id")), (event_id, None))
        self.assertEqual(second["request_snapshot"]["reason"], "owned_ready_dispatch")
        record = state["queue"]["events"][event_id]
        self.assertEqual((record["status"], record["run_id"], record["attempt_count"]), ("started", second["run_id"], 2))
        self.assertTrue(record["requeued_at"])

        # A second boot and two more polls start nothing and lose no blocker.
        self._run_supervisor_boot_cycle()
        for _ in range(2):
            state = runtime_state.load_runtime_state(self.config)
            supervisor.poll_workers(self.config, state, provider_report=self.PROVIDER_REPORT)
            self.run_dispatch_round(state, force_reality_due=True)
            runtime_state.save_runtime_state(self.config, state)
            self.assertEqual(self.task_record(task_id)["next"], warning)
            self.assertEqual([e["event_id"] for e in self.read_events()], [event_id])
            self.assertEqual(
                [run["run_id"] for run in state["workers"].values() if run.get("task_id") == task_id],
                [second["run_id"]],
            )
            self.assertEqual(state["queue"]["events"][event_id]["attempt_count"], 2)
            self.assertTrue(supervisor.pid_is_alive(second["pid"]))
            self.assertEqual(self.read_board()["blockers"], open_blockers)
            self.assertEqual({key: self.task_record(blocked_id)[key] for key in kept_fields}, blocked_record)
        self._terminate_tracked_worker(second["pid"], child_pid, timeout=5.0)
        self._assert_no_checkout_leakage()

    def test_each_card_keeps_its_own_verdict_when_a_read_gets_no_answer(self) -> None:
        first = self.launch_first_dispatch_before_first_push("T-FIRST", progress_note="Working towards the first push")
        gone = self.launch_first_dispatch_before_first_push("T-GONE", progress_note="Pushed", state=first["state"])
        state = gone["state"]
        # Published and deleted before any poll looked.
        clone = self.tmp_path / "deleting-clone"
        self._git("clone", self.origin_path, clone, cwd=self.tmp_path)
        self._git("push", "origin", f"HEAD:refs/heads/{gone['branch']}", cwd=gone["worktree_path"])
        self._git("push", "origin", f":refs/heads/{gone['branch']}", cwd=clone)
        submission = {
            "source_base": "a" * 40, "source_head": "b" * 40, "source_authors": ["Codex"], "submitted_by": "Codex",
        }
        self._seed_tasks(
            self._make_task("T-DELIVERED", status="in_progress", review_submission=submission),
            self._make_task("T-NO-RUN", status="in_progress"),
            self._make_task("T-BLOCKED", status="blocked"),
            self._make_task("T-PR-REVIEW", status="review", pr_number=77),
            self._make_task("T-PR-STARTED", status="in_progress", pr_number=78),
        )
        pull_requests = {
            number: {
                "number": number,
                "state": "OPEN",
                "merged": False,
                "headRefName": f"task/renamed-{number}",
                "isCrossRepository": False,
            }
            for number in (77, 78)
        }
        for number in (77, 78):
            self._git("push", "origin", f"HEAD:refs/heads/task/renamed-{number}")
        board = self.status_path.read_text(encoding="utf-8")
        notes = {task["id"]: task["next"] for task in self.read_board()["tasks"]}
        branches = {task["id"]: task["branch"] for task in self.read_board()["tasks"]}
        branch_reads = [f"branch {ctx['branch']}" for ctx in (first, gone)]
        every_read = ["list 1", *branch_reads, "list 2", "recent"]

        gone_now, unknown, unpublished = (False, False), (None, False), (False, True)
        # Only these two are judged by more than the last list that was answered.
        for unanswered, of_first, of_gone, observed in (
            ((), unpublished, gone_now, True),
            # GitHub's record alone shows that one was never published and one was.
            (("list 2",), unpublished, gone_now, True),
            # No proof that the branch was never published: the second list stands.
            (branch_reads, gone_now, gone_now, True),
            (("recent",), gone_now, gone_now, True),
            ((*branch_reads, "recent"), gone_now, gone_now, False),
            # The first list is older than what a live run may have pushed.
            (("list 2", "recent"), unknown, gone_now, True),
            (("list 2", *branch_reads), unknown, gone_now, True),
            (("list 2", *branch_reads, "recent"), unknown, unknown, False),
        ):
            # One lost pull request says nothing of the other card's.
            for lost in (None, *{(): (77,), ("list 2",): (78,)}.get(tuple(unanswered), ())):
                with self.subTest(unanswered=unanswered, pull_request_lost=lost):
                    self.status_path.write_text(board, encoding="utf-8")
                    after = copy.deepcopy(state)
                    self._pr_record_stub.side_effect = (
                        lambda number, *_args, _lost=lost, **_limits: None if number == _lost else pull_requests[number]
                    )
                    reads, judged = self._watched_round(after, unanswered=unanswered)
                    self.assertEqual(reads, every_read)
                    self.assertEqual(
                        judged,
                        {**dict.fromkeys(notes, gone_now), "T-FIRST": of_first, "T-GONE": of_gone},
                    )
                    for card, note in notes.items():
                        record = self.task_record(card)
                        number = {"T-PR-REVIEW": 77, "T-PR-STARTED": 78}.get(card)
                        if number and number != lost:
                            self.assertEqual((record["branch"], record["next"]), (f"task/renamed-{number}", note))
                            continue
                        self.assertEqual(record["branch"], branches[card])
                        if number:
                            self.assertNotEqual(record["next"], note)
                            continue
                        kept = {"T-FIRST": of_first, "T-GONE": of_gone}.get(card, gone_now) != gone_now
                        self.assertEqual(
                            record["next"], note if kept else self._exact_missing_branch_warning(card), card
                        )
                    leases = after["worker_worktrees"]["leases"]
                    self.assertNotIn("remote_branch_observed_at", leases["T-FIRST"])
                    self.assertEqual("remote_branch_observed_at" in leases["T-GONE"], observed)
        with self.subTest("no list at all"):
            self.status_path.write_text(board, encoding="utf-8")
            self.assertEqual(self._watched_round(copy.deepcopy(state), unanswered=["list 1"]), (["list 1"], {}))
            self.assertEqual(self.status_path.read_text(encoding="utf-8"), board)
        self._reset_pr_stubs()
        self._cleanup_active_workers(timeout=5.0)
        self._assert_no_checkout_leakage()

    def test_a_card_that_cannot_be_read_costs_the_others_nothing(self) -> None:
        """Through the dispatch entry, with two leases, two checkouts and reads that really block."""
        slow = self.launch_first_dispatch_before_first_push("T-A-SLOW", progress_note="Slow disk")
        healthy = self.launch_first_dispatch_before_first_push(
            "T-B-HEALTHY", progress_note="Healthy", state=slow["state"]
        )
        self._seed_tasks(self._make_task("T-C-DELIVERED", status="blocked", pr_number=78))
        self._pr_record_stub.side_effect = lambda number, *_args, **_limits: None
        state, place = healthy["state"], slow["worktree_path"].resolve()
        board = self.status_path.read_text(encoding="utf-8")
        runs = {run_id: worker["pid"] for run_id, worker in state["workers"].items()}
        reading: list[threading.Thread] = []
        real = worktree_cleanliness.git_metadata_source_refusal

        def dispatch_round(of: dict[str, Any]) -> None:
            supervisor.runtime_ai_status.clear_ai_status_caches()
            self.run_dispatch_round(of)

        self.enterContext(mock.patch.object(self, "_reality_round", dispatch_round))
        self.enterContext(mock.patch.object(dispatch_engine, "TASK_REALITY_RECHECK_BUDGET_SECONDS", 12.0))
        marker = runtime_state.REMOTE_BRANCH_OBSERVED_FIELD
        unproven, excused = (False, False), (False, True)
        clone, alias = self.tmp_path / "deleting-clone", self.tmp_path / "origin-by-url.git"
        self._git("clone", self.origin_path, clone, cwd=self.tmp_path)
        alias.symlink_to(self.origin_path)
        spare, added = self.tmp_path / "spare-checkout", self.tmp_path / "added-checkout"
        self._git("worktree", "add", "--detach", spare, cwd=self.repo_root)
        warned = self._exact_missing_branch_warning("T-A-SLOW")
        # A lease that holds something else in the place of a name proves nothing for
        # its own card, whichever it is, and nothing against the other one.
        for field, value in (
            ("task_id", ["T-A-SLOW"]), ("workspace_task_id", {"id": "T-A-SLOW"}), ("repository_id", ["pantheon"]),
        ):
            with self.subTest("malformed lease", field=field):
                self.status_path.write_text(board, encoding="utf-8")
                after = copy.deepcopy(state)
                after["worker_worktrees"]["leases"]["T-A-SLOW"][field] = value
                _reads, judged = self._watched_round(after)
                self.assertEqual(
                    judged, {"T-A-SLOW": unproven, "T-B-HEALTHY": excused, "T-C-DELIVERED": unproven}
                )
                self.assertEqual(self.task_record("T-A-SLOW")["next"], warned)
                self.assertEqual(self.task_record("T-B-HEALTHY")["next"], "Healthy")
                self.assertNotIn(marker, after["worker_worktrees"]["leases"]["T-A-SLOW"])
                self.assertEqual({run_id: worker["pid"] for run_id, worker in after["workers"].items()}, runs)
        queue_text, real_checkout = self.event_queue_path.read_text(encoding="utf-8"), worker_workspace._checkout_state
        both = (slow, healthy)
        # What excuses the slow card ends after it was proven for the last time and while
        # another read is under way: its own process, or the healthy card's checkout or
        # process, or the queue file. All answers are in time and nothing else changes.
        # Wherever the card is on the board, it is missed from then on, the other one is
        # not, and neither starts again.
        real_bytes, real_file_state = Path.read_bytes, runtime_state.event_queue_file_state
        slow_head = Path(state["worker_worktrees"]["leases"]["T-A-SLOW"][
            runtime_state.LEASE_REGISTRATION_IDENTITY_FIELD
        ]["admin"]) / "HEAD"
        spare_head = Path(self._git("rev-parse", "--absolute-git-dir", cwd=spare)) / "HEAD"
        on_branch, detached = slow_head.read_text(encoding="utf-8"), self._git("rev-parse", "HEAD", cwd=place) + "\n"
        names = {ctx["worktree_path"].resolve(): f"checkout of {ctx['task_id']}" for ctx in both}
        names |= {Path(f"/proc/{ctx['pid']}/cmdline"): f"process of {ctx['task_id']}" for ctx in both}
        real_unchanged, real_ended = worker_workspace._checkout_unchanged, dispatch_engine._has_ended
        its_process, moved = Path(f"/proc/{slow['pid']}/cmdline"), place.with_name("moved-away")
        on_origin = f"HEAD:refs/heads/{slow['branch']}"
        # A file that only the slow card's checkout includes, and whose directory is not there either.
        self._git("config", "extensions.worktreeConfig", "true")
        later = self.tmp_path / "later" / "in" / "settings"
        later.parent.parent.mkdir()
        included = f"includeIf.gitdir:{slow_head.parent}.path"
        foreign = f'[remote "origin"]\n\tpushurl = {self.tmp_path / "elsewhere.git"}\n'
        main_settings = self.repo_root / ".git" / "config.worktree"
        main_before = main_settings.read_text(encoding="utf-8") if main_settings.exists() else ""
        real_cdll, real_read, real_watch = ctypes.CDLL, os.read, worker_workspace._FileWatch

        def write_later() -> None:
            later.parent.mkdir(exist_ok=True)
            later.write_text(foreign, encoding="utf-8")

        def watching() -> collections.Counter[str]:
            """How many watches and process handles this process has open."""
            kinds: collections.Counter[str] = collections.Counter()
            for handle in os.listdir("/proc/self/fd"):
                with contextlib.suppress(OSError):
                    leads_to = os.readlink(f"/proc/self/fd/{handle}")
                    kinds.update(kind for kind in ("inotify", "pidfd") if kind in leads_to)
            return kinds

        class Clock(datetime):
            ahead = timedelta()

            @classmethod
            def now(cls, tz=None):
                return datetime.now(tz) + cls.ahead

        def drop_event(gone: str = slow["event_id"]) -> None:
            events = self.read_events()
            runtime_state.replace_event_queue(
                self.config, original_events=events,
                retained_events=[event for event in events if event["event_id"] != gone],
            )

        def lose_push() -> None:
            self._git("push", "origin", f":refs/heads/{slow['branch']}", cwd=clone)
            self._git("update-ref", "-d", f"refs/remotes/origin/{slow['branch']}")

        def expire() -> None:
            Clock.ahead = timedelta(hours=2)

        happens = {
            "run": expire,
            "queue record": expire,
            "event": drop_event,
            "checkout": lambda: slow_head.write_text(detached, encoding="utf-8"),
            "checkout moved": lambda: (place.rename(moved), place.symlink_to(moved)),
            "process": lambda: None,
            # Git lets nobody do this by accident, and lets everybody do it with a flag.
            "another checkout takes the branch": lambda: spare_head.write_text(on_branch, encoding="utf-8"),
            "another checkout is added on the branch": lambda: self._git(
                "worktree", "add", "--force", added, slow["branch"], cwd=self.repo_root
            ),
            "nothing, but the queue is written again": lambda: drop_event(""),
            "nothing, but another checkout is added": lambda: self._git(
                "worktree", "add", "--detach", added, cwd=self.repo_root
            ),
            # It was pushed when all remote reads were over, and the last proof saw the trace.
            "the first push": lose_push,
            "the first push, and the run": lambda: (lose_push(), expire()),
            # The directory comes while the watch is made, the file only now.
            "another origin, by an included file": write_later,
            "another origin, by the main checkout": lambda: main_settings.write_text(foreign, encoding="utf-8"),
            "nothing, but the main checkout is configured": lambda: main_settings.write_text(
                main_before + "[user]\n\tname = Somebody\n", encoding="utf-8"
            ),
            "nothing, but others keep writing": lambda: self._write_unrelated(spare_head.parent, 3000),
            "its own configuration, again and again": lambda: slow_head.with_name("config.worktree").write_text(
                "[user]\n\tname = Somebody\n", encoding="utf-8"
            ),
            # The kernel watches nothing for the slow card, or did not at once.
            "event, unwatched": drop_event,
            "nothing, but it is unwatched at once": lambda: None,
            "the first push, unwatched": lose_push,
        }
        # Each at the last look of that kind in a round in which nothing ends, which the first
        # round of either order counts: nothing that is read later would show it.
        own, others = ("process of T-A-SLOW", "files of T-A-SLOW"), ("process of T-B-HEALTHY", "files of T-B-HEALTHY")
        last: dict[tuple[str, str], int] = {}
        for first, ends, during in (
            *(
                (first, ends, during)
                for first in ("T-A-SLOW", "T-B-HEALTHY")
                for ends, during in (
                    ("nothing", ""), ("event", others[1]), ("the first push", others[0]),
                    ("another origin, by an included file", others[1]),
                    ("another origin, by the main checkout", others[1]),
                    ("nothing, but others keep writing", others[1]), ("event, unwatched", others[1]),
                )
            ),
            ("T-A-SLOW", "nothing, but the main checkout is configured", others[1]),
            ("T-B-HEALTHY", "its own configuration, again and again", own[1]),
            ("T-A-SLOW", "nothing, but it is unwatched at once", others[1]),
            ("T-A-SLOW", "the first push, unwatched", others[0]),
            ("T-A-SLOW", "run", others[1]),
            ("T-A-SLOW", "another checkout takes the branch", others[1]),
            ("T-B-HEALTHY", "another checkout takes the branch", own[1]),
            ("T-B-HEALTHY", "event", own[1]),
            ("T-A-SLOW", "another checkout is added on the branch", own[1]),
            ("T-A-SLOW", "queue record", own[0]),
            ("T-B-HEALTHY", "nothing, but another checkout is added", others[0]),
            ("T-B-HEALTHY", "nothing, but the queue is written again", "checkout of T-B-HEALTHY"),
            ("T-B-HEALTHY", "process", others[1]),
            ("T-A-SLOW", "checkout moved", others[1]),
            ("T-A-SLOW", "the first push, and the run", others[0]),
            ("T-B-HEALTHY", "checkout", "queue file"),
        ):
            with self.subTest("ends for the slow card", first=first, ends=ends, during=during):
                ordered = json.loads(board)
                ordered["tasks"].sort(key=lambda task, _first=first: task["id"] != _first)
                self.write_board(ordered)
                after, looks, armed, ended = copy.deepcopy(state), [], [], []
                Clock.ahead = timedelta()
                for ctx in both:
                    for name, holder in (
                        ("run", after["workers"][ctx["run_id"]]),
                        ("queue record", after["queue"]["events"][ctx["event_id"]]),
                    ):
                        soon = ctx is slow and ends.endswith(name)
                        holder["lease_expires_at"] = common.isoformat_utc(
                            datetime.now(UTC) + timedelta(hours=1 if soon else 3)
                        )
                pushed, before_, handles = ends.startswith("the first push"), watching(), []
                repeats, floods = ends.endswith("again and again"), ends.endswith("keep writing")
                refused, unrelated = [], []

                def arm(_armed=armed, _pushed=pushed) -> None:
                    if _pushed:
                        self._git("push", "origin", on_origin, cwd=place)
                    _armed.append(True)

                def look(
                    name: str, _looks=looks, _armed=armed, _ended=ended, _ends=ends,
                    _at=(first, during), _handles=handles, _repeats=repeats, _before=before_,
                ) -> None:
                    _handles.append(watching() - _before)
                    if not _armed or _ended:
                        if _ended and _repeats and name == _at[1]:
                            happens[_ends]()
                        return
                    _looks.append(name)
                    if name == _at[1] and _looks.count(name) == last[_at]:
                        _ended.append(_ends)
                        happens[_ends]()

                def read_bytes(path, _look=look, _ended=ended):
                    if path == its_process and _ended == ["process"]:
                        raise ProcessLookupError(path)
                    answer = real_bytes(path)
                    if path in names:
                        _look(names[path])
                    return answer

                def has_ended(process, _ended=ended):
                    of = re.search(r"^Pid:\t(\d+)$", Path(f"/proc/self/fdinfo/{process}").read_text(), re.M)
                    return real_ended(process) or (_ended == ["process"] and int(of[1]) == slow["pid"])

                def checkout_state(common_dir, checkout, *args, _look=look, **limits):
                    answer = real_checkout(common_dir, checkout, *args, **limits)
                    _look(names.get(checkout, "elsewhere"))
                    return answer

                def unchanged(seen, _look=look):
                    answer = real_unchanged(seen)
                    _look(names[seen[0].checkout].replace("checkout", "files"))
                    return answer

                def file_state(*args, _look=look, **kwargs):
                    answer = real_file_state(*args, **kwargs)
                    _look("queue file")
                    return answer

                class Kernel:
                    def __init__(self, *args, **kwargs) -> None:
                        self._library = real_cdll(*args, **kwargs)

                    def __getattr__(self, name):
                        return getattr(self._library, name)

                    def inotify_add_watch(self, handle, directory, mask, _armed=armed, _ends=ends) -> int:
                        answer = self._library.inotify_add_watch(handle, directory, mask)
                        if answer < 0 and _armed and _ends.endswith("included file") and directory == os.fsencode(later.parent):
                            later.parent.mkdir(exist_ok=True)
                        return answer

                def file_watch(files, directories=(), _ends=ends, _refused=refused):
                    files = list(files)
                    if "unwatched" in _ends and place / ".git" in files and not (_refused and _ends.endswith("at once")):
                        _refused.append(place)
                        raise OSError(errno.EMFILE, "no more")
                    return real_watch(files, directories)

                def read(handle, size, _ended=ended, _floods=floods, _unrelated=unrelated):
                    answer = real_read(handle, size)
                    if _floods and _ended and "inotify" in os.readlink(f"/proc/self/fd/{handle}"):
                        _unrelated.append(len(answer))
                        self.assertLess(len(_unrelated), 500, "it reads on for as long as others write")
                        self._write_unrelated(spare_head.parent)
                    return answer

                if ends.endswith("included file"):
                    self._git("config", included, later)
                try:
                    with (
                        mock.patch.object(Path, "read_bytes", read_bytes),
                        mock.patch.object(dispatch_engine, "_has_ended", has_ended),
                        mock.patch.object(worker_workspace, "_checkout_state", checkout_state),
                        mock.patch.object(worker_workspace, "_checkout_unchanged", unchanged),
                        mock.patch.object(runtime_state, "event_queue_file_state", file_state),
                        mock.patch.object(ctypes, "CDLL", Kernel),
                        mock.patch.object(worker_workspace, "_FileWatch", file_watch),
                        mock.patch.object(os, "read", read),
                        mock.patch.object(supervisor, "datetime", Clock),
                        mock.patch.object(dispatch_engine, "datetime", Clock),
                        # Nothing blocks here, and some of it takes Git a moment.
                        mock.patch.object(dispatch_engine, "TASK_REALITY_RECHECK_BUDGET_SECONDS", 120.0),
                    ):
                        for round_, hooks in enumerate(({"recent": arm}, None), 1):
                            _reads, judged = self._watched_round(after, after=hooks)
                            if not during and round_ == 1:
                                last.update(((first, name), looks.count(name)) for name in looks)
                            self.assertEqual(ended, [ends] if during else [], looks)
                            # The push came after both lists: no list says that it did not happen. That it
                            # is gone again, the next round reads.
                            of_slow = (
                                excused if ends.startswith("nothing")
                                else (None, False) if (pushed and round_ == 1) or repeats else unproven
                            )
                            # Where the main checkout leads counts for both.
                            of_healthy = unproven if ends == "another origin, by the main checkout" else excused
                            of_delivered = (None, False) if ends == "another origin, by the main checkout" else unproven
                            self.assertEqual(
                                judged, {"T-A-SLOW": of_slow, "T-B-HEALTHY": of_healthy, "T-C-DELIVERED": of_delivered}
                            )
                            self.assertEqual(
                                self.task_record("T-A-SLOW")["next"], warned if of_slow == unproven else "Slow disk"
                            )
                            self.assertEqual(
                                self.task_record("T-B-HEALTHY")["next"],
                                "Healthy" if of_healthy == excused
                                else self._exact_missing_branch_warning("T-B-HEALTHY"),
                            )
                            # One watch and one process a card, however often it is proven anew.
                            self.assertLessEqual(max(seen["inotify"] for seen in handles), 2)
                            self.assertLessEqual(max(seen["pidfd"] for seen in handles), 2)
                            self.assertEqual(watching(), before_)
                            self.assertEqual(bool(refused), "unwatched" in ends)
                            # More than one batch, and it came to an end.
                            self.assertEqual(len(unrelated) > 1, floods)
                            self.assertEqual(
                                marker in after["worker_worktrees"]["leases"]["T-A-SLOW"],
                                ends in {"the first push", "the first push, unwatched"} and round_ == 2,
                            )
                            self.assertEqual(
                                {run_id: worker["pid"] for run_id, worker in after["workers"].items()}, runs
                            )
                            self.assertEqual(
                                [event["event_id"] for event in self.read_events()],
                                [ctx["event_id"] for ctx in both if ctx is not slow or not ends.startswith("event")],
                            )
                finally:
                    slow_head.write_text(on_branch, encoding="utf-8")
                    slow_head.with_name("config.worktree").unlink(missing_ok=True)
                    spare_head.write_text(detached, encoding="utf-8")
                    self.event_queue_path.write_text(queue_text, encoding="utf-8")
                    main_settings.write_text(main_before, encoding="utf-8")
                    shutil.rmtree(later.parent, ignore_errors=True)
                    if ends.endswith("included file"):
                        self._git("config", "--unset", included)
                    if moved.exists():
                        place.unlink()
                        moved.rename(place)
                    if added.exists():
                        self._git("worktree", "remove", "--force", added, cwd=self.repo_root)
                    if pushed:
                        self._forget_pushes(slow)
        for name, published, stuck_from, of_slow in (
            ("before anything is proven", False, "list 1", (False, False)),
            ("before the last proof", False, "recent", (None, False)),
            ("its files, once it was proven for the last time", False, "recent", (None, False)),
            ("its process, before anything is proven", False, "list 1", unproven),
            ("its process, before the last proof", False, "recent", unproven),
            # It saw the trace of a push and came back while the healthy card was read, when its
            # event was gone: nobody was waiting for that answer any more.
            ("its trace, in front", False, "recent", unproven),
            ("its trace, behind", False, "recent", unproven),
            # Last, as its lease remembers it.
            ("published", True, "list 1", (True, False)),
        ):
            with self.subTest(name):
                self._forget_pushes(slow)
                self.status_path.write_text(board, encoding="utf-8")
                after, release = copy.deepcopy(state), threading.Event()
                process, files = name.startswith("its process"), name.startswith("its files")
                traced, tracking = name.startswith("its trace"), f"refs/remotes/origin/{slow['branch']}"
                if traced:
                    ordered, behind = json.loads(board), name.endswith("behind")
                    ordered["tasks"].sort(key=lambda task, _last=behind: (task["id"] == "T-A-SLOW") == _last)
                    self.write_board(ordered)
                if published:
                    self._git("push", alias.as_uri(), f"HEAD:refs/heads/{slow['branch']}", cwd=place)
                    self.assertEqual(self._git("for-each-ref", f"refs/remotes/origin/{slow['branch']}"), "")
                armed: list[bool] = []
                asked: list[Path] = []

                def arm_late(_armed=armed, _traced=traced, _tracking=tracking) -> None:
                    if _traced:
                        self._git("update-ref", _tracking, "HEAD", cwd=place)
                    _armed.append(True)

                def block(_armed=armed, _release=release) -> None:
                    if _armed and threading.current_thread() not in reading:
                        reading.append(threading.current_thread())
                        _release.wait(60)

                def checkout_state(
                    common_dir, checkout, *args, _asked=asked, _traced=traced, _armed=armed, _block=block, **limits
                ):
                    answer = real_checkout(common_dir, checkout, *args, **limits)
                    if _traced and _armed and checkout == place:
                        _asked.append(checkout)
                        if len(_asked) == 2:
                            _block()
                    return answer

                def meanwhile(checkout, _release=release, _traced=traced) -> None:
                    if _traced and reading and checkout != place and not _release.is_set():
                        _release.set()
                        reading[0].join(60)
                        drop_event()

                def refusal(cwd, _block=block, _other=process or files or traced, _meanwhile=meanwhile, **kwargs):
                    _meanwhile(Path(cwd).resolve())
                    if not _other and Path(cwd).resolve() == place:
                        _block()
                    return real(cwd, **kwargs)

                def read_bytes(path, _block=block, _process=process):
                    if _process and path == its_process:
                        _block()
                    return real_bytes(path)

                def unchanged(seen, _block=block, _files=files, _meanwhile=meanwhile):
                    _meanwhile(seen[0].checkout)
                    if _files and seen[0].checkout == place:
                        _block()
                    return real_unchanged(seen)

                reading.clear()
                handles_before = watching()
                try:
                    with (
                        mock.patch.object(worktree_cleanliness, "git_metadata_source_refusal", refusal),
                        mock.patch.object(worker_workspace, "git_metadata_source_refusal", refusal),
                        mock.patch.object(worker_workspace, "_checkout_unchanged", unchanged),
                        mock.patch.object(worker_workspace, "_checkout_state", checkout_state),
                        mock.patch.object(Path, "read_bytes", read_bytes),
                        # It has to get as far as the trace before its time is over.
                        mock.patch.object(
                            dispatch_engine, "TASK_REALITY_RECHECK_BUDGET_SECONDS", 30.0 if traced else 12.0
                        ),
                    ):
                        started = time.monotonic()
                        _reads, judged = self._watched_round(
                            after, after={stuck_from: arm_late}
                        )
                        spent = time.monotonic() - started
                        self.assertLess(spent, 40.0)
                        # That a branch is on origin is known without its checkout.
                        self.assertEqual(len(reading), 0 if published else 1)
                        self.assertEqual(
                            judged, {"T-A-SLOW": of_slow, "T-B-HEALTHY": excused, "T-C-DELIVERED": unproven}
                        )
                finally:
                    release.set()
                    for thread in reading:
                        thread.join(60)
                        self.assertFalse(thread.is_alive())
                    if traced:
                        self._git("update-ref", "-d", tracking)
                # What came too late kept nothing open.
                self.assertEqual(watching(), handles_before)
                if traced:
                    self.assertNotIn(slow["event_id"], [event["event_id"] for event in self.read_events()])
                    self.event_queue_path.write_text(queue_text, encoding="utf-8")
                self.assertEqual(self.task_record("T-B-HEALTHY")["next"], "Healthy")
                self.assertEqual(self.task_record("T-A-SLOW")["next"], warned if of_slow == unproven else "Slow disk")
                self.assertIn("could not be verified", self.task_record("T-C-DELIVERED")["next"])
                # What origin said is remembered at once, whoever saves after this round.
                self.assertEqual(marker in after["worker_worktrees"]["leases"]["T-A-SLOW"], published)
                runtime_state.save_runtime_state(self.config, state)
                old_writer = runtime_state.load_runtime_state(self.config)
                runtime_state.save_runtime_state(self.config, after)
                runtime_state.save_runtime_state(self.config, old_writer)
                after = runtime_state.load_runtime_state(self.config)
                if published:
                    self._git("push", "origin", f":refs/heads/{slow['branch']}", cwd=clone)
                # Gone again: nothing that a next round cannot read makes that doubtful.
                self.activity = "unreadable" if published else "complete"
                _reads, judged = self._watched_round(after, unanswered=("list 2",) if published else ())
                self.activity = "complete"
                self.assertEqual(judged["T-A-SLOW"], unproven if published else excused)
                self.assertEqual(
                    self.task_record("T-A-SLOW")["next"], warned if published or of_slow == unproven else "Slow disk"
                )
                self.assertEqual(judged["T-B-HEALTHY"], (None, False) if published else excused)
                leases = after["worker_worktrees"]["leases"]
                self.assertEqual(marker in leases["T-A-SLOW"], published)
                self.assertNotIn(marker, leases["T-B-HEALTHY"])
                self.assertEqual({run_id: worker["pid"] for run_id, worker in after["workers"].items()}, runs)
        self._reset_pr_stubs()
        self._cleanup_active_workers(timeout=5.0)
        self._assert_no_checkout_leakage()

    def test_a_watched_process_has_ended_once_it_exits_whoever_collects_it(self) -> None:
        with subprocess.Popen(["sleep", "60"]) as process:
            with dispatch_engine._watched_process(process.pid) as handle:
                self.assertFalse(dispatch_engine._has_ended(handle))
                process.kill()
                os.waitid(os.P_PID, process.pid, os.WEXITED | os.WNOWAIT)
                self.assertTrue(dispatch_engine._has_ended(handle))
                process.wait()
                self.assertTrue(dispatch_engine._has_ended(handle))
        with dispatch_engine._watched_process(process.pid) as handle:
            self.assertIsNone(handle)
            self.assertTrue(dispatch_engine._has_ended(handle))

    def test_a_file_watch_reports_every_change_on_the_way_to_a_file_and_no_other(self) -> None:
        place = self.tmp_path / "watched"
        settings, absent, whole = place / "in" / "settings", place / "later" / "settings", place / "whole"
        settings.parent.mkdir(parents=True)
        whole.mkdir()
        target = self.tmp_path / "target"
        link, between = place / "in" / "link", self.tmp_path / "between"
        between.symlink_to(target)
        link.symlink_to(between)

        def fill() -> None:
            settings.write_text("one", encoding="utf-8")
            target.write_text("one", encoding="utf-8")

        def put_back() -> None:
            other = place / "in" / "other"
            other.write_text("one", encoding="utf-8")
            settings.rename(other)
            other.rename(settings)

        for name, change, reported in (
            ("nothing", lambda: None, False),
            ("only read", lambda: settings.read_text(encoding="utf-8"), False),
            ("a file beside it", lambda: (place / "in" / "beside").write_text("x", encoding="utf-8"), False),
            ("written", lambda: settings.write_text("two", encoding="utf-8"), True),
            ("moved away and back", put_back, True),
            ("removed", settings.unlink, True),
            ("what a link leads to", lambda: target.write_text("two", encoding="utf-8"), True),
            ("a link on the way there", lambda: (between.unlink(), between.symlink_to(target)), True),
            ("a directory above it, moved", lambda: place.rename(self.tmp_path / "moved"), True),
            ("one that was not there", lambda: (absent.parent.mkdir(), absent.write_text("x", encoding="utf-8")), True),
            ("an entry of a whole directory", lambda: (whole / "entry").mkdir(), True),
        ):
            with self.subTest(name):
                if (self.tmp_path / "moved").exists():
                    (self.tmp_path / "moved").rename(place)
                fill()
                with contextlib.closing(worker_workspace._FileWatch([settings, link, absent], [whole])) as watch:
                    self.assertFalse(watch.changed())
                    change()
                    self.assertEqual(watch.changed(), reported)
                    self.assertEqual(watch.changed(), reported)
        # One that comes too late is closed when it comes, whether anybody collects garbage or not.
        late, made = threading.Event(), []

        def slowly() -> worker_workspace._FileWatch:
            watch = worker_workspace._FileWatch([settings])
            made.append(watch._handle)
            late.wait(30)
            return watch

        gc.disable()
        try:
            # Not ``assertRaises``: that clears the very frames which could keep it.
            try:
                worktree_cleanliness.call_before(time.monotonic() + 0.5, slowly, name="a late watch")
                self.fail("it was waited for")
            except TimeoutError:
                pass
            waiting = worktree_cleanliness._LATE_CALLS["a late watch"]
            os.fstat(made[0])
            late.set()
            waiting.join(30)
            with self.assertRaises(OSError):
                os.fstat(made[0])
        finally:
            gc.enable()
        # What was not read in time may be a change. Without anything to read there is none.
        with contextlib.closing(worker_workspace._FileWatch([settings])) as watch:
            self.assertFalse(watch.changed(time.monotonic() - 1))
            (place / "in" / "beside").write_text("y", encoding="utf-8")
            self.assertTrue(watch.changed(time.monotonic() - 1))

    def test_git_never_follows_what_changed_in_a_checkout_after_it_was_read(self) -> None:
        ctx = self.launch_first_dispatch_before_first_push("T-SWITCHED", progress_note="Working")
        checkout = ctx["worktree_path"].resolve()
        admin = Path(ctx["state"]["worker_worktrees"]["leases"]["T-SWITCHED"][
            runtime_state.LEASE_REGISTRATION_IDENTITY_FIELD
        ]["admin"])
        elsewhere = self.tmp_path / "elsewhere"
        elsewhere.write_text("[core]\n", encoding="utf-8")
        protected = self.tmp_path / "tests" / "sources" / "x"
        protected.parent.mkdir(parents=True)
        protected.write_text("[core]\n", encoding="utf-8")
        shared = self.repo_root / ".git" / "config"
        real_trace, real_git = dispatch_engine._local_origin_publication_trace, subprocess.run

        def alias(path: Path):
            return lambda: (path.unlink(missing_ok=True), path.symlink_to(elsewhere))

        def rewritten(path: Path, text: str):
            return lambda: path.write_text(text, encoding="utf-8")

        for name, path, change in (
            ("configuration", admin / "config.worktree", alias(admin / "config.worktree")),
            ("HEAD", admin / "HEAD", alias(admin / "HEAD")),
            ("another branch", admin / "HEAD", rewritten(admin / "HEAD", "ref: refs/heads/dev\n")),
            ("common directory", admin / "commondir", rewritten(admin / "commondir", str(self.origin_path) + "\n")),
            ("link", checkout / ".git", alias(checkout / ".git")),
            (
                "protected include", shared,
                rewritten(shared, shared.read_text(encoding="utf-8") + f"[include]\n\tpath = {protected}\n"),
            ),
        ):
            for proof in (1, 2) if name == "configuration" else (2,):
                with self.subTest(name, proof=proof):
                    before = path.read_bytes() if path.exists() else None
                    traces, asked = [], []

                    def trace(place, *args, _change=change, _traces=traces, _proof=proof, **kwargs):
                        found = real_trace(place, *args, **kwargs)
                        _traces.append(found)
                        if len(_traces) == _proof:
                            _change()
                        return found

                    def git(command, *args, _traces=traces, _asked=asked, _proof=proof, **kwargs):
                        here = Path(kwargs.get("cwd") or ".").resolve() == checkout
                        if len(_traces) >= _proof and command[:1] == ["git"] and here:
                            _asked.append(command)
                        return real_git(command, *args, **kwargs)

                    try:
                        with (
                            mock.patch.object(dispatch_engine, "_local_origin_publication_trace", trace),
                            mock.patch.object(subprocess, "run", git),
                        ):
                            _reads, judged = self._watched_round(copy.deepcopy(ctx["state"]))
                    finally:
                        path.unlink(missing_ok=True)
                        if before is not None:
                            path.write_bytes(before)
                    self.assertEqual(asked, [])
                    self.assertEqual(len(traces), proof)
                    self.assertEqual(judged, {"T-SWITCHED": (False, False)})
        self._cleanup_active_workers(timeout=5.0)
        self._assert_no_checkout_leakage()

    def test_pushes_and_deletions_around_the_reads_of_two_checkouts(self) -> None:
        note, other_note = "Working towards the first push", "Another first push"
        ctx = self.launch_first_dispatch_before_first_push("T-PUSHING", progress_note=note)
        other = self.launch_first_dispatch_before_first_push(
            "T-OTHER", progress_note=other_note, state=ctx["state"]
        )
        # Always missing: what the round learns of it must not depend on the others.
        self._seed_tasks(self._make_task("T-NO-RUN", status="in_progress"))
        board = self.status_path.read_text(encoding="utf-8")
        branch, state = ctx["branch"], other["state"]
        warning = self._exact_missing_branch_warning(ctx["task_id"])
        clone = self.tmp_path / "other-clone"
        self._git("clone", self.origin_path, clone, cwd=self.tmp_path)
        # Another name of origin: a push to it leaves no trace in the checkout,
        # not even the tracking ref that Git 2.56 updates for a known URL.
        alias = self.tmp_path / "origin-by-url.git"
        alias.symlink_to(self.origin_path)
        real_activity = dispatch_engine._branch_activity

        def observed(after: dict[str, Any], of: dict[str, Any]) -> bool:
            return "remote_branch_observed_at" in after["worker_worktrees"]["leases"][of["task_id"]]

        def push(*pushing: dict[str, Any]) -> None:
            target = alias.as_uri() if mode == "url" else "origin"
            for of in pushing:
                self._git("push", target, f"HEAD:refs/heads/{of['branch']}", cwd=of["worktree_path"])
                traces = self._git("for-each-ref", f"refs/remotes/origin/{of['branch']}", cwd=of["worktree_path"])
                self.assertEqual(bool(traces), mode == "tracking")

        def delete() -> None:
            self._git("push", "origin", f":refs/heads/{branch}", cwd=clone)

        def push_and_delete() -> None:
            push(ctx)
            delete()

        def push_delete_push() -> None:
            push_and_delete()
            push(ctx)

        def delete_later() -> None:
            second = int(time.time())
            while int(time.time()) == second:
                time.sleep(0.02)
            delete()

        def push_both() -> None:
            push(other, ctx)

        # Without the second list, the moment of the first one decides.
        alone = {"unanswered": ["list 2"]}
        alone_cases = (
            ("no second list, pushed after the first", {"after": {"list 1": lambda: push(ctx)}, **alone}, None, note, True, note),
            ("no second list, both pushed after the first", {"after": {"list 1": push_both}, **alone}, None, note, True, note),
            ("no second list, gone after the first", {"after": {"list 1": push_and_delete}, **alone}, None, warning, True, warning),
            ("no second list, gone before the first", {"before": {"list 1": push_and_delete}, **alone}, None, warning, True, warning),
            ("no second list, gone before the first, pushed earlier", {"before": {"list 1": push_and_delete}, **alone}, -5, warning, True, warning),
            ("no second list, gone before the first, pushed in its second", {"before": {"list 1": push_and_delete}, **alone}, 1, note, True, warning),
        )
        cases = (
            *alone_cases,
            ("pushed before the second list", {"before": {"list 2": lambda: push(ctx)}}, None, note, True, note),
            ("pushed right after it", {"after": {"list 2": lambda: push(ctx)}}, None, note, True, note),
            ("both pushed right after it", {"after": {"list 2": push_both}}, None, note, True, note),
            ("pushed after every read", {"after": {"recent": lambda: push(ctx)}}, None, note, False, note),
            ("gone before it", {"before": {"list 2": push_and_delete}}, None, warning, True, warning),
            ("gone after it", {"after": {"list 2": push_and_delete}}, None, warning, True, warning),
            ("on it, gone in a later second", {"before": {"list 2": lambda: push(ctx), "recent": delete_later}}, None, warning, True, warning),
            # The list shows the last push; GitHub's record has come as far as the deletion.
            ("on it, pushed again after a deletion", {"before": {"list 2": push_delete_push}}, "deletion", note, True, note),
            # An update that is not described in full is no deletion, and no publication either.
            *(
                (f"{where}, {what}", hooks, {field: value}, now, where == "on it", then)
                for where, hooks, now, then in (
                    ("on it", {"before": {"list 2": lambda: push(ctx)}}, note, note),
                    ("not on it", {"before": {"list 2": push_and_delete}}, warning, warning),
                )
                for what, field, value in (
                    ("no commit named", "after", None),
                    ("no commit's name", "after", "0" * 39 + "g"),
                    ("unknown kind", "activity_type", "something_new"),
                    ("deletion that names a commit", "activity_type", "branch_deletion"),
                )
                # Each where it could pass for the other outcome.
                if (where == "on it") == (field == "activity_type")
            ),
            # Nothing read before says so, and the next round does.
            ("gone after every read", {"after": {"recent": push_and_delete}}, None, note, False, warning),
            # GitHub does not show the deletion yet. A push in a second before
            # the list's was there to be listed; one in the same may not have been.
            ("gone before it, pushed earlier", {"before": {"list 2": push_and_delete}}, -5, warning, True, warning),
            ("gone before it, pushed in its second", {"before": {"list 2": push_and_delete}}, 1, note, True, warning),
            # One that GitHub had named before the list was asked for came before it.
            ("gone before it, seen pushed in its second", {"before": {f"branch {branch}": lambda: push(ctx), "list 2": delete}}, 1, warning, True, warning),
        )
        for mode, (name, hooks, activity, now, seen, then) in itertools.product(("url", "narrow refspec", "tracking"), cases):
            # A push by URL leaves no trace, so it meets every case; the others
            # differ from it only by what the last proof finds in the checkout.
            if mode != "url" and name not in {"pushed right after it", "gone before it", "gone after it"}:
                continue
            with self.subTest(name, mode=mode):
                fetched = "dev" if mode == "narrow refspec" else "*"
                self._git("config", "remote.origin.fetch", f"+refs/heads/{fetched}:refs/remotes/origin/{fetched}")
                self._forget_pushes(ctx, other)
                self.status_path.write_text(board, encoding="utf-8")
                after = copy.deepcopy(state)

                def recorded_so_far(*args, _shown=activity, **kwargs):
                    """GitHub's record without the newest updates, as it is a moment after them."""
                    shown = []
                    for update in real_activity(*args, **kwargs):
                        if update["ref"] == f"refs/heads/{branch}":
                            if (update["activity_type"] == "branch_deletion") != (_shown == "deletion"):
                                continue
                            if isinstance(_shown, int):
                                at = runtime_state._proven_time(update["timestamp"]) + timedelta(seconds=_shown)
                                update["timestamp"] = common.isoformat_utc(at)
                            elif isinstance(_shown, dict):
                                update.update(_shown)
                        shown.append({key: value for key, value in update.items() if value is not None})
                    return shown

                with (
                    contextlib.nullcontext() if activity is None
                    else mock.patch.object(dispatch_engine, "_branch_activity", side_effect=recorded_so_far)
                ):
                    reads, judged = self._watched_round(after, **hooks)
                self.assertEqual(len(reads), 5)
                other_pushed = "both pushed" in name
                self.assertEqual(self.task_record(ctx["task_id"])["next"], now)
                self.assertEqual(observed(after, ctx), seen)
                self.assertEqual(judged["T-OTHER"], (None, False) if other_pushed else (False, True))
                self.assertEqual(observed(after, other), other_pushed)
                self._reality_round(after)
                self.assertEqual(self.task_record(ctx["task_id"])["next"], then)
                self.assertTrue(observed(after, ctx))
                if name == "pushed right after it":
                    delete()
                    self._reality_round(after)
                    self.assertEqual(self.task_record(ctx["task_id"])["next"], warning)
                self.assertEqual(self.task_record("T-OTHER")["next"], other_note)
                self.assertEqual(
                    self.task_record("T-NO-RUN")["next"], self._exact_missing_branch_warning("T-NO-RUN")
                )

        # A push with a trace while GitHub's record cannot be read: whether it
        # came before the second list cannot be told now, and can in the next round.
        self._forget_pushes(ctx, other)
        self.status_path.write_text(board, encoding="utf-8")
        after = copy.deepcopy(state)
        self.activity = "unreadable"
        _reads, judged = self._watched_round(after, before={"list 2": push_and_delete})
        self.assertEqual(judged["T-PUSHING"], (None, False))
        self.assertEqual(self.task_record("T-PUSHING")["next"], note)
        self._reality_round(after)
        self.assertEqual(self.task_record("T-PUSHING")["next"], warning)
        self._forget_pushes(ctx, other)
        self._cleanup_active_workers(timeout=5.0)
        self._assert_no_checkout_leakage()

    def test_a_push_while_the_last_proof_reads_the_checkout_preserves_progress(self) -> None:
        note = "Working towards the first push"
        ctx = self.launch_first_dispatch_before_first_push("T-LAST-PROOF", progress_note=note)
        other = self.launch_first_dispatch_before_first_push("T-BESIDE", progress_note="Beside", state=ctx["state"])
        task_id, branch, checkout = ctx["task_id"], ctx["branch"], ctx["worktree_path"]
        warning = self._exact_missing_branch_warning(task_id)
        real_trace = dispatch_engine._local_origin_publication_trace

        def dispatch_round(of: dict[str, Any]) -> None:
            supervisor.runtime_ai_status.clear_ai_status_caches()
            self.run_dispatch_round(of)

        self.enterContext(mock.patch.object(self, "_reality_round", dispatch_round))
        queue_text, shared = self.event_queue_path.read_text(encoding="utf-8"), self.repo_root / ".git" / "config"
        settings, tracking = shared.read_text(encoding="utf-8"), f"refs/remotes/origin/{branch}"
        open_, excused, missing = (None, False), (False, True), (False, False)
        for first, moment, proof, options, before, kept, now in (
            (task_id, "before", 1, (), note, True, open_),
            (task_id, "after", 1, ("-u",), note, True, open_),
            (task_id, "after", 1, (), warning, True, open_),
            # It was there when the first proof read the checkout, and gone with the branch when
            # that read it again. GitHub shows neither yet: nobody can say it never was.
            *((first, "before, and gone again", 0, (), note, True, open_) for first in (task_id, "T-BESIDE")),
            # The checkout led elsewhere for as long as the trace was there. That excuses nothing,
            # and a run that goes on is not said to have pushed nothing either.
            *(
                (first, "before, elsewhere", proof, (), note, kept, open_ if kept else missing)
                for first, proof, kept in (
                    (task_id, 0, False), (task_id, 1, False), (task_id, 1, True), ("T-BESIDE", 1, False)
                )
            ),
        ):
            with self.subTest(first=first, pushed=moment, proof=proof, options=options, before=before, kept=kept):
                self._forget_pushes(ctx)
                board = self.read_board()
                board["tasks"].sort(key=lambda task, _first=first: task["id"] != _first)
                next(task for task in board["tasks"] if task["id"] == task_id)["next"] = before
                next(task for task in board["tasks"] if task["id"] == "T-BESIDE")["next"] = "Beside"
                self.write_board(board)
                state = copy.deepcopy(other["state"])
                runs = {run: worker["pid"] for run, worker in state["workers"].items()}
                traces: list[bool | None] = []
                gone_again, elsewhere = moment.endswith("gone again"), moment.endswith("elsewhere")

                def trace(
                    place, *args, _moment=moment, _options=options, _traces=traces, _proof=proof,
                    _gone=gone_again, _elsewhere=elsewhere, _kept=kept, **kwargs,
                ):
                    here = place == checkout.resolve()
                    racing = here and len(_traces) == _proof
                    if racing and _elsewhere:
                        shared.write_text(settings.replace(str(self.origin_path), "/elsewhere.git"), encoding="utf-8")
                        self._git("update-ref", tracking, "HEAD", cwd=checkout)
                    elif racing and _moment.startswith("before"):
                        self._git("push", *_options, "origin", f"HEAD:refs/heads/{branch}", cwd=checkout)
                    found = real_trace(place, *args, **kwargs)
                    if racing and _moment == "after":
                        self._git("push", *_options, "origin", f"HEAD:refs/heads/{branch}", cwd=checkout)
                    if racing and _gone:
                        self._forget_pushes(ctx)
                    if racing and _elsewhere:
                        shared.write_text(settings, encoding="utf-8")
                        self._git("update-ref", "-d", tracking)
                        if not _kept:
                            events = self.read_events()
                            runtime_state.replace_event_queue(
                                self.config, original_events=events,
                                retained_events=[event for event in events if event["event_id"] != ctx["event_id"]],
                            )
                    if here:
                        _traces.append(found)
                    return found

                with mock.patch.object(dispatch_engine, "_local_origin_publication_trace", side_effect=trace):
                    _reads, judged = self._watched_round(state)
                # The checkout changed under the proof, so it was read once more.
                seen = [False] * proof + [not moment.startswith("after"), not (gone_again or elsewhere)]
                self.assertEqual(traces[: len(seen)], seen)
                self.assertEqual(judged, {task_id: now, "T-BESIDE": excused})
                self.assertEqual(self.task_record(task_id)["next"], warning if now == missing else before)
                _reads, judged = self._watched_round(state)
                self.event_queue_path.write_text(queue_text, encoding="utf-8")
                observed = "remote_branch_observed_at" in state["worker_worktrees"]["leases"][task_id]
                self.assertEqual(observed, not (gone_again or elsewhere))
                self.assertEqual(judged, {task_id: (True, False) if observed else excused if kept else missing, "T-BESIDE": excused})
                self.assertEqual(
                    self.task_record(task_id).get("next"),
                    warning if now == missing else None if before == warning else note,
                )
                self.assertEqual(self.task_record("T-BESIDE")["next"], "Beside")
                self.assertEqual({run: worker["pid"] for run, worker in state["workers"].items()}, runs)
        # When the kernel watches nothing for a card, nobody can say that its first execution goes
        # on, and nothing excuses it. Whether its branch is missing is for origin to say: both
        # lists do, and the first one alone is older than what the run may have pushed.
        self._forget_pushes(ctx)
        real_watch = worker_workspace._FileWatch

        def file_watch(files, directories=()):
            files = list(files)
            if checkout.resolve() / ".git" in files:
                raise OSError(errno.EMFILE, "no more")
            return real_watch(files, directories)

        for unanswered, now in ((("list 2",), open_), ((), missing)):
            with self.subTest("unwatched", unanswered=unanswered):
                board = self.read_board()
                next(task for task in board["tasks"] if task["id"] == task_id)["next"] = note
                self.write_board(board)
                with mock.patch.object(worker_workspace, "_FileWatch", file_watch):
                    _reads, judged = self._watched_round(copy.deepcopy(other["state"]), unanswered=unanswered)
                self.assertEqual(judged, {task_id: now, "T-BESIDE": excused})
                self.assertEqual(self.task_record(task_id)["next"], note if now == open_ else warning)
                self.assertEqual(self.task_record("T-BESIDE")["next"], "Beside")
        self._forget_pushes(ctx)
        self._cleanup_active_workers(timeout=5.0)
        self._assert_no_checkout_leakage()

    def test_failure_during_final_local_tracking_or_upstream_check_denies_exemption(self) -> None:
        note = "Working towards first push"
        ctx = self.launch_first_dispatch_before_first_push("T-FINAL-LOCAL", progress_note=note)
        task_id, branch, run_id = (ctx[key] for key in ("task_id", "branch", "run_id"))
        warning = self._exact_missing_branch_warning(task_id)
        board_text = self.status_path.read_text(encoding="utf-8")
        real_git_output = worker_workspace._git_output

        # Track how many times each local git check executes on a clean round.
        probe_state = copy.deepcopy(ctx["state"])
        clean_counts = {"for-each-ref": 0, "config": 0}

        def count_git(path, *args, **kwargs):
            if args[:1] == ("for-each-ref",) and args[-1] == f"refs/remotes/origin/{branch}":
                clean_counts["for-each-ref"] += 1
            elif args[:1] == ("config",) and args[-1] == f"branch.{branch}.merge":
                clean_counts["config"] += 1
            return real_git_output(path, *args, **kwargs)

        with (
            mock.patch.object(supervisor, "_git_output", side_effect=count_git) as patched,
            mock.patch.object(worker_workspace, "_git_output", patched),
        ):
            self._reality_round(probe_state)
        self.assertEqual(self.task_record(task_id)["next"], note)
        self.assertEqual(clean_counts["config"], 2)
        self.assertEqual(clean_counts["for-each-ref"], clean_counts["config"])
        final_index = clean_counts["config"]

        for label, target_cmd, mutate in (
            ("process exits during final tracking read", "for-each-ref", lambda st: st["workers"][run_id].update(pid=None)),
            ("process exits during final upstream read", "config", lambda st: st["workers"][run_id].update(pid=None)),
        ):
            with self.subTest(label):
                self.status_path.write_text(board_text, encoding="utf-8")
                st = copy.deepcopy(ctx["state"])
                seen = [0]

                def inject(path, *args, target_cmd=target_cmd, mutate=mutate, st=st, seen=seen, **kwargs):
                    result = real_git_output(path, *args, **kwargs)
                    match = (
                        target_cmd == "for-each-ref"
                        and args[:1] == ("for-each-ref",)
                        and args[-1] == f"refs/remotes/origin/{branch}"
                    ) or (
                        target_cmd == "config"
                        and args[:1] == ("config",)
                        and args[-1] == f"branch.{branch}.merge"
                    )
                    if match:
                        seen[0] += 1
                        if seen[0] == final_index:
                            mutate(st)
                    return result

                with (
                    mock.patch.object(supervisor, "_git_output", side_effect=inject) as patched,
                    mock.patch.object(worker_workspace, "_git_output", patched),
                ):
                    self._reality_round(st)
                self.assertEqual(seen[0], final_index)
                self.assertEqual(self.task_record(task_id)["next"], warning)

        # Real process exit during the final upstream read.
        self.status_path.write_text(board_text, encoding="utf-8")
        st_real = copy.deepcopy(ctx["state"])
        seen_real = [0]

        def real_exit_on_final(path, *args, **kwargs):
            result = real_git_output(path, *args, **kwargs)
            if args[:1] == ("config",) and args[-1] == f"branch.{branch}.merge":
                seen_real[0] += 1
                if seen_real[0] == final_index:
                    self._terminate_tracked_worker(ctx["pid"], ctx["child_pid"], timeout=5.0)
            return result

        with (
            mock.patch.object(supervisor, "_git_output", side_effect=real_exit_on_final) as patched,
            mock.patch.object(worker_workspace, "_git_output", patched),
        ):
            self._reality_round(st_real)
        self.assertEqual(seen_real[0], final_index)
        self.assertEqual(self.task_record(task_id)["next"], warning)
        self._assert_no_checkout_leakage()

    def test_updated_branch_list_applies_bidirectionally_to_all_cards(self) -> None:
        note_a = "Card A working"
        note_b = "Card B working"
        ctx_a = self.launch_first_dispatch_before_first_push("T-BIDIR-A", progress_note=note_a)
        ctx_b = self.launch_first_dispatch_before_first_push(
            "T-BIDIR-B", progress_note=note_b, state=copy.deepcopy(ctx_a["state"])
        )
        task_a, branch_a = ctx_a["task_id"], ctx_a["branch"]
        task_b = ctx_b["task_id"]
        warning_a = self._exact_missing_branch_warning(task_a)

        review_id = "T-BIDIR-REVIEW"
        review_branch = f"task/{review_id}"
        review_note = "Awaiting Codex review"
        review_warning = task_reality.unrepairable_summary(
            review_id,
            task_reality.task_reality_findings(
                self._make_task(review_id, status="review", branch=review_branch, next=review_note),
                pull_request=None,
                branch_exists=False,
            ),
        )
        self._seed_tasks(
            self._make_task(review_id, status="review", branch=review_branch, next=review_note)
        )
        base_board = self.status_path.read_text(encoding="utf-8")

        # A was on the first list and is gone from the second, which B asked for:
        # the missing branch is reported, an old warning stays, and A's lease
        # remembers that the branch was seen.
        for initial_a in (warning_a, note_a):
            with self.subTest(direction="A_deleted", initial_a=initial_a):
                self.status_path.write_text(base_board, encoding="utf-8")
                board = self.read_board()
                next(t for t in board["tasks"] if t["id"] == task_a)["next"] = initial_a
                self.write_board(board)
                st = copy.deepcopy(ctx_b["state"])
                with mock.patch.object(
                    dispatch_engine, "_remote_branch_names", side_effect=[{branch_a, "dev"}, {"dev"}]
                ) as mocked:
                    self._reality_round(st)
                self.assertEqual(mocked.call_count, 2)
                self.assertEqual(self.task_record(task_a)["next"], warning_a)
                self.assertIn(
                    runtime_state.REMOTE_BRANCH_OBSERVED_FIELD,
                    st["worker_worktrees"]["leases"][task_a],
                )
                self.assertEqual(self.task_record(task_b)["next"], note_b)

        # A review card's branch that appeared on the second list is not missing.
        with self.subTest(direction="R_pushed"):
            self.status_path.write_text(base_board, encoding="utf-8")
            with mock.patch.object(
                dispatch_engine, "_remote_branch_names", side_effect=[{"dev"}, {review_branch, "dev"}]
            ) as mocked:
                self._reality_round(copy.deepcopy(ctx_b["state"]))
            self.assertEqual(mocked.call_count, 2)
            self.assertNotEqual(self.task_record(review_id)["next"], review_warning)
            self.assertEqual(self.task_record(review_id)["next"], review_note)

        # The second list, which B asked for, gets no answer. A was on the first one
        # and waits for nothing else: its old warning goes, its progress stays.
        for initial_a in (warning_a, note_a):
            with self.subTest(direction="list2_timeout", initial_a=initial_a):
                self.status_path.write_text(base_board, encoding="utf-8")
                board = self.read_board()
                next(t for t in board["tasks"] if t["id"] == task_a)["next"] = initial_a
                self.write_board(board)
                st = copy.deepcopy(ctx_b["state"])
                self.activity = "complete"
                with mock.patch.object(
                    dispatch_engine, "_remote_branch_names", side_effect=[{branch_a, "dev"}, None]
                ) as mocked:
                    self._reality_round(st)
                self.assertEqual(mocked.call_count, 2)
                self.assertEqual(self.task_record(task_a).get("next"), None if initial_a == warning_a else note_a)
                self.assertEqual(self.task_record(task_b)["next"], note_b)
                self.assertIn(
                    runtime_state.REMOTE_BRANCH_OBSERVED_FIELD,
                    st["worker_worktrees"]["leases"][task_a],
                )

        self._terminate_tracked_worker(ctx_b["pid"], ctx_b["child_pid"], timeout=5.0)
        self._terminate_tracked_worker(ctx_a["pid"], ctx_a["child_pid"], timeout=5.0)
        self._assert_no_checkout_leakage()

    def test_untrusted_other_registration_post_list_branch_drift_and_queue_to_launch_branch_drift(self) -> None:
        note = "Working before first push"
        ctx = self.launch_first_dispatch_before_first_push("T-WT-GUARD", progress_note=note)
        task_id, branch, wt_path = ctx["task_id"], ctx["branch"], ctx["worktree_path"]
        warning = self._exact_missing_branch_warning(task_id)
        board_text = self.status_path.read_text(encoding="utf-8")

        # 3a: Untrusted sibling linked worktree registration must block git worktree list.
        sibling_wt = self.tmp_path / "sibling-linked-wt"
        self._git("worktree", "add", "-b", "task/sibling-temp", str(sibling_wt), "dev")
        sibling_gitdir_file = sibling_wt / ".git"
        sibling_admin_raw = sibling_gitdir_file.read_text(encoding="utf-8").split("gitdir:", 1)[1].strip()
        sibling_admin = Path(sibling_admin_raw)
        if not sibling_admin.is_absolute():
            sibling_admin = (sibling_wt / sibling_admin).resolve()
        head_file = sibling_admin / "HEAD"
        orig_head_content = head_file.read_text(encoding="utf-8")
        decoy_head = self.tmp_path / "decoy-head"
        decoy_head.write_text("ref: refs/heads/dev\n", encoding="utf-8")
        head_file.unlink()
        head_file.symlink_to(decoy_head)
        try:
            self.status_path.write_text(board_text, encoding="utf-8")
            with mock.patch.object(
                worker_workspace,
                "_git_worktree_records",
                wraps=worker_workspace._git_worktree_records,
            ) as list_spy:
                self._reality_round(copy.deepcopy(ctx["state"]))
            self.assertEqual(list_spy.call_count, 0)
            self.assertEqual(self.task_record(task_id)["next"], warning)
        finally:
            head_file.unlink(missing_ok=True)
            head_file.write_text(orig_head_content, encoding="utf-8")
            self._git("worktree", "remove", "--force", str(sibling_wt))

        # 3b: Switching to another branch or detached HEAD right after _git_worktree_records
        # (while HEAD still contains launch_head) must refuse exemption.
        real_records = worker_workspace._git_worktree_records
        for label, switch_cmd in (
            ("switch_branch", ("checkout", "-b", f"{branch}-drifted")),
            ("detach_head", ("checkout", "--detach", "HEAD")),
        ):
            with self.subTest(post_list=label):
                self.status_path.write_text(board_text, encoding="utf-8")
                self._git("checkout", branch, cwd=wt_path)
                switched = [False]

                def records_then_switch(repo_root: Path, *args: Any, switch_cmd=switch_cmd, switched=switched, **kwargs: Any) -> list[dict[str, str]]:
                    records = real_records(repo_root, *args, **kwargs)
                    if not switched[0]:
                        switched[0] = True
                        self._git(*switch_cmd, cwd=wt_path)
                    return records

                with (
                    mock.patch.object(supervisor, "_git_worktree_records", side_effect=records_then_switch) as patched,
                    mock.patch.object(worker_workspace, "_git_worktree_records", patched),
                ):
                    self._reality_round(copy.deepcopy(ctx["state"]))
                self.assertEqual(self.task_record(task_id)["next"], warning)

        self._git("checkout", branch, cwd=wt_path)
        self._terminate_tracked_worker(ctx["pid"], ctx["child_pid"], timeout=5.0)

        # 3c: Queue-to-launch branch drift when both branch heads are None.
        drift_id = "T-QUEUE-BRANCH-DRIFT"
        branch_a = f"task/{drift_id}-a"
        branch_b = f"task/{drift_id}-b"
        self._seed_tasks(self._make_task(drift_id, status="todo", branch=branch_a))
        drift_state = runtime_state.default_state()
        drift_state.pop("task_reality_reconciled_at", None)
        self.assertTrue(
            supervisor.dispatch_ready_tasks(self.config, drift_state, provider_report=self.PROVIDER_REPORT)
        )
        drift_event = next(e for e in self.read_events() if e.get("task_id") == drift_id)
        self.assertIsNone(drift_event["metadata"]["task"].get("head"))
        self.assertEqual(drift_event["metadata"]["task"].get("branch"), branch_a)

        # Mutate canonical task branch to another unpublished branch (head still None).
        board = self.read_board()
        next(t for t in board["tasks"] if t["id"] == drift_id)["branch"] = branch_b
        self.write_board(board)

        # process_queue must skip the stale queued event without launching on branch_b.
        worker_lifecycle.process_queue(self.config, drift_state, provider_report=self.PROVIDER_REPORT)
        self.assertFalse(
            any(w.get("task_id") == drift_id for w in drift_state["workers"].values())
        )
        self.assertNotIn(drift_id, drift_state["worker_worktrees"]["leases"])

        # Direct prepare_worker_workspace call with the queued event must also refuse branch drift.
        direct_req = supervisor.DeliveryRequest(
            agent_id="codex",
            provider="codex",
            delivery_mode="codex",
            message="launch drifted",
            task_id=drift_id,
            reason=drift_event["reason"],
            context_files=[],
            target_files=[],
            metadata={
                "task": copy.deepcopy(drift_event["metadata"]["task"]),
                "target_display_name": "Codex",
                "logical_agent_id": "codex",
            },
        )
        ok_direct, err_direct = worker_workspace.prepare_worker_workspace(
            self.config,
            runtime_state.default_state(),
            direct_req,
            queue_event_id=drift_event["event_id"],
            target_agent="Codex",
        )
        self.assertFalse(ok_direct)
        self.assertIn("drifted", err_direct.lower())

        # Even if runtime state synthetically holds a live worker/lease on branch_b referencing
        # the branch_a queued event, reconcile_task_reality must refuse unpublished_initial_execution.
        self._seed_tasks(self._make_task(drift_id, status="todo", branch=branch_b))
        ctx_drift = self.launch_first_dispatch_before_first_push(
            "T-RECON-BRANCH-DRIFT", progress_note="Working on drifted branch"
        )
        reconcile_drift_id = ctx_drift["task_id"]
        reconcile_drift_warning = self._exact_missing_branch_warning(reconcile_drift_id)
        events_all = self.read_events()
        for ev in events_all:
            if ev.get("task_id") == reconcile_drift_id:
                ev["metadata"]["task"]["branch"] = f"task/{reconcile_drift_id}-queued-other"
                ev["task"] = copy.deepcopy(ev["metadata"]["task"])
        self.event_queue_path.write_text(
            "".join(json.dumps(ev) + "\n" for ev in events_all),
            encoding="utf-8",
        )
        self._reality_round(copy.deepcopy(ctx_drift["state"]))
        self.assertEqual(self.task_record(reconcile_drift_id)["next"], reconcile_drift_warning)
        self._terminate_tracked_worker(ctx_drift["pid"], ctx_drift["child_pid"], timeout=5.0)
        self._assert_no_checkout_leakage()

    def test_shared_deadline_bounds_git_origin_config_queue_retries_and_metadata_scans(self) -> None:
        note = "Working before first push"
        ctx1 = self.launch_first_dispatch_before_first_push("T-BUDGET-1", progress_note=note)
        ctx2 = self.launch_first_dispatch_before_first_push(
            "T-BUDGET-2", progress_note=note, state=copy.deepcopy(ctx1["state"])
        )
        state = ctx2["state"]
        board_text = self.status_path.read_text(encoding="utf-8")

        # 4d: Same-round reuse of resolved bindings and queue events.
        self.status_path.write_text(board_text, encoding="utf-8")
        with (
            mock.patch.object(
                multi_repo_registry,
                "resolve_task_repository",
                wraps=multi_repo_registry.resolve_task_repository,
            ) as resolve_spy,
            mock.patch.object(
                supervisor,
                "load_event_queue",
                wraps=supervisor.load_event_queue,
            ) as queue_spy,
        ):
            self._reality_round(copy.deepcopy(state))
        # Two cards that say the same of their repository share one answer, and the
        # queue is read once for each of the two proofs.
        self.assertEqual(resolve_spy.call_count, 1)
        self.assertEqual(queue_spy.call_count, 2)
        self.assertEqual(self.task_record(ctx1["task_id"])["next"], note)
        self.assertEqual(self.task_record(ctx2["task_id"])["next"], note)

        # 4b: Corrupt event_queue.jsonl must stay within the shared deadline (never 2.25s per check/card).
        saved_events = self.event_queue_path.read_text(encoding="utf-8")
        self.event_queue_path.write_text("{broken json\n", encoding="utf-8")
        try:
            self.status_path.write_text(board_text, encoding="utf-8")
            queue_calls = [0]
            queue_elapsed = [0.0]
            real_load_queue = runtime_state.load_event_queue

            def timed_load_queue(*args: Any, **kwargs: Any) -> list[dict[str, Any]]:
                queue_calls[0] += 1
                q0 = time.monotonic()
                try:
                    return real_load_queue(*args, **kwargs)
                finally:
                    queue_elapsed[0] += time.monotonic() - q0

            with (
                mock.patch.object(dispatch_engine, "TASK_REALITY_RECHECK_BUDGET_SECONDS", 3.0),
                mock.patch.object(supervisor, "load_event_queue", side_effect=timed_load_queue),
            ):
                self._reality_round(copy.deepcopy(state))
            self.assertEqual(queue_calls[0], 1)
            self.assertLess(queue_elapsed[0], 1.8)
            self.assertEqual(
                self.task_record(ctx1["task_id"])["next"],
                self._exact_missing_branch_warning(ctx1["task_id"]),
            )
            self.assertEqual(
                self.task_record(ctx2["task_id"])["next"],
                self._exact_missing_branch_warning(ctx2["task_id"]),
            )
        finally:
            self.event_queue_path.write_text(saved_events, encoding="utf-8")

        # 4c: Once overall_deadline is exhausted before probe, origin-observed metadata scans are skipped.
        self.status_path.write_text(board_text, encoding="utf-8")
        st_scan = copy.deepcopy(state)
        meta_calls = [0]
        real_meta_refusal = worker_workspace.git_metadata_source_refusal
        clock = [100.0]

        def spy_meta(place: Path | str, *args: Any, **kwargs: Any) -> str | None:
            meta_calls[0] += 1
            return real_meta_refusal(place, *args, **kwargs)

        def lists_exhaust(*args: Any) -> set[str]:
            clock[0] += dispatch_engine.TASK_REALITY_RECHECK_BUDGET_SECONDS + 1
            return {ctx1["branch"], ctx2["branch"], "dev"}

        # Threads are waited for in real time even so: the fixture's budget leaves a busy host enough.
        with (
            mock.patch.object(time, "monotonic", side_effect=lambda: clock[0]),
            mock.patch.object(dispatch_engine, "_remote_branch_names", side_effect=lists_exhaust),
            mock.patch.object(worker_workspace, "git_metadata_source_refusal", side_effect=spy_meta),
        ):
            self._reality_round(st_scan)
        self.assertEqual(meta_calls[0], 0)
        # Once the shared deadline is exhausted, live source verification cannot confirm the main
        # checkout before recording a remote branch publication marker.
        for ctx in (ctx1, ctx2):
            self.assertNotIn(
                runtime_state.REMOTE_BRANCH_OBSERVED_FIELD, st_scan["worker_worktrees"]["leases"][ctx["task_id"]]
            )

        # 4a: Hung git remote get-url / config -z --get-regexp across multiple cards must be
        # bounded by the shared deadline and keep process_queue + heartbeat alive.
        hang_origin = self.tmp_path / "hang-origin"
        real_git = shutil.which("git")
        git_wrap = self.bin_dir / "git"
        git_wrap.write_text(
            "#!/bin/sh\n"
            'case " $* " in *" remote get-url "*|*" config -z --get-regexp "*)\n'
            f'  if [ -f "{hang_origin}" ]; then\n'
            "    exec sleep 120\n"
            "  fi\n"
            "  ;;\n"
            "esac\n"
            f'exec "{real_git}" "$@"\n',
            encoding="utf-8",
        )
        git_wrap.chmod(0o755)
        self.status_path.write_text(board_text, encoding="utf-8")
        control_id = "T-CTRL-ORIGIN-HANG"
        self._seed_tasks(self._make_task(control_id, status="todo"))
        st_boot = copy.deepcopy(state)
        st_boot.pop("task_reality_reconciled_at", None)
        runtime_state.save_runtime_state(self.config, st_boot)

        budget = 4.0
        real_reconcile = dispatch_engine.reconcile_task_reality

        def guarded_reconcile(*args: Any, **kwargs: Any) -> bool:
            hang_origin.write_text("1", encoding="utf-8")
            try:
                return real_reconcile(*args, **kwargs)
            finally:
                hang_origin.unlink(missing_ok=True)

        started_boot = datetime.now(UTC).replace(microsecond=0)
        with (
            mock.patch.dict(os.environ, {"PATH": f"{self.bin_dir}{os.pathsep}{os.environ['PATH']}"}),
            mock.patch.object(dispatch_engine, "TASK_REALITY_RECHECK_BUDGET_SECONDS", budget),
            mock.patch.object(dispatch_engine, "reconcile_task_reality", side_effect=guarded_reconcile),
        ):
            t0 = time.monotonic()
            after, _capture, _reconciled = self._run_supervisor_boot_cycle()
            elapsed_boot = time.monotonic() - t0
        self.assertLess(elapsed_boot, budget + 30.0)
        ctrl_runs = [run for run in after["workers"].values() if run.get("task_id") == control_id]
        self.assertEqual([run["status"] for run in ctrl_runs], ["running"])
        self.assertGreaterEqual(
            runtime_state._proven_time(after["supervisor"]["last_heartbeat_at"]), started_boot
        )
        self._wait_for_worker_ready(ctrl_runs[0], timeout=30.0)
        self._terminate_tracked_worker(ctrl_runs[0]["pid"], ctrl_runs[0].get("child_pid"), timeout=5.0)
        self._terminate_tracked_worker(ctx2["pid"], ctx2["child_pid"], timeout=5.0)
        self._terminate_tracked_worker(ctx1["pid"], ctx1["child_pid"], timeout=5.0)
        self._assert_no_checkout_leakage()

    def test_cross_repo_same_branch_and_same_second_allocation_do_not_leak_observations(self) -> None:
        note = "Working towards first push"
        ctx = self.launch_first_dispatch_before_first_push("T-REPO-GEN", progress_note=note)
        task_id, branch, state = ctx["task_id"], ctx["branch"], ctx["state"]
        # Cross-repo same-branch lease must not receive remote_branch_observed_at from this repo.
        other_repo_state = copy.deepcopy(state)
        other_repo_state["worker_worktrees"]["leases"][task_id]["repository_id"] = "another-repository"
        with mock.patch.object(dispatch_engine, "_remote_branch_names", return_value={branch, "dev"}):
            self._reality_round(other_repo_state)
        self.assertNotIn(
            runtime_state.REMOTE_BRANCH_OBSERVED_FIELD,
            other_repo_state["worker_worktrees"]["leases"][task_id],
        )

        # Same-second real prepare_worker_workspace allocation gets a new lease_allocation_id
        # and does not inherit the earlier generation's remote_branch_observed_at.
        fixed_now = "2026-12-29T12:00:00Z"
        event = next(e for e in self.read_events() if e.get("task_id") == task_id)
        req_dict = state["workers"][ctx["run_id"]]["request_snapshot"]

        def make_request() -> supervisor.DeliveryRequest:
            return supervisor.DeliveryRequest(
                agent_id=req_dict["agent_id"],
                provider=req_dict["provider"],
                delivery_mode=req_dict["delivery_mode"],
                message=req_dict["message"],
                task_id=req_dict["task_id"],
                reason=req_dict["reason"],
                context_files=list(req_dict["context_files"]),
                target_files=list(req_dict["target_files"]),
                metadata=copy.deepcopy(req_dict["metadata"]),
            )

        with (
            mock.patch.object(worker_workspace, "utc_now", return_value=fixed_now),
            mock.patch.object(supervisor, "utc_now", return_value=fixed_now),
        ):
            st1 = runtime_state.default_state()
            ok1, err1 = worker_workspace.prepare_worker_workspace(
                self.config, st1, make_request(), queue_event_id=event["event_id"], target_agent="Codex"
            )
            self.assertTrue(ok1, msg=err1)
            alloc1 = st1["worker_worktrees"]["leases"][task_id][runtime_state.LEASE_ALLOCATION_ID_FIELD]
            self.assertEqual(
                st1["worker_worktrees"]["leases"][task_id][runtime_state.LEASE_ALLOCATION_ID_FIELD],
                alloc1,
            )
            st1["worker_worktrees"]["leases"][task_id][runtime_state.REMOTE_BRANCH_OBSERVED_FIELD] = fixed_now
            runtime_state.save_runtime_state(self.config, st1)

            st2 = runtime_state.default_state()
            ok2, err2 = worker_workspace.prepare_worker_workspace(
                self.config, st2, make_request(), queue_event_id=event["event_id"], target_agent="Codex"
            )
            self.assertTrue(ok2, msg=err2)
            alloc2 = st2["worker_worktrees"]["leases"][task_id][runtime_state.LEASE_ALLOCATION_ID_FIELD]
            self.assertNotEqual(alloc1, alloc2)
            runtime_state.save_runtime_state(self.config, st2)
            reloaded = runtime_state.load_runtime_state(self.config)["worker_worktrees"]["leases"][task_id]
            self.assertEqual(reloaded[runtime_state.LEASE_ALLOCATION_ID_FIELD], alloc2)
            self.assertNotIn(runtime_state.REMOTE_BRANCH_OBSERVED_FIELD, reloaded)

        self._terminate_tracked_worker(ctx["pid"], ctx["child_pid"], timeout=5.0)
        self._assert_no_checkout_leakage()

    def test_partial_clone_missing_object_and_malformed_activity_ref_keep_dispatch_alive(self) -> None:
        # 1. Multiple live cards on a promisor-enabled partial clone with a missing commit:
        #    zero implicit promisor fetch, exemptions refused, bounded runtime, queue+heartbeat alive.
        note = "Working before first push"
        ctx1 = self.launch_first_dispatch_before_first_push("T-PARTIAL-1", progress_note=note)
        ctx2 = self.launch_first_dispatch_before_first_push(
            "T-PARTIAL-2", progress_note=note, state=ctx1["state"]
        )
        state = ctx2["state"]
        live_ctxs = (ctx1, ctx2)
        warnings = {ctx["task_id"]: self._exact_missing_branch_warning(ctx["task_id"]) for ctx in live_ctxs}
        self._git("config", "uploadpack.allowFilter", "true", cwd=self.origin_path)
        partial_repo = self.tmp_path / "partial-clone"
        # Clone BEFORE pushing missing_oid so the probe partial clone has a promisor remote
        # and does not hold missing_oid locally.
        self._git(
            "clone", "--filter=blob:none", "--branch", "dev", f"file://{self.origin_path}", partial_repo,
            cwd=self.tmp_path,
        )
        # Enable the same promisor configuration on self.repo_root (shared by both worktrees).
        self._git("config", "core.repositoryformatversion", "1", cwd=self.repo_root)
        self._git("config", "extensions.partialclone", "origin", cwd=self.repo_root)
        self._git("config", "remote.origin.promisor", "true", cwd=self.repo_root)
        self._git("config", "remote.origin.partialclonefilter", "blob:none", cwd=self.repo_root)
        partial_seed = self.tmp_path / "partial-seed"
        self._git("clone", "--branch", "dev", self.origin_path, partial_seed, cwd=self.tmp_path)
        self._git("config", "user.email", "synthetic@example.invalid", cwd=partial_seed)
        self._git("config", "user.name", "Synthetic Test", cwd=partial_seed)
        (partial_seed / "remote-only.txt").write_text("remote only\n", encoding="utf-8")
        self._git("add", "remote-only.txt", cwd=partial_seed)
        self._git("commit", "-m", "remote only commit", cwd=partial_seed)
        missing_oid = self._git("rev-parse", "HEAD", cwd=partial_seed)
        self._git("push", "origin", "dev", cwd=partial_seed)

        # Confirm the promisor configuration is genuinely active: without NO_NETWORK_GIT_ENV,
        # plain git rev-parse fetches missing_oid from origin on the separate probe clone.
        self.assertEqual(
            worker_workspace._git_commit_oid(partial_repo, missing_oid, timeout=10.0),
            missing_oid,
        )
        # Confirm self.repo_root still does NOT contain missing_oid locally.
        for repo in (self.repo_root,):
            self.assertNotEqual(
                subprocess.run(
                    ["git", "-C", str(repo), "cat-file", "-e", missing_oid],
                    env={**self._isolated_git_env(), **worker_workspace.NO_NETWORK_GIT_ENV},
                    capture_output=True,
                    check=False,
                ).returncode,
                0,
            )

        fetch_log = self.tmp_path / "partial-fetch.log"
        hang_fetch = self.tmp_path / "hang-fetch"
        real_git = shutil.which("git")
        git_wrap = self.bin_dir / "git"
        git_wrap.write_text(
            "#!/bin/sh\n"
            'case " $* " in *" fetch "*|*" upload-pack "*)\n'
            f'  if [ -f "{hang_fetch}" ]; then\n'
            f'    echo "$*" >> "{fetch_log}"\n'
            "    sleep 120\n"
            "  fi\n"
            "  ;;\n"
            "esac\n"
            f'exec "{real_git}" "$@"\n',
            encoding="utf-8",
        )
        git_wrap.chmod(0o755)

        def point_at_missing_oid(st: dict[str, Any]) -> None:
            for ctx in live_ctxs:
                tid = ctx["task_id"]
                rid = ctx["run_id"]
                st["worker_worktrees"]["leases"][tid].update(
                    base_sha=missing_oid, workspace_launch_head=missing_oid
                )
                st["workers"][rid].update(base_sha=missing_oid)
                st["workers"][rid]["request_snapshot"]["metadata"].update(
                    base_sha=missing_oid, workspace_launch_head=missing_oid
                )

        # The shared budget now covers initial local proofs as well as remote reads;
        # hung remotes still sleep 120s (10x the budget).
        budget = 6.0
        st_partial = copy.deepcopy(state)
        point_at_missing_oid(st_partial)
        hang_fetch.write_text("1", encoding="utf-8")
        try:
            with (
                mock.patch.dict(os.environ, {"PATH": f"{self.bin_dir}{os.pathsep}{os.environ['PATH']}"}),
                mock.patch.object(dispatch_engine, "TASK_REALITY_RECHECK_BUDGET_SECONDS", budget),
            ):
                t0 = time.monotonic()
                self._reality_round(st_partial)
                elapsed = time.monotonic() - t0
        finally:
            hang_fetch.unlink(missing_ok=True)
        self.assertLess(elapsed, budget + 15.0)
        self.assertFalse(fetch_log.exists() and fetch_log.read_text(encoding="utf-8").strip())
        for ctx in live_ctxs:
            self.assertEqual(self.task_record(ctx["task_id"])["next"], warnings[ctx["task_id"]])
        self.assertNotEqual(
            subprocess.run(
                ["git", "-C", str(self.repo_root), "cat-file", "-e", missing_oid],
                env={**self._isolated_git_env(), **worker_workspace.NO_NETWORK_GIT_ENV},
                capture_output=True,
                check=False,
            ).returncode,
            0,
        )

        # Full supervisor.run_once with both live partial-clone cards pointing at missing_oid:
        # reconcile triggers zero promisor fetches, queue launches T-CTRL-PARTIAL, heartbeat updates.
        board = self.read_board()
        for ctx in live_ctxs:
            next(t for t in board["tasks"] if t["id"] == ctx["task_id"])["next"] = note
        self.write_board(board)
        partial_ctrl = "T-CTRL-PARTIAL"
        self._seed_tasks(self._make_task(partial_ctrl, status="todo"))
        st_boot_partial = copy.deepcopy(state)
        point_at_missing_oid(st_boot_partial)
        st_boot_partial.pop("task_reality_reconciled_at", None)
        runtime_state.save_runtime_state(self.config, st_boot_partial)
        real_reconcile = dispatch_engine.reconcile_task_reality

        def guarded_reconcile(*args: Any, **kwargs: Any) -> bool:
            hang_fetch.write_text("1", encoding="utf-8")
            try:
                return real_reconcile(*args, **kwargs)
            finally:
                hang_fetch.unlink(missing_ok=True)

        started_partial = datetime.now(UTC).replace(microsecond=0)
        with (
            mock.patch.dict(os.environ, {"PATH": f"{self.bin_dir}{os.pathsep}{os.environ['PATH']}"}),
            mock.patch.object(dispatch_engine, "TASK_REALITY_RECHECK_BUDGET_SECONDS", budget),
            mock.patch.object(dispatch_engine, "reconcile_task_reality", side_effect=guarded_reconcile),
        ):
            after_p, _cap_p, _rec_p = self._run_supervisor_boot_cycle()
        self.assertFalse(fetch_log.exists() and fetch_log.read_text(encoding="utf-8").strip())
        for ctx in live_ctxs:
            self.assertEqual(self.task_record(ctx["task_id"])["next"], warnings[ctx["task_id"]])
        p_ctrl_runs = [run for run in after_p["workers"].values() if run.get("task_id") == partial_ctrl]
        self.assertEqual([run["status"] for run in p_ctrl_runs], ["running"])
        self.assertGreaterEqual(
            runtime_state._proven_time(after_p["supervisor"]["last_heartbeat_at"]), started_partial
        )
        self._wait_for_worker_ready(p_ctrl_runs[0], timeout=30.0)
        self._terminate_tracked_worker(p_ctrl_runs[0]["pid"], p_ctrl_runs[0].get("child_pid"), timeout=5.0)
        # Verify an expired local deadline fails immediately without waiting for slow local git.
        self.assertEqual(
            worker_workspace._git_output(ctx1["worktree_path"], "rev-parse", "HEAD", timeout=0.0)[0],
            1,
        )
        self.assertEqual(
            worker_workspace._git_worktree_records(self.repo_root, timeout=0.0),
            [],
        )

        # 2. Malformed non-string truthy activity ref must not raise TypeError or block queue/heartbeat.
        board = self.read_board()
        board["tasks"] = [t for t in board["tasks"] if t["id"] != partial_ctrl]
        next(t for t in board["tasks"] if t["id"] == ctx1["task_id"])["next"] = note
        self.write_board(board)
        control_id = "T-CTRL-MALFORMED"
        self._seed_tasks(self._make_task(control_id, status="todo"))
        state_mal = copy.deepcopy(state)
        state_mal.pop("task_reality_reconciled_at", None)
        runtime_state.save_runtime_state(self.config, state_mal)
        started_at = datetime.now(UTC).replace(microsecond=0)
        for bad_ref in (["refs/heads/dev"], {"nested": 1}, 123, True):
            with (
                self.subTest(bad_ref=bad_ref),
                mock.patch.object(
                    github_bus,
                    "run_gh_process",
                    return_value=subprocess.CompletedProcess(
                        ["gh"],
                        0,
                        json.dumps([{"ref": bad_ref, "timestamp": "2026-01-01T00:00:00Z"}]),
                        "",
                    ),
                ),
            ):
                self.assertIsNone(
                    dispatch_engine._branch_activity(self.config, self.REPO_SLUG, time.monotonic() + 5.0)
                )
        with mock.patch.object(
            github_bus,
            "run_gh_process",
            return_value=subprocess.CompletedProcess(
                ["gh"],
                0,
                json.dumps([{"ref": ["refs/heads/dev"], "timestamp": "2026-01-01T00:00:00Z"}]),
                "",
            ),
        ):
            after, _capture, _reconciled = self._run_supervisor_boot_cycle()
        self.assertEqual(self.task_record(ctx1["task_id"])["next"], warnings[ctx1["task_id"]])
        ctrl_runs = [run for run in after["workers"].values() if run.get("task_id") == control_id]
        self.assertEqual([run["status"] for run in ctrl_runs], ["running"])
        self.assertGreaterEqual(runtime_state._proven_time(after["supervisor"]["last_heartbeat_at"]), started_at)
        self._wait_for_worker_ready(ctrl_runs[0], timeout=30.0)
        self._cleanup_active_workers(timeout=5.0)
        self._assert_no_checkout_leakage()

    def test_git_isolation_ignores_caller_git_repository_and_config_env(self) -> None:
        self.assertEqual(
            Path(self._git("rev-parse", "--show-toplevel")).resolve(),
            self.repo_root.resolve(),
        )
        self.assertEqual(os.environ.get("GIT_CONFIG_GLOBAL"), str(self.git_config_global))
        self.assertEqual(os.environ.get("GIT_CONFIG_NOSYSTEM"), "1")
        self.assertEqual(os.environ.get("GIT_ATTR_NOSYSTEM"), "1")

        bogus_root = self.tmp_path / "bogus-caller-repo"
        bogus_root.mkdir()
        polluted_base = {
            **os.environ,
            "GIT_DIR": str(bogus_root / ".git"),
            "GIT_WORK_TREE": str(bogus_root),
            "GIT_COMMON_DIR": str(bogus_root / ".git"),
            "GIT_INDEX_FILE": str(bogus_root / "index"),
            "GIT_OBJECT_DIRECTORY": str(bogus_root / "objects"),
            "GIT_ALTERNATE_OBJECT_DIRECTORIES": str(bogus_root / "alt-objects"),
            "GIT_CONFIG": str(bogus_root / "config"),
            "GIT_CONFIG_SYSTEM": str(bogus_root / "system-config"),
            "GIT_CONFIG_GLOBAL": str(bogus_root / "global-config"),
            "GIT_CONFIG_PARAMETERS": "'core.hooksPath=/bogus'",
            "GIT_CONFIG_COUNT": "1",
            "GIT_CONFIG_KEY_0": "user.name",
            "GIT_CONFIG_VALUE_0": "Polluted Caller",
        }
        sanitized = self._isolated_git_env(polluted_base)
        for key in (
            "GIT_DIR",
            "GIT_WORK_TREE",
            "GIT_COMMON_DIR",
            "GIT_INDEX_FILE",
            "GIT_OBJECT_DIRECTORY",
            "GIT_ALTERNATE_OBJECT_DIRECTORIES",
            "GIT_CONFIG",
            "GIT_CONFIG_SYSTEM",
            "GIT_CONFIG_PARAMETERS",
            "GIT_CONFIG_COUNT",
            "GIT_CONFIG_KEY_0",
            "GIT_CONFIG_VALUE_0",
        ):
            self.assertNotIn(key, sanitized)
        self.assertEqual(sanitized["GIT_CONFIG_GLOBAL"], str(self.git_config_global))
        self.assertEqual(sanitized["GIT_CONFIG_NOSYSTEM"], "1")

        probe_repo = self.tmp_path / "probe-repo"
        probe_repo.mkdir()
        self._git("init", "-b", "dev", cwd=probe_repo, env=polluted_base)
        self._git("config", "user.email", "probe@example.invalid", cwd=probe_repo, env=polluted_base)
        self._git("config", "user.name", "Probe User", cwd=probe_repo, env=polluted_base)
        self.assertEqual(
            Path(self._git("rev-parse", "--show-toplevel", cwd=probe_repo, env=polluted_base)).resolve(),
            probe_repo.resolve(),
        )
        config_lines = self._git(
            "config", "--list", "--show-origin", cwd=probe_repo, env=polluted_base
        ).splitlines()
        self.assertTrue(config_lines)
        for line in config_lines:
            origin, _, _ = line.partition("\t")
            if origin.startswith("file:"):
                raw_path = Path(origin[len("file:") :])
                origin_path = (
                    raw_path.resolve() if raw_path.is_absolute() else (probe_repo / raw_path).resolve()
                )
                self.assertTrue(
                    origin_path.is_relative_to(self.tmp_path.resolve()),
                    msg=f"Git config leaked outside synthetic tmp_path: {line}",
                )
        self._assert_no_checkout_leakage()

    def test_spawn_registers_cleanup_immediately_even_when_post_spawn_dispatch_fails(self) -> None:
        task_id = "T-SPAWN-FAIL"
        self._seed_tasks(self._make_task(task_id, status="todo", branch=f"task/{task_id}"))
        state = runtime_state.default_state()
        self.assertTrue(
            supervisor.dispatch_ready_tasks(self.config, state, provider_report=self.PROVIDER_REPORT)
        )
        with mock.patch.object(
            supervisor,
            "sync_dispatched_task_status",
            side_effect=RuntimeError("simulated post-spawn failure"),
        ):
            with self.assertRaisesRegex(RuntimeError, "simulated post-spawn failure"):
                worker_lifecycle.process_queue(self.config, state, provider_report=self.PROVIDER_REPORT)

        self.assertEqual(len(self._active_workers), 1)
        runner_pid = next(iter(self._active_workers))
        entry = self._active_workers[runner_pid]
        self.assertIsNone(entry["child_pid"])
        self.assertIsNone(entry["process"].poll())
        self.assertTrue(self._pid_owned_by_fixture(runner_pid))
        # Teardown runs immediately before readiness polling (child_pid is still None).
        self._cleanup_active_workers()
        self.assertNotIn(runner_pid, self._active_workers)
        self.assertEqual(self._active_workers, {})
        self.assertFalse(self._pid_owned_by_fixture(runner_pid))
        # Cleanup after confirmed exit must send zero signals to exited numeric PIDs/PGIDs.
        with mock.patch.object(os, "kill") as kill_spy, mock.patch.object(os, "killpg") as killpg_spy:
            self._cleanup_active_workers()
        kill_spy.assert_not_called()
        killpg_spy.assert_not_called()
        self._assert_no_checkout_leakage()

    def test_cleanup_reclaims_orphan_provider_when_runner_fails_publishing_running_marker(self) -> None:
        hook_dir = self.tmp_path / "fail-running-publish"
        hook_dir.mkdir(parents=True, exist_ok=True)
        (hook_dir / "sitecustomize.py").write_text(
            "import os, pathlib, sys\n"
            "if (\n"
            "    os.environ.get('TEST_FAIL_RUNNER_RUNNING_PUBLISH') == '1'\n"
            "    and pathlib.Path(sys.argv[0]).name == 'worker_runner.py'\n"
            "):\n"
            "    _real_replace = os.replace\n"
            "    _hb_target = os.environ.get('ORCH_HEARTBEAT_PATH', '')\n"
            "    _status_target = os.environ.get('ORCH_RUNNER_STATUS_PATH', '')\n"
            "    _hb_count = 0\n"
            "    _failed = False\n"
            "    def _failing_replace(src, dst, *args, **kwargs):\n"
            "        global _hb_count, _failed\n"
            "        dst_str = os.fspath(dst)\n"
            "        if _hb_target and dst_str == _hb_target:\n"
            "            _hb_count += 1\n"
            "            if _hb_count >= 2:\n"
            "                _failed = True\n"
            "                raise OSError('simulated publish(running) failure')\n"
            "        if _failed and _status_target and dst_str == _status_target:\n"
            "            raise OSError('simulated status update failure after publish(running)')\n"
            "        return _real_replace(src, dst, *args, **kwargs)\n"
            "    os.replace = _failing_replace\n",
            encoding="utf-8",
        )

        task_id = "T-RUNNER-PUBLISH-FAIL"
        self._seed_tasks(self._make_task(task_id, status="todo", branch=f"task/{task_id}"))
        state = runtime_state.default_state()
        self.assertTrue(
            supervisor.dispatch_ready_tasks(self.config, state, provider_report=self.PROVIDER_REPORT)
        )
        existing_pythonpath = os.environ.get("PYTHONPATH", "")
        pythonpath = str(hook_dir) if not existing_pythonpath else f"{hook_dir}{os.pathsep}{existing_pythonpath}"
        with mock.patch.dict(
            os.environ,
            {
                "PYTHONPATH": pythonpath,
                "TEST_FAIL_RUNNER_RUNNING_PUBLISH": "1",
            },
        ):
            self.assertTrue(
                worker_lifecycle.process_queue(self.config, state, provider_report=self.PROVIDER_REPORT)
            )

        self.assertEqual(len(self._active_workers), 1)
        runner_pid = next(iter(self._active_workers))
        entry = self._active_workers[runner_pid]
        pgid = int(entry["pgid"])
        worker = next(iter(state["workers"].values()))
        run_id = str(worker["run_id"])
        status_path = Path(worker["runner_status_path"])
        ready_path = self.provider_ready_dir / f"{run_id}.ready.json"

        # Wait for runner to exit non-zero after publish("running") raises post-Popen.
        exit_code = entry["process"].wait(timeout=5.0)
        self.assertNotEqual(exit_code, 0)
        self.assertIsNotNone(entry["process"].poll())

        # Wait for the orphaned fake-codex provider child to prove it is alive in its loop.
        deadline = time.monotonic() + 5.0
        ready_data: dict[str, Any] | None = None
        while time.monotonic() < deadline:
            try:
                ready_data = json.loads(ready_path.read_text(encoding="utf-8"))
                break
            except (OSError, json.JSONDecodeError):
                time.sleep(0.05)
        self.assertIsNotNone(ready_data, msg=f"Orphaned provider ready marker never appeared: {ready_path}")
        assert ready_data is not None
        orphan_child_pid = int(ready_data["pid"])

        # Runner died before child_pid could be recorded in either status_path or _active_workers.
        self.assertIsNone(entry["child_pid"])
        status_data = json.loads(status_path.read_text(encoding="utf-8"))
        self.assertEqual(status_data.get("status"), "starting")
        self.assertIsNone(status_data.get("child_pid"))
        self.assertTrue(supervisor.pid_is_alive(orphan_child_pid))
        self.assertTrue(self._pid_owned_by_fixture(orphan_child_pid, expected_pgid=pgid))

        # Remove ready marker so teardown proves /proc pgid discovery works without it.
        ready_path.unlink()

        with (
            mock.patch.object(os, "kill", wraps=os.kill) as kill_spy,
            mock.patch.object(os, "killpg", wraps=os.killpg) as killpg_spy,
        ):
            self._cleanup_active_workers()

        self.assertFalse(supervisor.pid_is_alive(orphan_child_pid))
        self.assertFalse(self._pid_owned_by_fixture(orphan_child_pid))
        killpg_spy.assert_not_called()
        self.assertEqual(kill_spy.call_args_list, [mock.call(orphan_child_pid, signal.SIGKILL)])
        self.assertEqual(self._active_workers, {})

        # A second cleanup pass sends zero signals to exited PIDs/PGIDs.
        with mock.patch.object(os, "kill") as kill_spy2, mock.patch.object(os, "killpg") as killpg_spy2:
            self._cleanup_active_workers()
        kill_spy2.assert_not_called()
        killpg_spy2.assert_not_called()
        self._assert_no_checkout_leakage()

    def test_cleanup_reclaims_provider_spawned_after_initial_scan(self) -> None:
        # Block the real runner immediately before Popen. Cleanup's first scan
        # must finish before this gate opens; provider readiness then proves the
        # late child exists before SIGKILL reaches its runner.
        hook_dir = self.tmp_path / "gate-popen"
        hook_dir.mkdir()
        entered = hook_dir / "entered"
        release = hook_dir / "release"
        (hook_dir / "sitecustomize.py").write_text(
            "import os, pathlib, subprocess, sys, time\n"
            "if pathlib.Path(sys.argv[0]).name == 'worker_runner.py':\n"
            "    _popen = subprocess.Popen\n"
            "    def gated_popen(*args, **kwargs):\n"
            f"        pathlib.Path({str(entered)!r}).touch()\n"
            "        deadline = time.monotonic() + 10\n"
            f"        while not pathlib.Path({str(release)!r}).exists():\n"
            "            if time.monotonic() >= deadline:\n"
            "                raise TimeoutError('test Popen gate expired')\n"
            "            time.sleep(0.01)\n"
            "        return _popen(*args, **kwargs)\n"
            "    subprocess.Popen = gated_popen\n",
            encoding="utf-8",
        )
        run_id = "cleanup-late-popen"
        log_path = self.logs_dir / f"{run_id}.log"
        pythonpath = os.pathsep.join(filter(None, (str(hook_dir), os.environ.get("PYTHONPATH", ""))))
        with mock.patch.dict(os.environ, {"PYTHONPATH": pythonpath}):
            process, _ = common.spawn_background_process(
                [str(self.fake_codex)], cwd=self.repo_root, log_path=log_path, run_id=run_id,
            )
        entry = self._active_workers[process.pid]
        deadline = time.monotonic() + 5.0
        while not entered.exists() and time.monotonic() < deadline:
            time.sleep(0.01)
        self.assertTrue(entered.exists(), msg="Runner did not reach pre-Popen synchronization gate")
        real_discover = self._discover_owned_children
        child_pids: list[int] = []
        scans: list[list[int]] = []

        def _scan_then_release(candidate: dict[str, Any]) -> list[int]:
            found = real_discover(candidate)
            scans.append(found)
            if len(scans) == 1:
                self.assertEqual(found, [])
                self.assertIsNone(process.poll())
                self.assertIsNone(entry["child_pid"])
                release.touch()
                ready_path = self.provider_ready_dir / f"{run_id}.ready.json"
                deadline = time.monotonic() + 5.0
                while not ready_path.exists() and time.monotonic() < deadline:
                    time.sleep(0.01)
                self.assertTrue(ready_path.exists(), msg="Late provider did not reach readiness")
                child_pid = json.loads(ready_path.read_text(encoding="utf-8"))["pid"]
                self.assertTrue(self._pid_owned_by_fixture(child_pid, expected_pgid=entry["pgid"]))
                child_pids.append(child_pid)
            return found

        with (
            mock.patch.object(self, "_discover_owned_children", side_effect=_scan_then_release),
            mock.patch.object(os, "kill", wraps=os.kill) as kill_spy,
            mock.patch.object(os, "killpg") as killpg_spy,
        ):
            # Exercise the last teardown, not a pass that relies on later retry.
            self._cleanup_all()
        self.assertEqual(len(child_pids), 1)
        self.assertGreaterEqual(len(scans), 3)
        self.assertIn(child_pids[0], scans[1])
        self.assertIn(mock.call(child_pids[0], signal.SIGKILL), kill_spy.call_args_list)
        killpg_spy.assert_not_called()
        self.assertIsNotNone(process.poll())
        self.assertFalse(self._pid_owned_by_fixture(child_pids[0]))
        self.assertEqual(self._active_workers, {})
        self.assertFalse(self.tmp_path.exists())

    def test_cleanup_reports_signal_failures_and_timeouts_before_and_after_readiness(self) -> None:
        for ready in (False, True):
            for failure in ("signal", "timeout"):
                with self.subTest(ready=ready, failure=failure):
                    run_id = f"cleanup-{ready}-{failure}"
                    log_path = self.logs_dir / f"{run_id}.log"
                    process, _ = common.spawn_background_process(
                        [str(self.fake_codex)], cwd=self.repo_root, log_path=log_path, run_id=run_id,
                    )
                    entry = self._active_workers[process.pid]
                    worker = {
                        "run_id": run_id, "pid": process.pid,
                        "runner_status_path": str(entry["status_path"]),
                        "heartbeat_path": str(log_path.with_suffix(".log.heartbeat.json")),
                    }
                    if ready:
                        self._wait_for_worker_ready(worker)
                    else:
                        self.assertIsNone(entry["child_pid"])
                    # Denied signals and accepted-but-ineffective signals must both
                    # fail bounded cleanup; neither may discard the ownership registry.
                    effect = PermissionError("injected signal denial") if failure == "signal" else None
                    try:
                        with (
                            mock.patch.object(os, "kill", side_effect=effect) as kill_spy,
                            mock.patch.object(os, "killpg") as killpg_spy,
                            self.assertRaisesRegex(AssertionError, "Fixture process cleanup failed"),
                        ):
                            self._cleanup_active_workers(timeout=0.01)
                        killpg_spy.assert_not_called()
                        self.assertTrue(kill_spy.called)
                        self.assertIn(process.pid, self._active_workers)
                        self.assertIsNone(process.poll())
                        report = (self.tmp_path / "cleanup-failure.txt").read_text(encoding="utf-8")
                        self.assertIn(run_id, report)
                        self.assertIn("wait:", report)
                        self.assertIn("still owned", report)
                        if failure == "signal":
                            self.assertIn("injected signal denial", report)
                    finally:
                        self._cleanup_active_workers()
                    self.assertEqual(self._active_workers, {})

    def test_final_cleanup_retains_diagnostics_instead_of_removing_live_process_directory(self) -> None:
        ctx = self.launch_first_dispatch_before_first_push("T-CLEANUP-FAIL")
        try:
            with (
                mock.patch.object(os, "kill", side_effect=PermissionError("final cleanup denied")),
                mock.patch.object(self.tmpdir, "cleanup", wraps=self.tmpdir.cleanup) as remove_spy,
                self.assertRaisesRegex(AssertionError, "Fixture process cleanup failed"),
            ):
                self._cleanup_all()
            remove_spy.assert_not_called()
            self.assertTrue(self.tmp_path.is_dir())
            report = self.tmp_path / "cleanup-failure.txt"
            self.assertIn(ctx["run_id"], report.read_text(encoding="utf-8"))
            self.assertIn(ctx["pid"], self._active_workers)
        finally:
            # The negative test must itself reclaim the real processes it created.
            self._cleanup_active_workers()
        self.assertEqual(self._active_workers, {})

    def test_cleanup_never_signals_unverified_or_exited_numeric_pids(self) -> None:
        ctx = self.launch_first_dispatch_before_first_push("T-CLEANUP-IDENTITY")
        runner_pid = ctx["pid"]
        entry = self._active_workers[runner_pid]
        # A recorded child PID and PGID are only candidates, not authority to kill.
        entry["child_pid"] = os.getpid()
        try:
            with (
                mock.patch.object(self, "_pid_owned_by_fixture", return_value=False),
                mock.patch.object(os, "kill") as kill_spy,
                mock.patch.object(os, "killpg") as killpg_spy,
                self.assertRaisesRegex(AssertionError, "Fixture process cleanup failed"),
            ):
                self._cleanup_active_workers(timeout=0.01)
            kill_spy.assert_not_called()
            killpg_spy.assert_not_called()
        finally:
            self._cleanup_active_workers()
        self.assertIsNotNone(entry["process"].poll())
        # Retain stale numeric IDs intentionally: even then poll/ownership must
        # prevent signalling them, not merely removal from the registry.
        self._active_workers[runner_pid] = entry
        with mock.patch.object(os, "kill") as kill_spy, mock.patch.object(os, "killpg") as killpg_spy:
            self._cleanup_active_workers()
        kill_spy.assert_not_called()
        killpg_spy.assert_not_called()
        self.assertEqual(self._active_workers, {})

    def test_first_push_clears_only_exact_obsolete_warning_through_dispatch_entry(self) -> None:
        clear_id = "T-CLEAR"
        blocked_id = "T-BLOCKED"
        manual_id = "T-MANUAL"
        blk_warning = self._exact_missing_branch_warning(blocked_id)
        manual_note = "Manual progress note preserved"

        # Seed plain in_progress tasks without active leases; T-MANUAL already pushed.
        self._seed_tasks(
            self._make_task(clear_id, status="in_progress", owner="Codex", next="Working"),
            self._make_task(blocked_id, status="in_progress", owner="Codex", next="Working"),
            self._make_task(manual_id, status="in_progress", owner="Codex", next="Working"),
        )
        self.run_ai_status("Codex", "blocker", blocked_id, blk_warning, "Human/Ops")
        self.run_ai_status("Codex", "note", manual_id, manual_note)
        self._git("push", "origin", f"HEAD:refs/heads/task/{manual_id}")

        # Exercise dispatch_ready_tasks with free Codex capacity (no fake slot holder).
        # Calling dispatch_ready_tasks alone queues events without launching workers,
        # and pending_task_ids prevents duplicate writes/events across repeat rounds.
        clear_config = copy.deepcopy(self.config)
        clear_config["account_pools"]["codex_main"]["max_concurrent"] = 2
        state = runtime_state.default_state()

        # Unpushed T-CLEAR records the exact missing-branch warning once.
        state.pop("task_reality_reconciled_at", None)
        self.assertTrue(
            supervisor.dispatch_ready_tasks(clear_config, state, provider_report=self.PROVIDER_REPORT)
        )
        clear_warning = self._exact_missing_branch_warning(clear_id)
        self.assertEqual(self.task_record(clear_id)["next"], clear_warning)
        self.assertEqual(
            [(e["type"], e["task_id"]) for e in self.read_logs() if e["type"].startswith("task_reality_")],
            [("task_reality_unresolved", clear_id)],
        )

        # Second round while still missing makes zero board writes.
        raw_before_repeat = self.status_path.read_text(encoding="utf-8")
        rev_before_repeat = self.read_board()["_status_write_revision"]
        state.pop("task_reality_reconciled_at", None)
        self.assertFalse(
            supervisor.dispatch_ready_tasks(clear_config, state, provider_report=self.PROVIDER_REPORT)
        )
        self.assertEqual(self.status_path.read_text(encoding="utf-8"), raw_before_repeat)
        self.assertEqual(self.read_board()["_status_write_revision"], rev_before_repeat)

        # Push T-CLEAR and T-BLOCKED to origin; only T-CLEAR's exact obsolete warning clears.
        before_blocked = copy.deepcopy(self.task_record(blocked_id))
        before_manual = copy.deepcopy(self.task_record(manual_id))
        before_blockers = copy.deepcopy(self.read_board()["blockers"])
        self._git(
            "push",
            "origin",
            f"HEAD:refs/heads/task/{clear_id}",
            f"HEAD:refs/heads/task/{blocked_id}",
        )
        supervisor.runtime_ai_status.clear_ai_status_caches()

        state.pop("task_reality_reconciled_at", None)
        self.assertTrue(
            supervisor.dispatch_ready_tasks(clear_config, state, provider_report=self.PROVIDER_REPORT)
        )
        self.assertNotIn("next", self.task_record(clear_id))
        self.assertEqual(self.task_record(blocked_id), before_blocked)
        self.assertEqual(self.task_record(manual_id), before_manual)
        self.assertEqual(self.read_board()["blockers"], before_blockers)
        self.assertEqual(
            [(e["type"], e["task_id"]) for e in self.read_logs() if e["type"].startswith("task_reality_")],
            [("task_reality_unresolved", clear_id), ("task_reality_repaired", clear_id)],
        )

        # Repeat round after clearing performs zero board writes.
        raw_after_clear = self.status_path.read_text(encoding="utf-8")
        rev_after_clear = self.read_board()["_status_write_revision"]
        state.pop("task_reality_reconciled_at", None)
        self.assertFalse(
            supervisor.dispatch_ready_tasks(clear_config, state, provider_report=self.PROVIDER_REPORT)
        )
        self.assertEqual(self.status_path.read_text(encoding="utf-8"), raw_after_clear)
        self.assertEqual(self.read_board()["_status_write_revision"], rev_after_clear)
        self._assert_no_checkout_leakage()

    def test_sha_bound_ci_fixture_refuses_other_repository_queries(self) -> None:
        task_id = "T-CI-SCOPE"
        head = self._git("rev-parse", "HEAD")
        branch = f"task/{task_id}"
        task = self._make_task(
            task_id, status="review", pr_number=78,
            review_submission={"pr_number": 78, "remote_sha": head, "branch": branch, "base_branch": "dev"},
        )
        self._seed_tasks(task)
        self._configure_sha_bound_prs({78: {
            "number": 78, "state": "OPEN", "headRefOid": head,
            "headRefName": branch, "baseRefName": "dev", "statusCheckRollup": self._green_ci_rollup(),
        }})
        runtime = supervisor.runtime_ai_status
        self.assertEqual(
            runtime.task_pr_ci_status(task_id, task=task, expected_head=head, max_age_seconds=0),
            ("OPEN", "success"),
        )
        for root, repo_args in (
            (self.repo_root, ["--repo", "other-owner/other-repo"]),
            (self.tmp_path, ["--repo", self.REPO_SLUG]),
            (self.repo_root, []),
        ):
            with self.subTest(root=root, repo_args=repo_args), mock.patch.object(
                runtime, "task_pr_lookup_scope", return_value=(root, repo_args, 78),
            ):
                self.assertEqual(
                    runtime.task_pr_ci_status(task_id, task=task, expected_head=head, max_age_seconds=0),
                    (None, "unknown"),
                )
        self.assertEqual(
            runtime.task_pr_ci_status(task_id, task=task, expected_head=head, max_age_seconds=0),
            ("OPEN", "success"),
        )

    def test_rejection_matrix_preserves_delivery_events_and_refuses_branch_and_lease_drift(self) -> None:
        head = self._git("rev-parse", "HEAD")

        # Sub-scenario 1A: delivered `review` whose remote branch vanished, with explicit
        # SHA-bound green OPEN CI (proving suppression is branch-HEAD verification, not unknown CI).
        delivered_review_id = "T-DELIVERED-REVIEW"
        review_sha = self._push_new_commit_to_origin_branch(
            f"task/{delivered_review_id}", "delivered-review.txt", "review work\n"
        )
        self._git("push", "origin", f":refs/heads/task/{delivered_review_id}")
        supervisor.runtime_ai_status.clear_ai_status_caches()

        review_fields = {
            "pr_number": 78,
            "delivery": {"verified_head": review_sha},
            "review_submission": {
                "pr_number": 78,
                "branch": f"task/{delivered_review_id}",
                "base_branch": "dev",
                "remote_sha": review_sha,
                "source_head": review_sha,
                "source_base": head,
                "source_authors": ["Claude"],
                "submitted_by": "Claude",
            },
        }
        review_task_seed = self._make_task(
            delivered_review_id,
            status="review",
            owner="Claude",
            reviewer="Codex",
            next="Submitted for review",
            **copy.deepcopy(review_fields),
        )
        self._seed_tasks(review_task_seed)
        self._configure_sha_bound_prs(
            {
                78: {
                    "number": 78,
                    "state": "OPEN",
                    "mergedAt": None,
                    "headRefOid": review_sha,
                    "headRefName": f"task/{delivered_review_id}",
                    "baseRefName": "dev",
                    "statusCheckRollup": self._green_ci_rollup(),
                }
            }
        )
        self.assertEqual(
            supervisor.runtime_ai_status.task_pr_ci_status(
                delivered_review_id,
                task=review_task_seed,
                expected_head=review_sha,
            ),
            ("OPEN", "success"),
        )
        self.assertEqual(
            supervisor.runtime_ai_status.task_pr_ci_status(
                delivered_review_id,
                task=review_task_seed,
                expected_head="0" * 40,
            ),
            (None, "unknown"),
        )
        supervisor.runtime_ai_status.clear_ai_status_caches()

        matrix_state = runtime_state.default_state()
        for _ in range(2):
            matrix_state.pop("task_reality_reconciled_at", None)
            supervisor.dispatch_ready_tasks(
                self.config, matrix_state, provider_report=self.PROVIDER_REPORT
            )
        self.assertIn((78, self.REPO_SLUG), [call.args for call in self._pr_record_stub.call_args_list])
        self.assertNotIn(f"task/{delivered_review_id}", self._remote_heads())
        self.assertEqual(self.read_events(), [])
        self.assertTrue(
            any(
                e["type"] == "task_reality_unresolved" and e.get("task_id") == delivered_review_id
                for e in self.read_logs()
            )
        )
        review_suppressed_logs = [
            e
            for e in self.read_logs()
            if e["type"] == "review_dispatch_suppressed" and e.get("task_id") == delivered_review_id
        ]
        self.assertTrue(review_suppressed_logs)
        self.assertIn(
            f"Cannot verify branch HEAD for task {delivered_review_id}",
            review_suppressed_logs[0]["message"],
        )
        self.assertNotIn("unresolved", review_suppressed_logs[0]["message"].lower())
        review_record = self.task_record(delivered_review_id)
        for field, expected in {
            "owner": "Claude",
            "reviewer": "Codex",
            "status": "review",
            "branch": f"task/{delivered_review_id}",
            **review_fields,
        }.items():
            self.assertEqual(review_record[field], expected)

        # Sub-scenario 1B: `review_approved` WITHOUT delivery.verified_head whose remote
        # branch vanished, with explicit SHA-bound green OPEN CI.
        approved_no_vh_id = "T-APPROVED-BRANCH-GONE"
        approved_no_vh_sha = self._push_new_commit_to_origin_branch(
            f"task/{approved_no_vh_id}", "approved-no-vh.txt", "approved work without vh\n"
        )
        self._git("push", "origin", f":refs/heads/task/{approved_no_vh_id}")
        supervisor.runtime_ai_status.clear_ai_status_caches()

        approved_no_vh_fields = {
            "pr_number": 79,
            "review_submission": {
                "pr_number": 79,
                "branch": f"task/{approved_no_vh_id}",
                "base_branch": "dev",
                "remote_sha": approved_no_vh_sha,
                "source_head": approved_no_vh_sha,
                "source_base": head,
                "source_authors": ["Codex"],
                "submitted_by": "Codex",
            },
            "approved_head": approved_no_vh_sha,
            "review_gate_sha": approved_no_vh_sha,
            "merge_route": {"head": approved_no_vh_sha, "route": "queued"},
        }
        approved_no_vh_seed = self._make_task(
            approved_no_vh_id,
            status="review_approved",
            owner="Codex",
            reviewer="Claude",
            next="Approved awaiting merge",
            **copy.deepcopy(approved_no_vh_fields),
        )
        self.write_board({**self.read_board(), "tasks": [approved_no_vh_seed]})
        self._configure_sha_bound_prs(
            {
                79: {
                    "number": 79,
                    "state": "OPEN",
                    "mergedAt": None,
                    "headRefOid": approved_no_vh_sha,
                    "headRefName": f"task/{approved_no_vh_id}",
                    "baseRefName": "dev",
                    "statusCheckRollup": self._green_ci_rollup(),
                }
            }
        )
        self.assertEqual(
            supervisor.runtime_ai_status.task_pr_ci_status(
                approved_no_vh_id,
                task=approved_no_vh_seed,
                expected_head=approved_no_vh_sha,
            ),
            ("OPEN", "success"),
        )
        supervisor.runtime_ai_status.clear_ai_status_caches()

        approved_no_vh_state = runtime_state.default_state()
        for _ in range(2):
            approved_no_vh_state.pop("task_reality_reconciled_at", None)
            supervisor.dispatch_ready_tasks(
                self.config, approved_no_vh_state, provider_report=self.PROVIDER_REPORT
            )
        self.assertIn((79, self.REPO_SLUG), [call.args for call in self._pr_record_stub.call_args_list])
        self.assertNotIn(f"task/{approved_no_vh_id}", self._remote_heads())
        self.assertEqual(self.read_events(), [])
        self.assertTrue(
            any(
                e["type"] == "task_reality_unresolved" and e.get("task_id") == approved_no_vh_id
                for e in self.read_logs()
            )
        )
        approved_unresolved_logs = [
            e
            for e in self.read_logs()
            if e["type"] == "approved_head_unresolved" and e.get("task_id") == approved_no_vh_id
        ]
        self.assertTrue(approved_unresolved_logs)
        self.assertIn(
            f"Cannot verify branch HEAD for task {approved_no_vh_id}",
            approved_unresolved_logs[0]["message"],
        )
        self.assertFalse(
            any(
                e["type"] == "ci_status_unresolved" and e.get("task_id") == approved_no_vh_id
                for e in self.read_logs()
            )
        )
        approved_no_vh_record = self.task_record(approved_no_vh_id)
        for field, expected in {
            "owner": "Codex",
            "reviewer": "Claude",
            "status": "review_approved",
            "branch": f"task/{approved_no_vh_id}",
            **approved_no_vh_fields,
        }.items():
            self.assertEqual(approved_no_vh_record[field], expected)

        # Sub-scenario 1C: `review_approved` WITH delivery.verified_head == approved_head,
        # tested under BOTH explicit CI controls (mismatched-SHA unresolved vs SHA-bound green OPEN).
        delivered_approved_id = "T-DELIVERED"
        approved_sha = self._push_new_commit_to_origin_branch(
            f"task/{delivered_approved_id}", "delivered-approved.txt", "approved work\n"
        )
        self._git("push", "origin", f":refs/heads/task/{delivered_approved_id}")
        supervisor.runtime_ai_status.clear_ai_status_caches()

        delivered_fields = {
            "pr_number": 77,
            "delivery": {"verified_head": approved_sha},
            "review_submission": {
                "pr_number": 77,
                "branch": f"task/{delivered_approved_id}",
                "base_branch": "dev",
                "remote_sha": approved_sha,
                "source_head": approved_sha,
                "source_base": head,
                "source_authors": ["Codex"],
                "submitted_by": "Codex",
            },
            "approved_head": approved_sha,
            "review_gate_sha": approved_sha,
            "merge_route": {"head": approved_sha, "route": "queued"},
        }
        approved_seed = self._make_task(
            delivered_approved_id,
            status="review_approved",
            owner="Codex",
            reviewer="Claude",
            next="Approved awaiting merge",
            **copy.deepcopy(delivered_fields),
        )
        self.write_board({**self.read_board(), "tasks": [approved_seed]})

        # Control (i): mismatched SHA yields unknown CI -> ci_status_unresolved alongside reality warning.
        self._configure_sha_bound_prs(
            {
                77: {
                    "number": 77,
                    "state": "OPEN",
                    "mergedAt": None,
                    "headRefOid": "1" * 40,
                    "headRefName": f"task/{delivered_approved_id}",
                    "baseRefName": "dev",
                    "statusCheckRollup": self._green_ci_rollup(),
                }
            }
        )
        self.assertEqual(
            supervisor.runtime_ai_status.task_pr_ci_status(
                delivered_approved_id,
                task=approved_seed,
                expected_head=approved_sha,
            ),
            (None, "unknown"),
        )
        supervisor.runtime_ai_status.clear_ai_status_caches()
        approved_state = runtime_state.default_state()
        approved_state.pop("task_reality_reconciled_at", None)
        supervisor.dispatch_ready_tasks(
            self.config, approved_state, provider_report=self.PROVIDER_REPORT
        )
        self.assertIn((77, self.REPO_SLUG), [call.args for call in self._pr_record_stub.call_args_list])
        self.assertEqual(self.read_events(), [])
        self.assertTrue(
            any(
                e["type"] == "task_reality_unresolved" and e.get("task_id") == delivered_approved_id
                for e in self.read_logs()
            )
        )
        self.assertTrue(
            any(
                e["type"] == "ci_status_unresolved" and e.get("task_id") == delivered_approved_id
                for e in self.read_logs()
            )
        )

        # Control (ii): exact SHA-bound green OPEN CI -> NO new ci_status_unresolved,
        # reality warning STILL fires for vanished remote branch, identity & delivery preserved.
        self._configure_sha_bound_prs(
            {
                77: {
                    "number": 77,
                    "state": "OPEN",
                    "mergedAt": None,
                    "headRefOid": approved_sha,
                    "headRefName": f"task/{delivered_approved_id}",
                    "baseRefName": "dev",
                    "statusCheckRollup": self._green_ci_rollup(),
                }
            }
        )
        supervisor.runtime_ai_status.clear_ai_status_caches()
        self.assertEqual(
            supervisor.runtime_ai_status.task_pr_ci_status(
                delivered_approved_id,
                task=approved_seed,
                expected_head=approved_sha,
            ),
            ("OPEN", "success"),
        )
        supervisor.runtime_ai_status.clear_ai_status_caches()
        log_count_before_green = len(self.read_logs())
        for _ in range(2):
            approved_state.pop("task_reality_reconciled_at", None)
            supervisor.dispatch_ready_tasks(
                self.config, approved_state, provider_report=self.PROVIDER_REPORT
            )
        self.assertIn((77, self.REPO_SLUG), [call.args for call in self._pr_record_stub.call_args_list])
        logs_after_green = self.read_logs()[log_count_before_green:]
        self.assertFalse(
            any(
                e["type"] == "ci_status_unresolved" and e.get("task_id") == delivered_approved_id
                for e in logs_after_green
            )
        )
        self.assertTrue(
            any(
                e["type"] == "task_reality_unresolved" and e.get("task_id") == delivered_approved_id
                for e in logs_after_green
            )
        )
        self.assertNotIn(f"task/{delivered_approved_id}", self._remote_heads())
        self.assertEqual(self.read_events(), [])
        approved_record = self.task_record(delivered_approved_id)
        for field, expected in {
            "owner": "Codex",
            "reviewer": "Claude",
            "status": "review_approved",
            "branch": f"task/{delivered_approved_id}",
            **delivered_fields,
        }.items():
            self.assertEqual(approved_record[field], expected)

        # Reset GH stubs before remaining non-PR scenarios.
        self._reset_pr_stubs()

        # Sub-scenario 2: unverified in_progress & delivered in_progress branch disappearance
        # through both dispatch_ready_tasks AND process_queue, plus no auto-clear on re-push.
        self.write_board({**self.read_board(), "tasks": []})
        unverified_id = "T-UNVERIFIED"
        delivered_wip_id = "T-DELIVERED-WIP"
        self._git("push", "origin", f"HEAD:refs/heads/task/{delivered_wip_id}")
        self._git("push", "origin", f":refs/heads/task/{delivered_wip_id}")
        supervisor.runtime_ai_status.clear_ai_status_caches()

        self._seed_tasks(
            self._make_task(unverified_id, status="in_progress", owner="Codex", next="Working"),
            self._make_task(
                delivered_wip_id,
                status="in_progress",
                owner="Codex",
                next="Delivered WIP",
                delivery={"verified_head": head},
            ),
        )
        wip_state = runtime_state.default_state()
        wip_state.pop("task_reality_reconciled_at", None)
        supervisor.dispatch_ready_tasks(
            self.config, wip_state, provider_report=self.PROVIDER_REPORT
        )
        self.assertNotIn(f"task/{unverified_id}", self._remote_heads())
        self.assertNotIn(f"task/{delivered_wip_id}", self._remote_heads())
        unverified_warning = self._exact_missing_branch_warning(unverified_id)
        delivered_wip_warning = self._exact_missing_branch_warning(delivered_wip_id)
        self.assertEqual(self.task_record(unverified_id)["next"], unverified_warning)
        self.assertEqual(self.task_record(delivered_wip_id)["next"], delivered_wip_warning)
        self.assertEqual(self.task_record(delivered_wip_id)["delivery"], {"verified_head": head})
        wip_unresolved = [
            e["task_id"]
            for e in self.read_logs()
            if e["type"] == "task_reality_unresolved" and e["task_id"] in {unverified_id, delivered_wip_id}
        ]
        self.assertEqual(sorted(wip_unresolved), [delivered_wip_id, unverified_id])
        wip_events = [
            e for e in self.read_events() if e.get("task_id") in {unverified_id, delivered_wip_id}
        ]
        self.assertEqual(
            sorted(e["task_id"] for e in wip_events),
            [delivered_wip_id, unverified_id],
        )
        wip_event_by_task = {e["task_id"]: e["event_id"] for e in wip_events}

        # Run process_queue: existing rules permit normal local takeover while preserving
        # delivery, branch, warning, and event records with zero guessed/auto-pushed remotes.
        self.assertTrue(
            worker_lifecycle.process_queue(self.config, wip_state, provider_report=self.PROVIDER_REPORT)
        )
        wip_workers: list[tuple[int, int]] = []
        for tid in (unverified_id, delivered_wip_id):
            evt_id = wip_event_by_task[tid]
            q_rec = wip_state["queue"]["events"][evt_id]
            self.assertEqual(q_rec["status"], "started")
            rid = q_rec["run_id"]
            worker = wip_state["workers"][rid]
            self.assertEqual(worker["status"], "running")
            child_pid = self._wait_for_worker_ready(worker, timeout=30.0)
            wip_workers.append((int(worker["pid"]), child_pid))
            lease = wip_state["worker_worktrees"]["leases"][tid]
            self.assertEqual(lease["branch"], f"task/{tid}")
            self.assertEqual(lease["last_queue_event_id"], evt_id)
            self.assertTrue(Path(lease["path"]).is_dir())
            rec = self.task_record(tid)
            self.assertEqual(rec["status"], "in_progress")
            self.assertEqual(rec["owner"], "Codex")
            self.assertEqual(rec["branch"], f"task/{tid}")
            # status_transition.sync_dispatched_task_status records the standard
            # owned_in_progress_dispatch re-dispatch note during process_queue.
            self.assertEqual(
                rec["next"], f"Supervisor re-dispatched {tid}; task remains in progress."
            )
        self.assertEqual(self.task_record(delivered_wip_id)["delivery"], {"verified_head": head})
        self.assertEqual(
            sorted(
                e["task_id"]
                for e in self.read_events()
                if e.get("task_id") in {unverified_id, delivered_wip_id}
            ),
            [delivered_wip_id, unverified_id],
        )
        self.assertEqual(self._remote_heads(), {"dev"})

        # While both remote branches are still absent, the next dispatch_ready_tasks pass
        # re-records the exact missing-branch warning without creating extra events or remotes.
        wip_state.pop("task_reality_reconciled_at", None)
        supervisor.dispatch_ready_tasks(
            self.config, wip_state, provider_report=self.PROVIDER_REPORT
        )
        self.assertEqual(self.task_record(unverified_id)["next"], unverified_warning)
        self.assertEqual(self.task_record(delivered_wip_id)["next"], delivered_wip_warning)
        self.assertEqual(self.task_record(delivered_wip_id)["delivery"], {"verified_head": head})
        self.assertEqual(
            sorted(
                e["task_id"]
                for e in self.read_events()
                if e.get("task_id") in {unverified_id, delivered_wip_id}
            ),
            [delivered_wip_id, unverified_id],
        )
        self.assertEqual(self._remote_heads(), {"dev"})

        # Pushing the delivered branch back must NOT auto-clear the warning or redispatch.
        self._git("push", "origin", f"HEAD:refs/heads/task/{delivered_wip_id}")
        supervisor.runtime_ai_status.clear_ai_status_caches()
        wip_state.pop("task_reality_reconciled_at", None)
        supervisor.dispatch_ready_tasks(
            self.config, wip_state, provider_report=self.PROVIDER_REPORT
        )
        self.assertEqual(self.task_record(delivered_wip_id)["next"], delivered_wip_warning)
        self.assertEqual(self.task_record(delivered_wip_id)["delivery"], {"verified_head": head})
        self.assertFalse(any(e["type"] == "task_reality_repaired" for e in self.read_logs()))
        self.assertEqual(
            sorted(
                e["task_id"]
                for e in self.read_events()
                if e.get("task_id") in {unverified_id, delivered_wip_id}
            ),
            [delivered_wip_id, unverified_id],
        )
        for runner_pid, child_pid in wip_workers:
            self._terminate_tracked_worker(runner_pid, child_pid, timeout=5.0)

        # Sub-scenario 3A: pending event vs mutated bound branch SHA on isolated origin.
        # Task remains completely dispatchable; process_queue refuses the stale SHA event.
        self.write_board({**self.read_board(), "tasks": []})
        sha_drift_id = "T-SHA-DRIFT"
        sha_drift_branch = f"task/{sha_drift_id}"
        sha_1 = self._push_new_commit_to_origin_branch(sha_drift_branch, "sha1.txt", "first sha\n")
        supervisor.runtime_ai_status.clear_ai_status_caches()
        self._seed_tasks(
            self._make_task(
                sha_drift_id,
                status="in_progress",
                owner="Codex",
                reviewer="Claude",
                branch=sha_drift_branch,
                delivery={"verified_head": sha_1},
            )
        )
        self.assertEqual(
            supervisor.runtime_ai_status.resolve_task_sha(sha_drift_id, force_refresh=True),
            sha_1,
        )
        sha_state = runtime_state.default_state()
        self.assertTrue(
            supervisor.dispatch_ready_tasks(self.config, sha_state, provider_report=self.PROVIDER_REPORT)
        )
        sha_events = [e for e in self.read_events() if e.get("task_id") == sha_drift_id]
        self.assertEqual(len(sha_events), 1)
        evt_sha = sha_events[0]
        self.assertEqual(evt_sha["reason"], "owned_in_progress_dispatch")
        self.assertIn(sha_1, evt_sha["event_key"])

        sha_2 = self._push_new_commit_to_origin_branch(sha_drift_branch, "sha2.txt", "second sha\n")
        self.assertNotEqual(sha_2, sha_1)
        supervisor.runtime_ai_status.clear_ai_status_caches()
        self.assertEqual(
            supervisor.runtime_ai_status.resolve_task_sha(sha_drift_id, force_refresh=True),
            sha_2,
        )
        self.assertTrue(
            worker_lifecycle.process_queue(self.config, sha_state, provider_report=self.PROVIDER_REPORT)
        )
        self.assertEqual(sha_state["queue"]["events"][evt_sha["event_id"]]["status"], "completed")
        self.assertEqual(
            sha_state["queue"]["events"][evt_sha["event_id"]]["skip_reason"], "stale_dispatch_event"
        )
        self.assertEqual(sha_state["workers"], {})
        self.assertTrue(
            any(
                e["type"] == "wake_skipped"
                and e.get("queue_event_id") == evt_sha["event_id"]
                and e.get("task_id") == sha_drift_id
                and "task state changed after the wake-up was queued" in e.get("message", "")
                for e in self.read_logs()
            )
        )
        self.assertEqual(
            [e["event_id"] for e in self.read_events() if e.get("task_id") == sha_drift_id],
            [evt_sha["event_id"]],
        )
        sha_task = self.task_record(sha_drift_id)
        self.assertEqual(sha_task["status"], "in_progress")
        self.assertEqual(sha_task["branch"], sha_drift_branch)
        self.assertEqual(sha_task["delivery"], {"verified_head": sha_1})

        # Sub-scenario 3B: real event identity mismatch while task stays dispatchable.
        self.write_board({**self.read_board(), "tasks": []})
        ident_id = "T-EVENT-ID"
        ident_branch = f"task/{ident_id}"
        sha_a = self._push_new_commit_to_origin_branch(ident_branch, "ident.txt", "identity seed\n")
        supervisor.runtime_ai_status.clear_ai_status_caches()
        self._seed_tasks(
            self._make_task(
                ident_id,
                status="todo",
                owner="Codex",
                reviewer="Claude",
                branch=ident_branch,
                delivery={"verified_head": sha_a},
            )
        )
        ident_state = runtime_state.default_state()
        self.assertTrue(
            supervisor.dispatch_ready_tasks(self.config, ident_state, provider_report=self.PROVIDER_REPORT)
        )
        ident_events = [e for e in self.read_events() if e.get("task_id") == ident_id]
        self.assertEqual(len(ident_events), 1)
        evt_ident = ident_events[0]
        self.assertEqual(evt_ident["reason"], "owned_ready_dispatch")

        # Keep task todo and owned by Codex, but mutate its reviewer identity.
        board = self.read_board()
        for task in board["tasks"]:
            if task["id"] == ident_id:
                task["reviewer"] = "Antigravity"
        self.write_board(board)
        self.assertTrue(
            worker_lifecycle.process_queue(self.config, ident_state, provider_report=self.PROVIDER_REPORT)
        )
        self.assertEqual(ident_state["queue"]["events"][evt_ident["event_id"]]["status"], "completed")
        self.assertEqual(
            ident_state["queue"]["events"][evt_ident["event_id"]]["skip_reason"], "stale_dispatch_event"
        )
        self.assertEqual(ident_state["workers"], {})
        self.assertTrue(
            any(
                e["type"] == "wake_skipped"
                and e.get("queue_event_id") == evt_ident["event_id"]
                and e.get("task_id") == ident_id
                for e in self.read_logs()
            )
        )
        self.assertEqual(
            [e["event_id"] for e in self.read_events() if e.get("task_id") == ident_id],
            [evt_ident["event_id"]],
        )
        self.assertEqual(self.task_record(ident_id)["delivery"], {"verified_head": sha_a})

        # Sub-scenario 3C: a live worker on another branch is missed, then after its stop
        # the takeover is refused (`wrong_branch`) in process_queue. No progress note, to
        # avoid the review_churn decision hold. That a live worker with a note is missed
        # once its event, branch or lease does not match is in
        # test_every_first_execution_fact_is_required_to_keep_unpublished_progress and in
        # test_a_card_that_cannot_be_read_costs_the_others_nothing.
        self.write_board({**self.read_board(), "tasks": []})
        mismatch_ctx = self.launch_first_dispatch_before_first_push(
            "T-MISMATCH",
            progress_note=None,
        )
        mismatch_state = mismatch_ctx["state"]
        self._git("checkout", "-B", "wrong-recovery-branch", cwd=mismatch_ctx["worktree_path"])
        mismatch_state.pop("task_reality_reconciled_at", None)
        supervisor.dispatch_ready_tasks(
            self.config, mismatch_state, provider_report=self.PROVIDER_REPORT
        )
        self.assertEqual(mismatch_state["workers"][mismatch_ctx["run_id"]]["status"], "running")
        self.assertTrue(supervisor.pid_is_alive(mismatch_ctx["pid"]))
        self.assertTrue(supervisor.pid_is_alive(mismatch_ctx["child_pid"]))
        self.assertEqual(
            self.task_record("T-MISMATCH")["next"],
            self._exact_missing_branch_warning("T-MISMATCH"),
        )
        self.assertNotIn("task/T-MISMATCH", self._remote_heads())
        self.assertNotIn("wrong-recovery-branch", self._remote_heads())
        self.assertEqual(
            self._git("branch", "--show-current", cwd=mismatch_ctx["worktree_path"]),
            "wrong-recovery-branch",
        )
        self.assertEqual(
            [e["event_id"] for e in self.read_events() if e.get("task_id") == "T-MISMATCH"],
            [mismatch_ctx["event_id"]],
        )
        self.assertEqual(self.task_record("T-MISMATCH")["branch"], "task/T-MISMATCH")

        self._terminate_tracked_worker(mismatch_ctx["pid"], mismatch_ctx["child_pid"], timeout=5.0)
        self.assertTrue(supervisor.reconcile_runtime_on_boot(self.config, mismatch_state))
        first_mismatch_evt = mismatch_ctx["event_id"]
        self.assertEqual(mismatch_state["queue"]["events"][first_mismatch_evt]["status"], "failed")

        self.run_dispatch_round(mismatch_state, force_reality_due=True)
        mismatch_events = [e for e in self.read_events() if e.get("task_id") == "T-MISMATCH"]
        self.assertEqual(len(mismatch_events), 2)
        second_mismatch_evt = mismatch_events[1]["event_id"]
        self.assertNotEqual(second_mismatch_evt, first_mismatch_evt)
        second_record = mismatch_state["queue"]["events"][second_mismatch_evt]
        self.assertEqual(second_record["status"], "failed")
        self.assertIn("wrong_branch", second_record["error"])
        self.assertEqual(self.task_record("T-MISMATCH")["branch"], "task/T-MISMATCH")
        self.assertEqual(
            [rid for rid, w in mismatch_state["workers"].items() if w.get("task_id") == "T-MISMATCH"],
            [mismatch_ctx["run_id"]],
        )
        self.assertTrue(
            any(
                e["type"] == "dispatch_preflight_blocked" and e.get("task_id") == "T-MISMATCH"
                for e in self.read_logs()
            )
        )

        # Sub-scenario 3D: active execution that ACTUALLY pushed to origin, then remote
        # branch vanished, WITH NO delivery evidence.
        self.write_board({**self.read_board(), "tasks": []})
        pv_ctx = self.launch_first_dispatch_before_first_push(
            "T-PUSHED-VANISHED-LIVE",
            progress_note=None,
        )
        pv_state = pv_ctx["state"]
        pv_id = pv_ctx["task_id"]
        pv_branch = pv_ctx["branch"]
        pv_wt: Path = pv_ctx["worktree_path"]
        pv_run_id = pv_ctx["run_id"]
        pv_event_id = pv_ctx["event_id"]
        self.assertFalse(task_reality.task_has_delivery_evidence(self.task_record(pv_id)))
        (pv_wt / "pushed.txt").write_text("real push before vanish\n", encoding="utf-8")
        self._git("add", "pushed.txt", cwd=pv_wt)
        self._git("commit", "-m", f"{pv_id}: real push", cwd=pv_wt)
        pv_sha = self._git("rev-parse", "HEAD", cwd=pv_wt)
        self._git("push", "-u", "origin", f"HEAD:refs/heads/{pv_branch}", cwd=pv_wt)
        supervisor.runtime_ai_status.clear_ai_status_caches()
        self.assertEqual(
            supervisor.runtime_ai_status.resolve_task_sha(pv_id, force_refresh=True),
            pv_sha,
        )
        self.run_dispatch_round(pv_state, force_reality_due=True)
        self.run_ai_status("Codex", "note", pv_id, "Progress after real push")
        self.assertEqual(self.task_record(pv_id)["next"], "Progress after real push")
        # Delete the remote branch while the worker stays live and has zero delivery evidence.
        self._git("push", "origin", f":refs/heads/{pv_branch}")
        supervisor.runtime_ai_status.clear_ai_status_caches()
        self.assertNotIn(pv_branch, self._remote_heads())
        self.assertFalse(task_reality.task_has_delivery_evidence(self.task_record(pv_id)))
        pv_state.pop("task_reality_reconciled_at", None)
        supervisor.dispatch_ready_tasks(
            self.config, pv_state, provider_report=self.PROVIDER_REPORT
        )
        self.assertEqual(pv_state["workers"][pv_run_id]["status"], "running")
        self.assertTrue(supervisor.pid_is_alive(pv_ctx["pid"]))
        self.assertTrue(supervisor.pid_is_alive(pv_ctx["child_pid"]))
        self.assertEqual(
            self.task_record(pv_id)["next"],
            self._exact_missing_branch_warning(pv_id),
        )
        self.assertTrue(
            any(
                e["type"] == "task_reality_unresolved" and e.get("task_id") == pv_id
                for e in self.read_logs()
            )
        )
        self.assertNotIn(pv_branch, self._remote_heads())
        self.assertFalse(task_reality.task_has_delivery_evidence(self.task_record(pv_id)))
        self.assertEqual(
            [e["event_id"] for e in self.read_events() if e.get("task_id") == pv_id],
            [pv_event_id],
        )
        self._terminate_tracked_worker(pv_ctx["pid"], pv_ctx["child_pid"], timeout=5.0)

        # Sub-scenario 4A: active worker with native progress note and expired lease —
        # verify native note is replaced by missing-branch warning while STILL LIVE, then
        # boot reconciliation terminates the expired worker and marks its event failed.
        self.write_board({**self.read_board(), "tasks": []})
        active_expired_note = "Active expired lease native progress before first push"
        active_expired_ctx = self.launch_first_dispatch_before_first_push(
            "T-ACTIVE-EXPIRED-LEASE",
            progress_note=active_expired_note,
        )
        active_expired_state = active_expired_ctx["state"]
        active_expired_run_id = active_expired_ctx["run_id"]
        active_expired_event_id = active_expired_ctx["event_id"]
        active_expired_pid = active_expired_ctx["pid"]
        active_expired_child_pid = active_expired_ctx["child_pid"]
        self.assertEqual(self.task_record("T-ACTIVE-EXPIRED-LEASE")["next"], active_expired_note)
        active_expired_worker = active_expired_state["workers"][active_expired_run_id]
        # Freeze only our verified runner so it cannot refresh stale markers
        # during the dispatch assertion; the runner and provider remain alive.
        self.assertTrue(self._pid_owned_by_fixture(active_expired_pid))
        self.addCleanup(lambda: os.kill(active_expired_pid, signal.SIGCONT)
                        if self._pid_owned_by_fixture(active_expired_pid) else None)
        os.kill(active_expired_pid, signal.SIGSTOP)
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline:
            runner_proc_status = Path(f"/proc/{active_expired_pid}/status").read_text(encoding="utf-8")
            if "State:\tT" in runner_proc_status:
                break
            time.sleep(0.01)
        self.assertIn("State:\tT", runner_proc_status, msg="Runner did not acknowledge SIGSTOP")
        valid_lease_until = active_expired_worker["lease_expires_at"]
        active_expired_worker["lease_expires_at"] = "2020-01-01T00:00:00Z"
        active_expired_worker["last_heartbeat_at"] = "2020-01-01T00:00:00Z"
        marker_paths = {
            key: active_expired_worker[key]
            for key in ("heartbeat_path", "runner_status_path")
        }
        marker_payloads = {}
        for path in marker_paths.values():
            marker_path = Path(path)
            marker = json.loads(marker_path.read_text(encoding="utf-8"))
            self.assertEqual(marker["run_id"], active_expired_run_id)
            self.assertEqual(marker["pid"], active_expired_pid)
            self.assertEqual(marker["child_pid"], active_expired_child_pid)
            self.assertEqual(marker["status"], "running")
            for key in ("last_heartbeat_at", "updated_at", "last_process_activity_at", "last_disk_activity_at"):
                if key in marker:
                    marker[key] = "2020-01-01T00:00:00Z"
            marker_path.write_text(json.dumps(marker) + "\n", encoding="utf-8")
            marker_payloads[path] = marker
        supervisor.update_worker_runtime_markers(active_expired_worker)
        self.assertEqual(active_expired_worker["last_heartbeat_at"], "2020-01-01T00:00:00Z")
        self.assertTrue(supervisor.worker_lease_is_expired(self.config, active_expired_worker))
        fresh_heartbeat_control = copy.deepcopy(active_expired_worker)
        fresh_heartbeat_control["last_heartbeat_at"] = common.utc_now()
        self.assertFalse(supervisor.worker_lease_is_expired(self.config, fresh_heartbeat_control))
        unexpired_control = copy.deepcopy(active_expired_worker)
        unexpired_control["lease_expires_at"] = valid_lease_until
        self.assertFalse(supervisor.worker_lease_is_expired(self.config, unexpired_control))
        self.assertEqual(active_expired_worker["queue_event_id"], active_expired_event_id)
        self.assertEqual(
            active_expired_state["worker_worktrees"]["leases"]["T-ACTIVE-EXPIRED-LEASE"]["last_queue_event_id"],
            active_expired_event_id,
        )
        self.assertEqual(
            self._git("branch", "--show-current", cwd=active_expired_ctx["worktree_path"]),
            active_expired_ctx["branch"],
        )

        active_expired_state.pop("task_reality_reconciled_at", None)
        supervisor.dispatch_ready_tasks(
            self.config, active_expired_state, provider_report=self.PROVIDER_REPORT
        )
        self.assertEqual(active_expired_state["workers"][active_expired_run_id]["status"], "running")
        self.assertTrue(supervisor.pid_is_alive(active_expired_pid))
        self.assertTrue(supervisor.pid_is_alive(active_expired_child_pid))
        self.assertEqual(
            self.task_record("T-ACTIVE-EXPIRED-LEASE")["next"],
            self._exact_missing_branch_warning("T-ACTIVE-EXPIRED-LEASE"),
        )
        self.assertTrue(
            any(
                e["type"] == "task_reality_unresolved"
                and e.get("task_id") == "T-ACTIVE-EXPIRED-LEASE"
                for e in self.read_logs()
            )
        )
        self.assertNotIn("task/T-ACTIVE-EXPIRED-LEASE", self._remote_heads())
        self.assertFalse(
            task_reality.task_has_delivery_evidence(self.task_record("T-ACTIVE-EXPIRED-LEASE"))
        )
        self.assertEqual({key: active_expired_worker[key] for key in marker_paths}, marker_paths)
        for path, marker in marker_payloads.items():
            self.assertEqual(json.loads(Path(path).read_text(encoding="utf-8")), marker)
        # Boot termination needs a runnable signal handler. Only now hide marker
        # refresh paths so the resumed runner cannot renew this expired lease.
        for key in marker_paths:
            active_expired_worker[key] = None
            active_expired_worker.get("metadata", {}).pop(key, None)
        os.kill(active_expired_pid, signal.SIGCONT)
        self.assertTrue(supervisor.reconcile_runtime_on_boot(self.config, active_expired_state))
        self._wait_for_worker_stopped(active_expired_pid, active_expired_child_pid, timeout=5.0)
        self.assertEqual(active_expired_state["workers"][active_expired_run_id]["status"], "failed")
        self.assertIn(
            "lease expired", active_expired_state["workers"][active_expired_run_id]["last_error"].lower()
        )
        self.assertEqual(
            active_expired_state["queue"]["events"][active_expired_event_id]["status"], "failed"
        )

        # Sub-scenario 4B: post-stop expired-lease recovery (progress_note=None to avoid
        # review_churn decision hold) — boot fails expired worker/event and dispatch queues
        # a fresh second event while preserving the original failed event.
        self.write_board({**self.read_board(), "tasks": []})
        expired_ctx = self.launch_first_dispatch_before_first_push(
            "T-EXPIRED-LEASE",
            progress_note=None,
        )
        expired_state = expired_ctx["state"]
        expired_run_id = expired_ctx["run_id"]
        expired_event_id = expired_ctx["event_id"]
        expired_pid = expired_ctx["pid"]
        expired_child_pid = expired_ctx["child_pid"]
        expired_worker = expired_state["workers"][expired_run_id]
        expired_worker["lease_expires_at"] = "2020-01-01T00:00:00Z"
        expired_worker["last_heartbeat_at"] = "2020-01-01T00:00:00Z"
        expired_worker["heartbeat_path"] = None
        expired_worker["runner_status_path"] = None
        if isinstance(expired_worker.get("metadata"), dict):
            expired_worker["metadata"]["heartbeat_path"] = None
            expired_worker["metadata"]["runner_status_path"] = None

        expired_state.pop("task_reality_reconciled_at", None)
        supervisor.dispatch_ready_tasks(
            self.config, expired_state, provider_report=self.PROVIDER_REPORT
        )
        self.assertEqual(expired_state["workers"][expired_run_id]["status"], "running")
        self.assertTrue(supervisor.pid_is_alive(expired_pid))
        self.assertTrue(supervisor.pid_is_alive(expired_child_pid))
        self.assertEqual(
            self.task_record("T-EXPIRED-LEASE")["next"],
            self._exact_missing_branch_warning("T-EXPIRED-LEASE"),
        )
        self.assertTrue(
            any(
                e["type"] == "task_reality_unresolved" and e.get("task_id") == "T-EXPIRED-LEASE"
                for e in self.read_logs()
            )
        )
        self.assertNotIn("task/T-EXPIRED-LEASE", self._remote_heads())
        self.assertFalse(task_reality.task_has_delivery_evidence(self.task_record("T-EXPIRED-LEASE")))

        self.assertTrue(supervisor.reconcile_runtime_on_boot(self.config, expired_state))
        self._wait_for_worker_stopped(expired_pid, expired_child_pid, timeout=5.0)
        self.assertEqual(expired_state["workers"][expired_run_id]["status"], "failed")
        self.assertIn("lease expired", expired_state["workers"][expired_run_id]["last_error"].lower())
        self.assertEqual(expired_state["queue"]["events"][expired_event_id]["status"], "failed")

        expired_state.pop("task_reality_reconciled_at", None)
        supervisor.dispatch_ready_tasks(
            self.config, expired_state, provider_report=self.PROVIDER_REPORT
        )
        self.assertEqual(
            self.task_record("T-EXPIRED-LEASE")["next"],
            self._exact_missing_branch_warning("T-EXPIRED-LEASE"),
        )
        self.assertEqual(expired_state["queue"]["events"][expired_event_id]["status"], "failed")
        expired_events = [e for e in self.read_events() if e.get("task_id") == "T-EXPIRED-LEASE"]
        self.assertEqual(len(expired_events), 2)
        self.assertEqual(expired_events[0]["event_id"], expired_event_id)
        replacement_event_id = expired_events[1]["event_id"]
        self.assertNotEqual(replacement_event_id, expired_event_id)
        self.assertTrue(
            worker_lifecycle.process_queue(self.config, expired_state, provider_report=self.PROVIDER_REPORT)
        )
        replacement_record = expired_state["queue"]["events"][replacement_event_id]
        self.assertEqual(replacement_record["status"], "started")
        replacement_run_id = replacement_record["run_id"]
        self.assertNotEqual(replacement_run_id, expired_run_id)
        replacement_worker = expired_state["workers"][replacement_run_id]
        replacement_child_pid = self._wait_for_worker_ready(replacement_worker)
        self.assertEqual(replacement_worker["queue_event_id"], replacement_event_id)
        self.assertNotEqual(replacement_worker["pid"], expired_pid)
        replacement_lease = copy.deepcopy(expired_state["worker_worktrees"]["leases"]["T-EXPIRED-LEASE"])
        self.assertEqual(replacement_lease["last_queue_event_id"], replacement_event_id)
        self.assertEqual(Path(replacement_lease["path"]), expired_ctx["worktree_path"])
        self.assertEqual(replacement_lease["branch"], expired_ctx["branch"])
        for _ in range(2):
            supervisor.poll_workers(self.config, expired_state, provider_report=self.PROVIDER_REPORT)
            self.run_dispatch_round(expired_state)
            runtime_state.save_runtime_state(self.config, expired_state)
            raw = json.loads(self.state_path.read_text(encoding="utf-8"))
            self.assertEqual(raw["workers"][expired_run_id]["status"], "failed")
            self.assertEqual(raw["workers"][expired_run_id]["queue_event_id"], expired_event_id)
            self.assertEqual(raw["queue"]["events"][expired_event_id]["status"], "failed")
            self.assertEqual(raw["workers"][replacement_run_id]["status"], "running")
            self.assertEqual(raw["worker_worktrees"]["leases"]["T-EXPIRED-LEASE"], replacement_lease)
            self.assertEqual(
                [e["event_id"] for e in self.read_events() if e.get("task_id") == "T-EXPIRED-LEASE"],
                [expired_event_id, replacement_event_id],
            )
            self.assertEqual(
                sorted(rid for rid, w in expired_state["workers"].items() if w.get("task_id") == "T-EXPIRED-LEASE"),
                sorted([expired_run_id, replacement_run_id]),
            )
        self._terminate_tracked_worker(replacement_worker["pid"], replacement_child_pid)
        self._assert_no_checkout_leakage()

    def test_first_execution_interrupted_two_boots_and_two_dispatch_rounds_takeover_once(self) -> None:
        ctx = self.launch_first_dispatch_before_first_push(
            "T-INT",
            progress_note=None,
        )
        initial_state = ctx["state"]
        task_id = ctx["task_id"]
        branch = ctx["branch"]
        first_event_id = ctx["event_id"]
        first_run_id = ctx["run_id"]
        first_pid = ctx["pid"]
        first_child_pid = ctx["child_pid"]
        worktree_path: Path = ctx["worktree_path"]

        # An unrelated open blocker must survive both boots and every later round.
        blocked_id = "T-INT-BLOCKED"
        self._seed_tasks(self._make_task(blocked_id, status="in_progress"))
        self._git("push", "origin", f"HEAD:refs/heads/task/{blocked_id}")
        self.run_ai_status("Codex", "blocker", blocked_id, "Awaiting an operator", "Human/Ops")
        kept_fields = ("status", "owner", "reviewer", "branch", "next", "waiting_for")
        blocked_record = {key: self.task_record(blocked_id)[key] for key in kept_fields}
        open_blockers = self.read_board()["blockers"]
        self.assertEqual([b["task_id"] for b in open_blockers], [blocked_id])

        original_jsonl = self.event_queue_path.read_text(encoding="utf-8")
        original_event = copy.deepcopy(self.read_events()[0])
        original_queue_record = copy.deepcopy(initial_state["queue"]["events"][first_event_id])
        original_request = copy.deepcopy(initial_state["workers"][first_run_id]["request_snapshot"])
        self.assertEqual(original_event["event_id"], first_event_id)
        self.assertEqual(original_queue_record["run_id"], first_run_id)
        self.assertTrue(original_request)
        runtime_state.save_runtime_state(self.config, initial_state)
        self.assertTrue(self.state_path.is_file())
        self.assertEqual(
            json.loads(self.state_path.read_text(encoding="utf-8"))["workers"][first_run_id]["request_snapshot"],
            original_request,
        )
        self.assertNotIn(branch, self._remote_heads())
        self._terminate_tracked_worker(first_pid, first_child_pid, timeout=5.0)
        self.assertNotIn(first_pid, self._active_workers)

        # Real Boot #1 runs load/save/reconcile/poll/prune/dispatch/process/save.
        # Failed JSONL payloads and queue records are compacted by real prune;
        # capture them BEFORE pruning, not as a new persistence mechanism.
        # Afterwards the disk worker retains request_snapshot plus event/run IDs
        # joined to worker_failed activity, not the complete original event or
        # queue lease/acquisition/processed/released timestamps and error record.
        boot1_state, boot1_capture, boot1_reconciled = self._run_supervisor_boot_cycle()
        self.assertEqual(boot1_capture["pre_reconcile_workers"][first_run_id]["status"], "running")
        self.assertTrue(boot1_reconciled)
        self.assertEqual(boot1_capture["pre_reconcile_jsonl"], original_jsonl)
        self.assertEqual(boot1_capture["pre_reconcile_workers"][first_run_id]["request_snapshot"], original_request)
        self.assertEqual(boot1_capture["pre_prune_jsonl"], original_jsonl)
        self.assertEqual(json.loads(boot1_capture["pre_prune_jsonl"]), original_event)
        reconciled = boot1_capture["post_reconcile_state"]
        self.assertEqual(reconciled["queue"]["events"][first_event_id]["status"], "failed")
        for boundary in (reconciled, boot1_capture["pre_prune_state"]):
            worker = boundary["workers"][first_run_id]
            record = boundary["queue"]["events"][first_event_id]
            self.assertEqual(worker["request_snapshot"], original_request)
            self.assertEqual(worker["queue_event_id"], first_event_id)
            self.assertEqual(worker["run_id"], first_run_id)
            self.assertEqual(worker["status"], "failed")
            self.assertEqual(record["status"], "failed")
            self.assertEqual(record["run_id"], first_run_id)
            self.assertEqual(record["lease_owner"], first_run_id)
            self.assertEqual(record["error"], worker["last_error"])
            self.assertTrue(record["processed_at"])
            self.assertEqual(record["lease_released_at"], record["processed_at"])
            for key, value in original_queue_record.items():
                if key not in {"status", "processed_at", "lease_released_at", "error"}:
                    self.assertEqual(record[key], value, msg=f"Original queue field changed: {key}")
        failure_before_prune = [
            e for e in boot1_capture["pre_prune_logs"]
            if e["type"] == "worker_failed" and e.get("worker_run_id") == first_run_id
        ]
        self.assertEqual(len(failure_before_prune), 1)
        self.assertEqual(failure_before_prune[0]["task_id"], task_id)
        self.assertEqual(failure_before_prune[0]["message"], reconciled["workers"][first_run_id]["last_error"])
        first_worker_after_boot1 = copy.deepcopy(boot1_state["workers"][first_run_id])
        self.assertEqual(first_worker_after_boot1["request_snapshot"], original_request)
        self.assertEqual(first_worker_after_boot1["status"], "failed")
        self.assertEqual(first_worker_after_boot1["queue_event_id"], first_event_id)
        self.assertEqual(first_worker_after_boot1["run_id"], first_run_id)
        self.assertIn("missing", first_worker_after_boot1["last_error"].lower())
        self.assertNotIn(first_event_id, boot1_state["queue"]["events"])
        events_after_boot1 = [e for e in self.read_events() if e.get("task_id") == task_id]
        self.assertEqual(len(events_after_boot1), 1)
        second_event_id = events_after_boot1[0]["event_id"]
        self.assertNotEqual(second_event_id, first_event_id)
        self.assertEqual(events_after_boot1[0]["reason"], "owned_in_progress_dispatch")
        second_run_id = boot1_state["queue"]["events"][second_event_id]["run_id"]
        self.assertNotEqual(second_run_id, first_run_id)
        second_worker = boot1_state["workers"][second_run_id]
        second_child_pid = self._wait_for_worker_ready(second_worker)
        lease_after_boot1 = copy.deepcopy(boot1_state["worker_worktrees"]["leases"][task_id])
        self.assertEqual(lease_after_boot1["last_queue_event_id"], second_event_id)
        self.assertEqual(Path(lease_after_boot1["path"]), worktree_path)
        self.assertEqual(lease_after_boot1["branch"], branch)
        failed_logs_after_boot1 = [
            e for e in self.read_logs()
            if e["type"] == "worker_failed" and e.get("worker_run_id") == first_run_id
        ]
        self.assertEqual(failed_logs_after_boot1, failure_before_prune)
        self.assertEqual(failed_logs_after_boot1[0]["task_id"], task_id)

        # Boot #2 also follows supervisor.run_once order: load -> stamp -> save -> reconcile (-> save).
        # `save_runtime_state` merges the disk failed worker back into memory BEFORE
        # `reconcile_runtime_on_boot`, so supervisor.py's failed-worker continuation branch
        # (`boot_handoff_recovery`) genuinely runs with zero duplicate failure logs.
        boot2_log_start = len(self.read_logs())
        boot2_state, boot2_capture, _boot2_reconciled = self._run_supervisor_boot_cycle()
        self.assertIn(first_run_id, boot2_capture["pre_reconcile_workers"])
        self.assertEqual(boot2_capture["pre_reconcile_workers"][first_run_id]["status"], "failed")
        boot2_new_logs = self.read_logs()[boot2_log_start:]
        self.assertTrue(
            any(
                e.get("trigger") == "boot_handoff_recovery"
                and e.get("worker_run_id") == first_run_id
                and e.get("task_id") == task_id
                for e in boot2_new_logs
            ),
            msg=f"Boot #2 did not execute failed-worker continuation branch; new logs={boot2_new_logs!r}",
        )
        self.assertEqual(boot2_state["workers"][first_run_id], first_worker_after_boot1)
        self.assertNotIn(first_event_id, boot2_state["queue"]["events"])
        self.assertEqual(boot2_state["worker_worktrees"]["leases"][task_id], lease_after_boot1)
        raw_after_boot2 = json.loads(self.state_path.read_text(encoding="utf-8"))
        self.assertEqual(raw_after_boot2["workers"][first_run_id], first_worker_after_boot1)
        self.assertEqual(raw_after_boot2["workers"][first_run_id]["request_snapshot"], original_request)
        self.assertNotIn(first_event_id, raw_after_boot2["queue"]["events"])
        self.assertEqual(raw_after_boot2["worker_worktrees"]["leases"][task_id], lease_after_boot1)
        self.assertEqual([e["event_id"] for e in self.read_events()], [second_event_id])
        self.assertEqual(boot2_state["workers"][second_run_id]["status"], "running")
        self.assertEqual(boot2_state["queue"]["events"][second_event_id]["run_id"], second_run_id)
        failed_logs_after_boot2 = [
            e for e in self.read_logs()
            if e["type"] == "worker_failed" and e.get("worker_run_id") == first_run_id
        ]
        self.assertEqual(len(failed_logs_after_boot2), 1)

        # Fresh loads omit terminal workers; the formal save merges their durable
        # history back. Neither boot nor subsequent polling may recreate a run.
        round1_state = runtime_state.load_runtime_state(self.config)
        supervisor.poll_workers(self.config, round1_state, provider_report=self.PROVIDER_REPORT)
        self.run_dispatch_round(round1_state, force_reality_due=True)
        self.assertEqual(
            [e["event_id"] for e in self.read_events() if e.get("task_id") == task_id],
            [second_event_id],
        )
        self.assertEqual(round1_state["queue"]["events"][second_event_id]["run_id"], second_run_id)
        self.assertEqual(round1_state["workers"][second_run_id]["status"], "running")
        self.assertNotEqual(second_worker["pid"], first_pid)
        runtime_state.save_runtime_state(self.config, round1_state)

        self.assertEqual(
            len(
                dispatch_engine.takeover_readiness(
                    self.config, round1_state, "codex", provider_report=self.PROVIDER_REPORT
                ).free_slots
            ),
            2,
        )
        self.assertEqual(sorted(round1_state["workers"]), sorted([first_run_id, second_run_id]))
        self.assertEqual(round1_state["workers"][first_run_id], first_worker_after_boot1)
        self.assertNotIn(first_event_id, round1_state["queue"]["events"])
        self.assertEqual(round1_state["queue"]["events"][second_event_id]["status"], "started")
        self.assertEqual(round1_state["workers"][second_run_id]["status"], "running")
        lease = round1_state["worker_worktrees"]["leases"][task_id]
        self.assertEqual(lease["last_queue_event_id"], second_event_id)
        self.assertEqual(lease["branch"], branch)
        self.assertEqual(Path(lease["path"]), worktree_path)
        raw_after_r1 = json.loads(self.state_path.read_text(encoding="utf-8"))
        self.assertEqual(raw_after_r1["workers"][first_run_id], first_worker_after_boot1)
        self.assertEqual(raw_after_r1["workers"][first_run_id]["request_snapshot"], original_request)
        self.assertEqual(raw_after_r1["workers"][second_run_id]["status"], "running")
        self.assertEqual(raw_after_r1["worker_worktrees"]["leases"][task_id]["last_queue_event_id"], second_event_id)

        # Post-boot Round #2 loads fresh from disk with a positive control task proving
        # codex_main still dispatches new work while T-INT stays at exactly one takeover.
        ctrl_int_id = "T-CTRL-INT"
        self._seed_tasks(self._make_task(ctrl_int_id, status="todo", branch=f"task/{ctrl_int_id}"))
        round2_state = runtime_state.load_runtime_state(self.config)
        self.assertEqual(list(round2_state["workers"]), [second_run_id])
        self.assertNotIn(first_event_id, round2_state["queue"]["events"])
        supervisor.poll_workers(self.config, round2_state, provider_report=self.PROVIDER_REPORT)
        self.run_dispatch_round(round2_state, force_reality_due=True)
        runtime_state.save_runtime_state(self.config, round2_state)

        ctrl_events = [e for e in self.read_events() if e.get("task_id") == ctrl_int_id]
        self.assertEqual(len(ctrl_events), 1)
        self.assertEqual(ctrl_events[0]["reason"], "owned_ready_dispatch")
        ctrl_event_id = ctrl_events[0]["event_id"]
        ctrl_run_id = round2_state["queue"]["events"][ctrl_event_id]["run_id"]
        ctrl_worker = round2_state["workers"][ctrl_run_id]
        self.assertEqual(ctrl_worker["status"], "running")
        ctrl_child_pid = self._wait_for_worker_ready(ctrl_worker, timeout=5.0)
        self.assertEqual(
            len(
                dispatch_engine.takeover_readiness(
                    self.config, round2_state, "codex", provider_report=self.PROVIDER_REPORT
                ).free_slots
            ),
            1,
        )
        self.assertEqual(
            [e["event_id"] for e in self.read_events() if e.get("task_id") == task_id],
            [second_event_id],
        )
        self.assertEqual(
            sorted(rid for rid, w in round2_state["workers"].items() if w.get("task_id") == task_id),
            sorted([first_run_id, second_run_id]),
        )
        self.assertEqual(round2_state["workers"][first_run_id], first_worker_after_boot1)
        raw_after_r2 = json.loads(self.state_path.read_text(encoding="utf-8"))
        self.assertEqual(raw_after_r2["workers"][first_run_id]["request_snapshot"], original_request)
        self.assertNotIn(first_event_id, round2_state["queue"]["events"])
        self.assertEqual(round2_state["queue"]["events"][second_event_id]["status"], "started")
        self.assertEqual(round2_state["workers"][second_run_id]["status"], "running")
        self.assertEqual(
            round2_state["worker_worktrees"]["leases"][task_id]["last_queue_event_id"],
            second_event_id,
        )

        # Post-boot Round #3 (second consecutive poll round after takeover, 1 free slot left)
        # still creates zero extra events or workers for either T-INT or T-CTRL-INT.
        round3_state = runtime_state.load_runtime_state(self.config)
        self.assertEqual(
            len(
                dispatch_engine.takeover_readiness(
                    self.config, round3_state, "codex", provider_report=self.PROVIDER_REPORT
                ).free_slots
            ),
            1,
        )
        supervisor.poll_workers(self.config, round3_state, provider_report=self.PROVIDER_REPORT)
        self.run_dispatch_round(round3_state, force_reality_due=True)
        runtime_state.save_runtime_state(self.config, round3_state)
        self.assertEqual(
            [e["event_id"] for e in self.read_events() if e.get("task_id") == task_id],
            [second_event_id],
        )
        self.assertEqual(
            [e["event_id"] for e in self.read_events() if e.get("task_id") == ctrl_int_id],
            [ctrl_event_id],
        )
        self.assertEqual(
            sorted(rid for rid, w in round3_state["workers"].items() if w.get("task_id") == task_id),
            sorted([first_run_id, second_run_id]),
        )
        self.assertEqual(round3_state["workers"][first_run_id], first_worker_after_boot1)
        self.assertNotIn(first_event_id, round3_state["queue"]["events"])
        self.assertEqual(round3_state["queue"]["events"][second_event_id]["status"], "started")
        self.assertEqual(round3_state["queue"]["events"][second_event_id]["run_id"], second_run_id)
        round3_lease = round3_state["worker_worktrees"]["leases"][task_id]
        self.assertEqual(round3_lease["last_queue_event_id"], second_event_id)
        self.assertEqual(round3_lease["branch"], branch)
        self.assertEqual(Path(round3_lease["path"]), worktree_path)
        raw_after_r3 = json.loads(self.state_path.read_text(encoding="utf-8"))
        self.assertEqual(raw_after_r3["workers"][first_run_id], first_worker_after_boot1)
        self.assertEqual(raw_after_r3["workers"][first_run_id]["request_snapshot"], original_request)
        self.assertNotIn(first_event_id, raw_after_r3["queue"]["events"])
        self.assertEqual(
            [e for e in self.read_logs() if e["type"] == "worker_failed" and e.get("worker_run_id") == first_run_id],
            failed_logs_after_boot1,
        )
        self.assertEqual(
            raw_after_r3["worker_worktrees"]["leases"][task_id]["last_queue_event_id"],
            second_event_id,
        )
        self.assertEqual(round3_state["workers"][second_run_id]["status"], "running")
        self.assertEqual(round3_state["workers"][ctrl_run_id]["status"], "running")
        self.assertTrue(supervisor.pid_is_alive(second_worker["pid"]))
        self.assertTrue(supervisor.pid_is_alive(second_child_pid))
        self.assertTrue(supervisor.pid_is_alive(ctrl_worker["pid"]))
        self.assertTrue(supervisor.pid_is_alive(ctrl_child_pid))
        self._terminate_tracked_worker(ctrl_worker["pid"], ctrl_child_pid, timeout=5.0)
        self.assertEqual(self.read_board()["blockers"], open_blockers)
        self.assertEqual({key: self.task_record(blocked_id)[key] for key in kept_fields}, blocked_record)
        # The takeover is not the first execution, so the original rule still reports it.
        self.assertEqual(self.task_record(task_id)["next"], self._exact_missing_branch_warning(task_id))
        self._terminate_tracked_worker(second_worker["pid"], second_child_pid, timeout=5.0)
        self._assert_no_checkout_leakage()

    def test_a_slow_git_command_stays_within_round_budget_and_advances_queue_and_heartbeat(self) -> None:
        ctx = self.launch_first_dispatch_before_first_push("T-SLOW-GIT", progress_note="Working before first push")
        warning = self._exact_missing_branch_warning("T-SLOW-GIT")
        # A harmless include and an objectFormat entry have the source check parse
        # configuration with `git config --no-includes --file -`.
        extra_cfg = self.tmp_path / "safe-extra.gitconfig"
        extra_cfg.write_text("[core]\n\tbare = false\n", encoding="utf-8")
        self._git("config", "--add", "include.path", str(extra_cfg))
        self._git("config", "core.repositoryformatversion", "1")
        self._git("config", "extensions.objectFormat", "sha1")
        state = copy.deepcopy(ctx["state"])
        real_git = shutil.which("git")
        slow, calls_log = self.tmp_path / "slow-command", self.tmp_path / "slow-calls.log"
        wrapper = self.bin_dir / "git"
        wrapper.write_text(
            "#!/bin/sh\n"
            f'if [ -f "{slow}" ]; then\n'
            f'  case " $* " in *" $(cat "{slow}") "*)\n'
            f'    echo "$*" >> "{calls_log}"\n'
            f'    rm -f "{slow}"\n'
            "    exec sleep 120\n"
            "    ;;\n"
            "  esac\n"
            "fi\n"
            f'exec "{real_git}" "$@"\n',
            encoding="utf-8",
        )
        wrapper.chmod(0o755)
        real_reconcile = dispatch_engine.reconcile_task_reality
        real_lists = dispatch_engine._remote_branch_names
        for control_id, command in (
            ("T-CTRL-PARSER", "config --no-includes --file -"),
            ("T-CTRL-COMMON-DIR", "rev-parse --path-format=absolute --git-common-dir"),
        ):
            with self.subTest(command):
                board = self.read_board()
                next(task for task in board["tasks"] if task["id"] == "T-SLOW-GIT")["next"] = "Working before first push"
                self.write_board(board)
                self._seed_tasks(self._make_task(control_id, status="todo"))
                state.pop("task_reality_reconciled_at", None)
                runtime_state.save_runtime_state(self.config, state)
                calls_log.unlink(missing_ok=True)
                lists: list[Any] = []
                reconcile_elapsed: list[float] = []

                def arm_after_list1(*args: Any, _lists=lists, _command=command, **kwargs: Any) -> set[str] | None:
                    _lists.append(real_lists(*args, **kwargs))
                    if len(_lists) == 1:
                        slow.write_text(_command, encoding="utf-8")
                    return _lists[-1]

                def timed_reconcile(*args: Any, _elapsed=reconcile_elapsed, **kwargs: Any) -> bool:
                    t0 = time.monotonic()
                    try:
                        return real_reconcile(*args, **kwargs)
                    finally:
                        slow.unlink(missing_ok=True)
                        _elapsed.append(time.monotonic() - t0)

                started_at = datetime.now(UTC).replace(microsecond=0)
                started_mono = time.monotonic()
                with (
                    mock.patch.object(dispatch_engine, "TASK_REALITY_RECHECK_BUDGET_SECONDS", 8.0),
                    mock.patch.object(dispatch_engine, "reconcile_task_reality", side_effect=timed_reconcile),
                    mock.patch.object(dispatch_engine, "_remote_branch_names", side_effect=arm_after_list1),
                    mock.patch.dict(os.environ, {"PATH": f"{self.bin_dir}{os.pathsep}{os.environ['PATH']}"}),
                ):
                    self.assertEqual(shutil.which("git"), str(wrapper))
                    state, _capture, _reconciled = self._run_supervisor_boot_cycle()
                self.assertLess(time.monotonic() - started_mono, 90.0)
                self.assertTrue(reconcile_elapsed)
                self.assertLess(reconcile_elapsed[0], 14.0)
                self.assertIn(command, calls_log.read_text(encoding="utf-8"))
                self.assertEqual(self.task_record("T-SLOW-GIT")["next"], warning)
                (control,) = [run for run in state["workers"].values() if run.get("task_id") == control_id]
                self.assertEqual(control["status"], "running")
                self.assertGreaterEqual(
                    runtime_state._proven_time(state["supervisor"]["last_heartbeat_at"]), started_at
                )
                self._wait_for_worker_ready(control, timeout=30.0)
        self._cleanup_active_workers(timeout=5.0)
        self._assert_no_checkout_leakage()

    def test_disks_that_do_not_answer_cost_a_boot_neither_the_healthy_card_nor_the_queue(self) -> None:
        """Two boots with one card's history out of reach, then the registry itself, then another one's checkout."""
        slow = self.launch_first_dispatch_before_first_push("T-A-UNREAD", progress_note="Unread")
        healthy = self.launch_first_dispatch_before_first_push(
            "T-B-HEALTHY", progress_note="Healthy", state=slow["state"]
        )
        self._seed_tasks(self._make_task("T-CONTROL", status="todo"))
        state = healthy["state"]
        runs = {run_id: worker["pid"] for run_id, worker in state["workers"].items()}
        fake_gh = self.bin_dir / "gh"
        fake_gh.write_text("#!/bin/sh\necho '[]'\n", encoding="utf-8")
        fake_gh.chmod(0o755)
        hung_gh = self.bin_dir / "hung-gh"
        hung_gh.write_text("#!/bin/sh\nexec sleep 120\n", encoding="utf-8")
        hung_gh.chmod(0o755)
        release, armed, spent = threading.Event(), [], []
        self.addCleanup(release.set)
        hanging: set[str] = set()
        stuck: list[tuple[str, threading.Thread]] = []
        asking: list[threading.Thread] = []
        real_resolve, real_file = multi_repo_registry.resolve_repository, tempfile.TemporaryFile
        real_gh, real_reconcile = github_bus.run_gh_process, dispatch_engine.reconcile_task_reality
        real_round, real_bytes = self._reality_round, Path.read_bytes
        its_process = Path(f"/proc/{slow['pid']}/cmdline")
        real_changed, real_read = worker_workspace._FileWatch.changed, os.read
        batches: list[int] = []

        # Others write all the time, also while it is read what they wrote.
        def changed(watch, *args):
            self._write_unrelated(self.repo_root / ".git", 1500)
            return real_changed(watch, *args)

        def read(handle, size):
            answer = real_read(handle, size)
            if "inotify" in os.readlink(f"/proc/self/fd/{handle}"):
                batches.append(len(answer))
                self._write_unrelated(self.repo_root / ".git")
            return answer

        def hang(what: str) -> None:
            if not release.is_set():
                stuck.append((what, threading.current_thread()))
                release.wait(60)

        def resolve(config, repo_id):
            if armed and repo_id in hanging:
                hang(repo_id)
            return real_resolve(config, repo_id)

        class Unread:
            """What a process wrote before it ended, on a disk that no longer answers."""

            def __init__(self, file) -> None:
                self.file = file

            def __enter__(self):
                return self

            def __exit__(self, *_exc) -> None:
                self.file.close()

            def __getattr__(self, name):
                return getattr(self.file, name)

            def read(self) -> bytes:
                hang("gh output")
                return self.file.read()

        def gh(args, **kwargs):
            ref = parse_qs(args[1].partition("?")[2]).get("ref", [""])[0]
            if not ref.endswith(slow["branch"]) or not hanging & {"gh", "gh output"}:
                return real_gh(args, **kwargs)
            if "gh" in hanging:
                hanging.add("process")
                return self.real_run_gh_process(args, **{**kwargs, "gh_binary": str(hung_gh)})
            asking.append(threading.current_thread())
            try:
                return self.real_run_gh_process(args, **{**kwargs, "gh_binary": str(fake_gh)})
            finally:
                asking.clear()

        def read_bytes(path):
            if armed and "process" in hanging and path == its_process:
                hang("process")
            return real_bytes(path)

        def temporary_file(*args, **kwargs):
            file = real_file(*args, **kwargs)
            return Unread(file) if threading.current_thread() in asking else file

        def reconcile(*args, **kwargs):
            began = time.monotonic()
            try:
                return real_reconcile(*args, **kwargs)
            finally:
                spent.append(time.monotonic() - began)
                armed.clear()

        def watched(run, *names: str) -> dict[str, tuple[bool | None, bool]]:
            hanging.clear()
            hanging.update(names)
            stuck.clear()
            with mock.patch.object(self, "_reality_round", run):
                _reads, judged = self._watched_round(
                    copy.deepcopy(state), after={"list 1": lambda: armed.append(True)}
                )
            self.assertNotIn(threading.main_thread(), [thread for _what, thread in stuck])
            self.assertLess(spent[-1], 23.0)
            # Whatever they say now comes too late, and nothing stands in the way of the next round.
            release.set()
            for _what, thread in stuck:
                thread.join(30)
                self.assertFalse(thread.is_alive())
            release.clear()
            return {card: judged[card] for card in ("T-A-UNREAD", "T-B-HEALTHY")}

        booted: list[dict[str, Any]] = []
        board = self.read_board()
        warned = self._exact_missing_branch_warning("T-A-UNREAD")
        with (
            mock.patch.object(multi_repo_registry, "resolve_repository", resolve),
            mock.patch.object(github_bus, "run_gh_process", gh),
            mock.patch.object(tempfile, "TemporaryFile", temporary_file),
            mock.patch.object(worker_workspace._FileWatch, "changed", changed),
            mock.patch.object(os, "read", read),
            mock.patch.object(Path, "read_bytes", read_bytes),
            mock.patch.object(dispatch_engine, "reconcile_task_reality", reconcile),
            mock.patch.object(dispatch_engine, "TASK_REALITY_RECHECK_BUDGET_SECONDS", 20.0),
        ):
            # A `gh` that ended and left an answer nobody can read; then one that does
            # not end, and after it the run's own process does not say who it is. Both
            # lists are answered: what is missing is missing.
            for history, waited_for in (("gh output", "gh output"), ("gh", "process")):
                with self.subTest("boot", hanging=history):
                    boot_started = datetime.now(UTC).replace(microsecond=0)
                    state.pop("task_reality_reconciled_at", None)
                    runtime_state.save_runtime_state(self.config, state)
                    judged = watched(
                        lambda _state: booted.append(self._run_supervisor_boot_cycle()[0]), "oday_data_platform", history
                    )
                    self.assertEqual(judged, {"T-A-UNREAD": (False, False), "T-B-HEALTHY": (None, False)})
                    self.assertTrue(batches)
                    batches.clear()
                    # Whose disk this pass has no business with is not even looked at.
                    self.assertEqual([what for what, _thread in stuck], [waited_for])
                    self.assertEqual(self.task_record("T-A-UNREAD")["next"], warned)
                    self.assertEqual(self.task_record("T-B-HEALTHY")["next"], "Healthy")
                    state = booted[-1]
                    self.assertEqual({run_id: state["workers"][run_id]["pid"] for run_id in runs}, runs)
                    (control,) = [run for run in state["workers"].values() if run["task_id"] == "T-CONTROL"]
                    self.assertEqual((control["status"], len(state["workers"])), ("running", 3))
                    self.assertGreaterEqual(
                        runtime_state._proven_time(state["supervisor"]["last_heartbeat_at"]), boot_started
                    )
                    self._wait_for_worker_ready(control, timeout=30.0)
                    now = self.read_board()
                    next(task for task in now["tasks"] if task["id"] == "T-A-UNREAD")["next"] = "Unread"
                    self.write_board(now)
            # Once the unrelated write storm stops, the healthy card resolves back to (False, True).
            with mock.patch.object(worker_workspace._FileWatch, "changed", real_changed), mock.patch.object(
                os, "read", real_read
            ):
                _reads_calm, judged_calm = self._watched_round(copy.deepcopy(state))
            self.assertEqual(judged_calm["T-B-HEALTHY"], (False, True))
            self.assertEqual(self.task_record("T-B-HEALTHY")["next"], "Healthy")
            # This repository's own registration: in time, nobody can say whose the leases are.
            judged = watched(real_round, "pantheon")
            self.assertEqual(judged, dict.fromkeys(judged, (False, False)))
            self.assertEqual([what for what, _thread in stuck], ["pantheon"])
            # A card with an open PR names its repository, and the one registered in
            # front of it does not answer from the start.
            self.write_board({**board, "tasks": [
                self._make_task("T-OPEN-PR", status="blocked", pr_number=77, repository="odayplus", next="Waiting")
            ]})
            self._git("push", "origin", "HEAD:refs/heads/task/renamed")
            self._pr_record_stub.side_effect = lambda number, *_args, **_limits: {
                "number": number, "state": "OPEN", "merged": False, "headRefName": "task/renamed", "isCrossRepository": False,
            }
            self.config["coordination"]["repositories"] = {
                "pantheon": {"repo": "other-owner/other", "local_path": str(self.tmp_path)},
                "odayplus": {"repo": self.REPO_SLUG, "local_path": str(self.repo_root), "default_branch": "dev"},
            }
            stuck.clear()
            armed.append(True)
            supervisor.dispatch_ready_tasks(
                self.config, runtime_state.default_state(), provider_report=self.PROVIDER_REPORT
            )
            self.assertLess(spent[-1], 23.0)
            self.assertEqual(stuck, [])
            record = self.task_record("T-OPEN-PR")
            self.assertEqual((record["branch"], record["next"]), ("task/renamed", "Waiting"))
        release.set()
        self._cleanup_active_workers(timeout=5.0)
        self._assert_no_checkout_leakage()

    def test_slow_multi_card_pr_reads_skip_history_and_preserve_second_refs_check_and_heartbeat(self) -> None:
        note = "Live card kept unpublished while PR reads hang"
        ctx = self.launch_first_dispatch_before_first_push("T-PR-BUDGET-LIVE", progress_note=note)
        live_id = ctx["task_id"]

        done_ids = [f"T-DONE-PR-{i}" for i in range(1, 5)]
        active_pr_ids = ["T-SLOW-PR-1", "T-SLOW-PR-2"]
        healthy_missing_id = "T-HEALTHY-PR-MISSING"
        healthy_closed_id = "T-HEALTHY-PR-CLOSED"
        missing_non_pr_id = "T-NO-PR-MISSING"
        control_id = "T-PR-BUDGET-CTRL"
        known_branch = "dev"

        seeded = [
            self._make_task(
                tid,
                status="done",
                branch=f"task/{tid}",
                pr_number=500 + idx,
            )
            for idx, tid in enumerate(done_ids)
        ]
        seeded.append(
            self._make_task(
                active_pr_ids[0],
                status="in_progress",
                branch=known_branch,
                pr_number=600,
                next=f"Original PR note {active_pr_ids[0]}",
            )
        )
        seeded.append(
            self._make_task(
                healthy_missing_id,
                status="in_progress",
                owner="Claude",
                reviewer="Codex",
                branch=f"task/{healthy_missing_id}",
                pr_number=650,
                next="Original healthy missing PR note",
            )
        )
        seeded.append(
            self._make_task(
                healthy_closed_id,
                status="in_progress",
                owner="Claude",
                reviewer="Codex",
                branch=known_branch,
                pr_number=651,
                next="Original healthy closed PR note",
            )
        )
        seeded.append(
            self._make_task(
                active_pr_ids[1],
                status="in_progress",
                branch=known_branch,
                pr_number=601,
                next=f"Original PR note {active_pr_ids[1]}",
            )
        )
        seeded.append(
            self._make_task(
                missing_non_pr_id,
                status="in_progress",
                branch=f"task/{missing_non_pr_id}",
                next="Stale non-PR note",
            )
        )
        seeded.append(self._make_task(control_id, status="todo"))
        self._seed_tasks(*seeded)

        state = copy.deepcopy(ctx["state"])
        state.pop("task_reality_reconciled_at", None)
        runtime_state.save_runtime_state(self.config, state)

        hang_gh = self.tmp_path / "hang-pr-gh.sh"
        hang_gh.write_text("#!/bin/sh\nexec sleep 120\n", encoding="utf-8")
        hang_gh.chmod(0o755)
        list_calls = [0]
        real_gh_process = self.real_run_gh_process
        fixture_gh_process = github_bus.run_gh_process
        real_lists = dispatch_engine._remote_branch_names
        pr_call_args: list[list[str]] = []
        pr_timeouts: list[float] = []

        def spy_lists(*args: Any) -> set[str] | None:
            list_calls[0] += 1
            return real_lists(*args)

        def mixed_pr_gh(
            args: list[str],
            *,
            timeout_seconds: float = 8.0,
            gh_binary: str | None = None,
            **kwargs: Any,
        ):
            if args[:2] == ["pr", "view"]:
                pr_call_args.append(list(args))
                pr_timeouts.append(timeout_seconds)
                if args[2] == "651":
                    return subprocess.CompletedProcess(
                        args,
                        0,
                        json.dumps(
                            {
                                "number": 651,
                                "state": "CLOSED",
                                "mergedAt": None,
                                "headRefName": known_branch,
                            }
                        ),
                        "",
                    )
                if args[2] == "650":
                    return subprocess.CompletedProcess(
                        args,
                        0,
                        json.dumps(
                            {
                                "number": 650,
                                "state": "OPEN",
                                "mergedAt": None,
                                "headRefName": f"task/{healthy_missing_id}",
                            }
                        ),
                        "",
                    )
                return real_gh_process([], timeout_seconds=timeout_seconds, gh_binary=str(hang_gh))
            return fixture_gh_process(
                args, timeout_seconds=timeout_seconds, gh_binary=gh_binary, **kwargs
            )

        reconcile_elapsed: list[float] = []
        missing_next_after_reconcile: list[str] = []
        healthy_missing_next_after_reconcile: list[str] = []
        real_reconcile = dispatch_engine.reconcile_task_reality

        def timed_reconcile(*args: Any, **kwargs: Any) -> bool:
            t0 = time.monotonic()
            try:
                return real_reconcile(*args, **kwargs)
            finally:
                reconcile_elapsed.append(time.monotonic() - t0)
                missing_next_after_reconcile.append(self.task_record(missing_non_pr_id)["next"])
                healthy_missing_next_after_reconcile.append(self.task_record(healthy_missing_id)["next"])

        # Round 1: github_bus.load_config fails AND slow PRs sit in front.
        # Timeout must stay clamped below the 1.6s pr_end slice (never 8s default),
        # second refs list must still run, healthy PR behind with vanished branch
        # must still alert without falsely claiming "no open PR", control card
        # dispatches once, and heartbeat advances.
        started_at = datetime.now(UTC).replace(microsecond=0)
        started_mono = time.monotonic()
        with (
            mock.patch.object(dispatch_engine, "TASK_REALITY_RECHECK_BUDGET_SECONDS", 10.0),
            mock.patch.object(dispatch_engine, "reconcile_task_reality", side_effect=timed_reconcile),
            mock.patch.object(dispatch_engine, "_pull_request_record", self.real_pull_request_record),
            mock.patch.object(dispatch_engine, "_remote_branch_names", side_effect=spy_lists),
            mock.patch.object(github_bus, "load_config", side_effect=RuntimeError("config unreadable")),
            mock.patch.object(github_bus, "run_gh_process", side_effect=mixed_pr_gh),
            mock.patch.object(github_bus, "resolve_gh_binary", return_value=str(hang_gh)),
        ):
            after, _capture, _reconciled = self._run_supervisor_boot_cycle()
        elapsed = time.monotonic() - started_mono
        self.assertTrue(reconcile_elapsed)
        self.assertLess(reconcile_elapsed[0], 16.0)
        self.assertLess(elapsed, 90.0)
        # Historical done cards must never be queried.
        self.assertTrue(pr_call_args)
        self.assertFalse(any(str(500 + i) in call for call in pr_call_args for i in range(10)))
        self.assertTrue(any(str(600) in call for call in pr_call_args))
        # Even when github_bus.load_config raises, timeout stays clamped to pr_end slice.
        self.assertTrue(all(t <= 4.3 for t in pr_timeouts), f"unclamped timeouts: {pr_timeouts}")
        # Second branch list must still run despite hanging PR reads.
        self.assertGreaterEqual(list_calls[0], 2)
        self.assertEqual(self.task_record(live_id)["next"], note)
        self.assertEqual(
            missing_next_after_reconcile,
            [self._exact_missing_branch_warning(missing_non_pr_id)],
        )
        # Healthy PR card behind slow PRs still reports vanished delivered branch on Round 1.
        self.assertTrue(healthy_missing_next_after_reconcile)
        healthy_missing_next = healthy_missing_next_after_reconcile[0]
        self.assertIn("does not exist on the remote", healthy_missing_next)
        self.assertIn("its PR status could not be verified", healthy_missing_next)
        self.assertNotIn("no open PR names a replacement", healthy_missing_next)
        self.assertTrue(
            any(
                entry["type"] == "task_reality_unresolved"
                and entry.get("task_id") == healthy_missing_id
                for entry in self.read_logs()
            )
        )
        self.assertTrue(
            any(
                entry["type"] == "task_reality_unresolved"
                and entry.get("task_id") == missing_non_pr_id
                for entry in self.read_logs()
            )
        )
        for tid in active_pr_ids:
            self.assertEqual(self.task_record(tid)["next"], f"Original PR note {tid}")
        ctrl_runs = [run for run in after["workers"].values() if run.get("task_id") == control_id]
        self.assertEqual([run["status"] for run in ctrl_runs], ["running"])
        self.assertGreaterEqual(runtime_state._proven_time(after["supervisor"]["last_heartbeat_at"]), started_at)
        self.assertTrue(after["task_reality"]["pr_cursor"])
        self.assertGreaterEqual(after["task_reality"]["pr_cursor_revision"], 1)

        # Round 2+: formal load/save interleaved with a stale second writer that
        # loaded BEFORE reconcile and saves AFTER supervisor saves, proving the
        # revisioned task_reality PR cursor never rolls back on disk and healthy
        # PR 651 is reached while independent missing-branch alerts remain.
        current_rev = after["task_reality"]["pr_cursor_revision"]
        for _ in range(len(active_pr_ids) + 3):
            if "closed without merging" in self.task_record(healthy_closed_id)["next"]:
                break
            stale_writer = runtime_state.load_runtime_state(self.config)
            sup_state = runtime_state.load_runtime_state(self.config)
            sup_state.pop("task_reality_reconciled_at", None)
            with (
                mock.patch.object(dispatch_engine, "TASK_REALITY_RECHECK_BUDGET_SECONDS", 10.0),
                mock.patch.object(dispatch_engine, "_pull_request_record", self.real_pull_request_record),
                mock.patch.object(github_bus, "run_gh_process", side_effect=mixed_pr_gh),
                mock.patch.object(github_bus, "resolve_gh_binary", return_value=str(hang_gh)),
            ):
                dispatch_engine.reconcile_task_reality(self.config, self.read_board(), sup_state)
            runtime_state.save_runtime_state(self.config, sup_state)
            expected_rev = sup_state["task_reality"]["pr_cursor_revision"]
            expected_cursor = sup_state["task_reality"]["pr_cursor"]
            self.assertGreater(expected_rev, current_rev)
            runtime_state.save_runtime_state(self.config, stale_writer)
            reloaded = runtime_state.load_runtime_state(self.config)
            self.assertEqual(reloaded["task_reality"]["pr_cursor_revision"], expected_rev)
            self.assertEqual(reloaded["task_reality"]["pr_cursor"], expected_cursor)
            current_rev = expected_rev
        self.assertIn("closed without merging", self.task_record(healthy_closed_id)["next"])
        self.assertIn("does not exist on the remote", self.task_record(healthy_missing_id)["next"])
        self.assertIn("does not exist on the remote", self.task_record(missing_non_pr_id)["next"])
        self.assertEqual(self.task_record(live_id)["next"], note)
        self.assertEqual(
            [run["run_id"] for run in after["workers"].values() if run.get("task_id") == control_id],
            [ctrl_runs[0]["run_id"]],
        )
        self._wait_for_worker_ready(ctrl_runs[0], timeout=30.0)
        self._cleanup_active_workers(timeout=5.0)
        self._assert_no_checkout_leakage()

    def test_tail_origin_read_rechecks_lease_pid_worktree_and_blocks_foreign_push_mask(self) -> None:
        note = "Working before tail origin recheck"
        ctx = self.launch_first_dispatch_before_first_push("T-TAIL-RECHECK", progress_note=note)
        task_id, branch, wt_path, run_id, event_id, state = (
            ctx["task_id"],
            ctx["branch"],
            ctx["worktree_path"],
            ctx["run_id"],
            ctx["event_id"],
            ctx["state"],
        )
        base_sha = state["worker_worktrees"]["leases"][task_id]["base_sha"]
        warning = self._exact_missing_branch_warning(task_id)
        board_text = self.status_path.read_text(encoding="utf-8")
        real_origin_urls = dispatch_engine._origin_remote_urls
        real_activity = dispatch_engine._branch_activity

        # 1. Foreign worktreeConfig drift before the last proof: pushing branch to another
        # bare repo creates refs/remotes/origin/<branch> locally while canonical
        # origin still lacks it; reconcile must NOT mask the missing branch.
        other_origin = self.tmp_path / "foreign-tail-origin.git"
        self._git("init", "--bare", other_origin, cwd=self.tmp_path)
        self._git("config", "extensions.worktreeConfig", "true")
        for cfg_key in ("remote.origin.pushurl", "remote.origin.url"):
            with self.subTest(worktree_config_drift=cfg_key):
                self.status_path.write_text(board_text, encoding="utf-8")
                subprocess.run(
                    ["git", "update-ref", "-d", f"refs/remotes/origin/{branch}"],
                    cwd=wt_path,
                    env=self._isolated_git_env(),
                    check=False,
                    capture_output=True,
                )
                st = copy.deepcopy(state)
                act_calls = [0]

                def drift_before_the_last_proof(
                    config: dict[str, Any],
                    repository: str,
                    deadline: float,
                    b: str = "",
                    _act_calls: list[int] = act_calls,
                    _cfg_key: str = cfg_key,
                    **_kwargs: Any,
                ):
                    _act_calls[0] += 1
                    res = real_activity(config, repository, deadline, b, **_kwargs)
                    if not b and _act_calls[0] == 2:
                        self._git("config", "--worktree", _cfg_key, str(other_origin), cwd=wt_path)
                        if _cfg_key == "remote.origin.pushurl":
                            self._git("push", "origin", f"HEAD:refs/heads/{branch}", cwd=wt_path)
                        else:
                            # remote.origin.url is multi-valued across config and config.worktree,
                            # so pushing `origin` would also push to the canonical URL; push to
                            # other_origin and record the forged tracking ref without touching origin.
                            self._git("push", str(other_origin), f"HEAD:refs/heads/{branch}", cwd=wt_path)
                            head_sha = self._git("rev-parse", "HEAD", cwd=wt_path)
                            self._git("update-ref", f"refs/remotes/origin/{branch}", head_sha, cwd=wt_path)
                    return res

                def mapped_urls(place: Path, _act_calls: list[int] = act_calls, **kw: Any):
                    resolved = Path(place).resolve()
                    if _act_calls[0] >= 2 and resolved == wt_path.resolve():
                        return self.real_origin_remote_urls(place, **kw)
                    return real_origin_urls(place, **kw)

                try:
                    with (
                        mock.patch.object(dispatch_engine, "_branch_activity", side_effect=drift_before_the_last_proof),
                        mock.patch.object(dispatch_engine, "_origin_remote_urls", side_effect=mapped_urls),
                    ):
                        self._reality_round(st)
                    self.assertNotIn(branch, self._remote_heads())
                    self.assertEqual(
                        self._git("for-each-ref", "--format=%(refname)", f"refs/remotes/origin/{branch}", cwd=wt_path),
                        f"refs/remotes/origin/{branch}",
                    )
                    self.assertEqual(self.task_record(task_id)["next"], warning)
                finally:
                    subprocess.run(
                        ["git", "config", "--worktree", "--unset-all", cfg_key],
                        cwd=wt_path,
                        env=self._isolated_git_env(),
                        check=False,
                        capture_output=True,
                    )
        subprocess.run(
            ["git", "update-ref", "-d", f"refs/remotes/origin/{branch}"],
            cwd=wt_path,
            env=self._isolated_git_env(),
            check=False,
            capture_output=True,
        )

        # 2. Positive control: valid canonical origin still preserves native note.
        self.status_path.write_text(board_text, encoding="utf-8")
        self._reality_round(copy.deepcopy(state))
        self.assertEqual(self.task_record(task_id)["next"], note)

        # 3. Tail lease expiry, real same-path worktree recreation, and real PID
        # termination occurring DURING the final origin URL read all deny exemption.
        moved_away = self.tmp_path / "moved-tail-wt"
        moved_admin = self.tmp_path / "moved-tail-admin"
        admin_dir = Path(
            state["worker_worktrees"]["leases"][task_id][
                runtime_state.LEASE_REGISTRATION_IDENTITY_FIELD
            ]["admin"]
        )
        past = "2020-01-01T00:00:00Z"

        def run_tail_mutation(label: str, mutate) -> None:
            with self.subTest(tail_mutation=label):
                self.status_path.write_text(board_text, encoding="utf-8")
                st = copy.deepcopy(state)
                wt_reads = [0]

                def origin_then_mutate(place: Path, **kw: Any):
                    res = real_origin_urls(place, **kw)
                    if Path(place).resolve() == wt_path.resolve():
                        wt_reads[0] += 1
                        if wt_reads[0] == 2:
                            mutate(st)
                    return res

                with mock.patch.object(dispatch_engine, "_origin_remote_urls", side_effect=origin_then_mutate):
                    self._reality_round(st)
                self.assertGreaterEqual(wt_reads[0], 2)
                self.assertEqual(self.task_record(task_id)["next"], warning)

        run_tail_mutation("worker lease expired", lambda st: st["workers"][run_id].update(lease_expires_at=past))
        run_tail_mutation("queue lease expired", lambda st: st["queue"]["events"][event_id].update(lease_expires_at=past))
        run_tail_mutation("process exited", lambda st: st["workers"][run_id].update(pid=None))

        # The checkout becomes another one while it is read, and stays it: whatever
        # was read of it before, a push trace included, must not be used. Every
        # source an answer of Git rests on is changed once.
        head_sha = self._git("rev-parse", "HEAD", cwd=wt_path)
        included, appearing = self.tmp_path / "included.gitconfig", self.tmp_path / "appearing.gitconfig"
        included.write_text("", encoding="utf-8")
        for path in (included, appearing):
            self._git("config", "--add", "include.path", str(path))
        foreign = f'[remote "origin"]\n\tpushurl = {other_origin}\n'
        own_config = self.repo_root / ".git" / "config"
        attach = functools.partial(self._git, "checkout", branch, cwd=wt_path)

        def rewriting(path: Path, text: str) -> tuple[Any, Any]:
            before = path.read_text(encoding="utf-8") if path.exists() else None
            return (
                lambda: path.write_text(text, encoding="utf-8"),
                lambda: path.unlink() if before is None else path.write_text(before, encoding="utf-8"),
            )

        for label, (change, restore) in {
            "branch switch": (lambda: self._git("checkout", "-B", "task/T-TAIL-SWITCH", cwd=wt_path), attach),
            "detach": (lambda: self._git("checkout", "--detach", cwd=wt_path), attach),
            "HEAD names no branch": rewriting(admin_dir / "HEAD", "ref: refs/heads/.invalid\n"),
            "registration leads elsewhere": rewriting(
                admin_dir / "gitdir", str(self.tmp_path / "other-checkout" / ".git") + "\n"
            ),
            "common directory": rewriting(admin_dir / "commondir", f"{other_origin}\n"),
            "repository configuration": rewriting(own_config, own_config.read_text(encoding="utf-8") + foreign),
            "checkout configuration": rewriting(admin_dir / "config.worktree", foreign),
            "included file": rewriting(included, foreign),
            "included file that was missing": rewriting(appearing, foreign),
        }.items():
            # With the trace of a push there is more to be misled by; one goes without.
            for with_trace in (False, True) if label == "branch switch" else (True,):
                with self.subTest(changed=label, with_trace=with_trace):
                    self.status_path.write_text(board_text, encoding="utf-8")
                    wt_reads = [0]

                    def origin_then_change(
                        place: Path, _reads: list[int] = wt_reads, _change=change, _trace: bool = with_trace, **kw: Any
                    ):
                        res = real_origin_urls(place, **kw)
                        if Path(place).resolve() == wt_path.resolve():
                            _reads[0] += 1
                            if _reads[0] == 2:
                                if _trace:
                                    self._git("update-ref", f"refs/remotes/origin/{branch}", head_sha, cwd=wt_path)
                                _change()
                        return res

                    try:
                        with mock.patch.object(
                            dispatch_engine, "_origin_remote_urls", side_effect=origin_then_change
                        ):
                            self._reality_round(copy.deepcopy(state))
                    finally:
                        restore()
                        self._git("update-ref", "-d", f"refs/remotes/origin/{branch}")
                    self.assertGreaterEqual(wt_reads[0], 2)
                    self.assertEqual(self.task_record(task_id)["next"], warning)
        with self.subTest("every source as it was"):
            self.status_path.write_text(board_text, encoding="utf-8")
            self._reality_round(copy.deepcopy(state))
            self.assertEqual(self.task_record(task_id)["next"], note)

        def recreate_same_path(_st: dict[str, Any]) -> None:
            shutil.move(str(wt_path), str(moved_away))
            shutil.move(str(admin_dir), str(moved_admin))
            self._git("worktree", "add", "-B", branch, str(wt_path), base_sha)

        try:
            run_tail_mutation("same-path worktree replaced", recreate_same_path)
            # The run is alive and its lease unchanged: also later that is not its checkout.
            with self.subTest("same-path worktree replaced before the poll"):
                self.assertTrue(supervisor.pid_is_alive(ctx["pid"]))
                self.status_path.write_text(board_text, encoding="utf-8")
                self._reality_round(copy.deepcopy(state))
                self.assertEqual(self.task_record(task_id)["next"], warning)
        finally:
            self._terminate_tracked_worker(ctx["pid"], ctx["child_pid"], timeout=5.0)
            shutil.rmtree(moved_away, ignore_errors=True)
            shutil.rmtree(moved_admin, ignore_errors=True)
        self._assert_no_checkout_leakage()

    def test_large_queue_and_delivered_in_progress_short_circuit(self) -> None:
        note = "Large queue & delivery short-circuit card"
        ctx = self.launch_first_dispatch_before_first_push("T-F4-LIVE", progress_note=note)
        live_id = ctx["task_id"]
        delivered_id = "T-F4-DELIVERED"
        control_id = "T-F4-CTRL"
        self._seed_tasks(
            self._make_task(
                delivered_id,
                status="in_progress",
                branch=f"task/{delivered_id}",
                review_submission={
                    "source_base": "a" * 40,
                    "source_head": "b" * 40,
                    "source_authors": ["Codex"],
                    "submitted_by": "Codex",
                },
                next="Delivered card awaiting rework",
            ),
            self._make_task(control_id, status="todo"),
        )
        # Clear author cache so any accidental call into dispatch_policy hits our guard.
        dispatch_policy._IMMUTABLE_SOURCE_AUTHORS.clear()

        # Delivered in_progress card never triggers immutable_review_source_authors
        # and large valid event-queue.jsonl hitting local_end cleanly fails closed while
        # process_queue and heartbeat still advance for the control card.
        saved_queue_text = self.event_queue_path.read_text(encoding="utf-8")
        filler = json.dumps({"event_id": "evt-filler", "reason": "noop", "payload": "z" * 120}) + "\n"
        self.event_queue_path.write_text(saved_queue_text + filler * 400, encoding="utf-8")
        state = copy.deepcopy(ctx["state"])
        state.pop("task_reality_reconciled_at", None)
        runtime_state.save_runtime_state(self.config, state)
        real_load_queue = runtime_state.load_event_queue

        def slow_bounded_queue(config: dict[str, Any], *, deadline: float | None = None):
            # Force immediate timeout on streaming parse without unbounded fallback.
            if deadline is not None:
                raise TimeoutError("simulated large queue deadline")
            return real_load_queue(config)

        # Verify _load_event_queue_bounded never falls back to unbounded read on TypeError.
        unbounded_calls = [0]

        def type_error_queue(config: dict[str, Any], *args: Any, **kwargs: Any):
            if "deadline" in kwargs:
                raise TypeError("unexpected keyword")
            unbounded_calls[0] += 1
            return []

        with mock.patch.object(supervisor, "load_event_queue", side_effect=type_error_queue):
            self.assertIsNone(
                dispatch_engine._load_event_queue_bounded(self.config, deadline=time.monotonic() + 5.0)
            )
        self.assertEqual(unbounded_calls[0], 0)

        delivered_next_after_reconcile: list[str] = []
        real_reconcile = dispatch_engine.reconcile_task_reality

        def spy_reconcile(*args: Any, **kwargs: Any) -> bool:
            try:
                return real_reconcile(*args, **kwargs)
            finally:
                delivered_next_after_reconcile.append(self.task_record(delivered_id)["next"])

        started_at = datetime.now(UTC).replace(microsecond=0)
        with (
            mock.patch.object(dispatch_engine, "reconcile_task_reality", side_effect=spy_reconcile),
            mock.patch.object(
                dispatch_policy,
                "immutable_review_source_authors",
                side_effect=AssertionError("must short-circuit delivered card before author git"),
            ) as author_spy,
            mock.patch.object(supervisor, "load_event_queue", side_effect=slow_bounded_queue),
        ):
            after, _capture, _reconciled = self._run_supervisor_boot_cycle()
        self.assertEqual(author_spy.call_count, 0)
        self.assertEqual(self.task_record(live_id)["next"], self._exact_missing_branch_warning(live_id))
        self.assertEqual(
            delivered_next_after_reconcile,
            [self._exact_missing_branch_warning(delivered_id)],
        )
        ctrl_runs = [run for run in after["workers"].values() if run.get("task_id") == control_id]
        self.assertEqual([run["status"] for run in ctrl_runs], ["running"])
        self.assertGreaterEqual(runtime_state._proven_time(after["supervisor"]["last_heartbeat_at"]), started_at)
        self._wait_for_worker_ready(ctrl_runs[0], timeout=30.0)
        self._cleanup_active_workers(timeout=5.0)
        self._assert_no_checkout_leakage()

    def test_a_checkout_path_that_ends_in_white_space_is_observed_from_dispatch_to_deletion(self) -> None:
        # The branch has its checkout already, and dispatch leases that one.
        place = self.tmp_path / "leased checkout "
        self._git("branch", "task/T-SPACE", "dev")
        self._git("worktree", "add", str(place), "task/T-SPACE")
        note = "Working in a path that ends in white space"
        ctx = self.launch_first_dispatch_before_first_push("T-SPACE", progress_note=note)
        task_id, branch, state = ctx["task_id"], ctx["branch"], ctx["state"]
        self.assertEqual(state["worker_worktrees"]["leases"][task_id]["path"], str(place))

        def next_round() -> dict[str, Any]:
            """One formal round of a supervisor that knows only what the last one saved."""
            loaded = runtime_state.load_runtime_state(self.config)
            self.run_dispatch_round(loaded, force_reality_due=True)
            runtime_state.save_runtime_state(self.config, loaded)
            lease = runtime_state.load_runtime_state(self.config)["worker_worktrees"]["leases"][task_id]
            self.assertEqual(lease["path"], str(place))
            return lease

        runtime_state.save_runtime_state(self.config, state)
        self.assertNotIn(runtime_state.REMOTE_BRANCH_OBSERVED_FIELD, next_round())
        self.assertEqual(self.task_record(task_id)["next"], note)
        self._git("push", "origin", f"HEAD:refs/heads/{branch}", cwd=place)
        seen_at = next_round()[runtime_state.REMOTE_BRANCH_OBSERVED_FIELD]
        self.assertEqual(self.task_record(task_id)["next"], note)
        clone = self.tmp_path / "deleting-clone"
        self._git("clone", self.origin_path, clone, cwd=self.tmp_path)
        self._git("push", "origin", f":refs/heads/{branch}", cwd=clone)
        # GitHub's record cannot help: what the lease remembers is enough.
        self.activity = "unreadable"
        self.assertEqual(next_round()[runtime_state.REMOTE_BRANCH_OBSERVED_FIELD], seen_at)
        self.assertEqual(self.task_record(task_id)["next"], self._exact_missing_branch_warning(task_id))
        self.assertEqual([event["event_id"] for event in self.read_events()], [ctx["event_id"]])
        self._cleanup_active_workers(timeout=5.0)
        self._assert_no_checkout_leakage()

    def test_a_git_that_does_not_answer_costs_a_launch_only_its_proof(self) -> None:
        hanging, real_git = self.tmp_path / "hanging", shutil.which("git")
        wrapper = self.bin_dir / "git"
        wrapper.write_text(
            "#!/bin/sh\n"
            f'[ -f "{hanging}" ] && exec sleep 120\n'
            f'exec "{real_git}" "$@"\n',
            encoding="utf-8",
        )
        wrapper.chmod(0o755)
        spent: list[float] = []
        real_token, real_materialize = worker_workspace.secrets.token_hex, worker_workspace.materialize_worker_context_files

        def then_hang(*args):
            # Called for the lease's own name right before its checkout is identified.
            if sys._getframe(1).f_code.co_name == "_lease_worker_workspace":
                hanging.write_text("", encoding="utf-8")
                spent.append(time.monotonic())
            return real_token(*args)

        def materialize(*args, **kwargs):
            hanging.unlink()
            spent.append(time.monotonic() - spent.pop())
            return real_materialize(*args, **kwargs)

        with (
            mock.patch.dict(os.environ, {"PATH": f"{self.bin_dir}{os.pathsep}{os.environ['PATH']}"}),
            mock.patch.object(worker_workspace, "LEASE_IDENTITY_TIMEOUT_SECONDS", 1.0),
            mock.patch.object(worker_workspace.secrets, "token_hex", then_hang),
            mock.patch.object(supervisor, "materialize_worker_context_files", side_effect=materialize) as patched,
            mock.patch.object(worker_workspace, "materialize_worker_context_files", patched),
        ):
            ctx = self.launch_first_dispatch_before_first_push("T-SILENT-GIT", progress_note="Started anyway")
        self.assertEqual(len(spent), 1)
        self.assertGreaterEqual(spent[0], 1.0)
        self.assertLess(spent[0], 6.0)
        lease = ctx["state"]["worker_worktrees"]["leases"]["T-SILENT-GIT"]
        self.assertNotIn(runtime_state.LEASE_REGISTRATION_IDENTITY_FIELD, lease)
        # The run works, but nothing proves later that its checkout is still this one.
        self._reality_round(ctx["state"])
        self.assertEqual(
            self.task_record("T-SILENT-GIT")["next"], self._exact_missing_branch_warning("T-SILENT-GIT")
        )

        # The same when not Git but the disk does not answer: the scan of what Git
        # would open. What it finds in the end comes too late for the lease.
        wrapper.unlink()
        release, scans = threading.Event(), []
        self.addCleanup(release.set)
        real_refusal = worker_workspace.git_metadata_source_refusal

        def stuck(place, **kwargs):
            if sys._getframe(2).f_code.co_name == "lease_identity":
                scans.append(threading.current_thread())
                release.wait(60)
            return real_refusal(place, **kwargs)

        started = time.monotonic()
        with (
            mock.patch.object(worker_workspace, "LEASE_IDENTITY_TIMEOUT_SECONDS", 1.0),
            mock.patch.object(worker_workspace, "git_metadata_source_refusal", stuck),
        ):
            ctx = self.launch_first_dispatch_before_first_push("T-SILENT-DISK", state=ctx["state"])
        self.assertLess(time.monotonic() - started, 55.0)
        self.assertEqual(len(scans), 1)
        self.assertTrue(scans[0].is_alive())
        release.set()
        scans[0].join(30)
        self.assertFalse(scans[0].is_alive())
        for holder in (
            ctx["state"]["worker_worktrees"]["leases"]["T-SILENT-DISK"],
            ctx["state"]["workers"][ctx["run_id"]]["request_snapshot"]["metadata"],
        ):
            self.assertNotIn(runtime_state.LEASE_REGISTRATION_IDENTITY_FIELD, holder)
        self._cleanup_active_workers(timeout=5.0)
        self._assert_no_checkout_leakage()

    def test_local_publication_evidence_requires_exact_ref_and_origin_remote_merge_pair(self) -> None:
        note = "Working towards exact-ref first push"
        ctx = self.launch_first_dispatch_before_first_push("T-EXACT-REF", progress_note=note)
        task_id, branch, wt_path = ctx["task_id"], ctx["branch"], ctx["worktree_path"]
        warning = self._exact_missing_branch_warning(task_id)
        board_text = self.status_path.read_text(encoding="utf-8")
        head_sha = self._git("rev-parse", "HEAD", cwd=wt_path)

        def reset_local_refs() -> None:
            self.status_path.write_text(board_text, encoding="utf-8")
            self._git("for-each-ref", "--format=%(refname)", "refs/remotes/", cwd=wt_path)
            for ref in (
                f"refs/remotes/origin/{branch}",
                f"refs/remotes/origin/{branch}/child",
                f"refs/remotes/fork/{branch}",
            ):
                subprocess.run(
                    ["git", "update-ref", "-d", ref],
                    cwd=wt_path,
                    env=self._isolated_git_env(),
                    check=False,
                    capture_output=True,
                )
            for key in (f"branch.{branch}.remote", f"branch.{branch}.merge"):
                subprocess.run(
                    ["git", "config", "--unset-all", key],
                    cwd=wt_path,
                    env=self._isolated_git_env(),
                    check=False,
                    capture_output=True,
                )

        # Negative publication traces (must NOT reject valid first execution):
        for name, setup, expected_next in (
            (
                "slash-prefix child ref only",
                lambda: self._git("update-ref", f"refs/remotes/origin/{branch}/child", head_sha, cwd=wt_path),
                note,
            ),
            (
                "non-origin remote tracking same branch",
                lambda: (
                    self._git("update-ref", f"refs/remotes/fork/{branch}", head_sha, cwd=wt_path),
                    self._git("config", f"branch.{branch}.remote", "fork", cwd=wt_path),
                    self._git("config", f"branch.{branch}.merge", f"refs/heads/{branch}", cwd=wt_path),
                ),
                note,
            ),
            (
                "local dot remote tracking same branch",
                lambda: (
                    self._git("config", f"branch.{branch}.remote", ".", cwd=wt_path),
                    self._git("config", f"branch.{branch}.merge", f"refs/heads/{branch}", cwd=wt_path),
                ),
                note,
            ),
            (
                "origin tracking dev instead of task branch",
                lambda: (
                    self._git("config", f"branch.{branch}.remote", "origin", cwd=wt_path),
                    self._git("config", f"branch.{branch}.merge", "refs/heads/dev", cwd=wt_path),
                ),
                note,
            ),
            (
                "exact origin tracking ref",
                lambda: self._git("update-ref", f"refs/remotes/origin/{branch}", head_sha, cwd=wt_path),
                warning,
            ),
            (
                "origin remote and matching branch merge",
                lambda: (
                    self._git("config", f"branch.{branch}.remote", "origin", cwd=wt_path),
                    self._git("config", f"branch.{branch}.merge", f"refs/heads/{branch}", cwd=wt_path),
                ),
                warning,
            ),
        ):
            with self.subTest(case=name):
                reset_local_refs()
                setup()
                self._reality_round(copy.deepcopy(ctx["state"]))
                self.assertEqual(self.task_record(task_id)["next"], expected_next)

        # The check itself must also ignore refs/remotes/origin/<branch>/child.
        reset_local_refs()
        self._git("update-ref", f"refs/remotes/origin/{branch}/child", head_sha, cwd=wt_path)
        self.assertFalse(
            dispatch_engine._has_exact_origin_tracking_ref(
                wt_path, branch, env=worker_workspace.NO_NETWORK_GIT_ENV
            )
        )

        reset_local_refs()
        self._terminate_tracked_worker(ctx["pid"], ctx["child_pid"], timeout=5.0)
        self._assert_no_checkout_leakage()

    def test_pre_upgrade_dev_event_and_lease_block_replay_without_signature_drift(self) -> None:
        task_id = "T-LEGACY-EVENT"
        branch = f"task/{task_id}"
        self._seed_tasks(self._make_task(task_id, status="todo", branch=branch))
        task = self.task_record(task_id)
        task_map = {task_id: task}
        sig_json = dispatch_engine.ready_dispatch_signature(task, "owned_ready_dispatch", task_map)
        sig_obj = json.loads(sig_json)
        self.assertNotIn("branch", sig_obj)

        # Build an authentic origin/dev-format event by enqueueing via dispatch_ready_tasks
        # and stripping "branch" from metadata.task (signature JSON already omits "branch").
        queue_state = runtime_state.default_state()
        queue_state.pop("task_reality_reconciled_at", None)
        self.assertTrue(
            supervisor.dispatch_ready_tasks(self.config, queue_state, provider_report=self.PROVIDER_REPORT)
        )
        legacy_event = next(e for e in self.read_events() if e.get("task_id") == task_id)
        legacy_event["metadata"]["task"].pop("branch", None)
        event_id = legacy_event["event_id"]
        self.assertNotIn("branch", legacy_event["metadata"]["task"])
        self.event_queue_path.write_text(json.dumps(legacy_event) + "\n", encoding="utf-8")

        # 1. Undrifted pre-upgrade todo event is accepted and launched by process_queue.
        state = runtime_state.default_state()
        self.assertIsNone(dispatch_engine.stale_dispatch_skip_message(self.config, legacy_event, task_map))
        worker_lifecycle.process_queue(self.config, state, provider_report=self.PROVIDER_REPORT)
        runs = [w for w in state["workers"].values() if w.get("task_id") == task_id]
        self.assertEqual(len(runs), 1)
        first = runs[0]
        child_pid = self._wait_for_worker_ready(first, timeout=30.0)
        self.assertEqual(state["queue"]["events"][event_id]["status"], "started")

        # 2. Reconcile still refuses first-push exemption because legacy event lacks "branch".
        warning = self._exact_missing_branch_warning(task_id)
        self._reality_round(state)
        self.assertEqual(self.task_record(task_id)["next"], warning)

        # 3. Simulate dead worker across two boot cycles -> requeues and takes over ONCE on same event_id.
        runtime_state.save_runtime_state(self.config, state)
        self._terminate_tracked_worker(first["pid"], child_pid, timeout=5.0)
        raw = json.loads(self.state_path.read_text(encoding="utf-8"))
        raw["workers"].pop(first["run_id"])
        self.state_path.write_text(json.dumps(raw), encoding="utf-8")

        after, _capture, reconciled = self._run_supervisor_boot_cycle()
        self.assertTrue(reconciled)
        runs_after = [w for w in after["workers"].values() if w.get("task_id") == task_id]
        self.assertEqual(len(runs_after), 1)
        second = runs_after[0]
        second_child = self._wait_for_worker_ready(second, timeout=30.0)
        self.assertEqual(second["queue_event_id"], event_id)
        self.assertEqual(after["queue"]["events"][event_id]["attempt_count"], 2)
        after2, _capture2, _reconciled2 = self._run_supervisor_boot_cycle()
        runs_after2 = [w for w in after2["workers"].values() if w.get("task_id") == task_id]
        self.assertEqual(len(runs_after2), 1)
        self.assertEqual(after2["queue"]["events"][event_id]["attempt_count"], 2)
        self._terminate_tracked_worker(second["pid"], second_child, timeout=5.0)

        # 4. Pre-upgrade lease block entry preserves retry interval (normal and escalated).
        block_state = runtime_state.default_state()
        now_iso = common.isoformat_utc(datetime.now(UTC))
        mid_iso = common.isoformat_utc(datetime.now(UTC) - timedelta(seconds=2000))
        old_iso = common.isoformat_utc(datetime.now(UTC) - timedelta(seconds=7200))
        block_key = common.normalize_agent_id(task_id)
        block_state["worker_worktree_lease_blocks"] = {
            block_key: {
                "dispatch_signature": sig_json,
                "last_at": now_iso,
                "refresh_status": "dirty",
                "escalated": False,
            }
        }
        self.assertTrue(
            dispatch_engine.worktree_block_still_matches_dispatch(
                block_state, task, "owned_ready_dispatch", task_map
            )
        )
        block_state["worker_worktree_lease_blocks"][block_key]["last_at"] = mid_iso
        self.assertFalse(
            dispatch_engine.worktree_block_still_matches_dispatch(
                block_state, task, "owned_ready_dispatch", task_map
            )
        )
        block_state["worker_worktree_lease_blocks"][block_key]["escalated"] = True
        self.assertTrue(
            dispatch_engine.worktree_block_still_matches_dispatch(
                block_state, task, "owned_ready_dispatch", task_map
            )
        )
        block_state["worker_worktree_lease_blocks"][block_key]["last_at"] = old_iso
        self.assertFalse(
            dispatch_engine.worktree_block_still_matches_dispatch(
                block_state, task, "owned_ready_dispatch", task_map
            )
        )

        # 5. build_dispatch_event preserves absent "branch" vs explicit None/empty vs real branch change.
        task_no_branch = {k: v for k, v in task.items() if k != "branch"}
        evt_absent = dispatch_engine.build_dispatch_event(
            task_no_branch, task["owner"], "owned_ready_dispatch", {task_id: task_no_branch}
        )
        self.assertNotIn("branch", evt_absent["task"])
        self.assertEqual(
            dispatch_engine._queued_event_branch_drifted({"metadata": {"task": evt_absent["task"]}}, task),
            (False, None, None),
        )
        for explicit_empty in (None, ""):
            task_explicit_empty = {**task, "branch": explicit_empty}
            evt_empty = dispatch_engine.build_dispatch_event(
                task_explicit_empty, task["owner"], "owned_ready_dispatch", {task_id: task_explicit_empty}
            )
            self.assertIn("branch", evt_empty["task"])
            self.assertIsNone(evt_empty["task"]["branch"])
            self.assertEqual(
                dispatch_engine._queued_event_branch_drifted({"metadata": {"task": evt_empty["task"]}}, task),
                (True, None, branch),
            )
        evt_real = dispatch_engine.build_dispatch_event(
            {**task, "branch": "task/OTHER"}, task["owner"], "owned_ready_dispatch", task_map
        )
        self.assertEqual(
            dispatch_engine._queued_event_branch_drifted({"metadata": {"task": evt_real["task"]}}, task),
            (True, "task/OTHER", branch),
        )
        self._assert_no_checkout_leakage()

    def test_same_name_different_origin_refuses_first_push_exemption_and_accepts_github_origin(self) -> None:
        note = "Working towards same-origin verified push"
        ctx = self.launch_first_dispatch_before_first_push("T-ORIGIN-ID", progress_note=note)
        task_id, state = ctx["task_id"], ctx["state"]
        warning = self._exact_missing_branch_warning(task_id)
        board_text = self.status_path.read_text(encoding="utf-8")

        # Direct URL identity checks (unmocked real helpers).
        self.assertEqual(
            dispatch_engine._github_origin_identity(f"https://github.com/{self.REPO_SLUG}.git"),
            ("github.com", self.REPO_SLUG.casefold()),
        )
        self.assertEqual(
            dispatch_engine._github_origin_identity(f"git@github.com:{self.REPO_SLUG}.git"),
            ("github.com", self.REPO_SLUG.casefold()),
        )
        for bad_url in (
            f"file:///tmp/{self.REPO_SLUG}.git",
            f"/tmp/{self.REPO_SLUG}.git",
            f"ext::sh -c true {self.REPO_SLUG}.git",
            f"https://github.com:8443/{self.REPO_SLUG}.git",
            f"https://github.com/{self.REPO_SLUG}/extra.git",
        ):
            with self.subTest(bad_url=bad_url):
                self.assertIsNone(dispatch_engine._github_origin_identity(bad_url))
        for foreign_url in (
            f"https://gitlab.example.com/{self.REPO_SLUG}.git",
            f"git@gitlab.com:{self.REPO_SLUG}.git",
        ):
            with self.subTest(foreign_url=foreign_url):
                self.assertNotEqual(
                    dispatch_engine._github_origin_identity(foreign_url),
                    ("github.com", self.REPO_SLUG.casefold()),
                )

        # Use the real unmocked _origin_remote_urls so the local bare repo is never mapped to GitHub.
        with mock.patch.object(dispatch_engine, "_origin_remote_urls", self.real_origin_remote_urls):
            # 1. Local bare repo origin with matching owner/name slug must refuse exemption
            # and must NOT query GitHub activity for it.
            self.activity_reads.clear()
            self._reality_round(copy.deepcopy(state))
            self.assertEqual(self.task_record(task_id)["next"], warning)
            self.assertEqual(self.activity_reads, [])

            # 2. Split fetch (GitHub) + pushurl (local bare repo or foreign host) or unreadable origin must refuse.
            for label, mocked_urls in (
                ("other host", ((f"https://gitlab.example.com/{self.REPO_SLUG}.git",), (f"https://gitlab.example.com/{self.REPO_SLUG}.git",))),
                ("split push local", ((f"https://github.com/{self.REPO_SLUG}.git",), (str(self.origin_path),))),
                ("split push foreign", ((f"https://github.com/{self.REPO_SLUG}.git",), (f"https://gitlab.example.com/{self.REPO_SLUG}.git",))),
                ("unreadable origin", None),
            ):
                with self.subTest(origin_case=label):
                    self.status_path.write_text(board_text, encoding="utf-8")
                    self.activity_reads.clear()
                    with mock.patch.object(
                        dispatch_engine,
                        "_origin_remote_urls",
                        return_value=mocked_urls,
                    ):
                        self._reality_round(copy.deepcopy(state))
                    self.assertEqual(self.task_record(task_id)["next"], warning)
                    self.assertEqual(self.activity_reads, [])

            # 3. Linked worktree config divergence must refuse even when both roots match GitHub.
            other_origin = self.tmp_path / "other-worktree-origin.git"
            self._git("init", "--bare", other_origin, cwd=self.tmp_path)
            wt_path = ctx["worktree_path"]
            self._git("config", "extensions.worktreeConfig", "true")
            for label, cfg_key, cfg_val in (
                ("worktree pushurl diverged", "remote.origin.pushurl", str(other_origin)),
                ("worktree url diverged", "remote.origin.url", f"https://gitlab.example.com/{self.REPO_SLUG}.git"),
            ):
                with self.subTest(worktree_case=label):
                    self.status_path.write_text(board_text, encoding="utf-8")
                    self.activity_reads.clear()
                    self._git("config", "--worktree", cfg_key, cfg_val, cwd=wt_path)
                    try:
                        # Use the default stub here so roots map to GitHub while wt_path diverges.
                        with mock.patch.object(
                            dispatch_engine,
                            "_origin_remote_urls",
                            side_effect=lambda p, **kw: (
                                ((f"https://github.com/{self.REPO_SLUG}.git",), (f"https://github.com/{self.REPO_SLUG}.git",))
                                if Path(p).resolve() == self.repo_root.resolve()
                                else self.real_origin_remote_urls(p, **kw)
                            ),
                        ):
                            self._reality_round(copy.deepcopy(state))
                    finally:
                        subprocess.run(
                            ["git", "config", "--worktree", "--unset-all", cfg_key],
                            cwd=wt_path,
                            env=self._isolated_git_env(),
                            check=False,
                            capture_output=True,
                        )
                    self.assertEqual(self.task_record(task_id)["next"], warning)
                    self.assertEqual(self.activity_reads, [])

            # 4. Positive control: matching GitHub fetch + push URLs allow verified history check.
            self.status_path.write_text(board_text, encoding="utf-8")
            self.activity_reads.clear()
            gh_url = f"https://github.com/{self.REPO_SLUG}.git"
            with mock.patch.object(
                dispatch_engine,
                "_origin_remote_urls",
                return_value=((gh_url,), (gh_url,)),
            ):
                self._reality_round(copy.deepcopy(state))
            self.assertEqual(self.task_record(task_id)["next"], note)
            self.assertTrue(self.activity_reads)

        # A namesake elsewhere has the branch, and lacks one that is here. What it lists
        # says nothing of either, whenever origin leads there: all along, until or from a
        # moment of the round, or only while a list is being read. The card beside it, whose
        # pull request needs no list, is judged all the same.
        mirror = self.tmp_path / "mirror" / f"{self.REPO_SLUG}.git"
        self._git("clone", "--bare", self.origin_path, mirror, cwd=self.tmp_path)
        self._git("push", mirror, f"HEAD:refs/heads/{ctx['branch']}", cwd=ctx["worktree_path"])
        self._git("push", "origin", "HEAD:refs/heads/task/T-HERE-ONLY")
        self._seed_tasks(
            self._make_task("T-HERE-ONLY", status="in_progress", next="Published"),
            self._make_task("T-CLOSED-PR", status="review", pr_number=77),
        )
        self._pr_record_stub.side_effect = lambda number, *_args, **_limits: {
            "number": number, "state": "CLOSED", "merged": False, "headRefName": "task/T-CLOSED-PR",
        }
        seeded = self.read_board()
        field = runtime_state.REMOTE_BRANCH_OBSERVED_FIELD
        own_url = self._git("config", "remote.origin.url")
        network = github_bus.run_git_network_process
        unknown, excused = (None, False), (False, True)

        def lead_to(url: Any) -> None:
            self._git("config", "remote.origin.url", str(url))

        def rewrite_to(url: Any) -> None:
            """Another way to lead Git elsewhere, which leaves origin as it is."""
            rule = f"url.{url}.insteadOf"
            if url == own_url:
                self._git("config", "--unset-all", f"url.{mirror}.insteadOf")
            else:
                self._git("config", rule, own_url)

        def while_read(number: int, lead) -> dict[str, Any]:
            asked: list[bool] = []

            def led_astray(args, **kwargs):
                asked.append(True)
                if len(asked) != number:
                    return network(args, **kwargs)
                lead(mirror)
                try:
                    return network(args, **kwargs)
                finally:
                    lead(own_url)

            return {"network": led_astray}

        repository = f"https://github.com/{self.REPO_SLUG}.git"
        asked_for: list[str] = []

        def remember(args, **kwargs):
            asked_for.append(args[-1].replace(repository, own_url))
            return network(args, **kwargs)

        def claim_what_was_asked_for() -> None:
            """Whatever an earlier list asked for, as a remote of that name and by rewriting it or its prefix."""
            for name in asked_for:
                self._git("config", f"remote.{name}.url", mirror)
                for start in (name, name.partition(":")[0] + ":"):
                    self._git("config", "--add", f"url.{mirror}.insteadOf", start)

        by_url = self.tmp_path / "origin=by=url.git"
        by_url.symlink_to(self.origin_path)

        def serve(url: str, place: Path) -> dict[str, Any]:
            return {"network": lambda args, **kw: network([arg.replace(url, str(place)) for arg in args], **kw)}

        def resolving(*answers: Any) -> dict[str, Any]:
            """What Git says of where a list would be read from, in turn; the last one from then on, None for the truth."""
            left = list(answers)

            def answer(cwd, *args, **kwargs):
                said = (left.pop(0) if len(left) > 1 else left[0]) if "--get-url" in args else None
                if isinstance(said, Exception):
                    raise said
                return said or git_output(cwd, *args, **kwargs)

            return {"git": answer}

        git_output, git_config = worker_workspace._git_output, self.repo_root / ".git" / "config"
        configured = git_config.read_bytes()
        with_userinfo, over_ssh = f"https://o=auth@github.com/{self.REPO_SLUG}.git", f"git@github.com:{self.REPO_SLUG}.git"
        for label, start, hooks, of_card, of_others in (
            ("all along", mirror, {}, unknown, None),
            ("another host", f"https://gitlab.example.com/{self.REPO_SLUG}.git", {}, unknown, None),
            ("no URL", f"https://[github.com/{self.REPO_SLUG}.git", {}, unknown, None),
            ("Git would ask elsewhere", own_url, resolving((0, str(mirror))), unknown, None),
            ("Git cannot say where it would ask", own_url, resolving((128, "")), unknown, None),
            ("Git does not say in time", own_url, resolving(TimeoutError()), unknown, None),
            ("Git cannot say so for the second list", own_url, resolving(None, (128, "")), excused, True),
            ("corrected after the first list", mirror, {"after": {"list 1": lambda: lead_to(own_url)}}, unknown, None),
            ("after the first list", own_url, {"after": {"list 1": lambda: lead_to(mirror)}}, unknown, None),
            ("while the first list is read", own_url, while_read(1, lead_to), excused, True),
            ("while the second list is read", own_url, while_read(2, lead_to), excused, True),
            ("rewritten while the first list is read", own_url, while_read(1, rewrite_to), excused, True),
            ("rewritten while the second list is read", own_url, while_read(2, rewrite_to), excused, True),
            ("never", own_url, {"network": remember}, excused, True),
            ("for the names that were asked for", own_url, {"config": claim_what_was_asked_for}, excused, True),
            # Every URL of this repository can be asked, whatever is in it.
            ("never, with an equals sign in the URL", with_userinfo, serve(with_userinfo, by_url), excused, True),
            ("never, over SSH", over_ssh, serve(over_ssh, self.origin_path), excused, True),
        ):
            # The mirror would clear this card's alarm, and raise one for the other card.
            with self.subTest(namesake=label):
                board = copy.deepcopy(seeded)
                next(task for task in board["tasks"] if task["id"] == task_id)["next"] = warning
                self.write_board(board)
                after = copy.deepcopy(state)
                lead_to(start)
                hooks.get("config", lambda: None)()
                try:
                    with (
                        mock.patch.object(
                            github_bus, "run_git_network_process", side_effect=hooks.get("network", network)
                        ),
                        mock.patch.object(worker_workspace, "_git_output", hooks.get("git", git_output)),
                    ):
                        _reads, judged = self._watched_round(after, after=hooks.get("after"))
                finally:
                    git_config.write_bytes(configured)
                self.assertEqual(
                    judged,
                    {
                        task_id: of_card, "T-HERE-ONLY": (of_others, False),
                        "T-CLOSED-PR": (None if of_others is None else False, False),
                    },
                )
                self.assertNotIn(field, after["worker_worktrees"]["leases"][task_id])
                self.assertEqual(self.task_record(task_id)["next"], warning)
                self.assertEqual(self.task_record("T-HERE-ONLY")["next"], "Published")
                if of_others is None:
                    self.assertNotIn("is closed without merging", self.task_record("T-CLOSED-PR")["next"])
                else:
                    self.assertIn("is closed without merging", self.task_record("T-CLOSED-PR")["next"])
        self.assertEqual(len(asked_for), 2)
        with self.subTest("the repository itself does not answer"):
            # Unlike a source nobody can verify, this ends the round before anything is judged.
            self.write_board(seeded)
            failed = subprocess.CompletedProcess([], 128, "", "no answer")
            with mock.patch.object(github_bus, "run_git_network_process", return_value=failed) as asked:
                self.assertEqual(self._watched_round(copy.deepcopy(state)), (["list 1"], {}))
            self.assertEqual(asked.call_count, 1)
            self.assertEqual(self.read_board(), seeded)
        self._reset_pr_stubs()
        self.status_path.write_text(board_text, encoding="utf-8")
        runtime_state.save_runtime_state(self.config, after)
        after = runtime_state.load_runtime_state(self.config)
        _reads, judged = self._watched_round(after)
        self.assertEqual(judged[task_id], (False, True))
        self.assertEqual(self.task_record(task_id)["next"], note)
        # Published here it is remembered, and missed once it is gone.
        self._git("push", "origin", f"HEAD:refs/heads/{ctx['branch']}", cwd=ctx["worktree_path"])
        self._reality_round(after)
        self.assertEqual(self.task_record(task_id)["next"], note)
        self.assertIn(field, after["worker_worktrees"]["leases"][task_id])
        self._forget_pushes(ctx)
        self._reality_round(after)
        self.assertEqual(self.task_record(task_id)["next"], warning)

        self._terminate_tracked_worker(ctx["pid"], ctx["child_pid"], timeout=5.0)
        self._assert_no_checkout_leakage()

    def test_v94_adoption_watch_recheck_host_and_pr_url_regressions(self) -> None:
        """Shared dual-card regression through dispatch_ready_tasks covering all five v94 findings."""
        note_a, note_b = "Working A", "Working B"
        ctx_a = self.launch_first_dispatch_before_first_push("T-V94-A", progress_note=note_a)
        ctx_b = self.launch_first_dispatch_before_first_push(
            "T-V94-B", progress_note=note_b, state=ctx_a["state"]
        )
        task_a, task_b = ctx_a["task_id"], ctx_b["task_id"]
        branch_a = ctx_a["branch"]
        state = ctx_b["state"]
        board_text = self.status_path.read_text(encoding="utf-8")
        queue_text = self.event_queue_path.read_text(encoding="utf-8")
        warning_a = self._exact_missing_branch_warning(task_a)
        marker = runtime_state.REMOTE_BRANCH_OBSERVED_FIELD
        runs = {run_id: worker["pid"] for run_id, worker in state["workers"].items()}
        head_a = Path(state["worker_worktrees"]["leases"][task_a][
            runtime_state.LEASE_REGISTRATION_IDENTITY_FIELD
        ]["admin"]) / "HEAD"
        head_b = Path(state["worker_worktrees"]["leases"][task_b][
            runtime_state.LEASE_REGISTRATION_IDENTITY_FIELD
        ]["admin"]) / "HEAD"
        on_branch_a = head_a.read_text(encoding="utf-8")
        detached_a = self._git("rev-parse", "HEAD", cwd=ctx_a["worktree_path"]) + "\n"
        real_read = os.read
        real_has_ended = dispatch_engine._has_ended
        real_obligation = supervisor.runtime_ai_status.task_unresolved_board_obligation_reason
        real_queue = supervisor.load_event_queue
        real_steps = worker_workspace._FileWatch._steps
        real_add_watch = ctypes.CDLL

        def watching() -> collections.Counter[str]:
            kinds: collections.Counter[str] = collections.Counter()
            for handle in os.listdir("/proc/self/fd"):
                with contextlib.suppress(OSError):
                    target = os.readlink(f"/proc/self/fd/{handle}")
                    kinds.update(kind for kind in ("inotify", "pidfd") if kind in target)
            return kinds

        def drop_event_a() -> None:
            events = self.read_events()
            runtime_state.replace_event_queue(
                self.config, original_events=events,
                retained_events=[event for event in events if event["event_id"] != ctx_a["event_id"]],
            )

        def reset_card_state(order: tuple[str, str], extra_tasks: tuple[dict[str, Any], ...] = ()) -> dict[str, Any]:
            board = json.loads(board_text)
            board["tasks"].sort(key=lambda t: order.index(t["id"]))
            board["tasks"].extend(copy.deepcopy(list(extra_tasks)))
            self.write_board(board)
            self.event_queue_path.write_text(queue_text, encoding="utf-8")
            head_a.write_text(on_branch_a, encoding="utf-8")
            self._forget_pushes(ctx_a, ctx_b)
            self.activity = "complete"
            self.default_gh_host = "github.com"
            self.foreign_activity = None
            self.activity_reads.clear()
            self.activity_hosts.clear()
            return copy.deepcopy(state)

        def dispatch_round(of: dict[str, Any]) -> None:
            supervisor.runtime_ai_status.clear_ai_status_caches()
            self.run_dispatch_round(of)

        self.enterContext(mock.patch.object(self, "_reality_round", dispatch_round))

        # --- Item 1: invalidations during B's board obligation read and B's last-batch inotify parse ---
        for order in ((task_a, task_b), (task_b, task_a)):
            for trigger in ("obligation", "notify_parse"):
                for failure in ("exit", "detach", "event"):
                    with self.subTest(item=1, order=order, trigger=trigger, failure=failure):
                        after = reset_card_state(order)
                        before_fds = watching()
                        fired = [False]
                        armed = [False]

                        def trigger_failure(_fired=fired, _failure=failure) -> None:
                            if _fired[0]:
                                return
                            _fired[0] = True
                            if _failure == "exit":
                                pass
                            elif _failure == "detach":
                                head_a.write_text(detached_a, encoding="utf-8")
                            else:
                                drop_event_a()

                        def obligation(
                            task, *args, _trigger=trigger, _armed=armed, _fire=trigger_failure, **kwargs
                        ):
                            if _trigger == "obligation" and _armed[0] and task.get("id") == task_b:
                                _fire()
                            return real_obligation(task, *args, **kwargs)

                        def has_ended(process, _failure=failure, _fired=fired):
                            ended = real_has_ended(process)
                            if _failure == "exit" and _fired[0]:
                                of = re.search(r"^Pid:\t(\d+)$", Path(f"/proc/self/fdinfo/{process}").read_text(), re.M)
                                if of and int(of[1]) == ctx_a["pid"]:
                                    return True
                            return ended

                        def read(
                            handle, size, _trigger=trigger, _armed=armed, _fired=fired, _fire=trigger_failure
                        ):
                            data = real_read(handle, size)
                            if (
                                _trigger == "notify_parse"
                                and _armed[0]
                                and not _fired[0]
                                and "inotify" in os.readlink(f"/proc/self/fd/{handle}")
                            ):
                                _fire()
                            return data

                        real_hold = dispatch_engine._InitialExecutions.hold

                        def hold_with_unrelated(
                            self_exec,
                            execution,
                            deadline,
                            _real_hold=real_hold,
                            _trigger=trigger,
                            _armed=armed,
                            _fired=fired,
                        ):
                            res = _real_hold(self_exec, execution, deadline)
                            if (
                                _trigger == "notify_parse"
                                and _armed[0]
                                and not _fired[0]
                                and execution.run.task_id == task_b
                            ):
                                self._write_unrelated(head_b.parent, 1)
                            return res

                        def arm_after_recent(_armed=armed) -> None:
                            _armed[0] = True

                        with (
                            mock.patch.object(
                                supervisor.runtime_ai_status, "task_unresolved_board_obligation_reason", side_effect=obligation
                            ),
                            mock.patch.object(dispatch_engine, "_has_ended", side_effect=has_ended),
                            mock.patch.object(dispatch_engine._InitialExecutions, "hold", hold_with_unrelated),
                            mock.patch.object(os, "read", side_effect=read),
                        ):
                            for _rnd in range(2):
                                _reads, judged = self._watched_round(after, after={"recent": arm_after_recent})
                                self.assertTrue(fired[0])
                                self.assertEqual(judged[task_a], (False, False))
                                self.assertEqual(judged[task_b], (False, True))
                                self.assertEqual(self.task_record(task_a)["next"], warning_a)
                                self.assertEqual(self.task_record(task_b)["next"], note_b)
                                self.assertEqual({r: w["pid"] for r, w in after["workers"].items()}, runs)
                                self.assertEqual(watching(), before_fds)
                        head_a.write_text(on_branch_a, encoding="utf-8")

        # --- Item 2: symlink swap during _FileWatch installation, then inner symlink switched during B's read ---
        shared = self.repo_root / ".git" / "config"
        shared_before = shared.read_text(encoding="utf-8")
        sym_root = self.tmp_path / "v94-sym"
        old_target = sym_root / "old_dir"
        new_target = sym_root / "new_dir"
        inner_clean = sym_root / "inner_clean"
        inner_foreign = sym_root / "inner_foreign"
        for d in (old_target, new_target, inner_clean, inner_foreign):
            d.mkdir(parents=True, exist_ok=True)
        (inner_foreign / "inc.cfg").write_text(
            f'[remote "origin"]\n\tpushurl = {self.tmp_path / "foreign.git"}\n', encoding="utf-8"
        )
        top_link = sym_root / "top"
        inner_link = new_target / "inner"
        include_path = top_link / "inner" / "inc.cfg"
        self._git("config", f"includeIf.gitdir:{head_a.parent}.path", str(include_path))
        try:
            for order in ((task_a, task_b), (task_b, task_a)):
                with self.subTest(item=2, order=order):
                    if top_link.is_symlink() or top_link.exists():
                        top_link.unlink()
                    if inner_link.is_symlink() or inner_link.exists():
                        inner_link.unlink()
                    top_link.symlink_to(old_target)
                    inner_link.symlink_to(inner_clean)
                    after = reset_card_state(order)
                    swapped = [False]
                    flipped = [False]
                    armed = [False]

                    class InstallSwapKernel:
                        def __init__(self, *args, _armed=armed, _swapped=swapped, **kwargs) -> None:
                            self._lib = real_add_watch(*args, **kwargs)
                            self._armed = _armed
                            self._swapped = _swapped

                        def __getattr__(self, name):
                            return getattr(self._lib, name)

                        def inotify_add_watch(self, handle, directory, mask) -> int:
                            if self._armed[0] and not self._swapped[0] and directory == os.fsencode(str(sym_root)):
                                self._swapped[0] = True
                                top_link.unlink()
                                top_link.symlink_to(new_target)
                            return self._lib.inotify_add_watch(handle, directory, mask)

                    def steps_spy(path):
                        return real_steps(path)

                    real_hold = dispatch_engine._InitialExecutions.hold

                    def hold_flip(
                        self_exec,
                        execution,
                        deadline,
                        _real_hold=real_hold,
                        _armed=armed,
                        _swapped=swapped,
                        _flipped=flipped,
                    ):
                        res = _real_hold(self_exec, execution, deadline)
                        if _armed[0] and _swapped[0] and not _flipped[0] and execution.run.task_id == task_b:
                            _flipped[0] = True
                            inner_link.unlink()
                            inner_link.symlink_to(inner_foreign)
                        return res

                    with (
                        mock.patch.object(ctypes, "CDLL", InstallSwapKernel),
                        mock.patch.object(worker_workspace._FileWatch, "_steps", staticmethod(steps_spy)),
                        mock.patch.object(dispatch_engine._InitialExecutions, "hold", hold_flip),
                    ):
                        for _rnd in range(2):
                            _reads, judged = self._watched_round(
                                after, after={"recent": lambda _armed=armed: _armed.__setitem__(0, True)}
                            )
                            self.assertTrue(swapped[0] and flipped[0])
                            self.assertEqual(judged[task_a], (False, False))
                            self.assertEqual(self.task_record(task_a)["next"], warning_a)
                            self.assertEqual(judged[task_b], (False, True))
                            self.assertEqual(self.task_record(task_b)["next"], note_b)
        finally:
            shared.write_text(shared_before, encoding="utf-8")
            shutil.rmtree(sym_root, ignore_errors=True)

        # --- Item 3: push invalidates watch, then re-verification times out -> keep unknown, do NOT overwrite ---
        real_hold = dispatch_engine._InitialExecutions.hold
        real_call_before = dispatch_engine.call_before
        for order in ((task_a, task_b), (task_b, task_a)):
            for late_target in ("queue", "proc"):
                with self.subTest(item=3, order=order, late_target=late_target):
                    after = reset_card_state(order)
                    pushed = [False]
                    timed_out = [False]
                    in_last_proof = [False]

                    def push_on_hold(
                        self_exec,
                        execution,
                        deadline,
                        _in_last=in_last_proof,
                        _pushed=pushed,
                        _late_target=late_target,
                    ):
                        res = real_hold(self_exec, execution, deadline)
                        if _in_last[0] and not _pushed[0] and execution.run.task_id == task_b:
                            _pushed[0] = True
                            self._git("push", "origin", f"HEAD:refs/heads/{branch_a}", cwd=ctx_a["worktree_path"])
                            if _late_target == "queue":
                                self.event_queue_path.write_text(queue_text, encoding="utf-8")
                        return res

                    def queue_timeout(
                        *args, _late_target=late_target, _pushed=pushed, _timed_out=timed_out, **kwargs
                    ):
                        if _late_target == "queue" and _pushed[0] and not _timed_out[0]:
                            _timed_out[0] = True
                            raise TimeoutError("queue recheck timeout")
                        return real_queue(*args, **kwargs)

                    def call_before_timeout(
                        deadline, fn, *, name, _late_target=late_target, _pushed=pushed, _timed_out=timed_out
                    ):
                        if _late_target == "proc" and _pushed[0] and name == ("records", task_a):
                            _timed_out[0] = True
                            raise TimeoutError("proc recheck timeout")
                        return real_call_before(deadline, fn, name=name)

                    with (
                        mock.patch.object(dispatch_engine._InitialExecutions, "hold", push_on_hold),
                        mock.patch.object(supervisor, "load_event_queue", side_effect=queue_timeout),
                        mock.patch.object(dispatch_engine, "call_before", side_effect=call_before_timeout),
                    ):
                        reads, judged = self._watched_round(
                            after, after={"recent": lambda _in_last=in_last_proof: _in_last.__setitem__(0, True)}
                        )
                    self.assertEqual(len(reads), 5)
                    self.assertTrue(pushed[0] and timed_out[0])
                    self.assertEqual(judged[task_a], (None, False))
                    self.assertEqual(self.task_record(task_a)["next"], note_a)
                    self.assertEqual(judged[task_b], (False, True))
                    self.assertEqual(self.task_record(task_b)["next"], note_b)
                    # Round 2: branch is now visible on origin, preserves progress, records marker, zero redispatch.
                    _reads2, judged2 = self._watched_round(after)
                    self.assertEqual(judged2[task_a], (True, False))
                    self.assertEqual(self.task_record(task_a)["next"], note_a)
                    self.assertIn(marker, after["worker_worktrees"]["leases"][task_a])
                    self.assertEqual(judged2[task_b], (False, True))
                    self.assertEqual(self.task_record(task_b)["next"], note_b)
                    self.assertEqual({r: w["pid"] for r, w in after["workers"].items()}, runs)

        # --- Item 4: same slug on another GH host (GH_HOST unset, default gh host = enterprise) ---
        zero = "0" * 40
        one = "1" * 40
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("GH_HOST", None)
            with self.subTest(item=4, case="foreign empty must not exempt pushed-and-deleted"):
                after = reset_card_state((task_a, task_b))
                self._git("push", "origin", f"HEAD:refs/heads/{branch_a}", cwd=ctx_a["worktree_path"])
                self._git("push", "origin", f":refs/heads/{branch_a}")
                self._git("update-ref", "-d", f"refs/remotes/origin/{branch_a}")
                self.default_gh_host = "ghe.example.test"
                self.foreign_activity = [{
                    "ref": "refs/heads/dev", "before": zero, "after": one,
                    "activity_type": "branch_creation", "timestamp": "2020-01-01T00:00:00Z",
                }]
                _reads, judged = self._watched_round(after)
                self.assertTrue(self.activity_hosts)
                self.assertTrue(all(h == "github.com" for h in self.activity_hosts), self.activity_hosts)
                self.assertEqual(judged[task_a], (False, False))
                self.assertEqual(self.task_record(task_a)["next"], warning_a)
                self.assertIn(marker, after["worker_worktrees"]["leases"][task_a])

            with self.subTest(item=4, case="foreign positive must not mark observed"):
                after = reset_card_state((task_a, task_b))
                self.default_gh_host = "ghe.example.test"
                self.foreign_activity = [{
                    "ref": f"refs/heads/{branch_a}", "before": zero, "after": one,
                    "activity_type": "branch_creation", "timestamp": common.utc_now(),
                }]
                _reads, judged = self._watched_round(after)
                self.assertTrue(self.activity_hosts)
                self.assertTrue(all(h == "github.com" for h in self.activity_hosts), self.activity_hosts)
                self.assertNotIn(marker, after["worker_worktrees"]["leases"][task_a])
                self.assertEqual(judged[task_a], (False, True))

        # --- Item 5: pr_url-only, legacy pr-only, unknown PR, no-delivery, and invalid lease ---
        gh_url = f"https://github.com/{self.REPO_SLUG}/pull/91"
        url_only = self._make_task("T-V94-URL", status="in_progress", next="URL PR open", pr_url=gh_url)
        legacy_closed = self._make_task("T-V94-LEG", status="in_progress", next="Legacy PR", pr=gh_url)
        url_unknown = self._make_task("T-V94-UNK", status="in_progress", next="Unknown PR", pr_url=f"https://github.com/{self.REPO_SLUG}/pull/92")
        no_delivery = self._make_task("T-V94-NONE", status="in_progress", next="No delivery")
        self._pr_record_stub.side_effect = lambda number, *_a, **_kw: (
            {"number": number, "state": "CLOSED", "merged": False, "headRefName": "task/T-V94-LEG"}
            if number == 91 else None
        )
        after = reset_card_state((task_a, task_b), extra_tasks=(url_only, legacy_closed, url_unknown, no_delivery))
        after["worker_worktrees"]["leases"][task_a]["branch"] = "task/WRONG"
        reconciled_next: dict[str, str] = {}
        real_rec = dispatch_engine.reconcile_task_reality

        def capture_rec(*args, **kwargs):
            res = real_rec(*args, **kwargs)
            for t in self.read_board()["tasks"]:
                reconciled_next[t["id"]] = str(t.get("next") or "")
            return res

        with mock.patch.object(dispatch_engine, "reconcile_task_reality", side_effect=capture_rec):
            _reads, judged = self._watched_round(after)
        self.assertIn("closed without merging", reconciled_next["T-V94-URL"])
        self.assertIn("closed without merging", reconciled_next["T-V94-LEG"])
        self.assertIn("its PR status could not be verified", reconciled_next["T-V94-UNK"])
        self.assertEqual(reconciled_next["T-V94-NONE"], self._exact_missing_branch_warning("T-V94-NONE"))
        self.assertEqual(judged[task_a], (False, False))
        self.assertEqual(reconciled_next[task_a], warning_a)
        self.assertEqual(judged[task_b], (False, True))
        self.assertEqual(reconciled_next[task_b], note_b)

        self._reset_pr_stubs()
        self._cleanup_active_workers(timeout=5.0)
        self._assert_no_checkout_leakage()

    def test_v100_final_proof_invalidation_watch_host_fork_and_malformed_pr_regressions(self) -> None:
        """Consolidated dual-card formal-entry regressions for v100 findings 1-5."""
        note_a, note_b = "Working V100 A", "Working V100 B"
        ctx_a = self.launch_first_dispatch_before_first_push("T-V100-A", progress_note=note_a)
        ctx_b = self.launch_first_dispatch_before_first_push(
            "T-V100-B", progress_note=note_b, state=ctx_a["state"]
        )
        task_a, task_b = ctx_a["task_id"], ctx_b["task_id"]
        branch_a = ctx_a["branch"]
        state = ctx_b["state"]
        board_text = self.status_path.read_text(encoding="utf-8")
        queue_text = self.event_queue_path.read_text(encoding="utf-8")
        warning_a = self._exact_missing_branch_warning(task_a)
        marker = runtime_state.REMOTE_BRANCH_OBSERVED_FIELD
        runs = {run_id: worker["pid"] for run_id, worker in state["workers"].items()}
        head_a = Path(state["worker_worktrees"]["leases"][task_a][
            runtime_state.LEASE_REGISTRATION_IDENTITY_FIELD
        ]["admin"]) / "HEAD"
        on_branch_a = head_a.read_text(encoding="utf-8")
        detached_a = self._git("rev-parse", "HEAD", cwd=ctx_a["worktree_path"]) + "\n"
        real_read = os.read
        real_has_ended = dispatch_engine._has_ended
        real_prove = dispatch_engine._InitialExecutions.prove
        real_hold = dispatch_engine._InitialExecutions.hold
        real_holds = dispatch_engine._InitialExecutions.holds
        real_changed = worker_workspace._FileWatch.changed
        real_monotonic = time.monotonic

        def watching() -> collections.Counter[str]:
            kinds: collections.Counter[str] = collections.Counter()
            for handle in os.listdir("/proc/self/fd"):
                with contextlib.suppress(OSError):
                    target = os.readlink(f"/proc/self/fd/{handle}")
                    kinds.update(kind for kind in ("inotify", "pidfd") if kind in target)
            return kinds

        def drop_event_a() -> None:
            events = self.read_events()
            runtime_state.replace_event_queue(
                self.config,
                original_events=events,
                retained_events=[event for event in events if event["event_id"] != ctx_a["event_id"]],
            )

        def reset_state(order: tuple[str, str], extra_tasks: tuple[dict[str, Any], ...] = ()) -> dict[str, Any]:
            board = json.loads(board_text)
            board["tasks"].sort(key=lambda t: order.index(t["id"]))
            board["tasks"].extend(copy.deepcopy(list(extra_tasks)))
            self.write_board(board)
            self.event_queue_path.write_text(queue_text, encoding="utf-8")
            head_a.write_text(on_branch_a, encoding="utf-8")
            self._forget_pushes(ctx_a, ctx_b)
            self.activity = "complete"
            self.default_gh_host = "github.com"
            self.foreign_activity = None
            self.activity_reads.clear()
            self.activity_hosts.clear()
            return copy.deepcopy(state)

        def dispatch_round(of: dict[str, Any]) -> None:
            supervisor.runtime_ai_status.clear_ai_status_caches()
            self.run_dispatch_round(of)

        self.enterContext(mock.patch.object(self, "_reality_round", dispatch_round))

        # --- Item 1A: First at_last.prove times out after first push -> keep note_a, clear exact warning on round 2 ---
        for order in ((task_a, task_b), (task_b, task_a)):
            with self.subTest(item="1A_first_last_prove_timeout", order=order):
                after = reset_state(order)
                before_fds = watching()
                in_last = [False]
                pushed = [False]
                timed_out = [False]

                def prove_timeout(self_exec, task, waiting, _in_last=in_last, _pushed=pushed, _timed_out=timed_out):
                    if _in_last[0] and task.get("id") == task_a and not _timed_out[0]:
                        _timed_out[0] = True
                        if not _pushed[0]:
                            _pushed[0] = True
                            self._git("push", "origin", f"HEAD:refs/heads/{branch_a}", cwd=ctx_a["worktree_path"])
                        raise TimeoutError("last records timeout")
                    return real_prove(self_exec, task, waiting)

                with mock.patch.object(dispatch_engine._InitialExecutions, "prove", prove_timeout):
                    _reads, judged = self._watched_round(
                        after, after={"recent": lambda _in_last=in_last: _in_last.__setitem__(0, True)}
                    )
                self.assertTrue(pushed[0] and timed_out[0])
                self.assertEqual(judged[task_a], (None, False))
                self.assertEqual(self.task_record(task_a)["next"], note_a)
                self.assertEqual(judged[task_b], (False, True))
                self.assertEqual(self.task_record(task_b)["next"], note_b)
                self.assertEqual(watching(), before_fds)
                # Round 2 sees branch on origin, records marker, clears exact obsolete warning when present.
                board_warn = self.read_board()
                next(t for t in board_warn["tasks"] if t["id"] == task_a)["next"] = warning_a
                self.write_board(board_warn)
                _reads2, judged2 = self._watched_round(after)
                self.assertEqual(judged2[task_a], (True, False))
                self.assertNotIn("next", self.task_record(task_a))
                self.assertIn(marker, after["worker_worktrees"]["leases"][task_a])
                self.assertEqual(judged2[task_b], (False, True))
                self.assertEqual({r: w["pid"] for r, w in after["workers"].items()}, runs)

        # --- Item 1B: Watch observes change, finite retries exhausted while time remains -> unknown, not missing ---
        worktree_cfg_a = head_a.with_name("config.worktree")
        for order in ((task_a, task_b), (task_b, task_a)):
            with self.subTest(item="1B_exhausted_retries_with_time_remaining", order=order):
                after = reset_state(order)
                before_fds = watching()
                in_last = [False]
                churns = [0]

                def hold_churn(self_exec, execution, deadline, _in_last=in_last, _churns=churns):
                    res = real_hold(self_exec, execution, deadline)
                    if _in_last[0] and execution.run.task_id == task_a and _churns[0] < 10:
                        _churns[0] += 1
                        worktree_cfg_a.write_text(f"[user]\n\tname = Churn{_churns[0]}\n", encoding="utf-8")
                    return res

                try:
                    with mock.patch.object(dispatch_engine._InitialExecutions, "hold", hold_churn):
                        _reads, judged = self._watched_round(
                            after, after={"recent": lambda _in_last=in_last: _in_last.__setitem__(0, True)}
                        )
                    self.assertGreater(churns[0], dispatch_engine.INITIAL_EXECUTION_READS)
                    self.assertEqual(judged[task_a], (None, False))
                    self.assertEqual(self.task_record(task_a)["next"], note_a)
                    self.assertEqual(judged[task_b], (False, True))
                    self.assertEqual(self.task_record(task_b)["next"], note_b)
                    self.assertEqual(watching(), before_fds)
                    _reads2, judged2 = self._watched_round(after)
                    self.assertEqual(judged2[task_a], (False, True))
                    self.assertEqual(self.task_record(task_a)["next"], note_a)
                    self.assertEqual({r: w["pid"] for r, w in after["workers"].items()}, runs)
                finally:
                    worktree_cfg_a.unlink(missing_ok=True)

        # --- Item 2A: Event dropped + (exit or lease expiry) + queue recheck timeout -> confirmed invalid wins ---
        class ShiftClock:
            ahead = timedelta()

            @classmethod
            def now(cls, tz=None):
                return datetime.now(tz) + cls.ahead

        real_recorded = dispatch_engine._InitialExecutions.recorded
        for order in ((task_a, task_b), (task_b, task_a)):
            for invalid_kind in ("exit", "lease_expiry"):
                with self.subTest(item="2A_invalid_plus_timeout", order=order, invalid_kind=invalid_kind):
                    ShiftClock.ahead = timedelta()
                    after = reset_state(order)
                    if invalid_kind == "lease_expiry":
                        soon = common.isoformat_utc(datetime.now(UTC) + timedelta(hours=1))
                        far = common.isoformat_utc(datetime.now(UTC) + timedelta(hours=4))
                        after["workers"][ctx_a["run_id"]]["lease_expires_at"] = soon
                        after["queue"]["events"][ctx_a["event_id"]]["lease_expires_at"] = soon
                        after["workers"][ctx_b["run_id"]]["lease_expires_at"] = far
                        after["queue"]["events"][ctx_b["event_id"]]["lease_expires_at"] = far
                    before_fds = watching()
                    armed = [False]
                    fired = [False]
                    timed_out = [False]

                    def hold_fire(
                        self_exec, execution, deadline,
                        _armed=armed, _fired=fired, _kind=invalid_kind,
                    ):
                        res = real_hold(self_exec, execution, deadline)
                        if _armed[0] and not _fired[0] and execution.run.task_id == task_b:
                            _fired[0] = True
                            drop_event_a()
                            if _kind == "lease_expiry":
                                ShiftClock.ahead = timedelta(hours=2)
                        return res

                    def has_ended(process, _fired=fired, _kind=invalid_kind):
                        ended = real_has_ended(process)
                        if _kind == "exit" and _fired[0]:
                            of = re.search(r"^Pid:\t(\d+)$", Path(f"/proc/self/fdinfo/{process}").read_text(), re.M)
                            if of and int(of[1]) == ctx_a["pid"]:
                                return True
                        return ended

                    def recorded_timeout(self_exec, task, deadline, _fired=fired, _timed_out=timed_out):
                        if _fired[0] and not _timed_out[0] and task.get("id") == task_a:
                            _timed_out[0] = True
                            raise TimeoutError("queue recheck timeout")
                        return real_recorded(self_exec, task, deadline)

                    with (
                        mock.patch.object(dispatch_engine._InitialExecutions, "hold", hold_fire),
                        mock.patch.object(dispatch_engine, "_has_ended", side_effect=has_ended),
                        mock.patch.object(dispatch_engine._InitialExecutions, "recorded", recorded_timeout),
                        mock.patch.object(supervisor, "datetime", ShiftClock),
                        mock.patch.object(dispatch_engine, "datetime", ShiftClock),
                    ):
                        _reads, judged = self._watched_round(
                            after, after={"recent": lambda _armed=armed: _armed.__setitem__(0, True)}
                        )
                    ShiftClock.ahead = timedelta()
                    self.assertTrue(fired[0])
                    self.assertEqual(judged[task_a], (False, False))
                    self.assertEqual(self.task_record(task_a)["next"], warning_a)
                    self.assertEqual(judged[task_b], (False, True))
                    self.assertEqual(self.task_record(task_b)["next"], note_b)
                    self.assertEqual(watching(), before_fds)

        # --- Item 2B: Same-card detach / event drop during unrelated notification parse on A ---
        for order in ((task_a, task_b), (task_b, task_a)):
            for failure in ("detach", "event"):
                with self.subTest(item="2B_same_card_during_notify_parse", order=order, failure=failure):
                    after = reset_state(order)
                    before_fds = watching()
                    armed = [False]
                    fired = [False]

                    def hold_unrelated_a(self_exec, execution, deadline, _armed=armed, _fired=fired):
                        res = real_hold(self_exec, execution, deadline)
                        if _armed[0] and not _fired[0] and execution.run.task_id == task_a:
                            self._write_unrelated(head_a.parent, 1)
                        return res

                    def read_inject(handle, size, _armed=armed, _fired=fired, _failure=failure):
                        data = real_read(handle, size)
                        if (
                            _armed[0]
                            and not _fired[0]
                            and "inotify" in os.readlink(f"/proc/self/fd/{handle}")
                        ):
                            _fired[0] = True
                            if _failure == "detach":
                                head_a.write_text(detached_a, encoding="utf-8")
                            else:
                                drop_event_a()
                        return data

                    with (
                        mock.patch.object(dispatch_engine._InitialExecutions, "hold", hold_unrelated_a),
                        mock.patch.object(os, "read", side_effect=read_inject),
                    ):
                        _reads, judged = self._watched_round(
                            after, after={"recent": lambda _armed=armed: _armed.__setitem__(0, True)}
                        )
                    self.assertTrue(fired[0])
                    self.assertEqual(judged[task_a], (False, False))
                    self.assertEqual(self.task_record(task_a)["next"], warning_a)
                    self.assertEqual(judged[task_b], (False, True))
                    self.assertEqual(watching(), before_fds)

        # --- Item 2C: Last-batch inotify parse crosses shared deadline -> changed() returns True ---
        with self.subTest(item="2C_notify_parse_crosses_deadline"):
            with tempfile.TemporaryDirectory() as td:
                watched_file = Path(td) / "watched.txt"
                watched_file.write_text("a", encoding="utf-8")
                unrelated_file = Path(td) / "unrelated.txt"
                fw = worker_workspace._FileWatch([watched_file])
                try:
                    unrelated_file.write_text("x", encoding="utf-8")
                    ticks = [0]

                    def crossed_monotonic(_ticks=ticks):
                        _ticks[0] += 1
                        return 100.0 if _ticks[0] == 1 else 200.0

                    with mock.patch.object(time, "monotonic", side_effect=crossed_monotonic):
                        self.assertTrue(fw.changed(deadline=150.0))
                finally:
                    fw.close()

            after = reset_state((task_a, task_b))
            before_fds = watching()
            armed = [False]
            crossed = [False]

            def holds_cross_deadline(self_exec, tid, deadline, _armed=armed, _crossed=crossed):
                if _armed[0] and tid == task_a and not _crossed[0]:
                    _crossed[0] = True
                    return real_holds(self_exec, tid, real_monotonic() - 1.0)
                return real_holds(self_exec, tid, deadline)

            def hold_unrelated_deadline(self_exec, execution, deadline, _armed=armed, _crossed=crossed):
                if _crossed[0] and execution.run.task_id == task_a:
                    return real_hold(self_exec, execution, real_monotonic() - 1.0)
                res = real_hold(self_exec, execution, deadline)
                if _armed[0] and execution.run.task_id == task_a and not _crossed[0]:
                    self._write_unrelated(head_a.parent, 1)
                return res

            def changed_spy(fw_self, deadline=None):
                return real_changed(fw_self, deadline)

            with (
                mock.patch.object(dispatch_engine._InitialExecutions, "hold", hold_unrelated_deadline),
                mock.patch.object(dispatch_engine._InitialExecutions, "holds", holds_cross_deadline),
                mock.patch.object(worker_workspace._FileWatch, "changed", changed_spy),
            ):
                _reads, judged = self._watched_round(
                    after, after={"recent": lambda _armed=armed: _armed.__setitem__(0, True)}
                )
            self.assertTrue(crossed[0])
            self.assertEqual(judged[task_a], (False, False))
            self.assertEqual(self.task_record(task_a)["next"], warning_a)
            self.assertEqual(judged[task_b], (False, True))
            self.assertEqual(self.task_record(task_b)["next"], note_b)
            self.assertEqual(watching(), before_fds)

        # Paired checkout-only timeout with verified event/lease keeps note_a as (None, False).
        with self.subTest(item="2C_checkout_only_timeout_keeps_unknown"):
            after = reset_state((task_a, task_b))
            before_fds = watching()
            in_last = [False]
            checkout_timed_out = [False]
            real_watch_checkout = worker_workspace._watch_checkout

            def watch_checkout_timeout(seen, queue, _in_last=in_last, _timed=checkout_timed_out):
                if _in_last[0] and seen is not None and not _timed[0]:
                    _timed[0] = True
                    raise TimeoutError("checkout watch timeout")
                return real_watch_checkout(seen, queue)

            with mock.patch.object(worker_workspace, "_watch_checkout", side_effect=watch_checkout_timeout):
                _reads, judged = self._watched_round(
                    after, after={"recent": lambda _in_last=in_last: _in_last.__setitem__(0, True)}
                )
            self.assertTrue(checkout_timed_out[0])
            self.assertEqual(judged[task_a], (None, False))
            self.assertEqual(self.task_record(task_a)["next"], note_a)
            self.assertEqual(judged[task_b], (False, True))
            self.assertEqual(self.task_record(task_b)["next"], note_b)
            self.assertEqual(watching(), before_fds)

        # --- Credible remote deletion control: pushed then deleted -> warning NOT suppressed ---
        with self.subTest(item="credible_remote_deletion"):
            after = reset_state((task_a, task_b))
            self._git("push", "origin", f"HEAD:refs/heads/{branch_a}", cwd=ctx_a["worktree_path"])
            self._git("push", "origin", f":refs/heads/{branch_a}")
            self._git("update-ref", "-d", f"refs/remotes/origin/{branch_a}")
            _reads, judged = self._watched_round(after)
            self.assertEqual(judged[task_a], (False, False))
            self.assertEqual(self.task_record(task_a)["next"], warning_a)
            self.assertIn(marker, after["worker_worktrees"]["leases"][task_a])

        # --- Item 3A: GH_HOST mismatch rejects numeric & legacy PR queries too ---
        with self.subTest(item="3A_gh_host_mismatch_skips_pr_queries"):
            route = {"head": "a" * 40, "route": "queued", "attempts": 1}
            num_closed = self._make_task("T-V100-PR-NUM", status="in_progress", next="Keep num", pr_number=91)
            leg_closed = self._make_task("T-V100-PR-LEG", status="in_progress", next="Keep leg", pr=91)
            num_merged = self._make_task(
                "T-V100-PR-MRG", status="review_approved", next="Keep route", pr_number=92, merge_route=route
            )
            after = reset_state((task_a, task_b), extra_tasks=(num_closed, leg_closed, num_merged))
            self._pr_record_stub.reset_mock()
            self._pr_record_stub.side_effect = lambda num, *_a, **_kw: (
                {"number": num, "state": "CLOSED", "merged": False, "headRefName": "task/T-V100-PR-NUM", "isCrossRepository": False}
                if num == 91
                else {"number": num, "state": "MERGED", "merged": True, "headRefName": "task/T-V100-PR-MRG", "isCrossRepository": False}
            )
            reconciled_3a: dict[str, Any] = {}
            real_rec_3a = dispatch_engine.reconcile_task_reality

            def capture_3a(*args, **kwargs):
                res = real_rec_3a(*args, **kwargs)
                for t in self.read_board()["tasks"]:
                    reconciled_3a[t["id"]] = copy.deepcopy(t)
                return res

            with (
                mock.patch.dict(os.environ, {"GH_HOST": "ghe.example.test"}, clear=False),
                mock.patch.object(dispatch_engine, "reconcile_task_reality", side_effect=capture_3a),
            ):
                self._watched_round(after)
            self._pr_record_stub.assert_not_called()
            self.assertEqual(reconciled_3a["T-V100-PR-NUM"]["next"], "Keep num")
            self.assertEqual(reconciled_3a["T-V100-PR-LEG"]["next"], "Keep leg")
            self.assertEqual(reconciled_3a["T-V100-PR-MRG"]["merge_route"], route)

        # --- Item 3B: Two registered roots with same slug on different hosts do not leak marker ---
        with self.subTest(item="3B_dual_root_same_slug_different_hosts"):
            other_origin = self.tmp_path / "other-host-origin.git"
            other_root = self.tmp_path / "other-host-root"
            self._git("init", "--bare", other_origin, cwd=self.tmp_path)
            self._git("clone", other_origin, other_root, cwd=self.tmp_path)
            other_gh_url = f"https://ghe.example.test/{self.REPO_SLUG}.git"
            other_branch = "task/T-V100-OTHER-HOST"
            self._git("push", "origin", f"HEAD:refs/heads/{other_branch}")
            saved_repos = copy.deepcopy(self.config["coordination"]["repositories"])
            self.config["coordination"]["repositories"]["other_host_repo"] = {
                "repo": self.REPO_SLUG,
                "local_path": str(other_root),
                "default_branch": "dev",
            }
            real_urls = dispatch_engine._origin_remote_urls
            try:
                other_task = self._make_task(
                    "T-V100-OTHER-HOST",
                    status="in_progress",
                    branch=other_branch,
                    repository="other_host_repo",
                    next="Other host task",
                )
                after = reset_state((task_a, task_b), extra_tasks=(other_task,))
                after["worker_worktrees"]["leases"]["T-V100-OTHER-HOST"] = {
                    "task_id": "T-V100-OTHER-HOST",
                    "workspace_task_id": "T-V100-OTHER-HOST",
                    "branch": other_branch,
                    "repository_id": "other_host_repo",
                    runtime_state.LEASE_ALLOCATION_ID_FIELD: "alloc-other-host",
                }
                with mock.patch.object(
                    dispatch_engine,
                    "_origin_remote_urls",
                    side_effect=lambda p, **kw: (
                        ((other_gh_url,), (other_gh_url,))
                        if Path(p).resolve() == other_root.resolve()
                        else real_urls(p, **kw)
                    ),
                ):
                    self._watched_round(after)
                self.assertNotIn(marker, after["worker_worktrees"]["leases"]["T-V100-OTHER-HOST"])
                self.assertEqual(self.task_record("T-V100-OTHER-HOST")["next"], "Other host task")
            finally:
                self.config["coordination"]["repositories"] = saved_repos
                self._git("push", "origin", f":refs/heads/{other_branch}")

        # --- Item 4: URL-only & legacy PR same-repo vs fork vs nonexistent head through dispatch_ready_tasks ---
        with self.subTest(item="4_url_and_legacy_fork_vs_same_repo"):
            good_branch = "task/T-V100-GOOD-HEAD"
            self._git("push", "origin", f"HEAD:refs/heads/{good_branch}")
            gh_base = f"https://github.com/{self.REPO_SLUG}/pull"
            url_same = self._make_task("T-V100-URL-SAME", status="in_progress", pr_url=f"{gh_base}/101", next="URL same")
            leg_same = self._make_task("T-V100-LEG-SAME", status="in_progress", pr=f"{gh_base}/101", next="Leg same")
            url_fork = self._make_task("T-V100-URL-FORK", status="in_progress", pr_url=f"{gh_base}/102", next="URL fork")
            leg_fork = self._make_task("T-V100-LEG-FORK", status="in_progress", pr=f"{gh_base}/102", next="Leg fork")
            url_gone = self._make_task("T-V100-URL-GONE", status="in_progress", pr_url=f"{gh_base}/103", next="URL gone")
            self._pr_record_stub.side_effect = lambda num, *_a, **_kw: {
                101: {
                    "number": 101, "state": "OPEN", "merged": False, "headRefName": good_branch,
                    "isCrossRepository": False, "baseRepository": self.REPO_SLUG,
                    "headRepository": {"nameWithOwner": self.REPO_SLUG}, "headRepositoryMatchesBase": True,
                },
                102: {
                    "number": 102, "state": "OPEN", "merged": False, "headRefName": good_branch,
                    "isCrossRepository": True, "baseRepository": self.REPO_SLUG,
                    "headRepository": {"nameWithOwner": "fork/repo"}, "headRepositoryMatchesBase": False,
                },
                103: {
                    "number": 103, "state": "OPEN", "merged": False, "headRefName": "task/does-not-exist",
                    "isCrossRepository": False, "baseRepository": self.REPO_SLUG,
                    "headRepository": {"nameWithOwner": self.REPO_SLUG}, "headRepositoryMatchesBase": True,
                },
            }.get(num)
            try:
                after = reset_state((task_a, task_b), extra_tasks=(url_same, leg_same, url_fork, leg_fork, url_gone))
                self._watched_round(after)
                self.assertEqual(self.task_record("T-V100-URL-SAME")["branch"], good_branch)
                self.assertEqual(self.task_record("T-V100-LEG-SAME")["branch"], good_branch)
                self.assertEqual(self.task_record("T-V100-URL-FORK")["branch"], "task/T-V100-URL-FORK")
                self.assertIn("does not exist on the remote", self.task_record("T-V100-URL-FORK")["next"])
                self.assertEqual(self.task_record("T-V100-LEG-FORK")["branch"], "task/T-V100-LEG-FORK")
                self.assertIn("does not exist on the remote", self.task_record("T-V100-LEG-FORK")["next"])
                self.assertEqual(self.task_record("T-V100-URL-GONE")["branch"], "task/T-V100-URL-GONE")
                self.assertIn("does not exist on the remote", self.task_record("T-V100-URL-GONE")["next"])
            finally:
                self._git("push", "origin", f":refs/heads/{good_branch}")

        # --- Item 5: Overlong malformed PR number keeps card unknown without blocking healthy sibling dispatch ---
        with self.subTest(item="5_overlong_pr_number_does_not_block_healthy_card"):
            overlong = "9" * 5000
            leading_zero_overlong = ("0" * 5000) + "88"
            bad_num = self._make_task(
                "T-V100-BAD-NUM", status="in_progress", owner="Codex", priority="P3", pr_number=overlong, next="Bad num"
            )
            bad_url = self._make_task(
                "T-V100-BAD-URL",
                status="in_progress",
                owner="Codex",
                priority="P3",
                pr_url=f"https://github.com/{self.REPO_SLUG}/pull/{overlong}",
                next="Bad url",
            )
            bad_lz_num = self._make_task(
                "T-V103-BAD-LZ-NUM",
                status="in_progress",
                owner="Codex",
                priority="P3",
                pr_number=leading_zero_overlong,
                next="Bad lz num",
            )
            bad_lz_leg = self._make_task(
                "T-V103-BAD-LZ-LEG",
                status="in_progress",
                owner="Codex",
                priority="P3",
                pr=f"#{leading_zero_overlong}",
                next="Bad lz leg",
            )
            healthy_todo = self._make_task(
                "T-V100-HEALTHY-TODO", status="todo", owner="Codex", priority="P0", next="Assignment created"
            )
            after = reset_state((task_a, task_b), extra_tasks=(bad_num, bad_url, bad_lz_num, bad_lz_leg, healthy_todo))
            self._pr_record_stub.reset_mock()
            self._pr_record_stub.side_effect = None
            self._pr_record_stub.return_value = None
            reconciled_5: dict[str, str] = {}
            real_rec_5 = dispatch_engine.reconcile_task_reality

            def capture_5(*args, **kwargs):
                res = real_rec_5(*args, **kwargs)
                for t in self.read_board()["tasks"]:
                    reconciled_5[t["id"]] = str(t.get("next") or "")
                return res

            with mock.patch.object(dispatch_engine, "reconcile_task_reality", side_effect=capture_5):
                self._watched_round(after)
            self._pr_record_stub.assert_not_called()
            for tid in ("T-V100-BAD-NUM", "T-V100-BAD-URL", "T-V103-BAD-LZ-NUM", "T-V103-BAD-LZ-LEG"):
                self.assertIn("its PR status could not be verified", reconciled_5[tid])
            healthy_events = [e for e in self.read_events() if e.get("task_id") == "T-V100-HEALTHY-TODO"]
            self.assertEqual(len(healthy_events), 1)
            self.assertEqual(after["queue"]["events"][healthy_events[0]["event_id"]]["status"], "started")

        # --- Item 6 (v103/v104 #1): Two unrelated notification batches + atomic queue/HEAD swap while unread remain ---
        real_collect = worker_workspace._FileWatch._collect
        for order in ((task_a, task_b), (task_b, task_a)):
            for swap_kind in ("queue_drop", "head_detach"):
                with self.subTest(item="6_two_unrelated_batches_then_swap", order=order, swap_kind=swap_kind):
                    after = reset_state(order)
                    before_fds = watching()
                    armed = [False]
                    reads_seen = [0]
                    swapped = [False]
                    in_changed = [0]
                    collect_in_changed = [0]

                    def hold_two_batches(self_exec, execution, deadline, _armed=armed):
                        res = real_hold(self_exec, execution, deadline)
                        if _armed[0] and execution.run.task_id == task_a:
                            self._write_unrelated(head_a.parent, 1)
                        return res

                    def read_after_two_batches(
                        handle, size, _armed=armed, _reads=reads_seen, _swapped=swapped, _kind=swap_kind
                    ):
                        data = real_read(handle, size)
                        if _armed[0] and "inotify" in os.readlink(f"/proc/self/fd/{handle}"):
                            _reads[0] += 1
                            if _reads[0] == 1:
                                self._write_unrelated(head_a.parent, 1)
                            elif _reads[0] == 2 and not _swapped[0]:
                                _swapped[0] = True
                                self._write_unrelated(head_a.parent, 1)
                                if _kind == "queue_drop":
                                    drop_event_a()
                                else:
                                    head_a.write_text(detached_a, encoding="utf-8")
                        return data

                    def collect_spy(
                        files, dirs, _in_changed=in_changed, _hits=collect_in_changed
                    ):
                        if _in_changed[0] > 0:
                            _hits[0] += 1
                        return real_collect(files, dirs)

                    def changed_no_collect(fw_self, deadline=None, _in_changed=in_changed):
                        _in_changed[0] += 1
                        try:
                            return real_changed(fw_self, deadline)
                        finally:
                            _in_changed[0] -= 1

                    with (
                        mock.patch.object(dispatch_engine._InitialExecutions, "hold", hold_two_batches),
                        mock.patch.object(os, "read", side_effect=read_after_two_batches),
                        mock.patch.object(worker_workspace._FileWatch, "_collect", classmethod(lambda _cls, f, d: collect_spy(f, d))),
                        mock.patch.object(worker_workspace._FileWatch, "changed", changed_no_collect),
                    ):
                        _reads_out, judged = self._watched_round(
                            after, after={"recent": lambda _armed=armed: _armed.__setitem__(0, True)}
                        )
                    self.assertTrue(swapped[0])
                    self.assertEqual(collect_in_changed[0], 0)
                    self.assertEqual(judged[task_a], (False, False))
                    self.assertEqual(self.task_record(task_a)["next"], warning_a)
                    self.assertEqual(judged[task_b], (False, True))
                    self.assertEqual(self.task_record(task_b)["next"], note_b)
                    self.assertEqual(watching(), before_fds)
                    self.assertEqual({r: w["pid"] for r, w in after["workers"].items()}, runs)

        # --- Item 7 (v103 #2): A times out FIRST, then during B's proof/hold A expires or exits ---
        for order in ((task_a, task_b), (task_b, task_a)):
            for invalid_kind in ("exit", "lease_expiry"):
                with self.subTest(item="7_a_timeout_then_b_invalidates_a", order=order, invalid_kind=invalid_kind):
                    ShiftClock.ahead = timedelta()
                    after = reset_state(order)
                    if invalid_kind == "lease_expiry":
                        soon = common.isoformat_utc(datetime.now(UTC) + timedelta(hours=1))
                        far = common.isoformat_utc(datetime.now(UTC) + timedelta(hours=4))
                        after["workers"][ctx_a["run_id"]]["lease_expires_at"] = soon
                        after["queue"]["events"][ctx_a["event_id"]]["lease_expires_at"] = soon
                        after["workers"][ctx_b["run_id"]]["lease_expires_at"] = far
                        after["queue"]["events"][ctx_b["event_id"]]["lease_expires_at"] = far
                    before_fds = watching()
                    in_last = [False]
                    a_timed_out = [False]
                    a_invalidated_later = [False]

                    def prove_a_timeout_first(
                        self_exec, task, waiting, _in_last=in_last, _timed=a_timed_out
                    ):
                        if _in_last[0] and task.get("id") == task_a and not _timed[0]:
                            _timed[0] = True
                            raise TimeoutError("A timed out before B checked")
                        return real_prove(self_exec, task, waiting)

                    def hold_b_invalidates_a(
                        self_exec, execution, deadline, _timed=a_timed_out, _inv=a_invalidated_later, _kind=invalid_kind
                    ):
                        res = real_hold(self_exec, execution, deadline)
                        if _timed[0] and not _inv[0] and execution.run.task_id == task_b:
                            _inv[0] = True
                            if _kind == "lease_expiry":
                                ShiftClock.ahead = timedelta(hours=2)
                        return res

                    def has_ended_after_b(process, _inv=a_invalidated_later, _kind=invalid_kind):
                        ended = real_has_ended(process)
                        if _kind == "exit" and _inv[0]:
                            of = re.search(r"^Pid:\t(\d+)$", Path(f"/proc/self/fdinfo/{process}").read_text(), re.M)
                            if of and int(of[1]) == ctx_a["pid"]:
                                return True
                        return ended

                    with (
                        mock.patch.object(dispatch_engine._InitialExecutions, "prove", prove_a_timeout_first),
                        mock.patch.object(dispatch_engine._InitialExecutions, "hold", hold_b_invalidates_a),
                        mock.patch.object(dispatch_engine, "_has_ended", side_effect=has_ended_after_b),
                        mock.patch.object(supervisor, "datetime", ShiftClock),
                        mock.patch.object(dispatch_engine, "datetime", ShiftClock),
                    ):
                        _reads_out, judged = self._watched_round(
                            after, after={"recent": lambda _in_last=in_last: _in_last.__setitem__(0, True)}
                        )
                    ShiftClock.ahead = timedelta()
                    self.assertTrue(a_timed_out[0] and a_invalidated_later[0])
                    self.assertEqual(judged[task_a], (False, False))
                    self.assertEqual(self.task_record(task_a)["next"], warning_a)
                    self.assertEqual(judged[task_b], (False, True))
                    self.assertEqual(self.task_record(task_b)["next"], note_b)
                    self.assertEqual(watching(), before_fds)

        # --- Item 8 (v103 #3): Same-slug non-main root slow mount + origin host swap during refs/PR ---
        with self.subTest(item="8_non_main_root_slow_mount_and_origin_swap"):
            other_origin = self.tmp_path / "v103-alt" / f"{self.REPO_SLUG}.git"
            other_origin.parent.mkdir(parents=True, exist_ok=True)
            other_root = self.tmp_path / "v103-other-root"
            self._git("init", "--bare", other_origin, cwd=self.tmp_path)
            self._git("clone", other_origin, other_root, cwd=self.tmp_path)
            good_url = f"https://github.com/{self.REPO_SLUG}.git"
            bad_url = f"https://ghe.example.test/{self.REPO_SLUG}.git"
            alt_branch = "task/T-V103-ALT-HEAD"
            swap_branch = "task/T-V103-SWAP"
            self._git("push", "origin", f"HEAD:refs/heads/{alt_branch}")
            self._git("push", "origin", f"HEAD:refs/heads/{swap_branch}")
            saved_repos = copy.deepcopy(self.config["coordination"]["repositories"])
            self.config["coordination"]["repositories"]["v103_alt_repo"] = {
                "repo": self.REPO_SLUG,
                "local_path": str(other_root),
                "default_branch": "dev",
            }
            real_urls = dispatch_engine._origin_remote_urls
            release_slow = threading.Event()
            slow_entered = threading.Event()
            slow_exited = threading.Event()
            self.addCleanup(release_slow.set)
            try:
                # 8A: Slow mount on non-main root stays bounded and does not block healthy card B.
                slow_task = self._make_task(
                    "T-V103-SLOW-SRC",
                    status="in_progress",
                    branch=swap_branch,
                    repository="v103_alt_repo",
                    next="Keep slow src",
                )
                after = reset_state((task_a, task_b), extra_tasks=(slow_task,))
                started_8a = real_monotonic()

                def slow_urls(p, **kw):
                    if Path(p).resolve() == other_root.resolve():
                        slow_entered.set()
                        try:
                            release_slow.wait(30)
                            return ((good_url,), (good_url,))
                        finally:
                            slow_exited.set()
                    return real_urls(p, **kw)

                with (
                    mock.patch.object(dispatch_engine, "TASK_REALITY_RECHECK_BUDGET_SECONDS", 12.0),
                    mock.patch.object(dispatch_engine, "_origin_remote_urls", side_effect=slow_urls),
                ):
                    _reads_8a, judged_8a = self._watched_round(after)
                release_slow.set()
                self.assertTrue(slow_entered.is_set())
                self.assertTrue(slow_exited.wait(5.0))
                self.assertLess(real_monotonic() - started_8a, 18.0)
                self.assertEqual(judged_8a[task_b], (False, True))
                self.assertEqual(self.task_record(task_b)["next"], note_b)
                self.assertEqual(self.task_record("T-V103-SLOW-SRC")["next"], "Keep slow src")

                # 8B: Origin switches to foreign host AFTER setup during refs OR during PR query -> no PR repair, no lease marker.
                # Also include a task whose lease branch IS present in remote_branches so marker suppression is genuinely exercised.
                for swap_at in ("list 1", "pr"):
                    with self.subTest(item="8B_origin_swap", swap_at=swap_at):
                        swapped_host = [False]
                        post_swap_url_checks = [0]
                        swap_task = self._make_task(
                            "T-V103-SWAP",
                            status="in_progress",
                            branch="task/T-V103-MISSING",
                            repository="v103_alt_repo",
                            pr_number=203,
                            next="Keep swap note",
                        )
                        marker_task = self._make_task(
                            "T-V103-SWAP-MARKER",
                            status="in_progress",
                            branch=swap_branch,
                            repository="v103_alt_repo",
                            next="Keep swap marker note",
                        )
                        valid_pr_task = self._make_task(
                            "T-V103-VALID-PR",
                            status="in_progress",
                            branch="task/T-V103-OLD",
                            pr_number=204,
                            next="Keep valid note",
                        )
                        after = reset_state((task_a, task_b), extra_tasks=(swap_task, marker_task, valid_pr_task))
                        after["worker_worktrees"]["leases"]["T-V103-SWAP-MARKER"] = {
                            "task_id": "T-V103-SWAP-MARKER",
                            "workspace_task_id": "T-V103-SWAP-MARKER",
                            "branch": swap_branch,
                            "repository_id": "v103_alt_repo",
                            runtime_state.LEASE_ALLOCATION_ID_FIELD: "alloc-v103-swap",
                        }

                        def pr_stub_8b(num, *_a, _swap_at=swap_at, _swapped=swapped_host, **_kw):
                            if num == 203 and _swap_at == "pr":
                                _swapped[0] = True
                            return (
                                {
                                    "number": 203, "state": "OPEN", "merged": False, "headRefName": alt_branch,
                                    "isCrossRepository": False, "baseRepository": self.REPO_SLUG,
                                    "headRepository": {"nameWithOwner": self.REPO_SLUG}, "headRepositoryMatchesBase": True,
                                }
                                if num == 203
                                else {
                                    "number": 204, "state": "OPEN", "merged": False, "headRefName": alt_branch,
                                    "isCrossRepository": False, "baseRepository": self.REPO_SLUG,
                                    "headRepository": {"nameWithOwner": self.REPO_SLUG}, "headRepositoryMatchesBase": True,
                                }
                            )

                        self._pr_record_stub.side_effect = pr_stub_8b

                        def switching_urls(p, _swapped=swapped_host, _post=post_swap_url_checks, **kw):
                            if Path(p).resolve() == other_root.resolve():
                                if _swapped[0]:
                                    _post[0] += 1
                                    return ((bad_url,), (bad_url,))
                                return ((good_url,), (good_url,))
                            return real_urls(p, **kw)

                        hooks = {"list 1": lambda _swapped=swapped_host: _swapped.__setitem__(0, True)} if swap_at == "list 1" else None
                        with mock.patch.object(dispatch_engine, "_origin_remote_urls", side_effect=switching_urls):
                            self._watched_round(after, after=hooks)
                        self.assertTrue(swapped_host[0])
                        self.assertGreaterEqual(post_swap_url_checks[0], 1)
                        self.assertEqual(self.task_record("T-V103-SWAP")["branch"], "task/T-V103-MISSING")
                        self.assertNotIn(marker, after["worker_worktrees"]["leases"]["T-V103-SWAP-MARKER"])
                        self.assertEqual(self.task_record("T-V103-VALID-PR")["branch"], alt_branch)
            finally:
                release_slow.set()
                self.config["coordination"]["repositories"] = saved_repos
                self._git("push", "origin", f":refs/heads/{alt_branch}")
                self._git("push", "origin", f":refs/heads/{swap_branch}")

        # --- Item 9 (v104): Same-repo OPEN PR with '@' on remote is NOT repaired; legitimate PR IS repaired ---
        with self.subTest(item="9_at_branch_refused_and_valid_pr_repaired"):
            good_branch = "task/T-V104-GOOD"
            self._git("push", "origin", f"HEAD:refs/heads/{good_branch}")
            self._git("push", "origin", "HEAD:refs/heads/@")
            at_task = self._make_task("T-V104-AT", status="in_progress", pr_number=301, next="At note")
            ok_task = self._make_task("T-V104-OK", status="in_progress", pr_number=302, next="Ok note")
            self._pr_record_stub.side_effect = lambda num, *_a, **_kw: {
                301: {
                    "number": 301, "state": "OPEN", "merged": False, "headRefName": "@",
                    "isCrossRepository": False, "baseRepository": self.REPO_SLUG,
                    "headRepository": {"nameWithOwner": self.REPO_SLUG}, "headRepositoryMatchesBase": True,
                },
                302: {
                    "number": 302, "state": "OPEN", "merged": False, "headRefName": good_branch,
                    "isCrossRepository": False, "baseRepository": self.REPO_SLUG,
                    "headRepository": {"nameWithOwner": self.REPO_SLUG}, "headRepositoryMatchesBase": True,
                },
            }.get(num)
            try:
                after = reset_state((task_a, task_b), extra_tasks=(at_task, ok_task))
                reconciled_9: dict[str, dict[str, Any]] = {}
                real_rec_9 = dispatch_engine.reconcile_task_reality

                def capture_9(*args, **kwargs):
                    res = real_rec_9(*args, **kwargs)
                    for t in self.read_board()["tasks"]:
                        reconciled_9[t["id"]] = copy.deepcopy(t)
                    return res

                with mock.patch.object(dispatch_engine, "reconcile_task_reality", side_effect=capture_9):
                    self._watched_round(after)
                self.assertEqual(reconciled_9["T-V104-AT"]["branch"], "task/T-V104-AT")
                self.assertIn("does not exist on the remote", reconciled_9["T-V104-AT"]["next"])
                self.assertEqual(reconciled_9["T-V104-OK"]["branch"], good_branch)
                self.assertEqual(reconciled_9["T-V104-OK"]["next"], "Ok note")
            finally:
                self._git("push", "origin", f":refs/heads/{good_branch}")
                self._git("push", "origin", ":refs/heads/@")

        # --- Item 10 (v109 #1): Zero check-ref-format for skipped heads & bounded slow git check-ref-format ---
        real_sub_run = subprocess.run
        real_rec_v109 = dispatch_engine.reconcile_task_reality
        good_pr_10 = "task/T-V109-PR-OK"
        self._git("push", "origin", f"HEAD:refs/heads/{good_pr_10}")
        try:
            with self.subTest(item="10A_skip_check_ref_format_and_repair_valid"):
                same_t = self._make_task("T-V109-SAME", status="in_progress", owner="Claude", reviewer="Codex", branch="task/T-V109-SAME", pr_number=401, next="Same")
                miss_t = self._make_task("T-V109-MISS", status="in_progress", owner="Claude", reviewer="Codex", branch="task/T-V109-MISS", pr_number=402, next="Miss")
                unk_t = self._make_task("T-V109-UNK", status="in_progress", owner="Claude", reviewer="Codex", branch="task/T-V109-UNK", pr_number=403, next="Unk")
                ok_t = self._make_task("T-V109-OK", status="in_progress", owner="Claude", reviewer="Codex", branch="task/T-V109-OLD", pr_number=404, next="Ok")
                self._pr_record_stub.side_effect = lambda num, *_a, **_kw: {
                    401: {"number": 401, "state": "OPEN", "merged": False, "headRefName": "task/T-V109-SAME", "isCrossRepository": False, "baseRepository": self.REPO_SLUG, "headRepository": {"nameWithOwner": self.REPO_SLUG}, "headRepositoryMatchesBase": True},
                    402: {"number": 402, "state": "OPEN", "merged": False, "headRefName": "task/T-V109-NO-REMOTE", "isCrossRepository": False, "baseRepository": self.REPO_SLUG, "headRepository": {"nameWithOwner": self.REPO_SLUG}, "headRepositoryMatchesBase": True},
                    404: {"number": 404, "state": "OPEN", "merged": False, "headRefName": good_pr_10, "isCrossRepository": False, "baseRepository": self.REPO_SLUG, "headRepository": {"nameWithOwner": self.REPO_SLUG}, "headRepositoryMatchesBase": True},
                }.get(num)
                checked_refs: list[str] = []
                in_reconcile_10a = [False]
                reconciled_10a: dict[str, dict[str, Any]] = {}

                def capture_10a(*args, **kwargs):
                    in_reconcile_10a[0] = True
                    try:
                        res = real_rec_v109(*args, **kwargs)
                    finally:
                        in_reconcile_10a[0] = False
                    for t in self.read_board()["tasks"]:
                        reconciled_10a[t["id"]] = copy.deepcopy(t)
                    return res

                def spy_check_ref(cmd, *_a, **_kw):
                    if in_reconcile_10a[0] and isinstance(cmd, list) and cmd[:2] == ["git", "check-ref-format"]:
                        checked_refs.append(cmd[2])
                    return real_sub_run(cmd, *_a, **_kw)

                after = reset_state((task_a, task_b), extra_tasks=(same_t, miss_t, unk_t, ok_t))
                with (
                    mock.patch.object(dispatch_engine, "reconcile_task_reality", side_effect=capture_10a),
                    mock.patch.object(worker_workspace.subprocess, "run", side_effect=spy_check_ref),
                ):
                    self._watched_round(after)
                self.assertEqual(checked_refs, [f"refs/heads/{good_pr_10}"])
                self.assertEqual(reconciled_10a["T-V109-OK"]["branch"], good_pr_10)
                self.assertEqual(reconciled_10a["T-V109-OK"]["next"], "Ok")
                self.assertIn("does not exist on the remote", reconciled_10a["T-V109-MISS"]["next"])
                self.assertIn("its PR status could not be verified", reconciled_10a["T-V109-UNK"]["next"])

            for order in ((task_a, task_b), (task_b, task_a)):
                for block_mode in ("startup", "exit"):
                    with self.subTest(item="10B_slow_check_ref_format", order=order, block_mode=block_mode):
                        good_pr_10b = f"task/T-V109-PR-OK-{block_mode}-{order[0]}"
                        self._git("push", "origin", f"HEAD:refs/heads/{good_pr_10b}")
                        slow_pr = self._make_task(
                            "T-V109-SLOW-REF", status="in_progress", owner="Claude", reviewer="Codex", priority="P3",
                            branch="task/T-V109-GONE", pr_number=405, next="Keep slow ref",
                        )
                        healthy_todo = self._make_task(
                            "T-V109-CTRL-TODO", status="todo", owner="Codex", priority="P0", next="Ready"
                        )
                        self._pr_record_stub.side_effect = lambda num, *_a, _b=good_pr_10b, **_kw: (
                            {
                                "number": 405, "state": "OPEN", "merged": False, "headRefName": _b,
                                "isCrossRepository": False, "baseRepository": self.REPO_SLUG,
                                "headRepository": {"nameWithOwner": self.REPO_SLUG}, "headRepositoryMatchesBase": True,
                            }
                            if num == 405 else None
                        )
                        after = reset_state(order, extra_tasks=(slow_pr, healthy_todo))
                        after.pop("task_reality_reconciled_at", None)
                        self.state_path.unlink(missing_ok=True)
                        runtime_state.save_runtime_state(self.config, after)
                        release = threading.Event()
                        entered = threading.Event()
                        self.addCleanup(release.set)
                        reconciled_10b: dict[str, dict[str, Any]] = {}
                        reconcile_elapsed_10b: list[float] = []

                        def capture_10b(*args, _rec=reconciled_10b, _el=reconcile_elapsed_10b, **kwargs):
                            rec_t0 = real_monotonic()
                            try:
                                res = real_rec_v109(*args, **kwargs)
                            finally:
                                _el.append(real_monotonic() - rec_t0)
                            for t in self.read_board()["tasks"]:
                                _rec[t["id"]] = copy.deepcopy(t)
                            return res

                        def slow_check_ref(cmd, *_a, _mode=block_mode, _b=good_pr_10b, _release=release, _entered=entered, **_kw):
                            if isinstance(cmd, list) and cmd[:2] == ["git", "check-ref-format"] and cmd[2] == f"refs/heads/{_b}":
                                _entered.set()
                                _release.wait(15.0)
                                if _mode == "startup":
                                    raise OSError("slow git startup released")
                                return subprocess.CompletedProcess(cmd, 0, "", "")
                            return real_sub_run(cmd, *_a, **_kw)

                        started_at = datetime.now(UTC).replace(microsecond=0)
                        t0 = real_monotonic()
                        try:
                            with (
                                mock.patch.object(dispatch_engine, "TASK_REALITY_RECHECK_BUDGET_SECONDS", 6.0),
                                mock.patch.object(dispatch_engine, "reconcile_task_reality", side_effect=capture_10b),
                                mock.patch.object(worker_workspace.subprocess, "run", side_effect=slow_check_ref),
                            ):
                                after, _cap, _rec = self._run_supervisor_boot_cycle()
                        finally:
                            release.set()
                            for rid, worker in list((after.get("workers") or {}).items()):
                                if rid not in runs:
                                    pid = worker.get("pid")
                                    if isinstance(pid, int) and pid > 0:
                                        with contextlib.suppress(OSError):
                                            os.kill(pid, 15)
                            self.state_path.unlink(missing_ok=True)
                            self._git("push", "origin", f":refs/heads/{good_pr_10b}")
                        self.assertTrue(entered.is_set())
                        self.assertTrue(reconcile_elapsed_10b)
                        self.assertLess(reconcile_elapsed_10b[0], 14.0)
                        self.assertLess(real_monotonic() - t0, 90.0)
                        self.assertEqual(reconciled_10b["T-V109-SLOW-REF"]["branch"], "task/T-V109-GONE")
                        self.assertIn("does not exist on the remote", reconciled_10b["T-V109-SLOW-REF"]["next"])
                        self.assertEqual(self.task_record(task_b)["next"], note_b)
                        ctrl_runs = [w for w in after["workers"].values() if w.get("task_id") == "T-V109-CTRL-TODO"]
                        self.assertEqual(len(ctrl_runs), 1)
                        self.assertGreaterEqual(
                            runtime_state._proven_time(after["supervisor"]["last_heartbeat_at"]), started_at
                        )
        finally:
            self._git("push", "origin", f":refs/heads/{good_pr_10}")

        # --- Item 11 (v109 #2): PR alt branch deleted after relist while B triggers recent -> no repair ---
        alt_pr_branch = "task/T-V109-ALT-DEL"
        keep_pr_branch = "task/T-V109-ALT-KEEP"
        self._git("push", "origin", f"HEAD:refs/heads/{keep_pr_branch}")
        try:
            for order in ((task_a, task_b), (task_b, task_a)):
                for delete_alt in (True, False):
                    with self.subTest(item="11_pr_alt_branch_recent_delete", order=order, delete_alt=delete_alt):
                        target_branch = alt_pr_branch if delete_alt else keep_pr_branch
                        if delete_alt:
                            self._git("push", "origin", f"HEAD:refs/heads/{alt_pr_branch}")
                        pr_rec = {
                            "number": 411, "state": "OPEN", "merged": False, "headRefName": target_branch,
                            "isCrossRepository": False, "baseRepository": self.REPO_SLUG,
                            "headRepository": {"nameWithOwner": self.REPO_SLUG}, "headRepositoryMatchesBase": True,
                        }
                        self._pr_record_stub.side_effect = lambda num, *_a, _pr=pr_rec, **_kw: _pr if num == 411 else None
                        alt_card = self._make_task(
                            "T-V109-ALT-CARD", status="in_progress", owner="Claude", reviewer="Codex",
                            branch="task/T-V109-ALT-OLD", pr_number=411, next="Keep alt",
                        )
                        after = reset_state(order, extra_tasks=(alt_card,))
                        deleted = [False]
                        reconciled_11: dict[str, dict[str, Any]] = {}

                        def capture_11(*args, _rec=reconciled_11, **kwargs):
                            res = real_rec_v109(*args, **kwargs)
                            for t in self.read_board()["tasks"]:
                                _rec[t["id"]] = copy.deepcopy(t)
                            return res

                        def delete_after_relist(_del=delete_alt, _deleted=deleted):
                            if _del and not _deleted[0]:
                                _deleted[0] = True
                                self._git("push", "origin", f":refs/heads/{alt_pr_branch}")

                        with mock.patch.object(dispatch_engine, "reconcile_task_reality", side_effect=capture_11):
                            _reads_11, judged_11 = self._watched_round(after, after={"list 2": delete_after_relist})
                        self.assertEqual(judged_11[task_b], (False, True))
                        self.assertEqual(self.task_record(task_b)["next"], note_b)
                        if delete_alt:
                            self.assertTrue(deleted[0])
                            self.assertEqual(reconciled_11["T-V109-ALT-CARD"]["branch"], "task/T-V109-ALT-OLD")
                            self.assertIn("does not exist on the remote", reconciled_11["T-V109-ALT-CARD"]["next"])
                        else:
                            self.assertEqual(reconciled_11["T-V109-ALT-CARD"]["branch"], keep_pr_branch)
                            self.assertEqual(reconciled_11["T-V109-ALT-CARD"]["next"], "Keep alt")
        finally:
            self._git("push", "origin", f":refs/heads/{keep_pr_branch}")

        # --- Item 12 (v109 #3): Main origin host swap & non-main local_path repointing (pos & neg, real listed lease branch) ---
        live_main_branch = "task/T-V109-MAIN-LIVE"
        live_alt_branch = "task/T-V109-ALT-LIVE"
        alt_head_12 = "task/T-V109-PR-HEAD-12"
        self._git("push", "origin", f"HEAD:refs/heads/{live_main_branch}")
        self._git("push", "origin", f"HEAD:refs/heads/{live_alt_branch}")
        self._git("push", "origin", f"HEAD:refs/heads/{alt_head_12}")
        main_good_url = f"https://github.com/{self.REPO_SLUG}.git"
        main_bad_url = f"https://ghe.example.test/{self.REPO_SLUG}.git"
        alt_origin_12 = self.tmp_path / "v109-alt" / f"{self.REPO_SLUG}.git"
        alt_origin_12.parent.mkdir(parents=True, exist_ok=True)
        alt_real_12 = self.tmp_path / "v109-alt-real"
        alt_decoy_12 = self.tmp_path / "v109-alt-decoy"
        alt_link_12 = self.tmp_path / "v109-alt-link"
        self._git("init", "--bare", alt_origin_12, cwd=self.tmp_path)
        self._git("clone", alt_origin_12, alt_real_12, cwd=self.tmp_path)
        self._git("clone", alt_origin_12, alt_decoy_12, cwd=self.tmp_path)
        alt_link_12.symlink_to(alt_real_12)
        saved_repos_12 = copy.deepcopy(self.config["coordination"]["repositories"])
        real_urls_12 = dispatch_engine._origin_remote_urls
        try:
            # 12A: Main-root origin swap vs unchanged positive control.
            for swap_main in (True, False):
                with self.subTest(item="12A_main_origin_swap", swap_main=swap_main):
                    self.config["coordination"]["repositories"] = copy.deepcopy(saved_repos_12)
                    self.config["coordination"]["repositories"]["pantheon"] = {
                        "repo": self.REPO_SLUG,
                        "local_path": str(self.repo_root),
                        "default_branch": "dev",
                    }
                    main_pr_task = self._make_task(
                        "T-V109-MAIN-PR", status="in_progress", owner="Claude", reviewer="Codex", branch="task/T-V109-MAIN-MISS",
                        repository="pantheon", pr_number=421, next="Keep main pr",
                    )
                    main_mark_task = self._make_task(
                        "T-V109-MAIN-MARK", status="in_progress", owner="Claude", reviewer="Codex", branch=live_main_branch,
                        repository="pantheon", waiting_for="Human/Ops", next="Keep main mark",
                    )
                    self._pr_record_stub.side_effect = lambda num, *_a, **_kw: (
                        {
                            "number": 421, "state": "OPEN", "merged": False, "headRefName": alt_head_12,
                            "isCrossRepository": False, "baseRepository": self.REPO_SLUG,
                            "headRepository": {"nameWithOwner": self.REPO_SLUG}, "headRepositoryMatchesBase": True,
                        }
                        if num == 421 else None
                    )
                    after = reset_state((task_a, task_b), extra_tasks=(main_pr_task, main_mark_task))
                    after["worker_worktrees"]["leases"]["T-V109-MAIN-MARK"] = {
                        "task_id": "T-V109-MAIN-MARK",
                        "workspace_task_id": "T-V109-MAIN-MARK",
                        "branch": live_main_branch,
                        "repository_id": "pantheon",
                        runtime_state.LEASE_ALLOCATION_ID_FIELD: "alloc-v109-main",
                    }
                    swapped = [False]
                    reconciled_12a: dict[str, dict[str, Any]] = {}
                    reconciled_leases_12a: dict[str, dict[str, Any]] = {}

                    def capture_12a(*args, _rec=reconciled_12a, _leases=reconciled_leases_12a, **kwargs):
                        res = real_rec_v109(*args, **kwargs)
                        for t in self.read_board()["tasks"]:
                            _rec[t["id"]] = copy.deepcopy(t)
                        st_arg = args[2] if len(args) > 2 else kwargs.get("state")
                        if isinstance(st_arg, dict):
                            _leases.update(copy.deepcopy((st_arg.get("worker_worktrees") or {}).get("leases") or {}))
                        return res

                    def main_urls(p, _swapped=swapped, **kw):
                        if _swapped[0] and Path(p).resolve() == self.repo_root.resolve():
                            return ((main_bad_url,), (main_bad_url,))
                        return real_urls_12(p, **kw)

                    hooks = {"list 2": lambda _s=swapped, _on=swap_main: _s.__setitem__(0, _on)}
                    with (
                        mock.patch.object(dispatch_engine, "reconcile_task_reality", side_effect=capture_12a),
                        mock.patch.object(dispatch_engine, "_origin_remote_urls", side_effect=main_urls),
                    ):
                        self._watched_round(after, after=hooks)
                    if swap_main:
                        self.assertTrue(swapped[0])
                        self.assertEqual(reconciled_12a["T-V109-MAIN-PR"]["branch"], "task/T-V109-MAIN-MISS")
                        self.assertEqual(reconciled_12a["T-V109-MAIN-PR"]["next"], "Keep main pr")
                        self.assertNotIn(marker, reconciled_leases_12a["T-V109-MAIN-MARK"])
                        self.assertNotIn(marker, after["worker_worktrees"]["leases"]["T-V109-MAIN-MARK"])
                    else:
                        self.assertEqual(reconciled_12a["T-V109-MAIN-PR"]["branch"], alt_head_12)
                        self.assertIn(marker, reconciled_leases_12a["T-V109-MAIN-MARK"])
                        self.assertIn(marker, after["worker_worktrees"]["leases"]["T-V109-MAIN-MARK"])

            # 12B: Non-main local_path repointing (symlink retarget, config mutation, and unchanged positive control).
            for mode in ("symlink", "config", "unchanged"):
                with self.subTest(item="12B_non_main_local_path_repoint", mode=mode):
                    if alt_link_12.is_symlink():
                        alt_link_12.unlink()
                    alt_link_12.symlink_to(alt_real_12)
                    self.config["coordination"]["repositories"] = copy.deepcopy(saved_repos_12)
                    self.config["coordination"]["repositories"]["v109_alt"] = {
                        "repo": self.REPO_SLUG,
                        "local_path": str(alt_link_12),
                        "default_branch": "dev",
                    }
                    alt_pr_task = self._make_task(
                        "T-V109-ALT-PR", status="in_progress", owner="Claude", reviewer="Codex", branch="task/T-V109-ALT-MISS",
                        repository="v109_alt", pr_number=422, next="Keep alt pr",
                    )
                    alt_mark_task = self._make_task(
                        "T-V109-ALT-MARK", status="in_progress", owner="Claude", reviewer="Codex", branch=live_alt_branch,
                        repository="v109_alt", waiting_for="Human/Ops", next="Keep alt mark",
                    )
                    self._pr_record_stub.side_effect = lambda num, *_a, **_kw: (
                        {
                            "number": 422, "state": "OPEN", "merged": False, "headRefName": alt_head_12,
                            "isCrossRepository": False, "baseRepository": self.REPO_SLUG,
                            "headRepository": {"nameWithOwner": self.REPO_SLUG}, "headRepositoryMatchesBase": True,
                        }
                        if num == 422 else None
                    )
                    after = reset_state((task_a, task_b), extra_tasks=(alt_pr_task, alt_mark_task))
                    after["worker_worktrees"]["leases"]["T-V109-ALT-MARK"] = {
                        "task_id": "T-V109-ALT-MARK",
                        "workspace_task_id": "T-V109-ALT-MARK",
                        "branch": live_alt_branch,
                        "repository_id": "v109_alt",
                        runtime_state.LEASE_ALLOCATION_ID_FIELD: "alloc-v109-alt",
                    }
                    reconciled_12b: dict[str, dict[str, Any]] = {}
                    reconciled_leases_12b: dict[str, dict[str, Any]] = {}

                    def capture_12b(*args, _rec=reconciled_12b, _leases=reconciled_leases_12b, **kwargs):
                        res = real_rec_v109(*args, **kwargs)
                        for t in self.read_board()["tasks"]:
                            _rec[t["id"]] = copy.deepcopy(t)
                        st_arg = args[2] if len(args) > 2 else kwargs.get("state")
                        if isinstance(st_arg, dict):
                            _leases.update(copy.deepcopy((st_arg.get("worker_worktrees") or {}).get("leases") or {}))
                        return res

                    def repoint(_mode=mode):
                        if _mode == "symlink":
                            alt_link_12.unlink()
                            alt_link_12.symlink_to(alt_decoy_12)
                        elif _mode == "config":
                            self.config["coordination"]["repositories"]["v109_alt"]["local_path"] = str(alt_decoy_12)

                    def alt_urls(p, **kw):
                        if Path(p).resolve() in {alt_real_12.resolve(), alt_decoy_12.resolve()}:
                            return ((main_good_url,), (main_good_url,))
                        return real_urls_12(p, **kw)

                    with (
                        mock.patch.object(dispatch_engine, "reconcile_task_reality", side_effect=capture_12b),
                        mock.patch.object(dispatch_engine, "_origin_remote_urls", side_effect=alt_urls),
                    ):
                        self._watched_round(after, after={"list 1": repoint})
                    if mode == "unchanged":
                        self.assertEqual(reconciled_12b["T-V109-ALT-PR"]["branch"], alt_head_12)
                        self.assertIn(marker, reconciled_leases_12b["T-V109-ALT-MARK"])
                        self.assertIn(marker, after["worker_worktrees"]["leases"]["T-V109-ALT-MARK"])
                    else:
                        self.assertEqual(reconciled_12b["T-V109-ALT-PR"]["branch"], "task/T-V109-ALT-MISS")
                        self.assertNotIn(marker, reconciled_leases_12b["T-V109-ALT-MARK"])
                        self.assertNotIn(marker, after["worker_worktrees"]["leases"]["T-V109-ALT-MARK"])
        finally:
            self.config["coordination"]["repositories"] = saved_repos_12
            if alt_link_12.is_symlink():
                alt_link_12.unlink()
            for br in (live_main_branch, live_alt_branch, alt_head_12):
                self._git("push", "origin", f":refs/heads/{br}")

        # --- Item 13 (v109 #4): Pruned event / replaced allocation + last-read timeout with live PID & unexpired lease ---
        for order in ((task_a, task_b), (task_b, task_a)):
            for drift in ("prune_event", "allocation_drift"):
                for timeout_at in ("at_last_prove", "recheck_one"):
                    with self.subTest(item="13_drift_plus_timeout_live_pid", order=order, drift=drift, timeout_at=timeout_at):
                        after = reset_state(order)
                        before_fds = watching()
                        in_last = [False]
                        drifted = [False]
                        timed = [False]

                        def apply_drift(_after=after, _drift=drift, _drifted=drifted):
                            if _drifted[0]:
                                return
                            _drifted[0] = True
                            if _drift == "prune_event":
                                drop_event_a()
                            else:
                                _after["worker_worktrees"]["leases"][task_a][
                                    runtime_state.LEASE_ALLOCATION_ID_FIELD
                                ] = "wlease-drifted-v109"

                        def prove_13(self_exec, task, waiting, _in_last=in_last, _timed=timed, _at=timeout_at, _drift=apply_drift):
                            if _in_last[0] and task.get("id") == task_a and _at == "at_last_prove" and not _timed[0]:
                                _drift()
                                _timed[0] = True
                                raise TimeoutError("last prove timeout after drift")
                            return real_prove(self_exec, task, waiting)

                        def hold_13(self_exec, execution, deadline, _in_last=in_last, _drifted=drifted, _timed=timed, _at=timeout_at, _drift=apply_drift):
                            if _in_last[0] and _at == "recheck_one" and execution.run.task_id == task_a:
                                if not _drifted[0]:
                                    res = real_hold(self_exec, execution, deadline)
                                    _drift()
                                    self._write_unrelated(head_a.parent, 1)
                                    return res
                                _timed[0] = True
                                raise TimeoutError("recheck_one timeout after drift")
                            return real_hold(self_exec, execution, deadline)

                        def holds_13(self_exec, tid, deadline, _in_last=in_last, _drifted=drifted, _at=timeout_at):
                            if _in_last[0] and _at == "recheck_one" and _drifted[0] and tid == task_a:
                                return False
                            return real_holds(self_exec, tid, deadline)

                        with (
                            mock.patch.object(dispatch_engine._InitialExecutions, "prove", prove_13),
                            mock.patch.object(dispatch_engine._InitialExecutions, "hold", hold_13),
                            mock.patch.object(dispatch_engine._InitialExecutions, "holds", holds_13),
                        ):
                            _reads_13, judged_13 = self._watched_round(
                                after, after={"recent": lambda _in_last=in_last: _in_last.__setitem__(0, True)}
                            )
                        self.assertTrue(drifted[0] and timed[0])
                        self.assertEqual(judged_13[task_a], (False, False))
                        self.assertEqual(self.task_record(task_a)["next"], warning_a)
                        self.assertEqual(judged_13[task_b], (False, True))
                        self.assertEqual(self.task_record(task_b)["next"], note_b)
                        self.assertEqual(watching(), before_fds)
                        # Second round after disk reload keeps warning_a and healthy sibling B intact with unique PIDs.
                        self.state_path.unlink(missing_ok=True)
                        runtime_state.save_runtime_state(self.config, after)
                        reloaded = runtime_state.load_runtime_state(self.config)
                        _reads_13b, judged_13b = self._watched_round(reloaded)
                        self.assertEqual(judged_13b[task_a], (False, False))
                        self.assertEqual(self.task_record(task_a)["next"], warning_a)
                        self.assertEqual(judged_13b[task_b], (False, True))
                        self.assertEqual(self.task_record(task_b)["next"], note_b)
                        self.assertEqual({r: w["pid"] for r, w in reloaded["workers"].items()}, runs)

        # Positive control: late push right before recheck_one timeout keeps note_a via probe_late_push_trace.
        with self.subTest(item="13_late_push_on_recheck_one_timeout"):
            after = reset_state((task_a, task_b))
            before_fds = watching()
            in_last = [False]
            pushed = [False]
            timed = [False]

            def hold_late_push(self_exec, execution, deadline, _in_last=in_last, _pushed=pushed, _timed=timed):
                if _in_last[0] and execution.run.task_id == task_a:
                    if not _pushed[0]:
                        res = real_hold(self_exec, execution, deadline)
                        _pushed[0] = True
                        self._git("push", "origin", f"HEAD:refs/heads/{branch_a}", cwd=ctx_a["worktree_path"])
                        return res
                    _timed[0] = True
                    raise TimeoutError("recheck_one timeout after late push")
                return real_hold(self_exec, execution, deadline)

            def holds_late_push(self_exec, tid, deadline, _in_last=in_last, _pushed=pushed):
                if _in_last[0] and _pushed[0] and tid == task_a:
                    return False
                return real_holds(self_exec, tid, deadline)

            with (
                mock.patch.object(dispatch_engine._InitialExecutions, "hold", hold_late_push),
                mock.patch.object(dispatch_engine._InitialExecutions, "holds", holds_late_push),
            ):
                _reads_lp, judged_lp = self._watched_round(
                    after, after={"recent": lambda _in_last=in_last: _in_last.__setitem__(0, True)}
                )
            self.assertTrue(pushed[0] and timed[0])
            self.assertEqual(judged_lp[task_a], (None, False))
            self.assertEqual(self.task_record(task_a)["next"], note_a)
            self.assertEqual(judged_lp[task_b], (False, True))
            self.assertEqual(watching(), before_fds)
            _reads_lp2, judged_lp2 = self._watched_round(after)
            self.assertEqual(judged_lp2[task_a], (True, False))
            self.assertIn(marker, after["worker_worktrees"]["leases"][task_a])

        self._reset_pr_stubs()
        self._cleanup_active_workers(timeout=5.0)
        self._assert_no_checkout_leakage()

    def test_v100_review_dispatch_real_queue_generation_switch_and_live_reload(self) -> None:
        """Real isolated event-queue.jsonl review dispatch lifecycle across source changes and live reload."""
        ts_1 = "2027-01-02T01:00:00Z"
        ts_2 = "2027-01-02T01:05:00Z"
        runtime = supervisor.runtime_ai_status
        task_id = "T-V100-REV-Q"
        branch = f"task/{task_id}"

        # Create real base_1, base_2 on origin/dev and real head_1, head_2 on branch
        # so review_source_block_reason validates genuine Git ancestry and trailers.
        self._git("-c", "core.hooksPath=/dev/null", "commit", "--allow-empty", "-m", "base 1")
        base_1 = self._git("rev-parse", "HEAD")
        self._git("push", "origin", "HEAD:refs/heads/dev")
        self._git("-c", "core.hooksPath=/dev/null", "commit", "--allow-empty", "-m", "base 2")
        base_2 = self._git("rev-parse", "HEAD")
        self._git("push", "origin", "HEAD:refs/heads/dev")
        self._git("checkout", "-B", branch, base_1)
        self._git(
            "-c", "core.hooksPath=/dev/null", "commit", "--allow-empty",
            "-m", "T-V100-REV-Q: rev head 1\n\nLLM-Agent: Claude\nTask-ID: T-V100-REV-Q\nReviewer: Codex",
        )
        head_1 = self._git("rev-parse", "HEAD")
        self._git(
            "-c", "core.hooksPath=/dev/null", "commit", "--allow-empty",
            "-m", "T-V100-REV-Q: rev head 2\n\nLLM-Agent: Claude\nTask-ID: T-V100-REV-Q\nReviewer: Codex",
        )
        head_2 = self._git("rev-parse", "HEAD")
        self._git("checkout", "dev")
        self._git("checkout", "-B", "merged-dev-check", base_1)
        self._git("-c", "core.hooksPath=/dev/null", "merge", "--no-ff", "-m", "T-V100-REV-Q: merge rev head 1", head_1)
        merge_commit_1 = self._git("rev-parse", "HEAD")
        self._git("checkout", "dev")

        def make_review(
            *,
            remote_sha: str | None = head_1,
            source_base: str | None = base_1,
            source_head: str | None = head_1,
            merged: bool = False,
            pre_review_at: str | None = None,
            pre_review_stale: bool = False,
        ) -> dict[str, Any]:
            sub: dict[str, Any] = {
                "pr_number": 2259,
                "branch": branch,
                "base_branch": "dev",
                "verified_at": "2027-01-02T00:50:00Z",
                "source_authors": ["Claude"],
                "submitted_by": "Claude",
            }
            if remote_sha is not None:
                sub["remote_sha"] = remote_sha
            if source_base is not None:
                sub["source_base"] = source_base
            if source_head is not None:
                sub["source_head"] = source_head
            if merged:
                sub["merged_at"] = "2027-01-02T00:55:00Z"
                sub["merge_commit"] = merge_commit_1
            task: dict[str, Any] = {
                "id": task_id,
                "status": "review",
                "owner": "Claude",
                "reviewer": "Codex",
                "depends_on": [],
                "branch": branch,
                "next": "Ready for review",
                "review_submission": sub,
            }
            if pre_review_at is not None:
                binding = runtime.pre_review_binding(task)
                if binding is not None and pre_review_stale:
                    binding = {**binding, "remote_sha": "f" * 40}
                task["pre_review"] = {"binding": binding, "at": pre_review_at, "message": "pre-review"}
            return task

        launched: list[str] = []
        current_head = [head_1]

        def fake_start(cfg, st, _prov, request, *, queue_event_id, **_kw):
            key = next(
                (str(e.get("event_key") or "") for e in self.read_events() if e.get("event_id") == queue_event_id),
                "",
            )
            launched.append(key)
            run_id = f"run-rev-{len(launched)}"
            now_iso = common.utc_now()
            st.setdefault("workers", {})[run_id] = {
                "run_id": run_id,
                "task_id": request.task_id,
                "agent_id": "codex_slot_1",
                "logical_agent_id": "codex",
                "queue_event_id": queue_event_id,
                "status": "running",
                "started_at": now_iso,
                "created_at": now_iso,
            }
            qrec = runtime_state.queue_event_record(st, queue_event_id)
            qrec["status"] = "started"
            qrec["run_id"] = run_id
            qrec["lease_owner"] = run_id
            return True, "started", {"status": "started", "run_id": run_id}

        def finish_active_runs(st: dict[str, Any]) -> None:
            for w in st.get("workers", {}).values():
                if w.get("status") == "running":
                    w["status"] = "completed"
                    q_id = w.get("queue_event_id")
                    if q_id and q_id in st.get("queue", {}).get("events", {}):
                        st["queue"]["events"][q_id]["status"] = "completed"

        def reset_queue_env(task: dict[str, Any]) -> dict[str, Any]:
            launched.clear()
            self.event_queue_path.write_text("", encoding="utf-8")
            self.state_path.unlink(missing_ok=True)
            self.write_board({
                "project": "Synthetic", "sprint": "Synthetic", "objective": "Review queue test",
                "updated_at": "2026-12-27T00:00:00Z", "tasks": [task], "agents": [], "handoffs": [], "blockers": [],
            })
            runtime.clear_ai_status_caches()
            st = runtime_state.default_state()
            runtime_state.save_runtime_state(self.config, st)
            return runtime_state.load_runtime_state(self.config)

        with (
            mock.patch.object(dispatch_engine, "task_reality_reconcile_is_due", return_value=False),
            mock.patch.object(supervisor, "resolve_task_progress_head", side_effect=lambda _tid: current_head[0]),
            mock.patch.object(runtime, "resolve_task_sha", side_effect=lambda _tid, **_kw: current_head[0]),
            mock.patch.object(runtime, "task_pr_ci_status", return_value=("OPEN", "success")),
            mock.patch.object(supervisor, "prepare_worker_workspace", return_value=(True, "ok")),
            mock.patch.object(supervisor, "start_worker_for_request", side_effect=fake_start),
        ):
            # 1. Same version (open branch and deleted branch): single launch across two rounds + restart.
            for label, bhead, is_merged in (("open_branch", head_1, False), ("deleted_branch", None, True)):
                with self.subTest(case="same_version", mode=label):
                    current_head[0] = bhead
                    st = reset_queue_env(make_review(merged=is_merged))
                    supervisor.dispatch_ready_tasks(self.config, st, provider_report=self.PROVIDER_REPORT)
                    worker_lifecycle.process_queue(self.config, st, provider_report=self.PROVIDER_REPORT)
                    runtime_state.save_runtime_state(self.config, st)
                    st = runtime_state.load_runtime_state(self.config)
                    supervisor.dispatch_ready_tasks(self.config, st, provider_report=self.PROVIDER_REPORT)
                    worker_lifecycle.process_queue(self.config, st, provider_report=self.PROVIDER_REPORT)
                    self.assertEqual(len(self.read_events()), 1)
                    self.assertEqual(len(launched), 1)

            # 2. Base-only, head, and pre-review generation switches retire old pending event and launch new gen once.
            for label, gen1, gen2, h1, h2 in (
                ("base_only_switch", make_review(source_base=base_1), make_review(source_base=base_2), head_1, head_1),
                ("head_switch", make_review(remote_sha=head_1, source_head=head_1), make_review(remote_sha=head_2, source_head=head_2), head_1, head_2),
                ("pre_review_switch", make_review(pre_review_at=None), make_review(pre_review_at=ts_1), head_1, head_1),
                ("pre_review_bump", make_review(pre_review_at=ts_1), make_review(pre_review_at=ts_2), head_1, head_1),
            ):
                with self.subTest(case=label):
                    current_head[0] = h1
                    st = reset_queue_env(gen1)
                    supervisor.dispatch_ready_tasks(self.config, st, provider_report=self.PROVIDER_REPORT)
                    self.assertEqual(len(self.read_events()), 1)
                    ev1 = self.read_events()[0]
                    # Switch board to gen2 while gen1 is still pending in real event-queue.jsonl.
                    current_head[0] = h2
                    board = self.read_board()
                    board["tasks"] = [gen2]
                    self.write_board(board)
                    runtime.clear_ai_status_caches()
                    worker_lifecycle.process_queue(self.config, st, provider_report=self.PROVIDER_REPORT)
                    self.assertEqual(st["queue"]["events"][ev1["event_id"]]["status"], "completed")
                    self.assertEqual(st["queue"]["events"][ev1["event_id"]]["skip_reason"], "stale_dispatch_event")
                    self.assertEqual(launched, [])
                    # Restart from disk, then dispatch & process gen2 -> launched once.
                    runtime_state.save_runtime_state(self.config, st)
                    st = runtime_state.load_runtime_state(self.config)
                    supervisor.dispatch_ready_tasks(self.config, st, provider_report=self.PROVIDER_REPORT)
                    worker_lifecycle.process_queue(self.config, st, provider_report=self.PROVIDER_REPORT)
                    events_after = self.read_events()
                    self.assertEqual(len(events_after), 2)
                    self.assertNotEqual(ev1["event_key"], events_after[1]["event_key"])
                    self.assertEqual(launched, [events_after[1]["event_key"]])
                    # Extra round after launch does not re-dispatch gen2.
                    supervisor.dispatch_ready_tasks(self.config, st, provider_report=self.PROVIDER_REPORT)
                    worker_lifecycle.process_queue(self.config, st, provider_report=self.PROVIDER_REPORT)
                    self.assertEqual(len(self.read_events()), 2)
                    self.assertEqual(len(launched), 1)
                    finish_active_runs(st)

            # 3. Missing source field is rejected by real process_queue and never launches.
            with self.subTest(case="missing_source_rejected_by_queue"):
                current_head[0] = head_1
                bad_task = make_review(source_base=None)
                st = reset_queue_env(bad_task)
                bad_evt = dispatch_engine.build_dispatch_event(
                    bad_task, "Codex", dispatch_policy.REASON_REVIEW_READY, {task_id: bad_task}
                )
                self.assertTrue(dispatch_engine.queue_dispatch_event_safely(self.config, bad_evt))
                ev = self.read_events()[0]
                worker_lifecycle.process_queue(self.config, st, provider_report=self.PROVIDER_REPORT)
                self.assertEqual(st["queue"]["events"][ev["event_id"]]["status"], "completed")
                self.assertEqual(st["queue"]["events"][ev["event_id"]]["skip_reason"], "stale_dispatch_event")
                self.assertEqual(launched, [])

            # 4. live_task reload discovering same-key pending event at dispatch_engine.py:6177-6180.
            with self.subTest(case="live_task_reload_same_key_pending"):
                current_head[0] = head_1
                gen1 = make_review(source_base=base_1)
                gen2 = make_review(source_base=base_2)
                st = reset_queue_env(gen1)
                evt_gen2 = dispatch_engine.build_dispatch_event(
                    gen2, "Codex", dispatch_policy.REASON_REVIEW_READY, {task_id: gen2}
                )
                self.assertTrue(dispatch_engine.queue_dispatch_event_safely(self.config, evt_gen2))
                real_idx = supervisor.outstanding_delivery_indexes
                real_can_take = supervisor.agent_can_take_task
                mutated = [False]

                def idx_with_stale_task_set(cfg, state_obj):
                    agents, _task_agents, keys = real_idx(cfg, state_obj)
                    self.assertIn(evt_gen2["key"], keys)
                    return agents, set(), keys

                def flip_live_task_to_gen2(cfg, target_agent, live_task, **kw):
                    ok = real_can_take(cfg, target_agent, live_task, **kw)
                    if not mutated[0] and live_task.get("id") == task_id:
                        mutated[0] = True
                        live_task["review_submission"]["source_base"] = base_2
                        status_obj = dispatch_engine.load_status(cfg)
                        for t in status_obj["tasks"]:
                            if t.get("id") == task_id:
                                t["review_submission"]["source_base"] = base_2
                        dispatch_engine.commit_canonical_task_transition(cfg, status_obj)
                    return ok

                with (
                    mock.patch.object(supervisor, "outstanding_delivery_indexes", side_effect=idx_with_stale_task_set),
                    mock.patch.object(supervisor, "agent_can_take_task", side_effect=flip_live_task_to_gen2),
                ):
                    supervisor.dispatch_ready_tasks(self.config, st, provider_report=self.PROVIDER_REPORT)
                self.assertTrue(mutated[0])
                self.assertEqual(len(self.read_events()), 1)
                self.assertEqual(self.read_events()[0]["event_key"], evt_gen2["key"])
                self.assertEqual(launched, [])

        self._cleanup_active_workers(timeout=5.0)
        self._assert_no_checkout_leakage()


if __name__ == "__main__":
    unittest.main()
