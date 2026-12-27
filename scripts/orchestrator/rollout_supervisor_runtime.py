#!/usr/bin/env python3
"""Atomically roll the supervisor onto a clean, named, exact ``origin/dev`` worktree.

This is deliberately a deployment primitive rather than another best-effort
runbook.  It never fetches into or edits the runtime the service is currently
using: a fresh worktree is prepared, inspected, then selected by replacing the
stable runtime symlink.  If restarting the service fails, the symlink is put
back and the previous service is restarted.

The watchdog's own policy decides whether a restart may happen at all, so it is
consulted before the healthy service is touched, and its exit status alone
never counts as recovery: only a live supervisor that loaded the selected code
and config does.
"""

from __future__ import annotations

import argparse
import contextlib
import fcntl
import hashlib
import itertools
import json
import os
import re
import shlex
import stat
import subprocess
import sys
import time
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import IO, Any

ORCHESTRATOR_DIR = Path(__file__).resolve().parents[2] / ".orchestrator"
SCRIPTS_DIR = Path(__file__).resolve().parents[1]
for module_dir in (SCRIPTS_DIR, ORCHESTRATOR_DIR):
    if str(module_dir) not in sys.path:
        sys.path.insert(0, str(module_dir))

import common  # noqa: E402
import supervisor_watchdog  # noqa: E402
import supervisor_watchdog_install  # noqa: E402
import worktree_cleanliness  # noqa: E402

BWRAP_PROFILE_ARTIFACT = ".orchestrator/profiles/bwrap"
INSTALLED_BWRAP_PROFILE = Path("/etc/apparmor.d/bwrap")
SUPERVISOR_STOP_GRACE_SECONDS = 20.0
# A watchdog may start the stopped version again before the rollout takes the lock.
SWITCH_LOCK_TIMEOUT_SECONDS = 60.0
SWITCH_LOCK_RETRY_SECONDS = 0.1
# Watchdog runs and status commands are one-shot; one that outlives this is not going to finish.
WATCHDOG_EXIT_TIMEOUT_SECONDS = 60.0
# The watchdog itself, the wrappers that start it or a supervisor, the installed
# cron wrapper around them, and the status writer with its launcher.
ONE_SHOT_SCRIPT_PREFIXES = ("supervisor_watchdog", "run-supervisor", "ai_status.py", "ai-status.sh")
# A shell may also be about to start the supervisor itself. One already running is stopped, not waited for.
PENDING_SCRIPT_PREFIXES = (*ONE_SHOT_SCRIPT_PREFIXES, common.SUPERVISOR_SCRIPT_NAME)
SHELLS = frozenset({"sh", "bash", "dash", "ksh", "zsh"})
SHELL_SCRIPT_READ_LIMIT = 1 << 20
HUMAN_ACTORS = frozenset({"human/ops", "human", "ops"})
# Proof needs one completed loop of the new process, which took 31s on the live
# fleet on 2026-11-06 and grows with the amount of work queued.
LOADED_RUNTIME_PROOF_TIMEOUT_SECONDS = 300.0
# On 2026-12-27 a first loop took 380s, so one that is demonstrably under way
# gets longer. A loop stamps its heartbeat only when it starts, and the watchdog
# takes one for stale after 900s by default: this decides before a scheduled run
# would replace the supervisor.
FIRST_LOOP_TIMEOUT_SECONDS = 840.0
# A loop is under way while the commands it runs keep finishing. One of them may
# take the configured limit for external commands, which is 180s on the live fleet.
FIRST_LOOP_STALL_SECONDS = 240.0
LOADED_RUNTIME_PROOF_POLL_SECONDS = 1.0


def run(args: list[str], *, cwd: Path, check: bool = True) -> str:
    result = subprocess.run(args, cwd=cwd, capture_output=True, text=True, check=False)
    if check and result.returncode:
        detail = result.stderr.strip() or result.stdout.strip() or "command failed"
        raise RuntimeError(f"{' '.join(args)}: {detail}")
    return result.stdout.strip()


def git(repo: Path, *args: str) -> str:
    return run(["git", *args], cwd=repo)


def clean(repo: Path, *, frozen_paths: tuple[str, ...] = ()) -> bool:
    """No tracked change, judged only once no protected body can be read doing so.

    The shared domain proof runs first: status may hash a materialized tracked
    body to compare it, so a checkout holding one is never clean.
    """
    refusal = worktree_cleanliness.protected_body_checkout_refusal(
        repo, frozen_paths=frozen_paths, require_sparse=bool(frozen_paths),
    )
    if refusal:
        print(f"protected_body_refused={repo}: {refusal}", file=sys.stderr)
        return False
    return not git(repo, "status", "--porcelain", "--untracked-files=no")


class SelectionLost(RuntimeError):
    """Someone else selected a runtime since this rollout last read or wrote the link."""


def point_link(link: Path, target: Path) -> common.LinkIdentity:
    """Publish ``link`` where none is, in one step that never replaces one; return what was published."""
    temporary = link.with_name(f".{link.name}.next-{os.getpid()}")
    temporary.unlink(missing_ok=True)
    temporary.symlink_to(target)
    try:
        published = common.link_identity(temporary)
        os.link(temporary, link, follow_symlinks=False)
    except FileExistsError:
        raise SelectionLost(f"{link} was selected by someone else before it could name {target}") from None
    finally:
        temporary.unlink()
    assert published is not None
    return published


def take_link(link: Path, expected: common.LinkIdentity) -> None:
    """Take ``link`` away if it is still ``expected``.

    Comparing first and removing afterwards would remove whatever was selected in
    between. So the link is moved aside, which is one step whatever it names, and
    judged there. Someone else's goes back, unless yet another took its place.
    """
    aside = link.with_name(f".{link.name}.retired-{os.getpid()}")
    try:
        os.rename(link, aside)
    except FileNotFoundError:
        raise SelectionLost(f"{link} was taken away by someone else") from None
    taken = common.link_identity(aside)
    if taken != expected:
        with contextlib.suppress(FileExistsError):
            os.symlink(os.readlink(aside), link)
    aside.unlink()
    if taken != expected:
        raise SelectionLost(f"{link} was changed by someone else while it was being retired")


