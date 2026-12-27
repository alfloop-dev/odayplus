#!/usr/bin/env python3
"""Cross-entrypoint regression for reviewer transfer & shared-pool recovery dispatch.

Origin task: ``ODP-SUPERVISOR-REVIEW-RECOVERY-261214``.
Reattachment / integration surface:
- ``scripts/ai_status.py``: ``command_assign``, ``command_submit_review``,
  ``retire_superseded_assignment_handoffs``, ``former_review_handoff_gap``,
  ``review_independence_block_reason``, ``review_source_independence_block_reason``
- ``.orchestrator/watch_events.py``: ``run_scan`` (handoff and review wakes)
- ``.orchestrator/dispatch_policy.py``: ``immutable_review_source_authors``,
  ``review_source_block_reason``, ``review_is_independent``
- ``.orchestrator/dispatch_engine.py``: ``dispatch_ready_tasks``,
  ``is_task_review_dispatch_eligible``
- ``.orchestrator/worker_lifecycle.py``: ``process_queue``
- ``.orchestrator/supervisor.py``: ``account_pool_runtime_state``,
  ``account_pool_effective_concurrency``, ``stale_dispatch_skip_message``,
  ``reconcile_queue_records``, ``prune_event_queue``

Closes the cross-module gap left between:
- ``scripts/test_ai_status.py`` (``NativeReassignmentHandoffTests`` patches
  ``agent_auto_dispatch_block_reason=None`` and exercises a single task), and
- ``.orchestrator/test_account_pool_queue_recovery.py`` /
  ``.orchestrator/test_supervisor.py`` (which construct board state directly
  without going through ``command_assign``, ``command_submit_review``, and
  native handoff retirement).
"""
from __future__ import annotations

import contextlib
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from typing import Any
from unittest import mock

_REPO_ROOT = Path(__file__).resolve().parents[1]
_SCRIPTS_DIR = _REPO_ROOT / "scripts"
_ORCH_DIR = _REPO_ROOT / ".orchestrator"
for _path in (str(_SCRIPTS_DIR), str(_ORCH_DIR)):
    if _path not in sys.path:
        sys.path.insert(0, _path)

_TEST_STATUS_ROOT_HANDLE = tempfile.TemporaryDirectory(prefix="pantheon-rtpr-tests-")
_TEST_STATUS_ROOT = Path(_TEST_STATUS_ROOT_HANDLE.name).resolve()
_TEST_CONFIG = _ORCH_DIR / "config.example.json"

_IMPORT_STATUS_ROOT = os.environ.get("PANTHEON_STATUS_ROOT")
_IMPORT_ORCH_STATUS_ROOT = os.environ.get("ORCH_STATUS_ROOT")
_IMPORT_CONFIG_PATH = os.environ.get("ORCH_CONFIG_PATH")
_IMPORT_LEGACY_CONFIG_PATH = os.environ.get("PANTHEON_CONFIG_PATH")
if "ai_status" not in sys.modules:
    os.environ["PANTHEON_STATUS_ROOT"] = str(_TEST_STATUS_ROOT)
    os.environ["ORCH_STATUS_ROOT"] = str(_TEST_STATUS_ROOT)
    os.environ["ORCH_CONFIG_PATH"] = str(_TEST_CONFIG)
    os.environ["PANTHEON_CONFIG_PATH"] = str(_TEST_CONFIG)
try:
    import ai_status
    import dispatch_engine
    import dispatch_policy
    import multi_repo_registry
    import runtime_state
    import status_transition
    import supervisor
    import task_archive
    import watch_events
    from adapters.base import DeliveryResult
finally:
    if _IMPORT_STATUS_ROOT is None:
        os.environ.pop("PANTHEON_STATUS_ROOT", None)
    else:
        os.environ["PANTHEON_STATUS_ROOT"] = _IMPORT_STATUS_ROOT
    if _IMPORT_ORCH_STATUS_ROOT is None:
        os.environ.pop("ORCH_STATUS_ROOT", None)
    else:
        os.environ["ORCH_STATUS_ROOT"] = _IMPORT_ORCH_STATUS_ROOT
    if _IMPORT_CONFIG_PATH is None:
        os.environ.pop("ORCH_CONFIG_PATH", None)
    else:
        os.environ["ORCH_CONFIG_PATH"] = _IMPORT_CONFIG_PATH
    if _IMPORT_LEGACY_CONFIG_PATH is None:
        os.environ.pop("PANTHEON_CONFIG_PATH", None)
    else:
        os.environ["PANTHEON_CONFIG_PATH"] = _IMPORT_LEGACY_CONFIG_PATH

_AI_STATUS_ROOT_ATTRIBUTES = (
    "STATUS_ROOT",
    "STATUS_FILE",
    "LOG_FILE",
    "CURRENT_WORK_FILE",
    "DOCS_SITE_DIR",
    "CONFIG_FILE",
    "STATUS_ROOT_CONFIG_LOCAL_FILE",
    "PLANNING_STATE_FILE",
    "ORCHESTRATOR_STATE_FILE",
    "APPROVAL_QUEUE_FILE",
    "DASHBOARD_BUNDLE_FILE",
    "ARCHIVE_TASKS_DIR",
)
_TASK_ARCHIVE_ROOT_ATTRIBUTES = (
    "STATUS_ROOT",
    "ARCHIVE_DIR",
    "ARCHIVE_TASKS_DIR",
    "ARCHIVE_INDEX_FILE",
)
_RUNTIME_ENV: dict[str, str | None] = {}
_ORIGINAL_AI_STATUS_PATHS: dict[str, Path] = {}
_ORIGINAL_TASK_ARCHIVE_PATHS: dict[str, Path] = {}


