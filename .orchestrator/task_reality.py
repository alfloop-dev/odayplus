from __future__ import annotations

"""Compare a task record against the git and GitHub reality it points at.

The board carries fields that name things outside itself - `branch`,
`pr_number`, `merge_route`, `review_gate_sha`. Nothing has ever checked whether
those names still resolve, so when one drifts the task does not fail loudly; it
stops being dispatchable and waits for a person to notice. Between 2026-08-19
and 2026-08-20 four distinct drifts were each cleared by hand:

  * `merge_route` said `queued` while the dev merge queue was empty
  * `branch` named a branch deleted when its PR was closed as superseded
  * `pr_number` pointed at that closed PR rather than the one that replaced it
  * `review_gate_sha` was unset while the head carried no status check

This module answers one question - does the record still match reality - and
splits the answer in two.

**It repairs only what reality determines uniquely.** If a task's branch no
longer exists and its open PR names exactly one head ref, that ref is the
branch; there is nothing to decide. **Everything else it reports** onto the task
record and leaves alone.

That split is the whole design. A reconciler that guesses becomes a component
which can rewrite any field on any task with no reviewer, which is the shape of
the very problem it is here to fix: on 2026-08-19 a worker blocked by the done
gate edited the done gate. So this one is deliberately incapable of choosing
between two possible truths. When it cannot tell, it says so and stops.
"""

import sys
from collections.abc import Callable
from pathlib import Path
from typing import Any

MERGE_ROUTE_FIELD = "merge_route"

#: `merge_group_recovery` value for a pending failure cause that names the
#: route's attempt but cannot be resolved (see `ai_status`'s
#: `merge_group_route_recovery_hold`).
MERGE_ROUTE_RECOVERY_UNRESOLVED = "unresolved"

#: Statuses whose records still point at live work. A terminal task's fields are
#: history and must not be rewritten.
ACTIVE_TASK_STATUSES = frozenset(
    {"todo", "in_progress", "blocked", "review", "review_approved"}
)

#: Statuses that assert a reviewer has frozen a head, so a missing gate matters.
REVIEW_GATE_STATUSES = frozenset({"review", "review_approved"})

# A task may name the branch that its future work will use before that branch
# has been materialized.  These fields are the durable evidence that the task
# has already crossed that boundary.  Keep this list explicit: treating every
# non-empty task field as delivery evidence would make a newly assigned todo
# task fail closed again merely because it has planning metadata.
DELIVERY_EVIDENCE_FIELDS = frozenset(
    {
        "pr_number",
        "review_submission",
        "approved_head",
        "last_approved_head",
        "review_gate_sha",
        "merge_route",
        "delivery",
        "cross_repo_delivery_gate",
        "delivery_blockers",
    }
)

_UNSET: Any = object()

TASK_BLOCKER_FIELDS = frozenset({"blocker", "blocked_by"})


def _ai_status_module() -> Any:
    try:
        import ai_status
    except ImportError:
        scripts_dir = str(Path(__file__).resolve().parent.parent / "scripts")
        if scripts_dir not in sys.path:
            sys.path.insert(0, scripts_dir)
        import ai_status
    return ai_status


def _text(value: Any) -> str:
    return str(value or "").strip()


def _has_nonempty_value(value: Any) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, (dict, list, tuple, set)):
        return bool(value)
    return bool(_text(value))


def _task_has_open_blockers_field(task: dict[str, Any]) -> bool:
    value = task.get("blockers")
    if isinstance(value, (list, tuple, set)):
        for item in value:
            if isinstance(item, dict):
                if _text(item.get("status")).lower() != "resolved":
                    return True
            elif _has_nonempty_value(item):
                return True
        return False
    if isinstance(value, dict):
        return bool(value) and _text(value.get("status")).lower() != "resolved"
    return _has_nonempty_value(value)


def _same_task_board_blockers(
    task_id: str, board_blockers: Any
) -> tuple[list[dict[str, Any]], bool]:
    """Return ``(same_task_blockers, has_open_blocker)`` for board-level blockers."""

    if board_blockers is None:
        return [], False
    if not isinstance(board_blockers, (list, tuple)):
        return [], True
    same_task: list[dict[str, Any]] = []
    for item in board_blockers:
        if not isinstance(item, dict):
            return [], True
        if not task_id or _text(item.get("task_id")) != task_id:
            continue
        same_task.append(item)
        if _text(item.get("status")).lower() != "resolved":
            return same_task, True
    return same_task, False


