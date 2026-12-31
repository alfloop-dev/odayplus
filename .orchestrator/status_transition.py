from __future__ import annotations
# ruff: noqa: F401,F821,F841,I001

from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import fcntl
import os
import re
import subprocess
import sys
import uuid

import ai_status as runtime_ai_status

from github_reconciliation import (
CI_FAILURE,
CI_PENDING,
CI_UNRESOLVED,
    HEAD_MISMATCH,
    HEAD_UNRESOLVED,
    MISSING_APPROVED_HEAD,
    PR_NOT_MERGED,
    READY,
)
from common import (
    REOPEN_CATEGORY_CONTROL_PLANE_RECOVERY,
    REOPEN_REASON_CONTROL_PLANE_RECOVERY,
    REOPEN_REASON_WORKTREE_LEASE_MISMATCH,
    finalize_launch_note,
)


STATUS_WRITE_REVISION_FIELD = "_status_write_revision"
AGENT_OPEN_TASK_STATUSES = ("todo", "in_progress", "review", "review_approved", "blocked")
STATUS_LAUNCHER_NAME = "ai-status.sh"


def _supervisor_module():
    import supervisor

    return supervisor


def _resolve_status_launcher(config: dict[str, Any]) -> tuple[Path, str | None]:
    """Locate the canonical status launcher under the configured status root.

    ``scripts/ai-status.sh`` is the entry point that routes to the selected
    runtime code authority. The sibling ``scripts/ai_status.py`` is only
    whatever revision that checkout happens to hold, so calling it directly can
    execute an older writer against a newer config. Returns the launcher path
    plus a diagnostic when it cannot be executed, letting each caller keep its
    own activity-log event type and fail closed.
    """

    sv = _supervisor_module()
    launcher = sv.config_path(config, "status_file").parent / "scripts" / STATUS_LAUNCHER_NAME
    if not launcher.exists():
        return launcher, f"launcher not found at {launcher}"
    if not os.access(launcher, os.X_OK):
        return launcher, f"launcher at {launcher} is not executable"
    return launcher, None


STATUS_ROOT_ENV_VARS = ("ORCH_STATUS_ROOT", "PANTHEON_STATUS_ROOT")


def _status_launcher_env(config: dict[str, Any]) -> dict[str, str]:
    """Pin the launcher to the status root this config selected.

    The launcher honours an inherited ``PANTHEON_STATUS_ROOT`` before falling
    back to its own location, but the runtime writer it execs resolves
    ``ORCH_STATUS_ROOT`` first. Pinning only one of them lets a supervisor that
    inherited a different root address the launcher at the configured board
    while the writer behind it commits to the inherited one, splitting CAS and
    writer authority across two boards. Both names therefore carry the same
    configured root so every layer of the call resolves to it.
    """

    sv = _supervisor_module()
    env = os.environ.copy()
    status_root = str(sv.config_path(config, "status_file").parent)
    for name in STATUS_ROOT_ENV_VARS:
        env[name] = status_root
    return env


def write_status_snapshot_if_current(config: dict[str, Any], status: dict[str, Any]) -> bool:
    """Atomically reject stale supervisor status snapshots.

    Supervisor probes can spend seconds in git/GitHub calls after loading the
    board. A worker or operator may complete a canonical status command during
    that interval. Both writers share the same lock, and every successful write
    advances a UUID revision, so the old Supervisor snapshot fails closed and
    the next tick starts from canonical disk state.
    """

    sv = _supervisor_module()
    status_path = sv.config_path(config, "status_file")
    lock_path = status_path.with_name(f"{status_path.name}.lock")
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    expected_revision = status.get(STATUS_WRITE_REVISION_FIELD)

    with lock_path.open("a+", encoding="utf-8") as lock_handle:
        fcntl.flock(lock_handle.fileno(), fcntl.LOCK_EX)
        try:
            latest = sv.load_json(status_path, default={}) or {}
            actual_revision = latest.get(STATUS_WRITE_REVISION_FIELD)
            if (
                expected_revision is not None
                and actual_revision is not None
                and actual_revision != expected_revision
            ):
                status.clear()
                status.update(latest)
                sv.write_activity_log(
                    config,
                    {
                        "type": "stale_status_write_rejected",
                        "message": (
                            "Supervisor discarded a stale ai-status.json snapshot after "
                            "a newer canonical writer advanced the status revision."
                        ),
                        "expected_revision": expected_revision,
                        "actual_revision": actual_revision,
                    },
                )
                return False

            status[STATUS_WRITE_REVISION_FIELD] = uuid.uuid4().hex
            sv.write_json(status_path, status)
            return True
        finally:
            fcntl.flock(lock_handle.fileno(), fcntl.LOCK_UN)


