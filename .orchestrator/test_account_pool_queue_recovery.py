"""Independent bounded admission repro. All auth, launch and external I/O mocked."""
import sys
from pathlib import Path
from unittest import mock

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))
import supervisor
from adapters.base import DeliveryRequest


@pytest.fixture(autouse=True)
def isolated(tmp_path, monkeypatch):
    monkeypatch.setenv("PANTHEON_STATUS_ROOT", str(tmp_path))
    monkeypatch.setenv("ORCH_STATUS_ROOT", str(tmp_path))


def fixture():
    config = {
        "account_pools": {
            "pool_a": {"max_concurrent": 2, "enabled": True},
            "pool_b": {"max_concurrent": 2, "enabled": True},
        },
        "agents": {
            "codex": {"id": "codex", "provider": "codex", "adapter": "codex", "account_pool": "pool_a"},
            "codex2": {"id": "codex2", "provider": "codex2", "adapter": "codex", "account_pool": "pool_b"},
        },
        "providers": {
            "codex": {"delivery_mode": "codex", "quota_group": "codex"},
            "codex2": {"delivery_mode": "codex", "quota_group": "codex"},
        },
    }
    pause = {
        "provider": "codex", "trigger_provider": "codex", "paused_at": "2026-09-11T01:00:00Z",
        "blocked_until": "2099-09-11T03:00:00Z", "worker_run_id": "failed-a",
        "auth_identity_hash": "auth-a", "failure_kind": "quota_terminal",
    }
    state = {
        "workers": {}, "queue": {"events": {}},
        "provider_guardrails": {"dispatch_pauses": {"codex": pause}},
        "account_pool_runtime": {
            "pool_a": {
                "state": "cooldown", "effective_concurrency": 0, "generation": 1,
                "last_failure_at": pause["paused_at"], "last_worker_run_id": "failed-a",
                "next_probe_at": pause["blocked_until"], "auth_identity_hash": "auth-a",
                "failure_kind": "quota_terminal",
            },
            "pool_b": {"state": "healthy", "effective_concurrency": 2, "auth_identity_hash": "auth-a"},
        },
    }
    return config, state


@pytest.mark.parametrize("scenario", ["zero_sibling", "admitted_canary", "independent_auth", "occupied_canary", "manual_delivery", "retry_delivery"])
def test_shared_canary_actual_process_queue_launch(scenario):
    config, state = fixture()
    retry = scenario == "retry_delivery"
    manual = retry or scenario == "manual_delivery"
    if manual:
        scenario = "independent_auth"
    target = "codex" if scenario in {"admitted_canary", "occupied_canary"} else "codex2"
    expected_launches = 1 if scenario in {"admitted_canary", "independent_auth"} else 0
    identity = {"codex": "auth-a", "codex2": "auth-b" if scenario == "independent_auth" else "auth-a"}
    state["account_pool_runtime"]["pool_b"]["auth_identity_hash"] = identity["codex2"]
    if scenario in {"zero_sibling", "occupied_canary"}:
        state["workers"]["active-canary"] = {
            "run_id": "active-canary", "status": "running", "agent_id": "codex",
            "logical_agent_id": "codex", "provider": "codex", "quota_group": "pool_a",
            "task_id": "another-task", "queue_event_id": "another-event", "auth_identity_hash": "auth-a",
        }
    event = {"event_id": "fixture-event", "target_agent": target, "task_id": "fixture-task", "provider": target, "reason": "review_ready_dispatch"}
    request = DeliveryRequest(agent_id=target, provider=target, delivery_mode="codex", message="fixture", task_id="fixture-task", reason="review_ready_dispatch")
    with (
        mock.patch.object(supervisor, "provider_auth_identity_hash", side_effect=lambda _config, provider: identity.get(provider)),
        mock.patch.object(supervisor, "write_activity_log"),
        mock.patch.object(supervisor, "record_worker_runtime_measurement"),
        mock.patch.object(supervisor, "provider_runtime_config_block_reason", return_value=None),
        mock.patch.object(supervisor, "load_status", return_value={}),
        mock.patch.object(supervisor, "task_index_from_status", return_value={}),
        mock.patch.object(supervisor, "load_event_queue", return_value=[event]),
        mock.patch.object(supervisor, "queue_event_is_orphaned", return_value=False),
        mock.patch.object(supervisor, "stale_dispatch_skip_message", return_value=None) as stale,
        mock.patch.object(supervisor, "build_request", return_value=request),
        mock.patch.object(supervisor, "prepare_worker_workspace", return_value=(True, None)),
        mock.patch.object(supervisor, "sync_dispatched_task_status") as sync,
        mock.patch.object(supervisor, "start_worker_for_request", return_value=(True, "fixture-launch", {})) as launch,
    ):
        if manual:
            launch.return_value = (True, "fixture-launch", {"manual_confirmation_required": True})
        assert supervisor.clear_provider_dispatch_pause(config, state, "codex")
        capacity = supervisor.account_pool_effective_concurrency(config, state, target)
        assert capacity == ({"zero_sibling": 0, "admitted_canary": 1, "occupied_canary": 1, "independent_auth": 2}[scenario])
        supervisor.process_queue(config, state, {})
        if manual:
            sync.assert_not_called()
            record = state["queue"]["events"]["fixture-event"]
            assert record["status"] == "manual_pending"
            state["workers"]["fixture-launch"] = worker = {
                "task_id": "fixture-task", "queue_event_id": "fixture-event",
                "run_id": "different-run", "status": "running", "agent_id": target,
            }
            supervisor.process_queue(config, state, {})
            sync.assert_not_called()
            worker.update(run_id="fixture-launch", status="waiting_approval")
            supervisor.process_queue(config, state, {})
            sync.assert_not_called()
            if retry:
                from runtime_state import _rebuild_queue_records
                worker.update(status="fallback", fallback_run_id="next")
                state["workers"]["next"] = worker = dict(
                    worker, status="running", run_id="next", parent_run_id="fixture-launch",
                    fallback_run_id=None,
                )
                _rebuild_queue_records(state, [event])
                record = state["queue"]["events"]["fixture-event"]
                assert record["status"] == "manual_pending"
            worker.update(status="running", logical_agent_id="other")
            supervisor.process_queue(config, state, {})
            sync.assert_not_called()
            worker.update(logical_agent_id=target)
            stale.return_value = "stale"
            supervisor.process_queue(config, state, {})
            sync.assert_not_called()
            stale.return_value = None
            supervisor.process_queue(config, state, {})
            supervisor.process_queue(config, state, {})
            sync.assert_called_once_with(config, event)
            assert record["status"] == "started"
        assert launch.call_count == expected_launches, f"{scenario}: capacity={capacity}, queue={state['queue']}"


