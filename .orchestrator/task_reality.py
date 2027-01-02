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

import re
from collections.abc import Callable
from typing import Any
from urllib.parse import urlsplit

from worker_workspace import branch_name_is_usable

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
        "pr_url",
        "pr",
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

_PULL_URL_PATH_RE = re.compile(r"^/([^/\s]+)/([^/\s]+)/pull/([1-9]\d*)$")
_MAX_PR_NUMBER = (1 << 63) - 1
_MAX_PR_NUMBER_DIGITS = len(str(_MAX_PR_NUMBER))

_UNSET: Any = object()

TASK_BLOCKER_FIELDS = frozenset({"blocker", "blocked_by"})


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


def task_has_unresolved_blocker_or_wait(
    task: dict[str, Any],
    *,
    board_obligation_reason: Any = _UNSET,
    waiting_for_is_historical: bool = False,
) -> bool:
    """Keep local blockers and unproven waits in addition to the shared board verdict.

    Only an explicit ``None`` from the board probe proves no obligation; an
    omitted or malformed result cannot authorize clearing progress text.
    """

    if board_obligation_reason is not None or _text(task.get("status")).lower() == "blocked":
        return True
    if _text(task.get("dispatch_hold_reason")):
        return True
    if any(_has_nonempty_value(task.get(field)) for field in TASK_BLOCKER_FIELDS):
        return True
    if _task_has_open_blockers_field(task):
        return True
    # The shared obligation rule deliberately permits ordinary worker waits.
    # This repair is narrower: any wait needs positive historical proof.
    return bool(_text(task.get("waiting_for"))) and waiting_for_is_historical is not True


def _pr_field_declared(value: Any) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, (dict, list, tuple, set)):
        return bool(value)
    if isinstance(value, int):
        return value != 0
    return bool(_text(value))


def _positive_pr_int(value: Any) -> int | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value if 0 < value <= _MAX_PR_NUMBER else None
    text = _text(value)
    if not text or len(text) > _MAX_PR_NUMBER_DIGITS:
        return None
    if text.isascii() and text.isdigit():
        stripped = text.lstrip("0")
        if not stripped:
            return None
        try:
            number = int(stripped)
        except ValueError:
            return None
        return number if 0 < number <= _MAX_PR_NUMBER else None
    return None


def _parse_pr_url_number(
    raw: Any,
    *,
    repository: str | None = None,
    host: str | None = None,
) -> int | None:
    if not isinstance(raw, str):
        return None
    text = raw.strip()
    if not text:
        return None
    try:
        parsed = urlsplit(text)
        port = parsed.port
    except ValueError:
        return None
    if (
        parsed.scheme.lower() != "https"
        or parsed.query
        or parsed.fragment
        or parsed.username is not None
        or parsed.password is not None
        or (port is not None and port != 443)
    ):
        return None
    expected_host = (host or "github.com").strip().lower()
    if not expected_host or (parsed.hostname or "").strip().lower() != expected_host:
        return None
    trimmed_path = (parsed.path or "").rstrip("/")
    match = _PULL_URL_PATH_RE.fullmatch(trimmed_path)
    if not match:
        return None
    owner, repo, num_str = match.groups()
    if repository is not None and f"{owner}/{repo}".casefold() != repository.strip().casefold():
        return None
    return _positive_pr_int(num_str)


