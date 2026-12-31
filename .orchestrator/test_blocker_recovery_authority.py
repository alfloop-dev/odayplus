"""Canonical blocker authority regressions through the production dispatcher.

All board writes are confined to tmp_path; network/provider/process I/O is
mocked. Recovery eligibility, persistence, canonical loads and CAS are real.
"""
from __future__ import annotations

import gzip
import hashlib
import json
import os
import sys
from contextlib import ExitStack, contextmanager
from copy import deepcopy
from datetime import UTC, datetime, timedelta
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
import watch_events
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
def dispatch_boundary(config, *, mock_churn=True, real_availability=False):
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
        "repair_unsubmitted_review_tasks",
    ]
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
        rows = [json.loads(line) for line in common.split_jsonl_lines(log_path.read_bytes().decode("utf-8")) if line.strip(" \t")]
        for field in ("event_schema_version", "event_id", "event_version"):
            blocker.pop(field)
            rows[-1].pop(field)
        log_path.write_text("".join(json.dumps(row, ensure_ascii=False) + "\n" for row in rows), encoding="utf-8")
        decision = {"legacy_event_id": ai_status._legacy_native_blocker_ref(task["id"], blocker)[1]}
    save(path, status)
    return decision


def drop_final_newline(log_path):
    """Leave the last record complete but unterminated, which strict reads accept."""
    raw = log_path.read_bytes()
    assert raw.endswith(b"\n")
    log_path.write_bytes(raw[:-1])


