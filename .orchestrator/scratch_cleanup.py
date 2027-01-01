#!/usr/bin/env python3
"""Reclaim the scratch space finished workers leave behind.

Every launch already gets `worker-runtime/scratch/<run id>` as its
ORCH_SCRATCH_DIR, but nothing removed those directories when the run ended, and
workers also copy whole checkouts to literal `/tmp/<name>` paths. Worktree
housekeeping owns registered worktrees only, so neither had an owner.

One sweep covers both places, configured by `worker_scratch_cleanup`. It walks
hundreds of thousands of files, far longer than a supervisor cycle may block, so
it runs as a child process: this file is both the module the supervisor calls
and the program it starts.

Most of the space is whole project checkouts that a review round unpacks to
compare versions. Something small beside them often keeps the entry (a log the
board names, a test database nobody stopped), so once the run has ended the
checkouts are given back on their own: file by file, and only what a pushed
commit already holds. By hand, without --apply, it only lists:

    ORCH_STATUS_ROOT=<canonical checkout> python3 .orchestrator/scratch_cleanup.py
"""
from __future__ import annotations

import argparse
import fcntl
import fnmatch
import getpass
import hashlib
import json
import os
import re
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import time
from collections.abc import Iterable, Iterator
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from common import (
    config_path,
    load_config,
    parse_utc_timestamp,
    repo_root_for_config,
    utc_now,
    worker_runtime_paths,
    write_activity_log,
    write_json,
)
from runtime_state import TERMINAL_WORKER_STATUSES
from worktree_cleanliness import git_metadata_source_refusal, in_protected_body_domain

# Owned by something else: the desktop, the login session, an agent CLI's live
# session store, or worktree housekeeping.
DEFAULT_EXCLUDE: tuple[str, ...] = (
    ".*",
    "*.lock",
    "claude-[0-9]*",
    "claude-*-cwd",
    "node-compile-cache*",
    "vscode-*",
    "code-*",
    "tmux-*",
    "ssh-*",
    "systemd-private-*",
    "snap-private-tmp",
    "*-worktree-archive",
    "*-worker-worktrees",
)

# The watchdog refuses to restart a supervisor above 95 % used. In its December
# 2026 samples 85 % came 6 to 30 hours before that; 90 % came as little as 1.7
# hours before, and 80 % was true nine tenths of the time. Its limit is not touched.
PRESSURE_USED_PERCENT = 85.0
PRESSURE_INTERVAL_SECONDS = 1800.0
PRESSURE_REPEAT_SECONDS = 6 * 3600.0
# Each image build leaves a 1.3 GB copy of the context that only an identical
# context can reuse. The package caches are used by every build, so they stay.
BUILD_CACHE_UNUSED = "2h"

# How long a checkout must be unchanged after its run ended.
COPY_IDLE_HOURS = 1.0
REBUILDABLE_DIRS = frozenset({
    "__pycache__", ".pytest_cache", ".ruff_cache", ".mypy_cache", "node_modules", ".venv", ".next",
})
# Only explicitly terminal tasks release their run scratch. Missing or unknown
# statuses on the board are treated as open (fail closed).
TERMINAL_TASK_STATUSES = frozenset({"done"})
OPEN_TASK_STATUSES = frozenset({"in_progress", "review", "review_approved", "blocked", "todo"})


def worker_scratch_cleanup_settings(config: dict[str, Any]) -> dict[str, Any]:
    raw = config.get("worker_scratch_cleanup")
    settings = raw if isinstance(raw, dict) else {}
    raw_root = settings.get("root")
    root_value = str(raw_root).strip() if raw_root is not None else ""
    return {
        # Opt-in: a test config must never sweep the host's real temp directory.
        "enabled": bool(settings.get("enabled", False)),
        "root": root_value or tempfile.gettempdir(),
        "interval_seconds": float(settings.get("interval_seconds", 3600)),
        "idle_hours": float(settings.get("idle_hours", 24)),
        # Retained for config schema compatibility. Age only determines when an
        # idle check begins; it never waives unsaved, mentioned, or open-task protection.
        "protected_idle_hours": float(settings.get("protected_idle_hours", 72)),
        "pytest_keep_runs": int(settings.get("pytest_keep_runs", 3)),
        "max_runtime_seconds": float(settings.get("max_runtime_seconds", 1800)),
        "log_retention_days": float(settings.get("log_retention_days", 14)),
        "exclude": [str(item) for item in settings.get("exclude") or []],
    }


def run_scratch_root(config: dict[str, Any]) -> Path:
    """Parent of the per-run ORCH_SCRATCH_DIR directories the adapters create."""
    return worker_runtime_paths(config, "any")["status_path"].parents[1] / "scratch"


# --- supervisor side -------------------------------------------------------


_ACTIVE_SWEEP_PROCS: list[Any] = []


def _reap_sweeps() -> None:
    _ACTIVE_SWEEP_PROCS[:] = [
        proc for proc in _ACTIVE_SWEEP_PROCS
        if proc is not None and callable(getattr(proc, "poll", None)) and proc.poll() is None
    ]


def _sweep_in_progress(report_dir: Path) -> bool:
    lock_path = report_dir / "sweep.lock"
    if not lock_path.exists():
        return False
    try:
        with lock_path.open("r+b") as handle:
            try:
                fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                return True
            fcntl.flock(handle, fcntl.LOCK_UN)
            return False
    except OSError:
        return False


def _report_dir(config: dict[str, Any]) -> Path:
    return run_scratch_root(config).with_name("scratch-cleanup")


def _disk_used_percent(path: Path) -> float:
    """The same figure the watchdog compares with its own limit."""
    usage = os.statvfs(path)
    return 100.0 * (1.0 - usage.f_bavail / usage.f_blocks) if usage.f_blocks else 0.0


def _note_disk_pressure(config: dict[str, Any], record: dict[str, Any], used: float) -> bool:
    """Warn when the disk gets close to the watchdog limit, and again while it stays there."""
    if used < PRESSURE_USED_PERCENT:
        return record.pop("disk_pressure", None) is not None
    alerted = parse_utc_timestamp((record.get("disk_pressure") or {}).get("alerted_at"))
    if alerted is not None and (datetime.now(UTC) - alerted).total_seconds() < PRESSURE_REPEAT_SECONDS:
        return False
    write_activity_log(config, {
        "type": "disk_pressure",
        "message": (
            f"Disk {used:.1f}% used (warning at {PRESSURE_USED_PERCENT:.0f}%): "
            "reclaiming build cache and finished checkouts first"
        ),
        "disk_used_percent": round(used, 1),
    })
    record["disk_pressure"] = {"alerted_at": utc_now(), "used_percent": round(used, 1)}
    return True


