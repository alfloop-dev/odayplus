from __future__ import annotations

"""Dispatch-focused logic extracted from legacy supervisor."""
# ruff: noqa: F821

import contextlib
import hashlib
import itertools
import json
import os
import re
import secrets
import select
import time
from collections.abc import Iterable, Iterator
from datetime import UTC, datetime
from functools import cached_property
from pathlib import Path
from typing import Any, NamedTuple
from urllib.parse import quote, urlsplit

import ai_status as runtime_ai_status
import runtime_state
import worker_workspace
from common import (
    normalize_agent_id,
    process_started,
    required_execution_context_files,
)
from common import (
    parse_iso_timestamp as parse_runtime_timestamp,
)
from dispatch_policy import (
    DEFAULT_HELPER_CLAIMABLE_STATUSES,
    REASON_HELPER_CLAIM,
    REASON_OWNED_FINALIZE,
    REASON_OWNED_READY,
    ROLE_HELPER,
    ROLE_OWNER,
    dispatch_priority_reason,
    dispatch_reason_role,
    review_source_block_reason,
    role_provider_block_reason,
    task_priority_rank,
    worker_logical_dispatch_agent_id,
)
from status_transition import commit_canonical_task_transition, sync_status_snapshot_dict
from worktree_cleanliness import call_before


def _supervisor_module():
    import supervisor
    return supervisor


def _sync_supervisor_scope() -> None:
    sv = _supervisor_module()
    excluded = {"__name__", "__doc__", "__package__", "__loader__", "__spec__", "__file__", "__cached__", "__builtins__", "Any", "_supervisor_module", "_sync_supervisor_scope", "_entrypoint", "_sync_scope_guard", "_commit_advisory_status_transition"}
    module_exports = {

        'task_index_from_status', 
        'current_dispatch_event_key', 
        'dispatch_priority_for_task', 
        'is_task_review_dispatch_eligible',
        'agent_dispatch_loads', 
        'configured_worker_slot_total', 
        'default_max_dispatches_per_tick', 
        'is_sidecar_review_of_current_parent', 
        'worker_logical_dispatch_agent_id', 
        'higher_priority_ready_task_exists', 
        'worker_matches_current_assignment', 
        'stale_dispatch_skip_message', 
        'ready_dispatch_signature', 
        'worktree_block_still_matches_dispatch', 
        'reconcile_task_reality', 
        '_this_repository_slug', 
        'task_reality_reconcile_is_due', 
        'escalated_lease_block', 
        'build_dispatch_event', 
        'dispatch_discussion_planning', 
        'recover_conflicted_review_prs',
        'recover_failed_ci_review_prs',
        'dispatch_ready_tasks'
    }
    # Skip only dunders. The four copies of this function used to disagree --
    # two skipped every `_`-prefixed name, two skipped only `__` -- so whether a
    # single-underscore helper resolved depended on which file asked. That is how
    # `_reset_queue_record_for_redispatch` came to be called in `process_queue`
    # while never being present in this module's globals: supervisor defines it,
    # and this module's rule filtered it out. Module-local names that must NOT be
    # replaced are listed in `excluded` by name rather than inferred from a prefix.
    g = globals()
    for key, value in sv.__dict__.items():
        if key in excluded or key in module_exports or key.startswith("__"):
            continue
        g[key] = value


def _entrypoint(func):
    def _sync_scope_guard(*args, **kwargs):
        _sync_supervisor_scope()
        return func(*args, **kwargs)
    return _sync_scope_guard


MERGE_ROUTE_FIELD = "merge_route"
# How long a recorded enqueue is trusted before it is tried again, and how many
# enqueues may be recorded for one reviewed head before the task is reported as
# stalled rather than retried further.
MERGE_ROUTE_RETRY_AFTER_SECONDS = 1800.0
MERGE_ROUTE_MAX_ATTEMPTS = 4
#: Reconciling costs one `gh pr view` per task with a PR, so it runs on its own
#: cadence rather than every tick. Drift is measured in hours, not seconds.
TASK_REALITY_RECONCILE_INTERVAL_SECONDS = 900.0
#: What one reconcile may spend on reading, for all cards together: repositories,
#: PRs, two lists of the branches, GitHub's record of updates and the checkouts of
#: first executions. None may use up the part of the next. All of it runs before
#: this tick's queue and heartbeat.
TASK_REALITY_RECHECK_BUDGET_SECONDS = 30.0

#: Set on the copy of a card whose event key is rebuilt from a branch list already
#: read this poll. Not a string, so no stored card can carry it: every other
#: caller keeps asking origin for the current head.
_OBSERVED_BRANCH_HEAD: Any = object()

#: Records the exact submitted head a conflicted-review recovery already acted
#: on. Written by the same canonical commit that moves the status, so repeated
#: polls and supervisor restarts recover one head exactly once.
REVIEW_CONFLICT_RECOVERY_HEAD_FIELD = "review_conflict_recovery_head"

#: Records the exact submitted head a review CI failure recovery already acted
#: on. Written by the same canonical commit that moves the status, so repeated
#: polls and supervisor restarts recover one head exactly once.
REVIEW_CI_FAILURE_RECOVERY_HEAD_FIELD = "review_ci_failure_recovery_head"

#: GitHub stating outright that a head cannot be merged because it conflicts
#: with its base. Deliberately not BLOCKED, BEHIND or UNKNOWN: those describe a
#: PR that later events resolve without an owner touching the branch.
PR_CONFLICT_MERGE_STATES = frozenset({"DIRTY", "CONFLICTING"})

#: The single PR read the conflicted-review recovery is allowed to act on.
_REVIEW_CONFLICT_PR_JSON_FIELDS = "state,mergeStateStatus,headRefOid"

_MARKER_UNSET = object()


def _pr_changed_paths(pr_number: int) -> list[str] | None:
    """Return the repository paths a PR touches, or None if GitHub cannot say."""
    import json as _json

    from github_bus import GitHubBusError, GitHubBusOffline, run_gh

    try:
        proc = run_gh(["pr", "view", str(pr_number), "--json", "files"])
    except (GitHubBusError, GitHubBusOffline):
        return None
    try:
        payload = _json.loads(proc.stdout or "{}")
    except ValueError:
        return None
    files = payload.get("files")
    if not isinstance(files, list):
        return None
    paths = [str(item.get("path") or "") for item in files if isinstance(item, dict)]
    # An empty list is an answer, not a failure: GitHub is saying this PR
    # changes no file. Collapsing it into None made a zero-diff PR - one whose
    # content already reached the base by another route - indistinguishable
    # from an unreadable diff, so it was classified "unknown" and parked
    # forever instead of being routed.
    return [path for path in paths if path]


def _review_pr_facts(slug: str, pr_number: int) -> tuple[str, str, str] | None:
    """`(state, mergeStateStatus, headRefOid)` for a PR, or None when unreadable.

    Bound to the repository the task declares rather than this checkout's
    `origin`: `gh pr view 6` run from the wrong checkout answers about an
    unrelated PR number, and a confident wrong answer is worse here than none.

    The three facts come from one read so they describe one moment. Asked twice
    around a CI verdict they are also the caller's race check: a head that
    moved, a PR that closed, or a conflict that was resolved all show up as a
    changed tuple.
    """
    import json as _json

    from github_bus import GitHubBusError, GitHubBusOffline, run_gh

    if not slug or "/" not in slug or pr_number <= 0:
        return None
    try:
        proc = run_gh(
            [
                "pr",
                "view",
                str(pr_number),
                "--repo",
                slug,
                "--json",
                _REVIEW_CONFLICT_PR_JSON_FIELDS,
            ]
        )
    except (GitHubBusError, GitHubBusOffline):
        return None
    try:
        payload = _json.loads(proc.stdout or "{}")
    except ValueError:
        return None
    if not isinstance(payload, dict):
        return None
    state = str(payload.get("state") or "").strip().upper()
    merge_state = str(payload.get("mergeStateStatus") or "").strip().upper()
    head = str(payload.get("headRefOid") or "").strip().lower()
    if not state or not merge_state or not head:
        # A partial answer is an unreadable one. Treating a missing
        # `mergeStateStatus` as "not conflicting" would be a guess either way.
        return None
    return state, merge_state, head


_REVIEW_CI_FAILURE_PR_JSON_FIELDS = "state,headRefOid,statusCheckRollup"


def _review_pr_failed_ci_facts(
    slug: str, pr_number: int
) -> tuple[str, str, list[dict[str, Any]]] | None:
    """`(state, headRefOid, failed_checks)` for an open review PR with conclusive CI failure.

    Bound to the repository the task declares. Requires:
    - PR state is OPEN and headRefOid is present,
    - statusCheckRollup is a non-empty list of checks,
    - all non-task-review-gate checks have completed without any pending/queued/in-progress/unverifiable runs,
    - at least one check is in a recognized terminal failure condition (FAILURE, CANCELLED, TIMED_OUT, ACTION_REQUIRED, ERROR).

    Returns None if:
    - the PR cannot be queried from GitHub,
    - any check is malformed (e.g. not a dict or unparseable),
    - any check is pending, in-progress, queued, or waiting,
    - any check has an unrecognized conclusion or state,
    - no checks exist or no check failed.
    """
    import json as _json

    from github_bus import GitHubBusError, GitHubBusOffline, run_gh

    if not slug or "/" not in slug or pr_number <= 0:
        return None
    try:
        proc = run_gh(
            [
                "pr",
                "view",
                str(pr_number),
                "--repo",
                slug,
                "--json",
                _REVIEW_CI_FAILURE_PR_JSON_FIELDS,
            ]
        )
    except (GitHubBusError, GitHubBusOffline):
        return None
    try:
        payload = _json.loads(proc.stdout or "{}")
    except ValueError:
        return None
    if not isinstance(payload, dict):
        return None
    state = str(payload.get("state") or "").strip().upper()
    head = str(payload.get("headRefOid") or "").strip().lower()
    raw_rollup = payload.get("statusCheckRollup")
    if not state or not head or not isinstance(raw_rollup, list) or not raw_rollup:
        return None

    try:
        raw_checks, _superseded_checks = runtime_ai_status.latest_status_check_runs(raw_rollup)
    except Exception:
        return None

    has_pending = False
    has_unverifiable = False
    valid_checks_count = 0
    failed_checks: list[dict[str, Any]] = []

    terminal_failure_conclusions = {"FAILURE", "CANCELLED", "TIMED_OUT", "ACTION_REQUIRED"}
    terminal_success_conclusions = {"SUCCESS", "NEUTRAL", "SKIPPED"}
    pending_states = {"PENDING", "EXPECTED", "QUEUED", "IN_PROGRESS", "WAITING"}
    pending_statuses = {"PENDING", "EXPECTED", "QUEUED", "IN_PROGRESS", "WAITING", "REQUESTED"}

    for index, check in enumerate(raw_checks):
        if not isinstance(check, dict):
            has_unverifiable = True
            break

        check_name = str(check.get("name") or "").strip()
        check_context = str(check.get("context") or "").strip()

        # Exclude pre-approval reviewer gate
        if check_context == "task-review-gate" or check_name == "task-review-gate":
            continue

        valid_checks_count += 1

        check_type = str(check.get("__typename") or "").strip()
        conclusion = str(check.get("conclusion") or "").upper()
        state_val = str(check.get("state") or "").upper()
        status_val = str(check.get("status") or "").upper()
        workflow_name = str(check.get("workflowName") or "").strip()
        details_url = str(
            check.get("detailsUrl") or check.get("targetUrl") or check.get("url") or ""
        ).strip()
        display_name = check_name or check_context or f"check-{index}"

        if check_type == "CheckRun":
            if status_val != "COMPLETED" or not conclusion:
                has_pending = True
            elif conclusion in terminal_success_conclusions:
                pass
            elif conclusion in terminal_failure_conclusions:
                failed_checks.append(
                    {
                        "name": display_name,
                        "workflow": workflow_name,
                        "conclusion": conclusion,
                        "url": details_url,
                    }
                )
            else:
                has_unverifiable = True
        elif check_type == "StatusContext":
            if state_val in pending_states or not state_val:
                has_pending = True
            elif state_val == "SUCCESS":
                pass
            elif state_val in {"FAILURE", "ERROR"}:
                failed_checks.append(
                    {
                        "name": display_name,
                        "workflow": workflow_name,
                        "conclusion": state_val,
                        "url": details_url,
                    }
                )
            else:
                has_unverifiable = True
        else:
            if conclusion:
                if conclusion in terminal_failure_conclusions:
                    failed_checks.append(
                        {
                            "name": display_name,
                            "workflow": workflow_name,
                            "conclusion": conclusion,
                            "url": details_url,
                        }
                    )
                elif conclusion in {"PENDING", "IN_PROGRESS"}:
                    has_pending = True
                elif conclusion in terminal_success_conclusions:
                    pass
                else:
                    has_unverifiable = True
            elif state_val:
                if state_val in {"FAILURE", "ERROR"}:
                    failed_checks.append(
                        {
                            "name": display_name,
                            "workflow": workflow_name,
                            "conclusion": state_val,
                            "url": details_url,
                        }
                    )
                elif state_val in pending_states:
                    has_pending = True
                elif state_val == "SUCCESS":
                    pass
                else:
                    has_unverifiable = True
            elif status_val:
                if status_val in pending_statuses:
                    has_pending = True
                elif status_val in {"FAILURE", "ERROR"}:
                    failed_checks.append(
                        {
                            "name": display_name,
                            "workflow": workflow_name,
                            "conclusion": status_val,
                            "url": details_url,
                        }
                    )
                elif status_val in {"COMPLETED", "SUCCESS"}:
                    pass
                else:
                    has_unverifiable = True
            else:
                has_unverifiable = True

    if (
        valid_checks_count == 0
        or has_pending
        or has_unverifiable
        or not failed_checks
        or state != "OPEN"
    ):
        return None

    return state, head, failed_checks


class _OriginElsewhere(Exception):
    """`origin` does not lead to the repository that is asked about, or nobody can say where it leads."""


def _remote_branch_names(timeout_seconds: float, source: tuple[str | None, str]) -> set[str] | None:
    """Every branch that exists on ``source`` (host, owner/name), or None when it does not answer in time.

    `origin` has to lead there, and this checkout has to be able to say so: when it
    cannot, for whatever reason, that is ``_OriginElsewhere`` and no failure of the
    network. What is asked is then the very URL that was looked at, whatever
    `origin` or a rewriting rule says by the time Git connects: an answer from
    elsewhere could not be told from one from here. The configuration can name another place for any URL, as a remote of that
    name or by rewriting it, but not for one behind a prefix made up for this list.
    Git takes the prefix off, which is the one rewriting it does, and has to confirm
    that this leaves the URL.
    """
    import subprocess

    from common import ROOT as _root
    from github_bus import parse_remote_head_names, run_git_network_process

    deadline = time.monotonic() + timeout_seconds
    prefix = f"{secrets.token_hex(16)}:"
    list_of = ("-c", f"url..insteadOf={prefix}", "ls-remote")

    def verified_url() -> str:
        with worker_workspace._bounded_git_metadata(deadline=deadline, env=worker_workspace.NO_NETWORK_GIT_ENV):
            url = _origin_url() or ""
        if _github_origin_identity(url) != source:
            raise _OriginElsewhere
        failed, leads_to = worker_workspace._git_output(
            _root, *list_of, "--get-url", prefix + url,
            env=worker_workspace.NO_NETWORK_GIT_ENV, timeout=worker_workspace._remaining_timeout(deadline),
        )
        if failed or leads_to != url:
            raise _OriginElsewhere
        return url

    def listed() -> set[str] | None:
        proc = run_git_network_process(
            ["-C", str(_root), *list_of, "--heads", prefix + url],
            timeout_seconds=max(0.0, deadline - time.monotonic()),
        )
        return set(parse_remote_head_names(proc.stdout or "")) if proc.returncode == 0 else None

    try:
        url = call_before(deadline, verified_url, name="branch list source")
    except (OSError, subprocess.SubprocessError) as error:
        raise _OriginElsewhere from error
    try:
        return call_before(deadline, listed, name="branch list")
    except (OSError, subprocess.SubprocessError):
        return None


def _pull_request_record(
    pr_number: int,
    repository: str,
    *,
    deadline: float | None = None,
    config: dict[str, Any] | None = None,
    host: str | None = None,
) -> dict[str, Any] | None:
    """The PR's state, or None when there is no readable PR.

    `gh pr view` has no `merged` field (asking for it fails the whole call),
    so the record is read with `mergedAt` and `merged` is derived: true only
    when GitHub says MERGED and names when. A MERGED state without a merge
    time is not proof of a merge.

    The read is bound to the verified `host` and `repository` slug: without
    them, `gh` answers for whatever host or repository its default config or
    cwd points at, and a same-numbered PR there is not this task's PR. An
    answer for any other number is not an answer either.
    """
    import json as _json

    from github_bus import GitHubBusError, GitHubBusOffline, run_gh

    target_host = _github_api_host() if host is None else str(host).strip().lower()
    if not target_host or not _GITHUB_HOST_RE.match(target_host) or not _is_repository_slug(repository):
        return None
    try:
        proc = run_gh(
            [
                "pr",
                "view",
                str(pr_number),
                "--repo",
                str(repository).strip(),
                "--json",
                "number,state,mergedAt,headRefName,isCrossRepository,headRepository,headRepositoryOwner",
            ],
            host=target_host,
            **({} if deadline is None else {"deadline": deadline, "config": config}),
        )
        payload = call_before(
            deadline, lambda: _json.loads(proc.stdout or "{}"), name=("pull request", repository, pr_number)
        )
    except (GitHubBusError, GitHubBusOffline, TimeoutError, ValueError):
        return None
    if not isinstance(payload, dict):
        return None
    number = payload.get("number")
    if isinstance(number, bool) or not isinstance(number, int) or number != pr_number:
        return None
    state = str(payload.get("state") or "").strip().upper()
    payload["merged"] = state == "MERGED" and bool(str(payload.get("mergedAt") or "").strip())
    base_repo = str(repository).strip()
    head_repo = payload.get("headRepository")
    head_owner = payload.get("headRepositoryOwner")
    head_slug = ""
    if isinstance(head_repo, dict):
        head_slug = str(head_repo.get("nameWithOwner") or "").strip()
        if not head_slug:
            owner_login = str((head_owner or {}).get("login") or "").strip() if isinstance(head_owner, dict) else ""
            repo_name = str(head_repo.get("name") or "").strip()
            if owner_login and repo_name:
                head_slug = f"{owner_login}/{repo_name}"
    payload["baseRepository"] = base_repo
    payload["headRepositoryMatchesBase"] = (
        payload.get("isCrossRepository") is False
        and bool(head_slug)
        and head_slug.casefold() == base_repo.casefold()
    )
    return payload


def task_reality_reconcile_is_due(
    state: dict[str, Any],
    *,
    interval_seconds: float = TASK_REALITY_RECONCILE_INTERVAL_SECONDS,
) -> bool:
    """Whether enough time has passed to re-probe reality."""
    from datetime import UTC as _utc
    from datetime import datetime as _dt

    from common import parse_iso_timestamp as _parse

    last = _parse(str(state.get("task_reality_reconciled_at") or "") or None)
    if last is None:
        return True
    return (_dt.now(_utc) - last).total_seconds() >= interval_seconds


