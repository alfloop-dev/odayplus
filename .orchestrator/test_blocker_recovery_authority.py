"""Canonical blocker authority regressions through the production dispatcher.

All board writes are confined to tmp_path; network/provider/process I/O is
mocked. Recovery eligibility, persistence, canonical loads and CAS are real.
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
from contextlib import ExitStack, contextmanager
from copy import deepcopy
from datetime import UTC, datetime
from pathlib import Path
from unittest import mock

import pytest

THIS_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(THIS_DIR.parent / "scripts"))
import ai_status
import common
import dispatch_engine
import dispatch_policy
import supervisor
import worker_failure_policy
from adapters.base import DeliveryResult

START_WORKER = supervisor.start_worker_for_request


def activity_log_path(status_path: Path) -> Path:
    """Return the shared isolated canonical activity log path for a board."""
    return status_path.parent / "ai-activity-log.jsonl"


@pytest.fixture
def board(tmp_path, monkeypatch):
    monkeypatch.setenv("PANTHEON_STATUS_ROOT", str(tmp_path))
    monkeypatch.setenv("ORCH_STATUS_ROOT", str(tmp_path))
    monkeypatch.setenv("ORCH_CONFIG_PATH", str(THIS_DIR / "config.example.json"))
    monkeypatch.setenv("PANTHEON_CONFIG_PATH", str(THIS_DIR / "config.example.json"))
    monkeypatch.delenv("AI_STATUS_EXTRA_AGENTS", raising=False)
    monkeypatch.setattr(common, "ROOT", tmp_path)
    monkeypatch.setattr(ai_status, "ORCHESTRATOR_STATE_FILE", tmp_path / "runtime-state.json")
    monkeypatch.setattr(ai_status, "APPROVAL_QUEUE_FILE", tmp_path / "approval-queue.json")
    ai_status.clear_ai_status_caches()
    config = {
        "paths": {
            "status_file": str(tmp_path / "status_file"),
            "activity_log": str(tmp_path / "ai-activity-log.jsonl"),
            "event_queue": str(tmp_path / "event_queue"),
        },
        "schema": {"tasks_path": "tasks", "task_id_field": "id", "assignee_field": "owner", "reviewer_field": "reviewer"},
        "agents": {
            "codex": {"id": "codex", "display_name": "Codex", "provider": "codex", "account_pool": "owner"},
            "claude": {"id": "claude", "display_name": "Claude", "provider": "claude", "account_pool": "reviewer"},
        },
        "providers": {"codex": {}, "claude": {}},
        "ready_dispatcher": {"helper_execution_lease": {"enabled": False}},
    }
    task = {"id": "AUTHORITY-001", "status": "blocked", "owner": "Codex", "reviewer": "Claude", "depends_on": [], "next": "dataset still missing"}
    status = {"tasks": [task], "blockers": [], "handoffs": [], "_status_write_revision": "initial"}
    path = Path(config["paths"]["status_file"])
    Path(config["paths"]["event_queue"]).write_text("")
    # The real queue writer renders the wake-up from the shipped template.
    (tmp_path / ".orchestrator").mkdir()
    (tmp_path / ".orchestrator" / "templates").symlink_to(THIS_DIR / "templates")
    try:
        yield config, status, path
    finally:
        ai_status.clear_ai_status_caches()


def save(path, status):
    path.write_text(json.dumps(status), encoding="utf-8")


def hard_blocker(**updates):
    return {"task_id": "AUTHORITY-001", "owner": "Codex", "waiting_for": "Claude", "status": "open", "message": "External-data/dataset gate: A1 raw/masked and A2/A3 live still missing", **updates}


def native_note(status, path, message, *, actor=None):
    """Use the real note mutation, not a hand-built task.next approximation."""
    with (
        mock.patch.object(ai_status, "current_actor_validated", return_value=actor or status["tasks"][0]["owner"]),
        mock.patch.object(ai_status, "LOG_FILE", activity_log_path(path)),
    ):
        ai_status.command_note(status, ["AUTHORITY-001", message])
    save(path, status)


def ordinary_note(status, path, message):
    """Record an owner note through the real note mutation."""
    native_note(status, path, message)


def orchestrator_note(status, path, message, *, event_id=None, event_version=None, legacy_event_id=None):
    """Record a valid Orchestrator decision note through the real note mutation."""
    extra = []
    if event_id is not None and event_version is not None:
        extra = [f"--event-id={event_id}", f"--event-version={event_version}"]
    elif legacy_event_id is not None:
        extra = [f"--legacy-event-id={legacy_event_id}"]
    with (
        mock.patch.object(ai_status, "current_actor_validated", return_value="Orchestrator"),
        mock.patch.object(ai_status, "LOG_FILE", activity_log_path(path)),
    ):
        ai_status.command_note(status, ["AUTHORITY-001", message, *extra])
    save(path, status)


@contextmanager
def dispatch_boundary(config, *, mock_churn=True, mock_submission_repair=True, real_availability=False):
    """Leave recovery, its full snapshot/persistence wiring and the queue writer unmocked."""
    events = []
    real_queue = supervisor.queue_delivery_event

    def _enqueue(_config, event):
        queued = real_queue(_config, event)
        if queued:
            events.append(event)
        return queued

    patched_supervisor = [
        "repair_open_task_metadata",
    ]
    if mock_submission_repair:
        patched_supervisor.append("repair_unsubmitted_review_tasks")
    if mock_churn:
        patched_supervisor.append("reassign_tasks_after_review_churn")

    with ExitStack() as stack:
        for name in patched_supervisor:
            stack.enter_context(mock.patch.object(supervisor, name, return_value=False))
        for name in ("advance_approved_prs_to_merge", "recover_conflicted_review_prs", "recover_failed_ci_review_prs", "task_reality_reconcile_is_due"):
            stack.enter_context(mock.patch.object(dispatch_engine, name, return_value=False))
        stack.enter_context(mock.patch.object(supervisor, "sync_status_pipeline", return_value=True))
        stack.enter_context(mock.patch.object(supervisor, "provider_runtime_config_block_reason", return_value=None))
        if not real_availability:
            stack.enter_context(mock.patch.object(supervisor, "agent_auto_dispatch_block_reason", return_value=None))
        stack.enter_context(mock.patch.object(supervisor, "resolve_task_progress_head", return_value=None))
        stack.enter_context(mock.patch.object(supervisor, "queue_delivery_event", side_effect=_enqueue))
        stack.enter_context(mock.patch.object(common, "ROOT", Path(config["paths"]["status_file"]).parent))
        audit = stack.enter_context(mock.patch.object(supervisor, "write_activity_log", wraps=supervisor.write_activity_log))
        launch = stack.enter_context(mock.patch.object(supervisor, "start_worker_for_request", side_effect=AssertionError("no real launch")))
        yield events, audit, launch


def dispatch(config, agent_id="codex", state=None, report=None):
    if state is None:
        state = {"workers": {}, "queue": {"events": {}}}
    return supervisor.dispatch_ready_tasks(config, state, report or {}, agent_ids_override=[agent_id])


def set_owner(config, status, owner):
    config["agents"][owner.casefold()] = {
        "id": owner.casefold(), "display_name": owner, "provider": "codex", "account_pool": "owner",
    }
    status["tasks"][0]["owner"] = owner


@pytest.mark.parametrize("completed_dependency", [False, True])
@pytest.mark.parametrize("owner", ["Codex", "Pi"])
@pytest.mark.parametrize("blocker_message", [
    "seed/dataset; provider handoff pending",
    "reference.json; provider handoff pending",
    "waiting for API release; provider handoff pending",
    "./seed/dataset; provider handoff pending",
    "Pi.provider; provider handoff pending",
    "provider.Pi; provider handoff pending",
])
def test_reference_prefix_and_identity_substrings_are_not_release_authority(
    board, completed_dependency, owner, blocker_message,
):
    config, status, path = board
    set_owner(config, status, owner)
    if completed_dependency:
        status["tasks"][0]["depends_on"] = ["UPSTREAM-001"]
        status["tasks"].append({"id": "UPSTREAM-001", "status": "done", "depends_on": []})
    status["blockers"] = [hard_blocker(owner=owner, message=blocker_message)]
    ordinary_note(status, path, "Ordinary note: status corrected; provider handoff is stale")
    before = deepcopy(status)
    with dispatch_boundary(config) as (events, audit, launch):
        dispatch(config, owner.casefold())
    assert json.loads(path.read_text()) == before
    assert events == []
    launch.assert_not_called()
    assert not any("No unresolved dependency" in str(call) for call in audit.call_args_list)


@pytest.mark.parametrize("completed_dependency", [False, True])
@pytest.mark.parametrize("owner", ["Codex", "Pi"])
@pytest.mark.parametrize("reference", [
    "refs=seed/dataset", "ref:reference.json", "see seed/dataset", "refs reference.json",
    "refs=Pi.provider",
])
def test_delimited_references_and_complete_agent_identities_still_recover(
    board, completed_dependency, owner, reference,
):
    config, status, path = board
    set_owner(config, status, owner)
    if completed_dependency:
        status["tasks"][0]["depends_on"] = ["UPSTREAM-DATASET-001"]
        status["tasks"].append({"id": "UPSTREAM-DATASET-001", "status": "done", "depends_on": []})
    status["blockers"] = [hard_blocker(
        owner=owner,
        kind=("dependency" if completed_dependency else ""),
        message=f"{owner} provider quota/worktree failure; {reference}; UPSTREAM-DATASET-001"
        if completed_dependency else f"{owner} provider quota/worktree failure; {reference}",
    )]
    ordinary_note(status, path, f"{owner} provider handoff stale notification")
    note_ev = status["tasks"][0]["note_history"][-1]
    state = {"workers": {}, "queue": {"events": {}}}
    with dispatch_boundary(config) as (events, audit, launch):
        dispatch(config, owner.casefold(), state=state)
        latest = json.loads(path.read_text())
        assert latest["tasks"][0]["status"] == ("todo" if completed_dependency else "blocked")
        assert latest["blockers"][0]["status"] == ("resolved" if completed_dependency else "open")
        assert events == []
        launch.assert_not_called()
        orchestrator_note(
            latest,
            path,
            f"{owner} provider handoff verified; resume dispatch",
            event_id=note_ev["event_id"],
            event_version=note_ev["event_version"],
        )
        dispatch(config, owner.casefold(), state=state)
        dispatch(config, owner.casefold(), state=state)
    assert len(events) == int(completed_dependency)
    if completed_dependency:
        assert events[0]["task_id"] == "AUTHORITY-001"
    launch.assert_not_called()


@pytest.mark.parametrize("requirement", [
    "waiting for dependencies", "waiting for upstream dependency",
    "waiting for dependency", "waiting for dependencies:",
    "waiting for prerequisite", "waiting for upstream",
])
@pytest.mark.parametrize("location", ["blocker", "next", "blocked_reason"])
def test_prerequisite_words_need_structural_resolver_authority(board, requirement, location):
    config, status, path = board
    message = f"{requirement}; provider handoff pending"
    if location == "blocker":
        status["blockers"] = [hard_blocker(message=message)]
        ordinary_note(status, path, "Ordinary note: status corrected; provider handoff is stale")
    elif location == "blocked_reason":
        status["tasks"][0][location] = message
        ordinary_note(status, path, "Ordinary note: status corrected; provider handoff is stale")
    else:
        ordinary_note(status, path, message)
    before = deepcopy(status)
    with dispatch_boundary(config) as (events, audit, launch):
        dispatch(config)
    assert json.loads(path.read_text()) == before
    assert events == []
    launch.assert_not_called()
    assert not any("No unresolved dependency" in str(call) for call in audit.call_args_list)


@pytest.mark.parametrize("requirement", [
    "waiting for dependencies", "waiting for upstream dependency",
    "waiting for dependency", "waiting for prerequisite", "waiting for upstream",
])
@pytest.mark.parametrize("routing_suffix", ["", "; provider handoff pending"])
def test_resolver_released_prerequisite_recovers_without_punctuation_authority(
    board, requirement, routing_suffix,
):
    config, status, path = board
    status["tasks"][0]["depends_on"] = ["UPSTREAM-001"]
    status["tasks"].append({"id": "UPSTREAM-001", "status": "done", "depends_on": []})
    status["blockers"] = [hard_blocker(kind="dependency", message=f"{requirement} UPSTREAM-001{routing_suffix}")]
    ordinary_note(status, path, "Ordinary note: status corrected; provider handoff is stale")
    note_ev = status["tasks"][0]["note_history"][-1]
    state = {"workers": {}, "queue": {"events": {}}}
    with dispatch_boundary(config) as (events, audit, launch):
        dispatch(config, state=state)
        latest = json.loads(path.read_text())
        assert latest["tasks"][0]["status"] == "todo"
        assert latest["blockers"][0]["status"] == "resolved"
        assert events == []
        launch.assert_not_called()
        orchestrator_note(
            latest,
            path,
            "Upstream dependency verified; resume dispatch",
            event_id=note_ev["event_id"],
            event_version=note_ev["event_version"],
        )
        dispatch(config, state=state)
        dispatch(config, state=state)
    assert len(events) == 1
    assert events[0]["task_id"] == "AUTHORITY-001"
    launch.assert_not_called()


@pytest.mark.parametrize("message", [
    "Ordinary note: status corrected; provider handoff is stale",
    "owned_paths notification: provider routing and handoff unchanged",
    "handoff metadata correction only",
    "stale provider notification only",
])
def test_note_cannot_release_canonical_external_blocker(board, message):
    config, status, path = board
    status["blockers"] = [hard_blocker()]
    ordinary_note(status, path, message)
    before = deepcopy(status)
    with dispatch_boundary(config) as (events, audit, launch):
        dispatch(config)
    assert json.loads(path.read_text()) == before
    assert events == []
    launch.assert_not_called()
    assert not any("No unresolved dependency" in str(call) for call in audit.call_args_list)


@pytest.mark.parametrize("completed_dependency", [False, True])
@pytest.mark.parametrize("blocker_message", [
    "External-data/dataset. A1 raw/masked and A2/A3 live still missing; provider handoff pending",
    "External-data/dataset gate: provider handoff pending; A1 raw/masked and A2/A3 live still missing",
    "Human approval pending; provider retry still blocked",
    "Human/Ops gate: provider handoff pending; manual approval still missing",
    "Unclassified business gate: provider handoff pending; input still missing",
    "unrecorded business input still missing; provider handoff pending",
    "A1 raw/masked and A2/A3 live still missing; provider handoff pending",
    "dependency gate: UPSTREAM-DATASET-001; unrelated business gate: provider handoff pending",
    "waiting for dependencies: UPSTREAM-DATASET-001; awaiting human approval",
    "waiting for dependencies: UPSTREAM-DATASET-001; awaiting client consent; provider handoff pending",
    "waiting for dependencies: UPSTREAM-DATASET-001; provider failed; requires operator sign-off",
    "仍欠業主准許；provider handoff pending",
    "依賴尚未就緒；provider handoff pending",
    "Freigabe ausstehend; provider handoff pending",
    "موافقة معلقة؛ provider handoff pending",
    "waiting for upstream dependency; awaiting client consent; provider handoff pending",
    "waiting for prerequisite; 仍欠業主准許；provider handoff pending",
    "waiting for dependencies; unrecorded input pending; provider handoff pending",
    "pending_human; provider handoff pending",
    "approval=pending; provider handoff pending",
    "gate_status=pending_human_signoff; provider handoff pending",
    "waiting for dependencies: UPSTREAM-DATASET-001; pending_human; provider handoff pending",
    "waiting for dependencies: UPSTREAM-DATASET-001; approval=pending; provider handoff pending",
    "waiting for `human approval`; provider handoff pending",
    "`仍欠業主准許`；provider handoff pending",
    "`pending_human`; provider handoff pending",
    "`approval=pending`; provider handoff pending",
    "`external_data_gate`; provider handoff pending",
    "`Human/Ops`; provider handoff pending",
    "`External-data/dataset`; provider handoff pending",
    "```\nawaiting client consent\n```; provider handoff pending",
    "waiting for dependencies: UPSTREAM-DATASET-001; `pending_human`; provider handoff pending",
    "deployment job pending; provider handoff pending",
    "waiting for deploy job; provider handoff pending",
    "production 相關 job pending; provider handoff pending",
    "waiting for dependencies: UPSTREAM-DATASET-001; deployment job pending; provider handoff pending",
    # A path or filename can name the missing deliverable; path syntax alone
    # is not a code reference. Only an explicit refs=/see clause or a failure
    # location proves that.
    "waiting for dataset.csv; provider handoff pending",
    "waiting for docs/approval.json; provider handoff pending",
    "waiting for attestation.json; provider handoff pending",
    "waiting for payload.csv; provider handoff pending",
    "required manifest.json; provider handoff pending",
    "waiting for `payload.csv`; provider handoff pending",
    "waiting for “manifest.json”; provider handoff pending",
    "等待「payload.csv」；provider handoff pending",
    "waiting for /srv/inbox/payload; provider handoff pending",
    "waiting for ./out/payload; provider handoff pending",
    "waiting for ../handoff/payload; provider handoff pending",
    "waiting for ~/provider/handoff; provider handoff pending",
    "waiting for /provider/worktree; provider handoff pending",
    "`/provider/worktree`; provider handoff pending",
    "/provider/worktree",
    "`docs/dataset`; provider handoff pending",
    "/tmp/dataset; provider handoff pending",
    "see payload.csv when provider handoff pending",
    "provider failure in payload.csv still pending approval",
    "waiting for dependencies: UPSTREAM-DATASET-001; waiting for payload.csv; provider handoff pending",
    "waiting for dependencies: UPSTREAM-DATASET-001; /provider/worktree",
    # Extensionless relative paths must stay atomic even when every component
    # is an allowed routing word. A demanded path is not a routing failure.
    "waiting for `auth/credentials`; provider handoff pending",
    "required runtime/credentials; provider handoff pending",
    "waiting for provider/worktree; provider handoff pending",
    "auth/credentials; provider handoff pending",
    "`provider/worktree`; provider handoff pending",
    "waiting for ./auth/credentials; provider handoff pending",
    "waiting for auth/current_credentials; provider handoff pending",
    "waiting for provider/worktree failure; provider handoff pending",
    "required provider quota/worktree failure; provider handoff pending",
    "waiting for dependencies: UPSTREAM-DATASET-001; waiting for `auth/credentials`; provider handoff pending",
    "waiting for dependencies: UPSTREAM-DATASET-001; required runtime/credentials; provider handoff pending",
    "waiting for dependencies: UPSTREAM-DATASET-001; provider/worktree",
])
def test_mixed_gate_prose_is_not_erased_as_a_path(board, completed_dependency, blocker_message):
    config, status, path = board
    if completed_dependency:
        status["tasks"][0]["depends_on"] = ["UPSTREAM-DATASET-001"]
        status["tasks"].append({"id": "UPSTREAM-DATASET-001", "status": "done", "depends_on": []})
    status["blockers"] = [hard_blocker(message=blocker_message)]
    ordinary_note(status, path, "Ordinary note: status corrected; provider handoff is stale")
    before = deepcopy(status)
    with dispatch_boundary(config) as (events, audit, launch):
        dispatch(config)
    assert json.loads(path.read_text()) == before
    assert events == []
    launch.assert_not_called()
    assert not any("No unresolved dependency" in str(call) for call in audit.call_args_list)


@pytest.mark.parametrize("gate", [
    {"requires_human_approval": True}, {"human_required_roles": ["ops"]},
    {"credentials_gate": True}, {"credential_gate": True},
    {"deployment_gate": True}, {"production_gate": True},
    {"external_data_gate": True}, {"human_gate": {"status": "pending"}},
    {"gate_status": "pending_human_signoff"}, {"waiting_for": "Human/Ops"},
    {"non_dispatchable": True}, {"task_class": "human_gate"},
    {"blocked_reason": "dataset still missing"},
    {"blocked_reason": "External-data/dataset gate: stale provider handoff pending"},
    {"blocked_reason": "External-data/dataset. A1 raw/masked and A2/A3 live still missing; provider handoff pending"},
    {"blocked_reason": "Human approval pending; provider retry still blocked"},
    {"blocked_reason": "仍欠業主准許；provider handoff pending"},
    {"blocked_reason": "pending_human; provider handoff pending"},
    {"blocked_reason": "approval=pending; provider handoff pending"},
    {"blocked_reason": "deployment job pending; provider handoff pending"},
    {"blocked_reason": "waiting for deploy job; provider handoff pending"},
    {"blocked_reason": "waiting for `auth/credentials`; provider handoff pending"},
    {"blocked_reason": "required runtime/credentials; provider handoff pending"},
    {"blocked_reason": "waiting for provider/worktree; provider handoff pending"},
])
def test_structured_gate_survives_note(board, gate):
    config, status, path = board
    status["tasks"][0].update(gate)
    ordinary_note(status, path, "provider handoff stale notification")
    with dispatch_boundary(config) as (events, audit, launch):
        dispatch(config)
    assert json.loads(path.read_text()) == status
    assert events == []
    launch.assert_not_called()


@pytest.mark.parametrize("blocker", [
    hard_blocker(message="provider failed; requires operator sign-off"),
    hard_blocker(message="Human approval pending; provider retry still blocked"),
    hard_blocker(message="approval required after stale handoff"),
    hard_blocker(message="unrecorded business input still missing"),
    hard_blocker(message="仍欠業主准許；provider handoff pending"),
    hard_blocker(message="provider error", waiting_for="Human/Ops"),
    hard_blocker(message="provider error", external_data_gate=True),
    hard_blocker(message="provider handoff notification", kind="external_data"),
    hard_blocker(message="stale worktree notification", kind="human_gate"),
    hard_blocker(message="provider notification", kind="cross_repo_delivery"),
    hard_blocker(message="stale provider", status="unknown"),
])
def test_completed_dependency_cannot_release_an_independent_blocker(board, blocker):
    config, status, path = board
    status["tasks"][0]["depends_on"] = ["UPSTREAM-DATASET-001"]
    status["tasks"].append({"id": "UPSTREAM-DATASET-001", "status": "done", "depends_on": []})
    status["blockers"] = [hard_blocker(kind="dependency", message="waiting for dependencies: UPSTREAM-DATASET-001"), blocker]
    ordinary_note(status, path, "provider stale handoff notification")
    with dispatch_boundary(config) as (events, audit, launch):
        dispatch(config)
    assert json.loads(path.read_text()) == status
    assert events == []
    launch.assert_not_called()


@pytest.mark.parametrize("scenario", ["routing", "resolved", "dependency", "unrelated", "references", "reassigned"])
def test_released_scheduler_owned_gate_still_recovers_and_enqueues(board, scenario):
    config, status, path = board
    task = status["tasks"][0]
    task["next"] = "stale provider/worktree failure; retry dispatch"
    should_recover = scenario in {"dependency", "references"}
    task["waiting_for"] = "Claude"
    if scenario == "routing":
        status["blockers"] = [hard_blocker(message="provider quota/worktree failure")]
    elif scenario == "reassigned":
        task["next"] = "Auto-reassigned away from sidecar-only lane Codex; owner Codex -> Claude."
    elif scenario == "resolved":
        status["blockers"] = [hard_blocker(status="resolved", resolved_at="2026-10-02T00:00:00Z")]
    elif scenario == "references":
        task.update(depends_on=["UPSTREAM-DATASET-001"], next="stale provider failure in scripts/deployment.py; retry dispatch")
        status["tasks"].append({"id": "UPSTREAM-DATASET-001", "status": "done", "depends_on": []})
        status["blockers"] = [hard_blocker(kind="dependency", message="provider failure in scripts/deployment.py; refs=docs/dataset.json; UPSTREAM-DATASET-001")]
    elif scenario == "dependency":
        task.update(depends_on=["UPSTREAM-DATASET-001"], next="waiting for dependencies: UPSTREAM-DATASET-001")
        status["tasks"].append({"id": "UPSTREAM-DATASET-001", "status": "done", "depends_on": []})
        status["blockers"] = [hard_blocker(kind="dependency", message=task["next"])]
    else:
        status["blockers"] = [hard_blocker(task_id="OTHER-TASK")]
    save(path, status)
    with dispatch_boundary(config) as (events, audit, launch):
        dispatch(config)
    latest = json.loads(path.read_text())
    assert latest["tasks"][0]["status"] == ("todo" if should_recover else "blocked")
    assert len(events) == int(should_recover)
    if should_recover:
        assert events[0]["task_id"] == "AUTHORITY-001"
    launch.assert_not_called()
    for blocker in latest["blockers"]:
        if should_recover:
            assert blocker["status"] == "resolved"
        elif scenario == "resolved":
            assert blocker["status"] == "resolved"
            assert latest["blockers"] == status["blockers"]  # historical resolution untouched
        else:
            assert blocker["status"] == "open"


@pytest.mark.parametrize("missing", ["blockers", "revision"])
def test_incomplete_canonical_snapshot_fails_closed(board, missing):
    config, status, path = board
    status.pop("blockers" if missing == "blockers" else "_status_write_revision")
    ordinary_note(status, path, "provider handoff stale notification")
    with dispatch_boundary(config) as (events, audit, launch):
        dispatch(config)
    assert json.loads(path.read_text()) == status
    assert events == []


def test_task_only_map_is_not_authority_even_without_dependencies(board):
    config, status, path = board
    task = status["tasks"][0]
    task["next"] = "stale provider handoff"
    assert not supervisor.blocked_task_auto_recovery_eligible(config, task, {task["id"]: task})
    assert not supervisor.normalize_mainline_task_assignment(config, task, {task["id"]: task})


def test_task_must_match_the_authorizing_snapshot(board):
    config, status, path = board
    task = deepcopy(status["tasks"][0])
    task["next"] = "stale provider failure"
    assert not supervisor.blocked_task_auto_recovery_eligible(config, task, status_snapshot=status)


def test_snapshot_dependency_truth_overrides_optimistic_task_map(board):
    config, status, path = board
    task = status["tasks"][0]
    task.update(depends_on=["UPSTREAM-001"], next="stale provider", waiting_for="Claude")
    upstream = {"id": "UPSTREAM-001", "status": "blocked", "depends_on": [], "priority": "P1",
                "owner": "Codex", "reviewer": "Claude", "waiting_for": "Codex"}
    status["tasks"].append(upstream)
    optimistic = {task["id"]: task, upstream["id"]: {**upstream, "status": "done"}}
    assert not supervisor.blocked_task_auto_recovery_eligible(config, task, optimistic, status_snapshot=status)
    save(path, status)
    with dispatch_boundary(config) as (events, audit, launch):
        dispatch(config)
    assert json.loads(path.read_text()) == status
    assert events == []


@pytest.mark.parametrize("insertion_point", ["before_persist", "before_cas"])
def test_parallel_human_blocker_is_never_resolved_or_dispatched(board, insertion_point):
    config, status, path = board
    status["tasks"][0].update(depends_on=["UPSTREAM-001"], next="waiting for dependencies: UPSTREAM-001")
    status["tasks"].append({"id": "UPSTREAM-001", "status": "done", "depends_on": []})
    status["blockers"] = [hard_blocker(kind="dependency", message="waiting for dependencies: UPSTREAM-001")]
    save(path, status)
    real_persist = supervisor.persist_task_reassignment
    real_cas = supervisor.write_status_snapshot_if_current

    def add_human_blocker():
        latest = json.loads(path.read_text())
        latest["blockers"].append(hard_blocker(waiting_for="Human/Ops", message="manual approval"))
        latest["_status_write_revision"] = "parallel-canonical-write"
        save(path, latest)

    def persist_after_add(*args, **kwargs):
        add_human_blocker()
        return real_persist(*args, **kwargs)

    def cas_after_add(*args, **kwargs):
        add_human_blocker()
        return real_cas(*args, **kwargs)

    target = "persist_task_reassignment" if insertion_point == "before_persist" else "write_status_snapshot_if_current"
    callback = persist_after_add if insertion_point == "before_persist" else cas_after_add
    with dispatch_boundary(config) as (events, audit, launch), mock.patch.object(supervisor, target, side_effect=callback):
        dispatch(config)
    latest = json.loads(path.read_text())
    assert latest["tasks"][0]["status"] == "blocked"
    assert all(b["status"] == "open" for b in latest["blockers"])
    assert latest["_status_write_revision"] == "parallel-canonical-write"
    assert events == []
    launch.assert_not_called()
    assert any(call.args[1]["type"] == "stale_status_write_rejected" for call in audit.call_args_list)
    assert not any("No unresolved dependency" in str(call) for call in audit.call_args_list)


@pytest.mark.parametrize("name,expected", [
    ("Vega42", True), ("Codex999", False),
    ("Vega_East", True), ("Codex-999", False), ("Codex_999", False),
    ("Vega43", False), ("Vega42 dataset", False), ("Vega42 approval", False),
])
def test_only_registered_routing_identity_can_recover(board, name, expected):
    config, status, path = board
    config["agents"]["vega_east"] = {"id": "vega_east", "display_name": "Vega_East", "provider": "codex"}
    config["agents"]["vega-east"] = {"id": "vega-east", "display_name": "Vega42", "provider": "codex"}
    status["tasks"][0]["depends_on"] = ["UPSTREAM-001"]
    status["tasks"].append({"id": "UPSTREAM-001", "status": "done", "depends_on": []})
    status["blockers"] = [hard_blocker(kind="dependency", waiting_for=name, message="waiting for dependencies: UPSTREAM-001")]
    ordinary_note(status, path, "provider handoff stale")
    note_ev = status["tasks"][0]["note_history"][-1]
    state = {"workers": {}, "queue": {"events": {}}}
    with dispatch_boundary(config) as (events, audit, launch):
        dispatch(config, state=state)
        latest = json.loads(path.read_text())
        assert latest["tasks"][0]["status"] == ("todo" if expected else "blocked")
        assert latest["blockers"][0]["status"] == ("resolved" if expected else "open")
        assert events == []
        orchestrator_note(
            latest,
            path,
            "provider handoff stale",
            event_id=note_ev["event_id"],
            event_version=note_ev["event_version"],
        )
        dispatch(config, state=state)
        dispatch(config, state=state)
    after = json.loads(path.read_text())
    assert after["tasks"][0]["status"] == ("todo" if expected else "blocked")
    assert after["blockers"][0]["status"] == ("resolved" if expected else "open")
    assert len(events) == int(expected)
    launch.assert_not_called()


@pytest.mark.parametrize("source", ["blocker", "task"])
def test_unknown_wait_is_not_masked_before_recovery(board, source):
    config, status, path = board
    status["blockers"] = [hard_blocker(message="provider quota failure")]
    record = status["blockers"][0] if source == "blocker" else status["tasks"][0]
    record["waiting_for"] = "Vega43"
    ordinary_note(status, path, "provider handoff stale")
    note_ev = status["tasks"][0]["note_history"][-1]
    with dispatch_boundary(config) as (events, audit, launch):
        dispatch(config)
        latest = json.loads(path.read_text())
        assert latest["tasks"][0]["status"] == "blocked"
        assert latest["blockers"][0]["status"] == "open"
        assert not events
        orchestrator_note(
            latest,
            path,
            "provider handoff stale",
            event_id=note_ev["event_id"],
            event_version=note_ev["event_version"],
        )
        assert worker_failure_policy._undecided_task_event(config, latest["tasks"][0], status=latest) is None
        dispatch(config)
    after = json.loads(path.read_text())
    assert after["tasks"][0]["status"] == "blocked"
    assert after["blockers"][0]["status"] == "open"
    assert not events
    launch.assert_not_called()


@pytest.mark.parametrize("case,param", [
    ("unregistered_identity", "Codex999"),
    ("unregistered_identity", "Vega43"),
    ("unregistered_identity", "Vega42 approval"),
    ("unknown_waiting_for", "blocker"),
    ("unknown_waiting_for", "task"),
    ("uncompleted_dependency", "todo"),
    ("uncompleted_dependency", "in_progress"),
    ("uncompleted_dependency", "blocked"),
    ("prerequisite_without_depends_on", None),
])
def test_wrong_identity_and_uncompleted_dependency_rejected_without_undecided_note(board, case, param):
    config, status, path = board
    if case == "unregistered_identity":
        config["agents"]["vega_east"] = {"id": "vega_east", "display_name": "Vega_East", "provider": "codex"}
        config["agents"]["vega-east"] = {"id": "vega-east", "display_name": "Vega42", "provider": "codex"}
        status["blockers"] = [hard_blocker(message=f"{param} provider quota failure")]
        note_text = "provider handoff stale"
    elif case == "unknown_waiting_for":
        status["blockers"] = [hard_blocker(message="provider quota failure")]
        target = status["blockers"][0] if param == "blocker" else status["tasks"][0]
        target["waiting_for"] = "Vega43"
        note_text = "provider handoff stale"
    elif case == "uncompleted_dependency":
        status["tasks"][0]["depends_on"] = ["UPSTREAM-001"]
        status["tasks"].append({"id": "UPSTREAM-001", "status": param, "depends_on": []})
        status["blockers"] = [hard_blocker(message="waiting for dependencies: UPSTREAM-001")]
        note_text = "waiting for dependencies: UPSTREAM-001"
    else:
        status["blockers"] = [hard_blocker(message="waiting for dependencies; provider handoff pending")]
        note_text = "waiting for dependencies; provider handoff pending"
    orchestrator_note(status, path, note_text)
    assert worker_failure_policy._undecided_task_event(config, status["tasks"][0], status=status) is None
    with dispatch_boundary(config) as (events, audit, launch):
        dispatch(config)
    latest = json.loads(path.read_text())
    assert latest["tasks"][0]["status"] == "blocked"
    assert latest["blockers"][0]["status"] == "open"
    assert events == []
    launch.assert_not_called()


@pytest.mark.parametrize("scenario", ["routing", "dependency"])
def test_native_orchestrator_event_recovers_and_dispatches_once(board, scenario):
    config, status, path = board
    if scenario == "routing":
        status["blockers"] = [hard_blocker(message="Codex provider quota/worktree failure; refs=seed/dataset")]
        note_text = "provider handoff stale"
    else:
        status["tasks"][0]["depends_on"] = ["UPSTREAM-001"]
        status["tasks"].append({"id": "UPSTREAM-001", "status": "done", "depends_on": []})
        status["blockers"] = [hard_blocker(kind="dependency", message="waiting for dependencies: UPSTREAM-001; provider handoff pending")]
        note_text = "waiting for dependencies: UPSTREAM-001"
    orchestrator_note(status, path, note_text)
    assert worker_failure_policy._undecided_task_event(config, status["tasks"][0], status=status) is None
    state = {"workers": {}, "queue": {"events": {}}}
    with dispatch_boundary(config) as (events, audit, launch):
        dispatch(config, state=state)
        dispatch(config, state=state)
    latest = json.loads(path.read_text())
    expected = scenario == "dependency"
    assert latest["tasks"][0]["status"] == ("todo" if expected else "blocked")
    assert latest["blockers"][0]["status"] == ("resolved" if expected else "open")
    assert len(events) == int(expected)
    if expected:
        assert events[0]["task_id"] == "AUTHORITY-001"
    launch.assert_not_called()


@pytest.mark.parametrize("versioned", [False, True])
@pytest.mark.parametrize("extra_gate", [None, "human", "independent", "note", "reopen"])
def test_native_engineering_decision_dispatches_once_without_bypassing_other_obligations(board, versioned, extra_gate):
    config, status, path = board
    task = status["tasks"][0]
    task.update(waiting_for="Orchestrator", next="NativeParserConflict: NATIVE_PARSER_ROOT_DEADLINE_EXPIRED",
                branch="task/AUTHORITY-001", artifacts=["preserved.py"], review_reopen_history=[])
    blocker = hard_blocker(waiting_for="Orchestrator", message=task["next"], created_at="2026-12-27T21:26:29Z")
    source = {"task_id": task["id"], "type": "blocker", "agent": "Codex", "ts": blocker["created_at"],
              "message": f"Blocked on Orchestrator: {blocker['message']}"}
    if versioned:
        identity = {"event_schema_version": 1, "event_id": "native-blocker", "event_version": 1}
        blocker.update(identity)
        source.update(identity)
        task["task_event_version"] = 1
    status["blockers"] = [blocker]
    log_path = activity_log_path(path)
    log_path.write_text(json.dumps(source) + "\n")
    if extra_gate in {"human", "independent"}:
        status["blockers"].append(hard_blocker(
            waiting_for="Human/Ops" if extra_gate == "human" else "Claude",
            kind="human_gate" if extra_gate == "human" else "independent_review",
            message="Separate manual approval" if extra_gate == "human" else "Independent review still pending",
        ))
    elif extra_gate == "note":
        ordinary_note(status, path, "Separate unresolved owner decision")
    elif extra_gate == "reopen":
        # Native reviewer reopen predates the engineering block, and is not
        # implicitly covered by deciding that later blocker.
        with (mock.patch.object(ai_status, "current_actor_validated", return_value="Claude"),
              mock.patch.object(ai_status, "LOG_FILE", log_path)):
            # No board obligation existed when the finding was originally filed.
            preblock = deepcopy(status)
            preblock["blockers"] = []
            preblock["tasks"][0].pop("waiting_for", None)
            preblock["tasks"][0]["status"] = "in_progress"
            ai_status.command_reopen(preblock, [task["id"], "Separate reviewer finding"])
        task.update({key: deepcopy(value) for key, value in preblock["tasks"][0].items()
                     if key in {"review_reopen_history", "review_reopen_count", "task_event_version", "last_task_event"}})
    protected = {key: deepcopy(task.get(key)) for key in
                 ("owner", "reviewer", "branch", "artifacts", "review_reopen_history")}
    save(path, status)
    runtime = {"workers": {}, "queue": {"events": {}}}
    with dispatch_boundary(config) as (events, audit, launch):
        # Several ticks and a flagless Orchestrator note cannot unlock it.
        dispatch(config, state=runtime)
        orchestrator_note(status, path, "Approved, resume (ordinary note only)")
        dispatch(config, state=runtime)
        assert events == []
        if versioned:
            orchestrator_note(status, path, "Exact native engineering decision",
                              event_id=blocker["event_id"], event_version=blocker["event_version"])
        else:
            fingerprint = ai_status._blocker_identity_ref(task["id"], blocker)["legacy_blocker_fingerprint"]
            orchestrator_note(status, path, "Exact legacy engineering decision",
                              legacy_event_id=f"legacy:blocker:{fingerprint}")
        assert status["blockers"][0]["status"] == "resolved"
        if extra_gate:
            assert task["status"] == "blocked"
        dispatch(config, state=runtime)
        dispatch(config, state=runtime)
        dispatch(config, state=runtime)
    latest = json.loads(path.read_text())
    assert len(events) == int(extra_gate is None)
    if events:
        assert events[0]["task_id"] == task["id"]
    for key, value in protected.items():
        assert latest["tasks"][0].get(key) == value
    if extra_gate in {"human", "independent"}:
        assert latest["blockers"][1]["status"] == "open"
    launch.assert_not_called()


def native_blocker(status, path, message, *, versioned, actor="Codex"):
    """File the owner's engineering wait through the real command.

    An unversioned one is then reduced, on the board and in the log, to the
    shape cards had before blockers carried an event identity.
    """
    log_path = activity_log_path(path)
    task = status["tasks"][0]
    before = {key: deepcopy(task[key]) for key in ("task_event_version", "last_task_event") if key in task}
    with (mock.patch.object(ai_status, "current_actor_validated", return_value=actor),
          mock.patch.object(ai_status, "LOG_FILE", log_path)):
        ai_status.command_blocker(status, [task["id"], message, "Orchestrator"])
    blocker = status["blockers"][-1]
    if versioned:
        decision = {"event_id": blocker["event_id"], "event_version": blocker["event_version"]}
    else:
        for key in ("task_event_version", "last_task_event"):
            task.pop(key, None)
        task.update(before)
        rows = [json.loads(line) for line in log_path.read_text(encoding="utf-8").split("\n") if line.strip(" \t")]
        for field in ("event_schema_version", "event_id", "event_version"):
            blocker.pop(field)
            rows[-1].pop(field)
        log_path.write_text("".join(json.dumps(row, ensure_ascii=False) + "\n" for row in rows), encoding="utf-8")
        decision = {"legacy_event_id": ai_status._legacy_native_blocker_ref(task["id"], blocker)[1]}
    save(path, status)
    return decision


@pytest.mark.parametrize("engineering_first", [True, False])
@pytest.mark.parametrize("versioned_blocker", [True, False])
@pytest.mark.parametrize("versioned_handover", [True, False])
@pytest.mark.parametrize("kind", ["note", "reopen"])
def test_engineering_and_handed_over_decisions_settle_separately_then_dispatch_once(
    board, kind, versioned_handover, versioned_blocker, engineering_first,
):
    """The handover is the scheduler's own; neither decision may stand in for the other."""
    config, status, path = board
    task = status["tasks"][0]
    task.update(status="in_progress", branch="task/AUTHORITY-001", artifacts=["preserved.py"])
    log_path = activity_log_path(path)
    if kind == "note":
        native_note(status, path, "Owner asks which way to go", actor="Codex")
        history = task["note_history"]
    else:
        with (mock.patch.object(ai_status, "current_actor_validated", return_value="Claude"),
              mock.patch.object(ai_status, "LOG_FILE", log_path)):
            ai_status.command_reopen(status, [task["id"], "Reviewer finding"])
        history = task["review_reopen_history"]
    if not versioned_handover:
        for field in ("event_schema_version", "event_id", "event_version"):
            history[-1].pop(field)
            for handoff in status["handoffs"]:
                handoff.pop(field, None)
    save(path, status)
    runtime = {"workers": {}, "queue": {"events": {}}}
    with dispatch_boundary(config, mock_churn=False) as (events, audit, launch):
        dispatch(config, state=runtime)
        status = json.loads(path.read_text())
        task = status["tasks"][0]
        handed = task["review_churn_decision_event"]
        assert (task["status"], task["waiting_for"], handed["kind"]) == ("blocked", "Orchestrator", kind)
        assert bool(handed["event_version"]) is versioned_handover
        handover = ({"event_id": handed["event_id"], "event_version": handed["event_version"]}
                    if versioned_handover else {"legacy_event_id": handed["legacy_event_id"]})
        engineering = native_blocker(status, path, "NATIVE_PARSER_ROOT_DEADLINE_EXPIRED", versioned=versioned_blocker)
        assert task["review_churn_decision_event"] == handed

        def rows(decision):
            ref = ai_status._normalized_task_event_ref(
                task["id"], {**decision, **({"event_schema_version": 1} if "event_id" in decision else {})})
            matches = {"blockers": ai_status._blocker_matches_decision_ref, "handoffs": ai_status._record_matches_task_event_ref}
            return [row for name in ("blockers", "handoffs") for row in status[name]
                    if matches[name](row, ref)
                    and "Orchestrator" in (row.get("waiting_for"), row.get("to"))]

        assert len(rows(handover)) == 2  # The scheduler's blocker and its handoff.
        assert len(rows(engineering)) == 1
        protected = {key: deepcopy(task.get(key)) for key in
                     ("owner", "reviewer", "branch", "artifacts", "review_reopen_history", "review_reopen_count")}
        first, second = (engineering, handover) if engineering_first else (handover, engineering)
        untouched = deepcopy(rows(second))

        # Neither prose nor scheduler ticks decide anything.
        orchestrator_note(status, path, "Approved, resume (ordinary note only)")
        dispatch(config, state=runtime)
        status = json.loads(path.read_text())
        task = status["tasks"][0]
        assert rows(second) == untouched
        assert events == []

        orchestrator_note(status, path, "First exact decision", **first)
        first_note = deepcopy(task["note_history"][-1])
        assert (task["status"], task["waiting_for"]) == ("blocked", "Orchestrator")
        assert rows(second) == untouched
        assert all(row["resolution_ref"].endswith(f"{first_note['event_id']}:v{first_note['event_version']}")
                   for row in rows(first))
        if engineering_first:
            assert task["review_churn_decision_event"] == handed
        dispatch(config, state=runtime)
        dispatch(config, state=runtime)
        status = json.loads(path.read_text())
        task = status["tasks"][0]
        assert rows(second) == untouched
        assert (task["status"], events) == ("blocked", [])

        # Replaying the first decision never reaches the second obligation.
        replay = deepcopy(status)
        with (mock.patch.object(ai_status, "current_actor_validated", return_value="Orchestrator"),
              mock.patch.object(ai_status, "LOG_FILE", path.parent / "replay.jsonl")):
            (path.parent / "replay.jsonl").write_bytes(log_path.read_bytes())
            flags = [f"--{key.replace('_', '-')}={value}" for key, value in first.items()]
            if "legacy_event_id" in first and engineering_first:
                with pytest.raises(SystemExit, match="resolved"):
                    ai_status.command_note(replay, [task["id"], "Replay", *flags])
                assert replay == status
            else:
                ai_status.command_note(replay, [task["id"], "Replay", *flags])
        assert replay["tasks"][0]["status"] == "blocked"
        assert replay["blockers"] == status["blockers"]
        assert replay["handoffs"] == status["handoffs"]

        settled_first = deepcopy(rows(first))
        orchestrator_note(status, path, "Second exact decision", **second)
        second_note = task["note_history"][-1]
        assert task["status"] == "in_progress"
        assert "waiting_for" not in task
        assert rows(first) == settled_first
        assert all(row["resolution_ref"].endswith(f"{second_note['event_id']}:v{second_note['event_version']}")
                   for row in rows(second))
        assert first_note in task["note_history"]
        if engineering_first:
            settled = task["review_churn_decision_event"]
            assert {key: settled[key] for key in handed} == handed
            assert settled["settled_by_event_id"] == second_note["event_id"]
        for _ in range(3):
            dispatch(config, state=runtime)
    latest = json.loads(path.read_text())["tasks"][0]
    assert [event["task_id"] for event in events] == [task["id"]]
    for key, value in protected.items():
        assert latest.get(key) == value
    launch.assert_not_called()