def maintain_worker_scratch(config: dict[str, Any], state: dict[str, Any]) -> bool:
    """Collect a finished sweep's report and start the next one when it is due.

    Never raises: housekeeping must not take down a supervisor cycle.
    """
    settings = worker_scratch_cleanup_settings(config)
    if not settings["enabled"]:
        return False
    _reap_sweeps()
    record = state.setdefault("worker_scratch_cleanup", {})
    changed = False
    collect_error: str | None = None
    prev_stamp = record.get("report_stamp")
    prev_error = record.get("last_error")
    try:
        changed = _collect_report(config, record)
        if changed:
            record.pop("last_error", None)
    except (KeyError, OSError, TypeError, ValueError) as exc:
        collect_error = f"{type(exc).__name__}: {exc}"[:240]
        record["last_error"] = collect_error
        if record.get("report_stamp") != prev_stamp or prev_error != collect_error:
            changed = True
    pressure = False
    try:
        used = _disk_used_percent(config_path(config, "state_file").parent)
        pressure = used >= PRESSURE_USED_PERCENT
        changed = _note_disk_pressure(config, record, used) or changed
    except (KeyError, OSError, TypeError, ValueError) as exc:
        # The sweep matters more than its warning, which is retried next cycle.
        collect_error = collect_error or f"{type(exc).__name__}: {exc}"[:240]
        record["last_error"] = collect_error
    try:
        started = parse_utc_timestamp(record.get("last_started_at"))
        interval = max(60.0, settings["interval_seconds"])
        if pressure:
            interval = min(interval, PRESSURE_INTERVAL_SECONDS)
        if started is not None and (datetime.now(UTC) - started).total_seconds() < interval:
            return changed
        record["last_started_at"] = utc_now()
        _start_sweep(config, settings, pressure=pressure)
        if collect_error is None:
            record.pop("last_error", None)
    except (KeyError, OSError, TypeError, ValueError, subprocess.SubprocessError) as exc:
        record.setdefault("last_started_at", utc_now())
        record["last_error"] = f"{type(exc).__name__}: {exc}"[:240]
    return True


def _collect_report(config: dict[str, Any], record: dict[str, Any]) -> bool:
    path = _report_dir(config) / "last-report.json"
    try:
        stamp = path.stat().st_mtime_ns
    except FileNotFoundError:
        return False
    if record.get("report_stamp") == stamp:
        return False
    event: dict[str, Any] | None = None
    try:
        report = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(report, dict):
            raise ValueError("last-report.json must be a JSON object")
        if report.get("removed") or report.get("copies") or report.get("errors"):
            event = {
                "type": "worker_scratch_cleanup",
                "message": (
                    f"Reclaimed {report.get('removed')} leftover scratch entries and "
                    f"{report.get('copies') or 0} finished checkouts, "
                    f"{int(report.get('bytes') or 0) / (1024 ** 3):.1f} GB"
                ),
                **{key: report.get(key) for key in (
                    "removed", "copies", "bytes", "kept", "errors", "truncated", "build_cache",
                )},
            }
    except FileNotFoundError:
        return False
    except (TypeError, ValueError):
        # Advance report_stamp so corrupt/unparseable reports do not retry forever.
        record["report_stamp"] = stamp
        raise
    if event is not None:
        # Only advance report_stamp after logging succeeds so transient I/O errors
        # (e.g. disk full or read-only log) are retried once logging recovers.
        write_activity_log(config, event)
    record["report_stamp"] = stamp
    record["last_report"] = report
    return True


def _start_sweep(config: dict[str, Any], settings: dict[str, Any], *, pressure: bool = False) -> None:
    report_dir = _report_dir(config)
    report_dir.mkdir(parents=True, exist_ok=True)
    if _sweep_in_progress(report_dir):
        return
    # The supervisor's effective values, so the child cannot resolve a different
    # config than the one that decided to start it.
    request = {
        "settings": settings,
        "repo_root": str(repo_root_for_config(config)),
        "run_scratch_root": str(run_scratch_root(config)),
        "state_file": str(config_path(config, "state_file")),
        "status_file": str(config_path(config, "status_file")),
        "report_dir": str(report_dir),
        "pressure": pressure,
    }
    with (report_dir / "stderr.log").open("w", encoding="utf-8") as stderr:
        proc = subprocess.Popen(
            [sys.executable, str(Path(__file__).resolve()), "--request", json.dumps(request), "--apply"],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=stderr,
            start_new_session=True,
        )
    _ACTIVE_SWEEP_PROCS.append(proc)


# --- sweep (child process) -------------------------------------------------


def _unsafe_root(root: Path, protected: Iterable[Path]) -> str | None:
    """The sweep deletes top-level entries, so the root must be a temp directory."""
    if not root.is_absolute() or root == Path(root.anchor) or not root.is_dir():
        return f"scratch root is not a usable directory: {root}"
    for path in protected:
        resolved = path.resolve(strict=False)
        if resolved == root or root in resolved.parents or resolved in root.parents:
            return f"scratch root {root} overlaps {resolved}"
    return None


def _leftover_database(process: Path) -> bool:
    """A test database server outlives its run and still carries the run's environment.

    What it uses shows in its open files and working directory. Any other
    process may yet read a variable that names the run's scratch.
    """
    try:
        target = os.readlink(process / "exe")
    except OSError:
        return False
    return os.path.basename(target.removesuffix(" (deleted)")) == "postgres"


def _symlink_escapes(link: Path, boundary: Path) -> bool:
    """True when `link` points outside `boundary` or cannot be read. Never follows `link`."""
    try:
        raw = os.readlink(link)
        target = Path(os.path.join(link.parent, raw)).resolve(strict=False)
        bound = boundary.resolve(strict=False)
    except OSError:
        return True
    return target != bound and bound not in target.parents


def _blob_id(path: Path, info: os.stat_result) -> str:
    """The id git gives this file's content, or a link's target text."""
    if stat.S_ISLNK(info.st_mode):
        text = os.fsencode(os.readlink(path))
        return hashlib.sha1(b"blob %d\0" % len(text) + text, usedforsecurity=False).hexdigest()
    digest = hashlib.sha1(b"blob %d\0" % info.st_size, usedforsecurity=False)
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    with os.fdopen(fd, "rb") as handle:
        opened = os.fstat(handle.fileno())
        if not stat.S_ISREG(opened.st_mode) or (opened.st_dev, opened.st_ino, opened.st_size) != (
            info.st_dev, info.st_ino, info.st_size,
        ):
            raise OSError(f"file changed while opening: {path}")
        total = 0
        while chunk := handle.read(1 << 20):
            total += len(chunk)
            digest.update(chunk)
        if total != info.st_size:
            raise OSError(f"file size changed while reading: {path}")
    return digest.hexdigest()


