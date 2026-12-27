from __future__ import annotations

import os
import subprocess
import sys
import tempfile
import unittest
import unittest.mock as mock
from copy import deepcopy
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
    pr = {"number": 10, "state": "OPEN", "merged": False, "headRefName": "task/T-1"}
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


def _delivery_evidence_samples() -> dict[str, object]:
    return {
        "pr_number": 812,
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
            task, pull_request=pr, branch_exists=False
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

        def probe(_t):
            return {"pull_request": None, "branch_exists": True}

        results = task_reality.reconcile_tasks([task], probe=probe)

        self.assertEqual(len(results), 1)
        self.assertEqual(results[0]["summary"], "")
        self.assertEqual([f["field"] for f in results[0]["applied"]], ["next"])
        self.assertEqual(task, {k: v for k, v in before.items() if k != "next"})
        self.assertEqual(task_reality.reconcile_tasks([task], probe=probe), [])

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
            ("multiple former causes", {"next": multi_warning}, {"branch_exists": True}),
            ("missing answer", {}, {}),
            ("unknown answer", {}, {"branch_exists": None}),
            ("truthy string", {}, {"branch_exists": "unknown"}),
            ("truthy number", {}, {"branch_exists": 1}),
            ("still missing", {}, {"branch_exists": False}),
            ("no branch", {"branch": ""}, {"branch_exists": True}),
            ("no task id", {"id": ""}, {"branch_exists": True}),
            ("PR returned", {}, {"branch_exists": True, "pull_request": _pr()}),
            ("closed PR", {}, {"branch_exists": True, "pull_request": _pr(state="CLOSED")}),
            ("recovery held", {}, {"branch_exists": True, "merge_group_recovery": "unresolved"}),
            ("unrelated progress", {"next": "Worker progress"}, {"branch_exists": True}),
        ]
        for name, overrides, reality in cases:
            with self.subTest(case=name):
                candidate = {**task, "next": warning, **overrides}
                before = deepcopy(candidate)
                results = task_reality.reconcile_tasks([candidate], probe=lambda _t, reality=reality: reality)
                self.assertEqual(candidate, before)
                self.assertFalse(any(r["applied"] for r in results))

        def failing_probe(_t):
            raise RuntimeError("remote lookup failed")

        task["next"] = warning
        self.assertEqual(task_reality.reconcile_tasks([task], probe=failing_probe), [])
        self.assertEqual(task["next"], warning)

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

    def test_a_closed_pr_does_not_supply_a_branch(self) -> None:
        """A closed PR's head ref is usually deleted too, so adopting it would
        replace one dead name with another."""
        task = _task(branch="gone")
        pr = _pr(number=822, state="CLOSED", headRefName="single-runtime-release-0d1603cf")

        findings = task_reality.task_reality_findings(
            task, pull_request=pr, branch_exists=False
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

        self.dispatch_engine = dispatch_engine

    def _local_repo_config(self) -> tuple[dict, str]:
        slug = self.dispatch_engine._this_repository_slug()
        self.assertTrue(slug, "local checkout origin slug must resolve")
        return {"github_bus": {"repo": slug}}, str(slug)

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
        self.assertEqual(pr_probe.call_args_list, [mock.call(42, slug), mock.call(42, slug)])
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

        def fake_pr(pr_number: int, _repository: str):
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


if __name__ == "__main__":
    unittest.main()
