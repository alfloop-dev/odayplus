from __future__ import annotations

# ruff: noqa: F821

"""Worker lifecycle logic extracted from legacy supervisor."""

import hashlib
import json
import os
import subprocess
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import worker_workspace
from adapters.base import DeliveryRequest
from common import (
    isoformat_utc,
    parse_iso_timestamp,
)
from runtime_state import (
    HANDED_OFF_WORKER_STATUSES,
    TERMINAL_WORKER_STATUSES,
    queue_event_holders,
    queue_event_moved_from_worker,
    worker_queue_record,
)


def _supervisor_module():
    import supervisor
    return supervisor


def _sync_supervisor_scope() -> None:
    sv = _supervisor_module()
    excluded = {"_parse_iso_utc", "__name__", "__doc__", "__package__", "__loader__", "__spec__", "__file__", "__cached__", "__builtins__", "Any", "_supervisor_module", "_sync_supervisor_scope", "_entrypoint", "_sync_scope_guard"}
    module_exports = {"process_queue", "poll_workers"}
    # Skip only dunders. The four copies of this function used to disagree --
    # two skipped every `_`-prefixed name, two skipped only `__` -- so whether a
    # single-underscore helper resolved depended on which file asked. That is how
    # `_reset_queue_record_for_redispatch` came to be called in `process_queue`
    # while never being present in this module's globals: supervisor defines it,
    # and this module's rule filtered it out. Module-local names that must NOT be
    # replaced are listed in `excluded` by name rather than inferred from a prefix.
    g = globals()
    for key, value in sv.__dict__.items():
        if key in excluded or key in module_exports or key.startswith("__"):
            continue
        g[key] = value


def _entrypoint(func):
    def _sync_scope_guard(*args, **kwargs):
        _sync_supervisor_scope()
        return func(*args, **kwargs)
    return _sync_scope_guard


_parse_iso_utc = parse_iso_timestamp


_RUNNER_FAILURE_STATUSES = frozenset(
    {
        "failed",
        "error",
        "failure",
        "terminated",
        "cancelled",
        "canceled",
        "aborted",
        "stopped",
    }
)


def _runner_reports_failure(worker: dict[str, Any] | None) -> bool:
    """Return whether the runner marker says this process cannot continue.

    A worker lifecycle status is the supervisor's disposition, while the
    runner status is the process's own result.  The latter must win before the
    poller refreshes a lease: the wrapper can briefly remain alive after it
    publishes its failed marker.
    """
    if not isinstance(worker, dict):
        return False
    runner_status = str(worker.get("runner_status") or "").strip().lower()
    if runner_status in _RUNNER_FAILURE_STATUSES:
        return True
    if worker_was_terminated(worker):
        return True
    try:
        return int(worker.get("exit_code")) > 0
    except (TypeError, ValueError):
        return False


def _approval_is_unused(approval: dict[str, Any]) -> bool:
    """Return whether the queue still holds this allow open for its one use."""
    return bool(
        approval.get("decision") == "allow"
        and approval.get("resume_override_active")
        and not approval.get("resume_override_consumed_at")
    )


def _helper_worker_runtime_assignment_is_valid(
    config: dict[str, Any],
    worker: dict[str, Any],
    task_map: dict[str, dict[str, Any]],
    now: datetime,
) -> bool:
    """Return whether the worker still owns its bound helper claim.

    The claim and process leases are separate clocks, but a live helper may
    only use the process lease after its claim is bound to that exact run. An
    expired or missing claim is not an alternate assignment mechanism.
    """
    request = worker.get("request_snapshot")
    if not isinstance(request, dict) or str(request.get("reason") or "") != "helper_claim_dispatch":
        return False

    task_id = str(worker.get("task_id") or "")
    task = task_map.get(task_id)
    dispatched_task = worker_dispatch_task_snapshot(worker)
    task_id_field = (config.get("schema", {}) or {}).get("task_id_field", "id")
    if not isinstance(task, dict) or str(
        dispatched_task.get(task_id_field) or dispatched_task.get("id") or ""
    ) != task_id:
        return False

    task_status = str(task.get("status") or "").lower()
    owned_statuses = normalized_status_set(
        ready_dispatch_settings(config).get("owned_statuses"),
        ["in_progress", "todo"],
    )
    if task_status not in owned_statuses:
        return False

    schema = config.get("schema", {}) or {}
    owner_field = schema.get("assignee_field", "owner")
    reviewer_field = schema.get("reviewer_field", "reviewer")
    for field in (owner_field, reviewer_field):
        current_identity = normalize_agent_id(str(task.get(field) or ""))
        dispatched_identity = normalize_agent_id(
            str(dispatched_task.get(field) or dispatched_task.get("owner" if field == owner_field else "reviewer") or "")
        )
        if not current_identity or current_identity != dispatched_identity:
            return False

    dispatched_claim = dispatched_task.get("helper_execution_lease")
    if not isinstance(dispatched_claim, dict):
        return False
    current_claim = task.get("helper_execution_lease")
    if not isinstance(current_claim, dict):
        return False
    generation = dispatched_claim.get("generation")
    if generation is None:
        return False
    try:
        generation = int(generation)
    except (TypeError, ValueError):
        return False

    worker_agent = normalize_agent_id(
        display_name_for(config, worker_logical_dispatch_agent_id(config, worker))
    )
    dispatched_claim_owner = normalize_agent_id(str(dispatched_claim.get("claimed_by") or ""))
    if not worker_agent or worker_agent != dispatched_claim_owner:
        return False
    try:
        current_generation = int(current_claim.get("generation"))
    except (TypeError, ValueError):
        return False
    if current_generation != generation:
        return False
    if normalize_agent_id(str(current_claim.get("claimed_by") or "")) != worker_agent:
        return False

    runtime_lease_expires_at = _parse_iso_utc(str(worker.get("lease_expires_at") or ""))
    if runtime_lease_expires_at is None or now > runtime_lease_expires_at.astimezone(UTC):
        return False

    current_run_id = str(current_claim.get("run_id") or "").strip()
    if current_run_id != str(worker.get("run_id") or "").strip():
        return False
    runtime_settings = worker_runtime_settings(config)
    heartbeat_stale_after = max(
        60,
        int(runtime_settings.get("heartbeat_stale_seconds", 300))
        + int(runtime_settings.get("heartbeat_grace_seconds", 60)),
    )
    heartbeat_at = _parse_iso_utc(str(worker.get("last_heartbeat_at") or ""))
    if heartbeat_at is None:
        return False
    if (now - heartbeat_at.astimezone(UTC)).total_seconds() > heartbeat_stale_after:
        return False
    return True


def _helper_claim_dispatch_matches(
    config: dict[str, Any],
    worker: dict[str, Any],
    task: dict[str, Any] | None,
    *,
    require_owned_status: bool = True,
) -> bool:
    """Check task roles, generation, claimant, and run binding exactly."""
    if not isinstance(task, dict):
        return False
    request = worker.get("request_snapshot")
    if not isinstance(request, dict) or str(request.get("reason") or "") != "helper_claim_dispatch":
        return False
    dispatched_task = worker_dispatch_task_snapshot(worker)
    task_id = str(worker.get("task_id") or "").strip()
    task_id_field = (config.get("schema", {}) or {}).get("task_id_field", "id")
    if not task_id or str(
        dispatched_task.get(task_id_field) or dispatched_task.get("id") or ""
    ).strip() != task_id:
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

    if require_owned_status:
        task_status = str(task.get("status") or "").lower()
        owned_statuses = normalized_status_set(
            ready_dispatch_settings(config).get("owned_statuses"),
            ["in_progress", "todo"],
        )
        if task_status not in owned_statuses:
            return False
    dispatched_claim = dispatched_task.get("helper_execution_lease")
    current_claim = task.get("helper_execution_lease")
    if not isinstance(dispatched_claim, dict) or not isinstance(current_claim, dict):
        return False
    try:
        dispatched_generation = int(dispatched_claim.get("generation"))
        current_generation = int(current_claim.get("generation"))
    except (TypeError, ValueError):
        return False
    worker_agent = normalize_agent_id(
        display_name_for(config, worker_logical_dispatch_agent_id(config, worker))
    )
    return bool(
        worker_agent
        and normalize_agent_id(str(dispatched_claim.get("claimed_by") or "")) == worker_agent
        and normalize_agent_id(str(current_claim.get("claimed_by") or "")) == worker_agent
        and dispatched_generation == current_generation
        and str(current_claim.get("run_id") or "").strip() == str(worker.get("run_id") or "").strip()
    )


