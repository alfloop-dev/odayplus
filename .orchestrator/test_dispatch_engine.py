from __future__ import annotations

import contextlib
import copy
import functools
import json
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from collections.abc import Mapping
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
            self.activity_reads.append(query)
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

        # What GitHub's record of branch updates answers; "complete" is the truth.
        self.activity = "complete"
        self.activity_reads: list[dict[str, list[str]]] = []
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
            f'exec "{sys.executable}" "{ai_status_py}" "$@"\n',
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

        def _fake_pr_record(pr_number: int, repository: str) -> dict[str, Any] | None:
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
        warning = self._exact_missing_branch_warning(task_id)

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
            with (
                mock.patch.object(supervisor, "commit_canonical_task_transition") as commit,
                mock.patch.object(dispatch_engine, "commit_canonical_task_transition", commit),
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

        # The branch list is older than the push; the second read decides.
        board = self.read_board()
        blocker = {"task_id": task_id, "status": "open", "owner": "Codex", "waiting_for": "Human/Ops", "message": "x"}
        for name, reread, before, blockers, after, *status in (
            ("lookup failed", None, note, [], note),
            ("lookup failed, blocked card", None, note, [blocker], note, "blocked"),
            ("confirmed present, blocked card", {branch}, note, [blocker], note, "blocked"),
            ("confirmed absent, blocked card", set(), note, [blocker], warning, "blocked"),
            ("lookup failed, open blocker", None, note, [blocker], note),
            ("lookup failed, old warning", None, warning, [], warning),
            ("confirmed present", {branch}, note, [], note),
            ("confirmed present, old warning", {branch}, warning, [], None),
            ("confirmed present, old warning, open blocker", {branch}, warning, [blocker], warning),
            ("confirmed absent", set(), note, [], warning),
        ):
            with self.subTest(name):
                case_state = copy.deepcopy(untouched)
                case_board = copy.deepcopy(board)
                record = next(t for t in case_board["tasks"] if t["id"] == task_id)
                record.update(next=before, status=status[0] if status else "in_progress")
                case_board["blockers"] = blockers
                self.write_board(case_board)
                with mock.patch.object(
                    dispatch_engine, "_remote_branch_names", side_effect=[stale_heads, reread]
                ) as reads:
                    self._reality_round(case_state)
                self.assertEqual(reads.call_count, 2)
                self.assertEqual(self.task_record(task_id).get("next"), after)
                self.assertEqual(self.read_board()["blockers"], blockers)
                self.assertEqual(
                    "remote_branch_observed_at" in case_state["worker_worktrees"]["leases"][task_id],
                    reread == {branch},
                )
        self._terminate_tracked_worker(ctx["pid"], ctx["child_pid"], timeout=5.0)
        self._assert_no_checkout_leakage()

    def test_a_first_execution_must_still_hold_when_its_excuse_is_used(self) -> None:
        note = "Working towards the first push"
        ctx = self.launch_first_dispatch_before_first_push("T-DURING", progress_note=note)
        task_id, branch, run_id, event_id = (ctx[key] for key in ("task_id", "branch", "run_id", "event_id"))
        warning = self._exact_missing_branch_warning(task_id)
        board_text = self.status_path.read_text(encoding="utf-8")
        real_lists, real_gh = dispatch_engine._remote_branch_names, github_bus.run_gh_process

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

        def poll(at: str, change, *, activity: str = "complete", failing_list: int = 0) -> tuple[str, list[str], bool]:
            """One poll in which ``change`` happens right before the named remote read."""
            state = copy.deepcopy(ctx["state"])
            self.status_path.write_text(board_text, encoding="utf-8")
            self.activity = activity
            reads: list[str] = []

            def before(kind: str) -> str:
                reads.append(f"{kind} {sum(name.startswith(kind) for name in reads) + 1}")
                if reads[-1] == at:
                    change(state)
                return reads[-1]

            def lists(*args):
                return None if before("list") == f"list {failing_list}" else real_lists(*args)

            def gh(args, **kwargs):
                before("history")
                return real_gh(args, **kwargs)

            with (
                mock.patch.object(dispatch_engine, "_remote_branch_names", side_effect=lists),
                mock.patch.object(github_bus, "run_gh_process", side_effect=gh),
            ):
                self._reality_round(state)
            observed = "remote_branch_observed_at" in state["worker_worktrees"]["leases"][task_id]
            # Back to a branch nobody ever pushed.
            self._git("checkout", branch, cwd=ctx["worktree_path"])
            if branch in self._remote_heads():
                self._git("push", "origin", f":refs/heads/{branch}")
            self._git("update-ref", "-d", f"refs/remotes/origin/{branch}")
            self.origin_activity_path.unlink(missing_ok=True)
            return self.task_record(task_id)["next"], reads, observed

        calm = ["list 1", "list 2", "history 1", "history 2"]
        settled = [*calm, "list 3"]
        self.assertEqual(poll("never", nothing), (note, calm, False))
        past = "2020-01-01T00:00:00Z"
        for name, change in (
            ("run lease expired", run_field(lease_expires_at=past)),
            ("queue lease expired", record_field(lease_expires_at=past)),
            ("process exited", run_field(pid=None)),
            ("event moved to another run", record_field(run_id="run-other", lease_owner="run-other")),
            ("a second run holds the event", second_holder),
            ("the worktree was leased anew", new_lease),
            ("the checkout left the branch", leave_branch),
        ):
            for at in ("list 2", "history 1", "history 2") if name == "process exited" else ("history 2",):
                with self.subTest(name, during=at):
                    self.assertEqual(poll(at, change), (warning, settled, False))
        # Pushed and deleted at any moment before the record's last answer: it
        # was published, it is gone, and the lease remembers that.
        for at in ("list 2", "history 1", "history 2"):
            with self.subTest("pushed and deleted", during=at):
                self.assertEqual(poll(at, push_and_delete), (warning, settled, True))
        with self.subTest("pushed and deleted, history unreadable"):
            self.assertEqual(poll("history 1", push_and_delete, activity="unreadable"), (warning, settled, False))
        # Pushed and still there is never called missing, whatever the record says.
        self.assertEqual(poll("list 2", push), (note, ["list 1", "list 2"], True))
        for at in ("history 1", "history 2", "list 3"):
            with self.subTest("pushed", during=at):
                activity = "unreadable" if at == "list 3" else "complete"
                self.assertEqual(poll(at, push, activity=activity), (note, settled, True))
        with self.subTest("no list after an unproven history"):
            self.assertEqual(
                poll("never", nothing, activity="unreadable", failing_list=3), (note, settled, False)
            )
        with self.subTest("no second list"):
            self.assertEqual(poll("never", nothing, failing_list=2), (note, ["list 1", "list 2"], False))

        # The same with nothing simulated: leases that run out, and a process that
        # exits, while the remote is being read.
        with self.subTest("leases ran out for real"):
            def let_it_expire(state) -> None:
                soon = datetime.now(UTC).replace(microsecond=0) + timedelta(seconds=1)
                run_field(lease_expires_at=common.isoformat_utc(soon))(state)
                time.sleep(max(0.0, (soon - datetime.now(UTC)).total_seconds()) + 0.1)

            self.assertEqual(poll("history 1", let_it_expire), (warning, settled, False))
        with self.subTest("process exited for real"):
            self.assertEqual(
                poll(
                    "history 2",
                    lambda _state: self._terminate_tracked_worker(ctx["pid"], ctx["child_pid"], timeout=5.0),
                ),
                (warning, settled, False),
            )
        self._assert_no_checkout_leakage()

    def test_remote_reads_share_one_deadline_however_many_first_executions_are_live(self) -> None:
        # Every real `git ls-remote` of this process and its children goes through
        # this wrapper, whichever helper starts it.
        calls, hang_from = self.tmp_path / "ls-remote.log", self.tmp_path / "hang-from"
        wrapper = self.bin_dir / "git"
        real_git = shutil.which("git")
        wrapper.write_text(
            "#!/bin/sh\n"
            'case " $* " in *" ls-remote "*)\n'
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
        # The shared budget now covers initial local proofs as well as remote reads;
        # hung remotes still sleep 120s (10x the budget).
        budget = 12.0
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
            for name, git_hangs_from, gh_hangs, lists, history, kept in (
                ("answering", None, False, 3, count + 2, True),
                ("second list hangs", 2, False, 2, 0, True),
                ("history hangs", None, True, 3, None, False),
                ("history and last list hang", 3, True, 3, None, True),
            ):
                with (
                    self.subTest(name, live=count),
                    mock.patch.object(dispatch_engine, "TASK_REALITY_RECHECK_BUDGET_SECONDS", budget),
                ):
                    seed_board_with_dead_cards()
                    supervisor.runtime_ai_status.clear_ai_status_caches()
                    reconcile(git_hangs_from, gh_hangs, self.config, supervisor.load_status(self.config), state)
                    self.assertEqual(measured["lists"], lists)
                    if history is not None:
                        self.assertEqual(measured["history"], history)
                    else:
                        # A hung read spends the shared part; the rest are not started.
                        self.assertLessEqual(measured["history"], 2)
                    for card in live:
                        expected = progress[card] if kept else self._exact_missing_branch_warning(card)
                        self.assertEqual(self.task_record(card)["next"], expected)
                    slowest[count, name] = measured["seconds"]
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
        print("reconcile seconds:", {f"{count} live, {name}": round(value, 1) for (count, name), value in slowest.items()})
        for (count, name), seconds in slowest.items():
            with self.subTest("bounded", live=count, remote=name):
                # The budget, and the local reads of a loaded host on top of it.
                self.assertLess(seconds, budget + max(6.0, 4 * slowest[count, "answering"]))

        # A whole tick with three live executions: the remote hangs from the second
        # list on, and the tick still starts new work and stamps its heartbeat.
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
                dispatch_engine, "reconcile_task_reality", side_effect=functools.partial(reconcile, 2, False)
            ) as slow,
        ):
            after, _capture, _reconciled = self._run_supervisor_boot_cycle()
        self.assertEqual(slow.call_count, 1)
        self.assertEqual((measured["lists"], measured["history"]), (2, 0))
        for card in live:
            self.assertEqual(self.task_record(card)["next"], progress[card])
        for card in dead:
            self.assertEqual(self.task_record(card)["next"], "Assignment created")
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

    def test_two_card_interleaving_preserves_positive_evidence_and_rejects_post_history_push_delete(self) -> None:
        note = "Card A working towards first push"
        ctx_a = self.launch_first_dispatch_before_first_push("T-A", progress_note=note)
        task_a, branch_a, state = ctx_a["task_id"], ctx_a["branch"], ctx_a["state"]
        warning_a = self._exact_missing_branch_warning(task_a)
        # Card B has no live run and triggers List 3 after History 1.
        task_b = "T-B"
        self._seed_tasks(self._make_task(task_b, status="in_progress", branch=f"task/{task_b}"))
        warning_b = self._exact_missing_branch_warning(task_b)
        board_text = self.status_path.read_text(encoding="utf-8")
        real_lists = dispatch_engine._remote_branch_names

        def reset_card_a_origin() -> None:
            if branch_a in self._remote_heads():
                self._git("push", "origin", f":refs/heads/{branch_a}")
            self._git("update-ref", "-d", f"refs/remotes/origin/{branch_a}")
            self.origin_activity_path.unlink(missing_ok=True)

        # Control: A stays unpublished while B triggers List 3 -> A keeps note, B gets warning.
        st_ctrl = copy.deepcopy(state)
        self.activity = "complete"
        self._reality_round(st_ctrl)
        self.assertEqual(self.task_record(task_a)["next"], note)
        self.assertEqual(self.task_record(task_b)["next"], warning_b)

        # Path 1a: After History 1 clears A and before List 3 runs, A pushes without -u
        # (creating refs/remotes/origin/<branch_a>), and an independent clone deletes the
        # remote branch while A's stale tracking ref remains intact.
        clone_b = self.tmp_path / "interleave-clone-b"
        self._git("clone", self.origin_path, clone_b, cwd=self.tmp_path)
        for post_activity in ("complete", "unreadable", "empty", "too recent"):
            with self.subTest(path="1a", post_activity=post_activity):
                self.status_path.write_text(board_text, encoding="utf-8")
                reset_card_a_origin()
                self.activity = "complete"
                st = copy.deepcopy(state)
                list_calls = [0]

                def lists_1a(*args, list_calls=list_calls, post_activity=post_activity):
                    list_calls[0] += 1
                    if list_calls[0] == 3:
                        self._git("push", "origin", f"HEAD:refs/heads/{branch_a}", cwd=ctx_a["worktree_path"])
                        self._git("push", "origin", f":refs/heads/{branch_a}", cwd=clone_b)
                        self.activity = post_activity
                    return real_lists(*args)

                with mock.patch.object(dispatch_engine, "_remote_branch_names", side_effect=lists_1a):
                    self._reality_round(st)
                self.assertEqual(list_calls[0], 3)
                self.assertTrue(
                    self._git(
                        "for-each-ref",
                        "--format=%(refname)",
                        f"refs/remotes/origin/{branch_a}",
                        cwd=ctx_a["worktree_path"],
                    )
                    == f"refs/remotes/origin/{branch_a}"
                )
                self.assertEqual(self.task_record(task_a)["next"], warning_a)
                self.assertEqual(self.task_record(task_b)["next"], warning_b)
                self.assertEqual(
                    "remote_branch_observed_at" in st["worker_worktrees"]["leases"][task_a],
                    post_activity == "complete",
                )

        # Path 1b: A is visible in List 2, while B is a second live first execution whose
        # unreadable history triggers List 3. Whether List 3 deletes A or times out, A's
        # positive observation from List 2 must still be persisted.
        reset_card_a_origin()
        self.status_path.write_text(board_text, encoding="utf-8")
        # Replace T-B with a live first execution so History 1 runs for T-B and triggers List 3.
        self.activity = "complete"
        board_no_b = self.read_board()
        board_no_b["tasks"] = [t for t in board_no_b["tasks"] if t["id"] != task_b]
        self.write_board(board_no_b)
        ctx_b = self.launch_first_dispatch_before_first_push("T-B-LIVE", progress_note="B working", state=copy.deepcopy(state))
        self.assertEqual(self.task_record(task_a)["next"], note)
        board_ab_text = self.status_path.read_text(encoding="utf-8")
        for list3_result, keep_note_a, open_blocker in (
            ({"dev"}, False, False),
            (None, True, True),
        ):
            with self.subTest(path="1b", list3_result=list3_result, open_blocker=open_blocker):
                self.status_path.write_text(board_ab_text, encoding="utf-8")
                reset_card_a_origin()
                self.activity = "unreadable"
                if open_blocker:
                    board = self.read_board()
                    board["blockers"] = [
                        {"task_id": task_a, "status": "open", "owner": "Codex", "waiting_for": "Human/Ops", "message": "keep"}
                    ]
                    self.write_board(board)
                expected_blockers = self.read_board()["blockers"]
                st = copy.deepcopy(ctx_b["state"])
                list_calls = [0]

                def lists_1b(*args, list_calls=list_calls, list3_result=list3_result):
                    list_calls[0] += 1
                    if list_calls[0] == 2:
                        return {branch_a, "dev"}
                    if list_calls[0] == 3:
                        return list3_result
                    return {"dev"}

                with mock.patch.object(dispatch_engine, "_remote_branch_names", side_effect=lists_1b):
                    self._reality_round(st)
                self.assertEqual(list_calls[0], 3)
                self.assertIn("remote_branch_observed_at", st["worker_worktrees"]["leases"][task_a])
                self.assertEqual(self.task_record(task_a)["next"], note if keep_note_a else warning_a)
                self.assertEqual(self.read_board()["blockers"], expected_blockers)

        self._terminate_tracked_worker(ctx_b["pid"], ctx_b["child_pid"], timeout=5.0)
        self._terminate_tracked_worker(ctx_a["pid"], ctx_a["child_pid"], timeout=5.0)
        self._assert_no_checkout_leakage()

    def test_failure_during_final_local_tracking_or_upstream_check_denies_exemption(self) -> None:
        note = "Working towards first push"
        ctx = self.launch_first_dispatch_before_first_push("T-FINAL-LOCAL", progress_note=note)
        task_id, branch, run_id, event_id = (ctx[key] for key in ("task_id", "branch", "run_id", "event_id"))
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
        self.assertGreaterEqual(clean_counts["config"], 3)
        self.assertEqual(clean_counts["for-each-ref"], clean_counts["config"])
        final_index = clean_counts["config"]

        for label, target_cmd, mutate in (
            ("worker lease expires during final upstream read", "config", lambda st: (
                (lambda soon: (
                    st["workers"][run_id].update(lease_expires_at=common.isoformat_utc(soon)),
                    time.sleep(max(0.0, (soon - datetime.now(UTC)).total_seconds()) + 0.1),
                ))(datetime.now(UTC).replace(microsecond=0) + timedelta(seconds=1))
            )),
            ("queue lease expires during final upstream read", "config", lambda st: (
                (lambda soon: (
                    st["queue"]["events"][event_id].update(lease_expires_at=common.isoformat_utc(soon)),
                    time.sleep(max(0.0, (soon - datetime.now(UTC)).total_seconds()) + 0.1),
                ))(datetime.now(UTC).replace(microsecond=0) + timedelta(seconds=1))
            )),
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

    def test_final_local_push_before_tracking_or_upstream_check_preserves_progress(self) -> None:
        note = "Working towards final push"
        ctx_a = self.launch_first_dispatch_before_first_push("T-FINAL-PUSH-A", progress_note=note)
        task_a, branch_a, wt_a = ctx_a["task_id"], ctx_a["branch"], ctx_a["worktree_path"]
        warning_a = self._exact_missing_branch_warning(task_a)
        board_a_only = self.status_path.read_text(encoding="utf-8")
        real_git_output = worker_workspace._git_output
        real_lists = dispatch_engine._remote_branch_names

        def reset_branch_a() -> None:
            if branch_a in self._remote_heads():
                self._git("push", "origin", f":refs/heads/{branch_a}")
            self._git("update-ref", "-d", f"refs/remotes/origin/{branch_a}")
            if self.origin_activity_path.exists():
                kept = [
                    line for line in self.origin_activity_path.read_text(encoding="utf-8").splitlines()
                    if f"refs/heads/{branch_a}" not in line
                ]
                self.origin_activity_path.write_text(
                    ("\n".join(kept) + "\n") if kept else "", encoding="utf-8"
                )
            subprocess.run(
                ["git", "-C", str(wt_a), "config", "--unset-all", f"branch.{branch_a}.merge"],
                env=self._isolated_git_env(),
                capture_output=True,
                check=False,
            )
            subprocess.run(
                ["git", "-C", str(wt_a), "config", "--unset-all", f"branch.{branch_a}.remote"],
                env=self._isolated_git_env(),
                capture_output=True,
                check=False,
            )

        def push_branch_a(set_upstream: bool) -> None:
            args = ["push"]
            if set_upstream:
                args.append("-u")
            args.extend(["origin", f"HEAD:refs/heads/{branch_a}"])
            self._git(*args, cwd=wt_a)

        def run_case(
            *,
            state_template: dict[str, Any],
            board_text: str,
            expected_lists: int,
            target_cmd: str,
            set_upstream: bool,
            initial_next: str,
            clear_warning_on_next_poll: bool = False,
            trigger_list3: bool = False,
            task_b: str | None = None,
        ) -> None:
            reset_branch_a()
            self.status_path.write_text(board_text, encoding="utf-8")
            board = self.read_board()
            next(t for t in board["tasks"] if t["id"] == task_a)["next"] = initial_next
            self.write_board(board)
            st = copy.deepcopy(state_template)
            list_calls = [0]
            seen_final = [0]

            # Count calls for card A on a clean run first.
            clean_st = copy.deepcopy(state_template)
            clean_counts = {"for-each-ref": 0, "config": 0}
            clean_lists = [0]

            def count_lists(*args: Any) -> set[str] | None:
                clean_lists[0] += 1
                if trigger_list3 and clean_lists[0] == 3:
                    return real_lists(*args)
                return real_lists(*args)

            def count_git(path: Path, *args: str, **kwargs: Any) -> tuple[int, str]:
                if args[:1] == ("for-each-ref",) and args[-1] == f"refs/remotes/origin/{branch_a}":
                    clean_counts["for-each-ref"] += 1
                elif args[:1] == ("config",) and args[-1] == f"branch.{branch_a}.merge":
                    clean_counts["config"] += 1
                return real_git_output(path, *args, **kwargs)

            orig_run_gh = github_bus.run_gh_process

            def gh_selective(gh_args: list[str], **kwargs: Any) -> Any:
                if task_b and task_b in " ".join(gh_args):
                    return subprocess.CompletedProcess(["gh"], 1, "", "boom")
                return orig_run_gh(gh_args, **kwargs)

            with (
                mock.patch.object(dispatch_engine, "_remote_branch_names", side_effect=count_lists),
                mock.patch.object(supervisor, "_git_output", side_effect=count_git) as patched,
                mock.patch.object(worker_workspace, "_git_output", patched),
            ):
                if trigger_list3:
                    with mock.patch.object(github_bus, "run_gh_process", side_effect=gh_selective):
                        self._reality_round(clean_st)
                else:
                    self._reality_round(clean_st)
            target_final_index = clean_counts[target_cmd]
            self.assertGreaterEqual(target_final_index, 3)
            self.assertEqual(clean_lists[0], expected_lists)

            # Reset board before the real push-race run.
            reset_branch_a()
            self.status_path.write_text(board_text, encoding="utf-8")
            board = self.read_board()
            next(t for t in board["tasks"] if t["id"] == task_a)["next"] = initial_next
            self.write_board(board)

            def race_lists(*args: Any) -> set[str] | None:
                list_calls[0] += 1
                return real_lists(*args)

            def race_git(path: Path, *args: str, **kwargs: Any) -> tuple[int, str]:
                match = (
                    target_cmd == "for-each-ref"
                    and args[:1] == ("for-each-ref",)
                    and args[-1] == f"refs/remotes/origin/{branch_a}"
                ) or (
                    target_cmd == "config"
                    and args[:1] == ("config",)
                    and args[-1] == f"branch.{branch_a}.merge"
                )
                if match:
                    seen_final[0] += 1
                    if seen_final[0] == target_final_index:
                        push_branch_a(set_upstream)
                return real_git_output(path, *args, **kwargs)

            with (
                mock.patch.object(dispatch_engine, "_remote_branch_names", side_effect=race_lists),
                mock.patch.object(supervisor, "_git_output", side_effect=race_git) as patched,
                mock.patch.object(worker_workspace, "_git_output", patched),
            ):
                if trigger_list3:
                    with mock.patch.object(github_bus, "run_gh_process", side_effect=gh_selective):
                        self._reality_round(st)
                else:
                    self._reality_round(st)

            self.assertEqual(list_calls[0], expected_lists)
            self.assertEqual(seen_final[0], target_final_index)
            self.assertIn(branch_a, self._remote_heads())
            # During the race round, native next must NOT be overwritten, and an existing
            # missing-branch warning must NOT be cleared while branch_exists is unknown.
            self.assertEqual(self.task_record(task_a)["next"], initial_next)

            # Subsequent poll observes the pushed branch on origin, records observation,
            # keeps native progress, and clears an existing exact missing-branch warning.
            self._reality_round(st)
            self.assertIn(
                runtime_state.REMOTE_BRANCH_OBSERVED_FIELD,
                st["worker_worktrees"]["leases"][task_a],
            )
            if clear_warning_on_next_poll:
                self.assertIsNone(self.task_record(task_a).get("next"))
            else:
                self.assertEqual(self.task_record(task_a)["next"], note)

        # Single-card (no List 3): both tracking-only and -u pushes before final for-each-ref / config.
        for target_cmd in ("for-each-ref", "config"):
            for set_upstream in (False, True):
                with self.subTest(cards=1, target_cmd=target_cmd, set_upstream=set_upstream, mode="note"):
                    run_case(
                        state_template=ctx_a["state"],
                        board_text=board_a_only,
                        expected_lists=2,
                        target_cmd=target_cmd,
                        set_upstream=set_upstream,
                        initial_next=note,
                    )
        with self.subTest(cards=1, target_cmd="for-each-ref", set_upstream=False, mode="existing_warning"):
            run_case(
                state_template=ctx_a["state"],
                board_text=board_a_only,
                expected_lists=2,
                target_cmd="for-each-ref",
                set_upstream=False,
                initial_next=warning_a,
                clear_warning_on_next_poll=True,
            )

        # Two-card (with List 3 triggered by card B's unreadable history).
        reset_branch_a()
        self.status_path.write_text(board_a_only, encoding="utf-8")
        ctx_b = self.launch_first_dispatch_before_first_push(
            "T-FINAL-PUSH-B", progress_note="B working", state=copy.deepcopy(ctx_a["state"])
        )
        board_ab = self.status_path.read_text(encoding="utf-8")
        for target_cmd in ("for-each-ref", "config"):
            for set_upstream in (False, True):
                with self.subTest(cards=2, target_cmd=target_cmd, set_upstream=set_upstream, mode="note"):
                    run_case(
                        state_template=ctx_b["state"],
                        board_text=board_ab,
                        expected_lists=3,
                        target_cmd=target_cmd,
                        set_upstream=set_upstream,
                        initial_next=note,
                        trigger_list3=True,
                        task_b=ctx_b["task_id"],
                    )

        reset_branch_a()
        self._terminate_tracked_worker(ctx_b["pid"], ctx_b["child_pid"], timeout=5.0)
        self._terminate_tracked_worker(ctx_a["pid"], ctx_a["child_pid"], timeout=5.0)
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

        # Direction A (A visible in List 1, B triggers List 2 / List 3, A deleted before update):
        # - With existing warning on A: warning MUST stay (not cleared from stale List 1),
        #   and remote_branch_observed_at MUST still be persisted on A's lease.
        # - With native note on A: missing-branch warning MUST be written,
        #   and remote_branch_observed_at MUST still be persisted on A's lease.
        for list_count, trigger_list3 in ((2, False), (3, True)):
            for initial_a, expected_a in ((warning_a, warning_a), (note_a, warning_a)):
                with self.subTest(direction="A_deleted", lists=list_count, initial_a=initial_a):
                    self.status_path.write_text(base_board, encoding="utf-8")
                    board = self.read_board()
                    next(t for t in board["tasks"] if t["id"] == task_a)["next"] = initial_a
                    self.write_board(board)
                    st = copy.deepcopy(ctx_b["state"])
                    self.activity = "unreadable" if trigger_list3 else "complete"
                    if list_count == 2:
                        seq: list[set[str] | None] = [{branch_a, "dev"}, {"dev"}]
                    else:
                        seq = [{branch_a, "dev"}, {branch_a, "dev"}, {"dev"}]
                    with mock.patch.object(dispatch_engine, "_remote_branch_names", side_effect=seq) as mocked:
                        self._reality_round(st)
                    self.assertEqual(mocked.call_count, list_count)
                    self.assertEqual(self.task_record(task_a)["next"], expected_a)
                    self.assertIn(
                        runtime_state.REMOTE_BRANCH_OBSERVED_FIELD,
                        st["worker_worktrees"]["leases"][task_a],
                    )
                    self.assertEqual(self.task_record(task_b)["next"], note_b if not trigger_list3 else self._exact_missing_branch_warning(task_b))

        # Direction B (review card R missing in List 1, B triggers List 2 / List 3, R appears in update):
        # review card R MUST NOT receive a missing-branch warning.
        for list_count, trigger_list3 in ((2, False), (3, True)):
            with self.subTest(direction="R_pushed", lists=list_count):
                self.status_path.write_text(base_board, encoding="utf-8")
                st = copy.deepcopy(ctx_b["state"])
                self.activity = "unreadable" if trigger_list3 else "complete"
                if list_count == 2:
                    seq = [{"dev"}, {review_branch, "dev"}]
                else:
                    seq = [{"dev"}, {"dev"}, {review_branch, "dev"}]
                with mock.patch.object(dispatch_engine, "_remote_branch_names", side_effect=seq) as mocked:
                    self._reality_round(st)
                self.assertEqual(mocked.call_count, list_count)
                self.assertNotEqual(self.task_record(review_id)["next"], review_warning)
                self.assertEqual(self.task_record(review_id)["next"], review_note)

        # Timeout subcase (A visible in List 1, B triggers List 2 returning None):
        # A's existing warning is NOT cleared, A's native note is NOT overwritten,
        # and remote_branch_observed_at IS still persisted on A's lease.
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
                self.assertEqual(self.task_record(task_a)["next"], initial_a)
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
        # At most 2 cards -> resolve_task_repository must NOT be re-called inside _inspect_initial_execution.
        self.assertLessEqual(resolve_spy.call_count, 2)
        self.assertEqual(queue_spy.call_count, 1)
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
            clock[0] = 150.0  # past budget
            return {ctx1["branch"], ctx2["branch"], "dev"}

        with (
            mock.patch.object(dispatch_engine, "TASK_REALITY_RECHECK_BUDGET_SECONDS", 5.0),
            mock.patch.object(time, "monotonic", side_effect=lambda: clock[0]),
            mock.patch.object(dispatch_engine, "_remote_branch_names", side_effect=lists_exhaust),
            mock.patch.object(worker_workspace, "git_metadata_source_refusal", side_effect=spy_meta),
        ):
            self._reality_round(st_scan)
        self.assertEqual(meta_calls[0], 0)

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
                self.assertEqual(
                    dispatch_engine._branches_ever_published(
                        self.REPO_SLUG, {ctx1["branch"]: datetime(2026, 12, 29, tzinfo=UTC)}, time.monotonic() + 5.0
                    ),
                    {ctx1["branch"]: None},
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

    def test_existing_worktree_for_branch_recomputes_remaining_timeout_per_git_call(self) -> None:
        branch = "task/ODP-DEADLINE-RECOMPUTE"
        wt_path = self.tmp_path / "deadline-wt"
        wt_path.mkdir()
        (wt_path / ".git").write_text("gitdir: /dev/null\n", encoding="utf-8")

        clock = [100.0]
        deadline = 105.0
        list_timeouts: list[float | None] = []
        git_output_timeouts: list[tuple[tuple[str, ...], float | None]] = []
        real_git_output = worker_workspace._git_output

        def fake_records(_repo_root: Path, **kwargs: Any) -> list[dict[str, str]]:
            list_timeouts.append(kwargs.get("timeout"))
            clock[0] = 106.0
            return [{"worktree": str(wt_path), "branch": f"refs/heads/{branch}"}]

        def spy_git_output(cwd: Path, *args: str, **kwargs: Any) -> tuple[int, str]:
            git_output_timeouts.append((args, kwargs.get("timeout")))
            return real_git_output(cwd, *args, **kwargs)

        with (
            mock.patch.object(time, "monotonic", side_effect=lambda: clock[0]),
            mock.patch.object(supervisor, "_git_worktree_records", side_effect=fake_records) as patched_records,
            mock.patch.object(worker_workspace, "_git_worktree_records", patched_records),
            mock.patch.object(supervisor, "_worktree_matches_repo_common_dir", return_value=True) as patched_match,
            mock.patch.object(worker_workspace, "_worktree_matches_repo_common_dir", patched_match),
            mock.patch.object(supervisor, "_git_output", side_effect=spy_git_output) as patched_git,
            mock.patch.object(worker_workspace, "_git_output", patched_git),
        ):
            found = worker_workspace._existing_worktree_for_branch(
                self.repo_root,
                branch,
                exclude_root=True,
                deadline=deadline,
                env=worker_workspace.NO_NETWORK_GIT_ENV,
            )

        self.assertIsNone(found)
        self.assertEqual(list_timeouts, [5.0])
        self.assertEqual(git_output_timeouts, [(("rev-parse", "--is-inside-work-tree"), -1.0)])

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
        self.assertIn(mock.call(78, self.REPO_SLUG), self._pr_record_stub.call_args_list)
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
        self.assertIn(mock.call(79, self.REPO_SLUG), self._pr_record_stub.call_args_list)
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
        self.assertIn(mock.call(77, self.REPO_SLUG), self._pr_record_stub.call_args_list)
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
        self.assertIn(mock.call(77, self.REPO_SLUG), self._pr_record_stub.call_args_list)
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

        # Sub-scenario 3C: active live worker — write a native progress note FIRST, then
        # break ONE credential at a time while the worker stays alive (event mismatch,
        # branch mismatch, expired lease) so an unconditional note-preservation shortcut
        # cannot pass these negative controls.
        self.write_board({**self.read_board(), "tasks": []})
        evt_drift_note = "Active event drift native progress before first push"
        evt_drift_ctx = self.launch_first_dispatch_before_first_push(
            "T-ACTIVE-EVENT-DRIFT",
            progress_note=evt_drift_note,
        )
        evt_drift_state = evt_drift_ctx["state"]
        evt_drift_id = evt_drift_ctx["task_id"]
        evt_drift_run_id = evt_drift_ctx["run_id"]
        evt_drift_event_id = evt_drift_ctx["event_id"]
        self.assertEqual(self.task_record(evt_drift_id)["next"], evt_drift_note)
        # Preserve real started event and worker.queue_event_id; corrupt ONLY lease binding.
        evt_drift_state["worker_worktrees"]["leases"][evt_drift_id]["last_queue_event_id"] = "evt-mismatched"
        self.assertEqual(
            evt_drift_state["workers"][evt_drift_run_id]["queue_event_id"], evt_drift_event_id
        )
        self.assertEqual(evt_drift_state["queue"]["events"][evt_drift_event_id]["status"], "started")
        evt_drift_state.pop("task_reality_reconciled_at", None)
        supervisor.dispatch_ready_tasks(
            self.config, evt_drift_state, provider_report=self.PROVIDER_REPORT
        )
        self.assertEqual(evt_drift_state["workers"][evt_drift_run_id]["status"], "running")
        self.assertEqual(
            evt_drift_state["workers"][evt_drift_run_id]["queue_event_id"], evt_drift_event_id
        )
        self.assertEqual(evt_drift_state["queue"]["events"][evt_drift_event_id]["status"], "started")
        self.assertTrue(supervisor.pid_is_alive(evt_drift_ctx["pid"]))
        self.assertTrue(supervisor.pid_is_alive(evt_drift_ctx["child_pid"]))
        self.assertEqual(
            self.task_record(evt_drift_id)["next"],
            self._exact_missing_branch_warning(evt_drift_id),
        )
        self.assertTrue(
            any(
                e["type"] == "task_reality_unresolved" and e.get("task_id") == evt_drift_id
                for e in self.read_logs()
            )
        )
        self.assertEqual(
            [e["event_id"] for e in self.read_events() if e.get("task_id") == evt_drift_id],
            [evt_drift_event_id],
        )
        self.assertNotIn(f"task/{evt_drift_id}", self._remote_heads())
        self.assertEqual(self.task_record(evt_drift_id)["branch"], f"task/{evt_drift_id}")
        self.assertEqual(self.task_record(evt_drift_id)["status"], "in_progress")
        self.assertFalse(task_reality.task_has_delivery_evidence(self.task_record(evt_drift_id)))
        self._terminate_tracked_worker(evt_drift_ctx["pid"], evt_drift_ctx["child_pid"], timeout=5.0)

        # Active worker — branch credential mismatch with native progress note written first.
        self.write_board({**self.read_board(), "tasks": []})
        branch_drift_note = "Active branch drift native progress before first push"
        branch_drift_ctx = self.launch_first_dispatch_before_first_push(
            "T-ACTIVE-BRANCH-DRIFT",
            progress_note=branch_drift_note,
        )
        branch_drift_state = branch_drift_ctx["state"]
        self.assertEqual(self.task_record("T-ACTIVE-BRANCH-DRIFT")["next"], branch_drift_note)
        self._git("checkout", "-B", "wrong-active-branch", cwd=branch_drift_ctx["worktree_path"])
        branch_drift_state.pop("task_reality_reconciled_at", None)
        supervisor.dispatch_ready_tasks(
            self.config, branch_drift_state, provider_report=self.PROVIDER_REPORT
        )
        self.assertEqual(branch_drift_state["workers"][branch_drift_ctx["run_id"]]["status"], "running")
        self.assertTrue(supervisor.pid_is_alive(branch_drift_ctx["pid"]))
        self.assertTrue(supervisor.pid_is_alive(branch_drift_ctx["child_pid"]))
        self.assertEqual(
            self.task_record("T-ACTIVE-BRANCH-DRIFT")["next"],
            self._exact_missing_branch_warning("T-ACTIVE-BRANCH-DRIFT"),
        )
        self.assertTrue(
            any(
                e["type"] == "task_reality_unresolved" and e.get("task_id") == "T-ACTIVE-BRANCH-DRIFT"
                for e in self.read_logs()
            )
        )
        self.assertNotIn("task/T-ACTIVE-BRANCH-DRIFT", self._remote_heads())
        self.assertNotIn("wrong-active-branch", self._remote_heads())
        self.assertEqual(
            self._git("branch", "--show-current", cwd=branch_drift_ctx["worktree_path"]),
            "wrong-active-branch",
        )
        self.assertEqual(
            [e["event_id"] for e in self.read_events() if e.get("task_id") == "T-ACTIVE-BRANCH-DRIFT"],
            [branch_drift_ctx["event_id"]],
        )
        self.assertEqual(self.task_record("T-ACTIVE-BRANCH-DRIFT")["branch"], "task/T-ACTIVE-BRANCH-DRIFT")
        self._terminate_tracked_worker(
            branch_drift_ctx["pid"], branch_drift_ctx["child_pid"], timeout=5.0
        )

        # Post-stop recovery case (progress_note=None to avoid review_churn decision hold):
        # branch mismatch triggers takeover refusal (`wrong_branch`) in process_queue.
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

    def test_slow_common_dir_rev_parse_stays_within_round_budget_and_advances_queue_and_heartbeat(self) -> None:
        note = "Slow common_dir card working before first push"
        ctx = self.launch_first_dispatch_before_first_push("T-SLOW-COMMON-DIR", progress_note=note)
        task_id = ctx["task_id"]
        warning = self._exact_missing_branch_warning(task_id)
        control_id = "T-SLOW-COMMON-DIR-CTRL"
        self._seed_tasks(self._make_task(control_id, status="todo"))

        state = copy.deepcopy(ctx["state"])
        state.pop("task_reality_reconciled_at", None)
        runtime_state.save_runtime_state(self.config, state)

        real_git = shutil.which("git")
        marker = self.tmp_path / "common-dir-sleep-active"
        calls_log = self.tmp_path / "common-dir-calls.log"
        wrapper = self.bin_dir / "git"
        wrapper.write_text(
            "#!/bin/sh\n"
            f'if [ -f "{marker}" ]; then\n'
            '  case " $* " in *" rev-parse --path-format=absolute --git-common-dir "*)\n'
            f'    echo "$*" >> "{calls_log}"\n'
            f'    rm -f "{marker}"\n'
            "    exec sleep 120\n"
            "    ;;\n"
            "  esac\n"
            "fi\n"
            f'exec "{real_git}" "$@"\n',
            encoding="utf-8",
        )
        wrapper.chmod(0o755)
        reconcile_elapsed: list[float] = []
        real_reconcile = dispatch_engine.reconcile_task_reality
        real_lists = dispatch_engine._remote_branch_names
        list_calls = [0]

        def arm_after_list1(*args: Any, **kwargs: Any) -> set[str] | None:
            result = real_lists(*args, **kwargs)
            list_calls[0] += 1
            if list_calls[0] == 1:
                marker.write_text("1\n", encoding="utf-8")
            return result

        def timed_reconcile(*args: Any, **kwargs: Any) -> bool:
            t0 = time.monotonic()
            try:
                return real_reconcile(*args, **kwargs)
            finally:
                marker.unlink(missing_ok=True)
                reconcile_elapsed.append(time.monotonic() - t0)

        started_at = datetime.now(UTC).replace(microsecond=0)
        started_mono = time.monotonic()
        with (
            mock.patch.object(dispatch_engine, "TASK_REALITY_RECHECK_BUDGET_SECONDS", 8.0),
            mock.patch.object(dispatch_engine, "reconcile_task_reality", side_effect=timed_reconcile),
            mock.patch.object(dispatch_engine, "_remote_branch_names", side_effect=arm_after_list1),
            mock.patch.dict(os.environ, {"PATH": f"{self.bin_dir}{os.pathsep}{os.environ['PATH']}"}),
        ):
            self.assertEqual(shutil.which("git"), str(wrapper))
            after, _capture, _reconciled = self._run_supervisor_boot_cycle()
        elapsed = time.monotonic() - started_mono
        marker.unlink(missing_ok=True)
        self.assertTrue(reconcile_elapsed)
        self.assertLess(reconcile_elapsed[0], 14.0)
        self.assertLess(elapsed, 90.0)
        self.assertTrue(calls_log.exists() and calls_log.read_text(encoding="utf-8").strip())
        self.assertEqual(self.task_record(task_id)["next"], warning)
        ctrl_runs = [run for run in after["workers"].values() if run.get("task_id") == control_id]
        self.assertEqual([run["status"] for run in ctrl_runs], ["running"])
        self.assertGreaterEqual(runtime_state._proven_time(after["supervisor"]["last_heartbeat_at"]), started_at)
        self._wait_for_worker_ready(ctrl_runs[0], timeout=30.0)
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

    def test_slow_config_parser_include_stays_within_round_budget_and_advances_queue_and_heartbeat(
        self,
    ) -> None:
        note = "Config parser card working before first push"
        ctx = self.launch_first_dispatch_before_first_push("T-SLOW-CFG", progress_note=note)
        task_id = ctx["task_id"]
        warning = self._exact_missing_branch_warning(task_id)
        control_id = "T-SLOW-CFG-CTRL"
        self._seed_tasks(self._make_task(control_id, status="todo"))

        # Add a normal safe shared include and objectFormat entry so
        # worktree_cleanliness._config_values actually invokes `git config --no-includes --file -`.
        extra_cfg = self.tmp_path / "safe-extra.gitconfig"
        extra_cfg.write_text("[core]\n\tbare = false\n", encoding="utf-8")
        self._git("config", "--add", "include.path", str(extra_cfg))
        self._git("config", "core.repositoryformatversion", "1")
        self._git("config", "extensions.objectFormat", "sha1")

        state = copy.deepcopy(ctx["state"])
        state.pop("task_reality_reconciled_at", None)
        runtime_state.save_runtime_state(self.config, state)

        real_git = shutil.which("git")
        marker = self.tmp_path / "cfg-parser-sleep-active"
        calls_log = self.tmp_path / "cfg-parser-calls.log"
        wrapper = self.bin_dir / "git"
        wrapper.write_text(
            "#!/bin/sh\n"
            f'if [ -f "{marker}" ]; then\n'
            '  case " $* " in *" config --no-includes --file - "*)\n'
            f'    echo "$*" >> "{calls_log}"\n'
            f'    rm -f "{marker}"\n'
            "    exec sleep 120\n"
            "    ;;\n"
            "  esac\n"
            "fi\n"
            f'exec "{real_git}" "$@"\n',
            encoding="utf-8",
        )
        wrapper.chmod(0o755)
        reconcile_elapsed: list[float] = []
        real_reconcile = dispatch_engine.reconcile_task_reality
        real_lists = dispatch_engine._remote_branch_names
        list_calls = [0]

        def arm_after_list1(*args: Any, **kwargs: Any) -> set[str] | None:
            result = real_lists(*args, **kwargs)
            list_calls[0] += 1
            if list_calls[0] == 1:
                marker.write_text("1\n", encoding="utf-8")
            return result

        def timed_reconcile(*args: Any, **kwargs: Any) -> bool:
            t0 = time.monotonic()
            try:
                return real_reconcile(*args, **kwargs)
            finally:
                marker.unlink(missing_ok=True)
                reconcile_elapsed.append(time.monotonic() - t0)

        started_at = datetime.now(UTC).replace(microsecond=0)
        started_mono = time.monotonic()
        with (
            mock.patch.object(dispatch_engine, "TASK_REALITY_RECHECK_BUDGET_SECONDS", 8.0),
            mock.patch.object(dispatch_engine, "reconcile_task_reality", side_effect=timed_reconcile),
            mock.patch.object(dispatch_engine, "_remote_branch_names", side_effect=arm_after_list1),
            mock.patch.dict(os.environ, {"PATH": f"{self.bin_dir}{os.pathsep}{os.environ['PATH']}"}),
        ):
            self.assertEqual(shutil.which("git"), str(wrapper))
            after, _capture, _reconciled = self._run_supervisor_boot_cycle()
        elapsed = time.monotonic() - started_mono
        marker.unlink(missing_ok=True)
        self.assertTrue(reconcile_elapsed)
        self.assertLess(reconcile_elapsed[0], 14.0)
        self.assertLess(elapsed, 90.0)
        self.assertTrue(calls_log.exists() and calls_log.read_text(encoding="utf-8").strip())
        self.assertEqual(self.task_record(task_id)["next"], warning)
        ctrl_runs = [run for run in after["workers"].values() if run.get("task_id") == control_id]
        self.assertEqual([run["status"] for run in ctrl_runs], ["running"])
        self.assertGreaterEqual(runtime_state._proven_time(after["supervisor"]["last_heartbeat_at"]), started_at)
        self._wait_for_worker_ready(ctrl_runs[0], timeout=30.0)
        self._cleanup_active_workers(timeout=5.0)
        self._assert_no_checkout_leakage()

    def test_two_clone_delete_with_stale_tracking_ref_distinguished_from_post_list3_push(self) -> None:
        note_a = "Card A working towards first push"
        note_b = "Card B working towards first push"
        ctx_a = self.launch_first_dispatch_before_first_push("T-CLONE-A", progress_note=note_a)
        ctx_b = self.launch_first_dispatch_before_first_push(
            "T-CLONE-B", progress_note=note_b, state=copy.deepcopy(ctx_a["state"])
        )
        task_a, branch_a, wt_a = ctx_a["task_id"], ctx_a["branch"], ctx_a["worktree_path"]
        task_b, branch_b, wt_b, state = (
            ctx_b["task_id"],
            ctx_b["branch"],
            ctx_b["worktree_path"],
            ctx_b["state"],
        )
        warning_a = self._exact_missing_branch_warning(task_a)
        warning_b = self._exact_missing_branch_warning(task_b)
        # Third plain missing-branch card (no initial lease) triggers List 3 while
        # both A and B hold real, valid initial-execution leases.
        task_c = "T-CLONE-C"
        self._seed_tasks(self._make_task(task_c, status="in_progress", branch=f"task/{task_c}"))
        warning_c = self._exact_missing_branch_warning(task_c)
        board_text = self.status_path.read_text(encoding="utf-8")
        real_lists = dispatch_engine._remote_branch_names
        real_activity = dispatch_engine._branch_activity
        clone_b = self.tmp_path / "clone-b-checker"
        self._git("clone", self.origin_path, clone_b, cwd=self.tmp_path)
        # Distinct symlink URI so even Git 2.56+'s uniquely-matching-URL push
        # tracking update does not create refs/remotes/origin/<branch>.
        origin_alias = self.tmp_path / "origin-url-push.git"
        origin_alias.symlink_to(self.origin_path)

        def tracking_ref_in_wt(wt: Path, branch: str) -> str:
            return self._git(
                "for-each-ref",
                "--format=%(refname)",
                f"refs/remotes/origin/{branch}",
                cwd=wt,
            )

        def reset_branches() -> None:
            heads = self._remote_heads()
            for wt, branch in ((wt_a, branch_a), (wt_b, branch_b)):
                if branch in heads:
                    self._git("push", "origin", f":refs/heads/{branch}", cwd=clone_b)
                subprocess.run(
                    ["git", "update-ref", "-d", f"refs/remotes/origin/{branch}"],
                    cwd=wt,
                    env=self._isolated_git_env(),
                    check=False,
                    capture_output=True,
                )
                for key in (f"branch.{branch}.remote", f"branch.{branch}.merge"):
                    subprocess.run(
                        ["git", "config", "--unset-all", key],
                        cwd=wt,
                        env=self._isolated_git_env(),
                        check=False,
                        capture_output=True,
                    )
                self.assertEqual(tracking_ref_in_wt(wt, branch), "")
            self.origin_activity_path.unlink(missing_ok=True)
            self.status_path.write_text(board_text, encoding="utf-8")
            self.activity = "complete"

        def read_hook_events(ref: str) -> list[tuple[str, str, str]]:
            if not self.origin_activity_path.exists():
                return []
            events = []
            for line in self.origin_activity_path.read_text(encoding="utf-8").splitlines():
                parts = line.split()
                if len(parts) >= 4 and parts[2] == ref:
                    events.append((parts[0], parts[1], parts[3]))
            return events

        # Case A: push from A after History 1, delete from clone_b BEFORE List 3,
        # keep stale refs/remotes/origin/<branch_a> in A -> warning + observed recorded;
        # B stays unpublished and keeps native note.
        reset_branches()
        st_del = copy.deepcopy(state)
        lists_seen = [0]

        def lists_del(*args: Any):
            lists_seen[0] += 1
            if lists_seen[0] == 3:
                self._git("push", "origin", f"HEAD:refs/heads/{branch_a}", cwd=wt_a)
                self._git("push", "origin", f":refs/heads/{branch_a}", cwd=clone_b)
            return real_lists(*args)

        with mock.patch.object(dispatch_engine, "_remote_branch_names", side_effect=lists_del):
            self._reality_round(st_del)
        self.assertEqual(lists_seen[0], 3)
        self.assertEqual(tracking_ref_in_wt(wt_a, branch_a), f"refs/remotes/origin/{branch_a}")
        self.assertEqual(tracking_ref_in_wt(wt_b, branch_b), "")
        self.assertEqual(self.task_record(task_a)["next"], warning_a)
        self.assertEqual(self.task_record(task_b)["next"], note_b)
        self.assertEqual(self.task_record(task_c)["next"], warning_c)
        self.assertIn(runtime_state.REMOTE_BRANCH_OBSERVED_FIELD, st_del["worker_worktrees"]["leases"][task_a])
        self.assertNotIn(runtime_state.REMOTE_BRANCH_OBSERVED_FIELD, st_del["worker_worktrees"]["leases"][task_b])

        # Case A2: pre-List-3 create+delete with delayed deletion event so recent_after
        # only reports branch_creation. Neither an earlier timestamp (rejected without
        # List 4) nor a same-second timestamp (resolved by bounded confirm ls-remote)
        # may mask the missing branch.
        for label, shift_seconds, expected_lists in (
            ("earlier than List 3", -5, 3),
            ("same second as List 3", 0, 4),
        ):
            with self.subTest(delayed_delete=label):
                reset_branches()
                st_delay = copy.deepcopy(state)
                lists_seen = [0]
                repo_act_seen = [0]

                def lists_delay(*args: Any, _lists_seen: list[int] = lists_seen):
                    _lists_seen[0] += 1
                    if _lists_seen[0] == 3:
                        self._git("push", "origin", f"HEAD:refs/heads/{branch_a}", cwd=wt_a)
                        self._git("push", "origin", f":refs/heads/{branch_a}", cwd=clone_b)
                    return real_lists(*args)

                def activity_delayed(
                    repository: str,
                    deadline: float,
                    branch: str = "",
                    _repo_act_seen: list[int] = repo_act_seen,
                    _shift_seconds: int = shift_seconds,
                ):
                    if not branch:
                        _repo_act_seen[0] += 1
                    updates = real_activity(repository, deadline, branch)
                    if not branch and _repo_act_seen[0] == 2 and updates is not None:
                        filtered = []
                        for update in updates:
                            if (
                                update.get("ref") == f"refs/heads/{branch_a}"
                                and update.get("activity_type") == "branch_deletion"
                            ):
                                continue
                            if (
                                _shift_seconds
                                and update.get("ref") == f"refs/heads/{branch_a}"
                                and update.get("activity_type") == "branch_creation"
                            ):
                                ts = runtime_state._proven_time(update.get("timestamp"))
                                update = {
                                    **update,
                                    "timestamp": common.isoformat_utc(
                                        ts + timedelta(seconds=_shift_seconds)
                                    ),
                                }
                            filtered.append(update)
                        return filtered
                    return updates

                with (
                    mock.patch.object(dispatch_engine, "_remote_branch_names", side_effect=lists_delay),
                    mock.patch.object(dispatch_engine, "_branch_activity", side_effect=activity_delayed),
                ):
                    self._reality_round(st_delay)
                self.assertEqual(lists_seen[0], expected_lists)
                self.assertEqual(tracking_ref_in_wt(wt_a, branch_a), f"refs/remotes/origin/{branch_a}")
                self.assertEqual(self.task_record(task_a)["next"], warning_a)
                self.assertEqual(self.task_record(task_b)["next"], note_b)
                self.assertIn(
                    runtime_state.REMOTE_BRANCH_OBSERVED_FIELD,
                    st_delay["worker_worktrees"]["leases"][task_a],
                )
                self.assertNotIn(
                    runtime_state.REMOTE_BRANCH_OBSERVED_FIELD,
                    st_delay["worker_worktrees"]["leases"][task_b],
                )

        # Case B & C: push from A AFTER List 3 and BEFORE History 2 via distinct URL
        # or narrow fetch refspec (leaves NO refs/remotes/origin/<branch_a> before OR
        # after push) -> preserves native note and records observed; subsequent delete
        # warns on next round. B remains unpublished and keeps native note.
        orig_fetch_refspec = self._git("config", "--get", "remote.origin.fetch")
        for push_mode in ("isolated_url", "narrow_refspec"):
            with self.subTest(post_list3_push=push_mode):
                reset_branches()
                if push_mode == "narrow_refspec":
                    self._git("config", "remote.origin.fetch", "+refs/heads/dev:refs/remotes/origin/dev")
                try:
                    st_push = copy.deepcopy(state)
                    repo_act_seen = [0]
                    target_remote = origin_alias.as_uri() if push_mode == "isolated_url" else "origin"

                    def activity_after_list3(
                        repository: str,
                        deadline: float,
                        branch: str = "",
                        _repo_act_seen: list[int] = repo_act_seen,
                        _target_remote: str = target_remote,
                    ):
                        if not branch:
                            _repo_act_seen[0] += 1
                            if _repo_act_seen[0] == 2:
                                self.assertEqual(tracking_ref_in_wt(wt_a, branch_a), "")
                                self._git("push", _target_remote, f"HEAD:refs/heads/{branch_a}", cwd=wt_a)
                                self.assertEqual(tracking_ref_in_wt(wt_a, branch_a), "")
                        return real_activity(repository, deadline, branch)

                    with mock.patch.object(dispatch_engine, "_branch_activity", side_effect=activity_after_list3):
                        self._reality_round(st_push)
                    self.assertEqual(repo_act_seen[0], 3)
                    self.assertIn(branch_a, self._remote_heads())
                    self.assertEqual(tracking_ref_in_wt(wt_a, branch_a), "")
                    self.assertEqual(self.task_record(task_a)["next"], note_a)
                    self.assertEqual(self.task_record(task_b)["next"], note_b)
                    self.assertIn(
                        runtime_state.REMOTE_BRANCH_OBSERVED_FIELD,
                        st_push["worker_worktrees"]["leases"][task_a],
                    )
                    self.assertNotIn(
                        runtime_state.REMOTE_BRANCH_OBSERVED_FIELD,
                        st_push["worker_worktrees"]["leases"][task_b],
                    )
                    self._git("push", "origin", f":refs/heads/{branch_a}", cwd=clone_b)
                    self._reality_round(st_push)
                    self.assertEqual(self.task_record(task_a)["next"], warning_a)
                    self.assertEqual(self.task_record(task_b)["next"], note_b)
                finally:
                    if push_mode == "narrow_refspec":
                        self._git("config", "remote.origin.fetch", orig_fetch_refspec)

        # Case D: Dual active initial leases interleaving across List 3, History 2,
        # and List 4. Parameterized over isolated URL and narrow fetch refspec.
        for push_mode in ("isolated_url", "narrow_refspec"):
            with self.subTest(dual_lease_list4=push_mode):
                if push_mode == "narrow_refspec":
                    self._git("config", "remote.origin.fetch", "+refs/heads/dev:refs/remotes/origin/dev")
                try:
                    target_remote = origin_alias.as_uri() if push_mode == "isolated_url" else "origin"

                    # D1: B pushes after List 3 (before History 2) with NO tracking ref,
                    # triggering List 4. AFTER History 2 and BEFORE List 4 samples refs,
                    # A pushes with NO tracking ref and clone_b deletes A. History 2's
                    # unpublished verdict for A must NOT survive List 4's negative result.
                    reset_branches()
                    st_d1 = copy.deepcopy(state)
                    lists_seen = [0]
                    repo_act_seen = [0]

                    def activity_d1(
                        repository: str,
                        deadline: float,
                        branch: str = "",
                        _repo_act_seen: list[int] = repo_act_seen,
                        _target_remote: str = target_remote,
                    ):
                        if not branch:
                            _repo_act_seen[0] += 1
                            if _repo_act_seen[0] == 2:
                                self.assertEqual(tracking_ref_in_wt(wt_b, branch_b), "")
                                self._git("push", _target_remote, f"HEAD:refs/heads/{branch_b}", cwd=wt_b)
                                self.assertEqual(tracking_ref_in_wt(wt_b, branch_b), "")
                        return real_activity(repository, deadline, branch)

                    def lists_d1(
                        *args: Any,
                        _lists_seen: list[int] = lists_seen,
                        _repo_act_seen: list[int] = repo_act_seen,
                        _target_remote: str = target_remote,
                    ):
                        _lists_seen[0] += 1
                        if _lists_seen[0] == 4:
                            self.assertEqual(_repo_act_seen[0], 2)
                            self.assertEqual(tracking_ref_in_wt(wt_a, branch_a), "")
                            self._git("push", _target_remote, f"HEAD:refs/heads/{branch_a}", cwd=wt_a)
                            self.assertEqual(tracking_ref_in_wt(wt_a, branch_a), "")
                            self._git("push", "origin", f":refs/heads/{branch_a}", cwd=clone_b)
                        return real_lists(*args)

                    with (
                        mock.patch.object(dispatch_engine, "_remote_branch_names", side_effect=lists_d1),
                        mock.patch.object(dispatch_engine, "_branch_activity", side_effect=activity_d1),
                    ):
                        self._reality_round(st_d1)
                    self.assertEqual(lists_seen[0], 4)
                    self.assertEqual(repo_act_seen[0], 3)
                    self.assertEqual(tracking_ref_in_wt(wt_a, branch_a), "")
                    self.assertEqual(tracking_ref_in_wt(wt_b, branch_b), "")
                    self.assertEqual(len(read_hook_events(f"refs/heads/{branch_a}")), 2)
                    self.assertEqual(len(read_hook_events(f"refs/heads/{branch_b}")), 1)
                    self.assertEqual(self.task_record(task_a)["next"], warning_a)
                    self.assertEqual(self.task_record(task_b)["next"], note_b)
                    self.assertEqual(self.task_record(task_c)["next"], warning_c)
                    self.assertIn(
                        runtime_state.REMOTE_BRANCH_OBSERVED_FIELD,
                        st_d1["worker_worktrees"]["leases"][task_a],
                    )
                    self.assertIn(
                        runtime_state.REMOTE_BRANCH_OBSERVED_FIELD,
                        st_d1["worker_worktrees"]["leases"][task_b],
                    )

                    # D2: Healthy A control — A never pushes while B triggers List 4.
                    # A preserves native note (no observed stamp), B preserves native
                    # note (with observed stamp), C warns.
                    reset_branches()
                    st_d2 = copy.deepcopy(state)
                    lists_seen = [0]
                    repo_act_seen = [0]

                    def activity_d2(
                        repository: str,
                        deadline: float,
                        branch: str = "",
                        _repo_act_seen: list[int] = repo_act_seen,
                        _target_remote: str = target_remote,
                    ):
                        if not branch:
                            _repo_act_seen[0] += 1
                            if _repo_act_seen[0] == 2:
                                self.assertEqual(tracking_ref_in_wt(wt_b, branch_b), "")
                                self._git("push", _target_remote, f"HEAD:refs/heads/{branch_b}", cwd=wt_b)
                                self.assertEqual(tracking_ref_in_wt(wt_b, branch_b), "")
                        return real_activity(repository, deadline, branch)

                    def lists_d2(*args: Any, _lists_seen: list[int] = lists_seen):
                        _lists_seen[0] += 1
                        return real_lists(*args)

                    with (
                        mock.patch.object(dispatch_engine, "_remote_branch_names", side_effect=lists_d2),
                        mock.patch.object(dispatch_engine, "_branch_activity", side_effect=activity_d2),
                    ):
                        self._reality_round(st_d2)
                    self.assertEqual(lists_seen[0], 4)
                    self.assertEqual(repo_act_seen[0], 3)
                    self.assertEqual(self.task_record(task_a)["next"], note_a)
                    self.assertEqual(self.task_record(task_b)["next"], note_b)
                    self.assertEqual(self.task_record(task_c)["next"], warning_c)
                    self.assertNotIn(
                        runtime_state.REMOTE_BRANCH_OBSERVED_FIELD,
                        st_d2["worker_worktrees"]["leases"][task_a],
                    )
                    self.assertIn(
                        runtime_state.REMOTE_BRANCH_OBSERVED_FIELD,
                        st_d2["worker_worktrees"]["leases"][task_b],
                    )

                    # D3: Subsequent delete of delivered B warns B on next round.
                    self._git("push", "origin", f":refs/heads/{branch_b}", cwd=clone_b)
                    self._reality_round(st_d2)
                    self.assertEqual(self.task_record(task_b)["next"], warning_b)
                    self.assertEqual(self.task_record(task_a)["next"], note_a)
                finally:
                    if push_mode == "narrow_refspec":
                        self._git("config", "remote.origin.fetch", orig_fetch_refspec)

        self._terminate_tracked_worker(ctx_b["pid"], ctx_b["child_pid"], timeout=5.0)
        self._terminate_tracked_worker(ctx_a["pid"], ctx_a["child_pid"], timeout=5.0)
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

        # 1. Foreign worktreeConfig drift AFTER History 1: pushing branch to another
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

                def drift_after_history1(
                    repository: str,
                    deadline: float,
                    b: str = "",
                    _act_calls: list[int] = act_calls,
                    _cfg_key: str = cfg_key,
                ):
                    _act_calls[0] += 1
                    res = real_activity(repository, deadline, b)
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
                        mock.patch.object(dispatch_engine, "_branch_activity", side_effect=drift_after_history1),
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

        # Real branch switch, detach, bidirectional gitdir tampering, and
        # worktreeConfig drift DURING the final origin URL read must all deny
        # exemption — even when a local tracking ref is present (local_published
        # must NOT be adopted).
        switch_branch = "task/T-TAIL-SWITCH"
        head_sha = self._git("rev-parse", "HEAD", cwd=wt_path)
        orig_admin_gitdir = (admin_dir / "gitdir").read_text(encoding="utf-8")
        self._git("config", "extensions.worktreeConfig", "true")
        for label, with_tracking, mutate_fn, restore_fn in (
            (
                "branch switch",
                False,
                lambda _st: self._git("checkout", "-B", switch_branch, cwd=wt_path),
                lambda: (
                    self._git("checkout", branch, cwd=wt_path),
                    subprocess.run(
                        ["git", "branch", "-D", switch_branch],
                        cwd=wt_path,
                        env=self._isolated_git_env(),
                        check=False,
                        capture_output=True,
                    ),
                ),
            ),
            (
                "branch switch with local tracking",
                True,
                lambda _st: self._git("checkout", "-B", switch_branch, cwd=wt_path),
                lambda: (
                    self._git("checkout", branch, cwd=wt_path),
                    subprocess.run(
                        ["git", "branch", "-D", switch_branch],
                        cwd=wt_path,
                        env=self._isolated_git_env(),
                        check=False,
                        capture_output=True,
                    ),
                ),
            ),
            (
                "detach",
                False,
                lambda _st: self._git("checkout", "--detach", cwd=wt_path),
                lambda: self._git("checkout", branch, cwd=wt_path),
            ),
            (
                "detach with local tracking",
                True,
                lambda _st: self._git("checkout", "--detach", cwd=wt_path),
                lambda: self._git("checkout", branch, cwd=wt_path),
            ),
            (
                "admin gitdir drift with same inodes",
                False,
                lambda _st: (admin_dir / "gitdir").write_text(
                    str(self.tmp_path / "other-checkout" / ".git") + "\n", encoding="utf-8"
                ),
                lambda: (admin_dir / "gitdir").write_text(orig_admin_gitdir, encoding="utf-8"),
            ),
            (
                "tail worktreeConfig pushurl drift",
                False,
                lambda _st: self._git(
                    "config", "--worktree", "remote.origin.pushurl", str(other_origin), cwd=wt_path
                ),
                lambda: subprocess.run(
                    ["git", "config", "--worktree", "--unset-all", "remote.origin.pushurl"],
                    cwd=wt_path,
                    env=self._isolated_git_env(),
                    check=False,
                    capture_output=True,
                ),
            ),
            (
                "tail worktreeConfig pushurl drift with local tracking",
                True,
                lambda _st: self._git(
                    "config", "--worktree", "remote.origin.pushurl", str(other_origin), cwd=wt_path
                ),
                lambda: subprocess.run(
                    ["git", "config", "--worktree", "--unset-all", "remote.origin.pushurl"],
                    cwd=wt_path,
                    env=self._isolated_git_env(),
                    check=False,
                    capture_output=True,
                ),
            ),
        ):
            with self.subTest(tail_mutation=label):
                self.status_path.write_text(board_text, encoding="utf-8")
                st = copy.deepcopy(state)
                wt_reads = [0]

                def origin_then_tail_mutate(
                    place: Path,
                    _wt_reads: list[int] = wt_reads,
                    _mutate_fn=mutate_fn,
                    _with_tracking: bool = with_tracking,
                    _st: dict[str, Any] = st,
                    **kw: Any,
                ):
                    res = real_origin_urls(place, **kw)
                    if Path(place).resolve() == wt_path.resolve():
                        _wt_reads[0] += 1
                        if _wt_reads[0] == 2:
                            if _with_tracking:
                                self._git(
                                    "update-ref",
                                    f"refs/remotes/origin/{branch}",
                                    head_sha,
                                    cwd=wt_path,
                                )
                            _mutate_fn(_st)
                    return res

                try:
                    with mock.patch.object(
                        dispatch_engine, "_origin_remote_urls", side_effect=origin_then_tail_mutate
                    ):
                        self._reality_round(st)
                    self.assertGreaterEqual(wt_reads[0], 2)
                    self.assertEqual(self.task_record(task_id)["next"], warning)
                finally:
                    restore_fn()
                    subprocess.run(
                        ["git", "update-ref", "-d", f"refs/remotes/origin/{branch}"],
                        cwd=wt_path,
                        env=self._isolated_git_env(),
                        check=False,
                        capture_output=True,
                    )

        def recreate_same_path(_st: dict[str, Any]) -> None:
            shutil.move(str(wt_path), str(moved_away))
            shutil.move(str(admin_dir), str(moved_admin))
            self._git("worktree", "add", "-B", branch, str(wt_path), base_sha)

        try:
            run_tail_mutation("same-path worktree replaced", recreate_same_path)
        finally:
            self._terminate_tracked_worker(ctx["pid"], ctx["child_pid"], timeout=5.0)
            shutil.rmtree(moved_away, ignore_errors=True)
            shutil.rmtree(moved_admin, ignore_errors=True)

        # Fresh live run for real PID termination during final origin URL read
        # (isolated from the replaced checkout above).
        ctx_pid = self.launch_first_dispatch_before_first_push("T-TAIL-PID", progress_note=note)
        pid_task_id, pid_wt, pid_state = (
            ctx_pid["task_id"],
            ctx_pid["worktree_path"],
            ctx_pid["state"],
        )
        pid_warning = self._exact_missing_branch_warning(pid_task_id)
        pid_wt_reads = [0]

        def origin_then_exit(place: Path, **kw: Any):
            res = real_origin_urls(place, **kw)
            if Path(place).resolve() == pid_wt.resolve():
                pid_wt_reads[0] += 1
                if pid_wt_reads[0] == 2:
                    self._terminate_tracked_worker(ctx_pid["pid"], ctx_pid["child_pid"], timeout=5.0)
            return res

        with self.subTest(tail_mutation="worker PID exited"):
            with mock.patch.object(dispatch_engine, "_origin_remote_urls", side_effect=origin_then_exit):
                self._reality_round(copy.deepcopy(pid_state))
            self.assertGreaterEqual(pid_wt_reads[0], 2)
            self.assertEqual(self.task_record(pid_task_id)["next"], pid_warning)
        self._assert_no_checkout_leakage()

    def test_large_queue_and_delivered_in_progress_short_circuit_and_trailing_space_worktree(self) -> None:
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

        # 1. Trailing-space worktree path succeeds under bounded shares_git_common_dir
        # and still returns False when deadline has already expired.
        space_wt = self.tmp_path / "wt-trailing-space "
        self._git("worktree", "add", "--detach", str(space_wt), "dev")
        try:
            self.assertTrue(
                worker_workspace._worktree_matches_repo_common_dir(
                    self.repo_root,
                    space_wt,
                    deadline=time.monotonic() + 5.0,
                    env=worker_workspace.NO_NETWORK_GIT_ENV,
                )
            )
            self.assertFalse(
                worker_workspace._worktree_matches_repo_common_dir(
                    self.repo_root,
                    space_wt,
                    deadline=time.monotonic() - 0.1,
                    env=worker_workspace.NO_NETWORK_GIT_ENV,
                )
            )
        finally:
            self._git("worktree", "remove", "--force", str(space_wt))

        # 2. Delivered in_progress card never triggers immutable_review_source_authors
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

        # Post-List-3 check must also ignore refs/remotes/origin/<branch>/child.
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

        self._terminate_tracked_worker(ctx["pid"], ctx["child_pid"], timeout=5.0)
        self._assert_no_checkout_leakage()

    def test_partial_recheck_timeout_preserves_independent_open_pr_branch_repair_and_denies_unproven_exemption(
        self,
    ) -> None:
        note_b = "Card B working towards first push"
        note_u = "Card U stays unpublished"
        ctx_b = self.launch_first_dispatch_before_first_push("T-PARTIAL-B", progress_note=note_b)
        ctx_u = self.launch_first_dispatch_before_first_push(
            "T-PARTIAL-U", progress_note=note_u, state=copy.deepcopy(ctx_b["state"])
        )
        task_b, branch_b, wt_b = ctx_b["task_id"], ctx_b["branch"], ctx_b["worktree_path"]
        task_u, state = ctx_u["task_id"], ctx_u["state"]
        warning_b = self._exact_missing_branch_warning(task_b)
        review_id = "T-PARTIAL-A-REVIEW"
        in_prog_id = "T-PARTIAL-A2-IP"
        old_review_branch = "task/T-PARTIAL-OLD"
        new_review_branch = "task/T-PARTIAL-NEW"
        old_ip_branch = "task/T-PARTIAL-IP-OLD"
        new_ip_branch = "task/T-PARTIAL-IP-NEW"
        self._seed_tasks(
            self._make_task(
                review_id,
                status="review",
                branch=old_review_branch,
                pr_number=77,
                next="Awaiting review",
            ),
            self._make_task(
                in_prog_id,
                status="in_progress",
                branch=old_ip_branch,
                pr_number=78,
                next="Has open PR on new branch",
            ),
        )
        board_text = self.status_path.read_text(encoding="utf-8")
        real_lists = dispatch_engine._remote_branch_names
        real_activity = dispatch_engine._branch_activity
        real_reconcile_tasks = task_reality.reconcile_tasks
        clone_b = self.tmp_path / "partial-timeout-clone"
        self._git("clone", self.origin_path, clone_b, cwd=self.tmp_path)

        def pr_stub(pr_number: int, _repo: str):
            if pr_number == 77:
                return {"number": 77, "state": "OPEN", "merged": False, "headRefName": new_review_branch}
            if pr_number == 78:
                return {"number": 78, "state": "OPEN", "merged": False, "headRefName": new_ip_branch}
            return None

        def run_with_probe_spy(st: dict[str, Any]) -> dict[str, dict[str, Any]]:
            captured: dict[str, dict[str, Any]] = {}

            def spy_reconcile_tasks(tasks, *, probe):
                def wrapped_probe(task):
                    res = probe(task)
                    captured[str(task["id"])] = res
                    return res

                return real_reconcile_tasks(tasks, probe=wrapped_probe)

            with (
                mock.patch.object(dispatch_engine, "_pull_request_record", side_effect=pr_stub),
                mock.patch.object(task_reality, "reconcile_tasks", side_effect=spy_reconcile_tasks),
            ):
                self._reality_round(st)
            return captured

        try:
            # 1. List 2 timeout: review card A still repairs branch from healthy OPEN PR;
            # B gets no unpublished exemption and branch_exists=None.
            with self.subTest(timeout_stage="list2"):
                self.status_path.write_text(board_text, encoding="utf-8")
                self.activity = "complete"
                st = copy.deepcopy(state)
                with mock.patch.object(
                    dispatch_engine, "_remote_branch_names", side_effect=[{"dev"}, None]
                ) as lists_mock:
                    captured = run_with_probe_spy(st)
                self.assertEqual(lists_mock.call_count, 2)
                self.assertEqual(self.task_record(review_id)["branch"], new_review_branch)
                self.assertIs(captured[task_b]["unpublished_initial_execution"], False)
                self.assertIsNone(captured[task_b]["branch_exists"])
                self.assertEqual(self.task_record(task_b)["next"], note_b)

            # 2. List 3 timeout: BOTH review card A AND delivered/PR in_progress card A2
            # still repair branch from their healthy OPEN PRs; B gets no exemption.
            with self.subTest(timeout_stage="list3"):
                self.status_path.write_text(board_text, encoding="utf-8")
                self.activity = "unreadable"
                st = copy.deepcopy(state)
                with mock.patch.object(
                    dispatch_engine, "_remote_branch_names", side_effect=[{"dev"}, {"dev"}, None]
                ) as lists_mock:
                    captured = run_with_probe_spy(st)
                self.assertEqual(lists_mock.call_count, 3)
                self.assertEqual(self.task_record(review_id)["branch"], new_review_branch)
                self.assertEqual(self.task_record(in_prog_id)["branch"], new_ip_branch)
                self.assertIs(captured[task_b]["unpublished_initial_execution"], False)
                self.assertIsNone(captured[task_b]["branch_exists"])
                self.assertEqual(self.task_record(task_b)["next"], note_b)

            # 3. List 4 timeout: B had a same-second pre-List-3 create+delete (delayed
            # delete event hides deletion) triggering List 4 which times out; A and A2
            # still repair from healthy OPEN PRs, B lacks proof and is NOT exempted
            # (warns), while U stays unpublished and preserves its native note.
            with self.subTest(timeout_stage="list4"):
                self.status_path.write_text(board_text, encoding="utf-8")
                self.origin_activity_path.unlink(missing_ok=True)
                self.activity = "complete"
                st = copy.deepcopy(state)
                lists_seen = [0]
                repo_act_seen = [0]

                def lists_4_timeout(*args: Any):
                    lists_seen[0] += 1
                    if lists_seen[0] == 3:
                        self._git("push", "origin", f"HEAD:refs/heads/{branch_b}", cwd=wt_b)
                        self._git("push", "origin", f":refs/heads/{branch_b}", cwd=clone_b)
                    if lists_seen[0] == 4:
                        return None
                    return real_lists(*args)

                def activity_hide_del(repository: str, deadline: float, branch: str = ""):
                    if not branch:
                        repo_act_seen[0] += 1
                    updates = real_activity(repository, deadline, branch)
                    if not branch and repo_act_seen[0] == 2 and updates is not None:
                        return [
                            u
                            for u in updates
                            if not (
                                u.get("ref") == f"refs/heads/{branch_b}"
                                and u.get("activity_type") == "branch_deletion"
                            )
                        ]
                    return updates

                with (
                    mock.patch.object(dispatch_engine, "_remote_branch_names", side_effect=lists_4_timeout),
                    mock.patch.object(dispatch_engine, "_branch_activity", side_effect=activity_hide_del),
                ):
                    captured = run_with_probe_spy(st)
                self.assertEqual(lists_seen[0], 4)
                self.assertEqual(self.task_record(review_id)["branch"], new_review_branch)
                self.assertEqual(self.task_record(in_prog_id)["branch"], new_ip_branch)
                self.assertIs(captured[task_b]["unpublished_initial_execution"], False)
                self.assertIs(captured[task_b]["branch_exists"], False)
                self.assertEqual(self.task_record(task_b)["next"], warning_b)
                self.assertEqual(self.task_record(task_u)["next"], note_u)
                self.assertIn(
                    runtime_state.REMOTE_BRANCH_OBSERVED_FIELD,
                    st["worker_worktrees"]["leases"][task_b],
                )
        finally:
            self._terminate_tracked_worker(ctx_u["pid"], ctx_u["child_pid"], timeout=5.0)
            self._terminate_tracked_worker(ctx_b["pid"], ctx_b["child_pid"], timeout=5.0)
            self._assert_no_checkout_leakage()

    def test_live_pid_same_path_worktree_recreation_refuses_first_push_exemption(self) -> None:
        note = "Original checkout before replacement"
        ctx = self.launch_first_dispatch_before_first_push("T-WT-REPLACE", progress_note=note)
        task_id, branch, wt_path, state = ctx["task_id"], ctx["branch"], ctx["worktree_path"], ctx["state"]
        base_sha = state["worker_worktrees"]["leases"][task_id]["base_sha"]
        warning = self._exact_missing_branch_warning(task_id)

        # Positive control: original checkout keeps native progress across two rounds.
        for _ in range(2):
            self._reality_round(copy.deepcopy(state))
            self.assertEqual(self.task_record(task_id)["next"], note)

        # Replace the checkout at the EXACT same path, branch, and base SHA while
        # the original worker PID stays alive and runtime allocation_id is unchanged.
        moved_away = self.tmp_path / "moved-original-wt"
        self.assertTrue(supervisor.pid_is_alive(ctx["pid"]))
        shutil.move(str(wt_path), str(moved_away))
        self._git("worktree", "prune")
        self._git("worktree", "add", "-B", branch, str(wt_path), base_sha)
        try:
            self.assertTrue(supervisor.pid_is_alive(ctx["pid"]))
            self.assertEqual(self._git("rev-parse", "HEAD", cwd=wt_path), base_sha)
            self._reality_round(copy.deepcopy(state))
            self.assertEqual(self.task_record(task_id)["next"], warning)
        finally:
            self._terminate_tracked_worker(ctx["pid"], ctx["child_pid"], timeout=5.0)
            shutil.rmtree(moved_away, ignore_errors=True)
        self._assert_no_checkout_leakage()


if __name__ == "__main__":
    unittest.main()
