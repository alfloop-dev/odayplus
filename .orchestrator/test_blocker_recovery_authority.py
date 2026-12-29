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
from pathlib import Path
from unittest import mock

import pytest

THIS_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(THIS_DIR.parent / "scripts"))
import ai_status
import common
import dispatch_engine
import supervisor
import worker_failure_policy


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
def dispatch_boundary(config, *, mock_churn=True):
    """Leave recovery and its full snapshot/persistence wiring unmocked."""
    events = []
    def _enqueue(_config, event):
        target_agent = str(event.get("target_agent") or "")
        agent = supervisor.agent_config_for(_config, target_agent)
        supervisor.enqueue_event(
            _config,
            {
                "event_key": event.get("key"),
                "task_id": event.get("task_id"),
                "target_agent": agent["id"],
                "provider": str(agent.get("provider") or agent["id"]),
                "reason": str(event.get("reason") or ""),
                "message": str(event.get("message") or event.get("reason") or "dispatch"),
            },
        )
        events.append(event)
        return True

    patched_supervisor = [
        "repair_open_task_metadata",
        "repair_unsubmitted_review_tasks",
        "normalize_task_assignment_integrity",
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
        stack.enter_context(mock.patch.object(supervisor, "agent_auto_dispatch_block_reason", return_value=None))
        stack.enter_context(mock.patch.object(supervisor, "resolve_task_progress_head", return_value=None))
        stack.enter_context(mock.patch.object(supervisor, "queue_delivery_event", side_effect=_enqueue))
        stack.enter_context(mock.patch.object(common, "ROOT", Path(config["paths"]["status_file"]).parent))
        audit = stack.enter_context(mock.patch.object(supervisor, "write_activity_log", wraps=supervisor.write_activity_log))
        launch = stack.enter_context(mock.patch.object(supervisor, "start_worker_for_request", side_effect=AssertionError("no real launch")))
        yield events, audit, launch


def dispatch(config, agent_id="codex", state=None):
    if state is None:
        state = {"workers": {}, "queue": {"events": {}}}
    return supervisor.dispatch_ready_tasks(config, state, {}, agent_ids_override=[agent_id])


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
    task.update(depends_on=["UPSTREAM-001"], next="stale provider")
    upstream = {"id": "UPSTREAM-001", "status": "blocked", "depends_on": []}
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


@pytest.mark.parametrize("copy_fields", [{"kind": ""}, {"event_version": 0}])
def test_ambiguous_legacy_blocker_source_never_dispatches(board, copy_fields):
    config, status, path = board
    status["tasks"][0]["status"] = "in_progress"
    native_blocker(status, path, "NATIVE_PARSER_ROOT_DEADLINE_EXPIRED", versioned=False)
    status["blockers"].append({**deepcopy(status["blockers"][0]), **copy_fields})
    save(path, status)
    before, log = deepcopy(status), activity_log_path(path).read_bytes()
    runtime = {"workers": {}, "queue": {"events": {}}}
    with dispatch_boundary(config, mock_churn=False) as (events, audit, launch):
        for row in before["blockers"]:
            ref = ai_status._legacy_native_blocker_ref("AUTHORITY-001", row)
            if ref is not None:
                with pytest.raises(SystemExit, match="Cannot decide legacy blocker"):
                    orchestrator_note(status, path, "Which of the two?", legacy_event_id=ref[1])
                assert status == before
        for _ in range(3):
            dispatch(config, state=runtime)
    latest = json.loads(path.read_text())
    assert events == []
    assert latest["tasks"] == before["tasks"]
    assert latest["blockers"] == before["blockers"]
    assert activity_log_path(path).read_bytes() == log
    launch.assert_not_called()


def test_retargeted_legacy_blocker_is_not_decided_or_dispatched_by_its_original_record(board):
    config, status, path = board
    task = status["tasks"][0]
    blocker = hard_blocker(waiting_for="Orchestrator", message="NATIVE_PARSER_ROOT_DEADLINE_EXPIRED",
                           created_at="2026-12-27T21:26:29Z")
    task.update(waiting_for="Orchestrator", next=blocker["message"], branch="task/AUTHORITY-001")
    status["blockers"] = [blocker]
    log_path = activity_log_path(path)
    log_path.write_text(json.dumps({
        "task_id": task["id"], "type": "blocker", "agent": "Codex", "ts": blocker["created_at"],
        "message": f"Blocked on Orchestrator: {blocker['message']}"}) + "\n")
    legacy_id = ai_status._legacy_native_blocker_ref(task["id"], blocker)[1]
    for actor, target in (("Orchestrator", "Codex"), ("Codex", "Orchestrator")):
        with (mock.patch.object(ai_status, "current_actor_validated", return_value=actor),
              mock.patch.object(ai_status, "LOG_FILE", log_path)):
            ai_status.command_retarget_blocker(status, [task["id"], target, "handed over"])
    assert task["waiting_for"] == blocker["waiting_for"] == "Orchestrator"
    assert ai_status._legacy_native_blocker_ref(task["id"], blocker)[1] == legacy_id
    save(path, status)
    before, log = deepcopy(status), log_path.read_bytes()
    with dispatch_boundary(config) as (events, audit, launch):
        with pytest.raises(SystemExit, match="blocker was retargeted"):
            orchestrator_note(status, path, "Decision on the original wait", legacy_event_id=legacy_id)
        assert status == before
        runtime = {"workers": {}, "queue": {"events": {}}}
        for _ in range(3):
            dispatch(config, state=runtime)
    assert events == []
    latest = json.loads(path.read_text())
    assert latest["tasks"][0]["status"] == "blocked"
    assert latest["tasks"][0]["waiting_for"] == "Orchestrator"
    assert latest["blockers"] == before["blockers"]
    assert log_path.read_bytes() == log
    launch.assert_not_called()


@pytest.mark.parametrize("role", ["owner", "reviewer"])
def test_assign_round_trip_legacy_blocker_never_decides_or_dispatches(board, monkeypatch, role):
    config, status, path = board
    monkeypatch.setenv("AI_STATUS_EXTRA_AGENTS", "Pi")
    config["agents"]["pi"] = {"id": "pi", "display_name": "Pi", "provider": "pi", "account_pool": "owner"}
    config["providers"]["pi"] = {}
    task = status["tasks"][0]
    status.setdefault("agents", [])
    task.update(status="in_progress", owner="Pi", reviewer="Codex",
                branch="task/AUTHORITY-001", artifacts=["preserved.py"])
    log_path = activity_log_path(path)
    with (mock.patch.object(ai_status, "current_actor_validated", return_value="Orchestrator"),
          mock.patch.object(ai_status, "LOG_FILE", log_path)):
        ai_status.command_assign(status, [task["id"], "Pi", "Codex", "Initial assignment"])
    decision = native_blocker(status, path, "NATIVE_PARSER_ROOT_DEADLINE_EXPIRED", versioned=False, actor="Pi")
    status["handoffs"].append({"task_id": task["id"], "from": "Pi", "to": "Orchestrator",
                               "status": "pending", "message": "pending handover",
                               "created_at": "2026-12-27T21:20:00Z"})
    pairs = (("Claude", "Codex"), ("Pi", "Codex")) if role == "owner" else (("Pi", "Claude"), ("Pi", "Codex"))
    with (mock.patch.object(ai_status, "current_actor_validated", return_value="Orchestrator"),
          mock.patch.object(ai_status, "LOG_FILE", log_path)):
        for new_owner, new_reviewer in pairs:
            ai_status.command_assign(status, [task["id"], new_owner, new_reviewer])
    save(path, status)
    before, log = deepcopy(status), log_path.read_bytes()
    with dispatch_boundary(config) as (events, audit, launch):
        with pytest.raises(SystemExit, match="assignment|roles"):
            orchestrator_note(status, path, "Decision after assign round-trip", **decision)
        assert status == before
        assert log_path.read_bytes() == log
        orchestrator_note(status, path, "Approved, resume (ordinary note only)")
        assert status["tasks"][0]["status"] == "blocked"
        runtime = {"workers": {}, "queue": {"events": {}}}
        for _ in range(3):
            dispatch(config, state=runtime)
    latest = json.loads(path.read_text())
    assert events == []
    assert latest["tasks"][0]["status"] == "blocked"
    assert latest["tasks"][0]["waiting_for"] == "Orchestrator"
    assert latest["blockers"] == before["blockers"]
    assert latest["handoffs"] == before["handoffs"]
    launch.assert_not_called()


def test_equivalent_timestamp_duplicate_legacy_source_never_dispatches(board):
    config, status, path = board
    task = status["tasks"][0]
    task.update(status="in_progress", branch="task/AUTHORITY-001", artifacts=["preserved.py"])
    decision = native_blocker(status, path, "NATIVE_PARSER_ROOT_DEADLINE_EXPIRED", versioned=False)
    status["handoffs"].append({"task_id": task["id"], "from": "Codex", "to": "Orchestrator",
                               "status": "pending", "message": "pending handover",
                               "created_at": "2026-12-27T21:20:00Z"})
    log_path = activity_log_path(path)
    rows = [json.loads(line) for line in log_path.read_text().splitlines()]
    dup = deepcopy(rows[-1])
    dup["ts"] = dup["ts"].replace("Z", "+00:00")
    rows.append(dup)
    log_path.write_text("".join(json.dumps(row) + "\n" for row in rows))
    save(path, status)
    before, log = deepcopy(status), log_path.read_bytes()
    with dispatch_boundary(config) as (events, audit, launch):
        with pytest.raises(SystemExit, match="original unversioned activity record"):
            orchestrator_note(status, path, "Decision on ambiguous timestamp", **decision)
        assert status == before
        assert log_path.read_bytes() == log
        orchestrator_note(status, path, "Approved, resume (ordinary note only)")
        assert status["tasks"][0]["status"] == "blocked"
        runtime = {"workers": {}, "queue": {"events": {}}}
        for _ in range(3):
            dispatch(config, state=runtime)
    latest = json.loads(path.read_text())
    assert events == []
    assert latest["tasks"][0]["status"] == "blocked"
    assert latest["blockers"] == before["blockers"]
    assert latest["handoffs"] == before["handoffs"]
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


@pytest.mark.parametrize("raw_message", ["  原因", "原因  ", "\nline1\n  line2\n", "a  b\tc"])
def test_raw_legacy_blocker_whitespace_exact_dispatch_and_diff_rejected(board, raw_message):
    config, status, path = board
    task = status["tasks"][0]
    task.update(status="in_progress", branch="task/AUTHORITY-001", artifacts=["preserved.py"],
                review_reopen_history=[])
    decision = native_blocker(status, path, raw_message, versioned=False)
    log_path = activity_log_path(path)
    rows = [json.loads(line) for line in log_path.read_text().splitlines()]
    # Match exact historical unversioned activity record shape (no waiting_for / blocker_message).
    rows[-1].pop("waiting_for", None)
    rows[-1].pop("blocker_message", None)
    assert rows[-1]["message"] == f"Blocked on Orchestrator: {raw_message}"
    real_log_bytes = "".join(json.dumps(row, ensure_ascii=False) + "\n" for row in rows).encode("utf-8")
    protected = {key: deepcopy(task.get(key)) for key in
                 ("owner", "reviewer", "branch", "artifacts", "review_reopen_history")}

    # Differential log rows (stripped, minus one leading/trailing space, or collapsed internal whitespace)
    # with a pending handover must never write or dispatch.
    diff_messages: list[str] = []
    if raw_message.strip() != raw_message:
        diff_messages.append(f"Blocked on Orchestrator: {raw_message.strip()}")
    if raw_message.startswith("  "):
        diff_messages.append(f"Blocked on Orchestrator: {raw_message[1:]}")
    if raw_message.endswith("  "):
        diff_messages.append(f"Blocked on Orchestrator: {raw_message[:-1]}")
    if "\n" in raw_message:
        diff_messages.append(f"Blocked on Orchestrator: {raw_message.replace(chr(10), chr(13) + chr(10))}")
    if "  " in raw_message.strip():
        diff_messages.append(f"Blocked on Orchestrator: {raw_message.replace('  ', ' ')}")
    if "\t" in raw_message:
        diff_messages.append(f"Blocked on Orchestrator: {raw_message.replace(chr(9), ' ')}")
    assert diff_messages
    for bad_msg in diff_messages:
        diff_status = deepcopy(status)
        diff_status["handoffs"].append({
            "task_id": task["id"], "from": "Codex", "to": "Orchestrator",
            "status": "pending", "message": "pending handover", "created_at": "2026-12-27T21:20:00Z",
        })
        save(path, diff_status)
        diff_rows = deepcopy(rows)
        diff_rows[-1]["message"] = bad_msg
        diff_log_bytes = "".join(json.dumps(row, ensure_ascii=False) + "\n" for row in diff_rows).encode("utf-8")
        log_path.write_bytes(diff_log_bytes)
        before = deepcopy(diff_status)
        runtime = {"workers": {}, "queue": {"events": {}}}
        with dispatch_boundary(config) as (events, audit, launch):
            with pytest.raises(SystemExit, match="original unversioned activity record"):
                orchestrator_note(diff_status, path, "Decision on drifted whitespace", **decision)
            assert diff_status == before
            assert log_path.read_bytes() == diff_log_bytes
            orchestrator_note(diff_status, path, "Approved, resume (ordinary note only)")
            assert diff_status["tasks"][0]["status"] == "blocked"
            for _ in range(3):
                dispatch(config, state=runtime)
        latest = json.loads(path.read_text())
        assert events == []
        assert latest["tasks"][0]["status"] == "blocked"
        assert latest["blockers"] == before["blockers"]
        assert latest["handoffs"] == before["handoffs"]
        launch.assert_not_called()

    # Exact raw activity record without other obligations settles cleanly and dispatches exactly once.
    clean_status = deepcopy(status)
    save(path, clean_status)
    log_path.write_bytes(real_log_bytes)
    runtime = {"workers": {}, "queue": {"events": {}}}
    with dispatch_boundary(config) as (events, audit, launch):
        orchestrator_note(clean_status, path, "Approved, resume (ordinary note only)")
        assert clean_status["tasks"][0]["status"] == "blocked"
        dispatch(config, state=runtime)
        assert events == []
        orchestrator_note(clean_status, path, "Exact raw engineering decision", **decision)
        assert clean_status["blockers"][-1]["status"] == "resolved"
        assert clean_status["tasks"][0]["status"] == "in_progress"
        for _ in range(3):
            dispatch(config, state=runtime)
    latest = json.loads(path.read_text())["tasks"][0]
    assert [event["task_id"] for event in events] == [task["id"]]
    for key, value in protected.items():
        assert latest.get(key) == value
    launch.assert_not_called()


def test_raw_legacy_blocker_ambiguous_twin_and_distinct_sibling_dispatch(board):
    config, status, path = board
    task = status["tasks"][0]
    task.update(status="in_progress", branch="task/AUTHORITY-001", artifacts=["preserved.py"],
                review_reopen_history=[])
    decision = native_blocker(status, path, "  原因", versioned=False)
    log_path = activity_log_path(path)
    rows = [json.loads(line) for line in log_path.read_text().splitlines()]
    rows[-1].pop("waiting_for", None)
    rows[-1].pop("blocker_message", None)
    real_log_bytes = "".join(json.dumps(row, ensure_ascii=False) + "\n" for row in rows).encode("utf-8")

    # Ambiguous twins (same raw message with partial event field, or missing/non-string message) never dispatch.
    for twin_patch in ({"event_version": 0}, {"message": None}, {"message": 123}, {"__drop__": "message"}):
        twin_status = deepcopy(status)
        twin = deepcopy(twin_status["blockers"][-1])
        if twin_patch.get("__drop__") == "message":
            twin.pop("message", None)
        else:
            twin.update(twin_patch)
        twin_status["blockers"].append(twin)
        save(path, twin_status)
        log_path.write_bytes(real_log_bytes)
        before = deepcopy(twin_status)
        runtime = {"workers": {}, "queue": {"events": {}}}
        with dispatch_boundary(config) as (events, audit, launch):
            with pytest.raises(SystemExit, match="Cannot decide legacy blocker"):
                orchestrator_note(twin_status, path, "Ambiguous raw twin", **decision)
            assert twin_status == before
            assert log_path.read_bytes() == real_log_bytes
            for _ in range(3):
                dispatch(config, state=runtime)
        assert events == []
        launch.assert_not_called()

    # Distinct whitespace sibling " 原因" stays open when "  原因" settles; " 原因" cannot borrow "  原因"'s log.
    sibling_status = deepcopy(status)
    sibling = {**deepcopy(sibling_status["blockers"][-1]), "message": " 原因"}
    sibling_ref = ai_status._legacy_native_blocker_ref(task["id"], sibling)
    sibling_status["blockers"].append(sibling)
    save(path, sibling_status)
    log_path.write_bytes(real_log_bytes)
    before = deepcopy(sibling_status)
    runtime = {"workers": {}, "queue": {"events": {}}}
    with dispatch_boundary(config) as (events, audit, launch):
        with pytest.raises(SystemExit, match="original unversioned activity record"):
            orchestrator_note(sibling_status, path, "Wrong sibling", legacy_event_id=sibling_ref[1])
        assert sibling_status == before
        assert log_path.read_bytes() == real_log_bytes
        orchestrator_note(sibling_status, path, "Exact raw blocker only", **decision)
        assert [b["status"] for b in sibling_status["blockers"]] == ["resolved", "open"]
        assert sibling_status["tasks"][0]["status"] == "blocked"
        for _ in range(3):
            dispatch(config, state=runtime)
    latest = json.loads(path.read_text())
    assert events == []
    assert [b["status"] for b in latest["blockers"]] == ["resolved", "open"]
    assert latest["tasks"][0]["status"] == "blocked"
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


def test_legacy_blocker_invalid_or_non_independent_roles_refuse_atomically_and_never_dispatch(board, monkeypatch):
    """Legacy native decisions must enforce formal owner/reviewer registration, quarantine, and independence."""
    config, status, path = board
    log_path = activity_log_path(path)
    known_snapshot = deepcopy(ai_status.KNOWN_AGENTS)
    quarantined_snapshot = set(ai_status.QUARANTINED_AGENTS)
    config_template = deepcopy(config)

    def setup_case(owner, reviewer, *, extra_agents=None, register_loaded=False, quarantine_name=None, pending_handoff=True):
        ai_status.KNOWN_AGENTS.clear()
        ai_status.KNOWN_AGENTS.update(deepcopy(known_snapshot))
        ai_status.QUARANTINED_AGENTS.clear()
        ai_status.QUARANTINED_AGENTS.update(quarantined_snapshot)
        if extra_agents is None:
            monkeypatch.delenv("AI_STATUS_EXTRA_AGENTS", raising=False)
        else:
            monkeypatch.setenv("AI_STATUS_EXTRA_AGENTS", extra_agents)
        ai_status.clear_ai_status_caches()
        case_config = deepcopy(config_template)
        for name in (owner, reviewer):
            if isinstance(name, str) and name.strip() and name.casefold() not in case_config["agents"]:
                case_config["agents"][name.casefold()] = {
                    "id": name.casefold(),
                    "display_name": name,
                    "provider": "codex" if name != "Antigravity2" else "antigravity2",
                    "account_pool": "codex_bjoe" if name == "Codex" else "other_pool",
                }
        created_at = "2026-12-27T21:26:29Z"
        message = "Legacy role authority wait"
        blocker = {
            "task_id": "AUTHORITY-001",
            "owner": owner,
            "waiting_for": "Orchestrator",
            "status": "open",
            "message": message,
            "created_at": created_at,
        }
        task = {
            "id": "AUTHORITY-001",
            "status": "blocked",
            "owner": owner,
            "reviewer": reviewer,
            "waiting_for": "Orchestrator",
            "depends_on": [],
            "next": message,
            "branch": "task/AUTHORITY-001",
            "artifacts": ["preserved.py"],
            "review_reopen_history": [],
        }
        agents = []
        if register_loaded:
            for name in (owner, reviewer):
                if isinstance(name, str) and name.strip():
                    ai_status.ensure_agent(name)
                    agents.append({"name": name, "status": "idle"})
        if quarantine_name is not None:
            ai_status.QUARANTINED_AGENTS.add(quarantine_name)
        handoffs = ([{
            "task_id": "AUTHORITY-001", "from": "Codex", "to": "Orchestrator",
            "status": "pending", "message": "pending handover", "created_at": "2026-12-27T21:20:00Z",
        }] if pending_handoff else [])
        case_status = {
            "tasks": [task],
            "blockers": [blocker],
            "handoffs": handoffs,
            "agents": agents,
            "_status_write_revision": "initial",
        }
        log_rows = [
            {
                "ts": "2026-12-27T21:00:00Z",
                "agent": "Orchestrator",
                "type": "assign",
                "task_id": "AUTHORITY-001",
                "message": f"Assigned AUTHORITY-001 to {owner} with reviewer {reviewer}",
            },
            {
                "ts": created_at,
                "agent": owner,
                "type": "blocker",
                "task_id": "AUTHORITY-001",
                "message": f"Blocked on Orchestrator: {message}",
            },
        ]
        log_path.write_text("".join(json.dumps(r, ensure_ascii=False) + "\n" for r in log_rows), encoding="utf-8")
        save(path, case_status)
        ref = ai_status._legacy_native_blocker_ref("AUTHORITY-001", blocker)
        assert ref is not None
        return case_config, case_status, {"legacy_event_id": ref[1]}

    negative_cases = [
        ("reviewer_unknown", "Codex", "GhostReviewer", {}),
        ("reviewer_unknown_loaded", "Codex", "GhostReviewer", {"register_loaded": True}),
        ("reviewer_prose", "Codex", "please review this", {}),
        ("reviewer_prose_loaded", "Codex", "待人工審查", {"register_loaded": True}),
        ("reviewer_quarantined_extra", "Codex", "QuarantinedWorker",
         {"extra_agents": "QuarantinedWorker", "quarantine_name": "QuarantinedWorker"}),
        ("reviewer_non_worker_human", "Codex", "Human/Ops", {}),
        ("reviewer_non_worker_orch", "Codex", "Orchestrator", {}),
        ("reviewer_dispatch_slot", "Codex", "claude_slot_1", {}),
        ("same_actor", "Codex", "Codex", {}),
        ("same_pool_claude", "Claude", "Claude2", {}),
        ("same_pool_antigravity", "Antigravity", "Antigravity2", {}),
        ("owner_unknown_loaded", "GhostOwner", "Codex", {"register_loaded": True}),
        ("owner_prose_loaded", "please own this", "Codex", {"register_loaded": True}),
        ("owner_quarantined_extra", "QuarantinedOwner", "Codex",
         {"extra_agents": "QuarantinedOwner", "quarantine_name": "QuarantinedOwner"}),
        ("owner_non_worker", "Human/Ops", "Codex", {}),
        ("owner_dispatch_slot", "claude_slot_1", "Codex", {}),
    ]

    try:
        for _label, owner, reviewer, opts in negative_cases:
            case_config, case_status, decision = setup_case(owner, reviewer, **opts)
            before, log = deepcopy(case_status), log_path.read_bytes()
            runtime = {"workers": {}, "queue": {"events": {}}}
            queue_path = Path(case_config["paths"]["event_queue"])
            queue_path.write_text("")
            with dispatch_boundary(case_config) as (events, audit, launch):
                with pytest.raises(SystemExit, match="Cannot decide legacy blocker"):
                    orchestrator_note(case_status, path, "Refused role decision", **decision)
                assert case_status == before
                assert log_path.read_bytes() == log
                dispatch(case_config, state=runtime)
                dispatch(case_config, state=runtime)
            latest = json.loads(path.read_text())
            assert events == []
            assert queue_path.read_text() == ""
            assert latest["tasks"] == before["tasks"]
            assert latest["blockers"] == before["blockers"]
            assert latest["handoffs"] == before["handoffs"]
            launch.assert_not_called()

        # Positive contrast: valid registered independent roles settle and dispatch exactly once.
        for owner, reviewer in (("Codex", "Claude"), ("Antigravity2", "Codex")):
            case_config, case_status, decision = setup_case(owner, reviewer, pending_handoff=False)
            if owner == "Antigravity2":
                case_config["providers"]["antigravity2"] = {}
                case_config["agents"]["antigravity2"]["account_pool"] = "antigravity_main"
            Path(case_config["paths"]["event_queue"]).write_text("")
            protected = {key: deepcopy(case_status["tasks"][0].get(key)) for key in
                         ("owner", "reviewer", "branch", "artifacts", "review_reopen_history")}
            runtime = {"workers": {}, "queue": {"events": {}}}
            with dispatch_boundary(case_config) as (events, audit, launch):
                orchestrator_note(case_status, path, "Valid role decision", **decision)
                assert case_status["blockers"][-1]["status"] == "resolved"
                assert case_status["tasks"][0]["status"] == "in_progress"
                dispatch(case_config, agent_id=owner.casefold(), state=runtime)
                dispatch(case_config, agent_id=owner.casefold(), state=runtime)
            latest = json.loads(path.read_text())["tasks"][0]
            assert [event["task_id"] for event in events] == ["AUTHORITY-001"]
            for key, value in protected.items():
                assert latest.get(key) == value
            launch.assert_not_called()
    finally:
        ai_status.KNOWN_AGENTS.clear()
        ai_status.KNOWN_AGENTS.update(known_snapshot)
        ai_status.QUARANTINED_AGENTS.clear()
        ai_status.QUARANTINED_AGENTS.update(quarantined_snapshot)
        ai_status.clear_ai_status_caches()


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


def rotate_to_last_record(log_path):
    """Rotate through the real writer until only the newest activity record is left."""
    with (
        mock.patch.object(ai_status, "LOG_FILE", log_path),
        mock.patch.object(ai_status, "LOG_ROTATE_MAX_BYTES", 1),
        mock.patch.object(ai_status, "LOG_ROTATE_KEEP_LINES", 1),
    ):
        assert ai_status.maybe_rotate_activity_log() is not None
        return ai_status.load_logs(strict=True)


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
    with mock.patch.object(ai_status, "iso_now", return_value="2026-12-27T21:26:29Z"):
        decision = native_blocker(status, path, "Engineering wait before the repair", versioned=False)
    if assign_rotated_away:
        assert [row["type"] for row in rotate_to_last_record(log_path)] == ["blocker"]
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
    with mock.patch.object(ai_status, "iso_now", return_value="2030-01-01T00:00:00Z"):
        decision = native_blocker(status, path, "Engineering wait after the repair", versioned=False)
        if evidence != "words_in_log":
            assert [row["type"] for row in rotate_to_last_record(log_path)] == ["blocker"]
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
        rows = [row for row in ai_status.load_logs(strict=True) if row.get("assignment_event")]
    (sent,) = [item for item in status["handoffs"] if item.get("assignment_event")]
    (row,) = rows
    event = task["assignment_event"]
    assert task["role_change_event"] == sent["assignment_event"] == row["assignment_event"] == event
    assert sent["created_at"] == event["at"]
    assert row["message"] == sent["message"] == task["assignment_note"]
    return event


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
    with clock("2026-12-27T21:26:29Z"):
        decision = native_blocker(status, path, "Engineering wait before the repair", versioned=False)
    # The misleading record is left with the source; the assignment is not.
    kept = 2 if decoy == "earlier_repair" else 3
    with (mock.patch.object(ai_status, "LOG_FILE", log_path), mock.patch.object(ai_status, "LOG_ROTATE_MAX_BYTES", 1),
          mock.patch.object(ai_status, "LOG_ROTATE_KEEP_LINES", kept)):
        assert ai_status.maybe_rotate_activity_log() is not None
        rows = ai_status.load_logs(strict=True)
    assert len(rows) == kept and rows[0]["message"] == REPAIR_NOTE and rows[-1]["type"] == "blocker"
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
        with clock(blocked_at):
            decisions.append(native_blocker(latest, path, "Engineering wait after the repair", versioned=False))
        if assign_rotated_away:
            assert [row["type"] for row in rotate_to_last_record(log_path)] == ["blocker"]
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
        decision = native_blocker(status, path, message, versioned=False)
        assert [row["message"] for row in rotate_to_last_record(log_path)] == [f"Blocked on Orchestrator: {message}"]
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


def test_multihop_retarget_ambiguous_legacy_blocker_never_dispatches(board):
    config, status, path = board
    task = status["tasks"][0]
    task.update(status="in_progress", branch="task/AUTHORITY-001", artifacts=["preserved.py"],
                review_reopen_history=[])
    decision = native_blocker(status, path, "NATIVE_PARSER_ROOT_DEADLINE_EXPIRED", versioned=False)
    status["blockers"].append(deepcopy(status["blockers"][0]))
    status["handoffs"].append({
        "task_id": task["id"], "from": "Codex", "to": "Human/Ops",
        "status": "pending", "message": "pending approval", "created_at": "2026-12-27T21:20:00Z",
    })
    log_path = activity_log_path(path)
    for actor, target in (("Orchestrator", "Codex"), ("Codex", "Claude")):
        with (mock.patch.object(ai_status, "current_actor_validated", return_value=actor),
              mock.patch.object(ai_status, "LOG_FILE", log_path)):
            ai_status.command_retarget_blocker(status, [task["id"], target, "retarget hop", "--index=1"])
    sibling = status["blockers"][1]
    assert task["waiting_for"] == "Orchestrator"
    assert sibling["waiting_for"] == "Claude"
    assert sibling["original_waiting_for"] == "Codex"
    save(path, status)
    before, log = deepcopy(status), log_path.read_bytes()
    runtime = {"workers": {}, "queue": {"events": {}}}
    with dispatch_boundary(config) as (events, audit, launch):
        with pytest.raises(SystemExit, match="another blocker row could come from the same original activity record"):
            orchestrator_note(status, path, "Ambiguous after multi-hop retarget", **decision)
        assert status == before
        assert log_path.read_bytes() == log
        orchestrator_note(status, path, "Approved, resume (ordinary note only)")
        assert status["tasks"][0]["status"] == "blocked"
        for _ in range(3):
            dispatch(config, state=runtime)
    latest = json.loads(path.read_text())
    assert events == []
    assert latest["tasks"][0]["status"] == "blocked"
    assert latest["tasks"][0]["waiting_for"] == "Orchestrator"
    assert latest["blockers"] == before["blockers"]
    assert latest["handoffs"] == before["handoffs"]
    launch.assert_not_called()


@pytest.mark.parametrize("diff_kind", ["created_at", "message", "owner", "task_id"])
def test_multihop_retarget_independent_sibling_allows_candidate_decision(board, diff_kind):
    config, status, path = board
    task = status["tasks"][0]
    task.update(status="in_progress", branch="task/AUTHORITY-001", artifacts=["preserved.py"],
                review_reopen_history=[])
    decision = native_blocker(status, path, "NATIVE_PARSER_ROOT_DEADLINE_EXPIRED", versioned=False)
    sibling = deepcopy(status["blockers"][0])
    if diff_kind == "created_at":
        sibling["created_at"] = "2026-12-27T21:26:30Z"
    elif diff_kind == "message":
        sibling["message"] = sibling["original_message"] = "Separate independent blocker"
    elif diff_kind == "owner":
        sibling["owner"] = "Claude"
    elif diff_kind == "task_id":
        sibling["task_id"] = "OTHER-001"
    sibling.update({
        "waiting_for": "Claude",
        "original_waiting_for": "Codex",
        "retargeted_by": "Codex",
        "retargeted_at": "2026-12-27T21:28:00Z",
        "retarget_reason": "hop 2",
    })
    status["blockers"].append(sibling)
    save(path, status)
    protected = {key: deepcopy(task.get(key)) for key in
                 ("owner", "reviewer", "branch", "artifacts", "review_reopen_history")}
    runtime = {"workers": {}, "queue": {"events": {}}}
    with dispatch_boundary(config) as (events, audit, launch):
        orchestrator_note(status, path, "Exact candidate decision", **decision)
        assert [b["status"] for b in status["blockers"]] == ["resolved", "open"]
        expected_status = "in_progress" if diff_kind == "task_id" else "blocked"
        assert status["tasks"][0]["status"] == expected_status
        for _ in range(3):
            dispatch(config, state=runtime)
    latest = json.loads(path.read_text())
    if diff_kind == "task_id":
        assert [event["task_id"] for event in events] == [task["id"]]
    else:
        assert events == []
    assert [b["status"] for b in latest["blockers"]] == ["resolved", "open"]
    for key, value in protected.items():
        assert latest["tasks"][0].get(key) == value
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
        rows.insert(restore_idx, deepcopy(repair))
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
    config["paths"]["activity_log_rotate_bytes"] = limit
    with (
        mock.patch.object(common, "ROOT", path.parent),
        mock.patch.object(ai_status, "LOG_FILE", log_path),
        mock.patch.object(ai_status, "LOG_ROTATE_MAX_BYTES", limit),
        mock.patch.object(ai_status, "LOG_ROTATE_KEEP_LINES", 2 if rotator == "cli_2" else 0),
    ):
        if rotator == "supervisor":
            common._rotate_activity_log_if_needed(config, log_path)
        else:
            ai_status.maybe_rotate_activity_log(log_path)


def activity_evidence(path):
    """(live, archived, not yet archived) records, each read strictly."""
    def rows(raw):
        return [json.loads(line) for line in common.split_jsonl_lines(raw.decode("utf-8")) if line.strip()]

    with mock.patch.object(ai_status, "LOG_FILE", activity_log_path(path)):
        live = ai_status.load_logs(strict=True)
    archived = [row for item in sorted(path.parent.rglob("*.gz")) for row in rows(gzip.decompress(item.read_bytes()))]
    return live, archived, [row for item in sorted(path.parent.rglob("*.raw")) for row in rows(item.read_bytes())]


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
        assert (archived, len(raw)) == ([], 5)

    rotate_activity_log(config, path, rotator, limit=10**9)
    live, archived, raw = activity_evidence(path)
    assert [row["message"] for row in live].count("Auto-approved Read") == 1
    assert [row["message"] for row in archived] == [*(row["message"] for row in initial), "Auto-approved Read"]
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
            assert activity_evidence(path)[2] == [json.loads(line) for line in (*earlier, wait)]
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
    assert raw == []
    assert archived == [json.loads(line) for line in (*earlier, wait)]
    assert live.count(json.loads(wait)) == 1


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
            assert not list(path.parent.rglob("*.raw"))
        assert_refused_without_change(status, path, decision, "Cannot decide legacy blocker")
        assert_never_dispatches(config, path)