def _helper_claim_renewal_window_seconds(config: dict[str, Any], lease_seconds: int) -> int:
    poll_interval = float(config.get("supervisor", {}).get("poll_interval_seconds", 180) or 180)
    return max(60, min(max(60, lease_seconds // 2), int(max(60, poll_interval * 2))))


def _helper_claim_is_due_for_renewal(
    config: dict[str, Any],
    claim: dict[str, Any],
    now: datetime,
) -> bool:
    expires_at = _parse_iso_utc(str(claim.get("lease_expires_at") or ""))
    if expires_at is None:
        return True
    helper_settings = ready_dispatch_settings(config).get("helper_execution_lease", {}) or {}
    lease_seconds = max(60, int(float(helper_settings.get("lease_seconds", 1800) or 1800)))
    return (expires_at.astimezone(UTC) - now).total_seconds() <= _helper_claim_renewal_window_seconds(
        config, lease_seconds
    )


def _persist_helper_claim_change(
    config: dict[str, Any],
    task_map: dict[str, dict[str, Any]],
    task_id: str,
    *,
    generation: int,
    claimed_by: str,
    run_id: str,
    lease_expires_at: str | None,
) -> bool:
    """CAS-write a claim mutation without changing task ownership."""
    status = load_status(config)
    latest_task = task_index_from_status(config, status).get(task_id)
    current_claim = latest_task.get("helper_execution_lease") if isinstance(latest_task, dict) else None
    if not isinstance(latest_task, dict) or not isinstance(current_claim, dict):
        return False
    try:
        current_generation = int(current_claim.get("generation"))
    except (TypeError, ValueError):
        return False
    if (
        current_generation != generation
        or normalize_agent_id(str(current_claim.get("claimed_by") or "")) != normalize_agent_id(claimed_by)
        or str(current_claim.get("run_id") or "").strip() != run_id
    ):
        return False
    if lease_expires_at is None:
        latest_task.pop("helper_execution_lease", None)
    else:
        current_claim["lease_expires_at"] = lease_expires_at
        current_claim["last_renewed_at"] = utc_now()
    try:
        committed = commit_canonical_task_transition(config, status)
    except (KeyError, OSError, ValueError):
        return False
    if committed:
        original_task = task_map.get(task_id)
        if isinstance(original_task, dict):
            updated_task = dict(latest_task)
            original_task.clear()
            original_task.update(updated_task)
    return committed


def _reconcile_helper_claim(
    config: dict[str, Any],
    worker: dict[str, Any],
    task_map: dict[str, dict[str, Any]],
    *,
    now: datetime,
    alive: bool,
    runner_reports_failure: bool,
) -> tuple[str, bool]:
    """Renew a live helper claim or release only this worker's claim.

    The result is ``(disposition, changed)`` where disposition is ``valid``
    or ``invalid``. A run mismatch never deletes the current claim: it belongs
    to another dispatch and the normal lifecycle supersede path handles the
    old worker.
    """
    request = worker.get("request_snapshot")
    if not isinstance(request, dict) or str(request.get("reason") or "") != "helper_claim_dispatch":
        return "not_helper", False
    task_id = str(worker.get("task_id") or "").strip()
    task = task_map.get(task_id)
    if not task:
        return "invalid", False
    current_claim = task.get("helper_execution_lease")
    dispatched_task = worker_dispatch_task_snapshot(worker)
    dispatched_claim = dispatched_task.get("helper_execution_lease")
    if not isinstance(current_claim, dict) or not isinstance(dispatched_claim, dict):
        return "invalid", False

    try:
        generation = int(dispatched_claim.get("generation"))
    except (TypeError, ValueError):
        return "invalid", False
    claimed_by = normalize_agent_id(str(dispatched_claim.get("claimed_by") or ""))
    run_id = str(worker.get("run_id") or "").strip()
    claim_matches_worker = _helper_claim_dispatch_matches(
        config,
        worker,
        task,
        require_owned_status=False,
    )
    current_run_id = str(current_claim.get("run_id") or "").strip()
    current_claim_is_this_run = (
        claim_matches_worker
        and current_run_id == run_id
        and run_id
    )
    if (
        alive
        and not runner_reports_failure
        and worker.get("status") in active_worker_statuses(config)
        and _helper_worker_runtime_assignment_is_valid(config, worker, task_map, now)
    ):
        if not _helper_claim_is_due_for_renewal(config, current_claim, now):
            return "valid", False
        helper_settings = ready_dispatch_settings(config).get("helper_execution_lease", {}) or {}
        lease_seconds = max(60, int(float(helper_settings.get("lease_seconds", 1800) or 1800)))
        renewed_until = isoformat_utc(now + timedelta(seconds=lease_seconds))
        if not current_claim_is_this_run:
            return "invalid", False
        changed = _persist_helper_claim_change(
            config,
            task_map,
            task_id,
            generation=generation,
            claimed_by=claimed_by,
            run_id=run_id,
            lease_expires_at=renewed_until,
        )
        if changed:
            write_activity_log(
                config,
                {
                    "type": "helper_claim_renewed",
                    "task_id": task_id,
                    "claimed_by": claimed_by,
                    "worker_run_id": run_id,
                    "generation": generation,
                    "lease_expires_at": renewed_until,
                    "message": "Fresh heartbeat renewed the helper claim for the same worker run.",
                },
            )
        return "valid", changed

    # Release only a claim proven to belong to this worker. If the claim was
    # replaced by another generation/run, leave it untouched for that worker.
    if current_claim_is_this_run:
        changed = _persist_helper_claim_change(
            config,
            task_map,
            task_id,
            generation=generation,
            claimed_by=claimed_by,
            run_id=run_id,
            lease_expires_at=None,
        )
        return "invalid", changed
    return "invalid", False


@_entrypoint

def process_queue(
    config: dict[str, Any],
    state: dict[str, Any],
    provider_report: dict[str, Any],
    *,
    agent_ids_override: list[str] | None = None,
    agent_override: str | None = None,
    base_cache: dict | None = None,
) -> bool:
    allowed_agent_ids: set[str] | None = None
    if agent_ids_override is not None or agent_override is not None:
        allowed_agent_ids = set()
        if agent_ids_override:
            allowed_agent_ids.update(normalize_agent_id(a) for a in agent_ids_override if a)
        if agent_override:
            allowed_agent_ids.add(normalize_agent_id(agent_override))

    changed = False
    task_map = task_index_from_status(config, load_status(config))
    active_statuses = active_worker_statuses(config)
    for event in load_event_queue(config):
        event_id = event.get("event_id")
        if not event_id:
            continue
        if allowed_agent_ids is not None:
            target_agent = str(event.get("target_agent") or event.get("agent_id") or "").strip()
            if not target_agent:
                continue
            target_agent_id = normalize_agent_id(target_agent)
            if not target_agent_id or target_agent_id not in allowed_agent_ids:
                continue

        existing_record = state.get("queue", {}).get("events", {}).get(event_id, {})
        related_workers = [
            worker for worker in state.get("workers", {}).values() if worker.get("queue_event_id") == event_id
        ]
        if queue_event_is_orphaned(config, event, existing_record, related_workers):
            continue
        record = queue_event_record(state, event_id)
        if record.get("status") == "manual_pending":
            # The native holder predicate owns the complete retry/fallback
            # lineage. A child may carry the original lease across a restart.
            target = normalize_agent_id(str(event.get("target_agent") or event.get("agent_id") or ""))
            if ((record.get("run_id") or record.get("lease_owner")) and target and any(
                worker.get("status") == "running" and worker.get("run_id")
                and worker.get("task_id") == event.get("task_id")
                and normalize_agent_id(str(worker.get("logical_agent_id") or worker.get("agent_id") or "")) == target
                for worker in queue_event_holders(state, event_id)
            ) and not stale_dispatch_skip_message(config, event, task_map)):
                record["status"] = "started"
                sync_dispatched_task_status(config, event)
                changed = True
            continue
        if record.get("status") in {"started", "completed", "failed"}:
            continue
        if model_rotation.has_dispatch_cooldown_wait(record):
            next_retry_at = _parse_iso_utc(str(record.get("next_retry_at") or ""))
            if next_retry_at is not None and next_retry_at > datetime.now(UTC):
                continue
        active_worker = next(
            (worker for worker in queue_event_holders(state, event_id) if worker.get("status") in active_statuses),
            None,
        )
        # Another active run on this event or task keeps a second session from
        # starting, but it holds nothing here: only a run between its launch save
        # and its binding is bound below.
        if not active_worker and any(
            (
                worker.get("queue_event_id") == event_id
                or (bool(event.get("task_id")) and worker.get("task_id") == event.get("task_id"))
            )
            and worker.get("status") in active_statuses
            for worker in state.get("workers", {}).values()
        ):
            continue
        if active_worker:
            desired_status = "started" if active_worker.get("status") == "running" else "manual_pending"
            if record.get("status") != desired_status or record.get("run_id") != active_worker.get("run_id"):
                record["status"] = desired_status
                record["run_id"] = active_worker.get("run_id") or event_id
                record["lease_owner"] = active_worker.get("run_id") or event_id
                record["lease_acquired_at"] = record.get("lease_acquired_at") or active_worker.get("lease_acquired_at") or utc_now()
                record["lease_expires_at"] = active_worker.get("lease_expires_at") or queue_lease_expiry(config)
                record["processed_at"] = record.get("processed_at") or utc_now()
                # This run has already started. Restore its binding once;
                # the status writer validates mutable actions on fresh data.
                if desired_status == "started":
                    sync_dispatched_task_status(config, event)
                changed = True
            continue
        skip_message = stale_dispatch_skip_message(config, event, task_map)
        if skip_message:
            record["status"] = "completed"
            record["processed_at"] = utc_now()
            record["skip_reason"] = "stale_dispatch_event"
            write_activity_log(
                config,
                {
                    "type": "wake_skipped",
                    "task_id": event.get("task_id"),
                    "target_agent": event.get("target_display_name") or event.get("target_agent"),
                    "message": skip_message,
                    "queue_event_id": event_id,
                },
            )
            changed = True
            continue
        if retire_legacy_queue_retry(config, state, event, record, task_map.get(event.get("task_id"))):
            changed = True
            continue
        if record.get("status") == "retry_backoff" and not model_rotation.has_dispatch_cooldown_wait(record):
            # A retained terminal holder must be reconciled, not relaunched.
            continue
        try:
            request = build_request(config, event)
        except Exception as exc:
            record["status"] = "failed"
            record["processed_at"] = utc_now()
            record["error"] = f"Worker request construction failed closed: {type(exc).__name__}: {exc}"
            write_activity_log(
                config,
                {
                    "type": "wake_failed",
                    "task_id": event.get("task_id"),
                    "target_agent": event.get("target_display_name") or event.get("target_agent"),
                    "provider": event.get("provider"),
                    "message": record["error"],
                    "queue_event_id": event_id,
                },
            )
            changed = True
            continue
        request_provider = getattr(request, "provider", event.get("provider"))
        dispatch_target = event.get("target_agent") or event.get("agent_id") or getattr(request, "agent_id", None)
        if pending_dispatch_failure(state, task_map.get(event.get("task_id")), dispatch_target, config=config):
            record.update(status="failed", processed_at=utc_now(), error="Awaiting Supervisor decision")
            changed = True
            continue
        pause_entry = current_provider_dispatch_pause(state, request_provider, config)
        if pause_entry:
            pause_summary = str(pause_entry.get("summary") or pause_entry.get("reason") or "capacity guardrail active.")
            record["status"] = "failed"
            record["processed_at"] = utc_now()
            record["error"] = (
                f"Dispatch paused for provider {request_provider} until {pause_entry.get('blocked_until')}: "
                f"{pause_summary}"
            )
            write_activity_log(
                config,
                {
                    "type": "wake_skipped",
                    "task_id": event.get("task_id"),
                    "target_agent": event.get("target_display_name") or event.get("target_agent"),
                    "provider": request_provider,
                    "message": record["error"],
                    "queue_event_id": event_id,
                    "raw_ref": pause_entry.get("raw_ref"),
                },
            )
            changed = True
            continue
        request_agent_id = str(getattr(request, "agent_id", event.get("target_agent")) or "")
        auto_block_reason = agent_auto_dispatch_block_reason(config, state, request_agent_id, provider_report)
        if auto_block_reason:
            if auto_dispatch_block_is_temporary_capacity(auto_block_reason):
                record["status"] = "pending"
                record["last_wait_reason"] = f"Auto dispatch waiting for {request_agent_id}: {auto_block_reason}"
                record["capacity_wait_count"] = int(record.get("capacity_wait_count", 0) or 0) + 1
                record["last_capacity_wait_at"] = utc_now()
                reason_changed = record.get("last_capacity_wait_reason") != auto_block_reason
                record["last_capacity_wait_reason"] = auto_block_reason
                record_worker_runtime_measurement(
                    config,
                    state,
                    "dispatch_capacity_wait",
                    {"capacity_pending_queue_events": 1},
                    details={
                        "queue_event_id": event_id,
                        "task_id": event.get("task_id"),
                        "agent_id": request_agent_id,
                        "reason": auto_block_reason,
                        "capacity_wait_count": record["capacity_wait_count"],
                    },
                    emit_activity=reason_changed,
                )
                changed = True
                continue
            record["status"] = "failed"
            record["processed_at"] = utc_now()
            record["error"] = f"Auto dispatch unavailable for {request_agent_id}: {auto_block_reason}"
            write_activity_log(
                config,
                {
                    "type": "wake_skipped",
                    "task_id": event.get("task_id"),
                    "target_agent": event.get("target_display_name") or event.get("target_agent"),
                    "provider": str(getattr(request, "provider", event.get("provider") or "")),
                    "message": record["error"],
                    "queue_event_id": event_id,
                },
            )
            changed = True
            continue
        dispatch_agent_id = select_dispatch_agent_id(config, state, request_agent_id, active_statuses, provider_report)
        if dispatch_agent_id is None:
            record["status"] = "pending"
            record["last_wait_reason"] = f"All worker slots for {request_agent_id} are busy or dispatch-paused."
            changed = True
            continue
        if dispatch_agent_id != request_agent_id:
            request = build_request(config, event, agent_id_override=dispatch_agent_id)
        # Queue records carry enough identity to log a failed preflight even
        # when an adapter/test double returned only a request-like object.
        # Normal production requests always provide these attributes.
        request_provider = str(getattr(request, "provider", event.get("provider") or ""))
        request_agent_id = str(getattr(request, "agent_id", event.get("target_agent") or ""))
        request_task_id = str(getattr(request, "task_id", event.get("task_id") or ""))
        request_metadata = getattr(request, "metadata", {})
        if not isinstance(request_metadata, dict):
            request_metadata = {}
        try:
            workspace_kwargs = {
                "queue_event_id": str(event_id or ""),
                "target_agent": str(event.get("target_display_name") or event.get("target_agent") or ""),
            }
            if base_cache is not None:
                workspace_kwargs["base_cache"] = base_cache
            workspace_ok, workspace_message = prepare_worker_workspace(
                config,
                state,
                request,
                **workspace_kwargs,
            )
        except Exception as exc:
            record["status"] = "failed"
            record["processed_at"] = utc_now()
            record["error"] = f"Worker workspace preparation failed closed: {type(exc).__name__}: {exc}"
            write_activity_log(
                config,
                {
                    "type": "wake_failed",
                    "task_id": event.get("task_id"),
                    "target_agent": event.get("target_display_name") or event.get("target_agent"),
                    "provider": request_provider,
                    "message": record["error"],
                    "queue_event_id": event_id,
                },
            )
            changed = True
            continue
        if not workspace_ok:
            # A failed preflight has not leased a process or a slot.  Leaving it
            # pending turns one bad worktree into head-of-line blocking for the
            # complete logical agent/account pool.  Preserve the evidence, mark
            # this event terminal, and let the ready dispatcher consider the
            # next task immediately.  A later explicit task state/worktree
            # change produces a new event signature and can retry safely.
            record["status"] = "failed"
            record["processed_at"] = utc_now()
            record["error"] = f"Worker workspace preflight blocked: {workspace_message}"
            record["last_wait_reason"] = workspace_message
            record["worktree_lease_blocked_at"] = utc_now()
            task = task_map.get(str(event.get("task_id") or ""))
            if task:
                block_entry = (state.get("worker_worktree_lease_blocks") or {}).get(
                    normalize_agent_id(str(event.get("task_id") or "")) or str(event.get("task_id") or "")
                )
                if isinstance(block_entry, dict):
                    block_entry["dispatch_signature"] = ready_dispatch_signature(
                        task,
                        str(event.get("reason") or ""),
                        task_map,
                    )
            write_activity_log(
                config,
                {
                    "type": "dispatch_preflight_blocked",
                    "task_id": event.get("task_id"),
                    "target_agent": event.get("target_display_name") or event.get("target_agent"),
                    "provider": request_provider,
                    "queue_event_id": event_id,
                    "message": record["error"],
                },
            )
            changed = True
            continue

        # Workspace preparation can take long enough for the canonical task
        # graph to change (for example while an upstream login-throttling PR
        # is still merging).  Re-read the board at the final launch boundary;
        # the event was queued earlier, so its original dependency snapshot is
        # not an authorization to start a worker now.
        try:
            latest_status = load_status(config)
            latest_task_map = task_index_from_status(config, latest_status)
        except Exception as exc:
            record["status"] = "failed"
            record["processed_at"] = utc_now()
            record["error"] = f"Dependency gate revalidation failed closed: {type(exc).__name__}: {exc}"
            write_activity_log(
                config,
                {
                    "type": "wake_skipped",
                    "task_id": event.get("task_id"),
                    "target_agent": event.get("target_display_name") or event.get("target_agent"),
                    "message": record["error"],
                    "queue_event_id": event_id,
                },
            )
            changed = True
            continue
        skip_message = stale_dispatch_skip_message(config, event, latest_task_map)
        if skip_message:
            record["status"] = "completed"
            record["processed_at"] = utc_now()
            record["skip_reason"] = "stale_dispatch_event"
            record["requeue_reason"] = "dependency or task state changed before worker launch"
            write_activity_log(
                config,
                {
                    "type": "wake_skipped",
                    "task_id": event.get("task_id"),
                    "target_agent": event.get("target_display_name") or event.get("target_agent"),
                    "message": skip_message,
                    "queue_event_id": event_id,
                },
            )
            changed = True
            continue
        protection_refusal = launch_protection_refusal(
            config,
            latest_task_map.get(str(event.get("task_id") or "")),
            request_metadata,
        )
        if protection_refusal:
            record["status"] = "failed"
            record["processed_at"] = utc_now()
            record["error"] = f"Worker launch refused: {protection_refusal}"
            write_activity_log(
                config,
                {
                    "type": "dispatch_preflight_blocked",
                    "task_id": event.get("task_id"),
                    "target_agent": event.get("target_display_name") or event.get("target_agent"),
                    "provider": request_provider,
                    "queue_event_id": event_id,
                    "message": record["error"],
                },
            )
            changed = True
            continue

        record["attempt_count"] = int(record.get("attempt_count", 0)) + 1
        record["last_attempt_at"] = utc_now()
        ok, outcome, delivery = start_worker_for_request(
            config,
            state,
            provider_report,
            request,
            queue_event_id=event_id,
            attempt_count=record["attempt_count"],
            event_id_for_log=event_id,
        )
        # Successful launch persists and replaces nested state records.
        record = queue_event_record(state, event_id)
        if not ok:
            delivery_metadata = delivery.get("metadata") if isinstance(delivery, dict) else None
            dispatch_wait = (
                delivery_metadata.get(model_rotation.DISPATCH_WAIT_KEY)
                if isinstance(delivery_metadata, dict) else None
            )
            if isinstance(dispatch_wait, dict) and dispatch_wait.get("kind") == "model_cooldown":
                # Use the existing environmental queue wait/retry state. No
                # worker launched: do not spend the failure/retry budget,
                # reassign the owner, or record another pool exhaustion.
                record["status"] = "retry_backoff"
                record.pop("last_attempt_at", None)
                record["next_retry_at"] = dispatch_wait["retry_at"]
                record["last_wait_reason"] = outcome
                record[model_rotation.DISPATCH_WAIT_KEY] = dict(dispatch_wait)
                record["attempt_count"] = max(0, int(record.get("attempt_count", 0)) - 1)
                write_activity_log(
                    config,
                    {
                        "type": "dispatch_capacity_wait",
                        "provider": request_provider,
                        "task_id": request_task_id,
                        "queue_event_id": event_id,
                        "message": outcome,
                        **dispatch_wait,
                    },
                )
                changed = True
                continue
            failure_worker = {
                "provider": request_provider,
                "agent_id": request_agent_id,
                "logical_agent_id": request_metadata.get("logical_agent_id"),
                "task_id": request_task_id,
                "queue_event_id": event_id,
                "run_id": record.get("run_id"),
                "request_snapshot": request_snapshot(request),
            }
            failure_reason = str(outcome or "")
            failure = classify_worker_failure(config, failure_worker, failure_reason)
            failure_summary = summarize_failure_reason(failure_reason, request_provider)
            raw_ref = write_failure_evidence(
                config,
                worker=failure_worker,
                reason=failure_reason,
                failure_kind=str(failure.get("kind") or ""),
            )
            record_task_failure_streak(
                state,
                failure_worker,
                failure_reason,
                failure_kind=str(failure.get("kind") or ""),
                config=config,
            )
            failure_kind = str(failure.get("kind") or "")
            if should_pause_dispatch_for_failure_kind(failure_kind):
                mark_provider_dispatch_paused(
                    config,
                    state,
                    request_provider,
                    failure_reason,
                    task_id=request_task_id,
                    failure_kind=str(failure.get("kind") or ""),
                    pause_kind=failure_kind,
                    raw_ref=raw_ref,
                    worker=failure_worker,
                )
            if is_terminal_quota_failure_kind(failure_kind):
                fence_account_pool_workers(config, state, failure_worker, failure_reason)
            record["status"] = "failed"
            record["error"] = failure_summary.get("summary") or outcome
            if raw_ref:
                record["raw_ref"] = raw_ref
            record["processed_at"] = utc_now()
            changed = True
            continue

        acknowledge_dispatched_retry(
            state, task_map.get(event.get("task_id")), dispatch_target, config=config,
        )
        worker_run_id = outcome or event_id
        queue_started_at = datetime.now(UTC)
        record["status"] = "manual_pending" if delivery and delivery.get("manual_confirmation_required") and not delivery.get("auto_delivered") else "started"
        record["run_id"] = worker_run_id
        record["lease_owner"] = worker_run_id
        record["lease_acquired_at"] = isoformat_utc(queue_started_at)
        record["lease_expires_at"] = queue_lease_expiry(config, queue_started_at)
        record["processed_at"] = isoformat_utc(queue_started_at)
        record.pop("last_wait_reason", None)
        record.pop(model_rotation.DISPATCH_WAIT_KEY, None)
        record.pop("next_retry_at", None)
        if record["status"] == "started":
            sync_dispatched_task_status(config, event)
        changed = True
    return changed


@_entrypoint
def _zero_exit_quota_failure(
    config: dict[str, Any],
    worker: dict[str, Any],
    current_task: dict[str, Any],
    success_outcome: str | None,
) -> str | None:
    """The quota banner that makes this zero exit a provider failure, if any.

    pi prints its usage limit and exits 0, and reading that as "no progress"
    never paused the lane, so the task was relaunched into the same banner every
    few minutes. A finalize run needs the same look at its log: its card was
    already approved when it was dispatched, so "lifecycle_complete" says nothing
    about what the run did. The fingerprint may read the remote head, so it is
    compared only once a banner was found.

    Boot reconciliation applies the same rule before any poll has run, so this
    is an entrypoint: it binds the supervisor helpers it needs on its own.
    """
    dispatched_task = worker_dispatch_task_snapshot(worker)
    approved_throughout = all(
        str(task.get("status") or "").strip().lower() == "review_approved"
        for task in (dispatched_task, current_task)
    )
    if success_outcome != "no_progress" and not approved_throughout:
        return None
    banner = detect_zero_exit_provider_quota_banner(config, worker)
    if (
        banner
        and success_outcome != "no_progress"
        and task_progress_fingerprint(dispatched_task) != task_progress_fingerprint(current_task)
    ):
        return None
    return banner


# Statuses in which a poll can be the first to see that an owner run is gone.
# A run that handed its work on is not listed: its successor uses the checkout.
OWNER_EXIT_STATUSES = frozenset({"running", "stalled", "waiting_approval", "suspended_approval"})
# Parked runs whose wrapper exited while a child or tracked writer is still
# alive keep their status and slot until those processes exit.
PARKED_LIVE_WRITER_STATUSES = frozenset({"waiting_approval", "suspended_approval", "manual_pending"})


def _owner_run_with_card_in_review(
    config: dict[str, Any], worker: dict[str, Any], task: dict[str, Any] | None
) -> bool:
    """Whether this is the current owner's own checkout behind a submitted review."""
    return bool(
        isinstance(task, dict)
        and str(task.get("status") or "").lower() == "review"
        and str(worker.get("workspace_mode") or "") == "isolated_worktree"
        and worker_workspace._dead_owner_continuation_eligible(config, worker, task)
    )


def _quota_exit_fences_itself(
    config: dict[str, Any], worker: dict[str, Any], observed_task: dict[str, Any] | None
) -> bool:
    """Whether the quota branch of this poll takes over a run with live writers.

    An exhausted account must be fenced at once, and its ``pending_fence`` waits
    for the writers before it seals. A card in review never reaches that branch.
    """
    task = worker_workspace.canonical_task_record(config, worker.get("task_id"), observed_task)
    if str((task or {}).get("status") or "").lower() == "review" or is_structured_successful_worker(worker):
        return False
    reason = detect_worker_failure(worker)
    return bool(reason) and is_terminal_quota_failure_kind(
        str(classify_worker_failure(config, worker, reason).get("kind") or "")
    )


def _stop_exiting_writers(config: dict[str, Any], state: dict[str, Any], worker: dict[str, Any]) -> None:
    """Tell what is left of an ending run to stop, and record once that its exit waits."""
    # Writers are also found by checkout, so another live run there is not ours to stop.
    if not any(
        isinstance(other, dict)
        and other_id != worker.get("run_id")
        and str(other.get("task_id") or "") == str(worker.get("task_id") or "")
        and (pid_is_alive(other.get("pid")) or pid_is_alive(other.get("child_pid")))
        for other_id, other in (state.get("workers") or {}).items()
    ):
        terminate_worker_writers(worker)
    if not worker.get("exit_waits_for_writers_since"):
        worker["exit_waits_for_writers_since"] = utc_now()
        write_activity_log(
            config,
            {
                "type": "worker_exit_waits_for_writers",
                "provider": worker.get("provider"),
                "task_id": worker.get("task_id"),
                "message": "Run ended with writers still alive in its checkout; it stays active until they exit.",
                "worker_run_id": worker.get("run_id"),
            },
        )


def _has_pending_approval(config: dict[str, Any], worker: dict[str, Any]) -> bool:
    """Whether a decision is open for this run now; the tick read the queue earlier."""
    return any(
        item.get("worker_run_id") == worker.get("run_id")
        for item in load_approval_state(config).get("pending", [])
    )


def _stop_hung_worker(config: dict[str, Any], worker: dict[str, Any], reason: str) -> None:
    """Ask a hung run to stop, without settling it.

    It can still write until it is gone, so what it leaves is backed up, sealed
    and settled by the path every dead stalled run takes. The request is stored
    on the run: neither late output nor a restart withdraws it.
    """
    if _has_pending_approval(config, worker):
        # It is waiting for a decision. The next poll parks it.
        return
    terminate_worker_pid(worker.get("pid"))
    worker["status"] = "stalled"
    worker["supervisor_stop_reason"] = reason
    write_activity_log(
        config,
        {
            "type": "worker_stop_requested",
            "provider": worker.get("provider"),
            "task_id": worker.get("task_id"),
            "message": reason,
            "worker_run_id": worker.get("run_id"),
        },
    )
    console_log(
        f"worker stop requested: task={worker.get('task_id')} provider={worker.get('provider')} "
        f"run={worker.get('run_id')} reason={reason}",
        quiet=SUPERVISOR_LOG_QUIET,
    )


def _stopped_run_is_held(config: dict[str, Any], state: dict[str, Any], worker: dict[str, Any]) -> bool:
    """Whether a run told to stop may not be sealed or settled yet."""
    if worker_writers_are_alive(worker):
        _stop_exiting_writers(config, state, worker)
        return True
    return _has_pending_approval(config, worker)


def _owner_exit_has_live_writers(
    config: dict[str, Any],
    state: dict[str, Any],
    worker: dict[str, Any],
    task: dict[str, Any] | None,
) -> bool:
    """Whether a gone owner run still has a process that can write its checkout.

    The wrapper can be dead, or about to exit after its failed marker, while the
    CLI or a descendant is still writing. Bytes copied or sealed now would match
    nothing later, so stop the writers and let the caller keep the run active.
    """
    if (
        str(worker.get("workspace_mode") or "") != "isolated_worktree"
        or not worker_workspace._dead_owner_continuation_eligible(config, worker, task)
        or not worker_writers_are_alive(worker)
        or (worker.get("status") in OWNER_EXIT_STATUSES and _quota_exit_fences_itself(config, worker, task))
    ):
        return False
    _stop_exiting_writers(config, state, worker)
    return True


@_entrypoint
def exit_is_held(
    config: dict[str, Any],
    state: dict[str, Any],
    worker: dict[str, Any],
    task: dict[str, Any] | None,
    *,
    process_alive: bool,
) -> bool:
    """Whether an ended active run may not be backed up, sealed or settled yet.

    The one answer for every path that settles an exit. An entrypoint, because
    boot reconciliation settles exits before any poll has bound this module.
    """
    status = worker.get("status")
    if (
        not process_alive
        and not _runner_reports_failure(worker)
        and status in PARKED_LIVE_WRITER_STATUSES
        and worker_writers_are_alive(worker)
    ):
        # A parked run whose wrapper is gone still occupies its slot while a
        # child or tracked writer is alive. Keep it active until those processes
        # exit instead of killing, reaping, or failing it.
        return True
    if status in OWNER_EXIT_STATUSES and (
        _stopped_run_is_held(config, state, worker)
        if worker.get("supervisor_stop_reason")
        else _owner_exit_has_live_writers(config, state, worker, task)
    ):
        return True
    # Even after a failed runner marker, a non-owner parked run keeps its slot
    # until lingering child or tracked writers exit.
    return (
        status in PARKED_LIVE_WRITER_STATUSES
        and not process_alive
        and not _quota_exit_fences_itself(config, worker, task)
        and worker_writers_are_alive(worker)
    )


def _own_handoff_block(state: dict[str, Any], worker: dict[str, Any]) -> dict[str, Any] | None:
    """The rejected seal this very run left behind, if it is still the recorded one."""
    blocks = (state.get("worker_worktrees") or {}).get("handoff_blocks") or {}
    block = blocks.get(str(worker.get("task_id") or ""))
    if isinstance(block, dict) and worker.get("run_id") and block.get("source_run_id") == worker["run_id"]:
        return block
    return None


def _proven_time(value: Any) -> datetime | None:
    """A recorded instant that can be ordered against others, or None."""
    moment = _parse_iso_utc(str(value or ""))
    return moment if moment is not None and moment.tzinfo is not None else None


def _owner_run_hold(
    config: dict[str, Any],
    state: dict[str, Any],
    worker: dict[str, Any],
    task: dict[str, Any],
) -> str | None:
    """Why this run may not answer for its card and checkout, whatever its seal says, or None.

    Every answer comes from the canonical card, the queue, the approval store,
    the process table and Git as they are now. Anything unproven keeps the card
    where it is; the reviewer's lease stays refused either way.
    """
    run_id = worker.get("run_id")
    task_id = str(worker.get("task_id") or "")
    in_review = str(task.get("status") or "").lower() == "review"
    if in_review and (str(task.get("approved_head") or "").strip() or runtime_ai_status.current_pre_review(task)):
        return "review_already_decided"
    if (
        task_is_human_gate(task)
        or task.get("non_dispatchable")
        or is_human_gate_agent(task.get("owner"))
        or is_human_gate_agent(task.get("waiting_for"))
    ):
        return "held_for_human"
    dispatched_owner = worker_dispatch_task_snapshot(worker).get("owner")
    if dispatched_owner and normalize_agent_id(str(dispatched_owner)) != normalize_agent_id(str(task.get("owner") or "")):
        return "owner_moved_since_dispatch"
    if dispatch_ops.helper_claim_is_live(task.get("helper_execution_lease") or {}):
        return "helper_claim_present"
    if (task.get("handoff_seal") or {}).get("worker_run_id") == run_id:
        return "already_returned_for_this_run"
    if queue_event_moved_from_worker(state, worker):
        return "queue_event_moved"

    submission = task.get("review_submission")
    submitted_at = None
    # An exit this poll saw itself may leave a card that names no candidate at
    # all. A run settled earlier has to prove which submission its seal is about.
    if in_review and (
        submission is not None or str(worker.get("status") or "").lower() in TERMINAL_WORKER_STATUSES
    ):
        if not review_submission_is_complete(config, task):
            return "submission_incomplete"
        # A helper submits under its own name and its claim is gone afterwards.
        if normalize_agent_id(str(submission.get("submitted_by") or "")) != normalize_agent_id(str(task.get("owner") or "")):
            return "submitted_by_another_agent"
        if submission["branch"] != worker.get("workspace_branch"):
            return "submission_branch_mismatch"
        if task.get("pr_number") and str(task["pr_number"]) != str(submission["pr_number"]):
            return "submission_pr_mismatch"
        # The owner may have committed on top of what it submitted. A checkout
        # that does not contain the submitted head is about another candidate.
        workspace = Path(str(worker.get("workspace_path") or ""))
        head = worker_workspace._git_commit_oid(workspace, "HEAD")
        if not head or (
            head != submission["remote_sha"]
            and worker_workspace._git_output(
                workspace, "merge-base", "--is-ancestor", submission["remote_sha"], head
            )[0]
            != 0
        ):
            return "submission_head_mismatch"
        submitted_at = _proven_time(submission.get("verified_at"))
        if submitted_at is None:
            return "submission_time_unproven"

    reopened_at = _proven_time(task.get("last_reopened_at"))
    if reopened_at is None and task.get("last_reopened_at"):
        return "reopen_time_unproven"
    block = _own_handoff_block(state, worker)
    if block is not None:
        sealed_at = _proven_time(block.get("sealed_at"))
        if sealed_at is None:
            return "seal_time_unproven"
        if any(moment is not None and moment > sealed_at for moment in (submitted_at, reopened_at)):
            return "seal_is_from_an_earlier_generation"

    active_statuses = active_worker_statuses(config)
    started_at = _proven_time(worker.get("started_at"))
    task_runs = {run_id}
    for other_id, other in (state.get("workers") or {}).items():
        if other_id == run_id or not isinstance(other, dict) or str(other.get("task_id") or "") != task_id:
            continue
        task_runs.add(other_id)
        if str(other.get("status") or "").lower() in active_statuses or worker_writers_are_alive(other):
            return "another_run_in_flight"
        if worker_workspace._dead_owner_continuation_eligible(config, other, task):
            # Only a run proven to have started later may answer for the checkout.
            other_started_at = _proven_time(other.get("started_at"))
            if started_at is None or other_started_at is None or other_started_at >= started_at:
                return "newer_owner_run"
    if any(
        item.get("worker_run_id") in task_runs or str(item.get("task_id") or "") == task_id
        for item in load_approval_state(config).get("pending", [])
    ):
        return "pending_approval"
    if worker_writers_are_alive(worker):
        return "writer_alive"
    return None


def _recorded_seal(
    config: dict[str, Any],
    state: dict[str, Any],
    worker: dict[str, Any],
    task: dict[str, Any],
    block: dict[str, Any],
) -> tuple[Any, str | None]:
    """This run's recorded seal, and why it no longer describes the checkout, or None."""
    recorded = WorkerHandoffSeal(
        False,
        str(block.get("reason") or ""),
        str(block.get("detail") or ""),
        block.get("head_sha"),
        block.get("dirt_fingerprint"),
    )
    if recorded.reason not in {"owner_dirty", "interrupted_merge"}:
        current = seal_worker_handoff(config, state, worker, task)
        return recorded, None if current == recorded else "seal_changed"
    # The lease gate's own judgement of owner, path, branch, head and bytes: the
    # card goes back only to an owner that can really resume this checkout.
    snapshot = worker.get("request_snapshot") or {}
    allowed, why = worker_workspace.sealed_owner_continuation_allowed(
        config,
        state,
        DeliveryRequest(
            agent_id=str(worker.get("agent_id") or ""),
            provider=str(worker.get("provider") or ""),
            delivery_mode="",
            message="",
            task_id=str(worker.get("task_id") or ""),
            reason=snapshot.get("reason") or worker.get("reason"),
            metadata=dict(snapshot.get("metadata") or {}),
        ),
        task,
        target_agent=str(task.get("owner") or ""),
        worktree_path=Path(str(worker.get("workspace_path") or "")),
        branch=str(worker.get("workspace_branch") or ""),
        materialized_paths=worker_workspace._worker_materialized_context_paths(state, worker),
    )
    return recorded, None if allowed else why


def _settle_rejected_handoff(
    config: dict[str, Any],
    state: dict[str, Any],
    worker: dict[str, Any],
    seal: Any,
) -> None:
    """The one outcome of an owner run whose closeout seal was rejected."""
    error = f"Handoff seal rejected: {seal.reason}: {seal.detail}"
    block = ((state.get("worker_worktrees") or {}).get("handoff_blocks") or {}).get(worker.get("task_id"))
    record_task_failure_streak(state, worker, error, failure_kind="handoff_seal_rejected", config=config)
    worker["status"] = "failed"
    worker["last_event_at"] = utc_now()
    worker["progress_outcome"] = "handoff_seal_rejected"
    worker["last_error"] = error
    worker.pop("supersede_deferred_since", None)
    worker.pop("handoff_return_refusal", None)
    if worker_queue_record(state, worker) is not None:
        # An older run may outlive its pruned event; settling must not recreate it.
        finalize_queue_event_record(config, state, worker, "failed", error)
    write_activity_log(
        config,
        {
            "type": "worker_handoff_rejected",
            "provider": worker.get("provider"),
            "task_id": worker.get("task_id"),
            "message": error,
            "worker_run_id": worker.get("run_id"),
            "handoff_reason": seal.reason,
            "handoff_detail": seal.detail,
            "rejection_count": int((block or {}).get("rejection_count", 1)),
        },
    )


def _return_unsealed_review_to_owner(
    config: dict[str, Any],
    state: dict[str, Any],
    worker: dict[str, Any],
    task_map: dict[str, dict[str, Any]],
) -> tuple[bool, Any]:
    """Take a submitted review back once when its dead owner left work unsealed.

    However the owner run ended -- cleanly, by a signal, reaped as stalled, at
    boot, or already superseded by an earlier poll -- the reviewer can never
    lease that checkout, so all of them settle here. The card is read again
    because this poll's snapshot may be older than the run's last write.

    Returns whether the run was settled, and the seal if one was taken now, so
    that the caller need not inspect the same dead checkout twice.
    """
    task_id = str(worker.get("task_id") or "")
    if not _owner_run_with_card_in_review(config, worker, task_map.get(task_id)):
        return False, None
    status = load_status(config)
    task = task_index_from_status(config, status).get(task_id)
    if not _owner_run_with_card_in_review(config, worker, task):
        return False, None
    block = _own_handoff_block(state, worker)
    taken = None
    if block is None:
        # Nothing was preserved as dirty; other defects still reject a seal.
        seal = taken = seal_worker_handoff(config, state, worker, task)
        if seal.accepted:
            return False, taken
        # Recorded even if something holds the card now, so that a later poll can
        # judge this same seal again once that is over.
        record_unsealed_worker_handoff(config, state, worker, task, seal)
    refusal = _owner_run_hold(config, state, worker, task)
    if refusal is None and block is not None:
        seal, mismatch = _recorded_seal(config, state, worker, task, block)
        refusal = f"seal_mismatch:{mismatch}" if mismatch else None
    if refusal is None:
        if status_transition.reject_unsealed_worker_handoff(
            config,
            status,
            task,
            worker_run_id=str(worker.get("run_id") or "") or None,
            reason=seal.reason,
            detail=seal.detail,
        ):
            _settle_rejected_handoff(config, state, worker, seal)
            return True, taken
        # Another writer won the board. The block stays, so the next poll asks again.
        refusal = "board_commit_refused"
    if worker.get("handoff_return_refusal") != refusal:
        worker["handoff_return_refusal"] = refusal
        write_activity_log(
            config,
            {
                "type": "worker_handoff_return_refused",
                "provider": worker.get("provider"),
                "task_id": worker.get("task_id"),
                "message": f"Unsealed owner work was not returned from review: {refusal}.",
                "worker_run_id": worker.get("run_id"),
                "reason": refusal,
            },
        )
    return False, taken


# Holds that end by themselves. Every other refusal of a settled run is final.
_PASSING_OWNER_RUN_HOLDS = frozenset(
    {"held_for_human", "helper_claim_present", "another_run_in_flight", "pending_approval", "writer_alive"}
)


# Backups taken while a run was being settled. One taken later, by a refused lease
# or a repair, shows what was on disk by then and not whose work it was.
_EXIT_BACKUP_TRIGGERS = frozenset(
    {"missing_process", "runner_failed", "expired_lease", "reaped_dead_stalled_worker", "sibling_fenced"}
)


def _exit_backup_mismatch(folder: Path, manifest: dict[str, Any], workspace: Path) -> str | None:
    """Why this backup does not hold exactly what the checkout holds now, or None."""

    def digest(path: Path) -> str:
        return hashlib.sha256(path.read_bytes()).hexdigest()

    patches = {"staged.patch": ["--cached"], "unstaged.patch": []}
    try:
        checksums = json.loads((folder / "backup_checksums.sha256").read_text(encoding="utf-8"))
        if not {"manifest.json", *patches} <= set(checksums):
            return "exit_backup_damaged"
        for name, recorded in checksums.items():
            saved = folder / name
            if saved.is_symlink():
                actual = "symlink:" + hashlib.sha256(os.readlink(saved).encode("utf-8")).hexdigest()
            else:
                actual = digest(saved)
            if actual != recorded:
                return "exit_backup_damaged"
        files = {entry["path"]: entry for entry in manifest["files"]}
        codes = {(entry["status_code"], path) for path, entry in files.items()}
    except (AttributeError, KeyError, OSError, TypeError, ValueError):
        return "exit_backup_damaged"

    with worker_workspace._without_optional_git_locks():
        status = subprocess.run(
            ["git", "status", "--porcelain=v1", "-z", "--untracked-files=all", "--ignore-submodules=none"],
            cwd=workspace,
            capture_output=True,
            check=False,
        )
        if status.returncode != 0:
            return "checkout_unreadable"
        # Compared before any body is read: only what the backup already hashed is.
        moved = codes ^ set(worker_workspace._parse_porcelain_entries(status.stdout))
        if moved:
            return f"changed_since_backup:{min(path for _code, path in moved)}"
        for path, entry in files.items():
            place = workspace / path
            try:
                if entry.get("is_symlink") and entry.get("symlink_target") is not None:
                    same = place.is_symlink() and os.readlink(place) == entry["symlink_target"]
                elif entry.get("is_file") and entry.get("sha256"):
                    same = place.is_file() and not place.is_symlink() and digest(place) == entry["sha256"]
                elif entry.get("is_symlink") or entry.get("is_file") or entry.get("is_dir"):
                    return f"exit_backup_lacks_content:{path}"
                else:
                    same = not os.path.lexists(place)
            except OSError:
                return f"checkout_unreadable:{path}"
            if not same:
                return f"changed_since_backup:{path}"
        # File bytes say nothing about what is staged, nor about modes.
        for name, scope in patches.items():
            diff = subprocess.run(
                ["git", "-c", "diff.autoRefreshIndex=false", "diff", *scope, "--binary", "--no-textconv", "--no-ext-diff"],
                cwd=workspace,
                capture_output=True,
                check=False,
            )
            if diff.returncode != 0:
                return "checkout_unreadable"
            if diff.stdout != (folder / name).read_bytes():
                return f"changed_since_backup:{name}"
    return None


def _exit_backup_gap(config: dict[str, Any], worker: dict[str, Any], seal: Any) -> str | None:
    """Why no backup from this run's own exit vouches for the sealed content, or None."""
    task_id = str(worker.get("task_id") or "")
    root = config_path(config, "status_file").parents[0] / ".orchestrator" / "worktree-dirt-backups"
    gap = "exit_backup_missing"
    for folder in sorted(root.glob(f"{worker_workspace._task_id_slug(task_id)}-*")):
        try:
            manifest = json.loads((folder / "manifest.json").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if (
            not isinstance(manifest, dict)
            or not worker.get("run_id")
            or manifest.get("run_id") != worker["run_id"]
            or manifest.get("task_id") != task_id
            or str(manifest.get("trigger") or "").split(":")[0] not in _EXIT_BACKUP_TRIGGERS
        ):
            continue
        if manifest.get("branch") != worker.get("workspace_branch"):
            gap = "changed_since_backup:branch"
        elif manifest.get("head_sha") != seal.head_sha:
            gap = "changed_since_backup:head_sha"
        else:
            gap = _exit_backup_mismatch(folder, manifest, Path(str(worker["workspace_path"])))
            if gap is None:
                return None
    return gap


def _seal_settled_owner_work(
    config: dict[str, Any],
    state: dict[str, Any],
    worker: dict[str, Any],
    task: dict[str, Any],
) -> str | None:
    """Record the seal a settled run never got, or say which proof is missing.

    Nobody sealed that checkout when the run ended. File times and counts cannot
    say who wrote it, so only content saved under this run's name at its own exit
    counts, and the checkout still has to hold exactly that. No new copy is made.
    """
    metadata = (worker.get("request_snapshot") or {}).get("metadata")
    metadata = metadata if isinstance(metadata, dict) else {}
    if any(
        not worker.get(field) or metadata.get(field) != worker[field]
        for field in ("workspace_path", "workspace_branch")
    ):
        return "dispatch_workspace_mismatch"
    workspace_task_id = str(metadata.get("workspace_task_id") or worker.get("task_id") or "")
    lease = ((state.get("worker_worktrees") or {}).get("leases") or {}).get(workspace_task_id)
    if not isinstance(lease, dict):
        return "lease_record_missing"
    if (
        not worker.get("queue_event_id")
        or lease.get("last_queue_event_id") != worker["queue_event_id"]
        or lease.get("path") != worker["workspace_path"]
        or lease.get("branch") != worker["workspace_branch"]
    ):
        return "lease_is_not_this_run"
    try:
        if worker_workspace.normalize_protected_paths(
            metadata.get("protected_paths")
        ) != worker_workspace.task_protected_paths(task):
            return "protected_policy_drift"
    except worker_workspace.ProtectedPathPolicyError:
        return "protected_policy_invalid"
    # On a copy: a refusal leaves the recorded observation as it was.
    probe = dict(worker)
    observe_worker_worktree_activity(config, state, probe, task)
    activity = probe.get("worktree_activity") or {}
    if activity.get("status") != "verified":
        return f"checkout_unverified:{activity.get('reason')}"

    # Sealed before the comparison: bytes that change after this point no longer
    # match the seal, and the lease gate refuses them.
    seal = seal_worker_handoff(config, state, worker, task)
    if seal.accepted:
        return "nothing_unsaved"
    if seal.reason != "owner_dirty" or not seal.head_sha or not seal.dirt_fingerprint:
        return f"seal_refused:{seal.reason}"
    gap = _exit_backup_gap(config, worker, seal)
    if gap is None:
        record_unsealed_worker_handoff(config, state, worker, task, seal)
    return gap


def _recover_settled_owner_work(
    config: dict[str, Any],
    state: dict[str, Any],
    worker: dict[str, Any],
    task_map: dict[str, dict[str, Any]],
) -> bool:
    """Judge, once, what a run left that was settled without a seal.

    Its owner can never lease that dirty checkout again. Either the work is proven
    to be this run's and gets its seal, or it stays where it is and the missing
    proof is named. The queue event is not needed and never recreated; the board
    and the run's own outcome stay as they are.
    """
    task_id = str(worker.get("task_id") or "")
    if (
        str(worker.get("status") or "").lower() != "failed"
        or worker.get("handoff_recovery_judged")
        or worker.get("progress_outcome") == "handoff_seal_rejected"
        or str(worker.get("workspace_mode") or "") != "isolated_worktree"
        or _own_handoff_block(state, worker) is not None
        or str((task_map.get(task_id) or {}).get("status") or "").lower() not in {"todo", "in_progress"}
        or not worker_workspace._dead_owner_continuation_eligible(config, worker, task_map.get(task_id))
    ):
        return False
    started_at = _proven_time(worker.get("started_at"))
    for other in (state.get("workers") or {}).values():
        if other is worker or not isinstance(other, dict) or str(other.get("task_id") or "") != task_id:
            continue
        other_started_at = _proven_time(other.get("started_at"))
        if (
            started_at is not None
            and other_started_at is not None
            and other_started_at > started_at
            and worker_workspace._dead_owner_continuation_eligible(config, other, task_map[task_id])
        ):
            # Plain history: the newer run answers for the checkout.
            return False
    # This poll's board may be older than the run's last write.
    task = worker_workspace.canonical_task_record(config, task_id)
    if (
        not isinstance(task, dict)
        or str(task.get("status") or "").lower() not in {"todo", "in_progress"}
        or not worker_workspace._dead_owner_continuation_eligible(config, worker, task)
    ):
        return False
    refusal = _owner_run_hold(config, state, worker, task)
    if refusal is None:
        refusal = _seal_settled_owner_work(config, state, worker, task)
    if refusal not in _PASSING_OWNER_RUN_HOLDS:
        worker["handoff_recovery_judged"] = True
    if refusal is None:
        worker["handoff_recovery_refusal"] = None
        return True
    if worker.get("handoff_recovery_refusal") == refusal:
        return False
    worker["handoff_recovery_refusal"] = refusal
    if refusal != "nothing_unsaved":
        write_activity_log(
            config,
            {
                "type": "worker_handoff_recovery_refused",
                "provider": worker.get("provider"),
                "task_id": worker.get("task_id"),
                "message": f"Unsaved work of a settled owner run was left as it is: {refusal}.",
                "worker_run_id": worker.get("run_id"),
                "reason": refusal,
            },
        )
    return True


@_entrypoint

def poll_workers(config: dict[str, Any], state: dict[str, Any], provider_report: dict[str, Any] | None = None) -> bool:
    changed = False
    approval_state = load_approval_state(config)
    status_snapshot = load_status(config)
    task_map = task_index_from_status(config, status_snapshot)
    valid_queue_event_ids = set(state.get("queue", {}).get("events", {}))
    redispatch_statuses = redispatch_candidate_statuses(config)
    active_statuses = active_worker_statuses(config)
    pending_by_run: dict[str, list[dict[str, Any]]] = {}
    resolved_by_run: dict[str, list[dict[str, Any]]] = {}
    for item in approval_state.get("pending", []):
        run_id = item.get("worker_run_id")
        if run_id:
            pending_by_run.setdefault(run_id, []).append(item)
    for item in approval_state.get("history", []):
        run_id = item.get("worker_run_id")
        if run_id:
            resolved_by_run.setdefault(run_id, []).append(item)

    stall_after = float(config.get("supervisor", {}).get("stall_after_seconds", 300))
    hard_inactivity_after = float(
        config.get("supervisor", {}).get("hard_inactivity_seconds", 3600)
    )
    now = datetime.now(UTC)
    if provider_report is None:
        provider_report = load_provider_report(config)
    poll_counts = {
        "marker_updates": 0,
        "lease_refreshes": 0,
        "helper_claim_renewals": 0,
        "helper_claim_releases": 0,
        "expired_lease_workers_failed": 0,
        "supersede_deferrals": 0,
    }
    workers = state.setdefault("workers", {})
    # Poll-local only: a slot already yielded for a candidate must not make
    # another agent yield for the same card before the dispatcher runs.
    priority_yields: set[str] = set()
    priority_yield_agent_slots: dict[str, int] = {}
    priority_yield_helper_claims: dict[str, int] = {}
    for run_id in list(workers):
        # Retry/fallback launch can replace the nested worker map on save.
        workers = state.setdefault("workers", {})
        worker = workers.get(run_id)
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
            continue
        # These records already have a durable terminal disposition. Re-reading
        # their old marker/log after a later re-review or reviewer reopen must
        # never count the same run again or reassign the current lifecycle.
        lifecycle_status = str(worker.get("status") or "").lower()
        markers_checked = False
        if lifecycle_status in TERMINAL_WORKER_STATUSES:
            # A failed runner marker may arrive while the lifecycle record
            # still says `completed`, and a failed lifecycle record can be
            # persisted before its queue lease is finalized. Read the marker
            # before applying the historical-terminal fast path so neither
            # case keeps a queue event or provider failure unseen.
            marker_changed = update_worker_runtime_markers(worker)
            markers_checked = True
            if marker_changed:
                poll_counts["marker_updates"] += 1
                changed = True
            runner_reports_failure = _runner_reports_failure(worker)
            helper_disposition, helper_claim_changed = _reconcile_helper_claim(
                config,
                worker,
                task_map,
                now=now,
                alive=False,
                runner_reports_failure=runner_reports_failure,
            )
            if helper_claim_changed:
                poll_counts[
                    "helper_claim_renewals"
                    if helper_disposition == "valid"
                    else "helper_claim_releases"
                ] += 1
                changed = True
            queue_event_id = worker.get("queue_event_id")
            queue_record = (
                (state.get("queue") or {}).get("events", {}).get(queue_event_id)
                if queue_event_id
                else None
            )
            queue_status = str((queue_record or {}).get("status") or "").lower()
            queue_unsettled = isinstance(queue_record, dict) and queue_status not in {
                "completed",
                "failed",
                "done",
            }
            if lifecycle_status == "failed" and queue_unsettled:
                if _owner_exit_has_live_writers(
                    config, state, worker, task_map.get(str(worker.get("task_id") or ""))
                ):
                    changed = True
                    continue
                if not pid_is_alive(worker.get("pid")):
                    preserve_dead_worker_worktree(
                        config,
                        state,
                        worker,
                        task=task_map.get(str(worker.get("task_id") or "")),
                        trigger="runner_failed",
                    )
                failure_reason = str(worker.get("last_error") or GENERIC_WORKER_EXIT_REASON)
                finalize_queue_event_record(config, state, worker, "failed", failure_reason)
                changed = True
            if not queue_unsettled or lifecycle_status != "completed" or not runner_reports_failure:
                # A run settled without its seal being judged (superseded, reaped,
                # or closed at boot) still answers for the block it recorded. A
                # block the checkout has left behind is final: do not inspect the
                # whole tree again on every poll for the same answer.
                refusal = worker.get("handoff_return_refusal")
                if (
                    worker.get("progress_outcome") != "handoff_seal_rejected"
                    and not str(refusal or "").startswith("seal_mismatch:")
                    and _own_handoff_block(state, worker) is not None
                    and (
                        _return_unsealed_review_to_owner(config, state, worker, task_map)[0]
                        or worker.get("handoff_return_refusal") != refusal
                    )
                ):
                    changed = True
                elif _recover_settled_owner_work(config, state, worker, task_map):
                    changed = True
                continue
        previous_last_event_at = worker.get("last_event_at")
        previous_last_process_activity_at = worker.get("last_process_activity_at")
        previous_worktree_activity_at = (
            (worker.get("worktree_activity") or {}).get("last_activity_at")
            if isinstance(worker.get("worktree_activity"), dict)
            else None
        )
        if worker.get("queue_event_id") and worker.get("queue_event_id") not in valid_queue_event_ids:
            if (
                worker.get("status") in {"running", "waiting_approval", "retry_backoff", "manual_pending", "stalled"}
                and not pid_is_alive(worker.get("pid"))
                and not worker_writers_are_alive(worker)
            ):
                task_status = str(task_map.get(worker.get("task_id"), {}).get("status") or "").lower()
                # Preserve before the record is dropped, not after: `workers.pop`
                # is the last moment anything knows where this worker's
                # workspace was.
                preserve_dead_worker_worktree(
                    config,
                    state,
                    worker,
                    task=task_map.get(worker.get("task_id")),
                    trigger="orphaned_queue_event",
                )
                workers.pop(run_id, None)
                write_activity_log(
                    config,
                    {
                        "type": "worker_reaped",
                        "provider": worker.get("provider"),
                        "task_id": worker.get("task_id"),
                        "message": (
                            "Dropped orphaned worker after its queue event disappeared; open tasks will be redispatched."
                            if task_status in {"todo", "in_progress", "review", "blocked"}
                            else "Dropped orphaned worker after its queue event disappeared."
                        ),
                        "worker_run_id": worker.get("run_id"),
                    },
                )
                changed = True
                continue
        if not markers_checked:
            marker_changed = update_worker_runtime_markers(worker)
            if marker_changed:
                poll_counts["marker_updates"] += 1
                changed = True
        runner_reports_failure = _runner_reports_failure(worker)
        if not runner_reports_failure:
            update_from_log(config, worker)
        worktree_activity_changed = observe_worker_worktree_activity(
            config,
            state,
            worker,
            task_map.get(str(worker.get("task_id") or "")),
            now=now,
        )
        if worktree_activity_changed:
            changed = True
        try:
            adopted_approval = (
                correlate_deferred_tool_approval(config, worker, approval_state)
                if not runner_reports_failure
                else None
            )
        except Exception as error:  # pragma: no cover - queue write failures must fail closed, not crash
            adopted_approval = None
            write_activity_log(
                config,
                {
                    "type": "worker_deferred_approval_failed",
                    "provider": worker.get("provider"),
                    "task_id": worker.get("task_id"),
                    "message": f"Could not record deferred tool approval for {run_id}: {error}",
                    "worker_run_id": run_id,
                },
            )
        if adopted_approval is not None:
            bucket = pending_by_run if adopted_approval.get("status") == "pending" else resolved_by_run
            bucket.setdefault(run_id, []).append(adopted_approval)
            approval_state.setdefault(
                "pending" if adopted_approval.get("status") == "pending" else "history", []
            ).append(adopted_approval)
            changed = True
        process_alive = pid_is_alive(worker.get("pid"))
        runner_reports_failure = _runner_reports_failure(worker)
        if runner_reports_failure and process_alive:
            # A runner publishes its failed marker immediately before the
            # wrapper exits. Stop a lingering wrapper before preserving the
            # worktree so no process can write while it is being copied.
            terminate_worker_pid(worker.get("pid"))
        stop_reason = worker.get("supervisor_stop_reason")
        alive = process_alive and not runner_reports_failure and not stop_reason
        worktree_preserved = False
        observed_task = task_map.get(str(worker.get("task_id") or ""))
        writers_remain = not alive and exit_is_held(
            config, state, worker, observed_task, process_alive=process_alive
        )
        if not alive and not writers_remain and worker.get("status") in OWNER_EXIT_STATUSES:
            # This poll read the board before it saw the exit, and the run may
            # have submitted in between. Its writers are gone, so what the
            # board says now is what every branch below has to settle.
            live_task = worker_workspace.canonical_task_record(config, worker.get("task_id"))
            if live_task is not None:
                task_map[str(worker.get("task_id"))] = live_task

        # Bind the result before releasing this run's helper claim. A replacement
        # generation must never inherit its exit or its failure.
        dispatched_task = worker_dispatch_task_snapshot(worker)
        dispatched_claim = dispatched_task.get("helper_execution_lease")
        is_bound_helper = (
            str((worker.get("request_snapshot") or {}).get("reason") or "")
            == "helper_claim_dispatch"
            and isinstance(dispatched_claim, dict)
        )
        assignment_matches = worker_matches_current_assignment(config, worker, task_map)
        if is_bound_helper:
            # The generic assignment predicate only knows claimant/lease
            # liveness. Helper workers additionally require the dispatch
            # generation and run binding, otherwise an old worker can keep a
            # replacement helper's claim alive.
            assignment_matches = _helper_claim_dispatch_matches(
                config,
                worker,
                task_map.get(str(worker.get("task_id") or "")),
            )
        elif not assignment_matches and alive:
            assignment_matches = _helper_worker_runtime_assignment_is_valid(
                config,
                worker,
                task_map,
                now,
            )

        helper_disposition, helper_claim_changed = _reconcile_helper_claim(
            config,
            worker,
            task_map,
            now=now,
            alive=alive or writers_remain,
            runner_reports_failure=runner_reports_failure,
        )
        # The exit of a stopped helper belongs to the original lease.
        # A still-running helper must retain a valid claim after renewal.
        if alive and helper_disposition == "invalid":
            assignment_matches = False
        if helper_claim_changed:
            poll_counts[
                "helper_claim_renewals"
                if helper_disposition == "valid"
                else "helper_claim_releases"
            ] += 1
            changed = True

        def preserve_worker_worktree_once(
            trigger: str,
            *,
            current_worker: dict[str, Any] = worker,
        ) -> None:
            nonlocal worktree_preserved
            if worktree_preserved:
                return
            preserve_dead_worker_worktree(
                config,
                state,
                current_worker,
                task=task_map.get(str(current_worker.get("task_id") or "")),
                trigger=trigger,
            )
            worktree_preserved = True

        if writers_remain:
            changed = True
            continue
        worker.pop("exit_waits_for_writers_since", None)
        if not alive:
            preserve_worker_worktree_once(
                "runner_failed" if runner_reports_failure else "missing_process"
            )
        # One proof for every settlement branch below. It only routes a finished
        # owner to the original settlement; running eligibility stays strict.
        local_handoff_verified = (
            not alive
            and not runner_reports_failure
            and worker_workspace.terminal_local_handoff(
                config,
                state,
                worker,
                observed_task,
                has_pending_approval=bool(pending_by_run.get(run_id)),
            ).verified
        )
        decided = resolved_by_run.get(run_id)
        if decided and not alive:
            # The tick read the queue before this exit was seen, so read again
            # what became of the approval.
            decided[-1] = next(
                (
                    item
                    for item in load_approval_state(config).get("history", [])
                    if item.get("approval_id") == decided[-1].get("approval_id")
                ),
                decided[-1],
            )
            if (
                worker.get("status") in {"running", "stalled"}
                and _approval_is_unused(decided[-1])
                and decided[-1].get("approval_id") != worker.get("last_approval_id")
                and not pending_by_run.get(run_id)
                and worker_supports_approval_resume(config, worker)
                and not queue_event_moved_from_worker(state, worker)
                and not (
                    is_structured_successful_worker(worker)
                    and successful_worker_exit_outcome(
                        worker,
                        task_map.get(str(worker.get("task_id") or ""), {}),
                        terminal_statuses={
                            str(value).lower()
                            for value in ready_dispatch_settings(config).get(
                                "worker_terminal_statuses", ["done", "review_approved"]
                            )
                        },
                        local_handoff_verified=local_handoff_verified,
                    )
                    != "no_progress"
                )
            ):
                # It was alive when the allow landed and stopped without using
                # it. Park it again so the verdict below waits until its process
                # is gone and then resumes it once.
                worker["status"] = "suspended_approval"
                changed = True
        exit_seal = None
        if not alive and worker.get("status") in OWNER_EXIT_STATUSES:
            returned, exit_seal = _return_unsealed_review_to_owner(config, state, worker, task_map)
            if returned:
                changed = True
                continue
        if not alive and str(worker.get("status") or "").lower() == "stalled":
            current_task = task_map.get(str(worker.get("task_id") or ""), {})
            terminal_statuses = {
                str(value).lower()
                for value in ready_dispatch_settings(config).get(
                    "worker_terminal_statuses", ["review", "done", "review_approved"]
                )
            }
            progress_outcome = successful_worker_exit_outcome(
                worker,
                current_task,
                terminal_statuses=terminal_statuses,
                local_handoff_verified=local_handoff_verified,
            )
            if _zero_exit_quota_failure(config, worker, current_task, progress_outcome):
                # Its provider ran out of quota. Settle the exit like that of
                # any other running worker, so the pause is written below.
                worker["status"] = "running"
                changed = True
        if not alive and str(worker.get("status") or "").lower() == "stalled":
            if progress_outcome in {"lifecycle_complete", "review_decided", "incremental_progress"}:
                worker["status"] = "completed"
                worker["progress_outcome"] = progress_outcome
                message = (
                    "Reaped dead stalled worker after its task board state advanced; capacity released."
                    if progress_outcome != "incremental_progress"
                    else "Reaped dead stalled worker after recording incremental task progress; capacity released."
                )
                queue_status = "completed"
            else:
                worker["status"] = "failed"
                message = stop_reason or (
                    "Reaped dead stalled worker with no durable task progress; capacity released for redispatch."
                )
                worker["last_error"] = message
                queue_status = "failed"
            worker["last_event_at"] = utc_now()
            # Runs for both outcomes. A worker that reached "incremental
            # progress" still died holding whatever it had not committed, and
            # the helper declines cheaply (`nothing_to_preserve`) when the
            # worktree is clean -- so there is no reason to gamble on which
            # exits leave work behind.
            preserve_worker_worktree_once(f"reaped_dead_stalled_worker:{queue_status}")
            finalize_queue_event_record(
                config,
                state,
                worker,
                queue_status,
                None if queue_status == "completed" else message,
            )
            write_activity_log(
                config,
                {
                    "type": "worker_reaped" if queue_status == "completed" else "worker_failed",
                    "provider": worker.get("provider"),
                    "task_id": worker.get("task_id"),
                    "message": message,
                    "worker_run_id": worker.get("run_id"),
                    "progress_outcome": progress_outcome,
                },
            )
            changed = True
            continue
        if alive and worker.get("status") in active_statuses and worker.get("last_heartbeat_at"):
            if not worker_heartbeat_is_stale(config, worker, now):
                refresh_worker_lease(config, worker, now)
                poll_counts["lease_refreshes"] += 1
                if worker.get("queue_event_id") and not queue_event_moved_from_worker(state, worker):
                    record = queue_event_record(state, worker["queue_event_id"])
                    record["lease_owner"] = worker.get("run_id")
                    record["lease_expires_at"] = queue_lease_expiry(config, now)
        stop_before_sealing = (
            alive
            and bool(worker.get("queue_event_id"))
            and not assignment_matches
            and _owner_run_with_card_in_review(config, worker, task_map.get(str(worker.get("task_id") or "")))
        )
        if (
            alive
            and worker.get("status") in active_statuses
            and not stop_before_sealing
            and worker_lease_is_expired(config, worker, now)
        ):
            terminate_worker_pid(worker.get("pid"))
            worker["status"] = "failed"
            worker["last_event_at"] = utc_now()
            worker["last_error"] = "Worker lease expired after heartbeat became stale."
            write_activity_log(
                config,
                {
                    "type": "worker_failed",
                    "provider": worker.get("provider"),
                    "task_id": worker.get("task_id"),
                    "message": worker["last_error"],
                    "worker_run_id": worker.get("run_id"),
                },
            )
            finalize_queue_event_record(config, state, worker, "failed", worker["last_error"])
            poll_counts["expired_lease_workers_failed"] += 1
            changed = True
            continue
        last_event_advanced = bool(
            previous_last_event_at
            and worker.get("last_event_at")
            and worker.get("last_event_at") > previous_last_event_at
        )
        process_activity_advanced = bool(
            worker.get("last_process_activity_at")
            and worker.get("last_process_activity_at") > str(previous_last_process_activity_at or "")
        )
        current_worktree_activity_at = (
            (worker.get("worktree_activity") or {}).get("last_activity_at")
            if isinstance(worker.get("worktree_activity"), dict)
            else None
        )
        worktree_activity_advanced = bool(
            current_worktree_activity_at
            and current_worktree_activity_at > str(previous_worktree_activity_at or "")
        )
        # Parked on an event it lost: nothing here can wake it, and process_queue
        # waits for it. A dead running worker still goes on to have its exit
        # classified, since a real quota failure must still fence its pool.
        if (
            not alive
            and worker.get("status") in {"fallback", "manual_pending", "waiting_approval", "suspended_approval", "retry_backoff"}
            and supersede_worker_without_queue_event(config, state, worker)
        ):
            changed = True
            continue
        # Older runtimes parked worker retries on disk. Never replay those
        # requests automatically or charge a moved task for a former worker.
        if not alive and worker.get("status") == "retry_backoff":
            if pending_by_run.get(worker.get("run_id")):
                continue
            if supersede_worker_without_execution_authority(config, state, worker):
                changed = True
                continue
        if (worker.get("status") == "manual_pending" and not alive and not runner_reports_failure
                and worker.get("mode") == "file_inbox" and worker.get("run_id")
                and not pending_by_run.get(worker["run_id"])
                and task_map.get(worker.get("task_id"), {}).get("supervisor_retry") == worker["run_id"]):
            if supersede_worker_without_execution_authority(config, state, worker):
                changed = True
                continue
            changed = requeue_stale_manual_pending_worker(
                config, state, worker, reason="Supervisor requested a fresh dispatch."
            ) or changed
            continue
        accepted_dead_worker_transition = local_handoff_verified
        if (
            not accepted_dead_worker_transition
            and not assignment_matches
            and not alive
            and worker_runner_succeeded(worker)
        ):
            accepted_dead_worker_transition = successful_worker_exit_outcome(
                worker,
                task_map.get(str(worker.get("task_id") or ""), {}),
                terminal_statuses={
                    str(value).lower()
                    for value in ready_dispatch_settings(config).get(
                        "worker_terminal_statuses", ["done", "review_approved"]
                    )
                },
            ) in {"lifecycle_complete", "review_decided"}
        if (
            worker.get("queue_event_id")
            and not assignment_matches
            and not accepted_dead_worker_transition
        ):
            if worker.get("status") == "superseded":
                continue
            # A worker that just advanced its own task keeps a fresh heartbeat
            # while it tears down the CLI/MCP session and flushes its final
            # canonical status write. SIGTERM-ing it here truncates that
            # un-landed lifecycle write and forces a wasteful redispatch (the
            # observed owner->review->reopen churn). Defer the supersede while
            # the worker is alive with a fresh heartbeat, up to a bounded grace
            # window, so it can exit on its own and be reconciled cleanly on a
            # later poll. Stalled/dead workers (no fresh heartbeat) still
            # supersede immediately.
            heartbeat_is_fresh = bool(worker.get("last_heartbeat_at")) and not worker_heartbeat_is_stale(
                config, worker, now
            )
            grace_seconds = max(0, int(worker_runtime_settings(config).get("supersede_grace_seconds", 120)))
            if alive and heartbeat_is_fresh and grace_seconds > 0 and not is_bound_helper:
                deferred_since = _parse_iso_utc(str(worker.get("supersede_deferred_since") or ""))
                if deferred_since is None:
                    worker["supersede_deferred_since"] = utc_now()
                    poll_counts["supersede_deferrals"] += 1
                    write_activity_log(
                        config,
                        {
                            "type": "worker_supersede_deferred",
                            "provider": worker.get("provider"),
                            "task_id": worker.get("task_id"),
                            "message": (
                                "Deferred supersede: worker is still alive with a fresh heartbeat after its "
                                "task responsibility moved on; letting it finish and flush its lifecycle write."
                            ),
                            "worker_run_id": worker.get("run_id"),
                        },
                    )
                    changed = True
                    continue
                elapsed = (now - deferred_since.astimezone(UTC)).total_seconds()
                if elapsed < grace_seconds:
                    # Still within the grace window; wait for the next poll.
                    continue
                # Grace exhausted: the worker is not exiting on its own, so fall
                # through and reclaim it as before.
            if stop_before_sealing:
                # A seal taken now would miss whatever the owner still writes on
                # its way out. Stop it and keep the run active, which also keeps
                # the reviewer out, until a later poll sees it dead and seals it.
                terminate_worker_writers(worker)
                changed = True
                continue
            worker.pop("supersede_deferred_since", None)
            preserve_worker_worktree_once("worker_superseded:assignment_moved")
            if alive:
                terminate_worker_pid(worker.get("pid"))
            worker["status"] = "superseded"
            worker["last_event_at"] = utc_now()
            worker["last_error"] = "Worker superseded after task responsibility moved to another agent."
            finalize_queue_event_record(
                config,
                state,
                worker,
                "completed",
                worker["last_error"],
            )
            write_activity_log(
                config,
                {
                    "type": "worker_superseded",
                    "provider": worker.get("provider"),
                    "task_id": worker.get("task_id"),
                    "message": worker["last_error"],
                    "worker_run_id": worker.get("run_id"),
                },
            )
            console_log(
                f"worker superseded: task={worker.get('task_id')} provider={worker.get('provider')} run={worker.get('run_id')}",
                quiet=SUPERVISOR_LOG_QUIET,
            )
            changed = True
            continue
        # The query may propose a candidate reservation, but it becomes real
        # only after the existing safe-boundary check permits interruption.
        # It judges provider readiness on this poll's own report, not on a
        # file some other writer left. Do not put these transient keys in the
        # persisted runtime state.
        preemption_view = {
            **state,
            "_priority_yield_task_ids": set(priority_yields),
            "_priority_yield_agent_slots": dict(priority_yield_agent_slots),
            "_priority_yield_helper_claims": dict(priority_yield_helper_claims),
            "_provider_report": provider_report,
        }
        if (
            alive
            and worker.get("queue_event_id")
            and worker.get("status") in active_statuses
            and not local_handoff_verified
            and higher_priority_ready_task_exists(config, worker, task_map, preemption_view)
        ):
            if not worker_can_be_preempted(config, worker, task_map, state, now=now):
                continue
            priority_yields.update(preemption_view["_priority_yield_task_ids"])
            priority_yield_agent_slots.update(preemption_view["_priority_yield_agent_slots"])
            priority_yield_helper_claims.update(preemption_view["_priority_yield_helper_claims"])
            preserve_worker_worktree_once("preempted_priority_escalation")
            terminate_worker_pid(worker.get("pid"))
            worker["status"] = "superseded"
            worker["last_event_at"] = utc_now()
            worker["last_error"] = "Worker superseded to prioritize higher-priority review/finalize work."
            finalize_queue_event_record(
                config,
                state,
                worker,
                "completed",
                worker["last_error"],
            )
            sync_preempted_task_status(config, worker)
            write_activity_log(
                config,
                {
                    "type": "worker_superseded",
                    "provider": worker.get("provider"),
                    "task_id": worker.get("task_id"),
                    "message": worker["last_error"],
                    "worker_run_id": worker.get("run_id"),
                },
            )
            console_log(
                f"worker superseded for priority escalation: task={worker.get('task_id')} provider={worker.get('provider')} run={worker.get('run_id')}",
                quiet=SUPERVISOR_LOG_QUIET,
            )
            changed = True
            continue
        if (
            not alive
            and worker.get("queue_event_id")
            and worker.get("status") in {"fallback", "manual_pending", "retry_backoff", "stalled", "waiting_approval", "suspended_approval"}
            and not worker_matches_current_assignment(config, worker, task_map)
        ):
            # Same reason as the orphaned-queue-event drop above: the record is
            # about to be deleted, and it is the only thing that knows where the
            # workspace is. Reassigning the task does not make whatever this
            # dead worker had written worth losing.
            #
            # Called directly rather than through `preserve_worker_worktree_once`
            # so the ordering stays visible to a reader (and to the AST guard in
            # `test_the_orphan_path_preserves_before_the_record_disappears`), but
            # gated on the same flag: every worker reaching this branch is `not
            # alive` and was therefore already preserved above. The helper is not
            # idempotent -- each call mints a fresh UUID backup directory and a
            # second `worker_death_worktree_preserved` activity entry -- so an
            # unconditional call here duplicated both for the one path that is
            # supposed to be the safety net.
            if not worktree_preserved:
                preserve_dead_worker_worktree(
                    config,
                    state,
                    worker,
                    task=task_map.get(str(worker.get("task_id") or "")),
                    trigger="assignment_moved",
                )
                worktree_preserved = True
            workers.pop(run_id, None)
            finalize_queue_event_record(
                config,
                state,
                worker,
                "completed",
                "Dropped stale worker after task ownership/review assignment moved to another agent.",
            )
            write_activity_log(
                config,
                {
                    "type": "worker_reaped",
                    "provider": worker.get("provider"),
                    "task_id": worker.get("task_id"),
                    "message": "Dropped stale worker after task responsibility moved to another agent.",
                    "worker_run_id": worker.get("run_id"),
                },
            )
            changed = True
            continue
        # The stale-assignment reaping above is the only thing a handed-off parent
        # still participates in.  Past this point the loop classifies failures from
        # the worker's own log, which for a `fallback` parent still shows the very
        # failure that triggered the fallback -- replaying it would re-streak the
        # task and can reassign it away from the successor that is running now.
        if str(worker.get("status") or "").lower() in HANDED_OFF_WORKER_STATUSES:
            continue
        pending = pending_by_run.get(worker["run_id"], [])
        resolved = resolved_by_run.get(worker["run_id"], [])
        if pending:
            if not alive and (
                runner_reports_failure or not worker_supports_approval_resume(config, worker)
            ):
                worker["status"] = "failed"
                worker["deferred_action"] = None
                worker["deferred_tool_use"] = None
                worker["last_event_at"] = utc_now()
                worker["last_error"] = "Worker exited while waiting for approval."
                for approval in pending:
                    approval_id = approval.get("approval_id")
                    if not approval_id:
                        continue
                    try:
                        resolve_approval(
                            config,
                            approval_id,
                            decision="deny",
                            note="Auto-denied because the worker exited before approval could be applied.",
                            remember=False,
                        )
                    except KeyError:
                        pass
                write_activity_log(
                    config,
                    {
                        "type": "worker_failed",
                        "provider": worker.get("provider"),
                        "task_id": worker.get("task_id"),
                        "message": worker["last_error"],
                        "worker_run_id": worker["run_id"],
                    },
                )
                finalize_queue_event_record(config, state, worker, "failed", worker["last_error"])
                changed = True
                continue
            approval = pending[0]
            next_status = "waiting_approval" if alive else "suspended_approval"
            if worker.get("status") != next_status:
                worker["status"] = next_status
                worker["deferred_action"] = approval.get("approval_id")
                worker["last_event_at"] = approval.get("created_at") or worker.get("last_event_at") or utc_now()
                write_activity_log(
                    config,
                    {
                        "type": "worker_waiting_approval",
                        "provider": worker.get("provider"),
                        "task_id": worker.get("task_id"),
                        "message": (
                            f"Worker suspended for approval {approval.get('approval_id')}"
                            if next_status == "suspended_approval"
                            else f"Worker waiting on approval {approval.get('approval_id')}"
                        ),
                        "worker_run_id": worker["run_id"],
                        "approval_id": approval.get("approval_id"),
                    },
                )
                if worker.get("queue_event_id") and not queue_event_moved_from_worker(state, worker):
                    queue_event_record(state, worker["queue_event_id"])["status"] = "manual_pending"
                changed = True
            continue

        if worker.get("status") in {"waiting_approval", "suspended_approval"} and resolved and not worker.get("protected_resume_refused"):
            latest = resolved[-1]
            if latest.get("approval_id") != worker.get("last_approval_id"):
                if process_alive and (not alive or worker.get("deferred_tool_use")):
                    # Still exiting, with nothing left in it to take the answer:
                    # the runner reported failure, or `tool_deferred` ended the
                    # session's turn. Leave the decision unrecorded until it has
                    # exited, so the settlement below can neither overlap it nor
                    # lose the one resume the approval allows.
                    continue
                if not (alive and _approval_is_unused(latest)):
                    # Recording an allow rules out resuming with it, so a live
                    # worker that has not used its allow keeps it open.
                    worker["last_approval_id"] = latest.get("approval_id")
                if alive:
                    # The approval call this process is waiting on hands it the
                    # decision, allow or deny. Nothing is started or failed here;
                    # the parked-status branch below returns it to running.
                    if supersede_worker_without_execution_authority(config, state, worker):
                        preserve_worker_worktree_once("worker_superseded:execution_authority")
                        terminate_worker_pid(worker.get("pid"))
                        changed = True
                        continue
                    if worker.get("queue_event_id") and not queue_event_moved_from_worker(state, worker):
                        record = queue_event_record(state, worker["queue_event_id"])
                        if record.get("status") == "manual_pending":
                            record["status"] = "started"
                elif latest.get("decision") == "allow" and latest.get("resume_override_consumed_at"):
                    # The process used this allow before it exited. Settle the
                    # exit like that of any other running worker.
                    worker["status"] = "running"
                    worker["deferred_action"] = None
                    worker["deferred_tool_use"] = None
                elif (
                    latest.get("decision") == "allow"
                    and provider_uses_claude_cli(config, worker.get("provider"))
                    and not queue_event_moved_from_worker(state, worker)
                ):
                    # This poll's assignment check read the board when the tick began.
                    if supersede_worker_without_execution_authority(config, state, worker):
                        preserve_worker_worktree_once("worker_superseded:execution_authority")
                        changed = True
                        continue
                    # The new runner publishes to the same marker file. Remove the
                    # exited one's before the launch, or a poll that runs before
                    # the first publish would read that exit as the new session's.
                    marker_path = worker.get("runner_status_path") or (worker.get("metadata") or {}).get(
                        "runner_status_path"
                    )
                    if marker_path:
                        Path(str(marker_path)).unlink(missing_ok=True)
                    resumed = resume_claude_worker(config, worker, provider_report, approval=latest)
                    changed = True
                    if resumed:
                        for field in ("runner_status", "exit_code", "runner_finished_at", "runner_signal", "signal"):
                            worker.pop(field, None)
                        # None, not pop: the saved copy would bring it back.
                        worker["supervisor_stop_reason"] = None
                        # Only a session that actually started again is reported
                        # as resumed; a refused one is failed below instead.
                        write_activity_log(
                            config,
                            {
                                "type": "worker_resumed",
                                "provider": worker.get("provider"),
                                "task_id": worker.get("task_id"),
                                "message": f"Resumed worker after approval {latest.get('approval_id')}",
                                "worker_run_id": worker["run_id"],
                                "approval_id": latest.get("approval_id"),
                                "command": resumed.get("command"),
                                "log_path": resumed.get("log_path"),
                                "allowed_tools": resumed.get("allowed_tools"),
                            },
                        )
                        continue
                if not alive and latest.get("decision") == "deny":
                    worker["status"] = "failed"
                    worker["last_event_at"] = utc_now()
                    write_activity_log(
                        config,
                        {
                            "type": "worker_failed",
                            "provider": worker.get("provider"),
                            "task_id": worker.get("task_id"),
                            "message": latest.get("note") or "Worker approval denied.",
                            "worker_run_id": worker["run_id"],
                            "approval_id": latest.get("approval_id"),
                        },
                    )
                    finalize_queue_event_record(config, state, worker, "failed", latest.get("note") or "Worker approval denied.")
                    changed = True
                    continue
            changed = True

        if worker.get("protected_resume_refused"):
            # Keep the original runner and its slot tracked across polls until exit.
            if process_alive:
                continue
            refused = worker.pop("protected_resume_refused")
            changed = True
            worker["status"] = "failed"
            worker["last_event_at"] = utc_now()
            message = f"Protected resume refused: {refused}"
            write_activity_log(
                config,
                {
                    "type": "worker_failed",
                    "provider": worker.get("provider"),
                    "task_id": worker.get("task_id"),
                    "message": message,
                    "worker_run_id": worker["run_id"],
                    "approval_id": worker.get("last_approval_id"),
                },
            )
            finalize_queue_event_record(config, state, worker, "failed", message)
            continue

        current_status = worker.get("status")
        if current_status in {"waiting_approval", "suspended_approval"} and not pending:
            worker["deferred_action"] = None
            worker["deferred_tool_use"] = None
            if not resolved:
                worker["last_approval_id"] = None
            if alive:
                worker["status"] = "running"
                worker["last_event_at"] = utc_now()
            else:
                worker["status"] = "failed"
                worker["last_event_at"] = utc_now()
                worker["last_error"] = (
                    "Approval state disappeared before the worker could resume."
                    if current_status == "waiting_approval"
                    else "Approval state disappeared before the suspended worker could resume."
                )
                write_activity_log(
                    config,
                    {
                        "type": "worker_failed",
                        "provider": worker.get("provider"),
                        "task_id": worker.get("task_id"),
                        "message": worker["last_error"],
                        "worker_run_id": worker["run_id"],
                    },
                )
                finalize_queue_event_record(config, state, worker, "failed", worker["last_error"])
            changed = True

        if alive:
            if worker.get("status") == "stalled" and (
                last_event_advanced or process_activity_advanced or worktree_activity_advanced
            ):
                worker["status"] = "running"
                write_activity_log(
                    config,
                    {
                        "type": "worker_recovered",
                        "provider": worker.get("provider"),
                        "task_id": worker.get("task_id"),
                        "message": "Worker produced output, process, or worktree activity after being marked stalled; status restored to running.",
                        "worker_run_id": worker["run_id"],
                    },
                )
                console_log(
                    f"worker recovered: task={worker.get('task_id')} provider={worker.get('provider')} run={worker.get('run_id')}",
                    quiet=SUPERVISOR_LOG_QUIET,
                )
                changed = True
                continue
            # Second, much slower tier.  The stall timer above trusts any counter
            # movement, which a CLI blocked forever on an unterminated shell
            # command still produces.  Storage I/O is what such a process stops
            # producing, so a worker that has written nothing for an hour is hung
            # even though it looks busy.  The window is long on purpose: a worker
            # waiting on a slow model reply is also quiet, just not for this long.
            disk_activity_dt = parse_iso_timestamp(str(worker.get("last_disk_activity_at") or ""))
            if hard_inactivity_after > 0 and disk_activity_dt is not None:
                inactive_seconds = (now - disk_activity_dt.astimezone(UTC)).total_seconds()
                if inactive_seconds >= hard_inactivity_after:
                    _stop_hung_worker(
                        config,
                        worker,
                        f"Worker produced no storage activity for {int(inactive_seconds)} seconds "
                        "while still reporting heartbeats; terminated for redispatch.",
                    )
                    changed = True
                    continue
            activity_times = [
                parse_iso_timestamp(str(value or ""))
                for value in (
                    worker.get("last_event_at"),
                    worker.get("last_process_activity_at"),
                    current_worktree_activity_at,
                )
            ]
            activity_times = [value.astimezone(UTC) for value in activity_times if value is not None]
            if activity_times:
                last_dt = max(activity_times)
                stalled_for_seconds = (now - last_dt).total_seconds()
                if worker.get("status") == "stalled" and stalled_for_seconds >= stall_after * 2:
                    _stop_hung_worker(
                        config,
                        worker,
                        f"Worker remained stalled for {int(stalled_for_seconds)} seconds "
                        "and was terminated for redispatch.",
                    )
                    changed = True
                    continue
                if (now - last_dt).total_seconds() >= stall_after and worker.get("status") != "stalled":
                    worker["status"] = "stalled"
                    write_activity_log(
                        config,
                        {
                            "type": "worker_stalled",
                            "provider": worker.get("provider"),
                            "task_id": worker.get("task_id"),
                            "message": f"Worker appears stalled after {int(stall_after)} seconds.",
                            "worker_run_id": worker["run_id"],
                        },
                    )
                    changed = True
            continue

        runner_succeeded = is_structured_successful_worker(worker)
        current_task = task_map.get(worker.get("task_id"), {})
        terminal_statuses = {
            str(value).lower()
            for value in ready_dispatch_settings(config).get(
                "worker_terminal_statuses", ["done", "review_approved"]
            )
        }
        success_outcome = (
            successful_worker_exit_outcome(
                worker,
                current_task,
                terminal_statuses=terminal_statuses,
                local_handoff_verified=local_handoff_verified,
            )
            if runner_succeeded
            else None
        )
        # A structured zero-exit runner may legitimately skip log-based failure
        # detection even when it has not satisfied the task postcondition yet.
        # Keep failure-scan eligibility separate from the completion outcome so
        # the no-progress path below can still record and reassign the task.
        # The one exception is a provider quota banner.
        failure_reason = (
            _zero_exit_quota_failure(config, worker, current_task, success_outcome)
            if runner_succeeded
            else detect_worker_failure(worker)
        )
        if failure_reason and worker.get("status") != "failed":
            failure = classify_worker_failure(config, worker, failure_reason)
            failure_summary = summarize_failure_reason(failure_reason, str(worker.get("provider") or worker.get("agent_id") or ""))
            raw_ref = write_failure_evidence(
                config,
                worker=worker,
                reason=failure_reason,
                failure_kind=str(failure.get("kind") or ""),
            )
            record_task_failure_streak(
                state,
                worker,
                failure_reason,
                failure_kind=str(failure.get("kind") or ""),
                config=config,
            )
            console_log(
                f"worker failure: provider={worker.get('provider')} task={worker.get('task_id')} kind={failure.get('label')} transient={'yes' if failure.get('transient') else 'no'} reason={failure_reason}",
                quiet=SUPERVISOR_LOG_QUIET,
            )
            failure_kind = str(failure.get("kind") or "")
            if should_pause_dispatch_for_failure_kind(failure_kind):
                mark_provider_dispatch_paused(
                    config,
                    state,
                    str(worker.get("provider") or worker.get("agent_id") or ""),
                    failure_reason,
                    task_id=str(worker.get("task_id") or ""),
                    worker_run_id=str(worker.get("run_id") or ""),
                    failure_kind=str(failure.get("kind") or ""),
                    pause_kind=failure_kind,
                    raw_ref=raw_ref,
                    worker=worker,
                )
            if is_terminal_quota_failure_kind(failure_kind):
                fence_account_pool_workers(config, state, worker, failure_reason)
                # `fence_account_pool_workers` skips the triggering run, so this
                # is the one worker in the fenced pool that never received the
                # deferred handoff its siblings get. Changing the canonical owner
                # while this run's writers are still mutating the worktree
                # strands the final bytes: the successor is granted a lease whose
                # dirt fingerprint no longer matches, and `finalize_queue_event_record`
                # below marks the event completed, so no later poll comes back for
                # it. Fence it exactly like a sibling instead and let the
                # `pending_fence` path in `poll_workers` / `reconcile_runtime_on_boot`
                # preserve the worktree once the writers are confirmed dead.
                if worker_writers_are_alive(worker):
                    terminate_worker_writers(worker)
                if worker_writers_are_alive(worker):
                    worker["pending_fence"] = {
                        "pool_id": agent_account_pool_id(
                            config, worker_logical_dispatch_agent_id(config, worker)
                        ),
                        "reason": failure_reason,
                        "fenced_at": (worker.get("pending_fence") or {}).get("fenced_at")
                        or utc_now(),
                    }
                    worker["last_error"] = failure_summary.get("summary") or failure_reason
                    worker["last_error_raw_ref"] = raw_ref
                    worker["last_event_at"] = utc_now()
                    changed = True
                    continue

            worker["status"] = "failed"
            worker["last_error"] = failure_summary.get("summary") or failure_reason
            worker["last_error_raw_ref"] = raw_ref
            worker["last_event_at"] = utc_now()
            write_activity_log(
                config,
                {
                    "type": "worker_failed",
                    "provider": worker.get("provider"),
                    "task_id": worker.get("task_id"),
                    "message": failure_summary.get("summary") or failure_reason,
                    "worker_run_id": worker["run_id"],
                    "pr_url": worker.get("pr_url"),
                    "session_url": worker.get("session_url"),
                    "raw_ref": raw_ref,
                },
            )
            finalize_queue_event_record(config, state, worker, "failed", failure_summary.get("summary") or failure_reason)
            changed = True
            continue

        if (
            worker.get("status") not in {"completed", "failed", "manual_pending"}
            or runner_reports_failure
        ):
            if (
                not worker_was_terminated(worker)
                and not _has_explicit_failure_evidence(worker)
                and not failure_reason
                and worker_is_discussion_planning(worker)
            ):
                worker["status"] = "completed"
                worker["last_event_at"] = utc_now()
                clear_task_failure_streak(state, worker=worker, config=config)
                write_activity_log(
                    config,
                    {
                        "type": "worker_completed",
                        "provider": worker.get("provider"),
                        "task_id": worker.get("task_id"),
                        "message": "Discussion planning worker exited.",
                        "worker_run_id": worker["run_id"],
                        "pr_url": worker.get("pr_url"),
                        "session_url": worker.get("session_url"),
                    },
                )
                record_account_pool_canary_success(config, state, worker)
                finalize_queue_event_record(config, state, worker, "completed")
                changed = True
                continue
            if (
                not worker_was_terminated(worker)
                and not _has_explicit_failure_evidence(worker)
                and not failure_reason
                and worker_is_coordination_dispatch(worker)
            ):
                worker["status"] = "completed"
                worker["last_event_at"] = utc_now()
                clear_task_failure_streak(state, worker=worker, config=config)
                write_activity_log(
                    config,
                    {
                        "type": "worker_completed",
                        "provider": worker.get("provider"),
                        "task_id": worker.get("task_id"),
                        "message": "Coordination worker exited after completing its handoff step.",
                        "worker_run_id": worker["run_id"],
                        "pr_url": worker.get("pr_url"),
                        "session_url": worker.get("session_url"),
                    },
                )
                finalize_queue_event_record(config, state, worker, "completed")
                changed = True
                continue
            task_status = str(task_map.get(worker.get("task_id"), {}).get("status") or "").lower()
            terminal_statuses = {
                str(value).lower()
                for value in ready_dispatch_settings(config).get("worker_terminal_statuses", ["done", "review_approved"])
            }
            current_task = task_map.get(worker.get("task_id"), {})
            success_outcome = (
                successful_worker_exit_outcome(
                    worker,
                    current_task,
                    terminal_statuses=terminal_statuses,
                    local_handoff_verified=local_handoff_verified,
                )
                if runner_succeeded
                else None
            )
            if runner_succeeded and success_outcome in {"lifecycle_complete", "review_decided", "incremental_progress"}:
                request_snapshot = worker.get("request_snapshot")
                raw_dispatch_reason = (
                    request_snapshot.get("reason")
                    if isinstance(request_snapshot, dict)
                    else worker.get("reason")
                )
                dispatch_reason = str(raw_dispatch_reason or "").strip()
                # This is the owner-to-reviewer boundary, not a generic worker
                # exit hook.  Reviewers, helper claims, and coordination runs
                # must never create a continuation record for the task owner.
                needs_owner_handoff_seal = dispatch_reason in {
                    REASON_OWNED_READY,
                    REASON_OWNED_IN_PROGRESS,
                }
                handoff_seal = (
                    (exit_seal or seal_worker_handoff(config, state, worker, current_task))
                    if needs_owner_handoff_seal
                    else None
                )
                if handoff_seal is not None and not handoff_seal.accepted:
                    # The owner is already gone, so this must settle the run and
                    # release capacity. A submitted review was already offered
                    # back above; still being here means that was refused.
                    if str(current_task.get("status") or "").lower() == "review":
                        worker["status"] = "failed"
                        worker["last_event_at"] = utc_now()
                        worker["last_error"] = (
                            "Worker handoff seal could not atomically revoke review dispatch: "
                            f"{worker.get('handoff_return_refusal') or handoff_seal.reason}."
                        )
                        finalize_queue_event_record(config, state, worker, "failed", worker["last_error"])
                        write_activity_log(
                            config,
                            {
                                "type": "worker_failed",
                                "provider": worker.get("provider"),
                                "task_id": worker.get("task_id"),
                                "message": worker["last_error"],
                                "worker_run_id": worker.get("run_id"),
                            },
                        )
                    else:
                        record_unsealed_worker_handoff(config, state, worker, current_task, handoff_seal)
                        _settle_rejected_handoff(config, state, worker, handoff_seal)
                    changed = True
                    continue
                if handoff_seal is not None:
                    clear_unsealed_worker_handoff(state, worker.get("task_id"))
                worker["status"] = "completed"
                worker["last_event_at"] = utc_now()
                worker["progress_outcome"] = success_outcome
                clear_task_failure_streaks_for_task(state, worker.get("task_id"))
                message = (
                    "Background worker process exited after recording meaningful incremental progress; canonical task state is unchanged."
                    if success_outcome == "incremental_progress"
                    else "Background worker process exited after completing its required task lifecycle transition."
                )
                write_activity_log(
                    config,
                    {
                        "type": "worker_progress_recorded" if success_outcome == "incremental_progress" else "worker_completed",
                        "provider": worker.get("provider"),
                        "task_id": worker.get("task_id"),
                        "message": message,
                        "worker_run_id": worker["run_id"],
                        "pr_url": worker.get("pr_url"),
                        "session_url": worker.get("session_url"),
                        "progress_outcome": success_outcome,
                    },
                )
                # A real task run that reached its postcondition is the
                # authenticated canary the cooldown was waiting for. Without
                # this, only a discussion-planning exit could ever end a
                # `recovering` pool, so an account whose next dispatch happened
                # to be ordinary task work stayed capped at one slot forever.
                # The failure branches above all `continue` before reaching
                # here, so a non-zero exit, a signal termination, a quota
                # fence, or a rejected handoff seal can never restore capacity.
                record_account_pool_canary_success(config, state, worker)
                finalize_queue_event_record(config, state, worker, "completed")
            elif task_status in redispatch_statuses:
                failure_reason = NO_PROGRESS_WORKER_EXIT_REASON
                record_task_failure_streak(
                    state,
                    worker,
                    failure_reason,
                    failure_kind="no_progress",
                    config=config,
                )
                worker["status"] = "failed"
                worker["last_event_at"] = utc_now()
                worker["last_error"] = failure_reason
                write_activity_log(
                    config,
                    {
                        "type": "worker_failed",
                        "provider": worker.get("provider"),
                        "task_id": worker.get("task_id"),
                        "message": worker["last_error"],
                        "worker_run_id": worker["run_id"],
                        "pr_url": worker.get("pr_url"),
                        "session_url": worker.get("session_url"),
                    },
                )
                finalize_queue_event_record(config, state, worker, "failed", worker["last_error"])
            else:
                worker["status"] = "failed"
                worker["last_event_at"] = utc_now()
                worker["last_error"] = GENERIC_WORKER_EXIT_REASON
                # This branch is reached when a worker died without producing any
                # recognised failure line. It used to update state and write the
                # activity log without printing anything, so a lane could fail
                # every single dispatch and the console would show only the
                # resulting reassignments. Whatever the cause, an unexplained
                # exit is worth one line.
                console_log(
                    f"worker exited unexplained: provider={worker.get('provider')} "
                    f"task={worker.get('task_id')} run={worker.get('run_id')} "
                    f"exit_code={worker.get('exit_code')}",
                    quiet=SUPERVISOR_LOG_QUIET,
                )
                write_activity_log(
                    config,
                    {
                        "type": "worker_failed",
                        "provider": worker.get("provider"),
                        "task_id": worker.get("task_id"),
                        "message": worker["last_error"],
                        "worker_run_id": worker["run_id"],
                        "pr_url": worker.get("pr_url"),
                        "session_url": worker.get("session_url"),
                    },
                )
                finalize_queue_event_record(config, state, worker, "failed", worker["last_error"])
            changed = True
    record_worker_runtime_measurement(
        config,
        state,
        "poll_workers",
        poll_counts,
        emit_activity=bool(poll_counts["expired_lease_workers_failed"]),
    )
    return changed
