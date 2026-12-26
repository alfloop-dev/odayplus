"""Regressions for management-handoff waiting_for integrity and safe recovery.

All tests run on isolated tmp_path boards using real ai_status mutations,
real supervisor.dispatch_ready_tasks / normalize_task_assignment_integrity,
real persist_task_reassignment + CAS, and real queue_delivery_event.
"""

from __future__ import annotations

import json
import sys
from copy import deepcopy
from pathlib import Path
from unittest import mock

import pytest

THIS_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(THIS_DIR))
sys.path.insert(0, str(THIS_DIR.parent / "scripts"))

import ai_status  # noqa: E402
import dispatch_engine  # noqa: E402
import supervisor  # noqa: E402

TASK_ID = "ODP-TEST-MGMT-WAIT-001"
ROUND_42_CONSUMED_AT = "2026-12-22T14:58:18Z"
ROUND_43_BLOCKER_AT = "2026-12-26T10:25:19Z"
ROUND_43_HANDOFF_AT = "2026-12-26T10:27:03Z"
ROUND_43_HANDOFF_DONE_AT = "2026-12-26T10:27:04Z"
ROUND_43_REPAIR_AT = "2026-12-26T10:27:13Z"
ROUND_43_ASSIGN_AT = "2026-12-26T10:49:35Z"
ROUND_43_NOTE_AT = "2026-12-26T10:49:39Z"
BLOCKER_MESSAGE = (
    "Ordinary engineering scope request awaiting Orchestrator decision for owned_paths"
)
MISREPAIR_NOTE = (
    "Auto-reconciled task assignment integrity: waiting_for Orchestrator -> Claude2."
)


def _read_json(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


def _write_json(path: Path, data: dict) -> None:
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")


def _read_log(path: Path) -> list[dict]:
    if not path.exists():
        return []
    return [
        json.loads(line)
        for line in path.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]


def _append_log(path: Path, entry: dict) -> None:
    with path.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(entry, ensure_ascii=False) + "\n")


def _read_queue(path: Path) -> list[dict]:
    if not path.exists():
        return []
    return [
        json.loads(line)
        for line in path.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]


def _make_config(tmp_path: Path) -> dict:
    status_path = tmp_path / "ai-status.json"
    log_path = tmp_path / "ai-activity-log.jsonl"
    queue_path = tmp_path / "event-queue.jsonl"
    current_work = tmp_path / "current-work.md"
    log_path.write_text("", encoding="utf-8")
    queue_path.write_text("", encoding="utf-8")
    current_work.write_text("", encoding="utf-8")
    return {
        "paths": {
            "status_file": str(status_path),
            "activity_log": str(log_path),
            "event_queue": str(queue_path),
            "current_work": str(current_work),
        },
        "schema": {
            "tasks_path": "tasks",
            "task_id_field": "id",
            "assignee_field": "owner",
            "reviewer_field": "reviewer",
        },
        "agents": {
            "claude2": {
                "id": "claude2",
                "display_name": "Claude2",
                "provider": "claude2",
                "account_pool": "claude_main",
                "slot_id": "claude_slot_1",
            },
            "claude_slot_1": {
                "id": "claude_slot_1",
                "display_name": "claude_slot_1",
                "provider": "claude2",
                "account_pool": "claude_main",
                "dispatch_slot_for_pool": "claude_main",
                "slot_id": "claude_slot_1",
            },
            "codex": {
                "id": "codex",
                "display_name": "Codex",
                "provider": "codex",
                "account_pool": "codex_main",
                "slot_id": "codex_slot_1",
            },
            "antigravity": {
                "id": "antigravity",
                "display_name": "Antigravity",
                "provider": "antigravity",
                "account_pool": "ag_main",
                "slot_id": "ag_slot_1",
            },
            "antigravity2": {
                "id": "antigravity2",
                "display_name": "Antigravity2",
                "provider": "antigravity",
                "account_pool": "ag_main",
            },
            "ag_slot_1": {
                "id": "ag_slot_1",
                "display_name": "ag_slot_1",
                "provider": "antigravity",
                "account_pool": "ag_main",
                "dispatch_slot_for_pool": "ag_main",
                "slot_id": "ag_slot_1",
            },
        },
        "providers": {
            "claude2": {},
            "codex": {},
            "antigravity": {},
        },
        "account_pools": {
            "claude_main": {"max_concurrent": 1, "state": "healthy"},
            "codex_main": {"max_concurrent": 1, "state": "healthy"},
            "ag_main": {"max_concurrent": 1, "state": "healthy"},
        },
        "worker_reassignment": {
            "enabled": True,
            "owner_fallbacks": {
                "Claude2": ["Antigravity"],
                "Antigravity": ["Claude2"],
                "ag_slot_1": ["Antigravity", "Claude2"],
                "Orchestrator": ["Antigravity", "Claude2"],
            },
            "reviewer_fallbacks": {
                "Codex": ["Antigravity", "Claude2"],
                "Antigravity": ["Codex", "Claude2"],
                "CodexCoordinator": ["Codex", "Antigravity"],
            },
        },
        "ready_dispatcher": {
            "enabled": True,
            "helper_execution_lease": {"enabled": False},
        },
    }


