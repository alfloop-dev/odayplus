#!/usr/bin/env python3
from __future__ import annotations
# ruff: noqa: F401,F821,I001,F841

import argparse
import atexit
import contextlib
import fcntl
import hashlib
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import uuid
from collections.abc import Sequence
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, NamedTuple
from zoneinfo import ZoneInfo

THIS_DIR = Path(__file__).resolve().parent
if str(THIS_DIR) not in sys.path:
    sys.path.insert(0, str(THIS_DIR))
SCRIPTS_DIR = THIS_DIR.parent / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

EXPECTED_AI_STATUS_PATH = (SCRIPTS_DIR / "ai_status.py").resolve()
existing_ai_status = sys.modules.get("ai_status")
if existing_ai_status is not None and Path(
    str(getattr(existing_ai_status, "__file__", ""))
).resolve() != EXPECTED_AI_STATUS_PATH:
    sys.modules.pop("ai_status", None)
import ai_status as runtime_ai_status

if Path(str(runtime_ai_status.__file__)).resolve() != EXPECTED_AI_STATUS_PATH:
    raise RuntimeError(
        "Supervisor must load ai_status from its immutable runtime: "
        f"expected {EXPECTED_AI_STATUS_PATH}, got {runtime_ai_status.__file__}"
    )
import model_rotation
from adapters import build_adapter
from adapters.base import DeliveryRequest
from approval_queue import (
    ensure_worker_deferred_approval,
    find_worker_deferred_approval,
    prune_stale_approvals,
    resolve_approval,
)
from branch_drift_alarms import check_branch_drift
from common import (
    agent_config_for,
    anchor_config_paths,
    authoritative_status_root,
    classify_reopen_reason,
    cmdline_is_supervisor_process,
    config_path,
    CONFIG_PATH_ENV_VAR,
    STATUS_ROOT_ENV_VAR,
    display_name_for,
    execution_context_files,
    generate_task_brief_content,
    is_control_plane_recovery_reason,
    is_github_cli_auth_failure,
    is_task_brief_stale,
    isoformat_utc,
    load_config,
    load_config_for_status_root,
    load_json,
    load_status,
    new_runtime_id,
    normalize_agent_id,
    parse_iso_timestamp,
    pid_is_alive,
    process_started,
    PROVIDER_CLI_FAMILY,
    provider_launcher_missing_cli,
    PROVIDER_LAUNCHER_MISSING_PATTERN,
    relpath,
    resolve_path,
    runtime_selection_refusal,
    RUNTIME_SELECTION_ENV_VAR,
    selected_shared_files,
    shell_quote,
    spawn_background_process,
    substantive_review_reopen_count,
    summarize_failure_reason,
    supervisor_lock_path,
    supervisor_pid_path,
    terminate_supervisor_processes,
    utc_now,
    validate_destination_context_path,
    validate_source_doc_path,
    validate_task_archive_ambiguity,
    worker_runtime_paths,
    write_activity_log,
    write_failure_evidence,
    write_json,
    REOPEN_CATEGORY_CONTROL_PLANE_RECOVERY,
    REOPEN_CATEGORY_OWNER_RESUME,
    REOPEN_CATEGORY_SUBSTANTIVE_REVIEW,
    REOPEN_REASON_CONTROL_PLANE_RECOVERY,
    REOPEN_REASON_OWNER_RESUME,
    REOPEN_REASON_REVIEW_FINDING,
    REOPEN_REASON_STALE_REVIEW_SHA,
    REOPEN_REASON_WORKTREE_LEASE_MISMATCH,
)
from coordination_file_watcher import sync_coordination_files
# The account-pool resolver (`agent_account_pool_id` and the three functions it
# is built from) and `review_is_independent` live in `dispatch_policy` rather
# than here: the canonical CLI has to answer "are these two names the same real
# account?" before it writes an assignment, and it must be able to do that
# without importing the supervisor. They stay bound in this module's namespace,
# which is the one every existing caller -- and every test patch point -- uses.
from dispatch_policy import (
    DISPATCH_STATUS_ACTIONS,
    REASON_HELPER_CLAIM,
    REASON_OWNED_FINALIZE,
    REASON_OWNED_IN_PROGRESS,
    REASON_OWNED_READY,
    REASON_REVIEW_READY,
    ROLE_HELPER,
    ROLE_OWNER,
    ROLE_REVIEWER,
    agent_account_pool_id,
    agent_provider_id,
    agent_quota_group_id,
    dispatch_reason_priority,
    dispatch_reason_role,
    is_execution_dispatch_reason,
    normalized_status_set,
    provider_dispatch_group_id,
    ready_dispatch_settings,
    review_is_independent,
    role_provider_block_reason,
    review_source_block_reason,
    task_closeout_is_frozen,
    task_priority_rank,
    task_review_source_identity,
)
from github_reconciliation import (
    CI_FAILURE,
    CI_PENDING,
    CI_UNRESOLVED,
    FAILURE_CONCLUSIONS,
    HEAD_MISMATCH,
    HEAD_UNRESOLVED,
    MISSING_APPROVED_HEAD,
    PR_NOT_MERGED,
    READY,
    SUCCESS_CONCLUSIONS,
    correlate_merge_group_task,
    evaluate_finalize_gate,
    fetch_merge_group_runs,
    parse_merge_group_pr_number,
    poll_merge_group_runs,
    reconcile_merge_group_runs,
)
import status_transition
import dispatch as dispatch_ops
import worker_lifecycle
import release_lease_integration

import dispatch_engine
import worker_workspace
import worker_failure_policy
import capacity_controller

_WORKSPACE_HELPER_FUNCTIONS = [
"_atomic_copy_context_file",
"_atomic_replace_context_bytes",
"_atomic_write_context_text",
"_blocking_dirt_entries",
"_classify_processes_in_worktree",
"_classify_worktree_dirt",
"_clear_worktree_lease_block",
"_create_worker_worktree",
"_describe_dirt_entries",
"_detached_head_is_merged",
"_dirty_worktree_detail",
"_existing_worktree_for_branch",
"_file_or_dir_hash",
"_forget_orphan_reap",
"_generated_collaboration_guide",
"_generated_worker_task_brief",
"_git_commit_oid",
"_git_operation_in_progress",
"_git_output",
"_git_worktree_records",
"_is_reusable_dirt_entry",
"_is_skipped_dirty_worktree",
"_is_tracked_in_worktree",
"_is_valid_sha256",
"_lease_status_kind",
"_normalize_materialized_paths",
"_orchestrator_materialized_paths",
"_parse_porcelain_entries",
"_prune_worktree_lease_blocks",
"_quarantine_and_preserve_dirty_worktree",
"_signal_orphan_holders",
"_quarantine_refused",
"QuarantineOutcome",
    "_record_worktree_lease_block",
    "_refresh_reused_worker_worktree",
    "_run_git_network_command",
"_scan_process_paths_in_root",
"_task_board_settlement_index",
"_task_brief_context_candidates",
"_task_id_slug",
"_task_settlement",
"_worker_worktree_base_root",
"_worker_base_cache_key",
"_worktree_record_branch",
"_worktree_matches_repo_common_dir",
"_worktree_task_id",
"materialize_worker_context_files",
"observe_worker_worktree_activity",
    "launch_protection_refusal",
    "prepare_worker_workspace",
    "prune_orphan_worktrees",
    "_dead_owner_continuation_eligible",
    "WorkerHandoffSeal",
    "seal_worker_handoff",
    "record_unsealed_worker_handoff",
    "clear_unsealed_worker_handoff",
    "sealed_owner_continuation_allowed",
"branch_name_is_usable",
"canonical_task_record",
"resolve_worker_base",
"resolve_frozen_evidence_base",
"worker_task_branch",
"worker_task_repository_binding",
"worker_task_repo_root",
"worker_task_worktree_path",
"worker_worktree_housekeeping_settings",
"worker_worktree_settings",
]
_FAILURE_HELPER_FUNCTIONS = [
"_deferred_tool_broker_decision",
"_deferred_tool_suggested_rule",
"_deferred_tool_use_receipt",
"_dispatch_pause_bucket",
"_failure_streak_key",
"_has_explicit_failure_evidence",
"_load_runtime_marker",
"_lookup_worker_record",
"_parse_iso_utc",
"_provider_guardrail_bucket",
"_task_failure_streak_bucket",
"_settle_fenced_sibling_worker",
"agent_auto_dispatch_block_reason",
"agent_can_take_task",
"task_has_unresolved_decision_obligation",
"agent_dispatch_disabled",
"agent_dispatch_paused",
"agent_open_task_counts",
"auto_dispatch_block_is_temporary_capacity",
"classify_worker_failure",
"clear_provider_dispatch_pause",
"clear_task_failure_streak",
"clear_task_failure_streaks_for_task",
"commit_canonical_task_transition",
"correlate_deferred_tool_approval",
"current_provider_dispatch_pause",
"detect_worker_failure",
"disabled_dispatch_agent_keys",
"expire_provider_dispatch_pauses",
"fence_account_pool_workers",
"first_viable_agent",
"get_agent_reassignment_candidates",
"is_allowed_rate_limit_event",
"is_antigravity_provider",
"is_antigravity_quota_banner",
"is_auth_failure_kind",
"is_captured_orchestrator_record",
"is_claude_provider",
"is_claude_session_limit_banner",
"is_pi_provider",
"is_pi_usage_limit_banner",
"is_provider_quota_banner",
"zero_exit_run_may_report_quota_banner",
"detect_zero_exit_provider_quota_banner",
"is_cloud_run_quota_error",
"is_human_gate_agent",
"is_interrupted_failure_kind",
"is_provider_config_failure_kind",
"is_provider_unavailable_failure_kind",
"is_retryable_capacity_failure_kind",
"is_structured_successful_worker",
"is_terminal_quota_failure_kind",
"is_tool_command_output_failure_line",
"is_transient_infra_reason",
"known_agent_display_names",
"mark_account_pool_cooldown",
"mark_provider_dispatch_paused",
"reassign_tasks_after_review_churn",
"substantive_review_reopen_count",
"is_control_plane_recovery_reason",
"classify_reopen_reason",
"configured_account_pool_auth_hash",
"normalized_mapping_values",
"parse_quota_retry_hint",
"persist_task_reassignment",
"positive_runtime_counts",
"provider_auth_identity_hash",
"provider_dispatch_paused",
"provider_guardrail_settings",
"queue_lease_expiry",
"record_account_pool_canary_success",
"acknowledge_dispatched_retry",
"pending_dispatch_failure",
"record_task_failure_streak",
"record_worker_runtime_measurement",
"refresh_worker_lease",
"requeue_stale_manual_pending_worker",
"resolve_task_progress_head",
"resume_claude_worker",
"supersede_worker_without_execution_authority",
"supersede_worker_without_queue_event",
"worker_slot_left_logical_pool",
"should_pause_dispatch_for_failure_kind",
"sidecar_only_agent_names",
"successful_worker_exit_outcome",
"sync_dispatched_task_status",
"sync_preempted_task_status",
"sync_status_pipeline",
"task_claims_ready_without_handoff",
"task_progress_fingerprint",
"task_progress_snapshot",
"update_worker_runtime_markers",
"worker_dispatch_task_snapshot",
"worker_has_terminated_background_tasks",
"BACKGROUND_TASK_TERMINATED_PATTERN",
"blocker_auto_recovery_authorized",
"worker_heartbeat_is_stale",
"worker_is_review_dispatch",
"worker_lease_expiry",
"worker_lease_is_expired",
"worker_reassignment_settings",
"review_churn_settings",
"worker_runner_succeeded",
"worker_log_scan_should_be_skipped",
"worker_was_terminated",
"worker_runtime_metrics_bucket",
"worker_runtime_settings",
"worker_supports_approval_resume",
"worker_writer_pids",
"worker_writers_are_alive",
"terminate_worker_writers",
"write_status_snapshot_if_current",
]

for _workspace_name in _WORKSPACE_HELPER_FUNCTIONS:
    if hasattr(worker_workspace, _workspace_name):
        globals()[_workspace_name] = getattr(worker_workspace, _workspace_name)

for _failure_name in _FAILURE_HELPER_FUNCTIONS:
    if hasattr(worker_failure_policy, _failure_name):
        globals()[_failure_name] = getattr(worker_failure_policy, _failure_name)

_back_up_dead_worker_worktree = worker_workspace.preserve_dead_worker_worktree


def preserve_dead_worker_worktree(*args: Any, **kwargs: Any) -> QuarantineOutcome:
    """``worker_workspace.preserve_dead_worker_worktree``, which reports each backup it has made to the running loop.

    Whoever settles dead workers one by one calls it, and what they return does
    not tell a backup from a worktree that had nothing to back up.
    """
    outcome = _back_up_dead_worker_worktree(*args, **kwargs)
    if outcome:
        report_item_on_disk()
    return outcome