def sync_status_pipeline(config: dict[str, Any], *, review_gate_task_id: str | None = None) -> bool:
    sv = _supervisor_module()
    external_sync = getattr(sv, "sync_status_pipeline", None)
    if callable(external_sync):
        external_module = getattr(external_sync, "__module__", "")
        external_name = getattr(external_sync, "__name__", "")
        if not (external_module == "supervisor" and external_name == "sync_status_pipeline"):
            return bool(external_sync(config, review_gate_task_id=review_gate_task_id)) if review_gate_task_id else bool(external_sync(config))

    launcher, launcher_error = _resolve_status_launcher(config)
    if launcher_error:
        sv.write_activity_log(
            config,
            {
                "type": "task_reassignment_sync_failed",
                "message": f"Status sync {launcher_error}.",
            },
        )
        return False

    timeout_seconds = float(config.get("supervisor", {}).get("external_command_timeout_seconds", 30))
    try:
        result = subprocess.run(
            [str(launcher), "sync", *(["--review-gate-task", review_gate_task_id] if review_gate_task_id else [])],
            cwd=str(sv.config_path(config, "status_file").parent),
            capture_output=True,
            text=True,
            env=_status_launcher_env(config),
            timeout=timeout_seconds,
        )
    except subprocess.TimeoutExpired:
        sv.write_activity_log(
            config,
            {
                "type": "task_reassignment_sync_failed",
                "message": f"Status sync timed out after {timeout_seconds:g}s.",
            },
        )
        return False
    if result.returncode == 0:
        return True
    sv.write_activity_log(
        config,
        {
            "type": "task_reassignment_sync_failed",
            "message": f"Status sync failed after reassignment: {result.stderr.strip() or result.stdout.strip() or 'unknown error'}",
        },
    )
    return False


def sync_status_snapshot_dict(config: dict[str, Any], status: dict[str, Any], latest: dict[str, Any]) -> None:
    if latest is status or not isinstance(latest, dict):
        return
    schema = config.get("schema", {}) or {} if isinstance(config, dict) else {}
    tasks_path = schema.get("tasks_path", "tasks")
    task_id_field = schema.get("task_id_field", "id")

    old_tasks_by_id: dict[str, dict[str, Any]] = {}
    if isinstance(status.get(tasks_path), list):
        for t in status[tasks_path]:
            if isinstance(t, dict) and t.get(task_id_field):
                old_tasks_by_id[str(t.get(task_id_field))] = t

    updated_tasks: list[Any] = []
    if isinstance(latest.get(tasks_path), list):
        for new_t in latest[tasks_path]:
            if isinstance(new_t, dict) and str(new_t.get(task_id_field) or "") in old_tasks_by_id:
                target = old_tasks_by_id[str(new_t.get(task_id_field))]
                target.clear()
                target.update(new_t)
                updated_tasks.append(target)
            else:
                updated_tasks.append(new_t)

    status.clear()
    status.update(latest)
    if tasks_path in latest:
        status[tasks_path] = updated_tasks


def commit_canonical_task_transition(config: dict[str, Any], status: dict[str, Any]) -> bool:
    """Commit a scheduler transition through one canonical write/sync path."""

    sv = _supervisor_module()
    if sv is not None:
        sv_commit = getattr(sv, "commit_canonical_task_transition", None)
        if sv_commit is not None and getattr(sv_commit, "__code__", None) != commit_canonical_task_transition.__code__:
            return sv_commit(config, status)

    write_snapshot = getattr(sv, "write_status_snapshot_if_current", write_status_snapshot_if_current)
    sync_pipeline = getattr(sv, "sync_status_pipeline", sync_status_pipeline)
    load_status_fn = getattr(sv, "load_status", load_status) if sv is not None else load_status
    if not write_snapshot(config, status):
        return False
    if not sync_pipeline(config):
        try:
            latest = load_status_fn(config)
            schema = config.get("schema", {}) or {} if isinstance(config, dict) else {}
            tasks_path = schema.get("tasks_path", "tasks")
            if isinstance(latest, dict) and tasks_path in latest:
                sync_status_snapshot_dict(config, status, latest)
        except Exception:
            pass
        return False
    try:
        latest = load_status_fn(config)
        schema = config.get("schema", {}) or {} if isinstance(config, dict) else {}
        tasks_path = schema.get("tasks_path", "tasks")
        if isinstance(latest, dict) and tasks_path in latest:
            sync_status_snapshot_dict(config, status, latest)
        else:
            return False
    except Exception:
        return False
    return True


