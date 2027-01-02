#!/usr/bin/env python3
from __future__ import annotations

import fcntl
import hashlib
import json
import os
import re
import sys
import tempfile
import time
from collections.abc import Callable
from contextlib import contextmanager, suppress
from contextvars import ContextVar
from copy import deepcopy
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from common import (
    append_jsonl,
    approval_tool_input_preview,
    approval_tool_input_signature,
    config_path,
    load_json,
    load_status,
    new_runtime_id,
    normalize_agent_id,
    parse_iso_timestamp,
    summarize_failure_reason,
    utc_now,
    write_json,
)
from dispatch_policy import REASON_OWNED_IN_PROGRESS, REASON_OWNED_READY, ready_dispatch_settings
from worktree_cleanliness import call_before


def default_state() -> dict[str, Any]:
    return {
        "version": 2,
        "initialized_at": None,
        "last_scan_at": None,
        "tasks": {},
        "recent_terminal_tasks": [],
        "pending_handoff_keys": [],
        "seen_event_keys": {},
        # The round-robin ready-dispatch cursor is durable scheduling state. If
        # it is dropped between loops, agents near the front of the sequence
        # can consume the per-tick budget forever and starve later reviewers.
        "ready_dispatcher": {
            "dispatch_cursor": 0,
            "dispatch_cursor_revision": 0,
            "dispatch_cursor_updated_at": None,
        },
        "task_reality": {
            "pr_cursor": None,
            "pr_cursor_revision": 0,
            "pr_cursor_updated_at": None,
        },
        "queue": {
            "events": {},
        },
        "workers": {},
        "worker_worktrees": {
            "leases": {},
            # A rejected owner handoff is durable recovery state: it permits
            # only the same owner to resume the exact dirty checkout and
            # close it out before a reviewer may see the task.
            "handoff_blocks": {},
        },
        # Consecutive worktree-lease block counts per task. This has to be
        # durable: the escalation it feeds only fires after several *consecutive*
        # supervisor ticks, so a counter that resets on every save can never
        # reach its threshold and the alarm never fires at all.
        "worker_worktree_lease_blocks": {},
        "approvals": {
            "last_reconciled_at": None,
        },
        "account_pool_runtime": {},
        "provider_guardrails": {
            "dispatch_pauses": {},
            "cleared_pauses": {},
            "task_failure_streaks": {},
        },
        "worker_runtime_metrics": {
            "version": 1,
            "updated_at": None,
            "totals": {},
            "last_measurements": {},
        },
        "watchdog": {
            "safe_mode_until": None,
            "safe_mode_reason": None,
            "safe_mode_started_at": None,
            "safe_mode_start_id": None,
            "last_decision": None,
            "last_safe_mode_observed_until": None,
        },
        "coordination": {
            "last_scan_at": None,
            "files": {},
            "features": {},
        },
        "supervisor": {
            "pid": None,
            "started_at": None,
            "last_heartbeat_at": None,
            "lifecycle": "idle",
            "last_successful_loop_at": None,
            "last_loop_started_at": None,
            "last_loop_seq": 0,
            "last_finished_loop_seq": None,
            "last_loop_finished_at": None,
            "last_loop_duration_ms": None,
            "last_loop_error": None,
            "last_stage_timings_ms": {},
            "slowest_stage": None,
            "slowest_stage_duration_ms": None,
            "focus_mode": None,
            "mode_status": "idle",
            "mode_switch_requested": None,
            "last_mode_switch_at": None,
            "mode_occupancy": {
                "planning": {"running": 0, "pending": 0, "queued": 0},
                "execution": {"running": 0, "pending": 0, "queued": 0},
                "coordination": {"running": 0, "pending": 0, "queued": 0},
            },
        },
    }


# Top-level state keys that were deliberately removed from the runtime state
# contract. Only these are dropped by `migrate_state`; every other key on disk
# survives, whether or not `default_state()` knows about it.
RETIRED_STATE_KEYS: frozenset[str] = frozenset(
    {
        # Retired with the heuristic chair/sidecar scheduler.  Keeping these
        # opaque blobs made obsolete decisions look live after every restart.
        "chair_rotation",
        "underutilization",
        # A pre-runtime audit cache that is no longer read by any scheduler.
        "dispatch_audit",
    }
)

# What a writer read, carried in its own copy of the state and never persisted.
# Without it a merge cannot tell "I changed this" from "this changed since I
# read it", nor "I dropped this run" from "someone else created it".
READ_BASE_KEY = "_read_base"
PUBLISH_HEARTBEAT_CLOCK_KEY = "_publish_heartbeat_clock"

# What a running loop wants done when one item of a long stage is on disk; None outside a loop.
# It lives here because the supervisor runs as ``__main__`` while ``worker_lifecycle`` calls the
# copy imported as ``supervisor``: a variable of that module would be two.
LOOP_PROGRESS: ContextVar[Callable[[], None] | None] = ContextVar(
    "loop_progress", default=None
)
BOOT_ID_PATH = Path("/proc/sys/kernel/random/boot_id")

#: On a worktree lease: when a poll first learned that the leased branch had been
#: on origin, from its branch list or from GitHub's record of updates.
REMOTE_BRANCH_OBSERVED_FIELD = "remote_branch_observed_at"

#: Unique generation identity written on each worktree lease allocation so a
#: same-second, identical-field replacement never inherits an earlier observation.
LEASE_ALLOCATION_ID_FIELD = "lease_allocation_id"

#: Native checkout/registration filesystem identity from `_proven_registration`
#: so a same-path, same-branch, same-base recreation cannot inherit an old lease.
LEASE_REGISTRATION_IDENTITY_FIELD = "worktree_registration_identity"

_EVENT_ID_TS_RE = re.compile(r"^evt-(\d{8}T\d{6}Z)-[0-9a-fA-F]{8}$")


def _record_digest(record: Any) -> str:
    return hashlib.sha256(json.dumps(record, sort_keys=True, default=str).encode("utf-8")).hexdigest()


def _read_record_digests(state: dict[str, Any]) -> dict[str, dict[str, str]]:
    """What each worker run and queue record was when read, to tell later whether this writer changed it."""
    workers = state.get("workers") if isinstance(state.get("workers"), dict) else {}
    events = (state.get("queue") or {}).get("events") if isinstance(state.get("queue"), dict) else {}
    return {
        "workers": {str(k): _record_digest(v) for k, v in workers.items() if isinstance(v, dict)},
        "queue_events": {
            str(k): _record_digest(v) for k, v in (events if isinstance(events, dict) else {}).items()
            if isinstance(v, dict)
        },
    }


def _remember_read_base(
    state: dict[str, Any], evidence: set[str], record_digests: dict[str, dict[str, str]] | None = None,
) -> None:
    state[READ_BASE_KEY] = {
        **(record_digests if record_digests is not None else _read_record_digests(state)),
        "supervisor": deepcopy(state["supervisor"]),
        "handoff_blocks": deepcopy(state["worker_worktrees"]["handoff_blocks"]),
        "leases": _lease_versions(state["worker_worktrees"]["leases"]),
        # The runs that had no final outcome yet when they were read.
        "open_workers": [
            run_id
            for run_id, worker in state["workers"].items()
            if run_id in evidence
            or (isinstance(worker, dict) and worker.get("status") in ACTIVE_WORKER_STATUSES)
        ],
    }


def _nonnegative_cursor_revision(value: Any) -> int:
    if isinstance(value, bool):
        return 0
    try:
        return max(0, int(value))
    except (TypeError, ValueError):
        return 0


def normalize_loop_seq(value: Any) -> int:
    if isinstance(value, bool) or value is None:
        return 0
    try:
        return max(0, int(value))
    except (TypeError, ValueError):
        return 0


