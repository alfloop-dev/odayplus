#!/usr/bin/env python3
from __future__ import annotations

import contextlib
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from itertools import product
from pathlib import Path
from typing import Any
from unittest import mock

THIS_DIR = Path(__file__).resolve().parent
SCRIPTS_DIR = THIS_DIR.parent / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import ai_status
import dispatch_engine
import dispatch_policy
import runtime_state
import status_transition
import supervisor
import task_archive
import watch_events
import worker_failure_policy
import worker_workspace
from adapters.base import DeliveryResult

# The compatibility scope injector can copy a supervisor test double back into
# worker_workspace. Keep the implementation before any test installs one.
_PREPARE_WORKSPACE = worker_workspace.prepare_worker_workspace
_GIT_COMMIT_OID = worker_workspace._git_commit_oid
_LAUNCH_PROTECTION_REFUSAL = worker_workspace.launch_protection_refusal


class WatcherBookkeepingTests(unittest.TestCase):
    def test_execution_prompts_require_durable_owner_and_reviewer_transitions(self) -> None:
        base = {
            "schema": {},
            "branch_workflow": {"dev_branch": "dev", "task_branch_prefix": "task/"},
            "agents": {
                "antigravity4": {"id": "antigravity4", "display_name": "Antigravity4", "wake_template": ".orchestrator/templates/wakeup.txt"},
                "codex6": {"id": "codex6", "display_name": "Codex6", "wake_template": ".orchestrator/templates/wakeup.txt"},
            },
        }
        owner_event = {
            "task_id": "ODP-PROMPT-001",
            "reason": "owned_in_progress_dispatch",
            "context_files": ["AI_COLLABORATION_GUIDE.md"],
            "task": {"artifacts": []},
        }
        reviewer_event = {
            "task_id": "ODP-PROMPT-002",
            "reason": "review_ready_dispatch",
            "context_files": ["AI_COLLABORATION_GUIDE.md"],
            "task": {"artifacts": []},
        }
        finalize_event = {
            "task_id": "ODP-PROMPT-003",
            "reason": "owned_finalize_dispatch",
            "context_files": ["AI_COLLABORATION_GUIDE.md"],
            "task": {"artifacts": [], "status": "review_approved"},
        }
        owner_message = watch_events.render_wakeup_message(base, owner_event, "antigravity4")
        reviewer_message = watch_events.render_wakeup_message(base, reviewer_event, "codex6")
        finalize_message = watch_events.render_wakeup_message(base, finalize_event, "antigravity4")
        self.assertIn("delivery_toolchain/git/task_finalize.sh", owner_message)
        self.assertIn("不得直接 handoff／re_review", owner_message)
        self.assertIn("no-progress failure", owner_message)
        self.assertIn("必須做出可稽核的 review 決定", reviewer_message)
        self.assertIn("讓 task 留在 review", reviewer_message)
        self.assertIn('pre_review "ODP-PROMPT-002"', reviewer_message)
        self.assertIn("只有同一 SHA 的 CI 全部通過後才可 approve", reviewer_message)
        self.assertIn("預期審查分支或 exact submitted head", reviewer_message)
        self.assertIn("審查工作區為唯讀核對", reviewer_message)
        self.assertIn("未綁定 submitted SHA", reviewer_message)
        self.assertIn("git diff <canonical-source-base>...HEAD", reviewer_message)
        self.assertIn("git show", reviewer_message)
        self.assertIn("禁止以 `git archive`", reviewer_message)
        self.assertIn("不得共用可寫暫存", reviewer_message)
        self.assertNotIn("禁止以 `git archive`", owner_message)
        self.assertNotIn("禁止以 `git archive`", finalize_message)
        status_review_msg = watch_events.render_wakeup_message(
            base,
            {
                "task_id": "ODP-PROMPT-004",
                "reason": "status:review",
                "context_files": ["AI_COLLABORATION_GUIDE.md"],
                "task": {"artifacts": [], "review_head": "a" * 40},
            },
            "codex6",
        )
        self.assertIn("a" * 40, status_review_msg)
        self.assertIn("重用已核實的唯讀工作樹", status_review_msg)
        self.assertIn(f"git show {'a' * 40}:<path>", status_review_msg)
        self.assertIn(f"git diff <canonical-source-base>...{'a' * 40}", status_review_msg)
        self.assertNotIn("git diff origin/dev...", status_review_msg)
        self.assertIn("若送審 SHA 與先前不同", status_review_msg)
        with_range_msg = watch_events.render_wakeup_message(
            base,
            {
                "task_id": "ODP-PROMPT-005",
                "reason": "review_ready_dispatch",
                "context_files": ["AI_COLLABORATION_GUIDE.md"],
                "task": {
                    "artifacts": [],
                    "review_head": "b" * 40,
                    "review_submission": {
                        "remote_sha": "b" * 40,
                        "source_base": "c" * 40,
                        "source_head": "b" * 40,
                    },
                },
            },
            "codex6",
        )
        self.assertIn(f"git diff {'c' * 40}...{'b' * 40}", with_range_msg)
        self.assertNotIn("git diff origin/dev...", with_range_msg)
        self.assertIn("immutable finalize dispatch", finalize_message)
        self.assertIn("不可 merge、rebase", finalize_message)
        self.assertIn("PR 尚未 merge 就保持 review_approved", finalize_message)
        self.assertIn("明確禁止執行 pytest、npm test、build、lint、security scan 與 E2E 等驗證命令", finalize_message)
        self.assertIn("僅讀取 exact approved head 的 PR、CI 與 receipt 證據，不得重跑測試", finalize_message)
        self.assertNotIn("delivery_toolchain/git/task_finalize.sh 推送", finalize_message)
        for msg in (owner_message, reviewer_message, finalize_message):
            self.assertIn("亦禁止直接依賴本機工作樹檔案判斷 repo 現況", msg)
            self.assertIn("git show origin/dev:<path>", msg)

    def test_merged_pr_review_wakeup_uses_source_range_not_empty_origin_dev_diff(self) -> None:
        with tempfile.TemporaryDirectory() as td_s:
            td = Path(td_s)
            repo = td / "repo"
            remote = td / "origin.git"
            repo.mkdir()
            git_env = {
                **os.environ,
                "GIT_AUTHOR_NAME": "Test",
                "GIT_AUTHOR_EMAIL": "test@example.com",
                "GIT_COMMITTER_NAME": "Test",
                "GIT_COMMITTER_EMAIL": "test@example.com",
            }

            def git(*args: str) -> str:
                return subprocess.run(
                    ["git", "-C", str(repo), *args],
                    check=True, capture_output=True, text=True, env=git_env,
                ).stdout.strip()

            subprocess.run(["git", "init", "--bare", "-b", "dev", str(remote)], check=True, capture_output=True, env=git_env)
            git("init", "-b", "dev")
            (repo / "app.py").write_text("base\n", encoding="utf-8")
            git("add", ".")
            git("commit", "-q", "-m", "base")
            source_base = git("rev-parse", "HEAD")
            git("checkout", "-q", "-b", "task/T-MERGED")
            (repo / "app.py").write_text("merged-feature\n", encoding="utf-8")
            git("commit", "-q", "-am", "merged feature")
            source_head = git("rev-parse", "HEAD")
            git("checkout", "-q", "dev")
            git("merge", "-q", "--no-ff", "task/T-MERGED", "-m", "merge task/T-MERGED")
            git("remote", "add", "origin", str(remote))
            git("push", "-q", "origin", "dev")

            # Confirm git diff origin/dev...source_head is empty after merge.
            self.assertEqual(git("diff", f"origin/dev...{source_head}"), "")

            cfg = {
                "schema": {
                    "tasks_path": "tasks",
                    "handoffs_path": "handoffs",
                    "task_id_field": "id",
                    "status_field": "status",
                    "assignee_field": "owner",
                    "reviewer_field": "reviewer",
                    "summary_fields": ["id", "status", "owner", "reviewer"],
                },
                "watcher": {"recent_terminal_limit": 5},
                "events": {"review_statuses": ["review"], "pending_handoff_statuses": ["pending"]},
                "branch_workflow": {"dev_branch": "dev", "task_branch_prefix": "task/"},
                "agents": {
                    "codex6": {"id": "codex6", "display_name": "Codex6", "wake_template": ".orchestrator/templates/wakeup.txt"},
                },
            }
            status_doc = {
                "updated_at": "2027-01-01T00:00:00Z",
                "tasks": [
                    {
                        "id": "T-MERGED",
                        "status": "review",
                        "owner": "Antigravity",
                        "reviewer": "Codex6",
                        "review_submission": {
                            "remote_sha": source_head,
                            "source_base": source_base,
                            "source_head": source_head,
                        },
                    }
                ],
                "handoffs": [],
            }
            with mock.patch.object(watch_events, "recent_terminal_summaries", return_value=[]), \
                 mock.patch.object(watch_events.runtime_ai_status, "current_pre_review", return_value=None):
                snap = watch_events.build_snapshot(cfg, status_doc)
            task_snap = snap["tasks"]["T-MERGED"]
            self.assertEqual(task_snap["source_base"], source_base)
            self.assertEqual(task_snap["source_head"], source_head)
            msg = watch_events.render_wakeup_message(
                cfg,
                {"task_id": "T-MERGED", "reason": "review_ready_dispatch", "task": task_snap},
                "codex6",
            )
            self.assertNotIn("git diff origin/dev...", msg)
            expected_cmd = f"git diff {source_base}...{source_head}"
            self.assertIn(expected_cmd, msg)
            diff_out = git("diff", f"{source_base}...{source_head}")
            self.assertIn("+merged-feature", diff_out)

    def test_wakeup_prompt_stale_worktree_guardrail_applies_universally(self) -> None:
        base = {
            "schema": {},
            "branch_workflow": {"dev_branch": "dev", "task_branch_prefix": "task/"},
            "agents": {
                "antigravity4": {"id": "antigravity4", "display_name": "Antigravity4", "wake_template": ".orchestrator/templates/wakeup.txt"},
            },
        }
        reasons = [
            "owned_ready_dispatch",
            "owned_in_progress_dispatch",
            "review_ready_dispatch",
            "owned_finalize_dispatch",
        ]
        for reason in reasons:
            with self.subTest(reason=reason):
                event = {
                    "task_id": "ODP-GUARDRAIL-001",
                    "reason": reason,
                    "context_files": ["AI_COLLABORATION_GUIDE.md"],
                    "task": {"artifacts": []},
                }
                msg = watch_events.render_wakeup_message(base, event, "antigravity4")
                self.assertIn("PANTHEON_STATUS_ROOT", msg)
                self.assertIn("禁止從隔離 worktree 執行", msg)
                self.assertIn("亦禁止直接依賴本機工作樹檔案判斷 repo 現況", msg)
                self.assertIn("git show origin/dev:<path>", msg)
                self.assertIn("stale branch code", msg)

    def test_nonmutating_owner_dispatch_prohibits_empty_pr_and_recommends_supersede(self) -> None:
        base = {
            "schema": {},
            "branch_workflow": {"dev_branch": "dev", "task_branch_prefix": "task/"},
            "agents": {
                "antigravity4": {"id": "antigravity4", "display_name": "Antigravity4", "wake_template": ".orchestrator/templates/wakeup.txt"},
            },
        }
        for flag in (False, "false"):
            with self.subTest(mutates_canonical=flag):
                nonmutating_event = {
                    "task_id": "ODP-NONMUTATING-001",
                    "reason": "owned_ready_dispatch",
                    "context_files": ["AI_COLLABORATION_GUIDE.md"],
                    "task": {"artifacts": [], "mutates_canonical": flag},
                }
                message = watch_events.render_wakeup_message(base, nonmutating_event, "antigravity4")
                self.assertIn("non-mutating", message)
                self.assertIn("mutates_canonical=false", message)
                self.assertIn("明確禁止建立空 PR", message)
                self.assertIn("commit", message)
                self.assertIn("task_finalize.sh", message)
                self.assertIn("不必要的測試", message)
                self.assertIn("supersede", message)
                self.assertIn('supersede ODP-NONMUTATING-001 "<checkpoint message>"', message)
                self.assertIn("不執行 `./delivery_toolchain/git/task_start.sh`", message)
                self.assertNotIn("delivery_toolchain/git/task_finalize.sh 推送", message)
                self.assertNotIn("不得直接 handoff／re_review", message)
                self.assertNotIn("優先使用 `./delivery_toolchain/git/task_start.sh", message)

        in_progress_nonmutating_event = {
            "task_id": "ODP-NONMUTATING-002",
            "reason": "owned_in_progress_dispatch",
            "context_files": ["AI_COLLABORATION_GUIDE.md"],
            "task": {"artifacts": [], "mutates_canonical": False},
        }
        in_progress_message = watch_events.render_wakeup_message(base, in_progress_nonmutating_event, "antigravity4")
        self.assertIn("non-mutating", in_progress_message)
        self.assertIn("明確禁止建立空 PR", in_progress_message)
        self.assertIn("supersede", in_progress_message)
        self.assertNotIn("delivery_toolchain/git/task_finalize.sh 推送", in_progress_message)

        mutating_event = {
            "task_id": "ODP-MUTATING-001",
            "reason": "owned_ready_dispatch",
            "context_files": ["AI_COLLABORATION_GUIDE.md"],
            "task": {"artifacts": [], "mutates_canonical": True},
        }
        mutating_message = watch_events.render_wakeup_message(base, mutating_event, "antigravity4")
        self.assertIn("delivery_toolchain/git/task_finalize.sh 推送", mutating_message)
        self.assertIn("./delivery_toolchain/git/task_start.sh", mutating_message)
        self.assertIn("不得直接 handoff／re_review", mutating_message)
        self.assertNotIn("mutates_canonical=false", mutating_message)
        self.assertNotIn("supersede", mutating_message)

    def test_run_scan_is_noop_when_runtime_enqueue_disabled(self) -> None:
        config = {
            "schema": {
                "tasks_path": "tasks",
                "task_id_field": "id",
                "status_field": "status",
                "assignee_field": "owner",
                "reviewer_field": "reviewer",
                "handoffs_path": "handoffs",
            },
            "events": {
                "enqueue_runtime_events": False,
                "review_statuses": ["review"],
                "pending_handoff_statuses": ["pending"],
            },
            "watcher": {"max_seen_events": 2000},
        }
        state = {
            "initialized_at": "2026-04-06T09:00:00Z",
            "last_scan_at": "2026-04-06T09:00:00Z",
            "tasks": {
                "P3-001": {
                    "id": "P3-001",
                    "status": "in_progress",
                    "owner": "Claude",
                    "reviewer": "Codex",
                }
            },
            "pending_handoff_keys": [],
            "seen_event_keys": {},
        }
        status = {
            "tasks": [
                {
                    "id": "P3-001",
                    "status": "review",
                    "owner": "Claude",
                    "reviewer": "Codex",
                }
            ],
            "handoffs": [],
        }

        with (
            mock.patch.object(watch_events, "load_status", return_value=status),
            mock.patch.object(watch_events, "recent_terminal_summaries", return_value=[{"task_id": "OPS-001"}]),
            mock.patch.object(watch_events, "queue_delivery_event", side_effect=AssertionError("watcher should not queue runtime events")),
            mock.patch.object(watch_events, "save_runtime_state"),
        ):
            changed = watch_events.run_scan(config, state, replay=False)

        self.assertFalse(changed)
        self.assertEqual(state["tasks"]["P3-001"]["status"], "in_progress")
        self.assertNotIn("recent_terminal_tasks", state)
        self.assertEqual(state["pending_handoff_keys"], [])
        self.assertEqual(state["last_scan_at"], "2026-04-06T09:00:00Z")

    def test_wakeup_prompt_includes_test_completion_guidance_for_all_providers(self) -> None:
        base = {
            "schema": {},
            "branch_workflow": {"dev_branch": "dev", "task_branch_prefix": "task/"},
            "agents": {
                "antigravity4": {"id": "antigravity4", "display_name": "Antigravity4", "wake_template": ".orchestrator/templates/wakeup.txt"},
                "claude2": {"id": "claude2", "display_name": "Claude2", "wake_template": ".orchestrator/templates/wakeup.txt"},
                "codex6": {"id": "codex6", "display_name": "Codex6", "wake_template": ".orchestrator/templates/wakeup.txt"},
            },
        }
        for agent_id in ("antigravity4", "claude2", "codex6"):
            for reason in ("owned_ready_dispatch", "owned_in_progress_dispatch"):
                with self.subTest(agent=agent_id, reason=reason):
                    event = {
                        "task_id": "ODP-TEST-GUIDE-001",
                        "reason": reason,
                        "context_files": ["AI_COLLABORATION_GUIDE.md"],
                        "task": {"artifacts": []},
                    }
                    message = watch_events.render_wakeup_message(base, event, agent_id)
                    self.assertIn("測試執行與完成判定規範（僅在任務允許驗證時啟動測試）", message)
                    self.assertIn("原工具 terminal status 與 exit code", message)
                    self.assertIn("原背景 job handle 完成收據", message)
                    self.assertIn("同一個 shell child 可使用啟動時捕捉的 PID 執行 `wait` 並保存 exit code", message)
                    self.assertIn("禁止用等待 passed 摘要的 grep 迴圈", message)
                    self.assertIn("pgrep -f", message)
                    self.assertIn("kill -0", message)
                    self.assertIn("自身 wait shell", message)
                    self.assertIn("區分程序結束與 exit 成功", message)
                    self.assertIn("缺少摘要或測試 count 不代表程序仍在執行", message)
                    self.assertIn("讀取既有 log 或 JUnit", message)
                    self.assertIn("不得只為統計 count 重跑測試", message)
                    self.assertIn("退出收據不足或丟失時應回報狀態未知", message)
                    self.assertIn("不得冒充成功", message)
                    self.assertIn("不得無限等待", message)
                    self.assertIn("合理且單次的 diagnostic grep 或 process 狀態查詢不受此限", message)

        finalize_event = {
            "task_id": "ODP-FINALIZE-001",
            "reason": "owned_finalize_dispatch",
            "context_files": ["AI_COLLABORATION_GUIDE.md"],
            "task": {"artifacts": [], "status": "review_approved"},
        }
        finalize_msg = watch_events.render_wakeup_message(base, finalize_event, "antigravity4")
        self.assertIn("明確禁止執行 pytest、npm test、build、lint、security scan 與 E2E 等驗證命令", finalize_msg)
        self.assertIn("僅讀取 exact approved head 的 PR、CI 與 receipt 證據，不得重跑測試", finalize_msg)
        self.assertIn("測試執行與完成判定規範（僅在任務允許驗證時啟動測試）", finalize_msg)

        nonmutating_event = {
            "task_id": "ODP-NONMUTATING-003",
            "reason": "owned_ready_dispatch",
            "context_files": ["AI_COLLABORATION_GUIDE.md"],
            "task": {"artifacts": [], "mutates_canonical": False},
        }
        nonmutating_msg = watch_events.render_wakeup_message(base, nonmutating_event, "antigravity4")
        self.assertIn("明確禁止執行 pytest、npm test、build、lint、security scan 與 E2E 等不必要的測試或驗證命令", nonmutating_msg)
        self.assertIn("測試執行與完成判定規範（僅在任務允許驗證時啟動測試）", nonmutating_msg)