def _waiting_for_is_resolved_history(
    task: dict[str, Any], same_task_blockers: list[dict[str, Any]]
) -> bool:
    """Return True only when ``waiting_for`` matches the latest resolved blocker."""

    if not same_task_blockers:
        return False
    latest = same_task_blockers[-1]
    if _text(latest.get("status")).lower() != "resolved":
        return False
    if not _text(latest.get("resolved_at")):
        return False
    task_waiting = _text(task.get("waiting_for"))
    latest_waiting = _text(latest.get("waiting_for"))
    if not task_waiting or not latest_waiting:
        return False
    if task_waiting.casefold() != latest_waiting.casefold():
        return False
    task_owner = _text(task.get("owner"))
    latest_owner = _text(latest.get("owner"))
    if not task_owner or not latest_owner:
        return False
    return task_owner.casefold() == latest_owner.casefold()


def task_has_unresolved_blocker_or_wait(
    task: dict[str, Any],
    *,
    board_blockers: list[dict[str, Any]] | tuple[dict[str, Any], ...] | None = None,
) -> bool:
    """Return whether a task record carries an active block, wait, or human gate."""

    status = _text(task.get("status")).lower()
    if status == "blocked":
        return True
    if _text(task.get("dispatch_hold_reason")):
        return True
    if any(_has_nonempty_value(task.get(field)) for field in TASK_BLOCKER_FIELDS):
        return True
    if _task_has_open_blockers_field(task):
        return True
    same_task_blockers, has_open_board_blocker = _same_task_board_blockers(
        _text(task.get("id")), board_blockers
    )
    if has_open_board_blocker:
        return True
    if _text(task.get("waiting_for")) and not (
        status == "in_progress"
        and _waiting_for_is_resolved_history(task, same_task_blockers)
    ):
        return True
    if _ai_status_module().task_unresolved_human_or_independent_gate_reason(task):
        return True
    return False


def task_has_delivery_evidence(task: dict[str, Any]) -> bool:
    """Return whether a task record proves that branch work was materialized.

    A positive PR number is evidence even when the PR lookup later fails.  The
    other fields are records written by review, routing, and delivery paths;
    any non-empty value must keep the missing-branch guard fail-closed.
    """

    pr_number = task.get("pr_number")
    if isinstance(pr_number, bool):
        if pr_number:
            return True
    else:
        try:
            if int(pr_number or 0) > 0:
                return True
        except (TypeError, ValueError):
            if _text(pr_number):
                return True

    for field in DELIVERY_EVIDENCE_FIELDS - {"pr_number"}:
        value = task.get(field)
        if isinstance(value, (dict, list, tuple, set)):
            if value:
                return True
        elif _text(value):
            return True
    return False


