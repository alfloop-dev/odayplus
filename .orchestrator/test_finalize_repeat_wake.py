"""A merged card that cannot be closed must not be woken again for nothing.

DEV-FIX-12E2AFB1B00D44E3 was woken about 150 times between 2026-12-24T23:02Z and
2026-12-25T10:04Z. Its PR had merged, every finalize run ended normally, and each
one reported the same gap it was not allowed to close. These tests drive the
native tick (poll, prune, dispatch, save, reload) against real state and queue
files; only the board read, GitHub and the process table are replaced.
"""

from __future__ import annotations

import copy
import json
import os
import subprocess
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest import mock

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))

import ai_status  # noqa: E402
import common  # noqa: E402
import supervisor  # noqa: E402

dispatch_engine = supervisor.dispatch_engine
status_transition = supervisor.status_transition

TASK_ID = "DEV-FIX-REPEAT-001"
HEAD = "1111111122222222333333334444444455555555"
DEAD_PID = 99999999
PROVIDER_REPORT = {"providers": {"claude": {"ok": True}, "claude2": {"ok": True}}}


class Fleet:
    """One supervisor over real runtime files, with a board the test may edit."""

    def __init__(self, root: Path) -> None:
        self.root = root
        self.pr_ci = ("MERGED", "success")
        self.log = root / "worker.log"
        self.log.write_text("done\n", encoding="utf-8")
        self.config = {
            "paths": {
                "state_file": str(root / "state.json"),
                "event_queue": str(root / "events.jsonl"),
                "activity_log": str(root / "activity.jsonl"),
                "approval_queue": str(root / "approvals.json"),
            },
            "agents": {
                "claude": {"id": "claude", "display_name": "Claude", "provider": "claude", "adapter": "claude_cli"},
                "claude2": {"id": "claude2", "display_name": "Claude2", "provider": "claude2", "adapter": "claude_cli"},
            },
            "providers": {
                "claude": {"delivery_mode": "claude_cli"},
                "claude2": {"delivery_mode": "claude_cli"},
            },
        }
        self.board = {
            "tasks": [
                {
                    "id": TASK_ID,
                    "title": "merged but not closable",
                    "summary_zh": "record the tool PR number before closing",
                    "status": "review_approved",
                    "owner": "Claude",
                    "reviewer": "Claude2",
                    "priority": "P1",
                    "depends_on": ["DEP-1"],
                    "artifacts": ["docs/a.md"],
                    "acceptance": ["recorded"],
                    "approved_head": HEAD,
                    "pr_number": 2112,
                    "next": "PR merged",
                    "last_update": "2026-12-24T22:55:53Z",
                    "note_history": [],
                },
                {"id": "DEP-1", "status": "done", "owner": "Claude", "reviewer": "Claude2", "depends_on": []},
            ]
        }
        self.state = supervisor.load_runtime_state(self.config)
        self.runs = 0

    @property
    def task(self) -> dict:
        return self.board["tasks"][0]

    def note(self, agent: str, message: str, *flags: str) -> dict:
        """`ai-status.sh note`, by its own writer."""
        with (
            mock.patch.dict(os.environ, {"AI_NAME": agent}),
            mock.patch.object(ai_status, "LOG_FILE", self.root / "notes.jsonl"),
            mock.patch.object(ai_status, "status_runtime_config", return_value=self.config),
        ):
            ai_status.command_note(self.board, [TASK_ID, message, *flags])
        return self.task["note_history"][-1]

    def decide(self, note: dict, message: str = "decided; go on") -> None:
        """The Orchestrator's decision on one note."""
        self.note("Orchestrator", message, f"--event-id={note['event_id']}", f"--event-version={note['event_version']}")

    def record_launch(self, event: dict) -> bool:
        """The dispatcher's own launch record, through its real entry and writer."""
        launcher = self.root / "scripts" / "ai-status.sh"
        launcher.parent.mkdir(exist_ok=True)
        launcher.touch(mode=0o700)
        paths = {**self.config["paths"], "status_file": str(self.root / "ai-status.json")}

        def launch(argv: list[str], *, env: dict, **_kwargs) -> subprocess.CompletedProcess:
            assert argv[1:3] == ["note", TASK_ID]
            self.note(env["AI_NAME"], *argv[3:])
            return subprocess.CompletedProcess(argv, 0, "", "")

        with (
            mock.patch.object(supervisor, "load_status", side_effect=lambda *_a, **_k: copy.deepcopy(self.board)),
            mock.patch.object(supervisor, "resolve_task_progress_head", return_value=HEAD),
            mock.patch.object(status_transition.subprocess, "run", side_effect=launch),
        ):
            return status_transition.sync_dispatched_task_status({**self.config, "paths": paths}, event)

    def _commit(self, _config: dict, status: dict, **_kwargs) -> bool:
        """The dispatcher's own board writes land on this board, not on a real one."""
        self.board = copy.deepcopy(status)
        return True

    def events(self) -> list[dict]:
        return supervisor.load_event_queue(self.config)

    def activity(self, kind: str) -> list[dict]:
        path = Path(self.config["paths"]["activity_log"])
        lines = path.read_text(encoding="utf-8").splitlines() if path.exists() else []
        return [entry for entry in map(json.loads, lines) if entry["type"] == kind]

    def tick(self, *, dispatch: bool = True) -> bool:
        """One native pass; whether it woke the finalize owner."""
        before = {event["event_id"] for event in self.events()}
        with (
            mock.patch.object(supervisor, "load_status", side_effect=lambda *_a, **_k: copy.deepcopy(self.board)),
            mock.patch.object(supervisor, "resolve_task_progress_head", return_value=HEAD),
            mock.patch("ai_status.resolve_task_sha", return_value=HEAD),
            mock.patch("ai_status.resolve_task_checkout_sha", return_value=HEAD),
            mock.patch("ai_status.task_pr_ci_status", side_effect=lambda *_a, **_k: self.pr_ci),
            mock.patch.object(dispatch_engine, "commit_canonical_task_transition", side_effect=self._commit),
            mock.patch.object(dispatch_engine, "_commit_advisory_status_transition", side_effect=self._commit),
            mock.patch.object(supervisor, "commit_canonical_task_transition", side_effect=self._commit),
        ):
            # Given a report, the poll does not probe the host's real CLIs. Given
            # none, the dispatch does not look for the host's real workers.
            supervisor.poll_workers(self.config, self.state, provider_report=PROVIDER_REPORT)
            supervisor.prune_event_queue(self.config, self.state)
            if dispatch:
                supervisor.dispatch_ready_tasks(self.config, self.state)
        supervisor.save_runtime_state(self.config, self.state)
        woken = [event for event in self.events() if event["event_id"] not in before]
        assert all(event["reason"] == "owned_finalize_dispatch" for event in woken)
        return bool(woken)

    def restart(self) -> None:
        """Load and save the way `run_once` opens every pass."""
        self.state = supervisor.load_runtime_state(self.config)
        supervisor.save_runtime_state(self.config, self.state)

    def run_worker(self, **outcome) -> dict:
        """Launch the queued wake and let its process end; the next tick settles it."""
        [event] = self.events()
        self.runs += 1
        run_id = f"claude-run-{self.runs}"
        self.state["workers"][run_id] = worker = {
            "run_id": run_id, "task_id": TASK_ID, "queue_event_id": event["event_id"],
            "agent_id": "claude", "logical_agent_id": "claude", "provider": "claude",
            "status": "running", "pid": DEAD_PID, "started_at": supervisor.utc_now(),
            "last_event_at": supervisor.utc_now(), "log_path": str(self.log),
            "runner_status": "completed", "exit_code": 0,
            "request_snapshot": {
                "agent_id": "claude", "provider": "claude", "task_id": TASK_ID,
                "reason": event["reason"], "metadata": copy.deepcopy(event["metadata"]),
            },
            **outcome,
        }
        settled = worker["status"] in {"completed", "failed", "superseded"}
        self.state["queue"]["events"][event["event_id"]] = {
            "status": "completed" if settled else "started", "attempt_count": 1, "run_id": run_id,
            "lease_owner": run_id, "last_attempt_at": supervisor.utc_now(),
        }
        assert self.record_launch(event)
        return worker