# Keep the canonical status-write boundary text in this file for existing
# source-based supervisor invariants.
def write_status_snapshot_if_current(config: dict[str, Any], status: dict[str, Any]) -> bool:
    status_path = config_path(config, "status_file")
    lock_path = status_path.with_name(f"{status_path.name}.lock")
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    expected_revision = status.get(STATUS_WRITE_REVISION_FIELD)

    with lock_path.open("a+", encoding="utf-8") as lock_handle:
        fcntl.flock(lock_handle.fileno(), fcntl.LOCK_EX)
        try:
            latest = load_json(status_path, default={}) or {}
            actual_revision = latest.get(STATUS_WRITE_REVISION_FIELD)
            if (
                expected_revision is not None
                and actual_revision is not None
                and actual_revision != expected_revision
            ):
                status.clear()
                status.update(latest)
                write_activity_log(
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
            write_json(status_path, status)
            return True
        finally:
            fcntl.flock(lock_handle.fileno(), fcntl.LOCK_UN)


def sync_status_pipeline(config: dict[str, Any], *, review_gate_task_id: str | None = None) -> bool:
    if review_gate_task_id is None:
        return status_transition.sync_status_pipeline(config)
    return status_transition.sync_status_pipeline(config, review_gate_task_id=review_gate_task_id)


def sync_dispatched_task_status(config: dict[str, Any], event: dict[str, Any]) -> bool:
    return status_transition.sync_dispatched_task_status(config, event)


def sync_status_snapshot_dict(config: dict[str, Any], status: dict[str, Any], latest: dict[str, Any]) -> None:
    status_transition.sync_status_snapshot_dict(config, status, latest)


def commit_canonical_task_transition(config: dict[str, Any], status: dict[str, Any]) -> bool:
    if not write_status_snapshot_if_current(config, status):
        return False
    if not sync_status_pipeline(config):
        try:
            latest = load_status(config)
            schema = config.get("schema", {}) or {} if isinstance(config, dict) else {}
            tasks_path = schema.get("tasks_path", "tasks")
            if isinstance(latest, dict) and tasks_path in latest:
                sync_status_snapshot_dict(config, status, latest)
        except Exception:
            pass
        return False
    try:
        latest = load_status(config)
        schema = config.get("schema", {}) or {} if isinstance(config, dict) else {}
        tasks_path = schema.get("tasks_path", "tasks")
        if isinstance(latest, dict) and tasks_path in latest:
            sync_status_snapshot_dict(config, status, latest)
        else:
            return False
    except Exception:
        return False
    return True


def release_dead_helper_claims(
    config: dict[str, Any],
    state: dict[str, Any],
    status: dict[str, Any] | None = None,
) -> tuple[bool, bool]:
    """Release helper execution leases whose launched run is no longer live.

    Returns ``(released, committed)``. One boolean cannot separate "nothing to
    release" from "the canonical commit failed", and callers must treat the
    second as fatal for the tick: the leases have already been popped out of
    the in-memory ``status`` (and out of every ``tasks`` list derived from it),
    so continuing would compute capacity and dispatch against a lease-free view
    that was never persisted.
    """
    if status is None:
        status = load_status(config)
    schema = config.get("schema", {}) or {}
    tasks_path = schema.get("tasks_path", "tasks")
    task_id_field = schema.get("task_id_field", "id")
    tasks = [task for task in status.get(tasks_path, []) if isinstance(task, dict)]
    released_claim_ids = set(
        capacity_controller.helper_claim_task_ids_to_release(
            config,
            tasks,
            state,
            task_id_field=task_id_field,
        )
    )
    if not released_claim_ids:
        return False, True
    for task in tasks:
        if str(task.get(task_id_field) or task.get("id") or "") in released_claim_ids:
            task.pop("helper_execution_lease", None)
    if not commit_canonical_task_transition(config, status):
        return False, False
    for task_id in sorted(released_claim_ids):
        write_activity_log(
            config,
            {
                "type": "helper_claim_released",
                "task_id": task_id,
                "message": "Helper execution lease released because its launched run is no longer live.",
            },
        )
    return True, True


def reconcile_capacity_controller(
    config: dict[str, Any],
    state: dict[str, Any],
    provider_report: dict[str, Any] | None = None,
) -> bool:
    """Run the governed capacity Chair and materialize its bounded sidecars."""
    if provider_report is None:
        provider_report = load_provider_report(config)
    status = load_status(config)
    schema = config.get("schema", {}) or {}
    tasks_path = schema.get("tasks_path", "tasks")
    task_id_field = schema.get("task_id_field", "id")
    _released, claims_committed = release_dead_helper_claims(config, state, status)
    if not claims_committed:
        # Pre-refactor behaviour: a rejected CAS or a failed pipeline sync
        # aborts the reconcile. `status` no longer carries the leases we just
        # popped, so letting the Chair size capacity from it would be sizing
        # against a release that never reached disk.
        return False
    tasks = [task for task in status.get(tasks_path, []) if isinstance(task, dict)]
    runnable_task_ids = canonical_dispatchable_task_ids(config, tasks)
    controller, state_changed = capacity_controller.evaluate_chair(
        config, state, tasks, runnable_tasks=runnable_task_ids, provider_report=provider_report
    )
    additions = capacity_controller.sidecar_candidates(
        config, state, tasks, runnable_tasks=runnable_task_ids, provider_report=provider_report
    )
    if additions:
        known = {str(task.get(task_id_field) or task.get("id") or "") for task in tasks}
        additions = [
            task
            for task in additions
            if (
                str(task.get(task_id_field) or task.get("id") or "") not in known
                and load_archived_task(str(task.get(task_id_field) or task.get("id") or "")) is None
            )
        ]
    if additions:
        status.setdefault(tasks_path, []).extend(additions)
        if not commit_canonical_task_transition(config, status):
            return state_changed
        for task in additions:
            write_activity_log(
                config,
                {
                    "type": "capacity_sidecar_created",
                    "task_id": task.get("id"),
                    "parent_task_id": task.get("helper_parent"),
                    "message": "Capacity Chair created a bounded diagnostic sidecar.",
                },
            )
        state_changed = True
    if state_changed:
        state.setdefault("capacity_controller", {}).update(controller)
    return state_changed


from github_bus import sync_github_bus
from provider_permissions import (
    provider_capabilities as build_provider_capabilities,
)
from provider_permissions import write_provider_capabilities
from provider_runtime import (
    claude_runtime_env,
    codex_config_health,
    configured_provider_binary,
    provider_config,
    provider_config_entry,
    provider_key,
    provider_section,
    provider_uses_claude_cli,
)
from rebase_helper import continue_or_skip_empty
from runtime_state import (
    ACTIVE_WORKER_STATUSES,
    LOOP_PROGRESS,
    PUBLISH_HEARTBEAT_CLOCK_KEY,
    active_worker_statuses,
    compact_worker_history,
    enqueue_event,
    is_proven_supervisor_record_of,
    is_supervisor_record_of,
    load_approval_state,
    load_event_queue,
    load_runtime_state,
    normalize_loop_seq,
    _reset_queue_record_for_redispatch,
    queue_event_holders,
    queue_event_moved_from_worker,
    queue_event_record,
    replace_event_queue,
    runtime_state_transaction_lock,
    save_runtime_state,
    supervisor_process_record,
    write_runtime_state,
)
from scratch_cleanup import maintain_worker_scratch
from task_archive import TaskResolver, load_archived_task
from watch_events import (
    _review_submission_binding,
    enqueue_runtime_events_enabled,
    handoff_key,
    is_role_notification,
    pending_handoffs,
    queue_delivery_event,
    render_wakeup_message,
    run_scan,
    stale_role_notification_reason,
    trim_seen_events,
)

# Set once the boot reconciliation pass has run in THIS process. Deliberately a
# process global rather than runtime state: every new supervisor process needs its
# own boot pass, so this must reset on restart and must not persist to state.json.
_BOOT_RECONCILED = False

SIDECAR_READY_PRIORITY_OFFSET = 10
STATUS_WRITE_REVISION_FIELD = "_status_write_revision"
# Max time the antigravity model-rotation will treat a pool as exhausted before
# re-probing it. Kept SHORT because Gemini's 5-hour limit is a rolling window
# that recovers within minutes — a longer cooldown (e.g. trusting the error's
# "Resets in Xh" hint) falsely locks an already-recovered pool for hours.
ROTATION_PROBE_COOLDOWN_SECONDS = 1800
SESSION_ID_PATTERNS = [
    re.compile(r'"session_id"\s*:\s*"([^"]+)"'),
    re.compile(r'"sessionId"\s*:\s*"([^"]+)"'),
]
URL_PATTERN = re.compile(r"https://github\.com/[^\s)]+")
# pi (`openai-codex` provider) usage-limit banner. pi prints this one line and
# still exits 0, so it is only ever seen through the zero-exit quota scan in
# `detect_zero_exit_provider_quota_banner`; listing it below as well keeps a
# non-zero pi exit from hiding the same banner. Line-anchored on pi's own
# "Codex error:" prefix so a quoted or grepped copy in task output does not
# match.
PI_USAGE_LIMIT_PATTERN = re.compile(
    r"^codex\s+error:\s*the\s+usage\s+limit\s+has\s+been\s+reached\b",
    re.IGNORECASE,
)
WORKER_FAILURE_PATTERNS = (
    re.compile(r"^Error when talking to gemini api\b", re.IGNORECASE),
    PI_USAGE_LIMIT_PATTERN,
    re.compile(r'"error"\s*:\s*"rate_limit"', re.IGNORECASE),
    re.compile(r'"type"\s*:\s*"rate_limit_event"', re.IGNORECASE),
    re.compile(r'"error"\s*:\s*"authentication_failed"', re.IGNORECASE),
    re.compile(r"quota exceeded", re.IGNORECASE),
    re.compile(r"free daily quota has been reached", re.IGNORECASE),
    re.compile(r"free tier quota exceeded", re.IGNORECASE),
    re.compile(r"you have no quota", re.IGNORECASE),
    re.compile(r"^Failed to authenticate\b", re.IGNORECASE),
    re.compile(r"\bnot authenticated\b", re.IGNORECASE),
    re.compile(r"invalid authentication credentials", re.IGNORECASE),
    # pi's not-logged-in exits; anchored so quoted or grepped copies don't match.
    re.compile(r"^No models available\.\s+Use /login\b", re.IGNORECASE),
    re.compile(r"^No API key found for [A-Za-z0-9_.-]+\.?$", re.IGNORECASE),
    re.compile(
        r"^reason:\s*.*\b("
        r"terminalquotaerror|retryablequotaerror|quota_exhausted|resource_exhausted|"
        r"you have exhausted your capacity|no capacity available for model|"
        r"timed out|etimedout|econnreset|unauthorized"
        r")\b",
        re.IGNORECASE,
    ),
    re.compile(r"^status:\s*(401|429)\b", re.IGNORECASE),
    re.compile(r"^(?:you(?:'ve| have)\s+)?hit your(?:\s+\w+)?\s+limit\b", re.IGNORECASE),
    re.compile(r"^Error loading config\.toml\b", re.IGNORECASE),
    re.compile(r"^An unexpected critical error occurred", re.IGNORECASE),
    re.compile(r"^(?:Error|error|fatal):", re.IGNORECASE),
    re.compile(r"^terminating \d+ background task\(s\) on exit\b", re.IGNORECASE),
    PROVIDER_LAUNCHER_MISSING_PATTERN,
)
WORKER_FAILURE_FALSE_POSITIVE_PATTERNS = (
    re.compile(r"^(?:result|error|audit):\s+Optional\[Dict\[str,\s*Any\]\]\s*=\s*None,?$", re.IGNORECASE),
    re.compile(r"^error:\s+BFF?[A-Za-z0-9_]*Error[A-Za-z0-9_]*,?$", re.IGNORECASE),
    re.compile(r"^error:\s+[A-Za-z_][A-Za-z0-9_<>{}\[\], :|?]+?\|\s*null$", re.IGNORECASE),
    re.compile(r"^[+-]?\s*console\.error\(", re.IGNORECASE),
    re.compile(r"^[+-]\s*[A-Za-z_][A-Za-z0-9_.]*\s*=\s*", re.IGNORECASE),
    re.compile(
        r"^[A-Za-z_][A-Za-z0-9_.]*\s*=\s*(?:[rubf]{0,4})(?:'''|\"\"\"|'|\")",
        re.IGNORECASE,
    ),
    re.compile(r"^-\s+\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z\s+·\s+", re.IGNORECASE),
    re.compile(r"\bauto-reassigned\b.*\bafter repeated\b", re.IGNORECASE),
    re.compile(r"\bcloud\s+run\b.*\bquota\b", re.IGNORECASE),
    re.compile(r"^[+-]\s+.*"),
    re.compile(r"^\s*(?:raise|assert|except|def|return|self\.assert)\b", re.IGNORECASE),
    # Assertion diagnostics quote expected CLI output, not provider authority.
    re.compile(r"^AssertionError:\s+expected\b", re.IGNORECASE),
)
SEARCH_RESULT_JSON_FIELD_PATTERN = re.compile(
    r"^(?:[^:\s][^:]*:)?\d+[:-]\s*\"[A-Za-z0-9_]+\"\s*:\s*",
    re.IGNORECASE,
)
JSON_FIELD_LINE_PATTERN = re.compile(
    r"^\"[A-Za-z0-9_]+\"\s*:\s*",
    re.IGNORECASE,
)
SEARCH_RESULT_LOG_JSON_PATTERN = re.compile(
    r"^[^\s:]+\.log:\d+[:-]\s*\{",
    re.IGNORECASE,
)
COMMAND_OUTPUT_EXIT_LINE_PATTERN = re.compile(r"^exited\s+\d+\s+in\s+\S+:", re.IGNORECASE)

LOCAL_TZ = ZoneInfo("Asia/Taipei")
SUPERVISOR_LOG_QUIET = False
GENERIC_WORKER_EXIT_REASON = "Worker exited before the task reached a terminal status."
NO_PROGRESS_WORKER_EXIT_REASON = (
    "Worker exited successfully without the required task lifecycle transition or meaningful progress."
)
PLANNING_STATE_FILE = THIS_DIR / "planning-state.json"
_UNSET = object()


# Held open for the lifetime of the winning supervisor process. The advisory
# flock is released automatically by the kernel when the process exits (or is
# killed), so a crashed supervisor never leaves the lock stuck.
_SINGLETON_LOCK_HANDLE: Any = None


def acquire_singleton_lock(config: dict[str, Any]) -> bool:
    """Acquire the exclusive supervisor singleton lock.

    Returns True if this process is now the sole supervisor, False if another
    live supervisor already holds the lock (in which case the caller should
    exit WITHOUT touching the shared pid file or runtime state). This is the
    race-proof single-instance guard that covers every launch path
    (cron/tmux/run-supervisor.sh and the watchdog's direct spawn), replacing
    the PID-ordering heuristic that broke under PID wraparound.
    """
    global _SINGLETON_LOCK_HANDLE
    path = supervisor_lock_path(config)
    path.parent.mkdir(parents=True, exist_ok=True)
    handle = open(path, "a+", encoding="utf-8")
    try:
        fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        handle.close()
        return False
    _SINGLETON_LOCK_HANDLE = handle
    try:
        handle.seek(0)
        handle.truncate()
        handle.write(f"{os.getpid()}\n")
        handle.flush()
    except OSError:
        pass
    return True


def write_supervisor_pid(config: dict[str, Any]) -> None:
    path = supervisor_pid_path(config)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(f"{os.getpid()}\n", encoding="utf-8")


def _this_supervisor_process() -> dict[str, Any]:
    return supervisor_process_record(os.getpid(), process_started(os.getpid()))


def clear_supervisor_pid(config: dict[str, Any]) -> None:
    path = supervisor_pid_path(config)
    if not path.exists():
        return
    try:
        current = path.read_text(encoding="utf-8").strip()
    except OSError:
        return
    if current == str(os.getpid()):
        try:
            state = load_runtime_state(config)
            supervisor_state = state["supervisor"]
            # One that failed before its first record was saved finds that of its
            # predecessor, which may have had this very pid, and leaves it alone.
            if is_proven_supervisor_record_of(supervisor_state, _this_supervisor_process()):
                supervisor_state["lifecycle"] = "stopping"
                supervisor_state["last_heartbeat_at"] = utc_now()
                _save_supervisor_heartbeat_state(config, state)
        except Exception:
            pass
        path.unlink(missing_ok=True)


def terminate_other_supervisors(config: dict[str, Any]) -> None:
    """Terminate every other matching supervisor process except this one.

    Called only by the process that just won the singleton flock, so killing all
    other matches (rather than only lower-PID "older" ones) is safe and clears
    any lock-less straggler from an earlier code version. The previous
    pid < current_pid heuristic silently failed under PID wraparound, which let a
    later-started supervisor with a smaller PID coexist with an earlier one.
    """
    current_pid = os.getpid()
    terminated = terminate_supervisor_processes(THIS_DIR.parent.resolve(), exclude_pid=current_pid)
    for pid in terminated:
        write_activity_log(
            config,
            {
                "type": "supervisor_replaced",
                "message": f"Terminated older supervisor process {pid} while starting {current_pid}.",
                "old_pid": pid,
                "new_pid": current_pid,
            },
        )


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Run the local orchestrator supervisor loop.")
    parser.add_argument(
        "--config",
        default=None,
        help="authoritative config path (defaults to ORCH_CONFIG_PATH, then repository config)",
    )
    parser.add_argument("--once", action="store_true")
    parser.add_argument("--no-watch", action="store_true", help="Process the event queue without running watch_events first.")
    parser.add_argument("--replay", action="store_true", help="Pass replay through to watch_events for the first scan.")
    parser.add_argument(
        "--poll-interval",
        type=float,
        default=None,
        help=(
            "Override supervisor poll interval in seconds. Values below "
            "config.supervisor.poll_interval_seconds require --allow-fast-poll."
        ),
    )
    parser.add_argument(
        "--allow-fast-poll",
        action="store_true",
        help=(
            "Authorize --poll-interval below the configured value. Reserved for "
            "ad-hoc incident debugging; do not use for steady-state runs."
        ),
    )
    parser.add_argument("--quiet", action="store_true", help="Suppress terminal heartbeat output.")
    parser.add_argument("--verbose", action="store_true", help="Print active worker and queue details each tick.")
    parser.add_argument("--clear-provider-pause", default=None, help="Manually clear one provider dispatch pause.")
    return parser.parse_args()


CONFIG_DEFAULT_POLL_INTERVAL_SECONDS = 300.0
DEFAULT_HEARTBEAT_WARN_GRACE_SECONDS = 60.0


class FastPollNotAllowedError(SystemExit):
    """Raised when --poll-interval is below config without --allow-fast-poll."""


def resolve_poll_interval(
    config: dict[str, Any],
    *,
    cli_value: float | None,
    allow_fast_poll: bool,
) -> tuple[float, str]:
    configured = float(
        config.get("supervisor", {}).get(
            "poll_interval_seconds", CONFIG_DEFAULT_POLL_INTERVAL_SECONDS
        )
    )
    if cli_value is None:
        return configured, "config"
    if cli_value <= 0:
        raise FastPollNotAllowedError(
            f"--poll-interval must be positive (got {cli_value})."
        )
    if cli_value < configured and not allow_fast_poll:
        raise FastPollNotAllowedError(
            f"--poll-interval={cli_value}s is below config.supervisor.poll_interval_seconds={configured}s. "
            "Pass --allow-fast-poll to authorize an ad-hoc fast cadence, or update config.json "
            "if this is a steady-state change."
        )
    return cli_value, "cli"


def resolve_heartbeat_warn_after_seconds(
    config: dict[str, Any],
    *,
    poll_interval: float | None = None,
) -> float:
    """Resolve a heartbeat warning threshold for the effective poll cadence.

    A supervisor can only observe a missed heartbeat on its next poll, so the
    warning floor is one full effective poll interval plus a small grace period.
    Keep explicitly configured thresholds that meet that floor, while clamping
    legacy values below it.  The inclusive boundary is intentional: a value
    exactly at the floor is already valid and must not jump to a different
    rule than a value just above it.
    """
    base_poll = (
        float(poll_interval)
        if poll_interval is not None and poll_interval > 0
        else float(
            config.get("supervisor", {}).get(
                "poll_interval_seconds", CONFIG_DEFAULT_POLL_INTERVAL_SECONDS
            )
        )
    )
    minimum_warn = base_poll + DEFAULT_HEARTBEAT_WARN_GRACE_SECONDS
    raw_warn = config.get("supervisor", {}).get("heartbeat_warn_after_seconds")
    if raw_warn is not None:
        configured_warn = float(raw_warn)
        return max(minimum_warn, configured_warn)
    return minimum_warn


def console_log(message: str, *, quiet: bool = False) -> None:
    if quiet:
        return
    timestamp = datetime.now(LOCAL_TZ).strftime("%Y-%m-%d %H:%M:%S")
    print(f"[{timestamp}] {message}", flush=True)


parse_runtime_timestamp = parse_iso_timestamp


def heartbeat_lag_seconds(previous_heartbeat: str | None, current_heartbeat: str | None) -> float | None:
    previous_dt = parse_runtime_timestamp(previous_heartbeat)
    current_dt = parse_runtime_timestamp(current_heartbeat)
    if previous_dt is None or current_dt is None:
        return None
    return max(0.0, (current_dt - previous_dt).total_seconds())


def watchdog_safe_mode_active(state: dict[str, Any], now: datetime | None = None) -> bool:
    watchdog = state.get("watchdog", {}) if isinstance(state.get("watchdog"), dict) else {}
    safe_mode_until = parse_runtime_timestamp(str(watchdog.get("safe_mode_until") or ""))
    if safe_mode_until is None:
        return False
    now_dt = now or datetime.now(UTC)
    return now_dt.astimezone(UTC) < safe_mode_until.astimezone(UTC)


def record_watchdog_safe_mode_observed(config: dict[str, Any], state: dict[str, Any], now: str) -> bool:
    watchdog = state.setdefault("watchdog", {})
    safe_mode_until = str(watchdog.get("safe_mode_until") or "").strip()
    if not safe_mode_until:
        return False
    if watchdog.get("last_safe_mode_observed_until") == safe_mode_until:
        return False
    watchdog["last_safe_mode_observed_until"] = safe_mode_until
    write_activity_log(
        config,
        {
            "type": "watchdog_safe_mode_dispatch_suppressed",
            "message": f"Watchdog safe mode suppresses new supervisor dispatch until {safe_mode_until}.",
            "safe_mode_until": safe_mode_until,
            "reason": watchdog.get("safe_mode_reason"),
        },
    )
    return True


def format_runtime_timestamp_local(ts: str | None) -> str:
    dt = parse_runtime_timestamp(ts)
    if dt is None:
        return "-"
    return dt.astimezone(LOCAL_TZ).strftime("%Y-%m-%d %H:%M:%S")


def summarize_runtime(state: dict[str, Any], approval_state: dict[str, Any]) -> dict[str, Any]:
    workers = state.get("workers", {}) or {}
    queue_events = state.get("queue", {}).get("events", {}) or {}
    pending_approvals = approval_state.get("pending", []) or []
    active_workers = [
        {
            "run_id": run_id,
            "task_id": worker.get("task_id"),
            "agent_id": worker.get("agent_id"),
            "provider": worker.get("provider"),
            "status": worker.get("status"),
        }
        for run_id, worker in workers.items()
        if worker.get("status") in ACTIVE_WORKER_STATUSES
    ]
    queue_items = [
        {
            "event_id": event_id,
            "status": record.get("status"),
            "run_id": record.get("run_id"),
            "error": record.get("error"),
        }
        for event_id, record in queue_events.items()
        if str(record.get("status") or "") not in {"completed", "done"}
    ]
    return {
        "active_worker_count": len(active_workers),
        "queue_count": len(queue_items),
        "pending_approval_count": len(pending_approvals),
        "active_workers": active_workers,
        "queue_items": queue_items,
    }


def refresh_dashboard_runtime_artifacts(config: dict[str, Any]) -> None:
    try:
        status_state = runtime_ai_status.load_state()
        runtime_ai_status.write_dashboard_bundle(status_state)
        runtime_ai_status.sync_docs_site(status_state)
    except Exception as exc:
        console_log(
            f"dashboard bundle refresh failed: {type(exc).__name__}: {exc}",
            quiet=SUPERVISOR_LOG_QUIET,
        )


def safe_load_approval_state(config: dict[str, Any]) -> dict[str, Any]:
    try:
        return load_approval_state(config)
    except KeyError:
        return {"pending": [], "history": []}


def event_dispatch_mode(event: dict[str, Any]) -> str:
    metadata = event.get("metadata") if isinstance(event.get("metadata"), dict) else {}
    planning = metadata.get("planning")
    if isinstance(planning, dict) and planning:
        return "planning"
    coordination = metadata.get("coordination")
    if isinstance(coordination, dict) and coordination:
        return "coordination"
    reason = str(event.get("reason") or "").strip()
    if reason.startswith("discussion_planning_"):
        return "planning"
    if reason.startswith("coordination:"):
        return "coordination"
    return "execution"


def worker_dispatch_mode(worker: dict[str, Any]) -> str:
    if worker_is_discussion_planning(worker):
        return "planning"
    if worker_is_coordination_dispatch(worker):
        return "coordination"
    return "execution"


def empty_mode_occupancy() -> dict[str, dict[str, int]]:
    return {
        "planning": {"running": 0, "pending": 0, "queued": 0},
        "execution": {"running": 0, "pending": 0, "queued": 0},
        "coordination": {"running": 0, "pending": 0, "queued": 0},
    }


def mode_has_activity(bucket: dict[str, Any] | None) -> bool:
    if not isinstance(bucket, dict):
        return False
    return any(int(bucket.get(key) or 0) > 0 for key in ("running", "pending", "queued"))


def compute_mode_occupancy(config: dict[str, Any], state: dict[str, Any]) -> dict[str, dict[str, int]]:
    occupancy = empty_mode_occupancy()
    # Deliberately NOT `active_worker_statuses(config)`. That floor exists so a
    # live worker is never mistaken for a finished one -- a safety question. This
    # is not one: occupancy decides whether the execution lane looks busy enough
    # to keep focus off planning, and a manual-inbox record parked with no PID is
    # not executing anything. Widening it here would hold focus on execution for
    # work nobody is doing (see
    # SupervisorRuntimeFocusTests.test_discussion_planning_focus_overrides_execution_draining).
    settings = ready_dispatch_settings(config)
    active_statuses = {str(value) for value in settings.get("active_worker_statuses", [])}
    active_statuses.update({"started", "suspended_approval", "fallback"})
    pending_worker_statuses = {"waiting_approval", "manual_pending", "suspended_approval", "retry_backoff"}
    active_event_ids: set[str] = set()

    for worker in state.get("workers", {}).values():
        status = str(worker.get("status") or "")
        if status not in active_statuses:
            continue
        mode = worker_dispatch_mode(worker)
        bucket = occupancy.setdefault(mode, {"running": 0, "pending": 0, "queued": 0})
        if status in pending_worker_statuses:
            bucket["pending"] += 1
        else:
            bucket["running"] += 1
        event_id = str(worker.get("queue_event_id") or "").strip()
        if event_id:
            active_event_ids.add(event_id)

    queue_records = state.get("queue", {}).get("events", {}) or {}
    pending_queue_statuses = {"started", "manual_pending", "waiting_approval", "suspended_approval", "retry_backoff", "stalled", "fallback"}
    try:
        queued_events = load_event_queue(config)
    except KeyError:
        queued_events = []

    for event in queued_events:
        event_id = str(event.get("event_id") or "").strip()
        if not event_id:
            continue
        record = queue_records.get(event_id, {})
        record_status = str(record.get("status") or "queued")
        if record_status in {"completed", "failed", "done"}:
            continue
        if event_id in active_event_ids:
            continue
        mode = event_dispatch_mode(event)
        bucket = occupancy.setdefault(mode, {"running": 0, "pending": 0, "queued": 0})
        if record_status in pending_queue_statuses:
            bucket["pending"] += 1
        else:
            bucket["queued"] += 1

    return occupancy


_LOADED_PROVENANCE: dict[str, str | None] | None = None
_TREE_PROVENANCE_CACHE: tuple[float, dict[str, str | None]] | None = None
#: The tree is polled for drift, not for every heartbeat. Drift matters within
#: minutes, and a `git rev-parse` per heartbeat is a fork per tick for a value
#: that changes when a person moves the checkout.
TREE_PROVENANCE_MAX_AGE_SECONDS = 300.0


def runtime_provenance() -> dict[str, str | None]:
    """What this process actually loaded, so nobody has to infer it.

    A supervisor loads its code once at import and its config once at startup,
    while the checkout underneath it keeps moving. "Is the running supervisor
    the one with the fix?" was answered wrongly twice on 2026-08-20 - once from
    a process start time that turned out to predate a fast-forward by 36
    seconds, once from a `pgrep` that matched the observer's own command line.
    Both were reasoning about the artifact instead of asking the process.

    Recorded once per heartbeat: the commit the loaded code came from, and a
    digest of the config document in force. Neither is a guess.
    """
    global _TREE_PROVENANCE_CACHE
    import subprocess
    import time as _time

    from common import ROOT as _root

    cached = _TREE_PROVENANCE_CACHE
    if cached is not None and (_time.time() - cached[0]) < TREE_PROVENANCE_MAX_AGE_SECONDS:
        return dict(cached[1])

    code_sha: str | None = None
    try:
        proc = subprocess.run(
            ["git", "rev-parse", "HEAD"],
            cwd=_root,
            capture_output=True,
            text=True,
            check=False,
            timeout=15,
        )
        if proc.returncode == 0:
            candidate = (proc.stdout or "").strip()
            # Only a real object name is evidence. Recording whatever came back
            # would let a failed or substituted probe be cached as provenance,
            # which is worse than recording nothing.
            if len(candidate) == 40 and all(c in "0123456789abcdef" for c in candidate):
                code_sha = candidate
    except (OSError, subprocess.SubprocessError):
        code_sha = None

    config_digest: str | None = None
    config_path = os.environ.get(CONFIG_PATH_ENV_VAR)
    if config_path:
        try:
            config_digest = hashlib.sha256(
                Path(config_path).read_bytes()
            ).hexdigest()[:16]
        except OSError:
            config_digest = None

    result = {"code_sha": code_sha, "config_digest": config_digest}
    _TREE_PROVENANCE_CACHE = (_time.time(), dict(result))
    return result


def loaded_runtime_provenance() -> dict[str, str | None]:
    """What this process loaded, computed once. It cannot change while it runs."""
    global _LOADED_PROVENANCE
    if _LOADED_PROVENANCE is None:
        _LOADED_PROVENANCE = runtime_provenance()
    return dict(_LOADED_PROVENANCE)


def runtime_is_stale(supervisor_state: dict[str, Any]) -> str | None:
    """Why the loaded runtime no longer matches the tree, or None.

    Code is imported once and config is read once at startup, so a checkout
    that moves underneath a running supervisor leaves it executing a version
    that no longer exists on disk with nothing saying so. Comparing the values
    stamped at load against the tree right now turns that into an observation
    instead of an inference.
    """
    loaded_code = str(supervisor_state.get("loaded_code_sha") or "")
    loaded_config = str(supervisor_state.get("loaded_config_digest") or "")
    current = runtime_provenance()
    reasons: list[str] = []
    if loaded_code and current.get("code_sha") and current["code_sha"] != loaded_code:
        reasons.append(
            f"code moved from {loaded_code[:8]} to {str(current['code_sha'])[:8]}"
        )
    if (
        loaded_config
        and current.get("config_digest")
        and current["config_digest"] != loaded_config
    ):
        reasons.append("config document changed")
    if not reasons:
        return None
    return (
        "Running supervisor no longer matches the tree it was started from: "
        + "; ".join(reasons)
        + ". It will keep executing the loaded version until it is restarted."
    )


def check_control_plane(config: dict[str, Any], state: dict[str, Any]) -> bool:
    """Report an unreviewed change to the governing code; return whether to block.

    Reports once per distinct set of dirty paths rather than per tick, and
    clears when the tree is clean again so the next occurrence is reported
    afresh.
    """
    import control_plane

    from common import ROOT as _root

    settings = control_plane.control_plane_settings(config)
    if not settings.get("enabled"):
        return False

    paths = control_plane.dirty_control_plane_paths(_root, settings["globs"])
    supervisor_state = state.setdefault("supervisor", {})
    if paths is None:
        # Unreadable is not clean, but it is also not evidence of a change.
        return False
    if not paths:
        supervisor_state.pop("control_plane_dirty", None)
        supervisor_state.pop("control_plane_reported", None)
        return False

    supervisor_state["control_plane_dirty"] = paths
    alarm = control_plane.control_plane_alarm(paths)
    if supervisor_state.get("control_plane_reported") != alarm:
        supervisor_state["control_plane_reported"] = alarm
        console_log(alarm, quiet=SUPERVISOR_LOG_QUIET)
        try:
            write_activity_log(
                config,
                {
                    "type": "control_plane_modified",
                    "message": alarm,
                    "paths": paths,
                    "mode": settings["mode"],
                },
            )
        except (KeyError, OSError) as exc:
            # An observer must never be able to halt what it observes. The
            # alarm has already reached the console; degrade rather than take
            # the dispatch loop down over a log path.
            console_log(
                f"control plane alarm could not be written to the activity log: {exc}",
                quiet=SUPERVISOR_LOG_QUIET,
            )
    return settings["mode"] == "block"


def stamp_supervisor_runtime_state(
    config: dict[str, Any],
    state: dict[str, Any],
    *,
    planning_state: dict[str, Any] | None,
    heartbeat_at: str,
    lifecycle: str | None = None,
    loop_started_at: str | object = _UNSET,
    loop_seq: int | object = _UNSET,
    loop_finished_at: str | object = _UNSET,
    loop_error: str | None | object = _UNSET,
    new_process: bool = False,
) -> None:
    """Stamp this supervisor's heartbeat and lifecycle into ``state``.

    ``new_process`` is passed once, by the process that has just taken the
    singleton lock: the OS may have given it the number of the one recorded, and
    what that one recorded is not its own.
    """
    supervisor_state = state.setdefault("supervisor", {})
    this_process = _this_supervisor_process()
    new_identity = new_process or not is_supervisor_record_of(supervisor_state, this_process)
    previous_focus = str(supervisor_state.get("focus_mode") or "").strip()

    supervisor_state.update(this_process)
    supervisor_state["last_heartbeat_at"] = heartbeat_at
    provenance = loaded_runtime_provenance()
    supervisor_state.update(provenance)
    # Stamped once, at the first heartbeat of this pid: what this process
    # actually loaded. Everything after compares against it rather than
    # overwriting it, which is what makes drift observable at all.
    if new_identity or not supervisor_state.get("loaded_code_sha"):
        supervisor_state["loaded_code_sha"] = provenance.get("code_sha")
        supervisor_state["loaded_config_digest"] = provenance.get("config_digest")
        supervisor_state.pop("runtime_stale_reported", None)

    stale_reason = runtime_is_stale(supervisor_state)
    if stale_reason:
        if supervisor_state.get("runtime_stale_reported") != stale_reason:
            supervisor_state["runtime_stale_reported"] = stale_reason
            write_activity_log(
                config, {"type": "supervisor_runtime_stale", "message": stale_reason}
            )
    else:
        supervisor_state.pop("runtime_stale_reported", None)
    if not supervisor_state.get("started_at") or new_identity:
        supervisor_state["started_at"] = heartbeat_at
        supervisor_state["last_successful_loop_at"] = None
        supervisor_state["last_loop_started_at"] = None
        supervisor_state["last_loop_seq"] = 0
        supervisor_state["last_finished_loop_seq"] = 0
        supervisor_state["last_loop_finished_at"] = None
        supervisor_state["last_loop_duration_ms"] = None
        supervisor_state["last_loop_error"] = None

    if lifecycle is not None:
        supervisor_state["lifecycle"] = lifecycle
    if loop_started_at is not _UNSET:
        supervisor_state["last_loop_started_at"] = loop_started_at
    if loop_seq is not _UNSET:
        supervisor_state["last_loop_seq"] = normalize_loop_seq(loop_seq)
    if loop_finished_at is not _UNSET:
        supervisor_state["last_loop_finished_at"] = loop_finished_at
        supervisor_state["last_finished_loop_seq"] = supervisor_state.get("last_loop_seq")
    if loop_error is not _UNSET:
        supervisor_state["last_loop_error"] = loop_error
    effective_loop_started_at = (
        loop_started_at
        if isinstance(loop_started_at, str)
        else supervisor_state.get("last_loop_started_at")
    )
    if (
        loop_finished_at is not _UNSET
        and isinstance(effective_loop_started_at, str)
        and isinstance(loop_finished_at, str)
    ):
        started_dt = parse_runtime_timestamp(effective_loop_started_at)
        finished_dt = parse_runtime_timestamp(loop_finished_at)
        if started_dt is not None and finished_dt is not None:
            supervisor_state["last_loop_duration_ms"] = max(0, int((finished_dt - started_dt).total_seconds() * 1000))
    if (
        loop_finished_at is not _UNSET
        and loop_finished_at is not None
        and loop_error is not _UNSET
        and loop_error is None
    ):
        supervisor_state["last_successful_loop_at"] = loop_finished_at

    occupancy = compute_mode_occupancy(config, state)
    supervisor_state["mode_occupancy"] = occupancy

    desired_focus = "planning" if discussion_planning_is_active(planning_state) else "execution"
    previous_focus_valid = previous_focus in {"planning", "execution"}
    # Discussion planning is additive: keep the visible focus on planning even if
    # execution still has inflight work that should continue to drain in parallel.
    if desired_focus == "planning":
        supervisor_state["focus_mode"] = "planning"
        supervisor_state["mode_status"] = "active" if mode_has_activity(occupancy.get("planning")) else "idle"
        supervisor_state["mode_switch_requested"] = None
        if previous_focus_valid and previous_focus != "planning":
            supervisor_state["last_mode_switch_at"] = heartbeat_at
    elif previous_focus_valid and previous_focus != desired_focus and mode_has_activity(occupancy.get(previous_focus)):
        supervisor_state["focus_mode"] = previous_focus
        supervisor_state["mode_status"] = "draining"
        supervisor_state["mode_switch_requested"] = desired_focus
    else:
        supervisor_state["focus_mode"] = desired_focus
        supervisor_state["mode_status"] = "active" if mode_has_activity(occupancy.get(desired_focus)) else "idle"
        supervisor_state["mode_switch_requested"] = None
        if previous_focus_valid and previous_focus != desired_focus:
            supervisor_state["last_mode_switch_at"] = heartbeat_at


def bootstrap_supervisor_runtime_state(config: dict[str, Any], *, lifecycle: str = "starting") -> dict[str, Any]:
    heartbeat_at = utc_now()
    state = load_runtime_state(config)
    stamp_supervisor_runtime_state(
        config,
        state,
        planning_state=load_discussion_planning_state(),
        heartbeat_at=heartbeat_at,
        lifecycle=lifecycle,
        new_process=True,
    )
    _save_supervisor_heartbeat_state(config, state, takes_over=True)
    return state


def emit_heartbeat_lag_warning(
    lag_seconds: float | None,
    *,
    warn_after_seconds: float,
    quiet: bool = False,
) -> None:
    if lag_seconds is not None and lag_seconds > warn_after_seconds:
        console_log(
            f"WARNING heartbeat lag exceeded threshold: {lag_seconds:.1f}s > {warn_after_seconds:.1f}s",
            quiet=quiet,
        )


def log_runtime_summary(
    state: dict[str, Any],
    approval_state: dict[str, Any],
    *,
    changed: bool,
    quiet: bool,
    verbose: bool,
    previous_heartbeat: str | None = None,
    loop_pulses: Sequence[HeartbeatPulse] = (),
    current_heartbeat_visible_at: str | None = None,
    warn_after_seconds: float = (
        CONFIG_DEFAULT_POLL_INTERVAL_SECONDS + DEFAULT_HEARTBEAT_WARN_GRACE_SECONDS
    ),
    once: bool = False,
    include_current_heartbeat: bool = True,
    emit_warning: bool = True,
) -> None:
    summary = summarize_runtime(state, approval_state)
    supervisor_state = state.get("supervisor", {}) or {}
    heartbeat = supervisor_state.get("last_heartbeat_at") or "-"
    heartbeat_local = format_runtime_timestamp_local(heartbeat if heartbeat != "-" else None)
    stamps: list[HeartbeatPulse | None] = [previous_heartbeat, *loop_pulses]
    if include_current_heartbeat:
        stamps.append(_current_heartbeat_stamp(state, current_heartbeat_visible_at))
    lag_seconds = peak_heartbeat_gap(stamps)
    lag_summary = f"{lag_seconds:.1f}s" if lag_seconds is not None else "-"
    lifecycle = str(supervisor_state.get("lifecycle") or "idle")
    mode_status = str(supervisor_state.get("mode_status") or "idle")
    mode = "once" if once else "tick"
    console_log(
        (
            f"supervisor {mode}: lifecycle={lifecycle} heartbeat={heartbeat_local} lag={lag_summary} changed={'yes' if changed else 'no'} "
            f"mode={mode_status} "
            f"queue={summary['queue_count']} "
            f"approvals={summary['pending_approval_count']} "
            f"active_workers={summary['active_worker_count']}"
        ),
        quiet=quiet,
    )
    if emit_warning:
        emit_heartbeat_lag_warning(
            lag_seconds,
            warn_after_seconds=warn_after_seconds,
            quiet=quiet,
        )
    if not verbose or quiet:
        return
    console_log(f"heartbeat: {heartbeat_local} (utc={heartbeat}, lag={lag_summary})", quiet=quiet)
    if summary["active_workers"]:
        details = ", ".join(
            f"{item['agent_id'] or item['provider']}:{item['task_id']}({item['status']})"
            for item in summary["active_workers"]
        )
        console_log(f"active workers: {details}", quiet=quiet)
    else:
        console_log("active workers: none", quiet=quiet)
    if summary["queue_items"]:
        details = ", ".join(
            f"{item['event_id']}({item['status']})"
            for item in summary["queue_items"]
        )
        console_log(f"queue: {details}", quiet=quiet)
    else:
        console_log("queue: empty", quiet=quiet)


def load_provider_report(config: dict[str, Any]) -> dict[str, Any]:
    settings = config.get("supervisor", {})
    try:
        report = load_json(config_path(config, "provider_capabilities"), default={}) or {}
    except (KeyError, OSError, ValueError):
        report = {}
    # A worker can write a report for a different checkout to shared storage.
    workspace = (report.get("workspace") or {}).get("root")
    if workspace and workspace != str(THIS_DIR.parent):
        report = {}
    if not settings.get("auto_refresh_provider_capabilities", True):
        return report
    interval = settings.get("provider_capabilities_refresh_interval_seconds", 900)
    generated = parse_iso_timestamp(report.get("generated_at"))
    if interval == 0 or (
        workspace and generated and generated.tzinfo
        and 0 <= (datetime.now(UTC) - generated).total_seconds() < interval
    ):
        return report
    try:
        report = build_provider_capabilities(config)
        write_provider_capabilities(config, report=report)
    except (KeyError, OSError, ValueError):
        pass
    return report


def resolve_agent_model_preference(config: dict[str, Any], agent: dict[str, Any]) -> str | None:
    explicit = str(agent.get("model_preference") or "").strip()
    if explicit:
        return explicit

    provider_id = str(agent.get("provider") or agent.get("id") or "").strip()
    provider = provider_config(config, provider_id)
    model_preference = provider.get("model_preference", {})
    if not isinstance(model_preference, dict):
        return None

    agent_id = str(agent.get("id") or "").strip()
    direct = str(model_preference.get(agent_id) or "").strip()
    if direct:
        return direct

    if agent_id == provider_id:
        default = str(model_preference.get("default") or "").strip()
        if default:
            return default
    return None


def provider_runtime_config_block_reason(config: dict[str, Any], provider: str | None) -> str | None:
    provider_key, provider_cfg = provider_config_entry(config, provider)
    if str(provider_cfg.get("delivery_mode") or "").strip().lower() != "codex":
        return None
    health = codex_config_health(config, provider_key or str(provider or "codex"))
    if health.get("valid", True):
        return None
    return str(health.get("error") or f"{provider_key or provider} provider config is invalid.")


def account_pool_settings(config: dict[str, Any], agent_id: str | None) -> tuple[str, dict[str, Any]]:
    """Return the configured real-account pool for an execution identity.

    Logical names are deliberately not a scheduling resource.  A pool is the
    credential/account that actually consumes quota; aliases and dispatch slots
    therefore resolve to the same entry here.
    """
    pool_id = agent_quota_group_id(config, agent_id)
    pools = config.get("account_pools", {}) or {}
    raw = pools.get(pool_id, {}) if isinstance(pools, dict) else {}
    return pool_id, raw if isinstance(raw, dict) else {}


def _account_pool_runtime_bucket(state: dict[str, Any]) -> dict[str, Any]:
    """Runtime-only quota lifecycle for real credential pools.

    Configuration says how much concurrency an account may have.  Runtime
    state says whether that account is temporarily unavailable.  Keeping those
    concerns separate prevents a restart or config reload from accidentally
    resurrecting an exhausted account.
    """
    bucket = state.setdefault("account_pool_runtime", {})
    return bucket if isinstance(bucket, dict) else {}


def provider_capability_block_reason(
    config: dict[str, Any],
    agent_id: str | None,
    provider_report: dict[str, Any] | None = None,
) -> str | None:
    if not provider_report:
        return None
    raw_agent = str(agent_id or "").strip()
    normalized_agent = normalize_agent_id(raw_agent)
    if not normalized_agent:
        return None
    agents = config.get("agents", {}) or {}
    agent = agents.get(normalized_agent) or agents.get(raw_agent)
    if not agent:
        for k, v in agents.items():
            if normalize_agent_id(k) == normalized_agent:
                agent = v
                break
    agent = agent or {}
    provider_key = str(agent.get("provider") or normalized_agent)
    provider_id = normalize_agent_id(provider_key)

    adapters = provider_report.get("agent_adapters") or {}
    agent_capability = adapters.get(raw_agent) or adapters.get(normalized_agent)
    if not agent_capability:
        for k, v in adapters.items():
            if normalize_agent_id(k) == normalized_agent:
                agent_capability = v
                break
    agent_capability = agent_capability or {}

    if agent_capability:
        if not agent_capability.get("supported", True):
            notes = str(agent_capability.get("notes") or "").strip()
            return notes or f"{normalized_agent} adapter is not supported"
        if agent_capability.get("can_auto_deliver") is False:
            notes = str(agent_capability.get("notes") or "").strip()
            return notes or f"{normalized_agent} cannot auto-deliver in the current workspace"

    providers = provider_report.get("providers") or {}
    provider_capability = (
        providers.get(provider_key)
        or providers.get(provider_id)
    )
    if not provider_capability:
        for k, v in providers.items():
            if normalize_agent_id(k) in (provider_id, normalize_agent_id(provider_key)):
                provider_capability = v
                break
    provider_capability = provider_capability or {}

    if provider_capability:
        if provider_capability.get("local_cli_worker_supported") is False:
            return f"{provider_id} local CLI worker is not ready"
        if provider_capability.get("supports_auto_approve") is False:
            return f"{provider_id} does not currently support auto-approved dispatch"
        if provider_capability.get("config_valid") is False:
            return str(provider_capability.get("config_error") or f"{provider_id} provider config is invalid")
        if provider_capability.get("auth_ready") is False:
            return f"{provider_id} authentication is not ready"
    return None


def account_pool_recovery_epoch(entry: dict[str, Any]) -> dict[str, Any]:
    """Return the durable identity of one pool's recovery, independent of seconds."""
    return {key: entry.get(key) for key in (
        "auth_identity_hash", "generation", "last_probe_at", "last_failure_at", "last_worker_run_id"
    )}


def account_pool_runtime_state(
    config: dict[str, Any],
    state: dict[str, Any] | None,
    agent_id: str | None,
    *,
    now: datetime | None = None,
    provider_report: dict[str, Any] | None = None,
) -> tuple[str, dict[str, Any]]:
    pool_id, pool = account_pool_settings(config, agent_id)
    configured_state = str(pool.get("state") or "").strip().lower()
    configured_limit = quota_group_concurrency_limit(config, agent_id)
    if not pool_id:
        return "healthy", {}
    if pool.get("enabled") is False or configured_state == "disabled" or configured_limit == 0:
        return "disabled", {"state": "disabled", "effective_concurrency": 0}

    if provider_report:
        agents_to_check = (
            [agent_id]
            if agent_id and normalize_agent_id(agent_id) in (config.get("agents", {}) or {})
            else [
                aid
                for aid, acfg in (config.get("agents", {}) or {}).items()
                if isinstance(acfg, dict)
                and (
                    normalize_agent_id(str(acfg.get("account_pool") or "")) == pool_id
                    or normalize_agent_id(str(acfg.get("dispatch_slot_for_pool") or "")) == pool_id
                )
            ]
        )
        if agents_to_check:
            reasons = [
                provider_capability_block_reason(config, aid, provider_report)
                for aid in agents_to_check
            ]
            if all(reasons) and reasons:
                first_reason = reasons[0] or "provider capability is unavailable"
                low = first_reason.lower()
                if "auth" in low or "authentication" in low:
                    lifecycle = "auth_blocked"
                elif "inbox" in low or "auto-deliver" in low:
                    lifecycle = "inbox_fallback"
                elif "config" in low or "invalid" in low:
                    lifecycle = "provider_config_blocked"
                else:
                    lifecycle = "unavailable"
                return lifecycle, {"state": lifecycle, "effective_concurrency": 0, "reason": first_reason}

    if state is None:
        return "healthy", {"state": "healthy", "effective_concurrency": configured_limit}

    bucket = _account_pool_runtime_bucket(state)
    entry = bucket.get(pool_id)
    current_auth = configured_account_pool_auth_hash(config, pool_id, agent_id)

    current_time = now or datetime.now(UTC)
    current_time_iso = isoformat_utc(current_time)
    # One account may back several pools. Only one can run the recovery task.
    pool_auth = current_auth or (entry.get("auth_identity_hash") if isinstance(entry, dict) else None)
    recovering = [
        other for other_id, other in bucket.items()
        if pool_auth and other_id != pool_id and isinstance(other, dict)
        and str(other.get("state") or "").lower() == "recovering"
        and (other.get("auth_identity_hash") or configured_account_pool_auth_hash(config, other_id)) == pool_auth
    ]
    shared_canary = any(int(other.get("effective_concurrency") or 0) > 0 for other in recovering)
    if not isinstance(entry, dict):
        if shared_canary:
            entry = {
                "state": "recovering",
                "effective_concurrency": 0,
                "generation": 1,
                "auth_identity_hash": pool_auth,
                "recovery_reason": "shared auth canary active",
            }
        else:
            entry = {
                "state": "healthy",
                "effective_concurrency": configured_limit,
                "generation": 0,
                "auth_identity_hash": pool_auth,
            }
        bucket[pool_id] = entry
    else:
        previous_auth = entry.get("auth_identity_hash")
        if current_auth and not previous_auth:
            entry["auth_identity_hash"] = current_auth
        elif current_auth and current_auth != previous_auth:
            entry_state = str(entry.get("state") or "healthy").strip().lower()
            if entry_state in {"recovering", "cooldown", "healthy"}:
                # Preserve the predecessor epoch for merges with stale writers.
                previous_epochs = entry.get("superseded_auth_epochs")
                epochs = list(previous_epochs) if isinstance(previous_epochs, list) else []
                previous_epoch = account_pool_recovery_epoch(entry)
                if previous_epoch not in epochs:
                    epochs.append(previous_epoch)
                entry["superseded_auth_epochs"] = epochs
                entry["auth_identity_hash"] = current_auth
                entry["generation"] = int(entry.get("generation", 0) or 0) + 1
                if entry_state != "healthy":
                    entry["state"] = "recovering"
                    entry["effective_concurrency"] = 1
                    entry["last_probe_at"] = current_time_iso
                    entry["recovery_reason"] = f"auth identity rotated to {current_auth}; bounded canary active"
                    entry.pop("next_probe_at", None)
                    entry.pop("blocked_until", None)

    # Admission is account-scoped even for a previously healthy pool. Joining
    # an account with an unverified recovery must join its canary fence too.
    lifecycle = str(entry.get("state") or "healthy").strip().lower()
    if lifecycle == "healthy" and current_auth and recovering:
        lifecycle = "recovering"
        entry.update(
            state=lifecycle, effective_concurrency=0,
            generation=int(entry.get("generation", 0) or 0) + 1,
            last_probe_at=current_time_iso,
            recovery_reason="joined shared auth recovery",
        )
        for field in ("failure_kind", "last_failure_at", "last_worker_run_id"):
            if field in recovering[0]:
                entry[field] = recovering[0][field]

    if lifecycle == "cooldown" and not shared_canary:
        next_probe = _parse_iso_utc(str(entry.get("next_probe_at") or entry.get("blocked_until") or ""))
        if next_probe is not None and next_probe <= current_time:
            lifecycle = "recovering"
            entry["state"] = lifecycle
            entry["effective_concurrency"] = 1
            entry["last_probe_at"] = current_time_iso
            entry["probe_attempts"] = int(entry.get("probe_attempts", 0)) + 1
    if lifecycle == "recovering":
        if shared_canary:
            entry["effective_concurrency"] = 0
        else:
            slots = int(entry.get("effective_concurrency") or 0) or 1
            entry["effective_concurrency"] = min(slots, configured_limit or 1)
    elif lifecycle == "healthy":
        entry["effective_concurrency"] = configured_limit
    return lifecycle, entry


def account_pool_effective_concurrency(
    config: dict[str, Any],
    state: dict[str, Any] | None,
    agent_id: str | None,
    provider_report: dict[str, Any] | None = None,
) -> int | None:
    configured = quota_group_concurrency_limit(config, agent_id)
    lifecycle, entry = account_pool_runtime_state(
        config, state, agent_id, provider_report=provider_report
    )
    if lifecycle in {
        "disabled",
        "cooldown",
        "paused",
        "exhausted",
        "unavailable",
        "auth_blocked",
        "inbox_fallback",
        "provider_config_blocked",
    }:
        return 0
    runtime_limit = entry.get("effective_concurrency")
    try:
        runtime_limit = max(0, int(runtime_limit))
    except (TypeError, ValueError):
        runtime_limit = configured
    if configured is None:
        return runtime_limit
    if runtime_limit is None:
        return configured
    return min(configured, runtime_limit)


def account_pool_dispatch_block_reason(
    config: dict[str, Any],
    agent_id: str | None,
    runtime_state: dict[str, Any] | None = None,
    provider_report: dict[str, Any] | None = None,
) -> str | None:
    pool_id, pool = account_pool_settings(config, agent_id)
    if not pool_id:
        return None
    if pool and pool.get("enabled") is False:
        return f"account pool {pool_id} is disabled"
    configured_state = str(pool.get("state") or "").strip().lower()
    if configured_state in {
        "disabled",
        "exhausted",
        "cooldown",
        "paused",
        "unavailable",
        "auth_blocked",
        "inbox_fallback",
        "provider_config_blocked",
    }:
        detail = str(pool.get("reason") or "").strip()
        return f"account pool {pool_id} is {configured_state}" + (f": {detail}" if detail else "")
    lifecycle, runtime = account_pool_runtime_state(
        config, runtime_state, agent_id, provider_report=provider_report
    )
    if lifecycle in {
        "disabled",
        "exhausted",
        "cooldown",
        "paused",
        "unavailable",
        "auth_blocked",
        "inbox_fallback",
        "provider_config_blocked",
    }:
        detail = str(runtime.get("reason") or "").strip()
        return f"account pool {pool_id} is {lifecycle}" + (f": {detail}" if detail else "")
    if runtime.get("effective_concurrency") == 0:
        return f"account pool {pool_id} has zero admission capacity ({lifecycle})"
    return None


def active_quota_group_counts(
    config: dict[str, Any],
    state: dict[str, Any],
    active_statuses: set[str],
) -> dict[str, int]:
    counts: dict[str, int] = {}
    for worker in state.get("workers", {}).values():
        if not worker_counts_as_active_capacity(config, worker, active_statuses):
            continue
        group_id = normalize_agent_id(str(worker.get("quota_group") or ""))
        if not group_id:
            group_id = provider_dispatch_group_id(config, str(worker.get("provider") or worker.get("agent_id") or ""))
        if not group_id:
            continue
        counts[group_id] = counts.get(group_id, 0) + 1
    return counts


def queued_quota_group_counts(config: dict[str, Any], state: dict[str, Any]) -> dict[str, int]:
    counts: dict[str, int] = {}
    queue_records = state.get("queue", {}).get("events", {})
    active_statuses = active_worker_statuses(config)
    active_queue_event_ids = {
        str(worker.get("queue_event_id") or "")
        for worker in state.get("workers", {}).values()
        if worker_counts_as_active_capacity(config, worker, active_statuses) and worker.get("queue_event_id")
    }
    try:
        queued_events = load_event_queue(config)
    except KeyError:
        queued_events = []
    for event in queued_events:
        event_id = str(event.get("event_id") or "")
        if not event_id:
            continue
        if event_id in active_queue_event_ids:
            continue
        record = queue_records.get(event_id, {})
        if record.get("status") in {"completed", "failed"}:
            continue
        group_id = agent_quota_group_id(config, str(event.get("target_agent") or ""))
        if not group_id:
            continue
        counts[group_id] = counts.get(group_id, 0) + 1
    return counts


def quota_group_concurrency_limit(
    config: dict[str, Any],
    agent_id: str | None,
) -> int | None:
    _pool_id, pool = account_pool_settings(config, agent_id)
    if pool.get("max_concurrent") not in (None, ""):
        try:
            return max(0, int(pool["max_concurrent"]))
        except (TypeError, ValueError):
            return None
    return None


def agent_is_dispatch_slot(agent: dict[str, Any] | None) -> bool:
    return bool(
        isinstance(agent, dict)
        and (
            str(agent.get("dispatch_slot_for") or "").strip()
            or str(agent.get("dispatch_slot_for_pool") or "").strip()
        )
    )


def logical_worker_slot_ids(config: dict[str, Any], agent_id: str | None) -> list[str]:
    normalized = normalize_agent_id(agent_id or "")
    if not normalized:
        return []
    agents = config.get("agents", {}) or {}
    logical_agent = agents.get(normalized) or {}
    slot_ids: list[str] = []
    seen: set[str] = set()
    for raw_slot in logical_agent.get("worker_slots", []) or []:
        slot_id = normalize_agent_id(str(raw_slot or ""))
        if slot_id and slot_id in agents and slot_id not in seen:
            seen.add(slot_id)
            slot_ids.append(slot_id)
    for slot_id, slot_agent in agents.items():
        if normalize_agent_id(str((slot_agent or {}).get("dispatch_slot_for") or "")) != normalized:
            continue
        normalized_slot = normalize_agent_id(slot_id)
        if normalized_slot and normalized_slot not in seen:
            seen.add(normalized_slot)
            slot_ids.append(normalized_slot)
    account_pool = agent_account_pool_id(config, normalized)
    if account_pool:
        for slot_id, slot_agent in agents.items():
            if normalize_agent_id(str((slot_agent or {}).get("dispatch_slot_for_pool") or "")) != account_pool:
                continue
            normalized_slot = normalize_agent_id(slot_id)
            if normalized_slot and normalized_slot not in seen:
                seen.add(normalized_slot)
                slot_ids.append(normalized_slot)
    return slot_ids


def dispatch_loop_agent_ids(config: dict[str, Any]) -> list[str]:
    entries: list[tuple[int, int, str]] = []
    for index, (agent_id, agent) in enumerate((config.get("agents", {}) or {}).items()):
        normalized = normalize_agent_id(agent_id)
        if not normalized or agent_is_dispatch_slot(agent):
            continue
        entries.append((agent_dispatch_preference_rank(config, normalized), index, normalized))
    entries.sort(key=lambda item: (item[0], item[1]))
    return [normalized for _, _, normalized in entries]


def agent_dispatch_preference_rank(config: dict[str, Any], agent_id: str | None) -> int:
    normalized = normalize_agent_id(agent_id or "")
    if not normalized:
        return 99
    agent = (config.get("agents", {}) or {}).get(normalized, {})
    provider = str((agent or {}).get("provider") or "").strip().lower()
    if provider.startswith("antigravity"):
        return 0
    if provider.startswith("claude"):
        return 1
    if provider.startswith("codex"):
        return 2
    return 99


#: How often the interruptible sleep looks for new work. Small enough that a
#: freed slot is taken up in seconds, large enough that idling costs one `stat`
#: every few seconds.
WAKE_POLL_SLICE_SECONDS = 5.0


#: Never re-enter the cycle more often than this, however busy the signals are.
#: A running worker writes progress to the board continuously, and each cycle
#: costs GitHub calls; without a floor the loop would spend its time reacting to
#: its own fleet rather than dispatching.
MIN_WAKE_INTERVAL_SECONDS = 30.0

#: Files whose change means "there may be something to do now". The event queue
#: is where an outbound dispatch is recorded; the board is where a worker
#: finishing, a review landing, or a task becoming ready is recorded. Watching
#: only the queue missed the case that matters most - capacity being freed -
#: because a worker completing writes to the board, not the queue.
WAKE_SIGNAL_PATH_KEYS = ("event_queue", "status_file")


def _wake_signature(config: dict[str, Any]) -> tuple[tuple[float, int] | None, ...]:
    """Cheap fingerprint of every wake signal; None per entry when unreadable."""
    signature: list[tuple[float, int] | None] = []
    for key in WAKE_SIGNAL_PATH_KEYS:
        try:
            stat = Path(config_path(config, key)).stat()
            signature.append((stat.st_mtime, stat.st_size))
        except (KeyError, OSError):
            signature.append(None)
    return tuple(signature)


def sleep_until_work_or_interval(
    config: dict[str, Any],
    poll_interval: float,
    *,
    slice_seconds: float = WAKE_POLL_SLICE_SECONDS,
    min_wake_interval: float = MIN_WAKE_INTERVAL_SECONDS,
) -> bool:
    """Sleep up to ``poll_interval``, returning early when work is queued.

    The loop used to sleep the whole interval unconditionally. Every wake this
    system produces - a worker finishing, a review landing, a task becoming
    ready - is written to the event queue and was then invisible until the next
    scheduled tick, up to five minutes later. With workers finishing in one to
    five minutes, slots sat empty for most of every interval and the fleet ran
    far below its declared capacity.

    Watching the queue file rather than the board keeps this to one `stat` per
    slice: the queue is exactly where "there is something to do" is recorded,
    and it is the same signal `wake_queued` already writes.

    Returns True when it woke early.
    """
    if poll_interval <= 0:
        return False
    if min_wake_interval >= poll_interval:
        # The floor covers the whole interval, so no signal can shorten it.
        # Sleeping straight through says that plainly instead of arriving at it
        # through a deadline race on the final slice.
        time.sleep(poll_interval)
        return False

    baseline = _wake_signature(config)
    started = time.monotonic()
    deadline = started + poll_interval
    while True:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return False
        time.sleep(min(slice_seconds, remaining))
        if time.monotonic() - started < min_wake_interval:
            continue
        current = _wake_signature(config)
        for was, now in zip(baseline, current, strict=True):
            # Unreadable is not a wake signal. A missing file paces the loop
            # rather than spinning it.
            if was is None or now is None:
                continue
            if was != now:
                return True


def agent_dispatch_capacity(config: dict[str, Any], agent_id: str | None) -> int:
    normalized = normalize_agent_id(agent_id or "")
    # Slots model actual processes. Aliases never create capacity.
    slot_count = len(logical_worker_slot_ids(config, normalized))
    if slot_count:
        return slot_count
    # Unpooled configurations remain safe during migration: one process per
    # logical identity. Production account pools always declare slots.
    return 1


def select_dispatch_agent_id(
    config: dict[str, Any],
    state: dict[str, Any],
    agent_id: str | None,
    active_statuses: set[str],
    provider_report: dict[str, Any] | None = None,
) -> str | None:
    normalized = normalize_agent_id(agent_id or "")
    slot_ids = logical_worker_slot_ids(config, normalized)
    if not slot_ids:
        return normalized
    active_slots = {
        normalize_agent_id(str(worker.get("agent_id") or ""))
        for worker in state.get("workers", {}).values()
        if worker_counts_as_active_capacity(config, worker, active_statuses)
    }
    for slot_id in slot_ids:
        if slot_id in active_slots:
            continue
        if agent_auto_dispatch_block_reason(config, state, slot_id, provider_report):
            continue
        return slot_id
    return None


def build_request(
    config: dict[str, Any],
    event: dict[str, Any],
    *,
    agent_id_override: str | None = None,
) -> DeliveryRequest:
    if is_role_notification(config, str(event.get("reason") or "")):
        # Construct from the observed notification, not a second mutable board
        # read. Slot selection may rebuild this request after an assignment has
        # changed. The queue's fresh final-launch gate retires that stale event
        # without interrupting consumption of the following valid events.
        task_id = str(event.get("task_id") or "")
        queued_task = (event.get("metadata") or {}).get("task") or event.get("task") or {}
        event = role_notification_execution_event(config, event, {task_id: queued_task})
    logical_agent = agent_config_for(config, event["target_agent"])
    agent = agent_config_for(config, agent_id_override or event["target_agent"])
    # A dispatch slot is only a process-capacity lease. Provider identity is
    # owned by the logical target so aliases keep their provider-specific
    # credentials, HOME, model rotation state, and failure attribution when a
    # shared slot launches the worker.
    logical_provider = provider_key(
        config,
        default=str(logical_agent.get("provider") or logical_agent["id"]),
        agent_id=logical_agent["id"],
    )
    metadata = dict(event.get("metadata", {}) or {})
    model_preference = resolve_agent_model_preference(config, logical_agent)
    if model_preference and "model_preference" not in metadata:
        metadata["model_preference"] = model_preference
    logical_agent_id = normalize_agent_id(str(logical_agent.get("id") or event.get("target_agent") or ""))
    if logical_agent_id and "logical_agent_id" not in metadata:
        metadata["logical_agent_id"] = logical_agent_id
    if "target_display_name" not in metadata:
        metadata["target_display_name"] = event.get("target_display_name") or display_name_for(config, logical_agent_id)
    if agent_id_override:
        metadata["dispatch_slot_id"] = agent["id"]
        metadata["dispatch_slot"] = agent.get("slot_id") or agent["id"]
    context_files = event.get("context_files")
    if context_files is None:
        context_files = execution_context_files(config, event.get("task_id"))
    return DeliveryRequest(
        agent_id=agent["id"],
        provider=logical_provider,
        delivery_mode=provider_config(
            config, logical_provider
        ).get("delivery_mode", agent.get("adapter", "file_inbox")),
        message=event["message"],
        task_id=event.get("task_id"),
        reason=event.get("reason"),
        context_files=context_files,
        target_files=event.get("target_files", []),
        metadata=metadata,
    )


def request_snapshot(request: DeliveryRequest) -> dict[str, Any]:
    return {
        "agent_id": request.agent_id,
        "provider": request.provider,
        "delivery_mode": request.delivery_mode,
        "message": request.message,
        "task_id": request.task_id,
        "reason": request.reason,
        "context_files": list(request.context_files),
        "target_files": list(request.target_files),
        "metadata": dict(request.metadata),
    }


def worker_workspace_task_id(request: DeliveryRequest) -> str | None:
    metadata_task_id = str(request.metadata.get("workspace_task_id") or "").strip()
    task_id = metadata_task_id or str(request.task_id or "").strip()
    return task_id or None








def bind_helper_execution_claim(
    config: dict[str, Any],
    request: DeliveryRequest,
    worker_run_id: str,
) -> bool:
    """Bind a helper claim to the run that was actually launched.

    Helper claims are allocated before delivery, while the worker run id is
    minted by the delivery adapter. Bind only the exact claim generation and
    role snapshot carried by this dispatch event; never replace an existing
    run binding or mutate the canonical owner/reviewer fields.
    """
    if str(request.reason or "").strip() != REASON_HELPER_CLAIM:
        return True
    metadata = request.metadata if isinstance(request.metadata, dict) else {}
    dispatched_task = metadata.get("task")
    if not isinstance(dispatched_task, dict):
        return False
    dispatched_claim = dispatched_task.get("helper_execution_lease")
    if not isinstance(dispatched_claim, dict) or not dispatched_claim:
        return False
    task_id = str(request.task_id or dispatched_task.get("id") or "").strip()
    run_id = str(worker_run_id or "").strip()
    claimed_by = normalize_agent_id(str(dispatched_claim.get("claimed_by") or ""))
    try:
        generation = int(dispatched_claim.get("generation"))
    except (TypeError, ValueError):
        return False
    if not task_id or not run_id or not claimed_by:
        return False

    status = load_status(config)
    task_map = task_index_from_status(config, status)
    task = task_map.get(task_id)
    if not isinstance(task, dict):
        return False
    schema = config.get("schema", {}) or {}
    owner_field = schema.get("assignee_field", "owner")
    reviewer_field = schema.get("reviewer_field", "reviewer")
    for field in (owner_field, reviewer_field):
        dispatched_identity = dispatched_task.get(
            field,
            dispatched_task.get("owner" if field == owner_field else "reviewer"),
        )
        if normalize_agent_id(str(task.get(field) or "")) != normalize_agent_id(str(dispatched_identity or "")):
            return False

    current_claim = task.get("helper_execution_lease")
    if not isinstance(current_claim, dict) or not current_claim:
        return False
    try:
        current_generation = int(current_claim.get("generation"))
    except (TypeError, ValueError):
        return False
    if current_generation != generation:
        return False
    if normalize_agent_id(str(current_claim.get("claimed_by") or "")) != claimed_by:
        return False
    original_owner = str(current_claim.get("original_owner") or "").strip()
    if original_owner and normalize_agent_id(str(task.get(owner_field) or "")) != normalize_agent_id(original_owner):
        return False
    existing_run_id = str(current_claim.get("run_id") or "").strip()
    if existing_run_id and existing_run_id != run_id:
        return False
    expires_at = parse_iso_timestamp(str(current_claim.get("lease_expires_at") or ""))
    if expires_at is None or expires_at <= datetime.now(UTC):
        return False
    if existing_run_id == run_id:
        dispatched_claim["run_id"] = run_id
        return True

    current_claim["run_id"] = run_id
    if not commit_canonical_task_transition(config, status):
        current_claim.pop("run_id", None)
        return False
    # Keep the immutable dispatch snapshot equally specific. The lifecycle
    # poller uses it to reject a later generation/run handoff.
    dispatched_claim["run_id"] = run_id
    return True


def _branch_checked_out_in_root(repo_root: Path, branch: str) -> bool:
    for record in _git_worktree_records(repo_root):
        path_value = record.get("worktree")
        if not path_value:
            continue
        if Path(path_value).resolve() == repo_root.resolve():
            return _worktree_record_branch(record) == branch
    return False


def _git_ref_exists(repo_root: Path, ref: str) -> bool:
    proc = subprocess.run(
        ["git", "rev-parse", "--verify", "--quiet", ref],
        cwd=repo_root,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        check=False,
    )
    return proc.returncode == 0



























WORKTREE_LEASE_BLOCK_RETENTION_HOURS = 72






























# Canonical worker context that lives in the supervisor root but is gitignored, so a
# fresh or reused worktree never contains it. Always safe to (re)seed as untracked
# copies: the reuse-dirt guard runs `git status --untracked-files=no`, so untracked
# seeds never block re-dispatch.
_SEEDABLE_UNTRACKED_CONTEXT = ("ai-status.json", "current-work.md", "ai-activity-log.jsonl")
















def start_worker_for_request(
    config: dict[str, Any],
    state: dict[str, Any],
    provider_report: dict[str, Any],
    request: DeliveryRequest,
    *,
    queue_event_id: str | None,
    attempt_count: int,
    event_id_for_log: str | None,
) -> tuple[bool, str | None, dict[str, Any] | None]:
    agent = agent_config_for(config, request.agent_id)
    auth_hash = (
        provider_auth_identity_hash(config, agent["id"])
        or provider_auth_identity_hash(config, request.provider)
    )
    pool_id, _ = account_pool_settings(config, agent["id"])
    pool_entry = _account_pool_runtime_bucket(state).get(pool_id) if pool_id else None
    pool_state = str(pool_entry.get("state") or "healthy").lower() if isinstance(pool_entry, dict) else "healthy"
    pool_gen = int(pool_entry.get("generation", 0) or 0) if isinstance(pool_entry, dict) else 0
    recovery_epochs = {
        pid: account_pool_recovery_epoch(entry)
        for pid, entry in _account_pool_runtime_bucket(state).items()
        if isinstance(entry, dict) and entry.get("state") == "recovering"
    }
    dispatched_at = datetime.now(UTC)
    adapter_name = agent.get("adapter", "file_inbox")
    adapter = build_adapter(adapter_name, config=config, provider_capabilities=provider_report)
    if request.reason == REASON_REVIEW_READY:
        # Reuse the queue's authority and repository/protected-path checks for
        # the prepared request, not just its original event. This is also the
        # launch boundary for retries that do not pass through process_queue.
        try:
            latest = task_index_from_status(config, load_status(config))
            task = latest.get(str(request.task_id or ""))
            event = {
                "task_id": request.task_id,
                "reason": request.reason,
                "target_agent": request.metadata.get("logical_agent_id") or request.agent_id,
                "metadata": request.metadata,
            }
            refusal = stale_dispatch_skip_message(config, event, latest)
            if not refusal:
                refusal = launch_protection_refusal(config, task, request.metadata)
            if not refusal:
                workspace = str(request.metadata.get("workspace_path") or "")
                head = _git_commit_oid(Path(workspace), "HEAD") if workspace else None
                if not head or head != _review_submission_binding(request.metadata.get("task") or {})[2]:
                    refusal = "prepared review workspace HEAD is missing or differs from the submitted source head."
        except Exception as exc:
            refusal = f"Review launch revalidation failed closed: {type(exc).__name__}: {exc}"
        if refusal:
            return False, refusal, None
    result = adapter.deliver(request)
    if not result.ok:
        dispatch_wait = result.metadata.get(model_rotation.DISPATCH_WAIT_KEY) if isinstance(result.metadata, dict) else None
        if isinstance(dispatch_wait, dict) and dispatch_wait.get("kind") == "model_cooldown":
            # A structured pre-launch cooldown wait is not a failed worker.
            # Preserve its exact model/pool/deadline for the queue without
            # emitting failure evidence or attributing quota to an active pool.
            return False, result.notes, result.as_dict()
        failure_worker = {
            "provider": request.provider,
            "agent_id": request.agent_id,
            "task_id": request.task_id,
            "queue_event_id": event_id_for_log,
            "run_id": None,
            "log_path": result.log_path,
        }
        failure_summary = summarize_failure_reason(result.error or result.notes or "Worker delivery failed.", request.provider)
        raw_ref = write_failure_evidence(
            config,
            worker=failure_worker,
            reason=result.error or result.notes or "Worker delivery failed.",
            failure_kind=failure_summary.get("kind"),
        )
        write_activity_log(
            config,
            {
                "type": "worker_failed",
                "task_id": request.task_id,
                "target_agent": display_name_for(config, agent["id"]),
                "delivery_mode": result.mode,
                "message": failure_summary.get("summary") or "Worker delivery failed.",
                "queue_event_id": event_id_for_log,
                "raw_ref": raw_ref,
            },
        )
        return False, failure_summary.get("summary") or result.error or result.notes or "Worker delivery failed.", None

    worker_run_id = result.run_id or new_runtime_id(request.provider)
    logical_agent_id = str(request.metadata.get("logical_agent_id") or agent["id"])
    dispatch_slot_id = str(request.metadata.get("dispatch_slot_id") or "")
    now_dt = dispatched_at
    now = isoformat_utc(now_dt)
    result_metadata = result.metadata if isinstance(result.metadata, dict) else {}
    state.setdefault("workers", {})[worker_run_id] = {
        "run_id": worker_run_id,
        "provider": request.provider,
        "agent_id": agent["id"],
        "logical_agent_id": logical_agent_id,
        "dispatch_slot_id": dispatch_slot_id or None,
        "dispatch_slot": request.metadata.get("dispatch_slot"),
        "auth_identity_hash": auth_hash or None,
        "dispatched_recovery_epochs": recovery_epochs,
        "account_pool": pool_id,
        "dispatched_pool_state": pool_state,
        "recovery_generation": pool_gen if pool_state == "recovering" else None,
        "is_canary": True if pool_state == "recovering" else None,
        "started_at": now,
        "created_at": now,
        # Keep the credential/account pool captured at dispatch time.  Looking
        # it up from `request.provider` here used to split one real account
        # across aliases and let each alias consume a separate quota budget.
        "quota_group": agent_quota_group_id(config, agent["id"]),
        "task_id": request.task_id,
        "session_id": result.session_id,
        "mode": result.mode,
        "status": "manual_pending" if result.manual_confirmation_required and not result.auto_delivered else "running",
        "last_event_at": now,
        "last_heartbeat_at": None,
        "lease_acquired_at": now,
        "lease_expires_at": worker_lease_expiry(config, now_dt),
        "deferred_action": None,
        "resume_token": result.resume_token or result.session_id,
        "pr_url": normalize_pr_url(config, result.pr_url),
        "session_url": result.session_url,
        "attempt_count": attempt_count,
        "queue_event_id": queue_event_id,
        "command": result.command,
        "log_path": result.log_path,
        "payload_path": result.payload_path,
        "workspace_mode": request.metadata.get("workspace_mode"),
        "workspace_path": request.metadata.get("workspace_path"),
        "workspace_branch": request.metadata.get("workspace_branch"),
        "status_root": request.metadata.get("status_root"),
        "repository_id": request.metadata.get("repository_id"),
        "base_ref": request.metadata.get("base_ref"),
        "base_sha": request.metadata.get("base_sha"),
        "base_relation": request.metadata.get("base_relation"),
        "pid": result.pid,
        "heartbeat_path": result_metadata.get("heartbeat_path"),
        "runner_status_path": result_metadata.get("runner_status_path"),
        # Immutable dispatch-time model pool (antigravity rotation). Quota
        # failures are recorded against this, not against the pool that happens
        # to be active when the failure is processed.
        model_rotation.WORKER_POOL_KEY: model_rotation.normalize_pool(
            result_metadata.get(model_rotation.WORKER_POOL_KEY)
        ),
        **{
            key: result_metadata.get(key)
            for key in (
                model_rotation.WORKER_MODEL_KEY,
                model_rotation.WORKER_MODEL_RISK_TIER_KEY,
                model_rotation.WORKER_MODEL_REASON_KEY,
            )
            if key in result_metadata
        },
        "notes": result.notes,
        "metadata": result_metadata,
        "request_snapshot": request_snapshot(request),
        # Replacement runs continue the same retry budget, even after a restart.
        "next_retry_at": None,
        "last_error": None,
    }
    if request.reason == REASON_HELPER_CLAIM and not bind_helper_execution_claim(
        config,
        request,
        worker_run_id,
    ):
        worker = state["workers"][worker_run_id]
        worker["status"] = "failed"
        worker["last_event_at"] = utc_now()
        worker["last_error"] = (
            "Helper claim binding failed closed: canonical claim generation, owner, "
            "or run binding changed before worker launch."
        )
        terminate_worker_pid(worker.get("pid"))
        save_runtime_state(config, state)
        write_activity_log(
            config,
            {
                "type": "worker_failed",
                "task_id": request.task_id,
                "target_agent": display_name_for(config, agent["id"]),
                "provider": request.provider,
                "message": worker["last_error"],
                "queue_event_id": event_id_for_log,
                "worker_run_id": worker_run_id,
            },
        )
        return False, worker["last_error"], result.as_dict()
    record_worker_runtime_measurement(
        config,
        state,
        "worker_started",
        {
            "workers_started": 1,
            "queue_leases_started": 1 if queue_event_id else 0,
        },
        details={
            "worker_run_id": worker_run_id,
            "queue_event_id": queue_event_id,
            "task_id": request.task_id,
            "agent_id": agent["id"],
            "provider": request.provider,
            **{
                key: result_metadata.get(key)
                for key in (
                    model_rotation.WORKER_MODEL_KEY,
                    model_rotation.WORKER_MODEL_RISK_TIER_KEY,
                    model_rotation.WORKER_MODEL_REASON_KEY,
                )
                if key in result_metadata
            },
            "lease_expires_at": state["workers"][worker_run_id].get("lease_expires_at"),
        },
        emit_activity=False,
    )
    save_runtime_state(config, state)
    write_activity_log(
        config,
        {
            "type": "worker_started",
            "task_id": request.task_id,
            "target_agent": display_name_for(config, agent["id"]),
            "provider": request.provider,
            **{
                key: result_metadata.get(key)
                for key in (
                    model_rotation.WORKER_MODEL_KEY,
                    model_rotation.WORKER_MODEL_RISK_TIER_KEY,
                    model_rotation.WORKER_MODEL_REASON_KEY,
                )
                if key in result_metadata
            },
            "delivery_mode": result.mode,
            "message": f"Worker started via {result.adapter}: {request.reason}",
            "queue_event_id": event_id_for_log,
            "worker_run_id": worker_run_id,
            "command": result.command,
            "log_path": result.log_path,
            "payload_path": result.payload_path,
            "workspace_mode": request.metadata.get("workspace_mode"),
            "workspace_path": request.metadata.get("workspace_path"),
            "workspace_branch": request.metadata.get("workspace_branch"),
            "status_root": request.metadata.get("status_root"),
            "repository_id": request.metadata.get("repository_id"),
            "base_ref": request.metadata.get("base_ref"),
            "base_sha": request.metadata.get("base_sha"),
            "base_relation": request.metadata.get("base_relation"),
        },
    )
    # This worker is launched and saved: a queue of several is not one silent stage.
    report_item_on_disk()
    return True, worker_run_id, result.as_dict()


def process_queue(
    config: dict[str, Any],
    state: dict[str, Any],
    provider_report: dict[str, Any],
    *,
    agent_ids_override: list[str] | None = None,
    agent_override: str | None = None,
    base_cache: dict | None = None,
) -> bool:
    return worker_lifecycle.process_queue(
        config,
        state,
        provider_report,
        agent_ids_override=agent_ids_override,
        agent_override=agent_override,
        base_cache=base_cache,
    )


# Worker wakeup template always embeds `auto worker 身分是：<DisplayName>` in argv;
# scan /proc to recover the truth when state["workers"] bookkeeping drifts.
WORKER_AGENT_CMDLINE_MARKER = re.compile(r"auto worker 身分是：([A-Za-z][A-Za-z0-9_]*)")


def scan_live_worker_pids_by_agent(proc_root: Path | None = None) -> dict[str, list[int]]:
    """Return live worker PIDs grouped by agent display name parsed from /proc/*/cmdline."""
    root = proc_root if proc_root is not None else Path("/proc")
    result: dict[str, list[int]] = {}
    try:
        entries = list(root.iterdir())
    except OSError:
        return result
    self_pid = os.getpid()
    for entry in entries:
        name = entry.name
        if not name.isdigit():
            continue
        pid = int(name)
        if pid == self_pid:
            continue
        cmdline_path = entry / "cmdline"
        try:
            raw = cmdline_path.read_bytes()
        except OSError:
            continue
        if not raw:
            continue
        cmdline = raw.replace(b"\x00", b" ").decode("utf-8", errors="ignore")
        match = WORKER_AGENT_CMDLINE_MARKER.search(cmdline)
        if not match:
            continue
        agent = match.group(1)
        result.setdefault(agent, []).append(pid)
    return result


def active_worker_refs_for_agent_id(
    state: dict[str, Any],
    agent_id: str | None,
    active_statuses: set[str],
) -> list[str]:
    normalized_agent = normalize_agent_id(agent_id or "")
    if not normalized_agent:
        return []
    normalized_statuses = {str(status or "").strip().lower() for status in active_statuses}
    refs: list[str] = []
    for worker in (state.get("workers", {}) or {}).values():
        worker_agent_id = normalize_agent_id(str(worker.get("agent_id") or ""))
        if worker_agent_id != normalized_agent:
            continue
        worker_status = str(worker.get("status") or "").strip().lower()
        if worker_status not in normalized_statuses:
            continue
        pid = worker.get("pid")
        if pid:
            refs.append(str(pid))
            continue
        run_id = str(worker.get("run_id") or "").strip()
        if run_id:
            refs.append(run_id)
    return sorted(set(refs))


def terminate_worker_pid(pid: int | None) -> bool:
    if not pid:
        return False
    try:
        os.kill(pid, signal.SIGTERM)
    except OSError:
        return False
    return True


def normalize_pr_url(config: dict[str, Any], url: str | None) -> str | None:
    if not url:
        return None
    repo = (((config.get("github_bus") or {}).get("repo")) or "").strip()
    if not repo:
        return url
    expected = f"github.com/{repo}/"
    if "github.com/" in url and expected not in url:
        return None
    return url


def load_discussion_planning_state() -> dict[str, Any] | None:
    payload = load_json(PLANNING_STATE_FILE, default={}) or {}
    if not isinstance(payload, dict):
        return None
    if str(payload.get("planning_mode") or "").strip() != "discussion_planning":
        return None
    return payload


def discussion_planning_is_active(planning_state: dict[str, Any] | None) -> bool:
    if not planning_state:
        return False
    return str(planning_state.get("status") or "").strip() in {"active", "human_required"}


def discussion_planning_needs_materialization(config: dict[str, Any], planning_state: dict[str, Any] | None) -> bool:
    if not planning_state:
        return False
    if str(planning_state.get("status") or "").strip() != "accepted":
        return False
    if str(planning_state.get("human_gate_status") or "").strip() != "approved":
        return False
    if str(planning_state.get("materialized_at") or "").strip():
        return False

    proposed = [payload for payload in list(planning_state.get("proposed_execution_tasks") or []) if isinstance(payload, dict)]
    if not proposed:
        return False

    status = load_json(config_path(config, "status_file", "ai-status.json"), default={}) or {}
    schema = config.get("schema", {})
    tasks_path = str(schema.get("tasks_path", "tasks"))
    task_id_field = str(schema.get("task_id_field", "id"))
    task_map = {
        str(task.get(task_id_field) or "").strip(): task
        for task in list(status.get(tasks_path) or [])
        if isinstance(task, dict) and str(task.get(task_id_field) or "").strip()
    }
    resolver = TaskResolver(task_map)
    session_id = str(planning_state.get("session_id") or "").strip()

    for payload in proposed:
        task_id = str(payload.get("id") or "").strip()
        if not task_id:
            continue
        current = task_map.get(task_id)
        if not isinstance(current, dict):
            if resolver.snapshot(task_id) is not None:
                continue
            return True
        if str(current.get("source_plane") or "").strip().lower() != "planning":
            return True
        source_ref = current.get("source_ref") if isinstance(current.get("source_ref"), dict) else {}
        if session_id and str(source_ref.get("session_id") or "").strip() != session_id:
            return True

    return False


def auto_materialize_discussion_planning(config: dict[str, Any], planning_state: dict[str, Any] | None) -> bool:
    if not discussion_planning_needs_materialization(config, planning_state):
        return False

    status_root = config_path(config, "status_file", "ai-status.json").parent
    script = status_root / "scripts" / "planning_state.py"
    session_id = str((planning_state or {}).get("session_id") or "").strip()
    if not script.exists():
        write_activity_log(
            config,
            {
                "type": "planning_materialization_failed",
                "session_id": session_id,
                "message": f"Planning materialization script not found at {script}.",
            },
        )
        return False

    result = subprocess.run(
        [sys.executable, str(script), "materialize"],
        cwd=str(status_root),
        capture_output=True,
        text=True,
    )
    if result.returncode == 0:
        write_activity_log(
            config,
            {
                "type": "planning_tasks_materialized_auto",
                "session_id": session_id,
                "message": result.stdout.strip() or "Accepted planning session auto-materialized into ai-status.json.",
            },
        )
        return True

    write_activity_log(
        config,
        {
            "type": "planning_materialization_failed",
            "session_id": session_id,
            "message": result.stderr.strip() or result.stdout.strip() or "Planning materialization failed.",
        },
    )
    return False


def discussion_planning_dir(planning_state: dict[str, Any]) -> str:
    planning_dir = str(planning_state.get("planning_dir") or "").strip()
    if planning_dir:
        return planning_dir
    return "docs/02-architecture/consensus/phase1"


def discussion_planning_artifact_path(planning_state: dict[str, Any], artifact_key: str, default_name: str) -> str:
    artifacts = planning_state.get("artifacts") if isinstance(planning_state.get("artifacts"), dict) else {}
    artifact = artifacts.get(artifact_key) if isinstance(artifacts.get(artifact_key), dict) else {}
    path = str(artifact.get("path") or "").strip()
    if path:
        return path
    return f"{discussion_planning_dir(planning_state)}/{default_name}"


def discussion_planning_readout_path(planning_state: dict[str, Any], agent_name: str) -> str:
    readouts = planning_state.get("readouts") if isinstance(planning_state.get("readouts"), dict) else {}
    readout = readouts.get(agent_name) if isinstance(readouts.get(agent_name), dict) else {}
    path = str(readout.get("path") or "").strip()
    if path:
        return path
    return f"{discussion_planning_dir(planning_state)}/{agent_name.lower()}-readout.md"


def discussion_planning_target_files(planning_state: dict[str, Any], agent_name: str) -> list[str]:
    target_files = [
        discussion_planning_artifact_path(planning_state, "planning_readme", "README.md"),
        str(planning_state.get("session_file") or "").strip() or f"{discussion_planning_dir(planning_state)}/planning-session.json",
        *[str(path).strip() for path in list(planning_state.get("brief_files") or []) if str(path).strip()],
        discussion_planning_artifact_path(planning_state, "starter_draft", "starter-draft.md"),
        discussion_planning_artifact_path(planning_state, "consensus_packet", "consensus-packet.md"),
        discussion_planning_readout_path(planning_state, agent_name),
    ]
    for output in list(planning_state.get("expected_outputs") or []):
        if not isinstance(output, dict):
            continue
        if str(output.get("owner") or "").strip() != agent_name:
            continue
        output_path = str(output.get("path") or "").strip()
        if output_path:
            target_files.append(output_path)
    ordered: list[str] = []
    seen: set[str] = set()
    for path in target_files:
        if path in seen:
            continue
        seen.add(path)
        ordered.append(path)
    return ordered


def build_discussion_planning_message(planning_state: dict[str, Any], agent_name: str, target_files: list[str]) -> str:
    session_id = str(planning_state.get("session_id") or "phase1")
    summary = str(planning_state.get("summary") or "").strip()
    objective = str(planning_state.get("objective") or "").strip()
    baton_owner = str(planning_state.get("baton_owner") or "Codex")
    next_reviewer = str(planning_state.get("next_reviewer") or "Codex2")
    current_round = int(planning_state.get("current_round") or 0)
    consensus_status = str(planning_state.get("consensus_status") or "not_started")
    readout_path = discussion_planning_readout_path(planning_state, agent_name)
    role_lines = [
        f"- 先寫你自己的 lane readout：`{readout_path}`",
        "- 只用 cited observations；不要直接改別人的 readout。",
        "- 如果你不是 baton owner，不要直接重寫 `starter-draft.md`。",
        f"- 完成 readout 後，請用 `./scripts/planning-state.sh readout {agent_name} submitted \"{agent_name} readout ready\"` 更新 planning state。",
    ]
    if agent_name == baton_owner:
        role_lines.append("- 你目前是 baton owner，除了自己的 readout，也要把 `starter-draft.md` seed 成可供 cross-review 的共享草稿。")
    if agent_name == "Claude":
        role_lines.append("- 你同時是 facilitator；目前先聚焦 readout 與 cited review，不要提早定稿 consensus packet，除非所有 readout 已齊。")
    return (
        "你被喚醒進入 discussion planning mode。\n\n"
        f"Session: {session_id}\n"
        f"Summary: {summary or 'Align architecture, delivery order, and execution slicing before implementation.'}\n"
        f"Baton owner: {baton_owner}\n"
        f"Next reviewer: {next_reviewer}\n"
        f"Current round: {current_round}\n"
        f"Consensus status: {consensus_status}\n\n"
        "請先閱讀這些 planning canonical files，並以它們作為本輪討論唯一共同真相：\n"
        + "\n".join(f"- {path}" for path in target_files)
        + "\n\n"
        + f"本輪目標：{objective or 'Align architecture, delivery order, and execution slicing before implementation.'}\n\n"
        + "\n".join(role_lines)
        + "\n"
    )


def worker_is_discussion_planning(worker: dict[str, Any]) -> bool:
    request_snapshot = worker.get("request_snapshot", {}) or {}
    metadata = request_snapshot.get("metadata", {}) or {}
    planning = metadata.get("planning")
    if isinstance(planning, dict) and planning:
        return True
    reason = str(request_snapshot.get("reason") or worker.get("reason") or "").strip()
    return reason.startswith("discussion_planning_")


def worker_is_coordination_dispatch(worker: dict[str, Any]) -> bool:
    request_snapshot = worker.get("request_snapshot", {}) or {}
    metadata = request_snapshot.get("metadata", {}) or {}
    coordination = metadata.get("coordination")
    if isinstance(coordination, dict) and coordination:
        return True
    reason = str(request_snapshot.get("reason") or worker.get("reason") or "").strip()
    return reason.startswith("coordination:")


def queue_discussion_planning_event(
    config: dict[str, Any],
    planning_state: dict[str, Any],
    *,
    agent_name: str,
    reason: str,
) -> str:
    agent = agent_config_for(config, agent_name)
    target_files = discussion_planning_target_files(planning_state, agent_name)
    queue_payload = {
        "event_key": (
            f"discussion:{planning_state.get('session_id')}:{agent_name}:{reason}:"
            f"round-{planning_state.get('current_round', 0)}:{planning_state.get('consensus_status', 'not_started')}"
        ),
        "task_id": str(planning_state.get("session_id") or "phase1"),
        "target_agent": agent["id"],
        "target_display_name": display_name_for(config, agent["id"]),
        "provider": agent.get("provider", agent["id"]),
        "reason": reason,
        "message": build_discussion_planning_message(planning_state, agent_name, target_files),
        "context_files": [relpath(path) for path in selected_shared_files(config)],
        "target_files": target_files,
        "metadata": {
            "planning": {
                "session_id": planning_state.get("session_id"),
                "mode": planning_state.get("planning_mode"),
                "baton_owner": planning_state.get("baton_owner"),
            }
        },
    }
    queue_payload = enqueue_event(config, queue_payload)
    write_activity_log(
        config,
        {
            "type": "planning_wake_queued",
            "task_id": queue_payload["task_id"],
            "target_agent": display_name_for(config, agent["id"]),
            "delivery_mode": provider_config(
                config, agent.get("provider", agent["id"])
            ).get("delivery_mode", agent.get("adapter", "file_inbox")),
            "message": f"Discussion planning wake-up queued for {agent_name}: {reason}",
            "queue_event_id": queue_payload["event_id"],
        },
    )
    report_item_on_disk()
    return queue_payload["event_key"]


def file_iso_mtime(path: Path) -> str | None:
    if not path.exists():
        return None
    return datetime.fromtimestamp(path.stat().st_mtime, tz=UTC).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def update_from_log(config: dict[str, Any], worker: dict[str, Any]) -> None:
    log_path_value = worker.get("log_path")
    if not log_path_value:
        return
    log_path = Path(log_path_value)
    if not log_path.exists():
        return
    mtime = file_iso_mtime(log_path)
    if mtime and (not worker.get("last_event_at") or mtime > worker.get("last_event_at", "")):
        worker["last_event_at"] = mtime
    try:
        content = log_path.read_text(encoding="utf-8", errors="ignore")
    except OSError:
        return
    for line in content.splitlines():
        line = line.strip()
        if not line.startswith("{"):
            continue
        try:
            payload = json.loads(line)
        except json.JSONDecodeError:
            continue
        if not worker.get("session_id") and payload.get("session_id"):
            worker["session_id"] = payload.get("session_id")
            worker.setdefault("resume_token", worker["session_id"])
        if payload.get("type") == "result":
            if payload.get("stop_reason") == "tool_deferred":
                # The whole log is re-read on every poll, so an OLD deferral line
                # is seen again on each pass.  Only a worker that is still in an
                # active state can still request approval.
                if str(worker.get("status") or "") in ACTIVE_WORKER_STATUSES:
                    worker["status"] = "waiting_approval"
                    worker["deferred_tool_use"] = payload.get("deferred_tool_use")
            if payload.get("pr_url") and not worker.get("pr_url"):
                worker["pr_url"] = normalize_pr_url(config, payload.get("pr_url"))
            if payload.get("session_url") and not worker.get("session_url"):
                worker["session_url"] = payload.get("session_url")
    if not worker.get("session_id"):
        for pattern in SESSION_ID_PATTERNS:
            match = pattern.search(content)
            if match:
                worker["session_id"] = match.group(1)
                worker.setdefault("resume_token", worker["session_id"])
                break
    if not worker.get("pr_url"):
        for url in URL_PATTERN.findall(content):
            if "/pull/" in url:
                worker["pr_url"] = normalize_pr_url(config, url)
                break
    worker["pr_url"] = normalize_pr_url(config, worker.get("pr_url"))
    if not worker.get("session_url"):
        for url in URL_PATTERN.findall(content):
            if "/agent" in url or "/sessions/" in url:
                worker["session_url"] = url
                break










# Antigravity (`agy`) per-account quota banner. Deliberately NOT a bare
# "quota reached" substring: ordinary application/test output such as
# "AssertionError: expected quota reached banner to be hidden" must stay a real
# task failure. Matching requires agy's full signature (the "Individual quota
# reached" phrase plus its upgrade/reset continuation) AND an antigravity
# provider, so only the real provider banner is treated as a quota outage.
#
# agy also emits a second banner when its third-party (Claude/GPT) models run
# out: "Third-party quota reached. Please switch to Gemini models or upgrade
# your subscription to increase your limits. Resets in 150h16m1s." That one
# used to fall through to the generic 429/RESOURCE_EXHAUSTED capacity markers,
# so the exhausted pool was cooled only for the short probe window instead of
# its stated reset, and an Opus dispatch was relaunched into the same banner
# roughly every 6 minutes (ODP-NATIVE-PROMOTION-FIRSTSCORE-SQL-261123,
# 2026-11-24).
AGY_QUOTA_SIGNATURE_PATTERN = re.compile(
    r"(?:individual|third[\s-]party)\s+quota\s+reached\b[\s.:,!-]*"
    r"(?:please\s+(?:upgrade\s+your\s+subscription|switch\s+to\s+gemini\s+models?)"
    r"|resets?\s+in\b|try\s+again\s+(?:in|after)\b)",
    re.IGNORECASE,
)






# Claude CLI session/weekly limits. The session banner is
# "You've hit your session limit · resets 5pm (UTC)", which the generic
# "hit your limit"/"hit your usage limit" markers do NOT match because of the
# extra "session" token — so it used to classify as a plain `terminal` failure,
# skipping both the provider pause path and the environmental-failure exemption
# in record_task_failure_streak (observed: a single session-limit window drove
# ODP-STORE-OPENING-001:claude to count=34).
#
# Deliberately NOT a bare "hit your session limit" substring: provider scoping
# alone cannot separate the banner from task output, because a Claude worker
# reports its own application/assertion text too. "AssertionError: expected
# You've hit your session limit banner to be hidden" is a genuine task failure
# and must stay `terminal`. Matching therefore requires the banner's reset
# continuation (observed separator: "·"; also accept the plain/dash forms and
# an explicit "resets at"), mirroring AGY_QUOTA_SIGNATURE_PATTERN above.
# The weekly banner is anchored to its CLI prefix; structured failures are
# unwrapped only from a first-party usage_limit_reached terminal result.
CLAUDE_SESSION_LIMIT_PATTERN = re.compile(
    r"(?:hit\s+your\s+session|^(?:error:\s*)?you(?:'ve| have)\s+hit\s+your\s+weekly)\s+limit\b"
    r"[\s.,!·•|\-–—]*"
    r"(?:resets?\b|try\s+again\s+(?:in|at|after)\b)",
    re.IGNORECASE,
)










WORKER_RUNTIME_METRIC_COUNTERS = (
    "workers_started",
    "queue_leases_started",
    "marker_updates",
    "lease_refreshes",
    "helper_claim_renewals",
    "helper_claim_releases",
    "missing_process_workers_failed",
    "expired_lease_workers_failed",
    "supersede_deferrals",
    "started_queue_records_requeued",
    "started_queue_records_failed",
    "stale_queue_records_completed",
    "capacity_pending_queue_events",
)
























_QUOTA_RETRY_AT_PATTERN = re.compile(
    r"\btry again at\s+(?P<hour>\d{1,2})(?::(?P<minute>\d{2}))?\s*(?P<meridiem>[ap]\.?m\.?)?",
    re.IGNORECASE,
)
_QUOTA_RETRY_AT_DATE_PATTERN = re.compile(
    r"\b(?:try again at|resets(?: at)?)\s+"
    r"(?P<month>jan(?:uary)?|feb(?:ruary)?|mar(?:ch)?|apr(?:il)?|may|jun(?:e)?|jul(?:y)?|aug(?:ust)?|"
    r"sep(?:tember)?|oct(?:ober)?|nov(?:ember)?|dec(?:ember)?)\s+"
    r"(?P<day>\d{1,2})(?:st|nd|rd|th)?(?:,\s*|\s+)"
    r"(?:(?P<year>\d{4})\s+)?"
    r"(?P<hour>\d{1,2})(?::(?P<minute>\d{2}))?\s*(?P<meridiem>[ap]\.?m\.?)?",
    re.IGNORECASE,
)
_QUOTA_RESETS_AT_PATTERN = re.compile(
    r"\bresets\s+(?:at\s+)?(?P<hour>\d{1,2})(?::(?P<minute>\d{2}))?\s*(?P<meridiem>[ap]\.?m\.?)?",
    re.IGNORECASE,
)
_MONTH_NAME_TO_NUMBER = {
    "jan": 1,
    "january": 1,
    "feb": 2,
    "february": 2,
    "mar": 3,
    "march": 3,
    "apr": 4,
    "april": 4,
    "may": 5,
    "jun": 6,
    "june": 6,
    "jul": 7,
    "july": 7,
    "aug": 8,
    "august": 8,
    "sep": 9,
    "september": 9,
    "oct": 10,
    "october": 10,
    "nov": 11,
    "november": 11,
    "dec": 12,
    "december": 12,
}






































_TRANSIENT_INFRA_REASON_MARKERS = (
    "timeout waiting for response",
    "error: timeout",
    "request timed out",
    "read timed out",
    "deadline exceeded",
    "connection reset",
    "connection aborted",
    "socket hang up",
)






























READY_WITHOUT_HANDOFF_PATTERNS = (
    re.compile(r"\bready\s+(?:for|to)\s+(?:independent\s+)?(?:review|re-review)\b", re.IGNORECASE),
    re.compile(r"\bawaiting\s+(?:independent\s+)?(?:review|re-review)\b", re.IGNORECASE),
    re.compile(r"\bwaiting\s+for\s+(?:independent\s+)?(?:review|re-review)\b", re.IGNORECASE),
    re.compile(r"\bpending\s+(?:independent\s+)?(?:review|re-review)\b", re.IGNORECASE),
    re.compile(r"(?:等待|待)(?:獨立)?(?:審查|審核|複核|review)"),
    re.compile(r"(?:已可|可以|準備)(?:送|進入)?(?:獨立)?(?:審查|審核|複核|review)"),
)


























AGENT_OPEN_TASK_STATUSES = ("todo", "in_progress", "review", "review_approved", "blocked")







































def _claude_resume_allowed_tools(approval: dict[str, Any] | None) -> list[str]:
    if not approval:
        return []
    candidates: list[str] = []
    for value in (
        approval.get("resume_override_rule"),
        approval.get("suggested_rule"),
    ):
        if not isinstance(value, str):
            continue
        normalized = value.strip()
        if normalized and normalized not in candidates:
            candidates.append(normalized)
    if candidates:
        return candidates
    tool_name = approval.get("tool_name")
    if isinstance(tool_name, str) and tool_name.strip():
        return [tool_name.strip()]
    return []




DEFERRED_TOOL_RISK_CLASS = "claude_deferred_tool"












def poll_workers(config: dict[str, Any], state: dict[str, Any], provider_report: dict[str, Any] | None = None) -> bool:
    return worker_lifecycle.poll_workers(config, state, provider_report=provider_report)








def auto_commit_archive_settings(config: dict[str, Any]) -> dict[str, Any]:
    raw = config.get("auto_commit_archive")
    settings = raw if isinstance(raw, dict) else {}
    return {
        "enabled": bool(settings.get("enabled", True)),
        "tick_interval_seconds": int(settings.get("tick_interval_seconds", 1800) or 0),
        "script_timeout_seconds": int(settings.get("script_timeout_seconds", 180)),
    }


def maybe_auto_commit_archive(
    config: dict[str, Any],
    state: dict[str, Any],
    *,
    base_cache: dict | None = None,
) -> bool:
    """Run archive backfill through the same Worker Manager lease as tasks.

    ``auto_commit_archive.py`` may copy/commit/publish archive files, but it
    never gets to choose a checkout, fetch a base, or create/remove a worktree.
    Keeping those authority decisions here prevents an innocuous maintenance
    job from growing a second Git workspace manager.
    """
    settings = auto_commit_archive_settings(config)
    if not settings["enabled"]:
        return False

    interval = settings["tick_interval_seconds"]
    bucket = state.setdefault("auto_commit_archive", {})
    if interval > 0:
        last_at = bucket.get("last_run_at")
        last_dt = _parse_iso_utc(str(last_at or ""))
        now = datetime.now(UTC)
        if last_dt is not None and (now - last_dt).total_seconds() < interval:
            return False
    bucket["last_run_at"] = utc_now()

    try:
        repo_root = config_path(config, "status_file").parents[0]
    except KeyError:
        bucket["last_error"] = "status_file path not configured"
        return False
    script = repo_root / ".orchestrator" / "auto_commit_archive.py"
    if not script.exists():
        bucket["last_error"] = "script missing"
        return False

    try:
        import auto_commit_archive

        pending = auto_commit_archive.detect_pending()
        trigger, trigger_reason = auto_commit_archive.should_trigger(pending)
    except Exception as exc:
        bucket["last_error"] = f"archive inspection failed: {type(exc).__name__}: {exc}"
        return False
    if not trigger:
        bucket["last_result"] = f"no trigger: {trigger_reason}"
        return False
    try:
        archive_pr_open = auto_commit_archive.open_pr_exists()
    except auto_commit_archive.OpenPrLookupError as exc:
        # Unknown is not "none": leasing now could publish a duplicate.
        bucket["last_result"] = "archive PR lookup unknown"
        bucket["last_error"] = f"open archive PR unknown, no lease requested: {exc}"
        return False
    if archive_pr_open:
        bucket["last_result"] = "existing archive PR"
        return False

    stamp = datetime.now(UTC).strftime(auto_commit_archive.TASK_ID_TIME_FORMAT)
    task_id = f"{auto_commit_archive.TASK_ID_PREFIX}-{stamp}"
    archive_repo = str((config.get("github_bus") or {}).get("repo") or "").strip()
    lease_request = DeliveryRequest(
        agent_id="orchestrator",
        provider="internal",
        delivery_mode="maintenance",
        message="Archive backfill maintenance lease.",
        task_id=task_id,
        reason="archive_maintenance",
        metadata={
            "workspace_task_id": task_id,
            "task": {
                "id": task_id,
                "branch": f"task/{task_id}",
                **({"repository": archive_repo} if archive_repo else {}),
            },
        },
    )
    lease_ok, lease_error = prepare_worker_workspace(
        config,
        state,
        lease_request,
        queue_event_id=None,
        target_agent="Orchestrator",
        base_cache=base_cache,
    )
    if not lease_ok:
        bucket["last_error"] = f"archive lease blocked: {lease_error}"
        return False
    workspace_path = str(lease_request.metadata.get("workspace_path") or "")
    if not workspace_path:
        bucket["last_error"] = "archive lease returned no workspace path"
        return False

    try:
        proc = subprocess.run(
            [
                "python3",
                str(script),
                "--quiet",
                "--workspace",
                workspace_path,
                "--task-id",
                task_id,
            ],
            cwd=str(repo_root),
            capture_output=True,
            text=True,
            timeout=settings["script_timeout_seconds"],
        )
    except subprocess.TimeoutExpired:
        bucket["last_error"] = "timeout"
        return False
    except OSError as exc:
        bucket["last_error"] = f"spawn failed: {exc}"
        return False

    bucket["last_exit"] = proc.returncode
    stdout_tail = (proc.stdout or "").strip().splitlines()[-1:] if proc.stdout else []
    stderr_tail = (proc.stderr or "").strip().splitlines()[-1:] if proc.stderr else []
    bucket["last_stdout"] = stdout_tail[0] if stdout_tail else ""
    bucket["last_stderr"] = stderr_tail[0] if stderr_tail else ""
    # Script prints "auto_commit_archive: opened PR for ..." when it actually opens one.
    return proc.returncode == 0 and "opened PR for" in (proc.stdout or "")


def trim_worker_history(state: dict[str, Any], max_entries: int) -> None:
    compact_worker_history(state, max_entries)


def finish_loop_stage_timing(state: dict[str, Any], stage: str, started_at: float) -> None:
    duration_ms = max(0, int(round((time.monotonic() - started_at) * 1000)))
    supervisor_state = state.setdefault("supervisor", {})
    timings = supervisor_state.setdefault("last_stage_timings_ms", {})
    timings[str(stage)] = duration_ms
    slowest = max(timings.items(), key=lambda item: item[1], default=(None, 0))
    supervisor_state["slowest_stage"] = slowest[0]
    supervisor_state["slowest_stage_duration_ms"] = slowest[1]


def reconcile_queue_records(config: dict[str, Any], state: dict[str, Any]) -> bool:
    changed = False
    queue_events = state.get("queue", {}).get("events", {})
    if not queue_events:
        return False
    active_statuses = active_worker_statuses(config)
    for event_id, record in queue_events.items():
        workers = queue_event_holders(state, event_id)
        if not workers:
            continue
        if any(worker.get("status") in active_statuses for worker in workers):
            continue
        latest = sorted(workers, key=lambda item: item.get("last_event_at") or "", reverse=True)[0]
        next_status = "failed" if any(worker.get("status") == "failed" for worker in workers) else "completed"
        if record.get("status") != next_status:
            record["status"] = next_status
            record["processed_at"] = latest.get("last_event_at") or utc_now()
            if next_status == "failed" and latest.get("last_error"):
                record["error"] = latest.get("last_error")
            changed = True
    return changed


def reconcile_runtime_on_boot(config: dict[str, Any], state: dict[str, Any]) -> bool:
    changed = False
    now = datetime.now(UTC)
    active_statuses = active_worker_statuses(config)
    redispatch_statuses = redispatch_candidate_statuses(config)
    counts = {
        "marker_updates": 0,
        "lease_refreshes": 0,
        "missing_process_workers_failed": 0,
        "expired_lease_workers_failed": 0,
        "started_queue_records_requeued": 0,
        "started_queue_records_failed": 0,
        "stale_queue_records_completed": 0,
    }
    try:
        task_map = task_index_from_status(config, load_status(config))
    except KeyError:
        task_map = {}
    workers = state.setdefault("workers", {})

    for run_id, worker in list(workers.items()):
        if not isinstance(worker, dict):
            continue
        pending_fence = worker.get("pending_fence")
        if isinstance(pending_fence, dict):
            if worker_writers_are_alive(worker):
                terminate_worker_writers(worker)
            if not worker_writers_are_alive(worker):
                settled = _settle_fenced_sibling_worker(
                    config,
                    state,
                    worker,
                    str(pending_fence.get("pool_id") or ""),
                    str(pending_fence.get("reason") or ""),
                )
                if settled:
                    changed = True
                    continue
            changed = True
            continue
        if worker.get("status") == "failed":
            task_id = str(worker.get("task_id") or "")
            task = task_map.get(task_id)
            handoff_blocks = ((state.get("worker_worktrees") or {}).get("handoff_blocks") or {})
            if (
                str((task or {}).get("status") or "").lower() in {"todo", "in_progress"}
                and task_id not in handoff_blocks
                and _dead_owner_continuation_eligible(config, worker, task)
            ):
                if preserve_dead_worker_worktree(
                    config,
                    state,
                    worker,
                    task=task,
                    trigger="boot_handoff_recovery",
                ):
                    changed = True
            continue
        if worker.get("status") not in active_statuses:
            continue
        marker_changed = update_worker_runtime_markers(worker)
        if marker_changed:
            counts["marker_updates"] += 1
            changed = True
        status_before_log_update = worker.get("status")
        if provider_uses_claude_cli(config, worker.get("provider")):
            update_from_log(config, worker)
            if _deferred_tool_use_receipt(worker) is not None:
                try:
                    approval = correlate_deferred_tool_approval(
                        config,
                        worker,
                        load_approval_state(config),
                    )
                except Exception as error:  # pragma: no cover - queue write failures must fail closed
                    worker["status"] = status_before_log_update
                    write_activity_log(
                        config,
                        {
                            "type": "worker_deferred_approval_failed",
                            "provider": worker.get("provider"),
                            "task_id": worker.get("task_id"),
                            "message": f"Could not record deferred tool approval for {run_id} during boot: {error}",
                            "worker_run_id": run_id,
                        },
                    )
                else:
                    # A flushed Claude result can outlive its runner process.
                    # Preserve it for the normal poll path instead of treating
                    # the missing PID as a generic worker exit.
                    changed = True
                    # None if it was in the queue. The permission hook may have added it since: that one names no source.
                    if (approval or {}).get("correlation_source") == "supervisor_deferred_tool_receipt":
                        report_item_on_disk()
        alive = pid_is_alive(worker.get("pid"))
        missing_process = worker.get("status") in {"running", "stalled"} and not alive
        expired_lease = alive and worker_lease_is_expired(config, worker, now)
        if alive and not expired_lease and worker.get("last_heartbeat_at") and not worker_heartbeat_is_stale(config, worker, now):
            refresh_worker_lease(config, worker, now)
            counts["lease_refreshes"] += 1
            if worker.get("queue_event_id") and not queue_event_moved_from_worker(state, worker):
                record = queue_event_record(state, worker["queue_event_id"])
                record["lease_owner"] = worker.get("run_id")
                record["lease_expires_at"] = queue_lease_expiry(config, now)
            changed = True
            continue
        if not missing_process and not expired_lease:
            continue
        if alive:
            terminate_worker_pid(worker.get("pid"))
        # The process is gone (or has just been terminated) and nothing else is
        # writing to its worktree. Preservation used to wait for the next lease
        # attempt on this task, which is precisely the attempt that fails when
        # the worker died before publishing a branch.
        preserve_dead_worker_worktree(
            config,
            state,
            worker,
            task=task_map.get(str(worker.get("task_id") or "")),
            trigger="expired_lease" if expired_lease else "missing_process",
        )
        reason = (
            "Worker lease expired during supervisor boot reconciliation."
            if expired_lease
            else "Worker process missing during supervisor boot reconciliation."
        )
        runner_succeeded = is_structured_successful_worker(worker)
        if runner_succeeded and (worker_is_discussion_planning(worker) or worker_is_coordination_dispatch(worker)):
            worker["status"] = "completed"
            worker["last_event_at"] = worker.get("runner_finished_at") or utc_now()
            clear_task_failure_streak(state, worker=worker, config=config)
            finalize_queue_event_record(config, state, worker, "completed")
            write_activity_log(
                config,
                {
                    "type": "worker_completed",
                    "provider": worker.get("provider"),
                    "task_id": worker.get("task_id"),
                    "message": "Control worker exited successfully during supervisor boot reconciliation.",
                    "worker_run_id": run_id,
                    "pr_url": worker.get("pr_url"),
                    "session_url": worker.get("session_url"),
                },
            )
            changed = True
            continue

        task_status = str(task_map.get(str(worker.get("task_id") or ""), {}).get("status") or "").lower()
        terminal_statuses = {
            str(value).lower()
            for value in ready_dispatch_settings(config).get("worker_terminal_statuses", ["done", "review_approved"])
        }
        current_task = task_map.get(str(worker.get("task_id") or ""), {})
        success_outcome = (
            successful_worker_exit_outcome(
                worker,
                current_task,
                terminal_statuses=terminal_statuses,
            )
            if runner_succeeded
            else None
        )
        # A provider CLI that printed its quota banner and still exited 0 (pi)
        # is a quota failure, not a worker that ran and achieved nothing. A
        # finalize run whose card stayed approved at the same version proves
        # nothing by its "lifecycle_complete" either, so the poll's own rule
        # decides both before any completion is recorded.
        zero_exit_quota_reason = (
            worker_lifecycle._zero_exit_quota_failure(config, worker, current_task, success_outcome)
            if runner_succeeded
            else None
        )
        if runner_succeeded and not zero_exit_quota_reason and success_outcome in {
            "lifecycle_complete",
            "review_decided",
            "incremental_progress",
        }:
            worker["status"] = "completed"
            worker["last_event_at"] = worker.get("runner_finished_at") or utc_now()
            worker["progress_outcome"] = success_outcome
            clear_task_failure_streak(state, worker=worker, config=config)
            finalize_queue_event_record(config, state, worker, "completed")
            write_activity_log(
                config,
                {
                    "type": "worker_completed",
                    "provider": worker.get("provider"),
                    "task_id": worker.get("task_id"),
                    "message": (
                        "Worker recorded meaningful incremental progress before supervisor boot reconciliation; task remains dispatchable."
                        if success_outcome == "incremental_progress"
                        else "Worker completed its required task lifecycle transition before supervisor boot reconciliation."
                    ),
                    "worker_run_id": run_id,
                    "pr_url": worker.get("pr_url"),
                    "session_url": worker.get("session_url"),
                    "progress_outcome": success_outcome,
                },
            )
            changed = True
            continue

        if runner_succeeded and not zero_exit_quota_reason:
            reason = NO_PROGRESS_WORKER_EXIT_REASON
            record_task_failure_streak(
                state,
                worker,
                reason,
                failure_kind="no_progress",
                config=config,
            )
        detected_reason = zero_exit_quota_reason or (
            None if runner_succeeded else detect_worker_failure(worker)
        )
        if detected_reason:
            failure = classify_worker_failure(config, worker, detected_reason)
            failure_summary = summarize_failure_reason(
                detected_reason,
                str(worker.get("provider") or worker.get("agent_id") or ""),
            )
            raw_ref = write_failure_evidence(
                config,
                worker=worker,
                reason=detected_reason,
                failure_kind=str(failure.get("kind") or ""),
            )
            if raw_ref:
                report_item_on_disk()
            record_task_failure_streak(
                state,
                worker,
                detected_reason,
                failure_kind=str(failure.get("kind") or ""),
                config=config,
            )
            failure_kind = str(failure.get("kind") or "")
            if should_pause_dispatch_for_failure_kind(failure_kind):
                mark_provider_dispatch_paused(
                    config,
                    state,
                    str(worker.get("provider") or worker.get("agent_id") or ""),
                    detected_reason,
                    task_id=str(worker.get("task_id") or ""),
                    worker_run_id=str(worker.get("run_id") or ""),
                    failure_kind=failure_kind,
                    pause_kind=failure_kind,
                    raw_ref=raw_ref,
                    worker=worker,
                )
            if is_terminal_quota_failure_kind(failure_kind):
                fence_account_pool_workers(config, state, worker, detected_reason)
            reason = failure_summary.get("summary") or detected_reason
            worker["last_error_raw_ref"] = raw_ref
        worker["status"] = "failed"
        worker["last_event_at"] = utc_now()
        worker["last_error"] = reason
        finalize_queue_event_record(config, state, worker, "failed", reason)
        if expired_lease:
            counts["expired_lease_workers_failed"] += 1
        else:
            counts["missing_process_workers_failed"] += 1
        write_activity_log(
            config,
            {
                "type": "worker_failed",
                "provider": worker.get("provider"),
                "task_id": worker.get("task_id"),
                "message": reason,
                "worker_run_id": run_id,
            },
        )
        changed = True

    queue_records = state.setdefault("queue", {}).setdefault("events", {})
    try:
        queued_events = load_event_queue(config)
    except KeyError:
        queued_events = []
    for event in queued_events:
        event_id = str(event.get("event_id") or "")
        if not event_id:
            continue
        record = queue_records.get(event_id)
        if not isinstance(record, dict):
            continue
        if str(record.get("status") or "") not in {"started", "stalled"}:
            continue
        related_active = [
            worker for worker in queue_event_holders(state, event_id) if worker.get("status") in active_statuses
        ]
        if related_active:
            continue
        skip_message = stale_dispatch_skip_message(config, event, task_map)
        if skip_message:
            record["status"] = "completed"
            record["processed_at"] = utc_now()
            record["skip_reason"] = "stale_dispatch_event"
            record["requeue_reason"] = "started event became stale while supervisor was offline"
            counts["stale_queue_records_completed"] += 1
            changed = True
            continue
        task_status = str(task_map.get(str(event.get("task_id") or ""), {}).get("status") or "").lower()
        if task_status in redispatch_statuses:
            _reset_queue_record_for_redispatch(
                record,
                reason="started queue record had no active worker during supervisor boot reconciliation",
            )
            counts["started_queue_records_requeued"] += 1
        else:
            record["status"] = "failed"
            record["processed_at"] = utc_now()
            record["error"] = "Started queue record had no active worker and task is no longer redispatchable."
            counts["started_queue_records_failed"] += 1
        changed = True
    corrective_counts = {
        key: counts[key]
        for key in (
            "missing_process_workers_failed",
            "expired_lease_workers_failed",
            "started_queue_records_requeued",
            "started_queue_records_failed",
            "stale_queue_records_completed",
        )
    }
    record_worker_runtime_measurement(
        config,
        state,
        "boot_reconciliation",
        counts,
        emit_activity=bool(positive_runtime_counts(corrective_counts)),
    )
    return changed

def reviewer_failover_settings(config: dict[str, Any]) -> dict[str, Any]:
    """Settings for the only automatic reassignment: an unavailable reviewer."""
    settings = dict(ready_dispatch_settings(config).get("reviewer_failover", {}) or {})
    settings.setdefault("enabled", True)
    return settings


def task_is_sidecar(task: dict[str, Any]) -> bool:
    return str(task.get("task_class") or "").strip().lower() == "sidecar"


def task_is_human_gate(task: dict[str, Any]) -> bool:
    task_class = str(task.get("task_class") or "").strip().lower()
    gate_status = str(task.get("gate_status") or "").strip().lower()
    return (
        task_class == "human_gate"
        or bool(task.get("human_required_roles"))
        or gate_status.startswith("pending_human")
    )


def review_submission_is_complete(config: dict[str, Any], task: dict[str, Any]) -> bool:
    """Return whether review has immutable, task-scoped remote PR provenance."""
    submission = task.get("review_submission")
    if not isinstance(submission, dict):
        return False
    task_id = str(task.get("id") or "").strip()
    github = task.get("github") if isinstance(task.get("github"), dict) else {}
    explicit_branch = str(github.get("head_branch") or task.get("branch") or "").strip()
    expected_branch = explicit_branch or f"task/{task_id}"
    expected_base = str((config.get("branch_workflow") or {}).get("dev_branch") or "dev").strip()
    try:
        pr_number = int(submission.get("pr_number") or 0)
    except (TypeError, ValueError):
        pr_number = 0
    task_ref = task_id.lower().replace("_", "-")
    branch_ref = expected_branch.strip("/").lower().replace("_", "-")
    # A task may need a distinct, auditable replacement branch (for example
    # ``task/<task-id>-clean``) while an older PR ref remains published. Accept
    # only the task-id itself or a suffix separated by ``-``/``/``; never treat
    # an unrelated branch that merely contains the task id as its provenance.
    branch_task_match = (
        branch_ref == task_ref
        or branch_ref.endswith(f"/{task_ref}")
        or branch_ref.startswith(f"{task_ref}-")
        or branch_ref.startswith(f"task/{task_ref}-")
    )
    return bool(
        task_id
        and pr_number > 0
        and branch_task_match
        and str(submission.get("branch") or "") == expected_branch
        and str(submission.get("base_branch") or "") == expected_base
        and re.fullmatch(r"[0-9a-fA-F]{40}|[0-9a-fA-F]{64}", str(submission.get("remote_sha") or ""))
    )


def task_actor_assignment_block_reason(
    config: dict[str, Any],
    state: dict[str, Any],
    task: dict[str, Any],
    agent_name: str | None,
    *,
    require_dispatch_eligibility: bool = True,
    role: str | None = None,
) -> str | None:
    """Return a stable assignment problem, excluding momentary slot occupancy.

    Non-dispatchable and human-gate tasks still need registered actors for
    durable ownership and audit history, but their actors must not be judged
    by the dispatch predicate that deliberately rejects those task classes.

    `role` names which side of the assignment is being audited, so an actor that
    a role/provider policy excludes is reported here as a stable assignment
    problem rather than only being skipped later by the selector. That is what
    makes a reviewer left on an excluded lane get repaired instead of sitting on
    the board looking assigned while no dispatch will ever reach it.
    """
    name = str(agent_name or "").strip()
    if not name:
        return "missing actor"
    if is_human_gate_agent(name):
        return None
    normalized = normalize_agent_id(name)
    agent = (config.get("agents", {}) or {}).get(normalized)
    if not isinstance(agent, dict):
        return f"unregistered actor {name}"
    if agent_is_dispatch_slot(agent):
        return f"actor {name} is a dispatch slot"
    if not require_dispatch_eligibility:
        return None
    if not agent_can_take_task(config, name, task, role=role, assignment_only=True):
        return f"actor {name} is disabled or not eligible for this task"
    pool_reason = account_pool_dispatch_block_reason(config, name, runtime_state=state)
    # A pool cooldown affects availability, not the assigned role.
    if pool_reason and not pool_reason.partition(":")[0].endswith(" is cooldown"):
        return pool_reason
    provider = str(agent.get("provider") or normalized)
    return provider_runtime_config_block_reason(config, provider)


_WAITING_FOR_REPAIR_CLAUSE_RE = re.compile(
    r"(?:^Auto-reconciled task assignment integrity: |, )"
    r"waiting_for (?P<old>[^\s,]+) -> (?P<new>[^\s,.]+)(?=, |\.$)"
)
_RECOVERY_ALLOWED_LOG_TYPES = frozenset(
    {
        "github_ops_issue_synced",
        "github_review_pr_synced",
        "github_review_gate_synced",
        "worker_supersede_deferred",
        "worker_death_worktree_not_preserved",
        "worker_superseded",
        "worker_progress_recorded",
        "worker_completed",
        "worker_exited",
        "stale_status_write_rejected",
    }
)


def _parse_utc_datetime(ts: Any) -> datetime | None:
    parsed = parse_iso_timestamp(ts)
    if parsed is None:
        return None
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=UTC)
    return parsed.astimezone(UTC)


