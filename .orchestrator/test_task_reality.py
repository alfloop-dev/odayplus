from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import unittest.mock as mock
from copy import deepcopy
from datetime import UTC, datetime
from pathlib import Path

THIS_DIR = os.path.dirname(os.path.abspath(__file__))
# The same bootstrap the sibling orchestrator tests use: DriverTests imports
# dispatch_engine, which imports `ai_status` from scripts/. Run alone, this
# module must not depend on another module's collection having put it there.
SCRIPTS_DIR = os.path.join(os.path.dirname(THIS_DIR), "scripts")
for _path in (SCRIPTS_DIR, THIS_DIR):
    if _path not in sys.path:
        sys.path.insert(0, _path)

import task_reality  # noqa: E402

HEAD = "1111111122222222333333334444444455555555"


def _task(**overrides):
    task = {
        "id": "T-1",
        "status": "in_progress",
        "branch": "task/T-1",
        "pr_number": 10,
    }
    task.update(overrides)
    return task


def _pr(**overrides):
    pr = {
        "number": 10,
        "state": "OPEN",
        "merged": False,
        "headRefName": "task/T-1",
        "isCrossRepository": False,
    }
    pr.update(overrides)
    return pr


def _todo_task(**overrides):
    task = {
        "id": "T-1",
        "status": "todo",
        "branch": "task/T-1",
    }
    task.update(overrides)
    return task


def _board_verdict(task, *, blockers=(), handoffs=()):
    import ai_status

    state = {"blockers": blockers, "handoffs": handoffs}
    return {
        "board_obligation_reason": ai_status.task_unresolved_board_obligation_reason(task, state=state),
        "waiting_for_is_historical": ai_status.waiting_for_is_historical_resolved_pointer(task, state),
    }


def _delivery_evidence_samples() -> dict[str, object]:
    return {
        "pr_number": 812,
        "pr_url": "https://github.com/alfloop-dev/oday-plus/pull/812",
        "pr": "https://github.com/alfloop-dev/oday-plus/pull/812",
        "review_submission": {"pr_number": 812, "remote_sha": HEAD},
        "approved_head": HEAD,
        "last_approved_head": HEAD,
        "review_gate_sha": HEAD,
        "merge_route": {"head": HEAD, "route": "queued", "attempts": 1},
        "delivery": {"verified_head": HEAD},
        "cross_repo_delivery_gate": {"status": "verified"},
        "delivery_blockers": ["awaiting_ci"],
    }