@pytest.fixture
def fleet(tmp_path, monkeypatch):
    monkeypatch.setenv("PANTHEON_STATUS_ROOT", str(tmp_path))
    monkeypatch.setenv("ORCH_STATUS_ROOT", str(tmp_path))
    return Fleet(tmp_path)


def test_unchanged_card_is_not_woken_every_tick(fleet: Fleet) -> None:
    wakes = 0
    for _ in range(6):
        if fleet.tick():
            wakes += 1
            fleet.run_worker()
    assert wakes == 1, f"unchanged merged card was woken {wakes} times in 6 ticks"


def _held(fleet: Fleet) -> Fleet:
    """First wake, one normal run that leaves the card open, and the hold it earns."""
    assert fleet.tick(), "the first finalize wake must go out"
    fleet.run_worker()
    assert not fleet.tick(), "an unchanged card was woken again"
    return fleet


def _age_hold(fleet: Fleet, seconds: float) -> None:
    entry = fleet.state["finalize_repeat_holds"][TASK_ID]
    entry["last_at"] = (datetime.now(UTC) - timedelta(seconds=seconds)).isoformat()


def test_hold_expires_into_exactly_one_retry_and_the_wait_is_capped(fleet: Fleet) -> None:
    _held(fleet)
    _age_hold(fleet, 1790)
    assert not fleet.tick()
    _age_hold(fleet, 1810)
    assert fleet.tick()
    assert not fleet.tick(), "the queued retry must not be duplicated"

    # Later repeats wait an hour, and no longer than that however many there were.
    for _ in range(3):
        fleet.run_worker()
        assert not fleet.tick()
        _age_hold(fleet, 3590)
        assert not fleet.tick()
        _age_hold(fleet, 3610)
        assert fleet.tick()