def _bind_status_root(root: Path) -> None:
    ai_status.STATUS_ROOT = root
    ai_status.STATUS_FILE = root / "ai-status.json"
    ai_status.LOG_FILE = root / "ai-activity-log.jsonl"
    ai_status.CURRENT_WORK_FILE = root / "current-work.md"
    ai_status.DOCS_SITE_DIR = root / "docs-site"
    ai_status.CONFIG_FILE = root / ".orchestrator" / "config.json"
    ai_status.STATUS_ROOT_CONFIG_LOCAL_FILE = root / ".orchestrator" / "config.local.json"
    ai_status.PLANNING_STATE_FILE = root / ".orchestrator" / "planning-state.json"
    ai_status.ORCHESTRATOR_STATE_FILE = root / ".orchestrator" / "state.json"
    ai_status.APPROVAL_QUEUE_FILE = root / ".orchestrator" / "approval-queue.json"
    ai_status.DASHBOARD_BUNDLE_FILE = root / "dashboard-bundle.json"

    task_archive.STATUS_ROOT = root
    task_archive.ARCHIVE_DIR = root / "ai-task-archive"
    task_archive.ARCHIVE_TASKS_DIR = task_archive.ARCHIVE_DIR / "tasks"
    task_archive.ARCHIVE_INDEX_FILE = task_archive.ARCHIVE_DIR / "index.json"
    ai_status.ARCHIVE_TASKS_DIR = task_archive.ARCHIVE_TASKS_DIR


def setUpModule() -> None:
    global _RUNTIME_ENV, _ORIGINAL_AI_STATUS_PATHS, _ORIGINAL_TASK_ARCHIVE_PATHS
    _RUNTIME_ENV = {
        key: os.environ.get(key)
        for key in (
            "PANTHEON_STATUS_ROOT",
            "ORCH_STATUS_ROOT",
            "ORCH_CONFIG_PATH",
            "PANTHEON_CONFIG_PATH",
        )
    }
    _ORIGINAL_AI_STATUS_PATHS = {
        name: getattr(ai_status, name) for name in _AI_STATUS_ROOT_ATTRIBUTES
    }
    _ORIGINAL_TASK_ARCHIVE_PATHS = {
        name: getattr(task_archive, name) for name in _TASK_ARCHIVE_ROOT_ATTRIBUTES
    }
    os.environ["PANTHEON_STATUS_ROOT"] = str(_TEST_STATUS_ROOT)
    os.environ["ORCH_STATUS_ROOT"] = str(_TEST_STATUS_ROOT)
    os.environ["ORCH_CONFIG_PATH"] = str(_TEST_CONFIG)
    os.environ["PANTHEON_CONFIG_PATH"] = str(_TEST_CONFIG)
    _bind_status_root(_TEST_STATUS_ROOT)


def tearDownModule() -> None:
    for name, value in _ORIGINAL_AI_STATUS_PATHS.items():
        setattr(ai_status, name, value)
    for name, value in _ORIGINAL_TASK_ARCHIVE_PATHS.items():
        setattr(task_archive, name, value)
    for key, value in _RUNTIME_ENV.items():
        if value is None:
            os.environ.pop(key, None)
        else:
            os.environ[key] = value
    _TEST_STATUS_ROOT_HANDLE.cleanup()