def test_versioned_legacy_prefixed_blocker_settles_and_dispatches_once(board):
    config, status, path = board
    task = status["tasks"][0]
    task.update(status="in_progress", branch="task/AUTHORITY-001", artifacts=["preserved.py"],
                review_reopen_history=[])
    decision = native_blocker(status, path, "Prefixed v1 blocker", versioned=True)
    v1_id = "legacy:blocker:v1-authority"
    v1_ver = decision["event_version"]
    status["blockers"][-1]["event_id"] = v1_id
    task["last_task_event"]["event_id"] = v1_id
    log_path = activity_log_path(path)
    rows = [json.loads(line) for line in log_path.read_text().splitlines()]
    rows[-1]["event_id"] = v1_id
    log_path.write_text("".join(json.dumps(row) + "\n" for row in rows))
    save(path, status)
    before, log = deepcopy(status), log_path.read_bytes()
    protected = {key: deepcopy(task.get(key)) for key in
                 ("owner", "reviewer", "branch", "artifacts", "review_reopen_history")}
    runtime = {"workers": {}, "queue": {"events": {}}}
    with dispatch_boundary(config) as (events, audit, launch):
        with pytest.raises(SystemExit, match="Cannot decide legacy blocker|Unknown event reference"):
            orchestrator_note(status, path, "Wrong legacy flag", legacy_event_id=v1_id)
        assert status == before
        assert log_path.read_bytes() == log
        orchestrator_note(status, path, "Approved, resume (ordinary note only)")
        assert status["tasks"][0]["status"] == "blocked"
        dispatch(config, state=runtime)
        assert events == []
        orchestrator_note(status, path, "Exact v1 prefixed decision", event_id=v1_id, event_version=v1_ver)
        assert status["blockers"][-1]["status"] == "resolved"
        assert status["tasks"][0]["status"] == "in_progress"
        for _ in range(3):
            dispatch(config, state=runtime)
    latest = json.loads(path.read_text())["tasks"][0]
    assert [event["task_id"] for event in events] == [task["id"]]
    for key, value in protected.items():
        assert latest.get(key) == value
    launch.assert_not_called()


