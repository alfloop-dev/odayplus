from __future__ import annotations

"""Workspace lifecycle helpers extracted from legacy supervisor."""
# ruff: noqa: F401,F821,I001

import contextlib
import contextvars
import ctypes
import errno
import fcntl
import glob
import hashlib
import itertools
import os
import secrets
import re
import shutil
import signal
import stat
import struct
import subprocess
import tempfile
import termios
import threading
import time
from collections.abc import Iterable, Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any, NamedTuple

from capacity_controller import is_capacity_sidecar, parent_sidecar_refusal
from common import execution_context_files, normalize_agent_id, utc_now
from dispatch_policy import REASON_HELPER_CLAIM, REASON_OWNED_FINALIZE, REASON_OWNED_IN_PROGRESS, REASON_OWNED_READY, REASON_REVIEW_READY, worker_logical_dispatch_agent_id
import verification_evidence
from runtime_state import (
    ACTIVE_WORKER_STATUSES,
    LEASE_ALLOCATION_ID_FIELD,
    LEASE_REGISTRATION_IDENTITY_FIELD,
    active_worker_statuses,
    queue_event_moved_from_worker,
    worker_queue_record,
)
from task_archive import archive_task_path, load_archived_task

# Compatibility aliases remain exports while Supervisor callers migrate to the
# shared policy module. The runtime's scope injector resolves these names.
import worktree_cleanliness
from worktree_cleanliness import (
    ProtectedPathPolicyError,
    WorktreeInspection,
    REBUILDABLE_SPARSE_REFUSALS,
    DriftedCheckoutProof,
    context_path_protection_error,
    drifted_checkout_loss_refusal,
    git_link_target,
    git_metadata_source_refusal,
    git_registration_target,
    git_repository_source_refusal,
    is_safe_context_destination,
    seed_file_metadata,
    in_protected_body_domain,
    inspect_protected_git_metadata,
    install_protected_body_sparse,
    normalize_protected_paths,
    protected_body_checkout_refusal,
    protected_task_checkout_refusal as _protected_commit_refusal,
    protected_git_source,
    read_plain_git_file,
    frozen_task_base,
    frozen_task_upstream_refusal,
    shares_git_common_dir,
    task_protected_paths,
    unfrozen_protected_launch,
    _git_metadata,
    _tree_entry,
    blocking_dirt_entries as _blocking_dirt_entries,
    describe_dirt_entries as _describe_dirt_entries,
    inspect_porcelain as _inspect_porcelain,
    inspect_worktree,
    is_reusable_dirt_entry as _is_reusable_dirt_entry,
    normalize_materialized_paths as _normalize_materialized_paths,
    parse_porcelain_entries as _parse_porcelain_entries,
)


def _supervisor_module():
    import supervisor
    return supervisor