class BranchDriftTests(unittest.TestCase):
    """The drift that produced 341 blocked dispatches over two days.

    `single-runtime-release-0d1603cf` was deleted from the remote when PR #822
    was closed as superseded, while the record still named it, so every lease
    failed `unverifiable_refs: remote task branch is missing`.
    """

    def test_a_deleted_branch_is_repaired_from_the_open_pr(self) -> None:
        task = _task(branch="single-runtime-release-0d1603cf")
        pr = _pr(number=927, headRefName="task/SINGLE-RUNTIME-RELEASE-0D1603CF")

        findings = task_reality.task_reality_findings(
            task, pull_request=pr, branch_exists=False, pr_head_branch_exists=True
        )
        applied = task_reality.apply_task_reality_repairs(task, findings)

        self.assertEqual([f["kind"] for f in findings], ["branch_missing"])
        self.assertTrue(findings[0]["repairable"])
        self.assertEqual(task["branch"], "task/SINGLE-RUNTIME-RELEASE-0D1603CF")
        self.assertEqual(len(applied), 1)
        self.assertEqual(task_reality.unrepairable_summary("T-1", findings), "")

    def test_a_deleted_branch_with_no_open_pr_is_reported_not_guessed(self) -> None:
        """Deriving `task/<ID>` here would invent a branch. That exact invention
        is what held a worktree the fleet could no longer lease."""
        task = _task(branch="gone")

        findings = task_reality.task_reality_findings(
            task, pull_request=None, branch_exists=False
        )
        applied = task_reality.apply_task_reality_repairs(task, findings)

        self.assertFalse(findings[0]["repairable"])
        self.assertEqual(applied, [])
        self.assertEqual(task["branch"], "gone")
        self.assertIn("does not exist on the remote", task_reality.unrepairable_summary("T-1", findings))

    def test_a_resolvable_branch_is_left_alone(self) -> None:
        task = _task()

        findings = task_reality.task_reality_findings(
            task, pull_request=_pr(), branch_exists=True
        )

        self.assertEqual(findings, [])

    def test_a_todo_branch_without_pr_or_delivery_evidence_is_pre_materialization(self) -> None:
        task = _task(status="todo")
        task.pop("pr_number")

        findings = task_reality.task_reality_findings(
            task, pull_request=None, branch_exists=False
        )

        self.assertEqual(findings, [])

    def test_a_todo_branch_with_pr_evidence_stays_fail_closed(self) -> None:
        task = _task(status="todo", pr_number=812)

        findings = task_reality.task_reality_findings(
            task, pull_request=None, branch_exists=False
        )

        self.assertEqual([finding["kind"] for finding in findings], ["branch_missing"])
        self.assertFalse(findings[0]["repairable"])

    def test_a_todo_branch_with_delivery_evidence_stays_fail_closed(self) -> None:
        task = _task(status="todo")
        task.pop("pr_number")
        task["delivery"] = {"verified_head": HEAD}

        findings = task_reality.task_reality_findings(
            task, pull_request=None, branch_exists=False
        )

        self.assertEqual([finding["kind"] for finding in findings], ["branch_missing"])
        self.assertFalse(findings[0]["repairable"])

    def test_every_delivery_evidence_field_keeps_missing_branch_fail_closed(self) -> None:
        samples = _delivery_evidence_samples()
        self.assertEqual(set(samples), set(task_reality.DELIVERY_EVIDENCE_FIELDS))

        for field, value in sorted(samples.items()):
            with self.subTest(field=field):
                task = _todo_task(id="T-EV", branch="task/T-EV", **{field: deepcopy(value)})
                self.assertTrue(task_reality.task_has_delivery_evidence(task))

                results = task_reality.reconcile_tasks(
                    [task],
                    probe=lambda _t: {"pull_request": None, "branch_exists": False},
                )

                self.assertEqual(len(results), 1)
                self.assertEqual([f["kind"] for f in results[0]["findings"]], ["branch_missing"])
                self.assertFalse(results[0]["findings"][0]["repairable"])
                self.assertEqual(results[0]["applied"], [])
                self.assertIn("does not exist on the remote", results[0]["summary"])
                self.assertEqual(task["branch"], "task/T-EV")
                self.assertEqual(task[field], value)

    def test_empty_delivery_fields_and_planning_metadata_stay_pre_materialization(self) -> None:
        for pr_value in (None, 0, False):
            with self.subTest(pr_number=pr_value):
                task = _todo_task(
                    id="T-PLAN",
                    branch="task/T-PLAN",
                    owner="Antigravity2",
                    reviewer="Codex",
                    summary_zh="Planning summary",
                    artifacts=[".orchestrator/test_task_reality.py"],
                    acceptance=["Keep missing branch guard strict"],
                    depends_on=[],
                    next="Assignment created",
                    pr_number=pr_value,
                    pr_url="" if pr_value is None else "   ",
                    pr=pr_value,
                    review_submission={},
                    approved_head="",
                    last_approved_head=None,
                    review_gate_sha="  ",
                    merge_route={},
                    delivery={},
                    cross_repo_delivery_gate={},
                    delivery_blockers=[],
                )
                self.assertFalse(task_reality.task_has_delivery_evidence(task))

                results = task_reality.reconcile_tasks(
                    [task],
                    probe=lambda _t: {"pull_request": None, "branch_exists": False},
                )

                self.assertEqual(results, [])

    def test_continuous_branch_lifecycle_through_reconcile_tasks(self) -> None:
        task = _todo_task(
            id="T-LIFE",
            branch="task/T-LIFE",
            next="Assignment created",
        )

        # 1. Pre-materialization todo with no delivery evidence.
        results = task_reality.reconcile_tasks(
            [task],
            probe=lambda _t: {"pull_request": None, "branch_exists": False},
        )
        self.assertEqual(results, [])
        self.assertEqual(task["branch"], "task/T-LIFE")
        self.assertEqual(task["next"], "Assignment created")

        # 2. in_progress without valid execution or delivery evidence fails closed.
        task["status"] = "in_progress"
        results = task_reality.reconcile_tasks(
            [task],
            probe=lambda _t: {"pull_request": None, "branch_exists": False},
        )
        self.assertEqual(len(results), 1)
        self.assertEqual([f["kind"] for f in results[0]["findings"]], ["branch_missing"])
        self.assertFalse(results[0]["findings"][0]["repairable"])
        self.assertEqual(results[0]["applied"], [])
        self.assertEqual(task["branch"], "task/T-LIFE")

        # 3. After first push: branch exists without PR, and then with open PR on same branch.
        results = task_reality.reconcile_tasks(
            [task],
            probe=lambda _t: {"pull_request": None, "branch_exists": True},
        )
        self.assertEqual(results, [])
        task["pr_number"] = 42
        results = task_reality.reconcile_tasks(
            [task],
            probe=lambda _t: {
                "pull_request": _pr(number=42, state="OPEN", headRefName="task/T-LIFE"),
                "branch_exists": True,
            },
        )
        self.assertEqual(results, [])

        # 4. Remote branch disappears with delivery evidence and no open PR replacement.
        task["delivery"] = {"verified_head": HEAD}
        results = task_reality.reconcile_tasks(
            [task],
            probe=lambda _t: {"pull_request": None, "branch_exists": False},
        )
        self.assertEqual(len(results), 1)
        self.assertEqual([f["kind"] for f in results[0]["findings"]], ["branch_missing"])
        self.assertFalse(results[0]["findings"][0]["repairable"])
        self.assertEqual(results[0]["applied"], [])
        self.assertEqual(task["branch"], "task/T-LIFE")
        self.assertEqual(task["delivery"], {"verified_head": HEAD})

        # 5. Remote branch disappears with a unique open replacement PR.
        replacement_remote_branches = {"task/T-LIFE-V2"}

        def replacement_probe(t: dict[str, object]) -> dict[str, object]:
            return {
                "pull_request": _pr(number=42, state="OPEN", headRefName="task/T-LIFE-V2"),
                "branch_exists": t["branch"] in replacement_remote_branches,
                "pr_head_branch_exists": "task/T-LIFE-V2" in replacement_remote_branches,
            }

        results = task_reality.reconcile_tasks([task], probe=replacement_probe)
        self.assertEqual(len(results), 1)
        self.assertEqual([f["kind"] for f in results[0]["findings"]], ["branch_missing"])
        self.assertTrue(results[0]["findings"][0]["repairable"])
        self.assertEqual(results[0]["summary"], "")
        self.assertEqual(task["branch"], "task/T-LIFE-V2")
        self.assertEqual(
            task_reality.reconcile_tasks([task], probe=replacement_probe),
            [],
        )

    def test_blocked_and_reviewed_missing_branch_stay_fail_closed_and_preserve_approvals(self) -> None:
        blocked = _todo_task(id="T-BLOCKED", status="blocked", branch="task/T-BLOCKED")
        blocked_results = task_reality.reconcile_tasks(
            [blocked],
            probe=lambda _t: {"pull_request": None, "branch_exists": False},
        )
        self.assertEqual([f["kind"] for f in blocked_results[0]["findings"]], ["branch_missing"])
        self.assertFalse(blocked_results[0]["findings"][0]["repairable"])
        self.assertEqual(blocked_results[0]["applied"], [])

        route = {"head": HEAD, "route": "queued", "attempts": 1}
        for status_name in ("review", "review_approved"):
            with self.subTest(status=status_name):
                reviewed = _task(
                    id=f"T-{status_name.upper()}",
                    status=status_name,
                    branch=f"task/T-{status_name.upper()}",
                    pr_number=55,
                    approved_head=HEAD,
                    last_approved_head=HEAD,
                    review_gate_sha=HEAD,
                    merge_route=dict(route),
                )
                results = task_reality.reconcile_tasks(
                    [reviewed],
                    probe=lambda _t: {"pull_request": None, "branch_exists": False},
                )
                self.assertEqual([f["kind"] for f in results[0]["findings"]], ["branch_missing"])
                self.assertFalse(results[0]["findings"][0]["repairable"])
                self.assertEqual(results[0]["applied"], [])
                self.assertEqual(reviewed["status"], status_name)
                self.assertEqual(reviewed["branch"], f"task/T-{status_name.upper()}")
                self.assertEqual(reviewed["approved_head"], HEAD)
                self.assertEqual(reviewed["last_approved_head"], HEAD)
                self.assertEqual(reviewed["review_gate_sha"], HEAD)
                self.assertEqual(reviewed["merge_route"], route)

        gate_missing = _task(
            id="T-GATE",
            status="review_approved",
            branch="task/T-GATE",
            pr_number=56,
            approved_head=HEAD,
            review_gate_sha=HEAD,
            merge_route=dict(route),
        )
        gate_results = task_reality.reconcile_tasks(
            [gate_missing],
            probe=lambda _t: {
                "pull_request": _pr(number=56, state="OPEN", headRefName="task/T-GATE"),
                "branch_exists": True,
                "head_has_review_gate": False,
            },
        )
        self.assertEqual([f["kind"] for f in gate_results[0]["findings"]], ["review_gate_absent"])
        self.assertFalse(gate_results[0]["findings"][0]["repairable"])
        self.assertEqual(gate_results[0]["applied"], [])
        self.assertEqual(gate_missing["status"], "review_approved")
        self.assertEqual(gate_missing["approved_head"], HEAD)
        self.assertEqual(gate_missing["review_gate_sha"], HEAD)
        self.assertEqual(gate_missing["merge_route"], route)

    def test_exact_single_missing_branch_summary_is_repaired_once(self) -> None:
        task = _todo_task(status="in_progress", next="Worker started")
        missing = task_reality.reconcile_tasks(
            [task], probe=lambda _t: {"pull_request": None, "branch_exists": False}
        )
        task["next"] = missing[0]["summary"]
        before = deepcopy(task)

        def probe(t):
            return {"pull_request": None, "branch_exists": True, **_board_verdict(t)}

        results = task_reality.reconcile_tasks([task], probe=probe)

        self.assertEqual(len(results), 1)
        self.assertEqual(results[0]["summary"], "")
        self.assertEqual([f["field"] for f in results[0]["applied"]], ["next"])
        self.assertEqual(task, {k: v for k, v in before.items() if k != "next"})
        self.assertEqual(task_reality.reconcile_tasks([task], probe=probe), [])

    def test_only_a_proven_unpublished_first_execution_keeps_its_progress(self) -> None:
        proven = {"branch_exists": False, "pull_request": None, "unpublished_initial_execution": True}
        progress = {"status": "in_progress", "next": "Worker progress"}

        task = _todo_task(**progress)
        for _ in range(2):
            self.assertEqual(
                task_reality.reconcile_tasks([task], probe=lambda t: {**_board_verdict(t), **proven}), []
            )
        self.assertEqual(task, _todo_task(**progress))

        cases = [
            ("no proof", {}, {"unpublished_initial_execution": False}),
            ("proof is None", {}, {"unpublished_initial_execution": None}),
            ("truthy string is no proof", {}, {"unpublished_initial_execution": "unpublished"}),
            ("truthy number is no proof", {}, {"unpublished_initial_execution": 1}),
            ("PR lookup malformed", {}, {"pull_request": False}),
            ("PR closed", {}, {"pull_request": _pr(state="CLOSED")}),
            ("blocked", {"status": "blocked"}, {}),
            ("in review", {"status": "review"}, {}),
            ("approved", {"status": "review_approved"}, {}),
            ("open board blocker", {}, {"board_obligation_reason": "open blocker waiting for decision"}),
            ("waiting for Human/Ops", {"waiting_for": "Human/Ops"}, {}),
            ("task blocker field", {"blocker": "Awaiting credentials"}, {}),
            ("dispatch hold", {"dispatch_hold_reason": "Awaiting human admission"}, {}),
            *(
                (f"delivery evidence {field}", {field: value}, {})
                for field, value in _delivery_evidence_samples().items()
            ),
        ]
        for name, overrides, reality in cases:
            with self.subTest(case=name):
                candidate = _todo_task(**{**progress, **overrides})
                results = task_reality.reconcile_tasks(
                    [candidate], probe=lambda t, reality=reality: {**_board_verdict(t), **proven, **reality}
                )
                self.assertIn("branch_missing", [f["kind"] for f in results[0]["findings"]])
                self.assertIn("does not exist on the remote", results[0]["summary"])

        # Omitted facts are unknown, not proof.
        for missing_key in ("pull_request", "unpublished_initial_execution", "board_obligation_reason"):
            with self.subTest(missing=missing_key):
                def probe(t, missing_key=missing_key):
                    reality = {**_board_verdict(t), **proven}
                    reality.pop(missing_key)
                    return reality

                results = task_reality.reconcile_tasks([_todo_task(**progress)], probe=probe)
                self.assertEqual([f["kind"] for f in results[0]["findings"]], ["branch_missing"])

    def test_warning_repair_requires_known_remote_and_single_former_cause(self) -> None:
        task = _todo_task(status="in_progress")
        missing = task_reality.task_reality_findings(
            task, pull_request=None, branch_exists=False,
        )
        warning = task_reality.unrepairable_summary(task["id"], missing)
        multi_warning = task_reality.unrepairable_summary(task["id"], [
            *missing,
            {"kind": "another_blocker", "repairable": False, "detail": "manual intervention owed"},
        ])
        cases = [
            ("multiple former causes", {"next": multi_warning}, {"branch_exists": True, "pull_request": None}),
            ("empty reality", {}, {}),
            ("missing answer", {}, {"pull_request": None}),
            ("unknown answer", {}, {"branch_exists": None, "pull_request": None}),
            ("truthy string", {}, {"branch_exists": "unknown", "pull_request": None}),
            ("truthy number", {}, {"branch_exists": 1, "pull_request": None}),
            ("falsy zero", {}, {"branch_exists": 0, "pull_request": None}),
            ("still missing", {}, {"branch_exists": False, "pull_request": None}),
            ("no branch", {"branch": ""}, {"branch_exists": True, "pull_request": None}),
            ("no task id", {"id": ""}, {"branch_exists": True, "pull_request": None}),
            ("missing pull_request", {}, {"branch_exists": True}),
            ("non-dict pull_request", {}, {"branch_exists": True, "pull_request": "unknown"}),
            ("bool pull_request", {}, {"branch_exists": True, "pull_request": False}),
            ("PR returned", {}, {"branch_exists": True, "pull_request": _pr()}),
            ("closed PR", {}, {"branch_exists": True, "pull_request": _pr(state="CLOSED")}),
            ("recovery held", {}, {"branch_exists": True, "pull_request": None, "merge_group_recovery": "unresolved"}),
            ("unrelated progress", {"next": "Worker progress"}, {"branch_exists": True, "pull_request": None}),
            ("blocked status", {"status": "blocked"}, {"branch_exists": True, "pull_request": None}),
            ("blocked waiting Human/Ops", {"status": "blocked", "waiting_for": "Human/Ops"}, {"branch_exists": True, "pull_request": None}),
            ("in_progress waiting Human/Ops", {"waiting_for": "Human/Ops"}, {"branch_exists": True, "pull_request": None}),
            ("in_progress waiting Orchestrator", {"waiting_for": "Orchestrator"}, {"branch_exists": True, "pull_request": None}),
            ("task blocker field", {"blocker": "Awaiting credentials"}, {"branch_exists": True, "pull_request": None}),
            ("task blocked_by field", {"blocked_by": ["T-0"]}, {"branch_exists": True, "pull_request": None}),
            ("task open blockers list", {"blockers": [{"task_id": "T-1", "status": "open", "message": "wait"}]}, {"branch_exists": True, "pull_request": None}),
            ("dispatch hold reason", {"dispatch_hold_reason": "Awaiting human admission"}, {"branch_exists": True, "pull_request": None}),
            ("non_dispatchable true", {"non_dispatchable": True}, {"branch_exists": True, "pull_request": None}),
            ("requires_human_approval", {"requires_human_approval": True}, {"branch_exists": True, "pull_request": None}),
            ("pending human gate_status", {"gate_status": "pending_human_ops"}, {"branch_exists": True, "pull_request": None}),
            ("human continuation approval", {"human_continuation_approval": {"status": "issued"}}, {"branch_exists": True, "pull_request": None}),
            ("probe board obligation", {}, {"branch_exists": True, "pull_request": None, "board_obligation_reason": "open blocker waiting for decision"}),
        ]
        for name, overrides, reality in cases:
            with self.subTest(case=name):
                candidate = {**task, "next": warning, **overrides}
                before = deepcopy(candidate)
                results = task_reality.reconcile_tasks(
                    [candidate], probe=lambda t, reality=reality: {**_board_verdict(t), **reality}
                )
                self.assertEqual(candidate, before)
                self.assertFalse(any(r["applied"] for r in results))

    def test_unknown_branch_preserves_existing_warning_and_native_progress(self) -> None:
        task = _todo_task(status="in_progress")
        missing = task_reality.task_reality_findings(
            task, pull_request=None, branch_exists=False,
        )
        warning = task_reality.unrepairable_summary(task["id"], missing)

        with_warning = {**task, "next": warning}
        before_warning = deepcopy(with_warning)
        self.assertEqual(
            task_reality.reconcile_tasks(
                [with_warning],
                probe=lambda t: {
                    **_board_verdict(t),
                    "branch_exists": None,
                    "pull_request": None,
                    "unpublished_initial_execution": False,
                },
            ),
            [],
        )
        self.assertEqual(with_warning, before_warning)

        with_note = {**task, "next": "Local progress before remote check"}
        before_note = deepcopy(with_note)
        self.assertEqual(
            task_reality.reconcile_tasks(
                [with_note],
                probe=lambda t: {
                    **_board_verdict(t),
                    "branch_exists": None,
                    "pull_request": None,
                    "unpublished_initial_execution": False,
                },
            ),
            [],
        )
        self.assertEqual(with_note, before_note)

        def failing_probe(_t):
            raise RuntimeError("remote lookup failed")

        task["next"] = warning
        self.assertEqual(task_reality.reconcile_tasks([task], probe=failing_probe), [])
        self.assertEqual(task["next"], warning)

    def test_unknown_branch_exists_preserves_independent_checks_without_branch_drift(self) -> None:
        variants = [
            ("omitted", {}),
            ("none", {"branch_exists": None}),
            ("string", {"branch_exists": "unknown"}),
            ("int_one", {"branch_exists": 1}),
            ("int_zero", {"branch_exists": 0}),
        ]
        route = {"head": HEAD, "route": "queued", "attempts": 1}
        for label, branch_probe in variants:
            with self.subTest(variant=label, check="pr_closed_unmerged"):
                task = _task(id="T-CLOSED", branch="task/T-CLOSED", pr_number=10)
                results = task_reality.reconcile_tasks(
                    [task],
                    probe=lambda _t, bp=branch_probe: {
                        "pull_request": _pr(state="CLOSED", merged=False),
                        **bp,
                    },
                )
                self.assertEqual(len(results), 1)
                self.assertEqual([f["kind"] for f in results[0]["findings"]], ["pr_closed_unmerged"])
                self.assertEqual(results[0]["applied"], [])
                self.assertIn("closed without merging", results[0]["summary"])
                self.assertEqual(task["pr_number"], 10)

            with self.subTest(variant=label, check="review_gate_absent"):
                task = _task(
                    id="T-GATE",
                    status="review_approved",
                    branch="task/T-GATE",
                    approved_head=HEAD,
                )
                results = task_reality.reconcile_tasks(
                    [task],
                    probe=lambda _t, bp=branch_probe: {
                        "pull_request": _pr(headRefName="task/T-GATE"),
                        "head_has_review_gate": False,
                        **bp,
                    },
                )
                self.assertEqual(len(results), 1)
                self.assertEqual([f["kind"] for f in results[0]["findings"]], ["review_gate_absent"])
                self.assertEqual(results[0]["applied"], [])

            with self.subTest(variant=label, check="merge_route_after_merge"):
                task = _task(
                    id="T-MERGED",
                    branch="task/T-MERGED",
                    merge_route=dict(route),
                )
                results = task_reality.reconcile_tasks(
                    [task],
                    probe=lambda _t, bp=branch_probe: {
                        "pull_request": _pr(state="MERGED", merged=True, headRefName="task/T-MERGED"),
                        **bp,
                    },
                )
                self.assertEqual(len(results), 1)
                self.assertEqual([f["kind"] for f in results[0]["findings"]], ["merge_route_after_merge"])
                self.assertEqual(len(results[0]["applied"]), 1)
                self.assertNotIn("merge_route", task)

            with self.subTest(variant=label, check="merge_route_recovery_unresolved"):
                task = _task(
                    id="T-RECOV",
                    status="review",
                    branch="task/T-RECOV",
                    merge_route=dict(route),
                )
                results = task_reality.reconcile_tasks(
                    [task],
                    probe=lambda _t, bp=branch_probe: {
                        "pull_request": _pr(state="MERGED", merged=True, headRefName="task/T-RECOV"),
                        "merge_group_recovery": "unresolved",
                        **bp,
                    },
                )
                self.assertEqual(len(results), 1)
                self.assertEqual(
                    [f["kind"] for f in results[0]["findings"]],
                    ["merge_route_recovery_unresolved"],
                )
                self.assertEqual(results[0]["applied"], [])
                self.assertEqual(task["merge_route"], route)

            with self.subTest(variant=label, check="existing_warning_untouched"):
                task = _todo_task(id="T-WARN", status="in_progress", branch="task/T-WARN")
                warning = task_reality.unrepairable_summary(
                    task["id"],
                    task_reality.task_reality_findings(
                        task, pull_request=None, branch_exists=False
                    ),
                )
                task["next"] = warning
                before = deepcopy(task)
                results = task_reality.reconcile_tasks(
                    [task],
                    probe=lambda _t, bp=branch_probe: {"pull_request": None, **bp},
                )
                self.assertEqual(results, [])
                self.assertEqual(task, before)

    def test_missing_pull_request_key_refuses_warning_repair_unlike_explicit_none(self) -> None:
        task = _todo_task(id="T-PRKEY", status="in_progress", branch="task/T-PRKEY")
        warning = task_reality.unrepairable_summary(
            task["id"],
            task_reality.task_reality_findings(
                task, pull_request=None, branch_exists=False
            ),
        )
        task["next"] = warning
        before = deepcopy(task)

        # Direct call omitting pull_request must not treat it as confirmed absent.
        self.assertEqual(task_reality.task_reality_findings(
            task, branch_exists=True, **_board_verdict(task),
        ), [])
        self.assertEqual(task, before)

        # reconcile_tasks without "pull_request" key must leave the warning intact.
        self.assertEqual(
            task_reality.reconcile_tasks([task], probe=lambda t: {"branch_exists": True, **_board_verdict(t)}),
            [],
        )
        self.assertEqual(task, before)

        # Explicit pull_request=None clears the exact obsolete warning once.
        probe_absent = lambda t: {"branch_exists": True, "pull_request": None, **_board_verdict(t)}  # noqa: E731
        results = task_reality.reconcile_tasks([task], probe=probe_absent)
        self.assertEqual(len(results), 1)
        self.assertEqual([f["kind"] for f in results[0]["findings"]], ["branch_missing_resolved"])
        self.assertEqual([f["field"] for f in results[0]["applied"]], ["next"])
        self.assertNotIn("next", task)
        self.assertEqual(task_reality.reconcile_tasks([task], probe=probe_absent), [])

        # Benign/resolved metadata must not block clearing the exact obsolete warning.
        benign = _todo_task(
            id="T-BENIGN",
            status="in_progress",
            branch="task/T-BENIGN",
            non_dispatchable=False,
            waiting_for="",
            blockers=[{"task_id": "T-BENIGN", "status": "resolved"}],
        )
        benign_warning = task_reality.unrepairable_summary(
            benign["id"],
            task_reality.task_reality_findings(
                benign, pull_request=None, branch_exists=False
            ),
        )
        benign["next"] = benign_warning
        probe_resolved = lambda _t: {  # noqa: E731
            "branch_exists": True,
            "pull_request": None,
            **_board_verdict(_t),
        }
        benign_results = task_reality.reconcile_tasks([benign], probe=probe_resolved)
        self.assertEqual(len(benign_results), 1)
        self.assertEqual(
            [f["kind"] for f in benign_results[0]["findings"]],
            ["branch_missing_resolved"],
        )
        self.assertNotIn("next", benign)
        self.assertEqual(task_reality.reconcile_tasks([benign], probe=probe_resolved), [])

    def test_current_unresolved_findings_prevent_warning_repair(self) -> None:
        task = _todo_task(status="in_progress")
        warning = task_reality.unrepairable_summary(task["id"], task_reality.task_reality_findings(
            task, pull_request=None, branch_exists=False,
        ))
        task.update(status="review_approved", approved_head=HEAD, next=warning)
        before = deepcopy(task)
        findings = task_reality.task_reality_findings(
            task, pull_request=None, branch_exists=True, head_has_review_gate=False,
        )
        self.assertEqual([f["kind"] for f in findings], ["review_gate_absent"])
        self.assertEqual(task_reality.apply_task_reality_repairs(task, findings), [])
        self.assertEqual(task, before)

    def test_board_verdict_and_verify_automated_open_blocker_shape(self) -> None:
        task = _todo_task(id="T-BB", status="in_progress", branch="task/T-BB", owner="Antigravity2")
        warning = task_reality.unrepairable_summary(
            task["id"],
            task_reality.task_reality_findings(task, pull_request=None, branch_exists=False),
        )
        valid_auto = {
            "status": "passed",
            "tier": "tier0",
            "evidence_ref": "evidence://tier0",
            "summary": "Tier0 verified",
            "verified_by": "Antigravity2",
            "verified_at": "2026-12-27T06:00:00Z",
        }

        # Post-verify_automated shape: status=in_progress, waiting_for removed,
        # valid tier0 automated verification present, but same-task open blocker remains.
        open_same = {
            **task,
            "next": warning,
            "acceptance_tier": "tier0",
            "automated_verification": deepcopy(valid_auto),
        }
        before_open = deepcopy(open_same)
        open_blocker = [
            {
                "task_id": "T-BB",
                "owner": "Antigravity2",
                "waiting_for": "Human/Ops",
                "message": "waiting",
                "status": "open",
                "created_at": "2026-12-27T05:00:00Z",
            }
        ]
        results = task_reality.reconcile_tasks(
            [open_same],
            probe=lambda _t: {
                "pull_request": None,
                "branch_exists": True,
                **_board_verdict(_t, blockers=open_blocker),
            },
        )
        self.assertEqual(results, [])
        self.assertEqual(open_same, before_open)

        # A partial probe cannot authorize erasing progress. Only an explicit
        # None is clear; malformed verdicts and unproven worker history refuse.
        for label, verdict in (
            ("missing", {}),
            ("false", {"board_obligation_reason": False}),
            ("empty", {"board_obligation_reason": ""}),
            ("list", {"board_obligation_reason": []}),
            ("unreadable", {"board_obligation_reason": "unreadable board obligations"}),
            ("worker_wait", {"board_obligation_reason": None, "waiting_for_is_historical": False}),
            ("truthy_history", {"board_obligation_reason": None, "waiting_for_is_historical": 1}),
        ):
            with self.subTest(case=label):
                candidate = {**task, "next": warning}
                if "history" in label or label == "worker_wait":
                    candidate["waiting_for"] = "Claude"
                before_bad = deepcopy(candidate)
                results = task_reality.reconcile_tasks(
                    [candidate],
                    probe=lambda _t, v=verdict: {"pull_request": None, "branch_exists": True, **v},
                )
                self.assertEqual(results, [])
                self.assertEqual(candidate, before_bad)

        # Same-task resolved blocker (no waiting_for) clears obsolete warning once.
        candidate = {**task, "next": warning}
        probe = lambda _t: {  # noqa: E731
            "pull_request": None,
            "branch_exists": True,
            **_board_verdict(_t, blockers=[{
                "task_id": "T-BB", "owner": "Antigravity2", "waiting_for": "Human/Ops",
                "status": "resolved", "resolved_at": "2026-12-27T05:30:00Z",
            }]),
        }
        results = task_reality.reconcile_tasks([candidate], probe=probe)
        self.assertEqual([f["kind"] for f in results[0]["findings"]], ["branch_missing_resolved"])
        self.assertNotIn("next", candidate)
        self.assertEqual(task_reality.reconcile_tasks([candidate], probe=probe), [])

        # Other-task open blocker does not block clearing T-BB's obsolete warning.
        other_open = {**task, "next": warning}
        other_probe = lambda _t: {  # noqa: E731
            "pull_request": None,
            "branch_exists": True,
            **_board_verdict(_t, blockers=[{
                "task_id": "T-OTHER", "owner": "Claude", "waiting_for": "Human/Ops", "status": "open",
            }]),
        }
        other_results = task_reality.reconcile_tasks([other_open], probe=other_probe)
        self.assertEqual([f["kind"] for f in other_results[0]["findings"]], ["branch_missing_resolved"])
        self.assertNotIn("next", other_open)
        self.assertEqual(task_reality.reconcile_tasks([other_open], probe=other_probe), [])

    def test_historical_waiting_for_requires_matching_resolved_board_blocker(self) -> None:
        base = _todo_task(
            id="T-HIST",
            status="in_progress",
            branch="task/T-HIST",
            owner="Antigravity2",
            waiting_for="Human/Ops",
        )
        warning = task_reality.unrepairable_summary(
            base["id"],
            task_reality.task_reality_findings(base, pull_request=None, branch_exists=False),
        )
        resolved = {
            "task_id": "T-HIST",
            "owner": "Antigravity2",
            "waiting_for": "Human/Ops",
            "status": "resolved",
            "resolved_at": "2026-12-27T05:45:00Z",
        }
        unrelated_open = {
            "task_id": "T-OTHER",
            "owner": "Claude",
            "waiting_for": "Human/Ops",
            "status": "open",
        }

        # Valid blocker -> start historical waiting_for clears obsolete warning once
        # while retaining waiting_for as historical context.
        candidate = {**base, "next": warning}
        probe_valid = lambda _t: {  # noqa: E731
            "pull_request": None,
            "branch_exists": True,
            **_board_verdict(_t, blockers=[resolved, unrelated_open]),
        }
        results = task_reality.reconcile_tasks([candidate], probe=probe_valid)
        self.assertEqual([f["kind"] for f in results[0]["findings"]], ["branch_missing_resolved"])
        self.assertEqual([f["field"] for f in results[0]["applied"]], ["next"])
        self.assertNotIn("next", candidate)
        self.assertEqual(candidate["waiting_for"], "Human/Ops")
        self.assertEqual(task_reality.reconcile_tasks([candidate], probe=probe_valid), [])

        # Shared historical proof, not a second latest-blocker/creator rule.
        refusal_cases = [
            ("empty_blockers", {}, []),
            ("only_other_task_resolved", {}, [{**resolved, "task_id": "T-OTHER"}]),
            ("mismatched_waiting_for", {}, [{**resolved, "waiting_for": "Orchestrator"}]),
            (
                "earlier_open_later_resolved",
                {},
                [{**resolved, "status": "open", "resolved_at": ""}, deepcopy(resolved)],
            ),
            (
                "earlier_resolved_later_open",
                {},
                [deepcopy(resolved), {**resolved, "status": "open", "resolved_at": ""}],
            ),
        ]
        for label, overrides, blockers in refusal_cases:
            with self.subTest(case=label):
                refused = {**base, "next": warning, **overrides}
                before = deepcopy(refused)
                res = task_reality.reconcile_tasks(
                    [refused],
                    probe=lambda t, bb=blockers: {
                        "pull_request": None, "branch_exists": True, **_board_verdict(t, blockers=bb),
                    },
                )
                self.assertEqual(res, [])
                self.assertEqual(refused, before)

    def test_canonical_human_gate_soft_and_hard_rules(self) -> None:
        base = _todo_task(id="T-GATE-RULES", status="in_progress", branch="task/T-GATE-RULES")
        warning = task_reality.unrepairable_summary(
            base["id"],
            task_reality.task_reality_findings(base, pull_request=None, branch_exists=False),
        )
        valid_auto = lambda tier: {  # noqa: E731
            "status": "passed",
            "tier": tier,
            "evidence_ref": f"evidence://{tier}",
            "summary": f"{tier} verified",
            "verified_by": "Antigravity2",
            "verified_at": "2026-12-27T06:00:00Z",
        }
        soft_gates = [
            ("deployment_gate", {"deployment_gate": {"required": True}}),
            ("external_data_gate", {"external_data_gate": {"required": True}}),
            ("human_gate", {"human_gate": {"required": True}}),
            ("task_class_human_gate", {"task_class": "human_gate"}),
            ("non_dispatchable", {"non_dispatchable": True}),
            ("requires_human_approval", {"requires_human_approval": True}),
            ("human_required_roles", {"human_required_roles": ["Human/Ops"]}),
            ("pending_human_status", {"gate_status": "pending_human_ops"}),
        ]
        probe_present = lambda t: {"pull_request": None, "branch_exists": True, **_board_verdict(t)}  # noqa: E731

        for name, gate_fields in soft_gates:
            # Without automated verification, soft gate keeps warning intact.
            with self.subTest(gate=name, state="unverified"):
                candidate = {**base, "next": warning, **deepcopy(gate_fields)}
                before = deepcopy(candidate)
                self.assertEqual(task_reality.reconcile_tasks([candidate], probe=probe_present), [])
                self.assertEqual(candidate, before)

            # With valid tier0/tier1 automated verification, canonical rule clears soft gate.
            for tier in ("tier0", "tier1"):
                with self.subTest(gate=name, state=f"cleared_{tier}"):
                    candidate = {
                        **base,
                        "next": warning,
                        **deepcopy(gate_fields),
                        "acceptance_tier": tier,
                        "automated_verification": valid_auto(tier),
                    }
                    results = task_reality.reconcile_tasks([candidate], probe=probe_present)
                    self.assertEqual(
                        [f["kind"] for f in results[0]["findings"]],
                        ["branch_missing_resolved"],
                    )
                    self.assertNotIn("next", candidate)
                    for field, val in gate_fields.items():
                        self.assertEqual(candidate[field], val)
                    self.assertEqual(task_reality.reconcile_tasks([candidate], probe=probe_present), [])

            # tier2 or incomplete automated verification does not clear soft gate.
            for bad_label, extra in (
                ("tier2", {"acceptance_tier": "tier2", "automated_verification": valid_auto("tier0")}),
                (
                    "not_passed",
                    {
                        "acceptance_tier": "tier0",
                        "automated_verification": {**valid_auto("tier0"), "status": "failed"},
                    },
                ),
                (
                    "missing_evidence_ref",
                    {
                        "acceptance_tier": "tier0",
                        "automated_verification": {**valid_auto("tier0"), "evidence_ref": ""},
                    },
                ),
            ):
                with self.subTest(gate=name, state=bad_label):
                    candidate = {**base, "next": warning, **deepcopy(gate_fields), **extra}
                    before = deepcopy(candidate)
                    self.assertEqual(task_reality.reconcile_tasks([candidate], probe=probe_present), [])
                    self.assertEqual(candidate, before)

        # Non-waivable hard gates stay fail-closed even with valid tier0 automated verification.
        for hard_field in ("credentials_gate", "credential_gate", "production_gate"):
            with self.subTest(hard_gate=hard_field):
                candidate = {
                    **base,
                    "next": warning,
                    hard_field: {"required": True},
                    "acceptance_tier": "tier0",
                    "automated_verification": valid_auto("tier0"),
                }
                before = deepcopy(candidate)
                self.assertEqual(task_reality.reconcile_tasks([candidate], probe=probe_present), [])
                self.assertEqual(candidate, before)

    def test_a_closed_pr_does_not_supply_a_branch(self) -> None:
        """A closed PR's head ref is usually deleted too, so adopting it would
        replace one dead name with another."""
        task = _task(branch="gone")
        pr = _pr(number=822, state="CLOSED", headRefName="single-runtime-release-0d1603cf")

        findings = task_reality.task_reality_findings(
            task, pull_request=pr, branch_exists=False, pr_head_branch_exists=True
        )

        branch_findings = [f for f in findings if f["kind"] == "branch_missing"]
        self.assertFalse(branch_findings[0]["repairable"])
        self.assertEqual(task["branch"], "gone")