def task_reality_findings(
    task: dict[str, Any],
    *,
    pull_request: dict[str, Any] | None = _UNSET,
    branch_exists: bool | None,
    head_has_review_gate: bool | None = None,
    merge_group_recovery: bool | str = False,
    has_open_blocker: bool = False,
    board_blockers: list[dict[str, Any]] | tuple[dict[str, Any], ...] | None = None,
) -> list[dict[str, Any]]:
    """Describe every way ``task`` disagrees with what it names.

    ``pull_request`` is the PR dict for ``task['pr_number']``, ``None`` when
    explicitly confirmed absent, or omitted (``_UNSET``) when not probed /
    unknown. ``branch_exists`` is ``True``/``False`` when remote branch
    presence was probed, or ``None`` (or non-bool) when unknown; unknown skips
    only branch-dependent checks while preserving independent PR, route, and
    review-gate checks. ``head_has_review_gate`` is whether the approved head
    carries the required review status, or ``None`` when not probed.
    ``merge_group_recovery`` says whether a merge_group recovery holds
    ``task['merge_route']``: ``"recovery"`` (or ``True``) when the route is
    bound to a committed failure cause still awaiting its reviewer,
    ``"unresolved"`` when a pending failure cause names this route's attempt
    but cannot be resolved, and falsy when no recovery holds it.
    ``has_open_blocker`` says whether an external/board-level open blocker is
    known for this task. ``board_blockers`` passes the board-level blocker list
    so open same-task blockers keep repairs fail-closed and historical
    ``waiting_for`` retained by ``blocker -> start`` can be verified against
    the latest resolved same-task blocker.

    Every finding carries ``repairable``. A repairable finding states the single
    value reality allows; the rest carry only a description.
    """

    findings: list[dict[str, Any]] = []
    status = _text(task.get("status")).lower()
    if status not in ACTIVE_TASK_STATUSES:
        return findings

    branch = _text(task.get("branch"))
    pull_request_record = pull_request if isinstance(pull_request, dict) else None
    pull_request_confirmed_absent = pull_request is None
    pr_state = _text((pull_request_record or {}).get("state")).upper()
    pr_merged = bool((pull_request_record or {}).get("merged"))
    pr_head_ref = _text((pull_request_record or {}).get("headRefName"))

    # Assignment creates the durable task before the per-task branch is
    # published.  That is an expected pre-materialization state only for a
    # plain todo record.  Once the task has advanced, or any PR/delivery fact
    # exists, a missing branch remains an integrity failure.
    pre_materialization = (
        status == "todo"
        and pull_request_record is None
        and not task_has_delivery_evidence(task)
    )
    if branch and branch_exists is False and not pre_materialization:
        # A branch that no longer resolves cannot be leased, and every dispatch
        # fails `unverifiable_refs` until someone corrects the record.
        if pr_state == "OPEN" and pr_head_ref and pr_head_ref != branch:
            findings.append(
                {
                    "kind": "branch_missing",
                    "repairable": True,
                    "field": "branch",
                    "value": pr_head_ref,
                    "detail": (
                        f"recorded branch `{branch}` does not exist on the remote; the open "
                        f"PR #{pull_request_record.get('number')} is on `{pr_head_ref}`"
                    ),
                }
            )
        else:
            findings.append(
                {
                    "kind": "branch_missing",
                    "repairable": False,
                    "field": "branch",
                    "detail": (
                        f"recorded branch `{branch}` does not exist on the remote and no open "
                        "PR names a replacement; an owner must point the task at real work"
                    ),
                }
            )

    if pull_request_record is not None and pr_state == "CLOSED" and not pr_merged:
        # Which PR replaced it is not derivable: a supersession may be recorded
        # in a comment, another branch, or nowhere at all. Say so; do not guess.
        findings.append(
            {
                "kind": "pr_closed_unmerged",
                "repairable": False,
                "field": "pr_number",
                "detail": (
                    f"recorded PR #{pull_request_record.get('number')} is closed without merging; an "
                    "owner must point the task at the PR that delivers it"
                ),
            }
        )

    if (
        pr_merged
        and isinstance(task.get(MERGE_ROUTE_FIELD), dict)
        and merge_group_recovery == MERGE_ROUTE_RECOVERY_UNRESOLVED
    ):
        # A pending merge_group failure names this attempt, but its cause
        # cannot be resolved. The route is the evidence it is judged against;
        # releasing it as an ordinary merge would erase the recovery for good.
        findings.append(
            {
                "kind": "merge_route_recovery_unresolved",
                "repairable": False,
                "field": MERGE_ROUTE_FIELD,
                "detail": (
                    f"PR #{pull_request_record.get('number')} is merged while a pending merge_group "
                    "failure for this route cannot be resolved; the route is kept until an "
                    "owner or reviewer resolves that cause"
                ),
            }
        )
    elif pr_merged and isinstance(task.get(MERGE_ROUTE_FIELD), dict) and not merge_group_recovery:
        # The record described an attempt to get the PR merged. It merged.
        # Except under a merge_group recovery: there the route is the
        # admission record the owed reviewer decision is bound to, and it is
        # released with that cause, not with the merge.
        findings.append(
            {
                "kind": "merge_route_after_merge",
                "repairable": True,
                "field": MERGE_ROUTE_FIELD,
                "value": None,
                "detail": (
                    f"PR #{pull_request_record.get('number')} is merged, so the merge routing record "
                    "no longer describes anything"
                ),
            }
        )

    if (
        head_has_review_gate is False
        and status in REVIEW_GATE_STATUSES
        and _text(task.get("approved_head"))
    ):
        # Stamping a required check is a governance act. It is never repaired
        # here, however obvious the omission looks.
        findings.append(
            {
                "kind": "review_gate_absent",
                "repairable": False,
                "field": "review_gate_sha",
                "detail": (
                    "the reviewer-approved head carries no review gate status, so the required "
                    "check reads as absent; a reviewer must re-emit it"
                ),
            }
        )

    if (
        not findings
        and status == "in_progress"
        and branch
        and branch_exists is True
        and pull_request_confirmed_absent
        and not task_has_delivery_evidence(task)
        and not task_has_unresolved_blocker_or_wait(
            task, board_blockers=board_blockers
        )
        and not has_open_blocker
        and not merge_group_recovery
        and _text(task.get("id"))
        and task.get("next")
    ):
        # Reconstruct the *single* former cause through the same rules and
        # formatter that reported it. Do not parse prose or guess progress.
        # The recursive call cannot enter here: its branch_exists is False.
        previous = task_reality_findings(
            task, pull_request=None, branch_exists=False,
            head_has_review_gate=head_has_review_gate,
        )
        if (
            len(previous) == 1
            and previous[0]["kind"] == "branch_missing"
            and not previous[0]["repairable"]
            and task["next"] == unrepairable_summary(_text(task["id"]), previous)
        ):
            findings.append({
                "kind": "branch_missing_resolved",
                "repairable": True,
                "field": "next",
                "value": None,
                "detail": (
                    f"recorded branch `{branch}` now exists on the remote; "
                    "removed only its exact obsolete missing-branch warning"
                ),
            })

    return findings


