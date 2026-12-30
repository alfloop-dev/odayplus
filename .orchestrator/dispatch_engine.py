from __future__ import annotations

"""Dispatch-focused logic extracted from legacy supervisor."""
# ruff: noqa: F821

import contextlib
import hashlib
import json
import os
import re
import stat
import threading
import time
from collections.abc import Iterable
from functools import cached_property
from pathlib import Path
from typing import Any
from urllib.parse import quote, urlsplit

import ai_status as runtime_ai_status
import runtime_state
import worker_workspace
from common import (
    normalize_agent_id,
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
#: What one reconcile may spend, for all cards together, on checking the branches
#: its first list did not have: a second list, GitHub's record of updates, and at
#: most one last list. They share this one deadline, and none may use up the part
#: of the next. All of it runs before this tick's queue and heartbeat.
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


def _remote_branch_names(timeout_seconds: float = 60.0) -> set[str] | None:
    """Every branch that exists on `origin`, or None when it cannot be read."""
    import subprocess

    from common import ROOT as _root
    from github_bus import parse_remote_head_names, run_git_network_process

    if timeout_seconds <= 0:
        return None
    try:
        proc = run_git_network_process(
            ["-C", str(_root), "ls-remote", "--heads", "origin"], timeout_seconds=timeout_seconds
        )
    except (OSError, subprocess.SubprocessError):
        return None
    return set(parse_remote_head_names(proc.stdout or "")) if proc.returncode == 0 else None


_PR_RECORD_DEADLINE_LOCAL = threading.local()
_TASK_REALITY_PR_CURSOR: dict[str, str] = {}


def _active_pr_record_deadline() -> float | None:
    stack = getattr(_PR_RECORD_DEADLINE_LOCAL, "stack", None)
    if not stack:
        return None
    return stack[-1][0]


@contextlib.contextmanager
def _bounded_pr_record_deadline(deadline: float | None):
    stack = getattr(_PR_RECORD_DEADLINE_LOCAL, "stack", None)
    if stack is None:
        stack = []
        _PR_RECORD_DEADLINE_LOCAL.stack = stack
    stack.append((deadline, [False]))
    try:
        yield
    finally:
        stack.pop()


def _mark_pr_record_timed_out() -> None:
    stack = getattr(_PR_RECORD_DEADLINE_LOCAL, "stack", None)
    if stack:
        stack[-1][1][0] = True


def _consume_pr_record_timed_out() -> bool:
    stack = getattr(_PR_RECORD_DEADLINE_LOCAL, "stack", None)
    if not stack:
        return False
    timed_out = bool(stack[-1][1][0])
    stack[-1][1][0] = False
    return timed_out


def _pull_request_record(
    pr_number: int,
    repository: str,
    *,
    deadline: float | None = None,
) -> dict[str, Any] | None:
    """The PR's state, or None when there is no readable PR.

    `gh pr view` has no `merged` field (asking for it fails the whole call),
    so the record is read with `mergedAt` and `merged` is derived: true only
    when GitHub says MERGED and names when. A MERGED state without a merge
    time is not proof of a merge.

    The read is bound to the verified `repository` slug: without `--repo`,
    `gh` answers for whatever repository the supervisor's cwd points at, and
    a same-numbered PR there is not this task's PR. An answer for any other
    number is not an answer either.
    """
    import json as _json

    from github_bus import GitHubBusError, GitHubBusOffline, run_gh

    if not _is_repository_slug(repository):
        return None
    cmd_args = [
        "pr",
        "view",
        str(pr_number),
        "--repo",
        str(repository).strip(),
        "--json",
        "number,state,mergedAt,headRefName",
    ]
    effective_deadline = deadline if deadline is not None else _active_pr_record_deadline()
    if effective_deadline is not None and effective_deadline - time.monotonic() <= 0:
        _mark_pr_record_timed_out()
        return None
    try:
        proc = (
            run_gh(cmd_args, deadline=effective_deadline)
            if effective_deadline is not None
            else run_gh(cmd_args)
        )
    except (GitHubBusError, GitHubBusOffline) as exc:
        if effective_deadline is not None and (
            "timed out after" in str(exc).lower() or time.monotonic() >= effective_deadline
        ):
            _mark_pr_record_timed_out()
        return None
    try:
        payload = _json.loads(proc.stdout or "{}")
    except ValueError:
        return None
    if not isinstance(payload, dict):
        return None
    number = payload.get("number")
    if isinstance(number, bool) or not isinstance(number, int) or number != pr_number:
        return None
    state = str(payload.get("state") or "").strip().upper()
    payload["merged"] = state == "MERGED" and bool(str(payload.get("mergedAt") or "").strip())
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


def _this_repository_slug() -> str | None:
    """`owner/name` for this checkout's `origin`, or None when unreadable."""
    import re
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
    match = re.search(r"[:/]([^/:]+/[^/]+?)(?:\.git)?/?$", (proc.stdout or "").strip())
    return match.group(1) if match else None


def _branch_activity(repository: str, deadline: float, branch: str = "") -> list[dict[str, Any]] | None:
    """The newest branch updates GitHub recorded, or None when unreadable.

    With ``branch``, that branch's newest update alone. The record outlives a
    branch, so it also knows one pushed and deleted between two polls.
    """
    import subprocess

    from github_bus import run_gh_process

    remaining = deadline - time.monotonic()
    if remaining <= 0 or not _is_repository_slug(repository):
        return None
    ref = f"refs/heads/{branch}"
    query = f"ref={quote(ref, safe='')}&per_page=1" if branch else "per_page=100"
    try:
        proc = run_gh_process(["api", f"repos/{repository}/activity?{query}"], timeout_seconds=remaining)
        updates = json.loads(proc.stdout or "") if proc.returncode == 0 else None
    except (OSError, ValueError, subprocess.SubprocessError):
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


def _latest_live_branch_activity_time(
    updates: list[dict[str, Any]],
    ref: str,
) -> datetime | None:
    """Return the newest activity timestamp for ``ref`` only if it proves a live push."""
    matching: list[tuple[datetime, int, dict[str, Any]]] = []
    for index, update in enumerate(updates):
        if update.get("ref") != ref:
            continue
        ts = runtime_state._proven_time(update.get("timestamp"))
        if ts is None:
            return None
        matching.append((ts, -index, update))
    if not matching:
        return None
    newest_ts, _neg_index, newest = max(matching, key=lambda item: (item[0], item[1]))
    activity_type = str(newest.get("activity_type") or "").strip().lower()
    if activity_type in _LIVE_BRANCH_ACTIVITY_TYPES and _is_full_nonzero_git_oid(
        newest.get("after")
    ):
        return newest_ts
    return None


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
        parsed = urlsplit(resolved)
        scheme = (parsed.scheme or "").lower()
        if scheme not in _STANDARD_GIT_SCHEME_PORTS or parsed.query or parsed.fragment:
            return None
        host = (parsed.hostname or "").strip().lower()
        if not host or not _GITHUB_HOST_RE.match(host):
            return None
        try:
            port = parsed.port
        except ValueError:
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
    verified_place_cache: dict[tuple[Path, tuple[str, ...]], bool] | None = None,
) -> str | None:
    """Confirm local roots, leased checkout origin URLs, and registry binding match one GitHub repo."""
    from multi_repo_registry import normalized_repository_slug

    github_host = _github_api_host()
    wanted_slug = normalized_repository_slug(expected_slug)
    if (
        not github_host
        or not wanted_slug
        or not _is_repository_slug(expected_slug)
        or binding is None
        or not getattr(binding, "resolved", False)
        or getattr(binding, "root", None) is None
        or normalized_repository_slug(getattr(binding, "slug", None)) != wanted_slug
    ):
        return None
    places: list[Path] = []
    seen_places: set[Path] = set()
    candidates: list[Path] = [Path(repo_root), Path(binding.root)]
    if checkout_path is not None:
        candidates.append(Path(checkout_path))
    for candidate in candidates:
        try:
            resolved = candidate.resolve()
        except (OSError, RuntimeError, ValueError):
            return None
        if resolved not in seen_places:
            seen_places.add(resolved)
            places.append(resolved)
    expected_identity = (github_host, wanted_slug)
    for place in places:
        cache_key = (place, protected_paths)
        if verified_place_cache is not None and cache_key in verified_place_cache:
            if not verified_place_cache[cache_key]:
                return None
            continue
        urls = (
            _origin_remote_urls(place, protected_paths=protected_paths, deadline=deadline)
            if protected_paths
            else _origin_remote_urls(place, deadline=deadline)
        )
        ok = (
            urls is not None
            and all(_github_origin_identity(url) == expected_identity for url in (*urls[0], *urls[1]))
        )
        if verified_place_cache is not None:
            verified_place_cache[cache_key] = ok
        if not ok:
            return None
    return str(expected_slug).strip()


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