def test_a_long_configured_lease_window_cannot_stop_retries(fleet: Fleet) -> None:
    fleet.config["worker_runtime"] = {"lease_block_retry_after_seconds": 10**9}
    _held(fleet)
    _age_hold(fleet, 3610)
    assert fleet.tick()


@pytest.mark.parametrize("author", ["Orchestrator", "Human/Ops", "Claude2"])
def test_new_instruction_wakes_on_the_next_tick(fleet: Fleet, author: str) -> None:
    _held(fleet)
    note = fleet.note(author, "close without the tool PR number")
    if author != "Orchestrator":
        assert not fleet.tick(), "a note nobody has decided on yet starts no run"
        fleet.decide(note)
    assert fleet.tick()
    fleet.run_worker()
    assert not fleet.tick(), "the instruction was read by that run; it is not new any more"


def test_instruction_left_while_the_worker_runs_is_not_lost(fleet: Fleet) -> None:
    assert fleet.tick()
    fleet.run_worker()
    fleet.note("Orchestrator", "the tool PR is #9")
    assert fleet.tick()


def test_the_launch_record_of_a_finished_run_does_not_stop_the_retry(fleet: Fleet) -> None:
    """The dispatcher signs it as the owner; it must not wait for a decision like an owner's report."""
    _held(fleet)
    fleet.restart()
    _age_hold(fleet, 1810)
    assert fleet.tick()
    assert ai_status.task_undecided_decision_events(fleet.task, state=fleet.board) == []
    assert not [entry for entry in fleet.board.get("handoffs", []) if entry["to"] == "Orchestrator"]
    fleet.restart()
    assert not fleet.tick()
    assert len(fleet.events()) == 1


@pytest.mark.parametrize("message", ["still blocked on the tool PR number", common.finalize_launch_note(TASK_ID)])
def test_worker_note_waits_for_one_decision_then_wakes_once(fleet: Fleet, message: str) -> None:
    """Also when it copies the launch text: only the recorded source tells them apart."""
    fleet.board["_status_write_revision"] = "initial"  # as on a real board; the handover needs it
    assert fleet.tick()
    fleet.run_worker()
    note = fleet.note("Claude", message)
    for _ in range(2):
        assert not fleet.tick()
        fleet.restart()
    [handoff] = [entry for entry in fleet.board["handoffs"] if entry["to"] == "Orchestrator"]
    assert handoff["event_id"] == note["event_id"]
    fleet.decide(note)
    assert fleet.tick()
    fleet.restart()
    assert not fleet.tick()


def _finish_run(fleet: Fleet) -> None:
    """The woken worker ends, the Supervisor restarts, and the card is held."""
    fleet.run_worker()
    assert not fleet.tick()
    fleet.restart()
    assert not fleet.tick() and fleet.events() == []