class ReviewTransferPoolRecoveryTests(unittest.TestCase):
    """End-to-end isolated tests across assign, handoff retirement, and pool recovery."""

    OWNER = "Antigravity2"
    FORMER_REVIEWER = "Codex2"
    REVIEWER_A = "Claude"
    REVIEWER_B = "Claude2"
    TASK_A = "RTPR-001"
    TASK_B = "RTPR-002"
    PR_A = 9101
    PR_B = 9102

    _AUTH_IDENTITIES = {
        "claude": "auth-claude-shared",
        "claude2": "auth-claude-shared",
        "claude_slot_1": "auth-claude-shared",
        "claude_slot_2": "auth-claude-shared",
        "antigravity": "auth-ag",
        "antigravity2": "auth-ag",
        "antigravity4": "auth-ag",
        "codex": "auth-codex-bjoe",
        "codex2": "auth-codex-lupin",
    }

    def setUp(self) -> None:
        self._temp = tempfile.TemporaryDirectory(prefix="rtpr-case-")
        self.addCleanup(self._temp.cleanup)
        self.root = (Path(self._temp.name) / "odayplus").resolve()
        self.root.mkdir(parents=True, exist_ok=True)
        self.repo = self.root

        for key, value in (
            ("PANTHEON_STATUS_ROOT", str(self.root)),
            ("ORCH_STATUS_ROOT", str(self.root)),
            ("ORCH_CONFIG_PATH", str(_TEST_CONFIG)),
            ("PANTHEON_CONFIG_PATH", str(_TEST_CONFIG)),
        ):
            patch = mock.patch.dict(os.environ, {key: value}, clear=False)
            patch.start()
            self.addCleanup(patch.stop)

        for module, names in (
            (ai_status, _AI_STATUS_ROOT_ATTRIBUTES),
            (task_archive, _TASK_ARCHIVE_ROOT_ATTRIBUTES),
        ):
            for name in names:
                old = getattr(module, name)
                patch = mock.patch.object(module, name, old)
                patch.start()
                self.addCleanup(patch.stop)
        _bind_status_root(self.root)
        ai_status.ORCHESTRATOR_STATE_FILE.parent.mkdir(parents=True, exist_ok=True)

        self._init_synthetic_repo()
        self.prs_by_number: dict[int, dict[str, Any]] = {}
        self.remote_heads: dict[str, str] = {}
        self.pr_by_task: dict[str, int] = {}

        def sync_in_process(_config: dict[str, Any], *_args: Any, **_kwargs: Any) -> bool:
            return ai_status.main(["ai_status.py", "sync"]) == 0

        def gh_json_stub(args: list[str], **_kwargs: Any) -> dict[str, Any]:
            for token in args:
                if str(token).isdigit() and int(token) in self.prs_by_number:
                    return dict(self.prs_by_number[int(token)])
            raise RuntimeError(f"Unexpected gh lookup: {args!r}")

        def task_pr_ci_stub(
            task_id: str,
            *,
            task: dict[str, Any] | None = None,
            expected_head: str | None = None,
            **_kwargs: Any,
        ) -> tuple[str, str]:
            actual_head = self.remote_heads.get(task_id)
            if not actual_head:
                return "", "unknown"
            if expected_head and actual_head != expected_head:
                return "", "unknown"
            pr_num = (task or {}).get("pr_number") or self.pr_by_task.get(task_id)
            pr = self.prs_by_number.get(int(pr_num)) if pr_num else None
            if pr and pr.get("headRefOid") != actual_head:
                return "", "unknown"
            return "OPEN", "success"

        def task_pr_head_stub(task_id: str, *_args: Any, **_kwargs: Any) -> tuple[str | None, str | None]:
            return self.remote_heads.get(task_id), None

        patches = [
            mock.patch.object(ai_status, "emit_status_checks_for_changed_tasks"),
            mock.patch.object(ai_status, "reconcile_status_check_outbox"),
            mock.patch.object(ai_status, "iso_now", return_value="2026-12-17T15:00:00Z"),
            mock.patch.object(ai_status, "task_repository_id", return_value="pantheon"),
            mock.patch.object(ai_status, "repository_local_path", return_value=self.repo),
            mock.patch.object(
                dispatch_policy,
                "resolve_task_repository",
                return_value=multi_repo_registry.RepositoryBinding(
                    "pantheon", "alfloop-dev/odayplus", self.repo, "registry", default_branch="dev"
                ),
            ),
            mock.patch.object(ai_status, "delivery_merge_target_branch", return_value="dev"),
            mock.patch.object(ai_status, "run_gh_json_command", side_effect=gh_json_stub),
            mock.patch.object(
                ai_status,
                "resolve_task_sha",
                side_effect=lambda task_id, **_kwargs: self.remote_heads.get(task_id),
            ),
            mock.patch.object(ai_status, "task_pr_ci_status", side_effect=task_pr_ci_stub),
            mock.patch.object(ai_status, "task_pr_head_and_merge_commit", side_effect=task_pr_head_stub),
            mock.patch.object(
                supervisor,
                "resolve_task_progress_head",
                side_effect=lambda task_id, **_kwargs: self.remote_heads.get(task_id),
            ),
            mock.patch.object(supervisor, "sync_status_pipeline", side_effect=sync_in_process),
            mock.patch.object(status_transition, "sync_status_pipeline", side_effect=sync_in_process),
        ]
        for patch in patches:
            patch.start()
            self.addCleanup(patch.stop)

        ai_status.clear_ai_status_caches()
        self.addCleanup(ai_status.clear_ai_status_caches)

    def fresh(self) -> None:
        self.doCleanups()
        self.setUp()

    def _git(self, *args: str) -> str:
        return subprocess.run(
            ["git", *args],
            cwd=self.repo,
            check=True,
            capture_output=True,
            text=True,
        ).stdout.strip()

    def _init_synthetic_repo(self) -> None:
        self._git("init", "-q", "-b", "dev")
        self._git("config", "user.email", "worker@pantheon.local")
        self._git("config", "user.name", "Worker")
        self._git("remote", "add", "origin", "https://github.com/alfloop-dev/odayplus.git")
        (self.repo / "base.txt").write_text("base\n", encoding="utf-8")
        self._git("add", "base.txt")
        self._git("commit", "-q", "-m", "bootstrap dev")
        self._git("update-ref", "refs/remotes/origin/dev", "dev")

    def _create_branch_range(
        self,
        task_id: str,
        pr_number: int,
        *,
        source_author: str,
        owner: str,
        reviewer: str,
    ) -> str:
        branch = f"task/{task_id}"
        self._git("checkout", "-q", "-B", branch, "dev")
        target_file = self.repo / f"{task_id.lower()}.txt"
        target_file.write_text(f"{task_id} by {source_author}\n", encoding="utf-8")
        self._git("add", target_file.name)
        self._git(
            "commit",
            "-q",
            "-m",
            f"{task_id}: implement change\n\n"
            f"LLM-Agent: {source_author}\n"
            f"Task-ID: {task_id}\n"
            f"Reviewer: {reviewer}\n",
        )
        if owner != source_author:
            self._git("checkout", "-q", "dev")
            base_extra = self.repo / f"dev-{task_id.lower()}.txt"
            base_extra.write_text(f"dev advance for {task_id}\n", encoding="utf-8")
            self._git("add", base_extra.name)
            self._git("commit", "-q", "-m", f"DEV-{pr_number}: unrelated dev commit")
            self._git("update-ref", "refs/remotes/origin/dev", "dev")
            self._git("checkout", "-q", branch)
            self._git(
                "merge",
                "--no-ff",
                "-q",
                "-m",
                f"Merge dev into {branch}\n\n"
                f"LLM-Agent: {owner}\n"
                f"Task-ID: {task_id}\n"
                f"Reviewer: {reviewer}\n",
                "dev",
            )
        head = self._git("rev-parse", "HEAD")
        self._git("checkout", "-q", "dev")
        self.remote_heads[task_id] = head
        self.pr_by_task[task_id] = pr_number
        self.prs_by_number[pr_number] = {
            "number": pr_number,
            "state": "OPEN",
            "url": f"https://github.com/alfloop-dev/odayplus/pull/{pr_number}",
            "headRefName": branch,
            "headRefOid": head,
            "baseRefName": "dev",
            "isDraft": False,
        }
        return head

    def run_cli(self, actor: str, *args: str) -> dict[str, Any]:
        with mock.patch.dict(os.environ, {"AI_NAME": actor}, clear=False):
            exit_code = ai_status.main(["ai_status.py", *args])
        self.assertEqual(exit_code, 0, f"ai_status {args!r} failed for {actor}")
        return ai_status.load_state()

    def _keep_only_test_tasks(self) -> None:
        state = ai_status.load_state()
        keep = {self.TASK_A, self.TASK_B}
        state["tasks"] = [t for t in state.get("tasks", []) if t.get("id") in keep]
        state["handoffs"] = [h for h in state.get("handoffs", []) if h.get("task_id") in keep]
        ai_status.save_state(state)

    def create_submitted_review(
        self,
        task_id: str,
        pr_number: int,
        *,
        owner: str = OWNER,
        source_author: str = OWNER,
        reviewer: str = FORMER_REVIEWER,
    ) -> tuple[str, dict[str, Any]]:
        head = self._create_branch_range(
            task_id,
            pr_number,
            source_author=source_author,
            owner=owner,
            reviewer=reviewer,
        )
        self.run_cli("Orchestrator", "assign", task_id, owner, reviewer, f"Task {task_id}")
        self._keep_only_test_tasks()
        state = self.run_cli(owner, "submit_review", task_id, str(pr_number), f"PR #{pr_number} ready")
        pending = self.task_handoffs(state, task_id, status="pending")
        self.assertEqual(len(pending), 1)
        self.assertEqual((pending[0]["from"], pending[0]["to"]), (owner, reviewer))
        return head, pending[0]

    @staticmethod
    def task_of(state: dict[str, Any], task_id: str) -> dict[str, Any]:
        task = ai_status.get_task(state, task_id)
        if task is None:
            raise AssertionError(f"Task {task_id} not found on board")
        return task

    @staticmethod
    def task_handoffs(
        state: dict[str, Any],
        task_id: str,
        *,
        status: str | None = None,
    ) -> list[dict[str, Any]]:
        return [
            h
            for h in state.get("handoffs", [])
            if h.get("task_id") == task_id and (status is None or h.get("status") == status)
        ]

    @staticmethod
    def runtime_config(*, watch_handoffs: bool = True, reviewer_failover: bool = True) -> dict[str, Any]:
        config = ai_status.status_runtime_config()
        config["events"] = {
            **config.get("events", {}),
            "enqueue_runtime_events": True,
            "watch_handoffs": watch_handoffs,
            "watch_assignee_changes": False,
            "watch_reviewer_changes": False,
        }
        config["ready_dispatcher"] = {
            **config.get("ready_dispatcher", {}),
            "reviewer_failover": {"enabled": reviewer_failover},
            "helper_execution_lease": {"enabled": False},
        }
        return config

    def seed_recovering_claude_pool(self, runtime: dict[str, Any], *, mode: str = "recovering") -> None:
        bucket = runtime.setdefault("account_pool_runtime", {})
        if mode == "recovering":
            bucket["claude_main"] = {
                "state": "recovering",
                "effective_concurrency": 1,
                "generation": 1,
                "auth_identity_hash": "auth-claude-shared",
                "last_probe_at": "2026-12-17T14:55:00Z",
                "last_failure_at": "2026-12-17T14:00:00Z",
                "last_worker_run_id": "failed-claude",
            }
        elif mode == "expired_cooldown":
            bucket["claude_main"] = {
                "state": "cooldown",
                "effective_concurrency": 0,
                "generation": 1,
                "auth_identity_hash": "auth-claude-shared",
                "next_probe_at": "2020-01-01T00:00:00Z",
                "last_failure_at": "2020-01-01T00:00:00Z",
                "last_worker_run_id": "failed-claude",
                "failure_kind": "quota_terminal",
            }
        else:
            raise ValueError(f"Unsupported pool mode: {mode}")

    @staticmethod
    def _provider_report(config: dict[str, Any]) -> dict[str, Any]:
        return {
            "agent_adapters": {
                agent_id: {"can_auto_deliver": True, "supported": True, "delivery_mode": "fake"}
                for agent_id in config.get("agents", {})
            },
            "providers": {
                provider_id: {
                    "local_cli_worker_supported": True,
                    "supports_auto_approve": True,
                    "config_valid": True,
                    "auth_ready": True,
                }
                for provider_id in config.get("providers", {})
            },
        }

    def run_supervisor_round(
        self,
        config: dict[str, Any],
        runtime: dict[str, Any],
        launched: list[Any],
        *,
        replay: bool = False,
    ) -> None:
        """Execute native watcher, prune, dispatcher admission, and queue launch in order."""
        report = self._provider_report(config)

        def deliver(request: Any) -> DeliveryResult:
            launched.append(request)
            run_id = f"run-{len(launched)}"
            return DeliveryResult(
                ok=True,
                target=request.agent_id,
                adapter="fake",
                mode="fake",
                auto_delivered=True,
                manual_confirmation_required=False,
                run_id=run_id,
                session_id=run_id,
                resume_token=run_id,
                pid=os.getpid(),
                command=["fake"],
                log_path=None,
                notes="delivered",
                metadata={},
            )

        with (
            mock.patch.object(
                supervisor,
                "provider_auth_identity_hash",
                side_effect=lambda _cfg, name: self._AUTH_IDENTITIES.get(str(name or "").lower()),
            ),
            mock.patch.object(supervisor, "provider_runtime_config_block_reason", return_value=None),
            mock.patch.object(supervisor, "scan_live_worker_pids_by_agent", return_value={}),
            mock.patch.object(supervisor, "prepare_worker_workspace", return_value=(True, None)),
            mock.patch.object(supervisor, "launch_protection_refusal", return_value=None),
            mock.patch.object(dispatch_engine, "task_reality_reconcile_is_due", return_value=False),
            mock.patch.object(supervisor, "build_adapter", return_value=mock.Mock(deliver=deliver)),
        ):
            self.assertEqual(ai_status.main(["ai_status.py", "sync"]), 0)
            watch_events.run_scan(config, runtime, replay)
            supervisor.reconcile_queue_records(config, runtime)
            supervisor.prune_event_queue(config, runtime)
            supervisor.dispatch_ready_tasks(config, runtime, provider_report=report)
            supervisor.process_queue(config, runtime, report)
            supervisor.reconcile_queue_records(config, runtime)
            supervisor.prune_event_queue(config, runtime)

    @staticmethod
    def launched_pairs(config: dict[str, Any], launched: list[Any]) -> list[tuple[str, str, str]]:
        return [
            (
                str(req.task_id),
                supervisor.display_name_for(
                    config, req.metadata.get("logical_agent_id") or req.agent_id
                ),
                str(req.reason),
            )
            for req in launched
        ]

    # ------------------------------------------------------------------
    # 1. Valid transfer + shared recovering pool single-slot admission
    # ------------------------------------------------------------------

    def test_two_transferred_reviews_share_recovering_pool_single_slot_across_two_rounds(self) -> None:
        for pool_mode in ("recovering", "expired_cooldown"):
            with self.subTest(pool_mode=pool_mode):
                self.fresh()
                config = self.runtime_config(watch_handoffs=True)
                runtime = runtime_state.load_runtime_state(config)
                # Initialize watcher baseline before review submission, then scan
                # so pre-transfer handoff_pending wakes are genuinely queued.
                watch_events.run_scan(config, runtime, replay=False)

                head_a, sent_a = self.create_submitted_review(self.TASK_A, self.PR_A)
                head_b, sent_b = self.create_submitted_review(self.TASK_B, self.PR_B)
                watch_events.run_scan(config, runtime, replay=False)
                pre_transfer_targets = {
                    (e.get("task_id"), e.get("target_display_name"), e.get("reason"))
                    for e in runtime_state.load_event_queue(config)
                }
                self.assertIn((self.TASK_A, self.FORMER_REVIEWER, "handoff_pending"), pre_transfer_targets)
                self.assertIn((self.TASK_B, self.FORMER_REVIEWER, "handoff_pending"), pre_transfer_targets)

                # Transfer both reviews to two eligible reviewers sharing claude_main.
                self.run_cli("Orchestrator", "assign", self.TASK_A, self.OWNER, self.REVIEWER_A, "Transfer A")
                state = self.run_cli(
                    "Orchestrator", "assign", self.TASK_B, self.OWNER, self.REVIEWER_B, "Transfer B"
                )

                for task_id, sent, new_rev, head in (
                    (self.TASK_A, sent_a, self.REVIEWER_A, head_a),
                    (self.TASK_B, sent_b, self.REVIEWER_B, head_b),
                ):
                    task = self.task_of(state, task_id)
                    self.assertEqual(task["status"], "review")
                    self.assertEqual(task["reviewer"], new_rev)
                    self.assertEqual(task["review_submission"]["remote_sha"], head)
                    handoffs = self.task_handoffs(state, task_id)
                    self.assertEqual(len(handoffs), 1)
                    self.assertEqual(handoffs[0]["status"], "done")
                    self.assertEqual(
                        handoffs[0]["superseded_by_assignment"],
                        {
                            "role": "reviewer",
                            "replaced_by": new_rev,
                            "by": "Orchestrator",
                            "source": ai_status.FORMER_REVIEW_HANDOFF_SOURCE,
                        },
                    )
                    self.assertEqual(
                        {k: v for k, v in handoffs[0].items() if k not in {"status", "resolved_at", "superseded_by_assignment"}},
                        {k: v for k, v in sent.items() if k != "status"},
                    )

                assign_logs = [e for e in ai_status.load_logs() if e.get("type") == "assign"][-2:]
                for log_entry in assign_logs:
                    self.assertEqual(len(log_entry.get("superseded_handoffs", [])), 1)
                    self.assertNotIn("unproven_handoffs", log_entry)

                self.seed_recovering_claude_pool(runtime, mode=pool_mode)
                launched: list[Any] = []

                # Round 1: only 1 canary review launches across the shared pool.
                self.run_supervisor_round(config, runtime, launched)
                self.assertEqual(runtime["account_pool_runtime"]["claude_main"]["state"], "recovering")
                self.assertEqual(runtime["account_pool_runtime"]["claude_main"]["effective_concurrency"], 1)

                pairs = self.launched_pairs(config, launched)
                self.assertEqual(len(pairs), 1)
                self.assertIn(
                    pairs[0],
                    {
                        (self.TASK_A, self.REVIEWER_A, "review_ready_dispatch"),
                        (self.TASK_B, self.REVIEWER_B, "review_ready_dispatch"),
                    },
                )
                self.assertNotIn(self.FORMER_REVIEWER, {p[1] for p in pairs})

                (worker,) = runtime["workers"].values()
                self.assertEqual(worker["status"], "running")
                self.assertEqual(worker["account_pool"], "claude_main")
                self.assertEqual(worker["dispatched_pool_state"], "recovering")
                self.assertIs(worker["is_canary"], True)

                admitted_task = pairs[0][0]
                waiting_task = self.TASK_B if admitted_task == self.TASK_A else self.TASK_A
                waiting_reviewer = self.REVIEWER_B if admitted_task == self.TASK_A else self.REVIEWER_A

                # Round 2 (consecutive tick) + Round 3 (simulated restart replay): no duplicates, waiting card preserved.
                self.run_supervisor_round(config, runtime, launched)
                restarted = json.loads(json.dumps(runtime))
                for watcher_key in ("initialized_at", "tasks", "pending_handoff_keys", "seen_event_keys"):
                    restarted.pop(watcher_key, None)
                self.run_supervisor_round(config, restarted, launched, replay=True)

                self.assertEqual(self.launched_pairs(config, launched), pairs)
                final_state = ai_status.load_state()
                waiting_record = self.task_of(final_state, waiting_task)
                self.assertEqual(waiting_record["status"], "review")
                self.assertEqual(waiting_record["reviewer"], waiting_reviewer)
                self.assertEqual(
                    waiting_record["review_submission"]["remote_sha"],
                    head_b if waiting_task == self.TASK_B else head_a,
                )
                queued_targets = {
                    e.get("target_display_name") for e in runtime_state.load_event_queue(config)
                }
                self.assertNotIn(self.FORMER_REVIEWER, queued_targets)

    # ------------------------------------------------------------------
    # 2. Simultaneous queued contention on shared recovering pool
    # ------------------------------------------------------------------

    def test_contention_with_simultaneous_queued_events_admits_one_and_never_duplicates(self) -> None:
        head_a, _ = self.create_submitted_review(self.TASK_A, self.PR_A)
        head_b, _ = self.create_submitted_review(self.TASK_B, self.PR_B)
        self.run_cli("Orchestrator", "assign", self.TASK_A, self.OWNER, self.REVIEWER_A, "Transfer A")
        state = self.run_cli("Orchestrator", "assign", self.TASK_B, self.OWNER, self.REVIEWER_B, "Transfer B")

        config = self.runtime_config(watch_handoffs=False)
        runtime = runtime_state.load_runtime_state(config)
        self.seed_recovering_claude_pool(runtime, mode="recovering")

        task_map = {t["id"]: t for t in state["tasks"]}
        for task_id, target in ((self.TASK_A, self.REVIEWER_A), (self.TASK_B, self.REVIEWER_B)):
            event = supervisor.build_dispatch_event(task_map[task_id], target, "review_ready_dispatch", task_map)
            self.assertTrue(supervisor.queue_dispatch_event_safely(config, event))

        launched: list[Any] = []
        self.run_supervisor_round(config, runtime, launched)
        self.run_supervisor_round(config, runtime, launched)

        pairs = self.launched_pairs(config, launched)
        self.assertEqual(len(pairs), 1)
        admitted_task = pairs[0][0]
        waiting_task = self.TASK_B if admitted_task == self.TASK_A else self.TASK_A

        queue_records = runtime.get("queue", {}).get("events", {})
        by_task_status = {
            ev["task_id"]: queue_records.get(ev["event_id"], {}).get("status")
            for ev in runtime_state.load_event_queue(config)
            if ev.get("task_id") in {self.TASK_A, self.TASK_B}
        }
        self.assertEqual(by_task_status[admitted_task], "started")
        self.assertEqual(by_task_status[waiting_task], "pending")

        after_state = ai_status.load_state()
        self.assertEqual(self.task_of(after_state, self.TASK_A)["review_submission"]["remote_sha"], head_a)
        self.assertEqual(self.task_of(after_state, self.TASK_B)["review_submission"]["remote_sha"], head_b)
        self.assertEqual(self.task_of(after_state, waiting_task)["status"], "review")

    # ------------------------------------------------------------------
    # 3. Negative cases: unproven handoffs & drifted heads stay unsettled
    # ------------------------------------------------------------------

    def test_unproven_and_head_drifted_old_handoffs_stay_unsettled_and_never_wake_former_reviewer(self) -> None:
        with self.subTest(case="rotated_submission_log"):
            self.fresh()
            _, sent_a = self.create_submitted_review(self.TASK_A, self.PR_A)
            _, sent_b = self.create_submitted_review(self.TASK_B, self.PR_B)

            # Rotate away TASK_A's review_submission audit event from ai-activity-log.jsonl.
            remaining_logs = [
                entry
                for entry in ai_status.load_logs()
                if not (entry.get("type") == "review_submission" and entry.get("task_id") == self.TASK_A)
            ]
            ai_status.LOG_FILE.write_text(
                "".join(json.dumps(entry, ensure_ascii=False) + "\n" for entry in remaining_logs),
                encoding="utf-8",
            )

            with contextlib.redirect_stdout(io.StringIO()) as out:
                self.run_cli("Orchestrator", "assign", self.TASK_A, self.OWNER, self.REVIEWER_A, "Transfer A")
            state = self.run_cli("Orchestrator", "assign", self.TASK_B, self.OWNER, self.REVIEWER_B, "Transfer B")

            # Unproven handoff on TASK_A cannot be silently settled; TASK_B settles cleanly.
            self.assertEqual(self.task_handoffs(state, self.TASK_A), [sent_a])
            self.assertEqual(self.task_handoffs(state, self.TASK_B, status="pending"), [])
            self.assertEqual(self.task_handoffs(state, self.TASK_B, status="done")[0]["to"], sent_b["to"])

            assign_a_log = [
                e for e in ai_status.load_logs() if e.get("type") == "assign" and e.get("task_id") == self.TASK_A
            ][-1]
            self.assertNotIn("superseded_handoffs", assign_a_log)
            (reported,) = assign_a_log["unproven_handoffs"]
            self.assertIn("holds 0 review submissions", reported["reason"])
            self.assertIn(reported["reason"], out.getvalue())

            config = self.runtime_config(watch_handoffs=True)
            runtime = runtime_state.load_runtime_state(config)
            self.seed_recovering_claude_pool(runtime, mode="recovering")
            launched: list[Any] = []
            self.run_supervisor_round(config, runtime, launched)
            self.run_supervisor_round(config, runtime, launched)

            pairs = self.launched_pairs(config, launched)
            self.assertEqual(len(pairs), 1)
            self.assertNotIn(self.FORMER_REVIEWER, {p[1] for p in pairs})
            self.assertEqual(self.task_handoffs(ai_status.load_state(), self.TASK_A), [sent_a])

        with self.subTest(case="unrecorded_pending_handoff"):
            self.fresh()
            self.run_cli("Orchestrator", "assign", self.TASK_A, self.OWNER, self.FORMER_REVIEWER, "Initial A")
            self._keep_only_test_tasks()
            stray = {
                "task_id": self.TASK_A,
                "from": self.OWNER,
                "to": self.FORMER_REVIEWER,
                "message": "Unrecorded handoff",
                "status": "pending",
                "created_at": "2026-12-17T14:50:00Z",
            }
            board = ai_status.load_state()
            board["handoffs"].append(dict(stray))
            ai_status.save_state(board)

            state = self.run_cli("Orchestrator", "assign", self.TASK_A, self.OWNER, self.REVIEWER_A, "Transfer A")
            self.assertEqual(self.task_handoffs(state, self.TASK_A), [stray])
            assign_log = ai_status.load_logs()[-1]
            self.assertNotIn("superseded_handoffs", assign_log)
            self.assertIn("no recorded role transfer", assign_log["unproven_handoffs"][0]["reason"])

            config = self.runtime_config(watch_handoffs=True)
            runtime = runtime_state.load_runtime_state(config)
            launched: list[Any] = []
            self.run_supervisor_round(config, runtime, launched)
            self.run_supervisor_round(config, runtime, launched)
            self.assertNotIn(self.FORMER_REVIEWER, {p[1] for p in self.launched_pairs(config, launched)})

        with self.subTest(case="remote_head_drifted"):
            self.fresh()
            head_a, sent_a = self.create_submitted_review(self.TASK_A, self.PR_A)
            head_b, _ = self.create_submitted_review(self.TASK_B, self.PR_B)
            drifted_head = "2" * 40
            self.remote_heads[self.TASK_A] = drifted_head

            with contextlib.redirect_stdout(io.StringIO()) as out:
                self.run_cli("Orchestrator", "assign", self.TASK_A, self.OWNER, self.REVIEWER_A, "Transfer A")
            state = self.run_cli("Orchestrator", "assign", self.TASK_B, self.OWNER, self.REVIEWER_B, "Transfer B")

            # Drifted head on TASK_A keeps its handoff pending and reports exact SHA mismatch.
            self.assertEqual(self.task_handoffs(state, self.TASK_A), [sent_a])
            self.assertEqual(self.task_handoffs(state, self.TASK_B, status="pending"), [])
            assign_a_log = [
                e for e in ai_status.load_logs() if e.get("type") == "assign" and e.get("task_id") == self.TASK_A
            ][-1]
            self.assertNotIn("superseded_handoffs", assign_a_log)
            (reported,) = assign_a_log["unproven_handoffs"]
            self.assertIn(drifted_head[:12], reported["reason"])
            self.assertIn(head_a[:12], reported["reason"])
            self.assertIn(reported["reason"], out.getvalue())

            config = self.runtime_config(watch_handoffs=True)
            runtime = runtime_state.load_runtime_state(config)
            self.seed_recovering_claude_pool(runtime, mode="recovering")
            launched: list[Any] = []
            self.run_supervisor_round(config, runtime, launched)
            self.run_supervisor_round(config, runtime, launched)

            # Only independent, head-matched TASK_B (Claude2) launches once; TASK_A never launches.
            self.assertEqual(
                self.launched_pairs(config, launched),
                [(self.TASK_B, self.REVIEWER_B, "review_ready_dispatch")],
            )
            self.assertEqual(self.task_of(ai_status.load_state(), self.TASK_B)["review_submission"]["remote_sha"], head_b)

    # ------------------------------------------------------------------
    # 4. Negative cases: author / same-pool self-review refused
    # ------------------------------------------------------------------

    def test_author_cannot_self_review_via_assign_or_source_author_transfer(self) -> None:
        with self.subTest(case="owner_and_same_pool_assign_refused"):
            self.run_cli("Orchestrator", "assign", self.TASK_A, self.OWNER, self.FORMER_REVIEWER, "Initial")
            self._keep_only_test_tasks()
            status_before = ai_status.STATUS_FILE.read_bytes()
            log_before = ai_status.LOG_FILE.read_bytes()
            for owner, reviewer in (
                (self.OWNER, self.OWNER),
                (self.OWNER, "Antigravity4"),
                (self.REVIEWER_A, self.REVIEWER_B),
            ):
                with self.assertRaises(SystemExit):
                    with mock.patch.dict(os.environ, {"AI_NAME": "Orchestrator"}, clear=False):
                        ai_status.main(["ai_status.py", "assign", self.TASK_A, owner, reviewer, "Self review"])
                self.assertEqual(ai_status.STATUS_FILE.read_bytes(), status_before)
                self.assertEqual(ai_status.LOG_FILE.read_bytes(), log_before)

        for candidate_reviewer in (self.REVIEWER_A, self.REVIEWER_B):
            with self.subTest(case="source_author_and_same_pool_alias", reviewer=candidate_reviewer):
                self.fresh()
                # TASK_A is owned/finalized by Antigravity2, but its real Git source commit is by Claude.
                _, sent_a = self.create_submitted_review(
                    self.TASK_A,
                    self.PR_A,
                    owner=self.OWNER,
                    source_author=self.REVIEWER_A,
                    reviewer=self.FORMER_REVIEWER,
                )
                # TASK_B is genuinely authored & owned by Antigravity2 and transferred cleanly to Codex.
                _, sent_b = self.create_submitted_review(
                    self.TASK_B,
                    self.PR_B,
                    owner=self.OWNER,
                    source_author=self.OWNER,
                    reviewer=self.FORMER_REVIEWER,
                )

                with contextlib.redirect_stdout(io.StringIO()) as out:
                    self.run_cli(
                        "Orchestrator", "assign", self.TASK_A, self.OWNER, candidate_reviewer, "Non-independent A"
                    )
                state = self.run_cli("Orchestrator", "assign", self.TASK_B, self.OWNER, "Codex", "Valid transfer B")

                # TASK_A's old handoff stays pending because candidate shares claude_main with source author Claude.
                self.assertEqual(self.task_handoffs(state, self.TASK_A), [sent_a])
                self.assertEqual(self.task_handoffs(state, self.TASK_B, status="pending"), [])
                self.assertEqual(self.task_handoffs(state, self.TASK_B, status="done")[0]["to"], sent_b["to"])

                assign_a_log = [
                    e for e in ai_status.load_logs() if e.get("type") == "assign" and e.get("task_id") == self.TASK_A
                ][-1]
                self.assertNotIn("superseded_handoffs", assign_a_log)
                (reported,) = assign_a_log["unproven_handoffs"]
                self.assertIn("source author", reported["reason"])
                self.assertIn(reported["reason"], out.getvalue())

                config = self.runtime_config(watch_handoffs=True, reviewer_failover=False)
                task_a = self.task_of(state, self.TASK_A)
                task_map = {t["id"]: t for t in state["tasks"]}
                self.assertIsNotNone(
                    dispatch_policy.review_source_block_reason(config, task_a, candidate_reviewer)
                )
                self.assertFalse(
                    supervisor.is_task_review_dispatch_eligible(config, task_a, candidate_reviewer)
                )

                # Even if a review_ready_dispatch event for the source author (or alias)
                # reaches the queue directly, process_queue/stale_dispatch_skip_message
                # refuses to launch it without mutating the assignment.
                forged_event = supervisor.build_dispatch_event(
                    task_a, candidate_reviewer, "review_ready_dispatch", task_map
                )
                self.assertIsNotNone(
                    supervisor.stale_dispatch_skip_message(config, forged_event, task_map)
                )
                self.assertTrue(supervisor.queue_dispatch_event_safely(config, forged_event))
                direct_runtime = runtime_state.load_runtime_state(config)
                direct_launched: list[Any] = []
                with (
                    mock.patch.object(
                        supervisor,
                        "provider_auth_identity_hash",
                        side_effect=lambda _cfg, name: self._AUTH_IDENTITIES.get(str(name or "").lower()),
                    ),
                    mock.patch.object(supervisor, "provider_runtime_config_block_reason", return_value=None),
                    mock.patch.object(supervisor, "scan_live_worker_pids_by_agent", return_value={}),
                    mock.patch.object(supervisor, "prepare_worker_workspace", return_value=(True, None)),
                    mock.patch.object(supervisor, "launch_protection_refusal", return_value=None),
                    mock.patch.object(
                        supervisor,
                        "build_adapter",
                        return_value=mock.Mock(deliver=direct_launched.append),
                    ),
                ):
                    supervisor.process_queue(config, direct_runtime, self._provider_report(config))
                self.assertEqual(direct_launched, [])
                supervisor.prune_event_queue(config, direct_runtime)

                # Full supervisor rounds never allow Claude/Claude2 to self-review TASK_A;
                # native integrity reconciliation moves TASK_A off claude_main onto an independent pool.
                runtime = runtime_state.load_runtime_state(config)
                self.seed_recovering_claude_pool(runtime, mode="recovering")
                launched: list[Any] = []
                self.run_supervisor_round(config, runtime, launched)
                self.run_supervisor_round(config, runtime, launched)

                pairs = self.launched_pairs(config, launched)
                task_a_reviewers = [rev for tid, rev, _ in pairs if tid == self.TASK_A]
                self.assertNotIn(self.REVIEWER_A, task_a_reviewers)
                self.assertNotIn(self.REVIEWER_B, task_a_reviewers)
                self.assertIn((self.TASK_B, "Codex", "review_ready_dispatch"), pairs)
                integrity_logs = [
                    e
                    for e in ai_status.load_logs()
                    if e.get("type") == "task_assignment_integrity_repaired" and e.get("task_id") == self.TASK_A
                ]
                self.assertTrue(integrity_logs)
                self.assertIn("reviewer_shares_source_account_pool", integrity_logs[-1]["issues"])


if __name__ == "__main__":
    unittest.main()