class ClosedPullRequestTests(unittest.TestCase):
    def test_a_closed_unmerged_pr_is_reported_never_replaced(self) -> None:
        """Which PR superseded it is recorded in a comment, another branch, or
        nowhere. Not derivable, so not decided here."""
        task = _task()
        pr = _pr(state="CLOSED", merged=False)

        findings = task_reality.task_reality_findings(
            task, pull_request=pr, branch_exists=True
        )
        applied = task_reality.apply_task_reality_repairs(task, findings)

        kinds = [f["kind"] for f in findings]
        self.assertIn("pr_closed_unmerged", kinds)
        self.assertEqual(applied, [])
        self.assertEqual(task["pr_number"], 10)

    def test_a_merged_pr_is_not_reported(self) -> None:
        task = _task()

        findings = task_reality.task_reality_findings(
            task, pull_request=_pr(state="CLOSED", merged=True), branch_exists=True
        )

        self.assertEqual([f["kind"] for f in findings], [])


class MergeRouteTests(unittest.TestCase):
    def test_a_route_record_is_dropped_once_the_pr_merges(self) -> None:
        task = _task(merge_route={"head": HEAD, "route": "queued", "attempts": 1})

        findings = task_reality.task_reality_findings(
            task, pull_request=_pr(state="CLOSED", merged=True), branch_exists=True
        )
        applied = task_reality.apply_task_reality_repairs(task, findings)

        self.assertEqual([f["kind"] for f in findings], ["merge_route_after_merge"])
        self.assertEqual(len(applied), 1)
        self.assertNotIn("merge_route", task)

    def test_a_route_record_on_an_open_pr_is_left_to_the_routing_path(self) -> None:
        """Expiry and the attempt cap live in `route_approved_pr_to_merge`.
        Duplicating that judgement here would give two components an opinion."""
        task = _task(merge_route={"head": HEAD, "route": "queued", "attempts": 1})

        findings = task_reality.task_reality_findings(
            task, pull_request=_pr(), branch_exists=True
        )

        self.assertEqual(findings, [])
        self.assertIn("merge_route", task)

    def test_a_route_bound_to_a_merge_group_recovery_survives_the_merge(self) -> None:
        """The route is the admission record the owed reviewer decision is bound
        to; the merge does not release it, the reviewer's decision does."""
        route = {"head": HEAD, "route": "queued", "attempts": 2, "at": "2026-09-06T01:20:00Z"}
        task = _task(status="review", merge_route=dict(route))

        findings = task_reality.task_reality_findings(
            task, pull_request=_pr(state="MERGED", merged=True), branch_exists=True,
            merge_group_recovery=True,
        )
        task_reality.apply_task_reality_repairs(task, findings)

        self.assertEqual(findings, [])
        self.assertEqual(task["merge_route"], route)

        results = task_reality.reconcile_tasks(
            [task],
            probe=lambda _t: {
                "pull_request": _pr(state="MERGED", merged=True),
                "branch_exists": True,
                "merge_group_recovery": True,
            },
        )
        self.assertEqual(results, [])
        self.assertEqual(task["merge_route"], route)

    def test_an_unresolved_merge_group_recovery_keeps_the_route_and_reports_it(self) -> None:
        """A pending failure cause the shared rule cannot resolve is not an
        ordinary merge: the route is kept as its evidence and reported."""
        route = {"head": HEAD, "route": "queued", "attempts": 2, "at": "2026-09-06T01:20:00Z"}
        task = _task(status="review", merge_route=dict(route))

        results = task_reality.reconcile_tasks(
            [task],
            probe=lambda _t: {
                "pull_request": _pr(state="MERGED", merged=True),
                "branch_exists": True,
                "merge_group_recovery": "unresolved",
            },
        )

        self.assertEqual([f["kind"] for f in results[0]["findings"]], ["merge_route_recovery_unresolved"])
        self.assertFalse(results[0]["findings"][0]["repairable"])
        self.assertEqual(results[0]["applied"], [])
        self.assertIn("route is kept", results[0]["summary"])
        self.assertEqual(task["merge_route"], route)

        # The same record without a recovery hold is released as before.
        for hold in ("", False, None):
            with self.subTest(hold=hold):
                ordinary = _task(status="review", merge_route=dict(route))
                findings = task_reality.task_reality_findings(
                    ordinary, pull_request=_pr(state="MERGED", merged=True), branch_exists=True,
                    merge_group_recovery=hold or False,
                )
                self.assertEqual([f["kind"] for f in findings], ["merge_route_after_merge"])


class ReviewGateTests(unittest.TestCase):
    def test_a_missing_review_gate_is_reported_never_stamped(self) -> None:
        """PR #641 sat blocked because its head carried no status at all.
        Emitting one is a governance act and stays with a reviewer."""
        task = _task(status="review_approved", approved_head=HEAD)

        findings = task_reality.task_reality_findings(
            task, pull_request=_pr(), branch_exists=True, head_has_review_gate=False
        )
        applied = task_reality.apply_task_reality_repairs(task, findings)

        self.assertEqual([f["kind"] for f in findings], ["review_gate_absent"])
        self.assertFalse(findings[0]["repairable"])
        self.assertEqual(applied, [])
        self.assertIn("a reviewer must re-emit it", task_reality.unrepairable_summary("T-1", findings))

    def test_an_unprobed_gate_is_not_a_finding(self) -> None:
        task = _task(status="review_approved", approved_head=HEAD)

        findings = task_reality.task_reality_findings(
            task, pull_request=_pr(), branch_exists=True, head_has_review_gate=None
        )

        self.assertEqual(findings, [])


class ScopeTests(unittest.TestCase):
    def test_a_terminal_task_is_never_rewritten(self) -> None:
        """A done task's fields are history."""
        task = _task(status="done", branch="gone")

        findings = task_reality.task_reality_findings(
            task, pull_request=None, branch_exists=False
        )

        self.assertEqual(findings, [])
        self.assertEqual(task["branch"], "gone")

    def test_a_failing_probe_leaves_the_record_alone(self) -> None:
        """An unanswered lookup is not evidence of drift."""

        def probe(_task):
            raise RuntimeError("gh is unreachable")

        task = _task(branch="gone")
        results = task_reality.reconcile_tasks([task], probe=probe)

        self.assertEqual(results, [])
        self.assertEqual(task["branch"], "gone")

    def test_reconcile_reports_only_tasks_that_drifted(self) -> None:
        clean = _task(id="T-CLEAN")
        drifted = _task(id="T-DRIFT", branch="gone")

        def probe(task):
            if task["id"] == "T-CLEAN":
                return {"pull_request": _pr(), "branch_exists": True}
            return {
                "pull_request": _pr(number=99, headRefName="task/T-DRIFT"),
                "branch_exists": False,
                "pr_head_branch_exists": True,
            }

        results = task_reality.reconcile_tasks([clean, drifted], probe=probe)

        self.assertEqual([r["task_id"] for r in results], ["T-DRIFT"])
        self.assertEqual(drifted["branch"], "task/T-DRIFT")

    def test_repeated_reconcile_tasks_is_idempotent_and_preserves_approvals_and_route(self) -> None:
        route = {"head": HEAD, "route": "queued", "attempts": 1}
        approved = _task(
            id="T-APPROVED",
            status="review_approved",
            branch="task/T-APPROVED",
            pr_number=60,
            approved_head=HEAD,
            review_gate_sha=HEAD,
            merge_route=dict(route),
        )
        snapshot = deepcopy(approved)

        first = task_reality.reconcile_tasks(
            [approved],
            probe=lambda _t: {"pull_request": None, "branch_exists": False},
        )
        second = task_reality.reconcile_tasks(
            [approved],
            probe=lambda _t: {"pull_request": None, "branch_exists": False},
        )

        self.assertEqual(first[0]["applied"], [])
        self.assertEqual(second[0]["applied"], [])
        self.assertEqual(first[0]["summary"], second[0]["summary"])
        self.assertEqual(approved, snapshot)

        repairable = _task(id="T-REPAIR", branch="task/T-OLD", pr_number=61)
        remote_branches = {"task/T-NEW"}

        def repair_probe(task: dict[str, object]) -> dict[str, object]:
            return {
                "pull_request": _pr(number=61, state="OPEN", headRefName="task/T-NEW"),
                "branch_exists": task["branch"] in remote_branches,
                "pr_head_branch_exists": "task/T-NEW" in remote_branches,
            }

        repaired_first = task_reality.reconcile_tasks([repairable], probe=repair_probe)
        repaired_second = task_reality.reconcile_tasks([repairable], probe=repair_probe)

        self.assertEqual(len(repaired_first[0]["applied"]), 1)
        self.assertEqual(repairable["branch"], "task/T-NEW")
        self.assertEqual(repaired_second, [])


