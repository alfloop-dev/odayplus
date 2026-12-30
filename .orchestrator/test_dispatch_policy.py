import atexit
import copy
import json
import os
import shutil
import subprocess
import sys
import tempfile
import uuid
from contextlib import ExitStack
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest import mock

THIS_DIR = Path(__file__).resolve().parent
REPO_ROOT = THIS_DIR.parent
SCRIPTS_DIR = REPO_ROOT / "scripts"
if str(THIS_DIR) not in sys.path:
    sys.path.insert(0, str(THIS_DIR))
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import common
import dispatch_engine
import dispatch_policy
import pytest
import status_transition
import supervisor
import worker_workspace
from adapters.base import DeliveryRequest
from dispatch_policy import (
    DEFAULT_ACTIVE_WORKER_STATUSES,
    DEFAULT_ORPHANED_QUEUE_EVENT_GRACE_SECONDS,
    REASON_HELPER_CLAIM,
    REASON_OWNED_FINALIZE,
    REASON_OWNED_IN_PROGRESS,
    REASON_OWNED_READY,
    REASON_REVIEW_READY,
    dispatch_priority_reason,
    dispatch_reason_priority,
    is_execution_dispatch_reason,
    normalized_status_set,
    ready_dispatch_settings,
)


@pytest.mark.parametrize(
    ("reason", "expected"),
    [
        (REASON_REVIEW_READY, 0),
        (REASON_OWNED_FINALIZE, 1),
        (REASON_OWNED_IN_PROGRESS, 2),
        (REASON_OWNED_READY, 3),
        (REASON_HELPER_CLAIM, 4),
        ("discussion_planning_readout_dispatch", None),
        (None, None),
    ],
)
def test_dispatch_reason_priority_cases(reason: str | None, expected: int | None) -> None:
    assert dispatch_reason_priority(reason) == expected


@pytest.mark.parametrize(
    ("reason", "expected"),
    [
        (REASON_REVIEW_READY, True),
        (REASON_OWNED_FINALIZE, True),
        (REASON_OWNED_IN_PROGRESS, True),
        (REASON_OWNED_READY, True),
        (REASON_HELPER_CLAIM, True),
        ("discussion_planning_baton_dispatch", False),
        ("", False),
        (None, False),
    ],
)
def test_is_execution_dispatch_reason_cases(reason: str | None, expected: bool) -> None:
    assert is_execution_dispatch_reason(reason) is expected


@pytest.mark.parametrize(
    ("values", "default", "expected"),
    [
        (None, ["Done"], {"done"}),
        (["Review", "DONE"], ["todo"], {"review", "done"}),
        (("Blocked", 1), ["todo"], {"blocked", "1"}),
        ("Review_Approved", ["todo"], {"review_approved"}),
        ([], ["todo"], set()),
        ([None, ""], ["todo"], {"none", ""}),
    ],
)
def test_normalized_status_set_cases(
    values: object, default: list[str], expected: set[str]
) -> None:
    assert normalized_status_set(values, default) == expected


def test_ready_dispatch_settings_current_defaults() -> None:
    settings = ready_dispatch_settings({})

    assert settings["enabled"] is True
    assert settings["review_statuses"] == ["review"]
    assert settings["finalize_statuses"] == ["review_approved"]
    assert settings["owned_statuses"] == ["in_progress", "todo"]
    assert settings["dependency_done_statuses"] == ["done"]
    assert settings["worker_terminal_statuses"] == ["review", "done", "review_approved"]
    assert settings["active_worker_statuses"] == DEFAULT_ACTIVE_WORKER_STATUSES
    assert "max_dispatches_per_tick" not in settings
    assert (
        settings["orphaned_queue_event_grace_seconds"] == DEFAULT_ORPHANED_QUEUE_EVENT_GRACE_SECONDS
    )
    assert settings["helper_execution_lease"]["enabled"] is True
    assert settings["helper_execution_lease"]["claimable_statuses"] == ["todo", "in_progress"]
    assert settings["helper_execution_lease"]["require_owner_saturated"] is True


def test_ready_dispatch_settings_treats_missing_ready_dispatcher_as_defaults() -> None:
    assert ready_dispatch_settings({"ready_dispatcher": None})["review_statuses"] == ["review"]


def test_ready_dispatch_settings_preserves_configured_values() -> None:
    settings = ready_dispatch_settings(
        {
            "ready_dispatcher": {
                "review_statuses": ["needs_review"],
                "finalize_statuses": ["approved"],
                "owned_statuses": ["queued"],
                "max_dispatches_per_tick": 8,
            }
        }
    )

    assert settings["review_statuses"] == ["needs_review"]
    assert settings["finalize_statuses"] == ["approved"]
    assert settings["owned_statuses"] == ["queued"]
    assert settings["max_dispatches_per_tick"] == 8


def test_ready_dispatch_settings_uses_done_statuses_for_legacy_terminal_default() -> None:
    settings = ready_dispatch_settings({"ready_dispatcher": {"done_statuses": ["done"]}})

    assert settings["worker_terminal_statuses"] == ["done"]


def test_ready_dispatch_settings_explicit_worker_terminal_statuses_win() -> None:
    settings = ready_dispatch_settings(
        {
            "ready_dispatcher": {
                "done_statuses": ["done"],
                "worker_terminal_statuses": ["complete", "review_approved"],
            }
        }
    )

    assert settings["worker_terminal_statuses"] == ["complete", "review_approved"]


def test_ready_dispatch_settings_preserves_current_sidecar_and_queue_knobs() -> None:
    settings = ready_dispatch_settings(
        {
            "ready_dispatcher": {
                "sidecar_only_agents": ["Copilot"],
                "disabled_agents": ["Gemini"],
                "orphaned_queue_event_grace_seconds": 90,
            }
        }
    )

    assert settings["sidecar_only_agents"] == ["Copilot"]
    assert settings["disabled_agents"] == ["Gemini"]
    assert settings["orphaned_queue_event_grace_seconds"] == 90


def _init_test_git_repo(path: Path) -> str:
    path.mkdir(parents=True, exist_ok=True)
    subprocess.run(
        ["git", "init", "-b", "task/TEST-RETRY-001"], cwd=path, capture_output=True, check=True
    )
    subprocess.run(
        ["git", "config", "user.name", "Test Runner"], cwd=path, capture_output=True, check=True
    )
    subprocess.run(
        ["git", "config", "user.email", "test@example.com"],
        cwd=path,
        capture_output=True,
        check=True,
    )
    tracked_file = path / "README.md"
    tracked_file.write_text("# Test Repo\n", encoding="utf-8")
    subprocess.run(["git", "add", "README.md"], cwd=path, capture_output=True, check=True)
    subprocess.run(
        ["git", "commit", "-m", "Initial commit"], cwd=path, capture_output=True, check=True
    )
    head_proc = subprocess.run(
        ["git", "rev-parse", "HEAD"], cwd=path, capture_output=True, text=True, check=True
    )
    return head_proc.stdout.strip()


def _registered_task_checkout(tmp_path: Path, task: dict) -> tuple[dict, Path, str]:
    """The task's own registered worktree, and the config that leases it."""
    fleet = _NativeFleet(tmp_path, task)
    branch = f"task/{task['id']}"
    worktree = tmp_path / "worktrees" / "pantheon" / task["id"].lower()
    fleet.git(fleet.checkout, "worktree", "add", "-b", branch, str(worktree), "origin/dev")
    return fleet.config, worktree, fleet.base


def test_worktree_lease_block_with_zero_byte_ai_status_lock_suppresses_and_clearing_recovers_immediately(
    tmp_path: Path,
) -> None:
    task = {
        "id": "ORCH-DISPATCH-RETRY-AUTHORITY-001",
        "status": "in_progress",
        "owner": "Antigravity6",
        "reviewer": "Codex2",
        "depends_on": [],
    }
    task_map = {task["id"]: task}
    reason = "owned_in_progress_dispatch"

    config, repo_path, _head_sha = _registered_task_checkout(tmp_path, task)
    lock_file = repo_path / "ai-status.json.lock"
    lock_file.write_bytes(b"")
    state: dict = {}

    count = worker_workspace._record_worktree_lease_block(
        config,
        state,
        task_id=task["id"],
        refresh_status="skipped_dirty_worktree: 1 dirty change (1 untracked): ai-status.json.lock",
        message="Cannot lease isolated worker worktree: dirty changes",
        worktree_path=repo_path,
    )
    assert count == 1
    key = supervisor.normalize_agent_id(task["id"])
    entry = state["worker_worktree_lease_blocks"][key]
    entry["dispatch_signature"] = dispatch_engine.ready_dispatch_signature(task, reason, task_map)
    entry["last_at"] = (datetime.now(UTC) - timedelta(seconds=10)).strftime("%Y-%m-%dT%H:%M:%SZ")

    # 1. While ai-status.json.lock is present, worktree_block_still_matches_dispatch returns True (suppressed)
    assert (
        dispatch_engine.worktree_block_still_matches_dispatch(
            state,
            task,
            reason,
            task_map,
            retry_after_seconds=1800.0,
            config=config,
            target_agent=task["owner"],
        )
        is True
    )

    # 2. When operator clears the 0-byte ai-status.json.lock, it recovers eligibility on next tick without waiting 1800s
    lock_file.unlink()
    assert (
        dispatch_engine.worktree_block_still_matches_dispatch(
            state,
            task,
            reason,
            task_map,
            retry_after_seconds=1800.0,
            config=config,
            target_agent=task["owner"],
        )
        is False
    )


def test_worktree_lease_block_records_auditable_secret_free_state_identity(tmp_path: Path) -> None:
    repo_path = tmp_path / "worktree_identity"
    head_sha = _init_test_git_repo(repo_path)

    # Clean state
    clean_identity = worker_workspace.compute_worktree_state_identity(repo_path)
    assert clean_identity == f"clean:{head_sha}"

    # Dirty state (0-byte lock)
    lock_file = repo_path / "ai-status.json.lock"
    lock_file.write_bytes(b"")
    dirty_identity = worker_workspace.compute_worktree_state_identity(repo_path)
    assert dirty_identity.startswith("owner_dirty:")
    assert dirty_identity.endswith(f":{head_sha}")
    assert ":" in dirty_identity

    state: dict = {}
    config: dict = {}
    worker_workspace._record_worktree_lease_block(
        config,
        state,
        task_id="TASK-AUDIT-001",
        refresh_status="skipped_dirty_worktree: 1 dirty change",
        message="Dirty worktree refusal",
        worktree_path=repo_path,
    )
    key = supervisor.normalize_agent_id("TASK-AUDIT-001")
    entry = state["worker_worktree_lease_blocks"][key]
    assert entry["worktree_path"] == str(repo_path.resolve())
    assert entry["worktree_state_identity"] == dirty_identity


def test_first_dirty_block_fails_closed_and_records_state_without_provider_slot(
    tmp_path: Path,
) -> None:
    root_path = tmp_path / "worktrees_root"
    root_path.mkdir(parents=True, exist_ok=True)
    task_id = "TASK-PREFLIGHT-001"
    repo_worktree = root_path / "odayplus" / "task-preflight-001"
    head_sha = _init_test_git_repo(repo_worktree)

    # Put a 0-byte ai-status.json.lock in the worktree
    (repo_worktree / "ai-status.json.lock").write_bytes(b"")

    config = {
        "paths": {
            "status_file": str(repo_worktree / "ai-status.json"),
            "activity_log": str(root_path / "ai-activity-log.jsonl"),
        },
        "worker_worktrees": {
            "root": str(root_path),
        },
        "worker_runtime": {
            "lease_block_escalate_after": 5,
        },
    }
    state: dict = {}
    request = DeliveryRequest(
        agent_id="Antigravity6",
        provider="cli",
        delivery_mode="background",
        task_id=task_id,
        message="Please implement the feature.",
        reason="owned_ready_dispatch",
        metadata={
            "workspace_task_id": task_id,
            "task": {
                "id": task_id,
                "status": "todo",
                "owner": "Antigravity6",
                "reviewer": "Codex2",
                "branch": "task/TEST-RETRY-001",
            },
        },
    )

    # Preflight fails closed
    with (
        mock.patch.object(
            supervisor,
            "resolve_worker_base",
            return_value=(
                worker_workspace.WorkerBaseResolution("odayplus", "dev", head_sha, "origin/dev"),
                None,
            ),
        ),
        mock.patch.object(supervisor, "_existing_worktree_for_branch", return_value=repo_worktree),
    ):
        ok, message = worker_workspace.prepare_worker_workspace(
            config,
            state,
            request,
            queue_event_id="q-1",
            target_agent="Antigravity6",
        )
    assert ok is False
    assert "ai-status.json.lock" in (message or "")

    # Block entry is recorded with state identity and path
    key = supervisor.normalize_agent_id(task_id)
    entry = state["worker_worktree_lease_blocks"][key]
    assert entry["count"] == 1
    assert "skipped_dirty_worktree" in entry["refresh_status"]
    assert "ai-status.json.lock" in entry["refresh_status"]
    assert entry["worktree_path"] == str(repo_worktree.resolve())
    assert entry["worktree_state_identity"].startswith("owner_dirty:")


def test_dirty_worktree_committed_locally_recovers_immediately_without_remote_push(
    tmp_path: Path,
) -> None:
    task = {
        "id": "TASK-LOCAL-COMMIT-001",
        "status": "in_progress",
        "owner": "Antigravity6",
        "reviewer": "Codex2",
        "depends_on": [],
    }
    task_map = {task["id"]: task}
    reason = "owned_in_progress_dispatch"
    config, repo_path, _head_sha = _registered_task_checkout(tmp_path, task)
    (repo_path / "task_work.py").write_text("x = 1\n", encoding="utf-8")
    state: dict = {}

    worker_workspace._record_worktree_lease_block(
        config,
        state,
        task_id=task["id"],
        refresh_status="skipped_dirty_worktree: 1 untracked",
        message="Dirty worktree refusal",
        worktree_path=repo_path,
    )
    key = supervisor.normalize_agent_id(task["id"])
    entry = state["worker_worktree_lease_blocks"][key]
    entry["dispatch_signature"] = dispatch_engine.ready_dispatch_signature(task, reason, task_map)
    entry["last_at"] = (datetime.now(UTC) - timedelta(seconds=15)).strftime("%Y-%m-%dT%H:%M:%SZ")

    # Still dirty
    assert (
        dispatch_engine.worktree_block_still_matches_dispatch(
            state, task, reason, task_map, config=config, target_agent=task["owner"]
        ) is True
    )

    # Operator commits task-owned dirt locally
    subprocess.run(["git", "add", "task_work.py"], cwd=repo_path, capture_output=True, check=True)
    subprocess.run(
        ["git", "commit", "-m", "TASK-LOCAL-COMMIT-001: save work"],
        cwd=repo_path,
        capture_output=True,
        check=True,
    )

    # Now clean -> immediately eligible
    assert (
        dispatch_engine.worktree_block_still_matches_dispatch(
            state, task, reason, task_map, config=config, target_agent=task["owner"]
        )
        is False
    )


def test_unresolved_git_operation_suppresses_and_finishing_recovers_immediately(
    tmp_path: Path,
) -> None:
    task = {
        "id": "TASK-GIT-OP-001",
        "status": "in_progress",
        "owner": "Antigravity6",
        "reviewer": "Codex2",
        "depends_on": [],
    }
    task_map = {task["id"]: task}
    reason = "owned_in_progress_dispatch"
    config, repo_path, head_sha = _registered_task_checkout(tmp_path, task)
    merge_head = Path(_NativeFleet.git(repo_path, "rev-parse", "--absolute-git-dir")) / "MERGE_HEAD"
    merge_head.write_text(head_sha + "\n", encoding="utf-8")
    state: dict = {}

    worker_workspace._record_worktree_lease_block(
        config,
        state,
        task_id=task["id"],
        refresh_status="unresolved_git_operation",
        message="Git operation in progress",
        worktree_path=repo_path,
    )
    key = supervisor.normalize_agent_id(task["id"])
    entry = state["worker_worktree_lease_blocks"][key]
    entry["dispatch_signature"] = dispatch_engine.ready_dispatch_signature(task, reason, task_map)
    entry["last_at"] = (datetime.now(UTC) - timedelta(seconds=15)).strftime("%Y-%m-%dT%H:%M:%SZ")

    # In-progress git operation -> suppressed
    assert (
        dispatch_engine.worktree_block_still_matches_dispatch(
            state, task, reason, task_map, config=config, target_agent=task["owner"]
        ) is True
    )

    # Git operation finishes (e.g. merge completed / MERGE_HEAD cleared)
    merge_head.unlink()

    # Now clean and no git op -> immediately eligible
    assert (
        dispatch_engine.worktree_block_still_matches_dispatch(
            state, task, reason, task_map, config=config, target_agent=task["owner"]
        )
        is False
    )


def test_unrepaired_dirty_worktree_maintains_backoff_until_expiry(tmp_path: Path) -> None:
    repo_path = tmp_path / "worktree_backoff"
    _init_test_git_repo(repo_path)

    dirty_file = repo_path / "unrepaired.txt"
    dirty_file.write_text("still dirty\n", encoding="utf-8")

    task = {
        "id": "TASK-BACKOFF-001",
        "status": "in_progress",
        "owner": "Antigravity6",
        "reviewer": "Codex2",
        "depends_on": [],
    }
    task_map = {task["id"]: task}
    reason = "owned_in_progress_dispatch"
    config: dict = {}
    state: dict = {}

    worker_workspace._record_worktree_lease_block(
        config,
        state,
        task_id=task["id"],
        refresh_status="skipped_dirty_worktree: 1 untracked",
        message="Dirty worktree refusal",
        worktree_path=repo_path,
    )
    key = supervisor.normalize_agent_id(task["id"])
    entry = state["worker_worktree_lease_blocks"][key]
    entry["dispatch_signature"] = dispatch_engine.ready_dispatch_signature(task, reason, task_map)

    # Within retry window (100 seconds ago < 1800.0) -> suppressed
    entry["last_at"] = (datetime.now(UTC) - timedelta(seconds=100)).strftime("%Y-%m-%dT%H:%M:%SZ")
    assert (
        dispatch_engine.worktree_block_still_matches_dispatch(
            state, task, reason, task_map, retry_after_seconds=1800.0
        )
        is True
    )

    # After retry window expired (2000 seconds ago > 1800.0) -> eligible for periodic retry
    entry["last_at"] = (datetime.now(UTC) - timedelta(seconds=2000)).strftime("%Y-%m-%dT%H:%M:%SZ")
    assert (
        dispatch_engine.worktree_block_still_matches_dispatch(
            state, task, reason, task_map, retry_after_seconds=1800.0
        )
        is False
    )


def test_legacy_lease_block_without_worktree_path_maintains_suppression() -> None:
    task = {
        "id": "TASK-LEGACY-ENTRY-001",
        "status": "in_progress",
        "owner": "Antigravity6",
        "reviewer": "Codex2",
        "depends_on": [],
    }
    task_map = {task["id"]: task}
    reason = "owned_in_progress_dispatch"
    config: dict = {}
    state: dict = {}

    worker_workspace._record_worktree_lease_block(
        config,
        state,
        task_id=task["id"],
        refresh_status="skipped_dirty_worktree: legacy block",
        message="Legacy block without recorded path",
    )
    key = supervisor.normalize_agent_id(task["id"])
    entry = state["worker_worktree_lease_blocks"][key]
    entry["dispatch_signature"] = dispatch_engine.ready_dispatch_signature(task, reason, task_map)
    entry["last_at"] = (datetime.now(UTC) - timedelta(seconds=100)).strftime("%Y-%m-%dT%H:%M:%SZ")

    # Without worktree_path, entry cannot verify cleanliness -> maintains suppression
    assert "worktree_path" not in entry
    assert (
        dispatch_engine.worktree_block_still_matches_dispatch(
            state, task, reason, task_map, retry_after_seconds=1800.0
        )
        is True
    )


def test_missing_or_deleted_worktree_path_maintains_suppression(tmp_path: Path) -> None:
    deleted_path = tmp_path / "non_existent_worktree"
    task = {
        "id": "TASK-MISSING-WT-001",
        "status": "in_progress",
        "owner": "Antigravity6",
        "reviewer": "Codex2",
        "depends_on": [],
    }
    task_map = {task["id"]: task}
    reason = "owned_in_progress_dispatch"
    config: dict = {}
    state: dict = {}

    worker_workspace._record_worktree_lease_block(
        config,
        state,
        task_id=task["id"],
        refresh_status="skipped_dirty_worktree: missing worktree",
        message="Worktree deleted",
        worktree_path=deleted_path,
    )
    key = supervisor.normalize_agent_id(task["id"])
    entry = state["worker_worktree_lease_blocks"][key]
    entry["dispatch_signature"] = dispatch_engine.ready_dispatch_signature(task, reason, task_map)
    entry["last_at"] = (datetime.now(UTC) - timedelta(seconds=100)).strftime("%Y-%m-%dT%H:%M:%SZ")

    # Missing worktree path -> maintains suppression
    assert (
        dispatch_engine.worktree_block_still_matches_dispatch(
            state, task, reason, task_map, retry_after_seconds=1800.0
        )
        is True
    )


def test_worktree_with_materialized_context_seed_recovers_immediately(tmp_path: Path) -> None:
    task = {
        "id": "TASK-MAT-SEED-001",
        "status": "in_progress",
        "owner": "Antigravity6",
        "reviewer": "Codex2",
        "depends_on": [],
    }
    task_map = {task["id"]: task}
    reason = "owned_in_progress_dispatch"
    config, repo_path, head_sha = _registered_task_checkout(tmp_path, task)
    # Materialized seed file allowed by orchestrator
    guide_file = repo_path / "AI_COLLABORATION_GUIDE.md"
    guide_file.write_text("# Guide\n", encoding="utf-8")
    mat_paths = ["AI_COLLABORATION_GUIDE.md"]
    state: dict = {"worker_worktrees": {"leases": {task["id"]: {"materialized_context_files": mat_paths}}}}

    worker_workspace._record_worktree_lease_block(
        config,
        state,
        task_id=task["id"],
        refresh_status="skipped_dirty_worktree: materialized seed",
        message="Materialized seed",
        worktree_path=repo_path,
        materialized_paths=mat_paths,
    )
    key = supervisor.normalize_agent_id(task["id"])
    entry = state["worker_worktree_lease_blocks"][key]
    entry["dispatch_signature"] = dispatch_engine.ready_dispatch_signature(task, reason, task_map)
    entry["last_at"] = (datetime.now(UTC) - timedelta(seconds=10)).strftime("%Y-%m-%dT%H:%M:%SZ")

    # Orchestrator seed only -> recognized as handoff clean -> recovers immediately
    identity = worker_workspace.compute_worktree_state_identity(
        repo_path, materialized_paths=mat_paths
    )
    assert identity.startswith("orchestrator_seed_only:")
    assert identity.endswith(f":{head_sha}")
    assert (
        dispatch_engine.worktree_block_still_matches_dispatch(
            state, task, reason, task_map, config=config, target_agent=task["owner"]
        )
        is False
    )


#: The validated base a review submission's source provenance is bound to.
SOURCE_BASE_SHA = "5" * 40

#: The real Git reader behind the source-author rule. Tests about the rule
#: itself restore it and run against a real synthetic repository.
_READ_SOURCE_AUTHORS_FROM_GIT = dispatch_policy.immutable_review_source_authors


def _git_finds_the_recorded_authors(_config: dict, _task: dict, submission: dict) -> tuple:
    """Stand-in for the Git reader only, for tests about the queue's other gates.

    Their heads are synthetic SHAs with no repository behind them. The rest of
    the source-author rule -- binding to the submitted head and base,
    registration and every account pool -- still judges each dispatch.
    """
    return tuple(str(author).strip() for author in submission.get("source_authors") or ()), None


@pytest.fixture(autouse=True)
def _synthetic_heads_have_their_recorded_authors():
    with mock.patch.object(dispatch_policy, "immutable_review_source_authors", _git_finds_the_recorded_authors):
        yield


def _source_evidence(head: str, *authors: str, submitted_by: str | None = None) -> dict:
    """The source-author provenance `submit_review` records for a validated range."""
    authors = authors or ("Claude",)
    return {
        "source_head": head,
        "source_base": SOURCE_BASE_SHA,
        "source_authors": list(authors),
        "submitted_by": submitted_by or authors[0],
    }


def _register_ci_failure_actors(cfg: dict) -> dict:
    """The `_failed_ci_review_task` actors, as registered agents of their own pools."""
    cfg["agents"].setdefault(
        "antigravity",
        {"id": "antigravity", "display_name": "Antigravity", "provider": "antigravity"},
    )
    cfg["agents"].setdefault(
        "codex2",
        {"id": "codex2", "display_name": "Codex2", "provider": "codex", "account_pool": "codex2"},
    )
    return cfg


def _base_test_config() -> dict:
    return {
        "paths": {
            "status_file": "/tmp/status.json",
            "activity_log": "/tmp/activity.jsonl",
            "event_queue": "/tmp/events.jsonl",
        },
        "agents": {
            "claude": {
                "id": "claude",
                "display_name": "Claude",
                "provider": "claude",
                "slot_id": "slot-claude",
            },
            "antigravity7": {
                "id": "antigravity7",
                "display_name": "Antigravity7",
                "provider": "antigravity",
                "slot_id": "slot-antigravity",
            },
            "codex": {
                "id": "codex",
                "display_name": "Codex",
                "provider": "codex",
                "slot_id": "slot-codex",
            },
        },
        "ready_dispatcher": {
            "enabled": True,
            "helper_execution_lease": {
                "enabled": True,
                "claimable_statuses": ["todo", "in_progress"],
                "require_owner_saturated": True,
                "dispatch_sla_seconds": 600,
                "lease_seconds": 1800,
                "max_claims_per_tick": 4,
                "max_claims_per_agent": 2,
            },
        },
        "worker_runtime": {
            "heartbeat_stale_seconds": 300,
            "heartbeat_grace_seconds": 60,
        },
        "providers": {
            "claude": {"delivery_mode": "claude"},
            "antigravity": {"delivery_mode": "antigravity"},
            "codex": {"delivery_mode": "codex"},
        },
    }


def test_orphaned_in_progress_task_redispatched_to_available_owner() -> None:
    cfg = _base_test_config()
    task = {
        "id": "TASK-ORPHANED-001",
        "priority": "P2",
        "status": "in_progress",
        "owner": "Claude",
        "reviewer": "Codex",
        "depends_on": [],
        "last_update": "2026-08-20T10:00:00Z",
    }
    status = {"tasks": [task]}
    state = {
        "workers": {},
        "queue": {"events": {}},
    }
    queued_events: list[dict] = []

    with (
        mock.patch.object(supervisor, "load_status", return_value=status),
        mock.patch.object(supervisor, "load_event_queue", return_value=[]),
        mock.patch.object(supervisor, "commit_canonical_task_transition", return_value=True),
        mock.patch.object(supervisor, "write_activity_log"),
        mock.patch.object(supervisor, "agent_auto_dispatch_block_reason", return_value=None),
        mock.patch.object(
            supervisor, "queue_delivery_event", side_effect=lambda _c, evt: queued_events.append(evt) or True
        ),
    ):
        changed = supervisor.dispatch_ready_tasks(cfg, state, agent_ids_override=["antigravity7", "claude"])

    assert changed is True
    assert len(queued_events) == 1
    assert queued_events[0]["task_id"] == "TASK-ORPHANED-001"
    assert queued_events[0]["target_agent"] == "Claude"
    assert queued_events[0]["reason"] == "owned_in_progress_dispatch"
    assert "helper_execution_lease" not in task


def test_orphaned_in_progress_task_claimed_by_helper_when_owner_busy_and_sla_exceeded() -> None:
    cfg = _base_test_config()
    task = {
        "id": "TASK-ORPHANED-002",
        "priority": "P2",
        "status": "in_progress",
        "owner": "Claude",
        "reviewer": "Codex",
        "depends_on": [],
        "last_update": "2026-08-20T10:00:00Z",
    }
    busy_task = {
        "id": "TASK-BUSY-001",
        "priority": "P2",
        "status": "in_progress",
        "owner": "Claude",
        "reviewer": "Codex",
    }
    status = {"tasks": [task, busy_task]}
    state = {
        "workers": {
            "run-claude-busy": {
                "run_id": "run-claude-busy",
                "task_id": "TASK-BUSY-001",
                "logical_agent_id": "claude",
                "agent_id": "claude",
                "status": "running",
                "pid": 12345,
                "last_heartbeat_at": "2026-08-20T12:00:00Z",
                "request_snapshot": {"reason": "owned_in_progress_dispatch"},
            }
        },
        "queue": {"events": {}},
    }
    queued_events: list[dict] = []

    with (
        mock.patch.object(supervisor, "load_status", return_value=status),
        mock.patch.object(supervisor, "load_event_queue", return_value=[]),
        mock.patch.object(supervisor, "commit_canonical_task_transition", return_value=True),
        mock.patch.object(dispatch_engine, "commit_canonical_task_transition", create=True, return_value=True),
        mock.patch.object(supervisor, "write_activity_log"),
        mock.patch.object(supervisor, "agent_auto_dispatch_block_reason", return_value=None),
        mock.patch.object(supervisor, "pid_is_alive", return_value=True),
        mock.patch.object(
            supervisor, "queue_delivery_event", side_effect=lambda _c, evt: queued_events.append(evt) or True
        ),
    ):
        changed = supervisor.dispatch_ready_tasks(cfg, state, agent_ids_override=["antigravity7", "claude"])

    assert changed is True
    assert len(queued_events) == 1
    assert queued_events[0]["task_id"] == "TASK-ORPHANED-002"
    assert queued_events[0]["target_agent"] == "Antigravity7"
    assert queued_events[0]["reason"] == "helper_claim_dispatch"
    assert task["helper_execution_lease"]["claimed_by"] == "Antigravity7"
    assert task["helper_execution_lease"]["original_owner"] == "Claude"
    assert task["owner"] == "Claude"


def test_orphaned_in_progress_task_not_claimed_when_sla_not_exceeded() -> None:
    cfg = _base_test_config()
    now_iso = (datetime.now(UTC) - timedelta(seconds=30)).strftime("%Y-%m-%dT%H:%M:%SZ")
    task = {
        "id": "TASK-ORPHANED-003",
        "priority": "P2",
        "status": "in_progress",
        "owner": "Claude",
        "reviewer": "Codex",
        "depends_on": [],
        "last_update": now_iso,
    }
    status = {"tasks": [task]}
    state = {
        "workers": {
            "run-claude-busy": {
                "run_id": "run-claude-busy",
                "task_id": "TASK-BUSY-001",
                "logical_agent_id": "claude",
                "agent_id": "claude",
                "status": "running",
                "pid": 12345,
                "last_heartbeat_at": "2026-08-20T12:00:00Z",
                "request_snapshot": {"reason": "owned_in_progress_dispatch"},
            }
        },
        "queue": {"events": {}},
    }
    queued_events: list[dict] = []

    with (
        mock.patch.object(supervisor, "load_status", return_value=status),
        mock.patch.object(supervisor, "load_event_queue", return_value=[]),
        mock.patch.object(supervisor, "commit_canonical_task_transition", return_value=True),
        mock.patch.object(dispatch_engine, "commit_canonical_task_transition", create=True, return_value=True),
        mock.patch.object(supervisor, "write_activity_log"),
        mock.patch.object(supervisor, "agent_auto_dispatch_block_reason", return_value=None),
        mock.patch.object(supervisor, "pid_is_alive", return_value=True),
        mock.patch.object(
            supervisor, "queue_delivery_event", side_effect=lambda _c, evt: queued_events.append(evt) or True
        ),
    ):
        assert supervisor.dispatch_ready_tasks(cfg, state, agent_ids_override=["antigravity7", "claude"]) is False

    assert len(queued_events) == 0
    assert "helper_execution_lease" not in task


def test_orphaned_in_progress_task_redispatched_to_owner_when_owner_idle_even_if_sla_exceeded() -> None:
    cfg = _base_test_config()
    task = {
        "id": "TASK-ORPHANED-IDLE-001",
        "priority": "P2",
        "status": "in_progress",
        "owner": "Claude",
        "reviewer": "Codex",
        "depends_on": [],
        "last_update": "2026-08-20T10:00:00Z",
    }
    status = {"tasks": [task]}
    state = {
        "workers": {},
        "queue": {"events": {}},
    }
    queued_events: list[dict] = []

    with (
        mock.patch.object(supervisor, "load_status", return_value=status),
        mock.patch.object(supervisor, "load_event_queue", return_value=[]),
        mock.patch.object(supervisor, "commit_canonical_task_transition", return_value=True),
        mock.patch.object(dispatch_engine, "commit_canonical_task_transition", create=True, return_value=True),
        mock.patch.object(supervisor, "write_activity_log"),
        mock.patch.object(supervisor, "agent_auto_dispatch_block_reason", return_value=None),
        mock.patch.object(
            supervisor, "queue_delivery_event", side_effect=lambda _c, evt: queued_events.append(evt) or True
        ),
    ):
        changed = supervisor.dispatch_ready_tasks(cfg, state, agent_ids_override=["antigravity7", "claude"])

    assert changed is True
    assert len(queued_events) == 1
    assert queued_events[0]["task_id"] == "TASK-ORPHANED-IDLE-001"
    assert queued_events[0]["target_agent"] == "Claude"
    assert queued_events[0]["reason"] == "owned_in_progress_dispatch"
    assert "helper_execution_lease" not in task


def test_orphaned_in_progress_task_claimed_when_owner_paused_and_sla_exceeded() -> None:
    cfg = _base_test_config()
    cfg["ready_dispatcher"]["reviewer_failover"] = {"enabled": False}
    task = {
        "id": "TASK-ORPHANED-004",
        "priority": "P2",
        "status": "in_progress",
        "owner": "Claude",
        "reviewer": "Codex",
        "depends_on": [],
        "last_update": "2026-08-20T10:00:00Z",
    }
    status = {"tasks": [task]}
    state = {
        "workers": {},
        "queue": {"events": {}},
        "paused_agents": {"claude": "maintenance"},
    }
    queued_events: list[dict] = []

    def fake_block_reason(_cfg, _state, agent_id, _report=None):
        if agent_id == "claude":
            return "claude is paused"
        return None

    with (
        mock.patch.object(supervisor, "load_status", return_value=status),
        mock.patch.object(supervisor, "load_event_queue", return_value=[]),
        mock.patch.object(supervisor, "commit_canonical_task_transition", return_value=True),
        mock.patch.object(dispatch_engine, "commit_canonical_task_transition", create=True, return_value=True),
        mock.patch.object(supervisor, "write_activity_log"),
        mock.patch.object(supervisor, "agent_auto_dispatch_block_reason", side_effect=fake_block_reason),
        mock.patch.object(
            supervisor, "queue_delivery_event", side_effect=lambda _c, evt: queued_events.append(evt) or True
        ),
    ):
        changed = supervisor.dispatch_ready_tasks(cfg, state, agent_ids_override=["antigravity7", "claude"])

    assert changed is True
    assert len(queued_events) == 1
    assert queued_events[0]["target_agent"] == "Antigravity7"
    assert queued_events[0]["reason"] == "helper_claim_dispatch"


def test_active_runner_prevents_duplicate_owner_dispatch_and_helper_claim() -> None:
    cfg = _base_test_config()
    task = {
        "id": "TASK-ACTIVE-001",
        "priority": "P2",
        "status": "in_progress",
        "owner": "Claude",
        "reviewer": "Codex",
        "depends_on": [],
        "last_update": "2026-08-20T10:00:00Z",
    }
    status = {"tasks": [task]}
    state = {
        "workers": {
            "run-claude-active": {
                "run_id": "run-claude-active",
                "task_id": "TASK-ACTIVE-001",
                "logical_agent_id": "claude",
                "agent_id": "claude",
                "status": "running",
                "pid": 54321,
                "last_heartbeat_at": (datetime.now(UTC) - timedelta(seconds=10)).strftime("%Y-%m-%dT%H:%M:%SZ"),
                "request_snapshot": {"reason": "owned_in_progress_dispatch"},
            }
        },
        "queue": {"events": {}},
    }
    queued_events: list[dict] = []

    with (
        mock.patch.object(supervisor, "load_status", return_value=status),
        mock.patch.object(supervisor, "load_event_queue", return_value=[]),
        mock.patch.object(supervisor, "commit_canonical_task_transition", return_value=True),
        mock.patch.object(dispatch_engine, "commit_canonical_task_transition", create=True, return_value=True),
        mock.patch.object(supervisor, "write_activity_log"),
        mock.patch.object(supervisor, "agent_auto_dispatch_block_reason", return_value=None),
        mock.patch.object(supervisor, "pid_is_alive", return_value=True),
        mock.patch.object(
            supervisor, "queue_delivery_event", side_effect=lambda _c, evt: queued_events.append(evt) or True
        ),
    ):
        assert supervisor.dispatch_ready_tasks(cfg, state, agent_ids_override=["antigravity7", "claude"]) is False

    assert len(queued_events) == 0


def test_review_blocked_human_gate_and_dependency_tasks_never_claimed() -> None:
    cfg = _base_test_config()
    tasks = [
        {
            "id": "T-REV",
            "priority": "P2",
            "status": "review",
            "owner": "Claude",
            "reviewer": "Codex",
            "last_update": "2026-08-20T00:00:00Z",
            "review_submission": {
                "pr_number": 101,
                "branch": "task/T-REV",
                "base_branch": "dev",
                "remote_sha": "a" * 40,
            },
        },
        {"id": "T-BLOCK", "priority": "P2", "status": "blocked", "owner": "Claude", "reviewer": "Codex", "waiting_for": "Human/Ops", "last_update": "2026-08-20T00:00:00Z"},
        {"id": "T-HG", "priority": "P2", "status": "todo", "owner": "Claude", "reviewer": "Codex", "task_class": "human_gate", "last_update": "2026-08-20T00:00:00Z"},
        {"id": "T-NONDISP", "priority": "P2", "status": "in_progress", "owner": "Claude", "reviewer": "Codex", "non_dispatchable": True, "last_update": "2026-08-20T00:00:00Z"},
        {"id": "T-UNSAT", "priority": "P2", "status": "in_progress", "owner": "Claude", "reviewer": "Codex", "depends_on": ["NON-EXISTENT"], "last_update": "2026-08-20T00:00:00Z"},
    ]
    status = {"tasks": tasks}
    state = {"workers": {}, "queue": {"events": {}}}
    queued_events: list[dict] = []

    with (
        mock.patch.object(supervisor, "load_status", return_value=status),
        mock.patch.object(supervisor, "load_event_queue", return_value=[]),
        mock.patch.object(supervisor, "commit_canonical_task_transition", return_value=True),
        mock.patch.object(dispatch_engine, "commit_canonical_task_transition", create=True, return_value=True),
        mock.patch.object(supervisor, "write_activity_log"),
        mock.patch.object(supervisor, "agent_auto_dispatch_block_reason", return_value=None),
        mock.patch.object(
            supervisor, "queue_delivery_event", side_effect=lambda _c, evt: queued_events.append(evt) or True
        ),
    ):
        assert supervisor.dispatch_ready_tasks(cfg, state, agent_ids_override=["antigravity7"]) is False

    assert len(queued_events) == 0
    assert all("helper_execution_lease" not in t for t in tasks)


def test_dead_helper_lease_released_and_recovered_for_owner_redispatch() -> None:
    cfg = _base_test_config()
    task = {
        "id": "TASK-DEAD-LEASE-001",
        "priority": "P2",
        "status": "in_progress",
        "owner": "Claude",
        "reviewer": "Codex",
        "depends_on": [],
        "last_update": "2026-08-20T10:00:00Z",
        "helper_execution_lease": {
            "claimed_by": "Codex",
            "original_owner": "Claude",
            "run_id": "run-codex-dead",
            "generation": 1,
            "lease_expires_at": (datetime.now(UTC) + timedelta(minutes=20)).strftime("%Y-%m-%dT%H:%M:%SZ"),
        },
    }
    status = {"tasks": [task]}
    state = {
        "workers": {
            "run-codex-dead": {
                "run_id": "run-codex-dead",
                "task_id": "TASK-DEAD-LEASE-001",
                "status": "failed",
                "request_snapshot": {"reason": "helper_claim_dispatch"},
            }
        },
        "queue": {"events": {}},
    }
    queued_events: list[dict] = []

    with (
        mock.patch.object(supervisor, "load_status", return_value=status),
        mock.patch.object(supervisor, "load_event_queue", return_value=[]),
        mock.patch.object(supervisor, "commit_canonical_task_transition", return_value=True),
        mock.patch.object(dispatch_engine, "commit_canonical_task_transition", create=True, return_value=True),
        mock.patch.object(supervisor, "write_activity_log"),
        mock.patch.object(supervisor, "agent_auto_dispatch_block_reason", return_value=None),
        mock.patch.object(
            supervisor, "queue_delivery_event", side_effect=lambda _c, evt: queued_events.append(evt) or True
        ),
    ):
        changed = supervisor.dispatch_ready_tasks(cfg, state, agent_ids_override=["antigravity7", "claude"])

    assert changed is True
    assert "helper_execution_lease" not in task
    assert len(queued_events) == 1
    assert queued_events[0]["target_agent"] == "Claude"
    assert queued_events[0]["reason"] == "owned_in_progress_dispatch"


def test_dead_helper_lease_released_sets_changed_true_even_when_no_dispatches_queued() -> None:
    cfg = _base_test_config()
    task = {
        "id": "TASK-DEAD-LEASE-BLOCKED-001",
        "priority": "P2",
        "status": "in_progress",
        "owner": "Claude",
        "reviewer": "Codex",
        "non_dispatchable": True,
        "last_update": "2026-08-20T10:00:00Z",
        "helper_execution_lease": {
            "claimed_by": "Codex",
            "original_owner": "Claude",
            "run_id": "run-codex-dead",
            "generation": 1,
            "lease_expires_at": (datetime.now(UTC) + timedelta(minutes=20)).strftime("%Y-%m-%dT%H:%M:%SZ"),
        },
    }
    status = {"tasks": [task]}
    state = {
        "workers": {
            "run-codex-dead": {
                "run_id": "run-codex-dead",
                "task_id": "TASK-DEAD-LEASE-BLOCKED-001",
                "status": "failed",
                "request_snapshot": {"reason": "helper_claim_dispatch"},
            }
        },
        "queue": {"events": {}},
    }
    queued_events: list[dict] = []

    with (
        mock.patch.object(supervisor, "load_status", return_value=status),
        mock.patch.object(supervisor, "load_event_queue", return_value=[]),
        mock.patch.object(supervisor, "commit_canonical_task_transition", return_value=True),
        mock.patch.object(dispatch_engine, "commit_canonical_task_transition", create=True, return_value=True),
        mock.patch.object(supervisor, "write_activity_log"),
        mock.patch.object(supervisor, "agent_auto_dispatch_block_reason", return_value=None),
        mock.patch.object(
            supervisor, "queue_delivery_event", side_effect=lambda _c, evt: queued_events.append(evt) or True
        ),
    ):
        changed = supervisor.dispatch_ready_tasks(cfg, state, agent_ids_override=["antigravity7", "claude"])

    assert changed is True
    assert "helper_execution_lease" not in task
    assert len(queued_events) == 0


def test_active_helper_continues_executing_valid_lease() -> None:
    cfg = _base_test_config()
    expires = (datetime.now(UTC) + timedelta(minutes=15)).strftime("%Y-%m-%dT%H:%M:%SZ")
    task = {
        "id": "TASK-ACTIVE-LEASE-001",
        "priority": "P2",
        "status": "in_progress",
        "owner": "Claude",
        "reviewer": "Codex",
        "depends_on": [],
        "last_update": "2026-08-20T10:00:00Z",
        "helper_execution_lease": {
            "claimed_by": "Antigravity7",
            "original_owner": "Claude",
            "generation": 1,
            "lease_expires_at": expires,
        },
    }
    status = {"tasks": [task]}
    state = {
        "workers": {},
        "queue": {"events": {}},
    }
    queued_events: list[dict] = []

    with (
        mock.patch.object(supervisor, "load_status", return_value=status),
        mock.patch.object(supervisor, "load_event_queue", return_value=[]),
        mock.patch.object(supervisor, "commit_canonical_task_transition", return_value=True),
        mock.patch.object(dispatch_engine, "commit_canonical_task_transition", create=True, return_value=True),
        mock.patch.object(supervisor, "write_activity_log"),
        mock.patch.object(supervisor, "agent_auto_dispatch_block_reason", return_value=None),
        mock.patch.object(
            supervisor, "queue_delivery_event", side_effect=lambda _c, evt: queued_events.append(evt) or True
        ),
    ):
        changed = supervisor.dispatch_ready_tasks(cfg, state, agent_ids_override=["antigravity7"])

    assert changed is True
    assert len(queued_events) == 1
    assert queued_events[0]["target_agent"] == "Antigravity7"
    assert queued_events[0]["reason"] == "helper_claim_dispatch"
    assert task["helper_execution_lease"]["generation"] == 1


def test_helper_owner_is_saturated_unit_cases() -> None:
    cfg = _base_test_config()
    helper_cfg = {"dispatch_sla_seconds": 600, "require_owner_saturated": True}
    task = {
        "id": "T-1",
        "owner": "Claude",
        "reviewer": "Codex",
        "last_update": "2026-08-20T10:00:00Z",
    }
    now = datetime(2026, 8, 20, 11, 0, 0, tzinfo=UTC)

    # 1. Idle owner with full agents list -> False (not saturated)
    assert dispatch_engine.helper_owner_is_saturated(
        cfg, task, {"Claude": []}, helper_cfg, now=now
    ) is False

    # 2. Busy owner (load 1 >= capacity 1), SLA exceeded -> True
    assert dispatch_engine.helper_owner_is_saturated(
        cfg, task, {"Claude": [1234]}, helper_cfg, now=now
    ) is True

    # 3. Paused owner, SLA exceeded -> True
    state_paused = {
        "provider_guardrails": {
            "dispatch_pauses": {"claude": {"blocked_until": "2099-01-01T00:00:00Z"}}
        }
    }
    assert dispatch_engine.helper_owner_is_saturated(
        cfg, task, {"Claude": []}, helper_cfg, state=state_paused, now=now
    ) is True

    # 4. Fresh task (SLA not exceeded), busy owner -> False (require_owner_saturated is True, but SLA not exceeded)
    fresh_task = {
        "id": "T-2",
        "owner": "Claude",
        "reviewer": "Codex",
        "last_update": "2026-08-20T10:55:00Z",
    }
    assert dispatch_engine.helper_owner_is_saturated(
        cfg, fresh_task, {"Claude": [1234]}, helper_cfg, now=now
    ) is False

    # 5. Non-existent owner -> True
    missing_owner_task = {
        "id": "T-3",
        "owner": "NonExistentAgent",
        "reviewer": "Codex",
        "last_update": "2026-08-20T10:00:00Z",
    }
    assert dispatch_engine.helper_owner_is_saturated(
        cfg, missing_owner_task, {}, helper_cfg, now=now
    ) is True



def _promotion_event_and_task() -> tuple[dict, dict, dict[str, dict]]:
    """A wake queued while the task was `todo`, consumed after the owner started it."""
    task = {
        "id": "TASK-PROMOTION-001",
        "status": "todo",
        "owner": "Claude",
        "reviewer": "Codex",
        "depends_on": [],
    }
    task_map = {task["id"]: task}
    event = supervisor.build_dispatch_event(task, "Claude", REASON_OWNED_READY, task_map)
    event["event_key"] = event["key"]
    event["target_display_name"] = "Claude"
    task["status"] = "in_progress"
    return event, task, task_map


def test_owner_starting_task_after_wake_is_queued_is_not_stale() -> None:
    cfg = _base_test_config()
    with mock.patch.object(supervisor, "resolve_task_progress_head", return_value=None):
        event, _task, task_map = _promotion_event_and_task()
        assert supervisor.stale_dispatch_skip_message(cfg, event, task_map) is None


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("reviewer", "Antigravity7"),
        ("owner", "Antigravity7"),
        ("depends_on", ["TASK-PROMOTION-DEP-001"]),
    ],
)
def test_authority_change_during_status_promotion_still_stales_wake(field: str, value: object) -> None:
    """R8/R12: only `status` may drift; owner/reviewer/dependency edges may not.

    Re-deriving eligibility inside the exemption would exempt every signature
    component at once, so a wake queued before a reviewer swap or a `depends_on`
    rewrite would still fire under the pre-change authority snapshot.
    """
    cfg = _base_test_config()
    with mock.patch.object(supervisor, "resolve_task_progress_head", return_value=None):
        event, task, task_map = _promotion_event_and_task()
        task_map["TASK-PROMOTION-DEP-001"] = {
            "id": "TASK-PROMOTION-DEP-001",
            "status": "done",
            "owner": "Codex",
            "reviewer": "Claude",
            "depends_on": [],
        }
        task[field] = value
        message = supervisor.stale_dispatch_skip_message(cfg, event, task_map) or ""

    assert "no longer eligible" in message or "task state changed" in message, message


def test_status_demotion_after_wake_is_queued_is_stale() -> None:
    """`in_progress -> todo` is a reset, not a promotion, and must not be exempt."""
    cfg = _base_test_config()
    task = {
        "id": "TASK-DEMOTION-001",
        "status": "in_progress",
        "owner": "Claude",
        "reviewer": "Codex",
        "depends_on": [],
    }
    task_map = {task["id"]: task}
    with mock.patch.object(supervisor, "resolve_task_progress_head", return_value=None):
        event = supervisor.build_dispatch_event(task, "Claude", REASON_OWNED_IN_PROGRESS, task_map)
        event["event_key"] = event["key"]
        event["target_display_name"] = "Claude"
        task["status"] = "todo"
        message = supervisor.stale_dispatch_skip_message(cfg, event, task_map) or ""

    assert "no longer eligible" in message or "task state changed" in message, message


def _dead_lease_fixture() -> tuple[dict, dict, dict]:
    task = {
        "id": "TASK-DEAD-LEASE-ABORT-001",
        "priority": "P2",
        "status": "in_progress",
        "owner": "Claude",
        "reviewer": "Codex",
        "depends_on": [],
        "last_update": "2026-08-20T10:00:00Z",
        "helper_execution_lease": {
            "claimed_by": "Codex",
            "original_owner": "Claude",
            "run_id": "run-codex-dead",
            "generation": 1,
            "lease_expires_at": (datetime.now(UTC) + timedelta(minutes=20)).strftime("%Y-%m-%dT%H:%M:%SZ"),
        },
    }
    status = {"tasks": [task]}
    state = {
        "workers": {
            "run-codex-dead": {
                "run_id": "run-codex-dead",
                "task_id": task["id"],
                "status": "failed",
                "request_snapshot": {"reason": "helper_claim_dispatch"},
            }
        },
        "queue": {"events": {}},
    }
    return task, status, state


def test_release_dead_helper_claims_reports_commit_failure_separately_from_no_op() -> None:
    """One boolean cannot say whether nothing needed releasing or the write failed."""
    cfg = _base_test_config()
    _task, status, state = _dead_lease_fixture()

    with (
        mock.patch.object(supervisor, "write_activity_log"),
        mock.patch.object(supervisor, "commit_canonical_task_transition", return_value=False),
    ):
        assert supervisor.release_dead_helper_claims(cfg, state, status) == (False, False)

    clean_status = {"tasks": [{"id": "TASK-NO-LEASE-001", "status": "todo", "owner": "Claude"}]}
    with (
        mock.patch.object(supervisor, "write_activity_log"),
        mock.patch.object(supervisor, "commit_canonical_task_transition", return_value=True),
    ):
        assert supervisor.release_dead_helper_claims(cfg, {"workers": {}}, clean_status) == (False, True)


def test_dispatch_aborts_when_dead_lease_release_fails_to_commit() -> None:
    """The leases are already popped in memory; dispatching on that view leaks slots."""
    cfg = _base_test_config()
    _task, status, state = _dead_lease_fixture()
    queued_events: list[dict] = []

    with (
        mock.patch.object(supervisor, "load_status", return_value=status),
        mock.patch.object(supervisor, "load_event_queue", return_value=[]),
        mock.patch.object(supervisor, "commit_canonical_task_transition", return_value=False),
        mock.patch.object(supervisor, "write_activity_log"),
        mock.patch.object(supervisor, "agent_auto_dispatch_block_reason", return_value=None),
        mock.patch.object(
            supervisor, "queue_delivery_event", side_effect=lambda _c, evt: queued_events.append(evt) or True
        ),
    ):
        changed = supervisor.dispatch_ready_tasks(cfg, state, agent_ids_override=["antigravity7", "claude"])

    assert changed is False
    assert queued_events == []


def test_capacity_reconcile_aborts_when_dead_lease_release_fails_to_commit() -> None:
    """Pre-refactor behaviour: the Chair must not size capacity off an uncommitted release."""
    cfg = _base_test_config()
    _task, status, state = _dead_lease_fixture()

    with (
        mock.patch.object(supervisor, "load_status", return_value=status),
        mock.patch.object(supervisor, "load_provider_report", return_value={}),
        mock.patch.object(supervisor, "commit_canonical_task_transition", return_value=False),
        mock.patch.object(supervisor, "write_activity_log"),
        mock.patch.object(supervisor.capacity_controller, "evaluate_chair") as evaluate_chair,
    ):
        assert supervisor.reconcile_capacity_controller(cfg, state) is False

    evaluate_chair.assert_not_called()


def test_narrowed_claimable_statuses_are_reported_once_per_config_change() -> None:
    """A default the live config overrides must not fail silently.

    `ready_dispatch_settings` seeds `claimable_statuses` with `setdefault`, so an
    explicit value in the control plane's gitignored `config.json` wins and the
    whole helper-claim path for `in_progress` never executes -- with every test
    still green. This is the signal that tells those two states apart.
    """
    cfg = _base_test_config()
    cfg["ready_dispatcher"]["helper_execution_lease"]["claimable_statuses"] = ["todo"]
    state: dict = {}
    entries: list[dict] = []

    with mock.patch.object(
        supervisor, "write_activity_log", side_effect=lambda _c, entry: entries.append(entry)
    ):
        assert dispatch_engine.report_narrowed_helper_claimable_statuses(cfg, state) is True
        # Debounced: an unchanged configuration is not re-reported every tick.
        assert dispatch_engine.report_narrowed_helper_claimable_statuses(cfg, state) is False

    assert len(entries) == 1
    assert entries[0]["type"] == "helper_claim_statuses_narrowed"
    assert entries[0]["detail"]["missing"] == ["in_progress"]

    cfg["ready_dispatcher"]["helper_execution_lease"]["claimable_statuses"] = ["todo", "in_progress"]
    with mock.patch.object(
        supervisor, "write_activity_log", side_effect=lambda _c, entry: entries.append(entry)
    ):
        assert dispatch_engine.report_narrowed_helper_claimable_statuses(cfg, state) is True

    assert entries[-1]["type"] == "helper_claim_statuses_narrowed_cleared"


def test_default_claimable_statuses_are_not_reported_as_narrowed() -> None:
    cfg = _base_test_config()
    state: dict = {}
    with mock.patch.object(supervisor, "write_activity_log") as write_log:
        assert dispatch_engine.report_narrowed_helper_claimable_statuses(cfg, state) is False
    write_log.assert_not_called()


def test_empty_agent_override_does_not_make_every_owner_undispatchable() -> None:
    """`[]` means "no subset given", the same as it does for the rotation list.

    Reading it as "no agent is dispatchable" made `helper_owner_is_saturated`
    return True for every healthy owner, handing idle owners' tasks to helpers.
    """
    cfg = _base_test_config()
    task = {
        "id": "TASK-EMPTY-OVERRIDE-001",
        "priority": "P2",
        "status": "in_progress",
        "owner": "Claude",
        "reviewer": "Codex",
        "depends_on": [],
        "last_update": "2026-08-20T10:00:00Z",
    }
    status = {"tasks": [task]}
    state = {"workers": {}, "queue": {"events": {}}}
    queued_events: list[dict] = []

    with (
        mock.patch.object(supervisor, "load_status", return_value=status),
        mock.patch.object(supervisor, "load_event_queue", return_value=[]),
        mock.patch.object(supervisor, "commit_canonical_task_transition", return_value=True),
        mock.patch.object(supervisor, "write_activity_log"),
        mock.patch.object(supervisor, "agent_auto_dispatch_block_reason", return_value=None),
        mock.patch.object(
            supervisor, "queue_delivery_event", side_effect=lambda _c, evt: queued_events.append(evt) or True
        ),
    ):
        supervisor.dispatch_ready_tasks(cfg, state, agent_ids_override=[])

    assert [evt["reason"] for evt in queued_events] == ["owned_in_progress_dispatch"]
    assert queued_events[0]["target_agent"] == "Claude"
    assert "helper_execution_lease" not in task


def test_review_approved_task_not_dispatched_for_review_on_poll_or_restart() -> None:
    cfg = _base_test_config()
    task = {
        "id": "TASK-APPROVED-001",
        "priority": "P1",
        "status": "review_approved",
        "owner": "Claude",
        "reviewer": "Codex",
        "approved_head": "1111111122222222333333334444444455555555",
        "depends_on": [],
        "last_update": "2026-08-20T10:00:00Z",
    }
    status = {"tasks": [task]}
    state = {"workers": {}, "queue": {"events": {}}}
    queued_events: list[dict] = []

    assert dispatch_engine.is_task_review_dispatch_eligible(cfg, task, "Codex") is False
    assert supervisor.is_task_review_dispatch_eligible(cfg, task, "Codex") is False
    assert supervisor.dispatch_priority_for_task(cfg, task, "Codex", task_map={"TASK-APPROVED-001": task}) is None

    with (
        mock.patch.object(supervisor, "load_status", return_value=status),
        mock.patch.object(supervisor, "load_event_queue", return_value=[]),
        mock.patch.object(supervisor, "commit_canonical_task_transition", return_value=True),
        mock.patch.object(dispatch_engine, "commit_canonical_task_transition", create=True, return_value=True),
        mock.patch.object(supervisor, "write_activity_log"),
        mock.patch.object(supervisor, "agent_auto_dispatch_block_reason", return_value=None),
        mock.patch.object(
            supervisor, "queue_delivery_event", side_effect=lambda _c, evt: queued_events.append(evt) or True
        ),
    ):
        supervisor.dispatch_ready_tasks(cfg, state, agent_ids_override=["codex"])

    assert len(queued_events) == 0


def test_merge_routed_queued_task_not_dispatched_for_review_on_poll_or_restart() -> None:
    cfg = _base_test_config()
    task = {
        "id": "TASK-QUEUED-001",
        "priority": "P1",
        "status": "review",
        "owner": "Claude",
        "reviewer": "Codex",
        "merge_route": {
            "head": "1111111122222222333333334444444455555555",
            "route": "queued",
            "pr_number": 101,
            "at": "2026-08-20T10:00:00Z",
            "attempts": 1,
        },
        "depends_on": [],
        "last_update": "2026-08-20T10:00:00Z",
    }
    status = {"tasks": [task]}
    state = {"workers": {}, "queue": {"events": {}}}
    queued_events: list[dict] = []

    assert dispatch_engine.is_task_review_dispatch_eligible(cfg, task, "Codex") is False
    assert supervisor.is_task_review_dispatch_eligible(cfg, task, "Codex") is False
    assert supervisor.dispatch_priority_for_task(cfg, task, "Codex", task_map={"TASK-QUEUED-001": task}) is None

    with (
        mock.patch.object(supervisor, "load_status", return_value=status),
        mock.patch.object(supervisor, "load_event_queue", return_value=[]),
        mock.patch.object(supervisor, "commit_canonical_task_transition", return_value=True),
        mock.patch.object(dispatch_engine, "commit_canonical_task_transition", create=True, return_value=True),
        mock.patch.object(supervisor, "write_activity_log"),
        mock.patch.object(supervisor, "agent_auto_dispatch_block_reason", return_value=None),
        mock.patch.object(
            supervisor, "queue_delivery_event", side_effect=lambda _c, evt: queued_events.append(evt) or True
        ),
    ):
        supervisor.dispatch_ready_tasks(cfg, state, agent_ids_override=["codex"])

    assert len(queued_events) == 0


def test_stale_wake_for_review_ready_skipped_when_task_approved_or_merge_routed() -> None:
    cfg = _base_test_config()
    task = {
        "id": "TASK-WAKE-001",
        "status": "review",
        "owner": "Claude",
        "reviewer": "Codex",
        "review_submission": {
            "pr_number": 101,
            "branch": "task/TASK-WAKE-001",
            "base_branch": "dev",
            "remote_sha": "a" * 40,
            **_source_evidence("a" * 40, "Claude"),
        },
        "depends_on": [],
    }
    task_map = {task["id"]: task}

    # Positive: while in review with CI success and without approval or merge_route, wake is not stale
    with (
        mock.patch.object(supervisor.runtime_ai_status, "resolve_task_sha", return_value="a" * 40),
        mock.patch.object(supervisor.runtime_ai_status, "task_pr_ci_status", return_value=("OPEN", "success")),
    ):
        event = supervisor.build_dispatch_event(task, "Codex", REASON_REVIEW_READY, task_map)
        event["event_key"] = event["key"]
        event["target_display_name"] = "Codex"
        assert supervisor.stale_dispatch_skip_message(cfg, event, task_map) is None

    # Case 1: Task becomes review_approved
    task["status"] = "review_approved"
    task["approved_head"] = "1111111122222222333333334444444455555555"
    with (
        mock.patch.object(supervisor.runtime_ai_status, "resolve_task_sha", return_value="a" * 40),
        mock.patch.object(supervisor.runtime_ai_status, "task_pr_ci_status", return_value=("OPEN", "success")),
    ):
        assert supervisor.current_dispatch_event_key(cfg, event, task_map) is None
        skip_msg = supervisor.stale_dispatch_skip_message(cfg, event, task_map)
        assert skip_msg is not None
        assert "no longer eligible" in skip_msg

    # Case 2: Task has merge_route=queued matching current submitted head
    task["status"] = "review"
    task.pop("approved_head", None)
    task["merge_route"] = {"head": "a" * 40, "route": "queued"}
    with (
        mock.patch.object(supervisor.runtime_ai_status, "resolve_task_sha", return_value="a" * 40),
        mock.patch.object(supervisor.runtime_ai_status, "task_pr_ci_status", return_value=("OPEN", "success")),
    ):
        assert supervisor.current_dispatch_event_key(cfg, event, task_map) is None
        skip_msg = supervisor.stale_dispatch_skip_message(cfg, event, task_map)
        assert skip_msg is not None
        assert "no longer eligible" in skip_msg

    # Case 3: Task has stale merge_route for a prior head (PR#1175 pattern)
    # The wake is NOT stale and the task IS eligible for review on the new head
    task["merge_route"] = {"head": "b" * 40, "route": "queued"}
    with (
        mock.patch.object(supervisor.runtime_ai_status, "resolve_task_sha", return_value="a" * 40),
        mock.patch.object(supervisor.runtime_ai_status, "task_pr_ci_status", return_value=("OPEN", "success")),
    ):
        assert supervisor.current_dispatch_event_key(cfg, event, task_map) == event["key"]
        assert supervisor.stale_dispatch_skip_message(cfg, event, task_map) is None


def test_pr1175_reproduction_prior_queued_route_does_not_block_repaired_new_head_review() -> None:
    """PR#1175: prior queued route head a801faf5经owner CI repair后current submitted head 0b3e1987,

    CI success, mergeQueueEntry null. The stale prior merge_route must not suppress reviewer dispatch.
    """
    cfg = _base_test_config()
    stale_head = "a801faf568b66e700f8691b02ceeec8358fa2aa9"
    new_head = "0b3e19870b3e19870b3e19870b3e19870b3e1987"
    task = {
        "id": "ODP-TEST-PR1175-001",
        "priority": "P1",
        "status": "review",
        "owner": "Claude",
        "reviewer": "Codex",
        "review_submission": {
            "pr_number": 1175,
            "branch": "task/ODP-TEST-PR1175-001",
            "base_branch": "dev",
            "remote_sha": new_head,
            **_source_evidence(new_head, "Claude"),
        },
        "merge_route": {
            "head": stale_head,
            "route": "queued",
            "pr_number": 1175,
            "at": "2026-09-05T00:10:56Z",
            "attempts": 1,
        },
        "depends_on": [],
        "last_update": "2026-09-05T00:53:14Z",
    }
    status = {"tasks": [task]}
    state = {"workers": {}, "queue": {"events": {}}}
    queued_events: list[dict] = []

    # 1. Verification: is_task_review_dispatch_eligible is True on new head despite stale merge_route
    with (
        mock.patch.object(supervisor.runtime_ai_status, "resolve_task_sha", return_value=new_head),
        mock.patch.object(supervisor.runtime_ai_status, "task_pr_ci_status", return_value=("OPEN", "success")),
    ):
        assert dispatch_engine.is_task_review_dispatch_eligible(cfg, task, "Codex") is True
        assert supervisor.is_task_review_dispatch_eligible(cfg, task, "Codex") is True
        assert supervisor.dispatch_priority_for_task(cfg, task, "Codex", task_map={"ODP-TEST-PR1175-001": task}) == 0

    # 2. Verification: dispatch_ready_tasks dispatches reviewer Codex
    with (
        mock.patch.object(supervisor.runtime_ai_status, "resolve_task_sha", return_value=new_head),
        mock.patch.object(supervisor.runtime_ai_status, "task_pr_ci_status", return_value=("OPEN", "success")),
        mock.patch.object(supervisor, "load_status", return_value=status),
        mock.patch.object(supervisor, "load_event_queue", return_value=[]),
        mock.patch.object(supervisor, "commit_canonical_task_transition", return_value=True),
        mock.patch.object(dispatch_engine, "commit_canonical_task_transition", create=True, return_value=True),
        mock.patch.object(supervisor, "write_activity_log"),
        mock.patch.object(supervisor, "agent_auto_dispatch_block_reason", return_value=None),
        mock.patch.object(
            supervisor, "queue_delivery_event", side_effect=lambda _c, evt: queued_events.append(evt) or True
        ),
    ):
        changed = supervisor.dispatch_ready_tasks(cfg, state, agent_ids_override=["codex"])

    assert changed is True
    assert len(queued_events) == 1
    assert queued_events[0]["task_id"] == "ODP-TEST-PR1175-001"
    assert queued_events[0]["target_agent"] == "Codex"
    assert queued_events[0]["reason"] == REASON_REVIEW_READY

    # 3. Fail-closed verification: failing CI, pending CI, missing CI, and SHA drift fail closed
    for bad_ci in ["failure", "pending", "none", "unknown", "error"]:
        with (
            mock.patch.object(supervisor.runtime_ai_status, "resolve_task_sha", return_value=new_head),
            mock.patch.object(supervisor.runtime_ai_status, "task_pr_ci_status", return_value=("OPEN", bad_ci)),
        ):
            assert dispatch_engine.is_task_review_dispatch_eligible(cfg, task, "Codex") is False

    # SHA drift check: remote SHA != submitted SHA
    with (
        mock.patch.object(supervisor.runtime_ai_status, "resolve_task_sha", return_value="c" * 40),
        mock.patch.object(supervisor.runtime_ai_status, "task_pr_ci_status", return_value=("OPEN", "success")),
    ):
        assert dispatch_engine.is_task_review_dispatch_eligible(cfg, task, "Codex") is False

    # 4. Currently queued head remains immutable: matching head merge_route suppresses review dispatch
    task["merge_route"]["head"] = new_head
    with (
        mock.patch.object(supervisor.runtime_ai_status, "resolve_task_sha", return_value=new_head),
        mock.patch.object(supervisor.runtime_ai_status, "task_pr_ci_status", return_value=("OPEN", "success")),
    ):
        assert dispatch_engine.is_task_review_dispatch_eligible(cfg, task, "Codex") is False


def test_merge_route_without_head_or_malformed_fails_closed() -> None:
    """Ensure is_task_review_dispatch_eligible fails closed when merge_route lacks a valid head or is malformed."""
    cfg = _base_test_config()
    new_head = "0b3e19870b3e19870b3e19870b3e19870b3e1987"
    task = {
        "id": "ODP-TEST-MALFORMED-ROUTE-001",
        "priority": "P1",
        "status": "review",
        "owner": "Claude",
        "reviewer": "Codex",
        "review_submission": {
            "pr_number": 1175,
            "branch": "task/ODP-TEST-MALFORMED-ROUTE-001",
            "base_branch": "dev",
            "remote_sha": new_head,
            **_source_evidence(new_head, "Claude"),
        },
        "depends_on": [],
        "last_update": "2026-09-05T00:53:14Z",
    }

    # Helper context manager for happy-path SHA and CI
    def _happy_path_mocks():
        return (
            mock.patch.object(supervisor.runtime_ai_status, "resolve_task_sha", return_value=new_head),
            mock.patch.object(supervisor.runtime_ai_status, "task_pr_ci_status", return_value=("OPEN", "success")),
        )

    # 1. No merge_route at all -> eligible
    with _happy_path_mocks()[0], _happy_path_mocks()[1]:
        assert dispatch_engine.is_task_review_dispatch_eligible(cfg, task, "Codex") is True

    # 2. Malformed / headless dicts fail closed
    headless_routes = [
        {"route": "queued"},
        {"head": "", "route": "queued"},
        {"head": "   ", "route": "queued"},
        {"head": None, "route": "queued"},
        {},
    ]
    for bad_route in headless_routes:
        task["merge_route"] = bad_route
        with _happy_path_mocks()[0], _happy_path_mocks()[1]:
            assert dispatch_engine.is_task_review_dispatch_eligible(cfg, task, "Codex") is False, f"Failed for {bad_route}"

    # 3. Malformed non-dict values fail closed
    malformed_routes = [
        "queued",
        123,
        True,
        ["queued"],
    ]
    for bad_route in malformed_routes:
        task["merge_route"] = bad_route
        with _happy_path_mocks()[0], _happy_path_mocks()[1]:
            assert dispatch_engine.is_task_review_dispatch_eligible(cfg, task, "Codex") is False, f"Failed for {bad_route}"

    # 4. Valid route for prior stale head allows review
    task["merge_route"] = {"head": "a801faf568b66e700f8691b02ceeec8358fa2aa9", "route": "queued"}
    with _happy_path_mocks()[0], _happy_path_mocks()[1]:
        assert dispatch_engine.is_task_review_dispatch_eligible(cfg, task, "Codex") is True

    # 5. Valid route for current head suppresses review
    task["merge_route"] = {"head": new_head, "route": "queued"}
    with _happy_path_mocks()[0], _happy_path_mocks()[1]:
        assert dispatch_engine.is_task_review_dispatch_eligible(cfg, task, "Codex") is False


def test_ci_repair_requeue_and_transition_clears_stale_merge_route() -> None:
    """Queue ejection / CI repair requeue and submit_review cleanly clear merge_route."""
    cfg = _base_test_config()
    task = {
        "id": "ODP-TRANSITION-001",
        "status": "review_approved",
        "owner": "Claude",
        "reviewer": "Codex",
        "approved_head": "a" * 40,
        "merge_route": {
            "head": "a" * 40,
            "route": "queued",
            "pr_number": 123,
            "at": "2026-09-05T00:00:00Z",
            "attempts": 1,
        },
        "depends_on": [],
    }
    status = {"tasks": [task]}

    with (
        mock.patch.object(supervisor, "commit_canonical_task_transition", return_value=True),
        mock.patch.object(supervisor, "write_activity_log"),
    ):
        # CI repair requeue with clear_approval=True
        changed = supervisor.requeue_task_for_ci_repair(
            cfg,
            status,
            task,
            message="CI failed, owner repair required.",
            clear_approval=True,
        )
        assert changed is True
        assert task["status"] == "in_progress"
        assert "approved_head" not in task
        assert "merge_route" not in task


def test_reconcile_runtime_on_boot_completes_stale_review_event_when_approved_or_merge_routed() -> None:
    cfg = _base_test_config()
    task = {
        "id": "TASK-BOOT-001",
        "priority": "P1",
        "status": "review_approved",
        "owner": "Claude",
        "reviewer": "Codex",
        "approved_head": "1111111122222222333333334444444455555555",
        "merge_route": {"head": "1111111122222222333333334444444455555555", "route": "queued"},
        "depends_on": [],
        "last_update": "2026-08-20T10:00:00Z",
    }
    status = {"tasks": [task]}
    event = supervisor.build_dispatch_event(
        {"id": "TASK-BOOT-001", "status": "review", "owner": "Claude", "reviewer": "Codex", "depends_on": []},
        "Codex",
        REASON_REVIEW_READY,
        {"TASK-BOOT-001": task},
    )
    event["event_id"] = "evt-review-boot-1"
    event["event_key"] = event["key"]
    event["target_display_name"] = "Codex"

    state = {
        "workers": {},
        "queue": {
            "events": {
                "evt-review-boot-1": {
                    "status": "started",
                    "lease_owner": "run-codex-dead",
                }
            }
        },
    }

    with (
        mock.patch.object(supervisor, "load_status", return_value=status),
        mock.patch.object(supervisor, "load_event_queue", return_value=[event]),
        mock.patch.object(supervisor, "commit_canonical_task_transition", return_value=True),
        mock.patch.object(supervisor, "write_activity_log"),
    ):
        changed = supervisor.reconcile_runtime_on_boot(cfg, state)

    assert changed is True
    record = state["queue"]["events"]["evt-review-boot-1"]
    assert record["status"] == "completed"
    assert record["skip_reason"] == "stale_dispatch_event"


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-c", "commit.gpgsign=false", *args], cwd=repo, check=True, capture_output=True, text=True
    ).stdout.strip()


def _real_source_range(repo: Path, task_id: str, *authors: str, finalizer: str) -> tuple[str, str]:
    """Write a real range: `authors` commit, `dev` advances, `finalizer` merges it back.

    Returns the validated base and the submitted head, as `submit_review`
    resolves them.
    """
    repo.mkdir(parents=True)
    _git(repo, "init", "-q", "-b", "dev")
    _git(repo, "config", "user.email", "worker@pantheon.local")
    _git(repo, "config", "user.name", "Worker")
    _git(repo, "commit", "-q", "--allow-empty", "-m", "bootstrap")
    _git(repo, "checkout", "-q", "-b", f"task/{task_id}")
    for index, author in enumerate(authors):
        reviewer = "Codex2" if author != "Codex2" else "Claude"
        _git(
            repo, "commit", "-q", "--allow-empty", "-m",
            f"{task_id}: change {index}\n\nLLM-Agent: {author}\nTask-ID: {task_id}\nReviewer: {reviewer}\n",
        )
    _git(repo, "checkout", "-q", "dev")
    _git(repo, "commit", "-q", "--allow-empty", "-m", "OTHER-1: unrelated dev work")
    _git(repo, "update-ref", "refs/remotes/origin/dev", "dev")
    _git(repo, "checkout", "-q", f"task/{task_id}")
    _git(repo, "merge", "--no-ff", "-q", "-m", f"Merge dev\n\nLLM-Agent: {finalizer}\n", "dev")
    return _git(repo, "rev-parse", "dev"), _git(repo, "rev-parse", "HEAD")


def test_review_queue_refuses_a_reviewer_from_the_source_authors_pool(tmp_path: Path) -> None:
    """Codex wrote it, Claude finalized it: Codex is not the reviewer.

    The owner/reviewer check sees two different accounts and passes, so the
    queue reaches Codex unless readiness also asks who wrote the range -- and
    asks Git, not the record: rewriting the recorded authors over the same
    real head, base and remote to another registered actor is refused before
    any queue selection. The same task with an independent registered Codex2
    is dispatched normally with every original gate, and missing, unknown or
    stale source evidence dispatches no one.
    """
    cfg = _register_ci_failure_actors(_base_test_config())
    repo = tmp_path / "source-git"
    task_id = "TASK-SOURCE-REV-001"
    base, head = _real_source_range(repo, task_id, "Codex", finalizer="Claude")
    cfg["coordination"] = {"repositories": {"pantheon": {"local_path": str(repo)}}}
    cfg["branch_workflow"] = {"dev_branch": "dev"}
    task = {
        "id": task_id,
        "priority": "P1",
        "status": "review",
        "owner": "Claude",
        "reviewer": "Codex",
        "review_submission": {
            "pr_number": 101,
            "branch": f"task/{task_id}",
            "base_branch": "dev",
            "remote_sha": head,
            "source_head": head,
            "source_base": base,
            "source_authors": ["Codex"],
            "submitted_by": "Claude",
        },
        "depends_on": [],
    }
    state = {"workers": {}, "queue": {"events": {}}}
    queued_events: list[dict] = []

    def probes(sha: str = head, ci: str = "success") -> ExitStack:
        stack = ExitStack()
        stack.enter_context(mock.patch.object(supervisor.runtime_ai_status, "resolve_task_sha", return_value=sha))
        stack.enter_context(
            mock.patch.object(supervisor.runtime_ai_status, "task_pr_ci_status", return_value=("OPEN", ci))
        )
        return stack

    def dispatch(record: dict, agent_id: str, sha: str = head) -> list[dict]:
        queued_events.clear()
        with (
            probes(sha),
            mock.patch.object(supervisor, "load_status", return_value={"tasks": [record]}),
            mock.patch.object(supervisor, "load_event_queue", return_value=[]),
            mock.patch.object(supervisor, "commit_canonical_task_transition", return_value=True),
            mock.patch.object(supervisor, "persist_task_reassignment", return_value=False),
            mock.patch.object(supervisor, "write_activity_log"),
            mock.patch.object(supervisor, "agent_auto_dispatch_block_reason", return_value=None),
            mock.patch.object(
                supervisor, "queue_delivery_event", side_effect=lambda _c, evt: queued_events.append(evt) or True
            ),
        ):
            supervisor.dispatch_ready_tasks(cfg, state, agent_ids_override=[agent_id])
        return [evt for evt in queued_events if evt.get("task_id") == task_id]

    with mock.patch.object(dispatch_policy, "immutable_review_source_authors", _READ_SOURCE_AUTHORS_FROM_GIT):
        with probes():
            assert dispatch_engine.is_task_review_dispatch_eligible(cfg, task, "Codex") is False
            assert supervisor.dispatch_priority_for_task(cfg, task, "Codex", task_map={task_id: task}) is None
        assert dispatch(task, "codex") == []

        # The 7fcb queue boundary: only `source_authors` is rewritten, to a
        # registered actor whose pool Codex does not share.
        rewritten = json.loads(json.dumps(task))
        rewritten["review_submission"]["source_authors"] = ["Antigravity"]
        assert "are not the immutable Git authors ['Codex']" in str(
            dispatch_policy.review_source_block_reason(cfg, rewritten, "Codex")
        )
        with probes():
            assert dispatch_engine.is_task_review_dispatch_eligible(cfg, rewritten, "Codex") is False
            assert supervisor.dispatch_priority_for_task(cfg, rewritten, "Codex", task_map={task_id: rewritten}) is None
        assert dispatch(rewritten, "codex") == []

        independent = dict(task, reviewer="Codex2")
        with probes():
            assert dispatch_engine.is_task_review_dispatch_eligible(cfg, independent, "Codex2") is True
            assert (
                supervisor.dispatch_priority_for_task(cfg, independent, "Codex2", task_map={task_id: independent})
                == 0
            )
        assert [evt.get("target_agent") for evt in dispatch(independent, "codex2")] == ["Codex2"]
        # Every original exact-head and CI gate still applies to it.
        with probes(ci="pending"):
            assert dispatch_engine.is_task_review_dispatch_eligible(cfg, independent, "Codex2") is False
        with probes(sha="d" * 40):
            assert dispatch_engine.is_task_review_dispatch_eligible(cfg, independent, "Codex2") is False

        submission = independent["review_submission"]
        for patch in (
            {"source_authors": ["Claude"]},
            {"source_authors": ["Codex-Root"]},
            {"source_authors": []},
            {"source_head": "b" * 40},
            {"source_base": head},
            {"submitted_by": ""},
        ):
            forged = dict(independent, review_submission={**submission, **patch})
            with probes():
                assert dispatch_engine.is_task_review_dispatch_eligible(cfg, forged, "Codex2") is False, patch
        legacy = dict(
            independent,
            review_submission={k: v for k, v in submission.items() if not k.startswith("source_")},
        )
        with probes():
            assert dispatch_engine.is_task_review_dispatch_eligible(cfg, legacy, "Codex2") is False

        # A range whose commits carry a declared historical label: the record
        # and Git keep the label, and the account behind it still cannot review
        # its own commits. Codex3 is another lane over Codex's account.
        labels = ["Codex foreground", "Codex-foreground"]
        cfg["agents"]["codex"]["source_aliases"] = labels
        cfg["agents"]["codex3"] = {
            "id": "codex3",
            "display_name": "Codex3",
            "provider": "codex",
            "account_pool": "codex",
        }
        for index, label in enumerate(labels):
            alias_repo = tmp_path / f"alias-source-git-{index}"
            alias_base, alias_head = _real_source_range(alias_repo, task_id, label, finalizer="Claude")
            cfg["coordination"]["repositories"]["pantheon"]["local_path"] = str(alias_repo)
            alias_task = dict(
                task,
                review_submission={
                    **submission,
                    "remote_sha": alias_head,
                    "source_head": alias_head,
                    "source_base": alias_base,
                    "source_authors": [label],
                },
            )
            for reviewer, agent_id in (("Codex", "codex"), ("Codex3", "codex3")):
                same_account = dict(alias_task, reviewer=reviewer)
                with probes(alias_head):
                    assert dispatch_engine.is_task_review_dispatch_eligible(cfg, same_account, reviewer) is False
                    assert (
                        supervisor.dispatch_priority_for_task(cfg, same_account, reviewer, task_map={task_id: same_account})
                        is None
                    )
                assert dispatch(same_account, agent_id, alias_head) == [], reviewer

            alias_independent = dict(alias_task, reviewer="Codex2")
            with probes(alias_head):
                assert dispatch_engine.is_task_review_dispatch_eligible(cfg, alias_independent, "Codex2") is True
            assert [evt.get("target_agent") for evt in dispatch(alias_independent, "codex2", alias_head)] == ["Codex2"]
            assert alias_independent["review_submission"]["source_authors"] == [label]
            with probes(alias_head, ci="pending"):
                assert dispatch_engine.is_task_review_dispatch_eligible(cfg, alias_independent, "Codex2") is False
            with probes("d" * 40):
                assert dispatch_engine.is_task_review_dispatch_eligible(cfg, alias_independent, "Codex2") is False

            # A record claiming the resolved name, or the other label, is forged.
            other_label = labels[1 - index]
            for forged_authors in (["Codex"], [other_label], ["Antigravity"]):
                forged = json.loads(json.dumps(alias_independent))
                forged["review_submission"]["source_authors"] = forged_authors
                with probes(alias_head):
                    assert dispatch_engine.is_task_review_dispatch_eligible(cfg, forged, "Codex2") is False, forged_authors
                assert dispatch(forged, "codex2", alias_head) == [], forged_authors

            # A catalog that cannot say who wrote the range dispatches no one.
            declared = cfg["agents"]["codex"].pop("source_aliases")
            slot = {
                "id": "codex_slot_1",
                "display_name": "codex_slot_1",
                "provider": "codex",
                "dispatch_slot_for_pool": "codex",
            }
            for catalog_change in (
                {},
                {"codex": {"source_aliases": declared}, "codex2": {"source_aliases": [label]}},
                {"codex_slot_1": {**slot, "source_aliases": [label]}},
            ):
                changed = json.loads(json.dumps(cfg))
                for agent_id, fields in catalog_change.items():
                    changed["agents"].setdefault(agent_id, {}).update(fields)
                assert "is not a registered agent" in str(
                    dispatch_policy.review_source_block_reason(changed, alias_independent, "Codex2")
                ), catalog_change
                with probes(alias_head):
                    assert (
                        dispatch_engine.is_task_review_dispatch_eligible(changed, alias_independent, "Codex2") is False
                    ), catalog_change
            cfg["agents"]["codex"]["source_aliases"] = declared


def test_review_queue_reads_a_full_sha_base_as_that_commit_on_a_cold_cache(tmp_path: Path) -> None:
    """A ref spelled `origin/<base sha>` cannot shrink the range the queue reads.

    Codex writes the change, Claude merges a base and adds its own finalizer
    commit. A ref named after the recorded base is pointed at the merge, so
    read as a branch the range holds only Claude's commit -- and a record that
    drops Codex would match it. Base, head, remote and finalizer are genuine,
    and nothing has scanned the range before the queue asks.
    """
    cfg = _register_ci_failure_actors(_base_test_config())
    repo = tmp_path / "source-git"
    task_id = "TASK-SOURCE-REV-002"
    base, merged = _real_source_range(repo, task_id, "Codex", finalizer="Claude")
    _git(
        repo, "commit", "-q", "--allow-empty", "-m",
        f"{task_id}: finalizer change\n\nLLM-Agent: Claude\nTask-ID: {task_id}\nReviewer: Codex2\n",
    )
    head = _git(repo, "rev-parse", "HEAD")
    _git(repo, "update-ref", f"refs/remotes/origin/{base}", merged)
    assert _git(repo, "rev-parse", f"origin/{base}") == merged
    assert not [key for key in dispatch_policy._IMMUTABLE_SOURCE_AUTHORS if key[0] == str(repo)]
    cfg["coordination"] = {"repositories": {"pantheon": {"local_path": str(repo)}}}
    cfg["branch_workflow"] = {"dev_branch": "dev"}
    genuine = {
        "pr_number": 102,
        "branch": f"task/{task_id}",
        "base_branch": "dev",
        "remote_sha": head,
        "source_head": head,
        "source_base": base,
        "source_authors": ["Codex", "Claude"],
        "submitted_by": "Claude",
    }
    forged = {
        "id": task_id,
        "priority": "P1",
        "status": "review",
        "owner": "Claude",
        "reviewer": "Codex",
        "review_submission": dict(genuine, source_authors=["Claude"]),
        "depends_on": [],
    }

    def probes() -> ExitStack:
        stack = ExitStack()
        stack.enter_context(mock.patch.object(supervisor.runtime_ai_status, "resolve_task_sha", return_value=head))
        stack.enter_context(
            mock.patch.object(supervisor.runtime_ai_status, "task_pr_ci_status", return_value=("OPEN", "success"))
        )
        return stack

    with mock.patch.object(dispatch_policy, "immutable_review_source_authors", _READ_SOURCE_AUTHORS_FROM_GIT):
        assert "are not the immutable Git authors ['Codex', 'Claude']" in str(
            dispatch_policy.review_source_block_reason(cfg, forged, "Codex")
        )
        with probes():
            assert dispatch_engine.is_task_review_dispatch_eligible(cfg, forged, "Codex") is False
            assert supervisor.dispatch_priority_for_task(cfg, forged, "Codex", task_map={task_id: forged}) is None
        assert ("Claude",) not in [
            authors for key, authors in dispatch_policy._IMMUTABLE_SOURCE_AUTHORS.items() if key[0] == str(repo)
        ]

        independent = dict(forged, reviewer="Codex2", review_submission=genuine)
        with probes():
            assert dispatch_engine.is_task_review_dispatch_eligible(cfg, independent, "Codex") is False
            assert dispatch_engine.is_task_review_dispatch_eligible(cfg, independent, "Codex2") is True
            assert (
                supervisor.dispatch_priority_for_task(cfg, independent, "Codex2", task_map={task_id: independent})
                == 0
            )


def test_review_queue_refuses_an_interior_commit_as_the_base_of_a_merged_range(tmp_path: Path) -> None:
    """After the merge, ancestry cannot tell the base from a commit of the range.

    Codex writes `C` on `B`, Claude adds `H`, and the PR merges into `dev` as
    `M` with `M^1 == B`; the task branch is gone. Merged recovery records
    `B..H` and both authors. Keeping the real head, remote, branch, merge and
    submitter but naming `C` as the base leaves `C..H` -- Claude alone, a
    valid range, with `C` now in `dev` history -- and Codex out of every
    excluded pool. Neither the queue nor the normalizer may accept it, on a
    cold cache; the complete record still dispatches independent Codex2.
    """
    cfg = _register_ci_failure_actors(_base_test_config())
    repo = tmp_path / "source-git"
    task_id = "TASK-SOURCE-REV-003"
    repo.mkdir(parents=True)
    _git(repo, "init", "-q", "-b", "dev")
    _git(repo, "config", "user.email", "worker@pantheon.local")
    _git(repo, "config", "user.name", "Worker")
    _git(repo, "commit", "-q", "--allow-empty", "-m", "bootstrap")
    base = _git(repo, "rev-parse", "HEAD")
    _git(repo, "checkout", "-q", "-b", f"task/{task_id}")
    for author, label in (("Codex", "source change"), ("Claude", "finalizer change")):
        _git(
            repo, "commit", "-q", "--allow-empty", "-m",
            f"{task_id}: {label}\n\nLLM-Agent: {author}\nTask-ID: {task_id}\nReviewer: Codex2\n",
        )
    interior = _git(repo, "rev-parse", "HEAD~1")
    head = _git(repo, "rev-parse", "HEAD")
    _git(repo, "checkout", "-q", "dev")
    _git(repo, "merge", "--no-ff", "-q", "-m", "Merge pull request #103", head)
    merge_commit = _git(repo, "rev-parse", "dev")
    _git(repo, "update-ref", "refs/remotes/origin/dev", "dev")
    _git(repo, "branch", "-D", f"task/{task_id}")
    assert _git(repo, "rev-parse", f"{merge_commit}^1") == base
    # The forged base is in the integration history: ancestry alone admits it.
    _git(repo, "merge-base", "--is-ancestor", interior, "origin/dev")
    assert not [key for key in dispatch_policy._IMMUTABLE_SOURCE_AUTHORS if key[0] == str(repo)]
    cfg["coordination"] = {"repositories": {"pantheon": {"local_path": str(repo)}}}
    cfg["branch_workflow"] = {"dev_branch": "dev"}
    genuine = {
        "pr_number": 103,
        "branch": f"task/{task_id}",
        "base_branch": "dev",
        "remote_sha": head,
        "merge_commit": merge_commit,
        "source_head": head,
        "source_base": base,
        "source_authors": ["Codex", "Claude"],
        "submitted_by": "Claude",
    }
    interior_base = dict(genuine, source_base=interior, source_authors=["Claude"])
    task = {
        "id": task_id,
        "priority": "P1",
        "status": "review",
        "owner": "Claude",
        "reviewer": "Codex",
        "depends_on": [],
    }

    def probes() -> ExitStack:
        stack = ExitStack()
        stack.enter_context(mock.patch.object(supervisor.runtime_ai_status, "resolve_task_sha", return_value=head))
        stack.enter_context(
            mock.patch.object(supervisor.runtime_ai_status, "task_pr_ci_status", return_value=("OPEN", "success"))
        )
        return stack

    with mock.patch.object(dispatch_policy, "immutable_review_source_authors", _READ_SOURCE_AUTHORS_FROM_GIT):
        for label, submission in (
            ("interior base", interior_base),
            ("interior base, merge dropped", {k: v for k, v in interior_base.items() if k != "merge_commit"}),
            # The base is a real `dev` tip, but not the one this merge was made on.
            ("base of another merge", dict(genuine, source_base=merge_commit, merge_commit=merge_commit)),
        ):
            forged = dict(task, review_submission=submission)
            reason = str(dispatch_policy.review_source_block_reason(cfg, forged, "Codex"))
            assert "is not a commit origin/dev stood on" in reason or "pre-merge base" in reason, (label, reason)
            with probes():
                assert dispatch_engine.is_task_review_dispatch_eligible(cfg, forged, "Codex") is False, label
                assert (
                    supervisor.dispatch_priority_for_task(cfg, forged, "Codex", task_map={task_id: forged}) is None
                ), label
            issues = supervisor.task_assignment_integrity_issues(cfg, {}, forged)
            assert any(issue.startswith("review_source_unresolved:") for issue in issues), (label, issues)
        assert ("Claude",) not in [
            authors for key, authors in dispatch_policy._IMMUTABLE_SOURCE_AUTHORS.items() if key[0] == str(repo)
        ]

        independent = dict(task, reviewer="Codex2", review_submission=genuine)
        with probes():
            assert dispatch_engine.is_task_review_dispatch_eligible(cfg, independent, "Codex") is False
            assert dispatch_engine.is_task_review_dispatch_eligible(cfg, independent, "Codex2") is True
            assert (
                supervisor.dispatch_priority_for_task(cfg, independent, "Codex2", task_map={task_id: independent})
                == 0
            )


def test_review_queue_refuses_an_integration_tip_that_took_part_of_the_open_range(tmp_path: Path) -> None:
    """`dev` merging in only Codex's `C` does not make `M..H` the submitted range.

    Codex writes `C` on `B`, Claude adds `H`, and the open PR is submitted as
    `B..H` with both authors. Another integration merge `M` (`M^1 == B`) then
    brings `C` alone into `dev`; `M` is a real `dev` tip and `M..H` a valid
    range whose only author is Claude. A record naming `M` as its base -- with
    the real head, remote, branch and submitter -- is refused by the queue and
    the normalizer on a cold cache, so Codex is never selected; the submitted
    `B..H` record still excludes Codex and dispatches independent Codex2.
    """
    cfg = _register_ci_failure_actors(_base_test_config())
    repo = tmp_path / "source-git"
    task_id = "TASK-SOURCE-REV-004"
    repo.mkdir(parents=True)
    _git(repo, "init", "-q", "-b", "dev")
    _git(repo, "config", "user.email", "worker@pantheon.local")
    _git(repo, "config", "user.name", "Worker")
    _git(repo, "commit", "-q", "--allow-empty", "-m", "bootstrap")
    base = _git(repo, "rev-parse", "HEAD")
    _git(repo, "checkout", "-q", "-b", f"task/{task_id}")
    for author, label in (("Codex", "source change"), ("Claude", "finalizer change")):
        _git(
            repo, "commit", "-q", "--allow-empty", "-m",
            f"{task_id}: {label}\n\nLLM-Agent: {author}\nTask-ID: {task_id}\nReviewer: Codex2\n",
        )
    source_commit = _git(repo, "rev-parse", "HEAD~1")
    head = _git(repo, "rev-parse", "HEAD")
    _git(repo, "checkout", "-q", "dev")
    _git(repo, "merge", "--no-ff", "-q", "-m", "Merge pull request #105 (integration)", source_commit)
    integration_merge = _git(repo, "rev-parse", "dev")
    _git(repo, "update-ref", "refs/remotes/origin/dev", "dev")
    assert _git(repo, "rev-parse", f"{integration_merge}^1") == base
    assert not [key for key in dispatch_policy._IMMUTABLE_SOURCE_AUTHORS if key[0] == str(repo)]
    cfg["coordination"] = {"repositories": {"pantheon": {"local_path": str(repo)}}}
    cfg["branch_workflow"] = {"dev_branch": "dev"}
    submitted = {
        "pr_number": 105,
        "branch": f"task/{task_id}",
        "base_branch": "dev",
        "remote_sha": head,
        "source_head": head,
        "source_base": base,
        "source_authors": ["Codex", "Claude"],
        "submitted_by": "Claude",
    }
    task = {
        "id": task_id,
        "priority": "P1",
        "status": "review",
        "owner": "Claude",
        "reviewer": "Codex",
        "depends_on": [],
    }

    def probes() -> ExitStack:
        stack = ExitStack()
        stack.enter_context(mock.patch.object(supervisor.runtime_ai_status, "resolve_task_sha", return_value=head))
        stack.enter_context(
            mock.patch.object(supervisor.runtime_ai_status, "task_pr_ci_status", return_value=("OPEN", "success"))
        )
        return stack

    with mock.patch.object(dispatch_policy, "immutable_review_source_authors", _READ_SOURCE_AUTHORS_FROM_GIT):
        for label, submission in (
            ("integration tip as base", dict(submitted, source_base=integration_merge, source_authors=["Claude"])),
            ("integration tip as base, authors kept", dict(submitted, source_base=integration_merge)),
        ):
            forged = dict(task, review_submission=submission)
            reason = str(dispatch_policy.review_source_block_reason(cfg, forged, "Codex"))
            assert "already contains part of the submitted range" in reason, (label, reason)
            with probes():
                assert dispatch_engine.is_task_review_dispatch_eligible(cfg, forged, "Codex") is False, label
                assert (
                    supervisor.dispatch_priority_for_task(cfg, forged, "Codex", task_map={task_id: forged}) is None
                ), label
            issues = supervisor.task_assignment_integrity_issues(cfg, {}, forged)
            assert any(issue.startswith("review_source_unresolved:") for issue in issues), (label, issues)
        assert ("Claude",) not in [
            authors for key, authors in dispatch_policy._IMMUTABLE_SOURCE_AUTHORS.items() if key[0] == str(repo)
        ]

        same_source = dict(task, review_submission=submitted)
        assert "reviewer Codex is itself a source author" in str(
            dispatch_policy.review_source_block_reason(cfg, same_source, "Codex")
        )
        independent = dict(task, reviewer="Codex2", review_submission=submitted)
        with probes():
            assert dispatch_engine.is_task_review_dispatch_eligible(cfg, same_source, "Codex") is False
            assert dispatch_engine.is_task_review_dispatch_eligible(cfg, independent, "Codex") is False
            assert dispatch_engine.is_task_review_dispatch_eligible(cfg, independent, "Codex2") is True
            assert (
                supervisor.dispatch_priority_for_task(cfg, independent, "Codex2", task_map={task_id: independent})
                == 0
            )


def test_review_queue_keeps_the_open_range_once_its_unchanged_head_merges(tmp_path: Path) -> None:
    """A merge after `dev` took part of the range does not narrow the review.

    Codex writes `C` on `B`, Claude adds `H`, and the open PR is submitted as
    `B..H`. Integration merge `M` (`M^1 == B`) brings in `C` alone, then the
    unchanged head merges as `N` (`N^1 == M`) and the branch is deleted.
    Merged recovery keeps `B..H` with `merge_commit == N`: the queue and the
    normalizer still exclude Codex and dispatch independent Codex2. On a cold
    cache, a record narrowed to `M` -- what reading from `N^1` gives -- and one
    whose base is past the merge are both refused before any selection.
    """
    cfg = _register_ci_failure_actors(_base_test_config())
    repo = tmp_path / "source-git"
    task_id = "TASK-SOURCE-REV-006"
    repo.mkdir(parents=True)
    _git(repo, "init", "-q", "-b", "dev")
    _git(repo, "config", "user.email", "worker@pantheon.local")
    _git(repo, "config", "user.name", "Worker")
    _git(repo, "commit", "-q", "--allow-empty", "-m", "bootstrap")
    base = _git(repo, "rev-parse", "HEAD")
    _git(repo, "checkout", "-q", "-b", f"task/{task_id}")
    for author, label in (("Codex", "source change"), ("Claude", "finalizer change")):
        _git(
            repo, "commit", "-q", "--allow-empty", "-m",
            f"{task_id}: {label}\n\nLLM-Agent: {author}\nTask-ID: {task_id}\nReviewer: Codex2\n",
        )
    source_commit = _git(repo, "rev-parse", "HEAD~1")
    head = _git(repo, "rev-parse", "HEAD")
    _git(repo, "checkout", "-q", "dev")
    _git(repo, "merge", "--no-ff", "-q", "-m", "Merge pull request #105 (integration)", source_commit)
    integration_merge = _git(repo, "rev-parse", "dev")
    _git(repo, "merge", "--no-ff", "-q", "-m", "Merge pull request #106", head)
    merge_commit = _git(repo, "rev-parse", "dev")
    _git(repo, "update-ref", "refs/remotes/origin/dev", "dev")
    _git(repo, "branch", "-D", f"task/{task_id}")
    assert (_git(repo, "rev-parse", f"{integration_merge}^1"), _git(repo, "rev-parse", f"{merge_commit}^1")) == (
        base,
        integration_merge,
    )
    assert not [key for key in dispatch_policy._IMMUTABLE_SOURCE_AUTHORS if key[0] == str(repo)]
    cfg["coordination"] = {"repositories": {"pantheon": {"local_path": str(repo)}}}
    cfg["branch_workflow"] = {"dev_branch": "dev"}
    recovered = {
        "pr_number": 106,
        "branch": f"task/{task_id}",
        "base_branch": "dev",
        "remote_sha": head,
        "merged_at": "2026-10-28T00:00:00Z",
        "merge_commit": merge_commit,
        "source_head": head,
        "source_base": base,
        "source_authors": ["Codex", "Claude"],
        "submitted_by": "Claude",
    }
    task = {
        "id": task_id,
        "priority": "P1",
        "status": "review",
        "owner": "Claude",
        "reviewer": "Codex",
        "depends_on": [],
    }

    def probes() -> ExitStack:
        stack = ExitStack()
        # The source branch is gone after the merge.
        stack.enter_context(mock.patch.object(supervisor.runtime_ai_status, "resolve_task_sha", return_value=None))
        stack.enter_context(
            mock.patch.object(supervisor.runtime_ai_status, "task_pr_ci_status", return_value=("MERGED", "success"))
        )
        return stack

    with mock.patch.object(dispatch_policy, "immutable_review_source_authors", _READ_SOURCE_AUTHORS_FROM_GIT):
        for label, submission, pattern in (
            (
                "narrowed to the integration merge",
                dict(recovered, source_base=integration_merge, source_authors=["Claude"]),
                "already contains part of the submitted range",
            ),
            (
                "narrowed, authors kept",
                dict(recovered, source_base=integration_merge),
                "already contains part of the submitted range",
            ),
            (
                "base past the merge",
                dict(recovered, source_base=merge_commit, source_authors=["Claude"]),
                "is not a pre-merge base of the recorded merge commit",
            ),
        ):
            for reviewer in ("Codex", "Codex2"):
                forged = dict(task, reviewer=reviewer, review_submission=submission)
                reason = str(dispatch_policy.review_source_block_reason(cfg, forged, reviewer))
                assert pattern in reason, (label, reviewer, reason)
                with probes():
                    assert dispatch_engine.is_task_review_dispatch_eligible(cfg, forged, reviewer) is False, label
                    assert (
                        supervisor.dispatch_priority_for_task(cfg, forged, reviewer, task_map={task_id: forged})
                        is None
                    ), label
                issues = supervisor.task_assignment_integrity_issues(cfg, {}, forged)
                assert any(issue.startswith("review_source_unresolved:") for issue in issues), (label, issues)
        assert ("Claude",) not in [
            authors for key, authors in dispatch_policy._IMMUTABLE_SOURCE_AUTHORS.items() if key[0] == str(repo)
        ]

        same_source = dict(task, review_submission=recovered)
        assert "reviewer Codex is itself a source author" in str(
            dispatch_policy.review_source_block_reason(cfg, same_source, "Codex")
        )
        independent = dict(task, reviewer="Codex2", review_submission=recovered)
        assert dispatch_policy.review_source_block_reason(cfg, independent, "Codex2") is None
        with probes():
            assert dispatch_engine.is_task_review_dispatch_eligible(cfg, same_source, "Codex") is False
            assert dispatch_engine.is_task_review_dispatch_eligible(cfg, independent, "Codex") is False
            assert dispatch_engine.is_task_review_dispatch_eligible(cfg, independent, "Codex2") is True
            assert (
                supervisor.dispatch_priority_for_task(cfg, independent, "Codex2", task_map={task_id: independent})
                == 0
            )
        assert not [
            issue
            for issue in supervisor.task_assignment_integrity_issues(cfg, {}, independent)
            if issue.startswith("review_source_unresolved:")
        ]


def test_genuine_review_state_dispatches_reviewer() -> None:
    cfg = _base_test_config()
    task = {
        "id": "TASK-GENUINE-REV-001",
        "priority": "P1",
        "status": "review",
        "owner": "Claude",
        "reviewer": "Codex",
        "review_submission": {
            "pr_number": 101,
            "branch": "task/TASK-GENUINE-REV-001",
            "base_branch": "dev",
            "remote_sha": "a" * 40,
            **_source_evidence("a" * 40, "Claude"),
        },
        "depends_on": [],
        "last_update": "2026-08-20T10:00:00Z",
    }
    status = {"tasks": [task]}
    state = {"workers": {}, "queue": {"events": {}}}
    queued_events: list[dict] = []

    with (
        mock.patch.object(supervisor.runtime_ai_status, "resolve_task_sha", return_value="a" * 40),
        mock.patch.object(supervisor.runtime_ai_status, "task_pr_ci_status", return_value=("OPEN", "success")),
    ):
        assert dispatch_engine.is_task_review_dispatch_eligible(cfg, task, "Codex") is True
        assert supervisor.is_task_review_dispatch_eligible(cfg, task, "Codex") is True
        assert supervisor.dispatch_priority_for_task(cfg, task, "Codex", task_map={"TASK-GENUINE-REV-001": task}) == 0

    with (
        mock.patch.object(supervisor.runtime_ai_status, "resolve_task_sha", return_value="a" * 40),
        mock.patch.object(supervisor.runtime_ai_status, "task_pr_ci_status", return_value=("OPEN", "success")),
        mock.patch.object(supervisor, "load_status", return_value=status),
        mock.patch.object(supervisor, "load_event_queue", return_value=[]),
        mock.patch.object(supervisor, "commit_canonical_task_transition", return_value=True),
        mock.patch.object(dispatch_engine, "commit_canonical_task_transition", create=True, return_value=True),
        mock.patch.object(supervisor, "write_activity_log"),
        mock.patch.object(supervisor, "agent_auto_dispatch_block_reason", return_value=None),
        mock.patch.object(
            supervisor, "queue_delivery_event", side_effect=lambda _c, evt: queued_events.append(evt) or True
        ),
    ):
        changed = supervisor.dispatch_ready_tasks(cfg, state, agent_ids_override=["codex"])

    assert changed is True
    assert len(queued_events) == 1
    assert queued_events[0]["task_id"] == "TASK-GENUINE-REV-001"
    assert queued_events[0]["target_agent"] == "Codex"
    assert queued_events[0]["reason"] == "review_ready_dispatch"


def test_single_pre_review_then_green_final_review() -> None:
    cfg = _base_test_config()
    head = "a" * 40
    task = {
        "id": "TEST-PRE-REVIEW", "status": "review", "owner": "Claude", "reviewer": "Codex",
        "review_submission": {
            "pr_number": 123, "remote_sha": head, "verified_at": "2026-12-01T01:00:00Z",
            "branch": "task/TEST-PRE-REVIEW", "base_branch": "dev", **_source_evidence(head, "Claude"),
        },
    }
    tasks = {task["id"]: task}
    api = supervisor.runtime_ai_status
    with (
        mock.patch.object(api, "resolve_task_sha", return_value=head),
        mock.patch.object(api, "task_pr_ci_status", return_value=("OPEN", "pending")) as ci,
        mock.patch.object(supervisor, "resolve_task_progress_head", return_value=head),
    ):
        eligible = supervisor.is_task_review_dispatch_eligible
        assert eligible(cfg, task, "Codex")
        assert not eligible(cfg, task, "Claude")
        for guard in (
            {"review_gate_refresh_pending": True},
            {"review_gate_revocations": [{"sha": head}]},
            {"last_approved_head": head},
        ):
            assert not eligible(cfg, {**task, **guard}, "Codex")
        first = supervisor.build_dispatch_event(task, "Codex", REASON_REVIEW_READY, tasks)
        task["pre_review"] = {"binding": api.pre_review_binding(task), "at": "now", "message": "checked"}
        assert not eligible(cfg, task, "Codex")
        worker = {"request_snapshot": {"reason": REASON_REVIEW_READY, "metadata": first}}
        outcome = supervisor.successful_worker_exit_outcome
        assert outcome(worker, task, terminal_statuses=set()) == "review_decided"
        for status in ("failure", "unknown", "none"):
            ci.return_value = ("OPEN", status)
            assert not eligible(cfg, task, "Codex")
        ci.return_value = ("OPEN", "success")
        assert eligible(cfg, task, "Codex")
        final = supervisor.build_dispatch_event(task, "Codex", REASON_REVIEW_READY, tasks)
        assert first["key"] != final["key"]
        worker["request_snapshot"]["metadata"] = final
        assert outcome(worker, task, terminal_statuses=set()) == "no_progress"
        ci.return_value = ("OPEN", "pending")
        task["review_submission"]["verified_at"] = "2026-12-01T02:00:00Z"
        assert eligible(cfg, task, "Codex")
        task["review_submission"]["remote_sha"] = "b" * 40
        assert not eligible(cfg, task, "Codex")


def test_review_dispatch_suppressed_when_ci_is_pending_without_verified_submission() -> None:
    cfg = _base_test_config()
    task = {
        "id": "TASK-CI-PENDING-001",
        "priority": "P1",
        "status": "review",
        "owner": "Claude",
        "reviewer": "Codex",
        "review_submission": {
            "pr_number": 102,
            "branch": "task/TASK-CI-PENDING-001",
            "base_branch": "dev",
            "remote_sha": "b" * 40,
        },
        "depends_on": [],
        "last_update": "2026-08-20T10:00:00Z",
    }
    status = {"tasks": [task]}
    state = {"workers": {}, "queue": {"events": {}}}
    queued_events: list[dict] = []

    with (
        mock.patch.object(supervisor.runtime_ai_status, "resolve_task_sha", return_value="b" * 40),
        mock.patch.object(supervisor.runtime_ai_status, "task_pr_ci_status", return_value=("OPEN", "pending")),
    ):
        assert dispatch_engine.is_task_review_dispatch_eligible(cfg, task, "Codex") is False
        assert supervisor.is_task_review_dispatch_eligible(cfg, task, "Codex") is False
        assert supervisor.dispatch_priority_for_task(cfg, task, "Codex", task_map={"TASK-CI-PENDING-001": task}) is None

        with (
            mock.patch.object(supervisor, "load_status", return_value=status),
            mock.patch.object(supervisor, "load_event_queue", return_value=[]),
            mock.patch.object(supervisor, "commit_canonical_task_transition", return_value=True),
            mock.patch.object(dispatch_engine, "commit_canonical_task_transition", create=True, return_value=True),
            mock.patch.object(supervisor, "write_activity_log"),
            mock.patch.object(supervisor, "agent_auto_dispatch_block_reason", return_value=None),
            mock.patch.object(
                supervisor, "queue_delivery_event", side_effect=lambda _c, evt: queued_events.append(evt) or True
            ),
        ):
            supervisor.dispatch_ready_tasks(cfg, state, agent_ids_override=["codex"])

    assert len(queued_events) == 0
    assert task["status"] == "review"
    assert "CI checks pending" in task.get("next", "")


def test_review_dispatch_suppressed_when_ci_is_failure() -> None:
    cfg = _base_test_config()
    task = {
        "id": "TASK-CI-FAIL-001",
        "priority": "P1",
        "status": "review",
        "owner": "Claude",
        "reviewer": "Codex",
        "review_submission": {
            "pr_number": 103,
            "branch": "task/TASK-CI-FAIL-001",
            "base_branch": "dev",
            "remote_sha": "c" * 40,
        },
        "depends_on": [],
        "last_update": "2026-08-20T10:00:00Z",
    }
    status = {"tasks": [task]}
    state = {"workers": {}, "queue": {"events": {}}}
    queued_events: list[dict] = []

    with (
        mock.patch.object(supervisor.runtime_ai_status, "resolve_task_sha", return_value="c" * 40),
        mock.patch.object(supervisor.runtime_ai_status, "task_pr_ci_status", return_value=("OPEN", "failure")),
    ):
        assert dispatch_engine.is_task_review_dispatch_eligible(cfg, task, "Codex") is False
        assert supervisor.is_task_review_dispatch_eligible(cfg, task, "Codex") is False
        assert supervisor.dispatch_priority_for_task(cfg, task, "Codex", task_map={"TASK-CI-FAIL-001": task}) is None

        with (
            mock.patch.object(supervisor, "load_status", return_value=status),
            mock.patch.object(supervisor, "load_event_queue", return_value=[]),
            mock.patch.object(supervisor, "commit_canonical_task_transition", return_value=True),
            mock.patch.object(dispatch_engine, "commit_canonical_task_transition", create=True, return_value=True),
            mock.patch.object(supervisor, "write_activity_log"),
            mock.patch.object(supervisor, "agent_auto_dispatch_block_reason", return_value=None),
            mock.patch.object(
                supervisor, "queue_delivery_event", side_effect=lambda _c, evt: queued_events.append(evt) or True
            ),
        ):
            supervisor.dispatch_ready_tasks(cfg, state, agent_ids_override=["codex"])

    assert len(queued_events) == 0
    assert task["status"] == "review"
    assert "CI failure" in task.get("next", "")


def test_review_dispatch_suppressed_when_head_has_drifted() -> None:
    cfg = _base_test_config()
    task = {
        "id": "TASK-DRIFT-001",
        "priority": "P1",
        "status": "review",
        "owner": "Claude",
        "reviewer": "Codex",
        "review_submission": {
            "pr_number": 104,
            "branch": "task/TASK-DRIFT-001",
            "base_branch": "dev",
            "remote_sha": "d" * 40,
        },
        "depends_on": [],
        "last_update": "2026-08-20T10:00:00Z",
    }
    status = {"tasks": [task]}
    state = {"workers": {}, "queue": {"events": {}}}
    queued_events: list[dict] = []

    with (
        mock.patch.object(supervisor.runtime_ai_status, "resolve_task_sha", return_value="e" * 40),
        mock.patch.object(supervisor.runtime_ai_status, "task_pr_ci_status", return_value=("OPEN", "success")),
    ):
        assert dispatch_engine.is_task_review_dispatch_eligible(cfg, task, "Codex") is False
        assert supervisor.is_task_review_dispatch_eligible(cfg, task, "Codex") is False
        assert supervisor.dispatch_priority_for_task(cfg, task, "Codex", task_map={"TASK-DRIFT-001": task}) is None

        with (
            mock.patch.object(supervisor, "load_status", return_value=status),
            mock.patch.object(supervisor, "load_event_queue", return_value=[]),
            mock.patch.object(supervisor, "commit_canonical_task_transition", return_value=True),
            mock.patch.object(dispatch_engine, "commit_canonical_task_transition", create=True, return_value=True),
            mock.patch.object(supervisor, "write_activity_log"),
            mock.patch.object(supervisor, "agent_auto_dispatch_block_reason", return_value=None),
            mock.patch.object(
                supervisor, "queue_delivery_event", side_effect=lambda _c, evt: queued_events.append(evt) or True
            ),
        ):
            supervisor.dispatch_ready_tasks(cfg, state, agent_ids_override=["codex"])

    assert len(queued_events) == 0
    assert task["status"] == "review"
    assert "drifted" in task.get("next", "")


def test_review_dispatch_suppressed_when_remote_head_is_missing() -> None:
    cfg = _base_test_config()
    task = {
        "id": "TASK-MISSING-001",
        "priority": "P1",
        "status": "review",
        "owner": "Claude",
        "reviewer": "Codex",
        "review_submission": {
            "pr_number": 105,
            "branch": "task/TASK-MISSING-001",
            "base_branch": "dev",
            "remote_sha": "f" * 40,
        },
        "depends_on": [],
        "last_update": "2026-08-20T10:00:00Z",
    }
    status = {"tasks": [task]}
    state = {"workers": {}, "queue": {"events": {}}}
    queued_events: list[dict] = []

    with (
        mock.patch.object(supervisor.runtime_ai_status, "resolve_task_sha", return_value=None),
        mock.patch.object(supervisor.runtime_ai_status, "task_pr_ci_status", return_value=("OPEN", "success")),
    ):
        assert dispatch_engine.is_task_review_dispatch_eligible(cfg, task, "Codex") is False
        assert supervisor.is_task_review_dispatch_eligible(cfg, task, "Codex") is False
        assert supervisor.dispatch_priority_for_task(cfg, task, "Codex", task_map={"TASK-MISSING-001": task}) is None

        with (
            mock.patch.object(supervisor, "load_status", return_value=status),
            mock.patch.object(supervisor, "load_event_queue", return_value=[]),
            mock.patch.object(supervisor, "commit_canonical_task_transition", return_value=True),
            mock.patch.object(dispatch_engine, "commit_canonical_task_transition", create=True, return_value=True),
            mock.patch.object(supervisor, "write_activity_log"),
            mock.patch.object(supervisor, "agent_auto_dispatch_block_reason", return_value=None),
            mock.patch.object(
                supervisor, "queue_delivery_event", side_effect=lambda _c, evt: queued_events.append(evt) or True
            ),
        ):
            supervisor.dispatch_ready_tasks(cfg, state, agent_ids_override=["codex"])

    assert len(queued_events) == 0
    assert task["status"] == "review"
    assert "Cannot verify branch HEAD" in task.get("next", "")


def test_review_dispatch_suppressed_when_merge_group_failed_retains_reason() -> None:
    cfg = _base_test_config()
    task = {
        "id": "TASK-MG-FAIL-001",
        "priority": "P1",
        "status": "review",
        "owner": "Claude",
        "reviewer": "Codex",
        "next": "Merge group run 999 failed on gh-readonly-queue/dev/pr-106-abc; reviewer recovery handoff dispatched to Codex.",
        "review_submission": {
            "pr_number": 106,
            "branch": "task/TASK-MG-FAIL-001",
            "base_branch": "dev",
            "remote_sha": "9" * 40,
        },
        "depends_on": [],
        "last_update": "2026-08-20T10:00:00Z",
    }
    status = {"tasks": [task]}
    state = {"workers": {}, "queue": {"events": {}}}
    queued_events: list[dict] = []

    with (
        mock.patch.object(supervisor.runtime_ai_status, "resolve_task_sha", return_value="9" * 40),
        mock.patch.object(supervisor.runtime_ai_status, "task_pr_ci_status", return_value=("OPEN", "failure")),
    ):
        assert dispatch_engine.is_task_review_dispatch_eligible(cfg, task, "Codex") is False
        assert supervisor.is_task_review_dispatch_eligible(cfg, task, "Codex") is False
        assert supervisor.dispatch_priority_for_task(cfg, task, "Codex", task_map={"TASK-MG-FAIL-001": task}) is None

        with (
            mock.patch.object(supervisor, "load_status", return_value=status),
            mock.patch.object(supervisor, "load_event_queue", return_value=[]),
            mock.patch.object(supervisor, "commit_canonical_task_transition", return_value=True),
            mock.patch.object(dispatch_engine, "commit_canonical_task_transition", create=True, return_value=True),
            mock.patch.object(supervisor, "write_activity_log"),
            mock.patch.object(supervisor, "agent_auto_dispatch_block_reason", return_value=None),
            mock.patch.object(
                supervisor, "queue_delivery_event", side_effect=lambda _c, evt: queued_events.append(evt) or True
            ),
        ):
            supervisor.dispatch_ready_tasks(cfg, state, agent_ids_override=["codex"])

    assert len(queued_events) == 0
    assert task["status"] == "review"
    assert "Merge group run 999 failed" in task["next"]


def test_stale_wake_for_review_ready_skipped_when_ci_is_pending_or_failed() -> None:
    cfg = _base_test_config()
    task = {
        "id": "TASK-WAKE-CI-001",
        "status": "review",
        "owner": "Claude",
        "reviewer": "Codex",
        "review_submission": {
            "pr_number": 107,
            "branch": "task/TASK-WAKE-CI-001",
            "base_branch": "dev",
            "remote_sha": "8" * 40,
            **_source_evidence("8" * 40, "Claude"),
        },
        "depends_on": [],
    }
    task_map = {task["id"]: task}

    # Positive: while CI is success, wake is not stale
    with (
        mock.patch.object(supervisor.runtime_ai_status, "resolve_task_sha", return_value="8" * 40),
        mock.patch.object(supervisor.runtime_ai_status, "task_pr_ci_status", return_value=("OPEN", "success")),
    ):
        event = supervisor.build_dispatch_event(task, "Codex", REASON_REVIEW_READY, task_map)
        event["event_key"] = event["key"]
        event["target_display_name"] = "Codex"
        assert supervisor.stale_dispatch_skip_message(cfg, event, task_map) is None

    # Case 1: CI becomes pending
    with (
        mock.patch.object(supervisor.runtime_ai_status, "resolve_task_sha", return_value="8" * 40),
        mock.patch.object(supervisor.runtime_ai_status, "task_pr_ci_status", return_value=("OPEN", "pending")),
    ):
        assert supervisor.current_dispatch_event_key(cfg, event, task_map) is None
        skip_msg = supervisor.stale_dispatch_skip_message(cfg, event, task_map)
        assert skip_msg is not None
        assert "no longer eligible" in skip_msg

    # Case 2: CI becomes failure
    with (
        mock.patch.object(supervisor.runtime_ai_status, "resolve_task_sha", return_value="8" * 40),
        mock.patch.object(supervisor.runtime_ai_status, "task_pr_ci_status", return_value=("OPEN", "failure")),
    ):
        assert supervisor.current_dispatch_event_key(cfg, event, task_map) is None
        skip_msg = supervisor.stale_dispatch_skip_message(cfg, event, task_map)
        assert skip_msg is not None
        assert "no longer eligible" in skip_msg


def test_review_dispatch_eligible_when_task_review_gate_pending_but_other_ci_green() -> None:
    cfg = _base_test_config()
    task = {
        "id": "TASK-REV-GATE-PENDING-001",
        "priority": "P1",
        "status": "review",
        "owner": "Claude",
        "reviewer": "Codex",
        "review_submission": {
            "pr_number": 108,
            "branch": "task/TASK-REV-GATE-PENDING-001",
            "base_branch": "dev",
            "remote_sha": "7" * 40,
            **_source_evidence("7" * 40, "Claude"),
        },
        "depends_on": [],
        "last_update": "2026-08-20T10:00:00Z",
    }
    status = {"tasks": [task]}
    state = {"workers": {}, "queue": {"events": {}}}
    queued_events: list[dict] = []

    def fake_gh_json(args, *, cwd=None):
        return {
            "state": "OPEN",
            "headRefOid": "7" * 40,
            "headRefName": "task/TASK-REV-GATE-PENDING-001",
            "baseRefName": "dev",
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

    supervisor.runtime_ai_status._CI_STATUS_CACHE.clear()
    with (
        mock.patch.object(supervisor.runtime_ai_status, "resolve_task_sha", return_value="7" * 40),
        mock.patch.object(supervisor.runtime_ai_status, "run_gh_json_command", side_effect=fake_gh_json),
        mock.patch.object(supervisor.runtime_ai_status, "task_pr_lookup_scope", return_value=(Path("/"), [], 108)),
    ):
        assert dispatch_engine.is_task_review_dispatch_eligible(cfg, task, "Codex") is True
        assert supervisor.is_task_review_dispatch_eligible(cfg, task, "Codex") is True
        assert supervisor.dispatch_priority_for_task(cfg, task, "Codex", task_map={"TASK-REV-GATE-PENDING-001": task}) == 0

        with (
            mock.patch.object(supervisor, "load_status", return_value=status),
            mock.patch.object(supervisor, "load_event_queue", return_value=[]),
            mock.patch.object(supervisor, "commit_canonical_task_transition", return_value=True),
            mock.patch.object(dispatch_engine, "commit_canonical_task_transition", create=True, return_value=True),
            mock.patch.object(supervisor, "write_activity_log"),
            mock.patch.object(supervisor, "agent_auto_dispatch_block_reason", return_value=None),
            mock.patch.object(
                supervisor, "queue_delivery_event", side_effect=lambda _c, evt: queued_events.append(evt) or True
            ),
        ):
            assert supervisor.dispatch_ready_tasks(cfg, state, agent_ids_override=["codex"]) is True

    assert len(queued_events) == 1
    assert queued_events[0]["task_id"] == "TASK-REV-GATE-PENDING-001"
    assert queued_events[0]["target_agent"] == "Codex"
    assert queued_events[0]["reason"] == "review_ready_dispatch"


def test_review_dispatch_eligible_for_merged_submission_with_deleted_remote_branch() -> None:
    cfg = _base_test_config()
    task = {
        "id": "TASK-MERGED-DEL-001",
        "priority": "P1",
        "status": "review",
        "owner": "Claude",
        "reviewer": "Codex",
        "review_submission": {
            "pr_number": 1305,
            "branch": "task/TASK-MERGED-DEL-001",
            "base_branch": "dev",
            "remote_sha": "a" * 40,
            **_source_evidence("a" * 40, "Claude"),
            "merged_at": "2026-09-13T06:53:45Z",
            "merge_commit": "b" * 40,
            "ci_status": "success",
        },
        "depends_on": [],
        "last_update": "2026-09-13T07:00:00Z",
    }
    status = {"tasks": [task]}
    state = {"workers": {}, "queue": {"events": {}}}
    queued_events: list[dict] = []

    with (
        mock.patch.object(supervisor.runtime_ai_status, "resolve_task_sha", return_value=None),
        mock.patch.object(supervisor.runtime_ai_status, "task_pr_ci_status", return_value=("MERGED", "success")),
    ):
        assert dispatch_engine.is_task_review_dispatch_eligible(cfg, task, "Codex") is True
        assert supervisor.is_task_review_dispatch_eligible(cfg, task, "Codex") is True
        assert supervisor.dispatch_priority_for_task(cfg, task, "Codex", task_map={"TASK-MERGED-DEL-001": task}) == 0

        with (
            mock.patch.object(supervisor, "load_status", return_value=status),
            mock.patch.object(supervisor, "load_event_queue", return_value=[]),
            mock.patch.object(supervisor, "commit_canonical_task_transition", return_value=True),
            mock.patch.object(dispatch_engine, "commit_canonical_task_transition", create=True, return_value=True),
            mock.patch.object(supervisor, "write_activity_log"),
            mock.patch.object(supervisor, "agent_auto_dispatch_block_reason", return_value=None),
            mock.patch.object(
                supervisor, "queue_delivery_event", side_effect=lambda _c, evt: queued_events.append(evt) or True
            ),
        ):
            changed = supervisor.dispatch_ready_tasks(cfg, state, agent_ids_override=["codex"])

    assert changed is True
    assert len(queued_events) == 1
    assert queued_events[0]["task_id"] == "TASK-MERGED-DEL-001"
    assert queued_events[0]["target_agent"] == "Codex"
    assert queued_events[0]["reason"] == "review_ready_dispatch"


def test_review_dispatch_eligible_for_merged_submission_with_retained_remote_branch() -> None:
    cfg = _base_test_config()
    task = {
        "id": "TASK-MERGED-RET-001",
        "priority": "P1",
        "status": "review",
        "owner": "Claude",
        "reviewer": "Codex",
        "review_submission": {
            "pr_number": 1305,
            "branch": "task/TASK-MERGED-RET-001",
            "base_branch": "dev",
            "remote_sha": "a" * 40,
            **_source_evidence("a" * 40, "Claude"),
            "merged_at": "2026-09-13T06:53:45Z",
            "merge_commit": "b" * 40,
            "ci_status": "success",
        },
        "depends_on": [],
        "last_update": "2026-09-13T07:00:00Z",
    }
    with (
        mock.patch.object(supervisor.runtime_ai_status, "resolve_task_sha", return_value="a" * 40),
        mock.patch.object(supervisor.runtime_ai_status, "task_pr_ci_status", return_value=("MERGED", "success")),
    ):
        assert dispatch_engine.is_task_review_dispatch_eligible(cfg, task, "Codex") is True
        assert supervisor.is_task_review_dispatch_eligible(cfg, task, "Codex") is True


def test_review_dispatch_suppressed_for_merged_submission_when_drifted_or_ci_pending() -> None:
    cfg = _base_test_config()
    task = {
        "id": "TASK-MERGED-DRIFT-001",
        "priority": "P1",
        "status": "review",
        "owner": "Claude",
        "reviewer": "Codex",
        "review_submission": {
            "pr_number": 1305,
            "branch": "task/TASK-MERGED-DRIFT-001",
            "base_branch": "dev",
            "remote_sha": "a" * 40,
            "merged_at": "2026-09-13T06:53:45Z",
            "merge_commit": "b" * 40,
            "ci_status": "success",
        },
        "depends_on": [],
        "last_update": "2026-09-13T07:00:00Z",
    }
    status = {"tasks": [task]}
    state = {"workers": {}, "queue": {"events": {}}}
    queued_events: list[dict] = []

    # Case 1: Remote branch retained but drifted
    with (
        mock.patch.object(supervisor.runtime_ai_status, "resolve_task_sha", return_value="c" * 40),
        mock.patch.object(supervisor.runtime_ai_status, "task_pr_ci_status", return_value=("MERGED", "success")),
    ):
        assert dispatch_engine.is_task_review_dispatch_eligible(cfg, task, "Codex") is False
        with (
            mock.patch.object(supervisor, "load_status", return_value=status),
            mock.patch.object(supervisor, "load_event_queue", return_value=[]),
            mock.patch.object(supervisor, "commit_canonical_task_transition", return_value=True),
            mock.patch.object(dispatch_engine, "commit_canonical_task_transition", create=True, return_value=True),
            mock.patch.object(supervisor, "write_activity_log"),
            mock.patch.object(supervisor, "agent_auto_dispatch_block_reason", return_value=None),
            mock.patch.object(
                supervisor, "queue_delivery_event", side_effect=lambda _c, evt: queued_events.append(evt) or True
            ),
        ):
            supervisor.dispatch_ready_tasks(cfg, state, agent_ids_override=["codex"])
        assert len(queued_events) == 0
        assert "drifted" in task.get("next", "")

    # Case 2: CI pending
    with (
        mock.patch.object(supervisor.runtime_ai_status, "resolve_task_sha", return_value=None),
        mock.patch.object(supervisor.runtime_ai_status, "task_pr_ci_status", return_value=("MERGED", "pending")),
    ):
        assert dispatch_engine.is_task_review_dispatch_eligible(cfg, task, "Codex") is False




# --- Conflicted review PR recovery (ODP-REVIEW-CONFLICT-CI-RECOVERY-001) -----
#
# A review PR that conflicts with its base has no merge commit, so GitHub runs
# no workflow on that head: check-runs, check-suites and Actions runs are all
# zero, `task_pr_ci_status` answers `none`, and reviewer dispatch - which
# requires terminal CI success on the exact submitted head - waits forever.
# These cover the one restricted recovery entry and, at least as importantly,
# every reading it must decline to act on.

#: The exact head #1170 sat on: OPEN, CONFLICTING, zero checks, waiting on a
#: check that could not arrive.
CONFLICT_HEAD = "847d498493343d0e8c1227f4eb3bf64a04448fa6"
CONFLICT_REPO = "alfloop-dev/odayplus"
CONFLICT_TASK_ID = "ODP-CONFLICT-001"


def _conflicted_review_task(**overrides) -> dict:
    """A review whose PR provenance is verified and whose head is unmerged."""
    task = {
        "id": CONFLICT_TASK_ID,
        "status": "review",
        "owner": "Claude",
        "reviewer": "Codex",
        "repository": CONFLICT_REPO,
        "branch": f"task/{CONFLICT_TASK_ID}",
        "pr_number": 1170,
        "depends_on": [],
        "acceptance": ["the original acceptance must survive recovery"],
        "review_reopen_count": 2,
        "review_churn_reassigned_at_count": 2,
        "human_continuation_approval_history": [
            {"approval_id": "hc-1", "status": "consumed"}
        ],
        "waiting_for": "Codex",
        "review_submission": {
            "pr_number": 1170,
            "branch": f"task/{CONFLICT_TASK_ID}",
            "base_branch": "dev",
            "remote_sha": CONFLICT_HEAD,
            "pr_url": f"https://github.com/{CONFLICT_REPO}/pull/1170",
        },
    }
    task.update(overrides)
    return task


def _pr_facts(state="OPEN", merge_state="CONFLICTING", head=CONFLICT_HEAD) -> dict:
    payload = {"state": state, "mergeStateStatus": merge_state, "headRefOid": head}
    return {key: value for key, value in payload.items() if value is not None}


def _run_recovery(
    task,
    *,
    ci=("OPEN", "none"),
    ci_error=None,
    reads=None,
    status=None,
    busy_task_ids=frozenset(),
    commit_ok=True,
    timeline=None,
):
    """Drive the recovery over one task and report what it did.

    `reads` is the sequence of `gh pr view` answers: a dict is a JSON payload,
    a str is raw stdout, and None makes `gh` fail. The last entry repeats, so a
    single-element list means both reads agree.

    `ci` and `ci_error` take the same shape: a bare answer applies to every CI
    read, and a list walks the reads in order with its last entry repeating, so
    a two-entry list is "the cached verdict said one thing and the live one says
    another". `timeline`, if given, collects `("gh", selector)` and
    `("ci", max_age_seconds)` in call order, which is how the ordering of the
    two PR reads around the authorising CI read is asserted.
    """
    import github_bus

    cfg = _base_test_config()
    if status is None:
        status = {
            "tasks": [task],
            "handoffs": [
                {
                    "task_id": task["id"],
                    "from": task.get("owner"),
                    "to": task.get("reviewer"),
                    "status": "pending",
                }
            ],
        }
    # `recover_conflicted_review_prs` resolves supervisor-owned names through
    # the module scope its entrypoint caller syncs, so sync it here too.
    dispatch_engine._sync_supervisor_scope()

    remaining = list(reads if reads is not None else [_pr_facts()])
    gh_calls: list[list[str]] = []
    events = timeline if timeline is not None else []

    def fake_run_gh(args, **_kwargs):
        gh_calls.append(list(args))
        events.append(("gh", args[2] if len(args) > 2 else ""))
        answer = remaining.pop(0) if len(remaining) > 1 else (remaining[0] if remaining else {})
        if answer is None:
            raise github_bus.GitHubBusOffline("gh could not reach api.github.com")
        stdout = answer if isinstance(answer, str) else json.dumps(answer)
        return subprocess.CompletedProcess(
            args=["gh", *args], returncode=0, stdout=stdout, stderr=""
        )

    ci_answers = list(ci) if isinstance(ci, list) else [ci]
    ci_errors = list(ci_error) if isinstance(ci_error, list) else [ci_error]

    def fake_ci(_task_id, *_args, **kwargs):
        events.append(("ci", kwargs.get("max_age_seconds")))
        error = ci_errors.pop(0) if len(ci_errors) > 1 else ci_errors[0]
        if error is not None:
            raise error
        return ci_answers.pop(0) if len(ci_answers) > 1 else ci_answers[0]

    logged: list[dict] = []
    record = lambda _cfg, event: logged.append(event)  # noqa: E731

    with (
        mock.patch.object(github_bus, "run_gh", side_effect=fake_run_gh),
        mock.patch.object(
            supervisor.runtime_ai_status, "task_pr_ci_status", side_effect=fake_ci
        ),
        mock.patch.object(
            supervisor, "commit_canonical_task_transition", return_value=commit_ok
        ),
        mock.patch.object(supervisor, "write_activity_log", side_effect=record),
        mock.patch.object(dispatch_engine, "write_activity_log", create=True, side_effect=record),
    ):
        changed = dispatch_engine.recover_conflicted_review_prs(
            cfg, status, {"review"}, busy_task_ids=set(busy_task_ids)
        )
    return changed, gh_calls, logged, status


def test_conflicted_review_with_no_ci_is_returned_to_its_owner() -> None:
    """#1170's exact shape: OPEN, conflicting, zero checks, waiting forever."""
    task = _conflicted_review_task()

    changed, gh_calls, logged, status = _run_recovery(task)

    assert changed is True
    assert task["status"] == "in_progress"
    # Handed back to the same owner; nothing about the review is rewritten.
    assert task["owner"] == "Claude"
    assert task["reviewer"] == "Codex"
    assert task["acceptance"] == ["the original acceptance must survive recovery"]
    assert task["review_reopen_count"] == 2
    assert task["review_churn_reassigned_at_count"] == 2
    assert task["human_continuation_approval_history"] == [
        {"approval_id": "hc-1", "status": "consumed"}
    ]
    assert task["review_submission"]["remote_sha"] == CONFLICT_HEAD
    assert task[dispatch_engine.REVIEW_CONFLICT_RECOVERY_HEAD_FIELD] == CONFLICT_HEAD
    # The reviewer must not keep holding work that went back to its owner.
    assert "waiting_for" not in task
    assert status["handoffs"][0]["status"] == "done"
    # `next` has to say what an owner must do, not just that something happened.
    assert "conflicts with its base" in task["next"]
    assert CONFLICT_HEAD[:8] in task["next"]
    assert "advance the base" in task["next"]
    # The transition is the canonical one, entered by its named restricted door,
    # under the reopen category that review churn deliberately does not count.
    requeued = [event for event in logged if event["type"] == "ci_repair_requeued"]
    assert len(requeued) == 1
    assert requeued[0]["entry"] == "conflicted_review"
    assert requeued[0]["category"] == "control_plane_recovery"
    assert requeued[0]["approval_cleared"] is False
    recovered = [event for event in logged if event["type"] == "review_conflict_ci_recovered"]
    assert len(recovered) == 1
    assert recovered[0]["pr_number"] == 1170
    assert recovered[0]["head"] == CONFLICT_HEAD
    # Both reads are bound to the task's own repository and PR number: asking
    # this checkout's origin about #1170 answers about an unrelated PR.
    assert len(gh_calls) == 2
    for call in gh_calls:
        assert call[:3] == ["pr", "view", "1170"]
        assert call[call.index("--repo") + 1] == CONFLICT_REPO


@pytest.mark.parametrize(
    ("label", "kwargs"),
    [
        # Every CI answer other than "GitHub has run nothing here".
        ("ci_pending", {"ci": ("OPEN", "pending")}),
        ("ci_success", {"ci": ("OPEN", "success")}),
        ("ci_failure", {"ci": ("OPEN", "failure")}),
        ("ci_unknown", {"ci": ("OPEN", "unknown")}),
        ("ci_unreadable_pr", {"ci": (None, "unknown")}),
        ("ci_probe_raises", {"ci_error": RuntimeError("gh unreachable")}),
        # The PR is no longer an open review.
        ("pr_closed_by_ci_probe", {"ci": ("CLOSED", "none")}),
        ("pr_closed", {"reads": [_pr_facts(state="CLOSED")]}),
        ("pr_merged", {"reads": [_pr_facts(state="MERGED")]}),
        # Merge states that resolve without an owner touching the branch.
        ("merge_state_clean", {"reads": [_pr_facts(merge_state="CLEAN")]}),
        ("merge_state_blocked", {"reads": [_pr_facts(merge_state="BLOCKED")]}),
        ("merge_state_behind", {"reads": [_pr_facts(merge_state="BEHIND")]}),
        ("merge_state_unknown", {"reads": [_pr_facts(merge_state="UNKNOWN")]}),
        # GitHub could not be read, or did not answer the whole question.
        ("gh_offline", {"reads": [None]}),
        ("gh_malformed_json", {"reads": ["not json"]}),
        ("gh_empty_payload", {"reads": [{}]}),
        ("missing_head", {"reads": [_pr_facts(head=None)]}),
        ("missing_merge_state", {"reads": [_pr_facts(merge_state=None)]}),
        ("missing_state", {"reads": [_pr_facts(state=None)]}),
        # The branch moved past what was submitted for review.
        ("head_drift", {"reads": [_pr_facts(head="b" * 40)]}),
    ],
)
def test_recovery_declines_every_unconfirmable_reading(label: str, kwargs: dict) -> None:
    """Only facts GitHub states outright may move a review. Otherwise, wait."""
    task = _conflicted_review_task()

    changed, _gh_calls, logged, status = _run_recovery(task, **kwargs)

    assert changed is False, label
    assert task["status"] == "review", label
    assert dispatch_engine.REVIEW_CONFLICT_RECOVERY_HEAD_FIELD not in task, label
    assert task["waiting_for"] == "Codex", label
    assert status["handoffs"][0]["status"] == "pending", label
    assert logged == [], label


def test_recovery_declines_when_the_facts_change_between_the_two_reads() -> None:
    """A head that moves, a PR that closes, or a conflict resolved mid-check."""
    for second_read in (
        _pr_facts(head="c" * 40),
        _pr_facts(state="CLOSED"),
        _pr_facts(merge_state="CLEAN"),
        None,
    ):
        task = _conflicted_review_task()

        changed, gh_calls, _logged, _status = _run_recovery(
            task, reads=[_pr_facts(), second_read]
        )

        assert changed is False
        assert task["status"] == "review"
        assert dispatch_engine.REVIEW_CONFLICT_RECOVERY_HEAD_FIELD not in task
        assert len(gh_calls) == 2


def test_the_authorising_ci_read_is_taken_fresh_and_after_the_first_pr_read() -> None:
    """The premise of this repair cannot be served from a cache.

    `task_pr_ci_status` answers from a ten-second cache by default, so the
    verdict that opened this lane may describe a moment before the PR reads
    that follow it. That first read stays -- it is the cheap way to drop the
    tasks that are not this shape -- but the transition is authorised by a
    second read taken with the cache bypassed, after the PR facts and before
    they are confirmed unchanged.
    """
    task = _conflicted_review_task()
    timeline: list[tuple[str, object]] = []

    changed, gh_calls, _logged, _status = _run_recovery(task, timeline=timeline)

    assert changed is True
    assert len(gh_calls) == 2
    assert timeline == [
        # Cheap disqualifier: whatever the reader already knows.
        ("ci", None),
        # PR facts A.
        ("gh", "1170"),
        # The read the transition actually rests on, cache bypassed.
        ("ci", 0),
        # PR facts B, confirming nothing moved while CI was asked.
        ("gh", "1170"),
    ]


@pytest.mark.parametrize(
    ("label", "kwargs"),
    [
        # The conflict was resolved a moment ago and GitHub has started the
        # checks. Requeueing now pulls a review out from under a live run.
        ("checks_started", {"ci": [("OPEN", "none"), ("OPEN", "pending")]}),
        ("checks_finished_green", {"ci": [("OPEN", "none"), ("OPEN", "success")]}),
        ("checks_finished_red", {"ci": [("OPEN", "none"), ("OPEN", "failure")]}),
        # `gh` could not answer the second time; an unreadable state is not a
        # confirmed empty one.
        ("ci_unknown", {"ci": [("OPEN", "none"), ("OPEN", "unknown")]}),
        ("pr_unreadable", {"ci": [("OPEN", "none"), (None, "unknown")]}),
        # The PR stopped being an open review between the two reads.
        ("pr_closed", {"ci": [("OPEN", "none"), ("CLOSED", "none")]}),
        ("pr_merged", {"ci": [("OPEN", "none"), ("MERGED", "none")]}),
        # The live read itself failed.
        ("fresh_read_raises", {"ci_error": [None, RuntimeError("gh unreachable")]}),
    ],
)
def test_ci_that_starts_after_the_cached_verdict_stops_the_recovery(
    label: str, kwargs: dict
) -> None:
    """The race the single cached read could not see."""
    task = _conflicted_review_task()
    timeline: list[tuple[str, object]] = []

    changed, gh_calls, logged, status = _run_recovery(task, timeline=timeline, **kwargs)

    assert changed is False, label
    assert task["status"] == "review", label
    # No marker: this head is unresolved, not recovered, and a later tick that
    # finds it genuinely checkless must still be able to act on it.
    assert dispatch_engine.REVIEW_CONFLICT_RECOVERY_HEAD_FIELD not in task, label
    assert task["waiting_for"] == "Codex", label
    assert status["handoffs"][0]["status"] == "pending", label
    assert logged == [], label
    # It stopped at the fresh read: PR facts A was taken, PR facts B never was.
    assert timeline == [("ci", None), ("gh", "1170"), ("ci", 0)], label
    assert len(gh_calls) == 1, label


@pytest.mark.parametrize(
    ("label", "task_overrides", "busy_task_ids"),
    [
        ("human_gate_class", {"task_class": "human_gate"}, frozenset()),
        ("human_required_roles", {"human_required_roles": ["ops"]}, frozenset()),
        ("pending_human_gate", {"gate_status": "pending_human_review"}, frozenset()),
        ("human_waiting_gate", {"waiting_for": "Human/Ops"}, frozenset()),
        ("human_owner", {"owner": "Human/Ops"}, frozenset()),
        ("non_dispatchable", {"non_dispatchable": True}, frozenset()),
        ("active_or_pending_worker", {}, frozenset({CONFLICT_TASK_ID})),
        (
            "live_helper_lease",
            {
                "helper_execution_lease": {
                    "claimed_by": "Antigravity7",
                    "lease_expires_at": (
                        datetime.now(UTC) + timedelta(minutes=20)
                    ).strftime("%Y-%m-%dT%H:%M:%SZ"),
                }
            },
            frozenset(),
        ),
        ("frozen_approved_head", {"approved_head": CONFLICT_HEAD}, frozenset()),
        (
            "queued_merge_route",
            {"merge_route": {"head": CONFLICT_HEAD, "route": "queued"}},
            frozenset(),
        ),
        ("unsubmitted_review", {"review_submission": None}, frozenset()),
        (
            "submission_head_not_a_sha",
            {
                "review_submission": {
                    "pr_number": 1170,
                    "branch": f"task/{CONFLICT_TASK_ID}",
                    "base_branch": "dev",
                    "remote_sha": "HEAD",
                }
            },
            frozenset(),
        ),
        ("already_in_progress", {"status": "in_progress"}, frozenset()),
        ("already_approved", {"status": "review_approved"}, frozenset()),
    ],
)
def test_conflicted_review_never_acts_on_a_gated_frozen_or_busy_task(
    label: str, task_overrides: dict, busy_task_ids: frozenset
) -> None:
    """These are decided locally, so GitHub is never asked about them at all."""
    original_status = str(_conflicted_review_task(**task_overrides)["status"])
    task = _conflicted_review_task(**task_overrides)

    changed, gh_calls, logged, status = _run_recovery(task, busy_task_ids=busy_task_ids)

    assert changed is False, label
    assert task["status"] == original_status, label
    assert dispatch_engine.REVIEW_CONFLICT_RECOVERY_HEAD_FIELD not in task, label
    assert status["handoffs"][0]["status"] == "pending", label
    assert gh_calls == [], label
    assert logged == [], label


def test_conflicted_review_declines_when_the_task_repository_cannot_be_resolved() -> None:
    """A PR number is only meaningful against a known repository."""
    task = _conflicted_review_task()
    task.pop("repository")

    with mock.patch.object(dispatch_engine, "_task_repository_slug", return_value=""):
        changed, gh_calls, _logged, _status = _run_recovery(task)

    assert changed is False
    assert task["status"] == "review"
    assert gh_calls == []


def test_conflicted_review_repeated_polls_and_restarts_recover_one_head_exactly_once() -> None:
    """The marker is written by the same commit that moves the status."""
    task = _conflicted_review_task()
    status = {
        "tasks": [task],
        "handoffs": [
            {"task_id": CONFLICT_TASK_ID, "from": "Claude", "to": "Codex", "status": "pending"}
        ],
    }

    first, _calls, _logged, _status = _run_recovery(task, status=status)
    assert first is True
    assert task["status"] == "in_progress"

    # Same tick, polled again: the task is no longer in review.
    second, second_calls, _logged, _status = _run_recovery(task, status=status)
    assert second is False
    assert second_calls == []

    # After a supervisor restart the owner has resubmitted the identical
    # conflicting head. Bouncing it again would be a loop, not a recovery.
    resubmitted = _conflicted_review_task(
        **{
            dispatch_engine.REVIEW_CONFLICT_RECOVERY_HEAD_FIELD: CONFLICT_HEAD,
        }
    )
    third, third_calls, third_logged, _status = _run_recovery(resubmitted)
    assert third is False
    assert resubmitted["status"] == "review"
    assert third_calls == []
    assert third_logged == []

    # A genuinely new head is a new fact and is recovered on its own merits.
    advanced_head = "d" * 40
    advanced = _conflicted_review_task(
        **{dispatch_engine.REVIEW_CONFLICT_RECOVERY_HEAD_FIELD: CONFLICT_HEAD}
    )
    advanced["review_submission"]["remote_sha"] = advanced_head
    fourth, _calls, _logged, _status = _run_recovery(
        advanced, reads=[_pr_facts(head=advanced_head)]
    )
    assert fourth is True
    assert advanced[dispatch_engine.REVIEW_CONFLICT_RECOVERY_HEAD_FIELD] == advanced_head


def test_conflicted_review_a_recovery_that_does_not_persist_leaves_the_head_recoverable() -> None:
    """Marking a head recovered on a commit that never landed would strand it."""
    task = _conflicted_review_task()

    changed, _calls, logged, _status = _run_recovery(task, commit_ok=False)

    assert changed is False
    assert dispatch_engine.REVIEW_CONFLICT_RECOVERY_HEAD_FIELD not in task
    assert logged == []


def test_canonical_ci_repair_transition_keeps_its_review_approved_guard() -> None:
    """The widened guard belongs to the named entry, not to every caller."""
    cfg = _base_test_config()

    def _requeue(task, **kwargs):
        status = {"tasks": [task], "handoffs": []}
        logged: list[dict] = []
        with (
            mock.patch.object(supervisor, "commit_canonical_task_transition", return_value=True),
            mock.patch.object(
                supervisor, "write_activity_log", side_effect=lambda _c, e: logged.append(e)
            ),
        ):
            return supervisor.requeue_task_for_ci_repair(
                cfg, status, task, message="repair", **kwargs
            ), logged

    # A review is still refused by every existing caller.
    task = _conflicted_review_task()
    changed, logged = _requeue(task, clear_approval=True)
    assert changed is False
    assert task["status"] == "review"
    assert logged == []

    # And the queue-ejection lane is unchanged.
    approved = _conflicted_review_task(
        status="review_approved",
        approved_head=CONFLICT_HEAD,
        merge_route={"head": CONFLICT_HEAD, "route": "queued"},
    )
    changed, logged = _requeue(approved, clear_approval=True)
    assert changed is True
    assert approved["status"] == "in_progress"
    assert "approved_head" not in approved
    assert "merge_route" not in approved
    assert logged[0]["entry"] == "review_approved"


@pytest.mark.parametrize(
    ("label", "overrides"),
    [
        ("frozen_approved_head", {"approved_head": CONFLICT_HEAD}),
        ("queued_merge_route", {"merge_route": {"head": CONFLICT_HEAD, "route": "queued"}}),
        ("unsubmitted_review", {"review_submission": None}),
        ("human_gate", {"task_class": "human_gate"}),
        ("human_waiting_gate", {"waiting_for": "Human/Ops"}),
        ("human_owner", {"owner": "Human/Ops"}),
        ("non_dispatchable", {"non_dispatchable": True}),
        ("wrong_status", {"status": "in_progress"}),
    ],
)
def test_conflicted_review_named_entry_still_refuses_invalid_review(
    label: str, overrides: dict
) -> None:
    """Even through the restricted door, the transition guards itself."""
    cfg = _base_test_config()
    task = _conflicted_review_task(**overrides)
    original_status = task["status"]
    status = {"tasks": [task], "handoffs": []}

    with (
        mock.patch.object(supervisor, "commit_canonical_task_transition", return_value=True),
        mock.patch.object(supervisor, "write_activity_log"),
    ):
        changed = supervisor.requeue_task_for_ci_repair(
            cfg,
            status,
            task,
            message="repair",
            clear_approval=False,
            allow_conflicted_review=True,
        )

    assert changed is False, label
    assert task["status"] == original_status, label


def test_conflicted_review_dispatch_ready_tasks_recovers_without_reviewer_slot() -> None:
    """The wait is on the reviewer's slot, so the repair must not need one."""
    import github_bus

    cfg = _base_test_config()
    task = _conflicted_review_task()
    status = {
        "tasks": [task],
        "handoffs": [
            {"task_id": CONFLICT_TASK_ID, "from": "Claude", "to": "Codex", "status": "pending"}
        ],
    }
    state = {"workers": {}, "queue": {"events": {}}}
    queued_events: list[dict] = []

    def fake_run_gh(args, **_kwargs):
        return subprocess.CompletedProcess(
            args=["gh", *args], returncode=0, stdout=json.dumps(_pr_facts()), stderr=""
        )

    with (
        mock.patch.object(github_bus, "run_gh", side_effect=fake_run_gh),
        mock.patch.object(
            supervisor.runtime_ai_status,
            "task_pr_ci_status",
            return_value=("OPEN", "none"),
        ),
        mock.patch.object(supervisor, "load_status", return_value=status),
        mock.patch.object(supervisor, "load_event_queue", return_value=[]),
        mock.patch.object(supervisor, "commit_canonical_task_transition", return_value=True),
        mock.patch.object(supervisor, "write_activity_log"),
        mock.patch.object(supervisor, "agent_auto_dispatch_block_reason", return_value=None),
        mock.patch.object(
            dispatch_engine, "task_reality_reconcile_is_due", return_value=False
        ),
        mock.patch.object(
            supervisor,
            "queue_delivery_event",
            side_effect=lambda _c, evt: queued_events.append(evt) or True,
        ),
    ):
        changed = supervisor.dispatch_ready_tasks(cfg, state, agent_ids_override=["antigravity7"])

    assert changed is True
    assert queued_events == []
    assert task["status"] == "in_progress"
    assert task["owner"] == "Claude"
    assert task[dispatch_engine.REVIEW_CONFLICT_RECOVERY_HEAD_FIELD] == CONFLICT_HEAD
    assert status["handoffs"][0]["status"] == "done"


# --- Review CI failure recovery -----------------------------------------------
#
# An unapproved review PR whose required CI fails is suppressed from reviewer
# dispatch, but without recovery it sits in `review` indefinitely: the reviewer
# will not review a red PR, and the owner is never re-dispatched.
# `recover_failed_ci_review_prs` recovers these back to `in_progress` under
# `control_plane_recovery`.

FAILED_CI_HEAD = "a964c83d66103444953e4ed2e8741b8e484a0f42"
FAILED_CI_REPO = "alfloop-dev/odayplus"
FAILED_CI_TASK_ID = "ODP-DATA-PLANE-DELETE-PROPAGATION-001"


def _failed_ci_review_task(**overrides) -> dict:
    """A review task whose PR CI has failed."""
    task = {
        "id": FAILED_CI_TASK_ID,
        "status": "review",
        "owner": "Antigravity",
        "reviewer": "Codex2",
        "repository": FAILED_CI_REPO,
        "branch": f"task/{FAILED_CI_TASK_ID}",
        "pr_number": 1282,
        "depends_on": [],
        "acceptance": ["the original acceptance must survive recovery"],
        "review_reopen_count": 1,
        "review_churn_reassigned_at_count": 1,
        "human_continuation_approval_history": [
            {"approval_id": "hc-1", "status": "consumed"}
        ],
        "waiting_for": "Codex2",
        "review_submission": {
            "pr_number": 1282,
            "branch": f"task/{FAILED_CI_TASK_ID}",
            "base_branch": "dev",
            "remote_sha": FAILED_CI_HEAD,
            "pr_url": f"https://github.com/{FAILED_CI_REPO}/pull/1282",
        },
    }
    task.update(overrides)
    return task


def _failed_ci_pr_facts(
    *,
    state="OPEN",
    head=FAILED_CI_HEAD,
    status_check_rollup=None,
    failed_check_name="product-e2e-gate",
    details_url="https://github.com/alfloop-dev/odayplus/actions/runs/34386285095/job/102583329286",
) -> dict:
    if status_check_rollup is not None:
        rollup = status_check_rollup
    else:
        rollup = [
            {
                "__typename": "CheckRun",
                "name": failed_check_name,
                "workflowName": "CI",
                "status": "COMPLETED",
                "conclusion": "FAILURE",
                "detailsUrl": details_url,
                "startedAt": "2026-09-09T23:00:00Z",
                "completedAt": "2026-09-09T23:05:00Z",
            },
            {
                "__typename": "CheckRun",
                "name": "product",
                "workflowName": "CI",
                "status": "COMPLETED",
                "conclusion": "SUCCESS",
                "startedAt": "2026-09-09T23:00:00Z",
                "completedAt": "2026-09-09T23:04:00Z",
            },
        ]
    return {
        "state": state,
        "headRefOid": head,
        "statusCheckRollup": rollup,
    }


def _run_ci_failure_recovery(
    task,
    *,
    ci=("OPEN", "failure"),
    ci_error=None,
    reads=None,
    status=None,
    busy_task_ids=frozenset(),
    commit_ok=True,
    timeline=None,
):
    import github_bus

    cfg = _base_test_config()
    if status is None:
        status = {
            "tasks": [task],
            "handoffs": [
                {
                    "task_id": task["id"],
                    "from": task.get("owner"),
                    "to": task.get("reviewer"),
                    "status": "pending",
                }
            ],
        }
    dispatch_engine._sync_supervisor_scope()

    head = task.get("review_submission", {}).get("remote_sha", FAILED_CI_HEAD)
    remaining = list(reads if reads is not None else [_failed_ci_pr_facts(head=head)])
    gh_calls: list[list[str]] = []
    events = timeline if timeline is not None else []

    def fake_run_gh(args, **_kwargs):
        gh_calls.append(list(args))
        events.append(("gh", args[2] if len(args) > 2 else ""))
        answer = remaining.pop(0) if len(remaining) > 1 else (remaining[0] if remaining else {})
        if answer is None:
            raise github_bus.GitHubBusOffline("gh could not reach api.github.com")
        stdout = answer if isinstance(answer, str) else json.dumps(answer)
        return subprocess.CompletedProcess(
            args=["gh", *args], returncode=0, stdout=stdout, stderr=""
        )

    ci_answers = list(ci) if isinstance(ci, list) else [ci]
    ci_errors = list(ci_error) if isinstance(ci_error, list) else [ci_error]

    def fake_ci(_task_id, *_args, **kwargs):
        events.append(("ci", kwargs.get("max_age_seconds")))
        error = ci_errors.pop(0) if len(ci_errors) > 1 else ci_errors[0]
        if error is not None:
            raise error
        return ci_answers.pop(0) if len(ci_answers) > 1 else ci_answers[0]

    logged: list[dict] = []
    record = lambda _cfg, event: logged.append(event)  # noqa: E731

    with (
        mock.patch.object(github_bus, "run_gh", side_effect=fake_run_gh),
        mock.patch.object(
            supervisor.runtime_ai_status, "task_pr_ci_status", side_effect=fake_ci
        ),
        mock.patch.object(
            supervisor, "commit_canonical_task_transition", return_value=commit_ok
        ),
        mock.patch.object(supervisor, "write_activity_log", side_effect=record),
        mock.patch.object(dispatch_engine, "write_activity_log", create=True, side_effect=record),
    ):
        changed = dispatch_engine.recover_failed_ci_review_prs(
            cfg, status, {"review"}, busy_task_ids=set(busy_task_ids)
        )
    return changed, gh_calls, logged, status


def test_ci_failure_review_is_returned_to_its_owner_with_actionable_diagnostics() -> None:
    """An unapproved review task with CI failure is returned to its owner with exact diagnostics."""
    task = _failed_ci_review_task()

    changed, gh_calls, logged, status = _run_ci_failure_recovery(task)

    assert changed is True
    assert task["status"] == "in_progress"
    assert task["owner"] == "Antigravity"
    assert task["reviewer"] == "Codex2"
    assert task["acceptance"] == ["the original acceptance must survive recovery"]
    assert task["review_reopen_count"] == 1
    assert task["review_churn_reassigned_at_count"] == 1
    assert task["human_continuation_approval_history"] == [
        {"approval_id": "hc-1", "status": "consumed"}
    ]
    assert task["review_submission"]["remote_sha"] == FAILED_CI_HEAD
    assert task[dispatch_engine.REVIEW_CI_FAILURE_RECOVERY_HEAD_FIELD] == FAILED_CI_HEAD
    assert "waiting_for" not in task
    assert status["handoffs"][0]["status"] == "done"
    assert "product-e2e-gate" in task["next"]
    assert "FAILURE" in task["next"]
    assert "actions/runs/34386285095/job/102583329286" in task["next"]
    assert "boundedly retry transient infra failures" in task["next"]
    assert FAILED_CI_HEAD[:8] in task["next"]
    assert "task_finalize.sh" in task["next"]

    requeued = [event for event in logged if event["type"] == "ci_repair_requeued"]
    assert len(requeued) == 1
    assert requeued[0]["entry"] == "review_ci_failure"
    assert requeued[0]["category"] == "control_plane_recovery"
    assert requeued[0]["approval_cleared"] is False
    recovered = [event for event in logged if event["type"] == "review_ci_failure_recovered"]
    assert len(recovered) == 1
    assert recovered[0]["pr_number"] == 1282
    assert recovered[0]["head"] == FAILED_CI_HEAD
    assert len(recovered[0]["failed_checks"]) == 1
    assert recovered[0]["failed_checks"][0]["name"] == "product-e2e-gate"
    assert recovered[0]["failed_checks"][0]["conclusion"] == "FAILURE"
    assert len(gh_calls) == 2
    for call in gh_calls:
        assert call[:3] == ["pr", "view", "1282"]
        assert call[call.index("--repo") + 1] == FAILED_CI_REPO


def test_failed_review_returns_to_owner_once_after_shared_dependency_finishes() -> None:
    """A failure bound to a real prerequisite waits for it, then returns once on the bare SHA."""
    task = _failed_ci_review_task()
    task["depends_on"] = ["T-UPSTREAM"]
    upstream = {"id": "T-UPSTREAM", "status": "blocked", "depends_on": []}
    status = {"tasks": [task, upstream], "handoffs": []}

    changed, calls, _, _ = _run_ci_failure_recovery(task, status=status)
    assert not changed and not calls
    assert task["status"] == "review"
    assert dispatch_engine.REVIEW_CI_FAILURE_RECOVERY_HEAD_FIELD not in task

    upstream["status"] = "done"
    changed, _, logged, _ = _run_ci_failure_recovery(task, status=status)
    assert changed and task["status"] == "in_progress"
    # The marker keeps its pure-SHA meaning; no dependency text is folded in.
    assert task[dispatch_engine.REVIEW_CI_FAILURE_RECOVERY_HEAD_FIELD] == FAILED_CI_HEAD
    assert "set_dependencies" in task["next"]
    assert "existing" in task["next"]
    assert [e["type"] for e in logged] == ["ci_repair_requeued", "review_ci_failure_recovered"]

    # The owner resubmits the identical failing head: it is not bounced again.
    task["status"] = "review"
    changed, calls, _, _ = _run_ci_failure_recovery(task, status=status)
    assert not changed and not calls
    assert task["status"] == "review"


def test_legacy_sha_marker_is_not_rebounced_once_dependencies_complete() -> None:
    """A marker written before dependency gating already recorded this head's single return."""
    task = _failed_ci_review_task()
    task["depends_on"] = ["T-UPSTREAM"]
    task[dispatch_engine.REVIEW_CI_FAILURE_RECOVERY_HEAD_FIELD] = FAILED_CI_HEAD.upper()
    upstream = {"id": "T-UPSTREAM", "status": "done", "depends_on": []}
    status = {"tasks": [task, upstream], "handoffs": []}

    changed, calls, _, _ = _run_ci_failure_recovery(task, status=status)

    assert not changed and not calls
    assert task["status"] == "review"
    assert task[dispatch_engine.REVIEW_CI_FAILURE_RECOVERY_HEAD_FIELD] == FAILED_CI_HEAD.upper()


def test_unknown_dependency_keeps_failed_review_waiting() -> None:
    """A dependency the board cannot resolve is not done; nothing is guessed."""
    task = _failed_ci_review_task()
    task["depends_on"] = ["T-MISSING"]
    status = {"tasks": [task], "handoffs": []}

    changed, calls, _, _ = _run_ci_failure_recovery(task, status=status)

    assert not changed and not calls
    assert task["status"] == "review"


def test_ci_failure_recovery_declines_pending_in_progress_checks() -> None:
    """When a CI run is still in-progress (e.g. 1 failure + 1 in_progress), do not recover."""
    task = _failed_ci_review_task()
    rollup = [
        {
            "__typename": "CheckRun",
            "name": "product-e2e-gate",
            "workflowName": "CI",
            "status": "COMPLETED",
            "conclusion": "FAILURE",
            "detailsUrl": "https://github.com/alfloop-dev/odayplus/actions/runs/34386285095/job/102583329286",
        },
        {
            "__typename": "CheckRun",
            "name": "product-integration",
            "workflowName": "CI",
            "status": "IN_PROGRESS",
            "conclusion": None,
        },
    ]
    changed, _gh_calls, logged, _status = _run_ci_failure_recovery(
        task, reads=[_failed_ci_pr_facts(status_check_rollup=rollup)]
    )

    assert changed is False
    assert task["status"] == "review"
    assert dispatch_engine.REVIEW_CI_FAILURE_RECOVERY_HEAD_FIELD not in task
    assert logged == []


def test_ci_failure_recovery_declines_unknown_conclusion() -> None:
    """When a check has an unrecognized conclusion, treat as unverifiable reading."""
    task = _failed_ci_review_task()
    rollup = [
        {
            "__typename": "CheckRun",
            "name": "product-e2e-gate",
            "workflowName": "CI",
            "status": "COMPLETED",
            "conclusion": "SOME_UNKNOWN_CONCLUSION",
        }
    ]
    changed, _gh_calls, logged, _status = _run_ci_failure_recovery(
        task, reads=[_failed_ci_pr_facts(status_check_rollup=rollup)]
    )

    assert changed is False
    assert task["status"] == "review"
    assert logged == []


def test_ci_failure_recovery_declines_malformed_checks() -> None:
    """When rollup has malformed non-dict items, fail safe and decline recovery."""
    task = _failed_ci_review_task()
    rollup = ["not-a-dict-check-object"]
    changed, _gh_calls, logged, _status = _run_ci_failure_recovery(
        task, reads=[_failed_ci_pr_facts(status_check_rollup=rollup)]
    )

    assert changed is False
    assert task["status"] == "review"
    assert logged == []


def test_ci_failure_recovery_declines_human_waiting_gate() -> None:
    """When a review task is waiting for Human/Ops, recovery must not reopen or clear it."""
    task = _failed_ci_review_task(waiting_for="Human/Ops")
    changed, _gh_calls, logged, _status = _run_ci_failure_recovery(task)

    assert changed is False
    assert task["status"] == "review"
    assert task["waiting_for"] == "Human/Ops"
    assert logged == []


def test_ci_failure_recovery_declines_human_owner() -> None:
    """When a review task is owned by Human/Ops, recovery must not act on it."""
    task = _failed_ci_review_task(owner="Human/Ops")
    changed, _gh_calls, logged, _status = _run_ci_failure_recovery(task)

    assert changed is False
    assert task["status"] == "review"
    assert logged == []


@pytest.mark.parametrize(
    ("label", "kwargs"),
    [
        ("ci_pending", {"ci": ("OPEN", "pending")}),
        ("ci_success", {"ci": ("OPEN", "success")}),
        ("ci_none", {"ci": ("OPEN", "none")}),
        ("ci_unknown", {"ci": ("OPEN", "unknown")}),
        ("ci_unreadable_pr", {"ci": (None, "unknown")}),
        ("ci_probe_raises", {"ci_error": RuntimeError("gh unreachable")}),
        ("pr_closed_by_ci_probe", {"ci": ("CLOSED", "failure")}),
        ("pr_closed", {"reads": [_failed_ci_pr_facts(state="CLOSED", head=FAILED_CI_HEAD)]}),
        ("pr_merged", {"reads": [_failed_ci_pr_facts(state="MERGED", head=FAILED_CI_HEAD)]}),
        ("gh_offline", {"reads": [None]}),
        ("gh_malformed_json", {"reads": ["not json"]}),
        ("gh_empty_payload", {"reads": [{}]}),
        ("missing_head", {"reads": [_failed_ci_pr_facts(head=None)]}),
        ("missing_state", {"reads": [_failed_ci_pr_facts(state=None, head=FAILED_CI_HEAD)]}),
        ("head_drift", {"reads": [_failed_ci_pr_facts(head="b" * 40)]}),
        ("empty_rollup", {"reads": [_failed_ci_pr_facts(status_check_rollup=[])]}),
        (
            "all_green_rollup",
            {
                "reads": [
                    _failed_ci_pr_facts(
                        status_check_rollup=[
                            {
                                "__typename": "CheckRun",
                                "name": "product",
                                "status": "COMPLETED",
                                "conclusion": "SUCCESS",
                            }
                        ]
                    )
                ]
            },
        ),
    ],
)
def test_ci_failure_recovery_declines_every_unconfirmable_reading(
    label: str, kwargs: dict
) -> None:
    task = _failed_ci_review_task()
    changed, _gh_calls, logged, _status = _run_ci_failure_recovery(task, **kwargs)

    assert changed is False, label
    assert task["status"] == "review", label
    assert dispatch_engine.REVIEW_CI_FAILURE_RECOVERY_HEAD_FIELD not in task, label
    assert logged == [], label


def test_ci_failure_repeated_tick_on_same_failed_ci_head_is_idempotent() -> None:
    """Repeated ticks on the same head recover exactly once."""
    task = _failed_ci_review_task(
        **{dispatch_engine.REVIEW_CI_FAILURE_RECOVERY_HEAD_FIELD: FAILED_CI_HEAD}
    )

    changed, gh_calls, logged, _status = _run_ci_failure_recovery(task)

    assert changed is False
    assert gh_calls == []
    assert logged == []
    assert task["status"] == "review"


def test_ci_failure_resubmitted_new_head_can_recover_again() -> None:
    """When the owner pushes a new head and resubmits, a new failure can recover."""
    new_head = "e1f2a3b4" * 5
    task = _failed_ci_review_task(
        **{
            dispatch_engine.REVIEW_CI_FAILURE_RECOVERY_HEAD_FIELD: FAILED_CI_HEAD,
            "review_submission": {
                "pr_number": 1282,
                "branch": f"task/{FAILED_CI_TASK_ID}",
                "base_branch": "dev",
                "remote_sha": new_head,
                "pr_url": f"https://github.com/{FAILED_CI_REPO}/pull/1282",
            },
        }
    )

    changed, gh_calls, logged, _status = _run_ci_failure_recovery(
        task, reads=[_failed_ci_pr_facts(head=new_head)]
    )

    assert changed is True
    assert task["status"] == "in_progress"
    assert task[dispatch_engine.REVIEW_CI_FAILURE_RECOVERY_HEAD_FIELD] == new_head
    assert len(logged) == 2


def test_canonical_ci_repair_transition_allows_failed_ci_review_and_keeps_guard() -> None:
    """The canonical transition accepts allow_failed_ci_review only for valid reviews."""
    cfg = _base_test_config()

    def _requeue(task, **kwargs):
        status = {"tasks": [task], "handoffs": []}
        logged: list[dict] = []
        with (
            mock.patch.object(supervisor, "commit_canonical_task_transition", return_value=True),
            mock.patch.object(
                supervisor, "write_activity_log", side_effect=lambda _c, e: logged.append(e)
            ),
        ):
            return supervisor.requeue_task_for_ci_repair(
                cfg, status, task, message="repair", **kwargs
            ), logged

    task = _failed_ci_review_task()
    changed, logged = _requeue(task, clear_approval=False, allow_failed_ci_review=True)
    assert changed is True
    assert task["status"] == "in_progress"
    assert logged[0]["entry"] == "review_ci_failure"
    assert logged[0]["category"] == "control_plane_recovery"


@pytest.mark.parametrize(
    ("label", "overrides"),
    [
        ("frozen_approved_head", {"approved_head": FAILED_CI_HEAD}),
        ("queued_merge_route", {"merge_route": {"head": FAILED_CI_HEAD, "route": "queued"}}),
        ("unsubmitted_review", {"review_submission": None}),
        ("human_gate", {"task_class": "human_gate"}),
        ("human_waiting_gate", {"waiting_for": "Human/Ops"}),
        ("human_owner", {"owner": "Human/Ops"}),
        ("non_dispatchable", {"non_dispatchable": True}),
        ("wrong_status", {"status": "in_progress"}),
    ],
)
def test_canonical_ci_repair_transition_failed_ci_review_entry_still_refuses_invalid_states(
    label: str, overrides: dict
) -> None:
    cfg = _base_test_config()
    task = _failed_ci_review_task(**overrides)
    original_status = task["status"]
    status = {"tasks": [task], "handoffs": []}

    with (
        mock.patch.object(supervisor, "commit_canonical_task_transition", return_value=True),
        mock.patch.object(supervisor, "write_activity_log"),
    ):
        changed = supervisor.requeue_task_for_ci_repair(
            cfg,
            status,
            task,
            message="repair",
            clear_approval=False,
            allow_failed_ci_review=True,
        )

    assert changed is False, label
    assert task["status"] == original_status, label


def test_ci_failure_dispatch_ready_tasks_recovers_failed_ci_review_without_reviewer_slot() -> None:
    """Review CI failure recovery runs during reconciliation without a reviewer slot."""
    import github_bus

    cfg = _base_test_config()
    task = _failed_ci_review_task()
    status = {
        "tasks": [task],
        "handoffs": [
            {"task_id": FAILED_CI_TASK_ID, "from": "Antigravity", "to": "Codex2", "status": "pending"}
        ],
    }
    state = {"workers": {}, "queue": {"events": {}}}
    queued_events: list[dict] = []

    def fake_run_gh(args, **_kwargs):
        return subprocess.CompletedProcess(
            args=["gh", *args], returncode=0, stdout=json.dumps(_failed_ci_pr_facts(head=FAILED_CI_HEAD)), stderr=""
        )

    with (
        mock.patch.object(github_bus, "run_gh", side_effect=fake_run_gh),
        mock.patch.object(
            supervisor.runtime_ai_status,
            "task_pr_ci_status",
            return_value=("OPEN", "failure"),
        ),
        mock.patch.object(supervisor, "load_status", return_value=status),
        mock.patch.object(supervisor, "load_event_queue", return_value=[]),
        mock.patch.object(supervisor, "commit_canonical_task_transition", return_value=True),
        mock.patch.object(supervisor, "write_activity_log"),
        mock.patch.object(supervisor, "agent_auto_dispatch_block_reason", return_value=None),
        mock.patch.object(
            dispatch_engine, "task_reality_reconcile_is_due", return_value=False
        ),
        mock.patch.object(
            supervisor,
            "queue_delivery_event",
            side_effect=lambda _c, evt: queued_events.append(evt) or True,
        ),
    ):
        changed = supervisor.dispatch_ready_tasks(cfg, state, agent_ids_override=["antigravity7"])

    assert changed is True
    assert queued_events == []
    assert task["status"] == "in_progress"
    assert task["owner"] == "Antigravity"
    assert task[dispatch_engine.REVIEW_CI_FAILURE_RECOVERY_HEAD_FIELD] == FAILED_CI_HEAD
    assert status["handoffs"][0]["status"] == "done"


def test_ci_failure_recovery_then_success_reaches_review_dispatch() -> None:
    """When a task is resubmitted and CI succeeds, reviewer is dispatch eligible."""
    cfg = _register_ci_failure_actors(_base_test_config())
    fixed_head = "c3d4e5f6" * 5
    task = _failed_ci_review_task(
        review_submission={
            "pr_number": 1282,
            "branch": f"task/{FAILED_CI_TASK_ID}",
            "base_branch": "dev",
            "remote_sha": fixed_head,
            **_source_evidence(fixed_head, "Antigravity"),
            "pr_url": f"https://github.com/{FAILED_CI_REPO}/pull/1282",
        }
    )

    with (
        mock.patch.object(
            supervisor.runtime_ai_status,
            "resolve_task_sha",
            return_value=fixed_head,
        ),
        mock.patch.object(
            supervisor.runtime_ai_status,
            "task_pr_ci_status",
            return_value=("OPEN", "success"),
        ),
    ):
        eligible = supervisor.is_task_review_dispatch_eligible(
            cfg,
            task,
            "Codex2",
            review_statuses={"review"},
            finalize_statuses={"review_approved"},
        )

    assert eligible is True


def test_ci_failure_real_cas_race_aborts_and_does_not_dispatch_detached_in_progress(tmp_path: Path) -> None:
    """When concurrent writer approves a review task, CAS mismatch aborts and prevents detached dispatch."""
    import github_bus

    cfg = _base_test_config()
    cfg["agents"]["antigravity"] = {
        "id": "antigravity",
        "display_name": "Antigravity",
        "provider": "antigravity",
        "slot_id": "slot-antigravity-main",
    }
    cfg["agents"]["codex2"] = {
        "id": "codex2",
        "display_name": "Codex2",
        "provider": "codex",
        "slot_id": "slot-codex2",
    }
    status_file = tmp_path / "ai-status.json"
    cfg["paths"] = {
        "status_file": str(status_file),
        "activity_log": str(tmp_path / "ai-activity-log.jsonl"),
        "task_archive_dir": str(tmp_path / "ai-task-archive"),
    }

    task_id = "ODP-DATA-PLANE-DELETE-PROPAGATION-001"
    initial_task = _failed_ci_review_task(id=task_id, status="review")
    initial_status = {
        "_status_write_revision": "rev-1",
        "tasks": [initial_task],
        "handoffs": [{"task_id": task_id, "from": "Antigravity", "to": "Codex2", "status": "pending"}],
    }
    status_file.write_text(json.dumps(initial_status), encoding="utf-8")

    # Concurrent writer updates review task with revision rev-2 to disk
    concurrent_disk_task = _failed_ci_review_task(
        id=task_id,
        status="review",
    )
    concurrent_disk_task["next"] = "Review in progress by Codex2"
    disk_status = {
        "_status_write_revision": "rev-2",
        "tasks": [concurrent_disk_task],
        "handoffs": [{"task_id": task_id, "from": "Antigravity", "to": "Codex2", "status": "pending"}],
    }

    state = {"workers": {}, "queue": {"events": {}}}
    queued_events: list[dict] = []

    def fake_run_gh(args, **_kwargs):
        # When GitHub probe runs, disk status has already been advanced by concurrent writer
        status_file.write_text(json.dumps(disk_status), encoding="utf-8")
        return subprocess.CompletedProcess(
            args=["gh", *args], returncode=0, stdout=json.dumps(_failed_ci_pr_facts(head=FAILED_CI_HEAD)), stderr=""
        )

    with (
        mock.patch.object(github_bus, "run_gh", side_effect=fake_run_gh),
        mock.patch.object(
            supervisor.runtime_ai_status,
            "task_pr_ci_status",
            return_value=("OPEN", "failure"),
        ),
        mock.patch.object(
            supervisor.runtime_ai_status,
            "resolve_task_sha",
            return_value=FAILED_CI_HEAD,
        ),
        mock.patch.object(supervisor, "sync_status_pipeline", return_value=True),
        mock.patch.object(supervisor, "load_event_queue", return_value=[]),
        mock.patch.object(supervisor, "agent_auto_dispatch_block_reason", return_value=None),
        mock.patch.object(
            dispatch_engine, "task_reality_reconcile_is_due", return_value=False
        ),
        mock.patch.object(
            supervisor,
            "queue_delivery_event",
            side_effect=lambda _c, evt: queued_events.append(evt) or True,
        ),
    ):
        supervisor.dispatch_ready_tasks(
            cfg,
            state,
            agent_ids_override=["antigravity"],
        )

    # CAS mismatch should reject requeue_task_for_ci_repair, status reloads to disk_status (review),
    # and no owned_in_progress_dispatch is emitted!
    assert queued_events == []
    final_disk = json.loads(status_file.read_text(encoding="utf-8"))
    assert final_disk["tasks"][0]["status"] == "review"
    assert final_disk["_status_write_revision"] == "rev-2"


def test_ci_failure_full_lifecycle_dispatcher_to_resubmission_to_review(tmp_path: Path) -> None:
    """Full lifecycle: CI failure -> recovery to in_progress -> owner dispatch -> resubmission -> review dispatch."""
    import github_bus

    cfg = _register_ci_failure_actors(_base_test_config())
    cfg["agents"]["antigravity"] = {
        "id": "antigravity",
        "display_name": "Antigravity",
        "provider": "antigravity",
        "slot_id": "slot-antigravity-main",
    }
    cfg["agents"]["codex2"] = {
        "id": "codex2",
        "display_name": "Codex2",
        "provider": "codex",
        "slot_id": "slot-codex2",
    }
    status_file = tmp_path / "ai-status.json"
    cfg["paths"] = {
        "status_file": str(status_file),
        "activity_log": str(tmp_path / "ai-activity-log.jsonl"),
        "task_archive_dir": str(tmp_path / "ai-task-archive"),
    }

    task_id = "ODP-DATA-PLANE-DELETE-PROPAGATION-001"
    initial_task = _failed_ci_review_task(id=task_id, status="review", owner="Antigravity", reviewer="Codex2")
    initial_status = {
        "_status_write_revision": "rev-1",
        "tasks": [initial_task],
        "handoffs": [{"task_id": task_id, "from": "Antigravity", "to": "Codex2", "status": "pending"}],
    }
    status_file.write_text(json.dumps(initial_status), encoding="utf-8")

    state = {"workers": {}, "queue": {"events": {}}}
    queued_events: list[dict] = []

    def fake_run_gh(args, **_kwargs):
        return subprocess.CompletedProcess(
            args=["gh", *args], returncode=0, stdout=json.dumps(_failed_ci_pr_facts(head=FAILED_CI_HEAD)), stderr=""
        )

    # Step 1: Tick 1 - reconciliation recovers task from review to in_progress
    with (
        mock.patch.object(github_bus, "run_gh", side_effect=fake_run_gh),
        mock.patch.object(
            supervisor.runtime_ai_status,
            "task_pr_ci_status",
            return_value=("OPEN", "failure"),
        ),
        mock.patch.object(supervisor, "sync_status_pipeline", return_value=True),
        mock.patch.object(supervisor, "load_event_queue", return_value=[]),
        mock.patch.object(supervisor, "agent_auto_dispatch_block_reason", return_value=None),
        mock.patch.object(
            dispatch_engine, "task_reality_reconcile_is_due", return_value=False
        ),
        mock.patch.object(
            supervisor,
            "queue_delivery_event",
            side_effect=lambda _c, evt: queued_events.append(evt) or True,
        ),
    ):
        changed = supervisor.dispatch_ready_tasks(cfg, state, agent_ids_override=["codex2"])

    assert changed is True
    disk1 = json.loads(status_file.read_text(encoding="utf-8"))
    assert disk1["tasks"][0]["status"] == "in_progress"
    assert disk1["tasks"][0]["last_reopened_reason"] == "control_plane_recovery"
    assert disk1["handoffs"][0]["status"] == "done"

    # Step 2: Tick 2 - owner Antigravity is dispatched to repair CI
    queued_events.clear()
    with (
        mock.patch.object(supervisor, "sync_status_pipeline", return_value=True),
        mock.patch.object(supervisor, "load_event_queue", return_value=[]),
        mock.patch.object(supervisor, "agent_auto_dispatch_block_reason", return_value=None),
        mock.patch.object(
            dispatch_engine, "task_reality_reconcile_is_due", return_value=False
        ),
        mock.patch.object(
            supervisor,
            "queue_delivery_event",
            side_effect=lambda _c, evt: queued_events.append(evt) or True,
        ),
    ):
        changed2 = supervisor.dispatch_ready_tasks(cfg, state, agent_ids_override=["antigravity"])

    assert changed2 is True
    assert len(queued_events) == 1
    assert queued_events[0]["reason"] == "owned_in_progress_dispatch"
    assert queued_events[0]["target_agent"] == "Antigravity"

    # Step 3: Owner repairs code and resubmits review at new SHA
    fixed_head = "f00d1234" * 5
    disk1["tasks"][0]["status"] = "review"
    disk1["tasks"][0]["review_submission"] = {
        "pr_number": 1282,
        "branch": f"task/{task_id}",
        "base_branch": "dev",
        "remote_sha": fixed_head,
        **_source_evidence(fixed_head, "Antigravity"),
        "pr_url": f"https://github.com/{FAILED_CI_REPO}/pull/1282",
    }
    disk1["_status_write_revision"] = "rev-3"
    status_file.write_text(json.dumps(disk1), encoding="utf-8")

    # Step 4: CI passes for new head -> reviewer Codex2 is dispatched
    queued_events.clear()
    with (
        mock.patch.object(
            supervisor.runtime_ai_status,
            "resolve_task_sha",
            return_value=fixed_head,
        ),
        mock.patch.object(
            supervisor.runtime_ai_status,
            "task_pr_ci_status",
            return_value=("OPEN", "success"),
        ),
        mock.patch.object(supervisor, "sync_status_pipeline", return_value=True),
        mock.patch.object(supervisor, "load_event_queue", return_value=[]),
        mock.patch.object(supervisor, "agent_auto_dispatch_block_reason", return_value=None),
        mock.patch.object(
            dispatch_engine, "task_reality_reconcile_is_due", return_value=False
        ),
        mock.patch.object(
            supervisor,
            "queue_delivery_event",
            side_effect=lambda _c, evt: queued_events.append(evt) or True,
        ),
    ):
        changed3 = supervisor.dispatch_ready_tasks(cfg, state, agent_ids_override=["codex2"])

    assert changed3 is True
    assert len(queued_events) == 1
    assert queued_events[0]["reason"] == "review_ready_dispatch"
    assert queued_events[0]["target_agent"] == "Codex2"


def test_ci_failure_lane_adds_no_canonical_read_on_a_quiet_tick() -> None:
    """The CI-failure lane must cost no extra canonical read when it recovers nothing.

    Every reconciliation lane in `dispatch_ready_tasks` reloads only when its own
    step reports a change. The CI-failure lane briefly re-synced unconditionally,
    so every tick paid one extra `load_status` (2 reads on this shape instead of
    1). That surfaced as `StopIteration` in the callers that drive the dispatcher
    with a bounded `side_effect` sequence -- `ProcessQueueDispatchGuardTests` in
    test_supervisor.py supplies exactly two snapshots, which is the same
    invariant pinned numerically here.
    """
    cfg = _base_test_config()
    # Nothing is in `review`, so the CI lane inspects nothing and recovers
    # nothing; a quiet tick must not reload on its behalf.
    status = {
        "tasks": [
            {
                "id": "QUIET-001",
                "status": "in_progress",
                "owner": "Antigravity7",
                "reviewer": "Codex",
                "priority": "P2",
                "depends_on": [],
            }
        ],
        "handoffs": [],
    }
    state = {"workers": {}, "queue": {"events": {}}}

    with (
        mock.patch.object(
            supervisor, "load_status", return_value=status
        ) as load_status_mock,
        mock.patch.object(supervisor, "load_event_queue", return_value=[]),
        mock.patch.object(supervisor, "write_activity_log"),
        mock.patch.object(supervisor, "agent_auto_dispatch_block_reason", return_value=None),
        mock.patch.object(
            dispatch_engine, "task_reality_reconcile_is_due", return_value=False
        ),
        mock.patch.object(supervisor, "queue_delivery_event", return_value=True),
    ):
        supervisor.dispatch_ready_tasks(cfg, state, agent_ids_override=["antigravity7"])

    assert load_status_mock.call_count == 1


def test_ci_failure_rejected_cas_rebuilds_indices_from_the_resynced_snapshot() -> None:
    """After a rejected CAS the dispatcher must select from the re-synced snapshot.

    `recover_failed_ci_review_prs` re-syncs `status` in place and still returns
    False when the canonical commit is rejected. The caller therefore has to
    rebuild `tasks`/`task_map` from that refreshed snapshot; otherwise candidate
    selection keeps scoring the detached pre-CAS objects. Here the refreshed
    snapshot carries a task the stale list never held, so dispatching it is
    possible only if the indices were genuinely rebuilt.
    """
    import github_bus

    cfg = _base_test_config()
    stale_task = _failed_ci_review_task()
    # What a concurrent writer leaves on disk once the CAS loses: the review is
    # gone and an unrelated task is ready for this agent.
    resynced = {
        "tasks": [
            {
                "id": "RESYNCED-001",
                "status": "todo",
                "owner": "Antigravity7",
                "reviewer": "Codex",
                "priority": "P2",
                "depends_on": [],
            }
        ],
        "handoffs": [],
    }
    disk = {
        "current": {
            "tasks": [stale_task],
            "handoffs": [
                {
                    "task_id": FAILED_CI_TASK_ID,
                    "from": "Antigravity",
                    "to": "Codex2",
                    "status": "pending",
                }
            ],
        }
    }
    state = {"workers": {}, "queue": {"events": {}}}
    queued_events: list[dict] = []

    def fake_run_gh(args, **_kwargs):
        return subprocess.CompletedProcess(
            args=["gh", *args], returncode=0, stdout=json.dumps(_failed_ci_pr_facts(head=FAILED_CI_HEAD)), stderr=""
        )

    def reject_and_advance_disk(*_args, **_kwargs):
        """Lose the CAS, exactly as a concurrent canonical writer would."""
        disk["current"] = resynced
        return False

    with (
        mock.patch.object(github_bus, "run_gh", side_effect=fake_run_gh),
        mock.patch.object(
            supervisor.runtime_ai_status,
            "task_pr_ci_status",
            return_value=("OPEN", "failure"),
        ),
        mock.patch.object(
            supervisor, "load_status", side_effect=lambda *_a, **_k: disk["current"]
        ),
        mock.patch.object(supervisor, "load_event_queue", return_value=[]),
        mock.patch.object(
            supervisor,
            "commit_canonical_task_transition",
            side_effect=reject_and_advance_disk,
        ),
        mock.patch.object(supervisor, "write_activity_log"),
        mock.patch.object(supervisor, "agent_auto_dispatch_block_reason", return_value=None),
        mock.patch.object(
            dispatch_engine, "task_reality_reconcile_is_due", return_value=False
        ),
        mock.patch.object(
            supervisor,
            "queue_delivery_event",
            side_effect=lambda _c, evt: queued_events.append(evt) or True,
        ),
    ):
        supervisor.dispatch_ready_tasks(cfg, state, agent_ids_override=["antigravity7"])

    # The rejected transition leaves the in-memory object detached and already
    # mutated -- precisely the hazard the index rebuild exists to contain.
    assert stale_task["status"] == "in_progress"
    # It must never reach dispatch on the strength of that uncommitted mutation...
    assert all(evt.get("task_id") != FAILED_CI_TASK_ID for evt in queued_events)
    # ...and selection must have run against the re-synced snapshot instead.
    assert [evt["task_id"] for evt in queued_events] == ["RESYNCED-001"]


# --- Preemption readiness ----------------------------------------------------
#
# `higher_priority_ready_task_exists` decides whether a running worker is killed
# so a better-ranked candidate can have its slot. Between 2026-09-06 11:01Z and
# 2026-09-07 04:03Z it killed one Codex2 review worker 286 consecutive times:
# its review fast path scored any review-status task naming the agent as
# reviewer as priority 0 on status and role alone, and the three P0 reviews that
# outranked it -- ODP-ROLE-PROVIDER-CODEX-LIVE-ROLLOUT-001 (`non_dispatchable`),
# ODP-DEV-CANDIDATE-GATE-RECONCILIATION-002 and ODP-CODEX-ULTRA-DRIFT-REPAIR-001
# (both CI failure) -- could never be dispatched into the slot they emptied.
# These cover the shrunk incident, and the preemptions that must still happen.

PREEMPT_REVIEW_HEAD = "a1b2c3d4" * 5
PREEMPT_OTHER_HEAD = "f9e8d7c6" * 5


def _preemption_config(slot_count: int = 1) -> dict:
    """Codex2 with `slot_count` worker slots, reviewing an independent pool."""
    cfg = _base_test_config()
    cfg["schema"] = {
        "tasks_path": "tasks",
        "task_id_field": "id",
        "assignee_field": "owner",
        "reviewer_field": "reviewer",
    }
    slots = [f"codex2_slot_{index}" for index in range(1, slot_count + 1)]
    cfg["agents"]["codex2"] = {
        "id": "codex2",
        "display_name": "Codex2",
        "provider": "codex",
        "account_pool": "codex2",
        "worker_slots": slots,
    }
    for slot in slots:
        cfg["agents"][slot] = {
            "id": slot,
            "display_name": "Codex2",
            "provider": "codex",
            "account_pool": "codex2",
            "dispatch_slot_for": "codex2",
        }
    return cfg


def _codex2_review_worker() -> dict:
    now_iso = supervisor.utc_now()
    return {
        "run_id": "run-codex2-review",
        "task_id": "P1-REVIEW-001",
        "provider": "codex",
        "agent_id": "codex2_slot_1",
        "logical_agent_id": "codex2",
        "status": "running",
        "queue_event_id": "evt-codex2-review",
        "pid": 4242,
        "last_event_at": now_iso,
        "last_heartbeat_at": now_iso,
        "request_snapshot": {"reason": REASON_REVIEW_READY},
    }


def _codex2_state(worker: dict) -> dict:
    return {
        "queue": {
            "events": {
                worker["queue_event_id"]: {
                    "status": "started",
                    "run_id": worker["run_id"],
                }
            }
        },
        "workers": {worker["run_id"]: worker},
    }


def _review_task(task_id: str, priority: str, *, head: str = PREEMPT_REVIEW_HEAD, **extra) -> dict:
    task = {
        "id": task_id,
        "status": "review",
        "owner": "Claude",
        "reviewer": "Codex2",
        "priority": priority,
        "depends_on": [],
        "review_submission": {"pr_number": 4100, "remote_sha": head, **_source_evidence(head, "Claude")},
    }
    task.update(extra)
    return task


def _readiness_probe(
    ci_by_task: dict[str, tuple[str, str]],
    sha_by_task: dict[str, str],
) -> tuple[mock.Mock, mock.Mock]:
    """Stand-ins for the two exact-head readers, recording who was asked."""

    def fake_sha(task_id, *_args, **_kwargs):
        return sha_by_task.get(str(task_id))

    def fake_ci(task_id, *_args, **_kwargs):
        return ci_by_task.get(str(task_id), ("OPEN", "unknown"))

    return mock.Mock(side_effect=fake_sha), mock.Mock(side_effect=fake_ci)


def _confirmed_worktree_takeover():
    """For readiness cases with no repository: the worktree half says yes."""
    return mock.patch.object(worker_workspace, "worker_workspace_lease_refusal", return_value=None)


def test_dispatch_priority_reason_round_trips_every_lane() -> None:
    for reason in (
        REASON_REVIEW_READY,
        REASON_OWNED_FINALIZE,
        REASON_OWNED_IN_PROGRESS,
        REASON_OWNED_READY,
        REASON_HELPER_CLAIM,
    ):
        assert dispatch_priority_reason(dispatch_reason_priority(reason)) == reason
    assert dispatch_priority_reason(None) is None
    assert dispatch_priority_reason(99) is None
    # True == 1 in Python, and a boolean reaching here is a caller bug, not the
    # finalize lane.
    assert dispatch_priority_reason(True) is None


def test_undispatchable_p0_reviews_do_not_preempt_a_running_p1_review() -> None:
    """The 286-loop, shrunk: no P0 candidate here can take the slot it frees."""
    cfg = _preemption_config()
    worker = _codex2_review_worker()
    state = _codex2_state(worker)

    task_map = {
        "P1-REVIEW-001": _review_task("P1-REVIEW-001", "P1"),
        # ODP-ROLE-PROVIDER-CODEX-LIVE-ROLLOUT-001: parked for a human decision.
        "P0-NON-DISPATCHABLE": _review_task(
            "P0-NON-DISPATCHABLE", "P0", non_dispatchable=True
        ),
        # ODP-DEV-CANDIDATE-GATE-RECONCILIATION-002 / ODP-CODEX-ULTRA-DRIFT-REPAIR-001.
        "P0-CI-FAILED": _review_task("P0-CI-FAILED", "P0"),
        "P0-CI-PENDING": _review_task("P0-CI-PENDING", "P0"),
        # `gh` could not answer: no evidence is not evidence of readiness.
        "P0-CI-UNKNOWN": _review_task("P0-CI-UNKNOWN", "P0"),
        # Reviewed head no longer on origin: the submission is stale.
        "P0-HEAD-DRIFTED": _review_task("P0-HEAD-DRIFTED", "P0"),
        # Already approved, so the reviewer lane is finished with it.
        "P0-ALREADY-APPROVED": _review_task(
            "P0-ALREADY-APPROVED", "P0", approved_head=PREEMPT_REVIEW_HEAD
        ),
    }
    ci_by_task = {
        "P0-CI-FAILED": ("OPEN", "failure"),
        "P0-CI-PENDING": ("OPEN", "pending"),
        "P0-CI-UNKNOWN": ("OPEN", "unknown"),
        "P0-HEAD-DRIFTED": ("OPEN", "success"),
        "P0-NON-DISPATCHABLE": ("OPEN", "success"),
        "P0-ALREADY-APPROVED": ("OPEN", "success"),
    }
    sha_by_task = dict.fromkeys(task_map, PREEMPT_REVIEW_HEAD)
    sha_by_task["P0-HEAD-DRIFTED"] = PREEMPT_OTHER_HEAD
    resolve_sha, pr_ci_status = _readiness_probe(ci_by_task, sha_by_task)

    with (
        mock.patch.object(supervisor, "load_event_queue", return_value=[]),
        mock.patch.object(supervisor.runtime_ai_status, "resolve_task_sha", resolve_sha),
        mock.patch.object(supervisor.runtime_ai_status, "task_pr_ci_status", pr_ci_status),
    ):
        assert (
            supervisor.higher_priority_ready_task_exists(cfg, worker, task_map, state)
            is False
        )

    # A task the control plane never hands to a worker is refused before any
    # exact-head read: probing it would be a call with no reachable outcome.
    probed = {call.args[0] for call in resolve_sha.call_args_list}
    assert "P0-NON-DISPATCHABLE" not in probed
    assert "P1-REVIEW-001" not in probed


def test_dispatchable_p0_review_still_preempts_when_no_slot_is_free() -> None:
    cfg = _preemption_config()
    worker = _codex2_review_worker()
    state = _codex2_state(worker)

    task_map = {
        "P1-REVIEW-001": _review_task("P1-REVIEW-001", "P1"),
        "P0-READY": _review_task("P0-READY", "P0"),
    }
    resolve_sha, pr_ci_status = _readiness_probe(
        {"P0-READY": ("OPEN", "success")},
        dict.fromkeys(task_map, PREEMPT_REVIEW_HEAD),
    )

    with (
        mock.patch.object(supervisor, "load_event_queue", return_value=[]),
        mock.patch.object(supervisor.runtime_ai_status, "resolve_task_sha", resolve_sha),
        mock.patch.object(supervisor.runtime_ai_status, "task_pr_ci_status", pr_ci_status),
    ):
        # No worktree root is configured here, so the takeover cannot be confirmed.
        assert (
            supervisor.higher_priority_ready_task_exists(cfg, worker, task_map, state)
            is False
        )
        with _confirmed_worktree_takeover():
            assert (
                supervisor.higher_priority_ready_task_exists(cfg, worker, task_map, state)
                is True
            )


def test_a_free_slot_is_used_before_a_running_worker_is_killed() -> None:
    """Capacity comes first: the same ready P0 goes to the idle slot."""
    cfg = _preemption_config(slot_count=2)
    worker = _codex2_review_worker()
    state = _codex2_state(worker)

    task_map = {
        "P1-REVIEW-001": _review_task("P1-REVIEW-001", "P1"),
        "P0-READY": _review_task("P0-READY", "P0"),
    }
    resolve_sha, pr_ci_status = _readiness_probe(
        {"P0-READY": ("OPEN", "success")},
        dict.fromkeys(task_map, PREEMPT_REVIEW_HEAD),
    )

    with (
        mock.patch.object(supervisor, "load_event_queue", return_value=[]),
        mock.patch.object(supervisor.runtime_ai_status, "resolve_task_sha", resolve_sha),
        mock.patch.object(supervisor.runtime_ai_status, "task_pr_ci_status", pr_ci_status),
    ):
        assert (
            supervisor.higher_priority_ready_task_exists(cfg, worker, task_map, state)
            is False
        )


def test_role_policy_that_excludes_the_reviewer_lane_is_not_a_preemption_reason() -> None:
    """A P0 review this agent may not hold cannot be why its worker dies."""
    cfg = _preemption_config()
    cfg["ready_dispatcher"]["role_provider_policy"] = {
        "enabled": True,
        "rules": [{"roles": ["reviewer"], "providers": ["claude"]}],
    }
    worker = _codex2_review_worker()
    state = _codex2_state(worker)

    task_map = {
        "P1-REVIEW-001": _review_task("P1-REVIEW-001", "P1"),
        "P0-READY": _review_task("P0-READY", "P0"),
    }
    resolve_sha, pr_ci_status = _readiness_probe(
        {"P0-READY": ("OPEN", "success")},
        dict.fromkeys(task_map, PREEMPT_REVIEW_HEAD),
    )

    with (
        mock.patch.object(supervisor, "load_event_queue", return_value=[]),
        mock.patch.object(supervisor.runtime_ai_status, "resolve_task_sha", resolve_sha),
        mock.patch.object(supervisor.runtime_ai_status, "task_pr_ci_status", pr_ci_status),
    ):
        assert (
            supervisor.higher_priority_ready_task_exists(cfg, worker, task_map, state)
            is False
        )


def test_review_wakes_after_prerequisite_and_requires_successful_ci() -> None:
    config = _preemption_config()
    work = _review_task("P0-READY", "P0")
    work["depends_on"] = ["T-UPSTREAM"]
    upstream = {"id": "T-UPSTREAM", "status": "blocked", "depends_on": []}
    tasks = {row["id"]: row for row in (work, upstream)}
    event = {"task_id": work["id"], "target_display_name": "Codex2", "reason": "review_ready_dispatch"}
    with (
        mock.patch.object(supervisor, "resolve_task_progress_head", return_value=PREEMPT_REVIEW_HEAD),
        mock.patch.object(supervisor.runtime_ai_status, "resolve_task_sha", return_value=PREEMPT_REVIEW_HEAD),
        mock.patch.object(supervisor.runtime_ai_status, "task_pr_ci_status", return_value=("OPEN", "success")) as ci,
    ):
        assert supervisor.dispatch_priority_for_task(config, work, "Codex2", task_map=tasks) is None
        assert supervisor.current_dispatch_event_key(config, event, tasks) is None
        upstream["status"] = "done"
        ci.return_value = ("OPEN", "failure")
        assert supervisor.current_dispatch_event_key(config, event, tasks) is None
        ci.return_value = ("OPEN", "success")
        assert supervisor.dispatch_priority_for_task(config, work, "Codex2", task_map=tasks) == 0
        assert supervisor.current_dispatch_event_key(config, event, tasks)
        upstream["status"] = "blocked"
        assert supervisor.current_dispatch_event_key(config, event, tasks) is None


def test_p0_owned_work_preempts_only_once_its_dependencies_are_done() -> None:
    """Blocked and dependency-incomplete P0 work is not executable work."""
    cfg = _preemption_config()
    now_iso = supervisor.utc_now()
    worker = {
        "run_id": "run-codex2-owned",
        "task_id": "P1-OWNED-001",
        "provider": "codex",
        "agent_id": "codex2_slot_1",
        "logical_agent_id": "codex2",
        "status": "running",
        "queue_event_id": "evt-codex2-owned",
        "pid": 4243,
        "last_event_at": now_iso,
        "last_heartbeat_at": now_iso,
        "request_snapshot": {"reason": REASON_OWNED_IN_PROGRESS},
    }
    state = _codex2_state(worker)

    current = {
        "id": "P1-OWNED-001",
        "status": "in_progress",
        "owner": "Codex2",
        "reviewer": "Claude",
        "priority": "P1",
        "depends_on": [],
    }
    blocker = {
        "id": "P0-BLOCKER",
        "status": "in_progress",
        "owner": "Claude",
        "reviewer": "Codex2",
        "priority": "P0",
        "depends_on": [],
    }
    waiting = {
        "id": "P0-WAITING",
        "status": "todo",
        "owner": "Codex2",
        "reviewer": "Claude",
        "priority": "P0",
        "depends_on": ["P0-BLOCKER"],
    }
    task_map = {t["id"]: t for t in (current, blocker, waiting)}

    with mock.patch.object(supervisor, "load_event_queue", return_value=[]), _confirmed_worktree_takeover():
        assert (
            supervisor.higher_priority_ready_task_exists(cfg, worker, task_map, state)
            is False
        )

        # Positive control: the same P0 becomes a preemption reason the moment
        # its dependency is done and it can actually be started.
        blocker["status"] = "done"
        assert (
            supervisor.higher_priority_ready_task_exists(cfg, worker, task_map, state)
            is True
        )


# --- Diagnostic CAS resilience & review dispatch starvation tests ------------

def test_diagnostic_cas_two_pending_two_green_revision_changing_dispatch(tmp_path: Path) -> None:
    """When 2 pending CI tasks precede 2 green CI tasks, real revision-changing
    syncs during advisory writes must reload snapshot and dispatch both green tasks.
    """
    cfg = _base_test_config()
    cfg["paths"] = {
        "status_file": str(tmp_path / "ai-status.json"),
        "activity_log": str(tmp_path / "activity.jsonl"),
        "event_queue": str(tmp_path / "events.jsonl"),
    }
    status_file = Path(cfg["paths"]["status_file"])

    pending_task_1 = {
        "id": "PENDING-001",
        "status": "review",
        "owner": "Claude",
        "reviewer": "Antigravity7",
        "repository": "alfloop-dev/odayplus",
        "priority": "P1",
        "depends_on": [],
        "review_submission": {
            "pr_number": 101,
            "branch": "task/PENDING-001",
            "base_branch": "dev",
            "remote_sha": "aaaa1111" * 5,
            **_source_evidence("aaaa1111" * 5, "Claude"),
            "pr_url": "https://github.com/alfloop-dev/odayplus/pull/101",
        },
    }
    pending_task_2 = {
        "id": "PENDING-002",
        "status": "review",
        "owner": "Claude",
        "reviewer": "Antigravity7",
        "repository": "alfloop-dev/odayplus",
        "priority": "P1",
        "depends_on": [],
        "review_submission": {
            "pr_number": 102,
            "branch": "task/PENDING-002",
            "base_branch": "dev",
            "remote_sha": "aaaa2222" * 5,
            **_source_evidence("aaaa2222" * 5, "Claude"),
            "pr_url": "https://github.com/alfloop-dev/odayplus/pull/102",
        },
    }
    green_task_1 = {
        "id": "GREEN-001",
        "status": "review",
        "owner": "Claude",
        "reviewer": "Antigravity7",
        "repository": "alfloop-dev/odayplus",
        "priority": "P1",
        "depends_on": [],
        "review_submission": {
            "pr_number": 201,
            "branch": "task/GREEN-001",
            "base_branch": "dev",
            "remote_sha": "bbbb1111" * 5,
            **_source_evidence("bbbb1111" * 5, "Claude"),
            "pr_url": "https://github.com/alfloop-dev/odayplus/pull/201",
        },
    }
    green_task_2 = {
        "id": "GREEN-002",
        "status": "review",
        "owner": "Claude",
        "reviewer": "Antigravity7",
        "repository": "alfloop-dev/odayplus",
        "priority": "P1",
        "depends_on": [],
        "review_submission": {
            "pr_number": 202,
            "branch": "task/GREEN-002",
            "base_branch": "dev",
            "remote_sha": "bbbb2222" * 5,
            **_source_evidence("bbbb2222" * 5, "Claude"),
            "pr_url": "https://github.com/alfloop-dev/odayplus/pull/202",
        },
    }

    initial_revision = uuid.uuid4().hex
    status_file.write_text(
        json.dumps({
            "_status_write_revision": initial_revision,
            "tasks": [pending_task_1, pending_task_2, green_task_1, green_task_2],
            "handoffs": [],
        }),
        encoding="utf-8",
    )

    state = {"workers": {}, "queue": {"events": {}}}
    queued_events: list[dict] = []
    sync_revisions: list[str] = []

    def fake_sync_pipeline(config: dict) -> bool:
        disk_data = json.loads(status_file.read_text(encoding="utf-8"))
        new_rev = uuid.uuid4().hex
        disk_data["_status_write_revision"] = new_rev
        disk_data["synced"] = True
        status_file.write_text(json.dumps(disk_data), encoding="utf-8")
        sync_revisions.append(new_rev)
        return True

    def fake_resolve_task_sha(task_id: str, **_kwargs) -> str:
        if task_id == "PENDING-001":
            return "aaaa1111" * 5
        if task_id == "PENDING-002":
            return "aaaa2222" * 5
        if task_id == "GREEN-001":
            return "bbbb1111" * 5
        if task_id == "GREEN-002":
            return "bbbb2222" * 5
        return ""

    def fake_pr_ci_status(task_id: str, **_kwargs) -> tuple[str, str]:
        if task_id in {"PENDING-001", "PENDING-002"}:
            return "OPEN", "pending"
        if task_id in {"GREEN-001", "GREEN-002"}:
            return "OPEN", "success"
        return "OPEN", "unknown"

    with (
        mock.patch.object(supervisor, "sync_status_pipeline", side_effect=fake_sync_pipeline),
        mock.patch.object(supervisor.runtime_ai_status, "resolve_task_sha", side_effect=fake_resolve_task_sha),
        mock.patch.object(supervisor.runtime_ai_status, "task_pr_ci_status", side_effect=fake_pr_ci_status),
        mock.patch.object(supervisor, "load_event_queue", return_value=[]),
        mock.patch.object(supervisor, "agent_auto_dispatch_block_reason", return_value=None),
        mock.patch.object(supervisor, "agent_dispatch_capacity", return_value=10),
        mock.patch.object(dispatch_engine, "task_reality_reconcile_is_due", return_value=False),
        mock.patch.object(
            supervisor,
            "queue_delivery_event",
            side_effect=lambda _c, evt: queued_events.append(evt) or True,
        ),
    ):
        changed = supervisor.dispatch_ready_tasks(
            cfg,
            state,
            agent_ids_override=["antigravity7"],
            max_dispatches_override=10,
        )

    assert changed is True
    assert len(sync_revisions) >= 2
    dispatched_ids = [evt.get("task_id") for evt in queued_events]
    assert "GREEN-001" in dispatched_ids
    assert "GREEN-002" in dispatched_ids
    assert "PENDING-001" not in dispatched_ids
    assert "PENDING-002" not in dispatched_ids
    assert len(dispatched_ids) == 2


def test_diagnostic_cas_canonical_sync_advancing_disk_revision_reloads_status_for_subsequent_writes(tmp_path: Path) -> None:
    """After a transition commit and canonical sync, in-memory status must reload the new disk revision.

    If commit_canonical_task_transition does not reload status from disk after
    sync_status_pipeline, the in-memory status retains the pre-sync revision, causing
    subsequent writes in the same tick to fail with stale_status_write_rejected.
    """
    status_file = tmp_path / "ai-status.json"
    activity_file = tmp_path / "ai-activity.jsonl"
    cfg = {
        "paths": {
            "status_file": str(status_file),
            "activity_log": str(activity_file),
        }
    }

    initial_revision = uuid.uuid4().hex
    task_1 = {"id": "TASK-1", "status": "todo", "priority": "P2"}
    task_2 = {"id": "TASK-2", "status": "todo", "priority": "P2"}
    status = {
        "_status_write_revision": initial_revision,
        "tasks": [task_1, task_2],
    }
    status_file.write_text(json.dumps(status), encoding="utf-8")

    sync_revision = uuid.uuid4().hex

    def fake_sync_pipeline(config: dict) -> bool:
        disk_data = json.loads(status_file.read_text(encoding="utf-8"))
        disk_data["_status_write_revision"] = sync_revision
        disk_data["synced"] = True
        status_file.write_text(json.dumps(disk_data), encoding="utf-8")
        return True

    with mock.patch("status_transition.sync_status_pipeline", side_effect=fake_sync_pipeline):
        # 1. First commit: transitions TASK-1 to in_progress
        task_1["status"] = "in_progress"
        committed_1 = status_transition.commit_canonical_task_transition(cfg, status)
        assert committed_1 is True
        assert status.get("_status_write_revision") == sync_revision
        assert status.get("synced") is True

        # 2. Second commit in the same process tick: transitions TASK-2 to in_progress
        status["tasks"][1]["status"] = "in_progress"
        committed_2 = status_transition.commit_canonical_task_transition(cfg, status)
        assert committed_2 is True
        on_disk = json.loads(status_file.read_text(encoding="utf-8"))
        assert on_disk["tasks"][0]["status"] == "in_progress"
        assert on_disk["tasks"][1]["status"] == "in_progress"


def test_diagnostic_cas_external_writer_race_preserves_data_and_dispatches_ready_tasks(tmp_path: Path) -> None:
    """When an advisory write experiences a CAS race against an external writer,
    the dispatcher resyncs from disk, preserves external updates, and dispatches newly ready tasks."""
    status_file = tmp_path / "ai-status.json"
    activity_file = tmp_path / "ai-activity.jsonl"
    event_queue = tmp_path / "events.jsonl"
    cfg = _base_test_config()
    cfg["paths"]["status_file"] = str(status_file)
    cfg["paths"]["activity_log"] = str(activity_file)
    cfg["paths"]["event_queue"] = str(event_queue)

    initial_revision = uuid.uuid4().hex
    pending_task = {
        "id": "PENDING-RACE-001",
        "status": "review",
        "owner": "Claude",
        "reviewer": "Antigravity7",
        "repository": "alfloop-dev/odayplus",
        "priority": "P1",
        "depends_on": [],
        "review_submission": {
            "pr_number": 301,
            "branch": "task/PENDING-RACE-001",
            "base_branch": "dev",
            "remote_sha": "cccc1111" * 5,
            **_source_evidence("cccc1111" * 5, "Claude"),
            "pr_url": "https://github.com/alfloop-dev/odayplus/pull/301",
        },
    }

    # Disk starts with only pending_task
    status_file.write_text(
        json.dumps({
            "_status_write_revision": initial_revision,
            "tasks": [pending_task],
            "handoffs": [],
        }),
        encoding="utf-8",
    )

    state = {"workers": {}, "queue": {"events": {}}}
    queued_events: list[dict] = []
    raced = False
    real_write = supervisor.write_status_snapshot_if_current

    def racing_write_snapshot(config, status_snapshot):
        nonlocal raced
        if not raced:
            raced = True
            # External writer races in and adds CONCURRENT-READY-001 with external_marker
            disk = json.loads(status_file.read_text(encoding="utf-8"))
            disk["_status_write_revision"] = uuid.uuid4().hex
            disk["external_marker"] = "preserve-external-data"
            disk["tasks"].append({
                "id": "CONCURRENT-READY-001",
                "status": "review",
                "owner": "Claude",
                "reviewer": "Antigravity7",
                "repository": "alfloop-dev/odayplus",
                "priority": "P0",
                "depends_on": [],
                "review_submission": {
                    "pr_number": 302,
                    "branch": "task/CONCURRENT-READY-001",
                    "base_branch": "dev",
                    "remote_sha": "dddd2222" * 5,
                    **_source_evidence("dddd2222" * 5, "Claude"),
                    "pr_url": "https://github.com/alfloop-dev/odayplus/pull/302",
                },
            })
            status_file.write_text(json.dumps(disk), encoding="utf-8")
        return real_write(config, status_snapshot)

    def fake_resolve_task_sha(task_id: str, **_kwargs) -> str:
        if task_id == "PENDING-RACE-001":
            return "cccc1111" * 5
        if task_id == "CONCURRENT-READY-001":
            return "dddd2222" * 5
        return ""

    def fake_pr_ci_status(task_id: str, **_kwargs) -> tuple[str, str]:
        if task_id == "PENDING-RACE-001":
            return "OPEN", "pending"
        if task_id == "CONCURRENT-READY-001":
            return "OPEN", "success"
        return "OPEN", "unknown"

    with (
        mock.patch.object(supervisor, "write_status_snapshot_if_current", side_effect=racing_write_snapshot),
        mock.patch.object(supervisor.runtime_ai_status, "resolve_task_sha", side_effect=fake_resolve_task_sha),
        mock.patch.object(supervisor.runtime_ai_status, "task_pr_ci_status", side_effect=fake_pr_ci_status),
        mock.patch.object(supervisor, "load_event_queue", return_value=[]),
        mock.patch.object(supervisor, "agent_auto_dispatch_block_reason", return_value=None),
        mock.patch.object(supervisor, "agent_dispatch_capacity", return_value=10),
        mock.patch.object(dispatch_engine, "task_reality_reconcile_is_due", return_value=False),
        mock.patch.object(
            supervisor,
            "queue_delivery_event",
            side_effect=lambda _c, evt: queued_events.append(evt) or True,
        ),
    ):
        changed = supervisor.dispatch_ready_tasks(
            cfg,
            state,
            agent_ids_override=["antigravity7"],
        )

    assert changed is True
    assert raced is True
    disk_data = json.loads(status_file.read_text(encoding="utf-8"))
    assert disk_data.get("external_marker") == "preserve-external-data"
    dispatched_ids = [evt.get("task_id") for evt in queued_events]
    assert "CONCURRENT-READY-001" in dispatched_ids
    assert "PENDING-RACE-001" not in dispatched_ids


def test_diagnostic_cas_lifecycle_sync_does_not_enqueue_reassigned_reviewer(tmp_path: Path) -> None:
    """When a lifecycle write syncs and changes a remaining candidate's reviewer on disk,
    the candidate must be evaluated from the fresh snapshot and not dispatched to the old reviewer."""
    cfg = _base_test_config()
    cfg["paths"] = {
        "status_file": str(tmp_path / "canonical.json"),
        "activity_log": str(tmp_path / "activity.jsonl"),
        "event_queue": str(tmp_path / "events.jsonl"),
    }
    cfg["ready_dispatcher"]["helper_execution_lease"]["enabled"] = False
    status_file = Path(cfg["paths"]["status_file"])
    trigger = {
        "id": "TRIGGER",
        "owner": "Antigravity7",
        "reviewer": "Codex",
        "status": "review_approved",
        "approved_head": "a" * 40,
        "depends_on": [],
    }
    victim = {
        "id": "VICTIM",
        "owner": "Claude",
        "reviewer": "Antigravity7",
        "status": "review",
        "depends_on": [],
        "review_submission": {
            "remote_sha": "c" * 40,
            "pr_number": 2,
            "branch": "task/VICTIM",
            "base_branch": "dev",
            "pr_url": "https://example.invalid/2",
        },
    }
    status_file.write_text(
        json.dumps({
            "_status_write_revision": "initial",
            "tasks": [trigger, victim],
            "handoffs": [],
        }),
        encoding="utf-8",
    )
    syncs = []
    events = []

    def sync_and_external_update(config):
        disk = json.loads(status_file.read_text(encoding="utf-8"))
        disk["_status_write_revision"] = uuid.uuid4().hex
        disk["tasks"][1]["reviewer"] = "Codex"
        disk["external_marker"] = "preserve-me"
        status_file.write_text(json.dumps(disk), encoding="utf-8")
        syncs.append(disk["_status_write_revision"])
        return True

    with ExitStack() as stack:
        for name in (
            "repair_open_task_metadata",
            "repair_unsubmitted_review_tasks",
            "normalize_task_assignment_integrity",
            "normalize_mainline_task_assignment",
            "reassign_tasks_after_review_churn",
        ):
            stack.enter_context(mock.patch.object(supervisor, name, return_value=False))
        for name in (
            "advance_approved_prs_to_merge",
            "recover_conflicted_review_prs",
            "recover_failed_ci_review_prs",
            "task_reality_reconcile_is_due",
        ):
            stack.enter_context(mock.patch.object(dispatch_engine, name, return_value=False))
        stack.enter_context(mock.patch.object(supervisor, "sync_status_pipeline", side_effect=sync_and_external_update))
        stack.enter_context(mock.patch.object(supervisor, "load_event_queue", return_value=[]))
        stack.enter_context(mock.patch.object(supervisor, "agent_auto_dispatch_block_reason", return_value=None))
        stack.enter_context(mock.patch.object(supervisor, "agent_dispatch_capacity", return_value=2))
        stack.enter_context(mock.patch.object(supervisor.runtime_ai_status, "resolve_task_checkout_sha", return_value="b" * 40))
        stack.enter_context(mock.patch.object(supervisor.runtime_ai_status, "resolve_task_sha", return_value="c" * 40))
        stack.enter_context(mock.patch.object(supervisor.runtime_ai_status, "task_pr_ci_status", return_value=("OPEN", "success")))
        stack.enter_context(mock.patch.object(supervisor, "queue_delivery_event", side_effect=lambda config, event: events.append(event) or True))
        supervisor.dispatch_ready_tasks(
            cfg,
            {"workers": {}, "queue": {"events": {}}},
            agent_ids_override=["antigravity7"],
            max_dispatches_override=2,
        )

    disk = json.loads(status_file.read_text(encoding="utf-8"))
    assert len(syncs) == 1
    assert disk["tasks"][0]["status"] == "review"
    assert disk["tasks"][1]["reviewer"] == "Codex"
    assert disk["external_marker"] == "preserve-me"
    assert not events, f"Enqueued stale reviewer despite canonical reassignment: {events}"


def test_diagnostic_cas_helper_claims_persist_leases_for_all_queued_helpers(tmp_path: Path) -> None:
    """When multiple helpers are leased in the same tick, every queued event must have its lease persisted on disk."""
    cfg = _base_test_config()
    cfg["paths"] = {
        "status_file": str(tmp_path / "ai-status.json"),
        "activity_log": str(tmp_path / "activity.jsonl"),
        "event_queue": str(tmp_path / "events.jsonl"),
    }
    canonical = Path(cfg["paths"]["status_file"])
    canonical.write_text(
        json.dumps({
            "_status_write_revision": "initial-revision",
            "tasks": [
                {"id": task_id, "status": "todo", "priority": "P2", "owner": "Claude", "reviewer": "Codex", "depends_on": []}
                for task_id in ["HELPER-A", "HELPER-B"]
            ],
            "handoffs": [],
        }),
        encoding="utf-8",
    )
    events = []
    sync_receipts = []

    def revision_changing_sync(_cfg):
        board = json.loads(canonical.read_text(encoding="utf-8"))
        before = board["_status_write_revision"]
        board["_status_write_revision"] = uuid.uuid4().hex
        canonical.write_text(json.dumps(board), encoding="utf-8")
        sync_receipts.append((before, board["_status_write_revision"]))
        return True

    with ExitStack() as patches:
        for name in [
            "repair_open_task_metadata",
            "repair_unsubmitted_review_tasks",
            "reassign_tasks_after_review_churn",
            "normalize_task_assignment_integrity",
            "normalize_mainline_task_assignment",
        ]:
            patches.enter_context(mock.patch.object(supervisor, name, return_value=False))
        patches.enter_context(mock.patch.object(dispatch_engine, "task_reality_reconcile_is_due", return_value=False))
        patches.enter_context(mock.patch.object(supervisor, "load_event_queue", return_value=[]))
        patches.enter_context(mock.patch.object(supervisor, "agent_auto_dispatch_block_reason", return_value=None))
        patches.enter_context(mock.patch.object(supervisor, "agent_dispatch_capacity", return_value=2))
        patches.enter_context(mock.patch.object(supervisor, "sync_status_pipeline", side_effect=revision_changing_sync))
        patches.enter_context(mock.patch.object(supervisor, "queue_delivery_event", side_effect=lambda _c, event: events.append(event) or True))
        supervisor.dispatch_ready_tasks(
            cfg,
            {"workers": {}, "queue": {"events": {}}},
            agent_ids_override=["antigravity7"],
            max_dispatches_override=2,
        )

    board = json.loads(canonical.read_text(encoding="utf-8"))
    disk_tasks = {task["id"]: task for task in board["tasks"]}
    assert sync_receipts and all(before != after for before, after in sync_receipts)
    assert events, "Positive control: at least the first eligible helper must be dispatched"
    for event in events:
        assert event["reason"] == "helper_claim_dispatch"
        assert disk_tasks[event["task_id"]].get("helper_execution_lease") == event["task"].get("helper_execution_lease"), (
            f"Queued {event['task_id']} without the advertised lease in canonical status"
        )


def test_diagnostic_cas_retry_exhaustion_does_not_enqueue_stale_reviewer(tmp_path: Path) -> None:
    """When advisory diagnostic writes exhaust bounded retries under repeated CAS rejections,
    the dispatcher must discard stale candidate state rather than dispatching outdated assignments."""
    cfg = _base_test_config()
    cfg["paths"] = {
        "status_file": str(tmp_path / "ai-status.json"),
        "activity_log": str(tmp_path / "activity.jsonl"),
        "event_queue": str(tmp_path / "events.jsonl"),
    }
    status_file = Path(cfg["paths"]["status_file"])
    sha = "a" * 40
    tasks = [
        {
            "id": task_id,
            "status": "review",
            "owner": "Claude",
            "reviewer": "Antigravity7",
            "priority": "P1",
            "depends_on": [],
            "repository": "alfloop-dev/odayplus",
            "review_submission": {
                "remote_sha": sha,
                "pr_number": number,
                "branch": "task/" + task_id,
                "base_branch": "dev",
                "pr_url": "https://github.com/alfloop-dev/odayplus/pull/" + str(number),
            },
        }
        for task_id, number in [("GREEN-RETRY", 901), ("PENDING-RETRY", 902)]
    ]
    status_file.write_text(
        json.dumps({
            "_status_write_revision": uuid.uuid4().hex,
            "tasks": tasks,
            "handoffs": [],
        }),
        encoding="utf-8",
    )
    state = {"workers": {}, "queue": {"events": {}}}
    queued = []
    cas_results = []
    real_write = supervisor.write_status_snapshot_if_current

    def racing_write(config, status):
        disk = json.loads(status_file.read_text(encoding="utf-8"))
        disk["_status_write_revision"] = uuid.uuid4().hex
        disk["external_writer_counter"] = len(cas_results) + 1
        if len(cas_results) == 7:
            disk["tasks"][0]["reviewer"] = "Codex"
        status_file.write_text(json.dumps(disk), encoding="utf-8")
        result = real_write(config, status)
        cas_results.append(result)
        return result

    with ExitStack() as stack:
        for mod in (supervisor, dispatch_engine):
            for name in (
                "repair_open_task_metadata",
                "repair_unsubmitted_review_tasks",
                "reassign_tasks_after_review_churn",
                "normalize_task_assignment_integrity",
                "normalize_mainline_task_assignment",
                "advance_approved_prs_to_merge",
                "recover_conflicted_review_prs",
                "recover_failed_ci_review_prs",
                "report_narrowed_helper_claimable_statuses",
                "task_reality_reconcile_is_due",
            ):
                if hasattr(mod, name):
                    stack.enter_context(mock.patch.object(mod, name, return_value=False))
        stack.enter_context(mock.patch.object(supervisor, "load_event_queue", return_value=[]))
        stack.enter_context(mock.patch.object(supervisor, "agent_auto_dispatch_block_reason", return_value=None))
        stack.enter_context(mock.patch.object(supervisor, "agent_dispatch_capacity", return_value=10))
        stack.enter_context(mock.patch.object(supervisor, "write_status_snapshot_if_current", side_effect=racing_write))
        stack.enter_context(mock.patch.object(supervisor, "queue_delivery_event", side_effect=lambda c, e: queued.append(e) or True))
        stack.enter_context(mock.patch.object(supervisor.runtime_ai_status, "resolve_task_sha", return_value=sha))
        stack.enter_context(mock.patch.object(supervisor.runtime_ai_status, "task_pr_ci_status", side_effect=lambda task_id, **kw: ("OPEN", "success" if task_id == "GREEN-RETRY" else "pending")))
        supervisor.dispatch_ready_tasks(cfg, state, agent_ids_override=["antigravity7"], max_dispatches_override=10)

    disk = json.loads(status_file.read_text(encoding="utf-8"))
    stale_events = [e for e in queued if e["task_id"] == "GREEN-RETRY" and e["target_agent"] == "Antigravity7"]
    assert cas_results == [False] * 8
    assert disk["tasks"][0]["reviewer"] == "Codex"
    assert disk["external_writer_counter"] == 8
    assert not stale_events


@pytest.mark.parametrize("external_mutation", ["unchanged", "competing_lease", "blocked", "dependency"])
def test_diagnostic_cas_helper_candidate_revalidated_after_real_sync(tmp_path: Path, external_mutation: str) -> None:
    """Helper candidates must be revalidated after canonical sync and never overwrite other agent's live lease."""
    cfg = _base_test_config()
    cfg["agents"]["gemini"] = {
        "id": "gemini", "display_name": "Gemini", "provider": "gemini", "slot_id": "slot-gemini",
    }
    cfg["providers"]["gemini"] = {"delivery_mode": "gemini"}
    cfg["paths"] = {
        "status_file": str(tmp_path / "ai-status.json"),
        "activity_log": str(tmp_path / "activity.jsonl"),
        "event_queue": str(tmp_path / "events.jsonl"),
    }
    canonical = Path(cfg["paths"]["status_file"])
    canonical.write_text(json.dumps({
        "_status_write_revision": "initial-revision",
        "tasks": [
            {"id": task_id, "status": "todo", "priority": "P2", "owner": "Claude", "reviewer": "Gemini", "depends_on": []}
            for task_id in ["HELPER-A", "HELPER-B"]
        ],
        "handoffs": [],
    }), encoding="utf-8")
    events = []
    sync_receipts = []
    now = datetime.now(UTC)
    competing_lease = {
        "claimed_by": "Codex",
        "original_owner": "Claude",
        "claimed_at": now.isoformat().replace("+00:00", "Z"),
        "lease_expires_at": (now + timedelta(hours=1)).isoformat().replace("+00:00", "Z"),
        "reason": "external-writer-claim",
        "generation": 17,
    }

    def revision_changing_sync(_cfg):
        board = json.loads(canonical.read_text(encoding="utf-8"))
        before = board["_status_write_revision"]
        if not sync_receipts:
            victim = next(task for task in board["tasks"] if task["id"] == "HELPER-B")
            if external_mutation == "competing_lease":
                victim["helper_execution_lease"] = dict(competing_lease)
            elif external_mutation == "blocked":
                victim["status"] = "blocked"
            elif external_mutation == "dependency":
                victim["depends_on"] = ["UNFINISHED-DEPENDENCY"]
            board["external_marker"] = "must-survive"
        board["_status_write_revision"] = uuid.uuid4().hex
        canonical.write_text(json.dumps(board), encoding="utf-8")
        sync_receipts.append((before, board["_status_write_revision"]))
        return True

    with ExitStack() as patches:
        for name in [
            "repair_open_task_metadata", "repair_unsubmitted_review_tasks",
            "reassign_tasks_after_review_churn", "normalize_task_assignment_integrity",
            "normalize_mainline_task_assignment",
        ]:
            patches.enter_context(mock.patch.object(supervisor, name, return_value=False))
        patches.enter_context(mock.patch.object(dispatch_engine, "task_reality_reconcile_is_due", return_value=False))
        patches.enter_context(mock.patch.object(supervisor, "load_event_queue", return_value=[]))
        patches.enter_context(mock.patch.object(supervisor, "agent_auto_dispatch_block_reason", return_value=None))
        patches.enter_context(mock.patch.object(supervisor, "agent_dispatch_capacity", return_value=2))
        patches.enter_context(mock.patch.object(supervisor, "sync_status_pipeline", side_effect=revision_changing_sync))
        patches.enter_context(mock.patch.object(supervisor, "queue_delivery_event", side_effect=lambda _c, event: events.append(event) or True))
        supervisor.dispatch_ready_tasks(
            cfg, {"workers": {}, "queue": {"events": {}}},
            agent_ids_override=["antigravity7"], max_dispatches_override=2,
        )

    board = json.loads(canonical.read_text(encoding="utf-8"))
    task_map = {task["id"]: task for task in board["tasks"]}
    queued_ids = [event["task_id"] for event in events]
    assert sync_receipts and all(before != after for before, after in sync_receipts)
    assert board["external_marker"] == "must-survive"
    assert "HELPER-A" in queued_ids, "Positive control: the first eligible helper must dispatch"
    if external_mutation == "unchanged":
        assert queued_ids == ["HELPER-A", "HELPER-B"]
        for event in events:
            assert task_map[event["task_id"]]["helper_execution_lease"] == event["task"]["helper_execution_lease"]
    else:
        if external_mutation == "competing_lease":
            assert task_map["HELPER-B"].get("helper_execution_lease") == competing_lease, (
                "Canonical refresh must not authorize overwriting another agent's live lease",
                task_map["HELPER-B"], queued_ids,
            )
        assert "HELPER-B" not in queued_ids, (
            "Candidate became ineligible during the first helper's canonical sync",
            external_mutation, task_map["HELPER-B"], queued_ids,
        )


@pytest.mark.parametrize("failure_mode", ["ok", "sync_failure", "reload_failure"])
def test_diagnostic_cas_advisory_resync_failure_never_queues_superseded_reviewer(tmp_path: Path, failure_mode: str) -> None:
    """Advisory sync and reload failures must suppress dispatch rather than enqueuing superseded assignments from stale snapshot."""
    cfg = _base_test_config()
    cfg["paths"] = {
        "status_file": str(tmp_path / "ai-status.json"),
        "activity_log": str(tmp_path / "activity.jsonl"),
        "event_queue": str(tmp_path / "events.jsonl"),
    }
    cfg["ready_dispatcher"]["helper_execution_lease"]["enabled"] = False
    canonical = Path(cfg["paths"]["status_file"])
    head = "a" * 40
    tasks = [
        {
            "id": task_id,
            "status": "review",
            "owner": "Claude",
            "reviewer": "Antigravity7",
            "priority": "P1",
            "repository": "alfloop-dev/odayplus",
            "depends_on": [],
            "review_submission": {
                "pr_number": pr_number,
                "branch": "task/" + task_id,
                "base_branch": "dev",
                "remote_sha": head,
                "pr_url": f"https://github.com/alfloop-dev/odayplus/pull/{pr_number}",
            },
        }
        for task_id, pr_number in [("PENDING-RESYNC", 9901), ("GREEN-RESYNC", 9902)]
    ]
    canonical.write_text(json.dumps({
        "_status_write_revision": "initial-revision",
        "tasks": tasks,
        "handoffs": [],
    }), encoding="utf-8")

    real_load = supervisor.load_status
    sync_receipts = []
    failed_loads = []
    queued_events = []

    def revision_changing_sync(config):
        board = json.loads(canonical.read_text(encoding="utf-8"))
        before = board["_status_write_revision"]
        assert before != "initial-revision"
        board["_status_write_revision"] = uuid.uuid4().hex
        board["tasks"][1]["reviewer"] = "Codex"
        board["external_marker"] = "preserve-this-update"
        canonical.write_text(json.dumps(board), encoding="utf-8")
        sync_receipts.append((before, board["_status_write_revision"]))
        return failure_mode != "sync_failure"

    def controlled_load(config):
        if failure_mode == "reload_failure" and sync_receipts and not failed_loads:
            failed_loads.append("post-sync read failed once")
            raise OSError("review repro: transient canonical read failure")
        return real_load(config)

    def ci_status(task_id, **kwargs):
        return "OPEN", "pending" if task_id == "PENDING-RESYNC" else "success"

    with ExitStack() as patches:
        for name in (
            "repair_open_task_metadata",
            "repair_unsubmitted_review_tasks",
            "reassign_tasks_after_review_churn",
            "normalize_task_assignment_integrity",
            "normalize_mainline_task_assignment",
        ):
            patches.enter_context(mock.patch.object(supervisor, name, return_value=False))
        for name in ("recover_conflicted_review_prs", "recover_failed_ci_review_prs"):
            patches.enter_context(mock.patch.object(dispatch_engine, name, return_value=False))
        patches.enter_context(mock.patch.object(dispatch_engine, "task_reality_reconcile_is_due", return_value=False))
        patches.enter_context(mock.patch.object(supervisor, "load_status", side_effect=controlled_load))
        patches.enter_context(mock.patch.object(supervisor, "sync_status_pipeline", side_effect=revision_changing_sync))
        patches.enter_context(mock.patch.object(supervisor.runtime_ai_status, "resolve_task_sha", return_value=head))
        patches.enter_context(mock.patch.object(supervisor.runtime_ai_status, "task_pr_ci_status", side_effect=ci_status))
        patches.enter_context(mock.patch.object(supervisor, "load_event_queue", return_value=[]))
        patches.enter_context(mock.patch.object(supervisor, "agent_auto_dispatch_block_reason", return_value=None))
        patches.enter_context(mock.patch.object(supervisor, "agent_dispatch_capacity", return_value=2))
        patches.enter_context(mock.patch.object(supervisor, "queue_delivery_event", side_effect=lambda _cfg, event: queued_events.append(event) or True))
        supervisor.dispatch_ready_tasks(
            cfg,
            {"workers": {}, "queue": {"events": {}}},
            agent_ids_override=["antigravity7"],
            max_dispatches_override=2,
        )

    board = json.loads(canonical.read_text(encoding="utf-8"))
    assert sync_receipts and all(before != after for before, after in sync_receipts)
    assert bool(failed_loads) == (failure_mode == "reload_failure")
    assert board["external_marker"] == "preserve-this-update"
    assert board["tasks"][1]["reviewer"] == "Codex"
    assert not queued_events, (
        f"{failure_mode}: queued stale events after canonical reviewer changed to Codex: "
        f"{[(event['task_id'], event['target_agent'], event['task'].get('reviewer')) for event in queued_events]}"
    )


@pytest.mark.parametrize("mutation", ["unchanged", "blocked", "dependency", "reviewer"])
def test_diagnostic_cas_current_helper_revalidated_after_own_sync(tmp_path: Path, mutation: str) -> None:
    """The helper candidate whose own lease sync changes eligibility must be fully revalidated."""
    cfg = _base_test_config()
    cfg["agents"]["gemini"] = {"id": "gemini", "display_name": "Gemini", "provider": "gemini", "slot_id": "slot-gemini"}
    cfg["providers"]["gemini"] = {"delivery_mode": "gemini"}
    cfg["paths"] = {
        "status_file": str(tmp_path / "ai-status.json"),
        "activity_log": str(tmp_path / "activity.jsonl"),
        "event_queue": str(tmp_path / "events.jsonl"),
    }
    canonical = Path(cfg["paths"]["status_file"])
    canonical.write_text(json.dumps({
        "_status_write_revision": "initial",
        "tasks": [
            {"id": task_id, "status": "todo", "priority": "P2", "owner": "Claude", "reviewer": "Gemini", "depends_on": []}
            for task_id in ["HELPER-A", "HELPER-B"]
        ],
        "handoffs": [],
    }), encoding="utf-8")
    events, syncs = [], []

    def sync(_cfg):
        board = json.loads(canonical.read_text(encoding="utf-8"))
        before = board["_status_write_revision"]
        assert before != "initial", "Actual CAS must precede sync"
        if not syncs:
            victim = board["tasks"][0]
            assert victim["helper_execution_lease"]["claimed_by"] == "Antigravity7"
            if mutation == "blocked":
                victim["status"] = "blocked"
            elif mutation == "dependency":
                victim["depends_on"] = ["UNFINISHED-DEPENDENCY"]
            elif mutation == "reviewer":
                victim["reviewer"] = "Antigravity7"
            board["external_marker"] = "must-survive"
        board["_status_write_revision"] = uuid.uuid4().hex
        canonical.write_text(json.dumps(board), encoding="utf-8")
        syncs.append((before, board["_status_write_revision"]))
        return True

    with ExitStack() as patches:
        for name in [
            "repair_open_task_metadata", "repair_unsubmitted_review_tasks",
            "reassign_tasks_after_review_churn", "normalize_task_assignment_integrity",
            "normalize_mainline_task_assignment",
        ]:
            patches.enter_context(mock.patch.object(supervisor, name, return_value=False))
        patches.enter_context(mock.patch.object(dispatch_engine, "task_reality_reconcile_is_due", return_value=False))
        patches.enter_context(mock.patch.object(supervisor, "load_event_queue", return_value=[]))
        patches.enter_context(mock.patch.object(supervisor, "agent_auto_dispatch_block_reason", return_value=None))
        patches.enter_context(mock.patch.object(supervisor, "agent_dispatch_capacity", return_value=2))
        patches.enter_context(mock.patch.object(supervisor, "sync_status_pipeline", side_effect=sync))
        patches.enter_context(mock.patch.object(supervisor, "queue_delivery_event", side_effect=lambda c, e: events.append(e) or True))
        supervisor.dispatch_ready_tasks(
            cfg, {"workers": {}, "queue": {"events": {}}},
            agent_ids_override=["antigravity7"], max_dispatches_override=2,
        )

        board = json.loads(canonical.read_text(encoding="utf-8"))
        task_map = {t["id"]: t for t in board["tasks"]}
        helper_a_events = [e for e in events if e["task_id"] == "HELPER-A"]
        guard_messages = [supervisor.stale_dispatch_skip_message(cfg, e, task_map) for e in helper_a_events]

    assert syncs and all(a != b for a, b in syncs)
    assert board["external_marker"] == "must-survive"
    queued_ids = [e["task_id"] for e in events]
    if mutation == "unchanged":
        assert queued_ids == ["HELPER-A", "HELPER-B"]
        for event in events:
            assert task_map[event["task_id"]]["helper_execution_lease"] == event["task"]["helper_execution_lease"]
    else:
        assert not helper_a_events, (mutation, task_map["HELPER-A"], queued_ids, guard_messages)


@pytest.mark.parametrize("mode", ["unchanged", "mutation_readable", "mutation_unreadable"])
def test_diagnostic_cas_cross_agent_after_advisory_snapshot_refresh(tmp_path: Path, mode: str) -> None:
    """Unconfirmed snapshot freshness must not reach subsequent agent iterations."""
    cfg = _base_test_config()
    cfg["ready_dispatcher"]["helper_execution_lease"]["enabled"] = False
    cfg["agents"]["gemini"] = {
        "id": "gemini", "display_name": "Gemini", "provider": "gemini", "slot_id": "slot-gemini",
    }
    cfg["providers"]["gemini"] = {"delivery_mode": "gemini"}
    cfg["paths"] = {
        "status_file": str(tmp_path / "canonical.json"),
        "activity_log": str(tmp_path / "activity.jsonl"),
        "event_queue": str(tmp_path / "events.jsonl"),
    }
    canonical = Path(cfg["paths"]["status_file"])
    head = "a" * 40
    tasks = []
    for task_id, reviewer, pr_number in [
        ("PENDING-FIRST-AGENT", "Antigravity7", 9901),
        ("GREEN-SECOND-AGENT", "Codex", 9902),
    ]:
        tasks.append({
            "id": task_id, "status": "review", "owner": "Claude", "reviewer": reviewer,
            "priority": "P1", "repository": "alfloop-dev/odayplus", "depends_on": [],
            "review_submission": {
                "pr_number": pr_number, "branch": "task/" + task_id, "base_branch": "dev",
                "remote_sha": head, "pr_url": f"https://github.com/alfloop-dev/odayplus/pull/{pr_number}",
                **_source_evidence(head, "Claude"),
            },
        })
    canonical.write_text(json.dumps({"_status_write_revision": "initial", "tasks": tasks, "handoffs": []}), encoding="utf-8")
    real_load = supervisor.load_status
    syncs = []
    failed_reads = []
    events = []

    def sync_with_external_writer(_cfg):
        board = json.loads(canonical.read_text(encoding="utf-8"))
        before = board["_status_write_revision"]
        assert before != "initial"
        board["_status_write_revision"] = uuid.uuid4().hex
        board["external_marker"] = "preserved"
        if mode != "unchanged":
            board["tasks"][1]["reviewer"] = "Gemini"
        canonical.write_text(json.dumps(board), encoding="utf-8")
        syncs.append((before, board["_status_write_revision"]))
        return True

    def controlled_load(config):
        if syncs and mode == "mutation_unreadable":
            failed_reads.append("canonical read failed after sync")
            raise OSError("review probe: persistent post-sync read failure")
        return real_load(config)

    with ExitStack() as patches:
        for name in [
            "repair_open_task_metadata", "repair_unsubmitted_review_tasks", "reassign_tasks_after_review_churn",
            "normalize_task_assignment_integrity", "normalize_mainline_task_assignment",
        ]:
            patches.enter_context(mock.patch.object(supervisor, name, return_value=False))
        for name in ["recover_conflicted_review_prs", "recover_failed_ci_review_prs", "task_reality_reconcile_is_due"]:
            patches.enter_context(mock.patch.object(dispatch_engine, name, return_value=False))
        patches.enter_context(mock.patch.object(supervisor, "load_status", side_effect=controlled_load))
        patches.enter_context(mock.patch.object(supervisor, "sync_status_pipeline", side_effect=sync_with_external_writer))
        patches.enter_context(mock.patch.object(supervisor.runtime_ai_status, "resolve_task_sha", return_value=head))
        patches.enter_context(mock.patch.object(supervisor.runtime_ai_status, "task_pr_ci_status", side_effect=lambda task_id, **kwargs: ("OPEN", "pending" if task_id == "PENDING-FIRST-AGENT" else "success")))
        patches.enter_context(mock.patch.object(supervisor, "load_event_queue", return_value=[]))
        patches.enter_context(mock.patch.object(supervisor, "agent_auto_dispatch_block_reason", return_value=None))
        patches.enter_context(mock.patch.object(supervisor, "agent_dispatch_capacity", return_value=2))
        patches.enter_context(mock.patch.object(supervisor, "queue_delivery_event", side_effect=lambda config, event: events.append(event) or True))
        supervisor.dispatch_ready_tasks(
            cfg, {"workers": {}, "queue": {"events": {}}},
            agent_ids_override=["antigravity7", "codex"], max_dispatches_override=2,
        )

    disk = json.loads(canonical.read_text(encoding="utf-8"))
    assert syncs and all(before != after for before, after in syncs)
    assert disk["external_marker"] == "preserved"
    event_records = [(event["task_id"], event["target_agent"], event["task"]["reviewer"]) for event in events]
    if mode == "unchanged":
        assert event_records == [("GREEN-SECOND-AGENT", "Codex", "codex")]
    else:
        assert disk["tasks"][1]["reviewer"] == "Gemini"
        if mode == "mutation_unreadable":
            assert len(failed_reads) >= 2
        assert not event_records, f"Second agent queued stale reviewer despite failed freshness: {event_records}"


@pytest.mark.parametrize("budget", ["available", "zero", "consumed"])
def test_exhausted_helper_budget_does_not_starve_exact_head_green_review(tmp_path: Path, budget: str) -> None:
    """Helper budget exhaustion must leave reviewer capacity usable."""
    cfg = _base_test_config()
    cfg["paths"] = {
        "status_file": str(tmp_path / "ai-status.json"),
        "activity_log": str(tmp_path / "activity.jsonl"),
        "event_queue": str(tmp_path / "events.jsonl"),
    }
    helper_settings = cfg["ready_dispatcher"]["helper_execution_lease"]
    helper_settings["require_owner_saturated"] = False
    helper_settings["max_claims_per_tick"] = 0 if budget == "zero" else 1
    sha = "a" * 40
    status = {
        "_status_write_revision": "initial",
        "tasks": [
            {"id": "P0-HELPER", "priority": "P0", "status": "todo", "owner": "Claude", "reviewer": "Codex", "depends_on": []},
            {"id": "P1-GREEN-REVIEW", "priority": "P1", "status": "review", "owner": "Claude", "reviewer": "Antigravity7", "depends_on": [],
             "review_submission": {"remote_sha": sha, **_source_evidence(sha, "Claude"), "pr_number": 999, "branch": "task/P1-GREEN-REVIEW", "base_branch": "dev"},
             "repository": "alfloop-dev/odayplus"},
        ],
        "handoffs": [],
    }
    canonical = Path(cfg["paths"]["status_file"])
    canonical.write_text(json.dumps(status))
    events: list[dict] = []
    state = {"workers": {}, "queue": {"events": {}}, "ready_dispatcher": {"helper_dispatches_this_tick": 1 if budget == "consumed" else 0}}
    with ExitStack() as patches:
        for name in [
            "repair_open_task_metadata", "repair_unsubmitted_review_tasks", "reassign_tasks_after_review_churn",
            "normalize_task_assignment_integrity", "normalize_mainline_task_assignment",
        ]:
            patches.enter_context(mock.patch.object(supervisor, name, return_value=False))
        for name in ["advance_approved_prs_to_merge", "recover_conflicted_review_prs", "recover_failed_ci_review_prs"]:
            patches.enter_context(mock.patch.object(dispatch_engine, name, return_value=False))
        patches.enter_context(mock.patch.object(dispatch_engine, "task_reality_reconcile_is_due", return_value=False))
        patches.enter_context(mock.patch.object(supervisor, "load_event_queue", return_value=[]))
        patches.enter_context(mock.patch.object(supervisor, "agent_auto_dispatch_block_reason", return_value=None))
        patches.enter_context(mock.patch.object(supervisor, "agent_dispatch_capacity", return_value=2))
        patches.enter_context(mock.patch.object(supervisor, "sync_status_pipeline", return_value=True))
        patches.enter_context(mock.patch.object(supervisor.runtime_ai_status, "resolve_task_sha", return_value=sha))
        patches.enter_context(mock.patch.object(supervisor.runtime_ai_status, "task_pr_ci_status", return_value=("OPEN", "success")))
        patches.enter_context(mock.patch.object(supervisor, "queue_delivery_event", side_effect=lambda c, e: events.append(e) or True))
        supervisor.dispatch_ready_tasks(cfg, state, agent_ids_override=["antigravity7"], max_dispatches_override=2)
    assert [e["task_id"] for e in events if e["reason"] == "review_ready_dispatch"] == ["P1-GREEN-REVIEW"], (budget, events)
    if budget == "available":
        assert [e["task_id"] for e in events] == ["P0-HELPER", "P1-GREEN-REVIEW"]
    else:
        assert all(e["reason"] != "helper_claim_dispatch" for e in events)


@pytest.mark.parametrize("mode", ["success", "sync_failure", "transient_reload_failure", "persistent_reload_failure"])
@pytest.mark.parametrize("route", ["waiting", "ejected"])
def test_diagnostic_cas_advance_advisory_failure_preserves_canonical_freshness(tmp_path: Path, mode: str, route: str) -> None:
    """Advance stage advisory commit failures must confirm canonical freshness or suppress dispatch."""
    cfg = _base_test_config()
    cfg["ready_dispatcher"]["helper_execution_lease"]["enabled"] = False
    cfg["paths"] = {
        "status_file": str(tmp_path / "canonical.json"),
        "activity_log": str(tmp_path / "activity.jsonl"),
        "event_queue": str(tmp_path / "events.jsonl"),
    }
    canonical = Path(cfg["paths"]["status_file"])
    sha = "a" * 40
    tasks = [
        {
            "id": "ADVANCE-TRIGGER",
            "status": "review_approved",
            "owner": "Claude",
            "reviewer": "Codex",
            "approved_head": sha,
            "depends_on": [],
        },
        {
            "id": "GREEN-VICTIM",
            "status": "review",
            "owner": "Claude",
            "reviewer": "Antigravity7",
            "priority": "P1",
            "depends_on": [],
            "repository": "alfloop-dev/odayplus",
            "review_submission": {
                "remote_sha": sha,
                "pr_number": 9902,
                "branch": "task/GREEN-VICTIM",
                "base_branch": "dev",
                "pr_url": "https://github.com/alfloop-dev/odayplus/pull/9902",
            },
        },
    ]
    canonical.write_text(json.dumps({"_status_write_revision": "initial", "tasks": tasks, "handoffs": []}))
    syncs: list[tuple[str, str]] = []
    failed_reads: list[str] = []
    events: list[dict] = []
    real_load = supervisor.load_status

    def sync(_cfg):
        disk = json.loads(canonical.read_text())
        before = disk["_status_write_revision"]
        assert before != "initial", "Actual CAS write must precede sync"
        if route == "waiting":
            assert "awaiting merge queue" in disk["tasks"][0]["next"]
        else:
            assert disk["tasks"][0]["status"] == "in_progress"
        disk["_status_write_revision"] = uuid.uuid4().hex
        disk["tasks"][1]["reviewer"] = "Codex"
        disk["external_marker"] = "preserved"
        canonical.write_text(json.dumps(disk))
        syncs.append((before, disk["_status_write_revision"]))
        return mode != "sync_failure"

    def load(config):
        if mode == "transient_reload_failure" and syncs and not failed_reads:
            failed_reads.append("one post-sync read failure")
            raise OSError("Transient canonical reload failure")
        elif mode == "persistent_reload_failure" and syncs:
            raise OSError("Persistent canonical reload failure")
        return real_load(config)

    with ExitStack() as stack:
        for name in [
            "repair_open_task_metadata",
            "repair_unsubmitted_review_tasks",
            "reassign_tasks_after_review_churn",
            "normalize_task_assignment_integrity",
            "normalize_mainline_task_assignment",
        ]:
            stack.enter_context(mock.patch.object(supervisor, name, return_value=False))
        for name in ["recover_conflicted_review_prs", "recover_failed_ci_review_prs", "task_reality_reconcile_is_due"]:
            stack.enter_context(mock.patch.object(dispatch_engine, name, return_value=False))
        stack.enter_context(mock.patch.object(dispatch_engine, "route_approved_pr_to_merge", return_value=(route, "")))
        stack.enter_context(mock.patch.object(supervisor, "sync_status_pipeline", side_effect=sync))
        stack.enter_context(mock.patch.object(supervisor, "load_status", side_effect=load))
        stack.enter_context(mock.patch.object(supervisor, "load_event_queue", return_value=[]))
        stack.enter_context(mock.patch.object(supervisor, "agent_auto_dispatch_block_reason", return_value=None))
        stack.enter_context(mock.patch.object(supervisor, "agent_dispatch_capacity", return_value=2))
        stack.enter_context(mock.patch.object(supervisor.runtime_ai_status, "resolve_task_sha", return_value=sha))
        stack.enter_context(mock.patch.object(supervisor.runtime_ai_status, "task_pr_ci_status", return_value=("OPEN", "success")))
        stack.enter_context(mock.patch.object(supervisor, "queue_delivery_event", side_effect=lambda c, e: events.append(e) or True))
        supervisor.dispatch_ready_tasks(
            cfg,
            {"workers": {}, "queue": {"events": {}}},
            agent_ids_override=["antigravity7"],
            max_dispatches_override=2,
        )

    disk = json.loads(canonical.read_text())
    assert len(syncs) == 1 and all(before != after for before, after in syncs)
    assert disk["tasks"][1]["reviewer"] == "Codex"
    assert disk["external_marker"] == "preserved"
    records = [(event["task_id"], event["target_agent"], event["task"]["reviewer"]) for event in events]
    assert not records, f"Stale reviewer queued after advance advisory failure: {records}"


# --- Stalled merge route: proven failed-checks removal returns to owner once ---

STALL_HEAD = "b" * 40
STALL_GROUP = "c" * 40
STALL_BASE_PARENT = "d" * 40
STALL_TASK_ID = "ODP-STALL-RETURN-001"
STALL_PR = 4242


def _stall_config() -> dict:
    cfg = _base_test_config()
    cfg["github_bus"] = {"repo": FAILED_CI_REPO}
    cfg["branch_workflow"] = {
        "enabled": True,
        "dev_branch": "dev",
        "task_pr": {"target_branch": "dev", "auto_merge": False},
    }
    return cfg


def _stall_stamp(seconds_ago: float) -> str:
    return (datetime.now(UTC) - timedelta(seconds=seconds_ago)).strftime("%Y-%m-%dT%H:%M:%SZ")


def _stalled_approved_task(**overrides) -> dict:
    task = {
        "id": STALL_TASK_ID,
        "status": "review_approved",
        "owner": "Claude",
        "reviewer": "Codex",
        "repository": FAILED_CI_REPO,
        "branch": f"task/{STALL_TASK_ID}",
        "pr_number": STALL_PR,
        "depends_on": [],
        "approved_head": STALL_HEAD,
        "review_submission": {
            "pr_number": STALL_PR,
            "pr_url": f"https://github.com/{FAILED_CI_REPO}/pull/{STALL_PR}",
            "branch": f"task/{STALL_TASK_ID}",
            "base_branch": "dev",
            "remote_sha": STALL_HEAD,
            **_source_evidence(STALL_HEAD, "Claude"),
        },
        "merge_route": {
            "head": STALL_HEAD,
            "route": "queued",
            "pr_number": STALL_PR,
            "at": _stall_stamp(7200),
            "attempts": dispatch_engine.MERGE_ROUTE_MAX_ATTEMPTS,
        },
    }
    task.update(overrides)
    return task


def _removal_node(**overrides) -> dict:
    event = {
        "__typename": "RemovedFromMergeQueueEvent",
        "createdAt": _stall_stamp(3600),
        "reason": "FAILED_CHECKS",
        "beforeCommit": {"oid": STALL_GROUP},
    }
    event.update(overrides)
    return event


def _queue_node(task: dict, timeline_nodes) -> dict:
    return {
        "number": STALL_PR,
        "state": "OPEN",
        "merged": False,
        "baseRefName": "dev",
        "headRefName": task["branch"],
        "headRefOid": STALL_HEAD,
        "isInMergeQueue": False,
        "mergeQueueEntry": None,
        "timelineItems": {"nodes": timeline_nodes},
    }


def _run_stalled_advance(
    task: dict,
    *,
    timeline_nodes=None,
    parents=(STALL_BASE_PARENT, STALL_HEAD),
    status=None,
    busy_task_ids=frozenset(),
    commit_ok=True,
    pr_view=None,
):
    """Drive the real advance_approved_prs_to_merge -> route_approved_pr_to_merge."""
    import github_bus
    import github_reconciliation

    cfg = _stall_config()
    if status is None:
        status = {"tasks": [task], "handoffs": []}
    if timeline_nodes is None:
        timeline_nodes = [_removal_node()]
    dispatch_engine._sync_supervisor_scope()
    view = {
        "number": STALL_PR,
        "state": "OPEN",
        "isDraft": False,
        "autoMergeRequest": None,
        "baseRefName": "dev",
        "headRefName": task["branch"],
        "headRefOid": STALL_HEAD,
        "mergeStateStatus": "BLOCKED",
    }
    if pr_view is not None:
        view.update(pr_view)
    node = _queue_node(task, timeline_nodes)
    parent_reads: list[str] = []

    def fake_parents(_repo, sha):
        parent_reads.append(sha)
        if isinstance(parents, Exception):
            raise parents
        return list(parents) if parents is not None else None

    logged: list[dict] = []
    record = lambda _cfg, event: logged.append(event)  # noqa: E731
    issue = mock.Mock(side_effect=AssertionError("no admission may be issued past the cap"))
    with (
        mock.patch.object(github_bus, "read_pr_merge_admission", return_value=dict(view)),
        mock.patch.object(github_bus, "fetch_pr_merge_queue_status", return_value=node),
        mock.patch.object(github_bus, "issue_pr_merge_admission", issue),
        mock.patch.object(github_reconciliation, "fetch_commit_parent_shas", side_effect=fake_parents),
        mock.patch.object(
            supervisor.runtime_ai_status, "task_pr_ci_status", return_value=("OPEN", "success")
        ),
        mock.patch.object(supervisor, "commit_canonical_task_transition", return_value=commit_ok),
        mock.patch.object(dispatch_engine, "commit_canonical_task_transition", return_value=commit_ok, create=True),
        mock.patch.object(dispatch_engine, "_commit_advisory_status_transition", return_value=True),
        mock.patch.object(supervisor, "load_status", return_value={"tasks": [dict(task)]}),
        mock.patch.object(supervisor, "write_activity_log", side_effect=record),
        mock.patch.object(dispatch_engine, "write_activity_log", create=True, side_effect=record),
    ):
        changed = dispatch_engine.advance_approved_prs_to_merge(
            cfg,
            status,
            {"review_approved"},
            busy_task_ids=None if busy_task_ids is None else set(busy_task_ids),
        )
    assert not issue.called
    return changed, logged, parent_reads


def test_proven_failed_checks_stall_returns_to_owner_once_without_fifth_enqueue() -> None:
    task = _stalled_approved_task()

    changed, logged, parent_reads = _run_stalled_advance(task)

    assert changed is True
    assert parent_reads == [STALL_GROUP]
    assert task["status"] == "in_progress"
    assert task["owner"] == "Claude" and task["reviewer"] == "Codex"
    assert "approved_head" not in task and "merge_route" not in task
    assert task[dispatch_engine.MERGE_QUEUE_FAILED_CHECKS_RETURN_HEAD_FIELD] == STALL_HEAD
    assert task["last_reopened_reason"] == status_transition.REOPEN_REASON_CONTROL_PLANE_RECOVERY
    assert "failed checks" in task["next"] and "new head" in task["next"]
    # A confirmed shared cause is bound with the existing set_dependencies, not retried.
    assert "set_dependencies" in task["next"] and "keeping the existing list" in task["next"]
    assert [e["type"] for e in logged] == ["ci_repair_requeued"]
    assert logged[0]["approval_cleared"] is True
    assert dispatch_engine.MERGE_ROUTE_MAX_ATTEMPTS == 4


def test_reapproved_returned_head_is_never_admitted_again() -> None:
    """Re-approving the same commit does not reset its count or return it twice."""
    task = _stalled_approved_task(
        merge_route=None,
        **{dispatch_engine.MERGE_QUEUE_FAILED_CHECKS_RETURN_HEAD_FIELD: STALL_HEAD},
    )
    task.pop("merge_route")

    changed, logged, parent_reads = _run_stalled_advance(task)

    assert task["status"] == "review_approved"
    assert task["approved_head"] == STALL_HEAD
    assert "merge_route" not in task
    assert parent_reads == []
    assert "already returned" in task["next"]
    assert [e["type"] for e in logged] == ["merge_route_stalled"]
    assert changed is True


def test_new_head_after_return_routes_normally() -> None:
    new_head = "e" * 40
    task = _stalled_approved_task(
        approved_head=new_head,
        **{dispatch_engine.MERGE_QUEUE_FAILED_CHECKS_RETURN_HEAD_FIELD: STALL_HEAD},
    )
    task.pop("merge_route")
    dispatch_engine._sync_supervisor_scope()
    import github_bus

    with mock.patch.object(github_bus, "read_pr_merge_admission", return_value=None):
        route, detail = dispatch_engine.route_approved_pr_to_merge(_stall_config(), task)

    # Not short-circuited by the old head's marker: the normal readback runs.
    assert route == "unknown" and "could not be read back" in detail


@pytest.mark.parametrize(
    "case",
    [
        "reason_other",
        "reason_freetext",
        "removal_before_last_admission",
        "latest_event_is_added",
        "no_timeline",
        "two_events",
        "group_lacks_head",
        "group_is_base_parent_only",
        "parents_unknown",
        "parents_offline",
        "bad_group_sha",
        "route_other_pr",
        "route_pr_number_missing",
        "route_pr_number_unusable",
        "submission_pr_url_other_repo",
        "submission_pr_url_other_pr",
        "submission_pr_url_missing",
        "task_pr_url_other_repo",
        "task_repository_other",
        "submission_pr_number_missing",
        "submission_branch_other",
        "submission_base_other",
    ],
)
def test_unproven_stall_stays_terminal_and_is_not_returned(case: str) -> None:
    import github_bus

    task = _stalled_approved_task()
    kwargs: dict = {}
    if case == "reason_other":
        kwargs["timeline_nodes"] = [_removal_node(reason="MERGE_CONFLICT")]
    elif case == "reason_freetext":
        kwargs["timeline_nodes"] = [_removal_node(reason="checks failed, probably flaky")]
    elif case == "removal_before_last_admission":
        kwargs["timeline_nodes"] = [_removal_node(createdAt=_stall_stamp(9000))]
    elif case == "latest_event_is_added":
        kwargs["timeline_nodes"] = [{"__typename": "AddedToMergeQueueEvent"}]
    elif case == "no_timeline":
        kwargs["timeline_nodes"] = []
    elif case == "two_events":
        kwargs["timeline_nodes"] = [_removal_node(), _removal_node()]
    elif case == "group_lacks_head":
        kwargs["parents"] = (STALL_BASE_PARENT, "f" * 40)
    elif case == "group_is_base_parent_only":
        kwargs["parents"] = (STALL_HEAD, "f" * 40)
    elif case == "parents_unknown":
        kwargs["parents"] = None
    elif case == "parents_offline":
        kwargs["parents"] = github_bus.GitHubBusOffline("offline")
    elif case == "bad_group_sha":
        kwargs["timeline_nodes"] = [_removal_node(beforeCommit={"oid": "not-a-sha"})]
    elif case == "route_other_pr":
        task["merge_route"]["pr_number"] = STALL_PR + 1
    elif case == "route_pr_number_missing":
        # A route record that cannot name its PR proves nothing about it.
        task["merge_route"].pop("pr_number")
    elif case == "route_pr_number_unusable":
        task["merge_route"]["pr_number"] = True
    elif case == "submission_pr_url_other_repo":
        # Same PR number in another repository: never this task's PR.
        task["review_submission"]["pr_url"] = f"https://github.com/alfloop-dev/other/pull/{STALL_PR}"
    elif case == "submission_pr_url_other_pr":
        task["review_submission"]["pr_url"] = f"https://github.com/{FAILED_CI_REPO}/pull/{STALL_PR + 1}"
    elif case == "submission_pr_url_missing":
        task["review_submission"].pop("pr_url")
    elif case == "task_pr_url_other_repo":
        task["pr_url"] = f"https://github.com/alfloop-dev/other/pull/{STALL_PR}"
    elif case == "task_repository_other":
        task["repository"] = "alfloop-dev/other"
    elif case == "submission_pr_number_missing":
        task["review_submission"].pop("pr_number")
    elif case == "submission_branch_other":
        task["review_submission"]["branch"] = f"task/{STALL_TASK_ID}-other"
    elif case == "submission_base_other":
        task["review_submission"]["base_branch"] = "main"

    changed, logged, _ = _run_stalled_advance(task, **kwargs)

    assert task["status"] == "review_approved"
    assert task["approved_head"] == STALL_HEAD
    assert task["merge_route"]["attempts"] == dispatch_engine.MERGE_ROUTE_MAX_ATTEMPTS
    assert dispatch_engine.MERGE_QUEUE_FAILED_CHECKS_RETURN_HEAD_FIELD not in task
    assert "has not merged after being enqueued repeatedly" in task["next"]
    assert [e["type"] for e in logged] == ["merge_route_stalled"]


@pytest.mark.parametrize(
    "case",
    [
        "busy_worker",
        "busy_unknown",
        "human_gate",
        "non_dispatchable",
        "production_gate",
        "helper_lease",
        "self_review",
        "submission_other_head",
        "submission_other_pr",
        "submission_missing",
        "reviewer_is_source_author",
        "submitter_unrecorded",
        "source_not_bound_to_head",
    ],
)
def test_proven_stall_is_not_returned_when_a_gate_holds(case: str) -> None:
    task = _stalled_approved_task()
    kwargs: dict = {}
    if case == "busy_worker":
        kwargs["busy_task_ids"] = {STALL_TASK_ID}
    elif case == "busy_unknown":
        kwargs["busy_task_ids"] = None
    elif case == "human_gate":
        task["gate_status"] = "pending_human_signoff"
    elif case == "non_dispatchable":
        task["non_dispatchable"] = True
    elif case == "production_gate":
        task["production_gate"] = "pending"
    elif case == "helper_lease":
        task["helper_execution_lease"] = {
            "claimed_by": "Codex2",
            "lease_expires_at": (datetime.now(UTC) + timedelta(hours=1)).isoformat(),
        }
    elif case == "self_review":
        task["reviewer"] = task["owner"]
    elif case == "submission_other_head":
        task["review_submission"]["remote_sha"] = "a" * 40
    elif case == "submission_other_pr":
        task["review_submission"]["pr_number"] = STALL_PR + 1
    elif case == "submission_missing":
        task.pop("review_submission")
    elif case == "reviewer_is_source_author":
        # Independence is the one review_source_block_reason rule, not owner != reviewer.
        task["review_submission"]["source_authors"] = ["Claude", "Codex"]
    elif case == "submitter_unrecorded":
        task["review_submission"].pop("submitted_by")
    elif case == "source_not_bound_to_head":
        task["review_submission"]["source_head"] = "a" * 40

    before = copy.deepcopy(task)
    changed, logged, parent_reads = _run_stalled_advance(task, **kwargs)

    assert task["status"] == "review_approved"
    assert task["approved_head"] == STALL_HEAD
    assert dispatch_engine.MERGE_QUEUE_FAILED_CHECKS_RETURN_HEAD_FIELD not in task
    if case in {"human_gate", "non_dispatchable", "production_gate"}:
        # An effective obligation now stops before even probing admission;
        # it is not an attempted merge route or a new stall advisory.
        assert changed is False and logged == [] and parent_reads == []
        assert task == before
    else:
        assert [e["type"] for e in logged] == ["merge_route_stalled"]


def test_proven_stall_cas_conflict_stays_closed_and_writes_no_marker() -> None:
    task = _stalled_approved_task()

    changed, logged, _ = _run_stalled_advance(task, commit_ok=False)

    assert changed is False
    assert dispatch_engine.MERGE_QUEUE_FAILED_CHECKS_RETURN_HEAD_FIELD not in task
    assert logged == []


def test_approved_pr_with_unfinished_dependency_is_not_admitted() -> None:
    """Merge admission shares the dependency gate: no enqueue, no count, no message."""
    task = _stalled_approved_task(depends_on=["T-UPSTREAM"])
    upstream = {"id": "T-UPSTREAM", "status": "in_progress", "depends_on": []}
    status = {"tasks": [task, upstream], "handoffs": []}
    before = dict(task["merge_route"])

    changed, logged, parent_reads = _run_stalled_advance(task, status=status)

    assert changed is False and logged == [] and parent_reads == []
    assert task["merge_route"] == before and "next" not in task

    upstream["status"] = "done"
    changed, logged, _ = _run_stalled_advance(task, status=status)

    assert changed is True and task["status"] == "in_progress"
    assert [e["type"] for e in logged] == ["ci_repair_requeued"]


# --- Preemption shares the dispatcher's worktree takeover judgement ----------
#
# A P0 card whose worktree lease kept being refused never reached a worker, yet
# `higher_priority_ready_task_exists` kept counting it as ready, so a clean P1
# finalize worker was ended again and again for a slot the P0 could not take.
# Judging the checkout by cleanliness alone left two holes: a clean checkout on
# the wrong branch looked repaired and kept ending the worker, and a task with
# no checkout never looked repaired once its submitted commit had arrived.
#
# These run the native loop -- `poll_workers`, `dispatch_ready_tasks`,
# `process_queue`, `prepare_worker_workspace` -- against real repositories.
# Every lease block is one the preparation itself recorded. Only the provider
# delivery, the process signals and the canonical board writer are stood in for.

TAKEOVER_TASK_ID = "P0-TAKEOVER-001"
TAKEOVER_BRANCH = f"task/{TAKEOVER_TASK_ID}"


def _takeover_task(**extra) -> dict:
    return {
        "id": TAKEOVER_TASK_ID,
        "status": "in_progress",
        "owner": "Codex2",
        "reviewer": "Antigravity7",
        "priority": "P0",
        "depends_on": [],
        **extra,
    }


_NATIVE_FLEET_TEMPLATE: tuple[Path, str, str] | None = None
_ROUTED_DOCS_TEMPLATE: tuple[Path, str, str] | None = None


def _rewrite_origin_url(repo: Path, old_origin: str, new_origin: str) -> None:
    cfg_path = repo / ".git" / "config"
    text = cfg_path.read_text(encoding="utf-8")
    assert old_origin in text, f"expected {old_origin!r} in {cfg_path}"
    cfg_path.write_text(text.replace(old_origin, new_origin), encoding="utf-8")


def _native_fleet_template() -> tuple[Path, str, str]:
    global _NATIVE_FLEET_TEMPLATE
    if _NATIVE_FLEET_TEMPLATE is None:
        tpl_root = Path(tempfile.mkdtemp(prefix="native-fleet-template-"))
        atexit.register(shutil.rmtree, tpl_root, ignore_errors=True)
        origin = tpl_root / "origin.git"
        author = tpl_root / "author"
        checkout = tpl_root / "checkout"
        _NativeFleet.git(tpl_root, "init", "--bare", "-b", "dev", str(origin))
        _NativeFleet.git(tpl_root, "clone", "--no-local", str(origin), str(author))
        _NativeFleet.git(author, "config", "user.name", "Test Runner")
        _NativeFleet.git(author, "config", "user.email", "test@example.invalid")
        _NativeFleet.git(author, "checkout", "-B", "dev")
        for name in ("worker-anchor-commit.md", "task-closeout-finalization.md"):
            skill = author / ".orchestrator" / "skills" / name
            skill.parent.mkdir(parents=True, exist_ok=True)
            skill.write_text(f"# {name}\n", encoding="utf-8")
        _NativeFleet.git(author, "add", ".orchestrator")
        (author / "README.md").write_text("base\n", encoding="utf-8")
        _NativeFleet.git(author, "add", "README.md")
        _NativeFleet.git(author, "commit", "-m", "write README.md")
        _NativeFleet.git(author, "push", "origin", "dev")
        _NativeFleet.git(tpl_root, "clone", "--no-local", "--branch", "dev", str(origin), str(checkout))
        _NativeFleet.git(checkout, "config", "user.name", "Test Runner")
        _NativeFleet.git(checkout, "config", "user.email", "test@example.invalid")
        base_sha = _NativeFleet.git(checkout, "rev-parse", "HEAD")
        _NATIVE_FLEET_TEMPLATE = (tpl_root, str(origin), base_sha)
    return _NATIVE_FLEET_TEMPLATE


class _NativeFleet:
    """One supervisor over an isolated origin, registry checkout and worktree root."""

    def __init__(self, tmp_path: Path, candidate: dict, *, slot_count: int = 1) -> None:
        self.root = tmp_path
        self.origin = tmp_path / "origin.git"
        self.checkout = tmp_path / "checkout"
        tpl_root, tpl_origin, base_sha = _native_fleet_template()
        shutil.copytree(tpl_root / "origin.git", self.origin)
        shutil.copytree(tpl_root / "checkout", self.checkout)
        _rewrite_origin_url(self.checkout, tpl_origin, str(self.origin))
        self.base = base_sha
        self._tpl_root = tpl_root
        self._tpl_origin = tpl_origin
        self._author_path: Path | None = None

        self.config = _preemption_config(slot_count=slot_count)
        self.config["agents"]["claude"]["worker_slots"] = ["claude_slot_1"]
        self.config["agents"]["claude_slot_1"] = {
            "id": "claude_slot_1",
            "display_name": "Claude",
            "provider": "claude",
            "dispatch_slot_for": "claude",
        }
        self.config["paths"] = {
            "status_file": str(tmp_path / "ai-status.json"),
            "activity_log": str(tmp_path / "activity.jsonl"),
            "event_queue": str(tmp_path / "events.jsonl"),
            "state_file": str(tmp_path / "state.json"),
        }
        self.config["branch_workflow"] = {"task_branch_prefix": "task/", "dev_branch": "dev"}
        self.config["coordination"] = {
            "repositories": {
                "pantheon": {"repo": None, "local_path": str(self.checkout), "default_branch": "dev"}
            }
        }
        self.config["worker_worktrees"] = {"root": str(tmp_path / "worktrees")}
        self.config["ready_dispatcher"]["helper_execution_lease"]["enabled"] = False
        self.config["supervisor"] = {"stall_after_seconds": 300}
        self.worktree = tmp_path / "worktrees" / "pantheon" / TAKEOVER_TASK_ID.lower()

        self.candidate = candidate
        self.tasks = [candidate]
        self.state: dict = {"workers": {}, "queue": {"events": {}}}
        self.terminated: list[int] = []
        self.launched: list[dict] = []
        self.board_reread_fails = False
        # Whether the launch's own agent gate runs unreplaced: pauses, pools,
        # provider readiness and slot occupancy as the fleet records them.
        self.native_agent_gate = False
        # What this tick's provider probe reports; the poll and the dispatcher
        # both act on it.
        self.provider_report: dict = {}
        self.dispatch_agents: list[str] | None = None
        self.save_board()

    @staticmethod
    def git(cwd: Path, *args: str, check: bool = True) -> str:
        return subprocess.run(
            ["git", *args], cwd=cwd, capture_output=True, text=True, check=check
        ).stdout.strip()

    def identify(self, repo: Path) -> None:
        self.git(repo, "config", "user.name", "Test Runner")
        self.git(repo, "config", "user.email", "test@example.invalid")

    def commit(self, repo: Path, name: str, text: str) -> str:
        (repo / name).write_text(text, encoding="utf-8")
        self.git(repo, "add", name)
        self.git(repo, "commit", "-m", f"write {name}")
        return self.git(repo, "rev-parse", "HEAD")

    def save_board(self) -> None:
        Path(self.config["paths"]["status_file"]).write_text(
            json.dumps({"tasks": self.tasks}), encoding="utf-8"
        )

    def occupy(self, agent: str) -> dict:
        """A healthy finalize worker holding one slot of `agent`."""
        agent_id = agent.lower()
        task_id = f"P1-FINALIZE-{agent.upper()}"
        now_iso = supervisor.utc_now()
        worker = {
            "run_id": f"run-{agent_id}-finalize",
            "task_id": task_id,
            "provider": self.config["agents"][agent_id]["provider"],
            "agent_id": f"{agent_id}_slot_1",
            "logical_agent_id": agent_id,
            "status": "running",
            "queue_event_id": f"evt-{agent_id}-finalize",
            "pid": 5000 + len(self.tasks),
            "last_event_at": now_iso,
            "last_heartbeat_at": now_iso,
            "request_snapshot": {"reason": REASON_OWNED_FINALIZE},
        }
        self.tasks.append(
            {
                "id": task_id,
                "status": "review_approved",
                "owner": agent,
                "reviewer": "Antigravity7",
                "priority": "P1",
                "depends_on": [],
                "approved_head": self.base,
            }
        )
        self.save_board()
        self.state["workers"][worker["run_id"]] = worker
        self.state["queue"]["events"][worker["queue_event_id"]] = {
            "status": "started",
            "run_id": worker["run_id"],
        }
        return worker

    @property
    def block(self) -> dict | None:
        return (self.state.get("worker_worktree_lease_blocks") or {}).get(
            supervisor.normalize_agent_id(TAKEOVER_TASK_ID)
        )

    def _brief_path(self, task_id: str) -> Path:
        return self.root / ".orchestrator" / "task-briefs" / f"{supervisor.normalize_agent_id(task_id)}.md"

    def _launch(self, _config, state, _report, request, *, queue_event_id, **_kwargs):
        run_id = f"run-takeover-{len(self.launched) + 1}"
        self.launched.append(
            {"task_id": request.task_id, "reason": request.reason, "metadata": dict(request.metadata)}
        )
        now_iso = supervisor.utc_now()
        state["workers"][run_id] = {
            "run_id": run_id,
            "task_id": request.task_id,
            "provider": request.provider,
            "agent_id": request.agent_id,
            "logical_agent_id": request.metadata["logical_agent_id"],
            "status": "running",
            "queue_event_id": queue_event_id,
            "pid": 9000 + len(self.launched),
            "last_event_at": now_iso,
            "last_heartbeat_at": now_iso,
            "request_snapshot": {"reason": request.reason},
        }
        return True, run_id, {"auto_delivered": True}

    def _native(self) -> ExitStack:
        review_head = (self.candidate.get("review_submission") or {}).get("remote_sha")
        stack = ExitStack()
        for name, replacement in {
            "load_approval_state": mock.Mock(return_value={"pending": [], "history": []}),
            "load_provider_report": mock.Mock(side_effect=lambda *_args, **_kwargs: self.provider_report),
            "pid_is_alive": mock.Mock(return_value=True),
            "detect_worker_failure": mock.Mock(return_value=None),
            # The finalize workers sit at a clean terminal checkpoint, so all
            # that protects them is whether a candidate can take their slot.
            "worker_worktree_is_clean": mock.Mock(return_value=True),
            "preserve_dead_worker_worktree": mock.Mock(),
            "terminate_worker_pid": mock.Mock(side_effect=self.terminated.append),
            **(
                {}
                if self.native_agent_gate
                else {"agent_auto_dispatch_block_reason": mock.Mock(return_value=None)}
            ),
            "sync_dispatched_task_status": mock.Mock(),
            "sync_preempted_task_status": mock.Mock(),
            "commit_canonical_task_transition": mock.Mock(return_value=True),
            "start_worker_for_request": mock.Mock(side_effect=self._launch),
        }.items():
            stack.enter_context(mock.patch.object(supervisor, name, replacement))
        # Briefs belong to this fleet, not to the repository running the test.
        stack.enter_context(mock.patch.object(common, "task_brief_path", side_effect=self._brief_path))
        stack.enter_context(mock.patch.object(dispatch_engine, "task_reality_reconcile_is_due", return_value=False))
        stack.enter_context(
            mock.patch.object(supervisor.runtime_ai_status, "resolve_task_sha", return_value=review_head)
        )
        stack.enter_context(
            mock.patch.object(supervisor.runtime_ai_status, "task_pr_ci_status", return_value=("OPEN", "success"))
        )
        # The finalize cards sit at their approved heads; asking for real would
        # fetch and query GitHub for this host's own repository.
        stack.enter_context(
            mock.patch.object(
                supervisor.runtime_ai_status,
                "resolve_task_checkout_sha",
                side_effect=lambda task, *_args, **_kwargs: task.get("approved_head"),
            )
        )
        return stack

    def poll(self) -> None:
        """The loop's first stage: poll the workers, then settle and prune the queue."""
        with self._native():
            self._poll_workers()
            supervisor.reconcile_queue_records(self.config, self.state)
            supervisor.prune_event_queue(self.config, self.state)

    def _poll_workers(self) -> None:
        if not self.board_reread_fails:
            supervisor.poll_workers(self.config, self.state)
            return
        # The poll has its task map; the board then stops being readable
        # for exactly as long as the preemption question is being answered.
        ask = supervisor.higher_priority_ready_task_exists
        board = Path(self.config["paths"]["status_file"])
        aside = board.with_name("ai-status.aside.json")

        def ask_without_board(*args, **kwargs):
            board.rename(aside)
            board.mkdir()
            try:
                return ask(*args, **kwargs)
            finally:
                board.rmdir()
                aside.rename(board)

        with mock.patch.object(
            supervisor, "higher_priority_ready_task_exists", side_effect=ask_without_board
        ) as asked:
            supervisor.poll_workers(self.config, self.state)
        assert asked.called

    def dispatch(self) -> None:
        """Queue and launch for the candidate's own agent, as one tick does."""
        agent = self.candidate["reviewer" if self.candidate["status"] == "review" else "owner"]
        agents = self.dispatch_agents or [agent.lower()]
        with self._native():
            supervisor.dispatch_ready_tasks(self.config, self.state, agent_ids_override=agents)
            supervisor.process_queue(self.config, self.state, {}, agent_ids_override=agents)

    def tick(self) -> None:
        self.poll()
        self.dispatch()

    @property
    def author(self) -> Path:
        if self._author_path is None:
            dest = self.root / "author"
            shutil.copytree(self._tpl_root / "author", dest)
            _rewrite_origin_url(dest, self._tpl_origin, str(self.origin))
            self._author_path = dest
        return self._author_path

    def index_bytes(self, tree: Path) -> bytes | None:
        dot_git = tree / ".git"
        if dot_git.is_dir():
            git_dir = dot_git
        elif dot_git.is_file():
            raw = dot_git.read_text(encoding="utf-8").strip()
            if not raw.startswith("gitdir:"):
                return None
            target = Path(raw.split(":", 1)[1].strip())
            git_dir = target if target.is_absolute() else (tree / target).resolve()
        else:
            return None
        index = git_dir / "index"
        return index.read_bytes() if index.exists() else None

    def footprint(self) -> tuple:
        """Everything a read-only question must leave as it found it.

        The index files are read first and every later Git read runs without
        optional locks: a plain status refreshes the index, so it would repair
        exactly the write this is meant to catch.
        """
        trees = [self.checkout] + ([self.worktree] if self.worktree.exists() else [])
        indexes = tuple(self.index_bytes(tree) for tree in trees)
        with mock.patch.dict("os.environ", {"GIT_OPTIONAL_LOCKS": "0"}):
            return (
                indexes,
                self.git(self.checkout, "for-each-ref"),
                self.git(self.checkout, "worktree", "list", "--porcelain"),
                self.git(self.checkout, "config", "--list", "--local"),
                worker_workspace.compute_worktree_state_identity(self.worktree),
                self.git(self.worktree, "status", "--porcelain=v2", "--branch") if self.worktree.exists() else None,
            )

    def git_lock(self, name: str) -> Path:
        """Where Git itself would take the lock on `name` in the registry checkout."""
        return Path(self.git(self.checkout, "rev-parse", "--path-format=absolute", "--git-path", f"{name}.lock"))


def _wrong_branch(fleet: _NativeFleet):
    """A clean checkout at the task's path, on a branch that is not the task's."""
    fleet.git(fleet.checkout, "worktree", "add", "-b", "task/SOMEONE-ELSE", str(fleet.worktree), "origin/dev")
    return "wrong_branch", lambda: fleet.git(fleet.worktree, "switch", "-c", TAKEOVER_BRANCH)


def _submitted_commit_missing(fleet: _NativeFleet):
    """No checkout yet, and the submitted commit has not reached this repository."""
    fleet.git(fleet.author, "switch", "-c", TAKEOVER_BRANCH)
    head = fleet.commit(fleet.author, "submitted.txt", "submitted\n")
    fleet.git(fleet.author, "push", "origin", TAKEOVER_BRANCH)
    fleet.candidate.update(
        {
            "status": "review",
            "owner": "Antigravity7",
            "reviewer": "Codex2",
            "review_submission": {
                "pr_number": 4200,
                "remote_sha": head,
                **_source_evidence(head, "Antigravity7"),
            },
        }
    )
    fleet.save_board()
    return "review_head_unavailable", lambda: fleet.git(
        fleet.checkout, "fetch", "origin", f"+refs/heads/{TAKEOVER_BRANCH}:refs/remotes/origin/{TAKEOVER_BRANCH}"
    )


def _uncommitted_work(fleet: _NativeFleet):
    fleet.git(fleet.checkout, "worktree", "add", "-b", TAKEOVER_BRANCH, str(fleet.worktree), "origin/dev")
    (fleet.worktree / "wip.py").write_text("x = 1\n", encoding="utf-8")
    return "skipped_dirty_worktree", lambda: fleet.commit(fleet.worktree, "wip.py", "x = 1\n")


def _unfinished_git_operation(fleet: _NativeFleet):
    fleet.git(fleet.checkout, "worktree", "add", "-b", TAKEOVER_BRANCH, str(fleet.worktree), "origin/dev")
    fleet.commit(fleet.worktree, "ours.txt", "ours\n")
    fleet.git(fleet.worktree, "switch", "-c", "task/INCOMING", "origin/dev")
    fleet.commit(fleet.worktree, "theirs.txt", "theirs\n")
    fleet.git(fleet.worktree, "switch", TAKEOVER_BRANCH)
    fleet.git(fleet.worktree, "merge", "--no-ff", "--no-commit", "task/INCOMING")
    return "unresolved_git_operation", lambda: fleet.git(fleet.worktree, "commit", "--no-edit")


def _leftover_head_lock(fleet: _NativeFleet):
    """Detached at the branch's own commit, so reattaching moves no file -- but writes HEAD."""
    fleet.git(fleet.checkout, "worktree", "add", "-b", TAKEOVER_BRANCH, str(fleet.worktree), "origin/dev")
    fleet.git(fleet.worktree, "checkout", "--detach")
    lock = Path(fleet.git(fleet.worktree, "rev-parse", "--absolute-git-dir")) / "HEAD.lock"
    lock.touch()
    # A plain unlink: it raises if anything but this repair removed the lock.
    return "git_lock_held: HEAD.lock", lock.unlink


@pytest.mark.parametrize(
    "obstruct",
    [_wrong_branch, _submitted_commit_missing, _uncommitted_work, _unfinished_git_operation, _leftover_head_lock],
)
def test_a_refused_lease_never_ends_a_worker_and_a_repaired_one_ends_exactly_one(tmp_path: Path, obstruct) -> None:
    fleet = _NativeFleet(tmp_path, _takeover_task())
    expected_refusal, repair = obstruct(fleet)
    role = "reviewer" if fleet.candidate["status"] == "review" else "owner"
    untouched = fleet.footprint()

    # With the slot free, the native dispatcher hands the P0 out and the real
    # preparation refuses it. That refusal is the only source of the block.
    fleet.dispatch()
    assert fleet.launched == []
    assert fleet.block is not None
    assert fleet.block["refresh_status"].startswith(expected_refusal)
    assert fleet.block["dispatch_signature"]

    workers = [fleet.occupy("Codex2"), fleet.occupy("Claude")]

    def still_refused() -> None:
        fleet.tick()
        assert fleet.terminated == []
        assert [worker["status"] for worker in workers] == ["running", "running"]
        assert fleet.launched == []

    # Round one: inside the retry window.
    still_refused()
    # Round two: the retry time has passed, which repairs nothing.
    fleet.block["last_at"] = (datetime.now(UTC) - timedelta(hours=3)).strftime("%Y-%m-%dT%H:%M:%SZ")
    still_refused()
    # Round three: reassigned to another full agent, whose worker is as safe.
    fleet.candidate[role] = "Claude"
    fleet.save_board()
    still_refused()
    assert fleet.footprint() == untouched

    # The obstruction is removed; nobody touches the block, the retry clock or
    # the running workers.
    repair()
    assert fleet.block is not None
    fleet.tick()
    assert fleet.terminated == [workers[1]["pid"]]
    assert [worker["status"] for worker in workers] == ["running", "superseded"]

    # The freed slot is actually taken: the right checkout, under a lease.
    assert len(fleet.launched) == 1
    lease = fleet.state["worker_worktrees"]["leases"][TAKEOVER_TASK_ID]
    assert fleet.launched[0]["metadata"]["workspace_path"] == lease["path"] == str(fleet.worktree)
    assert lease["last_target_agent"] == "Claude"
    assert fleet.block is None
    if role == "reviewer":
        assert fleet.git(fleet.worktree, "rev-parse", "HEAD") == fleet.candidate["review_submission"]["remote_sha"]
        assert lease["base_relation"] == "review_head_pinned"
    else:
        assert fleet.git(fleet.worktree, "symbolic-ref", "--short", "HEAD") == TAKEOVER_BRANCH

    # Being served, it is not a reason to end anyone else.
    fleet.tick()
    assert fleet.terminated == [workers[1]["pid"]]
    assert len(fleet.launched) == 1


@pytest.mark.parametrize("obstruct", [_wrong_branch, _submitted_commit_missing])
def test_a_candidate_is_confirmed_before_the_first_worker_is_ended(tmp_path: Path, obstruct) -> None:
    """No refusal is on record yet, so only asking can spare the first worker."""
    fleet = _NativeFleet(tmp_path, _takeover_task())
    _refusal, repair = obstruct(fleet)
    worker = fleet.occupy("Codex2")
    assert fleet.block is None

    fleet.tick()
    assert fleet.terminated == []

    repair()
    fleet.tick()
    assert fleet.terminated == [worker["pid"]]
    assert len(fleet.launched) == 1


def _no_worktree_root(fleet: _NativeFleet):
    configured = fleet.config.pop("worker_worktrees")
    return lambda: fleet.config.update(worker_worktrees=configured)


def _conflicting_local_branch(fleet: _NativeFleet):
    """`task/X/wip` makes `task/X` impossible to create; its work is kept."""
    fleet.git(fleet.checkout, "branch", f"{TAKEOVER_BRANCH}/wip", "origin/dev")
    return lambda: fleet.git(fleet.checkout, "branch", "-m", f"{TAKEOVER_BRANCH}/wip", "kept/wip")


def _unreadable_board(fleet: _NativeFleet):
    fleet.board_reread_fails = True
    return lambda: setattr(fleet, "board_reread_fails", False)


@pytest.mark.parametrize("obstruct", [_no_worktree_root, _conflicting_local_branch, _unreadable_board])
def test_a_refusal_nothing_records_still_never_ends_a_worker(tmp_path: Path, obstruct) -> None:
    """No block the next poll could read decides these; asking does.

    A missing worktree root is refused before any checkout is named, so nothing
    is recorded. A refused creation is recorded, but the block is read only as
    "not verified repaired" -- the live answer is what spares the worker.
    """
    fleet = _NativeFleet(tmp_path, _takeover_task())
    repair = obstruct(fleet)
    untouched = fleet.footprint()

    if obstruct is not _unreadable_board:
        for _round in range(2):
            fleet.dispatch()
            assert fleet.launched == []
            assert (fleet.block is not None) == (obstruct is _conflicting_local_branch)
        if obstruct is _conflicting_local_branch:
            assert "branch_ref_conflict" in fleet.block["refresh_status"]
            assert fleet.block["dispatch_signature"]

    workers = [fleet.occupy("Codex2"), fleet.occupy("Claude")]
    for owner in ("Codex2", "Codex2", "Claude"):
        fleet.candidate["owner"] = owner
        fleet.save_board()
        fleet.tick()
        assert fleet.terminated == []
        assert [worker["status"] for worker in workers] == ["running", "running"]
        assert fleet.launched == []
    assert fleet.footprint() == untouched

    repair()
    for _round in range(2):
        fleet.tick()
        assert fleet.terminated == [workers[1]["pid"]]
        assert len(fleet.launched) == 1
    assert [worker["status"] for worker in workers] == ["running", "superseded"]
    lease = fleet.state["worker_worktrees"]["leases"][TAKEOVER_TASK_ID]
    assert fleet.launched[0]["metadata"]["workspace_path"] == lease["path"] == str(fleet.worktree)
    assert fleet.git(fleet.worktree, "symbolic-ref", "--short", "HEAD") == TAKEOVER_BRANCH


def _leftover_config_lock(fleet: _NativeFleet):
    """The first checkout in a repository turns per-worktree config on in the shared file."""
    assert fleet.git(fleet.checkout, "config", "--get", "extensions.worktreeConfig", check=False) == ""
    lock = fleet.git_lock("config")
    lock.touch()
    return "git_lock_held: config.lock", lock.unlink


def _leftover_branch_lock_behind_base(fleet: _NativeFleet):
    """A local task branch behind dev is fast-forwarded, which writes its ref."""
    fleet.git(fleet.checkout, "branch", TAKEOVER_BRANCH, "origin/dev")
    fleet.commit(fleet.author, "advanced.txt", "advanced\n")
    fleet.git(fleet.author, "push", "origin", "dev")
    fleet.git(fleet.checkout, "fetch", "origin")
    lock = fleet.git_lock(f"refs/heads/{TAKEOVER_BRANCH}")
    lock.touch()
    return f"git_lock_held: refs/heads/{TAKEOVER_BRANCH}.lock", lock.unlink


@pytest.mark.parametrize("obstruct", [_leftover_config_lock, _leftover_branch_lock_behind_base])
def test_a_lock_the_takeover_must_write_through_keeps_the_worker_until_removed(tmp_path: Path, obstruct) -> None:
    """Creation and refresh refuse a lock left by a dead Git; so does asking.

    The question used to check the shared config lock only for a checkout
    started from a remote-tracking branch, and the branch lock only when the
    commit moved -- while the sparse exclusion and the fast-forward still took
    them. Each ended the finalize worker for a P0 that then never launched.
    """
    fleet = _NativeFleet(tmp_path, _takeover_task())
    expected_refusal, repair = obstruct(fleet)

    fleet.dispatch()
    assert fleet.launched == []
    assert fleet.block is not None
    assert expected_refusal in fleet.block["refresh_status"]

    worker = fleet.occupy("Codex2")
    untouched = fleet.footprint()
    for _round in range(2):
        fleet.tick()
        assert fleet.terminated == []
        assert worker["status"] == "running"
        assert fleet.launched == []
        assert expected_refusal in fleet.block["refresh_status"]
    # The retry time passing repairs nothing either.
    fleet.block["last_at"] = (datetime.now(UTC) - timedelta(hours=3)).strftime("%Y-%m-%dT%H:%M:%SZ")
    fleet.tick()
    assert fleet.terminated == []
    assert fleet.footprint() == untouched

    repair()
    for _round in range(2):
        fleet.tick()
        assert fleet.terminated == [worker["pid"]]
        assert len(fleet.launched) == 1
    assert worker["status"] == "superseded"
    lease = fleet.state["worker_worktrees"]["leases"][TAKEOVER_TASK_ID]
    assert fleet.launched[0]["metadata"]["workspace_path"] == lease["path"] == str(fleet.worktree)
    assert fleet.git(fleet.worktree, "symbolic-ref", "--short", "HEAD") == TAKEOVER_BRANCH
    assert fleet.git(fleet.worktree, "rev-parse", "HEAD") == fleet.git(fleet.checkout, "rev-parse", "origin/dev")
    assert fleet.block is None


def _config_lock_after_worktree_config(fleet: _NativeFleet) -> Path:
    """Per-worktree config is already on: a new checkout's sparse settings stay its own."""
    fleet.git(fleet.checkout, "config", "extensions.worktreeConfig", "true")
    return fleet.git_lock("config")


def _branch_lock_at_base(fleet: _NativeFleet) -> Path:
    """The local task branch already sits on dev: nothing fast-forwards it."""
    fleet.git(fleet.checkout, "branch", TAKEOVER_BRANCH, "origin/dev")
    return fleet.git_lock(f"refs/heads/{TAKEOVER_BRANCH}")


@pytest.mark.parametrize("unneeded_lock", [_config_lock_after_worktree_config, _branch_lock_at_base])
def test_a_lock_the_takeover_never_writes_does_not_hold_it_back(tmp_path: Path, unneeded_lock) -> None:
    fleet = _NativeFleet(tmp_path, _takeover_task())
    lock = unneeded_lock(fleet)
    lock.touch()
    worker = fleet.occupy("Codex2")

    for _round in range(2):
        fleet.tick()
        assert fleet.terminated == [worker["pid"]]
        assert len(fleet.launched) == 1
    lease = fleet.state["worker_worktrees"]["leases"][TAKEOVER_TASK_ID]
    assert fleet.launched[0]["metadata"]["workspace_path"] == lease["path"] == str(fleet.worktree)
    assert fleet.git(fleet.worktree, "symbolic-ref", "--short", "HEAD") == TAKEOVER_BRANCH
    assert fleet.git(fleet.worktree, "rev-parse", "HEAD") == fleet.base
    assert lock.exists()


def test_asking_about_a_checkout_leaves_its_index_unwritten(tmp_path: Path) -> None:
    """A moved mtime alone makes a plain `git status` rewrite the index.

    Nothing runs status before the bytes are read: that would refresh the
    index itself and hide the write being looked for.
    """
    fleet = _NativeFleet(tmp_path, _takeover_task())
    fleet.git(fleet.checkout, "worktree", "add", "-b", TAKEOVER_BRANCH, str(fleet.worktree), "origin/dev")
    readme = fleet.worktree / "README.md"
    later = readme.stat().st_mtime + 120
    os.utime(readme, (later, later))
    before = fleet.index_bytes(fleet.worktree)

    with (
        fleet._native(),
        mock.patch.object(common, "write_task_brief", side_effect=AssertionError("read-only probe generated context")),
    ):
        refusal = dispatch_engine.takeover_readiness(
            fleet.config, fleet.state, "Codex2", fleet.candidate, REASON_OWNED_IN_PROGRESS
        ).lease_refusal

    assert refusal is None
    assert fleet.index_bytes(fleet.worktree) == before
    assert "GIT_OPTIONAL_LOCKS" not in os.environ


def test_a_wake_the_prune_drops_as_stale_neither_serves_nor_occupies(tmp_path: Path) -> None:
    """Queued for one agent, then reassigned before it launched.

    It is not an orphan yet, but the prune that runs before the next dispatch
    completes it as stale. Counting it as a held slot ended a healthy P1 while
    the agent still had room for the P0.
    """
    fleet = _NativeFleet(tmp_path, _takeover_task(), slot_count=2)
    other = _takeover_task(id="P2-REASSIGNED-001", priority="P2")
    fleet.tasks = [other]
    fleet.save_board()
    with fleet._native():
        supervisor.dispatch_ready_tasks(fleet.config, fleet.state, agent_ids_override=["codex2"])
    [queued] = supervisor.load_event_queue(fleet.config)
    assert queued["task_id"] == other["id"]

    other["owner"] = "Claude"
    fleet.tasks = [fleet.candidate, other]
    fleet.save_board()
    worker = fleet.occupy("Codex2")
    task_map = supervisor.task_index_from_status(fleet.config, supervisor.load_status(fleet.config))
    record = fleet.state["queue"]["events"].get(queued["event_id"], {})
    assert not supervisor.queue_event_is_orphaned(fleet.config, queued, record, [])
    assert supervisor.stale_dispatch_skip_message(fleet.config, queued, task_map)

    for _round in range(2):
        fleet.tick()
        assert fleet.terminated == []
        assert worker["status"] == "running"
        assert len(fleet.launched) == 1
    assert fleet.launched[0]["reason"] == REASON_OWNED_IN_PROGRESS
    lease = fleet.state["worker_worktrees"]["leases"][TAKEOVER_TASK_ID]
    assert fleet.launched[0]["metadata"]["workspace_path"] == lease["path"] == str(fleet.worktree)
    assert [event["task_id"] for event in supervisor.load_event_queue(fleet.config)] != [other["id"]]


def test_an_orphaned_event_neither_serves_nor_occupies_and_ends_no_worker(tmp_path: Path) -> None:
    """A workerless hour-old wake the prune drops is no capacity of anyone's.

    Counting it as a held slot while not counting it as serving the P0 ended a
    healthy P1 for a slot that was already free.
    """
    fleet = _NativeFleet(tmp_path, _takeover_task(), slot_count=2)
    worker = fleet.occupy("Codex2")
    stale = {
        "event_id": "evt-orphan",
        "event_key": "orphan-key",
        "created_at": (datetime.now(UTC) - timedelta(hours=1)).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "target_agent": "codex2",
        "target_display_name": "Codex2",
        "provider": "codex",
        "task_id": TAKEOVER_TASK_ID,
        "reason": "owned_in_progress_dispatch",
        "message": "wake",
    }
    supervisor.enqueue_event(fleet.config, stale)
    record = fleet.state["queue"]["events"].get("evt-orphan", {})
    assert supervisor.queue_event_is_orphaned(fleet.config, stale, record, [])

    for _round in range(2):
        fleet.tick()
        assert fleet.terminated == []
        assert worker["status"] == "running"
        assert len(fleet.launched) == 1
    lease = fleet.state["worker_worktrees"]["leases"][TAKEOVER_TASK_ID]
    assert fleet.launched[0]["metadata"]["workspace_path"] == lease["path"] == str(fleet.worktree)


def test_the_slot_freed_for_a_takeable_card_goes_to_it_not_to_a_refused_one_ahead(tmp_path: Path) -> None:
    """Preemption and selection give the same answer about the same two cards.

    The refused card is first on the board and has no block on record yet. The
    worker is ended because the second can take over; the slot must then go to
    the second, the same round, while the first's conflicting branch is kept.
    """
    fleet = _NativeFleet(tmp_path, _takeover_task())
    _conflicting_local_branch(fleet)
    healthy_id = "P0-TAKEOVER-002"
    fleet.tasks.append(_takeover_task(id=healthy_id))
    fleet.save_board()
    worker = fleet.occupy("Codex2")
    assert [task["id"] for task in fleet.tasks] == [TAKEOVER_TASK_ID, healthy_id, worker["task_id"]]
    assert fleet.block is None
    wip = f"refs/heads/{TAKEOVER_BRANCH}/wip"
    kept = fleet.git(fleet.checkout, "rev-parse", "--verify", wip)

    fleet.tick()
    assert fleet.terminated == [worker["pid"]]
    assert worker["status"] == "superseded"
    assert len(fleet.launched) == 1
    leases = fleet.state["worker_worktrees"]["leases"]
    assert set(leases) == {healthy_id}
    healthy_tree = tmp_path / "worktrees" / "pantheon" / healthy_id.lower()
    assert fleet.launched[0]["metadata"]["workspace_path"] == leases[healthy_id]["path"] == str(healthy_tree)
    assert fleet.git(healthy_tree, "symbolic-ref", "--short", "HEAD") == f"task/{healthy_id}"

    # Served and at the same rank as the refused card: nothing more to end,
    # nothing more to launch, and the conflicting work is still where it was.
    fleet.tick()
    assert fleet.terminated == [worker["pid"]]
    assert len(fleet.launched) == 1
    assert fleet.git(fleet.checkout, "rev-parse", "--verify", wip) == kept
    assert not fleet.worktree.exists()


@pytest.mark.parametrize("delivery", ["running", "queued"])
def test_a_candidate_its_helper_already_serves_does_not_end_the_owners_worker(tmp_path: Path, delivery) -> None:
    """Served is fleet-wide, as in dispatch; only capacity belongs to one agent."""
    claim = {
        "claimed_by": "Claude",
        "generation": 1,
        "lease_expires_at": (datetime.now(UTC) + timedelta(hours=1)).strftime("%Y-%m-%dT%H:%M:%SZ"),
    }
    fleet = _NativeFleet(tmp_path, _takeover_task(helper_execution_lease=claim))
    fleet.git(fleet.checkout, "worktree", "add", "-b", TAKEOVER_BRANCH, str(fleet.worktree), "origin/dev")
    owner_worker = fleet.occupy("Codex2")
    now_iso = supervisor.utc_now()
    if delivery == "running":
        fleet.state["workers"]["run-helper"] = {
            "run_id": "run-helper",
            "task_id": TAKEOVER_TASK_ID,
            "provider": "claude",
            "agent_id": "claude_slot_1",
            "logical_agent_id": "claude",
            "status": "running",
            "queue_event_id": "evt-helper",
            "pid": 7000,
            "last_event_at": now_iso,
            "last_heartbeat_at": now_iso,
            "request_snapshot": {"reason": REASON_HELPER_CLAIM},
        }
        fleet.state["queue"]["events"]["evt-helper"] = {"status": "started", "run_id": "run-helper"}
    else:
        supervisor.enqueue_event(
            fleet.config,
            {
                "event_id": "evt-helper",
                "event_key": "helper-key",
                "created_at": now_iso,
                "target_agent": "claude",
                "target_display_name": "Claude",
                "provider": "claude",
                "task_id": TAKEOVER_TASK_ID,
                "reason": REASON_HELPER_CLAIM,
                "message": "help",
                # The queue prune keeps a helper wake only while it carries the
                # claim it was queued under.
                "metadata": {"task": dict(fleet.candidate)},
            },
        )

    for _round in range(3):
        fleet.tick()
        assert fleet.terminated == []
        assert owner_worker["status"] == "running"
        assert fleet.launched == []

    # The helper is gone and nobody serves the P0: now it needs its owner.
    if delivery == "running":
        fleet.state["workers"]["run-helper"]["status"] = "completed"
    fleet.state["queue"]["events"]["evt-helper"] = {"status": "completed"}
    del fleet.candidate["helper_execution_lease"]
    fleet.save_board()
    for _round in range(2):
        fleet.tick()
        assert fleet.terminated == [owner_worker["pid"]]
        assert len(fleet.launched) == 1


def test_a_task_without_any_checkout_or_branch_still_preempts(tmp_path: Path) -> None:
    fleet = _NativeFleet(tmp_path, _takeover_task())
    worker = fleet.occupy("Codex2")

    fleet.tick()

    assert fleet.terminated == [worker["pid"]]
    assert fleet.git(fleet.worktree, "rev-parse", "HEAD") == fleet.base
    assert fleet.git(fleet.worktree, "symbolic-ref", "--short", "HEAD") == TAKEOVER_BRANCH


def test_a_detached_checkout_left_by_a_reviewer_is_takeable(tmp_path: Path) -> None:
    """Detached at a commit the task branch contains: preparation reattaches it."""
    fleet = _NativeFleet(tmp_path, _takeover_task())
    fleet.git(fleet.checkout, "worktree", "add", "-b", TAKEOVER_BRANCH, str(fleet.worktree), "origin/dev")
    reviewed = fleet.commit(fleet.worktree, "reviewed.txt", "reviewed\n")
    later = fleet.commit(fleet.worktree, "later.txt", "later\n")
    fleet.git(fleet.worktree, "checkout", "--detach", reviewed)
    worker = fleet.occupy("Codex2")

    fleet.tick()

    assert fleet.terminated == [worker["pid"]]
    assert len(fleet.launched) == 1
    assert fleet.git(fleet.worktree, "symbolic-ref", "--short", "HEAD") == TAKEOVER_BRANCH
    assert fleet.git(fleet.worktree, "rev-parse", "HEAD") == later


def test_a_free_slot_takes_a_healthy_candidate_without_ending_a_worker(tmp_path: Path) -> None:
    fleet = _NativeFleet(tmp_path, _takeover_task(), slot_count=2)
    worker = fleet.occupy("Codex2")

    for _round in range(2):
        fleet.tick()

    assert fleet.terminated == []
    assert worker["status"] == "running"
    assert len(fleet.launched) == 1


def test_an_unreadable_candidate_neither_ends_a_worker_nor_breaks_the_poll(tmp_path: Path) -> None:
    fleet = _NativeFleet(tmp_path, _takeover_task())
    worker = fleet.occupy("Codex2")

    with mock.patch.object(
        worker_workspace, "_capacity_sidecar_authority_refusal", side_effect=PermissionError("archive unreadable")
    ):
        fleet.tick()
    assert fleet.terminated == []
    assert worker["status"] == "running"

    fleet.tick()
    assert fleet.terminated == [worker["pid"]]


def _open_events(fleet: _NativeFleet) -> list[dict]:
    records = fleet.state["queue"]["events"]
    return [
        event
        for event in supervisor.load_event_queue(fleet.config)
        if records.get(event["event_id"], {}).get("status") not in {"completed", "failed"}
    ]


def test_a_queued_retry_its_lease_refuses_holds_no_slot_and_ends_no_worker(tmp_path: Path) -> None:
    """The launch marks a refused preparation failed and leases nothing.

    The refused P0's retry is queued and not yet launched when a healthy P0
    for the same agent appears. One slot is held by the P1, the other only by a
    wake that cannot take it, so the healthy card fits without ending anyone.
    """
    fleet = _NativeFleet(tmp_path, _takeover_task(), slot_count=2)
    fleet.native_agent_gate = True
    _uncommitted_work(fleet)
    fleet.dispatch()
    assert fleet.launched == []
    assert fleet.block["refresh_status"].startswith("skipped_dirty_worktree")
    fleet.block["last_at"] = (datetime.now(UTC) - timedelta(hours=3)).strftime("%Y-%m-%dT%H:%M:%SZ")
    worker = fleet.occupy("Codex2")
    fleet.poll()
    assert fleet.terminated == []
    with fleet._native():
        supervisor.dispatch_ready_tasks(fleet.config, fleet.state, agent_ids_override=["codex2"])
    [retry] = _open_events(fleet)
    assert retry["task_id"] == TAKEOVER_TASK_ID
    assert not any(
        other.get("queue_event_id") == retry["event_id"] for other in fleet.state["workers"].values()
    )

    healthy_id = "P0-TAKEOVER-002"
    fleet.tasks.append(_takeover_task(id=healthy_id))
    fleet.save_board()
    for _round in range(2):
        fleet.tick()
        assert fleet.terminated == []
        assert worker["status"] == "running"
    assert [launch["task_id"] for launch in fleet.launched] == [healthy_id]
    leases = fleet.state["worker_worktrees"]["leases"]
    healthy_tree = tmp_path / "worktrees" / "pantheon" / healthy_id.lower()
    assert fleet.launched[0]["metadata"]["workspace_path"] == leases[healthy_id]["path"] == str(healthy_tree)
    # The refused card kept its work and was never launched twice.
    assert (fleet.worktree / "wip.py").read_text(encoding="utf-8") == "x = 1\n"
    assert TAKEOVER_TASK_ID not in leases


def test_a_base_merge_a_moved_mtime_alone_does_not_hold_up_ends_one_worker(tmp_path: Path) -> None:
    """The checkout only looks stale to an index nobody refreshed."""
    fleet = _NativeFleet(tmp_path, _takeover_task())
    fleet.git(fleet.checkout, "worktree", "add", "-b", TAKEOVER_BRANCH, str(fleet.worktree), "origin/dev")
    advanced = fleet.commit(fleet.author, "README.md", "advanced\n")
    fleet.git(fleet.author, "push", "origin", "dev")
    fleet.git(fleet.checkout, "fetch", "origin")
    readme = fleet.worktree / "README.md"
    later = readme.stat().st_mtime + 120
    os.utime(readme, (later, later))
    before = fleet.index_bytes(fleet.worktree)
    worker = fleet.occupy("Codex2")

    with fleet._native():
        refusal = dispatch_engine.takeover_readiness(
            fleet.config, fleet.state, "Codex2", fleet.candidate, REASON_OWNED_IN_PROGRESS
        ).lease_refusal
    assert refusal is None
    assert fleet.index_bytes(fleet.worktree) == before

    for _round in range(2):
        fleet.tick()
        assert fleet.terminated == [worker["pid"]]
        assert len(fleet.launched) == 1
    assert fleet.git(fleet.worktree, "rev-parse", "HEAD") == advanced
    assert fleet.git(fleet.worktree, "symbolic-ref", "--short", "HEAD") == TAKEOVER_BRANCH


def test_a_tracking_ref_without_its_remote_ends_no_worker(tmp_path: Path) -> None:
    """The launch refuses `missing_origin_remote` before it fetches; so does asking."""
    fleet = _NativeFleet(tmp_path, _takeover_task())
    fleet.git(fleet.checkout, "config", "--remove-section", "remote.origin")
    assert fleet.git(fleet.checkout, "rev-parse", "refs/remotes/origin/dev") == fleet.base
    worker = fleet.occupy("Codex2")

    for _round in range(3):
        fleet.tick()
        assert fleet.terminated == []
        assert worker["status"] == "running"
        assert fleet.launched == []

    fleet.git(fleet.checkout, "remote", "add", "origin", str(fleet.origin))
    for _round in range(2):
        fleet.tick()
        assert fleet.terminated == [worker["pid"]]
        assert len(fleet.launched) == 1
    lease = fleet.state["worker_worktrees"]["leases"][TAKEOVER_TASK_ID]
    assert fleet.launched[0]["metadata"]["workspace_path"] == lease["path"] == str(fleet.worktree)


@pytest.mark.parametrize("obstruction", ["context_protected", "origin_url_missing", "invalid_branch", "dispatcher_disabled"])
def test_native_takeover_checks_launch_requirements_before_ending_work(tmp_path: Path, obstruction: str) -> None:
    fleet = _NativeFleet(tmp_path, _takeover_task())
    fleet.native_agent_gate = True
    if obstruction == "context_protected":
        fleet.candidate["protected_paths"] = ["AI_COLLABORATION_GUIDE.md"]
        def repair():
            fleet.candidate.pop("protected_paths")
    elif obstruction == "origin_url_missing":
        fleet.git(fleet.checkout, "config", "--unset-all", "remote.origin.url")
        assert "origin" in fleet.git(fleet.checkout, "remote").splitlines()
        def repair():
            fleet.git(fleet.checkout, "config", "remote.origin.url", str(fleet.origin))
    elif obstruction == "invalid_branch":
        fleet.candidate["branch"] = "task/.hidden"
        def repair():
            fleet.candidate.pop("branch")
    else:
        fleet.config["ready_dispatcher"]["enabled"] = False
        def repair():
            fleet.config["ready_dispatcher"].update(enabled=True)
    fleet.save_board()
    worker = fleet.occupy("Codex2")
    before = fleet.footprint()
    for _round in range(3):
        fleet.tick()
    assert fleet.terminated == []
    assert worker["status"] == "running"
    assert fleet.launched == []
    assert fleet.footprint() == before

    repair()
    fleet.save_board()
    for _round in range(2):
        fleet.tick()
    assert fleet.terminated == [worker["pid"]]
    assert len(fleet.launched) == 1
    lease = fleet.state["worker_worktrees"]["leases"][TAKEOVER_TASK_ID]
    assert fleet.launched[0]["metadata"]["workspace_path"] == lease["path"] == str(fleet.worktree)


@pytest.mark.parametrize("helper_enabled,owner_busy", [(True, True), (False, True), (True, False), (False, False)])
def test_native_unheld_helper_claim_never_yields_twice_or_for_disabled_help(
    tmp_path: Path, helper_enabled: bool, owner_busy: bool
) -> None:
    claim = {
        "claimed_by": "Claude", "generation": 1,
        "lease_expires_at": (datetime.now(UTC) + timedelta(hours=1)).isoformat(),
    }
    fleet = _NativeFleet(tmp_path, _takeover_task(helper_execution_lease=claim))
    fleet.native_agent_gate = True
    fleet.dispatch_agents = ["codex2", "claude"]
    fleet.config["ready_dispatcher"]["helper_execution_lease"]["enabled"] = helper_enabled
    helper_worker = fleet.occupy("Claude")
    owner_worker = fleet.occupy("Codex2") if owner_busy else None
    for _round in range(2):
        fleet.tick()
    assert len(fleet.terminated) == int(owner_busy)
    assert len(fleet.launched) == 1
    assert helper_worker["status"] == "running" or helper_enabled
    if not helper_enabled:
        assert helper_worker["status"] == "running"
    if owner_worker is not None:
        assert sum(w["status"] == "superseded" for w in (helper_worker, owner_worker)) == 1
    lease = fleet.state["worker_worktrees"]["leases"][TAKEOVER_TASK_ID]
    assert fleet.launched[0]["metadata"]["workspace_path"] == lease["path"] == str(fleet.worktree)


def test_native_disabled_second_slot_is_not_spare_capacity(tmp_path: Path) -> None:
    fleet = _NativeFleet(tmp_path, _takeover_task(), slot_count=2)
    fleet.native_agent_gate = True
    fleet.config["agents"]["codex2_slot_2"]["disabled"] = True
    worker = fleet.occupy("Codex2")
    with fleet._native():
        assert supervisor.select_dispatch_agent_id(fleet.config, fleet.state, "codex2", supervisor.active_worker_statuses(fleet.config), {}) is None
    for _round in range(2):
        fleet.tick()
    assert fleet.terminated == [worker["pid"]]
    assert len(fleet.launched) == 1
    lease = fleet.state["worker_worktrees"]["leases"][TAKEOVER_TASK_ID]
    assert fleet.launched[0]["metadata"]["workspace_path"] == lease["path"] == str(fleet.worktree)


def test_provider_readiness_comes_from_the_polls_own_report_not_a_left_file(tmp_path: Path) -> None:
    """The poll and the dispatcher judge the provider on one report.

    A capabilities file some other writer left says nothing about this tick:
    while it calls the provider unready and this tick's probe calls it ready,
    the P0 takes the slot once. While the probe itself calls it unready the
    dispatcher would launch nothing, so no worker is ended for it.
    """
    fleet = _NativeFleet(tmp_path, _takeover_task())
    fleet.native_agent_gate = True
    left = tmp_path / "provider_capabilities.json"
    left.write_text(json.dumps({"providers": {"codex": {"local_cli_worker_supported": False}}}), encoding="utf-8")
    fleet.config["paths"]["provider_capabilities"] = str(left)
    worker = fleet.occupy("Codex2")

    fleet.provider_report = {"providers": {"codex": {"local_cli_worker_supported": False}}}
    for _round in range(3):
        fleet.tick()
        assert fleet.terminated == []
        assert worker["status"] == "running"
        assert fleet.launched == []

    fleet.provider_report = {}
    for _round in range(2):
        fleet.tick()
        assert fleet.terminated == [worker["pid"]]
        assert len(fleet.launched) == 1
    lease = fleet.state["worker_worktrees"]["leases"][TAKEOVER_TASK_ID]
    assert fleet.launched[0]["metadata"]["workspace_path"] == lease["path"] == str(fleet.worktree)


def test_a_paused_agent_ends_no_worker_and_its_own_full_slot_is_no_pause(tmp_path: Path) -> None:
    """The launch's own agent gate, unreplaced: a provider pause holds the P0 back.

    The P1 filling the only slot is what preemption frees, so that alone is not
    a reason to keep it -- once the pause has gone, the P0 takes over once.
    """
    fleet = _NativeFleet(tmp_path, _takeover_task())
    fleet.native_agent_gate = True
    worker = fleet.occupy("Codex2")
    until = (datetime.now(UTC) + timedelta(hours=1)).strftime("%Y-%m-%dT%H:%M:%SZ")
    fleet.state["provider_guardrails"] = {"dispatch_pauses": {"codex": {"blocked_until": until}}}
    with fleet._native():
        assert supervisor.agent_auto_dispatch_block_reason(fleet.config, fleet.state, "codex2", {})

    for _round in range(3):
        fleet.tick()
        assert fleet.terminated == []
        assert worker["status"] == "running"
        assert fleet.launched == []

    del fleet.state["provider_guardrails"]["dispatch_pauses"]["codex"]
    for _round in range(2):
        fleet.tick()
        assert fleet.terminated == [worker["pid"]]
        assert len(fleet.launched) == 1
    lease = fleet.state["worker_worktrees"]["leases"][TAKEOVER_TASK_ID]
    assert fleet.launched[0]["metadata"]["workspace_path"] == lease["path"] == str(fleet.worktree)


@pytest.mark.parametrize("mode", ["protected_source_doc", "missing_source_doc", "traversal_source_doc"])
def test_native_takeover_checks_source_docs_before_ending_work(tmp_path: Path, mode: str) -> None:
    """Gen 7 P1(1): source_docs validation and protected_paths overlap stop preemption before ending work."""
    valid_doc = tmp_path / "docs" / "valid-spec.md"
    valid_doc.parent.mkdir(parents=True, exist_ok=True)
    valid_doc.write_text("# valid\n", encoding="utf-8")

    if mode == "protected_source_doc":
        spec = tmp_path / "docs" / "secret-spec.md"
        spec.write_text("# secret\n", encoding="utf-8")
        task = _takeover_task(source_docs=["docs/secret-spec.md"], protected_paths=["docs/secret-spec.md"])
        def repair():
            fleet.candidate.pop("protected_paths")
    elif mode == "missing_source_doc":
        task = _takeover_task(source_docs=["docs/does-not-exist.md"])
        def repair():
            (tmp_path / "docs" / "does-not-exist.md").write_text("# created\n", encoding="utf-8")
    else:
        task = _takeover_task(source_docs=["../outside.md"])
        def repair():
            fleet.candidate["source_docs"] = ["docs/valid-spec.md"]

    fleet = _NativeFleet(tmp_path, task)
    fleet.native_agent_gate = True
    worker = fleet.occupy("Codex2")
    before = fleet.footprint()
    brief_path = fleet._brief_path(TAKEOVER_TASK_ID)
    cache_dir = tmp_path / ".orchestrator" / "source-doc-cache"

    for _round in range(3):
        fleet.tick()
        assert fleet.terminated == []
        assert worker["status"] == "running"
        assert fleet.launched == []
        assert fleet.footprint() == before
        assert not brief_path.exists()
        assert not cache_dir.exists()

    repair()
    fleet.save_board()
    for _round in range(2):
        fleet.tick()
        assert fleet.terminated == [worker["pid"]]
        assert len(fleet.launched) == 1
    lease = fleet.state["worker_worktrees"]["leases"][TAKEOVER_TASK_ID]
    assert fleet.launched[0]["metadata"]["workspace_path"] == lease["path"] == str(fleet.worktree)


def _build_helper_preemption_fleet(
    tmp_path: Path,
    helper_task_count: int,
    *,
    occupy_order: tuple[str, str] = ("codex2", "claude"),
    dispatch_agents: list[str] | None = None,
) -> tuple[_NativeFleet, dict[str, dict]]:
    """Build an isolated multi-agent fleet where Antigravity7 is saturated on its own P0."""
    last_upd = (datetime.now(UTC) - timedelta(hours=1)).strftime("%Y-%m-%dT%H:%M:%SZ")
    tasks = [
        {
            "id": f"P0-HELP-{index:03d}",
            "status": "in_progress",
            "owner": "Antigravity7",
            "reviewer": "Gemini",
            "priority": "P0",
            "depends_on": [],
            "last_update": last_upd,
        }
        for index in range(1, helper_task_count + 1)
    ]
    fleet = _NativeFleet(tmp_path, tasks[0], slot_count=2)
    fleet.native_agent_gate = True
    fleet.config["agents"].pop("codex", None)
    fleet.config["agents"]["gemini"] = {
        "id": "gemini",
        "display_name": "Gemini",
        "provider": "gemini",
        "worker_slots": ["gemini_slot_1"],
    }
    fleet.config["agents"]["gemini_slot_1"] = {
        "id": "gemini_slot_1",
        "display_name": "Gemini",
        "provider": "gemini",
        "dispatch_slot_for": "gemini",
    }
    fleet.config["providers"]["gemini"] = {"delivery_mode": "gemini"}
    fleet.config["agents"]["antigravity7"]["worker_slots"] = ["antigravity7_slot_1"]
    fleet.config["agents"]["antigravity7_slot_1"] = {
        "id": "antigravity7_slot_1",
        "display_name": "Antigravity7",
        "provider": "antigravity",
        "dispatch_slot_for": "antigravity7",
    }
    fleet.config["ready_dispatcher"]["helper_execution_lease"]["enabled"] = True
    fleet.dispatch_agents = list(dispatch_agents or ["antigravity7", "codex2", "claude"])
    fleet.tasks = tasks
    fleet.save_board()

    workers: dict[str, dict] = {}
    ag_w = fleet.occupy("Antigravity7")
    ag_w["task_id"] = "P0-AG-OWN"
    fleet.tasks[-1]["id"] = "P0-AG-OWN"
    fleet.tasks[-1]["status"] = "in_progress"
    fleet.tasks[-1]["priority"] = "P0"
    gm_w = fleet.occupy("Gemini")
    gm_w["task_id"] = "P0-GM-OWN"
    fleet.tasks[-1]["id"] = "P0-GM-OWN"
    fleet.tasks[-1]["status"] = "in_progress"
    fleet.tasks[-1]["priority"] = "P0"
    fleet.save_board()
    workers["antigravity7"] = ag_w
    workers["gemini"] = gm_w
    for aid in occupy_order:
        workers[aid] = fleet.occupy(supervisor.display_name_for(fleet.config, aid))

    orig_native = fleet._native

    def persist_commit(config, status):
        Path(config["paths"]["status_file"]).write_text(json.dumps(status), encoding="utf-8")
        return True

    def native_with_persist():
        stack = orig_native()
        stack.enter_context(mock.patch.object(supervisor, "commit_canonical_task_transition", side_effect=persist_commit))
        return stack

    fleet._native = native_with_persist
    return fleet, workers


@pytest.mark.parametrize(
    ("occupy_order", "dispatch_agents"),
    [
        (("codex2", "claude"), ["antigravity7", "codex2", "claude"]),
        (("claude", "codex2"), ["claude", "codex2", "antigravity7"]),
    ],
)
def test_native_helper_free_slot_on_another_helper_ends_no_worker(
    tmp_path: Path, occupy_order: tuple[str, str], dispatch_agents: list[str]
) -> None:
    """Gen 7 P1(2a): 1 helper P0 with Codex2 slot 2 free never preempts Claude's P1 worker."""
    fleet, workers = _build_helper_preemption_fleet(
        tmp_path, 1, occupy_order=occupy_order, dispatch_agents=dispatch_agents
    )

    for _round in range(2):
        fleet.tick()
        assert fleet.terminated == []
        assert workers["codex2"]["status"] == "running"
        assert workers["claude"]["status"] == "running"
        assert [(launch["task_id"], launch["metadata"]["logical_agent_id"]) for launch in fleet.launched] == [
            ("P0-HELP-001", "codex2")
        ]

    lease = fleet.state["worker_worktrees"]["leases"]["P0-HELP-001"]
    assert fleet.launched[0]["metadata"]["workspace_path"] == lease["path"]


@pytest.mark.parametrize(
    ("occupy_order", "dispatch_agents"),
    [
        (("codex2", "claude"), ["antigravity7", "codex2", "claude"]),
        (("claude", "codex2"), ["claude", "codex2", "antigravity7"]),
    ],
)
def test_native_two_helper_tasks_with_one_free_slot_yield_only_once(
    tmp_path: Path, occupy_order: tuple[str, str], dispatch_agents: list[str]
) -> None:
    """Gen 7 P1(2b): 2 helper P0s with 1 free helper slot yield at most 1 P1 worker across the tick."""
    fleet, workers = _build_helper_preemption_fleet(
        tmp_path, 2, occupy_order=occupy_order, dispatch_agents=dispatch_agents
    )

    for _round in range(2):
        fleet.tick()
        assert len(fleet.terminated) == 1
        assert sum(workers[aid]["status"] == "superseded" for aid in ("codex2", "claude")) == 1
        assert sum(workers[aid]["status"] == "running" for aid in ("codex2", "claude")) == 1
        assert sorted(launch["task_id"] for launch in fleet.launched) == ["P0-HELP-001", "P0-HELP-002"]

    leases = fleet.state["worker_worktrees"]["leases"]
    for launch in fleet.launched:
        assert launch["metadata"]["workspace_path"] == leases[launch["task_id"]]["path"]


def test_native_three_helper_tasks_yield_for_remaining_deficit_after_committed_slots(tmp_path: Path) -> None:
    """Committed slots from an earlier yield must not hide a real remaining helper deficit."""
    fleet, workers = _build_helper_preemption_fleet(tmp_path, 3, occupy_order=("codex2", "claude"))

    for _round in range(2):
        fleet.tick()
        assert len(fleet.terminated) == 2
        assert workers["codex2"]["status"] == "superseded"
        assert workers["claude"]["status"] == "superseded"
        assert sorted(launch["task_id"] for launch in fleet.launched) == [
            "P0-HELP-001",
            "P0-HELP-002",
            "P0-HELP-003",
        ]

    leases = fleet.state["worker_worktrees"]["leases"]
    for launch in fleet.launched:
        assert launch["metadata"]["workspace_path"] == leases[launch["task_id"]]["path"]


@pytest.mark.parametrize("occupy_order", [("claude", "codex2"), ("codex2", "claude")])
def test_native_helper_free_slot_needed_by_own_p0_still_allows_other_helper_to_yield(
    tmp_path: Path, occupy_order: tuple[str, str]
) -> None:
    """A free slot consumed by the other helper's own P0 task is not spare helper capacity."""
    fleet, workers = _build_helper_preemption_fleet(tmp_path, 1, occupy_order=occupy_order)
    fleet.tasks.append(
        {
            "id": "P0-CODEX2-OWN",
            "status": "in_progress",
            "owner": "Codex2",
            "reviewer": "Antigravity7",
            "priority": "P0",
            "depends_on": [],
        }
    )
    fleet.save_board()

    for _round in range(2):
        fleet.tick()
        launched = {(launch["task_id"], launch["metadata"]["logical_agent_id"]) for launch in fleet.launched}
        if occupy_order == ("claude", "codex2"):
            assert fleet.terminated == [workers["claude"]["pid"]]
            assert workers["codex2"]["status"] == "running"
            assert workers["claude"]["status"] == "superseded"
            assert launched == {("P0-CODEX2-OWN", "codex2"), ("P0-HELP-001", "claude")}
        else:
            assert fleet.terminated == [workers["codex2"]["pid"]]
            assert workers["codex2"]["status"] == "superseded"
            assert workers["claude"]["status"] == "running"
            assert launched == {("P0-CODEX2-OWN", "codex2"), ("P0-HELP-001", "codex2")}

    leases = fleet.state["worker_worktrees"]["leases"]
    for launch in fleet.launched:
        assert launch["metadata"]["workspace_path"] == leases[launch["task_id"]]["path"]


def _routed_docs_template() -> tuple[Path, str, str]:
    global _ROUTED_DOCS_TEMPLATE
    if _ROUTED_DOCS_TEMPLATE is None:
        tpl_root = Path(tempfile.mkdtemp(prefix="routed-docs-template-"))
        atexit.register(shutil.rmtree, tpl_root, ignore_errors=True)
        sub_repo = tpl_root / "vendored-sub"
        sub_repo.mkdir(parents=True, exist_ok=True)
        _NativeFleet.git(sub_repo, "init", "-b", "dev")
        _NativeFleet.git(sub_repo, "config", "user.name", "Test")
        _NativeFleet.git(sub_repo, "config", "user.email", "test@example.invalid")
        (sub_repo / "README.md").write_text("# vendored\n", encoding="utf-8")
        _NativeFleet.git(sub_repo, "add", "README.md")
        _NativeFleet.git(sub_repo, "commit", "-m", "vendored")
        sub_sha = _NativeFleet.git(sub_repo, "rev-parse", "HEAD")

        acme_root = tpl_root / "acme-docs"
        acme_root.mkdir(parents=True, exist_ok=True)
        _NativeFleet.git(acme_root, "init", "-b", "dev")
        _NativeFleet.git(acme_root, "config", "user.name", "Test")
        _NativeFleet.git(acme_root, "config", "user.email", "test@example.invalid")
        _NativeFleet.git(acme_root, "remote", "add", "origin", "https://github.com/acme/docs.git")

        spec_dir = acme_root / "docs" / "spec"
        spec_dir.mkdir(parents=True, exist_ok=True)
        (spec_dir / "manifest.json").write_text('{"version": 1}\n', encoding="utf-8")
        no_inv_dir = acme_root / "docs" / "no_inv"
        no_inv_dir.mkdir(parents=True, exist_ok=True)
        (no_inv_dir / "notes.md").write_text("# no inventory\n", encoding="utf-8")
        _NativeFleet.git(acme_root, "add", "docs")
        _NativeFleet.git(acme_root, "update-index", "--add", "--cacheinfo", f"160000,{sub_sha},docs/spec/vendored")
        _NativeFleet.git(acme_root, "commit", "-m", "bad gitlink member")
        sha_bad = _NativeFleet.git(acme_root, "rev-parse", "HEAD")

        _NativeFleet.git(acme_root, "rm", "--cached", "docs/spec/vendored")
        (spec_dir / "vendored.md").write_text("# vendored copy\n", encoding="utf-8")
        _NativeFleet.git(acme_root, "add", "docs/spec/vendored.md")
        _NativeFleet.git(acme_root, "commit", "-m", "regular files only")
        sha_good = _NativeFleet.git(acme_root, "rev-parse", "HEAD")
        _NativeFleet.git(acme_root, "update-ref", "refs/remotes/origin/dev", sha_good)
        _ROUTED_DOCS_TEMPLATE = (acme_root, sha_bad, sha_good)
    return _ROUTED_DOCS_TEMPLATE


def _seed_routed_docs_repo(tmp_path: Path) -> tuple[Path, str, str]:
    """Copy the seeded acme/docs git repo with a gitlink-dir commit and a regular-dir commit."""
    tpl_acme, sha_bad, sha_good = _routed_docs_template()
    acme_root = tmp_path / "acme-docs"
    shutil.copytree(tpl_acme, acme_root)
    return acme_root, sha_bad, sha_good


def test_validate_source_doc_path_readonly_matches_materialize_for_routed_gitlink_and_dirs(
    tmp_path: Path,
) -> None:
    """Gen 8 P1: read-only validation and materialize=True must agree on routed gitlinks and dirs."""
    tpl_root, tpl_origin, _base = _native_fleet_template()
    status_root = tmp_path / "status-root"
    shutil.copytree(tpl_root / "checkout", status_root)
    _rewrite_origin_url(status_root, tpl_origin, "https://github.com/alfloop-dev/odayplus.git")

    local_no_inv = status_root / "docs" / "local_no_inv"
    local_no_inv.mkdir(parents=True, exist_ok=True)
    (local_no_inv / "notes.md").write_text("# local\n", encoding="utf-8")

    acme_root, sha_bad, sha_good = _seed_routed_docs_repo(tmp_path)
    config = {
        "paths": {"status_file": str(status_root / "ai-status.json")},
        "coordination": {
            "repositories": {
                "odayplus": {
                    "repo": "alfloop-dev/odayplus",
                    "local_path": str(status_root),
                    "default_branch": "dev",
                },
                "acme_docs": {
                    "repo": "acme/docs",
                    "local_path": str(acme_root),
                    "default_branch": "dev",
                },
            }
        },
    }
    task = {"id": "P0-SOURCE-001", "priority": "P0", "mutates_canonical": True}
    cases = [
        ("routed_gitlink", f"github://acme/docs@{sha_bad}/docs/spec", False, "unable to read source directory member"),
        ("valid_routed_dir", f"github://acme/docs@{sha_good}/docs/spec", True, None),
        ("routed_dir_without_inventory", f"github://acme/docs@{sha_good}/docs/no_inv", False, "directory without inventory manifest"),
        ("local_dir_without_inventory", "docs/local_no_inv", False, "directory without inventory manifest"),
    ]
    cache_dir = status_root / ".orchestrator" / "source-doc-cache"

    for label, ref, expected_valid, expected_err_substr in cases:
        ro = common.validate_source_doc_path(ref, status_root, task=task, config=config, materialize=False)
        assert not cache_dir.exists(), label
        mat = common.validate_source_doc_path(ref, status_root, task=task, config=config, materialize=True)
        assert ro[0] == mat[0] is expected_valid, (label, ro, mat)
        assert ro[1] == mat[1], (label, ro, mat)
        assert bool(ro[2]) == bool(mat[2]) is (not expected_valid), (label, ro, mat)
        if expected_err_substr:
            assert expected_err_substr in (ro[2] or ""), (label, ro)
            assert expected_err_substr in (mat[2] or ""), (label, mat)
        if cache_dir.exists():
            shutil.rmtree(cache_dir)


@pytest.mark.parametrize("mode", ["routed_gitlink", "local_dir_without_inventory"])
def test_native_takeover_checks_routed_gitlink_and_dir_inventory_source_docs(
    tmp_path: Path, mode: str
) -> None:
    """Gen 8 P1: routed gitlink dirs and inventory-less dirs must not preempt running work."""
    if mode == "routed_gitlink":
        acme_root, sha_bad, sha_good = _seed_routed_docs_repo(tmp_path / "repos")
        task = _takeover_task(source_docs=[f"github://acme/docs@{sha_bad}/docs/spec"])
        fleet = _NativeFleet(tmp_path, task)
        fleet.config["coordination"]["repositories"]["acme_docs"] = {
            "repo": "acme/docs",
            "local_path": str(acme_root),
            "default_branch": "dev",
        }

        def repair() -> None:
            fleet.candidate["source_docs"] = [f"github://acme/docs@{sha_good}/docs/spec"]
    else:
        spec_dir = tmp_path / "docs" / "spec_dir"
        spec_dir.mkdir(parents=True, exist_ok=True)
        (spec_dir / "notes.md").write_text("# missing inventory\n", encoding="utf-8")
        task = _takeover_task(source_docs=["docs/spec_dir"])
        fleet = _NativeFleet(tmp_path, task)

        def repair() -> None:
            (spec_dir / "manifest.json").write_text('{"version": 1}\n', encoding="utf-8")

    fleet.native_agent_gate = True
    worker = fleet.occupy("Codex2")
    before = fleet.footprint()
    brief_path = fleet._brief_path(TAKEOVER_TASK_ID)
    cache_dir = tmp_path / ".orchestrator" / "source-doc-cache"

    for _round in range(3):
        fleet.tick()
        assert fleet.terminated == []
        assert worker["status"] == "running"
        assert fleet.launched == []
        assert fleet.footprint() == before
        assert not brief_path.exists()
        assert not cache_dir.exists()

    repair()
    fleet.save_board()
    for _round in range(2):
        fleet.tick()
        assert fleet.terminated == [worker["pid"]]
        assert len(fleet.launched) == 1
    lease = fleet.state["worker_worktrees"]["leases"][TAKEOVER_TASK_ID]
    assert fleet.launched[0]["metadata"]["workspace_path"] == lease["path"] == str(fleet.worktree)


@pytest.mark.parametrize("budget_mode", ["max_claims_per_tick", "chair_max_helper_claims", "max_claims_per_agent"])
def test_native_helper_claim_budget_shared_across_preemption_and_dispatch(
    tmp_path: Path, budget_mode: str
) -> None:
    """Gen 8 P2: helper claim budget must bind preemption and dispatch identically."""
    fleet, workers = _build_helper_preemption_fleet(
        tmp_path, 2, occupy_order=("codex2", "claude")
    )
    helper_cfg = fleet.config["ready_dispatcher"]["helper_execution_lease"]
    if budget_mode == "max_claims_per_tick":
        helper_cfg["max_claims_per_tick"] = 0
    elif budget_mode == "chair_max_helper_claims":
        fleet.state["capacity_controller"] = {"chair_decision": {"max_helper_claims": 0}}
    else:
        helper_cfg["max_claims_per_agent"] = 1
        now_iso = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
        future_exp = (datetime.now(UTC) + timedelta(minutes=30)).strftime("%Y-%m-%dT%H:%M:%SZ")
        for agent_display in ("Codex2", "Claude"):
            fleet.tasks.append(
                {
                    "id": f"P0-LIVE-{agent_display.upper()}-BLOCKED",
                    "status": "todo",
                    "owner": "Antigravity7",
                    "reviewer": "Gemini",
                    "priority": "P0",
                    "depends_on": ["P0-AG-OWN"],
                    "helper_execution_lease": {
                        "claimed_by": agent_display,
                        "original_owner": "Antigravity7",
                        "claimed_at": now_iso,
                        "lease_expires_at": future_exp,
                        "generation": 1,
                    },
                }
            )
        fleet.save_board()

    # 0 remaining budget across 3 native rounds keeps all running workers intact with 0 launches.
    for _round in range(3):
        fleet.tick()
        assert fleet.terminated == []
        assert workers["codex2"]["status"] == "running"
        assert workers["claude"]["status"] == "running"
        assert fleet.launched == []

    # Raising remaining budget to 1 absorbs Codex2's free slot for P0-HELP-001 and leaves 0 budget
    # for P0-HELP-002, so neither P1 worker is preempted.
    if budget_mode in {"max_claims_per_tick", "chair_max_helper_claims"}:
        if budget_mode == "max_claims_per_tick":
            helper_cfg["max_claims_per_tick"] = 1
        else:
            fleet.state["capacity_controller"] = {"chair_decision": {"max_helper_claims": 1}}
        fleet.tick()
        assert fleet.terminated == []
        assert workers["codex2"]["status"] == "running"
        assert workers["claude"]["status"] == "running"
        assert [(launch["task_id"], launch["metadata"]["logical_agent_id"]) for launch in fleet.launched] == [
            ("P0-HELP-001", "codex2")
        ]
        lease = fleet.state["worker_worktrees"]["leases"]["P0-HELP-001"]
        assert fleet.launched[0]["metadata"]["workspace_path"] == lease["path"]


def test_resolve_policy_actor_id_and_role_policy_handles_display_names_aliases_and_ambiguity() -> None:
    """Shared dispatch_policy resolver handles id != display_name, pools, frozen closeouts, and ambiguity."""
    from dispatch_policy import (
        agent_account_pool_id,
        resolve_policy_actor_id,
        review_is_independent,
        role_provider_block_reason,
    )

    config = {
        "agents": {
            "writer": {"id": "writer", "display_name": "AlphaWriter", "provider": "codex", "account_pool": "pool_a"},
            "writer_alias": {"id": "writer_alias", "display_name": "BetaWriter", "provider": "codex", "account_pool": "pool_a"},
            "checker": {"id": "checker", "display_name": "CodeReviewer", "provider": "claude", "account_pool": "pool_b"},
            "slot_1": {"id": "slot_1", "display_name": "AlphaWriter", "provider": "codex", "dispatch_slot_for": "writer"},
        },
        "providers": {"codex": {"delivery_mode": "codex"}, "claude": {"delivery_mode": "claude"}},
        "ready_dispatcher": {
            "role_provider_policy": {
                "rules": [
                    {"roles": ["owner"], "providers": ["codex"], "agent_ids": ["writer"]},
                    {"roles": ["reviewer"], "providers": ["claude"], "agent_ids": ["checker"]},
                ],
                "unclassified_owned_work": "allow",
            }
        },
    }

    # Display name resolves cleanly (ignoring dispatch slots sharing display_name)
    actor_id, err = resolve_policy_actor_id(config, "AlphaWriter")
    assert err is None and actor_id == "writer"
    assert agent_account_pool_id(config, actor_id) == "pool_a"
    assert resolve_policy_actor_id(config, "CodeReviewer") == ("checker", None)
    assert role_provider_block_reason(config, "CodeReviewer", role="reviewer", task={"id": "T-1", "task_class": "dev"}) is None
    assert not review_is_independent(config, "AlphaWriter", "BetaWriter")
    assert review_is_independent(config, "AlphaWriter", "CodeReviewer")

    # Frozen closeout exempts same logical actor across id/display_name, NOT new authority or different actor
    frozen = {"id": "T-1", "status": "review_approved", "owner": "writer", "reviewer": "checker", "task_class": "dev"}
    assert role_provider_block_reason(config, "AlphaWriter", role="owner", task=frozen, grants_new_authority=False) is None
    assert role_provider_block_reason(config, "BetaWriter", role="owner", task=frozen, grants_new_authority=False) is not None
    assert role_provider_block_reason(config, "BetaWriter", role="owner", task=frozen, grants_new_authority=True) is not None

    # Unknown actor fails closed
    assert resolve_policy_actor_id(config, "Ghost") == ("ghost", None)
    assert role_provider_block_reason(config, "Ghost", role="reviewer", task={"id": "T-1", "task_class": "dev"}) is not None

    # Ambiguous display name fails closed everywhere
    ambiguous = {
        **config,
        "agents": {
            **config["agents"],
            "checker2": {"id": "checker2", "display_name": "CodeReviewer", "provider": "claude", "account_pool": "pool_c"},
        },
    }
    actor_id, err = resolve_policy_actor_id(ambiguous, "CodeReviewer")
    assert actor_id == "" and err and "more than one" in err
    assert role_provider_block_reason(ambiguous, "CodeReviewer", role="reviewer", task={"id": "T-1", "task_class": "dev"}) is not None
    assert not review_is_independent(ambiguous, "AlphaWriter", "CodeReviewer")