def _branches_ever_published(
    repository: str,
    queued_at: dict[str, datetime],
    deadline: float,
) -> dict[str, bool | None]:
    """Whether each branch was ever on origin, by GitHub's record; None is unproven.

    An empty answer alone does not say the record is complete. It counts only
    when the repository's newest updates, read without a gap, reach back past the
    moment the branch's first execution was queued and do not name the branch.
    Those are read last, so for every branch the answer holds until then.
    """
    if not queued_at:
        return {}
    now = time.monotonic()
    each_deadline = now + (deadline - now) * 0.75
    updates_of = {branch: _branch_activity(repository, each_deadline, branch) for branch in queued_at}
    recent = _branch_activity(repository, deadline)
    recent_list = recent if isinstance(recent, list) else []
    recent_refs = {update["ref"] for update in recent_list if isinstance(update.get("ref"), str)}
    published: dict[str, bool | None] = {}
    for branch, since in queued_at.items():
        if updates_of[branch] or f"refs/heads/{branch}" in recent_refs:
            published[branch] = True
        elif updates_of[branch] is None or not _history_covers_since(recent_list, since):
            published[branch] = None
        else:
            published[branch] = False
    return published


def _parse_event_id_timestamp(event_id: str) -> datetime | None:
    stamp = runtime_state._event_id_timestamp(event_id)
    return runtime_state._proven_time(stamp) if stamp else None


def _is_live_leased_initial_holder(
    config: dict[str, Any],
    state: dict[str, Any],
    task: dict[str, Any],
    task_id: str,
    event_id: str,
    expected_run_id: str,
    expected_allocation_id: str,
    *,
    expected_branch: str | None = None,
    expected_path: str | None = None,
    expected_registration: dict[str, Any] | None = None,
) -> bool:
    """Freshly confirm the single run, live PID, dual leases, and lease generation."""
    import task_reality

    if (
        str(task.get("status") or "").lower() != "in_progress"
        or task_reality.task_has_delivery_evidence(task)
        or task.get("last_reopened_at")
        or task.get("review_reopen_count")
        or (expected_branch is not None and str(task.get("branch") or "") != expected_branch)
    ):
        return False
    runs = [
        worker
        for worker in (state.get("workers") or {}).values()
        if isinstance(worker, dict) and str(worker.get("task_id") or "") == task_id
    ]
    if len(runs) != 1 or runs[0].get("run_id") != expected_run_id or runs[0].get("parent_run_id"):
        return False
    worker = runs[0]
    if worker.get("queue_event_id") != event_id:
        return False
    record = runtime_state.worker_queue_record(state, worker) or {}
    if (
        not worker_counts_as_active_capacity(config, worker)
        or not pid_is_alive(worker.get("pid"))
        or isinstance(worker.get("pending_fence"), dict)
        or runtime_state.queue_event_holders(state, event_id) != [worker]
        or worker_workspace._local_handoff_identity_refusal(config, worker, task, None, state)
        or {record.get("run_id"), record.get("lease_owner")} != {expected_run_id}
        # The event's one attempt. A reset hands the same event to a new run, and
        # the run that lost it may be gone from the history.
        or record.get("requeued_at")
        or record.get("attempt_count") != 1
        or worker.get("attempt_count") != 1
    ):
        return False
    now = datetime.now(UTC)
    for holder in (worker, record):
        expires_at = runtime_state._proven_time(holder.get("lease_expires_at"))
        if expires_at is None or expires_at <= now:
            return False
    lease = ((state.get("worker_worktrees") or {}).get("leases") or {}).get(task_id)
    if (
        not isinstance(lease, dict)
        or lease.get("last_queue_event_id") != event_id
        or lease.get(runtime_state.LEASE_ALLOCATION_ID_FIELD) != expected_allocation_id
        or lease.get(runtime_state.REMOTE_BRANCH_OBSERVED_FIELD)
        or (
            expected_branch is not None
            and (
                lease.get("branch") != expected_branch
                or worker.get("workspace_branch") != expected_branch
            )
        )
        or (
            expected_path is not None
            and (
                str(lease.get("path") or "") != expected_path
                or str(worker.get("workspace_path") or "") != expected_path
            )
        )
        or (
            expected_registration is not None
            and lease.get(runtime_state.LEASE_REGISTRATION_IDENTITY_FIELD) != expected_registration
        )
    ):
        return False
    return True