def apply_task_reality_repairs(
    task: dict[str, Any], findings: list[dict[str, Any]]
) -> list[dict[str, Any]]:
    """Apply the repairable findings to ``task``; return the ones applied."""

    applied: list[dict[str, Any]] = []
    for finding in findings:
        if not finding.get("repairable"):
            continue
        field = _text(finding.get("field"))
        if not field:
            continue
        value = finding.get("value")
        if value is None:
            if task.pop(field, None) is None:
                continue
        else:
            if task.get(field) == value:
                continue
            task[field] = value
        applied.append(finding)
    return applied


def unrepairable_summary(task_id: str, findings: list[dict[str, Any]]) -> str:
    """One line an operator can act on, or an empty string when all was fixed."""

    outstanding = [f for f in findings if not f.get("repairable")]
    if not outstanding:
        return ""
    reasons = "; ".join(_text(f.get("detail")) for f in outstanding if _text(f.get("detail")))
    return (
        f"Task {task_id} names work that does not resolve: {reasons}. "
        "Dispatch cannot proceed until the record matches reality."
    )


def reconcile_tasks(
    tasks: list[dict[str, Any]],
    *,
    probe: Callable[[dict[str, Any]], dict[str, Any]],
) -> list[dict[str, Any]]:
    """Reconcile every task, returning one result per task that had findings.

    ``probe`` supplies the reality for one task as a mapping with
    ``pull_request``, ``branch_exists`` and optionally ``head_has_review_gate``
    and ``merge_group_recovery``.
    Injecting it keeps this module free of network calls and testable against
    the exact drifts observed in production.
    """

    results: list[dict[str, Any]] = []
    for task in tasks:
        task_id = _text(task.get("id"))
        if not task_id:
            continue
        try:
            reality = probe(task)
        except Exception:
            # A probe that cannot answer is not evidence of drift. Leave the
            # record alone rather than "repairing" it from a failed lookup.
            continue
        if not isinstance(reality, dict):
            continue
        raw_branch_exists = reality.get("branch_exists")
        branch_exists = raw_branch_exists if isinstance(raw_branch_exists, bool) else None
        pull_request = reality["pull_request"] if "pull_request" in reality else _UNSET
        board_blockers = (
            reality["board_blockers"]
            if "board_blockers" in reality
            else reality.get("blockers")
        )
        findings = task_reality_findings(
            task,
            pull_request=pull_request,
            branch_exists=branch_exists,
            head_has_review_gate=reality.get("head_has_review_gate"),
            merge_group_recovery=reality.get("merge_group_recovery") or False,
            has_open_blocker=bool(reality.get("has_open_blocker")),
            board_blockers=board_blockers,
        )
        if not findings:
            continue
        applied = apply_task_reality_repairs(task, findings)
        results.append(
            {
                "task_id": task_id,
                "findings": findings,
                "applied": applied,
                "summary": unrepairable_summary(task_id, findings),
            }
        )
    return results