def task_pull_request_reference(
    task: dict[str, Any],
    *,
    repository: str | None = None,
    host: str | None = None,
) -> tuple[bool, int | None]:
    """Return ``(has_declared_pr, resolved_pr_number)`` across ``pr_number``, ``pr_url``, and legacy ``pr``.

    Only ``(False, None)`` confirms that the task declares no PR. Any declared
    but malformed, cross-host, cross-repo, or conflicting field returns
    ``(True, None)`` so callers keep PR status unknown (fail-closed) and never
    query another host or repository.
    """
    declared_any = False
    numbers: set[int] = set()
    invalid = False

    raw_number = task.get("pr_number")
    if _pr_field_declared(raw_number):
        declared_any = True
        parsed = _positive_pr_int(raw_number)
        if parsed is None:
            invalid = True
        else:
            numbers.add(parsed)

    raw_url = task.get("pr_url")
    if _pr_field_declared(raw_url):
        declared_any = True
        parsed = _parse_pr_url_number(raw_url, repository=repository, host=host)
        if parsed is None:
            invalid = True
        else:
            numbers.add(parsed)

    raw_legacy = task.get("pr")
    if _pr_field_declared(raw_legacy):
        declared_any = True
        if isinstance(raw_legacy, bool):
            invalid = True
        elif isinstance(raw_legacy, int):
            parsed = _positive_pr_int(raw_legacy)
            if parsed is not None:
                numbers.add(parsed)
            else:
                invalid = True
        elif isinstance(raw_legacy, str):
            text = raw_legacy.strip()
            candidate = text[1:] if text.startswith("#") else text
            parsed = _positive_pr_int(candidate)
            if parsed is None:
                parsed = _parse_pr_url_number(text, repository=repository, host=host)
            if parsed is None:
                invalid = True
            else:
                numbers.add(parsed)
        elif isinstance(raw_legacy, dict):
            sub_declared = False
            sub_num = raw_legacy.get("number")
            if _pr_field_declared(sub_num):
                sub_declared = True
                parsed = _positive_pr_int(sub_num)
                if parsed is None:
                    invalid = True
                else:
                    numbers.add(parsed)
            sub_url = raw_legacy.get("url")
            if _pr_field_declared(sub_url):
                sub_declared = True
                parsed = _parse_pr_url_number(sub_url, repository=repository, host=host)
                if parsed is None:
                    invalid = True
                else:
                    numbers.add(parsed)
            if not sub_declared:
                invalid = True
        else:
            invalid = True

    if not declared_any:
        return False, None
    if invalid or len(numbers) != 1:
        return True, None
    return True, next(iter(numbers))


def task_has_delivery_evidence(task: dict[str, Any]) -> bool:
    """Return whether a task record proves that branch work was materialized.

    A positive PR number, PR URL, or legacy ``pr`` field is evidence even when
    the PR lookup later fails. The other fields are records written by review,
    routing, and delivery paths; any non-empty value must keep the
    missing-branch guard fail-closed.
    """

    for pr_field in ("pr_number", "pr"):
        value = task.get(pr_field)
        if isinstance(value, bool):
            if value:
                return True
        elif isinstance(value, (dict, list, tuple, set)):
            if value:
                return True
        else:
            raw_text = _text(value)
            if len(raw_text) > _MAX_PR_NUMBER_DIGITS:
                return True
            try:
                if int(value or 0) > 0:
                    return True
            except (TypeError, ValueError):
                if raw_text:
                    return True

    for field in DELIVERY_EVIDENCE_FIELDS - {"pr_number", "pr"}:
        value = task.get(field)
        if isinstance(value, bool):
            if value:
                return True
        elif isinstance(value, (dict, list, tuple, set)):
            if value:
                return True
        elif _text(value):
            return True
    return False


def _pull_request_head_is_same_repository(pull_request_record: dict[str, Any]) -> bool:
    """Confirm an OPEN PR's head branch lives in the same repository as its base.

    Fail closed when ``isCrossRepository`` is missing or not ``False``, or when
    explicit repository metadata disagrees with ``baseRepository``.
    """
    if pull_request_record.get("isCrossRepository") is not False:
        return False
    if "headRepositoryMatchesBase" in pull_request_record and (
        pull_request_record.get("headRepositoryMatchesBase") is not True
    ):
        return False
    base_repo = _text(pull_request_record.get("baseRepository"))
    if base_repo and (
        "headRepository" in pull_request_record
        or "headRepositoryOwner" in pull_request_record
    ):
        head_repo = pull_request_record.get("headRepository")
        head_owner = pull_request_record.get("headRepositoryOwner")
        head_slug = ""
        if isinstance(head_repo, dict):
            head_slug = _text(head_repo.get("nameWithOwner"))
            if not head_slug:
                owner_login = _text(
                    head_owner.get("login") if isinstance(head_owner, dict) else ""
                )
                repo_name = _text(head_repo.get("name"))
                if owner_login and repo_name:
                    head_slug = f"{owner_login}/{repo_name}"
        if not head_slug or head_slug.casefold() != base_repo.casefold():
            return False
    return True