def _task_index_from_status(config: dict[str, Any], status: dict[str, Any]) -> dict[str, dict[str, Any]]:
    sv = _supervisor_module()
    schema = config.get("schema", {})
    tasks_path = schema.get("tasks_path", "tasks")
    task_id_field = schema.get("task_id_field", "id")
    return {
        str(task.get(task_id_field)): task
        for task in status.get(tasks_path, [])
        if task.get(task_id_field)
    }


def sync_dispatched_task_status(config: dict[str, Any], event: dict[str, Any]) -> bool:
    sv = _supervisor_module()
    reason = str(event.get("reason") or "").strip()
    from dispatch_policy import DISPATCH_STATUS_ACTIONS, REASON_HELPER_CLAIM, REASON_OWNED_FINALIZE, REASON_OWNED_IN_PROGRESS, REASON_OWNED_READY

    action = DISPATCH_STATUS_ACTIONS.get(reason)
    if action is None:
        return False
    if not config.get("paths", {}).get("status_file"):
        return False

    launcher, launcher_error = _resolve_status_launcher(config)
    if launcher_error:
        sv.write_activity_log(
            config,
            {
                "type": "task_dispatch_sync_failed",
                "task_id": event.get("task_id"),
                "message": f"Dispatch status sync {launcher_error}.",
            },
        )
        return False

    task_id = str(event.get("task_id") or "")  # As the board writes it: without its blanks it can be another card.
    target_agent = str(event.get("target_display_name") or sv.display_name_for(config, str(event.get("target_agent") or ""))).strip()
    if not task_id or not target_agent:
        return False

    command_name, eligible_statuses = action
    # A recovered run may have outlived its assignment or prerequisites.
    # Recheck only actions which can advance the board, using the same
    # canonical snapshot for eligibility, ownership and status below.
    task_map = _task_index_from_status(config, sv.load_status(config))
    if sv.stale_dispatch_skip_message(config, event, task_map):
        return False
    task = task_map.get(task_id)
    if not task:
        return False
    claim = task.get("helper_execution_lease") or {}
    helper_actor = reason == REASON_HELPER_CLAIM and str(claim.get("claimed_by") or "").strip() == target_agent
    if str(task.get("owner") or "").strip() != target_agent and not helper_actor:
        return False
    if str(task.get("status") or "").lower() not in eligible_statuses:
        return False

    message = {
        REASON_OWNED_READY: f"Supervisor auto-started {task_id} after successful dispatch.",
        REASON_OWNED_FINALIZE: finalize_launch_note(task_id),
        REASON_OWNED_IN_PROGRESS: f"Supervisor re-dispatched {task_id}; task remains in progress.",
        REASON_HELPER_CLAIM: f"Supervisor started {task_id} under a bounded helper execution lease.",
    }[reason]
    # A finalize launch leaves the card where it is, so its record is a note. It
    # names its queue event, or it would read as an owner's report to decide on.
    launch_source = [f"--dispatch-event={event.get('event_id') or ''}"] if reason == REASON_OWNED_FINALIZE else []
    env = _status_launcher_env(config)
    env["AI_NAME"] = target_agent
    timeout_seconds = float(config.get("supervisor", {}).get("external_command_timeout_seconds", 30))
    try:
        result = subprocess.run(
            [str(launcher), command_name, task_id, message, *launch_source],
            cwd=str(sv.config_path(config, "status_file").parent),
            capture_output=True,
            text=True,
            env=env,
            timeout=timeout_seconds,
        )
    except subprocess.TimeoutExpired:
        sv.write_activity_log(
            config,
            {
                "type": "task_dispatch_sync_failed",
                "task_id": task_id,
                "target_agent": target_agent,
                "dispatch_reason": reason,
                "message": f"Dispatch status sync timed out after {timeout_seconds:g}s.",
            },
        )
        return False
    if result.returncode == 0:
        sv.write_activity_log(
            config,
            {
                "type": "task_dispatch_synced",
                "task_id": task_id,
                "target_agent": target_agent,
                "dispatch_reason": reason,
                "message": message,
            },
        )
        return True

    sv.write_activity_log(
        config,
        {
            "type": "task_dispatch_sync_failed",
            "task_id": task_id,
            "target_agent": target_agent,
            "dispatch_reason": reason,
            "message": result.stderr.strip() or result.stdout.strip() or "Dispatch status sync failed.",
        },
    )
    return False