def _canonical_management_wait_actor(agent_name: str | None) -> str | None:
    name = str(agent_name or "").strip()
    if not name or is_human_gate_agent(name):
        return None
    non_human = {
        actor.casefold(): actor
        for actor in runtime_ai_status.NON_WORKER_ACTORS
        if not is_human_gate_agent(actor)
    }
    return non_human.get(name.casefold())


def _parse_waiting_for_repair_clause(message: str) -> tuple[str, str] | None:
    if not message.startswith("Auto-reconciled task assignment integrity: "):
        return None
    matches = list(_WAITING_FOR_REPAIR_CLAUSE_RE.finditer(message))
    if len(matches) != 1:
        return None
    match = matches[0]
    return match.group("old"), match.group("new")


def _recoverable_mismatched_management_waiting_for(
    config: dict[str, Any],
    status: dict[str, Any],
    task: dict[str, Any],
) -> dict[str, str] | None:
    """Return proven recovery metadata for a mis-repaired management wait, or None.

    Only recovers a blocked task whose `waiting_for` was rewritten from a
    registered non-human management actor (e.g. Orchestrator) to its owner by
    `normalize_task_assignment_integrity`, while the unique open blocker and
    native activity log agree on the original management target and no
    conflicting, human, approval, or role-change event intervened.
    """
    if not isinstance(status, dict) or not isinstance(task, dict):
        return None
    revision = status.get(STATUS_WRITE_REVISION_FIELD)
    if not isinstance(revision, str) or not revision.strip():
        return None
    task_id = str(task.get("id") or "").strip()
    if not task_id or task_index_from_status(config, status).get(task_id) != task:
        return None
    blockers = status.get("blockers")
    if not isinstance(blockers, list) or not all(isinstance(item, dict) for item in blockers):
        return None
    handoffs = status.get("handoffs", [])
    if not isinstance(handoffs, list) or not all(isinstance(item, dict) for item in handoffs):
        return None

    if str(task.get("status") or "").strip().lower() != "blocked":
        return None
    if task_is_human_gate(task) or bool(task.get("non_dispatchable")):
        return None
    if runtime_ai_status.task_unresolved_human_or_independent_gate_reason(task) is not None:
        return None
    if task.get("human_continuation_approval") is not None:
        return None
    approval_history = task.get("human_continuation_approval_history")
    if approval_history is not None:
        if not isinstance(approval_history, list) or not all(
            isinstance(item, dict) for item in approval_history
        ):
            return None
        if any(
            str(item.get("status") or "").strip().lower() == "issued"
            for item in approval_history
        ):
            return None

    owner = str(task.get("owner") or "").strip()
    reviewer = str(task.get("reviewer") or "").strip()
    current_waiting = str(task.get("waiting_for") or "").strip()
    if not owner or not reviewer or not current_waiting or owner == reviewer:
        return None
    if is_human_gate_agent(owner) or _canonical_management_wait_actor(owner) is not None:
        return None
    if is_human_gate_agent(reviewer) or _canonical_management_wait_actor(reviewer) is not None:
        return None
    if is_human_gate_agent(current_waiting) or _canonical_management_wait_actor(current_waiting) is not None:
        return None
    if current_waiting != owner:
        return None

    assignment_note = str(task.get("assignment_note") or "").strip()
    note_clause = _parse_waiting_for_repair_clause(assignment_note)
    if note_clause is None:
        return None
    note_old, note_new = note_clause
    note_old_mgmt = _canonical_management_wait_actor(note_old)
    if note_new != current_waiting or note_old_mgmt is None:
        return None

    unresolved_blockers = [
        item
        for item in blockers
        if item.get("task_id") == task_id
        and str(item.get("status") or "").strip().lower() != "resolved"
    ]
    if len(unresolved_blockers) != 1:
        return None
    open_blocker = unresolved_blockers[0]
    if str(open_blocker.get("status") or "").strip().lower() != "open":
        return None
    target_management_actor = _canonical_management_wait_actor(open_blocker.get("waiting_for"))
    if target_management_actor is None or target_management_actor != note_old_mgmt:
        return None
    if runtime_ai_status.task_unresolved_human_or_independent_gate_reason(open_blocker) is not None:
        return None
    if str(open_blocker.get("owner") or "").strip() != owner:
        return None
    if open_blocker.get("retargeted_at"):
        return None
    blocker_created_at = _parse_utc_datetime(open_blocker.get("created_at"))
    blocker_message = str(open_blocker.get("message") or "").strip()
    if blocker_created_at is None or not blocker_message:
        return None

    has_task_event_version = (
        "task_event_version" in task and task.get("task_event_version") is not None
    )
    task_event_version = task.get("task_event_version")
    if has_task_event_version and (type(task_event_version) is not int or task_event_version < 0):
        return None
    last_task_event = task.get("last_task_event")
    if last_task_event is not None:
        if not isinstance(last_task_event, dict) or not has_task_event_version:
            return None
        if last_task_event.get("task_id") != task_id:
            return None
        if (
            type(last_task_event.get("event_version")) is not int
            or last_task_event.get("event_version") != task_event_version
        ):
            return None
        if is_human_gate_agent(last_task_event.get("agent")):
            return None

    note_history = task.get("note_history")
    note_history_by_id: dict[str, dict[str, Any]] = {}
    if note_history is not None:
        if not isinstance(note_history, list) or not all(
            isinstance(item, dict) for item in note_history
        ):
            return None
        for item in note_history:
            event_id = item.get("event_id")
            if isinstance(event_id, str) and event_id:
                note_history_by_id[event_id] = item

    log_path = config_path(config, "activity_log")
    if not log_path.is_file():
        return None
    try:
        raw_lines = log_path.read_text(encoding="utf-8").splitlines()
    except OSError:
        return None
    task_entries: list[dict[str, Any]] = []
    for raw_line in raw_lines:
        stripped = raw_line.strip()
        if not stripped:
            continue
        try:
            entry = json.loads(stripped)
        except (ValueError, TypeError):
            return None
        if not isinstance(entry, dict):
            return None
        if entry.get("task_id") == task_id:
            task_entries.append(entry)

    for entry in task_entries:
        ev_ver = entry.get("event_version")
        if ev_ver is not None:
            if type(ev_ver) is not int or ev_ver < 0:
                return None
            if not has_task_event_version or task_event_version < ev_ver:
                return None
            if ev_ver == task_event_version and isinstance(last_task_event, dict):
                if entry.get("event_id") != last_task_event.get("event_id"):
                    return None

    expected_blocker_message = f"Blocked on {target_management_actor}: {blocker_message}"
    blocker_matches = [
        idx
        for idx, entry in enumerate(task_entries)
        if entry.get("type") == "blocker"
        and _parse_utc_datetime(entry.get("ts")) == blocker_created_at
        and str(entry.get("agent") or "").strip() == owner
        and str(entry.get("message") or "").strip() == expected_blocker_message
    ]
    if len(blocker_matches) != 1:
        return None
    blocker_idx = blocker_matches[0]

    repair_matches: list[int] = []
    for idx, entry in enumerate(task_entries):
        if entry.get("type") != "task_assignment_integrity_repaired":
            continue
        entry_ts = _parse_utc_datetime(entry.get("ts"))
        if idx > blocker_idx or (entry_ts is not None and entry_ts >= blocker_created_at and idx >= blocker_idx):
            repair_matches.append(idx)
        elif entry_ts is not None and entry_ts > blocker_created_at:
            return None
    if len(repair_matches) != 1:
        return None
    repair_idx = repair_matches[0]
    repair_event = task_entries[repair_idx]
    repair_ts = _parse_utc_datetime(repair_event.get("ts"))
    if repair_ts is None or repair_ts < blocker_created_at:
        return None
    if str(repair_event.get("agent") or "").strip() != "Orchestrator":
        return None
    if str(repair_event.get("message") or "").strip() != assignment_note:
        return None
    if _parse_waiting_for_repair_clause(str(repair_event.get("message") or "").strip()) != note_clause:
        return None
    repair_issues = repair_event.get("issues")
    if (
        not isinstance(repair_issues, list)
        or f"waiting_for_unavailable:unregistered actor {note_old}" not in repair_issues
    ):
        return None

    expected_assign = f"Assigned {task_id} to {owner} with reviewer {reviewer}"
    for idx, entry in enumerate(task_entries):
        if idx in {blocker_idx, repair_idx}:
            continue
        entry_ts = _parse_utc_datetime(entry.get("ts"))
        if idx <= blocker_idx and (entry_ts is None or entry_ts <= blocker_created_at):
            continue
        if entry_ts is None or entry_ts < blocker_created_at:
            return None
        entry_agent = str(entry.get("agent") or "").strip()
        if is_human_gate_agent(entry_agent):
            return None
        entry_type = str(entry.get("type") or "").strip()
        if entry_type in _RECOVERY_ALLOWED_LOG_TYPES:
            continue
        if entry_type == "assign":
            assign_msg = str(entry.get("message") or "").strip()
            if entry_agent != target_management_actor or not (
                assign_msg == expected_assign or assign_msg.startswith(f"{expected_assign} ")
            ):
                return None
            continue
        if entry_type == "note":
            if entry_agent != target_management_actor:
                return None
            ev_id = entry.get("event_id")
            ev_ver = entry.get("event_version")
            if ev_id is not None or ev_ver is not None:
                matched_note = note_history_by_id.get(str(ev_id or ""))
                if (
                    matched_note is None
                    or matched_note.get("event_version") != ev_ver
                    or str(matched_note.get("agent") or "").strip() != target_management_actor
                ):
                    return None
            continue
        return None

    repair_artifacts = 0
    for handoff in handoffs:
        if handoff.get("task_id") != task_id:
            continue
        h_created_at = _parse_utc_datetime(handoff.get("created_at"))
        h_status = str(handoff.get("status") or "").strip().lower()
        h_from = handoff.get("from")
        h_to = handoff.get("to")
        if (
            str(handoff.get("message") or "").strip() == assignment_note
            and h_created_at is not None
            and blocker_created_at <= h_created_at <= repair_ts
            and not is_human_gate_agent(h_from)
            and not is_human_gate_agent(h_to)
        ):
            repair_artifacts += 1
            if repair_artifacts > 1:
                return None
            continue
        if h_status != "done":
            if is_human_gate_agent(h_from) or is_human_gate_agent(h_to):
                return None
            if _canonical_management_wait_actor(h_to) != target_management_actor:
                return None
            if h_created_at is None or h_created_at > repair_ts:
                return None
        else:
            if h_created_at is not None and h_created_at > blocker_created_at:
                return None
            if (
                h_created_at is not None
                and h_created_at == blocker_created_at
                and _canonical_management_wait_actor(h_to) != target_management_actor
            ):
                return None
            h_resolved_at = _parse_utc_datetime(handoff.get("resolved_at"))
            if (
                (is_human_gate_agent(h_from) or is_human_gate_agent(h_to))
                and h_resolved_at is not None
                and h_resolved_at > blocker_created_at
            ):
                return None

    return {
        "from_waiting_for": current_waiting,
        "to_waiting_for": target_management_actor,
        "blocker_created_at": str(open_blocker.get("created_at") or ""),
        "repaired_event_ts": str(repair_event.get("ts") or ""),
    }