class SelectionClaim:
    """The runtime selection this rollout read, and the only way it changes it.

    ``rollout_turn`` keeps two rollouts of this version apart. An operator, or a
    rollout of a version without that lock, can still replace the link at any
    moment; the selection is then theirs. Nothing decided on the earlier one may
    be carried out any more: not the stop, not the switch and not the recovery.
    The link itself is compared, not only the runtime it names, so selecting the
    same runtime again counts as a new selection. ``require`` only tells early;
    what keeps a selection made after it is that no change here can hit one.
    """

    def __init__(self, link: Path) -> None:
        self.link = link
        self.seen = common.link_identity(link)
        # The runtime this rollout last made reachable or started itself.
        self.introduced: Path | None = None

    def require(self) -> None:
        found = common.link_identity(self.link)
        if found != self.seen:
            raise SelectionLost(
                f"{self.link} was changed by someone else: this rollout left it at "
                f"{self.seen[2] if self.seen else 'none'}, it now names {found[2] if found else 'none'}"
            )

    def select(self, runtime: Path | None) -> None:
        self.require()
        if self.seen is not None and (runtime is None or self.seen[2] != str(runtime)):
            take_link(self.link, self.seen)
            self.seen = None
        if runtime is not None:
            if self.seen is None:
                self.seen = point_link(self.link, runtime)
            self.introduced = runtime


@dataclass(frozen=True)
class FileSnapshot:
    exists: bool
    content: bytes = b""
    mode: int = 0o755


def snapshot_file(path: Path) -> FileSnapshot:
    if not path.exists():
        return FileSnapshot(exists=False)
    return FileSnapshot(
        exists=True,
        content=path.read_bytes(),
        mode=stat.S_IMODE(path.stat().st_mode),
    )


def replace_file(path: Path, content: bytes, mode: int) -> None:
    temporary = path.with_name(f".{path.name}.next-{os.getpid()}")
    temporary.unlink(missing_ok=True)
    temporary.write_bytes(content)
    temporary.chmod(mode)
    os.replace(temporary, path)


def restore_file(path: Path, snapshot: FileSnapshot) -> None:
    if snapshot.exists:
        replace_file(path, snapshot.content, snapshot.mode)
    else:
        path.unlink(missing_ok=True)


def status_launcher(runtime_link: Path) -> bytes:
    runtime_writer = runtime_link / "scripts" / "ai_status.py"
    return (
        "#!/bin/bash\n"
        "set -euo pipefail\n"
        'status_root="$(cd "$(dirname "$0")/.." && pwd)"\n'
        'export PANTHEON_STATUS_ROOT="${PANTHEON_STATUS_ROOT:-$status_root}"\n'
        f'exec python3 {shlex.quote(str(runtime_writer))} "$@"\n'
    ).encode()