@contextmanager
def clock(at):
    """One second for both writers: the native commands and the Supervisor."""
    with ExitStack() as stack:
        stack.enter_context(mock.patch.object(ai_status, "iso_now", return_value=at))
        for module in (common, supervisor):  # worker_failure_policy takes its clock from supervisor on each call.
            stack.enter_context(mock.patch.object(module, "utc_now", return_value=at))
        yield


def repair_reviewer(config, path, in_window=None):
    """Move the reviewer through the real assignment repair; run `in_window` between its board commit and its log."""
    task = json.loads(path.read_text())["tasks"][0]
    # The owner's account pool now holds the reviewer too, which the repair must undo.
    config["agents"]["claude"]["account_pool"] = config["agents"]["codex"]["account_pool"]
    config["agents"]["antigravity"] = {
        "id": "antigravity", "display_name": "Antigravity", "provider": "antigravity", "account_pool": "third",
    }
    config["providers"]["antigravity"] = {}
    config["worker_reassignment"] = {"enabled": True, "reviewer_fallbacks": {"Claude": ["Antigravity"]}}
    real_write = supervisor.write_activity_log
    reached = []

    def write(write_config, entry):
        if entry.get("type") == ai_status.ASSIGNMENT_REPAIR_LOG_TYPE:
            reached.append(entry)
            if in_window:
                in_window()
        real_write(write_config, entry)

    snapshot = json.loads(path.read_text())
    with (
        mock.patch.object(supervisor, "sync_status_pipeline", return_value=True),
        mock.patch.object(supervisor, "agent_auto_dispatch_block_reason", return_value=None),
        mock.patch.object(supervisor, "provider_runtime_config_block_reason", return_value=None),
        mock.patch.object(supervisor, "write_activity_log", side_effect=write),
    ):
        moved = supervisor.normalize_task_assignment_integrity(
            config, {"workers": {}, "queue": {"events": {}}}, snapshot, snapshot["tasks"][0])
    assert moved and len(reached) == 1
    latest = json.loads(path.read_text())
    assert (latest["tasks"][0]["owner"], latest["tasks"][0]["reviewer"]) == (task["owner"], "Antigravity")
    return latest