def sync_preempted_task_status(config: dict[str, Any], worker: dict[str, Any]) -> bool:
    sv = _supervisor_module()
    from dispatch import worker_logical_dispatch_agent_id
    from dispatch_policy import (
        REASON_OWNED_FINALIZE,
        REASON_OWNED_IN_PROGRESS,
        REASON_OWNED_READY,
        REASON_REVIEW_READY,
    )

    if not config.get("paths", {}).get("status_file"):
        return False

    dispatch_reason = str(worker.get("request_snapshot", {}).get("reason") or worker.get("reason") or "").strip()
    task_id = str(worker.get("task_id") or "")
    target_agent = sv.display_name_for(
        config,
        worker_logical_dispatch_agent_id(config, worker) or str(worker.get("provider") or ""),
    ).strip()
    if not task_id or not target_agent:
        return False

    status = sv.load_status(config)
    task = _task_index_from_status(config, status).get(task_id)
    if not task:
        return False

    schema = config.get("schema", {})
    owner_field = schema.get("assignee_field", "owner")
    reviewer_field = schema.get("reviewer_field", "reviewer")

    if dispatch_reason == REASON_REVIEW_READY:
        if str(task.get(reviewer_field) or "").strip() != target_agent:
            return False
    else:
        if str(task.get(owner_field) or "").strip() != target_agent:
            return False

    task_status = str(task.get("status") or "").lower()
    timestamp = sv.utc_now()
    message = ""

    if dispatch_reason in {REASON_OWNED_READY, REASON_OWNED_IN_PROGRESS}:
        if task_status != "in_progress":
            return False
        task["status"] = "todo"
        message = (
            f"Supervisor preempted {task_id} to free {target_agent} for higher-priority work; "
            "task returned to todo until a fresh run restarts it."
        )
    elif dispatch_reason == REASON_OWNED_FINALIZE:
        if task_status != "review_approved":
            return False
        message = (
            f"Supervisor paused finalize on {task_id} to free {target_agent} for higher-priority work; "
            "task remains review_approved."
        )
    elif dispatch_reason == REASON_REVIEW_READY:
        if task_status != "review":
            return False
        message = (
            f"Supervisor paused review on {task_id} to free {target_agent} for higher-priority work; "
            "task remains review."
        )
    else:
        return False

    task["last_update"] = timestamp
    task["next"] = message
    synced = commit_canonical_task_transition(config, status)
    if synced:
        sv.write_activity_log(
            config,
            {
                "type": "task_preempted_synced",
                "task_id": task_id,
                "target_agent": target_agent,
                "dispatch_reason": dispatch_reason,
                "message": message,
            },
        )
    else:
        sv.write_activity_log(
            config,
            {
                "type": "task_preempt_sync_failed",
                "task_id": task_id,
                "target_agent": target_agent,
                "dispatch_reason": dispatch_reason,
                "message": f"Failed to persist preempted task truth for {task_id}.",
            },
        )
    return synced


def reassert_approved_review_gate_if_due(
    config: dict[str, Any],
    task: dict[str, Any],
    *,
    status: dict[str, Any] | None = None,
    now_ts: float | None = None,
) -> bool:
    sv = _supervisor_module()
    settings = sv.ready_dispatch_settings(config)
    try:
        interval = max(30.0, float(settings.get("review_gate_reassert_seconds", 300)))
    except (TypeError, ValueError):
        interval = 300.0
    current_ts = now_ts if now_ts is not None else datetime.now(UTC).timestamp()
    try:
        last_ts = float(task.get("review_gate_reasserted_at_ts") or 0)
    except (TypeError, ValueError):
        last_ts = 0.0
    if last_ts and current_ts - last_ts < interval:
        return False

    task_id = str(task.get("id") or "")
    if not task_id or not (config.get("paths") or {}).get("status_file"):
        return False
    # CI probes run outside the canonical lock. Never publish from their old
    # snapshot: the existing sync transaction reloads after locking, emits from
    # that complete board, and durably records outbox/halt results and cadence.
    if not sync_status_pipeline(config, review_gate_task_id=task_id):
        return False
    try:
        latest = sv.load_status(config)
        latest_task = _task_index_from_status(config, latest).get(task_id)
        if latest_task is None:
            return False
        if status is not None:
            sync_status_snapshot_dict(config, status, latest)
        else:
            task.clear()
            task.update(latest_task)
    except Exception:
        return False
    return True


