"""A rebuilt merge group cancels its PR's older CI run, and nothing else.

The grouping tests evaluate the ``concurrency`` expressions checked in to
``ci.yml`` with the shared Actions evaluator, so changing the key fails here.
The approval tests drive the real merge_group reconciler. GitHub's own
cancellation is only observable on a live queue and is not claimed here.
"""

from __future__ import annotations

import importlib
import re
from pathlib import Path
from typing import Any
from unittest import mock

import pytest
import yaml

from tests.contract.test_runtime_release_workflow import _actions_expression

ROOT = Path(__file__).resolve().parents[2]
CI_WORKFLOW = yaml.safe_load((ROOT / ".github/workflows/ci.yml").read_text(encoding="utf-8"))

_STARTS_WITH = re.compile(r"startsWith\((?P<name>[\w.]+), '(?P<prefix>[^']*)'\)")


def _evaluate(expression: str, context: dict[str, str]) -> Any:
    """Resolve ``startsWith`` calls, then use the shared evaluator."""
    context = dict(context)

    def resolve(match: re.Match[str]) -> str:
        name = f"starts_with_{len(context)}"
        value = context[match["name"]].casefold()
        context[name] = value.startswith(match["prefix"].casefold())
        return name

    return _actions_expression(_STARTS_WITH.sub(resolve, expression), context)


def _concurrency(event: str, run_id: str, message: str = "") -> tuple[str, bool]:
    """(group, cancel-in-progress) the checked-in workflow gives one run."""
    context = {
        "github.event_name": event,
        "github.run_id": run_id,
        # Actions reads a field the event does not have as an empty string.
        "github.event.merge_group.head_commit.message": message,
    }
    declared = CI_WORKFLOW["concurrency"]
    template = re.fullmatch(r"([^$]*)(\$\{\{.*\}\})", declared["group"])
    assert template, declared["group"]
    group = template[1] + str(_evaluate(template[2], context))
    # GitHub compares group names without case.
    return group.casefold(), _evaluate(declared["cancel-in-progress"], context)


def _message(number: int, branch: str = "task/ODP-A", title: str = "[ReviewBus] ODP-A 標題") -> str:
    return f"Merge pull request #{number} from alfloop-dev/{branch}\n\n{title}"


def test_rebuilt_group_of_the_same_pr_cancels_the_older_run() -> None:
    older, _ = _concurrency("merge_group", "101", _message(2140))
    newer, cancels = _concurrency("merge_group", "102", _message(2140))
    assert newer == older
    assert cancels is True


@pytest.mark.parametrize(
    "other",
    [
        _message(2144),
        # One number is a prefix of the other.
        _message(21401),
        _message(214),
        # Same branch and title, for example a reopened PR.
        _message(2141),
    ],
)
def test_groups_of_different_prs_never_share_a_key(other: str) -> None:
    assert (
        _concurrency("merge_group", "101", _message(2140))[0]
        != _concurrency("merge_group", "102", other)[0]
    )


@pytest.mark.parametrize("message", ["", "[ReviewBus] same title", "Merge branch 'dev'"])
def test_group_message_that_names_no_pr_cancels_nothing(message: str) -> None:
    first, _ = _concurrency("merge_group", "101", message)
    second, _ = _concurrency("merge_group", "102", message)
    assert first != second


@pytest.mark.parametrize("event", ["push", "pull_request"])
def test_push_and_pull_request_runs_are_never_cancelled(event: str) -> None:
    # A push of a merge commit carries the very message a merge group had.
    runs = [
        _concurrency(event, "101", _message(2140)),
        _concurrency(event, "102", _message(2140)),
        _concurrency("merge_group", "103", _message(2140)),
    ]
    assert len({group for group, _ in runs}) == 3
    assert [cancels for _, cancels in runs[:2]] == [False, False]


def test_only_the_workflow_level_rule_can_cancel() -> None:
    assert [name for name, job in CI_WORKFLOW["jobs"].items() if "concurrency" in job] == []


# ----------------------------------------------------------------------------
# What the reconciler makes of the cancelled run
# ----------------------------------------------------------------------------


@pytest.fixture
def reconciler(monkeypatch: pytest.MonkeyPatch) -> Any:
    """The reconciler's own test case: its board, runs and GitHub stub."""
    monkeypatch.syspath_prepend(str(ROOT / "scripts"))
    monkeypatch.syspath_prepend(str(ROOT / ".orchestrator"))
    case = importlib.import_module("test_github_bus").MergeGroupReconciliationTests()
    case.setUp()
    return case


def _reconcile(case: Any, runs: list[dict[str, Any]], commits: dict[str, Any]) -> list[dict[str, Any]]:
    reconciliation = importlib.import_module("github_reconciliation")
    with (
        mock.patch("github_bus.gh_json", side_effect=case._gh(runs=runs, commits=commits)),
        mock.patch("github_reconciliation.write_activity_log") as log,
        mock.patch("status_transition.commit_canonical_task_transition", return_value=True),
        mock.patch("github_reconciliation.runtime_ai_status.emit_task_review_status_check"),
    ):
        reconciliation.reconcile_merge_group_runs(
            case.config, case.bus_state, case.status, "o/r", runs
        )
    return [call.args[1] for call in log.call_args_list]


# `pending` is the state concurrency holds the new run in while the old one ends.
@pytest.mark.parametrize("new_state", ["pending", "queued", "in_progress"])
def test_approval_survives_when_the_newer_group_started_first(reconciler: Any, new_state: str) -> None:
    cancelled = reconciler._failure_run(conclusion="cancelled")
    newer = reconciler._newer_run(status=new_state)
    commits = {reconciler.GROUP_HEAD_NEW: reconciler._group_enrolling_approved_head()}

    entries = _reconcile(reconciler, [cancelled, newer], commits)

    assert reconciler.task["status"] == "review_approved"
    assert reconciler.task["approved_head"] == reconciler.APPROVED_HEAD
    assert reconciler.status["handoffs"] == []
    assert [(e["type"], e["reason"]) for e in entries] == [
        ("merge_group_failure_stale", "pending_group")
    ]


def test_approval_survives_two_rebuilds_in_a_row(reconciler: Any) -> None:
    middle_head = "5ca1ab1e" + "0" * 32
    first = reconciler._failure_run(conclusion="cancelled")
    second = reconciler._failure_run(
        id=34003900000,
        conclusion="cancelled",
        head_sha=middle_head,
        created_at="2026-09-06T01:27:00Z",
        run_started_at="2026-09-06T01:27:00Z",
    )
    newest = reconciler._newer_run(status="pending")
    enrolled = reconciler._group_enrolling_approved_head()
    commits = {reconciler.GROUP_HEAD_NEW: enrolled, middle_head: enrolled}

    entries = _reconcile(reconciler, [newest, second, first], commits)

    assert reconciler.task["status"] == "review_approved"
    assert reconciler.status["handoffs"] == []
    assert [e["superseded_by_run_id"] for e in entries] == [newest["id"], newest["id"]]


def test_cancelled_group_without_a_newer_one_still_returns_to_review(reconciler: Any) -> None:
    """PR #2130 on 2026-12-25: cancelled by hand before any newer group existed."""
    _reconcile(reconciler, [reconciler._failure_run(conclusion="cancelled")], {})
    assert reconciler.task["status"] == "review"
    assert len(reconciler.status["handoffs"]) == 1