def _repeat_decision(fleet: Fleet, source: dict, message: str) -> None:
    """Sent again before and after a reload, it starts nothing."""
    for _ in range(2):
        fleet.decide(source, message)
        assert not fleet.tick() and fleet.events() == [], "one decision restored dispatch twice"
        fleet.restart()
        assert not fleet.tick() and fleet.events() == []


def test_a_repeated_decision_does_not_wake_again_but_each_new_event_does(fleet: Fleet) -> None:
    fleet.board["_status_write_revision"] = "initial"
    assert fleet.tick()
    fleet.run_worker()
    sources = []
    for report in ("still blocked on the tool PR number", "the tool PR is not merged"):
        source = fleet.note("Claude", report)
        assert not fleet.tick() and fleet.events() == [], "an undecided event starts no run"
        fleet.decide(source, "use #9 and finish")
        assert fleet.tick(), "a new event may be decided and wakes the owner once"
        _finish_run(fleet)
        sources.append(source)
        # Also the older decision, once another event has been decided after it.
        for decided in sources:
            _repeat_decision(fleet, decided, "use #9 and finish")
    fleet.note("Orchestrator", "the tool PR is #10")
    assert fleet.tick(), "an instruction of its own still wakes"


def test_a_repeated_decision_on_a_review_finding_does_not_wake_the_later_closeout(fleet: Fleet) -> None:
    fleet.board["_status_write_revision"] = "initial"
    fleet.task.update(status="review", review_reopen_count=2)
    with (
        mock.patch.dict(os.environ, {"AI_NAME": "Claude2"}),
        mock.patch.object(ai_status, "LOG_FILE", fleet.root / "notes.jsonl"),
    ):
        ai_status.command_reopen(fleet.board, [TASK_ID, "regression missing", "--reason=review_finding"])
    finding = fleet.task["review_reopen_history"][-1]
    assert finding["is_churn"] and finding["count"] == 3
    assert not fleet.tick() and fleet.events() == []
    assert fleet.task["status"] == "blocked"
    fleet.decide(finding, "repair the regression")
    assert fleet.task["status"] == "in_progress"

    # The repair was approved and merged.
    fleet.task.update(status="review_approved", approved_head=HEAD, next="PR merged")
    assert fleet.tick()
    _finish_run(fleet)
    _repeat_decision(fleet, finding, "repair the regression")


def test_a_repeated_decision_during_the_run_does_not_wake_after_it(fleet: Fleet) -> None:
    fleet.board["_status_write_revision"] = "initial"
    _held(fleet)
    source = fleet.note("Claude", "still blocked on the tool PR number")
    assert not fleet.tick()
    fleet.decide(source)
    assert fleet.tick()
    fleet.run_worker()
    fleet.decide(source)
    assert not fleet.tick()


def test_a_launch_record_needs_the_queued_wake_and_its_fixed_text(fleet: Fleet) -> None:
    assert fleet.tick()
    [event] = fleet.events()
    text = common.finalize_launch_note(TASK_ID)
    for agent, message, source in (
        ("Claude", text, "evt-unknown"),
        ("Claude", text, ""),
        ("Claude", "human sign-off still required", event["event_id"]),
        ("Claude2", text, event["event_id"]),
    ):
        with pytest.raises(SystemExit):
            fleet.note(agent, message, f"--dispatch-event={source}")
    assert fleet.task["note_history"] == []
    assert fleet.record_launch(event)
    assert fleet.task["note_history"][0]["dispatch_event"]["event_id"] == event["event_id"]


@pytest.mark.parametrize(
    "change",
    [
        {"approved_head": "2" * 40},
        {"reviewer": "Codex"},
        {"depends_on": []},
        {"pr_number": 2200},
        {"acceptance": ["the tool PR number is not required"]},
        {"summary_zh": "close without the tool PR number"},
    ],
    ids=lambda change: next(iter(change)),
)
def test_changed_card_wakes_on_the_next_tick(fleet: Fleet, change: dict) -> None:
    _held(fleet)
    fleet.task.update(change)
    with mock.patch("ai_status.is_approved_head_satisfied", return_value=True):
        assert fleet.tick()