def _origin_url() -> str | None:
    """The URL this checkout's `origin` is listed from, as Git rewrites it, or None when unreadable."""
    import subprocess

    from common import ROOT as _root

    timeout = 15.0
    active_deadline = worker_workspace._active_git_metadata_deadline()
    if active_deadline is not None:
        remaining = active_deadline - time.monotonic()
        if remaining <= 0:
            return None
        timeout = min(timeout, remaining)
    try:
        proc = subprocess.run(
            ["git", "remote", "get-url", "origin"],
            cwd=_root,
            capture_output=True,
            text=True,
            check=False,
            env={**os.environ, **worker_workspace.NO_NETWORK_GIT_ENV},
            timeout=timeout,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if proc.returncode != 0:
        return None
    return (proc.stdout or "").strip()


def _this_repository_slug() -> str | None:
    """`owner/name` for this checkout's `origin`, or None when unreadable."""
    import re

    match = re.search(r"[:/]([^/:]+/[^/]+?)(?:\.git)?/?$", _origin_url() or "")
    return match.group(1) if match else None


def _branch_activity(
    config: dict[str, Any],
    repository: str,
    deadline: float,
    branch: str = "",
    *,
    host: str | None = None,
) -> list[dict[str, Any]] | None:
    """The newest branch updates GitHub recorded on ``host``, or None when unreadable in time.

    With ``branch``, that branch's newest update alone. The record outlives a
    branch, so it also knows one pushed and deleted between two polls.
    """
    from github_bus import GitHubBusError, run_gh

    target_host = _github_api_host() if host is None else str(host).strip().lower()
    if not target_host or not _GITHUB_HOST_RE.match(target_host) or not _is_repository_slug(repository):
        return None
    ref = f"refs/heads/{branch}"
    query = f"ref={quote(ref, safe='')}&per_page=1" if branch else "per_page=100"
    try:
        proc = run_gh(
            ["api", f"repos/{repository}/activity?{query}", "--hostname", target_host],
            deadline=deadline,
            config=config,
            host=target_host,
        )
        updates = call_before(
            deadline, lambda: json.loads(proc.stdout or ""), name=("branch updates", repository, branch)
        )
    except (GitHubBusError, OSError, ValueError):
        return None
    if not isinstance(updates, list) or any(
        not isinstance(update, dict)
        or not isinstance(update.get("ref"), str)
        or not update["ref"].strip()
        or (branch and update["ref"] != ref)
        for update in updates
    ):
        return None
    return updates


_ZERO_GIT_OID = "0" * 40
_LIVE_BRANCH_ACTIVITY_TYPES = frozenset(
    {"branch_creation", "push", "force_push", "pr_merge", "merge_queue_merge"}
)
_STANDARD_GIT_SCHEME_PORTS = {
    "https": 443,
    "ssh": 22,
    "git+ssh": 22,
    "ssh+git": 22,
    "git": 9418,
}
_GITHUB_HOST_RE = re.compile(r"^[a-z0-9](?:[a-z0-9.-]*[a-z0-9])?$")


def _is_full_nonzero_git_oid(value: Any) -> bool:
    if not isinstance(value, str):
        return False
    text = value.strip()
    return (
        len(text) == 40
        and text != _ZERO_GIT_OID
        and all(ch in "0123456789abcdef" for ch in text)
    )


def _activity_outcome(update: dict[str, Any]) -> bool | None:
    """Whether the update left its branch on origin; None when GitHub did not say so in full."""
    kind, after = str(update.get("activity_type")), update.get("after")
    if kind in _LIVE_BRANCH_ACTIVITY_TYPES and _is_full_nonzero_git_oid(after):
        return True
    return False if kind == "branch_deletion" and after == _ZERO_GIT_OID else None


def _on_origin(
    listed: bool,
    asked: tuple[datetime, datetime],
    before: list[dict[str, Any]] | None,
    *after: list[dict[str, Any]] | None,
) -> bool | None:
    """Whether a branch is on origin, given one list and GitHub's updates of it; None when nobody can say.

    ``listed`` is what the list said that was asked for and answered at the two
    times of ``asked``. ``before`` was answered before that, ``after`` later.
    What was known before the list is in it already, and so is what happened in an
    earlier second. Only what happened in a later second than its answer came after
    it. Of two updates, an answer that has both says which was last, and else an
    earlier second does. GitHub may still lack an update that the list shows, so
    when the order stays open and they disagree, so does the answer. An update
    that is not described in full proves nothing: it leaves a branch that is not
    listed missing, and one that is listed open.
    """

    def happened(update: dict[str, Any]) -> datetime | None:
        at = runtime_state._proven_time(update.get("timestamp"))
        return at and at.replace(microsecond=0)

    known = [*filter(None, map(happened, before or ()))]
    first, last = (max([at.replace(microsecond=0), *known]) for at in asked)
    answers: list[list[dict[str, Any]]] = []
    for answer in filter(None, after):
        # GitHub lists the newest first, which decides between two in one second.
        newest_first = sorted(answer, key=lambda update: happened(update) or datetime.max.replace(tzinfo=UTC), reverse=True)
        answers.append(list(itertools.takewhile(
            lambda update: update not in (before or ()) and (happened(update) or first) >= first, newest_first
        )))

    def came_later(update: dict[str, Any], other: dict[str, Any]) -> bool:
        for answer in answers:
            if update in answer and other in answer:
                return answer.index(update) < answer.index(other)
        at, other_at = happened(update), happened(other)
        return at is not None and other_at is not None and at > other_at

    updates = [
        update for update in itertools.chain(*answers) if listed or _activity_outcome(update) is not None
    ]
    outcomes = {
        _activity_outcome(update) for update in updates if not any(came_later(other, update) for other in updates)
    }
    if not any((happened(update) or last) > last for update in updates):
        outcomes.add(listed)
    outcome = outcomes.pop() if len(outcomes) == 1 else None
    # A push after the list may have brought the branch: the next list will say.
    return None if outcome and not listed else outcome


def _github_api_host() -> str | None:
    host = str(os.environ.get("GH_HOST") or "github.com").strip().lower()
    if not host or not _GITHUB_HOST_RE.match(host):
        return None
    return host


def _github_origin_identity(url: str) -> tuple[str, str] | None:
    """Return ``(host, owner/repo)`` only for unambiguous remote GitHub-style URLs."""
    text = str(url or "").strip()
    if not text:
        return None
    try:
        place, resolved = worker_workspace.worktree_cleanliness.git_remote_place(text)
    except ValueError:
        return None
    if place is not None:
        return None
    if "://" in resolved:
        try:
            parsed = urlsplit(resolved)
            port = parsed.port
        except ValueError:
            return None
        scheme = (parsed.scheme or "").lower()
        if scheme not in _STANDARD_GIT_SCHEME_PORTS or parsed.query or parsed.fragment:
            return None
        host = (parsed.hostname or "").strip().lower()
        if not host or not _GITHUB_HOST_RE.match(host):
            return None
        if port is not None and port != _STANDARD_GIT_SCHEME_PORTS[scheme]:
            return None
        path = parsed.path or ""
        if not path.startswith("/"):
            return None
        trimmed = path.strip("/")
    else:
        host_part, sep, path_part = resolved.partition(":")
        if not sep or not path_part or path_part.startswith("/"):
            return None
        if any(ch.isspace() for ch in host_part) or "/" in host_part:
            return None
        if "?" in path_part or "#" in path_part:
            return None
        if "@" in host_part:
            _user, _at, host = host_part.rpartition("@")
        else:
            host = host_part
        host = host.strip().lower()
        if not host or not _GITHUB_HOST_RE.match(host):
            return None
        trimmed = path_part.rstrip("/")
    if trimmed.endswith(".git"):
        trimmed = trimmed[:-4]
    parts = trimmed.split("/")
    if len(parts) != 2 or any(not part or part in {".", ".."} for part in parts):
        return None
    slug = f"{parts[0]}/{parts[1]}"
    if not _is_repository_slug(slug):
        return None
    return host, slug.casefold()


def _origin_remote_urls(
    repo_root: Path,
    *,
    protected_paths: tuple[str, ...] = (),
    deadline: float | None = None,
) -> tuple[tuple[str, ...], tuple[str, ...]] | None:
    """Return all configured ``(fetch_urls, push_urls)`` for ``origin``, or None."""
    if deadline is not None and time.monotonic() >= deadline:
        return None
    no_net_env = worker_workspace.NO_NETWORK_GIT_ENV
    with worker_workspace._bounded_git_metadata(deadline=deadline, env=no_net_env):
        if worker_workspace.worktree_cleanliness.git_metadata_source_refusal(
            repo_root, protected_paths=protected_paths
        ):
            return None
        if worker_workspace.worktree_cleanliness.git_origin_source_refusal(
            repo_root, protected_paths=protected_paths
        ):
            return None
    fetch_rc, fetch_out = worker_workspace._git_output(
        repo_root,
        "remote",
        "get-url",
        "--all",
        "origin",
        env=no_net_env,
        timeout=worker_workspace._remaining_timeout(deadline),
    )
    push_rc, push_out = worker_workspace._git_output(
        repo_root,
        "remote",
        "get-url",
        "--push",
        "--all",
        "origin",
        env=no_net_env,
        timeout=worker_workspace._remaining_timeout(deadline),
    )
    if fetch_rc != 0 or push_rc != 0:
        return None
    fetch_urls = tuple(line.strip() for line in fetch_out.splitlines() if line.strip())
    push_urls = tuple(line.strip() for line in push_out.splitlines() if line.strip())
    if not fetch_urls or not push_urls:
        return None
    return fetch_urls, push_urls


def _verified_github_history_repository(
    repo_root: Path,
    binding: Any,
    expected_slug: str,
    *,
    checkout_path: Path | None = None,
    protected_paths: tuple[str, ...] = (),
    deadline: float | None = None,
    verified_places: dict[tuple[Path, tuple[str, ...]], tuple[Any, ...] | None] | None = None,
    host: str | None = None,
) -> bool:
    """Confirm local roots, leased checkout origin URLs, and registry binding match one GitHub repo.

    ``verified_places`` keeps the files that each answer rests on
    (``worker_workspace._configuration_sources``), or None for a place that leads
    elsewhere. Those of ``checkout_path`` are its caller's to compare.
    """
    from multi_repo_registry import normalized_repository_slug

    github_host = _github_api_host() if host is None else str(host).strip().lower()
    wanted_slug = normalized_repository_slug(expected_slug)
    if (
        not github_host
        or not _GITHUB_HOST_RE.match(github_host)
        or not wanted_slug
        or not _is_repository_slug(expected_slug)
        or binding is None
        or not getattr(binding, "resolved", False)
        or getattr(binding, "root", None) is None
        or normalized_repository_slug(getattr(binding, "slug", None)) != wanted_slug
    ):
        return False
    expected_identity = (github_host, wanted_slug)
    try:
        places = dict.fromkeys(
            Path(place).resolve() for place in (repo_root, binding.root, checkout_path) if place is not None
        )
        leased = None if checkout_path is None else Path(checkout_path).resolve()
    except (OSError, RuntimeError, ValueError):
        return False
    verified = {} if verified_places is None else verified_places
    for place in places:
        if (place, protected_paths) not in verified:
            sources = () if place == leased else worker_workspace._configuration_sources(
                place, protected_paths=protected_paths, deadline=deadline, env=worker_workspace.NO_NETWORK_GIT_ENV
            )
            urls = None if sources is None else _origin_remote_urls(
                place, protected_paths=protected_paths, deadline=deadline
            )
            leads_here = urls is not None and all(
                _github_origin_identity(url) == expected_identity for url in (*urls[0], *urls[1])
            )
            verified[place, protected_paths] = sources if leads_here else None
        if verified[place, protected_paths] is None:
            return False
    return True


def _has_exact_origin_tracking_ref(
    checkout: Path,
    branch: str,
    *,
    env: dict[str, str] | None = None,
    deadline: float | None = None,
) -> bool | None:
    """Return True only for exact ``refs/remotes/origin/<branch>``, None when unreadable."""
    target_ref = f"refs/remotes/origin/{branch}"
    tracked_rc, tracked = worker_workspace._git_output(
        checkout,
        "for-each-ref",
        "--format=%(refname)",
        target_ref,
        env=env,
        timeout=worker_workspace._remaining_timeout(deadline),
    )
    if tracked_rc != 0:
        return None
    return target_ref in tracked.splitlines()


def _local_origin_publication_trace(
    checkout: Path,
    branch: str,
    *,
    env: dict[str, str] | None = None,
    deadline: float | None = None,
) -> bool | None:
    """Return True when the checkout has an exact origin tracking ref or origin upstream."""
    exact_tracked = _has_exact_origin_tracking_ref(checkout, branch, env=env, deadline=deadline)
    if exact_tracked is None:
        return None
    remote_rc, upstream_remote = worker_workspace._git_output(
        checkout,
        "config",
        "--default",
        "",
        "--get",
        f"branch.{branch}.remote",
        env=env,
        timeout=worker_workspace._remaining_timeout(deadline),
    )
    upstream_rc, upstream_merge = worker_workspace._git_output(
        checkout,
        "config",
        "--default",
        "",
        "--get",
        f"branch.{branch}.merge",
        env=env,
        timeout=worker_workspace._remaining_timeout(deadline),
    )
    if remote_rc != 0 or upstream_rc != 0:
        return None
    return bool(
        exact_tracked
        or (upstream_remote == "origin" and upstream_merge in {f"refs/heads/{branch}", branch})
    )


def _activity_coverage_time(updates: list[dict[str, Any]]) -> datetime | None:
    if not updates:
        return None
    times = [runtime_state._proven_time(update.get("timestamp")) for update in updates]
    return min(times) if None not in times else None


def _history_covers_since(
    updates: list[dict[str, Any]],
    since: datetime,
    *,
    page_limit: int = 100,
) -> bool:
    reaches = _activity_coverage_time(updates)
    if reaches is None:
        return False
    return reaches < since if len(updates) >= page_limit else reaches <= since


def _never_published(
    branch: str, since: datetime, earlier: list[dict[str, Any]] | None, recent: list[dict[str, Any]] | None
) -> bool:
    """Whether GitHub's record proves that ``branch`` was never published.

    An empty answer alone does not say the record is complete. It counts only
    when the repository's ``recent`` updates, read without a gap and last of all,
    reach back past ``since``, when the branch's first execution was queued, and
    the branch's own record, read ``earlier``, was answered too. It then holds
    until ``recent`` was read. Any update of the branch, also one that is not
    described in full, leaves it without that proof.
    """
    return (
        earlier == []
        and recent is not None
        and all(update["ref"] != f"refs/heads/{branch}" for update in recent)
        and _history_covers_since(recent, since)
    )


def _parse_event_id_timestamp(event_id: str) -> datetime | None:
    stamp = runtime_state._event_id_timestamp(event_id)
    return runtime_state._proven_time(stamp) if stamp else None


def _run_process(worker: dict[str, Any]) -> tuple[int, int] | None:
    """The live process under the run's pid and when it started, if it is the run's own runner.

    The runner was started with its run's id as an argument
    (``common.spawn_logged_process``), behind Bubblewrap for a protected task. A
    later runner of the same run, and any process given the same number, started
    at another time.
    """
    pid, run_id = worker.get("pid"), str(worker.get("run_id") or "")
    if not run_id or not pid_is_alive(pid):
        return None
    try:
        started = process_started(int(pid))
        arguments = Path(f"/proc/{int(pid)}/cmdline").read_bytes().split(b"\0")
    except (OSError, TypeError, ValueError):
        return None
    named = any(
        os.fsdecode(script).endswith("/worker_runner.py") and (flag, os.fsdecode(value)) == (b"--run-id", run_id)
        for script, flag, value in zip(arguments, arguments[1:], arguments[2:], strict=False)
    )
    return (int(pid), started) if named and started is not None else None


class _InitialRun(NamedTuple):
    """What the records say of a card's first run while it holds its lease on the card's branch."""

    task_id: str
    run_id: str
    event_id: str
    queued_at: datetime
    allocation_id: str
    branch: str
    path: str
    launch_head: str
    repository_id: str
    registration: str
    process: tuple[int, int]
    #: When its run and its queue record were leased, and until when.
    leased: tuple[Any, ...]
    #: When the first of the two leases ends. Whoever relies on the run looks at the clock then.
    ends_at: datetime


@contextlib.contextmanager
def _watched_process(pid: int) -> Iterator[int | None]:
    """A handle on the process that has ``pid`` now, whoever gets that number later; None when there is none."""
    try:
        handle = os.pidfd_open(pid)
    except OSError:
        yield None
        return
    try:
        yield handle
    finally:
        os.close(handle)


def _has_ended(process: int | None) -> bool:
    """Whether the process of a ``_watched_process`` handle is over. The kernel says so at once: no file is read."""
    if process is None:
        return True
    poll = select.poll()
    poll.register(process, select.POLLIN)
    return bool(poll.poll(0))


def _initial_run_ended(run: _InitialRun, process: int | None = None) -> bool:
    """Whether ``run`` has lost its lease expiry or its runner process has exited."""
    if run.ends_at <= datetime.now(UTC):
        return True
    if process is not None:
        return _has_ended(process)
    pid, started = run.process
    if not pid_is_alive(pid):
        return True
    with _watched_process(pid) as handle:
        if _has_ended(handle):
            return True
    return process_started(pid) != started


def _initial_run_state_matches(
    config: dict[str, Any],
    state: dict[str, Any],
    task: dict[str, Any],
    run: _InitialRun,
) -> bool:
    """Whether in-memory board, lease, run, and queue records still match ``run``."""
    import task_reality

    if (
        _initial_run_ended(run)
        or str(task.get("status") or "").lower() != "in_progress"
        or task_reality.task_has_delivery_evidence(task)
        or task.get("last_reopened_at")
        or task.get("review_reopen_count")
    ):
        return False
    lease = ((state.get("worker_worktrees") or {}).get("leases") or {}).get(run.task_id)
    if not isinstance(lease, dict) or lease.get(runtime_state.REMOTE_BRANCH_OBSERVED_FIELD):
        return False
    registration = lease.get(runtime_state.LEASE_REGISTRATION_IDENTITY_FIELD)
    if (
        {lease.get("task_id"), lease.get("workspace_task_id")} != {run.task_id}
        or lease.get("branch") != run.branch
        or str(lease.get("path") or "") != run.path
        or str(lease.get("repository_id") or "") != run.repository_id
        or lease.get("base_sha") != run.launch_head
        or lease.get(worker_workspace.WORKSPACE_LAUNCH_HEAD_FIELD) != run.launch_head
        or lease.get(runtime_state.LEASE_ALLOCATION_ID_FIELD) != run.allocation_id
        or lease.get("last_queue_event_id") != run.event_id
        or not isinstance(registration, dict)
        or json.dumps(registration, sort_keys=True) != run.registration
    ):
        return False
    runs = [
        worker
        for worker in (state.get("workers") or {}).values()
        if isinstance(worker, dict) and str(worker.get("task_id") or "") == run.task_id
    ]
    if len(runs) != 1:
        return False
    worker = runs[0]
    if (
        worker.get("parent_run_id")
        or worker.get("resume_count")
        or worker.get("run_id") != run.run_id
        or worker.get("queue_event_id") != run.event_id
        or not worker_counts_as_active_capacity(config, worker)
        or isinstance(worker.get("pending_fence"), dict)
        or runtime_state.queue_event_holders(state, run.event_id) != [worker]
        or worker.get("attempt_count") != 1
        or worker.get("workspace_mode") != "isolated_worktree"
        or worker.get("workspace_path") != run.path
        or worker.get("workspace_branch") != run.branch
        or worker.get("repository_id") != run.repository_id
        or worker.get("base_sha") != run.launch_head
    ):
        return False
    record = runtime_state.worker_queue_record(state, worker) or {}
    return (
        record.get("run_id") == run.run_id
        and record.get("lease_owner") == run.run_id
        and not record.get("requeued_at")
        and record.get("attempt_count") == 1
        and tuple(
            holder.get(field)
            for holder in (worker, record)
            for field in ("lease_acquired_at", "lease_expires_at")
        )
        == run.leased
    )


def _recorded_initial_run(
    config: dict[str, Any],
    state: dict[str, Any],
    task: dict[str, Any],
    task_map: dict[str, dict[str, Any]],
    queue_events: list[dict[str, Any]],
) -> _InitialRun | None:
    """The card's first dispatched run, if every record of it agrees and it holds its leases at this moment.

    Board, queue event, queue record, run, launch request, worktree lease and
    process only: nothing here waits for Git or a remote, so it can be asked
    again after they answered.
    """
    import task_reality

    task_id = str(task.get("id") or "")
    branch = str(task.get("branch") or "")
    lease = ((state.get("worker_worktrees") or {}).get("leases") or {}).get(task_id)
    if (
        not task_id
        or not branch
        or not isinstance(lease, dict)
        or str(task.get("status") or "").lower() != "in_progress"
        or task_reality.task_has_delivery_evidence(task)
        # A reopen follows a submission; clearing its fields does not undo it.
        or task.get("last_reopened_at")
        or task.get("review_reopen_count")
        # A push leaves traces in the checkout that can be removed later, so a
        # poll that saw the branch says so on the lease.
        or lease.get(runtime_state.REMOTE_BRANCH_OBSERVED_FIELD)
    ):
        return None
    runs = [
        worker
        for worker in (state.get("workers") or {}).values()
        if isinstance(worker, dict) and str(worker.get("task_id") or "") == task_id
    ]
    # A resumed run is a later process under the same run id.
    if len(runs) != 1 or runs[0].get("parent_run_id") or runs[0].get("resume_count"):
        return None
    worker = runs[0]
    run_id = str(worker.get("run_id") or "")
    event_id = str(worker.get("queue_event_id") or "")
    events = [event for event in queue_events if event_id and event.get("event_id") == event_id]
    if len(events) != 1 or lease.get("last_queue_event_id") != event_id:
        return None
    event = events[0]
    queued = (event.get("metadata") or {}).get("task") or {}
    request = worker.get("request_snapshot") or {}
    launch = request.get("metadata") or {}
    record = runtime_state.worker_queue_record(state, worker) or {}
    allocation_id = lease.get(runtime_state.LEASE_ALLOCATION_ID_FIELD)
    registration = lease.get(runtime_state.LEASE_REGISTRATION_IDENTITY_FIELD)
    if (
        not isinstance(allocation_id, str)
        or not allocation_id.strip()
        or launch.get(runtime_state.LEASE_ALLOCATION_ID_FIELD) != allocation_id
        or not isinstance(registration, dict)
        or launch.get(runtime_state.LEASE_REGISTRATION_IDENTITY_FIELD) != registration
        or {lease.get("task_id"), lease.get("workspace_task_id")} != {task_id}
        or launch.get("workspace_task_id") not in {None, task_id}
    ):
        return None
    # Launch took the agent from the event's id, the event key names its display
    # name, and the run recorded both: all of them have to be the card's owner.
    target_agent = str(event.get("target_agent") or "")
    owner = str(task.get((config.get("schema") or {}).get("assignee_field", "owner")) or "")
    if (
        not target_agent
        or {
            normalize_agent_id(str(agent or ""))
            for agent in (worker.get("logical_agent_id"), launch.get("logical_agent_id"))
        }
        != {normalize_agent_id(target_agent)}
        or {
            event.get("target_display_name"),
            launch.get("target_display_name"),
            display_name_for(config, target_agent),
        }
        != {owner}
        or {event.get("task_id"), queued.get("id"), request.get("task_id")} != {task_id}
        or launch.get("task") != queued
        or {event.get("reason"), request.get("reason")} != {REASON_OWNED_READY}
        or str(queued.get("status") or "").lower() != "todo"
        or queued.get("head")
        or str(queued.get("branch") or "").strip() != branch
    ):
        return None
    if (
        not worker_counts_as_active_capacity(config, worker)
        or isinstance(worker.get("pending_fence"), dict)
        or runtime_state.queue_event_holders(state, event_id) != [worker]
        or worker_workspace._local_handoff_identity_refusal(config, worker, task, None, state)
        or {record.get("run_id"), record.get("lease_owner")} != {run_id}
        # The event's one attempt. A reset hands the same event to a new run, and
        # the run that lost it may be gone from the history.
        or record.get("requeued_at")
        or record.get("attempt_count") != 1
        or worker.get("attempt_count") != 1
    ):
        return None
    # The event is as old as its id says. Queued, leased, attempted, started,
    # held: in this order, none of it in the future, and both leases still run.
    queued_at = runtime_state._proven_time(event.get("created_at"))
    started_at = runtime_state._proven_time(worker.get("started_at"))
    now = datetime.now(UTC)
    history = [
        queued_at,
        runtime_state._proven_time(lease.get("last_used_at")),
        runtime_state._proven_time(record.get("last_attempt_at")),
        started_at,
        runtime_state._proven_time(record.get("lease_acquired_at")),
        now,
    ]
    expiries = [runtime_state._proven_time(holder.get("lease_expires_at")) for holder in (worker, record)]
    if (
        None in history
        or None in expiries
        or history != sorted(history)
        or min(expiries) <= now
        or queued_at != _parse_event_id_timestamp(event_id)
        or runtime_state._proven_time(worker.get("created_at")) != started_at
    ):
        return None
    # One checkout, repository and base in all three records of the launch, which
    # started on that base: the branch held no earlier work to publish.
    path = str(lease.get("path") or "")
    launch_heads = {
        source.get(field)
        for source in (lease, launch)
        for field in (worker_workspace.WORKSPACE_LAUNCH_HEAD_FIELD, "base_sha")
    }
    launch_head = lease.get("base_sha")
    if (
        not path
        or {worker.get("workspace_path"), launch.get("workspace_path")} != {path}
        or worker.get("workspace_mode") != "isolated_worktree"
        or {lease.get("branch"), worker.get("workspace_branch"), launch.get("workspace_branch")} != {branch}
        or any(
            not lease.get(field) or {worker.get(field), launch.get(field)} != {lease[field]}
            for field in ("repository_id", "base_ref", "base_sha")
        )
        or launch_heads != {launch_head}
    ):
        return None
    # The event would be queued just so today, but for its owner having started it.
    observed = {**task, _OBSERVED_BRANCH_HEAD: None}
    observed_map = {**task_map, task_id: observed}
    if (
        stale_dispatch_skip_message(config, event, observed_map)
        or not _owner_status_promotion_is_only_drift(config, event, observed, observed_map)
    ):
        return None
    # Last, as it can end at any time.
    process = _run_process(worker)
    if process is None:
        return None
    return _InitialRun(
        task_id, run_id, event_id, queued_at, allocation_id, branch, path, str(launch_head),
        str(lease["repository_id"]), json.dumps(registration, sort_keys=True), process,
        tuple(holder.get(field) for holder in (worker, record) for field in ("lease_acquired_at", "lease_expires_at")),
        min(expiries),
    )


@_entrypoint
def _load_event_queue_bounded(
    config: dict[str, Any], *, deadline: float | None = None
) -> list[dict[str, Any]] | None:
    """The queue, or None when it cannot be read; TimeoutError when the deadline comes first."""
    try:
        return load_event_queue(config, deadline=deadline)
    except TimeoutError:
        raise
    except Exception:
        return None


def _share_end(deadline: float, waiting: int) -> float:
    """When the next of ``waiting`` cards has used its even part of the time left until ``deadline``."""
    now = time.monotonic()
    return now + (deadline - now) / waiting


class _InitialExecution(NamedTuple):
    """A card's first run, proven to hold the one checkout of the card's branch."""

    run: _InitialRun
    #: The checkout carries the trace of a push of the branch to origin; None when it was not read in time.
    pushed: bool | None
    #: What that was read from (``worker_workspace._checkout_state``), what says that no other checkout holds
    #: the branch (``_branch_holder_files``), and what says where the repository's own origin leads.
    checkout: tuple[Any, ...] | None


#: How often one proof may be started over because its checkout changed under it.
INITIAL_EXECUTION_READS = 3


class _InitialExecutions:
    """Proves first executions for one pass over the cards; what all its cards share is read once.

    Nothing is carried over to a later pass: queue, repository and origins are
    read anew, so a second proof equal to the first says that both held. While one
    card is read, anything of another can end: whoever relies on a proof has it
    held (``hold``) and asks at the very end whether it still is (``holds``).
    """

    def __init__(
        self,
        config: dict[str, Any],
        state: dict[str, Any],
        task_map: dict[str, dict[str, Any]],
        bindings: dict[str, Any],
        *,
        root: Path,
        repository: str,
        deadline: float,
        host: str | None = None,
    ) -> None:
        self.config, self.state, self.task_map, self.bindings = config, state, task_map, bindings
        self.root, self.repository, self.deadline, self.host = root, repository, deadline, host
        self._repositories: dict[tuple[Any, ...], tuple[Path, list[dict[str, str]], tuple[Any, ...]] | None] = {}
        self._verified_places: dict[tuple[Path, tuple[str, ...]], tuple[Any, ...] | None] = {}
        #: The runs whose checkout showed the trace of a push in this pass, in an answer that
        #: came in time. Whether a run still holds its branch is another question: a trace
        #: that is gone again, or a lease that ended, does not undo that it was there. False
        #: when the checkout may have led elsewhere at that moment: then it proves nothing.
        self.traces: dict[_InitialRun, bool] = {}
        #: With what each held execution is watched by, and what gives that back.
        self._held: dict[
            str, tuple[_InitialRun, worker_workspace._FileWatch, int | None, contextlib.ExitStack]
        ] = {}
        #: Tasks whose watch observed a change (re-verification must complete before alerting).
        self.observed_change: set[str] = set()
        #: Tasks proven invalid (ended process, expired lease, or changed run record).
        self.confirmed_invalid: set[str] = set()

    def _refresh_queue_if_changed(self, deadline: float) -> None:
        if "_queue" in self.__dict__ and runtime_state.event_queue_file_state(
            self.config, deadline=deadline
        ) != self._queue[0]:
            del self._queue

    @cached_property
    def _queue(self) -> tuple[Any, list[dict[str, Any]] | None]:
        """The queue, and the state its file was in before it was read."""
        seen = runtime_state.event_queue_file_state(self.config, deadline=self.deadline)
        return seen, _load_event_queue_bounded(self.config, deadline=self.deadline)

    @property
    def queue_events(self) -> list[dict[str, Any]] | None:
        return self._queue[1]

    def hold(self, execution: _InitialExecution, deadline: float) -> _InitialExecution | None:
        """``execution`` as it is now, or None when its run is over, lost a lease or is not the queue's any more.

        All it rests on is watched first and compared after that, so it goes on for as
        long as ``holds`` says so, which waits for nothing: whatever is read after
        this, and however long it takes, no change is missed. An execution that
        changed is proven anew and not held yet, and neither is one that the kernel
        does not watch: nobody can say that it goes on. TimeoutError once ``deadline``
        is reached, except for the checkout: that leaves ``pushed`` unknown.
        """
        self.deadline = deadline
        run, seen = execution.run, execution.checkout
        task = self.task_map[run.task_id]
        self._release(run.task_id)
        self.confirmed_invalid.discard(run.task_id)
        if _initial_run_ended(run):
            self.confirmed_invalid.add(run.task_id)
            self.observed_change.discard(run.task_id)
            return None
        queue = runtime_state.config_path(self.config, "event_queue")
        with contextlib.ExitStack() as holding:
            try:
                watch, unchanged = call_before(
                    _share_end(deadline, 2),
                    lambda: worker_workspace._watch_checkout(seen, queue),
                    name=("checkout files" if seen else "event queue watch", run.task_id),
                )
            except TimeoutError:
                if seen is None:
                    raise
                return _InitialExecution(run, None, None)
            if watch is not None:
                holding.callback(watch.close)
            if not unchanged:
                holding.close()
                if _initial_run_ended(run):
                    self.confirmed_invalid.add(run.task_id)
                    self.observed_change.discard(run.task_id)
                    return None
                self.observed_change.add(run.task_id)
                self._repositories, self._verified_places = {}, {}
                self._refresh_queue_if_changed(deadline)
                again = self.prove(task, 2)
                if again is None or again.run != run:
                    self.confirmed_invalid.add(run.task_id)
                    self.observed_change.discard(run.task_id)
                    return None
                return again
            self._refresh_queue_if_changed(deadline)
            process = holding.enter_context(_watched_process(run.process[0]))
            if _initial_run_ended(run, process) or self.recorded(task, deadline) != run:
                self.confirmed_invalid.add(run.task_id)
                self.observed_change.discard(run.task_id)
                return None
            self.observed_change.discard(run.task_id)
            if watch is not None:
                self._held[run.task_id] = (run, watch, process, holding.pop_all())
        return execution

    def holds(self, task_id: str, deadline: float) -> bool:
        """Whether nothing that the card's held execution rests on has changed or ended up to this moment.

        One that does not hold is not watched any longer.
        """
        if task_id not in self._held:
            return False
        run, watch, process, _holding = self._held[task_id]
        try:
            changed = watch.changed(deadline)
        except Exception:
            ended = _initial_run_ended(run, process)
            if ended:
                self.confirmed_invalid.add(task_id)
                self.observed_change.discard(task_id)
            else:
                self.observed_change.add(task_id)
            self._release(task_id)
            return False
        ended = _initial_run_ended(run, process)
        if not ended and not changed:
            return True
        if ended:
            self.confirmed_invalid.add(task_id)
            self.observed_change.discard(task_id)
        else:
            self.observed_change.add(task_id)
        self._release(task_id)
        return False

    def _release(self, task_id: str) -> None:
        if task_id in self._held:
            self._held.pop(task_id)[-1].close()

    def close(self) -> None:
        for task_id in list(self._held):
            self._release(task_id)

    def _checkouts(
        self, root: Path, protected_paths: tuple[str, ...], repository_id: str, deadline: float
    ) -> tuple[Path, list[dict[str, str]], tuple[Any, ...]] | None:
        """The common directory and the worktrees of ``root``, if the registry has it under ``repository_id`` now.

        With them comes what tells later whether that list still holds.
        Only that entry is looked at: where others lead to has no say in it.
        """
        from multi_repo_registry import repository_local_path

        env = worker_workspace.NO_NETWORK_GIT_ENV
        place = repository_local_path(self.config, repository_id)
        if place is None or place.resolve() != root or worker_workspace._repository_source_refusal_bounded(
            root, protected_paths=protected_paths, deadline=deadline, env=env
        ):
            return None
        common_dir = worker_workspace._common_dir(root, env=env, deadline=deadline)
        if common_dir is None:
            return None
        holders = worker_workspace._branch_holder_files(common_dir)
        listed = worker_workspace._git_worktree_records(
            root, env=env, timeout=worker_workspace._remaining_timeout(deadline)
        )
        return (common_dir, listed, holders) if listed else None

    def recorded(self, task: dict[str, Any], deadline: float) -> _InitialRun | None:
        """The card's first run by the queue, the records in memory and its process; TimeoutError when that takes too long."""
        events = self.queue_events
        if not events:
            return None
        try:
            return call_before(
                deadline,
                lambda: _recorded_initial_run(self.config, self.state, task, self.task_map, events),
                name=("records", str(task.get("id") or "")),
            )
        except TimeoutError:
            raise
        except Exception:
            return None

    def prove(self, task: dict[str, Any], waiting: int) -> _InitialExecution | None:
        """The card's first execution as it is now, or None when any part of it cannot be proven.

        It is the next of ``waiting`` cards, and what it may use of the time leaves
        the others theirs. TimeoutError when its records did not answer by then.
        When only its checkout did not, ``pushed`` is None.
        """
        task_id = str(task.get("id") or "")
        binding = self.bindings.get(task_id)
        if binding is None or not binding.resolved:
            return None
        run = self.recorded(task, _share_end(self.deadline, waiting))
        if run is None:
            return None
        key = root, protected_paths, _ = (
            binding.root, worker_workspace.task_protected_paths(task), run.repository_id
        )
        read: tuple[bool | None, tuple[Any, ...] | None] | None = (None, None)
        # A call that comes too late must leave nothing behind, so it works on its own copy.
        verified = dict(self._verified_places)
        with contextlib.suppress(TimeoutError):
            if key not in self._repositories:
                # Most often for all of them, so it may take more than one share.
                until = _share_end(self.deadline, min(waiting, 2))
                self._repositories[key] = call_before(
                    until, lambda: self._checkouts(*key, until), name=("checkouts", *key)
                )
            known = self._repositories[key]
            if known is None:
                return None
            deadline = _share_end(self.deadline, waiting)
            read, trace = call_before(
                deadline,
                lambda: self._pushed(run, root, *known, protected_paths, deadline, verified),
                name=("first execution", task_id),
            )
            self._verified_places = verified
            if trace is not None:
                self.traces[run] = trace or self.traces.get(run, False)
            if read is None:
                return None
        return _InitialExecution(run, *read)

    def probe_late_push_trace(self, run: _InitialRun, deadline: float) -> bool:
        """Probe only the run's checkout for a late push trace within ``deadline``."""
        if time.monotonic() >= deadline:
            return bool(self.traces.get(run))
        binding = self.bindings.get(run.task_id)
        task = self.task_map.get(run.task_id)
        if binding is None or not binding.resolved or not isinstance(task, dict):
            return bool(self.traces.get(run))
        key = root, protected_paths, _ = (
            binding.root,
            worker_workspace.task_protected_paths(task),
            run.repository_id,
        )
        verified = dict(self._verified_places)
        with contextlib.suppress(TimeoutError, OSError, RuntimeError, ValueError):
            if key not in self._repositories:
                until = _share_end(deadline, 2)
                self._repositories[key] = call_before(
                    until, lambda: self._checkouts(*key, until), name=("checkouts", *key)
                )
            known = self._repositories[key]
            if known is None:
                return bool(self.traces.get(run))
            _read, trace = call_before(
                deadline,
                lambda: self._pushed(run, root, *known, protected_paths, deadline, verified),
                name=("late push trace", run.task_id),
            )
            self._verified_places = verified
            if trace is not None:
                self.traces[run] = trace or self.traces.get(run, False)
        return bool(self.traces.get(run))

    def _pushed(
        self,
        run: _InitialRun,
        root: Path,
        common_dir: Path,
        records: list[dict[str, str]],
        holders: tuple[Any, ...],
        protected_paths: tuple[str, ...],
        deadline: float,
        verified: dict[tuple[Path, tuple[str, ...]], tuple[Any, ...] | None],
    ) -> tuple[tuple[bool, tuple[Any, ...]] | None, bool | None]:
        """``(proof, trace)`` of the run's checkout, which alone holds its branch.

        The proof is whether it carries the trace of a push, and its state; None if
        unproven. ``trace`` is what ``traces`` keeps, also of a read that did not last;
        None when none was seen.
        """
        trace: bool | None = None
        checkout = Path(run.path)
        if checkout.is_symlink():
            return None, trace
        checkout = checkout.resolve()
        holding = [
            Path(record.get("worktree") or root).resolve()
            for record in records
            if worker_workspace._worktree_record_branch(record) == run.branch
        ]
        if holding != [checkout] or checkout == root:
            return None, trace
        for _attempt in range(INITIAL_EXECUTION_READS):
            read = self._read_checkout(run, checkout, common_dir, protected_paths, deadline, verified)
            if read is None:
                return None, trace
            pushed, before, after = read
            if pushed:
                # It is of this repository if every file that says where the checkout leads is
                # the same one as before. Only the refs may differ, which the push itself changes:
                # that the next read finds it gone does not undo it.
                trace = trace or before[:3] == after[:3]
            if before == after:
                origins = [
                    files for (place, paths), files in verified.items()
                    if files is not None and place != checkout and paths == protected_paths
                ]
                return (pushed, (*after, holders, *origins)), trace
        return None, trace

    def _read_checkout(
        self,
        run: _InitialRun,
        checkout: Path,
        common_dir: Path,
        protected_paths: tuple[str, ...],
        deadline: float,
        verified: dict[tuple[Path, tuple[str, ...]], tuple[Any, ...] | None],
    ) -> tuple[bool, tuple[Any, ...], tuple[Any, ...]] | None:
        """``(pushed, before, after)``: a push trace, and the state of the checkout before and after it was read.

        None when it is not the leased checkout of the run's branch, does not
        lead to this repository on GitHub, or does not build on its launch head.
        """
        env = worker_workspace.NO_NETWORK_GIT_ENV
        limits: dict[str, Any] = {"protected_paths": protected_paths, "deadline": deadline, "env": env}
        before = worker_workspace._checkout_state(common_dir, checkout, run.branch, **limits)
        if (
            before is None
            or json.dumps(worker_workspace._registration_identity(before[0]), sort_keys=True) != run.registration
        ):
            return None
        # The checkout's own answer is asked for each time, the registry's once a pass.
        verified.pop((checkout, protected_paths), None)
        if not _verified_github_history_repository(
            self.root,
            self.bindings[run.task_id],
            self.repository,
            checkout_path=checkout,
            protected_paths=protected_paths,
            deadline=deadline,
            verified_places=verified,
            host=self.host,
        ):
            return None
        # The full name of a commit this checkout has locally and still builds on.
        # Lazy fetching is off, so an object missing in a partial clone fails at
        # once instead of reaching across the network.
        def left() -> float | None:
            return worker_workspace._remaining_timeout(deadline)

        if (
            worker_workspace._git_commit_oid(checkout, run.launch_head, env=env, timeout=left()) != run.launch_head
            or worker_workspace._git_output(
                checkout, "merge-base", "--is-ancestor", run.launch_head, "HEAD", env=env, timeout=left()
            )[0] != 0
        ):
            return None
        pushed = _local_origin_publication_trace(checkout, run.branch, env=env, deadline=deadline)
        after = worker_workspace._checkout_state(common_dir, checkout, run.branch, **limits)
        return None if pushed is None or after is None else (pushed, before, after)


def reconcile_task_reality(
    config: dict[str, Any], status: dict[str, Any], state: dict[str, Any] | None = None
) -> bool:
    """Repair what reality determines, report what it does not.

    Runs against the branches `origin` actually has and the PRs GitHub actually
    reports.  A probe that cannot answer yields no findings, so an unreachable
    `gh` or remote never looks like drift.

    ``state`` is this poll's runtime state. Without it no running execution can
    be verified, and a started task whose branch is missing is always reported
    from the one branch list read at the start.
    """
    import task_reality

    schema = config.get("schema", {})
    tasks_path = schema.get("tasks_path", "tasks")
    task_id_field = schema.get("task_id_field", "id")
    all_tasks = [t for t in (status.get(tasks_path) or []) if t.get(task_id_field)]
    if not all_tasks:
        return False

    # A task that declares another repository names branches and PRs that live
    # there, and probing this checkout's `origin` for them reports drift that
    # does not exist. On 2026-08-20 three cross-repo tasks were reported as
    # naming branches that "do not exist on the remote" while those branches
    # were present in `oday-data-platform`. Reporting a false drift is worse
    # than reporting none, so anything not belonging to this repository is left
    # to whatever reconciles that one.
    #
    # Which repository a task belongs to is the registry's answer
    # (`resolve_task_repository`): an explicit declaration wins, and the
    # artifact-prefix inference for tasks that declare nothing lives only
    # there. Comparing the declared string alone let an undeclared task whose
    # artifacts name another repository through, and its same-numbered PR in
    # this checkout then cleared its merge route. Unknown, ambiguous, missing
    # checkout, a binding with no slug, or an unreadable local origin cannot be
    # shown to be this repository, and are declined the same way.
    # One deadline covers everything below. Each stage ends by its own share of
    # it, so a slow one cannot use up what the later ones are left with.
    started = time.monotonic()
    budget = TASK_REALITY_RECHECK_BUDGET_SECONDS
    setup_end, list_end, pr_end, proof_end, earlier_end, relist_end, recent_end, board_end, last_proof_end, end = (
        started + budget * share for share in (0.13, 0.24, 0.35, 0.50, 0.60, 0.70, 0.77, 0.82, 0.92, 1.0)
    )

    from common import ROOT as _root
    from common import utc_now
    from multi_repo_registry import (
        LEGACY_SELF_REPO_ID,
        normalized_repository_slug,
        repositories,
        repository_local_path,
        resolve_task_repository,
    )

    active_tasks = [
        task
        for task in all_tasks
        if str(task.get("status") or "").strip().lower() in task_reality.ACTIVE_TASK_STATUSES
    ]
    if not active_tasks:
        return False

    # The round starts at the card where the last one ran out of time, with its
    # repository or with its PR, so slow ones in front cannot starve those behind
    # them for good. One that used up everything by itself lets the next go first.
    cursor = state.setdefault("task_reality", {}) if state is not None else {}

    def resume_at(place: int) -> None:
        cursor.update(
            pr_cursor=str(active_tasks[place % len(active_tasks)][task_id_field]),
            pr_cursor_revision=runtime_state._nonnegative_cursor_revision(cursor.get("pr_cursor_revision", 0)) + 1,
            pr_cursor_updated_at=utc_now(),
        )

    first = next(
        (i for i, task in enumerate(active_tasks) if str(task[task_id_field]) == cursor.get("pr_cursor")), 0
    )
    active_tasks = active_tasks[first:] + active_tasks[:first]
    tasks = []
    bindings: dict[str, Any] = {}
    resolved_roots: dict[str, Path] = {}
    task_protected: dict[str, tuple[str, ...]] = {}
    status_only_self_ids: set[str] = set()
    github_host = _github_api_host()
    try:
        root_resolved = call_before(setup_end, _root.resolve, name="this repository root")
    except (TimeoutError, OSError, RuntimeError, ValueError):
        return False

    def _origin_matches_target(
        place: Path,
        *,
        protected_paths: tuple[str, ...],
        deadline: float,
    ) -> bool:
        urls = _origin_remote_urls(place, protected_paths=protected_paths, deadline=deadline)
        return urls is not None and all(
            _github_origin_identity(url) == (github_host, wanted) for url in (*urls[0], *urls[1])
        )

    def _verify_task_source_live(
        task: dict[str, Any],
        *,
        deadline: float,
        expected_repo_id: str | None = None,
    ) -> bool:
        task_id = str(task[task_id_field])
        initial_binding = bindings.get(task_id)
        initial_root = resolved_roots.get(task_id)
        if not github_host or not wanted or initial_binding is None or initial_root is None:
            return False
        protected_paths = task_protected[task_id]
        with worker_workspace._bounded_git_metadata(
            deadline=deadline, env=worker_workspace.NO_NETWORK_GIT_ENV
        ):
            try:
                current_root = _root.resolve()
            except (OSError, RuntimeError, ValueError):
                return False
            if current_root != root_resolved:
                return False
            current_binding = resolve_task_repository(config, task)
            if (
                not current_binding.resolved
                or normalized_repository_slug(current_binding.slug) != wanted
                or current_binding.repo_id != initial_binding.repo_id
            ):
                return False
            try:
                current_binding_resolved = current_binding.root.resolve()
            except (OSError, RuntimeError, ValueError):
                return False
            if current_binding_resolved != initial_root:
                return False
            current_is_status_only_self = (
                current_binding.repo_id == LEGACY_SELF_REPO_ID
                and not (current_binding.root / ".git").exists()
            )
            if current_is_status_only_self and task_id not in status_only_self_ids:
                return False
            if not _origin_matches_target(
                root_resolved, protected_paths=protected_paths, deadline=deadline
            ):
                return False
            if (
                not current_is_status_only_self
                and current_binding_resolved != root_resolved
                and not _origin_matches_target(
                    current_binding_resolved, protected_paths=protected_paths, deadline=deadline
                )
            ):
                return False
            if expected_repo_id is not None:
                live_registered = repositories(config)
                if normalized_repository_slug((live_registered.get(expected_repo_id) or {}).get("repo")) != wanted:
                    return False
                lease_root = repository_local_path(config, expected_repo_id)
                if lease_root is None:
                    return False
                try:
                    lease_root_resolved = lease_root.resolve()
                except (OSError, RuntimeError, ValueError):
                    return False
                if current_binding.repo_id == expected_repo_id and lease_root_resolved != current_binding_resolved:
                    return False
                lease_status_only = (
                    expected_repo_id == LEGACY_SELF_REPO_ID and not (lease_root / ".git").exists()
                )
                if lease_status_only and task_id not in status_only_self_ids:
                    return False
                if (
                    not lease_status_only
                    and lease_root_resolved not in {root_resolved, current_binding_resolved}
                    and not _origin_matches_target(
                        lease_root_resolved, protected_paths=protected_paths, deadline=deadline
                    )
                ):
                    return False
            return True

    def _task_source_matches_live(
        task: dict[str, Any],
        *,
        deadline: float,
        name: Any,
        expected_repo_id: str | None = None,
    ) -> bool:
        if not github_host or not wanted or time.monotonic() >= deadline:
            return False
        try:
            return bool(
                call_before(
                    deadline,
                    lambda: _verify_task_source_live(
                        task, deadline=deadline, expected_repo_id=expected_repo_id
                    ),
                    name=name,
                )
            )
        except (TimeoutError, OSError, RuntimeError, ValueError):
            return False

    with worker_workspace._bounded_git_metadata(deadline=setup_end, env=worker_workspace.NO_NETWORK_GIT_ENV):
        this_repo = None
        with contextlib.suppress(TimeoutError):
            this_repo = call_before(setup_end, _this_repository_slug, name="this repository")
        wanted = normalized_repository_slug(this_repo)
        if not wanted:
            # Cannot tell whose repository this is; declining is the safe half.
            return False
        # The registry reads the checkout for each answer; cards that say the
        # same about their repository get the same one.
        answers: dict[str, Any] = {}
        for place, task in enumerate(active_tasks):
            if time.monotonic() >= setup_end:
                resume_at(place)
                break
            card_setup_end = _share_end(setup_end, min(len(active_tasks) - place, 2))
            try:
                protected_paths = worker_workspace.task_protected_paths(task)
                said = json.dumps(
                    [
                        task.get("repository"),
                        task.get("artifacts"),
                        protected_paths,
                        worker_workspace.frozen_task_base(task),
                    ]
                )
                cached_binding = answers.get(said)

                def _inspect_task_source(
                    task=task,
                    cached_binding=cached_binding,
                    protected_paths=protected_paths,
                    card_setup_end=card_setup_end,
                ) -> tuple[Any, Path | None, bool, bool, bool]:
                    with worker_workspace._bounded_git_metadata(
                        deadline=card_setup_end, env=worker_workspace.NO_NETWORK_GIT_ENV
                    ):
                        binding = (
                            resolve_task_repository(config, task)
                            if cached_binding is None
                            else cached_binding
                        )
                    if not binding.resolved or normalized_repository_slug(binding.slug) != wanted:
                        return binding, None, False, False, False
                    try:
                        binding_resolved = binding.root.resolve()
                    except (OSError, RuntimeError, ValueError):
                        return binding, None, False, False, False
                    same_root = binding_resolved == root_resolved
                    if same_root:
                        return binding, binding_resolved, True, False, True
                    is_status_only_self = (
                        binding.repo_id == LEGACY_SELF_REPO_ID and not (binding.root / ".git").exists()
                    )
                    if is_status_only_self:
                        return binding, binding_resolved, False, True, True
                    source_ok = _origin_matches_target(
                        binding_resolved,
                        protected_paths=protected_paths,
                        deadline=card_setup_end,
                    )
                    return binding, binding_resolved, False, False, source_ok

                binding, binding_resolved, _same_root, is_status_only_self, source_ok = call_before(
                    card_setup_end,
                    _inspect_task_source,
                    name=("task repository", said),
                )
                if cached_binding is None:
                    answers[said] = binding
            except Exception:
                if time.monotonic() >= setup_end:
                    resume_at(place or 1)
                    break
                continue
            if not source_ok or binding_resolved is None:
                continue
            task_id = str(task[task_id_field])
            resolved_roots[task_id] = binding_resolved
            task_protected[task_id] = protected_paths
            if is_status_only_self:
                status_only_self_ids.add(task_id)
            tasks.append(task)
            bindings[task_id] = binding
    if not tasks:
        return False

    # The cards whose branch was on origin, each with the allocation its lease named
    # when that was asked.
    published: set[tuple[str, str]] = set()
    leases = ((state or {}).get("worker_worktrees") or {}).get("leases") or {}

    def allocation(task_id: str) -> str:
        lease = leases.get(task_id)
        named = lease.get(runtime_state.LEASE_ALLOCATION_ID_FIELD) if isinstance(lease, dict) else None
        return named.strip() if isinstance(named, str) else ""

    def branch_list(end: float) -> tuple[set[str] | None, tuple[datetime, datetime]]:
        unmarked = {
            (task_id, allocation(task_id)): str(task.get("branch") or "")
            for task in tasks
            if allocation(task_id := str(task[task_id_field]))
            and not leases[task_id].get(runtime_state.REMOTE_BRANCH_OBSERVED_FIELD)
        }
        asked_at = datetime.now(UTC)
        names = _remote_branch_names(end - time.monotonic(), (github_host, wanted))
        published.update(held for held, branch in unmarked.items() if branch in (names or ()))
        return names, (asked_at, datetime.now(UTC))

    remote_branches: set[str] | None = None
    listed_at = (datetime.now(UTC),) * 2
    # When origin does not verifiably lead to this repository, no list says anything
    # of a branch here. What does not rest on one is still repaired.
    with contextlib.suppress(_OriginElsewhere):
        remote_branches, listed_at = branch_list(list_end)
        if remote_branches is None:
            # Without the branch list every task would look as though its branch had
            # vanished. Reconciling from a failed lookup is how a repair becomes a
            # corruption.
            return False
    origin_verified = bool(github_host and remote_branches is not None)

    # The shared rules intentionally skip malformed entries. That is safe for
    # reporting obligations, but not proof that progress may be erased. Check
    # only the envelope here, once per snapshot; ai_status owns all semantics.
    board_readable = True
    for field in ("blockers", "handoffs"):
        entries = status.get(field, [])
        required_keys = ("task_id", "status", "to") if field == "handoffs" else ("task_id", "status")
        if not isinstance(entries, (list, tuple)) or any(
            not isinstance(entry, dict)
            or any(
                not isinstance(entry.get(key), str) or not entry[key].strip()
                for key in required_keys
            )
            for entry in entries
        ):
            board_readable = False
            break

    # Read before the branches below, so nothing slow comes after those. A card
    # whose PR was not read (or whose declared PR reference could not be verified)
    # has no entry: unknown, never absent.
    pull_requests: dict[str, dict[str, Any] | None] = {}
    pr_cards: list[tuple[dict[str, Any], int]] = []
    for task in tasks:
        task_id = str(task[task_id_field])
        try:
            has_pr, pr_number = task_reality.task_pull_request_reference(
                task, repository=wanted, host=github_host
            )
        except Exception:
            continue
        if not has_pr:
            pull_requests[task_id] = None
        elif pr_number is not None and origin_verified:
            pr_cards.append((task, pr_number))
    pr_card_ids = {str(task[task_id_field]) for task, _pr_number in pr_cards}
    for index, (task, pr_number) in enumerate(pr_cards):
        task_id = str(task[task_id_field])
        if not _task_source_matches_live(
            task,
            deadline=_share_end(pr_end, min(len(pr_cards) - index, 2)),
            name=("pr query source", task_id),
        ):
            if time.monotonic() >= pr_end:
                resume_at(active_tasks.index(task) + (index == 0))
                break
            continue
        record = None
        asked = time.monotonic() < pr_end
        if asked:
            with contextlib.suppress(Exception):
                record = _pull_request_record(
                    pr_number, str(this_repo), deadline=pr_end, config=config, host=github_host
                )
        if isinstance(record, dict):
            pull_requests[task_id] = record
        elif time.monotonic() >= pr_end:
            resume_at(active_tasks.index(task) + (asked and index == 0))
            break

    # A worker may push after that list. What is known of a card whose branch was
    # not on it is read in this order: its first execution, GitHub's record of
    # its branch, one more list of all branches, and GitHub's newest updates.
    # Each card is judged by the last list that was answered and by its own
    # record; what another card still waits for does not touch it.
    def first_executions(deadline: float) -> _InitialExecutions:
        return _InitialExecutions(
            config, state, {str(task.get(task_id_field)): task for task in all_tasks}, bindings,
            root=_root, repository=str(this_repo), deadline=deadline, host=github_host,
        )

    unlisted = [
        task
        for task in tasks
        if state is not None
        and remote_branches is not None
        and task.get("branch")
        and str(task["branch"]) not in remote_branches
        and str(task.get("status") or "").lower() in {"in_progress", "blocked"}
    ]
    starting = [
        task
        for task in unlisted
        if str(task["status"]).lower() == "in_progress" and not task_reality.task_has_delivery_evidence(task)
    ]
    at_first = first_executions(proof_end)
    # Only what has to be read takes a share of the time: a card without a
    # recorded run must not make that of a running one shorter.
    running: list[dict[str, Any]] = []
    with contextlib.suppress(Exception):
        if starting and at_first.queue_events:
            records_end = _share_end(proof_end, 4)
            for index, task in enumerate(starting):
                with contextlib.suppress(TimeoutError):
                    if at_first.recorded(task, _share_end(records_end, len(starting) - index)):
                        running.append(task)
    proven: dict[str, _InitialExecution] = {}
    for index, task in enumerate(running):
        with contextlib.suppress(Exception):
            execution = at_first.prove(task, len(running) - index)
            if execution is not None and execution.pushed is not None:
                proven[str(task[task_id_field])] = execution
    earlier = {
        task_id: _branch_activity(
            config,
            str(this_repo),
            _share_end(earlier_end, len(proven) - index),
            execution.run.branch,
            host=github_host,
        )
        for index, (task_id, execution) in enumerate(proven.items())
    }
    relisted, led_astray = False, set()
    if unlisted:
        try:
            names, asked_at = branch_list(relist_end)
            if names is not None:
                remote_branches, listed_at, relisted = names, asked_at, True
        except _OriginElsewhere:
            # No first execution can be proven then either, which says nothing of them.
            led_astray = {str(task[task_id_field]) for task in running}
    recent = _branch_activity(config, str(this_repo), recent_end, host=github_host) if proven else None

    def updates_of(branch: str) -> list[dict[str, Any]]:
        """GitHub's newest updates of ``branch``, as read last of all."""
        return [update for update in recent or () if update["ref"] == f"refs/heads/{branch}"]

    recorded = {
        task_id for task_id, execution in proven.items()
        if any(
            _activity_outcome(update) is not None
            for update in (*(earlier[task_id] or ()), *updates_of(execution.run.branch))
        )
    }
    published |= {(task_id, proven[task_id].run.allocation_id.strip()) for task_id in recorded}
    # For later rounds, a lease remembers that its branch was on origin, before
    # anything else is read: no later wait can lose that. Its checkout has no part
    # in it. The records say whose lease it is: this card's, on this branch of this
    # repository, and the very allocation that origin was asked for. One that does
    # not say so, whatever it holds instead, is not marked.
    if origin_verified:
        mark_deadline = _share_end(board_end, 2)
        mark_candidates: list[tuple[dict[str, Any], str, dict[str, Any], str]] = []
        for task in tasks:
            task_id, branch = str(task[task_id_field]), str(task.get("branch") or "")
            lease = leases.get(task_id)
            if not branch or (task_id, allocation(task_id)) not in published or not isinstance(lease, dict):
                continue
            repository_id = lease.get("repository_id")
            binding = bindings.get(task_id)
            if (
                binding is not None
                and lease.get("task_id") == task_id
                and lease.get("workspace_task_id") == task_id
                and lease.get("branch") == branch
                and isinstance(repository_id, str)
                and (not binding.repo_id or binding.repo_id == repository_id)
            ):
                mark_candidates.append((task, task_id, lease, repository_id))
        for index, (task, task_id, lease, repository_id) in enumerate(mark_candidates):
            card_mark_end = _share_end(mark_deadline, min(len(mark_candidates) - index, 2))
            if _task_source_matches_live(
                task,
                deadline=card_mark_end,
                name=("lease source", task_id),
                expected_repo_id=repository_id,
            ):
                lease[runtime_state.REMOTE_BRANCH_OBSERVED_FIELD] = utc_now()

    # Precompute board obligation, recovery, and historical wait verdicts BEFORE
    # the final proof so potentially blocking config/disk reads never run after
    # watches and pidfds are checked or adopted.
    board_facts: dict[str, dict[str, Any] | None] = {}
    for index, task in enumerate(tasks):
        task_id = str(task[task_id_field])
        try:
            board_facts[task_id] = call_before(
                _share_end(board_end, len(tasks) - index),
                lambda task=task: {
                    "merge_group_recovery": runtime_ai_status.merge_group_route_recovery_hold(
                        task, status.get("handoffs")
                    ),
                    "board_obligation_reason": (
                        runtime_ai_status.task_unresolved_board_obligation_reason(task, state=status)
                        if board_readable
                        else "unreadable board obligations"
                    ),
                    "waiting_for_is_historical": (
                        board_readable
                        and runtime_ai_status.waiting_for_is_historical_resolved_pointer(task, status)
                    ),
                },
                name=("board obligations", task_id),
            )
        except TimeoutError:
            board_facts[task_id] = {
                "merge_group_recovery": task_reality.MERGE_ROUTE_RECOVERY_UNRESOLVED,
                "board_obligation_reason": "unreadable board obligations",
                "waiting_for_is_historical": False,
            }
        except Exception:
            board_facts[task_id] = None

    # Reading all that took time, in which a run may have ended, lost its lease or
    # pushed: what excuses a missing branch has to hold now.
    missing = [
        task for task in running
        if (execution := proven.get(str(task[task_id_field]))) is not None
        and execution.run.branch not in remote_branches and execution.run.task_id not in recorded
    ]
    now: dict[str, _InitialExecution] = {}
    attempts_used: dict[str, int] = {}
    unrelisted_verified: set[str] = set()
    earlier_by_branch = {
        execution.run.branch: earlier[tid]
        for tid, execution in proven.items()
        if tid in earlier
    }

    def branch_on_origin(
        branch_name: str, *, own_earlier: list[dict[str, Any]] | None = None
    ) -> bool | None:
        if not branch_name or remote_branches is None:
            return None
        listed = branch_name in remote_branches
        if state is None:
            return listed
        read = (
            (own_earlier, updates_of(branch_name))
            if relisted
            else (None, own_earlier, updates_of(branch_name))
        )
        return _on_origin(listed, listed_at, *read)

    with contextlib.closing(first_executions(last_proof_end)) as at_last:
        def trace_of(task_id: str) -> bool | None:
            seen_trace: bool | None = None
            for run, trace in (*at_first.traces.items(), *at_last.traces.items()):
                if run.task_id == task_id:
                    seen_trace = trace or bool(seen_trace)
            return seen_trace

        for index, task in enumerate(missing):
            task_id = str(task[task_id_field])
            first_exec = proven[task_id]
            try:
                execution = at_last.prove(task, len(missing) - index)
            except TimeoutError:
                if not _initial_run_state_matches(config, state, task, first_exec.run):
                    at_last.confirmed_invalid.add(task_id)
                if not first_exec.pushed and trace_of(task_id) is not True:
                    at_last.probe_late_push_trace(first_exec.run, _share_end(end, len(missing) - index))
                continue
            except Exception:
                continue
            if execution is not None and execution.run == first_exec.run:
                now[task_id] = execution
            else:
                at_last.confirmed_invalid.add(task_id)

        # The cards are judged while watches and pidfds remain open until each card's
        # verdict is actually taken. What changed while another card was read is
        # re-verified within the shared deadline; confirmed invalidation or an
        # unverifiable initial-run identity never suppresses the original warning,
        # while a late push trace still prevents stale lists from overwriting progress.
        def recheck_one(task_id: str, deadline: float) -> bool:
            if task_id in at_last.confirmed_invalid:
                now.pop(task_id, None)
                return False
            execution = now.pop(task_id)
            task_obj = at_last.task_map[task_id]
            used = attempts_used.get(task_id, 0)
            if used > INITIAL_EXECUTION_READS:
                if (
                    execution.checkout is not None
                    and task_id in at_last.observed_change
                    and _initial_run_state_matches(config, state, task_obj, execution.run)
                ):
                    try:
                        held = at_last.hold(_InitialExecution(execution.run, None, None), deadline)
                    except TimeoutError:
                        if not proven[task_id].pushed and trace_of(task_id) is not True:
                            at_last.probe_late_push_trace(execution.run, deadline)
                        return False
                    except Exception:
                        return False
                    if held is not None and task_id in at_last._held:
                        now[task_id] = held
                        return True
                elif not relisted and _initial_run_state_matches(config, state, task_obj, execution.run):
                    try:
                        if at_last.recorded(task_obj, deadline) == execution.run:
                            unrelisted_verified.add(task_id)
                            return False
                    except TimeoutError:
                        if not proven[task_id].pushed and trace_of(task_id) is not True:
                            at_last.probe_late_push_trace(execution.run, deadline)
                        return False
                    except Exception:
                        return False
                at_last.confirmed_invalid.add(task_id)
                return False
            attempts_used[task_id] = used + 1
            try:
                held = at_last.hold(execution, deadline)
            except TimeoutError:
                if not _initial_run_state_matches(config, state, task_obj, execution.run):
                    at_last.confirmed_invalid.add(task_id)
                if not proven[task_id].pushed and trace_of(task_id) is not True:
                    at_last.probe_late_push_trace(execution.run, deadline)
                return False
            except Exception:
                return False
            if held is None:
                return False
            now[task_id] = held
            return True

        def branch_state(task: dict[str, Any]) -> tuple[bool | None, bool]:
            """``(exists, unpublished)``: whether the card's branch is on origin, or why it cannot be yet."""
            task_id, branch = str(task[task_id_field]), str(task.get("branch") or "")
            if remote_branches is None:
                return None, False
            listed = branch in remote_branches
            if state is None:
                return listed, False
            if listed or task_id in recorded:
                return branch_on_origin(branch, own_earlier=earlier.get(task_id)), False
            pushed = task_id in proven and proven[task_id].pushed
            if task_id in now:
                try:
                    while task_id in now and not at_last.holds(task_id, end):
                        if trace_of(task_id) is True and not pushed:
                            break
                        if not recheck_one(task_id, end):
                            break
                finally:
                    at_last._release(task_id)
            trace = trace_of(task_id)
            if trace is True and not pushed:
                # Pushed while this round was reading, whatever became of the trace or the run since.
                return None, False
            if task_id not in now:
                # Nothing excuses it here, which says nothing of origin: that it is missing there
                # the lists say, unless the source could not be verified or a single list could not
                # rule out a push from this still-matching initial run.
                return (
                    None
                    if task_id in led_astray or (not relisted and task_id in unrelisted_verified)
                    else False
                ), False
            if not _initial_run_state_matches(config, state, task, now[task_id].run):
                return False, False
            unpublished = not pushed and _never_published(
                branch, now[task_id].run.queued_at, earlier[task_id], recent
            )
            if unpublished and now[task_id].pushed is not None and trace is None:
                return False, True
            # A late checkout leaves the card open, and so does a trace that may be of another
            # place. Without GitHub's record the list stands, unless it is the old one: the
            # run may have pushed since.
            return (None if unpublished or not relisted else False), False

        adopt_remaining = [len(tasks)]

        def probe(task: dict[str, Any]) -> dict[str, Any]:
            task_id, branch = str(task[task_id_field]), str(task.get("branch") or "")
            card_adopt_end = _share_end(end, max(1, adopt_remaining[0]))
            adopt_remaining[0] -= 1
            if (
                task_id in pr_card_ids
                or resolved_roots[task_id] != root_resolved
                or (remote_branches is not None and branch in remote_branches)
            ) and not _task_source_matches_live(
                task,
                deadline=_share_end(card_adopt_end, 2),
                name=("adopt source", task_id),
            ):
                at_last._release(task_id)
                return {"branch_exists": None, "unpublished_initial_execution": False}
            facts = board_facts.get(task_id)
            if facts is None:
                raise RuntimeError(f"board obligations unreadable for {task_id}")
            reality: dict[str, Any] = dict(facts)
            # First, while watches and pidfds are still live for this card.
            reality["branch_exists"], reality["unpublished_initial_execution"] = branch_state(task)
            if task_id in pull_requests:
                pr_record = pull_requests[task_id]
                reality["pull_request"] = pr_record
                if isinstance(pr_record, dict):
                    pr_head_ref = str(pr_record.get("headRefName") or "").strip()
                    pr_head_exists = branch_on_origin(
                        pr_head_ref, own_earlier=earlier_by_branch.get(pr_head_ref)
                    )
                    reality["pr_head_branch_exists"] = pr_head_exists
                    if (
                        branch
                        and reality["branch_exists"] is False
                        and str(pr_record.get("state") or "").strip().upper() == "OPEN"
                        and pr_head_ref
                        and pr_head_ref != branch
                        and pr_head_exists is True
                        and task_reality._pull_request_head_is_same_repository(pr_record)
                    ):
                        reality["pr_head_branch_usable"] = worker_workspace.branch_name_is_usable(
                            pr_head_ref, deadline=card_adopt_end
                        )
                    else:
                        reality["pr_head_branch_usable"] = False
            return reality

        for _attempt in range(INITIAL_EXECUTION_READS + 2):
            changed_since = [task_id for task_id in now if not at_last.holds(task_id, end)]
            if not changed_since:
                break
            for index, task_id in enumerate(changed_since):
                recheck_one(task_id, _share_end(end, len(changed_since) - index))
        results = task_reality.reconcile_tasks(tasks, probe=probe)
    if not results:
        return False

    changed = False
    for result in results:
        task_id = str(result.get("task_id") or "")
        for applied in result.get("applied") or []:
            changed = True
            write_activity_log(
                config,
                {
                    "type": "task_reality_repaired",
                    "task_id": task_id,
                    "message": (
                        f"Repaired `{applied.get('field')}` on {task_id}: {applied.get('detail')}."
                    ),
                },
            )
        summary = str(result.get("summary") or "")
        if not summary:
            continue
        task = next((t for t in tasks if str(t.get(task_id_field)) == task_id), None)
        if task is None or task.get("next") == summary:
            continue
        task["next"] = summary
        changed = True
        write_activity_log(
            config,
            {"type": "task_reality_unresolved", "task_id": task_id, "message": summary},
        )

    if changed:
        commit_canonical_task_transition(config, status)
    return changed


def approved_pr_change_scope(pr_number: int) -> str | None:
    """Classify a PR as ``development_tooling`` or ``product_or_mixed``.

    The classifier is fail-closed: anything outside the checked-in tooling
    manifest counts as product, so an unreadable diff yields None and the
    caller must not take the direct-merge path. A PR that changes no file at
    all is readable, not unknown, and classifies as product - which routes it
    through the merge queue rather than an admin bypass.
    """
    import sys
    from pathlib import Path

    paths = _pr_changed_paths(pr_number)
    if paths is None:
        return None
    governance = Path(__file__).resolve().parents[1] / "delivery_toolchain" / "governance"
    if str(governance) not in sys.path:
        sys.path.insert(0, str(governance))
    try:
        from classify_change_review_scope import classify_paths, load_manifest
    except ImportError:
        return None
    try:
        return str(classify_paths(paths, load_manifest()).get("scope") or "") or None
    except (OSError, ValueError, KeyError):
        return None


def _is_repository_slug(value: str | None) -> bool:
    """Whether a value is the `owner/name` GitHub slug `gh --repo` accepts."""
    owner, sep, name = str(value or "").strip().partition("/")
    return bool(sep and owner and name and "/" not in name)


def _task_repository_slug(config: dict[str, Any], task: dict[str, Any]) -> str:
    """The task's repository as an `owner/name` slug, or "" when unresolvable.

    Routing used to rely on the supervisor's cwd, which silently answered for
    ODay Plus whatever repository the task belonged to. Declaring the repository
    on the task fixed that, but the declared value was then handed to
    `gh --repo` verbatim -- and `task.repository` is a *registry name*, not a
    slug. `pantheon` is the registry id of this very checkout (see
    `multi_repo_registry.LEGACY_SELF_REPO_ID`), written into task records going
    back months, so an approved PR carrying it was routed with `--repo pantheon`;
    `gh` rejects that, and the PR was reported `merge_route_blocked` every tick
    and never enqueued.

    The registry already owns name -> slug for ids, aliases and display names,
    so this asks it rather than growing a second spelling here. A repository the
    registry does not carry can still be addressed directly, as long as it was
    written as `owner/name` in the first place.
    """
    declared = str((task or {}).get("repository") or "").strip()
    try:
        from multi_repo_registry import (
            matching_repo_id,
            repository_slug,
            resolve_task_repository,
        )
    except ImportError:
        return declared if _is_repository_slug(declared) else ""

    if declared:
        try:
            resolved = repository_slug(config, matching_repo_id(config, declared))
        except Exception:
            resolved = None
        if _is_repository_slug(resolved):
            return str(resolved).strip()
        # Unknown to the registry, or registered without a slug. Only a value
        # that already is a slug can be routed; anything else names a repository
        # `gh` has no way to reach, and the caller must say so rather than guess.
        return declared if _is_repository_slug(declared) else ""

    # Nothing declared: the registry's artifact-prefix fallback is the one place
    # allowed to infer this, and it answers with the configured slug.
    try:
        binding = resolve_task_repository(config, task)
    except Exception:
        return ""
    slug = str(binding.slug or "").strip()
    return slug if _is_repository_slug(slug) else ""


_MERGE_QUEUE_BY_REPO: dict[str, bool] = {}


def repository_has_merge_queue(slug: str | None, base: str) -> bool | None:
    """Does `base` in this repository have a merge queue? None when unreadable.

    Routing was written against ODay Plus, whose `dev` requires a queue, and
    assumed every repository looked the same. `oday-data-platform` is private on
    a plan without branch protection -- the protection API answers 403 -- so it
    has no queue at all, and a bare `gh pr merge` there enqueues nothing. Four
    reviewed, CI-green PRs sat until they were reported `stalled` and merged by
    hand, and every DPF task that reached review_approved would have repeated it.

    Cached per repository for the process: a queue is not created or removed
    between ticks, and the alternative is a GraphQL round trip per PR per tick.
    """
    import json as _json

    from github_bus import GitHubBusError, GitHubBusOffline, run_gh

    slug = str(slug or "").strip()
    if not slug or "/" not in slug:
        return None
    if slug in _MERGE_QUEUE_BY_REPO:
        return _MERGE_QUEUE_BY_REPO[slug]
    owner, _, name = slug.partition("/")
    query = (
        f"{{repository(owner:{_json.dumps(owner)},name:{_json.dumps(name)})"
        f"{{mergeQueue(branch:{_json.dumps(base)}){{id}}}}}}"
    )
    try:
        proc = run_gh(["api", "graphql", "-f", f"query={query}"])
    except (GitHubBusError, GitHubBusOffline):
        return None
    try:
        payload = _json.loads(proc.stdout or "{}")
    except ValueError:
        return None
    repo = ((payload.get("data") or {}).get("repository")) or {}
    if "mergeQueue" not in repo:
        return None
    present = repo.get("mergeQueue") is not None
    _MERGE_QUEUE_BY_REPO[slug] = present
    return present


def _merge_route_attempts(record: dict[str, Any]) -> int:
    """Admissions issued for a record's head. Legacy records without the field
    were written by an issued enqueue, so they count as one; an observation-only
    record (an armed or queued PR this route never had to touch) carries 0."""
    try:
        return max(0, int(record.get("attempts", 1)))
    except (TypeError, ValueError):
        return 1


def _task_dependencies_done(
    config: dict[str, Any],
    status: dict[str, Any] | None,
    task: dict[str, Any],
    task_map: dict[str, dict[str, Any]] | None = None,
) -> bool:
    """The one dependency gate every review, CI-return and merge lane asks.

    Reads only the task's declared `depends_on` through `dependencies_satisfied`
    with the configured `dependency_done_statuses`; a task declaring nothing is
    satisfied. A status that cannot be indexed answers False, never "ready".
    """
    if not task.get("depends_on"):
        return True
    if task_map is None:
        try:
            if status is None:
                status = load_status(config)
            task_map = task_index_from_status(config, status)
        except Exception:
            return False
    done_statuses = normalized_status_set(
        ready_dispatch_settings(config).get("dependency_done_statuses"), ["done"]
    )
    return bool(dependencies_satisfied(task, task_map, done_statuses))


#: Set to the approved head a stalled merge route returned to its owner after
#: GitHub removed it from the queue on failed checks. That head is never
#: admitted again: it has spent its MERGE_ROUTE_MAX_ATTEMPTS, and a re-approval
#: of the same commit would otherwise start a fresh count for the old version.
MERGE_QUEUE_FAILED_CHECKS_RETURN_HEAD_FIELD = "merge_queue_failed_checks_return_head"

_GIT_SHA_RE = re.compile(r"[0-9a-f]{40}|[0-9a-f]{64}")


def _merge_queue_failed_checks_removal(
    config: dict[str, Any],
    task: dict[str, Any],
    repo: str,
    pr_number: int,
    pr: dict[str, Any],
    queue: dict[str, Any] | None,
    approved_head: str,
    previous: dict[str, Any],
) -> dict[str, str] | None:
    """Proof that GitHub removed exactly this reviewed head on failed checks.

    The task must first be bound to this PR on `repo`: the one
    task->repository rule (`merge_group_task_repository_verdict`) must answer
    `proven`, so a submission or task PR URL naming another repository or PR
    refutes it. The PR number recorded on the merge route and on the review
    submission, and the submission's branch, base and SHA, must each equal
    what the readback `pr` shows for this admission - a field that is missing
    is not a match.

    `queue` is the GraphQL node `pr_merge_admission` already bound to that
    same PR number, head, base and source branch. Its newest merge queue
    timeline item (added or removed) must be a removal recorded no earlier
    than this head's latest admission, for reason `failed_checks`, and its
    group commit must carry `approved_head` as a non-base parent
    (`merge_group_incorporates_head`). Anything missing, conflicting, older,
    differently worded, unreadable or offline is None: no proof, nothing
    returned.
    """
    from github_bus import GitHubBusError, GitHubBusOffline
    from github_reconciliation import (
        LEGACY_CAUSE_PROVEN,
        merge_group_incorporates_head,
        merge_group_task_repository_verdict,
    )

    if not isinstance(queue, dict) or queue.get("number") != pr_number:
        return None
    try:
        verdict, _reason = merge_group_task_repository_verdict(config, task, repo, pr_number)
    except Exception:
        return None
    if verdict != LEGACY_CAUSE_PROVEN:
        return None
    head = approved_head.strip().lower()
    if str(previous.get("head") or "").strip().lower() != head:
        return None
    submission = task.get("review_submission")
    if not isinstance(submission, dict):
        return None
    for recorded in (previous.get("pr_number"), submission.get("pr_number")):
        if isinstance(recorded, bool):
            return None
        try:
            if int(recorded) != pr_number:
                return None
        except (TypeError, ValueError):
            return None
    pr_branch = str(pr.get("headRefName") or "").strip()
    pr_base = str(pr.get("baseRefName") or "").strip()
    if (
        not pr_branch
        or not pr_base
        or str(submission.get("branch") or "").strip() != pr_branch
        or str(submission.get("base_branch") or "").strip() != pr_base
        or str(submission.get("remote_sha") or "").strip().lower() != head
        or str(pr.get("headRefOid") or "").strip().lower() != head
    ):
        return None
    timeline = queue.get("timelineItems")
    nodes = timeline.get("nodes") if isinstance(timeline, dict) else None
    if not isinstance(nodes, list) or len(nodes) != 1 or not isinstance(nodes[0], dict):
        return None
    removal = nodes[0]
    if removal.get("__typename") != "RemovedFromMergeQueueEvent":
        return None
    reason = removal.get("reason")
    if not isinstance(reason, str) or reason.strip().lower() != "failed_checks":
        return None
    removed_at = parse_runtime_timestamp(str(removal.get("createdAt") or "") or None)
    routed_at = parse_runtime_timestamp(str(previous.get("at") or "") or None)
    if removed_at is None or routed_at is None or removed_at < routed_at:
        return None
    group = removal.get("beforeCommit")
    group_sha = str(group.get("oid") or "").strip().lower() if isinstance(group, dict) else ""
    if not _GIT_SHA_RE.fullmatch(group_sha):
        return None
    try:
        if merge_group_incorporates_head(repo, group_sha, approved_head) is not True:
            return None
    except (GitHubBusError, GitHubBusOffline):
        return None
    return {
        "removed_at": removed_at.isoformat(),
        "group_sha": group_sha,
        "detail": (
            f"GitHub removed it from the merge queue at {removed_at.isoformat()} for "
            f"failed checks on merge group {group_sha[:12]} "
            f"(https://github.com/{repo}/actions?query=event%3Amerge_group+sha%3A{group_sha})"
        ),
    }


@_entrypoint
def route_approved_pr_to_merge(
    config: dict[str, Any],
    task: dict[str, Any],
    *,
    ci_status: str = "success",
    reserve: Any = None,
) -> tuple[str, str]:
    """Admit a reviewed PR to merge: the one owner of the enqueue/arming mutation.

    The merge queue only ever contains what was explicitly enqueued, so a green
    PR that nobody enqueues waits forever. Nothing here decides policy: an
    earlier version branched on change scope and took `--admin` for development
    tooling; the ruleset rejects that outright, and every tooling PR failed once
    per tick until it was removed. Branch protection and required checks
    (`task-review-gate` included) still decide when anything merges.

    The GitHub bus used to arm the same PRs a second time from its own poll,
    with `gh pr merge --auto --merge` and no counter. Its base/branch guards,
    its same-PR readback and its no-queue auto-merge all live here now, on the
    one path that keeps `task.merge_route` under the canonical revision CAS.

    Before any mutation the PR is read back, bound to the task's repository,
    and must be OPEN, on the task's base, from a branch naming the task, and at
    exactly `approved_head` - a moved head is new, unreviewed work. A PR GitHub
    already reports armed or queued is not touched again; an unreadable answer
    is `unknown`, never "not queued".

    `reserve`, when given, persists the incremented attempt record before the
    mutation is issued and returns whether that canonical write committed and
    the reloaded status still holds the task for admission. A rejected
    reservation issues nothing (`deferred`), so a CAS conflict can never turn
    into an admission the counter does not know about. A committed one is
    checked again against the reloaded task, which a reopen or a new approval
    recorded between the write and the reload may have changed: unless it is
    still this task, repository, PR, base and approved head carrying this
    reservation, nothing is issued and nothing stale is written back.

    Returns ``(route, detail)`` where route is ``queued`` / ``armed`` /
    ``merged`` (GitHub confirmed it), ``unconfirmed`` (issued, readback did not
    confirm), ``waiting`` (recently routed, or nothing to do), ``unknown``
    (PR unreadable), ``deferred`` (reservation rejected), ``stalled``
    (admitted repeatedly and still not merged), ``ejected`` or ``blocked``.
    """
    from github_bus import (
        AUTO_MERGE_BLOCKING_MERGE_STATES,
        IMMEDIATELY_MERGEABLE_STATES,
        GitHubBusError,
        GitHubBusOffline,
        issue_pr_merge_admission,
        pr_merge_admission,
        read_pr_merge_admission,
        task_id_matches_branch,
        task_pr_base_branch,
    )

    try:
        pr_number = int(task.get("pr_number") or 0)
    except (TypeError, ValueError):
        pr_number = 0
    if pr_number <= 0:
        return "waiting", "no PR number recorded"

    approved_head = str(task.get("approved_head") or "").strip()
    if not approved_head:
        return "waiting", "no approved head recorded"
    task_id = str(task.get("id") or "").strip()
    previous = task.get(MERGE_ROUTE_FIELD)
    same_head = isinstance(previous, dict) and str(previous.get("head") or "") == approved_head
    returned_head = str(task.get(MERGE_QUEUE_FAILED_CHECKS_RETURN_HEAD_FIELD) or "").strip().lower()
    if returned_head and returned_head == approved_head.lower():
        # This head already spent its admissions and went back to its owner on
        # failed merge-queue checks. Re-approving the same commit does not
        # buy it another count; only a new head, its CI and a new review do.
        return "stalled", (
            f"approved head {approved_head[:12]} was already returned to its owner after "
            "failing merge queue checks; a new head with its own CI and review is required"
        )

    slug = _task_repository_slug(config, task)
    declared_repository = str(task.get("repository") or "").strip()
    if declared_repository and not slug:
        # Falling through without `--repo` routes against the supervisor's own
        # checkout, which is the wrong-repository merge this path exists to
        # prevent. A declaration the registry cannot place is reported, not
        # guessed at.
        return "blocked", (
            f"declared repository {declared_repository!r} does not resolve to an "
            "owner/name slug in the repository registry"
        )
    if not slug:
        return "blocked", (
            "the task's repository does not resolve to an owner/name slug, so the PR "
            "cannot be read back or admitted against a known repository"
        )
    base = str(task.get("base_branch") or "").strip() or task_pr_base_branch(config)

    try:
        pr = read_pr_merge_admission(slug, pr_number)
        if pr is None:
            return "unknown", f"PR #{pr_number} could not be read back; nothing was issued"
        pr_state = str(pr.get("state") or "").upper()
        if pr_state == "MERGED":
            return "merged", f"PR #{pr_number} is already merged"
        if pr_state != "OPEN":
            return "blocked", f"PR #{pr_number} is {pr_state.lower() or 'in an unknown state'}, not open"
        pr_base = str(pr.get("baseRefName") or "")
        if pr_base != base:
            return "blocked", f"PR #{pr_number} targets `{pr_base}`, not the task base `{base}`"
        pr_branch = str(pr.get("headRefName") or "")
        if task_id and not task_id_matches_branch(task_id, pr_branch):
            return "blocked", f"PR #{pr_number} is open from `{pr_branch}`, which does not name {task_id}"
        pr_head = str(pr.get("headRefOid") or "").strip().lower()
        if not pr_head:
            return "unknown", f"PR #{pr_number} readback carried no head commit; nothing was issued"
        if pr_head != approved_head.lower():
            # Not the head the reviewer approved: whatever is there now needs its
            # own review, and admitting it would merge unreviewed work.
            return "blocked", (
                f"PR #{pr_number} head {pr_head[:12]} is not the approved head "
                f"{approved_head[:12]}; the new head needs its own review"
            )
        admission, queue = pr_merge_admission(slug, pr_number, pr)
    except GitHubBusOffline:
        # Kept free of the exception text: the explanation is written to the
        # task only when it changes, and a varying error string would rewrite
        # canonical status on every tick of an outage.
        return "unknown", f"PR #{pr_number} readback is offline; nothing was issued"
    except GitHubBusError:
        return "unknown", f"PR #{pr_number} readback failed; nothing was issued"

    if admission == "merged":
        return "merged", f"PR #{pr_number} is already merged"
    if admission == "unknown":
        return "unknown", (
            f"merge queue enrollment of PR #{pr_number} could not be read; "
            "not treated as unqueued and nothing was issued"
        )
    if admission in {"armed", "queued"}:
        # Already in GitHub's hands for this exact head: never re-issued. The
        # observation is recorded so the window and cap see it, but it is not
        # an attempt.
        if same_head:
            if previous.get("route") != admission:
                task[MERGE_ROUTE_FIELD] = {**previous, "route": admission}
        else:
            task[MERGE_ROUTE_FIELD] = {
                "head": approved_head,
                "route": admission,
                "pr_number": pr_number,
                "at": utc_now(),
                "attempts": 0,
            }
        return admission, f"GitHub reports PR #{pr_number} {admission}"

    if str(pr.get("mergeStateStatus") or "").upper() in AUTO_MERGE_BLOCKING_MERGE_STATES:
        if same_head:
            # Routed for this head and now conflicting: an earlier PR merged
            # first and the queue dropped this one, and it does not put it back.
            # Only the owner can advance the base.
            return "ejected", "conflicts with base after an earlier merge"
        return "blocked", f"PR #{pr_number} conflicts with `{base}`; the owner must advance the base"

    attempts = _merge_route_attempts(previous) if same_head else 0
    if same_head:
        # The record is evidence that an admission was issued, not that the PR
        # is in the queue - the readback above just said it is not. On
        # 2026-08-19 four reviewed, CI-green PRs each carried `route: queued`
        # while the dev queue was empty and sat for hours. So trust the record
        # for a window and then try again, but bounded: past
        # MERGE_ROUTE_MAX_ATTEMPTS the admission is demonstrably not the
        # missing step and the caller reports that instead of issuing another.
        if attempts >= MERGE_ROUTE_MAX_ATTEMPTS:
            detail = f"enqueued {attempts} times for this reviewed head without merging"
            # Still terminal: nothing is issued. When GitHub's own readback
            # proves the last admission of this exact head was removed for
            # failed checks, the caller may hand it back to its owner instead
            # of leaving it parked; otherwise it stays `stalled`.
            removal = _merge_queue_failed_checks_removal(
                config, task, slug, pr_number, pr, queue, approved_head, previous
            )
            if removal is not None:
                return "failed_checks", f"{detail}; {removal['detail']}"
            return "stalled", detail
        routed_at = parse_runtime_timestamp(str(previous.get("at") or "") or None)
        if (
            routed_at is not None
            and (datetime.now(UTC) - routed_at).total_seconds() < MERGE_ROUTE_RETRY_AFTER_SECONDS
        ):
            return "waiting", str(previous.get("route") or "already routed")

    # A repository without a merge queue whose checks have passed and whose PR
    # GitHub reports immediately mergeable is merged directly (`--merge`, never
    # `--admin`); everything else goes through the single `--auto --merge`
    # admission, which GitHub treats as an enqueue on a queue-protected base
    # and as protected auto-merge without one. Green checks alone do not make
    # a protected PR mergeable: BLOCKED (a required review or other rule),
    # BEHIND (strict up-to-date) and a draft are armed, so GitHub merges them
    # once protection is satisfied, rather than refusing a bare merge every
    # tick. A queue answer of None (unreadable) takes the auto path too: a
    # direct merge on a queue-protected repository would be the bypass this
    # routing exists to avoid.
    direct = (
        ci_status == "success"
        and not pr.get("isDraft")
        and str(pr.get("mergeStateStatus") or "").upper() in IMMEDIATELY_MERGEABLE_STATES
        and repository_has_merge_queue(slug, base) is False
    )

    # Recorded for the audit trail only. Classification must never gate the
    # admission: an unreadable diff is a reason to say so, not to strand a
    # reviewed PR that the queue would have accepted.
    scope = approved_pr_change_scope(pr_number) or "unknown"
    reservation = {
        "head": approved_head,
        "scope": scope,
        "route": "issuing",
        "pr_number": pr_number,
        "at": utc_now(),
        "attempts": attempts + 1,
    }
    task[MERGE_ROUTE_FIELD] = reservation
    if reserve is not None:
        if not reserve():
            return "deferred", (
                "canonical merge_route reservation was not committed, or the reloaded "
                "status no longer holds this task for admission; nothing was issued"
            )
        # A committed write is not yet permission: the canonical writer syncs
        # and reloads after releasing its lock, so a reviewer reopen, a newly
        # approved head or a retargeted PR recorded in between is what `task`
        # now holds. Only the exact task, repository, PR, base and approved
        # head this reservation was made for, still carrying the reservation,
        # is admitted; anything else is left as recorded and nothing is issued.
        try:
            held_pr = int(task.get("pr_number") or 0)
        except (TypeError, ValueError):
            held_pr = 0
        if (
            task.get(MERGE_ROUTE_FIELD) != reservation
            or str(task.get("id") or "").strip() != task_id
            or str(task.get("approved_head") or "").strip() != approved_head
            or held_pr != pr_number
            or _task_repository_slug(config, task) != slug
            or (str(task.get("base_branch") or "").strip() or task_pr_base_branch(config)) != base
        ):
            return "deferred", (
                "canonical status changed after the merge_route reservation committed; "
                "the reloaded task no longer authorizes this admission and nothing was issued"
            )

    try:
        # Read back bound to the PR checked above: a readback whose head, base
        # or branch moved since is another PR's outcome, never this approved
        # head's. A failed mutation is read back too, because a nonzero exit
        # does not prove GitHub applied nothing.
        result, _info = issue_pr_merge_admission(slug, pr_number, pr, direct=direct)
    except GitHubBusOffline as exc:
        # The command may or may not have reached GitHub. Keep the attempt.
        task[MERGE_ROUTE_FIELD] = {**reservation, "route": "unconfirmed"}
        return "unconfirmed", f"GitHub went offline during admission ({exc})"
    except GitHubBusError as exc:
        # A definite refusal: GitHub rejected the mutation and the readback
        # shows it holds nothing for this PR, or the undraft before it failed
        # so nothing was issued. The attempt is not spent and the next tick may
        # retry once the reason is resolved. An error whose outcome the
        # readback could not settle never reaches here; it is `unconfirmed`
        # and keeps its counted reservation.
        if isinstance(previous, dict):
            task[MERGE_ROUTE_FIELD] = previous
        else:
            task.pop(MERGE_ROUTE_FIELD, None)
        return "blocked", str(exc)

    task[MERGE_ROUTE_FIELD] = {**reservation, "route": result}
    if config and (config.get("paths") or {}).get("activity_log"):
        how = "merged directly" if direct else "admitted with --auto --merge"
        write_activity_log(
            config,
            {
                "type": "merge_route_applied",
                "task_id": task_id,
                "message": (
                    f"PR #{pr_number} {how}; GitHub readback: {result} "
                    f"(scope {scope}; attempt {attempts + 1})."
                ),
            },
        )
    return result, f"scope={scope}"


def _stalled_route_may_return_to_owner(
    config: dict[str, Any],
    status: dict[str, Any],
    task: dict[str, Any],
    busy_task_ids: set[str] | None,
) -> bool:
    """Whether a proven failed-checks stall may go back to its owner now.

    Fails closed: the caller must have said which tasks are busy, and the task
    must carry complete review provenance for exactly its approved head and PR,
    a reviewer the one independence rule (`review_source_block_reason`) admits
    for that head, no live worker or helper lease, no Human gate or freeze, and
    no unfinished dependency.
    """
    if busy_task_ids is None:
        return False
    task_id = str(task.get("id") or "").strip()
    if not task_id or task_id in busy_task_ids:
        return False
    if (
        task_is_human_gate(task)
        or bool(task.get("non_dispatchable"))
        or is_human_gate_agent(task.get("owner"))
        or _supervisor_module().task_has_unresolved_decision_obligation(
            config, task, status=status
        )
    ):
        return False
    if helper_claim_is_live(task.get("helper_execution_lease")):
        return False
    owner = str(task.get("owner") or "").strip()
    reviewer = str(task.get("reviewer") or "").strip()
    if not owner or not reviewer or owner == reviewer:
        return False
    if not review_submission_is_complete(config, task):
        return False
    submission = task.get("review_submission") or {}
    approved_head = str(task.get("approved_head") or "").strip().lower()
    if str(submission.get("remote_sha") or "").strip().lower() != approved_head:
        return False
    try:
        if int(submission.get("pr_number") or 0) != int(task.get("pr_number") or 0):
            return False
    except (TypeError, ValueError):
        return False
    try:
        if review_source_block_reason(config, task, reviewer, approved_head) is not None:
            return False
    except Exception:
        return False
    return _task_dependencies_done(config, status, task)


def advance_approved_prs_to_merge(
    config: dict[str, Any],
    status: dict[str, Any],
    finalize_statuses: set[str],
    *,
    busy_task_ids: set[str] | None = None,
) -> bool | None:
    """Route every reviewed PR onto its merge path - the only caller that does.

    This deliberately runs outside the per-agent dispatch loop.  That loop skips
    any owner already at worker capacity, and owners reach the cap precisely
    because approved-but-unmerged work accumulates against them, so routing from
    inside it deadlocks: the PRs cannot be merged because the owner is full, and
    the owner stays full because the PRs are never merged.  Routing issues a
    `gh` call rather than starting a worker, so it needs no slot.

    CI-green PRs are always routed. A PR whose checks are still running is
    routed only when `branch_workflow.task_pr.auto_merge` asks for it, and then
    only armed (`--auto`), so GitHub still waits for every required check.

    A changed `merge_route` is persisted on its own account, not only when the
    `next` text changes: the record is the retry window and attempt cap, and a
    counter that rode along with an unchanged explanation would be lost.

    A task whose declared dependencies are not done is not admitted at all: it
    is neither enqueued nor counted, and is routed on a later tick once they
    are. `busy_task_ids` names tasks a worker is executing or about to; only a
    caller that supplies it can authorize a stalled route's return to its owner.
    """
    from github_bus import task_pr_auto_merge_enabled

    schema = config.get("schema", {})
    tasks_path = schema.get("tasks_path", "tasks")
    task_id_field = schema.get("task_id_field", "id")
    arm_pending = task_pr_auto_merge_enabled(config)

    changed = False
    advisory_changed = False
    reload_failed = False
    reserved = False
    processed_ids: set[str] = set()

    def reserve() -> bool:
        # The attempt is committed before the mutation goes out. A rejected or
        # unconfirmed commit reloads canonical status, which drops the
        # reservation from memory, so the caller issues nothing.
        nonlocal reload_failed, reserved
        if commit_canonical_task_transition(config, status):
            reserved = True
            # The commit reloaded canonical status into `status` in place. A
            # task that has since left the list or its approved state is no
            # longer this route's to admit, whatever its stale copy still says.
            return (
                any(t is task for t in status.get(tasks_path, []))
                and str(task.get("status") or "").lower() in finalize_statuses
                and not _supervisor_module().task_has_unresolved_decision_obligation(
                    config, task, status=status
                )
            )
        try:
            fresh = load_status(config)
        except Exception:
            reload_failed = True
            return False
        if not isinstance(fresh, dict) or tasks_path not in fresh:
            reload_failed = True
            return False
        sync_status_snapshot_dict(config, status, fresh)
        return False

    while True:
        tasks = [t for t in status.get(tasks_path, []) if isinstance(t, dict) and t.get(task_id_field)]
        unprocessed = [t for t in tasks if str(t.get(task_id_field)) not in processed_ids]
        if not unprocessed:
            break
        task = unprocessed[0]
        task_id = str(task.get(task_id_field) or "")
        processed_ids.add(task_id)

        if str(task.get("status") or "").lower() not in finalize_statuses:
            continue
        if not str(task.get("approved_head") or "").strip():
            continue
        if not _task_dependencies_done(config, status, task):
            continue
        if _supervisor_module().task_has_unresolved_decision_obligation(
            config, task, status=status
        ):
            continue
        try:
            pr_status, ci_status = runtime_ai_status.task_pr_ci_status(task_id, task=task)
        except Exception:
            continue
        if str(pr_status or "").strip().upper() == "MERGED":
            continue
        if ci_status != "success" and not (ci_status == "pending" and arm_pending):
            continue

        before = task.get(MERGE_ROUTE_FIELD)
        before = dict(before) if isinstance(before, dict) else before
        reserved = False
        route, detail = route_approved_pr_to_merge(
            config, task, ci_status=ci_status, reserve=reserve
        )
        if reload_failed:
            return None
        if route == "deferred":
            # Status was reloaded from canonical; this task is re-evaluated on
            # the next tick from what is actually recorded.
            continue
        if reserved or task.get(MERGE_ROUTE_FIELD) != before:
            # After a committed reservation the outcome differs from what is on
            # disk even when it equals `before` (a refused admission restores
            # the previous record), so it is always written back.
            advisory_changed = True
        checks = "is CI-green" if ci_status == "success" else "has required checks pending"
        msg = ""
        log_type = ""
        if route == "failed_checks":
            approved_head = str(task.get("approved_head") or "").strip().lower()
            if _stalled_route_may_return_to_owner(config, status, task, busy_task_ids):
                previous_marker = task.get(
                    MERGE_QUEUE_FAILED_CHECKS_RETURN_HEAD_FIELD, _MARKER_UNSET
                )
                # Written in the same canonical commit as the transition, so the
                # head can never be returned twice or re-admitted for a fifth try.
                task[MERGE_QUEUE_FAILED_CHECKS_RETURN_HEAD_FIELD] = approved_head
                if requeue_task_for_ci_repair(
                    config,
                    status,
                    task,
                    message=(
                        f"PR for task {task_id} {detail}. Returned to owner: the approved "
                        "head will not be enqueued again; repair the failing checks on a "
                        "new head, let its CI run and resubmit via task_finalize.sh for "
                        "an independent review. If the failure has a confirmed cause shared "
                        "with other work, bind it to the real task that fixes it with "
                        "`set_dependencies <task-id> <existing deps>,<fixing task> <message>` "
                        "(keeping the existing list) instead of retrying; a text blocker "
                        "does not replace the dependency."
                    ),
                    clear_approval=True,
                ):
                    changed = True
                    advisory_changed = False
                    continue
                if previous_marker is _MARKER_UNSET:
                    task.pop(MERGE_QUEUE_FAILED_CHECKS_RETURN_HEAD_FIELD, None)
                else:
                    task[MERGE_QUEUE_FAILED_CHECKS_RETURN_HEAD_FIELD] = previous_marker
                # Same as a failed ejection requeue: the CAS may have committed
                # before its sync failed, so nothing more is routed from this
                # snapshot and the advisory write is not retried.
                try:
                    fresh = load_status(config)
                except Exception:
                    return None
                if not isinstance(fresh, dict) or tasks_path not in fresh:
                    return None
                sync_status_snapshot_dict(config, status, fresh)
                advisory_changed = False
                continue
            # Proven, but not returnable now (a live worker, a gate, missing
            # review provenance): it stays exactly as terminal as `stalled`.
            route = "stalled"
        if route == "queued":
            msg = (
                f"PR for task {task_id} was enqueued in the dev merge queue ({detail}); "
                "approved branch head remains immutable until the queue merges it."
            )
        elif route == "armed":
            msg = (
                f"PR for task {task_id} has auto-merge armed ({detail}); GitHub admits it "
                "once required checks pass, and the approved branch head remains immutable."
            )
        elif route == "unconfirmed":
            msg = (
                f"PR for task {task_id} {checks}; a merge admission was issued but GitHub's "
                f"readback did not confirm it ({detail}). The attempt is counted and retried "
                "after the routing window."
            )
            log_type = "merge_route_unconfirmed"
        elif route == "unknown":
            msg = (
                f"PR for task {task_id} {checks} but its merge admission could not be read "
                f"back ({detail}); it is not treated as unqueued and nothing was issued."
            )
        elif route == "blocked":
            # Reported here rather than left silent: a PR GitHub refuses to
            # enqueue is parked indefinitely, and the operator needs the reason.
            msg = (
                f"PR for task {task_id} {checks} but could not be routed to a merge path "
                f"({detail}); finalize dispatch is deferred until that resolves."
            )
            log_type = "merge_route_blocked"
        elif route == "stalled":
            # Terminal until the head changes: the admission has been issued
            # repeatedly and the PR has still not merged, so whatever is missing
            # is not another `gh pr merge`. Same shape as an escalated worktree
            # lease - stop, and say so where an owner looks.
            msg = (
                f"PR for task {task_id} {checks} but has not merged after being enqueued "
                f"repeatedly ({detail}); enqueueing again will not resolve it and an owner "
                "must look at the merge queue."
            )
            log_type = "merge_route_stalled"
        elif route == "waiting" and ci_status == "success":
            # Nothing to route - recently admitted, or no PR to admit. This lane
            # still owns the explanation, because the finalize lane below
            # deliberately no longer re-routes and so has nothing to say. While
            # checks are still running there is nothing new to explain.
            msg = (
                f"PR for task {task_id} {checks} and awaiting merge queue; "
                "approved branch head remains immutable and finalize dispatch is deferred."
            )
        elif route == "ejected":
            # The queue dropped it and will not retry on its own.  Advancing the
            # base rewrites the reviewed head, so this has to go back to the
            # owner and be reviewed again rather than silently re-enqueued.
            if requeue_task_for_ci_repair(
                config,
                status,
                task,
                message=(
                    f"PR for task {task_id} was ejected from the merge queue ({detail}); "
                    "owner must advance the base and resubmit for review."
                ),
                clear_approval=True,
            ):
                changed = True
                advisory_changed = False
            else:
                # A failed mandatory requeue may already have committed a CAS
                # before sync or its reload failed. Do not route from that old
                # snapshot, and do not retry the mandatory write as advisory.
                try:
                    fresh = load_status(config)
                except Exception:
                    return None
                if not isinstance(fresh, dict) or tasks_path not in fresh:
                    return None
                sync_status_snapshot_dict(config, status, fresh)
                advisory_changed = False
            continue

        if not msg or task.get("next") == msg:
            continue
        task["next"] = msg
        advisory_changed = True
        if log_type:
            write_activity_log(
                config,
                {"type": log_type, "task_id": task_id, "message": msg},
            )

    if advisory_changed:
        if not _commit_advisory_status_transition(config, status):
            return None
        changed = True
    return changed


@_entrypoint
def recover_conflicted_review_prs(
    config: dict[str, Any],
    status: dict[str, Any],
    review_statuses: set[str],
    *,
    busy_task_ids: set[str],
) -> bool:
    """Return a review whose PR GitHub will never check back to its owner.

    A PR that conflicts with its base has no merge commit, so no workflow ever
    starts on that head: check-runs, check-suites and Actions runs are all zero
    and `task_pr_ci_status` answers `none` indefinitely. Reviewer dispatch
    requires terminal CI success on the exact submitted head, so the task waits
    for a check that cannot arrive. #1170 sat that way at head 847d4984.

    The queue-ejection repair is this same failure one step later in the lane
    and only accepts `review_approved`, so nothing covered a review. This runs
    in the reconciliation stage rather than the per-agent loop, because the task
    is waiting on the reviewer's slot and must not be gated by it.

    Only the owner can advance a base, and a wrong recovery discards a real
    review, so this repairs only what GitHub states outright: an OPEN PR at
    exactly the submitted head, called conflicting, with no check on that head.
    Anything unreadable, drifting, pending, or already closed keeps waiting.
    """
    changed = False
    processed_ids: set[str] = set()
    while True:
        tasks = [t for t in status.get("tasks", []) or [] if isinstance(t, dict) and t.get("id")]
        unprocessed = [t for t in tasks if str(t.get("id")) not in processed_ids]
        if not unprocessed:
            break
        task = unprocessed[0]
        task_id = str(task.get("id") or "").strip()
        processed_ids.add(task_id)
        if not task_id or task_id in busy_task_ids:
            continue
        if str(task.get("status") or "").strip().lower() not in review_statuses:
            continue
        # Human gates and non-dispatchable tasks are never handed to an owner by
        # the control plane; the transition refuses them too, but asking GitHub
        # about them first would be a probe with no reachable outcome.
        if (
            task_is_human_gate(task)
            or bool(task.get("non_dispatchable"))
            or is_human_gate_agent(task.get("owner"))
            or _supervisor_module().task_has_unresolved_decision_obligation(
                config, task, status=status
            )
        ):
            continue
        # An approved or queued head is frozen, and a live helper lease means
        # someone already holds this branch.
        if task.get("approved_head") or task.get("merge_route") is not None:
            continue
        if helper_claim_is_live(task.get("helper_execution_lease")):
            continue
        # A review with no verified remote PR belongs to
        # `repair_unsubmitted_review_tasks`; without that provenance there is no
        # PR number or submitted head worth asking GitHub about.
        if not review_submission_is_complete(config, task):
            continue
        submission = task.get("review_submission") or {}
        submitted_sha = str(submission.get("remote_sha") or "").strip().lower()
        try:
            pr_number = int(submission.get("pr_number") or 0)
        except (TypeError, ValueError):
            continue
        if pr_number <= 0 or not submitted_sha:
            continue
        # One recovery per head. Repeated polls and supervisor restarts see the
        # marker the transition's own commit persisted; an owner who resubmits
        # the identical conflicting head is not bounced a second time.
        if str(task.get(REVIEW_CONFLICT_RECOVERY_HEAD_FIELD) or "").strip().lower() == submitted_sha:
            continue
        slug = _task_repository_slug(config, task)
        if not slug:
            continue

        # Cheapest disqualifier first, and through the canonical CI reader so
        # there is one spelling of "what is CI saying". Any answer other than
        # "GitHub has run nothing here" - success, failure, pending, or the
        # `unknown` that means `gh` could not answer - ends this lane's business.
        # This first read may be served from the reader's cache: it exists to
        # drop the many tasks that are obviously not this shape without paying
        # for a `gh` call each tick, not to authorise the transition.
        try:
            pr_status, ci_status = runtime_ai_status.task_pr_ci_status(task_id, task=task)
        except Exception:
            continue
        if ci_status != "none" or str(pr_status or "").strip().upper() != "OPEN":
            continue

        before = _review_pr_facts(slug, pr_number)
        if before is None:
            continue
        state, merge_state, head = before
        if state != "OPEN" or merge_state not in PR_CONFLICT_MERGE_STATES:
            continue
        if head != submitted_sha:
            # Head drift: the branch has moved past what was reviewed, and what
            # GitHub is describing is not the submission this task recorded.
            continue
        # "No check has ever run here" is the whole premise of this repair, and
        # a cached verdict cannot carry it. A conflict resolved a moment ago
        # starts the checks, and requeueing then would pull a review out from
        # under a run that is already going. Ask the same canonical reader again
        # with the cache bypassed, so the fact the transition acts on was true
        # after the PR facts above were taken, not up to a cache lifetime
        # earlier. Anything other than a still-open PR with nothing run on it -
        # including a read that fails - waits for the next tick.
        try:
            fresh_pr_status, fresh_ci_status = runtime_ai_status.task_pr_ci_status(
                task_id, max_age_seconds=0, task=task
            )
        except Exception:
            continue
        if fresh_ci_status != "none" or str(fresh_pr_status or "").strip().upper() != "OPEN":
            continue
        # Read the PR again. Between the CI verdict and here the owner may have
        # pushed, the PR may have closed, or the conflict may have been resolved
        # and the checks started. Acting on a fact that has already changed is
        # how a repair becomes a corruption, so an unstable read keeps waiting.
        if _review_pr_facts(slug, pr_number) != before:
            continue

        message = (
            f"Review PR #{pr_number} for task {task_id} conflicts with its base "
            f"({merge_state.lower()}), so GitHub has run no check on the submitted head "
            f"{submitted_sha[:8]} and review readiness can never resolve. Returned to the "
            "owner to advance the base, resolve the conflict, and resubmit the same PR "
            "for an independent review."
        )
        previous_marker = task.get(REVIEW_CONFLICT_RECOVERY_HEAD_FIELD, _MARKER_UNSET)
        task[REVIEW_CONFLICT_RECOVERY_HEAD_FIELD] = submitted_sha
        if not requeue_task_for_ci_repair(
            config,
            status,
            task,
            message=message,
            clear_approval=False,
            allow_conflicted_review=True,
        ):
            # Refused, or the canonical commit did not land. The marker is only
            # true once that commit persisted it; leaving it behind would make
            # this head permanently unrecoverable.
            if previous_marker is _MARKER_UNSET:
                task.pop(REVIEW_CONFLICT_RECOVERY_HEAD_FIELD, None)
            else:
                task[REVIEW_CONFLICT_RECOVERY_HEAD_FIELD] = previous_marker
            # CAS mismatch or rejected canonical commit: disk snapshot has diverged.
            # Abort further recovery on this stale snapshot and reload from disk.
            status.clear()
            status.update(load_status(config))
            return changed
        changed = True
        write_activity_log(
            config,
            {
                "type": "review_conflict_ci_recovered",
                "task_id": task_id,
                "pr_number": pr_number,
                "head": submitted_sha,
                "merge_state": merge_state,
                "message": message,
            },
        )
    return changed


@_entrypoint
def recover_failed_ci_review_prs(
    config: dict[str, Any],
    status: dict[str, Any],
    review_statuses: set[str],
    *,
    busy_task_ids: set[str],
) -> bool:
    """Return an unapproved review whose PR CI checks have conclusively failed back to its owner.

    When an unapproved review PR experiences a required CI failure, reviewer
    dispatch is suppressed, but without recovery the task stalls: the reviewer
    cannot review a failing PR and the owner is not re-dispatched.

    This repairs the gap by returning the task to its owner under
    control_plane_recovery so the owner can repair the CI failure and resubmit
    via task_finalize.sh.

    Only the owner can advance/fix the branch, and a wrong recovery discards a
    real review, so this repairs only what GitHub confirms: an OPEN PR at exactly
    the submitted head, with a recognized, verifiable, terminal CI failure (and
    no pending/in-progress checks). Anything unreadable, drifting, pending,
    unverifiable, or already closed/approved/queued keeps waiting.
    """
    changed = False
    processed_ids: set[str] = set()
    while True:
        tasks = [t for t in status.get("tasks", []) or [] if isinstance(t, dict) and t.get("id")]
        unprocessed = [t for t in tasks if str(t.get("id")) not in processed_ids]
        if not unprocessed:
            break
        task = unprocessed[0]
        task_id = str(task.get("id") or "").strip()
        processed_ids.add(task_id)
        if not task_id or task_id in busy_task_ids:
            continue
        if str(task.get("status") or "").strip().lower() not in review_statuses:
            continue
        # Human gates, Human-waiting tasks, and non-dispatchable tasks are never handed
        # to an AI owner by the control plane; the transition refuses them too, but asking
        # GitHub about them first would be a probe with no reachable outcome.
        if (
            task_is_human_gate(task)
            or bool(task.get("non_dispatchable"))
            or is_human_gate_agent(task.get("owner"))
            or _supervisor_module().task_has_unresolved_decision_obligation(
                config, task, status=status
            )
        ):
            continue
        # An approved or queued head is frozen, and a live helper lease means
        # someone already holds this branch.
        if task.get("approved_head") or task.get("merge_route") is not None:
            continue
        if helper_claim_is_live(task.get("helper_execution_lease")):
            continue
        # A review with no verified remote PR belongs to
        # `repair_unsubmitted_review_tasks`; without that provenance there is no
        # PR number or submitted head worth asking GitHub about.
        if not review_submission_is_complete(config, task):
            continue
        submission = task.get("review_submission") or {}
        submitted_sha = str(submission.get("remote_sha") or "").strip().lower()
        try:
            pr_number = int(submission.get("pr_number") or 0)
        except (TypeError, ValueError):
            continue
        if pr_number <= 0 or not submitted_sha:
            continue
        # One recovery per head. Repeated polls and supervisor restarts see the
        # marker the transition's own commit persisted; an owner who resubmits
        # the identical failing head is not bounced a second time. The marker
        # stays a bare SHA: folding anything else into it would make every
        # record written before that change look unrecovered and bounce it again.
        if str(task.get(REVIEW_CI_FAILURE_RECOVERY_HEAD_FIELD) or "").strip().lower() == submitted_sha:
            continue
        # A failure whose shared cause the owner has bound to a real prerequisite
        # task (`set_dependencies`) waits for that task's formal completion, then
        # returns to its owner here once, on the same marker, so the owner can
        # pick up the repaired base. Only the declared `depends_on` list is read;
        # nothing is inferred from free text.
        if not _task_dependencies_done(config, status, task):
            continue
        slug = _task_repository_slug(config, task)
        if not slug:
            continue

        # Cheapest disqualifier first, through the canonical CI reader.
        # Any answer other than failure on an open PR ends this lane's business.
        try:
            pr_status, ci_status = runtime_ai_status.task_pr_ci_status(task_id, task=task)
        except Exception:
            continue
        if ci_status != "failure" or str(pr_status or "").strip().upper() != "OPEN":
            continue

        before = _review_pr_failed_ci_facts(slug, pr_number)
        if before is None:
            continue
        state, head, failed_checks = before
        if state != "OPEN" or head != submitted_sha or not failed_checks:
            continue

        # Fresh uncached CI read to ensure CI failure is current.
        try:
            fresh_pr_status, fresh_ci_status = runtime_ai_status.task_pr_ci_status(
                task_id, max_age_seconds=0, task=task
            )
        except Exception:
            continue
        if fresh_ci_status != "failure" or str(fresh_pr_status or "").strip().upper() != "OPEN":
            continue

        # Re-read the PR failed CI facts to ensure nothing changed while probing CI.
        if _review_pr_failed_ci_facts(slug, pr_number) != before:
            continue

        check_summaries: list[str] = []
        for fc in failed_checks:
            fc_name = fc.get("name") or "unknown"
            fc_reason = fc.get("conclusion") or "FAILURE"
            fc_url = fc.get("url")
            if fc_url:
                check_summaries.append(f"{fc_name} ({fc_reason}: {fc_url})")
            else:
                check_summaries.append(f"{fc_name} ({fc_reason})")
        failed_summary = ", ".join(check_summaries)

        message = (
            f"Review PR #{pr_number} for task {task_id} failed required CI check(s) on "
            f"submitted head {submitted_sha[:8]}: {failed_summary}. "
            "Returned to owner to repair CI or boundedly retry transient infra failures, "
            "and resubmit via task_finalize.sh. If the failure has a confirmed cause shared "
            "with other work, the owner binds it to the real task that fixes it with "
            "`set_dependencies <task-id> <existing deps>,<fixing task> <message>` (keeping "
            "the existing list) and returns to dependency-gated work; a text blocker does "
            "not replace the dependency."
        )
        previous_marker = task.get(REVIEW_CI_FAILURE_RECOVERY_HEAD_FIELD, _MARKER_UNSET)
        task[REVIEW_CI_FAILURE_RECOVERY_HEAD_FIELD] = submitted_sha
        if not requeue_task_for_ci_repair(
            config,
            status,
            task,
            message=message,
            clear_approval=False,
            allow_failed_ci_review=True,
        ):
            if previous_marker is _MARKER_UNSET:
                task.pop(REVIEW_CI_FAILURE_RECOVERY_HEAD_FIELD, None)
            else:
                task[REVIEW_CI_FAILURE_RECOVERY_HEAD_FIELD] = previous_marker
            # CAS mismatch or rejected canonical commit: disk snapshot has diverged.
            # Abort further recovery on this stale snapshot and reload from disk.
            status.clear()
            status.update(load_status(config))
            return changed
        changed = True
        write_activity_log(
            config,
            {
                "type": "review_ci_failure_recovered",
                "task_id": task_id,
                "pr_number": pr_number,
                "head": submitted_sha,
                "failed_checks": failed_checks,
                "message": message,
            },
        )
    return changed


@_entrypoint

def task_index_from_status(config: dict[str, Any], status: dict[str, Any]) -> dict[str, dict[str, Any]]:
    schema = config.get("schema", {})
    tasks_path = schema.get("tasks_path", "tasks")
    task_id_field = schema.get("task_id_field", "id")
    return {
        str(task.get(task_id_field)): task
        for task in status.get(tasks_path, [])
        if task.get(task_id_field)
    }

@_entrypoint

def current_dispatch_event_key(config: dict[str, Any], event: dict[str, Any], task_map: dict[str, dict[str, Any]]) -> str | None:
    reason = str(event.get("reason") or "")
    if not is_execution_dispatch_reason(reason):
        return None

    task_id = str(event.get("task_id") or "")
    task = task_map.get(task_id)
    if not task:
        return None

    schema = config.get("schema", {})
    owner_field = schema.get("assignee_field", "owner")
    target_agent = str(event.get("target_display_name") or display_name_for(config, str(event.get("target_agent") or "")))
    settings = ready_dispatch_settings(config)
    review_statuses = normalized_status_set(settings.get("review_statuses"), ["review"])
    finalize_statuses = normalized_status_set(settings.get("finalize_statuses"), ["review_approved"])
    dependency_done_statuses = normalized_status_set(settings.get("dependency_done_statuses"), ["done"])
    task_status = str(task.get("status") or "").lower()

    eligible = False
    if reason == REASON_REVIEW_READY:
        eligible = is_task_review_dispatch_eligible(
            config,
            task,
            target_agent,
            review_statuses=review_statuses,
            finalize_statuses=finalize_statuses,
            task_map=task_map,
        )
    elif reason == REASON_OWNED_FINALIZE:
        eligible = task_status in finalize_statuses and task.get(owner_field) == target_agent
    elif reason == REASON_OWNED_IN_PROGRESS:
        eligible = task_status == "in_progress" and task.get(owner_field) == target_agent and dependencies_satisfied(task, task_map, dependency_done_statuses)
    elif reason == REASON_OWNED_READY:
        eligible = task_status in {"todo", "in_progress"} and task.get(owner_field) == target_agent and dependencies_satisfied(task, task_map, dependency_done_statuses)
    elif reason == REASON_HELPER_CLAIM:
        claim = task.get("helper_execution_lease") or {}
        dispatched_task = (event.get("metadata") or {}).get("task") or event.get("task") or {}
        dispatched_claim = dispatched_task.get("helper_execution_lease") or {}
        try:
            dispatched_gen = int(dispatched_claim.get("generation")) if "generation" in dispatched_claim else None
            current_gen = int(claim.get("generation")) if "generation" in claim else None
        except (TypeError, ValueError):
            dispatched_gen = None
            current_gen = None
        eligible = (
            task_status in {"todo", "in_progress"}
            and normalize_agent_id(str(claim.get("claimed_by") or "")) == normalize_agent_id(target_agent)
            and helper_claim_is_live(claim)
            and (dispatched_gen is None or current_gen is None or dispatched_gen == current_gen)
            and (
                not dispatched_claim.get("claimed_by")
                or normalize_agent_id(str(dispatched_claim.get("claimed_by") or "")) == normalize_agent_id(str(claim.get("claimed_by") or ""))
            )
            and dependencies_satisfied(task, task_map, dependency_done_statuses)
        )

    if not eligible:
        return None

    return str(build_dispatch_event(task, target_agent, reason, task_map).get("key") or "")


@_entrypoint
def committed_merge_group_review_recovery(
    config: dict[str, Any],
    task: dict[str, Any],
    target_agent: str,
) -> bool:
    """True only for a committed merge-group failure recovery of this routed head.

    `github_reconciliation.reconcile_merge_group_runs` demotes an approved task
    back to `review` through the canonical CAS and records the cause as one
    pending `merge_group_failure` handoff. It deliberately leaves
    `task.merge_route` alone, so the same-head route would otherwise keep the
    reviewer from ever being dispatched. This reads the cause from the
    canonical store -- never from the caller's snapshot or `next` text -- and
    accepts it only when every identity it names matches exactly
    (`ai_status.merge_group_recovery_cause`), including the proof that it
    failed a group that enrolled exactly this source head. Missing, unknown,
    duplicated or superseded facts fail closed.
    """
    schema = config.get("schema", {}) or {}
    task_id_field = schema.get("task_id_field", "id")
    reviewer_field = schema.get("reviewer_field", "reviewer")
    task_id = str(task.get(task_id_field) or task.get("id") or "").strip()
    reviewer = normalize_agent_id(str(task.get(reviewer_field) or ""))
    if not task_id or not reviewer or normalize_agent_id(target_agent or "") != reviewer:
        return False

    try:
        canonical = load_status(config)
    except Exception:
        return False
    if not isinstance(canonical, dict):
        return False
    canonical_task = next(
        (
            candidate
            for candidate in canonical.get(schema.get("tasks_path", "tasks"), []) or []
            if isinstance(candidate, dict)
            and str(candidate.get(task_id_field) or "").strip() == task_id
        ),
        None,
    )
    # The caller's task must be the committed one: same status, reviewer,
    # submitted head, route, PR and repository, so a stale or locally edited snapshot cannot
    # borrow a recovery it does not carry.
    if not isinstance(canonical_task, dict):
        return False
    for field in (
        "status",
        reviewer_field,
        "approved_head",
        "review_submission",
        MERGE_ROUTE_FIELD,
        # The CI read after this check resolves the task's own PR and
        # repository, so those must be the committed ones as well.
        "pr_number",
        "repository",
    ):
        if canonical_task.get(field) != task.get(field):
            return False

    # Reviewer phase: the demoted, unapproved review the cause was written for.
    if str(canonical_task.get("status") or "").strip().lower() != "review":
        return False
    if str(canonical_task.get("approved_head") or "").strip():
        return False
    return runtime_ai_status.merge_group_recovery_cause(canonical_task, canonical.get("handoffs")) is not None


@_entrypoint
def is_task_review_dispatch_eligible(
    config: dict[str, Any],
    task: dict[str, Any],
    target_agent: str,
    *,
    review_statuses: set[str] | None = None,
    finalize_statuses: set[str] | None = None,
    readiness_force_refresh: bool = True,
    task_map: dict[str, dict[str, Any]] | None = None,
) -> bool:
    """Return whether a task is eligible for reviewer dispatch (review_ready_dispatch).

    A task is review-ready only when in genuine review status, has not been approved
    (no approved_head, not in finalize statuses), has not been queued/routed to merge
    (no merge_route), has independent owner/reviewer, the target agent matches the reviewer,
    and the submission matches the exact remote head. Pending CI permits a single
    preliminary review of a verified open PR. Approval still requires green CI.

    `readiness_force_refresh` controls only how the submitted head is read.
    Dispatch -- the caller that is about to start a worker on this answer --
    keeps the forced `git ls-remote`. A caller that only asks whether this work
    exists, repeatedly and for every running worker of the agent, passes `False`
    and is served from the resolver's own short-lived cache instead of paying
    for a network read per question. Both readers already fail closed on an
    answer they cannot get, so a cache miss or a failed read still refuses
    rather than assuming readiness.
    """
    if not isinstance(task, dict) or not task:
        return False
    settings = ready_dispatch_settings(config)
    rev_statuses = (
        review_statuses
        if review_statuses is not None
        else normalized_status_set(settings.get("review_statuses"), ["review"])
    )
    fin_statuses = (
        finalize_statuses
        if finalize_statuses is not None
        else normalized_status_set(settings.get("finalize_statuses"), ["review_approved"])
    )
    task_status = str(task.get("status") or "").lower()
    if task_status not in rev_statuses or task_status in fin_statuses:
        return False
    if task.get("approved_head"):
        return False
    # Review of work whose declared prerequisite is not done is not dispatched:
    # its CI cannot pass on a base that lacks the fix, so the review would only
    # spin. It is reconsidered once the dependency formally completes.
    if not _task_dependencies_done(config, None, task, task_map):
        return False
    schema = config.get("schema", {})
    owner_field = schema.get("assignee_field", "owner")
    reviewer_field = schema.get("reviewer_field", "reviewer")
    task_owner = str(task.get(owner_field) or "")
    task_reviewer = str(task.get(reviewer_field) or "")
    norm_target = normalize_agent_id(target_agent or "")
    norm_owner = normalize_agent_id(task_owner)
    norm_reviewer = normalize_agent_id(task_reviewer)
    if not norm_target or norm_reviewer != norm_target:
        return False
    if norm_owner == norm_reviewer:
        return False
    if not review_is_independent(config, task_owner, target_agent):
        return False
    # The owner is the finalizer, not necessarily the author. The reviewer has
    # to be independent of every source author of the submitted range as well,
    # and a submission that cannot say who those are is not reviewable here.
    if review_source_block_reason(config, task, target_agent):
        return False

    # Review submission & exact head integrity check
    submission = task.get("review_submission")
    if not isinstance(submission, dict):
        return False
    submitted_sha = str(submission.get("remote_sha") or "").strip()
    if not submitted_sha:
        return False

    # Merge route on current submitted head suppresses redundant review dispatch.
    # Stale merge route records from prior/repaired heads must not block new head review.
    # Malformed/unknown route metadata or routes missing an explicit head fail closed.
    # The one exception is a committed merge-group failure recovery for exactly
    # this routed head: the route stays untouched (head/at/attempts), and the
    # canonical recovery handoff is what licenses one fresh reviewer decision.
    route = task.get("merge_route")
    if route is not None:
        if isinstance(route, dict):
            route_head = str(route.get("head") or "").strip()
            if not route_head:
                return False
            if route_head == submitted_sha and not committed_merge_group_review_recovery(
                config, task, target_agent
            ):
                return False
        else:
            return False

    task_id = str(task.get(schema.get("task_id_field", "id")) or task.get("id") or "")
    try:
        current_head = runtime_ai_status.resolve_task_sha(
            task_id, force_refresh=readiness_force_refresh, task=task
        )
    except Exception:
        return False

    is_merged_submission = bool(
        isinstance(submission, dict)
        and (submission.get("merged_at") or submission.get("merge_commit"))
    )

    if not is_merged_submission:
        if not current_head or current_head != submitted_sha:
            return False
    else:
        # For merged submission, remote branch may be deleted upon merge (current_head is None)
        # or retained at submitted_sha. If retained and drifted, reject.
        if current_head and current_head != submitted_sha:
            return False

    # Check the PR head as well as the branch before spending reviewer capacity.
    try:
        pr_status, ci_status = runtime_ai_status.task_pr_ci_status(
            task_id, task=task, expected_head=submitted_sha,
        )
    except Exception:
        return False
    pr_state_str = str(pr_status or "").strip().upper()
    if ci_status == "pending":
        return bool(
            pr_state_str == "OPEN" and runtime_ai_status.pre_review_binding(task)
            and not runtime_ai_status.current_pre_review(task)
        )
    if ci_status != "success":
        return False
    if not is_merged_submission:
        if pr_state_str == "MERGED":
            return False
    else:
        if pr_state_str not in {"MERGED", "OPEN"}:
            return False

    return True


@_entrypoint
def dispatch_priority_for_task(
    config: dict[str, Any],
    task: dict[str, Any],
    agent_name: str,
    *,
    task_map: dict[str, dict[str, Any]] | None = None,
    dependencies_done_statuses: set[str] | None = None,
    readiness_force_refresh: bool = True,
) -> int | None:
    settings = ready_dispatch_settings(config)
    review_statuses = normalized_status_set(settings.get("review_statuses"), ["review"])
    finalize_statuses = normalized_status_set(settings.get("finalize_statuses"), ["review_approved"])
    dependency_done_statuses = dependencies_done_statuses or normalized_status_set(
        settings.get("dependency_done_statuses"),
        ["done"],
    )
    schema = config.get("schema", {})
    owner_field = schema.get("assignee_field", "owner")
    task_status = str(task.get("status") or "").lower()
    tmap = task_map if task_map is not None else {str(task.get("id") or ""): task}

    norm_target = normalize_agent_id(agent_name or "")
    task_owner = normalize_agent_id(str(task.get(owner_field) or ""))

    if is_task_review_dispatch_eligible(
        config,
        task,
        agent_name,
        review_statuses=review_statuses,
        finalize_statuses=finalize_statuses,
        readiness_force_refresh=readiness_force_refresh,
        task_map=task_map,
    ):
        return 0
    if task_status in finalize_statuses and task_owner == norm_target:
        approved_head = task.get("approved_head")
        # B22: a missing approved_head is not "no freeze configured", it is a task
        # whose reviewed commit is unknown. Fail closed like every other branch of
        # this gate; the reviewer clears it with `restore_approved_head`.
        if not approved_head:
            return None
        try:
            curr_head = runtime_ai_status.resolve_task_checkout_sha(
                task, force_refresh=readiness_force_refresh
            )
            if not curr_head or not runtime_ai_status.is_approved_head_satisfied(task, curr_head, approved_head):
                return None
        except Exception:
            return None
        try:
            pr_status, ci_status = runtime_ai_status.task_pr_ci_status(str(task.get("id") or ""), task=task)
            if str(pr_status or "").strip().upper() != "MERGED" or ci_status not in {"success", "none"}:
                return None
        except Exception:
            return None
        return 1
    if (
        task_status == "in_progress"
        and task_owner == norm_target
        and dependencies_satisfied(task, tmap, dependency_done_statuses)
    ):
        return 2
    if (
        task_status == "todo"
        and task_owner == norm_target
        and dependencies_satisfied(task, tmap, dependency_done_statuses)
    ):
        return 3
    claim = task.get("helper_execution_lease") or {}
    if (
        task_status in {"todo", "in_progress"}
        and normalize_agent_id(str(claim.get("claimed_by") or "")) == norm_target
        and helper_claim_is_live(claim)
        and dependencies_satisfied(task, tmap, dependency_done_statuses)
    ):
        return 4
    return None


def helper_claim_is_live(claim: dict[str, Any], *, now: datetime | None = None) -> bool:
    if not isinstance(claim, dict) or not claim.get("claimed_by"):
        return False
    expires_at = parse_iso_timestamp(str(claim.get("lease_expires_at") or ""))
    if expires_at is None:
        return False
    current = now or datetime.now(UTC)
    return expires_at > current


@_entrypoint
def helper_owner_is_saturated(
    config: dict[str, Any],
    task: dict[str, Any],
    agent_loads: dict[str, list[int]],
    helper_settings: dict[str, Any],
    *,
    state: dict[str, Any] | None = None,
    provider_report: dict[str, Any] | None = None,
    active_quota_counts: dict[str, int] | None = None,
    pending_quota_counts: dict[str, int] | None = None,
    dispatchable_agent_ids: list[str] | set[str] | None = None,
    now: datetime | None = None,
) -> bool:
    """Decide whether the owner is genuinely unable to take its own task back.

    A helper lease is a last resort, so this asks the same questions the owner
    dispatch lane asks -- agent exists, may take this task, is not paused or
    provider-blocked, has slot and quota headroom -- rather than reading the
    board's "working" label, which stays set on a task whose runner has died.

    `dispatchable_agent_ids` must be a *complete* set of agents the dispatch
    loop may use, not this tick's rotation subset: an owner missing from a
    partial list would be read as undispatchable and lose its task to a helper
    while perfectly healthy. Pass `None` (the caller default) to have the full
    set resolved here.
    """
    owner = str(task.get("owner") or "")
    owner_id = normalize_agent_id(owner)
    dispatchable = (
        {normalize_agent_id(aid) for aid in dispatchable_agent_ids if normalize_agent_id(aid)}
        if dispatchable_agent_ids is not None
        else {normalize_agent_id(aid) for aid in dispatch_loop_agent_ids(config) if normalize_agent_id(aid)}
    )
    if not owner_id or owner_id not in (config.get("agents", {}) or {}):
        owner_undispatchable = True
    elif not agent_can_take_task(config, owner, task, role=ROLE_OWNER):
        owner_undispatchable = True
    elif owner_id not in dispatchable:
        owner_undispatchable = True
    elif state is not None and (
        agent_auto_dispatch_block_reason(config, state, owner_id, provider_report)
        or agent_dispatch_paused(config, state, owner_id)
        or account_pool_dispatch_block_reason(config, owner_id, runtime_state=state)
    ):
        owner_undispatchable = True
    else:
        owner_display = display_name_for(config, owner_id) or owner
        owner_load = len(agent_loads.get(owner_display, agent_loads.get(owner, [])))
        owner_capacity = agent_dispatch_capacity(config, owner_id)
        quota_limit = account_pool_effective_concurrency(config, state, owner_id) if state else None
        quota_group = agent_quota_group_id(config, owner_id)
        quota_used = (
            (active_quota_counts.get(quota_group, 0) + pending_quota_counts.get(quota_group, 0))
            if (quota_group and active_quota_counts is not None and pending_quota_counts is not None)
            else 0
        )
        owner_saturated = (owner_load >= owner_capacity) or bool(
            quota_limit is not None and quota_group and quota_used >= quota_limit
        )
        owner_undispatchable = owner_saturated

    current_time = now or datetime.now(UTC)
    last_update = parse_iso_timestamp(str(task.get("last_update") or ""))
    sla_seconds = float(helper_settings.get("dispatch_sla_seconds", 600))
    sla_exceeded = (
        last_update is None
        or (current_time - last_update).total_seconds() >= sla_seconds
    )
    if helper_settings.get("require_owner_saturated", True):
        return owner_undispatchable and sla_exceeded
    return owner_undispatchable or sla_exceeded

@_entrypoint

def agent_dispatch_loads(
    config: dict[str, Any],
    state: dict[str, Any],
    active_statuses: set[str],
) -> dict[str, list[int]]:
    loads: dict[str, list[int]] = {}

    for worker in state.get("workers", {}).values():
        if not worker_counts_as_active_capacity(config, worker, active_statuses):
            continue
        reason = str(worker.get("request_snapshot", {}).get("reason") or "")
        priority = dispatch_reason_priority(reason)
        if priority is None:
            continue
        # A pool slot is only an execution resource. Attribute its work to the
        # logical ownership role so role load balancing remains meaningful when
        # many aliases share a small slot set.
        logical_agent_id = worker_logical_dispatch_agent_id(config, worker)
        agent_name = display_name_for(config, logical_agent_id)
        if not agent_name:
            continue
        loads.setdefault(agent_name, []).append(priority)

    # Load is the queued work itself, so a wake the prune has yet to drop still
    # counts here; only a retry whose lease is refused is no load on anyone.
    for event, takeable in _pending_dispatch_events(config, state, including_stale=True):
        if not takeable:
            continue
        reason = str(event.get("reason") or "")
        priority = dispatch_reason_priority(reason)
        if priority is None:
            continue
        agent_name = str(event.get("target_display_name") or display_name_for(config, str(event.get("target_agent") or "")))
        if not agent_name:
            continue
        loads.setdefault(agent_name, []).append(priority)

    return loads

@_entrypoint

def is_sidecar_review_of_current_parent(
    candidate_task: dict[str, Any],
    current_task: dict[str, Any] | None,
    *,
    agent_name: str,
    review_statuses: set[str],
    owner_field: str,
    reviewer_field: str,
) -> bool:
    if not current_task:
        return False
    candidate_status = str(candidate_task.get("status") or "").lower()
    if candidate_status not in review_statuses:
        return False
    if candidate_task.get(reviewer_field) != agent_name:
        return False
    if current_task.get(owner_field) != agent_name:
        return False
    current_task_id = str(current_task.get("id") or "")
    helper_parent = str(candidate_task.get("helper_parent") or "").strip()
    if not current_task_id or helper_parent != current_task_id:
        return False
    task_class = str(candidate_task.get("task_class") or "").lower()
    return task_class == "sidecar" or bool(candidate_task.get("helper_kind"))


def _worktree_lease_refusal(
    config: dict[str, Any], state: dict[str, Any], task: dict[str, Any], reason: str, target_agent: str | None
) -> str | None:
    """The lease half of `takeover_readiness`; see there."""
    try:
        request = DeliveryRequest(
            agent_id=normalize_agent_id(str(target_agent or "")),
            provider="",
            delivery_mode="",
            message="",
            task_id=str(task.get("id") or ""),
            reason=reason,
            context_files=required_execution_context_files(str(task.get("id") or "")),
            metadata={"task": task},
        )
        return worker_workspace.worker_workspace_lease_refusal(config, state, request, target_agent=target_agent)
    except Exception as exc:
        # The launch fails closed on an unreadable record or checkout; so does
        # the question, rather than taking the whole poll down with it.
        return f"Worker workspace judgement failed closed: {type(exc).__name__}: {exc}"


def _pending_dispatch_events(config, state, task_map=None, *, including_stale=False):
    """Undelivered queue events, each with whether its target could lease it now.

    No active worker holds them and no record has finished them. By default
    these are the events the native prune keeps; `including_stale` also yields
    the orphaned or stale wakes it is about to drop. A retry whose lease is
    refused still serves its task (no duplicate wake) but holds no physical
    process: `takeable` is False for it.
    """
    try:
        events = load_event_queue(config)
    except KeyError:
        events = []
    if not events:
        return
    if task_map is None:
        task_map = task_index_from_status(config, load_status(config))
    active_statuses = active_worker_statuses(config)
    records = (state.get("queue") or {}).get("events") or {}
    for event in events:
        event_id = str(event.get("event_id") or "")
        if not event_id:
            continue
        holders = queue_event_holders(state, event_id)
        if any(worker_counts_as_active_capacity(config, w, active_statuses) for w in holders):
            continue
        record = records.get(event_id, {})
        if record.get("status") in {"completed", "failed"}:
            continue
        if not including_stale:
            related = [w for w in (state.get("workers") or {}).values() if w.get("queue_event_id") == event_id]
            if queue_event_is_orphaned(config, event, record, related):
                continue
            if _supervisor_module().stale_dispatch_skip_message(config, event, task_map):
                continue
        task = task_map.get(str(event.get("task_id") or ""))
        target = str(event.get("target_display_name") or display_name_for(config, event.get("target_agent")))
        takeable = (
            task is None
            or takeover_readiness(
                config, state, target, task, str(event.get("reason") or "")
            ).lease_refusal
            is None
        )
        yield event, takeable


def _available_dispatch_slots(config, state, agent_id, provider_report, pending):
    """The slot half of `takeover_readiness`; see there."""
    if not ready_dispatch_settings(config).get("enabled", True):
        return ()
    active_statuses = active_worker_statuses(config)
    virtual = {**state, "workers": dict(state.get("workers") or {})}

    def reserve(target):
        target = normalize_agent_id(target)
        if agent_auto_dispatch_block_reason(config, virtual, target, provider_report):
            return None
        active_count = sum(
            worker_counts_as_active_capacity(config, w, active_statuses)
            and worker_logical_dispatch_agent_id(config, w) == target
            for w in virtual["workers"].values()
        )
        if active_count >= agent_dispatch_capacity(config, target):
            return None
        slot = select_dispatch_agent_id(config, virtual, target, active_statuses, provider_report)
        if slot is None:
            return None
        key = f"__dispatch_reservation_{len(virtual['workers'])}"
        virtual["workers"][key] = {
            "run_id": key, "agent_id": slot, "logical_agent_id": target,
            "status": "running", "provider": (config.get("agents", {}).get(target) or {}).get("provider"),
            "quota_group": agent_quota_group_id(config, target),
        }
        return slot

    for event, takeable in pending if pending is not None else _pending_dispatch_events(config, state):
        if takeable:
            reserve(event.get("target_agent") or event.get("target_display_name"))
    slots = []
    for _ in range(agent_dispatch_capacity(config, agent_id)):
        slot = reserve(agent_id)
        if slot is None:
            break
        slots.append(slot)
    return tuple(slots)


class TakeoverReadiness:
    """Whether `target_agent` could start `task` right now; see `takeover_readiness`.

    Each half is computed on first read, so a caller pays only for what it asks.
    """

    def __init__(self, config, state, target_agent, task, reason, provider_report, pending) -> None:
        self._args = (config, state, target_agent, task, reason, provider_report, pending)

    @cached_property
    def lease_refusal(self) -> str | None:
        """Why the target could not take the task's branch, worktree and lease now; None if it could."""
        config, state, target_agent, task, reason, _report, _pending = self._args
        return None if task is None else _worktree_lease_refusal(config, state, task, reason, target_agent)

    @cached_property
    def free_slots(self) -> tuple[str, ...]:
        """The dispatch slots the target could start a worker in now, after every takeable pending wake."""
        config, state, target_agent, _task, _reason, report, pending = self._args
        return _available_dispatch_slots(config, state, target_agent, report, pending)


@_entrypoint
def takeover_readiness(
    config: dict[str, Any],
    state: dict[str, Any],
    target_agent: str | None,
    task: dict[str, Any] | None = None,
    reason: str = "",
    *,
    provider_report: dict[str, Any] | None = None,
    pending: list[tuple[dict[str, Any], bool]] | None = None,
) -> TakeoverReadiness:
    """The one read-only judgement of whether a slot can be handed to a task.

    Priority preemption, the dispatcher's capacity and candidate choice, the
    occupancy of queued retries and the helper-lease fallback all ask this,
    so none of them can decide a takeover the others would refuse:

    - `lease_refusal`: what `prepare_worker_workspace` would refuse for this
      task and agent now -- branch, checkout, commits, locks, protection, the
      configuration writes a new checkout needs -- or None. It reads the
      canonical record under the fleet's worktree root; without either the
      takeover cannot be confirmed, and an unconfirmed takeover is a refusal.
      Nothing but the checkout, branch and commits themselves changes it: not
      an elapsed retry window, not a reassignment.
    - `free_slots`: the native admission and physical-slot selection, run
      against virtual leases for every pending wake whose own lease is not
      refused. Paused, disabled and shared-pool limits apply as they do at
      dispatch; a refused retry that has not started holds no slot.

    It never fetches, writes a checkout or its index, records or clears a
    lease block, or changes the queue or worker map, so it may be asked every
    poll while another worker still holds the slot.
    """
    return TakeoverReadiness(config, state, target_agent, task, reason, provider_report, pending)


def _helper_claim_budget(
    config: dict[str, Any],
    state: dict[str, Any],
    tasks: Iterable[dict[str, Any]],
    agent_id: str | None = None,
    *,
    reserved_claims: dict[str, int] | None = None,
) -> tuple[int, int]:
    """Return ``(remaining_tick_claims, remaining_agent_claims)`` under one shared rule."""
    helper = ready_dispatch_settings(config).get("helper_execution_lease", {}) or {}
    default_tick_max = int(helper.get("max_claims_per_tick", 4))
    chair_max = int(
        (((state.get("capacity_controller") or {}).get("chair_decision") or {}).get(
            "max_helper_claims", default_tick_max
        ))
        or 0
    )
    max_per_tick = min(default_tick_max, chair_max)
    used_this_tick = int(
        (state.get("ready_dispatcher") or {}).get("helper_dispatches_this_tick", 0) or 0
    ) + sum(int(v or 0) for v in (reserved_claims or {}).values())
    remaining_tick = max(0, max_per_tick - used_this_tick)
    if not agent_id:
        return remaining_tick, 0
    target = normalize_agent_id(agent_id)
    max_per_agent = int(helper.get("max_claims_per_agent", 2))
    active_for_agent = sum(
        1
        for candidate in tasks
        if helper_claim_is_live(candidate.get("helper_execution_lease") or {})
        and normalize_agent_id(str((candidate.get("helper_execution_lease") or {}).get("claimed_by") or ""))
        == target
    )
    reserved_for_agent = int((reserved_claims or {}).get(target, 0) or 0)
    remaining_agent = max(0, max_per_agent - active_for_agent - reserved_for_agent)
    return remaining_tick, remaining_agent


def _helper_dispatch_eligible(
    config, state, task, target_agent, task_map, agent_loads, provider_report=None,
    *, active_quota_counts=None, pending_quota_counts=None, dispatchable_agent_ids=None,
    handoffs=None, status_snapshot=None,
):
    """The helper lane's existing eligibility rule, for selection and interruption."""
    settings = ready_dispatch_settings(config)
    helper = settings.get("helper_execution_lease", {}) or {}
    if not helper.get("enabled", True):
        return False
    schema = config.get("schema", {})
    owner = task.get(schema.get("assignee_field", "owner"))
    reviewer = task.get(schema.get("reviewer_field", "reviewer"))
    target = normalize_agent_id(target_agent)
    claim = task.get("helper_execution_lease") or {}
    live = helper_claim_is_live(claim)
    statuses = {str(s).lower() for s in helper.get("claimable_statuses", ["todo", "in_progress"])}
    status = str(task.get("status") or "").lower()
    if (
        status not in statuses or status in {"review", "review_approved", "blocked", "done"}
        or task_is_human_gate(task) or bool(task.get("non_dispatchable"))
        or _supervisor_module().task_has_unresolved_decision_obligation(
            config, task, status=status_snapshot
        )
        or is_human_gate_agent(str(owner or ""))
        or target in {normalize_agent_id(str(owner or "")), normalize_agent_id(str(reviewer or ""))}
        or runtime_ai_status.merge_group_recovery_publication_pending(
            task, handoffs if handoffs is not None else load_status(config).get("handoffs")
        )
        or not dependencies_satisfied(task, task_map, normalized_status_set(settings.get("dependency_done_statuses"), ["done"]))
    ):
        return False
    if live:
        return normalize_agent_id(str(claim.get("claimed_by") or "")) == target
    remaining_tick, remaining_agent = _helper_claim_budget(
        config, state, task_map.values(), target, reserved_claims=state.get("_priority_yield_helper_claims")
    )
    return (
        remaining_tick > 0
        and remaining_agent > 0
        and (not helper.get("require_owner_saturated", True) or helper_owner_is_saturated(
            config, task, agent_loads, helper, state=state, provider_report=provider_report,
            active_quota_counts=active_quota_counts, pending_quota_counts=pending_quota_counts,
            dispatchable_agent_ids=dispatchable_agent_ids,
        ))
    )

def _unreserved_non_helper_demand(
    config: dict[str, Any],
    effective_state: dict[str, Any],
    agent_display: str,
    task_map: dict[str, dict[str, Any]],
    *,
    max_rank: int,
    excluded_task_ids: set[str],
    max_needed: int,
    review_statuses: set[str],
    dependency_done_statuses: set[str],
    owner_field: str,
    reviewer_field: str,
) -> int:
    """Count unserved, unreserved non-helper ready tasks `agent_display` could take now."""
    if max_needed <= 0 or not agent_display:
        return 0
    demand = 0
    for task_id in sorted(task_map):
        if task_id in excluded_task_ids:
            continue
        task = task_map[task_id]
        if task_is_human_gate(task) or bool(task.get("non_dispatchable")):
            continue
        if task_priority_rank(task) > max_rank:
            continue
        prio = dispatch_priority_for_task(
            config,
            task,
            agent_display,
            task_map=task_map,
            dependencies_done_statuses=dependency_done_statuses,
            readiness_force_refresh=False,
        )
        if prio is None or prio >= 4:
            continue
        if prio == 1 and finalize_repeat_is_held(config, effective_state, task, task_map):
            continue
        reason = dispatch_priority_reason(prio)
        if not reason or not agent_can_take_task(
            config, agent_display, task, role=dispatch_reason_role(reason)
        ):
            continue
        if takeover_readiness(config, effective_state, agent_display, task, reason).lease_refusal is not None:
            continue
        demand += 1
        if demand >= max_needed:
            return demand
    return demand


@_entrypoint

def higher_priority_ready_task_exists(
    config: dict[str, Any],
    worker: dict[str, Any],
    task_map: dict[str, dict[str, Any]],
    state: dict[str, Any] | None = None,
) -> bool:
    if worker_is_discussion_planning(worker) or worker_is_coordination_dispatch(worker):
        return False
    current_priority = dispatch_reason_priority(
        worker.get("request_snapshot", {}).get("reason") or worker.get("reason")
    )
    if current_priority is None:
        return False

    logical_agent_id = worker_logical_dispatch_agent_id(config, worker)
    agent_name = display_name_for(config, logical_agent_id)
    current_task_id = str(worker.get("task_id") or "")
    settings = ready_dispatch_settings(config)
    if not settings.get("enabled", True):
        return False
    effective_state = state or {"workers": {str(worker.get("run_id") or "__current__"): worker}, "queue": {"events": {}}}
    reserved_task_ids = effective_state.get("_priority_yield_task_ids")
    reserved_agent_slots = effective_state.get("_priority_yield_agent_slots")
    reserved_helper_claims = effective_state.get("_priority_yield_helper_claims")
    # The report `poll_workers` built this tick and dispatch acts on, not a
    # file another writer may have left; asked without one, no provider
    # capability is assumed missing.
    report = effective_state.get("_provider_report")
    pending = list(_pending_dispatch_events(config, effective_state, task_map))
    loads = agent_dispatch_loads(config, effective_state, active_worker_statuses(config))
    active_statuses = active_worker_statuses(config)
    review_statuses = normalized_status_set(settings.get("review_statuses"), ["review"])
    dependency_done_statuses = normalized_status_set(settings.get("dependency_done_statuses"), ["done"])
    schema = config.get("schema", {})
    owner_field = schema.get("assignee_field", "owner")
    reviewer_field = schema.get("reviewer_field", "reviewer")
    current_task = task_map.get(current_task_id)
    current_task_rank = task_priority_rank(current_task)
    current_key = (current_task_rank, current_priority)
    higher_priority_task_ids: set[str] = set()
    candidate_reasons: dict[str, str] = {}
    slot_count = len(logical_worker_slot_ids(config, logical_agent_id))
    urgent_priority_cutoff = dispatch_reason_priority(REASON_OWNED_FINALIZE)

    for task_id, task in task_map.items():
        if task_id == current_task_id or task_id in (reserved_task_ids or ()):
            continue
        if task_is_sidecar(task) and not task_is_sidecar(current_task or {}):
            continue
        # Business rank decides first, and decides without reading anything.
        # `candidate_priority` below is bounded at 0, so a candidate ranked
        # worse than the running worker's task can never win the (rank, lane)
        # comparison, and at equal rank nothing outranks a review. Cutting those
        # here is what keeps the readiness reads further down to the few
        # candidates whose answer can actually end a worker, rather than one
        # read per task per poll.
        candidate_task_rank = task_priority_rank(task)
        if candidate_task_rank > current_task_rank:
            continue
        if candidate_task_rank == current_task_rank and current_priority <= 0:
            continue
        # A human gate or a task flagged `non_dispatchable` is never handed to a
        # worker by any lane, so it can never be the work a freed slot is freed
        # for. Refusing it here also means GitHub is not asked about a task with
        # no reachable outcome.
        if task_is_human_gate(task) or bool(task.get("non_dispatchable")):
            continue
        task_status = str(task.get("status") or "").lower()
        if (
            task_status in review_statuses
            and normalize_agent_id(str(task.get(reviewer_field) or ""))
            == normalize_agent_id(agent_name)
            and is_sidecar_review_of_current_parent(
                task,
                current_task,
                agent_name=agent_name,
                review_statuses=review_statuses,
                owner_field=owner_field,
                reviewer_field=reviewer_field,
            )
        ):
            continue

        # One eligibility judgement, the same one the dispatcher itself makes.
        # Reviews used to skip it: any task in a review status naming this agent
        # as reviewer scored 0 on status and role alone. Between 2026-09-06
        # 11:01Z and 2026-09-07 04:03Z that killed the same Codex2 review worker
        # 286 consecutive times, because the three P0 reviews that outranked it
        # -- one `non_dispatchable`, two with failing CI -- could never take the
        # slot they kept emptying. A candidate that cannot be dispatched is not
        # a reason to stop work that can.
        candidate_priority = dispatch_priority_for_task(
            config,
            task,
            agent_name,
            task_map=task_map,
            dependencies_done_statuses=dependency_done_statuses,
            readiness_force_refresh=False,
        )
        if candidate_priority in {None, 4}:
            if not _helper_dispatch_eligible(config, effective_state, task, agent_name, task_map, loads, report):
                continue
            candidate_priority = 4
        # A finalize the dispatcher is holding back would never take the slot, so
        # ending a running worker for it would repeat on every poll.
        if candidate_priority == 1 and finalize_repeat_is_held(config, effective_state, task, task_map):
            continue
        # The other half of the dispatcher's own gate: role/provider policy,
        # disabled and sidecar-only agents. `dispatch_priority_for_task` answers
        # "is this work ready", not "may this agent be given it", and preemption
        # needs both to be true before it ends a running worker.
        if not agent_can_take_task(
            config,
            agent_name,
            task,
            role=dispatch_reason_role(dispatch_priority_reason(candidate_priority)),
        ):
            continue

        if (candidate_task_rank, candidate_priority) < current_key:
            if (
                slot_count
                and urgent_priority_cutoff is not None
                and candidate_priority > urgent_priority_cutoff
                and candidate_task_rank >= current_task_rank
            ):
                continue
            higher_priority_task_ids.add(str(task_id))
            candidate_reasons[str(task_id)] = dispatch_priority_reason(candidate_priority)

    if not higher_priority_task_ids:
        return False

    _active_agents, served_task_agents = active_worker_indexes(effective_state, active_statuses, config)
    served_task_ids = {task_id for task_id, _agent in served_task_agents}
    served_task_ids.update(str(event.get("task_id")) for event, _takeable in pending if event.get("task_id"))
    unserved_higher_priority = higher_priority_task_ids - served_task_ids
    raw_self_free = len(
        takeover_readiness(config, effective_state, logical_agent_id, provider_report=report, pending=pending).free_slots
    )
    committed_self = int((reserved_agent_slots or {}).get(logical_agent_id, 0))
    free_slots = max(0, raw_self_free - committed_self)
    if len(unserved_higher_priority) <= free_slots:
        return False
    worker_run_id = str(worker.get("run_id") or "")
    freed_state = {
        **effective_state,
        "workers": {
            run_id: other
            for run_id, other in (effective_state.get("workers", {}) or {}).items()
            if other is not worker and not (worker_run_id and str(other.get("run_id") or run_id) == worker_run_id)
        },
    }
    if len(
        takeover_readiness(config, freed_state, logical_agent_id, provider_report=report, pending=pending).free_slots
    ) <= raw_self_free:
        return False
    # The worktree half of the dispatcher's gate, plus helper spare-slot
    # accounting. A candidate the workspace preparation would refuse is refused
    # again at launch, and a helper task that an owner or another eligible
    # helper can already absorb in an uncommitted free slot needs no slot from
    # this worker.
    ordered_candidates = sorted(
        unserved_higher_priority,
        key=lambda tid: (
            task_priority_rank(task_map[tid]),
            dispatch_reason_priority(candidate_reasons[tid]) or 9,
            tid,
        ),
    )
    has_helper_candidates = any(candidate_reasons[tid] == REASON_HELPER_CLAIM for tid in ordered_candidates)
    owner_spare: dict[str, int] = {}
    other_helper_ids: list[str] = []
    other_helper_spare: dict[str, int] = {}
    other_helper_claim_budget: dict[str, int] = {}
    self_helper_claim_budget = 0
    tick_new_helper_budget = 0
    excluded_for_demand = served_task_ids | set(reserved_task_ids or ())

    if has_helper_candidates:
        tick_new_helper_budget, self_helper_claim_budget = _helper_claim_budget(
            config, effective_state, task_map.values(), logical_agent_id, reserved_claims=reserved_helper_claims
        )
        max_helper_rank = max(
            task_priority_rank(task_map[tid])
            for tid in ordered_candidates
            if candidate_reasons[tid] == REASON_HELPER_CLAIM
        )
        helper_candidate_set = {
            tid for tid in ordered_candidates if candidate_reasons[tid] == REASON_HELPER_CLAIM
        }
        for other_id in dispatch_loop_agent_ids(config):
            if other_id == logical_agent_id:
                continue
            raw_other = len(
                takeover_readiness(config, effective_state, other_id, provider_report=report, pending=pending).free_slots
            )
            uncommitted_other = max(0, raw_other - int((reserved_agent_slots or {}).get(other_id, 0)))
            if uncommitted_other <= 0:
                continue
            other_display = display_name_for(config, other_id)
            own_demand = _unreserved_non_helper_demand(
                config,
                effective_state,
                other_display,
                task_map,
                max_rank=max_helper_rank,
                excluded_task_ids=excluded_for_demand,
                max_needed=uncommitted_other,
                review_statuses=review_statuses,
                dependency_done_statuses=dependency_done_statuses,
                owner_field=owner_field,
                reviewer_field=reviewer_field,
            )
            spare = max(0, uncommitted_other - own_demand)
            if spare > 0:
                other_helper_ids.append(other_id)
                other_helper_spare[other_id] = spare
                _, other_helper_claim_budget[other_id] = _helper_claim_budget(
                    config, effective_state, task_map.values(), other_id, reserved_claims=reserved_helper_claims
                )

        for tid in helper_candidate_set:
            owner_display = str(task_map[tid].get(owner_field) or "")
            owner_id = normalize_agent_id(owner_display)
            if not owner_id or owner_id == logical_agent_id or owner_id in owner_spare:
                continue
            raw_owner = len(
                takeover_readiness(config, effective_state, owner_id, provider_report=report, pending=pending).free_slots
            )
            uncommitted_owner = max(0, raw_owner - int((reserved_agent_slots or {}).get(owner_id, 0)))
            if uncommitted_owner <= 0:
                owner_spare[owner_id] = 0
                continue
            owner_other_demand = _unreserved_non_helper_demand(
                config,
                effective_state,
                display_name_for(config, owner_id) or owner_display,
                task_map,
                max_rank=max_helper_rank,
                excluded_task_ids=excluded_for_demand | helper_candidate_set,
                max_needed=uncommitted_owner,
                review_statuses=review_statuses,
                dependency_done_statuses=dependency_done_statuses,
                owner_field=owner_field,
                reviewer_field=reviewer_field,
            )
            owner_spare[owner_id] = max(0, uncommitted_owner - owner_other_demand)

    absorbed_by_self: list[str] = []
    self_new_helper_claims = 0
    for task_id in ordered_candidates:
        task = task_map[task_id]
        reason = candidate_reasons[task_id]
        if reason == REASON_HELPER_CLAIM:
            claim = task.get("helper_execution_lease") or {}
            claim_live = helper_claim_is_live(claim)
            claimed_by = normalize_agent_id(str(claim.get("claimed_by") or "")) if claim_live else ""
            owner_display = str(task.get(owner_field) or "")
            owner_id = normalize_agent_id(owner_display)

            if (
                owner_id
                and owner_id != logical_agent_id
                and owner_spare.get(owner_id, 0) > 0
                and agent_can_take_task(config, owner_display, task, role=ROLE_OWNER)
            ):
                owner_prio = dispatch_priority_for_task(
                    config,
                    task,
                    owner_display,
                    task_map=task_map,
                    dependencies_done_statuses=dependency_done_statuses,
                    readiness_force_refresh=False,
                )
                if owner_prio is not None and owner_prio < 4:
                    owner_reason = dispatch_priority_reason(owner_prio)
                    if (
                        takeover_readiness(
                            config, effective_state, owner_display, task, owner_reason
                        ).lease_refusal
                        is None
                    ):
                        owner_spare[owner_id] -= 1
                        continue

            absorbed_by_other = False
            for other_id in other_helper_ids:
                if other_helper_spare.get(other_id, 0) <= 0:
                    continue
                other_needs_new_claim = not (claim_live and claimed_by == other_id)
                if other_needs_new_claim and (
                    other_helper_claim_budget.get(other_id, 0) <= 0 or tick_new_helper_budget <= 0
                ):
                    continue
                other_display = display_name_for(config, other_id)
                if (
                    _helper_dispatch_eligible(config, effective_state, task, other_display, task_map, loads, report)
                    and agent_can_take_task(config, other_display, task, role=ROLE_HELPER)
                    and takeover_readiness(
                        config, effective_state, other_display, task, REASON_HELPER_CLAIM
                    ).lease_refusal
                    is None
                ):
                    other_helper_spare[other_id] -= 1
                    if other_needs_new_claim:
                        other_helper_claim_budget[other_id] -= 1
                        tick_new_helper_budget -= 1
                    absorbed_by_other = True
                    break
            if absorbed_by_other:
                continue

            self_needs_new_claim = not (claim_live and claimed_by == logical_agent_id)
            if self_needs_new_claim and (self_helper_claim_budget <= 0 or tick_new_helper_budget <= 0):
                continue
            if (
                takeover_readiness(config, effective_state, agent_name, task, reason).lease_refusal
                is not None
            ):
                continue
            if self_needs_new_claim:
                self_helper_claim_budget -= 1
                tick_new_helper_budget -= 1
                self_new_helper_claims += 1
            absorbed_by_self.append(task_id)
        else:
            if (
                takeover_readiness(config, effective_state, agent_name, task, reason).lease_refusal
                is not None
            ):
                continue
            absorbed_by_self.append(task_id)

        if len(absorbed_by_self) > free_slots:
            if reserved_task_ids is not None:
                reserved_task_ids.update(absorbed_by_self)
            if reserved_agent_slots is not None:
                reserved_agent_slots[logical_agent_id] = committed_self + len(absorbed_by_self)
            if reserved_helper_claims is not None and self_new_helper_claims:
                reserved_helper_claims[logical_agent_id] = (
                    int(reserved_helper_claims.get(logical_agent_id, 0)) + self_new_helper_claims
                )
            return True
    return False

@_entrypoint

def worker_matches_current_assignment(
    config: dict[str, Any],
    worker: dict[str, Any],
    task_map: dict[str, dict[str, Any]],
) -> bool:
    if worker_is_discussion_planning(worker):
        return True
    if worker_is_coordination_dispatch(worker):
        return True
    task_id = str(worker.get("task_id") or "")
    task = task_map.get(task_id)
    if not task:
        return False
    agent_name = display_name_for(config, worker_logical_dispatch_agent_id(config, worker))
    settings = ready_dispatch_settings(config)
    review_statuses = normalized_status_set(settings.get("review_statuses"), ["review"])
    finalize_statuses = normalized_status_set(settings.get("finalize_statuses"), ["review_approved"])
    owned_statuses = normalized_status_set(settings.get("owned_statuses"), ["in_progress", "todo"])
    dependency_done_statuses = normalized_status_set(settings.get("dependency_done_statuses"), ["done"])
    schema = config.get("schema", {})
    owner_field = schema.get("assignee_field", "owner")
    reviewer_field = schema.get("reviewer_field", "reviewer")
    task_status = str(task.get("status") or "").lower()
    if task_status in dependency_done_statuses:
        return False
    if task_status in review_statuses:
        return task.get(reviewer_field) == agent_name
    if task_status in finalize_statuses:
        return task.get(owner_field) == agent_name
    if task_status in owned_statuses:
        claim = task.get("helper_execution_lease") or {}
        return task.get(owner_field) == agent_name or (
            helper_claim_is_live(claim)
            and normalize_agent_id(str(claim.get("claimed_by") or ""))
            == normalize_agent_id(agent_name)
        )
    return False


def _queued_event_branch_drifted(
    event: dict[str, Any], task: dict[str, Any]
) -> tuple[bool, str | None, str | None]:
    """Return drift info only when the queued event explicitly recorded a branch."""
    queued_task = (event.get("metadata") or {}).get("task") or event.get("task") or {}
    if isinstance(queued_task, dict) and "branch" in queued_task:
        queued_branch = str(queued_task.get("branch") or "").strip() or None
        current_branch = str(task.get("branch") or "").strip() or None
        if queued_branch != current_branch:
            return True, queued_branch, current_branch
    return False, None, None


def _owner_status_promotion_is_only_drift(
    config: dict[str, Any],
    event: dict[str, Any],
    task: dict[str, Any],
    task_map: dict[str, dict[str, Any]],
) -> bool:
    """True when the only drift since queueing is the owner starting the task.

    An orphaned `in_progress` task has to stay wake-able, but the exemption for
    it must not be written as "re-derive eligibility now". `ready_dispatch_signature`
    deliberately freezes owner, reviewer, status, `depends_on` and the branch
    head at queue time; re-deriving eligibility exempts *all* of those
    components at once, so a reviewer swap or a `depends_on` rewrite would stop
    invalidating an already queued wake and the worker would run under a stale
    authority snapshot (R8/R12).

    So only the `status` component is allowed to move, and only forwards:
    `todo -> in_progress` (the owner picked the task up after the wake was
    queued). Every other component is proven unchanged by rolling `status` back
    to what the event carried and requiring the rebuilt key to reproduce the
    queued key exactly. Anything else -- including a status the snapshot spells
    differently -- fails closed and stales the wake.
    """
    reason = str(event.get("reason") or "")
    if reason not in {REASON_OWNED_READY, REASON_OWNED_IN_PROGRESS}:
        return False

    queued_key = str(event.get("event_key") or "")
    if not queued_key:
        return False

    drifted, _queued_branch, _current_branch = _queued_event_branch_drifted(event, task)
    if drifted:
        return False

    queued_task = (event.get("metadata") or {}).get("task") or event.get("task") or {}
    queued_status = str(queued_task.get("status") or "").strip().lower()
    if str(task.get("status") or "").strip().lower() != "in_progress":
        return False
    if queued_status not in {"todo", "in_progress"}:
        return False

    target = str(
        event.get("target_display_name")
        or display_name_for(config, str(event.get("target_agent") or ""))
    )
    probe = dict(task)
    probe["status"] = queued_status
    rebuilt_key = str(build_dispatch_event(probe, target, reason, task_map).get("key") or "")
    return bool(rebuilt_key) and rebuilt_key == queued_key

@_entrypoint

def stale_dispatch_skip_message(config: dict[str, Any], event: dict[str, Any], task_map: dict[str, dict[str, Any]]) -> str | None:
    reason = str(event.get("reason") or "")
    if not is_execution_dispatch_reason(reason):
        return None

    expected_key = current_dispatch_event_key(config, event, task_map)
    task_id = str(event.get("task_id") or "unknown task")
    task = task_map.get(task_id) or {}
    owner = str(task.get("owner") or "")
    target = str(event.get("target_display_name") or display_name_for(config, str(event.get("target_agent") or "")))
    task_status = str(task.get("status") or "").lower()

    dependency_done_statuses = normalized_status_set(
        ready_dispatch_settings(config).get("dependency_done_statuses"), ["done"]
    )
    dependency_ready = (
        dependencies_satisfied(task, task_map, dependency_done_statuses)
        if task
        and reason
        in {
            REASON_OWNED_READY,
            REASON_OWNED_IN_PROGRESS,
            REASON_HELPER_CLAIM,
        }
        else True
    )

    # Finalize is an immutable closeout for an already merged PR, not executable
    # task work. Its event is deliberately not subject to the dependency gate;
    # only execution and helper dispatches must be stopped when dependencies
    # become incomplete after their event was queued.
    if not dependency_ready and reason in {
        REASON_OWNED_READY,
        REASON_OWNED_IN_PROGRESS,
        REASON_HELPER_CLAIM,
    }:
        return (
            f"Skipped stale queued wake event for {task_id}: task state changed; "
            "dependency gate is not satisfied."
        )

    # A queue event carries the eligibility decision made when it was queued.
    # If the role/provider policy changed in between -- or the task acquired a
    # `task_class` that the policy scopes differently -- launching now would run
    # a lane the current policy excludes, and no later gate re-asks: the worker
    # would already be executing. Re-checking exactly the policy (rather than the
    # whole dispatch predicate) keeps this to the one thing that can go stale
    # here without any other state changing.
    if task:
        policy_reason = role_provider_block_reason(
            config, target, role=dispatch_reason_role(reason), task=task
        )
        if policy_reason:
            return (
                f"Skipped stale queued wake event for {task_id}: role/provider policy no "
                f"longer permits this dispatch: {policy_reason}"
            )
        drifted, queued_branch, current_branch = _queued_event_branch_drifted(event, task)
        if drifted:
            return (
                f"Skipped stale queued wake event for {task_id}: task branch changed "
                f"after the wake-up was queued ({queued_branch or '(unset)'} -> {current_branch or '(unset)'})."
            )

    if reason == REASON_HELPER_CLAIM:
        dispatched_task = (event.get("metadata") or {}).get("task") or event.get("task") or {}
        dispatched_claim = dispatched_task.get("helper_execution_lease")
        if not isinstance(dispatched_claim, dict) or not dispatched_claim:
            return f"Skipped stale queued wake event for {task_id}: event carries no helper execution lease."
        current_claim = task.get("helper_execution_lease")
        if not isinstance(current_claim, dict) or not current_claim:
            return f"Skipped stale queued wake event for {task_id}: task has no active helper execution lease."
        if not helper_claim_is_live(current_claim):
            return f"Skipped stale queued wake event for {task_id}: task helper execution lease has expired."
        try:
            dispatched_gen = int(dispatched_claim.get("generation"))
            current_gen = int(current_claim.get("generation"))
        except (TypeError, ValueError):
            return f"Skipped stale queued wake event for {task_id}: invalid helper claim generation."
        if dispatched_gen != current_gen:
            return f"Skipped stale queued wake event for {task_id}: helper claim generation mismatch (queued {dispatched_gen}, current {current_gen})."
        if normalize_agent_id(str(dispatched_claim.get("claimed_by") or "")) != normalize_agent_id(str(current_claim.get("claimed_by") or "")):
            return f"Skipped stale queued wake event for {task_id}: helper claimant mismatch."
        if normalize_agent_id(str(current_claim.get("claimed_by") or "")) != normalize_agent_id(target):
            return f"Skipped stale queued wake event for {task_id}: task is claimed by another helper."
        if task_status not in {"todo", "in_progress"}:
            return f"Skipped stale queued wake event for {task_id}: task status {task_status} is not eligible for helper execution."

        if expected_key is None:
            if task_status in {"todo", "in_progress"} and dependency_ready:
                return None
            return f"Skipped stale queued wake event for {task_id}: task is no longer eligible for {reason}."

        queued_key = str(event.get("event_key") or "")
        if queued_key and queued_key != expected_key:
            if task_status in {"todo", "in_progress"} and dependency_ready:
                return None
            return f"Skipped stale queued wake event for {task_id}: task state changed after the wake-up was queued."
        return None

    if expected_key is None:
        if owner == target and dependency_ready and _owner_status_promotion_is_only_drift(
            config, event, task, task_map
        ):
            return None
        return f"Skipped stale queued wake event for {task_id}: task is no longer eligible for {reason}."

    queued_key = str(event.get("event_key") or "")
    if queued_key and queued_key != expected_key:
        if owner == target and dependency_ready and _owner_status_promotion_is_only_drift(
            config, event, task, task_map
        ):
            return None
        return f"Skipped stale queued wake event for {task_id}: task state changed after the wake-up was queued."

    return None

def _dispatch_branch_head(task: dict[str, Any], task_id: str) -> str | None:
    """The head an event key names: origin's now, or the one this poll already read."""
    if _OBSERVED_BRANCH_HEAD in task:
        return task[_OBSERVED_BRANCH_HEAD]
    return resolve_task_progress_head(task_id)


def _observed_review_submission(task: dict[str, Any]) -> dict[str, Any]:
    """Read the observed review submission binding from one canonical task record.

    Extracts ``remote_sha`` (as ``review_head``), ``source_base``, and
    ``source_head`` directly from ``task["review_submission"]`` plus
    ``pre_review_at`` from ``runtime_ai_status.current_pre_review(task)``
    (explicitly ``None`` when no current pre-review holds). Missing or blank
    fields remain ``None`` and are never fabricated from ``pre_review_binding``
    or branch heads.
    """
    submission = task.get("review_submission")
    if not isinstance(submission, dict):
        submission = {}

    def _observed_str(value: Any) -> str | None:
        if isinstance(value, str):
            cleaned = value.strip()
            return cleaned or None
        return None

    note = runtime_ai_status.current_pre_review(task)
    raw_pre_review_at = note.get("at") if isinstance(note, dict) else None
    pre_review_at = (
        raw_pre_review_at.strip() or None
        if isinstance(raw_pre_review_at, str)
        else raw_pre_review_at
    )
    return {
        "review_head": _observed_str(submission.get("remote_sha")),
        "source_base": _observed_str(submission.get("source_base")),
        "source_head": _observed_str(submission.get("source_head")),
        "pre_review_at": pre_review_at,
    }


def _ready_dispatch_signature(
    task: dict[str, Any],
    reason: str,
    task_map: dict[str, dict[str, Any]],
    *,
    observed_review: dict[str, Any] | None = None,
) -> str:
    # `last_update` is deliberately excluded. Notes, status-check retries, and
    # generated-view synchronization may update that timestamp after a wake is
    # queued without changing who may execute the task. Role/status/dependency
    # changes below remain part of the key and still invalidate stale execution
    # wakes. Finalize is different: it closes an already merged PR at an
    # immutable approved head, so a dependency edge update must not invalidate
    # or duplicate that closeout event.
    #
    # Review-ready dispatches bind the full observed submission tuple
    # (`review_head`, `source_base`, `source_head`, `pre_review_at`) instead of
    # `branch_head`, so a deleted/merged branch still keeps its exact source
    # identity and a base-only change always produces a new key.
    #
    # For non-review dispatches, `branch_head` is included so that a worktree
    # lease block recorded against an old branch head invalidates the moment
    # the head changes (new push, worktree cleanup). Without it, the block's
    # dispatch_signature matched forever — even after the underlying problem was
    # fixed — and the task sat blocked for the full debounce window (30 min /
    # 1 h escalated) instead of recovering immediately.
    signature: dict[str, Any] = {
        "task_id": task.get("id"),
        "status": task.get("status"),
        "reason": reason,
        "owner": task.get("owner"),
        "reviewer": task.get("reviewer"),
    }
    if reason == REASON_REVIEW_READY:
        observed = (
            observed_review
            if observed_review is not None
            else _observed_review_submission(task)
        )
        signature.update(observed)
    else:
        task_id = str(task.get("id") or "")
        try:
            branch_head = _dispatch_branch_head(task, task_id) if task_id else None
        except Exception:
            branch_head = None
        signature["branch_head"] = branch_head
    if reason == REASON_HELPER_CLAIM:
        claim = task.get("helper_execution_lease") or {}
        signature["helper_claim"] = {
            "claimed_by": normalize_agent_id(str(claim.get("claimed_by") or "")),
            "generation": int(claim.get("generation", 0) or 0),
        }
    if reason != REASON_OWNED_FINALIZE:
        signature.update(
            {
                "depends_on": list(task.get("depends_on", []) or []),
                "dependency_signature": task_dependency_signature(task, task_map),
            }
        )
    return json.dumps(signature, sort_keys=True, ensure_ascii=True)


@_entrypoint

def ready_dispatch_signature(task: dict[str, Any], reason: str, task_map: dict[str, dict[str, Any]]) -> str:
    return _ready_dispatch_signature(task, reason, task_map)

LEASE_BLOCK_RETRY_AFTER_SECONDS = 1800.0
# An escalated block retries far more slowly, but it does still retry. See
# `worktree_block_still_matches_dispatch` for why never retrying cannot work.
ESCALATED_LEASE_BLOCK_RETRY_AFTER_SECONDS = 3600.0


def lease_block_retry_after_seconds(config: dict[str, Any]) -> float:
    try:
        value = float(worker_runtime_settings(config).get("lease_block_retry_after_seconds", LEASE_BLOCK_RETRY_AFTER_SECONDS))
    except (TypeError, ValueError):
        return LEASE_BLOCK_RETRY_AFTER_SECONDS
    return value if value > 0 else LEASE_BLOCK_RETRY_AFTER_SECONDS


def _worktree_lease_block_entry(state: dict[str, Any] | None, task: dict[str, Any]) -> dict[str, Any] | None:
    task_id = str(task.get("id") or "")
    entry = ((state or {}).get("worker_worktree_lease_blocks") or {}).get(normalize_agent_id(task_id) or task_id)
    return entry if isinstance(entry, dict) else None


@_entrypoint
def worktree_block_still_matches_dispatch(
    state: dict[str, Any],
    task: dict[str, Any],
    reason: str,
    task_map: dict[str, dict[str, Any]],
    *,
    retry_after_seconds: float = LEASE_BLOCK_RETRY_AFTER_SECONDS,
    config: dict[str, Any] | None = None,
    target_agent: str | None = None,
) -> bool:
    """Do not recreate an identical wake after a fail-closed worktree block.

    Any ownership, lifecycle, dependency or branch-state update changes the
    dispatch signature and makes the task eligible again.  This preserves
    automatic recovery without burning a provider slot every supervisor tick.

    The signature alone is not enough to guarantee that recovery. A task parked
    in `in_progress` under a stable owner never changes signature, so the block
    suppressed the only thing that could have cleared it - the lease attempt -
    and the task waited forever. On 2026-08-17 six worktrees jammed this way and
    the fleet ran nothing at all for ten hours. Expire the suppression instead:
    retry once the window elapses, so a repaired or repairable worktree comes
    back on its own while a genuinely stuck one still costs one attempt per
    window rather than one per tick.
    """
    entry = _worktree_lease_block_entry(state, task)
    if entry is None:
        return False
    if str(entry.get("dispatch_signature") or "") != ready_dispatch_signature(task, reason, task_map):
        return False
    # Verified repaired means the workspace preparation would accept the task
    # now. Without the config that names the repository and branch nothing can
    # be verified, so the block stands and only its window or signature expire it.
    if config is not None and takeover_readiness(config, state, target_agent, task, reason).lease_refusal is None:
        return False
    if entry.get("escalated"):
        # An escalated block retries on a much longer window -- it does not stop.
        #
        # Suppressing escalated blocks outright was the previous behaviour, on
        # the reasoning that the entry "resets whenever `refresh_status`
        # differs". That escape hatch is unreachable on its own: `refresh_status`
        # is only rewritten by a lease attempt, and suppression is exactly what
        # prevents the lease attempt. What actually cleared these blocks was the
        # *other* escape -- an unrelated event happening to change the dispatch
        # signature (a reviewer reopening the task, a status transition). So the
        # block did lift eventually, but only by luck of external traffic, and
        # the advice written onto the task record -- "an owner must repair the
        # worktree" -- described a repair that nothing would look at.
        #
        # On 2026-08-22 three tasks sat escalated for four to seven hours with
        # eleven idle slots and zero running workers. Cleaning one worktree by
        # hand changed nothing; it took an unrelated review reopen to unjam it.
        # A task parked in `in_progress` under a stable owner is precisely the
        # shape with no such traffic -- the same case the non-escalated window
        # above already calls out.
        #
        # Escalation should mean "cost one attempt an hour instead of one a
        # tick", not "wait for unrelated traffic". Against a 180s tick that is
        # twenty times cheaper than the ordinary window, which is what the
        # 2026-08-19 livelock was actually about, while letting a repaired
        # worktree recover on its own.
        retry_after_seconds = max(retry_after_seconds, ESCALATED_LEASE_BLOCK_RETRY_AFTER_SECONDS)
    blocked_at = parse_runtime_timestamp(str(entry.get("last_at") or "") or None)
    if blocked_at is None:
        return True
    return (datetime.now(UTC) - blocked_at).total_seconds() < retry_after_seconds


#: Finalize runs that ended normally and left their card open, keyed by task id.
#: Top-level runtime state, so `migrate_state` carries it across restarts.
FINALIZE_HOLDS_KEY = "finalize_repeat_holds"

#: What the card asks for. A supervisor correcting the instruction that blocks a
#: closeout edits these, or leaves a note; either has to wake the owner at once.
FINALIZE_DEFINITION_FIELDS = (
    "title",
    "summary",
    "summary_zh",
    "phase",
    "acceptance",
    "artifacts",
    "owned_paths",
    "forbidden_paths",
    "source_docs",
    "verification",
    "assignment_note",
    "review_notes_zh",
    "supervisor_retry",
)


def finalize_conditions(task: dict[str, Any], task_map: dict[str, dict[str, Any]]) -> dict[str, Any]:
    """Everything on the board that could let another finalize run end differently.

    `next`, `last_update` and the activity log are left out on purpose: the
    worker's report and the dispatcher's own launch and recovery records land
    there, so counting them would let a run re-arm itself by reporting that
    nothing changed. Only a note by the reviewer, Human/Ops or the Orchestrator
    is an instruction. The launch record is a note too, but signed as the owner.
    One event is decided once: a later decision on the same event has a new note
    ID but is not a new instruction, however many were decided in between.

    Not `ready_dispatch_signature`: that one ignores dependencies for finalize
    and includes the branch head, which reads as None whenever the remote cannot
    be reached. The approved head is the version a closeout is bound to.
    """
    owner = normalize_agent_id(str(task.get("owner") or ""))
    reviewer = normalize_agent_id(str(task.get("reviewer") or ""))
    authorities = {normalize_agent_id(name) for name in runtime_ai_status.NON_WORKER_ACTORS} | {reviewer}
    task_id = str(task.get("id") or "").strip()
    notes = task.get("note_history")
    instruction = None
    decided: set[tuple[str, str, int]] = set()
    for note in notes if isinstance(notes, list) else []:
        if (
            not isinstance(note, dict)
            or normalize_agent_id(str(note.get("agent") or "")) not in authorities - {owner, ""}
        ):
            continue
        source = runtime_ai_status.orchestrator_note_decided_ref(note, task_id)
        if source is not None:
            if source in decided:
                continue
            decided.add(source)
        instruction = note.get("event_id")
    definition = {field: task.get(field) for field in FINALIZE_DEFINITION_FIELDS}
    submission = task.get("review_submission")
    submission = submission if isinstance(submission, dict) else {}
    return {
        "status": str(task.get("status") or "").strip().lower(),
        "owner": owner,
        "reviewer": reviewer,
        "approved_head": task.get("approved_head"),
        "pr": [task.get("pr_number"), task.get("pr_url"), *(submission.get(key) for key in ("pr_number", "remote_sha", "verified_at"))],
        "dependencies": task_dependency_signature(task, task_map),
        "instruction": instruction,
        "definition": hashlib.sha256(
            json.dumps(definition, sort_keys=True, ensure_ascii=True, default=str).encode("utf-8")
        ).hexdigest(),
    }


def _finalize_hold_entry(
    config: dict[str, Any], state: dict[str, Any], task: dict[str, Any]
) -> dict[str, Any] | None:
    """The hold left by this task's last finalize run, stored or not yet stored.

    Only a run that ended normally leaves one. A quota banner, a signal, a
    failure or a refused lease says nothing about whether the card can close, so
    those keep the retry rules they already have.

    The conditions are the ones the run was dispatched with, not the ones found
    when it ended: an instruction that arrived while it was running is one it
    may never have read.
    """
    task_id = str(task.get("id") or "")
    stored = (state.get(FINALIZE_HOLDS_KEY) or {}).get(task_id)
    stored = stored if isinstance(stored, dict) else None
    runs = [
        worker
        for worker in (state.get("workers") or {}).values()
        if isinstance(worker, dict)
        and str(worker.get("task_id") or "") == task_id
        and (worker.get("request_snapshot") or {}).get("reason") == REASON_OWNED_FINALIZE
    ]
    if not runs:
        return stored
    run = max(runs, key=lambda worker: (str(worker.get("started_at") or ""), str(worker.get("run_id") or "")))
    if stored is not None and stored.get("run_id") == run.get("run_id"):
        return stored
    conditions = worker_dispatch_task_snapshot(run).get("finalize_conditions")
    # The poll settles a zero exit on an approved card as completed without
    # reading its log, and the banner scan refuses settled runs because it may
    # pause a provider. This only asks what the log says, so it hands the scan
    # the run as it was before settling, on a copy.
    if (
        run.get("status") != "completed"
        or not isinstance(conditions, dict)
        or not is_structured_successful_worker(run)
        or detect_zero_exit_provider_quota_banner(config, {**run, "status": "running"})
    ):
        return stored
    conditions = dict(conditions)
    pr_ci = conditions.pop("pr_ci", None)
    unchanged = stored is not None and not stored.get("released") and stored.get("conditions") == conditions
    now = datetime.now(UTC)
    ended_at = parse_runtime_timestamp(str(run.get("last_event_at") or "") or None) or now
    return {
        "run_id": run.get("run_id"),
        "conditions": conditions,
        "pr_ci": pr_ci,
        "last_at": min(ended_at, now).isoformat().replace("+00:00", "Z"),
        "count": int(stored.get("count") or 0) + 1 if unchanged else 1,
        "released": False,
    }


def finalize_repeat_is_held(
    config: dict[str, Any],
    state: dict[str, Any],
    task: dict[str, Any],
    task_map: dict[str, dict[str, Any]],
) -> bool:
    """Whether waking the finalize owner now would only repeat its last run.

    Same shape as `worktree_block_still_matches_dispatch`: unchanged conditions
    suppress the wake for one retry window, never for good. The first repeat
    waits the lease window and later ones the escalated window, which is also
    the cap whatever the configured lease window is.
    """
    entry = _finalize_hold_entry(config, state, task)
    if entry is None or entry.get("released") or entry.get("conditions") != finalize_conditions(task, task_map):
        return False
    last_at = parse_runtime_timestamp(str(entry.get("last_at") or "") or None)
    if last_at is None:
        return False
    retry_after_seconds = ESCALATED_LEASE_BLOCK_RETRY_AFTER_SECONDS
    if int(entry.get("count") or 0) <= 1:
        retry_after_seconds = min(retry_after_seconds, lease_block_retry_after_seconds(config))
    return (datetime.now(UTC) - last_at).total_seconds() < retry_after_seconds


def _sync_finalize_holds(
    config: dict[str, Any], state: dict[str, Any], task_map: dict[str, dict[str, Any]]
) -> None:
    """Persist this tick's holds and release those whose conditions moved.

    A released entry stays until its card leaves the board. It remembers which
    run it came from, so a card that changes and then changes back is not held
    again by the same old run while that run is still in the worker history.
    """
    holds: dict[str, Any] = {}
    stored = state.get(FINALIZE_HOLDS_KEY) or {}
    for task_id, task in task_map.items():
        entry = _finalize_hold_entry(config, state, task)
        if entry is None:
            continue
        if entry.get("conditions") != finalize_conditions(task, task_map):
            entry["released"] = True
        holds[task_id] = entry
        if not entry["released"] and (stored.get(task_id) or {}).get("run_id") != entry["run_id"]:
            write_activity_log(
                config,
                {
                    "type": "finalize_repeat_deferred",
                    "task_id": task_id,
                    "worker_run_id": entry["run_id"],
                    "consecutive_runs": entry["count"],
                    "message": (
                        f"Finalize run for {task_id} ended normally and the card is still open. It is not woken "
                        "again until an instruction, status, role, approved head, dependency, PR or CI "
                        "changes, or the retry window ends."
                    ),
                },
            )
    if holds or stored:
        state[FINALIZE_HOLDS_KEY] = holds


def _release_finalize_hold_on_pr_ci(
    state: dict[str, Any], task_id: str, pr_status: str | None, ci_status: str
) -> None:
    """Release a hold once GitHub reports another PR or CI state than at dispatch.

    An unanswered read is not a change: treating it as one would wake the owner
    on every network fault.
    """
    entry = (state.get(FINALIZE_HOLDS_KEY) or {}).get(task_id)
    if not isinstance(entry, dict) or not pr_status or ci_status == "unknown":
        return
    observed = [str(pr_status).strip().upper(), ci_status]
    if entry.get("pr_ci") is None:
        entry["pr_ci"] = observed
    elif entry["pr_ci"] != observed:
        entry["released"] = True


@_entrypoint
def escalated_lease_block(state: dict[str, Any], task: dict[str, Any]) -> dict[str, Any] | None:
    """The lease block that has stopped this task's dispatch, if there is one."""
    entry = _worktree_lease_block_entry(state, task)
    return entry if entry is not None and entry.get("escalated") else None

@_entrypoint

def build_dispatch_event(task: dict[str, Any], target_agent: str, reason: str, task_map: dict[str, dict[str, Any]]) -> dict[str, Any]:
    task_id = str(task.get("id") or "").strip()
    head = (
        str(task.get("head") or "").strip() or None
        if "head" in task
        else _dispatch_branch_head(task, task_id)
    )
    def _nonneg(val: Any) -> int:
        try:
            return max(0, int(val or 0))
        except (TypeError, ValueError):
            return 0

    task_payload = {
        "id": task_id,
        "status": str(task.get("status") or "").strip().lower(),
        "owner": normalize_agent_id(str(task.get("owner") or "")),
        "reviewer": normalize_agent_id(str(task.get("reviewer") or "")),
        "priority": str(task.get("priority") or "").strip().upper(),
        "title": str(task.get("title") or task.get("summary") or "").strip(),
        "task_class": str(task.get("task_class") or "").strip().lower(),
        "review_reopen_count": _nonneg(task.get("review_reopen_count")),
        "review_churn_reassigned_at_count": _nonneg(task.get("review_churn_reassigned_at_count")),
        "next": " ".join(str(task.get("next") or "").split()),
        "head": head,
        "pr_url": str(task.get("pr_url") or task.get("pr") or "").strip() or None,
        "artifacts": list(task.get("artifacts", []) or []),
        "last_update": task.get("last_update"),
    }
    if "branch" in task:
        task_payload["branch"] = str(task.get("branch") or "").strip() or None
    for key in (
        "auto_generated",
        "helper_parent",
        "helper_kind",
        "mutates_canonical",
        "auto_created_by",
        "helper_execution_lease",
    ):
        if key in task:
            task_payload[key] = task.get(key)
    observed_review: dict[str, Any] | None = None
    if reason == REASON_REVIEW_READY:
        observed_review = _observed_review_submission(task)
        task_payload.update(observed_review)
    if reason == REASON_OWNED_FINALIZE:
        task_payload["finalize_conditions"] = finalize_conditions(task, task_map)
    signature = _ready_dispatch_signature(
        task, reason, task_map, observed_review=observed_review
    )
    return {
        "key": f"dispatcher:{target_agent}:{task.get('id')}:{reason}:{signature}",
        "task_id": task.get("id"),
        "target_agent": target_agent,
        "reason": reason,
        "task": task_payload,
    }

@_entrypoint

def dispatch_discussion_planning(
    config: dict[str, Any],
    state: dict[str, Any],
    planning_state: dict[str, Any] | None = None,
    provider_report: dict[str, Any] | None = None,
) -> bool:
    planning_state = planning_state or load_discussion_planning_state()
    if not discussion_planning_is_active(planning_state):
        return False
    paths = config.get("paths", {}) or {}
    if not paths.get("event_queue") or not paths.get("activity_log"):
        return False

    active_statuses = active_worker_statuses(config)
    active_agents, _active_task_agents = active_worker_indexes(state, active_statuses, config)
    pending_agents, _pending_task_agents, pending_event_keys = outstanding_delivery_indexes(config, state)
    changed = False

    for agent_name, readout in (planning_state.get("readouts", {}) or {}).items():
        agent_id = normalize_agent_id(agent_name)
        if not agent_id or agent_id not in config.get("agents", {}):
            continue
        if agent_auto_dispatch_block_reason(config, state, agent_id, provider_report):
            continue
        readout_status = str((readout or {}).get("status") or "").lower()
        if readout_status in {"submitted", "accepted"}:
            continue
        if agent_id in active_agents or agent_id in pending_agents:
            continue
        reason = "discussion_planning_baton_dispatch" if str(planning_state.get("baton_owner") or "") == agent_name else "discussion_planning_readout_dispatch"
        event_key = (
            f"discussion:{planning_state.get('session_id')}:{agent_name}:{reason}:"
            f"round-{planning_state.get('current_round', 0)}:{planning_state.get('consensus_status', 'not_started')}"
        )
        if event_key in pending_event_keys:
            continue
        queued_event_key = queue_discussion_planning_event(config, planning_state, agent_name=agent_name, reason=reason)
        pending_event_keys.add(queued_event_key)
        changed = True

    return changed

def configured_worker_slot_total(config: dict[str, Any]) -> int:
    """How many worker processes this configuration can actually run at once."""
    agents = config.get("agents", {}) or {}
    return sum(1 for agent in agents.values() if isinstance(agent, dict) and agent.get("slot_id"))


def default_max_dispatches_per_tick(config: dict[str, Any]) -> int:
    """Enough dispatches to fill every slot the configuration declares.

    A fixed cap is a second limit on top of the one that already exists: slots
    already bound concurrency, and `agent_dispatch_capacity` already refuses to
    exceed them. Capping ticks as well only decides how *slowly* free capacity
    is taken up.

    On 2026-08-20 the two compounded. Eleven slots were configured, the cap was
    3, and the poll interval was 300s - so at most three workers could start
    every five minutes, while workers finish in one to five. The fleet sat at a
    fraction of its capacity with eligible work on the board, and an operator
    had to keep prodding it.

    So the default is the slot total. An operator who wants a smaller batch can
    still say so; nothing here overrides an explicit setting.
    """
    return max(4, configured_worker_slot_total(config))


@_entrypoint

def report_narrowed_helper_claimable_statuses(
    config: dict[str, Any],
    state: dict[str, Any],
    settings: dict[str, Any] | None = None,
) -> bool:
    """Name the statuses an explicit runtime config keeps out of helper claims.

    `ready_dispatch_settings` seeds `claimable_statuses` with `setdefault`, so a
    value already present in the control plane's `config.json` wins outright --
    and that file is deliberately not in the repository. Widening the default
    here therefore reaches every test and no production tick, which is exactly
    the shape of a green suite sitting over a feature that never shipped.

    An explicit operator value is the operator's, so this does not repair the
    gap. It reports it once per configuration change, so the difference between
    "helper claims are off for orphaned tasks" and "helper claims are broken"
    is legible from the activity log instead of from reading two files.
    """
    settings = settings if settings is not None else ready_dispatch_settings(config)
    helper_settings = settings.get("helper_execution_lease", {}) or {}
    if not helper_settings.get("enabled", True):
        return False

    configured = {
        str(value).strip().lower()
        for value in (helper_settings.get("claimable_statuses") or [])
    }
    missing = sorted(
        {str(value).strip().lower() for value in DEFAULT_HELPER_CLAIMABLE_STATUSES} - configured
    )
    signature = ",".join(missing)

    dispatch_state = state.setdefault("ready_dispatcher", {})
    if dispatch_state.get("helper_claimable_status_gap", "") == signature:
        return False
    previous = dispatch_state.get("helper_claimable_status_gap")
    dispatch_state["helper_claimable_status_gap"] = signature

    if missing:
        write_activity_log(
            config,
            {
                "type": "helper_claim_statuses_narrowed",
                "message": (
                    "Runtime config pins ready_dispatcher.helper_execution_lease."
                    f"claimable_statuses to {sorted(configured)}, so a helper lease can "
                    f"never reach a task in {missing}. Add it to the control plane's "
                    ".orchestrator/config.json to turn on orphaned-task recovery."
                ),
                "detail": {"configured": sorted(configured), "missing": missing},
            },
        )
    elif previous:
        write_activity_log(
            config,
            {
                "type": "helper_claim_statuses_narrowed_cleared",
                "message": (
                    "Runtime config now allows every default helper-claimable status: "
                    f"{sorted(configured)}."
                ),
                "detail": {"configured": sorted(configured)},
            },
        )
    return True


def _commit_advisory_status_transition(
    config: dict[str, Any],
    status: dict[str, Any],
    activity_event: dict[str, Any] | None = None,
) -> bool:
    """Commit an advisory diagnostic transition and ensure status is confirmed fresh.

    Returns True if the transition committed (or if refreshed canonical status was
    successfully reloaded into `status`), and False if freshness could not be confirmed
    (in which case dispatch from this snapshot must be suppressed).
    """
    committed = commit_canonical_task_transition(config, status)
    if committed:
        if activity_event:
            try:
                write_activity_log(config, activity_event)
            except Exception:
                pass
        return True
    try:
        fresh = load_status(config)
        schema = config.get("schema", {}) or {} if isinstance(config, dict) else {}
        tasks_path = schema.get("tasks_path", "tasks")
        if fresh is not status and isinstance(fresh, dict) and tasks_path in fresh:
            sync_status_snapshot_dict(config, status, fresh)
            return True
        elif isinstance(fresh, dict) and tasks_path in fresh:
            return True
    except Exception:
        pass
    return False


@_entrypoint

def dispatch_ready_tasks(
    config: dict[str, Any],
    state: dict[str, Any],
    provider_report: dict[str, Any] | None = None,
    agent_ids_override: list[str] | None = None,
    max_dispatches_override: int | None = None,
) -> bool:
    settings = ready_dispatch_settings(config)
    if not settings.get("enabled", True):
        return False

    status = load_status(config)
    schema = config.get("schema", {})
    tasks_path = schema.get("tasks_path", "tasks")
    task_id_field = schema.get("task_id_field", "id")
    owner_field = schema.get("assignee_field", "owner")
    reviewer_field = schema.get("reviewer_field", "reviewer")

    metadata_repaired = repair_open_task_metadata(config, status)
    if metadata_repaired:
        status = load_status(config)
    review_states_repaired = repair_unsubmitted_review_tasks(config, status, state)
    if review_states_repaired:
        status = load_status(config)

    tasks = [task for task in status.get(tasks_path, []) if task.get(task_id_field)]
    task_map = {task.get(task_id_field): task for task in tasks}

    claims_released, claims_committed = release_dead_helper_claims(config, state, status)
    if not claims_committed:
        # The leases are already popped out of the in-memory `status`; carrying
        # that unpersisted view into the dispatch loop would hand out slots
        # against leases that are still live on disk. Abort the tick instead.
        return metadata_repaired or review_states_repaired
    if claims_released:
        status = load_status(config)
        tasks = [task for task in status.get(tasks_path, []) if task.get(task_id_field)]
        task_map = {task.get(task_id_field): task for task in tasks}
    review_statuses = normalized_status_set(settings.get("review_statuses"), ["review"])
    finalize_statuses = {str(value).lower() for value in settings.get("finalize_statuses", ["review_approved"])}
    dependency_done_statuses = {str(value).lower() for value in settings.get("dependency_done_statuses", ["done"])}
    active_statuses = active_worker_statuses(config)
    max_dispatches_per_tick = max(
        1,
        int(
            max_dispatches_override
            or settings.get("max_dispatches_per_tick")
            or default_max_dispatches_per_tick(config)
        ),
    )

    active_agents, active_task_agents = active_worker_indexes(state, active_statuses, config)
    pending_agents, pending_task_agents, pending_event_keys = outstanding_delivery_indexes(config, state)
    active_task_ids = {task_id for task_id, _agent_id in active_task_agents if task_id}
    pending_task_ids = {task_id for task_id, _agent_id in pending_task_agents if task_id}
    agent_loads = agent_dispatch_loads(config, state, active_statuses)
    active_quota_counts = active_quota_group_counts(config, state, active_statuses)
    pending_quota_counts: dict[str, int] = {}
    for event, takeable in _pending_dispatch_events(config, state, task_map):
        group = agent_quota_group_id(config, str(event.get("target_agent") or ""))
        if takeable and group:
            pending_quota_counts[group] = pending_quota_counts.get(group, 0) + 1

    changed = metadata_repaired or review_states_repaired or claims_released
    if report_narrowed_helper_claimable_statuses(config, state, settings):
        changed = True
    if reassign_tasks_after_review_churn(
        config,
        state,
        status,
        provider_report=provider_report,
        skip_task_ids=active_task_ids | pending_task_ids,
    ):
        changed = True
        status = load_status(config)
        tasks = [task for task in status.get(tasks_path, []) if task.get(task_id_field)]
        task_map = {task.get(task_id_field): task for task in tasks}

    normalized = False
    for task in tasks:
        task_id = str(task.get(task_id_field) or "")
        if not task_id or task_id in active_task_ids or task_id in pending_task_ids:
            continue
        assignment_normalized = normalize_task_assignment_integrity(config, state, status, task)
        normalized = assignment_normalized or normalized
        # Both normalizers persist from canonical disk state. Avoid letting the
        # legacy mainline guard immediately overwrite a repair using this
        # loop's stale pre-repair task object.
        if not assignment_normalized:
            normalized = normalize_mainline_task_assignment(
                config, task, task_map, status_snapshot=status,
            ) or normalized

    if normalized:
        changed = True
        status = load_status(config)
        tasks = [task for task in status.get(tasks_path, []) if task.get(task_id_field)]
        task_map = {task.get(task_id_field): task for task in tasks}

    if task_reality_reconcile_is_due(state):
        state["task_reality_reconciled_at"] = utc_now()
        if reconcile_task_reality(config, status, state):
            changed = True
            status = load_status(config)
            tasks = [task for task in status.get(tasks_path, []) if task.get(task_id_field)]
            task_map = {task.get(task_id_field): task for task in tasks}

    advance_res = advance_approved_prs_to_merge(
        config, status, finalize_statuses, busy_task_ids=active_task_ids | pending_task_ids
    )
    if advance_res is None:
        return changed
    elif advance_res:
        changed = True
        try:
            status = load_status(config)
        except Exception:
            if not isinstance(status, dict) or tasks_path not in status:
                return changed
        tasks = [task for task in status.get(tasks_path, []) if task.get(task_id_field)]
        task_map = {task.get(task_id_field): task for task in tasks}
    else:
        tasks = [task for task in status.get(tasks_path, []) if task.get(task_id_field)]
        task_map = {task.get(task_id_field): task for task in tasks}

    # Same stage, and deliberately not the per-agent loop below: the task this
    # recovers is waiting on its reviewer's slot, so gating it by that slot
    # would make the wait its own cause.
    if recover_conflicted_review_prs(
        config,
        status,
        review_statuses,
        busy_task_ids=active_task_ids | pending_task_ids,
    ):
        changed = True
        status = load_status(config)
        tasks = [task for task in status.get(tasks_path, []) if task.get(task_id_field)]
        task_map = {task.get(task_id_field): task for task in tasks}

    if recover_failed_ci_review_prs(
        config,
        status,
        review_statuses,
        busy_task_ids=active_task_ids | pending_task_ids,
    ):
        changed = True
        status = load_status(config)
        tasks = [task for task in status.get(tasks_path, []) if task.get(task_id_field)]
        task_map = {task.get(task_id_field): task for task in tasks}
    else:
        # A rejected canonical CAS resyncs `status` in place and still reports
        # no recovery, so rebuild the indices from that refreshed snapshot:
        # candidate selection must never act on the detached pre-CAS task
        # objects. When no recovery ran this rebuilds identical content from
        # the snapshot already in hand, without a second canonical read.
        tasks = [task for task in status.get(tasks_path, []) if task.get(task_id_field)]
        task_map = {task.get(task_id_field): task for task in tasks}

    _sync_finalize_holds(config, state, task_map)
    finalize_pr_ci: dict[str, list[str]] = {}

    dispatches = 0
    deferred_task_ids: set[str] = set()

    agent_sequence = (
        [normalize_agent_id(agent_id) for agent_id in agent_ids_override if normalize_agent_id(agent_id)]
        if agent_ids_override
        else dispatch_loop_agent_ids(config)
    )
    dispatch_state = state.setdefault("ready_dispatcher", {})
    try:
        dispatch_cursor = int(dispatch_state.get("dispatch_cursor", 0))
    except (TypeError, ValueError):
        dispatch_cursor = 0
    if agent_sequence:
        dispatch_cursor %= len(agent_sequence)
        agent_ids = agent_sequence[dispatch_cursor:] + agent_sequence[:dispatch_cursor]
    else:
        agent_ids = []
    considered_agents = 0
    for agent_id in agent_ids:
        if dispatches >= max_dispatches_per_tick:
            break
        considered_agents += 1
        target_agent = display_name_for(config, agent_id)
        if agent_auto_dispatch_block_reason(config, state, agent_id, provider_report):
            continue
        quota_limit = account_pool_effective_concurrency(config, state, agent_id)
        quota_group = agent_quota_group_id(config, agent_id)
        quota_used = active_quota_counts.get(quota_group, 0) + pending_quota_counts.get(quota_group, 0)
        if quota_limit is not None and quota_group and quota_used >= quota_limit:
            continue
        available_agent_slots = len(
            takeover_readiness(config, state, agent_id, provider_report=provider_report).free_slots
        )
        if available_agent_slots <= 0:
            continue
        if quota_limit is not None and quota_group:
            available_agent_slots = min(available_agent_slots, max(0, quota_limit - quota_used))
            if available_agent_slots <= 0:
                continue

        queued_for_agent = 0
        agent_deferred_task_ids: set[str] = set()
        while (
            queued_for_agent < available_agent_slots
            and dispatches < max_dispatches_per_tick
        ):
            # Sort first by the business priority carried by the task (P0..P3),
            # then by lifecycle action (review/finalize/execute), then stable board
            # order.  The previous implementation ignored task.priority entirely.
            candidates: list[tuple[int, int, int, dict[str, Any], str]] = []
            max_agent_eval_attempts = max(8, len(status.get(tasks_path, []) or []) + 1)
            eval_attempt = 0
            while eval_attempt < max_agent_eval_attempts:
                eval_attempt += 1
                resynced = False
                candidates = []
                tasks = [t for t in status.get(tasks_path, []) if t.get(task_id_field)]
                task_map = {t.get(task_id_field): t for t in tasks}
                for index, task in enumerate(tasks):
                    task_id = str(task.get(task_id_field) or "")
                    if not task_id:
                        continue
                    if pending_dispatch_failure(state, task, agent_id, config=config):
                        continue
                    if task_id in active_task_ids or task_id in pending_task_ids:
                        continue
                    if task_id in deferred_task_ids or task_id in agent_deferred_task_ids:
                        continue
                    is_sidecar_task = task_is_sidecar(task)
                    task_status = str(task.get("status") or "").lower()
                    task_owner = task.get(owner_field)
                    task_reviewer = task.get(reviewer_field)
                    norm_target = normalize_agent_id(target_agent or "")
                    norm_task_owner = normalize_agent_id(str(task_owner or ""))
                    norm_task_reviewer = normalize_agent_id(str(task_reviewer or ""))

                    if (task_id, agent_id) in active_task_agents or (task_id, agent_id) in pending_task_agents:
                        continue

                    reason = None
                    priority = None
                    if is_task_review_dispatch_eligible(
                        config,
                        task,
                        target_agent,
                        review_statuses=review_statuses,
                        finalize_statuses=finalize_statuses,
                        task_map=task_map,
                    ):
                        reason = "review_ready_dispatch"
                        priority = 0
                    elif task_status in review_statuses and norm_task_reviewer == norm_target and norm_task_owner != norm_target:
                        submission = task.get("review_submission")
                        submitted_sha = (
                            str(submission.get("remote_sha") or "").strip()
                            if isinstance(submission, dict)
                            else ""
                        )
                        is_merged_submission = bool(
                            isinstance(submission, dict)
                            and (submission.get("merged_at") or submission.get("merge_commit"))
                        )
                        current_head = None
                        try:
                            current_head = runtime_ai_status.resolve_task_sha(
                                task_id, force_refresh=True, task=task
                            )
                        except Exception:
                            current_head = None

                        pr_status = None
                        ci_status = "unknown"
                        try:
                            pr_status, ci_status = runtime_ai_status.task_pr_ci_status(task_id, task=task)
                        except Exception:
                            pass

                        msg = None
                        if not _task_dependencies_done(config, status, task, task_map):
                            msg = (
                                f"Task {task_id} is waiting for its declared dependencies; "
                                "review dispatch will recheck after they complete."
                            )
                        elif not submission or not submitted_sha:
                            msg = (
                                f"Task {task_id} is in review but has no verified review submission; "
                                "review dispatch suppressed until owner publishes via task_finalize.sh."
                            )
                        elif not is_merged_submission and not current_head:
                            msg = (
                                f"Cannot verify branch HEAD for task {task_id}; "
                                "review dispatch suppressed until remote task branch resolves."
                            )
                        elif current_head and current_head != submitted_sha:
                            msg = (
                                f"Task {task_id} remote HEAD ({current_head[:8]}) drifted from submitted review SHA "
                                f"({submitted_sha[:8]}); re-submission via task_finalize.sh required before review dispatch."
                            )
                        elif ci_status == "pending":
                            msg = f"PR for task {task_id} has CI checks pending; formal approval deferred until required CI succeeds."
                        elif ci_status == "failure":
                            msg = f"PR for task {task_id} has CI failure ({ci_status}); review dispatch suppressed until CI is repaired."
                        elif ci_status not in {"success"}:
                            msg = f"PR CI status for task {task_id} is unresolved ({ci_status}); review dispatch deferred until conclusive."
                        elif not is_merged_submission and str(pr_status or "").strip().upper() == "MERGED":
                            msg = (
                                f"PR for task {task_id} is merged but review submission was not verified as merged recovery; "
                                "resubmission via task_finalize.sh required."
                            )

                        if msg and task.get("next") != msg and "merge group" not in str(task.get("next") or "").lower():
                            task["next"] = msg
                            if _commit_advisory_status_transition(
                                config,
                                status,
                                activity_event={
                                    "type": "review_dispatch_suppressed",
                                    "task_id": task_id,
                                    "message": msg,
                                },
                            ):
                                resynced = True
                                break
                            else:
                                return changed
                        continue
                    elif task_status in finalize_statuses and norm_task_owner == norm_target:
                        approved_head = task.get("approved_head")
                        current_head = None
                        try:
                            current_head = runtime_ai_status.resolve_task_checkout_sha(task, force_refresh=True)
                        except Exception as err:
                            console_log(f"Failed to resolve sha for {task_id}: {err}", quiet=SUPERVISOR_LOG_QUIET)
                        # B22: a task in a finalize status with no approved_head has no
                        # verifiable reviewed commit, so finalize dispatch fails closed
                        # here too. Pre-freeze tasks do land in this shape, but backward
                        # compatibility has to be an explicit audited migration
                        # (`ai_status.py restore_approved_head`, reviewer-only), not an
                        # automatic bypass of the control this gate exists to apply.
                        # Say so once so the operator sees why the task is parked.
                        if not approved_head:
                            msg = (
                                f"Task {task_id} is {task_status} with no reviewer-approved head; "
                                "finalize dispatch suppressed. The reviewer must attest the reviewed "
                                f"commit (`restore_approved_head {task_id} <sha> <reason>`) or send it "
                                "back for re-review."
                            )
                            if task.get("next") != msg:
                                task["next"] = msg
                                if _commit_advisory_status_transition(
                                    config,
                                    status,
                                    activity_event={
                                        "type": "approved_head_missing",
                                        "task_id": task_id,
                                        "message": msg,
                                    },
                                ):
                                    resynced = True
                                    break
                                else:
                                    return changed
                            continue

                        if not current_head or not runtime_ai_status.is_approved_head_satisfied(task, current_head, approved_head):
                            if current_head and not runtime_ai_status.is_approved_head_satisfied(task, current_head, approved_head):
                                task["status"] = "review"
                                task["last_update"] = utc_now()
                                task["next"] = (
                                    f"Branch HEAD ({current_head[:8]}) mutated after reviewer approval "
                                    f"({approved_head[:8]}); re-review required."
                                )
                                task.pop("approved_head", None)
                                if not commit_canonical_task_transition(config, status):
                                    return changed
                                changed = True
                                deferred_task_ids.add(task_id)
                                write_activity_log(
                                    config,
                                    {
                                        "type": "re-review_required",
                                        "task_id": task_id,
                                        "message": task["next"],
                                    },
                                )
                                resynced = True
                                break
                            else:
                                # B20: head unresolvable. Suppressing finalize here
                                # is correct, but doing it silently leaves the task
                                # parked in review_approved with no explanation for
                                # the operator. Emit once, not every cycle.
                                msg = (
                                    f"Cannot verify branch HEAD for task {task_id} against the "
                                    f"reviewer-approved head ({approved_head[:8]}); finalize dispatch "
                                    "suppressed until it resolves."
                                )
                                if task.get("next") != msg:
                                    task["next"] = msg
                                    if _commit_advisory_status_transition(
                                        config,
                                        status,
                                        activity_event={
                                            "type": "approved_head_unresolved",
                                            "task_id": task_id,
                                            "message": msg,
                                        },
                                    ):
                                        resynced = True
                                        break
                                    else:
                                        return changed
                            continue

                        pr_status = "UNKNOWN"
                        ci_status = "unknown"
                        try:
                            submission = task.get("review_submission") or {}
                            pr_status, ci_status = runtime_ai_status.task_pr_ci_status(
                                task_id, task=task, expected_head=approved_head,
                                expected_branch=submission.get("branch"),
                                expected_base=submission.get("base_branch"),
                            )
                        except Exception as err:
                            console_log(f"Failed to check CI status for {task_id}: {err}", quiet=SUPERVISOR_LOG_QUIET)
                        _release_finalize_hold_on_pr_ci(state, task_id, pr_status, ci_status)

                        # An obligation is an intentional per-card refusal, not a
                        # failed mandatory transaction. Keep the locked merge-gate
                        # sync, then let independent cards use this dispatch tick.
                        if _supervisor_module().task_has_unresolved_decision_obligation(
                            config, task, status=status
                        ):
                            if reassert_approved_review_gate_if_due(config, task, status=status):
                                resynced = True
                                break
                            continue

                        if ci_status == "pending":
                            now_ts = datetime.now(UTC).timestamp()
                            status_dirty = reassert_approved_review_gate_if_due(
                                config,
                                task,
                                status=status,
                                now_ts=now_ts,
                            )
                            if status_dirty:
                                # The locked sync reloaded this dict in place.
                                # Re-evaluate its status, PR and approved head:
                                # this CI probe belongs to the prior snapshot,
                                # not the newly loaded revision we could commit.
                                resynced = True
                                break
                            submission = task.get("review_submission") or {}
                            candidate = {
                                "repository": runtime_ai_status.task_repository_slug_safe(task),
                                "pr_number": submission.get("pr_number"),
                                "head": approved_head,
                                "branch": submission.get("branch"),
                                "base": submission.get("base_branch"),
                            }
                            start_ts = task.get("ci_pending_since_ts")
                            if task.get("ci_pending_candidate") != candidate:
                                # A legacy unbound timestamp is not evidence that
                                # this exact repository/PR/candidate has timed out.
                                start_ts = None
                            if not start_ts:
                                task["ci_pending_candidate"] = candidate
                                task["ci_pending_since_ts"] = now_ts
                                task["ci_pending_since"] = utc_now()
                                status_dirty = True
                            elif now_ts - float(start_ts) > 1800:
                                approved_key = str(approved_head or "")
                                last_requeued_ts = task.get("ci_repair_last_requeued_ts")
                                try:
                                    retry_due = (
                                        last_requeued_ts is None
                                        or now_ts - float(last_requeued_ts) >= 1800
                                    )
                                except (TypeError, ValueError):
                                    retry_due = True
                                if task.get("ci_repair_requeued_candidate") != candidate or retry_due:
                                    msg = (
                                        f"CI status for task {task_id} has been pending for over 30 minutes; "
                                        "owner requeued to refresh CI automatically."
                                    )
                                    if not requeue_task_for_ci_repair(
                                        config,
                                        status,
                                        task,
                                        message=msg,
                                        clear_approval=False,
                                        requeued_head=approved_key,
                                        requeued_candidate=candidate,
                                        now_ts=now_ts,
                                    ):
                                        return changed
                                    changed = True
                                    deferred_task_ids.add(task_id)
                                    resynced = True
                                    break
                            if status_dirty:
                                if _commit_advisory_status_transition(config, status):
                                    resynced = True
                                    break
                                else:
                                    return changed

                            continue
                        elif ci_status == "failure":
                            msg = f"CI checks for task {task_id} failed; owner requeued to repair CI before re-review."
                            if not requeue_task_for_ci_repair(
                                config,
                                status,
                                task,
                                message=msg,
                                clear_approval=True,
                            ):
                                return changed
                            changed = True
                            deferred_task_ids.add(task_id)
                            resynced = True
                            break
                        elif ci_status not in {"success", "none"}:
                            # B20: catch-all for probe states that are neither pending,
                            # failure, nor green (e.g. "unknown" when `gh` is
                            # unreachable). Fail closed, but say so once.
                            msg = (
                                f"CI status for task {task_id} is unresolved ({ci_status}); "
                                "finalize dispatch suppressed until it is conclusive."
                            )
                            if task.get("next") != msg:
                                task["next"] = msg
                                if _commit_advisory_status_transition(
                                    config,
                                    status,
                                    activity_event={
                                        "type": "ci_status_unresolved",
                                        "task_id": task_id,
                                        "message": msg,
                                    },
                                ):
                                    resynced = True
                                    break
                                else:
                                    return changed
                            continue
                        else:
                            timer_cleared = task.pop("ci_pending_since_ts", None) is not None
                            timer_cleared = (task.pop("ci_pending_since", None) is not None) or timer_cleared
                            timer_cleared = (task.pop("ci_pending_candidate", None) is not None) or timer_cleared
                            if timer_cleared:
                                if _commit_advisory_status_transition(config, status):
                                    resynced = True
                                    break
                                else:
                                    return changed

                        # CI success on an open PR is only merge readiness, not task
                        # completion. Dispatching an LLM here caused it to compose dev
                        # and create a closeout commit, invalidating the exact head the
                        # reviewer had frozen. The merge queue owns base composition;
                        # the owner finalize lane starts only after GitHub says MERGED.
                        if str(pr_status or "").strip().upper() != "MERGED":
                            # Enqueueing and explaining both belong to
                            # `advance_approved_prs_to_merge`, which runs earlier in
                            # this same call over a strictly wider set of tasks - it is
                            # not gated by owner capacity or head match. Routing here
                            # too meant a PR GitHub had just refused was retried a
                            # second time in the same tick, under a second message.
                            # This lane only has to keep the finalize worker away from
                            # the head the reviewer froze.
                            continue

                        if finalize_repeat_is_held(config, state, task, task_map):
                            continue
                        finalize_pr_ci[task_id] = [str(pr_status).strip().upper(), ci_status]
                        reason = "owned_finalize_dispatch"
                        priority = 1
                    elif task_status == "in_progress" and norm_task_owner == norm_target and dependencies_satisfied(task, task_map, dependency_done_statuses):
                        reason = "owned_in_progress_dispatch"
                        priority = 2
                    elif task_status == "todo" and norm_task_owner == norm_target and dependencies_satisfied(task, task_map, dependency_done_statuses):
                        reason = "owned_ready_dispatch"
                        priority = 3

                    if reason is None and _helper_dispatch_eligible(
                        config, state, task, target_agent, task_map, agent_loads, provider_report,
                        active_quota_counts=active_quota_counts, pending_quota_counts=pending_quota_counts,
                        dispatchable_agent_ids=agent_ids_override or None, handoffs=status.get("handoffs"),
                        status_snapshot=status,
                    ):
                        reason = REASON_HELPER_CLAIM
                        priority = 4

                    if reason is not None and not agent_can_take_task(
                        config, target_agent, task, role=dispatch_reason_role(reason)
                    ):
                        continue
                    if reason is None or priority is None:
                        continue
                    if worktree_block_still_matches_dispatch(
                        state,
                        task,
                        reason,
                        task_map,
                        retry_after_seconds=lease_block_retry_after_seconds(config),
                        config=config,
                        target_agent=target_agent,
                    ):
                        # An escalated block is terminal until something changes, so it
                        # has to appear where an owner looks. Between 2026-08-19 and
                        # 2026-08-20 this shape produced 341 blocked dispatches whose
                        # only record was an activity-log line, and every one was
                        # cleared by a person editing state by hand.
                        blocked = escalated_lease_block(state, task)
                        if blocked is not None:
                            msg = (
                                f"Dispatch for task {task_id} is stopped: the worker worktree lease has "
                                f"been blocked {blocked.get('count')} consecutive times with "
                                f"`{blocked.get('refresh_status')}`. Retrying does not clear this; an "
                                "owner must repair the worktree or correct the task record."
                            )
                            if task.get("next") != msg:
                                task["next"] = msg
                                if _commit_advisory_status_transition(
                                    config,
                                    status,
                                    activity_event={
                                        "type": "dispatch_stopped_worktree_lease",
                                        "task_id": task_id,
                                        "message": msg,
                                        "refresh_status": blocked.get("refresh_status"),
                                        "consecutive_blocks": blocked.get("count"),
                                    },
                                ):
                                    changed = True
                                    resynced = True
                                    break
                                else:
                                    return changed
                        continue

                    if is_sidecar_task:
                        priority += SIDECAR_READY_PRIORITY_OFFSET

                    event = build_dispatch_event(task, target_agent, reason, task_map)
                    if event["key"] in pending_event_keys:
                        continue
                    candidates.append((task_priority_rank(task), priority, index, task, reason))

                if not resynced:
                    break

            if resynced:
                candidates = []

            if not candidates:
                break

            candidates.sort(key=lambda item: (item[0], item[1], item[2]))
            chosen = candidates[0]
            if len(candidates) > 1:
                # The slot goes to the first candidate that could take it -- the
                # same worktree judgement preemption used to free it. Without
                # it a refused card with no block recorded yet keeps winning
                # board order, fails in preparation, and the healthy card the
                # slot was freed for never runs. Only when none can be taken
                # does the first go out, as its ordinary retry attempt.
                for candidate in candidates:
                    if (
                        takeover_readiness(config, state, target_agent, candidate[3], candidate[4]).lease_refusal
                        is None
                    ):
                        chosen = candidate
                        break
            _, _, _, candidate_task, reason = chosen
            task_id = str(candidate_task.get(task_id_field) or "")
            if not task_id:
                break

            tasks = [t for t in status.get(tasks_path, []) if t.get(task_id_field)]
            task_map = {t.get(task_id_field): t for t in tasks}
            live_task = task_map.get(task_id)
            if live_task is None:
                break

            if reason == REASON_HELPER_CLAIM:
                helper_settings = settings.get("helper_execution_lease", {}) or {}
                existing_claim = live_task.get("helper_execution_lease") or {}
                existing_claim_live = helper_claim_is_live(existing_claim)
                existing_claimant = normalize_agent_id(str(existing_claim.get("claimed_by") or ""))
                is_existing_live_for_agent = (
                    existing_claim_live and existing_claimant == normalize_agent_id(target_agent)
                )

                if not is_existing_live_for_agent:
                    remaining_tick, remaining_agent = _helper_claim_budget(
                        config, state, tasks, target_agent
                    )
                    if remaining_agent <= 0 or remaining_tick <= 0:
                        agent_deferred_task_ids.add(task_id)
                        continue

                if existing_claim_live and existing_claimant != normalize_agent_id(target_agent):
                    # Never overwrite another agent's live lease!
                    agent_deferred_task_ids.add(task_id)
                    continue

                # If this task already has a live claim for this exact agent:
                # Retain the same generation and validity rather than incrementing generation and re-writing.
                if not is_existing_live_for_agent:
                    now = datetime.now(UTC)
                    generation = int(existing_claim.get("generation", 0) or 0) + 1
                    live_task["helper_execution_lease"] = {
                        "claimed_by": target_agent,
                        "original_owner": live_task.get(owner_field),
                        "claimed_at": now.isoformat().replace("+00:00", "Z"),
                        "lease_expires_at": (
                            now + timedelta(seconds=float(helper_settings.get("lease_seconds", 1800)))
                        ).isoformat().replace("+00:00", "Z"),
                        "reason": "owner_capacity_saturated_or_dispatch_sla_exceeded",
                        "generation": generation,
                    }
                    if not commit_canonical_task_transition(config, status):
                        if existing_claim:
                            live_task["helper_execution_lease"] = existing_claim
                        else:
                            live_task.pop("helper_execution_lease", None)
                        deferred_task_ids.add(task_id)
                        fresh_loaded = False
                        try:
                            fresh = load_status(config)
                            if fresh is not status and isinstance(fresh, dict) and tasks_path in fresh:
                                sync_status_snapshot_dict(config, status, fresh)
                                fresh_loaded = True
                            elif isinstance(fresh, dict) and tasks_path in fresh:
                                fresh_loaded = True
                        except Exception:
                            fresh_loaded = False
                        if not fresh_loaded:
                            return changed
                        continue
                    tasks = [t for t in status.get(tasks_path, []) if t.get(task_id_field)]
                    task_map = {t.get(task_id_field): t for t in tasks}
                    live_task = task_map.get(task_id)
                    if (
                        live_task is None
                        or not helper_claim_is_live(live_task.get("helper_execution_lease") or {})
                        or normalize_agent_id(
                            str((live_task.get("helper_execution_lease") or {}).get("claimed_by") or "")
                        )
                        != normalize_agent_id(target_agent)
                    ):
                        agent_deferred_task_ids.add(task_id)
                        continue
                    dispatch_state["helper_dispatches_this_tick"] = (
                        int(dispatch_state.get("helper_dispatches_this_tick", 0) or 0) + 1
                    )
                    write_activity_log(
                        config,
                        {
                            "type": "helper_claim_leased",
                            "task_id": live_task.get(task_id_field),
                            "claimed_by": target_agent,
                            "owner": live_task.get(owner_field),
                            "lease_expires_at": live_task["helper_execution_lease"]["lease_expires_at"],
                            "message": "Idle capacity leased existing canonical work without changing owner.",
                        },
                    )

                claimable_statuses = {
                    str(value).lower()
                    for value in helper_settings.get("claimable_statuses", ["todo", "in_progress"])
                }
                live_status = str(live_task.get("status") or "").lower()
                live_owner = normalize_agent_id(str(live_task.get(owner_field) or ""))
                live_reviewer = normalize_agent_id(str(live_task.get(reviewer_field) or ""))
                norm_target = normalize_agent_id(target_agent or "")
                claim = live_task.get("helper_execution_lease") or {}
                claimed_by = normalize_agent_id(str(claim.get("claimed_by") or ""))
                claim_live = helper_claim_is_live(claim)
                independent = norm_target not in {live_owner, live_reviewer}

                if (
                    not helper_settings.get("enabled", True)
                    or live_status not in claimable_statuses
                    or live_status in {"review", "review_approved", "blocked", "done"}
                    or task_is_human_gate(live_task)
                    or bool(live_task.get("non_dispatchable"))
                    or _supervisor_module().task_has_unresolved_decision_obligation(
                        config, live_task, status=status
                    )
                    or is_human_gate_agent(str(live_task.get(owner_field) or ""))
                    or not dependencies_satisfied(live_task, task_map, dependency_done_statuses)
                    or not independent
                    or not claim_live
                    or claimed_by != norm_target
                ):
                    agent_deferred_task_ids.add(task_id)
                    continue
            else:
                norm_target = normalize_agent_id(target_agent or "")
                live_status = str(live_task.get("status") or "").lower()
                live_owner = normalize_agent_id(str(live_task.get(owner_field) or ""))
                live_reviewer = normalize_agent_id(str(live_task.get(reviewer_field) or ""))

                if reason == "review_ready_dispatch":
                    if live_status not in review_statuses or live_reviewer != norm_target:
                        agent_deferred_task_ids.add(task_id)
                        continue
                elif reason == "owned_finalize_dispatch":
                    if live_status not in finalize_statuses or live_owner != norm_target:
                        agent_deferred_task_ids.add(task_id)
                        continue
                elif reason == "owned_in_progress_dispatch":
                    if (
                        live_status != "in_progress"
                        or live_owner != norm_target
                        or not dependencies_satisfied(live_task, task_map, dependency_done_statuses)
                    ):
                        agent_deferred_task_ids.add(task_id)
                        continue
                elif reason == "owned_ready_dispatch":
                    if (
                        live_status != "todo"
                        or live_owner != norm_target
                        or not dependencies_satisfied(live_task, task_map, dependency_done_statuses)
                    ):
                        agent_deferred_task_ids.add(task_id)
                        continue

            if not agent_can_take_task(
                config, target_agent, live_task, role=dispatch_reason_role(reason), status=status
            ):
                agent_deferred_task_ids.add(task_id)
                continue
            if worktree_block_still_matches_dispatch(
                state,
                live_task,
                reason,
                task_map,
                retry_after_seconds=lease_block_retry_after_seconds(config),
                config=config,
                target_agent=target_agent,
            ):
                agent_deferred_task_ids.add(task_id)
                continue

            event = build_dispatch_event(live_task, target_agent, reason, task_map)
            if event["key"] in pending_event_keys:
                agent_deferred_task_ids.add(task_id)
                continue
            if reason == REASON_OWNED_FINALIZE:
                event["task"]["finalize_conditions"]["pr_ci"] = finalize_pr_ci.get(task_id)
            if queue_dispatch_event_safely(config, event):
                pending_event_keys.add(event["key"])
                pending_agents.add(agent_id)
                pending_task_ids.add(str(live_task.get(task_id_field) or ""))
                pending_task_agents.add((str(live_task.get(task_id_field) or ""), agent_id))
                agent_loads.setdefault(target_agent, []).append(dispatch_reason_priority(reason) or 9)
                if quota_group:
                    pending_quota_counts[quota_group] = pending_quota_counts.get(quota_group, 0) + 1
                changed = True
                dispatches += 1
                queued_for_agent += 1
            else:
                agent_deferred_task_ids.add(task_id)
                continue

        if dispatches >= max_dispatches_per_tick:
            break

    if agent_sequence and considered_agents and not agent_ids_override:
        dispatch_state["dispatch_cursor"] = (dispatch_cursor + considered_agents) % len(agent_sequence)
        raw_cursor_revision = dispatch_state.get("dispatch_cursor_revision", 0)
        try:
            if isinstance(raw_cursor_revision, bool):
                raise ValueError
            cursor_revision = int(raw_cursor_revision)
        except (TypeError, ValueError):
            cursor_revision = 0
        dispatch_state["dispatch_cursor_revision"] = max(0, cursor_revision) + 1
        dispatch_state["dispatch_cursor_updated_at"] = utc_now()
    dispatch_state["helper_dispatches_this_tick"] = 0
    return changed