def _lease_matches_observed_branch(
    config: dict[str, Any],
    task: dict[str, Any],
    lease: Any,
    binding: Any,
    branch: str,
    *,
    expected_allocation_id: str | None = None,
    deadline: float | None = None,
) -> bool:
    """Confirm a lease belongs to this card, repo, worktree, and branch before recording publication."""
    from multi_repo_registry import canonical_repository_id_for_root

    if deadline is not None and time.monotonic() >= deadline:
        return False
    if not isinstance(lease, dict) or binding is None or not getattr(binding, "resolved", False):
        return False
    task_id_field = (config.get("schema") or {}).get("task_id_field", "id")
    task_id = str(task.get(task_id_field) or "")
    if (
        not task_id
        or lease.get("branch") != branch
        or lease.get("task_id") != task_id
        or lease.get("workspace_task_id") != task_id
    ):
        return False
    alloc_id = lease.get(runtime_state.LEASE_ALLOCATION_ID_FIELD)
    if not isinstance(alloc_id, str) or not alloc_id.strip():
        return False
    if expected_allocation_id is not None and alloc_id != expected_allocation_id:
        return False
    expected_repo_id = canonical_repository_id_for_root(
        config, binding.root, fallback=binding.repo_id or "pantheon"
    )
    if lease.get("repository_id") != expected_repo_id:
        return False
    raw_path = str(lease.get("path") or "").strip()
    if not raw_path:
        return False
    try:
        lease_path = Path(raw_path).resolve()
        repo_root = Path(binding.root).resolve()
    except (OSError, RuntimeError, ValueError):
        return False
    if not lease_path.exists() or lease_path == repo_root:
        return False
    return worker_workspace._worktree_matches_repo_common_dir(
        binding.root,
        lease_path,
        protected_paths=worker_workspace.task_protected_paths(task),
        deadline=deadline,
        env=worker_workspace.NO_NETWORK_GIT_ENV,
    )


@_entrypoint
def _load_event_queue_bounded(
    config: dict[str, Any], *, deadline: float | None = None
) -> list[dict[str, Any]] | None:
    if deadline is not None and time.monotonic() >= deadline:
        return None
    try:
        return load_event_queue(config, deadline=deadline)
    except Exception:
        return None


@_entrypoint
def _origin_config_stat_signature(
    common_dir: Path, admin_dir: Path
) -> tuple[tuple[int, int, int, int] | None, tuple[int, int, int, int] | None] | None:
    """Stat signature for ``config`` and ``config.worktree``, or None on unexpected error."""
    sig: list[tuple[int, int, int, int] | None] = []
    for cfg_path in (common_dir / "config", admin_dir / "config.worktree"):
        try:
            st = cfg_path.lstat()
        except FileNotFoundError:
            sig.append(None)
            continue
        except OSError:
            return None
        if not stat.S_ISREG(st.st_mode):
            return None
        sig.append((st.st_dev, st.st_ino, st.st_mtime_ns, st.st_size))
    return (sig[0], sig[1])