class DriverTests(unittest.TestCase):
    """The dispatch-side driver, which is where a repair could become damage."""

    def setUp(self) -> None:
        import dispatch_engine

        # Loaded here, not first inside a case that patches `common.ROOT`: it would
        # keep that case's deleted directory as its own ROOT for all later ones.
        import github_bus  # noqa: F401

        self.dispatch_engine = dispatch_engine

    def _local_repo_config(self) -> tuple[dict, str]:
        slug = self.dispatch_engine._this_repository_slug()
        self.assertTrue(slug, "local checkout origin slug must resolve")
        return {"github_bus": {"repo": slug}}, str(slug)

    def _serve_as_github(self, origin: Path, slug: str) -> None:
        """Let the bare repository ``origin`` stand for ``slug`` on GitHub: its URL names it, and it answers for that."""
        import github_bus

        url = f"https://github.com/{slug}.git"
        real_url, real_urls, real_network = (
            self.dispatch_engine._origin_url,
            self.dispatch_engine._origin_remote_urls,
            github_bus.run_git_network_process,
        )
        self.enterContext(mock.patch.object(
            self.dispatch_engine, "_origin_url",
            side_effect=lambda: url if real_url() == str(origin) else real_url(),
        ))

        def _origin_remote_urls_stub(repo_root: Path, **kwargs):
            urls = real_urls(repo_root, **kwargs)
            if urls is None:
                return None
            fetch_urls, push_urls = urls
            if len(fetch_urls) == 1 and len(push_urls) == 1:
                try:
                    if (
                        Path(fetch_urls[0]).resolve() == origin.resolve()
                        and Path(push_urls[0]).resolve() == origin.resolve()
                    ):
                        return (url,), (url,)
                except (OSError, RuntimeError, ValueError):
                    pass
            return urls

        self.enterContext(mock.patch.object(
            self.dispatch_engine, "_origin_remote_urls",
            side_effect=_origin_remote_urls_stub,
        ))
        self.enterContext(mock.patch.object(
            github_bus, "run_git_network_process",
            side_effect=lambda args, **kwargs: real_network([arg.replace(url, str(origin)) for arg in args], **kwargs),
        ))

    def test_reconcile_is_due_when_it_has_never_run(self) -> None:
        self.assertTrue(self.dispatch_engine.task_reality_reconcile_is_due({}))

    def test_reconcile_is_not_due_again_immediately(self) -> None:
        from datetime import UTC, datetime, timedelta

        recent = (datetime.now(UTC) - timedelta(seconds=60)).strftime("%Y-%m-%dT%H:%M:%SZ")
        state = {"task_reality_reconciled_at": recent}

        self.assertFalse(
            self.dispatch_engine.task_reality_reconcile_is_due(state, interval_seconds=900.0)
        )
        self.assertTrue(
            self.dispatch_engine.task_reality_reconcile_is_due(state, interval_seconds=1.0)
        )

    def test_probe_uses_shared_obligation_and_history_on_the_same_snapshot(self) -> None:
        config, _ = self._local_repo_config()
        task = _todo_task(status="in_progress", waiting_for="Ops")
        task["next"] = task_reality.unrepairable_summary(task["id"], task_reality.task_reality_findings(
            task, pull_request=None, branch_exists=False,
        ))
        status = {"tasks": [task], "blockers": [{
            "task_id": task["id"], "status": "resolved", "waiting_for": "Human/Ops",
            "owner": "Orchestrator",
        }], "handoffs": []}
        runtime = self.dispatch_engine.runtime_ai_status
        with mock.patch.object(
            self.dispatch_engine, "_remote_branch_names", return_value={task["branch"]}
        ), mock.patch.object(
            runtime, "task_unresolved_board_obligation_reason",
            wraps=runtime.task_unresolved_board_obligation_reason,
        ) as obligation, mock.patch.object(
            runtime, "waiting_for_is_historical_resolved_pointer",
            wraps=runtime.waiting_for_is_historical_resolved_pointer,
        ) as history, mock.patch.object(
            self.dispatch_engine, "write_activity_log", create=True,
        ), mock.patch.object(self.dispatch_engine, "commit_canonical_task_transition") as commit:
            self.assertTrue(self.dispatch_engine.reconcile_task_reality(config, status))
        obligation.assert_called_once_with(task, state=status)
        self.assertIs(obligation.call_args.kwargs["state"], status)
        self.assertTrue(history.called)
        self.assertTrue(all(call.args[0] is task and call.args[1] is status for call in history.call_args_list))
        self.assertNotIn("next", task)
        commit.assert_called_once_with(config, status)

    def test_an_unreadable_remote_changes_nothing(self) -> None:
        """Without the branch list every task looks as though its branch had
        vanished. Reconciling from a failed lookup is how a repair becomes a
        corruption."""
        config, _ = self._local_repo_config()
        status = {"tasks": [_task(branch="gone")]}
        with mock.patch.object(
            self.dispatch_engine, "_remote_branch_names", return_value=None
        ) as remote_branches, mock.patch.object(
            self.dispatch_engine, "_pull_request_record"
        ) as pr_probe, mock.patch.object(
            self.dispatch_engine, "write_activity_log", create=True
        ) as log_mock, mock.patch.object(
            self.dispatch_engine, "commit_canonical_task_transition"
        ) as commit_mock:
            changed = self.dispatch_engine.reconcile_task_reality(config, status)

        self.assertFalse(changed)
        remote_branches.assert_called_once()
        pr_probe.assert_not_called()
        log_mock.assert_not_called()
        commit_mock.assert_not_called()
        self.assertEqual(status["tasks"][0]["branch"], "gone")

    def test_an_unreadable_origin_slug_changes_nothing(self) -> None:
        config, _ = self._local_repo_config()
        status = {"tasks": [_task(branch="gone")]}
        with mock.patch.object(
            self.dispatch_engine, "_this_repository_slug", return_value=None
        ), mock.patch.object(
            self.dispatch_engine, "_remote_branch_names"
        ) as remote_branches, mock.patch.object(
            self.dispatch_engine, "write_activity_log", create=True
        ) as log_mock, mock.patch.object(
            self.dispatch_engine, "commit_canonical_task_transition"
        ) as commit_mock:
            changed = self.dispatch_engine.reconcile_task_reality(config, status)

        self.assertFalse(changed)
        remote_branches.assert_not_called()
        log_mock.assert_not_called()
        commit_mock.assert_not_called()
        self.assertEqual(status["tasks"][0]["branch"], "gone")

    def test_continuous_branch_lifecycle_through_reconcile_task_reality(self) -> None:
        config, slug = self._local_repo_config()
        task = _todo_task(id="T-LIFE", branch="task/T-LIFE", next="Assignment created")
        status = {"tasks": [task]}

        # 1. Pre-materialization todo with no delivery evidence enters branch check and stays clean.
        with mock.patch.object(
            self.dispatch_engine, "_remote_branch_names", return_value=set()
        ) as remote_branches, mock.patch.object(
            self.dispatch_engine, "_pull_request_record"
        ) as pr_probe, mock.patch.object(
            self.dispatch_engine, "write_activity_log", create=True
        ) as log_mock, mock.patch.object(
            self.dispatch_engine, "commit_canonical_task_transition"
        ) as commit_mock:
            changed = self.dispatch_engine.reconcile_task_reality(config, status)

        self.assertFalse(changed)
        remote_branches.assert_called_once()
        pr_probe.assert_not_called()
        log_mock.assert_not_called()
        commit_mock.assert_not_called()
        self.assertEqual(task["next"], "Assignment created")

        # 2. in_progress without valid execution or delivery evidence reports unresolved.
        task["status"] = "in_progress"
        task["next"] = "Worker started"
        with mock.patch.object(
            self.dispatch_engine, "_remote_branch_names", return_value=set()
        ) as remote_branches, mock.patch.object(
            self.dispatch_engine, "_pull_request_record"
        ) as pr_probe, mock.patch.object(
            self.dispatch_engine, "write_activity_log", create=True
        ) as log_mock, mock.patch.object(
            self.dispatch_engine, "commit_canonical_task_transition"
        ) as commit_mock:
            changed = self.dispatch_engine.reconcile_task_reality(config, status)

        self.assertTrue(changed)
        remote_branches.assert_called_once()
        pr_probe.assert_not_called()
        self.assertIn("does not exist on the remote", task["next"])
        self.assertEqual(task["branch"], "task/T-LIFE")
        self.assertEqual(log_mock.call_count, 1)
        self.assertEqual(log_mock.call_args.args[1]["type"], "task_reality_unresolved")
        commit_mock.assert_called_once()
        unresolved_summary = task["next"]

        # 3. Repeat reconcile while still missing produces no extra log or commit.
        with mock.patch.object(
            self.dispatch_engine, "_remote_branch_names", return_value=set()
        ) as remote_branches, mock.patch.object(
            self.dispatch_engine, "_pull_request_record"
        ) as pr_probe, mock.patch.object(
            self.dispatch_engine, "write_activity_log", create=True
        ) as log_mock, mock.patch.object(
            self.dispatch_engine, "commit_canonical_task_transition"
        ) as commit_mock:
            changed = self.dispatch_engine.reconcile_task_reality(config, status)

        self.assertFalse(changed)
        remote_branches.assert_called_once()
        pr_probe.assert_not_called()
        log_mock.assert_not_called()
        commit_mock.assert_not_called()
        self.assertEqual(task["next"], unresolved_summary)

        # 4. After first push, remote branch exists and progress note is preserved.
        task["next"] = "First push completed"
        with mock.patch.object(
            self.dispatch_engine, "_remote_branch_names", return_value={"task/T-LIFE"}
        ) as remote_branches, mock.patch.object(
            self.dispatch_engine, "_pull_request_record"
        ) as pr_probe, mock.patch.object(
            self.dispatch_engine, "write_activity_log", create=True
        ) as log_mock, mock.patch.object(
            self.dispatch_engine, "commit_canonical_task_transition"
        ) as commit_mock:
            changed = self.dispatch_engine.reconcile_task_reality(config, status)

        self.assertFalse(changed)
        remote_branches.assert_called_once()
        pr_probe.assert_not_called()
        log_mock.assert_not_called()
        commit_mock.assert_not_called()
        self.assertEqual(task["next"], "First push completed")

        # 5. Remote branch disappears after delivery; unresolved summary is recorded once.
        task["pr_number"] = 42
        task["delivery"] = {"verified_head": HEAD}
        with mock.patch.object(
            self.dispatch_engine, "_remote_branch_names", return_value=set()
        ) as remote_branches, mock.patch.object(
            self.dispatch_engine, "_pull_request_record", return_value=None
        ) as pr_probe, mock.patch.object(
            self.dispatch_engine, "write_activity_log", create=True
        ) as log_mock, mock.patch.object(
            self.dispatch_engine, "commit_canonical_task_transition"
        ) as commit_mock:
            changed = self.dispatch_engine.reconcile_task_reality(config, status)
            changed_again = self.dispatch_engine.reconcile_task_reality(config, status)

        self.assertTrue(changed)
        self.assertFalse(changed_again)
        self.assertEqual(remote_branches.call_count, 2)
        self.assertEqual([call.args for call in pr_probe.call_args_list], [(42, slug), (42, slug)])
        self.assertIn("does not exist on the remote", task["next"])
        self.assertEqual(task["branch"], "task/T-LIFE")
        self.assertEqual(task["delivery"], {"verified_head": HEAD})
        self.assertEqual(log_mock.call_count, 1)
        self.assertEqual(log_mock.call_args.args[1]["type"], "task_reality_unresolved")
        commit_mock.assert_called_once()

    def test_first_push_clears_only_old_warning_using_isolated_origin(self) -> None:
        import common

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "checkout"
            root.mkdir()
            origin = Path(tmp) / "synthetic-owner" / "synthetic-repo.git"
            origin.parent.mkdir()

            def git(*args):
                return subprocess.run(
                    ["git", *map(str, args)], cwd=root, check=True,
                    capture_output=True, text=True,
                ).stdout.strip()

            git("init", "--bare", origin)
            git("init")
            git("config", "user.email", "synthetic@example.invalid")
            git("config", "user.name", "Synthetic test")
            git("-c", "core.hooksPath=/dev/null", "commit", "--allow-empty", "-m", "seed")
            git("remote", "add", "origin", origin)
            self._serve_as_github(origin, "synthetic-owner/synthetic-repo")
            config = {
                "github_bus": {"repo": "synthetic-owner/synthetic-repo"},
                "repositories": {"pantheon": {
                    "repo": "synthetic-owner/synthetic-repo", "local_path": str(root),
                }},
            }
            task = _todo_task(status="in_progress", next="Worker started", owner="Pi")
            status = {"tasks": [task], "leases": {"T-1": {"token": "synthetic"}}}
            receipts = []
            with mock.patch.object(common, "ROOT", root), mock.patch.object(
                self.dispatch_engine, "_pull_request_record", return_value=None
            ) as pr_probe, mock.patch.object(
                self.dispatch_engine, "write_activity_log", create=True
            ) as log_mock, mock.patch.object(
                self.dispatch_engine, "commit_canonical_task_transition",
                side_effect=lambda _config, state: receipts.append(deepcopy(state)),
            ) as commit_mock:
                self.assertTrue(self.dispatch_engine.reconcile_task_reality(config, status))
                warning = task["next"]  # Keep the actual driver-written warning intact.
                self.assertIn("does not exist on the remote", warning)
                self.assertFalse(self.dispatch_engine.reconcile_task_reality(config, status))
                before = deepcopy(status)

                git("push", "origin", "HEAD:refs/heads/task/T-1")
                self.assertTrue(self.dispatch_engine.reconcile_task_reality(config, status))
                self.assertFalse(self.dispatch_engine.reconcile_task_reality(config, status))
                expected = deepcopy(before)
                expected["tasks"][0].pop("next")
                self.assertEqual(status, expected)
                self.assertEqual(receipts[-1], expected)
                self.assertEqual(commit_mock.call_count, 2)
                self.assertEqual([c.args[1]["type"] for c in log_mock.call_args_list], [
                    "task_reality_unresolved", "task_reality_repaired",
                ])
                pr_probe.assert_not_called()

                # Delivery followed by disappearance remains fail-closed, once per drift.
                task["delivery"] = {"verified_head": HEAD}
                git("push", "origin", ":refs/heads/task/T-1")
                self.assertTrue(self.dispatch_engine.reconcile_task_reality(config, status))
                self.assertFalse(self.dispatch_engine.reconcile_task_reality(config, status))
                self.assertEqual(task["next"], warning)
                git("push", "origin", "HEAD:refs/heads/task/T-1")
                self.assertFalse(self.dispatch_engine.reconcile_task_reality(config, status))
                self.assertEqual(task["next"], warning)
                self.assertEqual(task["delivery"], {"verified_head": HEAD})
                self.assertEqual(commit_mock.call_count, 3)

    def test_old_warning_refusals_through_driver_preserve_entire_record(self) -> None:
        config, _ = self._local_repo_config()
        task = _todo_task(status="in_progress")
        missing = task_reality.reconcile_tasks(
            [task], probe=lambda _t: {"pull_request": None, "branch_exists": False}
        )
        warning = missing[0]["summary"]
        cases = [
            ("human progress", {"next": "First push completed"}, {"task/T-1"}),
            ("near match", {"next": warning + " "}, {"task/T-1"}),
            ("human suffix", {"next": warning + " Still waiting for access."}, {"task/T-1"}),
            ("human prefix", {"next": "Owner note: " + warning}, {"task/T-1"}),
            ("near match wording", {"next": warning.replace("remote", "origin")}, {"task/T-1"}),
            ("multiple reasons", {"next": task_reality.unrepairable_summary(task["id"], [
                *missing[0]["findings"],
                {"repairable": False, "detail": "another outstanding reason"},
            ])}, {"task/T-1"}),
            ("other blocker", {"next": "Blocked on credentials"}, {"task/T-1"}),
            ("different task", {"id": "T-2"}, {"task/T-1"}),
            ("different branch", {"branch": "task/T-2"}, {"task/T-2"}),
            ("unknown remote", {}, None),
            ("still missing", {}, set()),
            ("other repository", {"repository": "unknown/elsewhere"}, {"task/T-1"}),
            ("terminal", {"status": "done"}, {"task/T-1"}),
            ("blocked status", {"status": "blocked"}, {"task/T-1"}),
            ("blocked waiting Human/Ops", {"status": "blocked", "waiting_for": "Human/Ops"}, {"task/T-1"}),
            ("in_progress waiting Human/Ops", {"waiting_for": "Human/Ops"}, {"task/T-1"}),
            ("task blocker", {"blocker": "Awaiting credentials"}, {"task/T-1"}),
            ("task blocked_by", {"blocked_by": ["T-0"]}, {"task/T-1"}),
            ("task open blockers", {"blockers": [{"task_id": "T-1", "status": "open", "message": "wait"}]}, {"task/T-1"}),
            ("dispatch_hold_reason", {"dispatch_hold_reason": "Awaiting human admission"}, {"task/T-1"}),
            ("non_dispatchable true", {"non_dispatchable": True}, {"task/T-1"}),
            ("requires_human_approval", {"requires_human_approval": True}, {"task/T-1"}),
            ("pending human gate_status", {"gate_status": "pending_human_ops"}, {"task/T-1"}),
        ]
        for field, value in _delivery_evidence_samples().items():
            cases.append((field, {field: deepcopy(value)}, {"task/T-1"}))
        for name, overrides, branches in cases:
            with self.subTest(case=name):
                candidate = {**task, "next": warning, **overrides}
                status = {"tasks": [candidate]}
                before = deepcopy(status)
                with mock.patch.object(
                    self.dispatch_engine, "_remote_branch_names", return_value=branches
                ), mock.patch.object(
                    self.dispatch_engine, "_pull_request_record", return_value=None
                ), mock.patch.object(
                    self.dispatch_engine, "write_activity_log", create=True
                ) as log_mock, mock.patch.object(
                    self.dispatch_engine, "commit_canonical_task_transition"
                ) as commit_mock:
                    self.assertFalse(self.dispatch_engine.reconcile_task_reality(config, status))
                    self.assertFalse(self.dispatch_engine.reconcile_task_reality(config, status))
                self.assertEqual(status, before)
                log_mock.assert_not_called()
                commit_mock.assert_not_called()

    def test_delivery_evidence_fields_fail_closed_through_reconcile_task_reality(self) -> None:
        config, _ = self._local_repo_config()
        samples = _delivery_evidence_samples()
        self.assertEqual(set(samples), set(task_reality.DELIVERY_EVIDENCE_FIELDS))

        for field, value in sorted(samples.items()):
            with self.subTest(field=field):
                task = _todo_task(
                    id="T-EV",
                    branch="task/T-EV",
                    next="Assignment created",
                    **{field: deepcopy(value)},
                )
                status = {"tasks": [task]}
                with mock.patch.object(
                    self.dispatch_engine, "_remote_branch_names", return_value=set()
                ) as remote_branches, mock.patch.object(
                    self.dispatch_engine, "_pull_request_record", return_value=None
                ), mock.patch.object(
                    self.dispatch_engine, "write_activity_log", create=True
                ) as log_mock, mock.patch.object(
                    self.dispatch_engine, "commit_canonical_task_transition"
                ) as commit_mock:
                    changed = self.dispatch_engine.reconcile_task_reality(config, status)
                    changed_again = self.dispatch_engine.reconcile_task_reality(config, status)

                self.assertTrue(changed)
                self.assertFalse(changed_again)
                self.assertEqual(remote_branches.call_count, 2)
                self.assertIn("does not exist on the remote", task["next"])
                self.assertEqual(task["branch"], "task/T-EV")
                self.assertEqual(task[field], value)
                self.assertEqual(log_mock.call_count, 1)
                self.assertEqual(log_mock.call_args.args[1]["type"], "task_reality_unresolved")
                commit_mock.assert_called_once()

    def test_isolated_origin_and_canonical_writer_roundtrip_and_block_refusals(self) -> None:
        import common

        repo_root = Path(__file__).resolve().parent.parent
        example_config = repo_root / ".orchestrator" / "config.example.json"
        ai_status_py = repo_root / "scripts" / "ai_status.py"

        def _make_board_task(task_id: str, **overrides) -> dict:
            record = {
                "id": task_id,
                "title": f"Synthetic {task_id}",
                "phase": "Synthetic",
                "owner": "Antigravity2",
                "reviewer": "Codex",
                "status": "in_progress",
                "branch": f"task/{task_id}",
                "depends_on": [],
                "artifacts": [".orchestrator/task_reality.py"],
                "acceptance": ["Synthetic check"],
                "next": "Worker started",
                "last_update": "2026-12-27T00:00:00Z",
            }
            record.update(overrides)
            return record

        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            root = tmp_path / "checkout"
            root.mkdir()
            origin = tmp_path / "synthetic-owner" / "synthetic-repo.git"
            origin.parent.mkdir()

            def git(*args):
                return subprocess.run(
                    ["git", *map(str, args)], cwd=root, check=True,
                    capture_output=True, text=True,
                ).stdout.strip()

            git("init", "--bare", origin)
            git("init")
            git("config", "user.email", "synthetic@example.invalid")
            git("config", "user.name", "Synthetic test")
            git("-c", "core.hooksPath=/dev/null", "commit", "--allow-empty", "-m", "seed")
            git("remote", "add", "origin", origin)
            self._serve_as_github(origin, "synthetic-owner/synthetic-repo")

            board = tmp_path / "board"
            scripts_dir = board / "scripts"
            scripts_dir.mkdir(parents=True)
            launcher = scripts_dir / "ai-status.sh"
            launcher.write_text(
                "#!/bin/bash\n"
                "set -euo pipefail\n"
                f'export ORCH_CONFIG_PATH="{example_config}"\n'
                f'export PANTHEON_CONFIG_PATH="{example_config}"\n'
                f'exec "{sys.executable}" "{ai_status_py}" "$@"\n',
                encoding="utf-8",
            )
            launcher.chmod(0o755)

            status_path = board / "ai-status.json"
            activity_log_path = board / "ai-activity-log.jsonl"
            activity_log_path.write_text("", encoding="utf-8")

            seed_status = {
                "project": "Synthetic",
                "sprint": "Synthetic",
                "objective": "Synthetic reconciliation test",
                "updated_at": "2026-12-27T00:00:00Z",
                "tasks": [_make_board_task("T-1")],
                "agents": [],
                "handoffs": [],
                "blockers": [],
                "leases": {"T-1": {"token": "synthetic"}},
            }
            status_path.write_text(json.dumps(seed_status, indent=2) + "\n", encoding="utf-8")

            config = {
                "paths": {
                    "status_file": str(status_path),
                    "activity_log": str(activity_log_path),
                },
                "github_bus": {"repo": "synthetic-owner/synthetic-repo"},
                "repositories": {
                    "pantheon": {
                        "repo": "synthetic-owner/synthetic-repo",
                        "local_path": str(root),
                    }
                },
                "supervisor": {"external_command_timeout_seconds": 60},
            }

            def read_disk_status() -> dict:
                return json.loads(status_path.read_text(encoding="utf-8"))

            def read_disk_logs() -> list[dict]:
                lines = activity_log_path.read_text(encoding="utf-8").splitlines()
                return [json.loads(line) for line in lines if line.strip()]

            def task_on_disk(board_state: dict, task_id: str) -> dict:
                return next(t for t in board_state["tasks"] if t["id"] == task_id)

            self.dispatch_engine._sync_supervisor_scope()
            with mock.patch.object(common, "ROOT", root), mock.patch.object(
                self.dispatch_engine, "_pull_request_record", return_value=None
            ) as pr_probe:
                # 1. Missing branch writes exact warning once via real canonical writer.
                state = read_disk_status()
                self.assertTrue(self.dispatch_engine.reconcile_task_reality(config, state))
                disk_after_missing = read_disk_status()
                warning = task_on_disk(disk_after_missing, "T-1")["next"]
                self.assertIn("does not exist on the remote", warning)
                rev_after_missing = disk_after_missing["_status_write_revision"]
                self.assertTrue(rev_after_missing)
                self.assertEqual(
                    [entry["type"] for entry in read_disk_logs()],
                    ["task_reality_unresolved"],
                )
                pr_probe.assert_not_called()

                # 2. Repeat poll while still missing produces zero rewrites.
                state = read_disk_status()
                logs_before = read_disk_logs()
                self.assertFalse(self.dispatch_engine.reconcile_task_reality(config, state))
                disk_repeat_missing = read_disk_status()
                self.assertEqual(disk_repeat_missing["_status_write_revision"], rev_after_missing)
                self.assertEqual(disk_repeat_missing, disk_after_missing)
                self.assertEqual(read_disk_logs(), logs_before)

                # 3. First push clears only obsolete `next` without injecting progress text.
                git("push", "origin", "HEAD:refs/heads/task/T-1")
                before_push_disk = read_disk_status()
                before_task = deepcopy(task_on_disk(before_push_disk, "T-1"))
                before_leases = deepcopy(before_push_disk["leases"])
                before_rev = before_push_disk["_status_write_revision"]

                state = read_disk_status()
                self.assertTrue(self.dispatch_engine.reconcile_task_reality(config, state))
                disk_after_clear = read_disk_status()
                cleared_task = task_on_disk(disk_after_clear, "T-1")
                self.assertNotIn("next", cleared_task)
                expected_task = {k: v for k, v in before_task.items() if k != "next"}
                self.assertEqual(cleared_task, expected_task)
                self.assertEqual(disk_after_clear["leases"], before_leases)
                rev_after_clear = disk_after_clear["_status_write_revision"]
                self.assertNotEqual(rev_after_clear, before_rev)
                self.assertEqual(
                    [entry["type"] for entry in read_disk_logs()],
                    ["task_reality_unresolved", "task_reality_repaired"],
                )

                # 4. Second poll after first push produces zero rewrites.
                raw_after_clear = status_path.read_text(encoding="utf-8")
                logs_after_clear = read_disk_logs()
                state = read_disk_status()
                self.assertFalse(self.dispatch_engine.reconcile_task_reality(config, state))
                self.assertEqual(status_path.read_text(encoding="utf-8"), raw_after_clear)
                self.assertEqual(read_disk_status()["_status_write_revision"], rev_after_clear)
                self.assertEqual(read_disk_logs(), logs_after_clear)

                # 5. Delivery followed by branch disappearance stays fail-closed on disk.
                disk_with_delivery = read_disk_status()
                task_on_disk(disk_with_delivery, "T-1")["delivery"] = {"verified_head": HEAD}
                status_path.write_text(
                    json.dumps(disk_with_delivery, indent=2) + "\n", encoding="utf-8"
                )
                git("push", "origin", ":refs/heads/task/T-1")
                state = read_disk_status()
                self.assertTrue(self.dispatch_engine.reconcile_task_reality(config, state))
                disk_redrift = read_disk_status()
                self.assertEqual(task_on_disk(disk_redrift, "T-1")["next"], warning)
                self.assertEqual(
                    task_on_disk(disk_redrift, "T-1")["delivery"],
                    {"verified_head": HEAD},
                )
                raw_redrift = status_path.read_text(encoding="utf-8")
                logs_redrift = read_disk_logs()
                state = read_disk_status()
                self.assertFalse(self.dispatch_engine.reconcile_task_reality(config, state))
                self.assertEqual(status_path.read_text(encoding="utf-8"), raw_redrift)
                self.assertEqual(read_disk_logs(), logs_redrift)

                git("push", "origin", "HEAD:refs/heads/task/T-1")
                state = read_disk_status()
                self.assertFalse(self.dispatch_engine.reconcile_task_reality(config, state))
                self.assertEqual(status_path.read_text(encoding="utf-8"), raw_redrift)
                self.assertEqual(read_disk_logs(), logs_redrift)

                # 6. Canonical `blocker` CLI flow plus blocked/waiting_for refusals on disk.
                def _exact_warning(tid: str) -> str:
                    probe_task = _todo_task(id=tid, status="in_progress", branch=f"task/{tid}")
                    return task_reality.unrepairable_summary(
                        tid,
                        task_reality.task_reality_findings(
                            probe_task, pull_request=None, branch_exists=False
                        ),
                    )

                blk_warning = _exact_warning("T-BLK")
                wait_warning = _exact_warning("T-WAIT")
                blk_only_warning = _exact_warning("T-BLK-ONLY")

                disk_before_blk = read_disk_status()
                disk_before_blk["tasks"].extend([
                    _make_board_task("T-BLK", next="Working"),
                    _make_board_task("T-WAIT", waiting_for="Human/Ops", next=wait_warning),
                    _make_board_task(
                        "T-BLK-ONLY",
                        status="blocked",
                        waiting_for="Orchestrator",
                        next=blk_only_warning,
                    ),
                ])
                status_path.write_text(
                    json.dumps(disk_before_blk, indent=2) + "\n", encoding="utf-8"
                )

                cli_env = {
                    **os.environ,
                    "AI_NAME": "Antigravity2",
                    "ORCH_STATUS_ROOT": str(board),
                    "PANTHEON_STATUS_ROOT": str(board),
                }
                proc = subprocess.run(
                    [str(launcher), "blocker", "T-BLK", blk_warning, "Human/Ops"],
                    cwd=board,
                    env=cli_env,
                    capture_output=True,
                    text=True,
                    check=False,
                )
                self.assertEqual(proc.returncode, 0, msg=proc.stderr or proc.stdout)

                after_cli = read_disk_status()
                t_blk = task_on_disk(after_cli, "T-BLK")
                self.assertEqual(t_blk["status"], "blocked")
                self.assertEqual(t_blk["waiting_for"], "Human/Ops")
                self.assertEqual(t_blk["next"], blk_warning)
                self.assertTrue(
                    any(
                        b.get("task_id") == "T-BLK" and b.get("status") == "open"
                        for b in after_cli.get("blockers", [])
                    )
                )

                for tid in ("T-BLK", "T-WAIT", "T-BLK-ONLY"):
                    git("push", "origin", f"HEAD:refs/heads/task/{tid}")

                before_disk = read_disk_status()
                before_rev = before_disk["_status_write_revision"]
                before_log_count = len(read_disk_logs())

                state = read_disk_status()
                self.assertFalse(self.dispatch_engine.reconcile_task_reality(config, state))
                state = read_disk_status()
                self.assertFalse(self.dispatch_engine.reconcile_task_reality(config, state))

                after_disk = read_disk_status()
                self.assertEqual(after_disk["_status_write_revision"], before_rev)
                self.assertEqual(after_disk, before_disk)
                self.assertEqual(len(read_disk_logs()), before_log_count)

                # Shared board obligations: every task first receives the real
                # missing-branch warning, without any later progress message.
                cases = [
                    ("pending-ops", {}, [], [{"to": "Human/Ops", "status": "pending"}], False),
                    ("pending-orch", {}, [], [{"to": "Orchestrator", "status": "pending"}], False),
                    ("done-ops", {}, [], [{"to": "Human/Ops", "status": "done"}], True),
                    ("superseded-orch", {}, [], [{"to": "Orchestrator", "status": "superseded"}], True),
                    ("other-card", {}, [], [{"task_id": "OTHER", "to": "Human/Ops", "status": "pending"}], True),
                    ("creator-orch", {"waiting_for": "Human/Ops"}, [{"owner": "Orchestrator"}], [], True),
                    ("creator-reviewer", {"waiting_for": "Human/Ops"}, [{"owner": "Codex"}], [], True),
                    ("changed-owner", {"owner": "Pi", "waiting_for": "Human/Ops"}, [{}], [], True),
                    ("alias", {"waiting_for": "Ops"}, [{}], [], True),
                    ("alias-reverse", {"waiting_for": "Human/Ops"}, [{"waiting_for": "Ops"}], [], True),
                    ("earlier-history", {"waiting_for": "Human/Ops"}, [{}, {"waiting_for": "Orchestrator"}], [], True),
                    ("history-pending", {"waiting_for": "Human/Ops"}, [{}], [{"to": "Human/Ops", "status": "pending"}], False),
                    ("history-pending-orch", {"waiting_for": "Ops"}, [{}], [{"to": "Orchestrator", "status": "pending"}], False),
                    ("worker-unresolved", {"waiting_for": "Claude"}, [], [], False),
                    ("worker-mismatch", {"waiting_for": "Claude"}, [{}], [], False),
                    ("worker-history", {"waiting_for": "Claude"}, [{"waiting_for": "Claude"}], [], True),
                    ("missing-pointer", {"waiting_for": "Ops"}, [{"waiting_for": ""}], [], True),
                    ("empty-history", {"waiting_for": "Ops"}, [{"waiting_for": "", "resolved_at": ""}], [], False),
                ]
                matrix_board = read_disk_status()
                matrix_ids = set()
                clear_ids = set()
                for label, fields, blockers, handoffs, clears in cases:
                    tid = f"T-MATRIX-{label}"
                    matrix_ids.add(tid)
                    if clears:
                        clear_ids.add(tid)
                    matrix_board["tasks"].append(_make_board_task(
                        tid, last_approved_by="Codex", last_approved_at="2026-12-26T00:00:00Z",
                        **fields,
                    ))
                    matrix_board["blockers"].extend({
                        "task_id": tid, "owner": "Antigravity2", "waiting_for": "Human/Ops",
                        "status": "resolved", "resolved_at": "2026-12-27T00:00:00Z", **blocker,
                    } for blocker in blockers)
                    matrix_board["handoffs"].extend({
                        "task_id": tid, "from": "Antigravity2", **handoff,
                    } for handoff in handoffs)
                # Unrelated independent alert, frozen approvals/route and manual
                # progress must survive the whole matrix byte-for-byte as records.
                matrix_board["tasks"].extend([
                    _make_board_task("T-INDEPENDENT", pr_number=99, next="In review",
                                     status="review_approved", approved_head=HEAD,
                                     review_gate_sha=HEAD, merge_route={"head": HEAD, "route": "queued"}),
                    _make_board_task("T-MANUAL", next="Human progress stays"),
                ])
                git("push", "origin", "HEAD:refs/heads/task/T-INDEPENDENT", "HEAD:refs/heads/task/T-MANUAL")
                status_path.write_text(json.dumps(matrix_board) + "\n", encoding="utf-8")
                pr_probe.side_effect = lambda number, _repo: _pr(number=number, state="CLOSED", merged=False)
                state = read_disk_status()
                self.assertTrue(self.dispatch_engine.reconcile_task_reality(config, state))
                before_push = read_disk_status()
                for tid in matrix_ids:
                    self.assertEqual(task_on_disk(before_push, tid)["next"], _exact_warning(tid))
                raw_before_push = status_path.read_bytes()
                logs_before_push = read_disk_logs()
                self.assertFalse(self.dispatch_engine.reconcile_task_reality(config, read_disk_status()))
                self.assertEqual(status_path.read_bytes(), raw_before_push)
                self.assertEqual(read_disk_logs(), logs_before_push)
                git("push", "origin", *(f"HEAD:refs/heads/task/{tid}" for tid in sorted(matrix_ids)))
                self.assertTrue(self.dispatch_engine.reconcile_task_reality(config, read_disk_status()))
                after_push = read_disk_status()
                expected_tasks = deepcopy(before_push["tasks"])
                for record in expected_tasks:
                    if record["id"] in clear_ids:
                        record.pop("next")
                # Compare all cases together so a failed baseline lists both
                # over-clearing pending handoffs and under-clearing valid history.
                self.assertEqual(
                    {t["id"]: t.get("next") for t in after_push["tasks"]},
                    {t["id"]: t.get("next") for t in expected_tasks},
                )
                self.assertEqual(after_push["tasks"], expected_tasks)
                for key in ("blockers", "handoffs", "leases"):
                    self.assertEqual(after_push[key], before_push[key])
                new_logs = [e for e in read_disk_logs()[len(logs_before_push):]
                            if e["type"].startswith("task_reality_")]
                self.assertEqual({e["task_id"] for e in new_logs}, clear_ids)
                self.assertEqual(len(new_logs), len(clear_ids))
                self.assertTrue(all(e["type"] == "task_reality_repaired" for e in new_logs))
                self.assertNotEqual(after_push["_status_write_revision"], before_push["_status_write_revision"])
                raw_after_push = status_path.read_bytes()
                logs_after_push = read_disk_logs()
                for _ in range(2):
                    self.assertFalse(self.dispatch_engine.reconcile_task_reality(config, read_disk_status()))
                    self.assertEqual(status_path.read_bytes(), raw_after_push)
                    self.assertEqual(read_disk_logs(), logs_after_push)

    def test_isolated_board_verify_automated_soft_and_hard_gates_roundtrip(self) -> None:
        import common

        repo_root = Path(__file__).resolve().parent.parent
        example_config = repo_root / ".orchestrator" / "config.example.json"
        ai_status_py = repo_root / "scripts" / "ai_status.py"

        def _make_board_task(task_id: str, **overrides) -> dict:
            record = {
                "id": task_id,
                "title": f"Synthetic {task_id}",
                "phase": "Synthetic",
                "owner": "Antigravity2",
                "reviewer": "Codex",
                "status": "in_progress",
                "branch": f"task/{task_id}",
                "depends_on": [],
                "artifacts": [".orchestrator/task_reality.py"],
                "acceptance": ["Synthetic check"],
                "next": "Worker started",
                "last_update": "2026-12-27T00:00:00Z",
            }
            record.update(overrides)
            return record

        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            root = tmp_path / "checkout"
            root.mkdir()
            origin = tmp_path / "synthetic-owner" / "synthetic-repo.git"
            origin.parent.mkdir()

            def git(*args):
                return subprocess.run(
                    ["git", *map(str, args)], cwd=root, check=True,
                    capture_output=True, text=True,
                ).stdout.strip()

            git("init", "--bare", origin)
            git("init")
            git("config", "user.email", "synthetic@example.invalid")
            git("config", "user.name", "Synthetic test")
            git("-c", "core.hooksPath=/dev/null", "commit", "--allow-empty", "-m", "seed")
            git("remote", "add", "origin", origin)
            self._serve_as_github(origin, "synthetic-owner/synthetic-repo")

            board = tmp_path / "board"
            scripts_dir = board / "scripts"
            scripts_dir.mkdir(parents=True)
            launcher = scripts_dir / "ai-status.sh"
            launcher.write_text(
                "#!/bin/bash\n"
                "set -euo pipefail\n"
                f'export ORCH_CONFIG_PATH="{example_config}"\n'
                f'export PANTHEON_CONFIG_PATH="{example_config}"\n'
                f'exec "{sys.executable}" "{ai_status_py}" "$@"\n',
                encoding="utf-8",
            )
            launcher.chmod(0o755)

            status_path = board / "ai-status.json"
            activity_log_path = board / "ai-activity-log.jsonl"
            activity_log_path.write_text("", encoding="utf-8")

            seed_status = {
                "project": "Synthetic",
                "sprint": "Synthetic",
                "objective": "Synthetic gate reconciliation test",
                "updated_at": "2026-12-27T00:00:00Z",
                "tasks": [
                    _make_board_task("T-SOFT", deployment_gate={"required": True}),
                    _make_board_task("T-HARD", production_gate={"required": True}),
                ],
                "agents": [],
                "handoffs": [],
                "blockers": [],
            }
            status_path.write_text(json.dumps(seed_status, indent=2) + "\n", encoding="utf-8")

            config = {
                "paths": {
                    "status_file": str(status_path),
                    "activity_log": str(activity_log_path),
                },
                "github_bus": {"repo": "synthetic-owner/synthetic-repo"},
                "repositories": {
                    "pantheon": {
                        "repo": "synthetic-owner/synthetic-repo",
                        "local_path": str(root),
                    }
                },
                "supervisor": {"external_command_timeout_seconds": 60},
            }
            cli_env = {
                **os.environ,
                "AI_NAME": "Antigravity2",
                "ORCH_STATUS_ROOT": str(board),
                "PANTHEON_STATUS_ROOT": str(board),
            }

            def read_disk_status() -> dict:
                return json.loads(status_path.read_text(encoding="utf-8"))

            def read_disk_logs() -> list[dict]:
                lines = activity_log_path.read_text(encoding="utf-8").splitlines()
                return [json.loads(line) for line in lines if line.strip()]

            def task_on_disk(board_state: dict, task_id: str) -> dict:
                return next(t for t in board_state["tasks"] if t["id"] == task_id)

            # Real CLI verifies soft-gate task (tier0) while refusing hard-gate task.
            proc_soft = subprocess.run(
                [str(launcher), "verify_automated", "T-SOFT", "tier0", "evidence://tier0", "Tier0 verified"],
                cwd=board,
                env=cli_env,
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(proc_soft.returncode, 0, msg=proc_soft.stderr or proc_soft.stdout)

            proc_hard = subprocess.run(
                [str(launcher), "verify_automated", "T-HARD", "tier0", "evidence://tier0", "Tier0 verified"],
                cwd=board,
                env=cli_env,
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertNotEqual(proc_hard.returncode, 0)

            self.dispatch_engine._sync_supervisor_scope()
            with mock.patch.object(common, "ROOT", root), mock.patch.object(
                self.dispatch_engine, "_pull_request_record", return_value=None
            ):
                # 1. Both branches missing: reconcile writes exact warnings to disk.
                state = read_disk_status()
                self.assertTrue(self.dispatch_engine.reconcile_task_reality(config, state))
                after_missing = read_disk_status()
                soft_after_missing = task_on_disk(after_missing, "T-SOFT")
                hard_after_missing = task_on_disk(after_missing, "T-HARD")
                self.assertIn("does not exist on the remote", soft_after_missing["next"])
                self.assertIn("does not exist on the remote", hard_after_missing["next"])
                self.assertEqual(soft_after_missing["deployment_gate"], {"required": True})
                self.assertEqual(soft_after_missing["acceptance_tier"], "tier0")
                self.assertEqual(soft_after_missing["automated_verification"]["status"], "passed")
                hard_warning = hard_after_missing["next"]
                soft_auto_before = deepcopy(soft_after_missing["automated_verification"])

                # 2. Push both branches: soft-gate task clears obsolete `next` once;
                #    hard-gate task keeps its warning intact.
                git("push", "origin", "HEAD:refs/heads/task/T-SOFT")
                git("push", "origin", "HEAD:refs/heads/task/T-HARD")
                state = read_disk_status()
                self.assertTrue(self.dispatch_engine.reconcile_task_reality(config, state))

                after_clear = read_disk_status()
                soft_after_clear = task_on_disk(after_clear, "T-SOFT")
                hard_after_clear = task_on_disk(after_clear, "T-HARD")
                self.assertNotIn("next", soft_after_clear)
                self.assertEqual(soft_after_clear["deployment_gate"], {"required": True})
                self.assertEqual(soft_after_clear["automated_verification"], soft_auto_before)
                self.assertEqual(hard_after_clear["next"], hard_warning)
                rev_after_clear = after_clear["_status_write_revision"]

                # 3. Second round produces zero changes on disk and zero new logs.
                raw_after_clear = status_path.read_text(encoding="utf-8")
                logs_after_clear = read_disk_logs()
                state = read_disk_status()
                self.assertFalse(self.dispatch_engine.reconcile_task_reality(config, state))
                self.assertEqual(status_path.read_text(encoding="utf-8"), raw_after_clear)
                self.assertEqual(read_disk_status()["_status_write_revision"], rev_after_clear)
                self.assertEqual(read_disk_logs(), logs_after_clear)

    def test_isolated_board_blocker_verify_automated_keeps_warning_on_disk(self) -> None:
        import common

        repo_root = Path(__file__).resolve().parent.parent
        example_config = repo_root / ".orchestrator" / "config.example.json"
        ai_status_py = repo_root / "scripts" / "ai_status.py"

        def _make_board_task(task_id: str, **overrides) -> dict:
            record = {
                "id": task_id,
                "title": f"Synthetic {task_id}",
                "phase": "Synthetic",
                "owner": "Antigravity",
                "reviewer": "Claude",
                "status": "in_progress",
                "branch": f"task/{task_id}",
                "depends_on": [],
                "artifacts": [".orchestrator/task_reality.py"],
                "acceptance": ["Synthetic check"],
                "next": "Worker started",
                "last_update": "2026-12-27T00:00:00Z",
            }
            record.update(overrides)
            return record

        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            root = tmp_path / "checkout"
            root.mkdir()
            origin = tmp_path / "synthetic-owner" / "synthetic-repo.git"
            origin.parent.mkdir()

            def git(*args):
                return subprocess.run(
                    ["git", *map(str, args)], cwd=root, check=True,
                    capture_output=True, text=True,
                ).stdout.strip()

            git("init", "--bare", origin)
            git("init")
            git("config", "user.email", "synthetic@example.invalid")
            git("config", "user.name", "Synthetic test")
            git("-c", "core.hooksPath=/dev/null", "commit", "--allow-empty", "-m", "seed")
            git("remote", "add", "origin", origin)
            self._serve_as_github(origin, "synthetic-owner/synthetic-repo")

            board = tmp_path / "board"
            scripts_dir = board / "scripts"
            scripts_dir.mkdir(parents=True)
            launcher = scripts_dir / "ai-status.sh"
            launcher.write_text(
                "#!/bin/bash\n"
                "set -euo pipefail\n"
                f'export ORCH_CONFIG_PATH="{example_config}"\n'
                f'export PANTHEON_CONFIG_PATH="{example_config}"\n'
                f'exec "{sys.executable}" "{ai_status_py}" "$@"\n',
                encoding="utf-8",
            )
            launcher.chmod(0o755)

            status_path = board / "ai-status.json"
            activity_log_path = board / "ai-activity-log.jsonl"
            activity_log_path.write_text("", encoding="utf-8")

            seed_status = {
                "project": "Synthetic",
                "sprint": "Synthetic",
                "objective": "Synthetic blocker->verify_automated reconciliation test",
                "updated_at": "2026-12-27T00:00:00Z",
                "tasks": [_make_board_task("T-VA-OPEN")],
                "agents": [],
                "handoffs": [],
                "blockers": [],
            }
            status_path.write_text(json.dumps(seed_status, indent=2) + "\n", encoding="utf-8")

            config = {
                "paths": {
                    "status_file": str(status_path),
                    "activity_log": str(activity_log_path),
                },
                "github_bus": {"repo": "synthetic-owner/synthetic-repo"},
                "repositories": {
                    "pantheon": {
                        "repo": "synthetic-owner/synthetic-repo",
                        "local_path": str(root),
                    }
                },
                "supervisor": {"external_command_timeout_seconds": 60},
            }
            cli_env = {
                **os.environ,
                "AI_NAME": "Antigravity",
                "ORCH_STATUS_ROOT": str(board),
                "PANTHEON_STATUS_ROOT": str(board),
            }

            def read_disk_status() -> dict:
                return json.loads(status_path.read_text(encoding="utf-8"))

            def read_disk_logs() -> list[dict]:
                lines = activity_log_path.read_text(encoding="utf-8").splitlines()
                return [json.loads(line) for line in lines if line.strip()]

            def task_on_disk(board_state: dict, task_id: str) -> dict:
                return next(t for t in board_state["tasks"] if t["id"] == task_id)

            proc_blk = subprocess.run(
                [str(launcher), "blocker", "T-VA-OPEN", "Waiting on ops", "Human/Ops"],
                cwd=board,
                env=cli_env,
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(proc_blk.returncode, 0, msg=proc_blk.stderr or proc_blk.stdout)

            proc_va = subprocess.run(
                [str(launcher), "verify_automated", "T-VA-OPEN", "tier0", "evidence://tier0", "Tier0 verified"],
                cwd=board,
                env=cli_env,
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(proc_va.returncode, 0, msg=proc_va.stderr or proc_va.stdout)

            after_va = read_disk_status()
            t_va = task_on_disk(after_va, "T-VA-OPEN")
            self.assertEqual(t_va["status"], "in_progress")
            self.assertNotIn("waiting_for", t_va)
            self.assertEqual(t_va["automated_verification"]["status"], "passed")
            self.assertTrue(
                any(
                    b.get("task_id") == "T-VA-OPEN" and b.get("status") == "open"
                    for b in after_va.get("blockers", [])
                )
            )

            self.dispatch_engine._sync_supervisor_scope()
            with mock.patch.object(common, "ROOT", root), mock.patch.object(
                self.dispatch_engine, "_pull_request_record", return_value=None
            ):
                # 1. Missing branch writes exact warning once to disk.
                state = read_disk_status()
                self.assertTrue(self.dispatch_engine.reconcile_task_reality(config, state))
                after_missing = read_disk_status()
                warning = task_on_disk(after_missing, "T-VA-OPEN")["next"]
                self.assertIn("does not exist on the remote", warning)
                raw_before_push = status_path.read_text(encoding="utf-8")
                rev_before_push = after_missing["_status_write_revision"]
                logs_before_push = read_disk_logs()

                # 2. Push branch: same-task open blocker in top-level status["blockers"]
                #    must keep the warning intact across two rounds with zero writes.
                git("push", "origin", "HEAD:refs/heads/task/T-VA-OPEN")
                state = read_disk_status()
                self.assertFalse(self.dispatch_engine.reconcile_task_reality(config, state))
                state = read_disk_status()
                self.assertFalse(self.dispatch_engine.reconcile_task_reality(config, state))
                self.assertEqual(status_path.read_text(encoding="utf-8"), raw_before_push)
                self.assertEqual(read_disk_status()["_status_write_revision"], rev_before_push)
                self.assertEqual(task_on_disk(read_disk_status(), "T-VA-OPEN")["next"], warning)
                self.assertEqual(read_disk_logs(), logs_before_push)

    def test_isolated_board_blocker_start_and_historical_waiting_for_roundtrip(self) -> None:
        import common

        repo_root = Path(__file__).resolve().parent.parent
        example_config = repo_root / ".orchestrator" / "config.example.json"
        ai_status_py = repo_root / "scripts" / "ai_status.py"

        def _make_board_task(task_id: str, **overrides) -> dict:
            record = {
                "id": task_id,
                "title": f"Synthetic {task_id}",
                "phase": "Synthetic",
                "owner": "Antigravity",
                "reviewer": "Claude",
                "status": "in_progress",
                "branch": f"task/{task_id}",
                "depends_on": [],
                "artifacts": [".orchestrator/task_reality.py"],
                "acceptance": ["Synthetic check"],
                "next": "Worker started",
                "last_update": "2026-12-27T00:00:00Z",
            }
            record.update(overrides)
            return record

        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            root = tmp_path / "checkout"
            root.mkdir()
            origin = tmp_path / "synthetic-owner" / "synthetic-repo.git"
            origin.parent.mkdir()

            def git(*args):
                return subprocess.run(
                    ["git", *map(str, args)], cwd=root, check=True,
                    capture_output=True, text=True,
                ).stdout.strip()

            git("init", "--bare", origin)
            git("init")
            git("config", "user.email", "synthetic@example.invalid")
            git("config", "user.name", "Synthetic test")
            git("-c", "core.hooksPath=/dev/null", "commit", "--allow-empty", "-m", "seed")
            git("remote", "add", "origin", origin)
            self._serve_as_github(origin, "synthetic-owner/synthetic-repo")

            board = tmp_path / "board"
            scripts_dir = board / "scripts"
            scripts_dir.mkdir(parents=True)
            launcher = scripts_dir / "ai-status.sh"
            launcher.write_text(
                "#!/bin/bash\n"
                "set -euo pipefail\n"
                f'export ORCH_CONFIG_PATH="{example_config}"\n'
                f'export PANTHEON_CONFIG_PATH="{example_config}"\n'
                f'exec "{sys.executable}" "{ai_status_py}" "$@"\n',
                encoding="utf-8",
            )
            launcher.chmod(0o755)

            status_path = board / "ai-status.json"
            activity_log_path = board / "ai-activity-log.jsonl"
            activity_log_path.write_text("", encoding="utf-8")

            seed_status = {
                "project": "Synthetic",
                "sprint": "Synthetic",
                "objective": "Synthetic blocker->start & historical waiting_for test",
                "updated_at": "2026-12-27T00:00:00Z",
                "tasks": [
                    _make_board_task("T-START"),
                    _make_board_task("T-HIST-DRV", waiting_for="Human/Ops"),
                ],
                "agents": [],
                "handoffs": [],
                "blockers": [
                    {
                        "task_id": "T-HIST-DRV",
                        "owner": "Antigravity",
                        "waiting_for": "Human/Ops",
                        "message": "Historical resolved blocker",
                        "status": "resolved",
                        "created_at": "2026-12-27T00:00:00Z",
                        "resolved_at": "2026-12-27T00:30:00Z",
                    },
                    {
                        "task_id": "T-OTHER",
                        "owner": "Claude",
                        "waiting_for": "Human/Ops",
                        "message": "Unrelated open blocker on another task",
                        "status": "open",
                        "created_at": "2026-12-27T00:45:00Z",
                    },
                ],
            }
            status_path.write_text(json.dumps(seed_status, indent=2) + "\n", encoding="utf-8")

            config = {
                "paths": {
                    "status_file": str(status_path),
                    "activity_log": str(activity_log_path),
                },
                "github_bus": {"repo": "synthetic-owner/synthetic-repo"},
                "repositories": {
                    "pantheon": {
                        "repo": "synthetic-owner/synthetic-repo",
                        "local_path": str(root),
                    }
                },
                "supervisor": {"external_command_timeout_seconds": 60},
            }
            cli_env = {
                **os.environ,
                "AI_NAME": "Antigravity",
                "ORCH_STATUS_ROOT": str(board),
                "PANTHEON_STATUS_ROOT": str(board),
            }

            def read_disk_status() -> dict:
                return json.loads(status_path.read_text(encoding="utf-8"))

            def read_disk_logs() -> list[dict]:
                lines = activity_log_path.read_text(encoding="utf-8").splitlines()
                return [json.loads(line) for line in lines if line.strip()]

            def task_on_disk(board_state: dict, task_id: str) -> dict:
                return next(t for t in board_state["tasks"] if t["id"] == task_id)

            # Formal CLI blocker -> start resolves ordinary worker blocker.
            proc_blk = subprocess.run(
                [str(launcher), "blocker", "T-START", "Waiting on Claude", "Claude"],
                cwd=board,
                env=cli_env,
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(proc_blk.returncode, 0, msg=proc_blk.stderr or proc_blk.stdout)

            proc_start = subprocess.run(
                [str(launcher), "start", "T-START", "Resuming work"],
                cwd=board,
                env=cli_env,
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(proc_start.returncode, 0, msg=proc_start.stderr or proc_start.stdout)

            after_start = read_disk_status()
            t_start = task_on_disk(after_start, "T-START")
            self.assertEqual(t_start["status"], "in_progress")
            self.assertNotIn("waiting_for", t_start)
            start_blockers = [b for b in after_start["blockers"] if b.get("task_id") == "T-START"]
            self.assertEqual(len(start_blockers), 1)
            self.assertEqual(start_blockers[0]["status"], "resolved")
            self.assertTrue(start_blockers[0].get("resolved_at"))
            blockers_snapshot = deepcopy(after_start["blockers"])

            self.dispatch_engine._sync_supervisor_scope()
            with mock.patch.object(common, "ROOT", root), mock.patch.object(
                self.dispatch_engine, "_pull_request_record", return_value=None
            ):
                # 1. Both branches missing: exact warnings written once for both tasks.
                state = read_disk_status()
                self.assertTrue(self.dispatch_engine.reconcile_task_reality(config, state))
                after_missing = read_disk_status()
                self.assertIn("does not exist on the remote", task_on_disk(after_missing, "T-START")["next"])
                self.assertIn("does not exist on the remote", task_on_disk(after_missing, "T-HIST-DRV")["next"])
                start_before = deepcopy(task_on_disk(after_missing, "T-START"))
                hist_before = deepcopy(task_on_disk(after_missing, "T-HIST-DRV"))
                logs_after_missing = len(read_disk_logs())

                # 2. Push both branches: round 1 clears ONLY `next` on both tasks while
                #    preserving resolved blockers, historical waiting_for, and unrelated open blocker.
                git("push", "origin", "HEAD:refs/heads/task/T-START")
                git("push", "origin", "HEAD:refs/heads/task/T-HIST-DRV")
                state = read_disk_status()
                self.assertTrue(self.dispatch_engine.reconcile_task_reality(config, state))
                after_clear = read_disk_status()
                self.assertEqual(
                    task_on_disk(after_clear, "T-START"),
                    {k: v for k, v in start_before.items() if k != "next"},
                )
                self.assertEqual(
                    task_on_disk(after_clear, "T-HIST-DRV"),
                    {k: v for k, v in hist_before.items() if k != "next"},
                )
                self.assertEqual(task_on_disk(after_clear, "T-HIST-DRV")["waiting_for"], "Human/Ops")
                self.assertEqual(after_clear["blockers"], blockers_snapshot)
                new_logs = read_disk_logs()[logs_after_missing:]
                self.assertEqual(
                    sorted((e["type"], e["task_id"]) for e in new_logs),
                    [
                        ("task_reality_repaired", "T-HIST-DRV"),
                        ("task_reality_repaired", "T-START"),
                    ],
                )
                rev_after_clear = after_clear["_status_write_revision"]
                raw_after_clear = status_path.read_text(encoding="utf-8")
                logs_after_clear = read_disk_logs()

                # 3. Round 2 produces zero disk writes and zero new logs.
                state = read_disk_status()
                self.assertFalse(self.dispatch_engine.reconcile_task_reality(config, state))
                self.assertEqual(status_path.read_text(encoding="utf-8"), raw_after_clear)
                self.assertEqual(read_disk_status()["_status_write_revision"], rev_after_clear)
                self.assertEqual(read_disk_logs(), logs_after_clear)

    def test_corrupted_board_obligations_fail_closed_without_suppressing_independent_alerts(self) -> None:
        config, _ = self._local_repo_config()
        warn_task = _todo_task(id="T-1", status="in_progress", branch="task/T-1")
        warning = task_reality.unrepairable_summary(
            warn_task["id"],
            task_reality.task_reality_findings(warn_task, pull_request=None, branch_exists=False),
        )
        malformed_cases = [
            ("none", None),
            ("integer", 17),
            ("string", "corrupted"),
            ("dict", {"task_id": "T-1", "status": "resolved"}),
            ("non_dict_item", ["not-a-dict"]),
            ("missing_task_id", [{"status": "open"}]),
            ("empty_task_id", [{"task_id": "", "status": "open"}]),
            ("non_string_task_id", [{"task_id": 123, "status": "open"}]),
            ("empty_status", [{"task_id": "T-1", "status": ""}]),
            ("missing_status", [{"task_id": "T-1"}]),
            ("non_string_status", [{"task_id": "T-1", "status": 17}]),
        ]
        for board_field, label, bad_entries in (
            (field, label, entries)
            for field in ("blockers", "handoffs")
            for label, entries in malformed_cases + ([
                ("missing_to", [{"task_id": "T-1", "status": "pending"}]),
                ("empty_to", [{"task_id": "T-1", "status": "pending", "to": ""}]),
                ("non_string_to", [{"task_id": "T-1", "status": "pending", "to": 17}]),
            ] if field == "handoffs" else [])
        ):
            with self.subTest(field=board_field, case=label):
                t_warn = {**warn_task, "next": warning}
                t_closed = _task(id="T-CLOSED", status="in_progress", branch="task/T-CLOSED", pr_number=99)
                status = {
                    "tasks": [t_warn, t_closed],
                    board_field: deepcopy(bad_entries),
                }
                warn_before = deepcopy(t_warn)

                def fake_pr(pr_number: int, _repo: str, **_limits):
                    if pr_number == 99:
                        return _pr(number=99, state="CLOSED", merged=False, headRefName="task/T-CLOSED")
                    return None

                with mock.patch.object(
                    self.dispatch_engine, "_remote_branch_names", return_value={"task/T-1", "task/T-CLOSED"}
                ), mock.patch.object(
                    self.dispatch_engine, "_pull_request_record", side_effect=fake_pr
                ), mock.patch.object(
                    self.dispatch_engine, "write_activity_log", create=True
                ) as log_mock, mock.patch.object(
                    self.dispatch_engine, "commit_canonical_task_transition"
                ) as commit_mock:
                    first_changed = self.dispatch_engine.reconcile_task_reality(config, status)
                    second_changed = self.dispatch_engine.reconcile_task_reality(config, status)

                self.assertTrue(first_changed)
                self.assertFalse(second_changed)
                self.assertEqual(t_warn, warn_before)
                self.assertIn("closed without merging", t_closed["next"])
                self.assertEqual(log_mock.call_count, 1)
                self.assertEqual(log_mock.call_args.args[1]["type"], "task_reality_unresolved")
                self.assertEqual(log_mock.call_args.args[1]["task_id"], "T-CLOSED")
                commit_mock.assert_called_once()

    def test_repeated_reconcile_preserves_approvals_routes_and_avoids_extra_repairs(self) -> None:
        config, _ = self._local_repo_config()
        route = {"head": HEAD, "route": "queued", "attempts": 1}
        approved_missing = _task(
            id="T-APPROVED-MISSING",
            status="review_approved",
            branch="task/T-APPROVED-MISSING",
            pr_number=70,
            approved_head=HEAD,
            last_approved_head=HEAD,
            review_gate_sha=HEAD,
            merge_route=dict(route),
            next="Approved awaiting merge",
        )
        review_present = _task(
            id="T-REVIEW-OK",
            status="review",
            branch="task/T-REVIEW-OK",
            pr_number=71,
            approved_head=HEAD,
            merge_route=dict(route),
            next="In review",
        )
        repairable = _task(
            id="T-REPAIR",
            status="in_progress",
            branch="task/T-OLD",
            pr_number=72,
            next="Working on PR",
        )
        status = {"tasks": [approved_missing, review_present, repairable]}

        def fake_pr(pr_number: int, _repository: str, **_limits):
            if pr_number == 70:
                return None
            if pr_number == 71:
                return _pr(number=71, state="OPEN", headRefName="task/T-REVIEW-OK")
            if pr_number == 72:
                return _pr(number=72, state="OPEN", headRefName="task/T-NEW")
            return None

        remote_branch_set = {"task/T-REVIEW-OK", "task/T-NEW"}
        review_before = deepcopy(review_present)
        with mock.patch.object(
            self.dispatch_engine, "_remote_branch_names", return_value=set(remote_branch_set)
        ) as remote_branches, mock.patch.object(
            self.dispatch_engine, "_pull_request_record", side_effect=fake_pr
        ), mock.patch.object(
            self.dispatch_engine, "write_activity_log", create=True
        ) as log_mock, mock.patch.object(
            self.dispatch_engine, "commit_canonical_task_transition"
        ) as commit_mock:
            changed_first = self.dispatch_engine.reconcile_task_reality(config, status)

        self.assertTrue(changed_first)
        remote_branches.assert_called_once()
        commit_mock.assert_called_once()
        log_types = [call.args[1]["type"] for call in log_mock.call_args_list]
        self.assertEqual(sorted(log_types), ["task_reality_repaired", "task_reality_unresolved"])

        self.assertIn("does not exist on the remote", approved_missing["next"])
        self.assertEqual(approved_missing["status"], "review_approved")
        self.assertEqual(approved_missing["branch"], "task/T-APPROVED-MISSING")
        self.assertEqual(approved_missing["pr_number"], 70)
        self.assertEqual(approved_missing["approved_head"], HEAD)
        self.assertEqual(approved_missing["last_approved_head"], HEAD)
        self.assertEqual(approved_missing["review_gate_sha"], HEAD)
        self.assertEqual(approved_missing["merge_route"], route)
        self.assertEqual(review_present, review_before)
        self.assertEqual(repairable["branch"], "task/T-NEW")
        self.assertEqual(repairable["next"], "Working on PR")

        approved_after_first = deepcopy(approved_missing)
        repairable_after_first = deepcopy(repairable)
        with mock.patch.object(
            self.dispatch_engine,
            "_remote_branch_names",
            return_value=set(remote_branch_set),
        ) as remote_branches, mock.patch.object(
            self.dispatch_engine, "_pull_request_record", side_effect=fake_pr
        ), mock.patch.object(
            self.dispatch_engine, "write_activity_log", create=True
        ) as log_mock, mock.patch.object(
            self.dispatch_engine, "commit_canonical_task_transition"
        ) as commit_mock:
            changed_second = self.dispatch_engine.reconcile_task_reality(config, status)

        self.assertFalse(changed_second)
        remote_branches.assert_called_once()
        log_mock.assert_not_called()
        commit_mock.assert_not_called()
        self.assertEqual(approved_missing, approved_after_first)
        self.assertEqual(review_present, review_before)
        self.assertEqual(repairable, repairable_after_first)

    def test_a_remote_answer_that_comes_or_is_parsed_after_the_deadline_is_refused(self) -> None:
        import common
        import github_bus

        engine = self.dispatch_engine
        self.enterContext(mock.patch.object(common, "ROOT", Path(self.enterContext(tempfile.TemporaryDirectory()))))
        self.enterContext(mock.patch.object(engine, "_origin_url", return_value="https://github.com/alfloop-dev/oday-plus"))
        heads = f"{'a' * 40}\trefs/heads/dev\n"
        updates = [{"ref": "refs/heads/dev", "timestamp": "2026-01-01T00:00:00Z"}]
        record = {
            "number": 7,
            "state": "OPEN",
            "mergedAt": None,
            "headRefName": "dev",
            "isCrossRepository": False,
            "headRepository": {"name": "oday-plus", "nameWithOwner": "alfloop-dev/oday-plus"},
            "headRepositoryOwner": {"login": "alfloop-dev"},
        }
        slug = "alfloop-dev/oday-plus"
        real_loads, real_parse = json.loads, github_bus.parse_remote_head_names
        for name, ask, output, expected in (
            ("branches", lambda: engine._remote_branch_names(10.0, ("github.com", slug)), heads, {"dev"}),
            ("activity", lambda: engine._branch_activity({}, slug, 110.0), json.dumps(updates), updates),
            (
                "pull request",
                lambda: engine._pull_request_record(7, slug, deadline=110.0, config={}),
                json.dumps(record),
                {**record, "merged": False, "baseRepository": slug, "headRepositoryMatchesBase": True},
            ),
        ):
            for late in (None, "answer", "parsing"):
                clock = [100.0]

                def pass_time(stage, _clock=clock, _late=late):
                    if stage == _late:
                        _clock[0] = 110.0

                def answer(args, _output=output, _pass=pass_time, **_kwargs):
                    _pass("answer")
                    return subprocess.CompletedProcess(args, 0, _output, "")

                def loads(text, _pass=pass_time, **kwargs):
                    _pass("parsing")
                    return real_loads(text, **kwargs)

                def parse(text, _pass=pass_time):
                    _pass("parsing")
                    return real_parse(text)

                with (
                    self.subTest(name, late=late),
                    mock.patch.object(time, "monotonic", side_effect=lambda _clock=clock: _clock[0]),
                    mock.patch.object(github_bus, "resolve_gh_binary", return_value="gh"),
                    mock.patch.object(github_bus, "run_gh_process", side_effect=answer),
                    mock.patch.object(github_bus, "run_git_network_process", side_effect=answer),
                    mock.patch.object(github_bus, "parse_remote_head_names", side_effect=parse),
                    mock.patch.object(json, "loads", side_effect=loads),
                ):
                    self.assertEqual(ask(), None if late else expected)

    def test_what_was_seen_first_happened_first_and_a_second_orders_nothing(self) -> None:
        # Asked for in second 30 and answered in 32.
        listed_at = datetime(2027, 1, 1, 12, 0, 30, 500_000, tzinfo=UTC), datetime(2027, 1, 1, 12, 0, 32, 1, tzinfo=UTC)

        def update(second: int | None, kind: str = "push", **fields) -> dict:
            stamp = None if second is None else f"2027-01-01T12:00:{second:02d}Z"
            after = ("0" if "deletion" in kind else "a") * 40
            return {"activity_type": kind, "timestamp": stamp, "after": after, **fields}

        def gone(second: int | None) -> dict:
            return update(second, "branch_deletion")

        for name, listed, before, after, expected in (
            # A list without the branch, and a push GitHub named after it.
            ("pushed a second earlier", False, None, [[update(29)]], False),
            ("pushed in the same second", False, None, [[update(30)]], None),
            ("pushed later", False, None, [[update(31)]], None),
            ("pushed and deleted later", False, None, [[gone(31), update(30)]], False),
            ("pushed again in the same second", False, None, [[update(30), gone(30)]], None),
            ("out of order", False, None, [[gone(29), update(31)]], None),
            ("undated push", False, None, [[update(None)]], None),
            ("undated deletion", False, None, [[gone(None)]], False),
            ("unknown kind", False, None, [[update(31, "something_new")]], False),
            # A push that was known before the list is no excuse for it.
            ("known, then gone in the same second", False, [update(30)], [[gone(30), update(30)]], False),
            ("known, the deletion not yet", False, [update(30)], [[update(30)]], False),
            ("known, nothing after", False, [update(31)], [None], False),
            ("deletion known, pushed again", False, [gone(30)], [[update(30)]], None),
            # A list with the branch, and a deletion GitHub named after it.
            ("deleted after it", True, [update(30)], [[gone(33), update(30)]], False),
            ("deleted after it, push not known", True, [], [[gone(33)]], False),
            # GitHub may still lack a push that came after that deletion and before the list.
            ("deleted in the second it was asked", True, [], [[gone(30)]], None),
            ("deleted while it was answered", True, [update(30)], [[gone(32), update(30)]], None),
            ("deleted before it, pushed again", True, None, [[gone(29)]], True),
            ("the deletion was known", True, [gone(30)], [[gone(30)]], True),
            ("older than what was known", True, [update(32)], [[gone(31)]], True),
            ("undated deletion after it", True, None, [[gone(None)]], None),
            ("pushed again after it", True, [update(30)], [[update(31), gone(30)]], True),
            ("nothing recorded", True, None, [None], True),
            # Not described in full: no deletion and no push, whatever it may have been.
            *(
                row
                for what, half in (
                    ("no commit", {"after": None}),
                    ("no commit's name", {"after": "A" * 40}),
                    ("unknown kind", {"activity_type": "something_new"}),
                    ("no kind", {"activity_type": ["push"]}),
                    ("a deletion that names a commit", {"activity_type": "branch_deletion"}),
                    ("a push of nothing", {"after": "0" * 40}),
                )
                for row in (
                    (f"{what}, listed", True, None, [[update(33, **half)]], None),
                    (f"{what}, listed later", True, None, [[update(29, **half)]], True),
                    (f"{what}, before a deletion", True, None, [[gone(34), update(33, **half)]], False),
                    (f"{what}, after a deletion", True, None, [[update(34, **half), gone(33)]], None),
                    (f"{what}, not listed", False, None, [[update(33, **half)]], False),
                    (f"{what}, after a push", False, None, [[update(34, **half), update(33)]], None),
                )
            ),
            # Two answers after the one list: the later second counts, or the answer
            # that has both. Without either, nobody can say which was last.
            ("pushed, then deleted", False, None, [[update(30)], [gone(30), update(30)]], False),
            ("pushed or deleted last", False, None, [[update(30)], [gone(30)]], None),
            ("pushed later than deleted", False, None, [[update(31)], [gone(30)]], None),
            ("deleted later than pushed", False, None, [[gone(31)], [update(30)]], False),
        ):
            with self.subTest(name, listed=listed):
                self.assertIs(self.dispatch_engine._on_origin(listed, listed_at, before, *after), expected)

    def test_slow_repositories_in_front_do_not_starve_an_open_pr_behind_them(self) -> None:
        import runtime_state
        from multi_repo_registry import resolve_task_repository

        config, _ = self._local_repo_config()
        release = threading.Event()
        self.addCleanup(release.set)
        real_monotonic = time.monotonic
        for name, budget in (("they answer late", 240.0), ("they do not answer", 8.0)):
            with self.subTest(name):
                # Each says something else of its repository, so none shares an answer.
                slow = [
                    _task(id=f"T-SLOW-{i}", status="review", branch="dev", artifacts=[f".orchestrator/slow-{i}-{budget}"])
                    for i in range(3)
                ]
                behind = _task(
                    id="T-OPEN-PR", status="in_progress", branch="task/T-OLD", pr_number=602,
                    artifacts=[".orchestrator/dispatch_engine.py"], next="Keep this note",
                )
                status = {"tasks": [*slow, behind]}
                skipped = [0.0]

                def resolve(settings, task, _blocks=name == "they do not answer", _skipped=skipped):
                    if task["id"].startswith("T-SLOW"):
                        if _blocks:
                            release.wait(60)
                        else:
                            _skipped[0] += 0.15 * 240.0  # more than all repositories may use
                    return resolve_task_repository(settings, task)

                state = runtime_state.default_state()
                rounds, seen = 0, []
                with (
                    mock.patch("multi_repo_registry.resolve_task_repository", side_effect=resolve),
                    mock.patch.object(
                        time, "monotonic", side_effect=lambda _skipped=skipped: real_monotonic() + _skipped[0]
                    ),
                    mock.patch.object(self.dispatch_engine, "TASK_REALITY_RECHECK_BUDGET_SECONDS", budget),
                    mock.patch.object(self.dispatch_engine, "_remote_branch_names", return_value={"dev", "task/T-NEW"}),
                    mock.patch.object(
                        self.dispatch_engine, "_pull_request_record",
                        return_value=_pr(number=602, state="OPEN", headRefName="task/T-NEW"),
                    ),
                    mock.patch.object(self.dispatch_engine, "write_activity_log", create=True),
                    mock.patch.object(self.dispatch_engine, "commit_canonical_task_transition"),
                ):
                    while behind["branch"] != "task/T-NEW" and rounds < 6:
                        before = deepcopy(state)
                        self.dispatch_engine.reconcile_task_reality(config, status, state)
                        rounds += 1
                        seen.append(state["task_reality"]["pr_cursor"])
                        # Restarted from disk, where a writer that read before this
                        # round saves after it.
                        saved = runtime_state.merge_runtime_states(before, deepcopy(state))
                        state = runtime_state.merge_runtime_states(saved, before)
                        self.assertEqual(state["task_reality"]["pr_cursor"], seen[-1])
                self.assertEqual(behind["branch"], "task/T-NEW", seen)
                self.assertEqual(behind["next"], "Keep this note")
                self.assertLessEqual(rounds, 4, seen)

    def test_reconcile_skips_historical_done_cards_and_keeps_branch_facts_on_unknown_pr(self) -> None:
        config, _ = self._local_repo_config()
        done_task = _task(id="T-DONE-PR", status="done", branch="task/T-DONE-PR", pr_number=501)
        active_pr_a = _task(
            id="T-SLOW-PR-A",
            status="in_progress",
            branch="task/T-SLOW-PR-A",
            pr_number=601,
            next="Keep PR A note",
        )
        active_pr_b = _task(
            id="T-HEALTHY-PR-B",
            status="in_progress",
            branch="task/T-HEALTHY-PR-B",
            pr_number=602,
            next="Keep PR B note",
        )
        active_pr_live = _task(
            id="T-LIVE-PR-C",
            status="in_progress",
            branch="dev",
            pr_number=603,
            next="Keep live PR C note",
        )
        no_pr_missing = _todo_task(
            id="T-NO-PR-MISS",
            status="in_progress",
            branch="task/T-NO-PR-MISS",
            next="Old note",
        )
        status = {"tasks": [done_task, active_pr_a, active_pr_b, active_pr_live, no_pr_missing]}
        state: dict = {}
        queried_rounds: list[list[int]] = []
        current_round: list[int] = []

        def fake_pr(pr_number: int, _repo: str, *, deadline: float, config: dict, **_kwargs):
            current_round.append(pr_number)
            if pr_number == 601:
                # It uses up all the time that the PRs have.
                late[0] += max(0.0, deadline - time.monotonic())
                return None
            if pr_number == 602:
                return _pr(number=602, state="CLOSED", merged=False, headRefName="task/T-HEALTHY-PR-B")
            return _pr(number=pr_number, state="OPEN", headRefName="dev")

        # Round 1: slow PR 601 times out first; PR 602's vanished delivered branch
        # is still reported with "its PR status could not be verified", and the
        # existing-branch PR card stays untouched.
        sv = self.dispatch_engine._supervisor_module()
        late, real_monotonic = [0.0], time.monotonic
        self.enterContext(mock.patch.object(time, "monotonic", side_effect=lambda: real_monotonic() + late[0]))
        self.enterContext(mock.patch.object(self.dispatch_engine, "TASK_REALITY_RECHECK_BUDGET_SECONDS", 240.0))
        current_round = []
        with mock.patch.object(
            self.dispatch_engine, "_remote_branch_names", return_value={"dev"}
        ), mock.patch.object(
            self.dispatch_engine, "_pull_request_record", side_effect=fake_pr
        ), mock.patch.object(
            sv, "write_activity_log"
        ), mock.patch.object(
            sv, "commit_canonical_task_transition"
        ), mock.patch.object(
            self.dispatch_engine, "write_activity_log", create=True
        ), mock.patch.object(
            self.dispatch_engine, "commit_canonical_task_transition"
        ):
            changed1 = self.dispatch_engine.reconcile_task_reality(config, status, state)
        queried_rounds.append(current_round)

        self.assertTrue(changed1)
        self.assertNotIn(501, queried_rounds[0])
        self.assertEqual(queried_rounds[0][0], 601)
        self.assertEqual(state.get("task_reality", {}).get("pr_cursor"), "T-HEALTHY-PR-B")
        first_cursor_rev = state["task_reality"]["pr_cursor_revision"]
        self.assertGreaterEqual(first_cursor_rev, 1)
        self.assertIn("does not exist on the remote", active_pr_a["next"])
        self.assertIn("its PR status could not be verified", active_pr_a["next"])
        self.assertNotIn("no open PR names a replacement", active_pr_a["next"])
        self.assertEqual(active_pr_live["next"], "Keep live PR C note")
        self.assertIn("does not exist on the remote", no_pr_missing["next"])

        # Round 2: cursor rotates directly to T-HEALTHY-PR-B (602) before slow 601.
        current_round = []
        active_pr_b["next"] = "Keep PR B note"
        with mock.patch.object(
            self.dispatch_engine, "_remote_branch_names", return_value={"dev"}
        ), mock.patch.object(
            self.dispatch_engine, "_pull_request_record", side_effect=fake_pr
        ), mock.patch.object(
            sv, "write_activity_log"
        ), mock.patch.object(
            sv, "commit_canonical_task_transition"
        ), mock.patch.object(
            self.dispatch_engine, "write_activity_log", create=True
        ), mock.patch.object(
            self.dispatch_engine, "commit_canonical_task_transition"
        ):
            changed2 = self.dispatch_engine.reconcile_task_reality(config, status, state)
        queried_rounds.append(current_round)

        self.assertTrue(changed2)
        self.assertEqual(queried_rounds[1][0], 602)
        self.assertGreater(state["task_reality"]["pr_cursor_revision"], first_cursor_rev)
        self.assertIn("closed without merging", active_pr_b["next"])

        # Direct task_reality_findings check for omitted pull_request (_UNSET).
        findings_unset = task_reality.task_reality_findings(
            _task(id="T-UNSET", status="in_progress", branch="task/T-UNSET", pr_number=700),
            branch_exists=False,
        )
        self.assertEqual([f["kind"] for f in findings_unset], ["branch_missing"])
        self.assertIn("its PR status could not be verified", findings_unset[0]["detail"])
        self.assertNotIn("no open PR", findings_unset[0]["detail"])

    def test_pr_url_and_legacy_pr_are_delivery_evidence_and_resolve_consistently(self) -> None:
        config, slug = self._local_repo_config()
        gh_url = f"https://github.com/{slug}/pull/88"
        other_host_url = f"https://ghe.example.test/{slug}/pull/88"
        other_repo_url = "https://github.com/other/repo/pull/88"
        pr_closed = _pr(number=88, state="CLOSED", merged=False, headRefName="task/T-URL-CLOSED")

        cases = [
            ("pr_url only in_progress missing", {"pr_url": gh_url}, None, "branch_missing", "its PR status could not be verified"),
            ("legacy pr url only missing", {"pr": gh_url}, None, "branch_missing", "its PR status could not be verified"),
            ("legacy pr int only missing", {"pr": 88}, None, "branch_missing", "its PR status could not be verified"),
            ("legacy pr hash string only", {"pr": "#88"}, None, "branch_missing", "its PR status could not be verified"),
            ("pr_url closed PR", {"id": "T-URL-CLOSED", "branch": "task/T-URL-CLOSED", "pr_url": gh_url}, pr_closed, "pr_closed_unmerged", "closed without merging"),
            ("legacy pr closed PR", {"id": "T-URL-CLOSED", "branch": "task/T-URL-CLOSED", "pr": gh_url}, pr_closed, "pr_closed_unmerged", "closed without merging"),
            ("foreign host pr_url", {"pr_url": other_host_url}, pr_closed, "branch_missing", "its PR status could not be verified"),
            ("foreign repo pr_url", {"pr_url": other_repo_url}, pr_closed, "branch_missing", "its PR status could not be verified"),
            ("conflicting pr_number and pr_url", {"pr_number": 99, "pr_url": gh_url}, pr_closed, "branch_missing", "its PR status could not be verified"),
            ("malformed pr_url", {"pr_url": "not-a-url"}, pr_closed, "branch_missing", "its PR status could not be verified"),
        ]
        for label, extra, pr_reply, expected_kind, expected_text in cases:
            with self.subTest(label=label):
                task = _todo_task(
                    id=str(extra.get("id") or "T-URL"),
                    status="in_progress",
                    branch=str(extra.get("branch") or "task/T-URL"),
                    next="Has PR",
                    **{k: v for k, v in extra.items() if k not in {"id", "branch"}},
                )
                status = {"tasks": [task]}
                with (
                    mock.patch.object(self.dispatch_engine, "_remote_branch_names", return_value=set()),
                    mock.patch.object(self.dispatch_engine, "_pull_request_record", return_value=pr_reply) as pr_mock,
                    mock.patch.object(self.dispatch_engine, "write_activity_log", create=True),
                    mock.patch.object(self.dispatch_engine, "commit_canonical_task_transition"),
                ):
                    changed = self.dispatch_engine.reconcile_task_reality(config, status)
                self.assertTrue(changed)
                self.assertIn(expected_text, task["next"])
                if label in {"foreign host pr_url", "foreign repo pr_url", "conflicting pr_number and pr_url", "malformed pr_url"}:
                    pr_mock.assert_not_called()
                elif pr_reply is not None:
                    pr_mock.assert_called_once()
                    self.assertEqual(pr_mock.call_args.args[0], 88)
                self.assertTrue(task_reality.task_has_delivery_evidence(task))
                if expected_kind == "pr_closed_unmerged":
                    self.assertIn("does not exist on the remote", task["next"])

    def test_v100_pr_head_repo_branch_usability_and_overlong_pr_numbers(self) -> None:
        slug = "alfloop-dev/oday-plus"
        gh_url = f"https://github.com/{slug}/pull/88"
        same_repo_pr = _pr(
            number=88,
            state="OPEN",
            headRefName="task/T-REAL-HEAD",
            isCrossRepository=False,
            baseRepository=slug,
            headRepository={"nameWithOwner": slug},
            headRepositoryOwner={"login": "alfloop-dev"},
            headRepositoryMatchesBase=True,
        )
        fork_pr = {
            **same_repo_pr,
            "isCrossRepository": True,
            "headRepository": {"nameWithOwner": "fork-owner/oday-plus"},
            "headRepositoryOwner": {"login": "fork-owner"},
            "headRepositoryMatchesBase": False,
        }
        mismatched_repo_pr = {
            **same_repo_pr,
            "headRepository": {"nameWithOwner": "other/oday-plus"},
            "headRepositoryMatchesBase": False,
        }
        missing_flag_pr = {k: v for k, v in same_repo_pr.items() if k != "isCrossRepository"}

        for field in ("pr_url", "pr"):
            for label, pr_rec, pr_head_exists, should_repair in (
                ("same repo existing branch", same_repo_pr, True, True),
                ("fork PR rejected", fork_pr, True, False),
                ("mismatched head repo rejected", mismatched_repo_pr, True, False),
                ("missing isCrossRepository rejected", missing_flag_pr, True, False),
                ("nonexistent head branch rejected", same_repo_pr, False, False),
                ("unknown head branch existence rejected", same_repo_pr, None, False),
                ("unusable head branch @", {**same_repo_pr, "headRefName": "@"}, True, False),
                ("unusable head branch HEAD", {**same_repo_pr, "headRefName": "HEAD"}, True, False),
                ("unusable head branch dotdot", {**same_repo_pr, "headRefName": "task/a..b"}, True, False),
                ("unusable head branch lock", {**same_repo_pr, "headRefName": "task/foo.lock"}, True, False),
                ("unusable head branch dash", {**same_repo_pr, "headRefName": "-bad"}, True, False),
            ):
                with self.subTest(field=field, label=label):
                    task = _todo_task(
                        id="T-HEAD-CHK",
                        status="in_progress",
                        branch="task/T-MISSING",
                        next="Working",
                        **{field: gh_url},
                    )
                    results = task_reality.reconcile_tasks(
                        [task],
                        probe=lambda _t, _pr_rec=pr_rec, _exists=pr_head_exists: {
                            "branch_exists": False,
                            "pull_request": _pr_rec,
                            "pr_head_branch_exists": _exists,
                        },
                    )
                    if should_repair:
                        self.assertEqual(task["branch"], "task/T-REAL-HEAD")
                        self.assertEqual(task["next"], "Working")
                        self.assertTrue(results[0]["applied"])
                    else:
                        self.assertEqual(task["branch"], "task/T-MISSING")
                        self.assertEqual(results[0]["applied"], [])
                        self.assertFalse(results[0]["findings"][0]["repairable"])

        import threading
        import time

        import worker_workspace

        self.assertFalse(worker_workspace.branch_name_is_usable("@"))
        self.assertTrue(worker_workspace.branch_name_is_usable("task/T-REAL-HEAD"))

        # Same-name, missing, unknown, closed, and cross-repo PR heads must never
        # invoke branch_name_is_usable; probe-supplied usability must skip post-probe calls.
        with mock.patch.object(task_reality, "branch_name_is_usable") as usable_spy:
            for label, branch_name, pr_rec, pr_exists, pr_usable in (
                ("same name", "task/T-REAL-HEAD", same_repo_pr, True, task_reality._UNSET),
                ("missing head", "task/T-MISSING", same_repo_pr, False, task_reality._UNSET),
                ("unknown head", "task/T-MISSING", same_repo_pr, None, task_reality._UNSET),
                ("closed pr", "task/T-MISSING", {**same_repo_pr, "state": "CLOSED"}, True, task_reality._UNSET),
                ("fork pr", "task/T-MISSING", fork_pr, True, task_reality._UNSET),
                ("probe supplied usable", "task/T-MISSING", same_repo_pr, True, True),
            ):
                with self.subTest(skip_usable=label):
                    candidate = _todo_task(
                        id="T-SKIP-USABLE",
                        status="in_progress",
                        branch=branch_name,
                        next="Working",
                        pr_number=88,
                    )
                    probe_data = {
                        "branch_exists": False,
                        "pull_request": pr_rec,
                        "pr_head_branch_exists": pr_exists,
                    }
                    if pr_usable is not task_reality._UNSET:
                        probe_data["pr_head_branch_usable"] = pr_usable
                    task_reality.reconcile_tasks([candidate], probe=lambda _t, _d=probe_data: _d)
            usable_spy.assert_not_called()

        # Bounded branch_name_is_usable returns False promptly when git blocks on startup or exit.
        real_sub_run = subprocess.run
        for block_mode in ("startup", "exit"):
            with self.subTest(slow_check_ref_format=block_mode):
                release = threading.Event()
                started = threading.Event()

                def hanging_run(cmd, *_a, _mode=block_mode, _release=release, _started=started, **_kw):
                    if isinstance(cmd, list) and cmd[:2] == ["git", "check-ref-format"]:
                        _started.set()
                        if _mode == "startup":
                            _release.wait(10.0)
                            raise OSError("slow startup released")
                        _release.wait(10.0)
                        return subprocess.CompletedProcess(cmd, 0, "", "")
                    return real_sub_run(cmd, *_a, **_kw)

                branch_name = f"task/T-SLOW-{block_mode}"
                t0 = time.monotonic()
                try:
                    with mock.patch.object(worker_workspace.subprocess, "run", side_effect=hanging_run):
                        ok = worker_workspace.branch_name_is_usable(
                            branch_name, deadline=time.monotonic() + 0.15
                        )
                finally:
                    release.set()
                self.assertTrue(started.is_set())
                self.assertFalse(ok)
                self.assertLess(time.monotonic() - t0, 2.0)

        overlong = "9" * 5000
        leading_zero_overlong = ("0" * 5000) + "88"
        for label, task in (
            ("pr_number overlong str", {"id": "T-OV1", "pr_number": overlong}),
            ("pr_url overlong", {"id": "T-OV2", "pr_url": f"https://github.com/{slug}/pull/{overlong}"}),
            ("legacy pr hash overlong", {"id": "T-OV3", "pr": f"#{overlong}"}),
            ("legacy pr int overlong", {"id": "T-OV4", "pr": 10**30}),
            ("pr_number int overlong", {"id": "T-OV5", "pr_number": 10**30}),
            ("pr_number leading zeros overlong", {"id": "T-LZ1", "pr_number": leading_zero_overlong}),
            ("pr_url leading zeros overlong", {"id": "T-LZ2", "pr_url": f"https://github.com/{slug}/pull/{leading_zero_overlong}"}),
            ("legacy pr str leading zeros overlong", {"id": "T-LZ3", "pr": leading_zero_overlong}),
            ("legacy pr hash leading zeros overlong", {"id": "T-LZ4", "pr": f"#{leading_zero_overlong}"}),
            ("legacy pr dict leading zeros overlong", {"id": "T-LZ5", "pr": {"number": leading_zero_overlong}}),
        ):
            with self.subTest(overlong=label):
                self.assertEqual(
                    task_reality.task_pull_request_reference(task, repository=slug, host="github.com"),
                    (True, None),
                )
                self.assertTrue(task_reality.task_has_delivery_evidence(task))

        for label, task in (
            ("pr_number normal int", {"id": "T-OK1", "pr_number": 88}),
            ("pr_number short leading zero", {"id": "T-OK2", "pr_number": "088"}),
            ("legacy pr hash short leading zero", {"id": "T-OK3", "pr": "#088"}),
        ):
            with self.subTest(valid_pr=label):
                self.assertEqual(
                    task_reality.task_pull_request_reference(task, repository=slug, host="github.com"),
                    (True, 88),
                )


if __name__ == "__main__":
    unittest.main()
