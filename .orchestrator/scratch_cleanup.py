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

Only content a pushed commit already holds is ever deleted. A name, a layout or
an age decides when to look and how, never that something may go: a file no
pushed commit holds stays, and so does everything that cannot be identified.
Most of the space is whole project checkouts that a review round unpacks to
compare versions. Something small beside them often keeps the entry, so once the
round is over the checkouts are given back on their own, file by file. By hand,
without --apply, it only lists:

    ORCH_STATUS_ROOT=<canonical checkout> python3 .orchestrator/scratch_cleanup.py
"""
from __future__ import annotations

import argparse
import contextlib
import fcntl
import fnmatch
import getpass
import hashlib
import json
import os
import re
import select
import signal
import stat
import subprocess
import sys
import tempfile
import time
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
# A card nobody works on or reviews. Every other card that is not done keeps all its rounds whole.
PARKED_TASK_STATUSES = frozenset({"blocked", "todo"})
UNDECIDED_LISTED = 20
# The process table is read before every single deletion, 0.1 to 0.2 seconds on a
# busy host, and the 800 largest of a checkout's 5,900 files are 90 % of it. One
# that takes longer is finished by a later sweep instead of using up this one.
RELEASE_SECONDS = 300.0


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
        if any(report.get(key) for key in ("removed", "copies", "partial", "errors")):
            event = {
                "type": "worker_scratch_cleanup",
                "message": (
                    f"Reclaimed {report.get('removed')} leftover scratch entries and "
                    f"{report.get('copies') or 0} finished checkouts, "
                    f"{int(report.get('bytes') or 0) / (1024 ** 3):.1f} GB"
                ),
                **{key: report.get(key) for key in (
                    "removed", "copies", "partial", "bytes", "kept", "undecided", "errors", "truncated", "build_cache",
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
    except (OSError, RuntimeError):
        return True
    return target != bound and bound not in target.parents


def _blob_id(path: Path, info: os.stat_result) -> str:
    """The id git gives this file's content, or a link's target text."""
    if stat.S_ISLNK(info.st_mode):
        text = os.fsencode(os.readlink(path))
        return hashlib.sha1(b"blob %d\0" % len(text) + text, usedforsecurity=False).hexdigest()
    digest = hashlib.sha1(b"blob %d\0" % info.st_size, usedforsecurity=False)
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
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


def _signature(info: os.stat_result) -> tuple[int, ...]:
    return (info.st_dev, info.st_ino, info.st_mode, info.st_size, info.st_mtime_ns, info.st_ctime_ns)


def _signatures(paths: Iterable[Path]) -> dict[Path, tuple[int, ...] | None]:
    found: dict[Path, tuple[int, ...] | None] = {}
    for path in paths:
        try:
            found[path] = _signature(path.lstat())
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


@dataclass
class Tree:
    """What a directory (or one file) holds, sorted by name and `lstat` alone; nothing was opened."""

    root: Path
    files: list[tuple[Path, os.stat_result]] = field(default_factory=list)
    # Parents before children, each with the identity it had.
    dirs: list[tuple[Path, tuple[int, int]]] = field(default_factory=list)
    kept: Counter[str] = field(default_factory=Counter)


@dataclass
class Release:
    """One deletion in progress. It is on record from before the first change until its audit line is on disk."""

    name: str
    kind: str
    root: Path
    planned: int
    kept_files: int
    evidence: dict[str, Any] = field(default_factory=dict)
    id: str = field(default_factory=lambda: uuid.uuid4().hex)
    files: int = 0
    dirs: int = 0
    bytes: int = 0
    checks: int = 0  # How often `_refusal` was asked, each time with a new look at the process table.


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
        self.uid = os.getuid()
        self.deadline = time.monotonic() + settings["max_runtime_seconds"]
        # Every name is kept as "<place>/<entry>", because the two places can
        # hold entries with the same name.
        tail = r"/[^\s\"'`:,;)\]}>\\\x00]+"
        self._places = [("tmp", str(self.root)), ("run", str(self.run_root))]
        self._patterns = [(place, root, re.compile(re.escape(root) + tail)) for place, root in self._places]
        self._markers = [os.fsencode(root) + b"/" for _place, root in self._places]
        # Parsed files by path, each with the signature it was read at.
        self._parsed: dict[Path, tuple[tuple[int, ...], Any]] = {}
        self.parses: Counter[str] = Counter()
        self.scans = 0
        self.workers: dict[str, Any] = {}
        self.task_status: dict[str, str] = {}
        self._texts: list[str] = []
        self._mentioned_paths: set[str] = set()
        self._mention_answers: dict[Path, bool] = {}
        self.mentioned: set[str] = set()
        self._truth_error: str | None = None
        self._busy: tuple[float, set[str]] = (float("-inf"), set())
        self._names_in: dict[str | bytes, set[str]] = {}  # By link target or by text, whatever process has it.
        self._held: set[str] = set()  # Busy for more than an inherited variable or a registration.
        self._worktrees: set[str] = set()
        self._worktree_names: tuple[Any, set[str]] = (None, set())
        self._common_dir: Path | None = None
        self._published_objects: tuple[str, frozenset[str]] | None = None
        self._project: tuple[frozenset[str], frozenset[str]] | None = None
        self._release: Release | None = None
        self.entries: list[dict[str, Any]] = []
        self.undecided: list[dict[str, Any]] = []
        self.kept: dict[str, int] = {}
        self.errors: list[str] = []
        self.removed = self.copies = self.partial = self.bytes = 0
        self.truncated = False

    # -- what the board and the runtime say

    def _document(
        self, path: Path, label: str, shape: Callable[[dict[str, Any]], Any] = lambda content: content,
    ) -> tuple[Any, str | None]:
        """(content, text when it was read anew). A file is parsed again only when it changed."""
        known = self._parsed.get(path)
        if known is not None and known[0] == _signature(path.stat()):
            return known[1], None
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
        return self._parsed[path][1], text

    def _refresh_truth(self) -> bool:
        """Bring the board and the runtime state up to date; False when either cannot be read."""
        try:
            state, state_text = self._document(self.state_file, "state")
            board, board_text = self._document(self.status_file, "board")
            if state_text is None and board_text is None and self._truth_error is None:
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
                self.errors.append(f"runtime_truth_unknown: {type(exc).__name__}: {exc}"[:240])
            self._truth_error = f"{type(exc).__name__}: {exc}"
            return False
        self._truth_error = None
        self.workers = workers
        self.task_status = {
            str(task.get("id") or "").strip(): str(task.get("status") or "").strip().lower() for task in tasks
        }
        if not self._texts:
            self._texts = ["", ""]
        for index, text in enumerate((state_text, board_text)):
            if text is not None:
                self._texts[index] = text
        self._mentioned_paths = {
            path for text in self._texts for _place, _root, pattern in self._patterns for path in pattern.findall(text)
        }
        self.mentioned = {name for path in self._mentioned_paths for name in self._entry_from_path(path)}
        self._mention_answers = {}
        return True

    def _path_is_mentioned(self, target: Path, entry: Path) -> bool:
        """True when a document names `target`, something in it, or a directory around it in `entry`."""
        answer = self._mention_answers.get(target)
        if answer is None:
            around = [target, *(parent for parent in target.parents if parent == entry or entry in parent.parents)]
            named = {path.rstrip("./") for path in self._mentioned_paths}
            answer = any(str(path) in named for path in around) or any(str(target) in text for text in self._texts)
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

    def _run_reason(self, run_id: str, *, copies: bool) -> str | None:
        """Why a run's scratch must stay, the same for every round of a card and however old it is."""
        reason = self._run_ended(run_id)
        if reason is not None:
            return reason
        task = self._task_of(run_id)
        status = self._status_of(task) if task else None
        if task is None or status is None:
            return "task_unknown"
        if status == "done" or (copies and status in PARKED_TASK_STATUSES and self._round_is_over(run_id, task)):
            return None
        return "open_task"

    def _round_is_over(self, run_id: str, task: str) -> bool:
        """True when a later round of the same agent ended too and no round of the card is going.

        Each agent's newest round stays whole for whoever picks the card up.
        """
        mine = self._receipt(run_id) or {}
        ended = parse_utc_timestamp(mine.get("finished_at"))
        agent = self._agent_of(run_id)
        followed = False
        for other in {*os.listdir(self.run_root), *self.workers} - {run_id}:
            its_task = self._task_of(other)
            if its_task is not None and its_task != task:
                continue
            # A round that cannot be told apart may be one of this card.
            if its_task is None or self._run_ended(other) is not None:
                return False
            started = parse_utc_timestamp((self._receipt(other) or {}).get("started_at"))
            followed |= bool(agent and agent == self._agent_of(other) and ended and started and started >= ended)
        return followed

    @staticmethod
    def _agent_of(run_id: str) -> str | None:
        match = re.fullmatch(r"(.+)-\d{8}T\d{6}Z-[0-9a-f]+", run_id)
        return match[1] if match else None

    # -- evidence that something still needs an entry

    def _names(self, text: str) -> set[str]:
        return {
            name for _place, _root, pattern in self._patterns
            for path in pattern.findall(text) for name in self._entry_from_path(path)
        }

    def _entry_from_path(self, path: str) -> set[str]:
        """The entries an absolute path lies in. A real path may contain spaces."""
        found: set[str] = set()
        for place, root in self._places:
            if not path.startswith(f"{root}/"):
                continue
            parts = path[len(root) + 1:].split("/", 2)
            if parts[0]:
                found.add(f"{place}/{parts[0]}")
            if place == "tmp" and len(parts) > 1 and parts[0].startswith("pytest-of-") and re.fullmatch(r"pytest-\d+", parts[1]):
                found.add(f"tmp/{parts[0]}/{parts[1]}")
        return found

    def busy(self, *, refresh: bool = False) -> set[str]:
        """Entries a live process refers to. Half a minute old will do to skip one, never to delete one."""
        taken, names = self._busy
        if not refresh and time.monotonic() - taken < 30.0:
            return names
        names, inherited = self._process_names()
        self.scans += 1
        self._held = names
        names = names | inherited | self._registered_worktrees()
        self._busy = (time.monotonic(), names)
        return names

    def _process_names(self) -> tuple[set[str], set[str]]:
        """(entries in use, entries only named in the environment a leftover database inherited).

        Runs before every single deletion, so every process is read each time but
        the same text is searched for names only once.
        """
        names: set[str] = set()
        inherited: set[str] = set()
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
            for link in links:
                try:
                    target = os.readlink(process + link)
                except OSError:
                    continue
                found = known.get(target)
                if found is None:
                    found = known[target] = self._entry_from_path(target.removesuffix(" (deleted)"))
                if found:
                    names |= found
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
                found = known.get(data)
                if found is None:
                    found = known[data] = (
                        self._names(data.decode("utf-8", "replace")) if any(mark in data for mark in self._markers) else set()
                    )
                if found:
                    if source == "environ" and _leftover_database(Path(process)):
                        inherited |= found
                    else:
                        names |= found
        return names, inherited

    def _busy_reason(self, name: str) -> str:
        if name in self._held:
            return "in_use"
        if any(name in self._entry_from_path(path) for path in self._worktrees):
            return "worktree"
        return "leftover_database"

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
        seen = (found, _signatures(path for name in found for path in (registrations / name, registrations / name / "gitdir")))
        if self._worktree_names[0] == seen:
            return self._worktree_names[1]
        result = self._git("-C", str(self.repo_root), "worktree", "list", "--porcelain", "-z", timeout=60)
        if result.returncode != 0:
            # Without the list a live worktree looks like litter. Stop.
            raise RuntimeError(f"cannot list worktrees: {result.stderr.strip()[:160]}")
        self._worktrees = {
            line.removeprefix("worktree ") for line in result.stdout.split("\0") if line.startswith("worktree ")
        }
        names = {name for path in self._worktrees for name in self._entry_from_path(path)}
        self._worktree_names = (seen, names)
        return names

    def _refusal(self, place: str, entry: Path, name: str, root: Path, *, whole: bool, own_git: bool = False) -> str | None:
        """Why `root` in `entry` must not be touched right now.

        The one check before every deletion of a file or a directory. Nothing it
        answers from may be older than the change it allows: files are parsed
        again when they changed, and the process table is read every time.
        """
        if not self._refresh_truth():
            return "state_unknown"
        if place == "run":
            reason = self._run_reason(entry.name, copies=not whole)
            if reason is not None:
                return reason
        if (whole and name in self.mentioned) or self._path_is_mentioned(root, entry):
            return "mentioned"
        if _holds_mount(root):
            return "mount"
        names = self.busy(refresh=True)
        if name in (names if whole else self._held):
            return self._busy_reason(name)
        if any(path.startswith(f"{root}/") or (path == str(root) and not own_git) for path in self._worktrees):
            return "worktree"
        return None

    # -- what an entry holds

    def inspect(self, path: Path, cutoff: float) -> tuple[float, int]:
        """(newest change, bytes), stopping at the first change after `cutoff`.

        Uses ctime as well as mtime: a freshly unpacked archive carries the
        old mtimes of its contents.
        """
        info = path.lstat()
        newest = max(info.st_mtime, info.st_ctime)
        size = info.st_blocks * 512
        pending = [path] if stat.S_ISDIR(info.st_mode) else []
        while pending and newest <= cutoff:
            try:
                children = list(os.scandir(pending.pop()))
            except FileNotFoundError:
                continue
            for child in children:
                try:
                    child_info = child.stat(follow_symlinks=False)
                except FileNotFoundError:
                    continue
                newest = max(newest, child_info.st_mtime, child_info.st_ctime)
                size += child_info.st_blocks * 512
                if stat.S_ISDIR(child_info.st_mode):
                    pending.append(Path(child.path))
        return newest, size

    def _relative(self, path: Path) -> Path:
        return path.relative_to(self.run_root if self.run_root in path.parents else self.root)

    def _tree(self, root: Path, *, own_git: bool = False) -> Tree:
        """Sort what `root` holds into files to compare and things that stay whatever they contain."""
        tree = Tree(root)
        pending = [root]
        while pending:
            path = pending.pop()
            try:
                # Nobody may open these, not even to compare them, so the name alone settles it.
                if in_protected_body_domain(self._relative(path)):
                    tree.kept["protected_body"] += 1
                    continue
                info = path.lstat()
                if stat.S_ISLNK(info.st_mode):
                    if _symlink_escapes(path, root if path != root else root.parent):
                        tree.kept["external_symlink"] += 1
                    else:
                        tree.files.append((path, info))
                elif stat.S_ISREG(info.st_mode):
                    tree.files.append((path, info))
                elif not stat.S_ISDIR(info.st_mode):
                    tree.kept["special_file"] += 1
                elif path.name in UNSEARCHED_DIRS:
                    tree.kept["unproven"] += 1
                else:
                    names = os.listdir(path)
                    if ".git" in names and not (own_git and path == root):
                        tree.kept["git_checkout"] += 1  # Its state is more than its files.
                        continue
                    tree.dirs.append((path, (info.st_dev, info.st_ino)))
                    pending.extend(path / item for item in names if not (path == root and item == ".git"))
            except OSError:
                tree.kept["unreadable"] += 1
        return tree

    def _prove(self, tree: Tree, *, all_or_nothing: bool) -> list[tuple[Path, str]]:
        """The files a pushed commit holds, each with the id of its content. The rest counts as kept."""
        published = self._published() if tree.files else frozenset()
        proven: list[tuple[Path, str]] = []
        for path, info in sorted(tree.files, key=lambda item: item[1].st_size):
            if self._out_of_time():
                return []
            try:
                blob = _blob_id(path, info)
            except OSError:
                blob = ""
            if blob in published:
                proven.append((path, blob))
                continue
            tree.kept["unproven"] += 1
            if all_or_nothing:
                return []
        # The largest first, so a sweep that is cut short has freed the most.
        return proven[::-1]

    def _git(self, *args: str, timeout: float = 120.0) -> subprocess.CompletedProcess[str]:
        # A partial clone would otherwise download what it only needs to name.
        return subprocess.run(
            ["git", "--no-optional-locks", *args], capture_output=True, text=True, errors="replace",
            check=False, timeout=timeout, env={**os.environ, "GIT_NO_LAZY_FETCH": "1"},
        )

    def _published(self) -> frozenset[str]:
        """Every object a pushed commit holds; empty, so nothing matches, when git cannot say."""
        try:
            refs = self._git("-C", str(self.repo_root), "for-each-ref", "--format=%(objectname) %(refname)", "refs/remotes/origin")
            if refs.returncode != 0:
                raise OSError(refs.stderr.strip()[:160])
            if self._published_objects is None or self._published_objects[0] != refs.stdout:
                result = self._git(
                    "-C", str(self.repo_root), "rev-list", "--objects", "--missing=allow-promisor",
                    "--remotes=origin", timeout=600,
                )
                if result.returncode != 0:
                    raise OSError(result.stderr.strip()[:160])
                self._published_objects = (
                    refs.stdout, frozenset(line.split(" ", 1)[0] for line in result.stdout.splitlines()),
                )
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
            directory = pending.pop()
            try:
                children = list(os.scandir(directory))
                subdirs = {child.name for child in children if child.is_dir(follow_symlinks=False)}
            except OSError:
                continue
            names = {child.name for child in children}
            if ".git" in names:
                yield directory, True
            elif (top and 2 * len(names & top) > len(top)) or (
                len(top_dirs) >= 2 and 2 * len(subdirs & top_dirs) >= len(top_dirs)
            ):
                yield directory, False
            else:
                pending.extend(directory / name for name in sorted(subdirs))

    def _registration(self, root: Path) -> tuple[Path, dict[Path, tuple[int, ...] | None]] | None:
        """(git directory, its files as they are now) of a worktree whose git side holds nothing unpushed.

        A commit only its reflog reaches, or content only its index holds, goes
        with the registration, so both are compared as well. A file git does not
        put there itself refuses.
        """
        try:
            if git_metadata_source_refusal(root) is not None:
                return None
            git_dir = git_link_target(root, read_plain_git_file(root / ".git"))
            common = self._common_dir
            if common is None or git_dir.parent != common / "worktrees":
                return None
            files = [root / ".git", git_dir]
            files.extend(Path(base) / name for base, dirs, names in os.walk(git_dir, onerror=_raise) for name in (*dirs, *names))
            before = _signatures(files)
            ids: set[str] = set()
            for path in files[2:]:
                relative = str(path.relative_to(git_dir))
                if relative in {"commondir", "gitdir", "index", "logs", "refs", "info", "HEAD"}:
                    continue
                if relative in {"config.worktree", "info/sparse-checkout"}:
                    # `git worktree add` copies these two from the main checkout.
                    if read_plain_git_file(path, limit=1 << 20) != read_plain_git_file(common / relative, limit=1 << 20):
                        return None
                elif relative == "logs/HEAD":
                    for line in read_plain_git_file(path, limit=1 << 24).splitlines():
                        ids.update(os.fsdecode(line).split(" ", 2)[:2])
                elif relative == "ORIG_HEAD":
                    ids.add(os.fsdecode(read_plain_git_file(path)).strip())
                else:
                    return None
            head = self._git("-C", str(root), "rev-parse", "--verify", "HEAD")
            index = self._git("-C", str(root), "ls-files", "--stage", "-z")
            if head.returncode or index.returncode:
                return None
            ids.add(head.stdout.strip())
            ids.update(line.split(" ", 2)[1] for line in index.stdout.split("\0") if line)
            if not {item for item in ids if item.strip("0")} <= self._published() or _signatures(files) != before:
                return None
            return git_dir, before
        except (OSError, ValueError, IndexError, subprocess.SubprocessError):
            return None

    # -- deleting

    def _delete(
        self, place: str, entry: Path, name: str, tree: Tree, proven: list[tuple[Path, str]], *,
        whole: bool, registration: tuple[Path, dict[Path, tuple[int, ...] | None]] | None = None,
    ) -> bool:
        """Delete `proven` and the directories that leaves empty. The only place anything is deleted.

        Asks `_refusal` again before each single one, and the first refusal ends
        it: what is left then stays, empty directories included.
        """
        root = tree.root
        own_git = registration is not None
        started = time.monotonic()

        def refusal() -> str | None:
            if self._out_of_time():
                return "out_of_time"
            if time.monotonic() - started >= RELEASE_SECONDS:
                return "time_share"
            release.checks += 1
            if registration is not None and _signatures(registration[1]) != registration[1]:
                return "changed"
            return self._refusal(place, entry, name, root, whole=whole, own_git=own_git)

        label = name if root == entry else f"{name}/{root.relative_to(entry)}"
        release = Release(
            label, "entry" if whole else "worktree" if own_git else "files", root, len(proven), tree.kept.total(),
        )
        reason = refusal()
        if reason is not None:
            self.keep(reason)
            return False
        release.evidence = self._evidence(place, entry)
        if not self._record_release(release, [path for path, _blob in proven], own_git):
            self.keep("audit_unwritable")
            return False

        def delete() -> str | None:
            identity = dict(tree.dirs)
            changed = False
            for path, blob in proven:
                if (reason := refusal()) is not None:
                    return reason
                changed |= not self._delete_file(release, path, blob, identity)
            reason = self._delete_directories(release, tree, refusal, keep_root=own_git)
            if reason is None and own_git and not changed:
                reason = self._delete_registration(release, root, refusal)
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
        return reason is None

    def _delete_file(self, release: Release, path: Path, blob: str, identity: dict[Path, tuple[int, int]]) -> bool:
        """Compare once more and delete, so no older answer about the content is relied on."""
        try:
            parent = path.parent
            if identity:
                there = parent.lstat()
                if os.path.realpath(parent) != str(parent) or (there.st_dev, there.st_ino) != identity[parent]:
                    return False
            info = path.lstat()
            if not (stat.S_ISREG(info.st_mode) or stat.S_ISLNK(info.st_mode)) or _blob_id(path, info) != blob:
                return False
            with _uninterrupted():
                if self.apply:
                    path.unlink()
                release.files += 1
                # Another name of the same file still holds its space.
                release.bytes += info.st_blocks * 512 if info.st_nlink == 1 else 0
        except OSError as exc:
            self._note_error(f"{release.name}: {exc}")
            return False
        return True

    def _delete_directories(
        self, release: Release, tree: Tree, refusal: Callable[[], str | None], *, keep_root: bool,
    ) -> str | None:
        if not self.apply and tree.kept:
            return None  # Which directories would be left empty only shows once the files are gone.
        for path, identity in reversed(tree.dirs):
            if keep_root and path == tree.root:
                continue
            try:
                info = path.lstat()
                if (info.st_dev, info.st_ino) != identity or (self.apply and os.listdir(path)):
                    continue  # It holds something that was kept, or that came meanwhile.
            except OSError:
                continue
            if (reason := refusal()) is not None:
                return reason
            with _uninterrupted(), contextlib.suppress(OSError):
                if self.apply:
                    path.rmdir()
                release.dirs += 1
        return None

    def _delete_registration(self, release: Release, root: Path, refusal: Callable[[], str | None]) -> str | None:
        """The link file, the empty directory, then git forgets that one worktree."""
        if not self.apply:
            return None
        if os.listdir(root) != [".git"]:
            return "changed"
        if (reason := refusal()) is not None:
            return reason
        link = read_plain_git_file(root / ".git")
        with _uninterrupted():
            (root / ".git").unlink()
            try:
                root.rmdir()
            except OSError:
                (root / ".git").write_bytes(link)  # Something came in between: it stays a worktree.
                return "changed"
            release.dirs += 1
        # Without --force: git drops a missing worktree's registration, and refuses a locked one.
        if self._git("-C", str(self.repo_root), "worktree", "remove", str(root)).returncode != 0:
            self._note_error(f"{release.name}: registration not removed")
            return "registration"
        return None

    # -- audit: on record before the first change, settled on disk after the last

    @property
    def _pending_path(self) -> Path | None:
        return self.report_dir / "release-pending.json" if self.report_dir else None

    def _evidence(self, place: str, entry: Path) -> dict[str, Any]:
        """What was known about the run when its files went."""
        if place != "run":
            return {}
        task = self._task_of(entry.name)
        return {
            "task": task,
            "task_status": self._status_of(task) if task else None,
            "run_finished_at": (self._receipt(entry.name) or {}).get("finished_at"),
        }

    def _record_release(self, release: Release, paths: list[Path], own_git: bool) -> bool:
        """Write down what is about to go, so even a kill leaves something to count from."""
        if self.apply and self._pending_path is not None:
            try:
                self.recover_release()
                files = []
                for path in paths:
                    info = path.lstat()
                    files.append([str(path.relative_to(release.root)), info.st_blocks * 512 if info.st_nlink == 1 else 0])
                write_json(self._pending_path, {
                    "id": release.id, "name": release.name, "checkout": release.kind, "root": str(release.root),
                    "kept_files": release.kept_files, "worktree": own_git, "evidence": release.evidence, "files": files,
                })
            except (KeyError, OSError, TypeError, ValueError) as exc:
                self._note_error(f"{release.name}: cannot record the release: {type(exc).__name__}: {exc}")
                return False
        self._release = release
        return True

    def settle_release(self, reason: str | None) -> None:
        """Put the release in progress on record with what it really did. `reason` is why it stopped early."""
        with _uninterrupted():
            release, self._release = self._release, None
            if release is None:
                return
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
        """Settle a release a kill left behind, by what is missing now. Nothing is deleted."""
        pending = self._pending_path
        if pending is None or not pending.exists():
            return
        record = json.loads(pending.read_text(encoding="utf-8"))
        root = Path(record["root"])
        if not self._is_booked(record["id"]):
            gone = [size for name, size in record["files"] if not os.path.lexists(root / name)]
            row = {
                "id": record["id"], "name": record["name"], "checkout": record["checkout"], "bytes": sum(gone),
                "files": len(gone), "kept_files": record["kept_files"] + len(record["files"]) - len(gone),
                **record["evidence"], "partial": True, "stopped": "killed", "recovered": True,
            }
            if (gone or not os.path.lexists(root)) and not self._book(row):
                raise OSError("the audit log cannot be written")
        if record["worktree"] and not os.path.lexists(root):
            self._git("-C", str(self.repo_root), "worktree", "remove", str(root))
        pending.unlink()

    def _is_booked(self, release_id: str) -> bool:
        for log in self.report_dir.glob("[0-9]*.jsonl") if self.report_dir else ():
            for line in log.read_text(encoding="utf-8", errors="replace").splitlines():
                with contextlib.suppress(ValueError):  # A line a kill cut short does not count.
                    if release_id in line and json.loads(line)["id"] == release_id:
                        return True
        return False

    def _append_log(self, entry: dict[str, Any]) -> bool:
        """Put one audit line on disk; False when it is not there."""
        if self.report_dir is None:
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

    # -- decisions

    def keep(self, reason: str) -> None:
        self.kept[reason] = self.kept.get(reason, 0) + 1

    def _note_error(self, text: str) -> None:
        if text[:240] not in self.errors:
            self.errors.append(text[:240])

    def _leave_undecided(self, name: str, size: int, reason: str) -> None:
        """Nothing uses it and nothing proves it is saved: for the operator to decide."""
        self.keep(reason)
        self.undecided.append({"name": name, "bytes": size, "because": reason})

    def consider(self, place: str, path: Path, name: str) -> bool:
        """Delete a whole entry when a pushed commit holds all of it. True when its checkouts may still go."""
        # Cheap answers first; `_delete` asks all of this again.
        if not self._refresh_truth():
            self.keep("state_unknown")
            return False
        if place == "run":
            reason = self._run_reason(path.name, copies=False)
            if reason in {"run_unknown", "task_unknown"}:
                self._leave_undecided(name, 0, reason)
                return False
            if reason is not None:
                self.keep(reason)
                return reason == "open_task" and self._run_reason(path.name, copies=True) is None
        if name in self.busy():
            reason = self._busy_reason(name)
            self.keep(reason)
            return reason != "in_use"
        if _holds_mount(path):
            self.keep("mount")
            return False
        cutoff = time.time() - self.settings["idle_hours"] * 3600.0
        newest, size = self.inspect(path, cutoff)
        if newest > cutoff:
            self.keep("recent")
            return True
        if name in self.mentioned:
            self.keep("mentioned")
            return True
        tree = self._tree(path)
        proven = [] if tree.kept else self._prove(tree, all_or_nothing=True)
        if self.truncated:
            return False
        if tree.kept:
            self._leave_undecided(name, size, min(tree.kept))
            return True
        self._delete(place, path, name, tree, proven, whole=True)
        return False

    def release_checkouts(self, place: str, entry: Path, name: str) -> None:
        """Give back the checkouts in an entry that stays."""
        if entry.is_symlink() or not entry.is_dir():
            return
        self.busy()  # Lists the registered worktrees.
        # Elsewhere than in an ended run's scratch a checkout has to look abandoned.
        idle_hours = self.settings["idle_hours"]
        if place == "run":
            idle_hours = min(COPY_IDLE_HOURS, idle_hours)
        for root, own_git in self._checkouts(entry):
            if self._out_of_time():
                return
            if own_git and (place != "run" or str(root) not in self._worktrees):
                continue  # A clone has refs and settings of its own; a worktree elsewhere may be somebody's desk.
            cutoff = time.time() - idle_hours * 3600.0
            newest, _size = self.inspect(root, cutoff)
            if newest > cutoff:
                self.keep("checkout_recent")
                continue
            tree = self._tree(root, own_git=own_git)
            registration = None
            if own_git:
                # Protected names are known by now, so git is only asked where there are none.
                registration = None if tree.kept else self._registration(root)
                proven = self._prove(tree, all_or_nothing=True) if registration else []
                if registration is None or tree.kept:
                    self.keep("checkout_unsaved")
                    continue
            else:
                proven = self._prove(tree, all_or_nothing=False)
                if not proven and not self.truncated:
                    self.keep("checkout_unsaved")
                    continue
            if self.truncated:
                return
            self._delete(place, entry, name, tree, proven, whole=False, registration=registration)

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
            self._guarded("tmp", path, f"tmp/{base.name}/{path.name}")

    def _guarded(self, place: str, path: Path, name: str) -> None:
        try:
            if self.consider(place, path, name):
                self.release_checkouts(place, path, name)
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
        for place, root in self._places:
            if not os.path.isdir(root):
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
        # An unreadable state would hide which runs are alive, so it is fatal.
        if not self._refresh_truth():
            raise RuntimeError(f"cannot tell which runs are alive: {self._truth_error}")
        if self.apply:
            try:
                self.recover_release()
            except (KeyError, OSError, TypeError, ValueError) as exc:
                self._note_error(f"cannot settle an earlier release: {type(exc).__name__}: {exc}")
        pytest_base = f"pytest-of-{getpass.getuser()}"
        exclude = [*DEFAULT_EXCLUDE, *self.settings["exclude"]]
        for place, path in self._entries():
            if self._out_of_time():
                break
            name = path.name
            if place == "tmp" and name == pytest_base:
                if path.is_dir() and not path.is_symlink():
                    self._pytest_runs(path)
            elif place == "tmp" and any(fnmatch.fnmatchcase(name, pattern) for pattern in exclude):
                self.keep("excluded")
            else:
                self._guarded(place, path, f"{place}/{name}")
        return self.report()

    def report(self) -> dict[str, Any]:
        largest = sorted(self.undecided, key=lambda item: -item["bytes"])[:UNDECIDED_LISTED]
        return {
            "finished_at": utc_now(),
            "applied": self.apply,
            "removed": self.removed,
            "copies": self.copies,
            "partial": self.partial,
            "bytes": self.bytes,
            "kept": self.kept,
            "undecided": {
                "count": len(self.undecided), "bytes": sum(item["bytes"] for item in self.undecided), "largest": largest,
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
            sweep.settle_release("terminated")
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
            )
            if args.apply:
                prev_sigterm = signal.signal(signal.SIGTERM, _on_sigterm)
            report = {**sweep.run(), **build_cache}
        except Exception as exc:
            error_text = f"{type(exc).__name__}: {exc}"[:240]
            if sweep is not None:
                sweep.errors.insert(0, error_text)
                report = sweep.report()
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