def test_dependency_status_change_wakes_on_the_next_tick(fleet: Fleet) -> None:
    fleet.board["tasks"][1]["status"] = "in_progress"
    with mock.patch.object(supervisor, "agent_can_take_task", side_effect=lambda _c, _a, task, **_k: task["id"] == TASK_ID):
        assert fleet.tick()
        fleet.run_worker()
        fleet.board["tasks"][1]["status"] = "in_progress"
        assert not [e for e in fleet.events() if e["task_id"] != TASK_ID]
        fleet.tick()
        assert not fleet.events()
        fleet.board["tasks"][1]["status"] = "done"
        assert fleet.tick()


def test_new_owner_is_woken_at_once(fleet: Fleet) -> None:
    _held(fleet)
    fleet.task.update(owner="Claude2", reviewer="Claude")
    assert fleet.tick()
    assert fleet.events()[-1]["target_agent"] == "claude2"


@pytest.mark.parametrize("change", [("MERGED", "none"), ("MERGED", "pending"), ("OPEN", "success")])
def test_pr_or_ci_change_releases_the_hold_even_after_it_changes_back(fleet: Fleet, change) -> None:
    _held(fleet)
    before, fleet.pr_ci = fleet.pr_ci, change
    woken = fleet.tick()
    # A merged PR whose checks are gone is dispatchable now; the others only once green and merged.
    assert woken is (change == ("MERGED", "none"))
    if not woken:
        fleet.pr_ci = before
        assert fleet.tick()


def test_a_failed_github_read_is_not_a_change(fleet: Fleet) -> None:
    _held(fleet)
    before, fleet.pr_ci = fleet.pr_ci, (None, "unknown")
    assert not fleet.tick()
    fleet.pr_ci = before
    assert not fleet.tick()


def test_status_that_leaves_and_returns_wakes_at_once(fleet: Fleet) -> None:
    _held(fleet)
    fleet.task["status"] = "blocked"
    assert not fleet.tick()
    fleet.task["status"] = "review_approved"
    assert fleet.tick(), "the run already in the history must not hold the card again"


def test_worker_reports_and_dispatcher_records_do_not_move_the_deadline(fleet: Fleet) -> None:
    _held(fleet)
    deadline = fleet.state["finalize_repeat_holds"][TASK_ID]["last_at"]
    fleet.note("Claude", "nothing changed")
    fleet.task.update(next="CI status is unresolved (unknown)", last_update=supervisor.utc_now())
    for _ in range(3):
        assert not fleet.tick()
    assert fleet.state["finalize_repeat_holds"][TASK_ID]["last_at"] == deadline
    assert len(fleet.activity("finalize_repeat_deferred")) == 1


def test_hold_survives_a_restart(fleet: Fleet) -> None:
    _held(fleet)
    fleet.restart()
    assert not fleet.tick()
    # Also once the finished run has aged out of the worker history.
    fleet.state["workers"].clear()
    path = Path(fleet.config["paths"]["state_file"])
    saved = json.loads(path.read_text(encoding="utf-8"))
    path.write_text(json.dumps({**saved, "workers": {}}), encoding="utf-8")
    fleet.restart()
    assert not fleet.tick()
    _age_hold(fleet, 1810)
    assert fleet.tick()


def test_run_settled_just_before_a_restart_still_holds(fleet: Fleet) -> None:
    assert fleet.tick()
    fleet.run_worker()
    assert not fleet.tick(dispatch=False)
    fleet.restart()
    assert not fleet.tick()


@pytest.mark.parametrize(
    "outcome",
    [
        {"status": "failed", "exit_code": 1, "runner_status": "failed"},
        {"status": "superseded"},
        {"status": "completed", "exit_code": None, "runner_status": None},
        {"status": "completed", "exit_code": 143, "runner_status": "terminated"},
    ],
    ids=["failed", "superseded", "no-exit-receipt", "terminated"],
)
def test_interrupted_run_keeps_its_existing_retry(fleet: Fleet, outcome: dict) -> None:
    assert fleet.tick()
    fleet.run_worker(**outcome)
    assert fleet.tick()
    assert not fleet.state.get("finalize_repeat_holds")


