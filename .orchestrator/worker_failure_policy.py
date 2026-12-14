from __future__ import annotations

"""Worker failure policy helpers extracted from legacy supervisor."""
# ruff: noqa: F401,F821,F841,I001

import json
import os
from pathlib import Path
import re
import signal
from copy import deepcopy
from datetime import UTC, datetime
from typing import Any, NamedTuple

from adapters.base import DeliveryRequest
from common import (
    claude_model_selection_args,
    config_path,
    load_json,
    parse_iso_timestamp,
    protected_execution_paths,
    spawn_background_process,
    substantive_review_reopen_count,
)
from dispatch_policy import (
    ROLE_HELPER,
    ROLE_OWNER,
    ROLE_REVIEWER,
    dispatch_reason_role,
    role_provider_block_reason,
)
from dispatch_policy import DEFAULT_FROZEN_CLOSEOUT_STATUSES, task_closeout_is_frozen, task_review_source_identity
from dispatch_policy import review_source_block_reason
from dispatch_policy import is_human_gate_agent
from dispatch_policy import agent_provider_identity_ids as dispatch_policy_agent_provider_identity_ids
from provider_runtime import configured_provider_binary, provider_config_entry
import status_transition
from capacity_controller import is_capacity_sidecar
from runtime_state import queue_event_moved_from_worker
from worktree_cleanliness import ProtectedExecutionUnavailable


def _supervisor_module():
    import supervisor
    return supervisor