def task_assignment_integrity_issues(
    config: dict[str, Any],
    state: dict[str, Any],
    task: dict[str, Any],
) -> list[str]:
    """Audit the invariants shared by Supervisor dispatch and Auto Worker review."""
    if str(task.get("status") or "").strip().lower() not in AGENT_OPEN_TASK_STATUSES:
        return []
    issues: list[str] = []
    if str(task.get("priority") or "").strip().upper() not in {"P0", "P1", "P2", "P3"}:
        issues.append("priority_missing_or_invalid")
    owner = str(task.get("owner") or "").strip()
    reviewer = str(task.get("reviewer") or "").strip()
    requires_dispatch = not (task_is_human_gate(task) or bool(task.get("non_dispatchable")))
    owner_reason = task_actor_assignment_block_reason(
        config,
        state,
        task,
        owner,
        require_dispatch_eligibility=requires_dispatch,
        role=ROLE_OWNER,
    )
    reviewer_reason = task_actor_assignment_block_reason(
        config,
        state,
        task,
        reviewer,
        require_dispatch_eligibility=requires_dispatch,
        role=ROLE_REVIEWER,
    )
    if owner_reason:
        issues.append(f"owner_unavailable:{owner_reason}")
    if reviewer_reason:
        issues.append(f"reviewer_unavailable:{reviewer_reason}")
    if (
        owner
        and reviewer
        and not is_human_gate_agent(owner)
        and not is_human_gate_agent(reviewer)
        and not review_is_independent(config, owner, reviewer)
    ):
        issues.append("owner_reviewer_same_account_pool")
    # Independence of the owner is not independence of the work. Once a range
    # is submitted, the reviewer must also be independent of every source
    # author and the genuine submitter; a record that cannot say who those are
    # is reported as such rather than repaired by guessing.
    if reviewer and not is_human_gate_agent(reviewer):
        source = task_review_source_identity(config, task)
        if source.error:
            issues.append(f"review_source_unresolved:{source.error}")
        elif review_source_block_reason(config, task, reviewer):
            issues.append("reviewer_shares_source_account_pool")
    if str(task.get("status") or "").strip().lower() == "review" and not review_submission_is_complete(config, task):
        issues.append("review_submission_missing_or_invalid")
    waiting_for = str(task.get("waiting_for") or "").strip()
    if (
        str(task.get("status") or "").strip().lower() == "blocked"
        and waiting_for
        and not is_human_gate_agent(waiting_for)
        and _canonical_management_wait_actor(waiting_for) is None
    ):
        # `waiting_for` is not a third role. It names whichever of the two
        # actors the board is currently waiting on, so it is audited as that
        # actor's role; a label matching neither is audited without one rather
        # than being assumed to be owner work.
        waiting_role = (
            ROLE_REVIEWER
            if reviewer and waiting_for == reviewer
            else (ROLE_OWNER if owner and waiting_for == owner else None)
        )
        waiting_reason = task_actor_assignment_block_reason(
            config, state, task, waiting_for, role=waiting_role
        )
        if waiting_reason:
            issues.append(f"waiting_for_unavailable:{waiting_reason}")
    elif str(task.get("status") or "").strip().lower() == "blocked" and not waiting_for:
        issues.append("waiting_for_missing")
    return issues


