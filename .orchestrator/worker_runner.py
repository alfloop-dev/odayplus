#!/usr/bin/env python3
from __future__ import annotations

import argparse
import json
import os
import signal
import subprocess
import sys
import tempfile
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Any


def utc_now() -> str:
    return datetime.now(UTC).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def write_json(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    serialized = json.dumps(payload, indent=2, ensure_ascii=False) + "\n"
    with tempfile.NamedTemporaryFile("w", encoding="utf-8", dir=path.parent, delete=False) as handle:
        handle.write(serialized)
        handle.flush()
        os.fsync(handle.fileno())
        temp_path = Path(handle.name)
    os.replace(temp_path, path)


def normalize_command(raw: list[str]) -> list[str]:
    if raw and raw[0] == "--":
        raw = raw[1:]
    return raw


# Storage counters only.  cpu_ticks, rchar and wchar keep moving for a process
# that is merely blocked with a live network session, so they cannot be used to
# tell "waiting on the model" apart from "hung forever".
DISK_ACTIVITY_KEYS = ("read_bytes", "write_bytes")


def process_tree_activity(root_pid: int | None) -> dict[str, int]:
    """Return monotonic CPU/I/O counters for a Linux process tree.

    The runner heartbeat proves only that the wrapper is alive.  Sampling the
    child tree lets the supervisor distinguish a quiet-but-working CLI from a
    process that is genuinely making no progress.  Every read is best-effort:
    processes may exit between /proc reads and non-Linux hosts simply report
    no counters.
    """

    if not root_pid:
        return {}
    pending = [int(root_pid)]
    seen: set[int] = set()
    totals = {
        "processes": 0,
        "cpu_ticks": 0,
        "rchar": 0,
        "wchar": 0,
        "read_bytes": 0,
        "write_bytes": 0,
    }
    while pending:
        pid = pending.pop()
        if pid in seen:
            continue
        seen.add(pid)
        proc_root = Path(f"/proc/{pid}")
        try:
            stat_text = (proc_root / "stat").read_text(encoding="utf-8")
            # comm is parenthesized and may contain spaces, so fields after the
            # final ')' are safer than a plain split of the complete record.
            stat_fields = stat_text.rsplit(")", 1)[1].strip().split()
            totals["cpu_ticks"] += int(stat_fields[11]) + int(stat_fields[12])
            totals["processes"] += 1
        except (OSError, IndexError, ValueError):
            continue
        try:
            # Linux records children under the thread that spawned them. Only
            # enqueue child PIDs: the process counters already cover its threads.
            for thread in (proc_root / "task").iterdir():
                try:
                    children = (thread / "children").read_text(encoding="utf-8")
                    pending.extend(int(value) for value in children.split())
                except (OSError, ValueError):
                    continue  # One thread can exit while its siblings remain.
        except OSError:
            pass
        try:
            for line in (proc_root / "io").read_text(encoding="utf-8").splitlines():
                key, separator, raw_value = line.partition(":")
                if separator and key in totals:
                    totals[key] += int(raw_value.strip())
        except (OSError, ValueError):
            pass
    return totals if totals["processes"] else {}


# Workers and the supervisor share one host and one cgroup, so a test run at equal
# priority can keep the supervisor off the CPU for minutes.
DEFAULT_RUNNER_NICE = 10


def lower_cpu_priority() -> dict[str, Any]:
    """Apply ``worker_runtime.runner_nice`` to this process before it launches the CLI.

    Every process the worker starts inherits the value; the supervisor, which is
    the parent, is untouched.  0 changes nothing, and a priority that is already
    lower is kept.  Nothing here may stop the worker from starting, so problems
    are only reported: the result is published in the runner status file.
    """

    requested = DEFAULT_RUNNER_NICE
    problems: list[str] = []
    try:
        from common import load_config

        runtime = load_config().get("worker_runtime") or {}
        requested = int(runtime.get("runner_nice", DEFAULT_RUNNER_NICE))
    except Exception as exc:  # noqa: BLE001 - an unreadable config must not stop the worker
        problems.append(f"config unavailable, using {DEFAULT_RUNNER_NICE}: {type(exc).__name__}: {exc}")
    applied: int | None = None
    try:
        applied = os.getpriority(os.PRIO_PROCESS, 0)
        if requested > applied:
            os.setpriority(os.PRIO_PROCESS, 0, requested)
            applied = os.getpriority(os.PRIO_PROCESS, 0)
    except OSError as exc:
        problems.append(f"nice {requested} not applied: {type(exc).__name__}: {exc}")
    if problems:
        # Keep the exception text out of the worker log: the supervisor scans it
        # to classify provider failures.
        print("worker_runner: CPU priority notice, see cpu_priority in the runner status file", file=sys.stderr)
    return {"requested_nice": requested, "nice": applied, "message": "; ".join(problems) or None}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Run an auto-worker command with heartbeat and terminal markers.")
    parser.add_argument("--run-id", required=True)
    parser.add_argument("--heartbeat-path", required=True)
    parser.add_argument("--status-path", required=True)
    parser.add_argument("--heartbeat-interval-seconds", type=float, default=15.0)
    parser.add_argument("command", nargs=argparse.REMAINDER)
    args = parser.parse_args(argv)

    command = normalize_command(list(args.command))
    if not command:
        print("worker_runner: missing command after --", file=sys.stderr)
        return 2

    heartbeat_path = Path(args.heartbeat_path)
    status_path = Path(args.status_path)
    interval = max(1.0, float(args.heartbeat_interval_seconds or 15.0))
    started_at = utc_now()
    child: subprocess.Popen[str] | None = None
    terminating_signal: int | None = None
    last_activity_sample: dict[str, int] = {}
    last_disk_sample: dict[str, int] = {}

    status: dict[str, Any] = {
        "run_id": args.run_id,
        "status": "starting",
        "pid": os.getpid(),
        "child_pid": None,
        "command": command,
        "started_at": started_at,
        "last_heartbeat_at": started_at,
        "last_process_activity_at": started_at,
        "last_disk_activity_at": started_at,
        "process_activity": {},
        "finished_at": None,
        "exit_code": None,
        "signal": None,
        "cpu_priority": lower_cpu_priority(),
    }

    def publish(next_status: str) -> None:
        nonlocal last_activity_sample, last_disk_sample
        now = utc_now()
        activity_sample = process_tree_activity(child.pid if child is not None else None)
        if activity_sample and activity_sample != last_activity_sample:
            status["last_process_activity_at"] = now
            last_activity_sample = activity_sample
        # A CLI that is blocked forever -- waiting on a shell command that never
        # returns, say -- still burns a little CPU and keeps its sockets warm, so
        # the counters above keep moving and the stall timer never fires.  Storage
        # I/O is the one signal such a process stops producing entirely, so track
        # it separately for the supervisor's much longer hard-inactivity timeout.
        disk_sample = {key: activity_sample[key] for key in DISK_ACTIVITY_KEYS if key in activity_sample}
        if disk_sample and disk_sample != last_disk_sample:
            status["last_disk_activity_at"] = now
            last_disk_sample = disk_sample
        status["process_activity"] = activity_sample
        status["status"] = next_status
        status["last_heartbeat_at"] = now
        write_json(heartbeat_path, {
            "run_id": args.run_id,
            "status": next_status,
            "pid": os.getpid(),
            "child_pid": status.get("child_pid"),
            "updated_at": now,
            "last_process_activity_at": status.get("last_process_activity_at"),
            "last_disk_activity_at": status.get("last_disk_activity_at"),
            "process_activity": activity_sample,
        })
        write_json(status_path, status)

    def forward_signal(signum: int, _frame: Any) -> None:
        nonlocal terminating_signal
        terminating_signal = signum
        status["signal"] = signum
        if child is not None and child.poll() is None:
            try:
                child.send_signal(signum)
            except OSError:
                pass

    signal.signal(signal.SIGTERM, forward_signal)
    signal.signal(signal.SIGINT, forward_signal)

    try:
        publish("starting")
        start_monotonic = time.monotonic()
        child = subprocess.Popen(command, text=True)
        status["child_pid"] = child.pid
        publish("running")
        next_heartbeat = time.monotonic() + interval
        while True:
            exit_code = child.poll()
            if exit_code is not None:
                status["exit_code"] = exit_code
                status["duration_seconds"] = round(time.monotonic() - start_monotonic, 3)
                status["finished_at"] = utc_now()
                publish("completed" if exit_code == 0 else "failed")
                if exit_code < 0:
                    return 128 + abs(exit_code)
                return exit_code
            if time.monotonic() >= next_heartbeat:
                publish("running")
                next_heartbeat = time.monotonic() + interval
            time.sleep(min(1.0, interval))
    except BaseException as exc:
        status["status"] = "failed"
        status["finished_at"] = utc_now()
        status["error"] = f"{type(exc).__name__}: {exc}"
        if terminating_signal is not None:
            status["signal"] = terminating_signal
        try:
            write_json(status_path, status)
        except OSError:
            pass
        raise


if __name__ == "__main__":
    raise SystemExit(main())
