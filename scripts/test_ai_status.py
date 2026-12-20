#!/usr/bin/env python3
from __future__ import annotations

import ast
import contextlib
import copy
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from typing import Any
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))

_TEST_STATUS_ROOT_HANDLE = tempfile.TemporaryDirectory(prefix="pantheon-ai-status-tests-")
_TEST_STATUS_ROOT = Path(_TEST_STATUS_ROOT_HANDLE.name).resolve()
_TEST_CONFIG = Path(__file__).resolve().parents[1] / ".orchestrator" / "config.example.json"

# Pytest imports every test module before it runs any module-level teardown.
# test_supervisor may therefore have imported ai_status against its own
# temporary status root already.  Only set the environment for a first import;
# setUpModule below rebinds the shared module for this module's actual lifetime.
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
    import dispatch_policy
    import multi_repo_registry
    import pytest
    import task_archive
    from check_task_delivery_identity import DeliveryIdentity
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
_RUNTIME_STATUS_ROOT: str | None = None
_RUNTIME_ORCH_STATUS_ROOT: str | None = None
_RUNTIME_CONFIG_PATH: str | None = None
_RUNTIME_LEGACY_CONFIG_PATH: str | None = None
_ORIGINAL_AI_STATUS_PATHS: dict[str, Path] = {}
_ORIGINAL_TASK_ARCHIVE_PATHS: dict[str, Path] = {}


def setUpModule() -> None:
    global _RUNTIME_STATUS_ROOT, _RUNTIME_ORCH_STATUS_ROOT
    global _RUNTIME_CONFIG_PATH, _RUNTIME_LEGACY_CONFIG_PATH
    global _ORIGINAL_AI_STATUS_PATHS, _ORIGINAL_TASK_ARCHIVE_PATHS

    _RUNTIME_STATUS_ROOT = os.environ.get("PANTHEON_STATUS_ROOT")
    _RUNTIME_ORCH_STATUS_ROOT = os.environ.get("ORCH_STATUS_ROOT")
    _RUNTIME_CONFIG_PATH = os.environ.get("ORCH_CONFIG_PATH")
    _RUNTIME_LEGACY_CONFIG_PATH = os.environ.get("PANTHEON_CONFIG_PATH")
    _ORIGINAL_AI_STATUS_PATHS = {
        name: getattr(ai_status, name) for name in _AI_STATUS_ROOT_ATTRIBUTES
    }
    _ORIGINAL_TASK_ARCHIVE_PATHS = {
        name: getattr(task_archive, name) for name in _TASK_ARCHIVE_ROOT_ATTRIBUTES
    }

    os.environ["PANTHEON_STATUS_ROOT"] = str(_TEST_STATUS_ROOT)
    os.environ["ORCH_STATUS_ROOT"] = str(_TEST_STATUS_ROOT)
    # A worker inherits the Supervisor's explicit runtime config.  Use the
    # committed example as this module's fixture so ordinary tests never read
    # a machine-specific roster. Tests of CONFIG_FILE fallback explicitly
    # clear these values with no_explicit_config_environment().
    os.environ["ORCH_CONFIG_PATH"] = str(_TEST_CONFIG)
    os.environ["PANTHEON_CONFIG_PATH"] = str(_TEST_CONFIG)
    ai_status.STATUS_ROOT = _TEST_STATUS_ROOT
    ai_status.STATUS_FILE = _TEST_STATUS_ROOT / "ai-status.json"
    ai_status.LOG_FILE = _TEST_STATUS_ROOT / "ai-activity-log.jsonl"
    ai_status.CURRENT_WORK_FILE = _TEST_STATUS_ROOT / "current-work.md"
    ai_status.DOCS_SITE_DIR = _TEST_STATUS_ROOT / "docs-site"
    ai_status.CONFIG_FILE = _TEST_STATUS_ROOT / ".orchestrator" / "config.json"
    ai_status.STATUS_ROOT_CONFIG_LOCAL_FILE = _TEST_STATUS_ROOT / ".orchestrator" / "config.local.json"
    ai_status.PLANNING_STATE_FILE = _TEST_STATUS_ROOT / ".orchestrator" / "planning-state.json"
    ai_status.ORCHESTRATOR_STATE_FILE = _TEST_STATUS_ROOT / ".orchestrator" / "state.json"
    ai_status.APPROVAL_QUEUE_FILE = _TEST_STATUS_ROOT / ".orchestrator" / "approval-queue.json"
    ai_status.DASHBOARD_BUNDLE_FILE = _TEST_STATUS_ROOT / "dashboard-bundle.json"

    task_archive.STATUS_ROOT = _TEST_STATUS_ROOT
    task_archive.ARCHIVE_DIR = _TEST_STATUS_ROOT / "ai-task-archive"
    task_archive.ARCHIVE_TASKS_DIR = task_archive.ARCHIVE_DIR / "tasks"
    task_archive.ARCHIVE_INDEX_FILE = task_archive.ARCHIVE_DIR / "index.json"
    ai_status.ARCHIVE_TASKS_DIR = task_archive.ARCHIVE_TASKS_DIR


def tearDownModule() -> None:
    for name, value in _ORIGINAL_AI_STATUS_PATHS.items():
        setattr(ai_status, name, value)
    for name, value in _ORIGINAL_TASK_ARCHIVE_PATHS.items():
        setattr(task_archive, name, value)
    if _RUNTIME_STATUS_ROOT is None:
        os.environ.pop("PANTHEON_STATUS_ROOT", None)
    else:
        os.environ["PANTHEON_STATUS_ROOT"] = _RUNTIME_STATUS_ROOT
    if _RUNTIME_ORCH_STATUS_ROOT is None:
        os.environ.pop("ORCH_STATUS_ROOT", None)
    else:
        os.environ["ORCH_STATUS_ROOT"] = _RUNTIME_ORCH_STATUS_ROOT
    if _RUNTIME_CONFIG_PATH is None:
        os.environ.pop("ORCH_CONFIG_PATH", None)
    else:
        os.environ["ORCH_CONFIG_PATH"] = _RUNTIME_CONFIG_PATH
    if _RUNTIME_LEGACY_CONFIG_PATH is None:
        os.environ.pop("PANTHEON_CONFIG_PATH", None)
    else:
        os.environ["PANTHEON_CONFIG_PATH"] = _RUNTIME_LEGACY_CONFIG_PATH
    _TEST_STATUS_ROOT_HANDLE.cleanup()


def no_explicit_config_environment():
    """Exercise CONFIG_FILE/legacy-overlay resolution without worker env."""
    return mock.patch.dict(
        os.environ,
        {"ORCH_CONFIG_PATH": "", "PANTHEON_CONFIG_PATH": ""},
        clear=False,
    )


class StatusRootRoutingTests(unittest.TestCase):
    def test_orchestrator_status_root_wins_over_worker_shadow_override(self) -> None:
        with tempfile.TemporaryDirectory(prefix="ai-status-canonical-root-") as temp_dir:
            root = Path(temp_dir)
            canonical = root / "supervisor-live"
            shadow = root / "task-worktree"
            env = {
                "ORCH_STATUS_ROOT": str(canonical),
                "PANTHEON_STATUS_ROOT": str(shadow),
            }
            with mock.patch.dict(os.environ, env, clear=True):
                self.assertEqual(ai_status.resolve_status_root(), canonical.resolve())
                self.assertEqual(task_archive.status_root(), canonical.resolve())

    def test_load_local_coordination_payload_tolerates_missing_yaml(self) -> None:
        with tempfile.TemporaryDirectory(prefix="ai-status-no-yaml-") as temp_dir:
            root = Path(temp_dir)
            (root / "payload.yaml").write_text("status: done\n", encoding="utf-8")
            (root / "payload.json").write_text('{"status": "done"}\n', encoding="utf-8")

            with (
                mock.patch.object(ai_status, "ROOT", root),
                mock.patch.object(ai_status, "yaml", None),
                mock.patch.object(ai_status, "YAML_ERROR_TYPES", ()),
            ):
                self.assertIsNone(ai_status.load_local_coordination_payload("payload.yaml"))
                self.assertEqual(
                    {"status": "done"},
                    ai_status.load_local_coordination_payload("payload.json"),
                )

    def test_load_config_routes_runtime_paths_to_status_root(self) -> None:
        with tempfile.TemporaryDirectory(prefix="ai-status-routing-") as temp_dir:
            root = Path(temp_dir)
            code_root = root / "code"
            status_root = root / "status"
            config_file = code_root / ".orchestrator" / "config.json"
            config_file.parent.mkdir(parents=True)
            config_file.write_text(
                json.dumps(
                    {
                        "paths": {
                            "status_file": "ai-status.json",
                            "activity_log": "ai-activity-log.jsonl",
                            "state_file": ".orchestrator/state.json",
                        }
                    }
                ),
                encoding="utf-8",
            )
            with (
                mock.patch.object(ai_status, "CONFIG_FILE", config_file),
                mock.patch.object(ai_status, "STATUS_ROOT", status_root),
                mock.patch.object(ai_status, "STATUS_FILE", status_root / "ai-status.json"),
                mock.patch.object(ai_status, "LOG_FILE", status_root / "ai-activity-log.jsonl"),
                mock.patch.object(ai_status, "CURRENT_WORK_FILE", status_root / "current-work.md"),
                mock.patch.object(ai_status, "DOCS_SITE_DIR", status_root / "docs-site"),
                mock.patch.object(ai_status, "ORCHESTRATOR_STATE_FILE", status_root / ".orchestrator" / "state.json"),
                mock.patch.object(ai_status, "APPROVAL_QUEUE_FILE", status_root / ".orchestrator" / "approval-queue.json"),
            ):
                config = ai_status.status_runtime_config()

        self.assertEqual(config["paths"]["status_file"], str(status_root / "ai-status.json"))
        self.assertEqual(config["paths"]["activity_log"], str(status_root / "ai-activity-log.jsonl"))
        self.assertEqual(config["paths"]["state_file"], str(status_root / ".orchestrator" / "state.json"))
        self.assertEqual(config["paths"]["event_queue"], str(status_root / ".orchestrator" / "event-queue.jsonl"))


def clean_delivery_scan(*authors: str):
    """Stand-in for the delivery scanner over a coherent range by `authors`.

    Returns a `side_effect` for `ai_status.inspect_delivery_identity` that
    reports the requested head as one clean range whose non-merge commits name
    `authors` (default: Codex) -- the shape a real scan of a valid delivery has.
    """
    def scan(_repo: Any, *, head: str, **_kwargs: Any) -> Any:
        names = authors or ("Codex",)
        return DeliveryIdentity(
            errors=[],
            base_sha="b" * 40,
            head_sha=head,
            commits=tuple((head, name) for name in names),
        )

    return scan


#: The real Git reader behind the source-author rule.
#: SourceAuthorReviewIndependenceTests restores it and runs every path against
#: real synthetic repositories.
READ_SOURCE_AUTHORS_FROM_GIT = dispatch_policy.immutable_review_source_authors


def git_finds_the_recorded_authors(_config: Any, _task: Any, submission: dict[str, Any]) -> tuple[Any, None]:
    """Stand-in for the Git reader only, for tests about the workflow's other gates.

    Their heads are synthetic SHAs with no repository behind them. The rest of
    the source-author rule -- binding to the submitted and approved head and
    base, registration and every account pool -- still judges each submission,
    approval and restore.
    """
    return tuple(str(author).strip() for author in submission.get("source_authors") or ()), None


@pytest.fixture(autouse=True)
def _synthetic_heads_have_their_recorded_authors():
    with mock.patch.object(dispatch_policy, "immutable_review_source_authors", git_finds_the_recorded_authors):
        yield


def bound_source(head: str, *authors: str, submitted_by: str | None = None) -> dict[str, Any]:
    """Source provenance `submit_review` records for a range bound to `head`."""
    names = list(authors or ("Codex",))
    return {
        "source_head": head,
        "source_base": "b" * 40,
        "source_authors": names,
        "submitted_by": submitted_by or names[0],
    }


class ReviewApprovedWorkflowTests(unittest.TestCase):
    def setUp(self) -> None:
        self.state = {
            "agents": [
                {"name": "Codex", "capability_lane": [], "status": "idle", "current_task_ids": [], "branch": "", "next": "", "last_update": None},
                {"name": "Claude", "capability_lane": [], "status": "idle", "current_task_ids": [], "branch": "", "next": "", "last_update": None},
                {"name": "Gemini", "capability_lane": [], "status": "idle", "current_task_ids": [], "branch": "", "next": "", "last_update": None},
                {"name": "Copilot", "capability_lane": [], "status": "idle", "current_task_ids": [], "branch": "", "next": "", "last_update": None},
            ],
            "tasks": [
                {
                    "id": "REG-002",
                    "title": "Promotion gate",
                    "phase": "Epic C",
                    "owner": "Codex",
                    "reviewer": "Claude",
                    "status": "review",
                    "review_submission": {
                        "pr_number": 123,
                        "remote_sha": "1111111122222222333333334444444455555555",
                        "branch": "task/REG-002",
                        "base_branch": "dev",
                        **bound_source("1111111122222222333333334444444455555555", "Codex"),
                    },
                    "depends_on": [],
                    "artifacts": [],
                    "acceptance": [],
                    "next": "Awaiting review",
                    "last_update": "2026-04-06T15:00:00Z",
                }
            ],
            "handoffs": [
                {
                    "task_id": "REG-002",
                    "from": "Codex",
                    "to": "Claude",
                    "message": "Please review the promotion gate.",
                    "status": "pending",
                    "created_at": "2026-04-06T15:00:00Z",
                }
            ],
            "blockers": [],
            "workload": {},
            "workload_summary": {},
        }
        # These tests are about the review workflow's other gates; their
        # synthetic heads go through the module's stand-in Git reader, and
        # SourceAuthorReviewIndependenceTests runs the real one.

    def test_approve_creates_owner_finalize_handoff(self) -> None:
        # resolve_task_sha is pinned so the approval freezes a known head:
        # command_approve now fails closed when it cannot resolve one, and an
        # unpatched probe would shell out to `gh`/`git` for a task id that has
        # no branch, making this unit test environment-dependent.
        with mock.patch.dict(os.environ, {"AI_NAME": "Claude", "REVIEW_NOTES_ZH": "審查通過||交回 owner 收尾"}, clear=False), \
             mock.patch.object(ai_status, "resolve_task_sha", return_value="1111111122222222333333334444444455555555"), \
             mock.patch.object(ai_status, "task_pr_ci_status", return_value=("OPEN", "success")):
            ai_status.command_approve(self.state, ["REG-002", "Review passed. Owner should finalize."])

        task = ai_status.get_task(self.state, "REG-002")
        self.assertEqual(task["status"], "review_approved")
        self.assertEqual(task["approved_head"], "1111111122222222333333334444444455555555")
        self.assertEqual(task["review_notes_zh"], ["審查通過", "交回 owner 收尾"])

        pending = [handoff for handoff in self.state["handoffs"] if handoff["status"] != "done"]
        self.assertEqual(len(pending), 1)
        self.assertEqual(pending[0]["from"], "Claude")
        self.assertEqual(pending[0]["to"], "Codex")
        self.assertIn("finalize", pending[0]["message"].lower())

    def test_pre_review_is_not_approval_and_cannot_be_replayed(self) -> None:
        api = ai_status
        task = api.get_task(self.state, "REG-002")
        sub = task["review_submission"]
        sub["verified_at"] = "now"
        head = sub["remote_sha"]
        args = ["REG-002", head, "Reviewed tests and changes"]
        with (
            mock.patch.dict(os.environ, {"AI_NAME": "Claude"}),
            mock.patch.object(api, "resolve_task_sha", return_value=head),
            mock.patch.object(api, "task_pr_ci_status", return_value=("OPEN", "pending")) as ci,
        ):
            with self.assertRaises(SystemExit):
                api.command_pre_review(self.state, ["REG-002", "b" * 40, "different version"])
            self.assertNotIn("pre_review", task)
            api.command_pre_review(self.state, args)
            self.assertEqual(api.current_pre_review(task)["message"], args[-1])
            self.assertEqual(task["status"], "review")
            self.assertNotIn("approved_head", task)
            with self.assertRaises(SystemExit):
                api.command_pre_review(self.state, args)
            with self.assertRaises(SystemExit):
                api.command_approve(self.state, ["REG-002", "too early"])
            self.assertIsNone(api.current_pre_review(dict(task, reviewer="Codex")))
            ci.return_value = ("OPEN", "success")
            api.command_approve(self.state, ["REG-002", "verified"])
            ci.assert_called_with("REG-002", task=task, expected_head=head, max_age_seconds=0)
            self.assertEqual(task["approved_head"], head)

    def test_approve_rejects_pending_or_failing_ci(self) -> None:
        # CI Pending
        with mock.patch.dict(os.environ, {"AI_NAME": "Claude"}, clear=False), \
             mock.patch.object(ai_status, "resolve_task_sha", return_value="1111111122222222333333334444444455555555"), \
             mock.patch.object(ai_status, "task_pr_ci_status", return_value=("OPEN", "pending")):
            with self.assertRaises(SystemExit) as cm:
                ai_status.command_approve(self.state, ["REG-002", "Approve while pending"])
            self.assertIn("required CI status is 'pending'", str(cm.exception))
        self.assertEqual(ai_status.get_task(self.state, "REG-002")["status"], "review")

        # CI Failure
        with mock.patch.dict(os.environ, {"AI_NAME": "Claude"}, clear=False), \
             mock.patch.object(ai_status, "resolve_task_sha", return_value="1111111122222222333333334444444455555555"), \
             mock.patch.object(ai_status, "task_pr_ci_status", return_value=("OPEN", "failure")):
            with self.assertRaises(SystemExit) as cm:
                ai_status.command_approve(self.state, ["REG-002", "Approve while failing"])
            self.assertIn("required CI status is 'failure'", str(cm.exception))
        self.assertEqual(ai_status.get_task(self.state, "REG-002")["status"], "review")

        # CI Unknown / Unresolved
        with mock.patch.dict(os.environ, {"AI_NAME": "Claude"}, clear=False), \
             mock.patch.object(ai_status, "resolve_task_sha", return_value="1111111122222222333333334444444455555555"), \
             mock.patch.object(ai_status, "task_pr_ci_status", return_value=(None, "unknown")):
            with self.assertRaises(SystemExit) as cm:
                ai_status.command_approve(self.state, ["REG-002", "Approve while unknown"])
            self.assertIn("required CI status is 'unknown'", str(cm.exception))
        self.assertEqual(ai_status.get_task(self.state, "REG-002")["status"], "review")

    def test_done_requires_owner_and_review_approved(self) -> None:
        with mock.patch.dict(os.environ, {"AI_NAME": "Codex"}, clear=False):
            with self.assertRaises(SystemExit):
                ai_status.command_done(self.state, ["REG-002", "Attempted direct completion"])

        self.state["tasks"][0]["status"] = "review_approved"
        approved_head = "1111111122222222333333334444444455555555"
        self.state["tasks"][0]["approved_head"] = approved_head

        with mock.patch.dict(os.environ, {"AI_NAME": "Claude"}, clear=False):
            with self.assertRaises(SystemExit):
                ai_status.command_done(self.state, ["REG-002", "Reviewer cannot finalize"])

        with (
            mock.patch.dict(os.environ, {"AI_NAME": "Codex"}, clear=False),
            mock.patch.object(
                ai_status,
                "collect_done_delivery_metadata",
                return_value={
                    "verified_head": approved_head,
                    "pull_request": {"head_sha": approved_head, "merge_commit": "merge-sha"},
                },
            ),
            mock.patch.object(ai_status, "archive_task_snapshot", return_value={"task_id": "REG-002"}) as archive_task_snapshot,
        ):
            ai_status.command_done(self.state, ["REG-002", "Owner finalized approved task"])

        self.assertIsNone(ai_status.get_task(self.state, "REG-002"))
        self.assertEqual(self.state["handoffs"], [])
        archive_task = archive_task_snapshot.call_args.args[0]
        self.assertEqual(archive_task["status"], "done")
        self.assertEqual(archive_task["terminal_outcome"], "completed")

    def test_handoff_must_go_from_owner_to_reviewer(self) -> None:
        with mock.patch.dict(os.environ, {"AI_NAME": "Claude"}, clear=False):
            with self.assertRaises(SystemExit):
                ai_status.command_handoff(self.state, ["REG-002", "Claude", "Wrong actor"])

        with mock.patch.dict(os.environ, {"AI_NAME": "Codex"}, clear=False):
            with self.assertRaises(SystemExit):
                ai_status.command_handoff(self.state, ["REG-002", "Gemini", "Wrong reviewer"])

        self.state["tasks"][0].pop("review_submission", None)
        with mock.patch.dict(os.environ, {"AI_NAME": "Codex"}, clear=False):
            with self.assertRaises(SystemExit):
                ai_status.command_handoff(self.state, ["REG-002", "Claude", "Ready for review"])

        self.state["tasks"][0]["review_submission"] = {
            "pr_number": 123,
            "remote_sha": "1111111122222222333333334444444455555555",
        }
        with mock.patch.dict(os.environ, {"AI_NAME": "Codex"}, clear=False):
            ai_status.command_handoff(self.state, ["REG-002", "Claude", "Ready for review"])

        self.assertEqual(self.state["tasks"][0]["status"], "review")

    def test_submit_review_requires_verified_remote_pr_before_review_transition(self) -> None:
        evidence = {
            "pr_number": 123,
            "pr_url": "https://github.com/example/repo/pull/123",
            "branch": "task/REG-002",
            "remote_sha": "1111111122222222333333334444444455555555",
            "base_branch": "dev",
            "verified_at": "2026-08-11T00:00:00Z",
            **bound_source("1111111122222222333333334444444455555555", "Codex"),
        }
        with (
            mock.patch.dict(os.environ, {"AI_NAME": "Codex"}, clear=False),
            mock.patch.object(ai_status, "review_submission_for_task", return_value=evidence),
        ):
            ai_status.command_submit_review(self.state, ["REG-002", "123", "Ready for review"])

        task = ai_status.get_task(self.state, "REG-002")
        self.assertEqual(task["status"], "review")
        self.assertEqual(task["review_submission"], evidence)
        pending = [handoff for handoff in self.state["handoffs"] if handoff["status"] != "done"]
        self.assertEqual(pending[0]["to"], "Claude")

    def test_submit_review_clears_stale_merge_route_and_approved_head(self) -> None:
        evidence = {
            "pr_number": 123,
            "pr_url": "https://github.com/example/repo/pull/123",
            "branch": "task/REG-002",
            "remote_sha": "2222222222222222222222222222222222222222",
            "base_branch": "dev",
            "verified_at": "2026-08-11T00:00:00Z",
            **bound_source("2222222222222222222222222222222222222222", "Codex"),
        }
        task = self.state["tasks"][0]
        task["status"] = "in_progress"
        task["approved_head"] = "1111111111111111111111111111111111111111"
        task["merge_route"] = {
            "head": "1111111111111111111111111111111111111111",
            "route": "queued",
            "pr_number": 123,
        }
        with (
            mock.patch.dict(os.environ, {"AI_NAME": "Codex"}, clear=False),
            mock.patch.object(ai_status, "review_submission_for_task", return_value=evidence),
        ):
            ai_status.command_submit_review(self.state, ["REG-002", "123", "Resubmitted for review"])

        self.assertEqual(task["status"], "review")
        self.assertEqual(task["review_submission"], evidence)
        self.assertNotIn("approved_head", task)
        self.assertNotIn("merge_route", task)

    def test_reopen_and_re_review_clear_stale_merge_route_and_approved_head(self) -> None:
        task = self.state["tasks"][0]
        task["status"] = "review_approved"
        task["approved_head"] = "1111111111111111111111111111111111111111"
        task["merge_route"] = {
            "head": "1111111111111111111111111111111111111111",
            "route": "queued",
        }

        # 1. Reopen
        with mock.patch.dict(os.environ, {"AI_NAME": "Codex"}, clear=False):
            ai_status.command_reopen(self.state, ["REG-002", "Need changes", "--reason=control_plane_recovery"])
        self.assertEqual(task["status"], "in_progress")
        self.assertNotIn("approved_head", task)
        self.assertNotIn("merge_route", task)

        # 2. Re-review
        task["status"] = "review_approved"
        task["approved_head"] = "1111111111111111111111111111111111111111"
        task["merge_route"] = {"head": "1111111111111111111111111111111111111111", "route": "queued"}
        with mock.patch.dict(os.environ, {"AI_NAME": "Codex"}, clear=False):
            ai_status.command_re_review(self.state, ["REG-002", "Requesting re-review"])
        self.assertEqual(task["status"], "review")
        self.assertNotIn("approved_head", task)
        self.assertNotIn("merge_route", task)

        # 3. Progress from review_approved
        task["status"] = "review_approved"
        task["approved_head"] = "1111111111111111111111111111111111111111"
        task["merge_route"] = {"head": "1111111111111111111111111111111111111111", "route": "queued"}
        with mock.patch.dict(os.environ, {"AI_NAME": "Codex"}, clear=False):
            ai_status.command_progress(self.state, ["REG-002", "Resuming work"])
        self.assertEqual(task["status"], "in_progress")
        self.assertNotIn("approved_head", task)
        self.assertNotIn("merge_route", task)

    def test_review_submission_rejects_delivery_identity_mismatch(self) -> None:
        task = self.state["tasks"][0]
        remote_sha = "1111111122222222333333334444444455555555"
        pr = {
            "number": 123,
            "state": "OPEN",
            "url": "https://github.com/example/repo/pull/123",
            "headRefName": "task/REG-002",
            "headRefOid": remote_sha,
            "baseRefName": "dev",
            "isDraft": False,
        }
        with (
            mock.patch.object(ai_status, "status_runtime_config", return_value={}),
            mock.patch.object(ai_status, "task_repository_id", return_value="pantheon"),
            mock.patch.object(ai_status, "repository_local_path", return_value=ai_status.ROOT),
            mock.patch.object(ai_status, "delivery_merge_target_branch", return_value="dev"),
            mock.patch.object(ai_status, "resolve_task_sha", return_value=remote_sha),
            mock.patch.object(ai_status, "run_gh_json_command", return_value=pr),
            mock.patch.object(
                ai_status,
                "inspect_delivery_identity",
                return_value=DeliveryIdentity(errors=["commit deadbeef: Task-ID trailer belongs to REG-OLD"]),
            ) as identity_check,
        ):
            with self.assertRaisesRegex(SystemExit, "delivery identity preflight failed"):
                ai_status.review_submission_for_task(task, "123")
            # The same PR/branch/head re-reads the range it was submitted
            # with; without that record the range is read from `dev`.
            with self.assertRaisesRegex(SystemExit, "delivery identity preflight failed"):
                ai_status.review_submission_for_task({**task, "review_submission": None}, "123")

        self.assertEqual(
            identity_check.call_args_list,
            [
                mock.call(
                    ai_status.ROOT,
                    task_id="REG-002",
                    base=base,
                    head=remote_sha,
                    expected_branch="task/REG-002",
                    actual_branch="task/REG-002",
                )
                for base in (task["review_submission"]["source_base"], "dev")
            ],
        )

    def test_merged_review_submission_success(self) -> None:
        source_sha = "1111111122222222333333334444444455555555"
        merge_commit = "9999999988888888777777776666666655555555"
        pr = {
            "number": 1305,
            "state": "MERGED",
            "url": "https://github.com/example/repo/pull/1305",
            "headRefName": "task/REG-002",
            "headRefOid": source_sha,
            "baseRefName": "dev",
            "isDraft": False,
            "mergedAt": "2026-09-13T06:53:45Z",
            "mergeCommit": {"oid": merge_commit},
            "statusCheckRollup": [
                {"__typename": "CheckRun", "name": "product", "status": "COMPLETED", "conclusion": "SUCCESS"},
                {"__typename": "CheckRun", "name": "orchestrator", "status": "COMPLETED", "conclusion": "SUCCESS"},
            ],
        }
        with (
            mock.patch.dict(os.environ, {"AI_NAME": "Codex"}, clear=False),
            mock.patch.object(ai_status, "status_runtime_config", return_value={}),
            mock.patch.object(ai_status, "task_repository_id", return_value="pantheon"),
            mock.patch.object(ai_status, "repository_local_path", return_value=ai_status.ROOT),
            mock.patch.object(ai_status, "delivery_merge_target_branch", return_value="dev"),
            mock.patch.object(ai_status, "run_gh_json_command", return_value=pr),
            mock.patch.object(ai_status, "git_command_succeeds", return_value=True),
            mock.patch.object(ai_status, "inspect_delivery_identity", side_effect=clean_delivery_scan()),
        ):
            ai_status.command_submit_review(self.state, ["REG-002", "1305", "Merged recovery review"])

        task = ai_status.get_task(self.state, "REG-002")
        self.assertEqual(task["status"], "review")
        self.assertEqual(task["review_submission"]["pr_number"], 1305)
        self.assertEqual(task["review_submission"]["remote_sha"], source_sha)
        self.assertEqual(task["review_submission"]["merge_commit"], merge_commit)
        self.assertEqual(task["review_submission"]["merged_at"], "2026-09-13T06:53:45Z")
        self.assertEqual(task["review_submission"]["ci_status"], "success")
        self.assertEqual(task["review_submission"]["submitted_by"], "Codex")
        pending = [handoff for handoff in self.state["handoffs"] if handoff["status"] != "done"]
        self.assertEqual(pending[0]["to"], "Claude")
        self.assertEqual(pending[0]["from"], "Codex")

    def test_merged_review_submission_rejects_non_owner(self) -> None:
        with mock.patch.dict(os.environ, {"AI_NAME": "Claude"}, clear=False):
            with self.assertRaisesRegex(SystemExit, r"Only the owner \(Codex\) can submit"):
                ai_status.command_submit_review(self.state, ["REG-002", "1305", "Merged recovery review"])

    def test_merged_review_submission_helper_lease_authorized_for_open_but_rejected_for_merged(self) -> None:
        source_sha = "1111111122222222333333334444444455555555"
        merge_commit = "9999999988888888777777776666666655555555"
        task = self.state["tasks"][0]
        # Active helper execution lease for Antigravity2
        task["helper_execution_lease"] = {
            "claimed_by": "Antigravity2",
            "lease_expires_at": "2099-01-01T00:00:00Z",
        }

        pr_open = {
            "number": 1305,
            "state": "OPEN",
            "url": "https://github.com/example/repo/pull/1305",
            "headRefName": "task/REG-002",
            "headRefOid": source_sha,
            "baseRefName": "dev",
            "isDraft": False,
        }
        pr_merged = {
            "number": 1305,
            "state": "MERGED",
            "url": "https://github.com/example/repo/pull/1305",
            "headRefName": "task/REG-002",
            "headRefOid": source_sha,
            "baseRefName": "dev",
            "isDraft": False,
            "mergedAt": "2026-09-13T06:53:45Z",
            "mergeCommit": {"oid": merge_commit},
            "statusCheckRollup": [
                {"__typename": "CheckRun", "name": "product", "status": "COMPLETED", "conclusion": "SUCCESS"},
            ],
        }

        # 1. Helper with valid lease CAN submit OPEN PR
        with (
            mock.patch.dict(os.environ, {"AI_NAME": "Antigravity2"}, clear=False),
            mock.patch.object(ai_status, "status_runtime_config", return_value={}),
            mock.patch.object(ai_status, "task_repository_id", return_value="pantheon"),
            mock.patch.object(ai_status, "repository_local_path", return_value=ai_status.ROOT),
            mock.patch.object(ai_status, "delivery_merge_target_branch", return_value="dev"),
            mock.patch.object(ai_status, "run_gh_json_command", return_value=pr_open),
            mock.patch.object(ai_status, "resolve_task_sha", return_value=source_sha),
            mock.patch.object(ai_status, "inspect_delivery_identity", side_effect=clean_delivery_scan()),
        ):
            submission = ai_status.review_submission_for_task(task, "1305", actor="Antigravity2")
            self.assertEqual(submission["pr_number"], 1305)

        # 2. Helper with valid lease CANNOT submit MERGED PR recovery (owner-only)
        with (
            mock.patch.dict(os.environ, {"AI_NAME": "Antigravity2"}, clear=False),
            mock.patch.object(ai_status, "status_runtime_config", return_value={}),
            mock.patch.object(ai_status, "task_repository_id", return_value="pantheon"),
            mock.patch.object(ai_status, "repository_local_path", return_value=ai_status.ROOT),
            mock.patch.object(ai_status, "delivery_merge_target_branch", return_value="dev"),
            mock.patch.object(ai_status, "run_gh_json_command", return_value=pr_merged),
            mock.patch.object(ai_status, "git_command_succeeds", return_value=True),
            mock.patch.object(ai_status, "inspect_delivery_identity", side_effect=clean_delivery_scan()),
        ):
            with self.assertRaisesRegex(SystemExit, r"merged PR recovery is owner-only \(Codex\); helper Antigravity2 cannot submit"):
                ai_status.command_submit_review(self.state, ["REG-002", "1305", "Helper submit attempt"])

        # 3. Task owner CAN submit MERGED PR recovery
        with (
            mock.patch.dict(os.environ, {"AI_NAME": "Codex"}, clear=False),
            mock.patch.object(ai_status, "status_runtime_config", return_value={}),
            mock.patch.object(ai_status, "task_repository_id", return_value="pantheon"),
            mock.patch.object(ai_status, "repository_local_path", return_value=ai_status.ROOT),
            mock.patch.object(ai_status, "delivery_merge_target_branch", return_value="dev"),
            mock.patch.object(ai_status, "run_gh_json_command", return_value=pr_merged),
            mock.patch.object(ai_status, "git_command_succeeds", return_value=True),
            mock.patch.object(ai_status, "inspect_delivery_identity", side_effect=clean_delivery_scan()),
        ):
            ai_status.command_submit_review(self.state, ["REG-002", "1305", "Owner submit success"])
            self.assertEqual(task["status"], "review")
            self.assertEqual(task["review_submission"]["submitted_by"], "Codex")

    def test_merged_review_submission_with_pending_review_gate_and_green_ci(self) -> None:
        source_sha = "1111111122222222333333334444444455555555"
        merge_commit = "9999999988888888777777776666666655555555"
        pr_with_pending_gate = {
            "number": 1305,
            "state": "MERGED",
            "url": "https://github.com/example/repo/pull/1305",
            "headRefName": "task/REG-002",
            "headRefOid": source_sha,
            "baseRefName": "dev",
            "isDraft": False,
            "mergedAt": "2026-09-13T06:53:45Z",
            "mergeCommit": {"oid": merge_commit},
            "statusCheckRollup": [
                {"__typename": "CheckRun", "name": "product", "status": "COMPLETED", "conclusion": "SUCCESS"},
                {"__typename": "CheckRun", "name": "orchestrator", "status": "COMPLETED", "conclusion": "SUCCESS"},
                {"__typename": "StatusContext", "context": "task-review-gate", "state": "PENDING"},
            ],
        }
        task = self.state["tasks"][0]
        with (
            mock.patch.object(ai_status, "status_runtime_config", return_value={}),
            mock.patch.object(ai_status, "task_repository_id", return_value="pantheon"),
            mock.patch.object(ai_status, "repository_local_path", return_value=ai_status.ROOT),
            mock.patch.object(ai_status, "delivery_merge_target_branch", return_value="dev"),
            mock.patch.object(ai_status, "run_gh_json_command", return_value=pr_with_pending_gate),
            mock.patch.object(ai_status, "git_command_succeeds", return_value=True),
            mock.patch.object(ai_status, "inspect_delivery_identity", side_effect=clean_delivery_scan()),
        ):
            submission = ai_status.review_submission_for_task(task, "1305", actor="Codex")
            self.assertEqual(submission["ci_status"], "success")
            self.assertEqual(len(submission["ci_checks"]), 2)

    def test_merged_review_submission_rejects_closed_unmerged(self) -> None:
        source_sha = "1111111122222222333333334444444455555555"
        pr = {
            "number": 1305,
            "state": "CLOSED",
            "url": "https://github.com/example/repo/pull/1305",
            "headRefName": "task/REG-002",
            "headRefOid": source_sha,
            "baseRefName": "dev",
            "isDraft": False,
        }
        task = self.state["tasks"][0]
        with (
            mock.patch.object(ai_status, "status_runtime_config", return_value={}),
            mock.patch.object(ai_status, "task_repository_id", return_value="pantheon"),
            mock.patch.object(ai_status, "repository_local_path", return_value=ai_status.ROOT),
            mock.patch.object(ai_status, "delivery_merge_target_branch", return_value="dev"),
            mock.patch.object(ai_status, "run_gh_json_command", return_value=pr),
        ):
            with self.assertRaisesRegex(SystemExit, r"Closed unmerged pull requests are rejected"):
                ai_status.review_submission_for_task(task, "1305")

    def test_merged_review_submission_rejects_branch_and_base_mismatch(self) -> None:
        source_sha = "1111111122222222333333334444444455555555"
        merge_commit = "9999999988888888777777776666666655555555"
        pr_wrong_branch = {
            "number": 1305,
            "state": "MERGED",
            "url": "https://github.com/example/repo/pull/1305",
            "headRefName": "task/OTHER-001",
            "headRefOid": source_sha,
            "baseRefName": "dev",
            "isDraft": False,
            "mergedAt": "2026-09-13T06:53:45Z",
            "mergeCommit": {"oid": merge_commit},
        }
        pr_wrong_base = {
            "number": 1305,
            "state": "MERGED",
            "url": "https://github.com/example/repo/pull/1305",
            "headRefName": "task/REG-002",
            "headRefOid": source_sha,
            "baseRefName": "main",
            "isDraft": False,
            "mergedAt": "2026-09-13T06:53:45Z",
            "mergeCommit": {"oid": merge_commit},
        }
        task = self.state["tasks"][0]
        with (
            mock.patch.object(ai_status, "status_runtime_config", return_value={}),
            mock.patch.object(ai_status, "task_repository_id", return_value="pantheon"),
            mock.patch.object(ai_status, "repository_local_path", return_value=ai_status.ROOT),
            mock.patch.object(ai_status, "delivery_merge_target_branch", return_value="dev"),
        ):
            with mock.patch.object(ai_status, "run_gh_json_command", return_value=pr_wrong_branch):
                with self.assertRaisesRegex(SystemExit, r"head branch 'task/OTHER-001' does not match task branch 'task/REG-002'"):
                    ai_status.review_submission_for_task(task, "1305")

            with mock.patch.object(ai_status, "run_gh_json_command", return_value=pr_wrong_base):
                with self.assertRaisesRegex(SystemExit, r"base branch 'main' does not match expected target branch 'dev'"):
                    ai_status.review_submission_for_task(task, "1305")

    def test_merged_review_submission_rejects_unverifiable_git_ancestry(self) -> None:
        source_sha = "1111111122222222333333334444444455555555"
        merge_commit = "9999999988888888777777776666666655555555"
        pr = {
            "number": 1305,
            "state": "MERGED",
            "url": "https://github.com/example/repo/pull/1305",
            "headRefName": "task/REG-002",
            "headRefOid": source_sha,
            "baseRefName": "dev",
            "isDraft": False,
            "mergedAt": "2026-09-13T06:53:45Z",
            "mergeCommit": {"oid": merge_commit},
            "statusCheckRollup": [
                {"__typename": "CheckRun", "name": "product", "status": "COMPLETED", "conclusion": "SUCCESS"},
            ],
        }
        task = self.state["tasks"][0]

        # 1. source commit missing
        def git_succeeds_side_effect(cmd: list[str], **kwargs: Any) -> bool:
            if "cat-file" in cmd and f"{source_sha}^{{commit}}" in cmd:
                return False
            return True

        with (
            mock.patch.object(ai_status, "status_runtime_config", return_value={}),
            mock.patch.object(ai_status, "task_repository_id", return_value="pantheon"),
            mock.patch.object(ai_status, "repository_local_path", return_value=ai_status.ROOT),
            mock.patch.object(ai_status, "delivery_merge_target_branch", return_value="dev"),
            mock.patch.object(ai_status, "run_gh_json_command", return_value=pr),
            mock.patch.object(ai_status, "git_command_succeeds", side_effect=git_succeeds_side_effect),
        ):
            with self.assertRaisesRegex(SystemExit, r"immutable source commit .* is missing in repository"):
                ai_status.review_submission_for_task(task, "1305")

        # 2. source commit not ancestor of merge commit
        def git_succeeds_ancestry_side_effect(cmd: list[str], **kwargs: Any) -> bool:
            if "merge-base" in cmd and source_sha in cmd and merge_commit in cmd:
                return False
            return True

        with (
            mock.patch.object(ai_status, "status_runtime_config", return_value={}),
            mock.patch.object(ai_status, "task_repository_id", return_value="pantheon"),
            mock.patch.object(ai_status, "repository_local_path", return_value=ai_status.ROOT),
            mock.patch.object(ai_status, "delivery_merge_target_branch", return_value="dev"),
            mock.patch.object(ai_status, "run_gh_json_command", return_value=pr),
            mock.patch.object(ai_status, "git_command_succeeds", side_effect=git_succeeds_ancestry_side_effect),
        ):
            with self.assertRaisesRegex(SystemExit, r"is not an ancestor of merge commit"):
                ai_status.review_submission_for_task(task, "1305")

    def test_merged_review_submission_rejects_pending_or_failed_ci(self) -> None:
        source_sha = "1111111122222222333333334444444455555555"
        merge_commit = "9999999988888888777777776666666655555555"
        pr_failed_ci = {
            "number": 1305,
            "state": "MERGED",
            "url": "https://github.com/example/repo/pull/1305",
            "headRefName": "task/REG-002",
            "headRefOid": source_sha,
            "baseRefName": "dev",
            "isDraft": False,
            "mergedAt": "2026-09-13T06:53:45Z",
            "mergeCommit": {"oid": merge_commit},
            "statusCheckRollup": [
                {"__typename": "CheckRun", "name": "product", "status": "COMPLETED", "conclusion": "FAILURE"},
            ],
        }
        task = self.state["tasks"][0]
        with (
            mock.patch.object(ai_status, "status_runtime_config", return_value={}),
            mock.patch.object(ai_status, "task_repository_id", return_value="pantheon"),
            mock.patch.object(ai_status, "repository_local_path", return_value=ai_status.ROOT),
            mock.patch.object(ai_status, "delivery_merge_target_branch", return_value="dev"),
            mock.patch.object(ai_status, "run_gh_json_command", return_value=pr_failed_ci),
            mock.patch.object(ai_status, "git_command_succeeds", return_value=True),
        ):
            with self.assertRaisesRegex(SystemExit, r"CI is not green"):
                ai_status.review_submission_for_task(task, "1305")

    def test_merged_review_submission_rejects_blocked_task_and_human_gate(self) -> None:
        task = self.state["tasks"][0]
        task["status"] = "blocked"
        task["waiting_for"] = "Human/Ops"
        with self.assertRaisesRegex(SystemExit, r"task is currently blocked \(waiting for Human/Ops\)"):
            ai_status.review_submission_for_task(task, "1305")

        task["status"] = "in_progress"
        task.pop("waiting_for", None)
        task["task_class"] = "human_gate"
        with self.assertRaisesRegex(SystemExit, r"task carries an unresolved human gate"):
            ai_status.review_submission_for_task(task, "1305")

    def test_command_approve_with_merged_review_submission_when_remote_branch_deleted(self) -> None:
        source_sha = "1111111122222222333333334444444455555555"
        merge_commit = "9999999988888888777777776666666655555555"
        task = self.state["tasks"][0]
        task["status"] = "review"
        task["review_submission"] = {
            "pr_number": 1305,
            "pr_url": "https://github.com/example/repo/pull/1305",
            "branch": "task/REG-002",
            "remote_sha": source_sha,
            "base_branch": "dev",
            "verified_at": "2026-09-13T06:53:45Z",
            "merged_at": "2026-09-13T06:53:45Z",
            "merge_commit": merge_commit,
            "ci_status": "success",
            **bound_source(source_sha, "Codex"),
        }
        with (
            mock.patch.dict(os.environ, {"AI_NAME": "Claude"}, clear=False),
            mock.patch.object(ai_status, "resolve_task_sha", return_value=None),
            mock.patch.object(ai_status, "git_command_succeeds", return_value=True),
            mock.patch.object(ai_status, "task_pr_ci_status", return_value=("MERGED", "success")),
        ):
            ai_status.command_approve(self.state, ["REG-002", "Review approved by Claude"])

        self.assertEqual(task["status"], "review_approved")
        self.assertEqual(task["approved_head"], source_sha)

    def test_merged_review_submission_with_real_git_ancestry(self) -> None:
        temp_dir = Path(tempfile.mkdtemp(prefix="test-merged-ancestry-"))
        self.addCleanup(shutil.rmtree, temp_dir, ignore_errors=True)

        def git(*args: str) -> str:
            return subprocess.run(
                ["git", *args], cwd=temp_dir, check=True, capture_output=True, text=True
            ).stdout.strip()

        git("init", "-q", "-b", "dev")
        git("config", "user.email", "worker@pantheon.local")
        git("config", "user.name", "Worker")
        (temp_dir / "base.txt").write_text("base content\n", encoding="utf-8")
        git("add", "-A")
        git("commit", "-q", "-m", "Initial base commit")

        git("checkout", "-q", "-b", "task/REG-002")
        (temp_dir / "feature.txt").write_text("task feature\n", encoding="utf-8")
        git("add", "-A")
        git("commit", "-q", "-m", "REG-002: add feature\n\nTask-ID: REG-002\nLLM-Agent: Codex\nReviewer: Claude")
        source_sha = git("rev-parse", "HEAD")

        git("checkout", "-q", "dev")
        git("merge", "--no-ff", "-q", "-m", "Merge pull request #1305 from task/REG-002", "task/REG-002")
        merge_commit = git("rev-parse", "HEAD")

        pr = {
            "number": 1305,
            "state": "MERGED",
            "url": "https://github.com/example/repo/pull/1305",
            "headRefName": "task/REG-002",
            "headRefOid": source_sha,
            "baseRefName": "dev",
            "isDraft": False,
            "mergedAt": "2026-09-13T06:53:45Z",
            "mergeCommit": {"oid": merge_commit},
            "statusCheckRollup": [
                {"__typename": "CheckRun", "name": "product", "status": "COMPLETED", "conclusion": "SUCCESS"},
                {"__typename": "CheckRun", "name": "orchestrator", "status": "COMPLETED", "conclusion": "SUCCESS"},
            ],
        }
        task = self.state["tasks"][0]
        # Real Git ancestry and real delivery identity execution (NO mocking of inspect_delivery_identity!)
        with (
            mock.patch.dict(os.environ, {"AI_NAME": "Codex"}, clear=False),
            mock.patch.object(ai_status, "status_runtime_config", return_value={}),
            mock.patch.object(ai_status, "task_repository_id", return_value="pantheon"),
            mock.patch.object(ai_status, "repository_local_path", return_value=temp_dir),
            mock.patch.object(ai_status, "delivery_merge_target_branch", return_value="dev"),
            mock.patch.object(ai_status, "run_gh_json_command", return_value=pr),
        ):
            submission = ai_status.review_submission_for_task(task, "1305", actor="Codex")
            self.assertEqual(submission["pr_number"], 1305)
            self.assertEqual(submission["remote_sha"], source_sha)
            self.assertEqual(submission["merge_commit"], merge_commit)
            self.assertEqual(submission["ci_status"], "success")

            # Positive submission via command
            ai_status.command_submit_review(self.state, ["REG-002", "1305", "First submission"])
            self.assertEqual(task["status"], "review")
            self.assertEqual(task["next"], "First submission")

        # Now test negative delivery identity with an invalid commit trailer
        git("checkout", "-q", "-b", "task/BAD-001", "dev")
        (temp_dir / "bad.txt").write_text("bad feature\n", encoding="utf-8")
        git("add", "-A")
        # Commit missing Reviewer trailer
        git("commit", "-q", "-m", "BAD-001: bad commit\n\nTask-ID: BAD-001\nLLM-Agent: Codex")
        bad_source_sha = git("rev-parse", "HEAD")
        git("checkout", "-q", "dev")
        git("merge", "--no-ff", "-q", "-m", "Merge pull request #1306 from task/BAD-001", "task/BAD-001")
        bad_merge_commit = git("rev-parse", "HEAD")

        bad_pr = {
            "number": 1306,
            "state": "MERGED",
            "url": "https://github.com/example/repo/pull/1306",
            "headRefName": "task/BAD-001",
            "headRefOid": bad_source_sha,
            "baseRefName": "dev",
            "isDraft": False,
            "mergedAt": "2026-09-13T06:55:00Z",
            "mergeCommit": {"oid": bad_merge_commit},
            "statusCheckRollup": [
                {"__typename": "CheckRun", "name": "product", "status": "COMPLETED", "conclusion": "SUCCESS"},
            ],
        }
        bad_task = {
            "id": "BAD-001",
            "owner": "Codex",
            "reviewer": "Claude",
            "branch": "task/BAD-001",
            "status": "in_progress",
        }
        with (
            mock.patch.dict(os.environ, {"AI_NAME": "Codex"}, clear=False),
            mock.patch.object(ai_status, "status_runtime_config", return_value={}),
            mock.patch.object(ai_status, "task_repository_id", return_value="pantheon"),
            mock.patch.object(ai_status, "repository_local_path", return_value=temp_dir),
            mock.patch.object(ai_status, "delivery_merge_target_branch", return_value="dev"),
            mock.patch.object(ai_status, "run_gh_json_command", return_value=bad_pr),
        ):
            with self.assertRaisesRegex(SystemExit, r"delivery identity preflight failed"):
                ai_status.review_submission_for_task(bad_task, "1306", actor="Codex")

    def test_merged_review_submission_idempotency_preserves_approval_and_provenance(self) -> None:
        self.state["handoffs"] = []
        source_sha = "1111111122222222333333334444444455555555"
        merge_commit = "9999999988888888777777776666666655555555"
        pr = {
            "number": 1305,
            "state": "MERGED",
            "url": "https://github.com/example/repo/pull/1305",
            "headRefName": "task/REG-002",
            "headRefOid": source_sha,
            "baseRefName": "dev",
            "isDraft": False,
            "mergedAt": "2026-09-13T06:53:45Z",
            "mergeCommit": {"oid": merge_commit},
            "statusCheckRollup": [
                {"__typename": "CheckRun", "name": "product", "status": "COMPLETED", "conclusion": "SUCCESS"},
            ],
        }
        task = self.state["tasks"][0]

        # 1. Initial submission
        with (
            mock.patch.dict(os.environ, {"AI_NAME": "Codex"}, clear=False),
            mock.patch.object(ai_status, "status_runtime_config", return_value={}),
            mock.patch.object(ai_status, "task_repository_id", return_value="pantheon"),
            mock.patch.object(ai_status, "repository_local_path", return_value=ai_status.ROOT),
            mock.patch.object(ai_status, "delivery_merge_target_branch", return_value="dev"),
            mock.patch.object(ai_status, "run_gh_json_command", return_value=pr),
            mock.patch.object(ai_status, "git_command_succeeds", return_value=True),
            mock.patch.object(ai_status, "inspect_delivery_identity", side_effect=clean_delivery_scan()),
        ):
            ai_status.command_submit_review(self.state, ["REG-002", "1305", "Initial submission"])

        self.assertEqual(task["status"], "review")
        initial_verified_at = task["review_submission"]["verified_at"]
        initial_submitted_by = task["review_submission"]["submitted_by"]
        self.assertEqual(initial_submitted_by, "Codex")
        pending = [h for h in self.state["handoffs"] if h["status"] != "done"]
        self.assertEqual(len(pending), 1)
        self.assertEqual(pending[0]["to"], "Claude")
        self.assertEqual(len(self.state["handoffs"]), 1)

        # 2. Re-submitting while in review: preserves verified_at & submitted_by, does not duplicate handoff
        with (
            mock.patch.dict(os.environ, {"AI_NAME": "Codex"}, clear=False),
            mock.patch.object(ai_status, "status_runtime_config", return_value={}),
            mock.patch.object(ai_status, "task_repository_id", return_value="pantheon"),
            mock.patch.object(ai_status, "repository_local_path", return_value=ai_status.ROOT),
            mock.patch.object(ai_status, "delivery_merge_target_branch", return_value="dev"),
            mock.patch.object(ai_status, "run_gh_json_command", return_value=pr),
            mock.patch.object(ai_status, "git_command_succeeds", return_value=True),
            mock.patch.object(ai_status, "inspect_delivery_identity", side_effect=clean_delivery_scan()),
        ):
            ai_status.command_submit_review(self.state, ["REG-002", "1305", "Duplicate submission"])

        self.assertEqual(task["status"], "review")
        self.assertEqual(task["review_submission"]["verified_at"], initial_verified_at)
        self.assertEqual(task["review_submission"]["submitted_by"], initial_submitted_by)
        pending = [h for h in self.state["handoffs"] if h["status"] != "done"]
        self.assertEqual(len(pending), 1)
        self.assertEqual(pending[0]["to"], "Claude")
        self.assertEqual(len(self.state["handoffs"]), 1)

        # 3. Reviewer approves task -> review_approved
        with (
            mock.patch.dict(os.environ, {"AI_NAME": "Claude"}, clear=False),
            mock.patch.object(ai_status, "resolve_task_sha", return_value=None),
            mock.patch.object(ai_status, "git_command_succeeds", return_value=True),
            mock.patch.object(ai_status, "task_pr_ci_status", return_value=("MERGED", "success")),
        ):
            ai_status.command_approve(self.state, ["REG-002", "LGTM"])

        self.assertEqual(task["status"], "review_approved")
        self.assertEqual(task["approved_head"], source_sha)
        pending = [h for h in self.state["handoffs"] if h["status"] != "done"]
        self.assertEqual(len(pending), 1)
        self.assertEqual(pending[0]["to"], "Codex")
        self.assertEqual(len(self.state["handoffs"]), 2)

        # 4. Finalize retry / repeated submit_review on review_approved task:
        # Must NOT demote back to review, must NOT wipe approved_head, must preserve provenance!
        with (
            mock.patch.dict(os.environ, {"AI_NAME": "Codex"}, clear=False),
            mock.patch.object(ai_status, "status_runtime_config", return_value={}),
            mock.patch.object(ai_status, "task_repository_id", return_value="pantheon"),
            mock.patch.object(ai_status, "repository_local_path", return_value=ai_status.ROOT),
            mock.patch.object(ai_status, "delivery_merge_target_branch", return_value="dev"),
            mock.patch.object(ai_status, "run_gh_json_command", return_value=pr),
            mock.patch.object(ai_status, "git_command_succeeds", return_value=True),
            mock.patch.object(ai_status, "inspect_delivery_identity", side_effect=clean_delivery_scan()),
        ):
            ai_status.command_submit_review(self.state, ["REG-002", "1305", "Retry from finalize"])

        self.assertEqual(task["status"], "review_approved")
        self.assertEqual(task["approved_head"], source_sha)
        self.assertEqual(task["review_submission"]["verified_at"], initial_verified_at)
        self.assertEqual(task["review_submission"]["submitted_by"], initial_submitted_by)
        pending = [h for h in self.state["handoffs"] if h["status"] != "done"]
        self.assertEqual(len(pending), 1)
        self.assertEqual(pending[0]["to"], "Codex")
        self.assertEqual(len(self.state["handoffs"]), 2)

    def test_r2_resolved_blocker_does_not_prevent_open_submission(self) -> None:
        """R2 regression: blocker→start retains waiting_for but must not block valid OPEN submit."""
        source_sha = "1111111122222222333333334444444455555555"
        task = self.state["tasks"][0]
        # Simulate blocker→start sequence: status=in_progress, waiting_for retained
        task["status"] = "in_progress"
        task["waiting_for"] = "Human/Ops"
        # Blockers are resolved in state
        self.state.setdefault("blockers", []).append({
            "task_id": "REG-002",
            "status": "resolved",
            "resolved_at": "2026-09-13T06:00:00Z",
        })
        pr_open = {
            "number": 1305,
            "state": "OPEN",
            "url": "https://github.com/example/repo/pull/1305",
            "headRefName": "task/REG-002",
            "headRefOid": source_sha,
            "baseRefName": "dev",
            "isDraft": False,
        }
        with (
            mock.patch.dict(os.environ, {"AI_NAME": "Codex"}, clear=False),
            mock.patch.object(ai_status, "status_runtime_config", return_value={}),
            mock.patch.object(ai_status, "task_repository_id", return_value="pantheon"),
            mock.patch.object(ai_status, "repository_local_path", return_value=ai_status.ROOT),
            mock.patch.object(ai_status, "delivery_merge_target_branch", return_value="dev"),
            mock.patch.object(ai_status, "run_gh_json_command", return_value=pr_open),
            mock.patch.object(ai_status, "resolve_task_sha", return_value=source_sha),
            mock.patch.object(ai_status, "inspect_delivery_identity", side_effect=clean_delivery_scan()),
        ):
            # Must not raise "currently blocked" despite waiting_for being present
            ai_status.command_submit_review(self.state, ["REG-002", "1305", "Submit after resolved blocker"])

        self.assertEqual(task["status"], "review")
        self.assertEqual(task["review_submission"]["pr_number"], 1305)
        self.assertNotIn("waiting_for", task)
        self.assertIsNone(ai_status.task_review_gate_obligation_hold_reason(task, state=self.state))

        # Native approve completes the full submit -> review -> approve cycle.
        with (
            mock.patch.dict(os.environ, {"AI_NAME": "Claude"}, clear=False),
            mock.patch.object(ai_status, "resolve_task_sha", return_value=source_sha),
            mock.patch.object(ai_status, "review_source_independence_block_reason", return_value=None),
            mock.patch.object(ai_status, "task_pr_ci_status", return_value=("OPEN", "success")),
            mock.patch.object(ai_status, "append_log"),
        ):
            ai_status.command_approve(self.state, ["REG-002", "Approved after resolved blocker"])
        self.assertEqual(task["status"], "review_approved")
        self.assertEqual(task["approved_head"], source_sha)
        self.assertNotIn("waiting_for", task)
        self.assertIsNone(ai_status.task_review_gate_obligation_hold_reason(task, state=self.state))

    def test_r2_preexisting_review_with_historical_resolved_waiting_for_approves_and_preserves_independent_wait(self) -> None:
        source_sha = "1111111122222222333333334444444455555555"
        task = self.state["tasks"][0]
        task["status"] = "review"
        task["waiting_for"] = "Human/Ops"
        task["review_submission"] = {
            "pr_number": 1305,
            "pr_url": "https://github.com/example/repo/pull/1305",
            "branch": "task/REG-002",
            "remote_sha": source_sha,
            "base_branch": "dev",
            "verified_at": "2026-09-13T06:05:00Z",
            "submitted_by": "Codex",
        }
        self.state["blockers"] = [
            {
                "task_id": "REG-002",
                "status": "resolved",
                "resolved_at": "2026-09-13T06:00:00Z",
            }
        ]
        self.assertTrue(ai_status.waiting_for_is_historical_resolved_pointer(task, self.state))
        self.assertIsNone(ai_status.task_unresolved_board_obligation_reason(task, state=self.state))
        with (
            mock.patch.dict(os.environ, {"AI_NAME": "Claude"}, clear=False),
            mock.patch.object(ai_status, "resolve_task_sha", return_value=source_sha),
            mock.patch.object(ai_status, "review_source_independence_block_reason", return_value=None),
            mock.patch.object(ai_status, "task_pr_ci_status", return_value=("OPEN", "success")),
            mock.patch.object(ai_status, "append_log"),
        ):
            ai_status.command_approve(self.state, ["REG-002", "Approved historical review wait"])
        self.assertEqual(task["status"], "review_approved")
        self.assertNotIn("waiting_for", task)

        # Negative cases: bare waiting_for without matching resolved blocker,
        # resolved blocker for another actor, or simultaneous independent wait all fail closed.
        for label, status_val, blockers, handoffs in (
            ("bare_in_progress_wait", "in_progress", [], []),
            (
                "mismatched_resolved_worker_blocker",
                "in_progress",
                [{"task_id": "REG-002", "waiting_for": "Claude", "status": "resolved", "resolved_at": "2026-09-13T06:00:00Z"}],
                [],
            ),
            (
                "resolved_plus_open_independent_blocker",
                "in_progress",
                [
                    {"task_id": "REG-002", "status": "resolved", "resolved_at": "2026-09-13T06:00:00Z"},
                    {"task_id": "REG-002", "waiting_for": "Human/Ops", "status": "open", "message": "Client consent"},
                ],
                [],
            ),
            (
                "resolved_plus_pending_non_worker_handoff",
                "review",
                [{"task_id": "REG-002", "status": "resolved", "resolved_at": "2026-09-13T06:00:00Z"}],
                [{"task_id": "REG-002", "from": "Codex", "to": "Orchestrator", "status": "pending"}],
            ),
        ):
            with self.subTest(case=label):
                case_state = json.loads(json.dumps(self.state))
                case_task = case_state["tasks"][0]
                case_task["status"] = status_val
                case_task["waiting_for"] = "Human/Ops"
                case_state["blockers"] = blockers
                case_state["handoffs"] = handoffs
                self.assertFalse(ai_status.waiting_for_is_historical_resolved_pointer(case_task, case_state))
                self.assertIsNotNone(ai_status.task_unresolved_board_obligation_reason(case_task, state=case_state))
                with mock.patch.dict(os.environ, {"AI_NAME": "Codex" if status_val == "in_progress" else "Claude"}, clear=False):
                    with self.assertRaises(SystemExit):
                        if status_val == "in_progress":
                            ai_status.command_submit_review(case_state, ["REG-002", "1305", "Should fail"])
                        else:
                            ai_status.command_approve(case_state, ["REG-002", "Should fail"])
                self.assertEqual(case_task["waiting_for"], "Human/Ops")
                self.assertEqual(case_state["blockers"], blockers)

    def test_r2_explicitly_blocked_still_prevents_submission(self) -> None:
        """R2 regression: a task in explicit 'blocked' status must still be rejected."""
        task = self.state["tasks"][0]
        task["status"] = "blocked"
        task["waiting_for"] = "Human/Ops"
        with self.assertRaisesRegex(SystemExit, r"task is currently blocked"):
            ai_status.review_submission_for_task(task, "1305")

    def test_r4_first_open_to_merged_recovery_records_audit_time(self) -> None:
        """R4 regression: first OPEN-to-MERGED recovery records recovery_at/recovery_by and emits audit."""
        self.state["handoffs"] = []
        source_sha = "1111111122222222333333334444444455555555"
        merge_commit = "9999999988888888777777776666666655555555"
        task = self.state["tasks"][0]

        # 1. Initial OPEN submission
        pr_open = {
            "number": 1305,
            "state": "OPEN",
            "url": "https://github.com/example/repo/pull/1305",
            "headRefName": "task/REG-002",
            "headRefOid": source_sha,
            "baseRefName": "dev",
            "isDraft": False,
        }
        with (
            mock.patch.dict(os.environ, {"AI_NAME": "Codex"}, clear=False),
            mock.patch.object(ai_status, "status_runtime_config", return_value={}),
            mock.patch.object(ai_status, "task_repository_id", return_value="pantheon"),
            mock.patch.object(ai_status, "repository_local_path", return_value=ai_status.ROOT),
            mock.patch.object(ai_status, "delivery_merge_target_branch", return_value="dev"),
            mock.patch.object(ai_status, "run_gh_json_command", return_value=pr_open),
            mock.patch.object(ai_status, "resolve_task_sha", return_value=source_sha),
            mock.patch.object(ai_status, "inspect_delivery_identity", side_effect=clean_delivery_scan()),
        ):
            ai_status.command_submit_review(self.state, ["REG-002", "1305", "Initial OPEN submission"])

        initial_verified_at = task["review_submission"]["verified_at"]
        self.assertNotIn("merged_at", task["review_submission"])
        self.assertNotIn("recovery_at", task["review_submission"])

        # 2. Same PR now MERGED → first recovery
        pr_merged = {
            "number": 1305,
            "state": "MERGED",
            "url": "https://github.com/example/repo/pull/1305",
            "headRefName": "task/REG-002",
            "headRefOid": source_sha,
            "baseRefName": "dev",
            "isDraft": False,
            "mergedAt": "2026-09-13T06:53:45Z",
            "mergeCommit": {"oid": merge_commit},
            "statusCheckRollup": [
                {"__typename": "CheckRun", "name": "product", "status": "COMPLETED", "conclusion": "SUCCESS"},
            ],
        }
        with (
            mock.patch.dict(os.environ, {"AI_NAME": "Codex"}, clear=False),
            mock.patch.object(ai_status, "status_runtime_config", return_value={}),
            mock.patch.object(ai_status, "task_repository_id", return_value="pantheon"),
            mock.patch.object(ai_status, "repository_local_path", return_value=ai_status.ROOT),
            mock.patch.object(ai_status, "delivery_merge_target_branch", return_value="dev"),
            mock.patch.object(ai_status, "run_gh_json_command", return_value=pr_merged),
            mock.patch.object(ai_status, "git_command_succeeds", return_value=True),
            mock.patch.object(ai_status, "inspect_delivery_identity", side_effect=clean_delivery_scan()),
        ):
            ai_status.command_submit_review(self.state, ["REG-002", "1305", "Merged recovery"])

        sub = task["review_submission"]
        # Original verified_at and submitted_by preserved
        self.assertEqual(sub["verified_at"], initial_verified_at)
        self.assertEqual(sub["submitted_by"], "Codex")
        # Recovery time and actor recorded separately
        self.assertIn("recovery_at", sub)
        self.assertIn("recovery_by", sub)
        self.assertEqual(sub["recovery_by"], "Codex")
        # recovery_at is a valid ISO timestamp (may equal verified_at in fast tests)
        self.assertTrue(sub["recovery_at"])
        # Merged provenance recorded
        self.assertEqual(sub["merged_at"], "2026-09-13T06:53:45Z")
        self.assertEqual(sub["merge_commit"], merge_commit)
        # last_update advanced past initial
        # last_update was set during recovery (may match initial in sub-second execution)
        self.assertTrue(task["last_update"])

    def test_r2_merged_recovery_after_reopen_transitions_to_review_and_creates_reviewer_handoff(self) -> None:
        """R2 regression: after task is reopened to in_progress, first merged recovery transitions to review and creates pending reviewer handoff."""
        self.state["handoffs"] = []
        source_sha = "1111111122222222333333334444444455555555"
        merge_commit = "9999999988888888777777776666666655555555"
        task = self.state["tasks"][0]

        # 1. Initial OPEN submission
        pr_open = {
            "number": 1305,
            "state": "OPEN",
            "url": "https://github.com/example/repo/pull/1305",
            "headRefName": "task/REG-002",
            "headRefOid": source_sha,
            "baseRefName": "dev",
            "isDraft": False,
        }
        with (
            mock.patch.dict(os.environ, {"AI_NAME": "Codex"}, clear=False),
            mock.patch.object(ai_status, "status_runtime_config", return_value={}),
            mock.patch.object(ai_status, "task_repository_id", return_value="pantheon"),
            mock.patch.object(ai_status, "repository_local_path", return_value=ai_status.ROOT),
            mock.patch.object(ai_status, "delivery_merge_target_branch", return_value="dev"),
            mock.patch.object(ai_status, "run_gh_json_command", return_value=pr_open),
            mock.patch.object(ai_status, "resolve_task_sha", return_value=source_sha),
            mock.patch.object(ai_status, "inspect_delivery_identity", side_effect=clean_delivery_scan()),
        ):
            ai_status.command_submit_review(self.state, ["REG-002", "1305", "Initial OPEN submission"])

        self.assertEqual(task["status"], "review")

        # 2. Reviewer reopens task to in_progress; Orchestrator decides that reopen event.
        with mock.patch.dict(os.environ, {"AI_NAME": "Claude"}, clear=False):
            ai_status.command_reopen(self.state, ["REG-002", "Please fix XYZ"])
        self.assertEqual(task["status"], "in_progress")
        reopen_ev = task["review_reopen_history"][-1]
        with mock.patch.dict(os.environ, {"AI_NAME": "Orchestrator"}, clear=False):
            ai_status.command_note(
                self.state,
                [
                    "REG-002",
                    "Proceed with merged recovery",
                    f"--event-id={reopen_ev['event_id']}",
                    f"--event-version={reopen_ev['event_version']}",
                ],
            )

        # 3. Owner submits merged recovery for the same PR now merged
        pr_merged = {
            "number": 1305,
            "state": "MERGED",
            "url": "https://github.com/example/repo/pull/1305",
            "headRefName": "task/REG-002",
            "headRefOid": source_sha,
            "baseRefName": "dev",
            "isDraft": False,
            "mergedAt": "2026-09-13T06:53:45Z",
            "mergeCommit": {"oid": merge_commit},
            "statusCheckRollup": [
                {"__typename": "CheckRun", "name": "product", "status": "COMPLETED", "conclusion": "SUCCESS"},
            ],
        }
        with (
            mock.patch.dict(os.environ, {"AI_NAME": "Codex"}, clear=False),
            mock.patch.object(ai_status, "status_runtime_config", return_value={}),
            mock.patch.object(ai_status, "task_repository_id", return_value="pantheon"),
            mock.patch.object(ai_status, "repository_local_path", return_value=ai_status.ROOT),
            mock.patch.object(ai_status, "delivery_merge_target_branch", return_value="dev"),
            mock.patch.object(ai_status, "run_gh_json_command", return_value=pr_merged),
            mock.patch.object(ai_status, "git_command_succeeds", return_value=True),
            mock.patch.object(ai_status, "inspect_delivery_identity", side_effect=clean_delivery_scan()),
        ):
            ai_status.command_submit_review(self.state, ["REG-002", "1305", "Merged recovery after reopen"])

        # Must have transitioned to "review"
        self.assertEqual(task["status"], "review")
        # Pending handoff to reviewer must exist
        pending = [h for h in self.state["handoffs"] if h["status"] == "pending"]
        self.assertEqual(len(pending), 1)
        self.assertEqual(pending[0]["to"], "Claude")
        self.assertEqual(pending[0]["from"], "Codex")

        # Recovery provenance must be recorded
        sub = task["review_submission"]
        self.assertIn("recovery_at", sub)
        self.assertEqual(sub["recovery_by"], "Codex")
        self.assertEqual(sub["merged_at"], "2026-09-13T06:53:45Z")

    def test_r3_merged_recovery_retries_preserve_full_provenance(self) -> None:
        """R3 regression: repeated merged recovery submissions preserve recovery_at/recovery_by and verified_at/submitted_by across review and review_approved."""
        self.state["handoffs"] = []
        source_sha = "1111111122222222333333334444444455555555"
        merge_commit = "9999999988888888777777776666666655555555"
        task = self.state["tasks"][0]

        # 1. Initial OPEN submission
        pr_open = {
            "number": 1305,
            "state": "OPEN",
            "url": "https://github.com/example/repo/pull/1305",
            "headRefName": "task/REG-002",
            "headRefOid": source_sha,
            "baseRefName": "dev",
            "isDraft": False,
        }
        with (
            mock.patch.dict(os.environ, {"AI_NAME": "Codex"}, clear=False),
            mock.patch.object(ai_status, "status_runtime_config", return_value={}),
            mock.patch.object(ai_status, "task_repository_id", return_value="pantheon"),
            mock.patch.object(ai_status, "repository_local_path", return_value=ai_status.ROOT),
            mock.patch.object(ai_status, "delivery_merge_target_branch", return_value="dev"),
            mock.patch.object(ai_status, "run_gh_json_command", return_value=pr_open),
            mock.patch.object(ai_status, "resolve_task_sha", return_value=source_sha),
            mock.patch.object(ai_status, "inspect_delivery_identity", side_effect=clean_delivery_scan()),
        ):
            ai_status.command_submit_review(self.state, ["REG-002", "1305", "Initial OPEN submission"])

        initial_verified_at = task["review_submission"]["verified_at"]
        initial_submitted_by = task["review_submission"]["submitted_by"]

        # 2. First MERGED recovery
        pr_merged = {
            "number": 1305,
            "state": "MERGED",
            "url": "https://github.com/example/repo/pull/1305",
            "headRefName": "task/REG-002",
            "headRefOid": source_sha,
            "baseRefName": "dev",
            "isDraft": False,
            "mergedAt": "2026-09-13T06:53:45Z",
            "mergeCommit": {"oid": merge_commit},
            "statusCheckRollup": [
                {"__typename": "CheckRun", "name": "product", "status": "COMPLETED", "conclusion": "SUCCESS"},
            ],
        }
        with (
            mock.patch.dict(os.environ, {"AI_NAME": "Codex"}, clear=False),
            mock.patch.object(ai_status, "status_runtime_config", return_value={}),
            mock.patch.object(ai_status, "task_repository_id", return_value="pantheon"),
            mock.patch.object(ai_status, "repository_local_path", return_value=ai_status.ROOT),
            mock.patch.object(ai_status, "delivery_merge_target_branch", return_value="dev"),
            mock.patch.object(ai_status, "run_gh_json_command", return_value=pr_merged),
            mock.patch.object(ai_status, "git_command_succeeds", return_value=True),
            mock.patch.object(ai_status, "inspect_delivery_identity", side_effect=clean_delivery_scan()),
        ):
            ai_status.command_submit_review(self.state, ["REG-002", "1305", "First merged recovery"])

        first_recovery_at = task["review_submission"]["recovery_at"]
        first_recovery_by = task["review_submission"]["recovery_by"]
        self.assertTrue(first_recovery_at)
        self.assertEqual(first_recovery_by, "Codex")

        # 3. Second MERGED recovery while in review: must retain recovery_at/recovery_by
        with (
            mock.patch.dict(os.environ, {"AI_NAME": "Codex"}, clear=False),
            mock.patch.object(ai_status, "status_runtime_config", return_value={}),
            mock.patch.object(ai_status, "task_repository_id", return_value="pantheon"),
            mock.patch.object(ai_status, "repository_local_path", return_value=ai_status.ROOT),
            mock.patch.object(ai_status, "delivery_merge_target_branch", return_value="dev"),
            mock.patch.object(ai_status, "run_gh_json_command", return_value=pr_merged),
            mock.patch.object(ai_status, "git_command_succeeds", return_value=True),
            mock.patch.object(ai_status, "inspect_delivery_identity", side_effect=clean_delivery_scan()),
        ):
            ai_status.command_submit_review(self.state, ["REG-002", "1305", "Retry merged recovery in review"])

        sub2 = task["review_submission"]
        self.assertEqual(sub2["verified_at"], initial_verified_at)
        self.assertEqual(sub2["submitted_by"], initial_submitted_by)
        self.assertEqual(sub2["recovery_at"], first_recovery_at)
        self.assertEqual(sub2["recovery_by"], first_recovery_by)

        # 4. Reviewer approves -> review_approved
        with (
            mock.patch.dict(os.environ, {"AI_NAME": "Claude"}, clear=False),
            mock.patch.object(ai_status, "resolve_task_sha", return_value=None),
            mock.patch.object(ai_status, "git_command_succeeds", return_value=True),
            mock.patch.object(ai_status, "task_pr_ci_status", return_value=("MERGED", "success")),
        ):
            ai_status.command_approve(self.state, ["REG-002", "LGTM"])

        self.assertEqual(task["status"], "review_approved")

        # 5. Finalize retry while in review_approved: must retain full provenance and approved state
        with (
            mock.patch.dict(os.environ, {"AI_NAME": "Codex"}, clear=False),
            mock.patch.object(ai_status, "status_runtime_config", return_value={}),
            mock.patch.object(ai_status, "task_repository_id", return_value="pantheon"),
            mock.patch.object(ai_status, "repository_local_path", return_value=ai_status.ROOT),
            mock.patch.object(ai_status, "delivery_merge_target_branch", return_value="dev"),
            mock.patch.object(ai_status, "run_gh_json_command", return_value=pr_merged),
            mock.patch.object(ai_status, "git_command_succeeds", return_value=True),
            mock.patch.object(ai_status, "inspect_delivery_identity", side_effect=clean_delivery_scan()),
        ):
            ai_status.command_submit_review(self.state, ["REG-002", "1305", "Retry merged recovery in approved"])

        self.assertEqual(task["status"], "review_approved")
        self.assertEqual(task["approved_head"], source_sha)
        sub3 = task["review_submission"]
        self.assertEqual(sub3["verified_at"], initial_verified_at)
        self.assertEqual(sub3["submitted_by"], initial_submitted_by)
        self.assertEqual(sub3["recovery_at"], first_recovery_at)
        self.assertEqual(sub3["recovery_by"], first_recovery_by)

    def test_r1_workspace_lease_lifecycle_merged_review_reopen_and_owner_reconnect(self) -> None:
        """R1 integration: real-Git lifecycle covering owner refresh -> submission -> reviewer lease pinning exact SHA -> reviewer reopen -> next owner lease re-attaching cleanly -> dirty gate."""
        import sys
        orch_dir = Path(__file__).resolve().parents[1] / ".orchestrator"
        if str(orch_dir) not in sys.path:
            sys.path.insert(0, str(orch_dir))
        import worker_workspace

        with tempfile.TemporaryDirectory() as tmpdir:
            repo_root = Path(tmpdir) / "repo"
            repo_root.mkdir()
            # Initialize git repo
            subprocess.run(["git", "init", "-b", "dev", str(repo_root)], capture_output=True, check=True)
            subprocess.run(["git", "config", "user.name", "Test Agent"], cwd=repo_root, check=True)
            subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=repo_root, check=True)

            # Initial commit on dev
            (repo_root / "README.md").write_text("initial")
            (repo_root / ".gitignore").write_text("ai-status.json\n")
            subprocess.run(["git", "add", "README.md", ".gitignore"], cwd=repo_root, check=True)
            subprocess.run(["git", "commit", "-m", "initial commit"], cwd=repo_root, check=True)
            base_sha = subprocess.run(["git", "rev-parse", "HEAD"], cwd=repo_root, capture_output=True, text=True, check=True).stdout.strip()

            # Create task branch
            branch = "task/REG-002"
            subprocess.run(["git", "branch", branch, base_sha], cwd=repo_root, check=True)

            # Create worktree for task branch
            worktree_path = Path(tmpdir) / "workers" / "pantheon" / "reg-002"
            worktree_path.parent.mkdir(parents=True, exist_ok=True)
            subprocess.run(["git", "worktree", "add", str(worktree_path), branch], cwd=repo_root, check=True)

            # 1. Owner makes a commit in worktree
            (worktree_path / "feature.txt").write_text("feature content")
            subprocess.run(["git", "add", "feature.txt"], cwd=worktree_path, check=True)
            subprocess.run(["git", "commit", "-m", "REG-002: feature work"], cwd=worktree_path, check=True)
            submitted_sha = subprocess.run(["git", "rev-parse", "HEAD"], cwd=worktree_path, capture_output=True, text=True, check=True).stdout.strip()

            # 2. Simulate merge into dev on repo
            subprocess.run(["git", "checkout", "dev"], cwd=repo_root, check=True)
            subprocess.run(["git", "merge", "--no-ff", branch, "-m", f"Merge pull request #1305 from {branch}"], cwd=repo_root, check=True)
            merge_sha = subprocess.run(["git", "rev-parse", "HEAD"], cwd=repo_root, capture_output=True, text=True, check=True).stdout.strip()

            # 3. Simulate worktree fast-forwarded to dev / advanced past submitted_sha
            subprocess.run(["git", "merge", "--ff-only", merge_sha], cwd=worktree_path, check=True)
            wt_head_before_review = subprocess.run(["git", "rev-parse", "HEAD"], cwd=worktree_path, capture_output=True, text=True, check=True).stdout.strip()
            self.assertEqual(wt_head_before_review, merge_sha)

            # 4. Reviewer lease is prepared with required_head=submitted_sha
            existing = worker_workspace._existing_worktree_for_branch(repo_root, branch, exclude_root=True, expected_path=worktree_path)
            self.assertEqual(existing, worktree_path)

            ok, status = worker_workspace._refresh_reused_worker_worktree(
                repo_root,
                worktree_path,
                base_sha,
                branch,
                network_timeout_seconds=5.0,
                materialized_paths=set(),
                required_head=submitted_sha,
            )
            self.assertTrue(ok)
            self.assertIn("review_head_pinned", status)

            # Worktree HEAD is now pinned at exact submitted_sha (detached)
            pinned_sha = subprocess.run(["git", "rev-parse", "HEAD"], cwd=worktree_path, capture_output=True, text=True, check=True).stdout.strip()
            self.assertEqual(pinned_sha, submitted_sha)
            branch_rc, _ = worker_workspace._git_output(worktree_path, "symbolic-ref", "--quiet", "--short", "HEAD")
            self.assertNotEqual(branch_rc, 0)

            # 4b. Reviewer runs task_start.sh verifier - must succeed on verified immutable review checkout
            (worktree_path / "ai-status.json").write_text(
                json.dumps({"tasks": [{"id": "REG-002", "review_submission": {"remote_sha": submitted_sha}}]}),
                encoding="utf-8",
            )
            task_start_script = Path(__file__).resolve().parents[1] / "delivery_toolchain" / "git" / "task_start.sh"
            ts_proc = subprocess.run(["bash", str(task_start_script), "REG-002"], cwd=worktree_path, capture_output=True, text=True, check=False)
            self.assertEqual(ts_proc.returncode, 0, f"task_start.sh failed: {ts_proc.stderr}")
            self.assertIn("verified immutable review checkout", ts_proc.stdout)

            # 5. Reviewer retry lease with required_head=submitted_sha
            existing = worker_workspace._existing_worktree_for_branch(repo_root, branch, exclude_root=True, expected_path=worktree_path)
            self.assertEqual(existing, worktree_path)
            ok, status = worker_workspace._refresh_reused_worker_worktree(
                repo_root,
                worktree_path,
                base_sha,
                branch,
                network_timeout_seconds=5.0,
                materialized_paths=set(),
                required_head=submitted_sha,
            )
            self.assertTrue(ok)

            # 6. Reviewer reopens -> Owner is leased next (required_head=None)
            existing = worker_workspace._existing_worktree_for_branch(repo_root, branch, exclude_root=True, expected_path=worktree_path)
            self.assertEqual(existing, worktree_path)
            ok, status = worker_workspace._refresh_reused_worker_worktree(
                repo_root,
                worktree_path,
                base_sha,
                branch,
                network_timeout_seconds=5.0,
                materialized_paths=set(),
                required_head=None,
            )
            self.assertTrue(ok)

            # Owner worktree is cleanly re-attached to branch!
            branch_rc, current_branch = worker_workspace._git_output(worktree_path, "symbolic-ref", "--quiet", "--short", "HEAD")
            self.assertEqual(branch_rc, 0)
            self.assertEqual(current_branch, branch)

            # 7. Dirty worktree gate: leave untracked file, next lease fails closed
            (worktree_path / "dirty.tmp").write_text("untracked")
            ok, status = worker_workspace._refresh_reused_worker_worktree(
                repo_root,
                worktree_path,
                base_sha,
                branch,
                network_timeout_seconds=5.0,
                materialized_paths=set(),
                required_head=None,
            )
            self.assertFalse(ok)
            self.assertTrue(worker_workspace._is_skipped_dirty_worktree(status))

    def test_r1_open_review_reopen_and_owner_reconnect_preserves_submitted_work(self) -> None:
        """R1 integration: real-Git lifecycle for OPEN PR where reviewer lease advances local task branch from ancestor to submitted H, and owner lease after reopen preserves H in checkout."""
        import sys
        orch_dir = Path(__file__).resolve().parents[1] / ".orchestrator"
        if str(orch_dir) not in sys.path:
            sys.path.insert(0, str(orch_dir))
        import worker_workspace

        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            origin = root / "origin.git"
            seed = root / "seed"
            repo = root / "repo"
            task_id = "OPEN-REVIEW-001"
            branch = f"task/{task_id}"

            subprocess.run(["git", "init", "--bare", str(origin)], capture_output=True, check=True)
            subprocess.run(["git", "init", "-b", "dev", str(seed)], capture_output=True, check=True)
            subprocess.run(["git", "config", "user.name", "Test Agent"], cwd=seed, check=True)
            subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=seed, check=True)

            (seed / "base.txt").write_text("base\n")
            subprocess.run(["git", "add", "base.txt"], cwd=seed, check=True)
            subprocess.run(["git", "commit", "-m", "base"], cwd=seed, check=True)
            base_sha = subprocess.run(["git", "rev-parse", "HEAD"], cwd=seed, capture_output=True, text=True, check=True).stdout.strip()
            subprocess.run(["git", "remote", "add", "origin", str(origin)], cwd=seed, check=True)
            subprocess.run(["git", "push", "origin", "dev"], cwd=seed, check=True)
            subprocess.run(["git", "symbolic-ref", "HEAD", "refs/heads/dev"], cwd=origin, check=True)

            subprocess.run(["git", "clone", str(origin), str(repo)], capture_output=True, check=True)
            workspace = root / "workers" / "pantheon" / "open-review-001"
            workspace.parent.mkdir(parents=True, exist_ok=True)
            subprocess.run(["git", "worktree", "add", "-b", branch, str(workspace), base_sha], cwd=repo, check=True)

            # Remote owner publishes H while local task ref stays at A
            subprocess.run(["git", "checkout", "-b", branch], cwd=seed, check=True)
            (seed / "submitted.txt").write_text("submitted work that must survive review\n")
            subprocess.run(["git", "add", "submitted.txt"], cwd=seed, check=True)
            subprocess.run(["git", "commit", "-m", "submitted task source"], cwd=seed, check=True)
            submitted_sha = subprocess.run(["git", "rev-parse", "HEAD"], cwd=seed, capture_output=True, text=True, check=True).stdout.strip()
            subprocess.run(["git", "push", "origin", branch], cwd=seed, check=True)
            subprocess.run(["git", "fetch", "origin", branch], cwd=repo, check=True)

            # 1. Reviewer lease with required_head=submitted_sha
            ok, status = worker_workspace._refresh_reused_worker_worktree(
                repo,
                workspace,
                base_sha,
                branch,
                network_timeout_seconds=5.0,
                materialized_paths=set(),
                required_head=submitted_sha,
            )
            self.assertTrue(ok)
            self.assertIn("review_head_pinned", status)
            self.assertEqual(
                subprocess.run(["git", "rev-parse", "HEAD"], cwd=workspace, capture_output=True, text=True, check=True).stdout.strip(),
                submitted_sha,
            )
            self.assertEqual(
                subprocess.run(["git", "rev-parse", branch], cwd=repo, capture_output=True, text=True, check=True).stdout.strip(),
                submitted_sha,
            )
            self.assertTrue((workspace / "submitted.txt").exists())

            # 2. Reviewer reopens -> Owner lease with required_head=None
            ok, status = worker_workspace._refresh_reused_worker_worktree(
                repo,
                workspace,
                base_sha,
                branch,
                network_timeout_seconds=5.0,
                materialized_paths=set(),
                required_head=None,
            )
            self.assertTrue(ok)
            self.assertEqual(
                subprocess.run(["git", "rev-parse", "HEAD"], cwd=workspace, capture_output=True, text=True, check=True).stdout.strip(),
                submitted_sha,
            )
            self.assertEqual(
                subprocess.run(["git", "branch", "--show-current"], cwd=workspace, capture_output=True, text=True, check=True).stdout.strip(),
                branch,
            )
            self.assertTrue((workspace / "submitted.txt").exists())

    def test_r3_workspace_reattachment_rejects_clean_detached_drift_and_preserves_work(self) -> None:
        """R3: Reattaching a detached workspace when clean-but-committed extra commits exist (drift D) must refuse with wrong_branch, preserving D from being orphaned."""
        import sys
        orch_dir = Path(__file__).resolve().parents[1] / ".orchestrator"
        if str(orch_dir) not in sys.path:
            sys.path.insert(0, str(orch_dir))
        import worker_workspace

        with tempfile.TemporaryDirectory() as tmpdir:
            repo_root = Path(tmpdir) / "repo"
            repo_root.mkdir()
            subprocess.run(["git", "init", "-b", "dev", str(repo_root)], capture_output=True, check=True)
            subprocess.run(["git", "config", "user.name", "Test Agent"], cwd=repo_root, check=True)
            subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=repo_root, check=True)

            (repo_root / "README.md").write_text("initial")
            subprocess.run(["git", "add", "README.md"], cwd=repo_root, check=True)
            subprocess.run(["git", "commit", "-m", "initial commit"], cwd=repo_root, check=True)
            base_sha = subprocess.run(["git", "rev-parse", "HEAD"], cwd=repo_root, capture_output=True, text=True, check=True).stdout.strip()

            branch = "task/DRIFT-001"
            subprocess.run(["git", "branch", branch, base_sha], cwd=repo_root, check=True)

            worktree_path = Path(tmpdir) / "workers" / "pantheon" / "drift-001"
            worktree_path.parent.mkdir(parents=True, exist_ok=True)
            subprocess.run(["git", "worktree", "add", str(worktree_path), branch], cwd=repo_root, check=True)

            # Task commit H on task branch
            (worktree_path / "task.txt").write_text("task work")
            subprocess.run(["git", "add", "task.txt"], cwd=worktree_path, check=True)
            subprocess.run(["git", "commit", "-m", "DRIFT-001: task commit H"], cwd=worktree_path, check=True)
            h_sha = subprocess.run(["git", "rev-parse", "HEAD"], cwd=worktree_path, capture_output=True, text=True, check=True).stdout.strip()

            # Reviewer checks out H in detached HEAD
            subprocess.run(["git", "checkout", h_sha], cwd=worktree_path, check=True)
            self.assertNotEqual(
                worker_workspace._git_output(worktree_path, "symbolic-ref", "--quiet", "--short", "HEAD")[0],
                0,
            )

            # Detached commit D with extra committed work above H
            (worktree_path / "extra_drift.txt").write_text("extra unmerged work in detached HEAD")
            subprocess.run(["git", "add", "extra_drift.txt"], cwd=worktree_path, check=True)
            subprocess.run(["git", "commit", "-m", "DRIFT-001: detached drift D"], cwd=worktree_path, check=True)
            d_sha = subprocess.run(["git", "rev-parse", "HEAD"], cwd=worktree_path, capture_output=True, text=True, check=True).stdout.strip()
            self.assertNotEqual(d_sha, h_sha)

            # Owner lease arrives (required_head=None): must REFUSE with wrong_branch and NOT switch to task branch
            ok, status = worker_workspace._refresh_reused_worker_worktree(
                repo_root,
                worktree_path,
                base_sha,
                branch,
                network_timeout_seconds=5.0,
                materialized_paths=set(),
                required_head=None,
            )
            self.assertFalse(ok)
            self.assertTrue(status.startswith("wrong_branch:"), f"Expected wrong_branch, got {status}")
            self.assertIn("unmerged commits", status)

            # Crucial: Worktree HEAD is still at D, and extra_drift.txt is PRESERVED
            current_head = subprocess.run(["git", "rev-parse", "HEAD"], cwd=worktree_path, capture_output=True, text=True, check=True).stdout.strip()
            self.assertEqual(current_head, d_sha)
            self.assertTrue((worktree_path / "extra_drift.txt").exists())

            # A reviewer retry must preserve the same unreferenced detached work.
            ok_review, review_status = worker_workspace._refresh_reused_worker_worktree(
                repo_root, worktree_path, base_sha, branch,
                network_timeout_seconds=5.0, materialized_paths=set(), required_head=h_sha,
            )
            self.assertFalse(ok_review, review_status)
            self.assertIn("unpreserved detached", review_status)
            self.assertEqual(worker_workspace._git_commit_oid(worktree_path, "HEAD"), d_sha)
            self.assertTrue((worktree_path / "extra_drift.txt").exists())

            # A durable branch explicitly preserving D makes backward pinning safe.
            subprocess.run(["git", "branch", "preserved-drift", d_sha], cwd=repo_root, check=True)
            ok_preserved, preserved_status = worker_workspace._refresh_reused_worker_worktree(
                repo_root, worktree_path, base_sha, branch,
                network_timeout_seconds=5.0, materialized_paths=set(), required_head=h_sha,
            )
            self.assertTrue(ok_preserved, preserved_status)
            self.assertEqual(worker_workspace._git_commit_oid(worktree_path, "HEAD"), h_sha)
            self.assertEqual(worker_workspace._git_commit_oid(repo_root, "refs/heads/preserved-drift"), d_sha)

            # Now test normal reviewer-to-owner reattachment (detached at H without extra drift)
            subprocess.run(["git", "checkout", h_sha], cwd=worktree_path, check=True)
            ok_clean, status_clean = worker_workspace._refresh_reused_worker_worktree(
                repo_root,
                worktree_path,
                base_sha,
                branch,
                network_timeout_seconds=5.0,
                materialized_paths=set(),
                required_head=None,
            )
            self.assertTrue(ok_clean, f"Clean reattach failed: {status_clean}")
            branch_rc, current_branch = worker_workspace._git_output(worktree_path, "symbolic-ref", "--quiet", "--short", "HEAD")
            self.assertEqual(branch_rc, 0)
            self.assertEqual(current_branch, branch)

    def test_r1_deleted_branch_merged_recovery_submit_approve_emit_status_and_owner_done(self) -> None:
        """R1: Deleted-branch merged recovery completes approve -> status check emission on immutable merged SHA -> owner done."""
        with tempfile.TemporaryDirectory() as tmpdir:
            repo_root = Path(tmpdir) / "repo"
            repo_root.mkdir()
            subprocess.run(["git", "init", "-b", "dev", str(repo_root)], capture_output=True, check=True)
            subprocess.run(["git", "config", "user.name", "Test Agent"], cwd=repo_root, check=True)
            subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=repo_root, check=True)

            (repo_root / "README.md").write_text("initial")
            subprocess.run(["git", "add", "README.md"], cwd=repo_root, check=True)
            subprocess.run(["git", "commit", "-m", "initial commit"], cwd=repo_root, check=True)

            branch = "task/MERGED-REC-001"
            subprocess.run(["git", "checkout", "-b", branch], cwd=repo_root, check=True)
            (repo_root / "feature.txt").write_text("feature content")
            subprocess.run(["git", "add", "feature.txt"], cwd=repo_root, check=True)
            subprocess.run(["git", "commit", "-m", "MERGED-REC-001: feature commit H"], cwd=repo_root, check=True)
            h_sha = subprocess.run(["git", "rev-parse", "HEAD"], cwd=repo_root, capture_output=True, text=True, check=True).stdout.strip()

            subprocess.run(["git", "checkout", "dev"], cwd=repo_root, check=True)
            subprocess.run(["git", "merge", "--no-ff", branch, "-m", "Merge pull request #1305 from task/MERGED-REC-001"], cwd=repo_root, check=True)
            merge_sha = subprocess.run(["git", "rev-parse", "HEAD"], cwd=repo_root, capture_output=True, text=True, check=True).stdout.strip()

            # Delete the local task branch to simulate branch deletion after merge
            subprocess.run(["git", "branch", "-D", branch], cwd=repo_root, check=True)
            subprocess.run(["git", "remote", "add", "origin", str(repo_root)], cwd=repo_root, check=True)
            subprocess.run(["git", "update-ref", "refs/remotes/origin/dev", "dev"], cwd=repo_root, check=True)

            task_id = "MERGED-REC-001"
            task = {
                "id": task_id,
                "title": "Merged recovery task",
                "status": "review",
                "owner": "Antigravity2",
                "reviewer": "Codex2",
                "branch": branch,
                "review_submission": {
                    "pr_number": 1305,
                    "pr_url": "https://github.com/alfloop-dev/odayplus/pull/1305",
                    "branch": branch,
                    "base_branch": "dev",
                    "remote_sha": h_sha,
                    "submitted_at": "2026-09-13T10:00:00Z",
                    "submitted_by": "Antigravity2",
                    "merged_at": "2026-09-13T10:05:00Z",
                    "merge_commit": merge_sha,
                    **bound_source(h_sha, "Antigravity2"),
                },
            }
            state = {
                "tasks": [task],
                "agents": [
                    {"name": "Antigravity2", "status": "active"},
                    {"name": "Codex2", "status": "active"},
                ],
            }

            # 1. Test payload before approval (state == "review") -> pending on h_sha
            with (
                mock.patch.object(ai_status, "ROOT", repo_root),
                mock.patch.object(ai_status, "repository_local_path", return_value=repo_root),
                mock.patch.object(ai_status, "resolve_task_sha", return_value=None),
            ):
                review_payload = ai_status.task_review_status_payload(task, "review")
                self.assertIsNotNone(review_payload)
                self.assertEqual(review_payload["sha"], h_sha)
                self.assertEqual(review_payload["state"], "pending")
                self.assertEqual(review_payload["context"], "task-review-gate")

            # 2. Reviewer approves
            with (
                mock.patch.object(ai_status, "ROOT", repo_root),
                mock.patch.object(ai_status, "repository_local_path", return_value=repo_root),
                mock.patch.object(ai_status, "load_state", return_value=state),
                mock.patch.object(ai_status, "save_state"),
                mock.patch.object(ai_status, "resolve_task_sha", return_value=None),
                mock.patch.object(ai_status, "task_pr_ci_status", return_value=("MERGED", "success")),
                mock.patch.object(ai_status, "post_task_review_status_payload", return_value=(True, "")) as mock_post,
            ):
                os.environ["AI_NAME"] = "Codex2"
                ai_status.command_approve(state, ["MERGED-REC-001", "LGTM approved"])

                self.assertEqual(task["status"], "review_approved")
                self.assertEqual(task["approved_head"], h_sha)

                # Test payload in review_approved
                approved_payload = ai_status.task_review_status_payload(task, "review_approved")
                self.assertIsNotNone(approved_payload)
                self.assertEqual(approved_payload["sha"], h_sha)
                self.assertEqual(approved_payload["state"], "success")
                self.assertEqual(approved_payload["context"], "task-review-gate")

                # Verify emit_task_review_status_check posted to GitHub API for h_sha
                ai_status.emit_task_review_status_check(task, "review_approved")
                mock_post.assert_called()
                last_call_payload = mock_post.call_args[0][0]
                self.assertEqual(last_call_payload["sha"], h_sha)
                self.assertEqual(last_call_payload["state"], "success")
                self.assertNotIn("review_gate_refresh_pending", task)

            # 3. Owner done with enforce_delivery_merged_gate
            pr_status_fixture = {
                "state": "MERGED",
                "headRefOid": h_sha,
                "headRefName": branch,
                "baseRefName": "dev",
                "mergedAt": "2026-09-13T10:05:00Z",
                "mergeCommit": {"oid": merge_sha},
                "statusCheckRollup": [
                    {
                        "__typename": "CheckRun",
                        "name": "build",
                        "status": "COMPLETED",
                        "conclusion": "SUCCESS",
                    },
                    {
                        "__typename": "StatusContext",
                        "context": "task-review-gate",
                        "state": "SUCCESS",
                    },
                ],
            }
            with (
                mock.patch.object(ai_status, "ROOT", repo_root),
                mock.patch.object(ai_status, "repository_local_path", return_value=repo_root),
                mock.patch.object(ai_status, "load_state", return_value=state),
                mock.patch.object(ai_status, "save_state"),
                mock.patch.object(ai_status, "pull_request_status_for_branch", return_value=pr_status_fixture),
            ):
                delivery = {"verified_head": h_sha}
                ai_status.enforce_delivery_merged_gate(
                    {"branch_workflow": {"dev_branch": "dev"}},
                    delivery,
                    repository_root=repo_root,
                    repository_id="pantheon",
                    branch=branch,
                    remote_names=["origin"],
                    approved_head=h_sha,
                    repository_slug_value="alfloop-dev/odayplus",
                    task=task,
                )
                self.assertTrue(delivery.get("merge_verified_via_pr"))
                self.assertEqual(delivery.get("ci_status"), "success")

    def test_r4_submit_review_rejects_independent_and_human_gates_before_mutation(self) -> None:
        """R4: command_submit_review rejects independent human, credential, and deployment gates before mutating task state or resolving blockers."""
        cases = [
            ({"gate_status": "pending_human_signoff"}, "unresolved human gate status"),
            ({"gate_status": "pending_human_approval"}, "unresolved human gate status"),
            ({"task_class": "human_gate"}, "human or non-dispatchable gate"),
            ({"non_dispatchable": True}, "human or non-dispatchable gate"),
            ({"requires_human_approval": True}, "unresolved human approval gate"),
            ({"human_required_roles": ["security_reviewer"]}, "unresolved human approval gate"),
            ({"credentials_gate": True}, "unresolved independent credentials_gate"),
            ({"credential_gate": True}, "unresolved independent credential_gate"),
            ({"deployment_gate": True}, "unresolved independent deployment_gate"),
            ({"production_gate": True}, "unresolved independent production_gate"),
            ({"external_data_gate": True}, "unresolved independent external_data_gate"),
        ]

        for gate_attrs, expected_msg in cases:
            with self.subTest(gate_attrs=gate_attrs):
                task = {
                    "id": "ODP-HG-SUBMIT-001",
                    "status": "in_progress",
                    "owner": "Antigravity2",
                    "reviewer": "Codex2",
                    "branch": "task/ODP-HG-SUBMIT-001",
                    **gate_attrs,
                }
                state = {
                    "tasks": [task],
                    "blockers": [{"id": "BLK-1", "task_id": "ODP-HG-SUBMIT-001", "status": "active"}],
                    "handoffs": [],
                }
                with (
                    mock.patch.object(ai_status, "load_state", return_value=state),
                    mock.patch.object(ai_status, "save_state") as mock_save,
                    mock.patch.object(ai_status, "append_log") as mock_log,
                    mock.patch.object(ai_status, "repository_local_path", return_value=ai_status.ROOT),
                ):
                    os.environ["AI_NAME"] = "Antigravity2"
                    with self.assertRaises(SystemExit) as ctx:
                        ai_status.command_submit_review(state, ["ODP-HG-SUBMIT-001", "100", "ready for review"])
                    self.assertIn(expected_msg, str(ctx.exception))
                    self.assertEqual(task["status"], "in_progress")
                    self.assertEqual(state["blockers"][0]["status"], "active")
                    mock_save.assert_not_called()
                    mock_log.assert_not_called()

        # Bare waiting_for on in_progress without a matching resolved blocker must fail closed.
        bare_task = {
            "id": "ODP-CLEAN-SUBMIT-001",
            "status": "in_progress",
            "waiting_for": "Human/Ops",
            "owner": "Antigravity2",
            "reviewer": "Codex2",
            "branch": "task/ODP-CLEAN-SUBMIT-001",
        }
        bare_state = {
            "tasks": [bare_task],
            "blockers": [],
            "handoffs": [],
        }
        with (
            mock.patch.object(ai_status, "load_state", return_value=bare_state),
            mock.patch.object(ai_status, "repository_local_path", return_value=ai_status.ROOT),
            mock.patch.object(ai_status, "save_state") as mock_save,
            mock.patch.object(ai_status, "append_log") as mock_log,
        ):
            os.environ["AI_NAME"] = "Antigravity2"
            with self.assertRaisesRegex(SystemExit, r"waiting for Human/Ops"):
                ai_status.command_submit_review(bare_state, ["ODP-CLEAN-SUBMIT-001", "100", "ready for review"])
            self.assertEqual(bare_task["status"], "in_progress")
            mock_save.assert_not_called()
            mock_log.assert_not_called()

        # Historical waiting_for on in_progress backed by a resolved blocker record must succeed.
        clean_task = {
            "id": "ODP-CLEAN-SUBMIT-001",
            "status": "in_progress",
            "waiting_for": "Human/Ops",
            "owner": "Antigravity2",
            "reviewer": "Codex2",
            "branch": "task/ODP-CLEAN-SUBMIT-001",
        }
        state = {
            "tasks": [clean_task],
            "blockers": [
                {
                    "task_id": "ODP-CLEAN-SUBMIT-001",
                    "waiting_for": "Human/Ops",
                    "status": "resolved",
                    "resolved_at": "2026-09-13T06:00:00Z",
                }
            ],
            "handoffs": [],
        }
        pr_mock = {
            "number": 100,
            "url": "https://github.com/alfloop-dev/odayplus/pull/100",
            "state": "OPEN",
            "headRefName": "task/ODP-CLEAN-SUBMIT-001",
            "headRefOid": "1111111111111111111111111111111111111111",
            "baseRefName": "dev",
            "commits": [{"oid": "1111111111111111111111111111111111111111"}],
        }
        with (
            mock.patch.object(ai_status, "load_state", return_value=state),
            mock.patch.object(ai_status, "repository_local_path", return_value=ai_status.ROOT),
            mock.patch.object(ai_status, "save_state"),
            mock.patch.object(ai_status, "append_log"),
            mock.patch.object(ai_status, "run_gh_json_command", return_value=pr_mock),
            mock.patch.object(ai_status, "resolve_task_sha", return_value="1111111111111111111111111111111111111111"),
            mock.patch.object(ai_status, "inspect_delivery_identity", side_effect=clean_delivery_scan()),
        ):
            os.environ["AI_NAME"] = "Antigravity2"
            ai_status.command_submit_review(state, ["ODP-CLEAN-SUBMIT-001", "100", "ready for review"])
            self.assertEqual(clean_task["status"], "review")

    def test_r4_task_finalize_shell_gh_transport_failure_and_discovery(self) -> None:
        """R4 executing shell regression: task_finalize.sh fails with nonzero exit on gh transport/auth failure, correctly selects MERGED PR when preceded by CLOSED PR, and fails on CLOSED-only."""
        script_path = Path(__file__).resolve().parents[1] / "delivery_toolchain" / "git" / "task_finalize.sh"

        with tempfile.TemporaryDirectory() as tmpdir:
            repo_root = Path(tmpdir) / "repo"
            repo_root.mkdir()
            subprocess.run(["git", "init", "-b", "dev", str(repo_root)], capture_output=True, check=True)
            subprocess.run(["git", "config", "user.name", "Test Agent"], cwd=repo_root, check=True)
            subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=repo_root, check=True)

            (repo_root / "README.md").write_text("initial")
            subprocess.run(["git", "add", "README.md"], cwd=repo_root, check=True)
            subprocess.run(["git", "commit", "-m", "initial commit"], cwd=repo_root, check=True)

            # Create remote branch structure
            subprocess.run(["git", "remote", "add", "origin", str(repo_root)], cwd=repo_root, check=True)
            subprocess.run(["git", "checkout", "-b", "task/TEST-TASK-001"], cwd=repo_root, check=True)
            (repo_root / "file.txt").write_text("content")
            subprocess.run(["git", "add", "file.txt"], cwd=repo_root, check=True)
            subprocess.run(["git", "commit", "-m", "TEST-TASK-001: test change"], cwd=repo_root, check=True)

            # Merge task branch into dev
            subprocess.run(["git", "checkout", "dev"], cwd=repo_root, check=True)
            subprocess.run(["git", "merge", "--no-ff", "task/TEST-TASK-001", "-m", "Merge PR #102"], cwd=repo_root, check=True)
            subprocess.run(["git", "checkout", "task/TEST-TASK-001"], cwd=repo_root, check=True)

            bin_dir = Path(tmpdir) / "bin"
            bin_dir.mkdir()
            gh_script = bin_dir / "gh"

            status_root = Path(tmpdir) / "status"
            status_root.mkdir()
            (status_root / "ai-status.json").write_text(
                json.dumps({"tasks": [{"id": "TEST-TASK-001"}]}), encoding="utf-8",
            )
            env = {
                **os.environ,
                "PATH": f"{bin_dir}:{os.environ['PATH']}",
                "PANTHEON_STATUS_ROOT": str(status_root),
                "AI_NAME": "Codex",
            }

            # Scenario A: gh returns HTTP 503 / exit code 1
            gh_script.write_text("#!/bin/sh\necho 'HTTP 503: Service Unavailable' >&2\nexit 1\n")
            gh_script.chmod(0o755)

            proc_a = subprocess.run(
                ["bash", str(script_path), "--dry-run", "TEST-TASK-001"],
                cwd=repo_root,
                capture_output=True,
                text=True,
                env=env,
            )
            self.assertEqual(proc_a.returncode, 1)
            self.assertIn("gh pr list failed", proc_a.stderr)
            self.assertNotIn("no PR needed", proc_a.stdout)

            # Scenario B: gh returns CLOSED PR (#101) and MERGED PR (#102)
            gh_script.write_text(
                '#!/bin/sh\n'
                'if [ "$1" = "pr" ] && [ "$2" = "list" ]; then\n'
                '  echo "101"\n  echo "102"\n  exit 0\n'
                'fi\n'
                'if [ "$1" = "pr" ] && [ "$2" = "view" ] && [ "$3" = "101" ]; then\n'
                '  echo "CLOSED"\n  exit 0\n'
                'fi\n'
                'if [ "$1" = "pr" ] && [ "$2" = "view" ] && [ "$3" = "102" ]; then\n'
                '  echo "MERGED"\n  exit 0\n'
                'fi\n'
                'exit 1\n'
            )
            gh_script.chmod(0o755)

            proc_b = subprocess.run(
                ["bash", str(script_path), "--dry-run", "TEST-TASK-001"],
                cwd=repo_root,
                capture_output=True,
                text=True,
                env=env,
            )
            self.assertEqual(proc_b.returncode, 0)
            self.assertIn("PR #102 for task/TEST-TASK-001 is already MERGED", proc_b.stdout)

            # Scenario C: gh returns only CLOSED PR (#101)
            gh_script.write_text(
                '#!/bin/sh\n'
                'if [ "$1" = "pr" ] && [ "$2" = "list" ]; then\n'
                '  echo "101"\n  exit 0\n'
                'fi\n'
                'if [ "$1" = "pr" ] && [ "$2" = "view" ] && [ "$3" = "101" ]; then\n'
                '  echo "CLOSED"\n  exit 0\n'
                'fi\n'
                'exit 1\n'
            )
            gh_script.chmod(0o755)

            proc_c = subprocess.run(
                ["bash", str(script_path), "--dry-run", "TEST-TASK-001"],
                cwd=repo_root,
                capture_output=True,
                text=True,
                env=env,
            )
            self.assertEqual(proc_c.returncode, 1)
            self.assertIn("only CLOSED (unmerged) PRs found", proc_c.stderr)

            # Scenario D: non-dry-run HTTP 401: Requires authentication on pr list
            gh_script.write_text("#!/bin/sh\necho 'HTTP 401: Requires authentication' >&2\nexit 1\n")
            proc_d = subprocess.run(
                ["bash", str(script_path), "TEST-TASK-001"],
                cwd=repo_root,
                capture_output=True,
                text=True,
                env=env,
            )
            self.assertEqual(proc_d.returncode, 1)
            self.assertIn("gh pr list failed", proc_d.stderr)
            self.assertNotIn("no PR needed", proc_d.stdout)

            # Scenario E: non-dry-run missing GH_TOKEN on pr list
            gh_script.write_text(
                "#!/bin/sh\n"
                "echo 'To use GitHub CLI in a GitHub Actions workflow, set the GH_TOKEN environment variable.' >&2\n"
                "exit 1\n"
            )
            proc_e = subprocess.run(
                ["bash", str(script_path), "TEST-TASK-001"],
                cwd=repo_root,
                capture_output=True,
                text=True,
                env=env,
            )
            self.assertEqual(proc_e.returncode, 1)
            self.assertIn("gh pr list failed", proc_e.stderr)
            self.assertNotIn("no PR needed", proc_e.stdout)

            # Scenario F: non-dry-run HTTP 401 on fallback pr view
            gh_script.write_text(
                '#!/bin/sh\n'
                'if [ "$1" = "pr" ] && [ "$2" = "list" ]; then\n'
                '  exit 0\n'
                'fi\n'
                'echo "HTTP 401: Requires authentication" >&2\n'
                'exit 1\n'
            )
            proc_f = subprocess.run(
                ["bash", str(script_path), "TEST-TASK-001"],
                cwd=repo_root,
                capture_output=True,
                text=True,
                env=env,
            )
            self.assertEqual(proc_f.returncode, 1)
            self.assertIn("gh pr view task/TEST-TASK-001 failed", proc_f.stderr)
            self.assertNotIn("no PR needed", proc_f.stdout)

            # Scenario G: non-dry-run confirmed absence (pr list empty, fallback view says 'no pull requests found')
            gh_script.write_text(
                '#!/bin/sh\n'
                'if [ "$1" = "pr" ] && [ "$2" = "list" ]; then\n'
                '  exit 0\n'
                'fi\n'
                'echo "no pull requests found for branch task/TEST-TASK-001" >&2\n'
                'exit 1\n'
            )
            proc_g = subprocess.run(
                ["bash", str(script_path), "TEST-TASK-001"],
                cwd=repo_root,
                capture_output=True,
                text=True,
                env=env,
            )
            self.assertEqual(proc_g.returncode, 0)
            self.assertIn("no PR needed", proc_g.stdout)

    def test_r5_resolve_task_sha_raises_on_timeout(self) -> None:
        """R5 regression: resolve_task_sha raises RuntimeError on git ls-remote timeout."""
        with (
            mock.patch.object(ai_status, "status_runtime_config", return_value={}),
            mock.patch.object(ai_status, "load_state", return_value={"tasks": []}),
            mock.patch("subprocess.run", side_effect=subprocess.TimeoutExpired(cmd="git", timeout=30)),
        ):
            with self.assertRaises(RuntimeError):
                ai_status.resolve_task_sha("REG-002", force_refresh=True)

    def test_r5_resolve_task_sha_raises_on_nonzero_exit(self) -> None:
        """R5 regression: resolve_task_sha raises RuntimeError on git ls-remote nonzero exit."""
        mock_result = mock.Mock()
        mock_result.returncode = 128
        mock_result.stdout = ""
        with (
            mock.patch.object(ai_status, "status_runtime_config", return_value={}),
            mock.patch.object(ai_status, "load_state", return_value={"tasks": []}),
            mock.patch("subprocess.run", return_value=mock_result),
        ):
            with self.assertRaises(RuntimeError):
                ai_status.resolve_task_sha("REG-002", force_refresh=True)

    def test_r5_resolve_task_sha_returns_none_on_confirmed_absence(self) -> None:
        """R5 regression: resolve_task_sha returns None when git ls-remote succeeds but finds no refs."""
        mock_result = mock.Mock()
        mock_result.returncode = 0
        mock_result.stdout = ""
        with (
            mock.patch.object(ai_status, "status_runtime_config", return_value={}),
            mock.patch.object(ai_status, "load_state", return_value={"tasks": []}),
            mock.patch("subprocess.run", return_value=mock_result),
        ):
            result = ai_status.resolve_task_sha("REG-002", force_refresh=True)
            self.assertIsNone(result)

    def test_r5_command_approve_rejects_merged_pr_on_transport_failure(self) -> None:
        """R5 regression: command_approve fails closed when remote lookup fails, even for merged submissions."""
        source_sha = "1111111122222222333333334444444455555555"
        merge_commit = "9999999988888888777777776666666655555555"
        task = self.state["tasks"][0]
        task["status"] = "review"
        task["review_submission"] = {
            "pr_number": 1305,
            "pr_url": "https://github.com/example/repo/pull/1305",
            "branch": "task/REG-002",
            "remote_sha": source_sha,
            "base_branch": "dev",
            "verified_at": "2026-09-13T06:53:45Z",
            "merged_at": "2026-09-13T06:53:45Z",
            "merge_commit": merge_commit,
            "ci_status": "success",
        }
        with (
            mock.patch.dict(os.environ, {"AI_NAME": "Claude"}, clear=False),
            mock.patch.object(
                ai_status, "resolve_task_sha",
                side_effect=RuntimeError("git ls-remote failed with exit code 128")
            ),
            mock.patch.object(ai_status, "task_pr_ci_status", return_value=("MERGED", "success")),
        ):
            with self.assertRaisesRegex(SystemExit, r"unable to resolve the branch HEAD to freeze"):
                ai_status.command_approve(self.state, ["REG-002", "LGTM"])

        # Task must NOT have been approved
        self.assertNotEqual(task["status"], "review_approved")

    def test_reviewer_reopen_creates_handoff_back_to_owner(self) -> None:
        self.state["tasks"][0]["status"] = "review"
        with mock.patch.dict(os.environ, {"AI_NAME": "Claude"}, clear=False):
            ai_status.command_reopen(self.state, ["REG-002", "Please address the requested changes"])

        task = ai_status.get_task(self.state, "REG-002")
        self.assertEqual(task["status"], "in_progress")
        self.assertEqual(task["review_reopen_count"], 1)
        self.assertEqual(task["review_reopen_history"][0]["by"], "Claude")
        self.assertEqual(task["review_reopen_history"][0]["owner"], "Codex")
        pending = [handoff for handoff in self.state["handoffs"] if handoff["status"] != "done"]
        self.assertEqual(len(pending), 1)
        self.assertEqual(pending[0]["from"], "Claude")
        self.assertEqual(pending[0]["to"], "Codex")

    def test_review_reopen_count_is_durable_but_owner_reopen_does_not_increment(self) -> None:
        task = self.state["tasks"][0]
        with mock.patch.dict(os.environ, {"AI_NAME": "Claude"}, clear=False):
            ai_status.command_reopen(self.state, ["REG-002", "First review rejection"])

        task["status"] = "review"
        with mock.patch.dict(os.environ, {"AI_NAME": "Claude"}, clear=False):
            ai_status.command_reopen(self.state, ["REG-002", "Second review rejection"])

        self.assertEqual(task["review_reopen_count"], 2)
        self.assertEqual([item["count"] for item in task["review_reopen_history"]], [1, 2])

        with mock.patch.dict(os.environ, {"AI_NAME": "Codex"}, clear=False):
            ai_status.command_reopen(self.state, ["REG-002", "Owner resumed work"])
        self.assertEqual(task["review_reopen_count"], 2)

    def test_control_plane_recovery_reopen_does_not_increment_churn_count(self) -> None:
        """Control-plane recovery reopens (stale review SHA, lease mismatch, recovery) do not count as churn."""
        task = self.state["tasks"][0]
        # 1. Stale review SHA
        with mock.patch.dict(os.environ, {"AI_NAME": "Claude"}, clear=False):
            ai_status.command_reopen(self.state, ["REG-002", "Stale review SHA detected", "stale_review_sha"])
        self.assertEqual(task["status"], "in_progress")
        self.assertEqual(task["review_reopen_count"], 0)
        self.assertEqual(task["last_reopened_reason"], "stale_review_sha")
        self.assertEqual(task["last_reopen_category"], "control_plane_recovery")
        self.assertFalse(task["review_reopen_history"][0]["is_churn"])
        self.assertEqual(task["review_reopen_history"][0]["reason"], "stale_review_sha")

        # 2. Worktree lease mismatch via --reason flag
        task["status"] = "review"
        with mock.patch.dict(os.environ, {"AI_NAME": "Claude"}, clear=False):
            ai_status.command_reopen(self.state, ["REG-002", "Worktree lease expired", "--reason", "worktree_lease_mismatch"])
        self.assertEqual(task["review_reopen_count"], 0)
        self.assertEqual(task["last_reopened_reason"], "worktree_lease_mismatch")
        self.assertFalse(task["review_reopen_history"][1]["is_churn"])

        # 3. Control plane recovery via --reason=... flag
        task["status"] = "review"
        with mock.patch.dict(os.environ, {"AI_NAME": "Claude"}, clear=False):
            ai_status.command_reopen(self.state, ["REG-002", "CI recovery requeue", "--reason=control_plane_recovery"])
        self.assertEqual(task["review_reopen_count"], 0)
        self.assertEqual(task["last_reopened_reason"], "control_plane_recovery")
        self.assertFalse(task["review_reopen_history"][2]["is_churn"])

    def test_mixed_reopens_track_substantive_churn_count_separately(self) -> None:
        """Mixed sequence of substantive rejections and control-plane recoveries."""
        task = self.state["tasks"][0]
        # First substantive rejection
        with mock.patch.dict(os.environ, {"AI_NAME": "Claude"}, clear=False):
            ai_status.command_reopen(self.state, ["REG-002", "Defect in domain scoring logic", "review_finding"])
        self.assertEqual(task["review_reopen_count"], 1)
        self.assertTrue(task["review_reopen_history"][0]["is_churn"])

        # Two control-plane recoveries
        task["status"] = "review"
        with mock.patch.dict(os.environ, {"AI_NAME": "Claude"}, clear=False):
            ai_status.command_reopen(self.state, ["REG-002", "Stale review SHA on dev", "stale_review_sha"])
        self.assertEqual(task["review_reopen_count"], 1)

        task["status"] = "review"
        with mock.patch.dict(os.environ, {"AI_NAME": "Claude"}, clear=False):
            ai_status.command_reopen(self.state, ["REG-002", "Worktree lease conflict", "worktree_lease_mismatch"])
        self.assertEqual(task["review_reopen_count"], 1)

        # Second substantive rejection
        task["status"] = "review"
        with mock.patch.dict(os.environ, {"AI_NAME": "Claude"}, clear=False):
            ai_status.command_reopen(self.state, ["REG-002", "Missing unit tests for edge case", "review_finding"])
        self.assertEqual(task["review_reopen_count"], 2)
        self.assertEqual([h["count"] for h in task["review_reopen_history"]], [1, 1, 1, 2])
        self.assertEqual([h["is_churn"] for h in task["review_reopen_history"]], [True, False, False, True])

    def test_substantive_reasons_containing_lease_substring_are_not_misclassified(self) -> None:
        """Reasons containing 'lease' as a substring (e.g. please_fix_scoring, release_gate_failure) must be substantive."""
        task = self.state["tasks"][0]
        # 1. please_fix_scoring
        with mock.patch.dict(os.environ, {"AI_NAME": "Claude"}, clear=False):
            ai_status.command_reopen(self.state, ["REG-002", "Please fix the scoring logic", "please_fix_scoring"])
        self.assertEqual(task["status"], "in_progress")
        self.assertEqual(task["review_reopen_count"], 1)
        self.assertEqual(task["last_reopened_reason"], "please_fix_scoring")
        self.assertEqual(task["last_reopen_category"], "substantive_review")
        self.assertTrue(task["review_reopen_history"][0]["is_churn"])
        self.assertEqual(task["review_reopen_history"][0]["reason"], "please_fix_scoring")

        # 2. release_gate_failure
        task["status"] = "review"
        with mock.patch.dict(os.environ, {"AI_NAME": "Claude"}, clear=False):
            ai_status.command_reopen(self.state, ["REG-002", "Release gate check failed on branch", "release_gate_failure"])
        self.assertEqual(task["review_reopen_count"], 2)
        self.assertEqual(task["last_reopened_reason"], "release_gate_failure")
        self.assertEqual(task["last_reopen_category"], "substantive_review")
        self.assertTrue(task["review_reopen_history"][1]["is_churn"])
        self.assertEqual(task["review_reopen_history"][1]["reason"], "release_gate_failure")

    def test_restore_approved_refuses_when_reviewer_reopened(self) -> None:
        """B23: restore_approved must refuse when the downgrade was a reviewer rejection."""
        self.state["tasks"][0]["status"] = "review"
        with mock.patch.dict(os.environ, {"AI_NAME": "Claude"}, clear=False), \
             mock.patch.object(ai_status, "resolve_task_sha", return_value="1111111122222222333333334444444455555555"), \
             mock.patch.object(ai_status, "task_pr_ci_status", return_value=("OPEN", "success")):
            ai_status.command_approve(self.state, ["REG-002", "Approve first"])

        task = ai_status.get_task(self.state, "REG-002")
        self.assertEqual(task["status"], "review_approved")
        self.assertEqual(task["last_approved_head"], "1111111122222222333333334444444455555555")

        with mock.patch.dict(os.environ, {"AI_NAME": "Claude"}, clear=False):
            ai_status.command_reopen(self.state, ["REG-002", "Please address changes"])

        self.assertEqual(task["status"], "in_progress")
        self.assertEqual(task["last_approved_head"], "1111111122222222333333334444444455555555")

        task["review_notes_zh"] = ["prior note"]
        with mock.patch.dict(os.environ, {"AI_NAME": "Codex"}, clear=False), \
             mock.patch.object(ai_status, "resolve_task_sha", return_value="1111111122222222333333334444444455555555"):
            with self.assertRaises(SystemExit) as cm:
                ai_status.command_restore_approved(self.state, ["REG-002", "Attempt restore"])
            self.assertIn("reopened by the reviewer", str(cm.exception))

    def test_restore_approved_head_emits_status_check(self) -> None:
        """N3: restore_approved_head must trigger status check emission."""
        state_before = {
            "tasks": [{"id": "REG-002", "status": "review_approved", "owner": "Codex", "reviewer": "Claude"}]
        }
        state_after = {
            "tasks": [{"id": "REG-002", "status": "review_approved", "approved_head": "1111111122222222333333334444444455555555", "owner": "Codex", "reviewer": "Claude"}]
        }
        with mock.patch.object(ai_status, "emit_task_review_status_check") as mock_emit:
            ai_status.emit_status_checks_for_changed_tasks(
                state_before, state_after, "restore_approved_head", ["REG-002", "1111111122222222333333334444444455555555", "restore"]
            )
            mock_emit.assert_called_once()

    def test_normalize_handoffs_adds_finalize_handoff_for_approved_task(self) -> None:
        self.state["tasks"][0]["status"] = "review_approved"
        self.state["handoffs"] = []

        ai_status.normalize_handoffs(self.state)

        pending = [handoff for handoff in self.state["handoffs"] if handoff["status"] != "done"]
        self.assertEqual(len(pending), 1)
        self.assertEqual(pending[0]["to"], "Codex")
        self.assertEqual(pending[0]["from"], "Claude")

    def test_normalize_handoffs_preserves_pending_non_worker_handoffs(self) -> None:
        # 1. review_approved preserves both Orchestrator handoff and owner finalize handoff, closes stale reviewer handoff.
        self.state["tasks"][0]["status"] = "review_approved"
        self.state["handoffs"] = [
            {"task_id": "REG-002", "from": "Codex", "to": "Claude", "status": "pending", "message": "stale review"},
            {"task_id": "REG-002", "from": "Claude", "to": "Codex", "status": "pending", "message": "owner finalize"},
            {"task_id": "REG-002", "from": "Codex", "to": "Orchestrator", "status": "pending", "message": "decision wait"},
        ]
        ai_status.normalize_handoffs(self.state)
        self.assertEqual(
            [(h["to"], h["status"]) for h in self.state["handoffs"]],
            [("Claude", "done"), ("Codex", "pending"), ("Orchestrator", "pending")],
        )

        # 2. review_approved with missing owner handoff adds it while keeping pending Orchestrator handoff.
        self.state["handoffs"] = [
            {"task_id": "REG-002", "from": "Codex", "to": "Orchestrator", "status": "pending", "message": "decision wait"},
        ]
        ai_status.normalize_handoffs(self.state)
        self.assertEqual(
            [(h["to"], h["status"]) for h in self.state["handoffs"]],
            [("Orchestrator", "pending"), ("Codex", "pending")],
        )

        # 3. blocked keeps pending Orchestrator handoff and closes stale worker handoff.
        self.state["tasks"][0]["status"] = "blocked"
        self.state["tasks"][0]["waiting_for"] = "Orchestrator"
        self.state["handoffs"] = [
            {"task_id": "REG-002", "from": "Codex", "to": "Claude", "status": "pending", "message": "stale review"},
            {"task_id": "REG-002", "from": "Codex", "to": "Orchestrator", "status": "pending", "message": "decision wait"},
        ]
        ai_status.normalize_handoffs(self.state)
        self.assertEqual(
            [(h["to"], h["status"]) for h in self.state["handoffs"]],
            [("Claude", "done"), ("Orchestrator", "pending")],
        )

        # 4. done closes all handoffs including non-worker handoffs.
        self.state["tasks"][0]["status"] = "done"
        ai_status.normalize_handoffs(self.state)
        self.assertTrue(all(h["status"] == "done" for h in self.state["handoffs"]))

    def test_supersede_closes_legacy_blocker_and_resolves_blocker_entries(self) -> None:
        self.state["tasks"][0]["status"] = "blocked"
        self.state["tasks"][0]["waiting_for"] = "Gemini"
        self.state["blockers"] = [
            {
                "task_id": "REG-002",
                "owner": "Codex",
                "waiting_for": "Gemini",
                "message": "Legacy lane replaced by newer execution slice",
                "status": "open",
                "created_at": "2026-04-06T15:05:00Z",
            }
        ]

        with (
            mock.patch.dict(os.environ, {"AI_NAME": "Codex"}, clear=False),
            mock.patch.object(ai_status, "archive_task_snapshot", return_value={"task_id": "REG-002"}) as archive_task_snapshot,
        ):
            ai_status.command_supersede(self.state, ["REG-002", "Superseded by REG-010 after accepted consensus.", "REG-010"])

        self.assertIsNone(ai_status.get_task(self.state, "REG-002"))
        self.assertEqual(self.state["blockers"], [])
        archive_task = archive_task_snapshot.call_args.args[0]
        self.assertEqual(archive_task["status"], "done")
        self.assertEqual(archive_task["terminal_outcome"], "superseded")
        self.assertEqual(archive_task["superseded_by"], "REG-010")
        self.assertNotIn("waiting_for", archive_task)


class SourceAuthorReviewIndependenceTests(unittest.TestCase):
    """Real synthetic Git: Codex writes, Claude only merges a base and finalizes.

    Claude is the genuine owner and submitter; Codex is the source author. The
    reviewer has to be independent of both, so Codex is refused before any
    write and Codex2 -- a registered account in a different pool -- passes with
    every original gate still in force.
    """

    TASK_ID = "SRC-001"
    BRANCH = "task/SRC-001"

    def git(self, *args: str) -> str:
        return subprocess.run(
            ["git", *args], cwd=self.repo, check=True, capture_output=True, text=True
        ).stdout.strip()

    def commit(self, name: str, subject: str, agent: str, *, extra: str = "") -> str:
        (self.repo / name).write_text(subject + "\n", encoding="utf-8")
        self.git("add", name)
        self.git(
            "commit", "-q", "-m",
            f"{subject}\n\nLLM-Agent: {agent}\nTask-ID: {self.TASK_ID}\nReviewer: Codex2\n{extra}",
        )
        return self.git("rev-parse", "HEAD")

    def setUp(self) -> None:
        self.write_source_range("Codex")

    def write_source_range(
        self,
        author: str,
        *,
        repo_dir: Path | None = None,
        origin_url: str | None = None,
    ) -> None:
        """A fresh repository and task record whose source commit `author` signed."""
        if repo_dir is None:
            self.repo = Path(tempfile.mkdtemp(prefix="test-source-author-"))
            self.addCleanup(shutil.rmtree, self.repo, ignore_errors=True)
        else:
            self.repo = Path(repo_dir)
            self.repo.mkdir(parents=True, exist_ok=True)
        self.git("init", "-q", "-b", "dev")
        self.git("config", "user.email", "worker@pantheon.local")
        self.git("config", "user.name", "Worker")
        if origin_url is not None:
            self.git("remote", "add", "origin", origin_url)
        (self.repo / "base.txt").write_text("base\n", encoding="utf-8")
        self.git("add", "base.txt")
        self.git("commit", "-q", "-m", "bootstrap")
        self.git("checkout", "-q", "-b", self.BRANCH)
        self.codex_commit = self.commit("feature.txt", f"{self.TASK_ID}: add feature", author)
        # dev advances; the finalizer only merges it back into the branch.
        self.git("checkout", "-q", "dev")
        (self.repo / "other.txt").write_text("other\n", encoding="utf-8")
        self.git("add", "other.txt")
        self.git("commit", "-q", "-m", "OTHER-001: unrelated dev work")
        self.git("checkout", "-q", self.BRANCH)
        self.git(
            "merge", "--no-ff", "-q", "-m",
            f"Merge dev into {self.BRANCH}\n\nLLM-Agent: Claude\nTask-ID: {self.TASK_ID}\nReviewer: Codex2\n",
            "dev",
        )
        self.head = self.git("rev-parse", "HEAD")
        self.git("update-ref", "refs/remotes/origin/dev", "dev")
        self.state: dict[str, Any] = {
            "tasks": [
                {
                    "id": self.TASK_ID,
                    "title": "Source-authored by Codex, finalized by Claude",
                    "owner": "Claude",
                    "reviewer": "Codex",
                    "status": "in_progress",
                    "branch": self.BRANCH,
                    "depends_on": [],
                    "artifacts": [],
                    "acceptance": [],
                    "next": "Finalize",
                    "last_update": "2026-10-21T00:00:00Z",
                }
            ],
            "handoffs": [],
            "blockers": [],
            "agents": [],
            "workload": {},
            "workload_summary": {},
        }
        self.task = self.state["tasks"][0]

    def pr(self, head: str | None = None) -> dict[str, Any]:
        return {
            "number": 4242,
            "state": "OPEN",
            "url": "https://github.com/example/repo/pull/4242",
            "headRefName": self.BRANCH,
            "headRefOid": head or self.head,
            "baseRefName": "dev",
            "isDraft": False,
        }

    def repo_patches(
        self, *, actor: str, head: str | None = None, ci: str = "success", pr: dict[str, Any] | None = None
    ) -> list[Any]:
        head = head or self.head
        return [
            mock.patch.dict(os.environ, {"AI_NAME": actor}, clear=False),
            # The real Git reader, run against this synthetic checkout by the
            # same rule every dispatch path uses.
            mock.patch.object(dispatch_policy, "immutable_review_source_authors", READ_SOURCE_AUTHORS_FROM_GIT),
            mock.patch.object(dispatch_policy, "repository_local_path", return_value=self.repo),
            mock.patch.object(ai_status, "status_runtime_config", return_value={}),
            mock.patch.object(ai_status, "task_repository_id", return_value="pantheon"),
            mock.patch.object(ai_status, "repository_local_path", return_value=self.repo),
            mock.patch.object(ai_status, "delivery_merge_target_branch", return_value="dev"),
            mock.patch.object(ai_status, "run_gh_json_command", return_value=pr or self.pr(head)),
            mock.patch.object(ai_status, "resolve_task_sha", return_value=head),
            mock.patch.object(ai_status, "task_pr_ci_status", return_value=("OPEN", ci)),
            mock.patch.object(ai_status, "task_pr_head_and_merge_commit", return_value=(head, None)),
        ]

    def run_as(self, actor: str, command: Any, args: list[str], **kwargs: Any) -> None:
        patches = self.repo_patches(actor=actor, **kwargs)
        for patch in patches:
            patch.start()
        try:
            command(self.state, args)
        finally:
            for patch in reversed(patches):
                patch.stop()

    def submit(self) -> dict[str, Any]:
        self.run_as("Claude", ai_status.command_submit_review, [self.TASK_ID, "4242", "Ready for review"])
        return self.task["review_submission"]

    def assert_refused_without_mutation(
        self, actor: str, command: Any, args: list[str], pattern: str, **kwargs: Any
    ) -> None:
        before = json.loads(json.dumps(self.state))
        with self.assertRaisesRegex(SystemExit, pattern):
            self.run_as(actor, command, args, **kwargs)
        self.assertEqual(self.state, before)

    def test_submission_records_source_authors_apart_from_the_finalizer(self) -> None:
        submission = self.submit()

        self.assertEqual(self.task["status"], "review")
        self.assertEqual(self.task["owner"], "Claude")
        self.assertEqual(submission["submitted_by"], "Claude")
        self.assertEqual(submission["source_authors"], ["Codex"])
        self.assertEqual(submission["source_head"], self.head)
        self.assertEqual(submission["source_base"], self.git("rev-parse", "dev"))

    def test_same_source_reviewer_is_refused_and_an_independent_one_approves(self) -> None:
        self.submit()
        # Owner and reviewer are separate accounts, so only the source rule can
        # see that Codex would be reviewing its own commit.
        self.assertIsNone(ai_status.review_independence_block_reason("Claude", "Codex"))
        self.assert_refused_without_mutation(
            "Codex", ai_status.command_approve, [self.TASK_ID, "LGTM"], r"reviewer Codex is itself a source author"
        )

        self.task["reviewer"] = "Codex2"
        # Every original gate still applies to the independent reviewer.
        with self.assertRaisesRegex(SystemExit, r"required CI status is 'pending'"):
            self.run_as("Codex2", ai_status.command_approve, [self.TASK_ID, "LGTM"], ci="pending")
        self.assertEqual(self.task["status"], "review")
        newer = self.commit("later.txt", f"{self.TASK_ID}: later change", "Claude")
        with self.assertRaisesRegex(SystemExit, r"does not match current remote task head"):
            self.run_as("Codex2", ai_status.command_approve, [self.TASK_ID, "LGTM"], head=newer)
        self.assertEqual(self.task["status"], "review")

        self.run_as("Codex2", ai_status.command_approve, [self.TASK_ID, "Independent review passed"])
        self.assertEqual(self.task["status"], "review_approved")
        self.assertEqual(self.task["approved_head"], self.head)
        self.assertEqual(self.task["owner"], "Claude")

    def test_an_author_named_by_one_agent_id_and_another_display_name_is_refused(self) -> None:
        """`Codex` as agent `codex`'s id and agent `writer`'s display name is two actors.

        The range, head, base and remote are genuine, and Claude finalized it.
        In this fleet `writer` shares Codex2's pool, so resolving the author by
        id alone would let Codex2 approve work that may be its own pool's.
        """
        self.submit()
        self.task["reviewer"] = "Codex2"
        collision = json.loads(json.dumps(ai_status.merged_orchestrator_config()))
        agents = collision["agents"]
        agents["codex"]["display_name"] = "Primary"
        agents["writer"] = dict(agents["codex2"], display_name="Codex")
        with mock.patch.object(ai_status, "merged_orchestrator_config", return_value=collision):
            self.assert_refused_without_mutation(
                "Codex2", ai_status.command_approve, [self.TASK_ID, "LGTM"],
                r"source author 'Codex' is not a registered agent",
            )
            self.task["status"] = "in_progress"
            self.task.pop("review_submission")
            self.assert_refused_without_mutation(
                "Claude", ai_status.command_submit_review, [self.TASK_ID, "4242", "Ready"],
                r"source author 'Codex' is not a registered agent",
            )

        # Without the collision, the same genuine range is independently reviewable.
        self.submit()
        self.run_as("Codex2", ai_status.command_approve, [self.TASK_ID, "Independent review passed"])
        self.assertEqual(self.task["status"], "review_approved")
        self.assertEqual(self.task["owner"], "Claude")

    def test_forged_source_record_does_not_override_git(self) -> None:
        self.submit()
        submission = self.task["review_submission"]
        submission["source_authors"] = ["Claude"]
        self.assert_refused_without_mutation(
            "Codex", ai_status.command_approve, [self.TASK_ID, "LGTM"], r"not the immutable Git authors"
        )

        # Moving the base up to the author's own commit would hide it from the
        # rescan; that base is not in the integration history.
        submission["source_authors"] = ["Codex"]
        submission["source_base"] = self.codex_commit
        self.assert_refused_without_mutation(
            "Codex", ai_status.command_approve, [self.TASK_ID, "LGTM"], r"is not in origin/dev history"
        )

        # A record whose provenance was bound to a different head is stale.
        submission["source_base"] = self.git("rev-parse", "dev")
        submission["source_head"] = self.codex_commit
        self.task["reviewer"] = "Codex2"
        self.assert_refused_without_mutation(
            "Codex2", ai_status.command_approve, [self.TASK_ID, "LGTM"], r"not bound to the submitted head"
        )
        for field in ("source_head", "source_base", "source_authors"):
            submission.pop(field, None)
        self.assert_refused_without_mutation(
            "Codex2", ai_status.command_approve, [self.TASK_ID, "LGTM"], r"source authors"
        )

    def test_a_sha_named_ref_cannot_move_the_recorded_base_before_approval(self) -> None:
        """On a cold cache, the recorded base is the commit it names.

        Claude adds a finalizer commit `D` on top of the merged head `M`, and a
        ref spelled `origin/<base>` is pointed at `M`. Read through that ref,
        the range would be `M..D`, Claude its only author, and a record that
        drops Codex would match it. Nothing about the base, head, remote or
        finalizer is changed, and no earlier scan has answered for the range.
        """
        finalizer_head = self.commit("final.txt", f"{self.TASK_ID}: finalizer change", "Claude")
        self.run_as("Claude", ai_status.command_submit_review, [self.TASK_ID, "4242", "Ready"], head=finalizer_head)
        submission = self.task["review_submission"]
        self.assertEqual(submission["source_authors"], ["Codex", "Claude"])
        base = submission["source_base"]
        self.git("update-ref", f"refs/remotes/origin/{base}", self.head)
        self.assertEqual(self.git("rev-parse", f"origin/{base}"), self.head)

        with mock.patch.dict(dispatch_policy._IMMUTABLE_SOURCE_AUTHORS, clear=True):
            submission["source_authors"] = ["Claude"]
            before = json.loads(json.dumps(self.state))
            with self.assertRaisesRegex(SystemExit, r"not the immutable Git authors \['Codex', 'Claude'\]"):
                self.run_as("Codex", ai_status.command_approve, [self.TASK_ID, "LGTM"], head=finalizer_head)
            self.assertEqual(self.state, before)
            self.assertNotIn(("Claude",), dispatch_policy._IMMUTABLE_SOURCE_AUTHORS.values())

        with mock.patch.dict(dispatch_policy._IMMUTABLE_SOURCE_AUTHORS, clear=True):
            submission["source_authors"] = ["Codex", "Claude"]
            before = json.loads(json.dumps(self.state))
            with self.assertRaisesRegex(SystemExit, r"reviewer Codex is itself a source author"):
                self.run_as("Codex", ai_status.command_approve, [self.TASK_ID, "LGTM"], head=finalizer_head)
            self.assertEqual(self.state, before)
            self.task["reviewer"] = "Codex2"
            self.run_as("Codex2", ai_status.command_approve, [self.TASK_ID, "Independent review"], head=finalizer_head)
        self.assertEqual(self.task["status"], "review_approved")
        self.assertEqual(self.task["approved_head"], finalizer_head)
        self.assertEqual(self.task["owner"], "Claude")

    def test_unknown_or_conflicting_source_author_is_refused_at_submission(self) -> None:
        root_head = self.commit("root.txt", f"{self.TASK_ID}: root change", "Codex-Root")
        before = json.loads(json.dumps(self.state))
        with self.assertRaisesRegex(SystemExit, r"'Codex-Root' is not a registered agent"):
            self.run_as("Claude", ai_status.command_submit_review, [self.TASK_ID, "4242", "Ready"], head=root_head)
        self.assertEqual(self.state, before)

        self.git("reset", "-q", "--hard", self.head)
        two_authors = self.commit("two.txt", f"{self.TASK_ID}: two authors", "Codex", extra="LLM-Agent: Claude\n")
        with self.assertRaisesRegex(SystemExit, r"conflicting 'LLM-Agent:' trailers"):
            self.run_as("Claude", ai_status.command_submit_review, [self.TASK_ID, "4242", "Ready"], head=two_authors)
        self.assertEqual(self.state, before)

    def test_human_gate_on_a_submitted_task_is_refused_by_approve(self) -> None:
        self.submit()
        self.task["reviewer"] = "Codex2"
        self.task["gate_status"] = "pending_human_review"
        self.assert_refused_without_mutation(
            "Codex2", ai_status.command_approve, [self.TASK_ID, "LGTM"], r"unresolved human gate status"
        )

    def test_restoring_an_approval_applies_the_same_source_rule(self) -> None:
        self.submit()
        # An approval recorded before the rule existed, by the source author.
        self.task.update(
            {
                "status": "review_approved",
                "last_approved_head": self.head,
                "review_notes_zh": ["舊核准"],
            }
        )
        self.assert_refused_without_mutation(
            "Codex",
            ai_status.command_restore_approved_head,
            [self.TASK_ID, self.head, "attest"],
            r"reviewer Codex is itself a source author",
        )
        self.task["status"] = "in_progress"
        # The old build recorded no signer, so the approval cannot be judged.
        self.assert_refused_without_mutation(
            "Claude", ai_status.command_restore_approved, [self.TASK_ID, "restore"],
            r"does not record which reviewer signed it",
        )
        self.task["last_approved_by"] = "Codex"
        self.assert_refused_without_mutation(
            "Claude", ai_status.command_restore_approved, [self.TASK_ID, "restore"], r"reviewer Codex is itself a source author"
        )

        # Assigning an independent reviewer since does not sign that approval:
        # Codex2 never read the head, and the signature is still Codex's.
        self.task["reviewer"] = "Codex2"
        self.assert_refused_without_mutation(
            "Claude", ai_status.command_restore_approved, [self.TASK_ID, "restore"],
            r"reviewer Codex is itself a source author",
        )
        self.task.pop("last_approved_by")
        self.assert_refused_without_mutation(
            "Claude", ai_status.command_restore_approved, [self.TASK_ID, "restore"],
            r"does not record which reviewer signed it",
        )

    def test_restoring_an_independent_approval_after_a_spurious_reopen(self) -> None:
        """The same-signer positive: Codex2 approves, the owner reopens, it is restored."""
        self.submit()
        self.task["reviewer"] = "Codex2"
        self.run_as("Codex2", ai_status.command_approve, [self.TASK_ID, "Independent review passed"])
        self.assertEqual(self.task["last_approved_by"], "Codex2")
        self.run_as("Claude", ai_status.command_reopen, [self.TASK_ID, "spurious downgrade"])
        self.assertEqual(self.task["status"], "in_progress")
        self.assertNotIn("approved_head", self.task)
        self.task["review_notes_zh"] = ["獨立核准"]

        self.run_as("Claude", ai_status.command_restore_approved, [self.TASK_ID, "restore"])
        self.assertEqual(self.task["status"], "review_approved")
        self.assertEqual(self.task["approved_head"], self.head)
        self.assertEqual(self.task["last_approved_by"], "Codex2")
        self.assertEqual(self.task["owner"], "Claude")

    HISTORICAL_LABELS = ("Codex foreground", "Codex-foreground")

    def historical_alias_environment(self, *changes: Any) -> Any:
        """Select an owned runtime config through the normal loader for one block.

        It is the tracked example plus the confirmed labels on agent `codex`,
        plus Codex3 as another logical lane over the same account. `changes`
        then alter the catalog, so what the rule reads is exactly what
        `common.load_config` accepted, not a dictionary built for this test.
        """
        payload = json.loads(_TEST_CONFIG.read_text(encoding="utf-8"))
        agents = payload["agents"]
        agents["codex"]["source_aliases"] = list(self.HISTORICAL_LABELS)
        agents["codex3"] = dict(agents["codex2"], display_name="Codex3", account_pool="codex_bjoe")
        for change in changes:
            change(agents)
        root = Path(tempfile.mkdtemp(prefix="test-source-alias-config-"))
        self.addCleanup(shutil.rmtree, root, ignore_errors=True)
        runtime = root / "supervisor-runtime.json"
        runtime.write_text(json.dumps(payload), encoding="utf-8")
        ai_status._MERGED_CONFIG_CACHE.clear()
        self.addCleanup(ai_status._MERGED_CONFIG_CACHE.clear)
        return mock.patch.dict(
            os.environ, {"ORCH_CONFIG_PATH": "", "PANTHEON_CONFIG_PATH": str(runtime)}, clear=False
        )

    def test_a_historical_alias_range_is_submitted_raw_and_judged_by_its_account(self) -> None:
        for label in self.HISTORICAL_LABELS:
            with self.subTest(label=label), self.historical_alias_environment():
                self.write_source_range(label)
                self.assertEqual(
                    ai_status.merged_orchestrator_config()["agents"]["codex"]["source_aliases"],
                    list(self.HISTORICAL_LABELS),
                )
                # Declared or not, the label is not somebody who can act.
                self.assert_refused_without_mutation(
                    label, ai_status.command_submit_review, [self.TASK_ID, "4242", "Ready"], r"(Invalid|Unknown) AI_NAME"
                )

                submission = self.submit()
                self.assertEqual(self.task["status"], "review")
                self.assertEqual(self.task["owner"], "Claude")
                self.assertEqual(submission["submitted_by"], "Claude")
                self.assertEqual(submission["source_authors"], [label])
                self.assertEqual(submission["source_head"], self.head)
                self.assertIn(f"LLM-Agent: {label}\n", self.git("show", "-s", "--format=%B", self.codex_commit) + "\n")

                # Same logical agent, then another lane over its account.
                self.assert_refused_without_mutation(
                    "Codex", ai_status.command_approve, [self.TASK_ID, "LGTM"], r"reviewer Codex is itself a source author"
                )
                self.task["reviewer"] = "Codex3"
                self.assert_refused_without_mutation(
                    "Codex3", ai_status.command_approve, [self.TASK_ID, "LGTM"], r"shares account pool codex_bjoe"
                )
                self.task["reviewer"] = label
                self.assert_refused_without_mutation(
                    label, ai_status.command_approve, [self.TASK_ID, "LGTM"], r"(Invalid|Unknown) AI_NAME"
                )

                self.task["reviewer"] = "Codex2"
                # Every original gate still applies to the independent reviewer.
                self.assert_refused_without_mutation(
                    "Codex2", ai_status.command_approve, [self.TASK_ID, "LGTM"], r"required CI status is 'pending'", ci="pending"
                )
                self.assert_refused_without_mutation(
                    "Codex2", ai_status.command_approve, [self.TASK_ID, "LGTM"], r"does not match current remote task head",
                    head="d" * 40,
                )
                self.task["gate_status"] = "pending_human_review"
                self.assert_refused_without_mutation(
                    "Codex2", ai_status.command_approve, [self.TASK_ID, "LGTM"], r"unresolved human gate status"
                )
                self.task.pop("gate_status")

                self.run_as("Codex2", ai_status.command_approve, [self.TASK_ID, "Independent review passed"])
                self.assertEqual(self.task["status"], "review_approved")
                self.assertEqual(self.task["approved_head"], self.head)
                self.assertEqual(self.task["last_approved_by"], "Codex2")
                self.assertEqual(self.task["owner"], "Claude")
                self.assertEqual(self.task["review_submission"]["source_authors"], [label])

    def test_a_historical_alias_range_is_restored_only_on_an_independent_signature(self) -> None:
        for label in self.HISTORICAL_LABELS:
            with self.subTest(label=label), self.historical_alias_environment():
                self.write_source_range(label)
                self.submit()
                self.task.update(
                    {
                        "status": "review_approved",
                        "last_approved_head": self.head,
                        "review_notes_zh": ["舊核准"],
                    }
                )
                self.assert_refused_without_mutation(
                    "Codex",
                    ai_status.command_restore_approved_head,
                    [self.TASK_ID, self.head, "attest"],
                    r"reviewer Codex is itself a source author",
                )
                self.task["status"] = "in_progress"
                self.assert_refused_without_mutation(
                    "Claude", ai_status.command_restore_approved, [self.TASK_ID, "restore"],
                    r"does not record which reviewer signed it",
                )
                # Neither the account nor the literal label it signed under is
                # independent, and assigning Codex2 since signs nothing.
                self.task["reviewer"] = "Codex2"
                for signer in ("Codex", label):
                    self.task["last_approved_by"] = signer
                    self.assert_refused_without_mutation(
                        "Claude", ai_status.command_restore_approved, [self.TASK_ID, "restore"],
                        r"is itself a source author",
                    )
                self.task["last_approved_by"] = "Codex3"
                self.assert_refused_without_mutation(
                    "Claude", ai_status.command_restore_approved, [self.TASK_ID, "restore"],
                    r"shares account pool codex_bjoe",
                )

                self.task.pop("last_approved_by")
                self.task["status"] = "review"
                self.run_as("Codex2", ai_status.command_approve, [self.TASK_ID, "Independent review passed"])
                self.run_as("Claude", ai_status.command_reopen, [self.TASK_ID, "spurious downgrade"])
                self.task["review_notes_zh"] = ["獨立核准"]
                self.run_as("Claude", ai_status.command_restore_approved, [self.TASK_ID, "restore"])
                self.assertEqual(self.task["status"], "review_approved")
                self.assertEqual(self.task["approved_head"], self.head)
                self.assertEqual(self.task["last_approved_by"], "Codex2")

    def test_an_unresolvable_alias_catalog_refuses_submission_and_approval(self) -> None:
        def undeclared(agents: dict[str, Any]) -> None:
            del agents["codex"]["source_aliases"]

        def overlap(agents: dict[str, Any]) -> None:
            agents["codex2"]["source_aliases"] = list(self.HISTORICAL_LABELS)

        def display_name_collision(agents: dict[str, Any]) -> None:
            for index, label in enumerate(self.HISTORICAL_LABELS):
                agents[f"writer{index}"] = dict(agents["codex2"], display_name=label)

        def slot_only(agents: dict[str, Any]) -> None:
            del agents["codex"]["source_aliases"]
            agents["codex_lupin_slot_1"]["source_aliases"] = list(self.HISTORICAL_LABELS)

        for label in self.HISTORICAL_LABELS:
            for change in (undeclared, overlap, display_name_collision, slot_only):
                pattern = rf"source author '{label}' is not a registered agent"
                with self.subTest(label=label, catalog=change.__name__):
                    self.write_source_range(label)
                    with self.historical_alias_environment(change):
                        self.assert_refused_without_mutation(
                            "Claude", ai_status.command_submit_review, [self.TASK_ID, "4242", "Ready"], pattern
                        )
                    # Submitted under a sound catalog, then asked again after it changed.
                    with self.historical_alias_environment():
                        self.submit()
                    self.task["reviewer"] = "Codex2"
                    with self.historical_alias_environment(change):
                        self.assert_refused_without_mutation(
                            "Codex2", ai_status.command_approve, [self.TASK_ID, "LGTM"], pattern
                        )

    def assign_as(self, actor: str, metadata: dict[str, Any]) -> None:
        with mock.patch.dict(os.environ, {"TASK_METADATA_JSON": json.dumps(metadata)}, clear=False):
            self.run_as(actor, ai_status.command_assign, [self.TASK_ID, "Claude", "Codex2"])

    def test_assignment_records_literal_protected_paths_and_never_narrows_them(self) -> None:
        self.assign_as("Claude", {"protected_paths": ["guarded/zone/", "guarded/zone"]})
        self.assertEqual(self.task["protected_paths"], ["guarded/zone"])
        # An unrelated reassignment keeps the recorded protection.
        self.assign_as("Claude", {"priority": "P1"})
        self.assertEqual(self.task["protected_paths"], ["guarded/zone"])
        # Widening is allowed: it only denies more.
        self.assign_as("Claude", {"protected_paths": ["guarded"]})
        self.assertEqual(self.task["protected_paths"], ["guarded"])
        for metadata, pattern in (
            ({"protected_paths": []}, r"may not be removed or narrowed"),
            ({"protected_paths": None}, r"may not be removed or narrowed"),
            ({"protected_paths": ["guarded/zone"]}, r"may not be removed or narrowed"),
            ({"protected_paths": ["other"]}, r"may not be removed or narrowed"),
            ({"protected_paths": "guarded"}, r"list of literal repo-relative paths"),
            ({"protected_paths": ["guarded", "/abs"]}, r"not a literal repo-relative path"),
            ({"protected_paths": ["guarded", "a/*"]}, r"not a literal repo-relative path"),
        ):
            with (
                self.subTest(metadata=metadata),
                mock.patch.dict(os.environ, {"TASK_METADATA_JSON": json.dumps(metadata)}, clear=False),
            ):
                self.assert_refused_without_mutation(
                    "Claude", ai_status.command_assign, [self.TASK_ID, "Claude", "Codex2"], pattern
                )

    def test_assignment_metadata_cannot_name_the_signer_of_an_old_approval(self) -> None:
        """Codex2 never signed; `assign` must not be able to say it did.

        The real range still has Codex as its author and Claude as owner and
        submitter. The only approval of the head is Codex's own, then an
        unsigned legacy one. Claude reassigns Codex2 through the ordinary
        `assign` command and writes Codex2 in as the signer, then restores: the
        Git rescan is untouched and would pass Codex2, so the refusal has to come
        from the assignment, before anything is written.
        """
        submission = dict(self.submit())
        self.task.update(
            {
                "status": "in_progress",
                "last_approved_head": self.head,
                "last_approved_by": "Codex",
                "review_notes_zh": ["舊核准"],
            }
        )
        for forged in (
            {"last_approved_by": "Codex2"},
            {"last_approved_by": "Codex2", "priority": "P1"},
            {"status": "review_approved", "approved_head": self.head},
            {"last_reopened_by": None},
            {"review_submission": {**submission, "source_authors": ["Claude"]}},
        ):
            with self.subTest(forged=sorted(forged)):
                before = json.loads(json.dumps(self.state))
                with self.assertRaisesRegex(SystemExit, r"may not set review provenance"):
                    self.assign_as("Claude", forged)
                self.assertEqual(self.state, before)

        # The reassignment itself is still ordinary; the signer stays Codex's.
        self.assign_as("Claude", {"priority": "P1"})
        self.assertEqual(self.task["reviewer"], "Codex2")
        self.assertEqual(self.task["last_approved_by"], "Codex")
        self.assertEqual(self.task["review_submission"], submission)
        self.assert_refused_without_mutation(
            "Claude", ai_status.command_restore_approved, [self.TASK_ID, "restore"],
            r"reviewer Codex is itself a source author",
        )
        # An unsigned legacy approval cannot be signed through assignment either.
        self.task.pop("last_approved_by")
        before = json.loads(json.dumps(self.state))
        with self.assertRaisesRegex(SystemExit, r"may not set review provenance \['last_approved_by'\]"):
            self.assign_as("Claude", {"last_approved_by": "Codex2"})
        self.assertEqual(self.state, before)
        self.assert_refused_without_mutation(
            "Claude", ai_status.command_restore_approved, [self.TASK_ID, "restore"],
            r"does not record which reviewer signed it",
        )

    def test_assignment_metadata_cannot_clear_a_reviewer_reopen(self) -> None:
        """A genuine Codex2 approval that Codex2 then rejected stays rejected."""
        self.submit()
        self.task["reviewer"] = "Codex2"
        self.run_as("Codex2", ai_status.command_approve, [self.TASK_ID, "Independent review passed"])
        self.run_as("Codex2", ai_status.command_reopen, [self.TASK_ID, "found a defect"])
        self.assertEqual(self.task["last_reopened_by"], "Codex2")
        self.task["review_notes_zh"] = ["獨立核准"]
        before = json.loads(json.dumps(self.state))
        with self.assertRaisesRegex(SystemExit, r"may not set review provenance \['last_reopened_by'\]"):
            self.assign_as("Claude", {"last_reopened_by": None})
        self.assertEqual(self.state, before)
        self.assert_refused_without_mutation(
            "Claude", ai_status.command_restore_approved, [self.TASK_ID, "restore"],
            r"reopened by the reviewer",
        )

    def test_merged_recovery_cannot_name_an_interior_commit_as_its_base(self) -> None:
        """After the merge, every source commit is in `dev`; only `dev`'s own tip is a base.

        Codex writes `C`, Claude adds `H` on top, and the PR merges into `dev`
        as `M` whose first parent is the base `B`; the task branch is deleted.
        The genuine merged recovery records `B..H` and both authors. A record
        that keeps the real head, remote, branch, merge and submitter but names
        `C` as its base would scan `C..H` -- Claude alone, a valid range, and
        `C` is in `dev` history -- so the approval has to refuse it on a cold
        cache, before any write.
        """
        self.git("reset", "-q", "--hard", self.codex_commit)
        head = self.commit("final.txt", f"{self.TASK_ID}: finalizer change", "Claude")
        self.git("checkout", "-q", "dev")
        base = self.git("rev-parse", "dev")
        self.git("merge", "--no-ff", "-q", "-m", "Merge pull request #4242", head)
        merge_commit = self.git("rev-parse", "dev")
        self.git("update-ref", "refs/remotes/origin/dev", "dev")
        self.git("branch", "-D", self.BRANCH)
        merged_pr = dict(
            self.pr(head),
            state="MERGED",
            mergedAt="2026-10-22T00:00:00Z",
            mergeCommit={"oid": merge_commit},
            statusCheckRollup=[
                {"__typename": "CheckRun", "name": "orchestrator", "status": "COMPLETED", "conclusion": "SUCCESS"},
            ],
        )
        self.run_as(
            "Claude", ai_status.command_submit_review, [self.TASK_ID, "4242", "Merged recovery"], head=head, pr=merged_pr
        )
        submission = self.task["review_submission"]
        self.assertEqual(
            (submission["source_base"], submission["source_head"], submission["merge_commit"]),
            (base, head, merge_commit),
        )
        self.assertEqual(submission["source_authors"], ["Codex", "Claude"])
        # The forged base is in the integration history, which is all the
        # earlier rule asked.
        self.git("merge-base", "--is-ancestor", self.codex_commit, "origin/dev")

        self.task["reviewer"] = "Codex2"
        genuine = dict(submission)
        for label, forged in (
            ("interior base", dict(genuine, source_base=self.codex_commit, source_authors=["Claude"])),
            (
                "interior base, merge dropped",
                {**{k: v for k, v in genuine.items() if k != "merge_commit"},
                 "source_base": self.codex_commit, "source_authors": ["Claude"]},
            ),
        ):
            with self.subTest(label=label), mock.patch.dict(dispatch_policy._IMMUTABLE_SOURCE_AUTHORS, clear=True):
                self.task["review_submission"] = forged
                self.assert_refused_without_mutation(
                    "Codex2", ai_status.command_approve, [self.TASK_ID, "LGTM"],
                    r"is not a commit origin/dev stood on", head=head,
                )
                self.assertNotIn(("Claude",), dispatch_policy._IMMUTABLE_SOURCE_AUTHORS.values())

        with mock.patch.dict(dispatch_policy._IMMUTABLE_SOURCE_AUTHORS, clear=True):
            self.task["review_submission"] = genuine
            self.task["reviewer"] = "Codex"
            self.assert_refused_without_mutation(
                "Codex", ai_status.command_approve, [self.TASK_ID, "LGTM"], r"reviewer Codex is itself a source author",
                head=head,
            )
            self.task["reviewer"] = "Codex2"
            self.run_as("Codex2", ai_status.command_approve, [self.TASK_ID, "Independent review"], head=head)
        self.assertEqual(self.task["status"], "review_approved")
        self.assertEqual(self.task["approved_head"], head)
        self.assertEqual(self.task["owner"], "Claude")

    def test_same_head_resubmission_keeps_authors_dev_took_part_of(self) -> None:
        """`dev` merging in only Codex's `C` must not drop Codex from the open review.

        Claude adds `H` on top of the branch and submits `B..H`: Codex and
        Claude. Another integration merge `M` then brings `C` -- and only `C`
        -- into `dev` while the PR stays open at `H`. Rescanning from the new
        tip reads `M..H`, Claude alone. The ordinary same-head resubmission
        keeps the submitted range, so Codex is still refused before any write;
        a record naming `M` as the base is refused as well, on a cold cache;
        and independent Codex2 still approves with every original gate.
        """
        head = self.commit("final.txt", f"{self.TASK_ID}: finalizer change", "Claude")
        self.run_as("Claude", ai_status.command_submit_review, [self.TASK_ID, "4242", "Ready"], head=head)
        submitted = dict(self.task["review_submission"])
        base = self.git("rev-parse", "dev")
        self.assertEqual(
            (submitted["source_base"], submitted["source_head"], submitted["source_authors"]),
            (base, head, ["Codex", "Claude"]),
        )

        self.git("checkout", "-q", "dev")
        self.git("merge", "--no-ff", "-q", "-m", "Merge pull request #4300 (integration)", self.codex_commit)
        integration_merge = self.git("rev-parse", "dev")
        self.git("update-ref", "refs/remotes/origin/dev", "dev")
        self.git("checkout", "-q", self.BRANCH)
        self.assertEqual(self.git("rev-parse", f"{integration_merge}^1"), base)
        # The scanner alone, from the new tip, no longer sees Codex.
        narrowed = ai_status.inspect_delivery_identity(
            self.repo, task_id=self.TASK_ID, base="dev", head=head,
            expected_branch=self.BRANCH, actual_branch=self.BRANCH,
        )
        self.assertEqual((narrowed.errors, list(narrowed.source_agents)), ([], ["Claude"]))

        with mock.patch.dict(dispatch_policy._IMMUTABLE_SOURCE_AUTHORS, clear=True):
            self.run_as("Claude", ai_status.command_submit_review, [self.TASK_ID, "4242", "Ready again"], head=head)
        self.assertEqual(self.task["status"], "review")
        self.assertEqual(self.task["review_submission"], submitted)
        with mock.patch.dict(dispatch_policy._IMMUTABLE_SOURCE_AUTHORS, clear=True):
            self.assert_refused_without_mutation(
                "Codex", ai_status.command_approve, [self.TASK_ID, "LGTM"],
                r"reviewer Codex is itself a source author", head=head,
            )

        for label, forged in (
            ("integration merge as base", dict(submitted, source_base=integration_merge, source_authors=["Claude"])),
            ("integration merge as base, authors kept", dict(submitted, source_base=integration_merge)),
        ):
            with self.subTest(label=label), mock.patch.dict(dispatch_policy._IMMUTABLE_SOURCE_AUTHORS, clear=True):
                self.task["review_submission"] = forged
                self.task["reviewer"] = "Codex"
                self.assert_refused_without_mutation(
                    "Codex", ai_status.command_approve, [self.TASK_ID, "LGTM"],
                    r"already contains part of the submitted range", head=head,
                )
                self.assertNotIn(("Claude",), dispatch_policy._IMMUTABLE_SOURCE_AUTHORS.values())

        # A first submission read from that tip cannot record the narrowed range either.
        self.task.update({"status": "in_progress"})
        self.task.pop("review_submission")
        with mock.patch.dict(dispatch_policy._IMMUTABLE_SOURCE_AUTHORS, clear=True):
            self.assert_refused_without_mutation(
                "Claude", ai_status.command_submit_review, [self.TASK_ID, "4242", "Ready"],
                r"already contains part of the submitted range", head=head,
            )

        self.task.update({"status": "review", "reviewer": "Codex2", "review_submission": dict(submitted)})
        with mock.patch.dict(dispatch_policy._IMMUTABLE_SOURCE_AUTHORS, clear=True):
            with self.assertRaisesRegex(SystemExit, r"required CI status is 'pending'"):
                self.run_as("Codex2", ai_status.command_approve, [self.TASK_ID, "LGTM"], head=head, ci="pending")
            self.assertEqual(self.task["status"], "review")
            self.run_as("Codex2", ai_status.command_approve, [self.TASK_ID, "Independent review"], head=head)
        self.assertEqual(self.task["status"], "review_approved")
        self.assertEqual(self.task["approved_head"], head)
        self.assertEqual(self.task["owner"], "Claude")
        self.assertEqual(self.task["review_submission"]["source_authors"], ["Codex", "Claude"])

    def test_merged_recovery_after_dev_took_part_of_the_range_keeps_both_authors(self) -> None:
        """The unchanged head, merged after `dev` took Codex's `C`, is still `B..H`.

        Claude adds `H` and submits `B..H` while open: Codex and Claude. Codex2
        reopens it. Integration merge `M` (`M^1 == B`) brings in `C` alone,
        then the unchanged PR head merges as `N` (`N^1 == M`) and the task
        branch is deleted. `N^1..H` holds only Claude's `H`, so the owner's
        ordinary merged recovery keeps the range submitted while open: review
        resumes with both authors, Codex is refused before any write, records
        narrowed to `M` or moved past the merge are refused on a cold cache, a
        head first submitted only now cannot record the narrowed range, and
        independent Codex2 approves and the closeout merge gate still passes.
        """
        head = self.commit("final.txt", f"{self.TASK_ID}: finalizer change", "Claude")
        self.run_as("Claude", ai_status.command_submit_review, [self.TASK_ID, "4242", "Ready"], head=head)
        submitted = dict(self.task["review_submission"])
        base = self.git("rev-parse", "dev")
        self.assertEqual(
            (submitted["source_base"], submitted["source_head"], submitted["source_authors"]),
            (base, head, ["Codex", "Claude"]),
        )
        self.task["reviewer"] = "Codex2"
        self.run_as("Codex2", ai_status.command_reopen, [self.TASK_ID, "needs another look"], head=head)
        self.assertEqual(self.task["status"], "in_progress")
        self.assertEqual(self.task["review_submission"], submitted)
        reopen_ev = self.task["review_reopen_history"][-1]
        self.run_as(
            "Orchestrator",
            ai_status.command_note,
            [
                self.TASK_ID,
                "Proceed with merged recovery",
                f"--event-id={reopen_ev['event_id']}",
                f"--event-version={reopen_ev['event_version']}",
            ],
            head=head,
        )

        self.git("checkout", "-q", "dev")
        self.git("merge", "--no-ff", "-q", "-m", "Merge pull request #4300 (integration)", self.codex_commit)
        integration_merge = self.git("rev-parse", "dev")
        self.git("merge", "--no-ff", "-q", "-m", "Merge pull request #4242", head)
        merge_commit = self.git("rev-parse", "dev")
        self.git("update-ref", "refs/remotes/origin/dev", "dev")
        self.git("branch", "-D", self.BRANCH)
        self.assertEqual(
            (self.git("rev-parse", f"{integration_merge}^1"), self.git("rev-parse", f"{merge_commit}^1")),
            (base, integration_merge),
        )
        # Read from the merge commit's first parent, the range is Claude's alone.
        narrowed = ai_status.inspect_delivery_identity(
            self.repo, task_id=self.TASK_ID, base=f"{merge_commit}^1", head=head,
            expected_branch=self.BRANCH, actual_branch=self.BRANCH,
        )
        self.assertEqual((narrowed.errors, list(narrowed.source_agents)), ([], ["Claude"]))
        merged_pr = dict(
            self.pr(head),
            state="MERGED",
            mergedAt="2026-10-28T00:00:00Z",
            mergeCommit={"oid": merge_commit},
            statusCheckRollup=[
                {"__typename": "CheckRun", "name": "orchestrator", "status": "COMPLETED", "conclusion": "SUCCESS"},
            ],
        )

        with mock.patch.dict(dispatch_policy._IMMUTABLE_SOURCE_AUTHORS, clear=True):
            self.run_as(
                "Claude", ai_status.command_submit_review, [self.TASK_ID, "4242", "Merged recovery"],
                head=head, pr=merged_pr,
            )
        recovered = dict(self.task["review_submission"])
        self.assertEqual(self.task["status"], "review")
        self.assertEqual(self.task["owner"], "Claude")
        self.assertEqual(
            {k: recovered[k] for k in ("source_base", "source_head", "source_authors", "submitted_by")},
            {k: submitted[k] for k in ("source_base", "source_head", "source_authors", "submitted_by")},
        )
        self.assertEqual(
            (recovered["merge_commit"], recovered["merged_at"], recovered["remote_sha"]),
            (merge_commit, "2026-10-28T00:00:00Z", head),
        )
        self.assertEqual(recovered["recovery_by"], "Claude")
        self.assertIn(
            ("Claude", "Codex2"),
            [(h.get("from"), h.get("to")) for h in self.state["handoffs"] if h.get("status") == "pending"],
        )

        with mock.patch.dict(dispatch_policy._IMMUTABLE_SOURCE_AUTHORS, clear=True):
            self.task["reviewer"] = "Codex"
            self.assert_refused_without_mutation(
                "Codex", ai_status.command_approve, [self.TASK_ID, "LGTM"],
                r"reviewer Codex is itself a source author", head=head,
            )
        for label, forged, pattern in (
            (
                "narrowed to the integration merge",
                dict(recovered, source_base=integration_merge, source_authors=["Claude"]),
                r"already contains part of the submitted range",
            ),
            (
                "narrowed, authors kept",
                dict(recovered, source_base=integration_merge),
                r"already contains part of the submitted range",
            ),
            (
                "base past the merge",
                dict(recovered, source_base=merge_commit, source_authors=["Claude"]),
                r"is not a pre-merge base of the recorded merge commit",
            ),
        ):
            with self.subTest(label=label), mock.patch.dict(dispatch_policy._IMMUTABLE_SOURCE_AUTHORS, clear=True):
                self.task["review_submission"] = forged
                for reviewer in ("Codex", "Codex2"):
                    self.task["reviewer"] = reviewer
                    self.assert_refused_without_mutation(
                        reviewer, ai_status.command_approve, [self.TASK_ID, "LGTM"], pattern, head=head,
                    )
                self.assertNotIn(("Claude",), dispatch_policy._IMMUTABLE_SOURCE_AUTHORS.values())

        # A head first submitted only now has no open range to keep, and the
        # narrowed one it would read is refused rather than recorded.
        self.task.update({"status": "in_progress", "reviewer": "Codex2"})
        self.task.pop("review_submission")
        with mock.patch.dict(dispatch_policy._IMMUTABLE_SOURCE_AUTHORS, clear=True):
            self.assert_refused_without_mutation(
                "Claude", ai_status.command_submit_review, [self.TASK_ID, "4242", "Merged recovery"],
                r"only the range this head was submitted with while open names them all", head=head, pr=merged_pr,
            )

        self.task.update({"status": "review", "review_submission": dict(recovered)})
        with mock.patch.dict(dispatch_policy._IMMUTABLE_SOURCE_AUTHORS, clear=True):
            with self.assertRaisesRegex(SystemExit, r"required CI status is 'pending'"):
                self.run_as("Codex2", ai_status.command_approve, [self.TASK_ID, "LGTM"], head=head, ci="pending")
            self.assertEqual(self.task["status"], "review")
            self.run_as("Codex2", ai_status.command_approve, [self.TASK_ID, "Independent review"], head=head)
            # A repeated recovery of the approved head is a no-op on its provenance.
            self.run_as(
                "Claude", ai_status.command_submit_review, [self.TASK_ID, "4242", "Merged recovery"],
                head=head, pr=merged_pr,
            )
        self.assertEqual(self.task["status"], "review_approved")
        self.assertEqual(self.task["approved_head"], head)
        self.assertEqual(self.task["last_approved_by"], "Codex2")
        self.assertEqual(self.task["owner"], "Claude")
        self.assertEqual(self.task["review_submission"], recovered)

        self.git("remote", "add", "origin", str(self.repo))
        delivery: dict[str, Any] = {"verified_head": head}
        closeout_pr = dict(
            merged_pr,
            statusCheckRollup=[
                *merged_pr["statusCheckRollup"],
                {"__typename": "StatusContext", "context": "task-review-gate", "state": "SUCCESS"},
            ],
        )
        with mock.patch.object(ai_status, "pull_request_status_for_branch", return_value=closeout_pr):
            ai_status.enforce_delivery_merged_gate(
                {"branch_workflow": {"dev_branch": "dev"}},
                delivery,
                repository_root=self.repo,
                repository_id="pantheon",
                branch=self.BRANCH,
                remote_names=["origin"],
                approved_head=head,
                repository_slug_value="example/repo",
                task=self.task,
            )
        self.assertTrue(delivery.get("merge_verified_via_pr"))
        self.assertEqual(delivery.get("ci_status"), "success")

    def test_merge_only_finalizer_head_keeps_its_submitted_range(self) -> None:
        """A head that is only Claude's merge keeps `B..H` once `dev` took Codex's `C`.

        Claude's finalizer `H` merges `B` into Codex's `C` and resolves an
        integration file; `B..H` is submitted while open: Codex alone. Codex2
        reopens it, and integration merge `M` (`M^1 == B`) brings in `C` but
        not `H`. From `M`, the range holds no non-merge commit at all, so the
        unchanged head's same-head resubmission and, after the conflict-free
        merge `N` of `H` and the branch's deletion, its merged recovery must
        re-read the range they were submitted with rather than refuse it as
        empty. A first submission or a record narrowed to `M` still finds
        nothing to review, Codex is still refused before any write, and
        independent Codex2 approves.
        """
        self.git("reset", "-q", "--hard", self.codex_commit)
        base = self.git("rev-parse", "dev")
        self.git("merge", "--no-ff", "--no-commit", "-q", "dev")
        (self.repo / "glue.txt").write_text("integration resolution\n", encoding="utf-8")
        self.git("add", "glue.txt")
        self.git(
            "commit", "-q", "-m",
            f"Merge dev into {self.BRANCH}\n\nLLM-Agent: Claude\nTask-ID: {self.TASK_ID}\nReviewer: Codex2\n",
        )
        head = self.git("rev-parse", "HEAD")
        self.assertEqual(self.git("rev-parse", f"{head}^1", f"{head}^2").split(), [self.codex_commit, base])
        self.task["reviewer"] = "Codex2"

        self.run_as("Claude", ai_status.command_submit_review, [self.TASK_ID, "4242", "Ready"], head=head)
        submitted = dict(self.task["review_submission"])
        self.assertEqual(
            (submitted["source_base"], submitted["source_head"], submitted["source_authors"], submitted["submitted_by"]),
            (base, head, ["Codex"], "Claude"),
        )
        self.run_as("Codex2", ai_status.command_reopen, [self.TASK_ID, "needs another look"], head=head)
        self.assertEqual(self.task["status"], "in_progress")
        reopen_ev = self.task["review_reopen_history"][-1]
        self.run_as(
            "Orchestrator",
            ai_status.command_note,
            [
                self.TASK_ID,
                "Proceed with resubmission",
                f"--event-id={reopen_ev['event_id']}",
                f"--event-version={reopen_ev['event_version']}",
            ],
            head=head,
        )

        self.git("checkout", "-q", "dev")
        self.git("merge", "--no-ff", "-q", "-m", "Merge pull request #4300 (integration)", self.codex_commit)
        integration_merge = self.git("rev-parse", "dev")
        self.git("update-ref", "refs/remotes/origin/dev", "dev")
        self.git("checkout", "-q", self.BRANCH)
        self.assertEqual(self.git("rev-parse", f"{integration_merge}^1"), base)
        with self.assertRaises(subprocess.CalledProcessError):
            self.git("merge-base", "--is-ancestor", head, integration_merge)
        # The scanner alone, from the new tip, finds nothing left to review.
        narrowed = ai_status.inspect_delivery_identity(
            self.repo, task_id=self.TASK_ID, base="dev", head=head,
            expected_branch=self.BRANCH, actual_branch=self.BRANCH,
        )
        self.assertEqual(narrowed.source_agents, ())
        self.assertRegex("; ".join(narrowed.errors), r"contains no non-merge commits")

        # A record narrowed to the integration merge reads that empty range
        # and is refused; so is one bound to some other head.
        for label, forged in (
            ("narrowed to the integration merge", dict(submitted, source_base=integration_merge)),
            ("narrowed, authors dropped", dict(submitted, source_base=integration_merge, source_authors=["Claude"])),
        ):
            with self.subTest(label=label), mock.patch.dict(dispatch_policy._IMMUTABLE_SOURCE_AUTHORS, clear=True):
                self.task["review_submission"] = forged
                self.assert_refused_without_mutation(
                    "Claude", ai_status.command_submit_review, [self.TASK_ID, "4242", "Ready again"],
                    r"contains no non-merge commits", head=head,
                )
        self.task["review_submission"] = dict(submitted, source_head=self.codex_commit)
        self.assert_refused_without_mutation(
            "Claude", ai_status.command_submit_review, [self.TASK_ID, "4242", "Ready again"],
            r"contains no non-merge commits", head=head,
        )
        # A first submission has no submitted range to keep.
        self.task.pop("review_submission")
        self.assert_refused_without_mutation(
            "Claude", ai_status.command_submit_review, [self.TASK_ID, "4242", "Ready"],
            r"contains no non-merge commits", head=head,
        )

        # A recorded author list is not trusted either: the kept range is read again.
        self.task["review_submission"] = dict(submitted, source_authors=["Claude"])
        with mock.patch.dict(dispatch_policy._IMMUTABLE_SOURCE_AUTHORS, clear=True):
            self.run_as("Claude", ai_status.command_submit_review, [self.TASK_ID, "4242", "Ready again"], head=head)
        self.assertEqual(self.task["status"], "review")
        self.assertEqual(self.task["owner"], "Claude")
        self.assertEqual(self.task["review_submission"], submitted)
        self.assertIn(
            ("Claude", "Codex2"),
            [(h.get("from"), h.get("to")) for h in self.state["handoffs"] if h.get("status") == "pending"],
        )
        with mock.patch.dict(dispatch_policy._IMMUTABLE_SOURCE_AUTHORS, clear=True):
            self.task["reviewer"] = "Codex"
            self.assert_refused_without_mutation(
                "Codex", ai_status.command_approve, [self.TASK_ID, "LGTM"],
                r"reviewer Codex is itself a source author", head=head,
            )
        self.task["reviewer"] = "Codex2"
        self.run_as("Codex2", ai_status.command_reopen, [self.TASK_ID, "one more look"], head=head)
        self.assertEqual(self.task["review_submission"], submitted)
        reopen_ev2 = self.task["review_reopen_history"][-1]
        self.run_as(
            "Orchestrator",
            ai_status.command_note,
            [
                self.TASK_ID,
                "Proceed with merged recovery",
                f"--event-id={reopen_ev2['event_id']}",
                f"--event-version={reopen_ev2['event_version']}",
            ],
            head=head,
        )

        # The unchanged head merges cleanly as `N`, and the branch is deleted.
        self.git("checkout", "-q", "dev")
        self.git("merge", "--no-ff", "-q", "-m", "Merge pull request #4242", head)
        merge_commit = self.git("rev-parse", "dev")
        self.git("update-ref", "refs/remotes/origin/dev", "dev")
        self.git("branch", "-D", self.BRANCH)
        self.assertEqual(self.git("rev-parse", f"{merge_commit}^1", f"{merge_commit}^2").split(), [integration_merge, head])
        merged_pr = dict(
            self.pr(head),
            state="MERGED",
            mergedAt="2026-10-28T00:00:00Z",
            mergeCommit={"oid": merge_commit},
            statusCheckRollup=[
                {"__typename": "CheckRun", "name": "orchestrator", "status": "COMPLETED", "conclusion": "SUCCESS"},
            ],
        )
        with mock.patch.dict(dispatch_policy._IMMUTABLE_SOURCE_AUTHORS, clear=True):
            self.run_as(
                "Claude", ai_status.command_submit_review, [self.TASK_ID, "4242", "Merged recovery"],
                head=head, pr=merged_pr,
            )
        recovered = dict(self.task["review_submission"])
        self.assertEqual(self.task["status"], "review")
        self.assertEqual(
            {k: recovered[k] for k in ("source_base", "source_head", "source_authors", "submitted_by")},
            {k: submitted[k] for k in ("source_base", "source_head", "source_authors", "submitted_by")},
        )
        self.assertEqual((recovered["merge_commit"], recovered["recovery_by"]), (merge_commit, "Claude"))

        # Recovered without that open range, the same merged head is refused as empty.
        self.task.update({"status": "in_progress"})
        self.task.pop("review_submission")
        with mock.patch.dict(dispatch_policy._IMMUTABLE_SOURCE_AUTHORS, clear=True):
            self.assert_refused_without_mutation(
                "Claude", ai_status.command_submit_review, [self.TASK_ID, "4242", "Merged recovery"],
                r"contains no non-merge commits", head=head, pr=merged_pr,
            )

        self.task.update({"status": "review", "review_submission": dict(recovered)})
        with mock.patch.dict(dispatch_policy._IMMUTABLE_SOURCE_AUTHORS, clear=True):
            self.task["reviewer"] = "Codex"
            self.assert_refused_without_mutation(
                "Codex", ai_status.command_approve, [self.TASK_ID, "LGTM"],
                r"reviewer Codex is itself a source author", head=head,
            )
            self.task["reviewer"] = "Codex2"
            self.run_as("Codex2", ai_status.command_approve, [self.TASK_ID, "Independent review"], head=head)
        self.assertEqual(self.task["status"], "review_approved")
        self.assertEqual(self.task["approved_head"], head)
        self.assertEqual(self.task["last_approved_by"], "Codex2")
        self.assertEqual(self.task["owner"], "Claude")
        self.assertEqual(self.task["review_submission"], recovered)


class DeclaredOwnedScopeAdmissionTests(unittest.TestCase):
    """Real synthetic Git: a declared `owned_paths` list bounds the net PR change.

    Codex writes and Claude owns and finalizes, so the source-author rule runs
    for real on every submission. The trusted scope is the task's own
    `owned_paths`; the checked paths are the net tree diff from the validated
    base's merge-base to the exact head.
    """

    TASK_ID = SourceAuthorReviewIndependenceTests.TASK_ID
    BRANCH = SourceAuthorReviewIndependenceTests.BRANCH
    DECLARED = ["app/one.txt", "app/two.txt", "lib"]

    git = SourceAuthorReviewIndependenceTests.git
    pr = SourceAuthorReviewIndependenceTests.pr
    repo_patches = SourceAuthorReviewIndependenceTests.repo_patches
    run_as = SourceAuthorReviewIndependenceTests.run_as
    assert_refused_without_mutation = SourceAuthorReviewIndependenceTests.assert_refused_without_mutation

    def change(
        self,
        subject: str,
        agent: str = "Codex",
        *,
        write: tuple[str, ...] = (),
        delete: tuple[str, ...] = (),
        move: tuple[tuple[str, str], ...] = (),
        restore: tuple[str, ...] = (),
    ) -> str:
        for name in write:
            (self.repo / name).parent.mkdir(parents=True, exist_ok=True)
            (self.repo / name).write_text(f"{subject}\n", encoding="utf-8")
            self.git("--literal-pathspecs", "add", "--", name)
        for name in delete:
            self.git("--literal-pathspecs", "rm", "-q", "--", name)
        for source, destination in move:
            (self.repo / destination).parent.mkdir(parents=True, exist_ok=True)
            self.git("--literal-pathspecs", "mv", "--", source, destination)
        for name in restore:
            self.git("--literal-pathspecs", "checkout", self.fork, "--", name)
        self.git(
            "commit", "-q", "-m",
            f"{self.TASK_ID}: {subject}\n\nLLM-Agent: {agent}\nTask-ID: {self.TASK_ID}\nReviewer: Codex2\n",
        )
        return self.git("rev-parse", "HEAD")

    def advance_dev(self, *names: str) -> str:
        self.git("checkout", "-q", "dev")
        for name in names:
            (self.repo / name).parent.mkdir(parents=True, exist_ok=True)
            (self.repo / name).write_text("dev work\n", encoding="utf-8")
            self.git("add", "--", name)
        self.git("commit", "-q", "-m", "OTHER-001: unrelated dev work")
        self.git("update-ref", "refs/remotes/origin/dev", "dev")
        self.git("checkout", "-q", self.BRANCH)
        return self.git("rev-parse", "dev")

    def setUp(self) -> None:
        self.repo = Path(tempfile.mkdtemp(prefix="test-owned-scope-"))
        self.addCleanup(shutil.rmtree, self.repo, ignore_errors=True)
        self.git("init", "-q", "-b", "dev")
        self.git("config", "user.email", "worker@pantheon.local")
        self.git("config", "user.name", "Worker")
        for name in ("app/one.txt", "app/two.txt", "lib/core.txt", "privacy/consent.txt", "a[1].txt"):
            (self.repo / name).parent.mkdir(parents=True, exist_ok=True)
            (self.repo / name).write_text("base\n", encoding="utf-8")
        self.git("add", "-A")
        self.git("commit", "-q", "-m", "bootstrap")
        self.fork = self.git("rev-parse", "HEAD")
        self.git("update-ref", "refs/remotes/origin/dev", "dev")
        self.git("checkout", "-q", "-b", self.BRANCH)
        self.state: dict[str, Any] = {
            "tasks": [
                {
                    "id": self.TASK_ID,
                    "title": "Declared scope, source-authored by Codex, finalized by Claude",
                    "owner": "Claude",
                    "reviewer": "Codex2",
                    "status": "in_progress",
                    "branch": self.BRANCH,
                    "owned_paths": list(self.DECLARED),
                    "depends_on": [],
                    "artifacts": [],
                    "acceptance": [],
                    "next": "Finalize",
                    "last_update": "2026-10-28T00:00:00Z",
                }
            ],
            "handoffs": [],
            "blockers": [],
            "agents": [],
            "workload": {},
            "workload_summary": {},
        }
        self.task = self.state["tasks"][0]
        self.initial_state = json.loads(json.dumps(self.state))

    def fresh(self, **task_fields: Any) -> None:
        """Restart the task branch at the fork point with a pristine board."""
        self.git("checkout", "-q", "-B", self.BRANCH, self.fork)
        self.state = json.loads(json.dumps(self.initial_state))
        self.task = self.state["tasks"][0]
        for key, value in task_fields.items():
            if value is None:
                self.task.pop(key, None)
            else:
                self.task[key] = value

    def submit(self, head: str, **kwargs: Any) -> None:
        with mock.patch.dict(dispatch_policy._IMMUTABLE_SOURCE_AUTHORS, clear=True):
            self.run_as(
                "Claude", ai_status.command_submit_review, [self.TASK_ID, "4242", "Ready"], head=head, **kwargs
            )

    def assert_submission_refused(self, head: str, pattern: str, **kwargs: Any) -> None:
        with mock.patch.dict(dispatch_policy._IMMUTABLE_SOURCE_AUTHORS, clear=True):
            self.assert_refused_without_mutation(
                "Claude", ai_status.command_submit_review, [self.TASK_ID, "4242", "Ready"], pattern,
                head=head, **kwargs,
            )

    def test_privacy_like_net_six_is_refused_and_a_corrective_commit_restoring_net_three_admits(self) -> None:
        offending = self.change(
            "widen into privacy",
            write=("app/one.txt", "app/two.txt", "lib/core.txt", "privacy/consent.txt",
                   "privacy/export.txt", "config/keys.txt"),
        )
        self.assert_submission_refused(
            offending,
            r"3 net changed path\(s\) .* outside the declared owned_paths: "
            r"'config/keys.txt', 'privacy/consent.txt', 'privacy/export.txt'",
        )

        corrected = self.change(
            "restore the declared scope", "Claude",
            delete=("privacy/export.txt", "config/keys.txt"), restore=("privacy/consent.txt",),
        )
        self.assertIn(offending, self.git("rev-list", f"{self.fork}..{corrected}").split())
        self.submit(corrected)
        submission = self.task["review_submission"]
        self.assertEqual(self.task["status"], "review")
        self.assertEqual((submission["remote_sha"], submission["source_head"]), (corrected, corrected))
        self.assertEqual(submission["source_authors"], ["Codex", "Claude"])

        # The real source-author rule still judges the reviewer of that head.
        self.task["reviewer"] = "Codex"
        self.assert_refused_without_mutation(
            "Codex", ai_status.command_approve, [self.TASK_ID, "LGTM"],
            r"reviewer Codex is itself a source author", head=corrected,
        )
        self.task["reviewer"] = "Codex2"
        self.run_as("Codex2", ai_status.command_approve, [self.TASK_ID, "Independent review"], head=corrected)
        self.assertEqual((self.task["status"], self.task["approved_head"]), ("review_approved", corrected))

    def test_unrelated_base_advance_and_a_normal_base_merge_are_not_task_work(self) -> None:
        head = self.change("owned work", write=("app/one.txt", "lib/new.txt"))
        self.advance_dev("privacy/consent.txt", "other/dev.txt")
        # dev moved on without the branch: the merge-base is still the fork.
        self.submit(head)
        self.assertEqual(self.task["status"], "review")

        self.fresh()
        self.change("owned work", write=("app/one.txt",))
        self.advance_dev("privacy/policy.txt")
        self.git(
            "merge", "--no-ff", "-q", "-m",
            f"Merge dev into {self.BRANCH}\n\nLLM-Agent: Claude\nTask-ID: {self.TASK_ID}\nReviewer: Codex2\n",
            "dev",
        )
        merged_head = self.git("rev-parse", "HEAD")
        self.submit(merged_head)
        self.assertEqual(self.task["status"], "review")
        self.assertEqual(self.task["review_submission"]["source_base"], self.git("rev-parse", "dev"))

    def test_net_paths_are_checked_literally_on_both_sides_of_every_change(self) -> None:
        bracket_scope = [*self.DECLARED, "a[1].txt"]
        cases: list[tuple[str, dict[str, Any], dict[str, Any], str | None]] = [
            ("rename out of scope", {"move": (("app/one.txt", "elsewhere/one.txt"),)}, {}, r"'elsewhere/one.txt'"),
            ("rename into scope", {"move": (("privacy/consent.txt", "lib/consent.txt"),)}, {},
             r"'privacy/consent.txt'"),
            ("unowned deletion", {"delete": ("privacy/consent.txt",)}, {}, r"'privacy/consent.txt'"),
            ("owned deletion", {"delete": ("app/one.txt", "lib/core.txt")}, {}, None),
            ("trailing whitespace twin", {"write": ("app/one.txt ",)}, {}, r"'app/one.txt '"),
            ("leading whitespace twin", {"write": (" lib/x.txt",)}, {}, r"' lib/x.txt'"),
            ("whitespace-only name", {"write": ("app/one.txt", " ")}, {}, r"1 net changed path\(s\).*: ' '"),
            ("CR inside a name", {"write": ("lib\r/x.txt",)}, {}, r"'lib\\r/x.txt'"),
            ("literal backslash", {"write": ("lib\\x.txt",)}, {}, r"'lib\\\\x.txt'"),
            ("bracket glob sibling", {"write": ("a1.txt",)}, {"owned_paths": bracket_scope}, r"'a1.txt'"),
            ("literal bracket name", {"write": ("a[1].txt",)}, {"owned_paths": bracket_scope}, None),
            ("directory slash boundary", {"write": ("lib-extra/x.txt", "libx")}, {},
             r"2 net changed path\(s\).*: 'lib-extra/x.txt', 'libx'"),
            ("inside the directory", {"write": ("lib/deep/x.txt",)}, {}, None),
            ("malformed declared scope", {"write": ("lib/x.txt",)}, {"owned_paths": ["lib", 7]},
             r"declared owned_paths must be a list of literal"),
            ("whole-tree declared scope", {"write": ("lib/x.txt",)}, {"owned_paths": ["."]},
             r"declared owned_paths is not a usable literal scope"),
            ("flag declared scope", {"write": ("lib/x.txt",)}, {"owned_paths": [*self.DECLARED, "-name"]},
             r"declared owned_paths is not a usable literal scope: scope entry '-name' looks like a git flag"),
            ("owned whitespace-only name", {"write": (" ",)}, {"owned_paths": [*self.DECLARED, " "]}, None),
            ("owned flag-looking name once trimmed", {"write": (" -name",)},
             {"owned_paths": [*self.DECLARED, " -name"]}, None),
            ("unowned whitespace twin of an owned name", {"write": ("  ",)},
             {"owned_paths": [*self.DECLARED, " "]}, r"1 net changed path\(s\).*: '  '"),
            ("unowned flag twin of an owned name", {"write": ("-name",)},
             {"owned_paths": [*self.DECLARED, " -name"]}, r"1 net changed path\(s\).*: '-name'"),
        ]
        for name, ops, task_fields, refusal in cases:
            with self.subTest(name):
                self.fresh(**task_fields)
                head = self.change(name, **ops)
                if refusal:
                    self.assert_submission_refused(head, refusal)
                else:
                    self.submit(head)
                    self.assertEqual(self.task["status"], "review")

    def test_legacy_missing_empty_or_non_list_scope_keeps_its_prior_admission(self) -> None:
        # Not a new policy: this task only guards already-declared nonempty
        # lists, so legacy tasks still admit an unbounded net change.
        for legacy in (None, [], "lib", {"paths": ["lib"]}):
            with self.subTest(repr(legacy)):
                self.fresh(owned_paths=legacy)
                head = self.change("legacy", write=("privacy/consent.txt", "anything/else.txt"))
                self.submit(head)
                self.assertEqual(self.task["status"], "review")

    def merged_pr(self, head: str) -> dict[str, Any]:
        self.git("checkout", "-q", "dev")
        self.git("merge", "--no-ff", "-q", "-m", "Merge pull request #4242", head)
        merge_commit = self.git("rev-parse", "dev")
        self.git("update-ref", "refs/remotes/origin/dev", "dev")
        self.git("checkout", "-q", "--detach", head)
        self.git("branch", "-D", self.BRANCH)
        return dict(
            self.pr(head),
            state="MERGED",
            mergedAt="2026-10-28T00:00:00Z",
            mergeCommit={"oid": merge_commit},
            statusCheckRollup=[
                {"__typename": "CheckRun", "name": "orchestrator", "status": "COMPLETED", "conclusion": "SUCCESS"},
            ],
        )

    def test_owner_merged_recovery_is_bound_to_the_same_declared_scope(self) -> None:
        self.advance_dev("other/before.txt")
        head = self.change("leak", write=("lib/x.txt", "privacy/consent.txt"))
        self.assert_submission_refused(head, r"outside the declared owned_paths: 'privacy/consent.txt'",
                                       pr=self.merged_pr(head))

        self.git("checkout", "-q", "-B", "dev", self.fork)
        self.git("update-ref", "refs/remotes/origin/dev", "dev")
        self.fresh()
        head = self.change("owned", write=("lib/x.txt",))
        self.submit(head, pr=self.merged_pr(head))
        self.assertEqual(self.task["status"], "review")
        self.assertEqual(self.task["review_submission"]["merge_commit"], self.git("rev-parse", "dev"))


class ToolingCloseoutTests(unittest.TestCase):
    """Real Git, identity, scope and archival checks; only GitHub is synthetic."""

    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory(prefix="tooling-closeout-")
        self.addCleanup(self.temp.cleanup)
        self.repo = Path(self.temp.name)
        self.task_id = "TOOL-CLOSE-" + self.repo.name[-8:].upper()
        self.branch = f"task/{self.task_id}"
        self.git("init", "-q", "-b", "dev")
        self.git("config", "user.name", "Codex")
        self.git("config", "user.email", "test@example.com")
        (self.repo / "config").mkdir()
        manifest = {"development_tooling": {"include_prefixes": [".orchestrator/"],
                                            "include_paths": ["config/change-review-scopes.json"]}}
        (self.repo / "config/change-review-scopes.json").write_text(json.dumps(manifest))
        self.git("add", "config")
        self.git("commit", "-q", "-m", "Base manifest")
        self.git("checkout", "-q", "-b", self.branch)
        (self.repo / ".orchestrator").mkdir()
        (self.repo / ".orchestrator/fix.py").write_text("fixed = True\n")
        self.commit_task()
        self.merge_task()
        self.task = {"id": self.task_id, "owner": "Codex", "reviewer": "Claude",
                     "status": "in_progress", "branch": self.branch, "depends_on": [],
                     "review_submission": {"pr_number": 1305, "remote_sha": "1" * 40}}
        self.state = {"tasks": [self.task], "handoffs": [], "blockers": [], "agents": []}
        self.pr = {"number": 1305, "state": "MERGED", "isDraft": False,
                   "url": "https://github.com/example/repo/pull/1305", "headRefName": self.branch,
                   "headRefOid": self.source, "baseRefName": "dev", "mergeCommit": {"oid": self.merge},
                   "mergedAt": "2026-09-13T06:53:45Z", "statusCheckRollup": [
                       {"__typename": "CheckRun", "name": "orchestrator", "status": "COMPLETED", "conclusion": "SUCCESS"},
                       {"__typename": "StatusContext", "context": "task-review-gate", "state": "FAILURE"},
                   ]}
        patches = [
            mock.patch.dict(os.environ, {"AI_NAME": "Codex"}),
            mock.patch.object(ai_status, "ROOT", self.repo),
            mock.patch.object(ai_status, "status_runtime_config", return_value={}),
            mock.patch.object(ai_status, "repository_local_path", return_value=self.repo),
            mock.patch.object(ai_status, "task_repository_id", return_value="pantheon"),
            mock.patch.object(ai_status, "repository_slug", return_value="example/repo"),
            mock.patch.object(ai_status, "task_repository_slug_safe", return_value="example/repo"),
            mock.patch.object(ai_status, "delivery_merge_target_branch", return_value="dev"),
            mock.patch.object(ai_status, "run_gh_json_command", side_effect=lambda *a, **k: self.pr),
        ]
        for patch in patches:
            patch.start()
            self.addCleanup(patch.stop)

    def git(self, *args: str) -> str:
        return subprocess.run(["git", *args], cwd=self.repo, check=True, capture_output=True, text=True).stdout.strip()

    def commit_task(self) -> None:
        self.git("add", "-A")
        self.git("commit", "-q", "-m", f"{self.task_id}: fix\n\nTask-ID: {self.task_id}\nLLM-Agent: Codex\nReviewer: Claude")
        self.source = self.git("rev-parse", "HEAD")

    def merge_task(self) -> None:
        self.git("checkout", "-q", "dev")
        self.git("merge", "--no-ff", "-q", "-m", "Merge tooling task", self.branch)
        self.merge = self.git("rev-parse", "HEAD")

    def close(self, head: str | None = None) -> None:
        ai_status.command_done_tooling(self.state, [self.task_id, "1305", head or self.source, "Tooling delivered"])

    def test_tooling_closeout_archives_exact_merged_source_without_product_approval(self) -> None:
        old_submission = dict(self.task["review_submission"])
        self.close()
        self.assertEqual(self.state["tasks"], [])
        archived = ai_status.archived_task_snapshot(self.task_id)["task"]
        self.assertEqual(archived["status"], "done")
        self.assertEqual(archived["terminal_outcome"], "completed")
        self.assertNotIn("approved_head", archived)
        self.assertEqual(archived["review_submission"], old_submission)
        self.assertEqual(archived["delivery"]["verified_head"], self.source)
        self.assertEqual(archived["delivery"]["pr_merge_commit"], self.merge)
        self.assertEqual(archived["delivery"]["scope"], "development_tooling")
        self.assertEqual(archived["delivery"]["recorded_by"], "Codex")
        before = json.dumps(ai_status.archived_task_snapshot(self.task_id), sort_keys=True)
        self.close()
        self.assertEqual(json.dumps(ai_status.archived_task_snapshot(self.task_id), sort_keys=True), before)

    def test_tooling_closeout_rejects_product_and_head_manifest_self_expansion(self) -> None:
        self.git("checkout", "-q", self.branch)
        (self.repo / "apps").mkdir()
        (self.repo / "apps/product.py").write_text("product = True\n")
        manifest = json.loads((self.repo / "config/change-review-scopes.json").read_text())
        manifest["development_tooling"]["include_prefixes"].append("apps/")
        (self.repo / "config/change-review-scopes.json").write_text(json.dumps(manifest))
        self.commit_task()
        self.merge_task()
        self.pr.update(headRefOid=self.source, mergeCommit={"oid": self.merge})
        with self.assertRaisesRegex(SystemExit, "Product or mixed"):
            self.close()
        self.assertEqual(self.task["status"], "in_progress")
        self.assertNotIn("delivery", self.task)
        with self.assertRaisesRegex(SystemExit, "review_approved"):
            ai_status.command_done(self.state, [self.task_id, "Product still needs review"])

    def test_tooling_closeout_rejects_non_owner_even_with_helper_lease(self) -> None:
        self.task["helper_execution_lease"] = {"claimed_by": "Claude", "lease_expires_at": "2999-01-01T00:00:00Z"}
        with mock.patch.dict(os.environ, {"AI_NAME": "Claude"}):
            with self.assertRaisesRegex(SystemExit, "Only the owner"):
                self.close()
        self.assertNotIn("delivery", self.task)

    def test_tooling_closeout_keeps_human_and_blocked_gates(self) -> None:
        for field, value in [("status", "blocked"), ("requires_human_approval", True), ("human_gate", {"status": "pending"})]:
            with self.subTest(field=field):
                previous = dict(self.task)
                self.task[field] = value
                with self.assertRaises(SystemExit):
                    self.close()
                self.assertNotIn("delivery", self.task)
                self.task.clear()
                self.task.update(previous)

    def test_tooling_closeout_rejects_wrong_source_ci_and_pr_identity(self) -> None:
        with self.assertRaisesRegex(SystemExit, "source SHA differs"):
            self.close("f" * 40)
        cases = [("state", "CLOSED"), ("baseRefName", "main"), ("headRefName", "task/OTHER"),
                 ("headRefOid", "f" * 40), ("mergeCommit", {"oid": "f" * 40}),
                 ("statusCheckRollup", []),
                 ("statusCheckRollup", [{"__typename": "CheckRun", "name": "orchestrator", "status": "IN_PROGRESS", "conclusion": None}]),
                 ("statusCheckRollup", [{"__typename": "CheckRun", "name": "orchestrator", "status": "COMPLETED", "conclusion": "FAILURE"}])]
        for field, value in cases:
            with self.subTest(field=field, value=value):
                old = self.pr[field]
                self.pr[field] = value
                with self.assertRaises(SystemExit):
                    self.close()
                self.assertNotIn("delivery", self.task)
                self.pr[field] = old

    def test_same_sync_transport_failure_never_republishes_merged_review_success(self) -> None:
        from copy import deepcopy
        real_run = subprocess.run
        for scenario in ("nonzero", "timeout", "confirmed_absent"):
            with self.subTest(scenario=scenario):
                ai_status.clear_ai_status_caches()
                task = deepcopy(self.task)
                task.update(status="review_approved", approved_head=self.source,
                            review_submission={"remote_sha": self.source, "merge_commit": self.merge,
                                               "merged_at": self.pr["mergedAt"], "branch": self.branch})
                task["status_check_outbox"] = [{"repo_slug": "example/repo", "sha": self.source,
                    "context": "task-review-gate", "state": "success", "description": "Queued approval"}]
                state = {"tasks": [task]}
                before = deepcopy(state)
                calls, posts = [], []

                def run(args, *a, scenario=scenario, calls=calls, **kw):
                    if args[:2] == ["git", "ls-remote"]:
                        calls.append(args)
                        if scenario == "timeout":
                            raise subprocess.TimeoutExpired(args, 8)
                        return subprocess.CompletedProcess(args, 0 if scenario == "confirmed_absent" else 128, "", "")
                    return real_run(args, *a, **kw)

                def post(payload, posts=posts):
                    posts.append(dict(payload))
                    return True, ""

                with mock.patch.object(ai_status, "load_state", return_value=state), \
                     mock.patch.object(ai_status.subprocess, "run", side_effect=run), \
                     mock.patch.object(ai_status, "post_task_review_status_payload", side_effect=post):
                    ai_status.reconcile_status_check_outbox(state, refresh_review_gates=True)
                    ai_status.emit_status_checks_for_changed_tasks(before, state, "sync", [])
                if scenario == "confirmed_absent":
                    self.assertTrue(any(p["state"] == "success" for p in posts), posts)
                    self.assertEqual(len(calls), 1)
                else:
                    self.assertGreaterEqual(len(calls), 2)
                    self.assertTrue(posts)
                    self.assertTrue(all(p["state"] != "success" for p in posts), posts)


class DeliveryMetadataValidationTests(unittest.TestCase):
    def test_collect_done_delivery_metadata_reports_all_missing_trailers_at_once(self) -> None:
        responses = iter(
            [
                "task/BG-006",
                "abc123",
                "BG-006 finalize operator acceptance matrix",
                "Co-Authored-By: Claude Sonnet 4.6 <noreply@anthropic.com>",
                "Claude",
                "noreply@anthropic.com",
            ]
        )
        task = {
            "id": "BG-006",
            "owner": "Claude",
            "reviewer": "Codex",
            "status": "review_approved",
            "approved_head": "abc123",
        }

        with mock.patch.object(ai_status, "run_git_command", side_effect=lambda *args, **kwargs: next(responses)):
            with self.assertRaises(SystemExit) as exc_info:
                ai_status.collect_done_delivery_metadata(task, "Claude")

        message = str(exc_info.exception)
        self.assertIn("`LLM-Agent: ...`", message)
        self.assertIn("`Task-ID: ...`", message)
        self.assertIn("`Reviewer: ...`", message)

    def test_collect_done_delivery_metadata_accepts_case_only_task_id_difference(self) -> None:
        task_id = "ODP-ORCH-CLOSEOUT-TASKID-CANONICALIZATION-001"
        task = {
            "id": task_id,
            "owner": "Codex2",
            "reviewer": "Antigravity",
            "status": "review_approved",
            "approved_head": "abc123",
            "artifacts": [],
        }

        def fake_run_git_command(args: list[str], **kwargs: object) -> str:
            responses = {
                ("rev-parse", "--abbrev-ref", "HEAD"): f"task/{task_id}",
                ("rev-parse", "HEAD"): "abc123",
                ("show", "-s", "--format=%s", "abc123"): f"{task_id}: finalize",
                ("show", "-s", "--format=%b", "abc123"): (
                    "LLM-Agent: Codex2\n"
                    "Task-ID: odp-orch-closeout-taskid-canonicalization-001\n"
                    "Reviewer: Antigravity\n"
                ),
                ("show", "-s", "--format=%an", "abc123"): "Codex2",
                ("show", "-s", "--format=%ae", "abc123"): "codex2@example.com",
                ("status", "--porcelain", "--untracked-files=all"): "",
                ("remote",): "",
            }
            key = tuple(args)
            if key not in responses:
                raise AssertionError(f"unexpected git command: {args}")
            return responses[key]

        with (
            mock.patch.object(ai_status, "run_git_command", side_effect=fake_run_git_command),
            mock.patch.object(ai_status, "enforce_delivery_merged_gate"),
        ):
            delivery = ai_status.collect_done_delivery_metadata(task, "Codex2")

        self.assertEqual(
            delivery["commit_metadata"]["Task-ID"],
            "odp-orch-closeout-taskid-canonicalization-001",
        )

    def test_collect_done_delivery_metadata_rejects_different_task_id(self) -> None:
        task_id = "ODP-ORCH-CLOSEOUT-TASKID-CANONICALIZATION-001"
        task = {
            "id": task_id,
            "owner": "Codex2",
            "reviewer": "Antigravity",
            "status": "review_approved",
            "approved_head": "abc123",
            "artifacts": [],
        }

        def fake_run_git_command(args: list[str], **kwargs: object) -> str:
            responses = {
                ("rev-parse", "--abbrev-ref", "HEAD"): f"task/{task_id}",
                ("rev-parse", "HEAD"): "abc123",
                ("show", "-s", "--format=%s", "abc123"): f"{task_id}: finalize",
                ("show", "-s", "--format=%b", "abc123"): (
                    "LLM-Agent: Codex2\n"
                    "Task-ID: ODP-ORCH-CLOSEOUT-TASKID-CANONICALIZATION-002\n"
                    "Reviewer: Antigravity\n"
                ),
                ("show", "-s", "--format=%an", "abc123"): "Codex2",
                ("show", "-s", "--format=%ae", "abc123"): "codex2@example.com",
            }
            key = tuple(args)
            if key not in responses:
                raise AssertionError(f"unexpected git command: {args}")
            return responses[key]

        with (
            mock.patch.object(ai_status, "run_git_command", side_effect=fake_run_git_command),
        ):
            with self.assertRaisesRegex(SystemExit, r"`Task-ID` must be `ODP-ORCH-CLOSEOUT-TASKID-CANONICALIZATION-001`"):
                ai_status.collect_done_delivery_metadata(task, "Codex2")

    def test_collect_done_delivery_metadata_uses_execute_plans_artifact_repo(self) -> None:
        responses = iter(
            [
                "task/FE-INT-GATE-DUMMY",
                "abc123",
                "FE-INT-GATE-DUMMY finalize execute-plans artifact",
                "LLM-Agent: Codex2\nTask-ID: FE-INT-GATE-DUMMY\nReviewer: Claude\n",
                "Codex2",
                "codex2@example.com",
                "",
                "",
            ]
        )
        calls: list[tuple[list[str], Path | None]] = []

        def fake_run_git_command(args: list[str], **kwargs: object) -> str:
            calls.append((args, kwargs.get("cwd") if isinstance(kwargs.get("cwd"), Path) else None))
            return next(responses)

        task = {
            "id": "FE-INT-GATE-DUMMY",
            "owner": "Codex2",
            "reviewer": "Claude",
            "status": "review_approved",
            "approved_head": "abc123",
            "artifacts": ["execute-plans/e2e/dummy.spec.ts"],
        }
        with (
            mock.patch.object(ai_status, "run_git_command", side_effect=fake_run_git_command),
            mock.patch.object(ai_status, "enforce_delivery_merged_gate"),
            mock.patch.object(ai_status, "git_remote_repository_slug", return_value="ajoe734/execute-plans"),
        ):
            delivery = ai_status.collect_done_delivery_metadata(task, "Codex2")

        execute_plans_root = Path(delivery["repository_path"])
        self.assertEqual(delivery["repository_id"], "execute_plans")
        self.assertEqual(delivery["repository_path"], str(execute_plans_root))
        self.assertEqual(delivery["repository_slug"], "ajoe734/execute-plans")
        self.assertEqual(delivery["branch"], "task/FE-INT-GATE-DUMMY")
        self.assertTrue(calls)
        self.assertTrue(all(cwd == execute_plans_root for _, cwd in calls))

    def test_collect_done_delivery_metadata_falls_back_to_pantheon_for_missing_mixed_repo(self) -> None:
        responses = iter(
            [
                "task/BFF-PM12-002",
                "abc123",
                "BFF-PM12-002: refresh closeout gate",
                "LLM-Agent: Codex2\nTask-ID: BFF-PM12-002\nReviewer: Claude2\n",
                "Codex2",
                "codex2@example.com",
                "",
                "",
            ]
        )
        calls: list[tuple[list[str], Path | None]] = []

        def fake_run_git_command(args: list[str], **kwargs: object) -> str:
            calls.append((args, kwargs.get("cwd") if isinstance(kwargs.get("cwd"), Path) else None))
            return next(responses)

        task = {
            "id": "BFF-PM12-002",
            "owner": "Codex2",
            "reviewer": "Claude2",
            "status": "review_approved",
            "approved_head": "abc123",
            "artifacts": [
                "execute-plans/src/lib/bff-v1/management.ts",
                "services/control-plane/bff/main.py",
            ],
        }
        pantheon_root = Path("/tmp/pantheon-task-worktree")
        missing_execute_plans_root = Path("/tmp/pantheon-worker-worktrees/pantheon/execute-plans")

        def fake_repository_local_path(_config: dict[str, object], repo_id: str | None) -> Path | None:
            if repo_id == "execute_plans":
                return missing_execute_plans_root
            if repo_id == "pantheon":
                return pantheon_root
            return None

        with (
            mock.patch.object(ai_status, "run_git_command", side_effect=fake_run_git_command),
            mock.patch.object(ai_status, "repository_local_path", side_effect=fake_repository_local_path),
            mock.patch.object(ai_status, "enforce_delivery_merged_gate"),
            mock.patch.object(ai_status, "git_remote_repository_slug", return_value="alfloop-dev/odayplus"),
        ):
            delivery = ai_status.collect_done_delivery_metadata(task, "Codex2")

        self.assertEqual(delivery["repository_id"], "pantheon")
        self.assertEqual(delivery["repository_path"], str(pantheon_root))
        self.assertEqual(delivery["branch"], "task/BFF-PM12-002")
        self.assertEqual(delivery["repository_fallback"]["from_repository_id"], "execute_plans")
        self.assertEqual(delivery["repository_fallback"]["missing_repository_path"], str(missing_execute_plans_root))
        self.assertTrue(calls)
        self.assertTrue(all(cwd == pantheon_root for _, cwd in calls))

    def test_collect_done_delivery_metadata_blocks_unmerged_task_pr(self) -> None:
        task = {
            "id": "REG-002",
            "owner": "Codex",
            "reviewer": "Claude",
            "status": "review_approved",
            "approved_head": "abc123",
            "artifacts": [],
        }

        def fake_run_git_command(args: list[str], **kwargs: object) -> str:
            if args == ["rev-parse", "--abbrev-ref", "HEAD"]:
                return "task/REG-002"
            if args == ["rev-parse", "HEAD"]:
                return "abc123"
            if args == ["show", "-s", "--format=%s", "abc123"]:
                return "REG-002 finalize"
            if args == ["show", "-s", "--format=%b", "abc123"]:
                return "LLM-Agent: Codex\nTask-ID: REG-002\nReviewer: Claude\n"
            if args == ["show", "-s", "--format=%an", "abc123"]:
                return "Codex"
            if args == ["show", "-s", "--format=%ae", "abc123"]:
                return "codex@example.com"
            if args == ["status", "--porcelain", "--untracked-files=all"]:
                return ""
            if args == ["remote"]:
                return "origin"
            if args == ["rev-parse", "--abbrev-ref", "--symbolic-full-name", "@{upstream}"]:
                return "origin/task/REG-002"
            if args == ["rev-list", "--left-right", "--count", "origin/task/REG-002...HEAD"]:
                return "0 0"
            if args[:2] == ["fetch", "origin"]:
                return ""
            if args[:2] == ["rev-parse", "--verify"]:
                return "devsha"
            raise AssertionError(f"unexpected git command: {args}")

        with (
            mock.patch.object(ai_status, "delivery_merge_target_branch", return_value="dev"),
            mock.patch.object(ai_status, "run_git_command", side_effect=fake_run_git_command),
            mock.patch.object(ai_status, "git_command_succeeds", return_value=False),
            mock.patch.object(
                ai_status,
                "pull_request_status_for_branch",
                return_value={
                    "number": 152,
                    "state": "OPEN",
                    "mergeStateStatus": "BEHIND",
                    "autoMergeRequest": {"mergeMethod": "MERGE"},
                    "url": "https://github.com/ajoe734/pantheon/pull/152",
                },
            ),
            mock.patch.object(ai_status, "repository_slug", return_value="alfloop-dev/odayplus"),
            mock.patch.object(ai_status, "git_remote_repository_slug", return_value="alfloop-dev/odayplus"),
        ):
            with self.assertRaises(SystemExit) as exc_info:
                ai_status.collect_done_delivery_metadata(task, "Codex")

        message = str(exc_info.exception)
        self.assertIn("immutable approved-head PR provenance", message)
        self.assertIn("PR #152", message)
        self.assertIn("mergeState=BEHIND", message)
        self.assertIn("matching approved PR head", message)

    def test_collect_done_delivery_metadata_allows_head_merged_to_dev(self) -> None:
        task = {
            "id": "REG-002",
            "owner": "Codex",
            "reviewer": "Claude",
            "status": "review_approved",
            "approved_head": "abc123",
            "artifacts": [],
        }

        def fake_run_git_command(args: list[str], **kwargs: object) -> str:
            if args == ["rev-parse", "--abbrev-ref", "HEAD"]:
                return "task/REG-002"
            if args == ["rev-parse", "HEAD"]:
                return "abc123"
            if args == ["show", "-s", "--format=%s", "abc123"]:
                return "REG-002 finalize"
            if args == ["show", "-s", "--format=%b", "abc123"]:
                return "LLM-Agent: Codex\nTask-ID: REG-002\nReviewer: Claude\n"
            if args == ["show", "-s", "--format=%an", "abc123"]:
                return "Codex"
            if args == ["show", "-s", "--format=%ae", "abc123"]:
                return "codex@example.com"
            if args == ["status", "--porcelain", "--untracked-files=all"]:
                return ""
            if args == ["remote"]:
                return "origin"
            if args == ["rev-parse", "--abbrev-ref", "--symbolic-full-name", "@{upstream}"]:
                return "origin/task/REG-002"
            if args == ["rev-list", "--left-right", "--count", "origin/task/REG-002...HEAD"]:
                return "0 0"
            if args[:2] == ["fetch", "origin"]:
                return ""
            if args[:2] == ["rev-parse", "--verify"]:
                return "devsha"
            raise AssertionError(f"unexpected git command: {args}")

        merged_pr = {
            "number": 152,
            "state": "MERGED",
            "headRefOid": "abc123",
            "headRefName": "task/REG-002",
            "baseRefName": "dev",
            "mergedAt": "2026-08-02T00:55:48Z",
            "mergeCommit": {"oid": "merge123"},
            "statusCheckRollup": [
                {"__typename": "CheckRun", "name": "orchestrator", "status": "COMPLETED", "conclusion": "SUCCESS"}
            ],
        }
        with (
            mock.patch.object(ai_status, "delivery_merge_target_branch", return_value="dev"),
            mock.patch.object(ai_status, "run_git_command", side_effect=fake_run_git_command),
            mock.patch.object(ai_status, "git_command_succeeds", return_value=True),
            mock.patch.object(ai_status, "pull_request_status_for_branch", return_value=merged_pr),
            mock.patch.object(ai_status, "repository_slug", return_value="alfloop-dev/odayplus"),
            mock.patch.object(ai_status, "git_remote_repository_slug", return_value="alfloop-dev/odayplus"),
        ):
            delivery = ai_status.collect_done_delivery_metadata(task, "Codex")

        self.assertEqual(delivery["merge_target_branch"], "dev")
        self.assertEqual(delivery["merge_target_ref"], "origin/dev")
        self.assertEqual(delivery["merge_target_sha"], "devsha")
        self.assertTrue(delivery["head_merged_to_target"])

    def test_collect_done_delivery_metadata_allows_verified_dev_squash_merge(self) -> None:
        task = {
            "id": "REG-002",
            "owner": "Codex",
            "reviewer": "Claude",
            "status": "review_approved",
            "approved_head": "sourcehead",
            "artifacts": [],
        }

        def fake_run_git_command(args: list[str], **kwargs: object) -> str:
            responses = {
                ("rev-parse", "--abbrev-ref", "HEAD"): "task/REG-002",
                ("rev-parse", "HEAD"): "sourcehead",
                ("show", "-s", "--format=%s", "sourcehead"): "REG-002 finalize",
                ("show", "-s", "--format=%b", "sourcehead"): "LLM-Agent: Codex\nTask-ID: REG-002\nReviewer: Claude\n",
                ("show", "-s", "--format=%an", "sourcehead"): "Codex",
                ("show", "-s", "--format=%ae", "sourcehead"): "codex@example.com",
                ("status", "--porcelain", "--untracked-files=all"): "",
                ("remote",): "origin",
                ("rev-parse", "--abbrev-ref", "--symbolic-full-name", "@{upstream}"): "origin/task/REG-002",
                ("rev-list", "--left-right", "--count", "origin/task/REG-002...HEAD"): "0 0",
                ("fetch", "origin", "dev"): "",
                ("rev-parse", "--verify", "origin/dev"): "devtip",
            }
            key = tuple(args)
            if key not in responses:
                raise AssertionError(f"unexpected git command: {args}")
            return responses[key]

        def fake_git_succeeds(args: list[str], **kwargs: object) -> bool:
            if args == ["merge-base", "--is-ancestor", "sourcehead", "origin/dev"]:
                return False
            if args == ["merge-base", "--is-ancestor", "squashmerge", "origin/dev"]:
                return True
            raise AssertionError(f"unexpected git check: {args}")

        with (
            mock.patch.object(ai_status, "run_git_command", side_effect=fake_run_git_command),
            mock.patch.object(ai_status, "git_command_succeeds", side_effect=fake_git_succeeds),
            mock.patch.object(
                ai_status,
                "pull_request_status_for_branch",
                return_value={
                    "number": 533,
                    "state": "MERGED",
                    "headRefOid": "sourcehead",
                    "headRefName": "task/REG-002",
                    "baseRefName": "dev",
                    "mergedAt": "2026-07-31T08:08:36Z",
                    "mergeCommit": {"oid": "squashmerge"},
                    "url": "https://github.com/example/repo/pull/533",
                    "statusCheckRollup": [
                        {"__typename": "CheckRun", "name": "orchestrator", "status": "COMPLETED", "conclusion": "SUCCESS"},
                        {"__typename": "StatusContext", "context": "task-review-gate", "state": "SUCCESS"},
                    ],
                },
            ),
            mock.patch.object(ai_status, "repository_slug", return_value="alfloop-dev/odayplus"),
            mock.patch.object(ai_status, "git_remote_repository_slug", return_value="alfloop-dev/odayplus"),
        ):
            delivery = ai_status.collect_done_delivery_metadata(task, "Codex")

        self.assertFalse(delivery["head_merged_to_target"])
        self.assertTrue(delivery["merge_verified_via_pr"])
        self.assertEqual(delivery["pull_request"]["head_sha"], "sourcehead")
        self.assertEqual(delivery["pull_request"]["base_branch"], "dev")
        self.assertEqual(delivery["pull_request"]["merge_commit"], "squashmerge")


class DoneDeliveryProvenanceRegressionTests(unittest.TestCase):
    TASK_ID = "ODP-OPERATOR-LIVE-PROVENANCE-HEALTH-001"
    APPROVED_HEAD = "ca262d1737fcb8d9fc077eca13efa803bc56d0bc"
    MERGE_COMMIT = "8757c2d10fdfd6c972d586b0e6b7ac21712088c6"
    REPOSITORY = "alfloop-dev/odayplus"

    def pr_552(self) -> dict[str, object]:
        return {
            "number": 552,
            "state": "MERGED",
            "headRefOid": self.APPROVED_HEAD,
            "headRefName": f"task/{self.TASK_ID}",
            "baseRefName": "dev",
            "mergedAt": "2026-08-02T00:55:48Z",
            "mergeCommit": {"oid": self.MERGE_COMMIT},
            "url": "https://github.com/alfloop-dev/odayplus/pull/552",
            "statusCheckRollup": [
                {
                    "__typename": "CheckRun",
                    "name": "orchestrator",
                    "status": "COMPLETED",
                    "conclusion": "SUCCESS",
                },
                {
                    "__typename": "CheckRun",
                    "name": "product",
                    "status": "COMPLETED",
                    "conclusion": "SUCCESS",
                },
                {
                    "__typename": "StatusContext",
                    "context": "task-review-gate",
                    "state": "SUCCESS",
                },
            ],
        }

    def enforce_pr(self, pr_status: dict[str, object] | None, *, merge_on_target: bool = True) -> dict[str, object]:
        delivery: dict[str, object] = {}

        def fake_git(args: list[str], **kwargs: object) -> str:
            if args == ["fetch", "origin", "dev"]:
                return ""
            if args == ["rev-parse", "--verify", "origin/dev"]:
                return "dev-tip"
            raise AssertionError(f"unexpected git command: {args}")

        def fake_succeeds(args: list[str], **kwargs: object) -> bool:
            if args == ["merge-base", "--is-ancestor", self.APPROVED_HEAD, "origin/dev"]:
                return False
            if args == ["merge-base", "--is-ancestor", self.MERGE_COMMIT, "origin/dev"]:
                return merge_on_target
            raise AssertionError(f"unexpected git check: {args}")

        with (
            mock.patch.object(ai_status, "run_git_command", side_effect=fake_git),
            mock.patch.object(ai_status, "git_command_succeeds", side_effect=fake_succeeds),
            mock.patch.object(ai_status, "pull_request_status_for_branch", return_value=pr_status),
        ):
            ai_status.enforce_delivery_merged_gate(
                {"branch_workflow": {"dev_branch": "dev"}},
                delivery,
                repository_root=Path("/task-checkout"),
                repository_id="pantheon",
                branch=f"task/{self.TASK_ID}",
                remote_names=["origin"],
                approved_head=self.APPROVED_HEAD,
                repository_slug_value=self.REPOSITORY,
            )
        return delivery

    def test_pr_552_squash_topology_records_immutable_delivery_and_green_checks(self) -> None:
        delivery = self.enforce_pr(self.pr_552())

        self.assertFalse(delivery["head_merged_to_target"])
        self.assertTrue(delivery["merge_verified_via_pr"])
        self.assertEqual(delivery["pull_request"]["number"], 552)
        self.assertEqual(delivery["pull_request"]["head_sha"], self.APPROVED_HEAD)
        self.assertEqual(delivery["pull_request"]["merge_commit"], self.MERGE_COMMIT)
        self.assertEqual(delivery["ci_status"], "success")
        self.assertEqual([check["name"] for check in delivery["ci_checks"]], ["orchestrator", "product", "task-review-gate"])

    def test_pr_provenance_rejects_unmerged_closed_moved_wrong_task_and_wrong_base(self) -> None:
        cases = {
            "open": {"state": "OPEN"},
            "closed": {"state": "CLOSED"},
            "moved-head": {"headRefOid": "b" * 40},
            "wrong-task": {"headRefName": "task/OTHER-001"},
            "wrong-base": {"baseRefName": "main"},
            "missing-merge-time": {"mergedAt": ""},
            "missing-merge-commit": {"mergeCommit": None},
        }
        for label, mutation in cases.items():
            with self.subTest(label=label):
                pr_status = self.pr_552()
                pr_status.update(mutation)
                with self.assertRaisesRegex(SystemExit, "immutable approved-head PR provenance"):
                    self.enforce_pr(pr_status)

    def test_pr_provenance_rejects_unverifiable_network_and_merge_commit(self) -> None:
        with self.assertRaisesRegex(SystemExit, "Network and repository provenance fail closed"):
            self.enforce_pr(None)
        with self.assertRaisesRegex(SystemExit, "immutable approved-head PR provenance"):
            self.enforce_pr(self.pr_552(), merge_on_target=False)

    def test_pr_checks_reject_empty_red_pending_and_unknown_shapes(self) -> None:
        cases = {
            "empty": [],
            "red": [{"__typename": "CheckRun", "name": "product", "status": "COMPLETED", "conclusion": "FAILURE"}],
            "pending": [{"__typename": "CheckRun", "name": "product", "status": "IN_PROGRESS", "conclusion": ""}],
            "unknown": [{"__typename": "Mystery", "name": "product", "state": "SUCCESS"}],
        }
        for label, checks in cases.items():
            with self.subTest(label=label):
                pr_status = self.pr_552()
                pr_status["statusCheckRollup"] = checks
                with self.assertRaises(SystemExit):
                    self.enforce_pr(pr_status)

    def test_task_checkout_resolution_ignores_unrelated_canonical_writer_head(self) -> None:
        task_path = Path("/tmp/task-owned-checkout")
        worktrees = (
            "worktree /home/lupin/oday-plus-supervisor-live\n"
            "HEAD e496be62c47c45d758681b8a4d3abfae16f1c96d\n"
            "branch refs/heads/dev\n\n"
            f"worktree {task_path}\n"
            f"HEAD {self.APPROVED_HEAD}\n"
            f"branch refs/heads/task/{self.TASK_ID}\n\n"
        )

        def fake_git(args: list[str], **kwargs: object) -> str:
            if args == ["rev-parse", "--abbrev-ref", "HEAD"]:
                return "dev"
            if args == ["worktree", "list", "--porcelain"]:
                return worktrees
            raise AssertionError(f"unexpected git command: {args}")

        with mock.patch.object(ai_status, "run_git_command", side_effect=fake_git):
            checkout, branch = ai_status.task_delivery_checkout(Path("/home/lupin/oday-plus-supervisor-live"), self.TASK_ID)

        self.assertEqual(checkout, task_path)
        self.assertEqual(branch, f"task/{self.TASK_ID}")

    def test_done_finalizes_from_merged_pr_despite_post_merge_checkout_advance(self) -> None:
        task = {
            "id": self.TASK_ID,
            "owner": "Antigravity4",
            "reviewer": "Codex4",
            "status": "review_approved",
            "approved_head": self.APPROVED_HEAD,
            "artifacts": [],
        }

        POST_MERGE_DEV_HEAD = "80ba278623b8d4ad4ce81ea749a5aee030e5c18d"

        def fake_git(args: list[str], **kwargs: object) -> str:
            if args == ["rev-parse", "--abbrev-ref", "HEAD"]:
                return f"task/{self.TASK_ID}"
            if args == ["rev-parse", "HEAD"]:
                return POST_MERGE_DEV_HEAD
            if args == ["show", "-s", "--format=%s", self.APPROVED_HEAD]:
                return f"{self.TASK_ID}: seal done provenance"
            if args == ["show", "-s", "--format=%b", self.APPROVED_HEAD]:
                return f"LLM-Agent: Antigravity4\nTask-ID: {self.TASK_ID}\nReviewer: Codex4\n"
            if args == ["show", "-s", "--format=%an", self.APPROVED_HEAD]:
                return "Antigravity4"
            if args == ["show", "-s", "--format=%ae", self.APPROVED_HEAD]:
                return "antigravity4@example.com"
            if args == ["status", "--porcelain", "--untracked-files=all"]:
                return ""
            if args == ["remote"]:
                return "origin"
            if args == ["rev-parse", "--abbrev-ref", "--symbolic-full-name", "@{upstream}"]:
                return f"origin/task/{self.TASK_ID}"
            if args == ["rev-list", "--left-right", "--count", f"origin/task/{self.TASK_ID}...HEAD"]:
                return "0 0"
            if args == ["fetch", "origin", "dev"]:
                return ""
            if args == ["rev-parse", "--verify", "origin/dev"]:
                return POST_MERGE_DEV_HEAD
            raise AssertionError(f"unexpected git command: {args}")

        def fake_succeeds(args: list[str], **kwargs: object) -> bool:
            if args == ["merge-base", "--is-ancestor", self.APPROVED_HEAD, "origin/dev"]:
                return False
            if args == ["merge-base", "--is-ancestor", self.MERGE_COMMIT, "origin/dev"]:
                return True
            if args == ["merge-base", "--is-ancestor", self.MERGE_COMMIT, POST_MERGE_DEV_HEAD]:
                return True
            if args == ["merge-base", "--is-ancestor", self.APPROVED_HEAD, POST_MERGE_DEV_HEAD]:
                return True
            if args == ["merge-base", "--is-ancestor", POST_MERGE_DEV_HEAD, "origin/dev"]:
                return True
            raise AssertionError(f"unexpected git check: {args}")

        pr_status = self.pr_552()

        with (
            mock.patch.object(ai_status, "run_git_command", side_effect=fake_git),
            mock.patch.object(ai_status, "git_command_succeeds", side_effect=fake_succeeds),
            mock.patch.object(ai_status, "pull_request_status_for_branch", return_value=pr_status),
            mock.patch.object(ai_status, "repository_slug", return_value=self.REPOSITORY),
            mock.patch.object(ai_status, "git_remote_repository_slug", return_value=self.REPOSITORY),
        ):
            delivery = ai_status.collect_done_delivery_metadata(task, "Antigravity4", approved_head=self.APPROVED_HEAD)

        self.assertTrue(delivery["merge_verified_via_pr"])
        self.assertTrue(delivery["post_merge_checkout_advanced"])
        self.assertEqual(delivery["verified_head"], POST_MERGE_DEV_HEAD)
        self.assertEqual(delivery["approved_head"], self.APPROVED_HEAD)

    def test_done_finalizes_from_merged_pr_despite_post_merge_checkout_advance_with_explicit_recovery_branch(self) -> None:
        recovery_branch = f"recovery/{self.TASK_ID}"
        task = {
            "id": self.TASK_ID,
            "owner": "Antigravity4",
            "reviewer": "Codex4",
            "status": "review_approved",
            "approved_head": self.APPROVED_HEAD,
            "branch": recovery_branch,
            "artifacts": [],
        }

        POST_MERGE_DEV_HEAD = "80ba278623b8d4ad4ce81ea749a5aee030e5c18d"

        def fake_git(args: list[str], **kwargs: object) -> str:
            if args == ["rev-parse", "--abbrev-ref", "HEAD"]:
                return recovery_branch
            if args == ["rev-parse", "HEAD"]:
                return POST_MERGE_DEV_HEAD
            if args == ["show", "-s", "--format=%s", self.APPROVED_HEAD]:
                return f"{self.TASK_ID}: seal done provenance"
            if args == ["show", "-s", "--format=%b", self.APPROVED_HEAD]:
                return f"LLM-Agent: Antigravity4\nTask-ID: {self.TASK_ID}\nReviewer: Codex4\n"
            if args == ["show", "-s", "--format=%an", self.APPROVED_HEAD]:
                return "Antigravity4"
            if args == ["show", "-s", "--format=%ae", self.APPROVED_HEAD]:
                return "antigravity4@example.com"
            if args == ["status", "--porcelain", "--untracked-files=all"]:
                return ""
            if args == ["remote"]:
                return "origin"
            if args == ["rev-parse", "--abbrev-ref", "--symbolic-full-name", "@{upstream}"]:
                return f"origin/{recovery_branch}"
            if args == ["rev-list", "--left-right", "--count", f"origin/{recovery_branch}...HEAD"]:
                return "0 0"
            if args == ["fetch", "origin", "dev"]:
                return ""
            if args == ["rev-parse", "--verify", "origin/dev"]:
                return POST_MERGE_DEV_HEAD
            raise AssertionError(f"unexpected git command: {args}")

        def fake_succeeds(args: list[str], **kwargs: object) -> bool:
            if args == ["merge-base", "--is-ancestor", self.APPROVED_HEAD, "origin/dev"]:
                return False
            if args == ["merge-base", "--is-ancestor", self.MERGE_COMMIT, "origin/dev"]:
                return True
            if args == ["merge-base", "--is-ancestor", self.MERGE_COMMIT, POST_MERGE_DEV_HEAD]:
                return True
            if args == ["merge-base", "--is-ancestor", self.APPROVED_HEAD, POST_MERGE_DEV_HEAD]:
                return True
            if args == ["merge-base", "--is-ancestor", POST_MERGE_DEV_HEAD, "origin/dev"]:
                return True
            raise AssertionError(f"unexpected git check: {args}")

        pr_status = self.pr_552()
        pr_status["headRefName"] = recovery_branch

        with (
            mock.patch.object(ai_status, "run_git_command", side_effect=fake_git),
            mock.patch.object(ai_status, "git_command_succeeds", side_effect=fake_succeeds),
            mock.patch.object(ai_status, "pull_request_status_for_branch", return_value=pr_status),
            mock.patch.object(ai_status, "repository_slug", return_value=self.REPOSITORY),
            mock.patch.object(ai_status, "git_remote_repository_slug", return_value=self.REPOSITORY),
        ):
            delivery = ai_status.collect_done_delivery_metadata(task, "Antigravity4", approved_head=self.APPROVED_HEAD)

        self.assertTrue(delivery["merge_verified_via_pr"])
        self.assertTrue(delivery["post_merge_checkout_advanced"])
        self.assertEqual(delivery["branch"], recovery_branch)
        self.assertEqual(delivery["verified_head"], POST_MERGE_DEV_HEAD)
        self.assertEqual(delivery["approved_head"], self.APPROVED_HEAD)

    def test_git_clean_gate_ignores_only_exact_worker_seed_context(self) -> None:
        entries = [
            "?? AI_COLLABORATION_GUIDE.md",
            "?? ai-status.json",
            "?? .orchestrator/task-briefs/odp_operator_live_provenance_health_001.md",
            "?? .orchestrator/task-briefs/other-task.md",
            " M scripts/ai_status.py",
        ]

        owned, ignored = ai_status.split_task_owned_dirty_entries(entries, self.TASK_ID)

        self.assertEqual(ignored, entries[:3])
        self.assertEqual(owned, entries[3:])

    def test_collector_rejects_moved_or_dirty_task_checkout_even_if_env_disables_gates(self) -> None:
        task = {
            "id": self.TASK_ID,
            "owner": "Codex",
            "reviewer": "Codex8",
            "status": "review_approved",
            "approved_head": self.APPROVED_HEAD,
            "artifacts": [],
        }
        with (
            mock.patch.object(
                ai_status,
                "resolve_task_delivery_checkout",
                return_value={"checkout": Path("/task"), "branch": f"task/{self.TASK_ID}", "present": True},
            ),
            mock.patch.object(ai_status, "run_git_command", return_value="b" * 40),
        ):
            with self.assertRaisesRegex(SystemExit, "task-owned checkout HEAD"):
                ai_status.collect_done_delivery_metadata(task, "Codex")

        def fake_git(args: list[str], **kwargs: object) -> str:
            responses = {
                ("rev-parse", "HEAD"): self.APPROVED_HEAD,
                ("show", "-s", "--format=%s", self.APPROVED_HEAD): f"{self.TASK_ID}: bind E2E evidence",
                ("show", "-s", "--format=%b", self.APPROVED_HEAD): f"LLM-Agent: Codex\nTask-ID: {self.TASK_ID}\nReviewer: Codex8\n",
                ("show", "-s", "--format=%an", self.APPROVED_HEAD): "Codex",
                ("show", "-s", "--format=%ae", self.APPROVED_HEAD): "codex@example.com",
                ("status", "--porcelain", "--untracked-files=all"): " M scripts/ai_status.py",
            }
            key = tuple(args)
            if key not in responses:
                raise AssertionError(f"unexpected git command: {args}")
            return responses[key]

        disabled = {
            "TASK_REQUIRE_COMMIT_HASH": "false",
            "TASK_REQUIRE_GIT_CLEAN": "false",
            "TASK_REQUIRE_MERGED_PR": "false",
            "TASK_REQUIRE_SUBJECT_TASK_ID": "false",
            "TASK_COMMIT_REQUIRED_FIELDS": "Verified",
        }
        with (
            mock.patch.dict(os.environ, disabled, clear=False),
            mock.patch.object(
                ai_status,
                "resolve_task_delivery_checkout",
                return_value={"checkout": Path("/task"), "branch": f"task/{self.TASK_ID}", "present": True},
            ),
            mock.patch.object(ai_status, "run_git_command", side_effect=fake_git),
        ):
            with self.assertRaisesRegex(SystemExit, "task-owned git working tree is dirty"):
                ai_status.collect_done_delivery_metadata(task, "Codex")

    def test_collector_rejects_checkout_from_wrong_repository(self) -> None:
        task = {
            "id": self.TASK_ID,
            "owner": "Codex",
            "reviewer": "Codex8",
            "status": "review_approved",
            "approved_head": self.APPROVED_HEAD,
            "artifacts": [],
        }

        def fake_git(args: list[str], **kwargs: object) -> str:
            responses = {
                ("rev-parse", "HEAD"): self.APPROVED_HEAD,
                ("show", "-s", "--format=%s", self.APPROVED_HEAD): f"{self.TASK_ID}: bind E2E evidence",
                ("show", "-s", "--format=%b", self.APPROVED_HEAD): f"LLM-Agent: Codex\nTask-ID: {self.TASK_ID}\nReviewer: Codex8\n",
                ("show", "-s", "--format=%an", self.APPROVED_HEAD): "Codex",
                ("show", "-s", "--format=%ae", self.APPROVED_HEAD): "codex@example.com",
                ("status", "--porcelain", "--untracked-files=all"): "",
                ("remote",): "origin",
            }
            key = tuple(args)
            if key not in responses:
                raise AssertionError(f"unexpected git command: {args}")
            return responses[key]

        with (
            mock.patch.object(
                ai_status,
                "resolve_task_delivery_checkout",
                return_value={"checkout": Path("/task"), "branch": f"task/{self.TASK_ID}", "present": True},
            ),
            mock.patch.object(ai_status, "run_git_command", side_effect=fake_git),
            mock.patch.object(ai_status, "repository_slug", return_value=self.REPOSITORY),
            mock.patch.object(ai_status, "git_remote_repository_slug", return_value="attacker/wrong-repo"),
        ):
            with self.assertRaisesRegex(SystemExit, "does not match configured repository"):
                ai_status.collect_done_delivery_metadata(task, "Codex")

    def done_state(self) -> dict[str, object]:
        return {
            "agents": [],
            "tasks": [
                {
                    "id": self.TASK_ID,
                    "owner": "Codex7",
                    "reviewer": "Codex8",
                    "status": "review_approved",
                    "approved_head": self.APPROVED_HEAD,
                }
            ],
            "handoffs": [],
            "blockers": [],
        }

    def done_delivery(self, *, checkout_head: str | None = None, pr_head: str | None = None) -> dict[str, object]:
        return {
            "verified_head": checkout_head or self.APPROVED_HEAD,
            "pull_request": {
                "head_sha": pr_head or self.APPROVED_HEAD,
                "merge_commit": self.MERGE_COMMIT,
            },
        }

    def test_command_done_allows_deleted_remote_ref_after_merged_pr_provenance(self) -> None:
        state = self.done_state()
        registered_actor = {"AI_NAME": "Codex7", "AI_STATUS_EXTRA_AGENTS": "Codex7,Codex8"}
        with (
            mock.patch.dict(os.environ, registered_actor, clear=False),
            mock.patch.object(
                ai_status,
                "resolve_task_sha",
                side_effect=AssertionError("done must not require an ephemeral remote task ref"),
            ),
            mock.patch.object(ai_status, "collect_done_delivery_metadata", return_value=self.done_delivery()),
            mock.patch.object(ai_status, "archive_task_snapshot", return_value={"task_id": self.TASK_ID}),
            mock.patch.object(ai_status, "append_log"),
        ):
            ai_status.command_done(state, [self.TASK_ID, "done"])

        self.assertEqual(state["tasks"], [])

    def test_command_done_rejects_moved_checkout_or_pr_head(self) -> None:
        cases = {
            "checkout-moved": self.done_delivery(checkout_head="b" * 40),
            "pr-head-moved": self.done_delivery(pr_head="b" * 40),
            "pr-head-missing": {
                "verified_head": self.APPROVED_HEAD,
                "pull_request": {"merge_commit": self.MERGE_COMMIT},
            },
        }
        registered_actor = {"AI_NAME": "Codex7", "AI_STATUS_EXTRA_AGENTS": "Codex7,Codex8"}
        for label, delivery in cases.items():
            with self.subTest(label=label):
                with (
                    mock.patch.dict(os.environ, registered_actor, clear=False),
                    mock.patch.object(ai_status, "collect_done_delivery_metadata", return_value=delivery),
                ):
                    with self.assertRaisesRegex(SystemExit, "differs from reviewer-approved head"):
                        ai_status.command_done(self.done_state(), [self.TASK_ID, "done"])


class ArchiveWorkflowTests(unittest.TestCase):
    def setUp(self) -> None:
        self.state = {
            "agents": [
                {"name": "Codex", "capability_lane": [], "status": "idle", "current_task_ids": [], "branch": "", "next": "", "last_update": None},
                {"name": "Claude", "capability_lane": [], "status": "idle", "current_task_ids": [], "branch": "", "next": "", "last_update": None},
            ],
            "tasks": [
                {
                    "id": "REG-100",
                    "title": "Archived completion candidate",
                    "phase": "Epic X",
                    "owner": "Codex",
                    "reviewer": "Claude",
                    "status": "done",
                    "terminal_outcome": "completed",
                    "depends_on": [],
                    "artifacts": [],
                    "acceptance": [],
                    "next": "Completed",
                    "last_update": "2026-04-14T02:00:00Z",
                },
                {
                    "id": "REG-101",
                    "title": "Still active",
                    "phase": "Epic X",
                    "owner": "Codex",
                    "reviewer": "Claude",
                    "status": "todo",
                    "depends_on": ["REG-100"],
                    "artifacts": [],
                    "acceptance": [],
                    "next": "Waiting on archived dependency",
                    "last_update": "2026-04-14T02:00:00Z",
                },
            ],
            "handoffs": [
                {
                    "task_id": "REG-100",
                    "from": "Claude",
                    "to": "Codex",
                    "message": "Finalize complete",
                    "status": "done",
                    "created_at": "2026-04-14T01:50:00Z",
                }
            ],
            "blockers": [
                {
                    "task_id": "REG-100",
                    "owner": "Codex",
                    "waiting_for": "Claude",
                    "message": "Resolved blocker snapshot",
                    "status": "resolved",
                    "created_at": "2026-04-14T01:45:00Z",
                }
            ],
            "workload": {},
            "workload_summary": {},
        }

    def test_archive_migrate_moves_terminal_tasks_out_of_active_state(self) -> None:
        with (
            mock.patch.dict(os.environ, {"AI_NAME": "Codex"}, clear=False),
            mock.patch.object(ai_status, "archive_task_snapshot", return_value={"task_id": "REG-100"}) as archive_task_snapshot,
            mock.patch.object(ai_status, "rebuild_archive_index") as rebuild_archive_index,
        ):
            ai_status.command_archive_migrate(self.state, [])

        self.assertEqual([task["id"] for task in self.state["tasks"]], ["REG-101"])
        self.assertEqual(self.state["handoffs"], [])
        self.assertEqual(self.state["blockers"], [])
        archive_task = archive_task_snapshot.call_args.args[0]
        self.assertEqual(archive_task["id"], "REG-100")
        rebuild_archive_index.assert_called_once()

    def test_prune_archived_active_tasks_removes_duplicate_active_rows(self) -> None:
        def fake_archived_snapshot(task_id: str):
            return {"task_id": task_id} if task_id == "REG-100" else None

        with mock.patch.object(ai_status, "archived_task_snapshot", side_effect=fake_archived_snapshot):
            pruned = ai_status.prune_archived_active_tasks(self.state)

        self.assertEqual(pruned, ["REG-100"])
        self.assertEqual([task["id"] for task in self.state["tasks"]], ["REG-101"])
        self.assertEqual(self.state["handoffs"], [])
        self.assertEqual(self.state["blockers"], [])

    def test_reopen_rejects_archived_task(self) -> None:
        self.state["tasks"] = []
        with mock.patch.object(ai_status, "archived_task_snapshot", return_value={"task_id": "REG-100"}):
            with mock.patch.dict(os.environ, {"AI_NAME": "Codex"}, clear=False):
                with self.assertRaises(SystemExit) as exc_info:
                    ai_status.command_reopen(self.state, ["REG-100", "Resume work"])

        self.assertIn("archived", str(exc_info.exception))
        self.assertIn("follow-up", str(exc_info.exception))

    def test_show_reads_archive_snapshot(self) -> None:
        self.state["tasks"] = []
        snapshot = {
            "task_id": "REG-100",
            "archived_at": "2026-04-14T02:00:00Z",
            "terminal_outcome": "completed",
            "task": {
                "id": "REG-100",
                "status": "done",
                "title": "Archived completion candidate",
            },
        }
        with (
            mock.patch.object(ai_status, "archived_task_snapshot", return_value=snapshot),
            mock.patch("sys.stdout", new_callable=io.StringIO) as stdout,
        ):
            ai_status.command_show(self.state, ["REG-100"])

        rendered = stdout.getvalue()
        self.assertIn('"source": "archive"', rendered)
        self.assertIn('"task_id": "REG-100"', rendered)
        self.assertIn("ai-task-archive/tasks", rendered)


class SidecarTaskTests(unittest.TestCase):
    def setUp(self) -> None:
        self.state = {
            "agents": [
                {"name": "Codex", "capability_lane": [], "status": "idle", "current_task_ids": [], "branch": "", "next": "", "last_update": None},
                {"name": "Claude", "capability_lane": [], "status": "idle", "current_task_ids": [], "branch": "", "next": "", "last_update": None},
                {"name": "Gemini", "capability_lane": [], "status": "idle", "current_task_ids": [], "branch": "", "next": "", "last_update": None},
                {"name": "Copilot", "capability_lane": [], "status": "idle", "current_task_ids": [], "branch": "", "next": "", "last_update": None},
                {"name": "Helper", "capability_lane": [], "status": "idle", "current_task_ids": [], "branch": "", "next": "", "last_update": None},
            ],
            "tasks": [
                # The sidecar below intentionally declares this dependency;
                # keep the upstream task on the live board so the fixture
                # satisfies the canonical no-dangling graph rule.
                {"id": "PER-001", "status": "done", "depends_on": []},
            ],
            "handoffs": [],
            "blockers": [],
            "workload": {},
            "workload_summary": {},
        }

    def test_assign_supports_sidecar_metadata_from_env(self) -> None:
        env = {
            "AI_NAME": "Codex",
            "TASK_PHASE": "Phase 5: Persona and Application Surfaces",
            "TASK_TITLE": "Prepare APP-001 BFF handoff packet",
            "TASK_SUMMARY_ZH": "平行支援 APP-001，整理 BFF handoff materials。",
            "TASK_DEPENDS_ON": "PER-001",
            "TASK_ARTIFACTS": "support/sidecars/APP-001/APP-001-SIDECAR-BFF-HANDOFF.md",
            "TASK_CLASS": "sidecar",
            "TASK_HELPER_PARENT": "APP-001",
            "TASK_HELPER_KIND": "bff_handoff_packet",
            "TASK_AUTO_GENERATED": "true",
            "TASK_MUTATES_CANONICAL": "false",
            "TASK_AUTO_CREATED_BY": "supervisor-underutilization",
            "TASK_PRIORITY": "P1",
        }
        with (
            mock.patch.dict(os.environ, env, clear=False),
            mock.patch.object(
                ai_status,
                "configured_agent_names",
                return_value={"Codex", "Claude2", "Antigravity3"},
            ),
        ):
            # Owner/reviewer must be configured workers: Gemini and Copilot are
            # KNOWN_AGENTS leftovers the Supervisor cannot dispatch.
            ai_status.command_assign(self.state, ["APP-001-SIDECAR-BFF-HANDOFF", "Claude2", "Antigravity3"])

        task = ai_status.get_task(self.state, "APP-001-SIDECAR-BFF-HANDOFF")
        self.assertIsNotNone(task)
        self.assertEqual(task["task_class"], "sidecar")
        self.assertTrue(task["auto_generated"])
        self.assertEqual(task["helper_parent"], "APP-001")
        self.assertEqual(task["helper_kind"], "bff_handoff_packet")
        self.assertFalse(task["mutates_canonical"])
        self.assertEqual(task["auto_created_by"], "supervisor-underutilization")
        self.assertEqual(task["priority"], "P1")
        self.assertEqual(task["depends_on"], ["PER-001"])

    def test_display_task_title_marks_sidecar_parent(self) -> None:
        title = ai_status.display_task_title(
            {
                "title": "Prepare APP-001 BFF handoff packet",
                "task_class": "sidecar",
                "auto_generated": True,
                "helper_parent": "APP-001",
            }
        )

        self.assertEqual(title, "[Sidecar] [Auto] [Parent APP-001] Prepare APP-001 BFF handoff packet")


class AssignmentSourceDocumentTests(unittest.TestCase):
    def setUp(self) -> None:
        self.state = {
            "agents": [
                {"name": "Codex", "capability_lane": [], "status": "idle", "current_task_ids": [], "branch": "", "next": "", "last_update": None},
                {"name": "Claude", "capability_lane": [], "status": "idle", "current_task_ids": [], "branch": "", "next": "", "last_update": None},
            ],
            "tasks": [],
            "handoffs": [],
            "blockers": [],
            "workload": {},
            "workload_summary": {},
        }

    def _assign_with_source_docs(self, source_docs: object) -> None:
        env = {
            "AI_NAME": "Codex",
            "TASK_METADATA_JSON": json.dumps({"source_docs": source_docs}),
        }
        with (
            mock.patch.dict(os.environ, env, clear=False),
            mock.patch.object(ai_status, "configured_agent_names", return_value={"Codex", "Claude"}),
            mock.patch.object(
                ai_status,
                "status_runtime_config",
                return_value={
                    "paths": {"status_file": str(ai_status.STATUS_ROOT / "ai-status.json")}
                },
            ),
        ):
            ai_status.command_assign(self.state, ["ODP-SOURCE-DOC-001", "Codex", "Claude"])

    def test_invalid_source_doc_is_rejected_before_task_is_created(self) -> None:
        with self.assertRaises(SystemExit) as ctx:
            self._assign_with_source_docs(["docs/missing.md"])

        self.assertIn("missing source document", str(ctx.exception))
        self.assertEqual(self.state["tasks"], [])

    def test_mutable_http_source_doc_is_rejected_before_task_is_created(self) -> None:
        with self.assertRaises(SystemExit) as ctx:
            self._assign_with_source_docs(["https://github.com/alfloop-dev/odayplus/pull/123/files"])

        self.assertIn("mutable HTTP/PR", str(ctx.exception))
        self.assertEqual(self.state["tasks"], [])

    def test_directory_without_inventory_is_rejected_before_task_is_created(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            status_root = Path(tmpdir)
            (status_root / "docs").mkdir()
            with (
                mock.patch.object(ai_status, "STATUS_ROOT", status_root),
                mock.patch.object(
                    ai_status,
                    "status_runtime_config",
                    return_value={"paths": {"status_file": str(status_root / "ai-status.json")}},
                ),
            ):
                with self.assertRaises(SystemExit) as ctx:
                    self._assign_with_source_docs(["docs"])

            self.assertIn("directory without inventory manifest", str(ctx.exception))
            self.assertEqual(self.state["tasks"], [])

    def test_legacy_local_source_doc_is_accepted(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            status_root = Path(tmpdir)
            source = status_root / "docs" / "source.md"
            source.parent.mkdir()
            source.write_text("# source\n", encoding="utf-8")
            with (
                mock.patch.object(ai_status, "STATUS_ROOT", status_root),
                mock.patch.object(
                    ai_status,
                    "status_runtime_config",
                    return_value={"paths": {"status_file": str(status_root / "ai-status.json")}},
                ),
            ):
                self._assign_with_source_docs(["docs/source.md"])

            task = ai_status.get_task(self.state, "ODP-SOURCE-DOC-001")
            self.assertIsNotNone(task)
            self.assertEqual(task["source_docs"], ["docs/source.md"])


class AssignmentAuditReaderTests(unittest.TestCase):
    def setUp(self) -> None:
        tmpdir = tempfile.TemporaryDirectory(prefix="assignment-audit-reader-")
        self.addCleanup(tmpdir.cleanup)
        self.log_file = Path(tmpdir.name) / "activity.jsonl"
        patcher = mock.patch.object(ai_status, "LOG_FILE", self.log_file)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_missing_log_preserves_legacy_empty_history_but_strict_refuses(self) -> None:
        self.assertEqual(ai_status.load_logs(), [])
        with self.assertRaisesRegex(ValueError, "canonical activity log is missing"):
            ai_status.load_logs(strict=True)
        self.assertFalse(self.log_file.exists())

    def test_malformed_json_is_skipped_only_in_legacy_mode(self) -> None:
        entries = [{"type": "assign"}, {"type": "dispatch_preflight_blocked"}]
        content = json.dumps(entries[0]) + "\n\n{malformed-json\n" + json.dumps(entries[1]) + "\n"
        self.log_file.write_text(content, encoding="utf-8")
        with mock.patch("sys.stderr", new_callable=io.StringIO) as stderr:
            self.assertEqual(ai_status.load_logs(), entries)
        self.assertIn("skipping malformed ai-activity-log.jsonl line 3", stderr.getvalue())
        with self.assertRaisesRegex(ValueError, "malformed JSON in canonical activity log line 3"):
            ai_status.load_logs(strict=True)
        self.assertEqual(self.log_file.read_text(encoding="utf-8"), content)

    def test_io_errors_propagate_in_legacy_mode_and_are_chained_in_strict_mode(self) -> None:
        self.log_file.write_text('{"type": "assign"}\n', encoding="utf-8")
        error = PermissionError("canonical activity log is not readable")
        with mock.patch.object(Path, "read_text", side_effect=error):
            with self.assertRaises(PermissionError) as legacy:
                ai_status.load_logs()
            self.assertIs(legacy.exception, error)
            with self.assertRaisesRegex(ValueError, "canonical activity log is unreadable") as strict:
                ai_status.load_logs(strict=True)
            self.assertIs(strict.exception.__cause__, error)
        self.assertEqual(self.log_file.read_text(encoding="utf-8"), '{"type": "assign"}\n')

    def test_invalid_utf8_propagates_in_legacy_mode_and_fails_closed_in_strict_mode(self) -> None:
        content = b'{"type": "assign"}\n\xff\n'
        self.log_file.write_bytes(content)
        with self.assertRaises(UnicodeDecodeError):
            ai_status.load_logs()
        with self.assertRaisesRegex(ValueError, "canonical activity log is unreadable") as strict:
            ai_status.load_logs(strict=True)
        self.assertIsInstance(strict.exception.__cause__, UnicodeDecodeError)
        self.assertEqual(self.log_file.read_bytes(), content)


class AssignOptionalPinCorrectionTests(unittest.TestCase):
    TASK_ID = "ODP-G2-SCORING-READBACK-261025"
    VERIFICATION_DECLARATIONS = [
        "uv run --frozen --all-extras --python 3.12 pytest -q tests/contracts/test_g2_scoring_methodology_contract.py",
        "uv run --frozen --all-extras --python 3.12 pytest -q services/bff/tests/test_sites_router.py -k site_score",
        "npm --prefix web exec vitest run src/test/siteScoreBreakdownCard.test.tsx",
        "npm --prefix web run typecheck",
        "git diff --check",
    ]

    def setUp(self) -> None:
        self._tmpdir = tempfile.TemporaryDirectory(prefix="assign-optional-pin-")
        self.addCleanup(self._tmpdir.cleanup)
        self.base_dir = Path(self._tmpdir.name).resolve()
        self.origin_root = self.base_dir / "alfloop-dev" / "odayplus.git"
        self.status_root = self.base_dir / "repo"
        self.worktree_root = self.base_dir / "worktrees"
        self.origin_root.mkdir(parents=True)
        self.status_root.mkdir(parents=True)
        self.worktree_root.mkdir(parents=True)

        self._git(self.origin_root, "init", "--bare")
        self._git(self.status_root, "init")
        self._git(self.status_root, "config", "user.email", "test@odayplus.local")
        self._git(self.status_root, "config", "user.name", "Test Runner")
        self._git(self.status_root, "checkout", "-b", "dev")
        (self.status_root / "docs" / "contracts").mkdir(parents=True)
        doc_path = self.status_root / "docs" / "contracts" / "g2_scoring_methodology.md"
        doc_path.write_text("# G2 Scoring Methodology\n", encoding="utf-8")
        self._git(self.status_root, "add", ".")
        self._git(self.status_root, "commit", "-m", "Initial dev commit")
        self.base_sha = self._git(self.status_root, "rev-parse", "HEAD").strip()
        self._git(self.status_root, "remote", "add", "origin", str(self.origin_root))
        self._git(self.status_root, "push", "-u", "origin", "dev")

        self.config_payload = {
            "paths": {
                "status_file": "ai-status.json",
                "activity_log": "ai-activity-log.jsonl",
                "current_work": "current-work.md",
                "dashboard": "docs-site/index.html",
                "state_file": ".orchestrator/state.json",
                "event_queue": ".orchestrator/event-queue.jsonl",
                "approval_queue": ".orchestrator/approval-queue.json",
            },
            "worker_worktrees": {
                "root": str(self.worktree_root),
                "git_network_timeout_seconds": 5,
            },
            "coordination": {
                "enabled": True,
                "repositories": {
                    "pantheon": {
                        "repo": "alfloop-dev/odayplus",
                        "local_path": ".",
                        "default_branch": "dev",
                    },
                    "odayplus": {
                        "repo": "alfloop-dev/odayplus",
                        "local_path": ".",
                        "default_branch": "dev",
                    },
                },
            },
            "account_pools": {
                "codex_main": {"state": "healthy", "max_concurrent": 2},
                "codex_review": {"state": "healthy", "max_concurrent": 2},
                "pi_main": {"state": "healthy", "max_concurrent": 2},
                "claude_main": {"state": "healthy", "max_concurrent": 2},
            },
            "agents": {
                "codex": {
                    "display_name": "Codex",
                    "provider": "codex",
                    "account_pool": "codex_main",
                },
                "codex2": {
                    "display_name": "Codex2",
                    "provider": "codex",
                    "account_pool": "codex_review",
                },
                "pi": {
                    "display_name": "Pi",
                    "provider": "pi",
                    "account_pool": "pi_main",
                },
                "claude": {
                    "display_name": "Claude",
                    "provider": "claude",
                    "account_pool": "claude_main",
                },
            },
        }
        orch_dir = self.status_root / ".orchestrator"
        orch_dir.mkdir(parents=True, exist_ok=True)
        self.config_file = orch_dir / "config.json"
        self.config_file.write_text(
            json.dumps(self.config_payload, indent=2, ensure_ascii=False) + "\n",
            encoding="utf-8",
        )
        (orch_dir / "state.json").write_text(
            json.dumps(
                {
                    "version": 1,
                    "queue": {
                        "events": {
                            "evt-preflight-1": {
                                "status": "failed",
                                "error": (
                                    "Worker workspace preflight blocked: Cannot lease isolated "
                                    f"worker worktree for {self.TASK_ID}: failed to resolve worker base "
                                    f"(frozen_evidence_task_branch_unavailable:task/{self.TASK_ID})."
                                ),
                                "processed_at": "2026-10-25T18:42:41Z",
                            }
                        }
                    },
                    "workers": {},
                    "worker_worktrees": {"leases": {}, "handoff_blocks": {}},
                    "worker_worktree_lease_blocks": {},
                },
                indent=2,
                ensure_ascii=False,
            )
            + "\n",
            encoding="utf-8",
        )
        (orch_dir / "event-queue.jsonl").write_text("", encoding="utf-8")

        self._env_patcher = mock.patch.dict(
            os.environ,
            {
                "PANTHEON_STATUS_ROOT": str(self.status_root),
                "ORCH_STATUS_ROOT": str(self.status_root),
                "ORCH_CONFIG_PATH": str(self.config_file),
                "PANTHEON_CONFIG_PATH": str(self.config_file),
            },
            clear=False,
        )
        self._env_patcher.start()
        self.addCleanup(self._env_patcher.stop)

        self._saved_ai_paths = {
            name: getattr(ai_status, name) for name in _AI_STATUS_ROOT_ATTRIBUTES
        }
        self._saved_archive_paths = {
            name: getattr(task_archive, name) for name in _TASK_ARCHIVE_ROOT_ATTRIBUTES
        }
        self.addCleanup(self._restore_paths)

        ai_status.STATUS_ROOT = self.status_root
        ai_status.STATUS_FILE = self.status_root / "ai-status.json"
        ai_status.LOG_FILE = self.status_root / "ai-activity-log.jsonl"
        ai_status.CURRENT_WORK_FILE = self.status_root / "current-work.md"
        ai_status.DOCS_SITE_DIR = self.status_root / "docs-site"
        ai_status.CONFIG_FILE = self.config_file
        ai_status.STATUS_ROOT_CONFIG_LOCAL_FILE = orch_dir / "config.local.json"
        ai_status.PLANNING_STATE_FILE = orch_dir / "planning-state.json"
        ai_status.ORCHESTRATOR_STATE_FILE = orch_dir / "state.json"
        ai_status.APPROVAL_QUEUE_FILE = orch_dir / "approval-queue.json"
        ai_status.DASHBOARD_BUNDLE_FILE = self.status_root / "dashboard-bundle.json"

        task_archive.STATUS_ROOT = self.status_root
        task_archive.ARCHIVE_DIR = self.status_root / "ai-task-archive"
        task_archive.ARCHIVE_TASKS_DIR = task_archive.ARCHIVE_DIR / "tasks"
        task_archive.ARCHIVE_INDEX_FILE = task_archive.ARCHIVE_DIR / "index.json"
        ai_status.ARCHIVE_TASKS_DIR = task_archive.ARCHIVE_TASKS_DIR
        ai_status._MERGED_CONFIG_CACHE.clear()

        initial_state = {
            "project": "ODay Plus",
            "sprint": "Sprint 1",
            "objective": "Test optional pin correction",
            "updated_at": "2026-10-25T18:40:00Z",
            "agents": [],
            "tasks": [],
            "handoffs": [],
            "blockers": [],
        }
        ai_status.STATUS_FILE.write_text(
            json.dumps(initial_state, indent=2, ensure_ascii=False) + "\n",
            encoding="utf-8",
        )
        ai_status.LOG_FILE.write_text("", encoding="utf-8")

        self.initial_metadata = {
            "repository": "alfloop-dev/odayplus",
            "task_class": "product",
            "priority": "P1",
            "owned_paths": [
                "services/bff/src/oday_bff/routers/sites.py",
                "web/src/components/sites/SiteScoreBreakdownCard.tsx",
            ],
            "forbidden_paths": [
                ".orchestrator/supervisor.py",
                "ai-status.json",
            ],
            "frozen_evidence_base_sha": self.base_sha,
            "source_docs": ["docs/contracts/g2_scoring_methodology.md"],
            "implementation_contract": {
                "existing_entrypoint": "services/bff/src/oday_bff/routers/sites.py",
                "integration_mode": "extend_existing_sites_score_and_assumptions_readback_only",
            },
            "verification": list(self.VERIFICATION_DECLARATIONS),
            "no_live_operations": True,
        }
        with mock.patch.object(ai_status, "iso_now", return_value="2026-10-25T18:42:41Z"):
            self._run_assign(
                actor="Codex",
                task_id=self.TASK_ID,
                owner="Pi",
                reviewer="Codex2",
                title="G2標準配置接回既有SiteScore API與唯讀假設區",
                summary_zh="沿原 SiteScore GET 與原假設區讀回已確認 G2 標準配置；保留財務未知與所有權限／動作邊界",
                metadata=self.initial_metadata,
            )
        for idx in range(2):
            self._append_raw_log(
                {
                    "ts": f"2026-10-25T18:4{idx + 2}:41Z",
                    "agent": "Orchestrator",
                    "type": "wake_queued",
                    "task_id": self.TASK_ID,
                    "target_agent": "Pi",
                    "provider": "pi",
                    "queue_event_id": f"evt-preflight-{idx + 1}",
                    "message": "Wake-up queued for supervisor: owned_ready_dispatch",
                }
            )
            self._append_raw_log(
                {
                    "ts": f"2026-10-25T18:4{idx + 2}:42Z",
                    "agent": "Orchestrator",
                    "type": "dispatch_blocked_worktree_base",
                    "task_id": self.TASK_ID,
                    "workspace_task_id": self.TASK_ID,
                    "target_agent": "Pi",
                    "queue_event_id": f"evt-preflight-{idx + 1}",
                    "repository_id": "pantheon",
                    "default_branch": "dev",
                    "message": (
                        f"Cannot lease isolated worker worktree for {self.TASK_ID}: "
                        f"failed to resolve worker base (frozen_evidence_task_branch_unavailable:task/{self.TASK_ID})."
                    ),
                }
            )
            self._append_raw_log(
                {
                    "ts": f"2026-10-25T18:4{idx + 2}:42Z",
                    "agent": "Orchestrator",
                    "type": "dispatch_preflight_blocked",
                    "task_id": self.TASK_ID,
                    "target_agent": "Pi",
                    "provider": "pi",
                    "queue_event_id": f"evt-preflight-{idx + 1}",
                    "message": (
                        "Worker workspace preflight blocked: Cannot lease isolated worker "
                        f"worktree for {self.TASK_ID}: failed to resolve worker base "
                        f"(frozen_evidence_task_branch_unavailable:task/{self.TASK_ID})."
                    ),
                }
            )

    def _restore_paths(self) -> None:
        for name, value in self._saved_ai_paths.items():
            setattr(ai_status, name, value)
        for name, value in self._saved_archive_paths.items():
            setattr(task_archive, name, value)
        ai_status._MERGED_CONFIG_CACHE.clear()

    def _git(self, cwd: Path, *args: str) -> str:
        proc = subprocess.run(
            ["git", *args],
            cwd=cwd,
            capture_output=True,
            text=True,
            check=True,
        )
        return proc.stdout

    def _append_raw_log(self, entry: dict[str, Any]) -> None:
        with ai_status.LOG_FILE.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(entry, ensure_ascii=False) + "\n")

    def _run_assign(
        self,
        *,
        actor: str,
        task_id: str,
        owner: str,
        reviewer: str,
        metadata: dict[str, Any] | None = None,
        title: str | None = None,
        summary_zh: str | None = None,
        extra_env: dict[str, str] | None = None,
    ) -> int:
        env = {
            "AI_NAME": actor,
            "PANTHEON_STATUS_ROOT": str(self.status_root),
            "ORCH_STATUS_ROOT": str(self.status_root),
            "ORCH_CONFIG_PATH": str(self.config_file),
            "PANTHEON_CONFIG_PATH": str(self.config_file),
        }
        if metadata is not None:
            env["TASK_METADATA_JSON"] = json.dumps(metadata, ensure_ascii=False)
        if summary_zh is not None:
            env["TASK_SUMMARY_ZH"] = summary_zh
        if extra_env:
            env.update(extra_env)
        argv = ["ai_status.py", "assign", task_id, owner, reviewer]
        if title is not None:
            argv.append(title)
        cleaned_keys = (
            "TASK_METADATA_JSON",
            "TASK_TITLE",
            "TASK_SUMMARY_ZH",
            "TASK_DEPENDS_ON",
            "TASK_PHASE",
            "TASK_ARTIFACTS",
            "TASK_ACCEPTANCE",
            "TASK_BRANCH",
            "TASK_CLASS",
            "TASK_PRIORITY",
            "TASK_HELPER_PARENT",
            "TASK_HELPER_KIND",
            "TASK_AUTO_CREATED_BY",
            "TASK_AUTO_GENERATED",
            "TASK_MUTATES_CANONICAL",
            "TASK_SOURCE_DOCS",
        )
        with mock.patch.dict(os.environ, {}, clear=False):
            for key in cleaned_keys:
                os.environ.pop(key, None)
            os.environ.update(env)
            ai_status._MERGED_CONFIG_CACHE.clear()
            with mock.patch("sys.stdout", new_callable=io.StringIO):
                return ai_status.main(argv)

    def _assert_clear_refused(
        self,
        expected_substring: str,
        *,
        actor: str = "Codex",
        task_id: str | None = None,
        owner: str = "Pi",
        reviewer: str = "Codex2",
        metadata: dict[str, Any] | None = None,
        title: str | None = None,
        summary_zh: str | None = None,
        extra_env: dict[str, str] | None = None,
    ) -> None:
        status_before = ai_status.STATUS_FILE.read_text(encoding="utf-8")
        log_exists_before = ai_status.LOG_FILE.exists()
        log_before = ai_status.LOG_FILE.read_text(encoding="utf-8") if log_exists_before else None
        with self.assertRaises(SystemExit) as ctx:
            self._run_assign(
                actor=actor,
                task_id=task_id or self.TASK_ID,
                owner=owner,
                reviewer=reviewer,
                metadata={"frozen_evidence_base_sha": None} if metadata is None else metadata,
                title=title,
                summary_zh=summary_zh,
                extra_env=extra_env,
            )
        self.assertIn(expected_substring, str(ctx.exception))
        self.assertEqual(ai_status.STATUS_FILE.read_text(encoding="utf-8"), status_before)
        if log_exists_before:
            self.assertEqual(ai_status.LOG_FILE.read_text(encoding="utf-8"), log_before)
        else:
            self.assertFalse(ai_status.LOG_FILE.exists())

    def test_legitimate_newly_assigned_never_run_task_clears_optional_pin_and_restores_worker_base(self) -> None:
        from copy import deepcopy

        import worker_workspace
        from adapters.base import DeliveryRequest

        config = ai_status.status_runtime_config()
        orch_state = json.loads(ai_status.ORCHESTRATOR_STATE_FILE.read_text(encoding="utf-8"))
        task_before = deepcopy(ai_status.get_task(ai_status.load_state(), self.TASK_ID))
        self.assertIsNotNone(task_before)
        self.assertEqual(task_before.get("frozen_evidence_base_sha"), self.base_sha)

        pre_request = DeliveryRequest(
            agent_id="pi",
            provider="pi",
            delivery_mode="cli",
            message="Dispatch G2",
            task_id=self.TASK_ID,
            reason="owned_ready_dispatch",
            metadata={"task": deepcopy(task_before), "queue_event_id": "evt-preflight-1"},
        )
        ok_before, err_before = worker_workspace.prepare_worker_workspace(
            config,
            orch_state,
            pre_request,
            queue_event_id="evt-preflight-1",
            target_agent="Pi",
        )
        self.assertFalse(ok_before)
        self.assertIn(
            f"frozen_evidence_task_branch_unavailable:task/{self.TASK_ID}",
            err_before or "",
        )

        logs_before = ai_status.load_logs()
        rc = self._run_assign(
            actor="Codex",
            task_id=self.TASK_ID,
            owner="Pi",
            reviewer="Codex2",
            metadata={"frozen_evidence_base_sha": None},
        )
        self.assertEqual(rc, 0)

        state_after = ai_status.load_state()
        task_after = ai_status.get_task(state_after, self.TASK_ID)
        self.assertIsNotNone(task_after)
        self.assertNotIn("frozen_evidence_base_sha", task_after)
        self.assertEqual(task_after["id"], self.TASK_ID)
        self.assertEqual(task_after["owner"], "Pi")
        self.assertEqual(task_after["reviewer"], "Codex2")
        self.assertEqual(task_after["status"], "todo")
        self.assertEqual(task_after["task_class"], "product")
        self.assertEqual(task_after["next"], "Assignment created")
        self.assertEqual(task_after["source_docs"], self.initial_metadata["source_docs"])
        self.assertEqual(
            task_after["implementation_contract"],
            self.initial_metadata["implementation_contract"],
        )
        self.assertEqual(task_after["owned_paths"], self.initial_metadata["owned_paths"])
        self.assertEqual(task_after["forbidden_paths"], self.initial_metadata["forbidden_paths"])
        self.assertEqual(task_after["verification"], self.VERIFICATION_DECLARATIONS)

        logs_after = ai_status.load_logs()
        self.assertEqual(len(logs_after), len(logs_before) + 1)
        self.assertEqual(logs_after[:-1], logs_before)
        correction_log = logs_after[-1]
        self.assertEqual(correction_log["type"], "assign")
        self.assertEqual(correction_log["agent"], "Codex")
        self.assertEqual(correction_log["task_id"], self.TASK_ID)
        self.assertEqual(correction_log["previous_frozen_evidence_base_sha"], self.base_sha)
        self.assertIsNone(correction_log["frozen_evidence_base_sha"])
        self.assertEqual(correction_log["cleared_optional_pin"], "frozen_evidence_base_sha")
        self.assertIn(self.base_sha, correction_log["message"])

        post_request = DeliveryRequest(
            agent_id="pi",
            provider="pi",
            delivery_mode="cli",
            message="Dispatch G2 after optional pin removal",
            task_id=self.TASK_ID,
            reason="owned_ready_dispatch",
            metadata={"task": deepcopy(task_after), "queue_event_id": "evt-after-clear"},
        )
        ok_after, err_after = worker_workspace.prepare_worker_workspace(
            config,
            orch_state,
            post_request,
            queue_event_id="evt-after-clear",
            target_agent="Pi",
        )
        self.assertTrue(ok_after, msg=err_after)
        self.assertIsNone(err_after)
        self.assertNotIn("frozen_evidence_base_sha", post_request.metadata)
        self.assertEqual(post_request.metadata.get("base_sha"), self.base_sha)
        self.assertEqual(post_request.metadata.get("workspace_branch"), f"task/{self.TASK_ID}")

    def _reserve_unused_helper(self, *, claimed_at: str = "2026-10-25T20:39:00Z") -> dict[str, Any]:
        """Run the original native grant/CAS/audit, isolating fleet decisions only."""
        from contextlib import ExitStack
        from datetime import datetime

        import dispatch_engine
        import supervisor

        config = ai_status.status_runtime_config()
        config["ready_dispatcher"] = {
            "helper_execution_lease": {"enabled": True, "require_owner_saturated": False},
        }
        orch_state = json.loads(ai_status.ORCHESTRATOR_STATE_FILE.read_text(encoding="utf-8"))
        fixed_now = datetime.fromisoformat(claimed_at.replace("Z", "+00:00"))
        with ExitStack() as stack:
            # These advisory/recovery paths are unrelated to an initial todo;
            # none may call GitHub, providers, or an external status launcher.
            for name in (
                "repair_open_task_metadata", "repair_unsubmitted_review_tasks",
                "reassign_tasks_after_review_churn", "normalize_task_assignment_integrity",
                "normalize_mainline_task_assignment",
            ):
                stack.enter_context(mock.patch.object(supervisor, name, return_value=False))
            for name in (
                "reconcile_task_reality",
                "advance_approved_prs_to_merge", "recover_conflicted_review_prs",
                "recover_failed_ci_review_prs",
            ):
                stack.enter_context(mock.patch.object(dispatch_engine, name, return_value=False))
            stack.enter_context(mock.patch.object(supervisor, "agent_auto_dispatch_block_reason", return_value=None))
            stack.enter_context(mock.patch.object(supervisor, "agent_can_take_task", return_value=True))
            stack.enter_context(mock.patch.object(supervisor, "resolve_task_progress_head", return_value=None))
            # Real CAS writer is retained; no subprocess may launch a live CLI.
            stack.enter_context(mock.patch.object(supervisor, "sync_status_pipeline", return_value=True))
            clock = stack.enter_context(mock.patch.object(supervisor, "datetime", wraps=datetime))
            clock.now.return_value = fixed_now
            # Keep the real audit writer's second precision, independent of
            # the dispatcher's full-precision claim timestamps.
            audit_clock = stack.enter_context(mock.patch.object(ai_status.orchestrator_common, "datetime", wraps=datetime))
            audit_clock.now.return_value = fixed_now
            queue = stack.enter_context(mock.patch.object(supervisor, "queue_dispatch_event_safely", return_value=True))
            supervisor.dispatch_ready_tasks(config, orch_state, provider_report={}, agent_ids_override=["claude"])
            queue.assert_called_once()
            event = queue.call_args.args[1]
        self.assertEqual(event["reason"], "helper_claim_dispatch")
        task = ai_status.get_task(ai_status.load_state(), self.TASK_ID)
        self.assertEqual(task["helper_execution_lease"], event["task"]["helper_execution_lease"])
        self.assertEqual(task["helper_execution_lease"]["claimed_by"], "Claude")
        self.assertNotIn("run_id", task["helper_execution_lease"])
        return event

    def _release_unused_helper(self, *, released_at: str = "2026-10-25T21:11:00Z") -> None:
        from datetime import datetime

        import capacity_controller
        import supervisor

        config = ai_status.status_runtime_config()
        orch_state = json.loads(ai_status.ORCHESTRATOR_STATE_FILE.read_text(encoding="utf-8"))
        # The original capacity classifier, canonical CAS writer and native
        # release audit all run. Only derived-view subprocess sync is isolated.
        with (
            mock.patch.object(supervisor, "sync_status_pipeline", return_value=True),
            mock.patch.object(capacity_controller, "datetime", wraps=datetime) as clock,
            mock.patch.object(ai_status.orchestrator_common, "datetime", wraps=datetime) as audit_clock,
        ):
            clock.now.return_value = datetime.fromisoformat(released_at.replace("Z", "+00:00"))
            audit_clock.now.return_value = clock.now.return_value
            self.assertEqual(supervisor.release_dead_helper_claims(config, orch_state), (True, True))
        task = ai_status.get_task(ai_status.load_state(), self.TASK_ID)
        self.assertNotIn("helper_execution_lease", task)

    def test_native_unused_reservation_preserved_and_stale_snapshot_uses_current_dev(self) -> None:
        from copy import deepcopy
        from datetime import datetime

        import supervisor
        import worker_workspace
        from adapters.base import DeliveryRequest

        # The actual caller's earlier reservation was normally released; its
        # complete audit stays in place when the next reservation is made.
        self._reserve_unused_helper(claimed_at="2026-10-25T20:39:00.123456Z")
        self._release_unused_helper(released_at="2026-10-25T21:09:00.654321Z")
        event = self._reserve_unused_helper(claimed_at="2026-10-25T21:11:01.123456Z")
        routing = [e for e in ai_status.load_logs(strict=True) if e["type"].startswith("helper_claim_")]
        self.assertEqual([e["ts"] for e in routing], [
            "2026-10-25T20:39:00Z", "2026-10-25T21:09:00Z", "2026-10-25T21:11:01Z",
        ])
        self.assertEqual(routing[0]["lease_expires_at"], "2026-10-25T21:09:00.123456Z")
        self.assertEqual(event["task"]["helper_execution_lease"]["claimed_at"], "2026-10-25T21:11:01.123456Z")
        config = ai_status.status_runtime_config()
        orch_state = json.loads(ai_status.ORCHESTRATOR_STATE_FILE.read_text(encoding="utf-8"))
        before_state = ai_status.load_state()
        task_before = deepcopy(ai_status.get_task(before_state, self.TASK_ID))
        lease_bytes = json.dumps(task_before["helper_execution_lease"], ensure_ascii=False)
        request = DeliveryRequest(
            agent_id="claude", provider="claude", delivery_mode="cli", message="Dispatch original G2",
            task_id=self.TASK_ID, reason="helper_claim_dispatch",
            metadata={"task": deepcopy(task_before)},
        )
        queued_snapshot = {
            **event, "event_id": "evt-unused", "target_agent": "claude", "target_display_name": "Claude",
            "metadata": {"task": deepcopy(task_before)}, "event_key": "older-key-drift",
        }
        event_queue = self.status_root / ".orchestrator" / "event-queue.jsonl"
        event_queue.write_text(json.dumps(queued_snapshot) + "\n", encoding="utf-8")
        # Original lifecycle checks the live claim, then original workspace
        # preflight fails before any branch/worktree/process lease is created.
        # No claim/base/dispatch gate is replaced by a mock here.
        with (
            mock.patch.object(supervisor, "datetime", wraps=datetime) as clock,
            mock.patch.object(supervisor, "resolve_task_progress_head", return_value=None),
            mock.patch.object(supervisor, "build_request", return_value=request),
            mock.patch.object(supervisor, "agent_auto_dispatch_block_reason", return_value=None),
            mock.patch.object(supervisor, "select_dispatch_agent_id", return_value="claude"),
            mock.patch.object(supervisor, "start_worker_for_request", side_effect=AssertionError("must not launch")) as launch,
        ):
            clock.now.return_value = datetime.fromisoformat("2026-10-25T21:15:00+00:00")
            self.assertTrue(supervisor.worker_lifecycle.process_queue(config, orch_state, provider_report={}))
            launch.assert_not_called()
        record = orch_state["queue"]["events"]["evt-unused"]
        self.assertEqual(record["status"], "failed")
        self.assertIn("frozen_evidence_task_branch_unavailable", record["error"])
        self.assertNotIn("run_id", record)
        self.assertNotIn("lease_owner", record)
        self.assertEqual(orch_state["worker_worktrees"]["leases"], {})
        self.assertEqual(orch_state["workers"], {})
        self.assertFalse((self.worktree_root / "pantheon" / self.TASK_ID.lower()).exists())
        self.assertEqual(self._git(self.status_root, "branch", "--list", f"task/{self.TASK_ID}").strip(), "")
        ai_status.ORCHESTRATOR_STATE_FILE.write_text(json.dumps(orch_state), encoding="utf-8")
        logs_before = ai_status.load_logs(strict=True)
        self.assertEqual(self._run_assign(
            actor="Codex", task_id=self.TASK_ID, owner="Pi", reviewer="Codex2",
            metadata={"frozen_evidence_base_sha": None},
        ), 0)
        after_state = ai_status.load_state()
        task_after = ai_status.get_task(after_state, self.TASK_ID)
        self.assertEqual(json.dumps(task_after["helper_execution_lease"], ensure_ascii=False), lease_bytes)
        self.assertEqual(
            {k: v for k, v in task_before.items() if k not in {"last_update", "frozen_evidence_base_sha"}},
            {k: v for k, v in task_after.items() if k != "last_update"},
        )
        self.assertEqual(len(before_state["tasks"]), len(after_state["tasks"]))
        self.assertEqual(before_state["handoffs"], after_state["handoffs"])
        self.assertEqual(before_state["blockers"], after_state["blockers"])
        self.assertEqual(ai_status.load_logs(strict=True)[:-1], logs_before)
        # Pin and last_update do not cancel old events. The original live
        # claimant/generation/status/dependency/policy gate still decides.
        with (
            mock.patch.object(supervisor, "datetime", wraps=datetime) as clock,
            mock.patch.object(supervisor, "resolve_task_progress_head", return_value=None),
        ):
            clock.now.return_value = datetime.fromisoformat("2026-10-25T21:15:00+00:00")
            self.assertEqual(
                supervisor.ready_dispatch_signature(task_before, request.reason, {self.TASK_ID: task_before}),
                supervisor.ready_dispatch_signature(task_after, request.reason, {self.TASK_ID: task_after}),
            )
            self.assertIsNone(supervisor.stale_dispatch_skip_message(config, queued_snapshot, {self.TASK_ID: task_after}))
            foreign_event = deepcopy(queued_snapshot)
            foreign_event["target_display_name"] = "Codex"
            self.assertIn("another helper", supervisor.stale_dispatch_skip_message(config, foreign_event, {self.TASK_ID: task_after}) or "")
            old_generation = deepcopy(queued_snapshot)
            old_generation["metadata"]["task"]["helper_execution_lease"]["generation"] = 2
            self.assertIn("generation mismatch", supervisor.stale_dispatch_skip_message(config, old_generation, {self.TASK_ID: task_after}) or "")

        # Move dev so the stale snapshot's frozen SHA is visibly wrong. The
        # original prepare re-reads canonical even with that same old request.
        self._git(self.status_root, "commit", "--allow-empty", "-m", "Advance dev after reservation")
        current_dev = self._git(self.status_root, "rev-parse", "HEAD").strip()
        self._git(self.status_root, "push", "origin", "dev")
        self.assertNotEqual(current_dev, self.base_sha)
        ok, error = worker_workspace.prepare_worker_workspace(
            config, orch_state, request, queue_event_id="evt-unused", target_agent="Claude",
        )
        self.assertTrue(ok, msg=error)
        self.assertEqual(request.metadata["base_sha"], current_dev)
        self.assertNotIn("frozen_evidence_base_sha", request.metadata)
        self.assertEqual(request.metadata["task"]["frozen_evidence_base_sha"], self.base_sha)
        self.assertEqual(ai_status.get_task(ai_status.load_state(), self.TASK_ID), task_after)
        # An old Supervisor snapshot cannot restore the pin or replace a claim.
        self.assertFalse(supervisor.write_status_snapshot_if_current(config, before_state))
        self.assertEqual(ai_status.get_task(ai_status.load_state(), self.TASK_ID), task_after)

    def test_native_released_unused_routing_history_remains_correctable(self) -> None:
        self._reserve_unused_helper(claimed_at="2026-10-25T20:39:00.123456Z")
        self._release_unused_helper(released_at="2026-10-25T21:09:00.654321Z")
        routing = [e for e in ai_status.load_logs(strict=True) if e["type"].startswith("helper_claim_")]
        self.assertEqual(routing[-1]["ts"], "2026-10-25T21:09:00Z")
        self.assertEqual(routing[0]["lease_expires_at"], "2026-10-25T21:09:00.123456Z")
        before = ai_status.get_task(ai_status.load_state(), self.TASK_ID).copy()
        logs = ai_status.load_logs(strict=True)
        self.assertEqual(self._run_assign(
            actor="Codex", task_id=self.TASK_ID, owner="Pi", reviewer="Codex2",
            metadata={"frozen_evidence_base_sha": None},
        ), 0)
        after = ai_status.get_task(ai_status.load_state(), self.TASK_ID)
        self.assertEqual(
            {k: v for k, v in before.items() if k not in {"last_update", "frozen_evidence_base_sha"}},
            {k: v for k, v in after.items() if k != "last_update"},
        )
        self.assertEqual(ai_status.load_logs(strict=True)[:-1], logs)
        self.assertNotIn("helper_execution_lease", after)

    def test_refuses_run_bound_foreign_unknown_and_malformed_reservations_atomically(self) -> None:
        self._reserve_unused_helper()
        original = ai_status.STATUS_FILE.read_text(encoding="utf-8")
        mutations = [
            {"run_id": "actual-run"}, {"run_id": None}, {"unknown": "value"},
            {"original_owner": "Claude"}, {"claimed_by": "Codex2"},
            {"claimed_by": "UnregisteredWorker"}, {"claimed_by": "Human/Ops"},
            {"generation": True}, {"generation": "1"}, {"generation": 2},
            {"claimed_at": "bad"}, {"claimed_at": "2026-10-25T18:00:00Z"},
            {"claimed_at": "2026-10-25T20:39:01.123456Z"},
            {"lease_expires_at": "bad"}, {"reason": "manual-bypass"},
        ]
        for mutation in mutations:
            with self.subTest(mutation=mutation):
                state = json.loads(original)
                task = ai_status.get_task(state, self.TASK_ID)
                task["helper_execution_lease"].update(mutation)
                ai_status.save_state(state)
                self._assert_clear_refused("helper_execution_lease")
        ai_status.STATUS_FILE.write_text(original, encoding="utf-8")

        canonical_claim = json.loads(original)["tasks"][0]["helper_execution_lease"]
        incoming_metadata_cases: list[tuple[str, dict[str, Any]]] = [
            (
                "cannot mutate metadata field 'helper_execution_lease'",
                {"frozen_evidence_base_sha": None, "helper_execution_lease": {**canonical_claim, "generation": True}},
            ),
            (
                "cannot mutate metadata field 'helper_execution_lease'",
                {"frozen_evidence_base_sha": None, "helper_execution_lease": {**canonical_claim, "generation": 1.0}},
            ),
            (
                "cannot mutate metadata field 'helper_execution_lease'",
                {"frozen_evidence_base_sha": None, "helper_execution_lease": dict(canonical_claim)},
            ),
            (
                "cannot mutate priority during optional-pin correction",
                {"frozen_evidence_base_sha": None, "priority": "P1"},
            ),
            (
                "cannot mutate metadata field 'owned_paths'",
                {"frozen_evidence_base_sha": None, "owned_paths": list(self.initial_metadata["owned_paths"])},
            ),
        ]
        for expected_err, incoming_meta in incoming_metadata_cases:
            with self.subTest(incoming_meta=incoming_meta):
                self._assert_clear_refused(expected_err, metadata=incoming_meta)
                persisted_task = ai_status.get_task(ai_status.load_state(), self.TASK_ID)
                self.assertEqual(persisted_task["helper_execution_lease"], canonical_claim)
                self.assertIs(type(persisted_task["helper_execution_lease"]["generation"]), int)

    def test_refuses_partial_forged_or_run_marked_routing_audit_atomically(self) -> None:
        self._reserve_unused_helper()
        original_logs = ai_status.load_logs(strict=True)
        lease_idx = next(i for i, entry in enumerate(original_logs) if entry.get("type") == "helper_claim_leased")
        from copy import deepcopy

        variants = []
        variants.append([e for e in original_logs if e.get("type") != "helper_claim_leased"])
        for mutation in (
            {"agent": "Pi"}, {"owner": "Codex"}, {"claimed_by": "Pi"},
            {"claimed_by": "UnregisteredWorker"}, {"run_id": "run-1"},
            {"lease_expires_at": "bad"}, {"lease_expires_at": "2026-10-25T21:10:00Z"},
            {"message": "pretend reservation"},
        ):
            changed = deepcopy(original_logs)
            changed[lease_idx].update(mutation)
            variants.append(changed)
        variants.append(original_logs + [original_logs[lease_idx]])
        variants.append(original_logs + [{
            "ts": "2026-10-25T20:40:00Z", "agent": "Orchestrator", "task_id": self.TASK_ID,
            "type": "helper_claim_released",
            "message": "Helper execution lease released because its launched run is no longer live.",
        }])
        for logs in variants:
            with self.subTest(logs=logs[lease_idx:]):
                ai_status.LOG_FILE.write_text("".join(json.dumps(e) + "\n" for e in logs), encoding="utf-8")
                self._assert_clear_refused("helper")
        ai_status.LOG_FILE.write_text("".join(json.dumps(e) + "\n" for e in original_logs), encoding="utf-8")
        # A lease label with no matching canonical reservation is also not proof.
        state = ai_status.load_state()
        ai_status.get_task(state, self.TASK_ID).pop("helper_execution_lease")
        ai_status.save_state(state)
        self._assert_clear_refused("does not match complete canonical reservation audit")

    def test_fractional_expiry_does_not_allow_release_in_preceding_second(self) -> None:
        self._reserve_unused_helper(claimed_at="2026-10-25T20:39:00.123456Z")
        self._release_unused_helper(released_at="2026-10-25T21:09:00.654321Z")
        logs = ai_status.load_logs(strict=True)
        self.assertEqual(logs[-1]["type"], "helper_claim_released")
        logs[-1]["ts"] = "2026-10-25T21:08:59Z"
        ai_status.LOG_FILE.write_text("".join(json.dumps(e) + "\n" for e in logs), encoding="utf-8")
        self._assert_clear_refused("incomplete or non-native helper reservation audit")

    def test_unused_reservation_does_not_bypass_runtime_queue_worker_or_worktree_proof(self) -> None:
        self._reserve_unused_helper()
        original = ai_status.ORCHESTRATOR_STATE_FILE.read_text(encoding="utf-8")
        for queue_status in ("queued", "pending", "started", "completed", "accepted"):
            with self.subTest(queue_status=queue_status):
                orch = json.loads(original)
                orch["queue"]["events"]["evt-preflight-1"] = {"status": queue_status}
                ai_status.ORCHESTRATOR_STATE_FILE.write_text(json.dumps(orch), encoding="utf-8")
                self._assert_clear_refused("pending or active queue event")
        for worker_status in ("running", "completed", "failed"):
            with self.subTest(worker_status=worker_status):
                orch = json.loads(original)
                orch["workers"]["run-1"] = {"task_id": self.TASK_ID, "status": worker_status}
                ai_status.ORCHESTRATOR_STATE_FILE.write_text(json.dumps(orch), encoding="utf-8")
                self._assert_clear_refused("orchestrator worker record exists")
        orch = json.loads(original)
        orch["worker_worktrees"]["leases"][self.TASK_ID] = {"task_id": self.TASK_ID}
        ai_status.ORCHESTRATOR_STATE_FILE.write_text(json.dumps(orch), encoding="utf-8")
        self._assert_clear_refused("worker worktree lease exists")
        ai_status.ORCHESTRATOR_STATE_FILE.write_text(original, encoding="utf-8")
        branch_ref = f"refs/heads/task/{self.TASK_ID}"
        self._git(self.status_root, "update-ref", branch_ref, self.base_sha)
        self._assert_clear_refused("task branch ref already exists")
        self._git(self.status_root, "update-ref", "-d", branch_ref)
        event_queue = self.status_root / ".orchestrator" / "event-queue.jsonl"
        event_queue.write_text(json.dumps({"event_id": "pending-helper", "task_id": self.TASK_ID}) + "\n", encoding="utf-8")
        self._assert_clear_refused("pending or active dispatch event")
        event_queue.write_text("", encoding="utf-8")

    def test_ordinary_omitted_key_assign_preserves_existing_frozen_evidence_pin(self) -> None:
        rc = self._run_assign(
            actor="Codex",
            task_id=self.TASK_ID,
            owner="Pi",
            reviewer="Codex2",
            metadata={"priority": "P1"},
        )
        self.assertEqual(rc, 0)
        task = ai_status.get_task(ai_status.load_state(), self.TASK_ID)
        self.assertIsNotNone(task)
        self.assertEqual(task.get("frozen_evidence_base_sha"), self.base_sha)
        self.assertEqual(task.get("next"), "Ownership updated")

    def test_other_null_metadata_semantics_are_not_converted_to_deletion(self) -> None:
        state = ai_status.load_state()
        task = ai_status.get_task(state, self.TASK_ID)
        task["custom_optional_note"] = "keep-key-present"
        ai_status.save_state(state)

        self._assert_clear_refused(
            "null metadata value for 'custom_optional_note' is forbidden",
            metadata={"frozen_evidence_base_sha": None, "custom_optional_note": None},
        )
        self._assert_clear_refused(
            "cannot mutate priority during optional-pin correction",
            metadata={"frozen_evidence_base_sha": None, "priority": "P2"},
        )
        self._assert_clear_refused(
            "cannot mutate priority during optional-pin correction",
            metadata={"frozen_evidence_base_sha": None, "priority": "P1"},
        )
        self._assert_clear_refused(
            "cannot mutate metadata field 'owned_paths'",
            metadata={"frozen_evidence_base_sha": None, "owned_paths": ["other/path.py"]},
        )
        self._assert_clear_refused(
            "cannot mutate metadata field 'owned_paths'",
            metadata={"frozen_evidence_base_sha": None, "owned_paths": list(self.initial_metadata["owned_paths"])},
        )

        rc = self._run_assign(
            actor="Codex",
            task_id=self.TASK_ID,
            owner="Pi",
            reviewer="Codex2",
            metadata={"custom_optional_note": None},
        )
        self.assertEqual(rc, 0)
        updated_task = ai_status.get_task(ai_status.load_state(), self.TASK_ID)
        self.assertIn("custom_optional_note", updated_task)
        self.assertIsNone(updated_task["custom_optional_note"])
        self.assertEqual(updated_task.get("frozen_evidence_base_sha"), self.base_sha)

    def test_refuses_wrong_actor_wrong_owner_and_wrong_reviewer(self) -> None:
        self._assert_clear_refused(
            "actor Claude is not the proven original assigning actor (Codex)",
            actor="Claude",
        )
        self._assert_clear_refused(
            "owner (Claude) and reviewer (Codex2) must remain unchanged (Pi / Codex2)",
            owner="Claude",
        )
        self._assert_clear_refused(
            "owner (Pi) and reviewer (Claude) must remain unchanged (Pi / Codex2)",
            reviewer="Claude",
        )

    def test_refuses_new_task_clear_attempt_and_absent_or_already_cleared_pin(self) -> None:
        self._assert_clear_refused(
            "task does not exist on the active board (new-task clear attempts are forbidden)",
            task_id="ODP-NEVER-CREATED-261025",
        )

        rc = self._run_assign(
            actor="Codex",
            task_id=self.TASK_ID,
            owner="Pi",
            reviewer="Codex2",
            metadata={"frozen_evidence_base_sha": None},
        )
        self.assertEqual(rc, 0)
        self._assert_clear_refused("task has no prior frozen_evidence_base_sha pin to clear")

    def test_refuses_when_branch_worktree_worker_pending_dispatch_or_helper_lease_exists(self) -> None:
        branch_ref = f"refs/heads/task/{self.TASK_ID}"
        self._git(self.status_root, "update-ref", branch_ref, self.base_sha)
        try:
            self._assert_clear_refused("task branch ref already exists in git")
        finally:
            self._git(self.status_root, "update-ref", "-d", branch_ref)

        remote_ref = f"refs/remotes/origin/task/{self.TASK_ID}"
        self._git(self.status_root, "update-ref", remote_ref, self.base_sha)
        try:
            self._assert_clear_refused("task remote-tracking branch ref already exists in git")
        finally:
            self._git(self.status_root, "update-ref", "-d", remote_ref)

        config_original = self.config_file.read_text(encoding="utf-8")
        lane_branch_ref = f"refs/heads/lane/{self.TASK_ID}"
        lane_remote_ref = f"refs/remotes/origin/lane/{self.TASK_ID}"
        try:
            cfg_with_lane = json.loads(config_original)
            cfg_with_lane["branch_workflow"] = {"task_branch_prefix": "lane/"}
            self.config_file.write_text(
                json.dumps(cfg_with_lane, indent=2, ensure_ascii=False) + "\n",
                encoding="utf-8",
            )
            ai_status._MERGED_CONFIG_CACHE.clear()

            self._git(self.status_root, "update-ref", lane_branch_ref, self.base_sha)
            try:
                self._assert_clear_refused("task branch ref already exists in git (refs/heads/lane/")
            finally:
                self._git(self.status_root, "update-ref", "-d", lane_branch_ref)

            self._git(self.status_root, "update-ref", lane_remote_ref, self.base_sha)
            try:
                self._assert_clear_refused("task remote-tracking branch ref already exists in git (refs/remotes/origin/lane/")
            finally:
                self._git(self.status_root, "update-ref", "-d", lane_remote_ref)
        finally:
            self.config_file.write_text(config_original, encoding="utf-8")
            ai_status._MERGED_CONFIG_CACHE.clear()

        managed_wt_dir = self.worktree_root / "pantheon" / self.TASK_ID.lower()
        managed_wt_dir.mkdir(parents=True)
        try:
            self._assert_clear_refused("managed worktree directory exists on disk")
        finally:
            managed_wt_dir.rmdir()

        orch_original = ai_status.ORCHESTRATOR_STATE_FILE.read_text(encoding="utf-8")
        try:
            orch_with_lease = json.loads(orch_original)
            orch_with_lease["worker_worktrees"]["leases"][self.TASK_ID] = {
                "task_id": self.TASK_ID,
                "branch": f"task/{self.TASK_ID}",
                "path": str(managed_wt_dir),
            }
            ai_status.ORCHESTRATOR_STATE_FILE.write_text(
                json.dumps(orch_with_lease, ensure_ascii=False), encoding="utf-8"
            )
            self._assert_clear_refused("worker worktree lease exists")

            orch_with_worker = json.loads(orch_original)
            orch_with_worker["workers"]["pi-run-1"] = {
                "run_id": "pi-run-1",
                "task_id": self.TASK_ID,
                "status": "running",
            }
            ai_status.ORCHESTRATOR_STATE_FILE.write_text(
                json.dumps(orch_with_worker, ensure_ascii=False), encoding="utf-8"
            )
            self._assert_clear_refused("orchestrator worker record exists")

            orch_with_native_queue = json.loads(orch_original)
            orch_with_native_queue["queue"]["events"]["evt-preflight-2"] = {
                "attempt_count": 0,
                "status": "queued",
            }
            ai_status.ORCHESTRATOR_STATE_FILE.write_text(
                json.dumps(orch_with_native_queue, ensure_ascii=False), encoding="utf-8"
            )
            self._assert_clear_refused(
                "pending or active queue event 'evt-preflight-2' exists in orchestrator state"
            )
        finally:
            ai_status.ORCHESTRATOR_STATE_FILE.write_text(orch_original, encoding="utf-8")

        eq_path = self.status_root / ".orchestrator" / "event-queue.jsonl"
        eq_path.write_text(
            json.dumps(
                {
                    "event_id": "evt-pending-1",
                    "task_id": self.TASK_ID,
                    "reason": "owned_ready_dispatch",
                },
                ensure_ascii=False,
            )
            + "\n",
            encoding="utf-8",
        )
        try:
            self._assert_clear_refused("pending or active dispatch event (evt-pending-1) exists in event queue")
        finally:
            eq_path.write_text("", encoding="utf-8")

        state_original = ai_status.STATUS_FILE.read_text(encoding="utf-8")
        try:
            state = ai_status.load_state()
            task = ai_status.get_task(state, self.TASK_ID)
            task["helper_execution_lease"] = {
                "claimed_by": "Claude",
                "lease_expires_at": "2099-01-01T00:00:00Z",
            }
            ai_status.save_state(state)
            self._assert_clear_refused("helper_execution_lease")
        finally:
            ai_status.STATUS_FILE.write_text(state_original, encoding="utf-8")

    def test_refuses_original_writer_rotation_and_later_different_actor_reassign(self) -> None:
        state_original = ai_status.STATUS_FILE.read_text(encoding="utf-8")
        log_original = ai_status.LOG_FILE.read_text(encoding="utf-8")
        try:
            rotate_cfg = ai_status.status_runtime_config()
            rotate_cfg.setdefault("paths", {})["activity_log_rotate_bytes"] = 1
            with mock.patch.object(ai_status.orchestrator_common, "ROOT", self.status_root):
                ai_status.orchestrator_common.write_activity_log(
                    rotate_cfg,
                    {
                        "type": "wake_queued",
                        "task_id": self.TASK_ID,
                        "target_agent": "Pi",
                        "provider": "pi",
                        "queue_event_id": "evt-preflight-rotate",
                        "message": "Wake-up queued for supervisor: owned_ready_dispatch",
                    },
                )
            archive_dir = self.status_root / ".orchestrator" / "logs" / "activity-log-archive"
            self.assertTrue(list(archive_dir.glob("ai-activity-log-*.jsonl.gz")))

            self._assert_clear_refused(
                "no original assign audit entry found in canonical activity log",
                actor="Codex",
            )
            self._assert_clear_refused(
                "no original assign audit entry found in canonical activity log",
                actor="Claude",
            )

            rc = self._run_assign(
                actor="Claude",
                task_id=self.TASK_ID,
                owner="Pi",
                reviewer="Codex2",
            )
            self.assertEqual(rc, 0)
            reassigned_task = ai_status.get_task(ai_status.load_state(), self.TASK_ID)
            self.assertEqual(reassigned_task.get("next"), "Ownership updated")
            self.assertEqual(reassigned_task.get("frozen_evidence_base_sha"), self.base_sha)

            self._assert_clear_refused(
                "only a pristine initial assignment ('Assignment created') can be corrected",
                actor="Claude",
            )
            self._assert_clear_refused(
                "only a pristine initial assignment ('Assignment created') can be corrected",
                actor="Codex",
            )

            state = ai_status.load_state()
            task = ai_status.get_task(state, self.TASK_ID)
            task["next"] = "Assignment created"
            ai_status.save_state(state)
            self._assert_clear_refused(
                "initial creation assign audit entry is missing or rotated",
                actor="Claude",
            )
        finally:
            ai_status.STATUS_FILE.write_text(state_original, encoding="utf-8")
            ai_status.LOG_FILE.write_text(log_original, encoding="utf-8")

    def test_refuses_prior_execution_or_verification_evidence_or_receipts(self) -> None:
        state_original = ai_status.STATUS_FILE.read_text(encoding="utf-8")
        log_original = ai_status.LOG_FILE.read_text(encoding="utf-8")

        try:
            state = ai_status.load_state()
            task = ai_status.get_task(state, self.TASK_ID)
            task["status"] = "in_progress"
            ai_status.save_state(state)
            self._assert_clear_refused("task status must be 'todo'")
        finally:
            ai_status.STATUS_FILE.write_text(state_original, encoding="utf-8")

        try:
            self._append_raw_log(
                {
                    "ts": "2026-10-25T18:45:00Z",
                    "agent": "Pi",
                    "type": "start",
                    "task_id": self.TASK_ID,
                    "message": "Started work",
                }
            )
            self._assert_clear_refused("canonical activity log records post-assignment activity ('start')")
        finally:
            ai_status.LOG_FILE.write_text(log_original, encoding="utf-8")

        try:
            state = ai_status.load_state()
            task = ai_status.get_task(state, self.TASK_ID)
            task["verification"] = [{"command": "pytest", "exit_code": 0, "passed": True}]
            ai_status.save_state(state)
            self._assert_clear_refused("verification field must contain only declared command strings")
        finally:
            ai_status.STATUS_FILE.write_text(state_original, encoding="utf-8")

        ev_dir = self.status_root / ".orchestrator" / "evidence"
        ev_dir.mkdir(parents=True, exist_ok=True)
        slug = ai_status.orchestrator_common.verification_evidence.receipt_slug(self.TASK_ID)
        receipt_path = ev_dir / f"verification-receipt-{slug}-deadbeef.json"
        receipt_path.write_text(
            json.dumps({"kind": "verification_receipt", "task_id": self.TASK_ID}),
            encoding="utf-8",
        )
        try:
            self._assert_clear_refused("verification receipt")
        finally:
            receipt_path.unlink(missing_ok=True)

    def test_refuses_review_approval_pr_reopens_and_human_continuation_history(self) -> None:
        state_original = ai_status.STATUS_FILE.read_text(encoding="utf-8")
        mutations: list[tuple[str, Any, str]] = [
            ("pr_number", 1500, "pr_number"),
            ("pr_url", "https://github.com/alfloop-dev/odayplus/pull/1500", "pr_url"),
            ("review_submission", {"pr_number": 1500, "remote_sha": self.base_sha}, "review_submission"),
            ("approved_head", self.base_sha, "approved_head"),
            ("last_approved_head", self.base_sha, "last_approved_head"),
            ("review_reopen_count", 1, "review_reopen_count"),
            ("review_reopen_history", [{"count": 1, "by": "Codex2"}], "review_reopen_history"),
            ("last_reopened_at", "2026-10-25T18:50:00Z", "last_reopened_at"),
            ("human_continuation_approval", {"approval_id": "app-1", "status": "issued"}, "human_continuation_approval"),
            ("human_continuation_approval_history", [{"approval_id": "app-0"}], "human_continuation_approval_history"),
            ("blocker_provenance", {"record_id": "bp-1"}, "blocker_provenance"),
            ("blocker_provenance_history", [{"record_id": "bp-0"}], "blocker_provenance_history"),
        ]
        for field_name, field_value, expected_err in mutations:
            with self.subTest(field=field_name):
                try:
                    state = ai_status.load_state()
                    task = ai_status.get_task(state, self.TASK_ID)
                    task[field_name] = field_value
                    ai_status.save_state(state)
                    self._assert_clear_refused(expected_err)
                finally:
                    ai_status.STATUS_FILE.write_text(state_original, encoding="utf-8")

        try:
            state = ai_status.load_state()
            state["handoffs"].append(
                {
                    "task_id": self.TASK_ID,
                    "from": "Pi",
                    "to": "Codex2",
                    "message": "Ready for review",
                    "status": "pending",
                    "created_at": "2026-10-25T18:50:00Z",
                }
            )
            ai_status.save_state(state)
            self._assert_clear_refused("task has handoff history")
        finally:
            ai_status.STATUS_FILE.write_text(state_original, encoding="utf-8")

        try:
            state = ai_status.load_state()
            state["blockers"].append(
                {
                    "task_id": self.TASK_ID,
                    "owner": "Pi",
                    "waiting_for": "Codex",
                    "message": "Blocked",
                    "status": "resolved",
                    "created_at": "2026-10-25T18:50:00Z",
                }
            )
            ai_status.save_state(state)
            self._assert_clear_refused("task has blocker history")
        finally:
            ai_status.STATUS_FILE.write_text(state_original, encoding="utf-8")

    def test_refuses_when_evidence_proof_is_missing_or_corrupted(self) -> None:
        self.assertFalse(hasattr(ai_status, "_load_strict_activity_logs_for_pin_removal"))
        log_original = ai_status.LOG_FILE.read_text(encoding="utf-8")
        try:
            ai_status.LOG_FILE.unlink()
            self.assertEqual(ai_status.load_logs(), [])
            with self.assertRaisesRegex(ValueError, "canonical activity log is missing"):
                ai_status.load_logs(strict=True)
            self._assert_clear_refused("canonical activity log is missing")
        finally:
            ai_status.LOG_FILE.write_text(log_original, encoding="utf-8")

        try:
            ai_status.LOG_FILE.write_text("", encoding="utf-8")
            self._assert_clear_refused("no original assign audit entry found in canonical activity log")
        finally:
            ai_status.LOG_FILE.write_text(log_original, encoding="utf-8")

        try:
            ai_status.LOG_FILE.write_text(log_original + "{malformed-json\n", encoding="utf-8")
            with mock.patch("sys.stderr", new_callable=io.StringIO):
                tolerant_entries = ai_status.load_logs()
            self.assertGreaterEqual(len(tolerant_entries), 1)
            with self.assertRaisesRegex(ValueError, "malformed JSON in canonical activity log"):
                ai_status.load_logs(strict=True)
            self._assert_clear_refused("malformed JSON in canonical activity log")
        finally:
            ai_status.LOG_FILE.write_text(log_original, encoding="utf-8")

        try:
            ai_status.LOG_FILE.write_text(log_original + "[]\n", encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "non-object entry in canonical activity log"):
                ai_status.load_logs(strict=True)
            self._assert_clear_refused("non-object entry in canonical activity log")
        finally:
            ai_status.LOG_FILE.write_text(log_original, encoding="utf-8")

        orch_original = ai_status.ORCHESTRATOR_STATE_FILE.read_text(encoding="utf-8")
        try:
            ai_status.ORCHESTRATOR_STATE_FILE.unlink()
            self._assert_clear_refused("orchestrator runtime state is missing")
        finally:
            ai_status.ORCHESTRATOR_STATE_FILE.write_text(orch_original, encoding="utf-8")

        try:
            ai_status.ORCHESTRATOR_STATE_FILE.write_text("", encoding="utf-8")
            self._assert_clear_refused("orchestrator runtime state is empty or truncated")

            ai_status.ORCHESTRATOR_STATE_FILE.write_text("{}\n", encoding="utf-8")
            self._assert_clear_refused("orchestrator runtime state must be a non-empty JSON object")

            for missing_key, expected_err in (
                ("workers", "orchestrator workers table is missing or malformed"),
                ("worker_worktrees", "orchestrator worker_worktrees state is missing or malformed"),
                ("worker_worktree_lease_blocks", "orchestrator worker_worktree_lease_blocks table is missing or malformed"),
                ("queue", "orchestrator queue state is missing or malformed"),
            ):
                truncated_state = json.loads(orch_original)
                truncated_state.pop(missing_key, None)
                ai_status.ORCHESTRATOR_STATE_FILE.write_text(
                    json.dumps(truncated_state, ensure_ascii=False), encoding="utf-8"
                )
                self._assert_clear_refused(expected_err)

            no_leases_state = json.loads(orch_original)
            no_leases_state["worker_worktrees"].pop("leases", None)
            ai_status.ORCHESTRATOR_STATE_FILE.write_text(
                json.dumps(no_leases_state, ensure_ascii=False), encoding="utf-8"
            )
            self._assert_clear_refused("orchestrator worktree leases table is missing or malformed")

            no_hb_state = json.loads(orch_original)
            no_hb_state["worker_worktrees"].pop("handoff_blocks", None)
            ai_status.ORCHESTRATOR_STATE_FILE.write_text(
                json.dumps(no_hb_state, ensure_ascii=False), encoding="utf-8"
            )
            self._assert_clear_refused("orchestrator worktree handoff_blocks table is missing or malformed")

            no_events_state = json.loads(orch_original)
            no_events_state["queue"].pop("events", None)
            ai_status.ORCHESTRATOR_STATE_FILE.write_text(
                json.dumps(no_events_state, ensure_ascii=False), encoding="utf-8"
            )
            self._assert_clear_refused("orchestrator queue events table is missing or malformed")
        finally:
            ai_status.ORCHESTRATOR_STATE_FILE.write_text(orch_original, encoding="utf-8")

        eq_path = self.status_root / ".orchestrator" / "event-queue.jsonl"
        eq_original = eq_path.read_text(encoding="utf-8")
        try:
            eq_path.unlink()
            self._assert_clear_refused("event queue file is missing")
        finally:
            eq_path.write_text(eq_original, encoding="utf-8")

        with mock.patch.object(
            ai_status,
            "resolve_task_repository",
            return_value=mock.Mock(resolved=False, root=None, error="repository_checkout_unavailable"),
        ):
            self._assert_clear_refused("task repository checkout is unavailable")


class HumanOpsAgentTests(unittest.TestCase):
    def test_human_gate_can_belong_to_human_ops_without_blocking_worker(self) -> None:
        state = {
            "agents": [
                {"name": "Claude", "capability_lane": [], "status": "idle", "current_task_ids": [], "branch": "", "next": "", "last_update": None},
                {"name": "Codex", "capability_lane": [], "status": "idle", "current_task_ids": [], "branch": "", "next": "", "last_update": None},
            ],
            "tasks": [
                {
                    "id": "PROD-WRITES-001-V2",
                    "title": "Enable production real writes",
                    "phase": "Phase 8 / EPIC-LIVE-GATE",
                    "owner": "human/ops",
                    "reviewer": "Codex",
                    "status": "blocked",
                    "waiting_for": "ops",
                    "depends_on": [],
                    "artifacts": [],
                    "acceptance": ["Human risk-owner + operator signoff"],
                    "next": "Awaiting risk-owner and operator signoff",
                    "last_update": "2026-06-01T00:00:00Z",
                    "task_class": "human_gate",
                    "non_dispatchable": True,
                    "allowed_workers": [],
                }
            ],
            "handoffs": [],
            "blockers": [
                {
                    "task_id": "PROD-WRITES-001-V2",
                    "owner": "human/ops",
                    "waiting_for": "ops",
                    "message": "Awaiting risk-owner and operator signoff",
                    "status": "open",
                    "created_at": "2026-06-01T00:00:00Z",
                }
            ],
            "workload": {},
            "workload_summary": {},
        }

        ai_status.validate_state(state)
        ai_status.recompute_agents(state)
        ai_status.recompute_workload(state)

        task = ai_status.get_task(state, "PROD-WRITES-001-V2")
        self.assertEqual(task["owner"], "Human/Ops")
        self.assertEqual(task["waiting_for"], "Human/Ops")
        self.assertEqual(state["blockers"][0]["owner"], "Human/Ops")
        self.assertEqual(state["blockers"][0]["waiting_for"], "Human/Ops")

        human_ops = ai_status.get_agent(state, "Human/Ops")
        self.assertEqual(human_ops["status"], "blocked")
        self.assertEqual(human_ops["current_task_ids"], ["PROD-WRITES-001-V2"])
        self.assertEqual(ai_status.get_agent(state, "Claude")["status"], "idle")
        self.assertNotIn("workload", state)
        self.assertEqual(state["workload_summary"]["Human/Ops"]["blocked"], 1)


class RuntimeWorkerLivenessTests(unittest.TestCase):
    def test_pid_is_alive_rejects_zombie_processes(self) -> None:
        with mock.patch.object(ai_status, "proc_pid_state", return_value="Z"):
            self.assertFalse(ai_status.pid_is_alive(1234))

    def test_normalize_runtime_workers_marks_zombie_running_worker_stale(self) -> None:
        state = {
            "tasks": [
                {
                    "id": "TASK-001",
                    "title": "Review stale runtime",
                    "summary_zh": "確認 zombie worker 不會被 dashboard 當成 live。",
                    "owner": "Codex",
                    "reviewer": "Gemini2",
                    "status": "review_approved",
                    "depends_on": [],
                    "next": "Owner finalize",
                    "last_update": "2026-05-17T11:00:00Z",
                }
            ]
        }
        orchestrator_state = {
            "workers": {
                "gemini2-run": {
                    "task_id": "TASK-001",
                    "provider": "gemini2",
                    "logical_agent_id": "gemini2",
                    "status": "running",
                    "pid": 1234,
                    "last_event_at": "2026-05-17T11:03:15Z",
                    "request_snapshot": {"reason": "review_ready_dispatch"},
                }
            }
        }

        with mock.patch.object(ai_status, "proc_pid_state", return_value="Z"):
            workers = ai_status.normalize_runtime_workers(state, orchestrator_state)

        self.assertEqual(workers[0]["bucket"], "stale")
        self.assertFalse(workers[0]["is_live_runtime"])
        self.assertFalse(workers[0]["pid_alive"])
        self.assertEqual(workers[0]["pid_state"], "Z")


class PortableStateRenderingTests(unittest.TestCase):
    def test_default_canonical_document_layers_exclude_review_and_session_records(self) -> None:
        layers = ai_status.default_canonical_document_layers()
        flattened = ai_status.flatten_canonical_document_layers(layers)

        self.assertIn("DOCUMENT_AUTHORITY_AND_RECORD_BOUNDARY.md", flattened)
        self.assertIn("WORKBENCH_DELIVERY_BACKLOG.md", flattened)
        self.assertIn("DELIVERY_CLOSURE_AND_LOOP_STATES.md", flattened)
        self.assertIn("EXECUTION_PROOF_AND_MATURITY_LEVELS.md", flattened)
        self.assertNotIn("docs/reviews/2026-04-17-next-wave-implementation-plan.md", flattened)
        self.assertNotIn(
            "docs/02-architecture/consensus/sessions/phase6-2026-04-16-oss-ecosystem-closure/README.md",
            flattened,
        )

    def test_sync_canonical_document_metadata_migrates_current_work_to_derived_layer(self) -> None:
        state = {
            "canonical_document_layers": {
                "L0 Collaboration & State": [
                    "AI_COLLABORATION_GUIDE.md",
                    "ai-status.json",
                    "ai-activity-log.jsonl",
                    "current-work.md",
                ],
                "L1 Runtime & Dashboard": [
                    "docs-site/index.html",
                ],
            }
        }

        ai_status.sync_canonical_document_metadata(state)

        self.assertEqual(
            state["canonical_document_layers"]["L0 Collaboration & State"],
            [
                "AI_COLLABORATION_GUIDE.md",
                "ai-status.json",
                "ai-activity-log.jsonl",
            ],
        )
        self.assertEqual(
            state["canonical_document_layers"]["L0.5 Derived Narrative"],
            ["current-work.md"],
        )

    def test_sync_canonical_document_metadata_backfills_new_default_l2_documents(self) -> None:
        state = {
            "canonical_document_layers": {
                "L0 Collaboration & State": [
                    "AI_COLLABORATION_GUIDE.md",
                    "ai-status.json",
                    "ai-activity-log.jsonl",
                ],
                "L0.5 Derived Narrative": [
                    "current-work.md",
                ],
                "L2 Planning & Execution": [
                    "CANONICAL_DOCUMENT_MAP.md",
                    "DOCUMENT_AUTHORITY_AND_RECORD_BOUNDARY.md",
                    "ROADMAP.md",
                    "DEVELOPMENT_WORKBREAKDOWN.md",
                    "OSS_INTEGRATION_CHECKLIST.md",
                ],
            }
        }

        ai_status.sync_canonical_document_metadata(state)

        self.assertIn(
            "WORKBENCH_DELIVERY_BACKLOG.md",
            state["canonical_document_layers"]["L2 Planning & Execution"],
        )
        self.assertIn(
            "DELIVERY_CLOSURE_AND_LOOP_STATES.md",
            state["canonical_document_layers"]["L2 Planning & Execution"],
        )
        self.assertIn(
            "EXECUTION_PROOF_AND_MATURITY_LEVELS.md",
            state["canonical_document_layers"]["L2 Planning & Execution"],
        )

    def test_build_onboarding_prompt_follows_state_canonical_files(self) -> None:
        state = {
            "canonical_document_layers": {
                "L0 Collaboration & State": [
                    "AI_COLLABORATION_GUIDE.md",
                    "ai-status.json",
                    "ai-activity-log.jsonl",
                ],
                "L0.5 Derived Narrative": [
                    "current-work.md",
                ],
                "L1 Runtime & Dashboard": [
                    "docs-site/index.html",
                ],
            }
        }

        prompt = ai_status.build_onboarding_prompt(state)

        self.assertIn("Read AI_COLLABORATION_GUIDE.md, ai-status.json", prompt)
        self.assertIn("Use current-work.md as a human summary only", prompt)
        self.assertIn("Use ai-activity-log.jsonl only when you need targeted recent history.", prompt)
        self.assertIn("TARGET_ARCHITECTURE.md", prompt)

    def test_write_current_work_uses_generic_delivery_sections(self) -> None:
        state = {
            "updated_at": "2026-04-10T00:00:00Z",
            "objective": "Stand up a portable delivery system.",
            "sprint": "2026-04-10-bootstrap",
            "canonical_document_layers": {
                "L0 Collaboration & State": [
                    "AI_COLLABORATION_GUIDE.md",
                    "ai-status.json",
                    "ai-activity-log.jsonl",
                ],
                "L0.5 Derived Narrative": [
                    "current-work.md",
                ],
                "L1 Runtime & Dashboard": [
                    "docs-site/index.html",
                ],
            },
            "agents": [
                {"name": "Codex", "capability_lane": ["integration"], "status": "idle", "current_task_ids": [], "branch": "", "next": "", "last_update": None},
                {"name": "Claude", "capability_lane": ["review"], "status": "idle", "current_task_ids": [], "branch": "", "next": "", "last_update": None},
            ],
            "tasks": [
                {
                    "id": "DEMO-001",
                    "title": "First migrated task",
                    "summary_zh": "建立第一個遷移任務。",
                    "phase": "Foundation",
                    "owner": "Codex",
                    "reviewer": "Claude",
                    "status": "in_progress",
                    "depends_on": [],
                    "next": "Implement foundation task",
                    "last_update": "2026-04-10T00:00:00Z",
                },
                {
                    "id": "OSS-001",
                    "title": "Verify external integration",
                    "summary_zh": "驗證外部整合。",
                    "phase": "Integration",
                    "owner": "Claude",
                    "reviewer": "Codex",
                    "status": "todo",
                    "depends_on": [],
                    "next": "Queue external validation",
                    "last_update": "2026-04-10T00:00:00Z",
                },
                {
                    "id": "P2-OSS-ACTIVATE-001",
                    "title": "Research OSS production activation after fail-closed gates",
                    "summary_zh": "確認外部資料串接 activation gate。",
                    "phase": "P2 Wave 7",
                    "owner": "Codex",
                    "reviewer": "Copilot",
                    "status": "todo",
                    "depends_on": ["P0-CI-BOUNDED-001"],
                    "artifacts": ["services/source_ingestion", "services/search"],
                    "next": "Assignment created",
                    "last_update": "2026-04-10T00:00:00Z",
                },
            ],
            "handoffs": [],
            "blockers": [],
            "workload": {},
            "workload_summary": {},
        }

        with tempfile.TemporaryDirectory(prefix="ai-status-current-work-") as temp_dir:
            output_path = Path(temp_dir) / "current-work.md"
            with (
                mock.patch.object(ai_status, "CURRENT_WORK_FILE", output_path),
                mock.patch.object(
                    ai_status,
                    "load_archive_index",
                    return_value={
                        "updated_at": "2026-04-10T01:00:00Z",
                        "counts": {"total": 1, "completed": 1, "superseded": 0},
                        "recent_terminal_ids": ["DONE-001"],
                    },
                ),
                mock.patch.object(
                    ai_status,
                    "recent_terminal_summaries",
                    return_value=[
                        {
                            "task_id": "DONE-001",
                            "title": "Executed task",
                            "phase": "Archive",
                            "owner": "Codex",
                            "terminal_outcome": "completed",
                            "archived_at": "2026-04-10T01:00:00Z",
                            "snapshot_path": "ai-task-archive/tasks/DONE-001.json",
                        }
                    ],
                ),
            ):
                ai_status.write_current_work(state, [])

            content = output_path.read_text(encoding="utf-8")

        self.assertIn("### Primary Project Work", content)
        self.assertIn("### External / Upstream Integration Work", content)
        self.assertIn("`P2-OSS-ACTIVATE-001`", content)
        self.assertIn("## Recently Executed Tasks", content)
        self.assertIn("`DONE-001`", content)
        self.assertIn("`ai-task-archive/tasks/DONE-001.json`", content)
        self.assertNotIn("### ODay Plus Product Work", content)
        self.assertIn("Canonical map", content)
        self.assertIn("Workbench backlog", content)
        self.assertIn("Loop closure", content)
        self.assertIn("Execution proof", content)
        self.assertIn("- Canonical tiers: `L0 Collaboration & State`, `L0.5 Derived Narrative`, `L1 Runtime & Dashboard`", content)

    def test_write_current_work_formats_absolute_times_in_taiwan_time(self) -> None:
        state = {
            "updated_at": "2026-04-10T00:00:00Z",
            "objective": "Track the queue and resume work before 2026-04-10T01:30:00Z.",
            "sprint": "2026-04-10-bootstrap",
            "canonical_document_layers": {
                "L0 Collaboration & State": [
                    "AI_COLLABORATION_GUIDE.md",
                    "ai-status.json",
                    "ai-activity-log.jsonl",
                ],
                "L0.5 Derived Narrative": [
                    "current-work.md",
                ],
            },
            "agents": [
                {"name": "Codex", "capability_lane": ["integration"], "status": "idle", "current_task_ids": [], "branch": "", "next": "Resume at 2026-04-10T01:45:00Z.", "last_update": None},
            ],
            "tasks": [
                {
                    "id": "DEMO-002",
                    "title": "Timezone rendering",
                    "summary_zh": "確認人類可讀時間會轉成台灣時間。",
                    "phase": "Foundation",
                    "owner": "Codex",
                    "reviewer": "Claude",
                    "status": "review",
                    "depends_on": [],
                    "next": "Waiting until 2026-04-10T02:15:00Z.",
                    "last_update": "2026-04-10T02:00:00Z",
                    "review_notes_zh": ["Reviewer checked the handoff at 2026-04-10T02:30:00Z."],
                    "review_file": "reviews/demo-002.md",
                },
            ],
            "handoffs": [
                {
                    "task_id": "DEMO-002",
                    "from": "Codex",
                    "to": "Claude",
                    "message": "Please review before 2026-04-10T02:20:00Z.",
                    "status": "pending",
                    "created_at": "2026-04-10T02:05:00Z",
                }
            ],
            "blockers": [],
            "workload": {},
            "workload_summary": {},
        }
        logs = [
            {
                "ts": "2026-04-10T02:10:00Z",
                "agent": "Codex",
                "task_id": "DEMO-002",
                "message": "Paused until 2026-04-10T02:40:00Z.",
            },
            {
                "ts": "2026-04-10T02:11:00Z",
                "agent": "Orchestrator",
                "type": "worker_started",
                "task_id": "DEMO-002",
            },
        ]

        with tempfile.TemporaryDirectory(prefix="ai-status-current-work-taipei-") as temp_dir:
            output_path = Path(temp_dir) / "current-work.md"
            with mock.patch.object(ai_status, "CURRENT_WORK_FILE", output_path):
                ai_status.write_current_work(state, logs)

            content = output_path.read_text(encoding="utf-8")

        self.assertIn("Absolute times below use 台灣時間 (UTC+8).", content)
        self.assertIn("Last updated: 2026-04-10 08:00:00", content)
        self.assertIn("Track the queue and resume work before 2026-04-10 09:30:00.", content)
        self.assertIn("Resume at 2026-04-10 09:45:00.", content)
        self.assertIn("| `DEMO-002` | Foundation | Timezone rendering |", content)
        self.assertIn("| review | - | 2026-04-10 10:00:00 | Waiting until 2026-04-10 10:15:00. |", content)
        self.assertIn("| `DEMO-002` | Codex | Claude | Please review before 2026-04-10 10:20:00. | pending | 2026-04-10 10:05:00 |", content)
        self.assertIn("Reviewer checked the handoff at 2026-04-10 10:30:00.", content)
        self.assertIn("- 2026-04-10 10:10:00 Codex: `DEMO-002` Paused until 2026-04-10 10:40:00.", content)
        self.assertIn("- 2026-04-10 10:11:00 Orchestrator: `DEMO-002` worker_started", content)

    def test_write_current_work_tolerates_structured_log_entries_without_message(self) -> None:
        state = {
            "updated_at": "2026-05-17T16:24:00Z",
            "objective": "Keep generated status views robust.",
            "sprint": "2026-05-17-status-sync",
            "canonical_document_layers": {
                "L0 Collaboration & State": [
                    "AI_COLLABORATION_GUIDE.md",
                    "ai-status.json",
                    "ai-activity-log.jsonl",
                ],
            },
            "agents": [],
            "tasks": [],
            "handoffs": [],
            "blockers": [],
            "workload": {},
            "workload_summary": {},
        }
        logs = [
            {
                "ts": "2026-05-17T16:24:21Z",
                "agent": "Codex2",
                "type": "worker_commit",
                "task_id": "OODA-E2E-002",
                "commit": "abcdef1234567890",
                "scope": ["tests/e2e/test_demo.py"],
            }
        ]

        with tempfile.TemporaryDirectory(prefix="ai-status-current-work-structured-log-") as temp_dir:
            output_path = Path(temp_dir) / "current-work.md"
            with (
                mock.patch.object(ai_status, "CURRENT_WORK_FILE", output_path),
                mock.patch.object(
                    ai_status,
                    "load_archive_index",
                    return_value={
                        "updated_at": None,
                        "counts": {"total": 0, "completed": 0, "superseded": 0},
                        "recent_terminal_ids": [],
                    },
                ),
                mock.patch.object(ai_status, "recent_terminal_summaries", return_value=[]),
            ):
                ai_status.write_current_work(state, logs)

            content = output_path.read_text(encoding="utf-8")

        self.assertIn(
            "- 2026-05-18 00:24:21 Codex2: `OODA-E2E-002` "
            "worker_commit: commit abcdef123456; scope `tests/e2e/test_demo.py`",
            content,
        )

    def test_build_onboarding_prompt_mentions_active_planning(self) -> None:
        state = {
            "canonical_document_layers": {
                "L0 Collaboration & State": [
                    "AI_COLLABORATION_GUIDE.md",
                    "ai-status.json",
                    "ai-activity-log.jsonl",
                ],
                "L0.5 Derived Narrative": [
                    "current-work.md",
                ],
                "L2 Planning & Execution": [
                    "docs/02-architecture/consensus/phase1/README.md",
                    "docs/02-architecture/consensus/phase1/planning-session.json",
                ],
            }
        }

        with mock.patch.object(ai_status, "load_planning_state", return_value={"status": "active"}):
            prompt = ai_status.build_onboarding_prompt(state)

        self.assertIn("Discussion planning is active", prompt)
        self.assertIn("docs/02-architecture/consensus/phase1/README.md", prompt)
        self.assertIn("docs/02-architecture/consensus/phase1/planning-session.json", prompt)

    def test_write_current_work_includes_planning_snapshot(self) -> None:
        state = {
            "updated_at": "2026-04-11T00:00:00Z",
            "objective": "Stand up a planning-aware control plane.",
            "sprint": "2026-04-11-planning-mode",
            "canonical_document_layers": {
                "L0 Collaboration & State": [
                    "AI_COLLABORATION_GUIDE.md",
                    "ai-status.json",
                    "ai-activity-log.jsonl",
                ],
                "L0.5 Derived Narrative": [
                    "current-work.md",
                ],
                "L2 Planning & Execution": [
                    "docs/02-architecture/consensus/phase1/README.md",
                    "docs/02-architecture/consensus/phase1/planning-session.json",
                ],
            },
            "agents": [
                {"name": "Codex", "capability_lane": ["integration"], "status": "idle", "current_task_ids": [], "branch": "", "next": "", "last_update": None},
            ],
            "tasks": [],
            "handoffs": [],
            "blockers": [],
            "workload": {},
            "workload_summary": {},
        }

        planning_state = {
            "session_id": "phase1-2026-04-11",
            "status": "active",
            "baton_owner": "Codex",
            "current_round": 1,
            "consensus_status": "draft",
            "human_gate_status": "pending",
            "switch_gate": {
                "ready_for_human": False,
                "ready_to_materialize": False,
            },
        }

        with tempfile.TemporaryDirectory(prefix="ai-status-planning-current-work-") as temp_dir:
            output_path = Path(temp_dir) / "current-work.md"
            with mock.patch.object(ai_status, "CURRENT_WORK_FILE", output_path):
                with mock.patch.object(ai_status, "load_planning_state", return_value=planning_state):
                    ai_status.write_current_work(state, [])

            content = output_path.read_text(encoding="utf-8")

        self.assertIn("## Discussion Planning", content)
        self.assertIn("phase1-2026-04-11", content)
        self.assertIn("`active`", content)

    def test_write_current_work_keeps_active_planning_session_out_of_canonical_files(self) -> None:
        state = {
            "updated_at": "2026-04-11T00:00:00Z",
            "objective": "Keep planning records separate from blueprint truth.",
            "sprint": "2026-04-11-planning-boundary",
            "canonical_document_layers": ai_status.default_canonical_document_layers(),
            "agents": [],
            "tasks": [],
            "handoffs": [],
            "blockers": [],
            "workload": {},
            "workload_summary": {},
        }
        planning_state = {
            "session_id": "phase6-2026-04-16-oss-ecosystem-closure",
            "status": "accepted",
            "artifacts": {
                "planning_readme": {
                    "path": "docs/02-architecture/consensus/sessions/phase6-2026-04-16-oss-ecosystem-closure/README.md"
                },
                "planning_session": {
                    "path": "docs/02-architecture/consensus/sessions/phase6-2026-04-16-oss-ecosystem-closure/planning-session.json"
                },
            },
            "session_file": "docs/02-architecture/consensus/sessions/phase6-2026-04-16-oss-ecosystem-closure/planning-session.json",
        }

        with tempfile.TemporaryDirectory(prefix="ai-status-planning-boundary-") as temp_dir:
            output_path = Path(temp_dir) / "current-work.md"
            with mock.patch.object(ai_status, "CURRENT_WORK_FILE", output_path):
                with mock.patch.object(ai_status, "load_planning_state", return_value=planning_state):
                    ai_status.write_current_work(state, [])

            content = output_path.read_text(encoding="utf-8")

        self.assertIn(
            "- Planning mode: `docs/02-architecture/consensus/sessions/phase6-2026-04-16-oss-ecosystem-closure/README.md`",
            content,
        )
        self.assertNotIn(
            "`docs/02-architecture/consensus/sessions/phase6-2026-04-16-oss-ecosystem-closure/README.md`,",
            content.split("- Canonical files: ", 1)[1].split("\n", 1)[0],
        )

    def test_write_current_work_includes_lovable_coordination_snapshot(self) -> None:
        state = {
            "updated_at": "2026-04-11T00:00:00Z",
            "objective": "Track cross-repo Lovable delivery.",
            "sprint": "2026-04-11-lovable-loop",
            "canonical_document_layers": {
                "L0 Collaboration & State": [
                    "AI_COLLABORATION_GUIDE.md",
                    "ai-status.json",
                    "ai-activity-log.jsonl",
                ],
                "L0.5 Derived Narrative": [
                    "current-work.md",
                ],
            },
            "agents": [
                {"name": "Codex", "capability_lane": ["integration"], "status": "idle", "current_task_ids": [], "branch": "", "next": "", "last_update": None},
            ],
            "tasks": [],
            "handoffs": [],
            "blockers": [],
            "workload": {},
            "workload_summary": {},
        }

        orchestrator_state = {
            "coordination": {
                "last_scan_at": "2026-04-11T02:30:00Z",
                "features": {
                    "F-042": {
                        "feature_id": "F-042",
                        "screen": "promotion-review",
                        "current_payload_type": "frontend-feedback",
                        "source_repo": "ajoe734/front-ai-trading-system",
                        "source_repo_id": "front_ai_trading_system",
                        "target_repo_id": "pantheon",
                        "lovable_task_path": ".coordination/responses/F-042-lovable-ui-task.yaml",
                        "lovable_prompt_path": ".coordination/responses/F-042-lovable-prompt.md",
                        "mirrored_to_target_repo": {"target_repo_id": "front_ai_trading_system"},
                        "requests_by_type": {
                            "frontend-feedback": {
                                "type": "frontend-feedback",
                                "path": "../front-ai-trading-system/.coordination/requests/F-042-frontend-feedback.yaml",
                                "payload": {"type": "frontend-feedback", "summary": "Feedback bundle ready"},
                                "updated_at": "2026-04-11T02:30:00Z",
                            }
                        },
                        "responses_by_type": {
                            "lovable-ui-task": {
                                "type": "lovable-ui-task",
                                "path": ".coordination/responses/F-042-lovable-ui-task.yaml",
                                "payload": {"type": "lovable-ui-task", "status": "ready"},
                                "updated_at": "2026-04-11T02:00:00Z",
                            }
                        },
                    }
                },
            }
        }

        with tempfile.TemporaryDirectory(prefix="ai-status-lovable-current-work-") as temp_dir:
            output_path = Path(temp_dir) / "current-work.md"
            with mock.patch.object(ai_status, "CURRENT_WORK_FILE", output_path):
                with (
                    mock.patch.object(ai_status, "load_json_file", return_value=orchestrator_state),
                    mock.patch.object(ai_status, "coordination_local_response_path", return_value=None),
                    mock.patch.object(ai_status, "coordination_review_snapshot", return_value=None),
                ):
                    ai_status.write_current_work(state, [])

            content = output_path.read_text(encoding="utf-8")

        self.assertIn("## Lovable Coordination", content)
        self.assertIn("Lovable-ready packets: `1`", content)
        self.assertIn("Frontend feedback returned: `1`", content)
        self.assertIn("| `F-042` | promotion-review | `frontend_feedback_received` | yes | yes | no | yes |", content)

    def test_build_dashboard_bundle_summarizes_truth_layers(self) -> None:
        state = {
            "updated_at": "2026-04-11T13:00:00Z",
            "agents": [],
            "tasks": [
                {
                    "id": "APP-002-W1-FRONT-HANDOFF",
                    "title": "Publish front-end handoff packet",
                    "summary_zh": "整理交接封包。",
                    "phase": "Planning Materialized",
                    "owner": "Copilot",
                    "reviewer": "Codex",
                    "status": "todo",
                    "depends_on": [],
                    "next": "Assignment created",
                    "last_update": "2026-04-11T13:00:00Z",
                },
                {
                    "id": "APP-002-W2-READ-INCIDENT",
                    "title": "Incident response read surfaces",
                    "summary_zh": "補 incident read view。",
                    "phase": "Planning Materialized",
                    "owner": "Helper",
                    "reviewer": "Codex",
                    "status": "review",
                    "depends_on": [],
                    "next": "Reviewer validating read model",
                    "last_update": "2026-04-11T13:00:00Z",
                },
            ],
        }
        planning_state = {
            "status": "accepted",
            "session_id": "phase2-2026-04-13-blueprint-gap",
            "planning_dir": "docs/02-architecture/consensus/phase2",
            "session_file": "docs/02-architecture/consensus/phase2/planning-session.json",
            "runtime_mode": "supervisor_managed_execution",
            "consensus_status": "accepted",
            "human_gate_status": "approved",
            "counts": {"readouts_resolved": 5, "open_items": 0},
            "artifacts": {
                "consensus_packet": {"path": "docs/02-architecture/consensus/phase2/consensus-packet.md"},
                "execution_materialization": {"path": "docs/02-architecture/consensus/phase2/execution-materialization.md"},
            },
            "materialization_contract": {
                "source_plane": "planning",
                "session_id": "phase2-2026-04-13-blueprint-gap",
                "phase": "phase2",
                "planning_dir": "docs/02-architecture/consensus/phase2",
                "session_file": "docs/02-architecture/consensus/phase2/planning-session.json",
                "consensus_packet": "docs/02-architecture/consensus/phase2/consensus-packet.md",
                "execution_materialization": "docs/02-architecture/consensus/phase2/execution-materialization.md",
            },
            "proposed_execution_tasks": [
                {
                    "id": "APP-002-W1-FRONT-HANDOFF",
                    "source_plane": "planning",
                    "source_ref": {"session_id": "phase2-2026-04-13-blueprint-gap"},
                },
                {
                    "id": "APP-002-W2-READ-INCIDENT",
                    "source_plane": "planning",
                    "source_ref": {"session_id": "phase2-2026-04-13-blueprint-gap"},
                },
                {"id": "APP-002-W5-SSE-LIVE"},
            ],
        }
        orchestrator_state = {
            "supervisor": {"pid": 294672, "last_heartbeat_at": "2026-04-11T13:08:22Z"},
            "queue": {"events": {}},
            "workers": {
                "copilot-run-1": {
                    "task_id": "APP-002-W1-FRONT-HANDOFF",
                    "queue_event_id": "evt-1",
                    "agent_id": "copilot",
                    "provider": "copilot",
                    "status": "running",
                    "last_event_at": "2026-04-11T13:08:21Z",
                    "request_snapshot": {"reason": "owned_ready_dispatch"},
                }
            },
        }
        approval_state = {"pending": [], "history": []}

        resolver = mock.Mock()
        resolver.active_task_map.return_value = {
            "APP-002-W1-FRONT-HANDOFF": state["tasks"][0],
            "APP-002-W2-READ-INCIDENT": state["tasks"][1],
        }
        resolver.dependency_status.side_effect = lambda task_id: "missing"
        resolver.dependency_satisfied.side_effect = lambda task_id: False
        resolver.get.side_effect = lambda task_id: {
            "APP-002-W1-FRONT-HANDOFF": state["tasks"][0],
            "APP-002-W2-READ-INCIDENT": state["tasks"][1],
        }.get(task_id)
        resolver.source.side_effect = lambda task_id: "active" if task_id in resolver.active_task_map.return_value else None

        with (
            mock.patch.object(ai_status, "task_resolver", return_value=resolver),
            mock.patch.object(
                ai_status,
                "load_archive_index",
                return_value={"updated_at": None, "counts": {"total": 0, "completed": 0, "superseded": 0}, "recent_terminal_ids": []},
            ),
        ):
            bundle = ai_status.build_dashboard_bundle(state, planning_state, orchestrator_state, approval_state)

        self.assertEqual(bundle["focus_mode"], "execution")
        self.assertEqual(bundle["runtime_summary"]["running_workers"], 1)
        self.assertEqual(bundle["execution_summary"]["ready_now"], 0)
        self.assertEqual(bundle["execution_summary"]["dependency_ready"], 1)
        self.assertEqual(bundle["execution_summary"]["in_review"], 1)
        self.assertEqual(bundle["planning_summary"]["materialized_count"], 2)
        self.assertEqual(bundle["bridge_summary"]["source_plane"], "planning")
        self.assertEqual(bundle["bridge_summary"]["session_id"], "phase2-2026-04-13-blueprint-gap")
        self.assertEqual(bundle["bridge_summary"]["materialized_count"], 2)
        self.assertEqual(bundle["bridge_summary"]["pending_materialization_count"], 1)
        self.assertEqual(bundle["bridge_summary"]["consensus_packet"], "docs/02-architecture/consensus/phase2/consensus-packet.md")
        self.assertEqual(len(bundle["truth_mismatches"]), 1)
        self.assertEqual({item["type"] for item in bundle["truth_mismatches"]}, {"running_worker_on_todo"})
        mismatch_hints = {item["type"]: item["resolution_hint"] for item in bundle["truth_mismatches"]}
        self.assertIn("先把 task 狀態推成 in_progress", mismatch_hints["running_worker_on_todo"])
        self.assertEqual(bundle["worker_task_links"][0]["task_id"], "APP-002-W1-FRONT-HANDOFF")
        self.assertEqual(bundle["worker_task_links"][0]["task_title"], "Publish front-end handoff packet")
        self.assertEqual(bundle["worker_task_links"][0]["task_summary"], "整理交接封包。")
        self.assertEqual(bundle["worker_task_links"][0]["queue_status"], None)
        self.assertEqual(bundle["worker_task_links"][0]["mismatch_count"], 1)
        self.assertIn("running_worker_on_todo", bundle["worker_task_links"][0]["mismatch_flags"])
        self.assertTrue(bundle["worker_task_links"][0]["resolution_hints"])

    def test_related_live_sidecar_worker_does_not_flag_parent_as_without_worker(self) -> None:
        state = {
            "updated_at": "2026-04-15T15:32:45Z",
            "agents": [
                {"name": "Codex", "status": "busy", "current_task_ids": ["BP5-SVC-001"], "branch": "", "next": "", "last_update": "2026-04-15T15:32:45Z"},
                {"name": "Claude", "status": "idle", "current_task_ids": [], "branch": "", "next": "", "last_update": "2026-04-15T15:32:45Z"},
                {"name": "Gemini", "status": "idle", "current_task_ids": [], "branch": "", "next": "", "last_update": "2026-04-15T15:32:45Z"},
            ],
            "tasks": [
                {
                    "id": "BP5-SVC-001",
                    "title": "Lock the deployable service baseline and single-VM topology",
                    "summary_zh": "主線 baseline 定義。",
                    "owner": "Codex",
                    "reviewer": "Gemini",
                    "status": "in_progress",
                    "depends_on": [],
                    "artifacts": [],
                    "acceptance": [],
                    "next": "Supervisor auto-started BP5-SVC-001 after successful dispatch.",
                    "last_update": "2026-04-15T15:29:37Z",
                },
                {
                    "id": "BP5-SVC-001-SIDECAR-ACCEPTANCE",
                    "title": "Prepare BP5-SVC-001 acceptance packet and dependency map",
                    "summary_zh": "Sidecar review 中。",
                    "owner": "Claude",
                    "reviewer": "Codex",
                    "status": "review",
                    "depends_on": [],
                    "artifacts": ["support/sidecars/BP5-SVC-001/BP5-SVC-001-SIDECAR-ACCEPTANCE.md"],
                    "acceptance": [],
                    "next": "Acceptance packet handed off to Codex for review.",
                    "last_update": "2026-04-15T15:32:28Z",
                    "task_class": "sidecar",
                    "auto_generated": True,
                    "helper_parent": "BP5-SVC-001",
                    "helper_kind": "acceptance_packet",
                },
            ],
            "handoffs": [],
            "blockers": [],
            "workload": {},
            "workload_summary": {},
        }
        planning_state = {"mode": "execution", "proposed_execution_tasks": []}
        orchestrator_state = {
            "supervisor": {"pid": 123, "last_heartbeat_at": "2026-04-15T15:32:45Z"},
            "queue": {"events": {"evt-1": {"status": "started", "run_id": "codex-20260415T153233Z-97359030", "processed_at": "2026-04-15T15:32:33Z"}}},
            "workers": {
                "codex-20260415T153233Z-97359030": {
                    "run_id": "codex-20260415T153233Z-97359030",
                    "task_id": "BP5-SVC-001-SIDECAR-ACCEPTANCE",
                    "queue_event_id": "evt-1",
                    "agent_id": "codex",
                    "provider": "codex",
                    "status": "running",
                    "last_event_at": "2026-04-15T15:32:47Z",
                    "request_snapshot": {"reason": "review_ready_dispatch"},
                }
            },
        }
        approval_state = {"pending": [], "history": []}

        resolver = mock.Mock()
        resolver.active_task_map.return_value = {task["id"]: task for task in state["tasks"]}
        resolver.dependency_status.side_effect = lambda task_id: "done"
        resolver.dependency_satisfied.side_effect = lambda task_id: True
        resolver.get.side_effect = lambda task_id: {task["id"]: task for task in state["tasks"]}.get(task_id)
        resolver.source.side_effect = lambda task_id: "active" if task_id in resolver.active_task_map.return_value else None

        with (
            mock.patch.object(ai_status, "task_resolver", return_value=resolver),
            mock.patch.object(
                ai_status,
                "load_archive_index",
                return_value={"updated_at": None, "counts": {"total": 0, "completed": 0, "superseded": 0}, "recent_terminal_ids": []},
            ),
        ):
            bundle = ai_status.build_dashboard_bundle(state, planning_state, orchestrator_state, approval_state)

        mismatch_ids = {item["id"] for item in bundle["truth_mismatches"]}
        self.assertNotIn("active-task-without-worker:BP5-SVC-001", mismatch_ids)

    def test_paused_reviewer_does_not_flag_review_task_without_worker(self) -> None:
        state = {
            "updated_at": "2026-04-15T16:35:29Z",
            "agents": [
                {"name": "Claude", "status": "working", "current_task_ids": ["BP5-SVC-002"], "branch": "", "next": "", "last_update": "2026-04-15T16:35:29Z"},
                {"name": "Helper", "status": "blocked", "current_task_ids": ["BP5-LUV-001"], "branch": "", "next": "", "last_update": "2026-04-15T16:35:29Z"},
            ],
            "tasks": [
                {
                    "id": "BP5-SVC-002",
                    "title": "Registry review",
                    "summary_zh": "等待 reviewer 檢查。",
                    "owner": "Claude",
                    "reviewer": "Helper",
                    "status": "review",
                    "depends_on": [],
                    "artifacts": [],
                    "acceptance": [],
                    "next": "Ready for Helper review.",
                    "last_update": "2026-04-15T16:35:29Z",
                }
            ],
            "handoffs": [],
            "blockers": [],
            "workload": {},
            "workload_summary": {},
        }
        planning_state = {"mode": "execution", "proposed_execution_tasks": []}
        orchestrator_state = {
            "supervisor": {"pid": 123, "last_heartbeat_at": "2026-04-15T16:35:46Z"},
            "provider_guardrails": {
                "dispatch_pauses": {
                    "helper": {
                        "provider": "helper",
                        "blocked_until": "2099-04-15T16:38:40Z",
                        "summary": "Capacity / rate limit failure",
                    }
                }
            },
            "queue": {"events": {}},
            "workers": {},
        }
        approval_state = {"pending": [], "history": []}

        resolver = mock.Mock()
        resolver.active_task_map.return_value = {task["id"]: task for task in state["tasks"]}
        resolver.dependency_status.side_effect = lambda task_id: "review" if task_id == "BP5-SVC-002" else "missing"
        resolver.dependency_satisfied.side_effect = lambda task_id: True
        resolver.get.side_effect = lambda task_id: {task["id"]: task for task in state["tasks"]}.get(task_id)
        resolver.source.side_effect = lambda task_id: "active" if task_id in resolver.active_task_map.return_value else None

        with (
            mock.patch.object(ai_status, "task_resolver", return_value=resolver),
            mock.patch.object(
                ai_status,
                "load_archive_index",
                return_value={"updated_at": None, "counts": {"total": 0, "completed": 0, "superseded": 0}, "recent_terminal_ids": []},
            ),
        ):
            bundle = ai_status.build_dashboard_bundle(state, planning_state, orchestrator_state, approval_state)

        mismatch_ids = {item["id"] for item in bundle["truth_mismatches"]}
        self.assertNotIn("active-task-without-worker:BP5-SVC-002", mismatch_ids)

    def test_review_task_without_live_worker_does_not_flag_truth_mismatch(self) -> None:
        state = {
            "updated_at": "2026-04-16T06:50:44Z",
            "agents": [
                {"name": "Claude", "status": "reviewing", "current_task_ids": ["BP5-LUV-007"], "branch": "", "next": "", "last_update": "2026-04-16T06:50:44Z"},
                {"name": "Codex", "status": "working", "current_task_ids": [], "branch": "", "next": "", "last_update": "2026-04-16T06:50:44Z"},
            ],
            "tasks": [
                {
                    "id": "BP5-LUV-007",
                    "title": "Lovable lineage review",
                    "summary_zh": "等待 reviewer 接手。",
                    "owner": "Claude",
                    "reviewer": "Codex",
                    "status": "review",
                    "depends_on": [],
                    "artifacts": [],
                    "acceptance": [],
                    "next": "Review notes already prepared; waiting in review queue.",
                    "last_update": "2026-04-16T06:50:44Z",
                }
            ],
            "handoffs": [],
            "blockers": [],
            "workload": {},
            "workload_summary": {},
        }
        planning_state = {"mode": "execution", "proposed_execution_tasks": []}
        orchestrator_state = {
            "supervisor": {"pid": 123, "last_heartbeat_at": "2026-04-16T06:53:55Z"},
            "queue": {"events": {}},
            "workers": {},
        }
        approval_state = {"pending": [], "history": []}

        resolver = mock.Mock()
        resolver.active_task_map.return_value = {task["id"]: task for task in state["tasks"]}
        resolver.dependency_status.side_effect = lambda task_id: "review" if task_id == "BP5-LUV-007" else "missing"
        resolver.dependency_satisfied.side_effect = lambda task_id: True
        resolver.get.side_effect = lambda task_id: {task["id"]: task for task in state["tasks"]}.get(task_id)
        resolver.source.side_effect = lambda task_id: "active" if task_id in resolver.active_task_map.return_value else None

        with (
            mock.patch.object(ai_status, "task_resolver", return_value=resolver),
            mock.patch.object(
                ai_status,
                "load_archive_index",
                return_value={"updated_at": None, "counts": {"total": 0, "completed": 0, "superseded": 0}, "recent_terminal_ids": []},
            ),
        ):
            bundle = ai_status.build_dashboard_bundle(state, planning_state, orchestrator_state, approval_state)

        mismatch_ids = {item["id"] for item in bundle["truth_mismatches"]}
        self.assertNotIn("active-task-without-worker:BP5-LUV-007", mismatch_ids)

    def test_coordination_worker_missing_taskboard_entry_does_not_flag_truth_mismatch(self) -> None:
        state = {
            "updated_at": "2026-04-16T06:53:55Z",
            "agents": [],
            "tasks": [],
            "handoffs": [],
            "blockers": [],
            "workload": {},
            "workload_summary": {},
        }
        planning_state = {"mode": "execution", "proposed_execution_tasks": []}
        orchestrator_state = {
            "supervisor": {"pid": 123, "last_heartbeat_at": "2026-04-16T06:53:55Z"},
            "queue": {"events": {}},
            "workers": {
                "codex-1": {
                    "run_id": "codex-1",
                    "task_id": "PKT-002-incident-action-drawer",
                    "queue_event_id": "coord-1",
                    "agent_id": "codex",
                    "provider": "codex",
                    "status": "running",
                    "last_event_at": "2026-04-16T06:53:55Z",
                    "request_snapshot": {
                        "reason": "coordination:bff-gap",
                        "metadata": {
                            "coordination": {
                                "feature_id": "PKT-002-incident-action-drawer",
                                "payload_type": "bff-gap",
                            }
                        },
                    },
                }
            },
        }
        approval_state = {"pending": [], "history": []}

        resolver = mock.Mock()
        resolver.active_task_map.return_value = {}
        resolver.dependency_status.side_effect = lambda task_id: "missing"
        resolver.dependency_satisfied.side_effect = lambda task_id: False
        resolver.get.side_effect = lambda task_id: None
        resolver.source.side_effect = lambda task_id: None

        with (
            mock.patch.object(ai_status, "task_resolver", return_value=resolver),
            mock.patch.object(
                ai_status,
                "load_archive_index",
                return_value={"updated_at": None, "counts": {"total": 0, "completed": 0, "superseded": 0}, "recent_terminal_ids": []},
            ),
        ):
            bundle = ai_status.build_dashboard_bundle(state, planning_state, orchestrator_state, approval_state)

        mismatch_ids = {item["id"] for item in bundle["truth_mismatches"]}
        self.assertNotIn("worker-task-missing:codex-1", mismatch_ids)

    def test_pending_approval_task_does_not_flag_without_live_worker(self) -> None:
        state = {
            "updated_at": "2026-04-15T16:41:31Z",
            "agents": [
                {"name": "Claude", "status": "working", "current_task_ids": ["BP5-SVC-003"], "branch": "", "next": "", "last_update": "2026-04-15T16:41:31Z"},
            ],
            "tasks": [
                {
                    "id": "BP5-SVC-003",
                    "title": "Governance API fixup",
                    "summary_zh": "等待 approval 後續跑。",
                    "owner": "Claude",
                    "reviewer": "Codex",
                    "status": "in_progress",
                    "depends_on": [],
                    "artifacts": [],
                    "acceptance": [],
                    "next": "Waiting for safe verification approval.",
                    "last_update": "2026-04-15T16:41:31Z",
                }
            ],
            "handoffs": [],
            "blockers": [],
            "workload": {},
            "workload_summary": {},
        }
        planning_state = {"mode": "execution", "proposed_execution_tasks": []}
        orchestrator_state = {
            "supervisor": {"pid": 123, "last_heartbeat_at": "2026-04-15T16:41:31Z"},
            "queue": {"events": {}},
            "workers": {},
        }
        approval_state = {
            "pending": [
                {
                    "approval_id": "apr-1",
                    "task_id": "BP5-SVC-003",
                    "worker_run_id": "claude-run-1",
                }
            ],
            "history": [],
        }

        resolver = mock.Mock()
        resolver.active_task_map.return_value = {task["id"]: task for task in state["tasks"]}
        resolver.dependency_status.side_effect = lambda task_id: "in_progress" if task_id == "BP5-SVC-003" else "missing"
        resolver.dependency_satisfied.side_effect = lambda task_id: True
        resolver.get.side_effect = lambda task_id: {task["id"]: task for task in state["tasks"]}.get(task_id)
        resolver.source.side_effect = lambda task_id: "active" if task_id in resolver.active_task_map.return_value else None

        with (
            mock.patch.object(ai_status, "task_resolver", return_value=resolver),
            mock.patch.object(
                ai_status,
                "load_archive_index",
                return_value={"updated_at": None, "counts": {"total": 0, "completed": 0, "superseded": 0}, "recent_terminal_ids": []},
            ),
        ):
            bundle = ai_status.build_dashboard_bundle(state, planning_state, orchestrator_state, approval_state)

        mismatch_ids = {item["id"] for item in bundle["truth_mismatches"]}
        self.assertNotIn("active-task-without-worker:BP5-SVC-003", mismatch_ids)

    def test_write_dashboard_bundle_persists_json_artifact(self) -> None:
        state = {
            "updated_at": "2026-04-11T13:00:00Z",
            "agents": [],
            "tasks": [
                {
                    "id": "APP-002-W1-FRONT-HANDOFF",
                    "title": "Publish front-end handoff packet",
                    "summary_zh": "整理交接封包。",
                    "phase": "Planning Materialized",
                    "owner": "Copilot",
                    "reviewer": "Codex",
                    "status": "in_progress",
                    "depends_on": [],
                    "next": "Working",
                    "last_update": "2026-04-11T13:00:00Z",
                },
            ],
        }
        config = {"paths": {"state_file": ".orchestrator/state.json", "event_queue": ".orchestrator/event-queue.jsonl"}}
        planning_state = {"status": "accepted", "runtime_mode": "supervisor_managed_execution", "proposed_execution_tasks": []}
        orchestrator_state = {"supervisor": {"pid": 1, "last_heartbeat_at": "2026-04-11T13:08:22Z"}, "queue": {"events": {}}, "workers": {}}
        approval_state = {"pending": [], "history": []}

        with tempfile.TemporaryDirectory(prefix="ai-status-dashboard-bundle-") as temp_dir:
            output_path = Path(temp_dir) / "dashboard-bundle.json"
            with mock.patch.object(ai_status, "DASHBOARD_BUNDLE_FILE", output_path):
                with mock.patch.object(ai_status, "status_runtime_config", return_value=config):
                    with mock.patch.object(ai_status, "load_planning_state", return_value=planning_state):
                        with mock.patch.object(ai_status, "load_runtime_state", return_value=orchestrator_state) as load_runtime_state:
                            with mock.patch.object(ai_status, "load_json_file", return_value=approval_state) as load_json_file:
                                ai_status.write_dashboard_bundle(state)

            bundle = json.loads(output_path.read_text(encoding="utf-8"))

        load_runtime_state.assert_called_once_with(config)
        load_json_file.assert_called_once_with(ai_status.APPROVAL_QUEUE_FILE, {"pending": [], "history": []})
        self.assertEqual(bundle["runtime_summary"]["supervisor_pid"], 1)
        self.assertEqual(bundle["execution_summary"]["in_progress"], 1)
        self.assertEqual(bundle["focus_mode"], "execution")
        self.assertIn("worker_task_links", bundle)
        self.assertIn("truth_mismatches", bundle)

    def test_build_dashboard_bundle_reads_terminal_counts_from_archive_summary(self) -> None:
        state = {
            "updated_at": "2026-04-14T02:00:00Z",
            "agents": [],
            "tasks": [
                {
                    "id": "REG-101",
                    "title": "Still active",
                    "summary_zh": "等待已封存依賴。",
                    "phase": "Epic X",
                    "owner": "Codex",
                    "reviewer": "Claude",
                    "status": "todo",
                    "depends_on": ["REG-100"],
                    "next": "Ready to start",
                    "last_update": "2026-04-14T02:00:00Z",
                },
            ],
        }
        planning_state = {"status": "accepted", "runtime_mode": "supervisor_managed_execution", "proposed_execution_tasks": []}
        orchestrator_state = {
            "supervisor": {"pid": 1, "last_heartbeat_at": "2026-04-14T02:05:00Z"},
            "queue": {"events": {}},
            "workers": {},
            "recent_terminal_tasks": [
                {
                    "task_id": "REG-100",
                    "terminal_outcome": "completed",
                    "archived_at": "2026-04-14T01:59:00Z",
                }
            ],
        }
        approval_state = {"pending": [], "history": []}

        resolver = mock.Mock()
        resolver.active_task_map.return_value = {"REG-101": state["tasks"][0]}
        resolver.dependency_status.side_effect = lambda task_id: "done" if task_id == "REG-100" else "todo"
        resolver.dependency_satisfied.side_effect = lambda task_id: task_id == "REG-100"
        resolver.get.side_effect = lambda task_id: state["tasks"][0] if task_id == "REG-101" else {"id": "REG-100", "status": "done"}
        resolver.source.side_effect = lambda task_id: "active" if task_id == "REG-101" else "archive"

        with (
            mock.patch.object(ai_status, "task_resolver", return_value=resolver),
            mock.patch.object(
                ai_status,
                "load_archive_index",
                return_value={
                    "updated_at": "2026-04-14T02:00:00Z",
                    "counts": {"total": 3, "completed": 2, "superseded": 1},
                    "recent_terminal_ids": ["REG-100"],
                },
            ),
        ):
            bundle = ai_status.build_dashboard_bundle(state, planning_state, orchestrator_state, approval_state)

        self.assertEqual(bundle["execution_summary"]["ready_now"], 1)
        self.assertEqual(bundle["execution_summary"]["dependency_ready"], 1)
        self.assertEqual(bundle["execution_summary"]["done"], 2)
        self.assertEqual(bundle["execution_summary"]["superseded"], 1)
        self.assertEqual(bundle["archive_summary"]["recent_terminal_ids"], ["REG-100"])
        self.assertEqual(bundle["archive_summary"]["recent_terminal_tasks"][0]["task_id"], "REG-100")

    def test_build_dashboard_bundle_distinguishes_dependency_ready_from_dispatchable_ready(self) -> None:
        state = {
            "updated_at": "2026-04-16T08:50:00Z",
            "agents": [],
            "tasks": [
                {
                    "id": "RUN-001",
                    "title": "Running task",
                    "summary_zh": "Claude lane 已占用。",
                    "owner": "Claude",
                    "reviewer": "Codex",
                    "status": "in_progress",
                    "depends_on": [],
                    "next": "Still running",
                    "last_update": "2026-04-16T08:50:00Z",
                },
                {
                    "id": "TODO-CLAUDE",
                    "title": "Ready but owner busy",
                    "summary_zh": "依賴都完成，但 Claude 已忙碌。",
                    "owner": "Claude",
                    "reviewer": "Codex",
                    "status": "todo",
                    "depends_on": [],
                    "next": "Ready to start",
                    "last_update": "2026-04-16T08:50:00Z",
                },
                {
                    "id": "TODO-CODEX",
                    "title": "Ready but provider paused",
                    "summary_zh": "依賴都完成，但 Codex 正在 pause。",
                    "owner": "Codex",
                    "reviewer": "Claude",
                    "status": "todo",
                    "depends_on": [],
                    "next": "Ready to start",
                    "last_update": "2026-04-16T08:50:00Z",
                },
            ],
        }
        planning_state = {"status": "accepted", "runtime_mode": "supervisor_managed_execution", "proposed_execution_tasks": []}
        orchestrator_state = {
            "supervisor": {"pid": 1, "last_heartbeat_at": "2026-04-16T08:50:05Z", "focus_mode": "execution"},
            "queue": {"events": {}},
            "workers": {
                "claude-run": {
                    "run_id": "claude-run",
                    "provider": "claude",
                    "task_id": "RUN-001",
                    "status": "running",
                    "last_event_at": "2026-04-16T08:50:04Z",
                    "queue_event_id": "evt-1",
                    "pid": 1234,
                }
            },
            "provider_guardrails": {
                "dispatch_pauses": {
                    "codex": {
                        "provider": "codex",
                        "paused_at": "2026-04-16T08:45:00Z",
                        "blocked_until": "2026-04-16T09:00:00Z",
                        "reason": "402 You have no quota",
                    }
                }
            },
        }
        approval_state = {"pending": [], "history": []}
        config = {"ready_dispatcher": {"max_tasks_per_agent_by_agent": {"Claude": 1}}}

        with (
            mock.patch.object(ai_status, "status_runtime_config", return_value=config),
            mock.patch.object(ai_status, "load_archive_index", return_value={"updated_at": None, "counts": {"total": 0, "completed": 0, "superseded": 0}, "recent_terminal_ids": []}),
            mock.patch.object(ai_status, "pid_is_alive", return_value=True),
        ):
            bundle = ai_status.build_dashboard_bundle(state, planning_state, orchestrator_state, approval_state)

        self.assertEqual(bundle["runtime_summary"]["running_workers"], 1)
        self.assertEqual(bundle["execution_summary"]["ready_now"], 0)
        self.assertEqual(bundle["execution_summary"]["dependency_ready"], 2)

    def test_build_dashboard_bundle_counts_ready_capacity_when_owner_has_free_slots(self) -> None:
        state = {
            "updated_at": "2026-04-16T08:50:00Z",
            "agents": [],
            "tasks": [
                {
                    "id": "RUN-CODEX",
                    "title": "Running Codex task",
                    "owner": "Codex",
                    "reviewer": "Claude",
                    "status": "in_progress",
                    "depends_on": [],
                    "next": "Running",
                    "last_update": "2026-04-16T08:50:00Z",
                },
                {
                    "id": "TODO-CODEX",
                    "title": "Ready Codex task",
                    "owner": "Codex",
                    "reviewer": "Claude",
                    "status": "todo",
                    "depends_on": [],
                    "next": "Ready to start",
                    "last_update": "2026-04-16T08:50:00Z",
                },
            ],
        }
        planning_state = {"status": "accepted", "runtime_mode": "supervisor_managed_execution", "proposed_execution_tasks": []}
        orchestrator_state = {
            "supervisor": {"pid": 1, "last_heartbeat_at": "2026-04-16T08:50:05Z", "focus_mode": "execution"},
            "queue": {"events": {}},
            "workers": {
                "codex-run": {
                    "run_id": "codex-run",
                    "logical_agent_id": "codex",
                    "agent_id": "codex1_1",
                    "provider": "codex1-1",
                    "task_id": "RUN-CODEX",
                    "status": "running",
                    "last_event_at": "2026-04-16T08:50:04Z",
                    "queue_event_id": "evt-1",
                    "pid": 1234,
                }
            },
            "provider_guardrails": {"dispatch_pauses": {}},
        }
        approval_state = {"pending": [], "history": []}
        config = {
            "agents": {
                "codex": {"display_name": "Codex", "account_pool": "codex_main"},
                "codex_slot_1": {"dispatch_slot_for_pool": "codex_main"},
                "codex_slot_2": {"dispatch_slot_for_pool": "codex_main"},
            },
            "ready_dispatcher": {},
        }

        with (
            mock.patch.object(ai_status, "status_runtime_config", return_value=config),
            mock.patch.object(ai_status, "load_archive_index", return_value={"updated_at": None, "counts": {"total": 0, "completed": 0, "superseded": 0}, "recent_terminal_ids": []}),
            mock.patch.object(ai_status, "pid_is_alive", return_value=True),
        ):
            bundle = ai_status.build_dashboard_bundle(state, planning_state, orchestrator_state, approval_state)

        self.assertEqual(bundle["runtime_summary"]["running_workers"], 1)
        self.assertEqual(bundle["execution_summary"]["ready_now"], 1)
        self.assertEqual(bundle["execution_summary"]["dependency_ready"], 1)
        self.assertEqual(bundle["dispatch_policy"]["capacity_authority"], "account_pools_and_dispatch_slots")

    def test_dashboard_slots_override_legacy_alias_capacity(self) -> None:
        config = {
            "agents": {
                "antigravity": {"display_name": "Antigravity", "account_pool": "antigravity_main"},
                "antigravity2": {"display_name": "Antigravity2", "account_pool": "antigravity_main"},
                "antigravity_slot_1": {"dispatch_slot_for_pool": "antigravity_main"},
                "antigravity_slot_2": {"dispatch_slot_for_pool": "antigravity_main"},
            },
            "ready_dispatcher": {},
        }

        self.assertEqual(ai_status.dashboard_agent_capacity(config, "Antigravity"), 2)
        self.assertEqual(ai_status.dashboard_agent_capacity(config, "Antigravity2"), 2)

    def test_build_dashboard_bundle_includes_coordination_summary(self) -> None:
        state = {
            "updated_at": "2026-04-14T02:00:00Z",
            "agents": [],
            "tasks": [],
        }
        planning_state = {"status": "accepted", "runtime_mode": "supervisor_managed_execution", "proposed_execution_tasks": []}
        orchestrator_state = {
            "supervisor": {"pid": 1, "last_heartbeat_at": "2026-04-14T02:05:00Z"},
            "queue": {"events": {}},
            "workers": {},
            "coordination": {
                "last_scan_at": "2026-04-14T02:04:00Z",
                "features": {
                    "F-042": {
                        "feature_id": "F-042",
                        "screen": "promotion-review",
                        "summary": "Feedback bundle ready",
                        "current_payload_type": "frontend-feedback",
                        "source_repo": "ajoe734/front-ai-trading-system",
                        "source_repo_id": "front_ai_trading_system",
                        "target_repo_id": "pantheon",
                        "target_agent": "Codex",
                        "worker_kind": "front-sync-worker",
                        "last_updated_at": "2026-04-14T02:04:00Z",
                        "last_dispatched_at": "2026-04-14T02:03:00Z",
                        "lovable_task_path": ".coordination/responses/F-042-lovable-ui-task.yaml",
                        "lovable_prompt_path": ".coordination/responses/F-042-lovable-prompt.md",
                        "mirrored_to_target_repo": {"target_repo_id": "front_ai_trading_system"},
                        "requests_by_type": {
                            "ui-done": {
                                "type": "ui-done",
                                "path": "../front-ai-trading-system/.coordination/requests/F-042-ui-done.yaml",
                                "payload": {"type": "ui-done", "summary": "UI done"},
                                "updated_at": "2026-04-14T02:02:00Z",
                            },
                            "frontend-feedback": {
                                "type": "frontend-feedback",
                                "path": "../front-ai-trading-system/.coordination/requests/F-042-frontend-feedback.yaml",
                                "payload": {"type": "frontend-feedback", "summary": "Feedback ready"},
                                "updated_at": "2026-04-14T02:04:00Z",
                            },
                        },
                        "responses_by_type": {
                            "contract-ready": {
                                "type": "contract-ready",
                                "path": ".coordination/responses/F-042-contract-ready.yaml",
                                "payload": {"type": "contract-ready"},
                                "updated_at": "2026-04-14T02:00:00Z",
                            },
                            "lovable-ui-task": {
                                "type": "lovable-ui-task",
                                "path": ".coordination/responses/F-042-lovable-ui-task.yaml",
                                "payload": {"type": "lovable-ui-task", "status": "ready"},
                                "updated_at": "2026-04-14T02:01:00Z",
                            },
                        },
                    }
                },
            },
        }
        approval_state = {"pending": [], "history": []}

        with (
            mock.patch.object(
                ai_status,
                "load_archive_index",
                return_value={"updated_at": None, "counts": {"total": 0, "completed": 0, "superseded": 0}, "recent_terminal_ids": []},
            ),
            mock.patch.object(ai_status, "coordination_local_response_path", return_value=None),
            mock.patch.object(ai_status, "coordination_review_snapshot", return_value=None),
        ):
            bundle = ai_status.build_dashboard_bundle(state, planning_state, orchestrator_state, approval_state)

        summary = bundle["coordination_summary"]
        self.assertEqual(summary["last_scan_at"], "2026-04-14T02:04:00Z")
        self.assertEqual(summary["counts"]["tracked_features"], 1)
        self.assertEqual(summary["counts"]["lovable_ready"], 1)
        self.assertEqual(summary["counts"]["ui_done_received"], 1)
        self.assertEqual(summary["counts"]["frontend_feedback_received"], 1)
        self.assertEqual(summary["counts"]["waiting_for_lovable"], 0)
        self.assertEqual(summary["features"][0]["stage"], "frontend_feedback_received")
        self.assertTrue(summary["features"][0]["mirrored_to_target_repo"])
        self.assertEqual(summary["features"][0]["paths"]["frontend_feedback"], "../front-ai-trading-system/.coordination/requests/F-042-frontend-feedback.yaml")

    def test_build_dashboard_bundle_does_not_count_stale_bff_gap_after_frontend_feedback(self) -> None:
        state = {
            "updated_at": "2026-04-14T02:00:00Z",
            "agents": [],
            "tasks": [],
        }
        planning_state = {"status": "accepted", "runtime_mode": "supervisor_managed_execution", "proposed_execution_tasks": []}
        orchestrator_state = {
            "supervisor": {"pid": 1, "last_heartbeat_at": "2026-04-14T02:05:00Z"},
            "queue": {"events": {}},
            "workers": {},
            "coordination": {
                "last_scan_at": "2026-04-14T02:04:00Z",
                "features": {
                    "PKT-003-lineage-view": {
                        "feature_id": "PKT-003-lineage-view",
                        "screen": "lineage-view",
                        "summary": "Feedback bundle ready",
                        "current_payload_type": "frontend-feedback",
                        "source_repo": "ajoe734/front-ai-trading-system",
                        "source_repo_id": "front_ai_trading_system",
                        "target_repo_id": "pantheon",
                        "target_agent": "Codex",
                        "worker_kind": "front-sync-worker",
                        "last_updated_at": "2026-04-14T02:04:00Z",
                        "last_dispatched_at": "2026-04-14T02:03:00Z",
                        "lovable_task_path": ".coordination/responses/PKT-003-lineage-view-lovable-ui-task.yaml",
                        "lovable_prompt_path": ".coordination/responses/PKT-003-lineage-view-lovable-prompt.md",
                        "mirrored_to_target_repo": {"target_repo_id": "front_ai_trading_system"},
                        "requests_by_type": {
                            "bff-gap": {
                                "type": "bff-gap",
                                "path": "../front-ai-trading-system/.coordination/requests/PKT-003-lineage-view-bff-gap.yaml",
                                "payload": {"type": "bff-gap", "status": "blocked", "summary": "Old gap payload"},
                                "updated_at": "2026-04-14T02:01:00Z",
                            },
                            "ui-done": {
                                "type": "ui-done",
                                "path": "../front-ai-trading-system/.coordination/requests/PKT-003-lineage-view-ui-done.yaml",
                                "payload": {"type": "ui-done", "summary": "UI done"},
                                "updated_at": "2026-04-14T02:02:00Z",
                            },
                            "frontend-feedback": {
                                "type": "frontend-feedback",
                                "path": "../front-ai-trading-system/.coordination/requests/PKT-003-lineage-view-frontend-feedback.yaml",
                                "payload": {"type": "frontend-feedback", "summary": "Feedback ready"},
                                "updated_at": "2026-04-14T02:04:00Z",
                            },
                        },
                        "responses_by_type": {
                            "contract-ready": {
                                "type": "contract-ready",
                                "path": ".coordination/responses/PKT-003-lineage-view-contract-ready.yaml",
                                "payload": {"type": "contract-ready"},
                                "updated_at": "2026-04-14T02:00:00Z",
                            },
                            "lovable-ui-task": {
                                "type": "lovable-ui-task",
                                "path": ".coordination/responses/PKT-003-lineage-view-lovable-ui-task.yaml",
                                "payload": {"type": "lovable-ui-task", "status": "ready"},
                                "updated_at": "2026-04-14T02:01:30Z",
                            },
                        },
                    }
                },
            },
        }
        approval_state = {"pending": [], "history": []}

        with (
            mock.patch.object(
                ai_status,
                "load_archive_index",
                return_value={"updated_at": None, "counts": {"total": 0, "completed": 0, "superseded": 0}, "recent_terminal_ids": []},
            ),
            mock.patch.object(ai_status, "coordination_local_response_path", return_value=None),
            mock.patch.object(ai_status, "coordination_review_snapshot", return_value=None),
        ):
            bundle = ai_status.build_dashboard_bundle(state, planning_state, orchestrator_state, approval_state)

        summary = bundle["coordination_summary"]
        self.assertEqual(summary["counts"]["open_bff_gaps"], 0)
        self.assertEqual(summary["features"][0]["stage"], "frontend_feedback_received")
        self.assertFalse(summary["features"][0]["bff_gap_open"])
        self.assertTrue(summary["features"][0]["has_bff_gap"])

    def test_build_dashboard_bundle_marks_reviewed_frontend_feedback_when_review_packet_exists(self) -> None:
        state = {
            "updated_at": "2026-04-14T02:00:00Z",
            "agents": [],
            "tasks": [],
        }
        planning_state = {"status": "accepted", "runtime_mode": "supervisor_managed_execution", "proposed_execution_tasks": []}
        orchestrator_state = {
            "supervisor": {"pid": 1, "last_heartbeat_at": "2026-04-14T02:05:00Z"},
            "queue": {"events": {}},
            "workers": {},
            "coordination": {
                "last_scan_at": "2026-04-14T02:04:00Z",
                "features": {
                    "F-042": {
                        "feature_id": "F-042",
                        "screen": "promotion-review",
                        "summary": "Feedback bundle ready",
                        "current_payload_type": "frontend-feedback",
                        "source_repo": "ajoe734/front-ai-trading-system",
                        "source_repo_id": "front_ai_trading_system",
                        "target_repo_id": "pantheon",
                        "target_agent": "Codex",
                        "worker_kind": "front-sync-worker",
                        "last_updated_at": "2026-04-14T02:04:00Z",
                        "last_dispatched_at": "2026-04-14T02:03:00Z",
                        "lovable_task_path": ".coordination/responses/F-042-lovable-ui-task.yaml",
                        "requests_by_type": {
                            "ui-done": {
                                "type": "ui-done",
                                "path": "../front-ai-trading-system/.coordination/requests/F-042-ui-done.yaml",
                                "payload": {"type": "ui-done", "summary": "UI done"},
                                "updated_at": "2026-04-14T02:02:00Z",
                            },
                            "frontend-feedback": {
                                "type": "frontend-feedback",
                                "path": "../front-ai-trading-system/.coordination/requests/F-042-frontend-feedback.yaml",
                                "payload": {"type": "frontend-feedback", "summary": "Feedback ready"},
                                "updated_at": "2026-04-14T02:04:00Z",
                            },
                        },
                    }
                },
            },
        }
        approval_state = {"pending": [], "history": []}

        with (
            mock.patch.object(
                ai_status,
                "load_archive_index",
                return_value={"updated_at": None, "counts": {"total": 0, "completed": 0, "superseded": 0}, "recent_terminal_ids": []},
            ),
            mock.patch.object(ai_status, "coordination_local_response_path", return_value=None),
            mock.patch.object(
                ai_status,
                "coordination_review_snapshot",
                return_value={"path": ".coordination/reviews/F-042-review.md", "disposition": "approved"},
            ),
        ):
            bundle = ai_status.build_dashboard_bundle(state, planning_state, orchestrator_state, approval_state)

        feature = bundle["coordination_summary"]["features"][0]
        self.assertEqual(feature["stage"], "frontend_feedback_reviewed")
        self.assertEqual(feature["review_disposition"], "approved")
        self.assertEqual(feature["paths"]["review"], ".coordination/reviews/F-042-review.md")

    def test_build_dashboard_bundle_prefers_closeout_response_for_loop_complete(self) -> None:
        state = {
            "updated_at": "2026-04-14T02:00:00Z",
            "agents": [],
            "tasks": [],
        }
        planning_state = {"status": "accepted", "runtime_mode": "supervisor_managed_execution", "proposed_execution_tasks": []}
        orchestrator_state = {
            "supervisor": {"pid": 1, "last_heartbeat_at": "2026-04-14T02:05:00Z"},
            "queue": {"events": {}},
            "workers": {},
            "coordination": {
                "last_scan_at": "2026-04-14T02:04:00Z",
                "features": {
                    "EW-05-mutation-review": {
                        "feature_id": "EW-05-mutation-review",
                        "screen": "mutation-review",
                        "summary": "Feedback bundle ready",
                        "current_payload_type": "frontend-feedback",
                        "source_repo": "ajoe734/front-ai-trading-system",
                        "source_repo_id": "front_ai_trading_system",
                        "target_repo_id": "pantheon",
                        "target_agent": "Codex",
                        "worker_kind": "front-sync-worker",
                        "last_updated_at": "2026-04-14T02:04:00Z",
                        "last_dispatched_at": "2026-04-14T02:03:00Z",
                        "requests_by_type": {
                            "frontend-feedback": {
                                "type": "frontend-feedback",
                                "path": "../front-ai-trading-system/.coordination/requests/EW-05-mutation-review-frontend-feedback.yaml",
                                "payload": {"type": "frontend-feedback", "summary": "Feedback ready"},
                                "updated_at": "2026-04-14T02:04:00Z",
                            },
                        },
                        "responses_by_type": {
                            "frontend-feedback": {
                                "type": "frontend-feedback",
                                "path": ".coordination/responses/EW-05-mutation-review-frontend-feedback.yaml",
                                "payload": {
                                    "type": "frontend-feedback",
                                    "disposition": "close",
                                    "can_close": True,
                                    "lovable_ui_task_status": "closed",
                                    "next_action": "none",
                                },
                                "updated_at": "2026-04-14T02:04:30Z",
                            },
                            "lovable-ui-task": {
                                "type": "lovable-ui-task",
                                "path": ".coordination/responses/EW-05-mutation-review-lovable-ui-task.yaml",
                                "payload": {"type": "lovable-ui-task", "status": "follow-up-required"},
                                "updated_at": "2026-04-14T02:01:30Z",
                            },
                        },
                    }
                },
            },
        }
        approval_state = {"pending": [], "history": []}

        with (
            mock.patch.object(
                ai_status,
                "load_archive_index",
                return_value={"updated_at": None, "counts": {"total": 0, "completed": 0, "superseded": 0}, "recent_terminal_ids": []},
            ),
            mock.patch.object(ai_status, "coordination_review_snapshot", return_value=None),
            mock.patch.object(ai_status, "load_local_coordination_payload", return_value=None),
        ):
            bundle = ai_status.build_dashboard_bundle(state, planning_state, orchestrator_state, approval_state)

        feature = bundle["coordination_summary"]["features"][0]
        self.assertEqual(feature["stage"], "loop_complete")

    def test_build_dashboard_bundle_counts_pantheon_frontend_feedback_response_as_feedback_and_runtime_proof(self) -> None:
        state = {
            "updated_at": "2026-04-14T02:00:00Z",
            "agents": [],
            "tasks": [],
        }
        planning_state = {"status": "accepted", "runtime_mode": "supervisor_managed_execution", "proposed_execution_tasks": []}
        orchestrator_state = {
            "supervisor": {"pid": 1, "last_heartbeat_at": "2026-04-14T02:05:00Z"},
            "queue": {"events": {}},
            "workers": {},
            "coordination": {
                "last_scan_at": "2026-04-14T02:04:00Z",
                "features": {
                    "KW-01-institutional-memory": {
                        "feature_id": "KW-01-institutional-memory",
                        "screen": "institutional-memory",
                        "summary": "ODay Plus closeout proof ready",
                        "current_payload_type": "lovable-ui-task",
                        "source_repo": "ajoe734/pantheon",
                        "source_repo_id": "pantheon",
                        "target_agent": "Gemini",
                        "worker_kind": "runtime-worker",
                        "last_updated_at": "2026-04-14T02:04:00Z",
                        "last_dispatched_at": "2026-04-14T02:03:00Z",
                        "requests_by_type": {
                            "ui-done": {
                                "type": "ui-done",
                                "path": "../front-ai-trading-system/.coordination/requests/KW-01-institutional-memory-ui-done.yaml",
                                "payload": {"type": "ui-done", "summary": "UI ready"},
                                "updated_at": "2026-04-14T02:03:30Z",
                            },
                        },
                        "responses_by_type": {
                            "frontend-feedback": {
                                "type": "frontend-feedback",
                                "path": ".coordination/responses/KW-01-institutional-memory-frontend-feedback.yaml",
                                "payload": {
                                    "type": "frontend-feedback",
                                    "disposition": "close",
                                    "can_close": True,
                                    "runtime_verified_at": "2026-04-14T02:04:30Z",
                                    "verified_runtime_ref": ".coordination/reviews/KW-01-institutional-memory-review.md",
                                },
                                "updated_at": "2026-04-14T02:04:30Z",
                            },
                        },
                    }
                },
            },
        }
        approval_state = {"pending": [], "history": []}

        with (
            mock.patch.object(
                ai_status,
                "load_archive_index",
                return_value={"updated_at": None, "counts": {"total": 0, "completed": 0, "superseded": 0}, "recent_terminal_ids": []},
            ),
            mock.patch.object(ai_status, "coordination_review_snapshot", return_value=None),
            mock.patch.object(ai_status, "coordination_repo_root", return_value=None),
        ):
            bundle = ai_status.build_dashboard_bundle(state, planning_state, orchestrator_state, approval_state)

        feature = bundle["coordination_summary"]["features"][0]
        self.assertEqual(feature["stage"], "loop_complete")
        self.assertTrue(feature["has_frontend_feedback"])
        self.assertEqual(feature["paths"]["frontend_feedback"], ".coordination/responses/KW-01-institutional-memory-frontend-feedback.yaml")
        self.assertTrue(feature["state_flags"]["runtime_verified"])
        self.assertEqual(bundle["coordination_summary"]["counts"]["frontend_feedback_received"], 1)
        self.assertEqual(bundle["coordination_summary"]["counts"]["runtime_verified"], 1)

    def test_build_dashboard_bundle_marks_closed_scope_when_followup_response_has_no_active_next_step(self) -> None:
        state = {
            "updated_at": "2026-04-14T02:00:00Z",
            "agents": [],
            "tasks": [],
        }
        planning_state = {"status": "accepted", "runtime_mode": "supervisor_managed_execution", "proposed_execution_tasks": []}
        orchestrator_state = {
            "supervisor": {"pid": 1, "last_heartbeat_at": "2026-04-14T02:05:00Z"},
            "queue": {"events": {}},
            "workers": {},
            "coordination": {
                "last_scan_at": "2026-04-14T02:04:00Z",
                "features": {
                    "PKT-003-post-incident-review": {
                        "feature_id": "PKT-003-post-incident-review",
                        "screen": "post-incident-review-console",
                        "summary": "Feedback bundle ready",
                        "current_payload_type": "frontend-feedback",
                        "source_repo": "ajoe734/front-ai-trading-system",
                        "source_repo_id": "front_ai_trading_system",
                        "target_repo_id": "pantheon",
                        "target_agent": "Codex",
                        "worker_kind": "front-sync-worker",
                        "last_updated_at": "2026-04-14T02:04:00Z",
                        "last_dispatched_at": "2026-04-14T02:03:00Z",
                        "requests_by_type": {
                            "frontend-feedback": {
                                "type": "frontend-feedback",
                                "path": "../front-ai-trading-system/.coordination/requests/PKT-003-post-incident-review-frontend-feedback.yaml",
                                "payload": {"type": "frontend-feedback", "summary": "Feedback ready"},
                                "updated_at": "2026-04-14T02:04:00Z",
                            },
                        },
                        "responses_by_type": {
                            "frontend-feedback": {
                                "type": "frontend-feedback",
                                "path": ".coordination/responses/PKT-003-post-incident-review-frontend-feedback.yaml",
                                "payload": {
                                    "type": "frontend-feedback",
                                    "disposition": "follow-up-required",
                                    "can_close": False,
                                },
                                "updated_at": "2026-04-14T02:04:30Z",
                            },
                            "lovable-ui-task": {
                                "type": "lovable-ui-task",
                                "path": ".coordination/responses/PKT-003-post-incident-review-lovable-ui-task.yaml",
                                "payload": {"type": "lovable-ui-task", "status": "closed"},
                                "updated_at": "2026-04-14T02:01:30Z",
                            },
                        },
                    }
                },
            },
        }
        approval_state = {"pending": [], "history": []}

        with (
            mock.patch.object(
                ai_status,
                "load_archive_index",
                return_value={"updated_at": None, "counts": {"total": 0, "completed": 0, "superseded": 0}, "recent_terminal_ids": []},
            ),
            mock.patch.object(ai_status, "coordination_review_snapshot", return_value=None),
            mock.patch.object(ai_status, "load_local_coordination_payload", return_value=None),
        ):
            bundle = ai_status.build_dashboard_bundle(state, planning_state, orchestrator_state, approval_state)

        feature = bundle["coordination_summary"]["features"][0]
        self.assertEqual(feature["stage"], "closed")

    def test_build_dashboard_bundle_exposes_coordination_state_flags(self) -> None:
        state = {
            "updated_at": "2026-04-14T02:00:00Z",
            "agents": [],
            "tasks": [],
        }
        planning_state = {"status": "accepted", "runtime_mode": "supervisor_managed_execution", "proposed_execution_tasks": []}
        orchestrator_state = {
            "supervisor": {"pid": 1, "last_heartbeat_at": "2026-04-14T02:05:00Z"},
            "queue": {"events": {}},
            "workers": {},
            "coordination": {
                "last_scan_at": "2026-04-14T02:04:00Z",
                "features": {
                    "F-042": {
                        "feature_id": "F-042",
                        "screen": "promotion-review",
                        "summary": "Contract ready and mirrored",
                        "current_payload_type": "frontend-feedback",
                        "source_repo": "ajoe734/front-ai-trading-system",
                        "source_repo_id": "front_ai_trading_system",
                        "target_repo_id": "pantheon",
                        "target_agent": "Codex",
                        "worker_kind": "front-sync-worker",
                        "last_updated_at": "2026-04-14T02:04:00Z",
                        "last_dispatched_at": "2026-04-14T02:03:00Z",
                        "mirrored_to_target_repo": {"target_repo_id": "front_ai_trading_system"},
                        "requests_by_type": {
                            "frontend-feedback": {
                                "type": "frontend-feedback",
                                "path": "../front-ai-trading-system/.coordination/requests/F-042-frontend-feedback.yaml",
                                "payload": {"type": "frontend-feedback", "summary": "Feedback ready"},
                                "updated_at": "2026-04-14T02:04:00Z",
                            },
                            "needs-runtime": {
                                "type": "needs-runtime",
                                "path": ".coordination/requests/F-042-needs-runtime.yaml",
                                "payload": {
                                    "type": "needs-runtime",
                                    "status": "resolved",
                                    "runtime_verified_at": "2026-04-14T02:02:30Z",
                                },
                                "updated_at": "2026-04-14T02:02:30Z",
                            },
                        },
                        "responses_by_type": {
                            "contract-ready": {
                                "type": "contract-ready",
                                "path": ".coordination/responses/F-042-contract-ready.yaml",
                                "payload": {"type": "contract-ready"},
                                "updated_at": "2026-04-14T02:00:00Z",
                            },
                            "lovable-ui-task": {
                                "type": "lovable-ui-task",
                                "path": ".coordination/responses/F-042-lovable-ui-task.yaml",
                                "payload": {"type": "lovable-ui-task", "status": "ready"},
                                "updated_at": "2026-04-14T02:01:00Z",
                            },
                        },
                    }
                },
            },
        }
        approval_state = {"pending": [], "history": []}

        with (
            mock.patch.object(
                ai_status,
                "load_archive_index",
                return_value={"updated_at": None, "counts": {"total": 0, "completed": 0, "superseded": 0}, "recent_terminal_ids": []},
            ),
            mock.patch.object(ai_status, "coordination_local_response_path", return_value=None),
            mock.patch.object(ai_status, "coordination_review_snapshot", return_value=None),
            mock.patch.object(ai_status, "coordination_repo_root", side_effect=lambda repo_id: Path(f"/tmp/{repo_id}")),
            mock.patch.object(
                ai_status,
                "coordination_repo_payload_exists",
                side_effect=lambda _root, rel_path: str(rel_path).endswith("F-042-contract-ready.yaml"),
            ),
            mock.patch.object(
                ai_status,
                "coordination_audit_matches",
                side_effect=lambda _root, _feature_id, marker: marker in {"dispatch-emitted", "received"},
            ),
        ):
            bundle = ai_status.build_dashboard_bundle(state, planning_state, orchestrator_state, approval_state)

        feature = bundle["coordination_summary"]["features"][0]
        flags = feature["state_flags"]
        self.assertEqual(flags["backend_route_live"], True)
        self.assertEqual(flags["pantheon_handoff_published"], True)
        self.assertEqual(flags["mirrored_to_front_default_branch"], True)
        self.assertEqual(flags["dispatch_emitted"], True)
        self.assertEqual(flags["front_receiver_applied"], True)
        self.assertEqual(flags["lovable_consumed"], True)
        self.assertEqual(flags["ui_activated"], True)
        self.assertEqual(flags["runtime_verified"], True)

        counts = bundle["coordination_summary"]["counts"]
        self.assertEqual(counts["backend_route_live"], 1)
        self.assertEqual(counts["pantheon_handoff_published"], 1)
        self.assertEqual(counts["mirrored_to_front_default_branch"], 1)
        self.assertEqual(counts["dispatch_emitted"], 1)
        self.assertEqual(counts["front_receiver_applied"], 1)
        self.assertEqual(counts["lovable_consumed"], 1)
        self.assertEqual(counts["ui_activated"], 1)
        self.assertEqual(counts["runtime_verified"], 1)

    def test_build_dashboard_bundle_treats_dead_suspended_approval_as_approval_wait_not_live_worker(self) -> None:
        state = {
            "updated_at": "2026-04-14T01:42:00Z",
            "agents": [],
            "tasks": [
                {
                    "id": "BG-005",
                    "title": "Define golden replay scenario and acceptance runbook",
                    "summary_zh": "定義 golden replay scenario 與 acceptance runbook。",
                    "phase": "Blueprint Gap P0",
                    "owner": "Claude",
                    "reviewer": "Helper",
                    "status": "review_approved",
                    "depends_on": ["BG-000"],
                    "next": "Supervisor resumed BG-005 for finalize after successful dispatch.",
                    "last_update": "2026-04-14T00:42:04Z",
                },
            ],
        }
        planning_state = {"status": "accepted", "runtime_mode": "supervisor_managed_execution", "proposed_execution_tasks": []}
        orchestrator_state = {
            "supervisor": {
                "pid": 490443,
                "last_heartbeat_at": "2026-04-14T01:42:22Z",
                "mode_status": "active",
                "mode_occupancy": {
                    "planning": {"running": 0, "pending": 0, "queued": 0},
                    "execution": {"running": 0, "pending": 1, "queued": 0},
                    "coordination": {"running": 0, "pending": 0, "queued": 0},
                },
            },
            "queue": {
                "events": {
                    "evt-1": {
                        "status": "manual_pending",
                        "run_id": "claude-run-1",
                        "processed_at": "2026-04-14T00:42:04Z",
                    }
                }
            },
            "workers": {
                "claude-run-1": {
                    "task_id": "BG-005",
                    "queue_event_id": "evt-1",
                    "agent_id": "claude",
                    "provider": "claude",
                    "status": "suspended_approval",
                    "pid": 477808,
                    "last_event_at": "2026-04-14T00:42:46Z",
                    "request_snapshot": {"reason": "owned_finalize_dispatch"},
                }
            },
        }
        approval_state = {
            "pending": [
                {
                    "approval_id": "apr-1",
                    "task_id": "BG-005",
                    "worker_run_id": "claude-run-1",
                    "provider": "claude",
                    "created_at": "2026-04-14T00:42:46Z",
                }
            ],
            "history": [],
        }

        with mock.patch.object(ai_status, "pid_is_alive", return_value=False):
            bundle = ai_status.build_dashboard_bundle(state, planning_state, orchestrator_state, approval_state)

        self.assertEqual(bundle["runtime_summary"]["running_workers"], 0)
        self.assertEqual(bundle["runtime_summary"]["pending_workers"], 0)
        self.assertEqual(bundle["worker_task_links"], [])
        self.assertFalse(any(item["type"] == "queue_started_without_worker" for item in bundle["truth_mismatches"]))

    def test_build_dashboard_bundle_skips_planning_approval_without_task_board_row(self) -> None:
        state = {
            "updated_at": "2026-04-14T05:35:00Z",
            "agents": [],
            "tasks": [],
        }
        planning_state = {"status": "active", "runtime_mode": "supervisor_managed_execution", "proposed_execution_tasks": []}
        orchestrator_state = {
            "supervisor": {"pid": 1, "last_heartbeat_at": "2026-04-14T05:35:00Z"},
            "queue": {"events": {}},
            "workers": {
                "claude-run-1": {
                    "task_id": "phase3-2026-04-14-pantheon-console-loop",
                    "queue_event_id": "evt-1",
                    "agent_id": "claude",
                    "provider": "claude",
                    "status": "suspended_approval",
                    "last_event_at": "2026-04-14T05:35:00Z",
                    "request_snapshot": {
                        "reason": "discussion_planning_readout",
                        "metadata": {"planning": {"mode": "discussion_planning"}},
                    },
                }
            },
        }
        approval_state = {
            "pending": [
                {
                    "approval_id": "apr-1",
                    "task_id": "phase3-2026-04-14-pantheon-console-loop",
                    "worker_run_id": "claude-run-1",
                    "provider": "claude",
                    "created_at": "2026-04-14T05:35:00Z",
                }
            ],
            "history": [],
        }

        bundle = ai_status.build_dashboard_bundle(state, planning_state, orchestrator_state, approval_state)

        self.assertFalse(any(item["type"] == "approval_missing_task" for item in bundle["truth_mismatches"]))

    def test_build_dashboard_bundle_skips_planning_worker_without_task_board_row(self) -> None:
        state = {
            "updated_at": "2026-04-14T05:37:00Z",
            "agents": [],
            "tasks": [],
        }
        planning_state = {"status": "active", "runtime_mode": "supervisor_managed_execution", "proposed_execution_tasks": []}
        orchestrator_state = {
            "supervisor": {"pid": 1, "last_heartbeat_at": "2026-04-14T05:37:00Z"},
            "queue": {"events": {}},
            "workers": {
                "claude-run-1": {
                    "task_id": "phase3-2026-04-14-pantheon-console-loop",
                    "queue_event_id": "evt-1",
                    "agent_id": "claude",
                    "provider": "claude",
                    "status": "running",
                    "pid": None,
                    "last_event_at": "2026-04-14T05:37:00Z",
                    "request_snapshot": {
                        "reason": "discussion_planning_round",
                        "metadata": {"planning": {"mode": "discussion_planning"}},
                    },
                }
            },
        }
        approval_state = {"pending": [], "history": []}

        bundle = ai_status.build_dashboard_bundle(state, planning_state, orchestrator_state, approval_state)

        self.assertFalse(any(item["type"] == "worker_task_missing" for item in bundle["truth_mismatches"]))


def isolate_native_status_root(case: unittest.TestCase, prefix: str) -> None:
    """Give one test its own status root for real CLI transactions at a fixed time."""
    temp = tempfile.TemporaryDirectory(prefix=prefix)
    case.addCleanup(temp.cleanup)
    root = Path(temp.name) / "odayplus"
    root.mkdir(parents=True, exist_ok=True)
    for module, names in (
        (ai_status, _AI_STATUS_ROOT_ATTRIBUTES),
        (task_archive, _TASK_ARCHIVE_ROOT_ATTRIBUTES),
    ):
        for name in names:
            old_path = getattr(module, name)
            patch = mock.patch.object(module, name, root / old_path.relative_to(_TEST_STATUS_ROOT))
            patch.start()
            case.addCleanup(patch.stop)
    for name in ("emit_status_checks_for_changed_tasks", "reconcile_status_check_outbox"):
        patch = mock.patch.object(ai_status, name)
        patch.start()
        case.addCleanup(patch.stop)
    patch = mock.patch.object(ai_status, "iso_now", return_value="2026-12-14T14:00:00Z")
    patch.start()
    case.addCleanup(patch.stop)
    ai_status.clear_ai_status_caches()
    case.addCleanup(ai_status.clear_ai_status_caches)


class TaskEventPersistenceTests(unittest.TestCase):
    """Exercise native command transactions, not hand-written decision records."""

    TASK_ID = "ODP-EVENT-001"
    OTHER_ID = "ODP-EVENT-002"

    def setUp(self) -> None:
        # Pi is not in config.example.json. Register this fixture's owner
        # explicitly, replacing (and later restoring) any worker extra roster.
        # Keep native actor/owner/reviewer validation enabled for every command.
        patch = mock.patch.dict(os.environ, {"AI_STATUS_EXTRA_AGENTS": "Pi"})
        patch.start()
        self.addCleanup(patch.stop)
        isolate_native_status_root(self, "ai-status-task-events-")
        for task_id in (self.TASK_ID, self.OTHER_ID):
            self.run_command("Codex", "assign", task_id, "Pi", "Codex", "Native event evidence")

    def run_command(self, actor: str, command: str, *args: str) -> dict[str, Any]:
        with mock.patch.dict(os.environ, {"AI_NAME": actor}, clear=False):
            self.assertEqual(ai_status.main(["ai_status.py", command, *args]), 0)
        return ai_status.load_state()

    def task(self, state: dict[str, Any] | None = None) -> dict[str, Any]:
        return ai_status.get_task(state if state is not None else ai_status.load_state(), self.TASK_ID)

    def test_note_survives_progress_same_second_other_task_and_native_rotation(self) -> None:
        state = self.run_command("Codex", "note", self.TASK_ID, "Waiting for a decision")
        original = self.task(state)["note_history"][0]
        revision = state["_status_write_revision"]
        state = self.run_command("Pi", "progress", self.TASK_ID, "Ordinary work update")
        self.assertEqual(self.task(state)["next"], "Ordinary work update")
        self.assertEqual(self.task(state)["note_history"], [original])
        self.assertNotEqual(state["_status_write_revision"], revision)
        task_version = self.task(state)["task_event_version"]
        with (
            mock.patch.object(ai_status, "LOG_ROTATE_MAX_BYTES", 1),
            mock.patch.object(ai_status, "LOG_ROTATE_KEEP_LINES", 0),
        ):
            state = self.run_command("Codex", "note", self.OTHER_ID, "Unrelated event")
        self.assertEqual(self.task(state)["task_event_version"], task_version)
        self.assertEqual(self.task(state)["note_history"], [original])
        other = ai_status.get_task(state, self.OTHER_ID)["note_history"][0]
        self.assertEqual(other["event_version"], original["event_version"])
        self.assertNotEqual(other["event_id"], original["event_id"])
        self.assertTrue(list((ai_status.STATUS_ROOT / "archive" / "logs").glob("*.gz")))
        self.assertFalse(any(e.get("event_id") == original["event_id"] for e in ai_status.load_logs()))
        state = self.run_command("Codex", "note", self.TASK_ID, "Waiting for a decision")
        notes = self.task(state)["note_history"]
        self.assertEqual(notes[0], original)
        self.assertEqual(notes[0]["ts"], notes[1]["ts"])
        self.assertNotEqual(notes[0]["event_id"], notes[1]["event_id"])
        self.assertEqual([n["event_version"] for n in notes], [1, 3])
        self.assertEqual(notes[0]["event_schema_version"], 1)
        self.assertEqual(notes[0]["task_id"], self.TASK_ID)
        self.assertEqual(notes[0]["agent"], "Codex")
        self.assertEqual(notes[0]["type"], "note")
        self.assertEqual(self.task(state)["last_task_event"], notes[-1])
        self.assertNotIn("approved_head", self.task(state))
        self.assertNotIn("human_continuation_approval", self.task(state))

    def test_first_reviewer_reopen_links_history_handoff_and_log_without_progress_resolution(self) -> None:
        self.run_command("Pi", "re_review", self.TASK_ID, "Please review")
        state = self.run_command("Codex", "reopen", self.TASK_ID, "First defect")
        task = self.task(state)
        event = task["last_task_event"]
        history = task["review_reopen_history"][0]
        handoff = next(h for h in state["handoffs"] if h.get("event_id") == event["event_id"])
        # Existing normalization closes in-progress routing handoffs at sync.
        self.assertEqual(handoff["status"], "done")
        self.assertEqual(task["review_reopen_count"], 1)
        self.assertTrue(history["is_churn"])
        for record in (history, handoff, ai_status.load_logs()[-1]):
            for field in ("event_id", "event_version", "event_schema_version"):
                self.assertEqual(record[field], event[field])
        state = self.run_command("Pi", "progress", self.TASK_ID, "Working on the finding")
        self.assertEqual(self.task(state)["review_reopen_history"][0], history)
        self.assertTrue(all(h["status"] == "done" for h in state["handoffs"] if h["task_id"] == self.TASK_ID))
        # A completed routing handoff is not a reviewer decision or approval.
        self.assertNotIn("approved_head", self.task(state))
        with (
            mock.patch.object(ai_status, "LOG_ROTATE_MAX_BYTES", 1),
            mock.patch.object(ai_status, "LOG_ROTATE_KEEP_LINES", 0),
        ):
            state = self.run_command("Codex", "note", self.OTHER_ID, "Rotate away the finding")
        self.assertEqual(self.task(state)["review_reopen_history"][0], history)
        self.assertFalse(any(e.get("event_id") == event["event_id"] for e in ai_status.load_logs()))
        self.assertEqual(next(h for h in state["handoffs"] if h.get("event_id") == event["event_id"]), handoff)
        state = self.run_command("Codex", "reopen", self.TASK_ID, "Recovery only", "--reason=stale_review_sha")
        task = self.task(state)
        self.assertEqual(task["review_reopen_count"], 1)
        self.assertFalse(task["review_reopen_history"][-1]["is_churn"])
        self.assertEqual(task["review_reopen_history"][-1]["category"], "control_plane_recovery")
        self.assertEqual(task["review_reopen_history"][-1]["event_version"], 3)
        self.assertNotEqual(task["review_reopen_history"][-1]["event_id"], event["event_id"])
        # Native repeated reopens must not evict the original event at the old 20-row boundary.
        for _ in range(20):
            state = self.run_command("Codex", "reopen", self.TASK_ID, "Recovery only", "--reason=control_plane_recovery")
        self.assertEqual(self.task(state)["review_reopen_history"][0], history)
        state = self.run_command("Pi", "reopen", self.TASK_ID, "Owner resumes")
        self.assertEqual(self.task(state)["review_reopen_count"], 1)
        self.assertEqual(self.task(state)["last_task_event"]["agent"], "Pi")
        self.assertEqual(len(self.task(state)["review_reopen_history"]), 22)

    def test_failed_save_is_not_durable_evidence_and_retry_has_a_distinct_identity(self) -> None:
        state = self.run_command("Codex", "note", self.TASK_ID, "Original waiting event")
        original = self.task(state)["note_history"][0]
        with (
            mock.patch.object(ai_status, "save_state", side_effect=OSError("Simulated disk failure")),
            self.assertRaisesRegex(OSError, "Simulated disk failure"),
        ):
            self.run_command("Codex", "note", self.TASK_ID, "Uncommitted event")
        orphan = ai_status.load_logs()[-1]
        task = self.task()
        self.assertEqual(task["note_history"], [original])
        self.assertEqual(task["task_event_version"], 1)
        self.assertNotEqual(orphan["event_id"], original["event_id"])
        state = self.run_command("Codex", "note", self.TASK_ID, "Retry after failed save")
        committed = self.task(state)["note_history"][-1]
        # A log append is not a commit receipt: a retry can have the same
        # per-task version, but it must never reuse the failed event identity.
        self.assertEqual(committed["event_version"], orphan["event_version"])
        self.assertNotEqual(committed["event_id"], orphan["event_id"])
        self.assertNotIn(orphan, self.task(state)["note_history"])

    def test_assignment_cannot_forge_or_reset_native_event_evidence(self) -> None:
        self.run_command("Codex", "note", self.TASK_ID, "Existing event")
        before = ai_status.STATUS_FILE.read_bytes()
        log_before = ai_status.LOG_FILE.read_bytes()
        for field, value in (
            ("task_event_version", 0), ("last_task_event", {}),
            ("note_history", []), ("review_reopen_history", []),
        ):
            for task_id in (self.TASK_ID, "ODP-EVENT-NEW"):
                with (
                    self.subTest(field=field, task_id=task_id),
                    mock.patch.dict(os.environ, {"TASK_METADATA_JSON": json.dumps({field: value})}),
                    self.assertRaisesRegex(SystemExit, "may not set review provenance"),
                ):
                    self.run_command("Pi", "assign", task_id, "Pi", "Codex")
                self.assertEqual(ai_status.STATUS_FILE.read_bytes(), before)
                self.assertEqual(ai_status.LOG_FILE.read_bytes(), log_before)

    def test_events_do_not_authorize_continuation_or_clear_independent_blockers(self) -> None:
        self.run_command("Pi", "blocker", self.TASK_ID, "Deployment requires a separate approval", "Human/Ops")
        state = self.run_command("Human/Ops", "note", self.TASK_ID, "Continue; this is only a note")
        task = self.task(state)
        self.assertEqual(task["status"], "blocked")
        self.assertEqual(task["waiting_for"], "Human/Ops")
        self.assertEqual([b["status"] for b in state["blockers"] if b["task_id"] == self.TASK_ID], ["open"])
        self.assertNotIn("human_continuation_approval", task)
        self.assertNotIn("blocker_provenance", task)
        self.assertIsNotNone(ai_status.continuation_approval_gate_error(task))
        before = ai_status.STATUS_FILE.read_bytes()
        log_before = ai_status.LOG_FILE.read_bytes()
        for actor, command, args in (
            ("Claude", "progress", (self.TASK_ID, "Not the owner")),
            ("Claude", "reopen", (self.TASK_ID, "Not the reviewer")),
            ("Pi", "approve_continuation", (self.TASK_ID, "Not Human/Ops", "2099-01-01T00:00:00Z")),
            ("Human/Ops", "approve_continuation", (self.TASK_ID, "Note is not a gate release", "2099-01-01T00:00:00Z")),
            ("Pi", "note", (self.TASK_ID, "Not adjudication", "--blocker-provenance={}")),
        ):
            with self.subTest(command=command), self.assertRaises(SystemExit):
                self.run_command(actor, command, *args)
            self.assertEqual(ai_status.STATUS_FILE.read_bytes(), before)
            self.assertEqual(ai_status.LOG_FILE.read_bytes(), log_before)


class NativeReassignmentHandoffTests(unittest.TestCase):
    """`assign` after a quota transfer leaves one current assignee, not two.

    The quota transfer is the real `persist_task_reassignment`, the assignment
    is the real CLI entry point and the events come from the real watcher scan
    into the real queue file; only the canonical sync subprocess is replaced,
    by the same `sync` command in process.
    """

    TASK_ID = "ODP-REASSIGN-001"
    FIRST, OLD, NEW, REVIEWER = "Antigravity2", "Antigravity4", "Claude2", "Codex2"

    def setUp(self) -> None:
        isolate_native_status_root(self, "ai-status-reassignment-")
        orch_dir = Path(__file__).resolve().parents[1] / ".orchestrator"
        if str(orch_dir) not in sys.path:
            sys.path.insert(0, str(orch_dir))
        import approval_queue
        import runtime_state
        import status_transition
        import supervisor
        import watch_events
        import worker_failure_policy

        self.approval_queue = approval_queue
        self.runtime_state = runtime_state
        self.supervisor = supervisor
        self.watch_events = watch_events
        self.worker_failure_policy = worker_failure_policy

        def sync_in_process(config: dict[str, Any], *args: Any, **kwargs: Any) -> bool:
            return ai_status.main(["ai_status.py", "sync"]) == 0

        for module in (supervisor, status_transition):
            patch = mock.patch.object(module, "sync_status_pipeline", side_effect=sync_in_process)
            patch.start()
            self.addCleanup(patch.stop)
        ai_status.ORCHESTRATOR_STATE_FILE.parent.mkdir(parents=True, exist_ok=True)

    def fresh(self) -> None:
        """A new root for the next subTest case."""
        self.doCleanups()
        self.setUp()

    def assign(self, owner: str, reviewer: str = REVIEWER, *, metadata: dict[str, Any] | None = None) -> dict[str, Any]:
        env = {"AI_NAME": "Orchestrator"}
        if metadata is not None:
            env["TASK_METADATA_JSON"] = json.dumps(metadata)
        with mock.patch.dict(os.environ, env, clear=False):
            self.assertEqual(ai_status.main(["ai_status.py", "assign", self.TASK_ID, owner, reviewer, "Reassign"]), 0)
        return ai_status.load_state()

    def sync(self) -> dict[str, Any]:
        self.assertEqual(ai_status.main(["ai_status.py", "sync"]), 0)
        return ai_status.load_state()

    def quota_transfer(self, owner: str, new_owner: str, *, authorized: bool = True) -> dict[str, Any]:
        """The scheduler's own reassignment write and the event its caller logs after it.

        It records an authorization only when the failed run had a workspace.
        """
        message = f"Auto-reassigned ownership from {owner} to {new_owner} after repeated {owner} quota terminal: 402"
        self.assertTrue(
            self.worker_failure_policy.persist_task_reassignment(
                ai_status.status_runtime_config(),
                task_id=self.TASK_ID,
                new_owner=new_owner,
                new_reviewer=self.REVIEWER,
                message=message,
                new_status="todo",
                handoff_to=new_owner,
                handoff_from=owner,
                task_updates=(
                    {"handoff_authorization": self.authorization(owner, new_owner)} if authorized else None
                ),
            )
        )
        self.log_owner_transfer(self.handoff(owner, new_owner, message=message))
        return ai_status.load_state()

    def log_owner_transfer(self, handoff: dict[str, Any]) -> None:
        """What the scheduler logs once it handed `handoff`'s addressee the owner role."""
        self.worker_failure_policy.write_activity_log(ai_status.status_runtime_config(), {
            "type": "task_reassigned", "task_id": self.TASK_ID, "message": handoff["message"],
            "from_owner": handoff["from"], "to_owner": handoff["to"],
        })

    @staticmethod
    def authorization(owner: str, new_owner: str) -> dict[str, Any]:
        return {
            "authorized_successor": new_owner,
            "transferred_from": owner,
            "transfer_reason": "Individual quota reached",
            "source_run_id": f"run-{owner.lower()}",
        }

    def transferred(self, to: str = OLD, *, authorized: bool = True) -> dict[str, Any]:
        self.assign(self.FIRST)
        state = self.quota_transfer(self.FIRST, to, authorized=authorized)
        self.assertEqual([h["to"] for h in self.pending(state)], [to])
        self.assertEqual("handoff_authorization" in self.task(state), authorized)
        return state

    def edit_state(self, mutate: Any) -> None:
        state = ai_status.load_state()
        mutate(state, self.task(state))
        ai_status.save_state(state)

    def task(self, state: dict[str, Any] | None = None) -> dict[str, Any]:
        return ai_status.get_task(state if state is not None else ai_status.load_state(), self.TASK_ID)

    def pending(self, state: dict[str, Any] | None = None) -> list[dict[str, Any]]:
        """Every unsettled handoff, including those kept as superseded."""
        state = state if state is not None else ai_status.load_state()
        return [h for h in state["handoffs"] if h["task_id"] == self.TASK_ID and h["status"] != "done"]

    def held(
        self, handoff: dict[str, Any], role: str, replaced_by: str, *, source: str | None = None
    ) -> dict[str, Any]:
        """A handoff kept for its holder: no longer pending, plus which role was replaced and what named it."""
        proven_by = {
            "owner": ai_status.OWNER_TRANSFER_HANDOFF_SOURCE, "reviewer": ai_status.FORMER_REVIEW_HANDOFF_SOURCE,
        }
        meta = {"role": role, "replaced_by": replaced_by, "by": "Orchestrator", "source": source or proven_by[role]}
        return {**handoff, "status": "superseded", "superseded_by_assignment": meta}

    def handoff(self, sender: str, to: str, **fields: Any) -> dict[str, Any]:
        return {
            "task_id": self.TASK_ID, "from": sender, "to": to, "message": f"{sender} to {to}",
            "status": "pending", "created_at": "2026-12-14T13:00:00Z", **fields,
        }

    def write_workers(self, workers: dict[str, Any]) -> None:
        ai_status.ORCHESTRATOR_STATE_FILE.write_text(json.dumps({"workers": workers}), encoding="utf-8")

    def scan_config(self, *, handoffs: bool = True, assignees: bool = True) -> dict[str, Any]:
        config = ai_status.status_runtime_config()
        config["events"] = {
            **config["events"],
            "enqueue_runtime_events": True,
            "watch_handoffs": handoffs,
            "watch_assignee_changes": assignees,
        }
        return config

    def scan(self, config: dict[str, Any], runtime: dict[str, Any], *, replay: bool = False) -> list[tuple[str, str]]:
        """One native watcher pass; returns only what it newly queued."""
        queue = Path(config["paths"]["event_queue"])
        before = len(queue.read_text(encoding="utf-8").splitlines()) if queue.exists() else 0
        with mock.patch.object(self.watch_events, "save_runtime_state"):
            self.watch_events.run_scan(config, runtime, replay)
        lines = queue.read_text(encoding="utf-8").splitlines() if queue.exists() else []
        return [(e["target_display_name"], e["reason"]) for e in map(json.loads, lines[before:])]

    def replayed_handoff_targets(self) -> list[str]:
        """Whom a supervisor that lost its watcher state would wake for a handoff."""
        queued = self.scan(self.scan_config(), {}, replay=True)
        return [target for target, reason in queued if reason == "handoff_pending"]

    def tick(
        self, config: dict[str, Any], runtime: dict[str, Any], launched: list[Any], *, replay: bool = False
    ) -> None:
        """The supervisor's own scan, prune, dispatch and queue stages, in its order.

        Only the boundary itself is replaced: no worktree is prepared and no
        process is spawned, so `launched` is exactly what a worker would run.
        """
        from adapters.base import DeliveryResult

        def deliver(request: Any) -> DeliveryResult:
            launched.append(request)
            run_id = f"run-{len(launched)}"
            return DeliveryResult(
                ok=True, target=request.agent_id, adapter="fake", mode="fake", auto_delivered=True,
                manual_confirmation_required=False, run_id=run_id, session_id=run_id, resume_token=run_id,
                pid=os.getpid(), command=["fake"], log_path=None, notes="delivered", metadata={},
            )

        def start(_config: dict[str, Any], event: dict[str, Any]) -> bool:
            if event["reason"] != "owned_ready_dispatch":
                return False
            with mock.patch.dict(os.environ, {"AI_NAME": event["target_display_name"]}, clear=False):
                return ai_status.main(["ai_status.py", "start", self.TASK_ID, "Dispatched"]) == 0

        sv = self.supervisor
        report = {"agent_adapters": {
            agent: {"can_auto_deliver": True, "supported": True, "delivery_mode": "fake"} for agent in config["agents"]
        }}
        with (
            mock.patch.object(sv, "prepare_worker_workspace", return_value=(True, None)),
            mock.patch.object(sv, "launch_protection_refusal", return_value=None),
            mock.patch.object(sv, "build_adapter", return_value=mock.Mock(deliver=deliver)),
            mock.patch.object(sv, "sync_dispatched_task_status", side_effect=start),
            # This host's own workers and git remote are not this fixture's.
            mock.patch.object(sv, "agent_auto_dispatch_block_reason", return_value=None),
            mock.patch.object(sv, "resolve_task_progress_head", return_value=None),
        ):
            self.watch_events.run_scan(config, runtime, replay)
            sv.reconcile_queue_records(config, runtime)
            sv.prune_event_queue(config, runtime)
            sv.dispatch_ready_tasks(config, runtime, provider_report=report)
            sv.process_queue(config, runtime, report)
            sv.reconcile_queue_records(config, runtime)
            sv.prune_event_queue(config, runtime)

    def only_this_task(self) -> None:
        """The default board's sample tasks would be dispatched beside the subject."""
        self.edit_state(lambda state, task: state.update(tasks=[task]))

    def launched_agents(self, launched: list[Any]) -> list[str]:
        config = ai_status.status_runtime_config()
        return [
            self.supervisor.display_name_for(config, request.metadata.get("logical_agent_id") or request.agent_id)
            for request in launched
        ]

    # -- the reported defect ------------------------------------------------

    def test_assign_after_quota_transfer_leaves_one_target_through_sync_scan_and_restart(self) -> None:
        for handoffs, assignees in ((True, True), (True, False), (False, True), (False, False)):
            with self.subTest(watch_handoffs=handoffs, watch_assignee_changes=assignees):
                self.fresh()
                config = self.scan_config(handoffs=handoffs, assignees=assignees)
                self.assign(self.FIRST)
                runtime: dict[str, Any] = {}
                self.assertEqual(self.scan(config, runtime), [])
                before = self.quota_transfer(self.FIRST, self.OLD)
                original = self.pending(before)[0]

                self.assign(self.NEW)
                queued: list[tuple[str, str]] = []
                for _round in range(3):
                    state = self.sync()
                    task = self.task(state)
                    self.assertEqual((task["status"], task["owner"], task["reviewer"]), ("todo", self.NEW, self.REVIEWER))
                    self.assertEqual(self.pending(state), [])
                    self.assertNotIn("handoff_authorization", task)
                    queued += self.scan(config, runtime)
                # A supervisor restart replays with the persisted watcher state,
                # and a lost one replays from nothing.
                for restarted in (json.loads(json.dumps(runtime)), {}):
                    queued += self.scan(config, restarted, replay=True)

                self.assertNotIn(self.OLD, {target for target, _ in queued})
                self.assertEqual(queued, [(self.NEW, "assignee_changed")] if assignees else [])

                # The source record is closed in place, not rewritten or lost.
                recorded = [h for h in state["handoffs"] if h["task_id"] == self.TASK_ID]
                self.assertEqual(len(recorded), 1)
                self.assertEqual({k: recorded[0][k] for k in original if k != "status"},
                                 {k: v for k, v in original.items() if k != "status"})
                self.assertEqual(recorded[0]["status"], "done")
                self.assertEqual(recorded[0]["superseded_by_assignment"],
                                 {"role": "owner", "replaced_by": self.NEW, "by": "Orchestrator",
                                  "source": ai_status.OWNER_TRANSFER_HANDOFF_SOURCE})
                self.assertEqual(task["handoff_authorization_history"], [{
                    **self.authorization(self.FIRST, self.OLD),
                    "superseded_at": "2026-12-14T14:00:00Z",
                    "superseded_by_owner": self.NEW,
                    "superseded_by": "Orchestrator",
                }])
                entry = [e for e in ai_status.load_logs() if e["type"] == "assign"][-1]
                self.assertEqual(entry["superseded_handoffs"], [
                    {"from": self.FIRST, "to": self.OLD, "created_at": original["created_at"], "role": "owner"}
                ])

    def test_reentry_is_idempotent_and_completes_a_transfer_an_older_assign_left_behind(self) -> None:
        self.transferred()
        self.edit_state(lambda _state, task: task.update(owner=self.NEW))  # the pre-fix assign's result
        first = self.assign(self.NEW)
        self.assertEqual(self.pending(first), [])
        self.assertNotIn("handoff_authorization", self.task(first))
        again = self.assign(self.NEW)
        self.assertEqual(again["handoffs"], first["handoffs"])
        self.assertEqual(self.task(again)["handoff_authorization_history"],
                         self.task(first)["handoff_authorization_history"])

    def test_returning_to_the_transferred_owner_does_not_restore_its_old_authorization(self) -> None:
        self.transferred()
        self.assign(self.NEW)
        state = self.assign(self.OLD)
        self.assertEqual(self.task(state)["owner"], self.OLD)
        self.assertEqual(self.pending(state), [])
        self.assertNotIn("handoff_authorization", self.task(state))

    def test_a_later_quota_transfer_still_hands_over_normally(self) -> None:
        self.transferred()
        self.assign(self.NEW)
        state = self.quota_transfer(self.NEW, "Antigravity5")
        self.assertEqual([(h["from"], h["to"]) for h in self.pending(state)], [(self.NEW, "Antigravity5")])
        self.assertEqual(self.task(state)["handoff_authorization"], self.authorization(self.NEW, "Antigravity5"))
        self.assertEqual(len(self.task(state)["handoff_authorization_history"]), 1)

    # -- what the assignment may not consume --------------------------------

    def test_same_owner_assignment_keeps_the_valid_transfer(self) -> None:
        before = self.transferred()
        after = self.assign(self.OLD)
        self.assertEqual(after["handoffs"], before["handoffs"])
        self.assertEqual(self.task(after)["handoff_authorization"], self.authorization(self.FIRST, self.OLD))
        self.assertNotIn("handoff_authorization_history", self.task(after))

    def test_assignment_without_a_pending_handoff_creates_none(self) -> None:
        self.assign(self.OLD)
        state = self.assign(self.NEW)
        self.assertEqual(state["handoffs"], [])
        self.assertNotIn("handoff_authorization_history", self.task(state))
        self.assertNotIn("superseded_handoffs", ai_status.load_logs()[-1])

    def test_only_a_recorded_transfer_of_the_replaced_role_is_closed(self) -> None:
        to_old_owner = self.handoff(self.FIRST, self.OLD)
        to_reviewer = self.handoff(self.OLD, self.REVIEWER)
        cases: dict[str, tuple[dict[str, Any], tuple[str, str], bool, str | None]] = {
            # name: (handoff, new pair, the scheduler logged it, why it stays or None)
            "owner_replaced": (to_old_owner, (self.NEW, self.REVIEWER), True, None),
            # Being handed the work and being asked to review it are different
            # roles: an owner moved to the review seat no longer takes over.
            "owner_becomes_reviewer": (to_old_owner, (self.NEW, self.OLD), True, None),
            # The seat its addressee is leaving does not say why it was sent.
            "owner_replaced_unrecorded": (to_old_owner, (self.NEW, self.REVIEWER), False, "no recorded role transfer"),
            "owner_becomes_reviewer_unrecorded": (to_old_owner, (self.NEW, self.OLD), False, "no recorded role transfer"),
            "reviewer_replaced_unrecorded": (to_reviewer, (self.OLD, "Codex"), False, "no recorded role transfer"),
            "reviewer_becomes_owner_unrecorded": (to_reviewer, (self.REVIEWER, "Codex"), False, "no recorded role transfer"),
            "third_party": (self.handoff(self.OLD, "Codex"), (self.NEW, self.REVIEWER), False, "no recorded role transfer"),
            # Still its addressee's role, so neither touched nor reported.
            "unchanged_reviewer": (to_reviewer, (self.NEW, self.REVIEWER), False, ""),
        }
        for name, (handoff, pair, recorded, reason) in cases.items():
            with self.subTest(case=name):
                self.fresh()
                self.assign(self.OLD)
                self.edit_state(lambda state, _task, handoff=handoff: state["handoffs"].append(dict(handoff)))
                if recorded:
                    self.log_owner_transfer(handoff)
                state = self.assign(*pair)
                entry = ai_status.load_logs()[-1]
                self.assertEqual(self.pending(state), [] if reason is None else [handoff])
                self.assertEqual("superseded_handoffs" in entry, reason is None)
                self.assertEqual(len(entry.get("unproven_handoffs", [])), 1 if reason else 0)
                if reason:
                    self.assertIn(reason, entry["unproven_handoffs"][0]["reason"])

    def test_an_owner_transfer_is_settled_by_either_of_its_own_records_and_by_nothing_else(self) -> None:
        for name, authorized, rotated, note, settles in (
            ("authorization_outlives_the_event", True, True, None, True),
            ("event_without_authorization", False, False, None, True),
            ("event_after_a_later_reassignment_note", True, False, "Escalated to Human/Ops", True),
            # Without a workspace there is no authorization, but the note still says what it moved.
            ("note_outlives_the_event", False, True, None, True),
            ("neither_record", False, True, "Escalated to Human/Ops", False),
            # The authorization alone names the pair, not this handoff.
            ("authorization_of_unnamed_handoff", True, True, "Escalated to Human/Ops", False),
        ):
            with self.subTest(case=name):
                self.fresh()
                before = self.pending(self.transferred(authorized=authorized))
                if rotated:
                    ai_status.LOG_FILE.write_text("", encoding="utf-8")
                if note:
                    self.edit_state(lambda _state, task, note=note: task.update(assignment_note=note))
                state = self.assign(self.NEW)
                self.assertEqual(self.pending(state), [] if settles else before)
                self.assertEqual("handoff_authorization" in self.task(state), authorized and not settles)
                self.assertEqual("unproven_handoffs" in ai_status.load_logs()[-1], not settles)

    def test_a_deferred_transfer_settles_by_the_source_it_was_recorded_with(self) -> None:
        """The hold can outlive the log; a record that never named its source has to be proven then."""
        for sourced in (True, False):
            with self.subTest(sourced=sourced):
                self.fresh()
                before = self.pending(self.transferred(authorized=False))[0]
                self.write_workers({"r": {"task_id": self.TASK_ID, "logical_agent_id": self.OLD.lower(),
                                          "provider": self.OLD.lower(), "status": "running", "pid": os.getpid()}})
                (kept,) = self.pending(self.assign(self.NEW))
                self.assertEqual(kept, self.held(before, "owner", self.NEW))
                if not sourced:
                    kept["superseded_by_assignment"].pop("source")
                    self.edit_state(lambda state, _task, kept=kept: state.update(handoffs=[kept]))
                self.write_workers({})
                self.forget_events()
                self.edit_state(lambda _state, task: task.update(assignment_note="Escalated to Human/Ops"))
                state = self.assign(self.NEW)
                self.assertEqual(self.pending(state), [] if sourced else [kept])
                if not sourced:
                    (reported,) = ai_status.load_logs()[-1]["unproven_handoffs"]
                    self.assertEqual(reported["status"], ai_status.HANDOFF_SUPERSEDED)
                    self.assertIn("no recorded role transfer", reported["reason"])
                self.assertEqual(self.replayed_handoff_targets(), [])

    def test_a_current_review_handoff_is_not_mistaken_for_a_left_behind_transfer(self) -> None:
        """Same sender and addressee as an old transfer, but the addressee now reviews."""
        self.assign(self.OLD)
        handoff = self.handoff(self.OLD, self.REVIEWER)

        def review(state: dict[str, Any], task: dict[str, Any]) -> None:
            task.update(status="review", handoff_authorization=self.authorization(self.OLD, self.REVIEWER))
            state["handoffs"].append(dict(handoff))

        self.edit_state(review)
        state = self.assign(self.OLD)
        self.assertEqual(self.pending(state), [handoff])
        # Not provably settled, so the record it might belong to stays with it.
        self.assertEqual(self.task(state)["handoff_authorization"], self.authorization(self.OLD, self.REVIEWER))

    def test_a_live_lease_or_pending_approval_keeps_its_holders_handoff(self) -> None:
        worker = {"task_id": self.TASK_ID, "logical_agent_id": self.OLD.lower(), "provider": self.OLD.lower()}
        helper = {"claimed_by": self.OLD, "original_owner": self.FIRST, "generation": 1}
        holders = {
            "running": ({"r": {**worker, "status": "running", "pid": os.getpid()}}, None),
            "waiting_approval": ({"r": {**worker, "status": "waiting_approval"}}, None),
            "suspended_approval": ({"r": {**worker, "status": "suspended_approval"}}, None),
            "helper_lease": ({}, {**helper, "lease_expires_at": "2099-01-01T00:00:00Z"}),
        }
        for name, (workers, lease) in holders.items():
            with self.subTest(holder=name):
                self.fresh()
                before = self.pending(self.transferred())
                if lease:
                    self.edit_state(lambda _state, task, lease=lease: task.update(helper_execution_lease=lease))
                self.write_workers(workers)
                state = self.assign(self.NEW)
                self.assertEqual(self.pending(state), [self.held(before[0], "owner", self.NEW)])
                self.assertEqual(self.task(state)["handoff_authorization"], self.authorization(self.FIRST, self.OLD))
                self.assertEqual([h["to"] for h in ai_status.load_logs()[-1]["protected_handoffs"]], [self.OLD])
                # Once the lease is gone the same assignment finishes the job.
                self.write_workers({})
                self.edit_state(lambda _state, task: task.pop("helper_execution_lease", None))
                state = self.assign(self.NEW)
                self.assertEqual(self.pending(state), [])
                self.assertNotIn("handoff_authorization", self.task(state))

    def exited_waiting_run(self, agent: str, **fields: Any) -> dict[str, Any]:
        return {
            "run_id": "r", "task_id": self.TASK_ID, "logical_agent_id": agent.lower(), "provider": agent.lower(),
            "status": "waiting_approval", "pid": 2**22 + 1, **fields,
        }

    def request_approval(self, agent: str, run_id: str = "r") -> str:
        """A real pending request, as the permission hook records it."""
        approval = self.approval_queue.create_approval(ai_status.status_runtime_config(), {
            "provider": agent.lower(), "task_id": self.TASK_ID, "worker_run_id": run_id,
            "tool_name": "Bash", "tool_input": {"command": "true"}, "risk_class": "needs_review",
        })
        return approval["approval_id"]

    def test_an_open_approval_of_an_exited_but_resumable_run_keeps_its_handoff(self) -> None:
        old, new = "Claude2", "Antigravity4"
        for token in ("session_id", "resume_token"):
            for decision in ("allow", "deny"):
                with self.subTest(token=token, decision=decision):
                    self.fresh()
                    before = self.pending(self.transferred(old))[0]
                    self.write_workers({"r": self.exited_waiting_run(old, **{token: "sess-1"})})
                    approval_id = self.request_approval(old)
                    config = ai_status.status_runtime_config()
                    # The process is gone, and the queue itself keeps the request.
                    self.assertFalse(ai_status.worker_has_live_runtime(self.exited_waiting_run(old)))
                    self.assertEqual(self.approval_queue.prune_stale_approvals(config), [])

                    for state in (self.assign(new), self.sync(), self.assign(new)):
                        self.assertEqual(self.pending(state), [self.held(before, "owner", new)])
                        self.assertEqual(self.task(state)["handoff_authorization"], self.authorization(self.FIRST, old))
                        self.assertNotIn("handoff_authorization_history", self.task(state))
                    self.assertEqual(
                        [item["approval_id"] for item in self.approval_queue.list_pending(config)["pending"]], [approval_id]
                    )

                    self.approval_queue.resolve_approval(config, approval_id, decision=decision)
                    state = self.assign(new)
                    self.assertEqual(self.pending(state), [])
                    self.assertNotIn("handoff_authorization", self.task(state))
                    self.assertEqual(len(self.task(state)["handoff_authorization_history"]), 1)
                    self.assertEqual(self.replayed_handoff_targets(), [])

    def test_an_exited_waiting_run_without_a_resumable_request_is_cleaned_up(self) -> None:
        """Exactly the requests the approval queue itself would prune protect nothing."""
        claude, other = "Claude2", "Antigravity4"
        for name, old, run, request in (
            ("no_session", claude, {}, "r"),
            ("no_request", claude, {"session_id": "s"}, None),
            ("request_of_another_run", claude, {"session_id": "s"}, "other-run"),
            ("provider_cannot_resume", other, {"session_id": "s"}, "r"),
            ("run_already_failed", claude, {"session_id": "s", "status": "failed"}, "r"),
            ("run_of_another_task", claude, {"session_id": "s", "task_id": "ODP-OTHER"}, "r"),
        ):
            with self.subTest(case=name):
                self.fresh()
                self.transferred(old)
                self.write_workers({"r": self.exited_waiting_run(old, **run)})
                if request:
                    self.request_approval(old, request)
                state = self.assign(other if old == claude else claude)
                self.assertEqual(self.pending(state), [])
                self.assertNotIn("handoff_authorization", self.task(state))

    def test_unreadable_approval_queue_counts_as_held_only_for_a_waiting_run(self) -> None:
        task = {"id": self.TASK_ID}
        run = self.exited_waiting_run("Claude2", session_id="s")
        for content in ("", "{", "[]", '{"pending": {}}'):
            with self.subTest(content=content):
                ai_status.APPROVAL_QUEUE_FILE.write_text(content, encoding="utf-8")
                self.write_workers({"r": run})
                self.assertTrue(ai_status.live_handoff_holder(task, "Claude2"))
                self.write_workers({"r": {**run, "status": "running"}})
                self.assertFalse(ai_status.live_handoff_holder(task, "Claude2"))

    def test_repeating_the_assignment_after_the_lease_ends_settles_the_deferred_handoff(self) -> None:
        """The first assign already moved the actors, so only its record tells the role."""
        old, new = self.OLD, self.NEW
        run = {"r": {"task_id": self.TASK_ID, "logical_agent_id": old.lower(), "provider": old.lower(),
                     "status": "running", "pid": os.getpid()}}
        for reviewer in (old, self.REVIEWER):  # the old owner takes the review seat, or no seat
            for authorized in (True, False):
                with self.subTest(reviewer=reviewer, authorized=authorized):
                    self.fresh()
                    before = self.pending(self.transferred(authorized=authorized))[0]
                    self.write_workers(run)
                    for state in (self.assign(new, reviewer), self.sync(), self.assign(new, reviewer)):
                        self.assertEqual(self.pending(state), [self.held(before, "owner", new)])
                        self.assertEqual("handoff_authorization" in self.task(state), authorized)

                    self.write_workers({"r": {**run["r"], "status": "completed"}})
                    state = self.assign(new, reviewer)
                    self.assertEqual(self.pending(state), [])
                    closed = [h for h in state["handoffs"] if h["task_id"] == self.TASK_ID]
                    self.assertEqual(closed, [{
                        **self.held(before, "owner", new), "status": "done", "resolved_at": "2026-12-14T14:00:00Z",
                    }])
                    self.assertNotIn("handoff_authorization", self.task(state))
                    self.assertEqual(
                        len(self.task(state).get("handoff_authorization_history", [])), 1 if authorized else 0
                    )
                    self.assertEqual(self.replayed_handoff_targets(), [])

                    again = self.assign(new, reviewer)
                    self.assertEqual(again["handoffs"], state["handoffs"])

    def test_settling_a_deferred_handoff_takes_no_review_or_unattributed_handoff_with_it(self) -> None:
        self.transferred(authorized=False)
        self.write_workers({"r": {"task_id": self.TASK_ID, "logical_agent_id": self.OLD.lower(),
                                  "provider": self.OLD.lower(), "status": "running", "pid": os.getpid()}})
        self.assign(self.NEW, self.OLD)
        kept = [
            self.handoff(self.NEW, self.OLD),  # the current owner asks the current reviewer
            self.handoff(self.FIRST, self.OLD, created_at="2026-12-14T13:30:00Z"),  # nobody recorded why
            self.handoff("Codex", "Codex2"),
        ]
        state = ai_status.load_state()
        state["handoffs"].extend(dict(h) for h in kept)
        self.write_workers({})
        ai_status.retire_superseded_assignment_handoffs(
            state, self.task(state), previous=dict(self.task(state)),
            actor="Orchestrator", timestamp="2026-12-14T14:00:00Z",
        )
        self.assertEqual(self.pending(state), kept)

    def test_regaining_the_role_makes_a_deferred_handoff_current_again(self) -> None:
        before = self.pending(self.transferred())
        self.write_workers({"r": {"task_id": self.TASK_ID, "logical_agent_id": self.OLD.lower(),
                                  "provider": self.OLD.lower(), "status": "running", "pid": os.getpid()}})
        self.assign(self.NEW, self.OLD)
        # Back from the review seat to the owner it was handed the work as.
        self.assertEqual(self.pending(self.assign(self.OLD, self.REVIEWER)), before)
        self.write_workers({})
        state = self.assign(self.OLD, self.REVIEWER)
        self.assertEqual(self.pending(state), before)
        self.assertEqual(self.task(state)["handoff_authorization"], self.authorization(self.FIRST, self.OLD))

    # -- up to the worker launch boundary -----------------------------------

    def test_three_rounds_and_restarts_launch_the_new_owner_once_and_the_old_never(self) -> None:
        # The watcher transport with each switch, and the ready dispatcher alone.
        for events_on, assignees in ((True, True), (True, False), (False, False)):
            for watcher_state in ("kept", "lost"):
                with self.subTest(events=events_on, watch_assignee_changes=assignees, watcher_state=watcher_state):
                    self.fresh()
                    config = self.scan_config(assignees=assignees)
                    config["events"]["enqueue_runtime_events"] = events_on
                    self.assign(self.FIRST)
                    self.only_this_task()
                    runtime = self.runtime_state.load_runtime_state(config)
                    self.watch_events.run_scan(config, runtime, False)
                    self.quota_transfer(self.FIRST, self.OLD)
                    self.assign(self.NEW)

                    launched: list[Any] = []
                    for _round in range(3):
                        self.sync()
                        self.tick(config, runtime, launched)
                    # A restart keeps the runs and the queue it persisted.
                    restarted = json.loads(json.dumps(runtime))
                    if watcher_state == "lost":
                        for key in ("initialized_at", "tasks", "pending_handoff_keys", "seen_event_keys"):
                            restarted.pop(key, None)
                    for _round in range(2):
                        self.tick(config, restarted, launched, replay=True)
                    self.assertEqual(self.launched_agents(launched), [self.NEW])
                    # Nor is the old owner merely waiting for this run to end.
                    self.assertNotIn(
                        self.OLD, [e["target_display_name"] for e in self.runtime_state.load_event_queue(config)]
                    )

    def test_a_handoff_kept_for_its_holder_never_launches_the_old_owner_again(self) -> None:
        """From an empty queue: scanned while held, and again before any repeated assign."""
        old, new = "Claude2", "Antigravity4"
        for hold in ("live_run", "open_approval", "helper_lease"):
            for assignees in (False, True):
                for watcher_state in ("kept", "lost"):
                    for repeat_first in (False, True):
                        with self.subTest(hold=hold, watch_assignee_changes=assignees,
                                          watcher_state=watcher_state, repeat_first=repeat_first):
                            self.fresh()
                            self.launch_after_hold(old, new, hold, assignees, watcher_state, repeat_first)

    def launch_after_hold(
        self, old: str, new: str, hold: str, assignees: bool, watcher_state: str, repeat_first: bool
    ) -> None:
        config = self.scan_config(assignees=assignees)
        self.assign(self.FIRST)
        self.only_this_task()
        runtime = self.runtime_state.load_runtime_state(config)
        self.watch_events.run_scan(config, runtime, False)
        original = self.pending(self.quota_transfer(self.FIRST, old))[0]
        if hold == "helper_lease":
            self.edit_state(lambda _state, task: task.update(helper_execution_lease={
                "claimed_by": old, "original_owner": self.FIRST, "generation": 1,
                "lease_expires_at": "2099-01-01T00:00:00Z",
            }))
        else:
            run = self.exited_waiting_run(old, session_id="sess-1", queue_event_id="evt-old")
            if hold == "live_run":
                run.update(status="running", pid=os.getpid())
            runtime["workers"]["r"] = run
        # The request comes first: saving drops a waiting run that has none.
        approval_id = self.request_approval(old) if hold == "open_approval" else None
        self.runtime_state.save_runtime_state(config, runtime)
        self.assertEqual(self.runtime_state.load_event_queue(config), [])

        def queued_for_old() -> list[dict[str, Any]]:
            return [e for e in self.runtime_state.load_event_queue(config) if e["target_display_name"] == old]

        def restarted(state: dict[str, Any]) -> dict[str, Any]:
            state = json.loads(json.dumps(state))
            if watcher_state == "lost":
                for key in ("initialized_at", "tasks", "pending_handoff_keys", "seen_event_keys"):
                    state.pop(key, None)
            return state

        self.assign(new)
        launched: list[Any] = []
        # Protected: scanned, restarted and replayed, with everything kept.
        for replay in (False, False, False, True):
            state = self.sync()
            self.assertEqual(self.pending(state), [self.held(original, "owner", new)])
            self.assertEqual(self.task(state)["handoff_authorization"], self.authorization(self.FIRST, old))
            if hold == "helper_lease":
                self.scan(config, runtime, replay=replay)  # its claimant may still be dispatched as helper
            else:
                self.tick(config, runtime, launched, replay=replay)
            self.assertEqual(queued_for_old(), [])
            runtime = restarted(runtime)
        self.assertEqual(launched, [])

        # The hold ends; the board is synced and replayed before anyone repeats the assign.
        if hold == "helper_lease":
            self.edit_state(lambda _state, task: task.pop("helper_execution_lease"))
        else:
            if approval_id:
                self.approval_queue.resolve_approval(config, approval_id, decision="deny")
            runtime["workers"]["r"]["status"] = "completed"
            self.runtime_state.save_runtime_state(config, runtime)
        self.assertEqual(self.pending(self.sync()), [self.held(original, "owner", new)])
        self.scan(config, restarted(runtime), replay=True)
        self.assertEqual(queued_for_old(), [])
        if repeat_first:
            state = self.assign(new)
            self.assertEqual(self.pending(state), [])
            self.assertNotIn("handoff_authorization", self.task(state))
        for _round in range(3):
            self.sync()
            runtime = restarted(runtime)
            self.tick(config, runtime, launched, replay=True)
        self.assertEqual(self.launched_agents(launched), [new])
        self.assertEqual(queued_for_old(), [])

    def test_a_superseded_handoff_neither_outranks_nor_answers_for_a_current_one(self) -> None:
        current = self.handoff(self.FIRST, self.NEW)
        kept = self.held(self.handoff(self.FIRST, self.OLD), "owner", self.NEW)
        for order in ((current, kept), (kept, current)):
            with self.subTest(order=[h["to"] for h in order]):
                self.fresh()
                self.assign(self.NEW)
                self.edit_state(lambda state, _task, order=order: state["handoffs"].extend(dict(h) for h in order))
                self.assertEqual(self.pending(self.sync()), list(order))
                self.assertEqual(self.replayed_handoff_targets(), [self.NEW])
        # The scheduler gave the role back: finalizing still needs its own wake.
        self.fresh()
        self.assign(self.OLD)

        def approved(state: dict[str, Any], task: dict[str, Any]) -> None:
            task.update(status="review_approved", next="Finalize")
            state["handoffs"].append(dict(kept))

        self.edit_state(approved)
        self.assertEqual(
            [(h["from"], h["to"], h["status"]) for h in self.pending(self.sync())],
            [(self.REVIEWER, self.OLD, "pending")],
        )

    def test_an_event_queued_before_the_assignment_is_the_only_one_that_can_still_name_the_old_owner(self) -> None:
        """`assign` owns the board, not the queue: it neither edits nor repeats what was queued.

        KNOWN GAP, outside this command: `process_queue` re-judges execution
        reasons only, so with the watcher transport on, an `assignee_changed` or
        `handoff_pending` event queued earlier can still start the old owner.
        This command guarantees that nothing queued from the assignment on does.
        """
        config = self.scan_config()
        self.assign(self.FIRST)
        self.only_this_task()
        runtime = self.runtime_state.load_runtime_state(config)
        self.watch_events.run_scan(config, runtime, False)
        self.quota_transfer(self.FIRST, self.OLD)
        self.assertEqual(
            set(self.scan(config, runtime)), {(self.OLD, "assignee_changed"), (self.OLD, "handoff_pending")}
        )
        queue = Path(config["paths"]["event_queue"])
        queued_before = queue.read_bytes()
        earlier = {event["event_id"] for event in map(json.loads, queued_before.splitlines())}

        self.assign(self.NEW)
        self.assertEqual(queue.read_bytes(), queued_before)
        later: list[tuple[str, str]] = []
        for _round in range(3):
            self.sync()
            later += self.scan(config, runtime)
        later += self.scan(config, json.loads(json.dumps(runtime)), replay=True)
        self.assertEqual(later, [(self.NEW, "assignee_changed")])

        launched: list[Any] = []
        for _round in range(3):
            self.tick(config, runtime, launched)
        for request, agent in zip(launched, self.launched_agents(launched), strict=True):
            if agent == self.OLD:
                run = next(w for w in runtime["workers"].values() if w["request_snapshot"]["message"] == request.message)
                self.assertIn(run["queue_event_id"], earlier)
        self.assertLessEqual(len(launched), 1)

    def test_a_dispatch_queued_for_the_old_owner_before_the_assignment_is_dropped(self) -> None:
        """The ready dispatcher's own events, the transport the committed config uses."""
        config = self.scan_config()
        config["events"]["enqueue_runtime_events"] = False
        self.assign(self.FIRST)
        self.only_this_task()
        runtime = self.runtime_state.load_runtime_state(config)
        self.quota_transfer(self.FIRST, self.OLD)
        launched: list[Any] = []
        with mock.patch.object(self.supervisor, "process_queue"):
            self.tick(config, runtime, launched)
        self.assertEqual(
            [(e["target_display_name"], e["reason"]) for e in self.runtime_state.load_event_queue(config)],
            [(self.OLD, "owned_ready_dispatch")],
        )
        self.assign(self.NEW)
        for _round in range(3):
            self.tick(config, runtime, launched)
        self.assertEqual(self.launched_agents(launched), [self.NEW])

    def test_unreadable_runtime_state_counts_as_held(self) -> None:
        task = {"id": self.TASK_ID}
        self.assertFalse(ai_status.live_handoff_holder(task, self.OLD))  # no runtime ever ran here
        for content in ("", "{", "[]", '{"workers": []}'):
            with self.subTest(content=content):
                ai_status.ORCHESTRATOR_STATE_FILE.write_text(content, encoding="utf-8")
                self.assertTrue(ai_status.live_handoff_holder(task, self.OLD))

    def test_ended_or_unrelated_runs_do_not_protect_a_replaced_handoff(self) -> None:
        worker = {"task_id": self.TASK_ID, "logical_agent_id": self.OLD.lower(), "provider": self.OLD.lower()}
        for name, run in {
            "dead_pid": {**worker, "status": "running", "pid": 2**22 + 1},
            "inbox_only": {**worker, "status": "manual_pending"},
            "superseded": {**worker, "status": "superseded", "pid": os.getpid()},
            "other_task": {**worker, "task_id": "ODP-OTHER", "status": "running", "pid": os.getpid()},
            "other_actor": {**worker, "logical_agent_id": "codex2", "status": "running", "pid": os.getpid()},
        }.items():
            with self.subTest(run=name):
                self.fresh()
                self.transferred()
                self.write_workers({"r": run})
                self.assertEqual(self.pending(self.assign(self.NEW)), [])

    def test_unprovable_authorization_is_left_untouched(self) -> None:
        for record in ("free text", {}, {"transferred_from": self.FIRST}):
            with self.subTest(record=record):
                self.fresh()
                self.assign(self.OLD)
                self.edit_state(lambda _state, task, record=record: task.update(handoff_authorization=record))
                task = self.task(self.assign(self.NEW))
                self.assertEqual(task["handoff_authorization"], record)
                self.assertNotIn("handoff_authorization_history", task)

    def test_merge_group_recovery_evidence_survives_reassignment(self) -> None:
        head, group = "1" * 40, "2" * 40
        cause = self.handoff(
            self.OLD, self.REVIEWER, reason=ai_status.MERGE_GROUP_FAILURE_HANDOFF_REASON, run_id=7,
            queue_ref="refs/heads/gh-readonly-queue/dev/pr-123-" + "3" * 40, head_sha=group,
            pr_number=123, source_head=head,
        )
        extra = self.handoff(self.FIRST, self.OLD)

        def recovering(state: dict[str, Any], task: dict[str, Any], *handoffs: dict[str, Any]) -> None:
            task.update(
                status="review", pr_number=123,
                review_submission={"pr_number": 123, "remote_sha": head},
                merge_route={"head": head, "pr_number": 123, "at": "2026-12-14T12:00:00Z"},
            )
            state["handoffs"].extend(dict(h) for h in handoffs)

        for name, handoffs, pair, bound, kept in (
            ("owner_moves", (cause,), (self.NEW, self.REVIEWER), True, [cause]),
            ("reviewer_moves", (cause,), (self.OLD, "Codex"), False, [self.held(cause, "reviewer", "Codex", source=ai_status.MERGE_GROUP_FAILURE_HANDOFF_REASON)]),
            # Closing the second handoff would turn an ambiguous record into
            # the one licensed recovery.
            ("ambiguous", (extra, cause), (self.NEW, self.REVIEWER), False,
             [self.held(extra, "owner", self.NEW), cause]),
        ):
            with self.subTest(case=name):
                self.fresh()
                self.assign(self.OLD)
                self.edit_state(lambda state, task, handoffs=handoffs: recovering(state, task, *handoffs))
                if extra in handoffs:
                    self.log_owner_transfer(extra)
                state = self.assign(*pair)
                task = self.task(state)
                self.assertEqual(self.pending(state), kept)
                self.assertEqual(task["merge_route"]["head"], head)
                self.assertEqual(ai_status.merge_group_recovery_cause(task, state["handoffs"]) is not None, bound)
                # Evidence about a replaced actor is kept without waking them.
                self.assertEqual(
                    self.replayed_handoff_targets(), [h["to"] for h in kept if h["status"] == "pending"]
                )

    # -- a review handoff an older assign left with the former reviewer ------

    FORMER, CURRENT = "Antigravity2", "Codex2"

    def submitted(self, reviewer: str = FORMER, *, owner: str = "Claude") -> dict[str, Any]:
        """The real `submit_review` of a real Git range that Codex wrote and `owner` finalizes."""
        source = SourceAuthorReviewIndependenceTests()
        source.TASK_ID, source.BRANCH = self.TASK_ID, f"task/{self.TASK_ID}"
        source.write_source_range(
            "Codex",
            repo_dir=ai_status.STATUS_ROOT,
            origin_url="https://github.com/alfloop-dev/odayplus.git",
        )
        self.addCleanup(source.doCleanups)
        self.source_repo = source.repo
        for patch in source.repo_patches(
            actor=owner,
            pr={**source.pr(), "url": "https://github.com/alfloop-dev/odayplus/pull/4242"},
        ):
            # This class has its own runtime config, and names the actor per command.
            if getattr(patch, "attribute", "status_runtime_config") != "status_runtime_config":
                patch.start()
                self.addCleanup(patch.stop)
        self.head = source.head
        self.assign(owner, reviewer)
        self.only_this_task()
        self.run_as(owner, "submit_review", self.TASK_ID, "4242", "PR #4242 is open against dev")
        (sent,) = self.pending()
        self.assertEqual((sent["from"], sent["to"], sent["status"]), (owner, reviewer, "pending"))
        return sent

    def run_as(self, actor: str, *args: str) -> dict[str, Any]:
        with mock.patch.dict(os.environ, {"AI_NAME": actor}, clear=False):
            self.assertEqual(ai_status.main(["ai_status.py", *args]), 0)
        return ai_status.load_state()

    def older_assign(self, owner: str, reviewer: str) -> dict[str, Any]:
        """`assign` as it was before it settled any handoff: only the actors change."""
        with mock.patch.object(ai_status, "retire_superseded_assignment_handoffs", return_value={}):
            return self.assign(owner, reviewer)

    def left_behind(self) -> dict[str, Any]:
        sent = self.submitted()
        state = self.older_assign("Claude", self.CURRENT)
        self.assertEqual(self.task(state)["reviewer"], self.CURRENT)
        self.assertEqual(self.pending(state), [sent])
        return sent

    def settled(self, sent: dict[str, Any], replaced_by: str = CURRENT) -> dict[str, Any]:
        return {
            **self.held(sent, "reviewer", replaced_by),
            "status": "done",
            "resolved_at": "2026-12-14T14:00:00Z",
        }

    def subject_handoffs(self, state: dict[str, Any]) -> list[dict[str, Any]]:
        return [h for h in state["handoffs"] if h["task_id"] == self.TASK_ID]

    def test_a_left_behind_review_handoff_outlives_syncs_until_the_assignment_is_repeated(self) -> None:
        sent = self.left_behind()
        for _round in range(3):
            self.assertEqual(self.pending(self.sync()), [sent])
            self.assertEqual(self.replayed_handoff_targets(), [self.FORMER])

        before = self.task()
        state = self.assign("Claude", self.CURRENT)
        self.assertEqual(self.subject_handoffs(state), [self.settled(sent)])
        self.assertEqual(self.replayed_handoff_targets(), [])
        self.assertEqual([e for e in ai_status.load_logs() if e["type"] == "assign"][-1]["superseded_handoffs"], [
            {"from": "Claude", "to": self.FORMER, "created_at": sent["created_at"], "role": "reviewer"}
        ])
        # The submission is the candidate's evidence, not the handoff's.
        for field in ("status", "review_submission", "pr_number", "branch"):
            self.assertEqual(self.task(state)[field], before[field])
        self.assertEqual(self.subject_handoffs(self.assign("Claude", self.CURRENT)), [self.settled(sent)])
        self.assertNotIn("superseded_handoffs", ai_status.load_logs()[-1])

    def test_three_rounds_and_restarts_launch_only_the_current_reviewer_once(self) -> None:
        for left_behind in (False, True):
            for events_on, handoffs in ((True, True), (True, False), (False, False)):
                for watcher_state in ("kept", "lost"):
                    with self.subTest(left_behind=left_behind, events=events_on, watch_handoffs=handoffs,
                                      watcher_state=watcher_state):
                        self.fresh()
                        if left_behind:
                            self.left_behind()
                        else:
                            self.submitted()
                        config = self.scan_config(handoffs=handoffs)
                        config["events"]["enqueue_runtime_events"] = events_on
                        self.assign("Claude", self.CURRENT)
                        runtime = self.runtime_state.load_runtime_state(config)

                        launched: list[Any] = []
                        for _round in range(3):
                            self.sync()
                            self.tick(config, runtime, launched)
                        restarted = json.loads(json.dumps(runtime))
                        if watcher_state == "lost":
                            for key in ("initialized_at", "tasks", "pending_handoff_keys", "seen_event_keys"):
                                restarted.pop(key, None)
                        for _round in range(3):
                            self.sync()
                            self.tick(config, restarted, launched, replay=True)
                        self.assertEqual(self.launched_agents(launched), [self.CURRENT])
                        self.assertEqual(launched[0].reason, "review_ready_dispatch")
                        self.assertNotIn(
                            self.FORMER, [e["target_display_name"] for e in self.runtime_state.load_event_queue(config)]
                        )
                        self.assertEqual(self.task()["review_submission"]["remote_sha"], self.head)

    def test_a_former_reviewer_is_recognised_whatever_followed(self) -> None:
        for name, earlier, pair in (
            ("two_reviewers_ago", self.CURRENT, ("Claude", "Antigravity4")),
            ("former_reviewer_now_owns", self.CURRENT, (self.FORMER, self.CURRENT)),
        ):
            with self.subTest(case=name):
                self.fresh()
                sent = self.submitted()
                self.older_assign("Claude", earlier)
                state = self.assign(*pair)
                self.assertEqual(self.subject_handoffs(state), [self.settled(sent, pair[1])])

    def test_owner_role_alternation_preserves_former_review_provenance_and_verification(self) -> None:
        """Role alternation through `owner` must not mask or overwrite a `submit_review` handoff's reviewer origin."""
        h2 = "2" * 40

        # 1. Remote head drift (H2 != H1) across owner role alternation:
        #    FORMER becomes owner (mismatch still reported) then leaves owner (not closed as owner replacement),
        #    and once H1 is restored with an independent reviewer, settles once as reviewer and dispatches once.
        with self.subTest(case="remote_head_drift_across_owner_alternation"):
            sent = self.left_behind()
            config = self.scan_config(assignees=False)
            runtime = self.runtime_state.load_runtime_state(config)
            launched: list[Any] = []
            with mock.patch.object(ai_status, "resolve_task_sha", return_value=h2):
                for owner, reviewer in ((self.FORMER, self.CURRENT), ("Claude", self.CURRENT)):
                    with contextlib.redirect_stdout(io.StringIO()) as output:
                        state = self.assign(owner, reviewer)
                    self.assertEqual(self.subject_handoffs(state), [sent])
                    entry = ai_status.load_logs()[-1]
                    self.assertNotIn("superseded_handoffs", entry)
                    (reported,) = entry["unproven_handoffs"]
                    self.assertIn(h2[:12], reported["reason"])
                    self.assertIn(self.head[:12], reported["reason"])
                    self.assertIn(reported["reason"], output.getvalue())
                    self.tick(config, runtime, launched)
                    self.assertEqual(launched, [])

            state = self.assign("Claude", self.CURRENT)
            settled = self.settled(sent)
            self.assertEqual(self.subject_handoffs(state), [settled])
            entry = ai_status.load_logs()[-1]
            self.assertNotIn("unproven_handoffs", entry)
            self.assertEqual(
                entry["superseded_handoffs"],
                [{"from": "Claude", "to": self.FORMER, "created_at": sent["created_at"], "role": "reviewer"}],
            )
            repeat = self.assign("Claude", self.CURRENT)
            self.assertEqual(self.subject_handoffs(repeat), [settled])
            self.assertNotIn("superseded_handoffs", ai_status.load_logs()[-1])

            for _round in range(3):
                self.sync()
                self.tick(config, runtime, launched)
            restarted = json.loads(json.dumps(runtime))
            for key in ("initialized_at", "tasks", "pending_handoff_keys", "seen_event_keys"):
                restarted.pop(key, None)
            self.tick(config, restarted, launched, replay=True)
            self.assertEqual(self.launched_agents(launched), [self.CURRENT])
            self.assertEqual(launched[0].reason, "review_ready_dispatch")
            self.assertNotIn(
                self.FORMER,
                [e["target_display_name"] for e in self.runtime_state.load_event_queue(config)],
            )

        # 2. Non-independent reviewer (source author) across owner role alternation.
        with self.subTest(case="non_independent_reviewer_across_owner_alternation"):
            self.fresh()
            sent = self.left_behind()
            for owner in (self.FORMER, "Claude"):
                with contextlib.redirect_stdout(io.StringIO()) as output:
                    state = self.assign(owner, "Codex")
                self.assertEqual(self.subject_handoffs(state), [sent])
                entry = ai_status.load_logs()[-1]
                self.assertNotIn("superseded_handoffs", entry)
                (reported,) = entry["unproven_handoffs"]
                self.assertIn("is itself a source author", reported["reason"])
                self.assertIn(reported["reason"], output.getvalue())

            state = self.assign("Claude", self.CURRENT)
            self.assertEqual(self.subject_handoffs(state), [self.settled(sent)])
            entry = ai_status.load_logs()[-1]
            self.assertNotIn("unproven_handoffs", entry)
            self.assertEqual(
                entry["superseded_handoffs"],
                [{"from": "Claude", "to": self.FORMER, "created_at": sent["created_at"], "role": "reviewer"}],
            )

        # 3. Genuine owner handoff settles while left-behind review handoff stays pending under H2 drift.
        with self.subTest(case="genuine_owner_handoff_settles_beside_unsettled_review_handoff"):
            self.fresh()
            sent = self.left_behind()
            owner_handoff = self.handoff("Claude", self.FORMER)
            with mock.patch.object(ai_status, "resolve_task_sha", return_value=h2):
                self.assign(self.FORMER, self.CURRENT)
                self.edit_state(lambda s, _t: s["handoffs"].append(dict(owner_handoff)))
                self.log_owner_transfer(owner_handoff)
                state = self.assign("Claude", self.CURRENT)
                expected_owner_settled = {
                    **self.held(owner_handoff, "owner", "Claude"),
                    "status": "done",
                    "resolved_at": "2026-12-14T14:00:00Z",
                }
                self.assertEqual(self.subject_handoffs(state), [sent, expected_owner_settled])
                entry = ai_status.load_logs()[-1]
                self.assertEqual(
                    entry["superseded_handoffs"],
                    [{"from": "Claude", "to": self.FORMER, "created_at": owner_handoff["created_at"], "role": "owner"}],
                )
                (reported,) = entry["unproven_handoffs"]
                self.assertIn(h2[:12], reported["reason"])
                self.assertIn(self.head[:12], reported["reason"])

            state = self.assign("Claude", self.CURRENT)
            self.assertEqual(self.subject_handoffs(state), [self.settled(sent), expected_owner_settled])

        # 4. Regaining reviewer seat directly from owner keeps pending without closing as owner replacement.
        with self.subTest(case="regaining_reviewer_directly_from_owner"):
            self.fresh()
            sent = self.left_behind()
            with mock.patch.object(ai_status, "resolve_task_sha", return_value=h2):
                state = self.assign(self.FORMER, self.CURRENT)
                self.assertEqual(self.subject_handoffs(state), [sent])
                self.assertIn("unproven_handoffs", ai_status.load_logs()[-1])

                state = self.assign("Claude", self.FORMER)
                self.assertEqual(self.subject_handoffs(state), [sent])
                entry = ai_status.load_logs()[-1]
                self.assertNotIn("superseded_handoffs", entry)
                self.assertNotIn("unproven_handoffs", entry)

    def test_owner_role_alternation_after_the_submission_event_rotated_out_settles_nothing(self) -> None:
        """Once the log lost the submission, no seat its addressee held since can say why it was sent."""
        h2 = "2" * 40
        for restored in (False, True):  # restoring the submitted head does not restore the lost evidence
            for synced in (True, False):
                with self.subTest(head_restored=restored, synced_between=synced):
                    self.fresh()
                    sent = self.left_behind()
                    head = self.head if restored else h2
                    config = self.scan_config(assignees=False)
                    runtime = self.runtime_state.load_runtime_state(config)
                    with mock.patch.object(ai_status, "resolve_task_sha", return_value=h2):
                        self.assertEqual(self.subject_handoffs(self.rotating_assign(self.FORMER, self.CURRENT)), [sent])
                    self.assertIn(h2[:12], ai_status.load_logs()[-1]["unproven_handoffs"][0]["reason"])
                    self.assertNotIn("review_submission", {e["type"] for e in ai_status.load_logs()})
                    with (
                        mock.patch.object(ai_status, "resolve_task_sha", return_value=head),
                        contextlib.redirect_stdout(io.StringIO()) as output,
                    ):
                        if synced:
                            self.assertEqual(self.subject_handoffs(self.sync()), [sent])
                        # Leaving the owner seat, repeating it, taking it again and leaving it to another.
                        for owner in ("Claude", "Claude", self.FORMER, "Antigravity4", "Claude"):
                            state = self.assign(owner, self.CURRENT)
                            self.assertEqual(self.subject_handoffs(state), [sent])
                            entry = ai_status.load_logs()[-1]
                            self.assertNotIn("superseded_handoffs", entry)
                            if owner != self.FORMER:
                                (reported,) = entry["unproven_handoffs"]
                                self.assertIn("holds 0 review submissions", reported["reason"])
                                self.assertIn(reported["reason"], output.getvalue())
                            for _round in range(2):
                                self.assertEqual(self.subject_handoffs(self.sync()), [sent])

                        # Scans and a restart settle nothing either; the dispatcher alone decides the head.
                        launched: list[Any] = []
                        for replay in (False, False, True, True):
                            self.tick(config, runtime, launched, replay=replay)
                            runtime = json.loads(json.dumps(runtime))
                            self.assertEqual(self.subject_handoffs(self.sync()), [sent])
                        reviews = [r for r in launched if r.reason == "review_ready_dispatch"]
                        self.assertEqual(self.launched_agents(reviews), [self.CURRENT] if restored else [])

    # -- a reviewer the scheduler itself replaced ------------------------------

    STANDIN = "Antigravity4"

    def reviewer_failover(self, to: str = STANDIN, *, producer: str = "failover") -> dict[str, Any]:
        """The scheduler's own reviewer replacement: its write, its message and its event."""
        sv, config = self.supervisor, ai_status.status_runtime_config()
        status = ai_status.load_state()
        before, former = self.pending(status), self.task(status)["reviewer"]
        if producer == "failover":
            # Historical transfers outlive the retired automatic scheduler.
            # Replay its persisted handoff and event through the native writers.
            task = self.task(status)
            note = f"Automatically reassigned reviewer to {to} while reviewer {former} is dispatch-paused: account pool is cooldown"
            self.assertTrue(sv.persist_task_reassignment(
                config, task_id=task["id"], new_owner=task["owner"], new_reviewer=to,
                message=note, handoff_to=to, handoff_from=former,
            ))
            sv.write_activity_log(config, {
                "type": "task_reviewer_reassigned", "task_id": task["id"], "message": note,
                "role": "reviewer", "owner": task["owner"], "counterpart": task["owner"],
                "from_reviewer": former, "to_reviewer": to,
            })
        else:
            with (
                mock.patch.object(
                    sv, "task_assignment_integrity_issues", return_value=["reviewer_unavailable:disabled"]
                ),
                mock.patch.object(sv, "first_viable_agent", return_value=to),
            ):
                self.assertTrue(sv.normalize_task_assignment_integrity(config, {}, status, self.task(status)))
        state = ai_status.load_state()
        self.assertEqual((self.task(state)["status"], self.task(state)["reviewer"]), ("review", to))
        (sent,) = [h for h in self.pending(state) if h not in before]
        self.assertEqual((sent["from"], sent["to"], sent["status"]), (former, to, "pending"))
        self.assertEqual(ai_status.load_logs()[-1]["message"], sent["message"])
        return sent

    def forget_events(self) -> None:
        ai_status.LOG_FILE.write_text("", encoding="utf-8")

    def settled_transfer(self, sent: dict[str, Any], replaced_by: str = CURRENT) -> dict[str, Any]:
        return {
            **self.held(sent, "reviewer", replaced_by, source=ai_status.REVIEWER_TRANSFER_HANDOFF_SOURCE),
            "status": "done", "resolved_at": "2026-12-14T14:00:00Z",
        }

    def test_a_recorded_reviewer_transfer_wakes_only_the_reviewer_assigned_after_it(self) -> None:
        """The shape the live board held: failover handed the review on, then `assign` replaced that reviewer."""
        for producer, event in (("failover", "task_reviewer_reassigned"), ("repair", "task_assignment_integrity_repaired")):
            for left_behind in (False, True):
                for record in ("event_and_note", "event_only", "note_only"):
                    with self.subTest(producer=producer, left_behind=left_behind, record=record):
                        self.fresh()
                        self.submitted()
                        sent = self.reviewer_failover(producer=producer)
                        self.assertEqual(ai_status.load_logs()[-1]["type"], event)
                        if record == "event_only":
                            self.edit_state(lambda _s, task: task.update(assignment_note="Escalated to Human/Ops"))
                        if record == "note_only":
                            self.forget_events()
                        if left_behind:
                            self.older_assign("Claude", self.CURRENT)
                            self.assertEqual(self.pending(self.sync()), [sent])

                        config = self.scan_config()
                        config["events"]["enqueue_runtime_events"] = True
                        runtime = self.runtime_state.load_runtime_state(config)
                        launched: list[Any] = []
                        for round_ in range(3):
                            state = self.assign("Claude", self.CURRENT)
                            entry = [e for e in ai_status.load_logs() if e["type"] == "assign"][-1]
                            self.assertNotIn("unproven_handoffs", entry)
                            self.assertEqual("superseded_handoffs" in entry, round_ == 0)
                            self.assertEqual(self.pending(state), [])
                            self.assertEqual(self.subject_handoffs(self.sync())[-1], self.settled_transfer(sent))
                            self.assertEqual(self.replayed_handoff_targets(), [])
                            self.tick(config, runtime, launched)
                        restarted = json.loads(json.dumps(runtime))
                        for key in ("initialized_at", "tasks", "pending_handoff_keys", "seen_event_keys"):
                            restarted.pop(key, None)
                        for _round in range(2):
                            self.sync()
                            self.tick(config, restarted, launched, replay=True)
                        self.assertEqual(self.launched_agents(launched), [self.CURRENT])
                        self.assertEqual(self.task()["review_submission"]["remote_sha"], self.head)

    def test_a_reviewer_transfer_is_only_settled_by_a_record_of_this_transfer(self) -> None:
        def event(**fields: Any) -> Any:
            def edit() -> None:
                entries = [
                    {**e, **fields} if e["type"] == "task_reviewer_reassigned" else e for e in ai_status.load_logs()
                ]
                ai_status.LOG_FILE.write_text("".join(json.dumps(e) + "\n" for e in entries), encoding="utf-8")
            return edit

        for name, edit in {
            "no_record": self.forget_events,
            "another_task": event(task_id="ODP-OTHER"),
            "another_message": event(message="Automatically reassigned reviewer"),
            "another_addressee": event(to_reviewer="Antigravity5"),
            "another_sender": event(from_reviewer="Antigravity5"),
            "another_type": event(type="note"),
        }.items():
            with self.subTest(case=name):
                self.fresh()
                self.submitted()
                sent = self.reviewer_failover()
                self.edit_state(lambda _s, task: task.update(assignment_note="Escalated to Human/Ops"))
                edit()
                config = self.scan_config()
                runtime = self.runtime_state.load_runtime_state(config)
                launched: list[Any] = []
                for replay in (False, False, True):
                    self.assertEqual(self.pending(self.assign("Claude", self.CURRENT)), [sent])
                    (reported,) = ai_status.load_logs()[-1]["unproven_handoffs"]
                    self.assertIn("no recorded role transfer", reported["reason"])
                    self.sync()
                    # Kept as evidence, not as work: its addressee holds no role to start in.
                    self.tick(config, runtime, launched, replay=replay)
                self.assertEqual(self.launched_agents(launched), [self.CURRENT])

    def test_the_transferred_reviewer_keeps_the_handoff_until_replaced(self) -> None:
        self.submitted()
        sent = self.reviewer_failover()
        for owner in ("Claude", "Codex2"):  # another owner is not another reviewer
            self.assertEqual(self.pending(self.assign(owner, self.STANDIN)), [sent])
            self.assertNotIn("unproven_handoffs", ai_status.load_logs()[-1])
        # The owner seat is not the role it was sent for.
        self.assertEqual(self.pending(self.assign(self.STANDIN, self.CURRENT)), [])
        self.assertEqual(self.subject_handoffs(ai_status.load_state())[-1], self.settled_transfer(sent))

    def test_a_reviewer_transfer_never_vouches_for_a_submitted_handoff(self) -> None:
        """Beside a settled transfer the submission still has to match the candidate and its reviewer."""
        for rotated in (False, True):
            with self.subTest(submission_event_rotated_out=rotated):
                self.fresh()
                submitted = self.left_behind()
                transfer = self.reviewer_failover()
                if rotated:
                    self.forget_events()
                # Every save keeps only the newest of two pending handoffs, so judge both in one state.
                state = ai_status.load_state()
                state["handoffs"] = [dict(submitted), dict(transfer)]
                previous = dict(self.task(state))
                self.task(state).update(reviewer=self.CURRENT)

                def retire(state: dict[str, Any] = state, previous: dict[str, Any] = previous) -> dict[str, Any]:
                    return ai_status.retire_superseded_assignment_handoffs(
                        state, self.task(state), previous=previous, actor="Orchestrator",
                        timestamp="2026-12-14T14:00:00Z",
                    )

                with mock.patch.object(ai_status, "resolve_task_sha", return_value="2" * 40):
                    for _round in range(2):
                        (reported,) = retire()["unproven_handoffs"]
                        self.assertEqual(state["handoffs"], [submitted, self.settled_transfer(transfer)])
                        self.assertEqual(reported["to"], self.FORMER)
                        self.assertIn("holds 0 review" if rotated else "2" * 12, reported["reason"])
                retire()
                self.assertEqual(self.pending(state), [submitted] if rotated else [])

    def test_a_reviewer_transfer_held_by_a_live_run_settles_after_its_records_are_gone(self) -> None:
        self.submitted()
        sent = self.reviewer_failover()
        self.write_workers({"r": {"task_id": self.TASK_ID, "logical_agent_id": self.STANDIN.lower(),
                                  "provider": self.STANDIN.lower(), "status": "running", "pid": os.getpid()}})
        held = self.held(sent, "reviewer", self.CURRENT, source=ai_status.REVIEWER_TRANSFER_HANDOFF_SOURCE)
        self.assertEqual(self.pending(self.assign("Claude", self.CURRENT)), [held])
        self.assertEqual(self.replayed_handoff_targets(), [])
        # Regaining the review makes it current again, and losing it supersedes it again.
        self.assertEqual(self.pending(self.assign("Claude", self.STANDIN)), [sent])
        self.assertEqual(self.pending(self.assign("Claude", self.CURRENT)), [held])
        self.write_workers({})
        self.forget_events()
        self.edit_state(lambda _s, task: task.update(assignment_note="Escalated to Human/Ops"))
        self.assertEqual(self.pending(self.assign("Claude", self.CURRENT)), [])
        self.assertEqual(self.subject_handoffs(ai_status.load_state())[-1], self.settled_transfer(sent))

    def test_a_reviewer_transfer_beside_a_merge_group_cause_is_held_not_closed(self) -> None:
        """Closing it would make an ambiguous record the one licensed recovery."""
        self.submitted()
        sent = self.reviewer_failover()
        cause = self.handoff(
            "Claude", self.CURRENT, reason=ai_status.MERGE_GROUP_FAILURE_HANDOFF_REASON, run_id=7,
            queue_ref="refs/heads/gh-readonly-queue/dev/pr-4242-" + "3" * 40, head_sha="2" * 40,
            pr_number=4242, source_head=self.head,
        )
        self.edit_state(lambda state, task: (
            task.update(merge_route={"head": self.head, "pr_number": 4242, "at": "2026-12-14T12:00:00Z"}),
            state["handoffs"].append(dict(cause)),
        ))
        state = self.assign("Claude", self.CURRENT)
        held = self.held(sent, "reviewer", self.CURRENT, source=ai_status.REVIEWER_TRANSFER_HANDOFF_SOURCE)
        self.assertEqual(self.pending(state), [held, cause])
        self.assertIsNone(ai_status.merge_group_recovery_cause(self.task(state), state["handoffs"]))

    def test_a_transfer_message_names_only_the_role_and_actors_it_moved(self) -> None:
        repaired = "Auto-reconciled task assignment integrity: "
        unavailable = "Auto-reassigned ODP-X-1 away from unavailable lane Pi, Codex; "
        for message, role in (
            ("Reassigned review to Codex2: reviewer Codex is itself a source author, so a different pool.", "reviewer"),
            ("Reassigned review to Codex2: Codex shares account pool with owner Pi, so a different pool.", "reviewer"),
            ("Automatically reassigned reviewer to Codex2 while reviewer Codex is dispatch-paused: cooldown", "reviewer"),
            ("Auto-reassigned review from Codex to Codex2 after repeated Codex quota terminal: 402", "reviewer"),
            (f"{repaired}reviewer Codex -> Codex2.", "reviewer"),
            (f"{repaired}owner Codex -> Codex2, reviewer Pi -> Claude.", "owner"),
            (f"{unavailable}owner Codex -> Codex2, reviewer Codex2 -> Codex. No gate remains.", "owner"),
            (f"{unavailable}reviewer Codex -> Codex2.", "reviewer"),
            ("Automatically reassigned owner to Codex2 while owner Codex is dispatch-paused: cooldown", "owner"),
            ("Auto-reassigned ownership from Codex to Codex2 after 2 reviewer reopens.", "owner"),
            # Other actors, a longer name, and the same words quoted by somebody else.
            (f"{repaired}reviewer Codex2 -> Codex.", ""),
            (f"{repaired}reviewer Codex -> Codex21.", ""),
            ("Auto-reassigned review from Codex to Codex21 after repeated quota", ""),
            ("Reassigned review to Codex2: Codex2 shares account pool with owner Pi", ""),
            ("Please look: reviewer Codex -> Codex2.", ""),
            ("Auto-reassigned ownership from Pi to Claude after 402: reviewer Codex -> Codex2.", ""),
        ):
            with self.subTest(message=message):
                self.assertEqual(ai_status._role_transfer_named_by(message, "Codex", "Codex2"), role)

    def test_a_directly_replaced_reviewer_is_judged_like_a_left_behind_one(self) -> None:
        """Leaving the review seat in this very assignment proves neither the head nor the successor."""
        sent = self.submitted()
        with mock.patch.object(ai_status, "resolve_task_sha", return_value="2" * 40):
            state = self.assign("Claude", self.CURRENT)
        self.assertEqual(self.subject_handoffs(state), [sent])
        self.assertIn("2" * 12, ai_status.load_logs()[-1]["unproven_handoffs"][0]["reason"])
        self.assertEqual(self.subject_handoffs(self.assign("Claude", self.CURRENT)), [self.settled(sent)])

    def rotating_assign(self, owner: str, reviewer: str) -> dict[str, Any]:
        """An `assign` whose own log write rotates every earlier event out of the live log."""
        with (
            mock.patch.object(ai_status, "LOG_ROTATE_MAX_BYTES", 1),
            mock.patch.object(ai_status, "LOG_ROTATE_KEEP_LINES", 0),
        ):
            return self.assign(owner, reviewer)

    def test_a_handoff_without_matching_evidence_stays_pending_and_says_why(self) -> None:
        def submission_event(change: Any) -> Any:
            def edit(_state: dict[str, Any], _task: dict[str, Any]) -> None:
                kept: list[dict[str, Any]] = []
                for entry in ai_status.load_logs():
                    kept.extend(change(entry) if entry["type"] == "review_submission" else [entry])
                ai_status.LOG_FILE.write_text("".join(json.dumps(e) + "\n" for e in kept), encoding="utf-8")
            return edit

        def submission(**fields: Any) -> Any:
            return lambda _state, task: task["review_submission"].update(fields)

        def handoff(**fields: Any) -> Any:
            return lambda state, _task: state["handoffs"][-1].update(fields)

        cases: dict[str, tuple[Any, str]] = {
            "event_rotated_out": (submission_event(lambda e: []), "holds 0 review submissions"),
            "event_recorded_twice": (submission_event(lambda e: [e, e]), "holds 2 review submissions"),
            "event_of_another_task": (submission_event(lambda e: [{**e, "task_id": "ODP-OTHER"}]), "holds 0"),
            "event_without_submission": (submission_event(lambda e: [{**e, "submission": None}]), "holds 0"),
            "other_addressee": (handoff(to="Antigravity4"), "holds 0"),
            "other_sender": (handoff(**{"from": "Codex"}), "holds 0"),
            "other_time": (handoff(created_at="2026-12-14T13:00:00Z"), "holds 0"),
            "other_message": (handoff(message="please look"), "holds 0"),
            "newer_head": (submission(remote_sha="9" * 40, source_head="9" * 40), "sent for remote_sha"),
            "other_base": (submission(source_base="9" * 40), "sent for source_base"),
            "other_authors": (submission(source_authors=["Claude"]), "sent for source_authors"),
            "other_pr": (submission(pr_number=4243), "sent for pr_number 4242"),
            "other_pr_url": (
                submission(pr_url="https://github.com/alfloop-dev/oday-data-platform/pull/4242"),
                "sent for pr_url",
            ),
            "other_branch": (submission(branch="task/OTHER"), "sent for branch"),
            "task_moved_to_another_pr": (lambda _s, task: task.update(pr_number=4243), "names pr_number 4243"),
            "task_retargeted": (lambda _s, task: task.update(branch="task/OTHER"), "names branch 'task/OTHER'"),
            "task_names_another_url": (lambda _s, task: task.update(pr_url="https://example.test/9"), "names pr_url"),
            "sent_twice": (
                lambda state, _t: state["handoffs"].append({**state["handoffs"][-1], "status": "done"}),
                "2 handoffs match the one review submission",
            ),
            "no_submission": (lambda _s, task: task.pop("review_submission"), "no review submission"),
        }
        for name, (edit, reason) in cases.items():
            with self.subTest(case=name):
                self.fresh()
                self.left_behind()
                self.edit_state(edit)
                before = self.pending()
                with contextlib.redirect_stdout(io.StringIO()) as output:
                    state = self.assign("Claude", self.CURRENT)
                self.assertEqual(self.pending(state), before)
                (reported,) = [e for e in ai_status.load_logs() if e["type"] == "assign"][-1]["unproven_handoffs"]
                self.assertEqual(reported["to"], before[0]["to"])
                self.assertIn(reason, reported["reason"])
                self.assertIn(reported["reason"], output.getvalue())

    def test_identity_written_by_the_same_assignment_is_judged_before_settling(self) -> None:
        """The handoff has to fit the record before this assignment and the one it writes."""
        wrong = {
            "pr_number": 4243, "branch": "task/OTHER", "pr_url": "https://example.test/pull/4243",
        }
        for field, value in wrong.items():
            for already_wrong in (False, True):
                with self.subTest(field=field, already_wrong=already_wrong):
                    self.fresh()
                    sent = self.left_behind()
                    right = self.task()[field]
                    if already_wrong:  # and corrected by the assignment
                        self.edit_state(lambda _s, task, field=field, value=value: task.update({field: value}))
                    written = right if already_wrong else value
                    with contextlib.redirect_stdout(io.StringIO()) as output:
                        state = self.assign("Claude", self.CURRENT, metadata={field: written})
                    self.assertEqual(self.task(state)[field], written)
                    self.assertEqual(self.subject_handoffs(state), [sent])
                    entry = ai_status.load_logs()[-1]
                    self.assertNotIn("superseded_handoffs", entry)
                    (reported,) = entry["unproven_handoffs"]
                    self.assertIn(f"names {field} {value!r}", reported["reason"])
                    self.assertEqual(reported["reason"].startswith("before this assignment, "), already_wrong)
                    self.assertIn(reported["reason"], output.getvalue())
                    # Once both records agree with the submission, it is settled.
                    self.assign("Claude", self.CURRENT, metadata={field: right})
                    self.assertEqual(
                        self.subject_handoffs(self.assign("Claude", self.CURRENT)), [self.settled(sent)]
                    )

    def test_unknown_or_changed_repository_in_the_same_assignment_keeps_the_handoff(self) -> None:
        """An unknown repository on either side of `assign` must not settle the former review."""
        unknown = "no-such-org/no-such-repo"
        for already_wrong in (False, True):
            with self.subTest(already_wrong=already_wrong):
                self.fresh()
                sent = self.left_behind()
                if already_wrong:
                    self.edit_state(lambda _s, task: task.update(repository=unknown))
                written = "alfloop-dev/odayplus" if already_wrong else unknown
                with contextlib.redirect_stdout(io.StringIO()) as output:
                    state = self.assign("Claude", self.CURRENT, metadata={"repository": written})
                self.assertEqual(self.task(state)["repository"], written)
                self.assertEqual(self.subject_handoffs(state), [sent])
                entry = ai_status.load_logs()[-1]
                self.assertNotIn("superseded_handoffs", entry)
                (reported,) = entry["unproven_handoffs"]
                self.assertIn("unknown_repository", reported["reason"])
                self.assertEqual(reported["reason"].startswith("before this assignment, "), already_wrong)
                self.assertIn(reported["reason"], output.getvalue())
                # Once both records resolve cleanly to the submitted repository, it settles.
                self.assign("Claude", self.CURRENT, metadata={"repository": "alfloop-dev/odayplus"})
                self.assertEqual(
                    self.subject_handoffs(self.assign("Claude", self.CURRENT)), [self.settled(sent)]
                )

    def test_event_and_task_pointing_to_different_repositories_with_same_pr_number_keep_the_handoff(self) -> None:
        """Same PR # across two repositories must not prove provenance."""
        other_url = "https://github.com/alfloop-dev/oday-data-platform/pull/4242"

        # 1. Original review_submission event carries another repository's PR URL for #4242.
        sent = self.left_behind()
        kept: list[dict[str, Any]] = []
        for entry in ai_status.load_logs():
            if entry["type"] == "review_submission":
                entry = {**entry, "submission": {**entry["submission"], "pr_url": other_url}}
            kept.append(entry)
        ai_status.LOG_FILE.write_text("".join(json.dumps(e) + "\n" for e in kept), encoding="utf-8")
        with contextlib.redirect_stdout(io.StringIO()) as output:
            state = self.assign("Claude", self.CURRENT)
        self.assertEqual(self.subject_handoffs(state), [sent])
        (reported,) = ai_status.load_logs()[-1]["unproven_handoffs"]
        self.assertIn("sent for pr_url", reported["reason"])
        self.assertIn(reported["reason"], output.getvalue())

        # 2. Event, submission and task all carry the other repository's URL for #4242,
        #    while the task itself resolves to pantheon.
        self.fresh()
        sent = self.left_behind()
        self.edit_state(
            lambda _s, task: (
                task.update(pr_url=other_url),
                task["review_submission"].update(pr_url=other_url),
            )
        )
        kept = []
        for entry in ai_status.load_logs():
            if entry["type"] == "review_submission":
                entry = {**entry, "submission": {**entry["submission"], "pr_url": other_url}}
            kept.append(entry)
        ai_status.LOG_FILE.write_text("".join(json.dumps(e) + "\n" for e in kept), encoding="utf-8")
        state = self.assign("Claude", self.CURRENT)
        self.assertEqual(self.subject_handoffs(state), [sent])
        (reported,) = ai_status.load_logs()[-1]["unproven_handoffs"]
        self.assertIn("alfloop-dev/oday-data-platform", reported["reason"])

        # 3. Task switches to another registered checkout in the same assign call.
        self.fresh()
        sent = self.left_behind()
        sibling = ai_status.STATUS_ROOT.parent / "oday-data-platform"
        self.assertNotEqual(sibling.parent.resolve(), Path(tempfile.gettempdir()).resolve())
        sibling.mkdir(parents=True, exist_ok=True)
        subprocess.run(["git", "init", "-q", "-b", "dev"], cwd=sibling, check=True)
        subprocess.run(
            ["git", "remote", "add", "origin", "https://github.com/alfloop-dev/oday-data-platform.git"],
            cwd=sibling,
            check=True,
        )
        state = self.assign("Claude", self.CURRENT, metadata={"repository": "oday_data_platform"})
        self.assertEqual(self.subject_handoffs(state), [sent])
        (reported,) = ai_status.load_logs()[-1]["unproven_handoffs"]
        self.assertIn("alfloop-dev/oday-data-platform", reported["reason"])

        # 4. PR URL points to another PR number even on the right repository.
        self.fresh()
        sent = self.left_behind()
        bad_num_url = "https://github.com/alfloop-dev/odayplus/pull/9999"
        self.edit_state(
            lambda _s, task: (
                task.update(pr_url=bad_num_url),
                task["review_submission"].update(pr_url=bad_num_url),
            )
        )
        kept = []
        for entry in ai_status.load_logs():
            if entry["type"] == "review_submission":
                entry = {**entry, "submission": {**entry["submission"], "pr_url": bad_num_url}}
            kept.append(entry)
        ai_status.LOG_FILE.write_text("".join(json.dumps(e) + "\n" for e in kept), encoding="utf-8")
        state = self.assign("Claude", self.CURRENT)
        self.assertEqual(self.subject_handoffs(state), [sent])
        (reported,) = ai_status.load_logs()[-1]["unproven_handoffs"]
        self.assertIn("names PR #9999, not PR #4242", reported["reason"])

    def test_valid_repository_aliases_of_the_same_checkout_settle_the_handoff(self) -> None:
        """Legitimate registry IDs, display names, slugs, and configured aliases settle cleanly."""
        for alias in ("pantheon", "ODay Plus", "odayplus", "alfloop-dev/odayplus", "ALFLOOP-DEV/ODAYPLUS.git"):
            with self.subTest(alias=alias):
                self.fresh()
                sent = self.left_behind()
                state = self.assign("Claude", self.CURRENT, metadata={"repository": alias})
                self.assertEqual(self.subject_handoffs(state), [self.settled(sent)])
                self.assertNotIn("unproven_handoffs", ai_status.load_logs()[-1])

        # Additional valid registry alias pointing to the same checkout and slug
        self.fresh()
        cfg = json.loads(Path(_TEST_CONFIG).read_text(encoding="utf-8"))
        repos = cfg.setdefault("coordination", {}).setdefault("repositories", {})
        repos.setdefault("pantheon", {})["repo"] = "alfloop-dev/odayplus"
        repos["odp-primary"] = {
            "repo": "alfloop-dev/odayplus",
            "local_path": ".",
            "default_branch": "dev",
        }
        custom_cfg = ai_status.STATUS_ROOT / ".orchestrator" / "custom-config.json"
        custom_cfg.parent.mkdir(parents=True, exist_ok=True)
        custom_cfg.write_text(json.dumps(cfg, indent=2), encoding="utf-8")
        with mock.patch.dict(
            os.environ,
            {"ORCH_CONFIG_PATH": str(custom_cfg), "PANTHEON_CONFIG_PATH": str(custom_cfg)},
            clear=False,
        ):
            ai_status.clear_ai_status_caches()
            sent = self.left_behind()
            state = self.assign("Claude", self.CURRENT, metadata={"repository": "odp-primary"})
            self.assertEqual(self.subject_handoffs(state), [self.settled(sent)])
            self.assertNotIn("unproven_handoffs", ai_status.load_logs()[-1])
        ai_status.clear_ai_status_caches()

    def test_unrelated_metadata_does_not_keep_a_proven_handoff(self) -> None:
        sent = self.left_behind()
        state = self.assign("Claude", self.CURRENT, metadata={"pr_number": 4242, "priority": "P1"})
        self.assertEqual(self.subject_handoffs(state), [self.settled(sent)])
        self.assertEqual(self.task(state)["priority"], "P1")

    def test_a_lease_the_assignment_grants_or_removes_holds_the_handoff(self) -> None:
        lease = {"claimed_by": self.FORMER, "original_owner": "Claude", "generation": 1,
                 "lease_expires_at": "2099-01-01T00:00:00Z"}
        expired = {**lease, "lease_expires_at": "2020-01-01T00:00:00Z"}
        for left_behind in (True, False):  # or replaced by this very assignment
            for name, before, written, kept in (
                ("granted", None, lease, True),
                ("removed", lease, None, True),
                ("expired", None, expired, False),
            ):
                with self.subTest(case=name, left_behind=left_behind):
                    self.fresh()
                    sent = self.left_behind() if left_behind else self.submitted()
                    if before:
                        self.edit_state(
                            lambda _s, task, before=before: task.update(helper_execution_lease=dict(before))
                        )
                    state = self.assign("Claude", self.CURRENT, metadata={"helper_execution_lease": written})
                    self.assertEqual(
                        self.subject_handoffs(state),
                        [self.held(sent, "reviewer", self.CURRENT) if kept else self.settled(sent)],
                    )
                    self.assertEqual(self.replayed_handoff_targets(), [])
                    self.edit_state(lambda _s, task: task.pop("helper_execution_lease"))
                    self.assertEqual(self.pending(self.assign("Claude", self.CURRENT)), [])

    def test_deferred_former_review_handoff_rechecks_remote_head_and_independence_before_settling(self) -> None:
        """A deferred former-review handoff must re-verify head and independence before settling."""
        lease = {
            "claimed_by": self.FORMER,
            "original_owner": "Claude",
            "generation": 1,
            "lease_expires_at": "2099-01-01T00:00:00Z",
        }
        h2 = "2" * 40

        def assert_no_replayed_handoffs() -> None:
            queue_path = Path(ai_status.status_runtime_config()["paths"]["event_queue"])
            prior = queue_path.read_bytes() if queue_path.exists() else None
            try:
                self.assertEqual(self.replayed_handoff_targets(), [])
            finally:
                if prior is None:
                    queue_path.unlink(missing_ok=True)
                else:
                    queue_path.write_bytes(prior)

        for subcase in ("remote_head_drifted_to_h2", "reassigned_to_source_author"):
            with self.subTest(subcase=subcase):
                self.fresh()
                sent = self.left_behind()
                state = self.assign("Claude", self.CURRENT, metadata={"helper_execution_lease": lease})
                held_handoff = self.held(sent, "reviewer", self.CURRENT)
                self.assertEqual(self.subject_handoffs(state), [held_handoff])
                assert_no_replayed_handoffs()

                self.edit_state(lambda _s, task: task.pop("helper_execution_lease"))
                self.only_this_task()
                config = self.scan_config()
                runtime = self.runtime_state.load_runtime_state(config)
                launched: list[Any] = []

                if subcase == "remote_head_drifted_to_h2":
                    with mock.patch.object(ai_status, "resolve_task_sha", return_value=h2):
                        with contextlib.redirect_stdout(io.StringIO()) as output:
                            state = self.assign("Claude", self.CURRENT)
                        self.assertEqual(self.subject_handoffs(state), [held_handoff])
                        entry = ai_status.load_logs()[-1]
                        self.assertNotIn("superseded_handoffs", entry)
                        (reported,) = entry["unproven_handoffs"]
                        self.assertEqual(reported["status"], ai_status.HANDOFF_SUPERSEDED)
                        self.assertIn(h2[:12], reported["reason"])
                        self.assertIn(self.head[:12], reported["reason"])
                        self.assertIn(reported["reason"], output.getvalue())
                        assert_no_replayed_handoffs()
                        self.tick(config, runtime, launched)
                        self.assertEqual(launched, [])
                else:
                    with contextlib.redirect_stdout(io.StringIO()) as output:
                        state = self.assign("Claude", "Codex")
                    self.assertEqual(self.subject_handoffs(state), [held_handoff])
                    entry = ai_status.load_logs()[-1]
                    self.assertNotIn("superseded_handoffs", entry)
                    (reported,) = entry["unproven_handoffs"]
                    self.assertEqual(reported["status"], ai_status.HANDOFF_SUPERSEDED)
                    self.assertIn("is itself a source author", reported["reason"])
                    self.assertIn(reported["reason"], output.getvalue())
                    assert_no_replayed_handoffs()
                    import dispatch_engine

                    self.assertFalse(
                        dispatch_engine.is_task_review_dispatch_eligible(config, self.task(state), "Codex")
                    )
                    self.assertFalse(
                        dispatch_engine.is_task_review_dispatch_eligible(config, self.task(state), self.FORMER)
                    )

                # Restoring the same head and an independent reviewer settles once, with no former wake.
                state = self.assign("Claude", self.CURRENT)
                settled = self.settled(sent)
                self.assertEqual(self.subject_handoffs(state), [settled])
                entry = ai_status.load_logs()[-1]
                self.assertNotIn("unproven_handoffs", entry)
                self.assertEqual(
                    entry["superseded_handoffs"],
                    [{"from": "Claude", "to": self.FORMER, "created_at": sent["created_at"], "role": "reviewer"}],
                )
                repeat = self.assign("Claude", self.CURRENT)
                self.assertEqual(self.subject_handoffs(repeat), [settled])
                self.assertNotIn("superseded_handoffs", ai_status.load_logs()[-1])

                for _round in range(3):
                    self.sync()
                    self.tick(config, runtime, launched)
                restarted = json.loads(json.dumps(runtime))
                for key in ("initialized_at", "tasks", "pending_handoff_keys", "seen_event_keys"):
                    restarted.pop(key, None)
                self.tick(config, restarted, launched, replay=True)
                self.assertEqual(self.launched_agents(launched), [self.CURRENT])
                self.assertEqual(launched[0].reason, "review_ready_dispatch")
                self.assertNotIn(
                    self.FORMER,
                    [e["target_display_name"] for e in self.runtime_state.load_event_queue(config)],
                )

    def test_a_re_review_in_the_same_second_is_not_taken_for_the_submitted_handoff(self) -> None:
        sent = self.submitted()
        self.run_as("Claude", "re_review", self.TASK_ID, sent["message"])
        # Same sender, addressee, time and words: only one of them was submitted.
        self.assertEqual(self.pending(), [sent])
        first = self.subject_handoffs(ai_status.load_state())[0]
        self.assertEqual({k: first[k] for k in sent if k != "status"}, {k: v for k, v in sent.items() if k != "status"})
        self.assertEqual(first["status"], "done")

        self.older_assign("Claude", self.CURRENT)
        for _round in range(2):
            with contextlib.redirect_stdout(io.StringIO()) as output:
                state = self.assign("Claude", self.CURRENT)
            self.assertEqual(self.subject_handoffs(state), [first, sent])
            (reported,) = ai_status.load_logs()[-1]["unproven_handoffs"]
            self.assertIn("2 handoffs match the one review submission", reported["reason"])
            self.assertIn(reported["reason"], output.getvalue())

    def test_a_reviewer_who_wrote_the_submission_does_not_take_the_former_ones_place(self) -> None:
        sent = self.submitted()
        self.older_assign("Claude", "Codex")
        state = self.assign("Claude", "Codex")
        self.assertEqual(self.pending(state), [sent])
        self.assertIn("is itself a source author", ai_status.load_logs()[-1]["unproven_handoffs"][0]["reason"])
        # An independent reviewer does, through the same command.
        self.assertEqual(self.subject_handoffs(self.assign("Claude", self.CURRENT)), [self.settled(sent)])

    def test_handoffs_of_other_origins_are_not_taken_for_the_submitted_one(self) -> None:
        # Asked again by `re_review`: no submission was recorded with it.
        self.submitted()
        self.run_as("Claude", "re_review", self.TASK_ID, "Look again")
        again = self.pending()
        self.older_assign("Claude", self.CURRENT)
        self.assertEqual(self.pending(self.assign("Claude", self.CURRENT)), again)
        self.assertIn("holds 0 review submissions", ai_status.load_logs()[-1]["unproven_handoffs"][0]["reason"])

        # The current pair's own handoffs are neither touched nor reported.
        for sender, to in ((self.CURRENT, "Claude"), ("Claude", self.CURRENT)):
            with self.subTest(sender=sender, to=to):
                self.fresh()
                sent = self.left_behind()
                current = self.handoff(sender, to)
                state = ai_status.load_state()
                state["handoffs"].append(dict(current))
                audit = ai_status.retire_superseded_assignment_handoffs(
                    state, self.task(state), previous=dict(self.task(state)),
                    actor="Orchestrator", timestamp="2026-12-14T14:00:00Z",
                )
                self.assertEqual(self.subject_handoffs(state), [self.settled(sent), current])
                self.assertNotIn("unproven_handoffs", audit)

    def test_a_former_reviewer_still_holding_the_work_keeps_the_handoff_without_being_woken(self) -> None:
        for hold, owner, former in (
            ("live_run", "Claude", self.FORMER),
            ("open_approval", "Antigravity4", "Claude2"),  # only this provider can resume a session
            ("helper_lease", "Claude", self.FORMER),
        ):
            with self.subTest(hold=hold):
                self.fresh()
                sent = self.submitted(former, owner=owner)
                self.older_assign(owner, self.CURRENT)
                approval_id = None
                if hold == "helper_lease":
                    self.edit_state(lambda _state, task, former=former, owner=owner: task.update(helper_execution_lease={
                        "claimed_by": former, "original_owner": owner, "generation": 1,
                        "lease_expires_at": "2099-01-01T00:00:00Z",
                    }))
                else:
                    run = self.exited_waiting_run(former, session_id="sess-1")
                    if hold == "live_run":
                        run.update(status="running", pid=os.getpid())
                    self.write_workers({"r": run})
                    approval_id = self.request_approval(former) if hold == "open_approval" else None
                for state in (self.assign(owner, self.CURRENT), self.sync(), self.assign(owner, self.CURRENT)):
                    self.assertEqual(
                        self.pending(state),
                        [self.held(sent, "reviewer", self.CURRENT)],
                    )
                    self.assertEqual(self.replayed_handoff_targets(), [])
                if approval_id:
                    config = ai_status.status_runtime_config()
                    self.assertEqual(
                        [i["approval_id"] for i in self.approval_queue.list_pending(config)["pending"]], [approval_id]
                    )
                    self.approval_queue.resolve_approval(config, approval_id, decision="deny")
                self.write_workers({})
                self.edit_state(lambda _state, task: task.pop("helper_execution_lease", None))
                self.assertEqual(self.subject_handoffs(self.assign(owner, self.CURRENT)), [self.settled(sent)])

    def test_merge_group_recovery_keeps_its_route_and_cause_beside_a_left_behind_handoff(self) -> None:
        for cause_to in (self.FORMER, self.CURRENT):
            with self.subTest(cause_to=cause_to):
                self.fresh()
                sent = self.left_behind()
                route = {"head": self.head, "pr_number": 4242, "at": "2026-12-14T12:00:00Z"}
                cause = self.handoff(
                    "Orchestrator", cause_to, reason=ai_status.MERGE_GROUP_FAILURE_HANDOFF_REASON, run_id=7,
                    queue_ref="refs/heads/gh-readonly-queue/dev/pr-4242-" + "3" * 40, head_sha="2" * 40,
                    pr_number=4242, source_head=self.head,
                )

                def recovering(
                    state: dict[str, Any], task: dict[str, Any], route: Any = route, cause: Any = cause
                ) -> None:
                    task.update(merge_route=dict(route))
                    state["handoffs"].append(dict(cause))

                self.edit_state(recovering)
                for state in (self.assign("Claude", self.CURRENT), self.sync()):
                    # Closing the first would make an ambiguous recovery a licensed one.
                    self.assertEqual(
                        self.pending(state),
                        [self.held(sent, "reviewer", self.CURRENT), cause],
                    )
                    self.assertEqual(self.task(state)["merge_route"], route)
                    self.assertIsNone(ai_status.merge_group_recovery_cause(self.task(state), state["handoffs"]))
                reported = [e for e in ai_status.load_logs() if e["type"] == "assign"][-1].get("unproven_handoffs", [])
                self.assertEqual(
                    [r["reason"] for r in reported],
                    ["it is a merge_group_failure handoff, not one a review submission sent"]
                    if cause_to == self.FORMER else [],
                )

    def test_an_approved_head_keeps_its_signature_and_finalize_handoff(self) -> None:
        sent = self.left_behind()
        state = self.run_as(self.CURRENT, "approve", self.TASK_ID, "Independent review passed")
        approved = self.task(state)
        self.assertEqual((approved["status"], approved["approved_head"]), ("review_approved", self.head))
        finalize = self.pending(state)
        self.assertEqual([(h["from"], h["to"]) for h in finalize], [(self.CURRENT, "Claude")])
        self.assertNotIn(sent, self.pending(state))

        state = self.assign("Claude", self.CURRENT)
        self.assertEqual(self.pending(state), finalize)
        changed = {"title", "next", "last_update"}
        self.assertEqual({k: v for k, v in self.task(state).items() if k not in changed},
                         {k: v for k, v in approved.items() if k not in changed})
        self.assertNotIn("unproven_handoffs", ai_status.load_logs()[-1])

    def test_review_and_human_approval_records_are_neither_copied_nor_consumed(self) -> None:
        self.assign(self.OLD)
        records = {
            "approved_head": "1" * 40,
            "last_approved_head": "1" * 40,
            "last_approved_by": self.REVIEWER,
            "review_submission": {"pr_number": 123, "remote_sha": "1" * 40, "submitted_by": self.OLD},
            "human_continuation_approval": {"nonce": "n-1", "status": "pending", "approved_for": self.OLD},
        }

        def approved(state: dict[str, Any], task: dict[str, Any]) -> None:
            task.update(status="review_approved", **records)
            state["handoffs"].append(self.handoff(self.REVIEWER, self.OLD))

        self.edit_state(approved)
        state = self.assign(self.NEW)
        task = self.task(state)
        self.assertEqual({key: task[key] for key in records}, records)
        self.assertEqual(task["status"], "review_approved")
        # The finalize handoff is the existing review_approved rule's own.
        self.assertEqual([(h["from"], h["to"]) for h in self.pending(state)], [(self.REVIEWER, self.NEW)])
        self.assertEqual(self.pending(self.sync()), self.pending(state))

    def test_refused_assignment_changes_nothing_and_cannot_write_a_takeover_record(self) -> None:
        self.transferred()
        board, log = ai_status.STATUS_FILE.read_bytes(), ai_status.LOG_FILE.read_bytes()
        refusals: list[tuple[str, str, dict[str, Any] | None]] = [
            (self.NEW, self.NEW, None),
            (self.NEW, "not an agent", None),
            (self.NEW, self.REVIEWER, {"handoff_authorization": self.authorization(self.OLD, self.NEW)}),
            (self.NEW, self.REVIEWER, {"handoff_authorization": None}),
            (self.NEW, self.REVIEWER, {"handoff_authorization_history": []}),
        ]
        for owner, reviewer, metadata in refusals:
            with self.subTest(owner=owner, reviewer=reviewer, metadata=metadata), self.assertRaises(SystemExit):
                self.assign(owner, reviewer, metadata=metadata)
            self.assertEqual(ai_status.STATUS_FILE.read_bytes(), board)
            self.assertEqual(ai_status.LOG_FILE.read_bytes(), log)

    def test_cross_repo_fixture_does_not_touch_external_same_named_directory(self) -> None:
        """Sibling cross-repo paths stay inside each test's own container, never shared temp."""
        with tempfile.TemporaryDirectory(prefix="ai-status-shared-tmp-sim-") as outer_dir:
            external = Path(outer_dir) / "oday-data-platform"
            external.mkdir(parents=True, exist_ok=True)
            sentinel = external / "sentinel.txt"
            sentinel.write_text("preserve-me\n", encoding="utf-8")

            with mock.patch.object(tempfile, "tempdir", outer_dir):
                self.fresh()
                sent = self.left_behind()
                sibling = ai_status.STATUS_ROOT.parent / "oday-data-platform"
                self.assertNotEqual(sibling.resolve(), external.resolve())
                sibling.mkdir(parents=True, exist_ok=True)
                subprocess.run(["git", "init", "-q", "-b", "dev"], cwd=sibling, check=True)
                subprocess.run(
                    ["git", "remote", "add", "origin", "https://github.com/alfloop-dev/oday-data-platform.git"],
                    cwd=sibling,
                    check=True,
                )
                state = self.assign("Claude", self.CURRENT, metadata={"repository": "oday_data_platform"})
                self.assertEqual(self.subject_handoffs(state), [sent])
                # Trigger cleanup of the isolated test root while external remains outside it.
                self.fresh()

            self.assertTrue(external.is_dir())
            self.assertTrue(sentinel.is_file())
            self.assertEqual(sentinel.read_text(encoding="utf-8"), "preserve-me\n")

    def test_missing_or_mismatched_checkout_origin_keeps_the_handoff(self) -> None:
        """A checkout missing `origin` or pointing to another repo (even with `/`) cannot settle."""
        cases = (
            ("missing_origin", None, "has no origin remote"),
            (
                "foreign_origin_trailing_slash",
                "https://github.com/alfloop-dev/oday-data-platform/",
                "alfloop-dev/oday-data-platform",
            ),
            (
                "foreign_origin_git_trailing_slash",
                "https://github.com/other-org/other-repo.git/",
                "other-org/other-repo",
            ),
            (
                "foreign_ssh_trailing_slash",
                "git@github.com:other-org/other-repo/",
                "other-org/other-repo",
            ),
            (
                "non_github_https_origin",
                "https://gitlab.example.com/alfloop-dev/odayplus/",
                "does not identify GitHub repository",
            ),
            (
                "local_path_origin",
                "file:///tmp/alfloop-dev/odayplus",
                "does not identify GitHub repository",
            ),
        )
        for name, remote_url, expected_reason in cases:
            with self.subTest(case=name):
                self.fresh()
                sent = self.left_behind()
                if remote_url is None:
                    subprocess.run(["git", "remote", "remove", "origin"], cwd=self.source_repo, check=True)
                else:
                    subprocess.run(
                        ["git", "remote", "set-url", "origin", remote_url],
                        cwd=self.source_repo,
                        check=True,
                    )
                if remote_url is None or remote_url.endswith("/"):
                    self.assertIsNone(multi_repo_registry.checkout_origin_slug(self.source_repo))
                self.assertTrue(
                    multi_repo_registry.resolve_task_repository(
                        ai_status.status_runtime_config(), self.task()
                    ).resolved
                )
                with contextlib.redirect_stdout(io.StringIO()) as output:
                    state = self.assign("Claude", self.CURRENT)
                self.assertEqual(self.subject_handoffs(state), [sent])
                entry = ai_status.load_logs()[-1]
                self.assertNotIn("superseded_handoffs", entry)
                (reported,) = entry["unproven_handoffs"]
                self.assertIn(expected_reason, reported["reason"])
                self.assertIn(reported["reason"], output.getvalue())

                # Restoring a valid GitHub origin (even with a trailing slash) settles cleanly.
                if remote_url is None:
                    subprocess.run(
                        ["git", "remote", "add", "origin", "https://github.com/alfloop-dev/odayplus/"],
                        cwd=self.source_repo,
                        check=True,
                    )
                else:
                    subprocess.run(
                        ["git", "remote", "set-url", "origin", "https://github.com/alfloop-dev/odayplus/"],
                        cwd=self.source_repo,
                        check=True,
                    )
                settled = self.assign("Claude", self.CURRENT)
                self.assertEqual(self.subject_handoffs(settled), [self.settled(sent)])
                self.assertNotIn("unproven_handoffs", ai_status.load_logs()[-1])

    def test_a_review_dispatch_queued_for_the_old_reviewer_before_the_assignment_is_dropped(self) -> None:
        """In the committed ready-dispatcher mode, a pre-queued review event for the former reviewer is dropped."""
        config = self.scan_config()
        config["events"]["enqueue_runtime_events"] = False
        self.submitted()
        runtime = self.runtime_state.load_runtime_state(config)
        launched: list[Any] = []
        with mock.patch.object(self.supervisor, "process_queue"):
            self.tick(config, runtime, launched)
        self.assertEqual(
            [(e["target_display_name"], e["reason"]) for e in self.runtime_state.load_event_queue(config)],
            [(self.FORMER, "review_ready_dispatch")],
        )
        self.older_assign("Claude", self.CURRENT)
        self.assign("Claude", self.CURRENT)
        for _round in range(3):
            self.sync()
            self.tick(config, runtime, launched)
        restarted = json.loads(json.dumps(runtime))
        for key in ("initialized_at", "tasks", "pending_handoff_keys", "seen_event_keys"):
            restarted.pop(key, None)
        self.tick(config, restarted, launched, replay=True)
        self.assertEqual(self.launched_agents(launched), [self.CURRENT])
        self.assertEqual(launched[0].reason, "review_ready_dispatch")
        self.assertNotIn(
            self.FORMER,
            [e["target_display_name"] for e in self.runtime_state.load_event_queue(config)],
        )

    def test_a_watcher_review_event_queued_before_reassignment_is_the_only_one_that_can_still_name_the_former_reviewer(
        self,
    ) -> None:
        """`assign` settles the board, not pre-queued watcher events.

        KNOWN GAP, outside `owned_paths` (`.orchestrator/dispatch_engine.py:2811-2814`
        and `.orchestrator/supervisor.py:5835-5859`, where `dispatch_engine.py` is owned
        by `ODP-SUPERVISOR-DISPATCH-READINESS-261215`): when `enqueue_runtime_events`
        is enabled, `process_queue` only skips execution dispatch reasons, so a
        `status:review` or `handoff_pending` event queued before reassignment can
        still wake the former reviewer. From the assignment onward, `assign` guarantees
        that no new `handoff_pending` or former-reviewer event is emitted.
        """
        config = self.scan_config(handoffs=True)
        self.submitted()
        runtime = self.runtime_state.load_runtime_state(config)
        pre_queued = self.scan(config, runtime, replay=True)
        self.assertEqual(set(pre_queued), {(self.FORMER, "status:review"), (self.FORMER, "handoff_pending")})
        queue = Path(config["paths"]["event_queue"])
        queued_before = queue.read_bytes()
        earlier = {event["event_id"] for event in map(json.loads, queued_before.splitlines())}

        self.older_assign("Claude", self.CURRENT)
        self.assign("Claude", self.CURRENT)
        self.assertEqual(queue.read_bytes(), queued_before)

        later: list[tuple[str, str]] = []
        for _round in range(3):
            self.sync()
            later += self.scan(config, runtime)
        later += self.scan(config, json.loads(json.dumps(runtime)), replay=True)
        self.assertNotIn(self.FORMER, {target for target, _ in later})
        self.assertNotIn("handoff_pending", {reason for _, reason in later})
        self.assertEqual(later, [(self.CURRENT, "status:review")])

        launched: list[Any] = []
        for _round in range(3):
            self.sync()
            self.tick(config, runtime, launched)
        restarted = json.loads(json.dumps(runtime))
        self.tick(config, restarted, launched, replay=True)
        for request, agent in zip(launched, self.launched_agents(launched), strict=True):
            if agent == self.FORMER:
                run = next(w for w in runtime["workers"].values() if w["request_snapshot"]["message"] == request.message)
                self.assertIn(run["queue_event_id"], earlier)
        for event in self.runtime_state.load_event_queue(config):
            if event["target_display_name"] == self.FORMER:
                self.assertIn(event["event_id"], earlier)

    def test_remote_head_or_pr_drift_keeps_the_handoff_while_merged_deleted_branch_settles(self) -> None:
        """Remote branch/PR SHA must still match the submission; merged deleted branches still settle."""
        real_task_pr_ci_status = ai_status.task_pr_ci_status

        # Case A: Remote branch moved from H1 to H2 while board and local H1 stayed unchanged.
        sent = self.left_behind()
        h2 = "2" * 40
        config = self.scan_config()
        runtime = self.runtime_state.load_runtime_state(config)
        launched: list[Any] = []
        with mock.patch.object(ai_status, "resolve_task_sha", return_value=h2):
            with contextlib.redirect_stdout(io.StringIO()) as output:
                state = self.assign("Claude", self.CURRENT)
            self.assertEqual(self.subject_handoffs(state), [sent])
            entry = ai_status.load_logs()[-1]
            self.assertNotIn("superseded_handoffs", entry)
            (reported,) = entry["unproven_handoffs"]
            self.assertIn(h2[:12], reported["reason"])
            self.assertIn(self.head[:12], reported["reason"])
            self.assertIn(reported["reason"], output.getvalue())
            # Dispatcher also refuses stale H1 so the new reviewer never gets a mismatched candidate.
            self.tick(config, runtime, launched)
            self.assertEqual(launched, [])

        # Case B: Remote branch missing or unverifiable for an unmerged submission.
        for name, patch_kwargs, expected in (
            ("branch_missing", {"return_value": None}, "missing on origin"),
            ("ls_remote_error", {"side_effect": RuntimeError("git ls-remote timed out")}, "could not be verified"),
        ):
            with self.subTest(case=name):
                with mock.patch.object(ai_status, "resolve_task_sha", **patch_kwargs):
                    with contextlib.redirect_stdout(io.StringIO()) as output:
                        state = self.assign("Claude", self.CURRENT)
                self.assertEqual(self.subject_handoffs(state), [sent])
                entry = ai_status.load_logs()[-1]
                self.assertNotIn("superseded_handoffs", entry)
                (reported,) = entry["unproven_handoffs"]
                self.assertIn(expected, reported["reason"])
                self.assertIn(reported["reason"], output.getvalue())

        # Case C: PR head/source/target drifted or PR state is unverifiable / non-OPEN; OPEN with matching branches & pending CI settles.
        with self.subTest(case="real_task_pr_ci_status_head_drift"):
            drifted_pr = {
                "number": 4242,
                "state": "OPEN",
                "headRefOid": "3" * 40,
                "headRefName": f"task/{self.TASK_ID}",
                "baseRefName": "dev",
                "statusCheckRollup": [
                    {"__typename": "CheckRun", "name": "CI/orchestrator", "status": "COMPLETED", "conclusion": "SUCCESS"}
                ],
            }
            with (
                mock.patch.object(ai_status, "task_pr_ci_status", side_effect=real_task_pr_ci_status),
                mock.patch.object(ai_status, "run_gh_json_command", return_value=drifted_pr),
                contextlib.redirect_stdout(io.StringIO()) as output,
            ):
                state = self.assign("Claude", self.CURRENT)
            self.assertEqual(self.subject_handoffs(state), [sent])
            (reported,) = ai_status.load_logs()[-1]["unproven_handoffs"]
            self.assertIn("PR #4242", reported["reason"])
            self.assertIn(reported["reason"], output.getvalue())

        branch = f"task/{self.TASK_ID}"
        for name, pr_overrides in (
            ("real_task_pr_ci_status_same_sha_retargeted_base", {"baseRefName": "main"}),
            ("real_task_pr_ci_status_same_sha_wrong_head_branch", {"headRefName": "task/OTHER"}),
            ("real_task_pr_ci_status_missing_base_ref", {"baseRefName": None}),
        ):
            with self.subTest(case=name):
                pr_payload = {
                    "number": 4242,
                    "state": "OPEN",
                    "headRefOid": self.head,
                    "headRefName": branch,
                    "baseRefName": "dev",
                    "statusCheckRollup": [
                        {
                            "__typename": "CheckRun",
                            "name": "CI/orchestrator",
                            "status": "COMPLETED",
                            "conclusion": "SUCCESS",
                        }
                    ],
                }
                for key, val in pr_overrides.items():
                    if val is None:
                        pr_payload.pop(key, None)
                    else:
                        pr_payload[key] = val
                with (
                    mock.patch.object(ai_status, "task_pr_ci_status", side_effect=real_task_pr_ci_status),
                    mock.patch.object(ai_status, "run_gh_json_command", return_value=pr_payload) as gh_mock,
                    contextlib.redirect_stdout(io.StringIO()) as output,
                ):
                    ai_status.clear_ai_status_caches()
                    state = self.assign("Claude", self.CURRENT)
                self.assertEqual(self.subject_handoffs(state), [sent])
                (reported,) = ai_status.load_logs()[-1]["unproven_handoffs"]
                self.assertIn("PR #4242", reported["reason"])
                self.assertIn(reported["reason"], output.getvalue())
                if name == "real_task_pr_ci_status_same_sha_retargeted_base":
                    called_args = gh_mock.call_args.args[0]
                    json_idx = called_args.index("--json") + 1
                    self.assertEqual(
                        called_args[json_idx],
                        "state,statusCheckRollup,headRefOid,headRefName,baseRefName",
                    )

        with self.subTest(case="real_task_pr_ci_status_matching_open_pr_settles"):
            self.fresh()
            open_sent = self.left_behind()
            matching_open_pr = {
                "number": 4242,
                "state": "OPEN",
                "headRefOid": self.head,
                "headRefName": branch,
                "baseRefName": "dev",
                "statusCheckRollup": [
                    {"__typename": "CheckRun", "name": "CI/orchestrator", "status": "COMPLETED", "conclusion": "SUCCESS"}
                ],
            }
            with (
                mock.patch.object(ai_status, "task_pr_ci_status", side_effect=real_task_pr_ci_status),
                mock.patch.object(ai_status, "run_gh_json_command", return_value=matching_open_pr),
            ):
                ai_status.clear_ai_status_caches()
                state = self.assign("Claude", self.CURRENT)
            self.assertEqual(self.subject_handoffs(state), [self.settled(open_sent)])
            self.assertNotIn("unproven_handoffs", ai_status.load_logs()[-1])

        self.fresh()
        sent = self.left_behind()
        for name, ci_patch, expected in (
            ("pr_unverifiable", {"return_value": (None, "unknown")}, "PR #4242"),
            ("pr_closed", {"return_value": ("CLOSED", "success")}, "state is 'CLOSED'"),
            ("pr_merged_on_open_submission", {"return_value": ("MERGED", "success")}, "state is 'MERGED'"),
            ("pr_lookup_error", {"side_effect": RuntimeError("gh failed")}, "could not be verified"),
        ):
            with self.subTest(case=name):
                with (
                    mock.patch.object(ai_status, "task_pr_ci_status", **ci_patch),
                    contextlib.redirect_stdout(io.StringIO()) as output,
                ):
                    state = self.assign("Claude", self.CURRENT)
                self.assertEqual(self.subject_handoffs(state), [sent])
                (reported,) = ai_status.load_logs()[-1]["unproven_handoffs"]
                self.assertIn(expected, reported["reason"])
                self.assertIn(reported["reason"], output.getvalue())

        with self.subTest(case="pr_open_ci_pending_settles"):
            with mock.patch.object(ai_status, "task_pr_ci_status", return_value=("OPEN", "pending")):
                state = self.assign("Claude", self.CURRENT)
            self.assertEqual(self.subject_handoffs(state), [self.settled(sent)])
            self.assertNotIn("unproven_handoffs", ai_status.load_logs()[-1])

        # Case D: Merged submission preserves deleted-branch judgment while still rejecting drift/tampering.
        self.fresh()
        sent = self.left_behind()
        branch = f"task/{self.TASK_ID}"
        subprocess.run(["git", "checkout", "-q", "dev"], cwd=self.source_repo, check=True)
        subprocess.run(
            [
                "git", "merge", "--no-ff", "-q", "-m",
                f"Merge pull request #4242 from alfloop-dev/{branch}\n\n"
                f"LLM-Agent: Claude\nTask-ID: {self.TASK_ID}\nReviewer: {self.CURRENT}\n",
                branch,
            ],
            cwd=self.source_repo,
            check=True,
        )
        merge_commit = subprocess.run(
            ["git", "rev-parse", "HEAD"], cwd=self.source_repo, check=True, capture_output=True, text=True
        ).stdout.strip()
        subprocess.run(["git", "update-ref", "refs/remotes/origin/dev", merge_commit], cwd=self.source_repo, check=True)
        subprocess.run(["git", "checkout", "-q", branch], cwd=self.source_repo, check=True)

        merged_pr = {
            "number": 4242,
            "state": "MERGED",
            "url": "https://github.com/alfloop-dev/odayplus/pull/4242",
            "headRefName": branch,
            "headRefOid": self.head,
            "baseRefName": "dev",
            "isDraft": False,
            "mergedAt": "2026-12-14T14:00:00Z",
            "mergeCommit": {"oid": merge_commit},
            "statusCheckRollup": [
                {"__typename": "CheckRun", "name": "CI/orchestrator", "status": "COMPLETED", "conclusion": "SUCCESS"}
            ],
        }
        with mock.patch.object(ai_status, "run_gh_json_command", return_value=merged_pr):
            state = self.run_as("Claude", "submit_review", self.TASK_ID, "4242", "Merged recovery")
        self.assertEqual(self.task(state)["review_submission"]["merge_commit"], merge_commit)
        self.assertEqual(self.pending(state), [sent])

        with self.subTest(case="merged_retained_branch_drifted"):
            with mock.patch.object(ai_status, "resolve_task_sha", return_value="4" * 40):
                state = self.assign("Claude", self.CURRENT)
            self.assertEqual(self.subject_handoffs(state), [sent])
            self.assertIn("drifted to", ai_status.load_logs()[-1]["unproven_handoffs"][0]["reason"])

        with self.subTest(case="merged_deleted_branch_unreachable_merge_commit"):
            self.edit_state(lambda _s, task: task["review_submission"].update(merge_commit="5" * 40))
            with (
                mock.patch.object(ai_status, "resolve_task_sha", return_value=None),
                mock.patch.object(ai_status, "task_pr_ci_status", return_value=("MERGED", "success")),
            ):
                state = self.assign("Claude", self.CURRENT)
            self.assertEqual(self.subject_handoffs(state), [sent])
            self.assertIn("could not be verified in git history", ai_status.load_logs()[-1]["unproven_handoffs"][0]["reason"])
            self.edit_state(lambda _s, task, mc=merge_commit: task["review_submission"].update(merge_commit=mc))

        for name, pr_status in (("merged_pr_unknown", None), ("merged_pr_closed", "CLOSED")):
            with self.subTest(case=name):
                with (
                    mock.patch.object(ai_status, "resolve_task_sha", return_value=None),
                    mock.patch.object(ai_status, "task_pr_ci_status", return_value=(pr_status, "unknown")),
                ):
                    state = self.assign("Claude", self.CURRENT)
                self.assertEqual(self.subject_handoffs(state), [sent])

        for name, pr_overrides in (
            ("merged_deleted_branch_wrong_base", {"baseRefName": "main"}),
            ("merged_deleted_branch_wrong_head_branch", {"headRefName": "task/OTHER"}),
        ):
            with self.subTest(case=name):
                with (
                    mock.patch.object(ai_status, "resolve_task_sha", return_value=None),
                    mock.patch.object(ai_status, "task_pr_ci_status", side_effect=real_task_pr_ci_status),
                    mock.patch.object(ai_status, "run_gh_json_command", return_value={**merged_pr, **pr_overrides}),
                ):
                    ai_status.clear_ai_status_caches()
                    state = self.assign("Claude", self.CURRENT)
                self.assertEqual(self.subject_handoffs(state), [sent])
                self.assertIn("PR #4242", ai_status.load_logs()[-1]["unproven_handoffs"][0]["reason"])

        with self.subTest(case="merged_deleted_branch_task_retargeted_base"):
            with (
                mock.patch.object(ai_status, "resolve_task_sha", return_value=None),
                mock.patch.object(ai_status, "task_pr_ci_status", side_effect=real_task_pr_ci_status),
                mock.patch.object(ai_status, "run_gh_json_command", return_value=merged_pr),
            ):
                ai_status.clear_ai_status_caches()
                state = self.assign("Claude", self.CURRENT, metadata={"base_branch": "main"})
            self.assertEqual(self.subject_handoffs(state), [sent])
            self.assertIn("targets base_branch 'main'", ai_status.load_logs()[-1]["unproven_handoffs"][0]["reason"])
            # Restore task base_branch before final deleted-branch settle check; one assign clears pre-assign state.
            with (
                mock.patch.object(ai_status, "resolve_task_sha", return_value=None),
                mock.patch.object(ai_status, "task_pr_ci_status", side_effect=real_task_pr_ci_status),
                mock.patch.object(ai_status, "run_gh_json_command", return_value=merged_pr),
            ):
                ai_status.clear_ai_status_caches()
                state = self.assign("Claude", self.CURRENT, metadata={"base_branch": "dev"})
            self.assertEqual(self.subject_handoffs(state), [sent])
            self.assertTrue(
                ai_status.load_logs()[-1]["unproven_handoffs"][0]["reason"].startswith("before this assignment, ")
            )

        with self.subTest(case="merged_deleted_branch_settles"):
            with (
                mock.patch.object(ai_status, "resolve_task_sha", return_value=None),
                mock.patch.object(ai_status, "task_pr_ci_status", side_effect=real_task_pr_ci_status),
                mock.patch.object(ai_status, "run_gh_json_command", return_value=merged_pr),
            ):
                ai_status.clear_ai_status_caches()
                state = self.assign("Claude", self.CURRENT)
            self.assertEqual(self.subject_handoffs(state), [self.settled(sent)])
            self.assertNotIn("unproven_handoffs", ai_status.load_logs()[-1])

    def test_origin_remote_mismatch_never_leaks_raw_url_to_stdout_log_or_mirror(self) -> None:
        """Rejection reasons report only the repo slug/category, never raw origin URLs."""
        secret_marker = "TEST-ONLY-ORIGIN-CRED-7E4B9C"
        cases = (
            (
                "foreign_github_with_userinfo_phase1",
                f"https://x-access-token:{secret_marker}@github.com/other-org/other-repo.git",
                "repository_checkout_mismatch",
            ),
            (
                "foreign_github_with_userinfo_phase2",
                f"https://x-access-token:{secret_marker}@github.com/other-org/other-repo.git/",
                "other-org/other-repo",
            ),
            (
                "non_github_with_userinfo",
                f"https://deploy:{secret_marker}@git-private.internal.example/alfloop-dev/odayplus.git",
                "does not identify GitHub repository",
            ),
            (
                "local_path_with_marker",
                f"file:///private/{secret_marker}/odayplus",
                "repository_checkout_mismatch",
            ),
            (
                "relative_local_with_marker",
                f"local-origin-{secret_marker}",
                "does not identify GitHub repository",
            ),
        )
        for name, remote_url, expected_reason in cases:
            with self.subTest(case=name):
                self.fresh()
                sent = self.left_behind()
                subprocess.run(
                    ["git", "remote", "set-url", "origin", remote_url],
                    cwd=self.source_repo,
                    check=True,
                )
                with contextlib.redirect_stdout(io.StringIO()) as output:
                    state = self.assign("Claude", self.CURRENT)
                self.assertEqual(self.subject_handoffs(state), [sent])
                entry = ai_status.load_logs()[-1]
                self.assertNotIn("superseded_handoffs", entry)
                (reported,) = entry["unproven_handoffs"]
                self.assertIn(expected_reason, reported["reason"])
                self.assertIn(reported["reason"], output.getvalue())

                log_text = ai_status.LOG_FILE.read_text(encoding="utf-8")
                mirror_log_path = ai_status.DOCS_SITE_DIR / "ai-activity-log.jsonl"
                self.assertTrue(mirror_log_path.is_file())
                mirror_log_text = mirror_log_path.read_text(encoding="utf-8")
                self.assertIn(reported["reason"], mirror_log_text)
                status_text = ai_status.STATUS_FILE.read_text(encoding="utf-8")
                mirror_status_text = (ai_status.DOCS_SITE_DIR / "ai-status.json").read_text(encoding="utf-8")

                for surface in (output.getvalue(), log_text, mirror_log_text, status_text, mirror_status_text):
                    self.assertNotIn(secret_marker, surface)
                    self.assertNotIn(secret_marker.lower(), surface)
                    self.assertNotIn(remote_url, surface)

    def test_base_branch_conflict_before_or_in_the_same_assignment_keeps_the_handoff(self) -> None:
        """Task base_branch (explicit or default) must match submission base_branch on both sides of assign."""
        real_delivery_merge_target_branch = ai_status.delivery_merge_target_branch
        real_task_pr_ci_status = ai_status.task_pr_ci_status

        # 1. Same-call retarget (e.g. assign(..., metadata={'base_branch': 'main'})) against a dev PR/submission.
        sent = self.left_behind()
        with contextlib.redirect_stdout(io.StringIO()) as output:
            state = self.assign("Claude", self.CURRENT, metadata={"base_branch": "main"})
        self.assertEqual(self.task(state)["base_branch"], "main")
        self.assertEqual(self.subject_handoffs(state), [sent])
        entry = ai_status.load_logs()[-1]
        self.assertNotIn("superseded_handoffs", entry)
        (reported,) = entry["unproven_handoffs"]
        self.assertIn("targets base_branch 'main'", reported["reason"])
        self.assertIn("'dev'", reported["reason"])
        self.assertIn(reported["reason"], output.getvalue())

        # 2. Pre-existing base_branch conflict left untouched on repeat assign still keeps pending.
        with contextlib.redirect_stdout(io.StringIO()) as output:
            state = self.assign("Claude", self.CURRENT)
        self.assertEqual(self.subject_handoffs(state), [sent])
        (reported,) = ai_status.load_logs()[-1]["unproven_handoffs"]
        self.assertIn("targets base_branch 'main'", reported["reason"])
        self.assertIn(reported["reason"], output.getvalue())

        # 3. Pre-existing conflict corrected in the same assign (to 'dev' or cleared to None)
        #    keeps pending for the pre-assignment record, then settles on the next assign.
        for corrected in ("dev", None):
            with self.subTest(corrected=corrected):
                self.fresh()
                sent = self.left_behind()
                self.edit_state(lambda _s, task: task.update(base_branch="main"))
                with contextlib.redirect_stdout(io.StringIO()) as output:
                    state = self.assign("Claude", self.CURRENT, metadata={"base_branch": corrected})
                self.assertEqual(self.task(state)["base_branch"], corrected)
                self.assertEqual(self.subject_handoffs(state), [sent])
                (reported,) = ai_status.load_logs()[-1]["unproven_handoffs"]
                self.assertTrue(reported["reason"].startswith("before this assignment, "))
                self.assertIn("targets base_branch 'main'", reported["reason"])
                self.assertIn(reported["reason"], output.getvalue())
                settled = self.assign("Claude", self.CURRENT)
                self.assertEqual(self.subject_handoffs(settled), [self.settled(sent)])

        # 4. Invalid non-string base_branch in metadata or task keeps pending.
        self.fresh()
        sent = self.left_behind()
        state = self.assign("Claude", self.CURRENT, metadata={"base_branch": 123})
        self.assertEqual(self.subject_handoffs(state), [sent])
        self.assertIn("invalid base_branch 123", ai_status.load_logs()[-1]["unproven_handoffs"][0]["reason"])

        # 5. Submission base_branch mismatch against event or missing base_branch keeps pending.
        self.fresh()
        sent = self.left_behind()
        self.edit_state(lambda _s, task: task["review_submission"].update(base_branch="main"))
        state = self.assign("Claude", self.CURRENT)
        self.assertEqual(self.subject_handoffs(state), [sent])
        self.assertIn("sent for base_branch 'dev'", ai_status.load_logs()[-1]["unproven_handoffs"][0]["reason"])

        self.fresh()
        sent = self.left_behind()
        self.edit_state(lambda _s, task: task["review_submission"].pop("base_branch", None))
        kept_logs = []
        for log_entry in ai_status.load_logs():
            if log_entry.get("type") == "review_submission":
                sub = dict(log_entry["submission"])
                sub.pop("base_branch", None)
                log_entry = {**log_entry, "submission": sub}
            kept_logs.append(log_entry)
        ai_status.LOG_FILE.write_text("".join(json.dumps(e) + "\n" for e in kept_logs), encoding="utf-8")
        state = self.assign("Claude", self.CURRENT)
        self.assertEqual(self.subject_handoffs(state), [sent])
        self.assertIn("has no base_branch", ai_status.load_logs()[-1]["unproven_handoffs"][0]["reason"])

        # 6. Normal omitted base_branch uses real delivery_merge_target_branch and task_pr_base_branch defaults
        #    and settles when PR matches; any effective target differing from submission base_branch keeps pending.
        def pr_payload() -> dict[str, Any]:
            return {
                "number": 4242,
                "state": "OPEN",
                "headRefOid": self.head,
                "headRefName": f"task/{self.TASK_ID}",
                "baseRefName": "dev",
                "statusCheckRollup": [
                    {
                        "__typename": "CheckRun",
                        "name": "CI/orchestrator",
                        "status": "COMPLETED",
                        "conclusion": "SUCCESS",
                    }
                ],
            }

        cases = (
            ("omitted_uses_dev_default", "dev", "dev", True, "dev", None, True, None),
            ("explicit_dev_matches", "dev", "dev", True, "dev", {"base_branch": "dev"}, True, None),
            ("repo_default_main_conflicts_with_dev_submission", "main", "dev", True, "main", None, False, "targets base_branch 'main'"),
            ("task_pr_target_main_conflicts_with_dev_submission", "dev", "main", True, "dev", None, False, "task_pr_base_branch"),
            ("branch_workflow_disabled_default_main_conflicts", "dev", "dev", False, "main", None, False, "task_pr_base_branch"),
            ("explicit_dev_overrides_task_pr_target_main", "dev", "main", True, "dev", {"base_branch": "dev"}, False, "before this assignment, "),
        )
        for (
            case,
            default_branch,
            pr_target_branch,
            workflow_enabled,
            bus_default_branch,
            assign_meta,
            should_settle,
            expected_fragment,
        ) in cases:
            with self.subTest(case=case):
                self.fresh()
                sent = self.left_behind()
                matching_pr = pr_payload()
                cfg = json.loads(Path(_TEST_CONFIG).read_text(encoding="utf-8"))
                bw = cfg.setdefault("branch_workflow", {})
                bw["enabled"] = workflow_enabled
                bw["dev_branch"] = default_branch
                bw.setdefault("task_pr", {})["target_branch"] = pr_target_branch
                cfg.setdefault("github_bus", {})["default_branch"] = bus_default_branch
                cfg.setdefault("coordination", {}).setdefault("repositories", {}).setdefault("pantheon", {})[
                    "default_branch"
                ] = default_branch
                custom_cfg = ai_status.STATUS_ROOT / ".orchestrator" / f"custom-{case}.json"
                custom_cfg.parent.mkdir(parents=True, exist_ok=True)
                custom_cfg.write_text(json.dumps(cfg, indent=2), encoding="utf-8")
                with (
                    mock.patch.dict(
                        os.environ,
                        {"ORCH_CONFIG_PATH": str(custom_cfg), "PANTHEON_CONFIG_PATH": str(custom_cfg)},
                        clear=False,
                    ),
                    mock.patch.object(
                        ai_status, "delivery_merge_target_branch", side_effect=real_delivery_merge_target_branch
                    ),
                    mock.patch.object(ai_status, "task_pr_ci_status", side_effect=real_task_pr_ci_status),
                    mock.patch.object(ai_status, "run_gh_json_command", return_value=matching_pr),
                    contextlib.redirect_stdout(io.StringIO()) as output,
                ):
                    ai_status.clear_ai_status_caches()
                    state = self.assign("Claude", self.CURRENT, metadata=assign_meta)
                    if should_settle:
                        self.assertEqual(self.subject_handoffs(state), [self.settled(sent)])
                        self.assertNotIn("unproven_handoffs", ai_status.load_logs()[-1])
                    else:
                        self.assertEqual(self.subject_handoffs(state), [sent])
                        entry = ai_status.load_logs()[-1]
                        self.assertNotIn("superseded_handoffs", entry)
                        (reported,) = entry["unproven_handoffs"]
                        self.assertIn("targets base_branch 'main'", reported["reason"])
                        if expected_fragment:
                            self.assertIn(expected_fragment, reported["reason"])
                        self.assertIn(reported["reason"], output.getvalue())
                        if case == "explicit_dev_overrides_task_pr_target_main":
                            self.assertEqual(self.task(state)["base_branch"], "dev")
                            self.assertIn("task_pr_base_branch", reported["reason"])
                            settled = self.assign("Claude", self.CURRENT)
                            self.assertEqual(self.subject_handoffs(settled), [self.settled(sent)])
                            self.assertNotIn("unproven_handoffs", ai_status.load_logs()[-1])
                ai_status.clear_ai_status_caches()

        # 7. Merged deleted branch also enforces task_pr_base_branch vs dev PR.
        for case, pr_target_branch, should_settle in (
            ("merged_deleted_task_pr_target_dev", "dev", True),
            ("merged_deleted_task_pr_target_main_conflicts", "main", False),
        ):
            with self.subTest(case=case):
                self.fresh()
                sent = self.submitted()
                branch = f"task/{self.TASK_ID}"
                subprocess.run(["git", "checkout", "-q", "dev"], cwd=self.source_repo, check=True)
                subprocess.run(
                    ["git", "merge", "-q", "--no-ff", "-m", "Merge PR #4242", branch],
                    cwd=self.source_repo,
                    check=True,
                )
                merge_commit = subprocess.run(
                    ["git", "rev-parse", "HEAD"], cwd=self.source_repo, check=True, capture_output=True, text=True
                ).stdout.strip()
                subprocess.run(
                    ["git", "update-ref", "refs/remotes/origin/dev", merge_commit],
                    cwd=self.source_repo,
                    check=True,
                )
                subprocess.run(["git", "checkout", "-q", branch], cwd=self.source_repo, check=True)
                merged_pr = {
                    **pr_payload(),
                    "state": "MERGED",
                    "url": "https://github.com/alfloop-dev/odayplus/pull/4242",
                    "isDraft": False,
                    "mergedAt": "2026-12-14T14:00:00Z",
                    "mergeCommit": {"oid": merge_commit},
                }
                with mock.patch.object(ai_status, "run_gh_json_command", return_value=merged_pr):
                    self.run_as("Claude", "submit_review", self.TASK_ID, "4242", "Merged recovery")
                self.older_assign("Claude", self.CURRENT)
                cfg = json.loads(Path(_TEST_CONFIG).read_text(encoding="utf-8"))
                cfg.setdefault("branch_workflow", {}).setdefault("task_pr", {})["target_branch"] = pr_target_branch
                custom_cfg = ai_status.STATUS_ROOT / ".orchestrator" / f"custom-{case}.json"
                custom_cfg.parent.mkdir(parents=True, exist_ok=True)
                custom_cfg.write_text(json.dumps(cfg, indent=2), encoding="utf-8")
                with (
                    mock.patch.dict(
                        os.environ,
                        {"ORCH_CONFIG_PATH": str(custom_cfg), "PANTHEON_CONFIG_PATH": str(custom_cfg)},
                        clear=False,
                    ),
                    mock.patch.object(
                        ai_status, "delivery_merge_target_branch", side_effect=real_delivery_merge_target_branch
                    ),
                    mock.patch.object(ai_status, "resolve_task_sha", return_value=None),
                    mock.patch.object(ai_status, "task_pr_ci_status", side_effect=real_task_pr_ci_status),
                    mock.patch.object(ai_status, "run_gh_json_command", return_value=merged_pr),
                ):
                    ai_status.clear_ai_status_caches()
                    state = self.assign("Claude", self.CURRENT)
                ai_status.clear_ai_status_caches()
                if should_settle:
                    self.assertEqual(self.subject_handoffs(state), [self.settled(sent)])
                    self.assertNotIn("unproven_handoffs", ai_status.load_logs()[-1])
                else:
                    self.assertEqual(self.subject_handoffs(state), [sent])
                    self.assertIn(
                        "targets base_branch 'main'",
                        ai_status.load_logs()[-1]["unproven_handoffs"][0]["reason"],
                    )


class ActivityLogRotationTests(unittest.TestCase):
    def _make_log(self, *, size_per_line: int = 200, line_count: int = 100) -> Path:
        tmp = tempfile.TemporaryDirectory(prefix="ai-status-rotate-")
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        log_path = root / "ai-activity-log.jsonl"
        payload = ("x" * (size_per_line - 1)) + "\n"
        log_path.write_text(payload * line_count, encoding="utf-8")
        return log_path

    def test_does_not_rotate_when_under_threshold(self) -> None:
        log_path = self._make_log(line_count=10)
        with (
            mock.patch.object(ai_status, "LOG_FILE", log_path),
            mock.patch.object(ai_status, "LOG_ROTATE_MAX_BYTES", 1_000_000),
            mock.patch.object(ai_status, "LOG_ROTATE_KEEP_LINES", 5),
        ):
            archive = ai_status.maybe_rotate_activity_log()
        self.assertIsNone(archive)
        self.assertEqual(len(log_path.read_bytes().splitlines()), 10)
        archive_dir = log_path.parent / "archive" / "logs"
        self.assertFalse(archive_dir.exists())

    def test_rotates_and_keeps_tail_when_over_threshold(self) -> None:
        log_path = self._make_log(size_per_line=200, line_count=100)  # ~20 KB
        with (
            mock.patch.object(ai_status, "LOG_FILE", log_path),
            mock.patch.object(ai_status, "LOG_ROTATE_MAX_BYTES", 5_000),
            mock.patch.object(ai_status, "LOG_ROTATE_KEEP_LINES", 8),
        ):
            archive = ai_status.maybe_rotate_activity_log()
        assert archive is not None
        self.assertTrue(archive.exists())
        self.assertTrue(str(archive).endswith(".gz"))
        # The active log now holds just the tail
        active_lines = log_path.read_bytes().splitlines()
        self.assertEqual(len(active_lines), 8)
        # The gzip archive holds the full original
        import gzip as _gz
        with _gz.open(archive, "rb") as fh:
            archived = fh.read().splitlines()
        self.assertEqual(len(archived), 100)

    def test_rotation_preserves_inode_for_concurrent_appenders(self) -> None:
        log_path = self._make_log(line_count=80)
        before_inode = log_path.stat().st_ino
        with (
            mock.patch.object(ai_status, "LOG_FILE", log_path),
            mock.patch.object(ai_status, "LOG_ROTATE_MAX_BYTES", 1),
            mock.patch.object(ai_status, "LOG_ROTATE_KEEP_LINES", 3),
        ):
            ai_status.maybe_rotate_activity_log()
        after_inode = log_path.stat().st_ino
        self.assertEqual(before_inode, after_inode)

    def test_append_log_triggers_rotation(self) -> None:
        log_path = self._make_log(size_per_line=200, line_count=50)  # ~10 KB
        with (
            mock.patch.object(ai_status, "LOG_FILE", log_path),
            mock.patch.object(ai_status, "LOG_ROTATE_MAX_BYTES", 5_000),
            mock.patch.object(ai_status, "LOG_ROTATE_KEEP_LINES", 4),
        ):
            ai_status.append_log({"ts": "2026-05-18T00:00:00Z", "msg": "new entry"})
        active_lines = log_path.read_text(encoding="utf-8").splitlines()
        # 4 kept tail lines + 1 new = 5
        self.assertEqual(len(active_lines), 5)
        self.assertIn("new entry", active_lines[-1])
        archive_dir = log_path.parent / "archive" / "logs"
        archives = list(archive_dir.glob("*.gz"))
        self.assertEqual(len(archives), 1)


class StatusCheckEmissionTests(unittest.TestCase):
    def setUp(self) -> None:
        ai_status.clear_ai_status_caches()

    def test_get_repository_slug_safe_env(self) -> None:
        with mock.patch.dict(os.environ, {"GITHUB_REPOSITORY": "test-owner/test-repo"}):
            self.assertEqual(ai_status.get_repository_slug_safe(), "test-owner/test-repo")

    def test_get_repository_slug_safe_config(self) -> None:
        with mock.patch.dict(os.environ, {}, clear=True):
            with mock.patch.object(ai_status, "status_runtime_config", return_value={"repository": "foo/bar"}), \
                 mock.patch.object(ai_status, "repository_slug", return_value="foo/bar"):
                self.assertEqual(ai_status.get_repository_slug_safe(), "foo/bar")

    def test_review_gate_posts_to_the_repository_that_owns_the_task(self) -> None:
        # A status is addressed as repos/<slug>/statuses/<sha>. Posting a
        # data-platform commit against the fleet repo returns HTTP 422
        # "No commit found for SHA" on every retry, forever.
        task = {
            "id": "DPF-GOV-001",
            "reviewer": "Codex",
            "repository": "alfloop-dev/oday-data-platform",
        }
        binding = multi_repo_registry.RepositoryBinding(
            repo_id="oday_data_platform",
            slug="alfloop-dev/oday-data-platform",
            root=Path("/tmp/oday-data-platform"),
            source="repository:oday_data_platform",
        )
        with (
            mock.patch.object(ai_status, "resolve_task_sha", return_value="a" * 40),
            mock.patch.object(ai_status, "status_runtime_config", return_value={}),
            mock.patch.object(ai_status, "resolve_task_repository", return_value=binding),
            mock.patch.object(ai_status, "get_repository_slug_safe", return_value="alfloop-dev/odayplus"),
        ):
            payload = ai_status.task_review_status_payload(task, "review")

        self.assertIsNotNone(payload)
        self.assertEqual(payload["repo_slug"], "alfloop-dev/oday-data-platform")

    def test_review_gate_falls_back_to_the_fleet_slug_without_a_binding(self) -> None:
        with (
            mock.patch.object(ai_status, "resolve_task_sha", return_value="b" * 40),
            mock.patch.object(ai_status, "status_runtime_config", side_effect=RuntimeError("no config")),
            mock.patch.object(ai_status, "get_repository_slug_safe", return_value="alfloop-dev/odayplus"),
        ):
            payload = ai_status.task_review_status_payload({"id": "ODP-001"}, "review")

        self.assertEqual(payload["repo_slug"], "alfloop-dev/odayplus")

    def test_resolve_task_sha_rejects_branch_absent_old_pr_and_local_head(self) -> None:
        mock_result = mock.Mock(returncode=0, stdout="")

        with mock.patch("subprocess.run", return_value=mock_result) as mock_run, \
             mock.patch.object(ai_status, "get_gh_executable", return_value="gh"):
            sha = ai_status.resolve_task_sha("ODP-001")
            self.assertIsNone(sha)
            mock_run.assert_called_once_with(
                [
                    "git",
                    "ls-remote",
                    "--heads",
                    "origin",
                    "refs/heads/task/ODP-001",
                    "refs/heads/task-ODP-001",
                ],
                capture_output=True,
                text=True,
                check=False,
                cwd=ai_status.ROOT,
                timeout=ai_status.COMMAND_TIMEOUT_SECONDS,
            )

    def test_resolve_task_sha_prefers_pushed_remote_over_local_and_merged_pr(self) -> None:
        task_id = "ODP-REMOTE-001"
        remote_sha = "2" * 40
        local_sha = "3" * 40
        merged_pr_sha = "1" * 40

        def side_effect(cmd, **kwargs):
            result = mock.Mock(returncode=1, stdout="")
            if cmd[:4] == ["git", "ls-remote", "--heads", "origin"]:
                result.returncode = 0
                result.stdout = f"{remote_sha}\trefs/heads/task/{task_id}\n"
            elif cmd == ["git", "branch", "--show-current"]:
                result.returncode = 0
                result.stdout = f"task/{task_id}\n"
            elif cmd == ["git", "rev-parse", "HEAD"]:
                result.returncode = 0
                result.stdout = f"{local_sha}\n"
            elif "pr" in cmd and "view" in cmd:
                result.returncode = 0
                result.stdout = json.dumps({"headRefOid": merged_pr_sha})
            return result

        with mock.patch("subprocess.run", side_effect=side_effect) as mock_run:
            sha = ai_status.resolve_task_sha(task_id)

        self.assertEqual(sha, remote_sha)
        self.assertEqual(mock_run.call_count, 1)

    def test_resolve_task_sha_rejects_remote_failure_without_cached_fallback(self) -> None:
        with mock.patch(
            "subprocess.run",
            return_value=mock.Mock(returncode=1, stdout="stale-cached-ref"),
        ) as mock_run:
            with self.assertRaisesRegex(RuntimeError, "unverifiable"):
                ai_status.resolve_task_sha("ODP-001")
        mock_run.assert_called_once()

    def test_remote_sha_timeout_rejects_warm_cache_and_partial_output(self) -> None:
        task_id = "ODP-TIMEOUT-001"
        old_sha, partial_sha = "a" * 40, "b" * 40
        with mock.patch(
            "subprocess.run",
            return_value=mock.Mock(returncode=0, stdout=f"{old_sha}\trefs/heads/task/{task_id}\n"),
        ):
            self.assertEqual(ai_status.resolve_task_sha(task_id), old_sha)

        timed_out = subprocess.TimeoutExpired(
            ["git", "ls-remote"], ai_status.COMMAND_TIMEOUT_SECONDS,
            output=f"{partial_sha}\trefs/heads/task/{task_id}\n",
        )
        with (
            mock.patch("subprocess.run", side_effect=timed_out) as remote,
            mock.patch.object(ai_status, "post_task_review_status_payload") as post,
        ):
            with self.assertRaisesRegex(RuntimeError, "timed out"):
                ai_status.resolve_task_sha(task_id, force_refresh=True)
            ai_status.emit_task_review_status_check(
                {"id": task_id, "approved_head": old_sha}, "review_approved"
            )
        self.assertEqual(remote.call_count, 2)
        self.assertEqual(remote.call_args.kwargs["timeout"], ai_status.COMMAND_TIMEOUT_SECONDS)
        post.assert_not_called()

    def test_sync_continues_other_tasks_after_a_remote_head_timeout(self) -> None:
        before = {
            "tasks": [
                {"id": "ODP-TIMEOUT-001", "status": "review_approved", "review_gate_sha": "a" * 40},
                {"id": "ODP-READY-001", "status": "review", "review_gate_sha": "b" * 40},
            ]
        }
        after = {"tasks": [dict(task) for task in before["tasks"]]}
        responses = [
            subprocess.TimeoutExpired(["git", "ls-remote"], ai_status.COMMAND_TIMEOUT_SECONDS),
            mock.Mock(returncode=0, stdout=f"{'c' * 40}\trefs/heads/task/ODP-READY-001\n"),
        ]
        with (
            mock.patch("subprocess.run", side_effect=responses) as remote,
            mock.patch.object(ai_status, "task_repository_slug_safe", return_value="owner/repo"),
            mock.patch.object(ai_status, "post_task_review_status_payload", return_value=(True, "")) as post,
        ):
            ai_status.emit_status_checks_for_changed_tasks(before, after, "sync", [])
        self.assertEqual(remote.call_count, 2)
        self.assertTrue(all(call.kwargs["timeout"] == ai_status.COMMAND_TIMEOUT_SECONDS for call in remote.call_args_list))
        self.assertEqual([(call.args[0]["sha"], call.args[0]["state"])
                          for call in post.call_args_list],
                         [("b" * 40, "pending"), ("c" * 40, "pending")])
        self.assertEqual(post.call_args.args[0]["sha"], "c" * 40)
        self.assertEqual(post.call_args.args[0]["state"], "pending")
        self.assertEqual(after["tasks"][0]["review_gate_sha"], "a" * 40)
        self.assertEqual(after["tasks"][1]["review_gate_sha"], "c" * 40)

    def test_revoked_success_survives_head_timeout_and_same_head_sync(self) -> None:
        for command, status, expected in (("reopen", "in_progress", "failure"), ("re_review", "review", "pending")):
            with self.subTest(command=command):
                sha = "a" * 40
                before = {"tasks": [{"id": "T-REVOKE", "status": "review_approved",
                                     "approved_head": sha, "review_gate_sha": sha, "reviewer": "Codex2"}]}
                after = json.loads(json.dumps(before))
                after["tasks"][0]["status"] = status
                after["tasks"][0].pop("approved_head")
                ai_status.clear_ai_status_caches()
                with (
                    mock.patch.object(ai_status, "status_runtime_config", return_value={}),
                    mock.patch.object(ai_status, "load_state", return_value=after),
                    mock.patch.object(ai_status, "resolve_task_repository", return_value=mock.Mock(resolved=False)),
                    mock.patch.object(ai_status, "task_repository_slug_safe", return_value="owner/repo"),
                    mock.patch.object(ai_status, "post_task_review_status_payload", return_value=(True, "")) as post,
                ):
                    with mock.patch.object(ai_status.subprocess, "run", side_effect=subprocess.TimeoutExpired(
                        ["git", "ls-remote"], ai_status.COMMAND_TIMEOUT_SECONDS,
                    )):
                        ai_status.emit_status_checks_for_changed_tasks(before, after, command, ["T-REVOKE"])
                    self.assertEqual(post.call_args.args[0]["state"], expected)
                    self.assertEqual(post.call_args.args[0]["sha"], sha)
                    self.assertTrue(after["tasks"][0]["review_gate_refresh_pending"])
                    # Reload canonical JSON and clear the process cache: this is
                    # a later CLI sync, not an in-memory retry in the transition.
                    restored = json.loads(json.dumps(after))
                    ai_status.clear_ai_status_caches()
                    with mock.patch.object(ai_status, "resolve_task_sha", return_value=sha):
                        ai_status.reconcile_status_check_outbox(restored)
                        ai_status.emit_status_checks_for_changed_tasks(
                            json.loads(json.dumps(restored)), restored, "sync", [],
                        )
                    self.assertEqual(post.call_count, 2)
                    self.assertEqual(post.call_args.args[0]["state"], expected)
                    self.assertNotIn("review_gate_refresh_pending", restored["tasks"][0])
                    self.assertEqual(restored["tasks"][0]["review_gate_sha"], sha)

    def test_failed_revocation_is_durable_and_recovery_drains_old_payloads(self) -> None:
        sha = "a" * 40
        task = {"id": "T-REVOKE", "status": "review", "review_gate_sha": sha}
        with (
            mock.patch.object(ai_status, "resolve_task_sha", return_value=None),
            mock.patch.object(ai_status, "task_repository_slug_safe", return_value="owner/repo"),
            mock.patch.object(ai_status, "post_task_review_status_payload", return_value=(False, "network down")),
        ):
            ai_status.emit_task_review_status_check(task, "review")
            ai_status.emit_task_review_status_check(task, "review")
        self.assertEqual(len(task["status_check_outbox"]), 1)
        self.assertTrue(task["review_gate_refresh_pending"])
        state = json.loads(json.dumps({"tasks": [task]}))
        with (
            mock.patch.object(ai_status, "resolve_task_sha", return_value=sha),
            mock.patch.object(ai_status, "task_repository_slug_safe", return_value="owner/repo"),
            mock.patch.object(ai_status, "post_task_review_status_payload", return_value=(True, "")) as post,
        ):
            self.assertEqual(ai_status.reconcile_status_check_outbox(state), (1, 0))
            ai_status.emit_status_checks_for_changed_tasks(json.loads(json.dumps(state)), state, "sync", [])
        self.assertEqual([call.args[0]["state"] for call in post.call_args_list], ["pending", "pending"])
        self.assertNotIn("status_check_outbox", state["tasks"][0])
        self.assertNotIn("review_gate_refresh_pending", state["tasks"][0])

    def test_unknown_first_review_retries_but_unpublished_todo_does_not(self) -> None:
        review = {"id": "T-FIRST", "status": "review"}
        todo = {"id": "T-NEW", "status": "todo"}
        with mock.patch.object(ai_status, "resolve_task_sha", return_value=None), \
                mock.patch.object(ai_status, "post_task_review_status_payload") as post:
            ai_status.emit_task_review_status_check(review, "review")
            ai_status.emit_task_review_status_check(todo, "todo")
        post.assert_not_called()
        self.assertTrue(review["review_gate_refresh_pending"])
        self.assertNotIn("review_gate_refresh_pending", todo)
        with (
            mock.patch.object(ai_status, "resolve_task_sha", return_value="b" * 40),
            mock.patch.object(ai_status, "task_repository_slug_safe", return_value="owner/repo"),
            mock.patch.object(ai_status, "post_task_review_status_payload", return_value=(True, "")) as post,
        ):
            state = {"tasks": [json.loads(json.dumps(review))]}
            ai_status.emit_status_checks_for_changed_tasks(json.loads(json.dumps(state)), state, "sync", [])
        self.assertEqual(post.call_args.args[0]["state"], "pending")
        self.assertEqual(state["tasks"][0]["review_gate_sha"], "b" * 40)

    def test_positive_outbox_requires_sync_and_current_authority(self) -> None:
        sha = "a" * 40
        task = {"id": "T-REVOKE", "status": "in_progress", "review_gate_sha": sha}
        old_success = {"repo_slug": "owner/repo", "sha": sha, "state": "success",
                       "context": "task-review-gate", "description": "Previously approved"}
        ai_status.enqueue_status_check_outbox(task, old_success, "API response lost")
        state = {"tasks": [task]}
        with mock.patch.object(ai_status, "resolve_task_sha") as remote, \
                mock.patch.object(ai_status, "post_task_review_status_payload") as post:
            self.assertEqual(ai_status.reconcile_status_check_outbox(state, refresh_review_gates=False), (0, 1))
        remote.assert_not_called()
        post.assert_not_called()
        with mock.patch.object(ai_status, "resolve_task_sha", return_value=None), \
                mock.patch.object(ai_status, "post_task_review_status_payload", return_value=(False, "network down")) as post:
            self.assertEqual(ai_status.reconcile_status_check_outbox(state), (0, 1))
        post.assert_called_once()
        self.assertEqual(post.call_args.args[0]["state"], "failure")
        self.assertEqual(task["status_check_outbox"][0]["state"], "failure")
        with (
            mock.patch.object(ai_status, "resolve_task_sha", return_value=sha),
            mock.patch.object(ai_status, "task_repository_slug_safe", return_value="owner/repo"),
            mock.patch.object(ai_status, "post_task_review_status_payload", return_value=(True, "")) as post,
        ):
            self.assertEqual(ai_status.reconcile_status_check_outbox(state), (1, 0))
            ai_status.emit_status_checks_for_changed_tasks(json.loads(json.dumps(state)), state, "sync", [])
        self.assertTrue(all(call.args[0]["state"] == "failure" for call in post.call_args_list))
        self.assertNotIn("review_gate_refresh_pending", task)

    def test_lost_success_response_revokes_all_targets_after_timeout_and_reload(self) -> None:
        # Model real delivery separately from the client acknowledgement. B may
        # already be success although the last confirmed gate is A or absent.
        for previous in ("a" * 40, None):
            for command, status, expected in (("reopen", "in_progress", "failure"),
                                              ("re_review", "review", "pending")):
                for revocation_fails in (False, True):
                    with self.subTest(previous=previous, command=command, revocation_fails=revocation_fails):
                        sha = "b" * 40
                        task = {"id": "T-LOST-RESPONSE", "status": "review", "reviewer": "Codex2",
                                "review_submission": {"remote_sha": sha}}
                        if previous:
                            task["review_gate_sha"] = previous
                        state = {"tasks": [task]}
                        github = {}

                        def accepted(payload, github=github):
                            github[ai_status.status_check_target(payload)] = payload["state"]
                            return True, ""

                        def response_lost(payload, accept=accepted):
                            accept(payload)
                            return False, "Response lost after server accepted POST"

                        with mock.patch.object(ai_status, "resolve_task_sha", return_value=sha), \
                                mock.patch.object(ai_status, "task_repository_slug_safe", return_value="owner/repo"):
                            with mock.patch.object(ai_status, "post_task_review_status_payload",
                                                   return_value=(False, "network down")):
                                ai_status.emit_task_review_status_check(task, "review")
                            task.update(status="review_approved", approved_head=sha)
                            with mock.patch.object(ai_status, "post_task_review_status_payload", side_effect=accepted):
                                ai_status.reconcile_status_check_outbox(state, refresh_review_gates=False)
                            with mock.patch.object(ai_status, "post_task_review_status_payload", side_effect=response_lost):
                                ai_status.emit_task_review_status_check(task, "review_approved")
                        target = ("owner/repo", sha, "task-review-gate")
                        self.assertEqual(github[target], "success")
                        self.assertEqual(task.get("review_gate_sha"), previous)
                        self.assertEqual([p["state"] for p in task["status_check_outbox"]
                                          if p["sha"] == sha], ["success"])
                        state = json.loads(json.dumps(state))
                        before = json.loads(json.dumps(state))
                        task = state["tasks"][0]
                        task["status"] = status
                        task.pop("approved_head")
                        ai_status.clear_ai_status_caches()
                        with (
                            mock.patch.object(ai_status, "status_runtime_config", return_value={}),
                            mock.patch.object(ai_status, "load_state", return_value=state),
                            mock.patch.object(ai_status, "resolve_task_repository", return_value=mock.Mock(resolved=False)),
                            mock.patch.object(ai_status, "task_repository_slug_safe", return_value="owner/repo"),
                            mock.patch.object(ai_status.subprocess, "run", side_effect=subprocess.TimeoutExpired(
                                ["git", "ls-remote"], ai_status.COMMAND_TIMEOUT_SECONDS)),
                        ):
                            with mock.patch.object(ai_status, "post_task_review_status_payload",
                                                   side_effect=(lambda payload: (False, "API down"))
                                                   if revocation_fails else accepted):
                                ai_status.reconcile_status_check_outbox(state, refresh_review_gates=False)
                                ai_status.emit_status_checks_for_changed_tasks(before, state, command, [task["id"]])
                            if revocation_fails:
                                queued = [p for p in task["status_check_outbox"]
                                          if ai_status.status_check_target(p) == target]
                                self.assertEqual(len(queued), 1)
                                self.assertEqual(queued[0]["state"], expected)
                            else:
                                self.assertEqual(github[target], expected)
                            state = json.loads(json.dumps(state))
                            ai_status.clear_ai_status_caches()
                            with mock.patch.object(ai_status, "post_task_review_status_payload", side_effect=accepted):
                                ai_status.reconcile_status_check_outbox(state)
                                ai_status.emit_status_checks_for_changed_tasks(
                                    json.loads(json.dumps(state)), state, "sync", [])
                            self.assertEqual(github[target], expected)
                            self.assertTrue(state["tasks"][0]["review_gate_refresh_pending"])
                            with mock.patch.object(ai_status, "resolve_task_sha", return_value=sha), \
                                    mock.patch.object(ai_status, "post_task_review_status_payload", side_effect=accepted):
                                ai_status.emit_status_checks_for_changed_tasks(
                                    json.loads(json.dumps(state)), state, "sync", [])
                        self.assertEqual(github[target], expected)
                        self.assertNotIn("status_check_outbox", state["tasks"][0])
                        self.assertNotIn("review_gate_refresh_pending", state["tasks"][0])
                        self.assertNotIn("approved_head", state["tasks"][0])

    def test_approved_retarget_revokes_previous_target_and_recovers_after_reload(self) -> None:
        for legacy in (False, True):
            for old_revocation_fails in (False, True):
                with self.subTest(legacy=legacy, old_revocation_fails=old_revocation_fails):
                    old_sha, new_sha = "b" * 40, "c" * 40
                    task = {"id": "T-RETARGET-GRANT", "owner": "Claude", "reviewer": "Codex2",
                            "status": "review_approved", "approved_head": old_sha,
                            "branch": "task/old"}
                    state = {"tasks": [task]}
                    github = {}

                    def accepted(payload, github=github):
                        github[ai_status.status_check_target(payload)] = payload["state"]
                        return True, ""

                    def retarget_post(payload, accept=accepted, fails=old_revocation_fails):
                        if payload["sha"] == "b" * 40 and fails:
                            return False, "Old repository temporarily unavailable"
                        return accept(payload)

                    with mock.patch.object(ai_status, "task_repository_slug_safe", return_value="old/repo"):
                        with mock.patch.object(ai_status, "resolve_task_sha", return_value=old_sha), \
                                mock.patch.object(ai_status, "post_task_review_status_payload", side_effect=accepted):
                            ai_status.emit_task_review_status_check(task, "review_approved")
                        if legacy:
                            task.pop("review_gate_target")
                        before = json.loads(json.dumps(state))
                        with (
                            mock.patch.object(ai_status, "current_actor_validated", return_value="Claude"),
                            mock.patch.object(ai_status, "status_runtime_config", return_value={}),
                            mock.patch.object(ai_status, "task_repository_id", return_value="pantheon"),
                            mock.patch.object(ai_status, "repository_local_path", return_value=ai_status.ROOT),
                            mock.patch.object(ai_status, "run_git_command", return_value=new_sha + "\trefs/heads/task/new"),
                            mock.patch.object(ai_status, "append_log"),
                        ):
                            ai_status.command_retarget_branch(state, [task["id"], "task/new", "published replacement"])
                    self.assertEqual(task["status"], "review")
                    self.assertNotIn("approved_head", task)
                    with mock.patch.object(ai_status, "task_repository_slug_safe", return_value="new/repo"), \
                            mock.patch.object(ai_status, "resolve_task_sha", return_value=new_sha), \
                            mock.patch.object(ai_status, "post_task_review_status_payload", side_effect=retarget_post):
                        ai_status.emit_status_checks_for_changed_tasks(before, state, "retarget_branch", [task["id"]])
                    old_target = ("old/repo", old_sha, "task-review-gate")
                    new_target = ("new/repo", new_sha, "task-review-gate")
                    self.assertEqual(github[new_target], "pending")
                    if old_revocation_fails:
                        self.assertEqual(github[old_target], "success")
                        self.assertEqual(ai_status.status_check_target(task["status_check_outbox"][0]), old_target)
                        self.assertEqual(task["status_check_outbox"][0]["state"], "pending")
                    else:
                        self.assertEqual(github[old_target], "pending")
                    state = json.loads(json.dumps(state))
                    with mock.patch.object(ai_status, "task_repository_slug_safe", return_value="new/repo"), \
                            mock.patch.object(ai_status, "resolve_task_sha", return_value=None), \
                            mock.patch.object(ai_status, "post_task_review_status_payload", side_effect=accepted):
                        ai_status.reconcile_status_check_outbox(state)
                        ai_status.emit_status_checks_for_changed_tasks(
                            json.loads(json.dumps(state)), state, "re_review", [task["id"]])
                    self.assertEqual(github[old_target], "pending")
                    self.assertEqual(github[new_target], "pending")
                    self.assertNotIn("status_check_outbox", state["tasks"][0])
                    self.assertNotIn("review_gate_revocations", state["tasks"][0])

    def test_positive_retry_preserves_superseded_confirmed_grant_before_refresh(self) -> None:
        old_sha, new_sha = "b" * 40, "c" * 40
        old = {"repo_slug": "old/repo", "sha": old_sha, "context": "task-review-gate"}
        task = {"id": "T-RETRY-RETARGET", "status": "review_approved", "approved_head": new_sha,
                "review_gate_sha": old_sha, "review_gate_target": old}
        new = {"repo_slug": "new/repo", "sha": new_sha, "context": "task-review-gate",
               "state": "success", "description": "Previously approved; ACK lost"}
        ai_status.enqueue_status_check_outbox(task, new, "Response lost")
        state = {"tasks": [task]}
        github = {ai_status.status_check_target(old): "success"}

        def accepted(payload):
            github[ai_status.status_check_target(payload)] = payload["state"]
            return True, ""

        with mock.patch.object(ai_status, "resolve_task_sha", return_value=new_sha), \
                mock.patch.object(ai_status, "task_repository_slug_safe", return_value="new/repo"), \
                mock.patch.object(ai_status, "post_task_review_status_payload", side_effect=accepted):
            self.assertEqual(ai_status.reconcile_status_check_outbox(state), (1, 0))
        # The ACK save is independently durable before sync emits anything else.
        state = json.loads(json.dumps(state))
        self.assertNotIn("status_check_outbox", state["tasks"][0])
        self.assertEqual(state["tasks"][0]["review_gate_target"]["sha"], new_sha)
        self.assertEqual(state["tasks"][0]["review_gate_revocations"], [old])
        with mock.patch.object(ai_status, "resolve_task_sha", return_value=None), \
                mock.patch.object(ai_status, "task_repository_slug_safe", return_value="new/repo"), \
                mock.patch.object(ai_status, "post_task_review_status_payload", side_effect=accepted):
            ai_status.emit_status_checks_for_changed_tasks(json.loads(json.dumps(state)), state, "sync", [])
        self.assertEqual(github[ai_status.status_check_target(old)], "pending")
        self.assertEqual(github[ai_status.status_check_target(new)], "pending")
        self.assertNotIn("review_gate_revocations", state["tasks"][0])

    def test_acknowledged_positive_retry_retains_target_across_cache_expiry(self) -> None:
        for previous in ("a" * 40, None):
            for command, status, expected in (("reopen", "in_progress", "failure"),
                                              ("re_review", "review", "pending")):
                with self.subTest(previous=previous, command=command):
                    sha = "b" * 40
                    task = {"id": "T-CONFIRMED-ACK", "status": "review", "reviewer": "Codex2",
                            "review_submission": {"remote_sha": sha}}
                    if previous:
                        task["review_gate_sha"] = previous
                    state = {"tasks": [task]}
                    state_ref = {"value": state}
                    github = {}
                    clock = [1000.0]

                    def accepted(payload, github=github):
                        github[ai_status.status_check_target(payload)] = payload["state"]
                        return True, ""

                    def lost_response(payload, accept=accepted):
                        accept(payload)
                        return False, "Response lost after server accepted POST"

                    def delayed_ack(payload, accept=accepted, clock=clock):
                        accept(payload)
                        clock[0] += 6.0
                        return True, ""

                    with (
                        mock.patch.object(ai_status, "status_runtime_config", return_value={}),
                        mock.patch.object(ai_status, "load_state",
                                          side_effect=lambda state_ref=state_ref: state_ref["value"]),
                        mock.patch.object(ai_status, "resolve_task_repository", return_value=mock.Mock(resolved=False)),
                        mock.patch.object(ai_status, "task_repository_slug_safe", return_value="owner/repo"),
                        mock.patch.object(ai_status.time, "time", side_effect=lambda clock=clock: clock[0]),
                    ):
                        with mock.patch.object(ai_status, "resolve_task_sha", return_value=sha):
                            with mock.patch.object(ai_status, "post_task_review_status_payload",
                                                   return_value=(False, "network down")):
                                ai_status.emit_task_review_status_check(task, "review")
                            task.update(status="review_approved", approved_head=sha)
                            with mock.patch.object(ai_status, "post_task_review_status_payload", side_effect=accepted):
                                ai_status.reconcile_status_check_outbox(state, refresh_review_gates=False)
                            with mock.patch.object(ai_status, "post_task_review_status_payload", side_effect=lost_response):
                                ai_status.emit_task_review_status_check(task, "review_approved")
                        target = ("owner/repo", sha, "task-review-gate")
                        self.assertEqual(github[target], "success")
                        state = json.loads(json.dumps(state))
                        state_ref["value"] = state
                        before_sync = json.loads(json.dumps(state))
                        task = state["tasks"][0]
                        ai_status.clear_ai_status_caches()
                        with (
                            mock.patch.object(ai_status.subprocess, "run", side_effect=[
                                mock.Mock(returncode=0, stdout=f"{sha}\trefs/heads/task/{task['id']}\n"),
                                subprocess.TimeoutExpired(["git", "ls-remote"], ai_status.COMMAND_TIMEOUT_SECONDS),
                            ]) as remote,
                            mock.patch.object(ai_status, "post_task_review_status_payload", side_effect=delayed_ack),
                        ):
                            self.assertEqual(ai_status.reconcile_status_check_outbox(state), (2 if previous else 1, 0))
                            ai_status.emit_status_checks_for_changed_tasks(before_sync, state, "sync", [])
                        self.assertEqual(remote.call_count, 2)
                        self.assertEqual(task["review_gate_sha"], sha)
                        self.assertEqual(ai_status.status_check_target(task["review_gate_target"]), target)
                        self.assertNotIn("status_check_outbox", task)
                        self.assertEqual(github[target], "pending")
                        self.assertTrue(task["review_gate_refresh_pending"])
                        state = json.loads(json.dumps(state))
                        state_ref["value"] = state
                        before_reopen = json.loads(json.dumps(state))
                        task = state["tasks"][0]
                        task["status"] = status
                        task.pop("approved_head")
                        ai_status.clear_ai_status_caches()
                        with (
                            mock.patch.object(ai_status.subprocess, "run", side_effect=subprocess.TimeoutExpired(
                                ["git", "ls-remote"], ai_status.COMMAND_TIMEOUT_SECONDS)),
                            mock.patch.object(ai_status, "task_repository_slug_safe", return_value="retargeted/repo"),
                            mock.patch.object(ai_status, "post_task_review_status_payload", side_effect=accepted) as post,
                        ):
                            ai_status.emit_status_checks_for_changed_tasks(before_reopen, state, command, [task["id"]])
                        self.assertEqual(github[target], expected)
                        self.assertEqual(ai_status.status_check_target(post.call_args.args[0]), target)
                        self.assertNotIn("approved_head", task)

    def test_uncertain_success_keeps_original_repository_and_sha_on_refresh(self) -> None:
        for path in ("emit", "outbox_sync"):
            with self.subTest(path=path):
                old_sha, new_sha = "b" * 40, "c" * 40
                task = {"id": "T-RETARGET", "status": "review_approved", "reviewer": "Codex2",
                        "approved_head": new_sha, "review_gate_sha": new_sha,
                        "review_gate_target": {"repo_slug": "current/repo", "sha": new_sha,
                                               "context": "task-review-gate"}}
                old = {"repo_slug": "previous/repo", "sha": old_sha, "context": "task-review-gate",
                       "state": "success", "description": "Previously approved; acknowledgement lost"}
                ai_status.enqueue_status_check_outbox(task, old, "Response lost")
                state = {"tasks": [task]}
                with (
                    mock.patch.object(ai_status, "resolve_task_sha", return_value=new_sha),
                    mock.patch.object(ai_status, "task_repository_slug_safe", return_value="current/repo"),
                    mock.patch.object(ai_status, "post_task_review_status_payload", return_value=(True, "")) as post,
                ):
                    if path == "outbox_sync":
                        self.assertEqual(ai_status.reconcile_status_check_outbox(state), (1, 0))
                        self.assertEqual(task["review_gate_sha"], new_sha)
                        self.assertEqual(task["review_gate_target"]["repo_slug"], "current/repo")
                    ai_status.emit_task_review_status_check(task, "review_approved")
                payloads = [call.args[0] for call in post.call_args_list]
                self.assertEqual(len(payloads), 2)
                self.assertEqual(ai_status.status_check_target(payloads[0]),
                                 ("previous/repo", old_sha, "task-review-gate"))
                self.assertEqual(payloads[0]["state"], "pending")
                self.assertEqual(ai_status.status_check_target(payloads[1]),
                                 ("current/repo", new_sha, "task-review-gate"))
                self.assertEqual(payloads[1]["state"], "success")
                self.assertNotIn("status_check_outbox", task)

    def test_fresh_approval_supersedes_failed_same_head_revocation(self) -> None:
        sha = "a" * 40
        task = {"id": "T-REAPPROVE", "status": "review", "review_gate_sha": sha}
        with (
            mock.patch.object(ai_status, "resolve_task_sha", return_value=None),
            mock.patch.object(ai_status, "task_repository_slug_safe", return_value="owner/repo"),
            mock.patch.object(ai_status, "post_task_review_status_payload", return_value=(False, "API down")),
        ):
            ai_status.emit_task_review_status_check(task, "review")
        task.update(status="review_approved", approved_head=sha)
        with (
            mock.patch.object(ai_status, "resolve_task_sha", return_value=sha),
            mock.patch.object(ai_status, "task_repository_slug_safe", return_value="owner/repo"),
            mock.patch.object(ai_status, "post_task_review_status_payload", return_value=(True, "")) as post,
        ):
            ai_status.emit_task_review_status_check(task, "review_approved")
            self.assertEqual(ai_status.reconcile_status_check_outbox({"tasks": [task]}), (0, 0))
        post.assert_called_once()
        self.assertEqual(post.call_args.args[0]["state"], "success")
        self.assertNotIn("review_gate_refresh_pending", task)
        self.assertNotIn("status_check_outbox", task)

    def test_approved_retarget_acknowledges_new_target_and_revokes_original_target_across_reload_and_timeout(self) -> None:
        sha_b, sha_c = "b" * 40, "c" * 40
        task = {
            "id": "T-RETARGET-ACK",
            "status": "review_approved",
            "reviewer": "Codex2",
            "branch": "task/B",
            "approved_head": sha_b,
            "review_gate_sha": sha_b,
            "review_gate_target": {"repo_slug": "owner/repo", "sha": sha_b, "context": "task-review-gate"},
        }
        state = {"tasks": [task]}
        target_b = ("owner/repo", sha_b, "task-review-gate")
        target_c = ("owner/repo", sha_c, "task-review-gate")
        github = {target_b: "success"}

        def accept(payload: dict[str, Any]) -> tuple[bool, str]:
            github[ai_status.status_check_target(payload)] = payload["state"]
            return True, ""

        # Retarget branch from task/B to task/C: clears approval and sets status to review.
        before = json.loads(json.dumps(state))
        after = json.loads(json.dumps(state))
        after_task = after["tasks"][0]
        after_task["branch"] = "task/C"
        after_task["status"] = "review"
        after_task.pop("approved_head", None)
        after_task.pop("review_gate_sha", None)

        with (
            mock.patch.object(ai_status, "status_runtime_config", return_value={}),
            mock.patch.object(ai_status, "resolve_task_repository", return_value=mock.Mock(resolved=False)),
            mock.patch.object(ai_status, "task_repository_slug_safe", return_value="owner/repo"),
            mock.patch.object(ai_status, "resolve_task_sha", return_value=sha_c),
            mock.patch.object(ai_status, "post_task_review_status_payload", side_effect=accept) as post,
        ):
            ai_status.emit_status_checks_for_changed_tasks(before, after, "retarget_branch", [task["id"], "task/C", "retarget to branch C"])

        self.assertEqual(post.call_count, 2)
        self.assertEqual(github[target_b], "pending")
        self.assertEqual(github[target_c], "pending")
        self.assertEqual(after_task["review_gate_sha"], sha_c)
        self.assertEqual(ai_status.status_check_target(after_task["review_gate_target"]), target_c)
        self.assertNotIn("status_check_outbox", after_task)

        # Reload state from JSON, mutate to in_progress, and experience remote HEAD timeout.
        reloaded_state = json.loads(json.dumps(after))
        before_reopen = json.loads(json.dumps(reloaded_state))
        reloaded_task = reloaded_state["tasks"][0]
        reloaded_task["status"] = "in_progress"

        with (
            mock.patch.object(ai_status, "status_runtime_config", return_value={}),
            mock.patch.object(ai_status, "resolve_task_repository", return_value=mock.Mock(resolved=False)),
            mock.patch.object(ai_status, "task_repository_slug_safe", return_value="owner/repo"),
            mock.patch.object(ai_status, "resolve_task_sha", return_value=None),
            mock.patch.object(ai_status, "post_task_review_status_payload", side_effect=accept) as post_timeout,
        ):
            ai_status.emit_status_checks_for_changed_tasks(before_reopen, reloaded_state, "reopen", [reloaded_task["id"], "reopen"])

        post_timeout.assert_called_once()
        self.assertEqual(github[target_c], "failure")
        self.assertEqual(github[target_b], "pending")

    def test_failed_original_target_revocation_on_retarget_retained_and_recovered_during_sync(self) -> None:
        sha_b, sha_c = "b" * 40, "c" * 40
        task = {
            "id": "T-RETARGET-FAIL-REV",
            "status": "review_approved",
            "reviewer": "Codex2",
            "branch": "task/B",
            "approved_head": sha_b,
            "review_gate_sha": sha_b,
            "review_gate_target": {"repo_slug": "owner/repo", "sha": sha_b, "context": "task-review-gate"},
        }
        state = {"tasks": [task]}
        target_b = ("owner/repo", sha_b, "task-review-gate")
        target_c = ("owner/repo", sha_c, "task-review-gate")
        github = {target_b: "success"}

        def post_with_revocation_failure(payload: dict[str, Any]) -> tuple[bool, str]:
            if payload["sha"] == sha_b:
                return False, "network down revoking B"
            github[ai_status.status_check_target(payload)] = payload["state"]
            return True, ""

        before = json.loads(json.dumps(state))
        after = json.loads(json.dumps(state))
        after_task = after["tasks"][0]
        after_task["branch"] = "task/C"
        after_task["status"] = "review"
        after_task.pop("approved_head", None)
        after_task.pop("review_gate_sha", None)

        with (
            mock.patch.object(ai_status, "status_runtime_config", return_value={}),
            mock.patch.object(ai_status, "resolve_task_repository", return_value=mock.Mock(resolved=False)),
            mock.patch.object(ai_status, "task_repository_slug_safe", return_value="owner/repo"),
            mock.patch.object(ai_status, "resolve_task_sha", return_value=sha_c),
            mock.patch.object(ai_status, "post_task_review_status_payload", side_effect=post_with_revocation_failure),
        ):
            ai_status.emit_status_checks_for_changed_tasks(before, after, "retarget_branch", [task["id"], "task/C", "retarget to C"])

        # Target B failed to revoke, target C was acknowledged.
        self.assertEqual(github[target_b], "success")
        self.assertEqual(github[target_c], "pending")
        self.assertEqual(after_task["review_gate_sha"], sha_c)
        self.assertEqual(ai_status.status_check_target(after_task["review_gate_target"]), target_c)
        self.assertEqual(len(after_task.get("status_check_outbox", [])), 1)
        self.assertEqual(after_task["status_check_outbox"][0]["sha"], sha_b)
        self.assertEqual(after_task["status_check_outbox"][0]["state"], "pending")

        # Reload state from JSON, and reconcile outbox when network is restored.
        reloaded_state = json.loads(json.dumps(after))

        def accept(payload: dict[str, Any]) -> tuple[bool, str]:
            github[ai_status.status_check_target(payload)] = payload["state"]
            return True, ""

        with (
            mock.patch.object(ai_status, "status_runtime_config", return_value={}),
            mock.patch.object(ai_status, "resolve_task_repository", return_value=mock.Mock(resolved=False)),
            mock.patch.object(ai_status, "task_repository_slug_safe", return_value="owner/repo"),
            mock.patch.object(ai_status, "post_task_review_status_payload", side_effect=accept),
        ):
            delivered, retained = ai_status.reconcile_status_check_outbox(reloaded_state)

        self.assertEqual(delivered, 1)
        self.assertEqual(retained, 0)
        self.assertEqual(github[target_b], "pending")
        self.assertNotIn("status_check_outbox", reloaded_state["tasks"][0])

    def test_resolve_task_sha_rejects_ambiguous_or_malformed_remote_refs(self) -> None:
        task_id = "ODP-001"
        cases = (
            "not-a-sha\trefs/heads/task/ODP-001\n",
            (
                f"{'1' * 40}\trefs/heads/task/{task_id}\n"
                f"{'2' * 40}\trefs/heads/task-{task_id}\n"
            ),
        )
        for stdout in cases:
            with self.subTest(stdout=stdout), mock.patch(
                "subprocess.run",
                return_value=mock.Mock(returncode=0, stdout=stdout),
            ):
                ai_status.clear_ai_status_caches()
                with self.assertRaises(RuntimeError):
                    ai_status.resolve_task_sha(task_id)

    def test_resolve_task_sha_uses_bounded_warm_cache_for_ordinary_lookups(self) -> None:
        task_id = "ODP-WARM-CACHE-001"
        sha_initial = "a" * 40

        mock_res = mock.Mock(returncode=0, stdout=f"{sha_initial}\trefs/heads/task/{task_id}\n")
        with mock.patch.dict(os.environ, {"GITHUB_REPOSITORY": "alfloop-dev/odayplus"}, clear=False), \
             mock.patch.object(ai_status, "task_repository_slug_safe", return_value="alfloop-dev/odayplus"), \
             mock.patch("subprocess.run", return_value=mock_res) as mock_run:
            ai_status.clear_ai_status_caches()
            # First ordinary call populates cache
            first_sha = ai_status.resolve_task_sha(task_id)
            self.assertEqual(first_sha, sha_initial)
            self.assertEqual(mock_run.call_count, 1)

            # Second ordinary call reuses warm cache without hitting origin
            second_sha = ai_status.resolve_task_sha(task_id)
            self.assertEqual(second_sha, sha_initial)
            self.assertEqual(mock_run.call_count, 1)

            # Non-governance payload call also reuses warm cache
            payload = ai_status.task_review_status_payload({"id": task_id}, "review_approved")
            self.assertIsNotNone(payload)
            self.assertEqual(payload["sha"], sha_initial)
            self.assertEqual(mock_run.call_count, 1)

            # Force refresh query bypasses warm cache
            refreshed_sha = ai_status.resolve_task_sha(task_id, force_refresh=True)
            self.assertEqual(refreshed_sha, sha_initial)
            self.assertEqual(mock_run.call_count, 2)

    def test_resolve_task_sha_bypasses_warm_cache_on_remote_change_removal_or_failure(self) -> None:
        task_id = "ODP-CACHE-TEST-001"
        sha_initial = "a" * 40
        sha_updated = "b" * 40

        # Step 1: Initial call returns sha_initial and populates cache
        mock_res1 = mock.Mock(returncode=0, stdout=f"{sha_initial}\trefs/heads/task/{task_id}\n")
        with mock.patch("subprocess.run", return_value=mock_res1):
            ai_status.clear_ai_status_caches()
            first_sha = ai_status.resolve_task_sha(task_id)
            self.assertEqual(first_sha, sha_initial)

        # Step 2: Remote branch is updated (force-push to sha_updated). force_refresh=True returns sha_updated, NOT cached sha_initial.
        mock_res2 = mock.Mock(returncode=0, stdout=f"{sha_updated}\trefs/heads/task/{task_id}\n")
        with mock.patch("subprocess.run", return_value=mock_res2):
            second_sha = ai_status.resolve_task_sha(task_id, force_refresh=True)
            self.assertEqual(second_sha, sha_updated)

        # Step 3: Remote branch is removed/deleted. fresh=True fails closed (returns None), NOT cached sha_updated.
        mock_res3 = mock.Mock(returncode=0, stdout="")
        with mock.patch("subprocess.run", return_value=mock_res3):
            third_sha = ai_status.resolve_task_sha(task_id, fresh=True)
            self.assertIsNone(third_sha)

        # Step 4: A transport failure raises instead of reusing a SHA or absence.
        mock_res4 = mock.Mock(returncode=1, stdout="")
        with mock.patch("subprocess.run", return_value=mock_res4):
            with self.assertRaisesRegex(RuntimeError, "unverifiable"):
                ai_status.resolve_task_sha(task_id, force_refresh=True)

    def test_active_branch_governance_refreshes_but_done_uses_delivery_provenance(self) -> None:
        task_id = "ODP-GOV-TEST-001"
        stale_sha = "1" * 40
        remote_sha = "2" * 40

        # 1. Warm cache with stale_sha
        mock_warm = mock.Mock(returncode=0, stdout=f"{stale_sha}\trefs/heads/task/{task_id}\n")
        with mock.patch("subprocess.run", return_value=mock_warm):
            ai_status.clear_ai_status_caches()
            self.assertEqual(ai_status.resolve_task_sha(task_id), stale_sha)

        # 2. Test command_approve when origin changes to remote_sha
        state_approve = {
            "tasks": [{
                "id": task_id,
                "status": "review",
                "owner": "Codex",
                "reviewer": "Claude",
                "review_submission": {"remote_sha": remote_sha, **bound_source(remote_sha, "Codex")},
            }]
        }
        mock_changed = mock.Mock(returncode=0, stdout=f"{remote_sha}\trefs/heads/task/{task_id}\n")
        with mock.patch.dict(os.environ, {"AI_NAME": "Claude"}, clear=False), \
             mock.patch("subprocess.run", return_value=mock_changed), \
             mock.patch.object(ai_status, "task_pr_ci_status", return_value=("OPEN", "success")):
            ai_status.command_approve(state_approve, [task_id, "Approved new head"])
            task = ai_status.get_task(state_approve, task_id)
            self.assertEqual(task["approved_head"], remote_sha)
            self.assertNotEqual(task["approved_head"], stale_sha)

        # A branch update after task_finalize invalidates the submitted review
        # packet. The reviewer must never approve a different remote head.
        state_mismatch = {
            "tasks": [{
                "id": task_id,
                "status": "review",
                "owner": "Codex",
                "reviewer": "Claude",
                "review_submission": {"remote_sha": stale_sha},
            }]
        }
        with mock.patch.dict(os.environ, {"AI_NAME": "Claude"}, clear=False), \
             mock.patch("subprocess.run", return_value=mock_changed):
            with self.assertRaises(SystemExit) as cm:
                ai_status.command_approve(state_mismatch, [task_id, "Must not approve moved head"])
        self.assertIn("does not match current remote task head", str(cm.exception))
        self.assertEqual(ai_status.get_task(state_mismatch, task_id)["status"], "review")

        # 3. Once merged, command_done uses the unique checkout and immutable
        # PR head from delivery provenance, not the now-ephemeral remote ref.
        state_done = {
            "tasks": [{"id": task_id, "status": "review_approved", "approved_head": stale_sha, "owner": "Codex", "reviewer": "Claude"}]
        }
        with mock.patch.dict(os.environ, {"AI_NAME": "Codex"}, clear=False), \
             mock.patch.object(
                 ai_status,
                 "resolve_task_sha",
                 side_effect=AssertionError("done must not query the ephemeral remote ref"),
             ), \
             mock.patch.object(
                 ai_status,
                 "collect_done_delivery_metadata",
                 return_value={
                     "verified_head": remote_sha,
                     "pull_request": {"head_sha": stale_sha, "merge_commit": "3" * 40},
                 },
             ):
            with self.assertRaises(SystemExit) as cm:
                ai_status.command_done(state_done, [task_id, "Done attempt"])
            self.assertIn("differs from reviewer-approved head", str(cm.exception))

        # 4. Test command_restore_approved when origin is removed
        state_restore = {
            "tasks": [{"id": task_id, "status": "in_progress", "last_approved_head": stale_sha, "review_notes_zh": ["note"], "owner": "Codex", "reviewer": "Claude"}],
            "handoffs": [],
            "blockers": []
        }
        with mock.patch("subprocess.run", return_value=mock_warm):
            ai_status.clear_ai_status_caches()
            self.assertEqual(ai_status.resolve_task_sha(task_id), stale_sha)

        mock_removed = mock.Mock(returncode=0, stdout="")
        with mock.patch.dict(os.environ, {"AI_NAME": "Codex"}, clear=False), \
             mock.patch("subprocess.run", return_value=mock_removed):
            with self.assertRaises(SystemExit) as cm:
                ai_status.command_restore_approved(state_restore, [task_id, "Restore attempt"])
            self.assertIn("branch HEAD could not be resolved", str(cm.exception))

        # 5. Test command_restore_approved_head when origin changes
        state_rah = {
            "tasks": [{"id": task_id, "status": "review_approved", "owner": "Codex", "reviewer": "Claude"}]
        }
        with mock.patch("subprocess.run", return_value=mock_warm):
            ai_status.clear_ai_status_caches()
            self.assertEqual(ai_status.resolve_task_sha(task_id), stale_sha)

        with mock.patch.dict(os.environ, {"AI_NAME": "Claude"}, clear=False), \
             mock.patch("subprocess.run", return_value=mock_changed):
            with self.assertRaises(SystemExit) as cm:
                ai_status.command_restore_approved_head(state_rah, [task_id, stale_sha, "Restore head attempt"])
            self.assertIn("does not match the task branch head", str(cm.exception))

    def test_resolve_task_sha_accepts_exact_40_and_64_hex_lengths(self) -> None:
        task_id = "ODP-HEX-001"
        sha_40 = "a" * 40
        sha_64 = "f" * 64

        mock_40 = mock.Mock(returncode=0, stdout=f"{sha_40}\trefs/heads/task/{task_id}\n")
        with mock.patch("subprocess.run", return_value=mock_40) as m_run:
            ai_status.clear_ai_status_caches()
            res = ai_status.resolve_task_sha(task_id)
            self.assertEqual(res, sha_40)
            self.assertTrue(m_run.called)

        mock_64 = mock.Mock(returncode=0, stdout=f"{sha_64}\trefs/heads/task/{task_id}\n")
        with mock.patch("subprocess.run", return_value=mock_64) as m_run:
            ai_status.clear_ai_status_caches()
            res = ai_status.resolve_task_sha(task_id)
            self.assertEqual(res, sha_64)
            self.assertTrue(m_run.called)

        for invalid_len in (39, 41, 63, 65):
            bad_sha = "c" * invalid_len
            mock_bad = mock.Mock(returncode=0, stdout=f"{bad_sha}\trefs/heads/task/{task_id}\n")
            with self.subTest(invalid_len=invalid_len), mock.patch("subprocess.run", return_value=mock_bad) as m_run:
                ai_status.clear_ai_status_caches()
                with self.assertRaisesRegex(RuntimeError, "invalid or unexpected ref"):
                    ai_status.resolve_task_sha(task_id)
                self.assertTrue(m_run.called)

        for nonhex_sha in ("g" * 40, "z" * 64, "G" * 40, "X" * 64, "123456789012345678901234567890123456789g"):
            mock_nonhex = mock.Mock(returncode=0, stdout=f"{nonhex_sha}\trefs/heads/task/{task_id}\n")
            with self.subTest(nonhex_sha=nonhex_sha), mock.patch("subprocess.run", return_value=mock_nonhex) as m_run:
                ai_status.clear_ai_status_caches()
                with self.assertRaisesRegex(RuntimeError, "invalid or unexpected ref"):
                    ai_status.resolve_task_sha(task_id)
                self.assertTrue(m_run.called)

    def test_emit_task_review_status_check_approved(self) -> None:
        task = {"id": "ODP-001", "reviewer": "Codex", "approved_head": "sha123"}
        mock_run = mock.Mock()
        mock_run.returncode = 0

        with mock.patch.object(ai_status, "resolve_task_sha", return_value="sha123"), \
             mock.patch.object(ai_status, "task_repository_slug_safe", return_value="owner/repo"), \
             mock.patch.object(ai_status, "get_repository_slug_safe", return_value="owner/repo"), \
             mock.patch.object(ai_status, "get_gh_executable", return_value="gh"), \
             mock.patch("subprocess.run", return_value=mock_run) as mock_subprocess:
            ai_status.emit_task_review_status_check(task, "review_approved")
            mock_subprocess.assert_called_once_with(
                [
                    "gh", "api",
                    "-X", "POST",
                    "repos/owner/repo/statuses/sha123",
                    "-F", "state=success",
                    "-F", "context=task-review-gate",
                    "-F", "description=Approved by assigned reviewer Codex"
                ],
                capture_output=True,
                text=True,
                check=False,
                cwd=ai_status.ROOT,
            )

    def test_emit_status_checks_for_changed_tasks(self) -> None:
        state_before = {
            "tasks": [{"id": "ODP-001", "status": "review"}]
        }
        state_after = {
            "tasks": [{"id": "ODP-001", "status": "review_approved"}]
        }

        with mock.patch.object(ai_status, "emit_task_review_status_check") as mock_emit:
            ai_status.emit_status_checks_for_changed_tasks(
                state_before, state_after, "approve", ["ODP-001"]
            )
            mock_emit.assert_called_once_with(
                {"id": "ODP-001", "status": "review_approved"},
                "review_approved"
            )


    def test_note_and_assignment_do_not_probe_unchanged_review_heads(self) -> None:
        before = {
            "tasks": [
                {"id": "ODP-001", "status": "in_progress", "owner": "Claude", "review_gate_sha": "a" * 40},
                {"id": "ODP-002", "status": "review_approved", "review_gate_sha": "b" * 40},
            ]
        }
        for command, update in (
            ("note", {"next": "Preserved task work; resume dispatch."}),
            ("assign", {"owner": "Antigravity"}),
        ):
            with self.subTest(command=command):
                after = {"tasks": [dict(task) for task in before["tasks"]]}
                after["tasks"][0].update(update)
                with (
                    mock.patch.object(ai_status, "resolve_task_sha") as resolve,
                    mock.patch.object(ai_status, "emit_task_review_status_check") as emit,
                ):
                    ai_status.emit_status_checks_for_changed_tasks(before, after, command, ["ODP-001"])
                resolve.assert_not_called()
                emit.assert_not_called()

    def test_review_target_emits_at_current_head_without_probing_other_tasks(self) -> None:
        for command in ("submit_review", "set_dependencies"):
            with self.subTest(command=command):
                before = {
                    "tasks": [
                        {"id": "ODP-001", "status": "review", "reviewer": "Codex2", "review_gate_sha": "a" * 40},
                        {"id": "ODP-002", "status": "review_approved", "review_gate_sha": "b" * 40},
                    ]
                }
                after = {"tasks": [dict(task) for task in before["tasks"]]}
                with (
                    mock.patch.object(ai_status, "resolve_task_sha", return_value="c" * 40) as resolve,
                    mock.patch.object(ai_status, "task_repository_slug_safe", return_value="owner/repo"),
                    mock.patch.object(ai_status, "post_task_review_status_payload", return_value=(True, "")) as post,
                ):
                    ai_status.emit_status_checks_for_changed_tasks(before, after, command, ["odp-001"])
                resolve.assert_called_once_with("ODP-001")
                self.assertEqual([(call.args[0]["sha"], call.args[0]["state"])
                                  for call in post.call_args_list],
                                 [("a" * 40, "pending"), ("c" * 40, "pending")])
                self.assertEqual(post.call_args.args[0]["sha"], "c" * 40)
                self.assertEqual(post.call_args.args[0]["state"], "pending")
                self.assertEqual(after["tasks"][0]["review_gate_sha"], "c" * 40)
                self.assertEqual(after["tasks"][1]["review_gate_sha"], "b" * 40)

    def test_real_status_change_still_emits_during_an_ordinary_task_write(self) -> None:
        before = {
            "tasks": [
                {"id": "ODP-001", "status": "in_progress", "review_gate_sha": "a" * 40},
                {"id": "ODP-002", "status": "review", "review_gate_sha": "b" * 40},
            ]
        }
        after = {"tasks": [dict(task) for task in before["tasks"]]}
        after["tasks"][1]["status"] = "in_progress"
        with (
            mock.patch.object(ai_status, "resolve_task_sha", return_value="c" * 40) as resolve,
            mock.patch.object(ai_status, "task_repository_slug_safe", return_value="owner/repo"),
            mock.patch.object(ai_status, "post_task_review_status_payload", return_value=(True, "")) as post,
        ):
            ai_status.emit_status_checks_for_changed_tasks(before, after, "note", ["ODP-001"])
        resolve.assert_called_once_with("ODP-002")
        self.assertEqual([(call.args[0]["sha"], call.args[0]["state"])
                          for call in post.call_args_list],
                         [("b" * 40, "failure"), ("c" * 40, "failure")])
        self.assertEqual(post.call_args.args[0]["state"], "failure")

    def test_retargeted_branch_emits_new_head_gate_without_unrelated_probes(self) -> None:
        for task_status, expected_gate in (("in_progress", "failure"), ("review", "pending")):
            with self.subTest(task_status=task_status):
                before = {
                    "tasks": [
                        {"id": "ODP-001", "status": task_status, "branch": "task/old", "review_gate_sha": "a" * 40},
                        {"id": "ODP-002", "status": "review", "review_gate_sha": "b" * 40},
                    ]
                }
                after = {"tasks": [dict(task) for task in before["tasks"]]}
                after["tasks"][0]["branch"] = "task/new"
                with (
                    mock.patch.object(ai_status, "resolve_task_sha", return_value="c" * 40) as resolve,
                    mock.patch.object(ai_status, "task_repository_slug_safe", return_value="owner/repo"),
                    mock.patch.object(ai_status, "post_task_review_status_payload", return_value=(True, "")) as post,
                ):
                    ai_status.emit_status_checks_for_changed_tasks(before, after, "retarget_branch", ["ODP-001", "task/new", "repair"])
                resolve.assert_called_once_with("ODP-001")
                self.assertEqual([(call.args[0]["sha"], call.args[0]["state"])
                                  for call in post.call_args_list],
                                 [("a" * 40, expected_gate), ("c" * 40, expected_gate)])
                self.assertEqual(post.call_args.args[0]["sha"], "c" * 40)
                self.assertEqual(post.call_args.args[0]["state"], expected_gate)
                self.assertEqual(after["tasks"][0]["review_gate_sha"], "c" * 40)

    def test_assignment_refreshes_only_the_changed_reviewer_gate(self) -> None:
        before = {
            "tasks": [
                {"id": "ODP-001", "status": "review", "reviewer": "Codex", "review_gate_sha": "a" * 40},
                {"id": "ODP-002", "status": "review_approved", "reviewer": "Codex", "review_gate_sha": "b" * 40},
            ]
        }
        after = {"tasks": [dict(task) for task in before["tasks"]]}
        after["tasks"][0]["reviewer"] = "Codex2"
        with (
            mock.patch.object(ai_status, "resolve_task_sha", return_value="a" * 40) as resolve,
            mock.patch.object(ai_status, "task_repository_slug_safe", return_value="owner/repo"),
            mock.patch.object(ai_status, "post_task_review_status_payload", return_value=(True, "")) as post,
        ):
            ai_status.emit_status_checks_for_changed_tasks(before, after, "assign", ["ODP-001", "Claude", "Codex2"])
        resolve.assert_called_once_with("ODP-001")
        post.assert_called_once()
        self.assertEqual(post.call_args.args[0]["state"], "pending")
        self.assertEqual(post.call_args.args[0]["description"], "Pending review by Codex2")

    def test_sync_reconciles_drift_without_a_task_status_change(self) -> None:
        before = {
            "tasks": [
                {"id": "ODP-001", "status": "review", "review_gate_sha": "a" * 40},
                {"id": "ODP-002", "status": "review", "review_gate_sha": "b" * 40},
            ]
        }
        after = {"tasks": [dict(task) for task in before["tasks"]]}
        with (
            mock.patch.object(
                ai_status, "resolve_task_sha", side_effect=lambda task_id: {"ODP-001": "c" * 40, "ODP-002": "b" * 40}[task_id]
            ) as resolve,
            mock.patch.object(ai_status, "task_repository_slug_safe", return_value="owner/repo"),
            mock.patch.object(ai_status, "post_task_review_status_payload", return_value=(True, "")) as post,
        ):
            ai_status.emit_status_checks_for_changed_tasks(before, after, "sync", [])
        self.assertEqual({call.args[0] for call in resolve.call_args_list}, {"ODP-001", "ODP-002"})
        self.assertEqual([(call.args[0]["sha"], call.args[0]["state"])
                          for call in post.call_args_list],
                         [("a" * 40, "pending"), ("c" * 40, "pending")])
        self.assertEqual(post.call_args.args[0]["sha"], "c" * 40)
        self.assertEqual(post.call_args.args[0]["state"], "pending")
        self.assertEqual(after["tasks"][0]["review_gate_sha"], "c" * 40)
        self.assertEqual(after["tasks"][1]["review_gate_sha"], "b" * 40)


    def test_review_approved_same_status_wait_holds_gate_halts_merge_and_recovers(self) -> None:
        sha = "a" * 40
        for mode in ("queued", "armed"):
            with self.subTest(mode=mode):
                task = {
                    "id": "ODP-GATE-HOLD-1",
                    "status": "review_approved",
                    "owner": "Antigravity",
                    "reviewer": "Codex",
                    "approved_head": sha,
                    "pr_number": 1950,
                    "review_gate_sha": sha,
                    "review_gate_state": "success",
                    "review_gate_target": {
                        "repo_slug": "owner/repo",
                        "sha": sha,
                        "context": "task-review-gate",
                    },
                    "merge_route": {"head": sha, "route": mode, "pr_number": 1950, "attempts": 1},
                    "task_event_version": 1,
                    "note_history": [
                        {
                            "event_schema_version": 1,
                            "event_id": "1" * 32,
                            "event_version": 1,
                            "ts": "2026-12-20T00:00:00Z",
                            "agent": "Orchestrator",
                            "type": "note",
                            "task_id": "ODP-GATE-HOLD-1",
                            "message": "Approved",
                        }
                    ],
                }
                before = {"tasks": [copy.deepcopy(task)], "blockers": [], "handoffs": []}
                after = {"tasks": [copy.deepcopy(task)], "blockers": [], "handoffs": []}
                after["tasks"][0]["task_event_version"] = 2
                after["tasks"][0]["note_history"].append(
                    {
                        "event_schema_version": 1,
                        "event_id": "2" * 32,
                        "event_version": 2,
                        "ts": "2026-12-20T00:01:00Z",
                        "agent": "Codex",
                        "type": "note",
                        "task_id": "ODP-GATE-HOLD-1",
                        "message": "Hold merge pending verification",
                    }
                )
                pr_node = {
                    "id": "PR_1950",
                    "state": "OPEN",
                    "merged": False,
                    "isInMergeQueue": mode == "queued",
                    "mergeQueueEntry": {"id": "MQE_1"} if mode == "queued" else None,
                    "autoMergeRequest": {"enabledAt": "2026-12-20T00:00:00Z"} if mode == "armed" else None,
                }
                with (
                    mock.patch.object(ai_status, "resolve_task_sha", return_value=sha),
                    mock.patch.object(ai_status, "task_repository_slug_safe", return_value="owner/repo"),
                    mock.patch.object(ai_status, "post_task_review_status_payload", return_value=(True, "")) as post,
                    mock.patch.object(ai_status, "fetch_pr_scheduled_merge_state", return_value=(pr_node, "")),
                    mock.patch.object(ai_status, "dequeue_pr_from_merge_queue", return_value=(True, "")) as dequeue,
                    mock.patch.object(ai_status, "disable_pr_auto_merge", return_value=(True, "")) as disable,
                    mock.patch.object(ai_status, "append_log"),
                ):
                    ai_status.emit_status_checks_for_changed_tasks(
                        before, after, "note", ["ODP-GATE-HOLD-1", "Hold merge pending verification"]
                    )
                t = after["tasks"][0]
                self.assertEqual(post.call_args.args[0]["state"], "pending")
                self.assertEqual(t["review_gate_state"], "pending")
                self.assertEqual(t["approved_head"], sha)
                self.assertNotIn("merge_route", t)
                if mode == "queued":
                    dequeue.assert_called_once_with("PR_1950")
                    disable.assert_not_called()
                else:
                    disable.assert_called_once_with("PR_1950")
                    dequeue.assert_not_called()

                # Replaying a queued success payload while held MUST downgrade to pending.
                t["status_check_outbox"] = [
                    {
                        "repo_slug": "owner/repo",
                        "sha": sha,
                        "state": "success",
                        "context": "task-review-gate",
                        "description": "Approved by assigned reviewer Codex",
                        "attempt_count": 1,
                    }
                ]
                with (
                    mock.patch.object(ai_status, "resolve_task_sha", return_value=sha),
                    mock.patch.object(ai_status, "task_repository_slug_safe", return_value="owner/repo"),
                    mock.patch.object(ai_status, "post_task_review_status_payload", return_value=(False, "503")) as retry_post,
                ):
                    delivered, retained = ai_status.reconcile_status_check_outbox(after, refresh_review_gates=True)
                self.assertEqual((delivered, retained), (0, 1))
                self.assertEqual(retry_post.call_args.args[0]["state"], "pending")
                self.assertEqual(t["status_check_outbox"][0]["state"], "pending")

                # Clearing the hold via Orchestrator decision re-emits success for exact approved_head.
                before_clear = copy.deepcopy(after)
                after["tasks"][0]["task_event_version"] = 3
                after["tasks"][0]["note_history"].append(
                    {
                        "event_schema_version": 1,
                        "event_id": "3" * 32,
                        "event_version": 3,
                        "ts": "2026-12-20T00:02:00Z",
                        "agent": "Orchestrator",
                        "type": "note",
                        "task_id": "ODP-GATE-HOLD-1",
                        "message": "Decision cleared",
                        "decided_event": {
                            "event_schema_version": 1,
                            "task_id": "ODP-GATE-HOLD-1",
                            "event_id": "2" * 32,
                            "event_version": 2,
                        },
                    }
                )
                with (
                    mock.patch.object(ai_status, "resolve_task_sha", return_value=sha),
                    mock.patch.object(ai_status, "task_repository_slug_safe", return_value="owner/repo"),
                    mock.patch.object(ai_status, "post_task_review_status_payload", return_value=(True, "")) as post_clear,
                ):
                    ai_status.emit_status_checks_for_changed_tasks(
                        before_clear, after, "note", ["ODP-GATE-HOLD-1", "Decision cleared"]
                    )
                self.assertEqual(post_clear.call_args.args[0]["state"], "success")
                self.assertEqual(post_clear.call_args.args[0]["sha"], sha)
                self.assertEqual(after["tasks"][0]["review_gate_state"], "success")

    def test_review_gate_state_not_persisted_outside_review_approved(self) -> None:
        sha = "b" * 40
        review_task = {
            "id": "ODP-GATE-SCOPE-1",
            "status": "review",
            "owner": "Antigravity",
            "reviewer": "Codex",
        }
        with (
            mock.patch.object(ai_status, "resolve_task_sha", return_value=sha),
            mock.patch.object(ai_status, "task_repository_slug_safe", return_value="owner/repo"),
            mock.patch.object(ai_status, "post_task_review_status_payload", return_value=(True, "")) as post,
        ):
            ai_status.emit_task_review_status_check(review_task, "review")
        self.assertEqual(post.call_args.args[0]["state"], "pending")
        self.assertNotIn("review_gate_state", review_task)

        review_task["status_check_outbox"] = [
            {
                "repo_slug": "owner/repo",
                "sha": sha,
                "state": "pending",
                "context": "task-review-gate",
                "description": "Pending review by Codex",
                "attempt_count": 1,
            }
        ]
        state = {"tasks": [review_task], "blockers": [], "handoffs": []}
        with (
            mock.patch.object(ai_status, "resolve_task_sha", return_value=sha),
            mock.patch.object(ai_status, "task_repository_slug_safe", return_value="owner/repo"),
            mock.patch.object(ai_status, "post_task_review_status_payload", return_value=(True, "")),
        ):
            delivered, retained = ai_status.reconcile_status_check_outbox(state, refresh_review_gates=True)
        self.assertEqual((delivered, retained), (1, 0))
        self.assertNotIn("review_gate_state", review_task)

        for prev_gate_state, next_status in (
            ("pending", "review"),
            ("success", "in_progress"),
            ("pending", "in_progress"),
        ):
            with self.subTest(prev_gate_state=prev_gate_state, next_status=next_status):
                task = {
                    "id": "ODP-GATE-SCOPE-2",
                    "status": next_status,
                    "owner": "Antigravity",
                    "reviewer": "Codex",
                    "approved_head": sha,
                    "review_gate_sha": sha,
                    "review_gate_state": prev_gate_state,
                    "review_gate_target": {
                        "repo_slug": "owner/repo",
                        "sha": sha,
                        "context": "task-review-gate",
                    },
                }
                with (
                    mock.patch.object(ai_status, "resolve_task_sha", return_value=sha),
                    mock.patch.object(ai_status, "task_repository_slug_safe", return_value="owner/repo"),
                    mock.patch.object(ai_status, "post_task_review_status_payload", return_value=(True, "")),
                ):
                    ai_status.emit_task_review_status_check(task, next_status)
                self.assertNotIn("review_gate_state", task)

                task["review_gate_state"] = prev_gate_state
                task["status_check_outbox"] = [
                    {
                        "repo_slug": "owner/repo",
                        "sha": sha,
                        "state": "pending" if next_status == "review" else "failure",
                        "context": "task-review-gate",
                        "description": "Gate updated",
                        "attempt_count": 1,
                    }
                ]
                with (
                    mock.patch.object(ai_status, "resolve_task_sha", return_value=sha),
                    mock.patch.object(ai_status, "task_repository_slug_safe", return_value="owner/repo"),
                    mock.patch.object(ai_status, "post_task_review_status_payload", return_value=(True, "")),
                ):
                    ai_status.reconcile_status_check_outbox({"tasks": [task]}, refresh_review_gates=True)
                self.assertNotIn("review_gate_state", task)

    def test_remote_lookup_errors_cannot_be_reused_as_absence(self) -> None:
        task_id = "ODP-ERROR-CACHE-001"
        old_sha, recovered_sha = "a" * 40, "b" * 40
        failures = (
            ("nonzero", mock.Mock(returncode=128, stdout="")),
            ("timeout", subprocess.TimeoutExpired("git ls-remote", 8)),
            ("unavailable", FileNotFoundError("git unavailable")),
            ("ambiguous", mock.Mock(returncode=0, stdout=(
                f"{old_sha}\trefs/heads/task/{task_id}\n"
                f"{recovered_sha}\trefs/heads/task-{task_id}\n"
            ))),
            ("malformed", mock.Mock(returncode=0, stdout=f"invalid\trefs/heads/task/{task_id}\n")),
            ("unexpected", mock.Mock(returncode=0, stdout=f"{old_sha}\trefs/heads/unrelated\n")),
        )
        for label, failure in failures:
            with self.subTest(failure=label):
                ai_status.clear_ai_status_caches()
                with mock.patch("subprocess.run", return_value=mock.Mock(
                    returncode=0, stdout=f"{old_sha}\trefs/heads/task/{task_id}\n",
                )):
                    self.assertEqual(ai_status.resolve_task_sha(task_id), old_sha)
                options = {"side_effect": failure} if isinstance(failure, Exception) else {"return_value": failure}
                with mock.patch("subprocess.run", **options) as remote:
                    with self.assertRaises(RuntimeError):
                        ai_status.resolve_task_sha(task_id, force_refresh=True)
                    with self.assertRaises(RuntimeError):
                        ai_status.resolve_task_sha(task_id)
                    self.assertEqual(remote.call_count, 2)
                with mock.patch("subprocess.run", return_value=mock.Mock(
                    returncode=0, stdout=f"{recovered_sha}\trefs/heads/task/{task_id}\n",
                )) as recovered:
                    self.assertEqual(ai_status.resolve_task_sha(task_id), recovered_sha)
                    self.assertEqual(ai_status.resolve_task_sha(task_id), recovered_sha)
                    recovered.assert_called_once()


    def test_confirmed_remote_absence_retains_bounded_cache(self) -> None:
        ai_status.clear_ai_status_caches()
        with mock.patch("subprocess.run", return_value=mock.Mock(returncode=0, stdout="")) as remote:
            self.assertIsNone(ai_status.resolve_task_sha("ODP-ABSENT-CACHE-001"))
            self.assertIsNone(ai_status.resolve_task_sha("ODP-ABSENT-CACHE-001"))
            remote.assert_called_once()



class ActorReferenceValidationTests(unittest.TestCase):
    """Actor-shaped fields must hold agent names, never prose or task ids.

    Regression cover for the synthetic-agent fabrication path: a worker that
    passed a blocker sentence where an agent name was expected used to mint a
    permanent fleet agent in ai-status.json.
    """

    PROSE = (
        "STOP FOR CODEX2 REVIEW ON EXACT HEAD 6ca4726c (revision 8). Two gates are "
        "open at once and both need Codex2/coordinator action, not more owner work."
    )
    TASK_ID = "ODP-P10-FLEET-CONFLICT-REAUDIT-001"
    # Stands in for the merged Supervisor config: config.json workers plus the
    # config.local.json overlay that declares Codex3 through Codex9.
    CONFIGURED = frozenset(
        {"Claude", "Claude2", "Claude3", "Antigravity3", "Codex", "Codex2", "Codex5", "Codex8"}
    )

    def setUp(self) -> None:
        self.addCleanup(self._restore_roster)
        self._known_before = dict(ai_status.KNOWN_AGENTS)
        self._quarantined_before = set(ai_status.QUARANTINED_AGENTS)
        # Keep every case away from the real merged .orchestrator config.
        patcher = mock.patch.object(
            ai_status, "configured_agent_names", return_value=set(self.CONFIGURED)
        )
        patcher.start()
        self.addCleanup(patcher.stop)

    def _restore_roster(self) -> None:
        ai_status.KNOWN_AGENTS.clear()
        ai_status.KNOWN_AGENTS.update(self._known_before)
        ai_status.QUARANTINED_AGENTS.clear()
        ai_status.QUARANTINED_AGENTS.update(self._quarantined_before)

    def _state(self) -> dict:
        return {
            "agents": [
                {
                    "name": name,
                    "capability_lane": [],
                    "status": "idle",
                    "current_task_ids": [],
                    "branch": "",
                    "next": "",
                    "last_update": None,
                }
                for name in ("Claude", "Codex2")
            ],
            "tasks": [
                {
                    "id": "ODP-ACTOR-REF-001",
                    "title": "Actor reference fixture",
                    "phase": "Fleet Control Plane Integrity",
                    "owner": "Claude",
                    "reviewer": "Codex2",
                    "status": "in_progress",
                    "depends_on": [],
                    "artifacts": [],
                    "acceptance": [],
                    "next": "",
                    "last_update": "2026-07-29T00:00:00Z",
                }
            ],
            "handoffs": [],
            "blockers": [],
            "workload": {},
            "workload_summary": {},
        }

    # -- shape validation ---------------------------------------------------

    def test_valid_named_actors_are_accepted(self) -> None:
        for name in ("Claude", "Claude2", "Antigravity7", "Codex2", "Human/Ops", "CodexCoordinator"):
            self.assertIsNone(ai_status.actor_reference_problem(name), name)

    def test_task_id_is_rejected(self) -> None:
        problem = ai_status.actor_reference_problem(self.TASK_ID)
        self.assertIsNotNone(problem)
        self.assertIn("task id", problem)

    def test_prose_is_rejected(self) -> None:
        problem = ai_status.actor_reference_problem("Remediation task for migration-compat timeout")
        self.assertIsNotNone(problem)
        self.assertIn("prose", problem)

    def test_oversized_string_is_rejected(self) -> None:
        problem = ai_status.actor_reference_problem("x" * 400)
        self.assertIsNotNone(problem)
        self.assertIn("max 40", problem)

    def test_empty_reference_is_rejected(self) -> None:
        self.assertIsNotNone(ai_status.actor_reference_problem(""))
        self.assertIsNotNone(ai_status.actor_reference_problem(None))

    def test_aliases_and_human_ops_semantics_survive_validation(self) -> None:
        for raw, expected in (
            ("agy3", "Antigravity3"),
            ("claude 2", "Claude2"),
            ("human ops", "Human/Ops"),
            ("ops", "Human/Ops"),
        ):
            self.assertEqual(
                expected,
                ai_status.resolve_actor_reference(raw, field="waiting-for"),
                raw,
            )

    def test_unknown_but_well_shaped_actor_is_rejected(self) -> None:
        with self.assertRaises(SystemExit) as ctx:
            ai_status.resolve_actor_reference("Nessie9", field="owner")
        self.assertIn("not a registered agent", str(ctx.exception))

    def test_durable_roster_entry_is_not_an_authority_for_new_input(self) -> None:
        """A name that only exists in agents[] must not legitimise itself.

        agents[] is exactly where a fabricated actor lands, so accepting it as a
        declaration would let one bad record validate the next command.
        """
        state = self._state()
        state["agents"].append({"name": "Nessie9", "capability_lane": [], "status": "idle",
                                "current_task_ids": [], "branch": "", "next": "", "last_update": None})
        with self.assertRaises(SystemExit) as ctx:
            ai_status.resolve_actor_reference("Nessie9", field="owner")
        self.assertIn("agents[] is not a declaration", str(ctx.exception))
        # The record itself stays readable — reading state must never abort.
        ai_status.validate_state(state)
        self.assertIn("Nessie9", [agent["name"] for agent in state["agents"]])

    def test_static_known_agent_without_config_is_rejected(self) -> None:
        """Gemini/Copilot survive in KNOWN_AGENTS but the Supervisor cannot dispatch them."""
        for stale in ("Gemini", "Gemini2", "Copilot"):
            self.assertIn(stale, ai_status.KNOWN_AGENTS, stale)
            with self.assertRaises(SystemExit, msg=stale) as ctx:
                ai_status.resolve_actor_reference(stale, field="owner")
            self.assertIn("not a registered agent", str(ctx.exception))

    def test_non_worker_actors_are_accepted_without_config(self) -> None:
        for actor in ("Human/Ops", "Orchestrator", "CodexCoordinator"):
            self.assertEqual(
                actor, ai_status.resolve_actor_reference(actor, field="waiting-for"), actor
            )

    def test_extra_agents_env_registers_an_actor(self) -> None:
        with self.assertRaises(SystemExit):
            ai_status.resolve_actor_reference("Nessie9", field="owner")
        with mock.patch.dict(os.environ, {"AI_STATUS_EXTRA_AGENTS": "Nessie9"}):
            self.assertEqual(
                "Nessie9", ai_status.resolve_actor_reference("Nessie9", field="owner")
            )

    # -- no durable mutation on rejection -----------------------------------

    def test_blocker_command_rejects_prose_before_mutating_state(self) -> None:
        state = self._state()
        before = json.dumps(state, sort_keys=True)
        with mock.patch.dict(os.environ, {"AI_NAME": "Claude"}):
            with self.assertRaises(SystemExit):
                ai_status.command_blocker(state, ["ODP-ACTOR-REF-001", "message", self.PROSE])
        self.assertEqual(before, json.dumps(state, sort_keys=True))
        self.assertNotIn(self.PROSE, ai_status.KNOWN_AGENTS)

    def test_blocker_command_rejects_task_id_before_mutating_state(self) -> None:
        state = self._state()
        before = json.dumps(state, sort_keys=True)
        with mock.patch.dict(os.environ, {"AI_NAME": "Claude"}):
            with self.assertRaises(SystemExit):
                ai_status.command_blocker(state, ["ODP-ACTOR-REF-001", "message", self.TASK_ID])
        self.assertEqual(before, json.dumps(state, sort_keys=True))
        self.assertNotIn(self.TASK_ID, ai_status.KNOWN_AGENTS)

    def test_assign_rejects_prose_owner(self) -> None:
        state = self._state()
        with self.assertRaises(SystemExit):
            ai_status.command_assign(state, ["ODP-NEW-001", self.PROSE, "Codex2"])
        self.assertEqual(1, len(state["tasks"]))

    # -- corrupt state on disk stays readable, but never grows the roster ---

    def test_existing_prose_reference_does_not_become_a_durable_agent(self) -> None:
        state = self._state()
        state["blockers"].append(
            {
                "task_id": "ODP-ACTOR-REF-001",
                "owner": "Claude",
                "waiting_for": self.PROSE,
                "message": "recorded before validation existed",
                "status": "open",
                "created_at": "2026-07-29T00:00:00Z",
            }
        )
        ai_status.validate_state(state)
        ai_status.recompute_agents(state)
        ai_status.recompute_workload(state)

        roster = [agent["name"] for agent in state["agents"]]
        self.assertNotIn(self.PROSE, roster)
        self.assertNotIn("workload", state)
        self.assertIn("Claude", roster)

    def test_invalid_actor_references_are_reported(self) -> None:
        state = self._state()
        state["tasks"][0]["waiting_for"] = self.TASK_ID
        findings = ai_status.invalid_actor_references(state)
        self.assertEqual(1, len(findings))
        location, value, problem = findings[0]
        self.assertIn("waiting_for", location)
        self.assertEqual(self.TASK_ID, value)
        self.assertIn("task id", problem)

    # -- audited repair path ------------------------------------------------

    def test_retarget_blocker_repairs_reference_and_keeps_original_text(self) -> None:
        state = self._state()
        state["tasks"][0]["status"] = "blocked"
        state["tasks"][0]["waiting_for"] = self.PROSE
        state["blockers"].append(
            {
                "task_id": "ODP-ACTOR-REF-001",
                "owner": "Claude",
                "waiting_for": self.PROSE,
                "message": "rollout gate",
                "status": "open",
                "created_at": "2026-07-29T00:00:00Z",
            }
        )
        with mock.patch.dict(os.environ, {"AI_NAME": "Claude"}), \
                mock.patch.object(ai_status, "append_log") as logged:
            ai_status.command_retarget_blocker(
                state, ["ODP-ACTOR-REF-001", "Codex2", "reviewer owns the gate"]
            )

        blocker = state["blockers"][0]
        self.assertEqual("Codex2", blocker["waiting_for"])
        self.assertEqual(self.PROSE, blocker["original_waiting_for"])
        self.assertIn(self.PROSE, blocker["message"])
        self.assertEqual("Claude", blocker["retargeted_by"])
        self.assertEqual("Codex2", state["tasks"][0]["waiting_for"])
        logged.assert_called_once()

    def test_retarget_blocker_rejects_a_prose_replacement(self) -> None:
        state = self._state()
        state["blockers"].append(
            {
                "task_id": "ODP-ACTOR-REF-001",
                "owner": "Claude",
                "waiting_for": self.PROSE,
                "message": "rollout gate",
                "status": "open",
                "created_at": "2026-07-29T00:00:00Z",
            }
        )
        with mock.patch.dict(os.environ, {"AI_NAME": "Claude"}):
            with self.assertRaises(SystemExit):
                ai_status.command_retarget_blocker(
                    state, ["ODP-ACTOR-REF-001", self.TASK_ID, "bad replacement"]
                )
        self.assertEqual(self.PROSE, state["blockers"][0]["waiting_for"])

    def test_retarget_blocker_leaves_another_owners_valid_blocker_alone(self) -> None:
        state = self._state()
        state["blockers"].append(
            {
                "task_id": "ODP-ACTOR-REF-001",
                "owner": "Codex2",
                "waiting_for": "Antigravity3",
                "message": "valid blocker owned by someone else",
                "status": "open",
                "created_at": "2026-07-29T00:00:00Z",
            }
        )
        with mock.patch.dict(os.environ, {"AI_NAME": "Claude"}), \
                mock.patch.object(ai_status, "append_log"):
            ai_status.command_retarget_blocker(
                state, ["ODP-ACTOR-REF-001", "Claude2", "attempted reassignment"]
            )
        self.assertEqual("Antigravity3", state["blockers"][0]["waiting_for"])

    # -- audited cleanup ----------------------------------------------------

    def _roster_state_for_prune(self) -> dict:
        state = self._state()
        for name in (self.TASK_ID, "Codex77", "Nessie9"):
            state["agents"].append(
                {
                    "name": name,
                    "capability_lane": [],
                    "status": "idle",
                    "current_task_ids": [],
                    "branch": "",
                    "next": "",
                    "last_update": None,
                }
            )
        state["handoffs"].append(
            {
                "task_id": "ODP-ACTOR-REF-001",
                "from": "Nessie9",
                "to": "Claude",
                "message": "still referenced",
                "status": "done",
                "created_at": "2026-07-29T00:00:00Z",
            }
        )
        return state

    def test_prune_is_dry_run_by_default(self) -> None:
        state = self._roster_state_for_prune()
        before = [agent["name"] for agent in state["agents"]]
        with mock.patch.dict(os.environ, {"AI_NAME": "Claude"}), \
                mock.patch("sys.stdout", new_callable=io.StringIO):
            ai_status.command_prune_agents(state, [])
        self.assertEqual(before, [agent["name"] for agent in state["agents"]])

    def test_prune_removes_only_unreferenced_synthetic_entries(self) -> None:
        state = self._roster_state_for_prune()
        with mock.patch.dict(os.environ, {"AI_NAME": "Claude"}), \
                mock.patch.object(ai_status, "append_log") as logged, \
                mock.patch("sys.stdout", new_callable=io.StringIO):
            ai_status.command_prune_agents(state, ["--apply", "cleanup"])

        roster = [agent["name"] for agent in state["agents"]]
        # Removed: the task-id entry and the undeclared, unreferenced Codex77.
        self.assertNotIn(self.TASK_ID, roster)
        self.assertNotIn("Codex77", roster)
        # Kept: configured agents and the undeclared-but-referenced Nessie9.
        self.assertIn("Claude", roster)
        self.assertIn("Codex2", roster)
        self.assertIn("Nessie9", roster)
        self.assertEqual(2, logged.call_count)

    def test_prune_never_removes_a_configured_agent_that_is_idle(self) -> None:
        state = self._state()
        state["agents"].append(
            {
                "name": "Codex5",
                "capability_lane": [],
                "status": "idle",
                "current_task_ids": [],
                "branch": "",
                "next": "",
                "last_update": None,
            }
        )
        report = {entry["name"]: entry for entry in ai_status.synthetic_roster_entries(state)}
        self.assertTrue(report["Codex5"]["keep"])
        self.assertIn("config.local.json", report["Codex5"]["reason"])

    def test_prune_does_not_advertise_static_lanes_as_removable(self) -> None:
        """Gemini/Copilot are not registered actors, but pruning them is a no-op.

        `recompute_agents()` recreates a roster row for every static
        `KNOWN_AGENTS` lane, so reporting them as removable would churn the
        roster on every sync and misreport the result.
        """
        state = self._state()
        state["agents"].append(
            {
                "name": "Gemini2",
                "capability_lane": [],
                "status": "idle",
                "current_task_ids": [],
                "branch": "",
                "next": "",
                "last_update": None,
            }
        )
        report = {entry["name"]: entry for entry in ai_status.synthetic_roster_entries(state)}
        self.assertTrue(report["Gemini2"]["keep"])
        self.assertIn("no-op", report["Gemini2"]["reason"])
        # Being kept in the roster is not the same as being a usable actor.
        with self.assertRaises(SystemExit):
            ai_status.resolve_actor_reference("Gemini2", field="owner")

    def test_prune_keeps_an_undeclared_agent_that_is_carrying_work(self) -> None:
        """Cleanup is for dead synthetic entries, never for a busy actor."""
        state = self._state()
        state["agents"].append(
            {
                "name": "Nessie9",
                "capability_lane": [],
                "status": "working",
                "current_task_ids": ["ODP-ACTOR-REF-001"],
                "branch": "",
                "next": "",
                "last_update": None,
            }
        )
        report = {entry["name"]: entry for entry in ai_status.synthetic_roster_entries(state)}
        self.assertTrue(report["Nessie9"]["keep"])
        self.assertIn("live workload", report["Nessie9"]["reason"])

    def test_prune_never_removes_a_config_declared_agent(self) -> None:
        state = self._state()
        state["agents"].append(
            {
                "name": "Claude3",
                "capability_lane": [],
                "status": "idle",
                "current_task_ids": [],
                "branch": "",
                "next": "",
                "last_update": None,
            }
        )
        with mock.patch.object(ai_status, "configured_agent_names", return_value={"Claude3"}):
            report = {entry["name"]: entry for entry in ai_status.synthetic_roster_entries(state)}
        self.assertTrue(report["Claude3"]["keep"])
        self.assertIn("config.json", report["Claude3"]["reason"])


class MergedConfigActorAuthorityTests(unittest.TestCase):
    """Actor authority must be the config the Supervisor actually dispatches from.

    `common.load_config()` deep-merges `.orchestrator/config.json` with the
    gitignored `.orchestrator/config.local.json`. On this fleet the overlay is
    the *only* place Codex3-Codex9 are declared, so reading the tracked half
    alone would classify six live workers as synthetic.
    """

    BASE_AGENTS = {
        "claude": {"display_name": "Claude", "provider": "claude"},
        "codex2": {"display_name": "Codex2", "provider": "codex"},
    }
    OVERLAY_AGENTS = {
        f"codex{index}": {"display_name": f"Codex{index}", "provider": "codex"}
        for index in range(3, 10)
    }

    def setUp(self) -> None:
        ai_status._MERGED_CONFIG_CACHE.clear()
        self.addCleanup(ai_status._MERGED_CONFIG_CACHE.clear)
        self._known_before = dict(ai_status.KNOWN_AGENTS)
        self.addCleanup(self._restore_roster)

    def _restore_roster(self) -> None:
        ai_status.KNOWN_AGENTS.clear()
        ai_status.KNOWN_AGENTS.update(self._known_before)

    def _write_config(self, directory: Path, payload: dict, name: str = "config.json") -> Path:
        directory.mkdir(parents=True, exist_ok=True)
        path = directory / name
        path.write_text(json.dumps(payload), encoding="utf-8")
        return path

    def test_local_overlay_workers_are_declared_and_match_common_deep_merge(self) -> None:
        import common

        with tempfile.TemporaryDirectory(prefix="ai-status-merged-config-") as temp_dir:
            orchestrator_dir = Path(temp_dir) / ".orchestrator"
            config_file = self._write_config(orchestrator_dir, {"agents": self.BASE_AGENTS})
            self._write_config(
                orchestrator_dir, {"agents": self.OVERLAY_AGENTS}, name="config.local.json"
            )
            missing_status_overlay = Path(temp_dir) / "status" / ".orchestrator" / "config.local.json"

            with (
                no_explicit_config_environment(),
                mock.patch.object(ai_status, "CONFIG_FILE", config_file),
                mock.patch.object(
                    ai_status, "STATUS_ROOT_CONFIG_LOCAL_FILE", missing_status_overlay
                ),
            ):
                merged = ai_status.merged_orchestrator_config()
                names = ai_status.configured_agent_names()
                accepted = [
                    ai_status.resolve_actor_reference(name, field="owner")
                    for name in ("Codex5", "Codex6", "Codex8", "Codex9")
                ]
                # Case-folding must land on the declared spelling, not a new name.
                folded = ai_status.canonical_agent_name("codex5")

        expected = common.deep_merge({"agents": self.BASE_AGENTS}, {"agents": self.OVERLAY_AGENTS})
        self.assertEqual(expected, merged)
        self.assertEqual({"Claude", "Codex2"} | {f"Codex{i}" for i in range(3, 10)}, names)
        self.assertEqual(["Codex5", "Codex6", "Codex8", "Codex9"], accepted)
        self.assertEqual("Codex5", folded)

    SCOPED_TASK_ID = "ODP-SCOPED-TARGET"
    UNSCOPED_TASK_ID = "ODP-SCOPED-UNRELATED"

    def _scoped_policy_runtime(self, directory: Path, **target_rule: object) -> Path:
        """A real runtime config whose only rules name one task and one actor per role."""
        return self._write_config(
            directory,
            {
                "providers": {
                    "claude": {"delivery_mode": "claude_cli"},
                    "codex": {"delivery_mode": "codex"},
                },
                "agents": {
                    "claude": {"display_name": "Claude", "provider": "claude", "account_pool": "claude_main"},
                    "claude2": {"display_name": "Claude2", "provider": "claude", "account_pool": "claude_main"},
                    "codex": {"display_name": "Codex", "provider": "codex", "account_pool": "codex_bjoe"},
                    "codex2": {"display_name": "Codex2", "provider": "codex", "account_pool": "codex_lupin"},
                },
                "ready_dispatcher": {
                    "role_provider_policy": {
                        "enabled": True,
                        "rules": [
                            {
                                "roles": ["owner"],
                                "task_ids": [self.SCOPED_TASK_ID],
                                "agent_ids": ["claude"],
                                "providers": ["claude"],
                                **target_rule,
                            },
                            {
                                "roles": ["reviewer"],
                                "task_ids": [self.SCOPED_TASK_ID],
                                "agent_ids": ["codex"],
                                "providers": ["codex"],
                            },
                        ],
                        "unclassified_owned_work": "allow",
                    }
                },
            },
            name="supervisor-runtime.json",
        )

    def _assign_with_real_loader(
        self,
        runtime: Path,
        state: dict,
        args: list[str],
        *,
        metadata: dict | None = None,
    ) -> mock.MagicMock:
        env = {"ORCH_CONFIG_PATH": "", "PANTHEON_CONFIG_PATH": str(runtime), "AI_NAME": "Claude"}
        env["TASK_METADATA_JSON"] = json.dumps(metadata or {})
        with (
            mock.patch.dict(ai_status.os.environ, env, clear=False),
            mock.patch.object(ai_status, "append_log") as append_log,
        ):
            ai_status._MERGED_CONFIG_CACHE.clear()
            ai_status.command_assign(state, args)
        return append_log

    def _assert_assign_refused_untouched(
        self, runtime: Path, state: dict, args: list[str], fragment: str, *, metadata: dict | None = None
    ) -> None:
        before = json.loads(json.dumps(state))
        roster_before = set(ai_status.KNOWN_AGENTS)
        env = {"ORCH_CONFIG_PATH": "", "PANTHEON_CONFIG_PATH": str(runtime), "AI_NAME": "Claude"}
        env["TASK_METADATA_JSON"] = json.dumps(metadata or {})
        with (
            mock.patch.dict(ai_status.os.environ, env, clear=False),
            mock.patch.object(ai_status, "append_log") as append_log,
        ):
            ai_status._MERGED_CONFIG_CACHE.clear()
            with self.assertRaises(SystemExit) as refused:
                ai_status.command_assign(state, args)
        self.assertIn(fragment, str(refused.exception))
        self.assertEqual(before, state)
        self.assertEqual(roster_before, set(ai_status.KNOWN_AGENTS))
        append_log.assert_not_called()

    @staticmethod
    def _empty_board() -> dict:
        return {"agents": [], "tasks": [], "blockers": [], "handoffs": []}

    def test_scoped_assignment_is_refused_by_the_normal_loader_before_any_mutation(self) -> None:
        with tempfile.TemporaryDirectory(prefix="ai-status-scoped-assign-") as temp_dir:
            runtime = self._scoped_policy_runtime(Path(temp_dir))

            self._assert_assign_refused_untouched(
                runtime,
                self._empty_board(),
                [self.SCOPED_TASK_ID, "Claude2", "Codex"],
                "owner Claude2",
            )

            accepted = self._empty_board()
            logged = self._assign_with_real_loader(runtime, accepted, [self.SCOPED_TASK_ID, "Claude", "Codex"])
            self.assertEqual([self.SCOPED_TASK_ID], [task["id"] for task in accepted["tasks"]])
            self.assertEqual("Claude", accepted["tasks"][0]["owner"])
            logged.assert_called()

            # The same actor is not refused anywhere else: nothing here is a
            # fleet-wide Claude-only rule.
            unrelated = self._empty_board()
            self._assign_with_real_loader(runtime, unrelated, [self.UNSCOPED_TASK_ID, "Claude2", "Codex"])
            self.assertEqual("Claude2", unrelated["tasks"][0]["owner"])

            # Reassigning a stored record is judged by that record's real id.
            stored = {**self._empty_board(), "tasks": [json.loads(json.dumps(accepted["tasks"][0]))]}
            self._assert_assign_refused_untouched(
                runtime, stored, [self.SCOPED_TASK_ID, "Claude2", "Codex"], "owner Claude2"
            )

    def test_metadata_cannot_rename_the_task_a_scoped_rule_is_asked_about(self) -> None:
        with tempfile.TemporaryDirectory(prefix="ai-status-scoped-assign-id-") as temp_dir:
            runtime = self._scoped_policy_runtime(Path(temp_dir))

            # The argument names the target; the metadata tries to name another.
            self._assert_assign_refused_untouched(
                runtime,
                self._empty_board(),
                [self.SCOPED_TASK_ID, "Claude2", "Codex"],
                "TASK_METADATA_JSON",
                metadata={"id": self.UNSCOPED_TASK_ID},
            )
            # The argument names another; the record would be written as the target.
            self._assert_assign_refused_untouched(
                runtime,
                self._empty_board(),
                [self.UNSCOPED_TASK_ID, "Claude2", "Codex"],
                "TASK_METADATA_JSON",
                metadata={"id": self.SCOPED_TASK_ID},
            )
            # An existing record cannot be renamed out of the rule either.
            stored = {
                **self._empty_board(),
                "tasks": [
                    {
                        "id": self.SCOPED_TASK_ID,
                        "status": "todo",
                        "priority": "P2",
                        "owner": "Claude",
                        "reviewer": "Codex",
                    }
                ],
            }
            self._assert_assign_refused_untouched(
                runtime,
                stored,
                [self.SCOPED_TASK_ID, "Claude2", "Codex"],
                "TASK_METADATA_JSON",
                metadata={"id": self.UNSCOPED_TASK_ID},
            )
            for value in (None, 7, ""):
                with self.subTest(value=value):
                    self._assert_assign_refused_untouched(
                        runtime,
                        self._empty_board(),
                        [self.SCOPED_TASK_ID, "Claude", "Codex"],
                        "TASK_METADATA_JSON",
                        metadata={"id": value},
                    )

            # Restating the real id changes nothing and is still judged.
            same = self._empty_board()
            self._assign_with_real_loader(
                runtime, same, [self.SCOPED_TASK_ID, "Claude", "Codex"], metadata={"id": self.SCOPED_TASK_ID}
            )
            self.assertEqual([self.SCOPED_TASK_ID], [task["id"] for task in same["tasks"]])
            self._assert_assign_refused_untouched(
                runtime,
                self._empty_board(),
                [self.SCOPED_TASK_ID, "Claude2", "Codex"],
                "owner Claude2",
                metadata={"id": self.SCOPED_TASK_ID},
            )

    def _stored_board(self, owner: str, reviewer: str, **fields: object) -> dict:
        task = {
            "id": self.SCOPED_TASK_ID,
            "status": "todo",
            "priority": "P2",
            "owner": owner,
            "reviewer": reviewer,
            **fields,
        }
        return {**self._empty_board(), "tasks": [task]}

    def _frozen_board(self, owner: str, reviewer: str) -> dict:
        return self._stored_board(owner, reviewer, status="review_approved", approved_head="a" * 40)

    def test_metadata_cannot_replace_the_actors_the_rule_judged(self) -> None:
        with tempfile.TemporaryDirectory(prefix="ai-status-scoped-assign-actors-") as temp_dir:
            runtime = self._scoped_policy_runtime(Path(temp_dir))
            boards = {
                "new": self._empty_board,
                "existing": lambda: self._stored_board("Claude", "Codex"),
                "frozen": lambda: self._frozen_board("Claude", "Codex"),
            }
            for label, board in boards.items():
                for metadata in (
                    {"owner": "Claude2"},
                    {"reviewer": "Codex2"},
                    {"owner": "Claude2", "reviewer": "Codex2"},
                    # A second spelling of the checked actor is not what was checked.
                    {"owner": "claude"},
                    {"owner": None},
                    {"reviewer": ""},
                    {"reviewer": 7},
                ):
                    with self.subTest(board=label, metadata=metadata):
                        self._assert_assign_refused_untouched(
                            runtime,
                            board(),
                            [self.SCOPED_TASK_ID, "Claude", "Codex"],
                            "TASK_METADATA_JSON",
                            metadata=metadata,
                        )

            # Restating the argument writes exactly what was judged.
            restated = self._stored_board("Claude", "Codex")
            self._assign_with_real_loader(
                runtime,
                restated,
                [self.SCOPED_TASK_ID, "Claude", "Codex"],
                metadata={"owner": "Claude", "reviewer": "Codex"},
            )
            self.assertEqual(
                ("Claude", "Codex"), (restated["tasks"][0]["owner"], restated["tasks"][0]["reviewer"])
            )
            # A restated actor the rule does not list is still refused by the rule.
            self._assert_assign_refused_untouched(
                runtime,
                self._empty_board(),
                [self.SCOPED_TASK_ID, "Claude2", "Codex"],
                "owner Claude2",
                metadata={"owner": "Claude2"},
            )

    def test_metadata_cannot_install_a_new_actor_beside_recorded_frozen_history(self) -> None:
        with tempfile.TemporaryDirectory(prefix="ai-status-scoped-assign-frozen-") as temp_dir:
            runtime = self._scoped_policy_runtime(Path(temp_dir))

            # Neither recorded actor is listed: they are history, not a new grant.
            recorded = self._frozen_board("Claude2", "Codex2")
            self._assign_with_real_loader(runtime, recorded, [self.SCOPED_TASK_ID, "Claude2", "Codex2"])
            restated = self._frozen_board("Claude2", "Codex2")
            self._assign_with_real_loader(
                runtime,
                restated,
                [self.SCOPED_TASK_ID, "Claude2", "Codex2"],
                metadata={"owner": "Claude2", "reviewer": "Codex2"},
            )
            for board in (recorded, restated):
                task = board["tasks"][0]
                self.assertEqual(("Claude2", "Codex2"), (task["owner"], task["reviewer"]))
                self.assertEqual(("review_approved", "a" * 40), (task["status"], task["approved_head"]))

            # Unchanged arguments must not lend that exemption to whoever metadata names.
            for metadata in ({"owner": "Claude"}, {"reviewer": "Codex"}, {"owner": "Codex"}):
                with self.subTest(metadata=metadata):
                    self._assert_assign_refused_untouched(
                        runtime,
                        self._frozen_board("Claude2", "Codex2"),
                        [self.SCOPED_TASK_ID, "Claude2", "Codex2"],
                        "TASK_METADATA_JSON",
                        metadata=metadata,
                    )

            # A real new grant is judged as one on the frozen record.
            self._assert_assign_refused_untouched(
                runtime,
                self._frozen_board("Antigravity", "Codex"),
                [self.SCOPED_TASK_ID, "Claude2", "Codex"],
                "owner Claude2",
            )

    def test_metadata_cannot_replace_a_pair_the_independence_check_judged(self) -> None:
        with tempfile.TemporaryDirectory(prefix="ai-status-scoped-assign-pool-") as temp_dir:
            runtime = self._scoped_policy_runtime(Path(temp_dir))
            # No rule reaches this task, so nothing but the pair check could refuse.
            for metadata in ({"reviewer": "Claude2"}, {"reviewer": "Claude"}, {"owner": "Codex"}):
                with self.subTest(metadata=metadata):
                    self._assert_assign_refused_untouched(
                        runtime,
                        self._empty_board(),
                        [self.UNSCOPED_TASK_ID, "Claude", "Codex"],
                        "TASK_METADATA_JSON",
                        metadata=metadata,
                    )

    def test_metadata_cannot_claim_or_lift_the_freeze_the_exemption_reads(self) -> None:
        with tempfile.TemporaryDirectory(prefix="ai-status-scoped-assign-route-") as temp_dir:
            runtime = self._scoped_policy_runtime(Path(temp_dir))
            route = {"head": "a" * 40, "route": "queued"}

            # Not frozen, so this recorded actor answers to the rule...
            self._assert_assign_refused_untouched(
                runtime,
                self._stored_board("Claude2", "Codex"),
                [self.SCOPED_TASK_ID, "Claude2", "Codex"],
                "owner Claude2",
            )
            # ...and an assignment cannot make it frozen by saying so.
            self._assert_assign_refused_untouched(
                runtime,
                self._stored_board("Claude2", "Codex"),
                [self.SCOPED_TASK_ID, "Claude2", "Codex"],
                "may not set review provenance",
                metadata={"merge_route": route},
            )
            # Nor can it drop the route a merging record's freeze rests on.
            self._assert_assign_refused_untouched(
                runtime,
                self._stored_board("Claude2", "Codex", merge_route=route),
                [self.SCOPED_TASK_ID, "Claude2", "Codex"],
                "may not set review provenance",
                metadata={"merge_route": None},
            )
            # The recorded route still preserves its recorded actor.
            merging = self._stored_board("Claude2", "Codex", merge_route=route)
            self._assign_with_real_loader(runtime, merging, [self.SCOPED_TASK_ID, "Claude2", "Codex"])
            self.assertEqual(route, merging["tasks"][0]["merge_route"])

    def test_an_unregistered_scoped_actor_fails_closed_through_the_real_assignment(self) -> None:
        with tempfile.TemporaryDirectory(prefix="ai-status-scoped-assign-unknown-") as temp_dir:
            runtime = self._scoped_policy_runtime(Path(temp_dir), agent_ids=["claude9"])
            for task_id in (self.SCOPED_TASK_ID, self.UNSCOPED_TASK_ID):
                self._assert_assign_refused_untouched(
                    runtime, self._empty_board(), [task_id, "Claude", "Codex"], "claude9"
                )

    def test_without_the_overlay_the_same_workers_are_not_declared(self) -> None:
        """Proves the overlay — not a static table — is what admits Codex3-Codex9."""
        with tempfile.TemporaryDirectory(prefix="ai-status-base-only-") as temp_dir:
            orchestrator_dir = Path(temp_dir) / ".orchestrator"
            config_file = self._write_config(orchestrator_dir, {"agents": self.BASE_AGENTS})
            missing_status_overlay = Path(temp_dir) / "status" / ".orchestrator" / "config.local.json"

            with (
                no_explicit_config_environment(),
                mock.patch.object(ai_status, "CONFIG_FILE", config_file),
                mock.patch.object(
                    ai_status, "STATUS_ROOT_CONFIG_LOCAL_FILE", missing_status_overlay
                ),
            ):
                self.assertEqual({"Claude", "Codex2"}, ai_status.configured_agent_names())
                with self.assertRaises(SystemExit):
                    ai_status.resolve_actor_reference("Codex5", field="owner")

    def test_status_root_overlay_covers_worker_worktrees(self) -> None:
        """A worktree only checks out the tracked half of the config.

        Workers run `ai_status.py` from a worktree while writing to the live
        status root, so the live overlay has to be merged from there too or the
        same command would reject Codex5 in a worktree and accept it at home.
        """
        with tempfile.TemporaryDirectory(prefix="ai-status-worktree-config-") as temp_dir:
            worktree_dir = Path(temp_dir) / "worktree" / ".orchestrator"
            config_file = self._write_config(worktree_dir, {"agents": self.BASE_AGENTS})
            live_dir = Path(temp_dir) / "live" / ".orchestrator"
            status_overlay = self._write_config(
                live_dir, {"agents": self.OVERLAY_AGENTS}, name="config.local.json"
            )

            with (
                no_explicit_config_environment(),
                mock.patch.object(ai_status, "CONFIG_FILE", config_file),
                mock.patch.object(ai_status, "STATUS_ROOT_CONFIG_LOCAL_FILE", status_overlay),
            ):
                self.assertIn("Codex7", ai_status.configured_agent_names())
                self.assertEqual(
                    "Codex7", ai_status.resolve_actor_reference("Codex7", field="owner")
                )

    def test_live_path_delegates_to_common_load_config(self) -> None:
        """Actor authority always uses Supervisor's canonical loader."""
        import common

        self.assertEqual(ai_status.STATUS_ROOT / ".orchestrator" / "config.json", ai_status.CONFIG_FILE)
        with no_explicit_config_environment(), mock.patch.object(
            common, "load_config", return_value={"agents": {"nessie": {"display_name": "Nessie9"}}}
        ) as load_config:
            ai_status._MERGED_CONFIG_CACHE.clear()
            names = ai_status.configured_agent_names()
        load_config.assert_called_once_with(ai_status.CONFIG_FILE, overlay_paths=())
        self.assertIn("Nessie9", names)

    def test_runtime_config_env_is_resolved_after_module_import(self) -> None:
        with tempfile.TemporaryDirectory(prefix="ai-status-runtime-config-") as temp_dir:
            runtime = self._write_config(
                Path(temp_dir),
                {"agents": {"late": {"display_name": "LateWorker", "provider": "codex"}}},
                name="supervisor-runtime.json",
            )
            with mock.patch.dict(
                ai_status.os.environ,
                {"ORCH_CONFIG_PATH": "", "PANTHEON_CONFIG_PATH": str(runtime)},
                clear=False,
            ):
                names = ai_status.configured_agent_names()

        self.assertEqual(names, {"LateWorker"})

    def test_explicit_runtime_config_ignores_status_root_overlay(self) -> None:
        with tempfile.TemporaryDirectory(prefix="ai-status-runtime-config-overlay-") as temp_dir:
            root = Path(temp_dir)
            runtime = self._write_config(
                root,
                {"agents": {"runtime": {"display_name": "RuntimeWorker", "provider": "codex"}}},
                name="supervisor-runtime.json",
            )
            status_overlay = self._write_config(
                root / "status" / ".orchestrator",
                {
                    "agents": {
                        "shadow": {"display_name": "ShadowWorker", "provider": "codex"}
                    },
                    "ready_dispatcher": {
                        "max_tasks_per_agent_by_agent": {"codex": 9},
                        "target_workload": 9,
                    },
                },
                name="config.local.json",
            )
            with (
                mock.patch.dict(
                    ai_status.os.environ,
                    {"ORCH_CONFIG_PATH": "", "PANTHEON_CONFIG_PATH": str(runtime)},
                    clear=False,
                ),
                mock.patch.object(
                    ai_status,
                    "STATUS_ROOT_CONFIG_LOCAL_FILE",
                    status_overlay,
                ),
            ):
                ai_status._MERGED_CONFIG_CACHE.clear()
                names = ai_status.configured_agent_names()

        self.assertEqual(names, {"RuntimeWorker"})

    def test_codex3_is_its_own_worker_not_an_alias_of_codex(self) -> None:
        """The retired `codex3 -> Codex` alias would silently reassign a real worker."""
        self.assertNotIn("codex3", ai_status.AGENT_ALIASES)
        with mock.patch.object(
            ai_status, "configured_agent_names", return_value={"Codex", "Codex3"}
        ):
            self.assertEqual("Codex3", ai_status.canonical_agent_name("codex3"))
            self.assertEqual(
                "Codex3", ai_status.resolve_actor_reference("Codex3", field="owner")
            )

    def test_dispatch_slots_are_excluded_from_configured_agents_and_rejected_on_assignment(self) -> None:
        """Physical dispatch slots are capacity resources, not actors, and fail fast with actionable guidance."""
        config_payload = {
            "agents": {
                "antigravity": {
                    "display_name": "Antigravity",
                    "provider": "antigravity",
                    "account_pool": "antigravity_main",
                },
                "antigravity_slot_1": {
                    "display_name": "antigravity_slot_1",
                    "provider": "antigravity",
                    "account_pool": "antigravity_main",
                    "dispatch_slot_for": "antigravity",
                    "slot_id": "antigravity_slot_1",
                },
                "claude_slot_1": {
                    "display_name": "claude_slot_1",
                    "provider": "claude",
                    "account_pool": "claude_main",
                    "dispatch_slot_for_pool": "claude_main",
                    "slot_id": "claude_slot_1",
                },
                "codex": {
                    "display_name": "Codex",
                    "provider": "codex",
                    "account_pool": "codex_main",
                },
            }
        }
        with tempfile.TemporaryDirectory(prefix="ai-status-slot-test-") as temp_dir:
            orchestrator_dir = Path(temp_dir) / ".orchestrator"
            config_file = self._write_config(orchestrator_dir, config_payload)
            missing_status_overlay = Path(temp_dir) / "status" / ".orchestrator" / "config.local.json"

            with (
                no_explicit_config_environment(),
                mock.patch.object(ai_status, "CONFIG_FILE", config_file),
                mock.patch.object(ai_status, "STATUS_ROOT_CONFIG_LOCAL_FILE", missing_status_overlay),
            ):
                ai_status._MERGED_CONFIG_CACHE.clear()
                configured = ai_status.configured_agent_names()
                self.assertIn("Antigravity", configured)
                self.assertIn("Codex", configured)
                self.assertNotIn("antigravity_slot_1", configured)
                self.assertNotIn("claude_slot_1", configured)

                # Test resolve_actor_reference with dispatch_slot_for
                with self.assertRaises(SystemExit) as ctx:
                    ai_status.resolve_actor_reference("antigravity_slot_1", field="owner")
                err = str(ctx.exception)
                self.assertIn("Invalid owner: 'antigravity_slot_1' is a dispatch slot capacity resource, not an assignable actor", err)
                self.assertIn("Specify logical worker 'antigravity' instead.", err)

                # Test resolve_actor_reference with dispatch_slot_for_pool
                with self.assertRaises(SystemExit) as ctx:
                    ai_status.resolve_actor_reference("claude_slot_1", field="reviewer")
                err = str(ctx.exception)
                self.assertIn("Invalid reviewer: 'claude_slot_1' is a dispatch slot capacity resource, not an assignable actor", err)
                self.assertIn("Specify a logical worker from account pool 'claude_main' instead.", err)

                # Test assign command rejects dispatch slot before state mutation
                state = {
                    "agents": [],
                    "tasks": [],
                    "blockers": [],
                    "handoffs": [],
                }
                with mock.patch.dict(os.environ, {"AI_NAME": "Codex"}):
                    with self.assertRaises(SystemExit) as ctx:
                        ai_status.command_assign(state, ["ODP-SLOT-TEST-001", "antigravity_slot_1", "Codex"])
                    self.assertIn("dispatch slot capacity resource", str(ctx.exception))
                    self.assertEqual(len(state["tasks"]), 0)
                ai_status._MERGED_CONFIG_CACHE.clear()

    def test_dispatch_slot_sharing_display_name_with_logical_worker_does_not_block_logical_worker(self) -> None:
        """A slot sharing display_name with a logical worker does not collide or block assigning the worker."""
        config_payload = {
            "agents": {
                "antigravity": {
                    "display_name": "Antigravity",
                    "account_pool": "antigravity_main",
                },
                "ag_slot_1": {
                    "display_name": "Antigravity",
                    "account_pool": "antigravity_main",
                    "dispatch_slot_for_pool": "antigravity_main",
                },
                "codex": {
                    "display_name": "Codex",
                    "account_pool": "codex_main",
                },
            }
        }
        with tempfile.TemporaryDirectory(prefix="ai-status-slot-collision-") as temp_dir:
            orchestrator_dir = Path(temp_dir) / ".orchestrator"
            config_file = self._write_config(orchestrator_dir, config_payload)
            missing_status_overlay = Path(temp_dir) / "status" / ".orchestrator" / "config.local.json"

            with (
                no_explicit_config_environment(),
                mock.patch.object(ai_status, "CONFIG_FILE", config_file),
                mock.patch.object(ai_status, "STATUS_ROOT_CONFIG_LOCAL_FILE", missing_status_overlay),
            ):
                ai_status._MERGED_CONFIG_CACHE.clear()
                configured = ai_status.configured_agent_names()
                self.assertIn("Antigravity", configured)
                self.assertNotIn("ag_slot_1", configured)

                # Logical worker Antigravity resolves successfully
                resolved = ai_status.resolve_actor_reference("Antigravity", field="owner")
                self.assertEqual(resolved, "Antigravity")

                # The slot itself is rejected with actionable error
                with self.assertRaises(SystemExit) as ctx:
                    ai_status.resolve_actor_reference("ag_slot_1", field="owner")
                err = str(ctx.exception)
                self.assertIn("Invalid owner: 'ag_slot_1' is a dispatch slot capacity resource, not an assignable actor", err)
                self.assertIn("Specify a logical worker from account pool 'antigravity_main' instead.", err)

                # CLI assign with logical worker succeeds
                state = {
                    "agents": [],
                    "tasks": [],
                    "blockers": [],
                    "handoffs": [],
                }
                with mock.patch.dict(os.environ, {"AI_NAME": "Codex"}):
                    ai_status.command_assign(state, ["ODP-SLOT-TEST-002", "Antigravity", "Codex"])
                    self.assertEqual(len(state["tasks"]), 1)
                    self.assertEqual(state["tasks"][0]["owner"], "Antigravity")
                    self.assertEqual(state["tasks"][0]["reviewer"], "Codex")

                ai_status._MERGED_CONFIG_CACHE.clear()

    def test_source_aliases_in_the_normal_config_are_not_actors(self) -> None:
        """Real loader, real roster: a source label names history, never a caller or role."""
        labels = ["Codex foreground", "Codex-foreground"]
        payload = {
            "agents": {
                "claude": {"display_name": "Claude", "provider": "claude", "account_pool": "claude_main"},
                "codex": {
                    "display_name": "Codex",
                    "provider": "codex",
                    "account_pool": "codex_bjoe",
                    "source_aliases": labels,
                },
                "codex2": {"display_name": "Codex2", "provider": "codex", "account_pool": "codex_lupin"},
            }
        }
        with tempfile.TemporaryDirectory(prefix="ai-status-source-alias-") as temp_dir:
            runtime = self._write_config(Path(temp_dir), payload, name="supervisor-runtime.json")
            with mock.patch.dict(
                ai_status.os.environ,
                {"ORCH_CONFIG_PATH": "", "PANTHEON_CONFIG_PATH": str(runtime), "AI_STATUS_EXTRA_AGENTS": ""},
                clear=False,
            ):
                ai_status._MERGED_CONFIG_CACHE.clear()
                self.assertEqual(ai_status.merged_orchestrator_config()["agents"]["codex"]["source_aliases"], labels)
                self.assertEqual({"Claude", "Codex", "Codex2"}, ai_status.configured_agent_names())
                registered = ai_status.registered_agent_names()
                self.assertEqual(ai_status.AGENT_ALIASES.get("codex foreground"), None)
                self.assertEqual(ai_status.AGENT_ALIASES.get("codex-foreground"), None)

                for label in labels:
                    self.assertNotIn(label, registered)
                    self.assertEqual(label, ai_status.canonical_agent_name(label))
                    for field in ("owner", "reviewer", "AI_NAME"):
                        with self.subTest(label=label, field=field), self.assertRaises(SystemExit):
                            ai_status.resolve_actor_reference(label, field=field)
                    for args, ai_name in (
                        (["ODP-ALIAS-001", label, "Codex2"], "Claude"),
                        (["ODP-ALIAS-001", "Claude", label], "Claude"),
                        (["ODP-ALIAS-001", "Claude", "Codex2"], label),
                    ):
                        state = {"agents": [], "tasks": [], "blockers": [], "handoffs": []}
                        roster_before = set(ai_status.KNOWN_AGENTS)
                        with (
                            self.subTest(label=label, args=args, ai_name=ai_name),
                            mock.patch.dict(os.environ, {"AI_NAME": ai_name}),
                            mock.patch.object(ai_status, "append_log") as append_log,
                        ):
                            with self.assertRaises(SystemExit):
                                ai_status.command_assign(state, args)
                            self.assertEqual(state, {"agents": [], "tasks": [], "blockers": [], "handoffs": []})
                            self.assertEqual(roster_before, set(ai_status.KNOWN_AGENTS))
                            append_log.assert_not_called()
                    with mock.patch.dict(os.environ, {"AI_NAME": label}), self.assertRaises(SystemExit):
                        ai_status.current_actor_validated()

                # The canonical actors of the same catalog still work.
                state = {"agents": [], "tasks": [], "blockers": [], "handoffs": []}
                with mock.patch.dict(os.environ, {"AI_NAME": "Codex"}):
                    self.assertEqual("Codex", ai_status.current_actor_validated())
                    ai_status.command_assign(state, ["ODP-ALIAS-002", "Claude", "Codex"])
                self.assertEqual(state["tasks"][0]["owner"], "Claude")
                self.assertEqual(state["tasks"][0]["reviewer"], "Codex")
                ai_status._MERGED_CONFIG_CACHE.clear()


class ActorCommandMutationGuardTests(unittest.TestCase):
    """Every mutating actor command must fail *before* it touches durable state."""

    PROSE = (
        "STOP FOR CODEX2 REVIEW ON EXACT HEAD 6ca4726c (revision 8). Two gates are "
        "open at once and both need Codex2/coordinator action, not more owner work."
    )
    TASK_ID = "ODP-ACTOR-REF-001"
    #: The real roster reader, for the case that must not run on the mocked one.
    CONFIGURED_AGENT_NAMES = staticmethod(ai_status.configured_agent_names)

    def test_execution_lease_allows_helper_without_changing_canonical_owner(self) -> None:
        task = {
            "id": self.TASK_ID,
            "owner": "Claude",
            "reviewer": "Codex2",
            "helper_execution_lease": {
                "claimed_by": "Antigravity",
                "lease_expires_at": "2099-01-01T00:00:00Z",
            },
        }

        self.assertTrue(ai_status.task_actor_may_execute(task, "Antigravity"))
        self.assertTrue(ai_status.task_actor_may_execute(task, "Claude"))
        self.assertFalse(ai_status.task_actor_may_execute(task, "Codex2"))
        self.assertEqual(ai_status.expected_task_actor(task), "Antigravity")
        self.assertEqual(task["owner"], "Claude")

    def test_expired_execution_lease_does_not_authorize_helper(self) -> None:
        task = {
            "id": self.TASK_ID,
            "owner": "Claude",
            "reviewer": "Codex2",
            "helper_execution_lease": {
                "claimed_by": "Antigravity",
                "lease_expires_at": "2000-01-01T00:00:00Z",
            },
        }

        self.assertFalse(ai_status.task_actor_may_execute(task, "Antigravity"))

    def setUp(self) -> None:
        self._known_before = dict(ai_status.KNOWN_AGENTS)
        self._quarantined_before = set(ai_status.QUARANTINED_AGENTS)
        self.addCleanup(self._restore_roster)
        patcher = mock.patch.object(
            ai_status, "configured_agent_names", return_value={"Claude", "Codex2"}
        )
        patcher.start()
        self.addCleanup(patcher.stop)
        # A real durable write would be a test failure, not a fixture.
        log_patcher = mock.patch.object(ai_status, "append_log")
        self.append_log = log_patcher.start()
        self.addCleanup(log_patcher.stop)

    def _restore_roster(self) -> None:
        ai_status.KNOWN_AGENTS.clear()
        ai_status.KNOWN_AGENTS.update(self._known_before)
        ai_status.QUARANTINED_AGENTS.clear()
        ai_status.QUARANTINED_AGENTS.update(self._quarantined_before)

    def _state(self) -> dict:
        return {
            "agents": [
                {
                    "name": name,
                    "capability_lane": [],
                    "status": "idle",
                    "current_task_ids": [],
                    "branch": "",
                    "next": "",
                    "last_update": None,
                }
                for name in ("Claude", "Codex2")
            ],
            "tasks": [
                {
                    "id": self.TASK_ID,
                    "title": "Actor reference fixture",
                    "phase": "Fleet Control Plane Integrity",
                    "owner": "Claude",
                    "reviewer": "Codex2",
                    "status": "in_progress",
                    "depends_on": [],
                    "artifacts": [],
                    "acceptance": [],
                    "next": "",
                    "last_update": "2026-07-29T00:00:00Z",
                }
            ],
            "handoffs": [],
            "blockers": [
                {
                    "task_id": self.TASK_ID,
                    "owner": "Claude",
                    "waiting_for": self.PROSE,
                    "message": "recorded before validation existed",
                    "status": "open",
                    "created_at": "2026-07-29T00:00:00Z",
                }
            ],
            "workload": {},
            "workload_summary": {},
        }

    def _assert_rejected_without_mutation(self, command, args, env) -> None:
        state = self._state()
        before = json.dumps(state, sort_keys=True)
        roster_before = set(ai_status.KNOWN_AGENTS)
        with mock.patch.dict(os.environ, env, clear=False):
            with mock.patch("sys.stdout", new_callable=io.StringIO):
                with self.assertRaises(SystemExit):
                    command(state, args)
        self.assertEqual(before, json.dumps(state, sort_keys=True))
        self.assertEqual(roster_before, set(ai_status.KNOWN_AGENTS))
        self.append_log.assert_not_called()

    def test_bad_actor_argument_is_rejected_by_every_mutating_command(self) -> None:
        cases = {
            "assign owner": (
                ai_status.command_assign,
                ["ODP-NEW-001", self.PROSE, "Codex2"],
                {"AI_NAME": "Claude"},
            ),
            "assign reviewer": (
                ai_status.command_assign,
                ["ODP-NEW-001", "Claude", "ODP-P10-FLEET-CONFLICT-REAUDIT-001"],
                {"AI_NAME": "Claude"},
            ),
            "handoff target": (
                ai_status.command_handoff,
                [self.TASK_ID, self.PROSE, "please review"],
                {"AI_NAME": "Claude"},
            ),
            "blocker waiting-for": (
                ai_status.command_blocker,
                [self.TASK_ID, "blocked on the gate", self.PROSE],
                {"AI_NAME": "Claude"},
            ),
            "retarget_blocker target": (
                ai_status.command_retarget_blocker,
                [self.TASK_ID, self.PROSE, "repair"],
                {"AI_NAME": "Claude"},
            ),
        }
        for label, (command, args, env) in cases.items():
            with self.subTest(command=label):
                self._assert_rejected_without_mutation(command, args, env)

    def test_unregistered_actor_argument_is_rejected_by_every_mutating_command(self) -> None:
        cases = {
            "assign owner": (
                ai_status.command_assign,
                ["ODP-NEW-001", "Nessie9", "Codex2"],
                {"AI_NAME": "Claude"},
            ),
            "handoff target": (
                ai_status.command_handoff,
                [self.TASK_ID, "Nessie9", "please review"],
                {"AI_NAME": "Claude"},
            ),
            "blocker waiting-for": (
                ai_status.command_blocker,
                [self.TASK_ID, "blocked on the gate", "Nessie9"],
                {"AI_NAME": "Claude"},
            ),
            "retarget_blocker target": (
                ai_status.command_retarget_blocker,
                [self.TASK_ID, "Nessie9", "repair"],
                {"AI_NAME": "Claude"},
            ),
        }
        for label, (command, args, env) in cases.items():
            with self.subTest(command=label):
                self._assert_rejected_without_mutation(command, args, env)

    # Every mutating command that records an actor, with arguments that are
    # valid enough to get past its usage check — so the only thing that can
    # reject the call is the AI_NAME gate itself.
    AI_NAME_CASES = {
        "assign": ["ODP-NEW-001", "Claude", "Codex2"],
        "start": [TASK_ID, "starting"],
        "progress": [TASK_ID, "still going"],
        "note": [TASK_ID, "a note"],
        "reopen": [TASK_ID, "reopening"],
        "re_review": [TASK_ID, "re-reviewing"],
        "re-review": [TASK_ID, "re-reviewing"],
        "submit_review": [TASK_ID, "123", "submit for review"],
        "set_dependencies": [TASK_ID, "-", "clear dependencies"],
        "handoff": [TASK_ID, "Codex2", "please review"],
        "blocker": [TASK_ID, "blocked", "Codex2"],
        "retarget_blocker": [TASK_ID, "Codex2", "repair"],
        "prune_agents": ["--apply", "cleanup"],
        "restore_approved": [TASK_ID, "restoring"],
        "restore_approved_head": [TASK_ID, "1111111122222222333333334444444455555555", "attesting"],
        "retarget_branch": [TASK_ID, "task/OTHER", "old branch was deleted"],
        "done": [TASK_ID, "finished"],
        "done_tooling": [TASK_ID, "1305", "1" * 40, "finished tooling"],
        "supersede": [TASK_ID, "superseded"],
        "approve": [TASK_ID, "approved"],
        "pre_review": [TASK_ID, "a" * 40, "inspected"],
        "approve_continuation": [TASK_ID, "operator approved review-churn continuation", "2099-01-01T00:00:00Z", "nonce-test"],
        "archive_migrate": [],
        "archive_recovery_apply": [
            "--batch",
            "/nonexistent/recovery-batch.json",
            "--maintenance-hold",
            "ORCH-ARCHIVE-HISTORY-RECOVERY-001",
        ],
        "archive_recovery_invalidate": [
            "ODP-MERGE-QUEUE-DISPOSITION-AUDIT-001",
            "--coordination-task",
            "ORCH-ARCHIVE-HISTORY-EXECUTE-003",
            "--reason",
            "invalidating reconstructed recovery completion",
            "--evidence-ref",
            "docs/evidence/control_plane_remediation_blocker.json",
        ],
        "wave open": ["open", "W-2026-07-29"],
        "wave close": ["close"],
    }

    def test_ai_name_case_table_covers_every_actor_bearing_command(self) -> None:
        """The table below is the contract; this keeps it from silently rotting.

        A new mutating command must either appear here or be declared actorless
        on purpose. Without this check the table stays green while the surface
        it claims to cover grows past it — which is exactly how the eleven
        unvalidated call sites survived the first pass.
        """
        covered = {label.split()[0] for label in self.AI_NAME_CASES}
        expected = set(ai_status.MUTATING_COMMANDS) - ai_status.ACTORLESS_MUTATING_COMMANDS
        self.assertEqual(expected, covered)
        self.assertEqual({"sync"}, set(ai_status.ACTORLESS_MUTATING_COMMANDS))

    def test_bad_ai_name_is_rejected_by_every_mutating_command(self) -> None:
        """Malformed prose and a well-shaped but unregistered name both fail closed.

        `Nessie9` matters as much as the prose case: it passes every shape check
        and would have been invented as a roster entry by the old tolerant path.
        """
        for label, args in self.AI_NAME_CASES.items():
            command = ai_status.MUTATING_COMMANDS[label.split()[0]]
            for bad_name in (self.PROSE, "Nessie9"):
                with self.subTest(command=label, ai_name=bad_name[:24]):
                    self._assert_rejected_without_mutation(command, args, {"AI_NAME": bad_name})

    def test_a_declared_source_alias_is_refused_by_every_mutating_command(self) -> None:
        """The tracked config plus the aliases, read by the real loader and roster.

        The table above runs against a mocked roster, which could not show that
        source-only data stays out of it.
        """
        payload = json.loads(_TEST_CONFIG.read_text(encoding="utf-8"))
        labels = ["Codex foreground", "Codex-foreground"]
        payload["agents"]["codex"]["source_aliases"] = labels
        with (
            tempfile.TemporaryDirectory(prefix="ai-status-source-alias-guard-") as temp_dir,
            mock.patch.object(ai_status, "configured_agent_names", self.CONFIGURED_AGENT_NAMES),
        ):
            runtime = Path(temp_dir) / "supervisor-runtime.json"
            runtime.write_text(json.dumps(payload), encoding="utf-8")
            with mock.patch.dict(
                os.environ,
                {"ORCH_CONFIG_PATH": "", "PANTHEON_CONFIG_PATH": str(runtime), "AI_STATUS_EXTRA_AGENTS": ""},
                clear=False,
            ):
                ai_status._MERGED_CONFIG_CACHE.clear()
                self.addCleanup(ai_status._MERGED_CONFIG_CACHE.clear)
                self.assertEqual(ai_status.merged_orchestrator_config()["agents"]["codex"]["source_aliases"], labels)
                self.assertIn("Codex", ai_status.configured_agent_names())
                for label in labels:
                    for name, args in self.AI_NAME_CASES.items():
                        with self.subTest(command=name, ai_name=label):
                            self._assert_rejected_without_mutation(
                                ai_status.MUTATING_COMMANDS[name.split()[0]], args, {"AI_NAME": label}
                            )
                    for name, command, args in (
                        ("assign owner", ai_status.command_assign, ["ODP-NEW-001", label, "Codex2"]),
                        ("assign reviewer", ai_status.command_assign, ["ODP-NEW-001", "Claude", label]),
                        ("handoff target", ai_status.command_handoff, [self.TASK_ID, label, "please review"]),
                        ("blocker waiting-for", ai_status.command_blocker, [self.TASK_ID, "blocked", label]),
                        ("retarget target", ai_status.command_retarget_blocker, [self.TASK_ID, label, "repair"]),
                    ):
                        with self.subTest(command=name, actor=label):
                            self._assert_rejected_without_mutation(command, args, {"AI_NAME": "Claude"})

    def test_no_unvalidated_actor_read_remains(self) -> None:
        """The unvalidated `current_actor()` helper must stay deleted.

        Codex2 found the eleven gaps by scanning for this call; encoding the
        scan means the next one is caught by CI instead of by a reviewer.
        """
        tree = ast.parse(Path(ai_status.__file__).read_text(encoding="utf-8"))
        offenders = [
            f"line {node.lineno}"
            for node in ast.walk(tree)
            if isinstance(node, ast.Name) and node.id == "current_actor"
        ]
        self.assertEqual([], offenders)
        self.assertFalse(hasattr(ai_status, "current_actor"))


class HumanContinuationApprovalTests(unittest.TestCase):
    def _task(self, **updates: Any) -> dict[str, Any]:
        task: dict[str, Any] = {
            "id": "ODP-CONTINUATION-001",
            "title": "Review churn recovery",
            "owner": "Codex2",
            "reviewer": "Claude2",
            "status": "blocked",
            "waiting_for": "Human/Ops",
            "review_reopen_count": 6,
            "review_churn_escalated_at_count": 6,
            "review_churn_escalated_at": "2026-08-30T18:00:00Z",
            "next": "Escalated to Human/Ops after repeated review churn.",
        }
        task.update(updates)
        return task

    def _state(self, task: dict[str, Any] | None = None) -> dict[str, Any]:
        return {
            "tasks": [task or self._task()],
            "agents": [],
            "handoffs": [],
            "blockers": [],
        }

    def test_human_ops_issues_scoped_expiring_nonce_bound_approval(self) -> None:
        state = self._state()
        with (
            mock.patch.dict(os.environ, {"AI_NAME": "Human/Ops"}, clear=False),
            mock.patch.object(ai_status, "append_log") as append_log,
            mock.patch("sys.stdout", new_callable=io.StringIO),
        ):
            ai_status.command_approve_continuation(
                state,
                [
                    "ODP-CONTINUATION-001",
                    "Reviewed the churn evidence and authorize one implementation continuation.",
                    "2099-01-01T00:00:00Z",
                    "nonce-continuation-1",
                ],
            )

        approval = state["tasks"][0]["human_continuation_approval"]
        self.assertEqual(approval["status"], "issued")
        self.assertEqual(approval["task_id"], "ODP-CONTINUATION-001")
        self.assertEqual(approval["task_scope"], "ODP-CONTINUATION-001")
        self.assertEqual(approval["scope"], {"task_id": "ODP-CONTINUATION-001"})
        self.assertEqual(approval["issued_by"], "Human/Ops")
        self.assertEqual(approval["nonce"], "nonce-continuation-1")
        self.assertEqual(
            state["human_continuation_approval_nonce_registry"]["nonce-continuation-1"]["approval_id"],
            approval["approval_id"],
        )
        self.assertEqual(append_log.call_args.args[0]["type"], "human_continuation_approval_issued")

    def test_non_human_cannot_issue_and_hard_gate_is_not_eligible(self) -> None:
        state = self._state()
        before = json.dumps(state, sort_keys=True)
        with mock.patch.dict(os.environ, {"AI_NAME": "Codex2"}, clear=False):
            with self.assertRaisesRegex(SystemExit, "Only Human/Ops"):
                ai_status.command_approve_continuation(
                    state,
                    ["ODP-CONTINUATION-001", "reason", "2099-01-01T00:00:00Z"],
                )
        self.assertEqual(before, json.dumps(state, sort_keys=True))

        deployment_task = self._task(deployment_gate=True)
        self.assertIn("independent", ai_status.continuation_approval_gate_error(deployment_task) or "")
        for gate_field in (
            "production_gate",
            "credentials_gate",
            "external_data_gate",
            "human_gate",
        ):
            gated = self._task(**{gate_field: True})
            self.assertIn("independent", ai_status.continuation_approval_gate_error(gated) or "")
        human_gate_task = self._task(task_class="human_gate")
        self.assertIn("human", ai_status.continuation_approval_gate_error(human_gate_task) or "")
        deploy_blocker_state = self._state(self._task())
        deploy_blocker_state["blockers"] = [
            {
                "task_id": "ODP-CONTINUATION-001",
                "owner": "Claude",
                "waiting_for": "Human/Ops",
                "kind": "deployment",
                "message": "Independent deployment gate",
                "status": "open",
            }
        ]
        self.assertIn(
            "Human/Ops blockers",
            ai_status.continuation_approval_gate_error(
                deploy_blocker_state["tasks"][0], state=deploy_blocker_state
            )
            or "",
        )
        no_alt_task = self._task(
            review_churn_escalated_at=None,
            review_churn_escalated_at_count=0,
            review_reopen_count=4,
            review_churn_reassigned_at_count=4,
            review_churn_previous_owner="Claude",
            review_churn_last_reassigned_at="2026-12-20T04:05:00Z",
            owner="Claude",
            next="No production deployment is required. Fix the regression before review.",
        )
        self.assertIsNone(ai_status.continuation_approval_gate_error(no_alt_task))

    def test_production_deployment_title_does_not_block_review_churn_approval(self) -> None:
        task = self._task(
            title="Production deployment continuation",
            summary="Deployment recovery for the production lane",
            summary_zh="production deployment 修復",
            blocker="Review churn only after repeated reviewer reopenings.",
        )
        state = self._state(task)
        with (
            mock.patch.dict(os.environ, {"AI_NAME": "Human/Ops"}, clear=False),
            mock.patch.object(ai_status, "append_log"),
            mock.patch("sys.stdout", new_callable=io.StringIO),
        ):
            ai_status.command_approve_continuation(
                state,
                [
                    "ODP-CONTINUATION-001",
                    "Authorize one continuation for the review-churn epoch.",
                    "2099-01-01T00:00:00Z",
                    "nonce-production-topic-only",
                ],
            )

        self.assertEqual(state["tasks"][0]["human_continuation_approval"]["status"], "issued")

    def test_expired_and_reused_nonce_are_rejected_before_mutation(self) -> None:
        state = self._state()
        with mock.patch.dict(os.environ, {"AI_NAME": "Human/Ops"}, clear=False):
            with self.assertRaisesRegex(SystemExit, "future"):
                ai_status.command_approve_continuation(
                    state,
                    ["ODP-CONTINUATION-001", "too late", "2020-01-01T00:00:00Z", "nonce-expired"],
                )
            ai_status.command_approve_continuation(
                state,
                ["ODP-CONTINUATION-001", "one use", "2099-01-01T00:00:00Z", "nonce-once"],
            )
        approval = state["tasks"][0].pop("human_continuation_approval")
        approval["status"] = "consumed"
        state["tasks"][0]["human_continuation_approval_history"] = [approval]
        with mock.patch.dict(os.environ, {"AI_NAME": "Human/Ops"}, clear=False):
            with self.assertRaisesRegex(SystemExit, "already been used"):
                ai_status.command_approve_continuation(
                    state,
                    ["ODP-CONTINUATION-001", "replay", "2099-01-01T00:00:00Z", "nonce-once"],
                )

    def _segment(self, text: str, kind: str = "current", **extra: Any) -> dict[str, Any]:
        return dict(text=text, kind=kind, reason="Explicit scope adjudication in test only",
                    evidence_ref="fixture://independent-readback", **extra)

    def _adjudicate(self, task: dict[str, Any], fields: dict[str, Any]) -> None:
        payload = {"context_sha256": ai_status.blocker_authority_digest(task),
                   "expires_at": "2099-01-01T00:00:00Z", "fields": fields}
        with (mock.patch.dict(os.environ, {"AI_NAME": "Human/Ops"}, clear=False),
              mock.patch.object(ai_status, "append_log") as log):
            ai_status.command_note(self._state(task), [task["id"], "Test-only adjudication",
                                   "--blocker-provenance=" + json.dumps(payload)])
        self.assertEqual(log.call_args.args[0]["provenance"], task["blocker_provenance"])

    def _issue(self, task: dict[str, Any]) -> dict[str, Any]:
        with (mock.patch.dict(os.environ, {"AI_NAME": "Human/Ops"}, clear=False),
              mock.patch.object(ai_status, "append_log"),
              mock.patch("sys.stdout", new_callable=io.StringIO)):
            ai_status.command_approve_continuation(self._state(task),
                [task["id"], "One source-only continuation, not runtime authority",
                 "2099-01-01T00:00:00Z", "nonce-provenance-test"])
        return task["human_continuation_approval"]

    def test_exact_canonical_fixture_requires_explicit_provenance_not_prose_consent(self) -> None:
        path = Path(__file__).resolve().parents[1] / (
            "docs/evidence/execution-control/ODP-ORCH-CONTINUATION-BLOCKER-PROVENANCE-001/"
            "canonical-fixture.json")
        fixture = json.loads(path.read_text())
        task = fixture["task"]
        before = json.loads(json.dumps(task))
        self.assertEqual(len(task["review_reopen_history"]), 6)
        self.assertEqual(task["owner"], "Claude")
        self.assertEqual(task["reviewer"], "Codex2")
        # Prose alone never creates an issued approval without explicit Human/Ops issuance.
        self.assertNotIn("human_continuation_approval", task)
        self.assertIsNone(ai_status.continuation_approval_gate_error(task))
        sentences = task["next"].split(". ")
        # Exact spans: past refusal; current no-bypass constraints; other-task
        # governing disposition; current no-issuance/findings; completed prereqs.
        self.assertEqual(len(sentences), 6)
        kinds = ["historical", "current", "other_task", "current", "current", "resolved"]
        segments = [self._segment(text + (". " if i < 5 else ""), kinds[i],
                    **({"task_id": "HUMAN-DEV-RELEASE-AUTHORITY-RESOLUTION-001"} if i == 2 else {}))
                    for i, text in enumerate(sentences)]
        self._adjudicate(task, {"next": segments})
        for key, value in before.items():
            if key != "last_update":
                self.assertEqual(task[key], value, key)
        self.assertNotIn("human_continuation_approval", task)
        self.assertIsNone(ai_status.continuation_approval_gate_error(task))
        parent = self._task(id="PARENT-RUNTIME", task_class="human_gate",
                            next="Pending manual production deployment approval")
        parent_before = json.dumps(parent, sort_keys=True)
        approval = self._issue(task)
        self.assertEqual(approval["blocker_authority_digest"], ai_status.blocker_authority_digest(task))
        self.assertEqual(approval["blocker_provenance_id"], task["blocker_provenance"]["record_id"])
        self.assertIsNone(ai_status.continuation_approval_validation_error(task, approval))
        self.assertEqual(parent_before, json.dumps(parent, sort_keys=True))
        self.assertIsNotNone(ai_status.continuation_approval_gate_error(parent))

    def test_mixed_history_and_current_hard_gate_remains_blocked(self) -> None:
        for gate_field in (
            "credentials_gate",
            "deployment_gate",
            "production_gate",
            "external_data_gate",
            "human_gate",
        ):
            with self.subTest(gate_field=gate_field):
                history = "Credentials completed; historical deployment refusal. "
                task = self._task(next=history, **{gate_field: True})
                self._adjudicate(task, {"next": [self._segment(history, "historical")]})
                self.assertIn("independent", ai_status.continuation_approval_gate_error(task))
                with self.assertRaisesRegex(SystemExit, "independent"):
                    self._issue(task)
                self.assertNotIn("human_continuation_approval", task)
        for blocker_kind in ("deployment", ""):
            with self.subTest(blocker_kind=blocker_kind):
                task = self._task(next="Historical deployment refusal only.")
                self._adjudicate(task, {"next": [self._segment(task["next"], "historical")]})
                state = self._state(task)
                state["blockers"] = [
                    {
                        "task_id": task["id"],
                        "owner": task["owner"],
                        "waiting_for": "Human/Ops",
                        "kind": blocker_kind,
                        "message": "Open independent Human/Ops wait",
                        "status": "open",
                    }
                ]
                self.assertIn(
                    "Human/Ops blockers",
                    ai_status.continuation_approval_gate_error(task, state=state) or "",
                )
                with (
                    mock.patch.dict(os.environ, {"AI_NAME": "Human/Ops"}, clear=False),
                    mock.patch.object(ai_status, "append_log"),
                    mock.patch("sys.stdout", new_callable=io.StringIO),
                    self.assertRaisesRegex(SystemExit, "Human/Ops blockers"),
                ):
                    ai_status.command_approve_continuation(
                        state,
                        [task["id"], "Blocked by open independent wait", "2099-01-01T00:00:00Z", f"nonce-mixed-{blocker_kind or 'empty'}"],
                    )
                self.assertNotIn("human_continuation_approval", task)

    def test_explicit_gates_and_unclassified_fields_cannot_be_suppressed(self) -> None:
        for field, value in (("credentials_gate", True), ("credential_gate", True),
                             ("deployment_gate", True), ("production_gate", True),
                             ("external_data_gate", True), ("human_gate", True),
                             ("requires_human_approval", True), ("human_required_roles", ["Ops"]),
                             ("gate_status", "pending_human_approval"),
                             ("task_class", "human_gate"), ("non_dispatchable", True)):
            with self.subTest(field=field):
                task = self._task(next="Credentials already resolved.", **{field: value})
                self._adjudicate(task, {"next": [self._segment(task["next"], "resolved")]})
                self.assertIsNotNone(ai_status.continuation_approval_gate_error(task))
        for blocker_kind in ("deployment", ""):
            with self.subTest(blocker_kind=blocker_kind):
                task = self._task(next="Credentials already resolved.")
                self._adjudicate(task, {"next": [self._segment(task["next"], "resolved")]})
                state = self._state(task)
                state["blockers"] = [
                    {
                        "task_id": task["id"],
                        "owner": task["owner"],
                        "waiting_for": "Human/Ops",
                        "kind": blocker_kind,
                        "message": "Independent wait still open",
                        "status": "open",
                    }
                ]
                self.assertIsNotNone(ai_status.continuation_approval_gate_error(task, state=state))

    def test_provenance_ai_ambiguous_incomplete_stale_expired_fail_closed(self) -> None:
        task = self._task(next="Credentials completed.")
        payload = {"context_sha256": ai_status.blocker_authority_digest(task),
                   "expires_at": "2099-01-01T00:00:00Z",
                   "fields": {"next": [self._segment(task["next"], "resolved")]}}
        before = json.dumps(task, sort_keys=True)
        # These actors are declared in config.example.json, unlike the live
        # fleet's Pi. Reach the role gate rather than failing identity lookup.
        for actor in ("Claude2", "Codex2", "Claude"):
            with (self.subTest(actor=actor),
                  mock.patch.dict(os.environ, {"AI_NAME": actor}, clear=False),
                  mock.patch.object(ai_status, "append_log") as log):
                with self.assertRaisesRegex(SystemExit, "Only Human/Ops"):
                    ai_status.command_note(self._state(task), [task["id"], "not authority",
                        "--blocker-provenance=" + json.dumps(payload)])
                log.assert_not_called()
            self.assertEqual(before, json.dumps(task, sort_keys=True))
        self._adjudicate(task, payload["fields"])
        for field, value in (("next", "Credentials completed. But deployment pending."),
                             ("owner", "Pi"), ("reviewer", "Codex"),
                             ("review_reopen_count", 7), ("id", "WRONG-TASK"),
                             ("review_submission", {"remote_sha": "new-source"})):
            with self.subTest(field=field):
                candidate = dict(task, **{field: value})
                self.assertIn("does not match", ai_status.continuation_approval_gate_error(candidate))
        for mutate in (
            lambda r: r.update(issued_by="Pi"),
            lambda r: r.update(expires_at="2020-01-01T00:00:00Z"),
            lambda r: r["fields"]["next"][0].update(kind="unknown"),
            lambda r: r["fields"]["next"][0].update(text="Credentials"),
            lambda r: r["fields"]["next"][0].update(evidence_ref=""),
            lambda r: r["fields"]["next"][0].update(kind="other_task", task_id=task["id"]),
        ):
            candidate = json.loads(json.dumps(task))
            mutate(candidate["blocker_provenance"])
            self.assertIsNotNone(ai_status.continuation_approval_gate_error(candidate))
        # Fresh explicit adjudication preserves its predecessor in audit history.
        old_record = task["blocker_provenance"]
        self._adjudicate(task, payload["fields"])
        self.assertEqual(task["blocker_provenance_history"], [old_record])

    def test_provenance_rejections_under_clean_ci_registry(self) -> None:
        # CI bootstraps config.json from the committed example. No worker
        # overlays or AI_STATUS_EXTRA_AGENTS may lend this fixture identities.
        with tempfile.TemporaryDirectory(prefix="continuation-ci-config-") as temp_dir:
            config_file = Path(temp_dir) / "config.json"
            shutil.copyfile(_TEST_CONFIG, config_file)
            with mock.patch.dict(os.environ, {"ORCH_CONFIG_PATH": str(config_file)}, clear=True):
                self.assertEqual(ai_status.active_config_file(), config_file)
                self.assertEqual(ai_status.local_config_overlay_paths(), [])
                self.assertEqual(ai_status.extra_actor_names(), set())
                names = ai_status.configured_agent_names()
                self.assertTrue({"Claude2", "Codex2", "Claude"}.issubset(names))
                self.assertNotIn("Pi", names)
                # Exercise the originally failing selection against real
                # config loading and identity/role checks, not mocked gates.
                self.test_provenance_ai_ambiguous_incomplete_stale_expired_fail_closed()

                task = self._task(next="Credentials completed.")
                state = self._state(task)
                payload = {"context_sha256": ai_status.blocker_authority_digest(task),
                           "expires_at": "2099-01-01T00:00:00Z",
                           "fields": {"next": [self._segment(task["next"], "resolved")]}}
                before = json.dumps(state, sort_keys=True)
                with (mock.patch.dict(os.environ, {"AI_NAME": "Pi"}, clear=False),
                      mock.patch.object(ai_status, "append_log") as log):
                    with self.assertRaisesRegex(SystemExit, "Unknown AI_NAME"):
                        ai_status.command_note(state, [task["id"], "not registered",
                            "--blocker-provenance=" + json.dumps(payload)])
                    log.assert_not_called()
                self.assertEqual(before, json.dumps(state, sort_keys=True))

    def test_note_rejects_invalid_adjudication_atomically(self) -> None:
        task = self._task(next="Credentials completed.")
        payload = {"context_sha256": ai_status.blocker_authority_digest(task),
                   "expires_at": "2099-01-01T00:00:00Z",
                   "fields": {"next": [self._segment(task["next"], "resolved")]}}
        for mutate in (
            lambda p: p.update(context_sha256="stale"),
            lambda p: p.update(expires_at="2020-01-01T00:00:00Z"),
            lambda p: p.update(issued_by="Human/Ops"),
            lambda p: p["fields"]["next"][0].update(kind="informational"),
            lambda p: p["fields"]["next"][0].update(text="partial"),
            lambda p: p["fields"]["next"][0].update(reason=""),
        ):
            invalid = json.loads(json.dumps(payload))
            mutate(invalid)
            before = json.dumps(task, sort_keys=True)
            with (mock.patch.dict(os.environ, {"AI_NAME": "Human/Ops"}, clear=False),
                  mock.patch.object(ai_status, "append_log") as log):
                with self.assertRaises(SystemExit):
                    ai_status.command_note(self._state(task), [task["id"], "adjudication",
                        "--blocker-provenance=" + json.dumps(invalid)])
                log.assert_not_called()
            self.assertEqual(before, json.dumps(task, sort_keys=True))
        task.pop("review_churn_escalated_at")
        task.pop("review_churn_escalated_at_count")
        payload["context_sha256"] = ai_status.blocker_authority_digest(task)
        with mock.patch.dict(os.environ, {"AI_NAME": "Human/Ops"}, clear=False):
            with self.assertRaisesRegex(SystemExit, "explicit review-churn"):
                ai_status.command_note(self._state(task), [task["id"], "not churn authority",
                    "--blocker-provenance=" + json.dumps(payload)])

    def test_approval_is_bound_to_provenance_and_remains_single_use(self) -> None:
        task = self._task(next="Credentials completed.")
        fields = {"next": [self._segment(task["next"], "resolved")]}
        self._adjudicate(task, fields)
        approval = self._issue(task)
        for field, value in (("issued_by", "Pi"), ("status", "consumed"),
                             ("expires_at", "2020-01-01T00:00:00Z"),
                             ("task_id", "WRONG-TASK"), ("review_reopen_count", 5),
                             ("blocker_provenance_id", "stale-record"),
                             ("blocker_authority_digest", "stale-digest")):
            with self.subTest(field=field):
                self.assertIsNotNone(ai_status.continuation_approval_validation_error(
                    task, dict(approval, **{field: value})))
        self._adjudicate(task, fields)
        self.assertIn("provenance", ai_status.continuation_approval_validation_error(task, approval))
        task.pop("human_continuation_approval")
        task["human_continuation_approval_history"] = [dict(approval, status="consumed")]
        with self.assertRaisesRegex(SystemExit, "already been used"):
            self._issue(task)

    def test_approval_binds_task_event_version_and_accepts_legacy_without_it(self) -> None:
        task = self._task(task_event_version=7)
        state = self._state(task)
        with (
            mock.patch.dict(os.environ, {"AI_NAME": "Human/Ops"}, clear=False),
            mock.patch.object(ai_status, "append_log") as append_log,
            mock.patch("sys.stdout", new_callable=io.StringIO),
        ):
            ai_status.command_approve_continuation(
                state,
                [
                    "ODP-CONTINUATION-001",
                    "Reviewed event v7 and authorize one continuation.",
                    "2099-01-01T00:00:00Z",
                    "nonce-event-version-7",
                ],
            )

        approval = state["tasks"][0]["human_continuation_approval"]
        self.assertEqual(approval["task_event_version"], 7)
        self.assertEqual(append_log.call_args.args[0]["task_event_version"], 7)
        self.assertIsNone(ai_status.continuation_approval_validation_error(task, approval))

        # Advancing task_event_version (even with identical next text) invalidates the approval.
        advanced = dict(task, task_event_version=8)
        self.assertIn(
            "task_event_version",
            ai_status.continuation_approval_validation_error(advanced, approval) or "",
        )
        for bad_version in (-1, True, "7", None):
            with self.subTest(bad_version=bad_version):
                self.assertIn(
                    "malformed",
                    ai_status.continuation_approval_validation_error(
                        task, dict(approval, task_event_version=bad_version)
                    )
                    or "",
                )
        for bad_task_version in (-1, True, "7"):
            with self.subTest(bad_task_version=bad_task_version):
                self.assertIn(
                    "malformed",
                    ai_status.continuation_approval_validation_error(
                        dict(task, task_event_version=bad_task_version), approval
                    )
                    or "",
                )
        # Issuance also refuses a malformed task_event_version before mutating state.
        malformed_state = self._state(self._task(task_event_version=True))
        with mock.patch.dict(os.environ, {"AI_NAME": "Human/Ops"}, clear=False):
            with self.assertRaisesRegex(SystemExit, "malformed"):
                ai_status.command_approve_continuation(
                    malformed_state,
                    ["ODP-CONTINUATION-001", "reason", "2099-01-01T00:00:00Z", "nonce-bad-ver"],
                )
        self.assertNotIn("human_continuation_approval", malformed_state["tasks"][0])

        # Legacy approvals without task_event_version remain valid if all other gates hold.
        legacy_approval = dict(approval)
        legacy_approval.pop("task_event_version")
        self.assertIsNone(ai_status.continuation_approval_validation_error(task, legacy_approval))
        self.assertIsNotNone(
            ai_status.continuation_approval_validation_error(
                task, dict(legacy_approval, issued_by="Codex2")
            )
        )
        self.assertIsNotNone(
            ai_status.continuation_approval_validation_error(
                task, dict(legacy_approval, expires_at="2020-01-01T00:00:00Z")
            )
        )
        self.assertIsNotNone(
            ai_status.continuation_approval_validation_error(
                task, dict(legacy_approval, nonce="bad nonce")
            )
        )

    def test_version_superseded_and_expired_approvals_retire_on_reissue_keeping_nonce_history(self) -> None:
        for label, note_text in (
            ("same_text_note", "Escalated to Human/Ops after repeated review churn."),
            ("distinct_text_note", "New wait note after Human/Ops issued v7 approval"),
        ):
            with self.subTest(case=label):
                task = self._task(task_event_version=7)
                state = self._state(task)
                with (
                    mock.patch.dict(os.environ, {"AI_NAME": "Human/Ops"}, clear=False),
                    mock.patch.object(ai_status, "append_log") as append_log,
                    mock.patch("sys.stdout", new_callable=io.StringIO),
                ):
                    ai_status.command_approve_continuation(
                        state,
                        ["ODP-CONTINUATION-001", "v7 pass", "2099-01-01T00:00:00Z", f"nonce-old-{label}"],
                    )
                    # Current-version active approval cannot be replaced.
                    with self.assertRaisesRegex(SystemExit, "already has an active continuation approval"):
                        ai_status.command_approve_continuation(
                            state,
                            ["ODP-CONTINUATION-001", "duplicate", "2099-01-01T00:00:00Z", f"nonce-dup-{label}"],
                        )
                    # Advance event version via native note.
                    with mock.patch.dict(os.environ, {"AI_NAME": "Claude2"}, clear=False):
                        ai_status.command_note(state, ["ODP-CONTINUATION-001", note_text])
                    self.assertEqual(task["task_event_version"], 8)

                    # Reusing the old nonce fails before retiring the old approval.
                    with self.assertRaisesRegex(SystemExit, "already been used"):
                        ai_status.command_approve_continuation(
                            state,
                            ["ODP-CONTINUATION-001", "replay nonce", "2099-01-01T00:00:00Z", f"nonce-old-{label}"],
                        )
                    self.assertEqual(task["human_continuation_approval"]["nonce"], f"nonce-old-{label}")

                    # Fresh nonce retires old approval as rejected and issues v8 approval immediately.
                    append_log.reset_mock()
                    ai_status.command_approve_continuation(
                        state,
                        ["ODP-CONTINUATION-001", "v8 pass", "2099-01-01T00:00:00Z", f"nonce-new-{label}"],
                    )

                old = task["human_continuation_approval_history"][-1]
                new = task["human_continuation_approval"]
                self.assertEqual(old["status"], "rejected")
                self.assertEqual(old["nonce"], f"nonce-old-{label}")
                self.assertEqual(old["task_event_version"], 7)
                self.assertEqual(old["superseded_by_task_event_version"], 8)
                self.assertEqual(new["status"], "issued")
                self.assertEqual(new["nonce"], f"nonce-new-{label}")
                self.assertEqual(new["task_event_version"], 8)
                self.assertIn(f"nonce-old-{label}", state["human_continuation_approval_nonce_registry"])
                self.assertIn(f"nonce-new-{label}", state["human_continuation_approval_nonce_registry"])
                self.assertEqual(
                    [call.args[0]["type"] for call in append_log.call_args_list],
                    ["human_continuation_approval_rejected", "human_continuation_approval_issued"],
                )

        # An expired approval retires as expired on re-issue (never rejected).
        expired_task = self._task(task_event_version=7)
        expired_state = self._state(expired_task)
        with (
            mock.patch.dict(os.environ, {"AI_NAME": "Human/Ops"}, clear=False),
            mock.patch.object(ai_status, "append_log") as append_log,
            mock.patch("sys.stdout", new_callable=io.StringIO),
        ):
            ai_status.command_approve_continuation(
                expired_state,
                ["ODP-CONTINUATION-001", "old pass", "2099-01-01T00:00:00Z", "nonce-exp-old"],
            )
            expired_task["human_continuation_approval"]["expires_at"] = "2020-01-01T00:00:00Z"
            expired_task["task_event_version"] = 8
            ai_status.command_approve_continuation(
                expired_state,
                ["ODP-CONTINUATION-001", "new pass", "2099-01-01T00:00:00Z", "nonce-exp-new"],
            )
        self.assertEqual(expired_task["human_continuation_approval_history"][-1]["status"], "expired")
        self.assertEqual(
            [call.args[0]["type"] for call in append_log.call_args_list][-2:],
            ["human_continuation_approval_expired", "human_continuation_approval_issued"],
        )

    def test_same_second_same_text_blocker_and_covered_blocker_resolution(self) -> None:
        fixed_ts = "2026-12-20T03:00:00Z"
        wait_text = "Escalated to Human/Ops after review churn; wait for manual decision."
        task = self._task(
            owner="Claude",
            task_event_version=5,
            review_churn_escalated_at=fixed_ts,
            review_churn_escalated_at_count=4,
            next=wait_text,
        )
        state = self._state(task)
        state["blockers"] = [
            {
                "task_id": "ODP-CONTINUATION-001",
                "owner": "Claude",
                "waiting_for": "Human/Ops",
                "message": wait_text,
                "kind": "review_churn",
                "status": "open",
                "created_at": fixed_ts,
                "event_schema_version": 1,
                "event_id": "a" * 32,
                "event_version": 5,
            }
        ]
        with (
            mock.patch.object(ai_status, "iso_now", return_value=fixed_ts),
            mock.patch.object(ai_status, "append_log") as append_log,
            mock.patch("sys.stdout", new_callable=io.StringIO),
        ):
            with mock.patch.dict(os.environ, {"AI_NAME": "Human/Ops"}, clear=False):
                ai_status.command_approve_continuation(
                    state,
                    [
                        "ODP-CONTINUATION-001",
                        "Allow one continuation for v5",
                        "2099-01-01T00:00:00Z",
                        "nonce-blocker-v5",
                    ],
                )
            old_approval = dict(task["human_continuation_approval"])
            self.assertEqual(len(old_approval["covered_blocker_refs"]), 1)

            # Same second, identical text: native blocker bumps version and mints distinct v1 event identity.
            with mock.patch.dict(os.environ, {"AI_NAME": "Claude"}, clear=False):
                ai_status.command_blocker(state, ["ODP-CONTINUATION-001", wait_text, "Human/Ops"])

        self.assertEqual(task["task_event_version"], 6)
        self.assertEqual(len(state["blockers"]), 2)
        first_blocker, second_blocker = state["blockers"]
        self.assertEqual(second_blocker["event_schema_version"], 1)
        self.assertEqual(second_blocker["event_version"], 6)
        self.assertNotEqual(second_blocker["event_id"], first_blocker["event_id"])
        self.assertEqual(append_log.call_args.args[0]["type"], "blocker")
        self.assertEqual(append_log.call_args.args[0]["event_version"], 6)

        # Old approval cannot validate the new v6 wait even with identical text and timestamp.
        self.assertIn(
            "task_event_version",
            ai_status.continuation_approval_validation_error(task, old_approval) or "",
        )
        self.assertTrue(ai_status.continuation_approval_is_version_superseded(task, old_approval))

        # Exact covered-blocker resolution closes ONLY the covered v5 blocker, never the new v6 blocker
        # even though both carry "review churn" text.
        resolved = ai_status.resolve_continuation_covered_blockers(
            state, task, old_approval, now="2026-12-20T03:00:01Z"
        )
        self.assertEqual(resolved, 1)
        self.assertEqual(first_blocker["status"], "resolved")
        self.assertEqual(second_blocker["status"], "open")

        # Legacy approval without covered_blocker_refs never batch-closes prose-only blockers.
        legacy_approval = {
            "approval_id": "legacy-1",
            "task_event_version": 6,
        }
        second_blocker["status"] = "open"
        self.assertEqual(
            ai_status.resolve_continuation_covered_blockers(
                state, task, legacy_approval, now="2026-12-20T03:00:02Z"
            ),
            0,
        )
        self.assertEqual(second_blocker["status"], "open")

        # Tampered covered_blocker_refs naming a newer event_version than the approval cannot close it.
        tampered_approval = {
            "approval_id": "tampered-1",
            "task_event_version": 5,
            "covered_blocker_refs": [
                {
                    "event_schema_version": 1,
                    "event_id": second_blocker["event_id"],
                    "event_version": second_blocker["event_version"],
                }
            ],
        }
        self.assertEqual(
            ai_status.resolve_continuation_covered_blockers(
                state, task, tampered_approval, now="2026-12-20T03:00:03Z"
            ),
            0,
        )
        self.assertEqual(second_blocker["status"], "open")

    def test_command_note_binds_orchestrator_decision_and_shared_coverage(self) -> None:
        fixed_ts = "2026-12-20T05:00:00Z"
        task = self._task(
            id="ODP-DECISION-001",
            status="in_progress",
            owner="Claude",
            reviewer="Codex",
            task_event_version=0,
        )
        state = self._state(task)
        with (
            mock.patch.object(ai_status, "iso_now", return_value=fixed_ts),
            mock.patch.object(ai_status, "append_log"),
            mock.patch("sys.stdout", new_callable=io.StringIO),
        ):
            # Two undecided v1 events without an active handover.
            with mock.patch.dict(os.environ, {"AI_NAME": "Codex"}, clear=False):
                ai_status.command_note(state, ["ODP-DECISION-001", "Wait A"])
                event_a = dict(task["note_history"][-1])
                ai_status.command_note(state, ["ODP-DECISION-001", "Wait B"])
                event_b = dict(task["note_history"][-1])

            # Non-Orchestrator cannot use decision-binding flags.
            with mock.patch.dict(os.environ, {"AI_NAME": "Codex"}, clear=False):
                with self.assertRaisesRegex(SystemExit, "Only Orchestrator"):
                    ai_status.command_note(
                        state,
                        [
                            "ODP-DECISION-001",
                            "Unauthorized binding",
                            f"--event-id={event_a['event_id']}",
                            f"--event-version={event_a['event_version']}",
                        ],
                    )

            # Unknown event ref fails closed.
            with mock.patch.dict(os.environ, {"AI_NAME": "Orchestrator"}, clear=False):
                with self.assertRaisesRegex(SystemExit, "Unknown event reference"):
                    ai_status.command_note(
                        state,
                        [
                            "ODP-DECISION-001",
                            "Bogus event",
                            "--event-id=deadbeefdeadbeefdeadbeefdeadbeef",
                            "--event-version=1",
                        ],
                    )
                # Flagless note with >=2 undecided events records an ordinary note without deciding either.
                ai_status.command_note(state, ["ODP-DECISION-001", "Ordinary note while ambiguous"])
                ordinary_note = task["note_history"][-1]
                self.assertNotIn("decided_event", ordinary_note)

                # Hand over A via review_churn_decision_event; flagless note STILL does not bind or settle A.
                task["review_churn_decision_event"] = {
                    "event_schema_version": 1,
                    "task_id": "ODP-DECISION-001",
                    "event_id": event_a["event_id"],
                    "event_version": event_a["event_version"],
                    "kind": "note",
                    "at": fixed_ts,
                    "owner": "Claude",
                    "reviewer": "Codex",
                    "review_reopen_count": 0,
                    "task_event_version": 2,
                }
                task["status"] = "blocked"
                task["waiting_for"] = "Orchestrator"
                ai_status.command_note(state, ["ODP-DECISION-001", "Ordinary note with active handover"])
                ordinary_handed = task["note_history"][-1]
                self.assertNotIn("decided_event", ordinary_handed)
                self.assertIsNone(task["review_churn_decision_event"].get("settled_by_event_id"))
                self.assertEqual(task["status"], "blocked")
                self.assertEqual(task["waiting_for"], "Orchestrator")

                coverage_before = ai_status.task_orchestrator_decision_coverage(task, "ODP-DECISION-001")
                self.assertFalse(
                    ai_status.orchestrator_decision_covers_event(
                        coverage_before,
                        task_id="ODP-DECISION-001",
                        event_id=event_a["event_id"],
                        event_version=event_a["event_version"],
                    )
                )
                self.assertFalse(
                    ai_status.orchestrator_decision_covers_event(
                        coverage_before,
                        task_id="ODP-DECISION-001",
                        event_id=event_b["event_id"],
                        event_version=event_b["event_version"],
                    )
                )

                # Explicit binding settles and covers ONLY A.
                ai_status.command_note(
                    state,
                    [
                        "ODP-DECISION-001",
                        "Decision for A",
                        f"--event-id={event_a['event_id']}",
                        f"--event-version={event_a['event_version']}",
                    ],
                )

                # Even with a single sole undecided event (B), flagless note stays ordinary and never binds B.
                ai_status.command_note(state, ["ODP-DECISION-001", "Ordinary note with sole undecided B"])
                self.assertNotIn("decided_event", task["note_history"][-1])

        orch_note = next(e for e in task["note_history"] if e.get("message") == "Decision for A")
        self.assertEqual(orch_note["decided_event"]["event_id"], event_a["event_id"])
        self.assertEqual(orch_note["decided_event"]["event_version"], event_a["event_version"])
        self.assertEqual(task["status"], "blocked")
        self.assertEqual(task["waiting_for"], "Orchestrator")

        coverage = ai_status.task_orchestrator_decision_coverage(task, "ODP-DECISION-001")
        self.assertTrue(
            ai_status.orchestrator_decision_covers_event(
                coverage,
                task_id="ODP-DECISION-001",
                event_id=event_a["event_id"],
                event_version=event_a["event_version"],
            )
        )
        self.assertFalse(
            ai_status.orchestrator_decision_covers_event(
                coverage,
                task_id="ODP-DECISION-001",
                event_id=event_b["event_id"],
                event_version=event_b["event_version"],
            )
        )
        hold_reason = ai_status.task_review_gate_obligation_hold_reason(task, state=state)
        self.assertIsNotNone(hold_reason)

    def test_continuation_decision_coverage_never_swallows_notes_and_validates_reopen_refs(self) -> None:
        fixed_ts = "2026-12-20T05:30:00Z"
        post_escalation_ts = "2026-12-20T05:31:00Z"
        reopen_ev = {
            "event_schema_version": 1,
            "event_id": "1" * 32,
            "event_version": 1,
            "count": 4,
            "at": fixed_ts,
            "by": "Codex",
            "owner": "Claude",
            "is_churn": True,
            "reason": "review_finding",
            "message": "Churn finding",
        }
        # Part 1: ordinary owner blocker A (no kind) has no verifiable linkage to
        # either prior reopen_ev or a newer reviewer reopen B.
        task = self._task(
            id="ODP-CONT-COV-001",
            status="review",
            owner="Claude",
            reviewer="Codex",
            review_reopen_count=4,
            review_churn_escalated_at=fixed_ts,
            review_churn_escalated_at_count=4,
            review_reopen_history=[reopen_ev],
            task_event_version=1,
            note_history=[],
        )
        task.pop("waiting_for", None)
        state = self._state(task)
        with (
            mock.patch.object(ai_status, "iso_now", return_value=fixed_ts),
            mock.patch.object(ai_status, "append_log"),
            mock.patch("sys.stdout", new_callable=io.StringIO),
        ):
            with mock.patch.dict(os.environ, {"AI_NAME": "Claude"}, clear=False):
                ai_status.command_note(state, ["ODP-CONT-COV-001", "等待客戶書面同意"])
                note_b = dict(task["note_history"][-1])
            with mock.patch.dict(os.environ, {"AI_NAME": "Codex"}, clear=False):
                ai_status.command_reopen(
                    state,
                    ["ODP-CONT-COV-001", "等待客戶書面同意", "--reason=review_finding"],
                )
                reopen_b = dict(task["review_reopen_history"][-1])
            with mock.patch.dict(os.environ, {"AI_NAME": "Claude"}, clear=False):
                ai_status.command_blocker(
                    state,
                    ["ODP-CONT-COV-001", "Escalated to Human/Ops after review churn", "Human/Ops"],
                )
                blk_a = dict(state["blockers"][-1])
            with mock.patch.dict(os.environ, {"AI_NAME": "Human/Ops"}, clear=False):
                with self.assertRaisesRegex(SystemExit, "verifiable review_churn"):
                    ai_status.command_approve_continuation(
                        state,
                        [
                            "ODP-CONT-COV-001",
                            "Generic permit must refuse unclassified blocker A",
                            "2099-01-01T00:00:00Z",
                            "nonce-cov-generic-refused",
                        ],
                    )
                with self.assertRaisesRegex(SystemExit, "verifiable review_churn"):
                    ai_status.command_approve_continuation(
                        state,
                        [
                            "ODP-CONT-COV-001",
                            "Targeted permit must refuse unclassified blocker A",
                            "2099-01-01T00:00:00Z",
                            "nonce-cov-target-refused",
                            f"--event-id={blk_a['event_id']}",
                            f"--event-version={blk_a['event_version']}",
                        ],
                    )
        self.assertNotIn("human_continuation_approval", task)
        approval = {
            "approval_id": "apr-tampered-unclassified",
            "approval_type": "human_ops_continuation",
            "status": "issued",
            "task_id": "ODP-CONT-COV-001",
            "task_scope": "ODP-CONT-COV-001",
            "scope": {"task_id": "ODP-CONT-COV-001"},
            "reason": "Tampered approval targeting unclassified blocker A",
            "issued_by": "Human/Ops",
            "issued_at": fixed_ts,
            "expires_at": "2099-01-01T00:00:00Z",
            "nonce": "nonce-cov-1",
            "review_reopen_count": task["review_reopen_count"],
            "review_churn_escalated_at_count": 4,
            "task_event_version": task["task_event_version"],
            "covered_blocker_refs": [
                {
                    "event_schema_version": 1,
                    "event_id": blk_a["event_id"],
                    "event_version": blk_a["event_version"],
                }
            ],
            "covered_reopen_refs": [],
            "consumed_at": None,
            "consumed_by": None,
            "consumption_reason": None,
        }
        self.assertIn(
            "verifiable review_churn",
            ai_status.continuation_approval_validation_error(task, approval, state=state) or "",
        )
        self.assertEqual(
            ai_status.resolve_continuation_covered_blockers(state, task, approval, now=fixed_ts),
            0,
        )
        self.assertEqual(state["blockers"][-1]["status"], "open")

        # Tampered covered_reopen_refs pointing at note B, prior reopen_ev, or reopen B are all rejected.
        for bad_ref in (
            {"event_schema_version": 1, "event_id": note_b["event_id"], "event_version": note_b["event_version"]},
            {"event_schema_version": 1, "event_id": reopen_ev["event_id"], "event_version": reopen_ev["event_version"]},
            {"event_schema_version": 1, "event_id": reopen_b["event_id"], "event_version": reopen_b["event_version"]},
        ):
            with self.subTest(bad_ref=bad_ref["event_id"]):
                tampered = dict(approval, covered_reopen_refs=[bad_ref])
                self.assertIn(
                    "covered_reopen_refs",
                    ai_status.continuation_approval_validation_error(task, tampered) or "",
                )

        # Even once consumed, ordinary blocker A never covers note B, prior reopen_ev, or reopen B.
        consumed = dict(
            approval,
            status="consumed",
            consumed_at=fixed_ts,
            consumed_by="Orchestrator",
            consumed_task_event_version=approval["task_event_version"],
        )
        task["human_continuation_approval_history"] = [consumed]
        task.pop("human_continuation_approval", None)
        cov = ai_status.task_continuation_decision_coverage(task, "ODP-CONT-COV-001", state=state)
        self.assertFalse(
            ai_status.continuation_decision_covers_event(
                cov,
                event_kind="reopen",
                event_id=reopen_ev["event_id"],
                event_version=1,
                is_churn_reopen=True,
                reopen_count=4,
                event_at=fixed_ts,
            )
        )
        self.assertFalse(
            ai_status.continuation_decision_covers_event(
                cov,
                event_kind="reopen",
                event_id=reopen_b["event_id"],
                event_version=reopen_b["event_version"],
                is_churn_reopen=True,
                reopen_count=reopen_b["count"],
                event_at=fixed_ts,
            )
        )
        self.assertFalse(
            ai_status.continuation_decision_covers_event(
                cov,
                event_kind="note",
                event_id=note_b["event_id"],
                event_version=note_b["event_version"],
                is_churn_reopen=False,
                event_at=fixed_ts,
            )
        )
        undecided_v1, _ = ai_status._task_undecided_events(state, task, "ODP-CONT-COV-001")
        self.assertIn(("ODP-CONT-COV-001", note_b["event_id"], note_b["event_version"]), undecided_v1)
        self.assertIn(("ODP-CONT-COV-001", reopen_b["event_id"], reopen_b["event_version"]), undecided_v1)

        # Part 2: legacy review-churn escalation (explicit kind=review_churn blocker AND
        # blocker-less task-level escalation) covers ONLY the escalated churn reopen,
        # never note B and never a post-escalation reopen B.
        for label, with_churn_blocker in (("kind_review_churn_blocker", True), ("blockerless_escalation", False)):
            with self.subTest(case=label):
                post_reopen = {
                    "event_schema_version": 1,
                    "event_id": "2" * 32,
                    "event_version": 2,
                    "count": 4,
                    "at": post_escalation_ts,
                    "by": "Codex",
                    "owner": "Claude",
                    "is_churn": True,
                    "reason": "review_finding",
                    "message": "Post-escalation finding",
                }
                esc_task = self._task(
                    id="ODP-CONT-COV-002",
                    status="blocked",
                    owner="Claude",
                    reviewer="Codex",
                    waiting_for="Human/Ops",
                    review_reopen_count=4,
                    review_churn_escalated_at=fixed_ts,
                    review_churn_escalated_at_count=4,
                    review_reopen_history=[reopen_ev, post_reopen],
                    task_event_version=2,
                    note_history=[
                        {
                            "event_schema_version": 1,
                            "event_id": "3" * 32,
                            "event_version": 2,
                            "ts": fixed_ts,
                            "agent": "Claude",
                            "type": "note",
                            "task_id": "ODP-CONT-COV-002",
                            "message": "等待客戶書面同意",
                        }
                    ],
                )
                esc_state = self._state(esc_task)
                if with_churn_blocker:
                    esc_state["blockers"] = [
                        {
                            "task_id": "ODP-CONT-COV-002",
                            "owner": "Claude",
                            "waiting_for": "Human/Ops",
                            "kind": "review_churn",
                            "message": "Escalated to Human/Ops after review churn",
                            "status": "open",
                            "created_at": fixed_ts,
                            "event_schema_version": 1,
                            "event_id": "4" * 32,
                            "event_version": 1,
                        }
                    ]
                with (
                    mock.patch.object(ai_status, "iso_now", return_value=post_escalation_ts),
                    mock.patch.object(ai_status, "append_log"),
                    mock.patch("sys.stdout", new_callable=io.StringIO),
                    mock.patch.dict(os.environ, {"AI_NAME": "Human/Ops"}, clear=False),
                ):
                    ai_status.command_approve_continuation(
                        esc_state,
                        [
                            "ODP-CONT-COV-002",
                            "Allow escalated churn epoch only",
                            "2099-01-01T00:00:00Z",
                            f"nonce-esc-{label}",
                        ],
                    )
                esc_approval = esc_task["human_continuation_approval"]
                self.assertEqual(
                    esc_approval["covered_reopen_refs"],
                    [{"event_schema_version": 1, "event_id": reopen_ev["event_id"], "event_version": 1}],
                )
                self.assertIsNone(
                    ai_status.continuation_approval_validation_error(esc_task, esc_approval, state=esc_state)
                )
                tampered_post = dict(
                    esc_approval,
                    covered_reopen_refs=[
                        {"event_schema_version": 1, "event_id": post_reopen["event_id"], "event_version": 2}
                    ],
                )
                self.assertIn(
                    "covered_reopen_refs",
                    ai_status.continuation_approval_validation_error(esc_task, tampered_post, state=esc_state) or "",
                )
                esc_task["human_continuation_approval_history"] = [
                    dict(
                        esc_approval,
                        status="consumed",
                        consumed_at=post_escalation_ts,
                        consumed_by="Orchestrator",
                        consumed_task_event_version=esc_approval["task_event_version"],
                    )
                ]
                esc_task.pop("human_continuation_approval", None)
                esc_cov = ai_status.task_continuation_decision_coverage(
                    esc_task, "ODP-CONT-COV-002", state=esc_state
                )
                self.assertTrue(
                    ai_status.continuation_decision_covers_event(
                        esc_cov,
                        event_kind="reopen",
                        event_id=reopen_ev["event_id"],
                        event_version=1,
                        is_churn_reopen=True,
                        reopen_count=4,
                        event_at=fixed_ts,
                    )
                )
                self.assertFalse(
                    ai_status.continuation_decision_covers_event(
                        esc_cov,
                        event_kind="reopen",
                        event_id=post_reopen["event_id"],
                        event_version=2,
                        is_churn_reopen=True,
                        reopen_count=4,
                        event_at=post_escalation_ts,
                    )
                )
                self.assertFalse(
                    ai_status.continuation_decision_covers_event(
                        esc_cov,
                        event_kind="note",
                        event_id="3" * 32,
                        event_version=2,
                        is_churn_reopen=False,
                        event_at=fixed_ts,
                    )
                )

                # Pre-upgrade legacy consumed approval without covered_reopen_refs covers prior
                # escalated churn reopen, never note B or post-escalation reopen B.
                esc_task["human_continuation_approval_history"] = [
                    {
                        "approval_id": f"apr-legacy-hist-{label}",
                        "status": "consumed",
                        "task_id": "ODP-CONT-COV-002",
                        "task_scope": "ODP-CONT-COV-002",
                        "scope": {"task_id": "ODP-CONT-COV-002"},
                        "issued_by": "Human/Ops",
                        "issued_at": "2026-12-20T05:32:00Z",
                        "consumed_at": "2026-12-20T05:32:00Z",
                        "expires_at": "2099-01-01T00:00:00Z",
                        "nonce": f"nonce-legacy-hist-{label}",
                        "review_reopen_count": 4,
                        "review_churn_escalated_at_count": 4,
                        "review_churn_escalated_at": fixed_ts,
                    }
                ]
                legacy_cov = ai_status.task_continuation_decision_coverage(
                    esc_task, "ODP-CONT-COV-002", state=esc_state
                )
                self.assertTrue(
                    ai_status.continuation_decision_covers_event(
                        legacy_cov,
                        event_kind="reopen",
                        event_id=reopen_ev["event_id"],
                        event_version=1,
                        is_churn_reopen=True,
                        reopen_count=4,
                        event_at=fixed_ts,
                    )
                )
                self.assertFalse(
                    ai_status.continuation_decision_covers_event(
                        legacy_cov,
                        event_kind="reopen",
                        event_id=post_reopen["event_id"],
                        event_version=2,
                        is_churn_reopen=True,
                        reopen_count=4,
                        event_at=post_escalation_ts,
                    )
                )
                self.assertFalse(
                    ai_status.continuation_decision_covers_event(
                        legacy_cov,
                        event_kind="note",
                        event_id="3" * 32,
                        event_version=2,
                        is_churn_reopen=False,
                        event_at=fixed_ts,
                    )
                )

    def test_command_note_legacy_event_id_binding(self) -> None:
        fixed_ts = "2026-12-20T05:10:00Z"
        legacy_id = ai_status._legacy_task_event_id(
            "ODP-LEGACY-001",
            "note",
            {"history_index": 0, "at": fixed_ts, "agent": "Codex", "message": "Legacy wait"},
        )
        task = self._task(
            id="ODP-LEGACY-001",
            status="blocked",
            owner="Claude",
            reviewer="Codex",
            waiting_for="Orchestrator",
            review_reopen_count=0,
            task_event_version=1,
            note_history=[{"ts": fixed_ts, "agent": "Codex", "type": "note", "task_id": "ODP-LEGACY-001", "message": "Legacy wait"}],
            review_churn_decision_event={
                "task_id": "ODP-LEGACY-001",
                "legacy_event_id": legacy_id,
                "event_version": 0,
                "kind": "note",
                "at": fixed_ts,
                "owner": "Claude",
                "reviewer": "Codex",
                "review_reopen_count": 0,
                "task_event_version": 1,
            },
        )
        state = self._state(task)
        with (
            mock.patch.dict(os.environ, {"AI_NAME": "Orchestrator"}, clear=False),
            mock.patch.object(ai_status, "iso_now", return_value=fixed_ts),
            mock.patch.object(ai_status, "append_log"),
        ):
            ai_status.command_note(
                state,
                ["ODP-LEGACY-001", "Legacy decision", f"--legacy-event-id={legacy_id}"],
            )
        self.assertEqual(task["status"], "in_progress")
        self.assertNotIn("waiting_for", task)
        self.assertEqual(task["note_history"][-1]["decided_event"], {"task_id": "ODP-LEGACY-001", "legacy_event_id": legacy_id})

    def test_approve_continuation_rejects_ambiguous_multi_blocker_and_binds_legacy_fingerprint(self) -> None:
        fixed_ts = "2026-12-20T05:20:00Z"
        wait_text = "Escalated to Human/Ops after review churn; wait for manual decision."
        task = self._task(
            id="ODP-CONT-MULTI-001",
            owner="Claude",
            task_event_version=2,
            review_churn_escalated_at=fixed_ts,
            review_churn_escalated_at_count=4,
            next=wait_text,
        )
        legacy_b1 = {
            "task_id": "ODP-CONT-MULTI-001",
            "owner": "Claude",
            "waiting_for": "Human/Ops",
            "kind": "review_churn",
            "message": "Review churn wait 1",
            "status": "open",
            "created_at": fixed_ts,
        }
        legacy_b2 = {
            "task_id": "ODP-CONT-MULTI-001",
            "owner": "Claude",
            "waiting_for": "Human/Ops",
            "kind": "review_churn",
            "message": wait_text,
            "status": "open",
            "created_at": fixed_ts,
        }
        legacy_consent = {
            "task_id": "ODP-CONT-MULTI-001",
            "owner": "Claude",
            "waiting_for": "Human/Ops",
            "message": "等待客戶書面同意",
            "status": "open",
            "created_at": fixed_ts,
        }
        fp_b1 = ai_status._blocker_identity_ref("ODP-CONT-MULTI-001", legacy_b1)["legacy_blocker_fingerprint"]
        fp_b2 = ai_status._blocker_identity_ref("ODP-CONT-MULTI-001", legacy_b2)["legacy_blocker_fingerprint"]
        fp_consent = ai_status._blocker_identity_ref("ODP-CONT-MULTI-001", legacy_consent)["legacy_blocker_fingerprint"]
        state = self._state(task)
        state["blockers"] = [legacy_consent, legacy_b1, legacy_b2]

        with (
            mock.patch.dict(os.environ, {"AI_NAME": "Human/Ops"}, clear=False),
            mock.patch.object(ai_status, "iso_now", return_value=fixed_ts),
            mock.patch.object(ai_status, "append_log"),
            mock.patch("sys.stdout", new_callable=io.StringIO),
        ):
            with self.assertRaisesRegex(SystemExit, "2 open Human/Ops blockers"):
                ai_status.command_approve_continuation(
                    state,
                    ["ODP-CONT-MULTI-001", "Ambiguous permit", "2099-01-01T00:00:00Z", "nonce-fp-ambig"],
                )
            with self.assertRaisesRegex(SystemExit, "verifiable review_churn"):
                ai_status.command_approve_continuation(
                    state,
                    [
                        "ODP-CONT-MULTI-001",
                        "Cannot bind unclassified client consent",
                        "2099-01-01T00:00:00Z",
                        "nonce-fp-consent-refused",
                        f"--blocker-fingerprint={fp_consent}",
                    ],
                )
            ai_status.command_approve_continuation(
                state,
                [
                    "ODP-CONT-MULTI-001",
                    "Target B2 only",
                    "2099-01-01T00:00:00Z",
                    "nonce-fp-b2",
                    f"--blocker-fingerprint={fp_b2}",
                ],
            )

        approval = task["human_continuation_approval"]
        self.assertEqual(approval["covered_blocker_refs"], [{"legacy_blocker_fingerprint": fp_b2}])
        self.assertIsNone(ai_status.continuation_approval_validation_error(task, approval, state=state))

        # Tampered multi-ref list is rejected by both validation and resolution.
        multi_approval = dict(
            approval,
            covered_blocker_refs=[
                {"legacy_blocker_fingerprint": fp_b1},
                {"legacy_blocker_fingerprint": fp_b2},
            ],
        )
        self.assertIn("multiple blockers", ai_status.continuation_approval_validation_error(task, multi_approval) or "")
        self.assertEqual(ai_status.resolve_continuation_covered_blockers(state, task, multi_approval, now=fixed_ts), 0)
        self.assertEqual([b["status"] for b in state["blockers"]], ["open", "open", "open"])

        # Valid single-ref permit resolves ONLY B2, leaving unclassified consent and B1 open.
        self.assertEqual(ai_status.resolve_continuation_covered_blockers(state, task, approval, now=fixed_ts), 1)
        self.assertEqual([b["status"] for b in state["blockers"]], ["open", "open", "resolved"])

    def test_prose_only_and_consumed_churn_markers_cannot_issue_continuation(self) -> None:
        fixed_ts = "2026-12-20T07:45:00Z"
        # Prose mentioning "review churn" alone without structured escalation fails closed.
        prose_only = self._task(
            id="ODP-CONT-PROSE-001",
            review_reopen_count=2,
            review_churn_escalated_at=None,
            review_churn_escalated_at_count=0,
            review_churn_reassigned_at_count=2,
            next="Review churn mentioned in prose only; waiting for client written consent.",
        )
        self.assertIn(
            "not escalated by review churn",
            ai_status.continuation_approval_gate_error(prose_only, state=self._state(prose_only)) or "",
        )
        # Already-consumed escalation leaving only an unclassified Human/Ops blocker fails closed.
        consumed_task = self._task(
            id="ODP-CONT-CONSUMED-001",
            review_reopen_count=4,
            review_churn_escalated_at="2026-12-20T05:00:00Z",
            review_churn_escalated_at_count=4,
            review_churn_reassigned_at_count=4,
            review_churn_continuation_consumed_at="2026-12-20T05:05:00Z",
            task_event_version=2,
            next="等待客戶書面同意",
        )
        consumed_state = self._state(consumed_task)
        consumed_state["blockers"] = [
            {
                "task_id": "ODP-CONT-CONSUMED-001",
                "owner": "Codex2",
                "waiting_for": "Human/Ops",
                "message": "等待客戶書面同意",
                "status": "open",
                "created_at": fixed_ts,
                "event_schema_version": 1,
                "event_id": "f" * 32,
                "event_version": 2,
            },
            {
                "task_id": "ODP-CONT-CONSUMED-001",
                "owner": "Codex2",
                "waiting_for": "Human/Ops",
                "kind": "review_churn",
                "message": "Escalated after review churn",
                "status": "resolved",
                "created_at": "2026-12-20T05:00:00Z",
                "resolved_at": "2026-12-20T05:05:00Z",
                "event_schema_version": 1,
                "event_id": "e" * 32,
                "event_version": 1,
            },
        ]
        self.assertIn(
            "already been consumed",
            ai_status.continuation_approval_gate_error(consumed_task, state=consumed_state) or "",
        )
        with mock.patch.dict(os.environ, {"AI_NAME": "Human/Ops"}, clear=False):
            with self.assertRaisesRegex(SystemExit, "already been consumed"):
                ai_status.command_approve_continuation(
                    consumed_state,
                    ["ODP-CONT-CONSUMED-001", "Try generic continuation", "2099-01-01T00:00:00Z", "nonce-consumed-gen"],
                )
            with self.assertRaisesRegex(SystemExit, "already been consumed"):
                ai_status.command_approve_continuation(
                    consumed_state,
                    [
                        "ODP-CONT-CONSUMED-001",
                        "Try targeted continuation",
                        "2099-01-01T00:00:00Z",
                        "nonce-consumed-tgt",
                        f"--event-id={'f' * 32}",
                        "--event-version=2",
                    ],
                )
        self.assertNotIn("human_continuation_approval", consumed_task)
        self.assertEqual(consumed_state["blockers"][0]["status"], "open")

    def test_staging_foundation_fixture_code_identifiers_do_not_trigger_hard_gate(self) -> None:
        """A1 fixture: ODP-STAGING-FOUNDATION-IAC-REMEDIATION-001 at 2026-09-17T23:27:08Z.

        The next prose contains code identifiers, file paths, key=value pairs, and CI job tokens
        (including 'deploy 相關 job 全 skipped' and 'build_sources_off_attestation').
        After stripping code identifiers, continuation_approval_gate_error must return None.
        """
        staging_next = (
            "【第 12 輪升級的實測紀錄：支撐 2026-09-17 continuation approval 的量測】本則記錄裁決所依據的實測，"
            "量測方式為 detached worktree（git worktree add --detach 97b97097），A/B 皆在同一份 scratch 複本進行，主 checkout 未被更動。\n\n"
            "■ 量測 1：受測集合從未被縮\n"
            "SOURCES_OFF_EGRESS_CONTRACT_FILES —— origin/dev = 6 項；PR head 97b97097 = 6 項，與 dev 逐字相同；4fc26c6a = 12 項。"
            "分支上改過該檔的 commit 依序為 fff9a7da、edc60cab（擴張為 12）、b04d70a2、9bbdaddb、ba696ab8（還原為 6 並加入條件式）。"
            "結論：12 項從未存在於 dev，ba696ab8 是還原自己先前的擴張，不是改動共用 gate 的受測集合。\n\n"
            "■ 量測 2：firewall 規則已搬入 module（條件式為承重結構）\n"
            "grep 'resource \"google_compute_firewall\"' 計數：origin/dev:infra/terraform/network.tf = 3；"
            "97b97097:infra/terraform/network.tf = 0；97b97097:infra/terraform/modules/runtime_foundation/network.tf = 3。\n"
            "A/B（uv run --frozen --python 3.12 pytest tests/release/）：\n"
            " - pristine HEAD 97b97097 → exit 0，0 筆失敗\n"
            " - 僅將 delivery_toolchain/release/release_manifest.py 換成 origin/dev 版 → exit 1，19 筆失敗\n"
            " - 首筆錯誤：tests/release/test_release_manifest.py:1503「network.tf: missing required firewall rule 'deny_all_egress'」\n"
            "注意：同一組還原在 check_release_gate_registry.py --json 是 exit 0、integrity_errors=[]。"
            "registry 檢查與 tests/release 量的不是同一件事，只跑一組會得到相反結論，兩組都要跑。\n\n"
            "■ 量測 3：三條路的實際代價（check_release_gate_registry.py --json）\n"
            " - HEAD 現況（6 項 + 條件式）：exit 0，integrity_errors=[]，candidate 596b9c9a，release_state=NO-GO\n"
            " - (b) 4fc26c6a 版 12 項 + 596b9c9a：exit 1，恰 2 筆，內容皆為 failed to read "
            "infra/terraform/modules/runtime_foundation/{database,main}.tf at candidate 596b9c9a。"
            "成因：596b9c9a 是 dev 上的 commit（Merge PR #1234），module 為本分支所建，要求它含有該檔結構上不可能成立。\n"
            " - (a) 12 項 + candidate 改綁 b1e9b57b：exit 1，10 筆——manifest.candidate_sha 不符，且 gate-0 至 gate-6 七個全部要求重新 attest。"
            "另查：b1e9b57b 是本分支 commit（「merge reviewed dev」），是 HEAD 的祖先但不是 dev 的祖先；"
            "前兩個 candidate ebc4fca5（Merge PR #1029）與 596b9c9a 皆為 dev commit，registry 的 candidate_ref 亦寫 refs/heads/dev。"
            "採用 (a) 等同讓 dev 的 release candidate 首次指向未合併分支，且該 registry 屬於已 done 的 "
            "ODP-DEV-CANDIDATE-GATE-RECONCILIATION-002（decision=no-go、7 gate 全 blocked、cleared_gates=[]）。\n"
            " - successor build run 34726258529 本身查證屬實：conclusion=success、event=workflow_dispatch、build job 成功、"
            "deploy 相關 job 全 skipped；b1e9b57b 當時的合約集合確為 12 項。採用與否是治理問題，不是證據問題。\n\n"
            "■ 量測 4：P1-3 的機制（不需 A/B，讀碼即可確認）\n"
            "compute_sources_off_egress_contract_digest 與 build_sources_off_attestation 的 proof_source 都直接疊代模組級常數 "
            "SOURCES_OFF_EGRESS_CONTRACT_FILES；ba696ab8 的條件式只加在 _sources_off_egress_contract_errors。"
            "故驗證時讀 module（fail-closed 正確），算 digest 時不讀 → 兩個 egress posture 不同的 candidate 得到相同 contract_digest。"
            "(c) 要補的就是這一段：release_manifest.py 內 6 個使用點（digest 的 candidate/local 兩分支、proof_source、讀取器白名單檢查、兩處 paths 組裝），"
            "以及 tests/release/test_build_release_handoff.py 與 tests/release/test_release_manifest.py 兩個直接 import 該常數的檔。"
            "被刪的 tests/release/test_foundation_egress_contract.py 在 4fc26c6a 為 94 行、9 個 test 函式。\n\n"
            "■ 範圍問題（本次裁決的核心）\n"
            "head vs origin/dev 動到的 forbidden_paths 檔案僅一個：delivery_toolchain/release/release_manifest.py。(a)(b)(c) 全都要繼續改它。"
            "module 抽取與該共用 gate 是同一件事的兩面，禁止改該檔等於禁止交付 module 抽取，而 module 抽取正是本 task 的交付物。"
            "owner 12 輪即卡在此夾縫。裁決已於 continuation approval 的 reason 中將該檔納入有效範圍。\n\n"
            "■ 維持通過的評價（reviewer 原判，本次不變更）\n"
            "foundation 本體：infra/ 自 4fc26c6a 逐位元未變、module 抽取、17 個 moved block 零替換、bootstrap backend 宣告、"
            "state bucket CMEK/versioning/retention/PAP/UBLA 與 IAM readback、quarantine 控制。"
            "acceptance 第 4 項 API/Web Direct VPC ALL_TRAFFIC live readback 仍 PENDING，receipt 誠實標示，非退回理由。"
        )
        task = self._task(
            id="ODP-STAGING-FOUNDATION-IAC-REMEDIATION-001",
            title="Extract runtime foundation terraform module",
            review_churn_escalated_at="2026-09-17T05:52:01Z",
            review_churn_escalated_at_count=12,
            next=staging_next,
        )
        self.assertIsNone(ai_status.continuation_approval_gate_error(task))

    def test_engineering_prose_without_structured_gate_allows_continuation(self) -> None:
        """P1 #4: next prose containing deployment/production/credential words does not block."""
        engineering_notes = (
            "No production deployment is required. Fix the regression before review.",
            "Credential parsing helper and authorization header unit tests need cleanup; signoff not involved.",
        )
        for idx, note_text in enumerate(engineering_notes):
            with self.subTest(mode="threshold", idx=idx):
                task = self._task(id=f"ODP-PROSE-THR-{idx}", next=note_text)
                state = self._state(task)
                self.assertIsNone(ai_status.continuation_approval_gate_error(task, state=state))
                with (
                    mock.patch.dict(os.environ, {"AI_NAME": "Human/Ops"}, clear=False),
                    mock.patch.object(ai_status, "append_log"),
                    mock.patch("sys.stdout", new_callable=io.StringIO),
                ):
                    ai_status.command_approve_continuation(
                        state,
                        [task["id"], "Engineering prose only", "2099-01-01T00:00:00Z", f"nonce-prose-thr-{idx}"],
                    )
                self.assertIsNone(
                    ai_status.continuation_approval_validation_error(
                        task, task["human_continuation_approval"], state=state
                    )
                )
            with self.subTest(mode="no_alt", idx=idx):
                task = self._task(
                    id=f"ODP-PROSE-NOALT-{idx}",
                    owner="Claude",
                    task_event_version=1,
                    review_reopen_count=4,
                    review_churn_escalated_at=None,
                    review_churn_escalated_at_count=0,
                    review_churn_reassigned_at_count=4,
                    review_churn_previous_owner="Claude",
                    review_churn_last_reassigned_at="2026-12-20T04:05:00Z",
                    review_reopen_history=[
                        {
                            "event_schema_version": 1,
                            "event_id": f"{idx + 1}" * 32,
                            "event_version": 1,
                            "count": 4,
                            "at": "2026-12-20T04:04:00Z",
                            "by": "Codex",
                            "owner": "Claude",
                            "message": "Regression in test",
                            "reason": "review_finding",
                            "category": "substantive_review",
                            "is_churn": True,
                        }
                    ],
                    next=note_text,
                )
                state = self._state(task)
                self.assertIsNone(ai_status.continuation_approval_gate_error(task, state=state))
                with (
                    mock.patch.dict(os.environ, {"AI_NAME": "Human/Ops"}, clear=False),
                    mock.patch.object(ai_status, "append_log"),
                    mock.patch("sys.stdout", new_callable=io.StringIO),
                ):
                    ai_status.command_approve_continuation(
                        state,
                        [task["id"], "Engineering prose only", "2099-01-01T00:00:00Z", f"nonce-prose-noalt-{idx}"],
                    )
                self.assertIsNone(
                    ai_status.continuation_approval_validation_error(
                        task, task["human_continuation_approval"], state=state
                    )
                )

    def test_structured_gates_open_blockers_and_invalid_provenance_fail_closed(self) -> None:
        """P1 #4: structured gates, independent Human/Ops blockers, and bad provenance remain blocked."""
        for field, value in (
            ("deployment_gate", True),
            ("production_gate", True),
            ("credentials_gate", True),
            ("credential_gate", True),
            ("external_data_gate", True),
            ("human_gate", True),
            ("requires_human_approval", True),
            ("human_required_roles", ["Ops"]),
            ("gate_status", "pending_human_release"),
            ("task_class", "human_gate"),
            ("non_dispatchable", True),
        ):
            with self.subTest(field=field):
                task = self._task(next="Pure review churn text.", **{field: value})
                self.assertIsNotNone(ai_status.continuation_approval_gate_error(task, state=self._state(task)))
        for blocker_kind in ("deployment", ""):
            with self.subTest(blocker_kind=blocker_kind):
                task = self._task(next="Pure review churn text.")
                state = self._state(task)
                state["blockers"] = [
                    {
                        "task_id": task["id"],
                        "owner": task["owner"],
                        "waiting_for": "Human/Ops",
                        "kind": blocker_kind,
                        "message": "Manual gate still open",
                        "status": "open",
                    }
                ]
                self.assertIsNotNone(ai_status.continuation_approval_gate_error(task, state=state))
        bad_prov = self._task(next="No production deployment is required.", blocker_provenance={"issued_by": "Codex"})
        self.assertIsNotNone(ai_status.continuation_approval_gate_error(bad_prov, state=self._state(bad_prov)))

    def test_same_second_legacy_receipt_coverage_and_ambiguous_legacy_blockers(self) -> None:
        """P1 #1 & #2 unit: same-second consumption coverage and refusal to batch-close legacy blockers."""
        t2 = "2026-12-20T02:05:00Z"
        t2_consumed = "2026-12-20T02:10:00Z"
        t4 = "2026-12-20T04:05:00Z"

        def _reopen(count: int, owner: str, ts: str, eid_char: str) -> dict[str, Any]:
            return {
                "event_schema_version": 1,
                "event_id": eid_char * 32,
                "event_version": count,
                "count": count,
                "at": ts,
                "by": "Codex",
                "owner": owner,
                "message": f"Round {count} finding",
                "reason": "review_finding",
                "category": "substantive_review",
                "is_churn": True,
            }

        v1_reopens = [
            _reopen(1, "Pi", "2026-12-20T01:00:00Z", "1"),
            _reopen(2, "Pi", t2, "2"),
            _reopen(3, "Claude", "2026-12-20T03:00:00Z", "3"),
            _reopen(4, "Claude", t4, "4"),
        ]
        consumed_r2 = {
            "approval_id": "apr-r2",
            "status": "consumed",
            "task_id": "ODP-SAME-SEC-001",
            "task_scope": "ODP-SAME-SEC-001",
            "scope": {"task_id": "ODP-SAME-SEC-001"},
            "issued_by": "Human/Ops",
            "issued_at": t2_consumed,
            "consumed_at": t2_consumed,
            "expires_at": "2099-01-01T00:00:00Z",
            "nonce": "nonce-r2-same-sec",
            "review_reopen_count": 2,
            "review_churn_escalated_at_count": 2,
            "review_churn_escalated_at": t2,
        }
        task = self._task(
            id="ODP-SAME-SEC-001",
            owner="Claude",
            reviewer="Codex",
            task_event_version=4,
            review_reopen_count=4,
            review_churn_escalated_at_count=2,
            review_churn_escalated_at=t2,
            review_churn_continuation_consumed_at=t2_consumed,
            human_continuation_approval_history=[consumed_r2],
            review_churn_reassigned_at_count=4,
            review_churn_previous_owner="Claude",
            review_churn_last_reassigned_at=t4,
            review_reopen_history=copy.deepcopy(v1_reopens),
            next="No production deployment is required. Fix the regression before review.",
        )
        state = self._state(task)
        legacy_receipt = {
            "approval_id": "apr-r4-same-sec",
            "approval_type": "human_ops_continuation",
            "blocker_authority_digest": ai_status.blocker_authority_digest(task),
            "blocker_provenance_id": None,
            "status": "issued",
            "task_id": "ODP-SAME-SEC-001",
            "task_scope": "ODP-SAME-SEC-001",
            "scope": {"task_id": "ODP-SAME-SEC-001"},
            "reason": "Same-second legacy round 4 continuation",
            "issued_by": "Human/Ops",
            "issued_at": t4,
            "expires_at": "2099-01-01T00:00:00Z",
            "nonce": "nonce-r4-same-sec",
            "review_reopen_count": 4,
            "review_churn_escalated_at_count": 2,
            "consumed_at": None,
            "consumed_by": None,
            "consumption_reason": None,
        }
        self.assertIsNone(
            ai_status.continuation_approval_validation_error(
                task, legacy_receipt, state=state, now=ai_status.parse_timestamp(t4)
            )
        )
        updates = ai_status.continuation_consumption_coverage_updates(task, legacy_receipt, state=state)
        self.assertEqual(updates["review_churn_reassigned_at_count"], 4)
        self.assertEqual(updates["review_churn_last_reassigned_at"], t4)
        self.assertEqual(updates["review_churn_previous_owner"], "Claude")
        self.assertEqual(
            updates["covered_reopen_refs"],
            [
                {"event_schema_version": 1, "event_id": r["event_id"], "event_version": r["event_version"]}
                for r in v1_reopens
            ],
        )
        archived = dict(legacy_receipt, status="consumed", consumed_at=t4, consumed_by="Orchestrator", **updates)
        task["human_continuation_approval_history"].append(archived)
        cov = ai_status.task_continuation_decision_coverage(task, "ODP-SAME-SEC-001", state=state)
        self.assertTrue(
            ai_status.continuation_decision_covers_event(
                cov,
                event_kind="reopen",
                event_id="4" * 32,
                event_version=4,
                is_churn_reopen=True,
                reopen_count=4,
                event_at=t4,
            )
        )
        self.assertFalse(
            ai_status.continuation_decision_covers_event(
                cov,
                event_kind="reopen",
                event_id="5" * 32,
                event_version=5,
                is_churn_reopen=True,
                reopen_count=5,
                event_at=t4,
            )
        )
        self.assertFalse(
            ai_status.continuation_decision_covers_event(
                cov,
                event_kind="note",
                event_id="6" * 32,
                event_version=5,
                is_churn_reopen=False,
                event_at=t4,
            )
        )

        # Threshold same-second legacy receipt also persists exact v1 covered_reopen_refs.
        thr_task = self._task(
            id="ODP-SAME-SEC-THR-001",
            owner="Claude",
            reviewer="Codex",
            task_event_version=2,
            review_reopen_count=2,
            review_churn_escalated_at_count=2,
            review_churn_escalated_at=t2,
            review_reopen_history=copy.deepcopy(v1_reopens[:2]),
        )
        thr_receipt = {
            "approval_id": "apr-thr-same-sec",
            "blocker_authority_digest": ai_status.blocker_authority_digest(thr_task),
            "blocker_provenance_id": None,
            "status": "issued",
            "task_id": thr_task["id"],
            "task_scope": thr_task["id"],
            "scope": {"task_id": thr_task["id"]},
            "issued_by": "Human/Ops",
            "issued_at": t2,
            "expires_at": "2099-01-01T00:00:00Z",
            "nonce": "nonce-thr-same-sec",
            "review_reopen_count": 2,
            "review_churn_escalated_at_count": 2,
        }
        thr_updates = ai_status.continuation_consumption_coverage_updates(
            thr_task, thr_receipt, state=self._state(thr_task)
        )
        self.assertEqual(thr_updates["review_churn_escalated_at"], t2)
        self.assertEqual(len(thr_updates["covered_reopen_refs"]), 2)
        # Un-digested + un-versioned synthetic receipt stays strict on same-second events:
        # strictly earlier round 1 (< t2) is kept, while same-second round 2 (== t2) is excluded.
        undigested_receipt = dict(thr_receipt, approval_id="apr-undigested")
        undigested_receipt.pop("blocker_authority_digest")
        undigested_updates = ai_status.continuation_consumption_coverage_updates(
            thr_task, undigested_receipt, state=self._state(thr_task)
        )
        self.assertEqual(
            undigested_updates["covered_reopen_refs"],
            [{"event_schema_version": 1, "event_id": "1" * 32, "event_version": 1}],
        )

        # P1 #2: Two open legacy review_churn blockers with no covered_blocker_refs must fail closed.
        b1 = {
            "task_id": "ODP-SAME-SEC-001",
            "owner": "Claude",
            "waiting_for": "Human/Ops",
            "kind": "review_churn",
            "message": "Review churn wait 1",
            "status": "open",
            "created_at": t2,
        }
        b2 = {
            "task_id": "ODP-SAME-SEC-001",
            "owner": "Claude",
            "waiting_for": "Human/Ops",
            "kind": "review_churn",
            "message": "Review churn wait 2",
            "status": "open",
            "created_at": t4,
        }
        two_blocker_state = self._state(task)
        two_blocker_state["blockers"] = [copy.deepcopy(b1), copy.deepcopy(b2)]
        self.assertIn(
            "multiple open review_churn",
            ai_status.continuation_approval_validation_error(
                task, legacy_receipt, state=two_blocker_state, now=ai_status.parse_timestamp(t4)
            )
            or "",
        )
        self.assertEqual(
            ai_status.resolve_continuation_covered_blockers(
                two_blocker_state, task, legacy_receipt, now=t4
            ),
            0,
        )
        self.assertEqual([b["status"] for b in two_blocker_state["blockers"]], ["open", "open"])

        # Single older round-2 blocker (created_at < no_alt_at) must stay open.
        older_state = self._state(task)
        older_state["blockers"] = [copy.deepcopy(b1)]
        self.assertEqual(
            ai_status.resolve_continuation_covered_blockers(older_state, task, legacy_receipt, now=t4),
            0,
        )
        self.assertEqual(older_state["blockers"][0]["status"], "open")

        # Single post-issue blocker (created_at > issued_at) must stay open.
        post_state = self._state(task)
        post_state["blockers"] = [dict(copy.deepcopy(b2), created_at="2026-12-20T04:05:01Z")]
        self.assertEqual(
            ai_status.resolve_continuation_covered_blockers(post_state, task, legacy_receipt, now=t4),
            0,
        )
        self.assertEqual(post_state["blockers"][0]["status"], "open")

        # Single unambiguous matching legacy review_churn blocker resolves cleanly.
        single_state = self._state(task)
        single_state["blockers"] = [copy.deepcopy(b2)]
        self.assertEqual(
            ai_status.resolve_continuation_covered_blockers(single_state, task, legacy_receipt, now=t4),
            1,
        )
        self.assertEqual(single_state["blockers"][0]["status"], "resolved")


class HistoricalClosemergeProvenanceTests(unittest.TestCase):
    """Closeout of work that merged before its evidence was cleaned up.

    Every fixture here is taken from live state on 2026-08-09, when the
    finalize lane held tasks whose work had demonstrably landed on ``dev``
    yet could not be finalized. The point of these tests is that the two
    reasons were reading defects, not missing delivery -- and that removing
    them does not create a way to finalize something unmerged.
    """

    TASK_ID = "ODP-ORCH-WORKTREE-BASE-ADVANCE-LIVE-ROLLOUT-001"
    BRANCH = f"task/{TASK_ID}"
    APPROVED_HEAD = "cc560e00ee5f268dc595150e1221c7f15b86ffa1"
    DEV_MERGE_COMMIT = "8227d0d923bc2b456970e6af2a2ccd809e6bd6cb"
    MAIN_MERGE_COMMIT = "574dde52b56992b5088aedc74332e2e90fb40b44"
    REPOSITORY = "alfloop-dev/odayplus"

    def pr_575_into_dev(self) -> dict[str, object]:
        """The task PR. Its rollup still carries the ``product`` run that failed."""

        return {
            "number": 575,
            "state": "MERGED",
            "headRefOid": self.APPROVED_HEAD,
            "headRefName": self.BRANCH,
            "baseRefName": "dev",
            "mergedAt": "2026-08-07T01:26:54Z",
            "mergeCommit": {"oid": self.DEV_MERGE_COMMIT},
            "url": "https://github.com/alfloop-dev/odayplus/pull/575",
            "statusCheckRollup": [
                {
                    "__typename": "CheckRun",
                    "name": "product",
                    "workflowName": "CI",
                    "status": "COMPLETED",
                    "conclusion": "FAILURE",
                    "startedAt": "2026-08-04T06:21:34Z",
                    "completedAt": "2026-08-04T06:31:02Z",
                },
                {
                    "__typename": "CheckRun",
                    "name": "product",
                    "workflowName": "CI",
                    "status": "COMPLETED",
                    "conclusion": "SUCCESS",
                    "startedAt": "2026-08-06T22:10:04Z",
                    "completedAt": "2026-08-06T22:19:41Z",
                },
                {
                    "__typename": "CheckRun",
                    "name": "orchestrator",
                    "workflowName": "CI",
                    "status": "COMPLETED",
                    "conclusion": "SUCCESS",
                    "startedAt": "2026-08-06T22:10:04Z",
                    "completedAt": "2026-08-06T22:12:27Z",
                },
                {
                    "__typename": "StatusContext",
                    "context": "task-review-gate",
                    "state": "SUCCESS",
                    "startedAt": "2026-08-06T22:24:34Z",
                },
            ],
        }

    def pr_617_into_main(self) -> dict[str, object]:
        """The ReviewBus PR: same branch, same head, merged later, wrong base."""

        return {
            "number": 617,
            "state": "MERGED",
            "headRefOid": self.APPROVED_HEAD,
            "headRefName": self.BRANCH,
            "baseRefName": "main",
            "mergedAt": "2026-08-07T12:25:14Z",
            "mergeCommit": {"oid": self.MAIN_MERGE_COMMIT},
            "url": "https://github.com/alfloop-dev/odayplus/pull/617",
            "statusCheckRollup": [],
        }

    # -- stale rollup ----------------------------------------------------

    def test_rerun_supersedes_the_earlier_red_run_of_the_same_check(self) -> None:
        latest, superseded = ai_status.latest_status_check_runs(
            self.pr_575_into_dev()["statusCheckRollup"]
        )

        self.assertEqual(
            [(c["name"] if "name" in c else c["context"], c.get("conclusion") or c.get("state")) for c in latest],
            [("product", "SUCCESS"), ("orchestrator", "SUCCESS"), ("task-review-gate", "SUCCESS")],
        )
        self.assertEqual([c["conclusion"] for c in superseded], ["FAILURE"])

    def test_stale_red_run_no_longer_blocks_a_merged_pr_but_stays_on_record(self) -> None:
        checks = ai_status.normalized_green_pr_checks(self.pr_575_into_dev())

        by_name = [(check["name"], check["conclusion"], check.get("superseded", False)) for check in checks]
        self.assertIn(("product", "SUCCESS", False), by_name)
        self.assertIn(("product", "FAILURE", True), by_name)

    def test_latest_run_still_decides_when_it_is_the_red_one(self) -> None:
        """Collapsing to the newest run is not a way to bury a current failure."""

        pr_status = self.pr_575_into_dev()
        rollup = pr_status["statusCheckRollup"]
        rollup[1]["conclusion"] = "FAILURE"
        rollup[0]["conclusion"] = "SUCCESS"

        with self.assertRaisesRegex(SystemExit, r"CI is not green.*product"):
            ai_status.normalized_green_pr_checks(pr_status)

    def test_untimestamped_runs_fall_back_to_rollup_order(self) -> None:
        rollup = [
            {"__typename": "CheckRun", "name": "product", "status": "COMPLETED", "conclusion": "SUCCESS"},
            {"__typename": "CheckRun", "name": "product", "status": "COMPLETED", "conclusion": "FAILURE"},
        ]
        latest, superseded = ai_status.latest_status_check_runs(rollup)

        self.assertEqual([c["conclusion"] for c in latest], ["FAILURE"])
        self.assertEqual([c["conclusion"] for c in superseded], ["SUCCESS"])

    def test_a_timestamped_run_outranks_one_with_no_timestamps(self) -> None:
        rollup = [
            {
                "__typename": "CheckRun",
                "name": "product",
                "status": "COMPLETED",
                "conclusion": "SUCCESS",
                "completedAt": "2026-08-06T22:19:41Z",
            },
            {"__typename": "CheckRun", "name": "product", "status": "COMPLETED", "conclusion": "FAILURE"},
        ]
        latest, _ = ai_status.latest_status_check_runs(rollup)

        self.assertEqual([c["conclusion"] for c in latest], ["SUCCESS"])

    def test_re_run_of_a_different_workflow_is_not_treated_as_the_same_check(self) -> None:
        rollup = [
            {
                "__typename": "CheckRun",
                "name": "product",
                "workflowName": "CI",
                "status": "COMPLETED",
                "conclusion": "FAILURE",
                "completedAt": "2026-08-06T22:19:41Z",
            },
            {
                "__typename": "CheckRun",
                "name": "product",
                "workflowName": "Nightly",
                "status": "COMPLETED",
                "conclusion": "SUCCESS",
                "completedAt": "2026-08-07T22:19:41Z",
            },
        ]
        with self.assertRaisesRegex(SystemExit, "CI is not green"):
            ai_status.normalized_green_pr_checks({"statusCheckRollup": rollup})

    # -- zero-timestamp sentinel -----------------------------------------

    def rerun_in_progress_over_an_older_success(self) -> list[dict[str, object]]:
        """The `gh pr view --json statusCheckRollup` shape for a running re-run.

        Verbatim field set, including the two details `gh` emits that a
        hand-written fixture omits: `conclusion` is the empty string rather than
        absent, and `completedAt` is Go's zero time rather than absent.
        """

        return [
            {
                "__typename": "CheckRun",
                "name": "product",
                "workflowName": "CI",
                "status": "COMPLETED",
                "conclusion": "SUCCESS",
                "startedAt": "2026-08-06T22:10:04Z",
                "completedAt": "2026-08-06T22:19:41Z",
                "detailsUrl": "https://github.com/alfloop-dev/odayplus/actions/runs/1/job/1",
            },
            {
                "__typename": "CheckRun",
                "name": "product",
                "workflowName": "CI",
                "status": "IN_PROGRESS",
                "conclusion": "",
                "startedAt": "2026-08-09T13:02:11Z",
                "completedAt": "0001-01-01T00:00:00Z",
                "detailsUrl": "https://github.com/alfloop-dev/odayplus/actions/runs/2/job/2",
            },
        ]

    def test_a_running_rerun_supersedes_the_success_it_was_started_to_replace(self) -> None:
        """The zero `completedAt` must not sort the running re-run into the past."""

        latest, superseded = ai_status.latest_status_check_runs(
            self.rerun_in_progress_over_an_older_success()
        )

        self.assertEqual([check["status"] for check in latest], ["IN_PROGRESS"])
        self.assertEqual([check["conclusion"] for check in superseded], ["SUCCESS"])

    def test_an_older_success_cannot_green_a_pr_whose_rerun_is_still_running(self) -> None:
        """Fail closed: unfinished is not green, however old the passing run is."""

        with self.assertRaisesRegex(SystemExit, r"CI is not green.*pending checks: product"):
            ai_status.normalized_green_pr_checks(
                {"statusCheckRollup": self.rerun_in_progress_over_an_older_success()}
            )

    def test_zero_completed_at_falls_back_to_started_at_not_to_no_timestamp(self) -> None:
        """A sentinel means "unfinished", so the entry still ranks by its start."""

        self.assertEqual(
            ai_status.status_check_timestamp(
                {"startedAt": "2026-08-09T13:02:11Z", "completedAt": "0001-01-01T00:00:00Z"}
            ),
            "2026-08-09T13:02:11Z",
        )
        self.assertEqual(
            ai_status.status_check_timestamp(
                {"startedAt": "0001-01-01T00:00:00Z", "completedAt": "0001-01-01T00:00:00Z"}
            ),
            "",
        )

    def test_a_queued_rerun_with_no_real_timestamp_still_wins_on_rollup_order(self) -> None:
        """`gh` zeroes both stamps on a queued run; order is then all that is left.

        GitHub appends re-runs, so the later entry is the newer one -- and it is
        unfinished, which must read as pending rather than as the earlier pass.
        """

        rollup = [
            {
                "__typename": "CheckRun",
                "name": "product",
                "workflowName": "CI",
                "status": "COMPLETED",
                "conclusion": "SUCCESS",
                "startedAt": "0001-01-01T00:00:00Z",
                "completedAt": "0001-01-01T00:00:00Z",
            },
            {
                "__typename": "CheckRun",
                "name": "product",
                "workflowName": "CI",
                "status": "QUEUED",
                "conclusion": "",
                "startedAt": "0001-01-01T00:00:00Z",
                "completedAt": "0001-01-01T00:00:00Z",
            },
        ]

        latest, _ = ai_status.latest_status_check_runs(rollup)

        self.assertEqual([check["status"] for check in latest], ["QUEUED"])

    # -- provenance selection --------------------------------------------

    def test_dev_merge_is_selected_over_the_later_main_merge(self) -> None:
        selected = ai_status.select_merged_pull_request(
            [self.pr_617_into_main(), self.pr_575_into_dev()],
            branch=self.BRANCH,
            base_branch="dev",
            head_sha=self.APPROVED_HEAD,
        )

        self.assertEqual(selected["number"], 575)

    def test_no_candidate_matches_when_the_approved_head_never_merged(self) -> None:
        """ODP-ORCH-REBASE-HEAD-LIVENESS-001: merged, but at an earlier head."""

        merged_at_other_head = self.pr_575_into_dev()
        merged_at_other_head["headRefOid"] = "cdc5e5b68590a6b864455cadc9e1d12660876cbf"

        self.assertIsNone(
            ai_status.select_merged_pull_request(
                [merged_at_other_head],
                branch=self.BRANCH,
                base_branch="dev",
                head_sha=self.APPROVED_HEAD,
            )
        )

    def test_selection_rejects_open_wrong_base_and_wrong_branch_candidates(self) -> None:
        cases = {
            "open": {"state": "OPEN"},
            "wrong-base": {"baseRefName": "main"},
            "wrong-branch": {"headRefName": "task/OTHER-001"},
            "no-merge-time": {"mergedAt": ""},
            "no-merge-commit": {"mergeCommit": None},
        }
        for label, mutation in cases.items():
            with self.subTest(label=label):
                candidate = self.pr_575_into_dev()
                candidate.update(mutation)
                self.assertIsNone(
                    ai_status.select_merged_pull_request(
                        [candidate],
                        branch=self.BRANCH,
                        base_branch="dev",
                        head_sha=self.APPROVED_HEAD,
                    )
                )

    def test_two_merge_commits_for_one_head_are_ambiguous_and_fail_closed(self) -> None:
        duplicate = self.pr_575_into_dev()
        duplicate["number"] = 999
        duplicate["mergeCommit"] = {"oid": "f" * 40}

        with self.assertRaisesRegex(SystemExit, "ambiguous merge provenance"):
            ai_status.select_merged_pull_request(
                [self.pr_575_into_dev(), duplicate],
                branch=self.BRANCH,
                base_branch="dev",
                head_sha=self.APPROVED_HEAD,
            )

    def test_lookup_asks_for_every_pr_on_the_branch_before_choosing(self) -> None:
        calls: list[list[str]] = []

        def fake_list(args: list[str], **kwargs: object) -> list[dict[str, object]]:
            calls.append(args)
            return [self.pr_617_into_main(), self.pr_575_into_dev()]

        with (
            mock.patch.object(ai_status, "run_gh_json_list_command", side_effect=fake_list),
            mock.patch.object(ai_status, "run_gh_json_command", return_value=self.pr_617_into_main()),
        ):
            pr_status = ai_status.pull_request_status_for_branch(
                Path("/repo"),
                self.BRANCH,
                self.REPOSITORY,
                base_branch="dev",
                head_sha=self.APPROVED_HEAD,
            )

        self.assertEqual(pr_status["number"], 575)
        self.assertIn("--state", calls[0])
        self.assertIn("all", calls[0])

    def test_lookup_without_a_target_keeps_the_historical_recency_behaviour(self) -> None:
        with (
            mock.patch.object(ai_status, "run_gh_json_list_command", return_value=[]),
            mock.patch.object(ai_status, "run_gh_json_command", return_value=self.pr_617_into_main()),
        ):
            pr_status = ai_status.pull_request_status_for_branch(
                Path("/repo"), self.BRANCH, self.REPOSITORY
            )

        self.assertEqual(pr_status["number"], 617)

    # -- absent delivery checkout ----------------------------------------

    def worktree_listing(self, *, include_task: bool) -> str:
        listing = (
            "worktree /home/lupin/oday-plus-supervisor-live\n"
            "HEAD e496be62c47c45d758681b8a4d3abfae16f1c96d\n"
            "branch refs/heads/dev\n\n"
        )
        if include_task:
            listing += (
                "worktree /tmp/task-owned-checkout\n"
                f"HEAD {self.APPROVED_HEAD}\n"
                f"branch refs/heads/{self.BRANCH}\n\n"
            )
        return listing

    def resolve_with_worktrees(self, listing: str) -> dict[str, object]:
        def fake_git(args: list[str], **kwargs: object) -> str:
            if args == ["rev-parse", "--abbrev-ref", "HEAD"]:
                return "dev"
            if args == ["worktree", "list", "--porcelain"]:
                return listing
            raise AssertionError(f"unexpected git command: {args}")

        with mock.patch.object(ai_status, "run_git_command", side_effect=fake_git):
            return ai_status.resolve_task_delivery_checkout(
                Path("/home/lupin/oday-plus-supervisor-live"), self.TASK_ID
            )

    def test_absent_checkout_is_reported_not_raised(self) -> None:
        resolved = self.resolve_with_worktrees(self.worktree_listing(include_task=False))

        self.assertFalse(resolved["present"])
        self.assertEqual(resolved["branch"], self.BRANCH)
        self.assertEqual(resolved["checkout"], Path("/home/lupin/oday-plus-supervisor-live"))

    def test_two_task_checkouts_remain_ambiguous_and_fail_closed(self) -> None:
        listing = self.worktree_listing(include_task=True) + (
            "worktree /tmp/second-task-checkout\n"
            f"HEAD {self.APPROVED_HEAD}\n"
            f"branch refs/heads/{self.BRANCH}\n\n"
        )
        with self.assertRaisesRegex(SystemExit, "expected exactly one task-owned delivery"):
            self.resolve_with_worktrees(listing)

    def test_legacy_helper_still_raises_on_an_absent_checkout(self) -> None:
        """`task_delivery_checkout` keeps its contract for callers that need one."""

        def fake_git(args: list[str], **kwargs: object) -> str:
            if args == ["rev-parse", "--abbrev-ref", "HEAD"]:
                return "dev"
            if args == ["worktree", "list", "--porcelain"]:
                return self.worktree_listing(include_task=False)
            raise AssertionError(f"unexpected git command: {args}")

        with mock.patch.object(ai_status, "run_git_command", side_effect=fake_git):
            with self.assertRaisesRegex(SystemExit, "found 0"):
                ai_status.task_delivery_checkout(Path("/home/lupin/oday-plus-supervisor-live"), self.TASK_ID)

    def task(self) -> dict[str, object]:
        return {
            "id": self.TASK_ID,
            "owner": "Antigravity2",
            "reviewer": "Codex2",
            "status": "review_approved",
            "approved_head": self.APPROVED_HEAD,
            "artifacts": [],
        }

    def collect_without_checkout(
        self,
        *,
        approved_head_present: bool = True,
        pr_status: dict[str, object] | None = None,
    ) -> dict[str, object]:
        def fake_git(args: list[str], **kwargs: object) -> str:
            responses = {
                ("show", "-s", "--format=%s", self.APPROVED_HEAD): f"{self.TASK_ID}: land base advance",
                ("show", "-s", "--format=%b", self.APPROVED_HEAD): (
                    f"LLM-Agent: Antigravity2\nTask-ID: {self.TASK_ID}\nReviewer: Codex2\n"
                ),
                ("show", "-s", "--format=%an", self.APPROVED_HEAD): "Antigravity2",
                ("show", "-s", "--format=%ae", self.APPROVED_HEAD): "antigravity2@example.com",
                ("remote",): "origin",
                ("fetch", "origin", "dev"): "",
                ("rev-parse", "--verify", "origin/dev"): "dev-tip",
            }
            key = tuple(args)
            if key not in responses:
                raise AssertionError(f"unexpected git command: {args}")
            return responses[key]

        def fake_succeeds(args: list[str], **kwargs: object) -> bool:
            if args == ["cat-file", "-e", f"{self.APPROVED_HEAD}^{{commit}}"]:
                return approved_head_present
            if args == ["merge-base", "--is-ancestor", self.APPROVED_HEAD, "origin/dev"]:
                return True
            if args == ["merge-base", "--is-ancestor", self.DEV_MERGE_COMMIT, "origin/dev"]:
                return True
            if args == ["merge-base", "--is-ancestor", self.MAIN_MERGE_COMMIT, "origin/dev"]:
                return False
            raise AssertionError(f"unexpected git check: {args}")

        with (
            mock.patch.object(
                ai_status,
                "resolve_task_delivery_checkout",
                return_value={
                    "checkout": Path("/home/lupin/oday-plus-supervisor-live"),
                    "branch": self.BRANCH,
                    "present": False,
                },
            ),
            mock.patch.object(ai_status, "run_git_command", side_effect=fake_git),
            mock.patch.object(ai_status, "git_command_succeeds", side_effect=fake_succeeds),
            mock.patch.object(
                ai_status,
                "pull_request_status_for_branch",
                return_value=self.pr_575_into_dev() if pr_status is None else pr_status,
            ),
            mock.patch.object(ai_status, "repository_slug", return_value=self.REPOSITORY),
            mock.patch.object(ai_status, "git_remote_repository_slug", return_value=self.REPOSITORY),
        ):
            return ai_status.collect_done_delivery_metadata(
                self.task(), "Antigravity2", approved_head=self.APPROVED_HEAD
            )

    def test_a_cleaned_up_checkout_finalizes_from_merged_pr_provenance_alone(self) -> None:
        delivery = self.collect_without_checkout()

        self.assertFalse(delivery["task_checkout_present"])
        self.assertEqual(delivery["provenance_mode"], "merged_pr_without_task_checkout")
        self.assertTrue(delivery["merge_verified_via_pr"])
        self.assertEqual(delivery["pull_request"]["number"], 575)
        self.assertEqual(delivery["verified_head"], self.APPROVED_HEAD)

    def test_absent_checkout_records_what_it_could_not_observe(self) -> None:
        """Skipped gates are reported as unevaluated, never as passed."""

        delivery = self.collect_without_checkout()

        self.assertIsNone(delivery["git_clean"])
        self.assertFalse(delivery["git_clean_evaluated"])
        self.assertEqual(delivery["push_status"], "no_task_checkout")
        self.assertIsNone(delivery["upstream"])

    def test_absent_checkout_fails_closed_when_the_approved_head_is_gone(self) -> None:
        with self.assertRaisesRegex(SystemExit, "is not present in"):
            self.collect_without_checkout(approved_head_present=False)

    def test_absent_checkout_fails_closed_when_the_pr_does_not_prove_delivery(self) -> None:
        with self.assertRaisesRegex(SystemExit, "immutable approved-head PR provenance"):
            self.collect_without_checkout(pr_status=self.pr_617_into_main())

    def test_absent_checkout_is_not_a_route_around_the_merged_pr_gate(self) -> None:
        """The one gate this path relies on cannot be switched off from the environment.

        With no checkout, the merged-PR gate is the *only* remaining evidence:
        the working-tree and push-status gates have nothing to read. A config
        that turned it off would leave the path verifying nothing at all.
        """

        disabled = {
            "TASK_REQUIRE_MERGED_PR": "false",
            "TASK_REQUIRE_GIT_CLEAN": "false",
            "TASK_REQUIRE_COMMIT_HASH": "false",
        }
        with mock.patch.dict(os.environ, disabled, clear=False):
            with self.assertRaisesRegex(SystemExit, "immutable approved-head PR provenance"):
                self.collect_without_checkout(pr_status=self.pr_617_into_main())


class StaleTaskCheckoutFinalizeTests(unittest.TestCase):
    """Closeout when a superseded checkout of the same task branch survives.

    A reassigned, restarted or helper-claimed lane can leave an older checkout of
    `task/<ID>` behind in the configured repository. Finalize reads the task
    checkout's HEAD as the task's delivery head, and only ever had a
    carry-forward path for a HEAD *ahead* of the approved commit. A HEAD behind
    it read as "the wrong head", so a task whose exact approved head had already
    merged could not be closed out at all.

    A behind checkout is history, not a second delivery: it holds a prefix of the
    reviewed line. These tests pin that it is read that way, and that doing so
    does not open a route past the wrong-head or unmerged gates.
    """

    TASK_ID = "ODP-ORCH-FINALIZE-STALE-WORKTREE-001"
    BRANCH = f"task/{TASK_ID}"
    APPROVED_HEAD = "3f0b1c9d5a8e47b26c1d0f9a4e7b2c8d16a5f309"
    # The anchor commit the superseded lane stopped on: an ancestor of the head
    # the reviewer went on to approve.
    STALE_HEAD = "9c2e4a17b0d38f5619a7c4e2b8d0f36a5c1e9407"
    # Not an ancestor of anything: a different line of work on the same name.
    DIVERGED_HEAD = "7d41e8b2609fa35c1d8e074b2a9c6f3018de52ab"
    MERGE_COMMIT = "5a7d2f81c93e64b0a8f1d7c2e5b394086af1cd23"
    REPOSITORY = "alfloop-dev/odayplus"
    STALE_CHECKOUT = Path("/tmp/pantheon-worker-worktrees/stale-lane")
    LIVE_ROOT = Path("/home/lupin/oday-plus-supervisor-live")

    # Verbs that would rewrite the branch or the working tree. `merge-base` and
    # `fetch` are reads; everything below changes something.
    MUTATING_GIT_VERBS = {
        "reset", "rebase", "checkout", "switch", "branch", "push", "merge",
        "commit", "cherry-pick", "revert", "restore", "clean", "stash",
        "update-ref", "worktree", "am", "apply",
    }

    def task(self) -> dict[str, object]:
        return {
            "id": self.TASK_ID,
            "owner": "Claude",
            "reviewer": "Antigravity3",
            "status": "review_approved",
            "approved_head": self.APPROVED_HEAD,
            "artifacts": [],
        }

    def merged_pr(self) -> dict[str, object]:
        return {
            "number": 812,
            "state": "MERGED",
            "headRefOid": self.APPROVED_HEAD,
            "headRefName": self.BRANCH,
            "baseRefName": "dev",
            "mergedAt": "2026-08-11T09:14:02Z",
            "mergeCommit": {"oid": self.MERGE_COMMIT},
            "url": "https://github.com/alfloop-dev/odayplus/pull/812",
            "statusCheckRollup": [
                {"__typename": "CheckRun", "name": "orchestrator", "status": "COMPLETED", "conclusion": "SUCCESS"},
                {"__typename": "StatusContext", "context": "task-review-gate", "state": "SUCCESS"},
            ],
        }

    def collect_with_stale_checkout(
        self,
        *,
        checkout_head: str | None = None,
        approved_head_present: bool = True,
        pr_status: dict[str, object] | None = None,
        porcelain: str = "",
        commands: list[list[str]] | None = None,
    ) -> dict[str, object]:
        head = checkout_head or self.STALE_HEAD
        seen = commands if commands is not None else []

        def fake_git(args: list[str], **kwargs: object) -> str:
            seen.append(args)
            responses = {
                ("rev-parse", "HEAD"): head,
                ("show", "-s", "--format=%s", self.APPROVED_HEAD): f"{self.TASK_ID}: seal stale-worktree finalize",
                ("show", "-s", "--format=%b", self.APPROVED_HEAD): (
                    f"LLM-Agent: Claude\nTask-ID: {self.TASK_ID}\nReviewer: Antigravity3\n"
                ),
                ("show", "-s", "--format=%an", self.APPROVED_HEAD): "Claude",
                ("show", "-s", "--format=%ae", self.APPROVED_HEAD): "claude@example.com",
                ("status", "--porcelain", "--untracked-files=all"): porcelain,
                ("remote",): "origin",
                # The task branch's remote ref is deleted when its PR merges.
                ("rev-parse", "--abbrev-ref", "--symbolic-full-name", "@{upstream}"): "",
                ("fetch", "origin", "dev"): "",
                ("rev-parse", "--verify", "origin/dev"): "dev-tip",
            }
            key = tuple(args)
            if key not in responses:
                raise AssertionError(f"unexpected git command: {args}")
            return responses[key]

        def fake_succeeds(args: list[str], **kwargs: object) -> bool:
            seen.append(args)
            if args == ["cat-file", "-e", f"{self.APPROVED_HEAD}^{{commit}}"]:
                return approved_head_present
            if args == ["merge-base", "--is-ancestor", head, self.APPROVED_HEAD]:
                return head == self.STALE_HEAD
            if args == ["merge-base", "--is-ancestor", self.APPROVED_HEAD, "origin/dev"]:
                return False
            if args == ["merge-base", "--is-ancestor", self.MERGE_COMMIT, "origin/dev"]:
                return True
            raise AssertionError(f"unexpected git check: {args}")

        with (
            mock.patch.object(
                ai_status,
                "resolve_task_delivery_checkout",
                return_value={"checkout": self.STALE_CHECKOUT, "branch": self.BRANCH, "present": True},
            ),
            # The advance path is exercised by its own tests; here it is only the
            # first of the two carry-forward paths and it never applies to a HEAD
            # that is behind, so hold it at False and test the second one.
            mock.patch.object(ai_status, "is_approved_head_satisfied", return_value=False),
            mock.patch.object(ai_status, "run_git_command", side_effect=fake_git),
            mock.patch.object(ai_status, "git_command_succeeds", side_effect=fake_succeeds),
            mock.patch.object(
                ai_status,
                "pull_request_status_for_branch",
                return_value=self.merged_pr() if pr_status is None else pr_status,
            ),
            mock.patch.object(ai_status, "repository_slug", return_value=self.REPOSITORY),
            mock.patch.object(ai_status, "git_remote_repository_slug", return_value=self.REPOSITORY),
        ):
            return ai_status.collect_done_delivery_metadata(
                self.task(), "Claude", approved_head=self.APPROVED_HEAD
            )

    # -- the behind checkout stops blocking ------------------------------

    def test_a_behind_checkout_finalizes_from_the_exact_merged_approved_head(self) -> None:
        delivery = self.collect_with_stale_checkout()

        self.assertTrue(delivery["stale_task_checkout"])
        self.assertEqual(delivery["provenance_mode"], "merged_pr_with_stale_task_checkout")
        self.assertEqual(delivery["stale_checkout_head"], self.STALE_HEAD)
        self.assertEqual(delivery["verified_head"], self.APPROVED_HEAD)
        self.assertEqual(delivery["approved_head"], self.APPROVED_HEAD)
        self.assertTrue(delivery["merge_verified_via_pr"])
        self.assertEqual(delivery["pull_request"]["head_sha"], self.APPROVED_HEAD)

    def test_done_accepts_the_delivery_a_behind_checkout_produced(self) -> None:
        """The collector's answer has to survive `command_done`'s own freeze check."""

        state = {
            "agents": [],
            "tasks": [dict(self.task(), owner="Claude")],
            "handoffs": [],
            "blockers": [],
        }
        registered_actor = {"AI_NAME": "Claude", "AI_STATUS_EXTRA_AGENTS": "Claude,Antigravity3"}
        delivery = self.collect_with_stale_checkout()

        with (
            mock.patch.dict(os.environ, registered_actor, clear=False),
            mock.patch.object(ai_status, "collect_done_delivery_metadata", return_value=delivery),
            mock.patch.object(ai_status, "archive_task_snapshot", return_value={"task_id": self.TASK_ID}),
            mock.patch.object(ai_status, "append_log"),
        ):
            ai_status.command_done(state, [self.TASK_ID, "closed out from merged PR 812"])

        self.assertEqual(state["tasks"], [])

    def test_the_superseded_tree_is_read_but_never_rewritten(self) -> None:
        """No reset, rebase or branch move: finalize stays read-only on the branch."""

        commands: list[list[str]] = []
        self.collect_with_stale_checkout(commands=commands)

        mutating = [args for args in commands if args and args[0] in self.MUTATING_GIT_VERBS]
        self.assertEqual(mutating, [])
        self.assertIn(["rev-parse", "HEAD"], commands)

    def test_uncommitted_work_in_the_superseded_tree_is_recorded_not_gated(self) -> None:
        """Those edits sit on a commit the PR already merged past; they cannot ship."""

        delivery = self.collect_with_stale_checkout(porcelain=" M scripts/ai_status.py\n?? notes.txt")

        self.assertIsNone(delivery["git_clean"])
        self.assertFalse(delivery["git_clean_evaluated"])
        self.assertEqual(
            delivery["git_clean_skip_reason"],
            "task-owned delivery checkout is behind the reviewer-approved head",
        )
        self.assertEqual(delivery["stale_checkout_dirty_entry_count"], 2)

    # -- and nothing else got easier -------------------------------------

    def test_a_diverged_checkout_is_still_the_wrong_head(self) -> None:
        with self.assertRaisesRegex(SystemExit, "differs from reviewer-approved head"):
            self.collect_with_stale_checkout(checkout_head=self.DIVERGED_HEAD)

    def test_a_behind_checkout_still_fails_closed_on_an_unmerged_pr(self) -> None:
        open_pr = self.merged_pr()
        open_pr.update({"state": "OPEN", "mergedAt": "", "mergeCommit": None})

        with self.assertRaisesRegex(SystemExit, "immutable approved-head PR provenance"):
            self.collect_with_stale_checkout(pr_status=open_pr)

    def test_a_behind_checkout_still_fails_closed_on_a_pr_merged_at_another_head(self) -> None:
        moved = self.merged_pr()
        moved["headRefOid"] = self.DIVERGED_HEAD

        with self.assertRaisesRegex(SystemExit, "immutable approved-head PR provenance"):
            self.collect_with_stale_checkout(pr_status=moved)

    def test_behind_is_not_claimed_when_the_approved_commit_is_not_here(self) -> None:
        """Ancestry that cannot be checked is not ancestry that passed."""

        with self.assertRaisesRegex(SystemExit, "differs from reviewer-approved head"):
            self.collect_with_stale_checkout(approved_head_present=False)

    def test_a_behind_checkout_is_not_a_route_around_the_merged_pr_gate(self) -> None:
        disabled = {
            "TASK_REQUIRE_MERGED_PR": "false",
            "TASK_REQUIRE_GIT_CLEAN": "false",
            "TASK_REQUIRE_COMMIT_HASH": "false",
        }
        open_pr = self.merged_pr()
        open_pr.update({"state": "OPEN", "mergedAt": "", "mergeCommit": None})

        with mock.patch.dict(os.environ, disabled, clear=False):
            with self.assertRaisesRegex(SystemExit, "immutable approved-head PR provenance"):
                self.collect_with_stale_checkout(pr_status=open_pr)

    # -- selection among coexisting checkouts ----------------------------

    def worktree_listing(self, *heads: tuple[str, str]) -> str:
        listing = (
            f"worktree {self.LIVE_ROOT}\n"
            "HEAD e496be62c47c45d758681b8a4d3abfae16f1c96d\n"
            "branch refs/heads/dev\n\n"
        )
        for path, head in heads:
            listing += f"worktree {path}\nHEAD {head}\nbranch refs/heads/{self.BRANCH}\n\n"
        return listing

    def resolve(self, listing: str, *, approved_head: str | None = None) -> dict[str, object]:
        def fake_git(args: list[str], **kwargs: object) -> str:
            if args == ["rev-parse", "--abbrev-ref", "HEAD"]:
                return "dev"
            if args == ["worktree", "list", "--porcelain"]:
                return listing
            raise AssertionError(f"unexpected git command: {args}")

        def fake_succeeds(args: list[str], **kwargs: object) -> bool:
            if args == ["merge-base", "--is-ancestor", self.STALE_HEAD, self.APPROVED_HEAD]:
                return True
            if args == ["merge-base", "--is-ancestor", self.DIVERGED_HEAD, self.APPROVED_HEAD]:
                return False
            raise AssertionError(f"unexpected git check: {args}")

        with (
            mock.patch.object(ai_status, "run_git_command", side_effect=fake_git),
            mock.patch.object(ai_status, "git_command_succeeds", side_effect=fake_succeeds),
        ):
            return ai_status.resolve_task_delivery_checkout(
                self.LIVE_ROOT, self.TASK_ID, approved_head=approved_head
            )

    def test_the_checkout_holding_the_approved_head_wins_over_a_behind_one(self) -> None:
        listing = self.worktree_listing(
            (str(self.STALE_CHECKOUT), self.STALE_HEAD),
            ("/tmp/pantheon-worker-worktrees/current-lane", self.APPROVED_HEAD),
        )

        resolved = self.resolve(listing, approved_head=self.APPROVED_HEAD)

        self.assertEqual(resolved["checkout"], Path("/tmp/pantheon-worker-worktrees/current-lane"))
        self.assertEqual(resolved["superseded_checkouts"], [str(self.STALE_CHECKOUT)])

    def test_a_diverged_claimant_keeps_the_selection_ambiguous(self) -> None:
        listing = self.worktree_listing(
            ("/tmp/pantheon-worker-worktrees/other-lane", self.DIVERGED_HEAD),
            ("/tmp/pantheon-worker-worktrees/current-lane", self.APPROVED_HEAD),
        )

        with self.assertRaisesRegex(SystemExit, "expected exactly one task-owned delivery"):
            self.resolve(listing, approved_head=self.APPROVED_HEAD)

    def test_two_claimants_at_the_approved_head_stay_ambiguous(self) -> None:
        """Naming the head disambiguates history, not two live claims to it."""

        listing = self.worktree_listing(
            ("/tmp/pantheon-worker-worktrees/lane-a", self.APPROVED_HEAD),
            ("/tmp/pantheon-worker-worktrees/lane-b", self.APPROVED_HEAD),
        )

        with self.assertRaisesRegex(SystemExit, "expected exactly one task-owned delivery"):
            self.resolve(listing, approved_head=self.APPROVED_HEAD)

    def test_without_an_approved_head_coexisting_checkouts_still_fail_closed(self) -> None:
        listing = self.worktree_listing(
            (str(self.STALE_CHECKOUT), self.STALE_HEAD),
            ("/tmp/pantheon-worker-worktrees/current-lane", self.APPROVED_HEAD),
        )

        with self.assertRaisesRegex(SystemExit, "expected exactly one task-owned delivery"):
            self.resolve(listing)

    def test_a_lone_checkout_records_no_superseded_siblings(self) -> None:
        listing = self.worktree_listing((str(self.STALE_CHECKOUT), self.STALE_HEAD))

        resolved = self.resolve(listing, approved_head=self.APPROVED_HEAD)

        self.assertEqual(resolved["checkout"], self.STALE_CHECKOUT)
        self.assertTrue(resolved["present"])
        self.assertNotIn("superseded_checkouts", resolved)

    # -- the predicate itself --------------------------------------------

    def test_stale_predicate_reports_false_when_git_cannot_run(self) -> None:
        """A missing checkout directory must fail closed, not raise."""

        self.assertFalse(
            ai_status.is_stale_task_checkout(
                Path("/nonexistent-checkout-path"), self.STALE_HEAD, self.APPROVED_HEAD
            )
        )

    def test_stale_predicate_rejects_an_equal_or_empty_head(self) -> None:
        for label, args in {
            "equal": (self.APPROVED_HEAD, self.APPROVED_HEAD),
            "empty-checkout": ("", self.APPROVED_HEAD),
            "empty-approved": (self.STALE_HEAD, ""),
        }.items():
            with self.subTest(label=label):
                with mock.patch.object(
                    ai_status,
                    "git_command_succeeds",
                    side_effect=AssertionError("must decide without shelling out"),
                ):
                    self.assertFalse(
                        ai_status.is_stale_task_checkout(self.STALE_CHECKOUT, *args)
                    )


class EvidenceOnlyAdvanceTests(unittest.TestCase):
    """Approval must survive a commit that only records the review.

    Closeout requires writing evidence; writing evidence is a commit; the commit
    moves the head; task-review-gate is bound to a commit SHA, so approval stops
    applying and the task bounces back to review, where closeout moves the head
    again. 62 evidence commits between 2026-07-20 and 2026-08-04 came out of that
    loop, one task resealing seven times.
    """

    def _repo(self) -> Path:
        repo = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, repo, ignore_errors=True)


        def run(*a: str) -> None:
            subprocess.run(list(a), cwd=repo, check=True, capture_output=True)

        run("git", "init", "-q")
        run("git", "config", "user.email", "t@example.com")
        run("git", "config", "user.name", "t")
        (repo / "src.py").write_text("x = 1\n", encoding="utf-8")
        run("git", "add", "-A")
        run("git", "commit", "-q", "-m", "base")
        return repo

    def _head(self, repo: Path) -> str:
        return subprocess.run(
            ["git", "rev-parse", "HEAD"], cwd=repo, capture_output=True, text=True, check=True
        ).stdout.strip()

    def _commit(self, repo: Path, rel: str, body: str, message: str) -> str:
        target = repo / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(body, encoding="utf-8")
        subprocess.run(["git", "add", "-A"], cwd=repo, check=True, capture_output=True)
        subprocess.run(
            ["git", "commit", "-q", "-m", message], cwd=repo, check=True, capture_output=True
        )
        return self._head(repo)

    def test_evidence_only_commit_carries_approval_forward(self) -> None:
        repo = self._repo()
        approved = self._head(repo)
        current = self._commit(
            repo, "docs/evidence/REVIEW.md", "reviewed\n", "record review evidence"
        )

        self.assertTrue(ai_status.is_evidence_only_advance(approved, current, repo))

    def test_source_change_invalidates_even_when_evidence_is_included(self) -> None:
        repo = self._repo()
        approved = self._head(repo)
        (repo / "docs" / "evidence").mkdir(parents=True, exist_ok=True)
        (repo / "docs/evidence/REVIEW.md").write_text("reviewed\n", encoding="utf-8")
        (repo / "src.py").write_text("x = 2\n", encoding="utf-8")
        subprocess.run(["git", "add", "-A"], cwd=repo, check=True, capture_output=True)
        subprocess.run(
            ["git", "commit", "-q", "-m", "evidence and source"],
            cwd=repo,
            check=True,
            capture_output=True,
        )

        self.assertFalse(
            ai_status.is_evidence_only_advance(approved, self._head(repo), repo)
        )

    def test_rewritten_history_is_never_carried_forward(self) -> None:
        repo = self._repo()
        approved = self._head(repo)
        self._commit(repo, "docs/evidence/A.md", "a\n", "evidence a")
        subprocess.run(
            ["git", "reset", "--hard", approved], cwd=repo, check=True, capture_output=True
        )
        diverged = self._commit(repo, "docs/evidence/B.md", "b\n", "evidence b")
        subprocess.run(
            ["git", "commit", "-q", "--amend", "-m", "amended"],
            cwd=repo,
            check=True,
            capture_output=True,
        )
        rewritten = self._head(repo)

        self.assertNotEqual(diverged, rewritten)
        # A head that is not a descendant of the approved head must never be
        # carried forward, however evidence-shaped its diff looks.
        self.assertFalse(ai_status.is_evidence_only_advance(approved, "0" * 40, repo))

    def test_unreadable_repository_root_fails_closed(self) -> None:
        """A check that could not run must never carry an approval forward.

        subprocess raises on a missing cwd instead of returning a non-zero code,
        so the returncode guard alone let the exception escape and broke an
        unrelated provenance test.
        """
        self.assertFalse(
            ai_status.is_evidence_only_advance(
                "a" * 40, "b" * 40, Path("/nonexistent-repo-root")
            )
        )

    def test_identical_heads_do_not_use_this_path(self) -> None:
        repo = self._repo()
        approved = self._head(repo)

        self.assertFalse(ai_status.is_evidence_only_advance(approved, approved, repo))

    def test_approved_head_satisfied_accepts_evidence_only_advance(self) -> None:
        repo = self._repo()
        approved = self._head(repo)
        current = self._commit(
            repo, "docs/evidence/REVIEW.md", "reviewed\n", "record review evidence"
        )

        self.assertTrue(
            ai_status.is_approved_head_satisfied(
                {"id": "ODP-T-001"}, current, approved, repository_root=repo
            )
        )

    def test_approved_head_satisfied_still_rejects_source_change(self) -> None:
        repo = self._repo()
        approved = self._head(repo)
        current = self._commit(repo, "src.py", "x = 2\n", "change source")

        self.assertFalse(
            ai_status.is_approved_head_satisfied(
                {"id": "FREEZE-TEST-001"}, current, approved, repository_root=repo
            )
        )


class ReviewGateHeadDriftTests(unittest.TestCase):
    """The gate must exist on the head that GitHub is actually gating.

    A GitHub status belongs to one commit. Emission fired only on a status
    transition and nothing else in the orchestrator posted this check, so a branch
    that advanced afterwards left the new head with no gate. Since it is a
    *required* check, absent reads as unmergeable and nothing would put it back.
    Seen live on 2026-08-04: #616 and #622 had four green checks and no gate;
    #628, whose head had not moved, had all five.
    """

    def test_drift_detected_when_head_moved_past_recorded_gate(self) -> None:
        with mock.patch.object(ai_status, "resolve_task_sha", return_value="b" * 40):
            self.assertTrue(
                ai_status.review_gate_head_drifted(
                    {"id": "ODP-T-1", "review_gate_sha": "a" * 40}
                )
            )

    def test_no_drift_when_head_matches_recorded_gate(self) -> None:
        with mock.patch.object(ai_status, "resolve_task_sha", return_value="a" * 40):
            self.assertFalse(
                ai_status.review_gate_head_drifted(
                    {"id": "ODP-T-1", "review_gate_sha": "a" * 40}
                )
            )

    def test_no_drift_claimed_when_gate_was_never_recorded(self) -> None:
        """Without a recorded SHA every sync would re-post for unrelated tasks."""
        with mock.patch.object(ai_status, "resolve_task_sha", return_value="b" * 40):
            self.assertFalse(ai_status.review_gate_head_drifted({"id": "ODP-T-1"}))

    def test_no_drift_claimed_when_head_cannot_be_resolved(self) -> None:
        with mock.patch.object(ai_status, "resolve_task_sha", return_value=None):
            self.assertFalse(
                ai_status.review_gate_head_drifted(
                    {"id": "ODP-T-1", "review_gate_sha": "a" * 40}
                )
            )

    def test_missing_task_id_is_not_drift(self) -> None:
        self.assertFalse(ai_status.review_gate_head_drifted({"review_gate_sha": "a" * 40}))


class TextNamesTaskIdTests(unittest.TestCase):
    """The finalize traceability gate must match a task id, not a prefix of one.

    Sidecar ids are their parent's id plus a suffix, so a containment test lets
    a sidecar's commit satisfy the parent's gate.
    """

    PARENT = "ODP-ORCH-STATUS-WRITER-SINGLE-PLANE-001"
    SIDECAR = "ODP-ORCH-STATUS-WRITER-SINGLE-PLANE-001-SIDECAR-REVIEW"

    def test_subject_naming_the_task_matches(self) -> None:
        self.assertTrue(
            ai_status.text_names_task_id(f"{self.PARENT}: validate finalize metadata", self.PARENT)
        )
        self.assertTrue(
            ai_status.text_names_task_id(f"[ReviewBus] {self.PARENT} wire writer", self.PARENT)
        )
        self.assertTrue(ai_status.text_names_task_id("(P1-001) tidy", "P1-001"))

    def test_sidecar_commit_does_not_satisfy_its_parent(self) -> None:
        self.assertFalse(ai_status.text_names_task_id(f"{self.SIDECAR}: add packet", self.PARENT))
        self.assertFalse(
            ai_status.text_names_task_id(f"[ReviewBus] {self.SIDECAR} prepare", self.PARENT)
        )

    def test_sidecar_still_satisfies_itself(self) -> None:
        self.assertTrue(ai_status.text_names_task_id(f"{self.SIDECAR}: add packet", self.SIDECAR))

    def test_numeric_suffix_is_not_a_match(self) -> None:
        self.assertFalse(ai_status.text_names_task_id("P1-0011: something", "P1-001"))

    def test_unrelated_or_empty_text_does_not_match(self) -> None:
        self.assertFalse(ai_status.text_names_task_id("fix(x): unrelated", self.PARENT))
        self.assertFalse(ai_status.text_names_task_id("", self.PARENT))
        self.assertFalse(ai_status.text_names_task_id(f"{self.PARENT}: x", ""))


class TaskPrLookupScopeTests(unittest.TestCase):
    """A task's PR must be looked up in the task's own repository.

    `gh pr view <branch>` run from the pantheon checkout asks pantheon about a
    branch in another origin and gets nothing, which the caller reads as "CI
    unresolved" forever. DPF-GOV-001 sat in review_approved for two days that
    way: its PR is #6 of alfloop-dev/oday-data-platform, while #6 of this
    repository is an unrelated promote-to-main PR.
    """

    FOREIGN_TASK = {
        "id": "DPF-GOV-001",
        "repository": "alfloop-dev/oday-data-platform",
        "pr_number": 6,
    }

    class _Binding:
        def __init__(self, slug, root):
            self.slug = slug
            self.root = root

    def _scope(self, task, binding):
        with mock.patch.object(ai_status, "status_runtime_config", return_value={}), \
                mock.patch.object(ai_status, "load_state", return_value={"tasks": [task]}), \
                mock.patch.object(ai_status, "resolve_task_repository", return_value=binding):
            return ai_status.task_pr_lookup_scope(str(task["id"]))

    def test_a_foreign_task_is_scoped_to_its_own_repository(self) -> None:
        root, repo_args, pr_number = self._scope(
            self.FOREIGN_TASK,
            self._Binding("alfloop-dev/oday-data-platform", Path("/checkouts/data-platform")),
        )

        self.assertEqual(root, Path("/checkouts/data-platform"))
        self.assertEqual(repo_args, ["--repo", "alfloop-dev/oday-data-platform"])
        self.assertEqual(pr_number, 6)

    def test_a_local_task_keeps_the_default_scope(self) -> None:
        task = {"id": "P1-001-REVIEW-001", "pr_number": 461}

        root, repo_args, pr_number = self._scope(task, self._Binding(None, None))

        self.assertEqual(root, ai_status.ROOT)
        self.assertEqual(repo_args, [])
        self.assertEqual(pr_number, 461)

    def test_an_unusable_pr_number_is_dropped_not_raised(self) -> None:
        task = {"id": "T-1", "pr_number": "not-a-number"}

        _root, _repo_args, pr_number = self._scope(task, self._Binding(None, None))

        self.assertIsNone(pr_number)

    def test_resolution_failure_falls_back_to_this_repository(self) -> None:
        """A checkout without an orchestrator config must degrade, not crash."""
        with mock.patch.object(ai_status, "status_runtime_config", side_effect=RuntimeError("no config")):
            self.assertEqual(ai_status.task_pr_lookup_scope("T-1"), (ai_status.ROOT, [], None))

    def test_review_rollup_requires_exact_pr_head_and_all_required_jobs(self) -> None:
        api = ai_status
        head = "d" * 40
        task = {"id": "R", "review_submission": {"pr_number": 64, "remote_sha": head}}
        checks = [
            {"__typename": "CheckRun", "name": name, "status": "COMPLETED", "conclusion": "SUCCESS"}
            for name in ("orchestrator", "product", "product-e2e-gate")
        ]
        pr = {"state": "OPEN", "headRefOid": head, "statusCheckRollup": checks}
        api._CI_STATUS_CACHE.clear()
        with (
            mock.patch.object(api, "task_pr_lookup_scope", return_value=(api.ROOT, [], 64)),
            mock.patch.object(api, "run_gh_json_command", return_value=pr) as gh,
        ):
            self.assertEqual(api.task_pr_ci_status("R", task=task, expected_head=head)[1], "success")
            gh.assert_called_once_with(["pr", "view", "64", "--json", "state,statusCheckRollup,headRefOid"], cwd=api.ROOT)
            self.assertEqual(api.task_pr_ci_status("R", task=task, expected_head="f" * 40)[1], "unknown")
            checks.pop()
            self.assertEqual(api.task_pr_ci_status("R", task=task, expected_head=head, max_age_seconds=0)[1], "unknown")

    def test_review_rollup_checks_expected_branch_and_base_when_requested(self) -> None:
        api = ai_status
        head = "d" * 40
        task = {"id": "R", "review_submission": {"pr_number": 64, "remote_sha": head}}
        checks = [
            {"__typename": "CheckRun", "name": name, "status": "COMPLETED", "conclusion": "SUCCESS"}
            for name in ("orchestrator", "product", "product-e2e-gate")
        ]
        pr = {
            "state": "OPEN",
            "headRefOid": head,
            "headRefName": "task/R",
            "baseRefName": "dev",
            "statusCheckRollup": checks,
        }
        api._CI_STATUS_CACHE.clear()
        with (
            mock.patch.object(api, "task_pr_lookup_scope", return_value=(api.ROOT, [], 64)),
            mock.patch.object(api, "run_gh_json_command", return_value=pr) as gh,
        ):
            self.assertEqual(
                api.task_pr_ci_status("R", task=task, expected_head=head, expected_branch="task/R", expected_base="dev"),
                ("OPEN", "success"),
            )
            gh.assert_called_once_with(
                [
                    "pr",
                    "view",
                    "64",
                    "--json",
                    "state,statusCheckRollup,headRefOid,headRefName,baseRefName",
                ],
                cwd=api.ROOT,
            )
            # Cache key must distinguish differing expected_branch / expected_base values.
            self.assertEqual(
                api.task_pr_ci_status(
                    "R", task=task, expected_head=head, expected_branch="task/OTHER", expected_base="dev"
                ),
                (None, "unknown"),
            )
            self.assertEqual(
                api.task_pr_ci_status(
                    "R", task=task, expected_head=head, expected_branch="task/R", expected_base="main"
                ),
                (None, "unknown"),
            )

        for bad_pr in (
            {**pr, "headRefName": None},
            {**pr, "baseRefName": None},
            {k: v for k, v in pr.items() if k != "headRefName"},
            {k: v for k, v in pr.items() if k != "baseRefName"},
        ):
            api._CI_STATUS_CACHE.clear()
            with (
                mock.patch.object(api, "task_pr_lookup_scope", return_value=(api.ROOT, [], 64)),
                mock.patch.object(api, "run_gh_json_command", return_value=bad_pr),
            ):
                self.assertEqual(
                    api.task_pr_ci_status(
                        "R",
                        task=task,
                        expected_head=head,
                        expected_branch="task/R",
                        expected_base="dev",
                        max_age_seconds=0,
                    ),
                    (None, "unknown"),
                )

    def test_ci_status_asks_the_task_repository_by_pr_number_first(self) -> None:
        calls: list[list[str]] = []

        def fake_run(args, *, cwd=None):
            calls.append(list(args))
            return {"state": "MERGED", "statusCheckRollup": [{"conclusion": "SUCCESS"}]}

        ai_status._CI_STATUS_CACHE.clear()
        with mock.patch.object(
            ai_status,
            "task_pr_lookup_scope",
            return_value=(Path("/checkouts/data-platform"), ["--repo", "alfloop-dev/oday-data-platform"], 6),
        ), mock.patch.object(ai_status, "run_gh_json_command", side_effect=fake_run):
            pr_state, ci_status = ai_status.task_pr_ci_status("DPF-GOV-001", max_age_seconds=0)

        self.assertEqual((pr_state, ci_status), ("MERGED", "success"))
        self.assertEqual(
            calls,
            [["pr", "view", "6", "--json", "state,statusCheckRollup", "--repo", "alfloop-dev/oday-data-platform"]],
        )

    def test_ci_status_falls_back_to_branch_names_without_a_pr_number(self) -> None:
        calls: list[list[str]] = []

        def fake_run(args, *, cwd=None):
            calls.append(list(args))
            return None

        ai_status._CI_STATUS_CACHE.clear()
        with mock.patch.object(
            ai_status, "task_pr_lookup_scope", return_value=(ai_status.ROOT, [], None)
        ), mock.patch.object(ai_status, "run_gh_json_command", side_effect=fake_run):
            self.assertEqual(ai_status.task_pr_ci_status("T-2", max_age_seconds=0), (None, "unknown"))

        self.assertEqual([call[2] for call in calls], ["task/T-2", "task-T-2"])

    def test_ci_status_excludes_pending_task_review_gate(self) -> None:
        def fake_run(args, *, cwd=None):
            return {
                "state": "OPEN",
                "statusCheckRollup": [
                    {
                        "__typename": "CheckRun",
                        "name": "orchestrator",
                        "workflowName": "orchestrator",
                        "status": "COMPLETED",
                        "conclusion": "SUCCESS",
                    },
                    {
                        "__typename": "CheckRun",
                        "name": "product",
                        "workflowName": "product",
                        "status": "COMPLETED",
                        "conclusion": "SUCCESS",
                    },
                    {
                        "__typename": "StatusContext",
                        "context": "task-review-gate",
                        "state": "PENDING",
                    },
                ],
            }

        ai_status._CI_STATUS_CACHE.clear()
        with mock.patch.object(
            ai_status, "task_pr_lookup_scope", return_value=(ai_status.ROOT, [], 100)
        ), mock.patch.object(ai_status, "run_gh_json_command", side_effect=fake_run):
            pr_state, ci_status = ai_status.task_pr_ci_status("TASK-REV-001", max_age_seconds=0)

        self.assertEqual((pr_state, ci_status), ("OPEN", "success"))

    def test_ci_status_fails_closed_when_only_task_review_gate_present(self) -> None:
        def fake_run(args, *, cwd=None):
            return {
                "state": "OPEN",
                "statusCheckRollup": [
                    {
                        "__typename": "StatusContext",
                        "context": "task-review-gate",
                        "state": "PENDING",
                    },
                ],
            }

        ai_status._CI_STATUS_CACHE.clear()
        with mock.patch.object(
            ai_status, "task_pr_lookup_scope", return_value=(ai_status.ROOT, [], 101)
        ), mock.patch.object(ai_status, "run_gh_json_command", side_effect=fake_run):
            pr_state, ci_status = ai_status.task_pr_ci_status("TASK-ONLY-GATE-001", max_age_seconds=0)

        self.assertEqual((pr_state, ci_status), ("OPEN", "none"))

    def test_ci_status_handles_superseded_runs(self) -> None:
        def fake_run(args, *, cwd=None):
            return {
                "state": "OPEN",
                "statusCheckRollup": [
                    {
                        "__typename": "CheckRun",
                        "name": "product",
                        "workflowName": "product",
                        "status": "COMPLETED",
                        "conclusion": "FAILURE",
                        "completedAt": "2026-09-04T10:00:00Z",
                    },
                    {
                        "__typename": "CheckRun",
                        "name": "product",
                        "workflowName": "product",
                        "status": "COMPLETED",
                        "conclusion": "SUCCESS",
                        "completedAt": "2026-09-04T10:15:00Z",
                    },
                    {
                        "__typename": "StatusContext",
                        "context": "task-review-gate",
                        "state": "PENDING",
                    },
                ],
            }

        ai_status._CI_STATUS_CACHE.clear()
        with mock.patch.object(
            ai_status, "task_pr_lookup_scope", return_value=(ai_status.ROOT, [], 102)
        ), mock.patch.object(ai_status, "run_gh_json_command", side_effect=fake_run):
            pr_state, ci_status = ai_status.task_pr_ci_status("TASK-SUPERSEDED-001", max_age_seconds=0)

        self.assertEqual((pr_state, ci_status), ("OPEN", "success"))

    def test_ci_status_fails_closed_on_unrecognized_or_malformed_checks(self) -> None:
        def fake_run(args, *, cwd=None):
            return {
                "state": "OPEN",
                "statusCheckRollup": [
                    {"__typename": "UnknownType", "name": "weird-check"},
                ],
            }

        ai_status._CI_STATUS_CACHE.clear()
        with mock.patch.object(
            ai_status, "task_pr_lookup_scope", return_value=(ai_status.ROOT, [], 103)
        ), mock.patch.object(ai_status, "run_gh_json_command", side_effect=fake_run):
            pr_state, ci_status = ai_status.task_pr_ci_status("TASK-MALFORMED-001", max_age_seconds=0)

        self.assertEqual((pr_state, ci_status), ("OPEN", "failure"))


class TaskBranchNameTests(unittest.TestCase):
    """Look a task up by the branch it records, not by an invented one.

    Building `task/<id>` unconditionally invented a branch for every task
    reimported from an existing GitHub PR. SINGLE-RUNTIME-RELEASE-0D1603CF is
    on `single-runtime-release-0d1603cf` (PR #822); asking origin about
    `task/SINGLE-RUNTIME-RELEASE-0D1603CF` finds nothing, which reads as lost
    work rather than as a wrong question.
    """

    def test_the_recorded_branch_is_used(self) -> None:
        task = {"id": "SINGLE-RUNTIME-RELEASE-0D1603CF", "branch": "single-runtime-release-0d1603cf"}

        self.assertEqual(ai_status.task_branch_name(task), "single-runtime-release-0d1603cf")
        self.assertEqual(
            ai_status.task_branch_name(task, "SINGLE-RUNTIME-RELEASE-0D1603CF"),
            "single-runtime-release-0d1603cf",
        )

    def test_a_record_naming_no_branch_derives_the_conventional_name(self) -> None:
        for task in ({"id": "ODP-CONC-001"}, {"id": "ODP-CONC-001", "branch": ""}, {"id": "ODP-CONC-001", "branch": "  "}):
            with self.subTest(task=task):
                self.assertEqual(ai_status.task_branch_name(task), "task/ODP-CONC-001")

    def test_the_task_id_argument_wins_for_the_derived_name(self) -> None:
        self.assertEqual(ai_status.task_branch_name({}, "T-7"), "task/T-7")
        self.assertEqual(ai_status.task_branch_name(None, "T-7"), "task/T-7")

    def test_a_name_git_would_reject_is_not_used(self) -> None:
        for bad in ("has space", "tilde~1", "caret^", "colon:x", "star*", "q?", "br[x", "dot..dot"):
            with self.subTest(branch=bad):
                self.assertEqual(ai_status.task_branch_name({"id": "T-8", "branch": bad}), "task/T-8")


class RetargetBranchTests(unittest.TestCase):
    """A task must be able to change which branch it means, lawfully.

    Nothing else writes `task["branch"]`: `command_submit_review` derives it
    from the record it is writing, so it can confirm a branch but never change
    one. On 2026-08-20 that left hand-editing ai-status.json as the only way to
    repoint a task whose branch had been deleted -- the audit bypass this file
    refuses everywhere else.
    """

    def _task(self, **over):
        task = {
            "id": "T-RB-1",
            "status": "in_progress",
            "owner": "Claude",
            "reviewer": "Antigravity",
            "branch": "task/OLD",
        }
        task.update(over)
        return task

    def _run(self, task, args, *, actor="Claude", published=True):
        state = {"tasks": [task], "agents": [], "log": []}
        with mock.patch.object(ai_status, "current_actor_validated", return_value=actor), \
                mock.patch.object(ai_status, "canonical_agent_name", side_effect=lambda v: str(v or "")), \
                mock.patch.object(ai_status, "status_runtime_config", return_value={}), \
                mock.patch.object(ai_status, "task_repository_id", return_value="pantheon"), \
                mock.patch.object(ai_status, "repository_local_path", return_value=ai_status.ROOT), \
                mock.patch.object(ai_status, "run_git_command",
                                  return_value="abc123\trefs/heads/task/NEW\n" if published else ""), \
                mock.patch.object(ai_status, "append_log") as logged:
            ai_status.command_retarget_branch(state, args)
        return task, logged

    def test_it_repoints_the_branch_and_records_why(self) -> None:
        task, logged = self._run(self._task(), ["T-RB-1", "task/NEW", "old branch was deleted"])

        self.assertEqual(task["branch"], "task/NEW")
        self.assertEqual(task["next"], "old branch was deleted")
        entry = logged.call_args.args[0]
        self.assertEqual(entry["type"], "branch_retargeted")
        self.assertEqual(entry["previous_branch"], "task/OLD")
        self.assertEqual(entry["branch"], "task/NEW")

    def test_an_unpublished_branch_is_refused(self) -> None:
        """Swapping one unreachable branch for another only moves the problem."""
        with self.assertRaisesRegex(SystemExit, "origin has no such branch"):
            self._run(self._task(), ["T-RB-1", "task/NEW", "why"], published=False)

    def test_the_reviewer_may_also_retarget(self) -> None:
        task, _ = self._run(self._task(), ["T-RB-1", "task/NEW", "why"], actor="Antigravity")
        self.assertEqual(task["branch"], "task/NEW")

    def test_a_stranger_may_not(self) -> None:
        with self.assertRaisesRegex(SystemExit, "Only the owner"):
            self._run(self._task(), ["T-RB-1", "task/NEW", "why"], actor="Codex")

    def test_a_terminal_task_may_not_be_retargeted(self) -> None:
        with self.assertRaisesRegex(SystemExit, "already terminal"):
            self._run(self._task(status="done"), ["T-RB-1", "task/NEW", "why"])

    def test_retargeting_the_same_branch_is_refused(self) -> None:
        with self.assertRaisesRegex(SystemExit, "already names branch"):
            self._run(self._task(), ["T-RB-1", "task/OLD", "why"])

    def test_an_approved_head_cannot_vouch_for_a_different_branch(self) -> None:
        """Same shape the dispatcher applies when a branch moves after approval."""
        task, logged = self._run(
            self._task(status="review_approved", approved_head="a" * 40, review_gate_sha="a" * 40),
            ["T-RB-1", "task/NEW", "old branch was deleted"],
        )

        self.assertEqual(task["status"], "review")
        self.assertNotIn("approved_head", task)
        self.assertNotIn("review_gate_sha", task)
        self.assertTrue(logged.call_args.args[0]["cleared_approved_head"])

    def test_it_is_registered_as_a_mutating_command(self) -> None:
        self.assertIs(ai_status.MUTATING_COMMANDS["retarget_branch"], ai_status.command_retarget_branch)
        self.assertNotIn("retarget_branch", ai_status.ACTORLESS_MUTATING_COMMANDS)


class TaskExplicitBranchTests(unittest.TestCase):
    """Validate task_explicit_branch rules for recorded branches vs unrecorded/invalid."""

    def test_explicit_valid_branch(self) -> None:
        task = {"id": "ODP-TEST-001", "branch": "recovery/ODP-TEST-001"}
        self.assertEqual(ai_status.task_explicit_branch(task), "recovery/ODP-TEST-001")
        self.assertEqual(
            ai_status.task_explicit_branch(branch="recovery/ODP-TEST-001"),
            "recovery/ODP-TEST-001",
        )

    def test_none_on_missing_empty_or_whitespace_branch(self) -> None:
        for task in (
            None,
            {},
            {"id": "ODP-TEST-001"},
            {"id": "ODP-TEST-001", "branch": ""},
            {"id": "ODP-TEST-001", "branch": "   "},
        ):
            with self.subTest(task=task):
                self.assertIsNone(ai_status.task_explicit_branch(task))
        self.assertIsNone(ai_status.task_explicit_branch(branch=""))
        self.assertIsNone(ai_status.task_explicit_branch(branch="   "))

    def test_none_on_git_unusable_chars(self) -> None:
        for bad in (
            "has space",
            "tilde~1",
            "caret^",
            "colon:x",
            "star*",
            "q?",
            "br[x",
            "dot..dot",
            "slash\\back",
        ):
            with self.subTest(branch=bad):
                self.assertIsNone(ai_status.task_explicit_branch({"id": "T", "branch": bad}))
                self.assertIsNone(ai_status.task_explicit_branch(branch=bad))


class RecordedBranchDeliveryCheckoutTests(unittest.TestCase):
    """Delivery checkout resolution and done metadata collection with recorded vs fallback branches."""

    TASK_ID = "ODP-ORCH-RECORDED-BRANCH-DELIVERY-001"
    EXPLICIT_BRANCH = "recovery/ODP-REC-BRANCH-001"
    CONVENTIONAL_BRANCH = f"task/{TASK_ID}"
    LEGACY_HYPHEN_BRANCH = f"task-{TASK_ID}"
    APPROVED_HEAD = "1111222233334444555566667777888899990000"
    MERGE_COMMIT = "aaaabbbbccccddddeeeeffff0000111122223333"
    REPOSITORY = "alfloop-dev/odayplus"
    LIVE_ROOT = Path("/home/lupin/oday-plus-supervisor-live")

    def worktree_listing(self, entries: list[tuple[str, str, str]]) -> str:
        listing = (
            f"worktree {self.LIVE_ROOT}\n"
            "HEAD e496be62c47c45d758681b8a4d3abfae16f1c96d\n"
            "branch refs/heads/dev\n\n"
        )
        for path, head, branch in entries:
            listing += f"worktree {path}\nHEAD {head}\nbranch refs/heads/{branch}\n\n"
        return listing

    def test_resolve_explicit_recorded_branch_matches_worktree(self) -> None:
        listing = self.worktree_listing([
            ("/tmp/explicit-worktree", self.APPROVED_HEAD, self.EXPLICIT_BRANCH),
        ])

        def fake_git(args: list[str], **kwargs: object) -> str:
            if args == ["rev-parse", "--abbrev-ref", "HEAD"]:
                return "dev"
            if args == ["worktree", "list", "--porcelain"]:
                return listing
            raise AssertionError(f"unexpected git command: {args}")

        with mock.patch.object(ai_status, "run_git_command", side_effect=fake_git):
            resolved = ai_status.resolve_task_delivery_checkout(
                self.LIVE_ROOT, self.TASK_ID, recorded_branch=self.EXPLICIT_BRANCH
            )

        self.assertTrue(resolved["present"])
        self.assertEqual(resolved["branch"], self.EXPLICIT_BRANCH)
        self.assertEqual(resolved["checkout"], Path("/tmp/explicit-worktree"))

    def test_resolve_explicit_recorded_branch_ignores_old_conventional_branch_holding_approved_head(self) -> None:
        """Old branch with approved_head cannot substitute for explicit retarget branch."""
        listing = self.worktree_listing([
            ("/tmp/old-worktree", self.APPROVED_HEAD, self.CONVENTIONAL_BRANCH),
        ])

        def fake_git(args: list[str], **kwargs: object) -> str:
            if args == ["rev-parse", "--abbrev-ref", "HEAD"]:
                return "dev"
            if args == ["worktree", "list", "--porcelain"]:
                return listing
            raise AssertionError(f"unexpected git command: {args}")

        with mock.patch.object(ai_status, "run_git_command", side_effect=fake_git):
            resolved = ai_status.resolve_task_delivery_checkout(
                self.LIVE_ROOT,
                self.TASK_ID,
                approved_head=self.APPROVED_HEAD,
                recorded_branch=self.EXPLICIT_BRANCH,
            )

        self.assertFalse(resolved["present"])
        self.assertEqual(resolved["branch"], self.EXPLICIT_BRANCH)
        self.assertEqual(resolved["checkout"], self.LIVE_ROOT)

    def test_resolve_unrecorded_branch_falls_back_to_legacy_hyphen_worktree(self) -> None:
        listing = self.worktree_listing([
            ("/tmp/legacy-hyphen-worktree", self.APPROVED_HEAD, self.LEGACY_HYPHEN_BRANCH),
        ])

        def fake_git(args: list[str], **kwargs: object) -> str:
            if args == ["rev-parse", "--abbrev-ref", "HEAD"]:
                return "dev"
            if args == ["worktree", "list", "--porcelain"]:
                return listing
            raise AssertionError(f"unexpected git command: {args}")

        with mock.patch.object(ai_status, "run_git_command", side_effect=fake_git):
            resolved = ai_status.resolve_task_delivery_checkout(
                self.LIVE_ROOT, self.TASK_ID, recorded_branch=None
            )

        self.assertTrue(resolved["present"])
        self.assertEqual(resolved["branch"], self.LEGACY_HYPHEN_BRANCH)
        self.assertEqual(resolved["checkout"], Path("/tmp/legacy-hyphen-worktree"))

    def test_resolve_invalid_recorded_branch_falls_back_to_legacy_search(self) -> None:
        listing = self.worktree_listing([
            ("/tmp/legacy-hyphen-worktree", self.APPROVED_HEAD, self.LEGACY_HYPHEN_BRANCH),
        ])

        def fake_git(args: list[str], **kwargs: object) -> str:
            if args == ["rev-parse", "--abbrev-ref", "HEAD"]:
                return "dev"
            if args == ["worktree", "list", "--porcelain"]:
                return listing
            raise AssertionError(f"unexpected git command: {args}")

        with mock.patch.object(ai_status, "run_git_command", side_effect=fake_git):
            resolved = ai_status.resolve_task_delivery_checkout(
                self.LIVE_ROOT, self.TASK_ID, recorded_branch="invalid branch name"
            )

        self.assertTrue(resolved["present"])
        self.assertEqual(resolved["branch"], self.LEGACY_HYPHEN_BRANCH)
        self.assertEqual(resolved["checkout"], Path("/tmp/legacy-hyphen-worktree"))

    def test_task_delivery_checkout_helper_raises_with_appropriate_branch_names(self) -> None:
        def fake_git(args: list[str], **kwargs: object) -> str:
            if args == ["rev-parse", "--abbrev-ref", "HEAD"]:
                return "dev"
            if args == ["worktree", "list", "--porcelain"]:
                return self.worktree_listing([])
            raise AssertionError(f"unexpected git command: {args}")

        with mock.patch.object(ai_status, "run_git_command", side_effect=fake_git):
            with self.assertRaisesRegex(
                SystemExit, f"expected exactly one task-owned delivery checkout for {self.EXPLICIT_BRANCH}, found 0"
            ):
                ai_status.task_delivery_checkout(
                    self.LIVE_ROOT, self.TASK_ID, recorded_branch=self.EXPLICIT_BRANCH
                )

            with self.assertRaisesRegex(
                SystemExit,
                f"expected exactly one task-owned delivery checkout for {self.CONVENTIONAL_BRANCH}, {self.LEGACY_HYPHEN_BRANCH}, found 0",
            ):
                ai_status.task_delivery_checkout(self.LIVE_ROOT, self.TASK_ID, recorded_branch=None)

    def test_collect_done_with_explicit_retarget_branch_success(self) -> None:
        task = {
            "id": self.TASK_ID,
            "owner": "Antigravity5",
            "reviewer": "Codex2",
            "status": "review_approved",
            "approved_head": self.APPROVED_HEAD,
            "branch": self.EXPLICIT_BRANCH,
            "artifacts": [],
        }

        def fake_git(args: list[str], **kwargs: object) -> str:
            responses = {
                ("rev-parse", "HEAD"): self.APPROVED_HEAD,
                ("show", "-s", "--format=%s", self.APPROVED_HEAD): f"{self.TASK_ID}: retarget branch delivery",
                ("show", "-s", "--format=%b", self.APPROVED_HEAD): (
                    f"LLM-Agent: Antigravity5\nTask-ID: {self.TASK_ID}\nReviewer: Codex2\n"
                ),
                ("show", "-s", "--format=%an", self.APPROVED_HEAD): "Antigravity5",
                ("show", "-s", "--format=%ae", self.APPROVED_HEAD): "antigravity5@example.com",
                ("status", "--porcelain", "--untracked-files=all"): "",
                ("remote",): "origin",
                ("rev-parse", "--abbrev-ref", "--symbolic-full-name", "@{upstream}"): "",
                ("fetch", "origin", "dev"): "",
                ("rev-parse", "--verify", "origin/dev"): "dev-tip",
            }
            key = tuple(args)
            if key not in responses:
                raise AssertionError(f"unexpected git command: {args}")
            return responses[key]

        def fake_succeeds(args: list[str], **kwargs: object) -> bool:
            if args == ["cat-file", "-e", f"{self.APPROVED_HEAD}^{{commit}}"]:
                return True
            if args == ["merge-base", "--is-ancestor", self.APPROVED_HEAD, "origin/dev"]:
                return True
            if args == ["merge-base", "--is-ancestor", self.MERGE_COMMIT, "origin/dev"]:
                return True
            raise AssertionError(f"unexpected git check: {args}")

        pr_status = {
            "number": 901,
            "state": "MERGED",
            "headRefOid": self.APPROVED_HEAD,
            "headRefName": self.EXPLICIT_BRANCH,
            "baseRefName": "dev",
            "mergedAt": "2026-09-10T23:00:00Z",
            "mergeCommit": {"oid": self.MERGE_COMMIT},
            "url": "https://github.com/alfloop-dev/odayplus/pull/901",
            "statusCheckRollup": [
                {"__typename": "CheckRun", "name": "orchestrator", "status": "COMPLETED", "conclusion": "SUCCESS"},
                {"__typename": "StatusContext", "context": "task-review-gate", "state": "SUCCESS"},
            ],
        }

        with (
            mock.patch.object(
                ai_status,
                "resolve_task_delivery_checkout",
                return_value={
                    "checkout": Path("/tmp/explicit-worktree"),
                    "branch": self.EXPLICIT_BRANCH,
                    "present": True,
                },
            ) as mock_resolve,
            mock.patch.object(ai_status, "run_git_command", side_effect=fake_git),
            mock.patch.object(ai_status, "git_command_succeeds", side_effect=fake_succeeds),
            mock.patch.object(ai_status, "pull_request_status_for_branch", return_value=pr_status),
            mock.patch.object(ai_status, "repository_slug", return_value=self.REPOSITORY),
            mock.patch.object(ai_status, "git_remote_repository_slug", return_value=self.REPOSITORY),
        ):
            delivery = ai_status.collect_done_delivery_metadata(
                task, "Antigravity5", approved_head=self.APPROVED_HEAD
            )

        self.assertEqual(delivery["branch"], self.EXPLICIT_BRANCH)
        self.assertTrue(delivery["task_checkout_present"])
        self.assertEqual(delivery["verified_head"], self.APPROVED_HEAD)
        mock_resolve.assert_called_once_with(
            mock.ANY,
            self.TASK_ID,
            approved_head=self.APPROVED_HEAD,
            recorded_branch=self.EXPLICIT_BRANCH,
        )

    def test_collect_done_legacy_hyphen_branch_without_task_branch_field(self) -> None:
        task = {
            "id": self.TASK_ID,
            "owner": "Antigravity5",
            "reviewer": "Codex2",
            "status": "review_approved",
            "approved_head": self.APPROVED_HEAD,
            "artifacts": [],
        }

        def fake_git(args: list[str], **kwargs: object) -> str:
            responses = {
                ("rev-parse", "HEAD"): self.APPROVED_HEAD,
                ("show", "-s", "--format=%s", self.APPROVED_HEAD): f"{self.TASK_ID}: legacy hyphen delivery",
                ("show", "-s", "--format=%b", self.APPROVED_HEAD): (
                    f"LLM-Agent: Antigravity5\nTask-ID: {self.TASK_ID}\nReviewer: Codex2\n"
                ),
                ("show", "-s", "--format=%an", self.APPROVED_HEAD): "Antigravity5",
                ("show", "-s", "--format=%ae", self.APPROVED_HEAD): "antigravity5@example.com",
                ("status", "--porcelain", "--untracked-files=all"): "",
                ("remote",): "origin",
                ("rev-parse", "--abbrev-ref", "--symbolic-full-name", "@{upstream}"): "",
                ("fetch", "origin", "dev"): "",
                ("rev-parse", "--verify", "origin/dev"): "dev-tip",
            }
            key = tuple(args)
            if key not in responses:
                raise AssertionError(f"unexpected git command: {args}")
            return responses[key]

        def fake_succeeds(args: list[str], **kwargs: object) -> bool:
            if args == ["cat-file", "-e", f"{self.APPROVED_HEAD}^{{commit}}"]:
                return True
            if args == ["merge-base", "--is-ancestor", self.APPROVED_HEAD, "origin/dev"]:
                return True
            if args == ["merge-base", "--is-ancestor", self.MERGE_COMMIT, "origin/dev"]:
                return True
            raise AssertionError(f"unexpected git check: {args}")

        pr_status = {
            "number": 902,
            "state": "MERGED",
            "headRefOid": self.APPROVED_HEAD,
            "headRefName": self.LEGACY_HYPHEN_BRANCH,
            "baseRefName": "dev",
            "mergedAt": "2026-09-10T23:00:00Z",
            "mergeCommit": {"oid": self.MERGE_COMMIT},
            "url": "https://github.com/alfloop-dev/odayplus/pull/902",
            "statusCheckRollup": [
                {"__typename": "CheckRun", "name": "orchestrator", "status": "COMPLETED", "conclusion": "SUCCESS"},
                {"__typename": "StatusContext", "context": "task-review-gate", "state": "SUCCESS"},
            ],
        }

        with (
            mock.patch.object(
                ai_status,
                "resolve_task_delivery_checkout",
                return_value={
                    "checkout": Path("/tmp/legacy-hyphen-worktree"),
                    "branch": self.LEGACY_HYPHEN_BRANCH,
                    "present": True,
                },
            ) as mock_resolve,
            mock.patch.object(ai_status, "run_git_command", side_effect=fake_git),
            mock.patch.object(ai_status, "git_command_succeeds", side_effect=fake_succeeds),
            mock.patch.object(ai_status, "pull_request_status_for_branch", return_value=pr_status),
            mock.patch.object(ai_status, "repository_slug", return_value=self.REPOSITORY),
            mock.patch.object(ai_status, "git_remote_repository_slug", return_value=self.REPOSITORY),
        ):
            delivery = ai_status.collect_done_delivery_metadata(
                task, "Antigravity5", approved_head=self.APPROVED_HEAD
            )

        self.assertEqual(delivery["branch"], self.LEGACY_HYPHEN_BRANCH)
        mock_resolve.assert_called_once_with(
            mock.ANY,
            self.TASK_ID,
            approved_head=self.APPROVED_HEAD,
            recorded_branch=None,
        )

    def test_collect_done_explicit_branch_rejects_old_branch_checkout_and_mismatched_pr(self) -> None:
        """When task has explicit branch, finding only old conventional branch fails absent-checkout PR provenance."""
        task = {
            "id": self.TASK_ID,
            "owner": "Antigravity5",
            "reviewer": "Codex2",
            "status": "review_approved",
            "approved_head": self.APPROVED_HEAD,
            "branch": self.EXPLICIT_BRANCH,
            "artifacts": [],
        }

        def fake_git(args: list[str], **kwargs: object) -> str:
            responses = {
                ("show", "-s", "--format=%s", self.APPROVED_HEAD): f"{self.TASK_ID}: retarget branch delivery",
                ("show", "-s", "--format=%b", self.APPROVED_HEAD): (
                    f"LLM-Agent: Antigravity5\nTask-ID: {self.TASK_ID}\nReviewer: Codex2\n"
                ),
                ("show", "-s", "--format=%an", self.APPROVED_HEAD): "Antigravity5",
                ("show", "-s", "--format=%ae", self.APPROVED_HEAD): "antigravity5@example.com",
                ("remote",): "origin",
                ("fetch", "origin", "dev"): "",
                ("rev-parse", "--verify", "origin/dev"): "dev-tip",
            }
            key = tuple(args)
            if key not in responses:
                raise AssertionError(f"unexpected git command: {args}")
            return responses[key]

        def fake_succeeds(args: list[str], **kwargs: object) -> bool:
            if args == ["cat-file", "-e", f"{self.APPROVED_HEAD}^{{commit}}"]:
                return True
            if args == ["merge-base", "--is-ancestor", self.APPROVED_HEAD, "origin/dev"]:
                return True
            if args == ["merge-base", "--is-ancestor", self.MERGE_COMMIT, "origin/dev"]:
                return True
            raise AssertionError(f"unexpected git check: {args}")

        # PR for the OLD conventional branch does not prove delivery for the explicit retarget branch
        mismatched_pr = {
            "number": 903,
            "state": "MERGED",
            "headRefOid": self.APPROVED_HEAD,
            "headRefName": self.CONVENTIONAL_BRANCH,
            "baseRefName": "dev",
            "mergedAt": "2026-09-10T23:00:00Z",
            "mergeCommit": {"oid": self.MERGE_COMMIT},
            "url": "https://github.com/alfloop-dev/odayplus/pull/903",
        }

        with (
            mock.patch.object(
                ai_status,
                "resolve_task_delivery_checkout",
                return_value={
                    "checkout": self.LIVE_ROOT,
                    "branch": self.EXPLICIT_BRANCH,
                    "present": False,
                },
            ),
            mock.patch.object(ai_status, "run_git_command", side_effect=fake_git),
            mock.patch.object(ai_status, "git_command_succeeds", side_effect=fake_succeeds),
            mock.patch.object(ai_status, "pull_request_status_for_branch", return_value=mismatched_pr),
            mock.patch.object(ai_status, "repository_slug", return_value=self.REPOSITORY),
            mock.patch.object(ai_status, "git_remote_repository_slug", return_value=self.REPOSITORY),
        ):
            with self.assertRaisesRegex(SystemExit, "immutable approved-head PR provenance"):
                ai_status.collect_done_delivery_metadata(
                    task, "Antigravity5", approved_head=self.APPROVED_HEAD
                )

    def test_resolve_task_sha_with_explicit_and_fallback_branches(self) -> None:
        state_with_explicit = {
            "tasks": [{"id": self.TASK_ID, "branch": self.EXPLICIT_BRANCH}],
        }
        state_without_branch = {
            "tasks": [{"id": self.TASK_ID}],
        }

        mock_result_explicit = mock.Mock(returncode=0, stdout=f"{self.APPROVED_HEAD}\trefs/heads/{self.EXPLICIT_BRANCH}\n")
        mock_result_legacy = mock.Mock(returncode=0, stdout=f"{self.APPROVED_HEAD}\trefs/heads/{self.LEGACY_HYPHEN_BRANCH}\n")

        with (
            mock.patch.object(ai_status, "load_state", return_value=state_with_explicit),
            mock.patch.object(ai_status, "status_runtime_config", return_value={}),
            mock.patch("subprocess.run", return_value=mock_result_explicit) as mock_run,
        ):
            ai_status.clear_ai_status_caches()
            sha = ai_status.resolve_task_sha(self.TASK_ID, force_refresh=True)
            self.assertEqual(sha, self.APPROVED_HEAD)
            mock_run.assert_called_once_with(
                ["git", "ls-remote", "--heads", "origin", f"refs/heads/{self.EXPLICIT_BRANCH}"],
                capture_output=True,
                text=True,
                check=False,
                cwd=ai_status.ROOT,
                timeout=ai_status.COMMAND_TIMEOUT_SECONDS,
            )

        with (
            mock.patch.object(ai_status, "load_state", return_value=state_without_branch),
            mock.patch.object(ai_status, "status_runtime_config", return_value={}),
            mock.patch("subprocess.run", return_value=mock_result_legacy) as mock_run,
        ):
            ai_status.clear_ai_status_caches()
            sha = ai_status.resolve_task_sha(self.TASK_ID, force_refresh=True)
            self.assertEqual(sha, self.APPROVED_HEAD)
            mock_run.assert_called_once_with(
                [
                    "git",
                    "ls-remote",
                    "--heads",
                    "origin",
                    f"refs/heads/{self.CONVENTIONAL_BRANCH}",
                    f"refs/heads/{self.LEGACY_HYPHEN_BRANCH}",
                ],
                capture_output=True,
                text=True,
                check=False,
                cwd=ai_status.ROOT,
                timeout=ai_status.COMMAND_TIMEOUT_SECONDS,
            )


class IndependentObligationTransitionGuardTests(unittest.TestCase):
    """Status transitions fail closed before mutation when independent obligations remain."""

    def _base_state(
        self,
        *,
        status: str = "review",
        waiting_for: str | None = None,
        blockers: list[dict[str, Any]] | None = None,
        handoffs: list[dict[str, Any]] | None = None,
        task_overrides: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        task: dict[str, Any] = {
            "id": "ODP-OBL-001",
            "title": "Obligation guard test",
            "phase": "Supervisor",
            "owner": "Codex",
            "reviewer": "Claude",
            "status": status,
            "depends_on": [],
            "artifacts": [],
            "acceptance": [],
            "next": "Active work",
            "last_update": "2026-12-20T06:00:00Z",
            "branch": "task/ODP-OBL-001",
            "pr_number": 1950,
            "pr_url": "https://github.com/example/repo/pull/1950",
            "review_submission": {
                "pr_number": 1950,
                "pr_url": "https://github.com/example/repo/pull/1950",
                "branch": "task/ODP-OBL-001",
                "remote_sha": "1" * 40,
                "base_branch": "dev",
                "verified_at": "2026-12-20T06:00:00Z",
                "source_authors": ["Codex"],
                "submitted_by": "Codex",
            },
            "approved_head": "1" * 40,
            "merge_route": {"head": "1" * 40, "route": "queued", "pr_number": 1950},
            "task_event_version": 2,
            "review_reopen_count": 1,
            "review_reopen_history": [],
        }
        if waiting_for is not None:
            task["waiting_for"] = waiting_for
        if task_overrides:
            task.update(task_overrides)
        return {
            "agents": [
                {"name": "Codex", "role": "worker", "status": "idle"},
                {"name": "Claude", "role": "worker", "status": "idle"},
                {"name": "Gemini", "role": "worker", "status": "idle"},
                {"name": "Orchestrator", "role": "coordinator", "status": "idle"},
                {"name": "Human/Ops", "role": "operator", "status": "idle"},
            ],
            "tasks": [task],
            "blockers": copy.deepcopy(blockers or []),
            "handoffs": copy.deepcopy(handoffs or []),
        }

    def _invoke_transition(self, command: str, actor: str, state: dict[str, Any]) -> None:
        env = {"AI_NAME": actor}
        with mock.patch.dict(os.environ, env, clear=False), mock.patch.object(
            ai_status, "append_log"
        ) as append_log:
            if command == "reopen_finding":
                ai_status.command_reopen(state, ["ODP-OBL-001", "Reopen attempt", "--reason=review_finding"])
            elif command == "reopen_recovery":
                ai_status.command_reopen(
                    state, ["ODP-OBL-001", "Reopen recovery attempt", "--reason=control_plane_recovery"]
                )
            elif command == "re_review":
                ai_status.command_re_review(state, ["ODP-OBL-001", "Re-review attempt"])
            elif command == "start":
                ai_status.command_start(state, ["ODP-OBL-001", "Start attempt"])
            elif command == "handoff":
                ai_status.command_handoff(state, ["ODP-OBL-001", "Claude", "Handoff attempt"])
            elif command == "submit_review":
                with mock.patch.object(
                    ai_status,
                    "review_submission_for_task",
                    side_effect=AssertionError("submit_review must fail closed before remote PR lookup"),
                ):
                    ai_status.command_submit_review(state, ["ODP-OBL-001", "1950", "Submit attempt"])
            elif command == "approve":
                with (
                    mock.patch.object(
                        ai_status,
                        "resolve_task_sha",
                        side_effect=AssertionError("approve must fail closed before resolving head"),
                    ),
                    mock.patch.object(ai_status, "role_provider_assignment_block_reason", return_value=None),
                    mock.patch.object(ai_status, "review_independence_block_reason", return_value=None),
                ):
                    ai_status.command_approve(state, ["ODP-OBL-001", "Approve attempt"])
            elif command == "done":
                with (
                    mock.patch.object(ai_status, "guard_cross_repo_delivery_gate"),
                    mock.patch.object(
                        ai_status,
                        "collect_done_delivery_metadata",
                        side_effect=AssertionError("done must fail closed before collecting delivery"),
                    ),
                ):
                    ai_status.command_done(state, ["ODP-OBL-001", "Done attempt"])
            elif command == "done_tooling":
                with (
                    mock.patch.object(ai_status, "guard_cross_repo_delivery_gate"),
                    mock.patch.object(
                        ai_status,
                        "review_submission_for_task",
                        side_effect=AssertionError("done_tooling must fail closed before remote PR lookup"),
                    ),
                ):
                    ai_status.command_done_tooling(
                        state, ["ODP-OBL-001", "1950", "1" * 40, "Done tooling attempt"]
                    )
            elif command == "supersede":
                with (
                    mock.patch.object(ai_status, "guard_cross_repo_delivery_gate"),
                    mock.patch.object(
                        ai_status,
                        "archive_task_snapshot",
                        side_effect=AssertionError("supersede must fail closed before archiving"),
                    ),
                ):
                    ai_status.command_supersede(state, ["ODP-OBL-001", "Supersede attempt", "ODP-OBL-002"])
            else:
                raise AssertionError(f"Unknown command: {command}")
            append_log.assert_not_called()

    def test_batch_clearing_helpers_are_removed(self) -> None:
        self.assertFalse(hasattr(ai_status, "mark_blockers_resolved"))
        self.assertFalse(hasattr(ai_status, "mark_handoffs_done"))
        self.assertFalse(hasattr(ai_status, "mark_handoffs_done_for_actor"))

    def test_transitions_fail_closed_without_mutation_for_independent_obligations(self) -> None:
        consent_msg = "等待客戶書面同意後才可繼續"
        scenarios = [
            (
                "dual_blocker_b_open_a_resolved",
                dict(
                    status="blocked",
                    waiting_for="Human/Ops",
                    blockers=[
                        {
                            "task_id": "ODP-OBL-001",
                            "owner": "Codex",
                            "waiting_for": "Human/Ops",
                            "message": consent_msg,
                            "status": "open",
                            "created_at": "2026-12-20T05:00:00Z",
                            "event_schema_version": 1,
                            "event_id": "b" * 32,
                            "event_version": 1,
                        },
                        {
                            "task_id": "ODP-OBL-001",
                            "owner": "Codex",
                            "waiting_for": "Human/Ops",
                            "message": "Review churn A",
                            "status": "resolved",
                            "created_at": "2026-12-20T05:00:00Z",
                            "resolved_at": "2026-12-20T05:05:00Z",
                            "event_schema_version": 1,
                            "event_id": "a" * 32,
                            "event_version": 2,
                        },
                    ],
                ),
            ),
            (
                "single_client_consent_blocker",
                dict(
                    status="blocked",
                    waiting_for="Human/Ops",
                    blockers=[
                        {
                            "task_id": "ODP-OBL-001",
                            "owner": "Codex",
                            "waiting_for": "Human/Ops",
                            "message": consent_msg,
                            "status": "open",
                            "created_at": "2026-12-20T05:10:00Z",
                            "event_schema_version": 1,
                            "event_id": "c" * 32,
                            "event_version": 1,
                        }
                    ],
                ),
            ),
            (
                "blockerless_human_ops_handoff_review",
                dict(
                    status="review",
                    blockers=[],
                    handoffs=[
                        {
                            "task_id": "ODP-OBL-001",
                            "from": "Codex",
                            "to": "Human/Ops",
                            "message": consent_msg,
                            "status": "pending",
                            "created_at": "2026-12-20T05:20:00Z",
                            "event_schema_version": 1,
                            "event_id": "d" * 32,
                            "event_version": 2,
                        }
                    ],
                ),
            ),
            (
                "blockerless_orchestrator_handoff_in_progress",
                dict(
                    status="in_progress",
                    blockers=[],
                    handoffs=[
                        {
                            "task_id": "ODP-OBL-001",
                            "from": "Claude",
                            "to": "Orchestrator",
                            "message": "Decision pending",
                            "status": "pending",
                            "created_at": "2026-12-20T05:25:00Z",
                            "event_schema_version": 1,
                            "event_id": "e" * 32,
                            "event_version": 2,
                        }
                    ],
                ),
            ),
            (
                "blockerless_orchestrator_handoff_review_approved",
                dict(
                    status="review_approved",
                    blockers=[],
                    handoffs=[
                        {
                            "task_id": "ODP-OBL-001",
                            "from": "Claude",
                            "to": "Orchestrator",
                            "message": "Decision pending on approved head",
                            "status": "pending",
                            "created_at": "2026-12-20T05:26:00Z",
                            "event_schema_version": 1,
                            "event_id": "f" * 32,
                            "event_version": 2,
                        }
                    ],
                ),
            ),
            (
                "pending_human_continuation_approval",
                dict(
                    status="review",
                    blockers=[],
                    task_overrides={
                        "human_continuation_approval": {
                            "approval_id": "apr-1",
                            "status": "issued",
                            "task_id": "ODP-OBL-001",
                            "issued_by": "Human/Ops",
                        }
                    },
                ),
            ),
            (
                "static_human_gate",
                dict(
                    status="review_approved",
                    blockers=[],
                    task_overrides={"requires_human_approval": True},
                ),
            ),
        ]
        commands = [
            ("reopen_finding", "Codex"),
            ("reopen_finding", "Claude"),
            ("reopen_recovery", "Codex"),
            ("reopen_recovery", "Claude"),
            ("re_review", "Codex"),
            ("re_review", "Claude"),
            ("start", "Codex"),
            ("handoff", "Codex"),
            ("submit_review", "Codex"),
            ("approve", "Claude"),
            ("done", "Codex"),
            ("done_tooling", "Codex"),
            ("supersede", "Codex"),
            ("supersede", "Claude"),
        ]
        for label, state_kwargs in scenarios:
            for command, actor in commands:
                if command == "done" and state_kwargs.get("status") != "review_approved":
                    continue
                if command == "done_tooling" and state_kwargs.get("status") not in {
                    "in_progress",
                    "review",
                    "review_approved",
                }:
                    continue
                if command == "approve" and state_kwargs.get("status") != "review":
                    continue
                with self.subTest(scenario=label, command=command, actor=actor):
                    state = self._base_state(**state_kwargs)
                    snapshot = copy.deepcopy(state)
                    with self.assertRaises(SystemExit):
                        self._invoke_transition(command, actor, state)
                    self.assertEqual(state, snapshot)

    def test_normal_reopen_and_re_review_settle_only_participant_worker_handoffs(self) -> None:
        handoffs = [
            {
                "task_id": "ODP-OBL-001",
                "from": "Codex",
                "to": "Claude",
                "message": "Review handoff",
                "status": "pending",
                "created_at": "2026-12-20T06:00:00Z",
            },
            {
                "task_id": "ODP-OBL-001",
                "from": "Claude",
                "to": "Codex",
                "message": "Owner handoff",
                "status": "pending",
                "created_at": "2026-12-20T06:00:01Z",
            },
            {
                "task_id": "ODP-OBL-001",
                "from": "Codex",
                "to": "Gemini",
                "message": "Third-party worker handoff",
                "status": "pending",
                "created_at": "2026-12-20T06:00:02Z",
            },
            {
                "task_id": "ODP-OBL-001",
                "from": "Codex",
                "to": "Claude",
                "message": "Superseded handoff",
                "status": ai_status.HANDOFF_SUPERSEDED,
                "created_at": "2026-12-20T05:59:00Z",
            },
        ]
        for command, actor in (
            ("reopen", "Codex"),
            ("reopen", "Claude"),
            ("re_review", "Codex"),
            ("re_review", "Claude"),
        ):
            with self.subTest(command=command, actor=actor):
                state = self._base_state(status="review", handoffs=handoffs)
                with (
                    mock.patch.dict(os.environ, {"AI_NAME": actor}, clear=False),
                    mock.patch.object(ai_status, "append_log"),
                ):
                    if command == "reopen":
                        ai_status.command_reopen(
                            state, ["ODP-OBL-001", "Normal reopen", "--reason=control_plane_recovery"]
                        )
                    else:
                        ai_status.command_re_review(state, ["ODP-OBL-001", "Normal re-review"])
                by_msg = {h["message"]: h["status"] for h in state["handoffs"]}
                self.assertEqual(by_msg["Review handoff"], "done")
                self.assertEqual(by_msg["Owner handoff"], "done")
                self.assertEqual(by_msg["Third-party worker handoff"], "pending")
                self.assertEqual(by_msg["Superseded handoff"], ai_status.HANDOFF_SUPERSEDED)

        # Supersede still closes worker-only blockers, while refusing non-worker blockers above.
        worker_state = self._base_state(
            status="blocked",
            waiting_for="Gemini",
            blockers=[
                {
                    "task_id": "ODP-OBL-001",
                    "owner": "Codex",
                    "waiting_for": "Gemini",
                    "message": "Worker dependency",
                    "status": "open",
                    "created_at": "2026-12-20T06:00:00Z",
                }
            ],
        )
        with (
            mock.patch.dict(os.environ, {"AI_NAME": "Codex"}, clear=False),
            mock.patch.object(ai_status, "guard_cross_repo_delivery_gate"),
            mock.patch.object(ai_status, "archive_task_snapshot", return_value={"task_id": "ODP-OBL-001"}),
            mock.patch.object(ai_status, "append_log"),
        ):
            ai_status.command_supersede(worker_state, ["ODP-OBL-001", "Replaced by ODP-OBL-002", "ODP-OBL-002"])
        self.assertEqual(worker_state["blockers"], [])

    def test_start_recovers_ordinary_worker_blocker_and_preserves_independent_obligations(self) -> None:
        fixed_ts = "2026-12-20T07:50:00Z"
        state = self._base_state(status="in_progress")
        with (
            mock.patch.dict(os.environ, {"AI_NAME": "Codex"}, clear=False),
            mock.patch.object(ai_status, "iso_now", return_value=fixed_ts),
            mock.patch.object(ai_status, "append_log"),
        ):
            ai_status.command_blocker(state, ["ODP-OBL-001", "Waiting for helper fixture cleanup", "Claude"])
        self.assertEqual(state["tasks"][0]["status"], "blocked")
        self.assertEqual(state["tasks"][0]["waiting_for"], "Claude")
        self.assertEqual(len(state["blockers"]), 1)

        with (
            mock.patch.dict(os.environ, {"AI_NAME": "Codex"}, clear=False),
            mock.patch.object(ai_status, "iso_now", return_value="2026-12-20T07:55:00Z"),
            mock.patch.object(ai_status, "append_log"),
        ):
            ai_status.command_start(state, ["ODP-OBL-001", "Fixture ready; resume implementation"])
        self.assertEqual(state["tasks"][0]["status"], "in_progress")
        self.assertNotIn("waiting_for", state["tasks"][0])
        self.assertEqual(state["blockers"][0]["status"], "resolved")
        self.assertEqual(state["blockers"][0]["resolved_at"], "2026-12-20T07:55:00Z")
        self.assertEqual(state["blockers"][0]["resolution_ref"], "start:Codex")

        # Worker blocker + independent obligation or unspecified blocked card must fail closed without mutation.
        worker_blk = {
            "task_id": "ODP-OBL-001",
            "owner": "Codex",
            "waiting_for": "Claude",
            "message": "Ordinary worker wait",
            "status": "open",
            "created_at": fixed_ts,
        }
        negative_cases = (
            (
                "worker_plus_human_blocker",
                dict(
                    status="blocked",
                    waiting_for="Claude",
                    blockers=[
                        worker_blk,
                        {"task_id": "ODP-OBL-001", "owner": "Codex", "waiting_for": "Human/Ops", "message": "Consent", "status": "open"},
                    ],
                ),
            ),
            (
                "worker_plus_orchestrator_blocker",
                dict(
                    status="blocked",
                    waiting_for="Claude",
                    blockers=[
                        worker_blk,
                        {"task_id": "ODP-OBL-001", "owner": "Codex", "waiting_for": "Orchestrator", "message": "Decision", "status": "open"},
                    ],
                ),
            ),
            (
                "worker_plus_pending_orchestrator_handoff",
                dict(
                    status="blocked",
                    waiting_for="Claude",
                    blockers=[worker_blk],
                    handoffs=[{"task_id": "ODP-OBL-001", "from": "Codex", "to": "Orchestrator", "status": "pending"}],
                ),
            ),
            (
                "worker_deployment_kind_blocker",
                dict(
                    status="blocked",
                    waiting_for="Claude",
                    blockers=[dict(worker_blk, kind="deployment")],
                ),
            ),
            (
                "worker_cross_repo_delivery_kind_blocker",
                dict(
                    status="blocked",
                    waiting_for="Claude",
                    blockers=[dict(worker_blk, kind="cross_repo_delivery")],
                ),
            ),
            (
                "worker_blocker_with_static_human_gate",
                dict(
                    status="blocked",
                    waiting_for="Claude",
                    requires_human_approval=True,
                    blockers=[worker_blk],
                ),
            ),
            (
                "blocked_unspecified_without_worker_blocker",
                dict(
                    status="blocked",
                    waiting_for="",
                    blockers=[],
                ),
            ),
        )
        for label, kwargs in negative_cases:
            with self.subTest(case=label):
                task_extra = {}
                if "requires_human_approval" in kwargs:
                    kwargs = dict(kwargs)
                    task_extra["requires_human_approval"] = kwargs.pop("requires_human_approval")
                neg_state = self._base_state(**kwargs)
                neg_state["tasks"][0].update(task_extra)
                before = json.dumps(neg_state, sort_keys=True)
                with (
                    mock.patch.dict(os.environ, {"AI_NAME": "Codex"}, clear=False),
                    mock.patch.object(ai_status, "append_log") as append_log,
                ):
                    with self.assertRaises(SystemExit):
                        ai_status.command_start(neg_state, ["ODP-OBL-001", "Must not clear"])
                self.assertEqual(json.dumps(neg_state, sort_keys=True), before)
                append_log.assert_not_called()

    def test_undecided_native_reopen_blocks_all_transitions_and_review_gate(self) -> None:
        """Round-18 P1 #1 unit: native reviewer reopen holds transitions and gate before churn tick."""
        sha = "1" * 40
        state = self._base_state(
            status="review",
            task_overrides={
                "task_event_version": 0,
                "review_reopen_count": 0,
                "review_reopen_history": [],
                "approved_head": None,
            },
        )
        state["tasks"][0].pop("approved_head", None)
        with (
            mock.patch.dict(os.environ, {"AI_NAME": "Claude"}, clear=False),
            mock.patch.object(ai_status, "iso_now", return_value="2026-12-20T08:00:00Z"),
            mock.patch.object(ai_status, "append_log"),
        ):
            ai_status.command_reopen(state, ["ODP-OBL-001", "Round 1 defect", "--reason=review_finding"])
        ev1 = state["tasks"][0]["review_reopen_history"][-1]
        self.assertEqual(ev1["event_version"], 1)

        def _assert_blocked(cur_state: dict[str, Any], *, expected_ver: int) -> None:
            pattern = f"undecided reopen event v{expected_ver}"
            # re_review, submit_review, handoff
            for actor, fn, fn_args in (
                ("Codex", ai_status.command_re_review, ["ODP-OBL-001", "Try re_review"]),
                ("Codex", ai_status.command_submit_review, ["ODP-OBL-001", "1950", "Try submit"]),
                ("Codex", ai_status.command_handoff, ["ODP-OBL-001", "Claude", "Try handoff"]),
            ):
                snap = copy.deepcopy(cur_state)
                with (
                    mock.patch.dict(os.environ, {"AI_NAME": actor}, clear=False),
                    mock.patch.object(ai_status, "append_log"),
                ):
                    with self.assertRaisesRegex(SystemExit, pattern):
                        fn(cur_state, fn_args)
                self.assertEqual(cur_state, snap)

            # approve (in review)
            rev_state = copy.deepcopy(cur_state)
            rev_state["tasks"][0]["status"] = "review"
            rev_snap = copy.deepcopy(rev_state)
            with (
                mock.patch.dict(os.environ, {"AI_NAME": "Claude"}, clear=False),
                mock.patch.object(ai_status, "role_provider_assignment_block_reason", return_value=None),
                mock.patch.object(ai_status, "review_independence_block_reason", return_value=None),
                mock.patch.object(ai_status, "resolve_task_sha", return_value=sha),
                mock.patch.object(ai_status, "review_source_independence_block_reason", return_value=None),
                mock.patch.object(ai_status, "task_pr_ci_status", return_value=("OPEN", "success")),
                mock.patch.object(ai_status, "append_log"),
            ):
                with self.assertRaisesRegex(SystemExit, pattern):
                    ai_status.command_approve(rev_state, ["ODP-OBL-001", "Try approve"])
            self.assertEqual(rev_state, rev_snap)

            # done (in review_approved) + task_review_gate + payload
            app_state = copy.deepcopy(cur_state)
            app_state["tasks"][0]["status"] = "review_approved"
            app_state["tasks"][0]["approved_head"] = sha
            app_snap = copy.deepcopy(app_state)
            with (
                mock.patch.dict(os.environ, {"AI_NAME": "Codex"}, clear=False),
                mock.patch.object(ai_status, "guard_cross_repo_delivery_gate"),
                mock.patch.object(ai_status, "append_log"),
            ):
                with self.assertRaisesRegex(SystemExit, pattern):
                    ai_status.command_done(app_state, ["ODP-OBL-001", "Try done"])
            self.assertEqual(app_state, app_snap)
            self.assertIn(
                pattern,
                ai_status.task_review_gate_obligation_hold_reason(app_state["tasks"][0], state=app_state) or "",
            )
            with (
                mock.patch.object(ai_status, "resolve_task_sha", return_value=sha),
                mock.patch.object(ai_status, "task_repository_slug_safe", return_value="alfloop-dev/odayplus"),
            ):
                payload = ai_status.task_review_status_payload(
                    app_state["tasks"][0], "review_approved", state=app_state
                )
            self.assertEqual(payload["state"], "pending")

        _assert_blocked(state, expected_ver=1)

        # Flagless Orchestrator note and non-Orchestrator binding attempt cannot clear ev1.
        with (
            mock.patch.dict(os.environ, {"AI_NAME": "Orchestrator"}, clear=False),
            mock.patch.object(ai_status, "iso_now", return_value="2026-12-20T08:01:00Z"),
            mock.patch.object(ai_status, "append_log"),
        ):
            ai_status.command_note(state, ["ODP-OBL-001", "Flagless note"])
        _assert_blocked(state, expected_ver=1)

        with mock.patch.dict(os.environ, {"AI_NAME": "Codex"}, clear=False):
            with self.assertRaisesRegex(SystemExit, "Only Orchestrator can bind"):
                ai_status.command_note(
                    state,
                    [
                        "ODP-OBL-001",
                        "Unauthorized binding",
                        f"--event-id={ev1['event_id']}",
                        f"--event-version={ev1['event_version']}",
                    ],
                )
        _assert_blocked(state, expected_ver=1)

        # Explicit Orchestrator decision clears ev1 so re_review, approve, and gate succeed.
        with (
            mock.patch.dict(os.environ, {"AI_NAME": "Orchestrator"}, clear=False),
            mock.patch.object(ai_status, "iso_now", return_value="2026-12-20T08:02:00Z"),
            mock.patch.object(ai_status, "append_log"),
        ):
            ai_status.command_note(
                state,
                [
                    "ODP-OBL-001",
                    "Adjudicated ev1",
                    f"--event-id={ev1['event_id']}",
                    f"--event-version={ev1['event_version']}",
                ],
            )
        self.assertIsNone(
            ai_status.task_review_gate_obligation_hold_reason(state["tasks"][0], state=state)
        )
        with (
            mock.patch.dict(os.environ, {"AI_NAME": "Codex"}, clear=False),
            mock.patch.object(ai_status, "iso_now", return_value="2026-12-20T08:03:00Z"),
            mock.patch.object(ai_status, "append_log"),
        ):
            ai_status.command_re_review(state, ["ODP-OBL-001", "Fixed round 1"])
        with (
            mock.patch.dict(os.environ, {"AI_NAME": "Claude"}, clear=False),
            mock.patch.object(ai_status, "role_provider_assignment_block_reason", return_value=None),
            mock.patch.object(ai_status, "review_independence_block_reason", return_value=None),
            mock.patch.object(ai_status, "resolve_task_sha", return_value=sha),
            mock.patch.object(ai_status, "review_source_independence_block_reason", return_value=None),
            mock.patch.object(ai_status, "task_pr_ci_status", return_value=("OPEN", "success")),
            mock.patch.object(ai_status, "iso_now", return_value="2026-12-20T08:04:00Z"),
            mock.patch.object(ai_status, "append_log"),
        ):
            ai_status.command_approve(state, ["ODP-OBL-001", "Approved round 1"])
        with (
            mock.patch.object(ai_status, "resolve_task_sha", return_value=sha),
            mock.patch.object(ai_status, "task_repository_slug_safe", return_value="alfloop-dev/odayplus"),
        ):
            self.assertEqual(
                ai_status.task_review_status_payload(
                    state["tasks"][0], "review_approved", state=state
                )["state"],
                "success",
            )

        # Independent board obligation still blocks even after ev1 is decided.
        indep = copy.deepcopy(state)
        indep["blockers"].append(
            {
                "task_id": "ODP-OBL-001",
                "owner": "Codex",
                "waiting_for": "Human/Ops",
                "message": "Waiting for manual sign-off",
                "status": "open",
            }
        )
        self.assertIsNotNone(
            ai_status.task_review_gate_obligation_hold_reason(indep["tasks"][0], state=indep)
        )

        # Subsequent reviewer reopen (ev2) blocks all transitions and gate again immediately.
        with (
            mock.patch.dict(os.environ, {"AI_NAME": "Claude"}, clear=False),
            mock.patch.object(ai_status, "iso_now", return_value="2026-12-20T08:05:00Z"),
            mock.patch.object(ai_status, "append_log"),
        ):
            ai_status.command_reopen(state, ["ODP-OBL-001", "Round 2 defect", "--reason=review_finding"])
        ev2 = state["tasks"][0]["review_reopen_history"][-1]
        _assert_blocked(state, expected_ver=ev2["event_version"])

    def test_legacy_candidate_exhaustion_continuation_issuance_coverage_and_refusals(self) -> None:
        """Round-18 P1 #2 unit: exact origin/dev no-alt issuance, scoped coverage, and 8 refusals."""
        v1_r1 = {
            "event_schema_version": 1,
            "event_id": "a" * 32,
            "event_version": 1,
            "task_id": "ODP-OBL-001",
            "count": 1,
            "at": "2026-12-20T01:00:00Z",
            "by": "Claude",
            "owner": "Gemini",
            "message": "Round 1",
            "reason": "review_finding",
            "category": "substantive_review",
            "is_churn": True,
        }
        v1_r2 = {
            "event_schema_version": 1,
            "event_id": "b" * 32,
            "event_version": 2,
            "task_id": "ODP-OBL-001",
            "count": 2,
            "at": "2026-12-20T02:00:00Z",
            "by": "Claude",
            "owner": "Codex",
            "message": "Round 2",
            "reason": "review_finding",
            "category": "substantive_review",
            "is_churn": True,
        }

        def _no_alt_state(**overrides: Any) -> dict[str, Any]:
            extra_blockers = overrides.pop("blockers", [])
            task_overrides = {
                "owner": "Codex",
                "reviewer": "Claude",
                "review_reopen_count": 2,
                "review_churn_reassigned_at_count": 2,
                "review_churn_previous_owner": "Codex",
                "review_churn_last_reassigned_at": "2026-12-20T02:05:00Z",
                "review_churn_epoch_failed_owners": ["Gemini", "Codex"],
                "next": "Review churn fail-closed: no viable alternative owner available after 2 reviewer reopens.",
                "task_event_version": 2,
                "review_reopen_history": [copy.deepcopy(v1_r1), copy.deepcopy(v1_r2)],
                **overrides,
            }
            state = self._base_state(
                status="blocked",
                waiting_for="Human/Ops",
                blockers=extra_blockers,
                task_overrides=task_overrides,
            )
            state["tasks"][0].pop("approved_head", None)
            state["tasks"][0].pop("merge_route", None)
            return state

        # Positive: exact origin/dev no-alt wait issues covered_reopen_refs, validates, and scopes coverage.
        state = _no_alt_state()
        with (
            mock.patch.dict(os.environ, {"AI_NAME": "Human/Ops"}, clear=False),
            mock.patch.object(ai_status, "iso_now", return_value="2026-12-20T02:10:00Z"),
            mock.patch.object(ai_status, "append_log"),
            mock.patch("sys.stdout", new_callable=io.StringIO) as out,
        ):
            ai_status.command_approve_continuation(
                state,
                ["ODP-OBL-001", "Authorize one recovery run", "2099-01-01T00:00:00Z", "nonce-no-alt-ok"],
            )
            issued = json.loads(out.getvalue())
        task = state["tasks"][0]
        self.assertEqual(
            issued["covered_reopen_refs"],
            [
                {"event_schema_version": 1, "event_id": "a" * 32, "event_version": 1},
                {"event_schema_version": 1, "event_id": "b" * 32, "event_version": 2},
            ],
        )
        self.assertEqual(issued["review_churn_reassigned_at_count"], 2)
        self.assertEqual(issued["review_churn_last_reassigned_at"], "2026-12-20T02:05:00Z")
        self.assertEqual(issued["review_churn_previous_owner"], "Codex")
        self.assertIsNone(ai_status.continuation_approval_validation_error(task, issued, state=state))

        # Malformed bool review_churn_reassigned_at_count must be rejected.
        self.assertIn(
            "malformed",
            ai_status.continuation_approval_validation_error(
                task, dict(issued, review_churn_reassigned_at_count=True), state=state
            )
            or "",
        )
        # Empty covered_reopen_refs on no-alt approval without blocker must be rejected.
        self.assertIn(
            "same-round",
            ai_status.continuation_approval_validation_error(
                task, dict(issued, covered_reopen_refs=[]), state=state
            )
            or "",
        )

        # Once consumed, coverage includes ONLY rounds 1 and 2 (never notes, recovery reopens, or round 3).
        consumed = dict(
            issued,
            status="consumed",
            consumed_at="2026-12-20T02:11:00Z",
            consumed_by="Orchestrator",
            consumed_task_event_version=issued["task_event_version"],
        )
        task["human_continuation_approval_history"] = [consumed]
        task.pop("human_continuation_approval", None)
        cov = ai_status.task_continuation_decision_coverage(task, "ODP-OBL-001", state=state)
        self.assertTrue(
            ai_status.continuation_decision_covers_event(
                cov,
                event_kind="reopen",
                event_id="a" * 32,
                event_version=1,
                is_churn_reopen=True,
                reopen_count=1,
                event_at=v1_r1["at"],
            )
        )
        self.assertTrue(
            ai_status.continuation_decision_covers_event(
                cov,
                event_kind="reopen",
                event_id="b" * 32,
                event_version=2,
                is_churn_reopen=True,
                reopen_count=2,
                event_at=v1_r2["at"],
            )
        )
        self.assertFalse(
            ai_status.continuation_decision_covers_event(
                cov,
                event_kind="note",
                event_id="b" * 32,
                event_version=2,
                is_churn_reopen=True,
                reopen_count=2,
                event_at=v1_r2["at"],
            )
        )
        self.assertFalse(
            ai_status.continuation_decision_covers_event(
                cov,
                event_kind="reopen",
                event_id="c" * 32,
                event_version=3,
                is_churn_reopen=False,
                reopen_count=2,
                event_at="2026-12-20T02:04:00Z",
            )
        )
        self.assertFalse(
            ai_status.continuation_decision_covers_event(
                cov,
                event_kind="reopen",
                event_id="d" * 32,
                event_version=3,
                is_churn_reopen=True,
                reopen_count=3,
                event_at="2026-12-20T02:20:00Z",
            )
        )

        # 8 insufficient-evidence refusals: SystemExit, zero board mutation, zero nonce burn.
        refusals = (
            ("empty_history", dict(review_reopen_history=[])),
            (
                "recovery_only_history",
                dict(
                    review_reopen_history=[
                        dict(
                            v1_r2,
                            reason="control_plane_recovery",
                            category="control_plane_recovery",
                            is_churn=False,
                        )
                    ]
                ),
            ),
            ("missing_exact_round", dict(review_reopen_history=[copy.deepcopy(v1_r1)])),
            (
                "mismatched_round_owner",
                dict(review_reopen_history=[copy.deepcopy(v1_r1), dict(v1_r2, owner="Gemini")]),
            ),
            (
                "reopen_after_last_reassigned_at",
                dict(
                    review_reopen_history=[
                        copy.deepcopy(v1_r1),
                        dict(v1_r2, at="2026-12-20T02:06:00Z"),
                    ]
                ),
            ),
            ("malformed_last_reassigned_at", dict(review_churn_last_reassigned_at="not-a-timestamp")),
            ("previous_owner_mismatch", dict(review_churn_previous_owner="Gemini")),
            (
                "unclassified_open_human_blocker",
                dict(
                    blockers=[
                        {
                            "task_id": "ODP-OBL-001",
                            "owner": "Codex",
                            "waiting_for": "Human/Ops",
                            "message": "等待客戶書面同意",
                            "status": "open",
                        }
                    ]
                ),
            ),
        )
        for label, overrides in refusals:
            with self.subTest(case=label):
                neg_state = _no_alt_state(**overrides)
                before = copy.deepcopy(neg_state)
                nonce = f"nonce-refuse-{label}"
                with (
                    mock.patch.dict(os.environ, {"AI_NAME": "Human/Ops"}, clear=False),
                    mock.patch.object(ai_status, "append_log") as append_log,
                ):
                    with self.assertRaises(SystemExit):
                        ai_status.command_approve_continuation(
                            neg_state,
                            ["ODP-OBL-001", f"Must refuse {label}", "2099-01-01T00:00:00Z", nonce],
                        )
                self.assertEqual(neg_state, before)
                self.assertNotIn(nonce, neg_state.get("human_continuation_approval_nonce_registry") or {})
                append_log.assert_not_called()

    def test_overlapping_settled_threshold_and_active_no_alt_wait_binds_current_round(self) -> None:
        v1_reopens = [
            {
                "event_schema_version": 1,
                "event_id": f"{idx}" * 32,
                "event_version": idx,
                "task_id": "ODP-OBL-001",
                "count": idx,
                "at": f"2026-12-20T0{idx}:00:00Z",
                "by": "Claude",
                "owner": "Codex",
                "message": f"Round {idx}",
                "reason": "review_finding",
                "category": "substantive_review",
                "is_churn": True,
            }
            for idx in range(1, 5)
        ]
        consumed_threshold = {
            "approval_id": "apr-threshold-r2",
            "approval_type": "human_ops_continuation",
            "status": "consumed",
            "task_id": "ODP-OBL-001",
            "task_scope": "ODP-OBL-001",
            "scope": {"task_id": "ODP-OBL-001"},
            "reason": "Authorized round 2 threshold escalation",
            "issued_by": "Human/Ops",
            "issued_at": "2026-12-20T02:06:00Z",
            "expires_at": "2099-01-01T00:00:00Z",
            "nonce": "nonce-threshold-r2",
            "review_reopen_count": 2,
            "review_churn_escalated_at_count": 2,
            "task_event_version": 2,
            "covered_blocker_refs": [],
            "covered_reopen_refs": [
                {"event_schema_version": 1, "event_id": "1" * 32, "event_version": 1},
                {"event_schema_version": 1, "event_id": "2" * 32, "event_version": 2},
            ],
            "consumed_at": "2026-12-20T02:10:00Z",
            "consumed_by": "Orchestrator",
            "consumed_task_event_version": 2,
        }

        def _overlap_state(**overrides: Any) -> dict[str, Any]:
            extra_blockers = overrides.pop("blockers", [])
            task_overrides = {
                "owner": "Codex",
                "reviewer": "Claude",
                "review_reopen_count": 4,
                "review_churn_escalated_at_count": 2,
                "review_churn_escalated_at": "2026-12-20T02:05:00Z",
                "review_churn_continuation_consumed_at": "2026-12-20T02:10:00Z",
                "human_continuation_approval_history": [copy.deepcopy(consumed_threshold)],
                "review_churn_reassigned_at_count": 4,
                "review_churn_previous_owner": "Codex",
                "review_churn_last_reassigned_at": "2026-12-20T04:05:00Z",
                "review_churn_epoch_failed_owners": ["Gemini", "Codex"],
                "next": "Review churn fail-closed: no viable alternative owner available after 4 reviewer reopens.",
                "task_event_version": 4,
                "review_reopen_history": copy.deepcopy(v1_reopens),
                **overrides,
            }
            state = self._base_state(
                status="blocked",
                waiting_for="Human/Ops",
                blockers=extra_blockers,
                task_overrides=task_overrides,
            )
            state["tasks"][0].pop("approved_head", None)
            state["tasks"][0].pop("merge_route", None)
            return state

        state = _overlap_state()
        with (
            mock.patch.dict(os.environ, {"AI_NAME": "Human/Ops"}, clear=False),
            mock.patch.object(ai_status, "iso_now", return_value="2026-12-20T04:10:00Z"),
            mock.patch.object(ai_status, "append_log"),
            mock.patch("sys.stdout", new_callable=io.StringIO) as out,
        ):
            ai_status.command_approve_continuation(
                state,
                ["ODP-OBL-001", "Authorize round 4 no-alt wait", "2099-01-01T00:00:00Z", "nonce-overlap-r4"],
            )
            issued = json.loads(out.getvalue())
        task = state["tasks"][0]
        self.assertEqual(
            issued["covered_reopen_refs"],
            [
                {"event_schema_version": 1, "event_id": f"{idx}" * 32, "event_version": idx}
                for idx in range(1, 5)
            ],
        )
        self.assertEqual(issued["review_churn_escalated_at_count"], 2)
        self.assertEqual(issued["review_churn_reassigned_at_count"], 4)
        self.assertEqual(issued["review_churn_last_reassigned_at"], "2026-12-20T04:05:00Z")
        self.assertEqual(issued["review_churn_previous_owner"], "Codex")
        self.assertIsNone(ai_status.continuation_approval_validation_error(task, issued, state=state))

        # Omitting no-alt binding fields (falling back to stale round-2 threshold) must be rejected.
        stale_only = {
            k: v
            for k, v in issued.items()
            if k not in ai_status._NO_ALT_APPROVAL_FIELDS
        }
        self.assertIn(
            "settled threshold",
            ai_status.continuation_approval_validation_error(task, stale_only, state=state) or "",
        )
        # Partial no-alt binding or bool review_churn_escalated_at_count must be rejected.
        partial_no_alt = {k: v for k, v in issued.items() if k != "review_churn_last_reassigned_at"}
        self.assertIn(
            "does not match active candidate-exhaustion wait",
            ai_status.continuation_approval_validation_error(task, partial_no_alt, state=state) or "",
        )
        self.assertIn(
            "malformed",
            ai_status.continuation_approval_validation_error(
                task, dict(issued, review_churn_escalated_at_count=True), state=state
            )
            or "",
        )

        # Consumed coverage covers rounds 1-4 (never round 5 or notes).
        consumed = dict(
            issued,
            status="consumed",
            consumed_at="2026-12-20T04:11:00Z",
            consumed_by="Orchestrator",
            consumed_task_event_version=4,
        )
        task["human_continuation_approval_history"].append(consumed)
        task.pop("human_continuation_approval", None)
        cov = ai_status.task_continuation_decision_coverage(task, "ODP-OBL-001", state=state)
        for idx in range(1, 5):
            self.assertTrue(
                ai_status.continuation_decision_covers_event(
                    cov,
                    event_kind="reopen",
                    event_id=f"{idx}" * 32,
                    event_version=idx,
                    is_churn_reopen=True,
                    reopen_count=idx,
                    event_at=f"2026-12-20T0{idx}:00:00Z",
                )
            )
        self.assertFalse(
            ai_status.continuation_decision_covers_event(
                cov,
                event_kind="reopen",
                event_id="5" * 32,
                event_version=5,
                is_churn_reopen=True,
                reopen_count=5,
                event_at="2026-12-20T05:00:00Z",
            )
        )
        self.assertFalse(
            ai_status.continuation_decision_covers_event(
                cov,
                event_kind="note",
                event_id="4" * 32,
                event_version=4,
                is_churn_reopen=True,
                reopen_count=4,
                event_at="2026-12-20T04:00:00Z",
            )
        )

        # Insufficient round-4 evidence must refuse issuance even with stale round-2 threshold + rounds 1-2.
        for label, overrides in (
            ("missing_round_4", dict(review_reopen_history=copy.deepcopy(v1_reopens[:3]))),
            (
                "mismatched_round_4_owner",
                dict(
                    review_reopen_history=copy.deepcopy(v1_reopens[:3])
                    + [dict(v1_reopens[3], owner="Gemini")]
                ),
            ),
        ):
            with self.subTest(case=label):
                neg_state = _overlap_state(**overrides)
                before = copy.deepcopy(neg_state)
                nonce = f"nonce-overlap-refuse-{label}"
                with (
                    mock.patch.dict(os.environ, {"AI_NAME": "Human/Ops"}, clear=False),
                    mock.patch.object(ai_status, "append_log") as append_log,
                ):
                    with self.assertRaisesRegex(SystemExit, "same-round v1 review_reopen_history"):
                        ai_status.command_approve_continuation(
                            neg_state,
                            ["ODP-OBL-001", f"Refuse {label}", "2099-01-01T00:00:00Z", nonce],
                        )
                self.assertEqual(neg_state, before)
                self.assertNotIn(nonce, neg_state.get("human_continuation_approval_nonce_registry") or {})
                append_log.assert_not_called()

    def test_preupgrade_overlapping_receipt_validates_covers_and_fails_closed(self) -> None:
        v1_reopens = [
            {
                "event_schema_version": 1,
                "event_id": f"{idx}" * 32,
                "event_version": idx,
                "task_id": "ODP-OBL-001",
                "count": idx,
                "at": f"2026-12-20T0{idx}:00:00Z",
                "by": "Claude",
                "owner": "Codex",
                "message": f"Round {idx}",
                "reason": "review_finding",
                "category": "substantive_review",
                "is_churn": True,
            }
            for idx in range(1, 5)
        ]
        consumed_threshold = {
            "approval_id": "apr-threshold-r2",
            "approval_type": "human_ops_continuation",
            "status": "consumed",
            "task_id": "ODP-OBL-001",
            "task_scope": "ODP-OBL-001",
            "scope": {"task_id": "ODP-OBL-001"},
            "reason": "Authorized round 2 threshold escalation",
            "issued_by": "Human/Ops",
            "issued_at": "2026-12-20T02:06:00Z",
            "expires_at": "2099-01-01T00:00:00Z",
            "nonce": "nonce-pre-threshold-r2",
            "review_reopen_count": 2,
            "review_churn_escalated_at_count": 2,
            "task_event_version": 2,
            "covered_blocker_refs": [],
            "covered_reopen_refs": [
                {"event_schema_version": 1, "event_id": "1" * 32, "event_version": 1},
                {"event_schema_version": 1, "event_id": "2" * 32, "event_version": 2},
            ],
            "consumed_at": "2026-12-20T02:10:00Z",
            "consumed_by": "Orchestrator",
            "consumed_task_event_version": 2,
        }

        def _overlap_state(**overrides: Any) -> dict[str, Any]:
            extra_blockers = overrides.pop("blockers", [])
            task_overrides = {
                "owner": "Codex",
                "reviewer": "Claude",
                "review_reopen_count": 4,
                "review_churn_escalated_at_count": 2,
                "review_churn_escalated_at": "2026-12-20T02:05:00Z",
                "review_churn_continuation_consumed_at": "2026-12-20T02:10:00Z",
                "human_continuation_approval_history": [copy.deepcopy(consumed_threshold)],
                "review_churn_reassigned_at_count": 4,
                "review_churn_previous_owner": "Codex",
                "review_churn_last_reassigned_at": "2026-12-20T04:05:00Z",
                "review_churn_epoch_failed_owners": ["Gemini", "Codex"],
                "next": "Review churn fail-closed: no viable alternative owner available after 4 reviewer reopens.",
                "task_event_version": 4,
                "review_reopen_history": copy.deepcopy(v1_reopens),
                **overrides,
            }
            state = self._base_state(
                status="blocked",
                waiting_for="Human/Ops",
                blockers=extra_blockers,
                task_overrides=task_overrides,
            )
            state["tasks"][0].pop("approved_head", None)
            state["tasks"][0].pop("merge_route", None)
            return state

        def _preupgrade_receipt(task: dict[str, Any], **overrides: Any) -> dict[str, Any]:
            # Exact shape emitted by origin/dev:scripts/ai_status.py:8726-8747.
            receipt: dict[str, Any] = {
                "approval_id": "apr-preupgrade-r4",
                "approval_type": "human_ops_continuation",
                "blocker_authority_digest": ai_status.blocker_authority_digest(task),
                "blocker_provenance_id": (task.get("blocker_provenance") or {}).get("record_id"),
                "status": "issued",
                "task_id": "ODP-OBL-001",
                "task_scope": "ODP-OBL-001",
                "scope": {"task_id": "ODP-OBL-001"},
                "reason": "Pre-upgrade round 4 continuation",
                "issued_by": "Human/Ops",
                "issued_at": "2026-12-20T04:10:00Z",
                "expires_at": "2099-01-01T00:00:00Z",
                "nonce": "nonce-preupgrade-unit-r4",
                "review_reopen_count": 4,
                "review_churn_escalated_at_count": 2,
                "consumed_at": None,
                "consumed_by": None,
                "consumption_reason": None,
            }
            receipt.update(overrides)
            return receipt

        # Happy path: pre-upgrade receipt validates, resolves to active no_alt wait,
        # marks wait consumed even without review_churn_continuation_consumed_at, and
        # covers rounds 1..4 substantive churn reopens only.
        state = _overlap_state()
        task = state["tasks"][0]
        receipt = _preupgrade_receipt(task)
        self.assertIsNone(ai_status.continuation_approval_validation_error(task, receipt, state=state))
        self.assertEqual(
            ai_status._approval_review_churn_wait_bound(task, receipt),
            ai_status.ReviewChurnWaitBound(
                mode="no_alt",
                no_alt_count=4,
                no_alt_at="2026-12-20T04:05:00Z",
                no_alt_owner="Codex",
            ),
        )

        raw_consumed = dict(
            receipt,
            status="consumed",
            consumed_at="2026-12-20T04:11:00Z",
            consumed_by="Orchestrator",
        )
        task["human_continuation_approval_history"].append(raw_consumed)
        task.pop("review_churn_continuation_consumed_at", None)
        wait_after, err_after = ai_status._resolve_active_review_churn_wait(task, state=state)
        self.assertIsNone(wait_after)
        self.assertIn("already been consumed", err_after or "")

        cov = ai_status.task_continuation_decision_coverage(task, "ODP-OBL-001", state=state)
        for idx in range(1, 5):
            self.assertTrue(
                ai_status.continuation_decision_covers_event(
                    cov,
                    event_kind="reopen",
                    event_id=f"{idx}" * 32,
                    event_version=idx,
                    is_churn_reopen=True,
                    reopen_count=idx,
                    event_at=f"2026-12-20T0{idx}:00:00Z",
                )
            )
        self.assertFalse(
            ai_status.continuation_decision_covers_event(
                cov,
                event_kind="reopen",
                event_id="5" * 32,
                event_version=5,
                is_churn_reopen=True,
                reopen_count=5,
                event_at="2026-12-20T05:00:00Z",
            )
        )
        self.assertFalse(
            ai_status.continuation_decision_covers_event(
                cov,
                event_kind="note",
                event_id="4" * 32,
                event_version=4,
                is_churn_reopen=True,
                reopen_count=4,
                event_at="2026-12-20T04:00:00Z",
            )
        )
        self.assertFalse(
            ai_status.continuation_decision_covers_event(
                cov,
                event_kind="reopen",
                event_id="4" * 32,
                event_version=4,
                is_churn_reopen=False,
                reopen_count=4,
                event_at="2026-12-20T04:00:00Z",
            )
        )

        # Negative cases: all fail closed.
        negatives = (
            (
                "stale_v2_missing_no_alt",
                {},
                {"task_event_version": 4, "covered_reopen_refs": []},
                "settled threshold",
            ),
            (
                "v2_escalated_zero_missing_no_alt",
                {
                    "review_churn_escalated_at_count": 0,
                    "review_churn_escalated_at": "",
                    "review_churn_continuation_consumed_at": "",
                    "human_continuation_approval_history": [],
                },
                {"review_churn_escalated_at_count": 0, "task_event_version": 4},
                "does not match active candidate-exhaustion wait",
            ),
            (
                "missing_review_reopen_count",
                {},
                {"__drop__": ("review_reopen_count",)},
                "missing or malformed",
            ),
            (
                "bool_review_reopen_count",
                {},
                {"review_reopen_count": True},
                "malformed",
            ),
            (
                "wrong_round_2",
                {},
                {"review_reopen_count": 2},
                "does not match the task",
            ),
            (
                "wrong_round_3",
                {},
                {"review_reopen_count": 3},
                "does not match the task",
            ),
            (
                "wrong_escalated_count_1",
                {},
                {"review_churn_escalated_at_count": 1},
                "does not match the task",
            ),
            (
                "wrong_escalated_count_4",
                {},
                {"review_churn_escalated_at_count": 4},
                "does not match the task",
            ),
            (
                "no_alt_round_not_after_threshold",
                {
                    "review_reopen_count": 2,
                    "review_churn_reassigned_at_count": 2,
                    "review_reopen_history": copy.deepcopy(v1_reopens[:2]),
                },
                {"review_reopen_count": 2},
                "does not follow prior threshold",
            ),
            (
                "issued_before_no_alt_at",
                {},
                {"issued_at": "2026-12-20T04:04:59Z"},
                "predates the active candidate-exhaustion wait",
            ),
            (
                "issued_before_prior_consumption",
                {},
                {"issued_at": "2026-12-20T02:06:00Z"},
                "predates the active candidate-exhaustion wait",
            ),
            (
                "missing_prior_round_2_consumption",
                {"human_continuation_approval_history": []},
                {},
                "already been consumed|lacks verified consumption|settled threshold|review-churn",
            ),
            (
                "missing_round_4_reopen_evidence",
                {"review_reopen_history": copy.deepcopy(v1_reopens[:3])},
                {},
                "same-round v1 review_reopen_history",
            ),
            (
                "mismatched_round_4_owner",
                {
                    "review_reopen_history": copy.deepcopy(v1_reopens[:3])
                    + [dict(v1_reopens[3], owner="Gemini")]
                },
                {},
                "same-round v1 review_reopen_history",
            ),
            (
                "recovery_only_round_4",
                {
                    "review_reopen_history": copy.deepcopy(v1_reopens[:3])
                    + [
                        dict(
                            v1_reopens[3],
                            reason="control_plane_recovery",
                            category="control_plane_recovery",
                            is_churn=False,
                        )
                    ]
                },
                {},
                "same-round v1 review_reopen_history",
            ),
            (
                "missing_blocker_authority_digest",
                {},
                {"__drop__": ("blocker_authority_digest",)},
                "blocker_authority_digest is missing",
            ),
            (
                "mismatched_blocker_authority_digest",
                {},
                {"blocker_authority_digest": "0" * 64},
                "blocker authority does not match",
            ),
            (
                "wrong_task_id",
                {},
                {"task_id": "OTHER-TASK"},
                "task scope does not match",
            ),
            (
                "wrong_task_scope",
                {},
                {"task_scope": "OTHER-TASK"},
                "task_scope does not match",
            ),
            (
                "wrong_issuer",
                {},
                {"issued_by": "Claude"},
                "issuer is not Human/Ops",
            ),
            (
                "expired_receipt",
                {},
                {"expires_at": "2026-12-20T04:15:00Z"},
                "has expired",
            ),
            (
                "independent_open_human_blocker",
                {
                    "blockers": [
                        {
                            "task_id": "ODP-OBL-001",
                            "owner": "Codex",
                            "waiting_for": "Human/Ops",
                            "message": "等待客戶書面同意",
                            "status": "open",
                        }
                    ]
                },
                {},
                "verifiable review_churn",
            ),
        )
        for label, task_ov, receipt_ov, pattern in negatives:
            with self.subTest(case=label):
                neg_state = _overlap_state(**task_ov)
                neg_task = neg_state["tasks"][0]
                drop_keys = receipt_ov.get("__drop__", ())
                clean_ov = {k: v for k, v in receipt_ov.items() if k != "__drop__"}
                neg_receipt = _preupgrade_receipt(neg_task, **clean_ov)
                for key in drop_keys:
                    neg_receipt.pop(key, None)
                err = ai_status.continuation_approval_validation_error(
                    neg_task,
                    neg_receipt,
                    state=neg_state,
                    now=ai_status.parse_timestamp("2026-12-20T04:20:00Z"),
                )
                self.assertIsNotNone(err, f"expected refusal for {label}")
                self.assertRegex(err or "", pattern)


if __name__ == "__main__":
    unittest.main()