class Sweep:
    def __init__(
        self,
        settings: dict[str, Any],
        *,
        repo_root: Path,
        run_root: Path,
        state: dict[str, Any],
        documents: Iterable[str] = (),
        task_status: dict[str, str] | None = None,
        state_file: Path | None = None,
        status_file: Path | None = None,
        pressure: bool = False,
        apply: bool = False,
        proc: Path = Path("/proc"),
        report_dir: Path | None = None,
    ) -> None:
        self.settings = settings
        self._configured_root = Path(settings["root"])
        self.root = self._configured_root.resolve()
        self.run_root = run_root.resolve()
        self.repo_root = repo_root
        self.state_file = state_file
        self.status_file = status_file
        self.apply = apply
        self.proc = proc
        self.report_dir = report_dir
        self.uid = os.getuid()
        self.deadline = time.monotonic() + settings["max_runtime_seconds"]
        # Every name is kept as "<place>/<entry>", because the two places can
        # hold entries with the same name.
        tail = r"/([^/\s\"'`:,;)\]}>\\\x00]+)"
        self._patterns = [
            ("tmp", self.root, re.compile(re.escape(str(self.root)) + tail)),
            ("run", self.run_root, re.compile(re.escape(str(self.run_root)) + tail)),
        ]
        self._pytest_run = re.compile(re.escape(str(self.root)) + r"/(pytest-of-[^/\s]+/pytest-\d+)")
        self._base_state = state
        self._base_documents = list(documents)
        self._base_task_status = task_status
        self.documents: list[str] = list(self._base_documents)
        self.mentioned: set[str] = set()
        self.pressure = pressure
        self.task_status: dict[str, str] = {}
        self.active_runs: set[str] = set()
        self.known_runs: set[str] = set()
        self.open_task_runs: set[str] = set()
        self._truth_unknown = False
        self._truth_error_logged = False
        self._busy: tuple[float, set[str]] = (float("-inf"), set())
        self._held: set[str] = set()  # Busy for more than an inherited variable or a registration.
        self._worktrees: set[str] = set()
        self._published_objects: set[str] | None = None
        self._project_names: set[str] | None = None
        self._project_dirs: set[str] | None = None
        self._project_top_failed = False
        self._project_top_error_logged = False
        self._in_progress_release: dict[str, Any] | None = None
        self._defer_sigterm = False
        self._sigterm_pending = False
        self.entries: list[dict[str, Any]] = []
        self.kept: dict[str, int] = {}
        self.errors: list[str] = []
        self.removed = 0
        self.copies = 0
        self.bytes = 0
        self.truncated = False
        self._refresh_runtime_truth()

    @staticmethod
    def _open_task_runs(state: dict[str, Any], task_status: dict[str, str]) -> set[str]:
        """ALL runs (every round, every agent) belonging to any non-terminal task on the board."""
        workers = state.get("workers") or {}
        if not isinstance(workers, dict):
            return set()
        protected: set[str] = set()
        for run_id, worker in workers.items():
            if not isinstance(worker, dict):
                protected.add(str(run_id))
                continue
            task = str(worker.get("task_id") or "").strip()
            if task and task in task_status and task_status[task] not in TERMINAL_TASK_STATUSES:
                protected.add(str(run_id))
        return protected

    def _refresh_runtime_truth(self) -> bool:
        """Reload runtime state and board status when file-backed; fail closed on errors."""
        try:
            docs = list(self._base_documents)
            if self.state_file is not None:
                state_text = self.state_file.read_text(encoding="utf-8")
                state = json.loads(state_text)
                docs.append(state_text)
            else:
                state = self._base_state
            if not isinstance(state, dict):
                raise ValueError("runtime state must be a JSON object")
            workers = state.get("workers")
            if workers is not None and not isinstance(workers, dict):
                raise ValueError("runtime state workers must be a JSON object")
            if self.status_file is not None:
                status_text = self.status_file.read_text(encoding="utf-8")
                status_doc = json.loads(status_text)
                docs.append(status_text)
                if not isinstance(status_doc, dict):
                    raise ValueError("status file must be a JSON object")
                tasks = status_doc.get("tasks")
                if tasks is not None and not isinstance(tasks, list):
                    raise ValueError("status file tasks must be a list")
                task_status: dict[str, str] = {}
                for task in tasks or []:
                    if not isinstance(task, dict):
                        raise ValueError("status file task entry must be a JSON object")
                    tid = str(task.get("id") or "").strip()
                    if tid:
                        task_status[tid] = str(task.get("status") or "").strip().lower()
            else:
                raw_map = self._base_task_status
                if raw_map is None:
                    task_status = {}
                elif not isinstance(raw_map, dict):
                    raise ValueError("task_status must be a dict")
                else:
                    task_status = {
                        str(k).strip(): str(v or "").strip().lower()
                        for k, v in raw_map.items()
                        if str(k).strip()
                    }
        except (OSError, ValueError, TypeError) as exc:
            self._truth_unknown = True
            if not self._truth_error_logged:
                self._truth_error_logged = True
                self.errors.append(f"runtime_truth_unknown: {type(exc).__name__}: {exc}"[:240])
            return False

        workers_map = state.get("workers") or {}
        self._truth_unknown = False
        self.documents = docs
        self.mentioned = {name for text in docs for name in self._names(text)}
        self.task_status = task_status
        self.active_runs = {
            str(run_id)
            for run_id, worker in workers_map.items()
            if not isinstance(worker, dict)
            or str(worker.get("status") or "").strip().lower() not in TERMINAL_WORKER_STATUSES
        }
        self.known_runs = {
            str(run_id)
            for run_id, worker in workers_map.items()
            if isinstance(worker, dict)
            and str(worker.get("status") or "").strip().lower() in TERMINAL_WORKER_STATUSES
        }
        self.open_task_runs = self._open_task_runs(state, task_status)
        return True

    def _entry_protection_reason(
        self,
        place: str,
        path: Path,
        name: str,
        *,
        allow_leftover_db: bool,
        refresh_busy: bool = False,
        max_age: float = 30.0,
    ) -> str | None:
        """Shared precondition for whole-entry removal and partial checkout release."""
        if not self._refresh_runtime_truth():
            return "state_unknown"
        if place == "run":
            if path.name in self.active_runs:
                return "active_run"
            if path.name in self.open_task_runs:
                return "open_task"
        busy_names = self.busy(refresh=refresh_busy, max_age=max_age)
        if name in self._held:
            return "in_use"
        if not allow_leftover_db and name in busy_names:
            return self._busy_reason(name)
        return None

    def _path_is_mentioned(self, target: Path) -> bool:
        """True when `target` (raw or resolved) is named in board/runtime documents."""
        candidates = {str(target)}
        try:
            candidates.add(str(target.resolve(strict=False)))
        except OSError:
            pass
        return any(cand in text for cand in candidates for text in self.documents)

    # -- evidence that something still needs an entry

    def _names(self, text: str) -> set[str]:
        names = {f"{place}/{name}" for place, _root, pattern in self._patterns for name in pattern.findall(text)}
        return names | {f"tmp/{name}" for name in self._pytest_run.findall(text)}

    def _entry_from_path(self, raw_path: str) -> set[str]:
        candidates = [raw_path]
        try:
            resolved = str(Path(raw_path).resolve(strict=False))
        except OSError:
            resolved = raw_path
        if resolved != raw_path:
            candidates.append(resolved)
        found: set[str] = set()
        for target in candidates:
            for place, root, _pattern in self._patterns:
                prefix = f"{root}/"
                if not target.startswith(prefix):
                    continue
                rest = target[len(prefix):]
                top = rest.split("/", 1)[0]
                if not top:
                    continue
                # A real path, so unlike free text it may contain spaces.
                found.add(f"{place}/{top}")
                if place == "tmp" and "/" in rest:
                    parts = rest.split("/", 2)
                    if parts[0].startswith("pytest-of-") and re.fullmatch(r"pytest-\d+", parts[1]):
                        found.add(f"tmp/{parts[0]}/{parts[1]}")
        return found

    def busy(self, *, refresh: bool = False, max_age: float = 30.0) -> set[str]:
        """Entries a live process refers to, at most `max_age` seconds old unless refreshed."""
        taken, names = self._busy
        if not refresh and time.monotonic() - taken < max_age:
            return names
        names = set()
        inherited: set[str] = set()
        own = str(os.getpid())
        for process in self.proc.iterdir():
            if not process.name.isdigit() or process.name == own:
                continue
            texts: list[str] = []
            for name in ("cmdline", "environ"):
                try:
                    text = (process / name).read_bytes().decode("utf-8", "replace")
                except OSError:
                    continue
                if name == "environ" and _leftover_database(process):
                    inherited |= self._names(text)
                else:
                    texts.append(text)
            links = [process / "cwd", process / "exe"]
            try:
                links.extend((process / "fd").iterdir())
            except OSError:
                pass
            for link in links:
                try:
                    target = os.readlink(link)
                except OSError:
                    continue
                texts.append(target)
                names |= self._entry_from_path(target)
            for text in texts:
                names |= self._names(text)
        self._held = names
        names = names | inherited | self._registered_worktrees()
        self._busy = (time.monotonic(), names)
        return names

    def _busy_reason(self, name: str) -> str:
        if name in self._held:
            return "in_use"
        if any(name in self._entry_from_path(path) for path in self._worktrees):
            return "worktree"
        return "leftover_database"

    def _registered_worktrees(self) -> set[str]:
        result = subprocess.run(
            ["git", "-C", str(self.repo_root), "worktree", "list", "--porcelain"],
            capture_output=True, text=True, check=False, timeout=60,
        )
        if result.returncode != 0:
            # Without the list a live worktree looks like litter. Stop.
            raise RuntimeError(f"cannot list worktrees: {result.stderr.strip()[:160]}")
        names: set[str] = set()
        self._worktrees = set()
        for line in result.stdout.splitlines():
            if not line.startswith("worktree "):
                continue
            worktree_path = line.removeprefix("worktree ")
            self._worktrees.add(worktree_path)
            names |= self._entry_from_path(worktree_path) | self._names(line)
        return names

    def inspect(self, path: Path, cutoff: float) -> tuple[float, int, list[Path], bool]:
        """(newest change, bytes, git entries, holds a mount), stopping at `cutoff`.

        Uses ctime as well as mtime: a freshly unpacked archive carries the
        old mtimes of its contents.
        """
        info = path.lstat()
        newest = max(info.st_mtime, info.st_ctime)
        size = info.st_blocks * 512
        repos: list[Path] = []
        if not stat.S_ISDIR(info.st_mode):
            return newest, size, repos, False
        pending = [path]
        while pending and newest <= cutoff:
            directory = pending.pop()
            try:
                children = list(os.scandir(directory))
            except FileNotFoundError:
                continue
            for child in children:
                try:
                    child_info = child.stat(follow_symlinks=False)
                except FileNotFoundError:
                    continue
                if child_info.st_dev != info.st_dev:
                    return newest, size, repos, True
                newest = max(newest, child_info.st_mtime, child_info.st_ctime)
                size += child_info.st_blocks * 512
                if child.name == ".git":
                    repos.append(Path(child.path))
                if stat.S_ISDIR(child_info.st_mode):
                    pending.append(Path(child.path))
        return newest, size, repos, False

    def _scan_entry_safety(self, path: Path) -> tuple[bool, bool, list[Path], bool]:
        """Inspect a directory for protected bodies, external symlinks, and non-git checkouts.

        Returns `(has_protected_body, has_external_symlink, non_git_checkouts, scan_failed)`.
        Never opens files and never follows symlinks.
        """
        top = self._project_top()
        top_dirs = self._project_top_dirs()
        if self._project_top_failed:
            return False, False, [], True
        has_protected = False
        has_external_symlink = False
        non_git_checkouts: list[Path] = []
        scan_failed = False
        pending = [path]
        while pending:
            directory = pending.pop()
            try:
                children = list(os.scandir(directory))
            except FileNotFoundError:
                continue
            except OSError:
                scan_failed = True
                continue
            names: set[str] = set()
            dir_names: set[str] = set()
            subdirs: list[Path] = []
            for child in children:
                child_path = Path(child.path)
                names.add(child.name)
                try:
                    if in_protected_body_domain(child_path.relative_to(path)):
                        has_protected = True
                        continue
                    child_info = child.stat(follow_symlinks=False)
                except FileNotFoundError:
                    continue
                except OSError:
                    scan_failed = True
                    continue
                if stat.S_ISLNK(child_info.st_mode):
                    if _symlink_escapes(child_path, path):
                        has_external_symlink = True
                    continue
                if stat.S_ISDIR(child_info.st_mode):
                    dir_names.add(child.name)
                    if child.name != ".git":
                        subdirs.append(child_path)
            if ".git" not in names and self._is_non_git_checkout(names, dir_names, top=top, top_dirs=top_dirs):
                non_git_checkouts.append(directory)
                continue
            pending.extend(subdirs)
        return has_protected, has_external_symlink, non_git_checkouts, scan_failed

    def linked_worktree(self, git_entry: Path, entry: Path) -> bool:
        """True when removing `entry` would break a worktree link that leaves it."""
        def outside(target: Path) -> bool:
            resolved = target.resolve(strict=False)
            return resolved.exists() and resolved != entry and entry not in resolved.parents

        try:
            if git_entry.is_symlink():
                return True
            if git_entry.is_file():
                text = git_entry.read_text(encoding="utf-8", errors="replace").strip()
                return text.startswith("gitdir:") and outside(
                    git_entry.parent / text.partition(":")[2].strip()
                )
            for link in (git_entry / "worktrees").glob("*/gitdir"):
                target_text = link.read_text(encoding="utf-8", errors="replace").strip()
                if target_text and outside(link.parent / target_text):
                    return True
            return False
        except OSError:
            return True

    def unsaved_git(self, checkout: Path) -> bool:
        """Work that exists nowhere else, or a repository that cannot tell us."""
        try:
            if git_metadata_source_refusal(checkout) is not None:
                return True
            status = self._git(
                "-C", str(checkout), "status", "--porcelain", "--untracked-files=normal", "--ignored",
            )
            if status.returncode != 0:
                return True
            for line in status.stdout.splitlines():
                if not line.startswith("!! ") or line[3:].rstrip("/").rsplit("/", 1)[-1] not in REBUILDABLE_DIRS:
                    return True
            flags = self._git("-C", str(checkout), "ls-files", "-v", "-z")
            if flags.returncode != 0:
                return True
            marked = (item[2:] for item in flags.stdout.split("\0") if item and not item.startswith("H "))
            if any(os.path.lexists(checkout / file) for file in marked):
                return True
            for args in (
                ["log", "--oneline", "-1", "HEAD", "--branches", "--not", "--remotes"],
                ["stash", "list"],
            ):
                result = self._git("-C", str(checkout), *args)
                if result.returncode != 0 or result.stdout.strip():
                    return True
        except (OSError, subprocess.SubprocessError):
            return True
        return False

    # -- decisions

    def keep(self, reason: str) -> None:
        self.kept[reason] = self.kept.get(reason, 0) + 1

    def consider(self, path: Path, name: str) -> bool:
        """Remove `path` when nothing needs it. `name` is its "<place>/<entry>".

        Returns True only when whole-entry removal was deferred so `release_checkouts`
        can prove and release embedded non-git project checkouts file by file.
        """
        place, _slash, _entry = name.partition("/")
        now = time.time()
        reason = self._entry_protection_reason(place, path, name, allow_leftover_db=False)
        if reason is not None:
            self.keep(reason)
            return False
        initial = path.lstat()
        cutoff = now - self.settings["idle_hours"] * 3600.0
        newest, size, repos, mounted = self.inspect(path, cutoff)
        if newest > cutoff:
            self.keep("recent")
            return False
        if mounted:
            self.keep("mount")
            return False
        if any(self.linked_worktree(repo, path) for repo in repos):
            self.keep("git_worktree")
            return False
        # Age never waives mention or unsaved-git protection.
        if name in self.mentioned:
            self.keep("mentioned")
            return False
        if any(self.unsaved_git(repo.parent) for repo in repos):
            self.keep("unsaved_git")
            return False
        if stat.S_ISDIR(initial.st_mode):
            has_protected, has_external_symlink, non_git_checkouts, scan_failed = self._scan_entry_safety(path)
            if scan_failed:
                self.keep("unknown")
                return False
            if non_git_checkouts:
                return True
            if has_protected:
                self.keep("protected_body")
                return False
            if has_external_symlink:
                self.keep("external_symlink")
                return False
        reason = self._entry_protection_reason(place, path, name, allow_leftover_db=False, refresh_busy=True)
        if reason is not None:
            self.keep(reason)
            return False
        if name in self.mentioned:
            self.keep("mentioned")
            return False
        current = path.lstat()
        if (
            current.st_dev, current.st_ino, current.st_mode, current.st_mtime_ns, current.st_ctime_ns,
        ) != (
            initial.st_dev, initial.st_ino, initial.st_mode, initial.st_mtime_ns, initial.st_ctime_ns,
        ):
            self.keep("recent")
            return False
        if self.apply:
            self._remove(path)
            if os.path.lexists(path):
                self.errors.append(f"{name}: not fully removed")
                self.keep("failed")
                return False
        self.removed += 1
        self.bytes += size
        entry = {"name": name, "bytes": size, "idle_hours": round((now - newest) / 3600, 1)}
        self.entries.append(entry)
        self._append_log(entry)
        return False

    # -- finished checkouts inside an entry that stays

    def _git(self, *args: str, timeout: float = 120.0) -> subprocess.CompletedProcess[str]:
        # A partial clone would otherwise download what it only needs to name.
        return subprocess.run(
            ["git", "--no-optional-locks", *args], capture_output=True, text=True, errors="replace",
            check=False, timeout=timeout, env={**os.environ, "GIT_NO_LAZY_FETCH": "1"},
        )

    def _published(self) -> set[str]:
        """Every object a pushed commit holds; empty, so nothing matches, when git cannot say."""
        if self._published_objects is None:
            self._published_objects = set()
            try:
                result = self._git(
                    "-C", str(self.repo_root), "rev-list", "--objects", "--missing=allow-promisor",
                    "--remotes=origin", timeout=600,
                )
                if result.returncode != 0:
                    raise OSError(result.stderr.strip()[:160])
                self._published_objects = {line.split(" ", 1)[0] for line in result.stdout.splitlines()}
            except (OSError, subprocess.SubprocessError) as exc:
                self.errors.append(f"cannot list pushed objects: {exc}"[:240])
        return self._published_objects

    def _load_project_tree(self) -> None:
        if self._project_names is not None and self._project_dirs is not None:
            return
        self._project_names = set()
        self._project_dirs = set()
        try:
            result = self._git("-C", str(self.repo_root), "ls-tree", "HEAD")
            if result.returncode != 0:
                raise OSError(result.stderr.strip()[:160] or f"ls-tree exited {result.returncode}")
            for line in result.stdout.splitlines():
                header, sep, entry_name = line.partition("\t")
                if not sep or not entry_name:
                    continue
                self._project_names.add(entry_name)
                parts = header.split()
                if len(parts) >= 2 and parts[1] == "tree":
                    self._project_dirs.add(entry_name)
            self._project_top_failed = False
        except (OSError, subprocess.SubprocessError) as exc:
            self._project_top_failed = True
            if not self._project_top_error_logged:
                self._project_top_error_logged = True
                self.errors.append(f"cannot list project tree: {exc}"[:240])

    def _project_top(self) -> set[str]:
        self._load_project_tree()
        return self._project_names or set()

    def _project_top_dirs(self) -> set[str]:
        self._load_project_tree()
        return self._project_dirs or set()

    @staticmethod
    def _is_non_git_checkout(
        names: set[str],
        dir_names: set[str],
        *,
        top: set[str],
        top_dirs: set[str],
    ) -> bool:
        """True when a directory matches the project top-level layout (or its partial skeleton)."""
        if top and 2 * len(names & top) > len(top):
            return True
        if len(top_dirs) >= 2 and 2 * len(dir_names & top_dirs) >= len(top_dirs):
            return True
        return False

    def _checkouts(self, path: Path) -> Iterator[tuple[Path, bool]]:
        """(directory, has its own .git) for each project checkout inside `path`."""
        top = self._project_top()
        top_dirs = self._project_top_dirs()
        if self._project_top_failed:
            return
        pending = [path]
        while pending:
            directory = pending.pop()
            try:
                children = list(os.scandir(directory))
            except OSError:
                continue
            names = {child.name for child in children}
            dir_names = set()
            subdirs: list[Path] = []
            for child in children:
                try:
                    if child.is_dir(follow_symlinks=False):
                        dir_names.add(child.name)
                        if child.name != ".git":
                            subdirs.append(Path(child.path))
                except OSError:
                    continue
            if ".git" in names:
                yield directory, True
            elif self._is_non_git_checkout(names, dir_names, top=top, top_dirs=top_dirs):
                yield directory, False
            else:
                pending.extend(subdirs)

    def release_checkouts(self, place: str, path: Path) -> None:
        """Give back the checkouts in an entry that `consider` kept."""
        name = f"{place}/{path.name}"
        if path.is_symlink() or not path.is_dir():
            return
        if self._entry_protection_reason(place, path, name, allow_leftover_db=True) is not None:
            return
        self._load_project_tree()
        if self._project_top_failed:
            return
        # Only a recorded terminal run is known to have ended; anything else has to look abandoned.
        ended = place == "run" and path.name in self.known_runs
        idle_hours = min(COPY_IDLE_HOURS, self.settings["idle_hours"]) if ended else self.settings["idle_hours"]
        for root, own_git in self._checkouts(path):
            if self._out_of_time():
                return
            if self._entry_protection_reason(place, path, name, allow_leftover_db=True) is not None:
                return
            if root.is_symlink():
                continue
            if self._path_is_mentioned(root):
                self.keep("checkout_mentioned")
                continue
            cutoff = time.time() - idle_hours * 3600.0
            newest, size, _repos, mounted = self.inspect(root, cutoff)
            if newest > cutoff or mounted:
                self.keep("checkout_recent")
                continue
            if own_git:
                # Elsewhere a registered worktree may be somebody's desk.
                if place != "run" or str(root) not in self._worktrees:
                    continue
                files, kept_files = 0, 0
                if not self._release_worktree(place, path, root, name):
                    self.keep("checkout_unsaved")
                    continue
            else:
                files, size, kept_files = self._release_files(place, path, root, name)
                if not files:
                    continue
            self.copies += 1
            self.bytes += size
            checkout_name = name if root == path else f"{name}/{root.relative_to(path)}"
            entry = {
                "name": checkout_name,
                "bytes": size,
                "checkout": "worktree" if own_git else "files",
                "files": files,
                "kept_files": kept_files,
            }
            self.entries.append(entry)
            self._append_log(entry)

    def _release_worktree(self, place: str, entry_path: Path, root: Path, name: str) -> bool:
        """Let git remove a clean worktree of a pushed commit. Git refuses a locked or changed one."""
        try:
            if git_metadata_source_refusal(root) is not None:
                return False
            initial = root.lstat()
            status = self._git(
                "-C", str(root), "status", "--porcelain", "--untracked-files=normal", "--ignored",
            )
            # A file marked assume-unchanged or skip-worktree hides its changes from
            # status. One that was never checked out has none.
            flags = self._git("-C", str(root), "ls-files", "-v", "-z")
            head = self._git("-C", str(root), "rev-parse", "--verify", "HEAD")
            if status.returncode or flags.returncode or head.returncode:
                return False
            for line in status.stdout.splitlines():
                if not line.startswith("!! ") or line[3:].rstrip("/").rsplit("/", 1)[-1] not in REBUILDABLE_DIRS:
                    return False
            marked = (item[2:] for item in flags.stdout.split("\0") if item and not item.startswith("H "))
            if any(os.path.lexists(root / file) for file in marked):
                return False
            if head.stdout.strip() not in self._published():
                return False
            if self._entry_protection_reason(place, entry_path, name, allow_leftover_db=True, refresh_busy=True) is not None:
                return False
            if self._path_is_mentioned(root):
                return False
            current = root.lstat()
            if (
                current.st_dev, current.st_ino, current.st_mode, current.st_mtime_ns, current.st_ctime_ns,
            ) != (
                initial.st_dev, initial.st_ino, initial.st_mode, initial.st_mtime_ns, initial.st_ctime_ns,
            ):
                return False
            if not self.apply:
                return True
            return self._git("-C", str(self.repo_root), "worktree", "remove", str(root)).returncode == 0
        except (OSError, subprocess.SubprocessError):
            return False

    def flush_interrupted_release(self) -> None:
        """Persist an honest partial audit line if SIGTERM lands mid-checkout release."""
        state = self._in_progress_release
        if not state or state.get("flushed") or state.get("files", 0) <= 0:
            return
        state["flushed"] = True
        remaining_kept = int(state["kept_files"]) + max(0, int(state["total_proven"]) - int(state["processed"]))
        entry = {
            "name": state["name"],
            "bytes": int(state["bytes"]),
            "checkout": state["checkout"],
            "files": int(state["files"]),
            "kept_files": remaining_kept,
            "partial": True,
        }
        self._append_log(entry)

    def _raise_pending_sigterm(self) -> None:
        if not self._sigterm_pending:
            return
        self._sigterm_pending = False
        self.flush_interrupted_release()
        signal.signal(signal.SIGTERM, signal.SIG_DFL)
        os.kill(os.getpid(), signal.SIGTERM)

    def _release_files(self, place: str, entry_path: Path, root: Path, name: str) -> tuple[int, int, int]:
        """(files removed, bytes, files kept). Whatever no pushed commit holds stays where it is.

        Comparing takes minutes on a busy host and deleting a second, so all of
        the comparing comes first and a run that returns meanwhile loses nothing.
        """
        published = self._published()
        proven: list[tuple[Path, os.stat_result]] = []
        removed = size = kept = 0
        directories: list[Path] = []
        pending = [root]
        while pending and published:
            directory = pending.pop()
            try:
                children = list(os.scandir(directory))
            except OSError:
                kept += 1
                continue
            if any(child.name == ".git" for child in children):
                continue  # A checkout of its own: its state is more than its files.
            directories.append(directory)
            for child in children:
                path = Path(child.path)
                if in_protected_body_domain(path.relative_to(root)):
                    kept += 1  # Nobody may open these, not even to compare them.
                    continue
                try:
                    if child.is_dir(follow_symlinks=False):
                        if child.name not in REBUILDABLE_DIRS or child.name == "__pycache__":
                            pending.append(path)
                        continue
                    info = path.lstat()
                    if stat.S_ISLNK(info.st_mode):
                        if _symlink_escapes(path, root):
                            kept += 1
                            continue
                    elif not stat.S_ISREG(info.st_mode):
                        kept += 1
                        continue
                    compiled = (
                        stat.S_ISREG(info.st_mode)
                        and directory.name == "__pycache__"
                        and child.name.endswith(".pyc")
                    )
                    if not compiled and _blob_id(path, info) not in published:
                        kept += 1
                        continue
                    proven.append((path, info))
                except OSError:
                    kept += 1
        if proven:
            if (
                self._entry_protection_reason(place, entry_path, name, allow_leftover_db=True, refresh_busy=True) is not None
                or self._path_is_mentioned(root)
            ):
                return 0, 0, len(proven) + kept
        checkout_name = name if root == entry_path else f"{name}/{root.relative_to(entry_path)}"
        release_state: dict[str, Any] = {
            "name": checkout_name,
            "checkout": "files",
            "files": 0,
            "bytes": 0,
            "kept_files": kept,
            "total_proven": len(proven),
            "processed": 0,
            "flushed": False,
        }
        self._in_progress_release = release_state
        interrupted = False
        exc_occurred = False
        processed = 0
        try:
            for idx, (path, info) in enumerate(proven):
                if self._out_of_time():
                    kept += len(proven) - idx
                    interrupted = True
                    break
                if (
                    self._entry_protection_reason(place, entry_path, name, allow_leftover_db=True, max_age=5.0) is not None
                    or self._path_is_mentioned(root)
                ):
                    kept += len(proven) - idx
                    interrupted = True
                    break
                try:
                    now = path.lstat()
                    if (
                        now.st_dev, now.st_ino, now.st_mode, now.st_size, now.st_mtime_ns, now.st_ctime_ns,
                    ) != (
                        info.st_dev, info.st_ino, info.st_mode, info.st_size, info.st_mtime_ns, info.st_ctime_ns,
                    ):
                        kept += 1
                        processed += 1
                        release_state["kept_files"] = kept
                        release_state["processed"] = processed
                        continue
                    self._defer_sigterm = True
                    unlinked_ok = False
                    try:
                        if self.apply:
                            path.unlink()
                        unlinked_ok = True
                    finally:
                        if unlinked_ok:
                            removed += 1
                            if info.st_nlink == 1:
                                size += info.st_blocks * 512
                            processed += 1
                            release_state["files"] = removed
                            release_state["bytes"] = size
                            release_state["processed"] = processed
                        self._defer_sigterm = False
                    if self._sigterm_pending:
                        self._raise_pending_sigterm()
                except OSError:
                    kept += 1
                    processed += 1
                    release_state["kept_files"] = kept
                    release_state["processed"] = processed
                    if self._sigterm_pending:
                        self._raise_pending_sigterm()
                    continue
        except BaseException:
            exc_occurred = True
            raise
        finally:
            self._in_progress_release = None
            if exc_occurred and removed > 0 and not release_state["flushed"]:
                release_state["flushed"] = True
                remaining_kept = kept + max(0, len(proven) - processed)
                self.copies += 1
                self.bytes += size
                entry = {
                    "name": checkout_name,
                    "bytes": size,
                    "checkout": "files",
                    "files": removed,
                    "kept_files": remaining_kept,
                    "partial": True,
                }
                self.entries.append(entry)
                self._append_log(entry)
        if self.apply:
            top_dirs = self._project_top_dirs()
            keep_skeleton = (kept > 0 or interrupted) and len(top_dirs) >= 2
            for directory in reversed(directories):
                if keep_skeleton and directory.parent == root and directory.name in top_dirs:
                    continue
                try:
                    directory.rmdir()
                except OSError:
                    pass  # It still holds a file that was kept.
        return removed, size, kept

    def _append_log(self, entry: dict[str, Any]) -> None:
        """Append and flush one audit line immediately so SIGTERM cannot erase history."""
        if self.report_dir is None:
            return
        log = self.report_dir / f"{datetime.now(UTC):%Y%m%d}.jsonl"
        line = json.dumps({"ts": utc_now(), "applied": self.apply, **entry}) + "\n"
        try:
            with log.open("a", encoding="utf-8") as handle:
                handle.write(line)
                handle.flush()
        except OSError as exc:
            self.errors.append(f"sweep_log: {exc}")

    @staticmethod
    def _remove(path: Path) -> None:
        if path.is_symlink() or not path.is_dir():
            path.unlink(missing_ok=True)
            return

        def retry(function: Any, failed: str, exc: BaseException) -> None:
            # Module caches and pytest leave read-only directories behind.
            if isinstance(exc, FileNotFoundError):
                return
            try:
                for target in (os.path.dirname(failed), failed):
                    if target.startswith(str(path)) and not os.path.islink(target):
                        os.chmod(target, 0o700)
                if function in (os.unlink, os.rmdir):
                    function(failed)
                else:
                    shutil.rmtree(failed, ignore_errors=True)
            except OSError:
                pass  # Reported by the caller's existence check.

        # As text: rmtree hands its own argument back to `retry` unchanged.
        shutil.rmtree(str(path), onexc=retry)

    def _pytest_runs(self, base: Path) -> None:
        try:
            children = list(base.iterdir())
        except FileNotFoundError:
            return
        except OSError as exc:
            self.errors.append(f"tmp/{base.name}: {exc}")
            self.keep("failed")
            return
        runs = sorted(
            (path for path in children
             if re.fullmatch(r"pytest-\d+", path.name) and path.is_dir() and not path.is_symlink()),
            key=lambda path: int(path.name.partition("-")[2]),
            reverse=True,
        )
        for path in runs[max(1, self.settings["pytest_keep_runs"]):]:
            if self._out_of_time():
                return
            self._guarded(path, f"tmp/{base.name}/{path.name}")

    def _guarded(self, path: Path, name: str) -> None:
        before = self.removed
        place, _slash, entry = name.partition("/")
        try:
            reason = self._entry_protection_reason(place, path, name, allow_leftover_db=True)
            if reason is not None:
                self.keep(reason)
                return
            deferred = self.consider(path, name)
            if self.removed == before:
                if entry == path.name:
                    self.release_checkouts(place, path)
                if deferred and os.path.lexists(path):
                    self.keep("checkout_unsaved")
        except FileNotFoundError:
            pass
        except OSError as exc:
            self.errors.append(f"{name}: {exc}")
            self.keep("failed")

    def _out_of_time(self) -> bool:
        if time.monotonic() >= self.deadline:
            self.truncated = True
        return self.truncated

    def _entries(self) -> list[tuple[str, Path]]:
        """Own entries of both places, oldest first, so a cut-off sweep still progresses."""
        found: list[tuple[float, str, Path]] = []
        for place, root, _pattern in self._patterns:
            if not root.is_dir():
                continue
            for child in os.scandir(root):
                try:
                    info = child.stat(follow_symlinks=False)
                except FileNotFoundError:
                    continue
                mode = info.st_mode
                if info.st_uid == self.uid and (stat.S_ISDIR(mode) or stat.S_ISREG(mode) or stat.S_ISLNK(mode)):
                    found.append((info.st_mtime, place, Path(child.path)))
        # Near the limit, run scratch goes first: that is where the checkouts are.
        found.sort(key=lambda item: (self.pressure and item[1] != "run", item))
        return [(place, path) for _mtime, place, path in found]

    def run(self) -> dict[str, Any]:
        # Only the temp root is an operator's choice. The run root is derived from
        # the state file, exactly as the adapters that create it derive it.
        if not self._configured_root.is_absolute():
            raise RuntimeError(f"scratch root must be absolute: {self._configured_root}")
        problem = _unsafe_root(self.root, [Path.home(), self.repo_root, self.run_root])
        if problem:
            raise RuntimeError(problem)
        pytest_base = f"pytest-of-{getpass.getuser()}"
        exclude = [*DEFAULT_EXCLUDE, *self.settings["exclude"]]
        for place, path in self._entries():
            if self._out_of_time():
                break
            name = path.name
            if place == "run":
                self._guarded(path, f"run/{name}")
            elif name == pytest_base:
                if path.is_dir() and not path.is_symlink():
                    self._pytest_runs(path)
            elif any(fnmatch.fnmatchcase(name, pattern) for pattern in exclude):
                self.keep("excluded")
            else:
                self._guarded(path, f"tmp/{name}")
        return {
            "finished_at": utc_now(),
            "applied": self.apply,
            "removed": self.removed,
            "copies": self.copies,
            "bytes": self.bytes,
            "kept": self.kept,
            "truncated": self.truncated,
            "error_count": len(self.errors),
            "errors": self.errors[:10],
        }