def normalized_business_priority(value: Any, default: str = "P2") -> str:
    priority = str(value or "").strip().upper()
    return priority if priority in {"P0", "P1", "P2", "P3"} else default


def repair_open_task_metadata(config: dict[str, Any], status: dict[str, Any]) -> bool:
    sv = _supervisor_module()
    paths = config.get("paths") or {}
    if not paths.get("status_file") or not paths.get("activity_log"):
        return False

    tasks = status.get("tasks", []) or []
    task_map = {str(task.get("id") or ""): task for task in tasks if task.get("id")}
    changed = False
    timestamp = sv.utc_now()
    for task in tasks:
        if str(task.get("status") or "").strip().lower() not in AGENT_OPEN_TASK_STATUSES:
            continue
        if str(task.get("priority") or "").strip().upper() in {"P0", "P1", "P2", "P3"}:
            continue
        task_id = str(task.get("id") or "")
        parent_id = str(task.get("helper_parent") or "").strip()
        if not parent_id and "-SIDECAR-" in task_id:
            parent_id = task_id.split("-SIDECAR-", 1)[0]
        parent = task_map.get(parent_id, {})
        priority = normalized_business_priority(parent.get("priority"), default="P2")
        task["priority"] = priority
        task["last_update"] = timestamp
        sv.write_activity_log(
            config,
            {
                "type": "task_metadata_integrity_repaired",
                "task_id": task_id,
                "message": f"Backfilled required business priority as {priority}.",
            },
        )
        changed = True
    if changed:
        if not commit_canonical_task_transition(config, status):
            return False
    return changed


def _merge_group_publication_owner_return_due(
    config: dict[str, Any],
    status: dict[str, Any],
    task: dict[str, Any],
    state: dict[str, Any] | None,
) -> bool:
    """A merge_group recovery the reviewer cannot take until the owner publishes.

    The recovery producer returned the task to `review` with a committed
    cause, but its PR has since merged while the recorded submission was
    verified only as open. The reviewer stays refused until the owner's
    publisher verifies the merge; nothing but this narrow case is moved, and
    any task that is busy, gated, or whose facts cannot be read stays put.
    """
    sv = _supervisor_module()
    if not isinstance(state, dict):
        return False
    if str(task.get("status") or "").strip().lower() != "review":
        return False
    if str(task.get("approved_head") or "").strip():
        return False
    submission = task.get("review_submission")
    if not isinstance(submission, dict) or submission.get("merged_at") or submission.get("merge_commit"):
        return False
    if not sv.review_submission_is_complete(config, task):
        return False
    if runtime_ai_status.merge_group_recovery_cause(task, status.get("handoffs")) is None:
        return False
    if (
        sv.task_is_human_gate(task)
        or bool(task.get("non_dispatchable"))
        or sv.is_human_gate_agent(task.get("owner"))
        or sv.task_has_unresolved_decision_obligation(config, task, status=status)
        or task.get("helper_execution_lease")
    ):
        return False
    task_id = str(task.get("id") or "")
    _agents, active_task_agents = sv.active_worker_indexes(
        state, sv.active_worker_statuses(config), config
    )
    _pending_agents, pending_task_agents, _keys = sv.outstanding_delivery_indexes(config, state)
    if any(item_task == task_id for item_task, _agent in active_task_agents | pending_task_agents):
        return False
    from dispatch_policy import task_review_source_identity

    if task_review_source_identity(config, task).error:
        return False
    return _merge_group_recovery_pr_merged_on_source_head(task, submission)