def migrate_state(raw: dict[str, Any] | None) -> dict[str, Any]:
    state = deepcopy(default_state())
    if not raw:
        return state
    # Preserve every top-level key the writer put in state, minus the keys
    # explicitly retired above. The previous filter kept only keys already
    # present in `default_state()` plus a hardcoded whitelist, which turned
    # "added a state key without also editing default_state()" into silent,
    # total data loss on every single save. That is exactly how
    # `worker_worktree_lease_blocks` was discarded for the entire life of the
    # worktree-lease escalation: the counter reset to 1 on each tick, its
    # threshold of 5 was unreachable, and one task blocked 372 consecutive
    # times over 23h without a single alarm (2026-08-07 -> 2026-08-08).
    # Retiring a key is now a deliberate edit to RETIRED_STATE_KEYS, not the
    # default outcome of forgetting one.
    state.update(
        {
            k: v
            for k, v in raw.items()
            if k not in RETIRED_STATE_KEYS and k not in (READ_BASE_KEY, PUBLISH_HEARTBEAT_CLOCK_KEY)
        }
    )
    state.setdefault("tasks", {})
    recent_terminal_tasks = state.get("recent_terminal_tasks")
    state["recent_terminal_tasks"] = recent_terminal_tasks if isinstance(recent_terminal_tasks, list) else []
    state.setdefault("pending_handoff_keys", [])
    state.setdefault("seen_event_keys", {})
    ready_dispatcher = state.get("ready_dispatcher")
    if not isinstance(ready_dispatcher, dict):
        ready_dispatcher = {}
        state["ready_dispatcher"] = ready_dispatcher
    legacy_cursor = ready_dispatcher.pop("weighted_cursor", 0)
    legacy_revision = ready_dispatcher.pop("weighted_cursor_revision", 0)
    legacy_updated_at = ready_dispatcher.pop("weighted_cursor_updated_at", None)
    try:
        ready_dispatcher["dispatch_cursor"] = max(
            0, int(ready_dispatcher.get("dispatch_cursor", legacy_cursor))
        )
    except (TypeError, ValueError):
        ready_dispatcher["dispatch_cursor"] = 0
    ready_dispatcher["dispatch_cursor_revision"] = _nonnegative_cursor_revision(
        ready_dispatcher.get("dispatch_cursor_revision", legacy_revision)
    )
    cursor_updated_at = ready_dispatcher.get("dispatch_cursor_updated_at", legacy_updated_at)
    if isinstance(cursor_updated_at, str) and cursor_updated_at:
        try:
            datetime.fromisoformat(cursor_updated_at.replace("Z", "+00:00"))
        except ValueError:
            cursor_updated_at = None
    else:
        cursor_updated_at = None
    ready_dispatcher["dispatch_cursor_updated_at"] = cursor_updated_at
    task_reality_state = state.get("task_reality")
    if not isinstance(task_reality_state, dict):
        task_reality_state = {}
        state["task_reality"] = task_reality_state
    raw_pr_cursor = task_reality_state.get("pr_cursor")
    task_reality_state["pr_cursor"] = (
        raw_pr_cursor.strip() if isinstance(raw_pr_cursor, str) and raw_pr_cursor.strip() else None
    )
    task_reality_state["pr_cursor_revision"] = _nonnegative_cursor_revision(
        task_reality_state.get("pr_cursor_revision", 0)
    )
    pr_cursor_updated_at = task_reality_state.get("pr_cursor_updated_at")
    if isinstance(pr_cursor_updated_at, str) and pr_cursor_updated_at:
        try:
            datetime.fromisoformat(pr_cursor_updated_at.replace("Z", "+00:00"))
        except ValueError:
            pr_cursor_updated_at = None
    else:
        pr_cursor_updated_at = None
    task_reality_state["pr_cursor_updated_at"] = pr_cursor_updated_at
    state.setdefault("queue", {})
    state["queue"].setdefault("events", {})
    state.setdefault("workers", {})
    state.setdefault("worker_worktrees", {})
    state["worker_worktrees"].setdefault("leases", {})
    handoff_blocks = state["worker_worktrees"].get("handoff_blocks")
    state["worker_worktrees"]["handoff_blocks"] = (
        {key: entry for key, entry in handoff_blocks.items() if isinstance(entry, dict)}
        if isinstance(handoff_blocks, dict)
        else {}
    )
    lease_blocks = state.get("worker_worktree_lease_blocks")
    state["worker_worktree_lease_blocks"] = (
        {key: entry for key, entry in lease_blocks.items() if isinstance(entry, dict)}
        if isinstance(lease_blocks, dict)
        else {}
    )
    state.setdefault("approvals", {})
    state["approvals"].setdefault("last_reconciled_at", None)
    state.setdefault("account_pool_runtime", {})
    account_pool_runtime = state.get("account_pool_runtime")
    state["account_pool_runtime"] = (
        {key: entry for key, entry in account_pool_runtime.items() if isinstance(entry, dict)}
        if isinstance(account_pool_runtime, dict)
        else {}
    )
    state.setdefault("provider_guardrails", {})
    state["provider_guardrails"].setdefault("dispatch_pauses", {})
    state["provider_guardrails"].setdefault("cleared_pauses", {})
    cleared_pauses = state["provider_guardrails"].get("cleared_pauses")
    state["provider_guardrails"]["cleared_pauses"] = (
        {key: entry for key, entry in cleared_pauses.items() if isinstance(entry, dict)}
        if isinstance(cleared_pauses, dict)
        else {}
    )
    state["provider_guardrails"].setdefault("task_failure_streaks", {})
    state.setdefault("worker_runtime_metrics", {})
    state["worker_runtime_metrics"].setdefault("version", 1)
    state["worker_runtime_metrics"].setdefault("updated_at", None)
    state["worker_runtime_metrics"].setdefault("totals", {})
    state["worker_runtime_metrics"].setdefault("last_measurements", {})
    state.setdefault("watchdog", {})
    state["watchdog"].setdefault("safe_mode_until", None)
    state["watchdog"].setdefault("safe_mode_reason", None)
    state["watchdog"].setdefault("safe_mode_started_at", None)
    state["watchdog"].setdefault("safe_mode_start_id", None)
    state["watchdog"].setdefault("last_decision", None)
    state["watchdog"].setdefault("last_safe_mode_observed_until", None)
    state.setdefault("coordination", {})
    state["coordination"].setdefault("last_scan_at", None)
    state["coordination"].setdefault("files", {})
    state["coordination"].setdefault("features", {})
    state.setdefault("supervisor", {})
    state["supervisor"].setdefault("pid", None)
    state["supervisor"].setdefault("started_at", None)
    state["supervisor"].setdefault("last_heartbeat_at", None)
    state["supervisor"].setdefault("lifecycle", "idle")
    state["supervisor"].setdefault("last_successful_loop_at", None)
    state["supervisor"].setdefault("last_loop_started_at", None)
    state["supervisor"]["last_loop_seq"] = normalize_loop_seq(
        state["supervisor"].get("last_loop_seq", 0)
    )
    # None: recorded by a version that does not number its loops.
    state["supervisor"].setdefault("last_finished_loop_seq", None)
    state["supervisor"].setdefault("last_loop_finished_at", None)
    state["supervisor"].setdefault("last_loop_duration_ms", None)
    state["supervisor"].setdefault("last_loop_error", None)
    state["supervisor"].setdefault("last_stage_timings_ms", {})
    state["supervisor"].setdefault("slowest_stage", None)
    state["supervisor"].setdefault("slowest_stage_duration_ms", None)
    state["supervisor"].setdefault("focus_mode", None)
    state["supervisor"].setdefault("mode_status", "idle")
    state["supervisor"].setdefault("mode_switch_requested", None)
    state["supervisor"].setdefault("last_mode_switch_at", None)
    state["supervisor"].setdefault("mode_occupancy", {})
    # `mode_occupancy` is nested beneath the durable supervisor record, so it
    # is not covered by the top-level retirement list above.
    state["supervisor"]["mode_occupancy"].pop("chair_review", None)
    for mode_name in ("planning", "execution", "coordination"):
        bucket = state["supervisor"]["mode_occupancy"].setdefault(mode_name, {})
        bucket.setdefault("running", 0)
        bucket.setdefault("pending", 0)
        bucket.setdefault("queued", 0)
    pauses = state.get("provider_guardrails", {}).get("dispatch_pauses", {}) or {}
    normalized_pauses: dict[str, Any] = {}
    for provider, entry in pauses.items():
        if not isinstance(entry, dict):
            continue
        summary = summarize_failure_reason(entry.get("reason"), provider)
        normalized = deepcopy(entry)
        normalized["summary"] = str(entry.get("summary") or summary.get("summary") or "").strip()
        normalized["detail"] = str(entry.get("detail") or summary.get("detail") or "").strip()
        normalized["failure_kind"] = str(entry.get("failure_kind") or summary.get("kind") or "").strip()
        normalized["reason"] = normalized["summary"]
        normalized_pauses[str(provider)] = normalized
    state["provider_guardrails"]["dispatch_pauses"] = normalized_pauses
    state["version"] = 2
    return state


# ---------------------------------------------------------------------------
# Worker/queue status taxonomy.
#
# This is the single definition for every module that has to reason about what a
# worker status *means*.  Do not re-spell these sets as literals at a call site:
# the sets used to be copied by hand into a dozen places and drifted apart, which
# is how `retried` ended up in no set at all (see HANDED_OFF_WORKER_STATUSES).
# ---------------------------------------------------------------------------

# The worker still owns its queue event and may yet produce work.
ACTIVE_WORKER_STATUSES = {
    "running",
    "started",
    "manual_pending",
    "waiting_approval",
    "suspended_approval",
    "retry_backoff",
    "stalled",
    "fallback",
}

# The worker reached a durable end state and must never be re-examined.
#
# `retried` belongs here: the record only marks that this run handed its queue
# event to `superseded_by_run_id`, so the parent itself will never do anything
# again.  Leaving it out of every set made the record immortal in
# `prune_worker_records` and let `poll_workers` push the already-settled parent
# through the failure pipeline a second time.
TERMINAL_WORKER_STATUSES = {
    "completed",
    "failed",
    "superseded",
    "reassigned",
    "cancelled",
    "done",
    "retried",
}

# The worker delegated its queue event to a successor run: `retried` points at
# `superseded_by_run_id`, `fallback` at `fallback_run_id`.  The successor owns
# the outcome, so the parent must never be re-classified from its own (still
# failing) log -- that double-counts the task failure streak, re-pauses the
# provider, and can reassign the task out from under the successor while it is
# still running.  `fallback` is deliberately NOT terminal: the queue event is
# still in flight through the fallback child.
HANDED_OFF_WORKER_STATUSES = {"fallback"}

def active_worker_statuses(config: dict[str, Any]) -> set[str]:
    """Which statuses mean "this worker may still be doing something".

    Configuration may WIDEN this set and may not narrow it. Sixteen call sites ask
    this question -- can this queue event be finalized, is this agent at capacity,
    is a worker using this worktree -- and every one of them is dangerous in the
    same direction: treating a live worker as finished. `ready_dispatcher.
    active_worker_statuses` shipped with `fallback` and `started` missing, so a
    parent that had handed off to a file_inbox child did not protect its own queue
    event; the record was marked `failed` while the child was still running.

    Only `compute_mode_occupancy` compensated, by patching three names back on by
    hand -- and it too missed one. A list maintained by hand in config has already
    been got wrong twice (the shipped default carries four names, the example six,
    the code needs eight), which is why the floor now lives in code.

    The same shape as the delivery gate in `ai_status.collect_done_delivery_metadata`:
    local settings may make things stricter, never laxer.
    """
    configured = {
        str(value)
        for value in (ready_dispatch_settings(config).get("active_worker_statuses") or [])
    }
    return ACTIVE_WORKER_STATUSES | configured


TERMINAL_QUEUE_STATUSES = {"completed", "failed", "done", "cancelled"}
QUEUE_STATUS_RANK = {
    "queued": 0,
    "pending": 0,
    "retry_backoff": 1,
    "started": 2,
    "manual_pending": 2,
    "waiting_approval": 2,
    "suspended_approval": 2,
    "completed": 3,
    "failed": 3,
    "done": 3,
    "cancelled": 3,
}


def worker_queue_record(state: dict[str, Any], worker: dict[str, Any]) -> dict[str, Any] | None:
    queue_id = worker.get("queue_event_id")
    record = ((state.get("queue") or {}).get("events") or {}).get(queue_id) if queue_id else None
    return record if isinstance(record, dict) else None


def _worker_event_lineage(state: dict[str, Any], worker: dict[str, Any]) -> set[str]:
    """Run ids of the retry and fallback chain carrying this worker's queue event.

    Nothing rebinds the event between generations, so its record can name any of
    them. A run no longer on record is listed, because a neighbour still names it,
    but it cannot extend the walk.
    """
    workers = state.get("workers") or {}
    links = ("parent_run_id", "superseded_by_run_id", "fallback_run_id")
    lineage: set[str] = set()
    pending = [worker.get(link) for link in links]
    while pending:
        run_id = pending.pop()
        if not run_id or run_id == worker.get("run_id") or run_id in lineage:
            continue
        run = workers.get(run_id)
        if not isinstance(run, dict):
            lineage.add(run_id)
        elif run.get("queue_event_id") == worker.get("queue_event_id"):
            lineage.add(run_id)
            pending.extend(run.get(link) for link in links)
    return lineage


def _queue_reset_pending(record: dict[str, Any]) -> bool:
    """Whether this record has a reset that no attempt has answered yet."""
    requeued_at = str(record.get("requeued_at") or "")
    return bool(requeued_at) and str(record.get("last_attempt_at") or "") < requeued_at