QUOTA_BANNERS = {
    "claude": "You've hit your session limit · resets 3pm (UTC)",
    "pi": "Codex error: The usage limit has been reached.",
    "antigravity": "Individual quota reached. Please switch to Gemini models.",
}


@pytest.mark.parametrize("provider", QUOTA_BANNERS)
def test_quota_banner_with_a_zero_exit_pauses_the_provider_and_holds_nothing(fleet: Fleet, provider: str) -> None:
    """The poll settles this run as a quota failure and pauses its provider.

    The run says nothing about whether the card can close, so it leaves no hold:
    the card waits for the provider and for the Supervisor's retry, then is woken
    once.
    """
    # The failure is written down as evidence; keep that out of the checkout.
    fleet.config["paths"]["evidence_dir"] = str(fleet.root / "evidence")
    assert fleet.tick()
    fleet.log.write_text(QUOTA_BANNERS[provider] + "\n", encoding="utf-8")
    run_id = fleet.run_worker(provider=provider)["run_id"]
    assert not fleet.tick(), "the card was woken into a provider that is out of quota"
    assert not fleet.state.get("finalize_repeat_holds")
    settled = fleet.state["workers"][run_id]
    assert (settled["status"], settled["exit_code"]) == ("failed", 0)
    pause = fleet.state["provider_guardrails"]["dispatch_pauses"][provider]
    assert (pause["pause_kind"], pause["worker_run_id"]) == ("quota_terminal", run_id)
    assert datetime.fromisoformat(pause["blocked_until"]) > datetime.now(UTC)

    # The Supervisor allows the retry, then the pause runs out: one new wake. The
    # account of the run that failed carries the same deadline as the pause.
    fleet.task["supervisor_retry"] = run_id
    assert not fleet.tick(), "the retry does not cut the pause short"
    pool = fleet.state["account_pool_runtime"]["claude"]
    pause = fleet.state["provider_guardrails"]["dispatch_pauses"][provider]
    assert pool["next_probe_at"] == pause["blocked_until"]
    pool["next_probe_at"] = pause["blocked_until"] = (datetime.now(UTC) - timedelta(seconds=1)).isoformat()
    assert fleet.tick()
    assert not fleet.tick(), "the queued retry must not be duplicated"
    assert not fleet.state.get("finalize_repeat_holds")


def test_quota_banner_of_another_provider_does_not_lift_the_hold(fleet: Fleet) -> None:
    assert fleet.tick()
    fleet.log.write_text(QUOTA_BANNERS["pi"] + "\n", encoding="utf-8")
    fleet.run_worker()
    assert not fleet.tick(), "the same words in a Claude log are task output"


def test_run_dispatched_before_this_rule_existed_is_not_held(fleet: Fleet) -> None:
    assert fleet.tick()
    worker = fleet.run_worker()
    del worker["request_snapshot"]["metadata"]["task"]["finalize_conditions"]
    assert fleet.tick()


def test_held_finalize_does_not_preempt_a_running_worker(fleet: Fleet) -> None:
    """Or a card nothing will be started for ends the same worker on every poll."""
    other = {"id": "OTHER-1", "status": "in_progress", "owner": "Claude", "reviewer": "Claude2",
             "priority": "P2", "depends_on": []}
    running = {"run_id": "other-run", "task_id": "OTHER-1", "status": "running", "agent_id": "claude",
               "logical_agent_id": "claude", "provider": "claude", "pid": 1,
               "request_snapshot": {"reason": "owned_in_progress_dispatch"}}

    def preempts() -> bool:
        task_map = {task["id"]: task for task in [*copy.deepcopy(fleet.board["tasks"]), other]}
        state = {**fleet.state, "workers": {**fleet.state["workers"], "other-run": running}}
        with (
            mock.patch("ai_status.resolve_task_checkout_sha", return_value=HEAD),
            mock.patch("ai_status.task_pr_ci_status", return_value=("MERGED", "success")),
            mock.patch.object(supervisor, "resolve_task_progress_head", return_value=HEAD),
            mock.patch("worker_workspace.worker_workspace_lease_refusal", return_value=None),
        ):
            return supervisor.higher_priority_ready_task_exists(fleet.config, running, task_map, state)

    _held(fleet)
    assert not preempts()
    fleet.note("Orchestrator", "close it now")
    assert preempts(), "control: the same card preempts once it can really be dispatched"
