#!/usr/bin/env python3
from __future__ import annotations

import argparse
import contextlib
import fcntl
import os
import subprocess
import sys
import time
import uuid
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

THIS_DIR = Path(__file__).resolve().parent
ROOT = THIS_DIR.parent
if str(THIS_DIR) not in sys.path:
    sys.path.insert(0, str(THIS_DIR))

from common import (
    RUNTIME_SELECTION_ENV_VAR,
    append_jsonl,
    authoritative_status_root,
    config_path,
    finished_commands_mark,
    isoformat_utc,
    load_config,
    load_config_for_status_root,
    load_json,
    parse_utc_timestamp,
    pid_is_supervisor_process,
    process_started,
    runtime_selection_refusal,
    supervisor_lock_path,
    supervisor_pid_path,
    terminate_supervisor_processes,
    utc_now,
    write_activity_log,
    write_json,
)
from runtime_state import (
    ACTIVE_WORKER_STATUSES,
    current_boot_id,
    is_proven_supervisor_record_of,
    is_supervisor_record_of,
    loop_position,
    runtime_state_transaction_lock,
    save_runtime_state,
    supervisor_process_record,
)


def resolve_repo_path(value: str | Path | None, default: str) -> Path:
    raw = Path(str(value or default))
    if not raw.is_absolute():
        raw = ROOT / raw
    return raw


def longest_command_seconds(config: dict[str, Any]) -> float:
    """The longest that one command of a supervisor loop may take before it is ended.

    The defaults are those of the places that run them. The first one stands for
    the limits that are not configurable, of which none is longer.
    """
    limits = [120.0]
    for section, key, default in (
        ("supervisor", "external_command_timeout_seconds", 30),
        ("worker_worktrees", "git_network_timeout_seconds", 30),
        ("auto_commit_archive", "script_timeout_seconds", 180),
    ):
        values = config.get(section)
        limits.append(float((values if isinstance(values, dict) else {}).get(key, default)))
    return max(limits)


def watchdog_settings(config: dict[str, Any]) -> dict[str, Any]:
    supervisor_settings = config.get("supervisor", {}) if isinstance(config.get("supervisor"), dict) else {}
    settings = dict(config.get("watchdog", {}) if isinstance(config.get("watchdog"), dict) else {})
    settings.setdefault("enabled", True)
    settings.setdefault("heartbeat_stale_seconds", max(900, int(float(supervisor_settings.get("stall_after_seconds", 300))) * 3))
    # A loop stamps its heartbeat when it starts, ends and has finished a stage. In
    # between it is under way while the commands it runs keep finishing, one of
    # which may take up to its own limit.
    settings.setdefault("loop_stall_seconds", longest_command_seconds(config) + 60)
    settings.setdefault("max_loop_seconds", 3600)
    settings.setdefault("state_file", ".orchestrator/watchdog-state.json")
    settings.setdefault("metrics_file", ".orchestrator/metrics/supervisor-watchdog.jsonl")
    settings.setdefault("restart_budget_window_seconds", 900)
    settings.setdefault("max_restarts_per_window", 2)
    settings.setdefault("max_restarts_per_hour", 4)
    settings.setdefault("backoff_schedule_seconds", [30, 120, 300, 900])
    settings.setdefault("circuit_cooldown_seconds", 1800)
    settings.setdefault("safe_mode_seconds", 120)
    settings.setdefault("min_disk_free_gb", 2.0)
    settings.setdefault("max_disk_used_percent", 95.0)
    settings.setdefault("min_memory_available_mb", 512)
    settings.setdefault("max_load_1m", max(4.0, float(os.cpu_count() or 1) * 4.0))
    settings.setdefault("max_active_workers", 12)
    settings.setdefault("supervisor_command", ["python3", "-u", ".orchestrator/supervisor.py", "--verbose"])
    return settings


def supervisor_lock_held(config: dict[str, Any]) -> bool:
    """Return True if a live supervisor holds the singleton flock.

    This is the authoritative liveness signal: supervisor.py holds an exclusive
    fcntl.flock on supervisor.lock for its whole lifetime and the kernel releases
    it on death. Unlike supervisor.pid (which atexit clear_supervisor_pid unlinks,
    so it is legitimately absent during every clean-restart seam), the flock never
    spuriously reads as "missing" while a supervisor is alive. We probe by trying a
    NON-BLOCKING exclusive lock: failure means someone else holds it (alive);
    success means nobody holds it, so we release immediately and report dead.
    """
    path = supervisor_lock_path(config)
    if not path.exists():
        return False
    try:
        handle = open(path, "a+", encoding="utf-8")
    except OSError:
        # Cannot open the lock file; fall back to "not held" so the pid-based
        # signal decides rather than masking a genuinely dead supervisor.
        return False
    try:
        try:
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            return True
        # We acquired it -> nobody held it. Release so we never starve a relaunch.
        fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
        return False
    finally:
        handle.close()


def watchdog_state_path(config: dict[str, Any], settings: dict[str, Any] | None = None) -> Path:
    settings = settings or watchdog_settings(config)
    return resolve_repo_path(settings.get("state_file"), ".orchestrator/watchdog-state.json")