def queue_event_moved_from_worker(state: dict[str, Any], worker: dict[str, Any]) -> bool:
    """Whether this worker lost its queue event; the one queue custody rule.

    A run that lost its event must not launch, resume, reassign or settle
    anything on the event's behalf, and its status says nothing about the event.
    It decides from what the record already holds:

    - a reset (``_reset_queue_record_for_redispatch``) drops the binding and the
      last attempt, so until process_queue attempts the event again every run
      that names it is old;
    - a binding names the lineage that holds the event;
    - a new attempt's run is known by its attempt number while it is between its
      launch save and its binding, which a crash can leave it in.

    This is custody only. It grants no execution: the current canonical role,
    claim and approval checks remain separate and also required.
    """
    record = worker_queue_record(state, worker)
    if record is None:
        return False
    if _queue_reset_pending(record):
        return True
    lineage = _worker_event_lineage(state, worker)
    binding = {record[field] for field in ("run_id", "lease_owner") if record.get(field)}
    if binding:
        return not binding <= {worker.get("run_id"), worker.get("queue_event_id"), *lineage}
    if not record.get("requeued_at"):
        return False
    workers = state.get("workers") or {}
    runs = [worker, *(workers.get(run_id) for run_id in lineage)]
    return not any(
        isinstance(run, dict)
        and not run.get("parent_run_id")
        and run.get("attempt_count") == record.get("attempt_count")
        for run in runs
    )


def queue_event_holders(state: dict[str, Any], event_id: str) -> list[dict[str, Any]]:
    """The runs whose status may speak for this queue event."""
    return [
        worker
        for worker in (state.get("workers") or {}).values()
        if isinstance(worker, dict)
        and worker.get("queue_event_id") == event_id
        and not queue_event_moved_from_worker(state, worker)
    ]


def _reset_queue_record_for_redispatch(record: dict[str, Any], *, reason: str) -> None:
    record["status"] = "queued"
    record["requeued_at"] = utc_now()
    record["requeue_reason"] = reason
    for key in (
        "processed_at",
        "error",
        "run_id",
        "lease_owner",
        "lease_acquired_at",
        "lease_expires_at",
        "lease_released_at",
        "last_attempt_at",
        "last_wait_reason",
    ):
        record.pop(key, None)


def _rebuild_queue_records(state: dict[str, Any], queued_events: list[dict[str, Any]]) -> None:
    valid_event_ids = [event.get("event_id") for event in queued_events if event.get("event_id")]
    queue = state.setdefault("queue", {})
    existing_records = queue.setdefault("events", {})
    queue["events"] = {
        event_id: deepcopy(existing_records.get(event_id, {"attempt_count": 0, "status": "queued"}))
        for event_id in valid_event_ids
    }

    state.setdefault("workers", {})
    for event_id, record in queue["events"].items():
        related = queue_event_holders(state, event_id)
        if not related:
            continue
        latest = sorted(related, key=lambda item: item.get("last_event_at") or "", reverse=True)[0]
        if any(worker.get("status") in ACTIVE_WORKER_STATUSES for worker in related):
            # Preserve an unacknowledged lease until process_queue rechecks the
            # current task and synchronizes the dispatch. Rebuilding has no
            # authority to silently advance the board.
            if record.get("status") == "manual_pending" and (record.get("run_id") or record.get("lease_owner")):
                continue
            record["status"] = "manual_pending" if any(worker.get("status") in {"manual_pending", "waiting_approval"} for worker in related) else "started"
            continue
        if any(worker.get("status") == "failed" for worker in related):
            record["status"] = "failed"
            record["processed_at"] = latest.get("last_event_at")
            if latest.get("last_error"):
                record["error"] = latest.get("last_error")
            continue
        record["status"] = "completed"
        record["processed_at"] = latest.get("last_event_at")


def _pending_approval_run_ids(config: dict[str, Any]) -> set[str]:
    """Return approval anchors without letting a missing optional file block state GC."""
    try:
        return {
            str(item.get("worker_run_id") or "")
            for item in load_approval_state(config).get("pending", [])
            if item.get("worker_run_id")
        }
    except KeyError:
        return set()


def _proven_time(value: Any) -> datetime | None:
    """A recorded instant that can be ordered against others, or None."""
    moment = parse_iso_timestamp(value)
    return moment if moment is not None and moment.tzinfo is not None else None


def _worker_writers_are_alive(run: dict[str, Any]) -> bool:
    """Reuse the orchestrator's canonical live-writer check without mutating ``run``.

    Callers scope this check to same-card runs of an unsettled handoff block or
    orphaned active records, so unrelated historical runs are never scanned.
    """
    if not isinstance(run, dict):
        return False
    sv = sys.modules.get("supervisor")
    checker = getattr(sv, "worker_writers_are_alive", None) if sv is not None else None
    if checker is None:
        from worker_failure_policy import worker_writers_are_alive as checker
    snapshot = dict(run)
    if isinstance(run.get("pending_fence"), dict):
        snapshot["pending_fence"] = dict(run["pending_fence"])
    return bool(checker(snapshot))


def _has_unsettled_handoff_author(state: dict[str, Any]) -> bool:
    """Cheap pre-check before reading the board or scanning ``/proc``."""
    workers = state.get("workers") or {}
    blocks = (state.get("worker_worktrees") or {}).get("handoff_blocks") or {}
    for task_id, block in blocks.items():
        author_id = block.get("source_run_id")
        author = workers.get(author_id)
        if (
            isinstance(author, dict)
            and str(author.get("task_id") or "") == task_id
            and author.get("progress_outcome") != "handoff_seal_rejected"
            and not str(author.get("handoff_return_refusal") or "").startswith("seal_mismatch:")
        ):
            return True
    return False


def handoff_evidence_run_ids(
    state: dict[str, Any],
    *,
    open_task_ids: set[str] | None = None,
    pending_approval_runs: set[str] | None = None,
) -> set[str]:
    """The runs an unsettled handoff block still has to be judged by.

    ``poll_workers`` returns a submitted card to its owner on the word of the run
    that recorded the block, unless another run on that card speaks against it.
    History may drop neither: without the author the card is never returned, and
    without its successor an outdated author looks like the newest one.

    Kept are the author, every run on the card that has a live process or a
    pending approval, and per dispatch lane the one owner run that is hardest to
    prove older than the author. A single such run already holds the card, so
    what is kept stays bounded however often the card was dispatched. Nothing is
    kept once the author's seal was judged or its card has left the open board.
    """
    workers = state.get("workers") or {}
    blocks = (state.get("worker_worktrees") or {}).get("handoff_blocks") or {}
    evidence: set[str] = set()
    for task_id, block in blocks.items():
        author_id = block.get("source_run_id")
        author = workers.get(author_id)
        if (
            not isinstance(author, dict)
            or str(author.get("task_id") or "") != task_id
            or author.get("progress_outcome") == "handoff_seal_rejected"
            or str(author.get("handoff_return_refusal") or "").startswith("seal_mismatch:")
            or (open_task_ids is not None and task_id not in open_task_ids)
        ):
            continue
        evidence.add(author_id)
        author_started = _proven_time(author.get("started_at"))
        successors: dict[tuple[str, ...], tuple[bool, float, str]] = {}
        for run_id, run in workers.items():
            if run_id == author_id or not isinstance(run, dict) or str(run.get("task_id") or "") != task_id:
                continue
            if run_id in (pending_approval_runs or ()) or _worker_writers_are_alive(run):
                evidence.add(run_id)
                continue
            request = run.get("request_snapshot")
            reason = str((request if isinstance(request, dict) else run).get("reason") or "").strip()
            if reason not in {REASON_OWNED_READY, REASON_OWNED_IN_PROGRESS}:
                continue
            started = _proven_time(run.get("started_at"))
            if author_started is not None and started is not None and started < author_started:
                continue
            lane = tuple(
                normalize_agent_id(str(run.get(name) or ""))
                for name in ("logical_agent_id", "agent_id", "provider")
            )
            # A run without a proven start holds against any author, so it outranks.
            rank = (started is None, started.timestamp() if started else 0.0, run_id)
            successors[lane] = max(successors.get(lane, rank), rank)
        evidence.update(run_id for _, _, run_id in successors.values())
    return evidence


def _open_task_ids(config: dict[str, Any]) -> set[str] | None:
    """The cards that can still come back to an owner, or None when that is unknown."""
    if not (config.get("paths") or {}).get("status_file"):
        return None
    schema = config.get("schema") or {}
    try:
        tasks = load_status(config).get(schema.get("tasks_path", "tasks"))
    except (AttributeError, OSError, ValueError):
        return None
    if not isinstance(tasks, list):
        return None
    return {
        str(task.get(schema.get("task_id_field", "id")) or "")
        for task in tasks
        if isinstance(task, dict) and str(task.get("status") or "").lower() != "done"
    }


def _current_handoff_evidence(
    config: dict[str, Any], state: dict[str, Any], pending_approval_runs: set[str]
) -> set[str]:
    if not _has_unsettled_handoff_author(state):
        return set()  # The usual case: do not read the board for nothing.
    return handoff_evidence_run_ids(
        state, open_task_ids=_open_task_ids(config), pending_approval_runs=pending_approval_runs
    )


def prune_orphaned_active_workers(
    state: dict[str, Any],
    *,
    pending_approval_runs: set[str] | None = None,
    evidence: set[str] | None = None,
) -> None:
    """Remove active-looking records whose durable coordination anchors are gone.

    This must run after every locked disk/memory merge as well as on load.  A
    merge deliberately preserves records written by another process, but an
    orphaned active record is not concurrent work: its queue event (and, for
    approval workers, its approval item) no longer exists.  Without this
    second pass a stale disk snapshot can resurrect a record the singleton
    supervisor already reaped.

    Only a run without a live process is an orphan. One that still runs keeps its
    status and its capacity; ``poll_workers`` goes on watching it until it exits.

    An orphan that an unsettled handoff is judged by is closed instead: it takes
    no capacity any more, but it still says who worked on the card last.
    """
    evidence = handoff_evidence_run_ids(state) if evidence is None else evidence
    valid_pending_event_ids = set(state.setdefault("queue", {}).setdefault("events", {}))
    workers = state.setdefault("workers", {})
    pending_approval_runs = pending_approval_runs or set()

    stale_manual_workers = [
        run_id
        for run_id, worker in workers.items()
        if isinstance(worker, dict)
        and worker.get("status") == "manual_pending"
        and worker.get("queue_event_id") not in valid_pending_event_ids
        and not _worker_writers_are_alive(worker)
    ]
    for run_id in stale_manual_workers:
        _drop_orphan(workers, run_id, evidence)

    # Approval-gated workers without a surviving queue event or pending
    # approval are likewise stale runtime leftovers.
    stale_approval_workers = [
        run_id
        for run_id, worker in workers.items()
        if isinstance(worker, dict)
        and worker.get("status") in {"waiting_approval", "suspended_approval"}
        and worker.get("queue_event_id") not in valid_pending_event_ids
        and str(run_id) not in pending_approval_runs
        and not _worker_writers_are_alive(worker)
    ]
    for run_id in stale_approval_workers:
        _drop_orphan(workers, run_id, evidence)


def _drop_orphan(workers: dict[str, Any], run_id: str, evidence: set[str]) -> None:
    if run_id in evidence:
        workers[run_id]["status"] = "superseded"
    else:
        workers.pop(run_id, None)