def reassert_approved_review_gate_if_due(
    config: dict[str, Any],
    task: dict[str, Any],
    *,
    status: dict[str, Any] | None = None,
    now_ts: float | None = None,
) -> bool:
    return status_transition.reassert_approved_review_gate_if_due(
        config, task, status=status, now_ts=now_ts
    )


def repair_open_task_metadata(config: dict[str, Any], status: dict[str, Any]) -> bool:
    return status_transition.repair_open_task_metadata(config, status)


def repair_unsubmitted_review_tasks(
    config: dict[str, Any],
    status: dict[str, Any],
    state: dict[str, Any] | None = None,
) -> bool:
    """Remove legacy false-review states before reviewer dispatch.

    Human data/approval gates return to blocked.  Executable tasks return to
    their owner so task_finalize can publish and atomically submit the PR.
    ``state`` is the dispatch pass's runtime state; without it no busy task
    can be told apart, so the merged merge_group publication return is skipped.
    """
    return status_transition.repair_unsubmitted_review_tasks(config, status, state)


def normalize_task_assignment_integrity(
    config: dict[str, Any],
    state: dict[str, Any],
    status: dict[str, Any],
    task: dict[str, Any],
) -> bool:
    """Reassign unavailable or non-independent automatic task actors."""
    paths = config.get("paths") or {}
    if not paths.get("status_file") or not paths.get("activity_log"):
        return False
    issues = task_assignment_integrity_issues(config, state, task)
    assignment_issues = {
        issue.split(":", 1)[0]
        for issue in issues
        if issue.startswith("owner_unavailable:")
        or issue.startswith("reviewer_unavailable:")
        or issue == "owner_reviewer_same_account_pool"
        or issue == "reviewer_shares_source_account_pool"
    }
    waiting_for_missing = "waiting_for_missing" in issues
    waiting_for_unavailable = any(issue.startswith("waiting_for_unavailable:") for issue in issues)
    if not assignment_issues and not waiting_for_unavailable and not waiting_for_missing:
        task_id = str(task.get("id") or "").strip()
        owner = str(task.get("owner") or "").strip()
        reviewer = str(task.get("reviewer") or "").strip()
        recovery = _recoverable_mismatched_management_waiting_for(config, status, task)
        if recovery is None:
            return False
        recovery_message = (
            f"Restored management waiting_for {recovery['from_waiting_for']} -> "
            f"{recovery['to_waiting_for']} from consistent open blocker and "
            "assignment-integrity repair evidence."
        )
        if not persist_task_reassignment(
            config,
            task_id=task_id,
            new_owner=owner,
            new_reviewer=reviewer,
            message=recovery_message,
            new_status=None,
            new_waiting_for=recovery["to_waiting_for"],
            handoff_to=None,
            handoff_from=None,
            resolve_open_blockers=False,
            status_snapshot=status,
        ):
            return False
        write_activity_log(
            config,
            {
                "type": "task_assignment_waiting_for_restored",
                "task_id": task_id,
                "message": recovery_message,
                "from_waiting_for": recovery["from_waiting_for"],
                "to_waiting_for": recovery["to_waiting_for"],
                "blocker_created_at": recovery["blocker_created_at"],
                "repaired_event_ts": recovery["repaired_event_ts"],
            },
        )
        report_item_on_disk()
        return True

    # An undecided note or reopen asks who continues as well as how. The pair on
    # the card is the one that was handed over; replacing it here would answer
    # part of that decision before it is made.
    if worker_failure_policy._undecided_task_event(
        config, task, status=status, include_unsettled_decision_event=True
    ) is not None:
        return False

    task_id = str(task.get("id") or "").strip()
    owner = str(task.get("owner") or "").strip()
    reviewer = str(task.get("reviewer") or "").strip()
    new_owner = owner
    new_reviewer = reviewer
    new_waiting_for: str | None = None
    changes: list[str] = []

    # Once work has been submitted, the owner field names the finalizer of the
    # head under review, not a slot the reconciler may re-fill. Replacing it
    # would relabel who submitted, and the reviewer search below would then
    # exclude the *new* owner's pool instead -- so the finalizer is pinned for
    # every reason, not only for policy ones: a disabled or out-of-quota
    # finalizer on a pinned head is a task that waits, not one that changes
    # hands. Independently of the pin, the reviewer search excludes every pool
    # of the submitted work: each source author, the submitter and the owner.
    source = task_review_source_identity(config, task)
    author_pool_exclusions = set(source.pools)
    author_is_pinned = source.pins_owner(owner)

    if (
        "owner_unavailable" in assignment_issues
        and not is_human_gate_agent(owner)
        and not author_is_pinned
    ):
        owner_candidates = get_agent_reassignment_candidates(config, owner, role="owner", task=task)
        replacement = first_viable_agent(
            config,
            owner_candidates,
            exclude={owner, reviewer},
            state=state,
            task=task,
            status=status,
            role="owner",
            assignment_only=True,
            exclude_pools={agent_account_pool_id(config, reviewer)} if reviewer and not is_human_gate_agent(reviewer) else set(),
        )
        if replacement:
            new_owner = replacement
            changes.append(f"owner {owner} -> {new_owner}")

    reviewer_needs_replacement = (
        "reviewer_unavailable" in assignment_issues
        or "owner_reviewer_same_account_pool" in assignment_issues
        or (
            new_owner
            and new_reviewer
            and not is_human_gate_agent(new_owner)
            and not is_human_gate_agent(new_reviewer)
            and not review_is_independent(config, new_owner, new_reviewer)
        )
    )
    reviewer_needs_replacement = reviewer_needs_replacement or (
        "reviewer_shares_source_account_pool" in assignment_issues
    )
    if reviewer_needs_replacement and not is_human_gate_agent(reviewer) and not source.error:
        reviewer_candidates = get_agent_reassignment_candidates(config, reviewer or owner, role="reviewer", task=task)
        replacement = first_viable_agent(
            config,
            reviewer_candidates,
            exclude={new_owner, reviewer} | set(source.agents),
            state=state,
            task=task,
            status=status,
            role="reviewer",
            assignment_only=True,
            # Every pool of the submitted work is excluded alongside the
            # current owner's. A finalizer that merged a base into another
            # account's commits is not their author, and an owner moved by an
            # earlier pass is not either; dropping any of those pools hands the
            # review back to an account that wrote part of the branch.
            exclude_pools={agent_account_pool_id(config, new_owner)} | author_pool_exclusions,
        )
        if replacement:
            new_reviewer = replacement
            changes.append(f"reviewer {reviewer} -> {new_reviewer}")

    if waiting_for_unavailable:
        waiting_for = str(task.get("waiting_for") or "").strip()
        task_status = str(task.get("status") or "").strip().lower()
        if waiting_for == owner and new_owner:
            replacement_waiting_for = new_owner
        elif waiting_for == reviewer and new_reviewer:
            replacement_waiting_for = new_reviewer
        elif task_status == "review" and new_reviewer:
            replacement_waiting_for = new_reviewer
        else:
            replacement_waiting_for = new_owner
        if (
            replacement_waiting_for
            and not task_actor_assignment_block_reason(config, state, task, replacement_waiting_for)
        ):
            new_waiting_for = replacement_waiting_for
            changes.append(f"waiting_for {waiting_for} -> {new_waiting_for}")
    elif waiting_for_missing:
        has_protected_wait = any(
            isinstance(item, dict)
            and item.get("task_id") == task_id
            and str(item.get("status") or "").strip().lower() != "resolved"
            and (
                is_human_gate_agent(item.get("waiting_for"))
                or _canonical_management_wait_actor(item.get("waiting_for")) is not None
            )
            for item in (status.get("blockers", []) or [])
        ) or any(
            isinstance(item, dict)
            and item.get("task_id") == task_id
            and str(item.get("status") or "").strip().lower() != "done"
            and (
                is_human_gate_agent(item.get("to"))
                or _canonical_management_wait_actor(item.get("to")) is not None
            )
            for item in (status.get("handoffs", []) or [])
        )
        replacement_waiting_for = new_owner if not has_protected_wait else None
        if (
            replacement_waiting_for
            and not task_actor_assignment_block_reason(config, state, task, replacement_waiting_for)
        ):
            new_waiting_for = replacement_waiting_for
            changes.append(f"waiting_for missing -> {new_waiting_for}")

    if not changes or new_owner == new_reviewer:
        return False
    if (
        not is_human_gate_agent(new_owner)
        and not is_human_gate_agent(new_reviewer)
        and not review_is_independent(config, new_owner, new_reviewer)
    ):
        return False
    if new_reviewer != reviewer and review_source_block_reason(config, task, new_reviewer):
        return False

    message = f"Auto-reconciled task assignment integrity: {', '.join(changes)}."
    handoff_target = (
        new_owner if new_owner != owner else (new_reviewer if new_reviewer != reviewer else None)
    )
    handoff_source = (
        owner if new_owner != owner else (reviewer if new_reviewer != reviewer else None)
    )
    if not persist_task_reassignment(
        config,
        task_id=task_id,
        new_owner=new_owner,
        new_reviewer=new_reviewer,
        message=message,
        new_waiting_for=new_waiting_for,
        handoff_to=handoff_target,
        handoff_from=handoff_source,
        status_snapshot=status,
    ):
        return False
    write_activity_log(
        config,
        {
            "type": "task_assignment_integrity_repaired",
            "task_id": task_id,
            "message": message,
            "issues": issues,
        },
    )
    report_item_on_disk()
    return True