def _sync_supervisor_scope() -> None:
    sv = _supervisor_module()
    # Keep module-local definitions authoritative and avoid replacing them on sync.
    excluded = {
        "__name__", "__doc__", "__package__", "__loader__", "__spec__", "__file__", "__cached__", "__builtins__",
        "Any", "NamedTuple", "_supervisor_module", "_sync_supervisor_scope", "_entrypoint", "_sync_scope_guard", "status_transition",
        "claude_model_selection_args", "configured_provider_binary", "provider_config_entry", "spawn_background_process",
        "protected_execution_paths", "ProtectedExecutionUnavailable",
        # The role/provider policy is a leaf that both this module and the
        # supervisor import from `dispatch_policy`. Listing the names keeps this
        # module's own bindings authoritative rather than depending on the two
        # copies happening to be the same object.
        "ROLE_HELPER", "ROLE_OWNER", "ROLE_REVIEWER", "dispatch_reason_role",
        "role_provider_block_reason", "dispatch_policy_agent_provider_identity_ids",
        "task_closeout_is_frozen", "DEFAULT_FROZEN_CLOSEOUT_STATUSES", "task_review_source_identity",
        "review_source_block_reason",
        "is_human_gate_agent",
        "worker_writer_pids", "worker_writers_are_alive", "terminate_worker_writers",
        "_settle_fenced_sibling_worker", "fence_account_pool_workers",
        "BACKGROUND_TASK_TERMINATED_PATTERN", "worker_has_terminated_background_tasks",
        "is_interrupted_failure_kind",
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
def is_cloud_run_quota_error(reason: str | None) -> bool:
    if not reason:
        return False
    normalized = str(reason).lower()
    return (
        "cloud run" in normalized
        and ("quota" in normalized or "resourceexhausted" in normalized or "429" in normalized)
    ) or "run.googleapis.com" in normalized


@_entrypoint
def _has_runner_signal(value: Any) -> bool:
    if value is None or value is False:
        return False
    if isinstance(value, str) and value.strip().lower() in {"", "0", "none", "null"}:
        return False
    return value != 0


BACKGROUND_TASK_TERMINATED_PATTERN = re.compile(
    r"^terminating [1-9]\d* background task\(s\) on exit$",
    re.IGNORECASE,
)


@_entrypoint
def is_captured_orchestrator_record(payload: dict[str, Any]) -> bool:
    if payload.get("event_id") or payload.get("event_key"):
        return True
    if payload.get("queue_event_id") or payload.get("worker_run_id"):
        return True
    if payload.get("target_agent") or payload.get("target_display_name"):
        return True
    if isinstance(payload.get("metadata"), dict) and isinstance(payload.get("context_files"), list):
        return True
    return False


@_entrypoint
def is_allowed_rate_limit_event(payload: dict[str, Any]) -> bool:
    if payload.get("type") != "rate_limit_event":
        return False
    info = payload.get("rate_limit_info")
    if not isinstance(info, dict):
        return False
    return str(info.get("status") or "").strip().lower() == "allowed"


@_entrypoint
def is_tool_command_output_failure_line(lines: list[str], idx: int) -> bool:
    for prev_idx in range(idx - 1, max(idx - 5, -1), -1):
        previous = lines[prev_idx].strip()
        if not previous:
            continue
        return bool(COMMAND_OUTPUT_EXIT_LINE_PATTERN.search(previous))
    return False


def _is_authoritative_log_line(
    lines: list[str], idx: int, *, claude_cli_failure: bool = False,
) -> tuple[bool, str]:
    """Return (True, stripped_line) only for authoritative CLI/system lines, ignoring quotations and fixtures."""
    line = lines[idx]
    stripped = line.strip()
    if not stripped:
        return False, ""
    if '"ts":' in stripped and '"type":' in stripped:
        return False, ""
    try:
        stream_payload = json.loads(stripped)
    except json.JSONDecodeError:
        stream_payload = None
    if isinstance(stream_payload, dict):
        # agy stream events carry tool stdout and assistant prose as nested
        # data. Only a failed session result is provider failure authority.
        if stream_payload.get("event") in {"init", "step_update", "result"}:
            result = stream_payload.get("result")
            if (
                stream_payload.get("event") == "result"
                and isinstance(result, dict)
                and str(result.get("status") or "").upper() in {"ERROR", "FAILED"}
            ):
                error = result.get("error")
                if isinstance(error, str) and error.strip():
                    return True, "Error: " + error.strip()
                return True, "Error: agy session failed without a diagnostic"
            return False, ""
        if is_captured_orchestrator_record(stream_payload):
            return False, ""
        if is_allowed_rate_limit_event(stream_payload):
            return False, ""
        message = stream_payload.get("message")
        role = message.get("role") if isinstance(message, dict) else None
        if stream_payload.get("type") == "user" or role == "user":
            return False, ""
        # Claude's final API error carries the provider's own diagnostic.
        # An assistant message or generic HTTP 429 can describe a temporary
        # rate limit even when the next event records an exhausted allowance.
        if (
            claude_cli_failure
            and stream_payload.get("type") == "result"
            and stream_payload.get("is_error") is True
            and stream_payload.get("api_error_origin") == "first_party"
            and stream_payload.get("api_error_status") == 429
            and stream_payload.get("api_error") == "usage_limit_reached"
            and isinstance(stream_payload.get("result"), str)
        ):
            stripped = stream_payload["result"].strip()
    if SEARCH_RESULT_JSON_FIELD_PATTERN.search(stripped):
        return False, ""
    if JSON_FIELD_LINE_PATTERN.search(stripped):
        return False, ""
    if SEARCH_RESULT_LOG_JSON_PATTERN.search(stripped):
        return False, ""
    if is_tool_command_output_failure_line(lines, idx):
        return False, ""
    if any(pattern.search(stripped) for pattern in WORKER_FAILURE_FALSE_POSITIVE_PATTERNS):
        return False, ""
    return True, stripped


@_entrypoint
def worker_has_terminated_background_tasks(worker: dict[str, Any] | None) -> bool:
    """Return whether the authoritative worker CLI log recorded background task termination on exit."""
    if not isinstance(worker, dict):
        return False
    provider = str(worker.get("provider") or worker.get("agent_id") or "").lower()
    if provider and not provider.startswith("antigravity"):
        return False
    metadata = worker.get("metadata") if isinstance(worker.get("metadata"), dict) else {}
    marker_path = worker.get("runner_status_path") or metadata.get("runner_status_path")
    if marker_path:
        session = _load_runtime_marker(str(marker_path) + ".agy.json")
        if isinstance(session, dict) and session.get("transport") == "agy_stream_json":
            return session.get("status") == "interrupted"
    log_path_value = worker.get("log_path")
    if not log_path_value:
        return False
    log_path = Path(log_path_value)
    if not log_path.exists():
        return False
    try:
        lines = log_path.read_text(encoding="utf-8", errors="ignore").splitlines()
    except OSError:
        return False
    for idx in range(len(lines) - 1, -1, -1):
        is_auth, stripped = _is_authoritative_log_line(lines, idx)
        if not is_auth:
            continue
        if BACKGROUND_TASK_TERMINATED_PATTERN.search(stripped):
            return True
    return False


@_entrypoint
def worker_was_terminated(worker: dict[str, Any] | None) -> bool:
    """Return whether the runner recorded an operator/signal termination.

    A signal is an authoritative reason to ignore unstructured log text, but
    it is not a successful worker outcome.  In particular, a SIGTERM can leave
    an old provider-quota line at the end of a log while the runner is being
    reaped by the supervisor.
    """
    if not isinstance(worker, dict):
        return False
    status = str(worker.get("status") or "").strip().lower()
    if status in {"terminated", "cancelled", "canceled", "superseded"}:
        return True
    if _has_runner_signal(worker.get("runner_signal")) or _has_runner_signal(worker.get("signal")):
        return True
    try:
        if int(worker.get("exit_code")) < 0:
            return True
    except (TypeError, ValueError):
        pass
    metadata = worker.get("metadata") if isinstance(worker.get("metadata"), dict) else {}
    status_path = worker.get("runner_status_path") or metadata.get("runner_status_path")
    status_payload = _load_runtime_marker(status_path)
    if not isinstance(status_payload, dict):
        return False
    if _has_runner_signal(status_payload.get("signal")):
        return True
    try:
        return int(status_payload.get("exit_code")) < 0
    except (TypeError, ValueError):
        return False


@_entrypoint
def is_structured_successful_worker(worker: dict[str, Any] | None) -> bool:
    """Return true only for an explicit zero-exit runner completion.

    ``worker["status"] == "completed"`` is a lifecycle disposition, not
    proof that the runner succeeded.  Keep that distinction because a
    supervisor/operator SIGTERM must be prevented from becoming a successful
    postcondition transition.
    """
    if not isinstance(worker, dict) or worker_was_terminated(worker):
        return False
    if worker_has_terminated_background_tasks(worker):
        return False
    runner_status = str(worker.get("runner_status") or "").strip().lower()
    if runner_status in {"completed", "success", "succeeded"}:
        try:
            exit_code = int(worker["exit_code"])
            if exit_code == 0:
                return True
        except (TypeError, ValueError):
            pass
    if not runner_status:
        try:
            if "exit_code" in worker and worker.get("exit_code") is not None and int(worker["exit_code"]) == 0:
                return True
        except (TypeError, ValueError):
            pass
    metadata = worker.get("metadata") if isinstance(worker.get("metadata"), dict) else {}
    status_path = worker.get("runner_status_path") or metadata.get("runner_status_path")
    if status_path:
        status_payload = _load_runtime_marker(status_path)
        if isinstance(status_payload, dict):
            status_val = str(status_payload.get("status") or "").strip().lower()
            try:
                code_val = int(status_payload["exit_code"])
                if status_val in {"completed", "success", "succeeded"} and code_val == 0:
                    return True
            except (TypeError, ValueError):
                pass
    return False


@_entrypoint
def _has_explicit_failure_evidence(worker: dict[str, Any] | None) -> bool:
    if not isinstance(worker, dict):
        return False
    try:
        if "exit_code" in worker and worker.get("exit_code") is not None and int(worker["exit_code"]) > 0:
            return True
    except (TypeError, ValueError):
        pass
    runner_status = str(worker.get("runner_status") or "").strip().lower()
    if runner_status in {"failed", "error", "failure"}:
        return True
    metadata = worker.get("metadata") if isinstance(worker.get("metadata"), dict) else {}
    status_path = worker.get("runner_status_path") or metadata.get("runner_status_path")
    if status_path:
        status_payload = _load_runtime_marker(status_path)
        if isinstance(status_payload, dict):
            try:
                if (
                    "exit_code" in status_payload
                    and status_payload.get("exit_code") is not None
                    and int(status_payload["exit_code"]) > 0
                ):
                    return True
            except (TypeError, ValueError):
                pass
            status_val = str(status_payload.get("status") or "").strip().lower()
            if status_val in {"failed", "error", "failure"}:
                return True
    return False


@_entrypoint
def worker_log_scan_should_be_skipped(worker: dict[str, Any] | None) -> bool:
    """Whether failure detection must ignore unstructured worker log text."""
    if not isinstance(worker, dict):
        return False
    if worker_was_terminated(worker):
        return True
    if worker_has_terminated_background_tasks(worker):
        return False
    if _has_explicit_failure_evidence(worker):
        return False
    if is_structured_successful_worker(worker):
        return True
    lifecycle_status = str(worker.get("status") or "").strip().lower()
    if lifecycle_status in {"completed", "success", "succeeded"}:
        return True
    return False


def _worker_log_lines(worker: dict[str, Any]) -> list[str]:
    log_path_value = worker.get("log_path")
    if not log_path_value:
        return []
    log_path = Path(log_path_value)
    if not log_path.exists():
        return []
    try:
        return log_path.read_text(encoding="utf-8", errors="ignore").splitlines()
    except OSError:
        return []


@_entrypoint
def detect_worker_failure(worker: dict[str, Any]) -> str | None:
    if worker_log_scan_should_be_skipped(worker):
        return None
    if worker_has_terminated_background_tasks(worker):
        return "agy background lifecycle interrupted: command cancelled or terminal result missing"
    lines = _worker_log_lines(worker)
    if not lines:
        return None

    provider = worker.get("provider") or worker.get("agent_id")
    claude_cli_failure = worker.get("mode") == "claude_cli" or is_claude_provider(None, provider)
    fallback: str | None = None
    for idx in range(len(lines) - 1, -1, -1):
        is_auth, stripped = _is_authoritative_log_line(lines, idx, claude_cli_failure=claude_cli_failure)
        if not is_auth:
            continue
        if any(pattern.search(stripped) for pattern in WORKER_FAILURE_PATTERNS):
            normalized = stripped.lower()
            if (
                "an unexpected critical error occurred" in normalized
                or "[object object]" in normalized
                or normalized.startswith("reason:")
                or normalized.startswith("retrydelayms:")
            ):
                fallback = fallback or stripped
                continue
            return stripped
    return fallback

@_entrypoint
def is_antigravity_provider(config: dict[str, Any] | None, provider: str | None) -> bool:
    """True when `provider` is served by the Antigravity (`agy`) adapter."""
    provider_id = str(provider or "").strip().lower()
    if not provider_id:
        return False
    if provider_id.startswith("antigravity"):
        return True
    providers = (config or {}).get("providers")
    entry = providers.get(provider_id) if isinstance(providers, dict) else None
    if not isinstance(entry, dict):
        return False
    if str(entry.get("adapter") or entry.get("type") or "").strip().lower() == "antigravity":
        return True
    return isinstance(entry.get("antigravity"), dict)

@_entrypoint
def is_antigravity_quota_banner(config: dict[str, Any] | None, provider: str | None, reason: str | None) -> bool:
    """True only for agy's real per-account quota banner on an agy provider."""
    if not reason or not is_antigravity_provider(config, provider):
        return False
    return bool(AGY_QUOTA_SIGNATURE_PATTERN.search(str(reason)))

@_entrypoint
def is_claude_provider(config: dict[str, Any] | None, provider: str | None) -> bool:
    """True when `provider` is served by the Claude CLI adapter."""
    provider_id = str(provider or "").strip().lower()
    if not provider_id:
        return False
    if provider_id.startswith("claude"):
        return True
    providers = (config or {}).get("providers")
    entry = providers.get(provider_id) if isinstance(providers, dict) else None
    if not isinstance(entry, dict):
        return False
    return str(entry.get("adapter") or entry.get("type") or "").strip().lower() in {"claude", "claude_cli"}

@_entrypoint
def is_claude_session_limit_banner(config: dict[str, Any] | None, provider: str | None, reason: str | None) -> bool:
    """Recognize Claude CLI session and weekly allowance banners for this provider."""
    if not reason or not is_claude_provider(config, provider):
        return False
    return bool(CLAUDE_SESSION_LIMIT_PATTERN.search(str(reason)))

@_entrypoint
def is_pi_provider(config: dict[str, Any] | None, provider: str | None) -> bool:
    """True when `provider` is served by the pi CLI adapter."""
    provider_id = str(provider or "").strip().lower()
    if not provider_id:
        return False
    if re.fullmatch(r"pi\d*", provider_id):
        return True
    providers = (config or {}).get("providers")
    entry = providers.get(provider_id) if isinstance(providers, dict) else None
    if not isinstance(entry, dict):
        return False
    if str(entry.get("delivery_mode") or entry.get("adapter") or "").strip().lower() == "pi":
        return True
    return isinstance(entry.get("pi"), dict)

@_entrypoint
def is_pi_usage_limit_banner(config: dict[str, Any] | None, provider: str | None, reason: str | None) -> bool:
    """True only for pi's usage-limit banner on a pi provider."""
    if not reason or not is_pi_provider(config, provider):
        return False
    return bool(PI_USAGE_LIMIT_PATTERN.search(str(reason).strip()))

@_entrypoint
def is_provider_quota_banner(config: dict[str, Any] | None, provider: str | None, reason: str | None) -> bool:
    """A provider's own quota banner, matched by full signature and provider.

    These are the only quota signals precise enough to trust from any log line:
    each requires the banner's continuation text and the provider that prints
    it, so the same words quoted in task output stay a task failure.
    """
    return (
        is_antigravity_quota_banner(config, provider, reason)
        or is_claude_session_limit_banner(config, provider, reason)
        or is_pi_usage_limit_banner(config, provider, reason)
    )

@_entrypoint
def zero_exit_run_may_report_quota_banner(worker: dict[str, Any] | None) -> bool:
    """A zero-exit run still awaiting its disposition, so its banner is trusted.

    Shared by the scan and the pause writer so a banner found by one is never
    discarded by the other. A terminated run, or one whose lifecycle is already
    settled as completed, must never establish a provider pause.
    """
    if not isinstance(worker, dict) or not is_structured_successful_worker(worker):
        return False
    lifecycle_status = str(worker.get("status") or "").strip().lower()
    return lifecycle_status not in {"completed", "success", "succeeded"}

@_entrypoint
def detect_zero_exit_provider_quota_banner(config: dict[str, Any], worker: dict[str, Any]) -> str | None:
    """The quota banner of a provider CLI that exited 0 without progress.

    pi prints "Codex error: The usage limit has been reached" and exits 0, so
    `worker_log_scan_should_be_skipped` hides it and the run used to be recorded
    as no progress: no provider pause, and the task was relaunched into the same
    banner every few minutes. A zero-exit log is otherwise task output, so only
    `is_provider_quota_banner` signatures count here -- generic markers such as
    "quota exceeded" must not pause a provider from a run that exited cleanly.
    """
    if not zero_exit_run_may_report_quota_banner(worker):
        return None
    provider = str(worker.get("provider") or worker.get("agent_id") or "")
    lines = _worker_log_lines(worker)
    for idx in range(len(lines) - 1, -1, -1):
        is_auth, stripped = _is_authoritative_log_line(lines, idx)
        if is_auth and is_provider_quota_banner(config, provider, stripped):
            return stripped
    return None

@_entrypoint
def classify_worker_failure(config: dict[str, Any], worker: dict[str, Any], reason: str | None) -> dict[str, Any]:
    provider = str(worker.get("provider") or worker.get("agent_id") or "").strip().lower()
    normalized = str(reason or "").lower()
    retry = worker_retry_settings(config, worker.get("provider"))
    transient_patterns = [str(pattern).lower() for pattern in retry.get("transient_error_patterns", [])]

    auth_markers = {
        "status: 401",
        "unauthorized",
        "authentication",
        "not authenticated",
        "auth failed",
        "invalid api key",
        "forbidden",
        "permission denied",
        # pi's not-logged-in guidance ("No models available. Use /login to log
        # into a provider ...", "No API key found for openai-codex.").
        "use /login to log into a provider",
        "no api key found for",
    }
    terminal_quota_markers = {
        "status: 402",
        "credit balance is too low",
        "billing_error",
        "hit your limit",
        "hit your usage limit",
        "exhausted your capacity",
        "no quota",
        "you have no quota",
        "quota exceeded",
        "free daily quota has been reached",
        "free tier quota exceeded",
        "quota will reset after",
        "terminalquotaerror",
    }
    retryable_capacity_markers = {
        "status: 429",
        ": 429",
        " 429 ",
        "retryablequotaerror",
        "quota_exhausted",
        "resource_exhausted",
        "resourceexhausted",
        "resource has been exhausted",
        "rate limit",
        "rate limited",
        "no capacity available",
    }
    unknown_critical_markers = {
        "an unexpected critical error occurred",
        "[object object]",
    }
    provider_config_markers = {
        "error loading config.toml",
        "config.toml cannot be parsed",
        "unsupported service_tier",
        "unknown variant",
        "service_tier",
    }

    # Checked before anything else: a lane whose CLI will not start cannot
    # produce an auth, quota or config signal, and retrying it just burns the
    # queue one sub-second failure at a time.
    #
    # The named CLI must belong to this worker's provider family. A codex worker
    # that shells out to `claude` and reports Claude's launcher error says
    # nothing about the codex lane, and pausing it for 900s on that basis would
    # be a self-inflicted outage -- the same reasoning that makes
    # AGY_QUOTA_SIGNATURE_PATTERN insist on an antigravity provider.
    missing_cli = provider_launcher_missing_cli(reason)
    if missing_cli:
        provider_id = normalize_agent_id(str(provider or ""))
        expected_family = PROVIDER_CLI_FAMILY.get(missing_cli)
        if not provider_id or not expected_family or provider_id.startswith(expected_family):
            return {"kind": "provider_unavailable", "transient": False, "label": "provider CLI missing"}
    if is_github_cli_auth_failure(reason):
        return {"kind": "tool_auth", "transient": False, "label": "tool auth"}
    if "config.toml" in normalized and any(marker in normalized for marker in provider_config_markers):
        return {"kind": "provider_config", "transient": False, "label": "provider config"}
    if any(marker in normalized for marker in auth_markers):
        return {"kind": "auth", "transient": False, "label": "auth"}
    if normalized.startswith("agy background lifecycle interrupted:") or BACKGROUND_TASK_TERMINATED_PATTERN.fullmatch(normalized):
        return {"kind": "interrupted", "transient": True, "label": "background task terminated on exit"}
    if is_provider_quota_banner(config, provider, reason):
        return {"kind": "quota_terminal", "transient": False, "label": "quota terminal"}
    if is_cloud_run_quota_error(reason):
        return {"kind": "terminal", "transient": False, "label": "terminal"}
    if any(marker in normalized for marker in terminal_quota_markers):
        return {"kind": "quota_terminal", "transient": False, "label": "quota terminal"}
    if any(marker in normalized for marker in retryable_capacity_markers):
        return {"kind": "capacity_retryable", "transient": True, "label": "capacity/429"}
    if provider.startswith("gemini") and any(marker in normalized for marker in unknown_critical_markers):
        return {"kind": "unknown_critical", "transient": False, "label": "unknown critical error"}
    if any(pattern in normalized for pattern in transient_patterns):
        return {"kind": "transient", "transient": True, "label": "transient"}
    if any(marker in normalized for marker in unknown_critical_markers):
        return {"kind": "unknown_critical", "transient": False, "label": "unknown critical error"}
    return {"kind": "terminal", "transient": False, "label": "terminal"}

# Pure parser: no supervisor globals to sync, so it needs no @_entrypoint wrapper.
_parse_iso_utc = parse_iso_timestamp

@_entrypoint
def worker_runtime_settings(config: dict[str, Any]) -> dict[str, Any]:
    raw = config.get("worker_runtime")
    settings = dict(raw if isinstance(raw, dict) else {})
    supervisor_settings = config.get("supervisor", {}) if isinstance(config.get("supervisor"), dict) else {}
    settings.setdefault("worker_lease_seconds", supervisor_settings.get("worker_lease_seconds", 1800))
    settings.setdefault("queue_lease_seconds", supervisor_settings.get("queue_lease_seconds", 1800))
    settings.setdefault("heartbeat_stale_seconds", supervisor_settings.get("heartbeat_stale_seconds", 300))
    settings.setdefault("heartbeat_grace_seconds", supervisor_settings.get("heartbeat_grace_seconds", 60))
    settings.setdefault("runner_heartbeat_interval_seconds", 15)
    # Grace window before a still-alive, freshly heart-beating worker is
    # SIGTERM-superseded once its task assignment moves on. A worker that has
    # just advanced its own task (owner -> review, reviewer -> review_approved)
    # keeps a fresh heartbeat while it tears down the CLI/MCP session and
    # flushes its final canonical status write. Killing it inside that window
    # truncates the un-landed lifecycle write and forces a wasteful redispatch,
    # so we let it exit on its own until this many seconds elapse.
    settings.setdefault("supersede_grace_seconds", supervisor_settings.get("supersede_grace_seconds", 120))
    return settings

@_entrypoint
def worker_runtime_metrics_bucket(state: dict[str, Any]) -> dict[str, Any]:
    bucket = state.setdefault("worker_runtime_metrics", {})
    bucket.setdefault("version", 1)
    bucket.setdefault("updated_at", None)
    totals = bucket.setdefault("totals", {})
    for key in WORKER_RUNTIME_METRIC_COUNTERS:
        totals.setdefault(key, 0)
    bucket.setdefault("last_measurements", {})
    return bucket

@_entrypoint
def positive_runtime_counts(counts: dict[str, Any]) -> dict[str, int]:
    positive: dict[str, int] = {}
    for key, value in counts.items():
        try:
            amount = int(value)
        except (TypeError, ValueError):
            continue
        if amount > 0:
            positive[key] = amount
    return positive

@_entrypoint
def record_worker_runtime_measurement(
    config: dict[str, Any],
    state: dict[str, Any],
    measurement: str,
    counts: dict[str, Any],
    *,
    details: dict[str, Any] | None = None,
    emit_activity: bool = True,
) -> bool:
    positive = positive_runtime_counts(counts)
    if not positive and not details:
        return False
    now = utc_now()
    bucket = worker_runtime_metrics_bucket(state)
    totals = bucket.setdefault("totals", {})
    for key, amount in positive.items():
        totals[key] = int(totals.get(key, 0) or 0) + amount
    bucket["updated_at"] = now
    bucket.setdefault("last_measurements", {})[measurement] = {
        "at": now,
        "counts": positive,
        "details": details or {},
    }
    if emit_activity and positive:
        try:
            write_activity_log(
                config,
                {
                    "type": "worker_runtime_metrics",
                    "measurement": measurement,
                    "message": f"Worker runtime measurement {measurement}: {positive}",
                    "counts": positive,
                    "details": details or {},
                },
            )
        except KeyError:
            pass
    return True

@_entrypoint
def worker_lease_expiry(config: dict[str, Any], now: datetime | None = None) -> str:
    settings = worker_runtime_settings(config)
    now_dt = now or datetime.now(UTC)
    return isoformat_utc(now_dt + timedelta(seconds=max(60, int(settings.get("worker_lease_seconds", 1800)))))

@_entrypoint
def queue_lease_expiry(config: dict[str, Any], now: datetime | None = None) -> str:
    settings = worker_runtime_settings(config)
    now_dt = now or datetime.now(UTC)
    return isoformat_utc(now_dt + timedelta(seconds=max(60, int(settings.get("queue_lease_seconds", 1800)))))

@_entrypoint
def refresh_worker_lease(config: dict[str, Any], worker: dict[str, Any], now: datetime | None = None) -> None:
    now_dt = now or datetime.now(UTC)
    worker.setdefault("lease_acquired_at", isoformat_utc(now_dt))
    worker["lease_expires_at"] = worker_lease_expiry(config, now_dt)

@_entrypoint
def _load_runtime_marker(path_value: Any) -> dict[str, Any] | None:
    if not path_value:
        return None
    path = Path(str(path_value))
    if not path.exists():
        return None
    try:
        payload = load_json(path, default={}) or {}
    except (OSError, json.JSONDecodeError):
        return None
    return payload if isinstance(payload, dict) else None

@_entrypoint
def update_worker_runtime_markers(worker: dict[str, Any]) -> bool:
    metadata = worker.setdefault("metadata", {}) if isinstance(worker.get("metadata"), dict) else {}
    heartbeat_path = worker.get("heartbeat_path") or metadata.get("heartbeat_path")
    status_path = worker.get("runner_status_path") or metadata.get("runner_status_path")
    changed = False
    status_payload = _load_runtime_marker(status_path)
    heartbeat_payload = _load_runtime_marker(heartbeat_path)
    for payload in (status_payload, heartbeat_payload):
        if not payload:
            continue
        heartbeat_at = str(payload.get("last_heartbeat_at") or payload.get("updated_at") or "").strip()
        if heartbeat_at and heartbeat_at > str(worker.get("last_heartbeat_at") or ""):
            worker["last_heartbeat_at"] = heartbeat_at
            changed = True
        child_pid = payload.get("child_pid")
        if child_pid and worker.get("child_pid") != child_pid:
            worker["child_pid"] = child_pid
            changed = True
        process_activity_at = str(payload.get("last_process_activity_at") or "").strip()
        if process_activity_at and process_activity_at > str(worker.get("last_process_activity_at") or ""):
            worker["last_process_activity_at"] = process_activity_at
            changed = True
        disk_activity_at = str(payload.get("last_disk_activity_at") or "").strip()
        if disk_activity_at and disk_activity_at > str(worker.get("last_disk_activity_at") or ""):
            worker["last_disk_activity_at"] = disk_activity_at
            changed = True
        process_activity = payload.get("process_activity")
        if isinstance(process_activity, dict) and worker.get("process_activity") != process_activity:
            worker["process_activity"] = process_activity
            changed = True
    if status_payload:
        runner_status = str(status_payload.get("status") or "").strip()
        if runner_status and worker.get("runner_status") != runner_status:
            worker["runner_status"] = runner_status
            changed = True
        if status_payload.get("finished_at") and worker.get("runner_finished_at") != status_payload.get("finished_at"):
            worker["runner_finished_at"] = status_payload.get("finished_at")
            changed = True
        if "exit_code" in status_payload and worker.get("exit_code") != status_payload.get("exit_code"):
            worker["exit_code"] = status_payload.get("exit_code")
            changed = True
        if status_payload.get("signal") and worker.get("runner_signal") != status_payload.get("signal"):
            worker["runner_signal"] = status_payload.get("signal")
            changed = True
    return changed

@_entrypoint
def worker_runner_succeeded(worker: dict[str, Any]) -> bool:
    runner_status = str(worker.get("runner_status") or "").strip().lower()
    if runner_status not in {"completed", "success", "succeeded"}:
        return False
    try:
        exit_code = int(worker["exit_code"])
    except (TypeError, ValueError):
        return False
    return exit_code == 0 and not _has_runner_signal(worker.get("runner_signal"))

@_entrypoint
def worker_heartbeat_is_stale(config: dict[str, Any], worker: dict[str, Any], now: datetime | None = None) -> bool:
    settings = worker_runtime_settings(config)
    heartbeat_dt = _parse_iso_utc(str(worker.get("last_heartbeat_at") or ""))
    if heartbeat_dt is None:
        return True
    now_dt = now or datetime.now(UTC)
    stale_after = int(settings.get("heartbeat_stale_seconds", 300)) + int(settings.get("heartbeat_grace_seconds", 60))
    return (now_dt - heartbeat_dt.astimezone(UTC)).total_seconds() > max(60, stale_after)

@_entrypoint
def worker_lease_is_expired(config: dict[str, Any], worker: dict[str, Any], now: datetime | None = None) -> bool:
    lease_expires_at = _parse_iso_utc(str(worker.get("lease_expires_at") or ""))
    if lease_expires_at is None:
        return False
    now_dt = now or datetime.now(UTC)
    return now_dt > lease_expires_at.astimezone(UTC) and worker_heartbeat_is_stale(config, worker, now_dt)

@_entrypoint
def parse_quota_retry_hint(reason: str | None, *, now: datetime | None = None) -> datetime | None:
    """Return the next wall-clock time at which a quota error says it will reset.

    Both Codex ("try again at 7:00 PM") and Claude ("resets 1pm (Asia/Taipei)")
    emit reset times. Bare times are interpreted in LOCAL_TZ, while explicit UTC
    hints are interpreted in UTC. Returns a UTC-aware datetime, or None if no
    hint is found.
    """
    if not reason:
        return None
    hint_tz = UTC if re.search(r"\(\s*UTC\s*\)|\bUTC\b", reason, re.IGNORECASE) else LOCAL_TZ
    base = now.astimezone(hint_tz) if now else datetime.now(hint_tz)
    date_match = _QUOTA_RETRY_AT_DATE_PATTERN.search(reason)
    if date_match:
        month = _MONTH_NAME_TO_NUMBER.get(date_match.group("month").lower())
        if not month:
            return None
        hour = int(date_match.group("hour"))
        minute = int(date_match.group("minute") or 0)
        meridiem = (date_match.group("meridiem") or "").replace(".", "").lower()
        if meridiem == "pm" and hour < 12:
            hour += 12
        elif meridiem == "am" and hour == 12:
            hour = 0
        if not (0 <= hour < 24 and 0 <= minute < 60):
            return None
        year = date_match.group("year")
        hint_year = int(year) if year else base.year
        if not year:
            # Claude gives a month and day for its weekly reset, including
            # weeks spanning New Year. Keep a stale December hint in the past.
            if base.month == 12 and month == 1:
                hint_year += 1
            elif base.month == 1 and month == 12:
                hint_year -= 1
        try:
            return datetime(
                hint_year,
                month,
                int(date_match.group("day")),
                hour,
                minute,
                tzinfo=hint_tz,
            ).astimezone(UTC)
        except ValueError:
            return None

    match = _QUOTA_RETRY_AT_PATTERN.search(reason) or _QUOTA_RESETS_AT_PATTERN.search(reason)
    if not match:
        return None
    hour = int(match.group("hour"))
    minute = int(match.group("minute") or 0)
    meridiem = (match.group("meridiem") or "").replace(".", "").lower()
    if meridiem == "pm" and hour < 12:
        hour += 12
    elif meridiem == "am" and hour == 12:
        hour = 0
    if not (0 <= hour < 24 and 0 <= minute < 60):
        return None
    candidate = base.replace(hour=hour, minute=minute, second=0, microsecond=0)
    if candidate <= base:
        candidate += timedelta(days=1)
    return candidate.astimezone(UTC)

@_entrypoint
def provider_guardrail_settings(config: dict[str, Any]) -> dict[str, Any]:
    settings = dict(config.get("provider_guardrails", {}) or {})
    settings.setdefault("pause_on_capacity_failure", True)
    settings.setdefault("pause_on_auth_failure", True)
    settings.setdefault("capacity_pause_seconds", 900)
    settings.setdefault("auth_pause_seconds", int(settings.get("capacity_pause_seconds", 900)))
    settings.setdefault("provider_config_pause_seconds", int(settings.get("auth_pause_seconds", 900)))
    settings.setdefault("provider_unavailable_pause_seconds", int(settings.get("auth_pause_seconds", 900)))
    settings.setdefault("quota_terminal_pause_seconds", int(settings.get("capacity_pause_seconds", 900)))
    settings.setdefault("generic_exit_reassign_after", int(worker_reassignment_settings(config).get("after_attempts", 2)))
    return settings

@_entrypoint
def _provider_guardrail_bucket(state: dict[str, Any]) -> dict[str, Any]:
    bucket = state.setdefault("provider_guardrails", {})
    bucket.setdefault("dispatch_pauses", {})
    bucket.setdefault("task_failure_streaks", {})
    return bucket

@_entrypoint
def _dispatch_pause_bucket(state: dict[str, Any]) -> dict[str, Any]:
    return _provider_guardrail_bucket(state).setdefault("dispatch_pauses", {})

@_entrypoint
def _task_failure_streak_bucket(state: dict[str, Any]) -> dict[str, Any]:
    return _provider_guardrail_bucket(state).setdefault("task_failure_streaks", {})

@_entrypoint
def mark_account_pool_cooldown(
    config: dict[str, Any],
    state: dict[str, Any],
    worker: dict[str, Any] | None,
    reason: str,
    *,
    failure_kind: str,
    blocked_until: datetime,
) -> bool:
    """Fence one real account and remember when its authenticated canary may run.

    A quota result from any alias invalidates every slot of that account.  The
    durable state is consulted before every dispatch, including after a
    supervisor restart.
    """
    execution_id = ""
    if isinstance(worker, dict):
        execution_id = str(worker.get("logical_agent_id") or worker.get("agent_id") or worker.get("provider") or "")
    pool_id, pool = account_pool_settings(config, execution_id)
    try:
        configured_limit = int(pool.get("max_concurrent", 1) or 0)
    except (TypeError, ValueError):
        configured_limit = quota_group_concurrency_limit(config, execution_id) or 0
    if not pool_id or pool.get("enabled") is False or configured_limit == 0:
        return False
    bucket = _account_pool_runtime_bucket(state)
    previous = bucket.get(pool_id) if isinstance(bucket.get(pool_id), dict) else {}
    prior_until = _parse_iso_utc(str(previous.get("next_probe_at") or ""))
    chosen_until = max(blocked_until, prior_until) if prior_until is not None else blocked_until
    worker_run_id = str((worker or {}).get("run_id") or "")
    same_failure = (
        str(previous.get("state") or "") == "cooldown"
        and str(previous.get("last_worker_run_id") or "") == worker_run_id
        and str(previous.get("next_probe_at") or "") == chosen_until.replace(microsecond=0).isoformat().replace("+00:00", "Z")
    )
    entry = dict(previous)
    entry.update(
        {
            "state": "cooldown",
            "effective_concurrency": 0,
            "reason": summarize_failure_reason(reason, pool_id).get("summary") or failure_kind,
            "failure_kind": failure_kind,
            "last_failure_at": utc_now(),
            "next_probe_at": chosen_until.replace(microsecond=0).isoformat().replace("+00:00", "Z"),
            "last_worker_run_id": worker_run_id or None,
        }
    )
    if not same_failure:
        entry["generation"] = int(previous.get("generation", 0) or 0) + 1
    persisted_worker = _lookup_worker_record(state, worker_run_id) or {}
    current_auth = configured_account_pool_auth_hash(config, pool_id, execution_id)
    auth_identity_hash = (
        (worker or {}).get("auth_identity_hash")
        or persisted_worker.get("auth_identity_hash")
        or current_auth
    )
    if auth_identity_hash:
        entry["auth_identity_hash"] = auth_identity_hash
        # Fence any sibling pools sharing the same auth identity
        for other_id, other_entry in bucket.items():
            if other_id == pool_id or not isinstance(other_entry, dict):
                continue
            other_auth = other_entry.get("auth_identity_hash")
            if not other_auth:
                other_auth = configured_account_pool_auth_hash(config, other_id)
                if other_auth:
                    other_entry["auth_identity_hash"] = other_auth
            if other_auth == auth_identity_hash:
                other_state = str(other_entry.get("state") or "").lower()
                if other_state in {"recovering", "healthy"}:
                    other_entry.update(
                        {
                            "state": "cooldown",
                            "effective_concurrency": 0,
                            "reason": entry.get("reason") or failure_kind,
                            "failure_kind": failure_kind,
                            "last_failure_at": entry["last_failure_at"],
                            "next_probe_at": chosen_until.replace(microsecond=0).isoformat().replace("+00:00", "Z"),
                            "last_worker_run_id": worker_run_id or None,
                            "generation": entry["generation"],
                        }
                    )
    # A late failure belongs to its dispatched identity. Preserve a pool
    # already rebound to another account; matching old-account siblings above
    # still receive the failure fence.
    if (
        not current_auth
        or not auth_identity_hash
        or current_auth == auth_identity_hash
    ):
        bucket[pool_id] = entry
    if not same_failure:
        write_activity_log(
            config,
            {
                "type": "account_pool_cooldown",
                "account_pool": pool_id,
                "task_id": (worker or {}).get("task_id"),
                "worker_run_id": worker_run_id or None,
                "next_probe_at": entry["next_probe_at"],
                "generation": entry["generation"],
                "message": f"Account pool {pool_id} fenced after {failure_kind}; authenticated canary eligible at {entry['next_probe_at']}.",
            },
        )
    return not same_failure

@_entrypoint
def record_account_pool_canary_success(config: dict[str, Any], state: dict[str, Any], worker: dict[str, Any]) -> bool:
    pool_id, pool = account_pool_settings(
        config,
        str(worker.get("logical_agent_id") or worker.get("agent_id") or worker.get("provider") or ""),
    )
    entry = _account_pool_runtime_bucket(state).get(pool_id)
    if not pool_id or not isinstance(entry, dict) or str(entry.get("state") or "") != "recovering":
        return False

    run_id = str(worker.get("run_id") or "")
    persisted_worker = (state.get("workers") or {}).get(run_id) if run_id and isinstance(state.get("workers"), dict) else None
    effective_worker = persisted_worker if isinstance(persisted_worker, dict) else worker

    recovery_epochs = effective_worker.get("dispatched_recovery_epochs")
    if isinstance(recovery_epochs, dict) and recovery_epochs.get(pool_id) != account_pool_recovery_epoch(entry):
        return False

    # Validate recovery generation / admission:
    # A worker dispatched when pool was healthy or in an earlier recovery generation cannot certify current recovery.
    worker_rec_gen = effective_worker.get("recovery_generation")
    pool_gen = entry.get("generation")
    if worker_rec_gen is not None and pool_gen is not None:
        if int(worker_rec_gen) < int(pool_gen):
            return False
    elif persisted_worker is not None and pool_gen is not None and int(pool_gen) > 0:
        if effective_worker.get("dispatched_pool_state") != "recovering":
            return False

    # Validate timing: worker must have started at or after recovery / probe initiation
    worker_started = _parse_iso_utc(
        str(effective_worker.get("started_at") or effective_worker.get("lease_acquired_at") or effective_worker.get("created_at") or "")
    )
    probe_started = _parse_iso_utc(str(entry.get("last_probe_at") or entry.get("last_failure_at") or ""))
    if worker_started is not None and probe_started is not None and worker_started < probe_started:
        return False

    # Validate auth identity: use persisted dispatch auth provenance if available
    worker_auth = str(effective_worker.get("auth_identity_hash") or "")
    if not worker_auth and isinstance(state.get("workers"), dict):
        worker_auth = str(state["workers"].get(run_id, {}).get("auth_identity_hash") or "")
    pool_auth = str(entry.get("auth_identity_hash") or "")
    if not pool_auth:
        pool_auth = str(configured_account_pool_auth_hash(config, pool_id, str(worker.get("logical_agent_id") or worker.get("agent_id") or "")) or "")
    current_auth = str(
        configured_account_pool_auth_hash(
            config,
            pool_id,
            str(worker.get("logical_agent_id") or worker.get("agent_id") or worker.get("provider") or ""),
        ) or ""
    )
    if (worker_auth or pool_auth or current_auth) and not (
        worker_auth and worker_auth == pool_auth == current_auth
    ):
        return False

    try:
        configured = max(0, int(pool.get("max_concurrent")))
    except (TypeError, ValueError):
        configured = quota_group_concurrency_limit(config, str(worker.get("logical_agent_id") or worker.get("agent_id") or ""))
    recovered_at = utc_now()
    entry.update(
        {
            "state": "healthy",
            "effective_concurrency": configured,
            "last_recovered_at": recovered_at,
            "last_canary_run_id": worker.get("run_id"),
            "auth_identity_hash": worker_auth or pool_auth or None,
            "reason": None,
        }
    )
    canary_auth = worker_auth or pool_auth
    if canary_auth:
        for other_id, other_entry in _account_pool_runtime_bucket(state).items():
            if other_id == pool_id or not isinstance(other_entry, dict):
                continue
            other_auth = other_entry.get("auth_identity_hash")
            if not other_auth:
                other_auth = configured_account_pool_auth_hash(config, other_id)
            if other_auth == canary_auth and str(other_entry.get("state") or "") == "recovering":
                # Legacy own-pool admission cannot attest a sibling epoch.
                # Promotion requires the sibling snapshot captured at dispatch.
                if not isinstance(recovery_epochs, dict) or recovery_epochs.get(other_id) != account_pool_recovery_epoch(other_entry):
                    continue
                other_fk = str(other_entry.get("failure_kind") or "").strip().lower()
                if other_fk and not (
                    is_terminal_quota_failure_kind(other_fk)
                    or is_retryable_capacity_failure_kind(other_fk)
                ):
                    continue
                other_probe = _parse_iso_utc(str(other_entry.get("last_probe_at") or other_entry.get("last_failure_at") or ""))
                if other_probe is not None and worker_started is not None and worker_started < other_probe:
                    continue
                _, other_pool = account_pool_settings(config, other_id)
                try:
                    other_conf = max(0, int(other_pool.get("max_concurrent")))
                except (TypeError, ValueError):
                    other_conf = quota_group_concurrency_limit(config, other_id) or 1
                other_entry.update(
                    {
                        "state": "healthy",
                        "effective_concurrency": other_conf,
                        "generation": int(other_entry.get("generation", 0) or 0) + 1,
                        "last_recovered_at": recovered_at,
                        "last_canary_run_id": worker.get("run_id"),
                        "auth_identity_hash": canary_auth,
                        "reason": None,
                    }
                )
    write_activity_log(
        config,
        {
            "type": "account_pool_recovered",
            "account_pool": pool_id,
            "task_id": worker.get("task_id"),
            "worker_run_id": worker.get("run_id"),
            "message": f"Account pool {pool_id} canary completed; restored configured concurrency.",
        },
    )
    return True

@_entrypoint
def provider_auth_identity_hash(config: dict[str, Any], provider: str | None) -> str | None:
    """Return a non-secret stable identity for the account behind a provider.

    A quota pause belongs to the account that produced it.  If an operator
    switches the local Codex profile, retaining the old account's multi-hour
    pause strands every alias in the shared quota group.
    """
    provider_id = normalize_agent_id(provider or "")
    group_id = provider_dispatch_group_id(config, provider_id) or provider_id
    if group_id != "codex" and provider_id != "codex":
        return None
    provider_cfg = provider_config(config, provider_id) or provider_config(config, "codex")
    codex_profile = provider_section(config, provider_id=provider_id, section="codex", default="codex")
    configured_home = str(codex_profile.get("codex_home") or provider_cfg.get("codex_home") or "").strip()
    if configured_home:
        codex_home = Path(configured_home).expanduser()
    elif os.environ.get("CODEX_HOME"):
        codex_home = Path(os.environ["CODEX_HOME"]).expanduser()
    else:
        codex_home = Path.home() / ".codex"
    auth = load_json(codex_home / "auth.json", default={})
    if not isinstance(auth, dict):
        return None
    tokens = auth.get("tokens") or {}
    account_id = str(tokens.get("account_id") or auth.get("account_id") or "").strip()
    auth_mode = str(auth.get("auth_mode") or "").strip()
    if not account_id:
        return None
    return hashlib.sha256(f"{auth_mode}:{account_id}".encode()).hexdigest()

@_entrypoint
def configured_account_pool_auth_hash(
    config: dict[str, Any], pool_id: str | None, agent_id: str | None = None
) -> str | None:
    """Resolve configured auth identity hash for an account pool or agent."""
    if agent_id:
        h = provider_auth_identity_hash(config, agent_id)
        if h:
            return h
        agent_cfg = (config.get("agents") or {}).get(agent_id)
        if isinstance(agent_cfg, dict):
            prov = agent_cfg.get("provider") or agent_cfg.get("adapter")
            if prov:
                h = provider_auth_identity_hash(config, prov)
                if h:
                    return h
    if not pool_id:
        return None
    norm_pool = normalize_agent_id(pool_id)
    for aid, acfg in (config.get("agents") or {}).items():
        if not isinstance(acfg, dict):
            continue
        p_name = normalize_agent_id(str(acfg.get("account_pool") or ""))
        s_name = normalize_agent_id(str(acfg.get("dispatch_slot_for_pool") or ""))
        if norm_pool in (p_name, s_name):
            prov = agent_provider_id(config, aid) or aid
            h = provider_auth_identity_hash(config, prov)
            if h:
                return h
    return provider_auth_identity_hash(config, pool_id)

@_entrypoint
def _failure_streak_key(task_id: str, provider: str) -> str:
    return f"{task_id}:{provider}"

def _is_pause_entry_cleared(
    clearance: dict[str, Any] | None, pause_entry: dict[str, Any]
) -> bool:
    if not isinstance(clearance, dict) or not isinstance(pause_entry, dict):
        return False
    c_prov = normalize_agent_id(str(clearance.get("provider") or clearance.get("trigger_provider") or ""))
    p_prov = normalize_agent_id(str(pause_entry.get("provider") or pause_entry.get("trigger_provider") or ""))
    if c_prov and p_prov and c_prov != p_prov:
        return False

    c_at = str(clearance.get("cleared_at") or "")
    c_p_at = str(clearance.get("cleared_paused_at") or "")
    c_run = str(clearance.get("worker_run_id") or "")
    c_auth = str(clearance.get("auth_identity_hash") or "")

    p_at = str(pause_entry.get("paused_at") or "")
    p_run = str(pause_entry.get("worker_run_id") or "")
    p_auth = str(pause_entry.get("auth_identity_hash") or "")

    # Check auth identity match if both present
    if c_auth and p_auth and c_auth != p_auth:
        return False

    # A newer observation records the exact predecessor it replaced, including
    # legacy records without a logical clock. Clearing it also retires those
    # known predecessors, so their stale snapshots cannot resurrect a pause.
    predecessors = clearance.get("failure_predecessors")
    if isinstance(predecessors, list):
        identity = {key: pause_entry.get(key) for key in (
            "paused_at", "worker_run_id", "auth_identity_hash", "failure_epoch"
        )}
        if identity in predecessors:
            return True

    # Modern producers carry a durable, subsecond logical failure clock.
    # An older targeted clear cannot retire a later incident, even if the wall
    # clock moved backward. Legacy records retain their existing matching rules.
    c_epoch = clearance.get("failure_epoch")
    p_epoch = pause_entry.get("failure_epoch")
    if isinstance(c_epoch, int) and isinstance(p_epoch, int):
        if p_epoch != c_epoch:
            return p_epoch < c_epoch
    elif isinstance(p_epoch, int):
        if c_run and p_run and c_run != p_run:
            return False
        from runtime_state import provider_clearance_epoch
        if p_epoch > provider_clearance_epoch(clearance):
            return False

    # 1. Clearance targeted a specific pause timestamp
    if c_p_at:
        if p_at == c_p_at:
            if c_run and p_run and c_run != p_run:
                return False
            return True
        elif p_at < c_p_at:
            return True
        else:
            # Newer pause saved after the cleared pause epoch must not be cleared
            return False

    # 2. Clearance did not specify cleared_paused_at (blind clearance by cleared_at)
    if c_at:
        if p_at < c_at:
            return True
        elif p_at == c_at:
            if c_run and p_run and c_run == p_run:
                return True
            return False
        else:
            return False

    return False


def _record_clearance_tombstone(
    cleared_bucket: dict[str, Any],
    pause_id: str,
    entry: dict[str, Any] | None,
    auth_hash: str | None,
    cleared_at: str,
    *,
    trigger_provider: str | None = None,
    task_id: str | None = None,
    worker_run_id: str | None = None,
    clear_reason: str | None = None,
) -> dict[str, Any]:
    p_at = entry.get("paused_at") if isinstance(entry, dict) else None
    run_id = (entry.get("worker_run_id") if isinstance(entry, dict) else None) or worker_run_id
    t_id = (entry.get("task_id") if isinstance(entry, dict) else None) or task_id
    auth = (
        entry.get("auth_identity_hash")
        if isinstance(entry, dict) and entry.get("auth_identity_hash")
        else auth_hash
    )
    clearance: dict[str, Any] = {
        "provider": pause_id,
        "trigger_provider": trigger_provider or pause_id,
        "cleared_at": cleared_at,
        "cleared_paused_at": p_at,
        "auth_identity_hash": auth,
        "worker_run_id": run_id,
        "task_id": t_id,
    }
    if clear_reason:
        clearance["clear_reason"] = clear_reason
    if isinstance(entry, dict) and isinstance(entry.get("failure_epoch"), int):
        clearance["failure_epoch"] = entry["failure_epoch"]
        if isinstance(entry.get("failure_predecessors"), list):
            clearance["failure_predecessors"] = deepcopy(entry["failure_predecessors"])

    cleared_bucket[pause_id] = deepcopy(clearance)
    epoch_key = f"{pause_id}::{auth or '*'}::{run_id or '*'}::{p_at or '*'}::{cleared_at}"
    if "failure_epoch" in clearance:
        epoch_key += f"::{clearance['failure_epoch']}"
    cleared_bucket[epoch_key] = deepcopy(clearance)
    return clearance


@_entrypoint
def current_provider_dispatch_pause(
    state: dict[str, Any],
    provider: str | None,
    config: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    provider_id = normalize_agent_id(provider or "")
    if not provider_id:
        return None
    bucket = _dispatch_pause_bucket(state)
    cleared_bucket = _provider_guardrail_bucket(state).get("cleared_pauses") or {}
    group_id = provider_dispatch_group_id(config, provider) if config is not None else provider_id
    for pause_id in dict.fromkeys([group_id, provider_id]):
        entry = bucket.get(pause_id)
        if not isinstance(entry, dict):
            continue
        if any(
            _is_pause_entry_cleared(c, entry)
            for c in cleared_bucket.values()
            if isinstance(c, dict)
        ):
            bucket.pop(pause_id, None)
            continue
        if config is not None:
            recorded_identity = str(entry.get("auth_identity_hash") or "")
            current_identity = provider_auth_identity_hash(
                config,
                str(entry.get("trigger_provider") or pause_id),
            )
            if recorded_identity and current_identity and recorded_identity != current_identity:
                cleared_b = _provider_guardrail_bucket(state).setdefault("cleared_pauses", {})
                _record_clearance_tombstone(
                    cleared_b,
                    pause_id,
                    entry,
                    entry.get("auth_identity_hash"),
                    utc_now(),
                    trigger_provider=str(entry.get("trigger_provider") or pause_id),
                    clear_reason="provider account identity changed",
                )
                bucket.pop(pause_id, None)
                continue
        blocked_until = _parse_iso_utc(str(entry.get("blocked_until") or ""))
        now = datetime.now(UTC)
        if blocked_until is not None and blocked_until <= now:
            bucket.pop(pause_id, None)
            continue
        return entry
    return None

@_entrypoint
def provider_dispatch_paused(config: dict[str, Any], state: dict[str, Any], provider: str | None) -> bool:
    return current_provider_dispatch_pause(state, provider, config) is not None

@_entrypoint
def agent_dispatch_paused(config: dict[str, Any], state: dict[str, Any], agent_id: str | None) -> bool:
    if not agent_id:
        return False
    if agent_dispatch_disabled(config, agent_id):
        return True
    if current_provider_dispatch_pause(state, agent_id, config) is not None:
        return True
    agent = agent_config_for(config, agent_id)
    provider_id = str(agent.get("provider") or agent.get("id") or agent_id)
    return provider_dispatch_paused(config, state, provider_id)

@_entrypoint
def is_terminal_quota_failure_kind(kind: str | None) -> bool:
    return str(kind or "").strip().lower() == "quota_terminal"

@_entrypoint
def is_retryable_capacity_failure_kind(kind: str | None) -> bool:
    return str(kind or "").strip().lower() in {"capacity", "capacity_retryable"}

@_entrypoint
def is_auth_failure_kind(kind: str | None) -> bool:
    return str(kind or "").strip().lower() == "auth"

@_entrypoint
def is_provider_config_failure_kind(kind: str | None) -> bool:
    return str(kind or "").strip().lower() == "provider_config"

@_entrypoint
def is_provider_unavailable_failure_kind(kind: str | None) -> bool:
    return str(kind or "").strip().lower() == "provider_unavailable"

@_entrypoint
def is_interrupted_failure_kind(kind: str | None) -> bool:
    return str(kind or "").strip().lower() == "interrupted"

@_entrypoint
def should_pause_dispatch_for_failure_kind(kind: str | None) -> bool:
    return (
        is_terminal_quota_failure_kind(kind)
        or is_retryable_capacity_failure_kind(kind)
        or is_auth_failure_kind(kind)
        or is_provider_config_failure_kind(kind)
        or is_provider_unavailable_failure_kind(kind)
    )

@_entrypoint
def is_transient_infra_reason(reason: str | None) -> bool:
    if not reason:
        return False
    low = str(reason).lower()
    return any(marker in low for marker in _TRANSIENT_INFRA_REASON_MARKERS)

@_entrypoint
def _lookup_worker_record(state: dict[str, Any], worker_run_id: str | None) -> dict[str, Any] | None:
    run_id = str(worker_run_id or "").strip()
    if not run_id:
        return None
    worker = (state.get("workers") or {}).get(run_id)
    return worker if isinstance(worker, dict) else None

def _current_utc_now() -> datetime:
    sup = sys.modules.get("supervisor")
    if sup is not None:
        dt = getattr(sup, "datetime", datetime)
        if dt is not datetime and hasattr(dt, "now"):
            try:
                res = dt.now(UTC)
                if isinstance(res, datetime):
                    return res
            except Exception:
                pass
        un = getattr(sup, "utc_now", None)
        if un is not None:
            try:
                import common as _c
                if un != getattr(_c, "utc_now", None):
                    val = un()
                    if isinstance(val, str) and val:
                        parsed = _parse_iso_utc(val)
                        if parsed is not None:
                            return parsed
            except Exception:
                pass
    return datetime.now(UTC)


@_entrypoint
def mark_provider_dispatch_paused(
    config: dict[str, Any],
    state: dict[str, Any],
    provider: str | None,
    reason: str,
    *,
    task_id: str | None = None,
    worker_run_id: str | None = None,
    failure_kind: str | None = None,
    pause_kind: str | None = None,
    raw_ref: str | None = None,
    worker: dict[str, Any] | None = None,
) -> bool:
    worker_obj = worker if isinstance(worker, dict) else _lookup_worker_record(state, worker_run_id)
    # A clean exit proves nothing about the provider except when the provider's
    # own quota banner is the reason: pi reports its usage limit that way, and
    # refusing the pause here would relaunch the task into the same banner.
    if worker_log_scan_should_be_skipped(worker_obj) and not (
        zero_exit_run_may_report_quota_banner(worker_obj)
        and is_provider_quota_banner(config, provider, reason)
    ):
        return False
    settings = provider_guardrail_settings(config)
    provider_id = normalize_agent_id(provider or "")
    if not provider_id:
        return False
    pause_provider_id = provider_dispatch_group_id(config, provider) or provider_id
    now = _current_utc_now()
    effective_pause_kind = str(pause_kind or failure_kind or "").strip().lower()
    if not should_pause_dispatch_for_failure_kind(effective_pause_kind):
        return False
    if effective_pause_kind in {"auth", "provider_config", "provider_unavailable"}:
        if not settings.get("pause_on_auth_failure", True):
            return False
        # A missing CLI is an installation fault, not a capacity one, so it must
        # never feed model rotation -- there is no other pool to rotate onto. The
        # pause is deliberately finite: reinstalling the binary lets the lane
        # recover on its own, and if nobody does, it re-pauses and says so again
        # instead of failing silently forever.
        pause_seconds_key = {
            "provider_config": "provider_config_pause_seconds",
            "provider_unavailable": "provider_unavailable_pause_seconds",
        }.get(effective_pause_kind, "auth_pause_seconds")
    else:
        if not settings.get("pause_on_capacity_failure", True):
            return False
        pause_seconds_key = "quota_terminal_pause_seconds" if effective_pause_kind == "quota_terminal" else "capacity_pause_seconds"
    pause_seconds = max(60, int(settings.get(pause_seconds_key, 900)))
    processed_rotations = state.setdefault("provider_guardrails", {}).setdefault(
        "processed_model_rotation_failures", {}
    )
    rotation_run_id = str(worker_run_id or (worker or {}).get("run_id") or "").strip()
    if (
        rotation_run_id
        and model_rotation.rotation_enabled(config, provider_id)
        and rotation_run_id in processed_rotations
    ):
        return False
    # Antigravity model rotation: on a capacity/quota failure, if this provider
    # can rotate models (Gemini <-> Claude/GPT), record the exhausted pool and
    # keep dispatching on the other pool instead of hard-pausing. Only fall
    # through to a real pause when BOTH pools are exhausted.
    # `provider_unavailable` belongs with auth/provider_config, not with the
    # capacity kinds: rotation answers "this model pool is exhausted" by moving
    # to the other pool, but a missing binary means no pool is reachable at all.
    # Letting it rotate would keep dispatching into the exact sub-second failure
    # loop this kind exists to stop -- and on the rotation-enabled antigravity
    # providers that is most of the fleet.
    if effective_pause_kind not in {"auth", "provider_config", "provider_unavailable"} and model_rotation.rotation_enabled(config, provider_id):
        rotate_cooldown = min(int(pause_seconds), ROTATION_PROBE_COOLDOWN_SECONDS)
        # A real agy quota banner carries an authoritative reset countdown.
        # Persist it across task completion/review/reopen so another alias on
        # the same account does not probe Gemini prematurely.
        if effective_pause_kind == "quota_terminal":
            reset_seconds = model_rotation.parse_reset_seconds(reason)
            if reset_seconds is not None:
                rotate_cooldown = max(rotate_cooldown, reset_seconds)
        # Cool the pool this worker was DISPATCHED on, not whatever pool is
        # active now. Two concurrent Gemini workers failing on quota must cool
        # Gemini twice; without the dispatch-time binding the second one would
        # be attributed to Claude and falsely hard-pause the provider.
        dispatched_pool = model_rotation.worker_dispatched_pool(
            worker if isinstance(worker, dict) else _lookup_worker_record(state, worker_run_id)
        )
        rotate = model_rotation.record_exhaustion(
            config,
            provider_id,
            rotate_cooldown,
            reason=reason,
            pool=dispatched_pool,
        )
        if rotation_run_id:
            processed_rotations[rotation_run_id] = {
                "provider": provider_id,
                "task_id": task_id,
                "pool": rotate.get("exhausted_pool"),
                "processed_at": utc_now(),
            }
        write_activity_log(
            config,
            {
                "type": "antigravity_model_rotated",
                "provider": provider_id,
                "exhausted_pool": rotate.get("exhausted_pool"),
                "dispatched_pool": dispatched_pool,
                "pool_source": rotate.get("pool_source"),
                "next_pool": rotate.get("next_pool"),
                "both_exhausted": rotate.get("both_exhausted"),
                "message": rotate.get("message"),
            },
        )
        if not rotate.get("both_exhausted"):
            return False
    blocked_until = (now + timedelta(seconds=pause_seconds)).replace(microsecond=0)
    hinted_blocked_until: str | None = None
    hint_capped = False
    if effective_pause_kind == "quota_terminal":
        hinted = parse_quota_retry_hint(reason, now=now)
        if hinted is not None and hinted > blocked_until:
            hinted = hinted.replace(microsecond=0)
            hinted_blocked_until = hinted.isoformat().replace("+00:00", "Z")
            hint_max_seconds = int(settings.get("quota_terminal_hint_max_seconds", 0) or 0)
            if hint_max_seconds > 0:
                hint_cap = (now + timedelta(seconds=hint_max_seconds)).replace(microsecond=0)
                if hinted > hint_cap:
                    blocked_until = hint_cap
                    hint_capped = True
                else:
                    blocked_until = hinted
            else:
                blocked_until = hinted
    blocked_until_iso = blocked_until.isoformat().replace("+00:00", "Z")
    actual_pause_seconds = max(1, int((blocked_until - now).total_seconds()))
    bucket = _dispatch_pause_bucket(state)
    previous = bucket.get(pause_provider_id)
    from runtime_state import provider_clearance_epoch, provider_failure_epoch, provider_failure_identity
    failure_worker = worker if isinstance(worker, dict) else (_lookup_worker_record(state, worker_run_id) or {})
    auth_identity_hash = failure_worker.get("auth_identity_hash") or provider_auth_identity_hash(config, provider_id)
    previous_epoch = provider_failure_epoch(previous)
    # A formal clear removes the active pause, but its failure clock must not
    # reset. Retained matching clearances remain the clock floor across reloads.
    clearances = _provider_guardrail_bucket(state).get("cleared_pauses") or {}
    for clearance in clearances.values():
        if not isinstance(clearance, dict):
            continue
        cleared_provider = normalize_agent_id(str(
            clearance.get("provider") or clearance.get("trigger_provider") or ""
        ))
        if cleared_provider and cleared_provider != pause_provider_id:
            continue
        cleared_auth = clearance.get("auth_identity_hash")
        if cleared_auth and auth_identity_hash and cleared_auth != auth_identity_hash:
            continue
        previous_epoch = max(previous_epoch, provider_clearance_epoch(clearance))
    failure_epoch = max(
        provider_failure_epoch({"paused_at": now.isoformat()}),
        previous_epoch + 1,
    )
    predecessors = []
    if isinstance(previous, dict):
        prior = previous.get("failure_predecessors")
        predecessors = deepcopy(prior) if isinstance(prior, list) else []
        identity = provider_failure_identity(previous)
        if identity not in predecessors:
            predecessors.append(identity)
    summary = summarize_failure_reason(reason, pause_provider_id)
    changed = (
        not isinstance(previous, dict)
        or str(previous.get("blocked_until") or "") != blocked_until_iso
        or str(previous.get("summary") or "") != summary.get("summary")
        or str(previous.get("raw_ref") or "") != str(raw_ref or "")
        or previous.get("worker_run_id") != worker_run_id
        or previous.get("auth_identity_hash") != auth_identity_hash
    )
    bucket[pause_provider_id] = {
        "provider": pause_provider_id,
        "trigger_provider": provider_id,
        "paused_at": now.replace(microsecond=0).isoformat().replace("+00:00", "Z"),
        "failure_epoch": failure_epoch,
        "blocked_until": blocked_until_iso,
        "reason": summary.get("summary"),
        "summary": summary.get("summary"),
        "detail": summary.get("detail"),
        "failure_kind": failure_kind or summary.get("kind"),
        "pause_kind": effective_pause_kind or failure_kind or summary.get("kind"),
        "reset_after_seconds": actual_pause_seconds,
        "raw_ref": raw_ref,
        "task_id": task_id,
        "worker_run_id": worker_run_id,
    }
    if auth_identity_hash:
        bucket[pause_provider_id]["auth_identity_hash"] = auth_identity_hash
    if predecessors:
        bucket[pause_provider_id]["failure_predecessors"] = predecessors
    if hinted_blocked_until:
        bucket[pause_provider_id]["hint_blocked_until"] = hinted_blocked_until
        bucket[pause_provider_id]["hint_capped"] = hint_capped
    if changed:
        if effective_pause_kind == "quota_terminal":
            pause_description = "terminal quota failure"
        elif effective_pause_kind == "auth":
            pause_description = "authentication failure"
        else:
            pause_description = "capacity failure"
        write_activity_log(
            config,
            {
                "type": "provider_dispatch_paused",
                "provider": pause_provider_id,
                "trigger_provider": provider_id,
                "task_id": task_id,
                "worker_run_id": worker_run_id,
                "message": (
                    f"Paused new dispatches for {pause_provider_id} until {blocked_until_iso} after {pause_description}: "
                    f"{summary.get('summary')}"
                ),
                "raw_ref": raw_ref,
            },
        )
    if effective_pause_kind in {"quota_terminal", "auth", "provider_config", "provider_unavailable"}:
        mark_account_pool_cooldown(
            config,
            state,
            worker if isinstance(worker, dict) else _lookup_worker_record(state, worker_run_id),
            reason,
            failure_kind=effective_pause_kind,
            blocked_until=blocked_until,
        )
    return changed

@_entrypoint
def antigravity_pool_fallback_available(
    config: dict[str, Any],
    provider: str | None,
) -> bool:
    """Keep the logical owner while another Antigravity model pool can run."""
    provider_id = normalize_agent_id(provider or "")
    return model_rotation.fallback_pool_available(config, provider_id)

@_entrypoint
def clear_provider_dispatch_pause(config: dict[str, Any], state: dict[str, Any], provider: str | None) -> bool:
    provider_id = normalize_agent_id(provider or "")
    if not provider_id:
        return False
    pause_provider_id = provider_dispatch_group_id(config, provider_id) or provider_id
    bucket = _dispatch_pause_bucket(state)
    cleared_bucket = _provider_guardrail_bucket(state).setdefault("cleared_pauses", {})
    removed: list[tuple[str, dict[str, Any]]] = []
    cleared_at_iso = utc_now()
    for pause_id in dict.fromkeys([pause_provider_id, provider_id]):
        entry = bucket.pop(pause_id, None)
        if isinstance(entry, dict):
            removed.append((pause_id, entry))
        auth_hash = (
            entry.get("auth_identity_hash")
            if isinstance(entry, dict) and entry.get("auth_identity_hash")
            else provider_auth_identity_hash(config, pause_id)
        )
        _record_clearance_tombstone(
            cleared_bucket,
            pause_id,
            entry,
            auth_hash,
            cleared_at_iso,
            trigger_provider=provider_id,
        )
    for pause_id, entry in removed:
        write_activity_log(
            config,
            {
                "type": "provider_dispatch_resumed",
                "provider": pause_id,
                "task_id": entry.get("task_id"),
                "worker_run_id": entry.get("worker_run_id"),
                "message": f"Manually cleared dispatch pause for {pause_id}; dispatch is enabled again.",
                "raw_ref": entry.get("raw_ref"),
                "cleared_pause": entry,
            },
        )

    # Recover matching same-epoch cooldown account pools into canary mode
    target_pause_ids = set([pause_provider_id, provider_id])
    account_pools_bucket = _account_pool_runtime_bucket(state)
    target_pools: set[str] = set()

    for pool_name, pool_cfg in (config.get("account_pools") or {}).items():
        if not isinstance(pool_cfg, dict):
            continue
        pool_norm = normalize_agent_id(pool_name)
        if pool_norm in target_pause_ids or provider_dispatch_group_id(config, pool_norm) in target_pause_ids:
            target_pools.add(pool_name)
    for agent_name, agent_cfg in (config.get("agents") or {}).items():
        if not isinstance(agent_cfg, dict):
            continue
        agent_prov = agent_provider_id(config, agent_name)
        agent_group = provider_dispatch_group_id(config, agent_prov or agent_name)
        if agent_prov in target_pause_ids or agent_group in target_pause_ids or normalize_agent_id(agent_name) in target_pause_ids:
            pool_id, _ = account_pool_settings(config, agent_name)
            if pool_id:
                target_pools.add(pool_id)
            quota_group = agent_quota_group_id(config, agent_name)
            if quota_group:
                target_pools.add(quota_group)

    pools_recovered: list[str] = []
    recovered_auth_hashes: set[str] = set()
    allocated_canary_auths: set[str] = set()

    # Consider all target pools and any pools currently in cooldown in the bucket
    candidate_pools = list(dict.fromkeys(list(target_pools) + list(account_pools_bucket.keys())))

    for pool_id in candidate_pools:
        pool_entry = account_pools_bucket.get(pool_id)
        if not isinstance(pool_entry, dict):
            continue
        if str(pool_entry.get("state") or "").strip().lower() != "cooldown":
            continue

        # Preserve non-quota failures (e.g. auth failures, task errors)
        pool_failure_kind = str(pool_entry.get("failure_kind") or "").strip().lower()
        if pool_failure_kind and not (
            is_terminal_quota_failure_kind(pool_failure_kind)
            or is_retryable_capacity_failure_kind(pool_failure_kind)
        ):
            continue

        matched_clearance: dict[str, Any] | None = None
        for _, rem_pause in removed:
            rem_auth = rem_pause.get("auth_identity_hash")
            pool_auth = pool_entry.get("auth_identity_hash")
            rem_run = str(rem_pause.get("worker_run_id") or "")
            pool_run = str(pool_entry.get("last_worker_run_id") or "")
            rem_paused_at = str(rem_pause.get("paused_at") or "")
            pool_failure_at = str(pool_entry.get("last_failure_at") or "")

            # If pool_auth is missing, attempt provenance resolution
            if not pool_auth:
                if pool_run and rem_run and pool_run == rem_run:
                    if rem_auth:
                        pool_auth = rem_auth
                        pool_entry["auth_identity_hash"] = rem_auth
                elif pool_run and pool_run in state.get("workers", {}):
                    w = state["workers"][pool_run]
                    w_prov = w.get("provider") or w.get("logical_agent_id") or w.get("agent_id")
                    h = provider_auth_identity_hash(config, w_prov)
                    if h:
                        pool_auth = h
                        pool_entry["auth_identity_hash"] = h
                else:
                    for aid, acfg in (config.get("agents") or {}).items():
                        if isinstance(acfg, dict) and normalize_agent_id(str(acfg.get("account_pool") or "")) == normalize_agent_id(pool_id):
                            h = provider_auth_identity_hash(config, agent_provider_id(config, aid))
                            if h:
                                pool_auth = h
                                pool_entry["auth_identity_hash"] = h
                                break

            # If rem_auth is missing, attempt provenance resolution
            if not rem_auth and provider_id:
                h = provider_auth_identity_hash(config, provider_id)
                if h:
                    rem_auth = h

            # Positive auth verification:
            if rem_auth and pool_auth:
                if rem_auth != pool_auth:
                    continue
            elif not rem_auth and not pool_auth:
                # If both are absent, must have exact matching worker run ID
                if not (rem_run and pool_run and rem_run == pool_run):
                    continue
            else:
                # One has auth, one does not, and could not be resolved -> require exact run match
                if not (rem_run and pool_run and rem_run == pool_run):
                    continue

            # Positive failure epoch verification:
            epoch_matched = False
            if rem_run and pool_run:
                if rem_run == pool_run:
                    epoch_matched = True
                else:
                    epoch_matched = False
            elif rem_paused_at and pool_failure_at and rem_paused_at == pool_failure_at:
                if (rem_auth and pool_auth and rem_auth == pool_auth) or (pool_id in target_pools):
                    epoch_matched = True

            if not epoch_matched:
                continue

            matched_clearance = rem_pause
            break

        if matched_clearance is None:
            continue

        _, pool_cfg = account_pool_settings(config, pool_id)
        try:
            configured_limit = max(0, int(pool_cfg.get("max_concurrent", 1) or 0))
        except (TypeError, ValueError):
            configured_limit = quota_group_concurrency_limit(config, pool_id) or 0
        if pool_cfg.get("enabled") is False or configured_limit == 0 or str(pool_cfg.get("state") or "").lower() == "disabled":
            continue

        auth_hash = pool_entry.get("auth_identity_hash") or matched_clearance.get("auth_identity_hash")
        if auth_hash:
            recovered_auth_hashes.add(auth_hash)

        if auth_hash and auth_hash in allocated_canary_auths:
            canary_limit = 0
        else:
            canary_limit = min(1, configured_limit)
            if auth_hash and canary_limit > 0:
                allocated_canary_auths.add(auth_hash)

        pool_entry["state"] = "recovering"
        pool_entry["effective_concurrency"] = canary_limit
        pool_entry["generation"] = int(pool_entry.get("generation", 0) or 0) + 1
        pool_entry["last_probe_at"] = cleared_at_iso
        pool_entry["probe_attempts"] = int(pool_entry.get("probe_attempts", 0)) + 1
        pool_entry["recovery_reason"] = f"provider pause cleared for {provider_id}"
        pool_entry.pop("next_probe_at", None)
        pools_recovered.append(pool_id)

        write_activity_log(
            config,
            {
                "type": "account_pool_canary_started",
                "account_pool": pool_id,
                "provider": provider_id,
                "task_id": pool_entry.get("task_id"),
                "worker_run_id": pool_entry.get("last_worker_run_id"),
                "effective_concurrency": canary_limit,
                "message": (
                    f"Account pool {pool_id} cooldown cleared after provider pause reset; "
                    f"entering recovering canary state with concurrency {canary_limit}."
                ),
            },
        )

    # Shared-auth recovery/admission fence: ensure sibling pools on the same auth cannot bypass canary limit
    if recovered_auth_hashes:
        all_pool_ids = set(account_pools_bucket.keys()) | set((config.get("account_pools") or {}).keys())
        for acfg in (config.get("agents") or {}).values():
            if isinstance(acfg, dict):
                ap = str(acfg.get("account_pool") or "").strip()
                if ap:
                    all_pool_ids.add(ap)

        for p_id in all_pool_ids:
            if p_id in pools_recovered and account_pools_bucket.get(p_id, {}).get("effective_concurrency", 0) > 0:
                continue
            p_auth = None
            p_entry = account_pools_bucket.get(p_id)
            if isinstance(p_entry, dict):
                p_auth = p_entry.get("auth_identity_hash")
            if not p_auth:
                for aid, acfg in (config.get("agents") or {}).items():
                    if isinstance(acfg, dict) and normalize_agent_id(str(acfg.get("account_pool") or "")) == normalize_agent_id(p_id):
                        p_auth = provider_auth_identity_hash(config, agent_provider_id(config, aid))
                        if p_auth:
                            break
            if not p_auth:
                for p_name in (config.get("account_pools") or {}).keys():
                    if normalize_agent_id(p_name) == normalize_agent_id(p_id):
                        p_auth = provider_auth_identity_hash(config, p_name)
                        if p_auth:
                            break

            if p_auth in recovered_auth_hashes:
                if isinstance(p_entry, dict):
                    p_state = str(p_entry.get("state") or "").lower()
                    # Do NOT modify cooldown pools (which belong to a distinct newer failure or auth failure)
                    if p_state in {"healthy", "recovering"}:
                        p_entry["state"] = "recovering"
                        p_entry["effective_concurrency"] = 0
                        p_entry["generation"] = int(p_entry.get("generation", 0) or 0) + 1
                        p_entry["last_probe_at"] = cleared_at_iso
                        p_entry["recovery_reason"] = f"shared auth recovering via canary on {', '.join(pools_recovered)}"
                        p_entry["auth_identity_hash"] = p_auth
                else:
                    _, p_cfg = account_pool_settings(config, p_id)
                    if p_cfg.get("enabled") is not False and str(p_cfg.get("state") or "").lower() != "disabled":
                        account_pools_bucket[p_id] = {
                            "state": "recovering",
                            "effective_concurrency": 0,
                            "generation": 1,
                            "auth_identity_hash": p_auth,
                            "last_probe_at": cleared_at_iso,
                            "recovery_reason": f"shared auth recovering via canary on {', '.join(pools_recovered)}",
                        }

    return bool(removed or pools_recovered)


@_entrypoint
def expire_provider_dispatch_pauses(config: dict[str, Any], state: dict[str, Any]) -> bool:
    bucket = _dispatch_pause_bucket(state)
    if not bucket:
        return False
    cleared_bucket = _provider_guardrail_bucket(state).setdefault("cleared_pauses", {})
    now = datetime.now(UTC)
    expired: list[tuple[str, dict[str, Any], str]] = []
    for provider_id, entry in list(bucket.items()):
        if not isinstance(entry, dict):
            continue
        recorded_identity = str(entry.get("auth_identity_hash") or "")
        current_identity = provider_auth_identity_hash(
            config,
            str(entry.get("trigger_provider") or provider_id),
        )
        if recorded_identity and current_identity and recorded_identity != current_identity:
            expired.append((provider_id, dict(entry), "provider account identity changed"))
            _record_clearance_tombstone(
                cleared_bucket,
                provider_id,
                entry,
                entry.get("auth_identity_hash"),
                utc_now(),
                trigger_provider=str(entry.get("trigger_provider") or provider_id),
                clear_reason="provider account identity changed",
            )
            bucket.pop(provider_id, None)
            continue
        blocked_until = _parse_iso_utc(str(entry.get("blocked_until") or ""))
        if blocked_until is None or blocked_until > now:
            continue
        expired.append((provider_id, dict(entry), f"pause expired at {entry.get('blocked_until')}"))
        _record_clearance_tombstone(
            cleared_bucket,
            provider_id,
            entry,
            entry.get("auth_identity_hash"),
            utc_now(),
            trigger_provider=str(entry.get("trigger_provider") or provider_id),
            clear_reason=f"pause expired at {entry.get('blocked_until')}",
        )
        bucket.pop(provider_id, None)

    for provider_id, entry, resume_reason in expired:
        write_activity_log(
            config,
            {
                "type": "provider_dispatch_resumed",
                "provider": provider_id,
                "task_id": entry.get("task_id"),
                "worker_run_id": entry.get("worker_run_id"),
                "message": f"Dispatch pause for {provider_id} cleared because {resume_reason}; dispatch is enabled again.",
                "raw_ref": entry.get("raw_ref"),
            },
        )
    return bool(expired)

@_entrypoint
def record_task_failure_streak(
    state: dict[str, Any],
    worker: dict[str, Any],
    reason: str,
    *,
    failure_kind: str | None = None,
) -> int:
    task_id = str(worker.get("task_id") or "").strip()
    provider_id = normalize_agent_id(
        str(worker.get("logical_agent_id") or worker.get("agent_id") or worker.get("provider") or "")
    )
    if not task_id or not provider_id:
        return 0
    bucket = _task_failure_streak_bucket(state)
    key = _failure_streak_key(task_id, provider_id)
    # Environmental failures (quota/capacity/auth/provider-config) are provider-level
    # outages, not evidence the agent can't do THIS task. Counting them toward the
    # per-task failure-loop streak would permanently lock a task out of dispatch
    # after a transient quota/capacity crash (the whole provider is already paused
    # separately). Transient infra timeouts (reason text) are the same class: the
    # transport failed, not the task. Record telemetry but do NOT increment the streak.
    if should_pause_dispatch_for_failure_kind(failure_kind) or is_transient_infra_reason(reason):
        existing = dict(bucket.get(key) or {})
        existing.update(
            {
                "task_id": task_id,
                "provider": provider_id,
                "last_reason": reason,
                "last_failure_at": utc_now(),
                "last_failure_kind": failure_kind or str(existing.get("last_failure_kind") or ""),
                "last_environmental_failure_at": utc_now(),
            }
        )
        if existing.get("count"):
            bucket[key] = existing
        return int(existing.get("count", 0))
    record = dict(bucket.get(key) or {})
    count = int(record.get("count", 0)) + 1
    record.update(
        {
            "task_id": task_id,
            "provider": provider_id,
            "count": count,
            "last_reason": reason,
            "last_failure_at": utc_now(),
            "last_failure_kind": failure_kind or str(record.get("last_failure_kind") or ""),
        }
    )
    bucket[key] = record
    return count

@_entrypoint
def clear_task_failure_streak(
    state: dict[str, Any],
    *,
    task_id: str | None = None,
    provider: str | None = None,
    worker: dict[str, Any] | None = None,
) -> None:
    if worker is not None:
        task_id = str(worker.get("task_id") or task_id or "")
        provider = str(worker.get("logical_agent_id") or worker.get("agent_id") or worker.get("provider") or provider or "")
    task_id = str(task_id or "").strip()
    provider_id = normalize_agent_id(provider or "")
    if not task_id or not provider_id:
        return
    _task_failure_streak_bucket(state).pop(_failure_streak_key(task_id, provider_id), None)

@_entrypoint
def clear_task_failure_streaks_for_task(state: dict[str, Any], task_id: str | None) -> None:
    task_id = str(task_id or "").strip()
    if not task_id:
        return
    bucket = _task_failure_streak_bucket(state)
    for key in [item for item in bucket if item.startswith(f"{task_id}:")]:
        bucket.pop(key, None)

@_entrypoint
def resolve_task_progress_head(task_id: str | None) -> str | None:
    """Resolve the task branch HEAD without making dispatch depend on git availability."""
    task_id = str(task_id or "").strip()
    if not task_id:
        return None
    try:
        head = runtime_ai_status.resolve_task_sha(task_id)
    except Exception:
        return None
    return str(head).strip() if head else None


def _nonnegative_int(value: Any) -> int:
    try:
        return max(0, int(value or 0))
    except (TypeError, ValueError):
        return 0


@_entrypoint
def task_progress_snapshot(task: dict[str, Any] | None) -> dict[str, Any]:
    """Return durable task progress state; metadata, notes and assignments are not meaningful progress."""
    task = task if isinstance(task, dict) else {}
    task_id = str(task.get("id") or "").strip()
    head = (
        str(task.get("head") or "").strip() or None
        if "head" in task
        else resolve_task_progress_head(task_id)
    )
    pr_url = str(task.get("pr_url") or task.get("pr") or "").strip() or None
    artifacts = tuple(sorted(str(a) for a in (task.get("artifacts") or []) if str(a).strip()))
    return {
        "id": task_id,
        "head": head,
        "pr_url": pr_url,
        "artifacts": list(artifacts),
    }

@_entrypoint
def task_progress_fingerprint(task: dict[str, Any] | None) -> str:
    return json.dumps(task_progress_snapshot(task), sort_keys=True, ensure_ascii=True)

@_entrypoint
def worker_dispatch_task_snapshot(worker: dict[str, Any]) -> dict[str, Any]:
    request = worker.get("request_snapshot")
    if not isinstance(request, dict):
        return {}
    metadata = request.get("metadata")
    if not isinstance(metadata, dict):
        return {}
    task = metadata.get("task")
    return dict(task) if isinstance(task, dict) else {}

@_entrypoint
def worker_is_review_dispatch(worker: dict[str, Any]) -> bool:
    request = worker.get("request_snapshot")
    reason = str(request.get("reason") or "") if isinstance(request, dict) else ""
    normalized = reason.strip().lower()
    return normalized == REASON_REVIEW_READY or normalized == "status:review"

@_entrypoint
def task_claims_ready_without_handoff(task: dict[str, Any]) -> bool:
    if str(task.get("status") or "").strip().lower() == "review":
        return False
    next_step = str(task.get("next") or "").strip()
    return bool(next_step and any(pattern.search(next_step) for pattern in READY_WITHOUT_HANDOFF_PATTERNS))

@_entrypoint
def successful_worker_exit_outcome(
    worker: dict[str, Any],
    current_task: dict[str, Any] | None,
    *,
    terminal_statuses: set[str],
    local_handoff_verified: bool = False,
) -> str:
    """Classify a zero-exit worker by its durable task-board postcondition.

    Task progress is read from origin, so a sealed unpublished commit is
    invisible to it; only the caller's ``terminal_local_handoff`` proof can
    credit one. It sits after the ready-without-submission refusal and never
    reaches a reviewer or a board status, and the boot path does not pass it.
    """
    task = current_task if isinstance(current_task, dict) else {}
    status = str(task.get("status") or "").strip().lower()
    terminal_statuses = {str(value).lower() for value in terminal_statuses}
    if status in terminal_statuses:
        return "lifecycle_complete"
    if worker_is_review_dispatch(worker):
        if status in {"in_progress", "todo", "blocked"}:
            return "review_decided"
        note = runtime_ai_status.current_pre_review(task)
        dispatched = worker_dispatch_task_snapshot(worker)
        if (note and not dispatched.get("pre_review_at")
                and dispatched.get("review_head") == note["binding"]["remote_sha"]
                and normalize_agent_id(str(dispatched.get("reviewer") or ""))
                == normalize_agent_id(str(note["binding"]["reviewer"]))):
            return "review_decided"
        return "no_progress"
    if status == "review":
        return "lifecycle_complete"
    if task_claims_ready_without_handoff(task):
        return "no_progress"
    dispatched = worker_dispatch_task_snapshot(worker)
    if not dispatched:
        return "no_progress"
    if task_progress_fingerprint(dispatched) != task_progress_fingerprint(task):
        return "incremental_progress"
    return "incremental_progress" if local_handoff_verified else "no_progress"

@_entrypoint
def worker_retry_settings(config: dict[str, Any], provider: str | None) -> dict[str, Any]:
    retry = dict(config.get("worker_retry", {}) or {})
    if provider:
        retry.update(provider_config(config, provider).get("retry", {}) or {})
    retry.setdefault("enabled", True)
    retry.setdefault("max_attempts", 5)
    retry.setdefault("backoff_schedule_seconds", [5, 15, 30, 60, 120])
    retry.setdefault("jitter_seconds", 3)
    retry.setdefault(
        "transient_error_patterns",
        [
            "429",
            "resource_exhausted",
            "rate limit",
            "rate limited",
            "timed out",
            "etimedout",
            "econnreset",
            "temporarily unavailable",
            "try again later",
            "server overloaded",
            "deadline exceeded",
        ],
    )
    retry.setdefault("fallback_mode", "file_inbox")
    return retry

@_entrypoint
def worker_reassignment_settings(config: dict[str, Any]) -> dict[str, Any]:
    settings = dict(config.get("worker_reassignment", {}) or {})
    settings.setdefault("enabled", True)
    settings.setdefault("after_attempts", 2)
    settings.setdefault("reassign_on_terminal_failure", True)
    default_eligible_statuses: list[str] = []
    ready_settings = ready_dispatch_settings(config)
    for key in ("owned_statuses", "review_statuses", "finalize_statuses"):
        for value in ready_settings.get(key, []) or []:
            normalized = str(value).strip().lower()
            if normalized and normalized not in default_eligible_statuses:
                default_eligible_statuses.append(normalized)
    settings.setdefault("eligible_statuses", default_eligible_statuses or ["todo", "in_progress", "review", "review_approved"])
    default_fallbacks = {
        "Claude": ["Claude2", "Claude3", "Codex", "Codex2", "Codex6", "Antigravity", "Antigravity2", "Antigravity3"],
        "Claude2": ["Claude", "Claude3", "Codex", "Codex2", "Codex6", "Antigravity", "Antigravity2", "Antigravity3"],
        "Claude3": ["Claude2", "Claude", "Codex", "Codex2", "Codex6", "Antigravity", "Antigravity2", "Antigravity3"],
        "Antigravity": ["Antigravity2", "Antigravity3", "Antigravity4", "Antigravity5", "Antigravity6", "Antigravity7", "Codex2", "Codex", "Codex6", "Claude2", "Claude"],
        "Antigravity2": ["Antigravity", "Antigravity3", "Antigravity4", "Antigravity5", "Antigravity6", "Antigravity7", "Codex2", "Codex", "Codex6", "Claude2", "Claude"],
        "Antigravity3": ["Antigravity4", "Antigravity5", "Antigravity6", "Antigravity7", "Antigravity2", "Antigravity", "Codex6", "Codex2", "Codex", "Claude2", "Claude"],
        "Antigravity4": ["Antigravity3", "Antigravity5", "Antigravity6", "Antigravity7", "Antigravity2", "Antigravity", "Codex6", "Codex2", "Codex", "Claude2", "Claude"],
        "Antigravity5": ["Antigravity6", "Antigravity7", "Antigravity4", "Antigravity3", "Antigravity2", "Antigravity", "Codex6", "Codex2", "Codex", "Claude2", "Claude"],
        "Antigravity6": ["Antigravity5", "Antigravity7", "Antigravity4", "Antigravity3", "Antigravity2", "Antigravity", "Codex6", "Codex2", "Codex", "Claude2", "Claude"],
        "Antigravity7": ["Antigravity6", "Antigravity5", "Antigravity4", "Antigravity3", "Antigravity2", "Antigravity", "Codex6", "Codex2", "Codex", "Claude2", "Claude"],
        "Codex": ["Codex2", "Codex6", "Codex3", "Codex4", "Codex5", "Codex7", "Codex8", "Codex9", "Claude", "Claude2", "Antigravity", "Antigravity2"],
        "Codex2": ["Codex", "Codex6", "Codex3", "Codex4", "Codex5", "Codex7", "Codex8", "Codex9", "Claude", "Claude2", "Antigravity", "Antigravity2"],
        "Codex3": ["Codex2", "Codex6", "Codex", "Codex4", "Codex5", "Codex7", "Codex8", "Codex9", "Claude", "Claude2", "Antigravity"],
        "Codex4": ["Codex2", "Codex6", "Codex", "Codex3", "Codex5", "Codex7", "Codex8", "Codex9", "Claude", "Claude2", "Antigravity"],
        "Codex5": ["Codex6", "Codex2", "Codex", "Codex8", "Codex9", "Claude", "Claude2", "Antigravity3", "Antigravity4"],
        "Codex6": ["Codex2", "Codex", "Codex8", "Codex9", "Claude2", "Claude", "Antigravity3", "Antigravity7"],
        "Codex7": ["Codex6", "Codex2", "Codex", "Codex8", "Codex9", "Claude", "Claude2", "Antigravity"],
        "Codex8": ["Codex9", "Codex6", "Codex2", "Codex", "Claude2", "Claude", "Antigravity3", "Antigravity7"],
        "Codex9": ["Codex8", "Codex6", "Codex2", "Codex", "Claude2", "Claude", "Antigravity3", "Antigravity7"],
        "CodexCoordinator": ["Codex6", "Codex2", "Codex", "Codex8", "Codex9", "Claude2", "Claude", "Antigravity7"],
        "Gemini": ["Gemini2", "Codex", "Codex2", "Claude", "Claude2", "Antigravity", "Antigravity2"],
        "Gemini2": ["Gemini", "Codex", "Codex2", "Claude", "Claude2", "Antigravity", "Antigravity2"],
        "Copilot": ["Codex", "Codex2", "Claude", "Claude2", "Antigravity", "Antigravity2"],
        "Grok": ["Codex", "Codex2", "Claude"],
    }
    settings.setdefault("owner_fallbacks", default_fallbacks)
    settings.setdefault("reviewer_fallbacks", default_fallbacks)
    return settings


@_entrypoint
def review_churn_settings(config: dict[str, Any]) -> dict[str, Any]:
    """Shared cross-provider policy for repeated reviewer rejections."""
    raw = worker_reassignment_settings(config).get("review_churn")
    settings = dict(raw) if isinstance(raw, dict) else {}
    settings.setdefault("enabled", True)
    settings.setdefault("reassign_after_reopens", 2)
    settings.setdefault("eligible_statuses", ["todo", "in_progress"])
    settings.setdefault("require_different_account_pool", True)
    return settings

@_entrypoint
@_entrypoint
def get_agent_reassignment_candidates(
    config: dict[str, Any],
    failing_agent: str,
    role: str = "owner",
    task: dict[str, Any] | None = None,
) -> list[str]:
    mapping_key = "reviewer_fallbacks" if role == "reviewer" else "owner_fallbacks"
    configured_mapping = worker_reassignment_settings(config).get(mapping_key, {})
    explicit = normalized_mapping_values(configured_mapping, failing_agent)

    candidates: list[str] = []
    seen: set[str] = set()

    for item in explicit:
        name = str(item or "").strip()
        if name and name not in seen and not is_human_gate_agent(name):
            candidates.append(name)
            seen.add(name)

    if candidates:
        return candidates

    failing_norm = str(failing_agent or "").strip()
    if failing_norm:
        seen.add(failing_norm)

    failing_agent_cfg = (config.get("agents", {}) or {}).get(normalize_agent_id(failing_norm))
    if isinstance(failing_agent_cfg, dict) and agent_is_dispatch_slot(failing_agent_cfg):
        target_agent = str(failing_agent_cfg.get("dispatch_slot_for") or "").strip()
        if target_agent:
            target_disp = display_name_for(config, target_agent) or target_agent
            if target_disp and target_disp not in seen and not is_human_gate_agent(target_disp):
                candidates.append(target_disp)
                seen.add(target_disp)
        target_pool = str(failing_agent_cfg.get("dispatch_slot_for_pool") or failing_agent_cfg.get("account_pool") or "").strip()
        if target_pool:
            for ag_id, ag in (config.get("agents", {}) or {}).items():
                if isinstance(ag, dict) and not agent_is_dispatch_slot(ag):
                    if str(ag.get("account_pool") or "").strip() == target_pool:
                        ag_disp = display_name_for(config, ag_id) or ag_id
                        if ag_disp and ag_disp not in seen and not is_human_gate_agent(ag_disp):
                            candidates.append(ag_disp)
                            seen.add(ag_disp)

    known_names = sorted(list(known_agent_display_names(config)))
    default_pool = [
        "Antigravity", "Antigravity2", "Antigravity3", "Antigravity4", "Antigravity5", "Antigravity6", "Antigravity7",
        "Codex", "Codex2", "Codex3", "Codex4", "Codex5", "Codex6", "Codex7", "Codex8", "Codex9", "CodexCoordinator",
        "Claude", "Claude2", "Claude3", "Gemini", "Gemini2", "Copilot"
    ]
    for agent_item in default_pool:
        if agent_item not in known_names:
            known_names.append(agent_item)

    family_prefix = re.sub(r"\d+$", "", failing_norm, flags=re.IGNORECASE)
    same_family: list[str] = []
    other_family: list[str] = []

    for name in known_names:
        if name in seen or is_human_gate_agent(name):
            continue
        if family_prefix and name.casefold().startswith(family_prefix.casefold()):
            same_family.append(name)
        else:
            other_family.append(name)

    for name in same_family + other_family:
        if name not in seen:
            candidates.append(name)
            seen.add(name)

    return candidates

@_entrypoint
def normalized_mapping_values(mapping: dict[str, Any], key: str) -> list[str]:
    target = (key or "").strip().casefold()
    for candidate_key, values in mapping.items():
        if str(candidate_key).strip().casefold() != target:
            continue
        return [str(value).strip() for value in list(values or []) if str(value).strip()]
    return []

@_entrypoint
def known_agent_display_names(config: dict[str, Any]) -> set[str]:
    return {
        str(agent.get("display_name") or agent.get("name") or agent_id).strip()
        for agent_id, agent in (config.get("agents", {}) or {}).items()
        if not agent_is_dispatch_slot(agent if isinstance(agent, dict) else {})
        and str(agent.get("display_name") or agent.get("name") or agent_id).strip()
    }

@_entrypoint
def sidecar_only_agent_names(config: dict[str, Any]) -> set[str]:
    return {
        str(agent_name).strip()
        for agent_name in ready_dispatch_settings(config).get("sidecar_only_agents", []) or []
        if str(agent_name).strip()
    }

@_entrypoint
def disabled_dispatch_agent_keys(config: dict[str, Any]) -> set[str]:
    keys: set[str] = set()
    agents = config.get("agents", {}) or {}
    for raw_value in ready_dispatch_settings(config).get("disabled_agents", []) or []:
        raw = str(raw_value or "").strip()
        if not raw:
            continue
        keys.add(raw.casefold())
        normalized = normalize_agent_id(raw)
        if normalized:
            keys.add(normalized.casefold())
        agent = agents.get(normalized) if normalized else None
        if not isinstance(agent, dict):
            continue
        display = str(agent.get("display_name") or agent.get("name") or normalized).strip()
        provider = str(agent.get("provider") or "").strip()
        if display:
            keys.add(display.casefold())
        if provider:
            keys.add(provider.casefold())
            provider_id = normalize_agent_id(provider)
            if provider_id:
                keys.add(provider_id.casefold())
    return keys

@_entrypoint
def agent_dispatch_disabled(config: dict[str, Any], agent_name: str | None) -> bool:
    name = str(agent_name or "").strip()
    if not name:
        return False
    keys = disabled_dispatch_agent_keys(config)
    if name.casefold() in keys:
        return True
    agent_id = normalize_agent_id(name)
    if agent_id and agent_id.casefold() in keys:
        return True
    agents_cfg = config.get("agents", {}) or {}
    agent = agents_cfg.get(agent_id) or agents_cfg.get(name)
    if not isinstance(agent, dict):
        for candidate in agents_cfg.values():
            if isinstance(candidate, dict) and str(candidate.get("display_name") or candidate.get("name") or "").casefold() == name.casefold():
                agent = candidate
                break
    if isinstance(agent, dict):
        if agent.get("enabled") is False or agent.get("disabled") is True or str(agent.get("status") or "").lower() in {"disabled", "unavailable"}:
            return True
        display = str(agent.get("display_name") or agent.get("name") or agent_id).strip()
        provider = str(agent.get("provider") or "").strip()
        if provider:
            prov_cfg = provider_config(config, provider)
            if isinstance(prov_cfg, dict) and (prov_cfg.get("enabled") is False or prov_cfg.get("disabled") is True):
                return True
        return bool(
            (display and display.casefold() in keys)
            or (provider and provider.casefold() in keys)
            or (provider and normalize_agent_id(provider).casefold() in keys)
        )
    return False

@_entrypoint
def agent_can_take_task(
    config: dict[str, Any],
    agent_name: str | None,
    task: dict[str, Any] | None,
    *,
    role: str | None = None,
    allow_pending_review_churn: bool = False,
    status: dict[str, Any] | None = None,
) -> bool:
    name = str(agent_name or "").strip()
    if not name:
        return False
    normalized = normalize_agent_id(name)
    agent = (config.get("agents", {}) or {}).get(normalized) if isinstance(config.get("agents"), dict) else None
    if isinstance(agent, dict) and agent_is_dispatch_slot(agent):
        return False
    # A task may contain historical/coordinator labels that are not worker
    # identities (for example CodexCoordinator).  Treat those labels as
    # invalid for automatic execution so normalization can select a real,
    # registered fallback instead of silently considering the task eligible.
    known_names = {item.casefold() for item in known_agent_display_names(config)}
    if name.casefold() not in known_names:
        return False
    if agent_dispatch_disabled(config, name):
        return False
    if not isinstance(task, dict):
        # No task to read a `task_class` from. Role-wide rules -- the ones that
        # say a role belongs to a provider regardless of what the work is --
        # still apply; class-scoped ones cannot be evaluated and are skipped
        # rather than guessed at.
        return not role_provider_block_reason(config, name, role=role, task_class=None)
    # This is the shared eligibility predicate for owned dispatch, helper
    # claims, and quota failover. A non-dispatchable or human-gate task must
    # never become executable merely because an automated lane is idle.
    if (
        task_is_human_gate(task)
        or runtime_ai_status.task_unresolved_human_or_independent_gate_reason(task)
        or bool(task.get("non_dispatchable"))
    ):
        return False
    has_open_blocker = False
    has_pending_non_worker_handoff = False
    if str(task.get("status") or "").strip().lower() in {"todo", "in_progress"}:
        waiting_for = str(task.get("waiting_for") or "").strip()
        if task.get("human_continuation_approval") is not None or (
            waiting_for
            and (
                is_human_gate_agent(waiting_for)
                or waiting_for in runtime_ai_status.NON_WORKER_ACTORS
            )
        ):
            return False
        has_open_blocker, has_pending_non_worker_handoff = _task_active_board_obligations(
            config,
            task,
            status=status,
        )
        if has_open_blocker or has_pending_non_worker_handoff:
            return False
    # A task whose substantive review churn or unadjudicated note/update has
    # not yet been handed off (e.g. deferred on CAS conflict or temporary
    # candidate saturation) must not be dispatched back to its failing owner
    # or a helper while awaiting handoff. Alternative candidate selection opts
    # in via `allow_pending_review_churn=True`.
    if (
        not allow_pending_review_churn
        and _review_churn_task_state(
            config,
            task,
            open_blockers=has_open_blocker,
            pending_non_worker_handoff=has_pending_non_worker_handoff,
            status=status,
        ).pending_handoff
    ):
        return False
    failed_owners = _active_review_churn_epoch_failed_owners(config, task)
    if (
        failed_owners
        and role != ROLE_REVIEWER
        and normalized in failed_owners
        and (
            role == ROLE_HELPER
            or normalized != normalize_agent_id(str(task.get("owner") or ""))
        )
    ):
        return False
    # Role/provider eligibility is asked here, once, for every lane that can
    # take work: initial assignment, repair, failover, churn rotation and
    # helper claims all funnel through this predicate. Putting it anywhere else
    # would mean one of those paths could still hand review to a lane the
    # policy excludes.
    if role_provider_block_reason(config, name, role=role, task=task):
        return False
    # A capacity sidecar works only in the owner lane selected for its parent,
    # which is the owner it was created with. If that lane is unavailable the
    # sidecar waits; no repair or failover may move it to an unselected provider.
    if (
        role != "reviewer"
        and is_capacity_sidecar(task)
        and normalize_agent_id(name) != normalize_agent_id(str(task.get("owner") or ""))
    ):
        return False
    if task_is_sidecar(task):
        return True
    return name not in sidecar_only_agent_names(config)

@_entrypoint
def agent_open_task_counts(
    config: dict[str, Any],
    status: dict[str, Any] | None = None,
    role: str = "owner",
) -> dict[str, int]:
    """Count the open tasks each agent currently has assigned in the given role ("owner" or "reviewer").

    Reassignment picked the first name off a hardcoded pool, and "Antigravity"
    is first in that pool and is always viable, so it won. Observed on
    2026-08-08: Antigravity owned 23 open tasks while Antigravity2 through
    Antigravity7 held 3, 6, 3, 4, 3 and 4 -- six idle lanes behind one queue.
    A task has at most one active worker, so concentration translates directly
    into serialised throughput even when other account-pool slots are idle.
    """

    status = status if isinstance(status, dict) else load_status(config)
    open_statuses = {s.lower() for s in AGENT_OPEN_TASK_STATUSES}
    field = "reviewer" if str(role or "").lower() == "reviewer" else "owner"
    counts: dict[str, int] = {}
    for task in status.get("tasks", []) or []:
        if not isinstance(task, dict):
            continue
        if str(task.get("status") or "").lower() not in open_statuses:
            continue
        agent = normalize_agent_id(str(task.get(field) or ""))
        if agent:
            counts[agent] = counts.get(agent, 0) + 1
    return counts

#: Where the single owner-provider preference group is configured. It lives
#: under `ready_dispatcher` because it answers the same question that block
#: already answers -- which lane should take this work next -- rather than
#: introducing a second scheduler with its own settings.
OWNER_PROVIDER_PREFERENCE_KEY = "owner_provider_preference"
#: The preference is an implementation-lane policy. Deployment/integration
#: classes such as `runtime_release`, review work, `human_gate` approvals and
#: `sidecar` helpers keep whatever owner the existing rules choose.
DEFAULT_OWNER_PREFERENCE_TASK_CLASSES = ["implementation", "remediation", "documentation"]
#: Statuses whose owner is frozen no matter how the fleet is configured.
#: Entering `review_approved` pins an exact reviewed PR head, and closeout from
#: there is read-only with respect to the branch, so the owner is not a choice
#: about who should implement -- it is the identity of whoever already did.
#: Kept as a name here, derived from the leaf definition the freeze predicate
#: itself reads, so the two cannot drift apart.
DEFAULT_OWNER_PREFERENCE_FROZEN_STATUSES = list(DEFAULT_FROZEN_CLOSEOUT_STATUSES)


@_entrypoint
def owner_provider_preference_settings(config: dict[str, Any]) -> dict[str, Any]:
    """Return the owner-provider preference block with its defaults applied.

    `preferred_providers` deliberately defaults to empty: an operator who has
    not configured a group gets exactly the previous selector behaviour, and
    the whole preference path -- including its capacity probe -- stays off.
    """
    raw = (config.get("ready_dispatcher", {}) or {}).get(OWNER_PROVIDER_PREFERENCE_KEY, {}) or {}
    settings = dict(raw) if isinstance(raw, dict) else {}
    settings.setdefault("enabled", True)
    settings.setdefault("preferred_providers", [])
    settings.setdefault("task_classes", list(DEFAULT_OWNER_PREFERENCE_TASK_CLASSES))
    return settings


@_entrypoint
def preferred_owner_provider_ids(config: dict[str, Any]) -> set[str]:
    settings = owner_provider_preference_settings(config)
    if settings.get("enabled") is False:
        return set()
    values = settings.get("preferred_providers")
    if isinstance(values, str):
        values = [values]
    return {
        normalize_agent_id(str(value))
        for value in list(values or [])
        if normalize_agent_id(str(value))
    }


@_entrypoint
def agent_provider_identity_ids(config: dict[str, Any], agent_name: str | None) -> set[str]:
    """Every configured provider/adapter id that names the model behind an agent.

    A display name is not model identity. `Antigravity2` runs on the
    `antigravity2` provider alias, whose `delivery_mode` and whose agent
    `adapter` are both `antigravity`; guessing from the name would either miss
    that alias or start matching on spelling. Resolving through the configured
    provider entry keeps the preference group a statement about providers.

    The body lives in `dispatch_policy` so the hard role/provider gate and this
    soft preference read identity from one resolver, and so the canonical CLI
    can ask the same question without importing the supervisor. This wrapper
    keeps the name in the supervisor scope its callers already use.
    """
    return dispatch_policy_agent_provider_identity_ids(config, agent_name)


@_entrypoint
def agent_is_preferred_owner_provider(config: dict[str, Any], agent_name: str | None) -> bool:
    preferred = preferred_owner_provider_ids(config)
    if not preferred:
        return False
    return bool(agent_provider_identity_ids(config, agent_name) & preferred)


@_entrypoint
def task_closeout_owner_is_frozen(config: dict[str, Any], task: dict[str, Any] | None) -> bool:
    """Whether an approved or merging head has already fixed this task's owner.

    The body lives in `dispatch_policy` as `task_closeout_is_frozen`, because the
    hard role/provider gate needs the same exemption this preference does: on a
    frozen closeout neither one is choosing who should do the work. Keeping one
    definition is what stops the two from disagreeing about when a head is
    pinned.
    """
    return task_closeout_is_frozen(config, task)


@_entrypoint
def owner_preference_applies_to_task(
    config: dict[str, Any],
    task: dict[str, Any] | None,
    role: str = "owner",
) -> bool:
    """Whether the owner preference may influence this selection at all.

    Reviewer selection, human gates and non-dispatchable records are outside
    the policy by construction, and a caller that cannot show the task cannot
    show its `task_class` either -- so the preference stays off rather than
    guessing that an unknown task is implementation work.

    A frozen closeout is outside it for a stronger reason: there the preference
    would not be choosing an implementer at all, it would be handing somebody
    else's reviewed commit to a lane that never wrote it. Ordinary owned work
    that has not been approved keeps its normal fallback.
    """
    if str(role or "").lower() != "owner":
        return False
    if not preferred_owner_provider_ids(config):
        return False
    if not isinstance(task, dict):
        return False
    if (
        task_is_human_gate(task)
        or runtime_ai_status.task_unresolved_human_or_independent_gate_reason(task)
        or bool(task.get("non_dispatchable"))
    ):
        return False
    if task_closeout_owner_is_frozen(config, task):
        return False
    task_class = str(task.get("task_class") or "").strip().lower()
    if not task_class:
        return False
    values = owner_provider_preference_settings(config).get("task_classes")
    if isinstance(values, str):
        values = [values]
    eligible = {str(value).strip().lower() for value in list(values or []) if str(value).strip()}
    return task_class in eligible


@_entrypoint
def dispatch_slot_loads(config: dict[str, Any], state: dict[str, Any] | None) -> dict[str, list[int]] | None:
    """Active-plus-undelivered dispatch load per logical agent, or None.

    This is the ready dispatcher's own accounting (`agent_dispatch_loads`), not
    a second one: it counts running workers and queue events that have not been
    delivered yet. None means "not measurable from here" -- no runtime state,
    or no readable event queue -- which callers must treat as "no known
    capacity" rather than as an empty lane.
    """
    if not isinstance(state, dict):
        return None
    try:
        return agent_dispatch_loads(config, state, active_worker_statuses(config))
    except (KeyError, OSError, TypeError, ValueError):
        return None


@_entrypoint
def dispatch_pool_usage(config: dict[str, Any], state: dict[str, Any] | None) -> dict[str, int] | None:
    """Active-plus-pending dispatch count per real account pool, or None.

    `dispatch_slot_loads` answers "how busy is this logical agent". That is a
    different question from "can this real account start another process" the
    moment aliases share one pool: Antigravity, Antigravity2 and Antigravity3
    are three logical agents on one account, so five queue events targeting
    Antigravity2 leave Antigravity's own load at zero while the shared pool has
    nothing left to run.

    Both halves are the ready dispatcher's own quota accounting rather than a
    second one, and `queued_quota_group_counts` already drops queue events whose
    worker is counted as active -- so a single dispatch is never charged twice.
    None means "not measurable from here", which callers must treat as no known
    capacity rather than as an idle pool.
    """
    if not isinstance(state, dict):
        return None
    try:
        # `queued_quota_group_counts` answers "zero pending" for a queue it
        # never read: `load_jsonl` returns [] for a missing file, and that is
        # indistinguishable from an idle pool. Resolving the configured path is
        # not enough to tell those apart -- a path can be set and point at
        # nothing -- so the queue is opened here. Reading it is still
        # `load_event_queue`'s job; this only establishes that there is
        # something readable to read, which is what "measured zero" requires.
        # Missing, unreadable, or not a file all raise OSError and become None.
        with config_path(config, "event_queue").open("rb"):
            pass
        active = active_quota_group_counts(config, state, active_worker_statuses(config))
        pending = queued_quota_group_counts(config, state)
    except (KeyError, OSError, TypeError, ValueError):
        return None
    usage: dict[str, int] = {}
    for counts in (active, pending):
        for group_id, count in (counts or {}).items():
            try:
                usage[group_id] = usage.get(group_id, 0) + int(count)
            except (TypeError, ValueError):
                return None
    return usage


@_entrypoint
def account_pool_physical_capacity(config: dict[str, Any], agent_name: str | None) -> int:
    """How many workers can run at once on the real account behind this agent.

    `agent_dispatch_capacity` answers this for one logical name, but its answer
    is neither additive across a pool nor a per-name budget:
    `logical_worker_slot_ids` resolves every alias sharing an account onto the
    same `dispatch_slot_for_pool` slots, so Antigravity, Antigravity2 and
    Antigravity3 each report five while five processes exist between them.
    Counting the distinct slot identities once is what turns three answers of
    five into the single physical ceiling of five.

    A logical agent that declares no slots contributes itself, which is exactly
    the one process `agent_dispatch_capacity` grants it. A genuinely unpooled
    configuration therefore gets one slot per identity and its pool ceiling is
    the sum of the per-agent ones, so it can never bind tighter than the check
    that was already there; the pool bound only bites where slots are shared.
    """
    pool_id = agent_quota_group_id(config, agent_name)
    if not pool_id:
        return 0
    agents = config.get("agents", {}) or {}
    members = [
        normalize_agent_id(name)
        for name, agent in agents.items()
        if not agent_is_dispatch_slot(agent if isinstance(agent, dict) else {})
        and agent_quota_group_id(config, name) == pool_id
    ]
    agent_id = normalize_agent_id(agent_name or "")
    # An agent absent from `agents` still occupies its own process; without this
    # it would report a capacity of zero and be permanently unpreferred.
    if agent_id and agent_id not in members and not agent_is_dispatch_slot(agents.get(agent_id)):
        members.append(agent_id)
    slots: set[str] = set()
    for member in members:
        if not member:
            continue
        slots.update(logical_worker_slot_ids(config, member) or [member])
    return len(slots)


@_entrypoint
def account_pool_has_free_dispatch_slot(
    config: dict[str, Any],
    state: dict[str, Any] | None,
    agent_name: str | None,
    pool_usage: dict[str, int] | None,
) -> bool:
    """Whether the real account behind this agent can start another worker.

    `agent_auto_dispatch_block_reason` does not already answer this. It compares
    the pool's *active* workers against the limit, so a pool whose last slots
    are spoken for by undelivered queue events still passes it, and it skips the
    comparison entirely whenever the effective limit is falsy.

    Two independent ceilings bound one account and the lower one is the truth:
    how many processes it has (`account_pool_physical_capacity`) and how many it
    is currently permitted to use (`account_pool_effective_concurrency`). A
    dynamic quota is not a grant of hardware -- a pool of five slots allowed ten
    can still only run five -- and an absent quota is not an absent pool, which
    is why the missing limit is answered by the slot count rather than by yes.
    """
    if pool_usage is None:
        return False
    agent_id = normalize_agent_id(agent_name or "")
    if not agent_id:
        return False
    quota_group = agent_quota_group_id(config, agent_id)
    if not quota_group:
        # No resolvable account is no evidence about a shared budget.
        return False
    effective_limit = account_pool_effective_concurrency(config, state, agent_id)
    # 0 is a stated answer, not a missing one: a disabled, paused, exhausted or
    # cooled-down pool reports it, and reading it as "no limit" would prefer the
    # one lane that certainly cannot run.
    if effective_limit is not None and effective_limit <= 0:
        return False
    ceiling = account_pool_physical_capacity(config, agent_id)
    if ceiling <= 0:
        # A pool with no countable process is not an idle one.
        return False
    if effective_limit is not None:
        ceiling = min(ceiling, effective_limit)
    return pool_usage.get(quota_group, 0) < ceiling


@_entrypoint
def agent_has_free_dispatch_slot(
    config: dict[str, Any],
    agent_name: str | None,
    loads: dict[str, list[int]] | None,
    *,
    state: dict[str, Any] | None,
    pool_usage: dict[str, int] | None,
) -> bool:
    """Whether a worker for this agent could actually start right now.

    Open task count is board bookkeeping, not capacity. An agent holding nine
    open tasks with two idle slots can start immediately; an agent holding one
    open task with its only slot busy cannot.

    Its own slots are not the whole of capacity either. The logical agent and
    the account pool behind it are two independent ceilings and the lower one
    decides, so both are asked here. Dispatch pauses and account-pool lifecycle
    blocks stay where they are -- every candidate reaching this point has
    already passed `agent_auto_dispatch_block_reason` -- but that check counts
    only active workers, which is why the shared-pool arithmetic cannot be
    inherited from it. The final dispatcher still repeats both checks before it
    queues anything.
    """
    if loads is None:
        return False
    agent_id = normalize_agent_id(agent_name or "")
    if not agent_id:
        return False
    used = len(loads.get(display_name_for(config, agent_id), []) or [])
    if used >= agent_dispatch_capacity(config, agent_id):
        return False
    return account_pool_has_free_dispatch_slot(config, state, agent_id, pool_usage)


@_entrypoint
def owner_preference_ranks(
    config: dict[str, Any],
    agent_names: list[str],
    *,
    state: dict[str, Any] | None,
    task: dict[str, Any] | None,
    role: str = "owner",
) -> dict[str, int]:
    """Rank 0 for a preferred-provider owner with a free slot, 1 for everyone else.

    Both owner selection paths -- `first_viable_agent` and the paused-owner
    failover in `dispatch_engine.reassign_unavailable_reviewers` -- rank through
    this one function, so they cannot drift into two different preferences. The
    rank is only ever a leading sort key: everything after it stays whatever the
    caller already did, and a rank of 1 for every candidate reproduces the
    previous ordering exactly.
    """
    names = [str(name) for name in agent_names]
    if not owner_preference_applies_to_task(config, task, role):
        return dict.fromkeys(names, 1)
    loads = dispatch_slot_loads(config, state)
    pool_usage = dispatch_pool_usage(config, state)
    if loads is None or pool_usage is None:
        # Preferring a lane whose capacity cannot be measured would move work
        # onto an agent that may have nothing free to run it. Both pictures are
        # taken once per selection so every candidate is ranked against the same
        # instant, and so the shared pool is counted once rather than per name.
        return dict.fromkeys(names, 1)
    return {
        name: (
            0
            if agent_is_preferred_owner_provider(config, name)
            and agent_has_free_dispatch_slot(
                config, name, loads, state=state, pool_usage=pool_usage
            )
            else 1
        )
        for name in names
    }


@_entrypoint
def first_viable_agent(
    config: dict[str, Any],
    preferred: list[str],
    exclude: set[str],
    *,
    state: dict[str, Any] | None = None,
    task: dict[str, Any] | None = None,
    provider_report: dict[str, Any] | None = None,
    status: dict[str, Any] | None = None,
    balance_load: bool = True,
    role: str = "owner",
    exclude_pools: set[str] | None = None,
    allow_pending_review_churn: bool = False,
) -> str | None:
    known = known_agent_display_names(config)
    seen: set[str] = set()
    viable: list[str] = []
    excluded_pool_ids = {normalize_agent_id(pool) for pool in (exclude_pools or set()) if normalize_agent_id(pool)}
    excluded_agent_ids = set(exclude) | {normalize_agent_id(ex) for ex in exclude if normalize_agent_id(ex)}
    for candidate in preferred:
        name = str(candidate or "").strip()
        if not name or name in seen or name in exclude or normalize_agent_id(name) in excluded_agent_ids:
            continue
        seen.add(name)
        if is_human_gate_agent(name):
            continue
        if name in known:
            block_reason = agent_auto_dispatch_block_reason(
                config, state, name, provider_report=provider_report
            )
            if block_reason:
                continue
            if agent_account_pool_id(config, name) in excluded_pool_ids:
                continue
            if task is not None and not agent_can_take_task(
                config,
                name,
                task,
                role=role,
                allow_pending_review_churn=allow_pending_review_churn,
                status=status,
            ):
                continue
            # The pool exclusions above are the caller's; whether this name may
            # review the submitted work at all is the common source rule's, the
            # same one dispatch readiness and the approval ask. A raw pool
            # lookup resolves an id that another agent also displays as its
            # name to one pool and admits it; the common rule refuses it.
            if task is not None and role == "reviewer" and review_source_block_reason(config, task, name):
                continue
            viable.append(name)

    if not viable:
        return None
    if len(viable) == 1 or not balance_load:
        return viable[0]

    # Every name here already passed the same viability checks, so choosing
    # among them is free. Take the least loaded and keep the caller's ordering
    # as the tie-break, which preserves the configured preference whenever the
    # load is equal.
    #
    # The owner preference group leads that ordering, and only for owners with a
    # genuinely free slot. Load balancing alone cannot express "this provider
    # should implement" -- a busy-but-idle-slotted Antigravity lane always sorts
    # behind a Codex lane holding one fewer open task -- while a bare reordering
    # of the fallback list cannot either, because load is compared before order.
    counts = agent_open_task_counts(config, status, role=role)
    ranks = owner_preference_ranks(config, viable, state=state, task=task, role=role)
    return min(
        viable,
        key=lambda name: (
            ranks.get(name, 1),
            counts.get(normalize_agent_id(name), 0),
            viable.index(name),
        ),
    )

@_entrypoint
def has_configured_reassignment_candidates(
    config: dict[str, Any],
    preferred: list[str],
    exclude: set[str],
    *,
    task: dict[str, Any] | None = None,
    exclude_pools: set[str] | None = None,
    role: str = "owner",
    allow_pending_review_churn: bool = False,
    status: dict[str, Any] | None = None,
) -> bool:
    """Whether any *role-eligible* alternative is configured for this search.

    Callers use this to tell "the lane is momentarily busy, wait" apart from
    "there is nobody who could ever take this, block". That distinction is what
    keeps a role restricted to one provider waiting for that provider instead of
    escalating to a human the moment it is saturated -- so this has to apply the
    same role filter `first_viable_agent` applies, or a policy-excluded lane
    would be counted as an alternative that will never actually be selected.
    """
    known = known_agent_display_names(config)
    seen: set[str] = set()
    excluded_pool_ids = {normalize_agent_id(pool) for pool in (exclude_pools or set()) if normalize_agent_id(pool)}
    for candidate in preferred:
        name = str(candidate or "").strip()
        if not name or name in seen or name in exclude:
            continue
        seen.add(name)
        if is_human_gate_agent(name):
            continue
        if name in known:
            if agent_account_pool_id(config, name) in excluded_pool_ids:
                continue
            if not agent_can_take_task(
                config,
                name,
                task,
                role=role,
                allow_pending_review_churn=allow_pending_review_churn,
                status=status,
            ):
                continue
            if task is not None and role == "reviewer" and review_source_block_reason(config, task, name):
                continue
            return True
    return False

@_entrypoint
def agent_auto_dispatch_block_reason(
    config: dict[str, Any],
    state: dict[str, Any] | None,
    agent_id: str | None,
    provider_report: dict[str, Any] | None = None,
) -> str | None:
    """Return a human-readable reason when an agent must not receive auto dispatch."""
    normalized_agent = normalize_agent_id(agent_id or "")
    if not normalized_agent:
        return "missing target agent"
    dispatch_paused = (
        agent_dispatch_paused(config, state, normalized_agent)
        if state is not None
        else agent_dispatch_disabled(config, normalized_agent)
    )
    if dispatch_paused:
        return f"dispatch is paused or disabled for {display_name_for(config, normalized_agent) or normalized_agent}"
    if state is not None:
        pool_block_reason = account_pool_dispatch_block_reason(config, normalized_agent, runtime_state=state)
        if pool_block_reason:
            return pool_block_reason
    settings = ready_dispatch_settings(config)
    active_statuses = active_worker_statuses(config)
    if state is not None:
        quota_limit = account_pool_effective_concurrency(config, state, normalized_agent)
        quota_group = agent_quota_group_id(config, normalized_agent)
        if quota_limit is not None and quota_group:
            active_quota_counts = active_quota_group_counts(config, state, active_statuses)
            active_count = active_quota_counts.get(quota_group, 0)
            if active_count >= quota_limit:
                return (
                    f"quota group {quota_group} already has {active_count}/{quota_limit} "
                    "active worker(s)"
                )
    agent = (config.get("agents", {}) or {}).get(normalized_agent)
    provider_key = str((agent or {}).get("provider") or normalized_agent)
    config_block_reason = provider_runtime_config_block_reason(config, provider_key)
    if config_block_reason:
        return config_block_reason
    if not provider_report:
        return None

    provider_id = normalize_agent_id(
        provider_key
    )
    agent_capability = ((provider_report.get("agent_adapters") or {}).get(normalized_agent) or {})
    provider_capability = (
        ((provider_report.get("providers") or {}).get(provider_key) or {})
        or ((provider_report.get("providers") or {}).get(provider_id) or {})
    )

    if agent_capability:
        if not agent_capability.get("supported", True):
            notes = str(agent_capability.get("notes") or "").strip()
            return notes or f"{normalized_agent} adapter is not supported"
        if agent_capability.get("can_auto_deliver") is False:
            notes = str(agent_capability.get("notes") or "").strip()
            return notes or f"{normalized_agent} cannot auto-deliver in the current workspace"

    if provider_capability:
        if provider_capability.get("local_cli_worker_supported") is False:
            return f"{provider_id} local CLI worker is not ready"
        if provider_capability.get("supports_auto_approve") is False:
            return f"{provider_id} does not currently support auto-approved dispatch"
        if provider_capability.get("config_valid") is False:
            return str(provider_capability.get("config_error") or f"{provider_id} provider config is invalid")
        if provider_capability.get("auth_ready") is False:
            return f"{provider_id} authentication is not ready"

    if state is not None and settings.get("worker_os_duplicate_guard", True):
        slot_ids = logical_worker_slot_ids(config, normalized_agent)
        if slot_ids:
            occupied_slots = {
                slot_id: refs
                for slot_id in slot_ids
                if (refs := active_worker_refs_for_agent_id(state, slot_id, active_statuses))
            }
            if len(occupied_slots) >= len(slot_ids):
                slot_summary = ", ".join(
                    f"{slot_id}=PID:{'/'.join(refs)}" for slot_id, refs in sorted(occupied_slots.items())
                )
                display_name = display_name_for(config, normalized_agent) or normalized_agent
                return (
                    f"{display_name} all dispatch slots already have live worker process(es) "
                    f"{slot_summary}; skipping dispatch to avoid duplicate workers"
                )
            return None

        if agent and agent_is_dispatch_slot(agent):
            slot_refs = active_worker_refs_for_agent_id(state, normalized_agent, active_statuses)
            if slot_refs:
                display_name = display_name_for(config, normalized_agent) or normalized_agent
                return (
                    f"{display_name} slot {normalized_agent} already has live worker process(es) "
                    f"PID={','.join(slot_refs)}; skipping dispatch to avoid duplicate workers"
                )
            return None

        display_name = display_name_for(config, normalized_agent) or normalized_agent
        live_pids = scan_live_worker_pids_by_agent().get(display_name, [])
        if live_pids:
            return (
                f"{display_name} already has live worker process(es) "
                f"PID={','.join(str(p) for p in sorted(set(live_pids)))}; "
                "skipping dispatch to avoid duplicate workers"
            )

    return None

@_entrypoint
def auto_dispatch_block_is_temporary_capacity(reason: str | None) -> bool:
    normalized = str(reason or "").lower()
    return any(
        marker in normalized
        for marker in (
            "quota group",
            "already has live worker",
            "all dispatch slots",
            "slot",
        )
    )

@_entrypoint
def write_status_snapshot_if_current(config: dict[str, Any], status: dict[str, Any]) -> bool:
    # Keep this direct call-text footprint for existing line-based supervisor tests.
    # write_json(status_path, status)
    return status_transition.write_status_snapshot_if_current(config, status)

@_entrypoint
def sync_status_pipeline(config: dict[str, Any]) -> bool:
    return status_transition.sync_status_pipeline(config)

@_entrypoint
def commit_canonical_task_transition(config: dict[str, Any], status: dict[str, Any]) -> bool:
    return status_transition.commit_canonical_task_transition(config, status)

@_entrypoint
def sync_dispatched_task_status(config: dict[str, Any], event: dict[str, Any]) -> bool:
    return status_transition.sync_dispatched_task_status(config, event)

@_entrypoint
def sync_preempted_task_status(config: dict[str, Any], worker: dict[str, Any]) -> bool:
    return status_transition.sync_preempted_task_status(config, worker)

@_entrypoint
def persist_task_reassignment(
    config: dict[str, Any],
    *,
    task_id: str,
    new_owner: str,
    new_reviewer: str,
    message: str,
    new_status: str | None = None,
    new_waiting_for: str | None = None,
    handoff_to: str | None = None,
    handoff_from: str | None = None,
    resolve_open_blockers: bool = False,
    task_updates: dict[str, Any] | None = None,
    status_snapshot: dict[str, Any] | None = None,
) -> bool:
    if status_snapshot is not None:
        # Recovery was authorized against this exact board. Do not load a new
        # board and resolve blockers which appeared after that decision. The
        # existing canonical CAS rejects any concurrent writer's revision.
        if not status_snapshot.get(STATUS_WRITE_REVISION_FIELD):
            return False
        status = deepcopy(status_snapshot)
    else:
        status = load_status(config)
    tasks = status.get("tasks", []) or []
    timestamp = utc_now()
    task = next((item for item in tasks if item.get("id") == task_id), None)
    if task is None:
        return False

    # A durable internal/human blocker names a decision maker, not a worker
    # slot. Assignment normalization must not redirect that wait to the owner
    # just because the recipient is deliberately not dispatchable. The native
    # decision transaction, not scheduler metadata repair, owns its resolution.
    if (
        task.get("status") == "blocked"
        and new_waiting_for
        and new_waiting_for != task.get("waiting_for")
        and task.get("waiting_for") in runtime_ai_status.NON_WORKER_ACTORS
        and any(
            blocker.get("task_id") == task_id
            and blocker.get("status") == "open"
            and blocker.get("waiting_for") == task.get("waiting_for")
            for blocker in status.get("blockers", []) or []
            if isinstance(blocker, dict)
        )
    ):
        return False

    old_owner = str(task.get("owner") or "")
    old_reviewer = str(task.get("reviewer") or "")
    task["owner"] = new_owner
    task["reviewer"] = new_reviewer
    if new_status:
        task["status"] = new_status
        if str(new_status).lower() == "todo":
            task.pop("waiting_for", None)
    if new_waiting_for:
        task["waiting_for"] = new_waiting_for
    task["last_update"] = timestamp
    task["assignment_note"] = message
    if isinstance(task_updates, dict):
        task.update(task_updates)
    # Reassignment is coordination metadata, not resolution of an external
    # gate.  Preserve the actionable blocker text until the task is explicitly
    # moved out of blocked; otherwise dashboards claim the assignment changed
    # while hiding the dataset/approval/deployment action still required.
    if str(task.get("status") or "").lower() != "blocked" or new_status:
        task["next"] = message

    if resolve_open_blockers:
        for blocker in status.get("blockers", []) or []:
            if blocker.get("task_id") != task_id or blocker.get("status") == "resolved":
                continue
            blocker["status"] = "resolved"
            blocker["resolved_at"] = timestamp
            blocker["resolution_ref"] = f"scheduler_reassignment:{task_id}"

    for handoff in status.get("handoffs", []) or []:
        if handoff.get("task_id") != task_id or handoff.get("status") == "done":
            continue
        target = str(handoff.get("to") or "")
        if target in {old_owner, old_reviewer} and target not in {new_owner, new_reviewer}:
            handoff["status"] = "done"
            handoff["resolved_at"] = timestamp

    if new_status == "blocked" and new_waiting_for:
        # Use the native blocker shape in the same version-checked transaction
        # as the task and handoff. A task-only blocked label is not sufficient
        # for the existing decision manager to identify the outstanding wait.
        status.setdefault("blockers", []).append(
            {
                "task_id": task_id,
                "owner": old_owner,
                "waiting_for": new_waiting_for,
                "message": message,
                "status": "open",
                "created_at": timestamp,
            }
        )

    if handoff_to:
        status.setdefault("handoffs", []).append(
            {
                "task_id": task_id,
                "from": handoff_from or old_owner or old_reviewer or new_owner,
                "to": handoff_to,
                "message": message,
                "status": "pending",
                "created_at": timestamp,
            }
        )

    committed = commit_canonical_task_transition(config, status)
    if committed and status_snapshot is not None:
        status_transition.sync_status_snapshot_dict(config, status_snapshot, deepcopy(status))
    return committed


_ADJUDICATING_ACTIVITY_TYPES = frozenset(
    {
        "assign",
        "start",
        "progress",
        "reopen",
        "handoff",
        "re_review",
        "review_submission",
        "review_approved",
        "restore_approved",
        "done",
        "done_tooling",
        "superseded",
        "human_continuation_approval_consumed",
        "review_churn_reassigned",
        "review_churn_supervisor_recovery",
        "review_churn_supervisor_decision_wait",
        "task_reassigned",
        "task_owner_reassigned",
        "task_reviewer_reassigned",
        "task_dispatch_synced",
    }
)

_ACTIVITY_LOG_NOTE_CACHE: dict[
    str,
    tuple[
        tuple[int, int, int],
        dict[str, tuple[int, str, str, str]],
        dict[str, tuple[int, str, str]],
    ],
] = {}


_RECENT_BOARD_SNAPSHOTS: dict[
    str,
    tuple[tuple[int, int, int] | None, dict[str, Any]],
] = {}


def _status_file_stamp(
    config: dict[str, Any],
) -> tuple[str, tuple[int, int, int] | None] | None:
    paths = config.get("paths")
    if not isinstance(paths, dict) or not paths.get("status_file"):
        return None
    try:
        path = config_path(config, "status_file")
    except (KeyError, TypeError, ValueError):
        return None
    try:
        st = path.stat()
        return str(path), (st.st_ino, st.st_mtime_ns, st.st_size)
    except OSError:
        return str(path), None


def _remember_board_snapshot(
    config: dict[str, Any],
    board: dict[str, Any] | None,
) -> None:
    if not isinstance(board, dict):
        return
    stamped = _status_file_stamp(config)
    if stamped is None:
        return
    key, stamp = stamped
    _RECENT_BOARD_SNAPSHOTS[key] = (stamp, board)
    if len(_RECENT_BOARD_SNAPSHOTS) > 32:
        _RECENT_BOARD_SNAPSHOTS.pop(next(iter(_RECENT_BOARD_SNAPSHOTS)))


def _board_snapshot_for_task_gates(
    config: dict[str, Any],
    *,
    task: dict[str, Any] | None = None,
    status: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    if isinstance(status, dict):
        _remember_board_snapshot(config, status)
        return status
    stamped = _status_file_stamp(config)
    if stamped is None:
        return None
    key, stamp = stamped
    if isinstance(task, dict):
        cached = _RECENT_BOARD_SNAPSHOTS.get(key)
        if cached is not None and cached[0] == stamp:
            tasks_path = str((config.get("schema") or {}).get("tasks_path") or "tasks")
            if any(item is task for item in (cached[1].get(tasks_path) or ())):
                return cached[1]
    loaded = load_status(config)
    if isinstance(loaded, dict):
        _RECENT_BOARD_SNAPSHOTS[key] = (stamp, loaded)
        if len(_RECENT_BOARD_SNAPSHOTS) > 32:
            _RECENT_BOARD_SNAPSHOTS.pop(next(iter(_RECENT_BOARD_SNAPSHOTS)))
        return loaded
    return {}


def _blocker_is_active_obligation(
    config: dict[str, Any],
    blocker: dict[str, Any],
    *,
    known_worker_names: set[str] | None = None,
) -> bool:
    if str(blocker.get("status") or "").strip().lower() == "resolved":
        return False
    if runtime_ai_status.task_unresolved_human_or_independent_gate_reason(blocker):
        return True
    if str(blocker.get("kind") or "").strip():
        return True
    waiting_for = str(blocker.get("waiting_for") or "").strip()
    if not waiting_for:
        return True
    if is_human_gate_agent(waiting_for) or waiting_for in runtime_ai_status.NON_WORKER_ACTORS:
        return True
    workers = (
        known_worker_names
        if known_worker_names is not None
        else {item.casefold() for item in known_agent_display_names(config)}
    )
    return waiting_for.casefold() not in workers


def _task_active_board_obligations(
    config: dict[str, Any],
    task: dict[str, Any] | None,
    *,
    status: dict[str, Any] | None = None,
) -> tuple[bool, bool]:
    if not isinstance(task, dict):
        return False, False
    schema = config.get("schema", {}) or {}
    task_id_field = str(schema.get("task_id_field") or "id")
    task_id = str(task.get(task_id_field) or task.get("id") or "").strip()
    if not task_id:
        return False, False
    board = _board_snapshot_for_task_gates(config, task=task, status=status)
    if not isinstance(board, dict):
        return False, False
    known_worker_names = {item.casefold() for item in known_agent_display_names(config)}
    has_open_blocker = any(
        str(blocker.get("task_id") or "").strip() == task_id
        and _blocker_is_active_obligation(
            config,
            blocker,
            known_worker_names=known_worker_names,
        )
        for blocker in (board.get("blockers") or [])
        if isinstance(blocker, dict)
    )
    has_pending_non_worker_handoff = any(
        str(handoff.get("task_id") or "").strip() == task_id
        and str(handoff.get("status") or "").strip().lower() != "done"
        and (
            is_human_gate_agent(str(handoff.get("to") or ""))
            or str(handoff.get("to") or "").strip() in runtime_ai_status.NON_WORKER_ACTORS
        )
        for handoff in (board.get("handoffs") or [])
        if isinstance(handoff, dict)
    )
    return has_open_blocker, has_pending_non_worker_handoff


def _load_activity_log_note_index(
    config: dict[str, Any],
) -> tuple[dict[str, tuple[int, str, str, str]], dict[str, tuple[int, str, str]]]:
    paths = config.get("paths")
    if not isinstance(paths, dict) or not paths.get("activity_log"):
        return {}, {}
    try:
        log_path = config_path(config, "activity_log")
        st = log_path.stat()
    except (KeyError, TypeError, ValueError, OSError):
        return {}, {}
    stamp = (st.st_ino, st.st_mtime_ns, st.st_size)
    cache_key = str(log_path)
    cached = _ACTIVITY_LOG_NOTE_CACHE.get(cache_key)
    if cached is not None and cached[0] == stamp:
        return cached[1], cached[2]
    pending_notes: dict[str, tuple[int, str, str, str]] = {}
    last_adjudicating: dict[str, tuple[int, str, str]] = {}
    try:
        with log_path.open("r", encoding="utf-8", errors="replace") as fh:
            for line_idx, raw_line in enumerate(fh, start=1):
                line = raw_line.strip()
                if not line:
                    continue
                try:
                    entry = json.loads(line)
                except (ValueError, TypeError):
                    continue
                if not isinstance(entry, dict):
                    continue
                tid = str(entry.get("task_id") or "").strip()
                if not tid:
                    continue
                ev_type = str(entry.get("type") or "").strip()
                ev_agent = str(entry.get("agent") or "").strip()
                ev_ts = str(entry.get("ts") or "").strip()
                if ev_type == "note" and ev_agent != "Orchestrator":
                    pending_notes[tid] = (
                        line_idx,
                        ev_ts,
                        ev_agent,
                        str(entry.get("message") or "").strip(),
                    )
                elif (ev_type == "note" and ev_agent == "Orchestrator") or ev_type in _ADJUDICATING_ACTIVITY_TYPES:
                    pending_notes.pop(tid, None)
                    last_adjudicating[tid] = (line_idx, ev_ts, ev_type)
    except OSError:
        return {}, {}
    _ACTIVITY_LOG_NOTE_CACHE[cache_key] = (stamp, pending_notes, last_adjudicating)
    return pending_notes, last_adjudicating


def _latest_orchestrator_resolution_dt(
    config: dict[str, Any],
    task_id: str,
    *,
    task: dict[str, Any] | None = None,
    status: dict[str, Any] | None = None,
) -> datetime | None:
    board = _board_snapshot_for_task_gates(config, task=task, status=status)
    if not isinstance(board, dict):
        return None
    latest: datetime | None = None
    for blocker in board.get("blockers") or []:
        if not isinstance(blocker, dict):
            continue
        if (
            str(blocker.get("task_id") or "").strip() == task_id
            and str(blocker.get("status") or "").strip().lower() == "resolved"
            and str(blocker.get("waiting_for") or "").strip() == "Orchestrator"
        ):
            dt = parse_iso_timestamp(str(blocker.get("resolved_at") or "").strip())
            if dt is not None and (latest is None or dt > latest):
                latest = dt
    for handoff in board.get("handoffs") or []:
        if not isinstance(handoff, dict):
            continue
        if (
            str(handoff.get("task_id") or "").strip() == task_id
            and str(handoff.get("status") or "").strip().lower() == "done"
            and str(handoff.get("to") or "").strip() == "Orchestrator"
        ):
            dt = parse_iso_timestamp(str(handoff.get("resolved_at") or "").strip())
            if dt is not None and (latest is None or dt > latest):
                latest = dt
    return latest


def _unadjudicated_task_note_event(
    config: dict[str, Any],
    task: dict[str, Any],
    *,
    status: dict[str, Any] | None = None,
) -> tuple[str, str, str]:
    """Return ``(event_key, source, evidence)`` for an unadjudicated note or post-continuation update."""
    schema = config.get("schema", {}) or {}
    task_id_field = str(schema.get("task_id_field") or "id")
    task_id = str(task.get(task_id_field) or task.get("id") or "").strip()
    if not task_id:
        return "", "", ""

    pending_notes, last_adjudicating = _load_activity_log_note_index(config)
    recorded_key = str(task.get("review_churn_decision_event_key") or "").strip()

    pending = pending_notes.get(task_id)
    if pending is not None:
        line_idx, note_ts, _note_agent, note_msg = pending
        event_key = f"note:{line_idx}:{note_ts}"
        if recorded_key == event_key:
            return "", "", ""
        resolved_dt = _latest_orchestrator_resolution_dt(config, task_id, task=task, status=status)
        note_dt = parse_iso_timestamp(note_ts)
        if resolved_dt is not None and note_dt is not None and resolved_dt > note_dt:
            return "", "", ""
        return event_key, "note", note_msg or str(task.get("next") or "").strip()

    if str(task.get("status") or "").strip().lower() == "todo":
        consumed_at = str(task.get("review_churn_continuation_consumed_at") or "").strip()
        last_update = str(task.get("last_update") or "").strip()
        consumed_dt = parse_iso_timestamp(consumed_at)
        last_dt = parse_iso_timestamp(last_update)
        if consumed_dt is not None and last_dt is not None and last_dt > consumed_dt:
            event_key = f"post_continuation:{last_update}"
            if recorded_key == event_key:
                return "", "", ""
            for ts_field in ("review_churn_decision_at", "review_churn_last_reassigned_at"):
                field_dt = parse_iso_timestamp(str(task.get(ts_field) or "").strip())
                if field_dt is not None and field_dt >= last_dt:
                    return "", "", ""
            last_adj = last_adjudicating.get(task_id)
            if last_adj is not None:
                _adj_line, adj_ts, adj_type = last_adj
                if adj_type != "human_continuation_approval_consumed":
                    adj_dt = parse_iso_timestamp(adj_ts)
                    if adj_dt is not None and adj_dt >= last_dt:
                        return "", "", ""
            resolved_dt = _latest_orchestrator_resolution_dt(config, task_id, task=task, status=status)
            if resolved_dt is not None and resolved_dt >= last_dt:
                return "", "", ""
            return event_key, "post_continuation_update", str(task.get("next") or "").strip()

    return "", "", ""


def _active_review_churn_epoch_failed_owners(
    config: dict[str, Any],
    task: dict[str, Any] | None,
) -> set[str]:
    """Return normalized failed owners from the active review-churn epoch."""
    if not isinstance(task, dict) or not review_churn_settings(config).get("enabled", True):
        return set()
    try:
        reopen_count = substantive_review_reopen_count(task)
        raw_last_reassigned = max(0, int(task.get("review_churn_reassigned_at_count", 0) or 0))
    except (TypeError, ValueError):
        return set()
    if reopen_count <= 0 or raw_last_reassigned > reopen_count:
        return set()
    failed: set[str] = set()
    raw_epoch_failed = task.get("review_churn_epoch_failed_owners")
    if isinstance(raw_epoch_failed, list):
        for item in raw_epoch_failed:
            norm = normalize_agent_id(str(item or ""))
            if norm:
                failed.add(norm)
    prev_owner = normalize_agent_id(str(task.get("review_churn_previous_owner") or ""))
    if prev_owner:
        failed.add(prev_owner)
    return failed


class _ReviewChurnTaskState(NamedTuple):
    eligible: bool
    reopen_count: int
    raw_last_reassigned: int
    last_reassigned_count: int
    raw_decision_count: int
    is_reset: bool
    churn_due: bool
    has_unhandled_reopen: bool
    evidence: str
    decision_event_key: str
    decision_evidence: str
    decision_source: str
    pending_handoff: bool


_INERT_REVIEW_CHURN_TASK_STATE = _ReviewChurnTaskState(
    eligible=False,
    reopen_count=0,
    raw_last_reassigned=0,
    last_reassigned_count=0,
    raw_decision_count=0,
    is_reset=False,
    churn_due=False,
    has_unhandled_reopen=False,
    evidence="",
    decision_event_key="",
    decision_evidence="",
    decision_source="",
    pending_handoff=False,
)


def _review_churn_task_state(
    config: dict[str, Any],
    task: dict[str, Any] | None,
    *,
    open_blockers: bool | None = None,
    pending_non_worker_handoff: bool | None = None,
    status: dict[str, Any] | None = None,
) -> _ReviewChurnTaskState:
    """Evaluate shared review-churn epoch and pending-handoff state for a task."""
    _remember_board_snapshot(config, status)
    settings = review_churn_settings(config)
    if not settings.get("enabled", True) or not isinstance(task, dict):
        return _INERT_REVIEW_CHURN_TASK_STATE
    eligible_statuses = {str(value).strip().lower() for value in settings.get("eligible_statuses", [])}
    if str(task.get("status") or "").strip().lower() not in eligible_statuses:
        return _INERT_REVIEW_CHURN_TASK_STATE
    if open_blockers is None or pending_non_worker_handoff is None:
        board_open_blocker, board_pending_handoff = _task_active_board_obligations(
            config,
            task,
            status=status,
        )
        if open_blockers is None:
            open_blockers = board_open_blocker
        if pending_non_worker_handoff is None:
            pending_non_worker_handoff = board_pending_handoff
    # This policy is not authority to release any existing wait or permit.
    if (
        task_is_human_gate(task)
        or runtime_ai_status.task_unresolved_human_or_independent_gate_reason(task)
        or bool(str(task.get("waiting_for") or "").strip())
        or task.get("human_continuation_approval") is not None
        or open_blockers
        or pending_non_worker_handoff
    ):
        return _INERT_REVIEW_CHURN_TASK_STATE
    owner = str(task.get("owner") or "").strip()
    if not owner or is_human_gate_agent(owner):
        return _INERT_REVIEW_CHURN_TASK_STATE
    try:
        threshold = max(2, int(settings.get("reassign_after_reopens", 2) or 2))
    except (TypeError, ValueError):
        threshold = 2
    try:
        reopen_count = substantive_review_reopen_count(task)
        raw_last_reassigned = max(0, int(task.get("review_churn_reassigned_at_count", 0) or 0))
        # If reopen_count was reset below the previous reassignment count, start a new epoch with last_reassigned_count=0
        last_reassigned_count = raw_last_reassigned if raw_last_reassigned <= reopen_count else 0
        raw_decision_count = max(0, int(task.get("review_churn_decision_reopen_count", 0) or 0))
        decision_reopen_count = raw_decision_count if raw_decision_count <= reopen_count else 0
    except (TypeError, ValueError):
        return _INERT_REVIEW_CHURN_TASK_STATE

    last_handled_count = max(last_reassigned_count, decision_reopen_count)
    is_reset = (
        raw_last_reassigned > reopen_count
        or raw_decision_count > reopen_count
        or reopen_count == 0
    )
    # Prefer the most recent substantive finding over a later routing note.
    history = task.get("review_reopen_history")
    finding = next(
        (
            item
            for item in reversed(history if isinstance(history, list) else [])
            if isinstance(item, dict)
            and substantive_review_reopen_count({"review_reopen_history": [item]})
        ),
        {},
    )
    finding_message = str(finding.get("message") or "").strip()
    next_message = str(task.get("next") or "").strip()
    evidence = finding_message or next_message
    churn_due = reopen_count >= threshold and reopen_count - last_handled_count >= threshold
    has_unhandled_reopen = reopen_count > last_handled_count
    decision_event_key, decision_source, decision_evidence = _unadjudicated_task_note_event(
        config,
        task,
        status=status,
    )

    return _ReviewChurnTaskState(
        eligible=True,
        reopen_count=reopen_count,
        raw_last_reassigned=raw_last_reassigned,
        last_reassigned_count=last_reassigned_count,
        raw_decision_count=raw_decision_count,
        is_reset=is_reset,
        churn_due=churn_due,
        has_unhandled_reopen=has_unhandled_reopen,
        evidence=evidence,
        decision_event_key=decision_event_key,
        decision_evidence=decision_evidence,
        decision_source=decision_source,
        pending_handoff=bool(churn_due or decision_event_key),
    )


@_entrypoint
def reassign_tasks_after_review_churn(
    config: dict[str, Any],
    state: dict[str, Any],
    status: dict[str, Any],
    *,
    provider_report: dict[str, Any] | None = None,
    skip_task_ids: set[str] | None = None,
) -> bool:
    """Move repeatedly rejected work to another healthy provider/account pool.

    The first reviewer reopen is consumed by Antigravity's model policy and
    upgrades the next attempt to Pro. On the second reopen this shared policy
    changes ownership, regardless of which LLM owned the task. It deliberately
    uses the existing reassignment candidates and viability checks rather than
    introducing a second scheduler.

    To prevent churn bounce (來回彈跳), all owners who have failed during the
    current review churn epoch are remembered and excluded from reassignment
    until a successful merge or an explicit reset clears the epoch history.
    Exhausted owner or reviewer lanes block the original task pending an
    Orchestrator decision through the existing canonical task transactions.
    This layer records evidence, not a repair prescription or a grant to retry
    a failed owner. The same epoch checkpoint makes the handoff one-shot;
    independence and existing external waits still fail closed.
    """
    _remember_board_snapshot(config, status)
    settings = review_churn_settings(config)
    if not settings.get("enabled", True):
        return False
    try:
        threshold = max(2, int(settings.get("reassign_after_reopens", 2) or 2))
    except (TypeError, ValueError):
        threshold = 2
    eligible_statuses = {str(value).strip().lower() for value in settings.get("eligible_statuses", [])}
    skipped = {str(value) for value in (skip_task_ids or set())}
    schema = config.get("schema", {}) or {}
    tasks_path = schema.get("tasks_path", "tasks")
    task_id_field = schema.get("task_id_field", "id")
    candidate_task_ids: list[str] = []
    seen_task_ids: set[str] = set()
    for item in status.get(tasks_path, []) or []:
        if not isinstance(item, dict):
            continue
        item_id = str(item.get(task_id_field) or "").strip()
        if item_id and item_id not in seen_task_ids:
            seen_task_ids.add(item_id)
            candidate_task_ids.append(item_id)

    changed = False

    def _task_and_blockers(
        board: dict[str, Any] | None,
        target_task_id: str,
    ) -> tuple[dict[str, Any] | None, list[dict[str, Any]]]:
        if not isinstance(board, dict):
            return None, []
        matched_task = next(
            (
                deepcopy(item)
                for item in (board.get(tasks_path, []) or [])
                if isinstance(item, dict) and str(item.get(task_id_field) or "").strip() == target_task_id
            ),
            None,
        )
        matched_blockers = [
            deepcopy(blocker)
            for blocker in (board.get("blockers") or [])
            if isinstance(blocker, dict) and str(blocker.get("task_id") or "").strip() == target_task_id
        ]
        return matched_task, matched_blockers

    def _handle_cas_conflict(
        attempt: int,
        target_task_id: str,
        pre_cas_task: dict[str, Any],
        pre_cas_blockers: list[dict[str, Any]],
    ) -> bool:
        previous_revision = status.get(STATUS_WRITE_REVISION_FIELD)
        if not previous_revision:
            return False
        latest = load_status(config)
        if (
            isinstance(latest, dict)
            and latest.get(STATUS_WRITE_REVISION_FIELD)
            and latest.get(STATUS_WRITE_REVISION_FIELD) != previous_revision
        ):
            status_transition.sync_status_snapshot_dict(config, status, latest)
            latest_task, latest_blockers = _task_and_blockers(latest, target_task_id)
            if attempt == 0 and latest_task == pre_cas_task and latest_blockers == pre_cas_blockers:
                return True
            return False
        return False

    for task_id in candidate_task_ids:
        for attempt in range(2):
            if task_id in skipped:
                break
            snapshot = next(
                (
                    item
                    for item in (status.get(tasks_path, []) or [])
                    if isinstance(item, dict) and str(item.get(task_id_field) or "").strip() == task_id
                ),
                None,
            )
            if snapshot is None:
                break
            has_open_blocker, has_pending_non_worker_handoff = _task_active_board_obligations(
                config,
                snapshot,
                status=status,
            )
            churn_state = _review_churn_task_state(
                config,
                snapshot,
                open_blockers=has_open_blocker,
                pending_non_worker_handoff=has_pending_non_worker_handoff,
                status=status,
            )
            if not churn_state.eligible:
                break
            reopen_count = churn_state.reopen_count
            raw_last_reassigned = churn_state.raw_last_reassigned
            is_reset = churn_state.is_reset
            owner = str(snapshot.get("owner") or "").strip()
            reviewer = str(snapshot.get("reviewer") or "").strip()
            evidence = churn_state.evidence
            churn_due = churn_state.churn_due
            decision_event_key = churn_state.decision_event_key

            if decision_event_key:
                decision_message = (
                    f"Supervisor decision required on recorded task note/update ({churn_state.decision_source}): "
                    f"{churn_state.decision_evidence or 'consult the latest task note and board history'}. "
                    "Awaiting Orchestrator decision on the original task; no automatic dispatch is authorized until decided."
                )
                pre_cas_task, pre_cas_blockers = _task_and_blockers(status, task_id)
                if persist_task_reassignment(
                    config,
                    task_id=task_id,
                    new_owner=owner,
                    new_reviewer=reviewer,
                    message=decision_message,
                    new_status="blocked",
                    new_waiting_for="Orchestrator",
                    handoff_to="Orchestrator",
                    handoff_from=owner,
                    task_updates={
                        "review_churn_decision_reopen_count": reopen_count,
                        "review_churn_decision_at": utc_now(),
                        "review_churn_decision_event_key": decision_event_key,
                    },
                    status_snapshot=status,
                ):
                    write_activity_log(
                        config,
                        {
                            "type": "review_churn_supervisor_decision_wait",
                            "task_id": task_id,
                            "message": decision_message,
                            "source": churn_state.decision_source,
                            "event_key": decision_event_key,
                            "review_reopen_count": reopen_count,
                            "owner": owner,
                            "reviewer": reviewer,
                        },
                    )
                    clear_task_failure_streaks_for_task(state, task_id)
                    changed = True
                    break
                if (
                    pre_cas_task is not None
                    and _handle_cas_conflict(
                        attempt,
                        task_id,
                        pre_cas_task,
                        pre_cas_blockers,
                    )
                ):
                    continue
                break

            # Collect failed owners in the current review churn epoch to avoid bouncing.
            # An explicit reset (e.g. reopen_count < raw_last_reassigned or reopen_count == 0) resets epoch history.
            if is_reset and (
                raw_last_reassigned > 0
                or churn_state.raw_decision_count > 0
                or bool(snapshot.get("review_churn_previous_owner"))
                or bool(snapshot.get("review_churn_last_reassigned_at"))
                or bool(snapshot.get("review_churn_epoch_failed_owners"))
            ):
                if reopen_count < threshold:
                    pre_cas_task, pre_cas_blockers = _task_and_blockers(status, task_id)
                    if persist_task_reassignment(
                        config,
                        task_id=task_id,
                        new_owner=owner,
                        new_reviewer=reviewer,
                        message=str(snapshot.get("assignment_note") or snapshot.get("next") or ""),
                        task_updates={
                            "review_churn_reassigned_at_count": 0,
                            "review_churn_previous_owner": None,
                            "review_churn_last_reassigned_at": None,
                            "review_churn_epoch_failed_owners": [],
                            "review_churn_decision_reopen_count": 0,
                            "review_churn_decision_at": None,
                            "review_churn_decision_event_key": None,
                        },
                        status_snapshot=status,
                    ):
                        clear_task_failure_streaks_for_task(state, task_id)
                        changed = True
                        break
                    if (
                        pre_cas_task is not None
                        and _handle_cas_conflict(
                            attempt,
                            task_id,
                            pre_cas_task,
                            pre_cas_blockers,
                        )
                    ):
                        continue
                    break

            if not churn_due:
                break

            raw_epoch_failed = snapshot.get("review_churn_epoch_failed_owners") if not is_reset else []
            epoch_failed_owners: list[str] = []
            if isinstance(raw_epoch_failed, list):
                for item in raw_epoch_failed:
                    name = str(item or "").strip()
                    if name and name not in epoch_failed_owners:
                        epoch_failed_owners.append(name)

            prev_owner = str(snapshot.get("review_churn_previous_owner") or "").strip()
            if prev_owner and not is_reset and prev_owner not in epoch_failed_owners:
                epoch_failed_owners.append(prev_owner)

            if owner and owner not in epoch_failed_owners:
                epoch_failed_owners.append(owner)

            recovery_reason = ""

            owner_pool = agent_account_pool_id(config, owner)
            excluded_pools = {owner_pool} if settings.get("require_different_account_pool", True) and owner_pool else set()
            owner_candidates = get_agent_reassignment_candidates(config, owner, role="owner", task=snapshot)
            new_owner = first_viable_agent(
                config,
                owner_candidates,
                exclude=set(epoch_failed_owners) | {owner, reviewer},
                state=state,
                task=snapshot,
                provider_report=provider_report,
                status=status,
                role="owner",
                exclude_pools=excluded_pools,
                allow_pending_review_churn=True,
            )
            if not new_owner or is_human_gate_agent(new_owner):
                if has_configured_reassignment_candidates(
                    config,
                    owner_candidates,
                    exclude=set(epoch_failed_owners) | {owner, reviewer},
                    task=snapshot,
                    exclude_pools=excluded_pools,
                    role=ROLE_OWNER,
                    allow_pending_review_churn=True,
                    status=status,
                ):
                    break
                recovery_reason = "no independent alternative owner remains in this review epoch"
                new_owner = owner

            reviewer_candidates: list[str] = []
            # The reviewer has to stay independent of every source author of the
            # submitted range, its genuine submitter and the current owner, not
            # only of the owner being rotated in. When that set cannot be
            # established the rotation waits: no reviewer can be shown independent.
            source = task_review_source_identity(config, snapshot)
            if source.error and not recovery_reason:
                break
            author_pool_exclusions = set(source.pools)
            # Retaining actors on a blocked card grants no new review authority.
            # Do not let reviewer availability defer an already-exhausted owner
            # handoff and accidentally leave that failed owner dispatchable.
            if recovery_reason or is_human_gate_agent(reviewer):
                new_reviewer = reviewer
            else:
                new_reviewer = (
                    first_viable_agent(
                        config,
                        [reviewer],
                        exclude={new_owner} | set(source.agents),
                        state=state,
                        task=snapshot,
                        provider_report=provider_report,
                        status=status,
                        balance_load=False,
                        role="reviewer",
                        exclude_pools={agent_account_pool_id(config, new_owner)} | author_pool_exclusions,
                        allow_pending_review_churn=True,
                    )
                    if reviewer
                    else None
                )
                if not new_reviewer:
                    reviewer_candidates = get_agent_reassignment_candidates(
                        config, reviewer or owner, role="reviewer", task=snapshot
                    )
                    new_reviewer = first_viable_agent(
                        config,
                        reviewer_candidates,
                        exclude={new_owner} | set(source.agents),
                        state=state,
                        task=snapshot,
                        provider_report=provider_report,
                        status=status,
                        role="reviewer",
                        exclude_pools={agent_account_pool_id(config, new_owner)} | author_pool_exclusions,
                        allow_pending_review_churn=True,
                    )
            if not new_reviewer:
                reviewer_pool_exclusions = {agent_account_pool_id(config, new_owner)} | author_pool_exclusions
                all_reviewer_candidates = ([reviewer] if reviewer else []) + reviewer_candidates
                if not recovery_reason and has_configured_reassignment_candidates(
                    config,
                    all_reviewer_candidates,
                    exclude={new_owner} | set(source.agents),
                    task=snapshot,
                    exclude_pools=reviewer_pool_exclusions,
                    role=ROLE_REVIEWER,
                    allow_pending_review_churn=True,
                    status=status,
                ):
                    break
                recovery_reason = recovery_reason or f"no independent reviewer is configured for proposed owner {new_owner}"

            message = (
                f"Auto-reassigned ownership from {owner} to {new_owner} after "
                f"{reopen_count} reviewer reopens. Task returned to todo for a fresh implementation run."
            )
            if recovery_reason:
                # Neither exhaustion case grants execution to a failed owner or
                # an unreviewable pair. The deployed decision layer is Orchestrator,
                # not a new actor, service, or a fixed plan generated here.
                new_owner, new_reviewer = owner, reviewer
                message = (
                    f"Supervisor review recovery after {reopen_count} reviewer reopens: {recovery_reason}. "
                    f"Failed owners retained: {', '.join(epoch_failed_owners)}. "
                    f"Owner candidates considered: {', '.join(owner_candidates) or '(none)'}. "
                    f"Reviewer candidates considered: {', '.join(([reviewer] if reviewer else []) + reviewer_candidates) or '(none)'}. "
                    f"Latest finding: {evidence or 'consult the retained reviewer handoff and submitted PR'}. "
                    "Awaiting Orchestrator decision on the original task; no retry or independent review is authorized by this handoff."
                )
            pre_cas_task, pre_cas_blockers = _task_and_blockers(status, task_id)
            if not persist_task_reassignment(
                config,
                task_id=task_id,
                new_owner=new_owner,
                new_reviewer=new_reviewer,
                message=message,
                new_status="blocked" if recovery_reason else "todo",
                new_waiting_for="Orchestrator" if recovery_reason else None,
                handoff_to="Orchestrator" if recovery_reason else new_owner,
                handoff_from=owner,
                task_updates={
                    "review_churn_reassigned_at_count": reopen_count,
                    "review_churn_previous_owner": owner,
                    "review_churn_last_reassigned_at": utc_now(),
                    "review_churn_epoch_failed_owners": list(epoch_failed_owners),
                },
                status_snapshot=status,
            ):
                if (
                    pre_cas_task is not None
                    and _handle_cas_conflict(
                        attempt,
                        task_id,
                        pre_cas_task,
                        pre_cas_blockers,
                    )
                ):
                    continue
                break
            write_activity_log(
                config,
                {
                    "type": "review_churn_supervisor_recovery" if recovery_reason else "review_churn_reassigned",
                    "task_id": task_id,
                    "message": message,
                    "review_reopen_count": reopen_count,
                    "from_owner": owner,
                    "to_owner": new_owner,
                    "from_owner_pool": owner_pool,
                    "to_owner_pool": agent_account_pool_id(config, new_owner),
                    "reviewer": new_reviewer,
                    "epoch_failed_owners": list(epoch_failed_owners),
                },
            )
            clear_task_failure_streaks_for_task(state, task_id)
            changed = True
            break

    return changed

@_entrypoint
def maybe_reassign_task_after_worker_failure(
    config: dict[str, Any],
    state_or_worker: dict[str, Any],
    worker_or_reason: dict[str, Any] | str | None = None,
    reason: str | None = None,
    *,
    terminal: bool = False,
    force: bool = False,
    failure_count: int | None = None,
    respect_threshold: bool = False,
) -> str | None:
    if isinstance(worker_or_reason, dict):
        state = state_or_worker
        worker = worker_or_reason
    else:
        state = {}
        worker = state_or_worker
        reason = str(worker_or_reason or reason or "")
    settings = worker_reassignment_settings(config)
    if not settings.get("enabled", True):
        return None
    # A run that lost its event no longer answers for the task. process_queue's
    # pre-launch failure record has no lifecycle status: its event is still queued
    # because it is the attempt being made, not because the attempt moved away.
    if worker.get("status") and queue_event_moved_from_worker(state, worker):
        return None

    attempt_number = failure_count if failure_count is not None else int(worker.get("retry_count", 0)) + 1
    if not force and (not terminal or respect_threshold) and attempt_number < int(settings.get("after_attempts", 2)):
        return None
    if terminal and not settings.get("reassign_on_terminal_failure", True):
        return None

    task_id = str(worker.get("task_id") or "")
    if not task_id:
        return None
    status = load_status(config)
    task = next((item for item in status.get("tasks", []) if item.get("id") == task_id), None)
    if task is None:
        return None
    if task_is_human_gate(task) or bool(task.get("non_dispatchable")):
        return None

    dispatch_settings = ready_dispatch_settings(config)
    review_statuses = {str(value).lower() for value in dispatch_settings.get("review_statuses", ["review"])}
    finalize_statuses = {str(value).lower() for value in dispatch_settings.get("finalize_statuses", ["review_approved"])}
    owned_statuses = {str(value).lower() for value in dispatch_settings.get("owned_statuses", ["in_progress", "todo"])}

    task_status = str(task.get("status") or "").lower()
    if task_status not in {str(value).lower() for value in settings.get("eligible_statuses", [])}:
        return None

    failing_agent = display_name_for(
        config,
        worker_logical_dispatch_agent_id(config, worker) or str(worker.get("provider") or ""),
    )
    if is_human_gate_agent(failing_agent):
        return None

    failure = classify_worker_failure(config, worker, reason)
    failure_label = failure.get("label", "provider failure")
    failure_summary = summarize_failure_reason(reason, failing_agent).get("summary") or failure_label
    owner = str(task.get("owner") or "")
    reviewer = str(task.get("reviewer") or "")
    failed_pool = agent_account_pool_id(config, failing_agent)
    quota_exclusions = {failed_pool} if is_terminal_quota_failure_kind(str(failure.get("kind") or "")) and failed_pool else set()
    source = task_review_source_identity(config, task)
    author_pool_exclusions = set(source.pools)

    if task_status in review_statuses and reviewer == failing_agent:
        if is_human_gate_agent(reviewer) or source.error:
            return None
        candidates = get_agent_reassignment_candidates(config, failing_agent, role="reviewer", task=task)
        failed_reviewers = {
            normalize_agent_id(str(entry.get("provider") or key.split(":", 1)[1]))
            for key, entry in (_task_failure_streak_bucket(state) or {}).items()
            if key.startswith(f"{task_id}:") and int(entry.get("count", 0)) > 0
        }
        new_reviewer = first_viable_agent(
            config,
            candidates,
            exclude={owner, reviewer} | failed_reviewers | set(source.agents),
            state=state,
            task=task,
            role="reviewer",
            exclude_pools=quota_exclusions | {agent_account_pool_id(config, owner)} | author_pool_exclusions,
        )
        if not new_reviewer or is_human_gate_agent(new_reviewer):
            return None
        message = (
            f"Auto-reassigned review from {reviewer} to {new_reviewer} after repeated {failing_agent} {failure_label}: {failure_summary}"
        )
        if not persist_task_reassignment(
            config,
            task_id=task_id,
            new_owner=owner,
            new_reviewer=new_reviewer,
            message=message,
            handoff_to=new_reviewer,
            handoff_from=reviewer,
        ):
            return None
        write_activity_log(
            config,
            {
                "type": "task_reassigned",
                "task_id": task_id,
                "message": message,
                "from_reviewer": reviewer,
                "to_reviewer": new_reviewer,
                "worker_run_id": worker.get("run_id"),
            },
        )
        console_log(
            f"reassigned review: task={task_id} from={reviewer} to={new_reviewer} kind={failure_label}",
            quiet=SUPERVISOR_LOG_QUIET,
        )
        return new_reviewer

    if task_status in owned_statuses | finalize_statuses and owner == failing_agent:
        if is_human_gate_agent(owner):
            return None
        candidates = get_agent_reassignment_candidates(config, failing_agent, role="owner", task=task)
        failed_owners = {
            normalize_agent_id(str(entry.get("provider") or key.split(":", 1)[1]))
            for key, entry in (_task_failure_streak_bucket(state) or {}).items()
            if key.startswith(f"{task_id}:") and int(entry.get("count", 0)) > 0
        }
        new_owner = first_viable_agent(
            config,
            candidates,
            exclude={owner, reviewer} | failed_owners,
            state=state,
            task=task,
            role="owner",
            exclude_pools=quota_exclusions,
        )
        if not new_owner or is_human_gate_agent(new_owner):
            return None
        # A Human/Ops reviewer is a gate, not a lane. The owner side can still
        # recover onto another agent, but the human review assignment has to
        # survive that move: `first_viable_agent` skips human-gate names, so
        # running the normal replacement search here would report the human
        # reviewer as unviable and silently swap the gate for an automated
        # agent. Carry the reviewer through untouched instead.
        if is_human_gate_agent(reviewer):
            new_reviewer = reviewer
        elif source.error:
            # The reviewer that would carry the new owner's task cannot be shown
            # independent of the submitted work, so ownership does not move.
            return None
        else:
            # Only the owner failed. A reviewer that is still viable keeps the task:
            # load balancing is for picking a replacement, not a reason to churn a
            # healthy review assignment and lose the reviewer's accumulated context.
            new_reviewer = (
                first_viable_agent(
                    config,
                    [reviewer],
                    exclude={new_owner} | set(source.agents),
                    state=state,
                    task=task,
                    balance_load=False,
                    exclude_pools={agent_account_pool_id(config, new_owner)} | author_pool_exclusions,
                    role="reviewer",
                )
                if reviewer
                else None
            )
            if not new_reviewer:
                reviewer_candidates = get_agent_reassignment_candidates(config, failing_agent, role="reviewer", task=task)
                reviewer_candidates.extend(get_agent_reassignment_candidates(config, failing_agent, role="owner", task=task))
                new_reviewer = first_viable_agent(
                    config,
                    reviewer_candidates,
                    exclude={new_owner} | set(source.agents),
                    state=state,
                    task=task,
                    role="reviewer",
                    exclude_pools=quota_exclusions | {agent_account_pool_id(config, new_owner)} | author_pool_exclusions,
                )
            if not new_reviewer or is_human_gate_agent(new_reviewer):
                return None
        requeue_for_fresh_dispatch = task_status in owned_statuses and task_status not in finalize_statuses
        message = (
            f"Auto-reassigned ownership from {owner} to {new_owner} after repeated {failing_agent} {failure_label}: {failure_summary}"
        )
        if requeue_for_fresh_dispatch:
            message = f"{message}. Task returned to todo until {new_owner} starts a fresh run."
        if not persist_task_reassignment(
            config,
            task_id=task_id,
            new_owner=new_owner,
            new_reviewer=new_reviewer,
            message=message,
            new_status="todo" if requeue_for_fresh_dispatch else None,
            handoff_to=new_owner,
            handoff_from=owner,
            # Carry handoff authorization in the same atomic canonical write
            # so a crash between actor-change and seal-update cannot leave the
            # successor owning the task with no durable authorization.
            task_updates={"handoff_authorization": {
                "authorized_successor": new_owner,
                "transferred_from": owner,
                "transfer_reason": reason,
                "source_run_id": str(worker.get("run_id") or ""),
            }} if str(worker.get("workspace_path") or "") else None,
        ):
            return None
        # Verify all source writers are stopped before transferring the seal.
        # The quota-triggering worker bypasses the sibling fence guard; without
        # this check the original child can survive handoff and mutate the
        # dirty fingerprint after the successor is granted a sealed_owner_dirt
        # lease.
        if worker_writers_are_alive(worker):
            terminate_worker_writers(worker)
        writers_stopped = not worker_writers_are_alive(worker)
        handoff_block = ((state.get("worker_worktrees") or {}).get("handoff_blocks") or {}).get(task_id)
        worker_run_id = str(worker.get("run_id") or "")
        worker_workspace_path = str(worker.get("workspace_path") or "")
        worker_workspace_branch = str(worker.get("workspace_branch") or "")
        if (
            writers_stopped
            and isinstance(handoff_block, dict)
            and worker_run_id
            and worker_workspace_path
            and normalize_agent_id(str(handoff_block.get("owner") or "")) == normalize_agent_id(owner)
            and str(handoff_block.get("source_run_id") or "") == worker_run_id
            and str(handoff_block.get("workspace_path") or "") == worker_workspace_path
            and (not worker_workspace_branch or str(handoff_block.get("workspace_branch") or "") == worker_workspace_branch)
        ):
            handoff_block["original_owner"] = handoff_block.get("original_owner") or handoff_block.get("owner") or owner
            handoff_block["owner"] = new_owner
            handoff_block["authorized_successor"] = new_owner
            handoff_block["transferred_from"] = owner
            handoff_block["transferred_to"] = new_owner
            handoff_block["transfer_reason"] = reason
            handoff_block["transferred_at"] = utc_now()
            handoff_block["transfer_source_run_id"] = worker_run_id
            handoff_block["writers_verified_stopped"] = True
        elif isinstance(handoff_block, dict) and not writers_stopped:
            # Writers are still alive — record the situation but do NOT
            # transfer the seal.  The deferred pending_fence mechanism will
            # settle the worker once its writers die.
            handoff_block["handoff_deferred_writer_alive"] = True
            handoff_block["handoff_deferred_at"] = utc_now()
        write_activity_log(
            config,
            {
                "type": "task_reassigned",
                "task_id": task_id,
                "message": message,
                "from_owner": owner,
                "to_owner": new_owner,
                "from_reviewer": reviewer,
                "to_reviewer": new_reviewer,
                "worker_run_id": worker.get("run_id"),
                "writers_verified_stopped": writers_stopped,
            },
        )
        console_log(
            f"reassigned owner: task={task_id} from={owner} to={new_owner} kind={failure_label}",
            quiet=SUPERVISOR_LOG_QUIET,
        )
        return new_owner

    return None


@_entrypoint
def worker_writer_pids(worker: dict[str, Any] | None) -> set[int]:
    """Return all active process IDs associated with writing to worker workspace.

    Includes the runner PID, child CLI PID, any known/tracked descendant
    processes in their process tree, any process whose working directory
    is inside the worker's workspace, and any process holding open file
    descriptors inside the worker's workspace.
    """
    if not isinstance(worker, dict):
        return set()
    initial_pids: set[int] = set()
    for key in ("pid", "child_pid"):
        val = worker.get(key)
        try:
            val_int = int(val)
            if val_int > 0:
                initial_pids.add(val_int)
        except (TypeError, ValueError):
            pass
    for tracked in worker.get("tracked_writer_pids") or ():
        try:
            t_int = int(tracked)
            if t_int > 0:
                initial_pids.add(t_int)
        except (TypeError, ValueError):
            pass
    pending_fence = worker.get("pending_fence")
    if isinstance(pending_fence, dict):
        for tracked in pending_fence.get("tracked_writer_pids") or ():
            try:
                t_int = int(tracked)
                if t_int > 0:
                    initial_pids.add(t_int)
            except (TypeError, ValueError):
                pass
    metadata = worker.get("metadata") if isinstance(worker.get("metadata"), dict) else {}
    for tracked in metadata.get("tracked_writer_pids") or ():
        try:
            t_int = int(tracked)
            if t_int > 0:
                initial_pids.add(t_int)
        except (TypeError, ValueError):
            pass
    status_path = worker.get("runner_status_path") or metadata.get("runner_status_path")
    heartbeat_path = worker.get("heartbeat_path") or metadata.get("heartbeat_path")
    for marker_path in (status_path, heartbeat_path):
        if not marker_path:
            continue
        try:
            marker = load_json(Path(str(marker_path)), default={}) or {}
            if isinstance(marker, dict):
                for key in ("pid", "child_pid"):
                    val = marker.get(key)
                    if val is not None:
                        try:
                            val_int = int(val)
                            if val_int > 0:
                                initial_pids.add(val_int)
                        except (TypeError, ValueError):
                            pass
                for tracked in marker.get("tracked_writer_pids") or ():
                    try:
                        t_int = int(tracked)
                        if t_int > 0:
                            initial_pids.add(t_int)
                    except (TypeError, ValueError):
                        pass
        except Exception:
            pass

    proc = Path("/proc")
    if not proc.exists():
        live = {p for p in initial_pids if pid_is_alive(p)}
        if live:
            worker["tracked_writer_pids"] = sorted(live)
        return live

    children_map: dict[int, set[int]] = {}
    all_proc_pids: set[int] = set()
    try:
        for entry in proc.iterdir():
            if not entry.name.isdigit():
                continue
            p = int(entry.name)
            all_proc_pids.add(p)
            stat_file = entry / "stat"
            try:
                content = stat_file.read_text(encoding="utf-8", errors="ignore")
                rparen = content.rfind(")")
                if rparen != -1:
                    rest = content[rparen + 1:].split()
                    if len(rest) >= 2:
                        ppid = int(rest[1])
                        children_map.setdefault(ppid, set()).add(p)
            except (OSError, ValueError):
                continue
    except OSError:
        pass

    collected: set[int] = set()
    to_visit = list(initial_pids)
    while to_visit:
        curr = to_visit.pop()
        if curr not in collected:
            collected.add(curr)
            for child in children_map.get(curr, ()):
                if child not in collected:
                    to_visit.append(child)

    workspace_path_str = str(worker.get("workspace_path") or "")
    if workspace_path_str:
        try:
            workspace_resolved = Path(workspace_path_str).resolve()
            workspace_prefix = str(workspace_resolved) + "/"
            for p in all_proc_pids:
                if p in collected or p <= 1:
                    continue
                try:
                    cwd = (proc / str(p) / "cwd").resolve()
                    if cwd == workspace_resolved or str(cwd).startswith(workspace_prefix):
                        collected.add(p)
                        continue
                except (OSError, PermissionError):
                    pass
                fd_dir = proc / str(p) / "fd"
                try:
                    for fd_entry in fd_dir.iterdir():
                        try:
                            target = os.readlink(fd_entry)
                            if target == str(workspace_resolved) or target.startswith(workspace_prefix):
                                collected.add(p)
                                break
                        except (OSError, PermissionError):
                            continue
                except (OSError, PermissionError):
                    pass
        except Exception:
            pass

    live = {p for p in collected if pid_is_alive(p)}
    if live or "tracked_writer_pids" in worker:
        worker["tracked_writer_pids"] = sorted(live)
    if isinstance(worker.get("pending_fence"), dict):
        worker["pending_fence"]["tracked_writer_pids"] = sorted(live)
    return live


@_entrypoint
def worker_writers_are_alive(worker: dict[str, Any] | None) -> bool:
    """Return True if the worker runner or any descendant writer process is alive."""
    if not isinstance(worker, dict):
        return False
    pid = worker.get("pid")
    if pid_is_alive(pid):
        return True
    child_pid = worker.get("child_pid")
    if pid_is_alive(child_pid):
        return True
    pids = worker_writer_pids(worker)
    return any(pid_is_alive(p) for p in pids)


@_entrypoint
def terminate_worker_writers(worker: dict[str, Any] | None, sig: int = signal.SIGTERM) -> bool:
    """Send termination signal to runner wrapper and all descendant processes."""
    if not isinstance(worker, dict):
        return False
    killed_any = False
    pids = worker_writer_pids(worker)
    if not pids:
        direct_pid = worker.get("pid")
        if direct_pid:
            return terminate_worker_pid(direct_pid)
        return False
    for p in pids:
        try:
            try:
                os.killpg(p, sig)
            except (OSError, PermissionError):
                pass
            if terminate_worker_pid(p):
                killed_any = True
            else:
                try:
                    os.kill(p, sig)
                    killed_any = True
                except OSError:
                    pass
        except OSError:
            pass
    return killed_any


@_entrypoint
def _settle_fenced_sibling_worker(
    config: dict[str, Any],
    state: dict[str, Any],
    sibling: dict[str, Any],
    pool_id: str,
    reason: str,
) -> bool:
    """Settle a dead sibling worker after account pool fencing.

    Preserves worktree uncommitted changes before any owner reassignment.
    If preservation succeeds or worktree was clean, reassigns the task
    and transfers handoff seal provenance to the authorized successor.
    If preservation fails on dirty work, preserves retryable/blocker recovery
    for the original owner and does not transfer responsibility.
    """
    if worker_writers_are_alive(sibling):
        sibling["pending_fence"] = {
            "pool_id": pool_id,
            "reason": reason,
            "fenced_at": (sibling.get("pending_fence") or {}).get("fenced_at") or utc_now(),
        }
        return False

    task_id = str(sibling.get("task_id") or "")
    task_record = canonical_task_record(config, task_id) if task_id else None
    outcome = preserve_dead_worker_worktree(
        config,
        state,
        sibling,
        task=task_record,
        trigger="sibling_fenced",
    )
    is_clean = getattr(outcome, "reason", "") in {
        "worktree_clean",
        "nothing_to_preserve",
        "worker_had_no_workspace",
        "no_worktree_path",
    }
    preservation_succeeded = bool(outcome) or getattr(outcome, "preserved", False)

    if preservation_succeeded or is_clean:
        reassigned_to = maybe_reassign_task_after_worker_failure(
            config,
            state,
            sibling,
            reason,
            terminal=True,
            force=True,
        )
        sibling["status"] = "reassigned" if reassigned_to else "failed"
        sibling["reassigned_to"] = reassigned_to
        sibling["last_event_at"] = utc_now()
        sibling["last_error"] = (
            f"Account pool {pool_id} fenced after a sibling quota failure. "
            f"{reason}"
        )
        # Use explicit None sentinel instead of pop() so that
        # _merge_worker_record's dict.update() overwrites the disk copy.
        # pop() removes the key from memory, but update() only sets keys
        # present in the source dict, so the disk's pending_fence survives.
        sibling["pending_fence"] = None
        finalize_queue_event_record(
            config,
            state,
            sibling,
            "completed" if reassigned_to else "failed",
            sibling["last_error"],
        )
        write_activity_log(
            config,
            {
                "type": "account_pool_worker_fenced",
                "account_pool": pool_id,
                "task_id": sibling.get("task_id"),
                "worker_run_id": sibling.get("run_id"),
                "reassigned_to": reassigned_to,
                "message": sibling["last_error"],
            },
        )
        return True

    preservation_reason = getattr(outcome, "reason", "") or "preservation_failed"
    preservation_detail = getattr(outcome, "detail", "")
    detail_str = f" ({preservation_reason}: {preservation_detail})" if preservation_detail else f" ({preservation_reason})"
    sibling["last_error"] = (
        f"Account pool {pool_id} fenced after a sibling quota failure. "
        f"Worktree preservation failed{detail_str}. "
        f"Responsibility not reassigned; pending preservation retry. {reason}"
    )
    sibling["pending_fence"] = {
        "pool_id": pool_id,
        "reason": reason,
        "fenced_at": (sibling.get("pending_fence") or {}).get("fenced_at") or utc_now(),
        "preservation_failed": True,
        "preservation_reason": preservation_reason,
    }
    write_activity_log(
        config,
        {
            "type": "account_pool_worker_fenced",
            "account_pool": pool_id,
            "task_id": sibling.get("task_id"),
            "worker_run_id": sibling.get("run_id"),
            "reassigned_to": None,
            "preservation_failed": True,
            "preservation_reason": preservation_reason,
            "message": sibling["last_error"],
        },
    )
    return False


@_entrypoint
def fence_account_pool_workers(
    config: dict[str, Any],
    state: dict[str, Any],
    triggering_worker: dict[str, Any],
    reason: str,
) -> int:
    """Stop and hand off sibling runs after a shared-account quota failure.

    Physical slots are only capacity; a quota failure belongs to the account
    pool.  Leaving sibling processes alive wastes their remaining turns and
    makes each task discover the same failure independently.  We retain each
    task worktree, create its normal durable handoff, and only select a
    replacement outside the fenced pool.
    """
    triggering_run_id = str(triggering_worker.get("run_id") or "")
    triggering_identity = worker_logical_dispatch_agent_id(config, triggering_worker)
    pool_id = agent_account_pool_id(config, triggering_identity)
    if not pool_id:
        return 0
    # `.lower()` preserved: this call site compares against lowercased sibling
    # statuses, unlike the other fifteen.
    active_statuses = {status.lower() for status in active_worker_statuses(config)}
    fenced = 0
    for sibling in list((state.get("workers", {}) or {}).values()):
        if str(sibling.get("run_id") or "") == triggering_run_id:
            continue
        if str(sibling.get("status") or "").lower() not in active_statuses:
            continue
        sibling_identity = worker_logical_dispatch_agent_id(config, sibling)
        if agent_account_pool_id(config, sibling_identity) != pool_id:
            continue
        if worker_writers_are_alive(sibling):
            terminate_worker_writers(sibling)
        if worker_writers_are_alive(sibling):
            # Process is still alive / shutdown in progress, or termination failed.
            # Defer actor change and terminal settlement until confirmed death.
            sibling["pending_fence"] = {
                "pool_id": pool_id,
                "reason": reason,
                "fenced_at": utc_now(),
            }
            fenced += 1
            continue

        _settle_fenced_sibling_worker(config, state, sibling, pool_id, reason)
        fenced += 1
    return fenced

@_entrypoint
def is_transient_worker_failure(config: dict[str, Any], worker: dict[str, Any], reason: str | None) -> bool:
    if not reason:
        return False
    if not worker_retry_settings(config, worker.get("provider")).get("enabled", True):
        return False
    return bool(classify_worker_failure(config, worker, reason).get("transient"))

@_entrypoint
def retry_delay_seconds(config: dict[str, Any], worker: dict[str, Any]) -> float:
    retry = worker_retry_settings(config, worker.get("provider"))
    retry_count = int(worker.get("retry_count", 0))
    schedule = list(retry.get("backoff_schedule_seconds", []) or [5, 15, 30, 60, 120])
    index = min(retry_count, len(schedule) - 1)
    base_delay = float(schedule[index])
    jitter = float(retry.get("jitter_seconds", 0) or 0)
    return base_delay + (random.uniform(0, jitter) if jitter > 0 else 0)

@_entrypoint
def schedule_queue_event_retry(config: dict[str, Any], record: dict[str, Any], *, provider: str | None, reason: str) -> None:
    delay = retry_delay_seconds(
        config,
        {
            "provider": provider,
            "retry_count": int(record.get("retry_count", 0)),
        },
    )
    retry_at = datetime.fromtimestamp(datetime.now(UTC).timestamp() + delay, tz=UTC)
    record["status"] = "retry_backoff"
    record["retry_count"] = int(record.get("retry_count", 0)) + 1
    record["next_retry_at"] = retry_at.replace(microsecond=0).isoformat().replace("+00:00", "Z")
    record["error"] = reason
    record["processed_at"] = utc_now()

@_entrypoint
def request_for_worker(config: dict[str, Any], worker: dict[str, Any]) -> DeliveryRequest | None:
    snapshot = worker.get("request_snapshot")
    if isinstance(snapshot, dict) and snapshot.get("message"):
        return request_from_snapshot(snapshot)
    queue_event_id = worker.get("queue_event_id")
    if not queue_event_id:
        return None
    for event in load_event_queue(config):
        if event.get("event_id") == queue_event_id:
            return build_request(config, event)
    return None

@_entrypoint
def manual_pending_inbox_can_auto_redeliver(
    config: dict[str, Any],
    state: dict[str, Any],
    provider_report: dict[str, Any],
    worker: dict[str, Any],
) -> bool:
    if worker.get("status") != "manual_pending":
        return False
    if worker.get("mode") != "file_inbox":
        return False
    # Exhausted fallback is a manual escalation, not provider-unavailable
    # inbox delivery. Automatic requeue would delete its consumed budget.
    retry = worker_retry_settings(config, worker.get("provider"))
    if int(worker.get("retry_count", 0)) >= int(retry.get("max_attempts", 5)):
        return False
    if pid_is_alive(worker.get("pid")):
        return False
    request = request_for_worker(config, worker)
    if request is None:
        return False
    if current_provider_dispatch_pause(state, request.provider, config):
        return False
    agent_capability = (provider_report or {}).get("agent_adapters", {}).get(str(request.agent_id) or "", {}) or {}
    if not agent_capability.get("can_auto_deliver"):
        return False
    return str(agent_capability.get("delivery_mode") or "") != "file_inbox"

@_entrypoint
def requeue_stale_manual_pending_worker(
    config: dict[str, Any],
    state: dict[str, Any],
    worker: dict[str, Any],
    *,
    reason: str,
) -> bool:
    run_id = str(worker.get("run_id") or "").strip()
    if not run_id:
        return False
    queue_event_id = str(worker.get("queue_event_id") or "").strip()
    state.setdefault("workers", {}).pop(run_id, None)
    if queue_event_id:
        record = queue_event_record(state, queue_event_id)
        _reset_queue_record_for_redispatch(record, reason=reason)
    write_activity_log(
        config,
        {
            "type": "worker_requeued",
            "provider": worker.get("provider"),
            "task_id": worker.get("task_id"),
            "worker_run_id": run_id,
            "queue_event_id": queue_event_id or None,
            "message": reason,
        },
    )
    console_log(
        f"requeued stale manual_pending worker: provider={worker.get('provider')} task={worker.get('task_id')} run={run_id}",
        quiet=SUPERVISOR_LOG_QUIET,
    )
    return True

@_entrypoint
def existing_file_inbox_fallback_run_id(state: dict[str, Any], queue_event_id: str | None, exclude_run_id: str | None = None) -> str | None:
    if not queue_event_id:
        return None
    fallback_statuses = {"manual_pending", "waiting_approval", "running", "retry_backoff", "fallback", "completed"}
    for candidate in state.get("workers", {}).values():
        if candidate.get("run_id") == exclude_run_id:
            continue
        if candidate.get("queue_event_id") != queue_event_id:
            continue
        if candidate.get("mode") != "file_inbox":
            continue
        if candidate.get("status") not in fallback_statuses:
            continue
        run_id = candidate.get("run_id")
        if run_id:
            return str(run_id)
    return None

@_entrypoint
def supersede_worker_without_queue_event(config: dict[str, Any], state: dict[str, Any], worker: dict[str, Any]) -> bool:
    """End a run whose event was requeued or taken, before it can launch a successor.

    Parking it would not hold: process_queue waits for an active run, so the
    event would never be dispatched again.
    """
    if not queue_event_moved_from_worker(state, worker):
        return False
    _mark_parked_worker_superseded(
        config, worker, "Worker superseded after its queue event was requeued or moved to another run."
    )
    return True


def _mark_parked_worker_superseded(config: dict[str, Any], worker: dict[str, Any], message: str) -> None:
    worker["status"] = "superseded"
    worker["next_retry_at"] = None
    worker["last_error"] = message
    worker["last_event_at"] = utc_now()
    write_activity_log(
        config,
        {
            "type": "worker_superseded",
            "provider": worker.get("provider"),
            "task_id": worker.get("task_id"),
            "message": message,
            "worker_run_id": worker.get("run_id"),
            "queue_event_id": worker.get("queue_event_id"),
        },
    )


@_entrypoint
def worker_slot_left_logical_pool(config: dict[str, Any], worker: dict[str, Any]) -> bool:
    """Whether this run's physical slot is outside its logical agent's account pool."""
    logical_id = worker_logical_dispatch_agent_id(config, worker)
    logical_pool = agent_account_pool_id(config, logical_id)
    physical = normalize_agent_id(str(worker.get("agent_id") or worker.get("provider") or ""))
    if not logical_id or not physical or not logical_pool:
        return True
    if logical_pool != agent_account_pool_id(config, physical):
        return True
    agents = config.get("agents") if isinstance(config.get("agents"), dict) else {}
    if agents:
        if logical_id not in agents or physical not in agents:
            return True
        if agent_is_dispatch_slot(agents.get(logical_id)):
            return True
        if physical != logical_id and physical not in set(logical_worker_slot_ids(config, logical_id)):
            return True
    snapshot = worker.get("request_snapshot") if isinstance(worker.get("request_snapshot"), dict) else {}
    metadata = snapshot.get("metadata") if isinstance(snapshot.get("metadata"), dict) else {}
    pools = config.get("account_pools") if isinstance(config.get("account_pools"), dict) else {}
    if pools and (
        (agents.get(logical_id) or {}).get("account_pool") is not None
        or worker.get("account_pool") is not None
        or metadata.get("account_pool") is not None
    ):
        pool_cfg = pools.get(logical_pool)
        if not isinstance(pool_cfg, dict) or pool_cfg.get("enabled") is False or str(
            pool_cfg.get("state") or ""
        ).lower() == "disabled":
            return True
    for raw_pool in (worker.get("account_pool"), metadata.get("account_pool")):
        if raw_pool is not None and normalize_agent_id(str(raw_pool)) != logical_pool:
            return True
    for raw_slot in (
        worker.get("dispatch_slot_id"),
        worker.get("slot_id"),
        metadata.get("dispatch_slot_id"),
        metadata.get("slot_id"),
    ):
        if raw_slot is not None:
            norm_slot = normalize_agent_id(str(raw_slot))
            if (
                norm_slot != physical
                or (agents and norm_slot not in agents)
                or (norm_slot != logical_id and norm_slot not in set(logical_worker_slot_ids(config, logical_id)))
            ):
                return True
    snapshot_agent = normalize_agent_id(str(snapshot.get("agent_id") or ""))
    if snapshot_agent and snapshot_agent != physical:
        return True
    for raw_logical in (worker.get("logical_agent_id"), metadata.get("logical_agent_id")):
        if raw_logical is not None and normalize_agent_id(str(raw_logical)) != logical_id:
            return True
    return False


def _execution_authority_refusal(config: dict[str, Any], worker: dict[str, Any]) -> str | None:
    """Why the board, read now, forbids this run from starting execution again.

    What it relaunches or resumes is the old dispatch's snapshot, and neither a
    failure nor an answered approval grants anything, so it needs what a new
    dispatch needs at its own launch: the assignment predicate, the dispatcher's
    eligibility predicate and the final-launch gate. Queue custody is a separate
    check and answers none of this.

    The event key stays out of that gate. It records the branch head, which this
    lineage may have pushed itself, and a retry must keep its budget through that.
    Every role in the key is still compared, against the snapshot being relaunched.
    """
    board = load_status(config)
    task_map = task_index_from_status(config, board)
    if worker_is_discussion_planning(worker) or worker_is_coordination_dispatch(worker):
        return None
    if worker_slot_left_logical_pool(config, worker):
        return "the run's physical slot is outside its logical agent's account pool"
    event = worker_dispatch_event(config, worker)
    reason = event["reason"]
    if reason in OWNER_NOTIFICATION_QUEUE_REASONS:
        return stale_dispatch_skip_message(config, event, task_map) or launch_protection_refusal(
            config, task_map.get(event["task_id"]) or {}, event["metadata"]
        )
    if not worker_matches_current_assignment(config, worker, task_map):
        return "task responsibility moved to another agent or status"
    task_id = event["task_id"]
    task = task_map[task_id]
    metadata = event["metadata"]
    dispatched = metadata.get("task") if isinstance(metadata.get("task"), dict) else {}
    schema = config.get("schema") or {}
    for field in (schema.get("assignee_field", "owner"), schema.get("reviewer_field", "reviewer")):
        if field in dispatched and normalize_agent_id(str(dispatched[field] or "")) != normalize_agent_id(
            str(task.get(field) or "")
        ):
            return f"task {field} changed since this run was dispatched"
    target = display_name_for(config, worker_logical_dispatch_agent_id(config, worker))
    if not agent_can_take_task(config, target, task, role=dispatch_reason_role(reason), status=board):
        return f"{target} may no longer take this task"
    return stale_dispatch_skip_message(
        config,
        event,
        task_map,
    ) or launch_protection_refusal(config, task, metadata)


@_entrypoint
def supersede_worker_without_execution_authority(
    config: dict[str, Any], state: dict[str, Any], worker: dict[str, Any]
) -> bool:
    """End a run the board no longer lets execute; its event is still its own to close."""
    refusal = _execution_authority_refusal(config, worker)
    if not refusal:
        return False
    _mark_parked_worker_superseded(config, worker, f"Worker superseded instead of starting execution: {refusal}")
    finalize_queue_event_record(config, state, worker, "completed", worker["last_error"])
    return True


@_entrypoint
def maybe_trigger_retry_or_fallback(
    config: dict[str, Any],
    state: dict[str, Any],
    provider_report: dict[str, Any],
    worker: dict[str, Any],
    reason: str,
) -> tuple[bool, bool]:
    if supersede_worker_without_queue_event(config, state, worker):
        return True, True
    retry = worker_retry_settings(config, worker.get("provider"))
    failure = classify_worker_failure(config, worker, reason)
    failure_label = failure["label"]
    max_attempts = int(retry.get("max_attempts", 5))
    retry_count = int(worker.get("retry_count", 0))
    request = request_for_worker(config, worker)
    if request is None:
        return False, False
    if retry_count < max_attempts:
        # The dashboard exposes last_error. The original diagnostic belongs to
        # the existing restricted failure evidence, not to this status field.
        schedule_worker_retry(config, worker, f"Worker failure ({failure_label})")
        write_activity_log(
            config,
            {
                "type": "worker_retry_scheduled",
                "provider": worker.get("provider"),
                "task_id": worker.get("task_id"),
                "failure_kind": failure["kind"],
                "message": (
                    f"Transient worker failure detected ({failure_label}); "
                    f"retry {worker.get('retry_count')} scheduled at {worker.get('next_retry_at')}"
                ),
                "worker_run_id": worker["run_id"],
                "next_retry_at": worker.get("next_retry_at"),
            },
        )
        console_log(
            f"retry scheduled: provider={worker.get('provider')} task={worker.get('task_id')} kind={failure.get('label')} next={worker.get('next_retry_at')}",
            quiet=SUPERVISOR_LOG_QUIET,
        )
        return True, True

    reassigned_to = maybe_reassign_task_after_worker_failure(
        config,
        state,
        worker,
        reason,
        terminal=True,
    )
    if reassigned_to:
        worker["status"] = "reassigned"
        worker["reassigned_to"] = reassigned_to
        worker["last_error"] = reason
        worker["last_event_at"] = utc_now()
        finalize_queue_event_record(config, state, worker, "completed")
        return True, True

    if retry.get("fallback_mode") == "file_inbox":
        existing_fallback = existing_file_inbox_fallback_run_id(
            state,
            worker.get("queue_event_id"),
            exclude_run_id=worker.get("run_id"),
        )
        if existing_fallback:
            worker["status"] = "fallback"
            worker["fallback_run_id"] = existing_fallback
            worker["last_event_at"] = utc_now()
            return True, True
        if not worker.get("fallback_run_id"):
            if supersede_worker_without_execution_authority(config, state, worker):
                return True, True
            ok, outcome, _ = start_worker_for_request(
                config,
                state,
                provider_report,
                request,
                queue_event_id=worker.get("queue_event_id"),
                attempt_count=int(worker.get("attempt_count", 0)) + 1,
                event_id_for_log=worker.get("queue_event_id"),
                parent_run_id=worker["run_id"],
                retry_count=int(worker.get("retry_count", 0)),
                delivery_mode_override="file_inbox",
                activity_type="worker_fallback_started",
                activity_message=f"Worker fell back to file inbox after transient failures ({failure_label})",
            )
            if ok:
                worker = state["workers"][worker["run_id"]]
                worker["status"] = "fallback"
                worker["fallback_run_id"] = outcome
                worker["last_event_at"] = utc_now()
                return True, True
    return False, False

@_entrypoint
def retry_due_workers(
    config: dict[str, Any],
    state: dict[str, Any],
    provider_report: dict[str, Any],
    now: datetime,
) -> bool:
    changed = False
    for run_id in list(state.get("workers", {})):
        # Launch persistence replaces nested state records; never retain the
        # previous iteration's worker objects across that boundary.
        worker = state.get("workers", {}).get(run_id)
        if not isinstance(worker, dict):
            continue
        if worker.get("pending_fence"):
            continue
        if worker.get("status") != "retry_backoff":
            continue
        # Ahead of the due check: a run waiting out its backoff would otherwise
        # hold the reset event back from dispatch until its retry falls due.
        if supersede_worker_without_queue_event(config, state, worker):
            changed = True
            continue
        next_retry_at = _parse_iso_utc(worker.get("next_retry_at"))
        if next_retry_at is None or next_retry_at > now:
            continue
        # poll_workers settles an approval opened on this run only after this call.
        if any(item.get("worker_run_id") == run_id for item in load_approval_state(config).get("pending", [])):
            continue
        request = request_for_worker(config, worker)
        if request is None:
            worker["status"] = "failed"
            worker["last_event_at"] = utc_now()
            write_activity_log(
                config,
                {
                    "type": "worker_failed",
                    "provider": worker.get("provider"),
                    "task_id": worker.get("task_id"),
                    "message": "Retry was due, but the original request could not be reconstructed.",
                    "worker_run_id": worker["run_id"],
                },
            )
            changed = True
            continue
        # poll_workers reconciles responsibility only after this call, and only
        # for what its own assignment predicate covers.
        if supersede_worker_without_execution_authority(config, state, worker):
            changed = True
            continue
        ok, outcome, delivery = start_worker_for_request(
            config,
            state,
            provider_report,
            request,
            queue_event_id=worker.get("queue_event_id"),
            attempt_count=int(worker.get("attempt_count", 0)) + 1,
            event_id_for_log=worker.get("queue_event_id"),
            parent_run_id=worker["run_id"],
            retry_count=int(worker.get("retry_count", 0)),
            activity_type="worker_retried",
            activity_message=f"Worker retry launched after backoff from {worker['run_id']}",
        )
        worker = state["workers"][run_id]
        metadata = delivery.get("metadata") if isinstance(delivery, dict) else None
        dispatch_wait = metadata.get(model_rotation.DISPATCH_WAIT_KEY) if isinstance(metadata, dict) else None
        if not ok and isinstance(dispatch_wait, dict) and dispatch_wait.get("kind") == "model_cooldown":
            # No replacement launched: retain the parent and its retry budget,
            # waiting for the already-recorded pool reset rather than failing.
            worker["next_retry_at"] = dispatch_wait["retry_at"]
            worker[model_rotation.DISPATCH_WAIT_KEY] = dict(dispatch_wait)
            worker["last_wait_reason"] = outcome
            worker["last_event_at"] = utc_now()
            changed = True
            continue
        if ok:
            worker.pop(model_rotation.DISPATCH_WAIT_KEY, None)
            worker.pop("last_wait_reason", None)
            worker["status"] = "retried"
            worker["superseded_by_run_id"] = outcome
            worker["last_event_at"] = utc_now()
        else:
            worker["status"] = "failed"
            worker["last_event_at"] = utc_now()
            worker["last_error"] = outcome
        changed = True
    return changed

@_entrypoint
def worker_supports_approval_resume(config: dict[str, Any], worker: dict[str, Any]) -> bool:
    return bool(
        provider_uses_claude_cli(config, worker.get("provider"))
        and (worker.get("session_id") or worker.get("resume_token"))
    )

@_entrypoint
def _deferred_tool_use_receipt(worker: dict[str, Any]) -> dict[str, Any] | None:
    """Return the worker's `stop_reason=tool_deferred` payload when it is usable."""
    payload = worker.get("deferred_tool_use")
    if not isinstance(payload, dict):
        return None
    tool_name = str(payload.get("name") or "").strip()
    if not tool_name:
        return None
    tool_input = payload.get("input")
    return {
        "tool_use_id": str(payload.get("id") or "").strip(),
        "tool_name": tool_name,
        "tool_input": tool_input if isinstance(tool_input, dict) else {},
    }

@_entrypoint
def _deferred_tool_suggested_rule(tool_name: str, tool_input: dict[str, Any]) -> str | None:
    if tool_name == "Bash":
        shell_command = tool_input.get("command") or tool_input.get("cmd") or tool_input.get("raw_command")
        if shell_command:
            return f"Bash({shell_command})"
        return None
    return tool_name or None

@_entrypoint
def _deferred_tool_broker_decision(config: dict[str, Any], tool_name: str, tool_input: dict[str, Any]) -> dict[str, Any] | None:
    try:
        from permission_broker import evaluate_tool_request
    except Exception:  # pragma: no cover - broker is optional at runtime
        return None
    try:
        return evaluate_tool_request(tool_name, tool_input, config)
    except Exception:  # pragma: no cover - never let classification break the poll loop
        return None

@_entrypoint
def correlate_deferred_tool_approval(
    config: dict[str, Any],
    worker: dict[str, Any],
    approval_state: dict[str, Any],
) -> dict[str, Any] | None:
    """Make a Claude `tool_deferred` receipt durable in this supervisor's queue.

    The Claude CLI can exit with `stop_reason=tool_deferred` while the approval
    entry that the permission-broker hook was supposed to create never lands in
    the queue this supervisor reads (a different status root, an uninstalled
    hook, or a hook that died mid-write). The worker is then left in
    `waiting_approval` with nothing pending, trips the "approval state
    disappeared" branch, and its verified worktree gets hard-reset.

    Adopting the receipt here correlates the deferred tool with the worker run
    *before* any exit cleanup runs. It does not widen what is allowed: the
    adopted entry is created as `pending` and still needs an explicit allow, and
    a tool the broker classifies as `deny` is recorded and immediately denied so
    the worker still fails closed.

    Returns the adopted approval, or None when there is nothing to adopt.
    """
    if not provider_uses_claude_cli(config, worker.get("provider")):
        return None
    receipt = _deferred_tool_use_receipt(worker)
    if receipt is None:
        return None
    run_id = str(worker.get("run_id") or "").strip()
    if not run_id:
        return None
    existing = find_worker_deferred_approval(
        approval_state,
        worker_run_id=run_id,
        tool_use_id=receipt["tool_use_id"] or None,
        tool_name=receipt["tool_name"],
        tool_input=receipt["tool_input"],
    )
    if existing is not None:
        return None

    tool_name = receipt["tool_name"]
    tool_input = receipt["tool_input"]
    broker_decision = _deferred_tool_broker_decision(config, tool_name, tool_input)
    approval, created = ensure_worker_deferred_approval(
        config,
        {
            "provider": worker.get("provider"),
            "agent_id": worker.get("agent_id"),
            "task_id": worker.get("task_id"),
            "worker_run_id": run_id,
            "session_id": worker.get("session_id") or worker.get("resume_token"),
            "tool_use_id": receipt["tool_use_id"] or None,
            "tool_name": tool_name,
            "tool_input": tool_input,
            "risk_class": (broker_decision or {}).get("risk_class") or DEFERRED_TOOL_RISK_CLASS,
            "suggested_rule": _deferred_tool_suggested_rule(tool_name, tool_input),
            "correlation_source": "supervisor_deferred_tool_receipt",
            "broker_decision": broker_decision,
        },
    )
    approval_id = approval.get("approval_id")
    worker["deferred_action"] = approval_id
    worker["deferred_tool_use_id"] = receipt["tool_use_id"] or None
    write_activity_log(
        config,
        {
            "type": (
                "worker_deferred_approval_recorded"
                if created
                else "worker_deferred_approval_correlated"
            ),
            "provider": worker.get("provider"),
            "task_id": worker.get("task_id"),
            "message": (
                f"Recorded deferred {tool_name} approval {approval_id} from the worker's tool_deferred receipt."
                if created
                else f"Correlated existing deferred {tool_name} approval {approval_id} with the worker receipt."
            ),
            "worker_run_id": run_id,
            "approval_id": approval_id,
            "tool_name": tool_name,
            "risk_class": approval.get("risk_class"),
        },
    )
    if (broker_decision or {}).get("decision") == "deny" and approval_id:
        try:
            return resolve_approval(
                config,
                approval_id,
                decision="deny",
                note=str(broker_decision.get("reason") or "Deferred tool is denied by orchestrator policy."),
                remember=False,
            )
        except KeyError:  # pragma: no cover - resolved concurrently
            return approval
    return approval

@_entrypoint
def resume_claude_worker(
    config: dict[str, Any],
    worker: dict[str, Any],
    provider_report: dict[str, Any],
    *,
    approval: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    session_id = worker.get("session_id") or worker.get("resume_token")
    if not session_id:
        return None
    provider_id = normalize_agent_id(worker.get("provider") or "claude")
    runtime = provider_section(config, provider_id=provider_id, section="runtime", default="claude")
    cli = configured_provider_binary(
        config, provider_id=provider_id, section="runtime", default="claude"
    )
    if not cli:
        return None
    command = [
        runtime.get("cli") or cli,
        "--resume",
        str(session_id),
        "--output-format",
        runtime.get("output_format", "stream-json"),
    ]
    if runtime.get("output_format", "stream-json") == "stream-json":
        command.append("--verbose")
    if runtime.get("include_hook_events", True):
        command.append("--include-hook-events")
    command.extend(claude_model_selection_args(runtime))
    allowed_tools = (
        _claude_resume_allowed_tools(approval)
        if runtime.get("resume_use_allowed_tools_from_approval", True)
        else []
    )
    if allowed_tools:
        command.extend(["--allowedTools", *allowed_tools])
    provider_info = (
        (provider_report or {}).get("providers", {}).get(provider_id)
        or (provider_report or {}).get("providers", {}).get("claude", {})
    )
    resume_permission_mode = runtime.get("resume_permission_mode_after_approval", "bypassPermissions")
    if worker.get("last_approval_id"):
        command.extend(["--permission-mode", resume_permission_mode])
    elif runtime.get("enable_auto_mode_if_supported", True) and provider_info.get("supports_auto_approve"):
        command.extend(["--permission-mode", runtime.get("auto_permission_mode", "auto")])
    else:
        command.extend(["--permission-mode", runtime.get("permission_mode", "acceptEdits")])
    mcp_config = runtime.get("mcp_config")
    if mcp_config:
        command.extend(["--mcp-config", str(config_path(config, "claude_mcp_config"))])
    log_path = config_path(config, "state_file").parent / "logs" / f"{new_runtime_id(f'{provider_id}-resume')}.log"
    env = claude_runtime_env(config, provider_id)
    repo_root = config_path(config, "status_file").parents[0]
    request_metadata = (worker.get("request_snapshot") or {}).get("metadata", {}) if isinstance(worker.get("request_snapshot"), dict) else {}
    workspace_root = Path(str(worker.get("workspace_path") or request_metadata.get("workspace_path") or repo_root)).expanduser().resolve()
    status_root = Path(str(worker.get("status_root") or request_metadata.get("status_root") or repo_root)).expanduser().resolve()
    env.update(
        {
            "ORCH_RUN_ID": worker["run_id"],
            "ORCH_TASK_ID": worker.get("task_id") or "",
            "ORCH_AGENT_ID": worker.get("agent_id") or "",
            "ORCH_PROVIDER": provider_id,
            "ORCH_SESSION_ID": str(session_id),
            "PANTHEON_WORKTREE_ROOT": str(workspace_root),
            "PANTHEON_STATUS_ROOT": str(status_root),
            "ORCH_STATUS_ROOT": str(status_root),
            "ORCH_WORKSPACE_PATH": str(workspace_root),
        }
    )
    runtime_paths = worker_runtime_paths(config, worker["run_id"])
    # Resume is the same native launch: it reconfirms the canonical
    # protection against what the original lease enforced, and never resumes
    # a protected session outside the sandbox.
    try:
        protected = protected_execution_paths(
            config, worker.get("task_id"), request_metadata.get("protected_paths")
        )
        process, _ = spawn_background_process(
            command,
            cwd=workspace_root,
            log_path=log_path,
            env=env,
            run_id=worker["run_id"],
            heartbeat_path=runtime_paths["heartbeat_path"],
            status_path=runtime_paths["status_path"],
            protected_paths=protected,
            protected_alias_roots=(status_root,) if protected else (),
        )
    except ProtectedExecutionUnavailable as error:
        write_activity_log(
            config,
            {
                "type": "worker_resume_protected_execution_refused",
                "provider": provider_id,
                "task_id": worker.get("task_id"),
                "worker_run_id": worker.get("run_id"),
                "message": f"Protected resume refused: {error}",
            },
        )
        worker["protected_resume_refused"] = str(error)
        return None
    previous_logs = list(worker.get("previous_log_paths") or [])
    if worker.get("log_path"):
        previous_logs.append(worker["log_path"])
    now_dt = datetime.now(UTC)
    worker["previous_log_paths"] = previous_logs
    worker["pid"] = process.pid
    worker["status"] = "running"
    worker["deferred_action"] = None
    worker["deferred_tool_use"] = None
    worker["deferred_tool_use_id"] = None
    worker["last_event_at"] = isoformat_utc(now_dt)
    worker["last_heartbeat_at"] = None
    worker["lease_acquired_at"] = isoformat_utc(now_dt)
    worker["lease_expires_at"] = worker_lease_expiry(config, now_dt)
    worker["heartbeat_path"] = str(runtime_paths["heartbeat_path"])
    worker["runner_status_path"] = str(runtime_paths["status_path"])
    worker["log_path"] = str(log_path)
    worker["resume_count"] = int(worker.get("resume_count", 0)) + 1
    worker["last_resumed_session_id"] = str(session_id)
    worker["command"] = command
    worker.setdefault("metadata", {})["shell_command"] = shell_quote(command)
    worker["metadata"]["resume_permission_mode"] = resume_permission_mode if worker.get("last_approval_id") else None
    worker["metadata"]["resume_allowed_tools"] = allowed_tools
    worker["metadata"]["heartbeat_path"] = str(runtime_paths["heartbeat_path"])
    worker["metadata"]["runner_status_path"] = str(runtime_paths["status_path"])
    return {
        "command": command,
        "log_path": str(log_path),
        "pid": process.pid,
        "allowed_tools": allowed_tools,
    }