def _merge_group_recovery_pr_merged_on_source_head(
    task: dict[str, Any], submission: dict[str, Any]
) -> bool:
    """GitHub's fresh answer that the recovery's exact PR merged its source head green.

    This is the boundary before the owner-return mutates anything, so it reads
    the PR through the publisher's own provenance reader and the registry's
    repository binding -- uncached, with `--repo` -- and binds every fact the
    publisher will later verify: the PR number recorded on the task, its
    submission and its route; the immutable source head (`headRefOid`, never
    the merge commit); the task branch and merge target; MERGED with a merge
    time and commit; and CI under the shared `normalized_green_pr_checks` rule.
    A missing, unknown, malformed or drifted fact moves nothing.
    """
    ai = runtime_ai_status
    task_id = str(task.get("id") or "")
    try:
        pr_number = int(submission.get("pr_number"))
        if pr_number <= 0 or int(task.get("pr_number")) != pr_number:
            return False
        if int((task.get("merge_route") or {}).get("pr_number")) != pr_number:
            return False
    except (TypeError, ValueError):
        return False
    source_head = str(submission.get("remote_sha") or "").strip().lower()
    branch = str(submission.get("branch") or "").strip()
    base_branch = str(submission.get("base_branch") or "").strip()
    if not source_head or not branch or not base_branch:
        return False
    try:
        rt_config = ai.status_runtime_config()
        # The registry's one task -> repository -> checkout answer. A task
        # naming an unregistered repository, artifacts spanning several, or a
        # registered repository without its checkout or slug is "cannot
        # answer", never a default repository's PR.
        binding = ai.resolve_task_repository(rt_config, task)
        if not binding.resolved or not binding.repo_id or not binding.slug:
            return False
        repository_id = binding.repo_id
        repository_root = binding.root
        slug = binding.slug
        if branch != ai.task_branch_name(task, task_id):
            return False
        if base_branch != ai.delivery_merge_target_branch(rt_config, repository_id):
            return False
        pr = ai.pull_request_status_for_branch(
            repository_root, branch, slug, base_branch=base_branch, head_sha=source_head
        )
        if not isinstance(pr, dict):
            return False
        if isinstance(pr.get("number"), bool) or int(pr.get("number")) != pr_number:
            return False
        url = str(pr.get("url") or "").strip().rstrip("/").lower()
        if not url.endswith(f"/{slug.lower()}/pull/{pr_number}"):
            return False
        if str(pr.get("state") or "").strip().upper() != "MERGED":
            return False
        if str(pr.get("headRefOid") or "").strip().lower() != source_head:
            return False
        if str(pr.get("headRefName") or "").strip() != branch:
            return False
        if str(pr.get("baseRefName") or "").strip() != base_branch:
            return False
        if not isinstance(pr.get("mergedAt"), str) or not pr["mergedAt"].strip():
            return False
        merge_commit = pr.get("mergeCommit")
        merge_commit = merge_commit.get("oid") if isinstance(merge_commit, dict) else merge_commit
        if not isinstance(merge_commit, str) or not re.fullmatch(
            r"[0-9a-fA-F]{40}|[0-9a-fA-F]{64}", merge_commit.strip()
        ):
            return False
        # The publisher's own CI rule for a merged PR; it raises on anything
        # pending, failed, unrecognised or absent.
        ai.normalized_green_pr_checks(pr, exclude_review_gate=True)
    except (Exception, SystemExit):
        return False
    return True


def repair_unsubmitted_review_tasks(
    config: dict[str, Any],
    status: dict[str, Any],
    state: dict[str, Any] | None = None,
) -> bool:
    sv = _supervisor_module()
    paths = config.get("paths") or {}
    if not paths.get("status_file") or not paths.get("activity_log"):
        return False

    changed = False
    timestamp = sv.utc_now()
    for task in status.get("tasks", []) or []:
        if str(task.get("status") or "").strip().lower() != "review":
            continue
        if _merge_group_publication_owner_return_due(config, status, task, state):
            # The owner's publisher is the only writer that can verify the
            # merge. The task goes back to it exactly like any owner-return,
            # except that the committed cause and the route are kept: the
            # reviewer decision is still owed for this same head.
            task_id = str(task.get("id") or "")
            pr_number = (task.get("review_submission") or {}).get("pr_number")
            message = (
                f"Merge group recovery: PR #{pr_number} has merged, but its review submission was "
                "verified only while open. The owner must publish the same PR via "
                "delivery_toolchain/git/task_finalize.sh; the reviewer decision stays pending."
            )
            task["status"] = "in_progress"
            task.pop("waiting_for", None)
            task["last_update"] = timestamp
            task["next"] = message
            task["last_reopened_by"] = "Supervisor"
            task["last_reopened_reason"] = REOPEN_REASON_CONTROL_PLANE_RECOVERY
            task["last_reopen_category"] = REOPEN_CATEGORY_CONTROL_PLANE_RECOVERY
            task["last_reopened_at"] = timestamp
            sv.write_activity_log(
                config,
                {
                    "type": "review_submission_repaired",
                    "task_id": task_id,
                    "message": message,
                    "reason": REOPEN_REASON_CONTROL_PLANE_RECOVERY,
                    "category": REOPEN_CATEGORY_CONTROL_PLANE_RECOVERY,
                    "entry": "merge_group_merged_publication",
                },
            )
            changed = True
            continue
        if sv.review_submission_is_complete(config, task):
            continue
        task_id = str(task.get("id") or "")
        if sv.task_is_human_gate(task):
            task["status"] = "blocked"
            task["waiting_for"] = "Human/Ops"
            message = (
                "Review state repaired: this is a Human/Ops input/approval gate, not a submitted code review. "
                "It remains blocked until the accountable human evidence is supplied."
            )
        elif sv.task_has_unresolved_decision_obligation(config, task, status=status):
            continue
        else:
            task["status"] = "in_progress"
            task.pop("waiting_for", None)
            if sv.task_is_sidecar(task) and task.get("depends_on"):
                task["review_submission_context_dependencies"] = list(task.get("depends_on") or [])
                task["depends_on"] = []
            message = (
                "Review state repaired: no verified remote task PR was recorded. The owner must publish via "
                "delivery_toolchain/git/task_finalize.sh before review can be dispatched."
            )
        task["last_update"] = timestamp
        task["next"] = message
        task.pop("approved_head", None)
        task.pop("merge_route", None)
        task["last_reopened_by"] = "Supervisor"
        task["last_reopened_reason"] = REOPEN_REASON_CONTROL_PLANE_RECOVERY
        task["last_reopen_category"] = REOPEN_CATEGORY_CONTROL_PLANE_RECOVERY
        task["last_reopened_at"] = timestamp
        runtime_ai_status.settle_transition_worker_handoffs(
            status,
            task_id,
            participants={
                str(task.get("owner") or "").strip(),
                str(task.get("reviewer") or "").strip(),
            },
            timestamp=timestamp,
        )
        sv.write_activity_log(
            config,
            {
                "type": "review_submission_repaired",
                "task_id": task_id,
                "message": message,
                "reason": REOPEN_REASON_CONTROL_PLANE_RECOVERY,
                "category": REOPEN_CATEGORY_CONTROL_PLANE_RECOVERY,
            },
        )
        changed = True
    if changed:
        if not commit_canonical_task_transition(config, status):
            return False
    return changed