def normalized_business_priority(value: Any, default: str = "P2") -> str:
    return status_transition.normalized_business_priority(value, default=default)


def _continuation_approval_nonce_reused(
    status: dict[str, Any],
    approval: dict[str, Any],
    *,
    tasks_path: str,
) -> bool:
    """Reject a duplicated nonce even when durable state was hand-edited."""
    nonce = str(approval.get("nonce") or "").strip()
    approval_id = str(approval.get("approval_id") or "").strip()
    if not nonce:
        return True
    registry = status.get("human_continuation_approval_nonce_registry")
    if isinstance(registry, dict):
        registry_entry = registry.get(nonce)
        if registry_entry is not None:
            if not isinstance(registry_entry, dict):
                return True
            if (
                str(registry_entry.get("task_id") or "").strip()
                != str(approval.get("task_id") or "").strip()
                or str(registry_entry.get("approval_id") or "").strip() != approval_id
            ):
                return True
    for candidate_task in status.get(tasks_path, []) or []:
        if not isinstance(candidate_task, dict):
            continue
        candidate_records: list[dict[str, Any]] = []
        current = candidate_task.get("human_continuation_approval")
        if isinstance(current, dict):
            candidate_records.append(current)
        history = candidate_task.get("human_continuation_approval_history")
        if isinstance(history, list):
            candidate_records.extend(item for item in history if isinstance(item, dict))
        for candidate in candidate_records:
            # The active record being checked is not a replay of itself.  Any
            # matching record elsewhere, including a matching approval id, is
            # treated as tampered/replayed state and fails closed.
            if candidate is approval:
                continue
            if str(candidate.get("nonce") or "").strip() == nonce:
                return True
            if approval_id and str(candidate.get("approval_id") or "").strip() == approval_id:
                return True
    return False


def _expire_continuation_approval(task: dict[str, Any], *, now: str) -> dict[str, Any]:
    return runtime_ai_status.retire_expired_continuation_approval(task, now=now)


def consume_human_continuation_approvals(
    config: dict[str, Any],
    state: dict[str, Any],
) -> bool:
    """Consume valid Human/Ops approvals before the normal owner dispatch pass.

    This is intentionally the sole Supervisor transition out of the
    review-churn Human/Ops block.  It never uses generic blocker prose to infer
    authorization and never resolves credentials, deployment, production, or
    other independent human gates.
    """
    status = load_status(config)
    schema = config.get("schema", {}) or {}
    tasks_path = schema.get("tasks_path", "tasks")
    tasks = status.get(tasks_path, []) or []
    if not isinstance(tasks, list):
        return False

    now_dt = datetime.now(UTC)
    now = now_dt.replace(microsecond=0).isoformat().replace("+00:00", "Z")
    audit_events: list[tuple[str, dict[str, Any]]] = []
    changed = False

    for task in tasks:
        if not isinstance(task, dict):
            continue
        approval = task.get("human_continuation_approval")
        if not isinstance(approval, dict):
            continue

        if runtime_ai_status.continuation_approval_is_expired(approval, now=now_dt):
            expired = _expire_continuation_approval(task, now=now)
            audit_events.append(("expired", expired))
            changed = True
            continue

        validation_error = runtime_ai_status.continuation_approval_validation_error(
            task,
            approval,
            now=now_dt,
            state=status,
        )
        nonce_reused = _continuation_approval_nonce_reused(
            status,
            approval,
            tasks_path=tasks_path,
        )
        if validation_error or nonce_reused:
            rejection_reason = (
                "continuation approval nonce has already been used"
                if nonce_reused
                else validation_error
            )
            if (
                validation_error
                and not nonce_reused
                and runtime_ai_status.continuation_approval_is_version_superseded(
                    task,
                    approval,
                    now=now_dt,
                )
            ):
                rejected = runtime_ai_status.retire_superseded_continuation_approval(
                    task,
                    now=now,
                    reason=rejection_reason,
                    rejected_by="Orchestrator",
                    superseded_by_task_event_version=task.get("task_event_version"),
                )
                audit_events.append(("rejected", rejected))
                changed = True
                continue
            # Do not mutate a malformed, unauthorized, or replayed record. The
            # task remains blocked, so a later cycle cannot turn bad state into
            # an execution capability.
            approval_id = str(approval.get("approval_id") or "").strip()
            task_id = str(task.get("id") or approval.get("task_id") or "").strip()
            dedup_key = f"{approval_id}:{task_id}:{rejection_reason}"
            reported = state.setdefault("human_continuation_approval_rejected", {})
            if isinstance(reported, dict) and dedup_key not in reported:
                reported[dedup_key] = now
                write_activity_log(
                    config,
                    {
                        "type": "human_continuation_approval_rejected",
                        "task_id": task_id,
                        "approval_id": approval_id,
                        "task_scope": approval.get("task_scope"),
                        "reason": rejection_reason,
                        "issued_by": approval.get("issued_by"),
                        "issued_at": approval.get("issued_at"),
                        "expires_at": approval.get("expires_at"),
                        "nonce": approval.get("nonce"),
                    },
                )
            continue

        task_id = str(task.get("id") or "").strip()
        # Read the wait before the checkpoints below mark it consumed.
        consumed_wait, _ = runtime_ai_status._resolve_active_review_churn_wait(
            task, state=status
        )
        consumed = dict(approval)
        consumed.update(
            {
                "status": "consumed",
                "consumed_at": now,
                "consumed_by": "Orchestrator",
                "consumption_reason": "review-churn continuation resumed through the owner dispatch path",
                "consumed_task_event_version": approval["task_event_version"],
            }
        )
        history = task.get("human_continuation_approval_history")
        history = list(history) if isinstance(history, list) else []
        history.append(consumed)
        task["human_continuation_approval_history"] = history
        task.pop("human_continuation_approval", None)

        try:
            reopen_count = substantive_review_reopen_count(task)
            reassigned_count = max(
                0,
                int(task.get("review_churn_reassigned_at_count", 0) or 0),
            )
        except (TypeError, ValueError):
            reopen_count = 0
            reassigned_count = 0
        # Resolve only the Human/Ops blocker this approval names.
        runtime_ai_status.resolve_continuation_covered_blockers(
            status,
            task,
            consumed,
            now=now,
        )
        remaining_open_blockers = [
            blocker
            for blocker in (status.get("blockers") or [])
            if isinstance(blocker, dict)
            and str(blocker.get("task_id") or "").strip() == task_id
            and str(blocker.get("status") or "").strip().lower() != "resolved"
        ]
        remaining_non_worker_handoffs = [
            handoff
            for handoff in (status.get("handoffs") or [])
            if isinstance(handoff, dict)
            and str(handoff.get("task_id") or "").strip() == task_id
            and str(handoff.get("status") or "").strip().lower()
            not in {"done", runtime_ai_status.HANDOFF_SUPERSEDED}
            and (
                is_human_gate_agent(str(handoff.get("to") or ""))
                or runtime_ai_status.canonical_agent_name(handoff.get("to"))
                in runtime_ai_status.NON_WORKER_ACTORS
            )
        ]
        has_static_gate = bool(
            runtime_ai_status.task_unresolved_human_or_independent_gate_reason(task)
        )
        # The existing review-churn policy uses this checkpoint to avoid
        # re-escalating the same reopen epoch on every ready-dispatch tick.
        # Advance only to the consumed wait's own round, never past undecided
        # reviewer reopens beyond it.
        consumed_epoch_count = 0
        if consumed_wait is not None:
            if consumed_wait.mode == "threshold":
                consumed_epoch_count = consumed_wait.escalated_count
            elif consumed_wait.mode == "no_alt":
                consumed_epoch_count = consumed_wait.no_alt_count
        if consumed_epoch_count > 0:
            task["review_churn_reassigned_at_count"] = max(reassigned_count, consumed_epoch_count)
        remaining_undecided_event = runtime_ai_status.task_newest_undecided_decision_event(
            task,
            state=status,
            include_legacy_reopen=str(task.get("status") or "").strip().lower()
            not in {"review", "review_approved"},
            include_unsettled_decision_event=False,
        )
        has_remaining_undecided = remaining_undecided_event is not None
        if not has_remaining_undecided and consumed_epoch_count == 0:
            task["review_churn_reassigned_at_count"] = max(reassigned_count, reopen_count)
        task["review_churn_continuation_consumed_at"] = now
        task["review_churn_continuation_consumed_by"] = consumed.get("issued_by")
        task.pop("helper_execution_lease", None)
        task["last_update"] = now
        existing_decision_event = task.get("review_churn_decision_event")
        if (
            remaining_open_blockers
            or remaining_non_worker_handoffs
            or has_static_gate
            or has_remaining_undecided
        ):
            task["status"] = "blocked"
            if remaining_open_blockers and str(remaining_open_blockers[-1].get("waiting_for") or "").strip():
                task["waiting_for"] = str(remaining_open_blockers[-1]["waiting_for"]).strip()
                if isinstance(existing_decision_event, dict) and existing_decision_event.get("wait_retained_for_undecided"):
                    existing_decision_event["wait_retained_for_undecided"] = False
            elif remaining_non_worker_handoffs and str(remaining_non_worker_handoffs[-1].get("to") or "").strip():
                task["waiting_for"] = str(remaining_non_worker_handoffs[-1]["to"]).strip()
                if isinstance(existing_decision_event, dict) and existing_decision_event.get("wait_retained_for_undecided"):
                    existing_decision_event["wait_retained_for_undecided"] = False
            elif has_static_gate:
                task["waiting_for"] = str(task.get("waiting_for") or "Human/Ops").strip() or "Human/Ops"
                if isinstance(existing_decision_event, dict) and existing_decision_event.get("wait_retained_for_undecided"):
                    existing_decision_event["wait_retained_for_undecided"] = False
            else:
                task["waiting_for"] = "Orchestrator"
                if remaining_undecided_event is not None:
                    task["review_churn_decision_event"] = (
                        runtime_ai_status.build_orchestrator_decision_event(
                            task,
                            remaining_undecided_event,
                            at=now,
                            task_id=task_id,
                            reopen_count=reopen_count,
                            wait_origin="continuation_consume",
                        )
                    )
            if remaining_open_blockers and str(remaining_open_blockers[-1].get("message") or "").strip():
                task["next"] = str(remaining_open_blockers[-1]["message"]).strip()
            elif (
                has_remaining_undecided
                and not remaining_open_blockers
                and not remaining_non_worker_handoffs
                and not has_static_gate
            ):
                task["next"] = (
                    "Human/Ops continuation approval consumed for its bound blocker; "
                    "remaining undecided event(s) still await Orchestrator decision."
                )
        else:
            task["status"] = "todo"
            task.pop("waiting_for", None)
            if isinstance(existing_decision_event, dict) and existing_decision_event.get("wait_retained_for_undecided"):
                existing_decision_event["wait_retained_for_undecided"] = False
            task["next"] = (
                "Human/Ops continuation approval consumed for review-churn recovery; "
                "owner returned to the normal dispatch path."
            )

        audit_events.append(("consumed", consumed))
        changed = True

    if not changed:
        return False
    if not commit_canonical_task_transition(config, status):
        return False

    for event_type, approval in audit_events:
        write_activity_log(
            config,
            {
                "type": f"human_continuation_approval_{event_type}",
                "task_id": approval.get("task_id"),
                "approval_id": approval.get("approval_id"),
                "task_scope": approval.get("task_scope"),
                "reason": (
                    approval.get("rejection_reason") or approval.get("reason")
                    if event_type == "rejected"
                    else approval.get("reason")
                ),
                "issued_by": approval.get("issued_by"),
                "issued_at": approval.get("issued_at"),
                "expires_at": approval.get("expires_at"),
                "nonce": approval.get("nonce"),
                **(
                    {
                        "task_event_version": approval["task_event_version"],
                    }
                    if "task_event_version" in approval
                    else {}
                ),
                **(
                    {
                        "consumed_at": approval.get("consumed_at"),
                        "consumed_by": approval.get("consumed_by"),
                        **(
                            {
                                "consumed_task_event_version": approval["consumed_task_event_version"],
                            }
                            if "consumed_task_event_version" in approval
                            else {}
                        ),
                    }
                    if event_type == "consumed"
                    else (
                        {
                            "rejected_at": approval.get("rejected_at"),
                            "rejected_by": approval.get("rejected_by"),
                            **(
                                {
                                    "superseded_by_task_event_version": approval[
                                        "superseded_by_task_event_version"
                                    ],
                                }
                                if "superseded_by_task_event_version" in approval
                                else {}
                            ),
                        }
                        if event_type == "rejected"
                        else {"expired_at": approval.get("expired_at")}
                    )
                ),
            },
        )
    return True


def blocked_task_auto_recovery_eligible(
    config: dict[str, Any],
    task: dict[str, Any],
    task_map: dict[str, dict[str, Any]] | None = None,
    *,
    status_snapshot: dict[str, Any] | None = None,
) -> bool:
    """Return True only when a blocked task is released strictly by completed dependencies.

    No blocker or task prose heuristic may authorize releasing a block. Only a
    versioned canonical board snapshot with nonempty, resolver-satisfied
    ``depends_on``, zero native event-bound or non-dependency blockers, zero
    active non-worker handoffs, and no static or human/external gate qualifies.
    """
    if not isinstance(status_snapshot, dict) or not status_snapshot.get(STATUS_WRITE_REVISION_FIELD):
        return False
    snapshot_tasks = task_index_from_status(config, status_snapshot)
    task_id = str(task.get("id") or "").strip()
    if not task_id or snapshot_tasks.get(task_id) != task:
        return False
    blockers = status_snapshot.get("blockers")
    if not isinstance(blockers, list):
        return False
    if str(task.get("status") or "").strip().lower() != "blocked":
        return False
    last_event = task.get("last_task_event")
    if (
        runtime_ai_status.task_unresolved_human_or_independent_gate_reason(task)
        or task.get("human_continuation_approval") is not None
        or task_is_human_gate(task)
        or task_is_sidecar(task)
        or bool(task.get("non_dispatchable"))
        or (
            isinstance(last_event, dict)
            and str(last_event.get("type") or "").strip().lower() == "blocker"
        )
        or bool(str(task.get("blocker") or "").strip())
        or bool(str(task.get("blocked_by") or "").strip())
    ):
        return False
    known_workers = {item.casefold() for item in known_agent_display_names(config)}
    waiting_for = str(task.get("waiting_for") or "").strip()
    if waiting_for:
        canonical_wait = runtime_ai_status.canonical_agent_name(waiting_for)
        if (
            is_human_gate_agent(waiting_for)
            or waiting_for in runtime_ai_status.NON_WORKER_ACTORS
            or canonical_wait in runtime_ai_status.NON_WORKER_ACTORS
            or waiting_for.casefold() not in known_workers
        ):
            return False
    for handoff in status_snapshot.get("handoffs") or []:
        if not isinstance(handoff, dict) or str(handoff.get("task_id") or "").strip() != task_id:
            continue
        if str(handoff.get("status") or "").strip().lower() in {
            "done",
            runtime_ai_status.HANDOFF_SUPERSEDED,
        }:
            continue
        target = str(handoff.get("to") or "").strip()
        if (
            is_human_gate_agent(target)
            or runtime_ai_status.canonical_agent_name(target) in runtime_ai_status.NON_WORKER_ACTORS
        ):
            return False
    declared_dependencies = [
        str(dep).strip() for dep in (task.get("depends_on") or []) if str(dep).strip()
    ]
    if not declared_dependencies:
        return False
    done_statuses = {
        str(value).lower()
        for value in ready_dispatch_settings(config).get("dependency_done_statuses", ["done"])
    }
    if not dependencies_satisfied(task, snapshot_tasks, done_statuses):
        return False
    for blocker in blockers:
        if not isinstance(blocker, dict):
            return False
        if str(blocker.get("task_id") or "").strip() != task_id:
            continue
        if str(blocker.get("status") or "").strip().lower() == "resolved":
            continue
        if not blocker_auto_recovery_authorized(
            config,
            blocker,
            dependencies_released=True,
            known_worker_names=known_workers,
        ):
            return False
    return True


def normalize_mainline_task_assignment(
    config: dict[str, Any],
    task: dict[str, Any],
    task_map: dict[str, dict[str, Any]] | None = None,
    *,
    status_snapshot: dict[str, Any] | None = None,
) -> bool:
    if task_is_sidecar(task):
        return False
    if status_snapshot is None:
        status_snapshot = load_status(config)
    # Selection and persistence must judge the same task revision. Never load
    # a newer board at commit time and submit a replacement chosen on this one.
    if not isinstance(status_snapshot, dict) or not any(
        record == task for record in status_snapshot.get("tasks", [])
        if isinstance(record, dict)
    ):
        return False
    settings = worker_reassignment_settings(config)
    task_id = str(task.get("id") or "").strip()
    if not task_id:
        return False
    task_status = str(task.get("status") or "").lower()
    eligible_statuses = {str(value).lower() for value in settings.get("eligible_statuses", [])}
    eligible_statuses.add("blocked")
    if task_status not in eligible_statuses:
        return False

    owner = str(task.get("owner") or "").strip()
    reviewer = str(task.get("reviewer") or "").strip()
    reopen_blocked = blocked_task_auto_recovery_eligible(
        config, task, task_map, status_snapshot=status_snapshot,
    )
    has_unresolved_decision = task_has_unresolved_decision_obligation(
        config,
        task,
        status=status_snapshot,
        allow_worker_dependency_blocker=(task_status == "blocked"),
    )
    if has_unresolved_decision:
        if not reopen_blocked:
            return False
        owner_allowed = True
        reviewer_allowed = True
    else:
        owner_allowed = (
            task_status not in {"todo", "in_progress", "review_approved", "blocked"}
            or agent_can_take_task(config, owner, task, role=ROLE_OWNER)
        )
        # A reviewer label is only executable while the task is in review.  Older
        # task records commonly keep a coordinator/placeholder reviewer on todo
        # work; that metadata must not trigger an unnecessary owner reassignment.
        reviewer_allowed = (
            task_status != "review"
            or agent_can_take_task(config, reviewer, task, role=ROLE_REVIEWER)
        )
    if owner_allowed and reviewer_allowed and not reopen_blocked:
        return False

    new_owner = owner
    new_reviewer = reviewer
    changed_fields: list[str] = []

    # A reopen returns the task to `in_progress` -- an eligible status here --
    # while `review_submission` and `approved_head` stay on the record. So this
    # path can also reach the finalizer of an already-submitted branch, and the
    # same rule applies: the finalizer is preserved, and every pool of the
    # submitted work stays out of the reviewer search.
    source = task_review_source_identity(config, task)
    author_pool_exclusions = set(source.pools)

    if owner and not owner_allowed:
        if is_human_gate_agent(owner) or source.pins_owner(owner):
            return False
        owner_candidates = get_agent_reassignment_candidates(config, owner, role="owner", task=task)
        replacement_owner = first_viable_agent(config, owner_candidates, exclude={owner, reviewer}, task=task, role="owner")
        if not replacement_owner or is_human_gate_agent(replacement_owner):
            return False
        new_owner = replacement_owner
        changed_fields.append(f"owner {owner} -> {new_owner}")

    if not reviewer or not reviewer_allowed or reviewer == new_owner:
        if (reviewer and is_human_gate_agent(reviewer)) or source.error:
            return False
        reviewer_candidates: list[str] = []
        if reviewer:
            reviewer_candidates.append(reviewer)
            reviewer_candidates.extend(get_agent_reassignment_candidates(config, reviewer, role="reviewer", task=task))
        if owner:
            reviewer_candidates.extend(get_agent_reassignment_candidates(config, owner, role="reviewer", task=task))
            reviewer_candidates.extend(get_agent_reassignment_candidates(config, owner, role="owner", task=task))
        replacement_reviewer = first_viable_agent(
            config,
            reviewer_candidates,
            exclude={new_owner} | set(source.agents),
            task=task,
            role="reviewer",
            exclude_pools={agent_account_pool_id(config, new_owner)} | author_pool_exclusions,
        )
        if not replacement_reviewer or is_human_gate_agent(replacement_reviewer):
            return False
        new_reviewer = replacement_reviewer
        if replacement_reviewer != reviewer:
            changed_fields.append(f"reviewer {reviewer or '(unset)'} -> {new_reviewer}")

    if new_owner == owner and new_reviewer == reviewer and not reopen_blocked:
        return False

    blocked_agents = [
        agent_name
        for agent_name, agent_role in ((owner, ROLE_OWNER), (reviewer, ROLE_REVIEWER))
        if agent_name and not agent_can_take_task(config, agent_name, task, role=agent_role)
    ]
    blocked_summary = ", ".join(dict.fromkeys(blocked_agents)) or "disallowed lane"
    if changed_fields:
        message = (
            f"Auto-reassigned {task_id} away from unavailable lane {blocked_summary}; "
            f"{', '.join(changed_fields)}."
        )
    else:
        message = f"Reopened stale blocked task {task_id} for automatic dispatch."
    if reopen_blocked:
        message = f"{message} No unresolved dependency or human/external gate remains."
    handoff_target = new_owner if new_owner != owner else (new_reviewer if new_reviewer != reviewer else None)
    handoff_source = owner if new_owner != owner else (reviewer if new_reviewer != reviewer else None)
    if not persist_task_reassignment(
        config,
        task_id=task_id,
        new_owner=new_owner,
        new_reviewer=new_reviewer,
        message=message,
        new_status="todo" if reopen_blocked else None,
        handoff_to=handoff_target,
        handoff_from=handoff_source,
        resolve_open_blockers=reopen_blocked,
        status_snapshot=status_snapshot,
    ):
        return False
    write_activity_log(
        config,
        {
            "type": "task_reassigned",
            "task_id": task_id,
            "message": message,
            "from_owner": owner,
            "to_owner": new_owner,
            "from_reviewer": reviewer,
            "to_reviewer": new_reviewer,
            "policy": "sidecar_only_agent_mainline_guard",
        },
    )
    console_log(
        f"policy reassignment: task={task_id} owner={owner}->{new_owner} reviewer={reviewer}->{new_reviewer}",
        quiet=SUPERVISOR_LOG_QUIET,
    )
    report_item_on_disk()
    return True