def add_third_agent(config):
    config["agents"]["antigravity"] = {
        "id": "antigravity", "display_name": "Antigravity", "provider": "codex", "account_pool": "third"}


def date_archives(root, at=datetime(2026, 12, 27, 21, 15, tzinfo=UTC)):
    """The waits here are filed at fixed times, so a rotation before one needs its time as well."""
    for archive in root.rglob("*.gz"):
        os.utime(archive, (at.timestamp(), at.timestamp()))


def rotate_away(log_path, *, keep=0):
    """Rotate through the real writer before the wait is filed."""
    with (
        mock.patch.object(ai_status, "LOG_FILE", log_path),
        mock.patch.object(ai_status, "LOG_ROTATE_MAX_BYTES", 1),
        mock.patch.object(ai_status, "LOG_ROTATE_KEEP_LINES", keep),
    ):
        assert ai_status.maybe_rotate_activity_log() is not None
        assert len(ai_status.load_logs(strict=True)) == keep
    date_archives(log_path.parent)


def assert_refused_without_change(status, path, decision, match):
    log_path = activity_log_path(path)
    before, board_bytes, log = deepcopy(status), path.read_bytes(), log_path.read_bytes()
    with pytest.raises(SystemExit, match=match):
        orchestrator_note(status, path, "Refused decision", **decision)
    assert status == before
    assert path.read_bytes() == board_bytes
    assert log_path.read_bytes() == log


def seed_assigned_card(config, status, path):
    """An in-progress card whose assignment is logged by the real command."""
    status["agents"] = []
    task = status["tasks"][0]
    task.update(status="in_progress", priority="P1", branch="task/AUTHORITY-001", artifacts=["preserved.py"],
                review_reopen_history=[])
    with (mock.patch.object(ai_status, "current_actor_validated", return_value="Orchestrator"),
          mock.patch.object(ai_status, "iso_now", return_value="2026-12-27T20:00:00Z"),
          mock.patch.object(ai_status, "LOG_FILE", activity_log_path(path))):
        ai_status.command_assign(status, [task["id"], "Codex", "Claude"])
    save(path, status)


@pytest.mark.parametrize("assign_rotated_away", [True, False])
@pytest.mark.parametrize("supervisor_dies", [True, False])
def test_reviewer_repair_committed_before_its_log_record_keeps_the_wait(board, assign_rotated_away, supervisor_dies):
    """The board changes hands before the log says so; the old source must not decide in between or after."""
    config, status, path = board
    log_path = activity_log_path(path)
    seed_assigned_card(config, status, path)
    if assign_rotated_away:
        rotate_away(log_path)
    with mock.patch.object(ai_status, "iso_now", return_value="2026-12-27T21:26:29Z"):
        decision = native_blocker(status, path, "Engineering wait before the repair", versioned=False)
    match = "roles are not proven unchanged|roles changed after"

    class SupervisorDied(Exception):
        pass

    def in_window():
        latest = json.loads(path.read_text())
        assert latest["tasks"][0]["reviewer"] == "Antigravity"
        assert ai_status.ASSIGNMENT_REPAIR_LOG_TYPE not in log_path.read_text()
        assert [(item["from"], item["to"]) for item in latest["handoffs"]] == [("Claude", "Antigravity")]
        assert_refused_without_change(latest, path, decision, match)
        if supervisor_dies:
            raise SupervisorDied

    if supervisor_dies:
        with pytest.raises(SupervisorDied):
            repair_reviewer(config, path, in_window)
    else:
        repair_reviewer(config, path, in_window)
    latest = json.loads(path.read_text())
    assert_refused_without_change(latest, path, decision, match)
    runtime = {"workers": {}, "queue": {"events": {}}}
    with dispatch_boundary(config) as (events, _audit, launch):
        dispatch(config, state=runtime)
        dispatch(config, state=runtime)
    after = json.loads(path.read_text())
    assert events == []
    assert after["tasks"][0]["status"] == "blocked"
    assert after["tasks"][0]["waiting_for"] == "Orchestrator"
    assert after["blockers"] == latest["blockers"]
    assert after["handoffs"] == latest["handoffs"]
    launch.assert_not_called()


def assert_never_dispatches(config, path, agent_id="codex"):
    before = json.loads(path.read_text())
    runtime = {"workers": {}, "queue": {"events": {}}}
    with dispatch_boundary(config) as (events, _audit, launch):
        dispatch(config, agent_id, state=runtime)
        dispatch(config, agent_id, state=runtime)
    after = json.loads(path.read_text())
    assert events == []
    assert (after["tasks"], after["blockers"], after["handoffs"]) == (
        before["tasks"], before["blockers"], before["handoffs"])
    launch.assert_not_called()


def assert_settles_and_dispatches_once(config, path, decision, agent_id="codex"):
    """The exact decision resumes the card once; a replay changes nothing and wakes nobody."""
    status = json.loads(path.read_text())
    keep = ("owner", "reviewer", "branch", "artifacts", "review_reopen_history", "assignment_note")
    protected = {key: deepcopy(status["tasks"][0].get(key)) for key in keep}
    handoffs = deepcopy(status["handoffs"])
    runtime = {"workers": {}, "queue": {"events": {}}}
    with dispatch_boundary(config) as (events, _audit, launch):
        dispatch(config, agent_id, state=runtime)
        assert events == []
        orchestrator_note(status, path, "Exact decision", **decision)
        dispatch(config, agent_id, state=runtime)
        dispatch(config, agent_id, state=runtime)
        assert_refused_without_change(status, path, decision, "resolved")
        dispatch(config, agent_id, state=runtime)
    assert [event["task_id"] for event in events] == ["AUTHORITY-001"]
    latest = json.loads(path.read_text())
    assert {key: latest["tasks"][0].get(key) for key in keep} == protected
    assert latest["handoffs"] == handoffs
    launch.assert_not_called()


def refused_source(config, status, path, case):
    """Leave one recorded wait whose original record no longer proves it; returns the refusal."""
    log_path = activity_log_path(path)
    task, blocker = status["tasks"][0], status["blockers"][-1]

    def command(actor, function, *args):
        with (mock.patch.object(ai_status, "current_actor_validated", return_value=actor),
              mock.patch.object(ai_status, "LOG_FILE", log_path)):
            function(status, [task["id"], *args])

    def last_record_again(**changes):
        row = json.loads(log_path.read_text(encoding="utf-8").splitlines()[-1])
        return {**row, **changes}

    if case in {"twin with empty kind", "twin with a partial event", "twin retargeted twice"}:
        status["blockers"].append(deepcopy(blocker))
        if case == "twin with empty kind":
            status["blockers"][-1]["kind"] = ""
        elif case == "twin with a partial event":
            status["blockers"][-1]["event_version"] = 0
        else:
            command("Orchestrator", ai_status.command_retarget_blocker, "Codex", "hop", "--index=1")
            command("Codex", ai_status.command_retarget_blocker, "Claude", "hop", "--index=1")
        return "another blocker row could come from the same original activity record"
    if case == "retargeted and back":
        command("Orchestrator", ai_status.command_retarget_blocker, "Codex", "answer first")
        command("Codex", ai_status.command_retarget_blocker, "Orchestrator", "decide")
        return "blocker was retargeted"
    if case == "same instant recorded twice":
        common.append_jsonl(log_path, last_record_again(ts="2026-12-28T05:26:29+08:00"))
        return "original unversioned activity record"
    if case == "record differs by one space":
        rows = log_path.read_text(encoding="utf-8").splitlines()
        rows[-1] = json.dumps(last_record_again(message="Blocked on Orchestrator:  Engineering wait"))
        log_path.write_text("\n".join(rows) + "\n", encoding="utf-8")
        return "original unversioned activity record"
    if case == "reviewer is the owner":
        task["reviewer"] = "Codex"
        return "reviewer cannot equal task owner"
    if case == "reviewer is not registered":
        task["reviewer"] = "GhostReviewer"
        return "not one registered worker|is invalid"
    away = ("Antigravity", "Claude") if case == "owner assigned away and back" else ("Codex", "Antigravity")
    command("Orchestrator", ai_status.command_assign, *away)
    command("Orchestrator", ai_status.command_assign, "Codex", "Claude")
    return "assignment|roles"


@pytest.mark.parametrize("case", [
    "twin with empty kind", "twin with a partial event", "twin retargeted twice", "retargeted and back",
    "same instant recorded twice", "record differs by one space", "reviewer is the owner",
    "reviewer is not registered", "owner assigned away and back", "reviewer assigned away and back",
])
def test_refused_legacy_source_never_dispatches(board, case):
    """One case per kind of refusal; `scripts/test_ai_status.py` holds every variant of each."""
    config, status, path = board
    seed_assigned_card(config, status, path)
    with clock("2026-12-27T21:26:29Z"):
        decision = native_blocker(status, path, "Engineering wait", versioned=False)
    status["handoffs"].append({"task_id": "AUTHORITY-001", "from": "Codex", "to": "Orchestrator", "status": "pending",
                               "message": "pending handover", "created_at": "2026-12-27T21:20:00Z"})
    match = refused_source(config, status, path, case)
    save(path, status)
    assert_refused_without_change(status, path, decision, match)
    if case.startswith("reviewer is"):
        # The audit replaces a reviewer that cannot review. That is not an answer to the wait.
        blockers, handoffs = deepcopy(status["blockers"]), deepcopy(status["handoffs"])
        with dispatch_boundary(config) as (events, _audit, _launch):
            dispatch(config)
        status = json.loads(path.read_text())
        task = status["tasks"][0]
        assert (events, task["reviewer"], task["status"], task["waiting_for"]) == ([], "Claude", "blocked", "Orchestrator")
        assert (status["blockers"], status["handoffs"][:len(handoffs)]) == (blockers, handoffs)
        assert_refused_without_change(status, path, decision, "roles changed after")
    assert_never_dispatches(config, path)
    blockers, handoffs = deepcopy(status["blockers"]), deepcopy(status["handoffs"])
    orchestrator_note(status, path, "Approved, resume (ordinary note only)")
    assert (status["tasks"][0]["status"], status["blockers"], status["handoffs"]) == ("blocked", blockers, handoffs)
    assert_never_dispatches(config, path)


@pytest.mark.parametrize("second", ["activity record", "blocker"])
@pytest.mark.parametrize(("recorded", "differs", "proven"), [
    ("2026-12-28T20:26:29", {}, False), ("2026-12-26T22:26:29", {}, False),
    ("2026-12-28T21:26:30", {}, False), ("2026-12-26T21:26:28", {}, False),  # A day and a second away.
    ("2027-06-01T00:00:00", {}, False), ("2026-12-30T21:26Z", {}, False), ("2026-01-01", {}, False),
    ("2026-12-28T21:26:30Z", {}, True), ("2026-12-26T21:26:28+00:00", {}, True),  # Written in full.
    ("2026-12-28T21:26:30", {"message": "Another wait"}, True), ("2026-12-28T21:26:30", {"owner": "Codex2"}, True),
])
def test_a_second_row_without_a_full_time_keeps_the_wait_unless_something_else_tells_it_apart(
    board, second, recorded, differs, proven,
):
    config, status, path = board
    seed_assigned_card(config, status, path)
    with clock("2026-12-27T21:26:29Z"):
        decision = native_blocker(status, path, "Engineering wait", versioned=False)
    if second == "blocker":
        # An open one would hold the card by itself; beside a resolved one, a wrong decision releases it.
        status["blockers"].append({
            **deepcopy(status["blockers"][-1]), "created_at": recorded, "status": "resolved", **differs})
        match = "another blocker row could come from the same original activity record"
    else:
        log_path = activity_log_path(path)
        logged = {"agent": differs["owner"]} if "owner" in differs else {
            key: f"Blocked on Orchestrator: {value}" for key, value in differs.items()}
        common.append_jsonl(
            log_path, {**json.loads(log_path.read_text(encoding="utf-8").splitlines()[-1]), "ts": recorded, **logged})
        match = "original unversioned activity record"
    save(path, status)
    if proven:
        assert_settles_and_dispatches_once(config, path, decision)
        return
    assert_refused_without_change(status, path, decision, match)
    assert_never_dispatches(config, path)


