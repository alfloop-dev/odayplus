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
import ctypes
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
import threading
import time
import urllib.parse
import uuid
from collections import Counter
from collections.abc import Callable, Iterable, Iterator
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import task_archive
from common import (
    ROOT,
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


def _resolve_pressure_mount_target(path: Path) -> Path:
    """Walk up to the nearest existing ancestor so statvfs works before a root is created."""
    cur = path
    while not cur.exists() and cur != cur.parent:
        cur = cur.parent
    return cur


def _disk_pressure_place_paths(config: dict[str, Any]) -> dict[str, Path]:
    """Actual tmp and run scan roots used for per-mount pressure detection."""
    places: dict[str, Path] = {}
    with contextlib.suppress(KeyError, OSError, TypeError, ValueError):
        raw_tmp = Path(worker_scratch_cleanup_settings(config)["root"])
        places["tmp"] = _resolve_pressure_mount_target(raw_tmp)
    with contextlib.suppress(KeyError, OSError, TypeError, ValueError):
        raw_run = run_scratch_root(config)
        places["run"] = _resolve_pressure_mount_target(raw_run)
    return places


def _disk_pressure_paths(config: dict[str, Any]) -> list[Path]:
    """Paths to measure for early disk pressure: watchdog ROOT, repo, state, and actual tmp/run scan roots."""
    candidates: list[Path] = [ROOT]
    for resolver in (
        lambda: repo_root_for_config(config),
        lambda: config_path(config, "state_file").parent,
    ):
        with contextlib.suppress(KeyError, OSError, TypeError, ValueError):
            candidates.append(_resolve_pressure_mount_target(resolver()))
    for place_path in _disk_pressure_place_paths(config).values():
        candidates.append(place_path)
    chosen: list[Path] = []
    seen_devs: set[int] = set()
    for path in candidates:
        try:
            dev = os.stat(path).st_dev
        except OSError:
            if path == ROOT:
                chosen.append(path)
            continue
        if dev not in seen_devs:
            seen_devs.add(dev)
            chosen.append(path)
    return chosen or [ROOT]


def _note_disk_pressure(
    config: dict[str, Any],
    record: dict[str, Any],
    used: float,
    *,
    pressured_places: Iterable[str] = (),
) -> bool:
    """Warn when any watched mount nears the watchdog limit, and again while it stays there."""
    if used < PRESSURE_USED_PERCENT:
        return record.pop("disk_pressure", None) is not None
    alerted = parse_utc_timestamp((record.get("disk_pressure") or {}).get("alerted_at"))
    if alerted is not None and (datetime.now(UTC) - alerted).total_seconds() < PRESSURE_REPEAT_SECONDS:
        return False
    places_list = sorted(set(pressured_places))
    place_note = f" (mounts: {', '.join(places_list)})" if places_list else ""
    write_activity_log(config, {
        "type": "disk_pressure",
        "message": (
            f"Disk {used:.1f}% used{place_note} (warning at {PRESSURE_USED_PERCENT:.0f}%): "
            "checking reconstructible scratch first; Docker changes require separate authorization"
        ),
        "disk_used_percent": round(used, 1),
        **({"pressured_places": places_list} if places_list else {}),
    })
    record["disk_pressure"] = {
        "alerted_at": utc_now(),
        "used_percent": round(used, 1),
        **({"pressured_places": places_list} if places_list else {}),
    }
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
    prev_error_stamp = record.get("error_report_stamp")
    prev_error = record.get("last_error")
    try:
        changed = _collect_report(config, record)
        if changed and record.get("report_stamp") != prev_stamp and record.get("error_report_stamp") == prev_error_stamp:
            record.pop("last_error", None)
    except (KeyError, OSError, TypeError, ValueError) as exc:
        collect_error = f"{type(exc).__name__}: {exc}"[:240]
        record["last_error"] = collect_error
        if record.get("report_stamp") != prev_stamp or prev_error != collect_error:
            changed = True
    pressure = False
    pressure_error: str | None = None
    used_values: list[float] = []
    dev_used: dict[int, float] = {}
    path_used: dict[Path, float] = {}
    place_paths = _disk_pressure_place_paths(config)
    try:
        pressure_paths = _disk_pressure_paths(config)
    except (KeyError, OSError, TypeError, ValueError) as exc:
        pressure_error = f"{type(exc).__name__}: {exc}"[:240]
        pressure_paths = [ROOT]
    for path in pressure_paths:
        dev: int | None = None
        try:
            dev = os.stat(path).st_dev
        except OSError as exc:
            pressure_error = pressure_error or f"{type(exc).__name__}: {exc}"[:240]
        try:
            val = _disk_used_percent(path)
        except (KeyError, OSError, TypeError, ValueError) as exc:
            pressure_error = pressure_error or f"{type(exc).__name__}: {exc}"[:240]
            continue
        used_values.append(val)
        path_used[path] = val
        if dev is not None:
            dev_used[dev] = max(dev_used.get(dev, 0.0), val)
    pressured_devs = {dev for dev, val in dev_used.items() if val >= PRESSURE_USED_PERCENT}
    pressured_places: list[str] = []
    for place_name, place_path in sorted(place_paths.items()):
        place_dev: int | None = None
        try:
            place_dev = os.stat(place_path).st_dev
        except OSError as exc:
            pressure_error = pressure_error or f"{type(exc).__name__}: {exc}"[:240]
        if place_path in path_used:
            place_val = path_used[place_path]
        elif place_dev is not None and place_dev in dev_used:
            place_val = dev_used[place_dev]
        else:
            try:
                place_val = _disk_used_percent(place_path)
            except (KeyError, OSError, TypeError, ValueError) as exc:
                pressure_error = pressure_error or f"{type(exc).__name__}: {exc}"[:240]
                continue
            used_values.append(place_val)
            path_used[place_path] = place_val
            if place_dev is not None:
                dev_used[place_dev] = max(dev_used.get(place_dev, 0.0), place_val)
        if place_val >= PRESSURE_USED_PERCENT or (place_dev is not None and place_dev in pressured_devs):
            pressured_places.append(place_name)
    if used_values:
        used = max(used_values)
        pressure = used >= PRESSURE_USED_PERCENT
        try:
            changed = _note_disk_pressure(config, record, used, pressured_places=pressured_places) or changed
        except (KeyError, OSError, TypeError, ValueError) as exc:
            pressure_error = pressure_error or f"{type(exc).__name__}: {exc}"[:240]
    if pressure_error is not None:
        # Preserve successful per-mount readings and still surface any mount error.
        collect_error = collect_error or pressure_error
        record["last_error"] = collect_error
    try:
        interval = max(60.0, settings["interval_seconds"])
        if pressure:
            interval = min(interval, PRESSURE_INTERVAL_SECONDS)
        for key, wait in (("last_started_at", interval), ("last_launch_failed_at", LAUNCH_RETRY_SECONDS)):
            at = parse_utc_timestamp(record.get(key))
            if at is not None and (datetime.now(UTC) - at).total_seconds() < wait:
                return changed
        if not _start_sweep(config, settings, pressure=pressure, pressured_places=pressured_places):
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
    changed = False
    error_path = _report_dir(config) / "last-error-report.json"
    try:
        err_stamp = error_path.stat().st_mtime_ns
    except FileNotFoundError:
        err_stamp = None
    if err_stamp is not None and record.get("error_report_stamp") != err_stamp:
        try:
            err_report = json.loads(error_path.read_text(encoding="utf-8"))
            if isinstance(err_report, dict):
                errs = err_report.get("errors") or []
                if errs:
                    record["last_error"] = str(errs[0])[:240]
                record["last_error_report"] = err_report
                write_activity_log(config, {
                    "type": "worker_scratch_cleanup_error",
                    "message": f"Worker scratch cleanup failed: {record.get('last_error') or 'unknown error'}",
                    "errors": errs[:10],
                })
        except (TypeError, ValueError):
            pass
        record["error_report_stamp"] = err_stamp
        changed = True
    path = _report_dir(config) / "last-report.json"
    try:
        stamp = path.stat().st_mtime_ns
    except FileNotFoundError:
        return changed
    if record.get("report_stamp") == stamp:
        return changed
    event: dict[str, Any] | None = None
    try:
        report = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(report, dict):
            raise ValueError("last-report.json must be a JSON object")
        capability = report.get("isolation_capability")
        if capability is not None and not isinstance(capability, dict):
            raise ValueError("isolation_capability must be a JSON object or null")
        if any(report.get(key) for key in ("removed", "copies", "partial", "errors")) or capability:
            event = {
                "type": "worker_scratch_cleanup",
                "message": (
                    f"Worker scratch mutation stopped: {capability.get('status', 'unknown')}; "
                    f"retained {capability.get('retained_items', 'unknown')} items, "
                    f"{capability.get('retained_allocated_bytes', 'unknown')} measured allocated bytes, "
                    f"{capability.get('unmeasured_items', 'unknown')} unmeasured items"
                    if capability else
                    f"Reclaimed {report.get('removed')} leftover scratch entries and "
                    f"{report.get('copies') or 0} finished checkouts, "
                    f"{int(report.get('bytes') or 0) / (1024 ** 3):.1f} GB"
                ),
                **{key: report.get(key) for key in (
                    "removed", "copies", "partial", "bytes", "kept", "kept_list", "undecided", "errors", "truncated",
                    "isolation_capability",
                )},
            }
    except FileNotFoundError:
        return changed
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


def _start_sweep(
    config: dict[str, Any],
    settings: dict[str, Any],
    *,
    pressure: bool = False,
    pressured_places: Iterable[str] = (),
) -> bool:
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
            "pressured_places": sorted(set(pressured_places)),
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


_RENAME_NOREPLACE = 1
_LIBC = ctypes.CDLL("libc.so.6", use_errno=True)
_LIBC.renameat2.argtypes = [ctypes.c_int, ctypes.c_char_p, ctypes.c_int, ctypes.c_char_p, ctypes.c_uint]
_LIBC.renameat2.restype = ctypes.c_int
QUARANTINE_PREFIX = ".scratch-cleanup-q-"
QUARANTINE_ITEM_NAME = "item"
MAX_SNAPSHOT_FILES = 20000
MAX_GIT_STAGE_ATTEMPTS = 2
DIR_DIGEST_CHUNK = 256
MAX_CURSOR_CHUNKS = 8192


def _process_thread_count(*, check_kernel_status: bool = False) -> int:
    """Return active thread count in this process.

    Checks `threading.active_count()` always, and parses `/proc/self/status`
    `Threads:` when `check_kernel_status` is True (production runtime with real
    `/proc`, avoiding false positives from C-level thread pools spawned by
    pytest/import harness). Fails closed to 2 when kernel status is unreadable.
    """
    active = threading.active_count()
    if not check_kernel_status:
        return active
    try:
        with open("/proc/self/status", encoding="utf-8", errors="replace") as handle:
            for line in handle:
                if line.startswith("Threads:"):
                    return max(active, int(line.split(":", 1)[1].strip()))
    except (OSError, ValueError):
        return max(active, 2)
    return max(active, 2)


def _renameat2_noreplace(src_dir_fd: int, src: str, dst_dir_fd: int, dst: str) -> None:
    """Atomically rename `src` to `dst` without ever replacing an existing destination."""
    rc = _LIBC.renameat2(src_dir_fd, os.fsencode(src), dst_dir_fd, os.fsencode(dst), _RENAME_NOREPLACE)
    if rc != 0:
        err = ctypes.get_errno()
        raise OSError(err, os.strerror(err), dst)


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
class _ParkedItem:
    """Identity proof for an item moved into a private quarantine directory or parked away."""

    parked: str
    target: Path
    identity: tuple[int, int]
    content_state: tuple[int, ...] | None
    is_dir: bool
    parent_identity: tuple[int, int]
    quarantine_dir: Path | None = None
    quarantine_dir_identity: tuple[int, int] | None = None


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
    parked_now: _ParkedItem | None = None
    staged_item: tuple[str, str, str, tuple[int, int], bool] | None = None
    stage: str = "pre_quarantine"
    deleting_started: bool = False
    restore_failed: bool = False
    settled_before_exit: bool = False
    continued_from: str | None = None
    pending_file: Path | None = None
    root_identity: tuple[int, int] | None = None
    root_is_dir: bool = True
    root_parent_identity: tuple[int, int] | None = None
    quarantine_dir: Path | None = None
    quarantine_dir_identity: tuple[int, int] | None = None
    quarantined_identity: tuple[int, int] | None = None
    dir_ids: dict[str, tuple[int, int]] = field(default_factory=dict)
    pending_files: list[list[Any]] = field(default_factory=list)
    pending_dirs: list[list[Any]] = field(default_factory=list)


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
        pressured_places: Iterable[str] = (),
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
        self.archive_corrections = status_file.parent / "ai-task-archive" / "corrections"
        self.pressure = pressure
        self.pressured_places: frozenset[str] = frozenset(pressured_places)
        self.apply = apply
        self.proc = proc
        self.report_dir = report_dir
        self.write_kept_list = write_kept_list
        self.listing_seconds = listing_seconds
        self.run_id = f"{datetime.now(UTC):%Y%m%dT%H%M%SZ}-{os.getpid()}-{uuid.uuid4().hex[:8]}"
        self.uid = os.getuid()
        self._same_uid_peers: int = 0
        self.deadline = time.monotonic() + settings["max_runtime_seconds"]
        self._share_end = self.deadline
        self._extra_busy_roots: list[str] = []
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
        self._archive_cache: dict[str, tuple[dict[Path, tuple[int, ...] | None], dict[str, Any] | None]] = {}
        self.parses: Counter[str] = Counter()
        self.scans = 0
        self.workers: dict[str, Any] = {}
        self.task_status: dict[str, str] = {}
        self._texts: list[str] = []
        self._mention_answers: dict[Path, bool] = {}
        self.mentioned: set[str] = set()
        self._truth_error: str | None = None
        self._occupancy_error: str | None = None
        self._write_failed: bool = False
        self._audit_failed: bool = False
        self._starvation_turn_granted: bool = False
        self._busy: tuple[float, set[str]] = (float("-inf"), set())
        self._held: set[str] = set()
        self._use_kinds: dict[str, set[str]] = {}
        self._worktrees: set[str] = set()
        self._worktree_names: tuple[Any, set[str]] = (None, set())
        self._common_dir: Path | None = None
        self._published_objects: tuple[str, frozenset[str]] | None = None
        self._project: tuple[frozenset[str], frozenset[str]] | None = None
        self._release: Release | None = None
        self._entry: Entry | None = None
        self._global_pending_corrupt: bool = False
        self._blocked_pending_roots: set[Path] = set()
        self.progress: dict[str, dict[str, Any]] = {"visited": {}, "measured": {}, "touched": {}, "meta": {}}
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
            if "workers" not in state or not isinstance(state["workers"], dict):
                raise ValueError("runtime state workers must be a JSON object")
            workers = state["workers"]
            if "tasks" not in board or not isinstance(board["tasks"], list):
                raise ValueError("status file tasks must be a list of JSON objects")
            tasks = board["tasks"]
            task_status: dict[str, str] = {}
            for task in tasks:
                if not isinstance(task, dict):
                    raise ValueError("status file tasks must be a list of JSON objects")
                raw_id = task.get("id")
                if not isinstance(raw_id, str) or not raw_id.strip():
                    raise ValueError("status file task id must be a non-empty string")
                raw_status = task.get("status")
                if raw_status is not None and not isinstance(raw_status, str):
                    raise ValueError("status file task status must be a string")
                task_status[raw_id.strip()] = (raw_status or "").strip().lower()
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
        self.task_status = task_status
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

    def _load_archived_task(self, task: str) -> dict[str, Any] | None:
        """Read an archived task through canonical `task_archive.load_archived_task`, including corrections."""
        normalized = task_archive.normalize_task_id(task)
        if not normalized or "/" in normalized or normalized.startswith("."):
            return None
        slug = urllib.parse.quote(normalized, safe="-_.")
        snap_path = self.archived_tasks / f"{slug}.json"
        corr_path = self.archive_corrections / f"{slug}.json"
        try:
            sigs = _signatures([snap_path, corr_path])
        except OSError:
            return None
        cached = self._archive_cache.get(normalized)
        if cached is not None and cached[0] == sigs:
            return cached[1]
        archive_root = self.status_file.parent / "ai-task-archive"
        prev = (
            task_archive.STATUS_ROOT,
            task_archive.ARCHIVE_DIR,
            task_archive.ARCHIVE_TASKS_DIR,
            task_archive.ARCHIVE_CORRECTIONS_DIR,
        )
        try:
            task_archive.STATUS_ROOT = self.status_file.parent
            task_archive.ARCHIVE_DIR = archive_root
            task_archive.ARCHIVE_TASKS_DIR = self.archived_tasks
            task_archive.ARCHIVE_CORRECTIONS_DIR = self.archive_corrections
            snapshot = task_archive.load_archived_snapshot(normalized)
            if not isinstance(snapshot, dict) or snapshot.get("task_id") != normalized:
                result: dict[str, Any] | None = None
            else:
                result = task_archive.load_archived_task(normalized)
        except (OSError, TypeError, ValueError):
            result = None
        finally:
            (
                task_archive.STATUS_ROOT,
                task_archive.ARCHIVE_DIR,
                task_archive.ARCHIVE_TASKS_DIR,
                task_archive.ARCHIVE_CORRECTIONS_DIR,
            ) = prev
        self.parses["archive"] += 1
        self._archive_cache[normalized] = (sigs, result)
        return result

    def _has_archive_correction(self, task: str) -> bool:
        normalized = task_archive.normalize_task_id(task)
        if not normalized or "/" in normalized or normalized.startswith("."):
            return False
        slug = urllib.parse.quote(normalized, safe="-_.")
        return os.path.lexists(self.archive_corrections / f"{slug}.json")

    def _status_of(self, task: str) -> str | None:
        """The card's status: from the board (respecting archive corrections), else canonical archive loader."""
        if task in self.task_status:
            live = self.task_status[task]
            if live == "done" and self._has_archive_correction(task):
                return "blocked"
            return live
        archived = self._load_archived_task(task)
        if archived is None:
            return "blocked" if self._has_archive_correction(task) else None
        status = task_archive.task_status(archived)
        return status or None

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
            root = self._places[0][1] if place == "tmp" else self._places[1][1]
            if root not in text:
                continue
            known = self._known.get(place) or set()
            if not known:
                continue
            longest = max(map(len, known))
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
            if "%" not in item:
                continue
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
            unescaped = re.sub(r"\\(.)", r"\1", item) if "\\" in item else item
            if unescaped != item:
                candidates.add(unescaped)
            # Extract quoted substrings intact (preserves spaces inside quotes).
            if "'" in item or '"' in item:
                for quoted in re.findall(r"'([^']*)'|\"([^\"]*)\"", item):
                    val = quoted[0] or quoted[1]
                    if val:
                        candidates.add(val)
            # Split PATH-like colon lists and compound shell tokens only when delimiters appear.
            pieces = (item,) if unescaped == item else (item, unescaped)
            for piece in pieces:
                if ":" in piece:
                    for part in piece.split(":"):
                        if part:
                            candidates.add(part)
                if any(ch in piece for ch in " \t\n\r\f\v|&;()<>"):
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

    @staticmethod
    def _has_dotdot_segment(cand: str) -> bool:
        return cand == ".." or cand.startswith("../") or "/../" in cand or cand.endswith("/..")

    @staticmethod
    def _resolve_real(
        path: str,
        cache: dict[str, str],
        missing: set[str] | None = None,
    ) -> str:
        cached = cache.get(path)
        if cached is not None:
            return cached
        if len(path) > 4096 or "\0" in path:
            cache[path] = path
            return path
        if (
            missing is not None
            and path.startswith("/")
            and ".." not in path
            and "/./" not in path
            and not path.endswith("/.")
            and "//" not in path
        ):
            parts = [part for part in path.split("/") if part]
            prefix = ""
            resolved = "/"
            for idx, part in enumerate(parts):
                prefix = f"{prefix}/{part}"
                if prefix in missing:
                    rest = "/".join(parts[idx:])
                    out = posixpath.join(resolved, rest)
                    cache[path] = out
                    return out
                pref_cached = cache.get(prefix)
                if pref_cached is not None:
                    resolved = pref_cached
                    continue
                candidate = posixpath.join(resolved, part)
                try:
                    st = os.lstat(candidate)
                except OSError:
                    missing.add(prefix)
                    rest = "/".join(parts[idx:])
                    out = posixpath.join(resolved, rest)
                    cache[path] = out
                    return out
                if stat.S_ISLNK(st.st_mode):
                    try:
                        resolved = os.path.realpath(candidate)
                    except (OSError, RuntimeError, ValueError):
                        resolved = candidate
                else:
                    resolved = candidate
                cache[prefix] = resolved
            cache[path] = resolved
            return resolved
        try:
            real = os.path.realpath(path)
        except (OSError, RuntimeError, ValueError):
            real = path
        cache[path] = real
        return real

    @staticmethod
    def _dir_entries(path: str, cache: dict[str, set[str] | None]) -> set[str] | None:
        if path in cache:
            return cache[path]
        if len(path) > 4096 or "\0" in path:
            cache[path] = None
            return None
        try:
            entries: set[str] | None = set(os.listdir(path))
        except OSError:
            entries = None
        cache[path] = entries
        return entries

    def _names_from_candidate(
        self,
        raw: str,
        proc_cwd: str | None,
        *,
        realpath_cache: dict[str, str] | None = None,
        dir_entries_cache: dict[str, set[str] | None] | None = None,
        missing_cache: set[str] | None = None,
        cand_cache: dict[tuple[str, str | None], set[str]] | None = None,
    ) -> set[str]:
        """Match original, ..-folded (including intermediate prefixes), cwd-joined, and realpath forms."""
        if not raw:
            return set()
        ckey = (raw, None if raw.startswith("/") else proc_cwd)
        if cand_cache is not None:
            cached = cand_cache.get(ckey)
            if cached is not None:
                return cached
        found: set[str] = set()
        rcache = realpath_cache if realpath_cache is not None else {}
        dcache = dir_entries_cache if dir_entries_cache is not None else {}
        mcache = missing_cache if missing_cache is not None else set()
        proc_cwd_real: str | None = None
        if proc_cwd and proc_cwd.startswith("/"):
            proc_cwd_real = self._resolve_real(proc_cwd, rcache, mcache)
        scratch_roots = tuple(root for _place, root in self._places) + tuple(self._extra_busy_roots)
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
            paths_to_fold: list[tuple[str, bool]] = [(spelled, "/" in spelled)]
            if not spelled.startswith("/") and proc_cwd:
                joined = posixpath.join(proc_cwd, spelled)
                should_resolve = (
                    "/" in spelled
                    or proc_cwd in scratch_roots
                    or any(proc_cwd.startswith(f"{r}/") for r in scratch_roots)
                )
                if not should_resolve:
                    entries = self._dir_entries(proc_cwd, dcache)
                    should_resolve = entries is None or spelled in entries
                paths_to_fold.append((joined, should_resolve))
                if proc_cwd_real and proc_cwd_real != proc_cwd:
                    joined_real = posixpath.join(proc_cwd_real, spelled)
                    should_resolve_real = (
                        "/" in spelled
                        or proc_cwd_real in scratch_roots
                        or any(proc_cwd_real.startswith(f"{r}/") for r in scratch_roots)
                    )
                    if not should_resolve_real:
                        entries_real = self._dir_entries(proc_cwd_real, dcache)
                        should_resolve_real = entries_real is None or spelled in entries_real
                    paths_to_fold.append((joined_real, should_resolve_real))
            for p, resolve_real in paths_to_fold:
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
                if p.startswith("/") and resolve_real:
                    real = self._spelled(self._resolve_real(p, rcache, mcache))
                    found |= self._names(real)
                    found |= self._entry_from_path(real)
        if cand_cache is not None:
            cand_cache[ckey] = found
        return found

    def _names_in_process(
        self,
        data: bytes,
        proc_cwd: str | None = None,
        *,
        realpath_cache: dict[str, str] | None = None,
        dir_entries_cache: dict[str, set[str] | None] | None = None,
        field_cache: dict[tuple[bytes, str | None], set[str]] | None = None,
        missing_cache: set[str] | None = None,
        cand_cache: dict[tuple[str, str | None], set[str]] | None = None,
    ) -> set[str]:
        """Match entries referenced by NUL-separated argv or environ bytes."""
        if not data:
            return set()
        rcache = realpath_cache if realpath_cache is not None else {}
        dcache = dir_entries_cache if dir_entries_cache is not None else {}
        fcache = field_cache if field_cache is not None else {}
        mcache = missing_cache if missing_cache is not None else set()
        ccache = cand_cache if cand_cache is not None else {}
        scratch_roots = tuple(root for _place, root in self._places) + tuple(self._extra_busy_roots)
        alias_prefixes = tuple(a for a, _r in self._aliases)
        cwd_in_scratch = False
        cwd_entries: set[str] | None = set()
        cwd_real_entries: set[str] | None = set()
        if proc_cwd is not None:
            cwd_real = self._resolve_real(proc_cwd, rcache, mcache) if proc_cwd.startswith("/") else proc_cwd
            cwd_in_scratch = any(
                c in scratch_roots or any(c.startswith(f"{r}/") for r in scratch_roots)
                for c in (proc_cwd, cwd_real)
            )
            if not cwd_in_scratch:
                cwd_entries = self._dir_entries(proc_cwd, dcache)
                cwd_real_entries = self._dir_entries(cwd_real, dcache) if cwd_real != proc_cwd else cwd_entries
        else:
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
            cache_key = (
                field_bytes,
                None if (
                    proc_cwd is None
                    or (
                        (field_bytes.startswith(b"/") or b"=/" in field_bytes)
                        and b" " not in field_bytes
                        and b":" not in field_bytes
                        and b"'" not in field_bytes
                        and b'"' not in field_bytes
                    )
                ) else proc_cwd,
            )
            cached_field = fcache.get(cache_key)
            if cached_field is not None:
                if cached_field:
                    found |= cached_field
                continue
            field_found: set[str] = set()
            f_low = field_bytes.lower()
            has_sep = (
                b"/" in field_bytes
                or b".." in field_bytes
                or b"\\" in field_bytes
                or b"%2f" in f_low
                or b"%2e" in f_low
            )
            if not has_sep and proc_cwd is None:
                fcache[cache_key] = field_found
                continue
            text = os.fsdecode(field_bytes)
            if not has_sep and not cwd_in_scratch and cwd_entries is not None and cwd_real_entries is not None:
                rhs = text.split("=", 1)[1] if "=" in text else text
                if (
                    rhs not in cwd_entries
                    and rhs not in cwd_real_entries
                    and not any(ch in text for ch in ("'", '"', " ", ":", "\t"))
                ):
                    fcache[cache_key] = field_found
                    continue
            for cand in self._expand_path_candidates(text):
                if not cand.startswith("/"):
                    if proc_cwd is None:
                        if (
                            not cand.startswith("file:")
                            and not any(r in cand for r in scratch_roots)
                            and not any(a in cand for a in alias_prefixes)
                        ):
                            continue
                    elif not cwd_in_scratch and not self._has_dotdot_segment(cand):
                        parts = [seg for seg in cand.split("/") if seg and seg != "."]
                        first_seg = parts[0] if parts else ""
                        if (
                            first_seg
                            and cwd_entries is not None
                            and cwd_real_entries is not None
                            and first_seg not in cwd_entries
                            and first_seg not in cwd_real_entries
                        ):
                            continue
                field_found |= self._names_from_candidate(
                    cand,
                    proc_cwd,
                    realpath_cache=rcache,
                    dir_entries_cache=dcache,
                    missing_cache=mcache,
                    cand_cache=ccache,
                )
            fcache[cache_key] = field_found
            if field_found:
                found |= field_found
        return found

    def _entry_from_path(self, path: str) -> set[str]:
        """The entry an absolute path lies in (plus active quarantine sentinel if matched)."""
        path = self._spelled(path)
        found = {
            f"{place}/{path[len(root) + 1:].split('/', 1)[0]}"
            for place, root in self._places
            if path.startswith(f"{root}/")
        }
        for extra_root in self._extra_busy_roots:
            if path == extra_root or path.startswith(f"{extra_root}/"):
                found.add("__quarantine__")
        return found

    def busy(self, *, refresh: bool = False) -> set[str]:
        """Entries a live process refers to. Half a minute old will do to skip one, never to delete one."""
        taken, names = self._busy
        if not refresh and time.monotonic() - taken < 30.0:
            return names
        self._occupancy_error = None
        names, use_kinds = self._process_names()
        self.scans += 1
        self._held = names
        self._use_kinds = use_kinds
        names = names | self._registered_worktrees()
        self._busy = (time.monotonic(), names)
        return names

    def _is_kernel_restricted(self, process: str, sub: str, proc_uid: int) -> bool:
        """True only when a live process belongs to a different UID.

        Same-UID unreadable entries (e.g. root-owned nodes on nondumpable
        processes) must fail closed as `occupancy_unknown`.
        """
        return proc_uid != self.uid

    def _note_occupancy_error(self, label: str) -> None:
        if self._occupancy_error is None:
            self._occupancy_error = label
            self._note_error(f"occupancy_unknown: {label}")

    def _process_names(self) -> tuple[set[str], dict[str, set[str]]]:
        """(entries in use, usage category names per entry — never env contents).

        Uses strictly per-scan caches so retargeted symlinks are always re-resolved.
        Records `self._occupancy_error` if any required source of a live process
        cannot be inspected (never exposing raw argv/environ contents).
        """
        names: set[str] = set()
        use_kinds: dict[str, set[str]] = {}
        self._same_uid_peers = 0
        own = str(os.getpid())
        scan_known: dict[tuple[str, bytes, str | None], set[str]] = {}
        realpath_cache: dict[str, str] = {}
        dir_entries_cache: dict[str, set[str] | None] = {}
        field_cache: dict[tuple[bytes, str | None], set[str]] = {}
        missing_cache: set[str] = set()
        cand_cache: dict[tuple[str, str | None], set[str]] = {}
        try:
            pids = os.listdir(self.proc)
        except OSError as exc:
            self._note_occupancy_error(f"proc_unreadable: {type(exc).__name__}")
            return names, use_kinds
        for pid in pids:
            if not pid.isdigit() or pid == own:
                continue
            process = f"{self.proc}/{pid}/"
            try:
                proc_stat = os.stat(process)
            except OSError as exc:
                if exc.errno in (errno.ENOENT, errno.ESRCH):
                    continue
                self._note_occupancy_error(f"pid_stat_unreadable: {type(exc).__name__}")
                continue
            proc_uid = proc_stat.st_uid
            try:
                with open(process + "stat", encoding="utf-8", errors="replace") as handle:
                    stat_text = handle.read()
                proc_state = stat_text.rsplit(")", 1)[1].strip().split()[0]
                if proc_state in {"Z", "X", "x"}:
                    continue
            except OSError:
                pass
            if proc_uid == self.uid:
                self._same_uid_peers += 1
            links: list[str] = ["cwd", "exe"]
            try:
                links.extend(f"fd/{number}" for number in os.listdir(process + "fd"))
            except OSError as exc:
                if exc.errno not in (errno.ENOENT, errno.ESRCH) and not self._is_kernel_restricted(process, "fd", proc_uid):
                    self._note_occupancy_error(f"fd_unreadable: {type(exc).__name__}")
            proc_cwd: str | None = None
            try:
                proc_cwd = os.readlink(process + "cwd").removesuffix(" (deleted)")
            except OSError as exc:
                if exc.errno not in (errno.ENOENT, errno.ESRCH) and not self._is_kernel_restricted(process, "cwd", proc_uid):
                    self._note_occupancy_error(f"cwd_unreadable: {type(exc).__name__}")
            for link in links:
                category = "fd" if link.startswith("fd/") else link
                try:
                    target = os.readlink(process + link)
                except OSError as exc:
                    if (
                        exc.errno not in (errno.ENOENT, errno.ESRCH)
                        and not self._is_kernel_restricted(process, link, proc_uid)
                    ):
                        self._note_occupancy_error(f"{category}_unreadable: {type(exc).__name__}")
                    continue
                cache_key = (category, os.fsencode(target), None)
                found = scan_known.get(cache_key)
                if found is None:
                    found = scan_known[cache_key] = self._names_from_candidate(
                        target,
                        None,
                        realpath_cache=realpath_cache,
                        dir_entries_cache=dir_entries_cache,
                        missing_cache=missing_cache,
                        cand_cache=cand_cache,
                    )
                if found:
                    names |= found
                    for item in found:
                        use_kinds.setdefault(item, set()).add(category)
            for source in ("cmdline", "environ"):
                try:
                    handle = os.open(process + source, os.O_RDONLY)
                except OSError as exc:
                    if exc.errno not in (errno.ENOENT, errno.ESRCH):
                        if source == "cmdline" or not self._is_kernel_restricted(process, source, proc_uid):
                            self._note_occupancy_error(f"{source}_unreadable: {type(exc).__name__}")
                    continue
                try:
                    data = b""
                    while chunk := os.read(handle, 1 << 17):
                        data += chunk
                except OSError as exc:
                    if exc.errno not in (errno.ENOENT, errno.ESRCH):
                        if source == "cmdline" or not self._is_kernel_restricted(process, source, proc_uid):
                            self._note_occupancy_error(f"{source}_unreadable: {type(exc).__name__}")
                    continue
                finally:
                    os.close(handle)
                cache_key = (source, data, proc_cwd)
                found = scan_known.get(cache_key)
                if found is None:
                    found = scan_known[cache_key] = self._names_in_process(
                        data,
                        proc_cwd,
                        realpath_cache=realpath_cache,
                        dir_entries_cache=dir_entries_cache,
                        field_cache=field_cache,
                        missing_cache=missing_cache,
                        cand_cache=cand_cache,
                    )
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
            result = self._git(
                "-C", str(self.repo_root), "rev-parse", "--path-format=absolute", "--git-common-dir",
                deadline=self.deadline,
            )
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
        result = self._git(
            "-C", str(self.repo_root), "worktree", "list", "--porcelain", "-z",
            timeout=60, deadline=self.deadline,
        )
        if result.returncode != 0:
            # Without the list a live worktree looks like litter. Stop.
            raise RuntimeError(f"cannot list worktrees: {result.stderr.strip()[:160]}")
        self._worktrees = {
            self._spelled(line.removeprefix("worktree ")) for line in result.stdout.split("\0") if line.startswith("worktree ")
        }
        names = {name for path in self._worktrees for name in self._entry_from_path(path)}
        self._worktree_names = (seen, names)
        return names

    def _mutation_isolation_refusal(
        self,
        q_fd: int | None = None,
        q_dir_id: tuple[int, int] | None = None,
        *,
        check_threads: bool = True,
    ) -> str | None:
        """Verify we have genuine UID-level isolation before mutating files on disk.

        0o700 mode and file F_SETLEASE do NOT isolate same-UID processes or
        concurrent threads sharing the directory namespace. Fail closed whenever
        occupancy is unknown, another live same-UID process exists, or (when
        check_threads is True) multiple threads exist in this process.
        """
        if self._occupancy_error is not None:
            return "occupancy_unknown"
        if self._same_uid_peers > 0:
            return "unisolated_same_uid"
        if check_threads and _process_thread_count(check_kernel_status=(self.proc == Path("/proc"))) > 1:
            return "unisolated_same_uid"
        if q_fd is not None:
            try:
                q_st = os.fstat(q_fd)
            except OSError:
                return "changed"
            if (
                q_st.st_uid != self.uid
                or (q_st.st_mode & 0o777) != 0o700
                or (q_dir_id is not None and (q_st.st_dev, q_st.st_ino) != q_dir_id)
            ):
                return "changed"
        return None

    def _refusal(self, place: str, entry: Path, name: str, root: Path, *, whole: bool) -> str | None:
        """Why `root` in `entry` must not be touched right now.

        The one check before and after quarantining an item.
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
        rel_obj = self._release
        parked_item = rel_obj.parked_now if rel_obj is not None else None
        parked_name: str | None = None
        added_known = False
        added_extras: list[str] = []
        active_q_dir: Path | None = (
            rel_obj.quarantine_dir if (rel_obj is not None and rel_obj.quarantine_dir is not None)
            else (parked_item.quarantine_dir if parked_item is not None else None)
        )
        if active_q_dir is not None:
            q_candidates = [str(active_q_dir)]
            resolved_q = str(active_q_dir.resolve(strict=False))
            if resolved_q not in q_candidates:
                q_candidates.append(resolved_q)
            for q_str in q_candidates:
                if q_str not in self._extra_busy_roots:
                    self._extra_busy_roots.append(q_str)
                    added_extras.append(q_str)
            q_mount_target = (
                active_q_dir / parked_item.parked if (parked_item is not None and parked_item.quarantine_dir == active_q_dir)
                else active_q_dir
            )
            if _holds_mount(active_q_dir) or _holds_mount(q_mount_target):
                for q_str in added_extras:
                    if q_str in self._extra_busy_roots:
                        self._extra_busy_roots.remove(q_str)
                return "mount"
        elif parked_item is not None and parked_item.target == entry:
            parked_name = f"{place}/{parked_item.parked}"
            known_place = self._known.setdefault(place, set())
            if parked_item.parked not in known_place:
                known_place.add(parked_item.parked)
                added_known = True
        try:
            names = self.busy(refresh=True)
        finally:
            if added_known and parked_item is not None:
                self._known.get(place, set()).discard(parked_item.parked)
            for q_str in added_extras:
                if q_str in self._extra_busy_roots:
                    self._extra_busy_roots.remove(q_str)
        # Positive occupancy matches always take precedence over `occupancy_unknown`.
        if (
            name in (names if whole else self._held)
            or (parked_name is not None and parked_name in self._held)
            or "__quarantine__" in self._held
        ):
            return self._busy_reason(name)
        if any(path == str(root) or path.startswith(f"{root}/") for path in self._worktrees):
            return "worktree"
        if self._occupancy_error is not None:
            return "occupancy_unknown"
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
        published = self._published(deadline=self.deadline) if tree.files else frozenset()
        if published is None:
            published = frozenset()
        proven = []
        for item in self._compare(tree, partly=partly):
            if item[2] in published:
                proven.append(item)
            else:
                tree.kept[item[0]] = "unproven"
        return proven[::-1]  # A sweep that is cut short has freed the most.

    def _git(
        self,
        *args: str,
        timeout: float = 120.0,
        deadline: float | None = None,
    ) -> subprocess.CompletedProcess[str]:
        # A partial clone would otherwise download what it only needs to name,
        # and local replace refs / grafts must never alter reachability proofs.
        effective_timeout = timeout
        if deadline is not None:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise subprocess.TimeoutExpired(["git", *args], 0.0)
            effective_timeout = min(timeout, remaining)
        env = {
            **os.environ,
            "GIT_NO_LAZY_FETCH": "1",
            "GIT_NO_REPLACE_OBJECTS": "1",
            "GIT_GRAFT_FILE": os.devnull,
        }
        return subprocess.run(
            ["git", "--no-optional-locks", "--no-replace-objects", *args],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="surrogateescape",
            check=False,
            timeout=effective_timeout,
            env=env,
        )

    def _published(self, *, deadline: float | None = None) -> frozenset[str] | None:
        """Every object a pushed commit holds; None when git cannot say or runs out of time."""
        try:
            refs = self._git(
                "-C", str(self.repo_root), "for-each-ref", "--format=%(objectname) %(refname)", "refs/remotes/origin",
                deadline=deadline,
            )
            if refs.returncode != 0:
                raise OSError(refs.stderr.strip()[:160])
            if self._published_objects is None or self._published_objects[0] != refs.stdout:
                started = time.monotonic()
                result = self._git(
                    "-C", str(self.repo_root), "rev-list", "--objects", "--missing=allow-promisor",
                    "--remotes=origin", timeout=600, deadline=deadline,
                )
                if result.returncode != 0:
                    raise OSError(result.stderr.strip()[:160])
                self._published_objects = (
                    refs.stdout, frozenset(line.split(" ", 1)[0] for line in result.stdout.splitlines()),
                )
                self._share_end = min(self._share_end + (time.monotonic() - started), self.deadline)
        except (OSError, subprocess.SubprocessError) as exc:
            self._published_objects = None
            self._note_error(f"cannot list pushed objects: {exc}")
            return None
        return self._published_objects[1]

    def _project_tree(self) -> tuple[frozenset[str], frozenset[str]]:
        """(names, directories) at the top of the project; empty, so nothing looks like it, when git cannot say."""
        if self._project is None:
            names, dirs = set(), set()
            try:
                result = self._git("-C", str(self.repo_root), "ls-tree", "-z", "HEAD", deadline=self.deadline)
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

    def _make_quarantine_dir(self, release_id: str, parent: Path, parent_dev: int) -> tuple[Path, tuple[int, int]]:
        """Create a private 0o700 quarantine directory on the same filesystem as `parent`."""
        if self.report_dir is not None:
            try:
                self.report_dir.mkdir(parents=True, exist_ok=True)
                if os.stat(self.report_dir).st_dev == parent_dev:
                    q_base = self.report_dir / ".quarantine"
                    q_base.mkdir(mode=0o700, parents=True, exist_ok=True)
                    os.chmod(q_base, 0o700)
                    q_dir = q_base / release_id
                    os.mkdir(q_dir, mode=0o700)
                    q_st = q_dir.lstat()
                    return q_dir, (q_st.st_dev, q_st.st_ino)
            except OSError:
                pass
        q_dir = parent / f"{QUARANTINE_PREFIX}{release_id}"
        os.mkdir(q_dir, mode=0o700)
        q_st = q_dir.lstat()
        return q_dir, (q_st.st_dev, q_st.st_ino)

    def _pending_payload(self, release: Release) -> dict[str, Any]:
        occupancy_paths = [str(release.root)]
        if release.quarantine_dir is not None:
            q_str = str(release.quarantine_dir)
            q_real = str(release.quarantine_dir.resolve(strict=False))
            for cand in (q_str, q_real, str(release.quarantine_dir / QUARANTINE_ITEM_NAME)):
                if cand not in occupancy_paths:
                    occupancy_paths.append(cand)
        tracked_items: dict[str, dict[str, Any]] = {}
        if release.quarantined_identity is not None or release.root_identity is not None:
            item_id = release.quarantined_identity or release.root_identity
            tracked_items[QUARANTINE_ITEM_NAME] = {
                "orig_rel": "",
                "parent_rel": "__q__",
                "leaf": release.root.name,
                "identity": list(item_id),
                "is_dir": release.root_is_dir,
            }
        if release.staged_item is not None:
            tracked_items[release.staged_item[0]] = {
                "orig_rel": (
                    release.staged_item[2] if not release.staged_item[1] or release.staged_item[1] == "__q__"
                    else f"{release.staged_item[1]}/{release.staged_item[2]}"
                ),
                "parent_rel": release.staged_item[1],
                "leaf": release.staged_item[2],
                "identity": list(release.staged_item[3]),
                "is_dir": release.staged_item[4],
            }
        return {
            "version": 2,
            "stage": release.stage,
            "id": release.id,
            "name": release.name,
            "checkout": release.kind,
            "root": str(release.root),
            "root_identity": list(release.root_identity) if release.root_identity is not None else None,
            "root_is_dir": release.root_is_dir,
            "root_parent_identity": list(release.root_parent_identity) if release.root_parent_identity is not None else None,
            "quarantine_dir": str(release.quarantine_dir) if release.quarantine_dir is not None else None,
            "quarantine_dir_identity": (
                list(release.quarantine_dir_identity) if release.quarantine_dir_identity is not None else None
            ),
            "quarantine_name": QUARANTINE_ITEM_NAME,
            "quarantined_identity": (
                list(release.quarantined_identity) if release.quarantined_identity is not None
                else (list(release.root_identity) if release.root_identity is not None else None)
            ),
            "occupancy_paths": occupancy_paths,
            "tracked_items": tracked_items,
            "restore_failed": release.restore_failed,
            "settled_before_exit": release.settled_before_exit,
            "continued_from": release.continued_from,
            "staged_item": (
                [
                    release.staged_item[0],
                    release.staged_item[1],
                    release.staged_item[2],
                    list(release.staged_item[3]),
                    release.staged_item[4],
                ]
                if release.staged_item is not None
                else None
            ),
            "planned_files": release.planned,
            "kept_files": release.kept_files,
            "evidence": release.evidence,
            "reclaimed_files": release.files,
            "reclaimed_dirs": release.dirs,
            "reclaimed_bytes": release.bytes,
            "files": release.pending_files,
            "dirs": release.pending_dirs,
        }

    def _is_blocked_by_pending(self, path: Path) -> bool:
        return any(
            path == blocked or path in blocked.parents or blocked in path.parents
            for blocked in self._blocked_pending_roots
        )

    def _choose_pending_file(self, release_id: str) -> Path | None:
        if self._pending_path is None:
            return None
        if not self._pending_path.exists():
            return self._pending_path
        if self._pending_dir is None:
            return self._pending_path
        return self._pending_dir / f"{release_id}.json"

    def _persist_pending(self, release: Release) -> bool:
        if not self.apply or self._pending_path is None:
            return True
        target = release.pending_file or self._pending_path
        release.pending_file = target
        try:
            target.parent.mkdir(parents=True, exist_ok=True)
            write_json(target, self._pending_payload(release))
            return True
        except (KeyError, OSError, TypeError, ValueError) as exc:
            self._note_error(f"{release.name}: cannot persist {target.name}: {type(exc).__name__}: {exc}")
            self._audit_failed = True
            self._write_failed = True
            return False

    def _delete(self, entry: Entry, tree: Tree, proven: list[Proven], *, whole: bool) -> str | None:
        """Delete `proven` only as a whole unit via a quarantine directory.

        Note: 0o700 mode and file F_SETLEASE do NOT isolate same-UID processes
        or concurrent threads sharing the directory namespace. Registered
        worktrees are never deleted here. Nothing is unlinked unless UID-level
        isolation holds (zero same-UID peer processes, single thread, 0o700
        owner-only quarantine dir) and every item is verified inside quarantine
        against pushed Git objects right before direct dir_fd deletion.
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

        if not self.apply:
            iso_r = self._mutation_isolation_refusal(check_threads=True)
            if iso_r is not None:
                self.keep(iso_r)
                return iso_r
            self._release = release
            identity = {**dict(tree.dirs), **tree.outside}

            def dry_run() -> str | None:
                changed = False
                for path, info, blob in proven:
                    folder = handle = None
                    try:
                        folder = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
                        if not self._is_in_place(path.parent, folder, identity):
                            changed = True
                            tree.kept[path] = "changed"
                            continue
                        if stat.S_ISREG(info.st_mode):
                            handle = os.open(path.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=folder)
                            try:
                                fcntl.fcntl(handle, fcntl.F_SETSIG, signal.SIGURG)
                                fcntl.fcntl(handle, fcntl.F_SETLEASE, fcntl.F_WRLCK)
                            except OSError as exc:
                                if exc.errno == errno.EAGAIN:
                                    return "in_use"
                                raise
                            if _content_state(os.fstat(handle)) != _content_state(info):
                                changed = True
                                tree.kept[path] = "changed"
                                continue
                            if _hash_content(handle, info.st_size, self._tick) != blob:
                                changed = True
                                tree.kept[path] = "changed"
                                continue
                        elif _link_id(os.readlink(path.name, dir_fd=folder)) != blob:
                            changed = True
                            tree.kept[path] = "changed"
                            continue
                    except _Stop as stop:
                        return str(stop)
                    except OSError as exc:
                        self._note_error(f"{release.name}: {exc}")
                        changed = True
                        tree.kept[path] = "changed"
                        continue
                    finally:
                        for opened in (handle, folder):
                            if opened is not None:
                                os.close(opened)
                    if (stop_r := refusal()) is not None:
                        return stop_r
                    entry.deleted.add(path)
                    release.files += 1
                    release.deleted.append(str(path.relative_to(release.root)))
                    release.bytes += info.st_blocks * 512 if info.st_nlink == 1 else 0
                if not changed and not tree.kept:
                    release.dirs += len(tree.dirs)
                return "changed" if changed else None

            reason = "interrupted"
            try:
                reason = dry_run()
            finally:
                self.settle_release(reason)
            if reason is not None:
                self.keep(reason)
            return reason

        # Apply path: refuse mutation if same-UID peers exist (cannot isolate directory mutations).
        iso_pre = self._mutation_isolation_refusal(check_threads=False)
        if iso_pre is not None:
            self.keep(iso_pre)
            return iso_pre
        # Apply path: corrupt pending blocks all writes; per-item unresolved pending blocks only that root.
        if self._global_pending_corrupt:
            self.keep("audit_unwritable")
            return "audit_unwritable"
        if self._is_blocked_by_pending(root):
            self.keep("pending_unresolved")
            return "pending_unresolved"
        release.pending_file = self._choose_pending_file(release.id)

        try:
            parent_fd = os.open(root.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        except OSError:
            self.keep("changed")
            return "changed"
        q_dir: Path | None = None
        q_fd: int | None = None
        try:
            expected_parent_id = tree.outside.get(root.parent)
            if expected_parent_id is None or not self._is_in_place(root.parent, parent_fd, tree.outside):
                self.keep("changed")
                return "changed"
            try:
                root_stat = os.stat(root.name, dir_fd=parent_fd, follow_symlinks=False)
            except OSError:
                self.keep("changed")
                return "changed"
            root_id = (root_stat.st_dev, root_stat.st_ino)
            root_is_dir = stat.S_ISDIR(root_stat.st_mode)
            if root_is_dir:
                known_dir_id = dict(tree.dirs).get(root)
                if known_dir_id is not None and root_id != known_dir_id:
                    self.keep("changed")
                    return "changed"
            elif len(proven) == 1 and proven[0][0] == root:
                if _content_state(root_stat) != _content_state(proven[0][1]):
                    self.keep("changed")
                    return "changed"

            release.root_identity = root_id
            release.quarantined_identity = root_id
            release.root_is_dir = root_is_dir
            release.root_parent_identity = expected_parent_id
            release.pending_files = []
            for path, info, _blob in proven:
                rel = "" if path == root else str(path)[len(str(root)) + 1:]
                release.pending_files.append([
                    rel, info.st_blocks * 512 if info.st_nlink == 1 else 0, info.st_dev, info.st_ino,
                    stat.S_IFMT(info.st_mode),
                ])
            release.pending_dirs = []
            for d_path, d_id in reversed(tree.dirs):
                rel_d = "" if d_path == root else str(d_path)[len(str(root)) + 1:]
                release.pending_dirs.append([rel_d, d_id[0], d_id[1]])

            try:
                q_dir, q_dir_id = self._make_quarantine_dir(release.id, root.parent, root_stat.st_dev)
                q_fd = os.open(q_dir, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
            except OSError as exc:
                self._note_error(f"{release.name}: cannot create quarantine dir: {exc}")
                if q_dir is not None:
                    with contextlib.suppress(OSError):
                        os.rmdir(q_dir)
                self.keep("audit_unwritable")
                return "audit_unwritable"
            q_stat = os.fstat(q_fd)
            if (q_stat.st_dev, q_stat.st_ino) != q_dir_id:
                with contextlib.suppress(OSError):
                    os.rmdir(q_dir)
                self.keep("changed")
                return "changed"
            release.quarantine_dir = q_dir
            release.quarantine_dir_identity = q_dir_id
            release.stage = "pre_quarantine"

            if not self._persist_pending(release):
                with contextlib.suppress(OSError):
                    os.rmdir(q_dir)
                self.keep("audit_unwritable")
                return "audit_unwritable"
            self._release = release

            # Atomically move the whole unit out of its original name into quarantine.
            moved_into_quarantine = False
            try:
                with _uninterrupted():
                    if not self._is_in_place(root.parent, parent_fd, {root.parent: expected_parent_id}):
                        raise OSError(errno.ESTALE, "parent directory replaced", str(root.parent))
                    cur_stat = os.stat(root.name, dir_fd=parent_fd, follow_symlinks=False)
                    if (cur_stat.st_dev, cur_stat.st_ino) != root_id or stat.S_ISDIR(cur_stat.st_mode) != root_is_dir:
                        raise OSError(errno.ESTALE, "root identity changed", str(root))
                    _renameat2_noreplace(parent_fd, root.name, q_fd, QUARANTINE_ITEM_NAME)
                    moved_into_quarantine = True
                    release.stage = "quarantined"
                    release.quarantined_identity = root_id
                    q_item_stat = os.stat(QUARANTINE_ITEM_NAME, dir_fd=q_fd, follow_symlinks=False)
                    actual_id = (q_item_stat.st_dev, q_item_stat.st_ino)
                    actual_is_dir = stat.S_ISDIR(q_item_stat.st_mode)
                    release.quarantined_identity = actual_id
                    release.parked_now = _ParkedItem(
                        parked=QUARANTINE_ITEM_NAME,
                        target=root,
                        identity=actual_id,
                        content_state=_content_state(q_item_stat) if not actual_is_dir else None,
                        is_dir=actual_is_dir,
                        parent_identity=expected_parent_id,
                        quarantine_dir=q_dir,
                        quarantine_dir_identity=q_dir_id,
                    )
            except OSError as exc:
                if exc.errno not in (errno.ENOENT, errno.ESTALE):
                    self._note_error(f"{release.name}: {exc}")
                if moved_into_quarantine:
                    # Rename already succeeded: NEVER discard pending or delete q_dir!
                    release.stage = "quarantined"
                    release.quarantined_identity = root_id
                    release.parked_now = _ParkedItem(
                        parked=QUARANTINE_ITEM_NAME,
                        target=root,
                        identity=root_id,
                        content_state=None,
                        is_dir=root_is_dir,
                        parent_identity=expected_parent_id,
                        quarantine_dir=q_dir,
                        quarantine_dir_identity=q_dir_id,
                    )
                    self._persist_pending(release)
                    self._blocked_pending_roots.add(root)
                    self._release = None
                    self.keep("changed")
                    return "changed"
                release.parked_now = None
                with contextlib.suppress(OSError):
                    os.rmdir(q_dir)
                if release.pending_file is not None:
                    with contextlib.suppress(OSError):
                        release.pending_file.unlink(missing_ok=True)
                self._release = None
                self.keep("changed")
                return "changed"

            def run_in_quarantine() -> str | None:
                if not self._persist_pending(release):
                    self._restore_parked(release, parent_fd, src_dir_fd=q_fd)
                    return "audit_unwritable"
                assert release.parked_now is not None
                if release.parked_now.identity != root_id or release.parked_now.is_dir != root_is_dir:
                    self._restore_parked(release, parent_fd, src_dir_fd=q_fd)
                    return "changed"
                # Re-check occupancy (including quarantine path), mentions, mounts, board/task truth.
                stop_r = refusal()
                if stop_r is not None:
                    self._restore_parked(release, parent_fd, src_dir_fd=q_fd)
                    return stop_r
                # Re-verify entire quarantined unit against pushed objects with exclusive leases.
                published = self._published(deadline=self.deadline) if proven else frozenset()
                if published is None:
                    self._restore_parked(release, parent_fd, src_dir_fd=q_fd)
                    return "published_objects_unknown"
                verify_err, verified_files, verified_dirs, dir_ids = self._verify_quarantined_item(
                    q_dir, q_fd, q_dir_id, root, root_id, root_is_dir, published,
                )
                if verify_err is not None:
                    self._restore_parked(release, parent_fd, src_dir_fd=q_fd)
                    return verify_err
                release.dir_ids = dir_ids
                # Final refusal + mutation isolation check right before entering deleting stage (0 bytes deleted).
                stop_r = refusal()
                if stop_r is not None:
                    self._restore_parked(release, parent_fd, src_dir_fd=q_fd)
                    return stop_r
                iso_r = self._mutation_isolation_refusal(q_fd, q_dir_id, check_threads=True)
                if iso_r is not None:
                    self._restore_parked(release, parent_fd, src_dir_fd=q_fd)
                    return iso_r
                # Enter deleting stage and record it on disk before removing a single byte.
                release.stage = "deleting"
                release.deleting_started = True
                if not self._persist_pending(release):
                    release.deleting_started = False
                    release.stage = "quarantined"
                    self._restore_parked(release, parent_fd, src_dir_fd=q_fd)
                    return "audit_unwritable"
                return self._delete_quarantined_contents(
                    release, entry, q_dir, q_fd, q_dir_id, root, root_is_dir,
                    verified_files, verified_dirs, dir_ids, published, refusal,
                )

            reason = "interrupted"
            try:
                reason = run_in_quarantine()
            finally:
                self.settle_release(reason)
            if reason is None:
                entry.gone = (root == entry.path)
            else:
                self.keep(reason)
            return reason
        finally:
            if q_fd is not None:
                os.close(q_fd)
            os.close(parent_fd)

    def _verify_quarantined_item(
        self,
        q_dir: Path,
        q_fd: int,
        q_dir_id: tuple[int, int],
        orig_root: Path,
        root_id: tuple[int, int] | None,
        root_is_dir: bool | None,
        published: frozenset[str],
        *,
        item_name: str = QUARANTINE_ITEM_NAME,
        allowed_files: dict[str, tuple[int, int]] | None = None,
        allowed_dirs: dict[str, tuple[int, int]] | None = None,
    ) -> tuple[
        str | None,
        list[tuple[str, os.stat_result, str]],
        list[tuple[str, tuple[int, int]]],
        dict[str, tuple[int, int]],
    ]:
        """Single iterative walk inside quarantine with O_NOFOLLOW, leases, and blob proof.

        Opens and closes one directory fd per iteration (no duplicate subtree walker,
        no FD-limit risk). When `allowed_files` / `allowed_dirs` are supplied (during
        pending continuation), every encountered file/dir must match its exact
        persisted relative path and `(st_dev, st_ino)` identity; anything newly
        added or swapped returns `"untracked_leftover"`.
        """
        q_st = os.fstat(q_fd)
        if (q_st.st_dev, q_st.st_ino) != q_dir_id:
            return "changed", [], [], {}
        try:
            item_st = os.stat(item_name, dir_fd=q_fd, follow_symlinks=False)
        except OSError:
            return "changed", [], [], {}
        actual_root_id = (item_st.st_dev, item_st.st_ino)
        actual_is_dir = stat.S_ISDIR(item_st.st_mode)
        if root_id is not None and actual_root_id != root_id:
            return "changed", [], [], {}
        if root_is_dir is not None and actual_is_dir != root_is_dir:
            return "changed", [], [], {}
        if actual_is_dir and allowed_dirs is not None:
            if allowed_dirs.get("") != actual_root_id:
                return "untracked_leftover", [], [], {}
        elif not actual_is_dir and allowed_files is not None:
            if allowed_files.get("") != actual_root_id:
                return "untracked_leftover", [], [], {}
        q_item_path = q_dir / item_name
        if _holds_mount(q_item_path):
            return "mount", [], [], {}

        def check_leaf(dir_fd: int, leaf_name: str, orig_path: Path, st: os.stat_result) -> tuple[str | None, str]:
            if in_protected_body_domain(self._relative(orig_path)):
                return "protected_body", ""
            if stat.S_ISLNK(st.st_mode):
                try:
                    raw = os.readlink(leaf_name, dir_fd=dir_fd)
                    bound = orig_root.parent if orig_path == orig_root else orig_root
                    target = Path(os.path.join(orig_path.parent, raw)).resolve(strict=False)
                    if target != bound.resolve(strict=False) and bound.resolve(strict=False) not in target.parents:
                        return "external_symlink", ""
                    blob = _link_id(raw)
                    if blob not in published:
                        return "unproven", ""
                    return None, blob
                except (OSError, RuntimeError):
                    return "unreadable", ""
            if stat.S_ISREG(st.st_mode):
                fd: int | None = None
                try:
                    fd = os.open(leaf_name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=dir_fd)
                    try:
                        fcntl.fcntl(fd, fcntl.F_SETSIG, signal.SIGURG)
                        fcntl.fcntl(fd, fcntl.F_SETLEASE, fcntl.F_WRLCK)
                    except OSError as exc:
                        if exc.errno == errno.EAGAIN:
                            return "in_use", ""
                        raise
                    fst = os.fstat(fd)
                    if _content_state(fst) != _content_state(st):
                        return "changed", ""
                    blob = _hash_content(fd, fst.st_size, self._tick)
                    if _content_state(os.stat(leaf_name, dir_fd=dir_fd, follow_symlinks=False)) != _content_state(fst):
                        return "changed", ""
                    if fcntl.fcntl(fd, fcntl.F_GETLEASE) != fcntl.F_WRLCK:
                        return "in_use", ""
                    if blob not in published:
                        return "unproven", ""
                    return None, blob
                except _Stop as stop:
                    return str(stop), ""
                except OSError:
                    return "changed", ""
                finally:
                    if fd is not None:
                        os.close(fd)
            return "special_file", ""

        if not actual_is_dir:
            err, blob = check_leaf(q_fd, item_name, orig_root, item_st)
            return err, ([] if err else [("", item_st, blob)]), [], {}

        def open_rel(rel_dir: str, expected_id: tuple[int, int]) -> int:
            fd = os.open(item_name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=q_fd)
            try:
                cur_rel = ""
                st_cur = os.fstat(fd)
                if cur_rel in dir_ids and (st_cur.st_dev, st_cur.st_ino) != dir_ids[cur_rel]:
                    raise OSError(errno.ESTALE, "dir identity changed", cur_rel)
                for seg in (s for s in rel_dir.split("/") if s):
                    nxt = os.open(seg, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fd)
                    os.close(fd)
                    fd = nxt
                    cur_rel = seg if cur_rel == "" else f"{cur_rel}/{seg}"
                    st_cur = os.fstat(fd)
                    if cur_rel in dir_ids and (st_cur.st_dev, st_cur.st_ino) != dir_ids[cur_rel]:
                        raise OSError(errno.ESTALE, "dir identity changed", cur_rel)
                st_end = os.fstat(fd)
                if (st_end.st_dev, st_end.st_ino) != expected_id:
                    raise OSError(errno.ESTALE, "dir identity changed", rel_dir)
                return fd
            except OSError:
                os.close(fd)
                raise

        verified_files: list[tuple[str, os.stat_result, str]] = []
        verified_dirs: list[tuple[str, tuple[int, int]]] = []
        dir_ids: dict[str, tuple[int, int]] = {"": actual_root_id}
        walk_stack: list[tuple[str, tuple[int, int]]] = [("", actual_root_id)]
        try:
            while walk_stack:
                self._tick()
                rel_dir, cur_id = walk_stack.pop()
                try:
                    cur_fd = open_rel(rel_dir, cur_id)
                except OSError:
                    return "changed", [], [], {}
                try:
                    verified_dirs.append((rel_dir, cur_id))
                    try:
                        names = sorted(os.listdir(cur_fd))
                    except OSError:
                        return "unreadable", [], [], {}
                    if ".git" in names:
                        return "git_checkout", [], [], {}
                    for name in names:
                        child_rel = name if rel_dir == "" else f"{rel_dir}/{name}"
                        orig_child = orig_root / child_rel
                        if in_protected_body_domain(self._relative(orig_child)):
                            return "protected_body", [], [], {}
                        try:
                            cst = os.stat(name, dir_fd=cur_fd, follow_symlinks=False)
                        except OSError:
                            return "changed", [], [], {}
                        if stat.S_ISDIR(cst.st_mode):
                            if name in UNSEARCHED_DIRS:
                                return "unproven", [], [], {}
                            if cst.st_dev != actual_root_id[0]:
                                return "mount", [], [], {}
                            if _holds_mount(q_item_path / child_rel):
                                return "mount", [], [], {}
                            child_id = (cst.st_dev, cst.st_ino)
                            if allowed_dirs is not None and allowed_dirs.get(child_rel) != child_id:
                                return "untracked_leftover", [], [], {}
                            dir_ids[child_rel] = child_id
                            walk_stack.append((child_rel, child_id))
                        else:
                            child_id = (cst.st_dev, cst.st_ino)
                            if allowed_files is not None and allowed_files.get(child_rel) != child_id:
                                return "untracked_leftover", [], [], {}
                            err, blob = check_leaf(cur_fd, name, orig_child, cst)
                            if err is not None:
                                return err, [], [], {}
                            verified_files.append((child_rel, cst, blob))
                finally:
                    os.close(cur_fd)
            verified_dirs.reverse()
            return None, verified_files, verified_dirs, dir_ids
        except _Stop as stop:
            return str(stop), [], [], {}

    def _open_verified_quarantine_parent(
        self,
        q_fd: int,
        q_dir_id: tuple[int, int],
        rel_path: str,
        dir_ids: dict[str, tuple[int, int]],
        *,
        is_root_item: bool = False,
        item_name: str = QUARANTINE_ITEM_NAME,
    ) -> tuple[int, str, tuple[int, int]]:
        """Open parent dir fd inside quarantine verifying EVERY ancestor inode against `dir_ids`."""
        q_st = os.fstat(q_fd)
        if (q_st.st_dev, q_st.st_ino) != q_dir_id:
            raise OSError(errno.ESTALE, "quarantine dir identity changed")
        if is_root_item or rel_path == "":
            return os.dup(q_fd), item_name, q_dir_id
        parts = rel_path.split("/")
        fd = os.open(item_name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=q_fd)
        try:
            cur_rel = ""
            st_cur = os.fstat(fd)
            cur_id = (st_cur.st_dev, st_cur.st_ino)
            if cur_id != dir_ids.get(cur_rel):
                raise OSError(errno.ESTALE, "quarantine root dir identity changed")
            for seg in parts[:-1]:
                nxt = os.open(seg, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fd)
                os.close(fd)
                fd = nxt
                cur_rel = seg if cur_rel == "" else f"{cur_rel}/{seg}"
                st_cur = os.fstat(fd)
                cur_id = (st_cur.st_dev, st_cur.st_ino)
                if cur_id != dir_ids.get(cur_rel):
                    raise OSError(errno.ESTALE, "quarantine parent dir identity changed", cur_rel)
            return fd, parts[-1], cur_id
        except OSError:
            os.close(fd)
            raise

    def _restore_staged_item(
        self,
        release: Release,
        q_fd: int,
        q_dir_id: tuple[int, int],
        dir_ids: dict[str, tuple[int, int]],
        *,
        item_name: str = QUARANTINE_ITEM_NAME,
    ) -> bool:
        """Atomically move a staged `.u-*` entry back inside quarantine without overwriting."""
        staged = release.staged_item
        if staged is None:
            return True
        stage_name, parent_rel, orig_leaf, expected_id, is_dir = staged
        pfd: int | None = None
        try:
            with _uninterrupted():
                q_st = os.fstat(q_fd)
                if (q_st.st_dev, q_st.st_ino) != q_dir_id:
                    release.restore_failed = True
                    return False
                if parent_rel == "__q__":
                    pfd = os.dup(q_fd)
                else:
                    fake_rel = f"{parent_rel}/{orig_leaf}" if parent_rel else orig_leaf
                    pfd, _leaf, _pid = self._open_verified_quarantine_parent(
                        q_fd, q_dir_id, fake_rel, dir_ids, is_root_item=False, item_name=item_name,
                    )
                st = os.stat(stage_name, dir_fd=q_fd, follow_symlinks=False)
                if (st.st_dev, st.st_ino) != expected_id or stat.S_ISDIR(st.st_mode) != is_dir:
                    release.restore_failed = True
                    self._note_error(f"{release.name}: staged item identity changed")
                    return False
                _renameat2_noreplace(q_fd, stage_name, pfd, orig_leaf)
                release.staged_item = None
                return True
        except OSError as exc:
            release.restore_failed = True
            self._note_error(f"{release.name}: cannot restore staged {orig_leaf}: {exc}")
            return False
        finally:
            if pfd is not None:
                os.close(pfd)

    def _delete_quarantined_contents(
        self,
        release: Release,
        entry: Entry,
        q_dir: Path,
        q_fd: int,
        q_dir_id: tuple[int, int],
        orig_root: Path,
        root_is_dir: bool,
        verified_files: list[tuple[str, os.stat_result, str]],
        verified_dirs: list[tuple[str, tuple[int, int]]],
        dir_ids: dict[str, tuple[int, int]],
        published: frozenset[str],
        refusal: Callable[[], str | None],
        *,
        item_name: str = QUARANTINE_ITEM_NAME,
    ) -> str | None:
        """Delete already-verified items directly inside quarantine via verified dir_fds.

        The unsafe per-item `.u-<uuid>` temporary rename layer is discarded.
        Before every unlink/rmdir we require UID-level mutation isolation
        (`_mutation_isolation_refusal`: zero same-UID peer processes, single
        thread, 0o700 owner-only quarantine dir), full `refusal()` pass, and
        (for regular files) an exclusive `F_SETLEASE(F_WRLCK)` held across
        content hashing and final `os.unlink`.
        """
        q_st = os.fstat(q_fd)
        if (q_st.st_dev, q_st.st_ino) != q_dir_id:
            return "changed"
        unlinked_inodes: set[tuple[int, int]] = set()
        lease_broken = [False]
        prev_sigurg = None
        if threading.current_thread() is threading.main_thread():
            def _on_sigurg(_signum: int, _frame: Any) -> None:
                lease_broken[0] = True
            prev_sigurg = signal.signal(signal.SIGURG, _on_sigurg)

        try:
            # Unified direct dir_fd file/symlink deletion loop inside verified quarantine.
            for rel_file, info, expected_blob in verified_files:
                try:
                    self._tick()
                except _Stop as stop:
                    return str(stop)
                pfd: int | None = None
                handle: int | None = None
                try:
                    pfd, leaf, expected_pfd_id = self._open_verified_quarantine_parent(
                        q_fd, q_dir_id, rel_file, dir_ids, is_root_item=(not root_is_dir), item_name=item_name,
                    )
                    expected_id = (info.st_dev, info.st_ino)
                    pre_st = os.stat(leaf, dir_fd=pfd, follow_symlinks=False)
                    if (
                        (pre_st.st_dev, pre_st.st_ino) != expected_id
                        or _content_state(pre_st) != _content_state(info)
                        or (
                            (pre_st.st_dev, pre_st.st_ino) not in unlinked_inodes
                            and pre_st.st_ctime_ns != info.st_ctime_ns
                        )
                    ):
                        return "changed"

                    fst: os.stat_result | None = None
                    if stat.S_ISREG(info.st_mode):
                        lease_broken[0] = False
                        handle = os.open(leaf, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=pfd)
                        try:
                            fcntl.fcntl(handle, fcntl.F_SETSIG, signal.SIGURG)
                            fcntl.fcntl(handle, fcntl.F_SETLEASE, fcntl.F_WRLCK)
                        except OSError as exc:
                            if exc.errno == errno.EAGAIN:
                                return "in_use"
                            raise
                        fst = os.fstat(handle)
                        if (
                            not stat.S_ISREG(fst.st_mode)
                            or _content_state(fst) != _content_state(info)
                            or (
                                (fst.st_dev, fst.st_ino) not in unlinked_inodes
                                and fst.st_ctime_ns != info.st_ctime_ns
                            )
                        ):
                            return "changed"
                        actual_blob = _hash_content(handle, fst.st_size, self._tick)
                        if actual_blob != expected_blob or actual_blob not in published:
                            return "changed"
                        if lease_broken[0] or fcntl.fcntl(handle, fcntl.F_GETLEASE) != fcntl.F_WRLCK:
                            return "in_use"
                    elif stat.S_ISLNK(info.st_mode):
                        lst = os.stat(leaf, dir_fd=pfd, follow_symlinks=False)
                        if (
                            not stat.S_ISLNK(lst.st_mode)
                            or _content_state(lst) != _content_state(info)
                        ):
                            return "changed"
                        raw_link = os.readlink(leaf, dir_fd=pfd)
                        orig_path = orig_root if not root_is_dir else orig_root / rel_file
                        bound = orig_root.parent if orig_path == orig_root else orig_root
                        target = Path(os.path.join(orig_path.parent, raw_link)).resolve(strict=False)
                        if target != bound.resolve(strict=False) and bound.resolve(strict=False) not in target.parents:
                            return "external_symlink"
                        if _link_id(raw_link) != expected_blob or expected_blob not in published:
                            return "changed"
                    else:
                        return "changed"

                    # Re-check occupancy, mounts, mentions, board/task truth, and UID isolation
                    # while STILL holding the exclusive lease (for regular files).
                    stop_r = refusal()
                    if stop_r is not None:
                        return stop_r
                    iso_r = self._mutation_isolation_refusal(q_fd, q_dir_id, check_threads=True)
                    if iso_r is not None:
                        return iso_r
                    if handle is not None and (lease_broken[0] or fcntl.fcntl(handle, fcntl.F_GETLEASE) != fcntl.F_WRLCK):
                        return "in_use"

                    with _uninterrupted():
                        if (os.fstat(q_fd).st_dev, os.fstat(q_fd).st_ino) != q_dir_id:
                            raise OSError(errno.ESTALE, "quarantine dir identity changed")
                        if (os.fstat(pfd).st_dev, os.fstat(pfd).st_ino) != expected_pfd_id:
                            raise OSError(errno.ESTALE, "parent dir identity changed")
                        cur = os.stat(leaf, dir_fd=pfd, follow_symlinks=False)
                        if (cur.st_dev, cur.st_ino) != expected_id:
                            raise OSError(errno.ESTALE, "leaf identity changed")
                        if fst is not None:
                            if _content_state(cur) != _content_state(fst) or cur.st_ctime_ns != fst.st_ctime_ns:
                                raise OSError(errno.ESTALE, "file content state changed")
                            if handle is not None and (lease_broken[0] or fcntl.fcntl(handle, fcntl.F_GETLEASE) != fcntl.F_WRLCK):
                                raise OSError(errno.EAGAIN, "lease broken before unlink")
                        os.unlink(leaf, dir_fd=pfd)
                        unlinked_inodes.add((cur.st_dev, cur.st_ino))
                        release.files += 1
                        release.deleted.append(rel_file if root_is_dir else orig_root.name)
                        release.bytes += cur.st_blocks * 512 if cur.st_nlink == 1 else 0
                        if not root_is_dir and item_name == QUARANTINE_ITEM_NAME and not os.listdir(q_fd):
                            release.parked_now = None
                    entry.deleted.add(orig_root if not root_is_dir else orig_root / rel_file)
                except _Stop as stop:
                    return str(stop)
                except OSError as exc:
                    return "in_use" if exc.errno == errno.EAGAIN else "changed"
                finally:
                    if handle is not None:
                        os.close(handle)
                    if pfd is not None:
                        os.close(pfd)

            if not root_is_dir:
                return None

            # Remove verified empty directories bottom-up directly inside verified quarantine.
            for rel_dir, expected_id in verified_dirs:
                try:
                    self._tick()
                except _Stop as stop:
                    return str(stop)
                pfd = None
                try:
                    pfd, leaf, expected_pfd_id = self._open_verified_quarantine_parent(
                        q_fd, q_dir_id, rel_dir, dir_ids, is_root_item=(rel_dir == ""), item_name=item_name,
                    )
                    if not self._verify_parked_dir(pfd, leaf, expected_id):
                        return "changed"
                    stop_r = refusal()
                    if stop_r is not None:
                        return stop_r
                    iso_r = self._mutation_isolation_refusal(q_fd, q_dir_id, check_threads=True)
                    if iso_r is not None:
                        return iso_r
                    with _uninterrupted():
                        if (os.fstat(q_fd).st_dev, os.fstat(q_fd).st_ino) != q_dir_id:
                            raise OSError(errno.ESTALE, "quarantine dir identity changed")
                        if (os.fstat(pfd).st_dev, os.fstat(pfd).st_ino) != expected_pfd_id:
                            raise OSError(errno.ESTALE, "parent dir identity changed")
                        if not self._verify_parked_dir(pfd, leaf, expected_id):
                            raise OSError(errno.ESTALE, "dir changed or non-empty")
                        os.rmdir(leaf, dir_fd=pfd)
                        release.dirs += 1
                        if rel_dir == "" and item_name == QUARANTINE_ITEM_NAME and not os.listdir(q_fd):
                            release.parked_now = None
                except _Stop as stop:
                    return str(stop)
                except OSError:
                    return "changed"
                finally:
                    if pfd is not None:
                        os.close(pfd)
            return None
        finally:
            if prev_sigurg is not None:
                signal.signal(signal.SIGURG, prev_sigurg)

    @staticmethod
    def _verify_parked_dir(folder: int, parked: str, expected_id: tuple[int, int]) -> bool:
        """Prove `parked` is the exact empty directory inode before removing it."""
        try:
            st = os.stat(parked, dir_fd=folder, follow_symlinks=False)
            if not stat.S_ISDIR(st.st_mode) or (st.st_dev, st.st_ino) != expected_id:
                return False
            dir_fd = os.open(parked, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=folder)
        except OSError:
            return False
        try:
            opened = os.fstat(dir_fd)
            return (opened.st_dev, opened.st_ino) == expected_id and not os.listdir(dir_fd)
        except OSError:
            return False
        finally:
            os.close(dir_fd)

    def _restore_parked(self, release: Release, folder: int, *, src_dir_fd: int | None = None) -> bool:
        with _uninterrupted():
            parked_item = release.parked_now
            if parked_item is None:
                return True
            ok = self._put_back(
                parked_item.parked,
                parked_item.target,
                folder,
                src_dir_fd=src_dir_fd,
                expected_identity=parked_item.identity,
                expected_is_dir=parked_item.is_dir,
            )
            if ok:
                # Settlement owns the final empty-directory mutation, including
                # the same name/occupancy/isolation checks as pending recovery.
                release.parked_now = None
                release.restore_failed = False
                return True
            # Never drop parked_now when restore failed: caller must keep pending record.
            release.restore_failed = True
            return False

    def _put_back(
        self,
        parked: str,
        path: Path,
        folder: int,
        *,
        src_dir_fd: int | None = None,
        expected_identity: tuple[int, int] | None = None,
        expected_is_dir: bool | None = None,
    ) -> bool:
        """Atomically restore a file or directory without ever overwriting, then re-verify."""
        src_fd = folder if src_dir_fd is None else src_dir_fd
        try:
            st = os.stat(parked, dir_fd=src_fd, follow_symlinks=False)
            if expected_identity is not None and (st.st_dev, st.st_ino) != expected_identity:
                self._note_error(f"{path} stays as {parked}: parked identity changed")
                return False
            is_dir = stat.S_ISDIR(st.st_mode)
            if expected_is_dir is not None and is_dir != expected_is_dir:
                self._note_error(f"{path} stays as {parked}: parked type changed")
                return False
            _renameat2_noreplace(src_fd, parked, folder, path.name)
            # Re-verify restored destination identity and confirm source slot is now empty.
            dst_st = os.stat(path.name, dir_fd=folder, follow_symlinks=False)
            if expected_identity is not None and (dst_st.st_dev, dst_st.st_ino) != expected_identity:
                self._note_error(f"{path}: restored destination identity mismatch")
                return False
            if expected_is_dir is not None and stat.S_ISDIR(dst_st.st_mode) != expected_is_dir:
                self._note_error(f"{path}: restored destination type mismatch")
                return False
            try:
                os.stat(parked, dir_fd=src_fd, follow_symlinks=False)
            except FileNotFoundError:
                return True
            self._note_error(f"{path}: source name {parked} still exists after restore")
            return False
        except OSError as exc:
            self._note_error(f"{path} stays as {parked}: {exc}")
            return False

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

    # -- audit: on record before the first change, settled on disk after the last

    @property
    def _pending_path(self) -> Path | None:
        return self.report_dir / "release-pending.json" if self.report_dir else None

    @property
    def _pending_dir(self) -> Path | None:
        return self.report_dir / "pending" if self.report_dir else None

    def settle_release(self, reason: str | None) -> None:
        """Restore any un-deleted staged/quarantined item, persist pending on failure, then book actuals."""
        with _uninterrupted():
            release, self._release = self._release, None
            if release is None:
                return
            pending_target = release.pending_file or self._pending_path
            # If a leaf/dir is still staged inside quarantine, try returning it into q_dir/item first.
            if release.staged_item is not None and release.quarantine_dir is not None:
                q_fd_tmp: int | None = None
                try:
                    q_fd_tmp = os.open(release.quarantine_dir, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
                    q_st_tmp = os.fstat(q_fd_tmp)
                    if (
                        release.quarantine_dir_identity is None
                        or (q_st_tmp.st_dev, q_st_tmp.st_ino) == release.quarantine_dir_identity
                    ):
                        self._restore_staged_item(
                            release,
                            q_fd_tmp,
                            (q_st_tmp.st_dev, q_st_tmp.st_ino),
                            release.dir_ids,
                        )
                except OSError as exc:
                    release.restore_failed = True
                    self._note_error(f"{release.name}: cannot reopen quarantine to restore staged item: {exc}")
                finally:
                    if q_fd_tmp is not None:
                        os.close(q_fd_tmp)

            # Whenever ZERO files and ZERO dirs were deleted (even if deleting_started is True),
            # restore the intact quarantined unit back to its original path without overwriting.
            if (
                release.parked_now is not None
                and release.files == 0
                and release.dirs == 0
                and release.staged_item is None
            ):
                parked_item = release.parked_now
                parent_fd: int | None = None
                src_fd: int | None = None
                try:
                    parent_fd = os.open(parked_item.target.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
                    if not self._is_in_place(parked_item.target.parent, parent_fd, {parked_item.target.parent: parked_item.parent_identity}):
                        release.restore_failed = True
                        self._note_error(f"{parked_item.target} stays as {parked_item.parked}: parent identity changed")
                    else:
                        if parked_item.quarantine_dir is not None:
                            src_fd = os.open(parked_item.quarantine_dir, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
                            q_st = os.fstat(src_fd)
                            if parked_item.quarantine_dir_identity is not None and (q_st.st_dev, q_st.st_ino) != parked_item.quarantine_dir_identity:
                                release.restore_failed = True
                                self._note_error(f"{parked_item.target} stays in quarantine: quarantine dir identity changed")
                                os.close(src_fd)
                                src_fd = None
                        else:
                            src_fd = os.dup(parent_fd)
                        if src_fd is not None:
                            try:
                                os.stat(parked_item.parked, dir_fd=src_fd, follow_symlinks=False)
                                self._restore_parked(release, parent_fd, src_dir_fd=src_fd)
                            except FileNotFoundError:
                                release.parked_now = None
                except OSError as exc:
                    release.restore_failed = True
                    self._note_error(f"{parked_item.target} stays as {parked_item.parked}: {exc}")
                finally:
                    if src_fd is not None:
                        os.close(src_fd)
                    if parent_fd is not None:
                        os.close(parent_fd)

            unfinished_parked = (
                release.parked_now is not None
                or release.staged_item is not None
                or release.restore_failed
            )
            booked_ok = True
            if release.files or release.dirs:
                row = {
                    "id": release.id, "name": release.name, "checkout": release.kind, "bytes": release.bytes,
                    "files": release.files, "dirs": release.dirs,
                    "kept_files": release.kept_files + release.planned - release.files,
                    "checks": release.checks, **release.evidence,
                }
                if release.continued_from:
                    row |= {"recovered": True, "continued_from": release.continued_from}
                if reason is not None or unfinished_parked:
                    row |= {"partial": True, "stopped": reason or "restore_failed"}
                booked_ok = self._book(row)
                if booked_ok and unfinished_parked:
                    release.settled_before_exit = True
            if self.apply and unfinished_parked:
                if release.files == 0 and release.dirs == 0 and release.staged_item is None and release.restore_failed:
                    release.stage = "restore_failed"
                else:
                    release.stage = "deleting" if release.deleting_started else "restore_failed"
                self._persist_pending(release)
                self._blocked_pending_roots.add(release.root)
            if self.apply:
                self._remember(release, unfinished=reason is not None or not release.compared or unfinished_parked)
            if not booked_ok:
                release.settled_before_exit = False
                self._audit_failed = True
                self._write_failed = True
                self._blocked_pending_roots.add(release.root)
                return  # Keep pending and quarantine dir until audit log succeeds.
            if self.apply and not unfinished_parked and release.quarantine_dir is not None:
                try:
                    self._remove_empty_quarantine(release.quarantine_dir, release.quarantine_dir_identity)
                except (OSError, ValueError) as exc:
                    release.restore_failed = True
                    if not release.files and not release.dirs:
                        release.stage = "restore_failed"
                    if isinstance(exc, OSError):
                        self._note_error(f"{release.name}: cannot remove empty quarantine dir: {exc}")
                    # A refused mutation is not an I/O failure: keep its pending
                    # receipt and quarantine listing for a later isolated round.
                    self._persist_pending(release)
                    self._blocked_pending_roots.add(release.root)
                    return
            if self.apply and pending_target is not None and not unfinished_parked:
                try:
                    pending_target.unlink(missing_ok=True)
                except OSError as exc:  # The next release settles it before touching this root.
                    self._note_error(f"{release.name}: {exc}")

    def _remove_empty_quarantine(
        self, path: Path, identity: tuple[int, int] | None, *, q_fd: int | None = None,
    ) -> None:
        """Remove only the original empty name under verified writer isolation.

        Shared by normal settlement and pending recovery. An old open fd alone
        does not authorize a path-based rmdir of a replacement directory.
        """
        if identity is None:
            raise ValueError("quarantine identity missing; preserved")
        with contextlib.ExitStack() as stack:
            parent_fd = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
            stack.callback(os.close, parent_fd)
            if q_fd is None:
                q_fd = os.open(path.name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent_fd)
                stack.callback(os.close, q_fd)
            if os.listdir(q_fd):
                raise ValueError("quarantine not empty; preserved")
            extras = self._extra_busy_roots[:]
            self._extra_busy_roots.append(str(path))
            try:
                busy = self.busy(refresh=True)
                if "__quarantine__" in busy or _holds_mount(path):
                    raise ValueError("quarantine occupied or mounted; preserved")
                reason = self._mutation_isolation_refusal(q_fd, identity, check_threads=True)
                if reason is not None:
                    raise ValueError(f"quarantine removal refused ({reason}); preserved")
                with _uninterrupted():
                    if (
                        not self._is_in_place(path, q_fd, {path: identity})
                        or os.path.realpath(path.parent) != str(path.parent)
                        or not self._verify_parked_dir(parent_fd, path.name, identity)
                    ):
                        raise ValueError("quarantine name/identity changed; preserved")
                    os.rmdir(path.name, dir_fd=parent_fd)
            finally:
                self._extra_busy_roots[:] = extras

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
            self._audit_failed = True
            self._write_failed = True
            return False
        self.entries.append(row)
        self.bytes += row["bytes"]
        self.partial += bool(row.get("partial"))
        if row["checkout"] != "entry":
            self.copies += 1
        elif not row.get("partial"):
            self.removed += 1
        return True

    @staticmethod
    def _parse_identity_pair(value: Any) -> tuple[int, int] | None:
        if (
            isinstance(value, list)
            and len(value) == 2
            and all(isinstance(v, int) and not isinstance(v, bool) for v in value)
        ):
            return (value[0], value[1])
        return None

    def _in_scratch_places(self, path: Path) -> bool:
        return any(path == Path(root) or Path(root) in path.parents for _place, root in self._places)

    def recover_release(self) -> None:
        """Settle all pending releases independently without blocking unrelated safe candidates.

        Never infers reclaimed bytes/files/dirs from missing paths. Unknown
        reclaimed amounts are booked as 0 with `reclaimed_unknown: true`.
        Unresolved items remain preserved on disk and block only their own root,
        while safe quarantined leftovers in `deleting` stage can be verifiably
        continued after re-checking occupancy, task truth, and pushed Git objects.
        """
        pending_files: list[Path] = []
        if self._pending_path is not None and self._pending_path.exists():
            pending_files.append(self._pending_path)
        if self._pending_dir is not None and self._pending_dir.is_dir():
            pending_files.extend(sorted(self._pending_dir.glob("*.json")))
        if not pending_files:
            return
        for pfile in pending_files:
            try:
                self._recover_one_pending(pfile)
            except (KeyError, OSError, TypeError, ValueError) as exc:
                self._note_error(f"cannot settle an earlier release ({pfile.name}): {type(exc).__name__}: {exc}")

    def _recover_one_pending(self, pending: Path) -> None:
        try:
            record = json.loads(pending.read_text(encoding="utf-8"))
            if not isinstance(record, dict) or "root" not in record or "id" not in record:
                raise ValueError("pending release is not a valid record object")
        except (OSError, ValueError):
            self._global_pending_corrupt = True
            raise
        root = Path(record["root"])
        raw_files = record.get("files") or []
        evidence = record.get("evidence") or {}

        def block_root() -> None:
            self._blocked_pending_roots.add(root)

        def book_unknown_once(extra: dict[str, Any]) -> None:
            if record.get("settled_before_exit") or self._is_booked(record["id"]):
                return
            row = {
                "id": record["id"],
                "name": record["name"],
                "checkout": record["checkout"],
                "bytes": 0,
                "files": 0,
                "dirs": 0,
                "kept_files": record.get("kept_files", 0) + len(raw_files),
                **evidence,
                "partial": True,
                "stopped": "killed",
                "recovered": True,
                "reclaimed_unknown": True,
                **extra,
            }
            if not self._book(row):
                raise OSError("the audit log cannot be written")

        is_legacy = record.get("version") != 2 or record.get("checkout") == "worktree"
        root_id = self._parse_identity_pair(record.get("root_identity"))
        parent_id = self._parse_identity_pair(record.get("root_parent_identity"))
        if is_legacy or root_id is None or parent_id is None or not self._in_scratch_places(root):
            book_unknown_once({"identity_unverified": True})
            block_root()
            raise ValueError("pending release lacks verified identity; preserved for reconciliation")

        q_dir_raw = record.get("quarantine_dir")
        q_dir_id = self._parse_identity_pair(record.get("quarantine_dir_identity"))
        q_item_name = str(record.get("quarantine_name") or QUARANTINE_ITEM_NAME)
        q_item_id = self._parse_identity_pair(record.get("quarantined_identity"))
        stage = str(record.get("stage") or "")
        q_dir = Path(q_dir_raw) if isinstance(q_dir_raw, str) and q_dir_raw else None

        # Verify parent identity first without moving anything.
        try:
            parent_fd = os.open(root.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        except OSError:
            book_unknown_once({"identity_unverified": True})
            block_root()
            raise ValueError("pending release parent identity changed; preserved for reconciliation") from None
        q_fd: int | None = None
        try:
            if not self._is_in_place(root.parent, parent_fd, {root.parent: parent_id}):
                book_unknown_once({"identity_unverified": True})
                block_root()
                raise ValueError("pending release root/parent identity changed; preserved for reconciliation")
            if q_dir is None or q_dir_id is None:
                book_unknown_once({"identity_unverified": True})
                block_root()
                raise ValueError("pending release quarantine identity missing; preserved for reconciliation")

            # Distinguish exists / truly missing (parent reachable) / unreachable (e.g. EACCES/EIO).
            try:
                os.lstat(q_dir)
                q_state = "exists"
            except FileNotFoundError:
                try:
                    os.lstat(q_dir.parent)
                    q_state = "missing"
                except OSError:
                    q_state = "unreachable"
            except OSError:
                q_state = "unreachable"

            if q_state == "unreachable":
                book_unknown_once({"quarantine_unreachable": True})
                block_root()
                raise ValueError("pending release quarantine unreachable; preserved for reconciliation")

            q_exists = (q_state == "exists")
            if q_exists:
                try:
                    q_fd = os.open(q_dir, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
                    q_st = os.fstat(q_fd)
                except OSError:
                    book_unknown_once({"identity_unverified": True})
                    block_root()
                    raise ValueError("pending release quarantine unreadable; preserved for reconciliation") from None
                if (q_st.st_dev, q_st.st_ino) != q_dir_id or os.path.realpath(q_dir) != str(q_dir):
                    book_unknown_once({"identity_unverified": True})
                    block_root()
                    raise ValueError("pending release quarantine identity changed; preserved for reconciliation")

            def remove_empty_q_dir() -> None:
                if q_fd is not None:
                    try:
                        self._remove_empty_quarantine(q_dir, q_dir_id, q_fd=q_fd)
                    except (OSError, ValueError):
                        block_root()
                        raise

            # Parse persisted nested files/dirs manifest strictly.
            def parse_manifest() -> tuple[dict[str, tuple[int, int]], dict[str, tuple[int, int]]] | None:
                raw_f = record.get("files")
                raw_d = record.get("dirs")
                if not isinstance(raw_f, list) or not isinstance(raw_d, list):
                    return None
                exp_files: dict[str, tuple[int, int]] = {}
                for item in raw_f:
                    if (
                        not isinstance(item, list)
                        or len(item) < 4
                        or not isinstance(item[0], str)
                        or not isinstance(item[2], int) or isinstance(item[2], bool)
                        or not isinstance(item[3], int) or isinstance(item[3], bool)
                    ):
                        return None
                    exp_files[item[0]] = (item[2], item[3])
                exp_dirs: dict[str, tuple[int, int]] = {}
                for item in raw_d:
                    if (
                        not isinstance(item, list)
                        or len(item) < 3
                        or not isinstance(item[0], str)
                        or not isinstance(item[1], int) or isinstance(item[1], bool)
                        or not isinstance(item[2], int) or isinstance(item[2], bool)
                    ):
                        return None
                    exp_dirs[item[0]] = (item[1], item[2])
                return exp_files, exp_dirs

            q_item_exists = False
            if q_fd is not None:
                try:
                    q_item_st = os.stat(q_item_name, dir_fd=q_fd, follow_symlinks=False)
                    q_item_exists = True
                    expected_item_id = q_item_id or root_id
                    if (q_item_st.st_dev, q_item_st.st_ino) != expected_item_id:
                        book_unknown_once({"identity_unverified": True})
                        block_root()
                        raise ValueError("pending release quarantined item identity changed; preserved for reconciliation")
                except FileNotFoundError:
                    q_item_exists = False

            # Build strictly validated map of known quarantine leftovers -> (identity, is_dir).
            # Never trust an unmapped `.u-*` prefix or any unknown name.
            known_leftovers: dict[str, tuple[tuple[int, int], bool]] = {
                q_item_name: (q_item_id or root_id, bool(record.get("root_is_dir", True))),
            }
            raw_staged = record.get("staged_item")
            if raw_staged is not None:
                if (
                    not isinstance(raw_staged, list)
                    or len(raw_staged) != 5
                    or not isinstance(raw_staged[0], str)
                    or not raw_staged[0]
                    or not isinstance(raw_staged[4], bool)
                ):
                    book_unknown_once({"identity_unverified": True})
                    block_root()
                    raise ValueError("pending release staged_item is malformed; preserved for reconciliation")
                s_id = self._parse_identity_pair(raw_staged[3])
                if s_id is None:
                    book_unknown_once({"identity_unverified": True})
                    block_root()
                    raise ValueError("pending release staged_item lacks identity; preserved for reconciliation")
                known_leftovers[raw_staged[0]] = (s_id, raw_staged[4])
            raw_tracked = record.get("tracked_items")
            if raw_tracked is not None:
                if not isinstance(raw_tracked, dict):
                    book_unknown_once({"identity_unverified": True})
                    block_root()
                    raise ValueError("pending release tracked_items is malformed; preserved for reconciliation")
                for t_name, t_meta in raw_tracked.items():
                    if (
                        not isinstance(t_name, str)
                        or not t_name
                        or not isinstance(t_meta, dict)
                        or not isinstance(t_meta.get("is_dir"), bool)
                    ):
                        book_unknown_once({"identity_unverified": True})
                        block_root()
                        raise ValueError("pending release tracked_items entry is malformed; preserved for reconciliation")
                    t_id = self._parse_identity_pair(t_meta.get("identity"))
                    if t_id is None:
                        book_unknown_once({"identity_unverified": True})
                        block_root()
                        raise ValueError("pending release tracked_items entry lacks identity; preserved for reconciliation")
                    if t_name in known_leftovers and known_leftovers[t_name] != (t_id, t_meta["is_dir"]):
                        book_unknown_once({"identity_unverified": True})
                        block_root()
                        raise ValueError("pending release tracked_items conflicts with persisted identity; preserved")
                    known_leftovers[t_name] = (t_id, t_meta["is_dir"])

            if stage in {"pre_quarantine", "quarantined", "restore_failed"}:
                if q_fd is not None:
                    leftovers_pre = sorted(os.listdir(q_fd))
                    unknown_pre = [name for name in leftovers_pre if name not in known_leftovers]
                    if unknown_pre:
                        book_unknown_once({"identity_unverified": True})
                        block_root()
                        raise ValueError("pending release quarantine contains unrecognized leftover; preserved")
                    # Restore any tracked staged item inside quarantine before putting the unit back.
                    for name in leftovers_pre:
                        if name == q_item_name:
                            continue
                        block_root()
                        raise ValueError("pending release contains unmerged staged leftover; preserved for reconciliation")
                if q_item_exists and q_fd is not None:
                    expected_item_id = q_item_id or root_id
                    ok = self._put_back(
                        q_item_name,
                        root,
                        parent_fd,
                        src_dir_fd=q_fd,
                        expected_identity=expected_item_id,
                        expected_is_dir=bool(record.get("root_is_dir", True)),
                    )
                    if not ok:
                        block_root()
                        raise ValueError("pending release recovery incomplete; destination occupied or restore failed")
                    remove_empty_q_dir()
                    pending.unlink()
                    return
                # Quarantine item already gone: confirm root still matches original identity and type.
                try:
                    r_st = os.stat(root.name, dir_fd=parent_fd, follow_symlinks=False)
                    expected_is_dir = bool(record.get("root_is_dir", True))
                    if (r_st.st_dev, r_st.st_ino) == root_id and stat.S_ISDIR(r_st.st_mode) == expected_is_dir:
                        if q_exists:
                            remove_empty_q_dir()
                        pending.unlink()
                        return
                except FileNotFoundError:
                    pass
                book_unknown_once({"recovery_incomplete": True})
                block_root()
                raise ValueError("pending release item missing unexpectedly; preserved for reconciliation")

            if stage == "deleting":
                book_unknown_once({})
                leftovers = sorted(os.listdir(q_fd)) if q_fd is not None else []
                if not leftovers:
                    # Empty and missing are the same accounting boundary: absence
                    # cannot prove a deletion was durably booked. Partial/unknown
                    # rows and settled_before_exit are NOT complete receipts.
                    if not self._is_booked_complete(record["id"]):
                        book_unknown_once({"quarantine_missing": not q_exists})
                        block_root()
                        raise ValueError("pending release quarantine empty/missing without complete audit booking; preserved")
                    remove_empty_q_dir()
                    pending.unlink()
                    return
                manifest = parse_manifest()
                if manifest is None:
                    book_unknown_once({"identity_unverified": True})
                    block_root()
                    raise ValueError("pending release lacks valid nested files/dirs manifest; preserved")
                expected_files, expected_dirs = manifest
                root_is_dir_flag = bool(record.get("root_is_dir", True))
                if root_is_dir_flag and q_item_exists and expected_dirs.get("") != (q_item_id or root_id):
                    book_unknown_once({"identity_unverified": True})
                    block_root()
                    raise ValueError("pending release dir manifest missing root identity; preserved")
                if not root_is_dir_flag and q_item_exists and expected_files.get("") != (q_item_id or root_id):
                    book_unknown_once({"identity_unverified": True})
                    block_root()
                    raise ValueError("pending release file manifest missing root identity; preserved")
                # Verifiable continuation: only continue if every leftover is explicitly
                # identity-bound in this pending record, safe, unreferenced, UID-isolated,
                # and proven published; otherwise preserve and block only this root.
                if self._out_of_time():
                    block_root()
                    raise ValueError("pending release deleting stage deferred: out of time")
                if any(name not in known_leftovers for name in leftovers):
                    block_root()
                    raise ValueError("pending release quarantine contains unrecognized/untracked leftover; preserved")
                place = "run" if self.run_root in root.parents else "tmp"
                rel_entry = self._relative(root).split("/", 1)[0]
                entry_root = (self.run_root if place == "run" else self.root) / rel_entry
                entry_obj = Entry(place, entry_root, f"{place}/{rel_entry}")
                whole = (root == entry_root)
                # Build continuation release referencing this quarantine dir so _refusal checks it.
                cont = Release(
                    str(record["name"]),
                    str(record.get("checkout") or "files"),
                    root,
                    0,
                    0,
                    True,
                    evidence=dict(evidence),
                )
                cont.stage = "deleting"
                cont.deleting_started = True
                cont.continued_from = str(record["id"])
                cont.pending_file = pending
                cont.root_identity = root_id
                cont.root_is_dir = bool(record.get("root_is_dir", True))
                cont.root_parent_identity = parent_id
                cont.quarantine_dir = q_dir
                cont.quarantine_dir_identity = q_dir_id
                cont.quarantined_identity = q_item_id or root_id
                cont.parked_now = _ParkedItem(
                    parked=q_item_name,
                    target=root,
                    identity=q_item_id or root_id,
                    content_state=None,
                    is_dir=bool(record.get("root_is_dir", True)),
                    parent_identity=parent_id,
                    quarantine_dir=q_dir,
                    quarantine_dir_identity=q_dir_id,
                )
                prev_release = self._release
                self._release = cont
                self._begin(root)
                try:
                    stop_r = self._refusal(place, entry_root, entry_obj.name, root, whole=whole)
                    if stop_r is not None:
                        block_root()
                        raise ValueError(f"pending release continuation refused ({stop_r}); preserved")
                    iso_r = self._mutation_isolation_refusal(q_fd, q_dir_id, check_threads=True)
                    if iso_r is not None:
                        block_root()
                        raise ValueError(f"pending release continuation refused ({iso_r}); preserved")
                    published = self._published(deadline=self.deadline)
                    if published is None:
                        block_root()
                        raise ValueError("pending release continuation deferred: published objects unknown")

                    def cont_refusal() -> str | None:
                        try:
                            self._tick()
                        except _Stop as stop:
                            return str(stop)
                        cont.checks += 1
                        return self._refusal(place, entry_root, entry_obj.name, root, whole=whole)

                    # Re-verify every leftover item with its exact persisted identity, type, AND nested manifest.
                    verified_plans: list[tuple[str, bool, list, list, dict]] = []
                    for name in leftovers:
                        exp_id, exp_dir = known_leftovers[name]
                        if name == q_item_name:
                            item_allowed_files = expected_files
                            item_allowed_dirs = expected_dirs
                        else:
                            # Tracked staged item: must match its exact persisted orig_rel in the manifest.
                            staged_orig_rel = ""
                            if isinstance(raw_tracked, dict) and isinstance(raw_tracked.get(name), dict):
                                staged_orig_rel = str(raw_tracked[name].get("orig_rel") or "")
                            elif isinstance(raw_staged, list) and raw_staged[0] == name:
                                staged_orig_rel = (
                                    raw_staged[2] if not raw_staged[1] or raw_staged[1] == "__q__"
                                    else f"{raw_staged[1]}/{raw_staged[2]}"
                                )
                            if exp_dir:
                                if expected_dirs.get(staged_orig_rel) != exp_id:
                                    block_root()
                                    raise ValueError("pending release staged dir not bound in manifest; preserved")
                                prefix = f"{staged_orig_rel}/" if staged_orig_rel else ""
                                item_allowed_dirs = {
                                    ("" if k == staged_orig_rel else k[len(prefix):]): v
                                    for k, v in expected_dirs.items()
                                    if k == staged_orig_rel or (prefix and k.startswith(prefix))
                                }
                                item_allowed_files = {
                                    k[len(prefix):]: v
                                    for k, v in expected_files.items()
                                    if prefix and k.startswith(prefix)
                                }
                            else:
                                if expected_files.get(staged_orig_rel) != exp_id:
                                    block_root()
                                    raise ValueError("pending release staged file not bound in manifest; preserved")
                                item_allowed_files = {"": exp_id}
                                item_allowed_dirs = {}
                        v_err, v_files, v_dirs, v_dir_ids = self._verify_quarantined_item(
                            q_dir, q_fd, q_dir_id, root, exp_id, exp_dir, published,
                            item_name=name,
                            allowed_files=item_allowed_files,
                            allowed_dirs=item_allowed_dirs,
                        )
                        if v_err is not None:
                            block_root()
                            raise ValueError(f"pending release leftover failed verification ({v_err}); preserved")
                        verified_plans.append((name, exp_dir, v_files, v_dirs, v_dir_ids))
                        cont.planned += len(v_files)

                    stop_r = cont_refusal()
                    if stop_r is not None:
                        block_root()
                        raise ValueError(f"pending release continuation refused ({stop_r}); preserved")
                    iso_r = self._mutation_isolation_refusal(q_fd, q_dir_id, check_threads=True)
                    if iso_r is not None:
                        block_root()
                        raise ValueError(f"pending release continuation refused ({iso_r}); preserved")

                    cont_err: str | None = None
                    for name, is_dir_item, v_files, v_dirs, v_dir_ids in verified_plans:
                        cont.dir_ids = v_dir_ids
                        cont_err = self._delete_quarantined_contents(
                            cont, entry_obj, q_dir, q_fd, q_dir_id, root, is_dir_item,
                            v_files, v_dirs, v_dir_ids, published, cont_refusal, item_name=name,
                        )
                        if cont_err is not None:
                            break
                    # Check if quarantine is now completely empty.
                    remaining = os.listdir(q_fd)
                    if cont_err is None and not remaining:
                        cont.parked_now = None
                        cont.staged_item = None
                        if cont.files or cont.dirs:
                            row = {
                                "id": cont.id, "name": cont.name, "checkout": cont.kind,
                                "bytes": cont.bytes, "files": cont.files, "dirs": cont.dirs,
                                "kept_files": 0, "checks": cont.checks, **cont.evidence,
                                "recovered": True, "continued_from": cont.continued_from,
                            }
                            if not self._book(row):
                                block_root()
                                raise OSError("the audit log cannot be written")
                        if not self._is_booked_complete(record["id"]):
                            # A complete receipt for this remainder does not
                            # reconcile unknown mutations before the interruption.
                            block_root()
                            raise ValueError("pending release prior accounting incomplete; preserved")
                        remove_empty_q_dir()
                        pending.unlink()
                        return
                    if cont.files or cont.dirs:
                        row = {
                            "id": cont.id, "name": cont.name, "checkout": cont.kind,
                            "bytes": cont.bytes, "files": cont.files, "dirs": cont.dirs,
                            "kept_files": cont.planned - cont.files, "checks": cont.checks, **cont.evidence,
                            "partial": True, "stopped": cont_err or "incomplete",
                            "recovered": True, "continued_from": cont.continued_from,
                        }
                        if not self._book(row):
                            block_root()
                            raise OSError("the audit log cannot be written")
                        record["settled_before_exit"] = True
                        write_json(pending, record)
                    block_root()
                    raise ValueError(f"pending release continuation incomplete ({cont_err or 'leftovers'}); preserved")
                finally:
                    self._release = prev_release

            book_unknown_once({"identity_unverified": True})
            block_root()
            raise ValueError(f"pending release has unknown stage {stage!r}; preserved for reconciliation")
        finally:
            if q_fd is not None:
                os.close(q_fd)
            os.close(parent_fd)

    def _is_booked(self, release_id: str) -> bool:
        for log in self.report_dir.glob("[0-9]*.jsonl") if self.report_dir else ():
            for line in log.read_text(encoding="utf-8", errors="replace").splitlines():
                with contextlib.suppress(ValueError):  # A line a kill cut short does not count.
                    if release_id in line and json.loads(line)["id"] == release_id:
                        return True
        return False

    def _is_booked_complete(self, release_id: str) -> bool:
        complete = False
        for log in self.report_dir.glob("[0-9]*.jsonl") if self.report_dir else ():
            for line in log.read_text(encoding="utf-8", errors="replace").splitlines():
                with contextlib.suppress(ValueError):
                    if release_id not in line:
                        continue
                    row = json.loads(line)
                    if not isinstance(row, dict) or release_id not in (row.get("id"), row.get("continued_from")):
                        continue
                    # A known partial plus its fully booked continuation is
                    # complete. An unknown earlier delta is not, even if the
                    # remainder finished and has a complete receipt of its own.
                    if row.get("reclaimed_unknown"):
                        return False
                    if not row.get("partial"):
                        complete = True
        return complete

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
            self._audit_failed = True
            self._write_failed = True
            return False
        return True

    # -- progress: what one sweep has to tell the next

    @property
    def _progress_path(self) -> Path | None:
        return self.report_dir / "progress.json" if self.report_dir else None

    @staticmethod
    def _root_identity(path: Path) -> list[int] | None:
        try:
            st = path.lstat()
            return [st.st_dev, st.st_ino, st.st_mode]
        except OSError:
            return None

    def _ensure_common_dir(self, *, deadline: float | None = None) -> Path | None:
        if self._common_dir is not None:
            return self._common_dir
        try:
            result = self._git(
                "-C", str(self.repo_root), "rev-parse", "--path-format=absolute", "--git-common-dir",
                deadline=deadline,
            )
            if result.returncode == 0 and result.stdout.strip():
                self._common_dir = Path(result.stdout.rstrip("\n"))
        except (OSError, subprocess.SubprocessError):
            return None
        return self._common_dir

    def _git_meta_signatures(
        self,
        repo_paths: Iterable[Path],
        *,
        deadline: float | None = None,
    ) -> tuple[dict[str, list[int] | None], bool]:
        """Collect stat signatures for Git metadata (HEAD, index, refs, stash, origin refs)."""
        sigs: dict[str, list[int] | None] = {}
        complete = True
        cap = 512
        checked = 0

        def record_path(p: Path) -> bool:
            nonlocal checked, complete
            checked += 1
            if deadline is not None and (checked & 31) == 0 and time.monotonic() >= deadline:
                complete = False
                return False
            if len(sigs) >= cap:
                complete = False
                return False
            key = str(p)
            if key in sigs:
                return True
            try:
                sigs[key] = list(_signature(p.lstat()))
            except FileNotFoundError:
                sigs[key] = None
            except OSError:
                complete = False
                return False
            return True

        def walk_ref_dir(ref_dir: Path) -> bool:
            nonlocal complete
            if not record_path(ref_dir):
                return False
            if sigs.get(str(ref_dir)) is None:
                return True
            stack = [ref_dir]
            while stack:
                cur = stack.pop()
                if deadline is not None and time.monotonic() >= deadline:
                    complete = False
                    return False
                try:
                    children = sorted(os.scandir(cur), key=lambda e: e.name)
                except FileNotFoundError:
                    continue
                except OSError:
                    complete = False
                    return False
                for child in children:
                    cp = Path(child.path)
                    if not record_path(cp):
                        return False
                    try:
                        if child.is_dir(follow_symlinks=False):
                            stack.append(cp)
                    except OSError:
                        complete = False
                        return False
            return True

        # Canonical origin remote refs (invalidates cache when origin advances).
        self._ensure_common_dir(deadline=deadline)
        if self._common_dir is not None:
            record_path(self._common_dir / "packed-refs")
            walk_ref_dir(self._common_dir / "refs" / "remotes" / "origin")

        for repo_path in repo_paths:
            if not complete:
                break
            if git_metadata_source_refusal(repo_path) is not None:
                complete = False
                break
            git_entry = repo_path / ".git"
            try:
                st = git_entry.lstat()
            except OSError:
                complete = False
                break
            if stat.S_ISDIR(st.st_mode):
                git_dir = git_entry
            elif stat.S_ISREG(st.st_mode):
                try:
                    git_dir = git_link_target(repo_path, read_plain_git_file(git_entry))
                except (OSError, ValueError, RuntimeError):
                    complete = False
                    break
            else:
                complete = False
                break
            common_dir = git_dir
            cd_file = git_dir / "commondir"
            if cd_file.is_file() and not cd_file.is_symlink():
                try:
                    raw_cd = os.fsdecode(read_plain_git_file(cd_file)).strip()
                    common_dir = Path(raw_cd) if os.path.isabs(raw_cd) else (git_dir / raw_cd).resolve(strict=False)
                except (OSError, ValueError, RuntimeError):
                    complete = False
                    break
            for fixed in (
                git_dir / "HEAD",
                git_dir / "index",
                git_dir / "packed-refs",
                common_dir / "packed-refs",
                common_dir / "refs" / "stash",
                common_dir / "logs" / "refs" / "stash",
            ):
                if not record_path(fixed):
                    break
            if not complete:
                break
            for rdir in (
                git_dir / "refs",
                common_dir / "refs" / "heads",
                common_dir / "refs" / "tags",
                common_dir / "refs" / "remotes" / "origin",
            ):
                if not walk_ref_dir(rdir):
                    break
        return sigs, complete

    @staticmethod
    def _chunk_digest(root: Path, rel_dir: str, offset: int, count: int) -> str | None:
        """Compute deterministic SHA-256 over sorted child stat tuples for a slice of `rel_dir`."""
        target_dir = root if rel_dir == "" else root / rel_dir
        try:
            names = sorted(os.listdir(target_dir))
            if offset < 0 or offset + count > len(names):
                return None
            h = hashlib.sha256()
            for name in names[offset : offset + count]:
                child = target_dir / name
                st = child.lstat()
                rec = (name, st.st_dev, st.st_ino, st.st_mode, st.st_size, st.st_blocks, st.st_mtime_ns, st.st_ctime_ns)
                h.update(json.dumps(rec, separators=(",", ":")).encode("utf-8", "backslashreplace"))
                h.update(b"\n")
            return h.hexdigest()
        except OSError:
            return None

    @staticmethod
    def _snapshot_valid(
        root: Path,
        snapshot: dict[str, Any] | None,
        *,
        deadline: float | None = None,
        for_cursor: bool = False,
    ) -> bool | None:
        """Verify bound root identity, Git metadata, dir signatures, and chunked file digests.

        Supports bounded resumable revalidation via `snapshot["reval_pos"]`:
        when `deadline` expires during cursor revalidation, advances `reval_pos`
        so the next round continues forward instead of restarting at index 0.
        Returns True when valid, False when invalidated, or None on timeout.
        """
        if not isinstance(snapshot, dict):
            return False
        if not snapshot.get("sigs_complete", True):
            return False
        if for_cursor:
            if not snapshot.get("cursor_resumable", snapshot.get("cacheable", True)):
                return False
        elif not snapshot.get("cacheable", True):
            return False
        if deadline is not None and time.monotonic() >= deadline:
            return None
        expected_root_id = snapshot.get("root_identity")
        expected_root_sig = snapshot.get("root_sig")
        if not isinstance(expected_root_id, list) or not isinstance(expected_root_sig, list):
            return False
        try:
            st = root.lstat()
        except OSError:
            return False
        if [st.st_dev, st.st_ino, st.st_mode] != expected_root_id or list(_signature(st)) != expected_root_sig:
            snapshot["reval_pos"] = 0
            return False

        # Unified deterministic resumable sequence:
        # git_meta -> dir_count -> dir_sigs -> chunk_sigs -> legacy file_sigs.
        checks: list[tuple[str, Any, Any]] = []
        git_meta_sigs = snapshot.get("git_meta_sigs")
        if isinstance(git_meta_sigs, dict):
            for path_s in sorted(git_meta_sigs):
                checks.append(("git_meta", path_s, git_meta_sigs[path_s]))
        dir_counts = snapshot.get("dir_child_counts")
        if isinstance(dir_counts, dict):
            for rel_d in sorted(dir_counts):
                checks.append(("dir_count", rel_d, dir_counts[rel_d]))
        dir_sigs = snapshot.get("dir_sigs")
        if isinstance(dir_sigs, dict):
            for rel_d in sorted(dir_sigs):
                checks.append(("dir", rel_d, dir_sigs[rel_d]))
        chunk_sigs = snapshot.get("chunk_sigs")
        if isinstance(chunk_sigs, list):
            for entry in chunk_sigs:
                checks.append(("chunk", entry, None))
        file_sigs = snapshot.get("file_sigs")
        if isinstance(file_sigs, dict):
            for rel_f in sorted(file_sigs):
                checks.append(("file", rel_f, file_sigs[rel_f]))

        total = len(checks)
        start_pos = 0
        if for_cursor:
            raw_pos = snapshot.get("reval_pos")
            if isinstance(raw_pos, int) and 0 <= raw_pos < total:
                start_pos = raw_pos

        for idx in range(start_pos, total):
            if deadline is not None and (idx == start_pos or (idx & 15) == 0) and time.monotonic() >= deadline:
                if for_cursor:
                    snapshot["reval_pos"] = idx
                    snapshot["reval_full_pass"] = False
                return None
            kind, key_or_entry, exp_sig = checks[idx]
            if kind == "git_meta":
                try:
                    cur_st = os.lstat(key_or_entry)
                    cur_sig_g: list[int] | None = list(_signature(cur_st))
                except FileNotFoundError:
                    cur_sig_g = None
                except OSError:
                    snapshot["reval_pos"] = 0
                    snapshot["reval_full_pass"] = False
                    return False
                if cur_sig_g != exp_sig:
                    snapshot["reval_pos"] = 0
                    snapshot["reval_full_pass"] = False
                    return False
            elif kind == "dir_count":
                target = root if key_or_entry == "" else root / key_or_entry
                try:
                    if len(os.listdir(target)) != int(exp_sig):
                        snapshot["reval_pos"] = 0
                        snapshot["reval_full_pass"] = False
                        return False
                except (OSError, ValueError, TypeError):
                    snapshot["reval_pos"] = 0
                    snapshot["reval_full_pass"] = False
                    return False
            elif kind == "dir":
                target = root if key_or_entry == "" else root / key_or_entry
                try:
                    cur_st = target.lstat()
                except OSError:
                    snapshot["reval_pos"] = 0
                    snapshot["reval_full_pass"] = False
                    return False
                if list(_signature(cur_st)) != exp_sig:
                    snapshot["reval_pos"] = 0
                    snapshot["reval_full_pass"] = False
                    return False
            elif kind == "chunk":
                if not isinstance(key_or_entry, list) or len(key_or_entry) != 4:
                    snapshot["reval_pos"] = 0
                    snapshot["reval_full_pass"] = False
                    return False
                rel_d, offset, count, exp_digest = key_or_entry
                actual_digest = Sweep._chunk_digest(root, rel_d, int(offset), int(count))
                if actual_digest is None or actual_digest != exp_digest:
                    snapshot["reval_pos"] = 0
                    snapshot["reval_full_pass"] = False
                    return False
            else:
                target = root / key_or_entry
                try:
                    cur_st = target.lstat()
                except OSError:
                    snapshot["reval_pos"] = 0
                    snapshot["reval_full_pass"] = False
                    return False
                cur_sig = [cur_st.st_dev, cur_st.st_ino, cur_st.st_size, cur_st.st_mtime_ns, cur_st.st_ctime_ns]
                if cur_sig != exp_sig:
                    snapshot["reval_pos"] = 0
                    snapshot["reval_full_pass"] = False
                    return False
        snapshot["reval_pos"] = 0
        snapshot["reval_full_pass"] = (start_pos == 0)
        return True

    def load_progress(self) -> None:
        """Load cross-sweep progress, discarding entries whose root identity no longer matches."""
        if self._progress_path is None:
            return
        try:
            known = json.loads(self._progress_path.read_text(encoding="utf-8"))
            for key, value in self.progress.items():
                if not isinstance(known.get(key), dict):
                    continue
                if key == "meta":
                    value.update(known[key])
                elif key == "measured":
                    for path_s, item in known[key].items():
                        if not os.path.lexists(path_s) or not isinstance(item, dict):
                            continue
                        if "root_identity" in item and self._root_identity(Path(path_s)) != item["root_identity"]:
                            continue
                        value[path_s] = item
                else:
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
        busy_names = self.busy()
        if entry.name in busy_names:
            reason = self._busy_reason(entry.name)
            stays(reason)
            return reason != "in_use"
        if self._occupancy_error is not None:
            stays("occupancy_unknown")
            return False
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
        # Keep existing Git/worktree classifications, inventory and recovery, but
        # do not repeatedly prove/park a candidate when mutation cannot succeed.
        # Final checks in _delete and at every mutation remain authoritative.
        isolation = self._mutation_isolation_refusal()
        if not tree.kept and isolation is not None:
            stays(isolation)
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
        if self._occupancy_error is not None:
            entry.reasons.setdefault(entry.path, "occupancy_unknown")
            self.keep("occupancy_unknown")
            return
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
        """Release a non-Git checkout only when 100% of its contents are proven published.

        Registered worktrees and standalone clones are always kept whole.
        Unsafe in-place partial file-by-file dismantling is abandoned: if any
        file is unproven or time expires before proof finishes, keep the whole
        checkout untouched.
        """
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
        isolation = self._mutation_isolation_refusal()
        if isolation is not None:
            self.keep(isolation)
            return isolation, {}
        tree = self._tree(root, own_git=False)
        if tree.kept:
            self.keep("checkout_unsaved")
            return tree.kept.get(root, "beside_unsaved"), tree.kept
        if not self._is_from_its_run(entry, tree):
            self.keep("owner_unknown")
            return "owner_unknown", {}
        proven = self._prove(tree, partly=False)
        if tree.kept:
            if "time_share" in tree.kept.values():
                self.keep("time_share")
                return "time_share", tree.kept
            self.keep("checkout_unsaved")
            return tree.kept.get(root, "beside_unsaved"), tree.kept
        reason = self._delete(entry, tree, proven, whole=False)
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

    def _pressure_rank(self, place: str) -> int:
        if self.pressured_places:
            return 0 if place in self.pressured_places else 1
        if self.pressure:
            return 0 if place == "run" else 1
        return 0

    def _entries(self) -> list[tuple[str, Path]]:
        """Own entries of both places: pressured mounts first, then fair LRU by visited time.

        Across truncated rounds, high-pressure mount candidates stay ahead of
        low-pressure mount candidates even after they have been visited once.
        Once every high-pressure entry has been visited and low-pressure entries
        remain starved for a full round, one fair anti-starvation turn lets
        unvisited low-pressure candidates advance before returning to pressure-first.
        """
        found: list[tuple[float, str, Path]] = []
        for place, root in self._places:
            self._known[place] = set()
            if not os.path.isdir(root):
                continue
            for child in os.scandir(root):
                if child.name.startswith(QUARANTINE_PREFIX):
                    continue
                self._known[place].add(child.name)
                try:
                    info = child.stat(follow_symlinks=False)
                except FileNotFoundError:
                    continue
                mode = info.st_mode
                if info.st_uid == self.uid and (stat.S_ISDIR(mode) or stat.S_ISREG(mode) or stat.S_ISLNK(mode)):
                    found.append((info.st_mtime, place, Path(child.path)))
        visited = self.progress["visited"]
        meta = self.progress.setdefault("meta", {})
        starve_rounds = int(meta.get("pressured_starve_rounds") or 0)
        high_items = [item for item in found if self._pressure_rank(item[1]) == 0]
        low_unvisited = [item for item in found if self._pressure_rank(item[1]) == 1 and visited.get(str(item[2]), 0.0) == 0.0]
        self._starvation_turn_granted = False
        if (
            (self.pressured_places or self.pressure)
            and starve_rounds >= 1
            and high_items
            and low_unvisited
            and all(visited.get(str(item[2]), 0.0) > 0.0 for item in high_items)
        ):
            self._starvation_turn_granted = True
            found.sort(key=lambda item: (
                0 if (self._pressure_rank(item[1]) == 1 and visited.get(str(item[2]), 0.0) == 0.0) else 1,
                self._pressure_rank(item[1]),
                visited.get(str(item[2]), 0.0),
                item,
            ))
        else:
            found.sort(key=lambda item: (
                self._pressure_rank(item[1]),
                visited.get(str(item[2]), 0.0),
                item,
            ))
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
        low_reached = False
        low_unreached = False
        for place, path in entries:
            is_low = self._pressure_rank(place) == 1
            if place == "tmp" and any(fnmatch.fnmatchcase(path.name, pattern) for pattern in exclude):
                # A classified exclusion is visited too; otherwise it can keep
                # the high-pressure mount perpetually incomplete and starve low mounts.
                self._begin(path)
                self.keep("excluded")
                self._survives(Entry(place, path, f"{place}/{path.name}"), "excluded")
            elif self._out_of_time():
                if is_low:
                    low_unreached = True
                self._survives(Entry(place, path, f"{place}/{path.name}"), "not_reached")
            else:
                if is_low:
                    low_reached = True
                self._guarded(place, path)
        meta = self.progress.setdefault("meta", {})
        if not self.truncated:
            self.progress["visited"].clear()
            meta["pressured_starve_rounds"] = 0
        elif self._starvation_turn_granted and low_reached:
            meta["pressured_starve_rounds"] = 0
        elif (self.pressured_places or self.pressure) and low_unreached:
            visited = self.progress["visited"]
            high_paths = [str(p) for pl, p in entries if self._pressure_rank(pl) == 0]
            if high_paths and all(visited.get(hp, 0.0) > 0.0 for hp in high_paths):
                meta["pressured_starve_rounds"] = int(meta.get("pressured_starve_rounds") or 0) + 1
        self._list_survivors()
        self.save_progress()
        return self.report()

    # -- the list of everything that stays

    def _list_survivors(self) -> None:
        """One row for every item that stays: where, why, whose, how much, and what git says about it.

        All reasons are eligible for measurement within the listing budget.
        Unvisited items always precede previously attempted items so large items
        never starve smaller entries. Unknown, partial, and unreadable measurements
        are recorded as `null`, never `0`. Large items resume via `cursor`.
        """
        measured, started = self.progress["measured"], time.time()
        bounded = self.apply or self.listing_seconds is not None
        budget = self.listing_seconds if self.listing_seconds is not None else (LISTING_SECONDS if self.apply else float("inf"))
        end = time.monotonic() + budget

        def undecided(entry: Entry) -> bool:
            return not SETTLED_REASONS.issuperset(entry.reasons.values())

        def empty_size_row(path: Path, reason: str, *, unvisited: bool = False, partial_scan: bool = False) -> dict[str, Any]:
            row: dict[str, Any] = {
                "path": self._shown(path),
                "because": reason,
                "files": None,
                "bytes": None,
                "allocated_bytes": None,
                "apparent_bytes": None,
                "unvisited": unvisited,
            }
            if partial_scan:
                row["partial_scan"] = True
            return row

        # Fair rotation: unvisited items (attempted_at=0) always come first across all reasons.
        order = sorted(self.survivors, key=lambda entry: (
            (measured.get(str(entry.path)) or {}).get("attempted_at", 0.0),
            not undecided(entry),
            entry.name,
        ))
        for entry in order:
            key = str(entry.path)
            owner = self._owner(entry.place, entry.path)
            known = dict(measured.get(key) or {})
            only = entry.reasons[entry.path] if len(entry.reasons) == 1 else None
            cached_rows = known.get("rows") if (only is not None and known.get("because") == only) else None
            saved_cursor = known.get("cursor")
            unvisited = False
            partial_scan = False
            if time.monotonic() >= end:
                # Budget already spent: NEVER report unrevalidated cached rows as exact current-round values!
                # Preserve existing `known` untouched (do not bump attempted_at) so next round prioritizes it.
                unvisited = saved_cursor is None
                partial_scan = saved_cursor is not None
                cached_rows = None
                needs_measure = False
            else:
                base_cap = LISTING_ITEM_SECONDS
                if saved_cursor is not None:
                    max_attempts = max(
                        (int(p.get("attempts") or 0) for p in (saved_cursor.get("repo_progress") or {}).values()),
                        default=0,
                    )
                    if max_attempts > 0:
                        base_cap = LISTING_ITEM_SECONDS * (2 ** min(max_attempts, 3))
                item_end = min(end, time.monotonic() + base_cap) if bounded else float("inf")
                val_deadline = item_end if bounded else None
                reval_timed_out = False
                # Validate bound root identity, scanned content, and Git metadata within remaining budget.
                if cached_rows is not None:
                    valid_cache = self._snapshot_valid(entry.path, known.get("snapshot"), deadline=val_deadline, for_cursor=False)
                    if valid_cache is None:
                        cached_rows = None
                        partial_scan = True
                        reval_timed_out = True
                        known["attempted_at"] = time.time()
                    elif not valid_cache:
                        cached_rows = None
                        known.pop("rows", None)
                        known.pop("measured_at", None)
                        known.pop("snapshot", None)
                if not reval_timed_out and saved_cursor is not None:
                    valid_cur = self._snapshot_valid(entry.path, saved_cursor, deadline=val_deadline, for_cursor=True)
                    if valid_cur is None:
                        # Revalidation timed out: preserve cursor and rotate behind unvisited items.
                        cached_rows = None
                        partial_scan = True
                        reval_timed_out = True
                        known["attempted_at"] = time.time()
                    elif not valid_cur:
                        saved_cursor = None
                        known.pop("cursor", None)
                needs_measure = (not reval_timed_out) and (
                    cached_rows is None
                    or saved_cursor is not None
                    or not bounded
                    or time.time() - known.get("measured_at", 0.0) >= MEASURE_AGAIN_SECONDS
                )
            if needs_measure:
                if time.monotonic() >= end:
                    # Budget already spent: do NOT refresh at/attempted_at on unvisited items.
                    unvisited = saved_cursor is None
                    partial_scan = saved_cursor is not None
                else:
                    if saved_cursor is not None:
                        fresh, visited_any, next_cursor = self._measure(entry, item_end, saved_cursor)
                    else:
                        fresh, visited_any, next_cursor = self._measure(entry, item_end)
                    if fresh is not None:
                        now_ts = time.time()
                        snap = next_cursor if isinstance(next_cursor, dict) and "root_identity" in next_cursor else None
                        known = {
                            "at": now_ts,
                            "attempted_at": now_ts,
                            "measured_at": now_ts,
                            "because": only,
                            "rows": fresh,
                            **({"root_identity": snap["root_identity"], "snapshot": snap} if snap is not None else {}),
                        }
                        cached_rows = fresh
                    elif visited_any:
                        # Rotate behind unvisited items and persist cursor so large items resume next round.
                        known = {
                            **{k: v for k, v in known.items() if k not in ("measured_at", "rows", "snapshot")},
                            "attempted_at": time.time(),
                        }
                        if next_cursor is not None and next_cursor.get("cursor_resumable", False) and next_cursor.get("sigs_complete", False):
                            known["cursor"] = next_cursor
                            if "root_identity" in next_cursor:
                                known["root_identity"] = next_cursor["root_identity"]
                        else:
                            known.pop("cursor", None)
                        partial_scan = True
                        cached_rows = None
                    else:
                        unvisited = saved_cursor is None
                        partial_scan = saved_cursor is not None
            rows = cached_rows
            if rows is None:
                rows = [
                    empty_size_row(path, reason, unvisited=unvisited, partial_scan=partial_scan)
                    for path, reason in entry.reasons.items()
                ]
            measured.pop(key, None)
            if known:
                if only is not None and cached_rows is not None and (known.get("snapshot") or {}).get("cacheable", False):
                    measured[key] = known
                elif "cursor" in known:
                    kept_state = {"attempted_at": known["attempted_at"], "cursor": known["cursor"]}
                    if "root_identity" in known:
                        kept_state["root_identity"] = known["root_identity"]
                    measured[key] = kept_state
                elif "attempted_at" in known:
                    measured[key] = {"attempted_at": known["attempted_at"]}
                if cached_rows is not None and known.get("measured_at", time.time()) < started:
                    rows = [{**row, "measured_at": int(known["measured_at"])} for row in rows]
            use_kinds = sorted(self._use_kinds.get(entry.name) or ())
            enriched = []
            for row in rows:
                row_copy = dict(row)
                if row_copy.get("files") is None and "git" not in row_copy:
                    if row_copy.get("unreadable"):
                        unknown_tag = "unreadable"
                    elif row_copy.get("submount_excluded"):
                        unknown_tag = "submount_excluded"
                    elif row_copy.get("partial_scan"):
                        unknown_tag = "partial_scan"
                    elif row_copy.get("unvisited"):
                        unknown_tag = "unvisited"
                    else:
                        unknown_tag = "unmeasured"
                    row_copy["git"] = {"unknown": unknown_tag}
                extra = {"used_by": use_kinds} if (row_copy["because"] == "in_use" and use_kinds) else {}
                enriched.append({"entry": entry.name, **row_copy, **extra, **self._with_branch(owner, row_copy)})
            self.listing += enriched

        # Cross-entry hardlink deduplication so shared inodes across scratch entries count once.
        sweep_seen_inodes: set[tuple[int, int]] = set()
        for row in self.listing:
            links = row.pop("_multi_links", None)
            if not links or row.get("files") is None:
                continue
            alloc = int(row.get("allocated_bytes") or 0)
            dup_count = int(row.get("hardlink_duplicates") or 0)
            dup_bytes = int(row.get("hardlink_duplicate_bytes") or 0)
            for dev, ino, size_bytes in links:
                ikey = (int(dev), int(ino))
                if ikey in sweep_seen_inodes:
                    alloc -= int(size_bytes)
                    dup_count += 1
                    dup_bytes += int(size_bytes)
                else:
                    sweep_seen_inodes.add(ikey)
            alloc = max(0, alloc)
            row["allocated_bytes"] = alloc
            row["bytes"] = alloc
            row["hardlink_duplicates"] = dup_count
            row["hardlink_duplicate_bytes"] = dup_bytes
        self._collect_pending_quarantine_rows(end, sweep_seen_inodes)
        self._write_list()

    def _collect_pending_quarantine_rows(
        self,
        end: float,
        sweep_seen_inodes: set[tuple[int, int]] | None = None,
    ) -> None:
        """Include unresolved quarantined leftovers, corrupt pending, and unreadable scan roots in kept listing."""
        seen_inodes = sweep_seen_inodes if sweep_seen_inodes is not None else set()
        pending_files: list[Path] = []
        if self._pending_path is not None and os.path.lexists(self._pending_path):
            pending_files.append(self._pending_path)
        if self._pending_dir is not None and self._pending_dir.is_dir():
            pending_files.extend(sorted(self._pending_dir.glob("*.json")))
        known_q_dirs: set[Path] = set()

        def measure_q_dir(q_path: Path, parent_label: str) -> dict[str, Any]:
            result: dict[str, Any] = {
                "files": None,
                "apparent_bytes": None,
                "allocated_bytes": None,
                "hardlink_duplicates": 0,
                "hardlink_duplicate_bytes": 0,
                "submounts_excluded": 0,
                "submount_rows": [],
                "unreadable": False,
                "partial_scan": False,
                "submount_excluded": False,
            }
            if time.monotonic() >= end:
                result["partial_scan"] = True
                return result
            try:
                mount_points: set[str] | None = set(_MOUNTS.points())
            except (OSError, IndexError):
                result["unreadable"] = True
                return result
            try:
                q_root_st = q_path.lstat()
            except OSError:
                result["unreadable"] = True
                return result
            q_root_dev = q_root_st.st_dev
            if str(q_path) in mount_points:
                result["submount_excluded"] = True
                return result
            files_n = 0
            apparent_n = 0
            alloc_n = 0
            dup_count = 0
            dup_bytes = 0
            submounts_n = 0
            submount_rows: list[dict[str, Any]] = []
            unreadable = False
            stack: list[Path] = [q_path]
            while stack:
                if time.monotonic() >= end:
                    result["partial_scan"] = True
                    return result
                cur = stack.pop()
                try:
                    with os.scandir(cur) as it:
                        for child in it:
                            try:
                                cst = child.stat(follow_symlinks=False)
                            except OSError:
                                unreadable = True
                                continue
                            cp = Path(child.path)
                            if stat.S_ISDIR(cst.st_mode):
                                if cst.st_dev != q_root_dev or str(cp) in mount_points:
                                    submounts_n += 1
                                    submount_rows.append({
                                        "entry": parent_label,
                                        "path": f"quarantine/{parent_label}/{cp.relative_to(q_path)}",
                                        "because": "quarantine_pending",
                                        "pending_file": None,
                                        "pending_stage": "submount_excluded",
                                        "files": None,
                                        "bytes": None,
                                        "allocated_bytes": None,
                                        "apparent_bytes": None,
                                        "submount_excluded": True,
                                        "reclaimed_unknown": True,
                                        "git": {"unknown": "submount_excluded"},
                                        "task": None,
                                        "task_status": None,
                                    })
                                    continue
                                stack.append(cp)
                            else:
                                files_n += 1
                                apparent_n += cst.st_size
                                alloc = cst.st_blocks * 512
                                if cst.st_nlink > 1:
                                    ikey = (cst.st_dev, cst.st_ino)
                                    if ikey in seen_inodes:
                                        dup_count += 1
                                        dup_bytes += alloc
                                    else:
                                        seen_inodes.add(ikey)
                                        alloc_n += alloc
                                else:
                                    alloc_n += alloc
                except OSError:
                    unreadable = True
            result["hardlink_duplicates"] = dup_count
            result["hardlink_duplicate_bytes"] = dup_bytes
            result["submounts_excluded"] = submounts_n
            result["submount_rows"] = submount_rows
            if unreadable:
                result["unreadable"] = True
                return result
            result["files"] = files_n
            result["apparent_bytes"] = apparent_n
            result["allocated_bytes"] = alloc_n
            return result

        for pfile in pending_files:
            try:
                rec = json.loads(pfile.read_text(encoding="utf-8"))
                if not isinstance(rec, dict):
                    raise ValueError("pending record must be an object")
            except (OSError, ValueError):
                self.listing.append({
                    "entry": pfile.name,
                    "path": f"pending/{pfile.name}",
                    "because": "pending_corrupt",
                    "pending_file": pfile.name,
                    "pending_stage": "corrupt",
                    "files": None,
                    "bytes": None,
                    "allocated_bytes": None,
                    "apparent_bytes": None,
                    "unreadable": True,
                    "reclaimed_unknown": True,
                    "git": {"unknown": "pending_corrupt"},
                    "task": None,
                    "task_status": None,
                })
                continue
            q_raw = rec.get("quarantine_dir")
            stage = str(rec.get("stage") or "unknown")
            orig_root_raw = str(rec.get("root") or "")
            shown_orig = orig_root_raw
            if orig_root_raw:
                with contextlib.suppress(ValueError):
                    shown_orig = self._shown(Path(orig_root_raw))
            entry_label = str(rec.get("name") or pfile.name)
            m: dict[str, Any] = {
                "files": None,
                "apparent_bytes": None,
                "allocated_bytes": None,
                "hardlink_duplicates": 0,
                "hardlink_duplicate_bytes": 0,
                "submounts_excluded": 0,
                "submount_rows": [],
                "unreadable": False,
                "partial_scan": False,
                "submount_excluded": False,
            }
            if isinstance(q_raw, str) and q_raw:
                q_path = Path(q_raw)
                known_q_dirs.add(q_path.resolve(strict=False))
                try:
                    os.lstat(q_path)
                    m = measure_q_dir(q_path, str(rec.get("id") or pfile.stem))
                except FileNotFoundError:
                    m["files"] = 0
                    m["apparent_bytes"] = 0
                    m["allocated_bytes"] = 0
                except OSError:
                    m["unreadable"] = True
            else:
                m["unreadable"] = True
            reclaimed_unknown = (
                stage in {"deleting", "corrupt", "unknown"}
                or m["unreadable"]
                or m["submount_excluded"]
                or m["partial_scan"]
                or (rec.get("version") != 2 or rec.get("root_identity") is None)
            )
            row: dict[str, Any] = {
                "entry": entry_label,
                "path": f"quarantine/{rec.get('id') or pfile.stem}",
                "original_path": shown_orig,
                "because": "quarantine_pending",
                "pending_file": pfile.name,
                "pending_stage": stage,
                "files": m["files"],
                "bytes": m["allocated_bytes"],
                "allocated_bytes": m["allocated_bytes"],
                "apparent_bytes": m["apparent_bytes"],
                "hardlink_duplicates": m["hardlink_duplicates"],
                "hardlink_duplicate_bytes": m["hardlink_duplicate_bytes"],
                "submounts_excluded": m["submounts_excluded"],
                "reclaimed_unknown": reclaimed_unknown,
                "git": {"unknown": "quarantine_pending"},
                "task": (rec.get("evidence") or {}).get("task"),
                "task_status": (rec.get("evidence") or {}).get("task_status"),
            }
            if m["unreadable"]:
                row["unreadable"] = True
            if m["partial_scan"]:
                row["partial_scan"] = True
            if m["submount_excluded"]:
                row["submount_excluded"] = True
            self.listing.append(row)
            self.listing.extend(m["submount_rows"])

        # Also detect orphan quarantine directories with no pending file.
        orphan_bases: list[Path] = [self.root, self.run_root]
        if self.report_dir is not None:
            orphan_bases.append(self.report_dir / ".quarantine")
        for base_dir in orphan_bases:
            try:
                base_st = os.lstat(base_dir)
                if not stat.S_ISDIR(base_st.st_mode):
                    continue
                children = sorted(os.scandir(base_dir), key=lambda e: e.name)
            except (FileNotFoundError, NotADirectoryError):
                continue
            except OSError:
                self.listing.append({
                    "entry": base_dir.name,
                    "path": f"quarantine-scan/{base_dir.name}",
                    "because": "quarantine_pending",
                    "pending_file": None,
                    "pending_stage": "orphan_unreadable",
                    "files": None,
                    "bytes": None,
                    "allocated_bytes": None,
                    "apparent_bytes": None,
                    "unreadable": True,
                    "reclaimed_unknown": True,
                    "git": {"unknown": "unreadable"},
                    "task": None,
                    "task_status": None,
                })
                continue
            for child in children:
                is_q_base = self.report_dir is not None and base_dir == self.report_dir / ".quarantine"
                if not is_q_base and not child.name.startswith(QUARANTINE_PREFIX):
                    continue
                q_path = Path(child.path)
                if q_path.resolve(strict=False) in known_q_dirs:
                    continue
                known_q_dirs.add(q_path.resolve(strict=False))
                m = measure_q_dir(q_path, child.name)
                row = {
                    "entry": child.name,
                    "path": f"quarantine/{child.name}",
                    "because": "quarantine_pending",
                    "pending_file": None,
                    "pending_stage": "orphan",
                    "files": m["files"],
                    "bytes": m["allocated_bytes"],
                    "allocated_bytes": m["allocated_bytes"],
                    "apparent_bytes": m["apparent_bytes"],
                    "hardlink_duplicates": m["hardlink_duplicates"],
                    "hardlink_duplicate_bytes": m["hardlink_duplicate_bytes"],
                    "submounts_excluded": m["submounts_excluded"],
                    "reclaimed_unknown": True,
                    "git": {"unknown": "quarantine_pending"},
                    "task": None,
                    "task_status": None,
                }
                if m["unreadable"]:
                    row["unreadable"] = True
                if m["partial_scan"]:
                    row["partial_scan"] = True
                if m["submount_excluded"]:
                    row["submount_excluded"] = True
                self.listing.append(row)
                self.listing.extend(m["submount_rows"])

    def _shown(self, path: Path) -> str:
        place = "run" if self.run_root in path.parents else "tmp"
        return f"{place}/{os.fsencode(self._relative(path)).decode('utf-8', 'backslashreplace')}"

    def _with_branch(self, owner: dict[str, Any], row: dict[str, Any]) -> dict[str, Any]:
        """A checkout of a card's branch is that card's, whoever made it."""
        branch = str((row.get("git") or {}).get("branch") or "")
        if owner["task"] is None and branch.startswith("task/"):
            return {**owner, "task": branch.removeprefix("task/"), "task_status": self._status_of(branch.removeprefix("task/"))}
        return owner

    def _measure(
        self,
        entry: Entry,
        end: float,
        cursor: dict[str, Any] | None = None,
    ) -> tuple[list[dict[str, Any]] | None, bool, dict[str, Any] | None]:
        """(rows or None when out of time, whether any node was visited, resumable cursor or None).

        Deduplicates hardlinks by `(st_dev, st_ino)` for physical `allocated_bytes`
        while tracking `apparent_bytes`, excludes submounts without descending, and
        marks unreadable subtrees as `null` (`unreadable: True`).
        """
        def rel_of(p: Path) -> str:
            return "" if p == entry.path else str(p)[len(str(entry.path)) + 1:]

        def path_of(rel: str) -> Path:
            return entry.path if rel == "" else entry.path / rel

        def new_bucket() -> dict[str, Any]:
            return {
                "files": 0,
                "apparent_bytes": 0,
                "allocated_bytes": 0,
                "hardlink_duplicates": 0,
                "hardlink_duplicate_bytes": 0,
                "submounts_excluded": 0,
                "unreadable": False,
                "submount_excluded": False,
                "multi_links": [],
            }

        reasons_sig = sorted([rel_of(p), r] for p, r in entry.reasons.items())
        if cursor is not None and cursor.get("reasons_sig") == reasons_sig:
            state = cursor
            for rel_p, reason in state.get("extra_reasons", ()):
                entry.reasons.setdefault(path_of(rel_p), reason)
        else:
            try:
                root_st = entry.path.lstat()
                root_dev = root_st.st_dev
            except OSError:
                entry.reasons.setdefault(entry.path, "unreadable")
                return [
                    {
                        "path": self._shown(entry.path),
                        "because": entry.reasons[entry.path],
                        "files": None,
                        "bytes": None,
                        "allocated_bytes": None,
                        "apparent_bytes": None,
                        "unreadable": True,
                        "git": {"unknown": "unreadable"},
                    }
                ], True, None
            state = {
                "reasons_sig": reasons_sig,
                "root_dev": root_dev,
                "root_identity": [root_st.st_dev, root_st.st_ino, root_st.st_mode],
                "root_sig": list(_signature(root_st)),
                "dir_sigs": {"": list(_signature(root_st))},
                "dir_child_counts": {},
                "chunk_sigs": [],
                "file_sigs": {},
                "git_meta_sigs": {},
                "git_meta_bound": [],
                "sigs_complete": True,
                "reval_pos": 0,
                "cacheable": True,
                "cursor_resumable": True,
                "pending": [["dir", "", "", None]],
                "totals": {rel_of(p): new_bucket() for p in entry.reasons},
                "seen_inodes": [],
                "repositories": {},
                "repo_results": {},
                "repo_progress": {},
                "extra_reasons": [],
            }

        try:
            mount_points: set[str] | None = set(_MOUNTS.points())
        except (OSError, IndexError):
            mount_points = None

        totals: dict[str, dict[str, Any]] = state["totals"]
        pending: list[list[Any]] = state["pending"]
        seen_inodes: set[tuple[int, int]] = {(pair[0], pair[1]) for pair in state["seen_inodes"]}
        repositories: dict[str, bool] = state["repositories"]
        repo_results: dict[str, dict[str, Any]] = state["repo_results"]
        repo_progress: dict[str, dict[str, Any]] = state.setdefault("repo_progress", {})
        dir_sigs: dict[str, list[int]] = state.setdefault("dir_sigs", {})
        dir_child_counts: dict[str, int] = state.setdefault("dir_child_counts", {})
        chunk_sigs: list[list[Any]] = state.setdefault("chunk_sigs", [])
        file_sigs: dict[str, list[int]] = state.setdefault("file_sigs", {})
        git_meta_sigs: dict[str, list[int] | None] = state.setdefault("git_meta_sigs", {})
        git_meta_bound: set[str] = set(state.setdefault("git_meta_bound", []))
        extra_reasons: list[list[str]] = state["extra_reasons"]
        root_dev = int(state["root_dev"])
        visited_any = False

        def save_cursor() -> dict[str, Any]:
            state["seen_inodes"] = [[dev, ino] for dev, ino in seen_inodes]
            state["git_meta_bound"] = sorted(git_meta_bound)
            return state

        def mark_sigs_overflow() -> None:
            state["sigs_complete"] = False
            state["cacheable"] = False
            state["cursor_resumable"] = False

        while pending:
            if time.monotonic() >= end:
                return None, visited_any, save_cursor()
            visited_any = True
            work = pending.pop()
            if len(work) == 6 and work[0] == "batch":
                _kind, rel_dir, offset, names_slice, rel_item, rel_repo = work
                dir_path = path_of(rel_dir)
                h = hashlib.sha256()
                chunk_ok = True
                sub_dirs: list[list[Any]] = []
                for name in names_slice:
                    child_rel = name if rel_dir == "" else f"{rel_dir}/{name}"
                    child_path = path_of(child_rel)
                    child_item = child_rel if child_rel in totals else rel_item
                    try:
                        info = child_path.lstat()
                    except FileNotFoundError:
                        chunk_ok = False
                        mark_sigs_overflow()
                        totals.setdefault(child_item, new_bucket())["incomplete_scan"] = True
                        totals.setdefault(rel_item, new_bucket())["incomplete_scan"] = True
                        continue
                    except OSError:
                        chunk_ok = False
                        mark_sigs_overflow()
                        totals.setdefault(child_rel, new_bucket())["unreadable"] = True
                        totals.setdefault(rel_item, new_bucket())["unreadable"] = True
                        entry.reasons.setdefault(child_path, "unreadable")
                        extra_reasons.append([child_rel, "unreadable"])
                        continue
                    rec = (
                        name, info.st_dev, info.st_ino, info.st_mode,
                        info.st_size, info.st_blocks, info.st_mtime_ns, info.st_ctime_ns,
                    )
                    h.update(json.dumps(rec, separators=(",", ":")).encode("utf-8", "backslashreplace"))
                    h.update(b"\n")
                    if stat.S_ISDIR(info.st_mode):
                        sub_dirs.append(["dir", child_rel, child_item, rel_repo])
                    elif child_path in entry.deleted:
                        state["cacheable"] = False
                    else:
                        bucket = totals.setdefault(child_item, new_bucket())
                        apparent = info.st_size
                        alloc = info.st_blocks * 512
                        bucket["files"] += 1
                        bucket["apparent_bytes"] += apparent
                        if info.st_nlink > 1:
                            inode_key = (info.st_dev, info.st_ino)
                            if inode_key in seen_inodes:
                                bucket["hardlink_duplicates"] += 1
                                bucket["hardlink_duplicate_bytes"] += alloc
                            else:
                                seen_inodes.add(inode_key)
                                bucket["allocated_bytes"] += alloc
                                bucket.setdefault("multi_links", []).append([info.st_dev, info.st_ino, alloc])
                        else:
                            bucket["allocated_bytes"] += alloc
                    if rel_repo is not None:
                        repo_path = path_of(rel_repo)
                        with contextlib.suppress(ValueError):
                            if ".git" not in child_path.relative_to(repo_path).parts:
                                repositories[rel_repo] |= in_protected_body_domain(self._relative(child_path))
                if chunk_ok:
                    if len(chunk_sigs) < MAX_CURSOR_CHUNKS:
                        chunk_sigs.append([rel_dir, int(offset), len(names_slice), h.hexdigest()])
                    else:
                        mark_sigs_overflow()
                else:
                    state["cacheable"] = False
                for sd in reversed(sub_dirs):
                    pending.append(sd)
                if rel_repo is not None and dir_path != path_of(rel_repo):
                    pass
                continue

            if len(work) == 4 and work[0] == "dir":
                _kind, rel_path, rel_item, rel_repo = work
            else:
                rel_path, rel_item, rel_repo = work
            path = path_of(rel_path)
            if rel_path in totals:
                rel_item = rel_path
            try:
                info = path.lstat()
                if stat.S_ISDIR(info.st_mode):
                    if len(dir_sigs) < MAX_CURSOR_CHUNKS:
                        dir_sigs[rel_path] = list(_signature(info))
                    else:
                        mark_sigs_overflow()
                    if mount_points is None:
                        totals.setdefault(rel_path, new_bucket())["unreadable"] = True
                        entry.reasons.setdefault(path, "unreadable")
                        extra_reasons.append([rel_path, "unreadable"])
                        continue
                    is_submount = (
                        (rel_path != "" and (info.st_dev != root_dev or str(path) in mount_points))
                        or (rel_path == "" and str(path) in mount_points)
                    )
                    if is_submount:
                        bucket = totals.setdefault(rel_path, new_bucket())
                        bucket["submount_excluded"] = True
                        if rel_path != rel_item:
                            totals.setdefault(rel_item, new_bucket())["submounts_excluded"] += 1
                        entry.reasons.setdefault(path, "mount")
                        extra_reasons.append([rel_path, "mount"])
                        continue
                    names = sorted(os.listdir(path))
                    dir_child_counts[rel_path] = len(names)
                    # Unified Git status collection for ALL kept reasons (including excluded/in_use/open_task/recent).
                    if ".git" in names:
                        if rel_path != "" and rel_path not in totals:
                            entry.reasons.setdefault(path, entry.reasons[path_of(rel_item)])
                            extra_reasons.append([rel_path, entry.reasons[path]])
                            rel_item = rel_path
                            totals.setdefault(rel_path, new_bucket())
                        rel_repo = rel_path
                        repositories.setdefault(rel_path, False)
                    # Schedule child entries in deterministic bounded batches for compact chunk digests.
                    batches = [
                        (off, names[off : off + DIR_DIGEST_CHUNK])
                        for off in range(0, len(names), DIR_DIGEST_CHUNK)
                    ]
                    for off, nslice in reversed(batches):
                        pending.append(["batch", rel_path, off, nslice, rel_item, rel_repo])
                elif path not in entry.deleted:
                    if len(file_sigs) < MAX_CURSOR_CHUNKS:
                        file_sigs[rel_path] = [info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns]
                    else:
                        mark_sigs_overflow()
                    bucket = totals.setdefault(rel_item, new_bucket())
                    apparent = info.st_size
                    alloc = info.st_blocks * 512
                    bucket["files"] += 1
                    bucket["apparent_bytes"] += apparent
                    if info.st_nlink > 1:
                        inode_key = (info.st_dev, info.st_ino)
                        if inode_key in seen_inodes:
                            bucket["hardlink_duplicates"] += 1
                            bucket["hardlink_duplicate_bytes"] += alloc
                        else:
                            seen_inodes.add(inode_key)
                            bucket["allocated_bytes"] += alloc
                            bucket.setdefault("multi_links", []).append([info.st_dev, info.st_ino, alloc])
                    else:
                        bucket["allocated_bytes"] += alloc
            except FileNotFoundError:
                continue
            except OSError:
                totals.setdefault(rel_path, new_bucket())["unreadable"] = True
                entry.reasons.setdefault(path, "unreadable")
                extra_reasons.append([rel_path, "unreadable"])
            if rel_repo is not None:
                repo_path = path_of(rel_repo)
                with contextlib.suppress(ValueError):
                    if ".git" not in path.relative_to(repo_path).parts:
                        repositories[rel_repo] |= in_protected_body_domain(self._relative(path))

        # Walk complete; collect read-only git state in resumable stages obeying remaining budget.
        # Bind Git metadata signatures BEFORE Stage 1 so mid-stage timeouts cannot reuse stale stages.
        for rel_repo in sorted(repositories):
            if rel_repo in repo_results:
                continue
            if time.monotonic() >= end:
                return None, visited_any, save_cursor()
            visited_any = True
            repo_path = path_of(rel_repo)
            reg_info = self._worktree_registration_info(repo_path)
            if repositories[rel_repo]:
                git_info: dict[str, Any] = {"unknown": "protected_body"}
                repo_results[rel_repo] = {"registration": reg_info, "git": git_info}
                continue
            if rel_repo not in git_meta_bound:
                repo_sigs, repo_meta_ok = self._git_meta_signatures(
                    [repo_path],
                    deadline=end if end != float("inf") else None,
                )
                if not repo_meta_ok:
                    # Do NOT keep unsigned partial Git stage progress across rounds.
                    repo_progress.pop(rel_repo, None)
                    if end != float("inf") and time.monotonic() >= end:
                        return None, visited_any, save_cursor()
                    mark_sigs_overflow()
                else:
                    git_meta_sigs.update(repo_sigs)
                    git_meta_bound.add(rel_repo)
            prog = repo_progress.setdefault(rel_repo, {})
            git_info = self._git_state(
                repo_path,
                deadline=end if end != float("inf") else None,
                progress=prog,
            )
            if git_info.get("unknown") == "no time" and end != float("inf"):
                attempts = int(prog.get("attempts") or 0) + 1
                prog["attempts"] = attempts
                if rel_repo not in git_meta_bound:
                    repo_progress.pop(rel_repo, None)
                if attempts < MAX_GIT_STAGE_ATTEMPTS:
                    return None, visited_any, save_cursor()
                # Retry cap reached: mark explicitly incomplete so the row completes with real byte counts.
                partial_fields = {
                    k: v for k, v in (prog.get("partial") or {}).items()
                    if k in ("branch", "commit", "changed", "untracked", "ignored", "stashes", "unpushed")
                }
                git_info = {
                    **partial_fields,
                    "unknown": "git_query_incomplete",
                    "incomplete": True,
                    "stage": prog.get("failed_stage") or "unknown",
                    "attempts": attempts,
                }
            repo_results[rel_repo] = {"registration": reg_info, "git": git_info}

        # Re-verify ALL bound signatures (root, Git metadata, dir counts, dirs, chunks, files)
        # in one unbroken pass (reval_pos=0, honoring cursor_resumable/sigs_complete) before
        # emitting exact totals from a resumed cursor.
        if cursor is not None:
            state["reval_pos"] = 0
            consistent = self._snapshot_valid(
                entry.path,
                state,
                deadline=end if end != float("inf") else None,
                for_cursor=True,
            )
            if consistent is None:
                return None, visited_any, save_cursor()
            if not consistent:
                return None, visited_any, None
            final_meta_sigs, final_meta_ok = self._git_meta_signatures(
                [path_of(rel_r) for rel_r in sorted(repositories)],
                deadline=end if end != float("inf") else None,
            )
            if not final_meta_ok:
                if end != float("inf") and time.monotonic() >= end:
                    return None, visited_any, save_cursor()
                return None, visited_any, None
            if git_meta_sigs and final_meta_sigs != git_meta_sigs:
                return None, visited_any, None

        rows = []
        for rel_p, bucket in totals.items():
            path = path_of(rel_p)
            because = entry.reasons.get(path, entry.reasons[entry.path])
            # Nothing is left of an entry or a checkout but the items in it.
            if (
                not bucket["files"]
                and not bucket["unreadable"]
                and not bucket["submount_excluded"]
                and not bucket.get("incomplete_scan")
                and rel_p not in repositories
                and because == "beside_unsaved"
                and len(totals) > 1
            ):
                continue
            if bucket["unreadable"] or bucket["submount_excluded"] or bucket.get("incomplete_scan"):
                if bucket["unreadable"]:
                    unknown_tag = "unreadable"
                elif bucket["submount_excluded"]:
                    unknown_tag = "submount_excluded"
                else:
                    unknown_tag = "partial_scan"
                row: dict[str, Any] = {
                    "path": self._shown(path),
                    "because": because,
                    "files": None,
                    "bytes": None,
                    "allocated_bytes": None,
                    "apparent_bytes": None,
                    "git": {"unknown": unknown_tag},
                }
                if bucket["unreadable"]:
                    row["unreadable"] = True
                if bucket["submount_excluded"]:
                    row["submount_excluded"] = True
                if bucket.get("incomplete_scan") and not bucket["unreadable"] and not bucket["submount_excluded"]:
                    row["partial_scan"] = True
            else:
                row = {
                    "path": self._shown(path),
                    "because": because,
                    "files": bucket["files"],
                    "bytes": bucket["allocated_bytes"],
                    "allocated_bytes": bucket["allocated_bytes"],
                    "apparent_bytes": bucket["apparent_bytes"],
                    "hardlink_duplicates": bucket["hardlink_duplicates"],
                    "hardlink_duplicate_bytes": bucket["hardlink_duplicate_bytes"],
                    "submounts_excluded": bucket["submounts_excluded"],
                }
                if bucket.get("multi_links"):
                    row["_multi_links"] = bucket["multi_links"]
            if rel_p in repositories and rel_p in repo_results:
                row["registration"] = repo_results[rel_p]["registration"]
                row["git"] = repo_results[rel_p]["git"]
                if repo_results[rel_p]["git"].get("incomplete"):
                    row["git_incomplete"] = True
            rows.append(row)
        final_meta_sigs, final_meta_ok = self._git_meta_signatures(
            [path_of(rel_r) for rel_r in sorted(repositories)],
            deadline=end if end != float("inf") else None,
        )
        sigs_complete = bool(state.get("sigs_complete", True)) and final_meta_ok
        snapshot_meta = {
            "root_identity": state["root_identity"],
            "root_sig": state["root_sig"],
            "dir_sigs": dir_sigs,
            "dir_child_counts": dir_child_counts,
            "chunk_sigs": chunk_sigs,
            "file_sigs": file_sigs,
            "git_meta_sigs": final_meta_sigs if final_meta_ok else git_meta_sigs,
            "sigs_complete": sigs_complete,
            "reval_pos": 0,
            "cacheable": bool(state.get("cacheable", True)) and sigs_complete,
            "cursor_resumable": bool(state.get("cursor_resumable", True)) and sigs_complete,
        }
        return rows, visited_any, snapshot_meta

    def _git_state(
        self,
        root: Path,
        *,
        deadline: float | None = None,
        progress: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """What a repository holds that no pushed commit does, in numbers, in resumable stages."""
        prog = progress if progress is not None else {}
        partial: dict[str, Any] = prog.setdefault("partial", {})
        try:
            refusal = git_metadata_source_refusal(root)
            if refusal is not None:
                return {"unknown": refusal[:160]}

            def ask(*args: str) -> str:
                result = self._git(
                    "-c", "core.fsmonitor=false", "-C", str(root), *args,
                    timeout=60, deadline=deadline,
                )
                if result.returncode != 0:
                    raise OSError(result.stderr.strip()[:160])
                return result.stdout

            # Stage 1: status (branch, commit, changed/untracked/ignored counts).
            if not prog.get("status_done"):
                prog["failed_stage"] = "status"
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
                partial.update(state)
                partial.update(counts)
                prog["status_done"] = True
                prog["tips"] = {state["commit"]: "HEAD"} if state.get("commit") else {}
                prog["stashes"] = 0

            # Stage 2: local refs & stashes (real stash inspection for both standalone and linked worktrees).
            if not prog.get("refs_done"):
                prog["failed_stage"] = "refs"
                tips: dict[str, str] = dict(prog.get("tips") or {})
                stashes: int | None = int(prog.get("stashes") or 0)
                if (root / ".git").is_dir():  # Standalone repo: inspect all local refs and stashes.
                    for line in ask("for-each-ref", "--format=%(objectname) %(refname)").splitlines():
                        tip, _space, ref = line.partition(" ")
                        if ref == "refs/stash":
                            stashes = len(ask("stash", "list").splitlines())
                        elif not ref.startswith("refs/remotes/"):
                            tips.setdefault(tip, ref)
                else:
                    # Linked worktree: actually query stash list instead of falsely reporting 0.
                    stash_result = self._git(
                        "-c", "core.fsmonitor=false", "-C", str(root), "stash", "list",
                        timeout=60, deadline=deadline,
                    )
                    if stash_result.returncode != 0:
                        partial["stashes"] = None
                        return {**partial, "unknown": "stash_unknown"}
                    stashes = len(stash_result.stdout.splitlines())
                prog["tips"] = tips
                prog["stashes"] = stashes
                partial["stashes"] = stashes
                prog["refs_done"] = True

            # Stage 3: compare tips against pushed objects.
            prog["failed_stage"] = "published"
            tips = dict(prog.get("tips") or {})
            stashes = int(prog.get("stashes") or 0)
            published = self._published(deadline=deadline)
            if published is None:
                if deadline is not None and time.monotonic() >= deadline:
                    return {"unknown": "no time"}
                return {**partial, "stashes": stashes, "unpushed": None, "unknown": "published_objects_unknown"}
            unpushed = sum(tip not in published for tip in tips)
            prog["published_done"] = True
            prog.pop("failed_stage", None)
            return {**partial, "stashes": stashes, "unpushed": unpushed}
        except subprocess.TimeoutExpired:
            return {"unknown": "no time"}
        except (OSError, ValueError, IndexError, subprocess.SubprocessError) as exc:
            return {"unknown": f"{type(exc).__name__}: {exc}"[:160]}

    @staticmethod
    def _fsync_dir(directory: Path) -> None:
        dir_fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(dir_fd)
        finally:
            os.close(dir_fd)

    @staticmethod
    def _atomic_write_bytes(target: Path, data: bytes, mode: int = 0o644) -> None:
        tmp_path: Path | None = None
        try:
            target.parent.mkdir(parents=True, exist_ok=True)
            with tempfile.NamedTemporaryFile(
                mode="wb",
                dir=target.parent,
                prefix=f".{target.name}.{os.getpid()}.",
                suffix=".tmp",
                delete=False,
            ) as handle:
                tmp_path = Path(handle.name)
                handle.write(data)
                handle.flush()
                os.fsync(handle.fileno())
            os.chmod(tmp_path, mode)
            os.replace(tmp_path, target)
            tmp_path = None
            with contextlib.suppress(OSError):
                Sweep._fsync_dir(target.parent)
        finally:
            if tmp_path is not None:
                with contextlib.suppress(OSError):
                    tmp_path.unlink(missing_ok=True)

    def _write_list(self) -> None:
        """Publish immutable per-run list & summary and atomically update latest pointers."""
        reasons: dict[str, dict[str, int]] = {}
        for row in self.listing:
            total = reasons.setdefault(row["because"], {
                "items": 0, "files": 0, "bytes": 0, "allocated_bytes": 0, "apparent_bytes": 0,
                "unmeasured": 0, "unvisited": 0, "partial_scans": 0, "unreadable": 0,
                "hardlink_duplicates": 0, "hardlink_duplicate_bytes": 0, "submounts_excluded": 0,
                "git_incomplete": 0,
            })
            total["items"] += 1
            is_unmeasured = row["files"] is None
            total["files"] += 0 if is_unmeasured else row["files"]
            alloc = 0 if row.get("bytes") is None else int(row["bytes"])
            apparent = 0 if row.get("apparent_bytes") is None else int(row["apparent_bytes"])
            total["bytes"] += alloc
            total["allocated_bytes"] += alloc
            total["apparent_bytes"] += apparent
            total["unmeasured"] += int(is_unmeasured)
            total["unvisited"] += int(bool(row.get("unvisited")))
            total["partial_scans"] += int(bool(row.get("partial_scan")))
            total["unreadable"] += int(bool(row.get("unreadable")))
            total["hardlink_duplicates"] += int(row.get("hardlink_duplicates") or 0)
            total["hardlink_duplicate_bytes"] += int(row.get("hardlink_duplicate_bytes") or 0)
            # Count each nested submount exactly once (on its own submount_excluded row).
            total["submounts_excluded"] += int(bool(row.get("submount_excluded")))
            total["git_incomplete"] += int(bool(row.get("git_incomplete")))
        text = "".join(json.dumps(row, ensure_ascii=False) + "\n" for row in self.listing).encode("utf-8", "backslashreplace")
        summary_keys = (
            "items", "files", "bytes", "allocated_bytes", "apparent_bytes",
            "unmeasured", "unvisited", "partial_scans", "unreadable",
            "hardlink_duplicates", "hardlink_duplicate_bytes", "submounts_excluded",
            "git_incomplete",
        )
        totals = {key: sum(total[key] for total in reasons.values()) for key in summary_keys}
        kept_rel = f"runs/{self.run_id}-kept.jsonl"
        summary_rel = f"runs/{self.run_id}-summary.json"
        quarantine_pending_items = sum(
            1 for row in self.listing if row.get("because") in {"quarantine_pending", "pending_corrupt"}
        )
        quarantine_pending_bytes = sum(
            int(row.get("bytes") or 0)
            for row in self.listing
            if row.get("because") in {"quarantine_pending", "pending_corrupt"}
        )
        reclaimed_unknown_items = (
            sum(1 for row in self.listing if row.get("reclaimed_unknown"))
            + sum(1 for row in self.entries if row.get("reclaimed_unknown"))
            + int(self._global_pending_corrupt)
        )
        self.kept_list = {
            "run_id": self.run_id,
            "path": kept_rel,
            "summary_path": summary_rel,
            **totals,
            "reasons": reasons,
            "sha256": hashlib.sha256(text).hexdigest(),
            "reconciliation": {
                "run_id": self.run_id,
                "scope": "one_filesystem_no_submounts",
                "measured_items": totals["items"] - totals["unmeasured"],
                "unmeasured_items": totals["unmeasured"],
                "unvisited_items": totals["unvisited"],
                "partial_scan_items": totals["partial_scans"],
                "unreadable_items": totals["unreadable"],
                "apparent_bytes": totals["apparent_bytes"],
                "allocated_bytes": totals["allocated_bytes"],
                "hardlink_duplicates": totals["hardlink_duplicates"],
                "hardlink_duplicate_bytes": totals["hardlink_duplicate_bytes"],
                "submounts_excluded": totals["submounts_excluded"],
                "git_incomplete_items": totals["git_incomplete"],
                "quarantine_pending_items": quarantine_pending_items,
                "quarantine_pending_bytes": quarantine_pending_bytes,
                "reclaimed_unknown_items": reclaimed_unknown_items,
                "complete": (
                    totals["unmeasured"] == 0
                    and totals["git_incomplete"] == 0
                    and quarantine_pending_items == 0
                    and reclaimed_unknown_items == 0
                    and not self._global_pending_corrupt
                ),
            },
        }
        if (self.apply or self.write_kept_list) and self.report_dir is not None:
            if self._audit_failed:
                # Audit log / pending persistence failed: never publish a new report pair.
                self._write_failed = True
                self.kept_list["written"] = False
                return
            try:
                self.report_dir.mkdir(parents=True, exist_ok=True)
                runs_dir = self.report_dir / "runs"
                runs_dir.mkdir(parents=True, exist_ok=True)
                # 1. Immutable per-run kept list (never overwritten by concurrent runs).
                self._atomic_write_bytes(runs_dir / f"{self.run_id}-kept.jsonl", text)
                self.kept_list["written"] = True
                # 2. Immutable per-run summary referencing that exact kept list & sha256.
                summary_payload = self.report()
                summary_bytes = (json.dumps(summary_payload, indent=2, sort_keys=True) + "\n").encode("utf-8")
                self._atomic_write_bytes(runs_dir / f"{self.run_id}-summary.json", summary_bytes)
                # 3. Single atomic pointer replace under publish.lock so readers NEVER see a split pair.
                # Historical `last-kept.jsonl` (v5 original) is NEVER overwritten.
                lock_path = self.report_dir / "publish.lock"
                with lock_path.open("ab") as plock:
                    fcntl.flock(plock, fcntl.LOCK_EX)
                    pointer_name = "last-report.json" if self.apply else "last-manual-summary.json"
                    self._atomic_write_bytes(self.report_dir / pointer_name, summary_bytes)
            except OSError as exc:
                self._write_failed = True
                self.kept_list["written"] = False
                self._note_error(f"list of what stays: {exc}")

    def report(self) -> dict[str, Any]:
        undecided = [row for row in self.listing if row["because"] not in SETTLED_REASONS]
        payload: dict[str, Any] = {
            "run_id": self.run_id,
            "summary_path": f"runs/{self.run_id}-summary.json",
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
        isolation_reasons = {"occupancy_unknown", "unisolated_same_uid"}
        stops = {reason: self.kept[reason] for reason in sorted(isolation_reasons) if self.kept.get(reason)}
        if stops:
            retained = [row for row in self.listing if row["because"] in isolation_reasons]
            payload["isolation_capability"] = {
                "status": "occupancy_unknown" if "occupancy_unknown" in stops else "missing_same_uid_isolation",
                "stop_reasons": stops,
                "occupancy_source_error": self._occupancy_error,
                "same_uid_peers": self._same_uid_peers,
                "retained_items": len(retained),
                "retained_allocated_bytes": sum(row["bytes"] or 0 for row in retained),
                "unmeasured_items": sum(row["bytes"] is None for row in retained),
                "reason": (
                    "Occupancy could not be verified or same-UID peers/threads share the "
                    "directory namespace. File leases and 0o700 do not isolate rename or cwd. "
                    "Inventory, pending recovery and audit continue; mutation is refused."
                ),
                "required_capability": "provable writer isolation; no host permission changes are authorized",
            }
        return payload


def read_latest_publication(report_dir: Path, *, manual: bool = False) -> tuple[dict[str, Any], bytes]:
    """Read the latest immutable kept list & summary via the single atomic pointer."""
    pointer_name = "last-manual-summary.json" if manual else "last-report.json"
    pointer_path = report_dir / pointer_name
    pointer = json.loads(pointer_path.read_text(encoding="utf-8"))
    if not isinstance(pointer, dict):
        raise ValueError(f"{pointer_name} must be a JSON object")
    kept_meta = pointer.get("kept_list")
    if not isinstance(kept_meta, dict):
        raise ValueError(f"{pointer_name} missing kept_list metadata")
    kept_rel = str(kept_meta.get("path") or "")
    sum_rel = str(pointer.get("summary_path") or "")
    for rel in (kept_rel, sum_rel):
        if not rel.startswith("runs/") or ".." in Path(rel).parts:
            raise ValueError(f"invalid immutable publication path: {rel!r}")
    kept_bytes = (report_dir / kept_rel).read_bytes()
    summary_doc = json.loads((report_dir / sum_rel).read_text(encoding="utf-8"))
    expected_sha = str(kept_meta.get("sha256") or "")
    actual_sha = hashlib.sha256(kept_bytes).hexdigest()
    if (
        summary_doc.get("run_id") != pointer.get("run_id")
        or actual_sha != expected_sha
        or (summary_doc.get("kept_list") or {}).get("sha256") != expected_sha
    ):
        raise ValueError("publication checksum or run_id mismatch")
    return pointer, kept_bytes


def verify_publications(report_dir: Path, *, manual: bool = False) -> dict[str, Any]:
    """Verify the latest publication pointer, every round pair in `runs/`, and historical originals."""
    latest_ptr, latest_bytes = read_latest_publication(report_dir, manual=manual)
    runs_dir = report_dir / "runs"
    rounds: list[dict[str, Any]] = []
    if runs_dir.is_dir():
        for summary_path in sorted(runs_dir.glob("*-summary.json")):
            summary_doc = json.loads(summary_path.read_text(encoding="utf-8"))
            if not isinstance(summary_doc, dict):
                raise ValueError(f"{summary_path.name} must be a JSON object")
            kept_meta = summary_doc.get("kept_list")
            if not isinstance(kept_meta, dict):
                raise ValueError(f"{summary_path.name} missing kept_list metadata")
            kept_rel = str(kept_meta.get("path") or "")
            if not kept_rel.startswith("runs/") or ".." in Path(kept_rel).parts:
                raise ValueError(f"invalid kept list path in {summary_path.name}: {kept_rel!r}")
            raw_kept = (report_dir / kept_rel).read_bytes()
            actual_sha = hashlib.sha256(raw_kept).hexdigest()
            expected_sha = str(kept_meta.get("sha256") or "")
            if actual_sha != expected_sha:
                raise ValueError(f"checksum mismatch for {summary_path.name}")
            rounds.append({
                "run_id": summary_doc.get("run_id"),
                "summary_path": f"runs/{summary_path.name}",
                "kept_path": kept_rel,
                "sha256": actual_sha,
                "items": kept_meta.get("items"),
                "complete": (kept_meta.get("reconciliation") or {}).get("complete"),
            })
    historical: dict[str, Any] = {}
    orig_path = report_dir / "last-kept.jsonl"
    if orig_path.exists():
        raw_orig = orig_path.read_bytes()
        historical["last-kept.jsonl"] = {
            "exists": True,
            "bytes": len(raw_orig),
            "sha256": hashlib.sha256(raw_orig).hexdigest(),
            "rows": len(raw_orig.splitlines()),
        }
    else:
        historical["last-kept.jsonl"] = {"exists": False}
    return {
        "latest_run_id": latest_ptr.get("run_id"),
        "latest_sha256": hashlib.sha256(latest_bytes).hexdigest(),
        "rounds": rounds,
        "historical": historical,
    }


def prune_sweep_logs(report_dir: Path, retention_days: float) -> None:
    """Expire daily logs only after their pending recovery dependencies are settled.

    Recovery reads both `id` and `continued_from`, including unknown-prefix rows.
    Keep that same evidence while a pending record exists, even when a complete
    continuation has been booked. Unreadable/unbound pending means no log can be
    proven unrelated. Immutable `runs/` pairs and `last-kept.jsonl` always stay.
    Called under the apply sweep lock, after recovery and durable publication.
    """
    pending_ids: set[str] = set()
    try:
        pending_dir = report_dir / "pending"
        pending_files = [report_dir / "release-pending.json"]
        if os.path.lexists(pending_dir):
            if pending_dir.is_symlink() or not pending_dir.is_dir():
                return
            pending_files.extend(pending_dir.glob("*.json"))
        for pending in pending_files:
            try:
                info = pending.lstat()
            except FileNotFoundError:
                continue
            if not stat.S_ISREG(info.st_mode):
                return
            record = json.loads(pending.read_text(encoding="utf-8"))
            release_id = record.get("id") if isinstance(record, dict) else None
            if not isinstance(release_id, str) or not release_id.strip():
                return
            pending_ids.add(release_id)
    except (OSError, ValueError):
        return  # Evidence of an unresolved release must outlive a failed read.

    cutoff = time.time() - retention_days * 86400.0
    for old in report_dir.glob("[0-9]*.jsonl"):
        try:
            info = old.lstat()
            if not stat.S_ISREG(info.st_mode) or info.st_mtime >= cutoff:
                continue
            if pending_ids:
                rows = [json.loads(line) for line in old.read_text(encoding="utf-8").splitlines()]
                if any(
                    not isinstance(row, dict)
                    or any(row.get(field) in pending_ids for field in ("id", "continued_from"))
                    for row in rows
                ):
                    continue
            old.unlink(missing_ok=True)
        except (OSError, ValueError, TypeError):
            continue  # Torn or unreadable evidence is not proven unrelated.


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
        try:
            sweep = Sweep(
                request["settings"],
                repo_root=Path(request["repo_root"]),
                run_root=Path(request["run_scratch_root"]),
                state_file=Path(request["state_file"]),
                status_file=Path(request["status_file"]),
                pressure=pressure,
                pressured_places=request.get("pressured_places") or (),
                apply=args.apply,
                report_dir=report_dir,
                write_kept_list=args.write_kept_list,
                listing_seconds=args.listing_seconds,
            )
            if args.apply:
                prev_sigterm = signal.signal(signal.SIGTERM, _on_sigterm)
            report = sweep.run()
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
                # Never overwrite the last valid atomic publication pointer `last-report.json`.
                with contextlib.suppress(OSError):
                    Sweep._atomic_write_bytes(
                        report_dir / "last-error-report.json",
                        (json.dumps(report, indent=2, sort_keys=True) + "\n").encode("utf-8"),
                    )
            print(json.dumps(report), file=sys.stderr)
            return 1
        if sweep._write_failed or sweep._audit_failed:
            report["write_failed"] = True
            if sweep._audit_failed:
                report["audit_failed"] = True
            # Never overwrite the last valid atomic pointer on a partial publication or audit failure.
            if args.apply and report_dir is not None:
                with contextlib.suppress(OSError):
                    Sweep._atomic_write_bytes(
                        report_dir / "last-error-report.json",
                        (json.dumps(report, indent=2, sort_keys=True) + "\n").encode("utf-8"),
                    )
            print(json.dumps(report, sort_keys=True), file=sys.stderr)
            return 1
        if args.apply and report_dir is not None:
            prune_sweep_logs(report_dir, request["settings"]["log_retention_days"])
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
