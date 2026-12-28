from __future__ import annotations

import contextlib
import copy
import json
import os
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from typing import Any
from unittest import mock

THIS_DIR = Path(__file__).resolve().parent
ROOT_DIR = THIS_DIR.parent
SCRIPTS_DIR = ROOT_DIR / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import adapters.base
import common
import dispatch_engine
import dispatch_policy
import runtime_state
import supervisor
import task_archive
import task_reality
import worker_failure_policy
import worker_lifecycle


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

    Re-integration hook for parent card ``ODP-ORCH-FIRST-PUSH-STATUS-261227``:
    ``launch_first_dispatch_before_first_push`` establishes the exact live
    first-dispatch / active-lease / unpushed-branch state so the parent card can
    attach its positive pre-first-push progress-preservation assertion after
    ``ODP-CI-FULL-AFTER-REVIEW-261227`` releases ``dispatch_engine.py``.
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
                    "wake_template": str(ROOT_DIR / ".orchestrator" / "templates" / "wakeup.txt"),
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
                "codex_main": {"enabled": True, "max_concurrent": 1},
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

        self._spawned_pids: set[int] = set()
        self._spawned_child_pids: set[int] = set()
        self._spawned_processes: list[subprocess.Popen[str]] = []
        self._stack = contextlib.ExitStack()
        self.addCleanup(self._cleanup_all)

        real_spawn = common.spawn_background_process

        def _tracking_spawn(*args: Any, **kwargs: Any) -> tuple[subprocess.Popen[str], Path]:
            process, log_path = real_spawn(*args, **kwargs)
            self._spawned_pids.add(int(process.pid))
            self._spawned_processes.append(process)
            return process, log_path

        self._pr_record_stub = mock.Mock(return_value=None)
        self._gh_json_stub = mock.Mock(return_value={})
        self._stack.enter_context(
            mock.patch.dict(
                os.environ,
                {
                    "ORCH_CONFIG_PATH": str(self.config_path),
                    "PANTHEON_CONFIG_PATH": str(self.config_path),
                    "ORCH_STATUS_ROOT": str(self.board_dir),
                    "PANTHEON_STATUS_ROOT": str(self.board_dir),
                },
            )
        )
        self._stack.enter_context(mock.patch.object(common, "ROOT", self.repo_root))
        self._stack.enter_context(mock.patch.object(common, "TASK_BRIEFS_DIR", self.task_briefs_dir))
        self._stack.enter_context(mock.patch.object(common, "EVIDENCE_DIR", self.evidence_dir))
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
        self._stack.enter_context(
            mock.patch.object(dispatch_engine, "_pull_request_record", self._pr_record_stub)
        )
        self._stack.enter_context(
            mock.patch.object(ai_status_mod, "run_gh_json_command", self._gh_json_stub)
        )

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

    def _cleanup_all(self) -> None:
        for pid in sorted(self._spawned_pids):
            self._kill_process_group(pid)
        for child_pid in sorted(self._spawned_child_pids):
            with contextlib.suppress(ProcessLookupError, PermissionError, OSError):
                os.kill(int(child_pid), signal.SIGKILL)
        for process in self._spawned_processes:
            with contextlib.suppress(Exception):
                process.wait(timeout=2.0)
        for pid in sorted(self._spawned_pids | self._spawned_child_pids):
            self._wait_for_pid_state(pid, alive=False, timeout=2.0)
        self._stack.close()
        supervisor.runtime_ai_status._MERGED_CONFIG_CACHE.clear()
        supervisor.runtime_ai_status.clear_ai_status_caches()
        self.tmpdir.cleanup()

    def _isolated_log_path(self, prefix: str, target: str) -> Path:
        slug = common.normalize_agent_id(target) or "unknown"
        return self.logs_dir / f"{prefix}-{slug}-{time.monotonic_ns()}.log"

    def _git(self, *args: Any, cwd: Path | None = None) -> str:
        return subprocess.run(
            ["git", "-c", "commit.gpgsign=false", "-c", "core.hooksPath=/dev/null", *map(str, args)],
            cwd=cwd or self.repo_root,
            check=True,
            capture_output=True,
            text=True,
        ).stdout.strip()

    def _git_init_isolated_repo(self) -> None:
        self._git("init", "--bare", self.origin_path, cwd=self.tmp_path)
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
        self._git("add", "README.md", ".gitignore")
        self._git("commit", "-m", "seed dev")
        self._git("remote", "add", "origin", self.origin_path)
        self._git("push", "-u", "origin", "dev")

    def _create_isolated_status_launcher(self) -> Path:
        ai_status_py = ROOT_DIR / "scripts" / "ai_status.py"
        launcher = self.scripts_dir / "ai-status.sh"
        launcher.write_text(
            "#!/bin/bash\n"
            "set -euo pipefail\n"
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
    def _kill_process_group(pid: int | None) -> None:
        if not pid:
            return
        with contextlib.suppress(ProcessLookupError, PermissionError, OSError):
            os.killpg(int(pid), signal.SIGKILL)

    @staticmethod
    def _wait_for_pid_state(pid: int, *, alive: bool, timeout: float = 5.0) -> bool:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            # Reap direct children if any before probing aliveness.
            if not alive:
                with contextlib.suppress(ChildProcessError, OSError):
                    os.waitpid(pid, os.WNOHANG)
            if supervisor.pid_is_alive(pid) is alive:
                return True
            time.sleep(0.05)
        return supervisor.pid_is_alive(pid) is alive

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
            ):
                self._spawned_child_pids.add(child_pid)
                return child_pid
            last_reason = (
                f"status={status_data.get('status')!r}, hb={hb_data.get('status')!r}, "
                f"child_pid={child_pid!r}, ready={ready_data!r}"
            )
            time.sleep(0.05)
        self.fail(f"Worker {run_id} (pid={runner_pid}) did not become ready within {timeout}s: {last_reason}")

    def _wait_for_worker_stopped(self, runner_pid: int, child_pid: int, *, timeout: float = 5.0) -> None:
        self.assertTrue(
            self._wait_for_pid_state(runner_pid, alive=False, timeout=timeout),
            msg=f"Runner pid {runner_pid} is still alive after {timeout}s",
        )
        self.assertTrue(
            self._wait_for_pid_state(child_pid, alive=False, timeout=timeout),
            msg=f"Provider child pid {child_pid} is still alive after {timeout}s",
        )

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

    def _track_worker_pids(self, state: dict[str, Any]) -> None:
        for worker in (state.get("workers") or {}).values():
            if isinstance(worker, dict) and isinstance(worker.get("pid"), int):
                self._spawned_pids.add(worker["pid"])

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
        env = {
            **os.environ,
            "AI_NAME": actor,
            "ORCH_CONFIG_PATH": str(self.config_path),
            "PANTHEON_CONFIG_PATH": str(self.config_path),
            "ORCH_STATUS_ROOT": str(self.board_dir),
            "PANTHEON_STATUS_ROOT": str(self.board_dir),
        }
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
        lines = self.event_queue_path.read_text(encoding="utf-8").splitlines()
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
        self._track_worker_pids(state)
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
        """Dispatch a fresh todo task through real entries without pushing its branch.

        Parent card ``ODP-ORCH-FIRST-PUSH-STATUS-261227`` reuses this exact
        setup to assert progress preservation once ``dispatch_engine.py`` is
        released by ``ODP-CI-FULL-AFTER-REVIEW-261227``.
        """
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
        self._track_worker_pids(state)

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
        child_pid = self._wait_for_worker_ready(worker, timeout=5.0)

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

        # Two consecutive poll rounds while worker is live and branch is not yet pushed.
        # Note: we intentionally do NOT assert the currently buggy warning overwrite on
        # `next`; baseline overwrite evidence is captured separately for the parent card.
        for _ in range(2):
            self.run_dispatch_round(state, force_reality_due=True)
            events = self.read_events()
            self.assertEqual([e["event_id"] for e in events], [event_id])
            self.assertEqual(list(state["workers"]), [run_id])
            worker = state["workers"][run_id]
            self.assertEqual(worker["status"], "running")
            self.assertEqual(worker["pid"], pid)
            self.assertTrue(supervisor.pid_is_alive(pid))
            self.assertTrue(supervisor.pid_is_alive(child_pid))
            lease = state["worker_worktrees"]["leases"][task_id]
            self.assertEqual(lease["branch"], branch)
            self.assertEqual(Path(lease["path"]), worktree_path)
            self.assertEqual(lease["last_queue_event_id"], event_id)
            task = self.task_record(task_id)
            self.assertEqual(task["status"], "in_progress")
            self.assertEqual(task["branch"], branch)
            self.assertFalse(task_reality.task_has_delivery_evidence(task))

        # First real push from the leased worktree to isolated origin.
        (worktree_path / "work.txt").write_text("first push\n", encoding="utf-8")
        self._git("add", "work.txt", cwd=worktree_path)
        self._git("commit", "-m", "T-FIRST-PUSH: initial work", cwd=worktree_path)
        pushed_sha = self._git("rev-parse", "HEAD", cwd=worktree_path)
        self._git("push", "-u", "origin", f"HEAD:refs/heads/{branch}", cwd=worktree_path)
        self.assertIn(branch, self._remote_heads())
        supervisor.runtime_ai_status.clear_ai_status_caches()
        self.assertEqual(
            supervisor.runtime_ai_status.resolve_task_sha(task_id, force_refresh=True),
            pushed_sha,
        )

        # Two more rounds after first push: no missing-branch warning remains and no redispatch.
        for _ in range(2):
            self.run_dispatch_round(state, force_reality_due=True)
            self.assertEqual([e["event_id"] for e in self.read_events()], [event_id])
            self.assertEqual(list(state["workers"]), [run_id])
            self.assertTrue(supervisor.pid_is_alive(pid))
            self.assertTrue(supervisor.pid_is_alive(child_pid))
            self.assertNotIn("does not exist on the remote", str(self.task_record(task_id).get("next") or ""))

        # Post-push native note must survive a subsequent reconcile + dispatch round.
        post_push_note = "First push verified on origin"
        self.run_ai_status("Codex", "note", task_id, post_push_note)
        self.run_dispatch_round(state, force_reality_due=True)
        self.assertEqual(self.task_record(task_id)["next"], post_push_note)
        self.assertEqual([e["event_id"] for e in self.read_events()], [event_id])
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

        self.assertEqual(len(self._spawned_pids), 1)
        runner_pid = next(iter(self._spawned_pids))
        worker = next(iter(state["workers"].values()))
        self.assertEqual(worker["pid"], runner_pid)
        child_pid = self._wait_for_worker_ready(worker, timeout=5.0)
        self._kill_process_group(runner_pid)
        self._wait_for_worker_stopped(runner_pid, child_pid, timeout=5.0)
        self._assert_no_checkout_leakage()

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

    def test_rejection_matrix_preserves_delivery_events_and_refuses_branch_and_lease_drift(self) -> None:
        head = self._git("rev-parse", "HEAD")

        # Sub-scenario 1: delivered review_approved & delivered review whose remote branches
        # vanish. Codex capacity is completely FREE (no fake slot holder): zero events proves
        # real dispatch refusal rather than capacity masking.
        delivered_approved_id = "T-DELIVERED"
        delivered_review_id = "T-DELIVERED-REVIEW"
        approved_sha = self._push_new_commit_to_origin_branch(
            f"task/{delivered_approved_id}", "delivered-approved.txt", "approved work\n"
        )
        review_sha = self._push_new_commit_to_origin_branch(
            f"task/{delivered_review_id}", "delivered-review.txt", "review work\n"
        )
        self._git(
            "push",
            "origin",
            f":refs/heads/task/{delivered_approved_id}",
            f":refs/heads/task/{delivered_review_id}",
        )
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
        self._seed_tasks(
            self._make_task(
                delivered_approved_id,
                status="review_approved",
                owner="Codex",
                reviewer="Claude",
                next="Approved awaiting merge",
                **copy.deepcopy(delivered_fields),
            ),
            self._make_task(
                delivered_review_id,
                status="review",
                owner="Claude",
                reviewer="Codex",
                next="Submitted for review",
                **copy.deepcopy(review_fields),
            ),
        )
        matrix_state = runtime_state.default_state()
        matrix_state.pop("task_reality_reconciled_at", None)
        supervisor.dispatch_ready_tasks(
            self.config, matrix_state, provider_report=self.PROVIDER_REPORT
        )
        self.assertEqual(self.read_events(), [])
        unresolved_ids = [
            e["task_id"] for e in self.read_logs() if e["type"] == "task_reality_unresolved"
        ]
        self.assertEqual(sorted(unresolved_ids), [delivered_approved_id, delivered_review_id])
        # With delivery.verified_head == approved_head, resolve_task_checkout_sha
        # resolves the post-merge candidate and the finalize gate halts at CI.
        self.assertTrue(
            any(
                e["type"] == "ci_status_unresolved" and e.get("task_id") == delivered_approved_id
                for e in self.read_logs()
            )
        )
        self.assertTrue(
            any(
                e["type"] == "review_dispatch_suppressed" and e.get("task_id") == delivered_review_id
                for e in self.read_logs()
            )
        )

        # Round 2 with free Codex capacity still refuses dispatch and preserves all delivery fields.
        matrix_state.pop("task_reality_reconciled_at", None)
        supervisor.dispatch_ready_tasks(
            self.config, matrix_state, provider_report=self.PROVIDER_REPORT
        )

        self.assertNotIn(f"task/{delivered_approved_id}", self._remote_heads())
        self.assertNotIn(f"task/{delivered_review_id}", self._remote_heads())
        self.assertEqual(self.read_events(), [])
        approved_record = self.task_record(delivered_approved_id)
        for field, expected in delivered_fields.items():
            self.assertEqual(approved_record[field], expected)
        review_record = self.task_record(delivered_review_id)
        for field, expected in review_fields.items():
            self.assertEqual(review_record[field], expected)

        # Sub-scenario 2: unverified in_progress & delivered in_progress branch disappearance
        # plus no auto-clear on re-push, with free Codex capacity (no fake holder).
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
        self.assertEqual(
            self.task_record(unverified_id)["next"],
            self._exact_missing_branch_warning(unverified_id),
        )
        delivered_wip_warning = self._exact_missing_branch_warning(delivered_wip_id)
        self.assertEqual(self.task_record(delivered_wip_id)["next"], delivered_wip_warning)
        self.assertEqual(self.task_record(delivered_wip_id)["delivery"], {"verified_head": head})
        wip_unresolved = [
            e["task_id"]
            for e in self.read_logs()
            if e["type"] == "task_reality_unresolved" and e["task_id"] in {unverified_id, delivered_wip_id}
        ]
        self.assertEqual(sorted(wip_unresolved), [delivered_wip_id, unverified_id])

        # Pushing the delivered branch back must NOT auto-clear the warning.
        self._git("push", "origin", f"HEAD:refs/heads/task/{delivered_wip_id}")
        supervisor.runtime_ai_status.clear_ai_status_caches()
        wip_state.pop("task_reality_reconciled_at", None)
        supervisor.dispatch_ready_tasks(
            self.config, wip_state, provider_report=self.PROVIDER_REPORT
        )
        self.assertEqual(self.task_record(delivered_wip_id)["next"], delivered_wip_warning)
        self.assertEqual(self.task_record(delivered_wip_id)["delivery"], {"verified_head": head})
        self.assertFalse(any(e["type"] == "task_reality_repaired" for e in self.read_logs()))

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

        # Sub-scenario 3C: real worktree branch mismatch refused by process_queue lease gate.
        self.write_board({**self.read_board(), "tasks": []})
        mismatch_ctx = self.launch_first_dispatch_before_first_push(
            "T-MISMATCH",
            progress_note=None,
        )
        mismatch_state = mismatch_ctx["state"]
        self._kill_process_group(mismatch_ctx["pid"])
        self._wait_for_worker_stopped(mismatch_ctx["pid"], mismatch_ctx["child_pid"], timeout=5.0)
        self.assertTrue(supervisor.reconcile_runtime_on_boot(self.config, mismatch_state))
        first_mismatch_evt = mismatch_ctx["event_id"]
        self.assertEqual(mismatch_state["queue"]["events"][first_mismatch_evt]["status"], "failed")

        # Mutate the worktree checkout to a mismatched branch while board keeps task/T-MISMATCH.
        self._git("checkout", "-B", "wrong-branch", cwd=mismatch_ctx["worktree_path"])
        self.run_dispatch_round(mismatch_state, force_reality_due=True)
        mismatch_events = [e for e in self.read_events() if e.get("task_id") == "T-MISMATCH"]
        self.assertEqual(len(mismatch_events), 2)
        second_mismatch_evt = mismatch_events[1]["event_id"]
        self.assertNotEqual(second_mismatch_evt, first_mismatch_evt)
        second_record = mismatch_state["queue"]["events"][second_mismatch_evt]
        self.assertEqual(second_record["status"], "failed")
        self.assertIn("wrong_branch", second_record["error"])
        self.assertEqual(self.task_record("T-MISMATCH")["branch"], "task/T-MISMATCH")
        self.assertEqual(list(mismatch_state["workers"]), [mismatch_ctx["run_id"]])
        self.assertTrue(
            any(
                e["type"] == "dispatch_preflight_blocked" and e.get("task_id") == "T-MISMATCH"
                for e in self.read_logs()
            )
        )

        # Sub-scenario 4: expired worker lease terminated by boot reconciliation,
        # original failed event preserved, and reality reconcile reports unresolved
        # with FREE Codex capacity (no fake slot holder).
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
        self.assertTrue(
            any(
                e["type"] == "task_reality_unresolved" and e.get("task_id") == "T-EXPIRED-LEASE"
                for e in self.read_logs()
            )
        )
        self.assertEqual(expired_state["queue"]["events"][expired_event_id]["status"], "failed")
        expired_events = [e for e in self.read_events() if e.get("task_id") == "T-EXPIRED-LEASE"]
        self.assertEqual(len(expired_events), 2)
        self.assertEqual(expired_events[0]["event_id"], expired_event_id)
        self.assertNotEqual(expired_events[1]["event_id"], expired_event_id)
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

        runtime_state.save_runtime_state(self.config, initial_state)
        self.assertTrue(self.state_path.is_file())
        self.assertNotIn(branch, self._remote_heads())
        self._kill_process_group(first_pid)
        self._wait_for_worker_stopped(first_pid, first_child_pid, timeout=5.0)

        # Boot #1 loads fresh state from disk (matching supervisor.run_once), settles the
        # dead worker, marks the original queue event failed, and persists back to disk.
        boot1_state = runtime_state.load_runtime_state(self.config)
        self.assertEqual(boot1_state["workers"][first_run_id]["status"], "running")
        self.assertEqual(boot1_state["queue"]["events"][first_event_id]["status"], "started")
        self.assertIn(task_id, boot1_state["worker_worktrees"]["leases"])

        self.assertTrue(supervisor.reconcile_runtime_on_boot(self.config, boot1_state))
        runtime_state.save_runtime_state(self.config, boot1_state)

        first_worker_after_boot1 = copy.deepcopy(boot1_state["workers"][first_run_id])
        first_event_after_boot1 = copy.deepcopy(boot1_state["queue"]["events"][first_event_id])
        lease_after_boot1 = copy.deepcopy(boot1_state["worker_worktrees"]["leases"][task_id])
        self.assertEqual(first_worker_after_boot1["status"], "failed")
        self.assertEqual(first_event_after_boot1["status"], "failed")
        self.assertEqual([e["event_id"] for e in self.read_events()], [first_event_id])
        failed_logs_after_boot1 = [
            e for e in self.read_logs()
            if e["type"] == "worker_failed" and e.get("worker_run_id") == first_run_id
        ]
        self.assertEqual(len(failed_logs_after_boot1), 1)

        raw_after_boot1 = json.loads(self.state_path.read_text(encoding="utf-8"))
        self.assertEqual(raw_after_boot1["workers"][first_run_id]["status"], "failed")
        self.assertEqual(raw_after_boot1["queue"]["events"][first_event_id]["status"], "failed")
        self.assertEqual(raw_after_boot1["worker_worktrees"]["leases"][task_id], lease_after_boot1)

        # Boot #2 loads fresh state from disk into a brand-new dict:
        # `load_runtime_state` prunes settled terminal workers in memory, while
        # preserving the settled queue event and worktree lease. Reconciling is
        # a no-op and `save_runtime_state` merges with disk so the failed worker
        # record remains durable in state.json with no duplicate failure log.
        boot2_state = runtime_state.load_runtime_state(self.config)
        self.assertNotIn(first_run_id, boot2_state["workers"])
        self.assertEqual(boot2_state["queue"]["events"][first_event_id], first_event_after_boot1)
        self.assertEqual(boot2_state["worker_worktrees"]["leases"][task_id], lease_after_boot1)

        self.assertFalse(supervisor.reconcile_runtime_on_boot(self.config, boot2_state))
        runtime_state.save_runtime_state(self.config, boot2_state)
        self.assertEqual(boot2_state["workers"][first_run_id], first_worker_after_boot1)
        self.assertEqual(boot2_state["queue"]["events"][first_event_id], first_event_after_boot1)
        self.assertEqual(boot2_state["worker_worktrees"]["leases"][task_id], lease_after_boot1)
        raw_after_boot2 = json.loads(self.state_path.read_text(encoding="utf-8"))
        self.assertEqual(raw_after_boot2["workers"][first_run_id], first_worker_after_boot1)
        self.assertEqual(raw_after_boot2["queue"]["events"][first_event_id], first_event_after_boot1)
        self.assertEqual(raw_after_boot2["worker_worktrees"]["leases"][task_id], lease_after_boot1)
        self.assertEqual([e["event_id"] for e in self.read_events()], [first_event_id])
        failed_logs_after_boot2 = [
            e for e in self.read_logs()
            if e["type"] == "worker_failed" and e.get("worker_run_id") == first_run_id
        ]
        self.assertEqual(len(failed_logs_after_boot2), 1)

        # Post-boot Round #1 loads from disk, performs exactly one new takeover on the
        # same worktree/branch, waits for runner & child ready, and persists state.
        round1_state = runtime_state.load_runtime_state(self.config)
        self.run_dispatch_round(round1_state, force_reality_due=True)
        events_after_r1 = self.read_events()
        self.assertEqual(len(events_after_r1), 2)
        self.assertEqual(events_after_r1[0]["event_id"], first_event_id)
        second_event_id = events_after_r1[1]["event_id"]
        self.assertNotEqual(second_event_id, first_event_id)
        self.assertEqual(events_after_r1[1]["reason"], "owned_in_progress_dispatch")

        second_run_id = round1_state["queue"]["events"][second_event_id]["run_id"]
        self.assertNotEqual(second_run_id, first_run_id)
        # start_worker_for_request calls save_runtime_state internally, merging the
        # persisted first_run_id record from disk into round1_state.
        self.assertEqual(sorted(round1_state["workers"]), sorted([first_run_id, second_run_id]))
        self.assertEqual(round1_state["queue"]["events"][second_event_id]["status"], "started")
        second_worker = round1_state["workers"][second_run_id]
        self.assertEqual(second_worker["status"], "running")
        self.assertNotEqual(second_worker["pid"], first_pid)
        second_child_pid = self._wait_for_worker_ready(second_worker, timeout=5.0)
        runtime_state.save_runtime_state(self.config, round1_state)

        # After save_runtime_state merges with disk, both old failed and new running workers exist.
        self.assertEqual(sorted(round1_state["workers"]), sorted([first_run_id, second_run_id]))
        self.assertEqual(round1_state["workers"][first_run_id], first_worker_after_boot1)
        self.assertEqual(round1_state["queue"]["events"][first_event_id], first_event_after_boot1)
        self.assertEqual(round1_state["queue"]["events"][second_event_id]["status"], "started")
        self.assertEqual(round1_state["workers"][second_run_id]["status"], "running")
        lease = round1_state["worker_worktrees"]["leases"][task_id]
        self.assertEqual(lease["last_queue_event_id"], second_event_id)
        self.assertEqual(lease["branch"], branch)
        self.assertEqual(Path(lease["path"]), worktree_path)
        raw_after_r1 = json.loads(self.state_path.read_text(encoding="utf-8"))
        self.assertEqual(raw_after_r1["workers"][first_run_id], first_worker_after_boot1)
        self.assertEqual(raw_after_r1["workers"][second_run_id]["status"], "running")
        self.assertEqual(raw_after_r1["worker_worktrees"]["leases"][task_id]["last_queue_event_id"], second_event_id)

        # Post-boot Round #2 loads fresh from disk (active run loaded, settled terminal
        # run pruned in memory) and must NOT create a third event or worker.
        round2_state = runtime_state.load_runtime_state(self.config)
        self.assertEqual(list(round2_state["workers"]), [second_run_id])
        self.assertEqual(round2_state["queue"]["events"][first_event_id], first_event_after_boot1)
        self.run_dispatch_round(round2_state, force_reality_due=True)
        runtime_state.save_runtime_state(self.config, round2_state)
        self.assertEqual(
            [e["event_id"] for e in self.read_events()],
            [first_event_id, second_event_id],
        )
        self.assertEqual(sorted(round2_state["workers"]), sorted([first_run_id, second_run_id]))
        self.assertEqual(round2_state["workers"][first_run_id], first_worker_after_boot1)
        self.assertEqual(round2_state["queue"]["events"][first_event_id], first_event_after_boot1)
        self.assertEqual(round2_state["queue"]["events"][second_event_id]["status"], "started")
        self.assertEqual(round2_state["workers"][second_run_id]["status"], "running")
        self.assertEqual(
            round2_state["worker_worktrees"]["leases"][task_id]["last_queue_event_id"],
            second_event_id,
        )
        self.assertTrue(supervisor.pid_is_alive(second_worker["pid"]))
        self.assertTrue(supervisor.pid_is_alive(second_child_pid))
        self._assert_no_checkout_leakage()


if __name__ == "__main__":
    unittest.main()