def reject_unsealed_worker_handoff(
    config: dict[str, Any],
    status: dict[str, Any],
    task: dict[str, Any],
    *,
    worker_run_id: str | None,
    reason: str,
    detail: str,
) -> bool:
    """Return a submitted review to its owner when the owner exit is unsealed.

    ``task_finalize`` has already verified and opened the remote PR at this
    point, so the PR is deliberately retained.  What is revoked is only the
    local reviewer handoff: a reviewer must never receive a workspace whose
    owner changed after submission.
    """
    sv = _supervisor_module()
    if str(task.get("status") or "").lower() != "review":
        return True
    task_id = str(task.get("id") or "")
    if not task_id or not any(item is task for item in status.get("tasks", []) or []):
        return False
    timestamp = sv.utc_now()
    reopen_reason = (
        REOPEN_REASON_WORKTREE_LEASE_MISMATCH
        if "lease" in str(reason).lower()
        else REOPEN_REASON_CONTROL_PLANE_RECOVERY
    )
    message = (
        f"Owner closeout seal rejected ({reason}: {detail}). The task returned to in_progress; "
        "only the same owner may resume the recorded worktree, clean it, and resubmit the existing PR."
    )
    has_active_wait = sv.worker_failure_policy._task_has_active_non_worker_waiting_for(
        config, task, status=status
    )
    task["status"] = "in_progress"
    task["last_update"] = timestamp
    task["next"] = message
    task["handoff_seal"] = {
        "status": "rejected",
        "reason": reason,
        "detail": detail,
        "worker_run_id": worker_run_id,
        "rejected_at": timestamp,
    }
    # A merge_group recovery the owner was publishing keeps its committed
    # cause and route through the retry: the same owner resubmits the same
    # merged PR, and the reviewer decision is still owed for that head.
    recovery_cause = (
        None
        if str(task.get("approved_head") or "").strip()
        else runtime_ai_status.merge_group_recovery_cause(task, status.get("handoffs"))
    )
    if not has_active_wait:
        task.pop("waiting_for", None)
    task.pop("approved_head", None)
    if recovery_cause is None:
        task.pop("merge_route", None)
    task["last_reopened_by"] = "Supervisor"
    task["last_reopened_reason"] = reopen_reason
    task["last_reopen_category"] = REOPEN_CATEGORY_CONTROL_PLANE_RECOVERY
    task["last_reopened_at"] = timestamp
    runtime_ai_status.settle_transition_worker_handoffs(
        status,
        task_id,
        participants={
            str(task.get("owner") or "").strip(),
            str(task.get("reviewer") or "").strip(),
        },
        timestamp=timestamp,
        exclude=(recovery_cause,) if recovery_cause is not None else (),
        include_untargeted=True,
    )
    if not commit_canonical_task_transition(config, status):
        return False
    sv.write_activity_log(
        config,
        {
            "type": "worker_handoff_seal_rejected",
            "task_id": task_id,
            "worker_run_id": worker_run_id,
            "reason": reason,
            "reopen_reason": reopen_reason,
            "category": REOPEN_CATEGORY_CONTROL_PLANE_RECOVERY,
            "detail": detail,
            "message": message,
        },
    )
    return True