def prune_worker_records(
    state: dict[str, Any],
    tasks_by_id: dict[str, str] | None = None,
    *,
    evidence: set[str] | None = None,
) -> None:
    tasks_by_id = tasks_by_id or {}
    evidence = handoff_evidence_run_ids(state) if evidence is None else evidence
    queue_events = state.setdefault("queue", {}).setdefault("events", {})
    workers = state.setdefault("workers", {})
    keep: dict[str, Any] = {}
    for run_id, worker in workers.items():
        if not isinstance(worker, dict):
            continue
        status = str(worker.get("status") or "")
        task_id = str(worker.get("task_id") or "")
        event_id = worker.get("queue_event_id")
        task_status = str(tasks_by_id.get(task_id) or "")
        if worker.get("pending_fence") or run_id in evidence:
            keep[run_id] = worker
            continue
        if status in ACTIVE_WORKER_STATUSES:
            keep[run_id] = worker
            continue
        if event_id and event_id in queue_events and queue_events[event_id].get("status") not in {"completed", "failed", "done"}:
            keep[run_id] = worker
            continue
        if task_status and task_status not in {"done", "review_approved"} and status == "completed":
            keep[run_id] = worker
            continue
        # Drop terminal workers once the queue event is settled, or the task itself is already terminal.
        if status in TERMINAL_WORKER_STATUSES:
            continue
        keep[run_id] = worker
    state["workers"] = keep

    # The model-rotation de-duplication map is keyed by worker run id and used to
    # be append-only, so every quota failure the orchestrator ever saw stayed in
    # state.json for good.  A run id is only meaningful while its worker record
    # exists -- once the worker is gone nothing can look the entry up again.
    guardrails = state.get("provider_guardrails")
    if isinstance(guardrails, dict):
        processed = guardrails.get("processed_model_rotation_failures")
        if isinstance(processed, dict) and processed:
            guardrails["processed_model_rotation_failures"] = {
                run_id: entry for run_id, entry in processed.items() if run_id in keep
            }


def load_runtime_state(config: dict[str, Any]) -> dict[str, Any]:
    state = migrate_state(load_json(config_path(config, "state_file"), default=default_state()))
    # As read from disk: what loading derives below is a change of this writer's own.
    record_digests = _read_record_digests(state)
    queued_events = load_event_queue(config)
    _rebuild_queue_records(state, queued_events)

    pending_approval_runs = _pending_approval_run_ids(config)
    evidence = _current_handoff_evidence(config, state, pending_approval_runs)
    prune_orphaned_active_workers(state, pending_approval_runs=pending_approval_runs, evidence=evidence)
    prune_worker_records(state, evidence=evidence)
    _remember_read_base(state, evidence, record_digests)
    return state


def compact_worker_history(
    state: dict[str, Any], max_entries: int, *, evidence: set[str] | None = None
) -> None:
    """Bound durable worker history after all concurrent state is merged.

    Compaction before ``save_runtime_state`` is not sufficient: the locked
    disk/in-memory union deliberately preserves records created by concurrent
    writers, so terminal records removed by the singleton loop used to be
    resurrected on every save.  Compacting the merged snapshot under the same
    transaction lock preserves concurrent active runs while making retention
    authoritative at the point of persistence.
    """
    workers = state.get("workers")
    if not isinstance(workers, dict):
        state["workers"] = {}
        return
    limit = max(0, int(max_entries))
    if len(workers) <= limit:
        return

    protected = set(handoff_evidence_run_ids(state) if evidence is None else evidence)
    # What this writer has settled since it read a run is not on disk yet.
    # Dropping the run before that is saved would lose how it ended.
    protected.update((state.get(READ_BASE_KEY) or {}).get("open_workers") or ())

    active: dict[str, Any] = {}
    terminal: list[tuple[str, dict[str, Any]]] = []
    for run_id, worker in workers.items():
        if not isinstance(worker, dict):
            continue
        status = str(worker.get("status") or "").lower()
        if status in ACTIVE_WORKER_STATUSES or worker.get("pending_fence") or run_id in protected:
            active[run_id] = worker
        else:
            terminal.append((run_id, worker))

    # Active runs and the evidence of an unsettled handoff are never discarded
    # merely to satisfy a history limit.  If they consume the whole budget,
    # settled history is temporarily empty.
    terminal_budget = max(0, limit - len(active))
    terminal.sort(
        key=lambda item: (
            str(item[1].get("last_event_at") or ""),
            str(item[0]),
        )
    )
    kept_terminal = dict(terminal[-terminal_budget:]) if terminal_budget else {}
    state["workers"] = {**kept_terminal, **active}


def _merge_worker_record(disk_worker: dict[str, Any], mem_worker: dict[str, Any]) -> dict[str, Any]:
    """Merge one immutable run record without ever reviving a terminal run."""
    disk_status = str(disk_worker.get("status") or "").lower()
    mem_status = str(mem_worker.get("status") or "").lower()

    # A run id is never reused. Once either writer has observed a terminal
    # transition, an older active snapshot cannot make that run active again.
    if mem_status in TERMINAL_WORKER_STATUSES:
        merged = deepcopy(disk_worker)
        merged.update(deepcopy(mem_worker))
        return merged
    if disk_status in TERMINAL_WORKER_STATUSES:
        merged = deepcopy(mem_worker)
        merged.update(deepcopy(disk_worker))
        return merged

    merged = deepcopy(disk_worker)
    merged.update(deepcopy(mem_worker))
    disk_heartbeat = str(disk_worker.get("last_heartbeat_at") or "")
    mem_heartbeat = str(mem_worker.get("last_heartbeat_at") or "")
    if disk_heartbeat > mem_heartbeat:
        merged["last_heartbeat_at"] = disk_worker.get("last_heartbeat_at")
    if not mem_status and disk_status:
        merged["status"] = disk_worker.get("status")
    return merged


def _queue_reset_position(record: dict[str, Any]) -> tuple[str, int, bool]:
    """Where this record stands in its event's sequence of resets and attempts.

    They alternate on one record. A reset's timestamp has one-second resolution,
    so several can share a marker. Within a marker a real attempt raises
    ``attempt_count``, and a reset keeps the count but follows the attempt it
    cleared.
    """
    return (
        str(record.get("requeued_at") or ""),
        int(record.get("attempt_count") or 0),
        _queue_reset_pending(record),
    )


def _queue_reset_supersedes(event: dict[str, Any], other: dict[str, Any]) -> bool:
    """Whether ``other`` was written before a reset or attempt ``event`` records.

    Every writer after a reset mutates the record holding it, so an earlier
    position is a stale snapshot however late it is saved: its ``processed_at`` is
    an old run finishing, not a new grant. Records with no reset keep ranking.
    """
    return bool(event.get("requeued_at")) and _queue_reset_position(event) > _queue_reset_position(other)


def _merge_queue_record(disk_event: dict[str, Any], mem_event: dict[str, Any]) -> dict[str, Any]:
    """Preserve the furthest durable queue transition across concurrent saves.

    A reset deliberately moves an event backward, so rank cannot judge it. The
    newer reset is taken whole: its dropped lease must not be merged back.
    """
    if _queue_reset_supersedes(mem_event, disk_event):
        return deepcopy(mem_event)
    if _queue_reset_supersedes(disk_event, mem_event):
        return deepcopy(disk_event)
    disk_status = str(disk_event.get("status") or "").lower()
    mem_status = str(mem_event.get("status") or "").lower()
    disk_rank = QUEUE_STATUS_RANK.get(disk_status, 0)
    mem_rank = QUEUE_STATUS_RANK.get(mem_status, 0)

    if mem_status in TERMINAL_QUEUE_STATUSES:
        merged = deepcopy(disk_event)
        merged.update(deepcopy(mem_event))
        return merged
    if disk_status in TERMINAL_QUEUE_STATUSES:
        merged = deepcopy(mem_event)
        merged.update(deepcopy(disk_event))
        return merged

    merged = deepcopy(disk_event)
    merged.update(deepcopy(mem_event))
    if disk_rank > mem_rank:
        merged.update(deepcopy(disk_event))
    return merged


def provider_failure_identity(entry: dict[str, Any]) -> dict[str, Any]:
    return {key: entry.get(key) for key in (
        "paused_at", "worker_run_id", "auth_identity_hash", "failure_epoch"
    )}


def provider_failure_epoch(entry: dict[str, Any] | None) -> int:
    """Comparable failure clock; legacy pauses retain their timestamp ordering."""
    if not isinstance(entry, dict):
        return 0
    epoch = entry.get("failure_epoch")
    if isinstance(epoch, int) and not isinstance(epoch, bool) and epoch > 0:
        return epoch
    observed = parse_iso_timestamp(str(entry.get("paused_at") or ""))
    if observed is None:
        return 0
    delta = observed.astimezone(UTC) - datetime(1970, 1, 1, tzinfo=UTC)
    return (delta.days * 86400 + delta.seconds) * 1_000_000 + delta.microseconds


def provider_clearance_epoch(entry: dict[str, Any]) -> int:
    """Retain a comparable clock for modern and pre-epoch clearances."""
    epoch = entry.get("failure_epoch")
    if isinstance(epoch, int) and not isinstance(epoch, bool) and epoch > 0:
        return epoch
    return max(
        provider_failure_epoch({"paused_at": entry.get(key)})
        for key in ("cleared_paused_at", "cleared_at")
    )


def _is_pause_entry_cleared(
    clearance: dict[str, Any] | None, pause_entry: dict[str, Any]
) -> bool:
    if not isinstance(clearance, dict) or not isinstance(pause_entry, dict):
        return False
    c_prov = normalize_agent_id(str(clearance.get("provider") or clearance.get("trigger_provider") or ""))
    p_prov = normalize_agent_id(str(pause_entry.get("provider") or pause_entry.get("trigger_provider") or ""))
    if c_prov and p_prov and c_prov != p_prov:
        return False

    c_at = str(clearance.get("cleared_at") or "")
    c_p_at = str(clearance.get("cleared_paused_at") or "")
    c_run = str(clearance.get("worker_run_id") or "")
    c_auth = str(clearance.get("auth_identity_hash") or "")

    p_at = str(pause_entry.get("paused_at") or "")
    p_run = str(pause_entry.get("worker_run_id") or "")
    p_auth = str(pause_entry.get("auth_identity_hash") or "")

    # Check auth identity match if both present
    if c_auth and p_auth and c_auth != p_auth:
        return False

    # A newer observation records the exact predecessor it replaced, including
    # legacy records without a logical clock. Clearing it also retires those
    # known predecessors, so their stale snapshots cannot resurrect a pause.
    predecessors = clearance.get("failure_predecessors")
    if isinstance(predecessors, list):
        identity = {key: pause_entry.get(key) for key in (
            "paused_at", "worker_run_id", "auth_identity_hash", "failure_epoch"
        )}
        if identity in predecessors:
            return True

    # Modern producers carry a durable, subsecond logical failure clock.
    # An older targeted clear cannot retire a later incident, even if the wall
    # clock moved backward. Legacy records retain their existing matching rules.
    c_epoch = clearance.get("failure_epoch")
    p_epoch = pause_entry.get("failure_epoch")
    if isinstance(c_epoch, int) and isinstance(p_epoch, int):
        if p_epoch != c_epoch:
            return p_epoch < c_epoch
    elif isinstance(p_epoch, int):
        if c_run and p_run and c_run != p_run:
            return False
        if p_epoch > provider_clearance_epoch(clearance):
            return False

    # 1. Clearance targeted a specific pause timestamp
    if c_p_at:
        if p_at == c_p_at:
            if c_run and p_run and c_run != p_run:
                return False
            return True
        elif p_at < c_p_at:
            return True
        else:
            # Newer pause saved after the cleared pause epoch must not be cleared
            return False

    # 2. Clearance did not specify cleared_paused_at (blind clearance by cleared_at)
    if c_at:
        if p_at < c_at:
            return True
        elif p_at == c_at:
            if c_run and p_run and c_run == p_run:
                return True
            return False
        else:
            return False

    return False