def recorded_protected_paths(status_root: Path) -> tuple[str, ...]:
    """Every protection the canonical board records (restrictive union)."""
    status_file = status_root / "ai-status.json"
    if not status_file.exists():
        return ()
    try:
        status = json.loads(status_file.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise SystemExit(f"canonical status is unreadable; protected-path preflight cannot run: {exc}") from exc
    paths: set[str] = set()
    for task in status.get("tasks", []) or []:
        try:
            paths.update(worktree_cleanliness.task_protected_paths(task))
        except worktree_cleanliness.ProtectedPathPolicyError as exc:
            task_id = task.get("id") if isinstance(task, dict) else None
            raise SystemExit(f"task {task_id} has unusable protected_paths: {exc}") from exc
    return tuple(sorted(paths))


def protected_preflight(source: Path, target_sha: str, protected: tuple[str, ...], installed_profile: Path) -> None:
    """Judge the target from Git metadata before a single file is checked out.

    The reviewed Bubblewrap profile in the target tree is compared with the
    operator-installed one; this never installs or edits host policy.
    """
    if not protected:
        return
    verdict = worktree_cleanliness.inspect_protected_git_metadata(source, target_sha, protected)
    if not verdict.ok:
        raise SystemExit(f"refusing rollout: protected_metadata_refused: {verdict.reason}: {verdict.detail}")
    artifact = subprocess.run(
        ["git", "cat-file", "blob", f"{target_sha}:{BWRAP_PROFILE_ARTIFACT}"],
        cwd=source,
        capture_output=True,
        check=False,
    )
    if artifact.returncode != 0:
        raise SystemExit(f"refusing rollout: target has no reviewed {BWRAP_PROFILE_ARTIFACT} for protected tasks")
    try:
        installed = installed_profile.read_bytes()
    except OSError as exc:
        raise SystemExit(
            f"refusing rollout: protected tasks need the reviewed sandbox profile installed at {installed_profile} ({exc})"
        ) from exc
    if installed != artifact.stdout:
        raise SystemExit(
            f"refusing rollout: installed {installed_profile} differs from reviewed {BWRAP_PROFILE_ARTIFACT}; "
            "the operator must install the reviewed profile first"
        )


def add_runtime_worktree(
    source: Path, target: Path, branch: str, target_sha: str, *, frozen_paths: tuple[str, ...] = (),
) -> None:
    """Register the runtime without a checkout, prove HEAD, exclude the protected
    body domain, then materialize it and prove the domain stayed out."""
    git(source, "worktree", "add", "--no-checkout", "-b", branch, str(target), target_sha)
    if git(target, "symbolic-ref", "--quiet", "HEAD") != f"refs/heads/{branch}" or git(target, "rev-parse", "HEAD") != target_sha:
        raise RuntimeError(f"runtime worktree HEAD is not {branch} at {target_sha}")
    excluded = worktree_cleanliness.install_protected_body_sparse(target, frozen_paths=frozen_paths)
    if excluded:
        raise RuntimeError(f"runtime worktree protected body exclusion failed: {excluded}")
    git(target, "read-tree", "--reset", "-u", target_sha)
    refusal = worktree_cleanliness.protected_body_checkout_refusal(
        target, require_sparse=True, frozen_paths=frozen_paths,
    )
    if refusal:
        raise RuntimeError(f"runtime worktree materialized protected body domain: {refusal}")


def watchdog_env(status_root: Path, config_file: Path) -> dict[str, str]:
    env = os.environ.copy()
    env[common.STATUS_ROOT_ENV_VAR] = str(status_root)
    env[common.LEGACY_STATUS_ROOT_ENV_VAR] = str(status_root)
    env[common.CONFIG_PATH_ENV_VAR] = str(config_file)
    env[common.LEGACY_CONFIG_PATH_ENV_VAR] = str(config_file)
    return env


@dataclass(frozen=True)
class WatchdogContext:
    """The selection, config and policy the watchdog process of this rollout will act on."""

    claim: SelectionClaim
    target: Path
    config_file: Path
    pid_file: Path
    env: dict[str, str]
    config: dict[str, Any]
    settings: dict[str, Any]
    # Every supervisor this rollout had started or relied on: its runtime and restart attempt.
    starts: list[tuple[Path, dict[str, Any]]] = field(default_factory=list)


def load_status_config(status_root: Path, config_file: Path) -> dict[str, Any]:
    """Select config the way ``supervisor_watchdog.main`` will under the same env."""
    saved = os.environ.copy()
    os.environ.clear()
    os.environ.update(watchdog_env(status_root, config_file))
    try:
        authoritative_root = common.authoritative_status_root()
        if authoritative_root is None:
            raise common.ConfigError(f"{status_root} has no .orchestrator/config.json")
        return common.load_config_for_status_root(authoritative_root)
    finally:
        os.environ.clear()
        os.environ.update(saved)


def load_watchdog_context(
    claim: SelectionClaim, target: Path, status_root: Path, config_file: Path, pid_file: Path,
) -> WatchdogContext:
    env = watchdog_env(status_root, config_file)
    config = load_status_config(status_root, config_file)
    settings = supervisor_watchdog.watchdog_settings(config)
    return WatchdogContext(claim, target, config_file, pid_file, env, config, settings)


@contextlib.contextmanager
def watchdog_judging_from(root: Path) -> Iterator[None]:
    """Have the original helpers answer as a watchdog running from ``root`` would.

    They anchor a relative state file and measure the disk under their module's
    ``ROOT``, which here is this operator's checkout rather than any runtime.
    """
    operator_root = supervisor_watchdog.ROOT
    supervisor_watchdog.ROOT = root
    try:
        yield
    finally:
        supervisor_watchdog.ROOT = operator_root


def supervisor_identity_refusal(context: WatchdogContext, runtime: Path | None) -> str | None:
    """Accept only no service at all, or one verified supervisor of ``runtime``.

    The code root, not the status root, is the identity root: a runtime split
    from its canonical state is the normal deployment.  A pid file naming an
    unrelated process while nothing holds the lock is merely stale, and the stop
    path only ever signals verified supervisors.
    """
    pid = supervisor_watchdog.read_pid_file(context.pid_file)
    lock_held = supervisor_watchdog.supervisor_lock_held(context.config)
    running = common.iter_supervisor_pids(runtime) if runtime is not None else []
    if not lock_held and not running:
        return None
    if lock_held and running == [pid]:
        return None
    return f"unverified_supervisor_identity:pid={pid},lock_held={lock_held},running={running}"


def budget_refusal(context: WatchdogContext, now: datetime) -> str | None:
    """What the watchdog state under the current ``ROOT`` would suppress a restart with."""
    config, settings = context.config, context.settings
    # The original loader reads a non-object document as empty, which would pass
    # as an unspent budget.
    path = supervisor_watchdog.watchdog_state_path(config, settings)
    if not isinstance(common.load_json(path, default={}), dict):
        return f"unusable_state:{path}"
    watchdog_state = supervisor_watchdog.load_watchdog_state(config, settings)
    watchdog_state["restart_attempts"] = supervisor_watchdog.trim_restart_attempts(
        watchdog_state["restart_attempts"], now
    )
    return supervisor_watchdog.budget_suppression_reason(watchdog_state, now, settings)


def restart_refusal(context: WatchdogContext, previous_runtime: Path | None) -> str | None:
    """Why the watchdog could not replace the supervisor now, or None.

    ``run_watchdog`` cannot answer this: it reports a healthy supervisor before
    it looks at the budget, and it persists what it decides.  Its policy helpers
    are read here on private copies, so no counter or circuit changes.
    """
    config, settings, target = context.config, context.settings, context.target
    if not settings.get("enabled", True):
        return "watchdog_disabled"
    try:
        runtime_state, state_error = supervisor_watchdog.load_runtime_state_file(config)
        # The target watchdog measures its own root's disk.  Until the target is
        # prepared, its filesystem is the runtime parent's.
        with watchdog_judging_from(target if target.exists() else target.parent):
            resource = supervisor_watchdog.resource_snapshot(config, runtime_state, settings)
        pressure = supervisor_watchdog.resource_pressure_reasons(resource, settings, state_error)
        if pressure:
            return "resource_pressure:" + ",".join(pressure)
        # The same non-object reading applies to the runtime state.
        state_path = common.config_path(config, "state_file")
        if not isinstance(common.load_json(state_path, default={}), dict):
            return f"unusable_state:{state_path}"
        now = datetime.now(UTC).replace(microsecond=0)
        # A relative state file belongs to whichever runtime runs the watchdog.
        # The previous one holds what this service has spent, and the target one
        # is what the replacing watchdog will read; either may suppress.
        for root in (target,) if previous_runtime is None else (previous_runtime, target):
            with watchdog_judging_from(root):
                budget = budget_refusal(context, now)
            if budget:
                return budget
        return supervisor_identity_refusal(context, previous_runtime)
    except (OSError, ValueError, TypeError, AttributeError, KeyError) as exc:
        return f"unusable_state:{type(exc).__name__}: {exc}"


def require_restart_admissible(context: WatchdogContext, previous_runtime: Path | None) -> None:
    refusal = restart_refusal(context, previous_runtime)
    if refusal:
        raise SystemExit(
            f"refusing rollout: restart_not_admissible: {refusal}; "
            "supervisor, selected runtime and status launcher left unchanged"
        )


def config_digest(config_file: Path) -> str:
    """The digest ``supervisor.runtime_provenance`` stamps for this document."""
    return hashlib.sha256(config_file.read_bytes()).hexdigest()[:16]


def watchdog_decision_failure(result: Any) -> str | None:
    """Only a started replacement, or one the watchdog already finds healthy, can be proven."""
    if not isinstance(result, dict) or "new_pid" not in result:
        return f"malformed watchdog result: {result!r}"
    decision, reason, new_pid = result.get("decision"), result.get("reason"), result.get("new_pid")
    if decision == "restart_supervisor" and type(new_pid) is int and new_pid > 0:
        return None
    if decision == "observe_only" and reason == "supervisor_healthy" and new_pid is None:
        return None
    return f"watchdog did not recover the supervisor: decision={decision} reason={reason} new_pid={new_pid}"


class FirstLoopUnfinished(str):
    """The one failure that waiting can settle: all else is proven, and the first loop has started and not failed."""


def process_stat_number(pid: int, position: int) -> int | None:
    """The number at ``position`` after the command name in ``/proc/<pid>/stat``, or None if it cannot be read."""
    try:
        _, name_end, fields = Path(f"/proc/{pid}/stat").read_text(errors="replace").rpartition(")")
        number = int(fields.split()[position]) if name_end else -1
    except (OSError, IndexError, ValueError):
        return None
    return number if number >= 0 else None


def finished_commands_mark(pid: int) -> int | None:
    """A number that changes whenever a command ``pid`` ran has finished and was collected, or None.

    The page faults of its collected children, from the kernel: no other process
    can add to them. Neither can a supervisor that hangs, spins, or polls a
    command or lock that never comes back, and any command that ran has some.
    """
    return process_stat_number(pid, 8)


def commands_being_started(runtime: Path, pid: int, running: list[int]) -> list[int]:
    """Those in ``running`` that are no second supervisor, but a command ``pid`` was just starting.

    Until it executes its program, a new process carries the command line of its
    parent. By now it is still a child of ``pid``, or runs that program, or is gone.
    """
    return [
        other for other in running
        if other != pid
        and (process_stat_number(other, 1) == pid or not common.pid_is_supervisor_process(other, runtime))
    ]


def loaded_runtime_failure(context: WatchdogContext, runtime: Path, code_sha: str, digest: str, pid: int) -> str | None:
    """Why ``pid`` is not yet proven to be the one supervisor serving ``runtime``, or None."""
    running = common.iter_supervisor_pids(runtime)
    starting = commands_being_started(runtime, pid, running)
    lock_held = supervisor_watchdog.supervisor_lock_held(context.config)
    if [found for found in running if found not in starting] != [pid] or not lock_held:
        return f"expected only supervisor {pid} of {runtime}: running={running} lock_held={lock_held}"
    runtime_state, state_error = supervisor_watchdog.load_runtime_state_file(context.config)
    if state_error:
        return f"runtime state unreadable: {state_error}"
    supervisor = runtime_state.get("supervisor")
    if not isinstance(supervisor, dict) or supervisor.get("pid") != pid:
        return f"supervisor {pid} has not recorded its heartbeat"
    if supervisor.get("loaded_code_sha") != code_sha:
        return f"supervisor {pid} loaded code {supervisor.get('loaded_code_sha')}, expected {code_sha}"
    if supervisor.get("loaded_config_digest") != digest:
        return f"supervisor {pid} loaded config {supervisor.get('loaded_config_digest')}, expected {digest}"
    now = datetime.now(UTC).replace(microsecond=0)
    health = supervisor_watchdog.evaluate_supervisor_health(runtime_state, pid, True, now, context.settings)
    if not health.get("healthy"):
        return f"supervisor {pid} is unhealthy: {health.get('reason')}"
    if supervisor.get("lifecycle") != "running" or not supervisor.get("last_successful_loop_at"):
        failure = f"supervisor {pid} has not completed a loop: lifecycle={supervisor.get('lifecycle')}"
        if supervisor.get("last_loop_error"):
            return f"{failure} last_loop_error={supervisor.get('last_loop_error')}"
        under_way = (
            supervisor.get("lifecycle") == "running"
            and supervisor.get("last_loop_started_at")
            and not supervisor.get("last_loop_finished_at")
        )
        return FirstLoopUnfinished(failure) if under_way else failure
    if starting:
        # Proven only once it is seen alone; a child that stays gets no longer than a loop that goes on.
        return FirstLoopUnfinished(f"supervisor {pid} is not alone yet: running={running}")
    return None


def rely_on_start(context: WatchdogContext, runtime: Path, pid: int) -> None:
    """Count a scheduled start among those of this rollout, which takes them back if it loses the selection."""
    with watchdog_judging_from(runtime):
        start = supervisor_watchdog.recorded_start(context.config, context.settings, pid)
    if start is not None:
        context.starts.append((runtime, start))


def wait_for_loaded_runtime(context: WatchdogContext, runtime: Path, code_sha: str, digest: str, pid: int | None) -> str | None:
    """Prove the supervisor ``pid``, or the one a scheduled run started for the same selection.

    ``runtime`` is reachable as soon as it is selected, so a scheduled run can
    start it before this rollout does, or meanwhile. Only one of the two gets the
    singleton lock and the other exits; whichever stays is held to the same proof.

    Only a completed loop is that proof. Past the usual deadline it is awaited
    just as long as nothing else is missing and the same supervisor is seen to
    get on with its first loop, and never beyond ``FIRST_LOOP_TIMEOUT_SECONDS``.
    From then on anything else ends the wait at once, also if it would pass, and
    no other supervisor is accepted, not even one that has completed a loop.
    """
    failure: str = "the watchdog started none"
    began = time.monotonic()
    watched, mark, progressed_at = None, None, None
    while True:
        context.claim.require()
        now = time.monotonic()
        overdue = now - began >= LOADED_RUNTIME_PROOF_TIMEOUT_SECONDS
        if pid is None or not common.pid_is_alive(pid):
            running = common.iter_supervisor_pids(runtime)
            # Whoever selects the same directory again starts one there as well.
            context.claim.require()
            if pid and (overdue or not running):
                return f"supervisor {pid} exited: {failure}"
            if not running:
                return f"no supervisor of {runtime} is running"
            if len(running) == 1 and not overdue:
                pid = running[0]
                rely_on_start(context, runtime, pid)
        was_unfinished = isinstance(failure, FirstLoopUnfinished)
        failure = (
            loaded_runtime_failure(context, runtime, code_sha, digest, pid) if pid
            else f"expected only one supervisor of {runtime}: running={running}"
        )
        if failure is None:
            print(f"supervisor_proven pid={pid} runtime={runtime} code={code_sha} config={digest}")
            return None
        seen = finished_commands_mark(pid) if pid else None
        if pid != watched or not was_unfinished or seen is None or mark is None:
            # What was done by another supervisor, before the first loop or unseen is no progress of it.
            watched, mark, progressed_at = pid, seen, None
        elif seen != mark:
            mark, progressed_at = seen, now
        if now - began >= FIRST_LOOP_TIMEOUT_SECONDS:
            return f"timed out: {failure} after {FIRST_LOOP_TIMEOUT_SECONDS:.0f}s"
        if overdue:
            if not isinstance(failure, FirstLoopUnfinished):
                return f"timed out: {failure}"
            if seen is None:
                return f"timed out: {failure}; the progress of its first loop cannot be read"
            if progressed_at is None or now - progressed_at >= FIRST_LOOP_STALL_SECONDS:
                return f"timed out: {failure}; its first loop shows no progress"
        time.sleep(LOADED_RUNTIME_PROOF_POLL_SECONDS)


def run_watchdog_and_prove(context: WatchdogContext, runtime: Path, code_sha: str) -> str | None:
    """Run the one process manager of ``runtime``; None once ``runtime`` is proven.

    It runs from the runtime itself: through the link it would start whatever is
    selected by then. That ``runtime`` still is, the watchdog checks before it
    does anything, and the supervisor once it holds the singleton lock. A version
    from before that check can only be stopped again (``withdraw_runtime``).
    """
    context.claim.require()
    context.claim.introduced = runtime
    selection = common.runtime_selection_token(context.claim.link, context.claim.seen)
    result = subprocess.run(
        [
            "bash",
            str(runtime / "scripts" / "run-supervisor-watchdog.sh"),
            "--config",
            str(context.config_file),
            "--restart",
            "--json",
        ],
        cwd=runtime,
        env={**context.env, common.RUNTIME_SELECTION_ENV_VAR: selection},
        stdout=subprocess.PIPE,
        text=True,
        check=False,
    )
    digest = config_digest(context.config_file)
    print(f"watchdog_result={result.stdout.strip()}")
    if result.returncode:
        return f"watchdog exited {result.returncode}"
    try:
        decision = json.loads(result.stdout)
    except ValueError:
        return f"malformed watchdog result: {result.stdout.strip()!r}"
    refused = watchdog_decision_failure(decision)
    if refused:
        # It also refuses because a scheduled run was first: that one is alive, or its attempt just counted.
        suppressed = isinstance(decision, dict) and decision.get("decision") == "suppress_restart"
        if not suppressed or not common.iter_supervisor_pids(runtime):
            return refused
    new_pid, attempt = decision.get("new_pid"), decision.get("attempt")
    if new_pid is not None:
        # A version that charges the start itself does not return the attempt; pids alone are reused.
        context.starts.append((runtime, attempt or {key: decision.get(key) for key in ("new_pid", "log_path")}))
    started = len(context.starts)
    try:
        failure = wait_for_loaded_runtime(context, runtime, code_sha, digest, new_pid)
        return f"{refused}; {failure}" if refused and failure else failure
    finally:
        # Charged only once it is settled: whoever takes over meanwhile finds the budget unspent.
        context.claim.require()
        # One that gave way to a scheduled start replaced nothing, and that start is charged already.
        if attempt is not None and len(context.starts) == started:
            with watchdog_judging_from(runtime):
                supervisor_watchdog.charge_restart(context.config, context.settings, attempt)


def refund_starts(context: WatchdogContext) -> str:
    """Take back every start of this rollout, once it is abandoned, from the restart state it shares.

    Whoever selected something else could otherwise be refused its own start for
    one of them. That includes a start that failed before the selection was lost,
    and one charged by a version that does not leave the charge to the rollout.
    """
    try:
        for runtime, start in context.starts:
            with watchdog_judging_from(runtime):
                supervisor_watchdog.refund_restart(context.config, context.settings, start)
    except Exception as exc:
        return f"; its starts may still count against the restart budget: {type(exc).__name__}: {exc}"
    return ""


def stop_supervisors(runtime: Path, confirm: Callable[[], None]) -> str | None:
    """Stop the supervisors ``runtime`` has now, through the one identity-checked stop path.

    ``confirm`` raises if they are no longer this rollout's to stop. It is asked
    after they are listed, and nothing else is signalled: one that starts later,
    for a selection of the same directory made meanwhile, is not among them.
    """
    found = common.iter_supervisor_pids(runtime)
    confirm()
    stopped = common.terminate_supervisor_processes(
        runtime, only=found, term_grace_seconds=SUPERVISOR_STOP_GRACE_SECONDS,
    )
    remaining = sorted(pid for pid, was_stopped in stopped.items() if not was_stopped)
    return f"supervisors of {runtime} did not stop: {remaining}" if remaining else None


def shell_words(proc_dir: Path, argv: list[str]) -> list[str]:
    """Every word of the command text or script file that a shell was started to run."""
    if not argv or Path(argv[0]).name.lstrip("-") not in SHELLS:
        return []
    texts = argv[1:]
    # A shell keeps the script it reads open: bash on 255, dash and zsh from 10 up.
    for descriptor in ("255", "10"):
        script = proc_dir / "fd" / descriptor
        with contextlib.suppress(OSError):
            if script.is_file():
                with script.open(encoding="utf-8", errors="ignore") as handle:
                    texts.append(handle.read(SHELL_SCRIPT_READ_LIMIT))
    return [word for text in texts for word in re.split(r"[^\w./+~@%-]+", text) if word]


def runs_one_shot(proc_dir: Path, runtime: Path, retired_link: Path | None) -> bool:
    """Whether this process runs, or was started to run, a one-shot script of ``runtime``."""

    def named(words: list[str]) -> list[Path]:
        return [Path(word) for word in words if Path(word).name.startswith(ONE_SHOT_SCRIPT_PREFIXES)]

    argv = [part.decode(errors="ignore") for part in (proc_dir / "cmdline").read_bytes().split(b"\0") if part]
    words = shell_words(proc_dir, argv)
    scripts = named(argv)
    if argv and not scripts and not any(Path(word).name.startswith(PENDING_SCRIPT_PREFIXES) for word in words):
        return False
    try:
        cwd = Path(os.readlink(proc_dir / "cwd"))
    except PermissionError:
        # Another account's run: only a path that leads elsewhere clears it.
        return any(not script.is_absolute() or script.resolve().is_relative_to(runtime) for script in scripts)
    if cwd.is_relative_to(runtime):
        # The working directory outlives the link: a scheduled shell already in
        # it starts the old script by relative path, however late it goes on.
        # Without any argument it is a process between two programs (exec).
        return True
    if any(command == "cd" and Path(place) == runtime for command, place in itertools.pairwise(words)):
        return True
    return any(
        (cwd / script).resolve().is_relative_to(runtime)
        or (retired_link is not None and (cwd / script).is_relative_to(retired_link))
        for script in scripts
    )


def one_shot_pids(runtime: Path, retired_link: Path | None = None) -> list[int]:
    """Watchdog runs and status commands of ``runtime``, from the shell that is about to start one.

    Both write canonical records without the supervisor lock. A path through
    ``retired_link`` no longer resolves, but whatever was started through it was
    started while it still named ``runtime``. A shell that merely stands in
    ``runtime`` and names no such script is not one of them.
    """
    matches: list[int] = []
    for proc_dir in Path("/proc").iterdir():
        if not proc_dir.name.isdigit() or int(proc_dir.name) == os.getpid():
            continue
        with contextlib.suppress(OSError):  # it exited meanwhile
            if runs_one_shot(proc_dir, runtime, retired_link):
                matches.append(int(proc_dir.name))
    return sorted(matches)


def wait_for_one_shot_exit(runtime: Path, confirm: Callable[[], None]) -> None:
    """Confirm no one-shot run of ``runtime`` is left; it may still write old-format records.

    A run is not signalled: it can be in the middle of a state or log write.
    ``confirm`` raises once the wait is no longer this rollout's: the runs may
    then belong to a later selection of the same directory.
    """
    deadline = time.monotonic() + WATCHDOG_EXIT_TIMEOUT_SECONDS
    while pids := one_shot_pids(runtime):
        confirm()
        if time.monotonic() >= deadline:
            raise RuntimeError(f"watchdog or status runs of {runtime} did not exit: {pids}")
        time.sleep(SWITCH_LOCK_RETRY_SECONDS)


def retire_runtime_link(claim: SelectionClaim, runtime: Path) -> None:
    """Take the stable entry away and confirm that no one-shot run of ``runtime`` is left.

    Cron and the status launcher start runs through the link, so an exit seen
    while it still names the old version proves nothing about the next moment.
    With the link gone no shell can enter ``runtime`` any more, and the check
    after that is final: it also finds the shells that entered it before and
    have yet to start their run. It must come before the status write lock is
    taken: a status command that has started but not yet entered its transaction
    would otherwise wait for the rollout and write the old version's records
    right after the switch.
    The link is put back while a run that slipped in finishes: other status
    commands fail, writing nothing, for as long as it is missing.
    """
    deadline = time.monotonic() + WATCHDOG_EXIT_TIMEOUT_SECONDS
    while True:
        wait_for_one_shot_exit(runtime, claim.require)
        claim.select(None)
        pids = one_shot_pids(runtime, claim.link)
        if not pids:
            return
        claim.select(runtime)
        if time.monotonic() >= deadline:
            raise RuntimeError(f"watchdog or status runs of {runtime} did not exit: {pids}")


def unsettled_human_records(status_root: Path) -> list[str]:
    """Cards whose Human/Ops records must be settled by the version that wrote them.

    The new version does not reconstruct older approvals or handoffs. Read
    only: Supervisor settles the listed cards, then the rollout runs again.
    """
    status_file = status_root / "ai-status.json"
    if not status_file.exists():
        return []
    try:
        board = json.loads(status_file.read_text(encoding="utf-8"))
        tasks = {
            str(task["id"]): task
            for task in board.get("tasks") or []
            if task.get("status") not in {"done", "archived", "cancelled"}
        }
        handoffs = list(board.get("handoffs") or [])

        def human(value: Any) -> bool:
            return str(value or "").strip().casefold() in HUMAN_ACTORS

        found: list[str] = []
        for task_id, task in tasks.items():
            if task.get("status") in {"review", "review_approved"}:
                seats = [seat for seat in ("owner", "reviewer") if human(task.get(seat))]
                if seats:
                    found.append(f"{task_id}: Human/Ops is {' and '.join(seats)} in {task['status']}")
            approval = task.get("human_continuation_approval")
            if approval is not None and (
                not isinstance(approval, dict) or approval.get("status") not in {"consumed", "expired", "rejected"}
            ):
                found.append(f"{task_id}: unconsumed continuation approval")
        for handoff in handoffs:
            task_id = str(handoff.get("task_id"))
            # `assign` keeps a replaced handoff as superseded while a live holder
            # or a merge_group recovery still needs it; only a branch retarget
            # supersedes one for good.
            settled = handoff.get("status") == "done" or (
                handoff.get("status") == "superseded" and handoff.get("superseded_by_branch")
            )
            if task_id in tasks and not settled and human(handoff.get("to")):
                found.append(f"{task_id}: unsettled handoff to Human/Ops")
        return found
    except (OSError, ValueError, TypeError, AttributeError, KeyError) as exc:
        raise RuntimeError(f"canonical status is unreadable; Human/Ops record check cannot run: {exc}") from exc


def require_settled_human_records(status_root: Path) -> None:
    found = unsettled_human_records(status_root)
    if found:
        raise RuntimeError("unsettled Human/Ops records; Supervisor must settle them first: " + "; ".join(found))


def try_lock(handle: IO[str]) -> bool:
    try:
        fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        return False
    return True


@contextlib.contextmanager
def rollout_turn(status_root: Path) -> Iterator[None]:
    """Let one rollout of this installation run at a time, from its first reading to its recovery.

    The singleton lock cannot do this: it has to be free while the selected
    version starts, and a failed start is only rolled back after that. Another
    rollout is refused rather than queued, because what it resolved and checked
    would be out of date by its turn. The directory itself is locked, so
    nothing is left behind.
    """
    try:
        descriptor = os.open(status_root, os.O_RDONLY | os.O_DIRECTORY)
    except OSError as exc:
        raise SystemExit(f"status root is not usable: {exc}") from exc
    try:
        try:
            fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise SystemExit(
                f"refusing rollout: another rollout of {status_root} is under way; nothing was changed"
            ) from None
        yield
    finally:
        os.close(descriptor)


@contextlib.contextmanager
def status_write_gate(status_root: Path) -> Iterator[Callable[[], None]]:
    """Yield the call that shuts out every canonical status transaction until exit.

    It takes the lock file of ``ai_status.status_write_transaction`` and of the
    supervisor's board writes, so a transaction already inside commits first and
    what is read afterwards stays true until the gate opens again. Lock order is
    the supervisor's own: singleton lock, then this one. The caller starts no
    process and waits for none while holding it.
    """
    path = status_root / "ai-status.json.lock"
    with path.open("a+", encoding="utf-8") as handle:

        def shut() -> None:
            deadline = time.monotonic() + SWITCH_LOCK_TIMEOUT_SECONDS
            while not try_lock(handle):
                if time.monotonic() >= deadline:
                    raise RuntimeError(f"status transaction still open: {path} not released")
                time.sleep(SWITCH_LOCK_RETRY_SECONDS)

        yield shut


@contextlib.contextmanager
def switch_lock(
    config: dict[str, Any], claim: SelectionClaim, stop_users: Callable[[], str | None],
) -> Iterator[None]:
    """Hold the supervisor singleton lock while the selection changes.

    It is the lock every supervisor version takes at startup and the one the
    watchdog reads as liveness: while the rollout holds it, the watchdog
    cannot free it and so starts no version, and a version started any other
    way exits at once.  ``stop_users`` stops whichever version may hold it;
    it is repeated if a watchdog started that version again before the lock
    was taken. It only ever acts on the selection that ``claim`` still holds.
    """
    path = common.supervisor_lock_path(config)
    path.parent.mkdir(parents=True, exist_ok=True)
    handle = path.open("a+", encoding="utf-8")
    try:
        deadline = time.monotonic() + SWITCH_LOCK_TIMEOUT_SECONDS
        while True:
            claim.require()
            failure = stop_users()
            if failure:
                raise RuntimeError(failure)
            if try_lock(handle):
                break
            if time.monotonic() >= deadline:
                raise RuntimeError(f"supervisor lock {path} still held after stopping its users")
            time.sleep(SWITCH_LOCK_RETRY_SECONDS)
        yield
    finally:
        handle.close()


def replace_selection(
    config: dict[str, Any],
    status_root: Path,
    claim: SelectionClaim,
    outgoing: Path | None,
    *,
    stop_outgoing: Callable[[], str | None],
    publish: Callable[[], None],
    keep: Callable[[], None],
) -> None:
    """Replace ``outgoing``, forwards or in a rollback, in the one order that is safe.

    Under one hold of the singleton lock: stop its supervisor, retire its entry
    point and confirm that its watchdog runs and status commands have exited,
    stop any supervisor such a run still started, let the status transactions
    still open commit, and only then ``publish`` inside one status write lock.
    If any of it cannot be confirmed, ``keep`` puts the outgoing selection back.
    If the selection is no longer the one ``claim`` holds, it is left as it is.
    Only after both locks are released can a version start, and only the
    selected one is reachable by then.
    """
    with switch_lock(config, claim, stop_outgoing), status_write_gate(status_root) as shut_out_status_writes:
        try:
            claim.require()
            if outgoing is not None:
                retire_runtime_link(claim, outgoing)
                # A watchdog run that found the singleton free leaves a detached
                # supervisor behind, which would take the lock once it is
                # released. Nothing can start another one now; a child still
                # between two programs is waited for until it can be recognized.
                wait_for_one_shot_exit(outgoing, claim.require)
                failure = stop_outgoing()
                if failure:
                    raise RuntimeError(failure)
            shut_out_status_writes()
            claim.require()
            publish()
        except SelectionLost:
            raise
        except BaseException:
            keep()
            raise


def restart_with_watchdog(context: WatchdogContext, target: Path, target_sha: str) -> str | None:
    """Start only the selected supervisor; worker processes remain outside its lifetime.

    The watchdog is the sole process manager.  It reads/writes state in the
    canonical status root, so a rollout introduces no service alongside it.
    Returns why the selected runtime is not proven to be serving, or None.
    """
    try:
        return run_watchdog_and_prove(context, target, target_sha)
    except SelectionLost:
        raise
    except Exception as exc:
        return f"restart raised {type(exc).__name__}: {exc}"


def withdraw_runtime(claim: SelectionClaim) -> str:
    """Stop the version this rollout had introduced once someone else selected another one.

    Whoever did may have read the link before this rollout changed it, and then
    neither knows nor stops that version, whose supervisor keeps the singleton.
    """
    runtime = claim.introduced
    if runtime is None or claim.link.resolve() == runtime:
        return ""

    def still_unselected() -> None:
        if claim.link.resolve() == runtime:
            raise SelectionLost(f"{runtime.name} was selected again meanwhile")

    try:
        failure = stop_supervisors(runtime, still_unselected)
        if failure is None:
            # A watchdog run started while it was selected can still start it once more.
            wait_for_one_shot_exit(runtime, still_unselected)
            failure = stop_supervisors(runtime, still_unselected)
    except SelectionLost as exc:
        return f"; {exc}"
    except Exception as exc:
        failure = f"{type(exc).__name__}: {exc}"
    return f"; {runtime.name} NOT confirmed stopped: {failure}" if failure else f"; {runtime.name} was stopped again"


def recover_previous_runtime(context: WatchdogContext, previous_runtime: Path | None) -> str:
    """Start and report what actually serves after the selection was restored."""
    if previous_runtime is None:
        return "no previous runtime to restart"
    try:
        previous_sha = git(previous_runtime, "rev-parse", "HEAD")
        failure = run_watchdog_and_prove(context, previous_runtime, previous_sha)
    except SelectionLost:
        raise
    except Exception as exc:
        return f"previous supervisor NOT verified: {type(exc).__name__}: {exc}"
    return f"previous supervisor NOT verified: {failure}" if failure else "previous supervisor verified"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--source-root", type=Path, default=Path(__file__).resolve().parents[2])
    parser.add_argument("--runtime-link", type=Path, required=True)
    parser.add_argument("--runtime-parent", type=Path, required=True)
    parser.add_argument(
        "--status-root",
        type=Path,
        required=True,
        help="canonical state root whose scripts/ai-status.sh must use this runtime",
    )
    parser.add_argument(
        "--config-path",
        type=Path,
        help="authoritative live config (default: STATUS_ROOT/.orchestrator/config.json)",
    )
    # The watchdog, scheduled by cron or its systemd timer, is the only start
    # path. A unit running the supervisor itself could not be used: starting it
    # by name starts whatever is selected by then, not what this rollout holds.
    parser.add_argument(
        "--watchdog-pid-file",
        type=Path,
        required=True,
        help="canonical supervisor.pid of the watchdog installation to replace",
    )
    parser.add_argument("--tracking-ref", default="origin/dev")
    parser.add_argument(
        "--installed-bwrap-profile",
        type=Path,
        default=INSTALLED_BWRAP_PROFILE,
        help="operator-installed AppArmor profile compared with the reviewed artifact (read only)",
    )
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args(argv)
    if args.dry_run:
        return roll_out(args)
    with rollout_turn(args.status_root.expanduser().resolve()):
        return roll_out(args)


def roll_out(args: argparse.Namespace) -> int:
    source = args.source_root.resolve()
    # Do not resolve the link itself: resolving follows the current runtime and
    # would replace its directory path rather than the stable symlink.
    link = args.runtime_link.expanduser()
    parent = args.runtime_parent.resolve()
    status_root = args.status_root.expanduser().resolve()
    live_config = (
        args.config_path.expanduser().resolve()
        if args.config_path
        else status_root / ".orchestrator" / "config.json"
    )
    launcher = status_root / "scripts" / "ai-status.sh"
    if not source.is_dir() or not (source / ".git").exists():
        raise SystemExit(f"source root is not a git checkout: {source}")
    if not parent.is_dir():
        raise SystemExit(f"runtime parent does not exist: {parent}")
    if not launcher.parent.is_dir():
        raise SystemExit(f"status root scripts directory does not exist: {launcher.parent}")
    if not live_config.is_file():
        raise SystemExit(f"live config does not exist: {live_config}")
    if link.exists() and not link.is_symlink():
        raise SystemExit(f"runtime link exists but is not a symlink: {link}")
    protected = recorded_protected_paths(status_root)
    frozen_paths = tuple(
        path for path in protected if not worktree_cleanliness.in_protected_body_domain(path)
    )
    if not clean(source, frozen_paths=frozen_paths):
        raise SystemExit("refusing rollout from a dirty source checkout")

    try:
        git(source, "fetch", "--quiet", "origin", "dev")
        target_sha = git(source, "rev-parse", args.tracking_ref)
    except RuntimeError as exc:
        raise SystemExit(f"cannot resolve {args.tracking_ref}: {exc}") from exc

    if git(source, "rev-parse", "HEAD") != target_sha:
        raise SystemExit(
            f"source HEAD is not {args.tracking_ref} ({target_sha[:8]}); merge/push first, then roll out"
        )
    short = target_sha[:12]
    target = parent / f"oday-plus-supervisor-runtime-{short}"
    branch = f"runtime-live-{short}"
    claim = SelectionClaim(link)
    previous = link.resolve() if claim.seen else None
    print(f"target={target} sha={target_sha} branch={branch}")
    print(f"previous={previous if previous else 'none'}")
    print(f"status_launcher={launcher} writer={link / 'scripts' / 'ai_status.py'}")
    if recorded_protected_paths(status_root) != protected:
        raise SystemExit("refusing rollout: canonical protected paths changed during source preflight")
    protected_preflight(source, target_sha, protected, args.installed_bwrap_profile)
    if protected:
        print(f"protected_paths={','.join(protected)} sandbox_profile=matches")
    try:
        watchdog_context = load_watchdog_context(
            claim, target, status_root, live_config, args.watchdog_pid_file.expanduser().resolve()
        )
    except (common.ConfigError, OSError, ValueError) as exc:
        raise SystemExit(f"refusing rollout: restart_not_admissible: unusable_config: {exc}") from exc
    require_restart_admissible(watchdog_context, previous)
    print("restart_admission=admissible")
    try:
        require_settled_human_records(status_root)
    except RuntimeError as exc:
        raise SystemExit(f"refusing rollout: {exc}") from exc
    print("human_records=settled")
    replaces = previous is not None and previous != target
    if replaces:
        pinned = supervisor_watchdog_install.entries_pinned_to(previous)
        if pinned:
            raise SystemExit(
                f"refusing rollout: watchdog schedule names {previous} itself and would keep starting it; "
                f"reinstall it with --repo {link}: " + "; ".join(pinned)
            )
    if args.dry_run:
        return 0

    if target.exists():
        # A separate clone can hold the same HEAD on the same named branch; only
        # the Git common directory proves the target belongs to this repository.
        # Judged before anything reads the target's status or switches to it.
        if not worktree_cleanliness.shares_git_common_dir(source, target):
            raise SystemExit(f"existing target is not a worktree of the source repository: {target}")
        if not clean(target, frozen_paths=frozen_paths) or git(target, "rev-parse", "HEAD") != target_sha:
            raise SystemExit(f"existing target is not the expected clean runtime: {target}")
    else:
        try:
            add_runtime_worktree(source, target, branch, target_sha, frozen_paths=frozen_paths)
        except RuntimeError as exc:
            raise SystemExit(f"could not prepare clean runtime worktree: {exc}") from exc

    if not clean(target, frozen_paths=frozen_paths) or git(target, "rev-parse", "--abbrev-ref", "HEAD") != branch:
        raise SystemExit("fresh runtime did not pass clean named-branch integrity checks")
    if git(target, "rev-list", "--count", f"HEAD..{args.tracking_ref}") != "0":
        raise SystemExit("fresh runtime is behind tracking ref after preparation")

    try:
        require_settled_human_records(status_root)
    except RuntimeError as exc:
        raise SystemExit(f"refusing rollout: {exc}") from exc
    # Preparing the worktree takes a while, and the cron watchdog keeps acting.
    require_restart_admissible(watchdog_context, previous)

    if recorded_protected_paths(status_root) != protected:
        raise SystemExit("refusing rollout: canonical protected paths changed before runtime switch")

    launcher_before = snapshot_file(launcher)
    config = watchdog_context.config

    def stop_previous() -> str | None:
        return stop_supervisors(previous, claim.require) if previous is not None else None

    def stop_selected() -> str | None:
        return stop_supervisors(target, claim.require)

    launcher_rewound = False

    def restore_selection() -> None:
        nonlocal launcher_rewound
        claim.select(previous)
        launcher_rewound = True
        restore_file(launcher, launcher_before)

    def select_target() -> None:
        # Install the stable entry point before changing the runtime symlink so
        # every status writer follows the same code plane.
        nonlocal launcher_rewound
        claim.require()
        launcher_rewound = False
        replace_file(launcher, status_launcher(link), 0o755)
        claim.select(target)

    def publish_target() -> None:
        require_settled_human_records(status_root)
        select_target()

    failure: str | None = None
    try:
        try:
            replace_selection(
                config, status_root, claim, previous if replaces else None,
                stop_outgoing=stop_previous, publish=publish_target, keep=restore_selection,
            )
        except SelectionLost:
            raise
        except Exception as exc:
            failure = f"switch raised {type(exc).__name__}: {exc}"
            claim.require()
            recovered = recover_previous_runtime(watchdog_context, previous)
            claim.require()
            raise SystemExit(
                f"supervisor switch failed: {failure}; previous runtime and status launcher kept; {recovered}"
            ) from exc

        claim.require()
        failure = restart_with_watchdog(watchdog_context, target, target_sha)
        claim.require()
        if failure is None:
            print(f"rollout complete: {link} -> {target}")
            return 0

        # Only after the selected version is gone in the same way does the previous
        # one become reachable again.
        try:
            replace_selection(
                config, status_root, claim, target if previous != target else None,
                stop_outgoing=stop_selected, publish=restore_selection, keep=select_target,
            )
        except SelectionLost:
            raise
        except Exception as exc:
            claim.require()
            raise SystemExit(
                f"supervisor restart failed: {failure}; rollback NOT done, selected runtime left in place: "
                f"{type(exc).__name__}: {exc}"
            ) from exc
        claim.require()
        recovered = recover_previous_runtime(watchdog_context, previous)
        claim.require()
        raise SystemExit(
            f"supervisor restart failed: {failure}; restored previous runtime and status launcher; {recovered}"
        )
    except SelectionLost as exc:
        # Whoever selected a runtime meanwhile also starts it; the one this
        # rollout replaced is as outdated by now as the one it wanted.
        refunded = refund_starts(watchdog_context)
        withdrawn = withdraw_runtime(claim) + refunded
        if launcher_rewound and link.is_symlink() and snapshot_file(launcher) == launcher_before:
            # Every selection is served by the stable entry point, not by the one from before it.
            replace_file(launcher, status_launcher(link), 0o755)
        raise SystemExit(
            f"supervisor rollout abandoned: {exc}; that selection was left as it is{withdrawn}"
            + (f"; before that: {failure}" if failure else "")
        ) from exc


if __name__ == "__main__":
    raise SystemExit(main())