@pytest.mark.parametrize("message", ["  原因", "原因  ", "\nline1\n  line2\n", "a  b\tc"])
def test_wait_is_decided_by_its_exact_text_and_dispatched_once(board, message):
    config, status, path = board
    seed_assigned_card(config, status, path)
    with clock("2026-12-27T21:26:29Z"):
        decision = native_blocker(status, path, message, versioned=False)
    assert_settles_and_dispatches_once(config, path, decision)


OBLIGATIONS = {
    "ordinary": {}, "production": {"production_gate": True}, "security": {"security_gate": True},
    "independent review": {"independent_review_gate": True}, "human approval": {"requires_human_approval": True},
    "person": {"to": "Human/Ops", "human_gate": True},
}


def row_with_the_blockers_fields(blocker, **fields):
    """Another record of the card that repeats every field a blocker's derived identity is made of."""
    row = {key: value for key, value in blocker.items() if key in {"task_id", "owner", "waiting_for", "kind", "created_at", "message"}}
    return {**row, **fields}


@pytest.mark.parametrize("obligation", OBLIGATIONS)
def test_a_decided_blocker_never_settles_a_handoff_that_repeats_its_fields(board, obligation):
    """The derived identity names one proven blocker; a handoff owes its own decision, whatever its fields say."""
    config, status, path = board
    seed_assigned_card(config, status, path)
    with clock("2026-12-27T21:26:29Z"):
        decision = native_blocker(status, path, "Engineering wait", versioned=False)
    task, blocker = status["tasks"][0], status["blockers"][-1]
    status["handoffs"].append(row_with_the_blockers_fields(
        blocker, **{"from": "Codex", "to": "Orchestrator", "status": "pending", **OBLIGATIONS[obligation]}))
    save(path, status)
    protected = {key: deepcopy(task.get(key)) for key in ("owner", "reviewer", "branch", "artifacts", "review_reopen_history")}
    handoffs = deepcopy(status["handoffs"])
    runtime = {"workers": {}, "queue": {"events": {}}}
    with dispatch_boundary(config, mock_churn=False) as (events, _audit, launch):
        dispatch(config, state=runtime)
        orchestrator_note(status, path, "Exact decision", **decision)
        assert blocker["status"] == "resolved"
        assert status["handoffs"] == handoffs
        for _ in range(3):
            dispatch(config, state=runtime)
        status = json.loads(path.read_text())
        assert_refused_without_change(status, path, decision, "resolved")
        orchestrator_note(status, path, "Approved, resume (ordinary note only)")
        dispatch(config, state=runtime)
    latest = json.loads(path.read_text())
    assert (latest["tasks"][0]["status"], latest["tasks"][0]["waiting_for"]) == (
        "blocked", OBLIGATIONS[obligation].get("to", "Orchestrator"))
    assert latest["handoffs"] == handoffs
    assert {key: latest["tasks"][0].get(key) for key in protected} == protected
    assert events == []
    launch.assert_not_called()


@pytest.mark.parametrize("obligation", OBLIGATIONS)
def test_a_second_blocker_that_repeats_the_fields_keeps_both_undecided(board, obligation):
    config, status, path = board
    seed_assigned_card(config, status, path)
    with clock("2026-12-27T21:26:29Z"):
        decision = native_blocker(status, path, "Engineering wait", versioned=False)
    gate = {key: value for key, value in OBLIGATIONS[obligation].items() if key != "to"}
    status["blockers"].append(row_with_the_blockers_fields(status["blockers"][-1], status="open", **gate))
    save(path, status)
    assert_refused_without_change(status, path, decision, "exactly one unversioned blocker")
    assert_never_dispatches(config, path)


@pytest.mark.parametrize("borrower", ["handoff", "blocker", "note", "reopen", "handover"])
def test_a_derived_identity_written_on_another_record_decides_nothing(board, borrower):
    """Whoever wrote it there, one decision would answer for two records, so it answers for none."""
    config, status, path = board
    seed_assigned_card(config, status, path)
    with clock("2026-12-27T21:26:29Z"):
        decision = native_blocker(status, path, "Engineering wait", versioned=False)
    task = status["tasks"][0]
    row = {**decision, "task_id": task["id"], "message": "Something else to decide", "created_at": "2026-12-27T21:00:00Z"}
    if borrower == "handoff":
        status["handoffs"].append({**row, "from": "Codex", "to": "Orchestrator", "status": "pending", "production_gate": True})
    elif borrower == "blocker":
        status["blockers"].append({**row, "owner": "Codex", "waiting_for": "Orchestrator", "status": "open"})
    elif borrower == "note":
        task["note_history"] = [{**row, "agent": "Codex", "ts": row["created_at"]}]
    elif borrower == "reopen":
        task["review_reopen_history"] = [{**row, "by": "Claude", "at": row["created_at"], "count": 1}]
    else:
        task["review_churn_decision_event"] = {**row, "kind": "note", "at": row["created_at"]}
    save(path, status)
    assert_refused_without_change(status, path, decision, "another record of the card carries this identity")
    assert_never_dispatches(config, path)


@pytest.mark.parametrize("handed_back_by", ["assign", "scheduler"])
def test_reviewer_moved_after_the_blocker_and_handed_back_keeps_the_wait(board, handed_back_by):
    """The pair on the card is the original one again, but it did not stay that way."""
    config, status, path = board
    log_path = activity_log_path(path)
    seed_assigned_card(config, status, path)
    with clock("2026-12-27T21:26:29Z"):
        decision = native_blocker(status, path, "Engineering wait before the round trip", versioned=False)

    class SupervisorDied(Exception):
        pass

    def die():
        raise SupervisorDied

    with clock("2026-12-27T21:27:00Z"), pytest.raises(SupervisorDied):
        repair_reviewer(config, path, die)  # Its activity record is never written.
    config["agents"]["claude"]["account_pool"] = "reviewer"
    latest = json.loads(path.read_text())
    with clock("2026-12-27T21:28:00Z"):
        if handed_back_by == "assign":
            with (mock.patch.object(ai_status, "current_actor_validated", return_value="Orchestrator"),
                  mock.patch.object(ai_status, "LOG_FILE", log_path)):
                ai_status.command_assign(latest, ["AUTHORITY-001", "Codex", "Claude"])
            save(path, latest)
        else:
            with mock.patch.object(supervisor, "sync_status_pipeline", return_value=True):
                assert worker_failure_policy.persist_task_reassignment(
                    config, task_id="AUTHORITY-001", new_owner="Codex", new_reviewer="Claude",
                    message="Reassigned review to Claude: Antigravity is unavailable", handoff_to="Claude",
                    handoff_from="Antigravity",
                )
    latest = json.loads(path.read_text())
    assert latest["tasks"][0]["reviewer"] == "Claude"
    assert_refused_without_change(latest, path, decision, "assignment or roles changed|not proven unchanged")
    latest["handoffs"] = []  # The card alone still remembers the last change.
    save(path, latest)
    assert_refused_without_change(latest, path, decision, "assignment or roles changed|not proven unchanged")
    assert_never_dispatches(config, path)


def seed_misrepaired_wait(config, status, path):
    """An Orchestrator wait an earlier release pointed at the owner, leaving its note and its record."""
    config["agents"]["codex"]["account_pool"] = "owner"
    status["agents"] = []
    task = status["tasks"][0]
    task.update(status="in_progress", priority="P1", branch="task/AUTHORITY-001")
    with clock("2026-12-27T21:26:29Z"):
        native_blocker(status, path, "Engineering wait", versioned=False)
    note = "Auto-reconciled task assignment integrity: waiting_for Orchestrator -> Codex."
    task.update(waiting_for="Codex", assignment_note=note)
    save(path, status)
    with clock("2026-12-27T21:27:00Z"):
        supervisor.write_activity_log(config, {
            "type": ai_status.ASSIGNMENT_REPAIR_LOG_TYPE, "task_id": task["id"], "message": note,
            "issues": ["waiting_for_unavailable:unregistered actor Orchestrator"],
        })


def restore_wait(config, path):
    snapshot = json.loads(path.read_text())
    with mock.patch.object(supervisor, "sync_status_pipeline", return_value=True), mock.patch.object(
        supervisor, "task_assignment_integrity_issues", return_value=[],
    ):
        return supervisor.normalize_task_assignment_integrity(
            config, {"workers": {}, "queue": {"events": {}}}, snapshot, snapshot["tasks"][0])


def test_invalid_wait_repair_does_not_hide_a_shared_source(board):
    """The text retarget_blocker adds while repairing a wait is not evidence of another source."""
    config, status, path = board
    seed_assigned_card(config, status, path)
    decision = native_blocker(status, path, "Shared engineering wait", versioned=False)
    status["blockers"].append({**deepcopy(status["blockers"][0]), "waiting_for": "whoever runs the approval desk"})
    with (mock.patch.object(ai_status, "current_actor_validated", return_value="Orchestrator"),
          mock.patch.object(ai_status, "LOG_FILE", activity_log_path(path))):
        ai_status.command_retarget_blocker(status, ["AUTHORITY-001", "Claude", "repair", "--index=1"])
    assert status["blockers"][1]["message"] != status["blockers"][0]["message"]
    save(path, status)
    before = deepcopy(status)
    assert_refused_without_change(status, path, decision, "same original activity record")
    with dispatch_boundary(config) as (events, _audit, launch):
        dispatch(config)
        dispatch(config)
    latest = json.loads(path.read_text())
    assert events == []
    assert latest["blockers"] == before["blockers"]
    assert latest["tasks"][0]["status"] == "blocked"
    launch.assert_not_called()


def test_worker_note_on_recoverable_blocker_hands_over_once_and_dispatches_after_decision(board):
    config, status, path = board
    status["tasks"][0]["depends_on"] = ["UPSTREAM-001"]
    status["tasks"].append({"id": "UPSTREAM-001", "status": "done", "depends_on": []})
    status["blockers"] = [hard_blocker(kind="dependency", message="waiting for dependencies: UPSTREAM-001")]
    ordinary_note(status, path, "Codex provider handoff stale notification")
    worker_note = status["tasks"][0]["note_history"][-1]
    expected_ref = ("AUTHORITY-001", worker_note["event_id"], worker_note["event_version"])
    state = {"workers": {}, "queue": {"events": {}}}
    with dispatch_boundary(config, mock_churn=False) as (events, audit, launch):
        # Tick 1 recovers the routing blocker on the blocked card; the undecided note still blocks dispatch.
        dispatch(config, state=state)
        after_tick1 = json.loads(path.read_text())
        assert after_tick1["tasks"][0]["status"] == "todo"
        assert after_tick1["blockers"][0]["status"] == "resolved"
        assert events == []

        # Ticks 2 & 3 hand the undecided worker note to Orchestrator exactly once.
        dispatch(config, state=state)
        dispatch(config, state=state)
        waiting = json.loads(path.read_text())
        assert waiting["tasks"][0]["status"] == "blocked"
        assert waiting["tasks"][0]["waiting_for"] == "Orchestrator"
        orch_blockers = [b for b in waiting["blockers"] if b.get("waiting_for") == "Orchestrator"]
        orch_handoffs = [h for h in waiting["handoffs"] if h.get("to") == "Orchestrator"]
        assert len(orch_blockers) == 1
        assert orch_blockers[0]["status"] == "open"
        assert (
            orch_blockers[0].get("task_id"),
            orch_blockers[0].get("event_id"),
            orch_blockers[0].get("event_version"),
        ) == expected_ref
        assert len(orch_handoffs) == 1
        assert orch_handoffs[0]["status"] == "pending"
        assert (
            orch_handoffs[0].get("task_id"),
            orch_handoffs[0].get("event_id"),
            orch_handoffs[0].get("event_version"),
        ) == expected_ref
        assert events == []

        # Record a valid Orchestrator decision bound to the reviewed event; Ticks 4 & 5 dispatch once.
        orchestrator_note(
            waiting,
            path,
            "Verified; resume dispatch",
            event_id=expected_ref[1],
            event_version=expected_ref[2],
        )
        decided = json.loads(path.read_text())
        decided["tasks"][0]["status"] = "todo"
        decided["tasks"][0].pop("waiting_for", None)
        for blocker in decided["blockers"]:
            if blocker.get("status") == "open":
                blocker.update(status="resolved", resolved_at="2026-12-20T01:00:00Z")
        for handoff in decided["handoffs"]:
            if handoff.get("status") == "pending":
                handoff.update(status="done", resolved_at="2026-12-20T01:00:00Z")
        decided["_status_write_revision"] = "orchestrator-released"
        save(path, decided)
        dispatch(config, state=state)
        dispatch(config, state=state)
    assert len(events) == 1
    assert events[0]["task_id"] == "AUTHORITY-001"
    launch.assert_not_called()


def test_misrepaired_wait_restores_decides_and_dispatches_once(board):
    """Full sequence: misrepaired waiting_for -> restore_wait -> exact decision -> multi-round dispatch."""
    config, status, path = board
    seed_misrepaired_wait(config, status, path)
    assert restore_wait(config, path)
    restored = json.loads(path.read_text())
    task = restored["tasks"][0]
    protected = {key: deepcopy(task.get(key)) for key in ("owner", "reviewer", "branch")}
    decision = {"legacy_event_id": ai_status._legacy_native_blocker_ref(task["id"], restored["blockers"][0])[1]}
    assert_settles_and_dispatches_once(config, path, decision)
    final_task = json.loads(path.read_text())["tasks"][0]
    assert {key: final_task.get(key) for key in protected} == protected


@pytest.mark.parametrize(
    "tamper",
    [
        "multi_clause_role_repair",
        "role_issue_present",
        "missing_restored_record",
        "wrong_restore_agent",
        "wrong_restore_repaired_ts",
        "wrong_restore_blocker_ts",
        "duplicate_unevented_repair",
        "retargeted_blocker",
    ],
)
def test_misrepaired_wait_negative_cases_stay_blocked_and_never_dispatch(board, tamper):
    """Any ambiguity, role change, missing restore record or retarget keeps the wait blocked."""
    config, status, path = board
    log_path = activity_log_path(path)
    seed_misrepaired_wait(config, status, path)
    if tamper == "retargeted_blocker":
        latest = json.loads(path.read_text())
        latest["blockers"][0]["retargeted_at"] = "2026-12-27T21:26:45Z"
        save(path, latest)
        assert not restore_wait(config, path)
        return
    assert restore_wait(config, path)
    latest = json.loads(path.read_text())
    rows = [json.loads(line) for line in log_path.read_text(encoding="utf-8").split("\n") if line.strip()]
    if tamper == "multi_clause_role_repair":
        for row in rows:
            if row.get("type") == ai_status.ASSIGNMENT_REPAIR_LOG_TYPE:
                row["message"] = (
                    "Auto-reconciled task assignment integrity: reviewer Claude -> Codex, "
                    "waiting_for Orchestrator -> Codex."
                )
    elif tamper == "role_issue_present":
        for row in rows:
            if row.get("type") == ai_status.ASSIGNMENT_REPAIR_LOG_TYPE:
                row["issues"].append("reviewer_unavailable:disabled")
    elif tamper == "missing_restored_record":
        rows = [row for row in rows if row.get("type") != "task_assignment_waiting_for_restored"]
    elif tamper == "wrong_restore_agent":
        for row in rows:
            if row.get("type") == "task_assignment_waiting_for_restored":
                row["agent"] = "Codex"
    elif tamper == "wrong_restore_repaired_ts":
        for row in rows:
            if row.get("type") == "task_assignment_waiting_for_restored":
                row["repaired_event_ts"] = "2026-12-27T21:27:05Z"
    elif tamper == "wrong_restore_blocker_ts":
        for row in rows:
            if row.get("type") == "task_assignment_waiting_for_restored":
                row["blocker_created_at"] = "2026-12-27T21:26:30Z"
    elif tamper == "duplicate_unevented_repair":
        repair = next(row for row in rows if row.get("type") == ai_status.ASSIGNMENT_REPAIR_LOG_TYPE)
        restore_idx = next(i for i, row in enumerate(rows) if row.get("type") == "task_assignment_waiting_for_restored")
        rows.insert(restore_idx, dict(repair))
    log_path.write_text("".join(json.dumps(row, ensure_ascii=False) + "\n" for row in rows), encoding="utf-8")
    decision = {"legacy_event_id": ai_status._legacy_native_blocker_ref("AUTHORITY-001", latest["blockers"][0])[1]}
    assert_refused_without_change(latest, path, decision, "roles changed after")
    assert_never_dispatches(config, path)