def task_reality_findings(
    task: dict[str, Any],
    *,
    pull_request: dict[str, Any] | None = _UNSET,
    branch_exists: bool | None,
    head_has_review_gate: bool | None = None,
    merge_group_recovery: bool | str = False,
    board_obligation_reason: Any = _UNSET,
    waiting_for_is_historical: bool = False,
    unpublished_initial_execution: bool = False,
    pr_head_branch_exists: bool | None = None,
    pr_head_branch_usable: Any = _UNSET,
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
    ``board_obligation_reason`` is the shared ai_status board-obligation verdict
    from the same snapshot (explicit ``None`` means clear). Missing or unreadable
    board probes keep warning removal fail-closed. ``waiting_for_is_historical``
    is positive proof from ai_status.waiting_for_is_historical_resolved_pointer;
    worker waits not covered by the obligation verdict still need this proof.
    ``unpublished_initial_execution`` is positive proof that the task's first
    dispatched run still holds its lease on exactly this branch and has never
    pushed it; anything but ``True`` is no proof.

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
    # plain todo record, and for the started one whose first execution is
    # proven to be still working towards its first push.  Once the task has
    # advanced further, or any PR/delivery fact or open obligation exists, a
    # missing branch remains an integrity failure.
    pre_materialization = (
        pull_request_record is None
        and not task_has_delivery_evidence(task)
        and (
            status == "todo"
            or (
                status == "in_progress"
                and unpublished_initial_execution is True
                and pull_request_confirmed_absent
                and not task_has_unresolved_blocker_or_wait(
                    task,
                    board_obligation_reason=board_obligation_reason,
                    waiting_for_is_historical=waiting_for_is_historical,
                )
            )
        )
    )
    if branch and branch_exists is False and not pre_materialization:
        # A branch that no longer resolves cannot be leased, and every dispatch
        # fails `unverifiable_refs` until someone corrects the record.
        if (
            pr_state == "OPEN"
            and pull_request_record is not None
            and pr_head_ref
            and pr_head_ref != branch
            and pr_head_branch_exists is True
            and _pull_request_head_is_same_repository(pull_request_record)
            and (
                pr_head_branch_usable is True
                if pr_head_branch_usable is not _UNSET
                else branch_name_is_usable(pr_head_ref)
            )
        ):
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
            pr_suffix = (
                "its PR status could not be verified"
                if pull_request is _UNSET
                else "no open PR names a replacement"
            )
            findings.append(
                {
                    "kind": "branch_missing",
                    "repairable": False,
                    "field": "branch",
                    "detail": (
                        f"recorded branch `{branch}` does not exist on the remote and "
                        f"{pr_suffix}; an owner must point the task at real work"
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
            task, board_obligation_reason=board_obligation_reason,
            waiting_for_is_historical=waiting_for_is_historical,
        )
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
    ``pull_request``, ``branch_exists`` and optionally ``head_has_review_gate``,
    ``merge_group_recovery``, ``board_obligation_reason``,
    ``waiting_for_is_historical`` and ``unpublished_initial_execution``. Only an explicit clear board verdict permits
    removal of an obsolete warning; independent findings do not need it.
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
        findings = task_reality_findings(
            task,
            pull_request=pull_request,
            branch_exists=branch_exists,
            head_has_review_gate=reality.get("head_has_review_gate"),
            merge_group_recovery=reality.get("merge_group_recovery") or False,
            board_obligation_reason=reality.get("board_obligation_reason", _UNSET),
            waiting_for_is_historical=reality.get("waiting_for_is_historical", False),
            unpublished_initial_execution=reality.get("unpublished_initial_execution", False),
            pr_head_branch_exists=reality.get("pr_head_branch_exists"),
            pr_head_branch_usable=reality.get("pr_head_branch_usable", _UNSET),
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