def _merge_provider_guardrails(
    disk_guardrails: dict[str, Any], mem_guardrails: dict[str, Any]
) -> dict[str, Any]:
    merged_guardrails = deepcopy(mem_guardrails)
    if not isinstance(disk_guardrails, dict):
        return merged_guardrails

    # 1. Merge cleared_pauses: preserve all clearances across providers and epochs
    disk_cleared = disk_guardrails.get("cleared_pauses") or {}
    mem_cleared = mem_guardrails.get("cleared_pauses") or {}
    merged_cleared: dict[str, Any] = {}
    for key in set(disk_cleared.keys()) | set(mem_cleared.keys()):
        d_entry = disk_cleared.get(key)
        m_entry = mem_cleared.get(key)
        if isinstance(d_entry, dict) and isinstance(m_entry, dict):
            d_time = str(d_entry.get("cleared_at") or "")
            m_time = str(m_entry.get("cleared_at") or "")
            merged_cleared[key] = deepcopy(m_entry if m_time >= d_time else d_entry)
        elif isinstance(d_entry, dict):
            merged_cleared[key] = deepcopy(d_entry)
        elif isinstance(m_entry, dict):
            merged_cleared[key] = deepcopy(m_entry)
    merged_guardrails["cleared_pauses"] = merged_cleared

    # 2. Merge dispatch_pauses: epoch and clearance aware across all retained tombstones
    disk_pauses = disk_guardrails.get("dispatch_pauses") or {}
    mem_pauses = mem_guardrails.get("dispatch_pauses") or {}
    merged_pauses: dict[str, Any] = {}

    def _is_cleared(p_entry: dict[str, Any] | None) -> bool:
        if not isinstance(p_entry, dict):
            return True
        return any(
            _is_pause_entry_cleared(c, p_entry)
            for c in merged_cleared.values()
            if isinstance(c, dict)
        )

    for prov in set(disk_pauses.keys()) | set(mem_pauses.keys()):
        d_pause = disk_pauses.get(prov) if isinstance(disk_pauses.get(prov), dict) else None
        m_pause = mem_pauses.get(prov) if isinstance(mem_pauses.get(prov), dict) else None

        d_valid = d_pause if (d_pause and not _is_cleared(d_pause)) else None
        m_valid = m_pause if (m_pause and not _is_cleared(m_pause)) else None

        if d_valid and m_valid:
            d_p_at = provider_failure_epoch(d_valid)
            m_p_at = provider_failure_epoch(m_valid)
            if m_p_at > d_p_at:
                merged_pauses[prov] = deepcopy(m_valid)
            elif d_p_at > m_p_at:
                merged_pauses[prov] = deepcopy(d_valid)
            else:
                merged_pauses[prov] = deepcopy(m_valid)
        elif d_valid:
            merged_pauses[prov] = deepcopy(d_valid)
        elif m_valid:
            merged_pauses[prov] = deepcopy(m_valid)

    merged_guardrails["dispatch_pauses"] = merged_pauses

    # 3. Merge task_failure_streaks: memory takes precedence to preserve resets
    mem_streaks = mem_guardrails.get("task_failure_streaks")
    merged_guardrails["task_failure_streaks"] = deepcopy(
        mem_streaks if isinstance(mem_streaks, dict) else {}
    )

    # 4. Merge processed_model_rotation_failures
    disk_rot = disk_guardrails.get("processed_model_rotation_failures") or {}
    mem_rot = mem_guardrails.get("processed_model_rotation_failures") or {}
    if disk_rot or mem_rot:
        merged_rot = deepcopy(mem_rot)
        for k, v in disk_rot.items():
            if k not in merged_rot:
                merged_rot[k] = deepcopy(v)
        merged_guardrails["processed_model_rotation_failures"] = merged_rot

    return merged_guardrails


def _merge_account_pool_runtime(
    disk_pools: dict[str, Any], mem_pools: dict[str, Any],
    cleared_pauses: dict[str, Any] | None = None,
) -> dict[str, Any]:
    disk_p = disk_pools if isinstance(disk_pools, dict) else {}
    mem_p = mem_pools if isinstance(mem_pools, dict) else {}
    merged_pools: dict[str, Any] = {}

    def cleared_cooldown(entry: dict[str, Any] | None) -> bool:
        if not entry or entry.get("state") != "cooldown":
            return False
        # Preserve non-quota blocks through merging; a provider tombstone alone must not authorize pool recovery.
        kind = str(entry.get("failure_kind") or "").strip().lower()
        if kind and kind not in {"quota_terminal", "capacity", "capacity_retryable"}:
            return False
        auth = entry.get("auth_identity_hash")
        run = entry.get("last_worker_run_id")
        failed_at = entry.get("last_failure_at")
        # A timestamp or generation alone is not an incident identity. Only
        # an exact durable clearance can retire this old account/run failure.
        if not auth or not run or not failed_at:
            return False
        return any(
            isinstance(clearance, dict)
            and clearance.get("auth_identity_hash") == auth
            and clearance.get("worker_run_id") == run
            and clearance.get("cleared_paused_at") == failed_at
            for clearance in (cleared_pauses or {}).values()
        )

    def supersedes_auth_epoch(candidate: dict[str, Any], previous: dict[str, Any]) -> bool:
        epochs = candidate.get("superseded_auth_epochs")
        if not isinstance(epochs, list) or candidate.get("state") not in {"recovering", "healthy"}:
            return False
        if not candidate.get("auth_identity_hash") or candidate.get("auth_identity_hash") == previous.get("auth_identity_hash"):
            return False
        if int(candidate.get("generation", 0) or 0) <= int(previous.get("generation", 0) or 0):
            return False
        previous_epoch = {key: previous.get(key) for key in (
            "auth_identity_hash", "generation", "last_probe_at", "last_failure_at", "last_worker_run_id"
        )}
        return previous_epoch in epochs

    for pool_id in set(disk_p.keys()) | set(mem_p.keys()):
        d_entry = disk_p.get(pool_id) if isinstance(disk_p.get(pool_id), dict) else None
        m_entry = mem_p.get(pool_id) if isinstance(mem_p.get(pool_id), dict) else None

        if d_entry and not m_entry:
            merged_pools[pool_id] = deepcopy(d_entry)
            continue
        if m_entry and not d_entry:
            merged_pools[pool_id] = deepcopy(m_entry)
            continue
        if d_entry and m_entry:
            d_cleared = cleared_cooldown(d_entry)
            m_cleared = cleared_cooldown(m_entry)
            if supersedes_auth_epoch(m_entry, d_entry):
                merged_pools[pool_id] = deepcopy(m_entry)
                continue
            if supersedes_auth_epoch(d_entry, m_entry):
                merged_pools[pool_id] = deepcopy(d_entry)
                continue
            if d_cleared != m_cleared:
                previous, candidate = (d_entry, m_entry) if d_cleared else (m_entry, d_entry)
                # A pause expiry is not a successful canary. Retiring its
                # cooldown requires an actual successor incident/recovery,
                # never a healthy snapshot taken before that failure.
                candidate_failure = str(candidate.get("last_failure_at") or "")
                successor_generation = int(candidate.get("generation", 0) or 0) > int(previous.get("generation", 0) or 0)
                if (
                    candidate_failure
                    and candidate_failure >= str(previous.get("last_failure_at") or "")
                    and (candidate.get("state") == "cooldown" or successor_generation)
                ):
                    merged_pools[pool_id] = deepcopy(candidate)
                    continue
            d_fail = str(d_entry.get("last_failure_at") or "")
            m_fail = str(m_entry.get("last_failure_at") or "")
            d_state = str(d_entry.get("state") or "").lower()
            m_state = str(m_entry.get("state") or "").lower()
            d_gen = int(d_entry.get("generation", 0) or 0)
            m_gen = int(m_entry.get("generation", 0) or 0)
            d_rec = str(d_entry.get("last_recovered_at") or "")
            m_rec = str(m_entry.get("last_recovered_at") or "")
            d_probe = str(d_entry.get("last_probe_at") or "")
            m_probe = str(m_entry.get("last_probe_at") or "")
            d_latest_rec = max(d_rec, d_probe)
            m_latest_rec = max(m_rec, m_probe)

            d_run = str(d_entry.get("last_worker_run_id") or "")
            m_run = str(m_entry.get("last_worker_run_id") or "")
            d_auth = str(d_entry.get("auth_identity_hash") or "")
            m_auth = str(m_entry.get("auth_identity_hash") or "")

            # 1. Compare failure epochs: a newer genuine failure must always survive stale recovery / older cooldown
            if d_fail and m_fail and d_fail != m_fail:
                if d_fail > m_fail:
                    if d_state == "cooldown":
                        merged_pools[pool_id] = deepcopy(d_entry)
                        continue
                    elif m_state == "cooldown":
                        merged_pools[pool_id] = deepcopy(d_entry)
                        continue
                    elif d_state in {"recovering", "healthy"}:
                        merged_pools[pool_id] = deepcopy(d_entry)
                        continue
                elif m_fail > d_fail:
                    if m_state == "cooldown":
                        merged_pools[pool_id] = deepcopy(m_entry)
                        continue
                    elif d_state == "cooldown":
                        merged_pools[pool_id] = deepcopy(m_entry)
                        continue
                    elif m_state in {"recovering", "healthy"}:
                        merged_pools[pool_id] = deepcopy(m_entry)
                        continue
            elif d_fail and not m_fail:
                if d_state == "cooldown":
                    if not m_latest_rec or d_fail > m_latest_rec:
                        merged_pools[pool_id] = deepcopy(d_entry)
                        continue
                    else:
                        merged_pools[pool_id] = deepcopy(m_entry)
                        continue
            elif m_fail and not d_fail:
                if m_state == "cooldown":
                    if not d_latest_rec or m_fail > d_latest_rec:
                        merged_pools[pool_id] = deepcopy(m_entry)
                        continue
                    else:
                        merged_pools[pool_id] = deepcopy(d_entry)
                        continue

            # 2. Check if a new failure happened AFTER a previous recovery
            if d_state == "cooldown" and d_fail:
                if m_latest_rec and d_fail > m_latest_rec:
                    merged_pools[pool_id] = deepcopy(d_entry)
                    continue
            if m_state == "cooldown" and m_fail:
                if d_latest_rec and m_fail > d_latest_rec:
                    merged_pools[pool_id] = deepcopy(m_entry)
                    continue

            # 3. Same failure timestamp / epoch (d_fail == m_fail)
            # Distinct failure runs must remain distinct even if timestamps match
            if d_fail == m_fail and d_fail:
                distinct_failures = (
                    (bool(d_run) and bool(m_run) and d_run != m_run)
                    or (bool(d_auth) and bool(m_auth) and d_auth != m_auth)
                )
                if distinct_failures:
                    if d_state == "cooldown" and m_state != "cooldown":
                        merged_pools[pool_id] = deepcopy(d_entry)
                        continue
                    elif m_state == "cooldown" and d_state != "cooldown":
                        merged_pools[pool_id] = deepcopy(m_entry)
                        continue
                    elif d_state == "cooldown" and m_state == "cooldown":
                        if d_gen > m_gen:
                            merged_pools[pool_id] = deepcopy(d_entry)
                            continue
                        elif m_gen > d_gen:
                            merged_pools[pool_id] = deepcopy(m_entry)
                            continue
                        else:
                            merged_pools[pool_id] = deepcopy(m_entry)
                            continue
                else:
                    if d_state == "cooldown" and m_state in {"recovering", "healthy"}:
                        if m_latest_rec >= d_fail:
                            merged_pools[pool_id] = deepcopy(m_entry)
                            continue
                    elif m_state == "cooldown" and d_state in {"recovering", "healthy"}:
                        if d_latest_rec >= m_fail:
                            merged_pools[pool_id] = deepcopy(d_entry)
                            continue

            # 4. Compare generation / recovery / probe
            if d_gen > m_gen:
                merged_pools[pool_id] = deepcopy(d_entry)
            elif m_gen > d_gen:
                merged_pools[pool_id] = deepcopy(m_entry)
            else:
                if d_rec and m_rec:
                    if d_rec > m_rec:
                        merged_pools[pool_id] = deepcopy(d_entry)
                    elif m_rec > d_rec:
                        merged_pools[pool_id] = deepcopy(m_entry)
                    else:
                        merged_pools[pool_id] = deepcopy(m_entry)
                elif d_rec and not m_rec:
                    if d_state == "healthy":
                        merged_pools[pool_id] = deepcopy(d_entry)
                    else:
                        merged_pools[pool_id] = deepcopy(m_entry)
                elif m_rec and not d_rec:
                    if m_state == "healthy":
                        merged_pools[pool_id] = deepcopy(m_entry)
                    else:
                        merged_pools[pool_id] = deepcopy(d_entry)
                elif d_probe and m_probe:
                    if d_probe > m_probe:
                        merged_pools[pool_id] = deepcopy(d_entry)
                    elif m_probe > d_probe:
                        merged_pools[pool_id] = deepcopy(m_entry)
                    else:
                        merged_pools[pool_id] = deepcopy(m_entry)
                elif d_probe and not m_probe:
                    merged_pools[pool_id] = deepcopy(d_entry)
                elif m_probe and not d_probe:
                    merged_pools[pool_id] = deepcopy(m_entry)
                else:
                    merged_entry = deepcopy(d_entry)
                    merged_entry.update(deepcopy(m_entry))
                    merged_pools[pool_id] = merged_entry

    return merged_pools


