#!/usr/bin/env python3
"""Reclaim the scratch space finished workers leave behind.

Every launch already gets `worker-runtime/scratch/<run id>` as its
ORCH_SCRATCH_DIR, but nothing removed those directories when the run ended, and
workers also copy whole checkouts to literal `/tmp/<name>` paths. Worktree
housekeeping owns registered worktrees only, so neither had an owner.

One sweep covers both places, configured by `worker_scratch_cleanup`. It walks
hundreds of thousands of files, far longer than a supervisor cycle may block, so
it runs as a child process: this file is both the module the supervisor calls
and the program it starts. By hand, without --apply, it only lists:

    ORCH_STATUS_ROOT=<canonical checkout> python3 .orchestrator/scratch_cleanup.py
"""
from __future__ import annotations

import argparse
import fcntl
import fnmatch
import getpass
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import time
from collections.abc import Iterable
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
from runtime_state import ACTIVE_WORKER_STATUSES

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
        # Unsaved git work and paths named in the board or runtime state.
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
    try:
        started = parse_utc_timestamp(record.get("last_started_at"))
        interval = max(60.0, settings["interval_seconds"])
        if started is not None and (datetime.now(UTC) - started).total_seconds() < interval:
            return changed
        record["last_started_at"] = utc_now()
        _start_sweep(config, settings)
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
        if report.get("removed") or report.get("errors"):
            event = {
                "type": "worker_scratch_cleanup",
                "message": (
                    f"Reclaimed {report.get('removed')} leftover scratch entries, "
                    f"{int(report.get('bytes') or 0) / (1024 ** 3):.1f} GB"
                ),
                **{key: report.get(key) for key in ("removed", "bytes", "kept", "errors", "truncated")},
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


def _start_sweep(config: dict[str, Any], settings: dict[str, Any]) -> None:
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


class Sweep:
    def __init__(
        self,
        settings: dict[str, Any],
        *,
        repo_root: Path,
        run_root: Path,
        state: dict[str, Any],
        documents: Iterable[str] = (),
        apply: bool = False,
        proc: Path = Path("/proc"),
        report_dir: Path | None = None,
    ) -> None:
        self.settings = settings
        self._configured_root = Path(settings["root"])
        self.root = self._configured_root.resolve()
        self.run_root = run_root.resolve()
        self.repo_root = repo_root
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
        self.mentioned = {name for text in documents for name in self._names(text)}
        self.active_runs = {
            str(run_id)
            for run_id, worker in (state.get("workers") or {}).items()
            if isinstance(worker, dict)
            and str(worker.get("status") or "").strip().lower() in ACTIVE_WORKER_STATUSES
        }
        self._busy: tuple[float, set[str]] = (float("-inf"), set())
        self.entries: list[dict[str, Any]] = []
        self.kept: dict[str, int] = {}
        self.errors: list[str] = []
        self.removed = 0
        self.bytes = 0
        self.truncated = False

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

    def busy(self, *, refresh: bool = False) -> set[str]:
        """Entries a live process refers to, at most 30s old unless refreshed."""
        taken, names = self._busy
        if not refresh and time.monotonic() - taken < 30.0:
            return names
        names = set()
        own = str(os.getpid())
        for process in self.proc.iterdir():
            if not process.name.isdigit() or process.name == own:
                continue
            texts: list[str] = []
            for name in ("cmdline", "environ"):
                try:
                    texts.append((process / name).read_bytes().decode("utf-8", "replace"))
                except OSError:
                    pass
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
        names |= self._registered_worktrees()
        self._busy = (time.monotonic(), names)
        return names

    def _registered_worktrees(self) -> set[str]:
        result = subprocess.run(
            ["git", "-C", str(self.repo_root), "worktree", "list", "--porcelain"],
            capture_output=True, text=True, check=False, timeout=60,
        )
        if result.returncode != 0:
            # Without the list a live worktree looks like litter. Stop.
            raise RuntimeError(f"cannot list worktrees: {result.stderr.strip()[:160]}")
        names: set[str] = set()
        for line in result.stdout.splitlines():
            if not line.startswith("worktree "):
                continue
            worktree_path = line.removeprefix("worktree ")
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
        pending = [(path, 0)]
        while pending and newest <= cutoff:
            directory, depth = pending.pop()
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
                if child.name == ".git" and depth < 4:
                    repos.append(Path(child.path))
                if stat.S_ISDIR(child_info.st_mode):
                    pending.append((Path(child.path), depth + 1))
        return newest, size, repos, False

    def linked_worktree(self, git_entry: Path, entry: Path) -> bool:
        """True when removing `entry` would break a worktree link that leaves it."""
        def outside(target: Path) -> bool:
            resolved = target.resolve(strict=False)
            return resolved.exists() and resolved != entry and entry not in resolved.parents

        try:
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

    @staticmethod
    def unsaved_git(checkout: Path) -> bool:
        """Work that exists nowhere else, or a repository that cannot tell us."""
        for args in (
            ["status", "--porcelain"],
            ["log", "--oneline", "-1", "HEAD", "--branches", "--not", "--remotes"],
        ):
            try:
                result = subprocess.run(
                    ["git", "--no-optional-locks", "-C", str(checkout), *args],
                    capture_output=True, text=True, errors="replace", check=False, timeout=120,
                )
            except (OSError, subprocess.SubprocessError):
                return True
            if result.returncode != 0 or result.stdout.strip():
                return True
        return False

    # -- decisions

    def keep(self, reason: str) -> None:
        self.kept[reason] = self.kept.get(reason, 0) + 1

    def consider(self, path: Path, name: str) -> None:
        """Remove `path` when nothing needs it. `name` is its "<place>/<entry>"."""
        now = time.time()
        if name in self.busy():
            return self.keep("in_use")
        cutoff = now - self.settings["idle_hours"] * 3600.0
        newest, size, repos, mounted = self.inspect(path, cutoff)
        if newest > cutoff:
            return self.keep("recent")
        if mounted:
            return self.keep("mount")
        if any(self.linked_worktree(repo, path) for repo in repos):
            return self.keep("git_worktree")
        if newest > now - self.settings["protected_idle_hours"] * 3600.0:
            if name in self.mentioned:
                return self.keep("mentioned")
            if any(self.unsaved_git(repo.parent) for repo in repos):
                return self.keep("unsaved_git")
        if name in self.busy(refresh=True):
            return self.keep("in_use")
        if self.apply:
            self._remove(path)
            if os.path.lexists(path):
                self.errors.append(f"{name}: not fully removed")
                return self.keep("failed")
        self.removed += 1
        self.bytes += size
        entry = {"name": name, "bytes": size, "idle_hours": round((now - newest) / 3600, 1)}
        self.entries.append(entry)
        self._append_log(entry)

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
        try:
            self.consider(path, name)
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
        return [(place, path) for _mtime, place, path in sorted(found)]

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
                if name in self.active_runs:
                    self.keep("active_run")
                else:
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
            "bytes": self.bytes,
            "kept": self.kept,
            "truncated": self.truncated,
            "error_count": len(self.errors),
            "errors": self.errors[:10],
        }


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
    if report_dir:
        report_dir.mkdir(parents=True, exist_ok=True)
        lock = (report_dir / "sweep.lock").open("w")
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return 0  # The previous sweep is still going.
    os.nice(10)
    sweep: Sweep | None = None
    try:
        # An unreadable state would hide which runs are alive, so it is fatal.
        documents = [Path(request[key]).read_text(encoding="utf-8") for key in ("state_file", "status_file")]
        sweep = Sweep(
            request["settings"],
            repo_root=Path(request["repo_root"]),
            run_root=Path(request["run_scratch_root"]),
            state=json.loads(documents[0]),
            documents=documents,
            apply=args.apply,
            report_dir=report_dir,
        )
        report = sweep.run()
    except Exception as exc:
        error_text = f"{type(exc).__name__}: {exc}"[:240]
        if sweep is not None:
            errors = [error_text, *sweep.errors]
            report = {
                "finished_at": utc_now(),
                "applied": args.apply,
                "removed": sweep.removed,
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


if __name__ == "__main__":
    raise SystemExit(main())