def watchdog_metrics_path(config: dict[str, Any], settings: dict[str, Any] | None = None) -> Path:
    settings = settings or watchdog_settings(config)
    return resolve_repo_path(settings.get("metrics_file"), ".orchestrator/metrics/supervisor-watchdog.jsonl")


def read_pid_file(path: Path) -> int | None:
    try:
        value = path.read_text(encoding="utf-8").strip()
    except OSError:
        return None
    try:
        return int(value)
    except ValueError:
        return None


def supervisor_repo_root(config: dict[str, Any]) -> Path:
    return config_path(config, "state_file").parents[1]


def supervisor_pid_is_live(config: dict[str, Any], pid: int | None) -> bool:
    """Return True only when `pid` is this repo's supervisor, not just some process."""
    return pid_is_supervisor_process(pid, supervisor_repo_root(config))


def lock_holder_pid(config: dict[str, Any]) -> int | None:
    """The process that holds the singleton lock, or None if nobody does or it cannot be told.

    The holder writes its pid into the lock file, and the kernel confirms that
    this pid still holds the lock on that very file: an inode number alone can
    also belong to a file on another device.
    """
    path = supervisor_lock_path(config)
    pid = read_pid_file(path)
    if pid is None:
        return None
    try:
        lock_file = path.stat()
        locks = Path("/proc/locks").read_text(encoding="utf-8").splitlines()
    except OSError:
        return None
    device = lock_file.st_dev
    held = ["FLOCK", "ADVISORY", "WRITE", str(pid), f"{os.major(device):02x}:{os.minor(device):02x}:{lock_file.st_ino}"]
    # A process that only waits for the lock has "->" before the kind of its lock.
    return pid if any(line.split()[1:6] == held for line in locks) else None


def lock_holder(config: dict[str, Any]) -> tuple[int, int] | None:
    """The pid of the lock's holder and when it started, which together name one process, or None."""
    pid = lock_holder_pid(config)
    started = process_started(pid) if pid is not None else None
    # It must still hold the lock, or the time may be that of whoever got its pid.
    return (pid, started) if pid is not None and started is not None and lock_holder_pid(config) == pid else None


def stop_live_supervisor(
    config: dict[str, Any], judged: tuple[int, int] | None, lock_release_seconds: float = 2.0,
) -> tuple[dict[int, bool], bool]:
    """Stop the supervisor ``judged``, if it holds the singleton lock, so a replacement can take it.

    Only that one is signalled: whoever took the lock since it was judged has
    not been, whatever its pid. It runs in the runtime directory it was started
    from, not in the root whose state it serves, while the script of another
    service that works in that root may be called ``supervisor.py`` as well.

    A supervisor that is alive but no longer heartbeating still holds the
    singleton flock, so a freshly started one exits immediately and the stuck one
    keeps running.  Returns ``({pid: stopped}, lock_free)``; the caller must not
    start a replacement unless every signalled pid stopped and the lock is free.
    """
    stopped: dict[int, bool] = {}
    if judged is not None and lock_holder(config) == judged:
        pid, started = judged
        # A holder that is gone by now has no directory and is not signalled.
        with contextlib.suppress(OSError):
            stopped = terminate_supervisor_processes(Path(os.readlink(f"/proc/{pid}/cwd")), only={pid: started})
    deadline = time.time() + lock_release_seconds
    while supervisor_lock_held(config) and time.time() < deadline:
        time.sleep(0.1)
    return stopped, not supervisor_lock_held(config)


def active_worker_count(runtime_state: dict[str, Any]) -> int:
    workers = runtime_state.get("workers", {}) if isinstance(runtime_state.get("workers"), dict) else {}
    return sum(1 for worker in workers.values() if str(worker.get("status") or "") in ACTIVE_WORKER_STATUSES)


def load_watchdog_state(config: dict[str, Any], settings: dict[str, Any] | None = None) -> dict[str, Any]:
    path = watchdog_state_path(config, settings)
    raw = load_json(path, default={})
    state = raw if isinstance(raw, dict) else {}
    state.setdefault("version", 1)
    state.setdefault("updated_at", None)
    state.setdefault("restart_attempts", [])
    state.setdefault("circuit", {"open": False, "reason": None, "opened_at": None, "until": None})
    state.setdefault("last_decision", None)
    return state


def save_watchdog_state(config: dict[str, Any], state: dict[str, Any], settings: dict[str, Any] | None = None) -> None:
    state["version"] = 1
    state["updated_at"] = utc_now()
    write_json(watchdog_state_path(config, settings), state)


def append_watchdog_metric(config: dict[str, Any], payload: dict[str, Any], settings: dict[str, Any] | None = None) -> None:
    event = {
        "version": 1,
        "event_id": f"watchdog-{int(time.time() * 1000)}-{os.getpid()}",
        "at": utc_now(),
        **payload,
    }
    append_jsonl(watchdog_metrics_path(config, settings), event)


