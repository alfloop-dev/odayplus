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

Only content a pushed commit already holds is ever deleted, and only once the
card of the run that left it is done. A name, a layout or an age decides when to
look and how, never that something may go: a file no pushed commit holds stays,
and so does everything nobody can attribute to one run. Most of the space is
whole project checkouts that a review round unpacks to compare versions.
Something small beside them often keeps the entry, so once the card is done the
checkouts are given back on their own, file by file. What stays is listed item
by item in `last-kept.jsonl`. By hand, without --apply, it only lists, and
measures everything it lists:

    ORCH_STATUS_ROOT=<canonical checkout> python3 .orchestrator/scratch_cleanup.py
"""
from __future__ import annotations

import argparse
import contextlib
import errno
import fcntl
import fnmatch
import hashlib
import json
import os
import posixpath
import re
import select
import signal
import stat
import subprocess
import sys
import tempfile
import time
import urllib.parse
import uuid
from collections import Counter
from collections.abc import Callable, Iterable, Iterator
from dataclasses import dataclass, field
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
from worktree_cleanliness import (
    git_link_target,
    git_metadata_source_refusal,
    in_protected_body_domain,
    read_plain_git_file,
)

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
# Never searched: nothing in them is in a commit, so they are kept without reading them.
UNSEARCHED_DIRS = frozenset({
    "__pycache__", ".pytest_cache", ".ruff_cache", ".mypy_cache", "node_modules", ".venv", ".next",
})
# What the runner writes when the command it started has ended.
ENDED_RECEIPT_STATUSES = frozenset({"completed", "failed"})
UNDECIDED_LISTED = 20
# One candidate's share of a sweep: finding, comparing and deleting it. The process
# table is read before every single deletion, 0.1 to 0.2 seconds on a busy host,
# and the 800 largest of a checkout's 5,900 files are 90 % of it.
CANDIDATE_SECONDS = 300.0
# The list of what stays is finished after the sweep, on time of its own.
LISTING_SECONDS = 300.0
# Per-entry cap inside LISTING_SECONDS so one huge item cannot starve the rest.
LISTING_ITEM_SECONDS = 30.0
# /tmp alone holds two million files, so what nobody can attribute is not measured every hour.
MEASURE_AGAIN_SECONDS = 6 * 3600.0
LAUNCH_RETRY_SECONDS = 300.0
# Reasons that explain themselves. Whatever stays for another one is for the operator to decide.
SETTLED_REASONS = frozenset({
    "active_run", "checkout_recent", "excluded", "in_use", "mentioned", "mount",
    "not_reached", "open_task", "out_of_time", "recent", "state_unknown", "time_share",
})
# An entry outside run scratch belongs to a run only when it carries that run's id
# and dates from while that run was going.
RUN_ID = re.compile(r"(?<![A-Za-z0-9_])[A-Za-z0-9_]+-\d{8}T\d{6}Z-[0-9a-f]{8}(?![A-Za-z0-9_])")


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
        # Kept for existing configs. Age only says when to look; no age waives a protection.
        "protected_idle_hours": float(settings.get("protected_idle_hours", 72)),
        # Kept for existing configs. A pytest directory names no run, so none is deleted.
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
        interval = max(60.0, settings["interval_seconds"])
        if pressure:
            interval = min(interval, PRESSURE_INTERVAL_SECONDS)
        for key, wait in (("last_started_at", interval), ("last_launch_failed_at", LAUNCH_RETRY_SECONDS)):
            at = parse_utc_timestamp(record.get(key))
            if at is not None and (datetime.now(UTC) - at).total_seconds() < wait:
                return changed
        if not _start_sweep(config, settings, pressure=pressure):
            return changed  # The previous one is still going; this one stays due.
        record["last_started_at"] = utc_now()
        record.pop("last_launch_failed_at", None)
        if collect_error is None:
            record.pop("last_error", None)
    except (KeyError, OSError, TypeError, ValueError, subprocess.SubprocessError) as exc:
        record["last_launch_failed_at"] = utc_now()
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
        if any(report.get(key) for key in ("removed", "copies", "partial", "errors")):
            event = {
                "type": "worker_scratch_cleanup",
                "message": (
                    f"Reclaimed {report.get('removed')} leftover scratch entries and "
                    f"{report.get('copies') or 0} finished checkouts, "
                    f"{int(report.get('bytes') or 0) / (1024 ** 3):.1f} GB"
                ),
                **{key: report.get(key) for key in (
                    "removed", "copies", "partial", "bytes", "kept", "kept_list", "undecided", "errors", "truncated",
                    "build_cache",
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


def _start_sweep(config: dict[str, Any], settings: dict[str, Any], *, pressure: bool = False) -> bool:
    """Start a sweep that owns the lock from its first moment; False while another one holds it."""
    report_dir = _report_dir(config)
    report_dir.mkdir(parents=True, exist_ok=True)
    with (report_dir / "sweep.lock").open("ab") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return False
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
            "lock_fd": lock.fileno(),
        }
        with (report_dir / "stderr.log").open("w", encoding="utf-8") as stderr:
            proc = subprocess.Popen(
                [sys.executable, str(Path(__file__).resolve()), "--request", json.dumps(request), "--apply"],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=stderr,
                start_new_session=True,
                pass_fds=(lock.fileno(),),
            )
    _ACTIVE_SWEEP_PROCS.append(proc)
    return True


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


def _symlink_escapes(link: Path, boundary: Path) -> bool:
    """True when `link` points outside `boundary` or cannot be read. Never follows `link`."""
    try:
        raw = os.readlink(link)
        target = Path(os.path.join(link.parent, raw)).resolve(strict=False)
        bound = boundary.resolve(strict=False)
    except (OSError, RuntimeError):
        return True
    return target != bound and bound not in target.parents


def _hash_content(fd: int, size: int, tick: Callable[[], None]) -> str:
    """The id git gives the `size` bytes of an open file."""
    digest = hashlib.sha1(b"blob %d\0" % size, usedforsecurity=False)
    os.lseek(fd, 0, os.SEEK_SET)
    total = 0
    while chunk := os.read(fd, 1 << 20):
        tick()
        total += len(chunk)
        digest.update(chunk)
    if total != size:
        raise OSError("file size changed while reading")
    return digest.hexdigest()


def _link_id(text: str) -> str:
    content = os.fsencode(text)
    return hashlib.sha1(b"blob %d\0" % len(content) + content, usedforsecurity=False).hexdigest()


def _blob_id(path: Path, info: os.stat_result, tick: Callable[[], None] = lambda: None) -> str:
    """The id git gives this file's content, or a link's target text."""
    if stat.S_ISLNK(info.st_mode):
        return _link_id(os.readlink(path))
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    try:
        if _content_state(os.fstat(fd)) != _content_state(info):
            raise OSError(f"file changed while opening: {path}")
        return _hash_content(fd, info.st_size, tick)
    finally:
        os.close(fd)


def _content_state(info: os.stat_result) -> tuple[int, ...]:
    """Without ctime: deleting another name of the same file changes that one."""
    return (info.st_dev, info.st_ino, info.st_mode, info.st_size, info.st_mtime_ns)


def _git_mode(info: os.stat_result) -> str:
    return "120000" if stat.S_ISLNK(info.st_mode) else "100755" if info.st_mode & stat.S_IXUSR else "100644"


def _strings(content: Any) -> str:
    """Every text in a JSON document, decoded, each ended by a NUL."""
    found: list[str] = []
    pending = [content]
    while pending:
        item = pending.pop()
        if isinstance(item, str):
            found.append(item)
        elif isinstance(item, dict):
            found.extend(item)
            pending.extend(item.values())
        elif isinstance(item, list):
            pending.extend(item)
    return "\0".join([*found, ""])


def _signature(info: os.stat_result) -> tuple[int, ...]:
    return (info.st_dev, info.st_ino, info.st_mode, info.st_size, info.st_mtime_ns, info.st_ctime_ns)


def _signatures[Name: (str, Path)](paths: Iterable[Name]) -> dict[Name, tuple[int, ...] | None]:
    found: dict[Name, tuple[int, ...] | None] = {}
    for path in paths:
        try:
            found[path] = _signature(os.lstat(path))
        except FileNotFoundError:
            found[path] = None
    return found


class _Mounts:
    """Where anything is mounted. A bind mount of the same disk shows only here.

    Writing the list takes the kernel milliseconds, so it is read again only
    after the open file reports a change, which it does for every mount and unmount.
    """

    def __init__(self, path: str = "/proc/self/mountinfo") -> None:
        self._path = path
        self._watch: tuple[int, select.poll] | None = None
        self._points: list[str] = []

    def points(self) -> list[str]:
        if self._watch is None:
            handle, poll = os.open(self._path, os.O_RDONLY | os.O_CLOEXEC), select.poll()
            poll.register(handle, select.POLLPRI)
        else:
            handle, poll = self._watch
            if not poll.poll(0):
                return self._points
        self._watch = None  # Until it was read, nothing is known.
        os.lseek(handle, 0, os.SEEK_SET)
        text = b""
        while chunk := os.read(handle, 1 << 16):
            text += chunk
        self._points = [
            re.sub(r"\\([0-7]{3})", lambda match: chr(int(match[1], 8)), line.split(" ")[4])
            for line in os.fsdecode(text).splitlines()
        ]
        self._watch = (handle, poll)
        return self._points


_MOUNTS = _Mounts()


def _raise(error: OSError) -> None:
    raise error


def _holds_mount(path: Path) -> bool:
    try:
        return any(point == str(path) or point.startswith(f"{path}/") for point in _MOUNTS.points())
    except (OSError, IndexError):
        return True


@contextlib.contextmanager
def _uninterrupted() -> Iterator[None]:
    """A change on disk and its count belong together: a signal waits until both are done."""
    previous = signal.pthread_sigmask(signal.SIG_BLOCK, {signal.SIGTERM, signal.SIGINT})
    try:
        yield
    finally:
        signal.pthread_sigmask(signal.SIG_SETMASK, previous)


class _Stop(Exception):
    """A candidate used up its share, or the sweep its time."""


@dataclass
class Entry:
    """One thing directly in a scratch place, and why what is left of it stays."""

    place: str
    path: Path
    name: str
    # A reason holds for everything below its path that has no closer one.
    reasons: dict[Path, str] = field(default_factory=dict)
    deleted: set[Path] = field(default_factory=set)
    gone: bool = False

    def forget(self, root: Path) -> None:
        for path in [path for path in self.reasons if path == root or root in path.parents]:
            del self.reasons[path]


@dataclass
class Tree:
    """What a directory (or one file) holds, sorted by name and `lstat` alone; nothing was opened."""

    root: Path
    files: list[tuple[Path, os.stat_result]] = field(default_factory=list)
    # Parents before children, each with the identity it had.
    dirs: list[tuple[Path, tuple[int, int]]] = field(default_factory=list)
    # The directory around it.
    outside: dict[Path, tuple[int, int]] = field(default_factory=dict)
    kept: dict[Path, str] = field(default_factory=dict)


# A file with the state it had when a pushed commit was found to hold it, and the id of its content.
Proven = tuple[Path, os.stat_result, str]


@dataclass
class Release:
    """One deletion in progress. It is on record from before the first change until its audit line is on disk."""

    name: str
    kind: str
    root: Path
    planned: int
    kept_files: int
    compared: bool = True  # False when the time ended before all files were.
    evidence: dict[str, Any] = field(default_factory=dict)
    id: str = field(default_factory=lambda: uuid.uuid4().hex)
    files: int = 0
    dirs: int = 0
    bytes: int = 0
    started: float = field(default_factory=lambda: datetime.now(UTC).timestamp())
    checks: int = 0  # How often `_refusal` was asked, each time with a new look at the process table.
    deleted: list[str] = field(default_factory=list)
    parked_now: tuple[str, Path] | None = None

    def parked(self, number: int) -> str:
        """The name a file has for the moment between leaving its place and being deleted."""
        return _parked_name(self.id, number)

    def parked_dir(self, number: int) -> str:
        """The name an empty directory has between leaving its place and being removed."""
        return _parked_dir_name(self.id, number)


def _parked_name(release_id: str, number: int) -> str:
    return f".scratch-cleanup-{release_id}-{number}"


def _parked_dir_name(release_id: str, number: int) -> str:
    return f".scratch-cleanup-{release_id}-d{number}"


class Sweep:
    def __init__(
        self,
        settings: dict[str, Any],
        *,
        repo_root: Path,
        run_root: Path,
        state_file: Path,
        status_file: Path,
        pressure: bool = False,
        apply: bool = False,
        proc: Path = Path("/proc"),
        report_dir: Path | None = None,
        write_kept_list: bool = False,
        listing_seconds: float | None = None,
    ) -> None:
        self.settings = settings
        self._configured_root = Path(settings["root"])
        self.root = self._configured_root.resolve()
        self.run_root = run_root.resolve()
        self.repo_root = repo_root
        self.state_file = state_file
        self.status_file = status_file
        self.receipts = run_root.with_name("status")
        self.archived_tasks = status_file.parent / "ai-task-archive" / "tasks"
        self.pressure = pressure
        self.apply = apply
        self.proc = proc
        self.report_dir = report_dir
        self.write_kept_list = write_kept_list
        self.listing_seconds = listing_seconds
        self.uid = os.getuid()
        self.deadline = time.monotonic() + settings["max_runtime_seconds"]
        self._share_end = self.deadline
        # Every name is kept as "<place>/<entry>", because the two places can
        # hold entries with the same name.
        self._places = [("tmp", str(self.root)), ("run", str(self.run_root))]
        self._patterns = [
            (place, re.compile(re.escape(root) + r"/(?:\.?/)*([^/\0]+)")) for place, root in self._places
        ]
        # Other spellings of the two places, and what they stand for.
        self._aliases = [
            (f"{spelled}/", f"{root}/") for spelled, (_place, root) in zip((self._configured_root, run_root), self._places, strict=True)
            if str(spelled) != root
        ]
        self._known: dict[str, set[str]] = {}  # What each place holds. Only these names are looked for.
        # Parsed files by path, each with the signature it was read at.
        self._parsed: dict[Path, tuple[tuple[int, ...], Any]] = {}
        self.parses: Counter[str] = Counter()
        self.scans = 0
        self.workers: dict[str, Any] = {}
        self.task_status: dict[str, str] = {}
        self._texts: list[str] = []
        self._mention_answers: dict[Path, bool] = {}
        self.mentioned: set[str] = set()
        self._truth_error: str | None = None
        self._busy: tuple[float, set[str]] = (float("-inf"), set())
        self._names_in: dict[tuple[str, bytes, str | None], set[str]] = {}
        self._held: set[str] = set()
        self._use_kinds: dict[str, set[str]] = {}
        self._worktrees: set[str] = set()
        self._worktree_names: tuple[Any, set[str]] = (None, set())
        self._common_dir: Path | None = None
        self._published_objects: tuple[str, frozenset[str]] | None = None
        self._project: tuple[frozenset[str], frozenset[str]] | None = None
        self._release: Release | None = None
        self._entry: Entry | None = None
        self.progress: dict[str, dict[str, Any]] = {"visited": {}, "measured": {}, "touched": {}}
        self._blobs: dict[Path, tuple[tuple[int, ...], str]] = {}
        self.entries: list[dict[str, Any]] = []
        self.survivors: list[Entry] = []
        self.listing: list[dict[str, Any]] = []
        self.kept_list: dict[str, Any] = {}
        self.kept: dict[str, int] = {}
        self.errors: list[str] = []
        self.removed = self.copies = self.partial = self.bytes = 0
        self.truncated = False

    # -- what the board and the runtime say

    def _document(
        self, path: Path, label: str, shape: Callable[[dict[str, Any]], Any] = lambda content: content,
    ) -> tuple[Any, bool]:
        """(content, whether it was read anew). A file is parsed again only when it changed."""
        known = self._parsed.get(path)
        if known is not None and known[0] == _signature(path.stat()):
            return known[1], False
        with path.open("rb") as handle:
            before = _signature(os.fstat(handle.fileno()))
            text = handle.read().decode("utf-8")
            if _signature(os.fstat(handle.fileno())) != before:
                raise ValueError(f"{path.name} changed while it was read")
        content = json.loads(text)
        self.parses[label] += 1
        if not isinstance(content, dict):
            raise ValueError(f"{path.name} must be a JSON object")
        self._parsed[path] = (before, shape(content))
        return self._parsed[path][1], True

    def _refresh_truth(self) -> bool:
        """Bring the board and the runtime state up to date; False when either cannot be read."""
        try:
            state, state_new = self._document(self.state_file, "state")
            board, board_new = self._document(self.status_file, "board")
            if not state_new and not board_new and self._truth_error is None:
                return True
            workers = state.get("workers") or {}
            tasks = board.get("tasks") or []
            if not isinstance(workers, dict):
                raise ValueError("runtime state workers must be a JSON object")
            if not isinstance(tasks, list) or not all(isinstance(task, dict) for task in tasks):
                raise ValueError("status file tasks must be a list of JSON objects")
        except (OSError, ValueError) as exc:
            # Read both again next time: what is known may be half of a change.
            self._parsed.pop(self.state_file, None)
            self._parsed.pop(self.status_file, None)
            if self._truth_error is None:
                self._note_error(f"runtime_truth_unknown: {type(exc).__name__}: {exc}")
            self._truth_error = f"{type(exc).__name__}: {exc}"
            return False
        self._truth_error = None
        self.workers = workers
        self.task_status = {
            str(task.get("id") or "").strip(): str(task.get("status") or "").strip().lower() for task in tasks
        }
        if not self._texts:
            self._texts = ["", ""]
        for index, (content, new) in enumerate(((state, state_new), (board, board_new))):
            if new or not self._texts[index]:
                self._texts[index] = self._spelled(_strings(content))
        self.mentioned = {name for text in self._texts for name in self._names(text)}
        self._mention_answers = {}
        return True

    def _path_is_mentioned(self, target: Path, entry: Path) -> bool:
        """True when a document names `target`, something in it, or a directory around it in `entry`."""
        answer = self._mention_answers.get(target)
        if answer is None:
            around = [str(path) for path in (target, *target.parents) if path == entry or entry in path.parents]
            answer = any(
                str(target) in text
                or any(path in text and re.search(re.escape(path) + r"[/.]*(?![\w/.-])", text) for path in around)
                for text in self._texts
            )
            self._mention_answers[target] = answer
        return answer

    def _receipt(self, run_id: str) -> dict[str, Any] | None:
        """What the runner recorded about a run. History keeps 200 runs; the receipt outlives that."""
        def shape(content: dict[str, Any]) -> dict[str, Any]:
            command = content.get("command")
            return {
                **{key: content.get(key) for key in ("run_id", "status", "started_at", "finished_at")},
                "tasks": {
                    task for part in (command if isinstance(command, list) else [])
                    for task in re.findall(r"^Task ID:[ \t]*(\S+)[ \t]*$", str(part), re.MULTILINE)
                },
            }

        try:
            receipt, _text = self._document(self.receipts / f"{run_id}.json", "receipt", shape)
        except (OSError, ValueError):
            return None
        return receipt if receipt["run_id"] == run_id else None

    def _task_of(self, run_id: str) -> str | None:
        """The card a run worked on; None unless everything recorded about it agrees on one."""
        named = set((self._receipt(run_id) or {}).get("tasks") or ())
        worker = self.workers.get(run_id)
        if isinstance(worker, dict) and worker.get("task_id"):
            named.add(str(worker["task_id"]).strip())
        return named.pop() if len(named) == 1 else None

    def _status_of(self, task: str) -> str | None:
        """The card's status: from the board, else `done` when the archive holds it; None when neither knows."""
        if task in self.task_status:
            return self.task_status[task]
        if "/" in task or task.startswith("."):
            return None
        try:
            archived, _text = self._document(self.archived_tasks / f"{task}.json", "archive")
        except (OSError, ValueError):
            return None
        record = archived.get("task")
        if archived.get("task_id") == task and isinstance(record, dict) and record.get("status") == "done":
            return "done"
        return None

    def _run_ended(self, run_id: str) -> str | None:
        """Why this run may still be going; None when its receipt and the runtime both say it ended."""
        if run_id in self.workers:
            worker = self.workers[run_id]
            status = str(worker.get("status") or "").strip().lower() if isinstance(worker, dict) else ""
            if status not in TERMINAL_WORKER_STATUSES:
                return "active_run"
        receipt = self._receipt(run_id)
        if receipt is None:
            return "run_unknown"
        if receipt.get("status") in {"starting", "running"}:
            return "active_run"
        if receipt.get("status") not in ENDED_RECEIPT_STATUSES:
            return "run_unknown"
        if parse_utc_timestamp(receipt.get("finished_at")) is None or parse_utc_timestamp(receipt.get("started_at")) is None:
            return "run_unknown"
        return None

    def _run_reason(self, run_id: str) -> str | None:
        """Why what a run left must stay, the same for every round of a card and however old it is."""
        reason = self._run_ended(run_id)
        if reason is not None:
            return reason
        task = self._task_of(run_id)
        status = self._status_of(task) if task else None
        if task is None or status is None:
            return "task_unknown"
        if status != "done":
            return "open_task"
        # A later round of a closed card may still read what an earlier one left.
        if any(
            isinstance(worker, dict) and str(worker.get("task_id") or "").strip() == task
            and str(worker.get("status") or "").strip().lower() not in TERMINAL_WORKER_STATUSES
            for worker in self.workers.values()
        ):
            return "active_run"
        return None

    @staticmethod
    def _run_of(place: str, name: str) -> str | None:
        """The run an entry belongs to; None when its name does not say, or names several."""
        if place == "run":
            return name
        found = set(RUN_ID.findall(name))
        return found.pop() if len(found) == 1 else None

    def _owner_reason(self, place: str, path: Path) -> str | None:
        """Why whoever left this entry may still need it. Both places answer by the same rule."""
        run_id = self._run_of(place, path.name)
        return self._run_reason(run_id) if run_id else "owner_unknown"

    def _is_from_its_run(self, entry: Entry, tree: Tree) -> bool:
        """Outside run scratch a name is only a claim: every file must also date from while that run was going."""
        if entry.place == "run":
            return True
        receipt = self._receipt(self._run_of(entry.place, entry.path.name) or "") or {}
        started, finished = (parse_utc_timestamp(receipt.get(key)) for key in ("started_at", "finished_at"))
        return started is not None and finished is not None and all(
            started.timestamp() <= info.st_ctime <= finished.timestamp() for _path, info in tree.files
        )

    def _owner(self, place: str, path: Path) -> dict[str, Any]:
        """What is known about who left an entry; None where nothing proves it."""
        run_id = self._run_of(place, path.name)
        task = self._task_of(run_id) if run_id else None
        return {
            "run": run_id,
            "run_finished_at": (self._receipt(run_id) or {}).get("finished_at") if run_id else None,
            "task": task,
            "task_status": self._status_of(task) if task else None,
        }

    # -- evidence that something still needs an entry

    def _spelled(self, text: str) -> str:
        """The text with both places written the one way everything here compares."""
        for spelled, root in self._aliases:
            text = text.replace(spelled, root)
        return text

    def _names(self, text: str) -> set[str]:
        """The entries a text names. A name may contain spaces, so each existing one that fits counts."""
        found: set[str] = set()
        for place, pattern in self._patterns:
            known = self._known.get(place) or set()
            longest = max(map(len, known), default=0)
            for part in {match[: longest + 1] for match in pattern.findall(text)}:
                ends = [end.start() for end in re.finditer(r"[^\w-]", part)]
                found.update(f"{place}/{part[:end]}" for end in (*ends, len(part)) if part[:end] in known)
        return found

    def _expand_path_candidates(self, text: str) -> set[str]:
        """Extract possible path expressions from a single NUL-delimited argv/env field."""
        forms = {text}
        if "=" in text:
            forms.add(text.split("=", 1)[1])
        # Decode URL escapes up to twice (handles %2e%2e, %2f, %20, %252e).
        expanded = set(forms)
        for item in list(forms):
            cur = item
            for _ in range(2):
                nxt = urllib.parse.unquote(cur, errors="surrogateescape")
                if nxt == cur:
                    break
                expanded.add(nxt)
                cur = nxt
        candidates: set[str] = set()
        for item in expanded:
            if not item:
                continue
            candidates.add(item)
            # Strip shell backslash escapes for spaces/punctuation while keeping raw item.
            unescaped = re.sub(r"\\(.)", r"\1", item)
            candidates.add(unescaped)
            # Extract quoted substrings intact (preserves spaces inside quotes).
            for quoted in re.findall(r"'([^']*)'|\"([^\"]*)\"", item):
                val = quoted[0] or quoted[1]
                if val:
                    candidates.add(val)
            # Split PATH-like colon lists (keep file:// URLs intact first).
            for piece in (item, unescaped):
                if ":" in piece:
                    for part in piece.split(":"):
                        if part:
                            candidates.add(part)
                # Split on whitespace/shell separators for compound -c commands.
                for tok in re.split(r"[\s|&;()<>]+", piece):
                    tok = tok.strip("'\"")
                    if tok:
                        candidates.add(tok)
                        if "=" in tok:
                            candidates.add(tok.split("=", 1)[1].strip("'\""))
        # Strip file:// / file://localhost prefix and drop leading/trailing quotes.
        normalized: set[str] = set()
        for cand in candidates:
            cleaned = cand.strip("'\"")
            if not cleaned:
                continue
            normalized.add(cleaned)
            if cleaned.startswith("file://localhost/"):
                normalized.add(cleaned.removeprefix("file://localhost"))
            elif cleaned.startswith("file:///"):
                normalized.add(cleaned.removeprefix("file://"))
            elif cleaned.startswith("file://"):
                normalized.add(cleaned.removeprefix("file://"))
        return normalized

    def _names_from_candidate(self, raw: str, proc_cwd: str | None) -> set[str]:
        """Match original, ..-folded (including intermediate prefixes), cwd-joined, and realpath forms."""
        found: set[str] = set()
        if not raw:
            return found
        forms = [raw]
        stripped_deleted = raw.removesuffix(" (deleted)")
        if stripped_deleted != raw:
            forms.append(stripped_deleted)
        for cand in forms:
            spelled = self._spelled(cand)
            found |= self._names(spelled)
            found |= self._entry_from_path(spelled)
            # Fold .. and . and check every prefix ending at a .. segment so
            # intermediate targets (e.g. /root/a/../b/../c) are all protected.
            paths_to_fold: list[str] = [spelled]
            if not spelled.startswith("/") and proc_cwd:
                joined = posixpath.join(proc_cwd, spelled)
                paths_to_fold.append(joined)
            for p in paths_to_fold:
                sp_p = self._spelled(p)
                found |= self._names(sp_p)
                found |= self._entry_from_path(sp_p)
                if ".." in p or "/." in p or p.startswith(".") or "//" in p:
                    norm = self._spelled(posixpath.normpath(p))
                    found |= self._names(norm)
                    found |= self._entry_from_path(norm)
                    parts = p.split("/")
                    for idx, seg in enumerate(parts):
                        if seg == "..":
                            prefix = "/".join(parts[: idx + 1])
                            if prefix:
                                pf_norm = self._spelled(posixpath.normpath(prefix))
                                found |= self._names(pf_norm)
                                found |= self._entry_from_path(pf_norm)
                if p.startswith("/") and (".." in p or any(a in p for a, _r in self._aliases)):
                    with contextlib.suppress(OSError, RuntimeError, ValueError):
                        real = self._spelled(os.path.realpath(p))
                        found |= self._names(real)
                        found |= self._entry_from_path(real)
        return found

    def _names_in_process(self, data: bytes, proc_cwd: str | None = None) -> set[str]:
        """Match entries referenced by NUL-separated argv or environ bytes."""
        if not data:
            return set()
        low = data.lower()
        if (
            b"/" not in data
            and b".." not in data
            and b"\\" not in data
            and b"%2f" not in low
            and b"%2e" not in low
        ):
            return set()
        found: set[str] = set()
        for field_bytes in data.split(b"\0"):
            if not field_bytes:
                continue
            f_low = field_bytes.lower()
            if (
                b"/" not in field_bytes
                and b".." not in field_bytes
                and b"\\" not in field_bytes
                and b"%2f" not in f_low
                and b"%2e" not in f_low
            ):
                continue
            text = os.fsdecode(field_bytes)
            for cand in self._expand_path_candidates(text):
                found |= self._names_from_candidate(cand, proc_cwd)
        return found

    def _entry_from_path(self, path: str) -> set[str]:
        """The entry an absolute path lies in."""
        path = self._spelled(path)
        return {
            f"{place}/{path[len(root) + 1:].split('/', 1)[0]}" for place, root in self._places if path.startswith(f"{root}/")
        }

    def busy(self, *, refresh: bool = False) -> set[str]:
        """Entries a live process refers to. Half a minute old will do to skip one, never to delete one."""
        taken, names = self._busy
        if not refresh and time.monotonic() - taken < 30.0:
            return names
        names, use_kinds = self._process_names()
        self.scans += 1
        self._held = names
        self._use_kinds = use_kinds
        names = names | self._registered_worktrees()
        self._busy = (time.monotonic(), names)
        return names

    def _process_names(self) -> tuple[set[str], dict[str, set[str]]]:
        """(entries in use, usage category names per entry — never env contents).

        Runs before and after parking every single deletion. No process name is
        exempted from environ matching (including postgres).
        """
        names: set[str] = set()
        use_kinds: dict[str, set[str]] = {}
        own = str(os.getpid())
        known = self._names_in
        if len(known) > 50_000:
            known.clear()
        for pid in os.listdir(self.proc):
            if not pid.isdigit() or pid == own:
                continue
            process = f"{self.proc}/{pid}/"
            links, sources = ["cwd"], ["cmdline"]
            try:
                links = ["cwd", "exe", *(f"fd/{number}" for number in os.listdir(process + "fd"))]
                sources.append("environ")
            except PermissionError:
                pass  # Another account's: only its command line can be read.
            except OSError:
                links.append("exe")
                sources.append("environ")
            proc_cwd: str | None = None
            try:
                proc_cwd = os.readlink(process + "cwd").removesuffix(" (deleted)")
            except OSError:
                pass
            for link in links:
                category = "fd" if link.startswith("fd/") else link
                try:
                    target = os.readlink(process + link)
                except OSError:
                    continue
                cache_key = (category, os.fsencode(target), None)
                found = known.get(cache_key)
                if found is None:
                    found = known[cache_key] = self._names_from_candidate(target, None)
                if found:
                    names |= found
                    for item in found:
                        use_kinds.setdefault(item, set()).add(category)
            for source in sources:
                try:
                    handle = os.open(process + source, os.O_RDONLY)
                except OSError:
                    continue
                try:
                    data = b""
                    while chunk := os.read(handle, 1 << 17):
                        data += chunk
                except OSError:
                    continue
                finally:
                    os.close(handle)
                cache_key = (source, data, proc_cwd)
                found = known.get(cache_key)
                if found is None:
                    found = known[cache_key] = self._names_in_process(data, proc_cwd)
                if found:
                    names |= found
                    for item in found:
                        use_kinds.setdefault(item, set()).add(source)
        return names, use_kinds

    def _busy_reason(self, name: str) -> str:
        if name in self._held:
            return "in_use"
        if any(name in self._entry_from_path(path) for path in self._worktrees):
            return "worktree"
        return "in_use"

    def _registered_worktrees(self) -> set[str]:
        """Entries that hold a registered worktree, listed again whenever a registration changed."""
        if self._common_dir is None:
            result = self._git("-C", str(self.repo_root), "rev-parse", "--path-format=absolute", "--git-common-dir")
            if result.returncode != 0:
                raise RuntimeError(f"cannot list worktrees: {result.stderr.strip()[:160]}")
            self._common_dir = Path(result.stdout.rstrip("\n"))
        registrations = self._common_dir / "worktrees"
        try:
            found = sorted(os.listdir(registrations))
        except FileNotFoundError:
            found = []
        seen = (found, _signatures(f"{registrations}/{name}{end}" for name in found for end in ("", "/gitdir")))
        if self._worktree_names[0] == seen:
            return self._worktree_names[1]
        result = self._git("-C", str(self.repo_root), "worktree", "list", "--porcelain", "-z", timeout=60)
        if result.returncode != 0:
            # Without the list a live worktree looks like litter. Stop.
            raise RuntimeError(f"cannot list worktrees: {result.stderr.strip()[:160]}")
        self._worktrees = {
            self._spelled(line.removeprefix("worktree ")) for line in result.stdout.split("\0") if line.startswith("worktree ")
        }
        names = {name for path in self._worktrees for name in self._entry_from_path(path)}
        self._worktree_names = (seen, names)
        return names

    def _refusal(self, place: str, entry: Path, name: str, root: Path, *, whole: bool) -> str | None:
        """Why `root` in `entry` must not be touched right now.

        The one check before and after parking every file or directory deletion.
        Registered worktrees are unconditionally refused.
        """
        if not self._refresh_truth():
            return "state_unknown"
        reason = self._owner_reason(place, entry)
        if reason is not None:
            return reason
        if (whole and name in self.mentioned) or self._path_is_mentioned(root, entry):
            return "mentioned"
        if _holds_mount(root):
            return "mount"
        names = self.busy(refresh=True)
        parked_name = None
        if self._release is not None and self._release.parked_now is not None:
            parked_rel, parked_target = self._release.parked_now
            if parked_target == entry:
                parked_name = f"{place}/{parked_rel}"
        if name in (names if whole else self._held) or (parked_name is not None and parked_name in self._held):
            return self._busy_reason(name)
        if any(path == str(root) or path.startswith(f"{root}/") for path in self._worktrees):
            return "worktree"
        return None

    # -- what an entry holds

    def inspect(self, path: Path, cutoff: float) -> tuple[float, int]:
        """(newest change, bytes), stopping at the first change after `cutoff`.

        Uses ctime as well as mtime: a freshly unpacked archive carries the
        old mtimes of its contents. A directory an unfinished deletion emptied
        is no change of somebody's, or each part would wait for the next to age.
        """
        ours = [
            span for root, spans in self.progress["touched"].items()
            if root == str(path) or root.startswith(f"{path}/") for span in spans
        ]

        def changed(info: os.stat_result) -> float:
            times = [info.st_mtime, info.st_ctime]
            if ours and stat.S_ISDIR(info.st_mode):
                times = [at for at in times if not any(start <= at <= end for start, end in ours)]
            return max(times, default=0.0)

        info = path.lstat()
        newest = changed(info)
        size = info.st_blocks * 512
        pending = [path] if stat.S_ISDIR(info.st_mode) else []
        while pending and newest <= cutoff:
            self._tick()
            try:
                children = list(os.scandir(pending.pop()))
            except FileNotFoundError:
                continue
            for child in children:
                try:
                    child_info = child.stat(follow_symlinks=False)
                except FileNotFoundError:
                    continue
                newest = max(newest, changed(child_info))
                size += child_info.st_blocks * 512
                if stat.S_ISDIR(child_info.st_mode):
                    pending.append(Path(child.path))
        return newest, size

    def _relative(self, path: Path) -> str:
        """The path inside its place. Asked for every file, where `Path.relative_to` takes longer than the file."""
        text = str(path)
        for root in (str(self.run_root), str(self.root)):
            if text.startswith(f"{root}/"):
                return text[len(root) + 1:]
        raise ValueError(f"not in a scratch place: {path}")

    def _tree(self, root: Path, *, own_git: bool = False) -> Tree:
        """Sort what `root` holds into files to compare and things that stay whatever they contain."""
        tree = Tree(root)
        outside = root.parent.lstat()
        tree.outside[root.parent] = (outside.st_dev, outside.st_ino)
        pending = [root]
        while pending:
            self._tick()
            path = pending.pop()
            try:
                # Nobody may open these, not even to compare them, so the name alone settles it.
                if in_protected_body_domain(self._relative(path)):
                    tree.kept[path] = "protected_body"
                    continue
                info = path.lstat()
                if stat.S_ISLNK(info.st_mode):
                    if _symlink_escapes(path, root if path != root else root.parent):
                        tree.kept[path] = "external_symlink"
                    else:
                        tree.files.append((path, info))
                elif stat.S_ISREG(info.st_mode):
                    tree.files.append((path, info))
                elif not stat.S_ISDIR(info.st_mode):
                    tree.kept[path] = "special_file"
                elif path.name in UNSEARCHED_DIRS:
                    tree.kept[path] = "unproven"
                else:
                    names = os.listdir(path)
                    if ".git" in names and not (own_git and path == root):
                        tree.kept[path] = "git_checkout"  # Its state is more than its files.
                        continue
                    tree.dirs.append((path, (info.st_dev, info.st_ino)))
                    pending.extend(path / item for item in names if not (path == root and item == ".git"))
            except OSError:
                tree.kept[path] = "unreadable"
        return tree

    def _compare(self, tree: Tree, *, partly: bool) -> list[Proven]:
        """Every file with the id of its content, "" when it cannot be read.

        `partly` leaves half of the share for deleting, so that even a checkout
        too large for one share gets smaller each time. What was not reached
        stays, and is listed as such.
        """
        half = time.monotonic() + (self._share_end - time.monotonic()) / 2 if partly else None
        compared: list[Proven] = []
        files = sorted(tree.files, key=lambda item: item[1].st_size)
        for index, (path, info) in enumerate(files):
            try:
                self._tick(half)
                known = self._blobs.get(path)
                if known is None or known[0] != _signature(info):
                    try:
                        blob = _blob_id(path, info, lambda: self._tick(half))
                    except OSError:
                        blob = ""
                    known = self._blobs[path] = (_signature(info), blob)
            except _Stop as stop:
                if not (partly and compared and str(stop) == "time_share"):
                    raise
                tree.kept.update((later, "time_share") for later, _info in files[index:])
                break
            compared.append((path, info, known[1]))
        return compared

    def _prove(self, tree: Tree, *, partly: bool = False) -> list[Proven]:
        """The files a pushed commit holds, the largest first. The rest is kept."""
        published = self._published() if tree.files else frozenset()
        proven = []
        for item in self._compare(tree, partly=partly):
            if item[2] in published:
                proven.append(item)
            else:
                tree.kept[item[0]] = "unproven"
        return proven[::-1]  # A sweep that is cut short has freed the most.

    def _git(self, *args: str, timeout: float = 120.0) -> subprocess.CompletedProcess[str]:
        # A partial clone would otherwise download what it only needs to name.
        return subprocess.run(
            ["git", "--no-optional-locks", *args], capture_output=True, text=True, encoding="utf-8",
            errors="surrogateescape", check=False, timeout=timeout, env={**os.environ, "GIT_NO_LAZY_FETCH": "1"},
        )

    def _published(self) -> frozenset[str]:
        """Every object a pushed commit holds; empty, so nothing matches, when git cannot say."""
        try:
            refs = self._git("-C", str(self.repo_root), "for-each-ref", "--format=%(objectname) %(refname)", "refs/remotes/origin")
            if refs.returncode != 0:
                raise OSError(refs.stderr.strip()[:160])
            if self._published_objects is None or self._published_objects[0] != refs.stdout:
                started = time.monotonic()
                result = self._git(
                    "-C", str(self.repo_root), "rev-list", "--objects", "--missing=allow-promisor",
                    "--remotes=origin", timeout=600,
                )
                if result.returncode != 0:
                    raise OSError(result.stderr.strip()[:160])
                self._published_objects = (
                    refs.stdout, frozenset(line.split(" ", 1)[0] for line in result.stdout.splitlines()),
                )
                self._share_end += time.monotonic() - started  # Nothing this candidate should pay for.
        except (OSError, subprocess.SubprocessError) as exc:
            self._published_objects = None
            self._note_error(f"cannot list pushed objects: {exc}")
            return frozenset()
        return self._published_objects[1]

    def _project_tree(self) -> tuple[frozenset[str], frozenset[str]]:
        """(names, directories) at the top of the project; empty, so nothing looks like it, when git cannot say."""
        if self._project is None:
            names, dirs = set(), set()
            try:
                result = self._git("-C", str(self.repo_root), "ls-tree", "-z", "HEAD")
                if result.returncode != 0:
                    raise OSError(result.stderr.strip()[:160])
                for line in filter(None, result.stdout.split("\0")):
                    header, _tab, item = line.partition("\t")
                    names.add(item)
                    if header.split()[1] == "tree":
                        dirs.add(item)
            except (OSError, subprocess.SubprocessError) as exc:
                self._note_error(f"cannot list project tree: {exc}")
            self._project = (frozenset(names), frozenset(dirs))
        return self._project

    def _checkouts(self, path: Path) -> Iterator[tuple[Path, bool]]:
        """(directory, has its own .git) for what looks like a project checkout inside `path`.

        This only chooses what is compared file by file instead of as a whole.
        """
        top, top_dirs = self._project_tree()
        pending = [path]
        while pending:
            self._tick()
            directory = pending.pop()
            try:
                children = list(os.scandir(directory))
                subdirs = {child.name for child in children if child.is_dir(follow_symlinks=False)}
            except OSError:
                continue
            names = {child.name for child in children}
            if ".git" in names:
                yield directory, True
            elif str(directory) in self.progress["touched"]:
                yield directory, False  # Part of it is gone, so it need not look like one any more.
            elif (top and 2 * len(names & top) > len(top)) or (
                len(top_dirs) >= 2 and 2 * len(subdirs & top_dirs) >= len(top_dirs)
            ):
                yield directory, False
            else:
                pending.extend(directory / name for name in sorted(subdirs))

    def _worktree_registration_info(self, root: Path) -> dict[str, Any]:
        """Read-only registration identity and link consistency for a repository/worktree."""
        registered = str(root) in self._worktrees
        git_entry = root / ".git"
        info: dict[str, Any] = {
            "registered": registered,
            "name": None,
            "link_consistent": None,
            "git_dir_identity": None,
        }
        try:
            st = git_entry.lstat()
        except OSError:
            return info
        if stat.S_ISDIR(st.st_mode):
            info["link_consistent"] = not registered
            info["git_dir_identity"] = [st.st_dev, st.st_ino]
            return info
        try:
            if git_metadata_source_refusal(root) is not None:
                info["link_consistent"] = False
                return info
            git_dir = git_link_target(root, read_plain_git_file(git_entry))
            info["name"] = git_dir.name if git_dir.parent.name == "worktrees" else None
            gd_stat = git_dir.lstat()
            info["git_dir_identity"] = [gd_stat.st_dev, gd_stat.st_ino]
            gitdir_back = os.fsdecode(read_plain_git_file(git_dir / "gitdir")).strip()
            expected = str((root / ".git").resolve(strict=False))
            actual_back = str(Path(gitdir_back if os.path.isabs(gitdir_back) else git_dir / gitdir_back).resolve(strict=False))
            common_ok = self._common_dir is not None and git_dir.parent == self._common_dir / "worktrees"
            info["link_consistent"] = (actual_back == expected) and (not registered or common_ok)
        except (OSError, ValueError, RuntimeError):
            info["link_consistent"] = False
        return info

    # -- deleting

    def _delete(self, entry: Entry, tree: Tree, proven: list[Proven], *, whole: bool) -> str | None:
        """Delete `proven` and the directories that leaves empty. The only place anything is deleted.

        Registered worktrees are never deleted here. Asks `_refusal` before and
        after parking each single file or directory; the first refusal restores
        the parked item and stops the release immediately.
        """
        root = tree.root

        def refusal() -> str | None:
            try:
                self._tick()
            except _Stop as stop:
                return str(stop)
            release.checks += 1
            return self._refusal(entry.place, entry.path, entry.name, root, whole=whole)

        label = entry.name if root == entry.path else f"{entry.name}/{root.relative_to(entry.path)}"
        release = Release(
            label, "entry" if whole else "files", root, len(proven), len(tree.kept),
            "time_share" not in tree.kept.values(),
        )
        reason = refusal()
        if reason is not None:
            self.keep(reason)
            return reason
        release.evidence = self._owner(entry.place, entry.path)
        dirs_to_record = [path for path, _known in reversed(tree.dirs)]
        if not self._record_release(release, [path for path, _info, _blob in proven], dirs_to_record):
            self.keep("audit_unwritable")
            return "audit_unwritable"

        def delete() -> str | None:
            identity = {**dict(tree.dirs), **tree.outside}
            changed = False
            for number, item in enumerate(proven):
                deleted, reason = self._delete_file(release, number, item, identity, refusal)
                if reason is not None:
                    return reason
                if deleted:
                    entry.deleted.add(item[0])
                else:
                    changed = True
                    tree.kept[item[0]] = "changed"
            reason = self._delete_directories(release, tree, identity, refusal)
            if whole and self.apply and reason is None:
                changed = os.path.lexists(root)
            return reason or ("changed" if changed else None)

        reason = "interrupted"
        try:
            reason = delete()
        finally:
            self.settle_release(reason)
        if reason is not None:
            self.keep(reason)
        return reason

    def _delete_file(
        self, release: Release, number: int, item: Proven, identity: dict[Path, tuple[int, int]],
        refusal: Callable[[], str | None], *, counted: bool = True,
    ) -> tuple[bool, str | None]:
        """(deleted, why the release must end). Re-checks refusal after parking to close cwd races."""
        path, info, blob = item
        folder = handle = None
        try:
            try:
                folder = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
            except OSError:
                return False, None  # Not the directory that was searched any more.
            if not self._is_in_place(path.parent, folder, identity):
                return False, None
            if stat.S_ISREG(info.st_mode):
                handle = os.open(path.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=folder)
                try:
                    fcntl.fcntl(handle, fcntl.F_SETSIG, signal.SIGURG)  # Ignored; the default would end this process.
                    fcntl.fcntl(handle, fcntl.F_SETLEASE, fcntl.F_WRLCK)
                except OSError as exc:
                    if exc.errno == errno.EAGAIN:
                        return False, "in_use"
                    raise
                if _content_state(os.fstat(handle)) != _content_state(info):
                    return False, None
                try:
                    if _hash_content(handle, info.st_size, self._tick) != blob:
                        return False, None
                except _Stop as stop:
                    return False, str(stop)
            elif _link_id(os.readlink(path.name, dir_fd=folder)) != blob:
                return False, None
            if (reason := refusal()) is not None:
                return False, reason
            if self.apply:
                deleted, stop_reason = self._unlink(
                    release, release.parked(number), item, folder, handle, identity, refusal, counted=counted,
                )
                if not deleted:
                    return False, stop_reason
            elif counted:
                with _uninterrupted():
                    release.files += 1
                    release.deleted.append(str(path.relative_to(release.root)))
                    # Another name of the same file still holds its space.
                    release.bytes += info.st_blocks * 512 if info.st_nlink == 1 else 0
        except OSError as exc:
            self._note_error(f"{release.name}: {exc}")
            return False, None
        finally:
            for opened in (handle, folder):
                if opened is not None:
                    os.close(opened)
        return True, None

    def _unlink(
        self, release: Release, parked: str, item: Proven, folder: int, handle: int | None,
        identity: dict[Path, tuple[int, int]], refusal: Callable[[], str | None], *, counted: bool = True,
    ) -> tuple[bool, str | None]:
        """Park the file, re-check identity, lease and refusal (cwd/task/mount), then unlink or restore."""
        path, info, _blob = item
        with _uninterrupted():
            os.rename(path.name, parked, src_dir_fd=folder, dst_dir_fd=folder)
            release.parked_now = (parked, path)
        try:
            if _content_state(os.stat(parked, dir_fd=folder, follow_symlinks=False)) != _content_state(info):
                self._restore_parked(release, parked, path, folder)
                return False, None
            if handle is not None and fcntl.fcntl(handle, fcntl.F_GETLEASE) != fcntl.F_WRLCK:
                self._restore_parked(release, parked, path, folder)
                return False, "in_use"
            if not self._is_in_place(path.parent, folder, identity):
                self._restore_parked(release, parked, path, folder)
                return False, None
            if (reason := refusal()) is not None:
                self._restore_parked(release, parked, path, folder)
                return False, reason
            with _uninterrupted():
                if (
                    (handle is not None and fcntl.fcntl(handle, fcntl.F_GETLEASE) != fcntl.F_WRLCK)
                    or not self._is_in_place(path.parent, folder, identity)
                ):
                    self._put_back(parked, path, folder)
                    release.parked_now = None
                    return False, None
                os.unlink(parked, dir_fd=folder)
                release.parked_now = None
                if counted:
                    release.files += 1
                    release.deleted.append(str(path.relative_to(release.root)))
                    # Another name of the same file still holds its space.
                    release.bytes += info.st_blocks * 512 if info.st_nlink == 1 else 0
                return True, None
        except BaseException:
            self._restore_parked(release, parked, path, folder)
            raise

    def _restore_parked(self, release: Release, parked: str, path: Path, folder: int) -> None:
        with _uninterrupted():
            if release.parked_now is not None:
                self._put_back(parked, path, folder)
                release.parked_now = None

    def _put_back(self, parked: str, path: Path, folder: int) -> None:
        """Give a file or directory its name again without ever replacing what is there now."""
        try:
            if stat.S_ISDIR(os.stat(parked, dir_fd=folder, follow_symlinks=False).st_mode):
                try:
                    os.stat(path.name, dir_fd=folder, follow_symlinks=False)
                except FileNotFoundError:
                    os.rename(parked, path.name, src_dir_fd=folder, dst_dir_fd=folder)
                    return
                self._note_error(f"{path} stays as {parked}: destination exists")
                return
            os.link(parked, path.name, src_dir_fd=folder, dst_dir_fd=folder, follow_symlinks=False)
            os.unlink(parked, dir_fd=folder)
        except OSError as exc:
            self._note_error(f"{path} stays as {parked}: {exc}")

    @staticmethod
    def _is_in_place(path: Path, handle: int, identity: dict[Path, tuple[int, int]]) -> bool:
        """True while this path leads, without a link, to the directory that was searched and is open here."""
        try:
            there, opened = path.lstat(), os.fstat(handle)
        except OSError:
            return False
        return (
            os.path.realpath(path) == str(path)
            and (there.st_dev, there.st_ino) == (opened.st_dev, opened.st_ino) == identity.get(path)
        )

    def _delete_directories(
        self, release: Release, tree: Tree, identity: dict[Path, tuple[int, int]], refusal: Callable[[], str | None],
    ) -> str | None:
        if not self.apply and tree.kept:
            return None  # Which directories would be left empty only shows once the files are gone.
        for number, (path, _known) in enumerate(reversed(tree.dirs)):
            try:
                if self.apply and os.listdir(path):
                    continue  # It holds something that was kept, or that came meanwhile.
            except OSError:
                continue
            if (reason := refusal()) is not None:
                return reason
            _removed, stop_reason = self._remove_directory(release, number, path, identity, refusal)
            if stop_reason is not None:
                return stop_reason
        return None

    def _remove_directory(
        self, release: Release, number: int, path: Path, identity: dict[Path, tuple[int, int]],
        refusal: Callable[[], str | None],
    ) -> tuple[bool, str | None]:
        """Park one empty directory, re-check identity/emptiness/refusal, then rmdir or restore."""
        try:
            folder = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        except OSError:
            return False, None
        try:
            info = os.stat(path.name, dir_fd=folder, follow_symlinks=False)
            if (info.st_dev, info.st_ino) != identity[path] or not self._is_in_place(path.parent, folder, identity):
                return False, None
            if not self.apply:
                release.dirs += 1
                return True, None
            parked = release.parked_dir(number)
            with _uninterrupted():
                os.rename(path.name, parked, src_dir_fd=folder, dst_dir_fd=folder)
                release.parked_now = (parked, path)
            try:
                parked_info = os.stat(parked, dir_fd=folder, follow_symlinks=False)
                if (
                    not stat.S_ISDIR(parked_info.st_mode)
                    or (parked_info.st_dev, parked_info.st_ino) != identity[path]
                    or not self._is_in_place(path.parent, folder, identity)
                ):
                    self._restore_parked(release, parked, path, folder)
                    return False, None
                dir_fd = os.open(parked, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=folder)
                try:
                    if os.listdir(dir_fd):
                        self._restore_parked(release, parked, path, folder)
                        return False, None
                finally:
                    os.close(dir_fd)
                if (reason := refusal()) is not None:
                    self._restore_parked(release, parked, path, folder)
                    return False, reason
                with _uninterrupted():
                    os.rmdir(parked, dir_fd=folder)
                    release.parked_now = None
                    release.dirs += 1
                    return True, None
            except BaseException:
                self._restore_parked(release, parked, path, folder)
                raise
        except OSError:
            return False, None
        finally:
            os.close(folder)

    # -- audit: on record before the first change, settled on disk after the last

    @property
    def _pending_path(self) -> Path | None:
        return self.report_dir / "release-pending.json" if self.report_dir else None

    def _record_release(self, release: Release, paths: list[Path], dirs: list[Path] = ()) -> bool:
        """Write down what is about to go, with root identity, so even a kill leaves something to reconcile."""
        if self.apply and self._pending_path is not None:
            try:
                self.recover_release()
                root_info = release.root.lstat()
                files = []
                for path in paths:
                    info = path.lstat()
                    files.append([str(path)[len(str(release.root)) + 1:], info.st_blocks * 512 if info.st_nlink == 1 else 0])
                rel_dirs = [
                    "" if d == release.root else str(d)[len(str(release.root)) + 1:]
                    for d in dirs
                ]
                write_json(self._pending_path, {
                    "id": release.id, "name": release.name, "checkout": release.kind, "root": str(release.root),
                    "root_identity": [root_info.st_dev, root_info.st_ino],
                    "kept_files": release.kept_files, "evidence": release.evidence,
                    "files": files, "dirs": rel_dirs,
                })
            except (KeyError, OSError, TypeError, ValueError) as exc:
                self._note_error(f"{release.name}: cannot record the release: {type(exc).__name__}: {exc}")
                return False
        self._release = release
        return True

    def settle_release(self, reason: str | None) -> None:
        """Restore any parked item, then put the release on record with what it really did."""
        with _uninterrupted():
            release, self._release = self._release, None
            if release is None:
                return
            if release.parked_now is not None:
                parked, target = release.parked_now
                release.parked_now = None
                try:
                    folder = os.open(target.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
                except OSError as exc:
                    self._note_error(f"{target} stays as {parked}: {exc}")
                else:
                    try:
                        if os.path.lexists(target.parent / parked):
                            self._put_back(parked, target, folder)
                    finally:
                        os.close(folder)
            if self.apply:
                self._remember(release, unfinished=reason is not None or not release.compared)
            if release.files or release.dirs:
                row = {
                    "id": release.id, "name": release.name, "checkout": release.kind, "bytes": release.bytes,
                    "files": release.files, "dirs": release.dirs,
                    "kept_files": release.kept_files + release.planned - release.files,
                    "checks": release.checks, **release.evidence,
                }
                if reason is not None:
                    row |= {"partial": True, "stopped": reason}
                if not self._book(row):
                    return  # The record stays, and the next release or sweep settles it.
            if self.apply and self._pending_path is not None:
                try:
                    self._pending_path.unlink(missing_ok=True)
                except OSError as exc:  # The next release settles it before it deletes anything.
                    self._note_error(f"{release.name}: {exc}")

    def _remember(self, release: Release, *, unfinished: bool) -> None:
        """Keep what an unfinished deletion did, so that no later sweep takes it for somebody's change."""
        spans = self.progress["touched"].pop(str(release.root), [])
        if unfinished and (release.files or release.dirs):
            # The file system's clock is some milliseconds behind.
            spans = [*spans[-20:], [release.started - 0.05, datetime.now(UTC).timestamp()]]
            self.progress["touched"][str(release.root)] = spans
        self.save_progress()

    def _book(self, row: dict[str, Any]) -> bool:
        """Put one row on disk and in the totals; False when it is not on disk."""
        if not self._append_log(row):
            return False
        self.entries.append(row)
        self.bytes += row["bytes"]
        self.partial += bool(row.get("partial"))
        if row["checkout"] != "entry":
            self.copies += 1
        elif not row.get("partial"):
            self.removed += 1
        return True

    def recover_release(self) -> None:
        """Settle a release a kill left behind, by what is missing now. Never deletes or unregisters anything."""
        pending = self._pending_path
        if pending is None or not pending.exists():
            return
        record = json.loads(pending.read_text(encoding="utf-8"))
        root = Path(record["root"])
        self._put_back_parked(record, root)
        root_identity = record.get("root_identity")
        has_valid_identity = (
            isinstance(root_identity, list)
            and len(root_identity) == 2
            and all(isinstance(v, int) and not isinstance(v, bool) for v in root_identity)
        )
        is_legacy_worktree = record.get("checkout") == "worktree"
        if is_legacy_worktree or not has_valid_identity:
            if not self._is_booked(record["id"]):
                gone = [size for name, size in record["files"] if not os.path.lexists(root / name)]
                row = {
                    "id": record["id"], "name": record["name"], "checkout": record["checkout"], "bytes": sum(gone),
                    "files": len(gone), "kept_files": record["kept_files"] + len(record["files"]) - len(gone),
                    **record["evidence"], "partial": True, "stopped": "killed", "recovered": True,
                    "identity_unverified": True,
                }
                if (gone or not os.path.lexists(root)) and not self._book(row):
                    raise OSError("the audit log cannot be written")
            raise ValueError("pending release lacks verified identity; preserved for reconciliation")
        if os.path.lexists(root):
            info = root.lstat()
            if [info.st_dev, info.st_ino] != root_identity:
                raise ValueError("pending release root identity changed; preserved for reconciliation")
        if not self._is_booked(record["id"]):
            gone = [size for name, size in record["files"] if not os.path.lexists(root / name)]
            row = {
                "id": record["id"], "name": record["name"], "checkout": record["checkout"], "bytes": sum(gone),
                "files": len(gone), "kept_files": record["kept_files"] + len(record["files"]) - len(gone),
                **record["evidence"], "partial": True, "stopped": "killed", "recovered": True,
            }
            if (gone or not os.path.lexists(root)) and not self._book(row):
                raise OSError("the audit log cannot be written")
        if record["checkout"] == "files" and os.path.lexists(root):
            self.progress["touched"].setdefault(str(root), [])
        pending.unlink()

    def _put_back_parked(self, record: dict[str, Any], root: Path) -> None:
        """Restore any parked file or directory left behind by a kill (including nested dirs)."""
        prefix = f".scratch-cleanup-{record['id']}-"
        candidates: list[tuple[Path, str]] = []
        for number, name in enumerate([*(name for name, _size in record["files"]), ".git"]):
            candidates.append((root / name, _parked_name(record["id"], number)))
        for number, name in enumerate(record.get("dirs") or ()):
            candidates.append((root if name == "" else root / name, _parked_dir_name(record["id"], number)))
        seen: set[tuple[Path, str]] = set()
        for path, parked in candidates:
            if (path, parked) in seen:
                continue
            seen.add((path, parked))
            if os.path.lexists(path.parent / parked):
                folder = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
                try:
                    self._put_back(parked, path, folder)
                finally:
                    os.close(folder)
        # Also scan parent of root for parked directories or files of this release id.
        if os.path.isdir(root.parent):
            for entry_name in os.listdir(root.parent):
                if entry_name.startswith(prefix) and not os.path.lexists(root):
                    folder = os.open(root.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
                    try:
                        self._put_back(entry_name, root, folder)
                    finally:
                        os.close(folder)

    def _is_booked(self, release_id: str) -> bool:
        for log in self.report_dir.glob("[0-9]*.jsonl") if self.report_dir else ():
            for line in log.read_text(encoding="utf-8", errors="replace").splitlines():
                with contextlib.suppress(ValueError):  # A line a kill cut short does not count.
                    if release_id in line and json.loads(line)["id"] == release_id:
                        return True
        return False

    def _append_log(self, entry: dict[str, Any]) -> bool:
        """Put one audit line on disk; False when it is not there."""
        if not self.apply or self.report_dir is None:
            return True
        log = self.report_dir / f"{datetime.now(UTC):%Y%m%d}.jsonl"
        try:
            with log.open("ab+") as handle:
                if handle.seek(0, os.SEEK_END):
                    handle.seek(-1, os.SEEK_END)
                    if handle.read(1) != b"\n":
                        handle.write(b"\n")
                handle.write(json.dumps({"ts": utc_now(), "applied": self.apply, **entry}).encode() + b"\n")
                handle.flush()
                os.fsync(handle.fileno())
        except OSError as exc:
            self._note_error(f"sweep_log: {exc}")
            return False
        return True

    # -- progress: what one sweep has to tell the next

    @property
    def _progress_path(self) -> Path | None:
        return self.report_dir / "progress.json" if self.report_dir else None

    def load_progress(self) -> None:
        """Without it every entry is looked at again, in the order of age."""
        if self._progress_path is None:
            return
        try:
            known = json.loads(self._progress_path.read_text(encoding="utf-8"))
            for key, value in self.progress.items():
                if isinstance(known.get(key), dict):
                    value.update({path: item for path, item in known[key].items() if os.path.lexists(path)})
        except FileNotFoundError:
            pass
        except (AttributeError, OSError, ValueError) as exc:
            self._note_error(f"progress: {type(exc).__name__}: {exc}")

    def save_progress(self) -> None:
        if self.apply and self._progress_path is not None:
            try:
                write_json(self._progress_path, self.progress)
            except OSError as exc:
                self._note_error(f"progress: {exc}")

    def _begin(self, path: Path) -> None:
        """Start the clock for one candidate."""
        self._share_end = time.monotonic() + CANDIDATE_SECONDS
        self.progress["visited"][str(path)] = time.time()

    def _tick(self, until: float | None = None) -> None:
        if self._out_of_time():
            raise _Stop("out_of_time")
        if time.monotonic() >= (self._share_end if until is None else min(until, self._share_end)):
            raise _Stop("time_share")

    def _out_of_time(self) -> bool:
        if time.monotonic() >= self.deadline:
            self.truncated = True
        return self.truncated

    # -- decisions

    def keep(self, reason: str) -> None:
        self.kept[reason] = self.kept.get(reason, 0) + 1

    def _note_error(self, text: str) -> None:
        # The report goes into the runtime state, where a whole path would count as a mention.
        for place, root in self._places:
            text = text.replace(f"{root}/", f"{place}/")
        if text[:240] not in self.errors:
            self.errors.append(text[:240])

    def consider(self, entry: Entry) -> bool:
        """Delete a whole entry when a pushed commit holds all of it. True when its checkouts may still go."""
        def stays(reason: str) -> None:
            entry.reasons[entry.path] = reason
            self.keep(reason)

        # Cheap answers first; `_delete` asks all of this again.
        path = entry.path
        reason = self._owner_reason(entry.place, path) if self._refresh_truth() else "state_unknown"
        if reason is not None:
            stays(reason)
            return False
        if entry.name in self.busy():
            reason = self._busy_reason(entry.name)
            stays(reason)
            return reason != "in_use"
        if _holds_mount(path):
            stays("mount")
            return False
        cutoff = time.time() - self.settings["idle_hours"] * 3600.0
        newest, _size = self.inspect(path, cutoff)
        if newest > cutoff:
            stays("recent")
            return True
        if entry.name in self.mentioned:
            stays("mentioned")
            return True
        tree = self._tree(path)
        if not self._is_from_its_run(entry, tree):
            stays("owner_unknown")
            return False
        proven = self._prove(tree)
        if tree.kept:
            entry.reasons.update({path: "beside_unsaved", **tree.kept})
            self.keep(min(tree.kept.values()))
            return True
        reason = self._delete(entry, tree, proven, whole=True)
        entry.gone = reason is None
        if reason is not None:
            entry.reasons.update({path: reason, **tree.kept})
        return False

    def release_checkouts(self, entry: Entry) -> None:
        """Give back the checkouts in an entry that stays."""
        if entry.path.is_symlink() or not entry.path.is_dir():
            return
        self.busy()  # Lists the registered worktrees.
        visited = self.progress["visited"]
        found = list(self._checkouts(entry.path))
        for root, own_git in sorted(found, key=lambda item: visited.get(str(item[0]), 0.0)):
            reason: str | None = "changed"
            kept: dict[Path, str] = {}
            self._begin(root)
            try:
                reason, kept = self._release_checkout(entry, root, own_git)
            except _Stop as stop:
                reason = str(stop)
                self.keep(reason)
                if reason == "out_of_time":
                    return
            finally:
                if reason is not None or kept:
                    entry.forget(root)
                    entry.reasons.update({root: reason or "beside_unsaved", **kept})
                elif root == entry.path:
                    entry.gone = True

    def _release_checkout(self, entry: Entry, root: Path, own_git: bool) -> tuple[str | None, dict[Path, str]]:
        """(why the checkout stays, what in it stays for a reason of its own)."""
        # Registered worktrees and standalone clones are always kept whole; never dismantle them.
        if own_git:
            if str(root) in self._worktrees:
                self.keep("worktree")
                return "worktree", {}
            return "git_checkout", {}
        # Elsewhere than in an ended run's scratch a checkout has to look abandoned.
        idle_hours = self.settings["idle_hours"]
        if entry.place == "run":
            idle_hours = min(COPY_IDLE_HOURS, idle_hours)
        cutoff = time.time() - idle_hours * 3600.0
        newest, _size = self.inspect(root, cutoff)
        if newest > cutoff:
            self.keep("checkout_recent")
            return "checkout_recent", {}
        tree = self._tree(root, own_git=False)
        if not self._is_from_its_run(entry, tree):
            self.keep("owner_unknown")
            return "owner_unknown", {}
        proven = self._prove(tree, partly=True)
        unsaved = not proven and (bool(tree.kept) or not tree.dirs)
        if unsaved:
            self.keep("checkout_unsaved")
            return tree.kept.get(root, "beside_unsaved"), tree.kept
        reason = self._delete(entry, tree, proven, whole=False)
        if reason is None and "time_share" in tree.kept.values():
            reason = "time_share"
            self.keep(reason)
        return reason, tree.kept

    def _guarded(self, place: str, path: Path) -> None:
        entry = Entry(place, path, f"{place}/{path.name}")
        self._begin(path)
        try:
            try:
                checkouts = self.consider(entry)
            except _Stop as stop:
                if str(stop) == "out_of_time":
                    raise
                # Too much for one comparison. Its checkouts each have a share of their own.
                entry.reasons[path] = str(stop)
                self.keep(str(stop))
                checkouts = True
            if checkouts:
                self._begin(path)
                self.release_checkouts(entry)
        except _Stop as stop:
            entry.reasons[path] = str(stop)
            self.keep(str(stop))
        except FileNotFoundError:
            pass
        except OSError as exc:
            self._note_error(f"{entry.name}: {exc}")
            entry.reasons[path] = "failed"
            self.keep("failed")
        finally:
            self._survives(entry)

    def _survives(self, entry: Entry, reason: str = "changed") -> None:
        if not entry.gone and os.path.lexists(entry.path):
            entry.reasons.setdefault(entry.path, reason)
            self.survivors.append(entry)

    def _entries(self) -> list[tuple[str, Path]]:
        """Own entries of both places: what no sweep got to first, then the oldest.

        A sweep that ran out of time leaves the times it looked at each, so the
        next ones take up the rest before they return to what stayed.
        """
        found: list[tuple[float, str, Path]] = []
        for place, root in self._places:
            self._known[place] = set()
            if not os.path.isdir(root):
                continue
            for child in os.scandir(root):
                self._known[place].add(child.name)
                try:
                    info = child.stat(follow_symlinks=False)
                except FileNotFoundError:
                    continue
                mode = info.st_mode
                if info.st_uid == self.uid and (stat.S_ISDIR(mode) or stat.S_ISREG(mode) or stat.S_ISLNK(mode)):
                    found.append((info.st_mtime, place, Path(child.path)))
        # Near the limit, run scratch goes first: that is where the checkouts are.
        visited = self.progress["visited"]
        found.sort(key=lambda item: (visited.get(str(item[2]), 0.0), self.pressure and item[1] != "run", item))
        return [(place, path) for _mtime, place, path in found]

    def run(self) -> dict[str, Any]:
        # Only the temp root is an operator's choice. The run root is derived from
        # the state file, exactly as the adapters that create it derive it.
        if not self._configured_root.is_absolute():
            raise RuntimeError(f"scratch root must be absolute: {self._configured_root}")
        problem = _unsafe_root(self.root, [Path.home(), self.repo_root, self.run_root])
        if problem:
            raise RuntimeError(problem)
        self.load_progress()
        entries = self._entries()
        # An unreadable state would hide which runs are alive, so it is fatal.
        if not self._refresh_truth():
            raise RuntimeError(f"cannot tell which runs are alive: {self._truth_error}")
        if self.apply:
            try:
                self.recover_release()
            except (KeyError, OSError, TypeError, ValueError) as exc:
                self._note_error(f"cannot settle an earlier release: {type(exc).__name__}: {exc}")
        exclude = [*DEFAULT_EXCLUDE, *self.settings["exclude"]]
        for place, path in entries:
            if place == "tmp" and any(fnmatch.fnmatchcase(path.name, pattern) for pattern in exclude):
                self.keep("excluded")
                self._survives(Entry(place, path, f"{place}/{path.name}"), "excluded")
            elif self._out_of_time():
                self._survives(Entry(place, path, f"{place}/{path.name}"), "not_reached")
            else:
                self._guarded(place, path)
        if not self.truncated:
            self.progress["visited"].clear()
        self._list_survivors()
        self.save_progress()
        return self.report()

    # -- the list of everything that stays

    def _list_survivors(self) -> None:
        """One row for every item that stays: where, why, whose, how much, and what git says about it.

        The rows do not overlap, so files and bytes add up to what is on disk.
        Budget exhaustion never refreshes `at`/`attempted_at` on unvisited items;
        timed-out items only rotate `attempted_at` so they do not starve the rest.
        """
        measured, started = self.progress["measured"], time.time()
        bounded = self.apply or self.listing_seconds is not None
        budget = self.listing_seconds if self.listing_seconds is not None else (LISTING_SECONDS if self.apply else float("inf"))
        end = time.monotonic() + budget

        def undecided(entry: Entry) -> bool:
            return not SETTLED_REASONS.issuperset(entry.reasons.values())

        # Deterministic rotation: undecided first, multi-reason first, oldest attempt, then entry name.
        order = sorted(self.survivors, key=lambda entry: (
            not undecided(entry),
            len(entry.reasons) == 1,
            (measured.get(str(entry.path)) or {}).get("attempted_at", 0.0),
            entry.name,
        ))
        for entry in order:
            key = str(entry.path)
            owner = self._owner(entry.place, entry.path)
            known = dict(measured.get(key) or {})
            only = entry.reasons[entry.path] if len(entry.reasons) == 1 else None
            cached_rows = known.get("rows") if (only is not None and known.get("because") == only) else None
            unvisited = False
            needs_measure = (
                (undecided(entry) or not bounded)
                and (cached_rows is None or time.time() - known.get("measured_at", 0.0) >= MEASURE_AGAIN_SECONDS)
            )
            if needs_measure:
                if time.monotonic() >= end:
                    # Budget already spent: do NOT refresh at/attempted_at on unvisited items.
                    unvisited = True
                else:
                    item_end = min(end, time.monotonic() + LISTING_ITEM_SECONDS) if bounded else float("inf")
                    fresh, visited_any = self._measure(entry, item_end)
                    if fresh is not None:
                        now_ts = time.time()
                        known = {
                            "at": now_ts,
                            "attempted_at": now_ts,
                            "measured_at": now_ts,
                            "because": only,
                            "rows": fresh,
                        }
                        cached_rows = fresh
                    elif visited_any:
                        # Rotate behind unvisited items without suppressing via measured_at.
                        known = {**known, "attempted_at": time.time()}
                    else:
                        unvisited = True
            rows = cached_rows
            if rows is None:
                rows = [
                    {
                        "path": self._shown(path),
                        "because": reason,
                        "files": None,
                        "bytes": None,
                        "unvisited": unvisited,
                    }
                    for path, reason in entry.reasons.items()
                ]
            measured.pop(key, None)
            if known:
                if only is not None:
                    measured[key] = known
                elif "attempted_at" in known:
                    measured[key] = {"attempted_at": known["attempted_at"]}
                if cached_rows is not None and known.get("measured_at", time.time()) < started:
                    rows = [{**row, "measured_at": int(known["measured_at"])} for row in rows]
            use_kinds = sorted(self._use_kinds.get(entry.name) or ())
            enriched = []
            for row in rows:
                extra = {"used_by": use_kinds} if (row["because"] == "in_use" and use_kinds) else {}
                enriched.append({"entry": entry.name, **row, **extra, **self._with_branch(owner, row)})
            self.listing += enriched
        self._write_list()

    def _shown(self, path: Path) -> str:
        place = "run" if self.run_root in path.parents else "tmp"
        return f"{place}/{os.fsencode(self._relative(path)).decode('utf-8', 'backslashreplace')}"

    def _with_branch(self, owner: dict[str, Any], row: dict[str, Any]) -> dict[str, Any]:
        """A checkout of a card's branch is that card's, whoever made it."""
        branch = str((row.get("git") or {}).get("branch") or "")
        if owner["task"] is None and branch.startswith("task/"):
            return {**owner, "task": branch.removeprefix("task/"), "task_status": self._status_of(branch.removeprefix("task/"))}
        return owner

    def _measure(self, entry: Entry, end: float) -> tuple[list[dict[str, Any]] | None, bool]:
        """(rows or None when out of time, whether any node was visited)."""
        totals = {path: [0, 0] for path in entry.reasons}
        repositories: dict[Path, bool] = {}  # Whether it holds a name nobody may open.
        # (path, item it counts for, repository it is in)
        pending: list[tuple[Path, Path, Path | None]] = [(entry.path, entry.path, None)]
        visited_any = False
        while pending:
            if time.monotonic() >= end:
                return None, visited_any
            visited_any = True
            path, item, repository = pending.pop()
            item = path if path in totals else item
            try:
                info = path.lstat()
                if stat.S_ISDIR(info.st_mode):
                    names = os.listdir(path)
                    if ".git" in names and entry.reasons[item] not in SETTLED_REASONS:
                        entry.reasons.setdefault(path, entry.reasons[item])
                        item = repository = path
                        totals.setdefault(path, [0, 0])
                        repositories[path] = False
                    pending.extend((path / name, item, repository) for name in names)
                elif path not in entry.deleted:
                    totals[item][0] += 1
                    totals[item][1] += info.st_blocks * 512
            except FileNotFoundError:
                continue
            except OSError:
                totals.setdefault(path, [0, 0])
                entry.reasons.setdefault(path, "unreadable")
            if repository is not None and ".git" not in path.relative_to(repository).parts:
                repositories[repository] |= in_protected_body_domain(self._relative(path))
        rows = []
        for path, (files, size) in totals.items():
            # Nothing is left of an entry or a checkout but the items in it.
            if not files and path not in repositories and entry.reasons[path] == "beside_unsaved" and len(totals) > 1:
                continue
            row: dict[str, Any] = {"path": self._shown(path), "because": entry.reasons[path], "files": files, "bytes": size}
            if path in repositories:
                row["registration"] = self._worktree_registration_info(path)
                row["git"] = (
                    {"unknown": "protected_body"} if repositories[path]
                    else {"unknown": "no time"} if time.monotonic() >= end
                    else self._git_state(path)
                )
            rows.append(row)
        return rows, visited_any

    def _git_state(self, root: Path) -> dict[str, Any]:
        """What a repository holds that no pushed commit does, in numbers. Nothing in it is changed."""
        try:
            refusal = git_metadata_source_refusal(root)
            if refusal is not None:
                return {"unknown": refusal[:160]}

            def ask(*args: str) -> str:
                result = self._git("-c", "core.fsmonitor=false", "-C", str(root), *args, timeout=60)
                if result.returncode != 0:
                    raise OSError(result.stderr.strip()[:160])
                return result.stdout

            counts = Counter(dict.fromkeys(("changed", "untracked", "ignored"), 0))
            state: dict[str, Any] = {"branch": None, "commit": None}
            lines = iter(ask("status", "--porcelain=v2", "--branch", "--untracked-files=all", "--ignored", "-z").split("\0"))
            for line in lines:
                if line.startswith("# branch.oid "):
                    state["commit"] = line.split(" ", 2)[2]
                elif line.startswith("# branch.head "):
                    state["branch"] = line.split(" ", 2)[2]
                elif line[:2] in {"1 ", "2 ", "u "}:
                    counts["changed"] += 1
                    if line[0] == "2":
                        next(lines, None)  # The name before the rename.
                elif line[:2] in {"? ", "! "}:
                    counts["untracked" if line[0] == "?" else "ignored"] += 1
            tips = {state["commit"]: "HEAD"}
            stashes = 0
            if (root / ".git").is_dir():  # A linked worktree shares all its refs, and they stay.
                for line in ask("for-each-ref", "--format=%(objectname) %(refname)").splitlines():
                    tip, _space, ref = line.partition(" ")
                    if ref == "refs/stash":
                        stashes = len(ask("stash", "list").splitlines())
                    elif not ref.startswith("refs/remotes/"):
                        tips.setdefault(tip, ref)
            published = self._published()
            state["unpushed"] = sum(tip not in published for tip in tips)
            return {**state, **counts, "stashes": stashes}
        except (OSError, ValueError, IndexError, subprocess.SubprocessError) as exc:
            return {"unknown": f"{type(exc).__name__}: {exc}"[:160]}

    def _write_list(self) -> None:
        """Put the whole list on disk and its totals in the report."""
        reasons: dict[str, dict[str, int]] = {}
        for row in self.listing:
            total = reasons.setdefault(row["because"], {"items": 0, "files": 0, "bytes": 0, "unmeasured": 0, "unvisited": 0})
            total["items"] += 1
            total["files"] += row["files"] or 0
            total["bytes"] += row["bytes"] or 0
            total["unmeasured"] += row["files"] is None
            total["unvisited"] += bool(row.get("unvisited"))
        text = "".join(json.dumps(row, ensure_ascii=False) + "\n" for row in self.listing).encode("utf-8", "backslashreplace")
        self.kept_list = {
            **{key: sum(total[key] for total in reasons.values()) for key in ("items", "files", "bytes", "unmeasured", "unvisited")},
            "reasons": reasons,
            "sha256": hashlib.sha256(text).hexdigest(),
        }
        if (self.apply or self.write_kept_list) and self.report_dir is not None:
            self.report_dir.mkdir(parents=True, exist_ok=True)
            new = self.report_dir / "last-kept.jsonl.new"
            try:
                new.write_bytes(text)
                os.chmod(new, 0o644)
                os.replace(new, self.report_dir / "last-kept.jsonl")
            except OSError as exc:
                self._note_error(f"list of what stays: {exc}")

    def report(self) -> dict[str, Any]:
        undecided = [row for row in self.listing if row["because"] not in SETTLED_REASONS]
        return {
            "finished_at": utc_now(),
            "applied": self.apply,
            "removed": self.removed,
            "copies": self.copies,
            "partial": self.partial,
            "bytes": self.bytes,
            "kept": self.kept,
            "kept_list": self.kept_list,
            "undecided": {
                "count": len(undecided), "bytes": sum(row["bytes"] or 0 for row in undecided),
                "largest": sorted(undecided, key=lambda row: -(row["bytes"] or 0))[:UNDECIDED_LISTED],
            },
            "parses": dict(self.parses),
            "process_scans": self.scans,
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
    parser.add_argument(
        "--write-kept-list",
        action="store_true",
        help="atomically write last-kept.jsonl (works read-only without --apply)",
    )
    parser.add_argument(
        "--listing-seconds",
        type=float,
        default=None,
        help="optional time budget in seconds for measuring kept items",
    )
    args = parser.parse_args()
    if args.apply and not args.request:
        parser.error("--apply needs --request")
    if args.request:
        request = args.request
        config = None
    else:
        config = load_config()
        request = {
            "settings": worker_scratch_cleanup_settings(config),
            "repo_root": str(repo_root_for_config(config)),
            "run_scratch_root": str(run_scratch_root(config)),
            "state_file": str(config_path(config, "state_file")),
            "status_file": str(config_path(config, "status_file")),
        }
    report_dir: Path | None = None
    if args.apply:
        report_dir = Path(request["report_dir"])
    elif args.write_kept_list:
        report_dir = Path(request["report_dir"]) if request.get("report_dir") else _report_dir(config)
    lock = None
    if args.apply and report_dir is not None:
        report_dir.mkdir(parents=True, exist_ok=True)
        if "lock_fd" in request:
            lock = os.fdopen(request["lock_fd"], "ab")  # Taken before this process was started.
        else:
            lock = (report_dir / "sweep.lock").open("ab")
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            lock.close()
            return 0  # The previous sweep is still going.
    sweep: Sweep | None = None
    prev_sigterm = None

    def _on_sigterm(_signum: int, _frame: Any) -> None:
        if sweep is not None:
            sweep.settle_release("terminated")
            sweep.save_progress()
        signal.signal(signal.SIGTERM, signal.SIG_DFL)
        os.kill(os.getpid(), signal.SIGTERM)

    try:
        os.nice(10)
        pressure = bool(request.get("pressure"))
        build_cache = {"build_cache": prune_build_cache()} if args.apply and pressure else {}
        try:
            sweep = Sweep(
                request["settings"],
                repo_root=Path(request["repo_root"]),
                run_root=Path(request["run_scratch_root"]),
                state_file=Path(request["state_file"]),
                status_file=Path(request["status_file"]),
                pressure=pressure,
                apply=args.apply,
                report_dir=report_dir,
                write_kept_list=args.write_kept_list,
                listing_seconds=args.listing_seconds,
            )
            if args.apply:
                prev_sigterm = signal.signal(signal.SIGTERM, _on_sigterm)
            report = {**sweep.run(), **build_cache}
        except Exception as exc:
            error_text = f"{type(exc).__name__}: {exc}"[:240]
            if sweep is not None:
                sweep.errors.insert(0, error_text)
                sweep.save_progress()
                report = sweep.report()
            else:
                report = {
                    "finished_at": utc_now(),
                    "applied": args.apply,
                    "removed": 0,
                    "bytes": 0,
                    "errors": [error_text],
                }
            if args.apply and report_dir is not None:
                write_json(report_dir / "last-report.json", report)
            print(json.dumps(report), file=sys.stderr)
            return 1
        if args.apply and report_dir is not None:
            prune_sweep_logs(report_dir, request["settings"]["log_retention_days"])
            write_json(report_dir / "last-report.json", report)
        else:
            for row in sweep.entries:
                print(json.dumps({"would_delete": row}))
            for row in sweep.listing:
                print(json.dumps({"stays": row}))
        print(json.dumps(report, sort_keys=True))
        return 0
    finally:
        if prev_sigterm is not None:
            signal.signal(signal.SIGTERM, prev_sigterm)
        if lock is not None:
            lock.close()


if __name__ == "__main__":
    raise SystemExit(main())