def redispatch_candidate_statuses(config: dict[str, Any]) -> set[str]:
    settings = ready_dispatch_settings(config)
    statuses = set(str(value).lower() for value in settings.get("review_statuses", []))
    statuses.update(str(value).lower() for value in settings.get("finalize_statuses", []))
    statuses.update(str(value).lower() for value in settings.get("owned_statuses", []))
    return statuses


def _task_resolver(task_lookup: TaskResolver | dict[str, dict[str, Any]]) -> TaskResolver:
    if isinstance(task_lookup, TaskResolver):
        return task_lookup
    return TaskResolver(task_lookup)


def dependency_graph_errors_for_task(
    task: dict[str, Any],
    task_lookup: TaskResolver | dict[str, dict[str, Any]],
) -> list[str]:
    """Return structural dependency errors for a task and its active closure."""
    if isinstance(task_lookup, dict):
        active_tasks = task_lookup
    elif hasattr(task_lookup, "active_task_map"):
        # Keep lightweight resolver doubles useful in focused tests and in
        # adapters that own archive lookup themselves.  The status-backed
        # TaskResolver exposes the active map needed for structural checks.
        active_tasks = task_lookup.active_task_map()
    else:
        return []
    return runtime_ai_status.dependency_graph_errors_for_task(task, active_tasks)


def dependencies_satisfied(task: dict[str, Any], task_lookup: TaskResolver | dict[str, dict[str, Any]], done_statuses: set[str]) -> bool:
    resolver = _task_resolver(task_lookup)
    for dep_id in task.get("depends_on", []) or []:
        dep_status = resolver.dependency_status(dep_id)
        if dep_status not in done_statuses or not resolver.dependency_satisfied(dep_id):
            return False
    # Lightweight resolver doubles may intentionally provide archive-backed
    # answers without exposing the active map.  Their semantic answer above is
    # authoritative; the full graph validator is used by the status-backed
    # TaskResolver where both board and archive can be inspected.
    if not hasattr(resolver, "active_task_map"):
        return True
    if dependency_graph_errors_for_task(task, resolver):
        return False
    return True


def _dispatcher_owner_execution_priority(
    config: dict[str, Any],
    task: dict[str, Any],
    task_map: dict[str, dict[str, Any]],
) -> int | None:
    """Ask the existing Dispatcher whether owner execution is dispatchable."""
    if not isinstance(task, dict):
        return None

    schema = config.get("schema", {}) or {}
    task_id_field = schema.get("task_id_field", "id")
    owner_field = schema.get("assignee_field", "owner")

    task_id = str(task.get(task_id_field) or "").strip()
    if not task_id:
        return None

    if bool(task.get("non_dispatchable")) or task_is_human_gate(task) or task_is_sidecar(task):
        return None

    owner = str(task.get(owner_field) or "").strip()
    if is_human_gate_agent(owner):
        return None

    if not owner or not agent_can_take_task(config, owner, task, role=ROLE_OWNER):
        return None

    settings_map = ready_dispatch_settings(config)
    dependency_done_statuses = normalized_status_set(
        settings_map.get("dependency_done_statuses"), ["done"]
    )
    priority = dispatch_engine.dispatch_priority_for_task(
        config,
        task,
        owner,
        task_map=task_map,
        dependencies_done_statuses=dependency_done_statuses,
    )
    return priority if priority in {2, 3} else None


def canonical_dispatchable_task_ids(
    config: dict[str, Any],
    tasks: list[dict[str, Any]],
) -> set[str]:
    """Return canonical owner-execution task IDs from Dispatcher truth.

    This is deliberately a projection of ``dispatch_priority_for_task`` rather
    than a second eligibility implementation. Priorities 2 and 3 are the
    Dispatcher's in-progress and ready owner actions; review/finalize and
    helper-only actions are not Capacity Chair canonical work.
    """
    schema = config.get("schema", {}) or {}
    task_id_field = schema.get("task_id_field", "id")
    task_map = {
        str(task.get(task_id_field) or "").strip(): task
        for task in tasks
        if isinstance(task, dict) and str(task.get(task_id_field) or "").strip()
    }
    return {
        task_id
        for task_id, task in task_map.items()
        if _dispatcher_owner_execution_priority(config, task, task_map) is not None
    }


def task_dependency_signature(task: dict[str, Any], task_lookup: TaskResolver | dict[str, dict[str, Any]]) -> str:
    resolver = _task_resolver(task_lookup)
    parts: list[str] = []
    for dep_id in task.get("depends_on", []) or []:
        dep_status = resolver.dependency_status(dep_id)
        parts.append(f"{dep_id}:{dep_status}")
    return "|".join(parts)


def active_worker_indexes(
    state: dict[str, Any],
    active_statuses: set[str],
    config: dict[str, Any] | None = None,
) -> tuple[set[str], set[tuple[str, str]]]:
    agents: set[str] = set()
    task_agents: set[tuple[str, str]] = set()
    for worker in state.get("workers", {}).values():
        if config is not None:
            occupies_capacity = worker_counts_as_active_capacity(config, worker, active_statuses)
        else:
            occupies_capacity = worker.get("status") in active_statuses and not (
                str(worker.get("status") or "").lower() == "stalled"
                and not pid_is_alive(worker.get("pid"))
            )
        if not occupies_capacity:
            continue
        agent_id = str(worker.get("agent_id") or "")
        task_id = str(worker.get("task_id") or "")
        if agent_id:
            agents.add(agent_id)
        if task_id and agent_id:
            task_agents.add((task_id, agent_id))
    return agents, task_agents


def worker_counts_as_active_capacity(
    config: dict[str, Any],
    worker: dict[str, Any],
    active_statuses: set[str] | None = None,
    *,
    now: datetime | None = None,
) -> bool:
    """Whether a worker should occupy dispatch capacity right now.

    `stalled` is intentionally part of the lifecycle-active taxonomy: the
    poller still has to observe it, recover it if output resumes, or settle its
    queue event. Capacity accounting is narrower. A dead stalled process is not
    doing work and must not keep a logical agent, task, slot, or quota group
    reserved until the next successful cleanup pass.
    """

    statuses = active_statuses if active_statuses is not None else active_worker_statuses(config)
    status = str(worker.get("status") or "").lower()
    if status not in statuses:
        return False
    if status != "stalled":
        return True
    if not pid_is_alive(worker.get("pid")):
        return False
    activity_times = [
        parse_iso_timestamp(str(value or ""))
        for value in (worker.get("last_event_at"), worker.get("last_process_activity_at"))
    ]
    activity_times = [value.astimezone(UTC) for value in activity_times if value is not None]
    if not activity_times:
        return True
    current_time = now or datetime.now(UTC)
    stall_after = float(config.get("supervisor", {}).get("stall_after_seconds", 300))
    return (current_time - max(activity_times)).total_seconds() < stall_after * 2


def orphaned_queue_event_grace_seconds(config: dict[str, Any]) -> int:
    value = ready_dispatch_settings(config).get("orphaned_queue_event_grace_seconds", 300)
    try:
        return max(30, int(value))
    except (TypeError, ValueError):
        return 300


def queue_event_age_seconds(event: dict[str, Any]) -> float | None:
    created_at = _parse_iso_utc(str(event.get("created_at") or ""))
    if created_at is None:
        return None
    return max(0.0, (datetime.now(UTC) - created_at.astimezone(UTC)).total_seconds())


# Notifications nothing rebuilds. The ready dispatcher re-derives a dropped execution
# dispatch from the board, but a dropped resume is simply never delivered.
OWNER_NOTIFICATION_QUEUE_REASONS = frozenset({"github_retry"})


def worker_dispatch_event(config: dict[str, Any], worker: dict[str, Any]) -> dict[str, Any]:
    """Rebuild the dispatch event envelope for a worker from its record and snapshot."""
    snapshot = worker.get("request_snapshot") if isinstance(worker.get("request_snapshot"), dict) else {}
    metadata = snapshot.get("metadata") if isinstance(snapshot.get("metadata"), dict) else {}
    raw_reason = worker.get("reason")
    snapshot_reason = snapshot.get("reason")
    worker_reason_str = str(raw_reason or "").strip()
    snapshot_reason_str = str(snapshot_reason or "").strip()
    if (
        raw_reason is not None
        and snapshot_reason is not None
        and worker_reason_str != snapshot_reason_str
        and (
            worker_reason_str in OWNER_NOTIFICATION_QUEUE_REASONS
            or snapshot_reason_str in OWNER_NOTIFICATION_QUEUE_REASONS
        )
    ):
        reason = ""
    else:
        reason = snapshot_reason_str if snapshot_reason is not None else worker_reason_str
    logical_id = worker_logical_dispatch_agent_id(config, worker)
    target = str(metadata.get("target_display_name") or display_name_for(config, logical_id))
    has_provider = "provider" in worker or "provider" in snapshot
    raw_provider = worker.get("provider")
    snapshot_provider = snapshot.get("provider")
    if (
        raw_provider is not None
        and snapshot_provider is not None
        and normalize_agent_id(str(raw_provider)) != normalize_agent_id(str(snapshot_provider))
    ):
        provider = "__conflicting_provider__"
    elif has_provider:
        provider = str((raw_provider if raw_provider is not None else snapshot_provider) or "")
    else:
        provider = ""
    return {
        "task_id": str(worker.get("task_id") or snapshot.get("task_id") or ""),
        "reason": reason,
        "target_agent": logical_id,
        "target_display_name": target,
        "provider": provider,
        "metadata": metadata,
    }


def owner_notification_block_reason(
    config: dict[str, Any],
    event: dict[str, Any],
    task_map: dict[str, dict[str, Any]],
) -> str | None:
    """Why this board no longer supports waking the owner this notification names.

    The caller supplies the board so the answer can be asked again at the final
    launch boundary. Delivery only wakes the owner: no status moves here, so every
    transition the owner then attempts still faces its own gate.
    """
    if str(event.get("reason") or "") not in OWNER_NOTIFICATION_QUEUE_REASONS:
        return "event is not an owner notification."
    task_id = str(event.get("task_id") or "")
    task = task_map.get(task_id)
    if not task:
        return "task is not on the board."
    settings = ready_dispatch_settings(config)
    task_status = str(task.get("status") or "").lower()
    owner_held_statuses = normalized_status_set(settings.get("owned_statuses"), ["in_progress", "todo"]) | {"blocked"}
    if task_status not in owner_held_statuses:
        return f"task status {task_status} is not held by its owner."
    if task_is_human_gate(task):
        return "task is behind a Human gate."
    owner = str(task.get(config.get("schema", {}).get("assignee_field", "owner")) or "")
    if task_status == "blocked":
        # Both review-churn Human/Ops producers stay open until the sole consumer,
        # consume_human_continuation_approvals, records its checkpoint and moves
        # the task to todo.  Retained history, consumed permits and past
        # owner-rotation checkpoints are not a gate; an unconsumed epoch or a
        # pending (not yet consumed) approval record is.
        #
        # Threshold escalation records review_churn_escalated_at_count, which the
        # consumer passes by advancing review_churn_reassigned_at_count.
        try:
            escalated_epoch = max(0, int(task.get("review_churn_escalated_at_count", 0) or 0))
            consumed_checkpoint = max(0, int(task.get("review_churn_reassigned_at_count", 0) or 0))
        except (TypeError, ValueError):
            return "task is behind a Human gate."
        if escalated_epoch > consumed_checkpoint or task.get("human_continuation_approval") is not None:
            return "task is behind a Human gate."
        # The no-viable-alternative fail-closed branch keeps the owner and records
        # it as review_churn_previous_owner at review_churn_last_reassigned_at (a
        # completed rotation always names a different previous owner).  The
        # consumer cannot advance a count past it, so the epoch is open until its
        # review_churn_continuation_consumed_at is not older than that block.
        previous_owner = str(task.get("review_churn_previous_owner") or "")
        if previous_owner and owner and normalize_agent_id(previous_owner) == normalize_agent_id(owner):
            raw_blocked_at = task.get("review_churn_last_reassigned_at")
            raw_consumed_at = task.get("review_churn_continuation_consumed_at")
            blocked_at = _parse_iso_utc(str(raw_blocked_at)) if raw_blocked_at else None
            consumed_at = _parse_iso_utc(str(raw_consumed_at)) if raw_consumed_at else None
            if (
                consumed_at is None
                or (raw_blocked_at and blocked_at is None)
                or (blocked_at is not None and consumed_at.astimezone(UTC) < blocked_at.astimezone(UTC))
            ):
                return "task is behind a Human gate."
    if task.get("non_dispatchable"):
        return "task is non_dispatchable."
    if task_closeout_is_frozen(config, task):
        return "task approval is frozen."
    if not owner or is_human_gate_agent(owner):
        return "task has no agent owner."
    agent = agent_config_for(config, owner)
    current_provider = str(agent.get("provider", owner))
    if (
        normalize_agent_id(str(event.get("target_agent") or "")) != agent["id"]
        or str(event.get("target_display_name") or display_name_for(config, agent["id"])) != owner
        or normalize_agent_id(str(event.get("provider") or "")) != normalize_agent_id(current_provider)
    ):
        return "notification no longer names the current owner."
    metadata = event.get("metadata") if isinstance(event.get("metadata"), dict) else {}
    dispatched = metadata.get("task") if isinstance(metadata.get("task"), dict) else {}
    schema = config.get("schema") or {}
    task_id_field = schema.get("task_id_field", "id")
    if (task_id_field in dispatched or "id" in dispatched) and str(
        dispatched.get(task_id_field) or dispatched.get("id") or ""
    ) != task_id:
        return "notification snapshot task id does not match."
    for field in (schema.get("assignee_field", "owner"), schema.get("reviewer_field", "reviewer")):
        if field in dispatched and normalize_agent_id(str(dispatched[field] or "")) != normalize_agent_id(
            str(task.get(field) or "")
        ):
            return f"task {field} changed since this run was dispatched."
    done_statuses = normalized_status_set(settings.get("dependency_done_statuses"), ["done"])
    if not dependencies_satisfied(task, task_map, done_statuses):
        return "dependency gate is not satisfied."
    policy_reason = role_provider_block_reason(config, owner, role=ROLE_OWNER, task=task)
    if policy_reason:
        return f"role/provider policy no longer permits this dispatch: {policy_reason}"
    if not agent_can_take_task(config, owner, task, role=ROLE_OWNER):
        return f"{owner} may no longer take this task."
    return None


def queue_event_is_undelivered_owner_notification(
    config: dict[str, Any],
    event: dict[str, Any],
    record: dict[str, Any],
) -> bool:
    """Whether a workerless event is a notification its current owner still has to get.

    The loader writes the same queued record for every envelope in the file, so the
    record only says nothing has started; the board decides whether the message
    still means anything.
    """
    if str(record.get("status") or "queued").lower() not in {"queued", "pending"}:
        return False
    task_map = task_index_from_status(config, load_status(config))
    return owner_notification_block_reason(config, event, task_map) is None


def queue_event_is_orphaned(
    config: dict[str, Any],
    event: dict[str, Any],
    record: dict[str, Any],
    related_workers: list[dict[str, Any]],
) -> bool:
    if related_workers:
        return False
    status = str(record.get("status") or "").lower()
    if status in {"completed", "failed"}:
        return False
    if model_rotation.has_dispatch_cooldown_wait(record):
        # A pre-launch wait intentionally has no worker. Keep it through the
        # reset tick so normal dispatch eligibility can decide its next step.
        return False
    age_seconds = queue_event_age_seconds(event)
    if age_seconds is None or age_seconds <= orphaned_queue_event_grace_seconds(config):
        return False
    # The grace measures how long a worker may be missing, not how long a
    # notification may wait for its first one.
    return not queue_event_is_undelivered_owner_notification(config, event, record)


def outstanding_delivery_indexes(config: dict[str, Any], state: dict[str, Any]) -> tuple[set[str], set[tuple[str, str]], set[str]]:
    agents: set[str] = set()
    task_agents: set[tuple[str, str]] = set()
    event_keys: set[str] = set()
    queue_records = state.get("queue", {}).get("events", {})
    for event in load_event_queue(config):
        event_id = event.get("event_id")
        if not event_id:
            continue
        record = queue_records.get(event_id, {})
        related_workers = [
            worker for worker in state.get("workers", {}).values() if worker.get("queue_event_id") == event_id
        ]
        if record.get("status") in {"completed", "failed"}:
            continue
        if queue_event_is_orphaned(config, event, record, related_workers):
            continue
        event_key = str(event.get("event_key") or "")
        if event_key:
            event_keys.add(event_key)
        agent_id = str(event.get("target_agent") or "")
        task_id = str(event.get("task_id") or "")
        if agent_id:
            agents.add(agent_id)
        if task_id and agent_id:
            task_agents.add((task_id, agent_id))
    return agents, task_agents, event_keys




def finalize_queue_event_record(config: dict[str, Any], state: dict[str, Any], worker: dict[str, Any], status: str, error: str | None = None) -> None:
    queue_event_id = worker.get("queue_event_id")
    if not queue_event_id or queue_event_moved_from_worker(state, worker):
        return
    active_statuses = active_worker_statuses(config)
    for item in queue_event_holders(state, queue_event_id):
        if item.get("run_id") != worker.get("run_id") and worker_counts_as_active_capacity(config, item, active_statuses):
            return
    record = queue_event_record(state, queue_event_id)
    record["status"] = status
    record["processed_at"] = utc_now()
    record["lease_released_at"] = record["processed_at"]
    if worker.get("run_id"):
        record["lease_owner"] = worker.get("run_id")
    if error:
        record["error"] = error


def retire_legacy_queue_retry(config, state, event, record, task):
    """Convert an old failed launch into a Supervisor receipt, never a fresh dispatch.

    Only a verified pre-launch model wait has no failed delivery. Existing run
    holders are handled by poll_workers, including pending approvals.
    """
    if record.get("status") != "retry_backoff" or model_rotation.has_dispatch_cooldown_wait(record):
        return False
    event_id = event["event_id"]
    if queue_event_holders(state, event_id):
        return False
    reason = "Legacy launch failed; awaiting Supervisor decision"
    record.update(status="failed", processed_at=utc_now(), error=reason)
    record.pop("next_retry_at", None)
    target = event.get("target_agent") or event.get("agent_id")
    # Preserve a newer receipt, including one with authorization awaiting use.
    if not task or not target or pending_dispatch_failure(
        state, dict(task, supervisor_retry=None), target, config=config
    ):
        return True
    # Recheck the original dispatch snapshot. Never borrow today's task as
    # evidence that a stale attempt belonged to the current owner or reviewer.
    attempt = {
        "task_id": event.get("task_id"), "queue_event_id": event_id, "agent_id": target,
        "provider": event.get("provider"), "reason": event.get("reason"),
        "request_snapshot": event,
    }
    if event.get("reason") == REASON_HELPER_CLAIM:
        original = ((event.get("metadata") or {}).get("task") or {}).get("helper_execution_lease")
        if not original or original != task.get("helper_execution_lease"):
            return True
    if worker_failure_policy._execution_authority_refusal(config, attempt):
        return True
    record_task_failure_streak(state, attempt, reason, failure_kind="capacity_retryable", config=config)
    return True


def prune_event_queue(config: dict[str, Any], state: dict[str, Any]) -> bool:
    events = load_event_queue(config)
    if not events:
        return False
    task_map = task_index_from_status(config, load_status(config))
    active_statuses = active_worker_statuses(config)
    queue_events = state.setdefault("queue", {}).setdefault("events", {})
    kept: list[dict[str, Any]] = []
    kept_ids: set[str] = set()
    changed = False

    for event in events:
        event_id = event.get("event_id")
        if not event_id:
            changed = True
            continue

        record = queue_events.get(event_id, {})
        # A run that lost the event still keeps it from being an orphan, but its
        # status no longer decides the event.
        related_workers = [worker for worker in state.get("workers", {}).values() if worker.get("queue_event_id") == event_id]
        holders = queue_event_holders(state, event_id)
        has_active_worker = any(worker.get("status") in active_statuses for worker in holders)
        if queue_event_is_orphaned(config, event, record, related_workers):
            age_seconds = queue_event_age_seconds(event)
            write_activity_log(
                config,
                {
                    "type": "queue_event_pruned",
                    "task_id": event.get("task_id"),
                    "target_agent": event.get("target_display_name") or event.get("target_agent"),
                    "queue_event_id": event_id,
                    "message": (
                        f"Pruned orphaned queue event after {age_seconds:.1f}s without a live worker or a current notification."
                        if age_seconds is not None
                        else "Pruned orphaned queue event without a live worker or a current notification."
                    ),
                },
            )
            changed = True
            continue
        skip_message = stale_dispatch_skip_message(config, event, task_map)

        if skip_message and not has_active_worker:
            completed = queue_event_record(state, event_id)
            completed["status"] = "completed"
            completed["processed_at"] = completed.get("processed_at") or utc_now()
            completed["skip_reason"] = "stale_dispatch_event"
            changed = True
            continue

        if retire_legacy_queue_retry(config, state, event, record, task_map.get(event.get("task_id"))):
            changed = True
            continue
        if not holders and record.get("status") in {"started", "manual_pending", "stalled"}:
            _reset_queue_record_for_redispatch(record, reason="queue record had no worker holding it")
            changed = True
            kept.append(event)
            kept_ids.add(event_id)
            continue

        if record.get("status") in {"completed", "failed"} and not has_active_worker:
            changed = True
            continue

        kept.append(event)
        kept_ids.add(event_id)

    if not changed:
        return False

    state.setdefault("queue", {}).setdefault("events", {})
    state["queue"]["events"] = {event_id: record for event_id, record in queue_events.items() if event_id in kept_ids}
    replace_event_queue(config, original_events=events, retained_events=kept)
    return True


class BoardTaskIndex(dict[str, dict[str, Any]]):
    """Tasks by id, with the handoffs that were pending in the same board read.

    A queued handoff has to be judged by the snapshot its task is judged by. An
    index built any other way has no pending handoffs, so it supports none.
    """

    pending_handoff_keys: frozenset[str] = frozenset()


def task_index_from_status(config: dict[str, Any], status: dict[str, Any]) -> dict[str, dict[str, Any]]:
    index = BoardTaskIndex(dispatch_ops.task_index_from_status(config, status))
    index.pending_handoff_keys = frozenset(handoff_key(item) for item in pending_handoffs(config, status))
    return index


def current_dispatch_event_key(config: dict[str, Any], event: dict[str, Any], task_map: dict[str, dict[str, Any]]) -> str | None:
    return dispatch_ops.current_dispatch_event_key(config, event, task_map)

def is_task_review_dispatch_eligible(
    config: dict[str, Any],
    task: dict[str, Any],
    target_agent: str,
    *,
    review_statuses: set[str] | None = None,
    finalize_statuses: set[str] | None = None,
) -> bool:
    return dispatch_ops.is_task_review_dispatch_eligible(
        config,
        task,
        target_agent,
        review_statuses=review_statuses,
        finalize_statuses=finalize_statuses,
    )


def dispatch_priority_for_task(
    config: dict[str, Any],
    task: dict[str, Any],
    agent_name: str,
    *,
    task_map: dict[str, dict[str, Any]] | None = None,
    dependencies_done_statuses: set[str] | None = None,
) -> int | None:
    return dispatch_ops.dispatch_priority_for_task(
        config,
        task,
        agent_name,
        task_map=task_map,
        dependencies_done_statuses=dependencies_done_statuses,
    )



def agent_dispatch_loads(config: dict[str, Any], state: dict[str, Any], active_statuses: set[str]) -> dict[str, list[int]]:
    return dispatch_ops.agent_dispatch_loads(config, state, active_statuses)


def is_sidecar_review_of_current_parent(
    candidate_task: dict[str, Any],
    current_task: dict[str, Any] | None,
    *,
    agent_name: str,
    review_statuses: set[str],
    owner_field: str,
    reviewer_field: str,
) -> bool:
    return dispatch_ops.is_sidecar_review_of_current_parent(
        candidate_task,
        current_task,
        agent_name=agent_name,
        review_statuses=review_statuses,
        owner_field=owner_field,
        reviewer_field=reviewer_field,
    )


def worker_logical_dispatch_agent_id(config: dict[str, Any], worker: dict[str, Any]) -> str:
    return dispatch_ops.worker_logical_dispatch_agent_id(config, worker)


def higher_priority_ready_task_exists(
    config: dict[str, Any],
    worker: dict[str, Any],
    task_map: dict[str, dict[str, Any]],
    state: dict[str, Any] | None = None,
) -> bool:
    return dispatch_ops.higher_priority_ready_task_exists(config, worker, task_map, state=state)


def is_operator_emergency(config: dict[str, Any], state: dict[str, Any] | None, worker: dict[str, Any]) -> bool:
    if bool(worker.get("operator_emergency")) or bool(worker.get("force_preempt")):
        return True
    if state and (bool(state.get("operator_emergency")) or bool(state.get("emergency_preempt"))):
        return True
    if bool(config.get("supervisor", {}).get("operator_emergency")):
        return True
    return False


def worker_worktree_is_clean(config: dict[str, Any], worker: dict[str, Any], task: dict[str, Any] | None) -> bool:
    workspace_path_str = str(worker.get("workspace_path") or "").strip()
    if not workspace_path_str:
        return True
    workspace_path = Path(workspace_path_str)
    if not workspace_path.exists() or not (workspace_path / ".git").exists():
        return True
    try:
        from worktree_cleanliness import inspect_worktree
        protected = worker_workspace._worker_recorded_protected_paths(worker, task)
        if worker_workspace._protected_commit_refusal(
            workspace_path, "HEAD", protected, worktree_path=workspace_path, check_index=True
        ):
            return False
        inspection = inspect_worktree(workspace_path, protected_paths=protected)
        return bool(inspection.handoff_clean)
    except Exception:
        return False


def worker_can_be_preempted(
    config: dict[str, Any],
    worker: dict[str, Any],
    task_map: dict[str, dict[str, Any]],
    state: dict[str, Any] | None = None,
    now: datetime | None = None,
) -> bool:
    """Determine whether a worker is at a safe boundary for priority preemption.

    General preemption is ONLY allowed at a clean terminal checkpoint (e.g. finalize
    tasks with immutable repo state or quiescent clean worktrees), or when the worker
    is stalled or during an explicit operator emergency. Healthy active owners with
    uncommitted progress or active implementation must not be SIGTERM'd to free a
    lane for review; review is deferred to the next tick.
    """
    if is_operator_emergency(config, state, worker):
        return True

    if now is None:
        now = datetime.now(UTC)

    alive = pid_is_alive(worker.get("pid"))
    worker_status = str(worker.get("status") or "").lower()

    if worker_status == "stalled" or not alive:
        return True

    heartbeat_stale = worker_heartbeat_is_stale(config, worker, now)
    has_fresh_activity = not heartbeat_stale
    if heartbeat_stale:
        activity_at = parse_iso_timestamp(str(worker.get("last_process_activity_at") or ""))
        if activity_at is not None and (now - activity_at.astimezone(UTC)).total_seconds() <= 300:
            has_fresh_activity = True

    if not has_fresh_activity:
        # Worker is stalled or unresponsive
        return True

    request_snapshot = worker.get("request_snapshot") or {}
    dispatch_reason = str(request_snapshot.get("reason") or worker.get("reason") or "").strip()
    task_id = str(worker.get("task_id") or "").strip()
    task = task_map.get(task_id) or {}
    task_status = str(task.get("status") or "").lower()

    # Finalize workers are read-only on repo (immutable approved head),
    # and review workers are read-only reviewers. Both are safe to preempt when clean.
    if (
        dispatch_reason in {REASON_REVIEW_READY, REASON_OWNED_FINALIZE}
        or task_status in {"review", "review_approved"}
    ):
        return worker_worktree_is_clean(config, worker, task)

    # Fail closed: healthy active execution workers (owned_ready, owned_in_progress,
    # helper_claim, todo, in_progress) or any other active workers are actively running
    # and cannot be preempted even if their worktrees are currently clean.
    return False


def worker_matches_current_assignment(
    config: dict[str, Any],
    worker: dict[str, Any],
    task_map: dict[str, dict[str, Any]],
) -> bool:
    event = worker_dispatch_event(config, worker)
    snapshot = worker.get("request_snapshot") if isinstance(worker.get("request_snapshot"), dict) else {}
    has_explicit_reason = "reason" in worker or "reason" in snapshot or "delivery_mode" in snapshot
    reason = event["reason"]
    if reason in OWNER_NOTIFICATION_QUEUE_REASONS:
        # The generic matcher rejects a blocked task, so a notification run is held
        # here instead; it keeps the registered slot/pool binding it was launched on.
        return (
            not worker_slot_left_logical_pool(config, worker)
            and owner_notification_block_reason(config, event, task_map) is None
            and launch_protection_refusal(config, task_map.get(event["task_id"]) or {}, event["metadata"]) is None
        )
    # A live review or handoff run is held by the role its task gives it, not by the
    # handoff: the run itself settles that as soon as it starts working.
    if has_explicit_reason and not (
        dispatch_reason_role(reason) is not None
        or is_role_notification(config, reason)
        or worker_is_discussion_planning(worker)
        or worker_is_coordination_dispatch(worker)
    ):
        return False
    return dispatch_ops.worker_matches_current_assignment(config, worker, task_map)