def _merge_by_read_base(
    base: dict[str, Any],
    disk: dict[str, Any],
    mem: dict[str, Any],
    *,
    changed_at: str = "sealed_at",
    version: Callable[[Any], Any] = lambda record: record,
) -> dict[str, Any]:
    """Merge per card against what this writer read: only a real change counts.

    A writer that did not touch a record has nothing to say about it, so its save
    neither restores one that was replaced or cleared since nor drops a new one.
    ``base`` holds what ``version`` returned for each record when it was read.
    """
    merged: dict[str, Any] = {}
    for task_id in {**disk, **mem}:
        read, theirs, ours = base.get(task_id), disk.get(task_id), mem.get(task_id)
        if version(ours) == read:
            record = theirs
        elif version(theirs) == read:
            record = ours
        elif ours and theirs:
            our_time, their_time = _proven_time(ours.get(changed_at)), _proven_time(theirs.get(changed_at))
            record = ours if our_time and their_time and our_time > their_time else theirs
        else:
            # One side cleared the old record, the other wrote a new one.
            record = theirs or ours
        if record:
            merged[task_id] = deepcopy(record)
    return merged


def _lease_version(lease: Any) -> Any:
    """A worktree lease without the observation a poll may add to it later."""
    if not isinstance(lease, dict):
        return lease
    return {key: value for key, value in lease.items() if key != REMOTE_BRANCH_OBSERVED_FIELD}


def _same_lease_generation(first: Any, second: Any) -> bool:
    """True only when both records name the same lease allocation generation."""
    if not isinstance(first, dict) or not isinstance(second, dict):
        return False
    first_id = first.get(LEASE_ALLOCATION_ID_FIELD)
    second_id = second.get(LEASE_ALLOCATION_ID_FIELD)
    if (
        not isinstance(first_id, str)
        or not first_id.strip()
        or not isinstance(second_id, str)
        or first_id != second_id
    ):
        return False
    return _lease_version(first) == _lease_version(second)


def _lease_versions(leases: Any) -> dict[str, Any]:
    return {task_id: _lease_version(lease) for task_id, lease in leases.items()} if isinstance(leases, dict) else {}


def _merge_worktree_leases(base: dict[str, Any] | None, disk: Any, mem: Any) -> dict[str, Any]:
    """Merge worktree leases, keeping what any writer saw published under each.

    That a branch was on origin stays true for its lease however old the snapshot
    is that gets saved next. It is a fact about that one lease generation, which
    is recognised by its ``lease_allocation_id`` together with everything its
    allocation recorded: another task does not inherit it, and neither does a
    later lease of the same task, even one made for the same event in the same
    second with identical fields. Without a ``base`` the writer's own leases
    stand, retaining only observations belonging to the exact same generation.
    """
    disk = {task_id: lease for task_id, lease in disk.items() if isinstance(lease, dict)} if isinstance(disk, dict) else {}
    mem = {task_id: lease for task_id, lease in mem.items() if isinstance(lease, dict)} if isinstance(mem, dict) else {}
    if base is None:
        merged = {task_id: deepcopy(lease) for task_id, lease in mem.items()}
    else:
        merged = _merge_by_read_base(base, disk, mem, changed_at="last_used_at", version=_lease_version)
    for task_id, lease in merged.items():
        seen = [
            other[REMOTE_BRANCH_OBSERVED_FIELD]
            for other in (disk.get(task_id), mem.get(task_id))
            if other
            and other.get(REMOTE_BRANCH_OBSERVED_FIELD)
            and _same_lease_generation(other, lease)
        ]
        if seen:
            lease[REMOTE_BRANCH_OBSERVED_FIELD] = min(seen, key=str)
    return merged


SAFE_MODE_FIELDS = ("safe_mode_until", "safe_mode_reason", "safe_mode_started_at", "safe_mode_start_id")


def _merge_revisioned_section(
    disk_state: dict[str, Any],
    merged: dict[str, Any],
    section_key: str,
    revision_key: str,
) -> None:
    """Keep the durable section unless the in-memory copy carries a strictly newer revision."""
    disk_section = disk_state.get(section_key)
    mem_section = merged.get(section_key)
    if isinstance(disk_section, dict):
        disk_revision = _nonnegative_cursor_revision(disk_section.get(revision_key, 0))
        mem_revision = (
            _nonnegative_cursor_revision(mem_section.get(revision_key, 0))
            if isinstance(mem_section, dict)
            else 0
        )
        if not isinstance(mem_section, dict) or disk_revision >= mem_revision:
            merged[section_key] = deepcopy(disk_section)


def current_boot_id() -> str | None:
    """What the kernel calls the time since the host booted, or None: a start in clock ticks names a process only in it."""
    try:
        return BOOT_ID_PATH.read_text(encoding="ascii").strip() or None
    except (OSError, ValueError):
        return None


def supervisor_process_record(pid: int, started: int | None) -> dict[str, Any]:
    """What a supervisor records of itself: the process ``pid`` of this boot that began at ``started``."""
    return {"pid": pid, "process": {"pid": pid, "started": started, "boot_id": current_boot_id()}}


def supervisor_process(supervisor_state: dict[str, Any]) -> tuple[Any, Any, Any]:
    """The pid of the process that recorded ``supervisor_state``, when it started and in which boot: together its name.

    The start is ``common.process_started``. It and the boot are None if they
    were not recorded, and count only beside their own pid: an older version
    leaves those of its predecessor.
    """
    pid, process = supervisor_state.get("pid"), supervisor_state.get("process")
    named = process if isinstance(process, dict) and process.get("pid") == pid else {}
    return pid, named.get("started"), named.get("boot_id")


def is_supervisor_record_of(recorded: dict[str, Any], writer: dict[str, Any]) -> bool:
    """Whether ``recorded`` is from the process that ``writer`` names, as far as it says from which."""
    pid, started, boot_id = supervisor_process(recorded)
    writer_pid, writer_started, writer_boot_id = supervisor_process(writer)
    return (
        pid == writer_pid
        and started in (None, writer_started)
        and (boot_id == writer_boot_id or None in (boot_id, writer_boot_id))
    )


def is_proven_supervisor_record_of(recorded: dict[str, Any], writer: dict[str, Any]) -> bool:
    """Whether ``recorded`` says in full that it is from the process that ``writer`` names."""
    process = supervisor_process(recorded)
    return None not in process and process == supervisor_process(writer)


def loop_position(supervisor_state: dict[str, Any]) -> tuple[int, int]:
    """How far a supervisor process has got: the loop it started last and the one it finished last."""
    return (
        normalize_loop_seq(supervisor_state.get("last_loop_seq")),
        normalize_loop_seq(supervisor_state.get("last_finished_loop_seq")),
    )


def _merge_supervisor_state(
    base_sup: dict[str, Any] | None,
    disk_sup: dict[str, Any],
    mem_sup: dict[str, Any],
) -> dict[str, Any]:
    """The supervisor record after a save: only the process that recorded it may change it, and only forward.

    Neither the owner nor the order of two records is told from the wall clock,
    which has whole seconds and can be set back.
    """
    if isinstance(base_sup, dict) and mem_sup == base_sup:
        # Auxiliary writers (watcher, --clear-provider-pause) did not touch supervisor.
        return deepcopy(disk_sup)
    if disk_sup.get("pid") is None:
        return deepcopy(mem_sup)
    if not is_supervisor_record_of(disk_sup, mem_sup):
        return deepcopy(disk_sup)
    if mem_sup.get("lifecycle") != "stopping" and (
        disk_sup.get("lifecycle") == "stopping" or loop_position(disk_sup) > loop_position(mem_sup)
    ):
        return deepcopy(disk_sup)
    merged_sup = deepcopy(mem_sup)
    disk_hb, mem_hb = _proven_time(disk_sup.get("last_heartbeat_at")), _proven_time(mem_sup.get("last_heartbeat_at"))
    if disk_hb is not None and (mem_hb is None or disk_hb > mem_hb):
        merged_sup["last_heartbeat_at"] = disk_sup["last_heartbeat_at"]
    return merged_sup