def _inspect_initial_execution(
    config: dict[str, Any],
    state: dict[str, Any],
    task: dict[str, Any],
    task_map: dict[str, dict[str, Any]],
    *,
    binding: Any = None,
    queue_events: list[dict[str, Any]] | None = None,
    deadline: float | None = None,
    detect_local_publication: bool = False,
    origin_root: Path | None = None,
    expected_repo_slug: str | None = None,
    verified_place_cache: dict[tuple[Path, tuple[str, ...]], bool] | None = None,
    repo_pass_cache: dict[tuple[Path, tuple[str, ...]], tuple[Path, list[dict[str, str]]] | None] | None = None,
) -> tuple[tuple[str, datetime, str, Path] | None, bool]:
    """Return ``(proof, local_published)`` for a card's first execution.

    ``proof`` is ``(run_id, event_created_at, allocation_id, checkout)`` when
    every first-execution requirement holds with no local push trace.
    ``local_published`` is ``True`` only when the verified checkout for the
    exact same event/lease/branch (and canonical origin when provided) shows a
    local remote-tracking ref or matching upstream push trace, so callers never
    overwrite ``next`` from an older list.
    """
    import task_reality
    from multi_repo_registry import canonical_repository_id_for_root

    if deadline is not None and time.monotonic() >= deadline:
        return None, False
    if task_reality.task_has_delivery_evidence(task):
        return None, False
    task_id = str(task.get("id") or "")
    branch = str(task.get("branch") or "")
    lease = ((state.get("worker_worktrees") or {}).get("leases") or {}).get(task_id)
    if not task_id or not branch or not isinstance(lease, dict):
        return None, False
    runs = [
        worker
        for worker in (state.get("workers") or {}).values()
        if isinstance(worker, dict) and str(worker.get("task_id") or "") == task_id
    ]
    if len(runs) != 1 or runs[0].get("parent_run_id"):
        return None, False
    if task.get("last_reopened_at") or task.get("review_reopen_count"):
        # A reopen follows a submission; clearing its fields does not undo it.
        return None, False
    worker = runs[0]
    event_id = str(worker.get("queue_event_id") or "")
    if queue_events is None:
        queue_events = _load_event_queue_bounded(config, deadline=deadline)
        if queue_events is None:
            return None, False
    events = [event for event in queue_events if event_id and event.get("event_id") == event_id]
    if len(events) != 1 or lease.get("last_queue_event_id") != event_id:
        return None, False
    event = events[0]
    queued = (event.get("metadata") or {}).get("task") or {}
    request = worker.get("request_snapshot") or {}
    launch = request.get("metadata") or {}
    allocation_id = lease.get(runtime_state.LEASE_ALLOCATION_ID_FIELD)
    if (
        not isinstance(allocation_id, str)
        or not allocation_id.strip()
        or launch.get(runtime_state.LEASE_ALLOCATION_ID_FIELD) != allocation_id
        or lease.get("task_id") != task_id
        or lease.get("workspace_task_id") != task_id
        or (launch.get("workspace_task_id") is not None and launch.get("workspace_task_id") != task_id)
    ):
        return None, False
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
    ):
        return None, False
    if (
        {event.get("task_id"), queued.get("id"), request.get("task_id")} != {task_id}
        or launch.get("task") != queued
        or event.get("reason") != REASON_OWNED_READY
        or str(queued.get("status") or "").lower() != "todo"
        or queued.get("head")
        or str(queued.get("branch") or "").strip() != branch
        or request.get("reason") != REASON_OWNED_READY
    ):
        return None, False
    run_id = str(worker.get("run_id") or "")
    live_before = _is_live_leased_initial_holder(
        config, state, task, task_id, event_id, run_id, allocation_id
    )
    if not live_before:
        return None, False
    record = runtime_state.worker_queue_record(state, worker) or {}
    now = datetime.now(UTC)
    # Cross-validate event creation against the event id's own timestamp, then
    # require queue -> lease -> attempt -> start (and worker creation) -> queue
    # lease acquisition in order, with none in the future.
    event_id_time = _parse_event_id_timestamp(event_id)
    event_created_at = runtime_state._proven_time(event.get("created_at"))
    worker_created_at = runtime_state._proven_time(worker.get("created_at"))
    worker_started_at = runtime_state._proven_time(worker.get("started_at"))
    history = [
        event_created_at,
        runtime_state._proven_time(lease.get("last_used_at")),
        runtime_state._proven_time(record.get("last_attempt_at")),
        worker_started_at,
        runtime_state._proven_time(record.get("lease_acquired_at")),
    ]
    if (
        event_id_time is None
        or event_created_at != event_id_time
        or worker_created_at is None
        or worker_created_at != worker_started_at
        or None in history
        or [*history, now] != sorted([*history, now])
    ):
        return None, False

    path = str(lease.get("path") or "")
    if (
        not path
        or {worker.get("workspace_path"), launch.get("workspace_path")} != {path}
        or worker.get("workspace_mode") != "isolated_worktree"
        or {lease.get("branch"), worker.get("workspace_branch"), launch.get("workspace_branch")} != {branch}
    ):
        return None, False
    # One repository and base, by all three records of this checkout, and the
    # repository is the one the registry gives this card now.
    no_net_env = worker_workspace.NO_NETWORK_GIT_ENV
    if binding is None:
        with worker_workspace._bounded_git_metadata(deadline=deadline, env=no_net_env):
            binding = worker_workspace.worker_task_repository_binding(config, task)
    if (
        binding is None
        or not binding.resolved
        or lease.get("repository_id")
        != canonical_repository_id_for_root(config, binding.root, fallback=binding.repo_id or "pantheon")
        or any(
            not lease.get(field) or {worker.get(field), launch.get(field)} != {lease[field]}
            for field in ("repository_id", "base_ref", "base_sha")
        )
    ):
        return None, False
    # Started on its base, by the word of both records of that start: this branch
    # held no earlier work to publish.
    launched_from = {
        source.get(field)
        for source in (lease, launch)
        for field in (worker_workspace.WORKSPACE_LAUNCH_HEAD_FIELD, "base_sha")
    }
    if len(launched_from) != 1:
        return None, False
    launch_head = launched_from.pop()
    raw_lease_path = Path(path)
    try:
        if raw_lease_path.is_symlink():
            return None, False
        resolved_lease_path = raw_lease_path.resolve()
    except (OSError, RuntimeError, ValueError):
        return None, False
    protected_paths = worker_workspace.task_protected_paths(task)
    try:
        resolved_binding_root = Path(binding.root).resolve()
    except (OSError, RuntimeError, ValueError):
        return None, False
    repo_cache_key = (resolved_binding_root, protected_paths)
    if repo_pass_cache is not None and repo_cache_key in repo_pass_cache:
        repo_info = repo_pass_cache[repo_cache_key]
    else:
        if worker_workspace._repository_source_refusal_bounded(
            binding.root, protected_paths=protected_paths, deadline=deadline, env=no_net_env
        ):
            repo_info = None
        else:
            found_common_dir = worker_workspace._common_dir(binding.root, env=no_net_env, deadline=deadline)
            found_records = (
                worker_workspace._git_worktree_records(
                    binding.root,
                    env=no_net_env,
                    timeout=worker_workspace._remaining_timeout(deadline),
                )
                if found_common_dir is not None
                else []
            )
            repo_info = (found_common_dir, found_records) if (found_common_dir is not None and found_records) else None
        if repo_pass_cache is not None:
            repo_pass_cache[repo_cache_key] = repo_info
    if repo_info is None:
        return None, False
    common_dir, worktree_records = repo_info
    proof = worker_workspace._proven_registration(
        common_dir,
        resolved_lease_path,
        protected_paths=protected_paths,
        deadline=deadline,
        env=no_net_env,
    )
    if proof.registration is None:
        return None, False
    expected_reg = lease.get(runtime_state.LEASE_REGISTRATION_IDENTITY_FIELD)
    current_reg = worker_workspace._registration_identity(proof.registration)
    if (
        not isinstance(expected_reg, dict)
        or launch.get(runtime_state.LEASE_REGISTRATION_IDENTITY_FIELD) != expected_reg
        or current_reg != expected_reg
    ):
        return None, False
    if resolved_lease_path == resolved_binding_root or proof.registration.recorded != resolved_lease_path:
        return None, False
    branch_records = [
        rec for rec in worktree_records if worker_workspace._worktree_record_branch(rec) == branch
    ]
    if len(branch_records) != 1 or not branch_records[0].get("worktree"):
        return None, False
    try:
        recorded_wt_path = Path(branch_records[0]["worktree"]).resolve()
    except (OSError, RuntimeError, ValueError):
        return None, False
    if recorded_wt_path != resolved_lease_path:
        return None, False
    checkout = resolved_lease_path
    # The full name of a commit this checkout has locally and still builds on.
    # Lazy fetching is disabled so a missing object in a partial clone fails
    # immediately instead of reaching across the network.
    if (
        not launch_head
        or worker_workspace._git_commit_oid(
            checkout,
            str(launch_head),
            env=no_net_env,
            timeout=worker_workspace._remaining_timeout(deadline),
        )
        != launch_head
        or worker_workspace._git_output(
            checkout,
            "merge-base",
            "--is-ancestor",
            launch_head,
            "HEAD",
            env=no_net_env,
            timeout=worker_workspace._remaining_timeout(deadline),
        )[0]
        != 0
    ):
        return None, False

    # A push leaves its remote-tracking ref and, with `-u`, its upstream. Both
    # can be removed later, so a poll that saw the branch says so on the lease.
    if lease.get(runtime_state.REMOTE_BRANCH_OBSERVED_FIELD):
        return None, False
    # Run potentially blocking canonical origin verification (including
    # worktreeConfig) on this exact checkout BEFORE reading local_published or
    # symbolic HEAD, so a push to another repository or a tail drift can never
    # let a stale proof or local_published mask a missing branch.
    check_origin = origin_root is not None and expected_repo_slug is not None
    config_sig = (
        _origin_config_stat_signature(common_dir, proof.registration.admin)
        if check_origin
        else None
    )
    if check_origin:
        if config_sig is None:
            return None, False
        recheck_cache = dict(verified_place_cache or {})
        recheck_cache.pop((checkout, protected_paths), None)
        if (
            _verified_github_history_repository(
                origin_root,
                binding,
                expected_repo_slug,
                checkout_path=checkout,
                protected_paths=protected_paths,
                deadline=deadline,
                verified_place_cache=recheck_cache,
            )
            != expected_repo_slug.strip()
        ):
            return None, False
    local_published = _local_origin_publication_trace(
        checkout, branch, env=no_net_env, deadline=deadline
    )
    if local_published is None:
        return None, False
    head_rc, head_ref = worker_workspace._git_output(
        checkout,
        "symbolic-ref",
        "--quiet",
        "HEAD",
        env=no_net_env,
        timeout=worker_workspace._remaining_timeout(deadline),
    )
    if (
        head_rc != 0
        or head_ref != f"refs/heads/{branch}"
        or worker_workspace._git_output(
            checkout,
            "merge-base",
            "--is-ancestor",
            launch_head,
            "HEAD",
            env=no_net_env,
            timeout=worker_workspace._remaining_timeout(deadline),
        )[0]
        != 0
    ):
        return None, False
    if check_origin:
        config_sig_after = _origin_config_stat_signature(common_dir, proof.registration.admin)
        if config_sig_after is None:
            return None, False
        if config_sig_after != config_sig:
            recheck_cache = dict(verified_place_cache or {})
            recheck_cache.pop((checkout, protected_paths), None)
            if (
                _verified_github_history_repository(
                    origin_root,
                    binding,
                    expected_repo_slug,
                    checkout_path=checkout,
                    protected_paths=protected_paths,
                    deadline=deadline,
                    verified_place_cache=recheck_cache,
                )
                != expected_repo_slug.strip()
            ):
                return None, False
            config_sig = _origin_config_stat_signature(common_dir, proof.registration.admin)
            if config_sig is None:
                return None, False
            head_rc, head_ref = worker_workspace._git_output(
                checkout,
                "symbolic-ref",
                "--quiet",
                "HEAD",
                env=no_net_env,
                timeout=worker_workspace._remaining_timeout(deadline),
            )
            if head_rc != 0 or head_ref != f"refs/heads/{branch}":
                return None, False
    # After ALL potentially blocking checkout, origin, worktree, and Git reads
    # complete, re-verify deadline, dispatch identity (owner, reviewer, deps,
    # provider policy, branch head, and only owner status promotion),
    # bidirectional checkout/admin registration links and HEAD (no subprocesses),
    # origin config signature, liveness, dual leases, allocation, branch, and
    # delivery before returning either local_published or proof.
    if deadline is not None and time.monotonic() >= deadline:
        return None, False
    observed = {**task, _OBSERVED_BRANCH_HEAD: None}
    observed_map = {**task_map, task_id: observed}
    if stale_dispatch_skip_message(config, event, observed_map) or not _owner_status_promotion_is_only_drift(
        config, event, observed, observed_map
    ):
        return None, False
    if not worker_workspace._verify_proven_registration_binding(
        proof.registration,
        raw_lease_path,
        expected_branch=branch,
        protected_paths=protected_paths,
    ):
        return None, False
    if check_origin and _origin_config_stat_signature(common_dir, proof.registration.admin) != config_sig:
        return None, False
    if not _is_live_leased_initial_holder(
        config,
        state,
        task,
        task_id,
        event_id,
        run_id,
        allocation_id,
        expected_branch=branch,
        expected_path=path,
        expected_registration=expected_reg,
    ):
        return None, False
    if local_published:
        return None, True
    return (run_id, event_created_at, allocation_id, checkout), False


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
    # One shared deadline covers setup (repo slug and bindings), initial branch
    # list, initial local proof checks, second branch list, publication history,
    # optional final branch list, post-list history reconfirmation, and final
    # local re-checks. No stage may consume the budget reserved for later stages.
    started = time.monotonic()
    budget = TASK_REALITY_RECHECK_BUDGET_SECONDS
    setup_end = started + budget * 0.14
    list1_end = started + budget * 0.26
    pr_end = started + budget * 0.38
    local_end = started + budget * 0.54
    list_end = started + budget * 0.66
    history_end = started + budget * 0.80
    recheck_list_end = started + budget * 0.88
    post_history_end = started + budget * 0.92
    confirm_list_end = started + budget * 0.95
    post_confirm_history_end = started + budget * 0.98
    overall_deadline = started + budget

    from common import ROOT as _root
    from multi_repo_registry import normalized_repository_slug, resolve_task_repository

    active_tasks = [
        task
        for task in all_tasks
        if str(task.get("status") or "").strip().lower() in task_reality.ACTIVE_TASK_STATUSES
    ]
    if not active_tasks:
        return False

    tasks = []
    task_bindings: dict[str, Any] = {}
    with worker_workspace._bounded_git_metadata(
        deadline=setup_end, env=worker_workspace.NO_NETWORK_GIT_ENV
    ):
        this_repo = _this_repository_slug()
        wanted = normalized_repository_slug(this_repo)
        if not wanted:
            # Cannot tell whose repository this is; declining is the safe half.
            return False
        binding_cache: dict[tuple[Any, ...], Any] = {}
        for task in active_tasks:
            if time.monotonic() >= setup_end:
                return False
            cache_key: tuple[Any, ...] | None = None
            try:
                declared = str(task.get("repository") or "").strip()
                raw_artifacts = task.get("artifacts")
                if raw_artifacts is None:
                    artifacts_key: tuple[Any, ...] | None = ()
                elif isinstance(raw_artifacts, (list, tuple)):
                    artifacts_key = tuple(str(item) for item in raw_artifacts)
                else:
                    artifacts_key = None
                if artifacts_key is not None:
                    cache_key = (
                        declared,
                        artifacts_key,
                        worker_workspace.task_protected_paths(task),
                        worker_workspace.frozen_task_base(task),
                    )
            except Exception:
                cache_key = None
            try:
                if cache_key is not None and cache_key in binding_cache:
                    binding = binding_cache[cache_key]
                else:
                    binding = resolve_task_repository(config, task)
                    if cache_key is not None:
                        binding_cache[cache_key] = binding
            except Exception:
                continue
            if not binding.resolved or normalized_repository_slug(binding.slug) != wanted:
                continue
            tasks.append(task)
            task_bindings[str(task[task_id_field])] = binding
    if not tasks:
        return False

    remote_branches = _remote_branch_names(list1_end - time.monotonic())
    if remote_branches is None:
        # Without the branch list every task would look as though its branch had
        # vanished. Reconciling from a failed lookup is how a repair becomes a
        # corruption.
        return False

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

    task_map = {str(task.get(task_id_field)): task for task in all_tasks}

    # Read before the branches below, so nothing slow comes after those. Rotate
    # start position across rounds so slow PRs in front can never permanently
    # starve healthy PR cards behind them. A card whose read raises or exceeds
    # `pr_end` stays absent (unknown `_UNSET`), preserving independent verified
    # branch facts without ever claiming the PR is absent.
    pull_requests: dict[str, dict[str, Any] | None] = {}
    pr_tasks: list[tuple[str, int]] = []
    for task in tasks:
        task_id = str(task[task_id_field])
        try:
            pr_number = int(task.get("pr_number") or 0)
        except (TypeError, ValueError):
            pr_number = 0
        if pr_number <= 0:
            pull_requests[task_id] = None
        else:
            pr_tasks.append((task_id, pr_number))
    if pr_tasks:
        task_reality_state = state.get("task_reality") if state is not None else None
        cursor_id = (
            str(
                (task_reality_state.get("pr_cursor") if isinstance(task_reality_state, dict) else None)
                or state.get("task_reality_pr_cursor")
                or ""
            ).strip()
            if state is not None
            else _TASK_REALITY_PR_CURSOR.get(wanted, "")
        )
        start_idx = next(
            (idx for idx, (tid, _num) in enumerate(pr_tasks) if tid == cursor_id),
            0,
        )
        ordered_pr_tasks = pr_tasks[start_idx:] + pr_tasks[:start_idx]
        first_starved_id: str | None = None
        first_timed_out_after_id: str | None = None
        with _bounded_pr_record_deadline(pr_end):
            for idx, (task_id, pr_number) in enumerate(ordered_pr_tasks):
                if time.monotonic() >= pr_end:
                    first_starved_id = task_id
                    break
                _consume_pr_record_timed_out()
                try:
                    record = _pull_request_record(pr_number, str(this_repo))
                except Exception:
                    continue
                if _consume_pr_record_timed_out() or (record is None and time.monotonic() >= pr_end):
                    if idx == 0 and len(ordered_pr_tasks) > 1:
                        first_timed_out_after_id = ordered_pr_tasks[1][0]
                    elif idx > 0 and first_starved_id is None:
                        first_starved_id = task_id
                    continue
                if isinstance(record, dict):
                    pull_requests[task_id] = record
        next_cursor_id = first_starved_id or first_timed_out_after_id or ordered_pr_tasks[0][0]
        if state is not None:
            tr = state.get("task_reality")
            if not isinstance(tr, dict):
                tr = {}
                state["task_reality"] = tr
            prev_rev = runtime_state._nonnegative_cursor_revision(tr.get("pr_cursor_revision", 0))
            tr["pr_cursor"] = next_cursor_id
            tr["pr_cursor_revision"] = prev_rev + 1
            tr["pr_cursor_updated_at"] = utc_now()
            state.pop("task_reality_pr_cursor", None)
        else:
            _TASK_REALITY_PR_CURSOR[wanted] = next_cursor_id

    # A worker may push after that list. Ask once more, for every such card
    # together, before calling a branch missing. Only a list says whether a branch
    # is there: no answer is neither present nor missing, and the next poll asks
    # anew. An unreadable history merely proves no first execution.
    may_be_pushing = [
        task
        for task in tasks
        if state is not None
        and task.get("branch")
        and str(task["branch"]) not in remote_branches
        and str(task.get("status") or "").lower() in {"in_progress", "blocked"}
    ]
    needs_initial_queue = any(
        str(task.get("status") or "").lower() == "in_progress"
        and not task_reality.task_has_delivery_evidence(task)
        for task in may_be_pushing
    )
    queue_events = _load_event_queue_bounded(config, deadline=local_end) if needs_initial_queue else None

    local_pass_cache: dict[tuple[Path, tuple[str, ...]], tuple[Path, list[dict[str, str]]] | None] = {}
    history_pass_cache: dict[tuple[Path, tuple[str, ...]], tuple[Path, list[dict[str, str]]] | None] = {}
    probe_pass_cache: dict[tuple[Path, tuple[str, ...]], tuple[Path, list[dict[str, str]]] | None] = {}

    def first_execution(
        task: dict[str, Any],
        *,
        deadline: float,
        pass_cache: dict[tuple[Path, tuple[str, ...]], tuple[Path, list[dict[str, str]]] | None] | None = None,
    ) -> tuple[str, datetime, str, Path] | None:
        with contextlib.suppress(Exception):
            if (
                str(task["status"]).lower() == "in_progress"
                and not task_reality.task_has_delivery_evidence(task)
            ):
                proof, _local_published = _inspect_initial_execution(
                    config,
                    state,
                    task,
                    task_map,
                    binding=task_bindings.get(str(task[task_id_field])),
                    queue_events=queue_events,
                    deadline=deadline,
                    repo_pass_cache=pass_cache,
                )
                return proof
        return None

    first_executions = (
        {
            str(task[task_id_field]): execution
            for task in may_be_pushing
            if (execution := first_execution(task, deadline=local_end, pass_cache=local_pass_cache))
        }
        if queue_events is not None
        else {}
    )
    observed_on_remote: set[str] = set(remote_branches)
    latest_complete_branches: set[str] = remote_branches
    may_be_pushing_ids: set[str] = {str(task[task_id_field]) for task in may_be_pushing}
    recheck_timed_out_ids: set[str] = set()
    any_later_list_timed_out = False
    list2_succeeded = not may_be_pushing
    if may_be_pushing:
        list2_branches = _remote_branch_names(list_end - time.monotonic())
        if list2_branches is not None:
            list2_succeeded = True
            latest_complete_branches = list2_branches
            observed_on_remote.update(list2_branches)
        else:
            any_later_list_timed_out = True
            recheck_timed_out_ids.update(may_be_pushing_ids)
    ever_published: dict[str, bool | None] = {}
    unpublished: set[str] = set()
    post_list_history_candidates: set[str] = set()
    verified_history_tasks: set[str] = set()
    verified_place_cache: dict[tuple[Path, tuple[str, ...]], bool] = {}

    def _reconfirm_unpublished_after_list(
        candidates: list[dict[str, Any]],
        *,
        list_started_at: datetime,
        list_finished_at: datetime,
        history_deadline: float,
        allow_confirm_list: bool,
    ) -> dict[str, datetime]:
        recent_after = _branch_activity(str(this_repo), history_deadline)
        if recent_after is None:
            return {}
        after_refs = {
            update["ref"]
            for update in recent_after
            if isinstance(update.get("ref"), str)
        }
        list_floor = list_started_at.replace(microsecond=0)
        live_after_list: dict[str, datetime] = {}
        for task in candidates:
            task_id = str(task[task_id_field])
            branch = str(task["branch"])
            target_ref = f"refs/heads/{branch}"
            since = first_executions[task_id][1]
            if target_ref in after_refs:
                ever_published[branch] = True
                newest_ts = _latest_live_branch_activity_time(recent_after, target_ref)
                if allow_confirm_list:
                    if newest_ts is not None and newest_ts >= list_floor:
                        live_after_list[task_id] = newest_ts
                elif newest_ts is not None and newest_ts > list_finished_at:
                    post_list_history_candidates.add(task_id)
            elif _history_covers_since(recent_after, since):
                unpublished.add(task_id)
        return live_after_list

    if list2_succeeded and first_executions:
        # Read history only for live first executions still absent from the
        # second branch list whose local roots and leased checkout origin URLs
        # are positively bound to the same GitHub repository; a branch already
        # seen in either list is proven published and stays recorded even if a
        # later list drops or times out.
        branches = {str(task[task_id_field]): str(task["branch"]) for task in may_be_pushing}
        queued_at_by_branch: dict[str, datetime] = {}
        for task_id, (_run_id, queued_at, _alloc_id, checkout_path) in first_executions.items():
            branch = branches[task_id]
            if branch in observed_on_remote:
                continue
            binding = task_bindings.get(task_id)
            if binding is None or not getattr(binding, "resolved", False) or binding.root is None:
                continue
            protected_paths = worker_workspace.task_protected_paths(task_map[task_id])
            if (
                _verified_github_history_repository(
                    _root,
                    binding,
                    str(this_repo),
                    checkout_path=checkout_path,
                    protected_paths=protected_paths,
                    deadline=history_end,
                    verified_place_cache=verified_place_cache,
                )
                != str(this_repo).strip()
            ):
                continue
            verified_history_tasks.add(task_id)
            existing = queued_at_by_branch.get(branch)
            if existing is None or queued_at < existing:
                queued_at_by_branch[branch] = queued_at
        if queued_at_by_branch:
            ever_published = _branches_ever_published(
                str(this_repo),
                queued_at_by_branch,
                history_end,
            )
            unpublished = {
                str(task[task_id_field])
                for task in may_be_pushing
                if str(task[task_id_field]) in verified_history_tasks
                and ever_published.get(str(task["branch"])) is False
                and str(task["branch"]) not in observed_on_remote
                and first_execution(task, deadline=history_end, pass_cache=history_pass_cache)
                == first_executions[str(task[task_id_field])]
            }
            if any(
                task_id not in unpublished and branch not in latest_complete_branches
                for task_id, branch in branches.items()
            ):
                # A third branch list invalidates earlier "unpublished" verdicts:
                # a card may have pushed without -u and deleted between history
                # and this list, so re-confirm via one repo-wide activity read
                # anchored to List 3's actual start/finish window.
                pre_list3_unpublished = unpublished
                unpublished = set()
                list3_started_at = datetime.now(UTC)
                list3_branches = _remote_branch_names(recheck_list_end - time.monotonic())
                list3_finished_at = datetime.now(UTC)
                if list3_branches is None:
                    any_later_list_timed_out = True
                    recheck_timed_out_ids.update(first_executions.keys())
                else:
                    latest_complete_branches = list3_branches
                    observed_on_remote.update(list3_branches)
                    candidates_to_reconfirm = [
                        task
                        for task in may_be_pushing
                        if str(task[task_id_field]) in pre_list3_unpublished
                        and str(task[task_id_field]) in verified_history_tasks
                        and str(task["branch"]) not in observed_on_remote
                    ]
                    if candidates_to_reconfirm:
                        live_after_list3 = _reconfirm_unpublished_after_list(
                            candidates_to_reconfirm,
                            list_started_at=list3_started_at,
                            list_finished_at=list3_finished_at,
                            history_deadline=post_history_end,
                            allow_confirm_list=True,
                        )
                        if live_after_list3:
                            # Activity timestamps have 1-second resolution and
                            # deletion events can lag creation. Re-read refs
                            # once inside our shared deadline to distinguish a
                            # real post-List-3 push from a pre-List-3
                            # create+delete, then re-confirm any still-absent
                            # unpublished verdicts against List 4's window so a
                            # card cannot reuse an older unpublished proof.
                            list4_started_at = datetime.now(UTC)
                            confirmed_branches = _remote_branch_names(
                                confirm_list_end - time.monotonic()
                            )
                            list4_finished_at = datetime.now(UTC)
                            if confirmed_branches is not None:
                                latest_complete_branches = confirmed_branches
                                observed_on_remote.update(confirmed_branches)
                                pre_list4_unpublished = [
                                    task
                                    for task in may_be_pushing
                                    if str(task[task_id_field]) in unpublished
                                    and str(task[task_id_field]) in verified_history_tasks
                                    and str(task["branch"]) not in observed_on_remote
                                ]
                                unpublished = set()
                                if pre_list4_unpublished:
                                    _reconfirm_unpublished_after_list(
                                        pre_list4_unpublished,
                                        list_started_at=list4_started_at,
                                        list_finished_at=list4_finished_at,
                                        history_deadline=post_confirm_history_end,
                                        allow_confirm_list=False,
                                    )
                            else:
                                any_later_list_timed_out = True
                                for task_id, newest_ts in live_after_list3.items():
                                    if newest_ts > list3_finished_at:
                                        post_list_history_candidates.add(task_id)

    def probe(task: dict[str, Any]) -> dict[str, Any]:
        task_id = str(task[task_id_field])
        branch = str(task.get("branch") or "")
        # Every card uses the latest trusted complete branch list; a recheck
        # timeout only withdraws conclusions that depended on that recheck,
        # never erasing deterministic repairs on independent cards.
        if task_id in recheck_timed_out_ids:
            branch_exists: bool | None = None
        elif branch in observed_on_remote and any_later_list_timed_out:
            branch_exists = None
        else:
            branch_exists = branch in latest_complete_branches
        # Reading all that took time, in which the run may have ended, lost its
        # lease, or pushed: what excuses a missing branch has to hold now, and
        # a newly detected local push trace must not overwrite next from a stale list.
        still_unpublished = False
        if (
            task_id in unpublished
            and task_id not in recheck_timed_out_ids
            and branch not in observed_on_remote
        ):
            final_proof, local_published = None, False
            with contextlib.suppress(Exception):
                if (
                    str(task["status"]).lower() == "in_progress"
                    and not task_reality.task_has_delivery_evidence(task)
                ):
                    final_proof, local_published = _inspect_initial_execution(
                        config,
                        state,
                        task,
                        task_map,
                        binding=task_bindings.get(task_id),
                        queue_events=queue_events,
                        deadline=overall_deadline,
                        detect_local_publication=True,
                        origin_root=_root,
                        expected_repo_slug=str(this_repo),
                        verified_place_cache=verified_place_cache,
                        repo_pass_cache=probe_pass_cache,
                    )
            if final_proof == first_executions[task_id]:
                still_unpublished = True
                branch_exists = False
            elif local_published:
                branch_exists = None
        elif (
            task_id in post_list_history_candidates
            and task_id not in recheck_timed_out_ids
            and branch not in observed_on_remote
        ):
            # Verified activity after the latest confirmed branch list reports a
            # live creation/push for this branch (even with no tracking ref, e.g.
            # push by URL or narrow fetch refspec); treat presence as unknown
            # instead of overwriting native progress from the earlier list.
            branch_exists = None
        seen_on_origin = branch in observed_on_remote
        seen_in_history = task_id in verified_history_tasks and ever_published.get(branch) is True
        if state is not None and (seen_on_origin or seen_in_history) and time.monotonic() < overall_deadline:
            lease = ((state.get("worker_worktrees") or {}).get("leases") or {}).get(task_id)
            if _lease_matches_observed_branch(
                config,
                task,
                lease,
                task_bindings.get(task_id),
                branch,
                expected_allocation_id=None if seen_on_origin else first_executions[task_id][2],
                deadline=overall_deadline,
            ):
                lease.setdefault(runtime_state.REMOTE_BRANCH_OBSERVED_FIELD, utc_now())
        # A route bound to a committed merge_group recovery cause is that
        # recovery's admission record, not a stale merge attempt; a recovery
        # the cause rule cannot resolve keeps it as evidence, fail-closed.
        reality: dict[str, Any] = {
            "branch_exists": branch_exists,
            "unpublished_initial_execution": still_unpublished,
            "merge_group_recovery": runtime_ai_status.merge_group_route_recovery_hold(
                task, status.get("handoffs")
            ),
        }
        if task_id in pull_requests:
            reality["pull_request"] = pull_requests[task_id]
        reality["board_obligation_reason"] = (
            runtime_ai_status.task_unresolved_board_obligation_reason(task, state=status)
            if board_readable else "unreadable board obligations"
        )
        reality["waiting_for_is_historical"] = (
            board_readable
            and runtime_ai_status.waiting_for_is_historical_resolved_pointer(task, status)
        )
        return reality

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