def test_named_human_reviewer_stays_blocked_and_never_dispatches(board, monkeypatch):
    config, status, path = board
    seed_assigned_card(config, status, path)
    config["agents"]["human_security"] = {
        "id": "human_security", "display_name": "Human/Security", "provider": "codex", "account_pool": "sec",
    }
    cfg_path = path.with_name("config.json")
    cfg_path.write_text(json.dumps(config), encoding="utf-8")
    monkeypatch.setenv("ORCH_CONFIG_PATH", str(cfg_path))
    monkeypatch.setenv("PANTHEON_CONFIG_PATH", str(cfg_path))
    ai_status.clear_ai_status_caches()
    status["tasks"][0]["reviewer"] = "Human/Security"
    save(path, status)
    with clock("2026-12-27T21:26:29Z"):
        decision = native_blocker(status, path, "Human security wait", versioned=False)
    assert_refused_without_change(status, path, decision, "not a worker actor")
    assert_never_dispatches(config, path)
ROTATORS = ["supervisor", "cli_0", "cli_2"]


def rotate_activity_log(config, path, rotator, *, limit=1):
    """Run one of the two entry points that rotate the shared activity log."""
    log_path = activity_log_path(path)
    with (
        mock.patch.dict(config["paths"], activity_log_rotate_bytes=limit),
        mock.patch.object(common, "ROOT", path.parent),
        mock.patch.object(ai_status, "LOG_FILE", log_path),
        mock.patch.object(ai_status, "LOG_ROTATE_MAX_BYTES", limit),
        mock.patch.object(ai_status, "LOG_ROTATE_KEEP_LINES", 2 if rotator == "cli_2" else 0),
    ):
        if rotator == "supervisor":
            common._rotate_activity_log_if_needed(config, log_path)
        else:
            ai_status.maybe_rotate_activity_log(log_path)


def native_assign(status, path, reviewer, at):
    with (clock(at), mock.patch.object(ai_status, "current_actor_validated", return_value="Orchestrator"),
          mock.patch.object(ai_status, "LOG_FILE", activity_log_path(path))):
        ai_status.command_assign(status, ["AUTHORITY-001", "Codex", reviewer])
    save(path, status)


@pytest.mark.parametrize("author,refusal", [("Claude", "itself a source author"), ("Codex", None), (None, "unreadable")])
def test_wait_on_submitted_work_needs_a_reviewer_independent_of_its_authors(board, author, refusal):
    """Owner and reviewer differ, but the submitted commits can be the reviewer's own."""
    config, status, path = board
    seed_assigned_card(config, status, path)
    status["tasks"][0]["review_submission"] = {
        "submitted_by": "Codex", "source_authors": [author or "Codex"], "source_base": "b" * 40, "source_head": "a" * 40,
        "remote_sha": "a" * 40, "branch": "task/AUTHORITY-001", "pr_number": 1}
    with clock("2026-12-27T21:26:29Z"):
        decision = native_blocker(status, path, "Engineering wait", versioned=False)
    read = ((author,), None) if author else ((), "the range is unreadable")
    with mock.patch.object(dispatch_policy, "immutable_review_source_authors", return_value=read):
        if refusal is None:
            assert_settles_and_dispatches_once(config, path, decision)
        else:
            assert_refused_without_change(status, path, decision, refusal)
            assert_never_dispatches(config, path)


@pytest.mark.parametrize("rotator", ROTATORS)
def test_wait_logged_after_the_last_rotation_is_decided_once(board, rotator):
    """Whatever left the log before the wait was written cannot concern it."""
    config, status, path = board
    seed_assigned_card(config, status, path)
    rotate_activity_log(config, path, rotator)
    date_archives(path.parent)
    with clock("2026-12-27T21:26:29Z"):
        decision = native_blocker(status, path, "Engineering wait", versioned=False)
    assert_settles_and_dispatches_once(config, path, decision)


@pytest.mark.parametrize("rotator", ROTATORS)
def test_wait_with_records_archived_since_stays_undecided(board, rotator):
    """The rows that a rotation leaves cannot say what it took away."""
    config, status, path = board
    seed_assigned_card(config, status, path)
    with clock("2026-12-27T21:26:29Z"):
        decision = native_blocker(status, path, "Engineering wait", versioned=False)
    source = activity_log_path(path).read_bytes()
    rotate_activity_log(config, path, rotator)
    activity_log_path(path).write_bytes(source)  # Even if the whole source is still there.
    assert_refused_without_change(status, path, decision, "archived since it was filed")
    assert_never_dispatches(config, path)


@pytest.mark.parametrize("repaired_at, logged_first, proven", [
    ("2026-12-27T21:26:28Z", True, True), ("2026-12-27T21:26:28Z", False, False), ("2026-12-27T21:26:29Z", True, False),
])
def test_scheduler_repair_before_the_blocker_counts_only_if_every_record_says_so(board, repaired_at, logged_first, proven):
    """The board write orders a repair by the second; a record logged after the wait leaves its order open."""
    config, status, path = board
    seed_assigned_card(config, status, path)
    decisions = []

    def file_wait():
        latest = json.loads(path.read_text())
        with clock("2026-12-27T21:26:29Z"):
            decisions.append(native_blocker(latest, path, "Engineering wait after the repair", versioned=False))

    with clock(repaired_at):
        repair_reviewer(config, path, None if logged_first else file_wait)
    if logged_first:
        file_wait()
    if proven:
        assert_settles_and_dispatches_once(config, path, decisions[0])
    else:
        assert_refused_without_change(
            json.loads(path.read_text()), path, decisions[0], "not proven unchanged|assignment or roles changed")
        assert_never_dispatches(config, path)


@pytest.mark.parametrize("round_trip", [True, False])
@pytest.mark.parametrize("last_assign", [None, "Claude", "Antigravity"])
def test_a_repair_that_was_saved_but_never_logged_still_says_who_reviews(board, round_trip, last_assign):
    """Its handoff proves the reviewer at the wait; an `assign` after the wait has to name the same one."""
    config, status, path = board
    add_third_agent(config)
    status.update(agents=[], tasks=[])
    native_assign(status, path, "Claude", "2026-12-27T20:00:00Z")
    status["tasks"][0].update(status="in_progress", priority="P1", branch="task/AUTHORITY-001")
    save(path, status)
    if round_trip:
        native_assign(status, path, "Antigravity", "2026-12-27T21:00:00Z")
        native_assign(status, path, "Claude", "2026-12-27T21:10:00Z")

    class Died(Exception):
        pass

    def die():
        raise Died

    with clock("2026-12-27T21:20:00Z"), pytest.raises(Died):
        repair_reviewer(config, path, die)
    config["agents"]["claude"]["account_pool"] = "reviewer"
    status = json.loads(path.read_text())
    with clock("2026-12-27T21:26:29Z"):
        decision = native_blocker(status, path, "Engineering wait", versioned=False)
    if last_assign is not None:
        native_assign(status, path, last_assign, "2026-12-27T21:30:00Z")
    if last_assign != "Claude":  # The handoff gives the reviewer whom the later assign only names again.
        assert_settles_and_dispatches_once(config, path, decision)
        return
    assert_refused_without_change(status, path, decision, "gives a role to somebody else")
    assert_never_dispatches(config, path)


@pytest.mark.parametrize("settled_at, noted, proven", [
    ("2026-12-27T21:19:00Z", True, True), ("2026-12-27T21:19:00Z", False, False),
    ("2026-12-27T21:21:00Z", True, False), ("2026-12-27T21:26:29Z", True, False), (None, True, False),
])
def test_a_superseded_handoff_says_who_got_the_role_and_when(board, settled_at, noted, proven):
    """The board can say that the role went to somebody else when no record of that is left in the log.

    That it came back needs a record too: the words of a handoff alone, without the card's note, are none.
    """
    config, status, path = board
    add_third_agent(config)
    seed_assigned_card(config, status, path)
    status["handoffs"] = [
        {"task_id": "AUTHORITY-001", "from": "Antigravity", "to": "Claude", "status": "done", "created_at": "2026-12-27T21:20:00Z",
         "message": "Reassigned review to Claude: Antigravity is unavailable", "resolved_at": "2026-12-27T21:20:00Z"},
        {"task_id": "AUTHORITY-001", "from": "Codex", "to": "Claude", "status": "done", "created_at": "2026-12-27T21:00:00Z",
         "message": "PR is open", "resolved_at": settled_at, "superseded_by_assignment": {
             "role": "reviewer", "replaced_by": "Antigravity", "by": "Orchestrator", "source": "former_review_submission"}},
    ]
    if noted:
        status["tasks"][0]["assignment_note"] = status["handoffs"][0]["message"]
    with clock("2026-12-27T21:26:29Z"):
        decision = native_blocker(status, path, "Engineering wait", versioned=False)
    if proven:
        assert_settles_and_dispatches_once(config, path, decision)
    else:
        assert_refused_without_change(status, path, decision, "assignment or roles changed|roles no longer match|no activity record says when")
        assert_never_dispatches(config, path)


FORMER = "Antigravity"  # Loses the role under test while it still holds a run or a lease.


class KeptHandoff:
    """A card whose `owner` or `reviewer` was replaced while the former one still held it, by the writers themselves.

    The scheduler sent the handoff, the real `assign` replaced it, and every
    save normalizes the handoffs as the canonical one does.
    """

    def __init__(self, board, role):
        self.config, _status, self.path = board
        self.role = role
        add_third_agent(self.config)
        self.config["agents"]["codex2"] = {
            "id": "codex2", "display_name": "Codex2", "provider": "codex", "account_pool": "fourth"}
        self.status = {"agents": [], "tasks": [], "blockers": [], "handoffs": [], "_status_write_revision": "initial"}
        self.assign("Codex2", at="20:00:00")
        self.task.update(status="in_progress", priority="P1", branch="task/AUTHORITY-001")
        save(self.path, self.status)
        self.transfer("Codex2", FORMER, at="20:10:00")

    @property
    def task(self):
        return self.status["tasks"][0]

    @property
    def handoff(self):
        return next(row for row in self.status["handoffs"] if row["to"] == FORMER)

    def pair(self, name):
        return (name, "Claude") if self.role == "owner" else ("Codex", name)

    def save(self):
        ai_status.normalize_handoffs(self.status)
        save(self.path, self.status)

    def assign(self, name=None, *, at):
        """Give the role to `name`; by default to who holds it when the wait is filed."""
        pair = ("Codex", "Claude") if name is None else self.pair(name)
        with (clock(f"2026-12-27T{at}Z"), mock.patch.object(ai_status, "current_actor_validated", return_value="Orchestrator"),
              mock.patch.object(ai_status, "LOG_FILE", activity_log_path(self.path))):
            ai_status.command_assign(self.status, ["AUTHORITY-001", *pair])
            self.save()

    def transfer(self, old, new, *, at, logged=True, event=None):
        """The scheduler's own reassignment, and the record its caller logs after it."""
        title = "ownership" if self.role == "owner" else "review"
        message = f"Auto-reassigned {title} from {old} to {new} after repeated {old} quota terminal: 402"
        owner, reviewer = self.pair(new)
        with clock(f"2026-12-27T{at}Z"), mock.patch.object(supervisor, "sync_status_pipeline", return_value=True):
            assert worker_failure_policy.persist_task_reassignment(
                self.config, task_id="AUTHORITY-001", new_owner=owner, new_reviewer=reviewer, message=message,
                handoff_to=new, handoff_from=old, event_reference=event)
            if logged:
                supervisor.write_activity_log(self.config, {
                    "type": f"task_{self.role}_reassigned", "task_id": "AUTHORITY-001", "message": message,
                    f"from_{self.role}": old, f"to_{self.role}": new})
        self.status = json.loads(self.path.read_text())

    def hold(self, kind="running"):
        worker = {"task_id": "AUTHORITY-001", "logical_agent_id": FORMER.lower(), "provider": FORMER.lower(), "status": kind}
        self.task.pop("helper_execution_lease", None)
        if kind in {"lease", "lease without a UTC end"}:
            self.task["helper_execution_lease"] = {
                "claimed_by": FORMER, "original_owner": "Codex2", "generation": 1,
                "lease_expires_at": "2099-01-01T00:00:00Z" if kind == "lease" else "9999-12-31T23:59:59-12:00"}
        ai_status.ORCHESTRATOR_STATE_FILE.write_text(
            "{unreadable" if kind == "unreadable"
            else json.dumps({"workers": {} if kind is None or kind.startswith("lease") else {"r": {**worker, "pid": os.getpid()}}}))
        save(self.path, self.status)

    def replace(self, name=None, *, at="20:20:00"):
        self.hold()
        self.assign(name, at=at)
        assert (self.handoff["status"], "resolved_at" in self.handoff) == ("superseded", False)
        (record,) = json.loads(activity_log_path(self.path).read_text().splitlines()[-1])["protected_handoffs"]
        assert (record["to"], record["role"]) == (FORMER, self.role)

    def approve_and_reopen(self, *, at):
        """An approval closes every other handoff of the card, a kept one too."""
        with (clock(f"2026-12-27T{at}Z"), mock.patch.object(ai_status, "LOG_FILE", activity_log_path(self.path))):
            self.task["status"] = "review_approved"
            self.save()
            assert (self.handoff["status"], self.handoff["resolved_at"]) == ("done", f"2026-12-27T{at}Z")
            with mock.patch.object(ai_status, "current_actor_validated", return_value="Claude"):
                ai_status.command_reopen(self.status, ["AUTHORITY-001", "Superseded base"])
            self.save()
        reopened = self.task["review_reopen_history"][-1]
        with (clock(f"2026-12-27T{at}Z"), mock.patch.object(ai_status, "current_actor_validated", return_value="Orchestrator"),
              mock.patch.object(ai_status, "LOG_FILE", activity_log_path(self.path))):
            ai_status.command_note(self.status, ["AUTHORITY-001", "Fix it", f"--event-id={reopened['event_id']}",
                                                 f"--event-version={reopened['event_version']}"])
            self.save()

    def file_wait(self):
        with clock("2026-12-27T21:26:29Z"):
            return native_blocker(self.status, self.path, "Engineering wait", versioned=False)

    def refused(self, decision, match):
        save(self.path, self.status)
        assert_refused_without_change(self.status, self.path, decision, match)
        assert_never_dispatches(self.config, self.path)