def merge_runtime_states(
    disk_state: dict[str, Any],
    in_mem_state: dict[str, Any],
    *,
    enters_safe_mode: bool = False,
    takes_over: bool = False,
) -> dict[str, Any]:
    if not isinstance(disk_state, dict):
        return migrate_state(in_mem_state)
    disk_state = migrate_state(disk_state)
    if enters_safe_mode:
        # The watchdog owns these fields and nothing else. What its snapshot says
        # of all the rest was read before it judged, and may be out of date.
        decided = in_mem_state["watchdog"]
        disk_state["watchdog"].update({name: decided.get(name) for name in (*SAFE_MODE_FIELDS, "last_decision")})
        return disk_state
    merged = migrate_state(in_mem_state)

    # The singleton loop owns the round-robin cursor and task-reality PR
    # rotation cursor. Monotonic revisions prevent older snapshots from rolling
    # scheduling or PR-probe fairness backward. Timestamps are informational.
    _merge_revisioned_section(disk_state, merged, "ready_dispatcher", "dispatch_cursor_revision")
    _merge_revisioned_section(disk_state, merged, "task_reality", "pr_cursor_revision")

    # Only the watchdog enters safe mode or takes it back. Everyone else saves
    # what they read earlier, which may be neither: a safe mode withdrawn since
    # would return, and one entered since would be lost.
    merged["watchdog"].update({name: disk_state["watchdog"].get(name) for name in SAFE_MODE_FIELDS})

    read_base = in_mem_state.get(READ_BASE_KEY) or {}
    # Who has just taken the singleton lock replaces the record of its predecessor.
    if not takes_over:
        raw_base_sup = read_base.get("supervisor")
        base_sup = migrate_state({"supervisor": raw_base_sup})["supervisor"] if isinstance(raw_base_sup, dict) else None
        merged["supervisor"] = _merge_supervisor_state(base_sup, disk_state["supervisor"], merged["supervisor"])
    mem_blocks = merged["worker_worktrees"]["handoff_blocks"]
    mem_leases = merged["worker_worktrees"]["leases"]
    merged["worker_worktrees"]["leases"] = _merge_worktree_leases(
        read_base.get("leases"),
        disk_state["worker_worktrees"]["leases"],
        mem_leases,
    )
    merged["worker_worktrees"]["handoff_blocks"] = _merge_by_read_base(
        read_base.get("handoff_blocks") or {},
        disk_state["worker_worktrees"]["handoff_blocks"],
        mem_blocks,
    )

    read_as_open = set(read_base.get("open_workers") or ())
    # A record this writer left as it read it says nothing against what was
    # written since: the record on disk stands, whole.
    read_workers = read_base.get("workers") if isinstance(read_base.get("workers"), dict) else {}
    read_events = read_base.get("queue_events") if isinstance(read_base.get("queue_events"), dict) else {}
    disk_workers = disk_state.get("workers", {})
    if isinstance(disk_workers, dict):
        in_mem_workers = merged.setdefault("workers", {})
        for run_id, disk_worker in disk_workers.items():
            if not isinstance(disk_worker, dict):
                continue
            if run_id not in in_mem_workers:
                # A concurrent writer may have created and even finalized the
                # run after this writer loaded state. Preserve the whole record;
                # normal pruning owns history retention.
                in_mem_workers[run_id] = deepcopy(disk_worker)
                if (
                    run_id in read_as_open
                    and disk_worker.get("status") in ACTIVE_WORKER_STATUSES
                    and not _worker_writers_are_alive(disk_worker)
                ):
                    # This writer read it as well and reaped it. It is history
                    # now; restored as active it would be reaped on every loop.
                    # A wrapper can be reaped before its child exits, though, and
                    # until then the run still occupies its slot.
                    in_mem_workers[run_id]["status"] = "superseded"
            elif read_workers.get(run_id) == _record_digest(in_mem_workers[run_id]):
                in_mem_workers[run_id] = deepcopy(disk_worker)
            else:
                in_mem_workers[run_id] = _merge_worker_record(
                    disk_worker,
                    in_mem_workers[run_id],
                )

    disk_events = (disk_state.get("queue") or {}).get("events")
    if isinstance(disk_events, dict):
        mem_queue = merged.setdefault("queue", {})
        mem_events = mem_queue.setdefault("events", {})
        for evt_id, disk_evt in disk_events.items():
            if not isinstance(disk_evt, dict):
                continue
            if evt_id not in mem_events or read_events.get(evt_id) == _record_digest(mem_events[evt_id]):
                mem_events[evt_id] = deepcopy(disk_evt)
            else:
                mem_events[evt_id] = _merge_queue_record(
                    disk_evt,
                    mem_events[evt_id],
                )

    disk_guardrails = disk_state.get("provider_guardrails", {})
    mem_guardrails = merged.get("provider_guardrails", {})
    if isinstance(disk_guardrails, dict) or isinstance(mem_guardrails, dict):
        merged["provider_guardrails"] = _merge_provider_guardrails(
            disk_guardrails if isinstance(disk_guardrails, dict) else {},
            mem_guardrails if isinstance(mem_guardrails, dict) else {},
        )

    disk_pools = disk_state.get("account_pool_runtime", {})
    mem_pools = merged.get("account_pool_runtime", {})
    if isinstance(disk_pools, dict) or isinstance(mem_pools, dict):
        merged["account_pool_runtime"] = _merge_account_pool_runtime(
            disk_pools if isinstance(disk_pools, dict) else {},
            mem_pools if isinstance(mem_pools, dict) else {},
            (merged.get("provider_guardrails") or {}).get("cleared_pauses"),
        )

    if "task_reality" in merged:
        in_mem_state["task_reality"] = merged["task_reality"]
    if "supervisor" in merged:
        in_mem_state["supervisor"] = merged["supervisor"]
    if "workers" in merged:
        in_mem_state["workers"] = merged["workers"]
    if "queue" in merged:
        in_mem_state["queue"] = merged["queue"]
    if "provider_guardrails" in merged:
        in_mem_state["provider_guardrails"] = merged["provider_guardrails"]
    if "account_pool_runtime" in merged:
        in_mem_state["account_pool_runtime"] = merged["account_pool_runtime"]

    return merged