def _sync_supervisor_scope() -> None:
    sv = _supervisor_module()
    # Keep module-local definitions authoritative and avoid replacing them on sync.
    excluded = {
        "__name__", "__doc__", "__package__", "__loader__", "__spec__", "__file__", "__cached__", "__builtins__",
        "Any", "_supervisor_module", "_sync_supervisor_scope", "_entrypoint", "_sync_scope_guard",
    }
    module_exports = {
        "__all__",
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





@_entrypoint
def worker_worktree_settings(config: dict[str, Any]) -> dict[str, Any]:
    raw = config.get("worker_worktrees")
    settings = raw if isinstance(raw, dict) else {}
    try:
        git_network_timeout_seconds = max(
            1.0,
            float(
                settings.get(
                    "git_network_timeout_seconds",
                    config.get("supervisor", {}).get("external_command_timeout_seconds", 30),
                )
            ),
        )
    except (TypeError, ValueError):
        git_network_timeout_seconds = 30.0
    return {
        # The default is only diagnostic; leasing and pruning fail closed until
        # a fleet names its root explicitly. A live fleet must keep that path:
        # is baked into every `git worktree` registration on disk, so changing
        # it would orphan them all at once -- 127 of them on this host.
        "root": str(settings.get("root") or "/tmp/pantheon-worker-worktrees"),
        # Housekeeping is destructive (it removes already-merged worktrees),
        # so unlike allocation it may never act on an inherited /tmp default.
        # A deployed fleet must name the root that contains its own leases.
        "root_configured": bool(str(settings.get("root") or "").strip()),
        "git_network_timeout_seconds": git_network_timeout_seconds,
    }


class WorkerBaseResolution(NamedTuple):
    """The immutable remote base one supervisor cycle leases to one repo."""

    repository_id: str
    default_branch: str
    sha: str
    remote_ref: str


@_entrypoint
def _worker_base_cache_key(repo_root: Path, repository_id: str, default_branch: str) -> str:
    common_rc, common_dir = _git_output(repo_root, "rev-parse", "--git-common-dir")
    if common_rc == 0 and common_dir.strip():
        try:
            common = (repo_root / common_dir.strip()).resolve()
        except OSError:
            common = repo_root.resolve()
    else:
        common = repo_root.resolve()
    return f"{common}|{repository_id}|{default_branch}"


def _origin_remote_refusal(repo_root: Path) -> str | None:
    """The remote a non-frozen base is fetched from, configured in this repository.

    A tracking ref can outlive its remote: ``refs/remotes/origin/<branch>``
    still resolves after ``remote.origin`` is removed, yet nothing can fetch
    it again. The launch fetches, so it refuses here; a takeover question
    does not fetch, so it has to ask the same thing without the network.
    """
    # A name/fetch refspec alone is not a fetch target. Never return the URL
    # (or Git's stderr, which may contain credentials) in a refusal.
    code, url = _git_output(repo_root, "config", "--get", "remote.origin.url")
    return None if code == 0 and url.strip() else "missing_origin_remote"


def _tracked_worker_base(
    repo_root: Path, repository_id: str, branch: str
) -> tuple[WorkerBaseResolution | None, str | None]:
    """The registry default branch as this repository already tracks it."""
    remote_ref = f"refs/remotes/origin/{branch}"
    sha = _git_commit_oid(repo_root, remote_ref)
    if not sha:
        return None, f"base_sha_missing:{remote_ref}"
    return WorkerBaseResolution(repository_id, branch, sha, f"origin/{branch}"), None


@_entrypoint
def resolve_worker_base(
    repo_root: Path,
    *,
    repository_id: str,
    default_branch: str,
    base_cache: dict[str, WorkerBaseResolution | str] | None,
    network_timeout_seconds: float | None,
) -> tuple[WorkerBaseResolution | None, str | None]:
    """Fetch a registry default branch once, then return its immutable SHA.

    The cache is deliberately supplied by ``run_once`` rather than persisted in
    runtime state.  It is a scheduling optimisation and provenance record for a
    single dispatch cycle, not another source of truth or a second state
    machine.  A failed first fetch is cached too, so a burst of tasks cannot
    turn one unavailable remote into an unbounded retry storm.
    """
    branch = str(default_branch or "").strip()
    if not branch_name_is_usable(branch):
        return None, f"invalid_registry_default_branch:{branch or 'missing'}"
    key = _worker_base_cache_key(repo_root, repository_id, branch)
    cache = base_cache if base_cache is not None else {}
    cached = cache.get(key)
    if isinstance(cached, WorkerBaseResolution):
        return cached, None
    if isinstance(cached, str):
        return None, cached

    error = _origin_remote_refusal(repo_root)
    if error:
        cache[key] = error
        return None, error
    fetch_proc, network_error = _run_git_network_command(
        repo_root,
        # Not into submodules: their remotes are none this fetch was judged for.
        ["fetch", "--no-recurse-submodules", "origin", "--quiet", f"+refs/heads/{branch}:refs/remotes/origin/{branch}"],
        timeout_seconds=network_timeout_seconds,
    )
    if network_error or fetch_proc is None:
        error = f"base_fetch_timed_out:{network_error or 'unknown network failure'}"
        cache[key] = error
        return None, error
    if fetch_proc.returncode != 0:
        details = (fetch_proc.stderr or fetch_proc.stdout or "").strip()
        error = f"base_fetch_failed:{details or branch}"
        cache[key] = error
        return None, error
    resolved, error = _tracked_worker_base(repo_root, repository_id, branch)
    cache[key] = resolved if resolved is not None else str(error)
    return resolved, error


@_entrypoint
def resolve_frozen_evidence_base(
    repo_root: Path,
    *,
    repository_id: str,
    default_branch: str,
    branch: str,
    sha: Any,
) -> tuple[WorkerBaseResolution | None, str | None]:
    """Resolve a canonical evidence task's fixed base without moving dev.

    Require an existing task branch descended from the exact commit. This is
    a workspace base selection only; it grants no evidence, review or release
    approval and does not replace the candidate ancestry validator.
    """
    if not isinstance(sha, str) or not re.fullmatch(r"[0-9a-f]{40}", sha):
        return None, "invalid_frozen_evidence_base_sha: expected full lowercase commit SHA"
    if _git_commit_oid(repo_root, sha) != sha:
        return None, f"frozen_evidence_base_unavailable:{sha}"
    head = (
        _git_commit_oid(repo_root, f"refs/heads/{branch}")
        or _git_commit_oid(repo_root, f"refs/remotes/origin/{branch}")
    )
    if not head:
        return None, f"frozen_evidence_task_branch_unavailable:{branch}"
    rc, _ = _git_output(repo_root, "merge-base", "--is-ancestor", sha, head)
    if rc != 0:
        return None, f"frozen_evidence_base_not_task_ancestor:{sha}:{head}"
    return WorkerBaseResolution(repository_id, default_branch, sha, sha), None


@_entrypoint
def _task_id_slug(task_id: str | None) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", str(task_id or "").lower()).strip("-")
    return slug or "unknown-task"

@_entrypoint
def canonical_task_record(
    config: dict[str, Any],
    task_id: str | None,
    fallback: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    """The task as the status file states it, not as a dispatch event echoed it."""
    try:
        record = task_index_from_status(config, load_status(config)).get(str(task_id or ""))
    except Exception:
        record = None
    return record if isinstance(record, dict) else fallback


# Conservative subset of git's own ref-name rules. A task record is data, and a
# malformed branch name in it must not reach `git worktree add`.
_INVALID_BRANCH_CHARS = re.compile(r"[\s~^:?*\[\\]")


@_entrypoint
def branch_name_is_usable(name: str, *, deadline: float | None = None) -> bool:
    if not name or name.startswith("-") or name.startswith("/") or name.endswith("/"):
        return False
    if name.endswith(".lock") or ".." in name or "@{" in name:
        return False
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in name):
        return False
    if _INVALID_BRANCH_CHARS.search(name) is not None:
        return False
    if name in {"HEAD", "@"}:
        return False
    active_deadline = _active_git_metadata_deadline()
    deadlines = [bound for bound in (deadline, active_deadline) if bound is not None]
    effective_deadline = min(deadlines) if deadlines else None
    # Judged as the full ref, not with ``--branch``: that one looks for a
    # repository in the supervisor's own directory first and reads its
    # configuration, a checkout no task selected and nothing has judged.
    if effective_deadline is None:
        try:
            return subprocess.run(
                ["git", "check-ref-format", f"refs/heads/{name}"], capture_output=True, check=False
            ).returncode == 0
        except (OSError, subprocess.SubprocessError):
            return False
    if time.monotonic() >= effective_deadline:
        return False

    def _check_ref() -> bool:
        remaining = _remaining_timeout(effective_deadline)
        if remaining is not None and remaining <= 0:
            return False
        return subprocess.run(
            ["git", "check-ref-format", f"refs/heads/{name}"],
            capture_output=True,
            check=False,
            timeout=remaining,
        ).returncode == 0

    try:
        return bool(
            worktree_cleanliness.call_before(
                effective_deadline,
                _check_ref,
                name=("branch_name_is_usable", name),
            )
        )
    except (TimeoutError, OSError, subprocess.SubprocessError):
        return False


@_entrypoint
def worker_task_branch(config: dict[str, Any], task_id: str | None, task: dict[str, Any] | None = None) -> str:
    """The branch a worker must check out for a task.

    The task record's own `branch` wins. Deriving `task/<id>` unconditionally
    invented a name for every task whose branch does not follow that
    convention -- which is every task reimported from an existing GitHub PR.
    The fail-closed refresh policy then reported the invented branch as missing
    from a remote that never had it, and no retry could clear that.
    SINGLE-RUNTIME-RELEASE-0D1603CF sat there: its work is on
    `single-runtime-release-0d1603cf` (PR #822), while the leased worktree held
    an empty `task/SINGLE-RUNTIME-RELEASE-0D1603CF` carrying no task commit at
    all. Derivation stays as the fallback for records that name no branch.
    """
    if isinstance(task, dict):
        recorded = str(task.get("branch") or "").strip()
        if recorded and branch_name_is_usable(recorded):
            return recorded
    branch_workflow = config.get("branch_workflow") if isinstance(config.get("branch_workflow"), dict) else {}
    prefix = str(branch_workflow.get("task_branch_prefix") or "task/")
    normalized_task_id = str(task_id or "").strip()
    return f"{prefix}{normalized_task_id}" if normalized_task_id else f"{prefix}unknown-task"

@_entrypoint
def _worker_worktree_base_root(config: dict[str, Any], settings: dict[str, Any]) -> Path:
    repo_root = config_path(config, "status_file").parents[0]
    configured = Path(os.path.expanduser(str(settings.get("root") or "")))
    if not configured.is_absolute():
        configured = repo_root / configured
    return configured.resolve()

@_entrypoint
def worker_task_repo_root(config: dict[str, Any], task: dict[str, Any] | None) -> tuple[Path | None, str]:
    """Resolve the checkout that owns a task's worktree and task branch.

    Delegates to the registry so worktree leasing cannot drift from the
    repository every other subsystem resolved for the same task. Falling back
    to the supervisor root would create the task branch in the wrong origin,
    and the fail-closed refresh policy then reports that branch as missing from
    a remote that never had it -- a dispatch deadlock no retry can clear.
    """
    binding = worker_task_repository_binding(config, task)
    if binding.resolved:
        return binding.root, binding.source
    return None, binding.error or "unresolved repository"


@_entrypoint
def worker_task_repository_binding(config: dict[str, Any], task: dict[str, Any] | None):
    """Resolve the registry binding used for both worktree and base authority."""
    # Lazy import mirrors source_document_router: avoids a common.py cycle.
    from multi_repo_registry import resolve_task_repository

    return resolve_task_repository(config, task)


@_entrypoint
def worker_task_worktree_path(
    config: dict[str, Any],
    task_id: str | None,
    settings: dict[str, Any] | None = None,
    repo_root: Path | None = None,
    repository_id: str | None = None,
) -> Path:
    active_settings = settings or worker_worktree_settings(config)
    root = repo_root or config_path(config, "status_file").parents[0]
    repo_slug = re.sub(r"[^a-z0-9]+", "-", str(repository_id or root.name).lower()).strip("-") or "repo"
    return _worker_worktree_base_root(config, active_settings) / repo_slug / _task_id_slug(task_id)

#: What one lease may spend on recording which checkout and registration it holds.
LEASE_IDENTITY_TIMEOUT_SECONDS = 5.0

NO_NETWORK_GIT_ENV: dict[str, str] = {
    "GIT_NO_LAZY_FETCH": "1",
    "GIT_ALLOW_PROTOCOL": "",
}


def _remaining_timeout(deadline: float | None) -> float | None:
    if deadline is None:
        return None
    return deadline - time.monotonic()


_active_git_metadata_deadline = worktree_cleanliness.active_git_metadata_deadline
_bounded_git_metadata = worktree_cleanliness.bounded_git_metadata


def _repository_source_refusal_bounded(
    repo_root: Path,
    *,
    protected_paths: tuple[str, ...] = (),
    deadline: float | None = None,
    env: dict[str, str] | None = None,
) -> str | None:
    if deadline is not None and time.monotonic() >= deadline:
        return "deadline_exceeded"
    with _bounded_git_metadata(deadline=deadline, env=env):
        return git_repository_source_refusal(repo_root, protected_paths=protected_paths)


@_entrypoint
def _git_worktree_records(
    repo_root: Path,
    *,
    env: dict[str, str] | None = None,
    timeout: float | None = None,
) -> list[dict[str, str]]:
    if timeout is not None and timeout <= 0:
        return []
    try:
        proc = subprocess.run(
            ["git", "worktree", "list", "--porcelain"],
            cwd=repo_root,
            capture_output=True,
            text=True,
            check=False,
            env={**os.environ, **env} if env else None,
            timeout=timeout,
        )
    except (OSError, ValueError, subprocess.TimeoutExpired):
        return []
    if proc.returncode != 0:
        return []
    records: list[dict[str, str]] = []
    current: dict[str, str] = {}
    # Lines end where Git ends them, and a path keeps its own white space.
    for line in proc.stdout.split("\n"):
        if not line:
            if current:
                records.append(current)
                current = {}
            continue
        key, _, value = line.partition(" ")
        current[key] = value
    if current:
        records.append(current)
    return records

def _known_worktree_records(repo_root: Path) -> list[dict[str, str]] | None:
    """The registered worktrees, or None when they cannot be read.

    Git always lists the main checkout, so an empty answer is a failed query,
    never "nothing is registered".
    """
    try:
        return _git_worktree_records(repo_root) or None
    except (OSError, RuntimeError, ValueError):
        return None


@_entrypoint
def _worktree_record_branch(record: dict[str, str]) -> str:
    branch = str(record.get("branch") or "").strip()
    if branch.startswith("refs/heads/"):
        return branch[len("refs/heads/") :]
    return branch


@_entrypoint
def _detached_head_is_merged(repo_root: Path, worktree_path: Path, base_refs: list[str]) -> bool:
    """Return True when a branchless worktree's HEAD is already contained in a base.

    This is the detached-HEAD spelling of the `branch in merged_branches` test that
    guards worktree removal: both answer "is this content already in a base branch,
    so that deleting the checkout loses nothing?". Fails closed -- an unreadable
    HEAD or an unanswerable ancestry query keeps the worktree.
    """
    if not base_refs:
        return False
    head = _git_commit_oid(worktree_path, "HEAD")
    if not head:
        return False
    for base_ref in base_refs:
        rc, _ = _git_output(repo_root, "merge-base", "--is-ancestor", head, base_ref)
        if rc == 0:
            return True
    return False


@_entrypoint
def _worktree_matches_repo_common_dir(repo_root: Path, path: Path, *, protected_paths: tuple[str, ...] = ()) -> bool:
    return shares_git_common_dir(repo_root, path, protected_paths=protected_paths)


@_entrypoint
def _existing_worktree_for_branch(
    repo_root: Path,
    branch: str,
    *,
    exclude_root: bool,
    expected_path: Path | None = None,
    protected_paths: tuple[str, ...] = (),
) -> Path | None:
    resolved_repo_root = repo_root.resolve()

    records = _git_worktree_records(repo_root)
    for record in records:
        if _worktree_record_branch(record) != branch:
            continue
        path_value = record.get("worktree")
        if not path_value:
            continue
        path = Path(path_value).resolve()
        if not path.exists() or not path.is_dir():
            continue
        if exclude_root and path == resolved_repo_root:
            continue
        if not (path / ".git").exists():
            continue
        if not _worktree_matches_repo_common_dir(repo_root, path, protected_paths=protected_paths):
            continue
        if _git_output(path, "rev-parse", "--is-inside-work-tree")[0] != 0:
            continue
        return path

    if expected_path is not None:
        try:
            resolved_expected = expected_path.resolve()
        except (OSError, RuntimeError, ValueError):
            return None
        if exclude_root and resolved_expected == resolved_repo_root:
            return None
        if not resolved_expected.exists() or not resolved_expected.is_dir():
            return None
        if not (resolved_expected / ".git").exists():
            return None
        if not _worktree_matches_repo_common_dir(repo_root, resolved_expected, protected_paths=protected_paths):
            return None
        if _git_output(resolved_expected, "rev-parse", "--is-inside-work-tree")[0] != 0:
            return None
        for record in records:
            rec_path = record.get("worktree")
            if not rec_path:
                continue
            try:
                if Path(rec_path).resolve() == resolved_expected:
                    return resolved_expected
            except (OSError, RuntimeError, ValueError):
                continue
    return None



def _held_git_lock(git_dir: Path, names: Iterable[str]) -> str | None:
    """The first lock file already sitting where Git must create its own.

    Git never waits for or reclaims one of these, so a lock a killed process
    left behind refuses the write until somebody removes it.
    """
    for name in names:
        returncode, raw_path = _git_output(git_dir, "rev-parse", "--git-path", f"{name}.lock")
        if returncode != 0 or not raw_path:
            return f"git_lock_unverifiable: {name}.lock"
        if os.path.lexists(git_dir / raw_path):
            return f"git_lock_held: {name}.lock"
    return None


def _branch_creation_refusal(repo_root: Path, branch: str) -> str | None:
    """Why Git could not create this local branch, from its refs alone.

    A ref is a path: `task/X` cannot exist beside `task` or `task/X/wip`,
    whether those are loose or packed. A loose path that holds anything else
    -- a broken ref, a lock left by a dead process -- blocks it the same way.
    """
    ref = f"refs/heads/{branch}"
    parts = branch.split("/")
    for depth in range(1, len(parts)):
        parent = "refs/heads/" + "/".join(parts[:depth])
        if _git_ref_exists(repo_root, parent):
            return f"branch_ref_conflict: {parent} exists; cannot create {ref}"
    returncode, children = _git_output(repo_root, "for-each-ref", "--count=1", "--format=%(refname)", f"{ref}/")
    if returncode != 0:
        return f"branch_ref_conflict: cannot list refs under {ref}"
    if children:
        return f"branch_ref_conflict: {children} exists; cannot create {ref}"
    returncode, raw_path = _git_output(repo_root, "rev-parse", "--git-path", ref)
    if returncode != 0 or not raw_path:
        return f"branch_ref_conflict: cannot locate {ref}"
    loose = repo_root / raw_path
    # Git removes empty directories itself; anything inside one stops it.
    if any(not entry.is_dir() for entry in loose.rglob("*")) if loose.is_dir() else os.path.lexists(loose):
        return f"branch_ref_conflict: {loose} is occupied; cannot create {ref}"
    return _held_git_lock(repo_root, (ref,))


def _creation_writes_shared_config(repo_root: Path, command: tuple[str, ...], branch: str) -> bool:
    """Whether creating a checkout writes the repository's shared config file.

    Starting from a remote-tracking branch records its upstream there. Every
    creation also installs the protected sparse exclusion, and the first one in
    a repository turns per-worktree config on in that same file; once it is on,
    the sparse settings go only to the new checkout's own config.
    """
    if command[-1] == f"origin/{branch}":
        return True
    returncode, enabled = _git_output(repo_root, "config", "--type=bool", "--get", "extensions.worktreeConfig")
    return returncode != 0 or enabled != "true"


class _WorktreeCreationPlan(NamedTuple):
    """What ``git worktree add`` would register for a task, or why it may not."""

    refusal: str | None
    expected_sha: str | None = None
    command: tuple[str, ...] = ()
    protected: tuple[str, ...] = ()


def _plan_worker_worktree_creation(
    repo_root: Path,
    path: Path,
    branch: str,
    base_sha: str,
    *,
    protected_paths: Iterable[str] = (),
    frozen_base: str | None = None,
    expected_head: str | None = None,
    reclaimable: frozenset[Path] = frozenset(),
) -> _WorktreeCreationPlan:
    """Judge one task checkout's creation without creating anything.

    ``expected_head`` is the exact commit the existing local ``branch`` must
    hold (a rebuild's): the branch tip at this moment is no substitute.
    ``reclaimable`` names registrations the lease removes first
    (``_abandoned_creations``); they are judged as already gone.
    """
    try:
        gone = {Path(item).resolve() for item in reclaimable}
        reclaimed = path.resolve() in gone
    except (OSError, RuntimeError):
        return _WorktreeCreationPlan(f"Worker worktree path cannot be resolved: {path}")
    if path.exists() and not reclaimed:
        if not path.is_dir():
            return _WorktreeCreationPlan(f"Worker worktree path already exists and is not empty: {path}")
        if any(path.iterdir()) and (
            not (path / ".git").exists() or not _worktree_matches_repo_common_dir(repo_root, path, protected_paths=tuple(protected_paths or ()))
        ):
            return _WorktreeCreationPlan(f"Worker worktree path is not a registered worktree: {path}")
        elif any(path.iterdir()) and (path / ".git").exists():
            return _WorktreeCreationPlan(f"Worker worktree path already exists and is not empty: {path}")

    # Metadata first: the worktree is registered without a checkout, its
    # actual HEAD/ref is proven to be the exact commit validated here, and
    # only then are files materialized from that commit.
    remote_ref = f"refs/remotes/origin/{branch}"
    if _git_ref_exists(repo_root, f"refs/heads/{branch}"):
        expected_sha = _git_commit_oid(repo_root, f"refs/heads/{branch}")
        command = ("git", "worktree", "add", "--no-checkout", str(path), branch)
    elif _git_ref_exists(repo_root, remote_ref):
        expected_sha = _git_commit_oid(repo_root, remote_ref)
        command = ("git", "worktree", "add", "--no-checkout", "-b", branch, str(path), f"origin/{branch}")
    else:
        expected_sha = _git_commit_oid(repo_root, base_sha)
        if not expected_sha:
            return _WorktreeCreationPlan(f"Worker base SHA is unavailable in repository: {base_sha}")
        command = ("git", "worktree", "add", "--no-checkout", "-b", branch, str(path), expected_sha)
    if not expected_sha:
        return _WorktreeCreationPlan(f"Worker branch {branch} has no resolvable commit")
    if expected_head is not None and ("-b" in command or expected_sha != expected_head):
        return _WorktreeCreationPlan(
            f"Refusing worker worktree {path}: {branch} is at {expected_sha if '-b' not in command else 'no local commit'}, "
            f"not the proven {expected_head}"
        )
    refusal = (_branch_creation_refusal(repo_root, branch) if "-b" in command else None) or (
        _held_git_lock(repo_root, ("config",)) if _creation_writes_shared_config(repo_root, command, branch) else None
    )
    if refusal:
        return _WorktreeCreationPlan(f"Failed to create worker worktree {path} for {branch}: {refusal}")
    # Git refuses to add a path or branch another registration still holds,
    # including one whose directory was deleted without `git worktree prune`.
    records = _known_worktree_records(repo_root)
    if records is None:
        return _WorktreeCreationPlan(f"Refusing worker worktree {path}: the registered worktrees cannot be read")
    for record in records:
        registered = record.get("worktree")
        if registered and Path(registered).resolve() in gone:
            continue
        if registered and (_worktree_record_branch(record) == branch or Path(registered).resolve() == path.resolve()):
            return _WorktreeCreationPlan(
                f"Worker worktree {path} for {branch} is still registered at {registered}"
            )
    try:
        protected = normalize_protected_paths(list(protected_paths or ()))
    except ProtectedPathPolicyError as error:
        return _WorktreeCreationPlan(f"Refusing worker worktree {path}: {error}")
    if protected:
        # The registry repository's own hooks/filters and the target tree are
        # judged before Git writes a single file for this task.
        refusal = _protected_commit_refusal(repo_root, expected_sha, protected, frozen_base=frozen_base)
        if refusal:
            return _WorktreeCreationPlan(f"Refusing worker worktree {path}: {refusal}")
    return _WorktreeCreationPlan(None, expected_sha, command, protected)


def _worktree_registered_at(repo_root: Path, path: Path) -> bool:
    """Whether Git still registers a worktree at ``path``; an unreadable list says yes."""
    records = _known_worktree_records(repo_root)
    try:
        return records is None or any(
            Path(record["worktree"]).resolve() == path.resolve() for record in records if record.get("worktree")
        )
    except (OSError, RuntimeError):
        return True


#: The lock reason ``_create_worker_worktree`` gives the registration it makes, and nothing else does.
_CREATION_NONCE = re.compile(r"orchestrator-creating-(?P<pid>[0-9]+)-[0-9a-f]{32}")

#: Nonces of this process's creations whose lease is neither recorded nor abandoned yet.
_CREATIONS_IN_FLIGHT: set[str] = set()

#: The registrations of the lease ``prepare_worker_workspace`` is making, which releases them.
_LEASE_REGISTRATIONS: contextvars.ContextVar[list[_NewRegistration] | None] = contextvars.ContextVar(
    "_LEASE_REGISTRATIONS", default=None
)


class _Registration(NamedTuple):
    """One registration, as the checkout's own link files prove it: the identity every step compares.

    ``admin`` is the real path of the registration directory directly under
    this repository's ``worktrees``, and ``device``/``inode`` that directory
    itself: a registration Git makes later under the same name -- Git names
    it after the checkout's directory -- is another one.  ``checkout_inode``
    is the checkout directory's; ``recorded`` the checkout path Git's own
    record names (a stopped ``git worktree move`` renames the checkout before
    Git rewrites it); ``locked`` the lock reason, None when unlocked.
    """

    checkout: Path
    checkout_inode: int
    admin: Path
    device: int
    inode: int
    recorded: Path
    locked: str | None

    def same(self, other: _Registration | None) -> bool:
        """Whether ``other`` is this very registration of this very checkout, whatever its lock."""
        return other is not None and (self.admin, self.device, self.inode, self.checkout_inode) == (
            other.admin,
            other.device,
            other.inode,
            other.checkout_inode,
        )


def _registration_identity(registration: _Registration) -> dict[str, Any]:
    """Serializable native checkout/registration identity bound to a lease."""
    return {
        "admin": str(registration.admin),
        "device": registration.device,
        "inode": registration.inode,
        "checkout_inode": registration.checkout_inode,
    }


class _LinkProof(NamedTuple):
    """What a directory's link files prove: ``proven`` (with its registration), ``absent``,
    ``foreign`` (provably no checkout of this repository) or ``unknown`` (nothing proven)."""

    kind: str
    detail: str = ""
    registration: _Registration | None = None


def _read_lock_reason(directory: int) -> str:
    """The ``locked`` file in the registration ``directory``, by the shared plain-file rule."""
    return read_plain_git_file("locked", dir_fd=directory).decode("utf-8").strip()


def _common_dir(
    repo_root: Path, *, env: dict[str, str] | None = None, deadline: float | None = None
) -> Path | None:
    """This repository's resolved Git common directory, asked of the registry checkout itself."""
    try:
        with _bounded_git_metadata(deadline=deadline, env=env):
            return worktree_cleanliness._git_metadata_path(
                Path(repo_root), "rev-parse", "--path-format=absolute", "--git-common-dir"
            )
    except (OSError, RuntimeError, ValueError):
        return None


def _proven_registration(
    common_dir: Path,
    checkout: Path,
    *,
    protected_paths: tuple[str, ...] = (),
    deadline: float | None = None,
    env: dict[str, str] | None = None,
) -> _LinkProof:
    """The registration ``checkout``'s own link files prove, before Git or anything else reads through them.

    The link file must first pass the rule every seed obeys
    (``is_safe_context_destination``: a plain file of its own, no symlink and
    no hard link that could share protected content).  It must name a
    directory directly under this repository's ``worktrees``, whose
    ``gitdir`` names a ``.git`` link back -- this one, or the one where a
    stopped move left Git's record.  Only these link files and the lock file
    are read, each without following a symlink; nothing runs Git.  A plain
    directory without a link file, a repository of its own or a link into
    another repository is provably not this repository's checkout; anything
    else unreadable, unsafe or inconsistent proves nothing.  Nor does a
    registration Git may not open (``git_metadata_source_refusal``, with the
    task's ``protected_paths``): proven means Git may be asked about the
    checkout.  That is settled before a file of the registration is opened.
    """
    try:
        metadata = checkout.lstat()
    except FileNotFoundError:
        return _LinkProof("absent")
    except OSError as error:
        return _LinkProof("unknown", f"{checkout} cannot be examined: {type(error).__name__}")
    if not stat.S_ISDIR(metadata.st_mode):
        return _LinkProof("foreign", f"{checkout} is not a directory of its own")
    link = checkout / ".git"
    try:
        kind = stat.S_IFMT(link.lstat().st_mode)
    except FileNotFoundError:
        return _LinkProof("foreign", f"{checkout} holds no Git link")
    except OSError as error:
        return _LinkProof("unknown", f"{link} cannot be examined: {type(error).__name__}")
    if kind == stat.S_IFDIR:
        return _LinkProof("foreign", f"{checkout} is a repository of its own")
    if kind != stat.S_IFREG or not is_safe_context_destination(checkout, ".git"):
        return _LinkProof("unknown", f"{link} is not a plain link file of its own; it is not opened")
    if protected_git_source(link, protected_paths):
        return _LinkProof("unknown", f"{link} lies in a protected location; it is not opened")
    try:
        directory = os.open(checkout, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            if os.fstat(directory).st_ino != metadata.st_ino:
                return _LinkProof("unknown", f"{checkout} changed while it was examined")
            content = read_plain_git_file(".git", dir_fd=directory)
        finally:
            os.close(directory)
        # ``worktree.useRelativePaths`` writes both links relative to their own directory.
        admin_path = git_link_target(checkout.resolve(), content)
    except (OSError, RuntimeError, ValueError) as error:
        return _LinkProof("unknown", f"{link} cannot be read as a Git link: {type(error).__name__}")
    if deadline is not None and time.monotonic() >= deadline:
        return _LinkProof("unknown", "deadline_exceeded")
    registrations = common_dir / "worktrees"
    try:
        if admin_path.parent.resolve() != registrations.resolve():
            return _LinkProof("foreign", f"{link} leads into another repository")
        with _bounded_git_metadata(deadline=deadline, env=env):
            unsafe_source = git_metadata_source_refusal(checkout, protected_paths=protected_paths)
        if unsafe_source:
            return _LinkProof("unknown", unsafe_source)
        parent = os.open(registrations, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            handle = os.open(admin_path.name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent)
        finally:
            os.close(parent)
        try:
            found = os.fstat(handle)
            back = git_registration_target(
                registrations.resolve() / admin_path.name, read_plain_git_file("gitdir", dir_fd=handle)
            )
            try:
                locked: str | None = _read_lock_reason(handle)
            except FileNotFoundError:
                locked = None
        finally:
            os.close(handle)
        if back.name != ".git":
            return _LinkProof("unknown", f"the registration of {checkout} records no checkout")
        recorded = back.parent.resolve()
        place = checkout.resolve()
    except (OSError, RuntimeError, UnicodeDecodeError, ValueError) as error:
        return _LinkProof("unknown", f"the registration {checkout} links to cannot be read: {type(error).__name__}")
    registration = _Registration(
        place, metadata.st_ino, registrations.resolve() / admin_path.name, found.st_dev, found.st_ino, recorded, locked
    )
    return _LinkProof("proven", registration=registration)


@contextmanager
def _registration_handle(registration: _Registration) -> Iterator[int | None]:
    """The registration directory itself, or None once the name leads to any other directory."""
    try:
        handle = os.open(registration.admin, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    except OSError:
        yield None
        return
    try:
        found = os.fstat(handle)
        yield handle if (found.st_dev, found.st_ino) == (registration.device, registration.inode) else None
    finally:
        os.close(handle)


def _file_identity(path: Path) -> tuple[Any, ...] | None:
    """What changes whenever the file or symlink at ``path`` is written or replaced; None when there is none."""
    try:
        found = path.stat(follow_symlinks=False)
        target = os.readlink(path) if stat.S_ISLNK(found.st_mode) else None
    except (FileNotFoundError, NotADirectoryError):
        return None
    return found.st_mode, found.st_dev, found.st_ino, found.st_size, found.st_mtime_ns, found.st_ctime_ns, target


def _user_git_configurations() -> list[Path]:
    """Where Git looks for the configuration of the system and the user, whether anything is there or not."""
    home, xdg = os.environ.get("HOME"), os.environ.get("XDG_CONFIG_HOME")
    places = [os.environ.get("GIT_CONFIG_SYSTEM") or "/etc/gitconfig"]
    if os.environ.get("GIT_CONFIG_GLOBAL"):
        places.append(os.environ["GIT_CONFIG_GLOBAL"])
    else:
        places += [f"{home}/.gitconfig"] if home else []
        places += [f"{xdg or f'{home}/.config'}/git/config"] if xdg or home else []
    return [Path(place) for place in places if os.path.isabs(place)]


def _path_steps(path: Path) -> Iterator[tuple[str, bytes]]:
    """Each directory the kernel goes through on the way to ``path`` and the name it takes there, every link included."""
    from collections import deque

    raw = os.fspath(path)
    if not os.path.isabs(raw):
        raw = os.path.join(os.getcwd(), raw)
    parts: deque[str] = deque(part for part in raw.split("/") if part and part != ".")
    current = "/"
    links = 0
    while parts:
        name = parts.popleft()
        if name == ".":
            continue
        if name == "..":
            current = os.path.dirname(current)
            continue
        yield current, os.fsencode(name)
        entry = os.path.join(current, name)
        try:
            found = os.lstat(entry)
        except (FileNotFoundError, NotADirectoryError):
            current = entry
            continue
        if stat.S_ISLNK(found.st_mode):
            links += 1
            if links > 40:  # as many as the kernel follows
                raise OSError(errno.ELOOP, "too many symbolic links", entry)
            target = os.readlink(entry)
            if os.path.isabs(target):
                current = "/"
            target_parts = [part for part in target.split("/") if part and part != "."]
            for part in reversed(target_parts):
                parts.appendleft(part)
        else:
            current = entry


def _configuration(place: Path, git_dir: Path, common_dir: Path) -> tuple[bytes, set[Path]] | None:
    """The settings in effect in the checkout ``place``, and every file that decides them, there or not.

    The caller has proven before that Git may be asked there.
    """
    listed = worktree_cleanliness._git_metadata(place, "config", "--list", "--show-origin", "--includes", "-z")
    if listed is None or listed.returncode != 0:
        return None
    files = {common_dir / "config", *_user_git_configurations()}
    files |= {git_dir / name for name in ("gitdir", "commondir", "HEAD", "config.worktree")}
    if not (place / ".git").is_dir():
        files.add(place / ".git")
    fields = [os.fsdecode(field) for field in listed.stdout.split(b"\0")]
    for origin, setting in zip(fields[::2], fields[1::2], strict=False):
        if not origin.startswith("file:"):
            continue
        source = place / origin.removeprefix("file:")
        key, _, value = setting.partition("\n")
        files.add(source)
        if key == "include.path" or (key.startswith("includeif.") and key.endswith(".path")):
            files.add(source.parent / os.path.expanduser(value))
    # A configuration file or any directory step on the way may be a link, and
    # what it leads to counts as well.
    tracked = set(files)
    for path in files:
        tracked.add(Path(os.path.realpath(path)))
        with contextlib.suppress(OSError):
            for above, name in _path_steps(path):
                step = Path(above, os.fsdecode(name))
                with contextlib.suppress(OSError):
                    if stat.S_ISLNK(step.lstat().st_mode):
                        tracked.add(step)
    return listed.stdout, tracked


def _file_identities(files: Iterable[Path]) -> tuple[tuple[str, tuple[int, ...] | None], ...]:
    return tuple((str(path), _file_identity(path)) for path in files)


def _configuration_sources(
    place: Path, *, protected_paths: tuple[str, ...] = (), deadline: float | None = None, env: dict[str, str] | None = None
) -> tuple[tuple[str, tuple[int, ...] | None], ...] | None:
    """The files that say where the remotes of ``place`` lead, as they are before that is asked; None when unproven.

    Listed again after they were looked at, so none that counts by then is left out.
    """
    try:
        with _bounded_git_metadata(deadline=deadline, env=env):
            if git_metadata_source_refusal(place, protected_paths=protected_paths):
                return None
            places = worktree_cleanliness._git_directories(place, None, protected_paths)
            if places.refusal or places.git_dir is None or places.common_dir is None:
                return None
            found = _configuration(place, places.git_dir, places.common_dir)
            for _attempt in range(3):
                if found is None:
                    return None
                seen = _file_identities(sorted(found[1]))
                before, found = found, _configuration(place, places.git_dir, places.common_dir)
                if found == before:
                    return seen
    except (OSError, RuntimeError, ValueError):
        pass
    return None


def _checkout_state(
    common_dir: Path,
    checkout: Path,
    branch: str,
    *,
    protected_paths: tuple[str, ...] = (),
    deadline: float | None = None,
    env: dict[str, str] | None = None,
) -> tuple[Any, ...] | None:
    """All that an answer of Git about ``branch`` in ``checkout`` rests on, its registration first; None unless it is on ``branch``.

    The same state before and after a few questions means that they were all
    asked of one checkout: both links between it and its registration, the
    ``commondir`` and the HEAD in there, every configuration file in effect with
    what each includes, there or not, and the refs of the branch. Those refs come
    last and by themselves: a push changes them, and nothing else says where it
    went. All but the configuration is proven by the plain files alone, and only
    then may Git follow what they lead to (``_proven_registration``).
    """
    registration = _proven_registration(
        common_dir, checkout, protected_paths=protected_paths, deadline=deadline, env=env
    ).registration
    if registration is None or registration.recorded != registration.checkout:
        return None
    try:
        places = worktree_cleanliness._git_directories(registration.checkout, None, protected_paths)
        if (
            places.refusal
            or places.git_dir is None
            or places.common_dir is None
            or places.git_dir.resolve() != registration.admin
            or places.common_dir.resolve() != common_dir
        ):
            return None
        with _registration_handle(registration) as handle:
            if handle is None or os.fsdecode(read_plain_git_file("HEAD", dir_fd=handle)).rstrip("\n") != (
                f"ref: refs/heads/{branch}"
            ):
                return None
        with _bounded_git_metadata(deadline=deadline, env=env):
            found = _configuration(registration.checkout, registration.admin, common_dir)
        if found is None:
            return None
        refs = [common_dir / ref for ref in (f"refs/heads/{branch}", f"refs/remotes/origin/{branch}", "packed-refs")]
        return registration, found[0], _file_identities(sorted(found[1])), _file_identities(refs)
    except (OSError, RuntimeError, ValueError):
        return None


def _branch_holder_files(common_dir: Path) -> tuple[tuple[str, tuple[int, ...] | None], ...]:
    """What changes whenever another checkout is registered, removed, moved or put on another branch.

    Read before Git lists the worktrees and still the same later, it says that the
    list holds: which checkouts there are, where each is, and what each HEAD names.
    """
    registrations = common_dir / "worktrees"
    files = [common_dir / "HEAD", registrations]
    seen = [(str(path), _file_identity(path)) for path in files]
    with contextlib.suppress(FileNotFoundError), os.scandir(registrations) as entries:
        for entry in entries:
            for name in ("HEAD", "gitdir"):
                seen.append((os.path.join(entry.path, name), _file_identity(Path(entry.path, name))))
    return tuple(seen)


def _checkout_unchanged(state: tuple[Any, ...]) -> bool:
    """Whether every file a ``_checkout_state`` rests on is still the one it was, without Git or reading any."""
    registration, _settings, *files = state
    try:
        return (
            registration.checkout.lstat().st_ino == registration.checkout_inode
            and registration.admin.lstat().st_ino == registration.inode
            and all(_file_identity(Path(path)) == seen for path, seen in itertools.chain(*files))
        )
    except OSError:
        return False


class _FileWatch:
    """What the kernel reports of some files from now on (inotify(7)), there or not.

    Comparing files one after another leaves each of them open to change until the
    last one was read. The kernel notes every change as it happens, and asking it
    whether there was one opens no file and waits for nothing. OSError when it
    cannot watch them.
    """

    # MODIFY, ATTRIB, CLOSE_WRITE, MOVED_FROM, MOVED_TO, CREATE, DELETE, DELETE_SELF, MOVE_SELF
    _CHANGES = 0x2 | 0x4 | 0x8 | 0x40 | 0x80 | 0x100 | 0x200 | 0x400 | 0x800
    # Of the watched directory itself: gone, moved, unmounted, no longer watched, or too much to report.
    _LOST = 0x400 | 0x800 | 0x2000 | 0x4000 | 0x8000

    def __init__(self, files: Iterable[Path], directories: Iterable[Path] = ()) -> None:
        """Watch ``files``, and every entry of ``directories``.

        Every directory is watched before anything in it, so what appears in between
        is either there to be watched or reported. Path sets and symlink identities
        are re-collected after all watches are installed; any mismatch marks the
        watch changed so callers discard the stale proof and re-verify.
        """
        self._handle = -1
        self._changed = False
        self._names: dict[int, set[bytes] | None] = {}
        files_list = list(files)
        dirs_list = list(directories)
        steps, before_identities, before_ok = self._collect(files_list, dirs_list)
        if not before_ok:
            self._changed = True
        libc = ctypes.CDLL(None, use_errno=True)
        self._handle = libc.inotify_init1(os.O_NONBLOCK | os.O_CLOEXEC)
        if self._handle < 0:
            raise OSError(ctypes.get_errno(), "inotify_init1")
        for directory, names in sorted(steps.items(), key=lambda step: len(Path(step[0]).parts)):
            watch = libc.inotify_add_watch(self._handle, os.fsencode(directory), self._CHANGES)
            if watch >= 0:
                known = self._names.get(watch, set())
                self._names[watch] = None if names is None or known is None else known | names
            elif (error := ctypes.get_errno()) not in {errno.ENOENT, errno.ENOTDIR}:
                # What is not there is reported where it would appear.
                self.close()
                raise OSError(error, "inotify_add_watch", directory)
        after_steps, after_identities, after_ok = self._collect(files_list, dirs_list)
        if not after_ok or after_steps != steps or after_identities != before_identities:
            self._changed = True

    @classmethod
    def _collect(
        cls, files: list[Path], directories: list[Path]
    ) -> tuple[dict[str, set[bytes] | None], tuple[tuple[str, tuple[Any, ...] | None], ...], bool]:
        steps: dict[str, set[bytes] | None] = {}
        identities: dict[str, tuple[Any, ...] | None] = {}
        targets: set[str] = set()
        complete = True
        for path in (*files, *directories):
            targets.add(os.path.abspath(os.fspath(path)))
            with contextlib.suppress(OSError):
                targets.add(os.path.realpath(path))
            try:
                for above, name in cls._steps(path):
                    steps.setdefault(above, set())
                    if steps[above] is not None:
                        steps[above].add(name)
                    entry = os.path.join(above, os.fsdecode(name))
                    if entry not in identities:
                        identities[entry] = _file_identity(Path(entry))
            except OSError:
                complete = False
        for directory in directories:
            try:
                resolved = os.path.realpath(directory)
                steps[resolved] = None
                identities[resolved] = _file_identity(Path(resolved))
            except OSError:
                complete = False
        # Unrelated sibling writes inside traversed ancestor directories (e.g.
        # /tmp) change directory mtime/ctime/size without changing any watched
        # entry. Keep full metadata for files, symlinks, missing entries, and
        # whole watched directories; compare (mode, dev, ino, target) for pure
        # ancestor directories.
        whole_dirs = {directory for directory, names in steps.items() if names is None}
        normalized: list[tuple[str, tuple[Any, ...] | None]] = []
        for entry, ident in sorted(identities.items()):
            if (
                ident is not None
                and stat.S_ISDIR(ident[0])
                and entry not in targets
                and entry not in whole_dirs
            ):
                normalized.append((entry, (ident[0], ident[1], ident[2], ident[6])))
            else:
                normalized.append((entry, ident))
        return steps, tuple(normalized), complete

    _steps = staticmethod(_path_steps)

    def changed(self, deadline: float | None = None) -> bool:
        """Whether any of it changed since this was made and until now, or may have.

        Drains up to two ``FIONREAD`` snapshots so notifications that arrive while
        parsing an unrelated batch are still observed, never performs filesystem
        metadata I/O, and conservatively reports ``True`` when notifications remain
        unconsumed or when ``deadline`` is crossed during or after a drained batch.
        """
        if self._handle < 0:
            return True
        drained_any = False
        for _pass in range(2):
            if self._changed:
                return True
            waiting = struct.unpack("i", fcntl.ioctl(self._handle, termios.FIONREAD, bytes(4)))[0]
            if waiting <= 0:
                break
            drained_any = True
            while waiting > 0 and not self._changed:
                if deadline is not None and time.monotonic() >= deadline:
                    self._changed = True
                    return True
                try:
                    reported = os.read(self._handle, 1 << 16)
                except BlockingIOError:
                    break
                if not reported:
                    break
                waiting -= len(reported)
                at = 0
                while at < len(reported):
                    watch, mask, _cookie, length = struct.unpack_from("iIII", reported, at)
                    name = reported[at + 16 : at + 16 + length].rstrip(b"\0")
                    at += 16 + length
                    names = self._names.get(watch, set())
                    self._changed |= bool(mask & self._LOST) or (bool(name) and (names is None or name in names))
            if deadline is not None and time.monotonic() >= deadline:
                self._changed = True
                return True
        if not self._changed:
            if drained_any and deadline is not None and time.monotonic() >= deadline:
                self._changed = True
                return True
            waiting = struct.unpack("i", fcntl.ioctl(self._handle, termios.FIONREAD, bytes(4)))[0]
            if waiting > 0:
                self._changed = True
        return self._changed

    def close(self) -> None:
        handle, self._handle = self._handle, -1
        if handle >= 0:
            os.close(handle)

    # One made for a caller who stopped waiting is nobody's to close.
    __del__ = close


def _watch_checkout(state: tuple[Any, ...] | None, *others: Path) -> tuple[_FileWatch | None, bool]:
    """``(watch, unchanged)``: a watch on all that ``state`` rests on and on ``others``, and whether ``state`` still holds.

    Compared after the watch began, so a state that is unchanged holds for as long
    as the watch reports nothing. The watch is None when the kernel allows none.
    """
    files = [] if state is None else list(itertools.chain(*state[2:]))
    watch = None
    with contextlib.suppress(OSError):
        watch = _FileWatch(
            [*others, *(Path(path) for path, _seen in files)],
            [Path(path) for path, seen in files if seen and stat.S_ISDIR(seen[0])],
        )
    unchanged = state is None or _checkout_unchanged(state)
    if watch is not None and watch._changed:
        unchanged = False
    return watch, unchanged


def _lock_reason(handle: int) -> str | None:
    """The lock reason in the registration directory ``handle``; None when unlocked."""
    try:
        return _read_lock_reason(handle)
    except FileNotFoundError:
        return None


@contextmanager
def _stops_held() -> Iterator[None]:
    """Hold a supervisor stop (SIGTERM, SIGINT, SIGHUP) until every step inside is done.

    Only the main thread runs Python's signal handlers, so only there can a
    stop land between two steps.
    """
    if threading.current_thread() is not threading.main_thread() or not hasattr(signal, "pthread_sigmask"):
        yield
        return
    previous = signal.pthread_sigmask(signal.SIG_BLOCK, {signal.SIGTERM, signal.SIGINT, signal.SIGHUP})
    try:
        yield
    finally:
        signal.pthread_sigmask(signal.SIG_SETMASK, previous)


def _remove_registration(
    registration: _Registration, nonce: str, *, protected_paths: tuple[str, ...] = ()
) -> str | None:
    """Remove exactly ``registration`` -- the directory Git keeps it in, then its checkout -- or say why not.

    Bound to the identity, never to a name: the registration directory must
    still be the proven one, still locked with ``nonce`` -- the creation's
    own, which nothing else ever writes; a directory or inode number reused
    for another registration never carries it -- and the checkout must still
    link to it.  Each directory is renamed to a name only this removal uses
    and judged by what was renamed (the registration by its lock again):
    anything else goes straight back.  Git keeps no record once the
    registration directory is gone, and both renames happen with a stop held,
    so no stop leaves a registration without its checkout or the other way
    round.  Only the renamed copies are deleted afterwards.
    """
    theirs = f"{registration.checkout} is held by something this attempt did not create, left untouched"
    token = secrets.token_hex(8)
    admin_aside = registration.admin.parent.parent / f"{registration.admin.name}.removed-{token}"
    checkout_aside = registration.checkout.with_name(f".{registration.checkout.name}.removed-{token}")
    with _registration_handle(registration) as handle:
        if handle is None:
            if not os.path.lexists(registration.admin) and not os.path.lexists(registration.checkout):
                return None  # removed already: nothing of it is left anywhere
            return theirs
        try:
            if _lock_reason(handle) != nonce:
                return theirs
        except (OSError, UnicodeDecodeError) as error:
            return f"the lock of {registration.checkout} cannot be read: {type(error).__name__}"
    checkout_there = os.path.lexists(registration.checkout)
    if checkout_there:
        now = _proven_registration(
            registration.admin.parent.parent, registration.checkout, protected_paths=protected_paths
        ).registration
        if not registration.same(now) or now is None or now.locked != nonce:
            return theirs

    def _ours(moved: Path, inode: int, *, locked: bool) -> bool:
        found = moved.lstat()
        if found.st_ino != inode or not stat.S_ISDIR(found.st_mode):
            return False
        if not locked:
            return True
        handle = os.open(moved, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            return _lock_reason(handle) == nonce
        finally:
            os.close(handle)

    try:
        with _stops_held():
            os.rename(registration.admin, admin_aside)
            if not _ours(admin_aside, registration.inode, locked=True):
                os.rename(admin_aside, registration.admin)
                return theirs
            if checkout_there:
                refusal = None
                try:
                    os.rename(registration.checkout, checkout_aside)
                    if not _ours(checkout_aside, registration.checkout_inode, locked=False):
                        os.rename(checkout_aside, registration.checkout)
                        refusal = theirs
                except OSError as error:
                    refusal = f"{registration.checkout} could not be moved out: {type(error).__name__}: {error}"
                if refusal:
                    os.rename(admin_aside, registration.admin)
                    return refusal
    except (OSError, UnicodeDecodeError) as error:
        return f"{registration.checkout} could not be removed: {type(error).__name__}: {error}"
    shutil.rmtree(checkout_aside, ignore_errors=True)
    shutil.rmtree(admin_aside, ignore_errors=True)
    return None


class _NewRegistration:
    """The registration one ``_create_worker_worktree`` call makes, named before Git is asked to make it.

    Git records ``nonce`` as the registration's lock reason in the same step
    that makes it, and the lock stays until the lease handing the checkout out
    is recorded (``release``).  Right after Git answers, the checkout's link
    files must prove a registration carrying ``nonce`` (``identity_refusal``);
    that ``_Registration`` is the identity every later step compares, and
    nothing else is ever unlocked, read back or removed as this attempt's.
    """

    def __init__(self, repo_root: Path, path: Path, protected_paths: tuple[str, ...] = ()) -> None:
        self.repo_root, self.path, self.protected_paths = repo_root, path, protected_paths
        self.nonce = f"orchestrator-creating-{os.getpid()}-{secrets.token_hex(16)}"
        self.identity: _Registration | None = None
        self.common_dir: Path | None = None
        #: Discarded (whatever was left) or released: nothing more is this attempt's to hand out.
        self.settled = False
        _CREATIONS_IN_FLIGHT.add(self.nonce)

    def _proof(self) -> _LinkProof:
        if self.common_dir is None:
            self.common_dir = _common_dir(self.repo_root)
        if self.common_dir is None:
            return _LinkProof("unknown", "the repository's common directory cannot be resolved")
        return _proven_registration(self.common_dir, self.path, protected_paths=self.protected_paths)

    def identity_refusal(self) -> str | None:
        """Why the checkout at ``path`` is not the registration Git made locked with this nonce; else its identity is kept."""
        proof = self._proof()
        registration = proof.registration
        if registration is None:
            return f"{self.path} is not proven to be what this attempt created ({proof.detail or proof.kind}), left untouched"
        if registration.locked != self.nonce or registration.recorded != registration.checkout:
            return f"{self.path} is held by something this attempt did not create, left untouched"
        if self.identity is not None and not self.identity.same(registration):
            return f"{self.path} is no longer the registration this attempt created, left untouched"
        self.identity = registration
        return None

    def discard(self) -> str | None:
        """Remove this attempt's registration, and only it; why something is left.

        Anything else at ``path`` belongs to whoever put it there and is left
        untouched.  Either way the attempt is over: nothing of it is released
        or handed out afterwards.
        """
        self.settled = True
        try:
            if self.identity is None:
                if not os.path.lexists(self.path):
                    # Git removes a registration it failed to finish; one still recorded is not proven gone.
                    records = _known_worktree_records(self.repo_root)
                    if records is not None and not any(record.get("locked") == self.nonce for record in records):
                        return None
                    return "a registration of this attempt may remain without its checkout, left untouched"
                refusal = self.identity_refusal()
                if refusal:
                    return refusal
            assert self.identity is not None
            return _remove_registration(self.identity, self.nonce, protected_paths=self.protected_paths)
        except (OSError, UnicodeDecodeError) as error:
            return f"{type(error).__name__}: {error}"
        finally:
            _CREATIONS_IN_FLIGHT.discard(self.nonce)

    def release(self) -> str | None:
        """Unlock the registration once its lease is recorded; why the lease must not stand.

        The lock file is removed through the registration directory proven at
        creation, never looked up again by name, and only while it still
        carries this nonce and the checkout at ``path`` still links to that
        very directory.  Afterwards the path must read back as the same
        registration, unlocked.  Anything else is never unlocked and the
        caller withdraws the lease.  A discarded attempt has nothing left to
        release.
        """
        gone = f"{self.path} is no longer the registration this lease created"
        try:
            if self.settled:
                return None
            if self.identity is None:
                return f"{gone}: its identity was never proven"
            with _registration_handle(self.identity) as handle:
                if handle is None:
                    return f"{gone}: its registration directory was replaced"
                if _lock_reason(handle) != self.nonce:
                    return f"{gone}: it is no longer locked with this attempt's nonce"
                refusal = self.identity_refusal()
                if refusal:
                    return f"{gone}: {refusal}"
                try:
                    os.unlink("locked", dir_fd=handle)
                except OSError as error:
                    # Git's own unlock does just this, by name; here only the proven directory is touched.
                    return f"{gone}: its lock could not be removed from the registration proven: {type(error).__name__}"
                still = _lock_reason(handle)
            back = self._proof().registration
            if still is not None or not self.identity.same(back) or back is None or back.locked is not None:
                return f"{gone}: it does not read back as the same registration, unlocked"
            self.settled = True
            return None
        except (OSError, UnicodeDecodeError) as error:
            return f"{gone}: {type(error).__name__}"
        finally:
            _CREATIONS_IN_FLIGHT.discard(self.nonce)


def _run_git_letting_it_undo(command: list[str], cwd: Path) -> subprocess.CompletedProcess[str]:
    """Run Git; if this process is stopped meanwhile, Git gets to undo its own half-made work.

    ``subprocess.run`` kills the child outright when the caller is interrupted
    (a supervisor's SIGTERM handler raises ``SystemExit``).  ``git worktree
    add`` removes a registration it had not finished making when it is
    terminated, but not when it is killed, so it is terminated and waited for.
    """
    with subprocess.Popen(command, cwd=cwd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True) as process:
        try:
            stdout, stderr = process.communicate()
        except BaseException:
            process.terminate()
            try:
                process.wait(timeout=30)
            except BaseException:
                process.kill()
                raise
            raise
    return subprocess.CompletedProcess(command, process.returncode, stdout, stderr)


def _discard_new_worktree(repo_root: Path, path: Path, mine: _NewRegistration | None) -> str | None:
    """Remove the checkout this attempt registered (``mine``); why something is still at ``path``."""
    if mine is not None:
        return mine.discard()
    if not os.path.lexists(path) and not _worktree_registered_at(repo_root, path):
        return None
    return f"{path} is held by something this attempt did not create, left untouched"


@_entrypoint
def _create_worker_worktree(
    repo_root: Path,
    path: Path,
    branch: str,
    base_sha: str,
    *,
    protected_paths: Iterable[str] = (),
    frozen_base: str | None = None,
    registered: list[_NewRegistration] | None = None,
    expected_head: str | None = None,
) -> tuple[bool, str | None]:
    """Create a registered task worktree from an immutable base commit.

    This is the only creation primitive.  In particular, it must not fall back
    to ``git clone``: a clone has its own common-dir and turns one registry
    repository into a second, competing source authority.

    Git makes the registration locked with a nonce named before it is asked
    (``_NewRegistration``), and its identity is proven from the link files
    before anything else happens there.  From Git's answer on, whatever stops
    this call -- a refusal, an error, a supervisor stop -- removes that very
    registration only, and a stop is raised again.  A caller passing
    ``registered`` receives the registration still locked and releases it
    once it has recorded the lease (or discards it), as does
    ``prepare_worker_workspace`` for every creation made while it leases
    (``_LEASE_REGISTRATIONS``); otherwise it is released here.
    ``expected_head`` pins an existing branch to that exact commit.
    """
    if registered is None:
        registered = _LEASE_REGISTRATIONS.get()
    path.parent.mkdir(parents=True, exist_ok=True)
    plan = _plan_worker_worktree_creation(
        repo_root,
        path,
        branch,
        base_sha,
        protected_paths=protected_paths,
        frozen_base=frozen_base,
        expected_head=expected_head,
    )
    if plan.refusal:
        return False, plan.refusal
    expected_sha, protected = plan.expected_sha, plan.protected
    mine = _NewRegistration(repo_root, path, protected)
    if registered is not None:
        registered.append(mine)

    def _abandon(reason: str) -> tuple[bool, str]:
        # Nothing here is anyone's work yet: no lease has handed it out.
        leftover = mine.discard()
        left = f"; the new registration could not be removed: {leftover}" if leftover else ""
        return False, f"Refusing worker worktree {path} for {branch}: {reason}{left}"

    add, rest = list(plan.command[:3]), list(plan.command[3:])
    try:
        proc = _run_git_letting_it_undo([*add, "--lock", "--reason", mine.nonce, *rest], repo_root)
        if proc.returncode != 0:
            # Git removes a registration it failed to finish on its way out.
            details = (proc.stderr or proc.stdout or "").strip()
            leftover = mine.discard()
            left = f"; {leftover}" if leftover else ""
            return False, f"Failed to create worker worktree {path} for {branch}: {details}{left}"
        refusal = mine.identity_refusal()
        if refusal:
            # Not proven this attempt's: nothing at the path is touched.
            mine.settled = True
            _CREATIONS_IN_FLIGHT.discard(mine.nonce)
            return False, f"Refusing worker worktree {path} for {branch}: {refusal}"
        ref_rc, attached = _git_output(path, "symbolic-ref", "--quiet", "HEAD")
        if ref_rc != 0 or attached != f"refs/heads/{branch}":
            return _abandon(f"created HEAD is not attached to {branch}")
        created_sha = _git_commit_oid(path, "HEAD")
        if created_sha != expected_sha:
            return _abandon(f"created HEAD {created_sha} is not the validated {expected_sha}")
        refusal = _protected_commit_refusal(path, created_sha, protected, worktree_path=path, frozen_base=frozen_base)
        if refusal:
            return _abandon(refusal)
        # Nothing is on disk yet: the protected body domain is excluded first, so
        # neither this read-tree nor any later checkout/merge here writes a body.
        excluded = (
            install_protected_body_sparse(path, frozen_paths=protected)
            if frozen_base is not None else install_protected_body_sparse(path)
        )
        if excluded:
            return _abandon(f"protected_metadata_refused: {excluded}")
        materialize = subprocess.run(
            ["git", "read-tree", "--reset", "-u", created_sha],
            cwd=path,
            capture_output=True,
            text=True,
            check=False,
        )
        if materialize.returncode != 0:
            details = (materialize.stderr or materialize.stdout or "").strip()
            return _abandon(f"materialization failed: {details}")
        ref_rc, attached = _git_output(path, "symbolic-ref", "--quiet", "HEAD")
        if ref_rc != 0 or attached != f"refs/heads/{branch}" or _git_commit_oid(path, "HEAD") != created_sha:
            return _abandon(f"HEAD drifted from {created_sha} during materialization")
        body_refusal = protected_body_checkout_refusal(
            path, require_sparse=True, frozen_paths=protected if frozen_base else ()
        )
        if body_refusal:
            # Left in place, unread and unlocked: every later lease refuses it
            # the same way.  A caller holding it (``registered``) unlocks it
            # once done with it -- a lease after recording its refusal -- or,
            # as a rebuild's rollback, removes it while it is still this identity.
            if registered is None:
                mine.release()
            return False, f"Refusing worker worktree {path} for {branch}: protected_metadata_refused: {body_refusal}"
        if registered is None:
            unlocked = mine.release()
            if unlocked:
                return _abandon(unlocked)
    except BaseException as failure:
        leftover = "it could not be judged"
        with contextlib.suppress(Exception):
            leftover = mine.discard()
        if not isinstance(failure, Exception):
            raise
        left = f"; the new registration could not be removed: {leftover}" if leftover else ""
        return False, f"Refusing worker worktree {path} for {branch}: {type(failure).__name__}: {failure}{left}"
    return True, None


#: How the creator of a registration still locked by its nonce stands.
_CREATOR_EXITED, _CREATOR_RUNNING, _CREATOR_UNKNOWN = "exited", "running", "unknown"


def _creator_state(nonce: str, pid: int) -> str:
    """Whether the creation that locked a registration with ``nonce`` has provably ended."""
    if nonce in _CREATIONS_IN_FLIGHT:
        return _CREATOR_RUNNING
    if pid == os.getpid():
        return _CREATOR_EXITED  # this process, and none of its creations holds it
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return _CREATOR_EXITED
    except PermissionError:
        return _CREATOR_RUNNING  # alive, under another user
    except OSError:
        return _CREATOR_UNKNOWN
    return _CREATOR_RUNNING


def _abandoned_creation_refusal(
    config: dict[str, Any], state: dict[str, Any], target: WorkerLeaseTarget, registration: _Registration
) -> str | None:
    """Why ``registration``, locked by a creation nonce, may not be reclaimed: the one three-way verdict.

    Reclaimed only when it is provably this system's -- the canonical task
    names its path and it is locked by a creation nonce, which nothing else
    writes and no lease leaves behind -- and both its creator and any Git or
    other process are provably gone: the creator's pid has exited (ESRCH),
    no process works in or names the checkout and every process could be
    read (an unreadable one is not one that has exited) and Git holds none
    of its lock files.  Held by an active worker or another task's lease, it
    is provably someone else's; anything else is unknown.  Either way it is
    kept.  Metadata only.
    """
    if target.canonical_record is None:
        # Only the canonical task names the branch and holders judged here; a
        # dispatch snapshot does not, for the lease no more than for the question.
        return f"canonical task record for {target.workspace_task_id} is unavailable"
    match = _CREATION_NONCE.fullmatch(registration.locked or "")
    if match is None:
        return "it is not locked by a creation"
    creator = _creator_state(match[0], int(match["pid"]))
    if creator == _CREATOR_RUNNING:
        return f"still being created (pid {match['pid']})"
    if creator != _CREATOR_EXITED:
        return f"whether its creator (pid {match['pid']}) has exited cannot be read"
    place = registration.checkout
    active = {status.lower() for status in active_worker_statuses(config)}
    try:
        for worker_id, worker in (state.get("workers") or {}).items():
            claimed = worker.get("workspace_path") if isinstance(worker, dict) else None
            if (
                claimed
                and str(worker.get("status") or "").strip().lower() in active
                and Path(str(claimed)).resolve() == place
            ):
                return f"active worker {worker_id} holds it"
        for task_id, lease in ((state.get("worker_worktrees") or {}).get("leases") or {}).items():
            leased = lease.get("path") if isinstance(lease, dict) else None
            if leased and task_id != target.workspace_task_id and Path(str(leased)).resolve() == place:
                return f"the lease of {task_id} names it"
    except (OSError, RuntimeError, ValueError):
        return "its holders cannot be resolved"
    # A creator killed outright leaves its Git child running (materializing,
    # holding the index lock) under init.
    holder, unknown = _processes_in_worktree(place)
    if holder:
        return f"still in use ({holder})"
    if unknown:
        return f"its use cannot be read ({unknown})"
    with _registration_handle(registration) as handle:
        if handle is None:
            return "its registration is no longer the one proven"
        try:
            # Git's own lock files, ``index.lock`` first: an operation not finished, or not undone.
            git_locks = sorted(name for name in os.listdir(handle) if name.endswith(".lock"))
        except OSError as error:
            return f"its registration cannot be listed: {type(error).__name__}"
    if git_locks:
        return f"a Git operation is under way: {', '.join(git_locks)}"
    return None


def _abandoned_creations(
    config: dict[str, Any], state: dict[str, Any], target: WorkerLeaseTarget, *, reclaim: bool
) -> tuple[str | None, frozenset[Path]]:
    """``(refusal, paths)``: a creation stopped before its lease that this dispatch takes back first.

    Only a checkout directory holding a link file at this task's own path
    can be such a creation, so with none there is nothing to judge.  Its link
    files are proven (``_proven_registration``) before anything reads
    through them or runs Git there: a link that proves nothing refuses the
    dispatch; a provably foreign directory is left to the rest of the lease.
    A registration locked by a creation nonce then gets the one verdict
    (``_abandoned_creation_refusal``), the same for the read-only question
    (``reclaim`` False) and the lease; the lease removes it bound to the
    identity it was judged as (``_remove_registration``).
    """
    path = target.worktree_path
    if not os.path.lexists(path / ".git"):
        return None, frozenset()
    common_dir = _common_dir(target.repo_root)
    if common_dir is None:
        return f"registration_unproven: {path}: the repository's common directory cannot be resolved", frozenset()
    proof = _proven_registration(common_dir, path, protected_paths=target.protected_paths)
    if proof.kind in {"absent", "foreign"}:
        return None, frozenset()
    if proof.registration is None:
        return f"registration_unproven: {path}: {proof.detail}", frozenset()
    registration = proof.registration
    if not _CREATION_NONCE.fullmatch(registration.locked or ""):
        return None, frozenset()
    if registration.recorded != registration.checkout:
        return f"abandoned_creation_kept: {path}: Git records it at {registration.recorded}", frozenset()
    refusal = _abandoned_creation_refusal(config, state, target, registration)
    if refusal:
        return f"abandoned_creation_kept: {path}: {refusal}", frozenset()
    if not reclaim:
        return None, frozenset({registration.checkout})
    error = _remove_registration(registration, registration.locked or "", protected_paths=target.protected_paths)
    if error:
        return f"abandoned_creation_kept: {path}: {error}", frozenset()
    return None, frozenset({registration.checkout})


def _classify_worktree_dirt(
    porcelain_status: str | bytes,
    worktree_path: Path | None = None,
    materialized_paths=None,
) -> tuple[str, list[str]]:
    """Compatibility view over the shared handoff-cleanliness policy.

    The legacy labels remain only for call sites/tests while the policy itself
    lives in ``worktree_cleanliness`` and is also used by task_finalize.sh.
    """
    inspection = _inspect_porcelain(
        porcelain_status,
        worktree_path=worktree_path,
        materialized_paths=materialized_paths,
    )
    if inspection.kind == "clean":
        return "clean", []
    if inspection.kind == "orchestrator_seed_only":
        return "scratch_only", [path for _code, path in inspection.entries]
    return "real", []

@_entrypoint
def _git_output(
    cwd: Path,
    *args: str,
    env: dict[str, str] | None = None,
    timeout: float | None = None,
) -> tuple[int, str]:
    if not cwd or not Path(cwd).exists():
        return 1, ""
    if timeout is not None and timeout <= 0:
        return 1, ""
    try:
        proc = subprocess.run(
            ["git", *args],
            cwd=cwd,
            capture_output=True,
            text=True,
            check=False,
            env={**os.environ, **env} if env else None,
            timeout=timeout,
        )
        return proc.returncode, (proc.stdout or "").strip()
    except (OSError, ValueError, subprocess.TimeoutExpired):
        return 1, ""

@_entrypoint
def _run_git_network_command(
    cwd: Path,
    args: list[str],
    *,
    timeout_seconds: float | None,
) -> tuple[subprocess.CompletedProcess[str] | None, str | None]:
    """Run a remote git operation with a bounded wait.

    Worktree preflight runs in the supervisor's critical path.  A wedged
    HTTPS remote must fail this one lease closed, rather than consuming every
    scheduler tick and hiding useful capacity behind a stuck subprocess.
    ``None`` keeps direct unit-test callers backward compatible.
    """
    kwargs: dict[str, Any] = {
        "cwd": cwd,
        "capture_output": True,
        "text": True,
        "check": False,
    }
    if timeout_seconds is not None:
        kwargs["timeout"] = timeout_seconds
    try:
        return subprocess.run(["git", *args], **kwargs), None
    except subprocess.TimeoutExpired:
        limit = float(timeout_seconds or 0)
        return None, f"git network command timed out after {limit:g}s"
    except (OSError, ValueError) as exc:
        return None, f"git network command could not start: {type(exc).__name__}: {exc}"

@_entrypoint
def _git_commit_oid(
    cwd: Path,
    ref: str,
    *,
    env: dict[str, str] | None = None,
    timeout: float | None = None,
) -> str | None:
    kwargs: dict[str, Any] = {}
    if env is not None:
        kwargs["env"] = env
    if timeout is not None:
        kwargs["timeout"] = timeout
    returncode, output = _git_output(cwd, "rev-parse", "--verify", f"{ref}^{{commit}}", **kwargs)
    oid = output.splitlines()[0].strip() if output else ""
    return oid if returncode == 0 and re.fullmatch(r"[0-9a-fA-F]{40,64}", oid) else None

@_entrypoint
def _git_operation_in_progress(worktree_path: Path) -> bool:
    # REBASE_HEAD records the commit currently being replayed, but Git may
    # retain it after a successful rebase has finished.  The authoritative
    # in-progress signals are rebase-merge/rebase-apply below; treating a stale
    # REBASE_HEAD as active permanently jams an otherwise reusable worktree.
    for marker in ("MERGE_HEAD", "CHERRY_PICK_HEAD", "REVERT_HEAD"):
        returncode, _ = _git_output(worktree_path, "rev-parse", "--verify", "-q", marker)
        if returncode == 0:
            return True
    for marker in ("rebase-merge", "rebase-apply"):
        returncode, raw_path = _git_output(worktree_path, "rev-parse", "--git-path", marker)
        if returncode != 0 or not raw_path:
            return True
        marker_path = Path(raw_path)
        if not marker_path.is_absolute():
            marker_path = worktree_path / marker_path
        if marker_path.exists():
            return True
    return False

def _interrupted_merge_snapshot(worktree_path: Path) -> dict[str, bytes] | None:
    """Read only an attached merge's recovery state; never resolve or commit it.

    The logical index is used for the seal because git status can rewrite index
    stat-cache bytes without changing the staged tree. The raw index is also
    backed up, together with all merge control files, for exact recovery.
    """
    branch_rc, branch = _git_output(worktree_path, "symbolic-ref", "--quiet", "HEAD")
    if branch_rc or not branch or not _git_commit_oid(worktree_path, "MERGE_HEAD"):
        return None
    snapshot: dict[str, bytes] = {
        "HEAD_BRANCH": branch.encode("utf-8"),
    }
    try:
        for marker in ("index.lock", "rebase-merge", "rebase-apply", "sequencer", "CHERRY_PICK_HEAD", "REVERT_HEAD"):
            rc, name = _git_output(worktree_path, "rev-parse", "--git-path", marker)
            if rc or not name:
                return None
            path = Path(name) if Path(name).is_absolute() else worktree_path / name
            if path.exists() or path.is_symlink():
                return None
        for marker in ("index", "MERGE_HEAD", "MERGE_MSG", "MERGE_MODE", "AUTO_MERGE", "ORIG_HEAD", "MERGE_AUTOSTASH"):
            rc, name = _git_output(worktree_path, "rev-parse", "--git-path", marker)
            if rc or not name:
                return None
            path = Path(name) if Path(name).is_absolute() else worktree_path / name
            if path.is_symlink():
                return None
            if path.exists():
                snapshot[marker] = path.read_bytes()
        if not snapshot.get("index") or not snapshot.get("MERGE_HEAD"):
            return None
        if "MERGE_AUTOSTASH" in snapshot and _interrupted_merge_autostash_oid(worktree_path, snapshot) is None:
            # `git merge --autostash` (or merge.autoStash) parks the pre-merge
            # dirty work in a stash-like commit that only this file references,
            # and git prunes that commit as soon as the file is gone.  A value
            # that no longer names a commit means the parked work is already
            # unrecoverable; refuse rather than seal a merge whose continuation
            # would silently finish without it.
            return None
        proc = subprocess.run(["git", "ls-files", "--stage", "-z"], cwd=worktree_path, capture_output=True, check=False)
        if proc.returncode:
            return None
        snapshot["index-entries"] = proc.stdout
        return snapshot
    except OSError:
        return None


def _interrupted_merge_autostash_oid(worktree_path: Path, snapshot: dict[str, bytes]) -> str | None:
    """Return the commit parked by ``git merge --autostash``, or None if absent or unresolvable."""
    raw = snapshot.get("MERGE_AUTOSTASH")
    if raw is None:
        return None
    oid = raw.decode("ascii", errors="replace").strip()
    if not re.fullmatch(r"[0-9a-fA-F]{40,64}", oid):
        return None
    resolved = _git_commit_oid(worktree_path, oid)
    return resolved if resolved and resolved.lower() == oid.lower() else None


def _interrupted_merge_worktree_fingerprint(
    worktree_path: Path | str,
    inspection: WorktreeInspection,
) -> str | None:
    """Hash the exact dirty worktree entries as Git itself tracks them.

    Every entry is bound by its porcelain code and path, then by the state Git
    records for that path: a regular file by its executable mode (100644 or
    100755, derived from the owner execute bit exactly as Git does) and its
    independent content hash; a symlink by its target; a plain directory by type
    only. mtime, ctime and the index stat cache are deliberately not bound, so a
    stat refresh cannot break a legitimate continuation.

    Entries and digests are serialized into an unambiguous structured payload to
    prevent serialization ambiguity across entries.

    Returns None when the state cannot be read exactly (``git status`` failed,
    an unreadable file was encountered, or a nested repository is present).
    Callers must fail closed on None: neither seal nor resume a merge whose
    working files cannot be completely preserved and restored.
    """
    if inspection.kind == "status_failed":
        return None
    path_root = Path(worktree_path)
    entries: list[dict[str, Any]] = []
    for code, path in inspection.entries:
        if in_protected_body_domain(path):
            # Its body could be neither bound nor preserved without reading it.
            return None
        candidate = path_root / path
        try:
            metadata = candidate.lstat()
        except FileNotFoundError:
            entries.append({
                "code": code,
                "path": path,
                "type": "absent",
            })
            continue
        except OSError:
            return None
        if stat.S_ISLNK(metadata.st_mode):
            try:
                target = os.readlink(candidate)
            except OSError:
                return None
            target_hash = hashlib.sha256(target.encode("utf-8", errors="surrogateescape")).hexdigest()
            entries.append({
                "code": code,
                "path": path,
                "target_hash": target_hash,
                "type": "symlink",
            })
        elif stat.S_ISREG(metadata.st_mode):
            # Git keeps exactly one permission bit for a regular file and
            # derives it from the owner execute bit; a mode change on an
            # already-dirty file leaves the porcelain code untouched, so it
            # has to be bound here.
            git_mode = "100755" if metadata.st_mode & stat.S_IXUSR else "100644"
            content_digest = hashlib.sha256()
            try:
                with candidate.open("rb") as handle:
                    for chunk in iter(lambda: handle.read(1024 * 1024), b""):
                        content_digest.update(chunk)
            except OSError:
                return None
            entries.append({
                "code": code,
                "content_hash": content_digest.hexdigest(),
                "mode": git_mode,
                "path": path,
                "type": "regular",
            })
        elif stat.S_ISDIR(metadata.st_mode):
            nested = _interrupted_merge_directory_fingerprint(candidate)
            if nested is None:
                return None
            entries.append({
                "code": code,
                "path": path,
                "type": "dir",
            })
        else:
            entries.append({
                "code": code,
                "mode": f"{metadata.st_mode:o}",
                "path": path,
                "size": metadata.st_size,
                "type": "special",
            })

    payload = {
        "entries": entries,
        "entry_count": len(entries),
        "kind": inspection.kind,
    }
    payload_bytes = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8", errors="surrogatepass")
    return hashlib.sha256(payload_bytes).hexdigest()


def _interrupted_merge_directory_fingerprint(directory: Path) -> bytes | None:
    """Bind a directory entry of the porcelain listing.

    ``git status --untracked-files=all`` lists the files inside a plain
    directory individually, so an ordinary directory entry carries no further
    file state.

    A nested git repository (a submodule gitlink, or an untracked checkout)
    cannot be completely sealed, indexed, and backed up across repositories
    by single-repository interrupted merge recovery. Return None so that
    both seal creation and continuation fail closed.
    """
    try:
        if (directory / ".git").exists():
            return None
    except OSError:
        return None
    return b"dir\0"


def _interrupted_merge_fingerprint(
    snapshot: dict[str, bytes],
    worktree_path: Path | str | WorktreeInspection,
    inspection: WorktreeInspection | None = None,
) -> str | None:
    """Seal an attached merge: control files, logical index and exact working files.

    Returns None when the working files cannot be bound exactly; callers fail
    closed on None.
    """
    if isinstance(worktree_path, WorktreeInspection):
        inspection = worktree_path
        wt_path = None
    else:
        wt_path = Path(worktree_path)
    binding = {name: hashlib.sha256(data).hexdigest() for name, data in snapshot.items() if name != "index"}
    if wt_path is not None and inspection is not None:
        worktree_fingerprint = _interrupted_merge_worktree_fingerprint(wt_path, inspection)
        if worktree_fingerprint is None:
            return None
        binding["worktree"] = worktree_fingerprint
    elif inspection is not None:
        binding["worktree"] = inspection.fingerprint
    return hashlib.sha256(json.dumps(binding, sort_keys=True).encode()).hexdigest()


@_entrypoint
def _prune_worktree_lease_blocks(bucket: dict[str, Any]) -> None:
    """Forget streaks that nothing has touched for days.

    The counter is durable state, and `_clear_worktree_lease_block` only runs
    when a task actually leases a worktree. A task that is blocked and then
    abandoned -- finished, cancelled, renamed -- never reaches that path, so
    without an expiry its entry would sit in `state.json` forever. Supervisor
    ticks are minutes apart, so anything untouched for days is also no longer a
    *consecutive* streak; dropping it restarts the count, which is the honest
    reading.
    """

    cutoff = datetime.now(UTC) - timedelta(hours=WORKTREE_LEASE_BLOCK_RETENTION_HOURS)
    for key, entry in list(bucket.items()):
        if not isinstance(entry, dict):
            bucket.pop(key, None)
            continue
        # An unparseable timestamp is kept: expiring a streak we cannot date is
        # the failure mode this whole task exists to remove. A hand-edited entry
        # can also be naive; read it as UTC rather than raising inside dispatch.
        last_at = _parse_iso_utc(entry.get("last_at") or entry.get("first_at"))
        if last_at is None:
            continue
        if last_at.tzinfo is None:
            last_at = last_at.replace(tzinfo=UTC)
        if last_at < cutoff:
            bucket.pop(key, None)

def _recorded_protected_paths(*records: object) -> tuple[str, ...]:
    """Union of protection named by a task record and/or request metadata.

    Used only to keep protected bodies out of fingerprints; union is the
    restrictive reading.  A malformed value raises so callers fail closed.
    """
    paths: set[str] = set()
    for record in records:
        if isinstance(record, dict):
            paths.update(normalize_protected_paths(record.get("protected_paths")))
    return tuple(sorted(paths))


def _worker_recorded_protected_paths(worker: dict[str, Any], task: dict[str, Any] | None) -> tuple[str, ...]:
    request = worker.get("request_snapshot")
    metadata = request.get("metadata") if isinstance(request, dict) else None
    return _recorded_protected_paths(task, metadata)


@_entrypoint
def compute_worktree_state_identity(
    worktree_path: Path | str,
    *,
    materialized_paths: Iterable[object] | None = None,
    protected_paths: Iterable[str] = (),
    frozen_base: str | None = None,
) -> str:
    """Compute an auditable, secret-free identity of the worktree state."""
    try:
        path = Path(worktree_path).resolve()
    except (OSError, RuntimeError, ValueError):
        return "unresolvable_path"
    if not path.exists() or not path.is_dir() or not (path / ".git").exists():
        return "missing_worktree"
    if git_metadata_source_refusal(path, protected_paths=tuple(protected_paths or ())):
        return "protected_metadata_refused:none"
    head_sha = _git_commit_oid(path, "HEAD") or "none"
    if _git_operation_in_progress(path):
        return f"unresolved_git_operation:{head_sha}"
    try:
        if _protected_commit_refusal(
            path,
            "HEAD",
            normalize_protected_paths(list(protected_paths or ())),
            worktree_path=path,
            check_index=True,
            frozen_base=frozen_base,
        ):
            return f"protected_metadata_refused:{head_sha}"
        with _without_optional_git_locks():
            inspection = inspect_worktree(
                path, materialized_paths=materialized_paths, protected_paths=protected_paths, frozen_base=frozen_base
            )
    except ProtectedPathPolicyError:
        return f"protected_policy_invalid:{head_sha}"
    if inspection.kind == "clean":
        return f"clean:{head_sha}"
    if inspection.kind == "orchestrator_seed_only":
        return f"orchestrator_seed_only:{inspection.fingerprint}:{head_sha}"
    return f"{inspection.kind}:{inspection.fingerprint}:{head_sha}"


def _worker_worktree_activity_failure(worker: dict[str, Any], reason: str) -> bool:
    """Record a non-healthy worktree probe without retaining sensitive detail."""
    previous = worker.get("worktree_activity")
    previous = dict(previous) if isinstance(previous, dict) else {}
    activity = {
        "status": "unverifiable",
        "reason": reason,
    }
    if previous.get("last_activity_at"):
        activity["last_activity_at"] = previous["last_activity_at"]
    if previous.get("head_sha"):
        activity["head_sha"] = previous["head_sha"]
    if previous.get("dirty_mtime_at"):
        activity["dirty_mtime_at"] = previous["dirty_mtime_at"]
    if previous.get("dirty_path_count") is not None:
        activity["dirty_path_count"] = previous["dirty_path_count"]
    if activity == previous:
        return False
    worker["worktree_activity"] = activity
    return True


@_entrypoint
def observe_worker_worktree_activity(
    config: dict[str, Any],
    state: dict[str, Any],
    worker: dict[str, Any],
    task: dict[str, Any] | None = None,
    *,
    now: datetime | None = None,
) -> bool:
    """Observe trusted task-worktree activity for the lifecycle stall guard.

    This is deliberately a probe, not a lease or scheduler.  A worker's
    Supervisor-created task worktree is trusted only when its path, branch,
    repository common directory, and registered worktree record still agree.
    Git status is then reduced to task-owned (blocking) entries; Supervisor
    materialized context is excluded by the same cleanliness policy used at
    handoff.  The worker record keeps only opaque state needed to compare the
    next poll: timestamps, a commit SHA, a count, and reason codes.
    """
    now_dt = (now or datetime.now(UTC)).astimezone(UTC)
    if str(worker.get("workspace_mode") or "") != "isolated_worktree":
        # Legacy/file-inbox workers have no trusted worktree activity source.
        return False

    raw_path = str(worker.get("workspace_path") or "").strip()
    if not raw_path:
        return _worker_worktree_activity_failure(worker, "missing_worktree")
    try:
        worktree_path = Path(raw_path).expanduser().resolve()
    except (OSError, RuntimeError, ValueError):
        return _worker_worktree_activity_failure(worker, "unresolvable_worktree")
    if not worktree_path.exists() or not worktree_path.is_dir() or not (worktree_path / ".git").exists():
        return _worker_worktree_activity_failure(worker, "missing_worktree")

    # A path in worker state is not sufficient authority by itself. Reuse the
    # registry binding and worktree identity checks from workspace leasing so a
    # stale/foreign checkout cannot manufacture a fresh activity timestamp.
    try:
        task_record = task if isinstance(task, dict) else canonical_task_record(config, worker.get("task_id"))
        if not isinstance(task_record, dict) and worker.get("repository_id"):
            task_record = {
                "id": worker.get("task_id"),
                "repository": worker.get("repository_id"),
            }
        repo_root, _repo_source = worker_task_repo_root(config, task_record)
        if repo_root is None or not _worktree_matches_repo_common_dir(
            repo_root, worktree_path, protected_paths=_worker_recorded_protected_paths(worker, task_record)
        ):
            return _worker_worktree_activity_failure(worker, "untrusted_repository")
        expected_branch = str(worker.get("workspace_branch") or "").strip()
        if not expected_branch:
            expected_branch = worker_task_branch(config, str(worker.get("task_id") or ""), task_record)
        branch_rc, current_branch = _git_output(
            worktree_path, "symbolic-ref", "--quiet", "--short", "HEAD"
        )
        is_valid_review_head = False
        if branch_rc != 0 or not current_branch or current_branch != expected_branch:
            head_sha = _git_commit_oid(worktree_path, "HEAD")
            if head_sha:
                review_head = (
                    worker.get("review_head")
                    or worker.get("approved_head")
                    or (task_record.get("review_submission") or {}).get("remote_sha")
                    or task_record.get("approved_head")
                )
                if review_head and head_sha == review_head:
                    is_valid_review_head = True
            if not is_valid_review_head:
                return _worker_worktree_activity_failure(worker, "wrong_branch")
        registered = False
        for record in _git_worktree_records(repo_root):
            record_path = str(record.get("worktree") or "").strip()
            if not record_path:
                continue
            try:
                same_path = Path(record_path).resolve() == worktree_path
            except (OSError, RuntimeError, ValueError):
                same_path = False
            if same_path and (_worktree_record_branch(record) == expected_branch or is_valid_review_head):
                registered = True
                break
        if not registered:
            return _worker_worktree_activity_failure(worker, "unregistered_worktree")
        head_sha = _git_commit_oid(worktree_path, "HEAD")
        if not head_sha:
            return _worker_worktree_activity_failure(worker, "head_unreadable")
        if _protected_commit_refusal(
            worktree_path,
            head_sha,
            _worker_recorded_protected_paths(worker, task_record),
            worktree_path=worktree_path,
            check_index=True,
            frozen_base=frozen_task_base(task_record),
        ):
            return _worker_worktree_activity_failure(worker, "protected_metadata_refused")
        with _without_optional_git_locks():
            status_proc = subprocess.run(
                ["git", "status", "--porcelain=v1", "-z", "--untracked-files=all"],
                cwd=worktree_path,
                capture_output=True,
                check=False,
            )
        if status_proc.returncode != 0:
            return _worker_worktree_activity_failure(worker, "status_unreadable")
        entries = _parse_porcelain_entries(status_proc.stdout)
        materialized_paths = _worker_materialized_context_paths(state, worker)
        blocking_entries = _blocking_dirt_entries(
            entries,
            worktree_path=worktree_path,
            materialized_paths=materialized_paths,
        )
        dirty_mtimes: list[datetime] = []
        for code, rel_path in blocking_entries:
            try:
                metadata = (worktree_path / rel_path).lstat()
                dirty_mtime = datetime.fromtimestamp(metadata.st_mtime, tz=UTC)
                # A future timestamp cannot prove that the worker wrote during
                # this poll window.  Ignore it (as with a deleted/unreadable
                # path) rather than clamping it to ``now``: clamping turns a
                # single clock-skewed file into fresh activity on every poll.
                if dirty_mtime <= now_dt:
                    dirty_mtimes.append(dirty_mtime)
            except FileNotFoundError:
                # A deleted tracked path is expected to be absent at this
                # point. Keep the rest of this status sample: another dirty
                # path may still provide valid activity evidence.
                if "D" in code:
                    continue
                return _worker_worktree_activity_failure(worker, "dirty_mtime_unreadable")
            except (OSError, OverflowError, ValueError):
                # A dirty path whose timestamp cannot be read is not evidence
                # of activity. Do not let a partial status sample keep a worker
                # alive.
                return _worker_worktree_activity_failure(worker, "dirty_mtime_unreadable")
    except Exception:
        # Git/registry failures are diagnostic only. They must never become a
        # healthy activity signal or break settlement of the worker itself.
        return _worker_worktree_activity_failure(worker, "probe_failed")

    previous = worker.get("worktree_activity")
    previous = dict(previous) if isinstance(previous, dict) else {}
    previous_head = str(previous.get("head_sha") or "")
    previous_dirty_mtime = _parse_iso_utc(str(previous.get("dirty_mtime_at") or ""))
    previous_activity = _parse_iso_utc(str(previous.get("last_activity_at") or ""))
    dirty_mtime = max(dirty_mtimes) if dirty_mtimes else None

    activity_candidates: list[datetime] = []
    if previous_head and previous_head != head_sha:
        # The commit timestamp is not authoritative for when this poll first
        # observed the transition (it may have been authored earlier), so use
        # the trusted observation time.
        activity_candidates.append(now_dt)
    if dirty_mtime is not None:
        if previous_dirty_mtime is not None:
            if dirty_mtime > previous_dirty_mtime:
                activity_candidates.append(dirty_mtime)
        else:
            launch_at = _parse_iso_utc(str(worker.get("last_event_at") or ""))
            if launch_at is None or dirty_mtime > launch_at.astimezone(UTC):
                activity_candidates.append(dirty_mtime)
    candidate = max(activity_candidates) if activity_candidates else None
    last_activity = previous_activity
    if candidate is not None and (last_activity is None or candidate > last_activity):
        last_activity = candidate

    activity: dict[str, Any] = {
        "status": "verified",
        "head_sha": head_sha,
        "dirty_path_count": len(blocking_entries),
    }
    if dirty_mtime is not None:
        activity["dirty_mtime_at"] = isoformat_utc(dirty_mtime)
    if last_activity is not None:
        activity["last_activity_at"] = isoformat_utc(last_activity)
    if activity == previous:
        return False
    worker["worktree_activity"] = activity
    return True


@_entrypoint
def _record_worktree_lease_block(
    config: dict[str, Any],
    state: dict[str, Any],
    *,
    task_id: str,
    refresh_status: str,
    message: str,
    worktree_path: Path | str | None = None,
    materialized_paths: Any = None,
    worktree_state_identity: str | None = None,
    protected_paths: Iterable[str] = (),
    frozen_base: str | None = None,
) -> int:
    """Count consecutive lease blocks and escalate once they stop being noise.

    A single blocked lease is ordinary: the next tick usually clears it. What is
    not ordinary is the same block repeating unchanged forever. On 2026-08-05 ten
    tasks were blocked 1713 times over ~8h without one escalation, because each
    attempt only appended an activity record and returned. `active_workers=0`
    alongside a non-empty queue is not itself an alarm condition, so the fleet
    read as healthy the entire time.

    Returns the current consecutive count.
    """

    bucket = state.setdefault("worker_worktree_lease_blocks", {})
    _prune_worktree_lease_blocks(bucket)
    key = normalize_agent_id(task_id) or task_id
    entry = bucket.get(key)
    if not isinstance(entry, dict) or entry.get("refresh_status") != refresh_status:
        entry = {"count": 0, "first_at": utc_now(), "refresh_status": refresh_status, "escalated": False}
    entry["count"] = int(entry.get("count") or 0) + 1
    entry["last_at"] = utc_now()
    entry["message"] = message
    if protected_paths:
        entry["protected_paths"] = list(protected_paths)
    if frozen_base is not None:
        entry["frozen_evidence_base_sha"] = frozen_base

    if worktree_path is not None:
        try:
            wp = Path(worktree_path).resolve()
            entry["worktree_path"] = str(wp)
            if worktree_state_identity is None:
                worktree_state_identity = compute_worktree_state_identity(
                    wp, materialized_paths=materialized_paths, protected_paths=protected_paths, frozen_base=frozen_base
                )
            entry["worktree_state_identity"] = worktree_state_identity
        except (OSError, RuntimeError, ValueError):
            entry["worktree_path"] = str(worktree_path)
            if worktree_state_identity is not None:
                entry["worktree_state_identity"] = worktree_state_identity
    elif worktree_state_identity is not None:
        entry["worktree_state_identity"] = worktree_state_identity

    if materialized_paths is not None:
        entry["materialized_paths"] = list(materialized_paths)

    bucket[key] = entry

    threshold = max(2, int(worker_runtime_settings(config).get("lease_block_escalate_after", 5)))
    if entry["count"] >= threshold and not entry.get("escalated"):
        entry["escalated"] = True
        console_log(
            f"worktree lease blocked repeatedly: task={task_id} count={entry['count']} "
            f"status={refresh_status} -- dispatch for this task is stuck and needs an owner decision",
            quiet=SUPERVISOR_LOG_QUIET,
        )
        write_activity_log(
            config,
            {
                "type": "dispatch_blocked_worktree_lease_escalated",
                "task_id": task_id,
                "message": (
                    f"Worktree lease has been blocked {entry['count']} consecutive times with "
                    f"`{refresh_status}`. This will not clear on its own: {message}"
                ),
                "refresh_status": refresh_status,
                "consecutive_blocks": entry["count"],
                "first_blocked_at": entry.get("first_at"),
            },
        )
    return int(entry["count"])

@_entrypoint
def _clear_worktree_lease_block(state: dict[str, Any], task_id: str) -> None:
    bucket = state.get("worker_worktree_lease_blocks")
    if isinstance(bucket, dict):
        bucket.pop(normalize_agent_id(task_id) or task_id, None)

# Refresh status token for a reused worktree denied by real dirt. The refresh returns
# "<token>: <what git actually reported>" so an operator reads the offending paths
# instead of a fixed guess; callers must therefore compare on the token, not the
# whole string.
_SKIPPED_DIRTY_WORKTREE = "skipped_dirty_worktree"


@_entrypoint
def _lease_status_kind(refresh_status: str | None) -> str:
    """The stable token of a refresh status, dropping any ': <detail>' suffix."""
    return str(refresh_status or "").split(":", 1)[0].strip()


@_entrypoint
def _is_skipped_dirty_worktree(refresh_status: str | None) -> bool:
    return _lease_status_kind(refresh_status) == _SKIPPED_DIRTY_WORKTREE


@_entrypoint
def _dirty_worktree_detail(refresh_status: str | None) -> str:
    status = str(refresh_status or "")
    prefix = f"{_SKIPPED_DIRTY_WORKTREE}:"
    if status.startswith(prefix):
        detail = status[len(prefix) :].strip()
        if detail:
            return detail
    return "dirty changes"


def _checkout_metadata_refusal(
    worktree_path: Path,
    commit: str,
    protected: tuple[str, ...],
    frozen_base: str | None,
    *,
    current: bool = False,
) -> str | None:
    """Why a reused checkout may not be read (``current``) or moved to ``commit``.

    A target is judged for this very checkout too: its domain entries need the
    exclusion in place before any checkout/merge writes them.
    """
    return _protected_commit_refusal(
        worktree_path,
        commit,
        protected,
        worktree_path=worktree_path if current else None,
        check_index=current,
        checkout_into=None if current else worktree_path,
        frozen_base=frozen_base,
    )


def _inspect_reused_checkout(
    repo_root: Path,
    worktree_path: Path,
    protected: tuple[str, ...],
    materialized_paths,
    frozen_base: str | None,
) -> tuple[str | None, str | None]:
    """``(refusal, HEAD)`` for what a reused checkout holds right now."""
    # The shared repository-identity rule (exact top level, same resolved Git
    # common directory); any unanswerable metadata is a refusal.
    if not shares_git_common_dir(repo_root, worktree_path, protected_paths=protected):
        return "wrong_worktree: path is not the expected repository worktree", None

    if _git_operation_in_progress(worktree_path):
        return "unresolved_git_operation", None

    # Status, hashing and every later checkout/merge happen only after the
    # current checkout's immutable metadata has been proven safe.
    refusal = _checkout_metadata_refusal(worktree_path, "HEAD", protected, frozen_base, current=True)
    if refusal:
        return refusal, None

    with _without_optional_git_locks():
        status_proc = subprocess.run(
            ["git", "status", "--porcelain=v1", "-z", "--untracked-files=all"],
            cwd=worktree_path,
            capture_output=True,
            check=False,
        )
    if status_proc.returncode != 0:
        return "status_failed", None
    if status_proc.stdout:
        inspection = _inspect_porcelain(
            status_proc.stdout,
            worktree_path=worktree_path,
            materialized_paths=materialized_paths,
        )
        if not inspection.handoff_clean:
            return f"{_SKIPPED_DIRTY_WORKTREE}: {inspection.detail}", None

    local_head = _git_commit_oid(worktree_path, "HEAD")
    if not local_head:
        return "unverifiable_refs: missing local HEAD", None
    return None, local_head


class _LeaseHeadPlan(NamedTuple):
    """The commit a lease must sit on, and how a checkout gets there."""

    refusal: str | None
    target: str | None = None
    #: ``keep``, ``merge`` (fast-forward the attached branch), ``checkout``
    #: (pin detached) or ``attach`` (return a detached checkout to its branch).
    action: str = "keep"


def _plan_lease_head(
    repo_root: Path,
    git_dir: Path,
    local_head: str,
    attached_branch: str | None,
    expected_branch: str,
    required_head: str | None,
) -> _LeaseHeadPlan:
    """Judge branch and commit identity for a lease from refs and ancestry alone.

    ``attached_branch`` is None for a detached HEAD.  ``git_dir`` is where the
    checkout's history is read: the checkout itself, or the registry repository
    for one that does not exist yet.
    """
    if required_head:
        required_head = str(required_head).strip()
        expected_head = _git_commit_oid(repo_root, required_head)
        if not expected_head or expected_head != required_head:
            return _LeaseHeadPlan("review_head_unavailable")
        if local_head == expected_head:
            return _LeaseHeadPlan(None, expected_head)
        review_contains_rc, _ = _git_output(git_dir, "merge-base", "--is-ancestor", local_head, expected_head)
        if review_contains_rc == 0:
            # local_head is an ancestor of expected_head: fast-forward task branch if attached, or checkout.
            return _LeaseHeadPlan(None, expected_head, "merge" if attached_branch == expected_branch else "checkout")
        # R1: Check if expected_head is an ancestor of local_head (workspace
        # advanced past submitted source, e.g. post-merge dev fast-forward).
        # The reviewer needs the exact submitted source, so checkout to it.
        reverse_rc, _ = _git_output(git_dir, "merge-base", "--is-ancestor", expected_head, local_head)
        if reverse_rc != 0:
            return _LeaseHeadPlan(f"review_head_mismatch: local={local_head}, expected={expected_head}")
        # A backward pin must not orphan clean, committed detached work.
        if attached_branch is None:
            # Restrict preservation to durable branch refs, not HEAD/reflog.
            preserved_rc, preserved_refs = _git_output(
                git_dir, "for-each-ref", "--format=%(refname)",
                "--contains", local_head, "refs/heads/", "refs/remotes/",
            )
            if preserved_rc != 0 or not preserved_refs.strip():
                return _LeaseHeadPlan(f"review_head_mismatch: unpreserved detached work at {local_head}")
        return _LeaseHeadPlan(None, expected_head, "checkout")

    # Mutable owner lease: ensure attached to the expected branch.
    if attached_branch is not None:
        if attached_branch != expected_branch:
            return _LeaseHeadPlan(f"wrong_branch: expected {expected_branch}, found {attached_branch}")
        return _LeaseHeadPlan(None, local_head)
    # HEAD is detached (e.g. left by reviewer lease). Re-attach to expected_branch.
    expected_head = (
        _git_commit_oid(repo_root, f"refs/heads/{expected_branch}")
        or _git_commit_oid(repo_root, f"origin/{expected_branch}")
        or _git_commit_oid(repo_root, expected_branch)
    )
    if not expected_head:
        return _LeaseHeadPlan(f"wrong_branch: expected {expected_branch}, branch ref not found in repo")
    # Validate that the detached checkout is a legitimate saved review pin (i.e. contained in expected_head)
    # before switching to avoid losing unreferenced committed commits (drift D).
    if local_head != expected_head:
        is_anc_rc, _ = _git_output(git_dir, "merge-base", "--is-ancestor", local_head, expected_head)
        if is_anc_rc != 0:
            return _LeaseHeadPlan(
                f"wrong_branch: expected {expected_branch} ({expected_head}), "
                f"found detached HEAD at {local_head} with unmerged commits"
            )
    if not _git_ref_exists(repo_root, f"refs/heads/{expected_branch}"):
        refusal = _branch_creation_refusal(repo_root, expected_branch)
        if refusal:
            return _LeaseHeadPlan(refusal)
    return _LeaseHeadPlan(None, expected_head, "attach")


def _lease_move_lock_refusal(worktree_path: Path, action: str, branch: str) -> str | None:
    """A lock that would stop this move, even one that stays on the same commit."""
    names = ["HEAD", "index"]
    if action == "merge":
        names += ["ORIG_HEAD", f"refs/heads/{branch}"]
    return _held_git_lock(worktree_path, names)


def _attached_branch(worktree_path: Path) -> str | None:
    returncode, branch = _git_output(worktree_path, "symbolic-ref", "--quiet", "--short", "HEAD")
    return branch if returncode == 0 else None


def _lease_base_relation(git_dir: Path, head: str, base_sha: str) -> tuple[str | None, str | None, int]:
    """``(refusal, base commit, rc)``; rc 0 means ``head`` fast-forwards to the base.

    A head already at the base has nothing to fast-forward: no merge runs, so
    neither the refresh nor the question about it needs the branch's lock.
    """
    base_head = _git_commit_oid(git_dir, base_sha)
    if not base_head:
        return "unverifiable_refs: missing local HEAD or immutable base", None, 1
    if head == base_head:
        return None, base_head, 1
    returncode, _ = _git_output(git_dir, "merge-base", "--is-ancestor", head, base_head)
    if returncode not in {0, 1}:
        return "unverifiable_refs: cannot compare local HEAD with immutable base", base_head, returncode
    return None, base_head, returncode


@_entrypoint
def _refresh_reused_worker_worktree(
    repo_root: Path,
    worktree_path: Path,
    base_sha: str,
    expected_branch: str,
    *,
    network_timeout_seconds: float | None = None,
    materialized_paths=None,
    required_head: str | None = None,
    protected_paths: Iterable[str] = (),
    frozen_base: str | None = None,
) -> tuple[bool, str]:
    """Lease a clean reused worktree against one immutable cycle base.

    This is intentionally local after ``resolve_worker_base`` fetched the
    registry's default branch.  Fetching or fast-forwarding a task branch here
    would create a second source authority and make one cycle observe several
    moving branch heads.  A clean branch behind the base is fast-forwarded only
    to the supplied SHA; a branch containing or diverging from that base stays
    untouched and the relation is returned for the worker/review workflow.

    Every refusal that can be known before Git writes comes from the same
    read-only steps ``worker_workspace_lease_refusal`` asks.
    """
    try:
        worktree_path = worktree_path.resolve()
        repo_root = repo_root.resolve()
    except (OSError, RuntimeError, ValueError):
        return False, "wrong_worktree: unable to resolve repository identity"
    try:
        protected = normalize_protected_paths(list(protected_paths or ()))
    except ProtectedPathPolicyError as error:
        return False, f"protected_metadata_refused: {error}"

    refusal, local_head = _inspect_reused_checkout(
        repo_root, worktree_path, protected, materialized_paths, frozen_base
    )
    if refusal or not local_head:
        return False, refusal or "unverifiable_refs: missing local HEAD"
    precheck_ref = _git_output(worktree_path, "symbolic-ref", "--quiet", "HEAD")

    def _drift_or_refusal(target: str, action: str) -> str | None:
        """Re-prove HEAD and the target immediately before Git mutates files."""
        if (
            _git_output(worktree_path, "symbolic-ref", "--quiet", "HEAD") != precheck_ref
            or _git_commit_oid(worktree_path, "HEAD") != local_head
        ):
            return "head_drift_after_precheck"
        return _checkout_metadata_refusal(
            worktree_path, target, protected, frozen_base
        ) or _lease_move_lock_refusal(worktree_path, action, expected_branch)

    plan = _plan_lease_head(
        repo_root, worktree_path, local_head, _attached_branch(worktree_path), expected_branch, required_head
    )
    if plan.refusal or not plan.target:
        return False, plan.refusal or "unverifiable_refs: missing lease target"
    expected_head = plan.target
    if plan.action != "keep":
        refusal = _drift_or_refusal(expected_head, plan.action)
        if refusal:
            return False, refusal

    if required_head:
        if plan.action != "keep":
            move_proc = subprocess.run(
                ["git", "merge", "--ff-only", expected_head]
                if plan.action == "merge"
                else ["git", "checkout", expected_head],
                cwd=worktree_path,
                capture_output=True,
                text=True,
                check=False,
            )
            if move_proc.returncode != 0:
                details = (move_proc.stderr or move_proc.stdout or "").strip().splitlines()
                return False, f"review_head_checkout_failed: {details[0] if details else 'unknown'}"
            if _git_commit_oid(worktree_path, "HEAD") != expected_head:
                return False, "review_head_fast_forward_incomplete"
        # A reviewer must see the exact submitted commit. Once that commit has
        # been established, the ordinary base refresh below must not advance
        # this checkout when dev already contains it.
        return True, f"review_head_pinned_at_{expected_head[:12]}"

    if plan.action == "attach":
        # Materialize the exact validated commit, never whatever the branch
        # name resolves to a moment later, then attach only if the branch
        # still names that same commit.
        local_ref = f"refs/heads/{expected_branch}"
        if not _git_commit_oid(worktree_path, local_ref):
            create_proc = subprocess.run(
                ["git", "branch", expected_branch, expected_head],
                cwd=worktree_path,
                capture_output=True,
                text=True,
                check=False,
            )
            if create_proc.returncode != 0:
                details = (create_proc.stderr or create_proc.stdout or "").strip().splitlines()
                return False, f"wrong_branch: unable to create {expected_branch}: {details[0] if details else 'unknown'}"
        checkout_proc = subprocess.run(
            ["git", "checkout", "--detach", expected_head],
            cwd=worktree_path,
            capture_output=True,
            text=True,
            check=False,
        )
        if checkout_proc.returncode != 0:
            details = (checkout_proc.stderr or checkout_proc.stdout or "").strip().splitlines()
            return False, f"wrong_branch: unable to checkout {expected_branch}: {details[0] if details else 'unknown'}"
        if _git_commit_oid(worktree_path, local_ref) != expected_head:
            return False, f"wrong_branch: {expected_branch} moved from validated {expected_head} during reattach"
        attach_proc = subprocess.run(
            ["git", "symbolic-ref", "HEAD", local_ref],
            cwd=worktree_path,
            capture_output=True,
            text=True,
            check=False,
        )
        if attach_proc.returncode != 0:
            return False, f"wrong_branch: unable to attach {expected_branch}"
        branch_rc, current_branch = _git_output(worktree_path, "symbolic-ref", "--quiet", "--short", "HEAD")
        if branch_rc != 0 or current_branch != expected_branch:
            return False, f"wrong_branch: expected {expected_branch}, found {current_branch or 'detached HEAD'}"
        local_head = _git_commit_oid(worktree_path, "HEAD")
        if local_head != expected_head:
            return False, f"wrong_branch: {expected_branch} is not at validated {expected_head}"
        precheck_ref = _git_output(worktree_path, "symbolic-ref", "--quiet", "HEAD")

    # Production passes the SHA resolved once at the beginning of this cycle.
    # Symbolic refs remain accepted only for direct diagnostic/test callers.
    refusal, base_head, base_contains_rc = _lease_base_relation(worktree_path, local_head, base_sha)
    if refusal or not base_head:
        return False, refusal or "unverifiable_refs: missing local HEAD or immutable base"
    if base_contains_rc == 0:
        refusal = _drift_or_refusal(base_head, "merge")
        if refusal:
            return False, refusal
        merge_proc = subprocess.run(
            ["git", "merge", "--ff-only", base_head],
            cwd=worktree_path,
            capture_output=True,
            text=True,
            check=False,
        )
        if merge_proc.returncode != 0:
            details = (merge_proc.stderr or merge_proc.stdout or "").strip().splitlines()
            return False, f"fast_forward_failed: {details[0] if details else 'unknown'}"
        if _git_commit_oid(worktree_path, "HEAD") != base_head:
            return False, "fast_forward_incomplete"
        return True, f"ff_to_{base_head[:12]}"

    task_contains_rc, _ = _git_output(
        worktree_path, "merge-base", "--is-ancestor", base_head, local_head
    )
    if task_contains_rc not in {0, 1}:
        return False, "unverifiable_refs: cannot compare immutable base with local HEAD"
    if task_contains_rc == 0:
        return True, f"base_present_at_{local_head[:12]}"
    return True, f"base_advance_rebase_required:local={local_head},base={base_head}"


class WorkerHandoffSeal(NamedTuple):
    """Result of the one closeout gate between an owner and a reviewer."""

    accepted: bool
    reason: str
    detail: str
    head_sha: str | None
    dirt_fingerprint: str | None


@_entrypoint
def _worker_materialized_context_paths(state: dict[str, Any], worker: dict[str, Any]) -> list[str]:
    """Recover the Supervisor-owned context allowlist for a settled worker."""
    paths: list[str] = []
    request = worker.get("request_snapshot")
    metadata = request.get("metadata") if isinstance(request, dict) else None
    if isinstance(metadata, dict):
        for raw in metadata.get("materialized_context_files", []) or []:
            paths.append(str(raw))
        workspace_task_id = str(metadata.get("workspace_task_id") or worker.get("task_id") or "")
    else:
        workspace_task_id = str(worker.get("task_id") or "")
    lease = ((state.get("worker_worktrees") or {}).get("leases") or {}).get(workspace_task_id)
    if isinstance(lease, dict):
        for raw in lease.get("materialized_context_files", []) or []:
            paths.append(str(raw))
    return paths

@_entrypoint
def _dead_owner_continuation_eligible(
    config: dict[str, Any],
    worker: dict[str, Any],
    task: dict[str, Any] | None,
) -> bool:
    """Allow recovery only for the dead task owner's execution worker."""
    request = worker.get("request_snapshot")
    raw_reason = (
        request.get("reason")
        if isinstance(request, dict)
        else worker.get("reason")
    )
    if str(raw_reason or "").strip() not in {
        REASON_OWNED_READY,
        REASON_OWNED_IN_PROGRESS,
    }:
        return False
    if not isinstance(task, dict):
        return False
    schema = config.get("schema") if isinstance(config.get("schema"), dict) else {}
    owner = str(task.get(schema.get("assignee_field", "owner")) or "")
    worker_agent = worker_logical_dispatch_agent_id(config, worker)
    return bool(
        owner
        and worker_agent
        and normalize_agent_id(owner) == normalize_agent_id(worker_agent)
    )

@_entrypoint
def seal_worker_handoff(
    config: dict[str, Any],
    state: dict[str, Any],
    worker: dict[str, Any],
    task: dict[str, Any] | None,
) -> WorkerHandoffSeal:
    """Verify that an owner can safely release its workspace to another role.

    A review status is not enough: task_finalize can submit it while the owner
    CLI is still flushing output.  This gate runs only after that process exits,
    so no reviewer or helper inherits a path that the owner changed afterwards.
    """
    if str(worker.get("workspace_mode") or "") != "isolated_worktree":
        # Legacy/manual workers have no Supervisor-owned task checkout to seal.
        return WorkerHandoffSeal(True, "not_isolated_worktree", "no isolated worker worktree", None, None)
    raw_path = str(worker.get("workspace_path") or "").strip()
    if not raw_path:
        return WorkerHandoffSeal(False, "workspace_missing", "isolated worker has no workspace path", None, None)
    try:
        workspace_path = Path(raw_path).resolve()
    except (OSError, RuntimeError, ValueError):
        return WorkerHandoffSeal(False, "workspace_unreadable", raw_path, None, None)

    expected_branch = str(worker.get("workspace_branch") or "").strip()
    if not expected_branch and isinstance(task, dict):
        expected_branch = worker_task_branch(config, str(worker.get("task_id") or ""), task)
    branch_rc, current_branch = _git_output(workspace_path, "symbolic-ref", "--quiet", "--short", "HEAD")
    if branch_rc != 0 or not current_branch or (expected_branch and current_branch != expected_branch):
        return WorkerHandoffSeal(
            False,
            "branch_mismatch",
            f"expected {expected_branch or 'a task branch'}, found {current_branch or 'detached HEAD'}",
            None,
            None,
        )
    if _git_operation_in_progress(workspace_path):
        return WorkerHandoffSeal(False, "git_operation_in_progress", "Git operation remains in progress", None, None)

    try:
        protected_paths = _worker_recorded_protected_paths(worker, task)
        frozen_base = frozen_task_base(task)
    except ProtectedPathPolicyError as error:
        return WorkerHandoffSeal(False, "protected_policy_invalid", str(error), None, None)
    refusal = _protected_commit_refusal(
        workspace_path, "HEAD", protected_paths, worktree_path=workspace_path, check_index=True, frozen_base=frozen_base
    )
    if refusal:
        return WorkerHandoffSeal(False, "protected_metadata_refused", refusal, _git_commit_oid(workspace_path, "HEAD"), None)
    with _without_optional_git_locks():
        inspection: WorktreeInspection = inspect_worktree(
            workspace_path,
            materialized_paths=_worker_materialized_context_paths(state, worker),
            protected_paths=protected_paths,
            frozen_base=frozen_base,
        )
    if not inspection.handoff_clean:
        return WorkerHandoffSeal(
            False,
            inspection.kind,
            inspection.detail,
            _git_commit_oid(workspace_path, "HEAD"),
            inspection.fingerprint or None,
        )

    head_sha = _git_commit_oid(workspace_path, "HEAD")
    if not head_sha:
        return WorkerHandoffSeal(False, "head_unreadable", "cannot resolve workspace HEAD", None, inspection.fingerprint)
    submission = task.get("review_submission") if isinstance(task, dict) else None
    expected_head = str(submission.get("remote_sha") or "") if isinstance(submission, dict) else ""
    if str((task or {}).get("status") or "").lower() == "review" and expected_head and head_sha != expected_head:
        # R1: For merged review submissions, the owner workspace was fast-forwarded
        # to dev/merge SHA. The submitted source is immutable and already landed.
        # Accept if the submitted source is an ancestor of the workspace HEAD.
        is_merged_submission = (
            isinstance(submission, dict)
            and (submission.get("merged_at") or submission.get("merge_commit"))
        )
        if is_merged_submission:
            ancestor_rc, _ = _git_output(
                workspace_path, "merge-base", "--is-ancestor", expected_head, head_sha
            )
            if ancestor_rc == 0:
                return WorkerHandoffSeal(True, inspection.kind, inspection.detail, head_sha, inspection.fingerprint)
        return WorkerHandoffSeal(
            False,
            "review_head_mismatch",
            f"workspace HEAD {head_sha[:12]} differs from submitted review head {expected_head[:12]}",
            head_sha,
            inspection.fingerprint,
        )
    return WorkerHandoffSeal(True, inspection.kind, inspection.detail, head_sha, inspection.fingerprint)


WORKSPACE_LAUNCH_HEAD_FIELD = "workspace_launch_head"


@_entrypoint
def record_workspace_launch_head(state: dict[str, Any], request: DeliveryRequest) -> None:
    """Record the exact checkout HEAD this run starts from, on its request and lease.

    A reused branch can hold it ahead of both base and origin, and a retry child
    starts on whatever its parent committed.  Absent means unproven: never "assume
    base", and never the head a parent's snapshot names.
    """
    workspace = str(request.metadata.get("workspace_path") or "")
    launch_head = _git_commit_oid(Path(workspace), "HEAD") if workspace else None
    leases = (state.get("worker_worktrees") or {}).get("leases") or {}
    for record in (request.metadata, leases.get(worker_workspace_task_id(request))):
        if not isinstance(record, dict):
            continue
        if launch_head:
            record[WORKSPACE_LAUNCH_HEAD_FIELD] = launch_head
        else:
            record.pop(WORKSPACE_LAUNCH_HEAD_FIELD, None)


class TerminalLocalHandoff(NamedTuple):
    """Whether a finished owner left new, sealed, unpublished work on its branch.

    Custody and progress evidence only.  Review, freeze, approve and restore
    keep reading origin through ``resolve_task_sha``; this never authorizes
    publication and never changes the canonical record.
    """

    verified: bool
    reason: str
    head_sha: str | None = None


# Parked approval, retry and handed-off records keep their original owners.
_LOCAL_HANDOFF_WORKER_STATUSES = frozenset({"running", "stalled"})


def _local_handoff_identity_refusal(
    config: dict[str, Any],
    worker: dict[str, Any],
    task: dict[str, Any],
    observed_task: dict[str, Any] | None,
    state: dict[str, Any],
) -> str | None:
    """Refuse unless this run is still the canonical owner's dispatched execution."""
    if not _dead_owner_continuation_eligible(config, worker, task):
        return "not_owner_execution"
    if worker_slot_left_logical_pool(config, worker):
        return "physical_slot_mismatch"
    schema = config.get("schema") if isinstance(config.get("schema"), dict) else {}
    owner_field = schema.get("assignee_field", "owner")
    reviewer_field = schema.get("reviewer_field", "reviewer")
    dispatched = worker_dispatch_task_snapshot(worker)
    if str(dispatched.get(schema.get("task_id_field", "id")) or dispatched.get("id") or "") != str(worker.get("task_id") or ""):
        return "dispatch_snapshot_mismatch"
    for field in (owner_field, reviewer_field):
        current = normalize_agent_id(str(task.get(field) or ""))
        if normalize_agent_id(str(dispatched.get(field) or "")) != current:
            return f"{field}_moved_since_dispatch"
        if isinstance(observed_task, dict) and normalize_agent_id(str(observed_task.get(field) or "")) != current:
            return f"{field}_moved_since_poll_snapshot"
    if task.get("helper_execution_lease"):
        return "helper_claim_present"
    if task_review_source_identity(config, task).error:
        return "unresolved_source_identity"
    # process_queue binds a launched event to its run, and a retry child inherits
    # that binding.  Custody says whose it is; an unbound or unstarted record is
    # not moved, but neither does it prove a launch.
    record = worker_queue_record(state, worker)
    if (
        not isinstance(record, dict)
        or str(record.get("status") or "").lower() != "started"
        or not worker.get("run_id")
        or not record.get("run_id")
        or not record.get("lease_owner")
        or queue_event_moved_from_worker(state, worker)
    ):
        return "queue_event_not_bound_to_run"
    return None


@_entrypoint
def terminal_local_handoff(
    config: dict[str, Any],
    state: dict[str, Any],
    worker: dict[str, Any],
    observed_task: dict[str, Any] | None,
    *,
    has_pending_approval: bool = False,
) -> TerminalLocalHandoff:
    """The one proof every poll settlement branch shares for a local handoff.

    A blocked owner is correctly ineligible to keep running, but that is not
    proof its responsibility moved.  Everything is re-derived after the writers
    are gone, from the live canonical record and the real checkout: a structured
    zero exit, the same logical owner, a verified checkout observation and an
    accepted original seal at one exact head, and that head being real new work
    against the exact checkout HEAD recorded when this run was prepared.
    """

    def refuse(reason: str, head: str | None = None) -> TerminalLocalHandoff:
        return TerminalLocalHandoff(False, reason, head)

    if str(worker.get("status") or "").lower() not in _LOCAL_HANDOFF_WORKER_STATUSES:
        return refuse("worker_status_not_eligible")
    if has_pending_approval:
        return refuse("pending_approval")
    if isinstance(worker.get("pending_fence"), dict):
        return refuse("pending_fence")
    if str(worker.get("workspace_mode") or "") != "isolated_worktree":
        return refuse("not_isolated_worktree")
    if not is_structured_successful_worker(worker):
        return refuse("runner_not_successful")
    if worker_writers_are_alive(worker):
        return refuse("writer_alive")
    task_id = str(worker.get("task_id") or "")
    for run_id, other in (state.get("workers") or {}).items():
        if (
            run_id != worker.get("run_id")
            and isinstance(other, dict)
            and str(other.get("task_id") or "") == task_id
            and worker_writers_are_alive(other)
        ):
            return refuse("another_writer_alive")
    task = canonical_task_record(config, task_id)
    if not isinstance(task, dict):
        return refuse("canonical_task_unreadable")
    settings = ready_dispatch_settings(config)
    open_statuses = {str(value).lower() for value in settings.get("owned_statuses", ["in_progress", "todo"])} | {"blocked"}
    if str(task.get("status") or "").lower() not in open_statuses:
        return refuse("task_status_not_eligible")
    if task_claims_ready_without_handoff(task):
        return refuse("ready_without_submission")
    identity_refusal = _local_handoff_identity_refusal(config, worker, task, observed_task, state)
    if identity_refusal:
        return refuse(identity_refusal)

    metadata = (worker.get("request_snapshot") or {}).get("metadata")
    baseline = str(metadata.get(WORKSPACE_LAUNCH_HEAD_FIELD) or "") if isinstance(metadata, dict) else ""
    if not baseline:
        # Older runs never recorded it; current, base and origin cannot stand in.
        return refuse("launch_head_unproven")
    try:
        prepared_protection = normalize_protected_paths(metadata.get("protected_paths"))
        if prepared_protection != task_protected_paths(task):
            return refuse("protected_policy_drift")
    except ProtectedPathPolicyError:
        return refuse("protected_policy_invalid")

    observe_worker_worktree_activity(config, state, worker, task)
    activity = worker.get("worktree_activity")
    if not isinstance(activity, dict) or activity.get("status") != "verified":
        return refuse("checkout_unverified")
    seal = seal_worker_handoff(config, state, worker, task)
    if not seal.accepted or not seal.head_sha:
        return refuse(f"seal_rejected:{seal.reason}", seal.head_sha)
    head = seal.head_sha
    if activity.get("head_sha") != head:
        return refuse("observed_head_differs_from_seal", head)
    workspace = Path(str(worker.get("workspace_path")))
    if _git_commit_oid(workspace, baseline) != baseline:
        return refuse("launch_head_unresolvable", head)
    # The launch head itself, or a rewind behind it, is no new work. A rebase or
    # base-advance continuation is not its ancestor and stays eligible.
    rewound_rc, _ = _git_output(workspace, "merge-base", "--is-ancestor", head, baseline)
    if rewound_rc != 1:
        return refuse("no_new_commit", head)
    head_tree_rc, head_tree = _git_output(workspace, "rev-parse", f"{head}^{{tree}}")
    base_tree_rc, base_tree = _git_output(workspace, "rev-parse", f"{baseline}^{{tree}}")
    if head_tree_rc != 0 or base_tree_rc != 0 or head_tree == base_tree:
        return refuse("no_tree_change", head)
    return TerminalLocalHandoff(True, "verified", head)


@_entrypoint
def record_unsealed_worker_handoff(
    config: dict[str, Any],
    state: dict[str, Any],
    worker: dict[str, Any],
    task: dict[str, Any] | None,
    seal: WorkerHandoffSeal,
) -> None:
    """Record immutable enough provenance for a same-owner cleanup continuation."""
    task_id = str(worker.get("task_id") or "")
    if not task_id or seal.accepted:
        return
    schema = config.get("schema") if isinstance(config.get("schema"), dict) else {}
    owner = str((task or {}).get(schema.get("assignee_field", "owner")) or "")
    bucket = state.setdefault("worker_worktrees", {}).setdefault("handoff_blocks", {})
    existing = bucket.get(task_id)
    rejection_count = 1
    if (
        isinstance(existing, dict)
        and existing.get("head_sha") == seal.head_sha
        and existing.get("dirt_fingerprint") == seal.dirt_fingerprint
        and existing.get("reason") == seal.reason
    ):
        rejection_count = int(existing.get("rejection_count", 1)) + 1
    bucket[task_id] = {
        "task_id": task_id,
        "owner": owner,
        "workspace_path": str(worker.get("workspace_path") or ""),
        "workspace_branch": str(worker.get("workspace_branch") or ""),
        "head_sha": seal.head_sha,
        "dirt_fingerprint": seal.dirt_fingerprint,
        "reason": seal.reason,
        "detail": seal.detail,
        "source_run_id": worker.get("run_id"),
        "sealed_at": utc_now(),
        "rejection_count": rejection_count,
    }


@_entrypoint
def clear_unsealed_worker_handoff(state: dict[str, Any], task_id: str | None) -> None:
    bucket = (state.get("worker_worktrees") or {}).get("handoff_blocks")
    if isinstance(bucket, dict):
        bucket.pop(str(task_id or ""), None)


@_entrypoint
def sealed_owner_continuation_allowed(
    config: dict[str, Any],
    state: dict[str, Any],
    request: DeliveryRequest,
    task: dict[str, Any] | None,
    *,
    target_agent: str | None,
    worktree_path: Path,
    branch: str,
    materialized_paths=None,
) -> tuple[bool, str]:
    """Permit only the owner to finish an exactly sealed dirty workspace.

    This is not the retired fresh-worktree recovery path.  It resumes the same
    task, branch and checkout only after the prior owner exited and the exact
    dirt fingerprint was recorded.  Reviewers and helper claims always remain
    fail-closed.
    """
    if str(request.reason or "") not in {
        REASON_OWNED_READY,
        REASON_OWNED_IN_PROGRESS,
    }:
        return False, "not_owner_execution"
    task_id = str(request.task_id or "")
    record = ((state.get("worker_worktrees") or {}).get("handoff_blocks") or {}).get(task_id)
    if not isinstance(record, dict):
        return False, "no_handoff_block"
    schema = config.get("schema") if isinstance(config.get("schema"), dict) else {}
    owner = str((task or {}).get(schema.get("assignee_field", "owner")) or "")
    if not owner or normalize_agent_id(owner) != normalize_agent_id(str(target_agent or "")):
        return False, "not_same_owner"
    if str(record.get("owner") or "") != owner:
        return False, "owner_changed"
    try:
        recorded_path = Path(str(record.get("workspace_path") or "")).resolve()
    except (OSError, RuntimeError, ValueError):
        return False, "recorded_path_invalid"
    if recorded_path != worktree_path.resolve() or str(record.get("workspace_branch") or "") != branch:
        return False, "workspace_changed"
    try:
        protected_paths = _recorded_protected_paths(task, request.metadata)
        frozen_base = frozen_task_base(task)
    except ProtectedPathPolicyError:
        return False, "protected_policy_invalid"
    if _protected_commit_refusal(
        worktree_path, "HEAD", protected_paths, worktree_path=worktree_path, check_index=True, frozen_base=frozen_base
    ):
        return False, "protected_metadata_refused"
    with _without_optional_git_locks():
        inspection = inspect_worktree(
            worktree_path, materialized_paths=materialized_paths, protected_paths=protected_paths, frozen_base=frozen_base
        )
    if record.get("reason") == "interrupted_merge":
        if protected_paths:
            return False, "protected_merge_continuation_unsupported"
        if inspection.kind == "status_failed":
            return False, "merge_state_changed"
        snapshot = _interrupted_merge_snapshot(worktree_path)
        if snapshot is None:
            return False, "merge_state_changed"
        merge_fingerprint = _interrupted_merge_fingerprint(snapshot, worktree_path, inspection)
        if merge_fingerprint is None or merge_fingerprint != record.get("dirt_fingerprint"):
            return False, "merge_state_changed"
    else:
        # An ordinary dirty seal binds porcelain status and dirty file bytes
        # only.  A cherry-pick, revert or rebase started after the seal can
        # leave HEAD, the index and every dirty byte untouched (an empty
        # cherry-pick does exactly that), so the fingerprint cannot see it.
        # Only a seal that captured the merge itself may resume one.
        if _git_operation_in_progress(worktree_path):
            return False, "git_operation_in_progress"
        if inspection.kind != "owner_dirty" or inspection.fingerprint != record.get("dirt_fingerprint"):
            return False, "dirt_changed"
    head_sha = _git_commit_oid(worktree_path, "HEAD")
    if not head_sha or head_sha != record.get("head_sha"):
        return False, "head_changed"
    return True, str(record.get("detail") or "owner worktree requires closeout")

@_entrypoint
def _task_brief_context_candidates(task_id: str | None, rel_context_path: str) -> list[str]:
    normalized = rel_context_path.replace("\\", "/").strip()
    candidates = [normalized]
    if ".orchestrator/task-briefs/" in normalized and task_id:
        hyphen_slug = _task_id_slug(task_id)
        underscore_slug = hyphen_slug.replace("-", "_")
        for slug in (underscore_slug, hyphen_slug, normalize_agent_id(task_id)):
            if slug:
                candidates.append(f".orchestrator/task-briefs/{slug}.md")
    ordered: list[str] = []
    seen: set[str] = set()
    for candidate in candidates:
        if candidate and candidate not in seen:
            seen.add(candidate)
            ordered.append(candidate)
    return ordered

@_entrypoint
def _atomic_replace_context_bytes(
    destination: Path,
    payload: bytes,
    *,
    source_stat: os.stat_result | None = None,
) -> None:
    """Write context bytes without following an existing destination inode.

    In particular, replacing the directory entry prevents an untracked hard link
    at the destination from mutating a tracked file that shares the same inode.
    """
    destination.parent.mkdir(parents=True, exist_ok=True)
    descriptor, temp_name = tempfile.mkstemp(
        prefix=f".{destination.name}.context-",
        dir=str(destination.parent),
    )
    temp_path = Path(temp_name)
    try:
        with os.fdopen(descriptor, "wb") as temp_file:
            temp_file.write(payload)
            temp_file.flush()
            os.fsync(temp_file.fileno())
        if source_stat is not None:
            os.chmod(temp_path, source_stat.st_mode & 0o777)
        os.replace(temp_path, destination)
    finally:
        try:
            temp_path.unlink()
        except FileNotFoundError:
            pass

@_entrypoint
def _atomic_copy_context_file(source: Path, destination: Path) -> None:
    _atomic_replace_context_bytes(
        destination,
        source.read_bytes(),
        source_stat=source.stat(follow_symlinks=False),
    )

@_entrypoint
def _atomic_write_context_text(destination: Path, text: str) -> None:
    _atomic_replace_context_bytes(destination, text.encode("utf-8"))

@_entrypoint
def _is_tracked_in_worktree(worktree_path: Path, rel_path: str) -> bool:
    try:
        res = subprocess.run(
            ["git", "ls-files", "--error-unmatch", "--", rel_path],
            cwd=str(worktree_path),
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            check=False,
        )
        return res.returncode == 0
    except Exception:
        return False

@_entrypoint
def _file_or_dir_hash(path: Path) -> str | None:
    try:
        if not path.exists():
            return None
        if path.is_file():
            return hashlib.sha256(path.read_bytes()).hexdigest()
        if path.is_dir():
            hasher = hashlib.sha256()
            for subfile in sorted(path.rglob("*")):
                if subfile.is_file():
                    rel = str(subfile.relative_to(path))
                    hasher.update(rel.encode("utf-8"))
                    hasher.update(subfile.read_bytes())
            return hasher.hexdigest()
    except Exception:
        return None
    return None

@_entrypoint
def _is_valid_sha256(h: str | None) -> bool:
    return bool(h and isinstance(h, str) and len(h) == 64 and all(c in "0123456789abcdefABCDEF" for c in h))

@_entrypoint
def _generated_worker_task_brief(config: dict[str, Any], task_id: str | None) -> str:
    try:
        text, _, _ = generate_task_brief_content(config, str(task_id or ""))
        return text
    except ValueError as err:
        if "Archived-task ambiguity" in str(err):
            raise
        task = task_index_from_status(config, load_status(config)).get(str(task_id or ""))
        if not task:
            return "\n".join(
                [
                    f"# Task Brief: {task_id or 'unknown-task'}",
                    "",
                    "Generated in the worker workspace because the supervisor root did not have a task brief file.",
                    "",
                ]
            )
        source_docs = [str(item).strip() for item in (task.get("source_docs") or []) if str(item).strip()]
        acceptance = [str(item).strip() for item in (task.get("acceptance") or []) if str(item).strip()]
        verification = [str(item).strip() for item in (task.get("verification") or []) if str(item).strip()]
        body = [
            f"# Task Brief: {task.get('id') or task_id}",
            "",
            "Generated in the worker workspace because the supervisor root did not have a task brief file.",
            "",
            "## Task",
            f"- Title: {task.get('title') or '-'}",
            f"- Status: {task.get('status') or '-'}",
            f"- Owner: {task.get('owner') or '-'}",
            f"- Reviewer: {task.get('reviewer') or '-'}",
            f"- Next: {task.get('next') or '-'}",
            "",
            "## Summary",
            str(task.get("summary_zh") or "-"),
            "",
            "## Source Documents",
        ]
        body.extend([f"- {item}" for item in source_docs] or ["- none"])
        body.extend(["", "## Acceptance"])
        body.extend([f"- {item}" for item in acceptance] or ["- none"])
        body.extend(["", "## Verification"])
        if verification:
            audits = verification_evidence.audit_commands(verification)
            for audit in audits:
                if audit.ok:
                    body.append(f"- `{audit.command}`")
                else:
                    body.append(
                        f"- `{audit.command}` — REJECTED ({', '.join(audit.violations)}): "
                        + "; ".join(audit.details)
                    )
            body.extend(
                [
                    "",
                    "### Verification Evidence Policy",
                    "- Run each command so its own exit code survives: no pipe without `set -o pipefail`,",
                    "  no `|| true`, no `; echo ...` tail, no `set +e`, no backgrounding.",
                    "- Record a receipt binding head SHA, exact command, real exit code, duration, and test selection.",
                    "- A run killed by a signal or timeout is `interrupted`, never a pass, and is repeated with the",
                    "  same selection rather than escalated to a wider suite.",
                    "- Re-running an already-measured head SHA and selection needs an explicit retry reason.",
                ]
            )
            rejected = [audit for audit in audits if not audit.ok]
            if rejected:
                body.append(
                    f"- {len(rejected)} declared command(s) above are rejected by the policy and must be fixed before use."
                )
        else:
            body.append("- none")
        body.append("")
        return "\n".join(body)

@_entrypoint
def _generated_collaboration_guide(config: dict[str, Any]) -> str:
    """Materialize AI_COLLABORATION_GUIDE.md into a worktree when the repo has none.

    The wakeup prompt tells every worker to read AI_COLLABORATION_GUIDE.md first, but
    the file is not tracked anywhere in the repo, so a worker (notably the
    Antigravity/`agy` CLI) burns its whole session hunting for it and never reaches
    the commit/closeout step. Seeding a concise, accurate guide stops the hunt.
    """
    return "\n".join(
        [
            "# AI Collaboration Guide (worker-seeded)",
            "",
            "Generated into this worktree because the supervisor root has no tracked",
            "AI_COLLABORATION_GUIDE.md. It restates the rules already in your wakeup prompt.",
            "",
            "## Workspace",
            "- You run inside an isolated per-task git worktree. It is NOT a staging area.",
            "- Confirm you are on the expected `task/<TASK-ID>` branch (or verified immutable review checkout); use",
            "  `./delivery_toolchain/git/task_start.sh \"<TASK-ID>\"` if not.",
            "- ai-status.json / current-work.md / ai-activity-log.jsonl are seeded here",
            "  (gitignored); do not edit them by hand — use the status commands.",
            "- Do not rely on local worktree files alone to judge repository truth or configuration; verify",
            "  against `origin/dev` (e.g. `git show origin/dev:<path>`) to avoid acting on stale files.",
            "",
            "## Commit discipline (critical — uncommitted work jams the fleet)",
            "- Commit AND push your work before you finish. A worktree left dirty blocks",
            "  the next dispatch and can deadlock the whole fleet.",
            "- Put one-shot patchers, probes and temporary test scripts in $ORCH_SCRATCH_DIR,",
            "  never at the repository root. The handoff gate rejects unknown untracked files.",
            "- Anchor-commit intermediate states per .orchestrator/skills/worker-anchor-commit.md.",
            "- Commit subject must include the Task ID; body needs LLM-Agent / Task-ID / Reviewer.",
            "- No interactive git (`git add -p/-i`, `git commit --interactive`, `git rebase -i`).",
            "",
            "## Status & closeout",
            "- Update status only via `AI_NAME=<Name> \"$PANTHEON_STATUS_ROOT/scripts/ai-status.sh\" ...`",
            "  (never run status scripts from isolated worktrees without $PANTHEON_STATUS_ROOT).",
            "- For `owned_finalize_dispatch` / `review_approved`, follow",
            "  .orchestrator/skills/task-closeout-finalization.md before `... done`.",
            "",
            "## Reopening a task (`reopen`)",
            "- `scripts/ai-status.sh reopen <task-id> \"<message>\" [--reason=<reason>]`",
            "- `--reason` decides whether the reopen counts as **review churn**, which past",
            "  the threshold rotates ownership away from the current owner. The message text",
            "  is never parsed to infer this — only `--reason` is trusted.",
            "- Counts as churn (a real defect the owner must fix):",
            "  - `review_finding` — reviewer found a genuine implementation defect.",
            "- Does NOT count as churn (control-plane recovery, nobody's fault):",
            "  - `stale_review_sha` — review pinned to a head that has been superseded.",
            "  - `worktree_lease_mismatch` — worktree/lease conflict blocked the reviewer.",
            "  - `control_plane_recovery` — any other orchestrator-side repair or requeue.",
            "- Omitting `--reason` falls back to the actor's role and fails safe: a reviewer",
            "  reopen counts as churn. Always pass `--reason` when reopening for recovery,",
            "  or the recovery is charged to the owner as if it were a review rejection.",
            "",
            "## Cross-project hosts (`ssh`)",
            "- Before using `ssh` to access another project host, read `AGENTS.md` (「其他專案的主機」).",
            "- Other project hosts are read-only (只能讀取); if another project needs a change,",
            "  check its board first and open a card on its board instead of modifying anything directly.",
            "",
        ]
    )

_GITIGNORE_MAGIC = re.compile(r"([\[\]*?])")


def _local_exclude_pattern(rel_path: str) -> str:
    """Render one materialized path as a literal, root-anchored exclude line.

    The leading ``/`` pins the pattern to the repository root and the escapes
    keep glob metacharacters in a filename from widening it, so the entry can
    only ever hide the exact file the supervisor just wrote and hash-verified.
    Excluding the enclosing directory instead would also hide anything the
    worker created there, which is dirt that must still be reported.
    """
    normalized = str(rel_path or "").strip().replace("\\", "/").lstrip("/")
    if not normalized:
        return ""
    return "/" + _GITIGNORE_MAGIC.sub(r"\\\1", normalized)


def _context_path_refusal(rel_path: str, roots: tuple[Path, ...], protected_paths: tuple[str, ...]) -> str | None:
    """Context protection metadata only, shared by lease planning and seeding.

    Check aliases and directory children before any content read or copy.
    """
    for root in roots:
        error = context_path_protection_error(root, rel_path, protected_paths)
        if error:
            return error
        base = root / rel_path
        try:
            if base.is_dir():
                for child in base.rglob("*"):
                    child_rel = (Path(rel_path) / child.relative_to(base)).as_posix()
                    error = context_path_protection_error(root, child_rel, protected_paths)
                    if error:
                        return error
        except OSError:
            return f"context metadata for {rel_path!r} is unreadable"
    return None


@_entrypoint
def materialize_worker_context_files(
    config: dict[str, Any],
    request: DeliveryRequest,
    workspace_path: Path,
) -> list[str]:
    """Seed the context files a worker is told to read into its isolated worktree.

    Task briefs are copied/generated as before. The other canonical references
    (ai-status.json, current-work.md, AI_COLLABORATION_GUIDE.md, ...) live in the
    supervisor root but are gitignored or untracked, so a fresh/reused worktree does
    NOT contain them. Without them the worker — notably the Antigravity/`agy` CLI —
    burns its whole session hunting for files it was instructed to read and never
    reaches the commit/closeout step, leaving uncommitted dirt that then jams the
    reuse lease. Seeding them as untracked copies is safe because the one shared
    cleanliness policy recognizes only the Supervisor-proven seed allowlist; we
    still never overwrite a file the branch already tracks.
    """
    if not request.context_files:
        return []
    status_root = config_path(config, "status_file").parents[0].resolve()
    materialized: list[str] = []
    manifest_entries: list[dict[str, Any]] = []
    try:
        protected_paths = normalize_protected_paths(request.metadata.get("protected_paths"))
    except ProtectedPathPolicyError as error:
        raise ValueError(f"Fail-closed on workspace materialization for task {request.task_id}: {error}") from error

    def _protection_refusal(rel_path: str, roots: tuple[Path, ...] | None = None) -> None:
        """Judge source and destination metadata before any hash, listing or copy.

        The protected body domain applies to every task, so this always runs.
        ``roots`` narrows it to the side actually touched, for a path other than
        the requested one (a task-brief compatibility candidate, which is read
        from, or generated into, the status root only).
        """
        error = _context_path_refusal(rel_path, roots or (status_root, workspace_path), protected_paths)
        if error:
            raise ValueError(f"Fail-closed on workspace materialization for task {request.task_id}: {error}")

    status_data = load_status(config)
    tasks = status_data.get("tasks", []) or []
    resolver = TaskResolver(tasks)
    task = resolver.get(request.task_id)
    is_mutating_or_p0 = False
    if task:
        is_mutating_or_p0 = (
            str(task.get("priority") or "").upper() == "P0"
            or bool(task.get("mutates_canonical"))
            or str(task.get("phase") or "").strip() != "Unassigned"
        )

    for rel_context_path in request.context_files:
        rel_value = str(rel_context_path or "").strip().replace("\\", "/")
        if not rel_value or Path(rel_value).is_absolute():
            continue
        _protection_refusal(rel_value)
        valid_dest, destination, dest_err = validate_destination_context_path(rel_value, workspace_path)
        if not valid_dest:
            if is_mutating_or_p0:
                raise ValueError(
                    f"Fail-closed on workspace materialization for task {request.task_id}: {dest_err}"
                )
            continue
        is_tracked_rc, _ = _git_output(workspace_path, "ls-files", "--error-unmatch", rel_value)
        if is_tracked_rc == 0:
            # Never clobber any destination tracked by Git; doing so when live source bytes
            # differ from the tracked baseline mutates tracked content and makes the fresh worktree dirty.
            continue
        if ".orchestrator/task-briefs/" in rel_value:
            try:
                validate_task_archive_ambiguity(config, request.task_id)
            except ValueError as err:
                if is_mutating_or_p0:
                    raise ValueError(
                        f"Fail-closed on workspace materialization for task {request.task_id}: {err}"
                    ) from err
                continue

            destination.parent.mkdir(parents=True, exist_ok=True)
            copied = False
            found_src = None
            for candidate in _task_brief_context_candidates(request.task_id, rel_value):
                # The selected candidate, not only the requested path, is what
                # is read and copied: judge it before its first metadata probe.
                _protection_refusal(candidate, (status_root,))
                source = status_root / candidate
                if not source.exists() or not source.is_file():
                    continue
                existing_text = source.read_text(encoding="utf-8")
                if task and is_task_brief_stale(existing_text, task):
                    break
                _atomic_copy_context_file(source, destination)
                copied = True
                found_src = source
                break
            if not copied:
                try:
                    text = _generated_worker_task_brief(config, request.task_id)
                except ValueError as err:
                    if is_mutating_or_p0:
                        raise ValueError(
                            f"Fail-closed on workspace materialization for task {request.task_id}: {err}"
                        ) from err
                    continue
                _atomic_write_context_text(destination, text)
                for candidate in _task_brief_context_candidates(request.task_id, rel_value):
                    # Generating into the canonical brief writes there: judged
                    # again here, immediately before that write.
                    _protection_refusal(candidate, (status_root,))
                    canon_brief = status_root / candidate
                    try:
                        canon_brief.parent.mkdir(parents=True, exist_ok=True)
                        canon_brief.write_text(text, encoding="utf-8")
                        found_src = canon_brief
                    except OSError:
                        pass
                    break
            brief_hash = _file_or_dir_hash(destination)
            if is_mutating_or_p0 and not _is_valid_sha256(brief_hash):
                raise ValueError(
                    f"Fail-closed on workspace materialization for task {request.task_id}: unable to establish valid 64-hex SHA256 integrity hash for task brief '{rel_value}'"
                )
            if not _is_valid_sha256(brief_hash):
                continue
            materialized.append(rel_value)
            manifest_entries.append({
                "relative_path": rel_value,
                "canonical_source_path": str(found_src.resolve()) if found_src else str((status_root / rel_value).resolve()),
                "sha256": brief_hash,
            })
            continue

        source = status_root / rel_value
        valid, norm_path, err_reason = validate_source_doc_path(rel_value, status_root, task=task)
        if not valid and rel_value not in _SEEDABLE_UNTRACKED_CONTEXT and rel_value != "AI_COLLABORATION_GUIDE.md":
            if is_mutating_or_p0:
                raise ValueError(f"Fail-closed on workspace materialization for task {request.task_id}: {err_reason} for '{rel_value}'")
            continue

        always_refresh = rel_value in _SEEDABLE_UNTRACKED_CONTEXT
        if source.exists():
            if destination.exists() and not always_refresh:
                source_hash = _file_or_dir_hash(source)
                dest_hash = _file_or_dir_hash(destination)
                if is_mutating_or_p0:
                    if not _is_valid_sha256(source_hash) or not _is_valid_sha256(dest_hash):
                        raise ValueError(
                            f"Fail-closed on workspace materialization for task {request.task_id}: unable to establish valid 64-hex SHA256 integrity hash for '{rel_value}' (canonical sha {source_hash} vs destination sha {dest_hash})"
                        )
                if source_hash and dest_hash and source_hash == dest_hash:
                    materialized.append(rel_value)
                    manifest_entries.append({
                        "relative_path": rel_value,
                        "canonical_source_path": str(source.resolve()),
                        "sha256": source_hash,
                    })
                    continue
                if _is_tracked_in_worktree(workspace_path, rel_value):
                    if is_mutating_or_p0:
                        raise ValueError(
                            f"Fail-closed on workspace materialization for task {request.task_id}: tracked document '{rel_value}' hash mismatch between worktree and canonical source"
                        )
                    continue

            destination.parent.mkdir(parents=True, exist_ok=True)
            try:
                if source.is_dir():
                    destination.mkdir(parents=True, exist_ok=True)
                    dir_failed = False
                    resolved_status_root = status_root.resolve()
                    for src_item in source.rglob("*"):
                        try:
                            src_item.resolve().relative_to(resolved_status_root)
                        except Exception as err:
                            if is_mutating_or_p0:
                                raise ValueError(
                                    f"Fail-closed on workspace materialization for task {request.task_id}: directory child symlink '{src_item}' points outside status root"
                                ) from err
                            dir_failed = True
                            break

                        rel_child = src_item.relative_to(source)
                        child_rel_value = (Path(rel_value) / rel_child).as_posix()
                        valid_child, child_dest, child_err = validate_destination_context_path(child_rel_value, workspace_path)
                        if not valid_child:
                            if is_mutating_or_p0:
                                raise ValueError(
                                    f"Fail-closed on workspace materialization for task {request.task_id}: {child_err}"
                                )
                            dir_failed = True
                            break
                        if src_item.is_dir():
                            child_dest.mkdir(parents=True, exist_ok=True)
                        elif src_item.is_file():
                            if child_dest.exists() and not always_refresh:
                                src_h = _file_or_dir_hash(src_item)
                                dst_h = _file_or_dir_hash(child_dest)
                                if is_mutating_or_p0 and (not _is_valid_sha256(src_h) or not _is_valid_sha256(dst_h)):
                                    raise ValueError(
                                        f"Fail-closed on workspace materialization for task {request.task_id}: unable to establish valid 64-hex SHA256 integrity hash for directory item '{child_rel_value}'"
                                    )
                                if src_h and dst_h and src_h == dst_h:
                                    continue
                                if _is_tracked_in_worktree(workspace_path, child_rel_value):
                                    if is_mutating_or_p0:
                                        raise ValueError(
                                            f"Fail-closed on workspace materialization for task {request.task_id}: tracked document item '{child_rel_value}' hash mismatch between worktree and canonical source"
                                        )
                                    dir_failed = True
                                    break

                            child_dest.parent.mkdir(parents=True, exist_ok=True)
                            try:
                                _atomic_copy_context_file(src_item, child_dest)
                            except OSError as err:
                                if is_mutating_or_p0:
                                    raise ValueError(
                                        f"Fail-closed on workspace materialization for task {request.task_id}: failed to copy directory source item '{child_rel_value}': {err}"
                                    ) from err
                                dir_failed = True
                                break
                    if dir_failed:
                        continue
                else:
                    try:
                        _atomic_copy_context_file(source, destination)
                    except OSError as err:
                        if is_mutating_or_p0:
                            raise ValueError(
                                f"Fail-closed on workspace materialization for task {request.task_id}: failed to copy source document '{rel_value}': {err}"
                            ) from err
                        continue
            except OSError as err:
                if is_mutating_or_p0:
                    raise ValueError(
                        f"Fail-closed on workspace materialization for task {request.task_id}: failed to copy source document '{rel_value}': {err}"
                    ) from err
                continue

            source_hash = _file_or_dir_hash(source)
            final_dest_hash = _file_or_dir_hash(destination)
            if is_mutating_or_p0:
                if not _is_valid_sha256(source_hash) or not _is_valid_sha256(final_dest_hash):
                    raise ValueError(
                        f"Fail-closed on workspace materialization for task {request.task_id}: unable to establish valid 64-hex SHA256 integrity hash for '{rel_value}' (canonical sha {source_hash} vs destination sha {final_dest_hash})"
                    )
                if source_hash != final_dest_hash:
                    raise ValueError(
                        f"Fail-closed on workspace materialization for task {request.task_id}: final source and destination tree mismatch for '{rel_value}' (canonical sha {source_hash} vs destination sha {final_dest_hash})"
                    )
            else:
                if not _is_valid_sha256(source_hash) or not _is_valid_sha256(final_dest_hash) or source_hash != final_dest_hash:
                    continue

            materialized.append(rel_value)
            manifest_entries.append({
                "relative_path": rel_value,
                "canonical_source_path": str(source.resolve()),
                "sha256": source_hash,
            })
        elif rel_value == "AI_COLLABORATION_GUIDE.md" and not destination.exists():
            destination.parent.mkdir(parents=True, exist_ok=True)
            _atomic_write_context_text(destination, _generated_collaboration_guide(config))
            guide_hash = _file_or_dir_hash(destination)
            if is_mutating_or_p0 and not _is_valid_sha256(guide_hash):
                raise ValueError(
                    f"Fail-closed on workspace materialization for task {request.task_id}: unable to establish valid 64-hex SHA256 integrity hash for generated '{rel_value}'"
                )
            if not _is_valid_sha256(guide_hash):
                continue
            materialized.append(rel_value)
            manifest_entries.append({
                "relative_path": rel_value,
                "canonical_source_path": str((status_root / rel_value).resolve()),
                "sha256": guide_hash,
            })

    if materialized:
        request.metadata["materialized_context_files"] = materialized
        request.metadata["materialized_source_manifest"] = manifest_entries
        request.metadata["source_manifest"] = manifest_entries

    rc, out = _git_output(workspace_path, "rev-parse", "--git-path", "info/exclude")
    if rc == 0 and out.strip():
        try:
            exclude_path = Path(out.strip())
            if not exclude_path.is_absolute():
                exclude_path = (workspace_path / exclude_path).resolve()
            exclude_path.parent.mkdir(parents=True, exist_ok=True)
            existing_exclude = exclude_path.read_text(encoding="utf-8") if exclude_path.exists() else ""
            lines_to_add = [
                "AI_COLLABORATION_GUIDE.md",
                "ai-status.json",
                "current-work.md",
                "ai-activity-log.jsonl",
                ".orchestrator/task-briefs/",
                ".orchestrator/reviews/",
            ]
            # The fixed list above only covers the canonical references that
            # every worker gets. A task's own `source_docs` land wherever the
            # board points them -- ai-task-archive/tasks/<id>.json, for one --
            # and the supervisor writing them is what makes the worktree
            # untracked-dirty, so task_finalize fails closed on the
            # orchestrator's own copy and the task can never be submitted.
            # Only manifest entries whose paths are NOT already covered by
            # the fixed prefix list are added. Files under .orchestrator/
            # are covered by the existing prefixes or gitignored state and
            # must remain visible to workspace regression tests.
            _COVERED_PREFIXES = (
                "AI_COLLABORATION_GUIDE.md",
                "ai-status.json",
                "current-work.md",
                "ai-activity-log.jsonl",
                ".orchestrator/",
            )
            for entry in manifest_entries:
                rel = str(entry.get("relative_path") or "").strip().replace("\\", "/").lstrip("/")
                if not rel:
                    continue
                if any(rel == prefix.rstrip("/") or rel.startswith(prefix) for prefix in _COVERED_PREFIXES):
                    continue
                pattern = _local_exclude_pattern(rel)
                if pattern:
                    lines_to_add.append(pattern)
            new_lines = [line for line in lines_to_add if line not in existing_exclude.splitlines()]
            if new_lines:
                with open(exclude_path, "a", encoding="utf-8") as ef:
                    if existing_exclude and not existing_exclude.endswith("\n"):
                        ef.write("\n")
                    for line in new_lines:
                        ef.write(f"{line}\n")
        except OSError:
            pass
    return materialized

@_entrypoint
def _orchestrator_materialized_paths(
    state: dict[str, Any],
    request,
    workspace_task_id: str,
) -> list[str]:
    """Paths the orchestrator seeds into the worker workspace itself.

    These are the context files a worker is told to read, written by the supervisor
    rather than by the worker. A repository that version-controls them (ODay Plus's own)
    never sees them as dirt; a repository that does not (any cross-repository workspace)
    sees them as untracked, so without this allowlist the orchestrator's own writes deny
    the next lease and the task can never be dispatched into that workspace again.
    """
    paths: list[str] = []
    leases = (state.get("worker_worktrees") or {}).get("leases", {}) or {}
    lease = leases.get(workspace_task_id)
    if isinstance(lease, dict):
        previous = lease.get("materialized_context_files")
        if isinstance(previous, list):
            paths.extend(str(value) for value in previous)
    return paths


def _seed_file_records(
    worktree_path: Path,
    materialized: Iterable[object] | None,
    manifest: Iterable[object] | None,
    previous: object,
    protected_paths: Iterable[str],
) -> dict[str, dict[str, int]]:
    """The ``lstat`` of every seed file this lease wrote, as ``drifted_checkout_loss_refusal`` knows it again.

    Taken right after materialization, around a read that must still hash to
    the manifest's value, so what is recorded is the orchestrator's own bytes.
    A seed an earlier lease recorded and this one did not rewrite keeps its
    record while its ``lstat`` is unchanged.  A directory seed is not recorded
    file by file, so it stays unproven.
    """
    hashes = {
        str(entry.get("relative_path")): str(entry.get("sha256"))
        for entry in manifest or ()
        if isinstance(entry, dict) and entry.get("relative_path")
    }
    records: dict[str, dict[str, int]] = {}
    for path, recorded in (previous.items() if isinstance(previous, dict) else ()):
        try:
            if recorded == seed_file_metadata((worktree_path / str(path)).lstat()):
                records[str(path)] = recorded
        except OSError:
            continue
    for path in sorted(_normalize_materialized_paths(materialized)):
        if path not in hashes or not is_safe_context_destination(worktree_path, path, tuple(protected_paths)):
            continue
        try:
            before = (worktree_path / path).lstat()
            if not stat.S_ISREG(before.st_mode):
                continue
            digest = hashlib.sha256((worktree_path / path).read_bytes()).hexdigest()
            after = (worktree_path / path).lstat()
        except OSError:
            continue
        if digest == hashes[path] and seed_file_metadata(before) == seed_file_metadata(after):
            records[path] = seed_file_metadata(after)
    return records


def _also_protecting(task: dict[str, Any] | None, protected_paths: tuple[str, ...]) -> dict[str, Any] | None:
    """``task`` as its repository is resolved for a lease that protects ``protected_paths`` too.

    Whatever this handover already protects stays unopened, whoever's record
    names the repository.  A malformed list stays as it is, to be refused.
    """
    own = task.get("protected_paths") if isinstance(task, dict) else None
    if not isinstance(task, dict) or not isinstance(own, (list, tuple, type(None))):
        return task
    return {**task, "protected_paths": [*(own or ()), *protected_paths]}


def _capacity_sidecar_authority_refusal(
    config: dict[str, Any],
    task: dict[str, Any] | None,
    protected_paths: tuple[str, ...],
) -> str | None:
    """A capacity sidecar acts only under its live parent's deny list, lane and source.

    The child record is the authority downstream, so a child created before it
    could carry those, or whose parent has since changed, is refused here,
    before anything is materialized for it.
    """
    if not is_capacity_sidecar(task):
        return None
    parent_id = str(task.get("helper_parent") or "")
    parent = canonical_task_record(config, parent_id) or load_archived_task(parent_id)
    if not isinstance(parent, dict):
        return f"capacity sidecar parent {parent_id or '(none)'} has no canonical or archived record"
    parent_and_child = _also_protecting(parent, protected_paths)
    refusal = parent_sidecar_refusal(config, parent_and_child)
    if refusal:
        return refusal
    missing = set(task_protected_paths(parent)) - set(protected_paths)
    if missing:
        return f"capacity sidecar does not carry parent protected_paths {sorted(missing)}"
    owner_field = (config.get("schema") or {}).get("assignee_field", "owner")
    if normalize_agent_id(str(task.get(owner_field) or "")) != normalize_agent_id(str(parent.get(owner_field) or "")):
        return "capacity sidecar owner is not its parent's selected owner"
    # Roots, not ids: `pantheon` and `odayplus` are two ids of one checkout.
    child_source = worker_task_repository_binding(config, _also_protecting(task, protected_paths))
    parent_source = worker_task_repository_binding(config, parent_and_child)
    if not child_source.resolved or child_source.root != parent_source.root:
        return (
            f"capacity sidecar source {child_source.repo_id or child_source.error} "
            f"is not its parent's current source {parent_source.repo_id}"
        )
    return None


@_entrypoint
def launch_protection_refusal(
    config: dict[str, Any],
    task: dict[str, Any] | None,
    request_metadata: dict[str, Any],
) -> str | None:
    """Why a prepared request may no longer launch under its task's current authority.

    The launch enforces the protection recorded at preparation, and neither a task
    nor a sidecar's parent stands still until then. Preparation already refused what
    it could see, so this asks the same question of the current records.
    """
    try:
        prepared = normalize_protected_paths(request_metadata.get("protected_paths"))
        missing = set(task_protected_paths(task)) - set(prepared)
    except ProtectedPathPolicyError as error:
        return f"protected_paths are invalid: {error}"
    if missing:
        return f"request was prepared without protected_paths {sorted(missing)}"
    refusal = _capacity_sidecar_authority_refusal(config, task, prepared)
    if refusal:
        return refusal
    if is_capacity_sidecar(task):
        # Child and parent can move together and still agree, while this request stays
        # on the checkout prepared for the old source. A request with no recorded source
        # proves nothing, and the current one is not evidence of what it was prepared in.
        from multi_repo_registry import canonical_repository_id_for_root

        source = worker_task_repository_binding(config, _also_protecting(task, prepared))
        if not source.resolved:
            return f"capacity sidecar source is unresolved: {source.error or source.source}"
        current = canonical_repository_id_for_root(config, source.root, fallback=source.repo_id)
        prepared_source = str(request_metadata.get("repository_id") or "")
        if prepared_source != current:
            return f"capacity sidecar was prepared in {prepared_source or '(no recorded source)'}, its source is now {current}"
    if str(request_metadata.get("workspace_mode") or "") != "isolated_worktree":
        return None
    # An id names a registry entry, whose path can come to mean another checkout while
    # a prepared request waits. The worktree itself says which one it belongs to.
    workspace_task_id = str(request_metadata.get("workspace_task_id") or "")
    source_task = canonical_task_record(config, workspace_task_id, task) if workspace_task_id else task
    if not isinstance(source_task, dict):
        source_task = request_metadata.get("task")
    workspace_source = worker_task_repository_binding(
        config, _also_protecting(source_task if isinstance(source_task, dict) else {}, prepared)
    )
    if not workspace_source.resolved:
        return f"prepared checkout has no current source: {workspace_source.error or workspace_source.source}"
    workspace = str(request_metadata.get("workspace_path") or "")
    if not workspace or not _worktree_matches_repo_common_dir(
        workspace_source.root, Path(workspace), protected_paths=prepared
    ):
        return f"prepared checkout {workspace or '(none recorded)'} is not a worktree of its current source {workspace_source.root}"
    return None


class WorkerLeaseTarget(NamedTuple):
    """Which repository, branch, commit and path one request may lease."""

    workspace_task_id: str
    canonical_record: dict[str, Any] | None
    task_record: dict[str, Any] | None
    finalizing: bool
    #: A reviewer's or finalizer's lease: only the canonical submitted or
    #: approved commit will do, so a missing ``required_head`` is no answer.
    pinned: bool
    required_head: str | None
    protected_paths: tuple[str, ...]
    frozen_base: str | None
    frozen_evidence: bool
    repo_root: Path
    repo_root_source: str
    repository_id: str
    default_branch: str
    branch: str
    worktree_path: Path

    @property
    def frozen_paths(self) -> tuple[str, ...]:
        """What this task's frozen base adds to the protected body domain."""
        return self.protected_paths if self.frozen_base is not None else ()


def _context_files_refusal(
    config: dict[str, Any],
    workspace_task_id: str,
    context_files: Iterable[str],
    worktree_path: Path,
    protected_paths: tuple[str, ...],
) -> str | None:
    roots = (config_path(config, "status_file").parents[0].resolve(), worktree_path)
    for context_path in context_files or ():
        rel_path = str(context_path or "").strip().replace("\\", "/")
        if not rel_path or Path(rel_path).is_absolute():
            continue
        error = _context_path_refusal(rel_path, roots, protected_paths)
        if error:
            return f"Cannot lease isolated worker worktree for {workspace_task_id}: {error}"
    return None


def _resolve_worker_lease_target(
    config: dict[str, Any],
    request: DeliveryRequest,
    settings: dict[str, Any],
) -> tuple[WorkerLeaseTarget | None, str | None, str | None]:
    """``(target, refusal, unresolved repository)`` from the task record alone.

    Reads the board, the archive and the repository registry; writes nothing
    and contacts no remote.
    """
    if not settings.get("root_configured", False):
        return None, "Cannot lease isolated worker worktree: worker_worktrees.root is not configured.", None
    workspace_task_id = worker_workspace_task_id(request)
    if not workspace_task_id:
        return None, "Cannot lease isolated worker worktree: execution request has no task id.", None

    # The dispatch event carries a progress snapshot, not the task record: it
    # has no `branch` and no `repository`, so resolving either from it silently
    # fell back to a derived name and the default repository. Read the canonical
    # record instead, and keep the snapshot only as the fallback.
    task_metadata = request.metadata.get("task")
    canonical_record = canonical_task_record(config, workspace_task_id)
    task_record = canonical_record or (task_metadata if isinstance(task_metadata, dict) else None)
    try:
        status_doc = load_status(config)
        status_board_present = (
            (isinstance(status_doc, dict) and "tasks" in status_doc)
            or config_path(config, "status_file").exists()
        )
    except Exception:
        status_board_present = False
    reason = str(request.reason or "").strip()
    finalizing = reason == REASON_OWNED_FINALIZE
    review_submission = task_record.get("review_submission") if isinstance(task_record, dict) else None
    required_head = None
    if finalizing and (task_record is not None or status_board_present):
        # A merged task may be an ancestor of moving dev. Closeout still reads
        # the canonical approved commit and must never refresh to that base.
        required_head = str((canonical_record or {}).get("approved_head") or "").strip()
        if not required_head:
            return None, f"Cannot lease finalization worktree for {workspace_task_id}: no canonical approved head.", None
    elif reason == REASON_REVIEW_READY and isinstance(review_submission, dict):
        required_head = str(review_submission.get("remote_sha") or "").strip()
    # Only the canonical record carries protection authority.  A dispatch
    # snapshot may echo it but can neither supply nor relax it.
    try:
        protected_paths = task_protected_paths(canonical_record)
        frozen_base = frozen_task_base(canonical_record)
        echoed_protection = (
            task_protected_paths(task_metadata) if isinstance(task_metadata, dict) else ()
        ) + normalize_protected_paths(request.metadata.get("protected_paths"))
    except ProtectedPathPolicyError as error:
        return None, f"Cannot lease isolated worker worktree for {workspace_task_id}: {error}", None
    if set(echoed_protection) - set(protected_paths):
        return None, (
            f"Cannot lease isolated worker worktree for {workspace_task_id}: the request carries "
            "protected_paths the canonical task record does not; refusing to prepare from a snapshot."
        ), None
    sidecar_refusal = _capacity_sidecar_authority_refusal(config, canonical_record, protected_paths)
    if sidecar_refusal:
        return None, f"Cannot lease isolated worker worktree for {workspace_task_id}: {sidecar_refusal}", None
    binding = worker_task_repository_binding(config, task_record)
    repo_root = binding.root
    repo_root_source = binding.source if binding.resolved else (binding.error or binding.source)
    if repo_root is None:
        return None, (
            f"Cannot lease isolated worker worktree for {workspace_task_id}: "
            f"{repo_root_source}. Refusing to create the task branch in the "
            "supervisor repository, which would publish it to the wrong origin."
        ), str(repo_root_source)

    # Use the registry's first id for this checkout.  Alias ids such as
    # `pantheon` and `odayplus` may name the same root, but must share a single
    # worktree namespace and a single base snapshot.
    from multi_repo_registry import canonical_repository_id_for_root

    repository_id = canonical_repository_id_for_root(
        config,
        repo_root,
        fallback=binding.repo_id or "pantheon",
    )
    recorded_branch = str((task_record or {}).get("branch") or "").strip()
    if isinstance(task_metadata, dict) and "branch" in task_metadata and canonical_record is not None:
        queued_branch = str(task_metadata.get("branch") or "").strip()
        canonical_branch = str(canonical_record.get("branch") or "").strip()
        if queued_branch != canonical_branch:
            return None, (
                f"Cannot lease isolated worker worktree for {workspace_task_id}: "
                f"canonical branch {canonical_branch or '(unset)'} drifted from "
                f"queued event branch {queued_branch or '(unset)'}."
            ), None
    branch = recorded_branch or worker_task_branch(config, workspace_task_id, task_record)
    if not branch_name_is_usable(branch):
        return None, "Cannot lease isolated worker worktree: invalid task branch.", None
    worktree_path = worker_task_worktree_path(
        config, workspace_task_id, settings, repo_root, repository_id=repository_id
    )
    context_error = _context_files_refusal(
        config, workspace_task_id, request.context_files or (), worktree_path, protected_paths
    )
    if context_error:
        return None, context_error, None
    frozen_evidence = (
        str(request.reason or "") in {REASON_OWNED_READY, REASON_OWNED_IN_PROGRESS, REASON_HELPER_CLAIM}
        and isinstance(task_record, dict)
        and "frozen_evidence_base_sha" in task_record
    )
    return WorkerLeaseTarget(
        workspace_task_id=workspace_task_id,
        canonical_record=canonical_record,
        task_record=task_record,
        finalizing=finalizing,
        pinned=finalizing or reason == REASON_REVIEW_READY,
        required_head=required_head,
        protected_paths=protected_paths,
        frozen_base=frozen_base,
        frozen_evidence=frozen_evidence,
        repo_root=repo_root,
        repo_root_source=repo_root_source,
        repository_id=repository_id,
        default_branch=binding.default_branch,
        branch=branch,
        worktree_path=worktree_path,
    ), None, None


def _resolve_frozen_lease_base(target: WorkerLeaseTarget) -> tuple[WorkerBaseResolution | None, str | None]:
    if target.canonical_record is None:
        return None, "frozen_evidence_base_requires_canonical_task"
    return resolve_frozen_evidence_base(
        target.repo_root,
        repository_id=target.repository_id,
        default_branch=target.default_branch,
        branch=target.branch,
        sha=target.canonical_record["frozen_evidence_base_sha"],
    )


def _new_checkout_start(target: WorkerLeaseTarget, base_sha: str) -> tuple[str | None, str]:
    """``(refusal, commit)`` a task with no checkout would be created from."""
    if _branch_checked_out_in_root(target.repo_root, target.branch):
        return "branch_checked_out_in_root", base_sha
    if target.required_head:
        resolved_head = _git_commit_oid(target.repo_root, target.required_head)
        if not resolved_head or resolved_head != target.required_head:
            return "review_head_unavailable", base_sha
        return None, resolved_head
    return None, base_sha


def _checkout_move_refusal(worktree_path: Path, local_head: str, target: str) -> str | None:
    """Git's own two-tree checkout test, dry-run.

    A handoff-clean checkout can still hold an orchestrator-seeded file the
    target commit tracks; Git then refuses the merge or checkout itself.
    """
    if local_head == target:
        return None
    # The real merge or checkout refreshes the index's stat data before it
    # compares files, so a file whose mtime alone moved is not "not uptodate"
    # to it. A reader may not refresh the checkout's own index, so the dry run
    # gets a refreshed copy: content changes and untracked files in the way are
    # still refused, a pure timestamp difference is not.
    returncode, index = _git_output(worktree_path, "rev-parse", "--git-path", "index")
    index_path = Path(index) if Path(index).is_absolute() else Path(worktree_path) / index
    with tempfile.TemporaryDirectory(prefix="lease-probe-index-") as scratch:
        probe = {"GIT_INDEX_FILE": str(Path(scratch) / "index")}
        if returncode == 0 and index and index_path.is_file():
            shutil.copyfile(index_path, probe["GIT_INDEX_FILE"])
            _git_output(worktree_path, "update-index", "-q", "--refresh", env=probe)
        returncode, _ = _git_output(worktree_path, "read-tree", "-n", "-m", "-u", local_head, target, env=probe)
    return None if returncode == 0 else f"checkout_move_refused: {local_head} -> {target}"


def _reused_worktree_lease_refusal(
    target: WorkerLeaseTarget, worktree_path: Path, base_sha: str, materialized_paths
) -> str | None:
    """What ``_refresh_reused_worker_worktree`` would refuse, without moving the checkout."""
    repo_root, worktree_path = target.repo_root.resolve(), worktree_path.resolve()
    protected, frozen_base = target.protected_paths, target.frozen_base
    refusal, local_head = _inspect_reused_checkout(
        repo_root, worktree_path, protected, materialized_paths, frozen_base
    )
    if refusal or not local_head:
        return refusal or "unverifiable_refs: missing local HEAD"
    plan = _plan_lease_head(
        repo_root, worktree_path, local_head, _attached_branch(worktree_path), target.branch, target.required_head
    )
    if plan.refusal or not plan.target:
        return plan.refusal or "unverifiable_refs: missing lease target"
    moves = [(plan.action, plan.target)] if plan.action != "keep" else []
    if not target.required_head:
        refusal, base_head, relation = _lease_base_relation(worktree_path, plan.target, base_sha)
        if refusal:
            return refusal
        if relation == 0 and base_head:
            moves.append(("merge", base_head))
    for action, commit in moves:
        refusal = (
            _checkout_metadata_refusal(worktree_path, commit, protected, frozen_base)
            or _lease_move_lock_refusal(worktree_path, action, target.branch)
            or _checkout_move_refusal(worktree_path, local_head, commit)
        )
        if refusal:
            return refusal
    return None


def _new_worktree_lease_refusal(
    target: WorkerLeaseTarget,
    base_sha: str,
    *,
    rebuild_head: str | None = None,
    reclaimable: frozenset[Path] = frozenset(),
) -> str | None:
    """What creating this task's checkout, then refreshing it, would refuse.

    ``rebuild_head`` asks it for a drifted checkout ``_drift_rebuild_refusal``
    cleared: that one moves aside first, then the branch it held is checked
    out again exactly as it stands.  ``reclaimable`` names abandoned
    creations (``_abandoned_creations``) the lease removes before it creates.
    """
    if rebuild_head is None:
        refusal, creation_sha = _new_checkout_start(target, base_sha)
        if refusal:
            return refusal
        creation = _plan_worker_worktree_creation(
            target.repo_root,
            target.worktree_path,
            target.branch,
            creation_sha,
            protected_paths=target.protected_paths,
            frozen_base=target.frozen_base,
            reclaimable=reclaimable,
        )
        if creation.refusal or not creation.expected_sha:
            return creation.refusal or "unresolvable creation commit"
        expected_sha = creation.expected_sha
    else:
        expected_sha = rebuild_head
        command = ("git", "worktree", "add", "--no-checkout", str(target.worktree_path), target.branch)
        if _creation_writes_shared_config(target.repo_root, command, target.branch):
            refusal = _held_git_lock(target.repo_root, ("config",))
            if refusal:
                return refusal
    # The new checkout starts attached to the task branch at `expected_sha`.
    plan = _plan_lease_head(
        target.repo_root, target.repo_root, expected_sha, target.branch, target.branch, target.required_head
    )
    if plan.refusal or not plan.target:
        return plan.refusal or "unverifiable_refs: missing lease target"
    destination, advances_branch = plan.target, plan.action == "merge"
    if not target.required_head:
        refusal, base_head, relation = _lease_base_relation(target.repo_root, destination, base_sha)
        if refusal:
            return refusal
        if relation == 0 and base_head:
            destination, advances_branch = base_head, True
    if advances_branch:
        # The checkout's own HEAD and index are still to be made; the branch is not.
        refusal = _held_git_lock(target.repo_root, (f"refs/heads/{target.branch}",))
        if refusal:
            return refusal
    return _protected_commit_refusal(
        target.repo_root, destination, target.protected_paths, frozen_base=target.frozen_base
    )


#: How a lease reports a checkout an interrupted rebuild left aside, still attached.
_INTERRUPTED_REBUILD = "interrupted_drift_rebuild: the checkout was moved aside and is still attached"
#: The refusals ``_rebuild_drifted_worker_worktree`` may answer: rebuildable
#: sparse-exclusion failures as a reused checkout's refresh reports them, and
#: that interrupted rebuild.
_REBUILDABLE_LEASE_REFUSALS: frozenset[str] = frozenset({
    *(f"protected_metadata_refused: {reason}" for reason in REBUILDABLE_SPARSE_REFUSALS),
    _INTERRUPTED_REBUILD,
})


def _is_rebuildable_lease_refusal(refusal: str | None) -> bool:
    """Single classifier shared by read-only preflight and actual workspace leasing."""
    return refusal in _REBUILDABLE_LEASE_REFUSALS


def _processes_in_worktree(worktree_path: Path) -> tuple[str | None, str | None]:
    """``(holder, unknown)``: a live process using this checkout, and one whose use could not be read.

    The one shared scan (``_scan_processes``): its command line naming the
    checkout, or its working directory inside it.  An unreadable ``/proc``
    is a holder: nothing at all was checked.
    """
    scan = _scan_processes(worktree_path, working_directories=True)
    if scan is None:
        return "unreadable /proc", None
    holder = (
        f"pid {sorted(scan.orphans)[0]}" if scan.orphans
        else f"{scan.parented} process(es) naming it" if scan.parented
        else f"pid {scan.inside[0]} working inside it" if scan.inside
        else None
    )
    more = f" and {len(scan.unknown) - 1} more" if len(scan.unknown) > 1 else ""
    return holder, f"{scan.unknown[0]}{more}" if scan.unknown else None


def _drift_rebuild_refusal(
    config: dict[str, Any], state: dict[str, Any], target: WorkerLeaseTarget, worktree_path: Path, materialized_paths
) -> DriftedCheckoutProof:
    """Why a checkout refused for drifted or disabled sparse exclusion may not be rebuilt, else its HEAD.

    Rebuilding replaces the checkout, so it is allowed only for this task's own
    managed checkout -- registered exactly at the task's path under the
    resolved root, or left beside it by an interrupted rebuild -- unlocked,
    held by no active worker or live process, and only once
    ``drifted_checkout_loss_refusal`` proved from metadata alone that it
    holds nothing but the pushed branch tip.  Only the canonical task names the
    branch and protection that proof is about: a dispatch snapshot never does,
    for the lease no more than for the read-only question.  Nothing here moves
    or writes.
    """
    if target.canonical_record is None:
        return DriftedCheckoutProof(
            f"rebuild_refused: canonical task record for {target.workspace_task_id} is unavailable"
        )
    home = target.worktree_path
    try:
        path = worktree_path.resolve()
        # The root is resolved once, from configuration; nothing below it may lead elsewhere.
        leads_elsewhere = home.resolve() != home
    except (OSError, RuntimeError, ValueError):
        return DriftedCheckoutProof("rebuild_refused: the checkout path cannot be resolved")
    aside = path != home and _interrupted_rebuild_name(home, path)
    if leads_elsewhere or (path != home and not aside):
        return DriftedCheckoutProof(f"rebuild_refused: {path} is not this task's managed checkout {home}")
    if aside and os.path.lexists(home):
        return DriftedCheckoutProof(f"rebuild_refused: {home} is occupied")
    records = _known_worktree_records(target.repo_root)
    if records is None:
        return DriftedCheckoutProof("rebuild_refused: the registered worktrees cannot be read")
    refusal = _sole_registration_refusal(
        target.repo_root, path, home, target.branch, records, protected_paths=target.protected_paths
    )
    if refusal:
        return DriftedCheckoutProof(f"rebuild_refused: {refusal}")
    active = {status.lower() for status in active_worker_statuses(config)}
    for worker_id, worker in (state.get("workers") or {}).items():
        if not isinstance(worker, dict):
            continue
        if str(worker.get("status") or "").strip().lower() not in active:
            continue
        claimed = worker.get("workspace_path")
        try:
            if claimed and Path(str(claimed)).resolve() in {path, home}:
                return DriftedCheckoutProof(f"rebuild_refused: active worker {worker_id} holds this checkout")
        except (OSError, RuntimeError, ValueError):
            return DriftedCheckoutProof(f"rebuild_refused: active worker {worker_id} holds an unresolvable checkout")
    # A process that could not be read does not hold the rebuild back: the old
    # checkout is renamed whole, never deleted, so whatever such a process does
    # in it stays there.  A process seen at work in it does.
    holder, _unknown = _processes_in_worktree(path)
    if holder:
        return DriftedCheckoutProof(f"rebuild_refused: checkout in use ({holder})")
    if _git_operation_in_progress(path):
        return DriftedCheckoutProof("rebuild_refused: unresolved_git_operation")
    held = _held_git_lock(path, ("HEAD",))
    if held:
        return DriftedCheckoutProof(f"rebuild_refused: {held}")
    if target.protected_paths:
        # The index, the ancestors and the files of this very checkout, for a
        # frozen task and any other: names, modes and ``lstat`` only.
        verdict = inspect_protected_git_metadata(
            path, "HEAD", target.protected_paths, worktree_path=path, check_index=True
        )
        if not verdict.ok:
            return DriftedCheckoutProof(f"rebuild_refused: {verdict.reason}: {verdict.detail}")
    body_refusal = protected_body_checkout_refusal(
        path, frozen_paths=target.frozen_paths, source_paths=target.protected_paths
    )
    if body_refusal is not None and body_refusal not in REBUILDABLE_SPARSE_REFUSALS:
        return DriftedCheckoutProof(f"rebuild_refused: {body_refusal}")
    lease = ((state.get("worker_worktrees") or {}).get("leases") or {}).get(target.workspace_task_id)
    lease = lease if isinstance(lease, dict) else {}
    records = lease.get("materialized_file_metadata")
    proof = drifted_checkout_loss_refusal(
        path,
        target.branch,
        materialized_paths=materialized_paths,
        seed_records=records if isinstance(records, dict) else None,
        seed_hashes={
            str(entry.get("relative_path")): str(entry.get("sha256"))
            for entry in lease.get("materialized_source_manifest") or []
            if isinstance(entry, dict) and entry.get("relative_path") and entry.get("sha256")
        },
        generated={"AI_COLLABORATION_GUIDE.md": _generated_collaboration_guide({}).encode("utf-8")},
        protected_paths=target.protected_paths,
        frozen_paths=target.frozen_paths,
    )
    if proof.refusal or not proof.head:
        return DriftedCheckoutProof(proof.refusal or "rebuild_refused: unverifiable HEAD")
    # What creation will judge before it registers anything.
    refusal = _protected_commit_refusal(
        target.repo_root, proof.head, target.protected_paths, frozen_base=target.frozen_base
    )
    if refusal:
        return DriftedCheckoutProof(f"rebuild_refused: {refusal}")
    return proof


#: No task's checkout can be named like this: ``_task_id_slug`` yields neither character.
_RETAINED_MARK = ".retained_"


def _retained_worktree_path(path: Path) -> Path:
    """Where the checkout at ``path`` waits once a rebuild replaced it.

    In the same directory, which every protected launch from a managed checkout
    freezes: a worker already running never sees the new name.  Housekeeping
    knows the name and leaves it alone.
    """
    stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%S%fZ")
    return path.with_name(f"{path.name}{_RETAINED_MARK}{stamp}")


def _interrupted_rebuild_name(home: Path, path: Path) -> bool:
    return path.parent == home.parent and path.name.startswith(f"{home.name}{_RETAINED_MARK}")


def _interrupted_rebuild_checkout(target: WorkerLeaseTarget) -> tuple[Path | None, str | None]:
    """``(checkout, refusal)``: a checkout of this task a stopped rebuild left aside, or why none can be judged.

    Every rebuild detaches what it moved aside before it creates anything, and
    every rollback reattaches only at the checkout's own path, so one still
    attached to the task branch beside its path is exactly what a stop between
    the move and the detach leaves behind -- recorded at its new name by Git,
    or, when the stop came in the middle of the move, still at the old one.
    Each candidate's link files are proven (``_proven_registration``) before
    Git runs there or anything reads through them: provably no checkout of
    this repository (a clone, a plain directory) is passed over, and one that
    proves nothing refuses both lease entries alike.
    """
    home = target.worktree_path
    try:
        candidates = sorted(home.parent.glob(f"{glob.escape(home.name)}{_RETAINED_MARK}*"))
    except OSError as error:
        return None, f"interrupted_drift_rebuild_unproven: {home.parent} cannot be listed: {type(error).__name__}"
    if not candidates:
        return None, None
    common_dir = _common_dir(target.repo_root)
    if common_dir is None:
        return None, "interrupted_drift_rebuild_unproven: the repository's common directory cannot be resolved"
    try:
        places = {home.resolve()}
    except (OSError, RuntimeError):
        return None, f"interrupted_drift_rebuild_unproven: {home} cannot be resolved"
    for candidate in candidates:
        if candidate.is_symlink():
            continue  # no rebuild leaves a symlink: never a checkout it moved
        proof = _proven_registration(common_dir, candidate, protected_paths=target.protected_paths)
        if proof.kind in {"absent", "foreign"}:
            continue
        registration = proof.registration
        if registration is None:
            return None, f"interrupted_drift_rebuild_unproven: {candidate}: {proof.detail}"
        if registration.recorded not in {registration.checkout, *places}:
            return None, (
                f"interrupted_drift_rebuild_unproven: {candidate} links to the registration of {registration.recorded}"
            )
        if _attached_branch(candidate) == target.branch:
            return candidate, None
    return None, None


def _unsafe_checkout_refusal(target: WorkerLeaseTarget) -> str | None:
    """Why Git may not open this repository's checkouts yet: asked by both lease entries before their first fetch or listing.

    This task's own path and whatever a stopped rebuild left beside it are
    proven from their files first (``_proven_registration``).  A fetch or a
    listing in the registry checkout then opens every other registration as
    well, so all of them are judged too (``git_repository_source_refusal``).
    The registry checkout itself was judged when the registry selected it
    (``resolve_repository_binding``).
    """
    home = target.worktree_path
    try:
        asides = sorted(home.parent.glob(f"{glob.escape(home.name)}{_RETAINED_MARK}*"))
    except OSError as error:
        return f"interrupted_drift_rebuild_unproven: {home.parent} cannot be listed: {type(error).__name__}"
    checkouts = [
        *(("interrupted_drift_rebuild_unproven", path) for path in asides if not path.is_symlink()),
        *([("registration_unproven", home)] if os.path.lexists(home / ".git") else []),
    ]
    common_dir = _common_dir(target.repo_root) if checkouts else None
    for reason, path in checkouts:
        proof = (
            _proven_registration(common_dir, path, protected_paths=target.protected_paths)
            if common_dir is not None
            else _LinkProof("unknown", "the repository's common directory cannot be resolved")
        )
        if proof.kind == "unknown":
            return f"{reason}: {path}: {proof.detail}"
    unsafe_source = git_repository_source_refusal(target.repo_root, protected_paths=target.protected_paths)
    return f"registration_unproven: {unsafe_source}" if unsafe_source else None


def _recorded_location(repo_root: Path, checkout: Path, *, protected_paths: tuple[str, ...] = ()) -> Path | None:
    """Where Git's record puts the checkout at ``checkout``, as its proven link files say; None unproven."""
    common_dir = _common_dir(repo_root)
    proof = _proven_registration(common_dir, checkout, protected_paths=protected_paths) if common_dir is not None else None
    return proof.registration.recorded if proof is not None and proof.registration is not None else None


def _sole_registration_refusal(
    repo_root: Path,
    checkout: Path,
    home: Path,
    branch: str,
    records: list[dict[str, str]],
    *,
    protected_paths: tuple[str, ...] = (),
) -> str | None:
    """Why ``checkout`` is not this repository's one registration at its place, the only one holding ``branch``.

    Its own link files prove it (``_proven_registration``) before anything
    else: a clone holding the same branch at the same commit is not this
    repository's.  Exactly one of Git's records names ``checkout`` or
    ``home`` -- ``home`` stays in Git's record of a checkout a stopped move
    renamed before Git rewrote it -- and the link leads to that record.  No
    other record holds ``branch``, and that one is not locked.  Metadata only.
    """
    common_dir = _common_dir(repo_root)
    proof = (
        _proven_registration(common_dir, checkout, protected_paths=protected_paths)
        if common_dir is not None
        else _LinkProof("unknown")
    )
    registration = proof.registration
    if registration is None:
        return f"{checkout} is not a proven worktree of this repository ({proof.detail or proof.kind})"
    try:
        places = {checkout.resolve(), home.resolve()}
        mine = [record for record in records if record.get("worktree") and Path(record["worktree"]).resolve() in places]
    except (OSError, RuntimeError, ValueError):
        return f"the registration of {checkout} cannot be resolved"
    if len(mine) != 1:
        return f"{len(mine)} registrations name {checkout} or {home}"
    if Path(mine[0]["worktree"]).resolve() != registration.recorded:
        return f"{checkout} links to the registration of {registration.recorded}, not of {mine[0]['worktree']}"
    for record in records:
        if record is not mine[0] and _worktree_record_branch(record) == branch:
            return f"{branch} is checked out at {record.get('worktree')}, left untouched"
    if "locked" in mine[0] or registration.locked is not None:
        return "the checkout registration is locked"
    return None


def _head_state(checkout: Path) -> str:
    """What ``checkout``'s HEAD is now, as Git reads it back."""
    commit = _git_commit_oid(checkout, "HEAD")
    if not commit:
        return "with an unreadable HEAD"
    attached = _attached_branch(checkout)
    return f"attached to {attached} at {commit}" if attached else f"detached at {commit}"


def _branch_state(repo_root: Path, branch: str, head: str) -> str:
    tip = _git_commit_oid(repo_root, f"refs/heads/{branch}")
    return f"{branch} kept at {head}" if tip == head else f"{branch} is now at {tip or 'no commit'}"


def _drift_rebuild_preflight(
    config: dict[str, Any],
    state: dict[str, Any],
    target: WorkerLeaseTarget,
    worktree_path: Path,
    base_sha: str,
    materialized_paths,
) -> DriftedCheckoutProof:
    """Everything that may refuse a rebuild, for the read-only question and the lease alike.

    A refusal, or the HEAD the old checkout is proven to hold nothing beyond
    once it can be moved aside without any running protected worker seeing it
    there, and the lease's own commit, ancestry, lock and protection rules
    accept the checkout that replaces it.  Nothing has been moved or written by then.
    """
    if target.pinned and not target.required_head:
        return DriftedCheckoutProof(
            "rebuild_refused: review_head_unavailable: the canonical task names no submitted head"
        )
    proof = _drift_rebuild_refusal(config, state, target, worktree_path, materialized_paths)
    if proof.refusal or not proof.head:
        return DriftedCheckoutProof(proof.refusal or "rebuild_refused: unverifiable HEAD")
    head, path = proof.head, worktree_path.resolve()
    destination = _retained_worktree_path(target.worktree_path).parent
    try:
        movable = destination.stat().st_dev == path.stat().st_dev and os.access(destination, os.W_OK | os.X_OK)
    except OSError:
        movable = False
    if not movable:
        return DriftedCheckoutProof(f"rebuild_refused: the old checkout cannot be renamed into {destination}")
    records = _known_worktree_records(target.repo_root)
    if records is None:
        return DriftedCheckoutProof("rebuild_refused: the registered worktrees cannot be read")
    exposed = unfrozen_protected_launch(
        destination, [Path(record["worktree"]).resolve() for record in records if record.get("worktree")]
    )
    if exposed:
        return DriftedCheckoutProof(f"rebuild_refused: the old checkout would not stay masked: {exposed}")
    refusal = _new_worktree_lease_refusal(target, base_sha, rebuild_head=head)
    if not refusal and target.frozen_evidence:
        # The lease ends by requiring the frozen base in the checkout's history.
        ancestries = (
            _git_output(target.repo_root, "merge-base", "--is-ancestor", *pair)[0]
            for pair in ((base_sha, head), (head, base_sha))
        )
        if 0 not in ancestries:
            refusal = f"frozen_base_not_ancestor: {base_sha} and {head} have diverged"
    return DriftedCheckoutProof(f"rebuild_refused: {refusal}") if refusal else proof


def _move_registered_worktree(
    repo_root: Path, source: Path, destination: Path, *, protected_paths: tuple[str, ...] = ()
) -> str | None:
    """Rename one registered checkout whole, with Git's own record of it; why it could not.

    A failure leaves it at ``source``: Git renames the directory before it
    rewrites its record, so a failure in between is undone by renaming back.
    A checkout whose record still names ``destination`` (a move stopped in
    between) is only renamed back.
    """
    if os.path.lexists(destination):  # Git would move it *into* a directory there
        return f"{destination} is occupied"
    if _recorded_location(repo_root, source, protected_paths=protected_paths) == destination:
        try:
            os.rename(source, destination)
            return None
        except OSError as failure:
            return f"{type(failure).__name__}: {failure}"
    try:
        proc = subprocess.run(
            ["git", "worktree", "move", str(source), str(destination)],
            cwd=repo_root,
            capture_output=True,
            text=True,
            check=False,
        )
        error = None if proc.returncode == 0 else (proc.stderr or proc.stdout or "git worktree move failed").strip()
    except OSError as failure:
        error = f"{type(failure).__name__}: {failure}"
    if error is None:
        return None
    if os.path.lexists(destination) and not os.path.lexists(source):
        try:
            os.rename(destination, source)
        except OSError as failure:
            return f"{error}; its files are at {destination}: {failure}"
    return error


def _reattach_refusal(
    repo_root: Path, checkout: Path, home: Path, branch: str, head: str, *, protected_paths: tuple[str, ...] = ()
) -> str | None:
    """Attach the detached ``checkout`` to ``branch`` again only where that is proven safe; else why not.

    Its index and files are ``head``'s, so it may hold the branch again only
    while it is still detached at ``head``, the branch is exactly ``head``
    and ``checkout`` is this repository's one registration
    (``_sole_registration_refusal``) with no other holding the branch.  The
    answer is judged again once it is attached; a branch that moved in
    between leaves it detached at ``head`` once more, and whatever Git then
    reads back is what the refusal reports.
    """

    def why_not() -> str | None:
        records = _known_worktree_records(repo_root)
        if records is None:
            return "the registered worktrees cannot be read"
        refusal = _sole_registration_refusal(repo_root, checkout, home, branch, records, protected_paths=protected_paths)
        if refusal:
            return refusal
        tip = _git_commit_oid(repo_root, f"refs/heads/{branch}")
        return None if tip == head else f"{branch} is now at {tip or 'no commit'}"

    state = _head_state(checkout)
    if state != f"detached at {head}":
        return f"the old checkout is {state}, not detached at {head}"
    refusal = why_not()
    if refusal:
        return refusal
    _git_output(checkout, "symbolic-ref", "HEAD", f"refs/heads/{branch}")
    refusal = why_not() or (
        None if _head_state(checkout) == f"attached to {branch} at {head}" else f"{branch} could not be attached at {head}"
    )
    if refusal:
        _git_output(checkout, "update-ref", "--no-deref", "HEAD", head)
        state = _head_state(checkout)
        if state != f"detached at {head}":
            refusal += f"; it could not be detached again and is {state}"
    return refusal


def _rebuild_drifted_worker_worktree(
    config: dict[str, Any],
    state: dict[str, Any],
    target: WorkerLeaseTarget,
    worktree_path: Path,
    base_sha: str,
    materialized_paths,
    *,
    registered: list[_NewRegistration] | None = None,
) -> tuple[bool, str, dict[str, Any]]:
    """Replace a provably lossless drifted checkout with a fresh one at the same branch and commit.

    Nothing is deleted and the drifted patterns are never rewritten in place.
    The old checkout is renamed whole, unread, to ``_retained_worktree_path``
    and detached there, which frees its path and branch and keeps its index,
    commit and everything Git ignores in it; ``_create_worker_worktree``, the
    one creation path, then checks the same branch out again at exactly the
    proven commit under the domain's own sparse exclusion.  ``worktree_path``
    may be a checkout an interrupted rebuild left aside: it is finished the
    same way.  Any failure -- a supervisor stop included -- removes the
    checkout this attempt registered, only while Git's record of it still
    carries this attempt's creation nonce, and moves the old one back,
    attached only where ``_reattach_refusal`` allows; if someone else took the
    path meanwhile, both checkouts stay where they are and are named.  The
    branch ref is never touched.  The new checkout stays locked by its nonce
    in ``registered`` until the caller records its lease (released here when
    no list is given).  Returns ``(rebuilt, message, details)``.
    """
    proof = _drift_rebuild_preflight(config, state, target, worktree_path, base_sha, materialized_paths)
    if proof.refusal or not proof.head:
        return False, proof.refusal or "rebuild_refused: unverifiable HEAD", {}
    repo_root, home, branch, head = target.repo_root, target.worktree_path, target.branch, proof.head
    protected_paths = target.protected_paths
    path = worktree_path.resolve()
    retained = path if path != home else _retained_worktree_path(home)
    made: list[_NewRegistration] = registered if registered is not None else []
    first = len(made)

    def _replacement_error() -> str | None:
        if path != home and _recorded_location(repo_root, path, protected_paths=protected_paths) == home:
            # Stopped inside the move: Git's record still names the checkout's
            # own path, so it goes back there first and is moved aside again.
            error = _move_registered_worktree(repo_root, path, home, protected_paths=protected_paths)
            if error:
                return f"returning the interrupted checkout: {error}"
        if (
            path == home
            or _recorded_location(repo_root, retained, protected_paths=protected_paths) is None
            or not os.path.lexists(retained)
        ):
            error = _move_registered_worktree(repo_root, home, retained, protected_paths=protected_paths)
            if error:
                return f"moving the drifted checkout aside: {error}"
        _git_output(retained, "update-ref", "--no-deref", "HEAD", head)
        if _attached_branch(retained) is not None or _git_commit_oid(retained, "HEAD") != head:
            return f"the old checkout could not be detached at {head}"
        try:
            created, refused = _create_worker_worktree(
                repo_root,
                home,
                branch,
                head,
                registered=made,
                expected_head=head,
                **({"protected_paths": target.protected_paths} if target.protected_paths else {}),
                **({"frozen_base": target.frozen_base} if target.frozen_base is not None else {}),
            )
        except Exception as failure:  # whatever it was, the old checkout goes back
            return f"{type(failure).__name__}: {failure}"
        if not created:
            return refused or "creation refused"
        if _attached_branch(home) != branch or _git_commit_oid(home, "HEAD") != head:
            return f"rebuilt checkout is not {branch} at {head}"
        return None

    def _put_back(error: str) -> str:
        """Undo this attempt as far as what Git reads back allows, and say where everything is."""
        failed = f"rebuild_failed: {error}"
        if not os.path.lexists(retained):
            # Never moved aside, or moved back by the failed move itself.
            return (
                f"{failed}; {_branch_state(repo_root, branch, head)}; "
                f"the old checkout is still at {home}, {_head_state(home)}"
            )
        if _attached_branch(retained) is not None:
            # Never detached, so nothing was created; it goes back only as
            # exactly what was moved aside, still the branch's one checkout.
            records = _known_worktree_records(repo_root)
            refusal = (
                "the registered worktrees cannot be read" if records is None
                else _sole_registration_refusal(repo_root, retained, home, branch, records, protected_paths=protected_paths)
            )
            if not refusal and _head_state(retained) != f"attached to {branch} at {head}":
                refusal = f"it is not {branch} at {head}"
            if not refusal and _git_commit_oid(repo_root, f"refs/heads/{branch}") != head:
                refusal = _branch_state(repo_root, branch, head)
            moved = refusal or _move_registered_worktree(repo_root, retained, home, protected_paths=protected_paths)
            if moved:
                return (
                    f"{failed}; {_branch_state(repo_root, branch, head)}; the old checkout is at {retained}, "
                    f"{_head_state(retained)}, and could not be moved back: {moved}"
                )
            return f"{failed}; {_branch_state(repo_root, branch, head)}; the old checkout is back in place"
        stuck = _discard_new_worktree(repo_root, home, made[first] if len(made) > first else None)
        if stuck:
            return (
                f"{failed}; the old checkout is at {retained}, {_head_state(retained)}, "
                f"and could not be moved back: {stuck}"
            )
        # Attached first, where it is: a stop before the move back leaves what the next round finishes.
        unattached = _reattach_refusal(repo_root, retained, home, branch, head, protected_paths=protected_paths)
        # It goes back only as Git reads it now: at ``head``, attached or not.
        state = _head_state(retained)
        moved = (
            _move_registered_worktree(repo_root, retained, home, protected_paths=protected_paths)
            if state in {f"detached at {head}", f"attached to {branch} at {head}"}
            else f"it is not at {head}"
        )
        where = f"at {retained}, {_head_state(retained)}, and could not be moved back: {moved}" if moved else (
            f"back at {home}, {_head_state(home)}"
        )
        if unattached:
            return f"{failed}; {unattached}; the old checkout is {where}"
        if moved:
            return f"{failed}; {_branch_state(repo_root, branch, head)}; the old checkout is {where}"
        return f"{failed}; {_branch_state(repo_root, branch, head)}; the old checkout is back in place"

    try:
        error = _replacement_error()
    except BaseException:
        # A supervisor stop (its SIGTERM handler raises SystemExit) lands here
        # between any two steps; the old checkout goes back before it ends.
        with contextlib.suppress(Exception):
            _put_back("stopped")
        raise
    if error is not None:
        return False, _put_back(error), {}
    if registered is None:
        for mine in made:
            mine.release()
    message = f"rebuilt_at_{head[:12]}; the old checkout is kept at {retained}"
    if proof.ignored:
        listed = ", ".join(f"{entry} ({count})" for entry, count in list(proof.ignored.items())[:10])
        more = f", and {len(proof.ignored) - 10} more" if len(proof.ignored) > 10 else ""
        message += f" with {sum(proof.ignored.values())} ignored file(s): {listed}{more}"
    return True, message, {"retained_path": str(retained), "retained_ignored": dict(proof.ignored)}


@contextmanager
def _without_optional_git_locks() -> Iterator[None]:
    """Git as a reader: no index refresh or other optional write as a side effect.

    A plain ``git status`` rewrites the index whenever a file's stat data moved,
    which would make a question about someone else's checkout change it -- and
    hold ``index.lock`` while it does, against whoever works there.  Every
    status here is such a question, ``inspect_worktree`` included.
    """
    previous = os.environ.get("GIT_OPTIONAL_LOCKS")
    os.environ["GIT_OPTIONAL_LOCKS"] = "0"
    try:
        yield
    finally:
        if previous is None:
            os.environ.pop("GIT_OPTIONAL_LOCKS", None)
        else:
            os.environ["GIT_OPTIONAL_LOCKS"] = previous


@_entrypoint
def worker_workspace_lease_refusal(
    config: dict[str, Any],
    state: dict[str, Any],
    request: DeliveryRequest,
    *,
    target_agent: str | None,
) -> str | None:
    """Why ``prepare_worker_workspace`` would refuse this request now, or None.

    The same target, checkout, branch, commit, creation and owner-continuation
    rules the preparation itself runs, asked without creating, moving, sealing
    or recording anything -- not even an index refresh -- so it may be repeated
    every poll while another worker still holds the slot.  The base is the
    default branch as last fetched: preparation fetches it first, a question
    about taking over does not touch the network.
    """
    with _without_optional_git_locks():
        return _worker_workspace_lease_refusal(config, state, request, target_agent=target_agent)


def _worker_workspace_lease_refusal(
    config: dict[str, Any],
    state: dict[str, Any],
    request: DeliveryRequest,
    *,
    target_agent: str | None,
) -> str | None:
    target, refusal, _ = _resolve_worker_lease_target(config, request, worker_worktree_settings(config))
    if target is None:
        return refusal
    if target.canonical_record is None:
        # A caller's copy of the task is no confirmation of its branch, commit
        # or protection, and a failed board read looks exactly like this.
        return f"canonical task record for {target.workspace_task_id} is unavailable"
    try:
        read_only_context = execution_context_files(config, target.workspace_task_id, materialize=False)
    except Exception as exc:
        return f"Cannot lease isolated worker worktree for {target.workspace_task_id}: {exc}"
    checked_context = {
        str(path or "").strip().replace("\\", "/")
        for path in (request.context_files or ())
        if str(path or "").strip()
    }
    extra_context = [
        path
        for path in read_only_context
        if str(path or "").strip().replace("\\", "/") not in checked_context
    ]
    context_error = _context_files_refusal(
        config, target.workspace_task_id, extra_context, target.worktree_path, target.protected_paths
    )
    if context_error:
        return context_error
    refusal = _unsafe_checkout_refusal(target)
    if refusal:
        return refusal
    if target.frozen_evidence:
        base, base_error = _resolve_frozen_lease_base(target)
    else:
        # What `resolve_worker_base` checks before its fetch, then the base as
        # last fetched: the question itself never touches the network.
        base_error = _origin_remote_refusal(target.repo_root)
        base, base_error = (
            (None, base_error)
            if base_error
            else _tracked_worker_base(target.repo_root, target.repository_id, target.default_branch)
        )
    if base is None:
        return f"failed to resolve worker base ({base_error or 'unknown error'})"
    if target.frozen_base is not None:
        refusal = frozen_task_upstream_refusal(
            target.repo_root, target.frozen_base, f"refs/remotes/origin/{target.default_branch}"
        )
        if refusal:
            return refusal
    # Both lease entries judge the same links in the same order: nothing is
    # reclaimed for a lease an unproven checkout beside the path refuses.
    aside, refusal = _interrupted_rebuild_checkout(target)
    if refusal:
        return refusal
    refusal, reclaimable = _abandoned_creations(config, state, target, reclaim=False)
    if refusal:
        return refusal
    existing = aside or _existing_worktree_for_branch(
        target.repo_root,
        target.branch,
        exclude_root=True,
        expected_path=target.worktree_path,
        protected_paths=target.protected_paths,
    )
    if existing is not None and existing.resolve() in reclaimable:
        existing = None
    if existing is None:
        return _new_worktree_lease_refusal(target, base.sha, reclaimable=reclaimable)
    materialized_paths = _orchestrator_materialized_paths(state, request, target.workspace_task_id)
    refusal = (
        _INTERRUPTED_REBUILD if aside else _reused_worktree_lease_refusal(target, existing, base.sha, materialized_paths)
    )
    if _is_rebuildable_lease_refusal(refusal):
        rebuild_refusal = _drift_rebuild_preflight(
            config, state, target, existing, base.sha, materialized_paths
        ).refusal
        return f"{refusal}; {rebuild_refusal}" if rebuild_refusal else None
    if refusal and _owner_continuation_allowed(
        config,
        state,
        request,
        target,
        refusal,
        target_agent=target_agent,
        worktree_path=existing,
        materialized_paths=materialized_paths,
    )[0]:
        return None
    return refusal


def _sealed_interrupted_merge(state: dict[str, Any], workspace_task_id: str) -> bool:
    record = ((state.get("worker_worktrees") or {}).get("handoff_blocks") or {}).get(workspace_task_id)
    return isinstance(record, dict) and record.get("reason") == "interrupted_merge"


def _owner_continuation_allowed(
    config: dict[str, Any],
    state: dict[str, Any],
    request: DeliveryRequest,
    target: WorkerLeaseTarget,
    refresh_status: str,
    *,
    target_agent: str | None,
    worktree_path: Path,
    materialized_paths,
) -> tuple[bool, str]:
    """Whether the refused checkout is this owner's own sealed work to finish."""
    # `unresolved_git_operation` becomes a continuation candidate only when
    # the seal captured that exact merge.  An ordinary dirty seal never
    # covered Git operation state, so for it the refresh verdict stands.
    if not (
        _is_skipped_dirty_worktree(refresh_status)
        or (
            refresh_status == "unresolved_git_operation"
            and _sealed_interrupted_merge(state, target.workspace_task_id)
        )
    ):
        return False, "not_sealable"
    return sealed_owner_continuation_allowed(
        config,
        state,
        request,
        target.task_record,
        target_agent=target_agent,
        worktree_path=worktree_path,
        branch=target.branch,
        materialized_paths=materialized_paths,
    )


@_entrypoint
def prepare_worker_workspace(
    config: dict[str, Any],
    state: dict[str, Any],
    request: DeliveryRequest,
    *,
    queue_event_id: str | None,
    target_agent: str | None,
    base_cache: dict[str, WorkerBaseResolution | str] | None = None,
) -> tuple[bool, str | None]:
    """Lease the task's isolated checkout, creating or rebuilding it through ``_create_worker_worktree``.

    A checkout this call creates stays locked by its creation nonce until its
    lease is recorded.  Whatever ends the call before that -- a supervisor
    stop included -- removes it again while it still carries that nonce, and
    the lease record it may have written goes with it; a refusal leaves it as
    the whole, unlocked checkout it is.  The recorded lease stands only while
    Git still records that very registration, nonce and all, at its path
    (``_NewRegistration.release``); otherwise it is withdrawn and whatever
    holds the path now is left as it is.
    """
    registered: list[_NewRegistration] = []
    worktrees = state.get("worker_worktrees")
    leases = worktrees.get("leases") if isinstance(worktrees, dict) else None
    before = dict(leases) if isinstance(leases, dict) else {}

    def _abandon() -> None:
        for mine in registered:
            if mine.settled:
                continue
            with contextlib.suppress(Exception):
                mine.discard()
        current = (state.get("worker_worktrees") or {}).get("leases")
        if registered and isinstance(current, dict):
            current.clear()
            current.update(before)

    lease = _LEASE_REGISTRATIONS.set(registered)
    try:
        try:
            leased, message = _lease_worker_workspace(
                config,
                state,
                request,
                queue_event_id=queue_event_id,
                target_agent=target_agent,
                base_cache=base_cache,
                registered=registered,
            )
        finally:
            _LEASE_REGISTRATIONS.reset(lease)
        # The lease stands only for the very registration it was recorded for.
        stuck = next((error for error in [mine.release() for mine in registered] if error), None)
        if stuck:
            _abandon()
            return False, f"{message}; {stuck}" if not leased and message else (
                f"Cannot lease isolated worker worktree: {stuck}"
            )
    except BaseException:
        _abandon()
        raise
    return leased, message


def _lease_worker_workspace(
    config: dict[str, Any],
    state: dict[str, Any],
    request: DeliveryRequest,
    *,
    queue_event_id: str | None,
    target_agent: str | None,
    base_cache: dict[str, WorkerBaseResolution | str] | None,
    registered: list[_NewRegistration],
) -> tuple[bool, str | None]:
    settings = worker_worktree_settings(config)
    target, refusal, unresolved_repository = _resolve_worker_lease_target(config, request, settings)
    if target is None:
        if unresolved_repository is not None:
            write_activity_log(
                config,
                {
                    "type": "dispatch_blocked_worktree_lease",
                    "task_id": request.task_id,
                    "workspace_task_id": worker_workspace_task_id(request),
                    "target_agent": target_agent,
                    "queue_event_id": queue_event_id,
                    "message": refusal,
                    "repo_root_source": unresolved_repository,
                },
            )
        return False, refusal
    workspace_task_id = target.workspace_task_id
    finalizing, required_head = target.finalizing, target.required_head
    protected_paths, frozen_base = target.protected_paths, target.frozen_base
    repo_root, repository_id, branch = target.repo_root, target.repository_id, target.branch
    worktree_path = target.worktree_path

    def _refuse_unproven(refusal: str) -> tuple[bool, str]:
        message = f"Cannot lease isolated worker worktree for {workspace_task_id}: {refusal}"
        _record_worktree_lease_block(
            config,
            state,
            task_id=str(request.task_id or workspace_task_id),
            refresh_status=refusal,
            message=message,
            worktree_path=worktree_path,
            materialized_paths=_orchestrator_materialized_paths(state, request, workspace_task_id),
            # A link that proved nothing is never handed to Git to describe the checkout.
            **({"worktree_state_identity": refusal.partition(":")[0]} if "_unproven:" in refusal else {}),
            protected_paths=protected_paths,
            **({"frozen_base": frozen_base} if frozen_base is not None else {}),
        )
        write_activity_log(
            config,
            {
                "type": "dispatch_blocked_worktree_lease",
                "task_id": request.task_id,
                "workspace_task_id": workspace_task_id,
                "target_agent": target_agent,
                "queue_event_id": queue_event_id,
                "message": message,
                "workspace_branch": branch,
                "workspace_path": str(worktree_path),
            },
        )
        return False, message

    refusal = _unsafe_checkout_refusal(target)
    if refusal:
        return _refuse_unproven(refusal)
    if target.frozen_evidence:
        base, base_error = _resolve_frozen_lease_base(target)
    else:
        # Review/approved-head pinning and ordinary tasks keep their existing
        # registry base path. A stale request snapshot cannot pin a task base.
        base, base_error = resolve_worker_base(
            repo_root,
            repository_id=repository_id,
            default_branch=target.default_branch,
            base_cache=base_cache,
            network_timeout_seconds=float(settings["git_network_timeout_seconds"]),
        )
    if base is None:
        message = (
            f"Cannot lease isolated worker worktree for {workspace_task_id}: "
            f"failed to resolve worker base ({base_error or 'unknown error'})."
        )
        write_activity_log(
            config,
            {
                "type": "dispatch_blocked_worktree_base",
                "task_id": request.task_id,
                "workspace_task_id": workspace_task_id,
                "target_agent": target_agent,
                "queue_event_id": queue_event_id,
                "repository_id": repository_id,
                "default_branch": target.default_branch,
                "message": message,
            },
        )
        return False, message

    if frozen_base is not None:
        refusal = frozen_task_upstream_refusal(
            repo_root, frozen_base, f"refs/remotes/origin/{target.default_branch}",
        )
        if refusal:
            return False, f"Cannot lease isolated worker worktree for {workspace_task_id}: {refusal}"

    aside, refusal = _interrupted_rebuild_checkout(target)
    reclaimed: frozenset[Path] = frozenset()
    if not refusal:
        refusal, reclaimed = _abandoned_creations(config, state, target, reclaim=True)
    if reclaimed:
        write_activity_log(
            config,
            {
                "type": "worker_worktree_abandoned_creation_reclaimed",
                "task_id": request.task_id,
                "workspace_task_id": workspace_task_id,
                "target_agent": target_agent,
                "queue_event_id": queue_event_id,
                "workspace_branch": branch,
                "workspace_path": str(worktree_path),
            },
        )
    if refusal:
        return _refuse_unproven(refusal)

    reused = False
    base_relation = "created_from_exact_base"
    materialized_paths = _orchestrator_materialized_paths(state, request, workspace_task_id)

    # A task branch has exactly one registered lease.  `reuse_existing=false`
    # never had a safe meaning for a single branch (Git cannot check it out in
    # two worktrees), so always discover and validate the existing binding.
    existing = aside or _existing_worktree_for_branch(
        repo_root, branch, exclude_root=True, expected_path=worktree_path, protected_paths=target.protected_paths
    )
    if existing:
        worktree_path = existing
        reused = True
        owner_continuation = False

        def _refresh_existing() -> tuple[bool, str]:
            return _refresh_reused_worker_worktree(
                repo_root,
                worktree_path,
                base.sha,
                branch,
                network_timeout_seconds=float(settings["git_network_timeout_seconds"]),
                materialized_paths=materialized_paths,
                required_head=required_head,
                protected_paths=protected_paths,
                **({"frozen_base": frozen_base} if frozen_base is not None else {}),
            )

        # A checkout a stopped rebuild left aside is never refreshed or leased
        # where it is: the rebuild it was part of is finished first.
        refresh_ok, refresh_status = (False, _INTERRUPTED_REBUILD) if aside else _refresh_existing()
        if not refresh_ok and _is_rebuildable_lease_refusal(refresh_status):
            # Drifted or disabled sparse exclusion is never repaired in place;
            # a checkout proven to hold nothing but its pushed branch tip is rebuilt.
            rebuilt, rebuild_status, rebuild_details = _rebuild_drifted_worker_worktree(
                config, state, target, worktree_path, base.sha, materialized_paths, registered=registered
            )
            write_activity_log(
                config,
                {
                    "type": "worker_worktree_rebuilt" if rebuilt else "worker_worktree_rebuild_refused",
                    "task_id": request.task_id,
                    "workspace_task_id": workspace_task_id,
                    "target_agent": target_agent,
                    "queue_event_id": queue_event_id,
                    "workspace_branch": branch,
                    "workspace_path": str(worktree_path),
                    "refresh_status": refresh_status,
                    "message": rebuild_status,
                    **rebuild_details,
                },
            )
            if rebuilt:
                worktree_path = target.worktree_path
                refresh_ok, refresh_status = _refresh_existing()
            else:
                refresh_status = f"{refresh_status}; {rebuild_status}"
        if not refresh_ok:
            allowed, continuation_detail = _owner_continuation_allowed(
                config,
                state,
                request,
                target,
                refresh_status,
                target_agent=target_agent,
                worktree_path=worktree_path,
                materialized_paths=materialized_paths,
            )
            if allowed:
                owner_continuation = True
                refresh_ok = True
                refresh_status = "sealed_owner_continuation"
                base_relation = "sealed_owner_continuation"
                request.metadata["worktree_continuation"] = "sealed_owner_dirt"
                if _sealed_interrupted_merge(state, workspace_task_id):
                    request.metadata["worktree_continuation"] = "sealed_owner_merge"
                    request.message = (
                        "INTERRUPTED MERGE RECOVERY: the previous writer has exited. The exact "
                        "index, merge metadata and dirty files were preserved and sealed for you. "
                        "Resume this same merge before further implementation; inspect staged upstream "
                        "changes and task-owned unstaged work separately. Preserve both histories; "
                        "do not reset, discard, or resubmit before verification.\n\n" + request.message
                    )
                request.message = (
                    "CLOSEOUT CONTINUATION: your prior worker exited after leaving the exact "
                    f"task worktree dirty ({continuation_detail}). You alone may finish this "
                    "same checkout. Commit deliverables, delete scratch, or move temporary "
                    "files to $ORCH_SCRATCH_DIR; do not hand this worktree to a reviewer.\n\n"
                    + request.message
                )
        write_activity_log(
            config,
            {
                "type": "worker_worktree_refreshed",
                "task_id": request.task_id,
                "target_agent": target_agent,
                "queue_event_id": queue_event_id,
                "workspace_branch": branch,
                "workspace_path": str(worktree_path),
                "base_sha": base.sha,
                "base_ref": base.remote_ref,
                "refresh_ok": refresh_ok,
                "refresh_status": refresh_status,
            },
        )
        if not refresh_ok:
            if _is_skipped_dirty_worktree(refresh_status):
                reason = (
                    f"has {_dirty_worktree_detail(refresh_status)}. Preserve and commit "
                    "the task-owned work before dispatch."
                )
            else:
                reason = f"failed the fail-closed refresh policy ({refresh_status})."
            message = (
                f"Cannot lease isolated worker worktree for {workspace_task_id}: "
                f"reused worktree {worktree_path} {reason}"
            )
            write_activity_log(
                config,
                {
                    "type": "dispatch_blocked_worktree_lease",
                    "task_id": request.task_id,
                    "workspace_task_id": workspace_task_id,
                    "target_agent": target_agent,
                    "queue_event_id": queue_event_id,
                    "message": message,
                    "workspace_branch": branch,
                    "workspace_path": str(worktree_path),
                    "refresh_status": refresh_status,
                },
            )
            if _is_skipped_dirty_worktree(refresh_status):
                # Preserve here too, not only at worker death.
                #
                # `preserve_dead_worker_worktree` runs from the four paths that
                # declare a worker dead. This refusal fires for dirt none of them
                # ever saw: a worker that exited cleanly without committing, or
                # dirt that predates the current lease entirely. Measured on
                # 2026-08-23, four worktrees sat blocked between four and seven
                # hours holding 3608, 336, 44 and 22 uncommitted files, and
                # `.orchestrator/worktree-dirt-backups/` had an entry for none of
                # them -- every one had to be copied out by hand before anything
                # could touch the worktree.
                #
                # This does not change the refusal, and the helper leaves the
                # worktree wholly untouched, so the dirt stays visible exactly as
                # 2026-08-21 intended. It only means the copy exists before
                # someone decides to clear it.
                #
                # Once per distinct dirt-state rather than once per retry: the
                # block entry resets precisely when `refresh_status` changes, so
                # reuse that as the "this is new dirt" signal.
                lease_task_id = str(request.task_id or workspace_task_id)
                bucket = state.get("worker_worktree_lease_blocks") or {}
                prior = bucket.get(normalize_agent_id(lease_task_id) or lease_task_id)
                if not (isinstance(prior, dict) and prior.get("refresh_status") == refresh_status):
                    try:
                        _quarantine_and_preserve_dirty_worktree(
                            config,
                            state,
                            worktree_path,
                            lease_task_id,
                            expected_branch=branch,
                            trigger="lease_refused_dirty_worktree",
                            owning_repo_root=repo_root,
                            protected_paths=protected_paths,
                            **({"frozen_base": frozen_base} if frozen_base is not None else {}),
                        )
                    except Exception as error:  # never let preservation break the refusal
                        # The reporting must not be able to raise either: this
                        # runs on a path whose whole job is to refuse cleanly,
                        # and a config without an activity-log path would
                        # otherwise turn a best-effort backup into a crash.
                        try:
                            write_activity_log(
                                config,
                                {
                                    "type": "worker_worktree_lease_preserve_failed",
                                    "task_id": lease_task_id,
                                    "workspace_path": str(worktree_path),
                                    "refresh_status": refresh_status,
                                    "message": f"Could not preserve dirty worktree at lease refusal: {error}",
                                },
                            )
                        except Exception:
                            pass
            _record_worktree_lease_block(
                config,
                state,
                task_id=str(request.task_id or workspace_task_id),
                refresh_status=refresh_status,
                message=message,
                worktree_path=worktree_path,
                materialized_paths=materialized_paths,
                protected_paths=protected_paths,
                **({"frozen_base": frozen_base} if frozen_base is not None else {}),
            )
            return False, message
        _clear_worktree_lease_block(state, str(request.task_id or workspace_task_id))
        if not owner_continuation:
            clear_unsealed_worker_handoff(state, str(request.task_id or workspace_task_id))
        if refresh_status.startswith("review_head_pinned_at_"):
            base_relation = "review_head_pinned"
        elif refresh_status.startswith("ff_to_"):
            base_relation = "fast_forwarded"
        elif refresh_status.startswith("base_present_at_"):
            base_relation = "contains_base"
        elif refresh_status.startswith("base_advance_rebase_required:"):
            base_relation = "diverged"
            if finalizing:
                request.metadata.update(
                    {
                        "approved_head_immutable": True,
                        "base_advance_deferred_to_merge_queue": True,
                        "worktree_refresh_status": refresh_status,
                    }
                )
            else:
                base_advance_prompt = (
                    "BASE ADVANCE REQUIRED BEFORE REVIEW OR MERGE: this task branch "
                    f"diverges from {base.remote_ref} ({base.sha[:12]}). Compose the current "
                    "base through the normal task workflow, resolve and verify it, then push "
                    "normally. Do not reset, discard, or overwrite task history.\n\n"
                )
                request.message = base_advance_prompt + request.message
                request.metadata.update(
                    {
                        "base_advance_required": True,
                        "worktree_refresh_status": refresh_status,
                    }
                )

    if not reused:
        start_refusal, creation_sha = _new_checkout_start(target, base.sha)
        if start_refusal == "branch_checked_out_in_root":
            message = (
                f"Cannot lease isolated worker worktree for {workspace_task_id}: "
                f"branch {branch} is currently checked out in repository root {repo_root}. "
                "Move that root back to dev or finish that root task branch first."
            )
            write_activity_log(
                config,
                {
                    "type": "dispatch_blocked_worktree_lease",
                    "task_id": request.task_id,
                    "workspace_task_id": workspace_task_id,
                    "target_agent": target_agent,
                    "queue_event_id": queue_event_id,
                    "message": message,
                    "workspace_branch": branch,
                    "workspace_path": str(worktree_path),
                },
            )
            return False, message
        branch_preexisted = (
            _git_ref_exists(repo_root, f"refs/heads/{branch}")
            or _git_ref_exists(repo_root, f"refs/remotes/origin/{branch}")
        )
        if start_refusal:
            refresh_status = start_refusal
            source = "approved finalization head" if finalizing else "submitted review head"
            message = (
                f"Cannot lease isolated worker worktree for {workspace_task_id}: "
                f"{source} is unavailable locally; refusing to create a "
                f"{'finalization' if finalizing else 'review'} checkout at the cycle base."
            )
            _record_worktree_lease_block(
                config,
                state,
                task_id=str(request.task_id or workspace_task_id),
                refresh_status=refresh_status,
                message=message,
                worktree_path=worktree_path,
                materialized_paths=materialized_paths,
                protected_paths=protected_paths,
                **({"frozen_base": frozen_base} if frozen_base is not None else {}),
            )
            return False, message
        # Unprotected tasks keep the original call shape; protection is
        # passed only when the canonical record carries it.
        created, error = _create_worker_worktree(
            repo_root,
            worktree_path,
            branch,
            creation_sha,
            **({"protected_paths": protected_paths} if protected_paths else {}),
            **({"frozen_base": frozen_base} if frozen_base is not None else {}),
        )
        if not created:
            message = error or f"Failed to create worker worktree for {workspace_task_id}."
            # A refused creation is a lease block like any refused refresh: the
            # dispatcher holds the identical wake until the checkout, branch or
            # commits change instead of re-sending it every tick.
            _record_worktree_lease_block(
                config,
                state,
                task_id=str(request.task_id or workspace_task_id),
                refresh_status=message,
                message=message,
                worktree_path=worktree_path,
                materialized_paths=materialized_paths,
                protected_paths=protected_paths,
                **({"frozen_base": frozen_base} if frozen_base is not None else {}),
            )
            write_activity_log(
                config,
                {
                    "type": "dispatch_blocked_worktree_lease",
                    "task_id": request.task_id,
                    "workspace_task_id": workspace_task_id,
                    "target_agent": target_agent,
                    "queue_event_id": queue_event_id,
                    "message": message,
                    "workspace_branch": branch,
                    "workspace_path": str(worktree_path),
                },
            )
            return False, message
        if branch_preexisted or required_head:
            # A branch without a currently registered checkout is still an
            # existing task branch, not a new task.  Apply the same exact-SHA
            # relation check before handing it to a worker.
            refresh_ok, refresh_status = _refresh_reused_worker_worktree(
                repo_root,
                worktree_path,
                base.sha,
                branch,
                network_timeout_seconds=float(settings["git_network_timeout_seconds"]),
                materialized_paths=materialized_paths,
                required_head=required_head,
                protected_paths=protected_paths,
                **({"frozen_base": frozen_base} if frozen_base is not None else {}),
            )
            if not refresh_ok:
                message = (
                    f"Cannot lease isolated worker worktree for {workspace_task_id}: "
                    f"attached task branch failed the fail-closed refresh policy ({refresh_status})."
                )
                _record_worktree_lease_block(
                    config,
                    state,
                    task_id=str(request.task_id or workspace_task_id),
                    refresh_status=refresh_status,
                    message=message,
                    worktree_path=worktree_path,
                    materialized_paths=materialized_paths,
                    protected_paths=protected_paths,
                    **({"frozen_base": frozen_base} if frozen_base is not None else {}),
                )
                return False, message
            if refresh_status.startswith("review_head_pinned_at_"):
                base_relation = "review_head_pinned"
            elif refresh_status.startswith("ff_to_"):
                base_relation = "fast_forwarded"
            elif refresh_status.startswith("base_present_at_"):
                base_relation = "contains_base"
            elif refresh_status.startswith("base_advance_rebase_required:"):
                base_relation = "diverged"
                if finalizing:
                    request.metadata.update(
                        {
                            "approved_head_immutable": True,
                            "base_advance_deferred_to_merge_queue": True,
                            "worktree_refresh_status": refresh_status,
                        }
                    )
                else:
                    request.metadata.update(
                        {
                            "base_advance_required": True,
                            "worktree_refresh_status": refresh_status,
                        }
                    )

        # The checkout exists now, so a refusal recorded while it could not be
        # created is no longer part of a consecutive streak.
        _clear_worktree_lease_block(state, str(request.task_id or workspace_task_id))

    if base_relation == "review_head_pinned":
        request.metadata["worktree_refresh_status"] = refresh_status
        if finalizing:
            base_relation = "approved_head_pinned"
            request.metadata["approved_head_immutable"] = True
        else:
            request.metadata.update({"review_head_immutable": True, "review_head": required_head})

    if target.frozen_evidence:
        rc, _ = _git_output(worktree_path, "merge-base", "--is-ancestor", base.sha, "HEAD")
        if rc != 0:
            return False, "Cannot lease frozen evidence task: base is not an ancestor of workspace HEAD."
        request.metadata["frozen_evidence_base_sha"] = base.sha
        request.message = (
            f"FROZEN EVIDENCE BASE: canonical task branch is {branch}; fixed candidate is {base.sha}. "
            "Keep this branch's evidence-only history. Do not merge or rebase moving dev into it, "
            "and do not create a replacement branch from dev. Independent review, required CI "
            "and all candidate/release validators still apply.\n\n"
        ) + request.message

    # The workspace is the task's own repository; the status root is not. It
    # names the fleet that owns ai-status.json, the approval queue and the
    # permission rules -- always the pantheon checkout. Setting it to the task's
    # repository was invisible while every task lived here, because the two
    # coincided. For a cross-repository task they diverge, and the wake prompt
    # then tells the worker to run `$PANTHEON_STATUS_ROOT/scripts/ai-status.sh`
    # inside a repository that has no `scripts/` at all.
    fleet_root = config_path(config, "status_file").parents[0]
    allocation_id = f"wlease-{secrets.token_hex(16)}"
    # Only a later excuse for an unpublished branch needs this identity, so a Git
    # that does not answer costs the launch no more than these seconds.
    identity_deadline = time.monotonic() + LEASE_IDENTITY_TIMEOUT_SECONDS

    def lease_identity() -> dict[str, Any] | None:
        common_dir = _common_dir(repo_root, deadline=identity_deadline)
        registration = (
            _proven_registration(
                common_dir, worktree_path, protected_paths=protected_paths, deadline=identity_deadline
            ).registration
            if common_dir is not None
            else None
        )
        return _registration_identity(registration) if registration is not None else None

    try:
        registration_identity = worktree_cleanliness.call_before(
            identity_deadline, lease_identity, name=("lease identity", str(worktree_path))
        )
    except TimeoutError:
        registration_identity = None
    request.metadata.update(
        {
            "workspace_mode": "isolated_worktree",
            "workspace_path": str(worktree_path),
            "workspace_branch": branch,
            "status_root": str(fleet_root),
            "repository_id": repository_id,
            "base_ref": base.remote_ref,
            "base_sha": base.sha,
            "base_relation": base_relation,
            LEASE_ALLOCATION_ID_FIELD: allocation_id,
        }
    )
    if registration_identity is not None:
        request.metadata[LEASE_REGISTRATION_IDENTITY_FIELD] = dict(registration_identity)
    if protected_paths:
        request.metadata["protected_paths"] = list(protected_paths)
    materialized_context_files = materialize_worker_context_files(config, request, worktree_path)
    leases = state.setdefault("worker_worktrees", {}).setdefault("leases", {})
    previous_lease = leases.get(workspace_task_id)
    seed_metadata = _seed_file_records(
        worktree_path,
        materialized_context_files,
        request.metadata.get("materialized_source_manifest", []),
        previous_lease.get("materialized_file_metadata") if isinstance(previous_lease, dict) else None,
        protected_paths,
    )
    leases[workspace_task_id] = {
        "task_id": request.task_id,
        "workspace_task_id": workspace_task_id,
        "branch": branch,
        "path": str(worktree_path),
        "status_root": str(fleet_root),
        "repo_root_source": target.repo_root_source,
        "repository_id": repository_id,
        "base_ref": base.remote_ref,
        "base_sha": base.sha,
        "base_relation": base_relation,
        "last_queue_event_id": queue_event_id,
        "last_target_agent": target_agent,
        "last_used_at": utc_now(),
        LEASE_ALLOCATION_ID_FIELD: allocation_id,
        "materialized_context_files": materialized_context_files,
        "materialized_file_metadata": seed_metadata,
        "materialized_source_manifest": request.metadata.get("materialized_source_manifest", []),
        "source_manifest": request.metadata.get("source_manifest", []),
    }
    if registration_identity is not None:
        leases[workspace_task_id][LEASE_REGISTRATION_IDENTITY_FIELD] = dict(registration_identity)
    if protected_paths:
        leases[workspace_task_id]["protected_paths"] = list(protected_paths)
    if frozen_base is not None:
        leases[workspace_task_id]["frozen_evidence_base_sha"] = frozen_base
    record_workspace_launch_head(state, request)
    write_activity_log(
        config,
        {
            "type": "worker_worktree_reused" if reused else "worker_worktree_allocated",
            "task_id": request.task_id,
            "workspace_task_id": workspace_task_id,
            "target_agent": target_agent,
            "queue_event_id": queue_event_id,
            "workspace_branch": branch,
            "workspace_path": str(worktree_path),
            "status_root": str(fleet_root),
            "repository_id": repository_id,
            "base_ref": base.remote_ref,
            "base_sha": base.sha,
            "base_relation": base_relation,
        },
    )
    return True, None

@_entrypoint
def worker_worktree_housekeeping_settings(config: dict[str, Any]) -> dict[str, Any]:
    raw = config.get("worker_worktree_housekeeping")
    settings = raw if isinstance(raw, dict) else {}
    return {
        "enabled": bool(settings.get("enabled", True)),
        "tick_interval_seconds": int(settings.get("tick_interval_seconds", 600) or 0),
        "max_removals_per_tick": int(settings.get("max_removals_per_tick", 5)),
        # How long a fully-refused reclaim may stay quiet before it is logged
        # again. Only rate-limits the repeat: a change in the refusal mix still
        # logs immediately.
        "stall_log_interval_seconds": int(settings.get("stall_log_interval_seconds", 3600) or 0),
        # A settled task's worktree is reclaimable whether or not its branch
        # merged. Commits and refs live in the repository, not in the checkout,
        # so removing a clean worktree destroys nothing the branch does not
        # already hold. Requiring a merge kept 17 of 68 worktrees on the live
        # host forever: their tasks were done, their branches never landed, and
        # no later event could ever make them mergeable.
        "reclaim_settled_unmerged": bool(settings.get("reclaim_settled_unmerged", True)),
        # Signal init-reparented holders inside a settled task's worktree.
        # Without this the pruner can name an orphan-pinned worktree but never
        # act on it, which is how 28 pgserver instances -- the oldest twelve
        # days old -- kept their worktrees pinned indefinitely.
        "reap_orphan_holders": bool(settings.get("reap_orphan_holders", True)),
    }


# `superseded` and `cancelled` are settled for reclaim purposes even though no
# deliverable came out of them: the task will not be worked again, so nothing
# will ever return to its worktree.
_SETTLED_TASK_STATUSES = frozenset({"archived", "cancelled", "closed", "done", "superseded"})


@_entrypoint
def _worktree_task_id(worktree_path: Path) -> str:
    """The task id a managed worktree directory name encodes.

    Lease renewal appends `.lease_<ts>_<hex>`, and it appends again on each
    subsequent renewal, so `odp-x-001.lease_A.lease_B` names one task rather
    than three. Everything from the first marker on is provenance, not
    identity.
    """
    base = worktree_path.name.split(".lease_", 1)[0]
    return base.strip().upper()


@_entrypoint
def _worktree_protection_record(config: dict[str, Any], task_id: str) -> dict[str, Any] | None:
    """The record naming what a worktree's task protected; None only if none exists.

    The ordinary readers answer alike for "no such record" and for a record they
    could not use: `load_status` folds a blank or wrong-shaped board into `{}`,
    `canonical_task_record` swallows every read failure, and `load_archived_task`
    returns None for a wrong-shaped envelope. Deciding what may be read needs the
    difference, so anything short of a readable board and an archive file that
    is really not there raises, and the caller refuses the worktree.
    """
    status = load_status(config)
    tasks_path = (config.get("schema") or {}).get("tasks_path", "tasks")
    if not isinstance(status.get(tasks_path), list):
        raise ValueError(f"task board has no usable {tasks_path} list")
    record = task_index_from_status(config, status).get(task_id)
    if record:
        return record
    try:
        record = load_archived_task(task_id)
    except FileNotFoundError:
        record = None
    if not record:
        try:
            # lstat: a dangling link is an entry the loader could not use, not absence.
            archive_task_path(task_id).lstat()
        except FileNotFoundError:
            return None
        raise ValueError(f"archive for {task_id} exists but holds no usable task")
    if str(record.get("id") or "") != task_id:
        raise ValueError(f"archive for {task_id} holds the task {record.get('id')!r}")
    return record


@_entrypoint
def _task_board_settlement_index(config: dict[str, Any]) -> dict[str, str]:
    """Map every task the board still carries to `settled` or `active`.

    Read once per tick rather than once per worktree: the board is a single
    file and a 68-worktree scan would otherwise open it 68 times.
    """
    from common import load_status

    index: dict[str, str] = {}
    try:
        tasks = load_status(config).get("tasks", []) or []
    except (OSError, ValueError):
        return index
    for task in tasks:
        if not isinstance(task, dict):
            continue
        task_id = str(task.get("id") or "").strip().upper()
        if not task_id:
            continue
        status = str(task.get("status") or "").strip().lower()
        index[task_id] = "settled" if status in _SETTLED_TASK_STATUSES else "active"
    return index


@_entrypoint
def _task_settlement(config: dict[str, Any], task_id: str, board_index: dict[str, str]) -> str:
    """`settled`, `active`, or `unknown` for the task owning a worktree.

    `unknown` is deliberately not folded into `settled`. A directory whose name
    matches no task on the board and none in the archive is one this function
    cannot explain, and deciding removal from an absence of evidence is how a
    reclaimer eats work nobody showed it. Such a worktree keeps the old
    merged-branch requirement and is reclaimed only on the original terms.
    """
    if not task_id:
        return "unknown"
    on_board = board_index.get(task_id)
    if on_board is not None:
        return on_board
    # Not on the board. `done` archives a task and drops it from the board in
    # one step, so the archive -- not the board's silence -- is what proves
    # settlement.
    from common import delivery_status_root, load_json

    try:
        archive_file = delivery_status_root(config) / "ai-task-archive" / "tasks" / f"{task_id}.json"
        if not archive_file.exists():
            return "unknown"
        snapshot = load_json(archive_file, default=None)
    except (OSError, ValueError):
        return "unknown"
    if not isinstance(snapshot, dict):
        return "unknown"
    task = snapshot.get("task")
    if not isinstance(task, dict):
        return "unknown"
    # The archive envelope is evidence of a terminal task only when both
    # copies of lifecycle state agree.  A parseable JSON object with a `task`
    # dict is not enough: a partially written, hand-shaped, or nonterminal
    # snapshot must not turn a worktree into a deletion candidate.
    terminal_status = str(snapshot.get("terminal_status") or "").strip().lower()
    task_status = str(task.get("status") or "").strip().lower()
    if terminal_status in _SETTLED_TASK_STATUSES and terminal_status == task_status:
        return "settled"
    return "unknown"


@_entrypoint
def _signal_orphan_holders(bucket: dict[str, Any], worktree_path: Path, pids: list[int]) -> str:
    """Ask this worktree's orphaned holders to exit; escalate on the next tick.

    Two ticks, never one. `SIGTERM` reaches a pgserver as a *smart* shutdown --
    it waits for clients that, the worker being gone, will never disconnect --
    so the honest choices are to block the supervisor loop waiting for a death
    that may not come, or to signal now and check later. This does the latter:
    the removal itself is not attempted here at all. Once the holders are gone
    the worktree stops appearing in `live_paths` and a later tick reclaims it
    through the ordinary path, with every other guard still applied.

    Returns what this tick did, for the scan report.
    """
    import signal

    reaps = bucket.setdefault("orphan_reaps", {})
    key = str(worktree_path)
    record = reaps.get(key) if isinstance(reaps.get(key), dict) else None
    escalate = bool(record and record.get("signalled_at"))
    sig = signal.SIGKILL if escalate else signal.SIGTERM
    delivered: list[int] = []
    for pid in pids:
        try:
            os.kill(int(pid), sig)
        except (OSError, ValueError, OverflowError):
            # Already gone, or not ours to signal. Either way this pid is not
            # what keeps the worktree pinned.
            continue
        delivered.append(int(pid))
    if not delivered:
        reaps.pop(key, None)
        return "already_gone"
    reaps[key] = {
        "pids": sorted(delivered),
        "signalled_at": utc_now(),
        "escalated": escalate,
    }
    return "escalated" if escalate else "signalled"


@_entrypoint
def _forget_orphan_reap(bucket: dict[str, Any], worktree_path: Path) -> None:
    """Drop reap bookkeeping for a worktree that no longer needs it."""
    reaps = bucket.get("orphan_reaps")
    if isinstance(reaps, dict):
        reaps.pop(str(worktree_path), None)


@_entrypoint
def _scan_process_paths_in_root(base_root: Path) -> set[Path]:
    """Return resolved paths under base_root mentioned in any live process cmdline."""
    base_str = str(base_root)
    referenced: set[Path] = set()
    try:
        entries = list(Path("/proc").iterdir())
    except OSError:
        return referenced
    self_pid = os.getpid()
    for entry in entries:
        name = entry.name
        if not name.isdigit():
            continue
        if int(name) == self_pid:
            continue
        try:
            raw = (entry / "cmdline").read_bytes()
        except OSError:
            continue
        if not raw:
            continue
        cmdline = raw.replace(b"\x00", b" ").decode("utf-8", errors="ignore")
        if base_str not in cmdline:
            continue
        for tok in cmdline.split(" "):
            if tok.startswith(base_str):
                try:
                    referenced.add(Path(tok).resolve())
                except OSError:
                    pass
    return referenced

# How many unmanaged worktree paths a single scan reports. The count is exact;
# this only bounds the sample, so one pathological host cannot turn a routine
# status record into an unbounded blob.
_UNMANAGED_SAMPLE_LIMIT = 20


@_entrypoint
def _classify_processes_in_worktree(worktree_path: Path) -> tuple[list[int], int]:
    """Split processes referencing a worktree into (orphan pids, still-parented count).

    "Orphan" here means PPid == 1: the process that started it is gone and init
    adopted it. That is the judgment that makes reaping safe, and it is the one
    that survives a child which called `setsid()`.

    Process groups cannot answer this. The pgserver instances that kept
    worktrees pinned on this host each ran as their own session leader
    (`pid == pgid == sid`), so they had already escaped any group the worker
    was killed through -- twelve of them outlived their workers by up to three
    days. Reparenting to init is the one signal they could not escape.

    A non-zero second element means something still has a living parent, so the
    worktree is genuinely in use and must not be touched.  A process that
    could not be read (``_scan_processes``) counts there too: it may be one.
    """
    scan = _scan_processes(worktree_path, working_directories=False)
    if scan is None:
        return ([], 1)  # Fail closed: unreadable /proc means "assume in use".
    return (scan.orphans, scan.parented + len(scan.unknown))


class _ProcessScan(NamedTuple):
    """Processes using a checkout, and those that could not be read."""

    orphans: list[int]
    parented: int
    inside: list[int]
    unknown: list[str]


#: What reading a process's ``/proc`` entry raises once the process has exited.
_PROCESS_EXITED = (FileNotFoundError, ProcessLookupError)


def _scan_processes(worktree_path: Path, *, working_directories: bool) -> _ProcessScan | None:
    """Every process naming ``worktree_path`` on its command line (and, asked, working inside it).

    A process whose entries are gone (ENOENT, ESRCH) has exited.  Any other
    error -- EACCES, EPERM or anything else -- reads nothing about it, so it
    is listed as unknown, never taken for a process that uses nothing.  None
    when ``/proc`` itself cannot be listed.
    """
    wt_str = str(worktree_path)

    def references_worktree(cmdline: str) -> bool:
        """True when the path appears as a whole path, not as a prefix.

        A bare `in` test reads a process running in `<path>-old` as a holder of
        `<path>` -- the same prefix collision that made a string-prefix
        managed-root check unsound. Requiring a boundary on both sides keeps
        `--dir=<path>` style arguments matching while rejecting a longer
        sibling name. This only labels a refusal that has already been decided,
        so a miss degrades the diagnosis, never the safety of the skip.
        """
        index = cmdline.find(wt_str)
        while index != -1:
            end = index + len(wt_str)
            before_ok = index == 0 or cmdline[index - 1] in " =:,\"'"
            after_ok = end >= len(cmdline) or cmdline[end] in (" ", os.sep)
            if before_ok and after_ok:
                return True
            index = cmdline.find(wt_str, index + 1)
        return False

    def unreadable(pid: str, error: Exception, what: str) -> str:
        code = errno.errorcode.get(getattr(error, "errno", None) or 0) or type(error).__name__
        return f"pid {pid}: {code} reading its {what}"

    try:
        entries = list(Path("/proc").iterdir())
    except OSError:
        return None
    self_pid = os.getpid()
    scan = _ProcessScan([], 0, [], [])
    parented = 0
    for entry in entries:
        name = entry.name
        if not name.isdigit() or int(name) == self_pid:
            continue
        try:
            raw = (entry / "cmdline").read_bytes()
        except _PROCESS_EXITED:
            continue
        except OSError as error:
            scan.unknown.append(unreadable(name, error, "command line"))
            continue
        cmdline = raw.replace(b"\x00", b" ").decode("utf-8", errors="ignore")
        if raw and references_worktree(cmdline):
            ppid = None
            try:
                for line in (entry / "status").read_text(errors="ignore").splitlines():
                    if line.startswith("PPid:"):
                        ppid = int(line.split()[1])
                        break
            except _PROCESS_EXITED:
                continue
            except (OSError, ValueError, IndexError) as error:
                scan.unknown.append(unreadable(name, error, "status"))  # not evidence of an orphan
                continue
            if ppid == 1:
                scan.orphans.append(int(name))
            else:
                parented += 1
            continue
        if not working_directories:
            continue
        try:
            cwd = Path(os.readlink(entry / "cwd"))
        except _PROCESS_EXITED:
            continue
        except OSError as error:
            scan.unknown.append(unreadable(name, error, "working directory"))
            continue
        if cwd == worktree_path or cwd.is_relative_to(worktree_path):
            scan.inside.append(int(name))
    return scan._replace(parented=parented)


@_entrypoint
def prune_orphan_worktrees(
    config: dict[str, Any],
    state: dict[str, Any],
    *,
    base_cache: dict[str, WorkerBaseResolution | str] | None = None,
) -> bool:
    """Remove finished worker worktrees whose branches are merged and tree is clean."""
    settings = worker_worktree_housekeeping_settings(config)
    if not settings["enabled"]:
        return False

    interval = settings["tick_interval_seconds"]
    bucket = state.setdefault("worker_worktree_housekeeping", {})
    if interval > 0:
        last_at = bucket.get("last_run_at")
        last_dt = _parse_iso_utc(str(last_at or ""))
        now = datetime.now(UTC)
        if last_dt is not None and (now - last_dt).total_seconds() < interval:
            return False
    bucket["last_run_at"] = utc_now()

    worktree_settings = worker_worktree_settings(config)
    if not worktree_settings.get("root_configured", False):
        return False
    base_root = _worker_worktree_base_root(config, worktree_settings)
    if not base_root.exists():
        return False

    # Only a worker that can still USE its workspace holds a claim on it.
    #
    # This used to claim for every record in state["workers"] regardless of
    # status, so a `completed` or `failed` worker kept its worktree reserved for
    # as long as its record survived -- which is until `max_worker_history`
    # (200) evicts it. Observed on a live host: 200 worker records, 142
    # completed / 45 failed / 12 superseded, and every single reclaimable
    # worktree held by one of them. The pruner ran on schedule and removed
    # nothing.
    #
    # `test_skips_worktree_claimed_by_active_worker` already names the intended
    # rule; its fixture just never set a status, so it could not tell the two
    # readings apart. Dropping a finished worker's claim is safe because the
    # guards that follow are the ones carrying the real risk: an unmerged branch
    # or detached HEAD, a dirty tree, and a live process are all still refused.
    claimed_paths: set[Path] = set()
    for worker in state.get("workers", {}).values():
        if str(worker.get("status") or "").strip().lower() not in ACTIVE_WORKER_STATUSES:
            continue
        wp = worker.get("workspace_path")
        if not wp:
            continue
        try:
            claimed_paths.add(Path(str(wp)).resolve())
        except OSError:
            continue

    live_paths = _scan_process_paths_in_root(base_root)
    # Read once per tick. Which task owns a worktree is what separates "this
    # branch has not landed yet" from "this branch will never land", and only
    # the board and the archive know that; git cannot tell them apart.
    board_index = _task_board_settlement_index(config)

    max_removals = max(0, settings["max_removals_per_tick"])
    removed: list[str] = []
    # Every guard below ends in a bare `continue`, and the only log this
    # function ever wrote was the success one. "Examined 69 worktrees and
    # refused all 69" and "there was nothing to examine" were therefore the
    # same silence, which is how a pruner that had never reclaimed a single
    # worktree kept looking healthy while the host filled to 99%. Counting the
    # refusals costs nothing and is the difference between a stalled reclaim
    # being visible and being invisible.
    examined = 0
    skipped: dict[str, int] = {}
    repos_skipped: dict[str, int] = {}
    # A configured cap of 0 means "reclaim nothing this tick", which is the
    # capped state before the scan even starts.
    capped = max_removals <= 0
    orphan_reports: list[tuple[str, list[int]]] = []
    reaped: dict[str, int] = {}
    settled_unmerged = 0
    unmanaged = 0
    unmanaged_paths: list[str] = []
    # Pruning has the same authority boundary as leasing: each distinct local
    # checkout contributes its registry default branch and freshly fetched
    # immutable remote SHA.  Never use a developer's local dev/master/main as
    # evidence that task work is merged.
    from multi_repo_registry import iter_local_repositories

    active_base_cache = base_cache if base_cache is not None else {}
    for repo in iter_local_repositories(config):
        repo_root = repo.get("resolved_local_path")
        repo_id = str(repo.get("id") or "").strip()
        default_branch = str(repo.get("default_branch") or "").strip()
        if not isinstance(repo_root, Path) or not repo_id:
            repos_skipped["unusable"] = repos_skipped.get("unusable", 0) + 1
            continue
        base_refs: list[str] = []
        merged_branches: set[str] = set()
        # `max_removals_per_tick` bounds destruction, not accounting. Reaching
        # it used to `break` out of both loops, which stopped the counters
        # dead: a capped tick would report "3 unmanaged" on a host with 68 and
        # call the number exact. That is the same under-reporting this function
        # exists to remove, so the scan now runs to the end and only the
        # expensive work stops -- no base resolution (a network fetch), no
        # per-worktree git status, and above all no further removal.
        if not capped:
            base, _base_error = resolve_worker_base(
                repo_root,
                repository_id=repo_id,
                default_branch=default_branch,
                base_cache=active_base_cache,
                network_timeout_seconds=float(worktree_settings["git_network_timeout_seconds"]),
            )
            if base is None:
                # Counted separately from the per-worktree refusals. A repo
                # whose base will not resolve is skipped whole, and folding
                # that into the worktree tally reads as "4 of the 68 examined
                # worktrees" when it actually means "4 repos, contributing an
                # unknown number of worktrees, were never examined at all".
                repos_skipped["base_unresolved"] = repos_skipped.get("base_unresolved", 0) + 1
                continue
            base_refs = [base.sha]
            merged_proc = subprocess.run(
                ["git", "branch", "--merged", base.sha, "--list", "task/*"],
                cwd=repo_root,
                capture_output=True,
                text=True,
                check=False,
            )
            if merged_proc.returncode == 0:
                for line in merged_proc.stdout.splitlines():
                    name = line.strip().lstrip("*").strip()
                    if name:
                        merged_branches.add(name)

        for record in _git_worktree_records(repo_root):
            wt_value = record.get("worktree")
            if not wt_value:
                continue
            try:
                wt_path = Path(wt_value).resolve()
            except (OSError, ValueError):
                # Unresolvable, so it can be placed neither inside nor outside
                # the managed root. Counted as an examined refusal rather than
                # as foreign: attributing an unreadable record to the side this
                # function does not own would quietly shrink the denominator in
                # "reclaimed 0 of N".
                examined += 1
                skipped["path_unresolvable"] = skipped.get("path_unresolvable", 0) + 1
                continue
            if not wt_path.is_relative_to(base_root):
                # Registered in this repository, but outside the root this
                # function manages -- someone ran `git worktree add` somewhere
                # else. Reclaiming it is not this function's call: it did not
                # create it and cannot know who is using it.
                #
                # Staying silent about it was still wrong. On the host that
                # prompted this work, 68 of 178 registered worktrees sat
                # outside the managed root and held 8.3G, and because this
                # branch skipped before any counter, they were invisible to
                # every reclaim report -- not even counted as refused. Naming
                # them is what lets an operator find space the pruner is not
                # allowed to take.
                #
                # Membership is decided on the RESOLVED path, by path
                # components. A `str.startswith` test on the raw record got
                # this wrong in both directions: it claimed a sibling root
                # named `<root>-archive` as managed, and it accepted a symlink
                # under the root whose target lives somewhere else entirely.
                # Both end with the pruner deciding removal for a directory it
                # does not own.
                unmanaged += 1
                if len(unmanaged_paths) < _UNMANAGED_SAMPLE_LIMIT:
                    unmanaged_paths.append(wt_value)
                continue
            # Only worktrees under the managed root are this function's
            # business, so `examined` counts from here: anything earlier is a
            # foreign checkout, not a reclaim candidate we declined.
            examined += 1
            if _RETAINED_MARK in wt_path.name:
                # The checkout a drift rebuild replaced. It is kept for a
                # person to look at; settled, clean and merged say nothing
                # about whether anyone did.
                skipped["retained_after_rebuild"] = skipped.get("retained_after_rebuild", 0) + 1
                continue
            if capped:
                # Still counted, deliberately not evaluated: this tick has
                # spent its removal budget, and saying so is more useful than
                # a truncated scan that looks like a complete one.
                skipped["deferred_removal_cap"] = skipped.get("deferred_removal_cap", 0) + 1
                continue
            if wt_path in claimed_paths:
                skipped["claimed_by_active_worker"] = skipped.get("claimed_by_active_worker", 0) + 1
                continue
            if any(live.is_relative_to(wt_path) or wt_path.is_relative_to(live) for live in live_paths):
                # No ACTIVE worker claims this worktree, yet something inside is
                # still running. Two very different situations look identical
                # here, and conflating them is why twelve test databases
                # outlived their workers by up to three days while the pruner
                # reported a uniform "busy": either a real tenant is at work, or
                # a settled worker leaked a child that now pins the worktree
                # forever. Reparenting to init (PPid == 1) tells them apart.
                orphan_pids, still_parented = _classify_processes_in_worktree(wt_path)
                if orphan_pids and not still_parented:
                    skipped["live_process_orphaned"] = skipped.get("live_process_orphaned", 0) + 1
                    orphan_reports.append((str(wt_path), sorted(orphan_pids)))
                    # Naming an orphan-pinned worktree was the whole of the
                    # previous behaviour, and a report nobody acts on leaves
                    # the space pinned just as firmly. Only a settled task's
                    # holders are signalled: while the task can still be worked
                    # its processes are somebody's working state, however
                    # detached from a parent they look.
                    if settings["reap_orphan_holders"] and (
                        _task_settlement(config, _worktree_task_id(wt_path), board_index) == "settled"
                    ):
                        outcome = _signal_orphan_holders(bucket, wt_path, sorted(orphan_pids))
                        reaped[outcome] = reaped.get(outcome, 0) + 1
                else:
                    skipped["live_process"] = skipped.get("live_process", 0) + 1
                    # A real tenant moved in. Any reap streak recorded against
                    # this path describes holders that are no longer the reason
                    # it is busy.
                    _forget_orphan_reap(bucket, wt_path)
                continue
            # Merge state answers "is this work safe to discard". For a task
            # that can still be worked it is the right question. For a settled
            # one it is unanswerable in the only direction that matters: the
            # task is finished, so no future event will ever merge the branch,
            # and the worktree it left behind would be refused on the same
            # ground forever. What the merge check actually protects -- the
            # commits -- lives in the repository and survives the checkout's
            # removal either way; the branch ref is not touched here.
            settlement = _task_settlement(config, _worktree_task_id(wt_path), board_index)
            reclaim_unmerged = settings["reclaim_settled_unmerged"] and settlement == "settled"
            branch = _worktree_record_branch(record)
            unmerged = False
            if branch:
                if branch not in merged_branches:
                    if not reclaim_unmerged:
                        skipped["branch_not_merged"] = skipped.get("branch_not_merged", 0) + 1
                        continue
                    unmerged = True
            elif not _detached_head_is_merged(repo_root, wt_path, base_refs):
                # A detached HEAD has no branch ref whose commits remain
                # reachable after the checkout is removed.  Settlement can
                # waive the named-branch merge requirement, but it cannot
                # waive this ancestry proof: the detached commit may be
                # reachable only through the worktree metadata itself.
                skipped["detached_head_not_merged"] = skipped.get("detached_head_not_merged", 0) + 1
                continue
            # Both the status below and `git worktree remove` read the checkout.
            # A settled task is usually archived, and its lease is what the
            # dispatch recorded.
            wt_task_id = _worktree_task_id(wt_path)
            try:
                protection_record = _worktree_protection_record(config, wt_task_id)
                lease = ((state.get("worker_worktrees") or {}).get("leases") or {}).get(wt_task_id)
                frozen_base = frozen_task_base(protection_record) or frozen_task_base(lease)
                protected_refusal = _protected_commit_refusal(
                    wt_path,
                    "HEAD",
                    _recorded_protected_paths(
                        protection_record, lease,
                    ),
                    worktree_path=wt_path,
                    check_index=True,
                    frozen_base=frozen_base,
                )
            except (ProtectedPathPolicyError, OSError, ValueError, AttributeError, TypeError) as error:
                # What the task protected cannot be told, so neither can what may be read.
                protected_refusal = str(error) or type(error).__name__
            if protected_refusal:
                skipped["protected_metadata_refused"] = skipped.get("protected_metadata_refused", 0) + 1
                continue
            with _without_optional_git_locks():
                status_proc = subprocess.run(
                    ["git", "-C", str(wt_path), "status", "--porcelain"],
                    capture_output=True,
                    text=True,
                    check=False,
                )
            if status_proc.returncode != 0:
                skipped["status_query_failed"] = skipped.get("status_query_failed", 0) + 1
                continue
            if status_proc.stdout.strip():
                skipped["dirty"] = skipped.get("dirty", 0) + 1
                continue
            remove_proc = subprocess.run(
                ["git", "-C", str(repo_root), "worktree", "remove", str(wt_path)],
                capture_output=True,
                text=True,
                check=False,
            )
            if remove_proc.returncode == 0:
                removed.append(str(wt_path))
                _forget_orphan_reap(bucket, wt_path)
                if unmerged:
                    # Reclaimed on the settled-task rule alone. Reported
                    # separately so that relaxing the merge requirement stays
                    # auditable rather than disappearing into the total.
                    settled_unmerged += 1
                if len(removed) >= max_removals:
                    capped = True
            else:
                skipped["remove_failed"] = skipped.get("remove_failed", 0) + 1

    # Durable per-tick reclaim accounting. This is cheap, it overwrites rather
    # than accumulates, and it is what makes "the pruner is running but
    # reclaiming nothing" a readable state instead of an inferred one.
    bucket["last_scan"] = {
        "at": bucket["last_run_at"],
        "examined": examined,
        "removed": len(removed),
        "skipped": dict(sorted(skipped.items())),
        # Repository-level refusals, and only for repositories this tick
        # actually evaluated for removal. Once the removal budget is spent no
        # base is resolved, so a repo scanned after that point contributes its
        # worktrees to the counts above without ever reaching a verdict here.
        "repos_skipped": dict(sorted(repos_skipped.items())),
        # The tick spent its `max_removals_per_tick` budget. Counting continues
        # past this point, so `examined` and `unmanaged` stay exact; what a
        # capped tick does not carry is a removal verdict for every worktree it
        # counted -- those sit in `skipped.deferred_removal_cap`.
        "capped_at_max_removals": capped,
        # Registered worktrees living outside the managed root, which this
        # function may not reclaim. NOT a garbage count: the main checkout and
        # every live supervisor runtime legitimately appear here. It answers
        # "what else does this repository have on the same disk that reclaim
        # will never touch", which on the live host was 8.3G of abandoned
        # scratch checkouts sitting alongside those legitimate ones. The sample
        # is capped; `unmanaged` is the true count.
        "unmanaged": unmanaged,
        "unmanaged_sample": list(unmanaged_paths),
        # Worktrees held only by init-reparented leftovers. Unlike the other
        # refusals this one is actionable without waiting for anybody: the
        # owning worker is already gone, so these pids and paths are what an
        # operator needs to reclaim the space.
        "orphaned_worktrees": [
            {"path": path, "pids": pids} for path, pids in orphan_reports
        ],
        # What this tick did about those orphans, keyed by outcome:
        # `signalled` (SIGTERM sent), `escalated` (SIGKILL, the holder having
        # survived an earlier SIGTERM), `already_gone` (nothing left to
        # signal). Reclaim itself happens on a later tick, once the holders
        # stop appearing in the live-process scan, so a non-empty value here
        # with `removed: 0` is the expected shape rather than another stall.
        "orphan_reaps": dict(sorted(reaped.items())),
        # Of `removed`, how many were reclaimed because their task is settled
        # despite an unmerged branch. Zero means every reclaim this tick would
        # also have passed the old merged-only rule.
        "settled_unmerged_reclaimed": settled_unmerged,
    }

    if removed:
        bucket.pop("stall_since", None)
        bucket.pop("last_stall_log_at", None)
        write_activity_log(
            config,
            {
                "type": "worktree_pruned",
                "message": f"Pruned {len(removed)} orphan worker worktree(s): {', '.join(removed)}",
            },
        )
        return True

    if examined or repos_skipped:
        # Reclaimed nothing. One such tick is ordinary -- every worktree may
        # legitimately be busy. A run of them means reclaim has stopped
        # working, and that is the condition that silently filled this host's
        # disk. Log it on a slow cadence, and again whenever the refusal mix
        # changes, so the signal survives without flooding.
        #
        # `repos_skipped` alone is enough to report: if every repository fails
        # to resolve, `examined` is 0 and this is the only thing that would
        # distinguish a broken pruner from an empty one.
        stall_interval = max(0, settings["stall_log_interval_seconds"])
        signature = ",".join(
            [f"{k}={v}" for k, v in sorted(skipped.items())]
            + [f"repo:{k}={v}" for k, v in sorted(repos_skipped.items())]
        )
        bucket.setdefault("stall_since", bucket["last_run_at"])
        last_logged_at = _parse_iso_utc(str(bucket.get("last_stall_log_at") or ""))
        elapsed_ok = True
        if last_logged_at is not None and stall_interval > 0:
            elapsed_ok = (datetime.now(UTC) - last_logged_at).total_seconds() >= stall_interval
        if elapsed_ok or bucket.get("last_stall_signature") != signature:
            bucket["last_stall_log_at"] = bucket["last_run_at"]
            bucket["last_stall_signature"] = signature
            try:
                write_activity_log(
                    config,
                    {
                        "type": "worktree_prune_stalled",
                        "message": (
                            f"Reclaimed 0 of {examined} candidate worktree(s) since "
                            f"{bucket.get('stall_since')}; refusals: {signature or 'none'}"
                        ),
                        "examined": examined,
                        "skipped": dict(sorted(skipped.items())),
                        "repos_skipped": dict(sorted(repos_skipped.items())),
                        "orphaned_worktrees": [
                            {"path": path, "pids": pids} for path, pids in orphan_reports
                        ],
                        "unmanaged": unmanaged,
                    },
                )
            except (KeyError, OSError):
                # This log is diagnostic; `bucket["last_scan"]` above already
                # carries the same counts durably. A caller with no activity-log
                # path configured must still get its reclaim decision, so a
                # missing sink degrades the diagnosis rather than the function.
                pass
        return False

    bucket.pop("stall_since", None)
    return False

class QuarantineOutcome(NamedTuple):
    """Whether dirt was preserved, and -- when it was not -- why not.

    This helper has thirteen distinct ways to decline and used to report all of
    them as a bare ``False``. Every caller could see that preservation had not
    happened and none could see whether that was routine ("the worktree was
    already clean") or a defect ("this worktree is checked out of a repository
    the caller did not expect"). Both of those were the same value, so an
    operator reading the activity log after DPF-SRC-RIS-NLSC-001 blocked five
    times could not tell that quarantine had been misrouted rather than simply
    having nothing to do.

    It stays falsy when it refuses, so ``bool(...)`` callers and the existing
    ``return_value=False`` test doubles keep working unchanged; the reason is
    additive.
    """

    preserved: bool
    reason: str = ""
    detail: str = ""

    def __bool__(self) -> bool:
        return self.preserved


def _quarantine_refused(reason: str, detail: str = "") -> QuarantineOutcome:
    return QuarantineOutcome(False, reason, detail)


@_entrypoint
def preserve_dead_worker_worktree(
    config: dict[str, Any],
    state: dict[str, Any],
    worker: dict[str, Any],
    *,
    task: dict[str, Any] | None = None,
    trigger: str = "worker_death",
) -> QuarantineOutcome:
    """Back up a dead worker's uncommitted work when it is declared dead.

    Preservation used to happen only on the *next* lease attempt for the task,
    which is the one moment it is least likely to run. A worker that dies before
    committing leaves no remote branch; the fail-closed refresh policy then
    refuses the lease because the branch is missing from the remote -- so the
    only worker that could have committed the work is the one refused entry, and
    the quarantine that would have saved it sits behind that same refusal. Four
    to five occurrences cost 4459+ lines that had to be recovered by hand.

    Death is the correct moment: the process is gone, nothing is writing to the
    worktree, and the dirt is still on disk. Running here makes the later lease
    attempt a redundancy rather than the only chance.

    This deliberately does NOT clean the worktree. The backup is a copy, and the
    worktree's dirtiness is what keeps the worktree pruner from reclaiming it
    before anyone has looked at what was lost. Preserve, then leave it alone.

    Returns the `QuarantineOutcome` so the caller can log why nothing was saved;
    it never raises, because a worker being settled must not be blocked by a
    failure to back up its scratch space.
    """
    workspace_path = str(worker.get("workspace_path") or "")
    task_id = str(worker.get("task_id") or "")
    if not workspace_path:
        return _quarantine_refused("worker_had_no_workspace")
    try:
        record = task if task is not None else canonical_task_record(config, task_id)
        repo_root, _repo_source = worker_task_repo_root(config, record)
        frozen_base = frozen_task_base(record)
        outcome = _quarantine_and_preserve_dirty_worktree(
            config,
            state,
            workspace_path,
            task_id,
            expected_branch=worker_task_branch(config, task_id, record),
            # The dying worker's own record is still in `state` with an active
            # status. Naming its run id is what stops the helper mistaking it
            # for a live owner and refusing to touch its own worktree.
            run_id=str(worker.get("run_id") or "") or None,
            trigger=trigger,
            owning_repo_root=repo_root,
            protected_paths=_worker_recorded_protected_paths(worker, record),
            **({"frozen_base": frozen_base} if frozen_base is not None else {}),
        )
    except Exception as error:  # pragma: no cover - settlement must not be blocked
        return _quarantine_refused("preserve_raised", str(error))

    write_activity_log(
        config,
        {
            "type": "worker_death_worktree_preserved" if outcome else "worker_death_worktree_not_preserved",
            "task_id": task_id,
            "worker_run_id": worker.get("run_id"),
            "provider": worker.get("provider"),
            "trigger": trigger,
            "workspace_path": workspace_path,
            "reason": getattr(outcome, "reason", ""),
            "detail": getattr(outcome, "detail", ""),
            "message": (
                f"Preserved uncommitted work for {task_id or 'unknown task'} when its worker was declared dead."
                if outcome
                else (
                    f"No uncommitted work preserved for {task_id or 'unknown task'} at worker death: "
                    f"{getattr(outcome, 'reason', '') or 'unspecified'}."
                )
            ),
        },
    )
    if outcome and _dead_owner_continuation_eligible(config, worker, record):
        handoff_seal = seal_worker_handoff(config, state, worker, record)
        if handoff_seal.reason == "git_operation_in_progress":
            merge_snapshot = _interrupted_merge_snapshot(Path(workspace_path))
            if merge_snapshot is not None:
                # The merge fingerprint hashes dirty and conflicted bytes, so a
                # protected task never records a merge continuation.
                try:
                    merge_protected = _worker_recorded_protected_paths(worker, record)
                except ProtectedPathPolicyError:
                    merge_protected = None
                merge_fingerprint = None
                if merge_protected == ():
                    with _without_optional_git_locks():
                        inspection = inspect_worktree(Path(workspace_path), materialized_paths=_worker_materialized_context_paths(state, worker))
                    merge_fingerprint = _interrupted_merge_fingerprint(merge_snapshot, Path(workspace_path), inspection)
                # None means the exact working-file state could not be read
                # (git status failed, or a nested repository is unreadable).
                # Keep the plain refusal: a seal that cannot be verified later
                # must not be recorded as a continuation.
                if merge_fingerprint is not None:
                    handoff_seal = WorkerHandoffSeal(
                        False, "interrupted_merge", "Resume the preserved interrupted merge in this same checkout",
                        _git_commit_oid(Path(workspace_path), "HEAD"),
                        merge_fingerprint,
                    )
        if (
            not handoff_seal.accepted
            and handoff_seal.reason in {"owner_dirty", "interrupted_merge"}
            and handoff_seal.head_sha
            and handoff_seal.dirt_fingerprint
        ):
            record_unsealed_worker_handoff(
                config,
                state,
                worker,
                record,
                handoff_seal,
            )
    return outcome


@_entrypoint
def _quarantine_and_preserve_dirty_worktree(
    config: dict[str, Any],
    state: dict[str, Any],
    worktree_path: Path | str | None,
    task_id: str | None,
    *,
    expected_branch: str | None = None,
    run_id: str | None = None,
    trigger: str = "",
    owning_repo_root: Path | str | None = None,
    protected_paths: Iterable[str] = (),
    frozen_base: str | None = None,
) -> QuarantineOutcome:
    """Quarantine and preserve dirty worktree state as an immutable backup without destructive reset/clean/stash or modifying the worktree.

    Returns a falsy `QuarantineOutcome` carrying the reason it declined, or a
    truthy one iff it inventoried tracked/staged/untracked dirt, wrote verified immutable
    backup to `.orchestrator/worktree-dirt-backups/`, leaving the original worktree wholly untouched.
    """
    if worktree_path is None:
        return _quarantine_refused("no_worktree_path")
    # Two different roots doing two different jobs, conflated until 2026-08-20.
    #
    # `fleet_root` owns the backup directory: the orchestrator's state lives in
    # the Pantheon checkout no matter whose code is being preserved.
    #
    # `repo_root` is the repository this worktree is supposed to belong to, and
    # it is what the git-identity check below compares against. Deriving it from
    # the status file made it Pantheon for every task, so a worktree in a
    # sibling repository compared two different repositories, failed the check
    # and returned False -- silently, every time. That disabled quarantine for
    # every oday-data-platform task, which is where the DPF work lives:
    # DPF-SRC-RIS-NLSC-001 and DPF-SRC-OSM-TDX-001 each blocked five times with
    # `skipped_dirty_worktree` and escalated, with no backup ever written,
    # because the recovery that exists for exactly that status could not run.
    fleet_root = config_path(config, "status_file").parents[0].resolve()
    try:
        repo_root = Path(owning_repo_root).expanduser().resolve() if owning_repo_root else fleet_root
    except (OSError, TypeError, ValueError):
        repo_root = fleet_root
    try:
        worktree_path = Path(worktree_path).expanduser().resolve()
    except (OSError, TypeError, ValueError):
        return _quarantine_refused("unreadable_worktree_path")
    if worktree_path == repo_root or not (worktree_path / ".git").exists():
        return _quarantine_refused("not_a_worktree")

    protected = normalize_protected_paths(list(protected_paths or ()))
    if any(git_metadata_source_refusal(place, protected_paths=protected) for place in (worktree_path, repo_root)):
        return _quarantine_refused("unreadable_git_metadata")
    wt_git_rc, wt_git_dir = _git_output(worktree_path, "rev-parse", "--git-dir")
    repo_git_rc, repo_git_dir = _git_output(repo_root, "rev-parse", "--git-dir")
    try:
        # Both sides must name a readable Git directory of their own.
        for base, git_dir in ((worktree_path, wt_git_dir), (repo_root, repo_git_dir)):
            (base / git_dir).resolve()
    except (OSError, RuntimeError, ValueError):
        return _quarantine_refused("unreadable_git_metadata")
    # Repository identity is the shared rule (exact top level, same resolved
    # Git common directory); unanswerable metadata refuses.
    if (
        wt_git_rc != 0
        or repo_git_rc != 0
        or not wt_git_dir
        or not repo_git_dir
        or not shares_git_common_dir(repo_root, worktree_path, protected_paths=protected)
    ):
        return _quarantine_refused("worktree_belongs_to_another_repository")

    branch_rc, current_branch = _git_output(worktree_path, "symbolic-ref", "--quiet", "--short", "HEAD")
    if branch_rc != 0 or not current_branch:
        return _quarantine_refused("detached_head")
    if expected_branch and current_branch != expected_branch:
        return _quarantine_refused("branch_mismatch")
    # The inventory below runs status, then hashes and copies what it lists.
    protected_refusal = _protected_commit_refusal(
        worktree_path,
        "HEAD",
        protected,
        worktree_path=worktree_path,
        check_index=True,
        frozen_base=frozen_base,
    )
    if protected_refusal:
        return _quarantine_refused("protected_metadata_refused", protected_refusal)
    merge_snapshot = None
    if _git_operation_in_progress(worktree_path):
        merge_snapshot = _interrupted_merge_snapshot(worktree_path)
        if merge_snapshot is None:
            return _quarantine_refused("git_operation_in_progress")

    local_head = _git_commit_oid(worktree_path, "HEAD")
    if not local_head:
        return _quarantine_refused("no_local_head")

    active_statuses = active_worker_statuses(config)
    for other in state.get("workers", {}).values():
        if not isinstance(other, dict):
            continue
        other_status = str(other.get("status") or "")
        if other_status in active_statuses:
            other_run_id = str(other.get("run_id") or "")
            if run_id and other_run_id == run_id:
                continue
            other_task_id = str(other.get("task_id") or "")
            other_path = str(other.get("workspace_path") or "")
            if (task_id and other_task_id == task_id) or (other_path and Path(other_path).resolve() == worktree_path):
                return _quarantine_refused("worktree_in_use_by_active_worker")

    with _without_optional_git_locks():
        status_proc = subprocess.run(
            ["git", "status", "--porcelain=v1", "-z", "--untracked-files=all", "--ignore-submodules=none"],
            cwd=worktree_path,
            capture_output=True,
            check=False,
        )
    if status_proc.returncode != 0:
        return _quarantine_refused("status_unreadable")
    if not status_proc.stdout and merge_snapshot is None:
        # A clean worktree is the ordinary case at worker death, not a failure
        # to read it. Folding both into "status_unreadable" made the routine
        # outcome indistinguishable from a real one, and the single time it
        # fired it was read as lost work.
        return _quarantine_refused("worktree_clean")

    raw_entries = [e for e in status_proc.stdout.split(b"\0") if e]
    if not raw_entries and merge_snapshot is None:
        return _quarantine_refused("nothing_to_preserve")

    inventory_files: list[dict[str, Any]] = []
    idx = 0
    while idx < len(raw_entries):
        item = raw_entries[idx]
        code = item[:2].decode("utf-8", errors="replace")
        path_bytes = item[3:] if len(item) > 3 else b""
        idx += 1
        orig_path_bytes = None
        if len(code) >= 2 and (code[0] in ("R", "C") or code[1] in ("R", "C")):
            if idx < len(raw_entries):
                orig_path_bytes = raw_entries[idx]
                idx += 1

        rel_path = os.fsdecode(path_bytes)
        orig_path = os.fsdecode(orig_path_bytes) if orig_path_bytes is not None else None
        if not rel_path:
            continue
        if in_protected_body_domain(rel_path) or (orig_path and in_protected_body_domain(orig_path)):
            # Hashing or backing it up would read the body; it stays where it is.
            return _quarantine_refused("protected_metadata_refused", f"protected body domain dirt: {rel_path}")
        full_p = worktree_path / rel_path

        is_symlink = os.path.islink(full_p) or (hasattr(full_p, "is_symlink") and full_p.is_symlink())
        symlink_target: str | None = None
        sha256_val: str | None = None
        is_file = False
        is_dir = False

        if is_symlink:
            try:
                symlink_target = os.readlink(full_p)
            except OSError:
                if merge_snapshot is not None:
                    return _quarantine_refused("unreadable_file", rel_path)
                symlink_target = None
        else:
            try:
                p_exists = full_p.exists()
            except OSError:
                if merge_snapshot is not None:
                    return _quarantine_refused("unreadable_file", rel_path)
                p_exists = False
            if p_exists:
                try:
                    p_is_file = full_p.is_file()
                except OSError:
                    if merge_snapshot is not None:
                        return _quarantine_refused("unreadable_file", rel_path)
                    p_is_file = False
                if p_is_file:
                    is_file = True
                    try:
                        h = hashlib.sha256()
                        with open(full_p, "rb") as f:
                            while chunk := f.read(65536):
                                h.update(chunk)
                        sha256_val = h.hexdigest()
                    except OSError:
                        if merge_snapshot is not None:
                            return _quarantine_refused("unreadable_file", rel_path)
                        sha256_val = None
                else:
                    try:
                        p_is_dir = full_p.is_dir()
                    except OSError:
                        if merge_snapshot is not None:
                            return _quarantine_refused("unreadable_file", rel_path)
                        p_is_dir = False
                    if p_is_dir:
                        is_dir = True
                        try:
                            if (full_p / ".git").exists():
                                if merge_snapshot is not None:
                                    return _quarantine_refused("nested_repository_not_supported")
                        except OSError:
                            if merge_snapshot is not None:
                                return _quarantine_refused("nested_repository_not_supported")

        inventory_files.append({
            "path": rel_path,
            "orig_path": orig_path,
            "status_code": code,
            "sha256": sha256_val,
            "is_symlink": is_symlink,
            "symlink_target": symlink_target,
            "is_file": is_file,
            "is_dir": is_dir,
        })

    try:
        backup_dir = fleet_root / ".orchestrator" / "worktree-dirt-backups"
        backup_dir.mkdir(parents=True, exist_ok=True)
        now_str = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
        stamp = f"{now_str}_{uuid.uuid4().hex[:8]}"
        task_backup_dir = backup_dir / f"{_task_id_slug(task_id)}-{stamp}"
        task_backup_dir.mkdir(parents=True, exist_ok=False)

        manifest = {
            "task_id": task_id,
            "branch": current_branch,
            "head_sha": local_head,
            "trigger": trigger,
            "run_id": run_id,
            "timestamp": now_str,
            "files": inventory_files,
        }
        manifest_path = task_backup_dir / "manifest.json"
        manifest_path.write_text(json.dumps(manifest, indent=2), encoding="utf-8")

        staged_proc = subprocess.run(["git", "diff", "--cached", "--binary", "--no-textconv", "--no-ext-diff"], cwd=worktree_path, capture_output=True, check=False)
        if staged_proc.returncode != 0:
            raise RuntimeError("failed to capture staged diff")
        (task_backup_dir / "staged.patch").write_bytes(staged_proc.stdout)

        # A worktree diff refreshes the index even without optional locks; only
        # this setting stops it, and the patch comes out the same.
        unstaged_proc = subprocess.run(
            ["git", "-c", "diff.autoRefreshIndex=false", "diff", "--binary", "--no-textconv", "--no-ext-diff"],
            cwd=worktree_path,
            capture_output=True,
            check=False,
        )
        if unstaged_proc.returncode != 0:
            raise RuntimeError("failed to capture unstaged diff")
        (task_backup_dir / "unstaged.patch").write_bytes(unstaged_proc.stdout)

        untracked_base = task_backup_dir / "untracked"
        for file_entry in inventory_files:
            rel_p = file_entry["path"]
            src_path = worktree_path / rel_p
            if file_entry.get("status_code", "").startswith("?") or not src_path.exists():
                if file_entry.get("is_symlink") and file_entry.get("symlink_target"):
                    dst_path = untracked_base / rel_p
                    dst_path.parent.mkdir(parents=True, exist_ok=True)
                    if dst_path.exists() or os.path.islink(dst_path):
                        dst_path.unlink()
                    os.symlink(file_entry["symlink_target"], dst_path)
                elif file_entry.get("is_file") and file_entry.get("sha256"):
                    if src_path.exists() and src_path.is_file():
                        dst_path = untracked_base / rel_p
                        dst_path.parent.mkdir(parents=True, exist_ok=True)
                        shutil.copy2(src_path, dst_path)
                        h_check = hashlib.sha256()
                        with open(dst_path, "rb") as f_chk:
                            while ch := f_chk.read(65536):
                                h_check.update(ch)
                        if h_check.hexdigest() != file_entry["sha256"]:
                            raise RuntimeError(f"backup checksum mismatch for {rel_p}")

        if merge_snapshot is not None:
            merge_dir = task_backup_dir / "git-state"
            merge_dir.mkdir()
            for marker, payload in merge_snapshot.items():
                saved = merge_dir / marker
                saved.write_bytes(payload)
                if saved.read_bytes() != payload:
                    raise RuntimeError(f"merge state backup mismatch for {marker}")
            autostash_oid = _interrupted_merge_autostash_oid(worktree_path, merge_snapshot)
            if autostash_oid is not None:
                # The parked pre-merge work lives in a commit no ref reaches;
                # git gc prunes it once MERGE_AUTOSTASH is gone.  Keep its
                # content as patches so the backup does not depend on the
                # object store surviving.
                for name, base_rev, target_rev in (
                    ("MERGE_AUTOSTASH-worktree.patch", f"{autostash_oid}^1", autostash_oid),
                    ("MERGE_AUTOSTASH-index.patch", f"{autostash_oid}^1", f"{autostash_oid}^2"),
                ):
                    patch_proc = subprocess.run(
                        ["git", "diff", "--binary", "--no-textconv", "--no-ext-diff", base_rev, target_rev],
                        cwd=worktree_path, capture_output=True, check=False,
                    )
                    if patch_proc.returncode != 0:
                        raise RuntimeError(f"failed to capture autostash content ({name})")
                    (merge_dir / name).write_bytes(patch_proc.stdout)
            # Patches cannot reproduce unmerged index entries alone. Preserve
            # actual dirty file bytes too, including conflict resolutions.
            for entry in inventory_files:
                if entry.get("is_file") and entry.get("sha256"):
                    saved = task_backup_dir / "files" / entry["path"]
                    saved.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copy2(worktree_path / entry["path"], saved)
                    if hashlib.sha256(saved.read_bytes()).hexdigest() != entry["sha256"]:
                        raise RuntimeError(f"merge file backup mismatch for {entry['path']}")
                elif entry.get("is_symlink") and entry.get("symlink_target") is not None:
                    saved = task_backup_dir / "files" / entry["path"]
                    saved.parent.mkdir(parents=True, exist_ok=True)
                    if saved.exists() or os.path.islink(saved):
                        saved.unlink()
                    os.symlink(entry["symlink_target"], saved)

        checksums: dict[str, str] = {}
        for b_root, b_dirs, b_files in os.walk(task_backup_dir):
            # os.walk lists a symlink that resolves to a directory under the
            # directory names and does not descend into it; record its target
            # the same way as a file symlink so every preserved link is covered.
            for bd in b_dirs:
                dp = Path(b_root) / bd
                if os.path.islink(dp):
                    rel_dp = dp.relative_to(task_backup_dir).as_posix()
                    checksums[rel_dp] = "symlink:" + hashlib.sha256(os.readlink(dp).encode("utf-8")).hexdigest()
            for bf in b_files:
                if bf == "backup_checksums.sha256":
                    continue
                fp = Path(b_root) / bf
                rel_bp = fp.relative_to(task_backup_dir).as_posix()
                if fp.is_symlink() or os.path.islink(fp):
                    target = os.readlink(fp)
                    checksums[rel_bp] = "symlink:" + hashlib.sha256(target.encode("utf-8")).hexdigest()
                else:
                    h_b = hashlib.sha256()
                    with open(fp, "rb") as f_b:
                        while ch := f_b.read(65536):
                            h_b.update(ch)
                    checksums[rel_bp] = h_b.hexdigest()
        (task_backup_dir / "backup_checksums.sha256").write_text(json.dumps(checksums, indent=2), encoding="utf-8")

    except Exception as exc:
        return _quarantine_refused("backup_write_failed", str(exc))

    write_activity_log(
        config,
        {
            "type": "worker_worktree_preserved",
            "task_id": task_id,
            "run_id": run_id,
            "trigger": trigger,
            "workspace_path": str(worktree_path),
            "backup_dir": str(task_backup_dir),
            "head_sha": local_head,
            "message": (
                f"Quarantined dirty worktree for {task_id} ({trigger or 'cleanup'}); "
                f"backup saved to {task_backup_dir}."
            ),
        },
    )
    return QuarantineOutcome(True, "preserved")