@contextmanager
def appends_one_record(log_path, message):
    """Strictly read the log back: every earlier record intact, then one new one."""
    raw = log_path.read_bytes()
    with mock.patch.object(ai_status, "LOG_FILE", log_path):
        earlier = ai_status.load_logs(strict=True)
        yield
        rows = ai_status.load_logs(strict=True)
    assert log_path.read_bytes().startswith(raw)
    assert rows[:-1] == earlier
    assert rows[-1]["message"] == message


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
            return [row for name in ("blockers", "handoffs") for row in status[name]
                    if ai_status._record_matches_task_event_ref(row, ref)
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


@pytest.mark.parametrize("unicode_char,utf8_seq", [
    ("\u0085", b"\xc2\x85"),
    ("\u2028", b"\xe2\x80\xa8"),
    ("\u2029", b"\xe2\x80\xa9"),
])
@pytest.mark.parametrize("placement", ["blocker_message", "other_activity"])
@pytest.mark.parametrize("ending", ["lf", "crlf", "no_trailing_newline"])
def test_unicode_line_separators_legacy_blocker_dispatches_once_and_rejects_corrupt(
    board, unicode_char, utf8_seq, placement, ending,
):
    config, status, path = board
    task = status["tasks"][0]
    task.update(status="in_progress", branch="task/AUTHORITY-001", artifacts=["preserved.py"],
                review_reopen_history=[])
    raw_message = f"  a{unicode_char}b  " if placement == "blocker_message" else "plain reason"
    decision = native_blocker(status, path, raw_message, versioned=False)
    log_path = activity_log_path(path)
    if placement == "other_activity":
        with mock.patch.object(ai_status, "LOG_FILE", log_path):
            ai_status.append_log({
                "ts": "2026-12-27T21:26:30Z",
                "agent": "Codex",
                "type": "note",
                "task_id": "OTHER-001",
                "message": f"other{unicode_char}entry",
            })
    lines = common.split_jsonl_lines(log_path.read_bytes().decode("utf-8"))
    if ending == "crlf":
        log_bytes = ("\r\n".join(lines) + "\r\n").encode("utf-8")
    elif ending == "no_trailing_newline":
        log_bytes = "\n".join(lines).encode("utf-8")
    else:
        log_bytes = ("\n".join(lines) + "\n").encode("utf-8")
    assert utf8_seq in log_bytes
    protected = {key: deepcopy(task.get(key)) for key in
                 ("owner", "reviewer", "branch", "artifacts", "review_reopen_history")}

    # Corrupt line alongside valid Unicode JSONL must refuse atomically and never dispatch.
    corrupt_bytes = log_bytes + (b"\n" if ending == "no_trailing_newline" else b"") + b"{bad\n"
    log_path.write_bytes(corrupt_bytes)
    before = deepcopy(status)
    runtime = {"workers": {}, "queue": {"events": {}}}
    with dispatch_boundary(config) as (events, audit, launch):
        with pytest.raises(SystemExit, match="malformed JSON"):
            orchestrator_note(status, path, "Corrupt log", **decision)
        assert status == before
        assert log_path.read_bytes() == corrupt_bytes
        orchestrator_note(status, path, "Approved, resume (ordinary note only)")
        assert status["tasks"][0]["status"] == "blocked"
        dispatch(config, state=runtime)
    assert events == []
    launch.assert_not_called()

    # Clean Unicode JSONL: ordinary note does nothing; exact decision dispatches once; replay refuses.
    clean_status = deepcopy(before)
    save(path, clean_status)
    log_path.write_bytes(log_bytes)
    runtime = {"workers": {}, "queue": {"events": {}}}
    with dispatch_boundary(config) as (events, audit, launch):
        # Both notes append straight onto the requested ending, with no newline
        # supplied for them; each must land as its own record.
        with appends_one_record(log_path, "Approved, resume (ordinary note only)"):
            orchestrator_note(clean_status, path, "Approved, resume (ordinary note only)")
        assert clean_status["tasks"][0]["status"] == "blocked"
        if ending == "no_trailing_newline":
            drop_final_newline(log_path)
        dispatch(config, state=runtime)
        assert events == []
        with appends_one_record(log_path, "Exact Unicode engineering decision"):
            orchestrator_note(clean_status, path, "Exact Unicode engineering decision", **decision)
        assert clean_status["blockers"][-1]["status"] == "resolved"
        assert clean_status["tasks"][0]["status"] == "in_progress"
        for _ in range(3):
            dispatch(config, state=runtime)
        settled_snapshot, settled_log = deepcopy(clean_status), log_path.read_bytes()
        with pytest.raises(SystemExit, match="resolved"):
            orchestrator_note(clean_status, path, "Replay", **decision)
        assert clean_status == settled_snapshot
        assert log_path.read_bytes() == settled_log
        dispatch(config, state=runtime)
    latest = json.loads(path.read_text())["tasks"][0]
    assert [event["task_id"] for event in events] == [task["id"]]
    for key, value in protected.items():
        assert latest.get(key) == value
    launch.assert_not_called()


@pytest.mark.parametrize("both_open", [True, False])
def test_decisions_on_an_unterminated_log_keep_the_next_blocker_decidable(board, both_open):
    """A decision glued to the previous record would make every later one undecidable."""
    config, status, path = board
    task = status["tasks"][0]
    task.update(status="in_progress", branch="task/AUTHORITY-001", artifacts=["preserved.py"],
                review_reopen_history=[])
    protected = {key: deepcopy(task.get(key)) for key in
                 ("owner", "reviewer", "branch", "artifacts", "review_reopen_history")}
    log_path = activity_log_path(path)

    def file_blocker(message):
        decision = native_blocker(status, path, message, versioned=False)
        drop_final_newline(log_path)
        return decision

    runtime = {"workers": {}, "queue": {"events": {}}}

    def decide_and_dispatch(message, decision, *, resumes):
        with dispatch_boundary(config) as (events, audit, launch):
            for _ in range(3):
                dispatch(config, state=runtime)
            assert events == []
            with appends_one_record(log_path, message):
                orchestrator_note(status, path, message, **decision)
            for _ in range(3):
                dispatch(config, state=runtime)
            settled, log = deepcopy(status), log_path.read_bytes()
            with pytest.raises(SystemExit, match="resolved"):
                orchestrator_note(status, path, "Replay", **decision)
            assert status == settled
            assert log_path.read_bytes() == log
            dispatch(config, state=runtime)
        assert [event["task_id"] for event in events] == ([task["id"]] if resumes else [])
        launch.assert_not_called()

    first = file_blocker("First engineering wait")
    if both_open:
        second = file_blocker("Second engineering wait")
    decide_and_dispatch("Decide the first", first, resumes=not both_open)
    drop_final_newline(log_path)
    if not both_open:
        # The resumed worker finishes its run and files its next wait onto the
        # unterminated record; an unfinished run would rightly hold dispatch.
        (delivered,) = supervisor.load_event_queue(config)
        supervisor.finalize_queue_event_record(
            config, runtime, {"run_id": "first-run", "queue_event_id": delivered["event_id"]}, "completed")
        second = file_blocker("Second engineering wait")
    assert [b["status"] for b in status["blockers"]] == ["resolved", "open"]
    decide_and_dispatch("Decide the second", second, resumes=True)

    latest = json.loads(path.read_text())
    assert [b["status"] for b in latest["blockers"]] == ["resolved", "resolved"]
    for key, value in protected.items():
        assert latest["tasks"][0].get(key) == value


def test_supervisor_activity_on_unterminated_same_log_keeps_legacy_decisions_and_dispatch_intact(board):
    """Real supervisor.write_activity_log and ai_status share one log; neither may glue onto an unterminated record."""
    config, status, path = board
    log_path = activity_log_path(path)
    assert Path(config["paths"]["activity_log"]) == log_path
    task = status["tasks"][0]
    task.update(status="in_progress", branch="task/AUTHORITY-001", artifacts=["preserved.py"],
                review_reopen_history=[])
    protected = {key: deepcopy(task.get(key)) for key in
                 ("owner", "reviewer", "branch", "artifacts", "review_reopen_history")}
    runtime = {"workers": {}, "queue": {"events": {}}}

    def strict_rows():
        with mock.patch.object(ai_status, "LOG_FILE", log_path):
            return ai_status.load_logs(strict=True)

    # First legacy blocker source with no trailing LF, followed immediately by real supervisor activity.
    first = native_blocker(status, path, "First shared-log engineering wait", versioned=False)
    drop_final_newline(log_path)
    raw_before_first_sup = log_path.read_bytes()
    first_source_rows = strict_rows()
    supervisor.write_activity_log(
        config,
        {"type": "wake_queued", "task_id": task["id"], "message": "ordinary supervisor activity 1"},
    )
    assert log_path.read_bytes().startswith(raw_before_first_sup)
    after_first_sup = strict_rows()
    assert after_first_sup[:-1] == first_source_rows
    assert after_first_sup[-1]["type"] == "wake_queued"
    assert after_first_sup[-1]["message"] == "ordinary supervisor activity 1"

    with dispatch_boundary(config) as (events, audit, launch):
        orchestrator_note(status, path, "Ordinary note cannot unlock shared-log blocker")
        assert status["tasks"][0]["status"] == "blocked"
        dispatch(config, state=runtime)
        dispatch(config, state=runtime)
        assert events == []

        with appends_one_record(log_path, "Exact first legacy decision"):
            orchestrator_note(status, path, "Exact first legacy decision", **first)
        assert status["blockers"][-1]["status"] == "resolved"
        assert status["tasks"][0]["status"] == "in_progress"
        dispatch(config, state=runtime)
        dispatch(config, state=runtime)
        assert [event["task_id"] for event in events] == [task["id"]]

        settled_first, settled_log = deepcopy(status), log_path.read_bytes()
        with pytest.raises(SystemExit, match="resolved"):
            orchestrator_note(status, path, "Replay first", **first)
        assert status == settled_first
        assert log_path.read_bytes() == settled_log
        dispatch(config, state=runtime)
        assert [event["task_id"] for event in events] == [task["id"]]
    launch.assert_not_called()

    # Finalize the first delivered queue event so the second legacy blocker can resume cleanly.
    (delivered,) = supervisor.load_event_queue(config)
    supervisor.finalize_queue_event_record(
        config, runtime, {"run_id": "shared-log-run-1", "queue_event_id": delivered["event_id"]}, "completed",
    )

    # Second legacy blocker source with no trailing LF, followed by real supervisor activity.
    second = native_blocker(status, path, "Second shared-log engineering wait", versioned=False)
    drop_final_newline(log_path)
    raw_before_second_sup = log_path.read_bytes()
    second_source_rows = strict_rows()
    supervisor.write_activity_log(
        config,
        {"type": "wake_queued", "task_id": task["id"], "message": "ordinary supervisor activity 2"},
    )
    assert log_path.read_bytes().startswith(raw_before_second_sup)
    after_second_sup = strict_rows()
    assert after_second_sup[:-1] == second_source_rows
    assert after_second_sup[-1]["message"] == "ordinary supervisor activity 2"

    with dispatch_boundary(config) as (events, audit, launch):
        with appends_one_record(log_path, "Exact second legacy decision"):
            orchestrator_note(status, path, "Exact second legacy decision", **second)
        assert [b["status"] for b in status["blockers"]] == ["resolved", "resolved"]
        assert status["tasks"][0]["status"] == "in_progress"
        dispatch(config, state=runtime)
        dispatch(config, state=runtime)
        assert [event["task_id"] for event in events] == [task["id"]]
    launch.assert_not_called()

    latest = json.loads(path.read_text())
    assert [b["status"] for b in latest["blockers"]] == ["resolved", "resolved"]
    for key, value in protected.items():
        assert latest["tasks"][0].get(key) == value


@pytest.mark.parametrize("failure_mode", ["corrupt_ending", "ambiguous_row"])
def test_supervisor_activity_same_log_still_refuses_corrupt_or_ambiguous_legacy_source(board, failure_mode):
    """Unified append boundary must never mask a corrupt log ending or ambiguous board row."""
    config, status, path = board
    log_path = activity_log_path(path)
    task = status["tasks"][0]
    task.update(status="in_progress", branch="task/AUTHORITY-001", artifacts=["preserved.py"],
                review_reopen_history=[])
    decision = native_blocker(status, path, "Shared-log guarded wait", versioned=False)
    status["handoffs"].append({
        "task_id": task["id"], "from": "Codex", "to": "Orchestrator",
        "status": "pending", "message": "pending handover", "created_at": "2026-12-27T21:20:00Z",
    })
    if failure_mode == "corrupt_ending":
        drop_final_newline(log_path)
        log_path.write_bytes(log_path.read_bytes() + b'{"truncated":')
        match = "malformed JSON"
    else:
        status["blockers"].append(deepcopy(status["blockers"][-1]))
        drop_final_newline(log_path)
        match = "Cannot decide legacy blocker"
    supervisor.write_activity_log(
        config,
        {"type": "wake_queued", "task_id": task["id"], "message": "ordinary supervisor activity"},
    )
    save(path, status)
    before, log = deepcopy(status), log_path.read_bytes()
    runtime = {"workers": {}, "queue": {"events": {}}}
    with dispatch_boundary(config) as (events, audit, launch):
        with pytest.raises(SystemExit, match=match):
            orchestrator_note(status, path, "Must fail closed", **decision)
        assert status == before
        assert log_path.read_bytes() == log
        dispatch(config, state=runtime)
        dispatch(config, state=runtime)
    latest = json.loads(path.read_text())
    assert events == []
    assert latest["tasks"] == before["tasks"]
    assert latest["blockers"] == before["blockers"]
    assert latest["handoffs"] == before["handoffs"]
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


OTHER_CARD = {"ts": "2026-12-27T20:30:00Z", "agent": "Orchestrator", "type": "wake_queued", "task_id": "OTHER-1", "message": "-"}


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


REPAIR_NOTE = "Auto-reconciled task assignment integrity: reviewer Claude -> Antigravity."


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
    match = "roles changed after"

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


@pytest.mark.parametrize("evidence, proven", [
    ("event_on_card", True), ("dated_handoff", True), ("words_in_log", False), ("none", False),
])
def test_reviewer_repair_before_the_blocker_needs_a_record_that_says_so(board, evidence, proven):
    """A repair that finished before the wait does not hold it back, as long as something still proves the order.

    Only the first case keeps the reassignment event; the others are what an earlier release left behind.
    """
    config, status, path = board
    log_path = activity_log_path(path)
    seed_assigned_card(config, status, path)
    status = repair_reviewer(config, path)
    if evidence != "words_in_log":
        rotate_away(log_path)
    with mock.patch.object(ai_status, "iso_now", return_value="2030-01-01T00:00:00Z"):
        decision = native_blocker(status, path, "Engineering wait after the repair", versioned=False)
        if evidence != "event_on_card":
            rows = [json.loads(line) for line in common.read_jsonl_lines(log_path)]
            for record in (status["tasks"][0], *status["handoffs"], *rows):
                record.pop("assignment_event", None)
                record.pop("role_change_event", None)
            log_path.write_text("".join(json.dumps(row, ensure_ascii=False) + "\n" for row in rows), encoding="utf-8")
        if evidence != "dated_handoff":
            status["handoffs"] = []
        save(path, status)
        if not proven:
            assert_refused_without_change(status, path, decision, "not proven unchanged")
            return
        handoffs = deepcopy(status["handoffs"])
        runtime = {"workers": {}, "queue": {"events": {}}}
        with dispatch_boundary(config) as (events, _audit, launch):
            orchestrator_note(status, path, "Exact decision", **decision)
            assert status["blockers"][-1]["status"] == "resolved"
            dispatch(config, state=runtime)
            dispatch(config, state=runtime)
        latest = json.loads(path.read_text())
    assert [event["task_id"] for event in events] == ["AUTHORITY-001"]
    assert latest["tasks"][0]["reviewer"] == "Antigravity"
    assert latest["tasks"][0]["branch"] == "task/AUTHORITY-001"
    assert latest["handoffs"] == handoffs
    launch.assert_not_called()


def assert_never_dispatches(config, path):
    before = json.loads(path.read_text())
    runtime = {"workers": {}, "queue": {"events": {}}}
    with dispatch_boundary(config) as (events, _audit, launch):
        dispatch(config, state=runtime)
        dispatch(config, state=runtime)
    after = json.loads(path.read_text())
    assert events == []
    assert (after["tasks"], after["blockers"], after["handoffs"]) == (
        before["tasks"], before["blockers"], before["handoffs"])
    launch.assert_not_called()


def assert_settles_and_dispatches_once(config, path, decision):
    """The exact decision resumes the card once; a replay changes nothing and wakes nobody."""
    status = json.loads(path.read_text())
    keep = ("owner", "reviewer", "branch", "artifacts", "review_reopen_history", "assignment_note",
            "assignment_event", "role_change_event")
    protected = {key: deepcopy(status["tasks"][0].get(key)) for key in keep}
    handoffs = deepcopy(status["handoffs"])
    runtime = {"workers": {}, "queue": {"events": {}}}
    with dispatch_boundary(config) as (events, _audit, launch):
        dispatch(config, state=runtime)
        assert events == []
        orchestrator_note(status, path, "Exact decision", **decision)
        dispatch(config, state=runtime)
        dispatch(config, state=runtime)
        assert_refused_without_change(status, path, decision, "resolved")
        dispatch(config, state=runtime)
    assert [event["task_id"] for event in events] == ["AUTHORITY-001"]
    latest = json.loads(path.read_text())
    assert {key: latest["tasks"][0].get(key) for key in keep} == protected
    assert latest["handoffs"] == handoffs
    launch.assert_not_called()


def one_change(path):
    """The one reassignment event that the board, its handoff and its activity record all carry."""
    status = json.loads(path.read_text())
    task = status["tasks"][0]
    with mock.patch.object(ai_status, "LOG_FILE", activity_log_path(path)):
        rows = [row for row in ai_status.load_logs(strict=True) if row.get("assignment_event") and row["type"] != "assign"]
    (sent,) = [item for item in status["handoffs"] if item.get("assignment_event")]
    (row,) = rows
    event = task["assignment_event"]
    assert task["role_change_event"] == sent["assignment_event"] == row["assignment_event"] == event
    assert sent["created_at"] == event["at"]
    assert row["message"] == sent["message"] == task["assignment_note"]
    return event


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
        return "not a registered worker|is invalid"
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


@pytest.mark.parametrize("message", ["  原因", "原因  ", "\nline1\n  line2\n", "a  b\tc"])
def test_wait_is_decided_by_its_exact_text_and_dispatched_once(board, message):
    config, status, path = board
    seed_assigned_card(config, status, path)
    with clock("2026-12-27T21:26:29Z"):
        decision = native_blocker(status, path, message, versioned=False)
    assert_settles_and_dispatches_once(config, path, decision)


@pytest.mark.parametrize("decoy", ["earlier_repair", "ordinary_note"])
@pytest.mark.parametrize("repaired_at", ["2026-12-27T21:26:29Z", "2026-12-27T21:26:40Z"])
@pytest.mark.parametrize("handoff_kept", [True, False])
def test_same_words_logged_earlier_do_not_vouch_for_a_repair_still_being_logged(
    board, decoy, repaired_at, handoff_kept,
):
    """A reviewer replaced in or after the blocker's second is not covered by an older record of the same words."""
    config, status, path = board
    log_path = activity_log_path(path)
    seed_assigned_card(config, status, path)
    with clock("2026-12-27T21:00:00Z"):
        if decoy == "earlier_repair":
            supervisor.write_activity_log(config, {
                "type": ai_status.ASSIGNMENT_REPAIR_LOG_TYPE, "task_id": "AUTHORITY-001", "message": REPAIR_NOTE,
                "issues": ["owner_reviewer_same_account_pool"],
            })
        else:
            ordinary_note(status, path, REPAIR_NOTE)
            noted = status["tasks"][0]["last_task_event"]
            orchestrator_note(status, path, "Read", event_id=noted["event_id"], event_version=noted["event_version"])
    # The misleading record is left with the source; the assignment is not.
    rotate_away(log_path, keep=1 if decoy == "earlier_repair" else 2)
    with clock("2026-12-27T21:26:29Z"):
        decision = native_blocker(status, path, "Engineering wait before the repair", versioned=False)
    rows = activity_evidence(path)[0]
    assert rows[0]["message"] == REPAIR_NOTE and rows[-1]["type"] == "blocker"
    match = "not proven unchanged" if repaired_at.endswith(":29Z") else "roles changed after"

    def in_window():
        latest = json.loads(path.read_text())
        assert latest["tasks"][0]["assignment_note"] == REPAIR_NOTE
        assert latest["tasks"][0]["reviewer"] == "Antigravity"
        if not handoff_kept:
            latest["handoffs"] = []
            save(path, latest)
        assert_refused_without_change(latest, path, decision, match)

    with clock(repaired_at):
        repair_reviewer(config, path, in_window)
    # Appended after the blocker: still no proof within one second, and proof of the opposite later.
    assert_refused_without_change(json.loads(path.read_text()), path, decision, match)
    assert_never_dispatches(config, path)


@pytest.mark.parametrize("decided", ["before_the_record", "after_the_record"])
@pytest.mark.parametrize("assign_rotated_away", [True, False])
@pytest.mark.parametrize("blocked_at, proven", [("2026-12-27T21:26:30Z", True), ("2026-12-27T21:26:29Z", False)])
def test_repair_committed_before_the_blocker_but_logged_after_it(
    board, blocked_at, proven, assign_rotated_away, decided,
):
    """Its commit orders a repair, not its append; within one second neither is known to be first."""
    config, status, path = board
    log_path = activity_log_path(path)
    seed_assigned_card(config, status, path)
    decisions = []

    def in_window():
        latest = json.loads(path.read_text())
        if assign_rotated_away:
            rotate_away(log_path)
        with clock(blocked_at):
            decisions.append(native_blocker(latest, path, "Engineering wait after the repair", versioned=False))
        if decided == "before_the_record":
            decide()

    def decide():
        if proven:
            with clock("2026-12-27T21:27:00Z"):
                assert_settles_and_dispatches_once(config, path, decisions[0])
        else:
            assert_refused_without_change(
                json.loads(path.read_text()), path, decisions[0], "not proven unchanged")
            assert_never_dispatches(config, path)

    with clock("2026-12-27T21:26:29Z"):
        repair_reviewer(config, path, in_window)
    with mock.patch.object(ai_status, "LOG_FILE", log_path):
        assert [row["type"] for row in ai_status.load_logs(strict=True)][-1] == ai_status.ASSIGNMENT_REPAIR_LOG_TYPE
    if decided == "after_the_record":
        decide()
    assert one_change(path)["to_reviewer"] == "Antigravity"


def test_repair_logged_ahead_of_a_blocker_in_the_same_second_is_proven_earlier(board):
    config, status, path = board
    seed_assigned_card(config, status, path)
    with clock("2026-12-27T21:26:29Z"):
        status = repair_reviewer(config, path)
        decision = native_blocker(status, path, "Engineering wait after the repair", versioned=False)
    assert_settles_and_dispatches_once(config, path, decision)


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
    assert_refused_without_change(latest, path, decision, "roles changed after")
    latest["handoffs"] = []  # The card alone still remembers the last change.
    save(path, latest)
    assert_refused_without_change(latest, path, decision, "roles changed after")
    assert_never_dispatches(config, path)


@pytest.mark.parametrize("repaired_at, proven", [("2026-12-27T21:00:00Z", True), ("2026-12-27T21:27:00Z", False)])
def test_later_scheduler_write_without_a_role_change_keeps_the_last_change_known(board, repaired_at, proven):
    """A decision request replaces the note; it neither moves a role nor hides the reassignment before it."""
    config, status, path = board
    seed_assigned_card(config, status, path)
    decision = None
    if not proven:
        with clock("2026-12-27T21:26:29Z"):
            decision = native_blocker(status, path, "Engineering wait", versioned=False)
    with clock(repaired_at):
        status = repair_reviewer(config, path)
    if proven:
        with clock("2026-12-27T21:26:29Z"):
            decision = native_blocker(status, path, "Engineering wait", versioned=False)
    moved = one_change(path)
    with clock("2026-12-27T21:30:00Z"), mock.patch.object(supervisor, "sync_status_pipeline", return_value=True):
        assert worker_failure_policy.persist_task_reassignment(
            config, task_id="AUTHORITY-001", new_owner="Codex", new_reviewer="Antigravity",
            message="Coordination metadata only",
        )
    latest = json.loads(path.read_text())
    task = latest["tasks"][0]
    assert task["role_change_event"] == moved
    assert task["assignment_event"]["event_id"] != moved["event_id"]
    assert (task["assignment_event"]["from_reviewer"], task["assignment_event"]["to_reviewer"]) == (
        "Antigravity", "Antigravity")
    if proven:
        assert_settles_and_dispatches_once(config, path, decision)
    else:
        latest["handoffs"] = []
        save(path, latest)
        assert_refused_without_change(latest, path, decision, "roles changed after")


def test_mainline_reassignment_records_one_change_on_board_handoff_and_log(board):
    """The other scheduler path that moves roles links its three records the same way."""
    config, status, path = board
    seed_assigned_card(config, status, path)
    config["agents"]["antigravity"] = {
        "id": "antigravity", "display_name": "Antigravity", "provider": "antigravity", "account_pool": "third",
    }
    config["providers"]["antigravity"] = {}
    config["worker_reassignment"] = {
        "enabled": True, "eligible_statuses": ["in_progress"], "owner_fallbacks": {"Codex": ["Antigravity"]},
    }
    real = supervisor.agent_can_take_task
    snapshot = json.loads(path.read_text())
    with (
        clock("2026-12-27T21:00:00Z"),
        mock.patch.object(supervisor, "sync_status_pipeline", return_value=True),
        mock.patch.object(supervisor, "agent_auto_dispatch_block_reason", return_value=None),
        mock.patch.object(supervisor, "provider_runtime_config_block_reason", return_value=None),
        mock.patch.object(supervisor, "agent_can_take_task",
                          side_effect=lambda cfg, name, *a, **kw: name != "Codex" and real(cfg, name, *a, **kw)),
    ):
        assert supervisor.normalize_mainline_task_assignment(config, snapshot["tasks"][0], status_snapshot=snapshot)
    event = one_change(path)
    assert (event["from_owner"], event["to_owner"], event["to_reviewer"]) == ("Codex", "Antigravity", "Claude")
    status = json.loads(path.read_text())
    with clock("2026-12-27T21:26:29Z"):
        decision = native_blocker(status, path, "Engineering wait", versioned=False, actor="Antigravity")
    orchestrator_note(status, path, "Exact decision", **decision)
    assert status["blockers"][-1]["status"] == "resolved"


def seed_misrepaired_wait(config, status, path):
    """An Orchestrator wait an earlier release pointed at the owner, leaving its note and its record."""
    config["agents"]["codex"]["account_pool"] = "owner"
    status["agents"] = []
    task = status["tasks"][0]
    task.update(status="in_progress", priority="P1", branch="task/AUTHORITY-001")
    with clock("2026-12-27T21:26:29Z"):
        native_blocker(status, path, "Engineering\u2028wait", versioned=False)
    note = "Auto-reconciled task assignment integrity: waiting_for Orchestrator -> Codex."
    task.update(waiting_for="Codex", assignment_note=note)
    save(path, status)
    with clock("2026-12-27T21:27:00Z"):
        for separator in ("\u0085", "\u2028", "\u2029"):
            supervisor.write_activity_log(
                config, {"type": "wake_queued", "task_id": "OTHER-001", "message": f"before{separator}after"})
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


@pytest.mark.parametrize("final_newline", [True, False])
def test_supervisor_wait_recovery_reads_whole_records(board, final_newline):
    """Line separators inside a record and a missing last LF hide nothing; the wait is restored, not decided."""
    config, status, path = board
    log_path = activity_log_path(path)
    seed_misrepaired_wait(config, status, path)
    if not final_newline:
        drop_final_newline(log_path)
    log = log_path.read_bytes()
    assert restore_wait(config, path)
    latest = json.loads(path.read_text())
    task = latest["tasks"][0]
    assert (task["status"], task["waiting_for"]) == ("blocked", "Orchestrator")
    assert (task["owner"], task["reviewer"], task["branch"]) == ("Codex", "Claude", "task/AUTHORITY-001")
    assert latest["blockers"][0]["status"] == "open"
    assert log_path.read_bytes().startswith(log)
    with mock.patch.object(ai_status, "LOG_FILE", log_path):
        assert ai_status.load_logs(strict=True)[-1]["type"] == "task_assignment_waiting_for_restored"
    assert_never_dispatches(config, path)


@pytest.mark.parametrize("damage", [
    b"{broken\n", b'["not an object"]\n', b'{"message": "\xff"}\n', b'{"a": 1}\r{"b": 2}\n', b"\xe2\x80\xa8\n",
])
def test_supervisor_wait_recovery_still_refuses_a_damaged_log(board, damage):
    config, status, path = board
    log_path = activity_log_path(path)
    seed_misrepaired_wait(config, status, path)
    log_path.write_bytes(damage + log_path.read_bytes())
    board_bytes, log = path.read_bytes(), log_path.read_bytes()
    assert not restore_wait(config, path)
    assert (path.read_bytes(), log_path.read_bytes()) == (board_bytes, log)


@pytest.mark.parametrize("filed,logged,restored", [
    ("2026-12-27T21:26:00Z", "2026-12-28T05:26:00+08:00", True), ("2026-12-27T21:26:00Z", "2026-12-27T21:26Z", False),
    ("2026-12-27T21:26Z", "2026-12-27T21:26:00Z", False), ("2026-12-27T21:26Z", "2026-12-27T21:26Z", False),
])
def test_supervisor_wait_recovery_needs_the_same_instant_in_full(board, filed, logged, restored):
    """The rule of the exact decision holds for the Supervisor that looks up the same record."""
    config, status, path = board
    log_path = activity_log_path(path)
    seed_misrepaired_wait(config, status, path)
    status["blockers"][0]["created_at"] = filed
    save(path, status)
    rows = [json.loads(line) for line in log_path.read_text().split("\n") if line]
    for row in rows:
        if row["type"] == "blocker":
            row["ts"] = logged
    log_path.write_text("".join(json.dumps(row) + "\n" for row in rows))
    board_bytes, log = path.read_bytes(), log_path.read_bytes()
    assert bool(restore_wait(config, path)) is restored
    if not restored:
        assert (path.read_bytes(), log_path.read_bytes()) == (board_bytes, log)


def test_supervisor_wait_recovery_needs_the_record_of_the_reassignment_on_the_card(board):
    """The logged repair says the same words, but the card names another reassignment."""
    config, status, path = board
    seed_misrepaired_wait(config, status, path)
    latest = json.loads(path.read_text())
    task = latest["tasks"][0]
    ai_status.record_assignment_event(
        task, task_id=task["id"], from_owner="Codex", from_reviewer="Claude", message=task["assignment_note"],
        at="2026-12-27T21:28:00Z",
    )
    save(path, latest)
    board_bytes = path.read_bytes()
    assert not restore_wait(config, path)
    assert path.read_bytes() == board_bytes


def test_two_legacy_waits_survive_rotation_between_supervisor_records_and_dispatch_once_each(board):
    """One log, real Supervisor appends and rotations around each decision; each wait resumes the card once."""
    config, status, path = board
    log_path = activity_log_path(path)
    seed_assigned_card(config, status, path)
    task = status["tasks"][0]
    protected = {key: deepcopy(task.get(key)) for key in ("owner", "reviewer", "branch", "artifacts")}
    runtime = {"workers": {}, "queue": {"events": {}}}
    seen = []
    for round_no in (1, 2):
        message = f"Engineering wait {round_no}"
        rotate_away(log_path)
        decision = native_blocker(status, path, message, versioned=False)
        drop_final_newline(log_path)
        supervisor.write_activity_log(
            config, {"type": "wake_queued", "task_id": task["id"], "message": f"supervisor {round_no}"})
        with dispatch_boundary(config) as (events, _audit, launch):
            dispatch(config, state=runtime)
            assert events == []
            with appends_one_record(log_path, f"Decision {round_no}"):
                orchestrator_note(status, path, f"Decision {round_no}", **decision)
            dispatch(config, state=runtime)
            dispatch(config, state=runtime)
            seen.append([event["task_id"] for event in events])
            assert_refused_without_change(status, path, decision, "resolved")
        launch.assert_not_called()
        delivered = supervisor.load_event_queue(config)[-1]
        supervisor.finalize_queue_event_record(
            config, runtime, {"run_id": f"run-{round_no}", "queue_event_id": delivered["event_id"]}, "completed")
    assert seen == [[task["id"]], [task["id"]]]
    latest = json.loads(path.read_text())
    assert [blocker["status"] for blocker in latest["blockers"]] == ["resolved", "resolved"]
    assert {key: latest["tasks"][0].get(key) for key in protected} == protected
    archived = [
        json.loads(line)["message"]
        for archive in (path.parent / "archive" / "logs").glob("*.gz")
        for line in gzip.decompress(archive.read_bytes()).decode("utf-8").splitlines()
    ]
    with mock.patch.object(ai_status, "LOG_FILE", log_path):
        live = [row["message"] for row in ai_status.load_logs(strict=True)]
    for text in ("supervisor 1", "Decision 1", "supervisor 2", "Decision 2"):
        assert text in archived + live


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
    rows = [json.loads(line) for line in common.split_jsonl_lines(log_path.read_text(encoding="utf-8")) if line.strip()]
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
        rows.insert(restore_idx, json.loads(twin_of(json.dumps(repair))))
    log_path.write_text("".join(json.dumps(row, ensure_ascii=False) + "\n" for row in rows), encoding="utf-8")
    decision = {"legacy_event_id": ai_status._legacy_native_blocker_ref("AUTHORITY-001", latest["blockers"][0])[1]}
    assert_refused_without_change(latest, path, decision, "roles changed after")
    assert_never_dispatches(config, path)


def test_persist_task_reassignment_receipt_survives_same_text_race_and_failure(board):
    """Receipt carries the committed event copy for this transaction, never re-reading latest board."""
    config, status, path = board
    seed_assigned_card(config, status, path)
    snapshot = json.loads(path.read_text())
    failed_receipt = {"stale": "must_be_cleared"}
    with mock.patch.object(supervisor, "sync_status_pipeline", return_value=False):
        assert not worker_failure_policy.persist_task_reassignment(
            config,
            task_id="AUTHORITY-001",
            new_owner="Codex",
            new_reviewer="Claude",
            message="Same text reassignment",
            status_snapshot=snapshot,
            assignment_event_receipt=failed_receipt,
        )
    assert failed_receipt == {}

    snapshot = json.loads(path.read_text())
    real_load = supervisor.load_status
    seen = {"once": False}

    def hijack_load(cfg):
        res = real_load(cfg)
        if not seen["once"]:
            seen["once"] = True
            t = res["tasks"][0]
            ai_status.record_assignment_event(
                t, task_id="AUTHORITY-001", from_owner="Codex", from_reviewer="Claude",
                message="Same text reassignment", at="2026-12-27T21:00:00Z",
            )
            t["assignment_event"]["event_id"] = "concurrent-other-event"
        return res

    receipt = {}
    with (
        mock.patch.object(supervisor, "sync_status_pipeline", return_value=True),
        mock.patch.object(supervisor, "load_status", side_effect=hijack_load),
    ):
        assert worker_failure_policy.persist_task_reassignment(
            config,
            task_id="AUTHORITY-001",
            new_owner="Codex",
            new_reviewer="Claude",
            message="Same text reassignment",
            status_snapshot=snapshot,
            assignment_event_receipt=receipt,
        )
    assert receipt["assignment_event"]["event_id"] != "concurrent-other-event"
    assert receipt["assignment_event"]["task_id"] == "AUTHORITY-001"


@pytest.mark.parametrize(
    "blocked_at, event_at, log_before, allowed",
    [
        ("2026-12-27T21:26:29.500000Z", "2026-12-27T21:26:29Z", False, False),
        ("2026-12-27T21:26:29.500000Z", "2026-12-27T21:26:29Z", True, True),
        ("2026-12-27T21:26:29Z", "2026-12-27T21:26:29.500000Z", False, False),
        ("2026-12-27T21:26:29Z", "2026-12-27T21:26:29.500000Z", True, True),
        ("2026-12-27T21:26:29.500000Z", "2026-12-27T21:26:28Z", False, True),
        ("2026-12-27T21:26:29.500000Z", "2026-12-27T21:26:30Z", False, False),
        # A time to the minute or to the hour does not say that it was before a second within that.
        ("2026-12-27T21:26:29Z", "2026-12-27T21:26Z", False, False),
        ("2026-12-27T21:26:29Z", "2026-12-27T21:26Z", True, True),
        ("2026-12-27T21:26:29Z", "2026-12-28T05:26+08:00", False, False),
        ("2026-12-27T21:26:29Z", "2026-12-27T21Z", False, False),
        ("2026-12-27T21:26:29Z", "2026-12-27T21:25Z", False, True),
    ],
)
def test_reviewer_only_reassignment_mixed_timestamp_precision_dispatch(board, blocked_at, event_at, log_before, allowed):
    config, status, path = board
    log_path = activity_log_path(path)
    seed_assigned_card(config, status, path)
    words = "Reassigned review to Claude: Antigravity is unavailable"
    event = {
        "event_schema_version": 1, "event_id": "rev-prec-1", "task_id": "AUTHORITY-001",
        "at": event_at, "from_owner": "Codex", "to_owner": "Codex",
        "from_reviewer": "Antigravity", "to_reviewer": "Claude",
        "message_sha256": hashlib.sha256(words.encode()).hexdigest(),
    }
    task = status["tasks"][0]
    task.update(
        status="blocked", waiting_for="Orchestrator",
        assignment_note=words, assignment_event=event, role_change_event=event,
    )
    blocker = {
        "task_id": "AUTHORITY-001", "owner": "Codex", "waiting_for": "Orchestrator",
        "status": "open", "message": "Precision wait", "created_at": blocked_at,
    }
    status["blockers"] = [blocker]
    status["handoffs"] = [{
        "task_id": "AUTHORITY-001", "from": "Antigravity", "to": "Claude", "message": words,
        "status": "done", "created_at": event_at, "assignment_event": event,
    }]
    save(path, status)
    src = {"ts": blocked_at, "agent": "Codex", "type": "blocker", "task_id": "AUTHORITY-001",
           "message": "Blocked on Orchestrator: Precision wait"}
    rec = {"ts": event_at, "agent": "Orchestrator", "type": "task_reassigned",
           "task_id": "AUTHORITY-001", "message": words, "to_reviewer": "Claude",
           "assignment_event": event}
    rows = [rec, src] if log_before else [src, rec]
    log_path.write_text("".join(json.dumps(r) + "\n" for r in rows), encoding="utf-8")
    decision = {"legacy_event_id": ai_status._legacy_native_blocker_ref("AUTHORITY-001", blocker)[1]}
    if allowed:
        assert_settles_and_dispatches_once(config, path, decision)
    else:
        assert_refused_without_change(status, path, decision, "not proven unchanged|roles changed after")
        assert_never_dispatches(config, path)


def test_display_name_policy_matches_across_cli_dispatch_and_prelaunch(board, monkeypatch):
    """Agents with id != display_name agree across CLI, assignment checks, dispatch and prelaunch."""
    config, status, path = board
    config["agents"] = {
        "writer": {"id": "writer", "display_name": "AlphaWriter", "provider": "codex", "account_pool": "owner"},
        "checker": {"id": "checker", "display_name": "CodeReviewer", "provider": "claude", "account_pool": "reviewer"},
    }
    config["providers"] = {"codex": {"delivery_mode": "codex"}, "claude": {"delivery_mode": "claude"}}
    config["ready_dispatcher"]["role_provider_policy"] = {
        "rules": [
            {"roles": ["owner"], "providers": ["codex"], "agent_ids": ["writer"]},
            {"roles": ["reviewer"], "providers": ["claude"], "agent_ids": ["checker"]},
        ],
        "unclassified_owned_work": "allow",
    }
    cfg_path = path.with_name("config.json")
    cfg_path.write_text(json.dumps(config), encoding="utf-8")
    monkeypatch.setenv("ORCH_CONFIG_PATH", str(cfg_path))
    monkeypatch.setenv("PANTHEON_CONFIG_PATH", str(cfg_path))
    ai_status.clear_ai_status_caches()

    task = status["tasks"][0]
    task.update(owner="AlphaWriter", reviewer="CodeReviewer", status="in_progress", priority="P1", task_class="dev")
    task.pop("waiting_for", None)
    status["blockers"] = []
    status["handoffs"] = []
    status["agents"] = []
    save(path, status)
    assert ai_status.role_provider_assignment_block_reason("CodeReviewer", role="reviewer", task=task) is None
    assert supervisor.task_actor_assignment_block_reason(config, {"workers": {}}, task, "CodeReviewer", role="reviewer") is None
    assert worker_failure_policy.agent_can_take_task(config, "CodeReviewer", task, role="reviewer", assignment_only=True)
    owned_task = {**task, "status": "in_progress"}
    assert dispatch_engine.stale_dispatch_skip_message(
        config,
        {"task_id": task["id"], "target_agent": "writer", "target_display_name": "AlphaWriter", "reason": "owned_in_progress_dispatch"},
        {task["id"]: owned_task},
    ) is None

    # Ambiguous display name fails closed across all surfaces.
    ambig = deepcopy(config)
    ambig["agents"]["checker2"] = {"id": "checker2", "display_name": "CodeReviewer", "provider": "claude", "account_pool": "other"}
    assert not worker_failure_policy.agent_can_take_task(ambig, "CodeReviewer", task, role="reviewer", assignment_only=True)
    assert supervisor.task_actor_assignment_block_reason(ambig, {"workers": {}}, task, "CodeReviewer", role="reviewer") is not None
    assert dispatch_engine.stale_dispatch_skip_message(
        ambig,
        {"task_id": task["id"], "target_agent": "checker", "target_display_name": "CodeReviewer", "reason": "review_ready_dispatch"},
        {task["id"]: {**task, "status": "review"}},
    ) is not None

    with clock("2026-12-27T21:26:29Z"):
        decision = native_blocker(status, path, "Display name wait", versioned=False, actor="AlphaWriter")
    latest = json.loads(path.read_text())
    runtime = {"workers": {}, "queue": {"events": {}}}
    with dispatch_boundary(config) as (events, _audit, launch):
        dispatch(config, agent_id="writer", state=runtime)
        assert events == []
        orchestrator_note(latest, path, "Exact decision", **decision)
        dispatch(config, agent_id="writer", state=runtime)
        dispatch(config, agent_id="writer", state=runtime)
        assert_refused_without_change(latest, path, decision, "resolved")
        dispatch(config, agent_id="writer", state=runtime)
    assert [event["task_id"] for event in events] == ["AUTHORITY-001"]
    launch.assert_not_called()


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


def record(line):
    """One stored line as every reader gets it."""
    return common.parse_jsonl_line(line.decode("utf-8").removesuffix("\n"))


def twin_of(line):
    """An independent record with the same text. With the same `append_id` it would be the same record again."""
    row = json.loads(line)
    del row[common.APPEND_ID_FIELD]
    return json.dumps(row, ensure_ascii=False).encode() + b"\n"


def activity_evidence(path):
    """(live, archived, not yet archived) records, each read strictly."""
    def rows(raw):
        return [record(line) for line in raw.split(b"\n") if line.strip()]

    with mock.patch.object(ai_status, "LOG_FILE", activity_log_path(path)):
        live = ai_status.load_logs(strict=True)
    archived = [row for item in sorted(path.parent.rglob("*.gz")) for row in rows(gzip.decompress(item.read_bytes()))]
    return live, archived, [row for item in sorted(path.parent.rglob("*.raw")) for row in rows(item.read_bytes())]


def rotate_past_late_records(config, path):
    """The next rotation of a log in use archives what reached the one before it late."""
    common.append_jsonl(activity_log_path(path), {"type": "note", "message": "later"})
    rotate_activity_log(config, path, "supervisor")


@pytest.mark.parametrize("rotator", ROTATORS)
def test_mixed_version_mcp_legacy_append_survives_rotation(board, rotator):
    """A permission process of an earlier release has the log open and writes once rotation has read to EOF."""
    import claude_permission_prompt_mcp

    config, _status, path = board
    log_path = activity_log_path(path)
    initial = [{"type": "note", "message": f"old-{i}\u2028"} for i in range(4)]
    log_path.write_text("".join(json.dumps(item, ensure_ascii=False) + "\n" for item in initial), encoding="utf-8")

    with log_path.open("a", encoding="utf-8") as opened_before:
        def legacy_unlocked_write(_cfg, entry):
            payload = {"ts": "2026-12-27T21:26:30Z", "agent": "Orchestrator", **entry}
            opened_before.write(json.dumps(payload, ensure_ascii=False) + "\n")
            opened_before.flush()

        rotate_activity_log(config, path, rotator)
        with (
            mock.patch.object(claude_permission_prompt_mcp, "write_activity_log", side_effect=legacy_unlocked_write),
            mock.patch.object(claude_permission_prompt_mcp, "evaluate_tool_request", return_value={"decision": "allow", "risk_class": "low"}),
            mock.patch.object(claude_permission_prompt_mcp, "claude_approval_provider", return_value="claude"),
            mock.patch.object(claude_permission_prompt_mcp, "provider_config", return_value={}),
        ):
            claude_permission_prompt_mcp.handle_tool_call(config, {"tool_name": "Read", "input": {"file_path": "a.py"}})
        live, archived, raw = activity_evidence(path)
        assert [row["message"] for row in live][-1] == "Auto-approved Read"
        assert (archived, len(raw)) == (initial, 5), "only what was rotated is archived yet"

    rotate_activity_log(config, path, rotator, limit=10**9)
    live, archived, raw = activity_evidence(path)
    assert [row["message"] for row in live].count("Auto-approved Read") == 1
    assert (archived, len(raw)) == (initial, 5), "only what was rotated is archived yet"
    rotate_past_late_records(config, path)
    _live, archived, raw = activity_evidence(path)
    messages = [row["message"] for row in archived]
    assert messages.count("Auto-approved Read") == 1
    assert {row["message"] for row in initial} <= set(messages)
    assert raw == []


@pytest.mark.parametrize("failure", [None, "temp", "gzip", "publish"])
@pytest.mark.parametrize("rotator", ROTATORS)
def test_wait_logged_late_or_during_a_failed_archive_is_decided_and_dispatched_once(board, rotator, failure):
    """The wait's only record reaches a log that was already rotated; its decision still finds exactly one."""
    config, status, path = board
    log_path = activity_log_path(path)
    seed_assigned_card(config, status, path)
    with clock("2026-12-27T21:26:29Z"):
        decision = native_blocker(status, path, "Engineering wait", versioned=False)
    *earlier, wait = log_path.read_bytes().splitlines(keepends=True)
    log_path.write_bytes(b"".join(earlier))

    real_temp, real_replace = common.tempfile.mkstemp, os.replace

    def temp(*args, **kwargs):
        if failure == "temp" and kwargs.get("suffix") == ".tmp":
            raise OSError("no space")
        return real_temp(*args, **kwargs)

    def replace(src, dst):
        if failure == "publish" and str(dst).endswith(".gz"):
            raise OSError("no space")
        return real_replace(src, dst)

    with ExitStack() as broken, log_path.open("ab") as opened_before:
        broken.enter_context(mock.patch.object(common.tempfile, "mkstemp", side_effect=temp))
        broken.enter_context(mock.patch.object(os, "replace", side_effect=replace))
        if failure == "gzip":
            broken.enter_context(mock.patch.object(common.gzip, "open", side_effect=OSError("no space")))
        rotate_activity_log(config, path, rotator)
        opened_before.write(wait)
        opened_before.close()
        if failure:
            rotate_activity_log(config, path, rotator, limit=10**9)
            assert not list(path.parent.rglob("*.gz"))
            assert activity_evidence(path)[2] == [record(line) for line in (*earlier, wait)]
        ordinary_note(status, path, "Still waiting")
        assert status["tasks"][0]["status"] == "blocked" and status["blockers"][0]["status"] == "open"
        assert_never_dispatches(config, path)
        # The owner's note is a second open item; deciding it does not decide the wait.
        note = status["tasks"][0]["last_task_event"]
        orchestrator_note(status, path, "Note seen", event_id=note["event_id"], event_version=note["event_version"])
        assert status["blockers"][0]["status"] == "open"
        assert_never_dispatches(config, path)
        assert_settles_and_dispatches_once(config, path, decision)

    rotate_activity_log(config, path, rotator, limit=10**9)
    live, archived, raw = activity_evidence(path)
    assert (archived, raw) == ([record(line) for line in earlier], [record(line) for line in (*earlier, wait)])
    assert live.count(record(wait)) == 1
    rotate_past_late_records(config, path)
    _live, archived, raw = activity_evidence(path)
    assert (archived.count(record(wait)), raw) == (1, [])


@pytest.mark.parametrize("writer_open", [True, False])
@pytest.mark.parametrize("rotator", ROTATORS)
def test_role_change_logged_late_to_a_rotated_log_keeps_the_wait(board, rotator, writer_open):
    """Evidence against a decision counts from the moment it is written, archived or not."""
    config, status, path = board
    log_path = activity_log_path(path)
    seed_assigned_card(config, status, path)
    with log_path.open("a", encoding="utf-8") as opened_before:
        rotate_activity_log(config, path, rotator)
        with clock("2026-12-27T21:26:29Z"):
            decision = native_blocker(status, path, "Engineering wait", versioned=False)
        task = status["tasks"][0]
        opened_before.write(json.dumps({
            "ts": "2026-12-27T21:30:00Z", "agent": "Supervisor", "type": "task_assignment_integrity_repaired",
            "task_id": task["id"], "message": "Reassigned review and back",
        }) + "\n")
        opened_before.flush()
        if not writer_open:
            opened_before.close()
            rotate_activity_log(config, path, rotator, limit=10**9)
        assert_refused_without_change(status, path, decision, "Cannot decide legacy blocker")
        assert_never_dispatches(config, path)


def native_assign(status, path, reviewer, at):
    with (clock(at), mock.patch.object(ai_status, "current_actor_validated", return_value="Orchestrator"),
          mock.patch.object(ai_status, "LOG_FILE", activity_log_path(path))):
        ai_status.command_assign(status, ["AUTHORITY-001", "Codex", reviewer])
    save(path, status)


def seed_late_wait(config, status, path, rotator, *, also_in=None):
    """The wait's record reaches the log through a file opened before a rotation; optionally a second one exists."""
    log_path = activity_log_path(path)
    seed_assigned_card(config, status, path)
    with clock("2026-12-27T21:26:29Z"):
        decision = native_blocker(status, path, "Engineering wait", versioned=False)
    *earlier, wait = log_path.read_bytes().splitlines(keepends=True)
    log_path.write_bytes(b"".join(earlier) + (twin_of(wait) if also_in == "rotated part" else b""))
    with log_path.open("ab") as opened_before:
        rotate_activity_log(config, path, rotator)
        opened_before.write(wait)
    if also_in == "live log":
        with log_path.open("ab") as older_release:
            older_release.write(twin_of(wait))
    return decision


@pytest.mark.parametrize("rotated_since", [False, True])
@pytest.mark.parametrize("rotator", ROTATORS)
@pytest.mark.parametrize("change", [
    "reviewer moved in the same second", "reviewer moved and back later", "also in live log", "also in rotated part", None,
])
def test_late_wait_is_decided_only_while_everything_after_it_is_readable(board, change, rotator, rotated_since):
    """Two files say nothing about each other's order, and a further rotation takes away what came after the wait."""
    config, status, path = board
    add_third_agent(config)
    decision = seed_late_wait(
        config, status, path, rotator, also_in=change.removeprefix("also in ") if change and "also" in change else None)
    if change == "reviewer moved in the same second":
        native_assign(status, path, "Antigravity", "2026-12-27T21:26:29Z")
    elif change == "reviewer moved and back later":
        native_assign(status, path, "Antigravity", "2026-12-27T21:27:00Z")
        native_assign(status, path, "Claude", "2026-12-27T21:28:00Z")
    if rotated_since:
        common.append_jsonl(activity_log_path(path), OTHER_CARD)
        rotate_activity_log(config, path, "supervisor")
    if change is None and not rotated_since:
        assert_settles_and_dispatches_once(config, path, decision)
    else:
        assert_refused_without_change(status, path, decision, "Cannot decide legacy blocker")
        assert_never_dispatches(config, path)


RETAINED = {
    # An older record of another card says nothing: `ts` is taken before the wait for the log.
    "its twin was rotated away": ["wait", "other", "wait"],
    "nothing shows whether it had one": ["other", "wait"],
}


@pytest.mark.parametrize("rows", RETAINED.values(), ids=RETAINED)
def test_wait_retained_by_a_later_rotation_stays_undecided(board, rows):
    """Order and timestamps of what a rotation kept do not tell what it took away."""
    config, status, path = board
    log_path = activity_log_path(path)
    seed_assigned_card(config, status, path)
    with clock("2026-12-27T21:26:29Z"):
        decision = native_blocker(status, path, "Engineering wait", versioned=False)
    *earlier, wait = log_path.read_bytes().splitlines(keepends=True)
    other = json.dumps({**OTHER_CARD, "ts": "2026-12-27T21:26:28Z"}).encode() + b"\n"
    log_path.write_bytes(b"".join([*earlier, *({"wait": wait, "other": other}[row] for row in rows)]))
    rotate_activity_log(config, path, "cli_2")
    live, archived, _raw = activity_evidence(path)
    assert live == [record(other), record(wait)]
    assert archived.count(record(wait)) == rows.count("wait")
    assert_refused_without_change(status, path, decision, "archived since")
    assert_never_dispatches(config, path)


@pytest.mark.parametrize("in_between", ["an earlier twin", "reviewer moved and back"])
@pytest.mark.parametrize("rotator", ROTATORS)
def test_late_wait_after_two_rotations_stays_undecided(board, rotator, in_between):
    """What the first of the two took is not in the file that the wait reached late, nor in the live log."""
    config, status, path = board
    add_third_agent(config)
    log_path = activity_log_path(path)
    seed_assigned_card(config, status, path)
    with clock("2026-12-27T21:26:29Z"):
        decision = native_blocker(status, path, "Engineering wait", versioned=False)
    *earlier, wait = log_path.read_bytes().splitlines(keepends=True)
    if in_between == "reviewer moved and back":
        log_path.write_bytes(b"".join(earlier))
        native_assign(status, path, "Antigravity", "2026-12-27T21:27:00Z")
        native_assign(status, path, "Claude", "2026-12-27T21:28:00Z")
    rotate_activity_log(config, path, rotator)
    common.append_jsonl(log_path, OTHER_CARD)
    common.append_jsonl(log_path, OTHER_CARD)
    with log_path.open("ab") as opened_before:
        rotate_activity_log(config, path, rotator)
        opened_before.write(wait)
    assert activity_evidence(path)[0].count(record(wait)) == 1
    assert_refused_without_change(status, path, decision, "archived since")
    assert_never_dispatches(config, path)


INDEPENDENT_HANDOFFS = [
    ("Human/Ops", {}), ("Human/Security", {}), ("human/security", {}),
    *((worker, {gate: True}) for worker in ("Codex", "Claude", "Antigravity")
      for gate in ("production_gate", "requires_human_approval")),
]


@pytest.mark.parametrize("to,gate", INDEPENDENT_HANDOFFS)
@pytest.mark.parametrize("versioned", [False, True])
def test_engineering_decision_keeps_an_independent_handoff_open(board, versioned, to, gate):
    """The recipient or a gate of its own makes it somebody else's to settle; no board sync closes it either."""
    config, status, path = board
    add_third_agent(config)
    seed_assigned_card(config, status, path)
    with clock("2026-12-27T21:26:29Z"):
        decision = native_blocker(status, path, "Engineering wait", versioned=versioned)
    status["handoffs"].append({
        "task_id": "AUTHORITY-001", "from": "Codex", "to": to, "status": "pending", "message": "Sign-off",
        "created_at": "2026-12-27T21:00:00Z", **gate})
    handoff = deepcopy(status["handoffs"][-1])
    save(path, status)
    orchestrator_note(status, path, "Exact decision", **decision)
    task = status["tasks"][0]
    assert status["blockers"][0]["status"] == "resolved"
    assert (task["status"], task["waiting_for"]) == ("blocked", to)
    for card_status in ("blocked", "in_progress", "review", "review_approved", "todo"):
        synced = deepcopy(status)
        synced["tasks"][0]["status"] = card_status
        ai_status.normalize_handoffs(synced)
        assert synced["handoffs"][0] == handoff, card_status
        assert ai_status.task_unresolved_board_obligation_reason(synced["tasks"][0], state=synced), card_status
    # Nor does a card that is in progress already start while the handoff is open.
    for card_status in ("blocked", "in_progress"):
        task["status"] = card_status
        save(path, status)
        assert_never_dispatches(config, path)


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


@pytest.mark.parametrize("padded_id", [" AUTHORITY-001 ", "AUTHORITY-001 ", "\tAUTHORITY-001"])
@pytest.mark.parametrize("misplaced", ["blocker", "record", "both"])
def test_wait_of_a_card_whose_id_differs_by_blanks_is_not_borrowed(board, padded_id, misplaced):
    """`T` and ` T ` are two cards; neither the board row nor the record of one decides the other."""
    config, status, path = board
    log_path = activity_log_path(path)
    seed_assigned_card(config, status, path)
    with clock("2026-12-27T21:26:29Z"):
        decision = native_blocker(status, path, "Engineering wait", versioned=False)
    status["tasks"].append({**deepcopy(status["tasks"][0]), "id": padded_id})
    if misplaced != "record":
        status["blockers"][0]["task_id"] = padded_id
    if misplaced != "blocker":
        *earlier, wait = log_path.read_bytes().splitlines(keepends=True)
        log_path.write_bytes(b"".join(earlier) + json.dumps({**json.loads(wait), "task_id": padded_id}).encode() + b"\n")
    save(path, status)
    assert_refused_without_change(status, path, decision, "Cannot decide legacy blocker|Unknown event reference")
    before = path.read_bytes()
    with (mock.patch.object(ai_status, "current_actor_validated", return_value="Orchestrator"),
          mock.patch.object(ai_status, "LOG_FILE", log_path), pytest.raises(SystemExit)):
        ai_status.command_note(status, [padded_id, "Refused decision", f"--legacy-event-id={decision['legacy_event_id']}"])
    assert path.read_bytes() == before
    assert_never_dispatches(config, path)


def log_row(path, **row):
    with activity_log_path(path).open("ab") as log:
        log.write(json.dumps(row).encode() + b"\n")


@pytest.mark.parametrize("card", [" AUTHORITY-001 ", "AUTHORITY-001 ", "OTHER-1", None])
def test_role_record_of_a_card_whose_id_differs_by_blanks_proves_nothing(board, card):
    """What the other card's reviewer was says nothing about who reviewed this one when it was blocked."""
    config, status, path = board
    add_third_agent(config)
    seed_assigned_card(config, status, path)
    native_assign(status, path, "Antigravity", "2026-12-27T21:00:00Z")
    if card:
        status["tasks"].append({**deepcopy(status["tasks"][0]), "id": card, "status": "todo", "non_dispatchable": True})
        log_row(path, ts="2026-12-27T21:25:29Z", agent="Orchestrator", type="task_reassigned", task_id=card, message="Moved",
                from_owner="Codex", to_owner="Codex", from_reviewer="Antigravity", to_reviewer="Claude")
    with clock("2026-12-27T21:26:29Z"):
        decision = native_blocker(status, path, "Engineering wait", versioned=False)
    native_assign(status, path, "Claude", "2026-12-28T09:00:00Z")
    assert_refused_without_change(status, path, decision, "roles changed after the original")
    assert_never_dispatches(config, path)


@pytest.mark.parametrize("message", ["Engineering wait", "Another wait"])
@pytest.mark.parametrize("card", [" AUTHORITY-001 ", "AUTHORITY-001 "])
@pytest.mark.parametrize("obligation", ["blocker", "human handoff"])
def test_open_wait_of_a_card_whose_id_differs_by_blanks_stays_there(board, card, message, obligation):
    """Both cards are blocked, each with its own record; deciding one resumes that one and leaves the other alone."""
    config, status, path = board
    seed_assigned_card(config, status, path)
    with clock("2026-12-27T21:26:29Z"):
        decision = native_blocker(status, path, "Engineering wait", versioned=False)
    status["tasks"].append({**deepcopy(status["tasks"][0]), "id": card})
    if obligation == "blocker":
        status["blockers"].append({**status["blockers"][0], "task_id": card, "message": message})
        log_row(path, ts="2026-12-27T21:26:29Z", agent="Codex", type="blocker", task_id=card,
                message=f"Blocked on Orchestrator: {message}")
    else:
        status["handoffs"].append({"task_id": card, "from": "Codex", "to": "Human/Ops", "status": "pending", "message": message})
    save(path, status)
    others = deepcopy((status["tasks"][1], status["blockers"][1:], status["handoffs"]))
    assert_settles_and_dispatches_once(config, path, decision)
    latest = json.loads(path.read_text())
    assert (latest["tasks"][1], latest["blockers"][1:], latest["handoffs"]) == others


def on_card(status, path, card, command, *args, actor="Codex", at="2026-12-27T21:26:29Z"):
    """One native command about the card with exactly this id."""
    with (clock(at), mock.patch.object(ai_status, "current_actor_validated", return_value=actor),
          mock.patch.object(ai_status, "LOG_FILE", activity_log_path(path))):
        command(status, [card, *args])
    save(path, status)


def unversioned_wait(status, path, card, actor="Codex"):
    """The owner's engineering wait on one card, in the shape it had before events; returns its exact decision flag."""
    on_card(status, path, card, ai_status.command_blocker, "Engineering wait", "Orchestrator", actor=actor)
    blocker = status["blockers"][-1]
    *earlier, wait = [json.loads(line) for line in common.read_jsonl_lines(activity_log_path(path))]
    for record_ in (blocker, wait):
        for field in ("event_schema_version", "event_id", "event_version"):
            record_.pop(field)
    activity_log_path(path).write_text("".join(json.dumps(row) + "\n" for row in (*earlier, wait)))
    save(path, status)
    return "--legacy-event-id=" + ai_status._legacy_native_blocker_ref(card, blocker)[1]


@pytest.mark.parametrize("note_on", ["the other card", "the decided card"])
@pytest.mark.parametrize("blank_first", [True, False])
@pytest.mark.parametrize("card,other", [("AUTHORITY-001", " AUTHORITY-001 "), (" AUTHORITY-001 ", "AUTHORITY-001"),
                                        ("AUTHORITY-001 ", "AUTHORITY-001"), ("AUTHORITY-001", "OTHER-2")])
def test_cards_whose_ids_differ_by_blanks_are_decided_and_handed_over_apart(board, card, other, blank_first, note_on):
    """Decision, brief, handover, reload and dispatch keep the id as written; neither card gets anything of the other."""
    config, status, path = board
    seed_assigned_card(config, status, path)
    rows = [{**deepcopy(status["tasks"][0]), "id": each, "title": f"card <{each}>", "branch": branch}
            for each, branch in ((card, "task/one"), (other, "task/two"))]
    status["tasks"] = sorted(rows, key=lambda row: (row["id"] != row["id"].strip()) != blank_first)
    index = [row["id"] for row in status["tasks"]].index(other)
    save(path, status)
    runtime = {"workers": {}, "queue": {"events": {}}}
    decisions = []
    if note_on == "the decided card":
        on_card(status, path, card, ai_status.command_note, "Which way?")
        note = status["tasks"][1 - index]["note_history"][-1]
        decisions = [[f"--event-id={note['event_id']}", f"--event-version={note['event_version']}"]]
        status["tasks"][index]["non_dispatchable"] = True
    decisions.insert(0, [unversioned_wait(status, path, card)])
    if note_on == "the other card":
        on_card(status, path, other, ai_status.command_note, "Which way?")
    before = deepcopy(status["tasks"][index])
    for flags in decisions:
        assert status["tasks"][1 - index]["status"] == "blocked"
        on_card(status, path, card, ai_status.command_note, "Exact decision", *flags, actor="Orchestrator")
    assert status["tasks"][1 - index]["status"] == "in_progress"
    assert status["tasks"][index] == before
    with dispatch_boundary(config, mock_churn=False) as (events, _audit, _launch):
        for _ in range(3):
            dispatch(config, state=runtime)
        queued = supervisor.load_event_queue(config)
    status = json.loads(path.read_text())
    assert [(event["task_id"], event["metadata"]["task"]["id"]) for event in queued] == [(card, card)]
    assert [event["task_id"] for event in events] == [card]
    brief = common.generate_task_brief_content(config, card)[0]
    assert f"card <{card}>" in brief and f"card <{other}>" not in brief
    assert common.task_brief_path(card) != common.task_brief_path(other)
    decided, untouched = status["tasks"][1 - index], status["tasks"][index]
    assert (decided["status"], decided["review_churn_decision_event"]["task_id"]) == ("in_progress", card)
    assert [row["task_id"] for row in status["blockers"] if row["status"] == "open"] == (
        [other] if note_on == "the other card" else [])
    if note_on == "the other card":  # Its own note is handed over with its own event, once.
        handed = untouched["review_churn_decision_event"]
        assert (untouched["status"], handed["task_id"], handed["event_id"]) == (
            "blocked", other, before["note_history"][-1]["event_id"])
        assert [(row["task_id"], row["to"]) for row in status["handoffs"]] == [(other, "Orchestrator")]
    else:
        assert (untouched, status["handoffs"]) == (before, [])


TWINS = [("AUTHORITY-001", " AUTHORITY-001 "), (" AUTHORITY-001 ", "AUTHORITY-001"), ("AUTHORITY-001", "OTHER-2")]


@pytest.mark.parametrize("rule_for", ["the decided card", "the other card", None])
@pytest.mark.parametrize("other_first", [True, False])
@pytest.mark.parametrize("card,other", TWINS)
def test_the_request_has_the_candidate_and_the_rule_of_its_own_card(board, monkeypatch, card, other, other_first, rule_for):
    """From the wait to the provider process: two cards that differ by blanks never lend each other a head or a rule."""
    config, status, path = board
    heads = {card: "a" * 40, other: "b" * 40}
    rule_id = {"the decided card": card, "the other card": other}.get(rule_for, "").strip()  # A rule has no blanks.
    policy = {}
    if rule_for:  # Only `spare` may own the card that this rule names.
        policy = {
            "unclassified_owned_work": "allow",
            "rules": [{"roles": ["owner"], "providers": ["codex"], "agent_ids": ["spare"], "task_ids": [rule_id]}]}
        config["providers"]["codex"] = {"delivery_mode": "codex"}
    config["worker_reassignment"] = {"enabled": True, "owner_fallbacks": {"AlphaWriter": ["BetaWriter"]}}
    with named_fleet(board, monkeypatch, owner="healthy", spare="healthy") as (events, adapter, tick, _runtime):
        task = status["tasks"][0]
        task["status"] = "in_progress"
        rows = [{**deepcopy(task), "id": card, "branch": "task/one"},
                {**deepcopy(task), "id": other, "branch": "task/two", "non_dispatchable": True}]
        status["tasks"] = rows[::-1] if other_first else rows
        save(path, status)
        on_card(status, path, card, ai_status.command_note, "Which way?", actor="AlphaWriter")
        note = next(row for row in status["tasks"] if row["id"] == card)["note_history"][-1]
        wait = unversioned_wait(status, path, card, actor="AlphaWriter")
        for flags in ([wait], [f"--event-id={note['event_id']}", f"--event-version={note['event_version']}"]):
            on_card(status, path, card, ai_status.command_note, "Exact decision", *flags, actor="Orchestrator")
        untouched = deepcopy(next(row for row in status["tasks"] if row["id"] == other))
        if policy:  # Set after the decision, which would not resume a card whose owner it does not permit.
            config["ready_dispatcher"][dispatch_policy.ROLE_PROVIDER_POLICY_KEY] = policy
        # Undone before the stand-ins of the boundary: `monkeypatch` would put theirs back after them, for every later test.
        with mock.patch.object(supervisor, "resolve_task_progress_head", heads.get):
            for _ in range(3):
                tick("writer", "spare")
    latest = {row["id"]: row for row in json.loads(path.read_text())["tasks"]}
    named = rule_id == card
    assert (latest[card]["owner"], latest[other]) == ("BetaWriter" if named else "AlphaWriter", untouched)
    (request,) = adapter.requests
    described = request.metadata["task"]
    assert (request.task_id, described["id"], described["head"]) == (card, card, heads[card])
    assert request.agent_id == ("spare" if named else "writer")
    assert len(events) == 1


def with_status_command(path):
    """The launcher that the Supervisor starts after a delivery, running this checkout's own command in its own process."""
    launcher = path.parent / "scripts" / "ai-status.sh"
    launcher.parent.mkdir()
    launcher.write_text(f'#!/bin/sh\nexec "{sys.executable}" "{THIS_DIR.parent}/scripts/ai_status.py" "$@"\n')
    launcher.chmod(0o755)


@pytest.mark.parametrize("other_first", [True, False])
@pytest.mark.parametrize("card,other", TWINS)
def test_every_step_from_the_wait_to_the_repaired_review_keeps_the_card_it_is_about(board, monkeypatch, card, other, other_first):
    """Both cards may run. Decision, launch, its report to the board, progress and review repair each touch one card, once."""
    config, status, path = board
    path = path.with_name("ai-status.json")  # Where the command looks.
    config["paths"]["status_file"] = str(path)
    with_status_command(path)
    log_path = activity_log_path(path)
    owners = {card: "AlphaWriter", other: "TwinWriter"}  # Of one account, and each with a worker of its own.

    def rows(kind):
        entries = [json.loads(line) for line in common.read_jsonl_lines(log_path)]
        return [entry["task_id"] for entry in entries if entry.get("type") == kind]

    def cards():
        latest = json.loads(path.read_text())
        pending = [row["task_id"] for row in latest["handoffs"] if row["status"] == "pending"]
        return latest, {row["id"]: row for row in latest["tasks"]}, pending

    with named_fleet((config, status, path), monkeypatch, owner="healthy") as (events, adapter, tick, _runtime):
        config["account_pools"]["owner"]["max_concurrent"] = 2
        task = {**status["tasks"][0], "status": "in_progress"}
        both = [{**deepcopy(task), "id": each, "branch": branch, "owner": owners[each]} for each, branch in ((card, "task/one"), (other, "task/two"))]
        status["tasks"] = both[::-1] if other_first else both
        save(path, status)
        for decided in (card, other):  # One after the other, so that at each step the other one is there to be hit.
            wait = unversioned_wait(status, path, decided, actor=owners[decided])
            on_card(status, path, decided, ai_status.command_note, "Exact decision", wait, actor="Orchestrator")
        def send(state):
            state["handoffs"] += [
                {"task_id": each, "from": "Claude", "to": owners[each], "status": "pending", "message": "Go on",
                 "created_at": "2026-12-27T22:00:00Z"} for each in (card, other)]
            save(path, state)

        # The next native command closes what an owner in progress was sent, so only a card in `todo` can show a mix-up.
        next(row for row in status["tasks"] if row["id"] == other)["status"] = "todo"
        send(status)
        before = cards()[1]
        for count, started in enumerate((card, other), start=1):
            untouched = next(each for each in (card, other) if each != started)
            tick("writer" if started == card else "twin")
            assert [request.task_id for request in adapter.requests] == [card, other][:count]
            failed = [line for line in common.read_jsonl_lines(log_path) if "sync_failed" in line]
            assert rows("task_dispatch_synced") == [card, other][:count], failed
            _latest, now, pending = cards()
            assert now[started]["status"] == "in_progress"
            assert now[started]["next"] == (
                f"Supervisor re-dispatched {started}; task remains in progress." if started == card
                else f"Supervisor auto-started {started} after successful dispatch.")
            if count == 1:
                assert now[untouched] == before[untouched]
                assert pending == [untouched], "each launch settles its own handoff"
            else:
                assert pending == []
        for _ in range(3):
            tick("writer", "twin")
        assert len(events) == len(adapter.requests) == 2
    at = "2026-12-27T23:00:00Z"
    latest = json.loads(path.read_text())
    send(latest)
    for count, each in enumerate((card, other), start=1):  # In one second, so no time tells the two apart.
        on_card(latest, path, each, ai_status.command_progress, f"Report {count}", actor=owners[each], at=at)
        _latest, now, pending = cards()
        assert (now[each]["next"], now[each]["last_update"]) == (f"Report {count}", at)
        assert pending == [card, other][count:]
    for row in latest["tasks"]:
        row["status"] = "review"  # Without a submission, both have to go back to their owner.
    send(latest)
    with clock("2026-12-27T23:30:00Z"), mock.patch.object(supervisor, "sync_status_pipeline", return_value=True):
        for _ in range(2):
            supervisor.repair_unsubmitted_review_tasks(config, json.loads(path.read_text()))
    _latest, now, pending = cards()
    assert ({row["status"] for row in now.values()}, pending) == ({"in_progress"}, [])
    assert sorted(rows("review_submission_repaired")) == sorted((card, other))
    assert (now[card]["branch"], now[other]["branch"]) == ("task/one", "task/two")


def recorded_branch(task, branch):
    task.pop("branch", None)
    return {**task, **({"branch": branch} if branch else {})}


@pytest.mark.parametrize("prefix", [None, "work/"])
@pytest.mark.parametrize("other_first", [True, False])
@pytest.mark.parametrize("blank,plain,started", [  # The branch that each of the two cards records.
    ("task/AUTHORITY-001-clean", "task/AUTHORITY-001", ["plain", "blank"]), ("task/AUTHORITY-001-clean", None, ["plain", "blank"]),
    (None, "task/AUTHORITY-001", ["plain"]), (None, None, ["plain"]), (None, "task/elsewhere", ["plain"]),
    ("task/AUTHORITY-001", None, ["plain"]), ("task/same", "task/same", ["plain"]), ("task/bad name", None, ["plain"]),
])
def test_a_card_whose_id_has_blanks_is_worked_on_only_in_a_branch_of_its_own(
    board, monkeypatch, blank, plain, started, other_first, prefix,
):
    """Git and a worktree cannot be named by the blanks, so without a branch the id would name the other card's."""
    config, status, path = board
    if prefix:  # What a card without a recorded branch gets is what its worktree is made for.
        config["branch_workflow"] = {"task_branch_prefix": prefix}
        blank, plain = (branch and branch.replace("task/", prefix) for branch in (blank, plain))
    cards = {"blank": " AUTHORITY-001 ", "plain": "AUTHORITY-001"}
    with named_fleet(board, monkeypatch, owner="healthy") as (events, adapter, tick, runtime):
        config["account_pools"]["owner"]["max_concurrent"] = 2
        task = {**status["tasks"][0], "status": "in_progress"}
        rows = [recorded_branch({**task, "id": cards["blank"]}, blank),
                recorded_branch({**task, "id": cards["plain"], "owner": "TwinWriter"}, plain)]
        status["tasks"] = rows[::-1] if other_first else rows
        save(path, status)
        for _ in range(3):
            tick("writer", "twin")
    assert {request.task_id for request in adapter.requests} == {cards[name] for name in started}
    assert len(adapter.requests) == len(events) == len(started)
    derived = f"{prefix or 'task/'}AUTHORITY-001"
    for request in adapter.requests:  # And its worker is told so.
        assert f"`{(blank if request.task_id == cards['blank'] else plain) or derived}`" in request.message
    if "blank" not in started:  # Nor does it answer for the other card anywhere else.
        assert next(row for row in json.loads(path.read_text())["tasks"] if row["id"] == cards["blank"]) == rows[0]


@pytest.mark.parametrize("other_first", [True, False])
@pytest.mark.parametrize("moved,submitted,gate", [
    (None, "task/AUTHORITY-001-clean", None),  # Complete: the other card has no part in it.
    (None, None, None), (None, "task/AUTHORITY-001", None), ("blank", None, "human"), ("plain", "task/AUTHORITY-001-clean", None),
    ("both", "task/AUTHORITY-001-clean", None),
])
def test_repairing_the_review_of_one_card_settles_no_handoff_of_its_twin(board, moved, submitted, gate, other_first):
    """Exact pull request, base, commit and branch are the card's own, and so is the handoff, also in the same second."""
    config, status, path = board
    submission = {"pr_number": 7, "base_branch": "dev", "remote_sha": "a" * 40, "source_head": "a" * 40}
    task = {**status["tasks"][0], "status": "review", "waiting_for": None, "last_update": "2026-12-27T20:00:00Z"}
    blank = recorded_branch({**task, "id": " AUTHORITY-001 "}, submitted)
    blank["review_submission"] = {**submission, "branch": submitted or "task/AUTHORITY-001"}
    plain = recorded_branch({**task, "id": "AUTHORITY-001"}, "task/AUTHORITY-001")
    if moved not in {"plain", "both"}:
        plain["review_submission"] = {**submission, "branch": "task/AUTHORITY-001"}
    if moved == "both":
        del blank["review_submission"]["remote_sha"]
    if gate:
        blank["human_required_roles"] = ["Ops"]
    status["tasks"] = [plain, blank] if other_first else [blank, plain]
    status["handoffs"] = [
        {"task_id": row["id"], "from": "Codex", "to": "Claude", "status": "pending", "message": "Review",
         "created_at": "2026-12-27T20:00:00Z"} for row in (blank, plain)]
    save(path, status)
    before = {row["id"]: deepcopy(row) for row in status["tasks"]}
    with clock("2026-12-27T21:26:29Z"), mock.patch.object(supervisor, "sync_status_pipeline", return_value=True):
        for _ in range(3):
            supervisor.repair_unsubmitted_review_tasks(config, json.loads(path.read_text()))
    latest = json.loads(path.read_text())
    ids = {"blank": blank["id"], "plain": plain["id"]}
    changed = {row["id"] for row in latest["tasks"] if row != before[row["id"]]}
    assert changed == (set(ids.values()) if moved == "both" else {ids[moved]} if moved else set())
    log_path = activity_log_path(path)
    repairs = [json.loads(line) for line in common.read_jsonl_lines(log_path)] if log_path.exists() else []
    assert sorted(row["task_id"] for row in repairs if row["type"] == "review_submission_repaired") == sorted(changed)
    assert {row["task_id"] for row in latest["handoffs"] if row["status"] != "pending"} == changed


def reassign_reviewer(config, path, reviewer, at):
    """The Supervisor's own board write, with the event and the handoff it leaves; its log record is up to the caller."""
    receipt = {}
    with clock(at), mock.patch.object(supervisor, "sync_status_pipeline", return_value=True):
        assert supervisor.persist_task_reassignment(
            config, task_id="AUTHORITY-001", new_owner="Codex", new_reviewer=reviewer, message=f"Reviewer is {reviewer}",
            handoff_to=reviewer, handoff_from="Antigravity", assignment_event_receipt=receipt)
    return json.loads(path.read_text()), receipt


@pytest.mark.parametrize("rotated", ["after the assign", "before the event", None])
@pytest.mark.parametrize("record_of_the_change", ["event on the board", "logged late without an event"])
@pytest.mark.parametrize("handed_back", [True, False])
def test_later_assignment_says_whose_card_it_was_when_it_was_blocked(board, rotated, record_of_the_change, handed_back):
    """Moved to Claude, perhaps back to Antigravity, blocked, assigned to Claude: whose card was it when it was blocked?"""
    config, status, path = board
    add_third_agent(config)
    seed_assigned_card(config, status, path)
    log_path = activity_log_path(path)
    native_assign(status, path, "Antigravity", "2026-12-27T21:00:00Z")
    if rotated == "before the event":
        rotate_away(log_path)
    status, receipt = reassign_reviewer(config, path, "Claude", "2026-12-27T21:20:00Z")
    late = {"agent": "Orchestrator", "type": "task_reassigned", "task_id": "AUTHORITY-001", "message": "Reviewer is Claude",
            "from_owner": "Codex", "to_owner": "Codex", "from_reviewer": "Antigravity", "to_reviewer": "Claude"}
    with_event = record_of_the_change == "event on the board"
    if with_event:
        log_row(path, ts="2026-12-27T21:20:00Z", **late, **receipt)
    else:  # The scheduler of an older release: no event, and its record can follow whatever happened since.
        for holder in (status["tasks"][0], *status["handoffs"]):
            for field in ("assignment_event", "role_change_event"):
                holder.pop(field, None)
        save(path, status)
    if handed_back:
        native_assign(status, path, "Antigravity", "2026-12-27T21:21:00Z")
        assert not with_event or status["handoffs"][-1]["superseded_by_assignment"]["replaced_by"] == "Antigravity"
    if rotated == "after the assign":
        rotate_away(log_path)
        date_archives(path.parent, datetime(2026, 12, 27, 21, 22, tzinfo=UTC))
    if not with_event:
        log_row(path, ts="2026-12-27T21:25:29Z", **late)
    with clock("2026-12-27T21:26:29Z"):
        decision = native_blocker(status, path, "Engineering wait", versioned=False)
    native_assign(status, path, "Claude", "2026-12-27T21:30:00Z")
    if not handed_back:  # The last assignment found Claude on the board, whatever is archived by now.
        assert_settles_and_dispatches_once(config, path, decision)
    else:
        assert_refused_without_change(status, path, decision, "roles")
        assert_never_dispatches(config, path)


def interrupted_assign(status, path, reviewer, at):
    """`assign` logs its record and then dies on the board write, as the real save does it; returns the reloaded board."""
    unsaved = deepcopy(status)
    with (clock(at), mock.patch.object(ai_status, "current_actor_validated", return_value="Orchestrator"),
          mock.patch.object(ai_status, "LOG_FILE", activity_log_path(path)), mock.patch.object(ai_status, "STATUS_FILE", path),
          mock.patch.object(ai_status.os, "replace", side_effect=OSError("disk")), pytest.raises(OSError, match="disk")):
        ai_status.command_assign(unsaved, ["AUTHORITY-001", "Codex", reviewer])
        ai_status.save_state(unsaved)
    assert json.loads(path.read_text()) == status
    return json.loads(path.read_text())


@pytest.mark.parametrize("given_back", [True, False])
@pytest.mark.parametrize("saved", [True, False])
@pytest.mark.parametrize("record_of_the_assign", ["with its event", "as an earlier release logs it"])
def test_assignment_that_was_logged_but_not_saved_proves_nothing(board, saved, given_back, record_of_the_assign):
    """Its record is written first; only the board, or what the next assignment found there, says that it happened."""
    config, status, path = board
    add_third_agent(config)
    seed_assigned_card(config, status, path)
    native_assign(status, path, "Antigravity", "2026-12-27T21:00:00Z")
    if saved:
        native_assign(status, path, "Claude", "2026-12-27T21:25:29Z")
    else:
        status = interrupted_assign(status, path, "Claude", "2026-12-27T21:25:29Z")
    if record_of_the_assign != "with its event":
        rows = [json.loads(line) for line in activity_log_path(path).read_text().splitlines()]
        activity_log_path(path).write_text("".join(
            json.dumps({key: value for key, value in row.items() if key != "assignment_event"}) + "\n" for row in rows))
    with clock("2026-12-27T21:26:29Z"):
        decision = native_blocker(status, path, "Engineering wait", versioned=False)
    if given_back:
        native_assign(status, path, "Claude", "2026-12-27T21:30:00Z")
    if saved or (not given_back and record_of_the_assign == "with its event"):
        assert_settles_and_dispatches_once(config, path, decision)
    else:
        assert_refused_without_change(status, path, decision, "roles changed after|no longer match")
        assert_never_dispatches(config, path)


@pytest.mark.parametrize("cut", [False, True], ids=["log kept", "log cut later"])
@pytest.mark.parametrize("dies", ["before the copy", "before the record", "before it is confirmed", None])
@pytest.mark.parametrize("entry", ["command", "supervisor"])
def test_a_role_change_whose_record_was_never_written_is_no_evidence(board, entry, dies, cut):
    """An older CLI has been here, so copies are read. One counts only if its append succeeded, and then for good."""
    config, status, path = board
    log_path = activity_log_path(path)
    add_third_agent(config)
    seed_assigned_card(config, status, path)
    older = log_path.read_bytes()
    with clock("2026-12-27T21:26:29Z"):
        decision = native_blocker(status, path, "Engineering wait", versioned=False)
    for copies in log_path.parent.rglob("*.appended"):
        copies.unlink()  # The helper has rewritten the wait as an earlier release stores it, and that one keeps no copies.
    archive = log_path.parent / "archive" / "logs" / "ai-activity-log.jsonl-2026-12-27T2010Z.gz"
    archive.parent.mkdir(parents=True, exist_ok=True)
    archive.write_bytes(gzip.compress(older))
    date_archives(log_path.parent)
    waited = log_path.read_bytes()

    real_copy = common._copy_append

    def copy(*args):
        if dies == "before the copy":
            raise OSError("disk")
        confirm = real_copy(*args)
        if dies == "before the record":
            raise OSError("disk")

        def interrupted():
            raise OSError("disk")

        return interrupted if dies else confirm

    change = {"type": "assign", "task_id": "AUTHORITY-001", "message": "Assigned AUTHORITY-001 to Codex with reviewer Antigravity"}

    def append():
        if entry == "command":
            with mock.patch.object(ai_status, "LOG_FILE", log_path):
                ai_status.append_log({"ts": "2026-12-27T21:30:00Z", "agent": "Orchestrator", **change})
        else:
            with clock("2026-12-27T21:30:00Z"):
                supervisor.write_activity_log(config, change)

    with mock.patch.object(common, "_copy_append", copy):
        if dies:
            with pytest.raises(OSError, match="disk"):
                append()
        else:
            append()
    written = dies in {None, "before it is confirmed"}  # The record itself is in the log.
    assert (log_path.read_bytes() != waited) is written
    if cut:  # An older CLI that had read the log before the record puts back what it had read.
        log_path.write_bytes(waited)
    known = [json.loads(line).get("message") for line in common.read_jsonl_lines(log_path)].count(change["message"])
    assert known == int(dies is None or (written and not cut)), "confirmed is never lost, unconfirmed is never made up"
    if known:
        assert_refused_without_change(status, path, decision, "roles changed after")
        assert_never_dispatches(config, path)
    else:
        assert_settles_and_dispatches_once(config, path, decision)


@pytest.mark.parametrize("given_back_by", ["this release", "an earlier release"])
@pytest.mark.parametrize("reviewer,proven", [("Claude", False), ("Antigravity", True)])
def test_repair_that_was_saved_but_never_logged_still_counts(board, reviewer, proven, given_back_by):
    """An earlier Supervisor moved the reviewer and died: no event and no record, only the board and its handoff."""
    config, status, path = board
    seed_assigned_card(config, status, path)

    class Died(Exception):
        pass

    def die():
        raise Died

    with clock("2026-12-27T21:20:00Z"), pytest.raises(Died):
        repair_reviewer(config, path, die)
    status = json.loads(path.read_text())
    assert status["tasks"][0]["reviewer"] == "Antigravity" and status["tasks"][0]["assignment_note"]
    for holder in (status["tasks"][0], *status["handoffs"]):
        for field in ("assignment_event", "role_change_event"):
            holder.pop(field, None)
    save(path, status)
    config["agents"]["claude"]["account_pool"] = "reviewer"
    with clock("2026-12-27T21:26:29Z"):
        decision = native_blocker(status, path, "Engineering wait", versioned=False)
    native_assign(status, path, reviewer, "2026-12-27T21:30:00Z")
    (sent,) = [item for item in status["handoffs"] if item["to"] == "Antigravity"]
    assert proven or (sent["resolved_at"], sent["superseded_by_assignment"]["replaced_by"]) == ("2026-12-27T21:30:00Z", "Claude")
    if given_back_by != "this release":
        *earlier, last = activity_log_path(path).read_text().splitlines()
        row = json.loads(last)
        assert row.pop("assignment_event")
        activity_log_path(path).write_text("\n".join([*earlier, json.dumps(row)]) + "\n")
        status["tasks"][0].pop("role_change_event", None)
        save(path, status)
        proven = False  # It does not say whom it replaced.
    if proven:
        assert_settles_and_dispatches_once(config, path, decision)
    else:
        assert_refused_without_change(status, path, decision, "roles changed after|gives a role to somebody else")
        assert_never_dispatches(config, path)


def new_card(status, path, at="2026-12-27T20:00:00Z"):
    """The card does not exist before `assign`, so nothing says that anybody had it earlier."""
    status.update(agents=[], tasks=[])
    native_assign(status, path, "Claude", at)
    status["tasks"][0].update(status="in_progress", priority="P1", branch="task/AUTHORITY-001")
    save(path, status)


def saved_by_an_earlier_supervisor(config, path, at):
    """Claude -> Antigravity is on the board, in the shape without events, and the process died before its log record."""
    earlier = json.loads(path.read_text())["tasks"][0]

    class Died(Exception):
        pass

    def die():
        raise Died

    with clock(at), pytest.raises(Died):
        repair_reviewer(config, path, die)
    status = json.loads(path.read_text())
    task, handoff = status["tasks"][0], status["handoffs"][-1]
    assert (task["reviewer"], handoff["to"], handoff["created_at"]) == ("Antigravity", "Antigravity", at)
    handoff.pop("assignment_event")
    for field in ("assignment_event", "role_change_event"):
        task.pop(field)
        if field in earlier:
            task[field] = earlier[field]
    config["agents"]["claude"]["account_pool"] = "reviewer"
    save(path, status)
    return status


def without_its_event(status, path):
    """The last assignment as an earlier release records it: no event in the log, and the board keeps the old one."""
    *earlier, last = [json.loads(line) for line in activity_log_path(path).read_text().splitlines()]
    assert last.pop("assignment_event")
    activity_log_path(path).write_text("".join(json.dumps(row) + "\n" for row in (*earlier, last)))


@pytest.mark.parametrize("last_assign", [None, "Antigravity", "Claude"])
@pytest.mark.parametrize("last_assign_by", ["this release", "an earlier release"])
@pytest.mark.parametrize("accepted", [True, False])
@pytest.mark.parametrize("round_trip", [True, False])
def test_the_newest_saved_handoff_says_who_reviewed_a_new_card(board, round_trip, accepted, last_assign_by, last_assign):
    """An older event does not outlive a newer change that has none, and a new card needs no event for that change to count."""
    config, status, path = board
    add_third_agent(config)
    new_card(status, path)
    if round_trip:
        native_assign(status, path, "Antigravity", "2026-12-27T21:00:00Z")
        native_assign(status, path, "Claude", "2026-12-27T21:10:00Z")
    status = saved_by_an_earlier_supervisor(config, path, "2026-12-27T21:20:00Z")
    if accepted:
        status["tasks"][0]["status"] = "review"
        on_card(status, path, "AUTHORITY-001", ai_status.command_re_review, "Taken over", actor="Antigravity",
                at="2026-12-27T21:25:00Z")
        assert [(row["status"], row.get("superseded_by_assignment")) for row in status["handoffs"]][:1] == [("done", None)]
        status["tasks"][0]["status"] = "in_progress"
        save(path, status)
    with clock("2026-12-27T21:26:29Z"):
        decision = native_blocker(status, path, "Engineering wait", versioned=False)
    if last_assign:
        change = deepcopy(status["tasks"][0].get("role_change_event"))
        native_assign(status, path, last_assign, "2026-12-27T21:30:00Z")
        if last_assign_by == "an earlier release":
            without_its_event(status, path)
            status["tasks"][0].pop("role_change_event", None)
            if change:
                status["tasks"][0]["role_change_event"] = change
            save(path, status)
    # A new card's `assign` leaves nothing on the board, so an assignment without an event cannot confirm its owner.
    proven = last_assign is None or (last_assign == "Antigravity" and (last_assign_by == "this release" or round_trip))
    if proven:
        assert_settles_and_dispatches_once(config, path, decision)
    else:
        assert_refused_without_change(status, path, decision, "roles")
        assert_never_dispatches(config, path)


@pytest.mark.parametrize("settled_at,proven", [("2026-12-27T21:21:00Z", False), (None, False), ("2026-12-27T21:19:00Z", True)])
def test_a_superseded_handoff_outdates_the_change_it_was_sent_for(board, settled_at, proven):
    """The board itself says that the role went to somebody else, even when no record of that is left anywhere."""
    config, status, path = board
    add_third_agent(config)
    seed_assigned_card(config, status, path)
    native_assign(status, path, "Antigravity", "2026-12-27T21:00:00Z")
    status, receipt = reassign_reviewer(config, path, "Claude", "2026-12-27T21:20:00Z")
    log_row(path, ts="2026-12-27T21:20:00Z", agent="Orchestrator", type="task_reassigned", task_id="AUTHORITY-001",
            message="Reviewer is Claude", **receipt)
    status["handoffs"][-1].update(status="done", superseded_by_assignment={
        "role": "reviewer", "replaced_by": "Antigravity", "by": "Orchestrator", "source": "role_transfer"})
    if settled_at:
        status["handoffs"][-1]["resolved_at"] = settled_at
    with clock("2026-12-27T21:26:29Z"):
        decision = native_blocker(status, path, "Engineering wait", versioned=False)
    native_assign(status, path, "Claude", "2026-12-27T21:30:00Z")
    if proven:
        assert_settles_and_dispatches_once(config, path, decision)
    else:
        assert_refused_without_change(status, path, decision, "gives a role to somebody else")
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


def test_role_change_archived_with_late_records_keeps_the_wait(board):
    """Late records that are archived by now could have moved a role; the wait that is still in the log cannot tell."""
    config, status, path = board
    log_path = activity_log_path(path)
    seed_assigned_card(config, status, path)
    with log_path.open("ab") as opened_before:
        rotate_activity_log(config, path, "cli_2")
        with clock("2026-12-27T21:26:29Z"):
            decision = native_blocker(status, path, "Engineering wait", versioned=False)
        opened_before.write(json.dumps({**OTHER_CARD, "message": "late"}).encode() + b"\n")
    rotate_activity_log(config, path, "cli_2")
    assert [row["type"] for row in activity_evidence(path)[0]] == ["assign", "blocker"]
    assert_refused_without_change(status, path, decision, "archived since")
    assert_never_dispatches(config, path)


@pytest.mark.parametrize("duplicated", [False, True])
@pytest.mark.parametrize("rotator", ROTATORS)
def test_wait_logged_after_an_older_supervisor_cut_into_a_rotation_stays_undecided(board, rotator, duplicated):
    """Every record is kept, but what the older Supervisor archived in between is no longer readable evidence."""
    config, status, path = board
    log_path = activity_log_path(path)
    seed_assigned_card(config, status, path)
    with clock("2026-12-27T21:26:29Z"):
        decision = native_blocker(status, path, "Engineering wait", versioned=False)
    *earlier, wait = log_path.read_bytes().splitlines(keepends=True)
    log_path.write_bytes(b"".join(earlier))
    exchange = common._exchange_names

    def cut_in(*names):
        moved = path.parent / "ai-activity-log.jsonl.rotating"
        archive = path.parent / common.ACTIVITY_LOG_ARCHIVE_SUBDIR / "ai-activity-log-20261227T212629Z.jsonl.gz"
        archive.parent.mkdir(parents=True, exist_ok=True)
        os.replace(log_path, moved)
        archive.write_bytes(gzip.compress(moved.read_bytes()))
        moved.unlink()
        with log_path.open("ab") as older_release:
            older_release.write(wait)
        exchange(*names)

    with log_path.open("ab") as opened_before, mock.patch.object(common, "_exchange_names", cut_in):
        rotate_activity_log(config, path, rotator)
        if duplicated:
            opened_before.write(twin_of(wait))
    assert activity_evidence(path)[0].count(record(wait)) == 1 + duplicated
    assert_refused_without_change(status, path, decision, "archived since")
    assert_never_dispatches(config, path)


class RecordingAdapter:
    """The provider process boundary: everything up to it is real."""

    def __init__(self):
        self.requests = []

    def deliver(self, request):
        self.requests.append(request)
        return DeliveryResult(
            ok=True, adapter="codex", mode="codex", target=request.agent_id, auto_delivered=True,
            manual_confirmation_required=False, run_id=f"run-{len(self.requests)}", pid=os.getppid(),
        )


@contextmanager
def named_fleet(board, monkeypatch, **pools):
    """Agents whose ids and names differ; only the workspace, launch guard and provider process are stand-ins.

    Yields the queued events, the adapter and one Supervisor tick for each of the given workers.
    """
    config, status, path = board
    for agent_id, name, pool in (("writer", "AlphaWriter", "owner"), ("twin", "TwinWriter", "owner"), ("spare", "BetaWriter", "spare")):
        config["agents"][agent_id] = {
            "id": agent_id, "display_name": name, "provider": "codex", "account_pool": pool, "adapter": "codex"}
    config["paths"]["state_file"] = str(path.parent / "state.json")
    config["account_pools"] = {name: {"state": state, "max_concurrent": 1} for name, state in pools.items()}
    cfg_path = path.with_name("config.json")
    cfg_path.write_text(json.dumps(config), encoding="utf-8")
    monkeypatch.setenv("ORCH_CONFIG_PATH", str(cfg_path))
    monkeypatch.setenv("PANTHEON_CONFIG_PATH", str(cfg_path))
    ai_status.clear_ai_status_caches()
    status["tasks"][0].update(owner="AlphaWriter", waiting_for=None, priority="P1", branch="task/AUTHORITY-001")
    runtime, adapter = {"workers": {}, "queue": {"events": {}}}, RecordingAdapter()

    def tick(*workers, consume=True, report=None):
        for worker in workers:
            dispatch(config, agent_id=worker, state=runtime, report=report)
            if consume:
                supervisor.process_queue(config, runtime, report or {}, agent_ids_override=[worker])

    with (
        dispatch_boundary(config, real_availability=True) as (events, _audit, launch),
        mock.patch.object(supervisor, "prepare_worker_workspace", return_value=(True, None)),
        mock.patch.object(supervisor, "launch_protection_refusal", return_value=None),
        mock.patch.object(supervisor, "build_adapter", return_value=adapter),
    ):
        launch.side_effect = START_WORKER
        yield events, adapter, tick, runtime


def test_an_excluded_name_that_two_agents_answer_to_excludes_both():
    agents = {
        "codex": {"id": "codex", "display_name": "MainWriter", "provider": "codex", "account_pool": "main"},
        "writer": {"id": "writer", "display_name": "Codex", "provider": "codex", "account_pool": "other"},
        "spare": {"id": "spare", "display_name": "SpareWriter", "provider": "codex", "account_pool": "spare"},
    }
    fleet = ["MainWriter", "SpareWriter"]
    with mock.patch.object(worker_failure_policy, "agent_auto_dispatch_block_reason", return_value=None):
        chosen = [
            worker_failure_policy.first_viable_agent({"agents": agents}, fleet, excluded, balance_load=False)
            for excluded in (set(), {"MainWriter"}, {"Codex"})
        ]
    assert chosen == ["MainWriter", "SpareWriter", "SpareWriter"]


def decided_wait(status, path):
    with clock("2026-12-27T21:26:29Z"):
        decision = native_blocker(status, path, "Display name wait", versioned=False, actor="AlphaWriter")
    orchestrator_note(status, path, "Exact decision", **decision)


@pytest.mark.parametrize("pool_state", ["paused", "exhausted"])
def test_display_name_owner_is_queued_and_consumed_once_by_its_own_agent(board, monkeypatch, pool_state):
    """Agent `writer` shown as `AlphaWriter`: queue, pool, provider and the limited worker all use `writer`."""
    config, status, path = board
    with named_fleet(board, monkeypatch, owner=pool_state, spare="paused") as (events, adapter, tick, runtime):
        decided_wait(status, path)
        for _ in range(3):
            tick("writer")
        assert (events, adapter.requests) == ([], []), "an unavailable pool takes nothing over"
        config["account_pools"]["owner"]["state"] = "healthy"
        tick("writer", consume=False)
        (queued,) = supervisor.load_event_queue(config)
        assert {key: queued[key] for key in ("target_agent", "target_display_name", "provider", "account_pool")} == {
            "target_agent": "writer", "target_display_name": "AlphaWriter", "provider": "codex", "account_pool": "owner"}
        assert supervisor.queued_quota_group_counts(config, runtime) == {"owner": 1}
        supervisor.process_queue(config, runtime, {}, agent_ids_override=["codex"])
        assert adapter.requests == [], "another worker leaves it alone"
        for _ in range(3):
            tick("writer")
    (request,) = adapter.requests
    assert (request.agent_id, request.provider, request.task_id) == ("writer", "codex", "AUTHORITY-001")
    assert "AI_NAME=AlphaWriter" in request.message
    (worker,) = runtime["workers"].values()
    assert (worker["agent_id"], worker["account_pool"], worker["status"]) == ("writer", "owner", "running")
    assert len(events) == 1


@pytest.mark.parametrize("pool_state", ["paused", "exhausted"])
def test_real_audit_moves_a_display_name_owner_off_its_unavailable_pool_once(board, monkeypatch, pool_state):
    """The assignment audit asks for the pool of `writer`, skips the twin in the same pool, and one successor starts."""
    config, status, path = board
    config["worker_reassignment"] = {
        "enabled": True, "owner_fallbacks": {"AlphaWriter": ["AlphaWriter", "TwinWriter", "BetaWriter"]}}
    with named_fleet(board, monkeypatch, owner=pool_state, spare="healthy") as (events, adapter, tick, _runtime):
        decided_wait(status, path)
        for _ in range(4):
            tick("writer", "twin", "spare")
    latest = json.loads(path.read_text())
    task = latest["tasks"][0]
    assert (task["owner"], task["reviewer"], task["branch"]) == ("BetaWriter", "Claude", "task/AUTHORITY-001")
    assert latest["blockers"][0]["status"] == "resolved"
    assert [(request.agent_id, request.task_id) for request in adapter.requests] == [("spare", "AUTHORITY-001")]
    assert len(events) == 1


@pytest.mark.parametrize("problem", ["shares the reviewer's pool", "paused at runtime", "cannot auto-deliver"])
def test_owner_is_not_replaced_by_somebody_the_audit_has_refused(board, monkeypatch, problem):
    """The dispatch pass runs both assignment repairs in turn; the second may not pick whom the first left out."""
    config, status, path = board
    config["worker_reassignment"] = {"enabled": True, "owner_fallbacks": {"AlphaWriter": ["BetaWriter"]}}
    with named_fleet(board, monkeypatch, owner="healthy", spare="healthy") as (events, adapter, tick, runtime):
        config["account_pools"]["reviewers"] = {"state": "healthy", "max_concurrent": 1}
        config["agents"]["claude"]["account_pool"] = "spare" if problem.startswith("shares") else "reviewers"
        config["agents"]["writer"]["enabled"] = False
        if problem == "paused at runtime":  # Known to this pass only; nothing has saved it yet.
            supervisor._account_pool_runtime_bucket(runtime)["spare"] = {
                "state": "paused", "effective_concurrency": 0, "reason": "quota"}
        # Known to this pass only as well: what the provider check of this tick reported.
        report = {"agent_adapters": {"spare": {"can_auto_deliver": problem != "cannot auto-deliver"}}}
        decided_wait(status, path)
        before = path.read_bytes()
        for _ in range(3):
            tick("writer", "spare", report=report)
        assert (json.loads(path.read_text())["tasks"][0]["owner"], path.read_bytes()) == ("AlphaWriter", before)
        assert (events, adapter.requests) == ([], [])
        config["agents"]["claude"]["account_pool"] = "reviewers"
        supervisor._account_pool_runtime_bucket(runtime).pop("spare", None)
        report["agent_adapters"]["spare"]["can_auto_deliver"] = True
        for _ in range(3):
            tick("writer", "spare", report=report)
    task = json.loads(path.read_text())["tasks"][0]
    assert (task["owner"], task["reviewer"], task["branch"]) == ("BetaWriter", "Claude", "task/AUTHORITY-001")
    assert [(request.agent_id, request.task_id) for request in adapter.requests] == [("spare", "AUTHORITY-001")]


@pytest.mark.parametrize("problem", [
    "slot disabled", "slot cannot auto-deliver", "slot record names another agent", "slot is in another pool",
    "slot runs another adapter", "slot id is empty", "successor id is empty", "slot provider bills another pool", None,
])
@pytest.mark.parametrize("entry", ["assignment audit", "mainline repair"])
def test_nobody_is_assigned_whose_only_slot_cannot_start_a_worker(board, monkeypatch, entry, problem):
    """Both repairs ask what the dispatcher asks next: is there a slot that this successor could start in now?"""
    config, status, path = board
    config["worker_reassignment"] = {"enabled": True, "owner_fallbacks": {"AlphaWriter": ["BetaWriter"]}}
    unused = {"assignment audit": "normalize_mainline_task_assignment", "mainline repair": "normalize_task_assignment_integrity"}
    with (
        named_fleet(board, monkeypatch, owner="healthy", spare="healthy") as (events, adapter, tick, _runtime),
        mock.patch.object(supervisor, unused[entry], return_value=False),
    ):
        config["agents"]["writer"]["enabled"] = False
        slot = config["agents"]["spare_slot"] = {
            "id": "spare_slot", "display_name": "spare_slot", "provider": "codex", "account_pool": "spare",
            "adapter": "codex", "dispatch_slot_for": "spare"}
        if problem == "slot provider bills another pool":  # Neither record names a pool; the providers do.
            slot["provider"] = "codex2"
            for record_ in (config["agents"]["spare"], slot):
                del record_["account_pool"]
            config["providers"].update(codex={"quota_group": "spare"}, codex2={"quota_group": "spare"})
        healthy = deepcopy((config["agents"], config["providers"]))
        slot.update({
            "slot disabled": {"enabled": False}, "slot record names another agent": {"id": "writer"},
            "slot is in another pool": {"account_pool": "owner"}, "slot id is empty": {"id": ""},
            "slot runs another adapter": {"provider": "claude", "adapter": "claude"},
        }.get(problem, {}))
        if problem == "successor id is empty":
            config["agents"]["spare"]["id"] = ""
        if problem == "slot provider bills another pool":
            config["providers"]["codex2"]["quota_group"] = "reviewer"
        report = {"agent_adapters": {
            "spare": {"can_auto_deliver": True}, "spare_slot": {"can_auto_deliver": problem != "slot cannot auto-deliver"}}}
        decided_wait(status, path)
        before = path.read_bytes()
        for _ in range(3 if problem else 0):
            tick("writer", "spare", report=report)
            assert path.read_bytes() == before
            assert (events, adapter.requests) == ([], [])
        config["agents"], config["providers"] = healthy
        report["agent_adapters"]["spare_slot"]["can_auto_deliver"] = True
        for _ in range(3):
            tick("writer", "spare", report=report)
    task = json.loads(path.read_text())["tasks"][0]
    assert (task["owner"], task["reviewer"], task["branch"]) == ("BetaWriter", "Claude", "task/AUTHORITY-001")
    assert [(request.agent_id, request.metadata["logical_agent_id"]) for request in adapter.requests] == [("spare_slot", "spare")]
    assert len(events) == 1


UNDECLARED_POOLS = {
    # What the providers of the agent and of its slot declare, and whether both runs are billed to one pool that
    # is not the reviewer's. An agent that declares none has the account of its slot.
    "only the slot, the reviewer's": ({}, {"quota_group": "reviewer"}, False),
    "only the slot, its own": ({}, {"quota_group": "codex2"}, True),
    "only the slot, that of the agent": ({}, {"quota_group": "codex"}, True),
    "only the agent": ({"quota_group": "spare"}, {}, False),
    "both the same": ({"quota_group": "spare"}, {"quota_group": "spare"}, True),
    "both, not the same": ({"quota_group": "codex"}, {"quota_group": "reviewer"}, False),
    "neither": ({}, {}, True),
}


@pytest.mark.parametrize("entries", ["assignment audit", "mainline repair", "both"])
@pytest.mark.parametrize("declared", UNDECLARED_POOLS)
def test_a_slot_is_billed_as_the_accounts_say_even_if_only_its_provider_names_a_pool(board, monkeypatch, declared, entries):
    """The repairs, the queue and the launch use the pool that the running worker is counted in."""
    config, status, path = board
    config["worker_reassignment"] = {"enabled": True, "owner_fallbacks": {"AlphaWriter": ["BetaWriter"]}}
    agent_provider, slot_provider, usable = UNDECLARED_POOLS[declared]
    with ExitStack() as stack:
        events, adapter, tick, runtime = stack.enter_context(
            named_fleet(board, monkeypatch, owner="healthy", spare="healthy", codex="healthy", codex2="healthy"))
        if entries != "both":
            unused = "normalize_mainline_task_assignment" if entries == "assignment audit" else "normalize_task_assignment_integrity"
            stack.enter_context(mock.patch.object(supervisor, unused, return_value=False))
        config["agents"]["writer"]["enabled"] = False
        config["agents"]["spare"].pop("account_pool")
        config["agents"]["spare_slot"] = {
            "id": "spare_slot", "display_name": "spare_slot", "provider": "codex2", "adapter": "codex", "dispatch_slot_for": "spare"}
        config["providers"].update(
            codex={"delivery_mode": "codex", **agent_provider}, codex2={"delivery_mode": "codex", **slot_provider})
        decided_wait(status, path)
        before = path.read_bytes()
        for _ in range(3):
            tick("writer", "spare")
        if usable:
            assert json.loads(path.read_text())["tasks"][0]["owner"] == "BetaWriter"
            (worker,) = runtime["workers"].values()
            assert worker["account_pool"] == supervisor.agent_quota_group_id(config, "spare")
            assert not worker_failure_policy.worker_slot_left_logical_pool(config, worker)
        else:
            assert path.read_bytes() == before
    assert len(events) == len(adapter.requests) == int(usable)


@pytest.mark.parametrize("drift", ["the slot's provider", "the agent's provider", None])
def test_a_pool_that_only_a_provider_names_can_change_after_the_wake_up_was_queued(board, monkeypatch, drift):
    config, status, path = board
    with named_fleet(board, monkeypatch) as (_events, adapter, tick, runtime):
        config["agents"]["writer"].pop("account_pool")
        config["agents"]["writer_slot"] = {
            "id": "writer_slot", "display_name": "writer_slot", "provider": "codex2", "adapter": "codex", "dispatch_slot_for": "writer"}
        config["providers"].update(codex={"delivery_mode": "codex"}, codex2={"delivery_mode": "codex", "quota_group": "codex"})
        decided_wait(status, path)
        tick("writer", consume=False)
        assert len(supervisor.load_event_queue(config)) == 1
        providers, before = deepcopy(config["providers"]), path.read_bytes()
        if drift:
            config["providers"]["codex2" if drift.startswith("the slot") else "codex"]["quota_group"] = "reviewer"
            for _ in range(3):
                supervisor.process_queue(config, runtime, {}, agent_ids_override=["writer"])
            assert (adapter.requests, runtime["workers"], path.read_bytes()) == ([], {}, before)
        config["providers"] = providers
        for _ in range(3):
            tick("writer")
    assert [request.agent_id for request in adapter.requests] == ["writer_slot"]


@pytest.mark.parametrize("entries", ["assignment audit", "mainline repair", "both"])
@pytest.mark.parametrize("named", ["codex-a", "codex_a"])
@pytest.mark.parametrize("registered,usable", [
    ({"codex-a": "reviewer"}, False), ({"codex-a": "reviewer", "codex_a": "spare"}, None), ({"codex-a": "spare"}, True)])
def test_two_providers_that_differ_by_spelling_are_two_accounts(board, monkeypatch, registered, usable, named, entries):
    """The request takes the provider as the record spells it; so do the account and the review independence."""
    config, status, path = board
    config["worker_reassignment"] = {"enabled": True, "owner_fallbacks": {"AlphaWriter": ["BetaWriter"]}}
    if usable is None:
        usable = registered[named] != "reviewer"
    with ExitStack() as stack:
        events, adapter, tick, runtime = stack.enter_context(named_fleet(board, monkeypatch, owner="healthy"))
        if entries != "both":
            unused = "normalize_mainline_task_assignment" if entries == "assignment audit" else "normalize_task_assignment_integrity"
            stack.enter_context(mock.patch.object(supervisor, unused, return_value=False))
        config["agents"]["writer"]["enabled"] = False
        del config["agents"]["spare"]["account_pool"]
        config["agents"]["spare"]["provider"] = named
        for provider, pool in registered.items():
            config["providers"][provider] = {"delivery_mode": "codex", "quota_group": pool}
        decided_wait(status, path)
        before = path.read_bytes()
        for _ in range(3):
            tick("writer", "spare")
        assert (path.read_bytes() == before) is not usable
    assert len(events) == len(adapter.requests) == int(usable)
    if usable:
        (request,), (worker,) = adapter.requests, runtime["workers"].values()
        assert request.provider == (named if named in registered else "codex-a")
        assert worker["account_pool"] == config["providers"][request.provider]["quota_group"] == "spare"


@pytest.mark.parametrize("fallbacks,reviewer", [([], "Claude"), (["BetaWriter"], "BetaWriter")])
def test_reviewer_is_only_replaced_from_the_reviewer_list(board, monkeypatch, fallbacks, reviewer):
    """An empty list is the operator's answer; the second repair may not look among the owners instead."""
    config, status, path = board
    config["worker_reassignment"] = {
        "enabled": True, "reviewer_fallbacks": {"Claude": fallbacks}, "owner_fallbacks": {"AlphaWriter": ["BetaWriter"]}}
    submission = {
        "submitted_by": "AlphaWriter", "source_authors": ["AlphaWriter"], "source_base": "b" * 40, "source_head": "a" * 40,
        "remote_sha": "a" * 40, "branch": "task/AUTHORITY-001", "pr_number": 1}
    with (
        named_fleet(board, monkeypatch, owner="healthy", spare="healthy") as (events, adapter, tick, _runtime),
        mock.patch.object(dispatch_policy, "immutable_review_source_authors", return_value=(("AlphaWriter",), None)),
    ):
        config["agents"]["claude"]["enabled"] = False
        status["tasks"][0].update(status="review", review_submission=submission)
        save(path, status)
        before = path.read_bytes()
        for _ in range(3):
            tick("writer", "claude", consume=False)
        task = json.loads(path.read_text())["tasks"][0]
        assert (task["owner"], task["reviewer"]) == ("AlphaWriter", reviewer)
        assert (path.read_bytes() == before) is (fallbacks == [])
        assert (events, adapter.requests) == ([], [])


REMAPPED = {
    "name moved to another agent": {"writer": {"display_name": "Renamed"}, "spare": {"display_name": "AlphaWriter"}},
    "name shared by two agents": {"spare": {"display_name": "AlphaWriter"}},
    "account pool changed": {"writer": {"account_pool": "spare"}},
    "provider changed": {"writer": {"provider": "claude", "adapter": "claude"}},
    "agent record names another id": {"writer": {"id": "spare"}},
    "agent removed": {"writer": None},
    "agent removed and its name moved to another": {"writer": None, "spare": {"display_name": "AlphaWriter"}},
}


@pytest.mark.parametrize("change", [*REMAPPED, None])
@pytest.mark.parametrize("handoff", ["null", "missing", "missing with the candidate"])
@pytest.mark.parametrize("missing", [
    (), ("account_pool",), ("provider",), ("provider", "account_pool"), ("logical_agent_id", "provider"),
    ("logical_agent_id", "account_pool", "adapter"),  # As the release before this record queued it.
    ("logical_agent_id", "account_pool", "adapter", "provider"),
])
def test_wake_up_queued_before_its_name_was_remapped_starts_nobody(board, monkeypatch, change, missing, handoff):
    """The card still says `AlphaWriter`, so only the launch gate can see that this is somebody else now."""
    config, status, path = board
    with named_fleet(board, monkeypatch, owner="healthy", spare="healthy") as (events, adapter, tick, runtime):
        decided_wait(status, path)
        # An ordinary card in progress: no wait, decision or notification is involved in this wake-up.
        status["tasks"][0]["status"] = "in_progress"
        save(path, status)
        tick("writer", consume=False)
        (queued,) = supervisor.load_event_queue(config)
        assert (queued["reason"], queued["target_agent"]) == ("owned_in_progress_dispatch", "writer")
        # As a damaged queue or an earlier release leaves it; reading the queue does not check.
        assert set(missing) <= set(queued)
        assert queued["metadata"]["handoff"] is None
        if handoff != "null":
            del queued["metadata"]["handoff"]
        if handoff == "missing with the candidate":  # Its key, its reason and its id still say who queued it.
            del queued["metadata"]["task"]["head"]
        Path(config["paths"]["event_queue"]).write_text(json.dumps({k: v for k, v in queued.items() if k not in missing}) + "\n")
        board_before, agents = path.read_bytes(), deepcopy(config["agents"])
        for agent_id, fields in REMAPPED.get(change, {}).items():
            if fields is None:
                del config["agents"][agent_id]
            else:
                config["agents"][agent_id].update(fields)
        for worker in ("writer", "spare", "writer"):
            supervisor.process_queue(config, runtime, {}, agent_ids_override=[worker])
        started = change is None and not missing  # Whole and still true; who sent a handoff along is no part of that.
        assert (len(adapter.requests), len(runtime["workers"])) == (started, started)
        if not started:
            assert path.read_bytes() == board_before
            assert runtime["queue"]["events"][queued["event_id"]]["skip_reason"] == "stale_dispatch_event"
        config["agents"] = agents
        for _ in range(4):
            tick("writer", "spare")
    assert [(request.agent_id, request.provider) for request in adapter.requests] == [("writer", "codex")]


SLOT_DRIFT = {
    "slot record": {"id": "spare"}, "slot pool": {"account_pool": "reviewer"}, "slot without pool": {"account_pool": None},
    "slot adapter": {"provider": "claude", "adapter": "claude"}, "slot provider": {"provider": "claude"},
}
METADATA_DRIFT = {
    "other logical id": {"logical_agent_id": "spare"}, "empty logical id": {"logical_agent_id": ""},
    "no logical id": {"logical_agent_id": None}, "other name": {"target_display_name": "BetaWriter"},
    "empty name": {"target_display_name": ""},
}
QUEUED_DRIFT = {"other queued id": {"logical_agent_id": "spare"}, "empty queued id": {"logical_agent_id": ""}}


@pytest.mark.parametrize("drifted", [None, "shared pool slot", *SLOT_DRIFT, *METADATA_DRIFT, *QUEUED_DRIFT])
def test_a_slot_runs_the_agent_the_wake_up_was_queued_for(board, monkeypatch, drifted):
    """A slot only lends its process: the request keeps the logical agent, or nobody starts."""
    config, status, path = board
    with named_fleet(board, monkeypatch, owner="healthy", spare="healthy") as (_events, adapter, tick, runtime):
        config["agents"]["writer_slot"] = {
            "id": "writer_slot", "display_name": "writer_slot", "provider": "codex", "account_pool": "owner",
            "adapter": "codex", "dispatch_slot_for": "writer"}
        config["providers"].update(codex={"delivery_mode": "codex"}, claude={"delivery_mode": "claude"})
        if drifted == "shared pool slot":  # It serves every agent of the pool and may be recorded under an alias.
            config["providers"]["codex2"] = {"delivery_mode": "codex"}
            del config["agents"]["writer_slot"]["dispatch_slot_for"]
            config["agents"]["writer_slot"].update(provider="codex2", dispatch_slot_for_pool="owner")
        decided_wait(status, path)
        tick("writer", consume=False)
        (queued,) = supervisor.load_event_queue(config)
        config["agents"]["writer_slot"].update(SLOT_DRIFT.get(drifted, {}))
        queued["metadata"].update(METADATA_DRIFT.get(drifted, {}))
        queued.update(QUEUED_DRIFT.get(drifted, {}))
        Path(config["paths"]["event_queue"]).write_text(json.dumps(queued) + "\n")
        for worker in ("writer", "spare", "writer"):
            supervisor.process_queue(config, runtime, {}, agent_ids_override=[worker])
    started = [(request.agent_id, request.metadata["logical_agent_id"], request.provider) for request in adapter.requests]
    assert started == ([] if drifted in {*SLOT_DRIFT, *METADATA_DRIFT, *QUEUED_DRIFT} else [("writer_slot", "writer", "codex")])
    recorded = [(worker["logical_agent_id"], worker["account_pool"], worker["provider"]) for worker in runtime["workers"].values()]
    assert recorded == [("writer", "owner", "codex")] * len(started)


@pytest.mark.parametrize("agent_adapter,slot_adapter,mode,mode_later,starts", [
    (None, None, "codex", "codex", "codex"), (None, None, "codex", "claude", None), (None, None, None, "codex", None),
    (None, None, "codex", None, None), ("codex", None, "codex", "codex", "codex"), (None, "codex", "codex", "codex", "codex"),
    ("codex", "codex", None, None, "codex"), ("codex", "codex", None, "codex", "codex"), ("codex", "codex", "codex", None, "codex"),
    ("codex", None, None, None, None), (None, "codex", None, None, None), ("codex", "claude", "codex", "codex", None),
    ("codex", "claude", None, None, None), (None, None, None, None, "file_inbox"),
])
@pytest.mark.parametrize("slot_provider", ["codex", "codex2"])
def test_a_wake_up_starts_only_in_the_mode_that_really_delivers_it(
    board, monkeypatch, agent_adapter, slot_adapter, mode, mode_later, starts, slot_provider,
):
    """A provider's mode outranks what a record calls its adapter, and a record that calls it nothing says nothing."""
    config, status, path = board
    with named_fleet(board, monkeypatch, owner="healthy", spare="healthy") as (_events, adapter, tick, runtime):
        def configure(delivery_mode):
            declared = {"delivery_mode": delivery_mode} if delivery_mode else {}
            config["providers"].update(codex=dict(declared), codex2=dict(declared))

        config["agents"]["writer_slot"] = {
            "id": "writer_slot", "display_name": "writer_slot", "provider": slot_provider, "account_pool": "owner",
            "dispatch_slot_for": "writer"}
        for agent_id, own in (("writer", agent_adapter), ("writer_slot", slot_adapter)):
            config["agents"][agent_id].pop("adapter", None)
            config["agents"][agent_id].update({"adapter": own} if own else {})
        configure(mode)
        decided_wait(status, path)
        tick("writer", consume=False)
        for queued in supervisor.load_event_queue(config):
            assert queued["adapter"] == (mode or agent_adapter or "file_inbox")
        configure(mode_later)
        for _ in range(3):
            supervisor.process_queue(config, runtime, {}, agent_ids_override=["writer"])
    assert [(request.agent_id, request.delivery_mode) for request in adapter.requests] == (
        [("writer_slot", starts)] if starts else [])


@pytest.mark.parametrize("role", ["reviewer", "addressee", "owner"])
@pytest.mark.parametrize("change", [None, "id in another spelling", "name moved to another agent", "name shared by two agents"])
def test_a_watcher_wake_up_for_a_display_name_starts_that_agent_once(board, monkeypatch, role, change):
    """The watcher marks a wake as seen when it queues it, so dropping one would lose it for good."""
    config, status, path = board
    config["schema"] = json.loads((THIS_DIR / "config.example.json").read_text())["schema"]
    config["events"] = {"enqueue_runtime_events": True, "review_statuses": ["review"], "status_targets": {"in_progress": "owner"}}
    with named_fleet(board, monkeypatch, owner="healthy", spare="healthy") as (_events, adapter, _tick, runtime):
        task = status["tasks"][0]
        task.update(status="in_progress" if role == "owner" else "review", owner="AlphaWriter" if role == "owner" else "Claude")
        if role != "owner":
            task.update(reviewer="AlphaWriter", review_submission={
                "submitted_by": "Claude", "source_authors": ["Claude"], "source_base": "b" * 40, "source_head": "a" * 40,
                "remote_sha": "a" * 40, "branch": "task/AUTHORITY-001", "pr_number": 1, "base_branch": "dev"})
        if role == "addressee":
            config["events"]["review_statuses"] = ["elsewhere"]
            status["handoffs"] = [{"task_id": "AUTHORITY-001", "from": "Claude", "to": "AlphaWriter", "status": "pending",
                                   "message": "Please review", "created_at": "2026-12-27T21:00:00Z"}]
        if change == "id in another spelling":
            config["agents"]["writer"]["id"] = "Writer"
        save(path, status)
        watch = {}
        for scan in range(3):
            watch_events.run_scan(config, watch, replay=scan == 0)
        (queued,) = supervisor.load_event_queue(config)
        assert (queued["target_agent"], queued["target_display_name"], queued["adapter"]) == ("writer", "AlphaWriter", "codex")
        agents = deepcopy(config["agents"])
        config["agents"]["writer"].update(REMAPPED.get(change, {}).get("writer", {}))
        config["agents"]["spare"].update(REMAPPED.get(change, {}).get("spare", {}))
        with (
            mock.patch.object(dispatch_policy, "immutable_review_source_authors", return_value=(("Claude",), None)),
            mock.patch.object(supervisor, "review_source_block_reason", return_value=None),
            mock.patch.object(ai_status, "resolve_task_sha", return_value="a" * 40),
            mock.patch.object(ai_status, "task_pr_ci_status", return_value=("OPEN", "success")),
        ):
            if change in REMAPPED:  # However long it takes, that is longer than a missing worker is waited for.
                monkeypatch.setattr(supervisor, "queue_event_age_seconds", lambda _event: 3600.0)
            for worker in ("writer", "spare", "writer"):
                supervisor.prune_event_queue(config, runtime)
                supervisor.process_queue(config, runtime, {}, agent_ids_override=[worker])
            if change in REMAPPED:  # It wakes nobody else, and it is still there when the name means that agent again.
                assert (adapter.requests, supervisor.load_event_queue(config)) == ([], [queued])
                config["agents"] = agents
                for _ in range(2):
                    supervisor.prune_event_queue(config, runtime)
                    supervisor.process_queue(config, runtime, {}, agent_ids_override=["writer"])
    record = runtime["queue"]["events"][queued["event_id"]]
    assert len(adapter.requests) == 1, record
    (request,) = adapter.requests
    assert (request.agent_id.casefold(), request.task_id, request.metadata["target_display_name"]) == (
        "writer", "AUTHORITY-001", "AlphaWriter"), record
    if role == "addressee":  # And what it was queued for travels with it.
        assert request.metadata["handoff"] == status["handoffs"][0]


def queued_by_the_earlier_release(event, agent, *, by_name):
    """What `watch_events.queue_delivery_event` of 87960a907 stores for this wake: it took the board's name for the id."""
    target = common.normalize_agent_id(event["target_display_name"]) if by_name else agent["id"]
    kept = {key: value for key, value in event.items() if key not in {"logical_agent_id", "account_pool", "adapter"}}
    return {**kept, "target_agent": target, "target_display_name": target if by_name else event["target_display_name"],
            "provider": target if by_name else agent["provider"]}


OWN = {"account_pool": "owner"}
UPGRADE = {
    # What proves the target: nothing that says who it is has changed since the process that queued it had started.
    None: {}, "an overlay as old as that process": {"overlay": OWN, "overlay_now": OWN},
    # And what does not.
    "another configuration": {"digest": "0" * 16}, "no digest stored": {"digest": None}, "queued before that process": {"queued": -1},
    "overlay written since": {"overlay": OWN, "overlay_now": OWN, "changed": True},
    "overlay removed": {"overlay": {"account_pool": "spare"}, "changed": True},
    "overlay that chose the adapter removed": {"overlay": {"adapter": "claude"}, "changed": True},
    "overlay added": {"overlay_now": {"account_pool": "spare"}, "changed": True},
    "overlay chooses another pool": {"overlay": OWN, "overlay_now": {"account_pool": "spare"}, "changed": True},
    "overlay chooses another adapter": {"overlay": OWN, "overlay_now": {"adapter": "claude"}, "changed": True},
    "pool changed": {"agents": {"writer": {"account_pool": "spare"}}}, "adapter changed": {"agents": {"writer": {"adapter": "claude"}}},
    "name moved": {"agents": REMAPPED["name moved to another agent"]},
}
PROVEN = (None, "an overlay as old as that process")
WAITING = ("queued", "pending", "model cools down", "failed launch", "started and lost", "lost by its run")


@pytest.mark.parametrize("upgrade,kind,by_name,waiting", [
    *[(upgrade, kind, by_name, "queued") for upgrade in UPGRADE for kind in ("handoff", "review") for by_name in (True, False)],
    *[(upgrade, "handoff", False, waiting) for waiting in WAITING[1:]
      for upgrade in (None, "another configuration", "overlay removed", "overlay chooses another adapter", "pool changed")],
])
def test_a_wake_up_of_the_earlier_watcher_is_delivered_once_or_kept(board, monkeypatch, upgrade, kind, by_name, waiting):
    """It is marked as seen, so it never comes again. It starts what it was queued for if that is proven, or it waits."""
    config, status, path = board
    config["schema"] = json.loads((THIS_DIR / "config.example.json").read_text())["schema"]
    config["events"] = {"enqueue_runtime_events": True, "review_statuses": ["review" if kind == "review" else "elsewhere"]}
    change = UPGRADE[upgrade]
    with named_fleet(board, monkeypatch, owner="healthy", spare="healthy") as (_events, adapter, _tick, _runtime):
        if not by_name:  # As in the running fleet, where the ids are the names.
            config["agents"]["alphawriter"] = {**config["agents"].pop("writer"), "id": "alphawriter"}
        agent_id = "writer" if by_name else "alphawriter"
        status["tasks"][0].update(status="review", owner="Claude", reviewer="AlphaWriter", review_submission={
            "submitted_by": "Claude", "source_authors": ["Claude"], "source_base": "b" * 40, "source_head": "a" * 40,
            "remote_sha": "a" * 40, "branch": "task/AUTHORITY-001", "pr_number": 1, "base_branch": "dev"})
        handoff = {"task_id": "AUTHORITY-001", "from": "Claude", "to": "AlphaWriter", "status": "pending",
                   "message": "Please review", "created_at": "2026-12-27T21:00:00Z"}
        status["handoffs"] = [handoff] if kind == "handoff" else []
        save(path, status)
        # The canonical configuration of this status root, so its overlay is loaded by the same rules as in the fleet.
        cfg_path = path.parent / ".orchestrator" / "config.json"
        overlay_path = cfg_path.with_name("config.local.json")
        base = deepcopy(config)

        def load(overlay):
            cfg_path.write_text(json.dumps(base))
            overlay_path.unlink(missing_ok=True)
            if overlay is not None:
                overlay_path.write_text(json.dumps({"agents": {agent_id: overlay}}))
            loaded = common.load_config(cfg_path)
            assert overlay is None or overlay.items() <= loaded["agents"][agent_id].items()
            config.clear()
            config.update(loaded)

        for name in ("ORCH_CONFIG_PATH", "PANTHEON_CONFIG_PATH"):
            monkeypatch.setenv(name, str(cfg_path))
        load(change.get("overlay"))
        monkeypatch.setattr(supervisor, "_LOADED_PROVENANCE", None)
        monkeypatch.setattr(supervisor, "_TREE_PROVENANCE_CACHE", None)
        digest = hashlib.sha256(cfg_path.read_bytes()).hexdigest()[:16]
        state = supervisor.load_runtime_state(config)
        watch_events.run_scan(config, state, replay=True)
        (whole,) = supervisor.load_event_queue(config)
        queued = queued_by_the_earlier_release(whole, config["agents"][agent_id], by_name=by_name)

        def at(minutes):
            return common.isoformat_utc(datetime.now(UTC).replace(microsecond=0) + timedelta(minutes=minutes))

        # No clock of a file can be set back, so what is older than that process was written now, and it starts later.
        started = 1 if change.get("changed") else 60
        queued["created_at"] = at(started + change.get("queued", 1))
        Path(config["paths"]["event_queue"]).write_text(json.dumps(queued) + "\n")
        due = {"at": at(120)}
        record = {
            "queued": {"status": "queued"}, "pending": {"status": "pending", "last_wait_reason": "All worker slots are busy."},
            "model cools down": {"status": "retry_backoff", "next_retry_at": due["at"], supervisor.model_rotation.DISPATCH_WAIT_KEY: {
                "kind": "model_cooldown", "model": "some-model", "pool": "claude", "retry_at": due["at"]}},
            "failed launch": {"status": "retry_backoff", "next_retry_at": at(-1), "attempt_count": 1, "error": "it failed"},
            "started and lost": {"status": "started", "run_id": "run-gone", "lease_owner": "run-gone"},
            "lost by its run": {"status": "queued", "requeued_at": at(0), "requeue_reason": "its run was fenced"},
        }[waiting]
        state["queue"]["events"][queued["event_id"]] = {"attempt_count": 0, **record}
        gone = {"run-old": {
            "run_id": "run-old", "queue_event_id": queued["event_id"], "status": "failed", "task_id": "AUTHORITY-001",
            "agent_id": agent_id, "logical_agent_id": agent_id, "provider": "codex", "account_pool": "owner"}}
        state["workers"] = gone if waiting == "lost by its run" else {}
        state["supervisor"].update(
            pid=1, started_at=at(started), loaded_code_sha="8" * 40, loaded_config_digest=change.get("digest", digest))
        supervisor.save_runtime_state(config, state)
        for changed, fields in change.get("agents", {}).items():  # The new process loads what the files say by now.
            base["agents"][agent_id if changed == "writer" else changed].update(fields)
        if upgrade not in PROVEN and "digest" not in change and "queued" not in change:
            load(change.get("overlay_now"))
        state = supervisor.bootstrap_supervisor_runtime_state(config)

        def loop():
            watch_events.run_scan(config, state, replay=False)
            supervisor.prune_event_queue(config, state)
            for worker in (agent_id, "spare", agent_id):
                supervisor.process_queue(config, state, {}, agent_ids_override=[worker])

        with (
            mock.patch.object(dispatch_policy, "immutable_review_source_authors", return_value=(("Claude",), None)),
            mock.patch.object(supervisor, "review_source_block_reason", return_value=None),
            mock.patch.object(ai_status, "resolve_task_sha", return_value="a" * 40),
            mock.patch.object(ai_status, "task_pr_ci_status", return_value=("OPEN", "success")),
            # Longer ago than a missing worker is waited for; the boot comes before that for one that was started.
            mock.patch.object(supervisor, "queue_event_age_seconds", side_effect=lambda event: 3600.0 * (event["event_id"] == queued["event_id"])),
        ):
            supervisor.reconcile_runtime_on_boot(config, state)
            for _ in range(3):
                loop()
            kept = state["queue"]["events"].get(queued["event_id"], {})
            if waiting == "model cools down":  # Nobody is started before it is due, and it is not forgotten either.
                assert (adapter.requests, len(supervisor.load_event_queue(config))) == ([], 1)
                assert (kept["status"], kept["next_retry_at"]) == ("retry_backoff", due["at"])
                past = at(-1)
                kept["next_retry_at"] = kept[supervisor.model_rotation.DISPATCH_WAIT_KEY]["retry_at"] = past
                for _ in range(3):
                    loop()
            if upgrade in PROVEN and waiting == "failed launch":  # That is the Supervisor's to decide, and it is told so once.
                assert (adapter.requests, supervisor.load_event_queue(config)) == ([], [])
                assert len(list(supervisor.worker_failure_policy._assignment_failures(state, status["tasks"][0], agent_id, config))) == 1
                assert json.loads(path.read_text())["handoffs"] == status["handoffs"]
                return
            if upgrade in PROVEN:
                (request,) = adapter.requests
                (run,) = [worker for run_id, worker in state["workers"].items() if run_id not in gone]
                assert (request.agent_id, request.task_id, request.delivery_mode) == (agent_id, "AUTHORITY-001", "codex")
                assert (run["logical_agent_id"], run["account_pool"]) == (agent_id, "owner")
                assert request.metadata["handoff"] == (handoff if kind == "handoff" else None)
                return
            assert (adapter.requests, set(state["workers"]) - set(gone)) == ([], set())
            assert supervisor.load_event_queue(config) == [queued], "it is still there, as it was queued"
            assert supervisor.outstanding_delivery_indexes(config, state) == (set(), set(), set())
            assert supervisor.queued_quota_group_counts(config, state) == {}, "and is in nobody's way"
            log = [json.loads(line) for line in common.read_jsonl_lines(activity_log_path(path)) if line]
            assert [row["queue_event_id"] for row in log if row["type"] == "wake_held"] == [queued["event_id"]]
            assert not [row for row in log if row["type"] in {"wake_skipped", "queue_event_pruned"}]
            assert json.loads(path.read_text())["handoffs"] == status["handoffs"]
            if "agents" in change:
                return
            # The explicit replay asks the board, and its own wake-up takes the place of the one that proves nothing.
            watch_events.run_scan(config, state, replay=True)
            for _ in range(3):
                loop()
            (request,) = adapter.requests
            assert (request.agent_id, request.task_id) == (agent_id, "AUTHORITY-001")
            assert [event["event_id"] for event in supervisor.load_event_queue(config)] != [queued["event_id"]]


@pytest.mark.parametrize("named,registered,named_later,registered_later,starts", [
    ("codex-a", {"codex-a"}, "codex-a", {"codex-a"}, True), ("codex-a", {"codex-a"}, "codex_a", {"codex-a"}, True),
    ("codex-a", {"codex-a", "codex_a"}, "codex-a", {"codex-a", "codex_a"}, True),
    ("codex-a", {"codex-a", "codex_a"}, "codex_a", {"codex-a", "codex_a"}, False),
    ("codex-a", {"codex-a"}, "codex_a", {"codex_a"}, False),
    ("codex_a", {"codex-a"}, "codex_a", {"codex-a", "codex_a"}, False),  # The card's agent did not change at all.
    ("writer", {"writer"}, "newagent", {"writer"}, False),  # An unknown provider is not the agent's own one.
])
def test_a_provider_alias_starts_only_the_provider_the_wake_up_was_queued_for(
    board, monkeypatch, named, registered, named_later, registered_later, starts,
):
    """`codex-a` and `codex_a` are one provider when one of them is configured, and two when both are."""
    config, status, path = board
    with named_fleet(board, monkeypatch, owner="healthy", spare="healthy") as (_events, adapter, tick, runtime):
        def configure(provider, names):
            modes = {name: {"delivery_mode": "claude" if name == "codex_a" else "codex"} for name in names}
            config["providers"] = {"codex": {}, "claude": {}, **modes}
            config["agents"]["writer"].update(
                provider=provider, adapter=modes.get(provider, {}).get("delivery_mode", "codex"))

        configure(named, registered)
        decided_wait(status, path)
        tick("writer", consume=False)
        assert len(supervisor.load_event_queue(config)) == 1
        configure(named_later, registered_later)
        for _ in range(3):
            supervisor.process_queue(config, runtime, {}, agent_ids_override=["writer"])
    assert [request.provider for request in adapter.requests] == ([named] if starts else [])


def test_a_started_run_may_continue_only_in_the_pool_it_was_launched_on(board, monkeypatch):
    """The rules for a queued wake-up do not end a run's own retry or resume, and its pool still does."""
    config, status, path = board
    with named_fleet(board, monkeypatch, owner="healthy", spare="healthy") as (_events, _adapter, tick, runtime):
        decided_wait(status, path)
        tick("writer")
        (run,) = runtime["workers"].values()

        refusal = supervisor.worker_failure_policy._execution_authority_refusal
        assert (run["account_pool"], refusal(config, run)) == ("owner", None)
        config["agents"]["writer"]["account_pool"] = "elsewhere"
        assert refusal(config, run) is not None


def test_ambiguous_display_name_is_never_queued(board):
    config, status, path = board
    for agent_id in ("writer", "author"):
        config["agents"][agent_id] = {"id": agent_id, "display_name": "AlphaWriter", "provider": "codex", "account_pool": agent_id}
    status["tasks"][0].update(owner="AlphaWriter", status="in_progress")
    save(path, status)
    event = {"key": "k", "task_id": "AUTHORITY-001", "target_agent": "AlphaWriter", "reason": "owned_in_progress_dispatch"}
    assert supervisor.queue_delivery_event(config, event) is False
    assert supervisor.load_event_queue(config) == []
    for agent_id in ("writer", "author"):
        with dispatch_boundary(config) as (events, _audit, _launch):
            dispatch(config, agent_id=agent_id)
        assert events == []
    # The same names on a notification that is already queued no longer authorize its launch.
    notification = {
        "task_id": "AUTHORITY-001", "reason": "github_retry", "target_agent": "writer",
        "target_display_name": "AlphaWriter", "provider": "codex",
    }
    tasks = {"AUTHORITY-001": status["tasks"][0]}
    assert "more than one configured agent" in supervisor.owner_notification_block_reason(config, notification, tasks)
    del config["agents"]["author"]
    assert supervisor.owner_notification_block_reason(config, notification, tasks) is None