def prune_build_cache() -> str:
    """Drop container build cache nothing used lately. The builder keeps what a build is using."""
    try:
        result = subprocess.run(
            # --force only answers the confirmation prompt.
            ["docker", "builder", "prune", "--force", "--filter", f"until={BUILD_CACHE_UNUSED}"],
            capture_output=True, text=True, errors="replace", check=False, timeout=600,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return f"failed: {exc}"[:160]
    lines = (result.stdout if result.returncode == 0 else f"failed: {result.stderr}").strip().splitlines()
    return " ".join(lines[-1].split())[:160] if lines else ""


def prune_sweep_logs(report_dir: Path, retention_days: float) -> None:
    """Remove expired daily sweep audit logs."""
    cutoff = time.time() - retention_days * 86400.0
    for old in report_dir.glob("[0-9]*.jsonl"):
        try:
            mtime = old.stat().st_mtime
        except FileNotFoundError:
            continue
        if mtime < cutoff:
            old.unlink(missing_ok=True)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--request", type=json.loads, help="set by the supervisor")
    parser.add_argument("--apply", action="store_true", help="delete; needs --request")
    args = parser.parse_args()
    if args.apply and not args.request:
        parser.error("--apply needs --request")
    if args.request:
        request = args.request
    else:
        config = load_config()
        request = {
            "settings": worker_scratch_cleanup_settings(config),
            "repo_root": str(repo_root_for_config(config)),
            "run_scratch_root": str(run_scratch_root(config)),
            "state_file": str(config_path(config, "state_file")),
            "status_file": str(config_path(config, "status_file")),
        }
    report_dir = Path(request["report_dir"]) if args.apply else None
    lock = None
    if report_dir:
        report_dir.mkdir(parents=True, exist_ok=True)
        lock = (report_dir / "sweep.lock").open("w")
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            lock.close()
            return 0  # The previous sweep is still going.
    sweep: Sweep | None = None
    prev_sigterm = None

    def _on_sigterm(_signum: int, _frame: Any) -> None:
        if sweep is not None:
            if sweep._defer_sigterm:
                sweep._sigterm_pending = True
                return
            sweep.flush_interrupted_release()
        signal.signal(signal.SIGTERM, signal.SIG_DFL)
        os.kill(os.getpid(), signal.SIGTERM)

    try:
        os.nice(10)
        pressure = bool(request.get("pressure"))
        build_cache = {"build_cache": prune_build_cache()} if args.apply and pressure else {}
        try:
            # An unreadable state would hide which runs are alive, so it is fatal.
            state_path = Path(request["state_file"])
            status_path = Path(request["status_file"])
            documents = [state_path.read_text(encoding="utf-8"), status_path.read_text(encoding="utf-8")]
            state_data = json.loads(documents[0])
            status_data = json.loads(documents[1])
            if not isinstance(state_data, dict):
                raise ValueError("state file must be a JSON object")
            if not isinstance(status_data, dict):
                raise ValueError("status file must be a JSON object")
            sweep = Sweep(
                request["settings"],
                repo_root=Path(request["repo_root"]),
                run_root=Path(request["run_scratch_root"]),
                state=state_data,
                documents=(),
                task_status={
                    str(task.get("id")): str(task.get("status") or "").strip().lower()
                    for task in status_data.get("tasks") or [] if isinstance(task, dict)
                },
                state_file=state_path,
                status_file=status_path,
                pressure=pressure,
                apply=args.apply,
                report_dir=report_dir,
            )
            if args.apply and report_dir:
                prev_sigterm = signal.signal(signal.SIGTERM, _on_sigterm)
            report = {**sweep.run(), **build_cache}
        except Exception as exc:
            error_text = f"{type(exc).__name__}: {exc}"[:240]
            if sweep is not None:
                errors = [error_text, *sweep.errors]
                report = {
                    "finished_at": utc_now(),
                    "applied": args.apply,
                    "removed": sweep.removed,
                    "copies": sweep.copies,
                    "bytes": sweep.bytes,
                    "kept": sweep.kept,
                    "truncated": sweep.truncated,
                    "error_count": len(errors),
                    "errors": errors[:10],
                }
            else:
                report = {
                    "finished_at": utc_now(),
                    "applied": args.apply,
                    "removed": 0,
                    "bytes": 0,
                    "errors": [error_text],
                }
            if report_dir:
                write_json(report_dir / "last-report.json", report)
            print(json.dumps(report), file=sys.stderr)
            return 1
        if report_dir:
            prune_sweep_logs(report_dir, request["settings"]["log_retention_days"])
            write_json(report_dir / "last-report.json", report)
        else:
            for entry in sweep.entries:
                print(json.dumps(entry))
        print(json.dumps(report, sort_keys=True))
        return 0
    finally:
        if prev_sigterm is not None:
            signal.signal(signal.SIGTERM, prev_sigterm)
        if lock is not None:
            lock.close()


if __name__ == "__main__":
    raise SystemExit(main())