@pytest.mark.parametrize("rotated_identity", ["auth-a", "auth-b"])
def test_healthy_pool_rotating_into_recovering_identity_respects_shared_budget(rotated_identity):
    config, state = fixture()
    state["account_pool_runtime"]["pool_b"]["auth_identity_hash"] = "auth-b"
    identity = {"codex": "auth-a", "codex2": "auth-b"}
    with (
        mock.patch.object(supervisor, "provider_auth_identity_hash", side_effect=lambda _config, provider: identity.get(provider)),
        mock.patch.object(supervisor, "write_activity_log"),
    ):
        assert supervisor.clear_provider_dispatch_pause(config, state, "codex")
        assert state["account_pool_runtime"]["pool_a"]["state"] == "recovering"
        assert state["account_pool_runtime"]["pool_b"]["state"] == "healthy"
        identity["codex2"] = rotated_identity
        limits = {agent: supervisor.account_pool_effective_concurrency(config, state, agent) for agent in ("codex", "codex2")}
        if rotated_identity == "auth-a":
            assert sum(limits.values()) <= 1, f"same auth exposed {limits} before canary success"
        else:
            assert limits == {"codex": 1, "codex2": 2}


@pytest.mark.parametrize("scenario", ["zero_sibling", "admitted_canary", "independent_auth", "unspecified_limit"])
@pytest.mark.parametrize("general_guard", [True, False])
def test_shared_canary_actual_ready_dispatch(scenario, general_guard, tmp_path):
    from contextlib import ExitStack

    import dispatch_engine

    config, state = fixture()
    config["paths"] = {key: str(tmp_path / f"{key}.json") for key in ("status_file", "activity_log", "event_queue")}
    config["ready_dispatcher"] = {"helper_execution_lease": {"enabled": False}}
    target = "codex" if scenario == "admitted_canary" else "codex2"
    identity = {"codex": "auth-a", "codex2": "auth-b" if scenario in {"independent_auth", "unspecified_limit"} else "auth-a"}
    state["account_pool_runtime"]["pool_b"]["auth_identity_hash"] = identity["codex2"]
    if scenario == "unspecified_limit":
        config["account_pools"]["pool_b"]["max_concurrent"] = None
    task = {"id": "ready-fixture", "owner": target, "reviewer": "codex" if target == "codex2" else "codex2", "status": "in_progress", "depends_on": []}
    board = {"tasks": [task]}
    events = []
    with ExitStack() as patches:
        patches.enter_context(mock.patch.object(supervisor, "provider_auth_identity_hash", side_effect=lambda _config, provider: identity.get(provider)))
        patches.enter_context(mock.patch.object(supervisor, "write_activity_log"))
        assert supervisor.clear_provider_dispatch_pause(config, state, "codex")
        for name in ("repair_open_task_metadata", "repair_unsubmitted_review_tasks", "reassign_tasks_after_review_churn", "normalize_task_assignment_integrity", "normalize_mainline_task_assignment", "reassign_unavailable_reviewers"):
            patches.enter_context(mock.patch.object(supervisor, name, return_value=False))
        patches.enter_context(mock.patch.object(dispatch_engine, "task_reality_reconcile_is_due", return_value=False))
        patches.enter_context(mock.patch.object(supervisor, "provider_runtime_config_block_reason", return_value=None))
        patches.enter_context(mock.patch.object(supervisor, "load_status", return_value=board))
        patches.enter_context(mock.patch.object(supervisor, "load_event_queue", return_value=[]))
        patches.enter_context(mock.patch.object(supervisor, "commit_canonical_task_transition", return_value=True))
        patches.enter_context(mock.patch.object(supervisor, "queue_delivery_event", side_effect=lambda _config, event: events.append(event) or True))
        if not general_guard:
            # Also verify the dispatcher's own limit checks, independently of
            # the shared front-door guard; None must remain unlimited, zero not.
            patches.enter_context(mock.patch.object(supervisor, "agent_auto_dispatch_block_reason", return_value=None))
        supervisor.dispatch_ready_tasks(config, state, {}, agent_ids_override=[target])
    assert len(events) == (0 if scenario == "zero_sibling" else 1)