def _round_42_consumed_approval() -> dict:
    return {
        "approval_id": "apr-round-42-consumed",
        "approval_type": "human_ops_continuation",
        "status": "consumed",
        "task_id": TASK_ID,
        "task_scope": TASK_ID,
        "scope": {"task_id": TASK_ID},
        "reason": "One-time round 42 continuation approval",
        "issued_by": "Human/Ops",
        "issued_at": "2026-12-22T14:54:24Z",
        "expires_at": "2026-12-22T20:54:23Z",
        "nonce": "nonce-round-42-consumed",
        "review_reopen_count": 42,
        "review_churn_escalated_at_count": 42,
        "consumed_at": ROUND_42_CONSUMED_AT,
        "consumed_by": "Orchestrator",
        "consumption_reason": "review-churn continuation resumed through the owner dispatch path",
    }


def _base_status() -> dict:
    task = {
        "id": TASK_ID,
        "title": "Regression task for management handoff integrity",
        "status": "review",
        "priority": "P1",
        "owner": "Claude2",
        "reviewer": "Codex",
        "depends_on": [],
        "next": "Submitted round 42 PR for independent review",
        "review_reopen_count": 42,
        "review_churn_reassigned_at_count": 42,
        "review_churn_continuation_consumed_at": ROUND_42_CONSUMED_AT,
        "review_churn_continuation_consumed_by": "Human/Ops",
        "human_continuation_approval_history": [_round_42_consumed_approval()],
        "review_reopen_history": [],
        "note_history": [],
        "task_event_version": 197,
    }
    return {
        "tasks": [task],
        "blockers": [
            {
                "task_id": TASK_ID,
                "owner": "Claude2",
                "waiting_for": "Orchestrator",
                "message": "Historical resolved blocker from earlier round",
                "status": "resolved",
                "created_at": "2026-12-20T04:30:05Z",
                "resolved_at": "2026-12-20T04:38:43Z",
            }
        ],
        "handoffs": [
            {
                "task_id": TASK_ID,
                "from": "Claude2",
                "to": "Codex",
                "message": "Historical completed review handoff",
                "status": "done",
                "created_at": "2026-12-22T16:13:18Z",
                "resolved_at": "2026-12-22T16:27:26Z",
            }
        ],
        "_status_write_revision": "rev-initial-001",
    }