@_entrypoint

def ready_dispatch_signature(task: dict[str, Any], reason: str, task_map: dict[str, dict[str, Any]]) -> str:
    # `last_update` is deliberately excluded. Notes, status-check retries, and
    # generated-view synchronization may update that timestamp after a wake is
    # queued without changing who may execute the task. Role/status/dependency
    # changes below remain part of the key and still invalidate stale execution
    # wakes. Finalize is different: it closes an already merged PR at an
    # immutable approved head, so a dependency edge update must not invalidate
    # or duplicate that closeout event.
    #
    # `branch_head` is included so that a worktree lease block recorded against
    # an old branch head invalidates the moment the head changes (new push,
    # worktree cleanup). Without it, the block's dispatch_signature matched
    # forever — even after the underlying problem was fixed — and the task sat
    # blocked for the full debounce window (30 min / 1 h escalated) instead of
    # recovering immediately. `resolve_task_progress_head` is cached per-tick
    # and fails open (returns None), so the cost is one `git ls-remote` per
    # task per supervisor cycle, not per signature call.
    task_id = str(task.get("id") or "")
    try:
        branch_head = _dispatch_branch_head(task, task_id) if task_id else None
    except Exception:
        branch_head = None
    signature = {
        "task_id": task.get("id"),
        "status": task.get("status"),
        "reason": reason,
        "owner": task.get("owner"),
        "reviewer": task.get("reviewer"),
        "branch_head": branch_head,
    }
    if reason == REASON_REVIEW_READY:
        note = runtime_ai_status.current_pre_review(task)
        if note:
            signature["pre_review_at"] = note["at"]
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
    if reason == REASON_REVIEW_READY:
        binding = runtime_ai_status.pre_review_binding(task)
        if binding:
            task_payload["review_head"] = binding["remote_sha"]
            task_payload["pre_review_at"] = (runtime_ai_status.current_pre_review(task) or {}).get("at")
    if reason == REASON_OWNED_FINALIZE:
        task_payload["finalize_conditions"] = finalize_conditions(task, task_map)
    signature = ready_dispatch_signature(task, reason, task_map)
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