def role_notification_execution_event(
    config: dict[str, Any],
    event: dict[str, Any],
    task_map: dict[str, dict[str, Any]],
) -> dict[str, Any]:
    """Use the existing dispatch contract for a notification that starts role work.

    Both the launch gate and build_request use this envelope. Queue identity and
    the original handoff remain intact; execution gets the dispatcher's reason,
    immutable version and read-only instructions, not the generic wake message.
    """
    task = task_map.get(str(event.get("task_id") or "")) or {}
    settings = ready_dispatch_settings(config)
    status = str(task.get("status") or "").lower()
    if status in normalized_status_set(settings.get("review_statuses"), ["review"]):
        reason, observed_fields = REASON_REVIEW_READY, ("review_head", "source_base", "source_head", "pre_review_at")
    elif status in normalized_status_set(settings.get("finalize_statuses"), ["review_approved"]):
        reason, observed_fields = REASON_OWNED_FINALIZE, ("approved_head",)
    else:
        return event
    target = display_name_for(config, str(event.get("target_agent") or ""))
    dispatch = build_dispatch_event(task, target, reason, task_map)
    metadata = dict(event.get("metadata") or {})
    queued_task = metadata.get("task") or event.get("task") or {}
    # Never fill a missing observed version, range or pre-review from today's board.
    for field in observed_fields:
        dispatch["task"].pop(field, None)
        if field in queued_task:
            dispatch["task"][field] = queued_task[field]
    metadata.update(task=dispatch["task"], notification_reason=event.get("reason"))
    return {
        **event,
        "event_key": dispatch["key"],
        "reason": reason,
        "message": render_wakeup_message(config, dispatch, target),
        "target_files": dispatch["task"].get("artifacts") or [],
        "metadata": metadata,
    }


def stale_dispatch_skip_message(
    config: dict[str, Any],
    event: dict[str, Any],
    task_map: dict[str, dict[str, Any]],
) -> str | None:
    reason = str(event.get("reason") or "")
    if reason in OWNER_NOTIFICATION_QUEUE_REASONS:
        block_reason = owner_notification_block_reason(config, event, task_map)
        if block_reason:
            return f"Skipped stale queued wake event for {event.get('task_id') or 'unknown task'}: {block_reason}"
        return None
    metadata = event.get("metadata") or {}
    notification_reason = str(metadata.get("notification_reason") or reason)
    if is_role_notification(config, notification_reason):
        # Review/finalize requests retain their originating notification after
        # conversion. A retry must still answer for that exact pending handoff;
        # the same roles and SHA cannot lend H2's authority to an H1 snapshot.
        stale_reason = stale_role_notification_reason(
            config, {**event, "reason": notification_reason}, task_map,
            getattr(task_map, "pending_handoff_keys", frozenset()),
        )
        if stale_reason:
            return f"Skipped stale queued wake event for {event.get('task_id') or 'unknown task'}: {stale_reason}"
    if is_role_notification(config, reason):
        stale_reason = None
        task = task_map.get(str(event.get("task_id") or "")) or {}
        if not stale_reason:
            execution = role_notification_execution_event(config, event, task_map)
            if execution is not event:
                queued_task = (event.get("metadata") or {}).get("task") or {}
                schema = config.get("schema") or {}
                for field, snapshot_field in (
                    (schema.get("assignee_field", "owner"), "owner"),
                    (schema.get("reviewer_field", "reviewer"), "reviewer"),
                ):
                    if normalize_agent_id(str(queued_task.get(snapshot_field) or "")) != normalize_agent_id(
                        str(task.get(field) or "")
                    ):
                        stale_reason = f"task {field} changed since this notification was queued."
                        break
                if not stale_reason:
                    return stale_dispatch_skip_message(config, execution, task_map)
        # A pending handoff can outlive its addressee's role. `poll_workers` ends a
        # run by this same predicate, so starting one it rejects only wakes the
        # wrong agent.
        if not stale_reason and not dispatch_ops.worker_matches_current_assignment(
            config,
            {"task_id": event.get("task_id"), "logical_agent_id": event.get("target_agent")},
            task_map,
        ):
            stale_reason = "its addressee no longer holds the task in its current status."
        if not stale_reason:
            target_agent = str(
                event.get("target_display_name")
                or display_name_for(config, str(event.get("target_agent") or ""))
                or event.get("target_agent")
                or ""
            )
            schema = config.get("schema") or {}
            owner_field = schema.get("assignee_field", "owner")
            reviewer_field = schema.get("reviewer_field", "reviewer")
            norm_target = normalize_agent_id(target_agent)
            if norm_target == normalize_agent_id(str(task.get(owner_field) or "")):
                handoff_role: str | None = ROLE_OWNER
            elif norm_target == normalize_agent_id(str(task.get(reviewer_field) or "")):
                handoff_role = ROLE_REVIEWER
            else:
                claim = task.get("helper_execution_lease") or {}
                if (
                    helper_claim_is_live(claim)
                    and normalize_agent_id(str(claim.get("claimed_by") or "")) == norm_target
                ):
                    handoff_role = ROLE_HELPER
                else:
                    handoff_role = None
            if not agent_can_take_task(config, target_agent, task, role=handoff_role):
                stale_reason = f"{target_agent or 'Target agent'} may no longer take this task."
        if stale_reason:
            return f"Skipped stale queued wake event for {event.get('task_id') or 'unknown task'}: {stale_reason}"
        return None
    dispatched = metadata.get("task") or {}
    task = task_map.get(str(event.get("task_id") or "")) or {}
    if reason == REASON_REVIEW_READY:
        binding = _review_submission_binding(dispatched)
        if not all(binding) or binding != _review_submission_binding(task):
            return f"Skipped stale queued wake event for {event.get('task_id')}: missing or changed review source range."
        if "pre_review_at" not in dispatched or dispatched["pre_review_at"] != (
            runtime_ai_status.current_pre_review(task) or {}
        ).get("at"):
            return f"Skipped stale queued wake event for {event.get('task_id')}: its pre-review is missing or changed."
    head_field = {REASON_OWNED_FINALIZE: "approved_head"}.get(reason)
    if head_field and (head_field in dispatched or metadata.get("notification_reason")):
        current_head = (
            (task.get("review_submission") or {}).get("remote_sha")
            if reason == REASON_REVIEW_READY else task.get("approved_head")
        )
        if not dispatched.get(head_field) or dispatched[head_field] != current_head:
            return f"Skipped stale queued wake event for {event.get('task_id')}: missing or changed {head_field}."
    if reason == REASON_OWNED_FINALIZE and metadata.get("notification_reason"):
        target = display_name_for(config, str(event.get("target_agent") or ""))
        if dispatch_ops.dispatch_priority_for_task(config, task, target, task_map=task_map) != 1:
            return f"Skipped stale queued wake event for {event.get('task_id')}: finalization is not eligible before merge."
    skip_message = dispatch_ops.stale_dispatch_skip_message(config, event, task_map)
    if skip_message:
        return skip_message
    role = dispatch_reason_role(reason)
    if role is not None:
        task_id = str(event.get("task_id") or "")
        task = task_map.get(task_id)
        target_agent = str(event.get("target_display_name") or event.get("target_agent") or "")
        if not agent_can_take_task(config, target_agent, task, role=role):
            return (
                f"Skipped stale queued wake event for {task_id or 'unknown task'}: "
                f"{target_agent or 'Target agent'} may no longer take this task."
            )
    return None


def ready_dispatch_signature(task: dict[str, Any], reason: str, task_map: dict[str, dict[str, Any]]) -> str:
    return dispatch_ops.ready_dispatch_signature(task, reason, task_map)


def worktree_block_still_matches_dispatch(
    state: dict[str, Any],
    task: dict[str, Any],
    reason: str,
    task_map: dict[str, dict[str, Any]],
    *,
    retry_after_seconds: float | None = None,
) -> bool:
    if retry_after_seconds is None:
        return dispatch_ops.worktree_block_still_matches_dispatch(state, task, reason, task_map)
    return dispatch_ops.worktree_block_still_matches_dispatch(
        state,
        task,
        reason,
        task_map,
        retry_after_seconds=retry_after_seconds,
    )


def build_dispatch_event(task: dict[str, Any], target_agent: str, reason: str, task_map: dict[str, dict[str, Any]]) -> dict[str, Any]:
    return dispatch_ops.build_dispatch_event(task, target_agent, reason, task_map)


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
    requeued = status_transition.requeue_task_for_ci_repair(
        config,
        status,
        task,
        message=message,
        clear_approval=clear_approval,
        requeued_head=requeued_head,
        requeued_candidate=requeued_candidate,
        now_ts=now_ts,
        allow_conflicted_review=allow_conflicted_review,
        allow_failed_ci_review=allow_failed_ci_review,
    )
    if requeued:
        report_item_on_disk()
    return requeued


def queue_dispatch_event_safely(config: dict[str, Any], event: dict[str, Any]) -> bool:
    try:
        queued = bool(queue_delivery_event(config, event))
    except Exception as exc:
        message = f"Dispatch event failed closed: {type(exc).__name__}: {exc}"
        write_activity_log(
            config,
            {
                "type": "dispatch_event_rejected",
                "task_id": event.get("task_id"),
                "target_agent": event.get("target_agent"),
                "message": message,
            },
        )
        console_log(
            f"dispatch event rejected: task={event.get('task_id')} target={event.get('target_agent')} error={exc}",
            quiet=SUPERVISOR_LOG_QUIET,
        )
        return False
    if queued:
        report_item_on_disk()
    return queued


def dispatch_discussion_planning(
    config: dict[str, Any],
    state: dict[str, Any],
    planning_state: dict[str, Any] | None = None,
    provider_report: dict[str, Any] | None = None,
) -> bool:
    return dispatch_ops.dispatch_discussion_planning(config, state, planning_state=planning_state, provider_report=provider_report)


def dispatch_ready_tasks(
    config: dict[str, Any],
    state: dict[str, Any],
    provider_report: dict[str, Any] | None = None,
    agent_ids_override: list[str] | None = None,
    max_dispatches_override: int | None = None,
) -> bool:
    return dispatch_ops.dispatch_ready_tasks(
        config,
        state,
        provider_report=provider_report,
        agent_ids_override=agent_ids_override,
        max_dispatches_override=max_dispatches_override,
    )


HeartbeatPulse = str | tuple[str, str]


def _heartbeat_stamp(written_at: str | None, visible_at: str | None = None) -> HeartbeatPulse | None:
    if not written_at:
        return None
    if visible_at and visible_at != written_at:
        return (written_at, visible_at)
    return written_at


def _stamp_pair(entry: HeartbeatPulse | None) -> tuple[str | None, str | None]:
    if isinstance(entry, tuple):
        return entry[0], entry[1]
    return entry, entry


def _current_heartbeat_stamp(
    state: dict[str, Any], visible_at: str | None = None
) -> HeartbeatPulse | None:
    raw = (state.get("supervisor") or {}).get("last_heartbeat_at")
    written = raw if isinstance(raw, str) and raw and raw != "-" else None
    return _heartbeat_stamp(written, visible_at)


class _HeartbeatPublishReceipt(NamedTuple):
    written_at: str | None
    visible_at: str | None
    published: bool

    def pulse(self) -> HeartbeatPulse | None:
        if not self.published or not self.written_at:
            return None
        return _heartbeat_stamp(self.written_at, self.visible_at)


def peak_heartbeat_gap(stamps: Sequence[HeartbeatPulse | None]) -> float | None:
    gaps = (
        heartbeat_lag_seconds(_stamp_pair(prev)[0], _stamp_pair(nxt)[1])
        for prev, nxt in zip(stamps, stamps[1:], strict=False)
    )
    return max((gap for gap in gaps if gap is not None), default=None)


_PROCESS_LOOP_SEQ_BY_PID: dict[int, int] = {}


def _allocate_loop_seq(state: dict[str, Any]) -> int:
    current_pid = os.getpid()
    sup = state.get("supervisor") if isinstance(state.get("supervisor"), dict) else {}
    disk_seq = (
        normalize_loop_seq(sup.get("last_loop_seq", 0))
        if sup.get("pid") == current_pid
        else 0
    )
    next_seq = max(disk_seq, _PROCESS_LOOP_SEQ_BY_PID.get(current_pid, 0)) + 1
    _PROCESS_LOOP_SEQ_BY_PID[current_pid] = next_seq
    return next_seq


def _save_supervisor_heartbeat_state(
    config: dict[str, Any],
    state: dict[str, Any],
    loop_pulses: list[HeartbeatPulse] | None = None,
    *,
    takes_over: bool = False,
) -> _HeartbeatPublishReceipt:
    """Persist state through the native transaction and stamp last_heartbeat_at inside the lock."""
    receipt: dict[str, Any] = {}
    state[PUBLISH_HEARTBEAT_CLOCK_KEY] = {"clock": utc_now, "receipt": receipt}
    try:
        if takes_over:
            save_runtime_state(config, state, takes_over=True)
        else:
            save_runtime_state(config, state)
    finally:
        state.pop(PUBLISH_HEARTBEAT_CLOCK_KEY, None)
        if receipt.get("published") and loop_pulses is not None:
            pulse = _heartbeat_stamp(receipt.get("written_at"), receipt.get("visible_at"))
            if pulse is not None:
                loop_pulses.append(pulse)
    if receipt.get("published"):
        return _HeartbeatPublishReceipt(
            written_at=receipt.get("written_at"),
            visible_at=receipt.get("visible_at"),
            published=True,
        )
    published = (state.get("supervisor") or {}).get("last_heartbeat_at")
    return _HeartbeatPublishReceipt(
        written_at=published if isinstance(published, str) and published else None,
        visible_at=None,
        published=False,
    )


def report_item_on_disk() -> None:
    """Let the running loop, if there is one, publish that one item of a stage is finished and saved.

    Not for an item that was refused, failed or only looked at: that leaves nothing to show for it.
    """
    if (publish := LOOP_PROGRESS.get()) is not None:
        publish()


def checkpoint_dispatch_progress(
    config: dict[str, Any], state: dict[str, Any], loop_pulses: list[HeartbeatPulse]
) -> None:
    """Publish only completed, synchronous progress. Never flush in-flight worker changes.

    The loop does not depend on it: when the state cannot be read or written now, nothing counts
    as published and the next checkpoint tries again. The saves the loop needs still raise.
    """
    try:
        _publish_dispatch_progress(config, state, loop_pulses)
    except OSError as exc:
        # The log may be on the same full disk.
        with contextlib.suppress(OSError):
            console_log(
                f"WARNING heartbeat checkpoint not published: {type(exc).__name__}: {exc}",
                quiet=SUPERVISOR_LOG_QUIET,
            )


def _publish_dispatch_progress(
    config: dict[str, Any], state: dict[str, Any], loop_pulses: list[HeartbeatPulse]
) -> None:
    # A state that names no supervisor has no heartbeat to renew.
    owner = state.get("supervisor") or {}
    if (heartbeat_lag_seconds(owner.get("last_heartbeat_at"), utc_now()) or 0) < 60:
        return
    path = config_path(config, "state_file")
    with runtime_state_transaction_lock(path):
        snapshot = load_json(path, default={})
        persisted = snapshot.get("supervisor") or {}
        if (
            owner.get("pid") != os.getpid()
            or not is_supervisor_record_of(persisted, owner)
            or persisted.get("lifecycle") != "running"
            or owner.get("lifecycle") != "running"
            or not owner.get("last_loop_started_at")
            or persisted.get("last_loop_started_at") != owner["last_loop_started_at"]
            or normalize_loop_seq(persisted.get("last_loop_seq", 0))
            != normalize_loop_seq(owner.get("last_loop_seq", 0))
            or persisted.get("last_heartbeat_at") != owner.get("last_heartbeat_at")
        ):
            return
        published_at = utc_now()
        if (heartbeat_lag_seconds(persisted.get("last_heartbeat_at"), published_at) or 0) < 60:
            return
        persisted["last_heartbeat_at"] = published_at
        write_runtime_state(path, snapshot)
        visible_at = utc_now()
        published_dt = parse_runtime_timestamp(published_at)
        visible_dt = parse_runtime_timestamp(visible_at)
        if published_dt is not None and (visible_dt is None or published_dt > visible_dt):
            visible_at = published_at
        owner["last_heartbeat_at"] = published_at
        pulse = _heartbeat_stamp(published_at, visible_at)
        if pulse is not None:
            loop_pulses.append(pulse)


def run_once(
    config: dict[str, Any],
    *,
    watch: bool,
    replay: bool = False,
    quiet: bool = False,
    verbose: bool = False,
    once: bool = False,
    poll_interval: float | None = None,
) -> bool:
    write_supervisor_pid(config)
    loop_started_at = utc_now()
    state = load_runtime_state(config)
    loop_seq = _allocate_loop_seq(state)
    loop_pulses: list[HeartbeatPulse] = []
    loop_failed = False
    previous_heartbeat = state.get("supervisor", {}).get("last_heartbeat_at")
    warn_after_seconds = resolve_heartbeat_warn_after_seconds(
        config, poll_interval=poll_interval
    )
    planning_state = load_discussion_planning_state()
    changed = False
    # Scoped to this invocation only.  It deliberately is not runtime state.
    worker_base_cache: dict = {}
    progress_token = LOOP_PROGRESS.set(lambda: checkpoint_dispatch_progress(config, state, loop_pulses))
    try:
        stamp_supervisor_runtime_state(
            config,
            state,
            planning_state=planning_state,
            heartbeat_at=loop_started_at,
            lifecycle="running",
            loop_started_at=loop_started_at,
            loop_seq=loop_seq,
        )
        start_publish = _save_supervisor_heartbeat_state(config, state, loop_pulses)
        start_heartbeat_at = start_publish.written_at
        try:
            stage_started = time.monotonic()
            # Settle previous process state once. Normal ticks belong to poll_workers.
            global _BOOT_RECONCILED
            if not _BOOT_RECONCILED:
                changed = reconcile_runtime_on_boot(config, state) or changed
                _BOOT_RECONCILED = True
                if changed:
                    save_runtime_state(config, state)
                checkpoint_dispatch_progress(config, state, loop_pulses)
            continue_or_skip_empty(THIS_DIR.parent)
            changed = expire_provider_dispatch_pauses(config, state) or changed
            pruned = prune_stale_approvals(config)
            if pruned:
                changed = True
            provider_report = load_provider_report(config)
            finish_loop_stage_timing(state, "boot_and_provider", stage_started)
            checkpoint_dispatch_progress(config, state, loop_pulses)
            boot_and_provider_ms = state.get("supervisor", {}).get("last_stage_timings_ms", {}).get("boot_and_provider")

            stage_started = time.monotonic()
            # The canonical task store is the scheduler's source of truth.  The
            # legacy watcher only maintained a second task snapshot when runtime
            # delivery events were disabled, which made every loop write stale
            # state without producing work.  Do not scan unless it can enqueue an
            # event that the queue will actually consume.
            if watch and enqueue_runtime_events_enabled(config):
                changed = run_scan(config, state, replay=replay) or changed
                state = load_runtime_state(config)
                if boot_and_provider_ms is not None:
                    state.setdefault("supervisor", {}).setdefault("last_stage_timings_ms", {})["boot_and_provider"] = boot_and_provider_ms
                stamp_supervisor_runtime_state(
                    config,
                    state,
                    planning_state=planning_state,
                    heartbeat_at=state.get("supervisor", {}).get("last_heartbeat_at")
                    or start_heartbeat_at
                    or loop_started_at,
                    lifecycle="running",
                    loop_started_at=loop_started_at,
                    loop_seq=loop_seq,
                )
                checkpoint_dispatch_progress(config, state, loop_pulses)
            changed = sync_coordination_files(config, state) or changed
            checkpoint_dispatch_progress(config, state, loop_pulses)
            changed = poll_workers(config, state, provider_report=provider_report) or changed
            checkpoint_dispatch_progress(config, state, loop_pulses)
            changed = reconcile_queue_records(config, state) or changed
            changed = prune_event_queue(config, state) or changed
            finish_loop_stage_timing(state, "scan_coordination_and_poll", stage_started)
            checkpoint_dispatch_progress(config, state, loop_pulses)

            stage_started = time.monotonic()
            planning_state = load_discussion_planning_state()
            changed = auto_materialize_discussion_planning(config, planning_state) or changed
            checkpoint_dispatch_progress(config, state, loop_pulses)
            planning_state = load_discussion_planning_state()
            dispatch_suppressed_by_watchdog = watchdog_safe_mode_active(state)
            if dispatch_suppressed_by_watchdog:
                changed = record_watchdog_safe_mode_observed(config, state, loop_started_at) or changed
            elif discussion_planning_is_active(planning_state):
                changed = dispatch_discussion_planning(config, state, planning_state, provider_report=provider_report) or changed
                checkpoint_dispatch_progress(config, state, loop_pulses)
            else:
                changed = reconcile_capacity_controller(config, state, provider_report=provider_report) or changed
                checkpoint_dispatch_progress(config, state, loop_pulses)
                # The Capacity Chair may create only bounded diagnostic sidecars;
                # canonical product work remains owned by the task board.
                if check_control_plane(config, state):
                    console_log(
                        "control plane is dirty and control_plane_guard.mode is `block`; "
                        "skipping dispatch this tick",
                        quiet=SUPERVISOR_LOG_QUIET,
                    )
                else:
                    # Consume the approval immediately before the existing ready
                    # dispatcher. The dispatcher then re-reads canonical status and
                    # remains the only path that decides whether execution starts.
                    changed = consume_human_continuation_approvals(config, state) or changed
                    checkpoint_dispatch_progress(config, state, loop_pulses)
                    # This is intentionally the only release-lease scheduler: the
                    # bridge remains disabled until its public configuration is
                    # explicitly enabled, and it can dispatch only the existing
                    # Runtime Release after signed GCS-CAS issuance and a
                    # secret-free canonical receipt have both committed.
                    changed = release_lease_integration.process_release_lease_issuance(
                        config, commit_status=commit_canonical_task_transition
                    ) or changed
                    checkpoint_dispatch_progress(config, state, loop_pulses)
                    changed = dispatch_ready_tasks(config, state, provider_report=provider_report) or changed
                    checkpoint_dispatch_progress(config, state, loop_pulses)
            if not dispatch_suppressed_by_watchdog:
                # An in-memory cycle cache fixes every repository base to exactly
                # one freshly fetched remote SHA without creating runtime state or
                # touching a developer's local branch.
                changed = process_queue(config, state, provider_report, base_cache=worker_base_cache) or changed
            finish_loop_stage_timing(state, "dispatch_and_queue", stage_started)
            checkpoint_dispatch_progress(config, state, loop_pulses)

            stage_started = time.monotonic()
            changed = sync_github_bus(config, state) or changed
            finish_loop_stage_timing(state, "github_bus", stage_started)
            checkpoint_dispatch_progress(config, state, loop_pulses)
            # After the bus sync, so PR state is as fresh as this cycle can make it.
            stage_started = time.monotonic()
            changed = check_branch_drift(config, state) or changed
            finish_loop_stage_timing(state, "branch_drift", stage_started)
            checkpoint_dispatch_progress(config, state, loop_pulses)

            stage_started = time.monotonic()
            trim_worker_history(state, int(config.get("supervisor", {}).get("max_worker_history", 200)))
            trim_seen_events(state, int(config.get("watcher", {}).get("max_seen_events", 2000)))
            changed = prune_orphan_worktrees(config, state, base_cache=worker_base_cache) or changed
            checkpoint_dispatch_progress(config, state, loop_pulses)
            changed = maintain_worker_scratch(config, state) or changed
            checkpoint_dispatch_progress(config, state, loop_pulses)
            changed = maybe_auto_commit_archive(config, state, base_cache=worker_base_cache) or changed
            finish_loop_stage_timing(state, "retention_and_maintenance", stage_started)
            checkpoint_dispatch_progress(config, state, loop_pulses)

            loop_finished_at = utc_now()
            stamp_supervisor_runtime_state(
                config,
                state,
                planning_state=planning_state,
                heartbeat_at=loop_finished_at,
                lifecycle="running",
                loop_finished_at=loop_finished_at,
                loop_error=None,
                loop_seq=loop_seq,
            )
            _save_supervisor_heartbeat_state(config, state, loop_pulses)
            refresh_dashboard_runtime_artifacts(config)
            log_runtime_summary(
                state,
                safe_load_approval_state(config),
                changed=changed,
                quiet=quiet,
                verbose=verbose,
                previous_heartbeat=previous_heartbeat,
                loop_pulses=tuple(loop_pulses),
                warn_after_seconds=warn_after_seconds,
                once=once,
                include_current_heartbeat=False,
                emit_warning=False,
            )
            return changed
        except Exception as exc:
            try:
                loop_finished_at = utc_now()
                stamp_supervisor_runtime_state(
                    config,
                    state,
                    planning_state=planning_state,
                    heartbeat_at=loop_finished_at,
                    lifecycle="degraded",
                    loop_finished_at=loop_finished_at,
                    loop_error=f"{type(exc).__name__}: {exc}",
                    loop_seq=loop_seq,
                )
                _save_supervisor_heartbeat_state(config, state, loop_pulses)
                refresh_dashboard_runtime_artifacts(config)
            except Exception as degraded_exc:
                # The loop's own error is what is raised; a log that cannot be
                # written (the same full disk) must not take its place.
                with contextlib.suppress(Exception):
                    console_log(
                        f"degraded state persistence failed: {type(degraded_exc).__name__}: {degraded_exc}",
                        quiet=quiet,
                    )
            raise
    except BaseException:
        loop_failed = True
        raise
    finally:
        LOOP_PROGRESS.reset(progress_token)
        try:
            emit_heartbeat_lag_warning(
                peak_heartbeat_gap([previous_heartbeat, *loop_pulses]),
                warn_after_seconds=warn_after_seconds,
                quiet=quiet,
            )
        except Exception:
            # Tried all the same. Only a loop that succeeded has nothing else to raise.
            if not loop_failed:
                raise


def run_supervisor_cycle(
    config: dict[str, Any],
    *,
    watch: bool,
    replay: bool = False,
    quiet: bool = False,
    verbose: bool = False,
    poll_interval: float | None = None,
) -> bool:
    try:
        return run_once(
            config,
            watch=watch,
            replay=replay,
            quiet=quiet,
            verbose=verbose,
            once=False,
            poll_interval=poll_interval,
        )
    except Exception as exc:
        console_log(
            f"supervisor cycle failed: {type(exc).__name__}: {exc}; continuing after next poll",
            quiet=quiet,
        )
        return False


def install_termination_logging(config: dict[str, Any]) -> None:
    """Make the supervisor announce its own death.

    Without this the process has no way to record being terminated. `atexit` does
    NOT run on SIGTERM -- Python's default disposition kills the process outright --
    and never on SIGKILL, so a signalled supervisor simply stops mid-loop and the
    log's last line is an ordinary tick. Four terminations inside one hour were
    diagnosable only by elimination (not OOM, no traceback, no clean-exit message,
    no `supervisor_replaced` event) because nothing recorded what ended them.

    Raising SystemExit unwinds the main thread normally, which also lets the
    registered atexit hook clear `supervisor.pid` instead of leaving a stale one
    for the watchdog to read as a live supervisor.

    SIGKILL cannot be caught; that case stays silent by construction.
    """

    def _handle(signum: int, _frame: Any) -> None:
        try:
            name = signal.Signals(signum).name
        except ValueError:  # pragma: no cover - platform-specific signal numbers
            name = str(signum)
        message = f"Supervisor received {name}; shutting down."
        # Both sinks are best-effort: a handler that raises on its way out would
        # replace the diagnostic it exists to record.
        try:
            console_log(f"{message} pid={os.getpid()}", quiet=SUPERVISOR_LOG_QUIET)
        except Exception:
            pass
        try:
            write_activity_log(
                config,
                {
                    "type": "supervisor_terminated",
                    "message": message,
                    "signal": name,
                    "pid": os.getpid(),
                },
            )
        except Exception:
            pass
        raise SystemExit(128 + signum)

    for signum in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
        try:
            signal.signal(signum, _handle)
        except (OSError, ValueError):  # pragma: no cover - not installable everywhere
            continue


def main() -> int:
    global SUPERVISOR_LOG_QUIET
    args = parse_args()
    SUPERVISOR_LOG_QUIET = args.quiet
    selected_config = str(
        args.config
        or os.environ.get(CONFIG_PATH_ENV_VAR)
        or os.environ.get("PANTHEON_CONFIG_PATH")
        or ".orchestrator/config.json"
    )
    selected_config_path = resolve_path(selected_config)
    if selected_config_path is None:
        raise RuntimeError(f"Unable to resolve orchestrator config path: {args.config}")
    os.environ[CONFIG_PATH_ENV_VAR] = str(selected_config_path)
    status_root = authoritative_status_root()
    if status_root is not None:
        config = load_config_for_status_root(status_root)
    else:
        config_repo_root = (
            selected_config_path.parent.parent
            if selected_config_path.parent.name == ".orchestrator"
            else selected_config_path.parent
        )
        config = anchor_config_paths(load_config(selected_config_path), config_repo_root)
        os.environ[STATUS_ROOT_ENV_VAR] = str(config_repo_root)
    if args.clear_provider_pause:
        state = load_runtime_state(config)
        changed = clear_provider_dispatch_pause(config, state, args.clear_provider_pause)
        if changed:
            save_runtime_state(config, state)
            console_log(f"cleared provider dispatch pause: {args.clear_provider_pause}", quiet=args.quiet)
        else:
            console_log(f"no provider dispatch pause found for: {args.clear_provider_pause}", quiet=args.quiet)
        return 0
    if not acquire_singleton_lock(config):
        console_log(
            "another supervisor already holds the singleton lock; exiting without "
            "touching shared state",
            quiet=args.quiet,
        )
        return 0
    # Judged under the lock, as the last step before anything shared is touched:
    # however late this process got here, it serves only the selection it was
    # started for. From then on the rollout that started it watches the link.
    refusal = runtime_selection_refusal()
    if refusal:
        console_log(f"supervisor refused: {refusal}", quiet=args.quiet)
        return os.EX_TEMPFAIL
    os.environ.pop(RUNTIME_SELECTION_ENV_VAR, None)  # not for the workers
    terminate_other_supervisors(config)
    atexit.register(clear_supervisor_pid, config)
    install_termination_logging(config)
    write_supervisor_pid(config)
    bootstrap_supervisor_runtime_state(config, lifecycle="starting")
    poll_interval, poll_source = resolve_poll_interval(
        config,
        cli_value=args.poll_interval,
        allow_fast_poll=args.allow_fast_poll,
    )
    console_log(
        f"starting supervisor pid={os.getpid()} poll_interval={poll_interval:.1f}s "
        f"source={poll_source} config={args.config}",
        quiet=args.quiet,
    )
    if args.once:
        run_once(
            config,
            watch=not args.no_watch,
            replay=args.replay,
            quiet=args.quiet,
            verbose=args.verbose,
            once=True,
            poll_interval=poll_interval,
        )
        return 0
    run_supervisor_cycle(
        config,
        watch=not args.no_watch,
        replay=args.replay,
        quiet=args.quiet,
        verbose=args.verbose,
        poll_interval=poll_interval,
    )
    while True:
        sleep_until_work_or_interval(config, poll_interval)
        run_supervisor_cycle(
            config,
            watch=not args.no_watch,
            replay=False,
            quiet=args.quiet,
            verbose=args.verbose,
            poll_interval=poll_interval,
        )


if __name__ == "__main__":
    raise SystemExit(main())