def load_runtime_state_file(config: dict[str, Any]) -> tuple[dict[str, Any], str | None]:
    path = config_path(config, "state_file")
    try:
        raw = load_json(path, default={})
    except Exception as exc:  # noqa: BLE001 - watchdog must report state I/O failures without crashing.
        return {}, f"{type(exc).__name__}: {exc}"
    return raw if isinstance(raw, dict) else {}, None


def resource_snapshot(config: dict[str, Any], runtime_state: dict[str, Any], settings: dict[str, Any]) -> dict[str, Any]:
    state_path = config_path(config, "state_file")
    usage = os.statvfs(str(ROOT))
    disk_free_gb = (usage.f_bavail * usage.f_frsize) / (1024 ** 3)
    disk_total_gb = (usage.f_blocks * usage.f_frsize) / (1024 ** 3)
    disk_used_percent = 0.0 if disk_total_gb <= 0 else 100.0 * (1.0 - disk_free_gb / disk_total_gb)
    memory_available_mb = None
    try:
        for line in Path("/proc/meminfo").read_text(encoding="utf-8").splitlines():
            if line.startswith("MemAvailable:"):
                memory_available_mb = int(line.split()[1]) / 1024
                break
    except OSError:
        memory_available_mb = None
    try:
        load_1m = float(os.getloadavg()[0])
    except OSError:
        load_1m = 0.0
    return {
        "disk_free_gb": round(disk_free_gb, 3),
        "disk_used_percent": round(disk_used_percent, 2),
        "memory_available_mb": round(memory_available_mb, 1) if memory_available_mb is not None else None,
        "load_1m": round(load_1m, 2),
        "active_worker_count": active_worker_count(runtime_state),
        "state_parent_writable": os.access(state_path.parent, os.W_OK),
    }


def resource_pressure_reasons(snapshot: dict[str, Any], settings: dict[str, Any], state_error: str | None = None) -> list[str]:
    reasons: list[str] = []
    if state_error:
        reasons.append("state_read_failed")
    if not snapshot.get("state_parent_writable"):
        reasons.append("state_parent_not_writable")
    if float(snapshot.get("disk_free_gb") or 0) < float(settings.get("min_disk_free_gb")):
        reasons.append("disk_free_below_threshold")
    if float(snapshot.get("disk_used_percent") or 0) > float(settings.get("max_disk_used_percent")):
        reasons.append("disk_used_above_threshold")
    memory_available = snapshot.get("memory_available_mb")
    if memory_available is not None and float(memory_available) < float(settings.get("min_memory_available_mb")):
        reasons.append("memory_available_below_threshold")
    if float(snapshot.get("load_1m") or 0) > float(settings.get("max_load_1m")):
        reasons.append("load_above_threshold")
    if int(snapshot.get("active_worker_count") or 0) > int(settings.get("max_active_workers")):
        reasons.append("active_worker_count_above_threshold")
    return reasons


def trim_restart_attempts(attempts: list[dict[str, Any]], now: datetime, max_age_seconds: int = 86400) -> list[dict[str, Any]]:
    cutoff = now - timedelta(seconds=max_age_seconds)
    kept: list[dict[str, Any]] = []
    for attempt in attempts:
        at = parse_utc_timestamp(str(attempt.get("at") or ""))
        if at is not None and at >= cutoff:
            kept.append(attempt)
    return kept