def test_healthy_auth_join_recovery_fence_survives_stale_disk_writer(tmp_path):
    import runtime_state

    config, state = fixture()
    config["paths"] = {"state_file": str(tmp_path / "state.json"), "event_queue": str(tmp_path / "queue.jsonl")}
    Path(config["paths"]["event_queue"]).write_text("")
    state["account_pool_runtime"]["pool_b"]["auth_identity_hash"] = "auth-b"
    identity = {"codex": "auth-a", "codex2": "auth-b"}
    with (
        mock.patch.object(supervisor, "provider_auth_identity_hash", side_effect=lambda _config, provider: identity.get(provider)),
        mock.patch.object(supervisor, "write_activity_log"),
    ):
        assert supervisor.clear_provider_dispatch_pause(config, state, "codex")
        runtime_state.save_runtime_state(config, state)
        stale = runtime_state.load_runtime_state(config)
        fresh = runtime_state.load_runtime_state(config)
        identity["codex2"] = "auth-a"
        assert supervisor.account_pool_effective_concurrency(config, fresh, "codex2") == 0
        runtime_state.save_runtime_state(config, fresh)
        runtime_state.save_runtime_state(config, stale)
        saved = runtime_state.load_runtime_state(config)
        assert saved["account_pool_runtime"]["pool_b"]["auth_identity_hash"] == "auth-a"
        assert saved["account_pool_runtime"]["pool_b"]["state"] == "recovering"
        assert supervisor.account_pool_effective_concurrency(config, saved, "codex2") == 0
        assert supervisor.account_pool_effective_concurrency(config, saved, "codex") == 1


def test_recovered_review_does_not_repeat_admission_or_start_twice():
    config, state = fixture()
    task = dict(id="REVIEW-A", status="review", owner="Codex", reviewer="Codex2", depends_on=[])
    index = {task["id"]: task}
    event = supervisor.build_dispatch_event(task, "Codex2", "review_ready_dispatch", index)
    event.update(event_id="ev", task_id="REVIEW-A", event_key=event["key"],
                 target_agent="codex2", target_display_name="Codex2")
    state["workers"]["run"] = dict(run_id="run", queue_event_id="ev", status="running")
    with (
        mock.patch.object(supervisor, "load_event_queue", return_value=[event]),
        mock.patch.object(supervisor, "load_status", return_value={"tasks": [task]}),
        mock.patch.object(supervisor, "task_index_from_status", return_value=index),
        mock.patch.object(supervisor, "stale_dispatch_skip_message", return_value="no longer launchable"),
        mock.patch.object(supervisor, "start_worker_for_request") as launch,
        mock.patch.object(supervisor, "sync_dispatched_task_status") as sync,
    ):
        assert supervisor.process_queue(config, state, {})
        supervisor.process_queue(config, state, {})
    assert state["queue"]["events"]["ev"]["status"] == "started"
    assert state["queue"]["events"]["ev"]["run_id"] == "run"
    launch.assert_not_called()
    sync.assert_called_once_with(config, event)


def test_stale_owner_cannot_start_after_dependency_changes(tmp_path):
    import status_transition
    from dispatch_policy import REASON_OWNED_READY
    config, _ = fixture()
    config["paths"] = {"status_file": str(tmp_path / "board")}
    task = dict(id="A", status="todo", owner="Codex", reviewer="Codex2", depends_on=["B"])
    index = {"A": task, "B": dict(id="B", status="blocked")}
    event = dict(reason=REASON_OWNED_READY, task_id="A", target_agent="codex", target_display_name="Codex")
    with (
        mock.patch.object(status_transition, "_resolve_status_launcher", return_value=(tmp_path / "launcher", None)),
        mock.patch.object(supervisor, "load_status", return_value={"tasks": list(index.values())}),
        mock.patch.object(status_transition, "_task_index_from_status", return_value=index),
        mock.patch.object(status_transition.subprocess, "run", side_effect=AssertionError("stale launch")) as run,
    ):
        assert not status_transition.sync_dispatched_task_status(config, event)
        run.assert_not_called()