@pytest.fixture
def board(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("PANTHEON_STATUS_ROOT", str(tmp_path))
    monkeypatch.setenv("ORCH_STATUS_ROOT", str(tmp_path))
    config = _make_config(tmp_path)
    status = _base_status()
    return config, status, Path(config["paths"]["status_file"]), Path(config["paths"]["activity_log"]), Path(config["paths"]["event_queue"])


def _seed_round_43_management_wait(
    config: dict,
    status: dict,
    status_path: Path,
    log_path: Path,
    *,
    waiting_for: str = "Orchestrator",
    include_pending_mgmt_handoff: bool = False,
) -> None:
    with (
        mock.patch.object(ai_status, "LOG_FILE", log_path),
        mock.patch.object(ai_status, "status_runtime_config", return_value=config),
        mock.patch.object(ai_status, "merged_orchestrator_config", return_value=config),
    ):
        with (
            mock.patch.object(ai_status, "current_actor_validated", return_value="Codex"),
            mock.patch.object(ai_status, "iso_now", return_value="2026-12-26T09:45:20Z"),
        ):
            ai_status.command_reopen(
                status,
                [TASK_ID, "Round 43 review finding", "--reason=review_finding"],
            )
        with (
            mock.patch.object(ai_status, "current_actor_validated", return_value="Claude2"),
            mock.patch.object(ai_status, "iso_now", return_value=ROUND_43_BLOCKER_AT),
        ):
            ai_status.command_blocker(status, [TASK_ID, BLOCKER_MESSAGE, waiting_for])
    if include_pending_mgmt_handoff:
        status["handoffs"].append(
            {
                "task_id": TASK_ID,
                "from": "Claude2",
                "to": waiting_for,
                "message": BLOCKER_MESSAGE,
                "status": "pending",
                "created_at": ROUND_43_BLOCKER_AT,
            }
        )
    _write_json(status_path, status)


def _seed_round_43_misrepaired_board(
    config: dict,
    status: dict,
    status_path: Path,
    log_path: Path,
    *,
    with_benign_followup: bool = True,
    repair_handoff_status: str = "done",
    include_repair_handoff: bool = True,
    include_supersede_deferred: bool = False,
    worker_close_event_type: str = "worker_superseded",
) -> None:
    _seed_round_43_management_wait(config, status, status_path, log_path)
    task = status["tasks"][0]

    if include_supersede_deferred:
        _append_log(
            log_path,
            {
                "ts": "2026-12-26T10:25:33Z",
                "agent": "Orchestrator",
                "type": "worker_supersede_deferred",
                "task_id": TASK_ID,
                "message": "Deferred supersede: worker is still alive with a fresh heartbeat",
            },
        )
    _append_log(
        log_path,
        {
            "ts": "2026-12-26T10:26:00Z",
            "agent": "Orchestrator",
            "type": "github_ops_issue_synced",
            "task_id": TASK_ID,
            "message": f"GitHub ops issue synced for {TASK_ID}",
        },
    )
    _append_log(
        log_path,
        {
            "ts": "2026-12-26T10:26:55Z",
            "agent": "Orchestrator",
            "type": "worker_death_worktree_not_preserved",
            "task_id": TASK_ID,
            "message": "No uncommitted work preserved",
        },
    )
    close_message = (
        "Background worker process exited after recording meaningful incremental progress; canonical task state is unchanged."
        if worker_close_event_type == "worker_progress_recorded"
        else "Worker superseded"
    )
    _append_log(
        log_path,
        {
            "ts": "2026-12-26T10:26:56Z",
            "agent": "Orchestrator",
            "type": worker_close_event_type,
            "task_id": TASK_ID,
            "message": close_message,
        },
    )

    # Simulate the exact corruption left by the pre-fix normalizer.
    task["waiting_for"] = "Claude2"
    task["assignment_note"] = MISREPAIR_NOTE
    task["last_update"] = ROUND_43_HANDOFF_AT
    if include_repair_handoff:
        handoff = {
            "task_id": TASK_ID,
            "from": "Codex",
            "to": "Codex",
            "message": MISREPAIR_NOTE,
            "status": repair_handoff_status,
            "created_at": ROUND_43_HANDOFF_AT,
        }
        if repair_handoff_status == "done":
            handoff["resolved_at"] = ROUND_43_HANDOFF_DONE_AT
        status["handoffs"].append(handoff)
    _append_log(
        log_path,
        {
            "ts": ROUND_43_REPAIR_AT,
            "agent": "Orchestrator",
            "type": "task_assignment_integrity_repaired",
            "task_id": TASK_ID,
            "message": MISREPAIR_NOTE,
            "issues": ["waiting_for_unavailable:unregistered actor Orchestrator"],
        },
    )

    if with_benign_followup:
        _append_log(
            log_path,
            {
                "ts": ROUND_43_ASSIGN_AT,
                "agent": "Orchestrator",
                "type": "assign",
                "task_id": TASK_ID,
                "message": f"Assigned {TASK_ID} to Claude2 with reviewer Codex",
            },
        )
        with (
            mock.patch.object(ai_status, "LOG_FILE", log_path),
            mock.patch.object(ai_status, "current_actor_validated", return_value="Orchestrator"),
            mock.patch.object(ai_status, "iso_now", return_value=ROUND_43_NOTE_AT),
        ):
            ai_status.command_note(
                status,
                [TASK_ID, "Orchestrator approved owned_paths expansion; awaiting unblock"],
            )
        _append_log(
            log_path,
            {
                "ts": "2026-12-26T10:50:03Z",
                "agent": "Orchestrator",
                "type": "github_ops_issue_synced",
                "task_id": TASK_ID,
                "message": f"GitHub ops issue synced for {TASK_ID}",
            },
        )

    _write_json(status_path, status)


def _run_dispatch(config: dict, state: dict | None = None, *, agent_ids: list[str] | None = None) -> bool:
    runtime_state = state if state is not None else {"workers": {}, "queue": {"events": {}}}
    with (
        mock.patch.object(supervisor, "sync_status_pipeline", return_value=True),
        mock.patch.object(supervisor, "provider_runtime_config_block_reason", return_value=None),
        mock.patch.object(supervisor, "agent_auto_dispatch_block_reason", return_value=None),
        mock.patch.object(supervisor, "resolve_task_progress_head", return_value=None),
        mock.patch.object(dispatch_engine, "advance_approved_prs_to_merge", return_value=False),
        mock.patch.object(dispatch_engine, "recover_conflicted_review_prs", return_value=False),
        mock.patch.object(dispatch_engine, "recover_failed_ci_review_prs", return_value=False),
        mock.patch.object(dispatch_engine, "task_reality_reconcile_is_due", return_value=False),
        mock.patch.object(
            supervisor,
            "start_worker_for_request",
            side_effect=AssertionError("dispatch_ready_tasks must not spawn a real worker"),
        ),
    ):
        return supervisor.dispatch_ready_tasks(
            config,
            runtime_state,
            {},
            agent_ids_override=agent_ids or ["claude2", "codex", "antigravity"],
        )


@pytest.mark.parametrize("waiting_for", ["Orchestrator", "CodexCoordinator"])
def test_management_wait_preserved_across_multiple_ticks_and_restart(board, waiting_for: str) -> None:
    config, status, status_path, log_path, queue_path = board
    _seed_round_43_management_wait(
        config,
        status,
        status_path,
        log_path,
        waiting_for=waiting_for,
        include_pending_mgmt_handoff=True,
    )

    assert supervisor.task_assignment_integrity_issues(config, {"workers": {}}, status["tasks"][0]) == []

    # Management actors still have zero worker/dispatch authority.
    assert supervisor.task_actor_assignment_block_reason(config, {"workers": {}}, status["tasks"][0], waiting_for) == f"unregistered actor {waiting_for}"
    assert waiting_for.casefold() not in supervisor.dispatch_loop_agent_ids(config)

    state = {"workers": {}, "queue": {"events": {}}}
    for _ in range(3):
        assert _run_dispatch(config, state) is False
    # Simulated restart with empty runtime state.
    assert _run_dispatch(config, {"workers": {}, "queue": {"events": {}}}) is False
    assert supervisor.consume_human_continuation_approvals(config, {"workers": {}}) is False

    after = _read_json(status_path)
    after_task = after["tasks"][0]
    assert after_task["status"] == "blocked"
    assert after_task["waiting_for"] == waiting_for
    assert after_task["review_reopen_count"] == 43
    assert len(after_task["human_continuation_approval_history"]) == 1
    assert after_task["human_continuation_approval_history"][0]["status"] == "consumed"
    open_blockers = [b for b in after["blockers"] if b["status"] == "open"]
    assert len(open_blockers) == 1
    assert open_blockers[0]["waiting_for"] == waiting_for
    assert not [e for e in _read_log(log_path) if e.get("type") == "task_assignment_integrity_repaired"]
    assert _read_queue(queue_path) == []


@pytest.mark.parametrize(
    "with_benign_followup,repair_handoff_status,include_repair_handoff",
    [
        (False, "pending", True),
        (True, "done", True),
        (False, "done", False),
    ],
)
def test_mismatched_management_wait_recovers_idempotently_across_ticks_and_restart(
    board,
    with_benign_followup: bool,
    repair_handoff_status: str,
    include_repair_handoff: bool,
) -> None:
    config, status, status_path, log_path, queue_path = board
    _seed_round_43_misrepaired_board(
        config,
        status,
        status_path,
        log_path,
        with_benign_followup=with_benign_followup,
        repair_handoff_status=repair_handoff_status,
        include_repair_handoff=include_repair_handoff,
    )
    expected_next = status["tasks"][0]["next"]
    initial_blockers = deepcopy(status["blockers"])
    initial_handoff_count = len(status["handoffs"])

    state = {"workers": {}, "queue": {"events": {}}}
    assert _run_dispatch(config, state) is True

    recovered = _read_json(status_path)
    recovered_task = recovered["tasks"][0]
    assert recovered_task["status"] == "blocked"
    assert recovered_task["waiting_for"] == "Orchestrator"
    assert recovered_task["next"] == expected_next
    assert recovered_task["review_reopen_count"] == 43
    assert recovered_task["human_continuation_approval_history"][0]["status"] == "consumed"
    assert recovered["blockers"] == initial_blockers
    assert len(recovered["handoffs"]) == initial_handoff_count
    assert recovered["_status_write_revision"] != "rev-initial-001"
    restored_events = [e for e in _read_log(log_path) if e.get("type") == "task_assignment_waiting_for_restored"]
    assert len(restored_events) == 1
    assert restored_events[0]["from_waiting_for"] == "Claude2"
    assert restored_events[0]["to_waiting_for"] == "Orchestrator"
    assert _read_queue(queue_path) == []

    # Subsequent ticks and restart are idempotent.
    rev_after_recovery = recovered["_status_write_revision"]
    assert _run_dispatch(config, state) is False
    assert _run_dispatch(config, {"workers": {}, "queue": {"events": {}}}) is False
    assert supervisor.consume_human_continuation_approvals(config, {"workers": {}}) is False
    after_idle = _read_json(status_path)
    assert after_idle["_status_write_revision"] == rev_after_recovery
    assert after_idle["tasks"][0]["waiting_for"] == "Orchestrator"
    assert len([e for e in _read_log(log_path) if e.get("type") == "task_assignment_waiting_for_restored"]) == 1
    assert _read_queue(queue_path) == []


@pytest.mark.parametrize(
    "worker_close_event_type,include_supersede_deferred",
    [
        ("worker_progress_recorded", True),
        ("worker_superseded", True),
        ("worker_progress_recorded", False),
    ],
)
def test_mismatched_management_wait_recovers_with_real_worker_lifecycle_tail(
    board,
    worker_close_event_type: str,
    include_supersede_deferred: bool,
) -> None:
    config, status, status_path, log_path, queue_path = board
    _seed_round_43_misrepaired_board(
        config,
        status,
        status_path,
        log_path,
        with_benign_followup=True,
        include_supersede_deferred=include_supersede_deferred,
        worker_close_event_type=worker_close_event_type,
    )
    initial_blockers = deepcopy(status["blockers"])
    initial_handoffs = deepcopy(status["handoffs"])

    state = {"workers": {}, "queue": {"events": {}}}
    assert _run_dispatch(config, state) is True

    recovered = _read_json(status_path)
    recovered_task = recovered["tasks"][0]
    assert recovered_task["status"] == "blocked"
    assert recovered_task["waiting_for"] == "Orchestrator"
    assert recovered["blockers"] == initial_blockers
    assert recovered["handoffs"] == initial_handoffs
    assert len([e for e in _read_log(log_path) if e.get("type") == "task_assignment_waiting_for_restored"]) == 1
    assert _read_queue(queue_path) == []

    rev_after_recovery = recovered["_status_write_revision"]
    assert _run_dispatch(config, state) is False
    assert _run_dispatch(config, {"workers": {}, "queue": {"events": {}}}) is False
    after_idle = _read_json(status_path)
    assert after_idle["_status_write_revision"] == rev_after_recovery
    assert after_idle["tasks"][0]["waiting_for"] == "Orchestrator"
    assert len([e for e in _read_log(log_path) if e.get("type") == "task_assignment_waiting_for_restored"]) == 1
    assert _read_queue(queue_path) == []


def test_management_decision_resumes_recovered_task_and_dispatches_once(board) -> None:
    config, status, status_path, log_path, queue_path = board
    _seed_round_43_misrepaired_board(config, status, status_path, log_path)

    # First tick recovers waiting_for; still zero dispatches.
    state = {"workers": {}, "queue": {"events": {}}}
    assert _run_dispatch(config, state) is True
    assert _read_queue(queue_path) == []

    # The scheduler's own reassignment write cannot answer a management wait.
    recovered = _read_json(status_path)
    source = next(b for b in recovered["blockers"] if b["status"] == "open")
    with mock.patch.object(supervisor, "sync_status_pipeline", return_value=True):
        assert supervisor.persist_task_reassignment(
            config,
            task_id=TASK_ID,
            new_owner="Claude2",
            new_reviewer="Codex",
            message="Scheduler attempts to return the task to todo",
            new_status="todo",
            resolve_open_blockers=True,
            status_snapshot=recovered,
        ) is False
    assert _run_dispatch(config, state) is False
    assert _read_queue(queue_path) == []

    # Management decides each exact event through the native command. Answering
    # the scope request does not answer the reviewer's separate reopen, which is
    # handed over once and still holds dispatch.
    def decide(event: dict, message: str) -> None:
        decided = _read_json(status_path)
        with (
            mock.patch.object(ai_status, "LOG_FILE", log_path),
            mock.patch.object(ai_status, "status_runtime_config", return_value=config),
            mock.patch.object(ai_status, "merged_orchestrator_config", return_value=config),
            mock.patch.object(ai_status, "current_actor_validated", return_value="Orchestrator"),
            mock.patch.object(ai_status, "iso_now", return_value="2026-12-26T11:00:00Z"),
        ):
            ai_status.command_note(
                decided,
                [TASK_ID, message, f"--event-id={event['event_id']}", f"--event-version={event['event_version']}"],
            )
        _write_json(status_path, decided)

    reopened = recovered["tasks"][0]["review_reopen_history"][-1]
    decide(source, "Scope expanded; resume Claude2")
    assert _run_dispatch(config, state) is True
    assert _run_dispatch(config, state) is False
    assert _read_queue(queue_path) == []
    handed_over = [h for h in _read_json(status_path)["handoffs"] if h.get("to") == "Orchestrator"]
    assert [(h["status"], h["event_id"]) for h in handed_over] == [("pending", reopened["event_id"])]

    decide(reopened, "Round 43 repair plan set; Claude2 continues")
    assert _run_dispatch(config, state) is True
    assert _run_dispatch(config, state) is False
    events = _read_queue(queue_path)
    assert len(events) == 1
    assert events[0]["task_id"] == TASK_ID
    assert events[0]["target_agent"] == "claude2"
    assert events[0]["reason"] == "owned_in_progress_dispatch"


def test_concurrent_status_revision_change_rejects_recovery(board) -> None:
    config, status, status_path, log_path, _ = board
    _seed_round_43_misrepaired_board(config, status, status_path, log_path)
    stale_snapshot = _read_json(status_path)

    concurrent = deepcopy(stale_snapshot)
    concurrent["_status_write_revision"] = "rev-concurrent-writer-999"
    concurrent["tasks"][0]["next"] = "Concurrent writer update must survive"
    _write_json(status_path, concurrent)

    with mock.patch.object(supervisor, "sync_status_pipeline", return_value=True):
        repaired = supervisor.normalize_task_assignment_integrity(
            config,
            {"workers": {}},
            stale_snapshot,
            stale_snapshot["tasks"][0],
        )
    assert repaired is False

    on_disk = _read_json(status_path)
    assert on_disk["_status_write_revision"] == "rev-concurrent-writer-999"
    assert on_disk["tasks"][0]["waiting_for"] == "Claude2"
    assert on_disk["tasks"][0]["next"] == "Concurrent writer update must survive"
    events = _read_log(log_path)
    assert any(e.get("type") == "stale_status_write_rejected" for e in events)
    assert not any(e.get("type") == "task_assignment_waiting_for_restored" for e in events)


@pytest.mark.parametrize(
    "case",
    [
        "two_open_orchestrator_blockers",
        "orchestrator_and_human_open_blockers",
        "duplicate_repair_event",
        "pending_human_handoff",
        "done_human_handoff_after_blocker",
        "done_human_handoff_resolved_after_blocker",
        "human_note_after_blocker",
        "worker_note_after_blocker",
        "role_change_assign_after_blocker",
        "pending_worker_handoff_after_blocker",
        "active_unconsumed_approval",
        "issued_approval_in_history",
        "missing_repair_log_event",
        "missing_native_blocker_log_event",
        "missing_activity_log_file",
        "corrupt_activity_log_line",
        "zero_open_blockers",
        "missing_status_write_revision",
        "manually_retargeted_blocker",
        "mismatched_task_event_version_last_event",
        "stale_task_event_version_vs_log",
        "human_gate_task",
        "unknown_log_event_after_blocker",
        "human_allowlisted_event_after_blocker",
    ],
)
def test_fail_closed_when_recovery_evidence_is_conflicting_human_approved_or_incomplete(
    board,
    case: str,
) -> None:
    config, status, status_path, log_path, queue_path = board
    _seed_round_43_misrepaired_board(config, status, status_path, log_path, with_benign_followup=True)
    task = status["tasks"][0]

    if case == "two_open_orchestrator_blockers":
        status["blockers"].append(
            {
                "task_id": TASK_ID,
                "owner": "Claude2",
                "waiting_for": "Orchestrator",
                "message": "Second conflicting blocker",
                "status": "open",
                "created_at": "2026-12-26T10:30:00Z",
            }
        )
    elif case == "orchestrator_and_human_open_blockers":
        status["blockers"].append(
            {
                "task_id": TASK_ID,
                "owner": "Claude2",
                "waiting_for": "Human/Ops",
                "message": "External human signoff required",
                "status": "open",
                "created_at": "2026-12-26T10:30:00Z",
            }
        )
    elif case == "duplicate_repair_event":
        _append_log(
            log_path,
            {
                "ts": "2026-12-26T10:28:00Z",
                "agent": "Orchestrator",
                "type": "task_assignment_integrity_repaired",
                "task_id": TASK_ID,
                "message": MISREPAIR_NOTE,
                "issues": ["waiting_for_unavailable:unregistered actor Orchestrator"],
            },
        )
    elif case == "pending_human_handoff":
        status["handoffs"].append(
            {
                "task_id": TASK_ID,
                "from": "Orchestrator",
                "to": "Human/Ops",
                "message": "Escalated to human",
                "status": "pending",
                "created_at": "2026-12-26T10:30:00Z",
            }
        )
    elif case == "done_human_handoff_after_blocker":
        status["handoffs"].append(
            {
                "task_id": TASK_ID,
                "from": "Orchestrator",
                "to": "Human/Ops",
                "message": "Human handoff recorded",
                "status": "done",
                "created_at": "2026-12-26T10:30:00Z",
                "resolved_at": "2026-12-26T10:31:00Z",
            }
        )
    elif case == "done_human_handoff_resolved_after_blocker":
        status["handoffs"].append(
            {
                "task_id": TASK_ID,
                "from": "Orchestrator",
                "to": "Human/Ops",
                "message": "Older human handoff resolved after blocker",
                "status": "done",
                "created_at": "2026-12-22T10:00:00Z",
                "resolved_at": "2026-12-26T10:30:00Z",
            }
        )
    elif case == "human_note_after_blocker":
        _append_log(
            log_path,
            {
                "ts": "2026-12-26T10:35:00Z",
                "agent": "Human/Ops",
                "type": "note",
                "task_id": TASK_ID,
                "message": "Human hold note",
            },
        )
    elif case == "worker_note_after_blocker":
        _append_log(
            log_path,
            {
                "ts": "2026-12-26T10:35:00Z",
                "agent": "Claude2",
                "type": "note",
                "task_id": TASK_ID,
                "message": "Worker follow-up note",
            },
        )
    elif case == "role_change_assign_after_blocker":
        _append_log(
            log_path,
            {
                "ts": "2026-12-26T10:35:00Z",
                "agent": "Orchestrator",
                "type": "assign",
                "task_id": TASK_ID,
                "message": f"Assigned {TASK_ID} to Antigravity with reviewer Codex",
            },
        )
    elif case == "pending_worker_handoff_after_blocker":
        status["handoffs"].append(
            {
                "task_id": TASK_ID,
                "from": "Orchestrator",
                "to": "Antigravity",
                "message": "Manual handoff to another worker",
                "status": "pending",
                "created_at": "2026-12-26T10:35:00Z",
            }
        )
    elif case == "active_unconsumed_approval":
        task["human_continuation_approval"] = {
            "approval_id": "apr-active-43",
            "status": "issued",
            "task_id": TASK_ID,
        }
    elif case == "issued_approval_in_history":
        task["human_continuation_approval_history"].append(
            {
                "approval_id": "apr-issued-hist",
                "status": "issued",
                "task_id": TASK_ID,
            }
        )
    elif case == "missing_repair_log_event":
        kept = [
            e
            for e in _read_log(log_path)
            if e.get("type") != "task_assignment_integrity_repaired"
        ]
        log_path.write_text(
            "\n".join(json.dumps(e, ensure_ascii=False) for e in kept) + "\n",
            encoding="utf-8",
        )
    elif case == "missing_native_blocker_log_event":
        kept = [e for e in _read_log(log_path) if e.get("type") != "blocker"]
        log_path.write_text(
            "\n".join(json.dumps(e, ensure_ascii=False) for e in kept) + "\n",
            encoding="utf-8",
        )
    elif case == "missing_activity_log_file":
        log_path.unlink()
    elif case == "corrupt_activity_log_line":
        with log_path.open("a", encoding="utf-8") as handle:
            handle.write("{not-valid-json\n")
    elif case == "zero_open_blockers":
        for blocker in status["blockers"]:
            blocker["status"] = "resolved"
    elif case == "missing_status_write_revision":
        status.pop("_status_write_revision", None)
    elif case == "manually_retargeted_blocker":
        status["blockers"][-1]["retargeted_at"] = "2026-12-26T10:30:00Z"
    elif case == "mismatched_task_event_version_last_event":
        task["last_task_event"] = dict(task["last_task_event"], event_version=task["task_event_version"] - 1)
    elif case == "stale_task_event_version_vs_log":
        task["task_event_version"] -= 1
    elif case == "human_gate_task":
        task["task_class"] = "human_gate"
    elif case == "unknown_log_event_after_blocker":
        _append_log(
            log_path,
            {
                "ts": "2026-12-26T10:25:33Z",
                "agent": "Orchestrator",
                "type": "unknown_lifecycle_event",
                "task_id": TASK_ID,
                "message": "Unrecognized native event",
            },
        )
    elif case == "human_allowlisted_event_after_blocker":
        _append_log(
            log_path,
            {
                "ts": "2026-12-26T10:25:33Z",
                "agent": "Human/Ops",
                "type": "worker_supersede_deferred",
                "task_id": TASK_ID,
                "message": "Human actor on allowlisted type",
            },
        )
    else:
        raise AssertionError(f"Unhandled case: {case}")

    _write_json(status_path, status)
    before = _read_json(status_path)

    assert _run_dispatch(config) is False
    after = _read_json(status_path)
    assert after == before
    assert _read_queue(queue_path) == []
    assert (
        not log_path.exists()
        or "task_assignment_waiting_for_restored" not in log_path.read_text(encoding="utf-8")
    )


def test_true_human_wait_and_missing_waiting_for_with_protected_blocker_stay_untouched(board) -> None:
    config, status, status_path, log_path, queue_path = board
    _seed_round_43_management_wait(
        config,
        status,
        status_path,
        log_path,
        waiting_for="Human/Ops",
    )
    assert supervisor.task_assignment_integrity_issues(config, {"workers": {}}, status["tasks"][0]) == []
    assert _run_dispatch(config) is False
    after = _read_json(status_path)
    assert after["tasks"][0]["status"] == "blocked"
    assert after["tasks"][0]["waiting_for"] == "Human/Ops"
    assert _read_queue(queue_path) == []

    # Even if waiting_for is missing while an open management/human blocker exists,
    # normalize_task_assignment_integrity must not blindly assign waiting_for to owner.
    for protected in ("Orchestrator", "Human/Ops"):
        task = {
            "id": f"TASK-MISSING-{protected.replace('/', '-')}",
            "status": "blocked",
            "priority": "P1",
            "owner": "Claude2",
            "reviewer": "Codex",
        }
        snap = {
            "tasks": [task],
            "blockers": [
                {
                    "task_id": task["id"],
                    "owner": "Claude2",
                    "waiting_for": protected,
                    "message": "Protected wait",
                    "status": "open",
                    "created_at": ROUND_43_BLOCKER_AT,
                }
            ],
            "handoffs": [],
            "_status_write_revision": "rev-missing-1",
        }
        assert "waiting_for_missing" in supervisor.task_assignment_integrity_issues(config, {"workers": {}}, task)
        assert supervisor.normalize_task_assignment_integrity(config, {"workers": {}}, snap, task) is False


def test_normal_owner_reviewer_slot_pool_and_worker_waiting_repairs_still_work(board) -> None:
    config, _status, status_path, log_path, _queue_path = board

    # 1. Management actors in owner / reviewer roles are still rejected & repaired.
    mgmt_owner = {
        "id": "TASK-MGMT-OWNER",
        "status": "todo",
        "priority": "P1",
        "owner": "Orchestrator",
        "reviewer": "Codex",
    }
    mgmt_reviewer = {
        "id": "TASK-MGMT-REVIEWER",
        "status": "todo",
        "priority": "P1",
        "owner": "Claude2",
        "reviewer": "CodexCoordinator",
    }
    assert any(
        i.startswith("owner_unavailable:unregistered actor Orchestrator")
        for i in supervisor.task_assignment_integrity_issues(config, {"workers": {}}, mgmt_owner)
    )
    assert any(
        i.startswith("reviewer_unavailable:unregistered actor CodexCoordinator")
        for i in supervisor.task_assignment_integrity_issues(config, {"workers": {}}, mgmt_reviewer)
    )

    # 2. Dispatch-slot owner & same-pool reviewer remain flagged.
    slot_owner = {
        "id": "TASK-SLOT-OWNER",
        "status": "todo",
        "priority": "P2",
        "owner": "ag_slot_1",
        "reviewer": "Codex",
    }
    same_pool = {
        "id": "TASK-SAME-POOL",
        "status": "todo",
        "priority": "P2",
        "owner": "Antigravity",
        "reviewer": "Antigravity2",
    }
    assert any(
        "owner_unavailable:actor ag_slot_1 is a dispatch slot" in i
        for i in supervisor.task_assignment_integrity_issues(config, {"workers": {}}, slot_owner)
    )
    assert "owner_reviewer_same_account_pool" in supervisor.task_assignment_integrity_issues(
        config, {"workers": {}}, same_pool
    )

    # 3. Disabled reviewer is repaired while waiting_for == "Orchestrator" stays intact.
    config["account_pools"]["codex_main"] = {"enabled": False, "reason": "disabled for maintenance"}
    task_with_mgmt_wait = {
        "id": "TASK-MGMT-WAIT-BAD-REV",
        "status": "blocked",
        "priority": "P1",
        "owner": "Claude2",
        "reviewer": "Codex",
        "waiting_for": "Orchestrator",
    }
    # 4. Disabled worker waiting_for is still repaired without emitting a bogus self-handoff.
    task_with_worker_wait = {
        "id": "TASK-WORKER-WAIT-BAD",
        "status": "blocked",
        "priority": "P1",
        "owner": "Claude2",
        "reviewer": "Antigravity",
        "waiting_for": "Codex",
    }
    snap = {
        "tasks": [task_with_mgmt_wait, task_with_worker_wait],
        "blockers": [],
        "handoffs": [],
        "_status_write_revision": "rev-normal-repairs",
    }
    _write_json(status_path, snap)

    with mock.patch.object(supervisor, "sync_status_pipeline", return_value=True):
        assert supervisor.normalize_task_assignment_integrity(
            config, {"workers": {}}, snap, task_with_mgmt_wait
        ) is True
    after_mgmt = _read_json(status_path)
    repaired_mgmt = next(t for t in after_mgmt["tasks"] if t["id"] == "TASK-MGMT-WAIT-BAD-REV")
    assert repaired_mgmt["reviewer"] == "Antigravity"
    assert repaired_mgmt["waiting_for"] == "Orchestrator"
    assert any(
        h["task_id"] == "TASK-MGMT-WAIT-BAD-REV" and h["from"] == "Codex" and h["to"] == "Antigravity"
        for h in after_mgmt["handoffs"]
    )

    with mock.patch.object(supervisor, "sync_status_pipeline", return_value=True):
        assert supervisor.normalize_task_assignment_integrity(
            config, {"workers": {}}, after_mgmt, next(t for t in after_mgmt["tasks"] if t["id"] == "TASK-WORKER-WAIT-BAD")
        ) is True
    after_worker = _read_json(status_path)
    repaired_worker = next(t for t in after_worker["tasks"] if t["id"] == "TASK-WORKER-WAIT-BAD")
    assert repaired_worker["owner"] == "Claude2"
    assert repaired_worker["reviewer"] == "Antigravity"
    assert repaired_worker["waiting_for"] == "Claude2"
    assert not [h for h in after_worker["handoffs"] if h["task_id"] == "TASK-WORKER-WAIT-BAD"]
    assert any(e.get("type") == "task_assignment_integrity_repaired" for e in _read_log(log_path))