_STATUS_ROOT_PATHS = {
    ai_status: {
        "STATUS_ROOT": "", "STATUS_FILE": "ai-status.json", "LOG_FILE": "ai-activity-log.jsonl",
        "CURRENT_WORK_FILE": "current-work.md", "DOCS_SITE_DIR": "docs-site",
        "CONFIG_FILE": ".orchestrator/config.json",
        "STATUS_ROOT_CONFIG_LOCAL_FILE": ".orchestrator/config.local.json",
        "PLANNING_STATE_FILE": ".orchestrator/planning-state.json",
        "ORCHESTRATOR_STATE_FILE": ".orchestrator/state.json",
        "APPROVAL_QUEUE_FILE": ".orchestrator/approval-queue.json",
        "DASHBOARD_BUNDLE_FILE": "dashboard-bundle.json", "ARCHIVE_TASKS_DIR": "ai-task-archive/tasks",
    },
    task_archive: {
        "STATUS_ROOT": "", "ARCHIVE_DIR": "ai-task-archive", "ARCHIVE_TASKS_DIR": "ai-task-archive/tasks",
        "ARCHIVE_INDEX_FILE": "ai-task-archive/index.json",
    },
}


class QueuedNotificationAfterReassignmentTests(unittest.TestCase):
    """A review or handoff wake queued before `assign` follows the board at launch.

    The assignment is the real CLI command, the events come from the real watcher
    into the real queue file, and each tick runs the supervisor's own stages in
    `run_once` order. Only the boundary is replaced: no worktree is prepared and
    no process is spawned or signalled, so `launched` is what would have run.
    """

    TASK, OTHER = "ODP-STALE-NOTIFY-001", "ODP-STALE-NOTIFY-002"
    OWNER, OLD, NEW = "Antigravity4", "Codex2", "Codex"
    HEAD = "a" * 40
    WATCHER_STATE = ("initialized_at", "tasks", "pending_handoff_keys", "seen_event_keys")

    def setUp(self) -> None:
        temp = tempfile.TemporaryDirectory(prefix="watch-events-reassign-")
        self.addCleanup(temp.cleanup)
        root = Path(temp.name).resolve()
        (root / ".orchestrator").mkdir()
        example = str(THIS_DIR / "config.example.json")
        patches = [mock.patch.dict(os.environ, {
            "ORCH_STATUS_ROOT": str(root), "PANTHEON_STATUS_ROOT": str(root),
            "ORCH_CONFIG_PATH": example, "PANTHEON_CONFIG_PATH": example,
        })]
        for module, paths in _STATUS_ROOT_PATHS.items():
            patches += [mock.patch.object(module, name, root / path) for name, path in paths.items()]
        patches += [
            mock.patch.object(ai_status, name)
            for name in ("emit_status_checks_for_changed_tasks", "reconcile_status_check_outbox")
        ]
        patches += [
            mock.patch.object(module, "sync_status_pipeline", side_effect=lambda *_a, **_k: self.sync())
            for module in (supervisor, status_transition)
        ]
        # The submitted head is synthetic: no remote branch, pull request or Git
        # range backs it, so only those three readers are stood in for.
        patches += [
            mock.patch.object(ai_status, "resolve_task_sha", return_value=self.HEAD),
            mock.patch.object(ai_status, "resolve_task_checkout_sha", return_value=self.HEAD),
            mock.patch.object(ai_status, "task_pr_ci_status", return_value=("OPEN", "success")),
            mock.patch.object(
                dispatch_policy, "immutable_review_source_authors",
                side_effect=lambda _config, _task, submission: (tuple(submission["source_authors"]), None),
            ),
        ]
        patches += [
            mock.patch.object(supervisor, "prepare_worker_workspace", side_effect=self.prepare_workspace),
            mock.patch.object(
                supervisor, "launch_protection_refusal",
                side_effect=lambda config, task, metadata: (
                    _LAUNCH_PROTECTION_REFUSAL(config, task, metadata)
                    if metadata.get("workspace_mode") == "isolated_worktree" else None
                ),
            ),
            mock.patch.object(
                supervisor, "_git_commit_oid",
                side_effect=lambda path, ref: (
                    ai_status.get_task(ai_status.load_state(), self.TASK)["review_submission"]["source_head"]
                    if path == ai_status.STATUS_ROOT / "synthetic-workspace"
                    else _GIT_COMMIT_OID(path, ref)
                ),
            ),
            mock.patch.object(supervisor, "build_adapter", return_value=mock.Mock(deliver=self.deliver)),
            mock.patch.object(supervisor, "sync_dispatched_task_status", return_value=False),
            mock.patch.object(supervisor, "agent_auto_dispatch_block_reason", return_value=None),
            mock.patch.object(supervisor, "resolve_task_progress_head", return_value=None),
            mock.patch.object(supervisor, "preserve_dead_worker_worktree", return_value=False),
            mock.patch.object(supervisor, "terminate_worker_pid", side_effect=self.signalled),
        ]
        for patch in patches:
            patch.start()
            self.addCleanup(patch.stop)
        ai_status.clear_ai_status_caches()
        self.addCleanup(ai_status.clear_ai_status_caches)
        self.launched: list[tuple[str, str, str]] = []
        self.requests: list[Any] = []
        self.terminated: list[int] = []
        self.while_preparing: list[Any] = []

    def fresh(self) -> None:
        self.doCleanups()
        self.setUp()

    def prepare_workspace(self, *_args: Any, **_kwargs: Any) -> tuple[bool, None]:
        _args[2].metadata["workspace_path"] = str(ai_status.STATUS_ROOT / "synthetic-workspace")
        if self.while_preparing:
            self.while_preparing.pop()()
        return True, None

    def signalled(self, pid: int, *_args: Any, **_kwargs: Any) -> bool:
        self.terminated.append(pid)
        return True

    def deliver(self, request: Any) -> DeliveryResult:
        self.requests.append(request)
        agent = supervisor.display_name_for(self.config, request.metadata.get("logical_agent_id") or request.agent_id)
        self.launched.append((request.task_id, agent, request.reason))
        run_id = f"run-{len(self.launched)}"
        return DeliveryResult(
            ok=True, target=request.agent_id, adapter="fake", mode="fake", auto_delivered=True,
            manual_confirmation_required=False, run_id=run_id, session_id=run_id, resume_token=run_id,
            pid=os.getpid(), command=["fake"], log_path=None, notes="delivered", metadata={},
        )

    def sync(self) -> bool:
        return ai_status.main(["ai_status.py", "sync"]) == 0

    def command(self, actor: str, *args: str) -> None:
        with mock.patch.dict(os.environ, {"AI_NAME": actor}), contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(ai_status.main(["ai_status.py", *args]), 0)

    def assign(self, task_id: str, owner: str, reviewer: str) -> None:
        self.command("Orchestrator", "assign", task_id, owner, reviewer, "Review me")

    def board(self, *, watcher: bool = True) -> dict[str, Any]:
        """Two submitted reviews of OLD, each with its pending handoff, and an empty queue."""
        self.config = ai_status.status_runtime_config()
        self.config["events"] = {
            **self.config["events"], "enqueue_runtime_events": watcher, "watch_handoffs": True,
        }
        self.config["worker_runtime"] = {**self.config.get("worker_runtime", {}), "supersede_grace_seconds": 0}
        # The shipped config also lists `review` here. That credits any reviewer who
        # exits from `review` before the rule under test (whether a pre-review is
        # this run's own) is asked, so these boards use the in-code default.
        self.config["ready_dispatcher"] = {
            **self.config["ready_dispatcher"], "worker_terminal_statuses": ["done", "review_approved"],
        }
        for task_id in (self.TASK, self.OTHER):
            self.assign(task_id, self.OWNER, self.OLD)
        state = ai_status.load_state()
        state["tasks"] = [task for task in state["tasks"] if task["id"] in {self.TASK, self.OTHER}]
        for task in state["tasks"]:
            task["status"] = "review"
            task["review_submission"] = {
                "pr_number": 99, "pr_url": "https://github.com/example/repo/pull/99",
                "branch": f"task/{task['id']}", "base_branch": "dev",
                "remote_sha": self.HEAD, "source_head": self.HEAD, "source_base": "b" * 40,
                "submitted_by": self.OWNER, "source_authors": [self.OWNER],
                "submitted_at": "2026-12-14T13:00:00Z", "verified_at": "2026-12-14T13:00:00Z",
            }
            # A real submit_review also binds these task-level fields. Keep
            # the notification fixture on that same published candidate.
            task.update(branch=task["review_submission"]["branch"], pr_number=99,
                        pr_url=task["review_submission"]["pr_url"])
            state["handoffs"].append({
                "task_id": task["id"], "from": self.OWNER, "to": self.OLD, "message": "Please review",
                "status": "pending", "created_at": "2026-12-14T13:00:00Z",
            })
        ai_status.save_state(state)
        return runtime_state.load_runtime_state(self.config)

    def scan(self, runtime: dict[str, Any], *, replay: bool = False) -> None:
        """One watching pass, whatever this supervisor's own watcher switch says."""
        watching = {**self.config, "events": {**self.config["events"], "enqueue_runtime_events": True}}
        watch_events.run_scan(watching, runtime, replay)

    def edit(self, mutate: Any) -> None:
        state = ai_status.load_state()
        mutate(state, ai_status.get_task(state, self.TASK))
        ai_status.save_state(state)

    def agents(self, task_id: str) -> list[str]:
        return [agent for task, agent, _ in self.launched if task == task_id]

    def queued(self) -> list[tuple[str, str, str]]:
        return [
            (event["task_id"], event["target_display_name"], event["reason"])
            for event in runtime_state.load_event_queue(self.config)
        ]

    def put_first(self, reason: str) -> dict[str, Any]:
        """Let this task's latest `reason` wake be the next event consumed."""
        events = runtime_state.load_event_queue(self.config)
        first = [e for e in events if (e["task_id"], e["reason"]) == (self.TASK, reason)][-1]
        runtime_state.replace_event_queue(
            self.config, original_events=events, retained_events=[first, *(e for e in events if e is not first)],
        )
        return first

    def tick(self, runtime: dict[str, Any], *, replay: bool = False, first: str | None = None) -> None:
        report = {"agent_adapters": {
            agent: {"can_auto_deliver": True, "supported": True, "delivery_mode": "fake"}
            for agent in self.config["agents"]
        }}
        if watch_events.enqueue_runtime_events_enabled(self.config):
            watch_events.run_scan(self.config, runtime, replay)
        if first:
            self.put_first(first)
        supervisor.poll_workers(self.config, runtime, provider_report=report)
        supervisor.reconcile_queue_records(self.config, runtime)
        supervisor.prune_event_queue(self.config, runtime)
        supervisor.dispatch_ready_tasks(self.config, runtime, provider_report=report)
        supervisor.process_queue(self.config, runtime, report)
        supervisor.poll_workers(self.config, runtime, provider_report=report)
        supervisor.reconcile_queue_records(self.config, runtime)
        supervisor.prune_event_queue(self.config, runtime)

    def last_run(self, runtime: dict[str, Any]) -> dict[str, Any]:
        workers = [worker for worker in runtime["workers"].values() if worker["task_id"] == self.TASK]
        self.assertTrue(workers, runtime.get("queue"))
        return workers[-1]

    def exits(self, runtime: dict[str, Any]) -> None:
        """The process behind the last run ends with exit code 0, as its runner reports it."""
        ended = subprocess.Popen([sys.executable, "-c", ""])
        ended.wait()
        self.last_run(runtime).update(pid=ended.pid, runner_status="completed", exit_code=0)

    def restarted(self, runtime: dict[str, Any], *, lost: bool) -> dict[str, Any]:
        runtime = json.loads(json.dumps(runtime))
        if lost:
            for key in self.WATCHER_STATE:
                runtime.pop(key, None)
        supervisor.reconcile_runtime_on_boot(self.config, runtime)
        return runtime

    def test_reassignment_before_consumption_never_wakes_the_former_reviewer(self) -> None:
        for watcher in (True, False):
            for lost in (False, True):
                with self.subTest(watcher=watcher, watcher_state_lost=lost):
                    self.fresh()
                    runtime = self.board(watcher=watcher)
                    # Queued while OLD was the reviewer. With the watcher off these
                    # are what an earlier, watching supervisor left in the file.
                    self.scan(runtime, replay=True)
                    before = self.queued()
                    self.assertEqual(sorted(before), sorted(
                        (task, self.OLD, reason)
                        for task in (self.TASK, self.OTHER) for reason in ("status:review", "handoff_pending")
                    ))
                    seen = dict(runtime["seen_event_keys"])

                    self.assign(self.TASK, self.OWNER, self.NEW)
                    self.assertEqual(self.queued(), before)  # `assign` owns the board, not the queue
                    for _round in range(3):
                        self.sync()
                        self.tick(runtime)
                    self.assertEqual(runtime["seen_event_keys"], {**runtime["seen_event_keys"], **seen})
                    runtime = self.restarted(runtime, lost=lost)
                    for replay in (True, False, False):
                        self.tick(runtime, replay=replay)

                    self.assertEqual(self.agents(self.TASK), [self.NEW], self.launched)
                    self.assertNotIn((self.TASK, self.OLD), {row[:2] for row in self.queued()})
                    # The same person's other, still valid handover is untouched.
                    self.assertEqual(self.agents(self.OTHER), [self.OLD])
                    self.assertEqual(self.terminated, [])

    def test_reassignment_between_the_first_check_and_launch_stops_the_former_reviewer(self) -> None:
        for reason in ("status:review", "handoff_pending"):
            with self.subTest(reason=reason):
                self.fresh()
                runtime = self.board()
                self.scan(runtime, replay=True)
                events = runtime_state.load_event_queue(self.config)
                runtime_state.replace_event_queue(
                    self.config, original_events=events,
                    retained_events=[e for e in events if (e["task_id"], e["reason"]) == (self.TASK, reason)],
                )
                (event,) = runtime_state.load_event_queue(self.config)
                self.while_preparing = [lambda: self.assign(self.TASK, self.OWNER, self.NEW)]
                supervisor.process_queue(self.config, runtime, {"agent_adapters": {}})
                self.assertEqual(self.while_preparing, [])  # the first check let it through
                self.assertEqual(self.launched, [])
                record = runtime["queue"]["events"][event["event_id"]]
                self.assertEqual((record["status"], record["skip_reason"]), ("completed", "stale_dispatch_event"))
                for _round in range(3):
                    self.tick(runtime)
                self.assertEqual(self.agents(self.TASK), [self.NEW])

    def test_a_current_notification_is_delivered_once_and_its_run_is_kept(self) -> None:
        def release(state, task):
            # The deployed decision layer's release write (outside this repository).
            task.update(status="in_progress")
            task.pop("waiting_for", None)
            for item in state["blockers"]:
                if item["task_id"] == self.TASK and item["status"] == "open":
                    item.update(status="resolved", resolved_at=ai_status.iso_now())
            for item in state["handoffs"]:
                if item["task_id"] == self.TASK and item["to"] == "Orchestrator" and item["status"] != "done":
                    item.update(status="done", resolved_at=ai_status.iso_now())

        for reason, released_without_note_first in product(("status:review", "handoff_pending"), (False, True)):
            with self.subTest(reason=reason, released_without_note_first=released_without_note_first):
                self.fresh()
                runtime = self.board()
                self.scan(runtime, replay=True)
                self.put_first(reason)
                for replay in (False, False, True):
                    self.sync()
                    self.tick(runtime, replay=replay)
                self.assertEqual([row for row in self.launched if row[0] == self.TASK], [(self.TASK, self.OLD, "review_ready_dispatch")])
                run = next(w for w in runtime["workers"].values() if w["task_id"] == self.TASK)
                self.assertEqual((run["status"], self.terminated), ("running", []))

                # Reviewed: nothing still queued about that review may start again.
                self.command(self.OLD, "reopen", self.TASK, "Finding", "--reason=review_finding")
                run["status"] = "completed"
                for _round in range(3):
                    self.tick(runtime)
                # The finding waits, once, for Orchestrator's decision on the
                # original card (worker_failure_policy.reassign_tasks_after_review_churn).
                state = ai_status.load_state()
                task = ai_status.get_task(state, self.TASK)
                self.assertEqual((task["status"], task["waiting_for"], task["owner"]), ("blocked", "Orchestrator", self.OWNER))
                self.assertEqual(sum(h["task_id"] == self.TASK and h["to"] == "Orchestrator" for h in state["handoffs"]), 1)
                self.assertEqual(sum(b["task_id"] == self.TASK and b["status"] == "open" for b in state["blockers"]), 1)
                self.assertEqual(self.agents(self.TASK), [self.OLD])

                if released_without_note_first:
                    # A release with no decision recorded is not a decision: the
                    # finding still waits for Orchestrator and nobody is started.
                    self.edit(release)
                    for _round in range(3):
                        self.tick(runtime)
                    task = ai_status.get_task(ai_status.load_state(), self.TASK)
                    self.assertEqual((task["status"], task["waiting_for"], task["owner"]), ("blocked", "Orchestrator", self.OWNER))
                    self.assertEqual(self.agents(self.TASK), [self.OLD])

                # The decision is a native Orchestrator note bound to the exact
                # handed-over event; the native transaction settles the wait.
                decision_event = task["review_churn_decision_event"]
                self.command(
                    "Orchestrator",
                    "note",
                    self.TASK,
                    f"{self.OWNER} fixes the finding",
                    f"--event-id={decision_event['event_id']}",
                    f"--event-version={decision_event['event_version']}",
                )
                for _round in range(3):
                    self.tick(runtime)
                self.assertEqual(self.agents(self.TASK), [self.OLD, self.OWNER])
                self.assertNotIn((self.TASK, self.OLD), {row[:2] for row in self.queued()})

    def test_a_preliminary_review_is_not_repeated_on_its_head_before_ci_is_green(self) -> None:
        # How the reviewer was started: by the dispatcher after a reassignment, or
        # by either of the two wakes that are queued together without one.
        # `wake` is the notification consumed first once CI is green.
        for started_by in ("review_ready_dispatch", "status:review", "handoff_pending"):
            for (watcher, lost), wake in product(
                ((True, False), (True, True), (False, False)), ("status:review", "handoff_pending"),
            ):
                if (started_by, wake) == ("review_ready_dispatch", "handoff_pending"):
                    continue  # `assign` settled the only handoff and opened none
                with self.subTest(started_by=started_by, watcher=watcher, watcher_state_lost=lost, wake=wake):
                    self.fresh()
                    ai_status.task_pr_ci_status.return_value = ("OPEN", "pending")
                    runtime = self.board(watcher=watcher)
                    # A second review would hold the only slot the dispatcher counts.
                    self.edit(lambda state, _task: state.update({
                        "tasks": [t for t in state["tasks"] if t["id"] == self.TASK],
                        "handoffs": [h for h in state["handoffs"] if h["task_id"] == self.TASK],
                    }))
                    self.scan(runtime, replay=True)
                    reviewer = self.OLD
                    if started_by == "review_ready_dispatch":
                        reviewer = self.NEW
                        self.assign(self.TASK, self.OWNER, reviewer)
                    else:
                        self.put_first(started_by)
                    self.tick(runtime)
                    started = [(self.TASK, reviewer, "review_ready_dispatch")]
                    self.assertEqual([row for row in self.launched if row[0] == self.TASK], started)

                    # The note ends the need for another run, not the run that wrote it.
                    self.command(reviewer, "pre_review", self.TASK, self.HEAD, "No blocking finding")
                    self.tick(runtime, replay=True)
                    self.assertEqual((self.last_run(runtime)["status"], self.terminated), ("running", []))
                    self.exits(runtime)
                    self.tick(runtime)
                    self.assertEqual([row for row in self.launched if row[0] == self.TASK], started)
                    run = self.last_run(runtime)
                    self.assertEqual(run["status"], "completed", run.get("last_error"))

                    for _round in range(3):
                        self.sync()
                        self.tick(runtime)
                    runtime = self.restarted(runtime, lost=lost)
                    for replay in (True, False, False):
                        self.tick(runtime, replay=replay)
                    self.assertEqual([row for row in self.launched if row[0] == self.TASK], started)
                    self.assertNotIn(self.TASK, {row[0] for row in self.queued()})
                    self.assertIsNotNone(worker_failure_policy._execution_authority_refusal(self.config, run))

                    # Green CI on the same head is what the formal review waited for.
                    # The first green tick is a restart replay, so a wake gets there
                    # before the dispatcher can send its own request.
                    ai_status.task_pr_ci_status.return_value = ("OPEN", "success")
                    runtime = self.restarted(runtime, lost=lost)
                    if not watcher:
                        self.scan(runtime, replay=True)
                    self.tick(runtime, replay=True, first=wake)
                    self.assert_formal_review_binding(runtime, wake)
                    self.assertEqual(self.outcome(runtime), "no_progress")
                    for replay in (False, True, False):
                        self.tick(runtime, replay=replay)
                    self.assertEqual(self.agents(self.TASK), [reviewer, reviewer])
                    self.command(reviewer, "approve", self.TASK, "Approved")
                    self.exits(runtime)
                    for replay in (False, True, False):
                        self.tick(runtime, replay=replay)
                    # Approval is not a license to finalize an OPEN PR, even
                    # when its own pending handoff is replayed after a restart.
                    runtime = self.restarted(runtime, lost=lost)
                    for replay in (True, False, False):
                        self.tick(runtime, replay=replay)
                    self.assertEqual(self.agents(self.TASK), [reviewer, reviewer])
                    self.assertEqual(self.terminated, [])

    def outcome(self, runtime: dict[str, Any]) -> str:
        """What a zero exit of the last run would be credited with on this board."""
        return worker_failure_policy.successful_worker_exit_outcome(
            self.last_run(runtime), ai_status.get_task(ai_status.load_state(), self.TASK),
            terminal_statuses={"done", "review_approved"},
        )

    def assert_formal_review_binding(self, runtime: dict[str, Any], wake: str) -> None:
        """One observed version and pre-review, from the board read to the stored run."""
        status = ai_status.load_state()
        bound = (self.HEAD, ai_status.get_task(status, self.TASK)["pre_review"]["at"])
        run = self.last_run(runtime)
        self.assertEqual(run["request_snapshot"]["metadata"]["notification_reason"], wake)
        event = next(e for e in runtime_state.load_event_queue(self.config) if e["event_id"] == run["queue_event_id"])
        self.assertNotEqual(run["agent_id"], event["target_agent"])  # launched on a selected slot
        for stage, task in {
            "build_snapshot": watch_events.build_snapshot(self.config, status)["tasks"][self.TASK],
            "queued event": event["metadata"]["task"],
            "build_request": supervisor.build_request(self.config, event).metadata["task"],
            "slot rebuild": supervisor.build_request(
                self.config, event, agent_id_override=run["agent_id"],
            ).metadata["task"],
            "delivered request": self.requests[-1].metadata["task"],
            "worker_dispatch_task_snapshot": worker_failure_policy.worker_dispatch_task_snapshot(run),
        }.items():
            self.assertEqual((task.get("review_head"), task.get("pre_review_at")), bound, stage)

    def pre_reviewed(self, *, watcher: bool, started_by: str = "review_ready_dispatch") -> dict[str, Any]:
        """The reviewer left a valid pre-review while CI was pending; CI is green now.

        Both wakes were queued before that note. The one that did not start the
        reviewer is still in the queue unless the dispatcher did.
        """
        self.fresh()
        ai_status.task_pr_ci_status.return_value = ("OPEN", "pending")
        runtime = self.board(watcher=watcher)
        self.edit(lambda state, _task: state.update({
            "tasks": [t for t in state["tasks"] if t["id"] == self.TASK],
            "handoffs": [h for h in state["handoffs"] if h["task_id"] == self.TASK],
        }))
        if started_by == "review_ready_dispatch":
            self.config["events"]["enqueue_runtime_events"] = False
            self.tick(runtime)
            self.config["events"]["enqueue_runtime_events"] = watcher
        else:
            self.scan(runtime, replay=True)
            self.put_first(started_by)
            supervisor.process_queue(self.config, runtime, {})
        self.assertEqual(self.agents(self.TASK), [self.OLD])
        self.command(self.OLD, "pre_review", self.TASK, self.HEAD, "No blocking finding")
        self.assertEqual(self.outcome(runtime), "review_decided")  # the note is this run's own work
        self.exits(runtime)
        supervisor.poll_workers(self.config, runtime, provider_report={})
        self.assertEqual(self.last_run(runtime)["progress_outcome"], "review_decided")
        ai_status.task_pr_ci_status.return_value = ("OPEN", "success")
        return runtime

    def reverify(self) -> None:
        """The same head is submitted again, which ends the pre-review bound to the old submission."""
        self.edit(lambda _state, task: task["review_submission"].update(verified_at="2026-12-14T15:00:00Z"))
        self.assertIsNone(ai_status.current_pre_review(ai_status.get_task(ai_status.load_state(), self.TASK)))

    def assert_discarded(self, runtime: dict[str, Any], event: dict[str, Any]) -> None:
        record = runtime["queue"]["events"][event["event_id"]]
        self.assertEqual((record["status"], record["skip_reason"]), ("completed", "stale_dispatch_event"))

    def test_a_formal_review_that_decides_nothing_is_not_credited_with_the_earlier_pre_review(self) -> None:
        for wake, watcher in product(("status:review", "handoff_pending"), (True, False)):
            with self.subTest(wake=wake, watcher=watcher):
                runtime = self.restarted(self.pre_reviewed(watcher=watcher), lost=True)
                self.scan(runtime, replay=True)
                self.put_first(wake)
                supervisor.process_queue(self.config, runtime, {})
                self.assertEqual(self.agents(self.TASK), [self.OLD, self.OLD])
                self.assert_formal_review_binding(runtime, wake)
                run_id = self.last_run(runtime)["run_id"]
                self.exits(runtime)
                supervisor.poll_workers(self.config, runtime, provider_report={})
                run = runtime["workers"][run_id]
                self.assertEqual(
                    (run["status"], run["last_error"]), ("failed", supervisor.NO_PROGRESS_WORKER_EXIT_REASON)
                )
                self.assertNotIn("progress_outcome", run)
                self.assertTrue(runtime["provider_guardrails"]["task_failure_streaks"])

    def test_a_wake_queued_before_the_pre_review_changed_starts_nothing(self) -> None:
        for wake, watcher, change in product(
            ("status:review", "handoff_pending"), (True, False), ("recorded", "ended", "ended_while_preparing"),
        ):
            with self.subTest(wake=wake, watcher=watcher, change=change):
                if change == "recorded":
                    # Both wakes predate the note; the other one started its author.
                    other = "handoff_pending" if wake == "status:review" else "status:review"
                    runtime = self.pre_reviewed(watcher=watcher, started_by=other)
                else:
                    runtime = self.pre_reviewed(watcher=watcher)
                    self.scan(runtime, replay=True)
                stale = self.put_first(wake)
                runtime_state.replace_event_queue(
                    self.config, original_events=runtime_state.load_event_queue(self.config), retained_events=[stale],
                )
                if change == "ended":
                    self.reverify()
                elif change == "ended_while_preparing":
                    self.while_preparing = [self.reverify]
                supervisor.process_queue(self.config, runtime, {})
                self.assertEqual((self.while_preparing, self.agents(self.TASK)), ([], [self.OLD]))
                self.assert_discarded(runtime, stale)
                # The board's current review still goes out, once, on its own terms.
                for replay in (False, False, False):
                    self.tick(runtime, replay=replay)
                runtime = self.restarted(runtime, lost=True)
                for replay in (True, False, False):
                    self.tick(runtime, replay=replay)
                self.assertEqual(self.agents(self.TASK), [self.OLD, self.OLD])
                note = ai_status.current_pre_review(ai_status.get_task(ai_status.load_state(), self.TASK))
                self.assertEqual(note is not None, change == "recorded")
                self.assertEqual(self.requests[-1].metadata["task"]["pre_review_at"], (note or {}).get("at"))

    def _park_notification(self, runtime, run):
        run.update(status="manual_pending", mode="file_inbox", pid=None)
        event = runtime["queue"]["events"][run["queue_event_id"]]
        event.update(status="manual_pending", lease_owner=run["run_id"], run_id=run["run_id"])
        supervisor.save_runtime_state(self.config, runtime)
        supervisor.poll_workers(self.config, runtime, provider_report={})
        self.assertEqual(run["status"], "manual_pending")
        self.assertIn(run["run_id"], runtime["workers"])

    def _retry_notification(self, runtime, run):
        self.edit(lambda _s, task: task.update(supervisor_retry=run["run_id"]))
        supervisor.poll_workers(self.config, runtime, provider_report={})
        if run["run_id"] not in runtime["workers"]:
            supervisor.save_runtime_state(self.config, runtime)
            supervisor.poll_workers(self.config, runtime, provider_report={})
            supervisor.process_queue(self.config, runtime, {})

    def test_a_retry_keeps_the_pre_review_it_was_dispatched_with(self) -> None:
        for wake, watcher, change in product(
            ("status:review", "handoff_pending"), (True, False), ("unchanged", "ended", "recorded"),
        ):
            with self.subTest(wake=wake, watcher=watcher, change=change):
                runtime = self.pre_reviewed(
                    watcher=watcher, started_by=wake if change == "recorded" else "review_ready_dispatch",
                )
                if change != "recorded":
                    self.scan(runtime, replay=True)
                    self.put_first(wake)
                    supervisor.process_queue(self.config, runtime, {})
                launched = len(self.agents(self.TASK))
                run = self.last_run(runtime)
                # "recorded": the author of the note itself is the run to be retried.
                self._park_notification(runtime, run)
                if change == "ended":
                    self.reverify()
                self._retry_notification(runtime, run)
                if change == "unchanged":
                    self.assertEqual(len(self.agents(self.TASK)), launched + 1)
                    self.assertNotEqual(self.last_run(runtime)["run_id"], run["run_id"])
                    self.assert_formal_review_binding(runtime, wake)
                    self.assertEqual(self.outcome(runtime), "no_progress")
                    continue
                self.assertEqual(len(self.agents(self.TASK)), launched)
                self.assertEqual(runtime["workers"][run["run_id"]]["status"], "superseded")

    def test_v41_queued_source_range_change_is_stale(self) -> None:
        for field in ("source_base", "source_head", "remote_sha"):
            with self.subTest(field=field):
                self.fresh()
                runtime = self.board()
                self.scan(runtime, replay=True)
                events = runtime_state.load_event_queue(self.config)
                event = next(e for e in events if (e["task_id"], e["reason"]) == (self.TASK, "status:review"))
                runtime_state.replace_event_queue(self.config, original_events=events, retained_events=[event])
                self.edit(lambda _state, task, field=field: task["review_submission"].update({field: "c" * 40}))
                supervisor.process_queue(self.config, runtime, {})
                self.assertEqual(self.launched, [])

    def test_review_launch_boundary_revalidates_the_prepared_request(self) -> None:
        # Direct means the consumer envelope contract, not #2259 producer
        # integration: convert an actually observed notification, then remove
        # its notification wrapper to exercise direct dispatch validation too.
        for transport, change in product(("watcher", "direct"), ("same", "base", "head", "missing", "missing_pre", "checkout")):
            with self.subTest(transport=transport, change=change):
                self.fresh()
                runtime = self.board()
                self.edit(lambda state, task: state.update(tasks=[task], handoffs=[]))
                self.scan(runtime, replay=True)
                event = next(e for e in runtime_state.load_event_queue(self.config) if e["task_id"] == self.TASK)
                if transport == "direct":
                    index = supervisor.task_index_from_status(self.config, supervisor.load_status(self.config))
                    event = supervisor.role_notification_execution_event(self.config, event, index)
                    event["metadata"].pop("notification_reason")
                request = supervisor.build_request(self.config, event)
                self.prepare_workspace(self.config, runtime, request)
                original = dict(request.metadata["task"])
                if change == "base":
                    self.edit(lambda _s, t: t["review_submission"].update(source_base="c" * 40))
                elif change == "head":
                    self.edit(lambda _s, t: t["review_submission"].update(remote_sha="c" * 40, source_head="c" * 40))
                    ai_status.resolve_task_sha.return_value = "c" * 40
                elif change == "missing":
                    request.metadata["task"].pop("source_base")
                elif change == "missing_pre":
                    request.metadata["task"].pop("pre_review_at")
                elif change == "checkout":
                    request.metadata["workspace_path"] = str(ai_status.STATUS_ROOT / "missing-checkout")
                ok, refusal, _ = supervisor.start_worker_for_request(
                    self.config, runtime, {}, request, queue_event_id=None, attempt_count=1, event_id_for_log=None,
                )
                self.assertEqual(ok, change == "same", refusal)
                self.assertEqual(len(self.requests), int(change == "same"))
                if change != "same":
                    self.assertTrue(refusal)
                    # A fresh bound request is not permanently suppressed by
                    # the rejected one, even when only the base changed.
                    snapshot = watch_events.build_snapshot(self.config, supervisor.load_status(self.config))
                    fresh = watch_events.build_task_status_event(self.TASK, snapshot["tasks"][self.TASK], "review", self.config)
                    assert fresh is not None
                    request = supervisor.build_request(self.config, {
                        **fresh, "message": "review", "metadata": {"task": fresh["task"]},
                    })
                    self.prepare_workspace(self.config, runtime, request)
                    ok, refusal, _ = supervisor.start_worker_for_request(
                        self.config, runtime, {}, request, queue_event_id=None, attempt_count=1, event_id_for_log=None,
                    )
                    self.assertTrue(ok, refusal)
                    self.assertEqual(len(self.requests), 1)
                else:
                    self.assertEqual(request.metadata["task"], original)

    def test_conversion_preserves_missing_evidence_through_slot_rebuild(self) -> None:
        for field in ("review_head", "source_base", "source_head", "pre_review_at"):
            with self.subTest(field=field):
                self.fresh()
                runtime = self.board()
                self.scan(runtime, replay=True)
                event = next(e for e in runtime_state.load_event_queue(self.config)
                             if e["task_id"] == self.TASK and e["reason"] == "status:review")
                event["metadata"]["task"].pop(field)
                request = supervisor.build_request(self.config, event, agent_id_override=event["target_agent"])
                self.assertNotIn(field, request.metadata["task"])
                index = supervisor.task_index_from_status(self.config, supervisor.load_status(self.config))
                self.assertIsNotNone(supervisor.stale_dispatch_skip_message(self.config, {
                    **event, "reason": request.reason, "metadata": request.metadata,
                }, index))
                self.assertEqual(self.requests, [])

    def test_raw_direct_producer_missing_source_is_refused_not_reconstructed(self) -> None:
        runtime = self.board(watcher=False)
        self.edit(lambda state, task: state.update(tasks=[task], handoffs=[]))
        status = supervisor.load_status(self.config)
        task = status["tasks"][0]
        event = dispatch_engine.build_dispatch_event(task, self.OLD, "review_ready_dispatch", {self.TASK: task})
        # An explicit upstream integration gap, not a successful direct workflow.
        self.assertNotIn("source_base", event["task"])
        self.assertNotIn("source_head", event["task"])
        self.assertTrue(watch_events.queue_delivery_event(self.config, event))
        with mock.patch.object(supervisor, "prepare_worker_workspace", wraps=self.prepare_workspace) as prepare:
            supervisor.process_queue(self.config, runtime, {})
            prepare.assert_not_called()
        self.assertEqual(self.requests, [])
        self.assertEqual(runtime["workers"], {})

    def test_normal_nonreview_launch_does_not_require_review_binding(self) -> None:
        runtime = self.board()
        request = supervisor.build_request(self.config, {
            "task_id": self.TASK, "target_agent": self.OWNER, "reason": "owned_in_progress_dispatch",
            "message": "continue", "metadata": {},
        })
        ok, refusal, _ = supervisor.start_worker_for_request(
            self.config, runtime, {}, request, queue_event_id=None, attempt_count=1, event_id_for_log=None,
        )
        self.assertTrue(ok, refusal)
        self.assertEqual(len(self.requests), 1)

    def test_notification_requests_use_the_review_dispatch_contract(self) -> None:
        for reason in ("status:review", "handoff_pending"):
            with self.subTest(reason=reason):
                self.fresh()
                runtime = self.board()
                self.scan(runtime, replay=True)
                events = runtime_state.load_event_queue(self.config)
                runtime_state.replace_event_queue(
                    self.config, original_events=events,
                    retained_events=[e for e in events if (e["task_id"], e["reason"]) == (self.TASK, reason)],
                )
                supervisor.process_queue(self.config, runtime, {})
                (request,) = self.requests
                self.assertEqual(request.reason, "review_ready_dispatch")
                observed = next(e["metadata"]["task"] for e in events if e["task_id"] == self.TASK and e["reason"] == reason)
                for field in ("review_head", "source_base", "source_head", "pre_review_at"):
                    self.assertEqual(request.metadata["task"][field], observed[field])
                self.assertIn("唯讀", request.message)
                self.assertEqual(self.last_run(runtime)["request_snapshot"]["reason"], request.reason)

    def test_same_roles_resubmitting_during_workspace_preparation_cannot_launch_the_old_request(self) -> None:
        for reason in ("status:review", "handoff_pending"):
            for watcher in (True, False):
                with self.subTest(reason=reason, watcher=watcher):
                    self.fresh()
                    runtime = self.board(watcher=watcher)
                    self.scan(runtime, replay=True)
                    events = runtime_state.load_event_queue(self.config)
                    runtime_state.replace_event_queue(
                        self.config, original_events=events,
                        retained_events=[e for e in events if (e["task_id"], e["reason"]) == (self.TASK, reason)],
                    )
                    next_head = "c" * 40

                    def resubmit(head: str = next_head) -> None:
                        self.edit(lambda _state, task: task["review_submission"].update(
                            remote_sha=head, source_head=head,
                        ))
                        ai_status.resolve_task_sha.return_value = head

                    self.while_preparing = [resubmit]
                    supervisor.process_queue(self.config, runtime, {})
                    self.assertEqual((self.while_preparing, self.launched), ([], []))
                    for replay in (False, False, True):
                        self.tick(runtime, replay=replay)
                    self.assertEqual(self.agents(self.TASK), [self.OLD])
                    self.assertEqual(self.requests[-1].metadata["task"]["review_head"], next_head)

    def test_merged_notifications_pin_real_workspaces_after_branch_deletion_and_dev_advance(self) -> None:
        for finalizing in (False, True):
            for watcher in (True, False):
                with self.subTest(finalizing=finalizing, watcher=watcher):
                    self.fresh()
                    runtime = self.board(watcher=watcher)
                    root = ai_status.STATUS_ROOT
                    repo = root / "repository"
                    repo.mkdir()
                    remote = root / "origin.git"

                    def git(*args: str, cwd: Path = repo) -> str:
                        return subprocess.run(
                            ["git", *args], cwd=cwd, check=True, capture_output=True, text=True,
                        ).stdout.strip()

                    git("init", "--bare", str(remote))
                    git("init", "-b", "dev")
                    git("config", "user.name", "Notification Test")
                    git("config", "user.email", "test@example.com")
                    (repo / "tracked.txt").write_text("approved\n", encoding="utf-8")
                    git("add", "tracked.txt")
                    git("commit", "-m", "submitted version")
                    approved = git("rev-parse", "HEAD")
                    git("remote", "add", "origin", str(remote))
                    git("branch", f"task/{self.TASK}")
                    git("push", "origin", "dev", f"task/{self.TASK}")
                    self.config["coordination"]["repositories"] = {
                        "pantheon": {"local_path": str(repo), "default_branch": "dev"},
                    }
                    self.config["worker_worktrees"] = {"root": str(root / "workspaces")}
                    self.edit(lambda state, task, head=approved: (
                        state.update(tasks=[task], handoffs=[h for h in state["handoffs"] if h["task_id"] == self.TASK]),
                        task["review_submission"].update(remote_sha=head, source_head=head),
                    ))
                    ai_status.resolve_task_sha.return_value = approved
                    ai_status.resolve_task_checkout_sha.return_value = approved
                    if finalizing:
                        self.command(self.OLD, "approve", self.TASK, "Approved exact version")
                        # Keep the original approval handoff through OPEN ticks
                        # and restart; both transport modes must wait for MERGED.
                        self.scan(runtime, replay=True)
                        for _round in range(3):
                            self.tick(runtime)
                        runtime = self.restarted(runtime, lost=True)
                        for replay in (True, False, False):
                            self.tick(runtime, replay=replay)
                        self.assertEqual(self.launched, [])

                    git("push", "origin", "--delete", f"task/{self.TASK}")
                    git("branch", "-D", f"task/{self.TASK}")
                    (repo / "tracked.txt").write_text("dev moved\n", encoding="utf-8")
                    git("commit", "-am", "advance dev beyond approved version")
                    git("push", "origin", "dev")
                    self.assertNotEqual(git("rev-parse", "origin/dev"), approved)
                    self.edit(lambda _state, task, head=approved: task["review_submission"].update(
                        merged_at="2026-12-14T16:00:00Z", merge_commit=head,
                    ))
                    ai_status.resolve_task_sha.return_value = None
                    ai_status.task_pr_ci_status.return_value = ("MERGED", "success")
                    self.scan(runtime, replay=True)
                    with mock.patch.object(supervisor, "prepare_worker_workspace", wraps=_PREPARE_WORKSPACE):
                        # Consume the notification itself, before normal dispatch
                        # can substitute its own request and conceal a bad reason.
                        supervisor.process_queue(self.config, runtime, {})
                        for replay in (False, False, False, True):
                            self.tick(runtime, replay=replay)
                        runtime = self.restarted(runtime, lost=True)
                        for replay in (True, False, False):
                            self.tick(runtime, replay=replay)
                    self.assertEqual(self.agents(self.TASK), [self.OWNER if finalizing else self.OLD])
                    (request,) = self.requests
                    self.assertEqual(request.reason, "owned_finalize_dispatch" if finalizing else "review_ready_dispatch")
                    self.assertTrue(request.metadata["approved_head_immutable" if finalizing else "review_head_immutable"])
                    workspace = Path(request.metadata["workspace_path"])
                    self.assertEqual(git("rev-parse", "HEAD", cwd=workspace), approved)
                    self.assertEqual((workspace / "tracked.txt").read_text(encoding="utf-8"), "approved\n")
                    self.assertIn("immutable finalize" if finalizing else "唯讀", request.message)
                    self.assertEqual(self.terminated, [])

    def test_due_notification_retry_cannot_borrow_the_next_submissions_authority(self) -> None:
        for reason in ("status:review", "handoff_pending"):
            for watcher, scenario in product((True, False), ("changed", "legacy_changed", "unchanged")):
                with self.subTest(reason=reason, watcher=watcher, scenario=scenario):
                    self.fresh()
                    runtime = self.board(watcher=watcher)
                    self.scan(runtime, replay=True)
                    events = runtime_state.load_event_queue(self.config)
                    runtime_state.replace_event_queue(
                        self.config, original_events=events,
                        retained_events=[e for e in events if (e["task_id"], e["reason"]) == (self.TASK, reason)],
                    )
                    supervisor.process_queue(self.config, runtime, {})
                    run = self.last_run(runtime)
                    self._park_notification(runtime, run)
                    if scenario == "unchanged":
                        self._retry_notification(runtime, run)
                        self.assertEqual(self.agents(self.TASK), [self.OLD, self.OLD])
                        child = self.last_run(runtime)
                        self.assertNotEqual(child["run_id"], run["run_id"])
                        self.assertEqual(child["request_snapshot"]["metadata"]["task"]["review_head"], self.HEAD)
                        continue
                    if scenario == "legacy_changed":
                        # Historical notification snapshots have neither a
                        # canonical execution reason nor an observed version.
                        run["reason"] = run["request_snapshot"]["reason"] = reason
                        run["request_snapshot"]["metadata"]["task"].pop("review_head")
                    next_head = "c" * 40
                    self.edit(lambda _s, task, head=next_head: task["review_submission"].update(
                        remote_sha=head, source_head=head,
                    ))
                    ai_status.resolve_task_sha.return_value = next_head
                    self._retry_notification(runtime, run)
                    self.assertEqual(self.agents(self.TASK), [self.OLD])
                    self.assertEqual(runtime["workers"][run["run_id"]]["status"], "superseded")
                    runtime = self.restarted(runtime, lost=True)
                    for replay in (True, False, False):
                        self.tick(runtime, replay=replay)
                    self.assertEqual(self.agents(self.TASK), [self.OLD, self.OLD])
                    requests = [r for r in self.requests if r.task_id == self.TASK]
                    self.assertEqual([r.metadata["task"]["review_head"] for r in requests], [self.HEAD, next_head])

    def test_handoff_identity_survives_execution_conversion_for_retry_but_not_live_custody(self) -> None:
        for watcher, scenario in product((True, False), ("replaced", "unchanged", "running")):
            with self.subTest(watcher=watcher, scenario=scenario):
                self.fresh()
                runtime = self.board(watcher=watcher)
                self.scan(runtime, replay=True)
                events = runtime_state.load_event_queue(self.config)
                (first,) = [e for e in events if (e["task_id"], e["reason"]) == (self.TASK, "handoff_pending")]
                runtime_state.replace_event_queue(self.config, original_events=events, retained_events=[first])
                supervisor.process_queue(self.config, runtime, {})
                run = self.last_run(runtime)
                snapshot = run["request_snapshot"]
                self.assertEqual(snapshot["reason"], "review_ready_dispatch")
                self.assertEqual(snapshot["metadata"]["notification_reason"], "handoff_pending")
                if scenario != "running":
                    self._park_notification(runtime, run)
                if scenario != "unchanged":
                    self.command(self.OWNER, "re_review", self.TASK, "Same version, a new handoff")
                    self.assertNotIn(watch_events.handoff_key(first["metadata"]["handoff"]),
                                     watch_events.build_snapshot(self.config, ai_status.load_state())["pending_handoff_keys"])
                # An actual retry is checked at its launch boundary; the same
                # handoff replacement must not interrupt an already running review.
                if scenario != "running":
                    self._retry_notification(runtime, run)
                if scenario == "replaced":
                    self.assertEqual(self.agents(self.TASK), [self.OLD])
                    self.assertEqual(runtime["workers"][run["run_id"]]["status"], "superseded")
                    self.assertEqual(runtime["queue"]["events"][first["event_id"]]["status"], "completed")
                    # Queue H2 itself before the dispatcher can replace it.
                    self.scan(runtime)
                    events = runtime_state.load_event_queue(self.config)
                    second = [e for e in events if (e["task_id"], e["reason"]) == (self.TASK, "handoff_pending")][-1]
                    self.assertNotEqual(first["event_key"], second["event_key"])
                    runtime_state.replace_event_queue(self.config, original_events=events, retained_events=[second])
                    supervisor.process_queue(self.config, runtime, {})
                    self.assertEqual(self.last_run(runtime)["queue_event_id"], second["event_id"])
                    self.assertEqual(self.requests[-1].metadata["handoff"], second["metadata"]["handoff"])
                runtime = self.restarted(runtime, lost=True)
                for replay in (True, False, False):
                    self.tick(runtime, replay=replay)
                self.assertEqual(self.agents(self.TASK), [self.OLD] * (1 if scenario == "running" else 2))
                self.assertEqual(self.terminated, [])

    def test_reassignment_during_slot_selection_discards_only_the_old_notification(self) -> None:
        for reason in ("status:review", "handoff_pending"):
            with self.subTest(reason=reason):
                self.fresh()
                runtime = self.board()
                self.scan(runtime, replay=True)
                events = runtime_state.load_event_queue(self.config)
                first, second = [next(e for e in events if (e["task_id"], e["reason"]) == (task, reason))
                                 for task in (self.TASK, self.OTHER)]
                runtime_state.replace_event_queue(self.config, original_events=events, retained_events=[first, second])
                select_slot = supervisor.select_dispatch_agent_id
                selected: list[str | None] = []

                def select_then_reassign(
                    *args: Any, select_slot: Any = select_slot,
                    selected: list[str | None] = selected, **kwargs: Any,
                ) -> str | None:
                    slot = select_slot(*args, **kwargs)
                    if not selected:
                        self.assign(self.TASK, self.OWNER, self.NEW)
                    selected.append(slot)
                    return slot

                with mock.patch.object(supervisor, "select_dispatch_agent_id", side_effect=select_then_reassign):
                    supervisor.process_queue(self.config, runtime, {})
                self.assertEqual(len(selected), 2)  # same round reached the later valid event
                self.assertNotEqual(selected[0], first["target_agent"])  # exercised the second build_request
                self.assertEqual(self.agents(self.TASK), [])
                self.assertEqual(self.agents(self.OTHER), [self.OLD])
                record = runtime["queue"]["events"][first["event_id"]]
                self.assertEqual((record["status"], record["skip_reason"]), ("completed", "stale_dispatch_event"))
                self.assertEqual(runtime["queue"]["events"][second["event_id"]]["status"], "started")
                for replay in (False, False, True):
                    self.tick(runtime, replay=replay)
                self.assertEqual(self.agents(self.TASK), [self.NEW])
                self.assertEqual(self.agents(self.OTHER), [self.OLD])

    def test_a_handoff_wake_answers_only_for_the_handoff_it_was_queued_for(self) -> None:
        runtime = self.board()
        self.scan(runtime, replay=True)
        (first,) = [e for e in runtime_state.load_event_queue(self.config)
                    if (e["task_id"], e["reason"]) == (self.TASK, "handoff_pending")]

        def resubmitted(state: dict[str, Any], _task: dict[str, Any]) -> None:
            (sent,) = [h for h in state["handoffs"] if h["task_id"] == self.TASK]
            state["handoffs"].append({**sent, "created_at": "2026-12-14T15:00:00Z"})
            sent["status"] = "done"

        self.edit(resubmitted)
        self.scan(runtime)
        second = [e for e in runtime_state.load_event_queue(self.config)
                  if (e["task_id"], e["reason"]) == (self.TASK, "handoff_pending")][-1]
        self.assertNotEqual(first["event_key"], second["event_key"])
        index = supervisor.task_index_from_status(self.config, supervisor.load_status(self.config))
        self.assertIn("no longer pending", supervisor.stale_dispatch_skip_message(self.config, first, index) or "")
        self.assertIsNone(supervisor.stale_dispatch_skip_message(self.config, second, index))
        # Without the handoffs of the same read, or the original one, nothing supports it.
        self.assertIsNotNone(supervisor.stale_dispatch_skip_message(self.config, second, dict(index)))
        self.assertIsNotNone(supervisor.stale_dispatch_skip_message(self.config, {**second, "metadata": {}}, index))

    def test_a_handoff_left_pending_for_a_former_reviewer_does_not_wake_them(self) -> None:
        """An `assign` that could not settle the handoff leaves it pending on the board."""
        runtime = self.board()
        self.scan(runtime, replay=True)
        self.edit(lambda _state, task: task.update(reviewer=self.NEW))
        self.assertEqual(
            [(h["to"], h["status"]) for h in ai_status.load_state()["handoffs"] if h["task_id"] == self.TASK],
            [(self.OLD, "pending")],
        )
        for replay in (False, False, False, True):
            self.tick(runtime, replay=replay)
        self.assertEqual(self.agents(self.TASK), [self.NEW])
        self.assertNotIn((self.TASK, self.OLD), {row[:2] for row in self.queued()})

    def test_boot_recovery_and_retry_judge_a_notification_by_the_same_rule(self) -> None:
        for reassigned in (True, False):
            with self.subTest(reassigned=reassigned):
                self.fresh()
                runtime = self.board()
                self.scan(runtime, replay=True)
                self.tick(runtime)
                run = next(w for w in runtime["workers"].values() if w["task_id"] == self.TASK)
                self.assertIsNone(worker_failure_policy._execution_authority_refusal(self.config, run))
                # The supervisor stops, its run is gone, and the board moves on.
                runtime["workers"].pop(run["run_id"])
                Path(self.config["paths"]["state_file"]).write_text(json.dumps(runtime), encoding="utf-8")
                event_id = run["queue_event_id"]
                self.assertEqual(runtime["queue"]["events"][event_id]["status"], "started")
                if reassigned:
                    self.assign(self.TASK, self.OWNER, self.NEW)
                    self.assertIsNotNone(worker_failure_policy._execution_authority_refusal(self.config, run))
                supervisor.reconcile_runtime_on_boot(self.config, runtime)
                self.assertEqual(
                    runtime["queue"]["events"][event_id]["status"], "completed" if reassigned else "queued"
                )
                for _round in range(3):
                    self.tick(runtime)
                self.assertEqual(self.agents(self.TASK), [self.OLD, self.NEW if reassigned else self.OLD])

    def test_two_round_same_sha_and_different_sha_review_dispatch_reuse_worktree(self) -> None:
        """Formal watcher + supervisor + prepare_worker_workspace + real CodexAdapter reuse one worktree."""
        import time

        import adapters.base as adapters_base
        from adapters.codex import CodexAdapter

        self.fresh()
        runtime = self.board(watcher=True)
        root = ai_status.STATUS_ROOT
        repo = root / "repository"
        repo.mkdir()
        remote = root / "origin.git"
        iso_tmpdir = root / "iso-tmpdir"
        iso_tmpdir.mkdir()
        logs_dir = root / "logs"
        logs_dir.mkdir()
        fake_codex = root / "fake-codex"
        fake_codex.write_text(
            "#!/usr/bin/env python3\n"
            "import json, os, re, subprocess, sys\n"
            "from pathlib import Path\n"
            "cwd = os.getcwd()\n"
            "scratch = Path(os.environ['ORCH_SCRATCH_DIR'])\n"
            "run_id = os.environ['ORCH_RUN_ID']\n"
            "prompt = sys.argv[-1]\n"
            "diff_match = re.search(r'git diff ([0-9a-f]{40}\\.\\.\\.[0-9a-f]{40})', prompt)\n"
            "show_match = re.search(r'git show ([0-9a-f]{40}):<path>', prompt)\n"
            "head_sha = subprocess.run(['git', 'rev-parse', 'HEAD'], cwd=cwd, check=True, capture_output=True, text=True).stdout.strip()\n"
            "board = json.loads((Path(os.environ['PANTHEON_STATUS_ROOT']) / 'ai-status.json').read_text())\n"
            "sub = next(t for t in board['tasks'] if t['id'] == " + repr(self.TASK) + ")[ 'review_submission']\n"
            "source_head, source_base = sub['source_head'], sub['source_base']\n"
            "diff_range = diff_match.group(1) if diff_match else f'{source_base}...{source_head}'\n"
            "diff_out = subprocess.run(['git', 'diff', diff_range], cwd=cwd, check=True, capture_output=True, text=True).stdout\n"
            "show_out = ''\n"
            "if show_match:\n"
            "    show_out = subprocess.run(['git', 'show', f'{show_match.group(1)}:src/app.py'], cwd=cwd, check=True, capture_output=True, text=True).stdout.strip()\n"
            "(scratch / 'review-note.txt').write_text(f'{run_id} {show_out}\\n', encoding='utf-8')\n"
            "(scratch / 'adapter-receipt.json').write_text(json.dumps({\n"
            "    'run_id': run_id,\n"
            "    'scratch_dir': str(scratch),\n"
            "    'tmpdir': os.environ.get('TMPDIR', ''),\n"
            "    'cwd': cwd,\n"
            "    'diff_cmd': diff_match.group(0) if diff_match else None,\n"
            "    'diff_out': diff_out,\n"
            "    'head_sha': head_sha, 'source_head': source_head, 'source_base': source_base,\n"
            "    'show_out': show_out,\n"
            "}), encoding='utf-8')\n"
            "sys.exit(0 if head_sha == source_head else 42)\n",
            encoding="utf-8",
        )
        os.chmod(fake_codex, 0o755)

        def git(*args: str, cwd: Path = repo) -> str:
            return subprocess.run(
                ["git", *args], cwd=cwd, check=True, capture_output=True, text=True,
            ).stdout.strip()

        git("init", "--bare", str(remote))
        git("init", "-b", "dev")
        git("config", "user.name", "Review Reuse Test")
        git("config", "user.email", "reuse@example.com")
        (repo / "src").mkdir()
        (repo / "src" / "app.py").write_text("base1\n", encoding="utf-8")
        git("add", ".")
        git("commit", "-m", "base1")
        source_base_1 = git("rev-parse", "HEAD")
        git("checkout", "-b", f"task/{self.TASK}")
        (repo / "src" / "app.py").write_text("v1\n", encoding="utf-8")
        git("commit", "-am", "v1")
        sha1 = git("rev-parse", "HEAD")
        git("checkout", "dev")
        git("remote", "add", "origin", str(remote))
        git("push", "origin", "dev", f"task/{self.TASK}")

        self.config["coordination"]["repositories"] = {
            "pantheon": {"local_path": str(repo), "default_branch": "dev"},
        }
        self.config["worker_worktrees"] = {"root": str(root / "workspaces")}
        self.config.setdefault("providers", {}).setdefault("codex", {})
        self.config["providers"]["codex"].setdefault("codex", {})
        self.config["providers"]["codex"]["codex"]["cli"] = str(fake_codex)
        self.config["providers"]["codex"]["codex"]["dangerously_bypass"] = False
        # Seed watcher baseline with no handoff and task in_progress, then transition to
        # review so ALL 4 rounds run via normal `self.scan(runtime, replay=False)`!
        self.edit(lambda state, task, base=source_base_1, head=sha1: (
            state.update(tasks=[{**task, "status": "in_progress"}], handoffs=[]),
        ))
        self.scan(runtime, replay=False)
        self.edit(lambda state, task, base=source_base_1, head=sha1: (
            task.update(status="review"),
            state.update(tasks=[task], handoffs=[]),
            task["review_submission"].update(remote_sha=head, source_base=base, source_head=head),
        ))
        ai_status.resolve_task_sha.return_value = sha1
        ai_status.resolve_task_checkout_sha.return_value = sha1

        expected_scratch_files = frozenset({"review-note.txt", "adapter-receipt.json"})

        def copy_metrics(rdir: Path) -> tuple[int, int]:
            unexpected = [p for p in rdir.iterdir() if p.name not in expected_scratch_files]
            total_bytes = 0
            for item in unexpected:
                if item.is_dir() and not item.is_symlink():
                    total_bytes += sum(
                        max(p.lstat().st_size, p.lstat().st_blocks * 512)
                        for p in item.rglob("*") if p.is_file() or p.is_symlink()
                    )
                else:
                    st = item.lstat()
                    total_bytes += max(st.st_size, st.st_blocks * 512)
            return len(unexpected), total_bytes

        # Sanity-check that copy_metrics detects root-level archives (e.g. repo.tar.gz).
        probe_dir = root / "archive-metric-probe"
        probe_dir.mkdir()
        (probe_dir / "repo.tar.gz").write_bytes(b"archive-bytes" * 40)
        self.assertEqual(copy_metrics(probe_dir)[0], 1)
        self.assertGreater(copy_metrics(probe_dir)[1], 0)
        (probe_dir / "repo.tar.gz").unlink()
        probe_dir.rmdir()

        def wait_receipt(run_info: dict[str, Any]) -> tuple[dict[str, Any], dict[str, Any]]:
            status_path = Path(run_info["runner_status_path"])
            scratch_dir = status_path.parents[1] / "scratch" / run_info["run_id"]
            receipt_path = scratch_dir / "adapter-receipt.json"
            deadline = time.monotonic() + 60.0
            terminal: dict[str, Any] | None = None
            while time.monotonic() < deadline:
                if status_path.exists():
                    try:
                        st = json.loads(status_path.read_text(encoding="utf-8"))
                    except ValueError:
                        st = {}
                    if st.get("status") in {"completed", "failed"}:
                        terminal = st
                        break
                time.sleep(0.02)
            self.assertIsNotNone(terminal, f"runner did not reach terminal status for {run_info['run_id']}")
            assert terminal is not None
            self.assertEqual(terminal.get("status"), "completed", terminal)
            self.assertEqual(terminal.get("exit_code"), 0, terminal)
            self.assertTrue(bool(terminal.get("finished_at")), terminal)
            self.assertTrue(receipt_path.exists(), f"fake codex did not write {receipt_path}")
            return json.loads(receipt_path.read_text(encoding="utf-8")), terminal

        def real_log_path(prefix: str, target: str) -> Path:
            return logs_dir / f"{prefix}-{target}-{time.time_ns()}.log"

        real_adapter = CodexAdapter(config=self.config, provider_capabilities={})
        captured_requests: list[Any] = []
        real_deliver = real_adapter.deliver

        def capture_deliver(request: Any, *args: Any, **kwargs: Any) -> Any:
            captured_requests.append(request)
            return real_deliver(request, *args, **kwargs)

        real_adapter.deliver = capture_deliver
        workspaces: list[Path] = []
        scratch_dirs: list[Path] = []
        round_copies: list[int] = []
        round_bytes: list[int] = []
        note_bytes: list[int] = []
        wt_counts: list[int] = []
        terminals: list[dict[str, Any]] = []

        with mock.patch.dict(os.environ, {"TMPDIR": str(iso_tmpdir)}), \
             mock.patch.object(adapters_base, "runtime_log_path", side_effect=real_log_path), \
             mock.patch.object(supervisor, "build_adapter", return_value=real_adapter), \
             mock.patch.object(supervisor, "prepare_worker_workspace", wraps=_PREPARE_WORKSPACE):
            # Round 1 (SHA1, source_base_1) via normal watcher scan (replay=False)
            self.scan(runtime, replay=False)
            supervisor.process_queue(self.config, runtime, {})
            run1 = self.last_run(runtime)
            rec1, term1 = wait_receipt(run1)
            terminals.append(term1)
            ws1 = Path(rec1["cwd"])
            s1 = Path(rec1["scratch_dir"])
            self.assertEqual(git("rev-parse", "HEAD", cwd=ws1), sha1)
            self.assertEqual(rec1["show_out"], "v1")
            self.assertEqual(rec1["diff_cmd"], f"git diff {source_base_1}...{sha1}")
            self.assertEqual((rec1["head_sha"], rec1["source_head"], rec1["source_base"]), (sha1, sha1, source_base_1))
            self.assertIn("+v1", rec1["diff_out"])
            self.assertEqual(rec1["tmpdir"], str(iso_tmpdir))
            c1, b1 = copy_metrics(s1)
            self.assertEqual({p.name for p in s1.iterdir()}, expected_scratch_files)
            workspaces.append(ws1)
            scratch_dirs.append(s1)
            round_copies.append(c1)
            round_bytes.append(b1)
            note_bytes.append((s1 / "review-note.txt").lstat().st_size)
            wt_counts.append(len([ln for ln in git("worktree", "list", "--porcelain").splitlines() if ln.startswith("worktree ")]) - 1)

            # Round 2: same task and SAME SHA1 re-review (via handoff from re_review + normal scan).
            run1.update(
                status=term1["status"],
                runner_status=term1["status"],
                exit_code=term1["exit_code"],
                finished_at=term1["finished_at"],
            )
            self.command(self.OWNER, "re_review", self.TASK, "Same SHA second review")
            self.scan(runtime, replay=False)
            supervisor.process_queue(self.config, runtime, {})
            run2 = self.last_run(runtime)
            rec2, term2 = wait_receipt(run2)
            terminals.append(term2)
            ws2 = Path(rec2["cwd"])
            s2 = Path(rec2["scratch_dir"])
            self.assertEqual(ws2, ws1)
            self.assertEqual(git("rev-parse", "HEAD", cwd=ws2), sha1)
            self.assertEqual(rec2["show_out"], "v1")
            self.assertEqual(rec2["diff_cmd"], f"git diff {source_base_1}...{sha1}")
            self.assertEqual((rec2["head_sha"], rec2["source_head"], rec2["source_base"]), (sha1, sha1, source_base_1))
            self.assertIn("+v1", rec2["diff_out"])
            c2, b2 = copy_metrics(s2)
            self.assertEqual({p.name for p in s2.iterdir()}, expected_scratch_files)
            workspaces.append(ws2)
            scratch_dirs.append(s2)
            round_copies.append(c2)
            round_bytes.append(b2)
            note_bytes.append((s2 / "review-note.txt").lstat().st_size)
            wt_counts.append(len([ln for ln in git("worktree", "list", "--porcelain").splitlines() if ln.startswith("worktree ")]) - 1)

            # Round 3: DIFFERENT source_base_2 and DIFFERENT SHA2, truly MERGED PR (task branch
            # deleted, dev moved ahead) — PURE SHA+source_base change while staying in status=review
            # (NO status flip, NO new handoff, NO replay=True)!
            run2.update(
                status=term2["status"],
                runner_status=term2["status"],
                exit_code=term2["exit_code"],
                finished_at=term2["finished_at"],
            )
            git("checkout", "dev")
            git("merge", "-q", "--no-ff", sha1, "-m", f"merge {self.TASK} v1")
            (repo / "src" / "base_only.txt").write_text("base2-marker\n", encoding="utf-8")
            git("add", "src/base_only.txt")
            git("commit", "-m", "advance dev to source_base_2")
            source_base_2 = git("rev-parse", "HEAD")
            self.assertNotEqual(source_base_2, source_base_1)
            git("push", "origin", "dev")
            git("checkout", "-b", f"task/{self.TASK}-v2", source_base_2)
            (repo / "src" / "app.py").write_text("v2\n", encoding="utf-8")
            git("commit", "-am", "v2")
            sha2 = git("rev-parse", "HEAD")
            git("push", "origin", "--delete", f"task/{self.TASK}")
            git("push", "origin", f"HEAD:refs/heads/task/{self.TASK}")
            git("checkout", "dev")
            git("merge", "-q", "--no-ff", sha2, "-m", f"merge {self.TASK}")
            merge_sha = git("rev-parse", "HEAD")
            git("push", "origin", "dev")
            # Simulate post-merge state: remote & local task branch deleted and dev moved past merge_sha.
            git("push", "origin", "--delete", f"task/{self.TASK}")
            if git("rev-parse", "--abbrev-ref", "HEAD", cwd=ws1) == f"task/{self.TASK}":
                git("checkout", "-q", "--detach", sha1, cwd=ws1)
            git("branch", "-D", f"task/{self.TASK}")
            git("branch", "-D", f"task/{self.TASK}-v2")
            (repo / "src" / "app.py").write_text("v3-dev-moved\n", encoding="utf-8")
            git("commit", "-am", "advance dev beyond merged sha2")
            git("push", "origin", "dev")
            self.assertNotEqual(git("rev-parse", "origin/dev"), merge_sha)
            self.assertNotEqual(git("rev-parse", "origin/dev"), sha2)
            self.assertEqual(git("diff", f"origin/dev...{sha2}"), "")
            # Pure review_submission update staying in status=review with NO handoffs!
            self.edit(lambda state, task, base=source_base_2, head=sha2, mc=merge_sha: (
                state.update(handoffs=[]),
                task["review_submission"].update(
                    remote_sha=head, source_base=base, source_head=head,
                    merged_at="2026-12-14T16:00:00Z", merge_commit=mc,
                ),
            ))
            ai_status.resolve_task_sha.return_value = None
            ai_status.resolve_task_checkout_sha.return_value = sha2
            ai_status.task_pr_ci_status.return_value = ("MERGED", "success")
            self.scan(runtime, replay=False)
            supervisor.process_queue(self.config, runtime, {})
            run3 = self.last_run(runtime)
            self.assertNotEqual(run3["run_id"], run2["run_id"])
            rec3, term3 = wait_receipt(run3)
            terminals.append(term3)
            ws3 = Path(rec3["cwd"])
            s3 = Path(rec3["scratch_dir"])
            self.assertEqual(ws3, ws1)
            self.assertEqual(git("rev-parse", "HEAD", cwd=ws3), sha2)
            self.assertEqual((ws3 / "src" / "app.py").read_text(encoding="utf-8"), "v2\n")
            self.assertEqual(rec3["show_out"], "v2")
            self.assertEqual(rec3["diff_cmd"], f"git diff {source_base_2}...{sha2}")
            self.assertEqual((rec3["head_sha"], rec3["source_head"], rec3["source_base"]), (sha2, sha2, source_base_2))
            self.assertIn("+v2", rec3["diff_out"])
            self.assertNotIn("base2-marker", rec3["diff_out"])
            self.assertNotIn("v3-dev-moved", rec3["diff_out"])
            self.assertTrue(captured_requests[-1].metadata.get("review_head_immutable"))
            self.assertEqual(captured_requests[-1].metadata.get("review_head"), sha2)
            c3, b3 = copy_metrics(s3)
            self.assertEqual({p.name for p in s3.iterdir()}, expected_scratch_files)
            workspaces.append(ws3)
            scratch_dirs.append(s3)
            round_copies.append(c3)
            round_bytes.append(b3)
            note_bytes.append((s3 / "review-note.txt").lstat().st_size)
            wt_counts.append(len([ln for ln in git("worktree", "list", "--porcelain").splitlines() if ln.startswith("worktree ")]) - 1)

        # Round 4 (watcher queue-to-start pure SHA+source_base switch, replay=False):
        # Advance dev to source_base_3, branch merged deleted-branch SHA3.
        # Normal scan observes SHA2 with a changed base, then switches to
        # merged SHA3 AFTER real prepare. Both heads are genuinely merged, so
        # the normal refresh policy can reuse the old worktree safely.
        run3.update(
            status=term3["status"],
            runner_status=term3["status"],
            exit_code=term3["exit_code"],
            finished_at=term3["finished_at"],
        )
        git("checkout", "dev")
        (repo / "src" / "base3_only.txt").write_text("base3-marker\n", encoding="utf-8")
        git("add", "src/base3_only.txt")
        git("commit", "-m", "advance dev to source_base_3")
        source_base_3 = git("rev-parse", "HEAD")
        self.assertNotEqual(source_base_3, source_base_2)
        git("push", "origin", "dev")
        git("checkout", "-b", f"task/{self.TASK}-v3", source_base_3)
        (repo / "src" / "app.py").write_text("v3-merged\n", encoding="utf-8")
        git("commit", "-am", "v3-merged")
        sha3 = git("rev-parse", "HEAD")
        git("push", "origin", f"HEAD:refs/heads/task/{self.TASK}")
        git("checkout", "dev")
        git("merge", "-q", "--no-ff", sha3, "-m", f"merge {self.TASK} v3")
        merge_sha3 = git("rev-parse", "HEAD")
        git("push", "origin", "dev")
        git("push", "origin", "--delete", f"task/{self.TASK}")
        git("branch", "-D", f"task/{self.TASK}-v3")
        (repo / "src" / "app.py").write_text("v4-dev-moved\n", encoding="utf-8")
        git("commit", "-am", "advance dev beyond merged sha3")
        git("push", "origin", "dev")
        # Queue a base-only change on the already merged SHA2, no replay.
        self.edit(lambda state, task, base=source_base_1, head=sha2, mc=merge_sha: (
            state.update(handoffs=[]),
            task["review_submission"].update(
                remote_sha=head, source_base=base, source_head=head,
                merged_at="2026-12-14T16:30:00Z", merge_commit=mc,
            ),
        ))
        ai_status.resolve_task_sha.return_value = None
        ai_status.resolve_task_checkout_sha.return_value = sha2
        ai_status.task_pr_ci_status.return_value = ("MERGED", "success")
        def prepare_then_switch(*args: Any, **kwargs: Any) -> tuple[bool, Any]:
            result = _PREPARE_WORKSPACE(*args, **kwargs)
            self.assertTrue(result[0], result)
            self.assertEqual(git("rev-parse", "HEAD", cwd=Path(args[2].metadata["workspace_path"])), sha2)
            self.edit(lambda state, task, base=source_base_3, head=sha3, mc=merge_sha3: (
                state.update(handoffs=[]),
                task["review_submission"].update(
                    remote_sha=head, source_base=base, source_head=head,
                    merged_at="2026-12-14T17:00:00Z", merge_commit=mc,
                ),
            ))
            ai_status.resolve_task_checkout_sha.return_value = sha3
            return result

        with mock.patch.dict(os.environ, {"TMPDIR": str(iso_tmpdir)}), \
             mock.patch.object(adapters_base, "runtime_log_path", side_effect=real_log_path), \
             mock.patch.object(supervisor, "build_adapter", return_value=real_adapter), \
             mock.patch.object(supervisor, "prepare_worker_workspace", wraps=_PREPARE_WORKSPACE):
            self.scan(runtime, replay=False)
            with mock.patch.object(supervisor, "prepare_worker_workspace", side_effect=prepare_then_switch):
                supervisor.process_queue(self.config, runtime, {})
            self.assertEqual(len(captured_requests), 3)  # zero stale runner starts
            # Stale prepared SHA2 event was skipped (last run is still run3).
            self.assertEqual(self.last_run(runtime)["run_id"], run3["run_id"])
            # Normal re-scan (replay=False) now queues SHA3 and launches cleanly on SHA3.
            self.scan(runtime, replay=False)
            supervisor.process_queue(self.config, runtime, {})
            run4 = self.last_run(runtime)
            self.assertNotEqual(run4["run_id"], run3["run_id"], runtime["queue"])
            rec4, term4 = wait_receipt(run4)
            terminals.append(term4)
            ws4 = Path(rec4["cwd"])
            s4 = Path(rec4["scratch_dir"])
            self.assertEqual(ws4, ws1)
            self.assertEqual(git("rev-parse", "HEAD", cwd=ws4), sha3)
            self.assertEqual((ws4 / "src" / "app.py").read_text(encoding="utf-8"), "v3-merged\n")
            self.assertEqual(rec4["show_out"], "v3-merged")
            self.assertEqual(rec4["diff_cmd"], f"git diff {source_base_3}...{sha3}")
            self.assertEqual(len(captured_requests), 4)  # exactly one legal replacement
            self.assertEqual((rec4["head_sha"], rec4["source_head"], rec4["source_base"]), (sha3, sha3, source_base_3))
            self.assertIn("+v3-merged", rec4["diff_out"])
            self.assertNotIn("base3-marker", rec4["diff_out"])
            self.assertNotIn("v4-dev-moved", rec4["diff_out"])
            c4, b4 = copy_metrics(s4)
            self.assertEqual({p.name for p in s4.iterdir()}, expected_scratch_files)
            workspaces.append(ws4)
            scratch_dirs.append(s4)
            round_copies.append(c4)
            round_bytes.append(b4)
            note_bytes.append((s4 / "review-note.txt").lstat().st_size)
            wt_counts.append(len([ln for ln in git("worktree", "list", "--porcelain").splitlines() if ln.startswith("worktree ")]) - 1)

        self.assertEqual([(t["status"], t["exit_code"]) for t in terminals], [("completed", 0)] * 4)
        # Zero copies or root-level archives in every adapter-allocated ORCH_SCRATCH_DIR and isolated TMPDIR.
        self.assertEqual(round_copies, [0, 0, 0, 0])
        self.assertEqual(round_bytes, [0, 0, 0, 0])
        self.assertEqual(list(iso_tmpdir.iterdir()), [])
        self.assertEqual(wt_counts, [1, 1, 1, 1])
        self.assertEqual(len(set(workspaces)), 1)
        self.assertEqual(len(set(scratch_dirs)), 4)
        self.assertTrue(all(0 < nb < 256 for nb in note_bytes))
        self.assertTrue(all(p.parent.name == "scratch" and p.name.startswith("codex-") for p in scratch_dirs))
        for sd in scratch_dirs:
            self.assertTrue((sd / "review-note.txt").exists())

    def test_missing_source_binding_never_emits_board_sha_diff_command(self) -> None:
        """When a review event omits submitted_sha, render_wakeup_message must NOT invent one from ai-status.json."""
        self.fresh()
        self.board(watcher=True)
        self.edit(lambda state, task: (
            state.update(tasks=[task]),
            task["review_submission"].update(
                remote_sha="1" * 40,
                source_base="0" * 40,
                source_head="1" * 40,
                merged_at="2027-01-01T00:00:00Z",
                merge_commit="2" * 40,
            ),
        ))
        event = {
            "task_id": self.TASK,
            "reason": "review_ready_dispatch",
            "target_agent": "codex",
            "task": {"id": self.TASK, "status": "review"},
        }
        msg = watch_events.render_wakeup_message(self.config, event, "codex")
        self.assertNotIn("1" * 40, msg)
        self.assertNotIn("0" * 40, msg)
        self.assertIn("git rev-parse HEAD", msg)
        self.assertIn("git diff <canonical-source-base>...HEAD", msg)
        self.assertIn("git show HEAD:<path>", msg)
        # A SHA-only old notification cannot acquire today's source_base even
        # when its SHA still matches the board: the base may have changed alone.
        event["task"]["review_head"] = "1" * 40
        msg = watch_events.render_wakeup_message(self.config, event, "codex")
        self.assertNotIn("0" * 40, msg)
        self.assertIn("git diff <canonical-source-base>..." + "1" * 40, msg)

    def test_direct_dispatch_merged_deleted_branch_switch_matches_worktree_and_diff(self) -> None:
        """Direct consumer contract with real workspaces/adapter, not producer integration.

        #2259 still owns the producer missing source_base/source_head. Explicitly
        supply the observed snapshot in this fixture only, and test the raw
        producer's fail-closed behavior separately. Never infer it at launch.
        """
        import time

        import adapters.base as adapters_base
        from adapters.codex import CodexAdapter

        self.fresh()
        runtime = self.board(watcher=True)
        root = ai_status.STATUS_ROOT
        repo = root / "direct-repo"
        repo.mkdir()
        remote = root / "direct-origin.git"
        iso_tmpdir = root / "direct-tmpdir"
        iso_tmpdir.mkdir()
        logs_dir = root / "direct-logs"
        logs_dir.mkdir()
        fake_codex = root / "fake-codex-direct"
        fake_codex.write_text(
            "#!/usr/bin/env python3\n"
            "import json, os, re, subprocess, sys\n"
            "from pathlib import Path\n"
            "cwd = os.getcwd()\n"
            "scratch = Path(os.environ['ORCH_SCRATCH_DIR'])\n"
            "run_id = os.environ['ORCH_RUN_ID']\n"
            "prompt = sys.argv[-1]\n"
            "fixed_diff = re.search(r'git diff ([0-9a-f]{40}\\.\\.\\.[0-9a-f]{40})', prompt)\n"
            "head_sha = subprocess.run(['git', 'rev-parse', 'HEAD'], cwd=cwd, check=True, capture_output=True, text=True).stdout.strip()\n"
            "app_text = (Path(cwd) / 'src' / 'app.py').read_text(encoding='utf-8')\n"
            "# Resolve canonical source_base/source_head from ai-status.json (NO fixed TEST_SOURCE_BASE env var!).\n"
            "status_root = Path(os.environ['PANTHEON_STATUS_ROOT'])\n"
            "board = json.loads((status_root / 'ai-status.json').read_text(encoding='utf-8'))\n"
            "task = next(t for t in board['tasks'] if t['id'] == " + repr(self.TASK) + ")\n"
            "sub = task['review_submission']\n"
            "base_sha = sub['source_base']\n"
            "source_head = sub['source_head']\n"
            "actual_diff = subprocess.run(['git', 'diff', f'{base_sha}...{source_head}'], cwd=cwd, check=True, capture_output=True, text=True).stdout\n"
            "(scratch / 'review-note.txt').write_text(f'{run_id} {head_sha}\\n', encoding='utf-8')\n"
            "(scratch / 'adapter-receipt.json').write_text(json.dumps({\n"
            "    'run_id': run_id, 'scratch_dir': str(scratch), 'cwd': cwd,\n"
            "    'head_sha': head_sha, 'source_base': base_sha, 'source_head': source_head,\n"
            "    'app_text': app_text,\n"
            "    'fixed_diff_cmd': fixed_diff.group(0) if fixed_diff else None,\n"
            "    'actual_diff': actual_diff, 'prompt': prompt,\n"
            "}), encoding='utf-8')\n"
            "sys.exit(0 if head_sha == source_head else 42)\n",
            encoding="utf-8",
        )
        os.chmod(fake_codex, 0o755)

        def git(*args: str, cwd: Path = repo) -> str:
            return subprocess.run(
                ["git", *args], cwd=cwd, check=True, capture_output=True, text=True,
            ).stdout.strip()

        git("init", "--bare", str(remote))
        git("init", "-b", "dev")
        git("config", "user.name", "Direct Dispatch Test")
        git("config", "user.email", "direct@example.com")
        (repo / "src").mkdir()
        (repo / "src" / "app.py").write_text("base1\n", encoding="utf-8")
        git("add", ".")
        git("commit", "-m", "base1")
        source_base_1 = git("rev-parse", "HEAD")

        # Merged deleted-branch SHA1 branched from source_base_1.
        git("checkout", "-b", f"task/{self.TASK}")
        (repo / "src" / "app.py").write_text("v1\n", encoding="utf-8")
        git("commit", "-am", "v1")
        sha1 = git("rev-parse", "HEAD")
        git("remote", "add", "origin", str(remote))
        git("push", "origin", "dev", f"task/{self.TASK}")
        git("checkout", "dev")
        git("merge", "-q", "--no-ff", sha1, "-m", "merge v1")
        merge1 = git("rev-parse", "HEAD")
        git("push", "origin", "dev")
        git("push", "origin", "--delete", f"task/{self.TASK}")
        git("branch", "-D", f"task/{self.TASK}")

        # Advance dev to DISTINCT source_base_2, then branch merged deleted-branch SHA2.
        (repo / "src" / "base2_only.txt").write_text("base2-direct\n", encoding="utf-8")
        git("add", "src/base2_only.txt")
        git("commit", "-m", "advance dev to source_base_2")
        source_base_2 = git("rev-parse", "HEAD")
        self.assertNotEqual(source_base_2, source_base_1)
        git("push", "origin", "dev")
        git("checkout", "-b", f"task/{self.TASK}", source_base_2)
        (repo / "src" / "app.py").write_text("v2\n", encoding="utf-8")
        git("commit", "-am", "v2")
        sha2 = git("rev-parse", "HEAD")
        git("push", "origin", f"task/{self.TASK}")
        git("checkout", "dev")
        git("merge", "-q", "--no-ff", sha2, "-m", "merge v2")
        merge2 = git("rev-parse", "HEAD")
        git("push", "origin", "dev")
        git("push", "origin", "--delete", f"task/{self.TASK}")
        git("branch", "-D", f"task/{self.TASK}")
        (repo / "src" / "app.py").write_text("v3-dev-moved\n", encoding="utf-8")
        git("commit", "-am", "advance dev")
        git("push", "origin", "dev")

        self.config["coordination"]["repositories"] = {
            "pantheon": {"local_path": str(repo), "default_branch": "dev"},
        }
        self.config["worker_worktrees"] = {"root": str(root / "direct-workspaces")}
        self.config.setdefault("providers", {}).setdefault("codex", {}).setdefault("codex", {})
        self.config["providers"]["codex"]["codex"]["cli"] = str(fake_codex)
        self.config["providers"]["codex"]["codex"]["dangerously_bypass"] = False

        # Both SHA1 and SHA2 are already merged with deleted task branches.
        ai_status.resolve_task_sha.return_value = None
        ai_status.resolve_task_checkout_sha.return_value = sha1
        ai_status.task_pr_ci_status.return_value = ("MERGED", "success")

        # Start board at merged deleted-branch SHA1 (source_base_1).
        self.edit(lambda state, task, b=source_base_1, h=sha1, m=merge1: (
            state.update(tasks=[task], handoffs=[h0 for h0 in state["handoffs"] if h0["task_id"] == self.TASK]),
            task["review_submission"].update(
                remote_sha=h, source_base=b, source_head=h,
                merged_at="2027-01-01T00:00:00Z", merge_commit=m,
            ),
        ))

        def wait_receipt(run_info: dict[str, Any], expected_exit: int = 0) -> tuple[dict[str, Any], dict[str, Any]]:
            status_path = Path(run_info["runner_status_path"])
            scratch_dir = status_path.parents[1] / "scratch" / run_info["run_id"]
            receipt_path = scratch_dir / "adapter-receipt.json"
            deadline = time.monotonic() + 60.0
            terminal = None
            while time.monotonic() < deadline:
                if status_path.exists():
                    try:
                        st = json.loads(status_path.read_text(encoding="utf-8"))
                    except ValueError:
                        st = {}
                    if st.get("status") in {"completed", "failed"}:
                        terminal = st
                        break
                time.sleep(0.02)
            self.assertIsNotNone(terminal)
            assert terminal is not None
            self.assertEqual(terminal.get("status"), "completed" if expected_exit == 0 else "failed", terminal)
            self.assertEqual(terminal.get("exit_code"), expected_exit, terminal)
            return json.loads(receipt_path.read_text(encoding="utf-8")), terminal

        def real_log_path(prefix: str, target: str) -> Path:
            return logs_dir / f"{prefix}-{target}-{time.time_ns()}.log"

        def enqueue_direct() -> tuple[dict[str, Any], str]:
            status_doc = watch_events.load_status(self.config)
            task_cur = next(t for t in status_doc["tasks"] if t["id"] == self.TASK)
            reviewer_display = str(task_cur.get("reviewer") or "").strip()
            reviewer_id = reviewer_display.lower()
            ev = dispatch_engine.build_dispatch_event(
                task_cur,
                reviewer_display,
                "review_ready_dispatch",
                {self.TASK: task_cur},
            )
            # Test-only upstream contract; production build_dispatch_event is
            # intentionally NOT patched or replaced by a second generator.
            observed = watch_events.build_snapshot(self.config, status_doc)["tasks"][self.TASK]
            for field in ("review_head", "source_base", "source_head", "pre_review_at"):
                ev["task"][field] = observed.get(field)
            rendered = watch_events.render_wakeup_message(self.config, ev, reviewer_id)
            self.assertTrue(watch_events.queue_delivery_event(self.config, ev))
            runtime["queue"] = watch_events.load_runtime_state(self.config)["queue"]
            return ev, rendered

        real_adapter = CodexAdapter(config=self.config, provider_capabilities={})
        with mock.patch.dict(os.environ, {"TMPDIR": str(iso_tmpdir), "PANTHEON_STATUS_ROOT": str(root)}), \
             mock.patch.object(adapters_base, "runtime_log_path", side_effect=real_log_path), \
             mock.patch.object(supervisor, "build_adapter", return_value=real_adapter), \
             mock.patch.object(supervisor, "prepare_worker_workspace", wraps=_PREPARE_WORKSPACE):
            # Round 1: direct dispatch for merged deleted-branch SHA1 (source_base_1).
            _ev1, msg1 = enqueue_direct()
            self.assertIn(f"git diff {source_base_1}...{sha1}", msg1)
            supervisor.process_queue(self.config, runtime, {})
            run1 = self.last_run(runtime)
            rec1, term1 = wait_receipt(run1)
            ws1 = Path(rec1["cwd"])
            self.assertEqual((term1["status"], term1["exit_code"]), ("completed", 0))
            self.assertEqual(rec1["head_sha"], sha1)
            self.assertEqual(rec1["source_base"], source_base_1)
            self.assertEqual(rec1["source_head"], sha1)
            self.assertEqual(rec1["app_text"], "v1\n")
            self.assertEqual(rec1["fixed_diff_cmd"], f"git diff {source_base_1}...{sha1}")
            self.assertIn("+v1", rec1["actual_diff"])
            self.assertEqual({p.name for p in Path(rec1["scratch_dir"]).iterdir()}, {"review-note.txt", "adapter-receipt.json"})

            # Round 2: same-SHA re-review of SHA1 via direct dispatch reuses ws1 with 0 copies.
            run1.update(status=term1["status"], runner_status=term1["status"], exit_code=term1["exit_code"], finished_at=term1["finished_at"])
            _ev2, msg2 = enqueue_direct()
            self.assertIn(f"git diff {source_base_1}...{sha1}", msg2)
            supervisor.process_queue(self.config, runtime, {})
            run2 = self.last_run(runtime)
            rec2, term2 = wait_receipt(run2)
            self.assertEqual((term2["status"], term2["exit_code"]), ("completed", 0))
            self.assertEqual(Path(rec2["cwd"]), ws1)
            self.assertEqual(rec2["head_sha"], sha1)
            self.assertEqual(rec2["source_base"], source_base_1)
            self.assertEqual(rec2["app_text"], "v1\n")
            self.assertEqual({p.name for p in Path(rec2["scratch_dir"]).iterdir()}, {"review-note.txt", "adapter-receipt.json"})

            # Round 3: queue the observed SHA1, switch board to merged SHA2,
            # refuse the old event, then explicitly enqueue the new source.
            run2.update(status=term2["status"], runner_status=term2["status"], exit_code=term2["exit_code"], finished_at=term2["finished_at"])
            _ev3, msg3 = enqueue_direct()
            self.assertIn(f"git diff {source_base_1}...{sha1}", msg3)
            self.edit(lambda _state, task, b=source_base_2, h=sha2, m=merge2: task["review_submission"].update(
                remote_sha=h, source_base=b, source_head=h,
                merged_at="2027-01-01T01:00:00Z", merge_commit=m,
            ))
            ai_status.resolve_task_checkout_sha.return_value = sha2
            supervisor.process_queue(self.config, runtime, {})
            self.assertEqual(self.last_run(runtime)["run_id"], run2["run_id"])
            enqueue_direct()
            supervisor.process_queue(self.config, runtime, {})
            run3 = self.last_run(runtime)
            rec3, term3 = wait_receipt(run3)

        self.assertEqual((term3["status"], term3["exit_code"]), ("completed", 0))
        self.assertEqual(Path(rec3["cwd"]), ws1)
        self.assertEqual(rec3["head_sha"], sha2)
        self.assertEqual(rec3["source_base"], source_base_2)
        self.assertEqual(rec3["source_head"], sha2)
        self.assertEqual(rec3["app_text"], "v2\n")
        self.assertEqual(rec3["fixed_diff_cmd"], f"git diff {source_base_2}...{sha2}")
        self.assertNotIn(sha1, rec3["prompt"])
        self.assertIn("+v2", rec3["actual_diff"])
        self.assertNotIn("base2-direct", rec3["actual_diff"])
        self.assertNotIn("v3-dev-moved", rec3["actual_diff"])
        self.assertEqual({p.name for p in Path(rec3["scratch_dir"]).iterdir()}, {"review-note.txt", "adapter-receipt.json"})
        self.assertEqual(len({rec1["scratch_dir"], rec2["scratch_dir"], rec3["scratch_dir"]}), 3)
        self.assertEqual(list(iso_tmpdir.iterdir()), [])

        # Former exit-42 counterexample: switch AFTER the real prepare pins
        # SHA2. The stale runner must now start zero times.
        run3.update(status=term3["status"], runner_status=term3["status"], exit_code=0, finished_at=term3["finished_at"])
        enqueue_direct()

        def prepare_then_switch(*args, **kwargs):
            result = _PREPARE_WORKSPACE(*args, **kwargs)
            self.assertTrue(result[0], result)
            self.edit(lambda _state, task: task["review_submission"].update(
                remote_sha=sha1, source_head=sha1, source_base=source_base_1, merge_commit=merge1,
            ))
            ai_status.resolve_task_checkout_sha.return_value = sha1
            return result

        with mock.patch.dict(os.environ, {"TMPDIR": str(iso_tmpdir), "PANTHEON_STATUS_ROOT": str(root)}), \
             mock.patch.object(adapters_base, "runtime_log_path", side_effect=real_log_path), \
             mock.patch.object(supervisor, "build_adapter", return_value=real_adapter), \
             mock.patch.object(supervisor, "prepare_worker_workspace", side_effect=prepare_then_switch):
            with mock.patch.object(real_adapter, "deliver", wraps=real_adapter.deliver) as deliver:
                supervisor.process_queue(self.config, runtime, {})
                deliver.assert_not_called()
            self.assertEqual(self.last_run(runtime)["run_id"], run3["run_id"])
            enqueue_direct()
            with mock.patch.object(supervisor, "prepare_worker_workspace", wraps=_PREPARE_WORKSPACE), \
                 mock.patch.object(real_adapter, "deliver", wraps=real_adapter.deliver) as deliver:
                supervisor.process_queue(self.config, runtime, {})
                self.assertEqual(deliver.call_count, 1)
                rec4, term4 = wait_receipt(self.last_run(runtime))
        self.assertEqual(rec4["head_sha"], sha1)
        self.assertEqual(rec4["source_head"], sha1)
        self.assertEqual(rec4["source_base"], source_base_1)
        self.assertIn("+v1", rec4["actual_diff"])
        self.assertEqual(term4["exit_code"], 0)
        self.assertEqual({p.name for p in Path(rec4["scratch_dir"]).iterdir()}, {"review-note.txt", "adapter-receipt.json"})
        self.assertEqual(list(iso_tmpdir.iterdir()), [])  # zero full-copy bytes


if __name__ == "__main__":
    unittest.main()