def attempts_that_started(attempts: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """The attempts that count as restarts.

    One that could not stop the old supervisor started none: it must not keep a
    supervisor that is gone later from starting. Older versions record no
    ``new_pid`` at all, and those count.
    """
    return [attempt for attempt in attempts if attempt.get("new_pid", "unrecorded") is not None]


def restart_attempt_counts(attempts: list[dict[str, Any]], now: datetime, settings: dict[str, Any]) -> dict[str, int]:
    window_seconds = int(settings.get("restart_budget_window_seconds"))
    in_window = 0
    in_hour = 0
    for attempt in attempts_that_started(attempts):
        at = parse_utc_timestamp(str(attempt.get("at") or ""))
        if at is None:
            continue
        age = (now - at).total_seconds()
        if 0 <= age <= window_seconds:
            in_window += 1
        if 0 <= age <= 3600:
            in_hour += 1
    return {"window": in_window, "hour": in_hour}


def exhausted_budget_reason(attempts: list[dict[str, Any]], now: datetime, settings: dict[str, Any]) -> str | None:
    counts = restart_attempt_counts(attempts, now, settings)
    if counts["window"] >= int(settings.get("max_restarts_per_window")):
        return "restart_budget_window_exhausted"
    if counts["hour"] >= int(settings.get("max_restarts_per_hour")):
        return "restart_budget_hour_exhausted"
    return None


def budget_suppression_reason(watchdog_state: dict[str, Any], now: datetime, settings: dict[str, Any]) -> str | None:
    circuit = watchdog_state.setdefault("circuit", {"open": False, "reason": None, "opened_at": None, "until": None})
    until = parse_utc_timestamp(str(circuit.get("until") or ""))
    if circuit.get("open") and until is not None and now < until:
        return "watchdog_circuit_open"
    if circuit.get("open") and (until is None or now >= until):
        circuit["open"] = False
        circuit["closed_at"] = isoformat_utc(now)

    attempts = watchdog_state.setdefault("restart_attempts", [])
    exhausted = exhausted_budget_reason(attempts, now, settings)
    if exhausted:
        return exhausted
    started = attempts_that_started(attempts)
    if started:
        counts = restart_attempt_counts(started, now, settings)
        last_at = parse_utc_timestamp(str(started[-1].get("at") or ""))
        if last_at is not None:
            schedule = [int(value) for value in settings.get("backoff_schedule_seconds", [])]
            if schedule:
                backoff = schedule[min(len(schedule) - 1, max(0, counts["window"] - 1))]
                if now < last_at + timedelta(seconds=backoff):
                    return "restart_backoff_active"
    return None


def circuit_cooling_down(watchdog_state: dict[str, Any], now: datetime) -> bool:
    """Whether a circuit that something else than resource pressure opened has not run out yet."""
    circuit = watchdog_state["circuit"]
    until = parse_utc_timestamp(str(circuit.get("until") or ""))
    return (
        bool(circuit.get("open"))
        and not str(circuit.get("reason") or "").startswith("resource_pressure:")
        and until is not None
        and now < until
    )


def early_close_cleared_pressure_circuit(watchdog_state: dict[str, Any], now: datetime) -> None:
    """Close a circuit that resource pressure opened, once a probe has found that pressure gone."""
    circuit = watchdog_state["circuit"]
    if circuit.get("open") and str(circuit.get("reason") or "").startswith("resource_pressure:"):
        circuit["open"] = False
        circuit["closed_at"] = isoformat_utc(now)


def open_circuit(watchdog_state: dict[str, Any], now: datetime, reason: str, settings: dict[str, Any]) -> None:
    cooldown = int(settings.get("circuit_cooldown_seconds"))
    watchdog_state["circuit"] = {
        "open": True,
        "reason": reason,
        "opened_at": isoformat_utc(now),
        "until": isoformat_utc(now + timedelta(seconds=max(60, cooldown))),
    }


def heartbeat_age_seconds(runtime_state: dict[str, Any], now: datetime) -> float | None:
    supervisor_state = runtime_state.get("supervisor", {}) if isinstance(runtime_state.get("supervisor"), dict) else {}
    heartbeat = parse_utc_timestamp(str(supervisor_state.get("last_heartbeat_at") or ""))
    if heartbeat is None:
        return None
    return max(0.0, (now - heartbeat).total_seconds())


def unfinished_loop_age_seconds(runtime_state: dict[str, Any], now: datetime) -> float | None:
    """How long the loop that the supervisor is in has run, or None if it is in none.

    The heartbeat says how fresh its progress is, this only how long it takes. A
    loop is over once its own number is recorded as finished. A version that does
    not number its loops is judged by its heartbeat alone.
    """
    supervisor_state = runtime_state.get("supervisor", {}) if isinstance(runtime_state.get("supervisor"), dict) else {}
    if supervisor_state.get("lifecycle") != "running" or supervisor_state.get("last_finished_loop_seq") is None:
        return None
    started_seq, finished_seq = loop_position(supervisor_state)
    started = parse_utc_timestamp(str(supervisor_state.get("last_loop_started_at") or ""))
    if started_seq == finished_seq or started is None:
        return None
    return max(0.0, (now - started).total_seconds())


def evaluate_supervisor_health(runtime_state: dict[str, Any], pid: int | None, alive: bool, now: datetime, settings: dict[str, Any]) -> dict[str, Any]:
    supervisor_state = runtime_state.get("supervisor", {}) if isinstance(runtime_state.get("supervisor"), dict) else {}
    heartbeat_age = heartbeat_age_seconds(runtime_state, now)
    loop_age = unfinished_loop_age_seconds(runtime_state, now)
    stale_after = float(settings.get("heartbeat_stale_seconds"))
    # Liveness is authoritative via the singleton flock (folded into `alive` by the
    # caller as lock_held or pid_is_alive). The pid file is only a hint: it is
    # legitimately gone during clean-restart seams, so a missing pid alone must NOT
    # trigger a restart while the lock is still held. Only treat the supervisor as
    # dead when nothing is alive; then label by whether a pid file remained.
    if not alive:
        return {
            "healthy": False,
            "reason": "missing_pid" if pid is None else "pid_not_alive",
            "heartbeat_age_seconds": heartbeat_age,
        }
    if heartbeat_age is None:
        return {"healthy": False, "reason": "missing_heartbeat", "heartbeat_age_seconds": None}
    if heartbeat_age > stale_after:
        return {
            "healthy": False, "reason": "stale_heartbeat",
            "heartbeat_age_seconds": heartbeat_age, "loop_age_seconds": loop_age,
        }
    if loop_age is not None and loop_age >= float(settings.get("max_loop_seconds")):
        # A fresh heartbeat proves progress, but no loop may go on forever.
        return {
            "healthy": False, "reason": "long_loop",
            "heartbeat_age_seconds": heartbeat_age, "loop_age_seconds": loop_age,
        }
    lifecycle = str(supervisor_state.get("lifecycle") or "")
    if lifecycle == "degraded" and supervisor_state.get("last_loop_error") and heartbeat_age > stale_after / 2:
        return {"healthy": False, "reason": "degraded_loop_error", "heartbeat_age_seconds": heartbeat_age}
    return {
        "healthy": True, "reason": "healthy", "heartbeat_age_seconds": heartbeat_age, "loop_age_seconds": loop_age,
    }


def state_of_holder(runtime_state: dict[str, Any], holder: tuple[int, int] | None, now: datetime) -> dict[str, Any]:
    """The runtime state to judge ``holder`` by.

    What a former supervisor recorded says nothing about one that has taken the
    lock since. Until that records its own heartbeat, it is judged by the time
    it has been running. A state that names no supervisor is taken as it is.
    """
    recorded = runtime_state.get("supervisor")
    if holder is None or not isinstance(recorded, dict) or not recorded.get("pid"):
        return runtime_state
    pid, started = holder
    holder_record = supervisor_process_record(pid, started)
    if is_proven_supervisor_record_of(recorded, holder_record):
        return runtime_state
    running_for = time.clock_gettime(time.CLOCK_BOOTTIME) - started / os.sysconf("SC_CLK_TCK")
    started_at = (now - timedelta(seconds=max(0.0, running_for))).replace(microsecond=0)
    heartbeat = parse_utc_timestamp(str(recorded.get("last_heartbeat_at") or ""))
    # Without a recorded start and boot only the times tell. Both are whole seconds, each rounded on its own.
    if (
        is_supervisor_record_of(recorded, holder_record)
        and heartbeat is not None
        and heartbeat >= started_at - timedelta(seconds=2)
    ):
        return runtime_state
    return {**runtime_state, "supervisor": {"last_heartbeat_at": isoformat_utc(started_at)}}


def observe_loop_progress(
    watchdog_state: dict[str, Any], holder: tuple[int, int] | None, now: datetime,
) -> float | None:
    """Seconds since supervisor ``holder`` was last seen to finish a command, or None if it was not seen to.

    Probes are separate processes, so what the last one saw is kept in the
    watchdog state. What it did before the first of them is no progress.
    """
    pid, started = holder or (None, None)
    mark = finished_commands_mark(pid) if pid is not None else None
    if mark is None:
        watchdog_state["loop_progress"] = None
        return None
    seen = watchdog_state.get("loop_progress")
    boot_id = current_boot_id()
    progressed_at = None
    if (
        isinstance(seen, dict)
        and (seen.get("pid"), seen.get("started")) == (pid, started)
        # An older version records no boot.
        and (seen.get("boot_id") == boot_id or None in (seen.get("boot_id"), boot_id))
    ):
        progressed_at = parse_utc_timestamp(str(seen.get("at") or "")) if seen.get("mark") == mark else now
    watchdog_state["loop_progress"] = {
        "pid": pid, "started": started, "boot_id": boot_id, "mark": mark,
        "at": isoformat_utc(progressed_at) if progressed_at else None,
    }
    return max(0.0, (now - progressed_at).total_seconds()) if progressed_at else None


def loop_is_under_way(health: dict[str, Any], idle_seconds: float | None, settings: dict[str, Any]) -> bool:
    """Whether a stale heartbeat only means that a long loop still gets on with its work."""
    loop_age = health.get("loop_age_seconds")
    return (
        health.get("reason") == "stale_heartbeat"
        and idle_seconds is not None
        and idle_seconds < float(settings.get("loop_stall_seconds"))
        and (health["heartbeat_age_seconds"] if loop_age is None else loop_age) < float(settings.get("max_loop_seconds"))
    )


def verdict_outdated(
    config: dict[str, Any],
    judged: dict[str, Any],
    holder: tuple[int, int] | None,
    pid: int | None,
    alive: bool,
    now: datetime,
    settings: dict[str, Any],
) -> str | None:
    """Why the unhealthy verdict on ``holder`` in the state ``judged`` does not hold now, or None.

    It is on the process that held the singleton lock, and by its times on one
    loop of it. Once that loop is finished or another has begun it says nothing
    any more, and a newer heartbeat may refute it.
    """
    current_holder = lock_holder(config)
    if current_holder != holder:
        return "supervisor_stopped" if current_holder is None else "supervisor_changed"
    if not alive:
        return None
    latest, error = load_runtime_state_file(config)
    if error:
        return "state_unreadable"
    before, after = state_of_holder(judged, holder, now), state_of_holder(latest, holder, now)
    if (
        loop_position(after.get("supervisor") or {}) != loop_position(before.get("supervisor") or {})
        or evaluate_supervisor_health(after, pid, True, now, settings)["healthy"]
    ):
        return "supervisor_got_on"
    return None


def enter_watchdog_safe_mode(
    config: dict[str, Any],
    runtime_state: dict[str, Any],
    now: datetime,
    settings: dict[str, Any],
    reason: str,
    start_id: str | None = None,
    *,
    outdated: Callable[[], str | None] | None = None,
) -> str | None:
    """Enter safe mode, unless ``outdated`` says why the decision to do so does not hold any more: then return that.

    It is asked inside the transaction that writes. The supervisor may hold the
    lock to record that it got on, and whoever waits for it decided before that.
    """
    safe_for = max(30, int(settings.get("safe_mode_seconds")))
    watchdog = runtime_state.setdefault("watchdog", {})
    watchdog["safe_mode_until"] = isoformat_utc(now + timedelta(seconds=safe_for))
    watchdog["safe_mode_reason"] = reason
    watchdog["safe_mode_started_at"] = isoformat_utc(now)
    watchdog["safe_mode_start_id"] = start_id
    watchdog["last_decision"] = "restart_supervisor"
    # Runtime state has several concurrent writers (supervisor, event scanner,
    # approval broker and watchdog).  Always use its locked merge writer so a
    # restart decision cannot overwrite worker/queue updates made after the
    # watchdog loaded its snapshot.
    return save_runtime_state(config, runtime_state, enters_safe_mode=True, refusal=outdated)


def new_start_id(now: datetime) -> str:
    """Name one start. Times are whole seconds, and two selections can start in the same one.

    It begins with that time: an older version that enters safe mode later
    leaves this name beside its own time, where it no longer counts.
    """
    return f"{isoformat_utc(now)}-{uuid.uuid4().hex}"


def safe_mode_start(watchdog: dict[str, Any]) -> tuple[str | None, str | None]:
    """The time and, if it has one, the name of the start whose safe mode this is."""
    started_at, start_id = watchdog.get("safe_mode_started_at"), watchdog.get("safe_mode_start_id")
    return started_at, start_id if str(start_id).startswith(f"{started_at}-") else None


def recorded_start(config: dict[str, Any], settings: dict[str, Any], pid: int) -> dict[str, Any] | None:
    """The attempt that started the running supervisor ``pid``, if a watchdog recorded one.

    A run that has started it but not yet recorded it still holds the lock. A
    pid is reused, so the last attempt that names it is the one.
    """
    with runtime_state_transaction_lock(watchdog_state_path(config, settings)):
        attempts = load_watchdog_state(config, settings)["restart_attempts"]
    return next((attempt for attempt in reversed(attempts) if attempt.get("new_pid") == pid), None)


def charge_restart(config: dict[str, Any], settings: dict[str, Any], attempt: dict[str, Any]) -> None:
    """Count a start made for a rollout, which the watchdog itself left uncounted."""
    with runtime_state_transaction_lock(watchdog_state_path(config, settings)):
        state = load_watchdog_state(config, settings)
        # It is charged late, and the backoff counts from the last attempt.
        state["restart_attempts"] = sorted(
            [*state["restart_attempts"], attempt], key=lambda entry: str(entry.get("at") or "")
        )
        save_watchdog_state(config, state, settings)


def withdraw_unfounded_circuit(watchdog_state: dict[str, Any], settings: dict[str, Any]) -> None:
    """Close a circuit the budget opened, if the attempts that are left would not have opened it then.

    One opened for anything else, or by enough other attempts, stays as it is.
    """
    circuit = watchdog_state["circuit"]
    opened_at = parse_utc_timestamp(str(circuit.get("opened_at") or ""))
    if not circuit.get("open") or opened_at is None or not str(circuit.get("reason") or "").endswith("exhausted"):
        return
    if exhausted_budget_reason(watchdog_state["restart_attempts"], opened_at, settings) is None:
        circuit["open"] = False
        circuit["closed_at"] = utc_now()


def refund_restart(config: dict[str, Any], settings: dict[str, Any], start: dict[str, Any]) -> None:
    """Leave nothing of a start whose selection was lost to whoever took over.

    That is its attempt, a circuit only that attempt had opened, and its safe
    mode, which carries the time and name of the attempt. ``start`` is the
    attempt, or as much of it as is known. Doing it again changes nothing.
    """
    with runtime_state_transaction_lock(watchdog_state_path(config, settings)):
        state = load_watchdog_state(config, settings)
        charged = [attempt for attempt in state["restart_attempts"] if start.items() <= attempt.items()]
        kept = [attempt for attempt in state["restart_attempts"] if attempt not in charged]
        if charged:
            state["restart_attempts"] = kept
            withdraw_unfounded_circuit(state, settings)
            save_watchdog_state(config, state, settings)
        # Older versions name no start: a time that is also another attempt's may be its safe mode.
        lost, others = (
            {(attempt.get("at"), attempt.get("start_id")) for attempt in attempts}
            for attempts in ((start, *charged), kept)
        )
        path = config_path(config, "state_file")
        with runtime_state_transaction_lock(path):
            runtime_state = load_json(path, default={})
            watchdog = runtime_state.get("watchdog") or {}
            if watchdog.get("safe_mode_started_at") and safe_mode_start(watchdog) in lost - others:
                watchdog.update(
                    safe_mode_until=None, safe_mode_reason=None, safe_mode_started_at=None, safe_mode_start_id=None,
                )
                write_json(path, runtime_state)


def start_supervisor(config: dict[str, Any], settings: dict[str, Any], now: datetime) -> tuple[int, Path]:
    log_dir = config_path(config, "state_file").parent / "logs"
    log_dir.mkdir(parents=True, exist_ok=True)
    stamp = now.strftime("%Y%m%dT%H%M%SZ")
    log_path = log_dir / f"supervisor-watchdog-restart-{stamp}.log"
    command = [str(value) for value in settings.get("supervisor_command") or ["python3", "-u", ".orchestrator/supervisor.py", "--verbose"]]
    with log_path.open("ab") as log_handle:
        process = subprocess.Popen(
            command,
            cwd=ROOT,
            stdin=subprocess.DEVNULL,
            stdout=log_handle,
            stderr=subprocess.STDOUT,
            start_new_session=True,
        )
    return process.pid, log_path


def summarize_decision(
    *,
    decision: str,
    reason: str,
    pid: int | None,
    health: dict[str, Any],
    resource: dict[str, Any],
    restart_counts: dict[str, int],
    new_pid: int | None = None,
    log_path: Path | None = None,
) -> dict[str, Any]:
    return {
        "decision": decision,
        "reason": reason,
        "pid": pid,
        "new_pid": new_pid,
        "heartbeat_age_seconds": health.get("heartbeat_age_seconds"),
        "loop_age_seconds": health.get("loop_age_seconds"),
        "resource": resource,
        "restart_count_window": restart_counts.get("window", 0),
        "restart_count_hour": restart_counts.get("hour", 0),
        "log_path": str(log_path) if log_path else None,
    }


def run_watchdog(config: dict[str, Any], *, restart: bool = False, dry_run: bool = False) -> dict[str, Any]:
    """Probe the supervisor and act on it, in one transaction on the shared restart state.

    What is decided from the attempts and what is written back must not straddle
    a charge or a refund: a refunded attempt would return with the circuit it
    opened. A run bound to a selection writes none of it and holds up nobody.
    """
    settings = watchdog_settings(config)
    # A run bound to a selection leaves the shared restart state to its rollout:
    # only that can tell, once the start is settled, whether it still counts.
    bound = RUNTIME_SELECTION_ENV_VAR in os.environ
    with (
        contextlib.nullcontext() if bound
        else runtime_state_transaction_lock(watchdog_state_path(config, settings))
    ):
        return probe_supervisor(config, settings, bound=bound, restart=restart, dry_run=dry_run)


def probe_supervisor(
    config: dict[str, Any], settings: dict[str, Any], *, bound: bool, restart: bool, dry_run: bool,
) -> dict[str, Any]:
    now = datetime.now(UTC).replace(microsecond=0)
    # Before its heartbeat is read, so that one it writes meanwhile is not missed.
    holder = lock_holder(config)
    runtime_state, state_error = load_runtime_state_file(config)
    watchdog_state = load_watchdog_state(config, settings)
    attempts = trim_restart_attempts(watchdog_state.setdefault("restart_attempts", []), now)
    watchdog_state["restart_attempts"] = attempts
    pid = read_pid_file(supervisor_pid_path(config))
    lock_held = supervisor_lock_held(config)
    # The flock is the authoritative liveness signal; the pid file is a best-effort
    # hint that is absent during clean-restart seams. Folding lock_held into `alive`
    # stops the watchdog from restarting a live supervisor just because its pid file
    # was momentarily unlinked.
    #
    # The pid half must verify process IDENTITY, not just existence: supervisor.pid
    # outlives a SIGKILL and pids get recycled, so a bare liveness check on a stale
    # pid file reports a long-dead supervisor as healthy and the watchdog never
    # restarts it -- exactly the failure it exists to catch.
    alive = lock_held or supervisor_pid_is_live(config, pid)
    health = evaluate_supervisor_health(state_of_holder(runtime_state, holder, now), pid, alive, now, settings)
    idle_seconds = observe_loop_progress(watchdog_state, holder, now)
    if loop_is_under_way(health, idle_seconds, settings):
        health = {**health, "healthy": True, "reason": "supervisor_busy"}
    resource = resource_snapshot(config, runtime_state, settings)
    pressure_reasons = resource_pressure_reasons(resource, settings, state_error)
    decision = "observe_only"
    reason = str(health.get("reason") or "healthy")
    new_pid: int | None = None
    log_path: Path | None = None
    stopped: dict[int, bool] = {}
    start_id = new_start_id(now)
    attempt: dict[str, Any] | None = None
    if not pressure_reasons:
        early_close_cleared_pressure_circuit(watchdog_state, now)

    if not settings.get("enabled", True):
        decision = "observe_only"
        reason = "watchdog_disabled"
    elif pressure_reasons:
        decision = "suppress_restart"
        reason = "resource_pressure:" + ",".join(pressure_reasons)
        # Pressure closes again with its cause, so it must not take the place of a cooldown.
        if not health.get("healthy") and not circuit_cooling_down(watchdog_state, now):
            open_circuit(watchdog_state, now, reason, settings)
    elif health.get("healthy"):
        decision = "observe_only"
        reason = "supervisor_busy" if health.get("reason") == "supervisor_busy" else "supervisor_healthy"
    else:
        budget_reason = budget_suppression_reason(watchdog_state, now, settings)
        if budget_reason:
            decision = "suppress_restart"
            reason = budget_reason
            if budget_reason.endswith("exhausted"):
                open_circuit(watchdog_state, now, budget_reason, settings)
        elif not restart:
            decision = "observe_only"
            reason = f"unhealthy:{health.get('reason')}"
        elif dry_run:
            decision = "restart_supervisor"
            reason = f"dry_run:{health.get('reason')}"
        elif alive and bound:
            # The rollout stopped what it replaces before it ran this, so what
            # is alive by now was started by someone else and is theirs to stop.
            decision = "suppress_restart"
            reason = f"supervisor_started_elsewhere:{health.get('reason')}"
        elif selection_lost := runtime_selection_refusal():
            decision = "suppress_restart"
            reason = f"selection_lost:{selection_lost}"
        elif outdated := enter_watchdog_safe_mode(
            config, runtime_state, now, settings, str(health["reason"]), start_id,
            outdated=lambda: verdict_outdated(config, runtime_state, holder, pid, alive, now, settings),
        ):
            # Nothing was written. The next probe judges anew whoever has the lock by then.
            decision = "observe_only"
            reason = f"{outdated}:{health['reason']}"
        else:
            decision = "restart_supervisor"
            reason = str(health["reason"])
            lock_free = True
            if alive:
                # Alive but unhealthy (stale/missing heartbeat, degraded): the old
                # supervisor still holds the singleton lock, so a new one would exit
                # at once.  Stop it first, and never start a second supervisor
                # beside one that would not stop.
                stopped, lock_free = stop_live_supervisor(config, holder)
            if lock_free and all(stopped.values()):
                new_pid, log_path = start_supervisor(config, settings, now)
            else:
                decision = "suppress_restart"
                reason = f"old_supervisor_not_stopped:{reason}"
            attempt = {
                "at": isoformat_utc(now),
                "start_id": start_id,
                "reason": reason,
                "old_pid": pid,
                "new_pid": new_pid,
                "stopped_pids": sorted(stopped),
                "log_path": str(log_path) if log_path else None,
            }
            if not bound:
                attempts.append(attempt)
            for old_pid, was_stopped in stopped.items():
                if was_stopped:
                    write_activity_log(
                        config,
                        {
                            "type": "supervisor_replaced",
                            "message": f"Watchdog terminated unhealthy supervisor process {old_pid} ({reason}); replacement {new_pid}.",
                            "old_pid": old_pid,
                            "new_pid": new_pid,
                            "reason": reason,
                        },
                    )

    result = summarize_decision(
        decision=decision,
        reason=reason,
        pid=pid,
        health=health,
        resource=resource,
        restart_counts=restart_attempt_counts(attempts, now, settings),
        new_pid=new_pid,
        log_path=log_path,
    )
    result["lock_held"] = lock_held
    result["loop_idle_seconds"] = idle_seconds
    result["stopped_pids"] = sorted(stopped)
    watchdog_state["last_decision"] = result
    if not bound:
        save_watchdog_state(config, watchdog_state, settings)
    append_watchdog_metric(
        config,
        {
            "event_type": "watchdog_probe",
            **result,
        },
        settings,
    )
    activity_type = {
        "restart_supervisor": "supervisor_restart_attempted",
        "suppress_restart": "supervisor_restart_suppressed",
        "observe_only": "watchdog_probe",
    }.get(decision, "watchdog_probe")
    write_activity_log(
        config,
        {
            "type": activity_type,
            "message": f"Watchdog decision {decision}: {reason}",
            **result,
        },
    )
    if bound:
        result["attempt"] = attempt
    return result


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Probe and optionally restart the the orchestrator supervisor safely.")
    parser.add_argument(
        "--config",
        default=None,
        help="authoritative config path (defaults to ORCH_CONFIG_PATH, then repository config)",
    )
    parser.add_argument("--restart", action="store_true", help="Restart unhealthy supervisor when resource and budget gates allow it.")
    parser.add_argument("--dry-run", action="store_true", help="Report the restart decision without launching a process.")
    parser.add_argument("--json", action="store_true", help="Print machine-readable result.")
    return parser.parse_args()


def main() -> int:
    args = parse_args()
    refusal = runtime_selection_refusal()
    if refusal:
        # Before anything is read or recorded: the state is the other selection's.
        print(f"watchdog refused: {refusal}", file=sys.stderr)
        return os.EX_TEMPFAIL
    status_root = authoritative_status_root()
    config = (
        load_config_for_status_root(status_root)
        if status_root is not None
        else load_config(args.config)
    )
    result = run_watchdog(config, restart=args.restart, dry_run=args.dry_run)
    if args.json:
        import json

        print(json.dumps(result, indent=2, sort_keys=True))
    else:
        print(f"watchdog decision={result['decision']} reason={result['reason']} pid={result.get('pid')} new_pid={result.get('new_pid')}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