@pytest.mark.parametrize("role", ["owner", "reviewer"])
@pytest.mark.parametrize("case, closed_at", [
    ("kept", None), ("kept again", None), ("next one replaced while it was kept", None),
    ("next one replaced by the scheduler", None),
    ("closed by the next assign", "21:00:00"), ("closed by an approval", "21:00:00"),
    ("next one replaced, closed by an approval", "21:00:00"),
    ("kept again after the wait", None), ("closed by an assign after the wait", "21:30:00"),
])
def test_a_handoff_kept_for_a_former_holder_is_dated_by_the_assign_that_kept_it(board, role, case, closed_at):
    """Every state the writers leave it in. Its `resolved_at` is missing, or says when the hold ended."""
    card = KeptHandoff(board, role)
    if "next one replaced" in case:
        card.replace("Codex2")
        if case.endswith("scheduler"):
            card.transfer("Codex2", "Codex" if role == "owner" else "Claude", at="20:30:00")
        else:
            card.assign(at="20:30:00")
        assert card.handoff["superseded_by_assignment"]["replaced_by"] == "Codex2"
    else:
        card.replace()
    if case == "kept again":
        card.assign(at="20:30:00")
    if "after the wait" not in case:
        card.hold(None)
    if case == "closed by the next assign":
        card.assign(at="21:00:00")
    elif case.endswith("by an approval"):
        card.approve_and_reopen(at="21:00:00")
    decision = card.file_wait()
    if case == "kept again after the wait":
        card.assign(at="21:30:00")
        card.hold(None)
    elif case == "closed by an assign after the wait":
        card.hold(None)
        card.assign(at="21:30:00")
    assert (card.handoff["status"], card.handoff.get("resolved_at")) == (
        ("done", f"2026-12-27T{closed_at}Z") if closed_at else ("superseded", None))
    assert_settles_and_dispatches_once(card.config, card.path, decision)


@pytest.mark.parametrize("role", ["owner", "reviewer"])
@pytest.mark.parametrize("kind", ["running", "waiting_approval", "suspended_approval", "lease", "lease without a UTC end", "unreadable"])
def test_a_replaced_handoff_that_is_still_held_keeps_the_wait_until_the_hold_ends(board, role, kind):
    card = KeptHandoff(board, role)
    card.replace()
    decision = card.file_wait()
    card.hold(kind)
    assert_refused_without_change(card.status, card.path, decision, "still held by a live run, lease, approval")
    card.hold(None)
    assert_settles_and_dispatches_once(card.config, card.path, decision)


def test_a_replaced_handoff_that_a_merge_recovery_is_judged_by_keeps_the_wait(board):
    """The recovery holds the route by the reviewer it was sent to, who is no longer the card's."""
    card = KeptHandoff(board, "reviewer")
    source, group = "a" * 40, "c" * 40
    card.task.update(pr_number=7, review_submission={
        "submitted_by": "Codex", "source_authors": ["Codex"], "source_base": "d" * 40, "source_head": source,
        "remote_sha": source, "branch": "task/AUTHORITY-001", "pr_number": 7},
                     merge_route={"head": source, "pr_number": 7, "at": "2026-12-27T20:11:00Z"})
    card.handoff.update(status="done", resolved_at="2026-12-27T20:12:00Z")
    card.status["handoffs"].append({
        "task_id": "AUTHORITY-001", "from": "Codex", "to": FORMER, "message": "The merge group failed", "status": "pending",
        "reason": ai_status.MERGE_GROUP_FAILURE_HANDOFF_REASON, "created_at": "2026-12-27T20:12:00Z", "pr_number": 7,
        "head_sha": group, "source_head": source, "run_id": 1, "queue_ref": f"gh-readonly-queue/dev/pr-7-{'b' * 40}"})
    card.assign(at="20:20:00")
    assert (card.status["handoffs"][-1]["status"], card.status["handoffs"][-1]["superseded_by_assignment"]["source"]) == (
        "superseded", "merge_group_failure")
    decision = card.file_wait()
    with mock.patch.object(dispatch_policy, "immutable_review_source_authors", return_value=(("Codex",), None)):
        card.refused(decision, "still held by .* merge recovery")
        routed_at, card.task["merge_route"]["at"] = card.task["merge_route"]["at"], "0001-01-01T00:00:00+14:00"
        save(card.path, card.status)
        assert_refused_without_change(card.status, card.path, decision, "still held by .* merge recovery")
        card.task["merge_route"]["at"] = routed_at
        del card.task["merge_route"]  # As the release of the route leaves it.
        save(card.path, card.status)
        assert_settles_and_dispatches_once(card.config, card.path, decision)


@pytest.mark.parametrize("case, refusal", [
    ("replaced after the wait", "roles changed after"),
    ("replaced in the second of the wait", "not proven to precede"),
    ("record rotated away", "no activity record says when"),
    ("record of another card", "no activity record says when"),
    ("record of another handoff", "no activity record says when"),
    ("record without its handoffs", "no activity record says when"),
    ("record names another role", "contradict"),
    ("record lists it twice", "contradict"),
    ("record by somebody else", "contradict"),
    ("record names another successor", "contradict|no longer match"),
    ("record without a time", "roles changed after"),
    ("two handoffs match the record", "contradict"),
    ("marker names another successor", "contradict"),
    ("marker names another author", "contradict"),
    ("open again with its marker", "contradict"),
    ("closed without a time", "contradict"),
    ("given back and taken again", "again after an assignment replaced"),
    ("given back by the scheduler and taken again", "again after an assignment replaced"),
])
def test_a_kept_handoff_without_one_consistent_record_from_before_the_wait_keeps_it(board, case, refusal):
    card = KeptHandoff(board, "reviewer")
    if case == "replaced after the wait":
        decision = card.file_wait()
        card.replace(at="21:30:00")
        card.hold(None)
        card.refused(decision, refusal)
        return
    card.replace(at="21:26:29" if case == "replaced in the second of the wait" else "20:20:00")
    if case.startswith("given back"):
        card.task["status"] = "todo"  # A card in progress has the handoff closed once the role is back.
        save(card.path, card.status)
        if case.startswith("given back by the scheduler"):
            card.transfer("Claude", FORMER, at="20:30:00")
        else:
            card.assign(FORMER, at="20:30:00")
        card.assign(at="20:40:00")
        assert card.handoff["status"] == "superseded"
        card.task["status"] = "in_progress"
    card.hold(None)
    if case == "record rotated away":
        rotate_away(activity_log_path(card.path))
    decision = card.file_wait()

    def change(rows):
        idx = max(idx for idx, row in enumerate(rows) if row.get("protected_handoffs"))
        row = rows[idx]
        (kept,) = row["protected_handoffs"]
        row.update({
            "record of another card": {"task_id": "OTHER-1"},
            "record of another handoff": {"protected_handoffs": [{**kept, "created_at": "2026-12-27T20:09:00Z"}]},
            "record without its handoffs": {"protected_handoffs": []},
            "record names another role": {"protected_handoffs": [{**kept, "role": "owner"}]},
            "record lists it twice": {"protected_handoffs": [kept, kept]},
            "record by somebody else": {"agent": "Claude"},
            "record names another successor": {"message": "Assigned AUTHORITY-001 to Codex with reviewer Codex2"},
            "record without a time": {"ts": None},
        }[case])
        return rows

    handoff = card.handoff
    if case == "two handoffs match the record":
        card.status["handoffs"].append({**handoff, "message": "Another one", "status": "done"})
    elif case.startswith("marker names"):
        handoff["superseded_by_assignment"]["replaced_by" if case.endswith("successor") else "by"] = "Codex2"
    elif case == "open again with its marker":
        handoff["status"] = "pending"
    elif case == "closed without a time":
        handoff["status"] = "done"
    elif case.startswith("record") and case != "record rotated away":
        rewrite_log(card.path, change)
    card.refused(decision, refusal)


@pytest.mark.parametrize("reused", [False, True])
def test_a_closed_handoff_that_the_scheduler_can_reuse_is_not_dated_by_its_first_assign(board, reused):
    """It reopens the closed handoff of an event in place, marker and all, and its log record can be missing."""
    card = KeptHandoff(board, "reviewer")
    event = {"event_schema_version": 1, "event_id": "reopen-1", "event_version": 1}
    card.status["handoffs"][:] = []
    card.save()
    card.transfer("Codex2", FORMER, at="20:15:00", event=event)
    card.replace()
    card.hold(None)
    card.assign(at="20:30:00")
    assert (len(card.status["handoffs"]), card.handoff["status"]) == (1, "done")
    decision = card.file_wait()
    if not reused:
        orchestrator_note(card.status, card.path, "Exact decision", **decision)
        assert card.status["blockers"][-1]["status"] == "resolved"
        assert card.task["status"] == "blocked"  # Nobody has decided the event of that handoff.
        return
    card.transfer("Claude", FORMER, at="21:30:00", logged=False, event=event)
    assert (len(card.status["handoffs"]), card.handoff["created_at"]) == (1, "2026-12-27T20:15:00Z")
    card.hold()
    card.assign(at="21:40:00")
    card.hold(None)
    card.refused(decision, "contradict|reused after|not proven unchanged")


def test_a_reused_handoff_does_not_date_the_reassignment_it_was_sent_for_again(board):
    """The scheduler reopens the handoff of an event and leaves its first `created_at`; the log record can be missing."""
    config, status, path = board
    add_third_agent(config)
    seed_assigned_card(config, status, path)
    event = {"event_schema_version": 1, "event_id": "reopen-1", "event_version": 1}

    def reassign(reviewer, previous, at):
        with clock(at), mock.patch.object(supervisor, "sync_status_pipeline", return_value=True):
            assert worker_failure_policy.persist_task_reassignment(
                config, task_id="AUTHORITY-001", new_owner="Codex", new_reviewer=reviewer, handoff_to=reviewer,
                handoff_from=previous, message=f"Reassigned review to {reviewer}: {previous} is unavailable",
                event_reference=event)

    reassign("Antigravity", "Claude", "2026-12-27T21:00:00Z")
    reassign("Claude", "Antigravity", "2026-12-27T21:10:00Z")
    status = json.loads(path.read_text())
    with clock("2026-12-27T21:26:29Z"):
        decision = native_blocker(status, path, "Engineering wait", versioned=False)
    reassign("Antigravity", "Claude", "2026-12-27T21:30:00Z")
    status = json.loads(path.read_text())
    assert [row["created_at"] for row in status["handoffs"]] == ["2026-12-27T21:00:00Z", "2026-12-27T21:10:00Z"]
    assert_refused_without_change(status, path, decision, "not proven unchanged")
    assert_never_dispatches(config, path)


def move_both_roles(config, path, at, in_window=None):
    """Replace a disabled owner and a disabled reviewer in one pass of the real assignment repair."""
    config["agents"]["codex2"] = {"id": "codex2", "display_name": "Codex2", "provider": "codex", "account_pool": "fourth"}
    add_third_agent(config)
    for name in ("codex", "claude"):
        config["agents"][name]["enabled"] = False
    config["worker_reassignment"] = {
        "enabled": True, "owner_fallbacks": {"Codex": ["Codex2"]}, "reviewer_fallbacks": {"Claude": ["Antigravity"]}}
    real_write = supervisor.write_activity_log

    def write(write_config, entry):
        if entry.get("type") == ai_status.ASSIGNMENT_REPAIR_LOG_TYPE and in_window:
            in_window(entry)
        real_write(write_config, entry)

    snapshot = json.loads(path.read_text())
    with (
        clock(at),
        mock.patch.object(supervisor, "sync_status_pipeline", return_value=True),
        mock.patch.object(supervisor, "agent_auto_dispatch_block_reason", return_value=None),
        mock.patch.object(supervisor, "provider_runtime_config_block_reason", return_value=None),
        mock.patch.object(supervisor, "write_activity_log", side_effect=write),
    ):
        assert supervisor.normalize_task_assignment_integrity(
            config, {"workers": {}, "queue": {"events": {}}}, snapshot, snapshot["tasks"][0])
    latest = json.loads(path.read_text())
    assert (latest["tasks"][0]["owner"], latest["tasks"][0]["reviewer"]) == ("Codex2", "Antigravity")
    assert [(row["from"], row["to"]) for row in latest["handoffs"]] == [("Codex", "Codex2")]
    return latest


def rewrite_log(path, change):
    log_path = activity_log_path(path)
    rows = change([json.loads(line) for line in log_path.read_text(encoding="utf-8").splitlines()])
    log_path.write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")


@pytest.mark.parametrize("case, refusal", [
    ("logged", None),
    ("never logged", None),  # The handoff and the card's note were saved in the write that moved both roles.
    ("never logged, note replaced", "no longer match|not proven"),
    ("logged without its issues", "does not prove which roles"),
    ("logged by a worker", "does not prove which roles"),
    ("logged after the wait", "roles changed after"),
    ("reviewer assigned since", None),
    ("reviewer assigned away before the wait, unrecorded", "no longer match"),
])
def test_one_repair_that_moved_both_roles_before_the_blocker_proves_both(board, case, refusal):
    """It sends one handoff, to the new owner; its message and issues are all that name the new reviewer."""
    config, status, path = board
    seed_assigned_card(config, status, path)
    decisions = []

    class Died(Exception):
        pass

    def file_wait():
        latest = json.loads(path.read_text())
        with clock("2026-12-27T21:26:29Z"):
            decisions.append(native_blocker(latest, path, "Engineering wait", versioned=False, actor="Codex2"))

    def in_window(entry):
        if case.startswith("never logged"):
            raise Died
        if case == "logged after the wait":
            file_wait()

    try:
        move_both_roles(config, path, "2026-12-27T21:20:00Z", in_window)
    except Died:
        pass
    status = json.loads(path.read_text())
    if case == "never logged, note replaced":
        status["tasks"][0]["assignment_note"] = "Something else"
    elif case == "reviewer assigned since":
        config["agents"]["claude"]["enabled"] = True
        with (clock("2026-12-27T21:22:00Z"), mock.patch.object(ai_status, "current_actor_validated", return_value="Orchestrator"),
              mock.patch.object(ai_status, "LOG_FILE", activity_log_path(path))):
            ai_status.command_assign(status, ["AUTHORITY-001", "Codex2", "Claude"])
    elif case.startswith("reviewer assigned away"):
        config["agents"]["claude"]["enabled"] = True
        status["tasks"][0]["reviewer"] = "Claude"
    save(path, status)
    if case == "logged without its issues":
        rewrite_log(path, lambda rows: [{key: value for key, value in row.items() if key != "issues"} for row in rows])
    elif case == "logged by a worker":
        rewrite_log(path, lambda rows: [
            {**row, "agent": "Codex"} if row["type"] == ai_status.ASSIGNMENT_REPAIR_LOG_TYPE else row for row in rows])
    if not decisions:
        file_wait()
    if refusal is None:
        assert_settles_and_dispatches_once(config, path, decisions[0], "codex2")
    else:
        assert_refused_without_change(json.loads(path.read_text()), path, decisions[0], refusal)
        assert_never_dispatches(config, path, "codex2")


@pytest.mark.parametrize("case, refusal", [
    ("logged", None), ("never logged", "not proven unchanged"), ("logged by a worker", "not proven unchanged"),
    ("logged without the earlier owner", "not proven unchanged"), ("logged after the wait", "roles changed after"),
])
def test_a_card_resumed_after_its_dependency_can_have_its_next_wait_decided(board, case, refusal):
    """The scheduler resumes it with the roles it had: a note on the card and a record in the log, but no handoff."""
    config, status, path = board
    seed_assigned_card(config, status, path)
    task = status["tasks"][0]
    task.update(status="blocked", waiting_for="Claude", depends_on=["UPSTREAM-001"], next="waiting for dependencies: UPSTREAM-001")
    status["tasks"].append({"id": "UPSTREAM-001", "status": "done", "depends_on": []})
    status["blockers"] = [hard_blocker(kind="dependency", message=task["next"], created_at="2026-12-27T20:30:00Z")]
    save(path, status)
    snapshot = json.loads(path.read_text())
    with (clock("2026-12-27T21:00:00Z"), mock.patch.object(supervisor, "sync_status_pipeline", return_value=True),
          mock.patch.object(supervisor, "agent_auto_dispatch_block_reason", return_value=None)):
        assert supervisor.normalize_mainline_task_assignment(
            config, snapshot["tasks"][0], {row["id"]: row for row in snapshot["tasks"]}, status_snapshot=snapshot)
    status = json.loads(path.read_text())
    task = status["tasks"][0]
    assert (task["status"], task["owner"], task["reviewer"], status["handoffs"]) == ("todo", "Codex", "Claude", [])
    assert task["assignment_note"].startswith("Reopened stale blocked task AUTHORITY-001")
    resumed = []

    def change(rows):
        resumed.append(rows[-1])
        assert rows[-1]["type"] == "task_reassigned"
        if case == "logged by a worker":
            return [*rows[:-1], {**rows[-1], "agent": "Codex"}]
        if case == "logged without the earlier owner":
            return [*rows[:-1], {key: value for key, value in rows[-1].items() if key != "from_owner"}]
        return rows if case == "logged" else rows[:-1]

    rewrite_log(path, change)
    with clock("2026-12-27T21:26:29Z"):
        decision = native_blocker(status, path, "Engineering wait", versioned=False)
    if case == "logged after the wait":
        rewrite_log(path, lambda rows: [*rows, *resumed])
    if refusal is None:
        assert_settles_and_dispatches_once(config, path, decision)
    else:
        assert_refused_without_change(status, path, decision, refusal)
        assert_never_dispatches(config, path)