@contextmanager
def runtime_state_transaction_lock(state_path: Path):
    """Serialize the complete state read/merge/write transaction across processes."""
    lock_path = state_path.with_name(f"{state_path.name}.lock")
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    with lock_path.open("a+", encoding="utf-8") as lock_handle:
        fcntl.flock(lock_handle.fileno(), fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(lock_handle.fileno(), fcntl.LOCK_UN)


def _replace_file(path: Path, text: str) -> None:
    """Put ``text`` in place of ``path`` at once, or leave ``path`` as it is and nothing beside it."""
    path.parent.mkdir(parents=True, exist_ok=True)
    handle = tempfile.NamedTemporaryFile("w", encoding="utf-8", dir=path.parent, delete=False)
    try:
        handle.write(text)
        handle.flush()
        os.fsync(handle.fileno())
        handle.close()
        os.replace(handle.name, path)
    except BaseException:
        # Whatever goes wrong here as well must not take the place of the failure itself.
        with suppress(OSError):
            handle.close()
        with suppress(OSError):
            os.unlink(handle.name)
        raise


def write_runtime_state(path: Path, state: dict[str, Any]) -> None:
    """Write the whole runtime state, for a caller that holds its transaction lock."""
    _replace_file(path, json.dumps(state, indent=2, ensure_ascii=False) + "\n")


def save_runtime_state(
    config: dict[str, Any], state: dict[str, Any], *, enters_safe_mode: bool = False, takes_over: bool = False,
    refusal: Callable[[], str | None] | None = None,
) -> str | None:
    """Merge ``state`` into the state on disk, under its lock.

    ``takes_over`` is for the supervisor that has just taken the singleton lock.
    ``refusal`` is asked once the lock is held, when no other writer can change
    the file any more. If it names a reason, nothing is written and that is returned.
    """
    path = config_path(config, "state_file")
    publish_spec = state.pop(PUBLISH_HEARTBEAT_CLOCK_KEY, None)
    publish_clock = publish_spec.get("clock") if isinstance(publish_spec, dict) else publish_spec
    publish_receipt = publish_spec.get("receipt") if isinstance(publish_spec, dict) else None
    intended_sup = state.get("supervisor") if isinstance(state.get("supervisor"), dict) else {}
    intended_pid = intended_sup.get("pid")
    intended_lifecycle = intended_sup.get("lifecycle")
    intended_loop_started_at = intended_sup.get("last_loop_started_at")
    intended_loop_seq = normalize_loop_seq(intended_sup.get("last_loop_seq", 0))
    with runtime_state_transaction_lock(path):
        if refusal is not None and (refused := refusal()) is not None:
            return refused
        disk_state = load_json(path, default={})
        if disk_state and isinstance(disk_state, dict):
            merged = merge_runtime_states(
                disk_state, state, enters_safe_mode=enters_safe_mode, takes_over=takes_over
            )
        else:
            merged = migrate_state(state)

        # The append-only event queue is the authority for which queue event
        # ids still exist.  ``merge_runtime_states`` must preserve records
        # created by a concurrent writer, but its union semantics cannot tell a
        # concurrent addition from an event deliberately pruned from the
        # canonical queue.  Re-filter after the locked merge so a stale disk
        # snapshot cannot resurrect a deleted ``started`` lease forever.  A
        # concurrently appended event remains present because it is read from
        # the canonical queue at the latest point in the transaction.
        try:
            queued_events = load_event_queue(config)
        except KeyError:
            queued_events = None
        pending_approval_runs = _pending_approval_run_ids(config)
        evidence = _current_handoff_evidence(config, merged, pending_approval_runs)
        # Entering safe mode leaves the workers and the queue as they are on disk.
        if queued_events is not None and not enters_safe_mode:
            _rebuild_queue_records(merged, queued_events)
            # Re-apply the same authoritative-anchor pruning after the locked
            # union.  Otherwise a stale record present only on disk can be
            # reintroduced between `load_runtime_state` and this save.
            prune_orphaned_active_workers(
                merged, pending_approval_runs=pending_approval_runs, evidence=evidence
            )

        if not enters_safe_mode:
            compact_worker_history(
                merged,
                int(config.get("supervisor", {}).get("max_worker_history", 200)),
                evidence=evidence,
            )

        persisted = migrate_state(merged)
        published_heartbeat: str | None = None
        if callable(publish_clock) and not enters_safe_mode:
            persisted_sup = persisted.get("supervisor")
            if (
                isinstance(persisted_sup, dict)
                and intended_pid == os.getpid()
                and is_supervisor_record_of(persisted_sup, intended_sup)
                and persisted_sup.get("lifecycle") == intended_lifecycle
                and persisted_sup.get("last_loop_started_at") == intended_loop_started_at
                and normalize_loop_seq(persisted_sup.get("last_loop_seq", 0)) == intended_loop_seq
            ):
                published_at = str(publish_clock())
                persisted_sup["last_heartbeat_at"] = published_at
                published_heartbeat = published_at
        write_runtime_state(path, persisted)
        if published_heartbeat is not None and isinstance(publish_receipt, dict):
            publish_receipt["published"] = True
            publish_receipt["written_at"] = published_heartbeat
            publish_receipt["visible_at"] = published_heartbeat
            visible_at = str(publish_clock())
            published_dt = _proven_time(published_heartbeat)
            visible_dt = _proven_time(visible_at)
            if published_dt is not None and (visible_dt is None or published_dt > visible_dt):
                visible_at = published_heartbeat
            publish_receipt["visible_at"] = visible_at

    # Keep the caller's live view aligned with concurrent data incorporated
    # under the transaction lock.
    state.clear()
    state.update(deepcopy(persisted))
    _remember_read_base(state, evidence)
    return None


EVENT_QUEUE_READ_ATTEMPTS = 10
EVENT_QUEUE_READ_BYTES = 1 << 16


def load_event_queue(config: dict[str, Any], *, deadline: float | None = None) -> list[dict[str, Any]]:
    """Every event on the queue, by the one set of rules all its readers share.

    A row ends at a line break in the file and nowhere else: the writer leaves
    U+2028, U+2029 and U+0085 as they are inside a string, so ``str.splitlines``
    would cut a valid row in two. A row that does not parse may still be being
    written, and is read again a few times before its error is raised.

    ``deadline`` is a ``time.monotonic`` value that opening, reading, decoding,
    parsing and waiting share, also while one of them does not return
    (``call_before``). Whatever is known once it is reached comes too late: this
    raises ``TimeoutError`` instead of returning rows, an empty queue or the
    error of a row. Until then the outcome is what it would be without one.

    With one, the rows are those of the file that is under the path when they are
    handed over: one that ``replace_event_queue`` put away while it was read is
    given up for the new one. A read that did not come back stands in the way of
    others of the same file only, and while that is still being waited for, its
    number is not given to another.
    """
    path = config_path(config, "event_queue")
    if deadline is None:
        return _read_event_queue(path, None)
    while True:
        generation = call_before(deadline, lambda: _file_generation(path), name=("event queue file", str(path)))
        rows = call_before(
            deadline,
            lambda generation=generation: _read_event_queue(path, deadline, generation),
            name=("event queue", str(path), generation),
        )
        if rows is not None:
            return rows


def _file_generation(path: Path) -> tuple[int, int] | None:
    """Which file is under ``path`` now, None when there is none."""
    try:
        found = path.stat()
    except (FileNotFoundError, NotADirectoryError):
        return None
    return found.st_dev, found.st_ino


def event_queue_file_state(config: dict[str, Any], *, deadline: float) -> tuple[int, ...] | None:
    """What tells the queue file that is under its path now from any other state of it; None when there is none.

    Read before the rows and equal when they are used, it says that they still are
    the queue. The number of a file that was put away may be given to a later one,
    so its size and its last change count too. TimeoutError once ``deadline`` is reached.
    """
    path = config_path(config, "event_queue")

    def look() -> tuple[int, ...] | None:
        try:
            found = path.stat()
        except (FileNotFoundError, NotADirectoryError):
            return None
        return found.st_dev, found.st_ino, found.st_size, found.st_ctime_ns

    return call_before(deadline, look, name=("event queue file", str(path)))


def _read_event_queue(
    path: Path, deadline: float | None, generation: tuple[int, int] | None = None
) -> list[dict[str, Any]] | None:
    """``load_event_queue`` itself. It reads in pieces and looks at the clock, so that one left behind ends soon.

    With a deadline it returns None once the file is no longer the one of
    ``generation``. The file stays open until then, so that its number is its own.
    """

    def check_deadline() -> None:
        if deadline is not None and time.monotonic() >= deadline:
            raise TimeoutError("event queue read deadline exceeded")

    def read_rows() -> list[dict[str, Any]] | None:
        pieces: list[bytes] = []
        with path.open("rb", buffering=0) as handle:
            opened = os.fstat(handle.fileno())
            if deadline is not None and (opened.st_dev, opened.st_ino) != generation:
                return None
            while piece := handle.read(EVENT_QUEUE_READ_BYTES):
                check_deadline()
                pieces.append(piece)
            check_deadline()
            text = b"".join(pieces).decode("utf-8").replace("\r\n", "\n").replace("\r", "\n")
            rows: list[dict[str, Any]] = []
            for raw_line in text.split("\n"):
                check_deadline()
                if line := raw_line.strip():
                    rows.append(json.loads(line))
            return rows if deadline is None or _file_generation(path) == generation else None

    for attempt in range(1, EVENT_QUEUE_READ_ATTEMPTS + 1):
        check_deadline()
        try:
            rows = read_rows()
        except (FileNotFoundError, NotADirectoryError):
            rows = [] if deadline is None or _file_generation(path) == generation is None else None
        except json.JSONDecodeError:
            check_deadline()
            if attempt == EVENT_QUEUE_READ_ATTEMPTS:
                raise
            pause = 0.05 * attempt
            time.sleep(pause if deadline is None else max(0.0, min(pause, deadline - time.monotonic())))
            continue
        check_deadline()
        return rows
    raise AssertionError("unreachable: the last attempt returns or raises")


EVENT_REQUIRED_FIELDS = ("target_agent", "provider", "reason", "message")


@contextmanager
def event_queue_transaction_lock(queue_path: Path):
    lock_path = queue_path.with_name(f"{queue_path.name}.lock")
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    with lock_path.open("a+", encoding="utf-8") as lock_handle:
        fcntl.flock(lock_handle.fileno(), fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(lock_handle.fileno(), fcntl.LOCK_UN)


def _event_id_timestamp(event_id: str) -> str | None:
    match = _EVENT_ID_TS_RE.match(event_id)
    if not match:
        return None
    try:
        parsed = datetime.strptime(match.group(1), "%Y%m%dT%H%M%SZ").replace(tzinfo=UTC)
    except ValueError:
        return None
    return parsed.isoformat().replace("+00:00", "Z")


def _normalize_event(event: dict[str, Any]) -> dict[str, Any]:
    """Validate and complete the only event envelope accepted by the queue."""
    if not isinstance(event, dict):
        raise TypeError("queue event must be an object")
    payload = deepcopy(event)
    for field in EVENT_REQUIRED_FIELDS:
        value = payload.get(field)
        if not isinstance(value, str) or not value.strip():
            raise ValueError(f"queue event field {field} must be a non-empty string")
        payload[field] = value.strip()
    payload["event_id"] = str(payload.get("event_id") or new_runtime_id("evt")).strip()
    raw_created_at = str(payload.get("created_at") or "").strip()
    payload["created_at"] = raw_created_at or _event_id_timestamp(payload["event_id"]) or utc_now()
    for field in ("context_files", "target_files"):
        value = payload.get(field)
        if value is None:
            payload[field] = []
        elif not isinstance(value, list):
            raise TypeError(f"queue event {field} must be a list")
    metadata = payload.get("metadata")
    if metadata is None:
        payload["metadata"] = {}
    elif not isinstance(metadata, dict):
        raise TypeError("queue event metadata must be an object")
    return payload


def enqueue_event(config: dict[str, Any], event: dict[str, Any]) -> dict[str, Any]:
    """Normalize and append one delivery event under the queue transaction lock."""
    payload = _normalize_event(event)
    path = config_path(config, "event_queue")
    with event_queue_transaction_lock(path):
        append_jsonl(path, payload)
    return payload


def replace_event_queue(
    config: dict[str, Any],
    *,
    original_events: list[dict[str, Any]],
    retained_events: list[dict[str, Any]],
) -> None:
    """Atomically compact a queue snapshot without dropping later appends."""
    path = config_path(config, "event_queue")
    original_ids = {str(event.get("event_id") or "") for event in original_events}
    retained_ids = {str(event.get("event_id") or "") for event in retained_events}
    with event_queue_transaction_lock(path):
        current_events = load_event_queue(config)
        concurrent_events = [
            event
            for event in current_events
            if str(event.get("event_id") or "") not in original_ids
            and str(event.get("event_id") or "") not in retained_ids
        ]
        payload = [*retained_events, *concurrent_events]
        _replace_file(path, "".join(f"{json.dumps(event, ensure_ascii=False)}\n" for event in payload))


def queue_event_record(state: dict[str, Any], event_id: str) -> dict[str, Any]:
    queue = state.setdefault("queue", {})
    events = queue.setdefault("events", {})
    record = events.setdefault(event_id, {"attempt_count": 0, "status": "queued"})
    return record


def default_approval_state() -> dict[str, Any]:
    return {
        "version": 2,
        "updated_at": None,
        "pending": [],
        "history": [],
    }


def _normalize_approval_item(item: dict[str, Any]) -> dict[str, Any]:
    normalized = deepcopy(item)
    tool_input = normalized.get("tool_input")
    signature = str(normalized.get("tool_input_signature") or "").strip()
    preview = str(normalized.get("tool_input_preview") or "").strip()
    if not signature:
        signature = approval_tool_input_signature(tool_input if tool_input is not None else {})
    if not preview and tool_input is not None:
        preview = approval_tool_input_preview(tool_input)
    normalized["tool_input_signature"] = signature
    normalized["tool_input_preview"] = preview
    normalized.pop("tool_input", None)
    normalized.pop("request_payload", None)
    normalized.pop("broker_decision", None)
    normalized.pop("permission_payload", None)
    return normalized


def load_approval_state(config: dict[str, Any]) -> dict[str, Any]:
    raw = load_json(config_path(config, "approval_queue"), default=default_approval_state())
    state = deepcopy(default_approval_state())
    if isinstance(raw, dict):
        state.update(raw)
    state.setdefault("pending", [])
    state.setdefault("history", [])
    state["pending"] = [_normalize_approval_item(item) for item in state["pending"] if isinstance(item, dict)]
    state["history"] = [_normalize_approval_item(item) for item in state["history"] if isinstance(item, dict)]
    state["version"] = 2
    return state


def save_approval_state(config: dict[str, Any], state: dict[str, Any]) -> None:
    payload = deepcopy(state)
    payload["pending"] = [_normalize_approval_item(item) for item in payload.get("pending", []) if isinstance(item, dict)]
    payload["history"] = [_normalize_approval_item(item) for item in payload.get("history", []) if isinstance(item, dict)]
    payload["version"] = 2
    payload["updated_at"] = utc_now()
    write_json(config_path(config, "approval_queue"), payload)