def requeue_task_for_ci_repair(
    config: dict[str, Any],
    status: dict[str, Any],
    task: dict[str, Any],
    *,
    message: str,
    clear_approval: bool,
    requeued_head: str | None = None,
    requeued_candidate: dict[str, Any] | None = None,
    now_ts: float | None = None,
    allow_conflicted_review: bool = False,
    allow_failed_ci_review: bool = False,
) -> bool:
    sv = _supervisor_module()
    task_id = str(task.get("id") or "")
    status_tasks = status.get("tasks", []) or []
    if (
        not task_id
        or not any(item is task for item in status_tasks)
        or sv.task_is_human_gate(task)
        or bool(task.get("non_dispatchable"))
        or sv.is_human_gate_agent(task.get("owner"))
        or sv.task_has_unresolved_decision_obligation(config, task, status=status)
    ):
        return False

    task_status = str(task.get("status") or "").lower()
    from_review = False
    if task_status != "review_approved":
        # One canonical CI-repair transition entered from one more place, not a
        # second status guard. A review PR that conflicts with its base has no
        # merge commit, so GitHub runs no check on it -- the same "CI cannot
        # answer and only the owner can" failure as a queue ejection, one step
        # earlier in the lane. The guard widens for this named entry alone, and
        # only while the review is still unapproved and unqueued: an approved or
        # queued head is frozen and may only be moved by an explicit re-review.
        if not (
            (allow_conflicted_review or allow_failed_ci_review)
            and task_status == "review"
            and sv.review_submission_is_complete(config, task)
            and not str(task.get("approved_head") or "").strip()
            and task.get("merge_route") is None
        ):
            return False
        from_review = True

    task["status"] = "in_progress"
    task["last_update"] = sv.utc_now()
    task["next"] = message
    task.pop("ci_pending_since_ts", None)
    task.pop("ci_pending_since", None)
    task.pop("ci_pending_candidate", None)
    task["last_reopened_by"] = "Supervisor"
    task["last_reopened_reason"] = REOPEN_REASON_CONTROL_PLANE_RECOVERY
    task["last_reopen_category"] = REOPEN_CATEGORY_CONTROL_PLANE_RECOVERY
    task["last_reopened_at"] = sv.utc_now()
    task["ci_repair_last_requeued_ts"] = (
        datetime.now(UTC).timestamp() if now_ts is None else now_ts
    )
    if requeued_head is not None:
        task["ci_repair_requeued_head"] = requeued_head
    if requeued_candidate is not None:
        task["ci_repair_requeued_candidate"] = dict(requeued_candidate)
    stale_route = None
    if clear_approval:
        task.pop("approved_head", None)
        stale_route = task.pop("merge_route", None)
    if from_review:
        # `submit_review` opens a pending owner -> reviewer handoff. Returning
        # the task to its owner without resolving it would leave a reviewer
        # holding work that is no longer theirs, which is how a reviewer keeps
        # being woken for a task that is back in implementation.
        task.pop("waiting_for", None)
        runtime_ai_status.settle_transition_worker_handoffs(
            status,
            task_id,
            participants={
                str(task.get("owner") or "").strip(),
                str(task.get("reviewer") or "").strip(),
            },
            timestamp=task["last_update"],
        )
    elif runtime_ai_status.waiting_for_is_historical_resolved_pointer(task, status):
        task.pop("waiting_for", None)
    if not _supervisor_module().commit_canonical_task_transition(config, status):
        return False
    entry = (
        "review_ci_failure"
        if allow_failed_ci_review
        else ("conflicted_review" if allow_conflicted_review else "review_approved")
    )
    sv.write_activity_log(
        config,
        {
            "type": "ci_repair_requeued",
            "task_id": task_id,
            "message": message,
            "reason": REOPEN_REASON_CONTROL_PLANE_RECOVERY,
            "category": REOPEN_CATEGORY_CONTROL_PLANE_RECOVERY,
            "approval_cleared": clear_approval,
            "stale_merge_route_cleared": bool(stale_route),
            "entry": entry,
        },
    )
    return True