@pytest.mark.parametrize("earlier_assign", [True, False])
@pytest.mark.parametrize("assigned_at", ["2026-12-27T21:26:29Z", "2026-12-27T21:30:00Z"])
def test_assigning_the_same_pair_again_needs_an_earlier_record_of_it(board, earlier_assign, assigned_at):
    """An `assign` does not say whom it replaced. With a record of the pair from before the wait, nothing moved."""
    config, status, path = board
    seed_assigned_card(config, status, path)
    if not earlier_assign:
        rotate_away(activity_log_path(path))
    with clock("2026-12-27T21:26:29Z"):
        decision = native_blocker(status, path, "Engineering wait", versioned=False)
    native_assign(status, path, "Claude", assigned_at)
    if earlier_assign:
        assert_settles_and_dispatches_once(config, path, decision)
    else:
        assert_refused_without_change(status, path, decision, "no earlier record does")
        assert_never_dispatches(config, path)


QUOTED_TRANSFERS = [
    "Auto-reassigned review from Codex to Claude after repeated quota failures; see the review",
    "Auto-reconciled task assignment integrity: reviewer Codex -> Claude.",
]


@pytest.mark.parametrize("quoted", QUOTED_TRANSFERS)
@pytest.mark.parametrize("sent_by", [
    "handoff", "re_review", "handoff before stamps", "re_review before stamps", "handoff before stamps, not logged",
    "the scheduler",
])
def test_an_ordinary_handoff_that_quotes_a_reassignment_moves_no_role(board, sent_by, quoted):
    """What sent it decides, not its words, even in the second of the wait."""
    config, status, path = board
    seed_assigned_card(config, status, path)
    task = status["tasks"][0]
    at = "2026-12-27T21:26:29Z"
    if sent_by == "the scheduler":
        with clock(at), mock.patch.object(supervisor, "sync_status_pipeline", return_value=True):
            assert worker_failure_policy.persist_task_reassignment(
                config, task_id=task["id"], new_owner="Codex", new_reviewer="Claude", message=quoted,
                handoff_to="Claude", handoff_from="Codex")
        status = json.loads(path.read_text())
    else:
        task["review_submission"] = {"remote_sha": "a" * 40, "pr_number": 7, "branch": task["branch"], "base_branch": "dev",
                                     "submitted_by": "Codex"}
        command, args = ((ai_status.command_handoff, ["Claude", quoted]) if sent_by.startswith("handoff")
                         else (ai_status.command_re_review, [quoted]))
        with (clock(at), mock.patch.object(ai_status, "current_actor_validated", return_value="Codex"),
              mock.patch.object(ai_status, "LOG_FILE", activity_log_path(path))):
            command(status, [task["id"], *args])
        task.pop("review_submission")  # Its authors are not what this case is about.
        if "before stamps" in sent_by:
            for field in ("handoff_kind", "submission_sha", "pr_number"):
                status["handoffs"][-1].pop(field)
        if sent_by.endswith("not logged"):
            rewrite_log(path, lambda rows: rows[:-1])
    assert (status["handoffs"][-1]["message"], status["handoffs"][-1]["created_at"]) == (quoted, at)
    with clock(at):
        decision = native_blocker(status, path, "Engineering wait", versioned=False)
    if sent_by in {"the scheduler", "handoff before stamps, not logged"}:
        assert_refused_without_change(status, path, decision, "not proven unchanged")
        assert_never_dispatches(config, path)
        return
    # Neither is it the record that the card's own note of a reassignment needs.
    noted = deepcopy(status)
    noted["tasks"][0]["assignment_note"] = quoted
    noted["handoffs"][-1]["created_at"] = "2026-12-27T21:00:00Z"
    if "before stamps" not in sent_by:
        save(path, noted)
        assert_refused_without_change(noted, path, decision, "not proven unchanged")
        save(path, status)
    orchestrator_note(status, path, "Exact decision", **decision)
    assert (status["tasks"][0]["status"], status["blockers"][-1]["status"]) == ("in_progress", "resolved")


def test_a_review_finding_that_quotes_a_reassignment_moves_no_role(board):
    config, status, path = board
    seed_assigned_card(config, status, path)
    quoted = "Auto-reassigned ownership from Claude to Codex after a quota failure is not in the audit"
    with (clock("2026-12-27T21:26:28Z"), mock.patch.object(ai_status, "current_actor_validated", return_value="Claude"),
          mock.patch.object(ai_status, "LOG_FILE", activity_log_path(path))):
        status["tasks"][0]["status"] = "review"
        ai_status.command_reopen(status, ["AUTHORITY-001", quoted])
    with clock("2026-12-27T21:26:29Z"):
        decision = native_blocker(status, path, "Engineering wait", versioned=False)
    reused = deepcopy(status)
    moved = "Auto-reassigned ownership from Claude to Codex after repeated quota failures"
    reused["handoffs"][-1].update(message=moved, status="pending")
    save(path, reused)
    assert_refused_without_change(reused, path, decision, "not proven unchanged")
    save(path, status)
    orchestrator_note(status, path, "Exact decision", **decision)
    assert status["blockers"][-1]["status"] == "resolved"


def git(cwd, *args):
    return subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True, check=True).stdout.strip()


@pytest.fixture
def candidate(board, monkeypatch):
    """The card's candidate in an isolated repository: origin, the registered checkout and one submitted commit."""
    config, status, path = board
    root = path.parent / "repository"
    root.mkdir()
    origin, checkout = root / "origin.git", root / "checkout"
    git(root, "init", "-q", "--bare", "-b", "dev", str(origin))
    git(root, "clone", "-q", "--no-local", str(origin), str(checkout))
    for key, value in (("user.name", "Test Runner"), ("user.email", "test@example.invalid")):
        git(checkout, "config", key, value)
    git(checkout, "checkout", "-q", "-B", "dev")
    skills = checkout / ".orchestrator" / "skills"
    skills.mkdir(parents=True)
    for name in ("worker-anchor-commit.md", "task-closeout-finalization.md"):
        (skills / name).write_text(f"# {name}\n")
    git(checkout, "add", ".")
    git(checkout, "commit", "-q", "-m", "base")
    git(checkout, "push", "-q", "origin", "dev")
    base = git(checkout, "rev-parse", "HEAD")
    git(checkout, "checkout", "-q", "-b", "task/AUTHORITY-001")
    (checkout / "preserved.py").write_text("CANDIDATE = True\n")
    git(checkout, "add", "preserved.py")
    git(checkout, "commit", "-q", "-m",
        "AUTHORITY-001: add the candidate\n\nLLM-Agent: Codex\nTask-ID: AUTHORITY-001\nReviewer: Claude")
    git(checkout, "push", "-q", "origin", "task/AUTHORITY-001")
    head = git(checkout, "rev-parse", "HEAD")
    git(checkout, "checkout", "-q", "dev")

    config["agents"]["codex"]["adapter"] = "codex"
    config["account_pools"] = {"owner": {"state": "healthy", "max_concurrent": 1}}
    config["paths"]["state_file"] = str(path.parent / "state.json")
    config["branch_workflow"] = {"task_branch_prefix": "task/", "dev_branch": "dev"}
    config["coordination"] = {"repositories": {
        "pantheon": {"repo": None, "local_path": str(checkout), "default_branch": "dev"}}}
    config["worker_worktrees"] = {"root": str(root / "worktrees")}
    config_path = path.with_name("config.json")
    config_path.write_text(json.dumps(config), encoding="utf-8")
    monkeypatch.setenv("ORCH_CONFIG_PATH", str(config_path))
    monkeypatch.setenv("PANTHEON_CONFIG_PATH", str(config_path))
    monkeypatch.setattr(ai_status, "STATUS_FILE", path)
    ai_status.clear_ai_status_caches()
    return {"origin": origin, "base": base, "head": head, "branch": "task/AUTHORITY-001"}


class RecordingAdapter:
    """The provider process boundary: everything up to it is real."""

    def __init__(self):
        self.requests, self.checkouts = [], []

    def deliver(self, request):
        workspace = request.metadata["workspace_path"]
        self.requests.append(request)
        self.checkouts.append((git(workspace, "branch", "--show-current"), git(workspace, "rev-parse", "HEAD")))
        return DeliveryResult(
            ok=True, adapter="codex", mode="codex", target=request.agent_id, auto_delivered=True,
            manual_confirmation_required=False, run_id=f"run-{len(self.requests)}", pid=os.getppid(),
        )


def test_native_decision_resumes_the_submitted_candidate_once_and_keeps_everything_else(board, candidate):
    """One card from the wait to the provider: native decision, three real ticks, one takeover of the same candidate.

    Real: the commands with the submission they write, the board, the log, the review handover policy, the submission
    repair, the queue, the launch path, the source authors read from Git and the worktree prepared on the submitted
    commit. Stand-ins: GitHub's view of the pull request and the provider process.
    """
    config, status, path = board
    add_third_agent(config)
    seed_assigned_card(config, status, path)
    task = status["tasks"][0]
    def command(actor, function, *args, at):
        with (clock(at), mock.patch.object(ai_status, "current_actor_validated", return_value=actor),
              mock.patch.object(ai_status, "LOG_FILE", activity_log_path(path))):
            function(status, [task["id"], *args])
        save(path, status)

    # Submitted by the real command; only GitHub's answer about the pull request is a stand-in.
    pull_request = {
        "number": 7, "state": "OPEN", "url": "https://example.invalid/pull/7", "headRefName": candidate["branch"],
        "headRefOid": candidate["head"], "baseRefName": "dev", "isDraft": False, "statusCheckRollup": []}
    with mock.patch.object(ai_status, "run_gh_json_command", return_value=pull_request):
        command("Codex", ai_status.command_submit_review, "7", "Ready for review", at="2026-12-27T20:30:00Z")
    submission = task["review_submission"]
    assert {key: submission[key] for key in ("pr_number", "branch", "base_branch", "remote_sha", "source_base", "source_head")} == {
        "pr_number": 7, "branch": candidate["branch"], "base_branch": "dev", "remote_sha": candidate["head"],
        "source_base": candidate["base"], "source_head": candidate["head"]}
    assert supervisor.review_submission_is_complete(config, task)
    assert dispatch_policy.task_review_source_identity(config, task).agents

    runtime, adapter = {"workers": {}, "queue": {"events": {}}}, RecordingAdapter()

    @contextmanager
    def scheduler():
        with (
            dispatch_boundary(config, mock_churn=False, mock_submission_repair=False) as (events, _audit, launch),
            mock.patch.object(supervisor, "build_adapter", return_value=adapter),
            mock.patch.object(supervisor, "resolve_task_progress_head", lambda task_id: ai_status.resolve_task_sha(task_id)),
        ):
            launch.side_effect = START_WORKER
            yield events

    def tick():
        dispatch(config, state=runtime)
        supervisor.process_queue(config, runtime, {}, agent_ids_override=["codex"])

    # A complete earlier review round of this candidate: a finding, handed over once by the real policy and decided.
    command("Claude", ai_status.command_reopen, "Reviewer finding", at="2026-12-27T20:40:00Z")
    finding = task["review_reopen_history"][-1]
    with scheduler() as events, clock("2026-12-27T20:45:00Z"):
        tick()
        tick()
    assert (events, adapter.requests) == ([], [])
    status = json.loads(path.read_text())
    task = status["tasks"][0]
    assert (task["status"], task["waiting_for"], task["review_submission"]) == ("blocked", "Orchestrator", submission)
    assert [(row["to"], row["event_id"]) for row in status["handoffs"] if row["to"] == "Orchestrator"] == [
        ("Orchestrator", finding["event_id"])]
    command("Orchestrator", ai_status.command_note, "Fix the finding", f"--event-id={finding['event_id']}",
            f"--event-version={finding['event_version']}", at="2026-12-27T20:50:00Z")
    assert (task["status"], [row["status"] for row in status["blockers"]]) == ("in_progress", ["resolved"])
    others = [
        {"task_id": "AUTHORITY-001", "from": "Codex", "to": "Antigravity", "status": "pending",
         "message": "Compare the parser limits", "created_at": "2026-12-27T21:00:00Z"},
        {"task_id": "OTHER-1", "from": "Claude", "to": "Orchestrator", "status": "pending",
         "message": "Another card's decision", "created_at": "2026-12-27T21:00:00Z"},
    ]
    status["handoffs"] += deepcopy(others)
    with clock("2026-12-27T21:26:29Z"):
        decision = native_blocker(status, path, "NATIVE_PARSER_ROOT_DEADLINE_EXPIRED", versioned=False)
    fields = ("owner", "reviewer", "branch", "artifacts", "review_submission", "pr_number", "pr_url",
              "review_reopen_history", "review_reopen_count")
    protected = {key: deepcopy(task[key]) for key in fields}
    notes, handoffs = deepcopy(task["note_history"]), deepcopy(status["handoffs"])
    with (
        scheduler() as events,
        mock.patch.object(supervisor, "reassign_tasks_after_review_churn",
                          wraps=supervisor.reassign_tasks_after_review_churn) as churn,
    ):
        tick()
        orchestrator_note(status, path, "Approved, resume (ordinary note only)")
        tick()
        assert (events, adapter.requests) == ([], [])
        orchestrator_note(status, path, "Exact native decision", **decision)
        settled = status["tasks"][0]["note_history"][-1]
        for _ in range(3):
            tick()
        latest = json.loads(path.read_text())
        assert_refused_without_change(latest, path, decision, "resolved")
        tick()

    assert churn.call_count >= 6  # The real handover policy judged the same candidate on every tick.
    (request,) = adapter.requests
    assert (len(events), request.task_id, request.agent_id) == (1, "AUTHORITY-001", "codex")
    assert adapter.checkouts == [(candidate["branch"], candidate["head"])]
    assert request.metadata["task"]["head"] == candidate["head"]
    assert git(candidate["origin"], "rev-parse", candidate["branch"]) == candidate["head"]
    latest = json.loads(path.read_text())
    task = latest["tasks"][0]
    assert {key: task[key] for key in fields} == protected
    assert supervisor.review_submission_is_complete(config, task)
    assert latest["handoffs"] == handoffs
    assert [row for row in latest["handoffs"] if row["status"] == "pending"] == others
    assert task["note_history"][:len(notes)] == notes
    blocker = latest["blockers"][-1]
    assert (blocker["status"], blocker["resolution_ref"]) == (
        "resolved", f"orchestrator_decision_note:{settled['event_id']}:v{settled['event_version']}")
