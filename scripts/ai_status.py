#!/usr/bin/env python3
from __future__ import annotations

import fcntl
import gzip
import hashlib
import json
import os
import re
import secrets
import shutil
import subprocess
import sys
import tempfile
import time
import uuid
from collections.abc import Iterable
from contextlib import contextmanager
from copy import deepcopy
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, NamedTuple

COMMAND_TIMEOUT_SECONDS = 8.0
from zoneinfo import ZoneInfo

try:
    import yaml
except ModuleNotFoundError:  # pragma: no cover - exercised only in lean supervisor envs
    yaml = None

YAML_ERROR_TYPES = (yaml.YAMLError,) if yaml is not None else ()

ROOT = Path(__file__).resolve().parents[1]


def resolve_status_root(
    env: dict[str, str] | os._Environ[str] | None = None,
    *,
    default_root: Path = ROOT,
) -> Path:
    """Resolve the canonical coordination root for status mutations.

    ``ORCH_STATUS_ROOT`` is written by the Supervisor from the dispatch
    receipt and deliberately wins over the legacy worker-facing
    ``PANTHEON_STATUS_ROOT``.  This prevents an otherwise valid worker from
    making GitHub's review row green while materializing the matching task
    transition only in a worktree-local shadow.
    """

    source = os.environ if env is None else env
    raw = str(source.get("ORCH_STATUS_ROOT") or source.get("PANTHEON_STATUS_ROOT") or "").strip()
    if not raw:
        return default_root
    return Path(os.path.expanduser(raw)).resolve()


STATUS_ROOT = resolve_status_root()
ORCHESTRATOR_DIR = ROOT / ".orchestrator"
if str(ORCHESTRATOR_DIR) not in sys.path:
    sys.path.insert(0, str(ORCHESTRATOR_DIR))
DELIVERY_GIT_DIR = ROOT / "delivery_toolchain" / "git"
if str(DELIVERY_GIT_DIR) not in sys.path:
    sys.path.insert(0, str(DELIVERY_GIT_DIR))

DELIVERY_GOVERNANCE_DIR = ROOT / "delivery_toolchain" / "governance"
if str(DELIVERY_GOVERNANCE_DIR) not in sys.path:
    sys.path.insert(0, str(DELIVERY_GOVERNANCE_DIR))

import common as orchestrator_common
from check_task_delivery_identity import inspect_delivery_identity
from classify_change_review_scope import classify_paths
from common import (
    classify_reopen_reason,
)
from dispatch_policy import (
    delivery_merge_target_branch,
    task_branch_name,
    task_explicit_branch,
)
from multi_repo_registry import (
    canonical_repository_id_for_root,
    checkout_origin_slug,
    cross_repo_delivery_requirements,
    normalized_repository_slug,
    repository_local_path,
    repository_slug,
    resolve_task_repository,
    task_artifact_repository_ids,
    task_repository_id,
)
from runtime_state import enqueue_event, load_runtime_state
from task_archive import (
    ARCHIVE_TASKS_DIR,
    TaskResolver,
    archive_correction_path,
    archive_display_path,
    archive_task_path,
    archive_task_snapshot,
    is_terminal_task,
    load_archive_correction,
    load_archive_index,
    load_archived_snapshot,
    load_archived_task,
    rebuild_archive_index,
    recent_terminal_summaries,
    save_archive_correction,
    validate_archive_correction_record,
)
from task_archive import (
    DEFAULT_RECENT_LIMIT as DEFAULT_ARCHIVE_RECENT_LIMIT,
)

STATUS_FILE = STATUS_ROOT / "ai-status.json"
LOG_FILE = STATUS_ROOT / "ai-activity-log.jsonl"
LOG_ROTATE_MAX_BYTES = int(os.environ.get("AI_STATUS_LOG_ROTATE_MAX_BYTES", str(5 * 1024 * 1024)))
LOG_ROTATE_KEEP_LINES = int(os.environ.get("AI_STATUS_LOG_ROTATE_KEEP_LINES", "1000"))
CURRENT_WORK_FILE = STATUS_ROOT / "current-work.md"
DOCS_SITE_DIR = STATUS_ROOT / "docs-site"
CONFIG_FILE = STATUS_ROOT / ".orchestrator" / "config.json"
# Worker processes inherit PANTHEON_CONFIG_PATH from Supervisor. An explicitly
# selected runtime config is self-contained and must never inherit a checkout
# or status-root overlay. Interactive commands without that environment value
# retain the legacy overlays during migration.
STATUS_ROOT_CONFIG_LOCAL_FILE = STATUS_ROOT / ".orchestrator" / "config.local.json"
PLANNING_STATE_FILE = STATUS_ROOT / ".orchestrator" / "planning-state.json"
ORCHESTRATOR_STATE_FILE = STATUS_ROOT / ".orchestrator" / "state.json"
APPROVAL_QUEUE_FILE = STATUS_ROOT / ".orchestrator" / "approval-queue.json"
DASHBOARD_BUNDLE_FILE = STATUS_ROOT / "dashboard-bundle.json"
DEFAULT_PLANNING_README = "docs/02-architecture/consensus/phase1/README.md"
DEFAULT_PLANNING_SESSION_FILE = "docs/02-architecture/consensus/phase1/planning-session.json"

KNOWN_AGENTS = {
    "Claude": {
        "capability_lane": ["execution", "control-plane", "governance-review"],
        "default_branch": "feat/claude-execution-control",
    },
    "Claude2": {
        "capability_lane": ["execution", "control-plane", "governance-review"],
        "default_branch": "feat/claude2-execution-control",
    },
    "Antigravity": {
        "capability_lane": ["gcp", "ci-cd", "runtime-packaging", "worker-ops"],
        "default_branch": "feat/antigravity-research-runtime",
    },
    "Antigravity2": {
        "capability_lane": ["gcp", "ci-cd", "runtime-packaging", "worker-ops"],
        "default_branch": "feat/antigravity2-research-runtime",
    },
    "Antigravity3": {
        "capability_lane": ["gcp", "ci-cd", "runtime-packaging", "worker-ops"],
        "default_branch": "feat/antigravity3-research-runtime",
    },
    "Antigravity4": {
        "capability_lane": ["gcp", "ci-cd", "runtime-packaging", "worker-ops"],
        "default_branch": "feat/antigravity4-research-runtime",
    },
    "Antigravity5": {
        "capability_lane": ["gcp", "ci-cd", "runtime-packaging", "worker-ops"],
        "default_branch": "feat/antigravity5-research-runtime",
    },
    "Antigravity6": {
        "capability_lane": ["gcp", "ci-cd", "runtime-packaging", "worker-ops"],
        "default_branch": "feat/antigravity6-research-runtime",
    },
    "Antigravity7": {
        "capability_lane": ["gcp", "ci-cd", "runtime-packaging", "worker-ops"],
        "default_branch": "feat/antigravity7-research-runtime",
    },
    "Gemini": {
        "capability_lane": ["gcp", "ci-cd", "runtime-packaging", "worker-ops"],
        "default_branch": "feat/gemini-research-runtime",
    },
    "Gemini2": {
        "capability_lane": ["gcp", "ci-cd", "runtime-packaging", "worker-ops"],
        "default_branch": "feat/gemini2-research-runtime",
    },
    "Codex": {
        "capability_lane": ["integration", "status-system", "schema", "acceptance"],
        "default_branch": "feat/codex-collab-system",
    },
    "Codex2": {
        "capability_lane": ["integration", "status-system", "schema", "acceptance"],
        "default_branch": "feat/codex-collab-system",
    },
    "Copilot": {
        "capability_lane": ["research-ingest", "external-search", "spec-review", "critique"],
        "default_branch": "feat/copilot-research-critique",
    },
    "Human/Ops": {
        "capability_lane": ["human-gate", "operations", "signoff"],
        "default_branch": "human/ops",
    },
}

# KNOWN_AGENTS is mutated at runtime by ensure_agent(). This frozen snapshot is
# NOT an authority for actor validation — a name that only appears here is
# rejected as an actor reference. It exists solely so the cleanup path can tell
# that recompute_agents() will recreate a static lane's roster row, and
# therefore not advertise it as removable.
BASELINE_KNOWN_AGENT_NAMES = frozenset(KNOWN_AGENTS)

# Actors that legitimately appear in actor-shaped fields without ever being a
# dispatchable worker: the human gate, the supervisor's own audit identity, and
# the Codex coordination lane. They are declared here because the Supervisor
# config only enumerates dispatch targets.
NON_WORKER_ACTORS = frozenset({"Human/Ops", "Orchestrator", "CodexCoordinator"})

AGENT_ALIASES = {
    "claude2": "Claude2",
    "claude 2": "Claude2",
    "gemini2": "Gemini2",
    "gemini 2": "Gemini2",
    "antigravity": "Antigravity",
    "antigravity2": "Antigravity2",
    "antigravity3": "Antigravity3",
    "antigravity4": "Antigravity4",
    "antigravity5": "Antigravity5",
    "antigravity6": "Antigravity6",
    "antigravity7": "Antigravity7",
    "agy": "Antigravity",
    "agy2": "Antigravity2",
    "agy3": "Antigravity3",
    "agy4": "Antigravity4",
    "agy5": "Antigravity5",
    "agy6": "Antigravity6",
    "agy7": "Antigravity7",
    "codex2": "Codex2",
    "codex (2)": "Codex2",
    # No "codex3" alias: config.local.json declares Codex3 as its own worker,
    # so folding it into Codex would silently reassign a real fleet member.
    "grok": "Copilot",
    "copilot": "Copilot",
    "copilot host": "Copilot",
    "copilot_host": "Copilot",
    "human": "Human/Ops",
    "human ops": "Human/Ops",
    "human/ops": "Human/Ops",
    "human-ops": "Human/Ops",
    "ops": "Human/Ops",
}

RETIRED_AGENT_REPLACEMENTS = {}

EXTERNAL_TASK_PREFIXES = {"OC", "RS", "LP", "OSS", "SPIKE"}
EXTERNAL_TASK_ID_TOKENS = {
    "DATASOURCE",
    "OPENCLAW",
    "OSS",
    "SEARCH",
    "SOURCE",
}
EXTERNAL_TASK_TEXT_KEYWORDS = {
    "external",
    "external source",
    "external search",
    "openclaw",
    "oss",
    "searchgateway",
    "source/search",
    "source-ingest",
    "source_ingestion",
}
EXTERNAL_TASK_ARTIFACT_PREFIXES = (
    "integrations/",
    "services/openclaw",
    "services/search",
    "services/source_ingestion",
)
TASK_TERMINAL_SUPERSEDED = "superseded"
DEFAULT_DELIVERY_GATES = {
    "require_commit_hash": True,
    "require_git_clean": True,
    "record_remote_status": True,
    "require_merged_pr": True,
}
DEFAULT_COMMIT_CONVENTIONS = {
    "subject_must_include_task_id": True,
    "required_body_fields": ["LLM-Agent", "Task-ID", "Reviewer"],
}
FIRST_PROMPT_PRIORITY = [
    "AI_COLLABORATION_GUIDE.md",
    "ai-status.json",
    "TARGET_ARCHITECTURE.md",
    "CANONICAL_DOCUMENT_MAP.md",
    "ROADMAP.md",
    "DEVELOPMENT_WORKBREAKDOWN.md",
    "WORKBENCH_DELIVERY_BACKLOG.md",
    "DELIVERY_CLOSURE_AND_LOOP_STATES.md",
    "EXECUTION_PROOF_AND_MATURITY_LEVELS.md",
]
OPTIONAL_CURRENT_WORK_REFERENCES = (
    ("CANONICAL_DOCUMENT_MAP.md", "Canonical map"),
    ("DOCUMENT_AUTHORITY_AND_RECORD_BOUNDARY.md", "Document boundary"),
    ("DEVELOPMENT_WORKBREAKDOWN.md", "Full backlog"),
    ("WORKBENCH_DELIVERY_BACKLOG.md", "Workbench backlog"),
    ("DELIVERY_CLOSURE_AND_LOOP_STATES.md", "Loop closure"),
    ("EXECUTION_PROOF_AND_MATURITY_LEVELS.md", "Execution proof"),
)
DISPLAY_TIMEZONE = ZoneInfo("Asia/Taipei")
DISPLAY_TIMEZONE_LABEL = "台灣時間 (UTC+8)"
ISO_TIMESTAMP_RE = re.compile(r"\b\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-]\d{2}:\d{2})\b")
FEATURE_MODULE_RE = re.compile(r"^([A-Z]+-\d{2,3})(?:-|$)")


def default_canonical_document_layers() -> dict[str, list[str]]:
    return {
        "L0 Collaboration & State": [
            "AI_COLLABORATION_GUIDE.md",
            "ai-status.json",
            "ai-activity-log.jsonl",
        ],
        "L0.5 Derived Narrative": [
            "current-work.md",
        ],
        "L1 Platform Architecture & Policy": [
            "TARGET_ARCHITECTURE.md",
            "OPENCLAW_RUNTIME_CONTRACT.md",
            "PERSONA_RUNTIME_MODEL.md",
            "BINDING_AND_DEPLOYMENT_SEMANTICS.md",
            "PAPER_CANARY_LIVE_POLICY.md",
            "ROLLBACK_AND_POSITION_SEMANTICS.md",
            "LINEAGE_AND_TELEMETRY_STORAGE_DECISIONS.md",
            "EVOLUTION_REVIEW_AND_THRESHOLDS.md",
            "CROSS_SERVICE_CONSISTENCY_AND_SAGA_POLICY.md",
            "KILL_SWITCH_AND_SAFE_MODE_EXECUTION_POLICY.md",
            "MULTI_PERSONA_AGGREGATION_AND_CONFLICT_RESOLUTION.md",
            "TELEMETRY_INGEST_AND_STORAGE_ARCHITECTURE.md",
            "DATABASE_OWNERSHIP_AND_SHARED_CLUSTER_POLICY.md",
            "EVENT_ORDERING_AND_DELIVERY_GUARANTEES.md",
            "EVOLUTION_COOLDOWN_AND_CONVERGENCE_POLICY.md",
            "BFF_HA_AND_CONTROL_PLANE_RESILIENCE.md",
            "LOOP_TRIGGER_AND_CONCURRENCY_POLICY.md",
        ],
        "L2 Planning & Execution": [
            "CANONICAL_DOCUMENT_MAP.md",
            "DOCUMENT_AUTHORITY_AND_RECORD_BOUNDARY.md",
            "ROADMAP.md",
            "DEVELOPMENT_WORKBREAKDOWN.md",
            "WORKBENCH_DELIVERY_BACKLOG.md",
            "DELIVERY_CLOSURE_AND_LOOP_STATES.md",
            "EXECUTION_PROOF_AND_MATURITY_LEVELS.md",
            "OSS_INTEGRATION_CHECKLIST.md",
        ],
        "L3 Supporting Design & Migration": [
            "CANONICAL_CONTRACT_MIGRATION_DECISION.md",
            "WORK_REBASELINE.md",
            "Pantheon_總索引版系統分析文件.md",
            "Pantheon_資料表_Schema_設計版.md",
            "Pantheon_API_Service_Contract_設計版.md",
        ],
    }


def flatten_canonical_document_layers(layers: dict[str, list[str]]) -> list[str]:
    flattened: list[str] = []
    for documents in layers.values():
        for document in documents:
            if document not in flattened:
                flattened.append(document)
    return flattened


def sync_canonical_document_metadata(state: dict[str, Any]) -> None:
    default_layers = default_canonical_document_layers()
    layers = state.get("canonical_document_layers")
    merge_default_layers = str(state.get("project") or "").strip() in {"", "pantheon"}
    if not isinstance(layers, dict) or not layers:
        layers = default_layers
    else:
        normalized_layers: dict[str, list[str]] = {}
        for key, value in layers.items():
            if isinstance(value, list):
                normalized_layers[str(key)] = [str(item) for item in value]
        if not normalized_layers:
            normalized_layers = default_layers
        elif merge_default_layers:
            for key, default_documents in default_layers.items():
                existing_documents = normalized_layers.get(key, [])
                merged_documents = list(existing_documents)
                for document in default_documents:
                    if document not in merged_documents:
                        merged_documents.append(document)
                normalized_layers[key] = merged_documents
        layers = normalized_layers
    current_work = "current-work.md"
    derived_layer = "L0.5 Derived Narrative"
    removed_current_work = False
    for key, documents in layers.items():
        if key == derived_layer:
            continue
        filtered = [document for document in documents if document != current_work]
        if len(filtered) != len(documents):
            removed_current_work = True
            layers[key] = filtered
    derived_documents = [str(item) for item in layers.get(derived_layer, []) if str(item).strip()]
    if current_work in derived_documents:
        derived_documents = [document for document in derived_documents if document != current_work]
    derived_payload = [current_work, *derived_documents] if (removed_current_work or derived_documents) else None
    if derived_payload is None and derived_layer in layers:
        derived_payload = [current_work]

    reordered_layers: dict[str, list[str]] = {}
    inserted = False
    for key, documents in layers.items():
        if key == derived_layer:
            continue
        reordered_layers[key] = documents
        if key == "L0 Collaboration & State" and derived_payload is not None:
            reordered_layers[derived_layer] = derived_payload
            inserted = True

    if derived_payload is not None and not inserted:
        reordered_layers[derived_layer] = derived_payload

    if not reordered_layers and derived_payload is not None:
        reordered_layers[derived_layer] = derived_payload

    layers = reordered_layers
    state["canonical_document_layers"] = layers
    state["canonical_files"] = flatten_canonical_document_layers(layers)


def canonical_file_set(state: dict[str, Any]) -> set[str]:
    sync_canonical_document_metadata(state)
    return {
        str(item)
        for item in state.get("canonical_files", [])
        if str(item).strip()
    }


def canonical_tier_labels(state: dict[str, Any]) -> list[str]:
    sync_canonical_document_metadata(state)
    layers = state.get("canonical_document_layers", {})
    return [f"`{name}`" for name in layers]


def human_join(items: list[str]) -> str:
    if not items:
        return ""
    if len(items) == 1:
        return items[0]
    if len(items) == 2:
        return f"{items[0]} and {items[1]}"
    return f"{', '.join(items[:-1])}, and {items[-1]}"


def unique_strings(items: list[str]) -> list[str]:
    ordered: list[str] = []
    seen: set[str] = set()
    for item in items:
        value = str(item or "").strip()
        if not value or value in seen:
            continue
        seen.add(value)
        ordered.append(value)
    return ordered


def planning_reference_files(planning_state: dict[str, Any] | None) -> list[str]:
    if not planning_state:
        return []
    artifacts = planning_state.get("artifacts", {}) if isinstance(planning_state.get("artifacts"), dict) else {}
    files = [
        str(((artifacts.get("planning_readme") or {}).get("path")) or DEFAULT_PLANNING_README).strip(),
        str(planning_state.get("session_file") or ((artifacts.get("planning_session") or {}).get("path")) or DEFAULT_PLANNING_SESSION_FILE).strip(),
    ]
    files.extend(str(item).strip() for item in planning_state.get("brief_files", []) if str(item).strip())
    checklist_path = str(((artifacts.get("backend_completion_checklist") or {}).get("path")) or "").strip()
    if checklist_path:
        files.append(checklist_path)
    return unique_strings(files)


def build_onboarding_prompt(state: dict[str, Any]) -> str:
    canonical_files = canonical_file_set(state)
    prompt_files = [item for item in FIRST_PROMPT_PRIORITY if item in canonical_files]
    if not prompt_files:
        prompt_files = FIRST_PROMPT_PRIORITY[:2]

    parts = [f"Read {human_join(prompt_files)} first."]
    if "current-work.md" in canonical_files:
        parts.append("Use current-work.md as a human summary only; do not treat it as the primary machine context.")
    if "ai-activity-log.jsonl" in canonical_files:
        parts.append("Use ai-activity-log.jsonl only when you need targeted recent history.")
    planning_state = load_planning_state()
    if planning_state and planning_state.get("status") in {"active", "human_required"}:
        planning_files = planning_reference_files(planning_state)[:4]
        if planning_files:
            parts.append(
                f"Discussion planning is {planning_state['status']}; read {human_join(planning_files)} before implementation work."
            )
    parts.append("Treat generated views as derived from machine-readable state.")
    parts.append("Follow the canonical lifecycle todo -> in_progress -> review -> review_approved -> done.")
    parts.append("Use scripts/ai-status.sh for every state change.")
    return " ".join(parts)


def iso_now() -> str:
    return datetime.now(UTC).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def parse_timestamp(value: Any) -> datetime | None:
    text = str(value or "").strip()
    if not text or text == "-":
        return None
    normalized = text.replace("Z", "+00:00") if text.endswith("Z") else text
    try:
        parsed = datetime.fromisoformat(normalized)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    return parsed


CONTINUATION_APPROVAL_MAX_REASON_LENGTH = 2000
CONTINUATION_APPROVAL_MAX_NONCE_LENGTH = 128


def _continuation_approval_nonce_is_valid(nonce: Any) -> bool:
    value = str(nonce or "").strip()
    return bool(value) and len(value) <= CONTINUATION_APPROVAL_MAX_NONCE_LENGTH and not any(
        character.isspace() or ord(character) < 32 for character in value
    )


def _continuation_nonnegative_int(value: Any) -> int:
    try:
        return max(0, int(value or 0))
    except (TypeError, ValueError):
        return 0


def _continuation_task_event_version(task: dict[str, Any]) -> tuple[int, str | None]:
    raw = task.get("task_event_version", 0)
    if raw is None:
        return 0, None
    if type(raw) is not int or raw < 0:
        return 0, "task_event_version is malformed"
    return raw, None


BLOCKER_PROSE_FIELDS = (
    "next", "waiting_for", "blocker", "blocked_by", "failure_reason",
    "last_failure_reason", "push_status",
)


def blocker_authority_digest(task: dict[str, Any]) -> str:
    """Bind adjudication and approval to exact text, roles, source and churn epoch."""
    fields = (*BLOCKER_PROSE_FIELDS, "id", "status", "owner", "reviewer",
              "review_reopen_count", "review_churn_escalated_at_count",
              "review_churn_escalated_at", "review_submission", "review_reopen_history",
              "task_class", "non_dispatchable", "requires_human_approval", "human_required_roles",
              "credentials_gate", "credential_gate", "deployment_gate", "production_gate",
              "external_data_gate", "human_gate", "gate_status")
    payload = {key: task.get(key) for key in fields}
    return hashlib.sha256(json.dumps(payload, sort_keys=True, ensure_ascii=False).encode()).hexdigest()


def blocker_provenance_error(task: dict[str, Any]) -> str | None:
    """Unknown, stale or incomplete classifications never suppress legacy blockers."""
    record = task.get("blocker_provenance")
    if not isinstance(record, dict):
        return "blocker provenance is not an object"
    if record.get("issued_by") != "Human/Ops" or not record.get("record_id"):
        return "blocker provenance lacks Human/Ops authority"
    issued_at = parse_timestamp(record.get("issued_at"))
    expires_at = parse_timestamp(record.get("expires_at"))
    now = datetime.now(UTC)
    if issued_at is None or expires_at is None or not issued_at <= now < expires_at:
        return "blocker provenance is expired or has invalid timestamps"
    if record.get("context_sha256") != blocker_authority_digest(task):
        return "blocker provenance does not match current text, roles, source or epoch"
    classifications = record.get("fields")
    if not isinstance(classifications, dict) or not classifications:
        return "blocker provenance has no field classifications"
    for field, segments in classifications.items():
        if field not in BLOCKER_PROSE_FIELDS or not isinstance(segments, list) or not segments:
            return "blocker provenance has an unknown or empty field"
        texts = []
        for segment in segments:
            if not isinstance(segment, dict) or not isinstance(segment.get("text"), str):
                return "blocker provenance segment is malformed"
            kind = segment.get("kind")
            if kind not in {"current", "resolved", "historical", "other_task"}:
                return "blocker provenance segment kind is ambiguous"
            if not str(segment.get("reason") or "").strip() or not str(segment.get("evidence_ref") or "").strip():
                return "blocker provenance segment lacks rationale or evidence"
            if kind == "other_task" and (
                not segment.get("task_id") or segment.get("task_id") == task.get("id")
            ):
                return "blocker provenance other-task scope is invalid"
            texts.append(segment["text"])
        if "".join(texts) != str(task.get(field) or ""):
            return "blocker provenance does not cover exact field text"
    return None


_NO_ALT_APPROVAL_FIELDS = (
    "review_churn_reassigned_at_count",
    "review_churn_last_reassigned_at",
    "review_churn_previous_owner",
)

_V2_CONTINUATION_APPROVAL_FIELDS = (
    "task_event_version",
    "covered_blocker_refs",
    "covered_reopen_refs",
    "review_churn_escalated_at",
    *_NO_ALT_APPROVAL_FIELDS,
)


class ReviewChurnWaitBound(NamedTuple):
    mode: str  # "threshold" | "no_alt" | "blocker"
    escalated_count: int = 0
    escalated_at: str = ""
    no_alt_count: int = 0
    no_alt_at: str = ""
    no_alt_owner: str = ""


def _approval_has_no_alt_binding(approval: dict[str, Any]) -> bool:
    return any(field in approval for field in _NO_ALT_APPROVAL_FIELDS)


def _approval_uses_v2_wait_format(approval: dict[str, Any]) -> bool:
    return any(field in approval for field in _V2_CONTINUATION_APPROVAL_FIELDS)


def _prior_threshold_escalation_consumed_at(
    task: dict[str, Any],
    escalated_count: int,
    escalated_at: str,
    *,
    exclude_approval_id: str = "",
) -> datetime | None:
    """Return earliest verified consumption timestamp for a prior threshold escalation."""
    task_id = str(task.get("id") or "").strip()
    if escalated_count <= 0 or not task_id:
        return None
    escalated_dt: datetime | None = None
    if escalated_at:
        escalated_dt = parse_timestamp(escalated_at)
        if escalated_dt is None:
            return None
        escalated_dt = escalated_dt.astimezone(UTC)

    matched_dts: list[datetime] = []
    for entry in task.get("human_continuation_approval_history") or []:
        if not isinstance(entry, dict):
            continue
        entry_id = str(entry.get("approval_id") or "").strip()
        if exclude_approval_id and entry_id == exclude_approval_id:
            continue
        if str(entry.get("status") or "").strip().lower() != "consumed":
            continue
        if str(entry.get("task_id") or "").strip() != task_id:
            continue
        if canonical_agent_name(entry.get("issued_by")) != "Human/Ops":
            continue
        if _approval_has_no_alt_binding(entry):
            continue
        raw_entry_esc = entry.get("review_churn_escalated_at_count")
        if isinstance(raw_entry_esc, bool):
            continue
        if _continuation_nonnegative_int(raw_entry_esc) != escalated_count:
            continue
        if "review_reopen_count" in entry:
            raw_entry_reopen = entry.get("review_reopen_count")
            if isinstance(raw_entry_reopen, bool):
                continue
            if _continuation_nonnegative_int(raw_entry_reopen) != escalated_count:
                continue
        entry_issued_dt = parse_timestamp(entry.get("issued_at"))
        entry_consumed_dt = parse_timestamp(entry.get("consumed_at"))
        if entry_issued_dt is None or entry_consumed_dt is None:
            continue
        entry_issued_utc = entry_issued_dt.astimezone(UTC)
        entry_consumed_utc = entry_consumed_dt.astimezone(UTC)
        if entry_consumed_utc < entry_issued_utc:
            continue
        if escalated_dt is not None and entry_consumed_utc < escalated_dt:
            continue
        matched_dts.append(entry_consumed_utc)
    return min(matched_dts) if matched_dts else None


def _legacy_overlapping_no_alt_wait_error(
    task: dict[str, Any],
    approval: dict[str, Any],
    no_alt_wait: ReviewChurnWaitBound,
    *,
    state: dict[str, Any] | None = None,
    for_consumption: bool = False,
) -> str | None:
    """Validate a pre-upgrade overlapping receipt against the active no-alt wait."""
    if no_alt_wait.mode != "no_alt":
        return "approval review-churn wait binding does not match active candidate-exhaustion wait"
    if _approval_uses_v2_wait_format(approval):
        return "approval binds settled threshold escalation instead of active candidate-exhaustion wait"
    task_id = str(task.get("id") or "").strip()
    if not task_id:
        return "task has no id"
    if "review_reopen_count" not in approval or isinstance(approval.get("review_reopen_count"), bool):
        return "approval review_reopen_count is missing or malformed for candidate-exhaustion wait"
    approval_reopen_count = _continuation_nonnegative_int(approval.get("review_reopen_count"))
    if approval_reopen_count <= 0 or approval_reopen_count != no_alt_wait.no_alt_count:
        return "approval review_reopen_count does not match active candidate-exhaustion round"
    raw_approval_esc = approval.get("review_churn_escalated_at_count")
    if isinstance(raw_approval_esc, bool):
        return "approval review_churn_escalated_at_count is malformed"
    approval_esc_count = _continuation_nonnegative_int(raw_approval_esc)
    raw_task_esc = task.get("review_churn_escalated_at_count")
    if isinstance(raw_task_esc, bool):
        return "task review_churn_escalated_at_count is malformed"
    task_esc_count = _continuation_nonnegative_int(raw_task_esc)
    if approval_esc_count <= 0 or approval_esc_count != task_esc_count:
        return "approval review_churn_escalated_at_count does not match prior threshold escalation"
    if no_alt_wait.no_alt_count <= approval_esc_count:
        return "approval candidate-exhaustion round does not follow prior threshold escalation"
    no_alt_dt = parse_timestamp(no_alt_wait.no_alt_at)
    issued_dt = parse_timestamp(approval.get("issued_at"))
    if no_alt_dt is None or issued_dt is None:
        return "approval issued_at and wait timestamp must be timezone-aware timestamps"
    no_alt_utc = no_alt_dt.astimezone(UTC)
    issued_utc = issued_dt.astimezone(UTC)
    escalated_at = str(task.get("review_churn_escalated_at") or "").strip()
    if escalated_at:
        escalated_dt = parse_timestamp(escalated_at)
        if escalated_dt is None:
            return "task review_churn_escalated_at is malformed"
        if no_alt_utc <= escalated_dt.astimezone(UTC):
            return "candidate-exhaustion wait does not follow prior threshold escalation"
    approval_id = str(approval.get("approval_id") or "").strip()
    prior_consumed_dt = _prior_threshold_escalation_consumed_at(
        task,
        approval_esc_count,
        escalated_at,
        exclude_approval_id=approval_id,
    )
    if prior_consumed_dt is None or prior_consumed_dt > no_alt_utc:
        return "prior threshold escalation lacks verified consumption before candidate-exhaustion wait"
    if issued_utc < no_alt_utc or issued_utc < prior_consumed_dt:
        return "approval issued_at predates the active candidate-exhaustion wait"
    if not _continuation_provable_reopen_refs(
        task,
        task_id,
        task_event_version=None,
        wait_bound=no_alt_wait,
        bound_blocker=None,
        has_bound_blocker_ref=False,
    ):
        return "approval lacks verifiable same-round v1 review_reopen_history evidence"
    if for_consumption:
        if "blocker_authority_digest" not in approval:
            return "approval blocker_authority_digest is missing"
        if approval.get("blocker_authority_digest") != blocker_authority_digest(task):
            return "approval blocker authority does not match the task"
        record_id = (task.get("blocker_provenance") or {}).get("record_id")
        if approval.get("blocker_provenance_id") != record_id:
            return "approval blocker provenance does not match the task"
        if isinstance(state, dict):
            eligible_open, ineligible_open = _legacy_open_human_blockers_partition(state, task_id)
            if ineligible_open:
                return "task has open Human/Ops blockers that are not bound to a verifiable review_churn continuation"
            if len(eligible_open) > 1:
                return "task has multiple open review_churn Human/Ops blockers without covered_blocker_refs; escalate ambiguity to Supervisor"
    return None


def _continuation_no_alt_wait_bound(
    task: dict[str, Any],
    *,
    source: dict[str, Any] | None = None,
    require_current_owner_match: bool = True,
) -> tuple[int, str, str] | None:
    """Return ``(reassigned_count, last_reassigned_at, previous_owner)`` for a no-alt wait."""
    src = source if isinstance(source, dict) else task
    if not isinstance(src, dict):
        return None
    raw_count = src.get("review_churn_reassigned_at_count")
    if isinstance(raw_count, bool):
        return None
    reassigned_count = _continuation_nonnegative_int(raw_count)
    last_reassigned_at = str(src.get("review_churn_last_reassigned_at") or "").strip()
    previous_owner = canonical_agent_name(src.get("review_churn_previous_owner"))
    if reassigned_count <= 0 or parse_timestamp(last_reassigned_at) is None or not previous_owner:
        return None
    if source is None and require_current_owner_match:
        task_owner = canonical_agent_name(task.get("owner"))
        if not task_owner or previous_owner.casefold() != task_owner.casefold():
            return None
    return (reassigned_count, last_reassigned_at, previous_owner)


def _historical_legacy_no_alt_wait_bound(
    task: dict[str, Any],
    approval: dict[str, Any],
) -> ReviewChurnWaitBound | None:
    """Reconstruct a verifiable historical no-alt wait bound for a consumed pre-upgrade receipt."""
    if not isinstance(task, dict) or not isinstance(approval, dict):
        return None
    if str(approval.get("status") or "").strip().lower() != "consumed":
        return None
    if _approval_uses_v2_wait_format(approval):
        return None
    if canonical_agent_name(approval.get("consumed_by")) != "Orchestrator":
        return None
    if not _is_valid_sha256_hex(approval.get("blocker_authority_digest")):
        return None
    if not str(approval.get("approval_id") or "").strip():
        return None
    if not _continuation_approval_nonce_is_valid(approval.get("nonce")):
        return None
    if "review_reopen_count" not in approval or isinstance(approval.get("review_reopen_count"), bool):
        return None
    approval_reopen_count = _continuation_nonnegative_int(approval.get("review_reopen_count"))
    if approval_reopen_count <= 0:
        return None
    issued_dt = parse_timestamp(approval.get("issued_at"))
    consumed_dt = parse_timestamp(approval.get("consumed_at"))
    if issued_dt is None or consumed_dt is None:
        return None
    issued_utc = issued_dt.astimezone(UTC)
    if issued_utc > consumed_dt.astimezone(UTC):
        return None
    task_reassigned_count = _continuation_nonnegative_int(task.get("review_churn_reassigned_at_count"))
    if task_reassigned_count < approval_reopen_count:
        return None

    if task_reassigned_count == approval_reopen_count:
        task_no_alt = _continuation_no_alt_wait_bound(task, require_current_owner_match=False)
        if task_no_alt is None or task_no_alt[0] != approval_reopen_count:
            return None
        no_alt_dt = parse_timestamp(task_no_alt[1])
        if no_alt_dt is None or no_alt_dt.astimezone(UTC) > issued_utc:
            return None
        return ReviewChurnWaitBound(
            mode="no_alt",
            no_alt_count=task_no_alt[0],
            no_alt_at=task_no_alt[1],
            no_alt_owner=task_no_alt[2],
        )

    task_id = str(task.get("id") or "").strip()
    if not task_id:
        return None
    matching: list[dict[str, Any]] = []
    for entry in task.get("review_reopen_history") or []:
        if not isinstance(entry, dict) or not _is_substantive_reopen_entry(entry):
            continue
        ref = _normalized_task_event_ref(task_id, entry)
        if ref is None or ref[2] <= 0:
            continue
        if _continuation_nonnegative_int(entry.get("count")) == approval_reopen_count:
            matching.append(entry)
    if len(matching) != 1:
        return None
    entry = matching[0]
    entry_at = str(entry.get("at") or entry.get("ts") or entry.get("created_at") or "").strip()
    entry_owner = canonical_agent_name(entry.get("owner"))
    entry_dt = parse_timestamp(entry_at)
    if entry_dt is None or not entry_owner:
        return None
    entry_utc = entry_dt.astimezone(UTC)
    if entry_utc > issued_utc:
        return None
    task_last_reassigned_at = str(task.get("review_churn_last_reassigned_at") or "").strip()
    if task_last_reassigned_at:
        task_last_reassigned_dt = parse_timestamp(task_last_reassigned_at)
        if task_last_reassigned_dt is not None and entry_utc > task_last_reassigned_dt.astimezone(UTC):
            return None
    return ReviewChurnWaitBound(
        mode="no_alt",
        no_alt_count=approval_reopen_count,
        no_alt_at=entry_at,
        no_alt_owner=entry_owner,
    )


def _approval_review_churn_wait_bound(
    task: dict[str, Any],
    approval: dict[str, Any],
    *,
    has_bound_blocker_ref: bool = False,
) -> ReviewChurnWaitBound | None:
    """Return the review-churn wait bound carried by ``approval``."""
    if not isinstance(approval, dict):
        return None
    if _approval_has_no_alt_binding(approval):
        no_alt_bound = _continuation_no_alt_wait_bound(task, source=approval)
        if no_alt_bound is None:
            return None
        return ReviewChurnWaitBound(
            mode="no_alt",
            no_alt_count=no_alt_bound[0],
            no_alt_at=no_alt_bound[1],
            no_alt_owner=no_alt_bound[2],
        )
    raw_escalated = approval.get("review_churn_escalated_at_count")
    if isinstance(raw_escalated, bool):
        return None
    approval_escalated_count = (
        _continuation_nonnegative_int(raw_escalated) if raw_escalated is not None else 0
    )
    task_escalated_count = _continuation_nonnegative_int(task.get("review_churn_escalated_at_count"))
    can_borrow_task_escalated_at = (
        task_escalated_count == approval_escalated_count
        if approval_escalated_count > 0
        else (task_escalated_count == 0 and "review_churn_escalated_at" in approval)
    )
    escalated_at = str(
        approval.get("review_churn_escalated_at")
        or (task.get("review_churn_escalated_at") if can_borrow_task_escalated_at else "")
        or ""
    ).strip()
    if approval_escalated_count > 0 or escalated_at:
        if not _approval_uses_v2_wait_format(approval):
            task_no_alt = _continuation_no_alt_wait_bound(task)
            if task_no_alt is not None:
                candidate_no_alt: ReviewChurnWaitBound | None = ReviewChurnWaitBound(
                    mode="no_alt",
                    no_alt_count=task_no_alt[0],
                    no_alt_at=task_no_alt[1],
                    no_alt_owner=task_no_alt[2],
                )
            else:
                candidate_no_alt = _historical_legacy_no_alt_wait_bound(task, approval)
            if (
                candidate_no_alt is not None
                and _legacy_overlapping_no_alt_wait_error(
                    task, approval, candidate_no_alt, for_consumption=False
                )
                is None
            ):
                return candidate_no_alt
        return ReviewChurnWaitBound(
            mode="threshold",
            escalated_count=approval_escalated_count,
            escalated_at=escalated_at,
        )
    task_escalated_at = str(task.get("review_churn_escalated_at") or "").strip()
    if (
        task_escalated_at
        and _continuation_nonnegative_int(task.get("review_churn_escalated_at_count")) == 0
    ):
        return ReviewChurnWaitBound(
            mode="threshold",
            escalated_count=0,
            escalated_at=task_escalated_at,
        )
    no_alt_bound = _continuation_no_alt_wait_bound(task)
    if no_alt_bound is not None:
        if (
            "review_reopen_count" in approval
            and not isinstance(approval.get("review_reopen_count"), bool)
            and no_alt_bound[0] != _continuation_nonnegative_int(approval.get("review_reopen_count"))
        ):
            return None
        return ReviewChurnWaitBound(
            mode="no_alt",
            no_alt_count=no_alt_bound[0],
            no_alt_at=no_alt_bound[1],
            no_alt_owner=no_alt_bound[2],
        )
    if (
        not _approval_uses_v2_wait_format(approval)
        and _continuation_nonnegative_int(task.get("review_churn_escalated_at_count")) == 0
    ):
        historical_no_alt = _historical_legacy_no_alt_wait_bound(task, approval)
        if historical_no_alt is not None and _continuation_provable_reopen_refs(
            task,
            str(task.get("id") or "").strip(),
            task_event_version=None,
            wait_bound=historical_no_alt,
            bound_blocker=None,
            has_bound_blocker_ref=False,
            issued_at=str(approval.get("issued_at") or "").strip(),
            strict_before_issued=False,
        ):
            return historical_no_alt
    if has_bound_blocker_ref:
        return ReviewChurnWaitBound(mode="blocker")
    return None


def _resolve_active_review_churn_wait(
    task: dict[str, Any],
    *,
    state: dict[str, Any] | None = None,
) -> tuple[ReviewChurnWaitBound | None, str | None]:
    """Return the active, unconsumed review-churn wait bound for ``task``."""
    task_id = str(task.get("id") or "").strip()
    escalated_count = _continuation_nonnegative_int(task.get("review_churn_escalated_at_count"))
    escalated_at = str(task.get("review_churn_escalated_at") or "").strip()
    reassigned_count = _continuation_nonnegative_int(task.get("review_churn_reassigned_at_count"))
    last_reassigned_at = str(task.get("review_churn_last_reassigned_at") or "").strip()
    consumed_at_raw = str(task.get("review_churn_continuation_consumed_at") or "").strip()
    owner = canonical_agent_name(task.get("owner"))
    previous_owner = canonical_agent_name(task.get("review_churn_previous_owner"))

    has_open_review_churn_blocker = (
        isinstance(state, dict)
        and bool(task_id)
        and any(
            _is_continuation_eligible_blocker(task_id, blocker)
            for blocker in (state.get("blockers") or [])
        )
    )
    has_threshold_marker = escalated_count > 0 or bool(escalated_at)
    has_no_alt_marker = (
        reassigned_count > 0
        and bool(last_reassigned_at)
        and bool(owner)
        and bool(previous_owner)
        and previous_owner.casefold() == owner.casefold()
    )
    if not (has_threshold_marker or has_no_alt_marker or has_open_review_churn_blocker):
        return None, "task was not escalated by review churn"

    consumed_dt = parse_timestamp(consumed_at_raw) if consumed_at_raw else None
    escalated_dt = parse_timestamp(escalated_at) if escalated_at else None
    blocked_dt = parse_timestamp(last_reassigned_at) if last_reassigned_at else None

    threshold_consumed = False
    if has_threshold_marker:
        if escalated_count > 0 and reassigned_count >= escalated_count:
            threshold_consumed = True
        elif (
            escalated_dt is not None
            and consumed_dt is not None
            and consumed_dt.astimezone(UTC) >= escalated_dt.astimezone(UTC)
            and (escalated_count == 0 or reassigned_count >= escalated_count)
        ):
            threshold_consumed = True
        else:
            for entry in task.get("human_continuation_approval_history") or []:
                if not isinstance(entry, dict):
                    continue
                if str(entry.get("status") or "").strip().lower() != "consumed":
                    continue
                if _approval_has_no_alt_binding(entry):
                    continue
                entry_wait = _approval_review_churn_wait_bound(task, entry)
                if entry_wait is not None and entry_wait.mode == "no_alt":
                    continue
                entry_esc_count = _continuation_nonnegative_int(
                    entry.get("review_churn_escalated_at_count")
                )
                entry_consumed_raw = str(entry.get("consumed_at") or "").strip()
                entry_consumed_dt = (
                    parse_timestamp(entry_consumed_raw) if entry_consumed_raw else None
                )
                if escalated_count > 0 and entry_esc_count == escalated_count:
                    if (
                        escalated_dt is None
                        or entry_consumed_dt is None
                        or entry_consumed_dt.astimezone(UTC) >= escalated_dt.astimezone(UTC)
                    ):
                        threshold_consumed = True
                        break
                elif (
                    escalated_count == 0
                    and escalated_dt is not None
                    and entry_consumed_dt is not None
                    and entry_consumed_dt.astimezone(UTC) >= escalated_dt.astimezone(UTC)
                ):
                    threshold_consumed = True
                    break

    no_alt_consumed = False
    if has_no_alt_marker and blocked_dt is not None:
        if consumed_dt is not None and consumed_dt.astimezone(UTC) >= blocked_dt.astimezone(UTC):
            no_alt_consumed = True
        else:
            for entry in task.get("human_continuation_approval_history") or []:
                if not isinstance(entry, dict):
                    continue
                if str(entry.get("status") or "").strip().lower() != "consumed":
                    continue
                entry_has_reassigned = "review_churn_reassigned_at_count" in entry
                entry_reassigned_count = _continuation_nonnegative_int(
                    entry.get("review_churn_reassigned_at_count")
                )
                entry_last_reassigned_at = str(
                    entry.get("review_churn_last_reassigned_at") or ""
                ).strip()
                entry_consumed_raw = str(entry.get("consumed_at") or "").strip()
                entry_consumed_dt = (
                    parse_timestamp(entry_consumed_raw) if entry_consumed_raw else None
                )
                if (
                    entry_has_reassigned
                    and entry_reassigned_count == reassigned_count
                    and entry_last_reassigned_at == last_reassigned_at
                ):
                    no_alt_consumed = True
                    break
                entry_wait = _approval_review_churn_wait_bound(task, entry)
                if (
                    entry_wait is not None
                    and entry_wait.mode == "no_alt"
                    and entry_wait.no_alt_count == reassigned_count
                    and entry_wait.no_alt_at == last_reassigned_at
                ):
                    no_alt_consumed = True
                    break
                if (
                    entry_consumed_dt is not None
                    and entry_consumed_dt.astimezone(UTC) >= blocked_dt.astimezone(UTC)
                    and (
                        (entry_has_reassigned and entry_reassigned_count >= reassigned_count)
                        or (
                            not entry_has_reassigned
                            and _continuation_nonnegative_int(
                                entry.get("review_churn_escalated_at_count")
                            )
                            == 0
                        )
                    )
                ):
                    no_alt_consumed = True
                    break

    threshold_active = has_threshold_marker and not threshold_consumed
    no_alt_active = has_no_alt_marker and blocked_dt is not None and not no_alt_consumed
    if threshold_active and no_alt_active:
        if (
            escalated_count == 0
            and escalated_dt is not None
            and blocked_dt is not None
            and blocked_dt.astimezone(UTC) > escalated_dt.astimezone(UTC)
        ):
            return (
                ReviewChurnWaitBound(
                    mode="no_alt",
                    no_alt_count=reassigned_count,
                    no_alt_at=last_reassigned_at,
                    no_alt_owner=previous_owner,
                ),
                None,
            )
        return (
            ReviewChurnWaitBound(
                mode="threshold",
                escalated_count=escalated_count,
                escalated_at=escalated_at,
            ),
            None,
        )
    if threshold_active:
        return (
            ReviewChurnWaitBound(
                mode="threshold",
                escalated_count=escalated_count,
                escalated_at=escalated_at,
            ),
            None,
        )
    if no_alt_active:
        return (
            ReviewChurnWaitBound(
                mode="no_alt",
                no_alt_count=reassigned_count,
                no_alt_at=last_reassigned_at,
                no_alt_owner=previous_owner,
            ),
            None,
        )
    if has_open_review_churn_blocker:
        return ReviewChurnWaitBound(mode="blocker"), None
    return None, "review-churn escalation has already been consumed"


def _review_churn_escalation_is_active(
    task: dict[str, Any],
    *,
    state: dict[str, Any] | None = None,
) -> tuple[bool, str | None]:
    """Return whether a task has an active, unconsumed review-churn escalation."""
    wait_bound, error = _resolve_active_review_churn_wait(task, state=state)
    return wait_bound is not None, error


def continuation_approval_gate_error(
    task: dict[str, Any],
    *,
    state: dict[str, Any] | None = None,
) -> str | None:
    """Return why a task is not eligible for Human/Ops continuation.

    Continuation approval is deliberately narrower than a generic human gate:
    it is the release valve for review-churn escalation only.  Credentials,
    deployment, production, external-data, and other human gates remain
    independently fail-closed even when an operator is able to issue an
    approval for some other task.
    """
    if not isinstance(task, dict):
        return "task record is not an object"
    if str(task.get("status") or "").strip().lower() != "blocked":
        return "task is not blocked"
    waiting_for = str(task.get("waiting_for") or "").strip().casefold()
    if waiting_for not in {"human/ops", "human", "ops"}:
        return "task is not waiting for Human/Ops"
    if task.get("task_class") == "human_gate" or bool(task.get("non_dispatchable")):
        return "task is a separate human or non-dispatchable gate"
    if task.get("requires_human_approval") is True or task.get("human_required_roles"):
        return "task carries an independent human approval gate"
    for gate_field in (
        "credentials_gate",
        "credential_gate",
        "deployment_gate",
        "production_gate",
        "external_data_gate",
        "human_gate",
    ):
        if task.get(gate_field):
            return f"task carries an independent {gate_field}"
    gate_status = str(task.get("gate_status") or "").strip().casefold()
    if gate_status.startswith("pending_human"):
        return "task carries an independent human gate status"

    if "blocker_provenance" in task:
        provenance_error = blocker_provenance_error(task)
        if provenance_error:
            return provenance_error
    is_active, active_error = _review_churn_escalation_is_active(task, state=state)
    if not is_active:
        return active_error
    if isinstance(state, dict):
        task_id = str(task.get("id") or "").strip()
        if task_id:
            eligible_open, ineligible_open = _legacy_open_human_blockers_partition(state, task_id)
            if (eligible_open or ineligible_open) and not eligible_open:
                return "task has open Human/Ops blockers that are not bound to a verifiable review_churn continuation"
    return None


def continuation_approval_is_expired(
    approval: dict[str, Any],
    *,
    now: datetime | None = None,
) -> bool:
    if not isinstance(approval, dict) or str(approval.get("status") or "").lower() != "issued":
        return False
    expires_at = parse_timestamp(approval.get("expires_at"))
    if expires_at is None:
        return False
    current = now or datetime.now(UTC)
    if current.tzinfo is None:
        current = current.replace(tzinfo=UTC)
    return expires_at.astimezone(UTC) <= current.astimezone(UTC)


def continuation_approval_is_version_superseded(
    task: dict[str, Any],
    approval: dict[str, Any],
    *,
    now: datetime | None = None,
) -> bool:
    """Return True only for a well-formed issued approval older than task_event_version.

    Expired approvals are retired as ``expired`` rather than ``rejected``, and
    malformed, tampered, wrong-scope, wrong-issuer, or future-version records
    return False so they remain fail-closed.
    """
    if not isinstance(task, dict) or not isinstance(approval, dict):
        return False
    if str(approval.get("status") or "").strip().lower() != "issued":
        return False
    task_id = str(task.get("id") or "").strip()
    if not task_id:
        return False
    if str(approval.get("task_id") or "").strip() != task_id:
        return False
    if str(approval.get("task_scope") or "").strip() != task_id:
        return False
    scope = approval.get("scope")
    scoped_task_id = scope.get("task_id") if isinstance(scope, dict) else scope
    if str(scoped_task_id or "").strip() != task_id:
        return False
    if canonical_agent_name(approval.get("issued_by")) != "Human/Ops":
        return False
    if not str(approval.get("approval_id") or "").strip():
        return False
    if not _continuation_approval_nonce_is_valid(approval.get("nonce")):
        return False
    reason = str(approval.get("reason") or "").strip()
    if not reason or len(reason) > CONTINUATION_APPROVAL_MAX_REASON_LENGTH:
        return False
    issued_at = parse_timestamp(approval.get("issued_at"))
    expires_at = parse_timestamp(approval.get("expires_at"))
    if issued_at is None or expires_at is None:
        return False
    current = now or datetime.now(UTC)
    if current.tzinfo is None:
        current = current.replace(tzinfo=UTC)
    current = current.astimezone(UTC)
    if issued_at.astimezone(UTC) > current:
        return False
    if expires_at.astimezone(UTC) <= issued_at.astimezone(UTC):
        return False
    if expires_at.astimezone(UTC) <= current:
        return False
    if "task_event_version" not in approval:
        return False
    raw_approval_version = approval.get("task_event_version")
    if type(raw_approval_version) is not int or raw_approval_version < 0:
        return False
    task_event_version, version_error = _continuation_task_event_version(task)
    if version_error:
        return False
    return raw_approval_version < task_event_version


def retire_expired_continuation_approval(
    task: dict[str, Any],
    *,
    now: str,
) -> dict[str, Any]:
    approval = task["human_continuation_approval"]
    expired = dict(approval)
    expired.update(
        {
            "status": "expired",
            "expired_at": now,
            "consumed_at": None,
            "consumed_by": None,
            "consumption_reason": "approval expired before Supervisor consumption",
        }
    )
    history = task.get("human_continuation_approval_history")
    history = list(history) if isinstance(history, list) else []
    history.append(expired)
    task["human_continuation_approval_history"] = history
    task.pop("human_continuation_approval", None)
    return expired


def retire_superseded_continuation_approval(
    task: dict[str, Any],
    *,
    now: str,
    reason: str,
    rejected_by: str,
    superseded_by_task_event_version: int | None = None,
) -> dict[str, Any]:
    approval = task["human_continuation_approval"]
    rejected = dict(approval)
    updates: dict[str, Any] = {
        "status": "rejected",
        "rejected_at": now,
        "rejected_by": rejected_by,
        "rejection_reason": reason,
        "consumed_at": None,
        "consumed_by": None,
        "consumption_reason": reason,
    }
    if type(superseded_by_task_event_version) is int and superseded_by_task_event_version >= 0:
        updates["superseded_by_task_event_version"] = superseded_by_task_event_version
    rejected.update(updates)
    history = task.get("human_continuation_approval_history")
    history = list(history) if isinstance(history, list) else []
    history.append(rejected)
    task["human_continuation_approval_history"] = history
    task.pop("human_continuation_approval", None)
    return rejected


def continuation_approval_validation_error(
    task: dict[str, Any],
    approval: dict[str, Any],
    *,
    now: datetime | None = None,
    state: dict[str, Any] | None = None,
) -> str | None:
    """Validate the immutable facts Supervisor needs before consuming approval."""
    gate_error = continuation_approval_gate_error(task, state=state)
    if gate_error:
        return gate_error
    if not isinstance(approval, dict):
        return "approval record is not an object"
    if "blocker_provenance" in task or "blocker_authority_digest" in approval:
        if approval.get("blocker_authority_digest") != blocker_authority_digest(task):
            return "approval blocker authority does not match the task"
        record_id = (task.get("blocker_provenance") or {}).get("record_id")
        if approval.get("blocker_provenance_id") != record_id:
            return "approval blocker provenance does not match the task"
    if str(approval.get("status") or "").strip().lower() != "issued":
        return "approval is not in issued state"

    task_id = str(task.get("id") or "").strip()
    if not task_id:
        return "task has no id"
    if str(approval.get("task_id") or "").strip() != task_id:
        return "approval task scope does not match the task"
    if str(approval.get("task_scope") or "").strip() != task_id:
        return "approval task_scope does not match the task"
    scope = approval.get("scope")
    scoped_task_id = scope.get("task_id") if isinstance(scope, dict) else scope
    if str(scoped_task_id or "").strip() != task_id:
        return "approval scope does not match the task"
    for epoch_field in ("review_reopen_count", "review_churn_escalated_at_count"):
        if epoch_field not in approval:
            continue
        if isinstance(approval.get(epoch_field), bool):
            return f"approval {epoch_field} is malformed"
        try:
            approval_epoch = max(0, int(approval.get(epoch_field) or 0))
            task_epoch = max(0, int(task.get(epoch_field) or 0))
        except (TypeError, ValueError):
            return f"approval {epoch_field} is malformed"
        if approval_epoch != task_epoch:
            return f"approval {epoch_field} does not match the task"
    if "review_churn_escalated_at" in approval and approval.get("review_churn_escalated_at") != task.get(
        "review_churn_escalated_at"
    ):
        return "approval review-churn escalation epoch does not match the task"
    if "review_churn_reassigned_at_count" in approval:
        raw_approval_reassigned = approval.get("review_churn_reassigned_at_count")
        if isinstance(raw_approval_reassigned, bool):
            return "approval review_churn_reassigned_at_count is malformed"
        try:
            approval_reassigned = max(0, int(raw_approval_reassigned or 0))
            task_reassigned = max(0, int(task.get("review_churn_reassigned_at_count") or 0))
        except (TypeError, ValueError):
            return "approval review_churn_reassigned_at_count is malformed"
        if approval_reassigned != task_reassigned:
            return "approval review_churn_reassigned_at_count does not match the task"
    if "review_churn_last_reassigned_at" in approval and (
        str(approval.get("review_churn_last_reassigned_at") or "").strip()
        != str(task.get("review_churn_last_reassigned_at") or "").strip()
    ):
        return "approval review_churn_last_reassigned_at does not match the task"
    if "review_churn_previous_owner" in approval:
        approval_prev = canonical_agent_name(approval.get("review_churn_previous_owner"))
        task_prev = canonical_agent_name(task.get("review_churn_previous_owner"))
        task_owner = canonical_agent_name(task.get("owner"))
        if (
            not approval_prev
            or approval_prev.casefold() != task_prev.casefold()
            or approval_prev.casefold() != task_owner.casefold()
        ):
            return "approval review_churn_previous_owner does not match the task"
    if "task_event_version" in approval:
        raw_approval_version = approval.get("task_event_version")
        if type(raw_approval_version) is not int or raw_approval_version < 0:
            return "approval task_event_version is malformed"
        task_event_version, version_error = _continuation_task_event_version(task)
        if version_error:
            return f"task {version_error}"
        if raw_approval_version != task_event_version:
            return "approval task_event_version does not match the task"
    if "covered_blocker_refs" in approval:
        raw_covered = approval.get("covered_blocker_refs")
        if not isinstance(raw_covered, list):
            return "approval covered_blocker_refs is malformed"
        if len(raw_covered) > 1:
            return "approval covers multiple blockers; bind a single provable blocker identity or escalate to Supervisor"
        if len(raw_covered) == 1:
            entry = raw_covered[0]
            if not isinstance(entry, dict):
                return "approval covered_blocker_refs entry is malformed"
            has_valid_v1 = (
                entry.get("event_schema_version") == 1
                and bool(str(entry.get("event_id") or "").strip())
                and type(entry.get("event_version")) is int
                and entry["event_version"] > 0
            )
            has_valid_legacy = (
                isinstance(entry.get("legacy_blocker_fingerprint"), str)
                and bool(entry["legacy_blocker_fingerprint"].strip())
            )
            if not (has_valid_v1 or has_valid_legacy):
                return "approval covered_blocker_refs entry is malformed"
            if has_valid_v1 and "task_event_version" in approval:
                raw_approval_version = approval.get("task_event_version")
                if type(raw_approval_version) is int and entry["event_version"] > raw_approval_version:
                    return "approval covered_blocker_refs event_version exceeds task_event_version"
    if isinstance(state, dict):
        eligible_open, ineligible_open = _legacy_open_human_blockers_partition(state, task_id)
        open_human_blockers = eligible_open + ineligible_open
        if "covered_blocker_refs" in approval:
            raw_covered = approval.get("covered_blocker_refs")
            if isinstance(raw_covered, list) and len(raw_covered) == 1:
                bound_blocker = _find_blocker_by_identity_ref(state, task_id, raw_covered[0])
                if bound_blocker is None or not _is_continuation_eligible_blocker(
                    task_id, bound_blocker
                ):
                    return "approval covered_blocker_refs does not match an open verifiable review_churn blocker"
            elif isinstance(raw_covered, list) and len(raw_covered) == 0:
                if open_human_blockers:
                    return "task has open Human/Ops blockers that are not bound to a verifiable review_churn continuation"
        elif open_human_blockers:
            if not eligible_open:
                return "task has no open verifiable review_churn blocker for continuation"
            if len(eligible_open) > 1:
                return "task has multiple open review_churn Human/Ops blockers without covered_blocker_refs; escalate ambiguity to Supervisor"
    active_wait, active_error = _resolve_active_review_churn_wait(task, state=state)
    if active_wait is None:
        return active_error
    has_no_alt_fields = _approval_has_no_alt_binding(approval)
    raw_blocker_refs = approval.get("covered_blocker_refs")
    has_bound_blocker_ref = isinstance(raw_blocker_refs, list) and len(raw_blocker_refs) > 0
    if active_wait.mode == "no_alt":
        if has_no_alt_fields:
            approval_wait = _approval_review_churn_wait_bound(
                task, approval, has_bound_blocker_ref=has_bound_blocker_ref
            )
            if approval_wait != active_wait:
                return "approval review-churn wait binding does not match active candidate-exhaustion wait"
        elif _approval_uses_v2_wait_format(approval):
            if (
                _continuation_nonnegative_int(approval.get("review_churn_escalated_at_count")) > 0
                or bool(str(approval.get("review_churn_escalated_at") or "").strip())
            ):
                return "approval binds settled threshold escalation instead of active candidate-exhaustion wait"
            return "approval review-churn wait binding does not match active candidate-exhaustion wait"
        elif _continuation_nonnegative_int(approval.get("review_churn_escalated_at_count")) > 0:
            legacy_error = _legacy_overlapping_no_alt_wait_error(
                task,
                approval,
                active_wait,
                state=state,
                for_consumption=True,
            )
            if legacy_error:
                return legacy_error
        else:
            if (
                "review_reopen_count" not in approval
                or isinstance(approval.get("review_reopen_count"), bool)
                or _continuation_nonnegative_int(approval.get("review_reopen_count"))
                != active_wait.no_alt_count
            ):
                return "approval review_reopen_count does not match active candidate-exhaustion round"
        effective_wait = active_wait
    elif active_wait.mode == "threshold":
        if has_no_alt_fields:
            return "approval binds candidate-exhaustion wait instead of active threshold escalation"
        effective_wait = active_wait
    else:
        if has_no_alt_fields:
            return "approval binds candidate-exhaustion wait instead of active review-churn blocker"
        effective_wait = active_wait
    if "covered_reopen_refs" in approval:
        raw_reopens = approval.get("covered_reopen_refs")
        if not isinstance(raw_reopens, list):
            return "approval covered_reopen_refs is malformed"
        raw_approval_version = approval.get("task_event_version")
        approval_version = raw_approval_version if type(raw_approval_version) is int and raw_approval_version >= 0 else None
        bound_blocker = (
            _find_blocker_by_identity_ref(state, task_id, raw_blocker_refs[0])
            if has_bound_blocker_ref and len(raw_blocker_refs) == 1
            else None
        )
        if effective_wait.mode == "no_alt" and not has_bound_blocker_ref and not raw_reopens:
            return "approval covered_reopen_refs must bind verifiable same-round review_reopen_history evidence"
        valid_churn_reopens = {
            (entry["event_id"], entry["event_version"])
            for entry in _continuation_provable_reopen_refs(
                task,
                task_id,
                task_event_version=approval_version,
                wait_bound=effective_wait,
                bound_blocker=bound_blocker,
                has_bound_blocker_ref=has_bound_blocker_ref,
            )
        }
        for entry in raw_reopens:
            if not isinstance(entry, dict):
                return "approval covered_reopen_refs entry is malformed"
            ev_id = str(entry.get("event_id") or "").strip()
            ev_ver = entry.get("event_version")
            if entry.get("event_schema_version") != 1 or not ev_id or type(ev_ver) is not int or ev_ver <= 0:
                return "approval covered_reopen_refs entry is malformed"
            if approval_version is not None and ev_ver > approval_version:
                return "approval covered_reopen_refs event_version exceeds task_event_version"
            if (ev_id, ev_ver) not in valid_churn_reopens:
                return "approval covered_reopen_refs does not match a valid substantive churn reopen"
    if canonical_agent_name(approval.get("issued_by")) != "Human/Ops":
        return "approval issuer is not Human/Ops"
    if not str(approval.get("approval_id") or "").strip():
        return "approval id is missing"
    if not _continuation_approval_nonce_is_valid(approval.get("nonce")):
        return "approval nonce is missing or malformed"
    reason = str(approval.get("reason") or "").strip()
    if not reason or len(reason) > CONTINUATION_APPROVAL_MAX_REASON_LENGTH:
        return "approval reason is missing or too long"

    issued_at = parse_timestamp(approval.get("issued_at"))
    expires_at = parse_timestamp(approval.get("expires_at"))
    if issued_at is None or expires_at is None:
        return "approval issued_at and expires_at must be timezone-aware timestamps"
    current = now or datetime.now(UTC)
    if current.tzinfo is None:
        current = current.replace(tzinfo=UTC)
    current = current.astimezone(UTC)
    if issued_at.astimezone(UTC) > current:
        return "approval was issued in the future"
    if expires_at.astimezone(UTC) <= issued_at.astimezone(UTC):
        return "approval expires before or at issue time"
    if expires_at.astimezone(UTC) <= current:
        return "approval has expired"
    return None


def _timestamp_strictly_later(candidate: Any, reference: Any) -> bool:
    left = parse_timestamp(candidate)
    right = parse_timestamp(reference)
    if left is None or right is None:
        return False
    return left.astimezone(UTC) > right.astimezone(UTC)


def _truncate_status_description(text: str, limit: int = 140) -> str:
    cleaned = " ".join(str(text or "").split())
    if len(cleaned) <= limit:
        return cleaned
    return cleaned[: max(0, limit - 3)].rstrip() + "..."


def _normalized_task_event_ref(task_id: str, record: Any) -> tuple[str, str, int] | None:
    if not task_id or not isinstance(record, dict):
        return None
    ref_task_id = str(record.get("task_id") or task_id).strip()
    if ref_task_id != task_id:
        return None
    if record.get("event_schema_version") == 1:
        event_id = str(record.get("event_id") or "").strip()
        version = record.get("event_version")
        if event_id and type(version) is int and version > 0:
            return (task_id, event_id, version)
    legacy_id = str(record.get("legacy_event_id") or "").strip()
    if legacy_id.startswith("legacy:") and len(legacy_id) > len("legacy:"):
        return (task_id, legacy_id, 0)
    return None


def _record_matches_task_event_ref(record: Any, ref: tuple[str, str, int] | None) -> bool:
    if ref is None or not isinstance(record, dict):
        return False
    if ref[2] > 0:
        return (
            record.get("event_schema_version") == 1
            and str(record.get("task_id") or "").strip() == ref[0]
            and str(record.get("event_id") or "").strip() == ref[1]
            and type(record.get("event_version")) is int
            and record.get("event_version") == ref[2]
        )
    if ref[1].startswith("legacy:"):
        is_v1 = (
            record.get("event_schema_version") == 1
            and type(record.get("event_version")) is int
            and record.get("event_version") > 0
        )
        return (
            not is_v1
            and str(record.get("task_id") or "").strip() == ref[0]
            and str(record.get("legacy_event_id") or "").strip() == ref[1]
        )
    return False


def _legacy_task_event_id(task_id: str, kind: str, payload: dict[str, Any]) -> str:
    canonical = json.dumps(
        {"task_id": task_id, "kind": kind, **payload},
        sort_keys=True,
        ensure_ascii=False,
        separators=(",", ":"),
    )
    return f"legacy:{hashlib.sha256(canonical.encode('utf-8')).hexdigest()[:32]}"


def _event_ref_to_dict(ref: tuple[str, str, int]) -> dict[str, Any]:
    if ref[2] > 0:
        return {
            "event_schema_version": 1,
            "task_id": ref[0],
            "event_id": ref[1],
            "event_version": ref[2],
        }
    return {
        "task_id": ref[0],
        "legacy_event_id": ref[1],
    }


class OrchestratorDecisionCoverage(NamedTuple):
    bound_v1_refs: frozenset[tuple[str, int]]
    bound_legacy_ids: frozenset[str]


def task_orchestrator_decision_coverage(
    task: dict[str, Any],
    task_id: str,
) -> OrchestratorDecisionCoverage:
    bound_v1_refs: set[tuple[str, int]] = set()
    bound_legacy_ids: set[str] = set()

    for entry in task.get("note_history") or []:
        if not isinstance(entry, dict):
            continue
        if canonical_agent_name(entry.get("agent")) != "Orchestrator":
            continue
        ver = entry.get("event_version")
        event_id = str(entry.get("event_id") or "").strip()
        if not (
            entry.get("event_schema_version") == 1
            and type(ver) is int
            and ver > 0
            and event_id
            and str(entry.get("task_id") or task_id).strip() == task_id
        ):
            continue
        if "decided_event" in entry:
            ref = _normalized_task_event_ref(task_id, entry.get("decided_event"))
            if ref is not None and ref[2] > 0 and ref[2] < ver:
                bound_v1_refs.add((ref[1], ref[2]))
            elif ref is not None and ref[2] == 0 and ref[1].startswith("legacy:"):
                bound_legacy_ids.add(ref[1])
            # Malformed or future decided_event fails closed.
        # Ordinary Orchestrator notes without decided_event never settle or cover events.

    return OrchestratorDecisionCoverage(
        bound_v1_refs=frozenset(bound_v1_refs),
        bound_legacy_ids=frozenset(bound_legacy_ids),
    )


def orchestrator_decision_covers_event(
    coverage: OrchestratorDecisionCoverage,
    *,
    task_id: str,
    event_id: str = "",
    event_version: int = 0,
    legacy_event_id: str = "",
    event_at: str = "",
    decision_event: dict[str, Any] | None = None,
    reopen_count: int = 0,
) -> bool:
    if event_version > 0 and event_id:
        if (event_id, event_version) in coverage.bound_v1_refs:
            return True
        return False
    if legacy_event_id and legacy_event_id in coverage.bound_legacy_ids:
        return True
    if isinstance(decision_event, dict) and str(decision_event.get("task_id") or "").strip() == task_id:
        handed_legacy_id = str(decision_event.get("legacy_event_id") or "").strip()
        legacy_matches = not (legacy_event_id and handed_legacy_id) or handed_legacy_id == legacy_event_id
        presented = (
            legacy_matches
            and not _timestamp_strictly_later(event_at, decision_event.get("at"))
            and _continuation_nonnegative_int(decision_event.get("review_reopen_count")) >= reopen_count
        )
        if presented:
            if (
                decision_event.get("settled_by_event_id")
                and handed_legacy_id
                and handed_legacy_id in coverage.bound_legacy_ids
            ):
                return True
    return False


class TaskDecisionEvent(NamedTuple):
    """One native note/reopen, identified the way ``task_command_event`` wrote it.

    ``version`` is 0 for a record that predates (or does not carry) the event
    contract. That is unknown history, never an adjudication. ``legacy_id``
    gives such a record a stable identity derived only from immutable native
    fields so its Orchestrator wait can be restored once without duplicating
    blockers or handoffs.
    """

    kind: str
    event_id: str
    version: int
    at: str
    agent: str
    message: str
    legacy_id: str = ""


def _task_event_from_entry(task_id: str, kind: str, entry: dict[str, Any]) -> TaskDecisionEvent:
    version = entry.get("event_version")
    event_id = str(entry.get("event_id") or "").strip()
    native = (
        entry.get("event_schema_version") == 1
        and type(version) is int
        and version > 0
        and bool(event_id)
        and str(entry.get("task_id") or task_id).strip() == task_id
    )
    return TaskDecisionEvent(
        kind=kind,
        event_id=event_id if native else "",
        version=version if native else 0,
        at=str(entry.get("ts") or entry.get("at") or entry.get("created_at") or "").strip(),
        agent=str(entry.get("agent") or entry.get("by") or entry.get("from") or "").strip(),
        message=str(entry.get("message") or "").strip(),
    )


def _is_substantive_reopen_entry(entry: dict[str, Any]) -> bool:
    return bool(orchestrator_common.substantive_review_reopen_count({"review_reopen_history": [entry]}))


def _dict_entries(value: Any) -> list[dict[str, Any]]:
    return [item for item in value if isinstance(item, dict)] if isinstance(value, list) else []


def _legacy_reopen_event_for_task(
    task: dict[str, Any],
    task_id: str,
    *,
    coverage: OrchestratorDecisionCoverage | None = None,
) -> TaskDecisionEvent | None:
    """The reopen round no versioned event identifies, if one is still unaccounted for.

    Only a recorded checkpoint for that round (a rotation or a consumed
    continuation, or Orchestrator's own decision record) accounts for it.
    """
    history = _dict_entries(task.get("review_reopen_history"))
    reopen_count = orchestrator_common.substantive_review_reopen_count(task)
    checkpoint = _continuation_nonnegative_int(task.get("review_churn_reassigned_at_count"))
    handled_count = checkpoint if checkpoint <= reopen_count else 0
    decision_times = [task.get("review_churn_last_reassigned_at")]
    decision = task.get("review_churn_supervisor_decision")
    if isinstance(decision, dict) and canonical_agent_name(decision.get("actor")) == "Orchestrator":
        decision_times.append(decision.get("at"))
        decided_count = _continuation_nonnegative_int(decision.get("count"))
        if decided_count <= reopen_count:
            handled_count = max(handled_count, decided_count)

    identified_count = max(
        (
            _continuation_nonnegative_int(entry.get("count"))
            for entry in history
            if _task_event_from_entry(task_id, "reopen", entry).version
            and _is_substantive_reopen_entry(entry)
        ),
        default=0,
    )
    decision_event = task.get("review_churn_decision_event")
    if (
        isinstance(decision_event, dict)
        and str(decision_event.get("task_id") or "").strip() == task_id
        and str(decision_event.get("kind") or "").strip() == "reopen"
    ):
        de_ref = _normalized_task_event_ref(task_id, decision_event)
        if (
            de_ref is not None
            and de_ref[2] > 0
            and coverage is not None
            and orchestrator_decision_covers_event(
                coverage,
                task_id=task_id,
                event_id=de_ref[1],
                event_version=de_ref[2],
                decision_event=decision_event,
                reopen_count=reopen_count,
            )
        ):
            de_count = _continuation_nonnegative_int(decision_event.get("review_reopen_count"))
            if de_count <= reopen_count:
                identified_count = max(identified_count, de_count)
    if reopen_count > max(handled_count, identified_count):
        indexed_findings = [
            (idx, entry)
            for idx, entry in enumerate(history)
            if _is_substantive_reopen_entry(entry)
        ]
        if indexed_findings:
            finding_idx, finding = indexed_findings[-1]
            event = _task_event_from_entry(task_id, "reopen", finding)
            at = event.at or str(task.get("last_review_reopen_at") or "").strip()
            legacy_id = _legacy_task_event_id(
                task_id,
                "reopen",
                {
                    "reopen_count": reopen_count,
                    "history_index": finding_idx,
                    "at": at,
                    "agent": event.agent,
                    "owner": str(finding.get("owner") or "").strip(),
                    "reason": str(finding.get("reason") or "").strip(),
                    "category": str(finding.get("category") or "").strip(),
                    "message": event.message,
                },
            )
            return event._replace(
                event_id="",
                version=0,
                at=at,
                message=event.message or str(task.get("next") or "").strip(),
                legacy_id=legacy_id,
            )
        at = str(task.get("last_review_reopen_at") or "").strip()
        legacy_id = _legacy_task_event_id(
            task_id,
            "reopen",
            {"reopen_count": reopen_count, "at": at},
        )
        return TaskDecisionEvent(
            kind="reopen",
            event_id="",
            version=0,
            at=at,
            agent="",
            message=str(task.get("next") or "").strip(),
            legacy_id=legacy_id,
        )
    if not history:
        return None
    latest = _task_event_from_entry(task_id, "recovery reopen", history[-1])
    if latest.version or _is_substantive_reopen_entry(history[-1]):
        return None
    legacy_id = _legacy_task_event_id(
        task_id,
        "recovery reopen",
        {
            "history_index": len(history) - 1,
            "count": _continuation_nonnegative_int(history[-1].get("count")),
            "at": latest.at,
            "agent": latest.agent,
            "owner": str(history[-1].get("owner") or "").strip(),
            "reason": str(history[-1].get("reason") or "").strip(),
            "category": str(history[-1].get("category") or "").strip(),
            "message": latest.message,
        },
    )
    latest = latest._replace(legacy_id=legacy_id)
    if not latest.at:
        return None if _continuation_nonnegative_int(history[-1].get("count")) <= handled_count else latest
    return None if any(_timestamp_strictly_later(at, latest.at) for at in decision_times) else latest


def task_undecided_decision_events(
    task: dict[str, Any] | None,
    *,
    state: dict[str, Any] | None = None,
    include_legacy_reopen: bool = True,
    include_unsettled_decision_event: bool = False,
) -> list[TaskDecisionEvent]:
    """Return every note/reopen (and optionally unsettled handover) lacking a valid decision."""
    if not isinstance(task, dict):
        return []
    task_status = str(task.get("status") or "").strip().lower()
    if task_status in {"done", "archived", "cancelled"}:
        return []
    task_id = str(task.get("id") or "").strip()
    if not task_id:
        return []

    board = state if isinstance(state, dict) else {}
    coverage = task_orchestrator_decision_coverage(task, task_id)
    continuation_coverage = task_continuation_decision_coverage(task, task_id, state=board)
    decision_event = task.get("review_churn_decision_event")
    if not isinstance(decision_event, dict) or str(decision_event.get("task_id") or "").strip() != task_id:
        decision_event = {}
    reopen_count = orchestrator_common.substantive_review_reopen_count(task)

    events: list[TaskDecisionEvent] = []
    for idx, entry in enumerate(_dict_entries(task.get("note_history"))):
        note_event = _task_event_from_entry(task_id, "note", entry)
        if canonical_agent_name(note_event.agent) == "Orchestrator":
            continue
        if not note_event.version:
            note_event = note_event._replace(
                legacy_id=_legacy_task_event_id(
                    task_id,
                    "note",
                    {
                        "history_index": idx,
                        "at": note_event.at,
                        "agent": note_event.agent,
                        "message": note_event.message,
                    },
                )
            )
        events.append(note_event)

    reopen_meta: dict[tuple[str, int], tuple[bool, int]] = {}
    for entry in _dict_entries(task.get("review_reopen_history")):
        event = _task_event_from_entry(task_id, "reopen", entry)
        if not event.version:
            continue
        events.append(event)
        reopen_meta[(event.event_id, event.version)] = (
            _is_substantive_reopen_entry(entry),
            _continuation_nonnegative_int(entry.get("count")),
        )

    known_ids = {event.event_id for event in events if event.event_id}
    for entry in _dict_entries(board.get("handoffs")):
        if str(entry.get("task_id") or "").strip() != task_id:
            continue
        if canonical_agent_name(entry.get("to")) == "Orchestrator":
            continue
        event = _task_event_from_entry(task_id, "reopen", entry)
        if not event.version or event.event_id in known_ids:
            continue
        events.append(event)
        reopen_meta[(event.event_id, event.version)] = (True, reopen_count)

    if include_legacy_reopen:
        legacy = _legacy_reopen_event_for_task(
            task, task_id, coverage=coverage
        )
        if legacy is not None:
            events.append(legacy)

    def _is_decided(event: TaskDecisionEvent) -> bool:
        if event.kind == "reopen":
            if event.version > 0:
                is_churn, entry_count = reopen_meta.get((event.event_id, event.version), (False, 0))
            else:
                is_churn, entry_count = (True, reopen_count)
            if continuation_decision_covers_event(
                continuation_coverage,
                event_kind=event.kind,
                event_id=event.event_id,
                event_version=event.version,
                is_churn_reopen=is_churn,
                reopen_count=entry_count,
                event_at=event.at,
            ):
                return True
        return orchestrator_decision_covers_event(
            coverage,
            task_id=task_id,
            event_id=event.event_id,
            event_version=event.version,
            legacy_event_id=event.legacy_id,
            event_at=event.at,
            decision_event=decision_event,
            reopen_count=reopen_count,
        )

    undecided = [event for event in events if not _is_decided(event)]
    if include_unsettled_decision_event and decision_event and not decision_event.get("settled_by_event_id"):
        de_ref = _normalized_task_event_ref(task_id, decision_event)
        if de_ref is not None:
            already_present = any(
                (de_ref[2] > 0 and ev.event_id == de_ref[1] and ev.version == de_ref[2])
                or (de_ref[2] == 0 and ev.legacy_id == de_ref[1])
                for ev in undecided
            )
            if not already_present and not orchestrator_decision_covers_event(
                coverage,
                task_id=task_id,
                event_id=de_ref[1] if de_ref[2] > 0 else "",
                event_version=de_ref[2],
                legacy_event_id=de_ref[1] if de_ref[2] == 0 else "",
                event_at=str(decision_event.get("at") or "").strip(),
                decision_event=decision_event,
                reopen_count=reopen_count,
            ):
                undecided.append(
                    TaskDecisionEvent(
                        kind="decision_event",
                        event_id=de_ref[1] if de_ref[2] > 0 else "",
                        version=de_ref[2],
                        at=str(decision_event.get("at") or "").strip(),
                        agent="Orchestrator",
                        message=str(decision_event.get("message") or "").strip(),
                        legacy_id=de_ref[1] if de_ref[2] == 0 else "",
                    )
                )
        else:
            undecided.append(
                TaskDecisionEvent(
                    kind="decision_event",
                    event_id="",
                    version=0,
                    at=str(decision_event.get("at") or "").strip(),
                    agent="Orchestrator",
                    message=str(decision_event.get("message") or "").strip(),
                )
            )
    return undecided


def task_newest_undecided_decision_event(
    task: dict[str, Any] | None,
    *,
    state: dict[str, Any] | None = None,
    include_legacy_reopen: bool = True,
    include_unsettled_decision_event: bool = False,
) -> TaskDecisionEvent | None:
    undecided = task_undecided_decision_events(
        task,
        state=state,
        include_legacy_reopen=include_legacy_reopen,
        include_unsettled_decision_event=include_unsettled_decision_event,
    )
    return max(undecided, key=lambda event: event.version) if undecided else None


def build_orchestrator_decision_event(
    task: dict[str, Any],
    event: TaskDecisionEvent,
    *,
    at: str,
    task_id: str | None = None,
    owner: str | None = None,
    reviewer: str | None = None,
    reopen_count: int | None = None,
    wait_origin: str | None = None,
) -> dict[str, Any]:
    resolved_task_id = str(task_id or task.get("id") or "").strip()
    resolved_owner = str(owner if owner is not None else (task.get("owner") or "")).strip()
    resolved_reviewer = str(
        reviewer if reviewer is not None else (task.get("reviewer") or "")
    ).strip()
    resolved_reopen_count = (
        orchestrator_common.substantive_review_reopen_count(task)
        if reopen_count is None
        else max(0, int(reopen_count))
    )
    record: dict[str, Any] = {
        "event_schema_version": 1,
        "event_id": event.event_id,
        "event_version": event.version,
        "task_id": resolved_task_id,
        "kind": event.kind,
        "at": at,
        "owner": resolved_owner,
        "reviewer": resolved_reviewer,
        "review_reopen_count": resolved_reopen_count,
        "task_event_version": _continuation_nonnegative_int(task.get("task_event_version")),
    }
    if not event.version and event.legacy_id:
        record["legacy_event_id"] = event.legacy_id
    if wait_origin:
        record["wait_origin"] = wait_origin
    return record


def task_undecided_decision_reason(
    task: dict[str, Any] | None,
    *,
    state: dict[str, Any] | None = None,
    include_legacy_reopen: bool | None = None,
    include_unsettled_decision_event: bool = True,
) -> str | None:
    if not isinstance(task, dict):
        return None
    if include_legacy_reopen is None:
        include_legacy_reopen = str(task.get("status") or "").strip().lower() not in {
            "review",
            "review_approved",
        }
    event = task_newest_undecided_decision_event(
        task,
        state=state,
        include_legacy_reopen=include_legacy_reopen,
        include_unsettled_decision_event=include_unsettled_decision_event,
    )
    if event is None:
        return None
    if event.kind == "decision_event":
        return "pending Supervisor decision event"
    if event.version > 0:
        return f"undecided {event.kind} event v{event.version} by {event.agent or 'actor'}"
    return f"undecided {event.kind} by {event.agent or 'actor'}"


def _task_known_event_refs(
    state: dict[str, Any],
    task: dict[str, Any],
    task_id: str,
) -> set[tuple[str, str, int]]:
    refs: set[tuple[str, str, int]] = set()
    de = task.get("review_churn_decision_event")
    if isinstance(de, dict):
        ref = _normalized_task_event_ref(task_id, de)
        if ref is not None:
            refs.add(ref)
    for idx, entry in enumerate(task.get("note_history") or []):
        if not isinstance(entry, dict):
            continue
        if canonical_agent_name(entry.get("agent")) == "Orchestrator":
            continue
        ref = _normalized_task_event_ref(task_id, entry)
        if ref is not None:
            refs.add(ref)
        else:
            legacy_id = _legacy_task_event_id(
                task_id,
                "note",
                {
                    "history_index": idx,
                    "at": str(entry.get("ts") or entry.get("at") or entry.get("created_at") or "").strip(),
                    "agent": str(entry.get("agent") or entry.get("by") or entry.get("from") or "").strip(),
                    "message": str(entry.get("message") or "").strip(),
                },
            )
            refs.add((task_id, legacy_id, 0))
    for entry in task.get("review_reopen_history") or []:
        if not isinstance(entry, dict):
            continue
        ref = _normalized_task_event_ref(task_id, entry)
        if ref is not None:
            refs.add(ref)
    legacy_reopen = _legacy_reopen_event_for_task(task, task_id)
    if legacy_reopen is not None and legacy_reopen.legacy_id:
        refs.add((task_id, legacy_reopen.legacy_id, 0))
    for collection_key in ("handoffs", "blockers"):
        for entry in state.get(collection_key) or []:
            if not isinstance(entry, dict) or str(entry.get("task_id") or "").strip() != task_id:
                continue
            ref = _normalized_task_event_ref(task_id, entry)
            if ref is not None:
                refs.add(ref)
    return refs


def _task_undecided_events(
    state: dict[str, Any],
    task: dict[str, Any],
    task_id: str,
) -> tuple[list[tuple[str, str, int]], bool]:
    undecided = task_undecided_decision_events(
        task,
        state=state,
        include_legacy_reopen=str(task.get("status") or "").strip().lower()
        not in {"review", "review_approved"},
        include_unsettled_decision_event=False,
    )
    undecided_v1 = [
        (task_id, ev.event_id, ev.version) for ev in undecided if ev.version > 0 and ev.event_id
    ]
    has_undecided_legacy = any(ev.version == 0 for ev in undecided)
    return undecided_v1, has_undecided_legacy


def _blocker_identity_ref(task_id: str, blocker: dict[str, Any]) -> dict[str, Any]:
    if (
        blocker.get("event_schema_version") == 1
        and str(blocker.get("event_id") or "").strip()
        and type(blocker.get("event_version")) is int
        and blocker["event_version"] > 0
    ):
        return {
            "event_schema_version": 1,
            "event_id": str(blocker["event_id"]).strip(),
            "event_version": blocker["event_version"],
        }
    fingerprint = hashlib.sha256(
        json.dumps(
            {
                "task_id": task_id,
                "owner": blocker.get("owner"),
                "waiting_for": blocker.get("waiting_for"),
                "kind": blocker.get("kind"),
                "created_at": blocker.get("created_at"),
                "message": blocker.get("message"),
            },
            sort_keys=True,
            ensure_ascii=False,
        ).encode()
    ).hexdigest()
    return {"legacy_blocker_fingerprint": fingerprint}


def _is_continuation_eligible_blocker(task_id: str, blocker: Any) -> bool:
    if not isinstance(blocker, dict) or str(blocker.get("task_id") or "").strip() != task_id:
        return False
    if str(blocker.get("status") or "").strip().lower() == "resolved":
        return False
    if str(blocker.get("waiting_for") or "").strip().casefold() not in {"human/ops", "human", "ops"}:
        return False
    if task_unresolved_human_or_independent_gate_reason(blocker):
        return False
    kind = str(blocker.get("kind") or "").strip().casefold()
    return kind == "review_churn"


def _find_blocker_by_identity_ref(
    state: dict[str, Any] | None,
    task_id: str,
    ref: Any,
) -> dict[str, Any] | None:
    """Return the unique blocker for ``task_id`` matching a single identity ref."""
    if not isinstance(state, dict) or not task_id or not isinstance(ref, dict):
        return None
    is_v1 = (
        ref.get("event_schema_version") == 1
        and bool(str(ref.get("event_id") or "").strip())
        and type(ref.get("event_version")) is int
        and ref["event_version"] > 0
    )
    legacy_fp = ref.get("legacy_blocker_fingerprint")
    is_legacy = isinstance(legacy_fp, str) and bool(legacy_fp.strip())
    if is_v1 == is_legacy:
        return None
    target_v1 = (str(ref["event_id"]).strip(), ref["event_version"]) if is_v1 else None
    target_fp = legacy_fp.strip() if is_legacy else None
    matches: list[dict[str, Any]] = []
    for blocker in state.get("blockers") or []:
        if not isinstance(blocker, dict) or str(blocker.get("task_id") or "").strip() != task_id:
            continue
        identity = _blocker_identity_ref(task_id, blocker)
        if target_v1 is not None:
            if (
                identity.get("event_schema_version") == 1
                and identity.get("event_id") == target_v1[0]
                and identity.get("event_version") == target_v1[1]
            ):
                matches.append(blocker)
        elif identity.get("legacy_blocker_fingerprint") == target_fp:
            matches.append(blocker)
    return matches[0] if len(matches) == 1 else None


def _legacy_open_human_blockers_partition(
    state: dict[str, Any],
    task_id: str,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Partition open Human/Ops blockers for ``task_id`` into ``(eligible, ineligible)``."""
    eligible: list[dict[str, Any]] = []
    ineligible: list[dict[str, Any]] = []
    for blocker in state.get("blockers") or []:
        if (
            not isinstance(blocker, dict)
            or str(blocker.get("task_id") or "").strip() != task_id
            or str(blocker.get("status") or "").strip().lower() == "resolved"
            or str(blocker.get("waiting_for") or "").strip().casefold()
            not in {"human/ops", "human", "ops"}
        ):
            continue
        if _is_continuation_eligible_blocker(task_id, blocker):
            eligible.append(blocker)
        else:
            ineligible.append(blocker)
    return eligible, ineligible


def _is_valid_sha256_hex(value: Any) -> bool:
    if not isinstance(value, str):
        return False
    candidate = value.strip()
    return len(candidate) == 64 and all(ch in "0123456789abcdefABCDEF" for ch in candidate)


def _continuation_provable_reopen_refs(
    task: dict[str, Any],
    task_id: str,
    *,
    task_event_version: int | None,
    wait_bound: ReviewChurnWaitBound | None,
    bound_blocker: dict[str, Any] | None = None,
    has_bound_blocker_ref: bool = False,
    issued_at: str = "",
    strict_before_issued: bool = False,
) -> list[dict[str, Any]]:
    """Return substantive v1 reopens provably linked to a review-churn continuation.

    Supports either threshold escalation (``wait_bound.mode == "threshold"``)
    or legacy candidate exhaustion (``wait_bound.mode == "no_alt"`` with a
    parseable ``no_alt_at`` timestamp and an exact same-round substantive v1
    reopen for ``no_alt_owner``). Ordinary owner-created blockers (empty/other
    ``kind``) or unverifiable blocker references have no verifiable linkage to
    any reviewer reopen and therefore cover none. Never falls back to
    ``task["review_reopen_count"]``.
    """
    if not task_id or wait_bound is None:
        return []
    if issued_at and parse_timestamp(issued_at) is None:
        return []
    if wait_bound.mode == "threshold":
        if wait_bound.escalated_count <= 0:
            return []
        bound_count = wait_bound.escalated_count
        bound_at = wait_bound.escalated_at
        require_exact_round = False
        expected_owner = ""
    elif wait_bound.mode == "no_alt":
        if wait_bound.no_alt_count <= 0 or parse_timestamp(wait_bound.no_alt_at) is None:
            return []
        expected_owner = canonical_agent_name(wait_bound.no_alt_owner)
        if not expected_owner:
            return []
        bound_count = wait_bound.no_alt_count
        bound_at = wait_bound.no_alt_at
        require_exact_round = True
    else:
        return []
    if has_bound_blocker_ref:
        if not isinstance(bound_blocker, dict):
            return []
        if str(bound_blocker.get("kind") or "").strip().casefold() != "review_churn":
            return []
    if bound_at and parse_timestamp(bound_at) is None:
        return []
    blocker_created_at = ""
    blocker_v1_ver: int | None = None
    if isinstance(bound_blocker, dict):
        blocker_created_at = str(bound_blocker.get("created_at") or "").strip()
        if blocker_created_at and parse_timestamp(blocker_created_at) is None:
            return []
        if (
            bound_blocker.get("event_schema_version") == 1
            and type(bound_blocker.get("event_version")) is int
            and bound_blocker["event_version"] > 0
        ):
            blocker_v1_ver = bound_blocker["event_version"]

    covered: list[dict[str, Any]] = []
    seen: set[tuple[str, int]] = set()
    matched_exact_round = False
    for entry in task.get("review_reopen_history") or []:
        if not isinstance(entry, dict):
            continue
        if not _is_substantive_reopen_entry(entry):
            continue
        entry_count = _continuation_nonnegative_int(entry.get("count"))
        if entry_count <= 0 or entry_count > bound_count:
            continue
        ref = _normalized_task_event_ref(task_id, entry)
        if ref is None or ref[2] <= 0:
            continue
        if task_event_version is not None and ref[2] > task_event_version:
            continue
        if blocker_v1_ver is not None and ref[2] > blocker_v1_ver:
            continue
        entry_at = str(entry.get("at") or entry.get("ts") or entry.get("created_at") or "").strip()
        if bound_at:
            if parse_timestamp(entry_at) is None or _timestamp_strictly_later(entry_at, bound_at):
                continue
        if blocker_created_at:
            if parse_timestamp(entry_at) is None or _timestamp_strictly_later(entry_at, blocker_created_at):
                continue
        if issued_at:
            if parse_timestamp(entry_at) is None:
                continue
            if strict_before_issued:
                if not _timestamp_strictly_later(issued_at, entry_at):
                    continue
            elif _timestamp_strictly_later(entry_at, issued_at):
                continue
        if require_exact_round and entry_count == bound_count:
            entry_owner = canonical_agent_name(entry.get("owner"))
            if entry_owner and entry_owner.casefold() == expected_owner.casefold():
                matched_exact_round = True
        key = (ref[1], ref[2])
        if key in seen:
            continue
        seen.add(key)
        covered.append(
            {
                "event_schema_version": 1,
                "event_id": ref[1],
                "event_version": ref[2],
            }
        )
    if require_exact_round and not matched_exact_round:
        return []
    return covered


def continuation_consumption_coverage_updates(
    task: dict[str, Any],
    approval: dict[str, Any],
    *,
    state: dict[str, Any] | None = None,
    wait_bound: ReviewChurnWaitBound | None = None,
) -> dict[str, Any]:
    """Return archived coverage fields to persist when consuming ``approval``.

    Ensures pre-upgrade receipts validated against a same-second wait persist
    the exact wait binding and provable v1 reopen references they satisfied so
    later coverage readback does not fall back to strict timestamp inequality.
    """
    updates: dict[str, Any] = {}
    if (
        "task_event_version" in approval
        and type(approval.get("task_event_version")) is int
        and approval["task_event_version"] >= 0
    ):
        updates["consumed_task_event_version"] = approval["task_event_version"]

    effective_wait = wait_bound
    if effective_wait is None:
        effective_wait, _ = _resolve_active_review_churn_wait(task, state=state)

    if effective_wait is not None:
        if effective_wait.mode == "no_alt" and not _approval_has_no_alt_binding(approval):
            updates["review_churn_reassigned_at_count"] = effective_wait.no_alt_count
            updates["review_churn_last_reassigned_at"] = effective_wait.no_alt_at
            updates["review_churn_previous_owner"] = effective_wait.no_alt_owner
        if (
            effective_wait.mode == "threshold"
            and effective_wait.escalated_at
            and "review_churn_escalated_at" not in approval
        ):
            updates["review_churn_escalated_at"] = effective_wait.escalated_at

    if "covered_reopen_refs" not in approval:
        task_id = str(task.get("id") or "").strip()
        raw_blocker_refs = approval.get("covered_blocker_refs")
        has_bound_blocker_ref = isinstance(raw_blocker_refs, list) and len(raw_blocker_refs) > 0
        bound_blocker = (
            _find_blocker_by_identity_ref(state, task_id, raw_blocker_refs[0])
            if has_bound_blocker_ref and len(raw_blocker_refs) == 1
            else None
        )
        approval_ver = (
            approval["task_event_version"]
            if "task_event_version" in approval
            and type(approval.get("task_event_version")) is int
            and approval["task_event_version"] >= 0
            else None
        )
        issued_at = str(approval.get("issued_at") or "").strip()
        strict_before_issued = (
            approval_ver is None
            and not _is_valid_sha256_hex(approval.get("blocker_authority_digest"))
        )
        provable_reopens = _continuation_provable_reopen_refs(
            task,
            task_id,
            task_event_version=approval_ver,
            wait_bound=effective_wait,
            bound_blocker=bound_blocker,
            has_bound_blocker_ref=has_bound_blocker_ref,
            issued_at=issued_at,
            strict_before_issued=strict_before_issued,
        )
        # Only persist covered_reopen_refs when non-empty so pure-legacy
        # count-only tasks without v1 reopen history keep legacy coverage.
        if provable_reopens:
            updates["covered_reopen_refs"] = provable_reopens

    return updates


def resolve_continuation_covered_blockers(
    state: dict[str, Any],
    task: dict[str, Any],
    approval: dict[str, Any],
    *,
    now: str,
) -> int:
    """Resolve only open Human/Ops blockers explicitly bound to ``approval``.

    Never batch-closes blockers by matching prose such as ``"review churn"`` or
    by bundling multiple open blockers into a single permit. Legacy approvals
    without ``covered_blocker_refs`` never close multiple unbound blockers and
    may resolve only a single unambiguously provable ``review_churn`` blocker
    whose version/timestamp matches the approval.
    """
    task_id = str(task.get("id") or "").strip()
    if not task_id:
        return 0
    approval_id = str(approval.get("approval_id") or "").strip()
    resolution_ref = f"human_continuation_approval:{approval_id}"
    raw_covered = approval.get("covered_blocker_refs")
    has_covered_refs = isinstance(raw_covered, list)
    if has_covered_refs and len(raw_covered) > 1:
        return 0
    raw_approval_version = approval.get("task_event_version")
    approval_version = raw_approval_version if type(raw_approval_version) is int and raw_approval_version >= 0 else None

    if not has_covered_refs:
        eligible_open, _ = _legacy_open_human_blockers_partition(state, task_id)
        if len(eligible_open) != 1:
            return 0
        blocker = eligible_open[0]
        blocker_ver = blocker.get("event_version")
        if blocker_ver is not None:
            if not (type(blocker_ver) is int and blocker_ver > 0 and approval_version is not None and blocker_ver <= approval_version):
                return 0
        else:
            issued_at = str(approval.get("issued_at") or "").strip()
            created_at = str(blocker.get("created_at") or "").strip()
            if created_at and issued_at and _timestamp_strictly_later(created_at, issued_at):
                return 0
            wait_bound = _approval_review_churn_wait_bound(task, approval)
            if wait_bound is not None and wait_bound.mode == "no_alt":
                if parse_timestamp(created_at) is None or _timestamp_strictly_later(
                    wait_bound.no_alt_at, created_at
                ):
                    return 0
        blocker["status"] = "resolved"
        blocker["resolved_at"] = now
        blocker["resolution_ref"] = resolution_ref
        return 1

    covered_v1: set[tuple[str, int]] = set()
    covered_legacy: set[str] = set()
    for entry in raw_covered:
        if not isinstance(entry, dict):
            continue
        if (
            entry.get("event_schema_version") == 1
            and str(entry.get("event_id") or "").strip()
            and type(entry.get("event_version")) is int
            and entry["event_version"] > 0
        ):
            covered_v1.add((str(entry["event_id"]).strip(), entry["event_version"]))
        elif isinstance(entry.get("legacy_blocker_fingerprint"), str) and entry["legacy_blocker_fingerprint"].strip():
            covered_legacy.add(entry["legacy_blocker_fingerprint"].strip())

    resolved_count = 0
    for blocker in state.get("blockers", []) or []:
        if not _is_continuation_eligible_blocker(task_id, blocker):
            continue
        identity = _blocker_identity_ref(task_id, blocker)
        if identity.get("event_schema_version") == 1:
            matched = (
                (identity["event_id"], identity["event_version"]) in covered_v1
                and (approval_version is None or identity["event_version"] <= approval_version)
            )
        else:
            matched = identity.get("legacy_blocker_fingerprint") in covered_legacy

        if not matched:
            continue
        blocker["status"] = "resolved"
        blocker["resolved_at"] = now
        blocker["resolution_ref"] = resolution_ref
        resolved_count += 1
    return resolved_count


def _preupgrade_consumed_same_round_reopen_refs(
    task: dict[str, Any],
    task_id: str,
    approval: dict[str, Any],
    *,
    wait_bound: ReviewChurnWaitBound | None,
    bound_blocker: dict[str, Any] | None,
    has_bound_blocker_ref: bool,
    issued_at: str,
    consumed_at: Any,
) -> list[tuple[str, int]]:
    """Verify a pre-upgrade consumed receipt against exact same-round v1 reopen evidence.

    Allows same-second pre-upgrade receipts (emitted before task_event_version /
    covered_reopen_refs existed) to keep their round settled after upgrade only
    when every verifiable same-round identity, authority, timing, consumer,
    checkpoint, and unique substantive-reopen-count invariant holds.
    """
    if wait_bound is None or wait_bound.mode not in {"threshold", "no_alt"}:
        return []
    if not _is_valid_sha256_hex(approval.get("blocker_authority_digest")):
        return []
    consumed_at_str = str(consumed_at or "").strip()
    if not consumed_at_str:
        return []
    issued_dt = parse_timestamp(issued_at)
    consumed_dt = parse_timestamp(consumed_at_str)
    if issued_dt is None or consumed_dt is None:
        return []
    if canonical_agent_name(approval.get("consumed_by")) != "Orchestrator":
        return []
    if not str(approval.get("approval_id") or "").strip():
        return []
    if not _continuation_approval_nonce_is_valid(approval.get("nonce")):
        return []
    if wait_bound.mode == "threshold":
        target_count = wait_bound.escalated_count
        bound_at = wait_bound.escalated_at
    else:
        target_count = wait_bound.no_alt_count
        bound_at = wait_bound.no_alt_at
    if target_count <= 0:
        return []
    bound_dt = parse_timestamp(bound_at) if bound_at else None
    if bound_dt is None:
        return []
    if not (bound_dt.astimezone(UTC) <= issued_dt.astimezone(UTC) <= consumed_dt.astimezone(UTC)):
        return []
    if (
        "review_reopen_count" not in approval
        or isinstance(approval.get("review_reopen_count"), bool)
        or _continuation_nonnegative_int(approval.get("review_reopen_count")) != target_count
    ):
        return []
    if _continuation_nonnegative_int(task.get("review_churn_reassigned_at_count")) < target_count:
        return []

    provable = _continuation_provable_reopen_refs(
        task,
        task_id,
        task_event_version=None,
        wait_bound=wait_bound,
        bound_blocker=bound_blocker,
        has_bound_blocker_ref=has_bound_blocker_ref,
        issued_at=issued_at,
        strict_before_issued=False,
    )
    if not provable:
        return []

    ref_to_count: dict[tuple[str, int], int] = {}
    for entry in task.get("review_reopen_history") or []:
        if not isinstance(entry, dict) or not _is_substantive_reopen_entry(entry):
            continue
        ref = _normalized_task_event_ref(task_id, entry)
        if ref is None or ref[2] <= 0:
            continue
        entry_count = _continuation_nonnegative_int(entry.get("count"))
        if entry_count > 0:
            ref_to_count[(ref[1], ref[2])] = entry_count

    matched_refs: list[tuple[str, int]] = []
    seen_counts: set[int] = set()
    for entry in provable:
        key = (entry["event_id"], entry["event_version"])
        entry_count = ref_to_count.get(key)
        if entry_count is None:
            return []
        if entry_count in seen_counts:
            return []
        seen_counts.add(entry_count)
        matched_refs.append(key)
    if target_count not in seen_counts:
        return []
    return matched_refs


class ContinuationDecisionCoverage(NamedTuple):
    covered_reopen_v1_refs: frozenset[tuple[str, int]]
    legacy_reopen_epochs: tuple[tuple[int, int | None, str, str], ...]


def task_continuation_decision_coverage(
    task: dict[str, Any],
    task_id: str,
    *,
    state: dict[str, Any] | None = None,
) -> ContinuationDecisionCoverage:
    covered_reopen_v1_refs: set[tuple[str, int]] = set()
    legacy_reopen_epochs: list[tuple[int, int | None, str, str]] = []
    for approval in task.get("human_continuation_approval_history") or []:
        if not isinstance(approval, dict):
            continue
        if str(approval.get("status") or "").strip().lower() != "consumed":
            continue
        if str(approval.get("task_id") or "").strip() != task_id:
            continue
        if "task_scope" in approval and str(approval.get("task_scope") or "").strip() != task_id:
            continue
        if "scope" in approval:
            scope = approval.get("scope")
            scoped_task_id = scope.get("task_id") if isinstance(scope, dict) else scope
            if str(scoped_task_id or "").strip() != task_id:
                continue
        if canonical_agent_name(approval.get("issued_by")) != "Human/Ops":
            continue
        issued_at = str(approval.get("issued_at") or "").strip()
        if parse_timestamp(issued_at) is None:
            continue
        consumed_at = approval.get("consumed_at")
        if consumed_at:
            if parse_timestamp(str(consumed_at).strip()) is None or _timestamp_strictly_later(issued_at, consumed_at):
                continue
        expires_at = approval.get("expires_at")
        if expires_at:
            if parse_timestamp(str(expires_at).strip()) is None or not _timestamp_strictly_later(expires_at, issued_at):
                continue
            if consumed_at and not _timestamp_strictly_later(expires_at, consumed_at):
                continue
        approval_id = str(approval.get("approval_id") or "").strip()
        if "nonce" in approval:
            raw_nonce = approval.get("nonce")
            if not _continuation_approval_nonce_is_valid(raw_nonce):
                continue
            nonce_str = str(raw_nonce).strip()
            registry = (
                state.get("human_continuation_approval_nonce_registry")
                if isinstance(state, dict)
                else None
            )
            if isinstance(registry, dict) and nonce_str in registry:
                reg_entry = registry[nonce_str]
                if not isinstance(reg_entry, dict):
                    continue
                if str(reg_entry.get("task_id") or "").strip() != task_id:
                    continue
                if approval_id and str(reg_entry.get("approval_id") or "").strip() != approval_id:
                    continue
        issued_ver: int | None = None
        if "task_event_version" in approval:
            raw_issued_ver = approval.get("task_event_version")
            if type(raw_issued_ver) is not int or raw_issued_ver < 0:
                continue
            if "consumed_task_event_version" in approval:
                consumed_ver = approval.get("consumed_task_event_version")
                if type(consumed_ver) is not int or consumed_ver < 0 or consumed_ver != raw_issued_ver:
                    continue
            current_ver = task.get("task_event_version")
            if type(current_ver) is int and current_ver >= 0 and raw_issued_ver > current_ver:
                continue
            issued_ver = raw_issued_ver
        raw_blocker_refs = approval.get("covered_blocker_refs")
        has_bound_blocker_ref = isinstance(raw_blocker_refs, list) and len(raw_blocker_refs) > 0
        if isinstance(raw_blocker_refs, list) and len(raw_blocker_refs) > 1:
            continue
        bound_blocker = (
            _find_blocker_by_identity_ref(state, task_id, raw_blocker_refs[0])
            if has_bound_blocker_ref and len(raw_blocker_refs) == 1
            else None
        )
        raw_approval_esc = approval.get("review_churn_escalated_at_count")
        approval_esc_count = (
            _continuation_nonnegative_int(raw_approval_esc)
            if not isinstance(raw_approval_esc, bool)
            else 0
        )
        task_esc_count = _continuation_nonnegative_int(task.get("review_churn_escalated_at_count"))
        can_borrow_task_escalated_at = (
            task_esc_count == approval_esc_count
            if approval_esc_count > 0
            else (task_esc_count == 0)
        )
        escalated_at = str(
            approval.get("review_churn_escalated_at")
            or (task.get("review_churn_escalated_at") if can_borrow_task_escalated_at else "")
            or ""
        ).strip()
        wait_bound = _approval_review_churn_wait_bound(
            task, approval, has_bound_blocker_ref=has_bound_blocker_ref
        )
        if "covered_reopen_refs" in approval:
            raw_reopens = approval.get("covered_reopen_refs")
            if not isinstance(raw_reopens, list):
                continue
            provable_reopens = {
                (entry["event_id"], entry["event_version"])
                for entry in _continuation_provable_reopen_refs(
                    task,
                    task_id,
                    task_event_version=issued_ver,
                    wait_bound=wait_bound,
                    bound_blocker=bound_blocker,
                    has_bound_blocker_ref=has_bound_blocker_ref,
                    issued_at=issued_at,
                    strict_before_issued=(
                        issued_ver is None
                        and not _is_valid_sha256_hex(approval.get("blocker_authority_digest"))
                    ),
                )
            }
            for entry in raw_reopens:
                if not isinstance(entry, dict):
                    continue
                ev_id = str(entry.get("event_id") or "").strip()
                ev_ver = entry.get("event_version")
                if entry.get("event_schema_version") != 1 or not ev_id or type(ev_ver) is not int or ev_ver <= 0:
                    continue
                if issued_ver is not None and ev_ver > issued_ver:
                    continue
                if (ev_id, ev_ver) not in provable_reopens:
                    continue
                covered_reopen_v1_refs.add((ev_id, ev_ver))
        else:
            if has_bound_blocker_ref and (
                not isinstance(bound_blocker, dict)
                or str(bound_blocker.get("kind") or "").strip().casefold() != "review_churn"
            ):
                continue
            if issued_ver is None:
                for ev_ref in _preupgrade_consumed_same_round_reopen_refs(
                    task,
                    task_id,
                    approval,
                    wait_bound=wait_bound,
                    bound_blocker=bound_blocker,
                    has_bound_blocker_ref=has_bound_blocker_ref,
                    issued_at=issued_at,
                    consumed_at=consumed_at,
                ):
                    covered_reopen_v1_refs.add(ev_ref)
            if wait_bound is not None and wait_bound.mode == "no_alt":
                legacy_reopen_epochs.append(
                    (wait_bound.no_alt_count, issued_ver, issued_at, wait_bound.no_alt_at)
                )
            else:
                raw_esc = _continuation_nonnegative_int(approval.get("review_churn_escalated_at_count"))
                escalated_count = (
                    raw_esc
                    if raw_esc > 0
                    else _continuation_nonnegative_int(approval.get("review_reopen_count"))
                )
                legacy_reopen_epochs.append((escalated_count, issued_ver, issued_at, escalated_at))
    return ContinuationDecisionCoverage(
        covered_reopen_v1_refs=frozenset(covered_reopen_v1_refs),
        legacy_reopen_epochs=tuple(legacy_reopen_epochs),
    )


def continuation_decision_covers_event(
    coverage: ContinuationDecisionCoverage,
    *,
    event_kind: str,
    event_id: str = "",
    event_version: int = 0,
    is_churn_reopen: bool = False,
    reopen_count: int = 0,
    event_at: str = "",
) -> bool:
    if event_kind != "reopen" or not is_churn_reopen:
        return False
    if event_version > 0 and event_id and (event_id, event_version) in coverage.covered_reopen_v1_refs:
        return True
    for escalated_count, issued_ver, issued_at, escalated_at in coverage.legacy_reopen_epochs:
        if escalated_count <= 0 or reopen_count <= 0 or reopen_count > escalated_count:
            continue
        if escalated_at and (
            parse_timestamp(event_at) is None or _timestamp_strictly_later(event_at, escalated_at)
        ):
            continue
        if issued_ver is not None and event_version > 0:
            if event_version <= issued_ver and not _timestamp_strictly_later(event_at, issued_at):
                return True
        elif _timestamp_strictly_later(issued_at, event_at):
            return True
    return False


def _waiting_for_is_non_worker(waiting_for: str) -> bool:
    if not waiting_for:
        return False
    canonical_wait = canonical_agent_name(waiting_for)
    known_names = set(KNOWN_AGENTS) | registered_agent_names()
    return (
        canonical_wait in NON_WORKER_ACTORS
        or waiting_for.casefold() in {"human/ops", "human", "ops"}
        or canonical_wait not in known_names
    )


def _blocker_is_ordinary_worker_blocker(
    blocker: Any,
    *,
    allow_dependency_kind: bool = False,
) -> bool:
    """Return True only for an open blocker waiting on a registered worker without independent gates."""
    if not isinstance(blocker, dict):
        return False
    if str(blocker.get("status") or "").strip().lower() == "resolved":
        return False
    if task_unresolved_human_or_independent_gate_reason(blocker):
        return False
    kind = str(blocker.get("kind") or "").strip().casefold()
    if kind and not (allow_dependency_kind and kind == "dependency"):
        return False
    blocker_wait = str(blocker.get("waiting_for") or "").strip()
    return bool(blocker_wait) and not _waiting_for_is_non_worker(blocker_wait)


def waiting_for_is_historical_resolved_pointer(
    task: dict[str, Any] | None,
    state: dict[str, Any] | None,
    *,
    ignore_designated_review_handoff_for: str | None = None,
    logs: list[dict[str, Any]] | None = None,
) -> bool:
    """Return True only when ``task['waiting_for']`` is strictly a stale historical pointer.

    Requires readable board state, a non-blocked active review lifecycle status,
    zero active gates/continuation approvals/open blockers/pending non-worker
    handoffs, and at least one matching resolved blocker record for the task.
    """
    if not isinstance(task, dict) or not isinstance(state, dict):
        return False
    task_status = str(task.get("status") or "").strip().lower()
    if task_status not in {"in_progress", "review", "review_approved"}:
        return False
    waiting_for = str(task.get("waiting_for") or "").strip()
    task_id = str(task.get("id") or "").strip()
    if not waiting_for or not task_id:
        return False
    if task_unresolved_human_or_independent_gate_reason(task):
        return False
    if task.get("human_continuation_approval") is not None:
        return False

    canonical_wait = canonical_agent_name(waiting_for)
    folded_wait = waiting_for.casefold()
    has_matching_resolved_blocker = False
    for blocker in state.get("blockers") or []:
        if not isinstance(blocker, dict) or str(blocker.get("task_id") or "").strip() != task_id:
            continue
        if str(blocker.get("status") or "").strip().lower() != "resolved":
            return False
        blocker_wait = str(blocker.get("waiting_for") or "").strip()
        if not blocker_wait:
            if str(blocker.get("resolved_at") or "").strip():
                has_matching_resolved_blocker = True
        elif (
            canonical_agent_name(blocker_wait) == canonical_wait
            or blocker_wait.casefold() == folded_wait
        ):
            has_matching_resolved_blocker = True
    if not has_matching_resolved_blocker:
        return False

    resolved_logs = logs
    for handoff in state.get("handoffs") or []:
        if not isinstance(handoff, dict) or str(handoff.get("task_id") or "").strip() != task_id:
            continue
        if str(handoff.get("status") or "").strip().lower() in {"done", HANDOFF_SUPERSEDED}:
            continue
        if _handoff_is_review_finalize_handoff(task, handoff, state=state, logs=resolved_logs):
            continue
        if ignore_designated_review_handoff_for:
            if resolved_logs is None and _needs_legacy_review_handoff_logs(
                task, handoff, acting_reviewer=ignore_designated_review_handoff_for
            ):
                resolved_logs = _load_logs_fail_closed()
            if _handoff_is_designated_reviewer_submission_handoff(
                task,
                handoff,
                acting_reviewer=ignore_designated_review_handoff_for,
                state=state,
                logs=resolved_logs,
            ):
                continue
        target = canonical_agent_name(handoff.get("to"))
        if target in NON_WORKER_ACTORS:
            return False
    return True


_REVIEW_HANDOFF_STAMP_FIELDS = ("handoff_kind", "submission_sha", "pr_number")
_LEGACY_REVIEW_SUBMISSION_MATCH_FIELDS = (
    "pr_number",
    "pr_url",
    "branch",
    "base_branch",
    "remote_sha",
    "source_base",
    "source_head",
    "source_authors",
    "submitted_by",
)


def _load_logs_fail_closed() -> list[dict[str, Any]]:
    try:
        return load_logs(strict=True, include_archives=True)
    except (OSError, UnicodeDecodeError, ValueError, EOFError):
        return []


def _needs_legacy_review_handoff_logs(
    task: dict[str, Any],
    handoff: dict[str, Any],
    *,
    acting_reviewer: str | None,
) -> bool:
    if not acting_reviewer:
        return False
    if str(task.get("status") or "").strip().lower() != "review":
        return False
    if any(field in handoff for field in _REVIEW_HANDOFF_STAMP_FIELDS):
        return False
    return canonical_agent_name(handoff.get("to")) == canonical_agent_name(acting_reviewer)


def _handoff_has_legacy_review_provenance(
    task: dict[str, Any],
    handoff: dict[str, Any],
    *,
    handoffs: list[Any] | None,
    logs: list[dict[str, Any]] | None = None,
    finalize: bool = False,
) -> bool:
    """Bind an unstamped review/finalize delivery to its candidate and unique native writer event."""
    if not isinstance(handoffs, list):
        return False
    if any(field in handoff for field in _REVIEW_HANDOFF_STAMP_FIELDS):
        return False
    created_at = handoff.get("created_at")
    if not isinstance(created_at, str) or not created_at.strip():
        return False
    if not isinstance(handoff.get("message"), str):
        return False
    submission = task.get("review_submission")
    if isinstance(submission, dict):
        raw_branch = submission.get("branch")
        raw_base = submission.get("base_branch")
        if not isinstance(raw_branch, str) or not raw_branch.strip():
            return False
        if not isinstance(raw_base, str) or not raw_base.strip():
            return False
    task_id = str(task.get("id") or "").strip()
    if not task_id:
        return False
    effective_logs = logs if logs is not None else _load_logs_fail_closed()
    sent = _matching_review_handoff_events(task, handoff, effective_logs, finalize=finalize, handoffs=handoffs)
    if len(sent) != 1:
        return False
    identity = ("task_id", "from", "to", "created_at", "message")
    if finalize:
        # Equal-second restores can have equal delivery fields but different
        # completion receipts. The chain matcher proves their transaction order.
        identity += ("status", "resolved_at")
    alike = sum(
        isinstance(other, dict)
        and all(other.get(field) == handoff.get(field) for field in identity)
        for other in handoffs
    )
    if alike != 1:
        return False
    if submission is None:
        # A proven native re_review request before any verified publication is
        # not an independent sign-off. It conveys no candidate/approval at all.
        return sent == [{}]
    if not isinstance(submission, dict):
        return False
    for field in _LEGACY_REVIEW_SUBMISSION_MATCH_FIELDS:
        if sent[0].get(field) != submission.get(field):
            return False
    for field in ("pr_number", "pr_url", "branch"):
        if task.get(field) != submission.get(field):
            return False
    return True


def _handoff_is_designated_reviewer_submission_handoff(
    task: dict[str, Any] | None,
    handoff: Any,
    *,
    acting_reviewer: str | None = None,
    state: dict[str, Any] | None = None,
    logs: list[dict[str, Any]] | None = None,
) -> bool:
    """Return True only for the active review-submission handoff to the task's assigned reviewer."""
    if not isinstance(task, dict) or not isinstance(handoff, dict):
        return False
    if str(task.get("status") or "").strip().lower() != "review":
        return False
    task_id = str(task.get("id") or "").strip()
    if not task_id or str(handoff.get("task_id") or "").strip() != task_id:
        return False
    if str(handoff.get("status") or "").strip().lower() != "pending":
        return False
    reviewer = canonical_agent_name(task.get("reviewer"))
    if not reviewer:
        return False
    if acting_reviewer is not None and canonical_agent_name(acting_reviewer) != reviewer:
        return False
    if canonical_agent_name(handoff.get("to")) != reviewer:
        return False
    submission = task.get("review_submission")
    if submission is not None and not isinstance(submission, dict):
        return False
    submitted_sha = str((submission or {}).get("remote_sha") or "").strip()
    pr_number = (submission or {}).get("pr_number")
    if submission is not None and (
        not re.fullmatch(r"[0-9a-fA-F]{40}|[0-9a-fA-F]{64}", submitted_sha)
        or isinstance(pr_number, bool)
        or not isinstance(pr_number, int)
        or pr_number <= 0
    ):
        return False
    owner = canonical_agent_name(task.get("owner"))
    submitted_by = canonical_agent_name((submission or {}).get("submitted_by"))
    allowed_senders = {agent for agent in (owner, submitted_by) if agent}
    handoff_from = canonical_agent_name(handoff.get("from"))
    if not handoff_from or handoff_from not in allowed_senders or handoff_from == reviewer:
        return False
    if (
        handoff.get("event_id")
        or handoff.get("event_version") is not None
        or handoff.get("event_schema_version") is not None
        or bool(handoff.get("reason"))
        or handoff.get("superseded_by_assignment")
        or task_unresolved_human_or_independent_gate_reason(handoff)
    ):
        return False
    if any(field in handoff for field in _REVIEW_HANDOFF_STAMP_FIELDS):
        handoff_pr = handoff.get("pr_number")
        return (
            submission is not None
            and handoff.get("handoff_kind") == "review_submission"
            and str(handoff.get("submission_sha") or "").strip() == submitted_sha
            and not isinstance(handoff_pr, bool)
            and handoff_pr == pr_number
        )
    return _handoff_has_legacy_review_provenance(
        task,
        handoff,
        handoffs=(state.get("handoffs") if isinstance(state, dict) else None),
        logs=logs,
    )


def _designated_reviewer_submission_handoffs(
    task: dict[str, Any],
    state: dict[str, Any],
    *,
    acting_reviewer: str,
    logs: list[dict[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    resolved_logs = logs
    matches: list[dict[str, Any]] = []
    for handoff in state.get("handoffs") or []:
        if not isinstance(handoff, dict):
            continue
        if resolved_logs is None and _needs_legacy_review_handoff_logs(
            task, handoff, acting_reviewer=acting_reviewer
        ):
            resolved_logs = _load_logs_fail_closed()
        if _handoff_is_designated_reviewer_submission_handoff(
            task,
            handoff,
            acting_reviewer=acting_reviewer,
            state=state,
            logs=resolved_logs,
        ):
            matches.append(handoff)
    return matches


def _review_submission_handoff_provenance(task: dict[str, Any]) -> dict[str, Any]:
    submission = task.get("review_submission")
    if not isinstance(submission, dict):
        return {}
    submitted_sha = str(submission.get("remote_sha") or "").strip()
    pr_number = submission.get("pr_number")
    if (
        not re.fullmatch(r"[0-9a-fA-F]{40}|[0-9a-fA-F]{64}", submitted_sha)
        or isinstance(pr_number, bool)
        or not isinstance(pr_number, int)
        or pr_number <= 0
    ):
        return {}
    return {
        "handoff_kind": "review_submission",
        "submission_sha": submitted_sha,
        "pr_number": pr_number,
    }


def _handoff_is_review_finalize_handoff(
    task: dict[str, Any], handoff: Any, *, require_active_approval: bool = True,
    state: dict[str, Any] | None = None, logs: list[dict[str, Any]] | None = None,
) -> bool:
    """The independent approval's exact-candidate return to its owner, not another wait.

    Transitions may settle that same delivery after changing lifecycle status;
    this does not grant execution or release any other obligation.
    """
    if not isinstance(handoff, dict):
        return False
    if require_active_approval and task.get("status") != "review_approved":
        return False
    submission = task.get("review_submission")
    if not isinstance(submission, dict):
        return False
    head = task.get("approved_head") if require_active_approval else task.get("last_approved_head")
    reviewer = canonical_agent_name(task.get("reviewer"))
    owner = canonical_agent_name(task.get("owner"))
    pr_number = submission.get("pr_number")
    valid_approval = bool(
        head and re.fullmatch(r"[0-9a-fA-F]{40}|[0-9a-fA-F]{64}", str(head))
        and head == task.get("last_approved_head") == submission.get("remote_sha") == submission.get("source_head")
        and isinstance(pr_number, int) and not isinstance(pr_number, bool) and pr_number > 0
        and all(isinstance(submission.get(key), str) and submission[key].strip()
                for key in ("branch", "base_branch", "pr_url", "source_base", "submitted_by"))
        and submission.get("source_authors")
        and reviewer and reviewer != owner
        and reviewer == canonical_agent_name(task.get("last_approved_by"))
        and handoff.get("task_id") == task.get("id")
        and handoff.get("status") == "pending"
        and canonical_agent_name(handoff.get("from")) == reviewer
        and canonical_agent_name(handoff.get("to")) == owner
        and not handoff.get("reason") and not handoff.get("event_id")
        and not handoff.get("superseded_by_assignment")
        and handoff.get("event_version") is None and handoff.get("event_schema_version") is None
        and not task_unresolved_human_or_independent_gate_reason(handoff)
        and all(task.get(key) == submission.get(key) for key in ("branch", "pr_number", "pr_url"))
    )
    if not valid_approval:
        return False
    if any(field in handoff for field in (*_REVIEW_HANDOFF_STAMP_FIELDS, "review_candidate")):
        return (
            handoff.get("handoff_kind") == "review_finalize"
            and handoff.get("review_candidate") == {
                key: submission.get(key) for key in _LEGACY_REVIEW_SUBMISSION_MATCH_FIELDS
            }
        )
    # Older native approvals returned an unstamped delivery. Prove the exact
    # verified candidate, roles at approval and unique writer event; absence of
    # stamps (or today's owner/reviewer seats) alone conveys no authority.
    return _handoff_has_legacy_review_provenance(
        task, handoff, handoffs=state.get("handoffs") if isinstance(state, dict) else None,
        logs=logs, finalize=True,
    )


def task_unresolved_board_obligation_reason(
    task: dict[str, Any] | None,
    *,
    state: dict[str, Any] | None = None,
    allow_worker_blockers: bool = False,
    allow_dependency_blockers: bool = False,
    ignore_designated_review_handoff_for: str | None = None,
    logs: list[dict[str, Any]] | None = None,
) -> str | None:
    """Return why a task carries an unresolved gate, continuation, blocker, wait, or handoff.

    Shared by the task-review-gate hold check and mutating lifecycle commands
    so no transition clears or bypasses an independent obligation before the
    authorized actor resolves it.
    """
    if not isinstance(task, dict):
        return None
    task_status = str(task.get("status") or "").strip().lower()
    if task_status in {"done", "archived", "cancelled"}:
        return None
    static_gate = task_unresolved_human_or_independent_gate_reason(task)
    if static_gate:
        return static_gate
    if task.get("human_continuation_approval") is not None:
        return "pending human continuation approval"
    task_id = str(task.get("id") or "").strip()
    has_open_ordinary_worker_blocker = False
    resolved_logs = logs
    if isinstance(state, dict) and task_id:
        for blocker in state.get("blockers") or []:
            if not isinstance(blocker, dict) or str(blocker.get("task_id") or "").strip() != task_id:
                continue
            if str(blocker.get("status") or "").strip().lower() == "resolved":
                continue
            if allow_worker_blockers and _blocker_is_ordinary_worker_blocker(
                blocker, allow_dependency_kind=allow_dependency_blockers
            ):
                has_open_ordinary_worker_blocker = True
                continue
            return f"open blocker waiting for {blocker.get('waiting_for') or 'decision'}"
        for handoff in state.get("handoffs") or []:
            if not isinstance(handoff, dict) or str(handoff.get("task_id") or "").strip() != task_id:
                continue
            if str(handoff.get("status") or "").strip().lower() in {"done", HANDOFF_SUPERSEDED}:
                continue
            if _handoff_is_review_finalize_handoff(task, handoff, state=state, logs=resolved_logs):
                continue
            if ignore_designated_review_handoff_for:
                if resolved_logs is None and _needs_legacy_review_handoff_logs(
                    task, handoff, acting_reviewer=ignore_designated_review_handoff_for
                ):
                    resolved_logs = _load_logs_fail_closed()
                if _handoff_is_designated_reviewer_submission_handoff(
                    task,
                    handoff,
                    acting_reviewer=ignore_designated_review_handoff_for,
                    state=state,
                    logs=resolved_logs,
                ):
                    continue
            target = canonical_agent_name(handoff.get("to"))
            if target in NON_WORKER_ACTORS:
                return f"pending handoff to {target}"
    waiting_for = str(task.get("waiting_for") or "").strip()
    if waiting_for and _waiting_for_is_non_worker(waiting_for):
        if not waiting_for_is_historical_resolved_pointer(
            task,
            state,
            ignore_designated_review_handoff_for=ignore_designated_review_handoff_for,
            logs=resolved_logs,
        ):
            return f"waiting for {canonical_agent_name(waiting_for) or waiting_for}"
    if task_status == "blocked":
        if not allow_worker_blockers:
            return f"task is currently blocked (waiting for {waiting_for or 'unspecified'})"
        if not waiting_for and not has_open_ordinary_worker_blocker:
            return "task is currently blocked (waiting for unspecified)"
    return None


def task_review_gate_obligation_hold_reason(
    task: dict[str, Any] | None,
    *,
    state: dict[str, Any] | None = None,
    ignore_designated_review_handoff_for: str | None = None,
    logs: list[dict[str, Any]] | None = None,
) -> str | None:
    """Return why a task-review-gate must remain held (never success) despite approved_head."""
    if not isinstance(task, dict):
        return None
    task_status = str(task.get("status") or "").strip().lower()
    if task_status in {"done", "archived", "cancelled"}:
        return None
    board_hold = task_unresolved_board_obligation_reason(
        task,
        state=state,
        ignore_designated_review_handoff_for=ignore_designated_review_handoff_for,
        logs=logs,
    )
    if board_hold:
        return board_hold
    return task_undecided_decision_reason(
        task,
        state=state,
        include_unsettled_decision_event=True,
    )


ACCEPTANCE_TIERS = frozenset({"tier0", "tier1", "tier2"})
NON_PRODUCTION_ACCEPTANCE_TIERS = frozenset({"tier0", "tier1"})
NON_WAIVABLE_HARD_GATES = (
    "credentials_gate",
    "credential_gate",
    "production_gate",
)


def task_acceptance_tier(task: dict[str, Any]) -> str:
    """Return the normalized acceptance tier for a task, failing closed to tier2."""
    if not isinstance(task, dict):
        return "tier2"
    raw = str(task.get("acceptance_tier") or "").strip().lower()
    return raw if raw in ACCEPTANCE_TIERS else "tier2"


def task_has_valid_automated_verification(task: dict[str, Any]) -> bool:
    """Return True when a task records complete non-production automated verification."""
    if not isinstance(task, dict):
        return False
    record = task.get("automated_verification")
    if not isinstance(record, dict):
        return False
    if str(record.get("status") or "").strip().lower() != "passed":
        return False
    for field in ("evidence_ref", "verified_at", "verified_by"):
        value = record.get(field)
        if not isinstance(value, str) or not value.strip():
            return False
    tier = record.get("tier")
    if tier is not None and str(tier).strip().lower() not in NON_PRODUCTION_ACCEPTANCE_TIERS:
        return False
    return True


def task_unresolved_human_or_independent_gate_reason(task: dict[str, Any]) -> str | None:
    """Return why a task carries an unresolved human or independent gate blocking submission."""
    if not isinstance(task, dict):
        return None
    for hard_gate_field in NON_WAIVABLE_HARD_GATES:
        if task.get(hard_gate_field):
            return f"task carries an unresolved independent {hard_gate_field}"
    automated_non_prod_cleared = (
        task_acceptance_tier(task) in NON_PRODUCTION_ACCEPTANCE_TIERS
        and task_has_valid_automated_verification(task)
    )
    if automated_non_prod_cleared:
        return None
    task_class = str(task.get("task_class") or "").strip().lower()
    if task_class == "human_gate" or bool(task.get("non_dispatchable")):
        return "task carries an unresolved human gate (human or non-dispatchable gate)"
    if task.get("requires_human_approval") is True or task.get("human_required_roles"):
        return "task carries an unresolved human approval gate"
    for gate_field in (
        "deployment_gate",
        "external_data_gate",
        "human_gate",
    ):
        if task.get(gate_field):
            return f"task carries an unresolved independent {gate_field}"
    gate_status = str(task.get("gate_status") or "").strip().casefold()
    if gate_status.startswith("pending_human"):
        return f"task carries an unresolved human gate status ({gate_status})"
    return None


def resolve_immutable_merged_task_sha(task: dict[str, Any]) -> str | None:
    """Resolve and verify the immutable source SHA for a merged review submission."""
    submission = task.get("review_submission")
    if not isinstance(submission, dict) or not submission.get("merged_at") or not submission.get("merge_commit"):
        return None
    submitted_sha = str(submission.get("remote_sha") or "").strip()
    merge_commit = str(submission.get("merge_commit") or "").strip()
    if not submitted_sha or not merge_commit:
        return None
    config = status_runtime_config()
    repository_id = task_repository_id(config, task) or "pantheon"
    repo_root = repository_local_path(config, repository_id) or ROOT
    target_branch = delivery_merge_target_branch(config, repository_id)
    target_ref = f"origin/{target_branch}"
    if not git_command_succeeds(["rev-parse", "--verify", target_ref], cwd=repo_root):
        target_ref = target_branch
    if (
        git_command_succeeds(["cat-file", "-e", f"{submitted_sha}^{{commit}}"], cwd=repo_root)
        and git_command_succeeds(["cat-file", "-e", f"{merge_commit}^{{commit}}"], cwd=repo_root)
        and git_command_succeeds(["merge-base", "--is-ancestor", submitted_sha, merge_commit], cwd=repo_root)
        and git_command_succeeds(["merge-base", "--is-ancestor", merge_commit, target_ref], cwd=repo_root)
    ):
        return submitted_sha
    return None


def format_display_timestamp(value: Any) -> str:
    parsed = parse_timestamp(value)
    if parsed is None:
        return "-" if value is None or value == "" else str(value)
    return parsed.astimezone(DISPLAY_TIMEZONE).strftime("%Y-%m-%d %H:%M:%S")


def localize_embedded_timestamps(text: Any) -> str:
    if text is None:
        return "-"
    rendered = str(text)
    if not rendered:
        return "-"
    return ISO_TIMESTAMP_RE.sub(lambda match: format_display_timestamp(match.group(0)), rendered)


def canonical_agent_name(name: str | None) -> str:
    if name is None:
        return ""
    trimmed = str(name).strip()
    if not trimmed:
        return ""
    lowered = trimmed.lower()
    # Case-fold against the declared fleet as well as the in-process table, so a
    # config.local.json worker such as `codex5` resolves to its declared
    # spelling `Codex5` instead of being treated as a new name.
    canonical_by_lower = {agent.lower(): agent for agent in KNOWN_AGENTS}
    canonical_by_lower.update({name.lower(): name for name in registered_agent_names()})
    if lowered in canonical_by_lower:
        return canonical_by_lower[lowered]
    alias_target = AGENT_ALIASES.get(lowered)
    if alias_target:
        return alias_target
    return trimmed


def active_agent_name(name: str | None) -> str:
    canonical = canonical_agent_name(name)
    replacement = RETIRED_AGENT_REPLACEMENTS.get(canonical.lower())
    return replacement or canonical


# ---------------------------------------------------------------------------
# Actor reference validation
#
# Every actor-shaped field (task owner/reviewer/waiting_for, blocker
# owner/waiting_for, handoff from/to, AI_NAME) must hold an *agent name*, never
# free prose and never a task id. Before this guard existed, ensure_agent()
# happily invented a roster entry for whatever string it was handed, so a
# worker that passed a blocker sentence where an agent name was expected
# permanently fabricated a synthetic fleet agent in ai-status.json.
#
# Two different strictness levels are needed:
#   * CLI input  -> reject loudly, before any durable state is mutated.
#   * durable state already on disk -> tolerate, so a single bad record cannot
#     brick every ai_status command (the 2026-07-20 fleet-wide stall).
# ---------------------------------------------------------------------------

ACTOR_REFERENCE_MAX_LENGTH = 40
# One or two `/`-separated segments of letters/digits/`_`/`-`, each starting
# with a letter. Matches Claude2, Antigravity7, CodexCoordinator, Human/Ops.
_ACTOR_SEGMENT = r"[A-Za-z][A-Za-z0-9_-]*"
ACTOR_REFERENCE_RE = re.compile(rf"^{_ACTOR_SEGMENT}(?:/{_ACTOR_SEGMENT})?$")
# Upper-case, >=3 dash-separated segments: ODP-P10-FLEET-CONFLICT-REAUDIT-001.
TASK_ID_LIKE_RE = re.compile(r"^[A-Z][A-Z0-9]*(?:-[A-Z0-9]+){2,}$")

# Names registered during this process because they already appear in durable
# state but are not declared anywhere. Kept out of the durable roster so a
# corrupt record cannot grow new synthetic fleet agents on every sync.
QUARANTINED_AGENTS: set[str] = set()


def actor_reference_problem(name: str | None) -> str | None:
    """Return why `name` is unusable as an actor reference, else None.

    `name` is expected to be already canonicalized (aliases resolved), so
    alias spellings such as "human ops" or "codex (3)" never reach here.
    """
    if name is None:
        return "actor reference is missing"
    raw = str(name)
    trimmed = raw.strip()
    if not trimmed:
        return "actor reference is empty"
    if len(trimmed) > ACTOR_REFERENCE_MAX_LENGTH:
        return (
            f"actor reference is {len(trimmed)} characters "
            f"(max {ACTOR_REFERENCE_MAX_LENGTH}); this looks like prose, not an agent name"
        )
    if any(char in trimmed for char in "\n\r\t"):
        return "actor reference contains control characters"
    if TASK_ID_LIKE_RE.match(trimmed):
        return "actor reference looks like a task id, not an agent name"
    if not ACTOR_REFERENCE_RE.match(trimmed):
        return (
            "actor reference must be an agent name such as 'Claude2' or 'Human/Ops' "
            "(letters, digits, '_', '-', at most one '/')"
        )
    return None


def configured_config_path_env() -> str:
    """The explicitly configured orchestrator config path, under either name.

    The orchestrator was ported from a project called Pantheon and its
    environment contract still carries that prefix. Processes are running with
    the old name set right now, so both are read until nothing started under it
    can still be alive.
    """
    return str(
        os.environ.get(orchestrator_common.CONFIG_PATH_ENV_VAR)
        or os.environ.get(orchestrator_common.LEGACY_CONFIG_PATH_ENV_VAR)
        or ""
    ).strip()


def local_config_overlay_paths() -> list[Path]:
    """Legacy local overlays for interactive commands without an explicit config."""
    if configured_config_path_env():
        return []
    config_file = active_config_file()
    paths: list[Path] = []
    if config_file.name == "config.json":
        paths.append(config_file.with_name("config.local.json"))
    if STATUS_ROOT_CONFIG_LOCAL_FILE not in paths:
        paths.append(STATUS_ROOT_CONFIG_LOCAL_FILE)
    return [path for path in paths if path.exists()]


def active_config_file() -> Path:
    """Resolve Supervisor's config after startup has published its CLI choice."""
    configured = configured_config_path_env()
    path = Path(os.path.expanduser(configured)) if configured else CONFIG_FILE
    return path if path.is_absolute() else STATUS_ROOT / path


def _config_fingerprint() -> tuple[Any, ...]:
    fingerprint: list[Any] = []
    config_file = active_config_file()
    for path in (config_file, *local_config_overlay_paths()):
        try:
            stat = path.stat()
        except OSError:
            fingerprint.append((str(path), None))
        else:
            fingerprint.append((str(path), stat.st_mtime_ns, stat.st_size))
    return tuple(fingerprint)


_MERGED_CONFIG_CACHE: dict[str, Any] = {}


def merged_orchestrator_config() -> dict[str, Any]:
    """The config as the live Supervisor sees it.

    Dispatchability is decided by `common.load_config()`, which deep-merges
    `.orchestrator/config.json` with legacy local overlays only when no explicit
    runtime config was selected. `PANTHEON_CONFIG_PATH` is the Supervisor's
    authoritative, self-contained config and therefore disables every overlay.

    Cached against the config files' mtime/size, because actor validation is on
    the hot path of every command.
    """
    fingerprint = _config_fingerprint()
    if _MERGED_CONFIG_CACHE.get("fingerprint") == fingerprint:
        return _MERGED_CONFIG_CACHE["payload"]

    payload = orchestrator_common.load_config(
        active_config_file(),
        overlay_paths=tuple(local_config_overlay_paths()),
    )
    payload = orchestrator_common.anchor_config_paths(payload, STATUS_ROOT)

    _MERGED_CONFIG_CACHE["fingerprint"] = fingerprint
    _MERGED_CONFIG_CACHE["payload"] = payload
    return payload


def extra_actor_names() -> set[str]:
    """Actor names registered out-of-band through AI_STATUS_EXTRA_AGENTS."""
    return {
        name
        for name in (raw.strip() for raw in parse_csv_env("AI_STATUS_EXTRA_AGENTS"))
        if name and actor_reference_problem(name) is None
    }


def is_dispatch_slot_config(agent: dict[str, Any] | None) -> bool:
    """Return whether an agent entry represents a physical dispatch slot."""
    return bool(
        isinstance(agent, dict)
        and (
            str(agent.get("dispatch_slot_for") or "").strip()
            or str(agent.get("dispatch_slot_for_pool") or "").strip()
        )
    )


def resolve_dispatch_slot_info(name: str | None) -> tuple[bool, str | None, str | None]:
    """Return (is_slot, dispatch_slot_for, dispatch_slot_for_pool) if name matches a dispatch slot."""
    if not name:
        return False, None, None
    raw = str(name).strip()
    agents = merged_orchestrator_config().get("agents")
    if not isinstance(agents, dict):
        return False, None, None
    raw_casefold = raw.casefold()
    raw_normalized = orchestrator_common.normalize_agent_id(raw) if hasattr(orchestrator_common, "normalize_agent_id") else re.sub(r"[^a-z0-9]+", "_", raw.lower()).strip("_")
    for agent_id, agent in agents.items():
        if not isinstance(agent, dict) or not is_dispatch_slot_config(agent):
            continue
        slot_id = str(agent.get("slot_id") or agent_id or "").strip()
        norm_agent_id = orchestrator_common.normalize_agent_id(agent_id) if hasattr(orchestrator_common, "normalize_agent_id") else re.sub(r"[^a-z0-9]+", "_", str(agent_id).lower()).strip("_")
        norm_slot_id = orchestrator_common.normalize_agent_id(slot_id) if hasattr(orchestrator_common, "normalize_agent_id") else re.sub(r"[^a-z0-9]+", "_", slot_id.lower()).strip("_")
        candidate_names = {
            str(agent_id).casefold(),
            norm_agent_id,
            slot_id.casefold(),
            norm_slot_id,
        } - {""}
        if raw_casefold in candidate_names or (raw_normalized and raw_normalized in candidate_names):
            target_agent = str(agent.get("dispatch_slot_for") or "").strip() or None
            target_pool = str(agent.get("dispatch_slot_for_pool") or agent.get("account_pool") or "").strip() or None
            return True, target_agent, target_pool
    return False, None, None


def configured_agent_names() -> set[str]:
    """Worker names the live Supervisor can dispatch.

    Reads the merged config (see `merged_orchestrator_config`), so the workers
    declared only in the gitignored `config.local.json` overlay — Codex3 through
    Codex9 on this fleet — count as declared exactly as they do for dispatch.
    Names are taken as declared and are deliberately not passed through
    `canonical_agent_name`: this function is what teaches that function how the
    fleet spells itself. Physical dispatch slots are capacity resources, not
    assignable actors, and are excluded here.
    """
    names: set[str] = set()
    agents = merged_orchestrator_config().get("agents")
    if isinstance(agents, dict):
        for agent_id, agent in agents.items():
            entry = agent if isinstance(agent, dict) else {}
            if is_dispatch_slot_config(entry):
                continue
            declared = str(entry.get("display_name") or agent_id or "").strip()
            if declared and actor_reference_problem(declared) is None:
                names.add(declared)
    return names


def registered_agent_names() -> set[str]:
    """Actor names this fleet accepts from the CLI.

    Authority is exactly three things: the merged Supervisor config, the
    explicitly declared non-worker actors, and AI_STATUS_EXTRA_AGENTS.

    Two tempting sources are deliberately excluded. `KNOWN_AGENTS` is mutated at
    runtime by `ensure_agent()`, so admitting it would let a name that was
    invented earlier in the same process validate later calls. The durable
    `agents[]` roster is exactly where fabricated entries land, so admitting it
    would let one bad record legitimise itself on the next command. Names that
    only exist in those two places (retired lanes such as Gemini or Copilot, or
    a synthetic entry) are readable in state but are not accepted as new input.
    """
    names = configured_agent_names() | extra_actor_names() | set(NON_WORKER_ACTORS)
    return {name for name in names if actor_reference_problem(name) is None}


def resolve_actor_reference(
    raw: str | None,
    *,
    field: str,
    allow_empty: bool = False,
) -> str:
    """Validate a caller-supplied actor reference, or abort before mutating state."""
    canonical = active_agent_name(raw)
    if not canonical:
        if allow_empty:
            return ""
        raise SystemExit(f"Invalid {field}: actor reference is required")

    problem = actor_reference_problem(canonical)
    if problem is not None:
        preview = canonical if len(canonical) <= 80 else canonical[:77] + "..."
        raise SystemExit(
            f"Invalid {field}: {problem}\n"
            f"  received: {preview!r}\n"
            "  Pass an agent name here and put the explanation in the message argument."
        )

    is_slot, target_agent, target_pool = resolve_dispatch_slot_info(canonical)
    if is_slot:
        hint = ""
        if target_agent:
            hint = f" Specify logical worker {target_agent!r} instead."
        elif target_pool:
            hint = f" Specify a logical worker from account pool {target_pool!r} instead."
        else:
            hint = " Specify a logical worker (such as 'Antigravity') instead."
        raise SystemExit(
            f"Invalid {field}: {canonical!r} is a dispatch slot capacity resource, not an assignable actor.{hint}"
        )

    registered = registered_agent_names()
    if canonical not in registered:
        raise SystemExit(
            f"Unknown {field}: {canonical!r} is not a registered agent.\n"
            f"  registered: {', '.join(sorted(registered))}\n"
            "  Declare it under `agents` in .orchestrator/config.json or "
            ".orchestrator/config.local.json (the same merged config the "
            "Supervisor dispatches from), or set AI_STATUS_EXTRA_AGENTS to "
            "register it explicitly. Being present in ai-status.json agents[] "
            "is not a declaration."
        )
    ensure_agent(canonical)
    return canonical


def current_actor_validated(default: str = "Codex") -> str:
    """The one way a command may learn who is calling it.

    There used to be an unvalidated sibling, `current_actor()`, that merely
    canonicalized `AI_NAME`. Commands that used it let a malformed or
    unregistered `AI_NAME` reach durable state and the activity log, which is
    how prose ended up in actor-shaped fields in the first place. It is deleted
    rather than deprecated: every mutating command must read its actor here, and
    must do so before its first mutation, so a bad `AI_NAME` fails closed.
    `test_no_unvalidated_actor_read_remains` keeps it that way.
    """
    return resolve_actor_reference(os.environ.get("AI_NAME", default), field="AI_NAME")


def default_state() -> dict[str, Any]:
    timestamp = iso_now()
    canonical_layers = default_canonical_document_layers()
    return {
        "project": "pantheon",
        "sprint": "2026-04-09-canonical-adoption-platform-plan",
        "objective": (
            "Adopt the layered canonical document system, align architecture and planning truth, and publish the "
            "full ODay Plus platform backlog without overwriting historical collaboration records."
        ),
        "updated_at": timestamp,
        "canonical_document_layers": canonical_layers,
        "canonical_files": flatten_canonical_document_layers(canonical_layers),
        "agents": [
            {
                "name": name,
                "capability_lane": meta["capability_lane"],
                "status": "idle",
                "current_task_ids": [],
                "branch": meta["default_branch"],
                "next": "",
                "last_update": None,
            }
            for name, meta in KNOWN_AGENTS.items()
        ],
        "tasks": [
            {
                "id": "P1-001",
                "title": "Define SignalStoreClient contract",
                "phase": "Phase 1",
                "owner": "Codex",
                "reviewer": "Gemini",
                "status": "todo",
                "depends_on": [],
                "artifacts": ["services/signal-store/client.py"],
                "acceptance": [
                    "interface documented",
                    "example payload added",
                    "consumer assumptions listed",
                ],
                "next": "Lock interface for downstream work",
                "last_update": None,
            },
            {
                "id": "P2-001",
                "title": "Define signal JSON schema",
                "phase": "Phase 2",
                "owner": "Gemini",
                "reviewer": "Claude",
                "status": "todo",
                "depends_on": ["P1-001"],
                "artifacts": ["services/research/schema.json"],
                "acceptance": [
                    "payload keys documented",
                    "worker contract references same schema",
                ],
                "next": "Publish worker payload contract",
                "last_update": None,
            },
            {
                "id": "P3-001",
                "title": "Wire LEAN runtime signal consumer",
                "phase": "Phase 3",
                "owner": "Claude",
                "reviewer": "Gemini",
                "status": "todo",
                "depends_on": ["P1-001", "P2-001"],
                "artifacts": ["services/execution/lean-runtime/"],
                "acceptance": [
                    "runtime can consume signal payload",
                    "broker config edge documented",
                ],
                "next": "Connect signal intake to execution plane",
                "last_update": None,
            },
            {
                "id": "P4-001",
                "title": "Draft control-plane routing contract",
                "phase": "Phase 4",
                "owner": "Claude",
                "reviewer": "Codex",
                "status": "todo",
                "depends_on": ["P2-001"],
                "artifacts": ["services/control-plane/router/"],
                "acceptance": [
                    "router contract documented",
                    "monitoring handoff documented",
                ],
                "next": "Define router and monitoring handoff",
                "last_update": None,
            },
        ],
        "handoffs": [],
        "blockers": [],
    }


STATE_SCALAR_DEFAULT_KEYS = ("project", "sprint", "objective", "updated_at")
STATE_COLLECTION_DEFAULT_KEYS = ("tasks", "agents", "handoffs", "blockers")


def backfill_missing_state_keys(state: dict[str, Any]) -> None:
    """Fill top-level keys a hand-edited or partially imported status file may lack.

    Scalars come from ``default_state`` so the values live in one place.
    Collections default to empty instead of the seed content, which would
    otherwise inject template tasks and agents into a real status file.
    """
    missing_scalars = [key for key in STATE_SCALAR_DEFAULT_KEYS if key not in state]
    if missing_scalars:
        defaults = default_state()
        for key in missing_scalars:
            state[key] = defaults[key]
    for key in STATE_COLLECTION_DEFAULT_KEYS:
        state.setdefault(key, [])


def load_state() -> dict[str, Any]:
    if not STATUS_FILE.exists() or STATUS_FILE.read_text(encoding="utf-8").strip() == "":
        return default_state()
    state = json.loads(STATUS_FILE.read_text(encoding="utf-8"))
    backfill_missing_state_keys(state)
    sync_canonical_document_metadata(state)
    normalize_state_agents(state)
    return state


def load_logs(*, strict: bool = False, include_archives: bool = False) -> list[dict[str, Any]]:
    if not LOG_FILE.exists():
        if strict:
            raise ValueError(
                "canonical activity log is missing; original assigning actor cannot be proven."
            )
        return []
    try:
        raw_lines = LOG_FILE.read_text(encoding="utf-8").splitlines()
    except (OSError, UnicodeDecodeError) as exc:
        if strict:
            raise ValueError(f"canonical activity log is unreadable: {exc}") from exc
        raise
    logs: list[dict[str, Any]] = []
    for line_no, line in enumerate(raw_lines, start=1):
        line = line.strip()
        if not line:
            continue
        try:
            parsed = json.loads(line)
        except json.JSONDecodeError as exc:
            if strict:
                raise ValueError(
                    f"malformed JSON in canonical activity log line {line_no}: {exc}"
                ) from exc
            print(
                f"Warning: skipping malformed ai-activity-log.jsonl line {line_no}: {exc}",
                file=sys.stderr,
            )
            continue
        if strict and not isinstance(parsed, dict):
            raise ValueError(
                f"non-object entry in canonical activity log line {line_no}."
            )
        logs.append(parsed)
    if include_archives:
        # Rotation copies the whole active log before retaining its tail. Merge
        # only a physical suffix/prefix overlap, not equal events within a file:
        # two native writes with identical payloads must remain ambiguous.
        history: list[dict[str, Any]] = []
        writer_archives = set((LOG_FILE.parent / "archive" / "logs").glob(f"{LOG_FILE.name}-*.gz"))
        supervisor_archives = set(
            (LOG_FILE.parent / orchestrator_common.ACTIVITY_LOG_ARCHIVE_SUBDIR).glob(f"{LOG_FILE.stem}-*.jsonl.gz")
        )
        # The native rotators use different stamp formats/precisions. File
        # completion order, not filename lexicography or event timestamps,
        # preserves the append order across interleaved rotations.
        archives = sorted(writer_archives | supervisor_archives, key=lambda path: path.stat().st_mtime_ns)
        groups: dict[int, list[Path]] = {}
        for archive in archives:
            groups.setdefault(archive.stat().st_mtime_ns, []).append(archive)
        archives = []
        for group in groups.values():
            if len(group) > 1:
                if any(path in writer_archives for path in group) and any(path in supervisor_archives for path in group):
                    raise ValueError("ambiguous activity archive rotation order")
                # Within one rotator, its stamp and numeric collision suffix
                # prove order even on filesystems with coarse mtime precision.
                def native_order(path: Path) -> tuple[str, int]:
                    match = re.fullmatch(r"(.+?)(?:-(\d+))?(?:\.jsonl)?\.gz", path.name)
                    assert match is not None
                    return match[1], int(match[2] or 0)
                group.sort(key=native_order)
            archives.extend(group)
        retained_tail = False
        for archive in archives:
            with gzip.open(archive, "rt", encoding="utf-8") as handle:
                archived = [json.loads(line) for line in handle if line.strip()]
            if any(not isinstance(entry, dict) for entry in archived):
                raise ValueError(f"non-object entry in activity archive {archive.name}")
            overlap = min(len(history), len(archived)) if retained_tail else 0
            while overlap and history[-overlap:] != archived[:overlap]:
                overlap -= 1
            history.extend(archived[overlap:])
            # Only the status writer copies a retained suffix into the next
            # active file. Supervisor moves the whole file, so equal native
            # writes on opposite sides of that boundary are NOT duplicates.
            retained_tail = archive in writer_archives
        overlap = min(len(history), len(logs)) if retained_tail else 0
        while overlap and history[-overlap:] != logs[:overlap]:
            overlap -= 1
        return [*history, *logs[overlap:]]
    return logs


def load_planning_state() -> dict[str, Any] | None:
    if not PLANNING_STATE_FILE.exists():
        return None
    try:
        payload = json.loads(PLANNING_STATE_FILE.read_text(encoding="utf-8"))
    except json.JSONDecodeError:
        return None
    return payload if isinstance(payload, dict) else None


def load_json_file(path: Path, default: Any) -> Any:
    if not path.exists():
        return deepcopy(default)
    text = path.read_text(encoding="utf-8").strip()
    if not text:
        return deepcopy(default)
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        return deepcopy(default)


def status_runtime_config() -> dict[str, Any]:
    payload = deepcopy(merged_orchestrator_config())
    paths = payload.setdefault("paths", {})
    if isinstance(paths, dict):
        paths.update(
            {
                "status_file": str(STATUS_FILE),
                "activity_log": str(LOG_FILE),
                "current_work": str(CURRENT_WORK_FILE),
                "dashboard": str(DOCS_SITE_DIR / "index.html"),
                "state_file": str(ORCHESTRATOR_STATE_FILE),
                "event_queue": str(STATUS_ROOT / ".orchestrator" / "event-queue.jsonl"),
                "approval_queue": str(APPROVAL_QUEUE_FILE),
                "github_bus_state": str(STATUS_ROOT / ".orchestrator" / "github-bus-state.json"),
                "github_relay_state": str(STATUS_ROOT / ".orchestrator" / "github-relay-state.json"),
                "provider_capabilities": str(STATUS_ROOT / ".orchestrator" / "provider_capabilities.json"),
            }
        )
    return payload


def int_config_setting(settings: dict[str, Any], key: str, default: int) -> int:
    try:
        return int(settings.get(key, default))
    except (TypeError, ValueError):
        return default


def build_dispatch_policy_summary(config: dict[str, Any]) -> dict[str, Any]:
    ready_dispatcher = config.get("ready_dispatcher") if isinstance(config.get("ready_dispatcher"), dict) else {}
    return {
        "mode": "supervisor_owned_dispatch",
        "capacity_authority": "account_pools_and_dispatch_slots",
        "owned_work_first": True,
        "max_dispatches_per_tick": int_config_setting(ready_dispatcher, "max_dispatches_per_tick", 4),
        "reviewer_failover_enabled": bool((ready_dispatcher.get("reviewer_failover") or {}).get("enabled", True)),
        "sidecar_only_agents": ready_dispatcher.get("sidecar_only_agents") or [],
        "disabled_agents": ready_dispatcher.get("disabled_agents") or [],
    }


def _dashboard_agent_id(config: dict[str, Any], agent_name: str | None) -> str:
    raw = str(agent_name or "").strip()
    canonical = canonical_agent_name(raw)
    candidates = {
        raw.lower(),
        canonical.lower(),
        raw.lower().replace("-", "_"),
        canonical.lower().replace("-", "_"),
    }
    for agent_id, agent in (config.get("agents", {}) or {}).items():
        display_name = str((agent or {}).get("display_name") or "").strip()
        values = {
            str(agent_id).lower(),
            str(agent_id).lower().replace("-", "_"),
            display_name.lower(),
            display_name.lower().replace("-", "_"),
        }
        if candidates & values:
            return str(agent_id)
    return canonical or raw


def _dashboard_slot_count(config: dict[str, Any], agent_id: str) -> int:
    agents = config.get("agents", {}) or {}
    agent = agents.get(agent_id) or {}
    slots = [str(slot or "").strip() for slot in (agent.get("worker_slots", []) or [])]
    slot_ids = {slot for slot in slots if slot and slot in agents}
    for slot_id, slot_agent in agents.items():
        if str((slot_agent or {}).get("dispatch_slot_for") or "").strip() == agent_id:
            slot_ids.add(str(slot_id))
    account_pool = str(agent.get("account_pool") or "").strip()
    if account_pool:
        for slot_id, slot_agent in agents.items():
            if str((slot_agent or {}).get("dispatch_slot_for_pool") or "").strip() == account_pool:
                slot_ids.add(str(slot_id))
    return len(slot_ids)


def dashboard_agent_capacity(config: dict[str, Any], agent_name: str | None) -> int:
    agent_id = _dashboard_agent_id(config, agent_name)
    slot_count = _dashboard_slot_count(config, agent_id)
    # As in the supervisor, executable slots are the capacity authority.  A
    # legacy per-alias setting is not allowed to make one account appear as
    # seven independent workers on the dashboard.
    if slot_count:
        return slot_count
    return 1


def save_state(state: dict[str, Any]) -> None:
    serialized = json.dumps(state, indent=2, ensure_ascii=False) + "\n"
    with tempfile.NamedTemporaryFile("w", encoding="utf-8", dir=STATUS_FILE.parent, delete=False) as handle:
        handle.write(serialized)
        handle.flush()
        os.fsync(handle.fileno())
        temp_path = Path(handle.name)
    os.replace(temp_path, STATUS_FILE)


# Verifications that can only run *after* `sync_all()` has written the board,
# while the canonical lock is still held. A command that wrote outside the board
# document (archive snapshots are separate files) cannot otherwise tell whether
# the rows it staged actually reached disk, and "staged" is not a receipt.
_POST_COMMIT_VERIFIERS: list[Any] = []


def register_post_commit_verifier(verifier) -> None:
    _POST_COMMIT_VERIFIERS.append(verifier)


def run_post_commit_verifiers(
    *,
    transaction_succeeded: bool = True,
    transaction_error: BaseException | None = None,
) -> list[str]:
    """Run and drain every registered verifier, collecting what they refuse.

    A verifier failing is itself a finding, not a reason to lose the others, so
    an exception here becomes a problem string rather than propagating: the
    caller reports every problem after the transaction closes.
    """

    import inspect

    problems: list[str] = []
    while _POST_COMMIT_VERIFIERS:
        verifier = _POST_COMMIT_VERIFIERS.pop(0)
        try:
            sig = inspect.signature(verifier)
            if "transaction_succeeded" in sig.parameters:
                problems.extend(
                    verifier(
                        transaction_succeeded=transaction_succeeded,
                        transaction_error=transaction_error,
                    )
                    or []
                )
            else:
                problems.extend(verifier() or [])
        except Exception as exc:  # noqa: BLE001 - reported, never swallowed
            problems.append(f"post-commit verification failed: {exc}")
    return problems


@contextmanager
def status_write_transaction():
    """Serialize canonical status commands with Supervisor compare-and-swap writes."""

    lock_file = STATUS_FILE.with_name(f"{STATUS_FILE.name}.lock")
    lock_file.parent.mkdir(parents=True, exist_ok=True)
    with lock_file.open("a+", encoding="utf-8") as lock_handle:
        fcntl.flock(lock_handle.fileno(), fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(lock_handle.fileno(), fcntl.LOCK_UN)


def ensure_sprint_started_at(state: dict[str, Any]) -> None:
    current_sprint = str(state.get("sprint") or "").strip()
    if not current_sprint:
        return
    on_disk: dict[str, Any] = {}
    if STATUS_FILE.exists():
        try:
            on_disk = json.loads(STATUS_FILE.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            on_disk = {}
    on_disk_sprint = str(on_disk.get("sprint") or "").strip()
    on_disk_started_at = on_disk.get("sprint_started_at")
    if on_disk_sprint == current_sprint and on_disk_started_at:
        state["sprint_started_at"] = on_disk_started_at
        return
    state["sprint_started_at"] = iso_now()


def count_terminal_since(threshold_iso: str | None) -> tuple[int, int]:
    if not threshold_iso:
        return (0, 0)
    try:
        threshold = datetime.fromisoformat(str(threshold_iso).replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return (0, 0)
    completed_count = 0
    superseded_count = 0
    if not ARCHIVE_TASKS_DIR.exists():
        return (0, 0)
    for path in ARCHIVE_TASKS_DIR.glob("*.json"):
        try:
            snapshot = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        archived_at_raw = str(snapshot.get("archived_at") or "").strip()
        if not archived_at_raw:
            continue
        try:
            archived_at = datetime.fromisoformat(archived_at_raw.replace("Z", "+00:00"))
        except ValueError:
            continue
        if archived_at < threshold:
            continue
        outcome = str(snapshot.get("terminal_outcome") or "").strip().lower()
        if outcome == "superseded":
            superseded_count += 1
        else:
            completed_count += 1
    return (completed_count, superseded_count)


def task_resolver(state: dict[str, Any]) -> TaskResolver:
    return TaskResolver(state.get("tasks", []))


def archived_task_snapshot(task_id: str) -> dict[str, Any] | None:
    return load_archived_snapshot(task_id)


def task_archive_recent_limit() -> int:
    return DEFAULT_ARCHIVE_RECENT_LIMIT


def archive_terminal_task_from_state(state: dict[str, Any], task: dict[str, Any], *, archived_at: str | None = None) -> dict[str, Any]:
    task_id = str(task.get("id") or "").strip()
    if not task_id:
        raise SystemExit("Cannot archive a task without an id")
    related_handoffs = [deepcopy(handoff) for handoff in state.get("handoffs", []) if handoff.get("task_id") == task_id]
    related_blockers = [deepcopy(blocker) for blocker in state.get("blockers", []) if blocker.get("task_id") == task_id]
    snapshot = archive_task_snapshot(
        deepcopy(task),
        handoffs=related_handoffs,
        blockers=related_blockers,
        archived_at=archived_at,
        recent_limit=task_archive_recent_limit(),
    )
    state["tasks"] = [item for item in state.get("tasks", []) if item.get("id") != task_id]
    state["handoffs"] = [handoff for handoff in state.get("handoffs", []) if handoff.get("task_id") != task_id]
    state["blockers"] = [blocker for blocker in state.get("blockers", []) if blocker.get("task_id") != task_id]
    return snapshot


def archive_terminal_tasks_in_state(state: dict[str, Any], *, archived_at: str | None = None) -> list[str]:
    archived_ids: list[str] = []
    for task in list(state.get("tasks", [])):
        if not is_terminal_task(task):
            continue
        snapshot = archive_terminal_task_from_state(state, task, archived_at=archived_at)
        archived_ids.append(str(snapshot.get("task_id") or task.get("id") or ""))
    if archived_ids:
        rebuild_archive_index(recent_limit=task_archive_recent_limit())
    return [task_id for task_id in archived_ids if task_id]


def prune_archived_active_tasks(state: dict[str, Any]) -> list[str]:
    """Remove invalid active rows whose task id already has an archive snapshot."""

    pruned_ids: list[str] = []
    remaining_tasks: list[dict[str, Any]] = []
    for task in state.get("tasks", []):
        task_id = str(task.get("id") or "").strip()
        if task_id and archived_task_snapshot(task_id):
            pruned_ids.append(task_id)
            continue
        remaining_tasks.append(task)
    if not pruned_ids:
        return []

    pruned = set(pruned_ids)
    state["tasks"] = remaining_tasks
    state["handoffs"] = [handoff for handoff in state.get("handoffs", []) if handoff.get("task_id") not in pruned]
    state["blockers"] = [blocker for blocker in state.get("blockers", []) if blocker.get("task_id") not in pruned]
    return pruned_ids


class CrossRepoDeliveryBlocked(SystemExit):
    """A terminal transition was rejected by a required child delivery."""


CROSS_REPO_PR_JSON_FIELDS = (
    "number,state,mergeStateStatus,mergedAt,mergeCommit,headRefOid,headRefName,"
    "baseRefName,statusCheckRollup,url"
)


def _cross_repo_child_task(state: dict[str, Any], task_id: str) -> dict[str, Any] | None:
    """Resolve a declared child task from the active board or immutable archive."""
    if not task_id:
        return None
    active = get_task(state, task_id)
    if active is not None:
        return active
    return load_archived_task(task_id)


def _cross_repo_requirement_with_child(
    state: dict[str, Any], requirement: dict[str, Any]
) -> dict[str, Any]:
    """Fill only explicitly named child-task facts into a delivery record."""
    item = deepcopy(requirement)
    child = _cross_repo_child_task(state, str(item.get("task_id") or "").strip())
    if child is None:
        return item

    config = status_runtime_config()
    if not item.get("repository") and child.get("repository"):
        binding = resolve_task_repository(config, child)
        if binding.slug:
            item["repository"] = binding.slug
            item["repository_id"] = binding.repo_id
    if not item.get("pr_number") and child.get("pr_number"):
        try:
            item["pr_number"] = int(child["pr_number"])
        except (TypeError, ValueError):
            pass
    if not item.get("approved_head") and child.get("approved_head"):
        item["approved_head"] = str(child["approved_head"]).strip()
    if not item.get("head_branch"):
        branch = task_branch_name(child, str(child.get("id") or ""))
        if branch:
            item["head_branch"] = branch
    if not item.get("base_branch"):
        item["base_branch"] = str(child.get("base_branch") or "dev").strip()

    # The registry records the original declaration error for auditability, but
    # an explicit child task can supply the missing PR/head fields.  Recompute
    # only the structural errors that remain after that named lookup.
    errors: list[str] = []
    if not item.get("repository"):
        errors.append("repository is required")
    if not item.get("pr_number"):
        errors.append("pr_number or child task_id is required")
    if errors:
        item["error"] = "; ".join(errors)
    else:
        item.pop("error", None)
    return item


def _cross_repo_ci_issue(pr_status: dict[str, Any]) -> tuple[str | None, str | None]:
    """Return ``(code, detail)`` for a required PR's latest CI rollup."""
    raw_rollup = pr_status.get("statusCheckRollup")
    if not isinstance(raw_rollup, list) or not raw_rollup:
        return "ci_unresolved", "no verifiable CI status checks"

    latest, _superseded = latest_status_check_runs(raw_rollup)
    failures: list[str] = []
    pending: list[str] = []
    unknown: list[str] = []
    for index, raw_check in enumerate(latest, start=1):
        if not isinstance(raw_check, dict):
            unknown.append(f"check-{index}")
            continue
        name = str(raw_check.get("name") or raw_check.get("context") or f"check-{index}").strip()
        check_type = str(raw_check.get("__typename") or "").strip()
        conclusion = str(raw_check.get("conclusion") or "").upper()
        status = str(raw_check.get("status") or "").upper()
        state = str(raw_check.get("state") or "").upper()
        if check_type == "CheckRun" or conclusion or status:
            if status and status != "COMPLETED":
                pending.append(name)
            elif not conclusion:
                unknown.append(name)
            elif conclusion not in {"SUCCESS", "NEUTRAL", "SKIPPED"}:
                failures.append(name)
        elif check_type == "StatusContext" or state:
            if state in {"PENDING", "EXPECTED", ""}:
                pending.append(name)
            elif state != "SUCCESS":
                failures.append(name)
        else:
            unknown.append(name)

    if failures:
        return "ci_failure", f"red checks: {', '.join(failures)}"
    if pending:
        return "ci_pending", f"pending checks: {', '.join(pending)}"
    if unknown:
        return "ci_unresolved", f"unverifiable checks: {', '.join(unknown)}"
    return None, None


def evaluate_cross_repo_delivery_gate(
    task: dict[str, Any],
    state: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Evaluate every explicitly required delivery PR for terminal closeout.

    The producer task's own PR is intentionally absent from this function.  A
    task only acquires extra gates by declaring them in one of the registry's
    required-delivery fields.  Every required record must prove the exact
    repository, PR, base, approved head, merge state and green latest checks.
    """
    state = state or {"tasks": []}
    config = status_runtime_config()
    declarations = cross_repo_delivery_requirements(config, task)
    requirements = [
        _cross_repo_requirement_with_child(state, item) for item in declarations
    ]
    required = [item for item in requirements if item.get("required", True)]
    if not required:
        return {
            "status": "not_required",
            "requirements": requirements,
            "blockers": [],
            "evaluated_at": iso_now(),
        }

    blockers: list[dict[str, Any]] = []
    for requirement in required:
        requirement_id = str(requirement.get("id") or "delivery").strip()
        repository = str(requirement.get("repository") or "").strip()
        pr_number = requirement.get("pr_number")
        approved_head = str(requirement.get("approved_head") or "").strip()
        base_branch = str(requirement.get("base_branch") or "dev").strip()
        head_branch = str(requirement.get("head_branch") or "").strip()
        prefix = f"required delivery {requirement_id}"

        def add_blocker(
            code: str,
            detail: str,
            *,
            requirement_id: str = requirement_id,
            repository: str = repository,
            pr_number: Any = pr_number,
            requirement: dict[str, Any] = requirement,
            prefix: str = prefix,
        ) -> None:
            blockers.append(
                {
                    "id": requirement_id,
                    "kind": "cross_repo_delivery",
                    "code": code,
                    "repository": repository or None,
                    "pr_number": pr_number,
                    "task_id": requirement.get("task_id"),
                    "message": f"{prefix}: {detail}",
                    "status": "open",
                }
            )

        if requirement.get("error"):
            add_blocker("invalid_declaration", str(requirement["error"]))
            continue
        if not repository or not isinstance(pr_number, int) or pr_number <= 0:
            add_blocker("invalid_declaration", "repository and positive pr_number are required")
            continue

        repository_id = str(requirement.get("repository_id") or "").strip()
        repository_root = repository_local_path(config, repository_id) or ROOT
        pr_status = run_gh_json_command(
            [
                "pr",
                "view",
                str(pr_number),
                "--repo",
                repository,
                "--json",
                CROSS_REPO_PR_JSON_FIELDS,
            ],
            cwd=repository_root,
        )
        if not isinstance(pr_status, dict):
            add_blocker("pr_unresolved", f"PR #{pr_number} in {repository} could not be verified")
            continue

        actual_head = str(pr_status.get("headRefOid") or "").strip()
        actual_branch = str(pr_status.get("headRefName") or "").strip()
        actual_base = str(pr_status.get("baseRefName") or "").strip()
        pr_state = str(pr_status.get("state") or "").upper().strip()
        merge_state = str(pr_status.get("mergeStateStatus") or "").upper().strip()

        if approved_head and actual_head != approved_head:
            add_blocker(
                "unapproved_head",
                f"PR #{pr_number} points at head {actual_head[:12] or 'unknown'}, "
                f"not approved head {approved_head[:12]}",
            )
            continue
        if not approved_head and pr_state == "MERGED":
            add_blocker(
                "unapproved_head",
                f"PR #{pr_number} has no declared approved head to prove immutable delivery",
            )
            continue
        if head_branch and actual_branch != head_branch:
            add_blocker(
                "head_branch_mismatch",
                f"PR #{pr_number} head branch is {actual_branch or 'unknown'}, expected {head_branch}",
            )
            continue
        if base_branch and actual_base and actual_base != base_branch:
            add_blocker(
                "base_branch_mismatch",
                f"PR #{pr_number} targets {actual_base}, expected {base_branch}",
            )
            continue
        if merge_state in {"DIRTY", "CONFLICTING"}:
            add_blocker("conflicting", f"PR #{pr_number} is conflicting ({merge_state.lower()})")
            continue

        ci_code, ci_detail = _cross_repo_ci_issue(pr_status)
        if ci_code:
            add_blocker(ci_code, f"PR #{pr_number} {ci_detail}")
            continue
        if pr_state != "MERGED":
            state_detail = pr_state.lower() if pr_state else "unknown"
            if pr_state == "OPEN" and merge_state in {"CLEAN", "HAS_HOOKS", "UNSTABLE"}:
                add_blocker(
                    "mergeable",
                    f"PR #{pr_number} is mergeable but still open; required delivery is not merged",
                )
                continue
            add_blocker(
                "open" if pr_state == "OPEN" else "unmerged",
                f"PR #{pr_number} is {state_detail}; required delivery is not merged",
            )
            continue
        merged_at = str(pr_status.get("mergedAt") or "").strip()
        merge_commit = pr_status.get("mergeCommit")
        merge_oid = (
            str(merge_commit.get("oid") or "").strip()
            if isinstance(merge_commit, dict)
            else str(merge_commit or "").strip()
        )
        if not merged_at or not merge_oid:
            add_blocker(
                "merge_unresolved",
                f"PR #{pr_number} reports merged without verifiable merge provenance",
            )

    return {
        "status": "ready" if not blockers else "blocked",
        "requirements": requirements,
        "blockers": blockers,
        "evaluated_at": iso_now(),
    }


def _cross_repo_blocker_key(task_id: str, requirement_id: str) -> str:
    return f"cross-repo-delivery:{task_id}:{requirement_id}"


def request_supervisor_wakeup(
    state: dict[str, Any],
    task: dict[str, Any],
    gate: dict[str, Any],
) -> dict[str, Any]:
    """Record and, when enabled, enqueue a wake for a newly-ready owner lane."""
    task_id = str(task.get("id") or "").strip()
    owner = str(task.get("owner") or "").strip()
    timestamp = iso_now()
    wake = {
        "task_id": task_id,
        "reason": "cross_repo_delivery_ready",
        "target_agent": owner,
        "created_at": timestamp,
        "delivery_status": gate.get("status"),
    }
    state.setdefault("supervisor_wakeups", []).append(wake)
    state["supervisor_wakeups"] = state["supervisor_wakeups"][-50:]

    config = status_runtime_config()
    if config.get("events", {}).get("enqueue_runtime_events", False) and owner:
        try:
            enqueue_event(
                config,
                {
                    "task_id": task_id,
                    "target_agent": owner,
                    "provider": owner,
                    "reason": "owned_finalize_dispatch",
                    "message": (
                        f"Required cross-repo deliveries for {task_id} are mergeable/merged; "
                        "supervisor should re-evaluate finalize readiness."
                    ),
                    "metadata": {"cross_repo_delivery_gate": gate},
                },
            )
            wake["queued"] = True
        except (OSError, TypeError, ValueError):
            # The status file remains the canonical wake signal. A disabled or
            # unavailable runtime queue must not turn a successful gate check
            # into a false terminal blocker.
            wake["queued"] = False
    return wake


def refresh_cross_repo_delivery_gate(
    state: dict[str, Any],
    task: dict[str, Any],
) -> dict[str, Any]:
    """Persist the latest gate result and expose blockers/resolution to operators."""
    previous = task.get("cross_repo_delivery_gate")
    previous_status = str(previous.get("status") or "").lower() if isinstance(previous, dict) else ""
    previous_codes = {
        str(item.get("code") or "").lower()
        for item in (previous.get("blockers") or [])
        if isinstance(item, dict)
    } if isinstance(previous, dict) else set()
    gate = evaluate_cross_repo_delivery_gate(task, state)
    task["cross_repo_delivery_gate"] = gate
    task_id = str(task.get("id") or "").strip()

    existing = {
        str(item.get("id") or _cross_repo_blocker_key(task_id, str(item.get("requirement_id") or ""))): item
        for item in state.get("blockers", [])
        if item.get("task_id") == task_id and item.get("kind") == "cross_repo_delivery"
    }
    current_codes = {
        str(item.get("code") or "").lower()
        for item in (gate.get("blockers") or [])
        if isinstance(item, dict)
    }
    if gate["status"] == "blocked":
        task["delivery_blockers"] = deepcopy(gate["blockers"])
        task["next"] = "Blocked by required cross-repo delivery: " + "; ".join(
            str(item.get("message") or "unresolved") for item in gate["blockers"]
        )
        for item in gate["blockers"]:
            requirement_id = str(item.get("id") or "delivery")
            key = _cross_repo_blocker_key(task_id, requirement_id)
            blocker = existing.get(key)
            if blocker is None:
                blocker = {
                    "id": key,
                    "task_id": task_id,
                    "owner": task.get("owner"),
                    "waiting_for": "Orchestrator",
                    "created_at": gate.get("evaluated_at") or iso_now(),
                }
                state.setdefault("blockers", []).append(blocker)
            blocker.update(
                {
                    "kind": "cross_repo_delivery",
                    "requirement_id": requirement_id,
                    "repository": item.get("repository"),
                    "pr_number": item.get("pr_number"),
                    "message": item.get("message"),
                    "status": "open",
                    "last_checked_at": gate.get("evaluated_at"),
                }
            )
        if previous_status == "blocked" and "mergeable" in current_codes and "mergeable" not in previous_codes:
            request_supervisor_wakeup(state, task, gate)
    else:
        task.pop("delivery_blockers", None)
        became_mergeable = "mergeable" in current_codes and "mergeable" not in previous_codes
        if previous_status == "blocked" and (gate.get("status") == "ready" or became_mergeable):
            request_supervisor_wakeup(state, task, gate)
        for blocker in state.get("blockers", []):
            if blocker.get("task_id") != task_id or blocker.get("kind") != "cross_repo_delivery":
                continue
            if blocker.get("status") == "open":
                blocker["status"] = "resolved"
                blocker["resolved_at"] = gate.get("evaluated_at") or iso_now()
                blocker["resolution"] = "required delivery is now mergeable/merged"
    return gate


def guard_cross_repo_delivery_gate(
    state: dict[str, Any],
    task: dict[str, Any],
) -> dict[str, Any]:
    gate = refresh_cross_repo_delivery_gate(state, task)
    if gate.get("status") == "blocked":
        task_id = str(task.get("id") or "").strip()
        message = str(task.get("next") or "required cross-repo delivery remains unresolved")
        raise CrossRepoDeliveryBlocked(
            f"Cannot finalize task {task_id}: {message}. "
            "The unresolved child delivery is recorded as an active blocker; "
            "create a follow-up task for any already archived record."
        )
    return gate


def maybe_rotate_activity_log(path: Path | None = None) -> Path | None:
    """Archive + truncate ai-activity-log.jsonl when it exceeds LOG_ROTATE_MAX_BYTES.

    Returns the gzipped archive path on rotation, None when no rotation happened.
    The active log file is rewritten in place (same inode), so concurrent
    append-mode writers see the truncated file rather than a stale handle.
    """
    log_path = path if path is not None else LOG_FILE
    if LOG_ROTATE_MAX_BYTES <= 0:
        return None
    try:
        size = log_path.stat().st_size
    except FileNotFoundError:
        return None
    except OSError:
        return None
    if size <= LOG_ROTATE_MAX_BYTES:
        return None
    archive_dir = log_path.parent / "archive" / "logs"
    try:
        archive_dir.mkdir(parents=True, exist_ok=True)
    except OSError:
        return None
    timestamp = datetime.now(UTC).strftime("%Y-%m-%dT%H%MZ")
    archive_path = archive_dir / f"{log_path.name}-{timestamp}.gz"
    counter = 1
    while archive_path.exists():
        archive_path = archive_dir / f"{log_path.name}-{timestamp}-{counter}.gz"
        counter += 1
    try:
        data = log_path.read_bytes()
    except OSError:
        return None
    if LOG_ROTATE_KEEP_LINES > 0:
        lines = data.splitlines(keepends=True)
        keep = b"".join(lines[-LOG_ROTATE_KEEP_LINES:])
    else:
        keep = b""
    try:
        with gzip.open(archive_path, "wb") as dst:
            dst.write(data)
    except OSError:
        return None
    try:
        # Rewriting via write_bytes truncates the existing inode (O_TRUNC),
        # so any open append-mode handle still writes to this same file.
        log_path.write_bytes(keep)
    except OSError:
        return None
    return archive_path


def append_log(entry: dict[str, Any]) -> None:
    maybe_rotate_activity_log()
    with LOG_FILE.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(entry, ensure_ascii=False) + "\n")


def ensure_agent(name: str) -> dict[str, Any]:
    """Register `name` in the in-process roster.

    Tolerant by design: it is also called while loading state that may already
    contain a corrupt actor reference, and aborting there would make every
    ai_status command unusable. Anything that fails actor-reference validation
    is registered as *quarantined* instead: enough for the derived views not to
    crash, but never promoted into the durable `agents` roster.

    Caller-supplied references must go through resolve_actor_reference() first,
    which rejects the same values loudly and before any state mutation.
    """
    canonical = canonical_agent_name(name)
    if canonical not in KNOWN_AGENTS:
        problem = actor_reference_problem(canonical)
        if problem is not None:
            QUARANTINED_AGENTS.add(canonical)
        base_name = re.sub(r"\d+$", "", canonical) if problem is None else ""
        template = KNOWN_AGENTS.get(base_name, KNOWN_AGENTS["Antigravity"])
        KNOWN_AGENTS[canonical] = {
            "capability_lane": template["capability_lane"],
            "default_branch": f"feat/{canonical.lower()}-branch" if problem is None else "",
        }
    return KNOWN_AGENTS[canonical]


def is_quarantined_agent(name: str | None) -> bool:
    canonical = canonical_agent_name(name)
    return bool(canonical) and (
        canonical in QUARANTINED_AGENTS or actor_reference_problem(canonical) is not None
    )


def get_agent(state: dict[str, Any], name: str) -> dict[str, Any]:
    name = canonical_agent_name(name)
    meta = ensure_agent(name)
    for agent in state["agents"]:
        if agent["name"] == name:
            return agent
    agent = {
        "name": name,
        "capability_lane": meta["capability_lane"],
        "status": "idle",
        "current_task_ids": [],
        "branch": meta["default_branch"],
        "next": "",
        "last_update": None,
    }
    if is_quarantined_agent(name):
        # Never grow the durable roster from an invalid reference.
        return agent
    state["agents"].append(agent)
    return agent


def get_task(state: dict[str, Any], task_id: str) -> dict[str, Any] | None:
    for task in state["tasks"]:
        if task["id"] == task_id:
            return task
    return None


def parse_csv_env(name: str) -> list[str]:
    value = os.environ.get(name, "").strip()
    if not value:
        return []
    return [item.strip() for item in value.split(",") if item.strip()]


def parse_delimited_env(name: str, delimiter: str = "||") -> list[str]:
    value = os.environ.get(name, "").strip()
    if not value:
        return []
    return [item.strip() for item in value.split(delimiter) if item.strip()]


def parse_json_env(name: str) -> dict[str, Any]:
    value = os.environ.get(name, "").strip()
    if not value:
        return {}
    payload = json.loads(value)
    if not isinstance(payload, dict):
        raise SystemExit(f"{name} must decode to a JSON object")
    return payload


def parse_bool_env(name: str) -> bool | None:
    value = os.environ.get(name)
    if value is None:
        return None
    normalized = value.strip().lower()
    if normalized in {"1", "true", "yes", "on"}:
        return True
    if normalized in {"0", "false", "no", "off"}:
        return False
    raise SystemExit(f"{name} must be a boolean-like string")


def delivery_gate_settings() -> dict[str, bool]:
    settings = dict(DEFAULT_DELIVERY_GATES)
    config = status_runtime_config()
    payload = config.get("delivery_gates", {})
    if isinstance(payload, dict):
        for key in DEFAULT_DELIVERY_GATES:
            value = payload.get(key)
            if isinstance(value, bool):
                settings[key] = value

    env_overrides = {
        "TASK_REQUIRE_COMMIT_HASH": "require_commit_hash",
        "TASK_REQUIRE_GIT_CLEAN": "require_git_clean",
        "TASK_RECORD_REMOTE_STATUS": "record_remote_status",
        "TASK_REQUIRE_MERGED_PR": "require_merged_pr",
    }
    for env_name, field_name in env_overrides.items():
        parsed = parse_bool_env(env_name)
        if parsed is not None:
            settings[field_name] = parsed
    return settings


def commit_convention_settings() -> dict[str, Any]:
    settings = deepcopy(DEFAULT_COMMIT_CONVENTIONS)
    config = status_runtime_config()
    payload = config.get("commit_conventions", {})
    if isinstance(payload, dict):
        subject_required = payload.get("subject_must_include_task_id")
        if isinstance(subject_required, bool):
            settings["subject_must_include_task_id"] = subject_required
        required_fields = payload.get("required_body_fields")
        if isinstance(required_fields, list):
            normalized = [str(item).strip() for item in required_fields if str(item).strip()]
            if normalized:
                settings["required_body_fields"] = normalized

    subject_override = parse_bool_env("TASK_REQUIRE_SUBJECT_TASK_ID")
    if subject_override is not None:
        settings["subject_must_include_task_id"] = subject_override

    body_fields = os.environ.get("TASK_COMMIT_REQUIRED_FIELDS", "").strip()
    if body_fields:
        settings["required_body_fields"] = [item.strip() for item in body_fields.split(",") if item.strip()]
    return settings


def run_git_command(
    args: list[str],
    *,
    cwd: Path | None = None,
    required: bool = True,
    failure_message: str | None = None,
) -> str:
    try:
        result = subprocess.run(
            ["git", *args],
            cwd=cwd or ROOT,
            capture_output=True,
            text=True,
            check=False,
            timeout=COMMAND_TIMEOUT_SECONDS,
        )
    except subprocess.TimeoutExpired as exc:
        if required:
            raise SystemExit(f"git command timed out after {COMMAND_TIMEOUT_SECONDS:.0f}s: {' '.join(args)}") from exc
        return ""
    if result.returncode != 0:
        if required:
            detail = result.stderr.strip() or result.stdout.strip() or "git command failed"
            raise SystemExit(failure_message or detail)
        return ""
    return result.stdout.strip()


def git_command_succeeds(args: list[str], *, cwd: Path | None = None) -> bool:
    try:
        result = subprocess.run(
            ["git", *args],
            cwd=cwd or ROOT,
            capture_output=True,
            text=True,
            check=False,
            timeout=COMMAND_TIMEOUT_SECONDS,
        )
    except subprocess.TimeoutExpired:
        return False
    except OSError:
        # An unreadable or missing `cwd` makes subprocess raise instead of
        # returning a code. Every caller reads False as "not proven", so a check
        # that could not run must report that rather than crash the transition.
        return False
    return result.returncode == 0


def get_gh_executable() -> str:
    # One rule, in common.resolve_github_cli: never prefer the broker shim at
    # `.orchestrator/bin/gh`. This used to be spelled out here and in three other
    # places, and the copies had drifted apart.
    return orchestrator_common.resolve_github_cli() or "gh"


def run_gh_json_command(args: list[str], *, cwd: Path | None = None) -> dict[str, Any] | None:
    try:
        result = subprocess.run(
            [get_gh_executable(), *args],
            cwd=cwd or ROOT,
            capture_output=True,
            text=True,
            check=False,
            timeout=COMMAND_TIMEOUT_SECONDS,
        )
    except subprocess.TimeoutExpired:
        return None
    if result.returncode != 0 or not result.stdout.strip():
        return None
    try:
        payload = json.loads(result.stdout)
    except json.JSONDecodeError:
        return None
    return payload if isinstance(payload, dict) else None


def run_gh_json_list_command(args: list[str], *, cwd: Path | None = None) -> list[dict[str, Any]]:
    """``run_gh_json_command`` for the endpoints that answer with a JSON array.

    ``gh pr list`` returns a list, which :func:`run_gh_json_command` discards
    because it only accepts objects. Provenance selection needs the *whole*
    candidate set for a branch, not the single PR ``gh pr view`` happens to
    prefer, so it needs the list form.
    """

    try:
        result = subprocess.run(
            [get_gh_executable(), *args],
            cwd=cwd or ROOT,
            capture_output=True,
            text=True,
            check=False,
            timeout=30,
        )
    except subprocess.TimeoutExpired:
        return []
    if result.returncode != 0 or not result.stdout.strip():
        return []
    try:
        payload = json.loads(result.stdout)
    except json.JSONDecodeError:
        return []
    if not isinstance(payload, list):
        return []
    return [entry for entry in payload if isinstance(entry, dict)]


def classify_push_status(ahead: int, behind: int) -> str:
    if ahead == 0 and behind == 0:
        return "in_sync"
    if ahead > 0 and behind == 0:
        return "ahead"
    if ahead == 0 and behind > 0:
        return "behind"
    return "diverged"


PR_PROVENANCE_JSON_FIELDS = (
    "number,state,mergeStateStatus,mergedAt,mergeCommit,autoMergeRequest,url,"
    "headRefOid,headRefName,baseRefName,statusCheckRollup"
)


def select_merged_pull_request(
    candidates: list[dict[str, Any]],
    *,
    branch: str,
    base_branch: str,
    head_sha: str,
) -> dict[str, Any] | None:
    """Pick the one MERGED PR that proves ``head_sha`` reached ``base_branch``.

    A task branch routinely carries more than one pull request: ReviewBus opens
    one against ``main`` while the task flow opens the real one against ``dev``.
    On 2026-08-07 ``task/ODP-ORCH-WORKTREE-BASE-ADVANCE-LIVE-ROLLOUT-001`` had
    both MERGED at the same head -- #575 into ``dev`` and #617 into ``main`` --
    and recency-ordered lookup answered with #617, so a task whose work had
    demonstrably landed on ``dev`` could never finalize.

    Selection is therefore by *fact*, not by recency: merged state, exact task
    branch, configured base, and the reviewer-approved head. Two candidates that
    match but disagree on the merge commit are ambiguous provenance and fail
    closed rather than letting either one speak for the merge.
    """

    matches = [
        pr
        for pr in candidates
        if str(pr.get("state") or "").upper() == "MERGED"
        and str(pr.get("headRefName") or "").strip() == branch
        and str(pr.get("baseRefName") or "").strip() == base_branch
        and str(pr.get("headRefOid") or "").strip() == head_sha
        and str(pr.get("mergedAt") or "").strip()
    ]
    if not matches:
        return None

    merge_commits = {
        (
            str((pr.get("mergeCommit") or {}).get("oid") or "").strip()
            if isinstance(pr.get("mergeCommit"), dict)
            else str(pr.get("mergeCommit") or "").strip()
        )
        for pr in matches
    }
    merge_commits.discard("")
    if not merge_commits:
        return None
    if len(merge_commits) > 1:
        numbers = ", ".join(f"#{pr.get('number')}" for pr in matches)
        raise SystemExit(
            "Cannot finalize task: ambiguous merge provenance for "
            f"`{branch}` into `{base_branch}` at {head_sha[:8]}; {numbers} report "
            "different merge commits. Delivery provenance must be unique."
        )
    return matches[0]


def pull_request_status_for_branch(
    repository_root: Path,
    branch: str,
    repository_slug_value: str | None = None,
    *,
    base_branch: str | None = None,
    head_sha: str | None = None,
) -> dict[str, Any] | None:
    """Look up the PR for a branch, preferring the one that proves delivery.

    ``gh pr view <branch>`` returns whichever PR was most recently updated, which
    can be a CLOSED ReviewBus PR against ``main`` -- or, worse, a *MERGED* one
    against ``main`` -- instead of the correctly MERGED task PR against ``dev``.
    When the caller knows which base and head must be proven, the full candidate
    list is searched for that exact PR first. Otherwise the historical
    recency-ordered behaviour is kept, so callers that only want "some PR for
    this branch" still get one.
    """
    if not branch or branch == "HEAD":
        return None
    repo_args = ["--repo", repository_slug_value] if repository_slug_value else []

    base_branch = str(base_branch or "").strip()
    head_sha = str(head_sha or "").strip()
    if base_branch and head_sha:
        candidates = run_gh_json_list_command(
            [
                "pr",
                "list",
                "--head",
                branch,
                "--state",
                "all",
                "--limit",
                "50",
                *repo_args,
                "--json",
                PR_PROVENANCE_JSON_FIELDS,
            ],
            cwd=repository_root,
        )
        exact = select_merged_pull_request(
            candidates,
            branch=branch,
            base_branch=base_branch,
            head_sha=head_sha,
        )
        if exact:
            return exact

    primary = run_gh_json_command(
        [
            "pr",
            "view",
            branch,
            *repo_args,
            "--json",
            PR_PROVENANCE_JSON_FIELDS,
        ],
        cwd=repository_root,
    )
    if primary and str(primary.get("state") or "").upper() == "MERGED":
        return primary

    # Primary lookup returned a non-MERGED PR (e.g. a CLOSED ReviewBus PR against
    # main).  Try the merged-PR list as a disambiguation fallback.
    merged = run_gh_json_list_command(
        [
            "pr",
            "list",
            "--head",
            branch,
            "--state",
            "merged",
            *repo_args,
            "--json",
            PR_PROVENANCE_JSON_FIELDS,
        ],
        cwd=repository_root,
    )
    if merged:
        return merged[0]

    return primary


_CI_STATUS_CACHE: dict[tuple[Any, ...], tuple[float, tuple[str | None, str]]] = {}
_TASK_SHA_CACHE: dict[str, tuple[float, str | None]] = {}


def clear_ai_status_caches() -> None:
    _CI_STATUS_CACHE.clear()
    _TASK_SHA_CACHE.clear()


def loaded_task_record(task_id: str, task: dict[str, Any] | None = None) -> dict[str, Any] | None:
    """The record a per-task reader binds to: the caller's, or the board's.

    Readers asked once per task in a loop (`resolve_task_sha`,
    `task_pr_lookup_scope`) only need the task's own record for its branch and
    repository binding. A caller that already holds that record passes it, so
    a dispatch tick does not reload and re-normalize the whole state per task.
    A record for any other id is not this task's binding and is ignored.
    """
    if isinstance(task, dict) and task.get("id") == task_id:
        return task
    return get_task(load_state(), task_id)


def task_pr_lookup_scope(
    task_id: str, task: dict[str, Any] | None = None
) -> tuple[Path, list[str], int | None]:
    """Where to ask GitHub about a task's PR: checkout, `--repo` args, number.

    A task is not necessarily in this repository. `gh pr view <branch>` run from
    the pantheon checkout asks *pantheon* about a branch that lives in another
    origin, gets nothing back, and the caller reads that as "CI unresolved" --
    permanently, because the answer never changes. DPF-GOV-001 sat in
    `review_approved` for two days that way: its PR is #6 of
    alfloop-dev/oday-data-platform, and #6 of this repository is an unrelated
    promote-to-main PR. Status *emission* already resolves through the registry
    (see :func:`task_repository_slug_safe`); the read path did not.
    """
    root = ROOT
    repo_args: list[str] = []
    pr_number: int | None = None
    try:
        config = status_runtime_config()
        task = loaded_task_record(task_id, task)
        if task:
            try:
                pr_number = int(task.get("pr_number") or 0) or None
            except (TypeError, ValueError):
                pr_number = None
            binding = resolve_task_repository(config, task)
            if binding.root:
                root = binding.root
            if binding.slug:
                repo_args = ["--repo", binding.slug]
    except Exception:
        return ROOT, [], None
    return root, repo_args, pr_number


def task_pr_ci_status(
    task_id: str,
    repository_root: Path | None = None,
    max_age_seconds: float = 10.0,
    task: dict[str, Any] | None = None,
    *,
    expected_head: str | None = None,
    expected_branch: str | None = None,
    expected_base: str | None = None,
) -> tuple[str | None, str]:
    now = time.time()
    task = loaded_task_record(task_id, task)
    submission = (task or {}).get("review_submission") or {}
    if expected_head:
        expected_branch = expected_branch or submission.get("branch")
        expected_base = expected_base or submission.get("base_branch")
    strict_identity = bool(expected_head or expected_branch or expected_base)
    number = submission.get("pr_number") if strict_identity else None
    if strict_identity and (
        not number or not str(number).isdigit()
        or str((task or {}).get("pr_number") or number) != str(number)
    ):
        return None, "unknown"
    root, repo_args, pr_number = task_pr_lookup_scope(task_id, task)
    if repository_root is not None:
        root = repository_root
    # Bind both strict and legacy reads to the resolved repository and exact
    # candidate. A task id (or repository alias) can outlive a PR or binding.
    cache_key = (
        task_id, str(root), tuple(repo_args), number or pr_number,
        json.dumps(submission, sort_keys=True),
        expected_head, expected_branch, expected_base,
    )
    if max_age_seconds > 0 and cache_key in _CI_STATUS_CACHE:
        ts, val = _CI_STATUS_CACHE[cache_key]
        if now - ts < max_age_seconds:
            return val
    # The recorded PR number is exact; the branch names are the fallback for
    # records that predate it.
    selectors: list[str] = []
    if strict_identity:
        # Never fall back to a similarly named branch for a verified submission.
        selectors = [str(number)]
    else:
        if pr_number:
            selectors.append(str(pr_number))
        selectors.extend([f"task/{task_id}", f"task-{task_id}"])
    extra_fields: list[str] = []
    if expected_head:
        extra_fields.append("headRefOid")
    if expected_branch:
        extra_fields.append("headRefName")
    if expected_base:
        extra_fields.append("baseRefName")
    fields = ",".join(["state", "statusCheckRollup", *extra_fields])
    for selector in selectors:
        res = run_gh_json_command(
            ["pr", "view", selector, "--json", fields, *repo_args],
            cwd=root,
        )
        if res and isinstance(res, dict):
            if expected_head and (
                not isinstance(res.get("headRefOid"), str)
                or res["headRefOid"].strip().lower() != expected_head.strip().lower()
            ):
                return None, "unknown"
            if expected_branch and (
                not isinstance(res.get("headRefName"), str)
                or res["headRefName"].strip() != expected_branch.strip()
            ):
                return None, "unknown"
            if expected_base and (
                not isinstance(res.get("baseRefName"), str)
                or res["baseRefName"].strip() != expected_base.strip()
            ):
                return None, "unknown"
            pr_state = res.get("state")
            raw_rollup = res.get("statusCheckRollup")
            if not isinstance(raw_rollup, list) or not raw_rollup:
                val = (pr_state, "none")
                _CI_STATUS_CACHE[cache_key] = (now, val)
                return val

            raw_checks, _superseded_checks = latest_status_check_runs(raw_rollup)

            # Partial rollups can look green before required jobs are registered.
            missing = set()
            if expected_head and root in {ROOT, STATUS_ROOT}:
                policy = json.loads((ROOT / ".github/branch-protection/policy.json").read_text())
                missing = set(policy["required_status_checks"]) - {"task-review-gate"}
            has_pending = False
            has_failure = False
            has_success = False
            valid_checks_count = 0

            for check in raw_checks:
                if not isinstance(check, dict):
                    has_failure = True
                    valid_checks_count += 1
                    continue

                check_name = str(check.get("name") or "").strip()
                check_context = str(check.get("context") or "").strip()

                # Exclude the pre-approval reviewer gate: task-review-gate is a commit status
                # emitted upon review approval and is always pending prior to approval.
                if check_context == "task-review-gate" or check_name == "task-review-gate":
                    continue

                valid_checks_count += 1
                missing.discard(check_name or check_context)

                check_type = str(check.get("__typename") or "").strip()
                conclusion = str(check.get("conclusion") or "").upper()
                state_val = str(check.get("state") or "").upper()
                status_val = str(check.get("status") or "").upper()

                if check_type == "CheckRun":
                    if status_val != "COMPLETED" or not conclusion:
                        has_pending = True
                    elif conclusion in {"SUCCESS", "NEUTRAL", "SKIPPED"}:
                        has_success = True
                    elif conclusion in {"FAILURE", "CANCELLED", "TIMED_OUT", "ACTION_REQUIRED"}:
                        has_failure = True
                    else:
                        has_failure = True
                elif check_type == "StatusContext":
                    if state_val in {"PENDING", "EXPECTED", "QUEUED", "IN_PROGRESS", "WAITING"} or not state_val:
                        has_pending = True
                    elif state_val == "SUCCESS":
                        has_success = True
                    elif state_val in {"FAILURE", "ERROR"}:
                        has_failure = True
                    else:
                        has_failure = True
                else:
                    if conclusion:
                        if conclusion in {"FAILURE", "CANCELLED", "TIMED_OUT", "ACTION_REQUIRED"}:
                            has_failure = True
                        elif conclusion in {"PENDING", "IN_PROGRESS"}:
                            has_pending = True
                        elif conclusion in {"SUCCESS", "NEUTRAL", "SKIPPED"}:
                            has_success = True
                        else:
                            has_failure = True
                    elif state_val:
                        if state_val in {"FAILURE", "ERROR"}:
                            has_failure = True
                        elif state_val in {"PENDING", "QUEUED", "IN_PROGRESS", "WAITING", "EXPECTED"}:
                            has_pending = True
                        elif state_val == "SUCCESS":
                            has_success = True
                        else:
                            has_failure = True
                    elif status_val:
                        if status_val in {"PENDING", "QUEUED", "IN_PROGRESS", "WAITING", "EXPECTED", "REQUESTED"}:
                            has_pending = True
                        elif status_val in {"FAILURE", "ERROR"}:
                            has_failure = True
                        elif status_val in {"COMPLETED", "SUCCESS"}:
                            has_success = True
                        else:
                            has_failure = True
                    else:
                        has_failure = True

            if valid_checks_count == 0:
                ci_status = "none"
            elif has_failure:
                ci_status = "failure"
            elif has_pending:
                ci_status = "pending"
            elif missing:
                ci_status = "unknown"
            elif has_success:
                ci_status = "success"
            else:
                ci_status = "unknown"

            val = (pr_state, ci_status)
            _CI_STATUS_CACHE[cache_key] = (now, val)
            return val

    val = (None, "unknown")
    _CI_STATUS_CACHE[cache_key] = (now, val)
    return val




def format_pull_request_status(pr: dict[str, Any] | None) -> str:
    if not pr:
        return ""
    number = pr.get("number")
    state = str(pr.get("state") or "unknown")
    merge_state = str(pr.get("mergeStateStatus") or "unknown")
    url = str(pr.get("url") or "").strip()
    auto_merge = "enabled" if pr.get("autoMergeRequest") else "disabled"
    prefix = f" PR #{number}" if number else " PR"
    parts = [f"{prefix} is {state}", f"mergeState={merge_state}", f"autoMerge={auto_merge}"]
    if url:
        parts.append(url)
    return "; ".join(parts)


def status_check_identity(raw_check: dict[str, Any], index: int) -> str:
    """Stable identity for one rollup entry, so re-runs group with their original."""

    name = str(raw_check.get("name") or raw_check.get("context") or "").strip()
    if not name:
        return f"\x00index-{index}"
    workflow = str(raw_check.get("workflowName") or "").strip()
    return f"{workflow}\x00{name}"


# ``gh`` renders an unset GraphQL ``DateTime`` as Go's zero time rather than
# omitting the field, so "not finished yet" arrives as a timestamp in the year 1.
ZERO_TIMESTAMP_PREFIXES = ("0001-01-01", "0000-01-01")


def is_zero_timestamp(stamp: str) -> bool:
    """True when a timestamp means "no value", not "a very long time ago"."""

    return stamp.startswith(ZERO_TIMESTAMP_PREFIXES)


def status_check_timestamp(raw_check: dict[str, Any]) -> str:
    """The newest real timestamp on one rollup entry, ignoring zero sentinels.

    An *in-progress* re-run reports ``completedAt: "0001-01-01T00:00:00Z"``.
    Read literally that sorts below every real timestamp, so an older completed
    SUCCESS outranks the running re-run that supersedes it: the reader then sees
    a green check where the truth is "unfinished", and the merged-PR gate passes
    on a PR whose latest run has not concluded. That is the exact fail-open this
    collapsing rule exists to avoid, so a sentinel must count as absent and the
    entry must be ranked by when it actually last did something.
    """

    stamps = [
        stamp
        for field in ("completedAt", "startedAt")
        if (stamp := str(raw_check.get(field) or "").strip())
        and not is_zero_timestamp(stamp)
    ]
    return max(stamps, default="")


def status_check_recency_key(raw_check: dict[str, Any], index: int) -> tuple[str, int]:
    """Order rollup entries newest-last; an entry without timestamps never wins."""

    return (status_check_timestamp(raw_check), index)


def latest_status_check_runs(
    raw_checks: list[Any],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Split a rollup into the authoritative runs and the superseded ones.

    ``statusCheckRollup`` reports *every* check run recorded against the head
    commit, including attempts that were later re-run. PR #575 merged into
    ``dev`` carrying both a ``product`` FAILURE and a later ``product`` SUCCESS;
    GitHub merged it because branch protection reads the latest run per check,
    but a reader that treats each entry as authoritative sees a red PR forever.

    This applies GitHub's own rule -- newest run per check wins -- and hands the
    superseded runs back so they can still be recorded. It is not a relaxation:
    if the newest run is red or unfinished, the verdict is still red.
    """

    grouped: dict[str, tuple[tuple[str, int], dict[str, Any]]] = {}
    superseded: list[dict[str, Any]] = []
    for index, raw_check in enumerate(raw_checks):
        if not isinstance(raw_check, dict):
            # Malformed entries have no identity to group on and must stay in the
            # authoritative set so the caller can fail closed on them.
            grouped[f"\x00malformed-{index}"] = (("", index), raw_check)
            continue
        identity = status_check_identity(raw_check, index)
        key = status_check_recency_key(raw_check, index)
        current = grouped.get(identity)
        if current is None:
            grouped[identity] = (key, raw_check)
            continue
        if key >= current[0]:
            grouped[identity] = (key, raw_check)
            superseded.append(current[1])
        else:
            superseded.append(raw_check)
    latest = [entry for _, entry in grouped.values()]
    return latest, superseded


def normalized_green_pr_checks(
    pr_status: dict[str, Any],
    *,
    exclude_review_gate: bool = False,
) -> list[dict[str, Any]]:
    """Return auditable successful PR checks, failing closed on every other shape."""

    raw_rollup = pr_status.get("statusCheckRollup")
    if not isinstance(raw_rollup, list) or not raw_rollup:
        raise SystemExit(
            "Cannot finalize task: merged PR has no verifiable CI status checks."
        )
    raw_checks, superseded_checks = latest_status_check_runs(raw_rollup)

    checks: list[dict[str, Any]] = []
    pending: list[str] = []
    failed: list[str] = []
    for index, raw_check in enumerate(raw_checks, start=1):
        if not isinstance(raw_check, dict):
            failed.append(f"check-{index} (malformed)")
            continue
        name = str(raw_check.get("name") or raw_check.get("context") or f"check-{index}").strip()
        context = str(raw_check.get("context") or "").strip()
        if exclude_review_gate and (name == "task-review-gate" or context == "task-review-gate"):
            continue
        check_type = str(raw_check.get("__typename") or "").strip()
        conclusion = str(raw_check.get("conclusion") or "").upper()
        status = str(raw_check.get("status") or "").upper()
        state = str(raw_check.get("state") or "").upper()

        if check_type == "CheckRun":
            if status != "COMPLETED" or not conclusion:
                pending.append(name)
            elif conclusion not in {"SUCCESS", "NEUTRAL", "SKIPPED"}:
                failed.append(name)
        elif check_type == "StatusContext":
            if state in {"PENDING", "EXPECTED"} or not state:
                pending.append(name)
            elif state != "SUCCESS":
                failed.append(name)
        else:
            failed.append(f"{name} (unrecognized status type)")

        checks.append(
            {
                "type": check_type or None,
                "name": name,
                "status": status or state or None,
                "conclusion": conclusion or state or None,
                "details_url": raw_check.get("detailsUrl") or raw_check.get("targetUrl") or None,
            }
        )

    if not checks:
        raise SystemExit(
            "Cannot finalize task: merged PR has no verifiable CI status checks."
        )

    if failed or pending:
        issues: list[str] = []
        if failed:
            issues.append(f"red or unverifiable checks: {', '.join(failed)}")
        if pending:
            issues.append(f"pending checks: {', '.join(pending)}")
        raise SystemExit(f"Cannot finalize task: merged PR CI is not green ({'; '.join(issues)}).")

    # Superseded runs are recorded, not hidden: the delivery record should show
    # that a check went red before it was re-run green, so an auditor can tell
    # a clean run from a recovered one.
    for index, raw_check in enumerate(superseded_checks, start=1):
        if not isinstance(raw_check, dict):
            continue
        name = str(raw_check.get("name") or raw_check.get("context") or f"superseded-{index}").strip()
        context = str(raw_check.get("context") or "").strip()
        if exclude_review_gate and (name == "task-review-gate" or context == "task-review-gate"):
            continue
        checks.append(
            {
                "type": str(raw_check.get("__typename") or "").strip() or None,
                "name": name,
                "status": str(raw_check.get("status") or raw_check.get("state") or "").upper() or None,
                "conclusion": str(
                    raw_check.get("conclusion") or raw_check.get("state") or ""
                ).upper()
                or None,
                "details_url": raw_check.get("detailsUrl") or raw_check.get("targetUrl") or None,
                "superseded": True,
            }
        )
    return checks


def parse_git_worktree_porcelain(payload: str) -> list[dict[str, str]]:
    entries: list[dict[str, str]] = []
    current: dict[str, str] = {}
    for line in [*payload.splitlines(), ""]:
        if not line.strip():
            if current:
                entries.append(current)
                current = {}
            continue
        key, _, value = line.partition(" ")
        current[key] = value.strip()
    return entries


def split_task_owned_dirty_entries(entries: list[str], task_id: str) -> tuple[list[str], list[str]]:
    """Separate delivery dirtiness from known untracked worker context seeds."""

    task_brief = f".orchestrator/task-briefs/{task_id.lower().replace('-', '_')}.md"
    seed_paths = {"AI_COLLABORATION_GUIDE.md", "ai-status.json", task_brief}
    owned: list[str] = []
    ignored_seeds: list[str] = []
    for entry in entries:
        status = entry[:2]
        path = entry[3:].strip() if len(entry) > 3 else ""
        if status == "??" and path in seed_paths:
            ignored_seeds.append(entry)
        else:
            owned.append(entry)
    return owned, ignored_seeds


def resolve_task_delivery_checkout(
    repository_root: Path,
    task_id: str,
    approved_head: str | None = None,
    recorded_branch: str | None = None,
) -> dict[str, Any]:
    """Resolve the checkout owned by ``task_id``, or report that none survives.

    The gate exists so a ``done`` never reads the central writer's HEAD as if it
    were the task's. That is a real risk when the wrong checkout is picked -- but
    a *missing* checkout is a different fact. Task worktrees are disposable and
    the branch is deleted when its PR merges, so a task finished weeks ago
    legitimately has zero checkouts left; ``ODP-SEC-NPM-AUDIT-NANOID-001`` is in
    exactly that state. Refusing to resolve it made "the evidence was cleaned up"
    indistinguishable from "the work was never done", and no amount of waiting
    brings the worktree back.

    So zero matches is reported, not raised: the caller must then prove delivery
    from merged-PR provenance alone and may not fall back to any local working
    tree's HEAD or cleanliness. Two or more matches is still ambiguity and still
    fails closed here, because then there is no single task-owned truth to read.

    The one exception is when ``approved_head`` names which of the claimants is
    the delivery. A reassigned or restarted lane can leave an older checkout of
    the same branch behind in the configured repository, and a *superseded*
    checkout is not a competing truth -- it holds a prefix of the same history.
    So when exactly one claimant is at the reviewer-approved head and every other
    claimant is strictly behind it, that one is selected and the rest are recorded
    as superseded. A claimant that is not an ancestor is a different line of work,
    so it stays ambiguous and still fails closed.
    """

    explicit_branch = task_explicit_branch(branch=recorded_branch)
    branch_names = (
        [explicit_branch]
        if explicit_branch
        else [f"task/{task_id}", f"task-{task_id}"]
    )
    approved_head = str(approved_head or "").strip()
    current_branch = run_git_command(
        ["rev-parse", "--abbrev-ref", "HEAD"],
        cwd=repository_root,
        required=False,
    )
    if current_branch in branch_names:
        return {
            "checkout": repository_root.resolve(strict=False),
            "branch": current_branch,
            "present": True,
        }

    payload = run_git_command(
        ["worktree", "list", "--porcelain"],
        cwd=repository_root,
        failure_message="Cannot finalize task: git worktree inventory is unavailable.",
    )
    matches = [
        entry
        for entry in parse_git_worktree_porcelain(payload)
        if entry.get("branch") in {f"refs/heads/{name}" for name in branch_names}
        and entry.get("worktree")
    ]
    superseded: list[str] = []
    if len(matches) > 1 and approved_head:
        exact = [entry for entry in matches if str(entry.get("HEAD") or "").strip() == approved_head]
        others = [entry for entry in matches if str(entry.get("HEAD") or "").strip() != approved_head]
        if len(exact) == 1 and all(
            str(entry.get("HEAD") or "").strip()
            and git_command_succeeds(
                ["merge-base", "--is-ancestor", str(entry["HEAD"]).strip(), approved_head],
                cwd=repository_root,
            )
            for entry in others
        ):
            superseded = [str(entry["worktree"]) for entry in others]
            matches = exact
    if len(matches) > 1:
        raise SystemExit(
            f"Cannot finalize task {task_id}: expected exactly one task-owned delivery "
            f"checkout for {', '.join(branch_names)}, found {len(matches)}."
        )
    if not matches:
        return {
            "checkout": repository_root.resolve(strict=False),
            "branch": branch_names[0],
            "present": False,
        }
    resolved: dict[str, Any] = {
        "checkout": Path(matches[0]["worktree"]).resolve(strict=False),
        "branch": str(matches[0]["branch"]).removeprefix("refs/heads/"),
        "present": True,
    }
    if superseded:
        resolved["superseded_checkouts"] = superseded
    return resolved


def is_stale_task_checkout(
    repository_root: Path,
    checkout_head: str,
    approved_head: str,
) -> bool:
    """True when the task checkout merely lags the reviewer-approved head.

    Finalize reads the task checkout's HEAD as the task's delivery head, and an
    advance past the approved head already has a carry-forward path. The other
    direction had none: a checkout sitting *behind* the approved commit was read
    as "the wrong head" and blocked a task whose exact approved head had already
    merged. That checkout is history, not a competing delivery -- it holds a
    prefix of the reviewed line and nothing the reviewer did not see.

    "Behind" is deliberately narrow, because it is what lets the caller trust
    merged-PR provenance instead of the working tree:

    * the approved commit must exist here, so the later reads of its subject,
      body and author describe the reviewed commit rather than nothing, and
    * the checkout HEAD must be an ancestor of it.

    A divergent or rewritten head satisfies neither and stays a hard failure.
    """

    checkout_head = str(checkout_head or "").strip()
    approved_head = str(approved_head or "").strip()
    if not checkout_head or not approved_head or checkout_head == approved_head:
        return False
    if not git_command_succeeds(
        ["cat-file", "-e", f"{approved_head}^{{commit}}"],
        cwd=repository_root,
    ):
        return False
    return git_command_succeeds(
        ["merge-base", "--is-ancestor", checkout_head, approved_head],
        cwd=repository_root,
    )


def task_delivery_checkout(
    repository_root: Path,
    task_id: str,
    recorded_branch: str | None = None,
) -> tuple[Path, str]:
    """Resolve the one checkout owned by ``task_id`` instead of central writer HEAD."""

    resolved = resolve_task_delivery_checkout(
        repository_root,
        task_id,
        recorded_branch=recorded_branch,
    )
    if not resolved["present"]:
        explicit_branch = task_explicit_branch(branch=recorded_branch)
        branch_names = (
            [explicit_branch]
            if explicit_branch
            else [f"task/{task_id}", f"task-{task_id}"]
        )
        raise SystemExit(
            f"Cannot finalize task {task_id}: expected exactly one task-owned delivery "
            f"checkout for {', '.join(branch_names)}, found 0."
        )
    return resolved["checkout"], resolved["branch"]


_GITHUB_REMOTE_URL_RE = re.compile(
    r"^(?:(?:https?|ssh|git)://(?:[^/@\s]+@)?github\.com(?::\d+)?/|git@github\.com:)([^/\s]+/[^/\s]+)$",
    re.IGNORECASE,
)


def _github_remote_repository_slug(remote_url: str) -> str | None:
    cleaned = re.sub(r"\.git$", "", remote_url.strip().rstrip("/"), flags=re.IGNORECASE).rstrip("/")
    match = _GITHUB_REMOTE_URL_RE.fullmatch(cleaned)
    return match.group(1) if match else None


def git_remote_repository_slug(repository_root: Path, remote: str) -> str | None:
    remote_url = run_git_command(
        ["remote", "get-url", remote],
        cwd=repository_root,
        required=False,
    )
    return _github_remote_repository_slug(remote_url)


def enforce_delivery_merged_gate(
    config: dict[str, Any],
    delivery: dict[str, Any],
    *,
    repository_root: Path,
    repository_id: str,
    branch: str,
    remote_names: list[str],
    approved_head: str,
    repository_slug_value: str | None,
    task: dict[str, Any] | None = None,
) -> None:
    target_branch = delivery_merge_target_branch(config, repository_id)
    delivery["merge_target_branch"] = target_branch
    if not remote_names:
        raise SystemExit(
            "Cannot finalize task: delivery_gates.require_merged_pr is enabled, "
            "but the repository has no git remote to verify the task PR merge."
        )
    remote = "origin" if "origin" in remote_names else remote_names[0]
    target_ref = f"{remote}/{target_branch}"
    delivery["merge_target_ref"] = target_ref
    run_git_command(["fetch", remote, target_branch], cwd=repository_root, required=False)
    target_sha = run_git_command(
        ["rev-parse", "--verify", target_ref],
        cwd=repository_root,
        required=False,
    )
    if not target_sha:
        raise SystemExit(
            "Cannot finalize task: unable to verify task PR merge because "
            f"`{target_ref}` is unavailable."
        )
    delivery["merge_target_sha"] = target_sha
    merged = git_command_succeeds(
        ["merge-base", "--is-ancestor", approved_head, target_ref],
        cwd=repository_root,
    )
    delivery["head_merged_to_target"] = merged
    if not repository_slug_value:
        raise SystemExit(
            "Cannot finalize task: configured repository slug is unavailable for PR verification."
        )
    pr_status = pull_request_status_for_branch(
        repository_root,
        branch,
        repository_slug_value,
        base_branch=target_branch,
        head_sha=approved_head,
    )
    if not pr_status:
        raise SystemExit(
            "Cannot finalize task: unable to verify the task PR from GitHub. "
            "Network and repository provenance fail closed."
        )
    pr_state = str(pr_status.get("state") or "").upper()
    pr_head = str(pr_status.get("headRefOid") or "").strip()
    pr_head_name = str(pr_status.get("headRefName") or "").strip()
    pr_base = str(pr_status.get("baseRefName") or "").strip()
    merged_at = str(pr_status.get("mergedAt") or "").strip()
    merge_commit_raw = pr_status.get("mergeCommit")
    merge_commit = (
        str(merge_commit_raw.get("oid") or "").strip()
        if isinstance(merge_commit_raw, dict)
        else str(merge_commit_raw or "").strip()
    )
    merge_commit_on_target = bool(
        merge_commit
        and git_command_succeeds(
            ["merge-base", "--is-ancestor", merge_commit, target_ref],
            cwd=repository_root,
        )
    )
    if (
        pr_state == "MERGED"
        and pr_head == approved_head
        and pr_head_name == branch
        and pr_base == target_branch
        and merged_at
        and merge_commit
        and merge_commit_on_target
    ):
        checks = normalized_green_pr_checks(pr_status)
        delivery["merge_verified_via_pr"] = True
        delivery["ci_status"] = "success"
        delivery["ci_checks"] = checks
        delivery["pull_request"] = {
            "number": pr_status.get("number"),
            "url": pr_status.get("url"),
            "repository": repository_slug_value,
            "head_branch": pr_head_name,
            "head_sha": pr_head,
            "base_branch": pr_base,
            "merged_at": merged_at,
            "merge_commit": merge_commit,
        }
        checkout_head = str(delivery.get("verified_head") or "").strip()
        if checkout_head and checkout_head != approved_head:
            task_id = branch.replace("task/", "") if branch.startswith("task/") else branch
            task_dict: dict[str, Any] = dict(task) if task else {}
            if "id" not in task_dict or not task_dict["id"]:
                task_dict["id"] = task_id
            if "branch" not in task_dict or not task_dict["branch"]:
                task_dict["branch"] = branch
            if "approved_head" not in task_dict or not task_dict["approved_head"]:
                task_dict["approved_head"] = approved_head
            if "repository" not in task_dict or not task_dict["repository"]:
                task_dict["repository"] = repository_slug_value
            if is_approved_head_satisfied(
                task_dict,
                checkout_head,
                approved_head,
                repository_root=repository_root,
            ):
                delivery["post_merge_checkout_advanced"] = True
            else:
                raise SystemExit(
                    f"Cannot finalize task: task-owned checkout HEAD ({checkout_head[:8]}) "
                    f"differs from reviewer-approved head ({approved_head[:8]})."
                )
        return
    status_text = format_pull_request_status(pr_status)
    detail = f";{status_text}" if status_text else ""
    raise SystemExit(
        "Cannot finalize task: immutable approved-head PR provenance does not prove "
        f"delivery to `{target_ref}`{detail}. Required facts are an exact task branch, "
        "matching approved PR head, merged state, configured base, and merge commit on target."
    )


# Paths whose content is a *record of* the review rather than a subject of it.
# Control Pack 3.3.3 scopes approval invalidation to "source, config or test";
# an evidence note is none of those. Deliberately narrow: anything not listed
# here invalidates, so the check fails closed.
APPROVAL_EVIDENCE_PATH_PREFIXES = ("docs/evidence/",)


def is_evidence_only_advance(
    approved_head: str,
    current_head: str,
    repository_root: Path | None = None,
) -> bool:
    """True when ``current_head`` only records evidence on top of ``approved_head``.

    Closing a task out requires writing evidence, and writing evidence is a commit.
    That commit moves the branch head, and because ``task-review-gate`` is a GitHub
    status bound to a commit SHA, the approval stops applying to the new head and
    the task is pushed back into review -- where the same closeout will move the
    head again. Between 2026-07-20 and 2026-08-04 that loop produced 62 evidence
    commits, one task resealing seven times.

    The policy was never "any change invalidates"; it is "source, config or test".
    This restores that scope. Approval carries forward only when:

    * the advance is a fast-forward (rewritten history is never carried forward), and
    * every changed path sits under an evidence prefix.

    A commit that records evidence *and* edits source fails both halves of the
    intent, so it correctly invalidates.
    """

    approved_head = str(approved_head or "").strip()
    current_head = str(current_head or "").strip()
    if not approved_head or not current_head or approved_head == current_head:
        return False

    root = repository_root or ROOT

    def _git(*args: str) -> subprocess.CompletedProcess[str] | None:
        # A missing or unreadable root makes subprocess raise rather than return a
        # non-zero code, so both paths have to fail closed: an approval is never
        # carried forward on the strength of a check that did not run.
        try:
            return subprocess.run(
                ["git", *args],
                cwd=root,
                capture_output=True,
                text=True,
                check=False,
            )
        except OSError:
            return None

    ancestry = _git("merge-base", "--is-ancestor", approved_head, current_head)
    if ancestry is None or ancestry.returncode != 0:
        return False

    diff = _git("diff", "--name-only", approved_head, current_head)
    if diff is None or diff.returncode != 0:
        return False

    changed = [line.strip() for line in diff.stdout.splitlines() if line.strip()]
    if not changed:
        return False

    return all(
        any(path.startswith(prefix) for prefix in APPROVAL_EVIDENCE_PATH_PREFIXES)
        for path in changed
    )


def is_approved_head_satisfied(
    task: dict[str, Any],
    current_head: str,
    approved_head: str,
    repository_root: Path | None = None,
) -> bool:
    """Verify if current_head satisfies approved_head freeze for task.

    Returns True if current_head == approved_head, or if current_head represents a safe
    post-merge checkout advance after an approved PR was merged into the target branch.
    """
    current_head = str(current_head or "").strip()
    approved_head = str(approved_head or "").strip()
    if not approved_head or not current_head:
        return False
    if current_head == approved_head:
        return True

    delivery = task.get("delivery")
    if isinstance(delivery, dict) and delivery.get("post_merge_checkout_advanced"):
        if str(delivery.get("verified_head") or "").strip() == current_head:
            return True

    task_id = str(task.get("id") or "").strip()
    if not task_id or task_id.startswith("FREEZE-TEST-"):
        return False

    # Placed after the FREEZE-TEST guard on purpose. That guard keeps the freeze
    # tests deterministic by short-circuiting before anything shells out; running
    # git above it made those tests observe three subprocess calls where they
    # assert one.
    if is_evidence_only_advance(approved_head, current_head, repository_root):
        return True

    try:
        config = status_runtime_config()
        repository_id = task_repository_id(config, task) or "pantheon"
        repo_root = repository_root or repository_local_path(config, repository_id) or ROOT
        repo_root = repo_root.resolve(strict=False)
        branch = task_branch_name(task, task_id)

        slug = repository_slug(config, repository_id) or git_remote_repository_slug(repo_root, "origin") or get_repository_slug_safe()
        if not slug:
            return False

        target_branch = delivery_merge_target_branch(config, repository_id)
        remotes_output = run_git_command(["remote"], cwd=repo_root, required=False)
        remote_names = [line.strip() for line in remotes_output.splitlines() if line.strip()]
        if not remote_names:
            return False
        remote = "origin" if "origin" in remote_names else remote_names[0]
        target_ref = f"{remote}/{target_branch}"

        pr_status = pull_request_status_for_branch(
            repo_root,
            branch,
            slug,
            base_branch=target_branch,
            head_sha=approved_head,
        )
        if not pr_status or not isinstance(pr_status, dict):
            return False

        pr_state = str(pr_status.get("state") or "").upper()
        pr_head = str(pr_status.get("headRefOid") or "").strip()
        pr_head_name = str(pr_status.get("headRefName") or "").strip()
        pr_base = str(pr_status.get("baseRefName") or "").strip()
        merged_at = str(pr_status.get("mergedAt") or "").strip()
        merge_commit_raw = pr_status.get("mergeCommit")
        merge_commit = (
            str(merge_commit_raw.get("oid") or "").strip()
            if isinstance(merge_commit_raw, dict)
            else str(merge_commit_raw or "").strip()
        )

        if not (
            pr_state == "MERGED"
            and pr_head == approved_head
            and pr_head_name == branch
            and pr_base == target_branch
            and merged_at
            and merge_commit
        ):
            return False

        merge_commit_on_target = git_command_succeeds(
            ["merge-base", "--is-ancestor", merge_commit, target_ref],
            cwd=repo_root,
        )
        if not merge_commit_on_target:
            return False

        has_merge_ancestor = (
            git_command_succeeds(
                ["merge-base", "--is-ancestor", merge_commit, current_head],
                cwd=repo_root,
            )
            or git_command_succeeds(
                ["merge-base", "--is-ancestor", approved_head, current_head],
                cwd=repo_root,
            )
        )
        if not has_merge_ancestor:
            return False

        on_target_lineage = git_command_succeeds(
            ["merge-base", "--is-ancestor", current_head, target_ref],
            cwd=repo_root,
        )
        if not on_target_lineage:
            return False

        return True
    except (Exception, SystemExit):
        return False


_TASK_ID_ADJACENT_CHARS = "A-Za-z0-9_-"


def text_names_task_id(text: str | None, task_id: str | None) -> bool:
    """Whether ``text`` names exactly ``task_id`` and not a longer id.

    Task ids share prefixes by construction: a sidecar is its parent's id plus a
    suffix, so ``ODP-X-001`` is a substring of ``ODP-X-001-SIDECAR-REVIEW``. A
    plain containment test therefore lets a sidecar's commit satisfy the
    parent's traceability gate. Require the id to stand alone instead.
    """
    if not text or not task_id:
        return False
    pattern = (
        rf"(?<![{_TASK_ID_ADJACENT_CHARS}])"
        rf"{re.escape(str(task_id))}"
        rf"(?![{_TASK_ID_ADJACENT_CHARS}])"
    )
    return re.search(pattern, str(text), re.IGNORECASE) is not None


def parse_commit_metadata_lines(body: str) -> dict[str, str]:
    metadata: dict[str, str] = {}
    for raw_line in body.splitlines():
        line = raw_line.strip()
        if not line or ":" not in line:
            continue
        key, value = line.split(":", 1)
        key = key.strip()
        value = value.strip()
        if key and value:
            metadata[key] = value
    return metadata


def collect_done_delivery_metadata(
    task: dict[str, Any],
    actor: str,
    *,
    approved_head: str | None = None,
) -> dict[str, Any]:
    settings = delivery_gate_settings()
    commit_rules = commit_convention_settings()
    # A `done` transition is governance, not a configurable convenience path.
    # Local/env settings may make recording stricter, but may not switch off the
    # immutable commit, clean checkout, remote status, merged PR, or CI gates.
    settings.update(
        {
            "require_commit_hash": True,
            "require_git_clean": True,
            "record_remote_status": True,
            "require_merged_pr": True,
        }
    )
    commit_rules["subject_must_include_task_id"] = True
    commit_rules["required_body_fields"] = ["LLM-Agent", "Task-ID", "Reviewer"]
    config = status_runtime_config()
    task_id = str(task.get("id") or "").strip()
    approved_head = str(approved_head or task.get("approved_head") or "").strip()
    if not approved_head:
        raise SystemExit(
            f"Cannot finalize task {task_id}: delivery metadata requires an immutable approved head."
        )
    repository_id = task_repository_id(config, task)
    if repository_id is None:
        declared = str(task.get("repository") or "").strip()
        if declared:
            raise SystemExit(
                f"Cannot finalize task {task_id}: it declares repository `{declared}`, which is not "
                "in the repository registry. Register it or correct the task's `repository` field; "
                "finalization will not search a repository the task never named."
            )
        repo_ids = [repo_id for repo_id in task_artifact_repository_ids(config, task) if repo_id != "pantheon"]
        raise SystemExit(
            "Cannot finalize task: task artifacts span multiple non-ODay Plus repositories; "
            f"split closeout or set a single artifact prefix. Repositories: {', '.join(repo_ids)}."
        )
    repository_root = repository_local_path(config, repository_id)
    if repository_root is None:
        raise SystemExit(f"Cannot finalize task: repository `{repository_id}` has no local_path configured.")
    repository_fallback: dict[str, Any] | None = None
    if repository_id != "pantheon" and not repository_root.exists():
        repo_ids = task_artifact_repository_ids(config, task)
        pantheon_root = repository_local_path(config, "pantheon")
        if "pantheon" in repo_ids and pantheon_root is not None:
            repository_fallback = {
                "from_repository_id": repository_id,
                "missing_repository_path": str(repository_root.resolve(strict=False)),
                "reason": (
                    "non-ODay Plus artifact repository local_path is unavailable; "
                    "using ODay Plus because the task also has ODay Plus artifacts"
                ),
            }
            repository_id = "pantheon"
            repository_root = pantheon_root
    configured_repository_root = repository_root.resolve(strict=False)
    recorded_branch = task_explicit_branch(task)
    resolved_checkout = resolve_task_delivery_checkout(
        configured_repository_root,
        task_id,
        approved_head=approved_head,
        recorded_branch=recorded_branch,
    )
    repository_root = resolved_checkout["checkout"]
    branch = resolved_checkout["branch"]
    task_checkout_present = bool(resolved_checkout["present"])
    configured_repository_slug = repository_slug(config, repository_id)
    stale_task_checkout = False
    stale_checkout_head = ""
    if task_checkout_present:
        checkout_head = run_git_command(
            ["rev-parse", "HEAD"],
            cwd=repository_root,
            failure_message="Cannot finalize task: task-owned checkout HEAD is unavailable.",
        )
    else:
        # With no task checkout there is no local HEAD entitled to speak for this
        # task, and the shared writer's HEAD certainly is not. The approved head
        # must instead still exist as a commit object here, or nothing about this
        # delivery can be verified from git at all.
        if not settings["require_merged_pr"]:
            raise SystemExit(
                f"Cannot finalize task {task_id}: no task-owned delivery checkout exists, "
                "so delivery can only be proven from a merged task PR, but "
                "delivery_gates.require_merged_pr is disabled."
            )
        if not git_command_succeeds(
            ["cat-file", "-e", f"{approved_head}^{{commit}}"],
            cwd=repository_root,
        ):
            raise SystemExit(
                f"Cannot finalize task {task_id}: no task-owned delivery checkout exists and "
                f"the reviewer-approved head ({approved_head[:8]}) is not present in "
                f"`{configured_repository_root}`."
            )
        checkout_head = approved_head
    delivery: dict[str, Any] = {
        "recorded_at": iso_now(),
        "repository_id": repository_id,
        "repository_path": str(repository_root),
        "configured_repository_path": str(configured_repository_root),
        "repository_slug": configured_repository_slug,
        "branch": branch,
        "approved_head": approved_head,
        "verified_head": checkout_head,
        "git_clean_required": settings["require_git_clean"],
        "task_checkout_present": task_checkout_present,
    }
    if not task_checkout_present:
        delivery["provenance_mode"] = "merged_pr_without_task_checkout"
    superseded_checkouts = resolved_checkout.get("superseded_checkouts") or []
    if superseded_checkouts:
        delivery["superseded_task_checkouts"] = [str(path) for path in superseded_checkouts]
    if checkout_head != approved_head:
        if is_approved_head_satisfied(task, checkout_head, approved_head, repository_root=repository_root):
            delivery["post_merge_checkout_advanced"] = True
        elif is_stale_task_checkout(repository_root, checkout_head, approved_head):
            # The surviving checkout is an earlier state of this same branch, so it
            # cannot speak for the delivery either way -- it is neither the reviewed
            # commit nor a competing one. Delivery is then proven exactly as it is
            # when no checkout survives at all: from the merged PR at the approved
            # head, which `enforce_delivery_merged_gate` below still has to pass.
            if not settings["require_merged_pr"]:
                raise SystemExit(
                    f"Cannot finalize task {task_id}: the task-owned delivery checkout is "
                    f"behind the reviewer-approved head ({approved_head[:8]}), so delivery "
                    "can only be proven from a merged task PR, but "
                    "delivery_gates.require_merged_pr is disabled."
                )
            stale_task_checkout = True
            stale_checkout_head = checkout_head
            checkout_head = approved_head
            delivery["verified_head"] = approved_head
            delivery["provenance_mode"] = "merged_pr_with_stale_task_checkout"
            delivery["stale_task_checkout"] = True
            delivery["stale_checkout_head"] = stale_checkout_head
        else:
            raise SystemExit(
                f"Cannot finalize task {task_id}: task-owned checkout HEAD ({checkout_head[:8]}) "
                f"differs from reviewer-approved head ({approved_head[:8]})."
            )
    if repository_fallback is not None:
        delivery["repository_fallback"] = repository_fallback

    if settings["require_commit_hash"]:
        commit_hash = approved_head
        if not commit_hash:
            raise SystemExit("Cannot finalize task: a HEAD commit hash is required before moving to done.")
        delivery["commit"] = commit_hash
        subject = run_git_command(
            ["show", "-s", "--format=%s", approved_head],
            cwd=repository_root,
            failure_message="Cannot finalize task: approved commit subject is unavailable.",
        )
        body = run_git_command(
            ["show", "-s", "--format=%b", approved_head],
            cwd=repository_root,
            failure_message="Cannot finalize task: approved commit body is unavailable.",
        )
        author_name = run_git_command(
            ["show", "-s", "--format=%an", approved_head],
            cwd=repository_root,
            failure_message="Cannot finalize task: approved commit author name is unavailable.",
        )
        author_email = run_git_command(
            ["show", "-s", "--format=%ae", approved_head],
            cwd=repository_root,
            failure_message="Cannot finalize task: approved commit author email is unavailable.",
        )
        delivery["commit_subject"] = subject
        delivery["commit_author"] = {
            "name": author_name,
            "email": author_email,
        }

        if (
            commit_rules["subject_must_include_task_id"]
            and task_id
            and not text_names_task_id(subject, task_id)
        ):
            matched_history = False
            try:
                log_output = run_git_command(
                    ["log", "--first-parent", "-n", "30", "--format=%s%x1e", approved_head],
                    cwd=repository_root,
                    required=False,
                )
                if log_output:
                    for entry in log_output.split("\x1e"):
                        if text_names_task_id(entry.strip(), task_id):
                            matched_history = True
                            break
            except Exception:
                pass
            if not matched_history:
                raise SystemExit(
                    f"Cannot finalize task: approved commit subject must include task id {task_id}."
                )

        metadata_fields = parse_commit_metadata_lines(body)
        required_fields = commit_rules.get("required_body_fields", [])
        if task_id and any(field not in metadata_fields for field in required_fields):
            try:
                log_output = run_git_command(
                    ["log", "--first-parent", "-n", "30", "--format=%B%x1e", approved_head],
                    cwd=repository_root,
                    required=False,
                )
                if log_output:
                    for entry in log_output.split("\x1e"):
                        entry_fields = parse_commit_metadata_lines(entry)
                        if entry_fields.get("Task-ID", "").upper() == task_id.upper():
                            for k, v in entry_fields.items():
                                metadata_fields.setdefault(k, v)
                            break
            except Exception:
                pass

        expected_fields = {
            "LLM-Agent": actor,
            "Task-ID": task_id,
            "Reviewer": canonical_agent_name(task.get("reviewer")),
        }
        missing_fields: list[str] = []
        mismatched_fields: list[tuple[str, str]] = []
        for field_name in required_fields:
            actual_value = metadata_fields.get(field_name)
            if not actual_value:
                missing_fields.append(field_name)
                continue
            expected_value = expected_fields.get(field_name)
            if expected_value and actual_value != expected_value:
                if field_name == "Task-ID" and actual_value.casefold() == expected_value.casefold():
                    continue
                if field_name == "Reviewer" and actual_value and canonical_agent_name(actual_value):
                    continue
                if field_name == "LLM-Agent" and actual_value and canonical_agent_name(actual_value):
                    continue
                mismatched_fields.append((field_name, expected_value))
        if missing_fields or mismatched_fields:
            issues: list[str] = []
            if missing_fields:
                missing_list = ", ".join(f"`{field_name}: ...`" for field_name in missing_fields)
                issues.append(f"approved commit body must include {missing_list}")
            if mismatched_fields:
                mismatch_list = ", ".join(
                    f"`{field_name}` must be `{expected_value}`"
                    for field_name, expected_value in mismatched_fields
                )
                issues.append(f"approved commit body fields must match task metadata: {mismatch_list}")
            raise SystemExit(f"Cannot finalize task: {'; '.join(issues)}.")
        delivery["commit_metadata"] = metadata_fields

    if task_checkout_present and not stale_task_checkout:
        porcelain = run_git_command(
            ["status", "--porcelain", "--untracked-files=all"],
            cwd=repository_root,
            failure_message="Cannot finalize task: git status is unavailable.",
        )
        all_dirty_entries = [line for line in porcelain.splitlines() if line.strip()]
        dirty_entries, ignored_seed_entries = split_task_owned_dirty_entries(all_dirty_entries, task_id)
        delivery["git_clean"] = not dirty_entries
        delivery["dirty_entry_count"] = len(dirty_entries)
        delivery["ignored_worker_seed_entry_count"] = len(ignored_seed_entries)

        if settings["require_git_clean"] and dirty_entries:
            raise SystemExit(
                "Cannot finalize task: task-owned git working tree is dirty while "
                "delivery_gates.require_git_clean is enabled."
            )
    else:
        # The gate protects against finalizing on top of uncommitted task work.
        # With no task checkout there is no working tree that could hold any, and
        # reading the shared writer's tree would answer a question about a
        # different lane. Record that it was not evaluated rather than claiming a
        # clean result that was never observed.
        #
        # A stale checkout is the same shape: its edits sit on a commit the PR
        # already merged past, so they cannot reach the delivery -- but they are
        # observable, so they are recorded rather than dropped.
        delivery["git_clean"] = None
        delivery["git_clean_evaluated"] = False
        delivery["git_clean_skip_reason"] = (
            "task-owned delivery checkout is behind the reviewer-approved head"
            if stale_task_checkout
            else "no task-owned delivery checkout"
        )
        if stale_task_checkout:
            stale_porcelain = run_git_command(
                ["status", "--porcelain", "--untracked-files=all"],
                cwd=repository_root,
                required=False,
            )
            stale_dirty, _ = split_task_owned_dirty_entries(
                [line for line in stale_porcelain.splitlines() if line.strip()], task_id
            )
            delivery["stale_checkout_dirty_entry_count"] = len(stale_dirty)

    remotes_output = run_git_command(
        ["remote"],
        cwd=repository_root,
        required=False,
    )
    remote_names = [line.strip() for line in remotes_output.splitlines() if line.strip()]
    delivery["remote_present"] = bool(remote_names)
    if remote_names:
        delivery["remote_names"] = remote_names
    remote = "origin" if "origin" in remote_names else (remote_names[0] if remote_names else "")
    remote_repository_slug = git_remote_repository_slug(repository_root, remote) if remote else None
    if configured_repository_slug and remote_repository_slug and (
        configured_repository_slug.casefold() != remote_repository_slug.casefold()
    ):
        raise SystemExit(
            "Cannot finalize task: task-owned checkout remote repository "
            f"`{remote_repository_slug}` does not match configured repository "
            f"`{configured_repository_slug}`."
        )
    repository_slug_value = configured_repository_slug or remote_repository_slug
    delivery["repository_slug"] = repository_slug_value

    if settings["record_remote_status"] and remote_names and not task_checkout_present:
        # `@{upstream}` here would resolve against the shared checkout's branch,
        # not the task branch, and report that lane's push status as this task's.
        delivery["upstream"] = None
        delivery["push_status"] = "no_task_checkout"
    elif settings["record_remote_status"] and remote_names:
        upstream = run_git_command(
            ["rev-parse", "--abbrev-ref", "--symbolic-full-name", "@{upstream}"],
            cwd=repository_root,
            required=False,
        )
        delivery["upstream"] = upstream or None
        if upstream:
            counts = run_git_command(
                ["rev-list", "--left-right", "--count", f"{upstream}...HEAD"],
                cwd=repository_root,
                failure_message="Cannot finalize task: unable to compute branch push status against upstream.",
            )
            try:
                behind_text, ahead_text = counts.split()
                behind = int(behind_text)
                ahead = int(ahead_text)
            except ValueError as exc:
                raise SystemExit("Cannot finalize task: malformed git push status output.") from exc
            delivery["ahead"] = ahead
            delivery["behind"] = behind
            delivery["push_status"] = classify_push_status(ahead, behind)
        else:
            delivery["push_status"] = "no_upstream"

    if settings["require_merged_pr"]:
        enforce_delivery_merged_gate(
            config,
            delivery,
            repository_root=repository_root,
            repository_id=repository_id,
            branch=branch,
            remote_names=remote_names,
            approved_head=approved_head,
            repository_slug_value=repository_slug_value,
            task=task,
        )

    return delivery


# Fields that record what the review lifecycle did: who signed which head, the
# freeze, the reviewer's notes and reopen, the submitted source range, and the
# status they add up to. Only `submit_review`, `approve`, `reopen`,
# `restore_approved_head` and their kin write them, each after its own checks.
# `restore_approved` re-grants authority from exactly these records, so an
# assignment -- which any registered caller may invoke for a task it owns --
# must not be able to write one: naming a different signer would make an old
# same-source or unsigned approval look independent without anyone reviewing.
# `merge_route` is the dispatch engine's record, and it freezes a closeout just
# as `approved_head` does: writing one would exempt an actor from the policy.
REVIEW_PROVENANCE_FIELDS = frozenset(
    {
        "status",
        "approved_head",
        "last_approved_head",
        "last_approved_by",
        "merge_route",
        "review_notes_zh",
        "pre_review",
        "review_submission",
        "review_gate_state",
        "merge_halt_outbox",
        "scheduled_merge_halt",
        "last_reopened_by",
        # Native event evidence must not be forged/reset through assignment
        # metadata; only the corresponding command may advance its version.
        "task_event_version",
        "last_task_event",
        "note_history",
        "review_reopen_history",
        # The scheduler's takeover record: only a reassignment that moved the
        # work may name its successor, and only `assign` itself retires it.
        "handoff_authorization",
        "handoff_authorization_history",
        # Decisions and one-use continuation receipts are authority, not
        # assignment configuration. Only their native transactions write them.
        "review_churn_decision_event",
        "review_churn_supervisor_decision",
        "review_churn_reassigned_at_count",
        "review_churn_last_reassigned_at",
        "review_churn_previous_owner",
        "review_churn_epoch_failed_owners",
        "review_churn_continuation_consumed_at",
        "review_churn_escalated_at",
        "review_churn_escalated_at_count",
        "review_reopen_count",
        "last_review_reopen_at",
        "last_reopened_reason",
        "last_reopen_category",
        "last_reopened_at",
        "human_continuation_approval",
        "human_continuation_approval_history",
        "blocker_provenance",
        "blocker_provenance_history",
    }
)


def task_metadata_from_env() -> dict[str, Any]:
    metadata = parse_json_env("TASK_METADATA_JSON")
    explicit_fields = {
        "task_class": os.environ.get("TASK_CLASS", "").strip() or None,
        "helper_parent": os.environ.get("TASK_HELPER_PARENT", "").strip() or None,
        "helper_kind": os.environ.get("TASK_HELPER_KIND", "").strip() or None,
        "auto_created_by": os.environ.get("TASK_AUTO_CREATED_BY", "").strip() or None,
        "priority": os.environ.get("TASK_PRIORITY", "").strip().upper() or None,
    }
    for key, value in explicit_fields.items():
        if value is not None:
            metadata[key] = value

    for env_name, field_name in (
        ("TASK_AUTO_GENERATED", "auto_generated"),
        ("TASK_MUTATES_CANONICAL", "mutates_canonical"),
    ):
        parsed = parse_bool_env(env_name)
        if parsed is not None:
            metadata[field_name] = parsed

    if "TASK_SOURCE_DOCS" in os.environ:
        metadata["source_docs"] = parse_csv_env("TASK_SOURCE_DOCS")

    return metadata


def role_provider_assignment_block_reason(
    agent_name: str | None,
    *,
    role: str,
    task_class: str | None = None,
    task: dict[str, Any] | None = None,
    grants_new_authority: bool = False,
) -> str | None:
    """Ask the dispatcher's own role/provider policy about a canonical assignment.

    The board and the dispatcher have to agree on who may hold a role. If the
    CLI could record an assignment the dispatcher will never act on, the task
    just sits there looking owned, and the supervisor's reconcile pass spends
    every tick trying to repair a record the operator keeps re-creating.

    `dispatch_policy` is the leaf module the supervisor reads this from, so it
    is imported directly rather than through `worker_failure_policy` -- the CLI
    must not drag the supervisor into its process to answer a config question.

    Human-gate actors and tasks that no automatic lane may take are outside the
    policy: it governs which provider gets automated work, and those records
    exist precisely because the work is not automated. Judging them here would
    reject an operator writing `Human/Ops` onto a gate, because a human has no
    provider identity at all and therefore fails closed.
    """
    from dispatch_policy import role_provider_block_reason

    if canonical_agent_name(agent_name) in NON_WORKER_ACTORS:
        return None
    if isinstance(task, dict) and (
        str(task.get("task_class") or "").strip().lower() == "human_gate"
        or bool(task.get("human_required_roles"))
        or str(task.get("gate_status") or "").strip().lower().startswith("pending_human")
        or bool(task.get("non_dispatchable"))
    ):
        return None
    return role_provider_block_reason(
        merged_orchestrator_config(),
        agent_name,
        role=role,
        task_class=task_class,
        task=task,
        grants_new_authority=grants_new_authority,
    )


def review_independence_block_reason(owner: str | None, reviewer: str | None) -> str | None:
    """Why these two names are not two independent accounts, or None.

    Logical names are not accounts. `Claude`/`Claude2` and `Antigravity2..7` are
    aliases over one credential, one quota budget and one worker-slot set, so
    comparing the strings -- which is all `owner == reviewer` does -- lets the
    same account be recorded on both sides of its own review. The dispatcher has
    always resolved this through the account-pool resolver; the CLI reads the
    same leaf so a hand-written assignment cannot record what dispatch would
    refuse to produce.
    """
    from dispatch_policy import agent_account_pool_id, review_is_independent

    owner_name = canonical_agent_name(owner)
    reviewer_name = canonical_agent_name(reviewer)
    if not owner_name or not reviewer_name:
        return None
    if owner_name in NON_WORKER_ACTORS or reviewer_name in NON_WORKER_ACTORS:
        return None
    config = merged_orchestrator_config()
    if review_is_independent(config, owner_name, reviewer_name):
        return None
    pool = agent_account_pool_id(config, owner_name) or "(unresolved)"
    return (
        f"owner {owner_name} 與 reviewer {reviewer_name} 屬於同一個 account pool {pool}"
        "，不是獨立審查身分"
    )


def validate_assignment_source_docs(
    task_id: str,
    task: dict[str, Any] | None,
    metadata: dict[str, Any],
) -> None:
    """Validate newly supplied source documents before assignment can mutate state."""

    if "source_docs" not in metadata:
        return
    source_docs = metadata.get("source_docs")
    if not isinstance(source_docs, list):
        raise SystemExit(
            f"Cannot assign {task_id}: source_docs must be a JSON array of repository-relative "
            "paths or pinned github:// references."
        )

    validation_task = deepcopy(task) if isinstance(task, dict) else {}
    validation_task.update(metadata)
    config = status_runtime_config()
    for index, reference in enumerate(source_docs):
        if not isinstance(reference, str) or not reference.strip():
            raise SystemExit(
                f"Cannot assign {task_id}: source_docs[{index}] must be a non-empty string."
            )
        valid, _context_path, error = orchestrator_common.validate_source_doc_path(
            reference,
            STATUS_ROOT,
            task=validation_task,
            config=config,
        )
        if valid:
            continue
        detail = error or "source document could not be resolved"
        raise SystemExit(
            f"Cannot assign {task_id}: source_docs[{index}] {reference!r} is invalid: {detail}. "
            "Use an existing repository-local file/directory with an inventory manifest, "
            "or a pinned github://<repo>@<40-hex-sha>/<path> reference."
        )


def dependency_is_satisfied(resolver: TaskResolver, dep_id: str) -> bool:
    return resolver.dependency_satisfied(dep_id)


def _dependency_task_id(task_id: Any) -> str:
    """Canonical dependency identity, matching what actually resolves at runtime.

    ``task_archive.normalize_task_id`` only strips whitespace, so both the live
    board index and the archive file lookup are case-sensitive.  The validator
    has to fold ids the same way or it can certify a graph as clean that
    ``TaskResolver`` is structurally unable to resolve, leaving the task blocked
    forever with no reported violation.
    """
    return str(task_id or "").strip()


def _dependency_task_id_key(task_id: Any) -> str:
    """Case-insensitive fold, used only to diagnose near-miss ids.

    This must never decide membership: it exists so a dependency that differs
    from a real task id by case alone is reported as a fixable mismatch instead
    of falling through to the generic dangling message.
    """
    return _dependency_task_id(task_id).casefold()


def dependency_graph_errors_for_task(
    task: dict[str, Any],
    active_tasks: Iterable[dict[str, Any]] | dict[str, dict[str, Any]],
) -> list[str]:
    """Return graph violations reachable from one task candidate.

    Dependency edits are deliberately validated against both sources of task
    truth.  ``TaskResolver`` is enough to answer whether a dependency is done,
    but it prefers the live board when an id is duplicated and therefore cannot
    enforce the Control Pack's exactly-one-source rule.  This validator keeps
    that distinction explicit and is shared by the canonical CLI and the
    Supervisor's dispatch gate.

    Identity here is exactly the resolver's identity (whitespace-stripped,
    case-sensitive).  Reporting on a looser identity than the one that resolves
    at dispatch time is the worst failure available to this function: the edit
    is accepted, the graph is certified clean, and the task waits on an edge
    nothing can ever satisfy.
    """
    if isinstance(active_tasks, dict):
        source_tasks = active_tasks.values()
    else:
        source_tasks = active_tasks

    active_by_id: dict[str, dict[str, Any]] = {}
    for candidate in source_tasks:
        if not isinstance(candidate, dict):
            continue
        candidate_id = _dependency_task_id(candidate.get("id"))
        if not candidate_id and isinstance(active_tasks, dict):
            for source_key, source_task in active_tasks.items():
                if source_task is candidate:
                    candidate_id = _dependency_task_id(source_key)
                    break
        if candidate_id:
            active_by_id[candidate_id] = candidate

    task_id = _dependency_task_id(task.get("id"))
    if not task_id and isinstance(active_tasks, dict):
        for source_key, source_task in active_tasks.items():
            if source_task is task or source_task == task:
                task_id = _dependency_task_id(source_key)
                task = {**task, "id": task_id}
                break
    if task_id:
        active_by_id[task_id] = task

    # Diagnostic index only. Membership is decided on the exact id above; this
    # maps a folded id back to the canonical board ids sharing it so a
    # case-mismatched edge names the id the operator actually meant.
    board_ids_by_key: dict[str, list[str]] = {}
    for board_id in active_by_id:
        board_ids_by_key.setdefault(_dependency_task_id_key(board_id), []).append(board_id)

    errors: list[str] = []
    seen_errors: set[str] = set()

    def add_error(message: str) -> None:
        if message not in seen_errors:
            seen_errors.add(message)
            errors.append(message)

    def archive_snapshot(dep_id: str) -> dict[str, Any] | None:
        try:
            snapshot = load_archived_snapshot(dep_id)
        except (OSError, ValueError, TypeError):
            # A broken archive lookup must never turn into a dispatch grant.
            return None
        return snapshot if isinstance(snapshot, dict) else None

    visiting: list[str] = []
    visited: set[str] = set()

    def walk(current_id: str) -> None:
        if current_id in visiting:
            start = visiting.index(current_id)
            cycle = visiting[start:] + [current_id]
            add_error("dependency cycle: " + " -> ".join(cycle))
            return
        if current_id in visited:
            return
        current = active_by_id.get(current_id)
        if not isinstance(current, dict):
            return

        visiting.append(current_id)
        raw_dependencies = current.get("depends_on")
        if raw_dependencies is None:
            dependencies: list[Any] = []
        elif isinstance(raw_dependencies, list):
            dependencies = raw_dependencies
        else:
            add_error(f"{current.get('id')}: depends_on must be a list")
            dependencies = []

        # Deduplicate on the exact id: two entries differing only by case are
        # not a redundant edge, they are one resolvable edge plus one that never
        # resolves, and each has to be reported on its own terms.
        seen_dependencies: set[str] = set()
        for raw_dependency in dependencies:
            dep_id = _dependency_task_id(raw_dependency)
            if not dep_id:
                add_error(f"{current.get('id')}: dependency id must not be empty")
                continue
            if dep_id in seen_dependencies:
                add_error(f"{current.get('id')}: duplicate dependency {dep_id}")
                continue
            seen_dependencies.add(dep_id)

            # A self-edge stays case-insensitive: whichever spelling was used,
            # the operator pointed the task at itself and that is the useful
            # thing to say.
            if _dependency_task_id_key(dep_id) == _dependency_task_id_key(current_id):
                add_error(f"{current.get('id')}: depends on itself ({dep_id})")
                continue

            on_board = dep_id in active_by_id
            snapshot = archive_snapshot(dep_id)
            if on_board and snapshot is not None:
                add_error(
                    f"{current.get('id')}: dependency {dep_id} exists on BOTH the live board "
                    "and the official archive"
                )
                continue
            if not on_board and snapshot is None:
                near_misses = [
                    board_id
                    for board_id in board_ids_by_key.get(_dependency_task_id_key(dep_id), [])
                    if board_id != dep_id
                ]
                if near_misses:
                    add_error(
                        f"{current.get('id')}: dependency {dep_id} differs only by case from "
                        f"{', '.join(sorted(near_misses))}; task ids are case-sensitive and this "
                        "edge can never resolve"
                    )
                else:
                    add_error(
                        f"{current.get('id')}: dependency {dep_id} is dangling in neither "
                        "the live board nor the official archive"
                    )
                continue
            if not on_board:
                terminal_status = str(snapshot.get("terminal_status") or "").strip().lower()
                if terminal_status != "done":
                    add_error(
                        f"{current.get('id')}: archived dependency {dep_id} has "
                        f"terminal_status={terminal_status or 'missing'!r} and is not complete"
                    )
                continue
            walk(dep_id)

        visiting.pop()
        visited.add(current_id)

    if not task_id:
        return ["dependency update requires a task id"]
    walk(task_id)
    return errors


def validate_dependency_update(
    state: dict[str, Any],
    task_id: str,
    dependencies: list[str],
) -> None:
    """Fail closed before a CLI dependency mutation touches canonical state."""
    candidate = get_task(state, task_id)
    if candidate is None:
        candidate = {"id": task_id}
    else:
        candidate = deepcopy(candidate)
    candidate["depends_on"] = list(dependencies)
    errors = dependency_graph_errors_for_task(candidate, state.get("tasks", []))
    if errors:
        detail = "\n".join(f"  - {error}" for error in errors)
        raise SystemExit(
            f"Dependency update rejected for {task_id}; canonical graph remains unchanged:\n{detail}"
        )


def parse_dependency_argument(raw: str | None) -> list[str]:
    """Parse the CLI dependency field; ``-``/``none`` explicitly clears it."""
    value = str(raw or "").strip()
    if value.casefold() in {"", "-", "none", "null", "[]"}:
        return []
    return [item.strip() for item in value.split(",") if item.strip()]


_REVIEW_FINALIZE_DEFAULT_MESSAGE = "Review approved. Owner must finalize this task to move it from review_approved to done."


def ensure_review_finalize_handoff(
    state: dict[str, Any],
    task: dict[str, Any],
    *,
    from_agent: str,
    timestamp: str,
    message: str | None = None,
) -> None:
    owner = canonical_agent_name(task.get("owner"))
    if not owner:
        return
    pending_owner_handoff = next(
        (
            handoff
            for handoff in state.get("handoffs", [])
            if handoff.get("task_id") == task.get("id")
            and handoff.get("to") == owner
            and handoff.get("status") not in {"done", HANDOFF_SUPERSEDED}
            and (
                owner not in NON_WORKER_ACTORS
                or _handoff_is_review_finalize_handoff(task, handoff, state=state)
            )
        ),
        None,
    )
    if pending_owner_handoff:
        if message:
            pending_owner_handoff["message"] = message
        return

    state.setdefault("handoffs", []).append(
        {
            "task_id": task.get("id"),
            "from": canonical_agent_name(from_agent),
            "to": owner,
            "message": message or _REVIEW_FINALIZE_DEFAULT_MESSAGE,
            "status": "pending",
            "created_at": timestamp,
            "handoff_kind": "review_finalize",
            "review_candidate": {
                key: (task.get("review_submission") or {}).get(key)
                for key in _LEGACY_REVIEW_SUBMISSION_MATCH_FIELDS
            },
        }
    )


def invalid_actor_references(state: dict[str, Any]) -> list[tuple[str, str, str]]:
    """Return (location, value, problem) for every unusable actor reference in state."""
    findings: list[tuple[str, str, str]] = []

    def check(value: Any, location: str, *, required: bool) -> None:
        canonical = canonical_agent_name(value)
        if not canonical and not required:
            return
        problem = actor_reference_problem(canonical)
        if problem is not None:
            findings.append((location, canonical, problem))

    for task in state.get("tasks", []):
        task_id = task.get("id", "?")
        check(task.get("owner"), f"task {task_id} owner", required=True)
        check(task.get("reviewer"), f"task {task_id} reviewer", required=True)
        check(task.get("waiting_for"), f"task {task_id} waiting_for", required=False)
    for index, blocker in enumerate(state.get("blockers", [])):
        check(blocker.get("owner"), f"blockers[{index}] owner", required=True)
        check(blocker.get("waiting_for"), f"blockers[{index}] waiting_for", required=True)
    for index, handoff in enumerate(state.get("handoffs", [])):
        check(handoff.get("from"), f"handoffs[{index}] from", required=True)
        check(handoff.get("to"), f"handoffs[{index}] to", required=True)
    for index, agent in enumerate(state.get("agents", []) or []):
        check(agent.get("name"), f"agents[{index}] name", required=True)
    return findings


def report_invalid_actor_references(state: dict[str, Any]) -> None:
    findings = invalid_actor_references(state)
    if not findings:
        return
    print(
        f"Warning: {len(findings)} invalid actor reference(s) in durable state; "
        "commands still run, but these fields hold prose or task ids instead of agent names:",
        file=sys.stderr,
    )
    for location, value, problem in findings:
        preview = value if len(value) <= 70 else value[:67] + "..."
        print(f"  - {location}: {problem} ({preview!r})", file=sys.stderr)
    print(
        "  Repair with: ai-status.sh retarget_blocker <task-id> <agent> <reason>\n"
        "  Then remove leftover roster entries with: ai-status.sh prune_agents --apply",
        file=sys.stderr,
    )


def validate_state(state: dict[str, Any]) -> None:
    sync_canonical_document_metadata(state)
    normalize_state_agents(state)
    report_invalid_actor_references(state)
    for task in state["tasks"]:
        ensure_agent(task["owner"])
        ensure_agent(task["reviewer"])
        if task["owner"] == task["reviewer"]:
            raise SystemExit(f"Task {task['id']} has identical owner and reviewer")
        if task["status"] == "blocked" and not task.get("waiting_for"):
            owner = str(task.get("owner") or "").strip()
            if owner and owner != task["reviewer"]:
                task["waiting_for"] = owner
                print(
                    f"Auto-repaired blocked task {task['id']}: waiting_for missing, defaulting to owner '{owner}'.",
                    file=sys.stderr,
                )
            else:
                raise SystemExit(f"Blocked task {task['id']} is missing waiting_for")

    for blocker in state.get("blockers", []):
        ensure_agent(blocker["owner"])
        ensure_agent(blocker["waiting_for"])

    for handoff in state.get("handoffs", []):
        ensure_agent(handoff["from"])
        ensure_agent(handoff["to"])


def normalize_state_agents(state: dict[str, Any]) -> None:
    # `workload` used to be a target-percentage dispatch policy. Pool slots are
    # now the sole capacity authority; prune the obsolete snapshot whenever a
    # status document is read so an old writer cannot make it look live again.
    state.pop("workload", None)
    for task in state.get("tasks", []):
        task["owner"] = active_agent_name(task.get("owner"))
        task["reviewer"] = active_agent_name(task.get("reviewer"))
        if task.get("waiting_for"):
            task["waiting_for"] = active_agent_name(task.get("waiting_for"))

    for blocker in state.get("blockers", []):
        blocker["owner"] = active_agent_name(blocker.get("owner"))
        blocker["waiting_for"] = active_agent_name(blocker.get("waiting_for"))

    for handoff in state.get("handoffs", []):
        handoff["from"] = active_agent_name(handoff.get("from"))
        handoff["to"] = active_agent_name(handoff.get("to"))

    for agent in state.get("agents", []):
        agent["name"] = active_agent_name(agent.get("name"))


def recompute_agents(state: dict[str, Any]) -> None:
    deduped_agents: list[dict[str, Any]] = []
    seen_names: set[str] = set()
    for agent in state.get("agents", []):
        name = agent.get("name")
        if not name or name in seen_names:
            continue
        deduped_agents.append(agent)
        seen_names.add(name)
    state["agents"] = deduped_agents

    by_owner: dict[str, list[dict[str, Any]]] = {name: [] for name in KNOWN_AGENTS}
    resolver = task_resolver(state)
    for task in state["tasks"]:
        by_owner.setdefault(task["owner"], []).append(task)

    for name in list(KNOWN_AGENTS):
        if is_quarantined_agent(name):
            continue
        agent = get_agent(state, name)
        owned = by_owner.get(name, [])
        active = [task for task in owned if task["status"] in {"in_progress", "review", "blocked"}]
        approved = [task for task in owned if task["status"] == "review_approved"]
        queued = [task for task in owned if task["status"] == "todo"]
        ready = [
            task
            for task in queued
            if all(dependency_is_satisfied(resolver, dep_id) for dep_id in task.get("depends_on", []))
        ]
        waiting = [task for task in queued if task not in ready]

        if any(task["status"] == "blocked" for task in active):
            agent["status"] = "blocked"
            agent["current_task_ids"] = [task["id"] for task in active]
        elif any(task["status"] == "in_progress" for task in active):
            agent["status"] = "working"
            agent["current_task_ids"] = [task["id"] for task in active]
        elif any(task["status"] == "review" for task in active):
            agent["status"] = "reviewing"
            agent["current_task_ids"] = [task["id"] for task in active]
        elif approved:
            agent["status"] = "finalize"
            agent["current_task_ids"] = [task["id"] for task in approved]
        elif ready:
            agent["status"] = "ready"
            agent["current_task_ids"] = [task["id"] for task in ready]
        elif waiting:
            agent["status"] = "waiting"
            agent["current_task_ids"] = [task["id"] for task in waiting[:3]]
        else:
            agent["status"] = "idle"
            agent["current_task_ids"] = []

        if active:
            latest = sorted(
                active,
                key=lambda task: task.get("last_update") or "",
                reverse=True,
            )[0]
            agent["next"] = latest.get("next", "")
            agent["last_update"] = latest.get("last_update")
        elif approved:
            agent["next"] = approved[0].get("next", "")
            agent["last_update"] = approved[0].get("last_update")
        elif ready:
            agent["next"] = ready[0].get("next", "")
            agent["last_update"] = ready[0].get("last_update")
        elif waiting:
            agent["next"] = waiting[0].get("next", "")
            if not agent.get("last_update"):
                agent["last_update"] = waiting[0].get("last_update")
        elif queued:
            agent["next"] = queued[0].get("next", "")
        else:
            # Idle agents should not keep stale dispatch text from long-closed tasks.
            agent["next"] = ""
            if not agent.get("last_update"):
                agent["last_update"] = None


def _empty_workload_bucket() -> dict[str, int]:
    return {
        "total": 0,
        "active": 0,
        "blocked": 0,
        "done": 0,
        "review": 0,
        "review_approved": 0,
        "todo": 0,
    }


def recompute_workload(state: dict[str, Any]) -> None:
    summary: dict[str, dict[str, int]] = {}
    for name in KNOWN_AGENTS:
        summary[name] = _empty_workload_bucket()

    for task in state["tasks"]:
        owner = task["owner"]
        bucket = summary.setdefault(owner, _empty_workload_bucket())
        bucket["total"] += 1
        bucket[task["status"] if task["status"] in bucket else "todo"] += 1
        if task["status"] in {"in_progress", "review", "blocked"}:
            bucket["active"] += 1

    state["workload_summary"] = summary


def task_delivery_layer(task: dict[str, Any]) -> str:
    explicit = str(task.get("delivery_layer") or "").strip().lower()
    if explicit in {"primary", "project"}:
        return "primary"
    if explicit in {"external", "upstream"}:
        return "external"
    task_id = str(task.get("id") or "")
    prefix = task_id.split("-", 1)[0]
    if prefix in EXTERNAL_TASK_PREFIXES:
        return "external"
    id_tokens = {token.strip().upper() for token in re.split(r"[-_/]+", task_id) if token.strip()}
    if id_tokens & EXTERNAL_TASK_ID_TOKENS:
        return "external"
    artifacts = [str(item) for item in task.get("artifacts", []) if str(item).strip()]
    if any(artifact.startswith(EXTERNAL_TASK_ARTIFACT_PREFIXES) for artifact in artifacts):
        return "external"
    text = " ".join(
        str(task.get(field) or "")
        for field in ("id", "title", "summary_zh", "phase")
    ).lower()
    if any(keyword in text for keyword in EXTERNAL_TASK_TEXT_KEYWORDS):
        return "external"
    return "primary"


def display_task_title(task: dict[str, Any]) -> str:
    title = str(task.get("title") or "")
    if task.get("task_class") != "sidecar":
        return title

    markers = ["[Sidecar]"]
    if task.get("auto_generated"):
        markers.append("[Auto]")
    if task.get("helper_parent"):
        markers.append(f"[Parent {task['helper_parent']}]")
    marker_text = " ".join(markers)
    if title:
        return f"{marker_text} {title}"
    return marker_text


def activity_log_message(entry: dict[str, Any]) -> str:
    message = entry.get("message")
    if message is not None and str(message).strip():
        return str(message)

    event_type = str(entry.get("type") or "event").strip() or "event"
    details: list[str] = []
    commit = str(entry.get("commit") or "").strip()
    if commit:
        details.append(f"commit {commit[:12]}")

    scope = entry.get("scope")
    if isinstance(scope, list) and scope:
        rendered_scope = ", ".join(f"`{str(item)}`" for item in scope[:3])
        if len(scope) > 3:
            rendered_scope += ", ..."
        details.append(f"scope {rendered_scope}")

    if details:
        return f"{event_type}: {'; '.join(details)}"
    return event_type


def write_current_work(state: dict[str, Any], logs: list[dict[str, Any]]) -> None:
    def cell(value: Any) -> str:
        text = "-" if value is None or value == "" else str(value)
        return text.replace("|", "\\|").replace("\n", "<br>")

    def append_layer_table(lines: list[str], tasks: list[dict[str, Any]]) -> None:
        lines.extend(
            [
                "| ID | Phase | Task | Owner | Status | Depends On | 中文說明 |",
                "|---|---|---|---|---|---|---|",
            ]
        )
        if not tasks:
            lines.append("| _(none)_ | - | - | - | - | - | - |")
            return
        for task in tasks:
            depends = ", ".join(f"`{item}`" for item in task.get("depends_on", [])) or "-"
            lines.append(
                "| `{id}` | {phase} | {title} | {owner} | {status} | {depends} | {summary} |".format(
                    id=cell(task.get("id", "-")),
                    phase=cell(task.get("phase", "-")),
                    title=cell(display_task_title(task)),
                    owner=cell(task.get("owner", "-")),
                    status=cell(task.get("status", "-")),
                    depends=cell(depends),
                    summary=cell(task.get("summary_zh") or "-"),
                )
            )

    current_logs = logs[-20:]
    canonical_files = canonical_file_set(state)
    tier_labels = canonical_tier_labels(state)
    planning_state = load_planning_state()
    orchestrator_state = load_json_file(ORCHESTRATOR_STATE_FILE, {})
    coordination_summary = build_coordination_summary(orchestrator_state)
    archive_index = load_archive_index()
    archive_counts = archive_index.get("counts", {}) if isinstance(archive_index.get("counts"), dict) else {}
    recent_terminal_tasks = recent_terminal_summaries(limit=task_archive_recent_limit())
    active_tasks = [task for task in state["tasks"] if task.get("status") != "done"]
    primary_tasks = [task for task in active_tasks if task_delivery_layer(task) == "primary"]
    external_tasks = [task for task in active_tasks if task_delivery_layer(task) == "external"]
    current_sprint_lines = [
        f"- Sprint: `{state.get('sprint') or '-'}`",
        "- Canonical files: " + ", ".join(f"`{item}`" for item in state.get("canonical_files", [])),
        "- Canonical tiers: " + (", ".join(tier_labels) if tier_labels else "-"),
    ]
    planning_reference = planning_reference_files(planning_state)
    if planning_reference:
        current_sprint_lines.append(f"- Planning mode: `{planning_reference[0]}`")
    for path, label in OPTIONAL_CURRENT_WORK_REFERENCES:
        if path in canonical_files:
            current_sprint_lines.append(f"- {label}: `{path}`")
    current_sprint_lines.append("- Dashboard: `docs-site/index.html`")

    lines: list[str] = [
        "# Current Work",
        "",
        "This file is generated from `ai-status.json` and `ai-activity-log.jsonl`.",
        "Do not treat this file as the machine-readable source of truth.",
        f"Absolute times below use {DISPLAY_TIMEZONE_LABEL}.",
        "",
        f"Last updated: {format_display_timestamp(state.get('updated_at'))}",
        "",
        "## Objective",
        "",
        localize_embedded_timestamps(state.get("objective") or "-"),
        "",
        "## Current Sprint",
        "",
        *current_sprint_lines,
        "",
    ]

    if planning_state:
        gate = planning_state.get("switch_gate", {})
        lines.extend(
            [
                "## Discussion Planning",
                "",
                f"- Session: `{planning_state.get('session_id', '-')}`",
                f"- Status: `{planning_state.get('status', '-')}`",
                f"- Baton owner: `{planning_state.get('baton_owner', '-')}`",
                f"- Current round: `{planning_state.get('current_round', 0)}`",
                f"- Consensus: `{planning_state.get('consensus_status', '-')}`",
                f"- Human gate: `{planning_state.get('human_gate_status', '-')}`",
                f"- Ready for human: `{gate.get('ready_for_human', False)}`",
                f"- Ready to materialize execution: `{gate.get('ready_to_materialize', False)}`",
                "",
            ]
        )
    lines.extend(
        [
        "## Active Slices",
        "",
        ]
    )

    for agent in state["agents"]:
        next_text = localize_embedded_timestamps(agent.get("next") or "No active assignment")
        lines.append(f"- `{agent['name']}`: {', '.join(agent['capability_lane'])}; next: {next_text}")

    lines.extend(
        [
            "",
            "## Delivery Layers",
            "",
            "### Primary Project Work",
            "",
        ]
    )
    append_layer_table(lines, primary_tasks)
    lines.extend(
        [
            "",
            "### External / Upstream Integration Work",
            "",
        ]
    )
    append_layer_table(lines, external_tasks)

    lines.extend(
        [
            "",
            "## Recently Executed Tasks",
            "",
            f"- Archive updated: {format_display_timestamp(archive_index.get('updated_at'))}",
            f"- Terminal tasks archived: `{int(archive_counts.get('total') or 0)}` total, `{int(archive_counts.get('completed') or 0)}` completed, `{int(archive_counts.get('superseded') or 0)}` superseded",
            "",
            "| ID | Phase | Task | Owner | Outcome | Archived At | Snapshot |",
            "|---|---|---|---|---|---|---|",
        ]
    )
    if recent_terminal_tasks:
        for task in recent_terminal_tasks:
            lines.append(
                "| `{id}` | {phase} | {title} | {owner} | {outcome} | {archived_at} | `{snapshot}` |".format(
                    id=cell(task.get("task_id")),
                    phase=cell(task.get("phase")),
                    title=cell(task.get("title") or "-"),
                    owner=cell(task.get("owner")),
                    outcome=cell(task.get("terminal_outcome")),
                    archived_at=cell(format_display_timestamp(task.get("archived_at"))),
                    snapshot=cell(task.get("snapshot_path") or "-"),
                )
            )
    else:
        lines.append("| _(none)_ | - | - | - | - | - | - |")

    lines.extend(["", "## Task Board", "", "| ID | Phase | Task | 中文說明 | Owner | Reviewer | Status | Depends On | Last Update | Next |", "|---|---|---|---|---|---|---|---|---|---|"])

    for task in state["tasks"]:
        depends = ", ".join(f"`{item}`" for item in task.get("depends_on", [])) or "-"
        lines.append(
            "| `{id}` | {phase} | {title} | {summary} | {owner} | {reviewer} | {status} | {depends} | {last_update} | {next} |".format(
                id=cell(task.get("id", "-")),
                phase=cell(task.get("phase", "-")),
                title=cell(display_task_title(task)),
                summary=cell(task.get("summary_zh") or "-"),
                owner=cell(task.get("owner", "-")),
                reviewer=cell(task.get("reviewer", "-")),
                status=cell(task.get("status", "-")),
                depends=cell(depends),
                last_update=cell(format_display_timestamp(task.get("last_update"))),
                next=cell(localize_embedded_timestamps(task.get("next") or "-")),
            )
        )

    lines.extend(["", "## Handoff Queue", "", "| Task | From | To | Message | Status | Created At |", "|---|---|---|---|---|---|"])
    pending_handoffs = [handoff for handoff in state.get("handoffs", []) if handoff.get("status") != "done"]
    if pending_handoffs:
        for handoff in pending_handoffs:
            lines.append(
                f"| `{handoff['task_id']}` | {handoff['from']} | {handoff['to']} | {cell(localize_embedded_timestamps(handoff['message']))} | {handoff['status']} | {cell(format_display_timestamp(handoff['created_at']))} |"
            )
    else:
        lines.append("| _(none)_ | - | - | - | - | - |")

    lines.extend(["", "## Blockers", "", "| Task | Owner | Waiting For | Message | Status |", "|---|---|---|---|---|"])
    open_blockers = [blocker for blocker in state.get("blockers", []) if blocker.get("status") == "open"]
    if open_blockers:
        for blocker in open_blockers:
            lines.append(
                f"| `{blocker['task_id']}` | {blocker['owner']} | {blocker['waiting_for']} | {blocker['message']} | {blocker['status']} |"
            )
    else:
        lines.append("| _(none)_ | - | - | - | - |")

    lines.extend(["", "## Review Notes", "", "| Task | Reviewer | 修正重點 | Review File |", "|---|---|---|---|"])
    review_tasks = [task for task in state["tasks"] if task.get("review_notes_zh")]
    if review_tasks:
        for task in review_tasks:
            note_html = "<br>".join(localize_embedded_timestamps(note) for note in task.get("review_notes_zh", []))
            lines.append(
                f"| `{task['id']}` | {cell(task['reviewer'])} | {cell(note_html)} | {cell(task.get('review_file') or '-')} |"
            )
    else:
        lines.append("| _(none)_ | - | - | - |")

    coordination_counts = coordination_summary.get("counts", {}) if isinstance(coordination_summary.get("counts"), dict) else {}
    lines.extend(
        [
            "",
            "## Lovable Coordination",
            "",
            f"- Last coordination scan: {format_display_timestamp(coordination_summary.get('last_scan_at'))}",
            f"- Tracked features: `{coordination_counts.get('tracked_features', 0)}`",
            f"- Lovable-ready packets: `{coordination_counts.get('lovable_ready', 0)}`",
            f"- Waiting for Lovable/front-end: `{coordination_counts.get('waiting_for_lovable', 0)}`",
            f"- UI-done returned: `{coordination_counts.get('ui_done_received', 0)}`",
            f"- Frontend feedback returned: `{coordination_counts.get('frontend_feedback_received', 0)}`",
            f"- Open BFF gaps: `{coordination_counts.get('open_bff_gaps', 0)}`",
            f"- Backend route live: `{coordination_counts.get('backend_route_live', 0)}`",
            f"- ODay Plus handoff published: `{coordination_counts.get('pantheon_handoff_published', 0)}`",
            f"- Mirrored to front default branch: `{coordination_counts.get('mirrored_to_front_default_branch', 0)}`",
            f"- Dispatch recorded in coordinator state: `{coordination_counts.get('dispatch_emitted', 0)}`",
            f"- Receiver-visible payload on front default branch: `{coordination_counts.get('front_receiver_applied', 0)}`",
            f"- Lovable consumed packet: `{coordination_counts.get('lovable_consumed', 0)}`",
            f"- UI activated: `{coordination_counts.get('ui_activated', 0)}`",
            f"- Runtime verified: `{coordination_counts.get('runtime_verified', 0)}`",
            "",
            "| Feature | Screen | Stage | Lovable Ready | Mirrored | UI Done | Feedback | Next Action |",
            "|---|---|---|---|---|---|---|---|",
        ]
    )
    coordination_features = coordination_summary.get("features") if isinstance(coordination_summary.get("features"), list) else []
    if coordination_features:
        for feature in coordination_features:
            lines.append(
                "| `{feature_id}` | {screen} | `{stage}` | {lovable_ready} | {mirrored} | {ui_done} | {feedback} | {next_action} |".format(
                    feature_id=cell(feature.get("feature_id") or "-"),
                    screen=cell(feature.get("screen") or "-"),
                    stage=cell(feature.get("stage") or "-"),
                    lovable_ready="yes" if feature.get("lovable_ready") else "no",
                    mirrored="yes" if feature.get("mirrored_to_target_repo") else "no",
                    ui_done="yes" if feature.get("has_ui_done") else "no",
                    feedback="yes" if feature.get("has_frontend_feedback") else "no",
                    next_action=cell(localize_embedded_timestamps(feature.get("next_action") or "-")),
                )
            )
    else:
        lines.append("| _(none)_ | - | - | - | - | - | - | - |")

    route_live_activation_archive = archived_route_live_activation_modules()
    route_live_activation_outside_feature_rows = modules_outside_coordination_feature_rows(
        route_live_activation_archive,
        coordination_features,
    )
    if route_live_activation_outside_feature_rows:
        lines.extend(
            [
                "",
                "Tracked-feature note: the table above only lists modules that currently have coordination feature records.",
                "Archive-done route-live activation publication lanes that remain outside explicit feature rows: "
                + ", ".join(f"`{module}`" for module in route_live_activation_outside_feature_rows) + ".",
                "Do not read those omitted modules as open orchestrator backlog purely because they are absent from the coordination feature table.",
            ]
        )

    lines.extend(["", "## Latest Checkpoints", ""])
    if current_logs:
        for entry in current_logs:
            task_id = f" `{entry['task_id']}`" if entry.get("task_id") else ""
            timestamp = entry.get("ts") or entry.get("timestamp")
            lines.append(
                f"- {format_display_timestamp(timestamp)} {entry.get('agent') or 'Unknown'}:{task_id} "
                f"{localize_embedded_timestamps(activity_log_message(entry))}"
            )
    else:
        lines.append("- No checkpoints yet.")

    CURRENT_WORK_FILE.write_text("\n".join(lines) + "\n", encoding="utf-8")


def archived_route_live_activation_modules() -> list[str]:
    task_modules = {
        "APP-003-ROUTE-LIVE-FRONTEND-001": ["CW-02", "KW-04", "KW-05"],
        "APP-003-ROUTE-LIVE-FRONTEND-002": ["RW-02", "RW-04", "RW-05", "KW-02", "KW-03", "TW-01", "TW-02", "TW-04"],
    }
    modules: list[str] = []
    for task_id, task_module_list in task_modules.items():
        snapshot = archived_task_snapshot(task_id)
        if snapshot is None:
            continue
        task = snapshot.get("task") if isinstance(snapshot, dict) else None
        if not isinstance(task, dict):
            continue
        if str(task.get("status") or "").lower() != "done":
            continue
        for module in task_module_list:
            if module not in modules:
                modules.append(module)
    return modules


def feature_module_identifier(feature_id: Any) -> str | None:
    candidate = str(feature_id or "").strip()
    if not candidate:
        return None
    match = FEATURE_MODULE_RE.match(candidate)
    if match:
        return match.group(1)
    return None


def modules_outside_coordination_feature_rows(
    modules: list[str],
    coordination_features: list[dict[str, Any]],
) -> list[str]:
    tracked_modules: set[str] = set()
    for feature in coordination_features:
        if not isinstance(feature, dict):
            continue
        module = feature_module_identifier(feature.get("feature_id"))
        if module:
            tracked_modules.add(module)

    return [module for module in modules if module not in tracked_modules]


def normalize_worker_actor(worker: dict[str, Any]) -> str:
    for candidate in (worker.get("logical_agent_id"), worker.get("agent_id"), worker.get("target_agent"), worker.get("provider")):
        normalized = str(candidate or "").strip().lower().replace("-", "_")
        if re.match(r"^codex1_[1-4]$", normalized):
            return "Codex"
        if re.match(r"^codex2_[1-4]$", normalized):
            return "Codex2"
        canonical = canonical_agent_name(candidate)
        if canonical:
            return canonical
        lowered = str(candidate or "").strip().lower()
        if lowered in {"grok", "copilot"}:
            return "Copilot"
    return str(worker.get("agent_id") or worker.get("provider") or "").strip()


def runtime_dispatch_mode(payload: dict[str, Any] | None) -> str:
    if not isinstance(payload, dict):
        return "execution"
    explicit = str(payload.get("dispatch_mode") or "").strip()
    if explicit:
        return explicit
    request_snapshot = payload.get("request_snapshot") if isinstance(payload.get("request_snapshot"), dict) else {}
    metadata = payload.get("metadata") if isinstance(payload.get("metadata"), dict) else request_snapshot.get("metadata", {})
    if isinstance(metadata.get("planning"), dict) and metadata.get("planning"):
        return str(metadata["planning"].get("mode") or "discussion_planning")
    if isinstance(metadata.get("coordination"), dict) and metadata.get("coordination"):
        return "coordination"
    reason = str(payload.get("reason") or request_snapshot.get("reason") or "").strip()
    if reason.startswith("discussion_planning_"):
        return "discussion_planning"
    if reason.startswith("coordination:"):
        return "coordination"
    return "execution"


def expected_task_actor(task: dict[str, Any]) -> str:
    if str(task.get("status") or "").lower() == "review":
        return canonical_agent_name(task.get("reviewer"))
    claim = task.get("helper_execution_lease") or {}
    claimed_by = canonical_agent_name(claim.get("claimed_by"))
    if claimed_by and task_actor_may_execute(task, claimed_by):
        return claimed_by
    return canonical_agent_name(task.get("owner"))


def pid_is_alive(pid: Any) -> bool:
    try:
        value = int(pid)
    except (TypeError, ValueError):
        return False
    if value <= 0:
        return False
    state = proc_pid_state(value)
    if not state:
        return False
    return state.upper() not in {"Z", "X"}


def proc_pid_state(pid: Any) -> str | None:
    try:
        value = int(pid)
    except (TypeError, ValueError):
        return None
    if value <= 0:
        return None
    try:
        stat = Path(f"/proc/{value}/stat").read_text(encoding="utf-8")
    except OSError:
        return None
    try:
        return stat.rsplit(")", 1)[1].strip().split()[0]
    except IndexError:
        return None


def worker_has_live_runtime(worker: dict[str, Any], *, pid_alive: bool | None = None) -> bool:
    status = str(worker.get("status") or "").strip().lower()
    pid = worker.get("pid")
    has_pid = pid not in {None, "", 0, "0"}
    if pid_alive is None and has_pid:
        pid_alive = pid_is_alive(pid)

    if status in {"running", "started", "waiting_approval"}:
        if has_pid:
            return bool(pid_alive)
        return True
    if status in {"suspended_approval", "manual_pending", "retry_backoff", "fallback", "stalled"}:
        if has_pid:
            return bool(pid_alive)
        return False
    return False


def normalize_runtime_workers(state: dict[str, Any], orchestrator_state: dict[str, Any]) -> list[dict[str, Any]]:
    resolver = task_resolver(state)
    rows: list[dict[str, Any]] = []
    for run_id, worker in (orchestrator_state.get("workers", {}) or {}).items():
        task_id = str(worker.get("task_id") or "").strip()
        task = resolver.get(task_id) if task_id else None
        request_snapshot = worker.get("request_snapshot") if isinstance(worker.get("request_snapshot"), dict) else {}
        request_metadata = request_snapshot.get("metadata") if isinstance(request_snapshot.get("metadata"), dict) else {}
        handoff = request_metadata.get("handoff") if isinstance(request_metadata.get("handoff"), dict) else None
        task_status = str(task.get("status") or "") if task else None
        task_source = resolver.source(task_id) if task_id else None
        worker_status = str(worker.get("status") or "")
        reason = worker.get("reason") or request_snapshot.get("reason")
        if task is None and str(reason or "") == "handoff_pending" and handoff:
            task_status = str(handoff.get("status") or "pending")
            task_source = "handoff"
        pid = worker.get("pid")
        pid_state = proc_pid_state(pid) if pid not in {None, "", 0, "0"} else None
        pid_alive = bool(pid_state and pid_state.upper() not in {"Z", "X"}) if pid_state is not None else None
        live_runtime = worker_has_live_runtime(worker, pid_alive=pid_alive)
        if worker_status in {"superseded", "reassigned"}:
            bucket = "transition"
        elif task_status == "done" or worker_status in {"completed", "failed"}:
            bucket = "completed"
        elif not live_runtime and worker_status in {"running", "started"} and pid not in {None, "", 0, "0"}:
            bucket = "stale"
        elif live_runtime and worker_status in {"running", "started"}:
            bucket = "running"
        else:
            bucket = "pending"
        rows.append(
            {
                "run_id": run_id,
                "task_id": worker.get("task_id"),
                "queue_event_id": worker.get("queue_event_id"),
                "actor": normalize_worker_actor(worker),
                "provider": worker.get("provider"),
                "logical_agent_id": worker.get("logical_agent_id"),
                "dispatch_slot": worker.get("dispatch_slot"),
                "dispatch_slot_id": worker.get("dispatch_slot_id"),
                "quota_group": worker.get("quota_group"),
                "status": worker_status,
                "bucket": bucket,
                "task_status": task_status,
                "task_source": task_source,
                "reason": reason,
                "handoff": handoff,
                "delivery_mode": worker.get("mode"),
                "dispatch_mode": runtime_dispatch_mode(worker),
                "last_event_at": worker.get("last_event_at"),
                "started_at": worker.get("started_at"),
                "last_error": worker.get("last_error"),
                "pid": pid,
                "pid_alive": pid_alive,
                "pid_state": pid_state,
                "is_live_runtime": live_runtime,
            }
        )
    rows.sort(key=lambda item: str(item.get("last_event_at") or ""), reverse=True)
    return rows


def normalize_runtime_queue(orchestrator_state: dict[str, Any]) -> list[dict[str, Any]]:
    queue_records = ((orchestrator_state.get("queue") or {}).get("events") or {})
    workers_by_event: dict[str, dict[str, Any]] = {}
    for run_id, worker in (orchestrator_state.get("workers", {}) or {}).items():
        queue_event_id = worker.get("queue_event_id")
        if queue_event_id:
            workers_by_event[str(queue_event_id)] = {"run_id": run_id, **worker}
    rows: list[dict[str, Any]] = []
    for event_id, event in queue_records.items():
        linked_worker = workers_by_event.get(str(event_id), {})
        rows.append(
            {
                "id": event_id,
                "task_id": event.get("task_id") or linked_worker.get("task_id"),
                "status": event.get("status"),
                "agent": canonical_agent_name(event.get("target_display_name") or event.get("target_agent") or linked_worker.get("agent_id")),
                "provider": event.get("provider") or linked_worker.get("provider"),
                "reason": event.get("reason") or linked_worker.get("reason") or (linked_worker.get("request_snapshot") or {}).get("reason"),
                "dispatch_mode": runtime_dispatch_mode(event or linked_worker),
                "run_id": event.get("run_id") or linked_worker.get("run_id"),
                "last_event_at": event.get("last_event_at") or event.get("processed_at") or event.get("last_attempt_at") or linked_worker.get("last_event_at"),
            }
        )
    rows.sort(key=lambda item: str(item.get("last_event_at") or ""), reverse=True)
    return rows


def mismatch_resolution_hint(item: dict[str, Any]) -> str:
    mismatch_type = str(item.get("type") or "")
    if mismatch_type == "worker_without_task":
        return "先檢查 dispatch/request snapshot 是否漏掉 task_id；如果是舊 worker，應重派成帶 task_id 的新 run。"
    if mismatch_type == "worker_task_missing":
        return "先確認 task 是否被移除或改名；若 task 已失效，應停掉 worker，否則重建對應 task。"
    if mismatch_type == "worker_assignment_mismatch":
        return "先對齊 owner/reviewer 與 runtime actor；若已改派，先把 task board assignment 寫回，再重新 dispatch。"
    if mismatch_type == "running_worker_on_todo":
        return "先把 task 狀態推成 in_progress；若 worker 是誤派，則回退 queue 或直接停掉該 run。"
    if mismatch_type == "running_worker_on_done":
        return "先確認這是不是殘留 worker；若 task 已確定 done，應停掉 worker 並清理 queue record。"
    if mismatch_type == "active_task_without_worker":
        return "要嘛重新 dispatch expected actor，要嘛把 task 狀態降回 todo/blocking truth，避免假 active。"
    if mismatch_type == "queue_started_without_worker":
        return "先檢查 queue record 是否卡在 started；如果 worker 已消失，重設 queue 或重新 dispatch。"
    if mismatch_type == "approval_missing_task":
        return "先清掉 stale approval，或先恢復 task board 中的 task，再進行批准。"
    return "先對齊 task board、queue、runtime 三者的真相，再決定是重派、回退，還是清理殘留記錄。"


def detect_truth_mismatches(
    state: dict[str, Any],
    workers: list[dict[str, Any]],
    queue_events: list[dict[str, Any]],
    approval_state: dict[str, Any],
    resolver: TaskResolver,
    orchestrator_state: dict[str, Any] | None = None,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    task_map = {task["id"]: task for task in state.get("tasks", [])}
    live_workers = [
        worker
        for worker in workers
        if worker.get("bucket") in {"running", "pending"} and worker.get("is_live_runtime")
    ]
    live_workers_by_task: dict[str, list[dict[str, Any]]] = {}
    mismatches: list[dict[str, Any]] = []
    seen: set[str] = set()
    pending_approval_run_ids = {
        str(approval.get("worker_run_id") or "").strip()
        for approval in (approval_state.get("pending") or [])
        if str(approval.get("worker_run_id") or "").strip()
    }
    pending_approval_task_ids = {
        str(approval.get("task_id") or "").strip()
        for approval in (approval_state.get("pending") or [])
        if str(approval.get("task_id") or "").strip()
    }
    approval_worker_modes = {
        str(worker.get("run_id") or "").strip(): str(worker.get("dispatch_mode") or "").strip()
        for worker in workers
        if str(worker.get("run_id") or "").strip()
    }

    def related_live_worker_covers_task(task: dict[str, Any]) -> bool:
        expected_actor = expected_task_actor(task)
        if not expected_actor:
            return False
        task_id = str(task.get("id") or "").strip()
        if not task_id:
            return False

        parent_id = str(task.get("helper_parent") or "").strip()
        if parent_id:
            for worker in live_workers_by_task.get(parent_id, []):
                if canonical_agent_name(worker.get("actor") or worker.get("agent_id")) == expected_actor:
                    return True

        for related_id, related_task in task_map.items():
            if str(related_task.get("helper_parent") or "").strip() != task_id:
                continue
            for worker in live_workers_by_task.get(related_id, []):
                if canonical_agent_name(worker.get("actor") or worker.get("agent_id")) == expected_actor:
                    return True

        return False

    def push(payload: dict[str, Any]) -> None:
        key = str(payload.get("id") or f"{payload.get('type')}:{payload.get('task_id')}:{payload.get('worker_run_id')}:{payload.get('queue_event_id')}")
        if key in seen:
            return
        payload.setdefault("resolution_hint", mismatch_resolution_hint(payload))
        seen.add(key)
        mismatches.append(payload)

    for worker in live_workers:
        task_id = str(worker.get("task_id") or "").strip()
        if task_id:
            live_workers_by_task.setdefault(task_id, []).append(worker)
        else:
            push(
                {
                    "id": f"worker-without-task:{worker.get('run_id')}",
                    "type": "worker_without_task",
                    "severity": "medium",
                    "title": "Live worker 沒有綁到 task",
                    "summary": f"{worker.get('actor') or '-'} 的 worker 已在跑，但沒有 task_id。",
                    "worker_run_id": worker.get("run_id"),
                    "detected_at": worker.get("last_event_at") or worker.get("started_at"),
                }
            )
            continue

        task = task_map.get(task_id)
        if task is None:
            if str(worker.get("dispatch_mode") or "").strip() in {"discussion_planning", "coordination"}:
                continue
            if resolver.source(task_id) == "archive":
                continue
            if worker.get("task_source") == "handoff":
                continue
            push(
                {
                    "id": f"worker-task-missing:{worker.get('run_id')}",
                    "type": "worker_task_missing",
                    "severity": "high",
                    "title": "Live worker 指向不存在的 task",
                    "summary": f"{worker.get('actor') or '-'} 的 worker 綁到 {task_id}，但 task board 找不到這個 task。",
                    "task_id": task_id,
                    "worker_run_id": worker.get("run_id"),
                    "detected_at": worker.get("last_event_at") or worker.get("started_at"),
                }
            )
            continue

        task_status = str(task.get("status") or "").lower()
        expected_actor = expected_task_actor(task)
        actual_actor = canonical_agent_name(worker.get("actor") or worker.get("agent_id"))
        if expected_actor and actual_actor and expected_actor != actual_actor:
            push(
                {
                    "id": f"worker-assignment:{worker.get('run_id')}",
                    "type": "worker_assignment_mismatch",
                    "severity": "medium" if task_status == "review" else "high",
                    "title": "Live worker 與 task 指派對不上",
                    "summary": f"{task_id} 目前應由 {expected_actor} 接手，但 live worker 來自 {actual_actor}。",
                    "task_id": task_id,
                    "worker_run_id": worker.get("run_id"),
                    "expected_actor": expected_actor,
                    "actual_actor": actual_actor,
                    "detected_at": worker.get("last_event_at") or worker.get("started_at"),
                }
            )

        if worker.get("bucket") == "running" and task_status == "todo":
            push(
                {
                    "id": f"running-worker-on-todo:{worker.get('run_id')}",
                    "type": "running_worker_on_todo",
                    "severity": "medium",
                    "title": "Worker 已在跑，但 task 還是 todo",
                    "summary": f"{task_id} 有 live running worker，但 task status 仍是 todo。",
                    "task_id": task_id,
                    "worker_run_id": worker.get("run_id"),
                    "detected_at": worker.get("last_event_at") or worker.get("started_at"),
                }
            )

        if worker.get("bucket") == "running" and task_status == "done":
            push(
                {
                    "id": f"running-worker-on-done:{worker.get('run_id')}",
                    "type": "running_worker_on_done",
                    "severity": "high",
                    "title": "Task 已完成，但 worker 仍在跑",
                    "summary": f"{task_id} 已是 done，但還有 live running worker。",
                    "task_id": task_id,
                    "worker_run_id": worker.get("run_id"),
                    "detected_at": worker.get("last_event_at") or worker.get("started_at"),
                }
            )

    for task in state.get("tasks", []):
        task_status = str(task.get("status") or "").lower()
        if task_status != "in_progress":
            continue
        expected_actor = expected_task_actor(task)
        if str(task.get("id") or "").strip() in pending_approval_task_ids:
            continue
        if live_workers_by_task.get(task["id"]):
            continue
        if related_live_worker_covers_task(task):
            continue
        push(
            {
                "id": f"active-task-without-worker:{task['id']}",
                "type": "active_task_without_worker",
                "severity": "medium",
                "title": "Active task 沒有 live worker",
                "summary": f"{task['id']} 在 task board 上是 {task_status}，但目前沒有對應的 live worker。",
                "task_id": task["id"],
                "expected_actor": expected_actor,
                "detected_at": task.get("last_update"),
            }
        )

    live_queue_ids = {str(worker.get("queue_event_id") or "") for worker in live_workers if worker.get("queue_event_id")}
    for event in queue_events:
        event_status = str(event.get("status") or "").lower()
        if event_status not in {"started", "manual_pending"}:
            continue
        if (
            str(event.get("run_id") or "").strip() in pending_approval_run_ids
            or str(event.get("task_id") or "").strip() in pending_approval_task_ids
        ):
            continue
        if str(event.get("id") or "") in live_queue_ids:
            continue
        push(
            {
                "id": f"queue-without-worker:{event.get('id')}",
                "type": "queue_started_without_worker",
                "severity": "medium",
                "title": "Queue record 已啟動，但找不到 live worker",
                "summary": f"{event.get('task_id') or event.get('id')} 的 queue record 已是 {event_status}，但 runtime 沒有對應 worker。",
                "task_id": event.get("task_id"),
                "queue_event_id": event.get("id"),
                "detected_at": event.get("last_event_at"),
            }
        )

    for approval in (approval_state.get("pending") or []):
        task_id = str(approval.get("task_id") or "").strip()
        worker_run_id = str(approval.get("worker_run_id") or "").strip()
        if approval_worker_modes.get(worker_run_id) in {"discussion_planning", "coordination"}:
            continue
        if not task_id or task_id in task_map or resolver.source(task_id) == "archive":
            continue
        push(
            {
                "id": f"approval-missing-task:{approval.get('id') or approval.get('approval_id') or task_id}",
                "type": "approval_missing_task",
                "severity": "medium",
                "title": "Approval queue 指向不存在的 task",
                "summary": f"待批准項目 {task_id} 已不在 task board 中。",
                "task_id": task_id,
                "detected_at": approval.get("created_at"),
            }
        )

    severity_order = {"high": 0, "medium": 1, "low": 2}
    mismatches.sort(
        key=lambda item: (
            severity_order.get(str(item.get("severity") or "medium"), 9),
            str(item.get("detected_at") or ""),
        )
    )
    return live_workers, mismatches


def normalized_source_ref(task: dict[str, Any] | None) -> dict[str, Any]:
    if not isinstance(task, dict):
        return {}
    payload = task.get("source_ref")
    if not isinstance(payload, dict):
        return {}
    normalized: dict[str, Any] = {}
    for key, value in payload.items():
        if value is None:
            continue
        text = str(value).strip()
        if not text:
            continue
        normalized[str(key)] = text
    return normalized


def build_bridge_summary(state: dict[str, Any], planning: dict[str, Any]) -> dict[str, Any]:
    resolver = task_resolver(state)
    resolver.active_task_map()
    proposed = planning.get("proposed_execution_tasks") or []
    contract = planning.get("materialization_contract") if isinstance(planning.get("materialization_contract"), dict) else {}
    artifacts = planning.get("artifacts") if isinstance(planning.get("artifacts"), dict) else {}
    consensus_packet = str(contract.get("consensus_packet") or ((artifacts.get("consensus_packet") or {}).get("path")) or "").strip()
    execution_materialization = str(
        contract.get("execution_materialization")
        or ((artifacts.get("execution_materialization") or {}).get("path"))
        or ""
    ).strip()
    session_id = str(contract.get("session_id") or planning.get("session_id") or "").strip()
    planning_backed_tasks = [
        task
        for task in state.get("tasks", [])
        if str(task.get("source_plane") or "").strip().lower() == "planning"
    ]

    status_counts = {
        "done": 0,
        "review_approved": 0,
        "in_progress": 0,
        "review": 0,
        "todo": 0,
        "blocked": 0,
    }
    pending_proposals: list[dict[str, Any]] = []
    active_materialized: list[dict[str, Any]] = []
    materialized_task_ids: list[str] = []
    missing_source_ref_count = 0
    current_session_materialized = 0

    for proposal in proposed:
        task_id = str(proposal.get("id") or "").strip()
        if not task_id:
            continue
        current = resolver.get(task_id)
        if current is None:
            pending_proposals.append(
                {
                    "id": task_id,
                    "title": str(proposal.get("title") or "").strip(),
                    "summary_zh": str(proposal.get("summary_zh") or "").strip(),
                    "owner": str(proposal.get("owner") or "").strip(),
                    "reviewer": str(proposal.get("reviewer") or "").strip(),
                }
            )
            continue

        materialized_task_ids.append(task_id)
        current_status = str(current.get("status") or "").lower()
        if current_status in status_counts:
            status_counts[current_status] += 1
        source_ref = normalized_source_ref(current)
        if not source_ref:
            missing_source_ref_count += 1
        elif session_id and str(source_ref.get("session_id") or "").strip() == session_id:
            current_session_materialized += 1
        if current_status != "done":
            active_materialized.append(
                {
                    "id": task_id,
                    "title": str(current.get("title") or proposal.get("title") or "").strip(),
                    "summary_zh": str(current.get("summary_zh") or proposal.get("summary_zh") or "").strip(),
                    "status": str(current.get("status") or "").strip(),
                    "owner": str(current.get("owner") or "").strip(),
                    "reviewer": str(current.get("reviewer") or "").strip(),
                }
            )

    return {
        "source_plane": "planning",
        "session_id": session_id,
        "phase": str(contract.get("phase") or planning.get("phase") or "").strip(),
        "profile": str(contract.get("profile") or planning.get("profile") or "").strip(),
        "planning_dir": str(contract.get("planning_dir") or planning.get("planning_dir") or "").strip(),
        "session_file": str(contract.get("session_file") or planning.get("session_file") or "").strip(),
        "consensus_packet": consensus_packet,
        "execution_materialization": execution_materialization,
        "proposed_total": len(proposed),
        "materialized_count": len(materialized_task_ids),
        "pending_materialization_count": len(pending_proposals),
        "done": status_counts["done"],
        "review_approved": status_counts["review_approved"],
        "in_progress": status_counts["in_progress"],
        "review": status_counts["review"],
        "todo": status_counts["todo"],
        "blocked": status_counts["blocked"],
        "materialized_task_ids": materialized_task_ids,
        "pending_proposals": pending_proposals,
        "active_materialized_tasks": active_materialized,
        "planning_backed_total": len(planning_backed_tasks),
        "planning_backed_active": sum(
            1 for task in planning_backed_tasks if str(task.get("status") or "").lower() in {"todo", "in_progress", "review", "review_approved", "blocked"}
        ),
        "current_session_materialized": current_session_materialized,
        "missing_source_ref_count": missing_source_ref_count,
    }


def coordination_payload_resolved(entry: dict[str, Any] | None) -> bool:
    if not isinstance(entry, dict):
        return False
    payload = entry.get("payload") if isinstance(entry.get("payload"), dict) else {}
    if payload.get("resolved_at"):
        return True
    status = str(payload.get("status") or "").strip().lower()
    return status in {"resolved", "completed", "done"}


def normalize_coordination_token(value: Any) -> str:
    return str(value or "").strip().lower().replace("-", "_").replace(" ", "_")


def coordination_payload_status(entry: dict[str, Any] | None) -> str:
    if not isinstance(entry, dict):
        return ""
    payload = entry.get("payload") if isinstance(entry.get("payload"), dict) else {}
    return normalize_coordination_token(payload.get("status"))


def coordination_payload_field(entry: dict[str, Any] | None, field: str) -> Any:
    if not isinstance(entry, dict):
        return None
    payload = entry.get("payload") if isinstance(entry.get("payload"), dict) else {}
    return payload.get(field)


def load_local_coordination_payload(path_value: str) -> dict[str, Any] | None:
    candidate = str(path_value or "").strip()
    if not candidate or candidate.startswith("../") or "://" in candidate:
        return None
    local_path = ROOT / candidate
    if not local_path.exists() or not local_path.is_file():
        return None
    try:
        text = local_path.read_text(encoding="utf-8")
        if local_path.suffix == ".json":
            payload = json.loads(text)
        else:
            if yaml is None:
                return None
            payload = yaml.safe_load(text)
    except (OSError, json.JSONDecodeError, *YAML_ERROR_TYPES):
        return None
    return payload if isinstance(payload, dict) else None


def coordination_repo_root(repo_id: str) -> Path | None:
    config = status_runtime_config()
    root = repository_local_path(config, repo_id)
    if isinstance(root, Path):
        return root
    if repo_id == "front_ai_trading_system":
        fallback = ROOT.parent / "front-ai-trading-system"
        return fallback if fallback.exists() else None
    if repo_id == "pantheon":
        return ROOT
    return None


def coordination_audit_matches(repo_root: Path | None, feature_id: str, marker: str) -> bool:
    if repo_root is None:
        return False
    audit_dir = repo_root / ".coordination" / "audit"
    if not audit_dir.exists():
        return False
    return any(audit_dir.glob(f"{feature_id}-{marker}-*.json"))


def coordination_repo_payload_exists(repo_root: Path | None, rel_path: str | None) -> bool:
    candidate = str(rel_path or "").strip()
    if repo_root is None or not candidate:
        return False
    if candidate.startswith("/") or ".." in candidate:
        return False
    return (repo_root / candidate).is_file()


def coordination_payload_has_runtime_verification(entry: dict[str, Any] | None) -> bool:
    payload = entry.get("payload") if isinstance(entry, dict) else None
    if not isinstance(payload, dict):
        return False
    if payload.get("runtime_verified_at") or payload.get("verified_runtime_ref"):
        return True
    payload_type = normalize_coordination_token(payload.get("type"))
    return payload_type in {"needs_runtime", "bff_gap"} and bool(payload.get("resolved_at"))


def coordination_state_flags(feature: dict[str, Any]) -> dict[str, bool]:
    feature_id = str(feature.get("feature_id") or "").strip()
    contract_ready = coordination_payload_entry(feature, "responses", "contract-ready")
    lovable_task = coordination_payload_entry(feature, "responses", "lovable-ui-task")
    backend_delivery = coordination_payload_entry(feature, "responses", "backend-delivery")
    ui_done = coordination_payload_entry(feature, "requests", "ui-done")
    frontend_feedback = coordination_payload_entry(feature, "requests", "frontend-feedback")
    frontend_feedback_response = coordination_payload_entry(feature, "responses", "frontend-feedback")
    bff_gap = coordination_payload_entry(feature, "requests", "bff-gap")
    needs_runtime = coordination_payload_entry(feature, "requests", "needs-runtime")

    front_root = coordination_repo_root("front_ai_trading_system")
    pantheon_root = coordination_repo_root("pantheon")
    mirrored_contract_path = f".coordination/responses/{feature_id}-contract-ready.yaml" if feature_id else None
    mirrored_delivery_path = f".coordination/responses/{feature_id}-backend-delivery.yaml" if feature_id else None

    mirrored_to_front = bool(feature.get("mirrored_to_target_repo")) or coordination_repo_payload_exists(front_root, mirrored_contract_path)
    if not mirrored_to_front:
        mirrored_to_front = coordination_repo_payload_exists(front_root, mirrored_delivery_path)

    dispatch_recorded = bool(feature.get("last_dispatched_at")) or coordination_audit_matches(
        pantheon_root, feature_id, "dispatch-emitted"
    )
    receiver_visible = mirrored_to_front and (
        bool(feature.get("last_dispatched_at"))
        or coordination_audit_matches(front_root, feature_id, "received")
    )

    lovable_consumed = any(bool(entry) for entry in (ui_done, frontend_feedback, frontend_feedback_response, bff_gap, needs_runtime))
    ui_activated = any(bool(entry) for entry in (ui_done, frontend_feedback, frontend_feedback_response))
    runtime_verified = any(
        coordination_payload_has_runtime_verification(entry)
        for entry in (needs_runtime, bff_gap, ui_done, frontend_feedback, frontend_feedback_response, backend_delivery)
    )

    return {
        "backend_route_live": bool(contract_ready or backend_delivery),
        "pantheon_handoff_published": bool(contract_ready or lovable_task or backend_delivery),
        "mirrored_to_front_default_branch": mirrored_to_front,
        "dispatch_emitted": dispatch_recorded,
        "front_receiver_applied": receiver_visible,
        "lovable_consumed": lovable_consumed,
        "ui_activated": ui_activated,
        "runtime_verified": runtime_verified,
    }


def coordination_local_response_path(feature: dict[str, Any], payload_type: str) -> str | None:
    feature_id = str(feature.get("feature_id") or "").strip()
    if not feature_id:
        return None
    candidate = ROOT / ".coordination" / "responses" / f"{feature_id}-{payload_type}.yaml"
    if candidate.exists():
        return str(candidate.relative_to(ROOT))
    return None


def coordination_payload_entry(feature: dict[str, Any], bucket: str, payload_type: str) -> dict[str, Any] | None:
    typed_key = f"{bucket}_by_type"
    typed_entries = feature.get(typed_key)
    if isinstance(typed_entries, dict):
        candidate = typed_entries.get(payload_type)
        if isinstance(candidate, dict):
            if bucket == "responses" and payload_type == "frontend-feedback":
                local_payload = load_local_coordination_payload(str(candidate.get("path") or ""))
                if isinstance(local_payload, dict):
                    overlaid = dict(candidate)
                    overlaid["payload"] = local_payload
                    return overlaid
            return candidate

    latest_key = "latest_request" if bucket == "requests" else "latest_response"
    latest_path_key = f"{latest_key}_path"
    latest_payload = feature.get(latest_key)
    if isinstance(latest_payload, dict) and str(latest_payload.get("type") or "").strip() == payload_type:
        return {
            "type": payload_type,
            "path": feature.get(latest_path_key) or feature.get("latest_path"),
            "payload": latest_payload,
            "updated_at": latest_payload.get("updated_at") or latest_payload.get("created_at") or feature.get("last_updated_at"),
            "source_repo_id": feature.get("source_repo_id"),
            "target_repo_id": feature.get("target_repo_id"),
        }

    if bucket == "responses" and payload_type == "frontend-feedback":
        local_path = coordination_local_response_path(feature, payload_type)
        if local_path:
            local_payload = load_local_coordination_payload(local_path)
            if isinstance(local_payload, dict):
                return {
                    "type": payload_type,
                    "path": local_path,
                    "payload": local_payload,
                    "updated_at": local_payload.get("reviewed_at") or feature.get("last_updated_at"),
                    "source_repo_id": feature.get("source_repo_id"),
                    "target_repo_id": feature.get("target_repo_id"),
                }

    if bucket == "responses" and payload_type == "lovable-ui-task" and isinstance(feature.get("lovable_task"), dict):
        lovable_payload = feature["lovable_task"]
        return {
            "type": payload_type,
            "path": feature.get("lovable_task_path"),
            "payload": lovable_payload,
            "updated_at": lovable_payload.get("updated_at") or lovable_payload.get("created_at") or feature.get("last_updated_at"),
            "source_repo_id": feature.get("source_repo_id"),
            "target_repo_id": feature.get("target_repo_id"),
        }

    return None


def coordination_review_snapshot(feature_id: str | None) -> dict[str, str] | None:
    candidate = str(feature_id or "").strip()
    if not candidate:
        return None
    review_path = ROOT / ".coordination" / "reviews" / f"{candidate}-review.md"
    if not review_path.exists():
        return None
    try:
        text = review_path.read_text(encoding="utf-8")
    except OSError:
        return {"path": str(review_path.relative_to(ROOT)), "disposition": "reviewed"}

    lowered = text.lower()
    disposition = "reviewed"
    decision_sections = re.findall(
        r"(?ims)^##\s+(?:final\s+decision|decision)\s*\n+(.*?)(?=^##\s|\Z)",
        text,
    )
    scoped_text = decision_sections[-1].lower() if decision_sections else lowered
    if (
        "follow-up required" in scoped_text
        or "not loop-complete" in scoped_text
        or "required follow-up" in scoped_text
        or "changes requested" in scoped_text
        or "blocked" in scoped_text
    ):
        disposition = "follow_up_required"
    elif "task scope" in scoped_text or "acceptance gate" in scoped_text:
        disposition = "reviewed"
    elif (
        "approved" in scoped_text
        or "loop is complete" in scoped_text
        or "loop-complete" in scoped_text
        or "loop complete" in scoped_text
        or "loop can close" in scoped_text
    ):
        disposition = "approved"
    return {
        "path": str(review_path.relative_to(ROOT)),
        "disposition": disposition,
    }


def coordination_stage(feature: dict[str, Any]) -> tuple[str, str]:
    frontend_feedback = coordination_payload_entry(feature, "requests", "frontend-feedback")
    frontend_feedback_response = coordination_payload_entry(feature, "responses", "frontend-feedback")
    ui_done = coordination_payload_entry(feature, "requests", "ui-done")
    bff_gap = coordination_payload_entry(feature, "requests", "bff-gap")
    contract_ready = coordination_payload_entry(feature, "responses", "contract-ready")
    lovable_task = coordination_payload_entry(feature, "responses", "lovable-ui-task")
    backend_delivery = coordination_payload_entry(feature, "responses", "backend-delivery")
    review = coordination_review_snapshot(feature.get("feature_id"))

    response_disposition = normalize_coordination_token(coordination_payload_field(frontend_feedback_response, "disposition"))
    response_can_close = bool(coordination_payload_field(frontend_feedback_response, "can_close"))
    response_lovable_status = normalize_coordination_token(coordination_payload_field(frontend_feedback_response, "lovable_ui_task_status"))
    response_coordination_stage = normalize_coordination_token(coordination_payload_field(frontend_feedback_response, "coordination_stage"))
    response_next_action = str(coordination_payload_field(frontend_feedback_response, "next_action") or "").strip()
    ui_status = coordination_payload_status(ui_done)
    ui_disposition = normalize_coordination_token(coordination_payload_field(ui_done, "pantheon_disposition"))
    lovable_status = coordination_payload_status(lovable_task)
    backend_status = coordination_payload_status(backend_delivery)

    response_marks_complete = response_can_close or response_disposition in {"approved", "close", "loop_complete"}
    response_marks_followup = response_disposition in {"blocked", "follow_up", "follow_up_required"} or response_coordination_stage in {"blocked", "follow_up", "follow_up_required"}
    explicit_loop_complete = (
        response_marks_complete
        or ui_disposition == "loop_complete"
        or lovable_status == "loop_complete"
        or backend_status == "loop_complete"
        or response_lovable_status == "loop_complete"
    )
    explicit_closed = (
        ui_status == "closed"
        or lovable_status == "closed"
        or response_lovable_status == "closed"
    )

    if explicit_loop_complete:
        return "loop_complete", "ODay Plus closeout record marks the current packet loop complete."

    if response_marks_followup:
        if explicit_closed and not response_coordination_stage and response_next_action and response_next_action.lower() != "none":
            # Keep the loop visible as follow-up when the response explicitly names a next action.
            pass
        elif explicit_closed and not response_coordination_stage:
            return "closed", "Current packet record is closed for this scope; reopen only if a later follow-up cycle is dispatched."
        return "frontend_feedback_reviewed_followup", (
            f"Orchestrator review is complete; follow-up remains ({response_next_action})."
            if response_next_action and response_next_action.lower() != "none"
            else "Orchestrator review is complete; follow-up remains per the closeout response."
        )

    if explicit_closed:
        return "closed", "Current packet record is closed for this scope; reopen only if a later follow-up cycle is dispatched."

    if frontend_feedback:
        if review:
            if review.get("disposition") == "approved":
                return "frontend_feedback_reviewed", "The orchestrator review packet approves loop closeout; finalize the closure record."
            if review.get("disposition") == "follow_up_required":
                return "frontend_feedback_reviewed_followup", "Orchestrator review is complete; follow-up remains per the review packet."
            return "frontend_feedback_reviewed", "The orchestrator review packet exists; inspect the recorded disposition."
        return "frontend_feedback_received", "The orchestrator should review the frontend feedback bundle and decide follow-up work."
    if ui_done:
        if review:
            if review.get("disposition") == "approved":
                return "ui_done_reviewed", "The orchestrator reviewed the ui-done handoff; finalize the next closure or publish step."
            if review.get("disposition") == "follow_up_required":
                return "ui_done_reviewed_followup", "The orchestrator reviewed the ui-done handoff; follow-up remains per the review packet."
            return "ui_done_reviewed", "The orchestrator review packet exists for the ui-done handoff; inspect the recorded disposition."
        return "ui_done_received", "The orchestrator should pick up review and integration from the returned ui-done handoff."
    if bff_gap and not coordination_payload_resolved(bff_gap):
        return "bff_gap_open", "ODay Plus must resolve the open BFF gap before the front-end lane can continue."
    if lovable_task or feature.get("lovable_task_path"):
        return "waiting_for_lovable", "Lovable or the front-end lane can implement the screen and emit ui-done when finished."
    if contract_ready:
        return "contract_ready", "Supervisor should publish or mirror the Lovable task packet from the contract-ready bundle."
    current_type = str(feature.get("current_payload_type") or feature.get("status") or "unknown").strip().lower().replace("-", "_")
    return current_type or "unknown", str(feature.get("next_step") or feature.get("summary") or "Awaiting next coordination payload.")


def build_coordination_summary(orchestrator_state: dict[str, Any] | None) -> dict[str, Any]:
    orchestrator = orchestrator_state or {}
    coordination = orchestrator.get("coordination") if isinstance(orchestrator.get("coordination"), dict) else {}
    raw_features = coordination.get("features") if isinstance(coordination.get("features"), dict) else {}

    features: list[dict[str, Any]] = []
    counts = {
        "tracked_features": 0,
        "lovable_ready": 0,
        "mirrored_to_target_repo": 0,
        "waiting_for_lovable": 0,
        "ui_done_received": 0,
        "frontend_feedback_received": 0,
        "open_bff_gaps": 0,
        "backend_route_live": 0,
        "pantheon_handoff_published": 0,
        "mirrored_to_front_default_branch": 0,
        "dispatch_emitted": 0,
        "front_receiver_applied": 0,
        "lovable_consumed": 0,
        "ui_activated": 0,
        "runtime_verified": 0,
    }

    for feature_id in sorted(raw_features):
        feature = raw_features.get(feature_id)
        if not isinstance(feature, dict):
            continue

        contract_ready = coordination_payload_entry(feature, "responses", "contract-ready")
        lovable_task = coordination_payload_entry(feature, "responses", "lovable-ui-task")
        ui_done = coordination_payload_entry(feature, "requests", "ui-done")
        frontend_feedback_request = coordination_payload_entry(feature, "requests", "frontend-feedback")
        frontend_feedback_response = coordination_payload_entry(feature, "responses", "frontend-feedback")
        frontend_feedback = frontend_feedback_request or frontend_feedback_response
        bff_gap = coordination_payload_entry(feature, "requests", "bff-gap")
        review = coordination_review_snapshot(feature_id)
        stage, next_action = coordination_stage(feature)
        state_flags = coordination_state_flags(feature)
        mirrored = bool(state_flags.get("mirrored_to_front_default_branch"))
        lovable_ready = bool(lovable_task or feature.get("lovable_task_path"))
        open_bff_gap = bool(stage == "bff_gap_open" and bff_gap and not coordination_payload_resolved(bff_gap))

        feature_summary = {
            "feature_id": feature_id,
            "screen": feature.get("screen"),
            "summary": feature.get("summary"),
            "source_repo": feature.get("source_repo"),
            "source_repo_id": feature.get("source_repo_id"),
            "target_repo_id": feature.get("target_repo_id"),
            "target_agent": feature.get("target_agent"),
            "worker_kind": feature.get("worker_kind"),
            "current_payload_type": feature.get("current_payload_type"),
            "stage": stage,
            "next_action": next_action,
            "last_updated_at": feature.get("last_updated_at"),
            "last_dispatched_at": feature.get("last_dispatched_at"),
            "lovable_ready": lovable_ready,
            "mirrored_to_target_repo": mirrored,
            "has_contract_ready": bool(contract_ready),
            "has_lovable_task": bool(lovable_task or feature.get("lovable_task_path")),
            "has_ui_done": bool(ui_done),
            "has_frontend_feedback": bool(frontend_feedback),
            "has_bff_gap": bool(bff_gap),
            "bff_gap_open": open_bff_gap,
            "state_flags": state_flags,
            "review_path": review.get("path") if isinstance(review, dict) else None,
            "review_disposition": review.get("disposition") if isinstance(review, dict) else None,
            "paths": {
                "contract_ready": contract_ready.get("path") if isinstance(contract_ready, dict) else None,
                "lovable_task": lovable_task.get("path") if isinstance(lovable_task, dict) else feature.get("lovable_task_path"),
                "lovable_prompt": feature.get("lovable_prompt_path"),
                "ui_done": ui_done.get("path") if isinstance(ui_done, dict) else None,
                "frontend_feedback": frontend_feedback.get("path") if isinstance(frontend_feedback, dict) else None,
                "bff_gap": bff_gap.get("path") if isinstance(bff_gap, dict) else None,
                "review": review.get("path") if isinstance(review, dict) else None,
            },
        }
        features.append(feature_summary)

        counts["tracked_features"] += 1
        counts["lovable_ready"] += int(lovable_ready)
        counts["mirrored_to_target_repo"] += int(mirrored)
        counts["waiting_for_lovable"] += int(stage == "waiting_for_lovable")
        counts["ui_done_received"] += int(bool(ui_done))
        counts["frontend_feedback_received"] += int(bool(frontend_feedback))
        counts["open_bff_gaps"] += int(open_bff_gap)
        for flag_name, enabled in state_flags.items():
            counts[flag_name] += int(bool(enabled))

    return {
        "last_scan_at": coordination.get("last_scan_at"),
        "counts": counts,
        "features": features,
    }


def build_dashboard_bundle(
    state: dict[str, Any],
    planning_state: dict[str, Any] | None,
    orchestrator_state: dict[str, Any] | None,
    approval_state: dict[str, Any] | None,
) -> dict[str, Any]:
    planning = planning_state or {}
    orchestrator = orchestrator_state or {}
    approvals = approval_state or {}
    config = status_runtime_config()
    dispatch_policy = build_dispatch_policy_summary(config)
    resolver = task_resolver(state)
    task_map = resolver.active_task_map()
    archive_index = load_archive_index()
    archive_counts = archive_index.get("counts", {}) if isinstance(archive_index.get("counts"), dict) else {}
    recent_terminal_tasks = orchestrator.get("recent_terminal_tasks")
    if not isinstance(recent_terminal_tasks, list):
        recent_terminal_tasks = recent_terminal_summaries(limit=task_archive_recent_limit())
    workers = normalize_runtime_workers(state, orchestrator)
    queue_events = [
        event
        for event in normalize_runtime_queue(orchestrator)
        if str(event.get("status") or "").lower() not in {"completed", "failed"}
        and resolver.dependency_status(str(event.get("task_id") or "")) not in {"done", TASK_TERMINAL_SUPERSEDED}
    ]
    live_workers, mismatches = detect_truth_mismatches(
        state,
        workers,
        queue_events,
        approvals,
        resolver,
        orchestrator,
    )
    bridge_summary = build_bridge_summary(state, planning)
    coordination_summary = build_coordination_summary(orchestrator)
    supervisor_state = orchestrator.get("supervisor") if isinstance(orchestrator.get("supervisor"), dict) else {}

    live_workers_by_task: dict[str, list[dict[str, Any]]] = {}
    for worker in live_workers:
        task_id = str(worker.get("task_id") or "").strip()
        if task_id:
            live_workers_by_task.setdefault(task_id, []).append(worker)

    dispatch_pauses = (
        orchestrator.get("provider_guardrails", {}).get("dispatch_pauses")
        if isinstance(orchestrator.get("provider_guardrails"), dict)
        and isinstance(orchestrator.get("provider_guardrails", {}).get("dispatch_pauses"), dict)
        else orchestrator.get("dispatch_pauses")
        if isinstance(orchestrator.get("dispatch_pauses"), dict)
        else {}
    )
    paused_actors = {str(actor or "").strip().lower() for actor in dispatch_pauses.keys() if str(actor or "").strip()}
    actor_loads: dict[str, int] = {}
    for worker in live_workers:
        if str(worker.get("bucket") or "").lower() not in {"running", "pending"}:
            continue
        actor = canonical_agent_name(worker.get("actor") or worker.get("provider"))
        if not actor:
            continue
        actor_key = actor.lower()
        actor_loads[actor_key] = actor_loads.get(actor_key, 0) + 1

    ready_now = 0
    dependency_ready = 0
    in_progress = 0
    in_review = 0
    blocked = 0
    review_approved = 0
    done = int(archive_counts.get("completed") or 0)
    superseded = int(archive_counts.get(TASK_TERMINAL_SUPERSEDED) or 0)
    for task in state.get("tasks", []):
        status = str(task.get("status") or "").lower()
        if status == "todo" and all(dependency_is_satisfied(resolver, dep_id) for dep_id in task.get("depends_on", [])):
            dependency_ready += 1
            owner = canonical_agent_name(task.get("owner"))
            owner_key = owner.lower()
            if not owner_key:
                continue
            if owner_key in paused_actors:
                continue
            if any(worker.get("bucket") in {"running", "pending"} for worker in live_workers_by_task.get(str(task.get("id") or ""), [])):
                continue
            if actor_loads.get(owner_key, 0) >= dashboard_agent_capacity(config, owner):
                continue
            ready_now += 1
        elif status == "in_progress":
            in_progress += 1
        elif status == "review":
            in_review += 1
        elif status == "blocked":
            blocked += 1
        elif status == "review_approved":
            review_approved += 1

    worker_task_links: list[dict[str, Any]] = []
    mismatch_index: dict[tuple[str, str], list[str]] = {}
    mismatch_detail_index: dict[tuple[str, str], list[dict[str, Any]]] = {}
    for mismatch in mismatches:
        task_id = str(mismatch.get("task_id") or "")
        run_id = str(mismatch.get("worker_run_id") or "")
        mismatch_index.setdefault((task_id, run_id), []).append(str(mismatch.get("type") or "mismatch"))
        mismatch_detail_index.setdefault((task_id, run_id), []).append(mismatch)
    queue_map = {str(event.get("id") or ""): event for event in queue_events}
    for worker in live_workers:
        task_id = str(worker.get("task_id") or "")
        task = task_map.get(task_id, {})
        if not task and worker.get("task_source") == "handoff" and isinstance(worker.get("handoff"), dict):
            handoff = worker["handoff"]
            task = {
                "id": task_id,
                "title": "Pending handoff",
                "summary_zh": handoff.get("message"),
                "next": handoff.get("message"),
                "status": handoff.get("status") or "pending",
                "owner": handoff.get("to"),
                "reviewer": handoff.get("from"),
                "source_plane": "handoff",
                "source_ref": {"handoff_from": handoff.get("from"), "handoff_to": handoff.get("to")},
            }
        queue_event = queue_map.get(str(worker.get("queue_event_id") or ""), {})
        linked_mismatches = mismatch_detail_index.get((task_id, str(worker.get("run_id") or "")), [])
        worker_task_links.append(
            {
                "task_id": task_id or None,
                "task_title": task.get("title"),
                "task_summary": task.get("summary_zh"),
                "task_next": task.get("next"),
                "task_status": task.get("status"),
                "owner": task.get("owner"),
                "reviewer": task.get("reviewer"),
                "expected_actor": expected_task_actor(task) if task else None,
                "source_plane": task.get("source_plane"),
                "source_ref": normalized_source_ref(task),
                "worker_run_id": worker.get("run_id"),
                "queue_event_id": worker.get("queue_event_id"),
                "queue_status": queue_event.get("status"),
                "queue_last_event_at": queue_event.get("last_event_at"),
                "actor": worker.get("actor"),
                "provider": worker.get("provider"),
                "task_source": worker.get("task_source"),
                "worker_status": worker.get("status"),
                "runtime_bucket": worker.get("bucket"),
                "dispatch_reason": worker.get("reason"),
                "mode": worker.get("dispatch_mode"),
                "delivery_mode": worker.get("delivery_mode"),
                "last_event_at": worker.get("last_event_at"),
                "last_error": worker.get("last_error"),
                "mismatch_flags": mismatch_index.get((task_id, str(worker.get("run_id") or "")), []),
                "mismatch_count": len(linked_mismatches),
                "resolution_hints": [str(item.get("resolution_hint") or "") for item in linked_mismatches if str(item.get("resolution_hint") or "")],
            }
        )

    proposed = planning.get("proposed_execution_tasks") or []
    materialized_count = int(bridge_summary.get("materialized_count") or 0)
    runtime_mode = str(planning.get("runtime_mode") or "supervisor_managed_execution")
    planning_status = str(planning.get("status") or "inactive")
    supervisor_focus = str(supervisor_state.get("focus_mode") or "").strip()
    if supervisor_focus in {"planning", "execution"}:
        focus_mode = supervisor_focus
        focus_mode_source = "supervisor"
    else:
        focus_mode = "planning" if planning_status in {"active", "human_required"} else "execution" if runtime_mode == "supervisor_managed_execution" else "execution"
        focus_mode_source = "planning_state_fallback"

    live_worker_queue_ids = {str(worker.get("queue_event_id") or "") for worker in live_workers if str(worker.get("queue_event_id") or "")}
    computed_mode_occupancy = {
        "planning": {"running": 0, "pending": 0, "queued": 0},
        "execution": {"running": 0, "pending": 0, "queued": 0},
        "coordination": {"running": 0, "pending": 0, "queued": 0},
    }
    dispatch_mode_map = {
        "discussion_planning": "planning",
        "execution": "execution",
        "coordination": "coordination",
    }
    for worker in live_workers:
        mode_name = dispatch_mode_map.get(str(worker.get("dispatch_mode") or "").strip())
        if not mode_name:
            continue
        bucket_name = "running" if worker.get("bucket") == "running" else "pending"
        computed_mode_occupancy[mode_name][bucket_name] += 1
    for event in queue_events:
        event_id = str(event.get("id") or "")
        if event_id and event_id in live_worker_queue_ids:
            continue
        mode_name = dispatch_mode_map.get(str(event.get("dispatch_mode") or "").strip())
        if not mode_name:
            continue
        computed_mode_occupancy[mode_name]["queued"] += 1
    mode_occupancy = computed_mode_occupancy

    lanes: dict[str, dict[str, int]] = {}
    for worker in workers:
        actor = str(worker.get("actor") or "-")
        lane = lanes.setdefault(actor, {"running": 0, "pending": 0, "transition": 0, "completed": 0, "failed": 0})
        bucket = str(worker.get("bucket") or "pending")
        if bucket in {"running", "pending"} and not worker.get("is_live_runtime"):
            continue
        lane[bucket] = lane.get(bucket, 0) + 1
        if worker.get("status") == "failed":
            lane["failed"] += 1

    sprint_started_at_value = str(state.get("sprint_started_at") or "").strip() or None
    completed_in_sprint, superseded_in_sprint = count_terminal_since(sprint_started_at_value)

    controller_state = (
        orchestrator.get("capacity_controller")
        if isinstance(orchestrator.get("capacity_controller"), dict)
        else {}
    )
    controller_snapshot = (
        controller_state.get("snapshot")
        if isinstance(controller_state.get("snapshot"), dict)
        else {}
    )
    live_sidecar_workers = sum(
        1
        for worker in live_workers
        if str((task_map.get(str(worker.get("task_id") or "")) or {}).get("task_class") or "").lower()
        == "sidecar"
    )
    live_helper_workers = sum(
        1 for worker in live_workers if worker.get("reason") == "helper_claim_dispatch"
    )
    capacity_summary = {
        **controller_snapshot,
        "live_canonical_workers": max(0, len(live_workers) - live_sidecar_workers),
        "live_sidecar_workers": live_sidecar_workers,
        "live_helper_workers": live_helper_workers,
        "chair_decision": controller_state.get("chair_decision"),
    }

    bff_consol_archived_ids: list[str] = []
    if ARCHIVE_TASKS_DIR.exists():
        for path in ARCHIVE_TASKS_DIR.glob("BFF-CONSOL-*.json"):
            stem = path.stem
            if stem.endswith("-SIDECAR-BFF-HANDOFF") or stem.endswith("-SIDECAR-ACCEPTANCE") or stem.endswith("-SIDECAR-REVIEW"):
                continue
            bff_consol_archived_ids.append(stem)
    bff_consol_archived_ids.sort()

    return {
        "generated_at": iso_now(),
        "focus_mode": focus_mode,
        "focus_mode_source": focus_mode_source,
        "runtime_summary": {
            "supervisor_pid": supervisor_state.get("pid"),
            "heartbeat_at": supervisor_state.get("last_heartbeat_at") or orchestrator.get("last_heartbeat_at"),
            "queue_depth": len(queue_events),
            "pending_approvals": len(approvals.get("pending") or []),
            "running_workers": sum(1 for worker in live_workers if worker.get("bucket") == "running"),
            "pending_workers": sum(1 for worker in live_workers if worker.get("bucket") == "pending"),
            "mismatch_count": len(mismatches),
            "mode_status": supervisor_state.get("mode_status") or ("active" if focus_mode == "planning" else "idle"),
            "mode_switch_requested": supervisor_state.get("mode_switch_requested"),
            "mode_occupancy": mode_occupancy,
            "lanes": lanes,
            "capacity": capacity_summary,
        },
        "execution_summary": {
            "ready_now": ready_now,
            "dependency_ready": dependency_ready,
            "in_progress": in_progress,
            "in_review": in_review,
            "blocked": blocked,
            "review_approved": review_approved,
            "done": done,
            "superseded": superseded,
            "live_attached": sum(1 for linked in live_workers_by_task.values() if any(worker.get("bucket") == "running" for worker in linked)),
            "mismatch_count": len(mismatches),
            "planning_backed_total": int(bridge_summary.get("planning_backed_total") or 0),
            "planning_backed_active": int(bridge_summary.get("planning_backed_active") or 0),
        },
        "planning_summary": {
            "status": planning.get("status"),
            "consensus_status": planning.get("consensus_status"),
            "human_gate_status": planning.get("human_gate_status"),
            "counts": planning.get("counts") or {},
            "materialized_count": materialized_count,
            "proposed_execution_tasks": len(proposed),
            "active_session": planning.get("active_session")
            or {
                "session_id": planning.get("session_id"),
                "planning_dir": planning.get("planning_dir"),
                "session_file": planning.get("session_file"),
                "status": planning.get("status"),
            },
            "recent_sessions": planning.get("recent_sessions") or [],
        },
        "archive_summary": {
            "updated_at": archive_index.get("updated_at"),
            "counts": {
                "total": int(archive_counts.get("total") or 0),
                "completed": done,
                "superseded": superseded,
                "completed_in_sprint": completed_in_sprint,
                "superseded_in_sprint": superseded_in_sprint,
            },
            "sprint_started_at": sprint_started_at_value,
            "recent_terminal_ids": archive_index.get("recent_terminal_ids") or [],
            "recent_terminal_tasks": recent_terminal_tasks,
            "bff_consol_archived_ids": bff_consol_archived_ids,
        },
        "coordination_summary": coordination_summary,
        "bridge_summary": bridge_summary,
        "dispatch_policy": dispatch_policy,
        "capacity_summary": capacity_summary,
        "worker_task_links": worker_task_links,
        "truth_mismatches": mismatches,
    }


def write_dashboard_bundle(state: dict[str, Any]) -> None:
    config = status_runtime_config()
    planning_state = load_planning_state()
    try:
        orchestrator_state = load_runtime_state(config)
    except KeyError:
        orchestrator_state = {}
    approval_state = load_json_file(APPROVAL_QUEUE_FILE, {"pending": [], "history": []})
    bundle = build_dashboard_bundle(state, planning_state, orchestrator_state, approval_state)
    DASHBOARD_BUNDLE_FILE.write_text(json.dumps(bundle, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")


DASHBOARD_LOG_TAIL_LINES = 5000


def _mirror_log_tail(source: Path, target: Path, max_lines: int) -> None:
    if not source.exists():
        return
    try:
        with source.open("rb") as handle:
            handle.seek(0, os.SEEK_END)
            file_size = handle.tell()
            block_size = 1 << 16
            buffer = bytearray()
            line_count = 0
            position = file_size
            while position > 0 and line_count <= max_lines:
                read_size = min(block_size, position)
                position -= read_size
                handle.seek(position)
                chunk = handle.read(read_size)
                buffer[0:0] = chunk
                line_count = buffer.count(b"\n")
            tail = bytes(buffer)
        if line_count > max_lines:
            split_at = -1
            extra = line_count - max_lines
            for _ in range(extra):
                split_at = tail.find(b"\n", split_at + 1)
                if split_at == -1:
                    break
            if split_at != -1:
                tail = tail[split_at + 1 :]
        target.write_bytes(tail)
    except OSError:
        return


def dashboard_orchestrator_state(state: dict[str, Any], orchestrator_state: dict[str, Any]) -> dict[str, Any]:
    dashboard_state = deepcopy(orchestrator_state)
    dashboard_workers = dashboard_state.setdefault("workers", {})
    for worker in normalize_runtime_workers(state, orchestrator_state):
        run_id = str(worker.get("run_id") or "").strip()
        if not run_id or run_id not in dashboard_workers:
            continue
        dashboard_workers[run_id]["pid_alive"] = worker.get("pid_alive")
        dashboard_workers[run_id]["pid_state"] = worker.get("pid_state")
        dashboard_workers[run_id]["is_live_runtime"] = worker.get("is_live_runtime")
        dashboard_workers[run_id]["runtime_bucket"] = worker.get("bucket")
        dashboard_workers[run_id]["dispatch_mode"] = worker.get("dispatch_mode")
    return dashboard_state


def docs_site_mirror_pairs() -> list[tuple[Path, Path]]:
    """Every `(source, published mirror)` pair `sync_docs_site` writes.

    One list, read at call time so relocated roots are honoured, because two
    callers need exactly the same answer: the mirror writer below, and the
    checkpoint-destination gate that has to refuse those same destinations.
    Keeping them apart is how a mirror added to one list quietly becomes a
    destination the other no longer protects.
    """

    rename_map = {"state.json": "orchestrator-state.json"}
    sources = [
        STATUS_FILE,
        CURRENT_WORK_FILE,
        DASHBOARD_BUNDLE_FILE,
        ORCHESTRATOR_STATE_FILE,
        APPROVAL_QUEUE_FILE,
        PLANNING_STATE_FILE,
        LOG_FILE,
    ]
    return [
        (source, DOCS_SITE_DIR / rename_map.get(source.name, source.name))
        for source in sources
    ]


def sync_docs_site(state: dict[str, Any]) -> None:
    DOCS_SITE_DIR.mkdir(parents=True, exist_ok=True)
    config = status_runtime_config()
    try:
        runtime_state = load_runtime_state(config)
    except KeyError:
        runtime_state = {}
    for source, target in docs_site_mirror_pairs():
        if source == LOG_FILE:
            # The log is mirrored as a bounded tail, not a whole-file copy.
            _mirror_log_tail(source, target, DASHBOARD_LOG_TAIL_LINES)
        elif not source.exists():
            continue
        elif source == ORCHESTRATOR_STATE_FILE:
            dashboard_state = dashboard_orchestrator_state(state, runtime_state)
            target.write_text(
                json.dumps(dashboard_state, indent=2, ensure_ascii=False) + "\n",
                encoding="utf-8",
            )
        else:
            shutil.copy2(source, target)


def sync_all(state: dict[str, Any]) -> None:
    sync_canonical_document_metadata(state)
    normalize_state_agents(state)
    prune_archived_active_tasks(state)
    validate_state(state)
    normalize_handoffs(state)
    recompute_agents(state)
    recompute_workload(state)
    ensure_sprint_started_at(state)
    state["updated_at"] = iso_now()
    # Every canonical write gets a unique revision. The Supervisor compares
    # the revision it loaded with the revision on disk while holding the same
    # lock; a slow GitHub probe can therefore never overwrite a newer CLI
    # transition with its stale whole-document snapshot.
    state["_status_write_revision"] = uuid.uuid4().hex
    save_state(state)
    logs = load_logs()
    write_current_work(state, logs)
    write_dashboard_bundle(state)
    sync_docs_site(state)


def settle_transition_worker_handoffs(
    state: dict[str, Any],
    task_id: str,
    *,
    participants: set[str] | frozenset[str],
    timestamp: str | None = None,
    include_other_workers: bool = False,
    exclude: tuple[Any, ...] | list[Any] = (),
    include_untargeted: bool = False,
) -> None:
    """Settle only active worker handoffs provably belonging to this transition.

    Preserves non-worker obligations, superseded handoffs and excluded objects.
    The sole non-worker delivery it may settle is the independent approval's
    exact-candidate return to a participating owner. Unrelated third-party
    worker handoffs stay pending unless the caller is archiving via ``supersede``
    after the obligation guard has already rejected every non-worker obligation.
    """
    all_participants = {canonical_agent_name(raw) for raw in participants} - {""}
    canonical_participants = all_participants - NON_WORKER_ACTORS
    task = get_task(state, task_id)
    resolved_at = timestamp or iso_now()
    for handoff in state.get("handoffs", []) or []:
        if not isinstance(handoff, dict) or str(handoff.get("task_id") or "").strip() != task_id:
            continue
        if exclude and any(handoff is item for item in exclude):
            continue
        handoff_status = str(handoff.get("status") or "").strip().lower()
        if handoff_status in {"done", HANDOFF_SUPERSEDED}:
            continue
        if (
            task is not None
            and canonical_agent_name(handoff.get("to")) in all_participants
            and _handoff_is_review_finalize_handoff(task, handoff, require_active_approval=False, state=state)
        ):
            handoff.update(status="done", resolved_at=resolved_at)
            continue
        if _is_preserved_non_worker_handoff(handoff):
            continue
        target = canonical_agent_name(handoff.get("to"))
        if target in NON_WORKER_ACTORS:
            continue
        if not target:
            if not include_untargeted:
                continue
        elif not include_other_workers and target not in canonical_participants:
            continue
        handoff["status"] = "done"
        handoff["resolved_at"] = resolved_at


def resolve_worker_only_blockers(
    state: dict[str, Any],
    task_id: str,
    *,
    timestamp: str | None = None,
    allow_dependency_kind: bool = False,
    resolution_ref: str | None = None,
) -> None:
    """Resolve only open worker-targeted blockers without independent gates.

    Used by ``command_start`` (ordinary worker blockers only) and
    ``command_supersede`` (ordinary and dependency worker blockers) after the
    shared board obligation guard has already passed.
    """
    resolved_at = timestamp or iso_now()
    for blocker in state.get("blockers", []) or []:
        if not isinstance(blocker, dict) or str(blocker.get("task_id") or "").strip() != task_id:
            continue
        if not _blocker_is_ordinary_worker_blocker(
            blocker, allow_dependency_kind=allow_dependency_kind
        ):
            continue
        blocker["status"] = "resolved"
        blocker["resolved_at"] = resolved_at
        if resolution_ref:
            blocker["resolution_ref"] = resolution_ref


# Replaced by an assignment while its holder, or a merge_group recovery, still
# needs the record. Not settled, so it is not `done`; not waiting for anyone
# either, so it is not `pending` and the watcher wakes nobody for it.
HANDOFF_SUPERSEDED = "superseded"
FORMER_REVIEW_HANDOFF_SOURCE = "former_review_submission"
OWNER_TRANSFER_HANDOFF_SOURCE = "owner_transfer"
REVIEWER_TRANSFER_HANDOFF_SOURCE = "reviewer_transfer"
# The role a scheduler transfer handed over, and the source its handoff is settled by.
ROLE_TRANSFER_HANDOFF_SOURCES = {
    "owner": OWNER_TRANSFER_HANDOFF_SOURCE,
    "reviewer": REVIEWER_TRANSFER_HANDOFF_SOURCE,
}
# What the scheduler logs after moving a task to another owner or reviewer, with
# the actors it moved the role between.
ROLE_TRANSFER_LOG_TYPES = frozenset({
    "task_reassigned", "task_owner_reassigned", "task_reviewer_reassigned", "review_churn_reassigned",
})
# The one transfer it logs without those fields; its message names them.
ASSIGNMENT_REPAIR_LOG_TYPE = "task_assignment_integrity_repaired"

MERGE_GROUP_FAILURE_HANDOFF_REASON = "merge_group_failure"
MERGE_GROUP_QUEUE_REF_PATTERN = re.compile(
    r"^(?:refs/heads/)?gh-readonly-queue/[^/]+/pr-(?P<pr>\d+)-[0-9a-fA-F]+$",
    re.IGNORECASE,
)


def parse_merge_group_pr_number(queue_ref: str | None) -> int | None:
    """Extract the PR number from a merge_group queue ref.

    Accepts ``refs/heads/gh-readonly-queue/<base>/pr-<number>-<base_sha>`` and
    the same ref without ``refs/heads/``.
    """
    if not queue_ref or not isinstance(queue_ref, str):
        return None
    match = MERGE_GROUP_QUEUE_REF_PATTERN.fullmatch(queue_ref.strip())
    if not match:
        return None
    try:
        return int(match.group("pr"))
    except (TypeError, ValueError):
        return None


def merge_group_recovery_cause(
    task: dict[str, Any],
    handoffs: Any,
    *,
    require_source_head: bool = True,
) -> dict[str, Any] | None:
    """The one committed merge-group failure cause bound to this task's routed head.

    The merge_group recovery producer demotes an approved task to `review`
    through the canonical CAS, resolves every earlier handoff of the task and
    records the failure as one pending `merge_group_failure` handoff to the
    reviewer, leaving `task.merge_route` untouched. This is the single
    identity rule every later step reads that cause through: the task's
    submitted head and PR equal the route's, the task's own `pr_number` is that
    same PR, the cause is the task's only
    pending handoff, names the assigned reviewer, the same PR (also through
    its queue ref), a run id, a group commit distinct from the source head,
    postdates the route, and -- unless `require_source_head` is False, which
    only the producer's own completion of a pre-field cause uses -- proves the
    exact source head. Anything missing, unknown or ambiguous returns None.

    The task's lifecycle phase (review, owner publication, seal retry) is not
    part of the identity; each caller checks its own phase.
    """
    if not isinstance(task, dict):
        return None
    task_id = str(task.get("id") or "").strip()
    normalize = orchestrator_common.normalize_agent_id
    reviewer = normalize(str(task.get("reviewer") or ""))
    if not task_id or not reviewer:
        return None
    submission = task.get("review_submission")
    route = task.get("merge_route")
    if not isinstance(submission, dict) or not isinstance(route, dict):
        return None
    source_head = str(submission.get("remote_sha") or "").strip().lower()
    if not source_head or str(route.get("head") or "").strip().lower() != source_head:
        return None
    try:
        pr_number = int(submission.get("pr_number"))
        route_pr = int(route.get("pr_number"))
    except (TypeError, ValueError):
        return None
    if pr_number <= 0 or route_pr != pr_number:
        return None
    # The task's own PR is what every later read resolves (CI, provenance,
    # reality probe through `task_pr_lookup_scope`); it has to be this PR too,
    # or a recovery for one PR would be judged on another PR's checks.
    try:
        task_pr = int(task.get("pr_number"))
    except (TypeError, ValueError):
        return None
    if task_pr != pr_number:
        return None
    routed_at = orchestrator_common.parse_utc_timestamp(route.get("at"))
    if routed_at is None:
        return None

    pending = [
        handoff
        for handoff in handoffs or []
        if isinstance(handoff, dict)
        and str(handoff.get("task_id") or "").strip() == task_id
        and str(handoff.get("status") or "").strip().lower() in {"pending", HANDOFF_SUPERSEDED}
    ]
    # Recovery resolves every earlier handoff of the task in the same commit,
    # so its cause is the only pending one. Anything else pending means the
    # recovery was superseded or is ambiguous.
    if len(pending) != 1:
        return None
    cause = pending[0]
    if str(cause.get("reason") or "") != MERGE_GROUP_FAILURE_HANDOFF_REASON:
        return None
    if normalize(str(cause.get("to") or "")) != reviewer:
        return None
    try:
        if int(cause.get("pr_number")) != pr_number:
            return None
    except (TypeError, ValueError):
        return None
    group_head = str(cause.get("head_sha") or "").strip().lower()
    if not group_head or group_head == source_head:
        return None
    if cause.get("run_id") in (None, ""):
        return None
    if parse_merge_group_pr_number(str(cause.get("queue_ref") or "")) != pr_number:
        return None
    created_at = orchestrator_common.parse_utc_timestamp(cause.get("created_at"))
    # The failure has to postdate the admission that put this head in the
    # queue; an older cause cannot explain the current route.
    if created_at is None or created_at < routed_at:
        return None
    if require_source_head and str(cause.get("source_head") or "").strip().lower() != source_head:
        return None
    return cause


MERGE_ROUTE_RECOVERY_BOUND = "recovery"
MERGE_ROUTE_RECOVERY_UNRESOLVED = "unresolved"


def merge_group_route_recovery_hold(task: dict[str, Any], handoffs: Any) -> str:
    """Does a merge_group recovery still hold `task.merge_route`?

    `recovery`: the route is bound to the committed cause (the identity rule
    above; a cause recorded before `source_head` existed counts until its
    producer has judged it). `unresolved`: the cause rule refuses every
    pending `merge_group_failure` handoff of the task, yet none of them is
    proven to concern another PR or another source head -- a damaged or
    partially recorded recovery, whose route is the evidence the cause is
    judged against and must not be released as an ordinary merge. `""`: no
    recovery holds the route; it is released like any other.
    """
    if not isinstance(task, dict):
        return ""
    route = task.get("merge_route")
    if not isinstance(route, dict):
        return ""
    route_head = str(route.get("head") or "").strip().lower()
    cause = merge_group_recovery_cause(task, handoffs, require_source_head=False)
    if cause is not None:
        if "source_head" not in cause or (
            str(cause.get("source_head") or "").strip().lower() == route_head
        ):
            return MERGE_ROUTE_RECOVERY_BOUND
        return ""

    task_id = str(task.get("id") or "").strip()
    failures = [
        handoff
        for handoff in handoffs or []
        if isinstance(handoff, dict)
        and str(handoff.get("task_id") or "").strip() == task_id
        and str(handoff.get("status") or "").strip().lower() in {"pending", HANDOFF_SUPERSEDED}
        and str(handoff.get("reason") or "") == MERGE_GROUP_FAILURE_HANDOFF_REASON
    ]
    if not task_id or not failures:
        return ""
    submission = task.get("review_submission")
    source_head = (
        str(submission.get("remote_sha") or "").strip().lower() if isinstance(submission, dict) else ""
    )
    if source_head and route_head and source_head != route_head:
        # The task has since submitted another head: the route belongs to an
        # earlier attempt, and the merge of the current PR releases it.
        return ""

    def positive_int(value: Any) -> int | None:
        try:
            number = int(value)
        except (TypeError, ValueError):
            return None
        return number if number > 0 else None

    route_pr = positive_int(route.get("pr_number")) or positive_int(task.get("pr_number"))

    def concerns_another_attempt(handoff: dict[str, Any]) -> bool:
        named_source = str(handoff.get("source_head") or "").strip().lower()
        if named_source and route_head and named_source != route_head:
            return True
        handoff_pr = positive_int(handoff.get("pr_number"))
        return bool(handoff_pr and route_pr and handoff_pr != route_pr)

    if all(concerns_another_attempt(handoff) for handoff in failures):
        return ""
    return MERGE_ROUTE_RECOVERY_UNRESOLVED


def merge_group_recovery_publication_pending(task: dict[str, Any], handoffs: Any) -> bool:
    """An owner-returned recovery whose merged PR still awaits the owner's publisher.

    Only the merge_group owner-return produces this: `in_progress`, no
    approval, and the committed cause still bound to the routed head. It is
    the one in-progress state whose reviewer cause and route survive
    `normalize_handoffs`, a rejected closeout seal and the publisher itself.
    """
    return (
        isinstance(task, dict)
        and str(task.get("status") or "").strip().lower() == "in_progress"
        and not str(task.get("approved_head") or "").strip()
        and merge_group_recovery_cause(task, handoffs) is not None
    )


def _is_preserved_non_worker_handoff(handoff: Any) -> bool:
    if not isinstance(handoff, dict):
        return False
    if str(handoff.get("status") or "").strip().lower() in {"done", HANDOFF_SUPERSEDED}:
        return False
    return canonical_agent_name(handoff.get("to")) in NON_WORKER_ACTORS


def _normalize_review_approved_handoffs(
    state: dict[str, Any],
    task: dict[str, Any],
    pending: list[dict[str, Any]],
) -> None:
    owner = canonical_agent_name(task.get("owner"))
    owner_handoffs = [
        handoff
        for handoff in pending
        if canonical_agent_name(handoff.get("to")) == owner
        and str(handoff.get("status") or "").strip().lower() != HANDOFF_SUPERSEDED
    ]
    preserved_non_worker = [
        handoff for handoff in pending if _is_preserved_non_worker_handoff(handoff)
    ]
    for handoff in pending:
        if (
            str(handoff.get("status") or "").strip().lower() == HANDOFF_SUPERSEDED
            and canonical_agent_name(handoff.get("to")) in NON_WORKER_ACTORS
        ):
            continue
        if handoff not in owner_handoffs and handoff not in preserved_non_worker:
            handoff["status"] = "done"
            handoff["resolved_at"] = iso_now()
    if not owner_handoffs:
        ensure_review_finalize_handoff(
            state,
            task,
            from_agent=canonical_agent_name(task.get("reviewer")),
            timestamp=iso_now(),
            message=task.get("next"),
        )


def normalize_handoffs(state: dict[str, Any]) -> None:
    task_map = {task["id"]: task for task in state["tasks"]}
    pending_by_task: dict[str, list[dict[str, Any]]] = {}
    for handoff in state.get("handoffs", []):
        if handoff.get("status") == "done":
            continue
        pending_by_task.setdefault(handoff["task_id"], []).append(handoff)

    for task_id, pending in pending_by_task.items():
        task = task_map.get(task_id)
        if task:
            task_status = task.get("status")
            if task_status in {"review", "in_progress"} and (
                merge_group_route_recovery_hold(task, pending) == MERGE_ROUTE_RECOVERY_UNRESOLVED
            ):
                # Several merge_group failure causes (or a cause beside another
                # pending handoff) that the cause rule cannot resolve to one,
                # none proven to concern another PR or source head. Collapsing
                # them to the last would turn list order into the one licensed
                # recovery; they stay pending, ambiguous, and nothing is
                # dispatched or released from them.
                continue
            if task_status == "done":
                for handoff in pending:
                    handoff["status"] = "done"
                    handoff["resolved_at"] = iso_now()
                continue
            if task_status in {"in_progress", "blocked"}:
                # The merge_group owner-return keeps its one committed cause:
                # the same reviewer decision is still owed once the owner's
                # publisher has verified the merged PR.
                if merge_group_recovery_publication_pending(task, pending):
                    continue
                participants = {
                    name
                    for name in (
                        canonical_agent_name(task.get("owner")),
                        canonical_agent_name(task.get("reviewer")),
                    )
                    if name
                }
                for handoff in pending:
                    if str(handoff.get("status") or "").strip().lower() == HANDOFF_SUPERSEDED:
                        continue
                    if _is_preserved_non_worker_handoff(handoff):
                        continue
                    target = canonical_agent_name(handoff.get("to"))
                    if target and target not in participants:
                        continue
                    handoff["status"] = "done"
                    handoff["resolved_at"] = iso_now()
                continue
            if task_status == "review_approved":
                _normalize_review_approved_handoffs(state, task, pending)
                continue

        # A superseded handoff neither outranks the current one nor is closed by
        # it: `assign` settles it once its holder is gone. Pending non-worker
        # decision handoffs (Orchestrator / Human/Ops) and third-party worker
        # handoffs are likewise preserved.
        participants = (
            {
                name
                for name in (
                    canonical_agent_name(task.get("owner")),
                    canonical_agent_name(task.get("reviewer")),
                )
                if name
            }
            if task
            else None
        )
        current = [
            handoff
            for handoff in pending
            if str(handoff.get("status") or "").strip().lower() != HANDOFF_SUPERSEDED
            and not _is_preserved_non_worker_handoff(handoff)
            and (
                participants is None
                or not canonical_agent_name(handoff.get("to"))
                or canonical_agent_name(handoff.get("to")) in participants
            )
        ]
        for handoff in current[:-1]:
            handoff["status"] = "done"
            handoff["resolved_at"] = iso_now()

    for task in state.get("tasks", []):
        if task.get("status") != "review_approved":
            continue
        task_id = task.get("id")
        pending = [
            handoff
            for handoff in state.get("handoffs", [])
            if handoff.get("task_id") == task_id and handoff.get("status") != "done"
        ]
        _normalize_review_approved_handoffs(state, task, pending)


_ALLOWED_OPTIONAL_PIN_CORRECTION_LOG_TYPES = frozenset(
    {
        "assign",
        "wake_queued",
        "dispatch_blocked_worktree_base",
        "dispatch_blocked_worktree_lease",
        "dispatch_preflight_blocked",
    }
)

_FORBIDDEN_OPTIONAL_PIN_CORRECTION_TASK_KEYS = (
    "branch",
    "head",
    "head_sha",
    "commit",
    "commits",
    "verified_head",
    "workspace_path",
    "worktree_path",
    "execution_evidence",
    "verification_evidence",
    "verification_runs",
    "verification_results",
    "verification_receipts",
    "verification_receipt",
    "verification_status",
    "verification_passed",
    "last_verification",
    "test_results",
    "evidence",
    "pr_number",
    "pr_url",
    "pull_request",
    "pre_review",
    "review_submission",
    "approved_head",
    "last_approved_head",
    "review_gate_sha",
    "review_gate_target",
    "review_gate_state",
    "review_gate_revocations",
    "status_check_outbox",
    "merge_halt_outbox",
    "scheduled_merge_halt",
    "status_check_delivery_history",
    "review_notes_zh",
    "review_file",
    "merge_route",
    "delivery",
    "delivery_blockers",
    "handoff_seal",
    "human_continuation_approval",
    "human_continuation_approval_history",
    "blocker_provenance",
    "blocker_provenance_history",
    "task_event_version",
    "last_task_event",
    "note_history",
    "review_reopen_history",
    "last_reopened_at",
    "last_reopened_by",
    "last_reopened_reason",
    "last_reopen_category",
    "last_review_reopen_at",
    "review_churn_escalated_at",
    "waiting_for",
    "blocker",
    "failure_reason",
    "superseded_by",
    "terminal_outcome",
    "history_recovery",
    "completed_at",
    "archived_at",
)


def _is_preflight_blocked_queue_record(record: Any) -> bool:
    if not isinstance(record, dict):
        return False
    if record.get("run_id") or record.get("lease_owner"):
        return False
    status = str(record.get("status") or "").strip().lower()
    error = str(record.get("error") or "").strip()
    return status == "failed" and error.startswith("Worker workspace preflight blocked:")


def _validate_assign_optional_pin_removal(
    state: dict[str, Any],
    *,
    task_id: str,
    task: dict[str, Any] | None,
    actor: str,
    owner: str,
    reviewer: str,
    title: str | None,
    summary_zh: str | None,
    metadata: dict[str, Any],
) -> str:
    if task is None:
        if archived_task_snapshot(task_id):
            raise SystemExit(
                f"Cannot clear frozen_evidence_base_sha on {task_id}: task is archived."
            )
        raise SystemExit(
            f"Cannot clear frozen_evidence_base_sha on {task_id}: "
            "task does not exist on the active board (new-task clear attempts are forbidden)."
        )
    if archived_task_snapshot(task_id):
        raise SystemExit(
            f"Cannot clear frozen_evidence_base_sha on {task_id}: task is archived."
        )

    prior_pin = task.get("frozen_evidence_base_sha")
    if (
        "frozen_evidence_base_sha" not in task
        or not isinstance(prior_pin, str)
        or not prior_pin.strip()
    ):
        raise SystemExit(
            f"Cannot clear frozen_evidence_base_sha on {task_id}: "
            "task has no prior frozen_evidence_base_sha pin to clear."
        )
    prior_pin = prior_pin.strip()

    if task.get("status") != "todo":
        raise SystemExit(
            f"Cannot clear frozen_evidence_base_sha on {task_id}: "
            f"task status must be 'todo' (found {task.get('status')!r})."
        )
    task_class = str(task.get("task_class") or "product").strip().lower()
    if task_class != "product":
        raise SystemExit(
            f"Cannot clear frozen_evidence_base_sha on {task_id}: "
            f"only 'product' tasks are eligible (found {task.get('task_class')!r})."
        )
    for marker in (
        "non_dispatchable",
        "requires_human_approval",
        "human_required_roles",
        "helper_parent",
        "helper_kind",
        "auto_generated",
        "auto_created_by",
        "gate_status",
    ):
        if task.get(marker):
            raise SystemExit(
                f"Cannot clear frozen_evidence_base_sha on {task_id}: "
                f"task carries non-standard or human-gate marker {marker!r}."
            )
    if str(task.get("next") or "").strip() != "Assignment created":
        raise SystemExit(
            f"Cannot clear frozen_evidence_base_sha on {task_id}: "
            f"task next state ({task.get('next')!r}) indicates post-creation assignment or activity; "
            "only a pristine initial assignment ('Assignment created') can be corrected."
        )
    for candidate in state.get("tasks", []) or []:
        if (
            isinstance(candidate, dict)
            and str(candidate.get("helper_parent") or "").strip() == task_id
        ):
            raise SystemExit(
                f"Cannot clear frozen_evidence_base_sha on {task_id}: "
                f"child helper/sidecar task {candidate.get('id')!r} already exists."
            )

    recorded_owner = canonical_agent_name(task.get("owner"))
    recorded_reviewer = canonical_agent_name(task.get("reviewer"))
    if (
        not recorded_owner
        or not recorded_reviewer
        or canonical_agent_name(owner) != recorded_owner
        or canonical_agent_name(reviewer) != recorded_reviewer
    ):
        raise SystemExit(
            f"Cannot clear frozen_evidence_base_sha on {task_id}: "
            f"owner ({owner}) and reviewer ({reviewer}) must remain unchanged "
            f"({recorded_owner} / {recorded_reviewer})."
        )

    for key, value in metadata.items():
        if key == "frozen_evidence_base_sha":
            continue
        if value is None:
            raise SystemExit(
                f"Cannot clear frozen_evidence_base_sha on {task_id}: "
                f"null metadata value for {key!r} is forbidden (no other null metadata changes allowed)."
            )
        if key == "priority":
            raise SystemExit(
                f"Cannot clear frozen_evidence_base_sha on {task_id}: "
                "cannot mutate priority during optional-pin correction."
            )
        raise SystemExit(
            f"Cannot clear frozen_evidence_base_sha on {task_id}: "
            f"cannot mutate metadata field {key!r} during optional-pin correction."
        )
    if title is not None and title != task.get("title"):
        raise SystemExit(
            f"Cannot clear frozen_evidence_base_sha on {task_id}: "
            "cannot mutate title during optional-pin correction."
        )
    if summary_zh is not None and summary_zh != task.get("summary_zh"):
        raise SystemExit(
            f"Cannot clear frozen_evidence_base_sha on {task_id}: "
            "cannot mutate summary_zh during optional-pin correction."
        )
    if "TASK_PHASE" in os.environ and os.environ["TASK_PHASE"] != task.get("phase"):
        raise SystemExit(
            f"Cannot clear frozen_evidence_base_sha on {task_id}: "
            "cannot mutate phase during optional-pin correction."
        )
    if "TASK_ARTIFACTS" in os.environ and parse_csv_env("TASK_ARTIFACTS") != (task.get("artifacts") or []):
        raise SystemExit(
            f"Cannot clear frozen_evidence_base_sha on {task_id}: "
            "cannot mutate artifacts during optional-pin correction."
        )
    if "TASK_ACCEPTANCE" in os.environ and parse_csv_env("TASK_ACCEPTANCE") != (task.get("acceptance") or []):
        raise SystemExit(
            f"Cannot clear frozen_evidence_base_sha on {task_id}: "
            "cannot mutate acceptance during optional-pin correction."
        )
    if os.environ.get("TASK_BRANCH", "").strip():
        raise SystemExit(
            f"Cannot clear frozen_evidence_base_sha on {task_id}: "
            "cannot set TASK_BRANCH during optional-pin correction."
        )

    if "verification" in task and task["verification"] is not None:
        verifications = task["verification"]
        if not isinstance(verifications, list) or any(
            not isinstance(cmd, str) or not cmd.strip() for cmd in verifications
        ):
            raise SystemExit(
                f"Cannot clear frozen_evidence_base_sha on {task_id}: "
                "verification field must contain only declared command strings, not execution results or receipts."
            )
    for counter_key in (
        "review_reopen_count",
        "review_churn_escalated_at_count",
        "review_churn_reassigned_at_count",
    ):
        if counter_key in task:
            raw_count = task.get(counter_key)
            if isinstance(raw_count, bool) or raw_count not in (None, 0):
                raise SystemExit(
                    f"Cannot clear frozen_evidence_base_sha on {task_id}: "
                    f"task has reopen/churn counter {counter_key}={raw_count!r}."
                )
    for forbidden_key in _FORBIDDEN_OPTIONAL_PIN_CORRECTION_TASK_KEYS:
        if forbidden_key in task and (
            task[forbidden_key] is not None
            or forbidden_key
            in {
                "branch",
                "pr_number",
                "pr_url",
                "review_submission",
                "approved_head",
                "last_approved_head",
                "delivery",
                "handoff_seal",
                "human_continuation_approval",
                "human_continuation_approval_history",
                "blocker_provenance",
                "blocker_provenance_history",
                "review_reopen_history",
                "verification_runs",
                "verification_results",
                "verification_receipts",
                "verification_receipt",
                "verification_evidence",
                "execution_evidence",
            }
        ):
            raise SystemExit(
                f"Cannot clear frozen_evidence_base_sha on {task_id}: "
                f"task carries prior execution, review, reopen, or approval state ({forbidden_key})."
            )
    for handoff in state.get("handoffs", []) or []:
        if isinstance(handoff, dict) and str(handoff.get("task_id") or "").strip() == task_id:
            raise SystemExit(
                f"Cannot clear frozen_evidence_base_sha on {task_id}: "
                "task has handoff history."
            )
    for blocker in state.get("blockers", []) or []:
        if isinstance(blocker, dict) and str(blocker.get("task_id") or "").strip() == task_id:
            raise SystemExit(
                f"Cannot clear frozen_evidence_base_sha on {task_id}: "
                "task has blocker history."
            )
    nonce_registry = state.get("human_continuation_approval_nonce_registry")
    if isinstance(nonce_registry, dict):
        for nonce_entry in nonce_registry.values():
            if isinstance(nonce_entry, dict) and str(nonce_entry.get("task_id") or "").strip() == task_id:
                raise SystemExit(
                    f"Cannot clear frozen_evidence_base_sha on {task_id}: "
                    "task has continuation approval nonce history."
                )

    try:
        log_entries = load_logs(strict=True)
    except ValueError as exc:
        raise SystemExit(
            f"Cannot clear frozen_evidence_base_sha on {task_id}: {exc}"
        ) from exc
    task_log_entries = [
        entry
        for entry in log_entries
        if str(entry.get("task_id") or "").strip() == task_id
        or str(entry.get("workspace_task_id") or "").strip() == task_id
        or str(entry.get("task_scope") or "").strip() == task_id
        or (
            isinstance(entry.get("task_ids"), list)
            and task_id in {str(item).strip() for item in entry["task_ids"]}
        )
    ]
    assign_entries = [
        entry for entry in task_log_entries if str(entry.get("type") or "").strip() == "assign"
    ]
    if not assign_entries:
        raise SystemExit(
            f"Cannot clear frozen_evidence_base_sha on {task_id}: "
            "no original assign audit entry found in canonical activity log."
        )
    if len(assign_entries) != 1:
        raise SystemExit(
            f"Cannot clear frozen_evidence_base_sha on {task_id}: "
            f"task has {len(assign_entries)} assign audit entries; only a pristine initial assignment can be corrected."
        )
    if task_log_entries[0] is not assign_entries[0]:
        raise SystemExit(
            f"Cannot clear frozen_evidence_base_sha on {task_id}: "
            "initial creation assign audit entry is missing or rotated from the start of task history."
        )
    assign_entry = assign_entries[0]
    canonical_actor = canonical_agent_name(actor)
    entry_actor = canonical_agent_name(assign_entry.get("agent"))
    if not entry_actor or entry_actor != canonical_actor:
        raise SystemExit(
            f"Cannot clear frozen_evidence_base_sha on {task_id}: "
            f"actor {actor} is not the proven original assigning actor ({entry_actor or 'unknown'})."
        )
    if assign_entry.get("cleared_optional_pin") or "previous_frozen_evidence_base_sha" in assign_entry:
        raise SystemExit(
            f"Cannot clear frozen_evidence_base_sha on {task_id}: "
            "task already has an optional-pin correction in audit history."
        )
    assign_pattern = re.compile(rf"^Assigned {re.escape(task_id)} to (\S+) with reviewer (\S+)$")
    match = assign_pattern.fullmatch(str(assign_entry.get("message") or "").strip())
    if not match:
        raise SystemExit(
            f"Cannot clear frozen_evidence_base_sha on {task_id}: "
            f"assign audit entry message ({assign_entry.get('message')!r}) is not an original creation assignment."
        )
    logged_owner, logged_reviewer = match.group(1), match.group(2)
    if (
        canonical_agent_name(logged_owner) != recorded_owner
        or canonical_agent_name(logged_reviewer) != recorded_reviewer
    ):
        raise SystemExit(
            f"Cannot clear frozen_evidence_base_sha on {task_id}: "
            f"historical assign audit ({logged_owner} / {logged_reviewer}) does not match "
            f"current owner/reviewer ({recorded_owner} / {recorded_reviewer})."
        )
    assign_ts = str(assign_entry.get("ts") or "").strip()
    task_last_update = str(task.get("last_update") or "").strip()
    if not assign_ts or not task_last_update or assign_ts != task_last_update:
        raise SystemExit(
            f"Cannot clear frozen_evidence_base_sha on {task_id}: "
            f"assign audit timestamp ({assign_ts!r}) does not match pristine task creation timestamp ({task_last_update!r})."
        )
    config = status_runtime_config()
    # A capacity reservation is not a worker/process lease. Check the native
    # unbound shape without repairing or expiring it; the ordinary runtime,
    # queue, Git and evidence refusals below still apply in full.
    claim = task.get("helper_execution_lease")
    if "helper_execution_lease" in task:
        import capacity_controller

        claim_keys = {
            "claimed_by", "original_owner", "generation", "claimed_at",
            "lease_expires_at", "reason",
        }
        if not isinstance(claim, dict) or set(claim) != claim_keys:
            raise SystemExit(
                f"Cannot clear frozen_evidence_base_sha on {task_id}: "
                "helper_execution_lease is malformed, unknown, or run-bound."
            )
        claimant = resolve_actor_reference(claim.get("claimed_by"), field="helper_execution_lease claimant")
        claimed_at = parse_timestamp(claim.get("claimed_at"))
        created_at = parse_timestamp(assign_ts)
        if (
            claimant not in configured_agent_names()
            or claimant in {recorded_owner, recorded_reviewer}
            or canonical_agent_name(claim.get("original_owner")) != recorded_owner
            or type(claim.get("generation")) is not int
            # Native cleanup removes the whole claim. A fresh unused claim
            # starts at 1; replacement/renewal history is not this narrow case.
            or claim["generation"] != 1
            or claim.get("reason") != "owner_capacity_saturated_or_dispatch_sla_exceeded"
            or claimed_at is None
            or created_at is None
            or claimed_at < created_at
            or capacity_controller.helper_claim_task_ids_to_release(
                config, [task], {"workers": {}}, now=claimed_at
            )
        ):
            raise SystemExit(
                f"Cannot clear frozen_evidence_base_sha on {task_id}: "
                "helper_execution_lease is not an original unbound capacity reservation."
            )

    task_queue_event_ids: set[str] = set()
    # Validate retained native routing audit, not just its type labels. An
    # unmatched lease must be exactly the canonical reservation; a release is
    # usable only after expiry (the original cleanup rule for an unbound claim).
    # No claim transition is performed by assign.
    reserved_entry: dict[str, Any] | None = None
    previous_routing_ts = parse_timestamp(assign_ts)
    last_release_ts = previous_routing_ts
    for entry in task_log_entries[1:]:
        entry_type = str(entry.get("type") or "").strip()
        entry_ts = str(entry.get("ts") or "").strip()
        if not entry_ts or entry_ts < assign_ts:
            raise SystemExit(
                f"Cannot clear frozen_evidence_base_sha on {task_id}: "
                f"task audit entry ({entry_type!r} at {entry_ts!r}) predates or lacks timestamp relative to initial assignment ({assign_ts!r})."
            )
        if (
            entry_type == "dependency_update"
            and entry.get("old_dependencies") == []
            and str(entry.get("message") or "").strip()
            == "Initial dependency declaration during canonical task assignment."
            and canonical_agent_name(entry.get("agent")) == canonical_actor
            and entry_ts == assign_ts
        ):
            continue
        if entry_type in {"helper_claim_leased", "helper_claim_released"}:
            routing_ts = parse_timestamp(entry_ts)
            expected_keys = {"ts", "agent", "type", "task_id", "message"}
            valid_routing = (
                entry.get("agent") == "Orchestrator"
                and entry.get("task_id") == task_id
                and routing_ts is not None
                and previous_routing_ts is not None
                and routing_ts >= previous_routing_ts
            )
            if entry_type == "helper_claim_leased":
                expected_keys.update({"claimed_by", "owner", "lease_expires_at"})
                leased_to = resolve_actor_reference(
                    entry.get("claimed_by"), field="helper_execution_lease audit claimant"
                )
                expires_at = parse_timestamp(entry.get("lease_expires_at"))
                valid_routing = (
                    valid_routing
                    and reserved_entry is None
                    and leased_to in configured_agent_names()
                    and leased_to not in {recorded_owner, recorded_reviewer}
                    and canonical_agent_name(entry.get("owner")) == recorded_owner
                    and expires_at is not None
                    and routing_ts < expires_at
                    and entry.get("message")
                    == "Idle capacity leased existing canonical work without changing owner."
                )
                reserved_entry = entry
            else:
                expires_at = parse_timestamp((reserved_entry or {}).get("lease_expires_at"))
                valid_routing = (
                    valid_routing
                    and reserved_entry is not None
                    and expires_at is not None
                    # Native cleanup checks the full expiry before writing
                    # audit ts via common.utc_now(), which truncates micros.
                    # Retained lease/release order supplies the same-second
                    # ordering; never round the stored claim itself.
                    and routing_ts >= expires_at.replace(microsecond=0)
                    and entry.get("message")
                    == "Helper execution lease released because its launched run is no longer live."
                )
                reserved_entry = None
                last_release_ts = routing_ts
            if not valid_routing or set(entry) != expected_keys:
                raise SystemExit(
                    f"Cannot clear frozen_evidence_base_sha on {task_id}: "
                    "incomplete or non-native helper reservation audit."
                )
            previous_routing_ts = routing_ts
            continue
        if entry_type not in _ALLOWED_OPTIONAL_PIN_CORRECTION_LOG_TYPES:
            raise SystemExit(
                f"Cannot clear frozen_evidence_base_sha on {task_id}: "
                f"canonical activity log records post-assignment activity ({entry_type!r})."
            )
        if entry.get("refresh_status"):
            raise SystemExit(
                f"Cannot clear frozen_evidence_base_sha on {task_id}: "
                f"preflight log records pre-existing worktree/branch refresh ({entry.get('refresh_status')!r})."
            )
        q_event_id = str(entry.get("queue_event_id") or "").strip()
        if q_event_id:
            task_queue_event_ids.add(q_event_id)

    if claim is not None or reserved_entry is not None:
        reserved_at = parse_timestamp((reserved_entry or {}).get("ts"))
        if (
            not isinstance(claim, dict)
            or reserved_entry is None
            or canonical_agent_name(reserved_entry.get("claimed_by")) != claimant
            or reserved_entry.get("lease_expires_at") != claim["lease_expires_at"]
            or reserved_at is None
            # The grant is committed before its second-precision audit.
            # Compare at that writer's precision, retaining full claim data
            # and the ordered release/lease pairing above as proof.
            or claimed_at.replace(microsecond=0) > reserved_at
            or claimed_at < last_release_ts
        ):
            raise SystemExit(
                f"Cannot clear frozen_evidence_base_sha on {task_id}: "
                "helper_execution_lease does not match complete canonical reservation audit."
            )

    if orchestrator_common.load_verification_receipts(config, task_id=task_id):
        raise SystemExit(
            f"Cannot clear frozen_evidence_base_sha on {task_id}: "
            "recorded verification receipts exist for task."
        )
    ev_dir = orchestrator_common.evidence_dir(config)
    if ev_dir.is_dir():
        receipt_slug = orchestrator_common.verification_evidence.receipt_slug(task_id)
        if list(ev_dir.glob(f"verification-receipt-{receipt_slug}-*.json")):
            raise SystemExit(
                f"Cannot clear frozen_evidence_base_sha on {task_id}: "
                "verification receipt file exists in evidence directory."
            )

    if not ORCHESTRATOR_STATE_FILE.exists() or not ORCHESTRATOR_STATE_FILE.is_file():
        raise SystemExit(
            f"Cannot clear frozen_evidence_base_sha on {task_id}: "
            "orchestrator runtime state is missing; dispatch and lease absence cannot be proven."
        )
    try:
        orch_text = ORCHESTRATOR_STATE_FILE.read_text(encoding="utf-8").strip()
    except (OSError, UnicodeDecodeError) as exc:
        raise SystemExit(
            f"Cannot clear frozen_evidence_base_sha on {task_id}: "
            f"orchestrator runtime state is unreadable: {exc}"
        ) from exc
    if not orch_text:
        raise SystemExit(
            f"Cannot clear frozen_evidence_base_sha on {task_id}: "
            "orchestrator runtime state is empty or truncated."
        )
    try:
        orchestrator_state = json.loads(orch_text)
    except json.JSONDecodeError as exc:
        raise SystemExit(
            f"Cannot clear frozen_evidence_base_sha on {task_id}: "
            f"orchestrator runtime state is malformed: {exc}"
        ) from exc
    if not isinstance(orchestrator_state, dict) or not orchestrator_state:
        raise SystemExit(
            f"Cannot clear frozen_evidence_base_sha on {task_id}: "
            "orchestrator runtime state must be a non-empty JSON object."
        )

    workers = orchestrator_state.get("workers")
    if not isinstance(workers, dict):
        raise SystemExit(
            f"Cannot clear frozen_evidence_base_sha on {task_id}: "
            "orchestrator workers table is missing or malformed."
        )
    for run_id, worker in workers.items():
        if not isinstance(worker, dict):
            raise SystemExit(
                f"Cannot clear frozen_evidence_base_sha on {task_id}: "
                f"orchestrator worker entry {run_id!r} is malformed."
            )
        worker_task_id = str(
            worker.get("task_id")
            or ((worker.get("request_snapshot") or {}).get("task_id"))
            or ""
        ).strip()
        if worker_task_id.casefold() == task_id.casefold():
            raise SystemExit(
                f"Cannot clear frozen_evidence_base_sha on {task_id}: "
                f"orchestrator worker record exists ({run_id})."
            )

    worker_worktrees = orchestrator_state.get("worker_worktrees")
    if not isinstance(worker_worktrees, dict):
        raise SystemExit(
            f"Cannot clear frozen_evidence_base_sha on {task_id}: "
            "orchestrator worker_worktrees state is missing or malformed."
        )
    leases = worker_worktrees.get("leases")
    if not isinstance(leases, dict):
        raise SystemExit(
            f"Cannot clear frozen_evidence_base_sha on {task_id}: "
            "orchestrator worktree leases table is missing or malformed."
        )
    for lease_key, lease in leases.items():
        if str(lease_key).strip().casefold() == task_id.casefold() or (
            isinstance(lease, dict)
            and (
                str(lease.get("task_id") or "").strip().casefold() == task_id.casefold()
                or str(lease.get("workspace_task_id") or "").strip().casefold() == task_id.casefold()
            )
        ):
            raise SystemExit(
                f"Cannot clear frozen_evidence_base_sha on {task_id}: "
                f"worker worktree lease exists ({lease_key})."
            )
    handoff_blocks = worker_worktrees.get("handoff_blocks")
    if not isinstance(handoff_blocks, dict):
        raise SystemExit(
            f"Cannot clear frozen_evidence_base_sha on {task_id}: "
            "orchestrator worktree handoff_blocks table is missing or malformed."
        )
    for hb_key, hb in handoff_blocks.items():
        if str(hb_key).strip().casefold() == task_id.casefold() or (
            isinstance(hb, dict)
            and str(hb.get("task_id") or "").strip().casefold() == task_id.casefold()
        ):
            raise SystemExit(
                f"Cannot clear frozen_evidence_base_sha on {task_id}: "
                f"worktree handoff block exists ({hb_key})."
            )

    lease_blocks = orchestrator_state.get("worker_worktree_lease_blocks")
    if not isinstance(lease_blocks, dict):
        raise SystemExit(
            f"Cannot clear frozen_evidence_base_sha on {task_id}: "
            "orchestrator worker_worktree_lease_blocks table is missing or malformed."
        )
    for lb_key, lb in lease_blocks.items():
        if str(lb_key).strip().casefold() == task_id.casefold() or (
            isinstance(lb, dict)
            and str(lb.get("task_id") or "").strip().casefold() == task_id.casefold()
        ):
            raise SystemExit(
                f"Cannot clear frozen_evidence_base_sha on {task_id}: "
                f"worktree lease block exists ({lb_key})."
            )

    queue = orchestrator_state.get("queue")
    if not isinstance(queue, dict):
        raise SystemExit(
            f"Cannot clear frozen_evidence_base_sha on {task_id}: "
            "orchestrator queue state is missing or malformed."
        )
    raw_events = queue.get("events")
    queue_events: dict[str, Any] = {}
    if isinstance(raw_events, dict):
        queue_events = raw_events
        for event_id, record in raw_events.items():
            if not isinstance(record, dict):
                raise SystemExit(
                    f"Cannot clear frozen_evidence_base_sha on {task_id}: "
                    f"orchestrator queue event {event_id!r} is malformed."
                )
            rec_task_id = str(record.get("task_id") or "").strip()
            if (
                rec_task_id.casefold() == task_id.casefold()
                or str(event_id).strip() in task_queue_event_ids
            ) and not _is_preflight_blocked_queue_record(record):
                raise SystemExit(
                    f"Cannot clear frozen_evidence_base_sha on {task_id}: "
                    f"pending or active queue event {event_id!r} exists in orchestrator state."
                )
    elif isinstance(raw_events, list):
        for record in raw_events:
            if not isinstance(record, dict):
                raise SystemExit(
                    f"Cannot clear frozen_evidence_base_sha on {task_id}: "
                    "orchestrator queue event entry is malformed."
                )
            rec_task_id = str(record.get("task_id") or "").strip()
            rec_event_id = str(record.get("event_id") or "").strip()
            if (
                rec_task_id.casefold() == task_id.casefold()
                or (rec_event_id and rec_event_id in task_queue_event_ids)
            ) and not _is_preflight_blocked_queue_record(record):
                raise SystemExit(
                    f"Cannot clear frozen_evidence_base_sha on {task_id}: "
                    "pending or active queue event exists in orchestrator state."
                )
    else:
        raise SystemExit(
            f"Cannot clear frozen_evidence_base_sha on {task_id}: "
            "orchestrator queue events table is missing or malformed."
        )

    orch_approvals = orchestrator_state.get("approvals")
    if orch_approvals is not None:
        if not isinstance(orch_approvals, dict):
            raise SystemExit(
                f"Cannot clear frozen_evidence_base_sha on {task_id}: "
                "orchestrator approvals state is malformed."
            )
        for bucket in ("pending", "history"):
            items = orch_approvals.get(bucket) or []
            if isinstance(items, list):
                for item in items:
                    if isinstance(item, dict) and str(item.get("task_id") or "").strip().casefold() == task_id.casefold():
                        raise SystemExit(
                            f"Cannot clear frozen_evidence_base_sha on {task_id}: "
                            "orchestrator approval record exists for task."
                        )

    event_queue_path = Path(
        str((config.get("paths") or {}).get("event_queue") or (STATUS_ROOT / ".orchestrator" / "event-queue.jsonl"))
    )
    if not event_queue_path.exists() or not event_queue_path.is_file():
        raise SystemExit(
            f"Cannot clear frozen_evidence_base_sha on {task_id}: "
            "event queue file is missing; pending dispatch absence cannot be proven."
        )
    try:
        eq_lines = event_queue_path.read_text(encoding="utf-8").splitlines()
    except (OSError, UnicodeDecodeError) as exc:
        raise SystemExit(
            f"Cannot clear frozen_evidence_base_sha on {task_id}: "
            f"event queue is unreadable: {exc}"
        ) from exc
    for line_no, raw_line in enumerate(eq_lines, start=1):
        line = raw_line.strip()
        if not line:
            continue
        try:
            event = json.loads(line)
        except json.JSONDecodeError as exc:
            raise SystemExit(
                f"Cannot clear frozen_evidence_base_sha on {task_id}: "
                f"malformed JSON in event-queue.jsonl line {line_no}: {exc}"
            ) from exc
        if not isinstance(event, dict):
            raise SystemExit(
                f"Cannot clear frozen_evidence_base_sha on {task_id}: "
                f"non-object event in event-queue.jsonl line {line_no}."
            )
        ev_task_id = str(
            event.get("task_id")
            or (((event.get("metadata") or {}).get("task") or {}).get("id"))
            or ""
        ).strip()
        if ev_task_id.casefold() == task_id.casefold():
            event_id = str(event.get("event_id") or "").strip()
            record = queue_events.get(event_id) if event_id and isinstance(queue_events, dict) else None
            if not _is_preflight_blocked_queue_record(record):
                raise SystemExit(
                    f"Cannot clear frozen_evidence_base_sha on {task_id}: "
                    f"pending or active dispatch event ({event_id or 'queued'}) exists in event queue."
                )

    if APPROVAL_QUEUE_FILE.exists():
        try:
            ap_text = APPROVAL_QUEUE_FILE.read_text(encoding="utf-8").strip()
            approval_state = json.loads(ap_text) if ap_text else {}
        except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise SystemExit(
                f"Cannot clear frozen_evidence_base_sha on {task_id}: "
                f"approval queue is unreadable or malformed: {exc}"
            ) from exc
        if not isinstance(approval_state, dict):
            raise SystemExit(
                f"Cannot clear frozen_evidence_base_sha on {task_id}: "
                "approval queue must be a JSON object."
            )
        for bucket in ("pending", "history"):
            items = approval_state.get(bucket) or []
            if not isinstance(items, list):
                raise SystemExit(
                    f"Cannot clear frozen_evidence_base_sha on {task_id}: "
                    f"approval queue {bucket} is malformed."
                )
            for item in items:
                if isinstance(item, dict) and str(item.get("task_id") or "").strip().casefold() == task_id.casefold():
                    raise SystemExit(
                        f"Cannot clear frozen_evidence_base_sha on {task_id}: "
                        "approval queue record exists for task."
                    )

    binding = resolve_task_repository(config, task)
    if not binding.resolved or binding.root is None:
        raise SystemExit(
            f"Cannot clear frozen_evidence_base_sha on {task_id}: "
            f"task repository checkout is unavailable ({binding.error or 'unresolved'})."
        )
    repo_root = binding.root.resolve(strict=False)
    if not repo_root.exists() or not git_command_succeeds(["rev-parse", "--git-dir"], cwd=repo_root):
        raise SystemExit(
            f"Cannot clear frozen_evidence_base_sha on {task_id}: "
            f"repository root {repo_root} is not a valid git checkout."
        )
    import worker_workspace

    repository_id = canonical_repository_id_for_root(
        config,
        repo_root,
        fallback=binding.repo_id or "pantheon",
    )
    configured_branch = worker_workspace.worker_task_branch(config, task_id, task)
    branch_names = list(dict.fromkeys([configured_branch, f"task/{task_id}", f"task-{task_id}"]))
    branch_names_lower = {name.casefold() for name in branch_names if name}
    wt_settings = worker_workspace.worker_worktree_settings(config)
    expected_wt_path = worker_workspace.worker_task_worktree_path(
        config,
        task_id,
        wt_settings,
        repo_root,
        repository_id=repository_id,
    ).resolve(strict=False)
    task_slug = worker_workspace._task_id_slug(task_id)
    worktree_name_candidates = {
        task_slug.casefold(),
        task_id.casefold(),
        f"task-{task_id}".casefold(),
    }

    current_branch = run_git_command(
        ["rev-parse", "--abbrev-ref", "HEAD"],
        cwd=repo_root,
        required=True,
        failure_message=(
            f"Cannot clear frozen_evidence_base_sha on {task_id}: "
            f"unable to inspect HEAD in {repo_root}."
        ),
    )
    if current_branch.casefold() in branch_names_lower:
        raise SystemExit(
            f"Cannot clear frozen_evidence_base_sha on {task_id}: "
            f"task branch {current_branch} is checked out in {repo_root}."
        )
    refs_output = run_git_command(
        ["for-each-ref", "--format=%(refname)", "refs/heads", "refs/remotes"],
        cwd=repo_root,
        required=True,
        failure_message=(
            f"Cannot clear frozen_evidence_base_sha on {task_id}: "
            f"unable to inspect git refs in {repo_root}."
        ),
    )
    for raw_ref in refs_output.splitlines():
        ref = raw_ref.strip()
        if not ref:
            continue
        if ref.startswith("refs/heads/"):
            branch_ref = ref[len("refs/heads/") :].casefold()
            if branch_ref in branch_names_lower:
                raise SystemExit(
                    f"Cannot clear frozen_evidence_base_sha on {task_id}: "
                    f"task branch ref already exists in git ({ref})."
                )
        elif ref.startswith("refs/remotes/"):
            remote_branch = ref[len("refs/remotes/") :].partition("/")[2].casefold()
            if remote_branch in branch_names_lower:
                raise SystemExit(
                    f"Cannot clear frozen_evidence_base_sha on {task_id}: "
                    f"task remote-tracking branch ref already exists in git ({ref})."
                )
    worktree_payload = run_git_command(
        ["worktree", "list", "--porcelain"],
        cwd=repo_root,
        required=True,
        failure_message=(
            f"Cannot clear frozen_evidence_base_sha on {task_id}: "
            f"git worktree inventory is unavailable in {repo_root}."
        ),
    )
    for entry in parse_git_worktree_porcelain(worktree_payload):
        wt_branch = str(entry.get("branch") or "").strip().removeprefix("refs/heads/")
        wt_path_str = str(entry.get("worktree") or "").strip()
        if wt_branch.casefold() in branch_names_lower:
            raise SystemExit(
                f"Cannot clear frozen_evidence_base_sha on {task_id}: "
                f"git worktree exists for branch {wt_branch} ({wt_path_str})."
            )
        if wt_path_str:
            wt_path = Path(wt_path_str).resolve(strict=False)
            if wt_path != repo_root:
                wt_base_name = wt_path.name.split(".lease_", 1)[0].strip()
                if wt_path == expected_wt_path or wt_base_name.casefold() in worktree_name_candidates:
                    raise SystemExit(
                        f"Cannot clear frozen_evidence_base_sha on {task_id}: "
                        f"git worktree exists for task ({wt_path})."
                    )
    if expected_wt_path.exists():
        raise SystemExit(
            f"Cannot clear frozen_evidence_base_sha on {task_id}: "
            f"managed worktree directory exists on disk ({expected_wt_path})."
        )
    if wt_settings.get("root_configured"):
        wt_root = worker_workspace._worker_worktree_base_root(config, wt_settings)
        if wt_root.is_dir():
            for repo_dir in wt_root.iterdir():
                if not repo_dir.is_dir():
                    continue
                for candidate in repo_dir.iterdir():
                    base_name = candidate.name.split(".lease_", 1)[0].strip()
                    if base_name.casefold() in worktree_name_candidates:
                        raise SystemExit(
                            f"Cannot clear frozen_evidence_base_sha on {task_id}: "
                            f"managed worktree directory exists on disk ({candidate})."
                        )
    slug = orchestrator_common.verification_evidence.receipt_slug(task_id)
    for ev_dir in {
        (STATUS_ROOT / ".orchestrator" / "evidence").resolve(strict=False),
        (repo_root / ".orchestrator" / "evidence").resolve(strict=False),
    }:
        if not ev_dir.is_dir():
            continue
        if orchestrator_common.verification_evidence.load_receipts(ev_dir, task_id=task_id):
            raise SystemExit(
                f"Cannot clear frozen_evidence_base_sha on {task_id}: "
                f"verification receipt exists in {ev_dir}."
            )
        for ev_file in sorted(ev_dir.iterdir()):
            if not ev_file.is_file():
                continue
            name_lower = ev_file.name.casefold()
            if slug.casefold() in name_lower or task_id.casefold() in name_lower:
                raise SystemExit(
                    f"Cannot clear frozen_evidence_base_sha on {task_id}: "
                    f"verification receipt or evidence file exists ({ev_file})."
                )
    return prior_pin


def validate_assignment_protected_paths(
    task_id: str,
    task: dict[str, Any] | None,
    metadata: dict[str, Any],
) -> None:
    """Accept only a literal deny-only list, and never shrink a recorded one.

    The list is normalized in place so every later reader sees the same
    canonical form.  Once a task records protection, an assignment may keep
    or extend it but cannot drop or narrow any entry.
    """
    from worktree_cleanliness import (
        PROTECTED_PATHS_FIELD,
        ProtectedPathPolicyError,
        normalize_protected_paths,
        protected_paths_reduction,
    )

    recorded = (task or {}).get(PROTECTED_PATHS_FIELD)
    if PROTECTED_PATHS_FIELD not in metadata:
        return
    try:
        if recorded is not None:
            normalize_protected_paths(recorded)
        proposed = normalize_protected_paths(metadata[PROTECTED_PATHS_FIELD])
    except ProtectedPathPolicyError as exc:
        raise SystemExit(f"Cannot assign {task_id}: {exc}。未寫入任何 assignment。") from exc
    removed = protected_paths_reduction(recorded, list(proposed))
    if removed:
        raise SystemExit(
            f"Cannot assign {task_id}: protected_paths may not be removed or narrowed once recorded "
            f"(would drop {list(removed)})。未寫入任何 assignment。"
        )
    if not proposed and recorded is None:
        metadata.pop(PROTECTED_PATHS_FIELD)
        return
    metadata[PROTECTED_PATHS_FIELD] = list(proposed)


def live_handoff_holder(task: dict[str, Any], agent_name: str) -> bool:
    """Does `agent_name` still hold a live run, helper lease or pending approval here?

    Runtime state that exists but cannot be read proves nothing about who is
    running, so it counts as held.
    """
    if task_actor_may_execute(
        {"helper_execution_lease": task.get("helper_execution_lease")}, agent_name
    ):
        return True
    if not ORCHESTRATOR_STATE_FILE.exists():
        return False
    runtime = load_json_file(ORCHESTRATOR_STATE_FILE, None)
    workers = runtime.get("workers", {}) if isinstance(runtime, dict) else None
    if not isinstance(workers, dict):
        return True
    runs = {
        run_id: worker
        for run_id, worker in workers.items()
        if isinstance(worker, dict)
        and str(worker.get("task_id") or "").strip() == task.get("id")
        and canonical_agent_name(normalize_worker_actor(worker)) == agent_name
    }
    if any(
        worker_has_live_runtime(worker)
        or str(worker.get("status") or "").strip().lower() == "suspended_approval"
        for worker in runs.values()
    ):
        return True
    # A run whose process exited while it waited may still be resumed from its
    # session. The approval queue decides which of those requests stay open.
    waiting = {
        run_id: worker
        for run_id, worker in runs.items()
        if str(worker.get("status") or "").strip().lower() == "waiting_approval"
    }
    if not waiting or not APPROVAL_QUEUE_FILE.exists():
        return False
    approvals = load_json_file(APPROVAL_QUEUE_FILE, None)
    pending = approvals.get("pending", []) if isinstance(approvals, dict) else None
    if not isinstance(pending, list):
        return True
    from approval_queue import _orphaned_worker_note

    config = status_runtime_config()
    return any(
        isinstance(item, dict)
        and item.get("worker_run_id") in waiting
        and _orphaned_worker_note(config, item, waiting) is None
        for item in pending
    )


_GITHUB_PULL_URL_RE = re.compile(
    r"^https://github\.com/([^/\s]+/[^/\s]+)/pull/(\d+)$",
    re.IGNORECASE,
)


def _review_pr_repository_gap(
    config: dict[str, Any],
    task: dict[str, Any],
    submission: dict[str, Any],
) -> tuple[str | None, Any]:
    """Verify the task, its submitted PR URL, and checkout origin resolve to the same repository."""
    def _binding_error_category(binding_obj: Any) -> str:
        detail = str(getattr(binding_obj, "error", None) or getattr(binding_obj, "source", None) or "unresolved")
        return detail.split(":", 1)[0].strip() or "unresolved"

    binding = resolve_task_repository(config, task)
    if not binding.resolved or not binding.repo_id or binding.root is None:
        return f"the task repository could not be resolved ({_binding_error_category(binding)})", None

    raw_pr_url = submission.get("pr_url")
    pr_url = raw_pr_url.strip().rstrip("/") if isinstance(raw_pr_url, str) else ""
    match = _GITHUB_PULL_URL_RE.fullmatch(pr_url)
    if not match:
        return "its pr_url does not identify a GitHub repository pull request", None

    url_repo = match.group(1)
    url_slug = normalized_repository_slug(url_repo)
    url_pr_number = int(match.group(2))
    pr_number = submission.get("pr_number")
    if isinstance(pr_number, bool) or pr_number != url_pr_number:
        return f"its pr_url for {url_repo!r} names PR #{url_pr_number}, not PR #{pr_number!r}", None

    url_binding = resolve_task_repository(config, {"repository": url_repo})
    task_root = binding.root.resolve(strict=False)
    binding_slug = normalized_repository_slug(binding.slug)

    # Phase 1: Task binding and PR URL binding agreement.
    if url_binding.resolved and url_binding.root is not None:
        url_root = url_binding.root.resolve(strict=False)
        url_binding_slug = normalized_repository_slug(url_binding.slug)
        if (
            url_root != task_root
            or (binding_slug and binding_slug != url_slug)
            or (url_binding_slug and url_binding_slug != url_slug)
        ):
            return (
                f"the task resolves to repository {binding.slug or binding.repo_id!r}, "
                f"but the submitted PR URL belongs to {url_repo!r}"
            ), None
    elif binding_slug is None and not url_binding.repo_id:
        # Unconfigured slug on the default binding: require Phase 2 origin proof.
        pass
    elif url_binding.repo_id and url_binding.repo_id != binding.repo_id:
        return (
            f"the task resolves to repository {binding.slug or binding.repo_id!r}, "
            f"but the submitted PR URL belongs to {url_repo!r} ({_binding_error_category(url_binding)})"
        ), None
    elif binding_slug and binding_slug != url_slug:
        return (
            f"the task resolves to repository {binding.slug!r}, "
            f"but the submitted PR URL belongs to {url_repo!r}"
        ), None
    else:
        return (
            f"the submitted PR URL repository {url_repo!r} could not be resolved "
            f"({_binding_error_category(url_binding)})"
        ), None

    # Phase 2: Checkout git root and origin remote verification (mandatory before returning None).
    repo_label = binding.slug or binding.repo_id
    toplevel_raw = run_git_command(["rev-parse", "--show-toplevel"], cwd=task_root, required=False).strip()
    if not toplevel_raw or Path(toplevel_raw).resolve(strict=False) != task_root:
        return f"repository {repo_label!r} checkout is not a git repository root to prove it belongs to {url_repo!r}", None

    origin_url = run_git_command(["remote", "get-url", "origin"], cwd=task_root, required=False).strip()
    if not origin_url:
        return f"repository {repo_label!r} checkout has no origin remote to prove it belongs to {url_repo!r}", None

    origin_slug = normalized_repository_slug(_github_remote_repository_slug(origin_url))
    registry_origin_slug = checkout_origin_slug(task_root)
    if origin_slug is None:
        return f"repository {repo_label!r} origin remote does not identify GitHub repository {url_repo!r}", None
    if origin_slug != url_slug:
        return (
            f"repository {repo_label!r} origin remote resolves to {origin_slug!r}, "
            f"not {url_repo!r}"
        ), None
    if registry_origin_slug is not None and registry_origin_slug != url_slug:
        return (
            f"repository {repo_label!r} origin remote resolves to an unexpected repository, "
            f"not {url_repo!r}"
        ), None
    return None, binding


def _review_target_base_branch_gap(
    config: dict[str, Any],
    task: dict[str, Any],
    repository_id: str,
    submission_base: str,
) -> str | None:
    """Cross-check a task's effective target branch rules against the submission base branch."""
    from github_bus import (
        task_pr_base_branch,  # lazy: github_bus imports github_reconciliation -> ai_status
    )

    raw_base = task.get("base_branch")
    if raw_base is not None:
        if not isinstance(raw_base, str):
            return f"the task names invalid base_branch {raw_base!r}"
        explicit = raw_base.strip()
        if explicit:
            if explicit != submission_base:
                return (
                    f"the task targets base_branch {explicit!r}, "
                    f"but its submission targets {submission_base!r}"
                )
            return None
    pr_base = str(task_pr_base_branch(config) or "").strip()
    delivery_base = str(delivery_merge_target_branch(config, repository_id) or "").strip()
    if not pr_base or not delivery_base:
        return f"the task repository {repository_id!r} has no effective target branch"
    if pr_base != submission_base:
        return (
            f"the task targets base_branch {pr_base!r} (via task_pr_base_branch), "
            f"but its submission targets {submission_base!r}"
        )
    if delivery_base != submission_base:
        return (
            f"the task repository {repository_id!r} targets base_branch {delivery_base!r}, "
            f"but its submission targets {submission_base!r}"
        )
    return None


def _review_submission_remote_head_gap(
    task: dict[str, Any],
    submission: dict[str, Any],
    *,
    expected_branch: str | None = None,
    expected_base: str | None = None,
) -> tuple[str | None, str | None]:
    """Verify the remote branch and PR still match the submitted head and branches, or return the gap reason."""
    task_id = str(task.get("id") or "").strip()
    branch = str(expected_branch or submission.get("branch") or task.get("branch") or "").strip()
    base_branch = str(expected_base or submission.get("base_branch") or "").strip()
    pr_number = submission.get("pr_number")
    submitted_sha = str(submission.get("remote_sha") or "").strip()
    if not submitted_sha:
        return "the current review submission has no remote_sha", None
    if not branch:
        return "the current review submission has no branch", None
    if not base_branch:
        return "the current review submission has no base_branch", None

    is_merged_submission = bool(submission.get("merged_at") or submission.get("merge_commit"))
    try:
        current_head = resolve_task_sha(task_id, force_refresh=True, task=task)
    except Exception as exc:
        detail = str(exc) if isinstance(exc, RuntimeError) else type(exc).__name__
        return f"remote branch head could not be verified ({detail})", None

    if not is_merged_submission:
        if not current_head:
            return (
                f"remote branch {branch!r} is missing on origin; cannot prove it still matches submitted {submitted_sha[:12]}",
                None,
            )
        if current_head != submitted_sha:
            return (
                f"remote branch {branch!r} is now at {current_head[:12]}, not submitted {submitted_sha[:12]}",
                None,
            )
        verified_head = current_head
    elif current_head:
        if current_head != submitted_sha:
            return (
                f"remote branch {branch!r} drifted to {current_head[:12]}, not merged submission {submitted_sha[:12]}",
                None,
            )
        verified_head = current_head
    else:
        merged_sha = resolve_immutable_merged_task_sha(task)
        if not merged_sha:
            return (
                f"remote branch {branch!r} is absent and merged submission {submitted_sha[:12]} could not be verified in git history",
                None,
            )
        if merged_sha != submitted_sha:
            return (
                f"merged submission resolved to {merged_sha[:12]}, not submitted {submitted_sha[:12]}",
                None,
            )
        verified_head = merged_sha

    try:
        pr_status, _ci_status = task_pr_ci_status(
            task_id,
            task=task,
            expected_head=verified_head,
            expected_branch=branch,
            expected_base=base_branch,
            max_age_seconds=0,
        )
    except Exception as exc:
        return f"submitted PR #{pr_number} could not be verified ({type(exc).__name__})", None

    pr_state_str = str(pr_status or "").strip().upper()
    if not pr_state_str:
        return (
            f"submitted PR #{pr_number} does not match {verified_head[:12]} "
            f"({branch!r} -> {base_branch!r}) or could not be verified",
            None,
        )
    if not is_merged_submission:
        if pr_state_str != "OPEN":
            return f"submitted PR #{pr_number} state is {pr_state_str!r}, not 'OPEN'", None
    elif pr_state_str not in {"MERGED", "OPEN"}:
        return (
            f"merged submission PR #{pr_number} state is {pr_state_str!r}, not 'MERGED' or 'OPEN'",
            None,
        )
    return None, verified_head


def _matching_review_submission_events(
    task_id: str,
    handoff: dict[str, Any],
    logs: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """Return `review_submission` log payloads whose recorded submission could have sent `handoff`."""
    if handoff.get("reason"):
        return []
    return [
        entry["submission"]
        for entry in logs
        if isinstance(entry, dict)
        and entry.get("type") == "review_submission"
        and entry.get("task_id") == task_id
        and entry.get("ts") == handoff.get("created_at")
        and entry.get("agent") == handoff.get("from")
        and isinstance(entry.get("submission"), dict)
        # A recovery publication sends no handoff of its own.
        and not entry.get("merge_group_recovery_publication")
        and entry.get("message")
        == f"Submitted PR #{entry['submission'].get('pr_number')} to {handoff.get('to')}: {handoff.get('message')}"
    ]


def _matching_review_handoff_events(
    task: dict[str, Any], handoff: dict[str, Any], logs: list[dict[str, Any]], *, finalize: bool = False,
    handoffs: list[Any] | None = None,
) -> list[dict[str, Any]]:
    """Prove native submit_review, handoff, re_review and approval deliveries separately.

    Pre-stamp writers did not put PR/role fields on handoff or re_review events.
    Their original verified submission binds the candidate; the exact assign
    serialization binds the roles at delivery. Current seats or message intent
    cannot supply missing historical authority. Assignments update delivery
    roles without rewriting the verified candidate or original submitter. A
    branch change invalidates that candidate, not the unchanged recorded roles.
    A restore delivers an earlier signature: prove that signature independently
    of the later owner's restore event and its delivery time/message.
    """
    task_id = str(task.get("id") or "")
    submission = task.get("review_submission")
    if (submission is not None and not isinstance(submission, dict)) or handoff.get("reason"):
        return []
    sender, target = handoff.get("from"), handoff.get("to")
    created = parse_timestamp(handoff.get("created_at"))
    if created is None:
        return []
    matches = [] if finalize else _matching_review_submission_events(task_id, handoff, logs)
    if matches:
        # submit_review itself records both the recipient and full candidate;
        # unlike the other old writers it needs no reconstructed role snapshot.
        return matches
    owner = reviewer = None
    anchor: dict[str, Any] | None = None
    approval: tuple[dict[str, Any], str] | None = None
    delivery: dict[str, Any] | None = None
    downgrade: dict[str, Any] | None = None
    approval_count = restore_delivery_count = 0
    previous_ts: datetime | None = None
    seen_submissions: set[str] = set()
    had_verified_candidate = bool(task.get("last_approved_head") or task.get("approved_head"))
    entries = [entry for entry in logs if isinstance(entry, dict) and entry.get("task_id") == task_id]
    # Receipt indices follow the native writer's append order. Retain possible
    # pairings until the next downgrade proves which return it settled; second-
    # resolution clocks alone cannot distinguish adjacent transactions. Counts
    # saturate at two: more than one complete pairing is ambiguous, not a grant.
    return_paths: dict[int, int] | None = None
    for position, entry in enumerate(entries):
        timestamp = parse_timestamp(entry.get("ts"))
        if timestamp is None or (previous_ts is not None and timestamp < previous_ts):
            return []
        previous_ts = timestamp
        next_timestamp = parse_timestamp(entries[position + 1].get("ts")) if position + 1 < len(entries) else None
        kind = entry.get("type")
        if finalize and kind in {
            "branch_retargeted", "review_submission", "reopen", "re_review", "handoff", "done",
            *ROLE_TRANSFER_LOG_TYPES, ASSIGNMENT_REPAIR_LOG_TYPE,
        }:
            matches.clear()
            approval, approval_count = None, 0
            delivery = downgrade = None
            return_paths = None
        if finalize and kind in {"progress", "start"}:
            # Only the first owner command after an approval/restore actually
            # downgrades it and settles that delivery. Later ordinary progress
            # must not replace the transaction that performed the settlement.
            matches.clear()
            if downgrade is None and delivery is not None and approval and entry.get("agent") == owner:
                downgrade = entry
                restore_delivery_count = 0
        if kind in {"review_submission", "pre_review", "review_approved"}:
            had_verified_candidate = True
        if kind == "assign":
            # This is the native writer's wire format, not prose classification.
            assignment_message = str(entry.get("message") or "")
            if entry.get("cleared_optional_pin") == "frozen_evidence_base_sha":
                previous_pin = entry.get("previous_frozen_evidence_base_sha")
                suffix = f" (cleared erroneous optional pin frozen_evidence_base_sha={previous_pin})"
                if (
                    isinstance(previous_pin, str) and previous_pin.strip()
                    and "frozen_evidence_base_sha" in entry
                    and entry["frozen_evidence_base_sha"] is None
                    and assignment_message.endswith(suffix)
                ):
                    assignment_message = assignment_message[:-len(suffix)]
            assigned = re.fullmatch(
                rf"Assigned {re.escape(task_id)} to (\S+) with reviewer (\S+)",
                assignment_message,
            )
            assigned_roles = assigned.groups() if assigned else (None, None)
            # Re-recording both existing seats (e.g. a title update) does not
            # revoke the exact candidate's approval. A changed or unprovable
            # pair does; assigning the old pair back cannot restore it.
            if finalize and (not assigned or assigned_roles != (owner, reviewer)):
                matches.clear()
                approval, approval_count = None, 0
                delivery = downgrade = None
                return_paths = None
            owner, reviewer = assigned_roles
        elif kind == "branch_retargeted":
            anchor = None
        elif kind in ROLE_TRANSFER_LOG_TYPES or kind == ASSIGNMENT_REPAIR_LOG_TYPE:
            # A legacy event without a complete role snapshot is not a new grant.
            anchor = None
            owner = reviewer = None
        elif kind == "review_submission":
            source = entry.get("submission")
            fingerprint = json.dumps(entry, sort_keys=True)
            duplicate = fingerprint in seen_submissions
            seen_submissions.add(fingerprint)
            anchor = None
            if (
                not duplicate
                and isinstance(source, dict) and isinstance(submission, dict)
                and not entry.get("merge_group_recovery_publication")
                and all(source.get(field) == submission.get(field) for field in _LEGACY_REVIEW_SUBMISSION_MATCH_FIELDS)
                and entry.get("agent") == source.get("submitted_by")
                and owner and reviewer
                and isinstance(entry.get("message"), str)
                and entry["message"].startswith(f"Submitted PR #{source.get('pr_number')} to {reviewer}: ")
            ):
                anchor = source
        elif finalize and kind == "review_approved":
            approval_count += 1
            if (approval_count == 1 and anchor is not None and (owner, reviewer) == (target, sender)
                    and entry.get("agent") == reviewer
                    and not review_independence_block_reason(owner, reviewer)
                    and all(not review_independence_block_reason(author, reviewer)
                            for author in [anchor.get("submitted_by"), *(anchor.get("source_authors") or [])])):
                approval = (anchor, reviewer)
                return_paths = None
                delivery, downgrade = entry, None
                if timestamp == created and (entry.get("message") or _REVIEW_FINALIZE_DEFAULT_MESSAGE) == handoff.get("message"):
                    matches.append(anchor)
                else:
                    matches.clear()
            else:
                matches.clear()
                approval = None
                delivery = downgrade = None
        elif finalize and kind == "restore_approved":
            # The owner restores, but never signs. Old CLI writers logged this
            # command before sync independently timestamped the new delivery.
            # Prove the transaction from the retained signature, the owner's
            # downgrade and its settled prior delivery, then a unique complete
            # chain of return receipts. No elapsed-time allowance; equal-second
            # endpoints are disambiguated by settlement and append order.
            restore_delivery_count += 1
            prior = [
                (index, other) for index, other in enumerate(handoffs or [])
                if isinstance(other, dict) and delivery and downgrade
                and other.get("task_id") == task_id
                and (other.get("from"), other.get("to")) == (reviewer, owner)
                and other.get("status") == "done"
                and other.get("message") == (delivery.get("message") or _REVIEW_FINALIZE_DEFAULT_MESSAGE)
                and not other.get("reason")
                and (settled := parse_timestamp(other.get("resolved_at"))) is not None
                and parse_timestamp(downgrade.get("ts")) <= settled <= timestamp
                and (prior_created := parse_timestamp(other.get("created_at"))) is not None
                and parse_timestamp(delivery.get("ts")) <= prior_created <= parse_timestamp(downgrade.get("ts"))
                and (delivery.get("type") != "review_approved" or other.get("created_at") == delivery.get("ts"))
            ]
            returned = [
                (index, other) for index, other in enumerate(handoffs or [])
                if isinstance(other, dict) and other.get("task_id") == task_id
                and (other.get("from"), other.get("to")) == (reviewer, owner)
                and other.get("message") == (entry.get("message") or _REVIEW_FINALIZE_DEFAULT_MESSAGE)
                and not other.get("reason")
                and (return_created := parse_timestamp(other.get("created_at"))) is not None
                and return_created >= timestamp
                # Sync completes this transaction before the next command can
                # run. Bound each return, so identical later restore messages
                # cannot be counted in or substituted for an earlier cycle.
                and (next_timestamp is None or return_created <= next_timestamp)
            ]
            # Append order cannot legitimize a copied receipt within this
            # transaction. Unrelated settled history outside it grants nothing
            # and must not revoke a later independently proven approval either.
            ambiguous_receipts = False
            for candidates in (prior, returned):
                receipts = [
                    json.dumps([other.get(field) for field in ("created_at", "message", "status", "resolved_at")], sort_keys=True)
                    for _, other in candidates
                ]
                ambiguous_receipts |= len(receipts) != len(set(receipts))
            if (restore_delivery_count == 1 and not ambiguous_receipts and anchor is not None
                    and approval == (anchor, task.get("last_approved_by"))
                    and (owner, reviewer) == (target, sender)
                    and reviewer == task.get("last_approved_by")
                    and entry.get("agent") == owner
                    and entry.get("approved_head") == anchor.get("remote_sha")):
                next_paths: dict[int, int] = {}
                for prior_index, _ in prior:
                    count = 1 if return_paths is None else return_paths.get(prior_index, 0)
                    for return_index, _ in returned:
                        # A return is appended after the delivery it replaces.
                        # This also prevents reuse across equal-second rounds.
                        if count and return_index > prior_index:
                            next_paths[return_index] = min(2, next_paths.get(return_index, 0) + count)
                return_paths = next_paths
                delivery, downgrade = (entry if next_paths else None), None
                matches.clear()
                if sum(next_paths.values()) == 1 and any(
                    index in next_paths and other == handoff for index, other in returned
                ):
                    matches.append(anchor)
            else:
                matches.clear()
                delivery = downgrade = None
                return_paths = {}
        elif not finalize and kind in {"handoff", "re_review"} and timestamp == created:
            unpublished_request = kind == "re_review" and submission is None and not had_verified_candidate
            if (anchor is None and not unpublished_request) or (owner, reviewer) != (sender, target):
                continue
            actor = entry.get("agent")
            if kind == "handoff":
                delivered = actor == sender and entry.get("message") == f"Handoff to {target}: {handoff.get('message')}"
            else:
                # re_review always sends owner -> reviewer, even when the
                # reviewer (not the sender) invoked the native command.
                delivered = actor in {owner, reviewer} and entry.get("message") == handoff.get("message")
            if delivered:
                matches.append({} if unpublished_request else anchor)
    return matches


def _role_transfer_named_by(message: str, sender: str, target: str) -> str:
    """The role a scheduler reassignment message says it moved from `sender` to `target`, or ""."""
    old, new = re.escape(sender), re.escape(target)
    for role, title in (("owner", "ownership"), ("reviewer", "review")):
        if re.match(
            rf"(?:Auto-reassigned {title} from {old} to {new} after "
            rf"|Automatically reassigned {role} to {new} while {role} {old} is "
            rf"|(?:Auto-reconciled task assignment integrity: |Auto-reassigned \S+ away from unavailable lane [^;]*; )"
            rf"(?:[^.]*, )?{role} {old} -> {new}[,.])",
            message,
        ):
            return role
    # Only a review is moved for want of independence.
    return "reviewer" if re.match(rf"Reassigned review to {new}: (?:reviewer )?{old} ", message) else ""


def _recorded_role_transfer(
    task: dict[str, Any], handoff: dict[str, Any], logs: list[dict[str, Any]]
) -> str:
    """The role the scheduler recorded handing `handoff`'s addressee when it sent it, or "".

    `persist_task_reassignment` writes one message into the handoff and into
    `assignment_note` in one write; its callers then log that message, with the
    actors they moved the role between. Either record names the role: the event
    by those actors, the note by the takeover authorization written with it or
    by its own words, so a transfer stays provable once the log rotates. Holding
    a seat before or after does not: the same addressee may have been sent the
    work in another role.
    """
    message = handoff.get("message")
    sender = canonical_agent_name(handoff.get("from"))
    target = canonical_agent_name(handoff.get("to"))
    if not (message and sender and target) or handoff.get("reason"):
        return ""
    for entry in logs:
        if (
            not isinstance(entry, dict)
            or entry.get("task_id") != task.get("id")
            or entry.get("message") != message
        ):
            continue
        if entry.get("type") in ROLE_TRANSFER_LOG_TYPES:
            for role in ROLE_TRANSFER_HANDOFF_SOURCES:
                if (
                    canonical_agent_name(entry.get(f"to_{role}")) == target
                    and canonical_agent_name(entry.get(f"from_{role}")) == sender
                ):
                    return role
        elif entry.get("type") == ASSIGNMENT_REPAIR_LOG_TYPE:
            role = _role_transfer_named_by(message, sender, target)
            if role:
                return role
    if task.get("assignment_note") != message:
        return ""
    authorization = task.get("handoff_authorization")
    if (
        isinstance(authorization, dict)
        and canonical_agent_name(authorization.get("authorized_successor")) == target
        and canonical_agent_name(authorization.get("transferred_from")) == sender
    ):
        return "owner"
    return _role_transfer_named_by(message, sender, target)


def former_review_handoff_gap(
    task: dict[str, Any],
    handoff: dict[str, Any],
    handoffs: list[dict[str, Any]],
    logs: list[dict[str, Any]],
) -> str | None:
    """Why `handoff` is not provably the one `submit_review` sent for the current submission, or None.

    `submit_review` writes its handoff and a `review_submission` event in one
    transaction, so that event is the original record of whom the handoff
    addressed, in which role, and for which PR, branch and head. A different
    addressee proves none of that. One event sent one handoff: `re_review` and
    `handoff` can repeat its words to the same reviewer within the second the
    timestamps resolve, so a handoff that shares them with another, settled or
    not, is not provably the submitted one. The submission it names has to be
    the one the task still carries, and the current reviewer has to be
    independent of it, or nobody has taken the former reviewer's place.
    """
    submission = task.get("review_submission")
    if not isinstance(submission, dict) or not submission:
        return "the task has no review submission it could belong to"
    if handoff.get("reason"):
        return f"it is a {handoff['reason']} handoff, not one a review submission sent"
    sent = _matching_review_handoff_events(task, handoff, logs)
    if len(sent) != 1:
        return f"the activity log holds {len(sent)} review submissions that could have sent it, not exactly one"
    identity = ("task_id", "from", "to", "created_at", "message")
    alike = sum(all(other.get(field) == handoff.get(field) for field in identity) for other in handoffs)
    if alike != 1:
        return f"{alike} handoffs match the one review submission that could have sent it"
    for field in (
        "pr_number", "pr_url", "branch", "base_branch", "remote_sha", "source_base", "source_head",
        "source_authors", "submitted_by",
    ):
        if sent[0].get(field) != submission.get(field):
            return (
                f"it was sent for {field} {sent[0].get(field)!r}, "
                f"but the current submission has {submission.get(field)!r}"
            )
    for field in ("pr_number", "pr_url", "branch"):
        if task.get(field) != submission.get(field):
            return f"the task names {field} {task.get(field)!r}, but its submission has {submission.get(field)!r}"
    raw_submission_branch = submission.get("branch")
    submission_branch = raw_submission_branch.strip() if isinstance(raw_submission_branch, str) else ""
    if not submission_branch:
        return "the current review submission has no branch"
    raw_submission_base = submission.get("base_branch")
    submission_base = raw_submission_base.strip() if isinstance(raw_submission_base, str) else ""
    if not submission_base:
        return "the current review submission has no base_branch"

    config = status_runtime_config()
    repo_gap, binding = _review_pr_repository_gap(config, task, submission)
    if repo_gap is not None or binding is None:
        return repo_gap or "the task repository could not be resolved"
    base_gap = _review_target_base_branch_gap(config, task, binding.repo_id, submission_base)
    if base_gap is not None:
        return base_gap
    remote_gap, verified_head = _review_submission_remote_head_gap(
        task,
        submission,
        expected_branch=submission_branch,
        expected_base=submission_base,
    )
    if remote_gap is not None or not verified_head:
        return remote_gap or "remote review submission head could not be verified"
    return review_source_independence_block_reason(
        task, task.get("reviewer"), verified_head
    )


def retire_superseded_assignment_handoffs(
    state: dict[str, Any],
    task: dict[str, Any],
    *,
    previous: dict[str, Any],
    actor: str,
    timestamp: str,
) -> dict[str, Any]:
    """Close what an assignment replaced; return the audit fields for its log entry.

    `task` is the complete record this assignment writes, its metadata included,
    and `previous` the one it replaces. Metadata can change the PR, the branch or
    a helper lease in the same write, so identity has to hold in both records,
    and a lease or recovery either of them carries protects the handoff.

    `persist_task_reassignment` closes the replaced actor's handoffs in the same
    write that moves a task; this is that rule for `assign`. Which role a handoff
    was sent for is read from what recorded sending it, never from a seat its
    addressee held before, holds now or is leaving: the `review_submission` event
    of the submission the task still carries, the scheduler's transfer of the
    owner or reviewer role, or the merge_group failure the handoff itself names.
    It is closed only when its addressee no longer holds that role, and a
    submitted one only when `former_review_handoff_gap` finds nothing that
    contradicts the candidate the current reviewer takes over.

    Without that evidence, because the log rotated it out or because it names
    another candidate, the handoff stays as it is and is reported as
    `unproven_handoffs` with the reason, even when this very assignment replaced
    its addressee: a submission whose event is gone looks exactly like an
    ordinary handoff, and closing it would skip the candidate check. Staying
    pending starts nobody: the launch gate drops a wake whose addressee no
    longer holds the task.

    The replaced handoffs of a live holder, and those a merge_group recovery is
    judged by, are kept as `superseded` instead of closed: the record and its
    authorization stay, but from this write on it wakes nobody, neither during
    the hold nor between its end and the next `assign`. They carry
    `superseded_by_assignment` with the role and the evidence that named it, so
    the role need not be proven again when the hold ends; the candidate still
    has to be. A record an older `assign` wrote without that source is judged
    like any other. Regaining the role makes the handoff pending again and drops
    the record.

    Records are closed in place and the takeover authorization moves to history
    once its own handoff is settled; nothing is issued to the new actors.
    """
    task_id = task["id"]
    owner = canonical_agent_name(task.get("owner"))
    reviewer = canonical_agent_name(task.get("reviewer"))
    holders = {"owner": owner, "reviewer": reviewer}
    previous_owner = canonical_agent_name(previous.get("owner"))
    previous_reviewer = canonical_agent_name(previous.get("reviewer"))
    recovery_held = any(
        merge_group_route_recovery_hold(
            {**record, "reviewer": previous_reviewer}, state.get("handoffs")
        )
        for record in (previous, task)
    )

    # Who lost a seat decides which handoffs are worth a report, not their role.
    replaced = {
        actor_name
        for actor_name, current in ((previous_owner, owner), (previous_reviewer, reviewer))
        if actor_name and actor_name != current
    }

    authorization = task.get("handoff_authorization")
    successor = transferred_from = ""
    if isinstance(authorization, dict):
        successor = canonical_agent_name(authorization.get("authorized_successor"))
        transferred_from = canonical_agent_name(authorization.get("transferred_from"))

    audit: dict[str, Any] = {}
    transfer_unsettled = False
    logs: list[dict[str, Any]] | None = None

    def recorded_source(handoff: dict[str, Any], target: str, recorded: dict[str, Any]) -> tuple[str, str]:
        """The role `handoff` was sent for and the record that says so, or two empty strings."""
        if _matching_review_handoff_events(task, handoff, logs):
            return "reviewer", FORMER_REVIEW_HANDOFF_SOURCE
        if handoff.get("reason") == MERGE_GROUP_FAILURE_HANDOFF_REASON and (
            target == previous_reviewer or recorded.get("role") == "reviewer"
        ):
            # Its producer addresses the reviewer, and the owner only without one.
            return "reviewer", MERGE_GROUP_FAILURE_HANDOFF_REASON
        # A hold can outlive the log, so the source it was recorded with still counts.
        role = recorded.get("role")
        if role not in ROLE_TRANSFER_HANDOFF_SOURCES or recorded.get("source") != ROLE_TRANSFER_HANDOFF_SOURCES[role]:
            role = _recorded_role_transfer(task, handoff, logs)
        return (role, ROLE_TRANSFER_HANDOFF_SOURCES[role]) if role else ("", "")

    def former_review_gap(handoff: dict[str, Any]) -> str | None:
        gap = former_review_handoff_gap(task, handoff, state["handoffs"], logs)
        if gap is None:
            gap = former_review_handoff_gap(
                {**previous, "owner": owner, "reviewer": reviewer},
                handoff,
                state["handoffs"],
                logs,
            )
            gap = gap and f"before this assignment, {gap}"
        return gap

    for handoff in state.get("handoffs", []):
        if handoff.get("task_id") != task_id or handoff.get("status") == "done":
            continue
        if logs is None:
            logs = load_logs()
        target = canonical_agent_name(handoff.get("to"))
        recorded = handoff.get("superseded_by_assignment")
        if not isinstance(recorded, dict) or recorded.get("role") not in holders:
            recorded = {}
        role, source = recorded_source(handoff, target, recorded)
        # The authorization stays while a handoff it may belong to does.
        may_be_transfer = bool(
            role != "reviewer"
            and target
            and target == successor
            and canonical_agent_name(handoff.get("from")) == transferred_from
        )
        if holders.get(role or recorded.get("role")) == target:
            if recorded:
                handoff.pop("superseded_by_assignment")
                handoff["status"] = "pending"
            transfer_unsettled = transfer_unsettled or may_be_transfer
            continue
        if not role and not recorded and target in holders.values() and target not in replaced:
            transfer_unsettled = transfer_unsettled or may_be_transfer
            continue
        held = recovery_held or any(live_handoff_holder(rec, target) for rec in (previous, task))
        record = {
            "from": handoff.get("from"),
            "to": handoff.get("to"),
            "created_at": handoff.get("created_at"),
        }
        gap = None
        if source in {"", FORMER_REVIEW_HANDOFF_SOURCE} and not (recorded and held):
            gap = former_review_gap(handoff)
            if gap is not None and not source and not handoff.get("reason"):
                gap = f"no recorded role transfer sent it, and {gap}"
        if gap is not None:
            transfer_unsettled = transfer_unsettled or may_be_transfer
            if str(task.get("status") or "").strip().lower() == "review_approved":
                continue  # `normalize_handoffs` settles all but the owner's in this same write.
            if recorded:
                record["status"] = HANDOFF_SUPERSEDED
            audit.setdefault("unproven_handoffs", []).append({**record, "reason": gap})
            continue
        if not (recorded and held):
            handoff["superseded_by_assignment"] = {
                "role": role,
                "replaced_by": holders[role],
                "by": actor,
                "source": source,
            }
        record["role"] = role or recorded["role"]
        if held:
            handoff["status"] = HANDOFF_SUPERSEDED
            transfer_unsettled = transfer_unsettled or may_be_transfer
            audit.setdefault("protected_handoffs", []).append(record)
            continue
        handoff["status"] = "done"
        handoff["resolved_at"] = timestamp
        audit.setdefault("superseded_handoffs", []).append(record)

    if (
        successor
        and successor != owner
        and not (recovery_held or transfer_unsettled)
        and not any(live_handoff_holder(record, successor) for record in (previous, task))
    ):
        history = task.get("handoff_authorization_history", [])
        if not isinstance(history, list):
            raise SystemExit("Invalid handoff_authorization_history; refusing to overwrite transfer evidence")
        task["handoff_authorization_history"] = [
            *history,
            {
                **authorization,
                "superseded_at": timestamp,
                "superseded_by_owner": owner,
                "superseded_by": actor,
            },
        ]
        task.pop("handoff_authorization")
        audit["superseded_handoff_authorization"] = successor
    return audit


def command_assign(state: dict[str, Any], args: list[str]) -> None:
    from wave_guards import WaveGuardError, check_wave_assign

    if len(args) < 3:
        raise SystemExit("Usage: assign <task-id> <owner> <reviewer> [title]")
    actor = current_actor_validated()
    try:
        check_wave_assign(state.get("wave_state") or {})
    except WaveGuardError as exc:
        raise SystemExit(f"Wave guard rejected assign: {exc}") from exc
    task_id = args[0]
    owner = resolve_actor_reference(args[1], field="owner")
    reviewer = resolve_actor_reference(args[2], field="reviewer")
    title = args[3] if len(args) > 3 else os.environ.get("TASK_TITLE")
    summary_zh = os.environ.get("TASK_SUMMARY_ZH")
    metadata = task_metadata_from_env()
    provenance_fields = sorted(REVIEW_PROVENANCE_FIELDS.intersection(metadata))
    if provenance_fields:
        raise SystemExit(
            f"Cannot assign {task_id}: TASK_METADATA_JSON may not set review provenance "
            f"{provenance_fields}; those record what a reviewer or submission actually did and "
            "are written only by the review lifecycle commands. Run `re_review` so an "
            "independent reviewer signs the head. 未寫入任何 assignment。"
        )
    # The arguments name the task and its actors, and every check below judges
    # them. Metadata is merged over the record afterwards, so a different value
    # here would be written in place of what was judged.
    for field, argument in (("id", task_id), ("owner", owner), ("reviewer", reviewer)):
        if field in metadata and metadata[field] != argument:
            raise SystemExit(
                f"Cannot assign {task_id}: TASK_METADATA_JSON may not set a different {field} "
                f"({metadata[field]!r}, argument is {argument!r}). 未寫入任何 assignment。"
            )
    requested_dependencies = parse_csv_env("TASK_DEPENDS_ON")
    task = get_task(state, task_id)
    if task is not None and "TASK_DEPENDS_ON" in os.environ:
        raise SystemExit(
            "既有 task 的 depends_on 不可由 assign 靜默修改；請使用 "
            "set_dependencies <task-id> <dep1,dep2|-> <message>，以留下 dependency audit event。"
        )
    clearing_optional_pin = (
        "frozen_evidence_base_sha" in metadata
        and metadata["frozen_evidence_base_sha"] is None
    )
    previous_optional_pin: str | None = None
    if clearing_optional_pin:
        previous_optional_pin = _validate_assign_optional_pin_removal(
            state,
            task_id=task_id,
            task=task,
            actor=actor,
            owner=owner,
            reviewer=reviewer,
            title=title,
            summary_zh=summary_zh,
            metadata=metadata,
        )
    effective_metadata = {} if clearing_optional_pin else metadata
    validate_assignment_protected_paths(task_id, task, effective_metadata)
    # Do this before priority checks, timestamping, or any task/agent mutation.
    # An invalid source document must fail at assignment time rather than leave
    # a board record that the dispatcher can only reject repeatedly later.
    validate_assignment_source_docs(task_id, task, effective_metadata)
    if task is None:
        priority = str(effective_metadata.get("priority") or "P2").strip().upper()
        if priority not in {"P0", "P1", "P2", "P3"}:
            raise SystemExit("TASK_PRIORITY must be one of P0, P1, P2, or P3")
        effective_metadata["priority"] = priority
    elif "priority" in effective_metadata:
        priority = str(effective_metadata.get("priority") or "").strip().upper()
        if priority not in {"P0", "P1", "P2", "P3"}:
            raise SystemExit("TASK_PRIORITY must be one of P0, P1, P2, or P3")
        effective_metadata["priority"] = priority
    if owner == reviewer:
        raise SystemExit("Reviewer cannot equal owner")
    independence_reason = review_independence_block_reason(owner, reviewer)
    if independence_reason:
        raise SystemExit(
            f"Cannot assign {task_id}: {independence_reason}。未寫入任何 assignment。"
        )

    # Judge the record this assignment is about to create, not the one it
    # replaces. The task_class an explicit value in this invocation sets wins
    # over the stored one, and the actors are the incoming pair -- reading the
    # old task alone would measure the assignment against a class and a shape it
    # will not have once written.
    effective_task_class = str(
        effective_metadata.get("task_class")
        if "task_class" in effective_metadata
        else ((task or {}).get("task_class") or "")
    ).strip()
    # `metadata` is folded in because it is where this invocation declares the
    # things that decide whether the policy applies at all -- `task_class`,
    # `non_dispatchable`, `human_required_roles`. Creating a human gate would
    # otherwise be judged against a task that does not exist yet, and re-classing
    # an existing one against the class it is being moved off.
    # A brand-new task has no stored id, and the policy can select by task id.
    effective_task = {**(task or {}), **effective_metadata, "id": task_id, "owner": owner, "reviewer": reviewer}
    if clearing_optional_pin:
        effective_task.pop("frozen_evidence_base_sha", None)
    if effective_task_class:
        effective_task["task_class"] = effective_task_class
    for actor_name, actor_role, field in (
        (owner, "owner", "owner"),
        (reviewer, "reviewer", "reviewer"),
    ):
        # Re-recording the actor a task already has preserves history; writing a
        # different name grants execution or review that does not exist yet. Only
        # the second is a new grant, and only the second loses the pinned-head
        # exemption -- otherwise an approved task would be a place where any lane
        # could be installed precisely because its head was already frozen.
        recorded = canonical_agent_name((task or {}).get(field))
        block_reason = role_provider_assignment_block_reason(
            actor_name,
            role=actor_role,
            task_class=effective_task_class,
            task=effective_task,
            grants_new_authority=canonical_agent_name(actor_name) != recorded,
        )
        if block_reason:
            raise SystemExit(
                f"Cannot assign {task_id}: {field} {actor_name} 不符合 role/provider 派工政策"
                f"（{block_reason}）。未寫入任何 assignment。"
            )

    timestamp = iso_now()
    superseded_audit: dict[str, Any] = {}
    previous: dict[str, Any] = {}
    if task is None:
        validate_dependency_update(state, task_id, requested_dependencies)
        if archived_task_snapshot(task_id):
            raise SystemExit(
                f"Task {task_id} is archived. Create a new follow-up task instead of reusing the archived task id."
            )
        task = {
            "id": task_id,
            "title": title,
            "summary_zh": summary_zh,
            "phase": os.environ.get("TASK_PHASE", "Unassigned"),
            "owner": owner,
            "reviewer": reviewer,
            "status": "todo",
            "depends_on": requested_dependencies,
            "artifacts": parse_csv_env("TASK_ARTIFACTS"),
            "acceptance": parse_csv_env("TASK_ACCEPTANCE"),
            "next": "Assignment created",
            "last_update": timestamp,
        }
        task.update(effective_metadata)
        state["tasks"].append(task)
    else:
        if clearing_optional_pin:
            task.pop("frozen_evidence_base_sha", None)
            task["last_update"] = timestamp
            task["next"] = task.get("next") or "Assignment created"
        else:
            previous = dict(task)
            task["owner"] = owner
            task["reviewer"] = reviewer
            if title:
                task["title"] = title
            if summary_zh:
                task["summary_zh"] = summary_zh
            if effective_metadata:
                task.update(effective_metadata)
            superseded_audit = retire_superseded_assignment_handoffs(
                state, task, previous=previous, actor=actor, timestamp=timestamp
            )
            task["last_update"] = timestamp
            task["next"] = "Ownership updated"

    agent = get_agent(state, owner)
    if os.environ.get("TASK_BRANCH"):
        agent["branch"] = os.environ["TASK_BRANCH"]

    log_entry: dict[str, Any] = {
        "ts": timestamp,
        "agent": actor,
        "type": "assign",
        "task_id": task_id,
        "message": f"Assigned {task_id} to {owner} with reviewer {reviewer}",
        **superseded_audit,
    }
    for kept in superseded_audit.get("unproven_handoffs", []):
        kept_status = kept.get("status") or "pending"
        print(f"Kept {kept_status} handoff {kept['from']} -> {kept['to']} of {task_id}: {kept['reason']}")
    if clearing_optional_pin and previous_optional_pin is not None:
        log_entry.update(
            {
                "previous_frozen_evidence_base_sha": previous_optional_pin,
                "frozen_evidence_base_sha": None,
                "cleared_optional_pin": "frozen_evidence_base_sha",
                "message": (
                    f"Assigned {task_id} to {owner} with reviewer {reviewer} "
                    f"(cleared erroneous optional pin frozen_evidence_base_sha={previous_optional_pin})"
                ),
            }
        )
    # A role difference is not adjudication. Only an explicit Orchestrator
    # assignment records a decision on the currently handed event, using the
    # same native note evidence and settlement path as an explicit bound note.
    if actor == "Orchestrator" and previous and (
        previous.get("owner") != owner or previous.get("reviewer") != reviewer
    ):
        handed_ref = _normalized_task_event_ref(task_id, task.get("review_churn_decision_event"))
        if handed_ref is not None:
            history = task.setdefault("note_history", [])
            if not isinstance(history, list):
                raise SystemExit("Invalid note_history; refusing to overwrite event evidence")
            decision = task_command_event(
                task, timestamp=timestamp, actor=actor, kind="note", message=log_entry["message"],
                decided_event=_event_ref_to_dict(handed_ref),
            )
            history.append(deepcopy(decision))
            _settle_orchestrator_decision_wait(
                state, task, event=decision, timestamp=timestamp, actor=actor, bound_ref=handed_ref,
            )
            append_log(decision)
    append_log(log_entry)
    if requested_dependencies:
        append_log(
            {
                "ts": timestamp,
                "agent": actor,
                "type": "dependency_update",
                "task_id": task_id,
                "old_dependencies": [],
                "new_dependencies": requested_dependencies,
                "message": "Initial dependency declaration during canonical task assignment.",
                "source": "canonical_cli",
            }
        )


def command_set_dependencies(state: dict[str, Any], args: list[str]) -> None:
    """Set one task's dependency edges through the audited canonical CLI.

    Usage: ``set_dependencies <task-id> <dep1,dep2|-> <message>``.  The
    dependency field is parsed before any task field is changed, and the
    candidate graph must resolve through the live board/archive without a
    self-edge or reachable cycle.
    """
    if len(args) < 2:
        raise SystemExit(
            "Usage: set_dependencies <task-id> <dep1,dep2|-> <message>"
        )
    task_id = args[0]
    if len(args) >= 3:
        raw_dependencies, message = args[1], args[2]
    elif "TASK_DEPENDS_ON" in os.environ:
        # Keep the existing task metadata convention usable for operators who
        # need a long/quoted dependency list while making the mutation itself
        # explicit and auditable through this command.
        raw_dependencies = os.environ.get("TASK_DEPENDS_ON", "")
        message = args[1]
    else:
        raw_dependencies = args[1]
        message = "Dependency list updated via canonical CLI."
    actor = current_actor_validated()
    task = get_task(state, task_id)
    if task is None:
        raise SystemExit(f"Unknown task: {task_id}")
    owner = canonical_agent_name(task.get("owner"))
    reviewer = canonical_agent_name(task.get("reviewer"))
    if actor not in {owner, reviewer}:
        raise SystemExit(
            f"Only the owner ({owner}) or reviewer ({reviewer}) can update dependencies for {task_id}"
        )

    dependencies = parse_dependency_argument(raw_dependencies)
    validate_dependency_update(state, task_id, dependencies)
    previous = [str(item).strip() for item in (task.get("depends_on") or []) if str(item).strip()]
    if previous == dependencies:
        raise SystemExit(f"Dependency list for {task_id} is unchanged")

    timestamp = iso_now()
    task["depends_on"] = dependencies
    task["last_update"] = timestamp
    task["next"] = message
    append_log(
        {
            "ts": timestamp,
            "agent": actor,
            "type": "dependency_update",
            "task_id": task_id,
            "old_dependencies": previous,
            "new_dependencies": dependencies,
            "message": message,
            "source": "canonical_cli",
        }
    )


def task_actor_may_execute(task: dict[str, Any], actor: str) -> bool:
    """Owner or the holder of a live helper lease may mutate execution state."""
    if canonical_agent_name(task.get("owner")) == canonical_agent_name(actor):
        return True
    claim = task.get("helper_execution_lease") or {}
    if canonical_agent_name(claim.get("claimed_by")) != canonical_agent_name(actor):
        return False
    try:
        expires_at = datetime.fromisoformat(
            str(claim.get("lease_expires_at") or "").replace("Z", "+00:00")
        )
    except ValueError:
        return False
    if expires_at.tzinfo is None:
        expires_at = expires_at.replace(tzinfo=UTC)
    return expires_at.astimezone(UTC) > datetime.now(UTC)


def command_start(state: dict[str, Any], args: list[str]) -> None:
    if len(args) < 2:
        raise SystemExit("Usage: start <task-id> <message>")
    task_id, message = args[0], args[1]
    actor = current_actor_validated()
    task = get_task(state, task_id)
    if task is None:
        raise SystemExit(f"Unknown task: {task_id}")
    if not task_actor_may_execute(task, actor):
        raise SystemExit(f"Only the owner ({task.get('owner')}) can start {task_id}")
    obligation_reason = task_unresolved_board_obligation_reason(
        task, state=state, allow_worker_blockers=True
    )
    if obligation_reason:
        raise SystemExit(
            f"Cannot start {task_id}: unresolved obligation ({obligation_reason}). "
            "Resolve the obligation via its authorized actor before starting."
        )
    timestamp = iso_now()
    resolve_worker_only_blockers(
        state, task_id, timestamp=timestamp, resolution_ref=f"start:{actor}"
    )
    task.pop("waiting_for", None)
    task["status"] = "in_progress"
    task["last_update"] = timestamp
    task["next"] = message
    settle_transition_worker_handoffs(state, task_id, participants={actor}, timestamp=timestamp)
    append_log({"ts": timestamp, "agent": actor, "type": "start", "task_id": task_id, "message": message})


def task_command_event(
    task: dict[str, Any], *, timestamp: str, actor: str, kind: str, message: str,
    **details: Any,
) -> dict[str, Any]:
    """Version native note/reopen/progress events inside the existing task record.

    Contract v1: event_id is opaque; event_version is monotonic *per task*,
    allocated under the canonical command lock, not a timestamp, log offset or
    board write revision. Match task_id + event_id + event_version; an append
    to the activity log alone does not prove the task write committed. Missing
    fields on legacy tasks mean unknown history, not an adjudication. Only
    these commands advance task_event_version.

    last_task_event is the latest observation, not a resolution marker. Notes
    live in note_history; reviewer reopens live in review_reopen_history and
    carry the same reference on their routing handoff. Neither history is
    truncated: a consumer's saved event must survive progress and log rotation.
    All persistence still goes through sync_all/save_state (and task archival).
    These records confer no approval, provenance or continuation authority.
    """
    version = task.get("task_event_version", 0)
    if type(version) is not int or version < 0:
        raise SystemExit("Invalid task_event_version; refusing to reuse an event version")
    event = {
        **details,
        "event_schema_version": 1,
        "event_id": uuid.uuid4().hex,
        "event_version": version + 1,
        "ts": timestamp,
        "agent": actor,
        "type": kind,
        "task_id": task["id"],
        "message": message,
    }
    task["task_event_version"] = version + 1
    task["last_task_event"] = event
    return event


def command_progress(state: dict[str, Any], args: list[str]) -> None:
    if len(args) < 2:
        raise SystemExit("Usage: progress <task-id> <message>")
    task_id, message = args[0], args[1]
    actor = current_actor_validated()
    task = get_task(state, task_id)
    if task is None:
        raise SystemExit(f"Unknown task: {task_id}")
    if not task_actor_may_execute(task, actor):
        raise SystemExit(f"Only the owner ({task.get('owner')}) can progress {task_id}")
    timestamp = iso_now()
    if task["status"] in {"todo", "review_approved"}:
        task["status"] = "in_progress"
        task.pop("approved_head", None)
        task.pop("pre_review", None)
        task.pop("merge_route", None)
    task["last_update"] = timestamp
    task["next"] = message
    settle_transition_worker_handoffs(state, task_id, participants={actor}, timestamp=timestamp)
    append_log(task_command_event(task, timestamp=timestamp, actor=actor, kind="progress", message=message))


def _continuation_approval_nonce_in_use(state: dict[str, Any], nonce: str) -> bool:
    registry = state.get("human_continuation_approval_nonce_registry")
    if isinstance(registry, dict) and nonce in registry:
        return True
    for candidate_task in state.get("tasks", []) or []:
        if not isinstance(candidate_task, dict):
            continue
        records = []
        current = candidate_task.get("human_continuation_approval")
        if isinstance(current, dict):
            records.append(current)
        history = candidate_task.get("human_continuation_approval_history")
        if isinstance(history, list):
            records.extend(item for item in history if isinstance(item, dict))
        if any(str(item.get("nonce") or "").strip() == nonce for item in records):
            return True
    return False


def _parse_continuation_target_flags(
    args: list[str],
) -> tuple[list[str], tuple[str, int] | None, str | None]:
    positional: list[str] = []
    target_event_id: str | None = None
    target_event_version_raw: str | None = None
    target_fingerprint: str | None = None
    i = 0
    while i < len(args):
        arg = args[i]
        if arg.startswith("--event-id="):
            if target_event_id is not None:
                raise SystemExit("Duplicate --event-id flag")
            target_event_id = arg.split("=", 1)[1].strip()
        elif arg == "--event-id" and i + 1 < len(args):
            if target_event_id is not None:
                raise SystemExit("Duplicate --event-id flag")
            target_event_id = args[i + 1].strip()
            i += 1
        elif arg.startswith("--event-version="):
            if target_event_version_raw is not None:
                raise SystemExit("Duplicate --event-version flag")
            target_event_version_raw = arg.split("=", 1)[1].strip()
        elif arg == "--event-version" and i + 1 < len(args):
            if target_event_version_raw is not None:
                raise SystemExit("Duplicate --event-version flag")
            target_event_version_raw = args[i + 1].strip()
            i += 1
        elif arg.startswith("--blocker-fingerprint="):
            if target_fingerprint is not None:
                raise SystemExit("Duplicate --blocker-fingerprint flag")
            target_fingerprint = arg.split("=", 1)[1].strip()
        elif arg == "--blocker-fingerprint" and i + 1 < len(args):
            if target_fingerprint is not None:
                raise SystemExit("Duplicate --blocker-fingerprint flag")
            target_fingerprint = args[i + 1].strip()
            i += 1
        elif arg.startswith("--"):
            raise SystemExit(
                "Usage: approve_continuation <task-id> <reason> <expires-at> [nonce] "
                "[--event-id=<id> --event-version=<int> | --blocker-fingerprint=<hex>]"
            )
        else:
            positional.append(arg)
        i += 1

    has_v1 = target_event_id is not None or target_event_version_raw is not None
    has_fp = target_fingerprint is not None
    if has_v1 and has_fp:
        raise SystemExit("Cannot combine --event-id/--event-version with --blocker-fingerprint")
    target_v1: tuple[str, int] | None = None
    if has_v1:
        if not target_event_id or target_event_version_raw is None:
            raise SystemExit("Both --event-id and --event-version are required when targeting a v1 blocker")
        try:
            target_version = int(target_event_version_raw)
        except ValueError as exc:
            raise SystemExit("--event-version must be a positive integer") from exc
        if target_version <= 0:
            raise SystemExit("--event-version must be a positive integer")
        target_v1 = (target_event_id, target_version)
    elif has_fp and not target_fingerprint:
        raise SystemExit("--blocker-fingerprint must be non-empty")
    return positional, target_v1, target_fingerprint


def command_approve_continuation(state: dict[str, Any], args: list[str]) -> None:
    """Issue the only approval that can release a review-churn task.

    Usage: approve_continuation <task-id> <reason> <expires-at> [nonce]
           [--event-id=<id> --event-version=<int> | --blocker-fingerprint=<hex>]

    The caller must be the declared Human/Ops actor.  A nonce is generated when
    omitted, but it is always persisted and consumed exactly once by the
    Supervisor; it is never a capability inferred from task prose or status.
    """
    positional, target_v1, target_fingerprint = _parse_continuation_target_flags(args)
    if len(positional) < 3 or len(positional) > 4:
        raise SystemExit(
            "Usage: approve_continuation <task-id> <reason> <expires-at> [nonce] "
            "[--event-id=<id> --event-version=<int> | --blocker-fingerprint=<hex>]"
        )
    actor = current_actor_validated()
    if actor != "Human/Ops":
        raise SystemExit("Only Human/Ops can issue a continuation approval")

    task_id, reason, expires_value = positional[:3]
    task = get_task(state, task_id)
    if task is None:
        raise SystemExit(f"Unknown task: {task_id}")
    if str(task.get("status") or "").strip().lower() != "blocked":
        raise SystemExit(
            f"Cannot issue continuation approval for {task_id}: task is not blocked. No approval was recorded."
        )
    if str(task.get("waiting_for") or "").strip().casefold() not in {"human/ops", "human", "ops"}:
        raise SystemExit(
            f"Cannot issue continuation approval for {task_id}: task is not waiting for Human/Ops. No approval was recorded."
        )
    explicit_nonce = str(positional[3]).strip() if len(positional) == 4 else ""
    if explicit_nonce and not _continuation_approval_nonce_is_valid(explicit_nonce):
        raise SystemExit("Continuation approval nonce is missing or malformed")
    if explicit_nonce and _continuation_approval_nonce_in_use(state, explicit_nonce):
        raise SystemExit("Continuation approval nonce has already been used; choose a new nonce")
    gate_error = continuation_approval_gate_error(task, state=state)
    if gate_error:
        raise SystemExit(
            f"Cannot issue continuation approval for {task_id}: {gate_error}. No approval was recorded."
        )
    task_event_version, version_error = _continuation_task_event_version(task)
    if version_error:
        raise SystemExit(
            f"Cannot issue continuation approval for {task_id}: {version_error}. No approval was recorded."
        )

    reason = str(reason or "").strip()
    if not reason or len(reason) > CONTINUATION_APPROVAL_MAX_REASON_LENGTH:
        raise SystemExit(
            f"Continuation approval reason must be 1-{CONTINUATION_APPROVAL_MAX_REASON_LENGTH} characters"
        )
    expires_at = parse_timestamp(expires_value)
    now = datetime.now(UTC)
    if expires_at is None or expires_at.astimezone(UTC) <= now:
        raise SystemExit(
            "Continuation approval expires-at must be a future timezone-aware timestamp"
        )

    open_human_blockers = [
        blocker
        for blocker in (state.get("blockers") or [])
        if isinstance(blocker, dict)
        and str(blocker.get("task_id") or "").strip() == task_id
        and str(blocker.get("status") or "").strip().lower() != "resolved"
        and str(blocker.get("waiting_for") or "").strip().casefold() in {"human/ops", "human", "ops"}
    ]
    eligible_open = [
        blocker
        for blocker in open_human_blockers
        if _is_continuation_eligible_blocker(task_id, blocker)
    ]
    unverified_open = [
        blocker for blocker in open_human_blockers if blocker not in eligible_open
    ]
    selected_blocker: dict[str, Any] | None = None
    if target_v1 is not None:
        target_event_id, target_version = target_v1
        if target_version > task_event_version:
            raise SystemExit(
                f"Cannot issue continuation approval for {task_id}: target blocker event_version v{target_version} exceeds task_event_version v{task_event_version}. No approval was recorded."
            )
        matches = [
            blocker
            for blocker in eligible_open
            if blocker.get("event_schema_version") == 1
            and str(blocker.get("event_id") or "").strip() == target_event_id
            and blocker.get("event_version") == target_version
        ]
        if len(matches) != 1:
            raise SystemExit(
                f"Cannot issue continuation approval for {task_id}: target blocker {target_event_id}:v{target_version} must match exactly one open verifiable review_churn Human/Ops blocker; escalate ambiguous or independent waits to Supervisor. No approval was recorded."
            )
        selected_blocker = matches[0]
        covered_blocker_refs = [_blocker_identity_ref(task_id, selected_blocker)]
    elif target_fingerprint is not None:
        matches = [
            blocker
            for blocker in eligible_open
            if _blocker_identity_ref(task_id, blocker).get("legacy_blocker_fingerprint") == target_fingerprint
        ]
        if len(matches) != 1:
            raise SystemExit(
                f"Cannot issue continuation approval for {task_id}: target blocker fingerprint must match exactly one open verifiable review_churn Human/Ops blocker; escalate ambiguous or independent waits to Supervisor. No approval was recorded."
            )
        selected_blocker = matches[0]
        covered_blocker_refs = [_blocker_identity_ref(task_id, selected_blocker)]
    elif len(eligible_open) == 0:
        if unverified_open:
            raise SystemExit(
                f"Cannot issue continuation approval for {task_id}: {len(unverified_open)} open Human/Ops blocker(s) lack verifiable review_churn event linkage; escalate to Supervisor. No approval was recorded."
            )
        covered_blocker_refs = []
    elif len(eligible_open) == 1:
        selected_blocker = eligible_open[0]
        sole_ref = _blocker_identity_ref(task_id, selected_blocker)
        if (
            sole_ref.get("event_schema_version") == 1
            and sole_ref["event_version"] > task_event_version
        ):
            raise SystemExit(
                f"Cannot issue continuation approval for {task_id}: open blocker event_version v{sole_ref['event_version']} exceeds task_event_version v{task_event_version}. No approval was recorded."
            )
        covered_blocker_refs = [sole_ref]
    else:
        raise SystemExit(
            f"Cannot issue continuation approval for {task_id}: {len(eligible_open)} open Human/Ops blockers exist; specify --event-id and --event-version (or --blocker-fingerprint) to bind a single blocker, or escalate to Supervisor"
        )

    existing = task.get("human_continuation_approval")
    retire_existing_kind: str | None = None
    if isinstance(existing, dict):
        existing_status = str(existing.get("status") or "").strip().lower()
        if existing_status in {"consumed", "expired", "rejected"}:
            retire_existing_kind = "terminal"
        elif continuation_approval_is_expired(existing, now=now):
            retire_existing_kind = "expired"
        elif continuation_approval_is_version_superseded(task, existing, now=now):
            retire_existing_kind = "version_superseded"
        else:
            raise SystemExit(
                f"Task {task_id} already has an active continuation approval; consume or expire it before issuing another"
            )

    active_wait, wait_error = _resolve_active_review_churn_wait(task, state=state)
    if active_wait is None:
        raise SystemExit(
            f"Cannot issue continuation approval for {task_id}: {wait_error}. No approval was recorded."
        )
    has_bound_blocker = bool(covered_blocker_refs)
    covered_reopen_refs = _continuation_provable_reopen_refs(
        task,
        task_id,
        task_event_version=task_event_version,
        wait_bound=active_wait,
        bound_blocker=selected_blocker,
        has_bound_blocker_ref=has_bound_blocker,
    )
    if active_wait.mode == "no_alt" and not has_bound_blocker and not covered_reopen_refs:
        raise SystemExit(
            f"Cannot issue continuation approval for {task_id}: candidate-exhaustion wait lacks "
            "verifiable same-round v1 review_reopen_history evidence (cannot infer from prose or bare count). "
            "No approval was recorded."
        )

    nonce = str(positional[3]).strip() if len(positional) == 4 else ""
    if nonce and not _continuation_approval_nonce_is_valid(nonce):
        raise SystemExit("Continuation approval nonce is missing or malformed")
    if not nonce:
        for _ in range(5):
            candidate = secrets.token_urlsafe(24)
            if not _continuation_approval_nonce_in_use(state, candidate):
                nonce = candidate
                break
        if not nonce:
            raise SystemExit("Unable to allocate a unique continuation approval nonce")
    elif _continuation_approval_nonce_in_use(state, nonce):
        raise SystemExit("Continuation approval nonce has already been used; choose a new nonce")

    timestamp = iso_now()
    if retire_existing_kind == "terminal" and isinstance(existing, dict):
        history = task.get("human_continuation_approval_history")
        history = list(history) if isinstance(history, list) else []
        history.append(dict(existing))
        task["human_continuation_approval_history"] = history
        task.pop("human_continuation_approval", None)
    elif retire_existing_kind == "expired":
        expired_existing = retire_expired_continuation_approval(task, now=timestamp)
        append_log(
            {
                "ts": timestamp,
                "agent": actor,
                "type": "human_continuation_approval_expired",
                "task_id": task_id,
                "approval_id": expired_existing.get("approval_id"),
                "task_scope": expired_existing.get("task_scope"),
                "reason": expired_existing.get("reason"),
                "issued_by": expired_existing.get("issued_by"),
                "issued_at": expired_existing.get("issued_at"),
                "expires_at": expired_existing.get("expires_at"),
                "nonce": expired_existing.get("nonce"),
                **(
                    {"task_event_version": expired_existing["task_event_version"]}
                    if "task_event_version" in expired_existing
                    else {}
                ),
                "expired_at": timestamp,
            }
        )
    elif retire_existing_kind == "version_superseded" and isinstance(existing, dict):
        rejection_reason = (
            continuation_approval_validation_error(task, existing, now=now, state=state)
            or "approval task_event_version does not match the task"
        )
        rejected_existing = retire_superseded_continuation_approval(
            task,
            now=timestamp,
            reason=rejection_reason,
            rejected_by=actor,
            superseded_by_task_event_version=task_event_version,
        )
        append_log(
            {
                "ts": timestamp,
                "agent": actor,
                "type": "human_continuation_approval_rejected",
                "task_id": task_id,
                "approval_id": rejected_existing.get("approval_id"),
                "task_scope": rejected_existing.get("task_scope"),
                "reason": rejection_reason,
                "issued_by": rejected_existing.get("issued_by"),
                "issued_at": rejected_existing.get("issued_at"),
                "expires_at": rejected_existing.get("expires_at"),
                "nonce": rejected_existing.get("nonce"),
                **(
                    {"task_event_version": rejected_existing["task_event_version"]}
                    if "task_event_version" in rejected_existing
                    else {}
                ),
                "rejected_at": timestamp,
                "rejected_by": actor,
                "superseded_by_task_event_version": task_event_version,
            }
        )
    approval = {
        "approval_id": uuid.uuid4().hex,
        "approval_type": "human_ops_continuation",
        "blocker_authority_digest": blocker_authority_digest(task),
        "blocker_provenance_id": (task.get("blocker_provenance") or {}).get("record_id"),
        "status": "issued",
        "task_id": task_id,
        "task_scope": task_id,
        "scope": {"task_id": task_id},
        "reason": reason,
        "issued_by": actor,
        "issued_at": timestamp,
        "expires_at": expires_at.astimezone(UTC).replace(microsecond=0).isoformat().replace("+00:00", "Z"),
        "nonce": nonce,
        "review_reopen_count": _continuation_nonnegative_int(task.get("review_reopen_count")),
        "review_churn_escalated_at_count": _continuation_nonnegative_int(
            task.get("review_churn_escalated_at_count")
        ),
        **(
            {
                "review_churn_reassigned_at_count": active_wait.no_alt_count,
                "review_churn_last_reassigned_at": active_wait.no_alt_at,
                "review_churn_previous_owner": active_wait.no_alt_owner,
            }
            if active_wait.mode == "no_alt"
            else {}
        ),
        "task_event_version": task_event_version,
        "covered_blocker_refs": covered_blocker_refs,
        "covered_reopen_refs": covered_reopen_refs,
        "consumed_at": None,
        "consumed_by": None,
        "consumption_reason": None,
    }
    state.setdefault("human_continuation_approval_nonce_registry", {})[nonce] = {
        "task_id": task_id,
        "approval_id": approval["approval_id"],
        "issued_at": timestamp,
    }
    task["human_continuation_approval"] = approval
    append_log(
        {
            "ts": timestamp,
            "agent": actor,
            "type": "human_continuation_approval_issued",
            "blocker_authority_digest": approval["blocker_authority_digest"],
            "blocker_provenance_id": approval["blocker_provenance_id"],
            "task_event_version": task_event_version,
            "task_id": task_id,
            "approval_id": approval["approval_id"],
            "task_scope": task_id,
            "reason": reason,
            "issued_by": actor,
            "issued_at": timestamp,
            "expires_at": approval["expires_at"],
            "nonce": nonce,
        }
    )
    print(json.dumps(approval, ensure_ascii=False))


def _settle_orchestrator_decision_wait(
    state: dict[str, Any],
    task: dict[str, Any],
    *,
    event: dict[str, Any],
    timestamp: str,
    actor: str,
    bound_ref: tuple[str, str, int] | None = None,
) -> bool:
    """Settle only the exact Orchestrator decision event addressed by a native note.

    Preserves unrelated blockers, pending non-Orchestrator handoffs (including
    normal reviewer / owner finalize handoffs), review_submission, approved_head,
    owner, reviewer, branch, and artifacts. Never changes review/review_approved
    status; transitions blocked -> in_progress only when zero obligations and
    zero other undecided events remain.
    """
    if actor != "Orchestrator":
        return False
    if bound_ref is None:
        return False
    task_id = str(task.get("id") or "").strip()
    decision_event = task.get("review_churn_decision_event")
    decision_ref = _normalized_task_event_ref(task_id, decision_event)
    if decision_ref != bound_ref:
        # An owner may hand a decision to Orchestrator using the native blocker
        # command, without a scheduler-generated review-churn envelope. Its
        # exact version is the authority; never adopt a bare task wait or a
        # different event's obligation while deciding a new note.
        native_blockers = [
            blocker for blocker in _dict_entries(state.get("blockers"))
            if _record_matches_task_event_ref(blocker, bound_ref)
            and str(blocker.get("status") or "").lower() != "resolved"
            and canonical_agent_name(blocker.get("waiting_for")) == "Orchestrator"
            and not str(blocker.get("kind") or "").strip()
            and not task_unresolved_human_or_independent_gate_reason(blocker)
        ]
        if len(native_blockers) == 1 and bound_ref[2] > 0:
            source = native_blockers[0]
            decision_event = build_orchestrator_decision_event(
                task, TaskDecisionEvent("blocker", bound_ref[1], bound_ref[2],
                                        str(source.get("created_at") or ""),
                                        str(source.get("owner") or ""), str(source.get("message") or "")),
                at=timestamp, wait_origin="native_blocker",
            )
            task["review_churn_decision_event"] = decision_event
            decision_ref = bound_ref
    if not isinstance(decision_event, dict) or decision_ref is None:
        return False

    was_waiting_orch = canonical_agent_name(task.get("waiting_for")) == "Orchestrator"
    already_settled = bool(decision_event.get("settled_by_event_id"))

    if not already_settled:
        if bound_ref != decision_ref:
            return False
        matching_blockers = [
            blocker
            for blocker in (state.get("blockers") or [])
            if isinstance(blocker, dict)
            and str(blocker.get("task_id") or "").strip() == task_id
            and str(blocker.get("status") or "").strip().lower() != "resolved"
            and canonical_agent_name(blocker.get("waiting_for")) == "Orchestrator"
            and not str(blocker.get("kind") or "").strip()
            and not task_unresolved_human_or_independent_gate_reason(blocker)
            and _record_matches_task_event_ref(blocker, decision_ref)
        ]
        matching_handoffs = [
            handoff
            for handoff in (state.get("handoffs") or [])
            if isinstance(handoff, dict)
            and str(handoff.get("task_id") or "").strip() == task_id
            and str(handoff.get("status") or "").strip().lower()
            not in {"done", HANDOFF_SUPERSEDED}
            and canonical_agent_name(handoff.get("to")) == "Orchestrator"
            and _record_matches_task_event_ref(handoff, decision_ref)
        ]
        if not (matching_blockers or matching_handoffs):
            return False

        resolution_ref = f"orchestrator_decision_note:{event['event_id']}:v{event['event_version']}"
        for blocker in matching_blockers:
            blocker["status"] = "resolved"
            blocker["resolved_at"] = timestamp
            blocker["resolved_by"] = actor
            blocker["resolution_ref"] = resolution_ref
        for handoff in matching_handoffs:
            handoff["status"] = "done"
            handoff["resolved_at"] = timestamp
            handoff["resolved_by"] = actor
            handoff["resolution_ref"] = resolution_ref

        decision_event["settled_at"] = timestamp
        decision_event["settled_by"] = actor
        decision_event["settled_by_event_id"] = event["event_id"]
        decision_event["settled_by_event_version"] = event["event_version"]
    else:
        if not was_waiting_orch or canonical_agent_name(decision_event.get("settled_by")) != "Orchestrator":
            return False
        if "wait_retained_for_undecided" in decision_event:
            if decision_event.get("wait_retained_for_undecided") is not True:
                return False
        else:
            # Pre-fix settled record without explicit ownership flag: allow
            # release only for an event that was already queued before the
            # prior settlement and was not previously decided by Orchestrator.
            settled_ver = decision_event.get("settled_by_event_version")
            if (
                bound_ref == decision_ref
                or bound_ref[2] <= 0
                or type(settled_ver) is not int
                or not (0 < bound_ref[2] < settled_ver)
            ):
                return False
            for entry in task.get("note_history") or []:
                if not isinstance(entry, dict):
                    continue
                if canonical_agent_name(entry.get("agent")) != "Orchestrator":
                    continue
                entry_ver = entry.get("event_version")
                if (
                    entry.get("event_schema_version") == 1
                    and type(entry_ver) is int
                    and 0 < entry_ver <= settled_ver
                    and "decided_event" in entry
                    and _normalized_task_event_ref(task_id, entry.get("decided_event")) == bound_ref
                ):
                    return False

    remaining_open_blockers = [
        blocker
        for blocker in (state.get("blockers") or [])
        if isinstance(blocker, dict)
        and str(blocker.get("task_id") or "").strip() == task_id
        and str(blocker.get("status") or "").strip().lower() != "resolved"
    ]
    remaining_orch_blocker = any(
        canonical_agent_name(blocker.get("waiting_for")) == "Orchestrator"
        for blocker in remaining_open_blockers
    )
    designated_review_handoffs = _designated_reviewer_submission_handoffs(
        task, state, acting_reviewer=canonical_agent_name(task.get("reviewer"))
    )
    remaining_non_worker_handoffs = [
        handoff
        for handoff in (state.get("handoffs") or [])
        if isinstance(handoff, dict)
        and str(handoff.get("task_id") or "").strip() == task_id
        and str(handoff.get("status") or "").strip().lower()
        not in {"done", HANDOFF_SUPERSEDED}
        and canonical_agent_name(handoff.get("to")) in NON_WORKER_ACTORS
        and handoff not in designated_review_handoffs
    ]
    remaining_orch_handoff = any(
        canonical_agent_name(handoff.get("to")) == "Orchestrator"
        for handoff in remaining_non_worker_handoffs
    )
    if already_settled and (remaining_orch_blocker or remaining_orch_handoff):
        return False

    has_static_gate = bool(task_unresolved_human_or_independent_gate_reason(task))
    has_continuation = task.get("human_continuation_approval") is not None
    undecided_v1, has_undecided_legacy = _task_undecided_events(state, task, task_id)
    has_other_undecided = bool(undecided_v1) or has_undecided_legacy

    if was_waiting_orch and not remaining_orch_blocker and not remaining_orch_handoff:
        if has_other_undecided:
            task["waiting_for"] = "Orchestrator"
            decision_event["wait_retained_for_undecided"] = True
        else:
            decision_event["wait_retained_for_undecided"] = False
            if already_settled:
                decision_event["wait_released_at"] = timestamp
                decision_event["wait_released_by_event_id"] = event["event_id"]
                decision_event["wait_released_by_event_version"] = event["event_version"]
            if remaining_open_blockers and str(remaining_open_blockers[-1].get("waiting_for") or "").strip():
                task["waiting_for"] = str(remaining_open_blockers[-1]["waiting_for"]).strip()
            elif remaining_non_worker_handoffs and str(remaining_non_worker_handoffs[-1].get("to") or "").strip():
                task["waiting_for"] = str(remaining_non_worker_handoffs[-1]["to"]).strip()
            else:
                task.pop("waiting_for", None)
    elif not already_settled:
        decision_event["wait_retained_for_undecided"] = False

    if str(task.get("status") or "").strip().lower() == "blocked" and was_waiting_orch:
        if (
            not remaining_open_blockers
            and not remaining_non_worker_handoffs
            and not has_static_gate
            and not has_continuation
            and not has_other_undecided
            and not task.get("waiting_for")
        ):
            task["status"] = "in_progress"
    return True


def _parse_note_decision_binding_flags(
    task_id: str,
    task: dict[str, Any],
    state: dict[str, Any],
    flag_args: list[str],
    actor: str,
) -> tuple[str, str, int] | None:
    if not flag_args:
        return None
    if actor != "Orchestrator":
        raise SystemExit("Only Orchestrator can bind a note decision to an event")

    event_id: str | None = None
    event_version_raw: str | None = None
    legacy_event_id: str | None = None
    i = 0
    while i < len(flag_args):
        arg = flag_args[i]
        if arg.startswith("--event-id="):
            if event_id is not None:
                raise SystemExit("Duplicate --event-id flag")
            event_id = arg.split("=", 1)[1].strip()
        elif arg == "--event-id" and i + 1 < len(flag_args):
            if event_id is not None:
                raise SystemExit("Duplicate --event-id flag")
            event_id = flag_args[i + 1].strip()
            i += 1
        elif arg.startswith("--event-version="):
            if event_version_raw is not None:
                raise SystemExit("Duplicate --event-version flag")
            event_version_raw = arg.split("=", 1)[1].strip()
        elif arg == "--event-version" and i + 1 < len(flag_args):
            if event_version_raw is not None:
                raise SystemExit("Duplicate --event-version flag")
            event_version_raw = flag_args[i + 1].strip()
            i += 1
        elif arg.startswith("--legacy-event-id="):
            if legacy_event_id is not None:
                raise SystemExit("Duplicate --legacy-event-id flag")
            legacy_event_id = arg.split("=", 1)[1].strip()
        elif arg == "--legacy-event-id" and i + 1 < len(flag_args):
            if legacy_event_id is not None:
                raise SystemExit("Duplicate --legacy-event-id flag")
            legacy_event_id = flag_args[i + 1].strip()
            i += 1
        else:
            raise SystemExit(
                "Usage: note <task-id> <message> [--event-id=<id> --event-version=<int> | --legacy-event-id=<legacy:...> | --blocker-provenance=<JSON>]"
            )
        i += 1

    has_v1 = event_id is not None or event_version_raw is not None
    has_legacy = legacy_event_id is not None
    if has_v1 and has_legacy:
        raise SystemExit("Cannot combine --event-id/--event-version with --legacy-event-id")

    if has_v1:
        if not event_id or event_version_raw is None:
            raise SystemExit("Both --event-id and --event-version are required when binding a v1 event")
        try:
            event_version = int(event_version_raw)
        except ValueError as exc:
            raise SystemExit("--event-version must be a positive integer") from exc
        if event_version <= 0:
            raise SystemExit("--event-version must be a positive integer")
        current_ver = task.get("task_event_version", 0)
        if type(current_ver) is not int or current_ver < 0 or event_version > current_ver:
            raise SystemExit(
                f"Event version v{event_version} exceeds task_event_version for {task_id}"
            )
        explicit_ref = (task_id, event_id, event_version)
    else:
        assert legacy_event_id is not None
        if not legacy_event_id.startswith("legacy:") or len(legacy_event_id) <= len("legacy:"):
            raise SystemExit("--legacy-event-id must start with 'legacy:' and include a non-empty identifier")
        explicit_ref = (task_id, legacy_event_id, 0)

    if explicit_ref not in _task_known_event_refs(state, task, task_id):
        raise SystemExit(f"Unknown event reference for {task_id}; refusing to record unbound decision")
    return explicit_ref


def command_verify_automated(state: dict[str, Any], args: list[str]) -> None:
    """Record Tier 0/1 automated verification evidence and clear non-production human gates.

    Usage: verify_automated <task-id> <tier:tier0|tier1> <evidence_ref> <summary...>
    """
    if len(args) < 4:
        raise SystemExit(
            "Usage: verify_automated <task-id> <tier:tier0|tier1> <evidence_ref> <summary...>"
        )
    actor = current_actor_validated()
    if actor in NON_WORKER_ACTORS:
        raise SystemExit(
            f"{actor} cannot record automated verification; use a worker actor identity"
        )
    task_id = args[0]
    tier = str(args[1] or "").strip().lower()
    evidence_ref = str(args[2] or "").strip()
    summary = " ".join(str(part).strip() for part in args[3:] if str(part).strip())
    if tier not in NON_PRODUCTION_ACCEPTANCE_TIERS:
        raise SystemExit(
            f"Unsupported automated verification tier '{tier}': only tier0 or tier1 may be cleared automatically"
        )
    if not evidence_ref:
        raise SystemExit("Automated verification requires a non-empty evidence_ref")
    if not summary:
        raise SystemExit("Automated verification requires a non-empty summary")

    task = get_task(state, task_id)
    if task is None:
        raise SystemExit(f"Unknown task: {task_id}")
    for hard_gate_field in NON_WAIVABLE_HARD_GATES:
        if task.get(hard_gate_field):
            raise SystemExit(
                f"Cannot record automated verification for {task_id}: "
                f"task carries non-waivable {hard_gate_field}"
            )

    timestamp = iso_now()
    record = {
        "status": "passed",
        "tier": tier,
        "evidence_ref": evidence_ref,
        "summary": summary,
        "verified_by": actor,
        "verified_at": timestamp,
    }
    task["acceptance_tier"] = tier
    task["automated_verification"] = record
    if str(task.get("waiting_for") or "").strip().casefold() == "human/ops":
        task.pop("waiting_for", None)
        if task.get("status") == "blocked":
            task["status"] = "in_progress"
    if str(task.get("gate_status") or "").strip().casefold().startswith("pending_human"):
        task["gate_status"] = f"automated_verified_{tier}"
    task["last_update"] = timestamp
    task["next"] = summary
    append_log(
        task_command_event(
            task,
            timestamp=timestamp,
            actor=actor,
            kind="automated_verification",
            message=summary,
            acceptance_tier=tier,
            evidence_ref=evidence_ref,
        )
    )


def command_note(state: dict[str, Any], args: list[str]) -> None:
    if len(args) < 2:
        raise SystemExit("Usage: note <task-id> <message>")
    task_id, message = args[0], args[1]
    actor = current_actor_validated()
    task = get_task(state, task_id)
    if task is None:
        raise SystemExit(f"Unknown task: {task_id}")
    timestamp = iso_now()
    extra_args = args[2:]
    if extra_args and any(arg.startswith("--blocker-provenance=") for arg in extra_args):
        if len(extra_args) != 1 or not extra_args[0].startswith("--blocker-provenance="):
            raise SystemExit("Usage: note <task-id> <message> [--blocker-provenance=<JSON>]")
        if actor != "Human/Ops":
            raise SystemExit("Only Human/Ops can adjudicate blocker provenance")
        if (task.get("status") != "blocked"
                or str(task.get("waiting_for") or "").casefold() not in {"human/ops", "human", "ops"}
                or not _review_churn_escalation_is_active(task, state=state)[0]):
            raise SystemExit("Blocker provenance requires explicit review-churn Human/Ops escalation")
        if not message.strip():
            raise SystemExit("Blocker provenance requires an audit message")
        try:
            payload = json.loads(extra_args[0].split("=", 1)[1])
        except (ValueError, TypeError) as exc:
            raise SystemExit(f"Invalid blocker provenance JSON: {exc}") from exc
        if not isinstance(payload, dict) or set(payload) != {"context_sha256", "expires_at", "fields"}:
            raise SystemExit("Blocker provenance requires context_sha256, expires_at and fields")
        record = dict(payload, issued_by=actor, issued_at=timestamp,
                      record_id=uuid.uuid4().hex, message=message)
        candidate = dict(task, blocker_provenance=record)
        error = blocker_provenance_error(candidate)
        if error:
            raise SystemExit(error)
        if "blocker_provenance" in task:
            task.setdefault("blocker_provenance_history", []).append(task["blocker_provenance"])
        task["blocker_provenance"] = record
        task["last_update"] = timestamp
        # Do not rewrite blocker prose, status, roles, counters or approvals.
        append_log(task_command_event(task, timestamp=timestamp, actor=actor,
                    kind="blocker_provenance_recorded", message=message, provenance=record))
        return

    explicit_ref = _parse_note_decision_binding_flags(task_id, task, state, extra_args, actor)
    bound_ref: tuple[str, str, int] | None = explicit_ref if actor == "Orchestrator" else None

    history = task.setdefault("note_history", [])
    if not isinstance(history, list):
        raise SystemExit("Invalid note_history; refusing to overwrite event evidence")
    event_details: dict[str, Any] = {}
    if bound_ref is not None:
        event_details["decided_event"] = _event_ref_to_dict(bound_ref)
    event = task_command_event(
        task, timestamp=timestamp, actor=actor, kind="note", message=message, **event_details
    )
    history.append(deepcopy(event))
    task["last_update"] = timestamp
    task["next"] = message
    if bound_ref is not None:
        _settle_orchestrator_decision_wait(
            state, task, event=event, timestamp=timestamp, actor=actor, bound_ref=bound_ref
        )
    append_log(event)


def command_reopen(state: dict[str, Any], args: list[str]) -> None:
    if len(args) < 2:
        raise SystemExit(
            "Usage: reopen <task-id> <message> [--reason=<reason>]\n"
            "  --reason=review_finding          reviewer found a real defect (counts towards review churn)\n"
            "  --reason=stale_review_sha        review pinned to a superseded head (control-plane recovery)\n"
            "  --reason=worktree_lease_mismatch worktree/lease conflict (control-plane recovery)\n"
            "  --reason=control_plane_recovery  other orchestrator-side repair (control-plane recovery)\n"
            "Without --reason the reopen is classified from the actor's role and a reviewer\n"
            "reopen counts as churn; the message text is never used to infer the reason."
        )
    task_id, message = args[0], args[1]
    raw_reason: str | None = None
    i = 2
    while i < len(args):
        arg = args[i]
        if arg.startswith("--reason="):
            raw_reason = arg.split("=", 1)[1].strip()
        elif arg == "--reason" and i + 1 < len(args):
            raw_reason = args[i + 1].strip()
            i += 1
        elif not arg.startswith("--") and raw_reason is None:
            raw_reason = arg.strip()
        i += 1

    actor = current_actor_validated()
    task = get_task(state, task_id)
    if task is None:
        if archived_task_snapshot(task_id):
            raise SystemExit(
                f"Task {task_id} is archived and cannot be reopened in place. Create a new follow-up task that references {task_id}."
            )
        raise SystemExit(f"Unknown task: {task_id}")
    owner = canonical_agent_name(task.get("owner"))
    reviewer = canonical_agent_name(task.get("reviewer"))
    if actor not in {owner, reviewer}:
        raise SystemExit(f"Only the owner ({owner}) or reviewer ({reviewer}) can reopen {task_id}")

    reason, category, is_churn = classify_reopen_reason(
        raw_reason=raw_reason,
        actor=actor,
        owner=owner,
        reviewer=reviewer,
        message=message,
    )
    obligation_reason = task_unresolved_board_obligation_reason(
        task,
        state=state,
        ignore_designated_review_handoff_for=(actor if actor == reviewer else None),
    )
    if obligation_reason:
        raise SystemExit(
            f"Cannot reopen {task_id}: unresolved obligation ({obligation_reason}). "
            "Resolve the obligation via its authorized actor before reopening."
        )
    designated_review_handoffs = (
        _designated_reviewer_submission_handoffs(task, state, acting_reviewer=actor)
        if actor == reviewer
        else []
    )
    clear_historical_waiting_for = waiting_for_is_historical_resolved_pointer(
        task,
        state,
        ignore_designated_review_handoff_for=(actor if actor == reviewer else None),
    )

    timestamp = iso_now()
    task["status"] = "in_progress"
    if clear_historical_waiting_for:
        task.pop("waiting_for", None)
    task["last_update"] = timestamp
    task["next"] = message
    task.pop("approved_head", None)
    task.pop("pre_review", None)
    task.pop("merge_route", None)
    task["last_reopened_by"] = actor
    task["last_reopened_reason"] = reason
    task["last_reopen_category"] = category
    task["last_reopened_at"] = timestamp
    settle_transition_worker_handoffs(
        state, task_id, participants={owner, reviewer}, timestamp=timestamp
    )
    for handoff in designated_review_handoffs:
        handoff["status"] = "done"
        handoff["resolved_at"] = timestamp

    event = task_command_event(
        task, timestamp=timestamp, actor=actor, kind="reopen", message=message,
        reason=reason, category=category, review_churn=is_churn,
    )
    event_ref = {key: event[key] for key in ("event_schema_version", "event_id", "event_version")}
    if actor == reviewer and owner and owner != reviewer:
        try:
            current_reopen_count = max(0, int(task.get("review_reopen_count", 0) or 0))
        except (TypeError, ValueError):
            current_reopen_count = 0

        if is_churn:
            review_reopen_count = current_reopen_count + 1
            task["review_reopen_count"] = review_reopen_count
            task["last_review_reopen_at"] = timestamp
        else:
            review_reopen_count = current_reopen_count
            task["review_reopen_count"] = current_reopen_count

        raw_history = task.get("review_reopen_history", [])
        if not isinstance(raw_history, list):
            raise SystemExit("Invalid review_reopen_history; refusing to overwrite event evidence")
        review_reopen_history = list(raw_history)
        review_reopen_history.append(
            {
                **event_ref,
                "count": review_reopen_count,
                "at": timestamp,
                "by": reviewer,
                "owner": owner,
                "message": message,
                "reason": reason,
                "category": category,
                "is_churn": is_churn,
            }
        )
        task["review_reopen_history"] = review_reopen_history
        state.setdefault("handoffs", []).append(
            {
                **event_ref,
                "task_id": task_id,
                "from": reviewer,
                "to": owner,
                "message": message,
                "status": "pending",
                "created_at": timestamp,
            }
        )
    event["review_reopen_count"] = task.get("review_reopen_count", 0)
    append_log(event)


def review_submission_source_evidence(identity: Any) -> dict[str, Any]:
    """The source-author provenance a review submission carries.

    Bound to the exact validated range: the resolved base and head commits and
    every distinct `LLM-Agent` of its non-merge commits, exactly as written.
    `submitted_by` is recorded separately by the caller, because the account
    that finalizes -- often only merging a base into someone else's commits --
    is not thereby an author of them.
    """
    return {
        "source_base": identity.base_sha,
        "source_head": identity.head_sha,
        "source_authors": list(identity.source_agents),
    }


def declared_owned_scope_admission_error(task: dict[str, Any], repository_root: Path, identity: Any) -> str | None:
    """Refuse a submitted range whose net change leaves the task's declared scope.

    The trusted scope is the task's own canonical ``owned_paths`` -- never the
    PR body, a worker ``--scope`` or caller-chosen metadata -- and the range is
    the one ``identity`` already validated. Its net paths are the tree diff
    from that base's merge-base with the exact head, so neither a base advance
    nor a merged-in base counts as task work, while a corrective commit that
    restores the scope admits a range still holding the offending ancestor.

    Only an already-declared nonempty list is enforced. A legacy task with a
    missing, empty or non-list ``owned_paths`` keeps its preexisting admission:
    no policy or owner fallback is invented for it here.
    """
    from check_commit_scope import files_outside_scope, net_changed_files, validate_scope

    declared = task.get("owned_paths")
    if not isinstance(declared, list) or not declared:
        return None
    if not all(isinstance(entry, str) for entry in declared):
        return "declared owned_paths must be a list of literal repo-relative path strings"
    problems = validate_scope(declared)
    if problems:
        return "declared owned_paths is not a usable literal scope: " + "; ".join(problems)
    base_sha = str(getattr(identity, "base_sha", "") or "").strip()
    head_sha = str(getattr(identity, "head_sha", "") or "").strip()
    if not base_sha or not head_sha:
        return "the validated range has no immutable base and head to check owned_paths against"
    merge_base = run_git_command(["merge-base", base_sha, head_sha], cwd=repository_root, required=False)
    if not re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", merge_base):
        return f"the merge-base of {base_sha[:12]} and {head_sha[:12]} cannot be resolved"
    try:
        changed = net_changed_files(merge_base, head_sha, cwd=str(repository_root))
    except (subprocess.CalledProcessError, OSError) as exc:
        return f"net changed paths of {merge_base[:12]}..{head_sha[:12]} cannot be read ({exc})"
    leaks = files_outside_scope(changed, declared)
    if leaks:
        return (
            f"{len(leaks)} net changed path(s) of {merge_base[:12]}..{head_sha[:12]} fall outside the "
            "declared owned_paths: " + ", ".join(repr(path) for path in leaks)
        )
    return None


def review_source_independence_block_reason(
    task: dict[str, Any],
    reviewer: str | None,
    head: str,
) -> str | None:
    """Judge a reviewer signature on `head` by the one `dispatch_policy` rule.

    That rule re-reads the submitted range's authors from Git rather than from
    the board's record, exactly as every dispatch path does, so the approval
    cannot admit a reviewer the queue would refuse -- nor the queue one the
    approval would.
    """
    from dispatch_policy import review_source_block_reason

    return review_source_block_reason(merged_orchestrator_config(), task, reviewer, head=head)


def review_submission_for_task(
    task: dict[str, Any],
    pr_number: str,
    *,
    actor: str | None = None,
) -> dict[str, Any]:
    """Inspect and validate a GitHub PR as atomic evidence for review submission.

    Reviewers run with an immutable checked-out commit, and never gather PR
    evidence on their own. The reviewer must be looking at a remotely published
    task branch or a verified merged PR which carries its exact immutable SHA into the
    configured integration branch. Keeping this check here makes the status
    transition atomic: a worker cannot first label work ``review`` and only
    later discover that its branch was never pushed.

    Supports:
    1. Active OPEN task PRs (standard flow): validates remote branch exists on origin,
       matches exact branch and base, non-draft, and delivery identity passes.
    2. Merged task PRs (exact-head recovery flow): validates PR was MERGED into the
       configured base branch, immutable source SHA and merge commit are valid git
       objects with verifiable ancestry in target history, and all required CI checks
       concluded with terminal SUCCESS.
    """

    task_id = str(task.get("id") or "").strip()
    if not task_id or not pr_number.isdigit():
        raise SystemExit("Review submission requires a task id and numeric PR number")

    task_status_lower = str(task.get("status") or "").strip().lower()
    # R2: Only block submission when the task is explicitly in blocked status.
    # The blocker→start workflow resolves blockers and sets status=in_progress
    # but intentionally retains waiting_for as historical context.  Checking
    # waiting_for alone would incorrectly reject a valid OPEN submission after
    # all blockers are resolved.  Actual unresolved human/blocked gates are
    # caught by the explicit status check and the human_gate checks below.
    if task_status_lower == "blocked":
        waiting_for = task.get("waiting_for") or "unspecified"
        raise SystemExit(
            f"Cannot submit {task_id} for review: task is currently blocked (waiting for {waiting_for}). "
            "Resolve the blocker or human gate before submitting for review."
        )
    gate_reason = task_unresolved_human_or_independent_gate_reason(task)
    if gate_reason:
        raise SystemExit(
            f"Cannot submit {task_id} for review: {gate_reason}."
        )

    config = status_runtime_config()
    repository_id = task_repository_id(config, task) or "pantheon"
    repository_root = repository_local_path(config, repository_id) or ROOT
    repository_slug_val = (
        repository_slug(config, repository_id)
        or git_remote_repository_slug(repository_root, "origin")
        or get_repository_slug_safe()
    )
    branch = task_branch_name(task, task_id)
    base_branch = delivery_merge_target_branch(config, repository_id)

    repo_args = ["--repo", repository_slug_val] if repository_slug_val else []
    pr = run_gh_json_command(
        [
            "pr",
            "view",
            pr_number,
            "--json",
            "number,state,url,headRefName,headRefOid,baseRefName,isDraft,mergedAt,mergeCommit,statusCheckRollup",
            *repo_args,
        ],
        cwd=repository_root,
    )
    if not pr:
        raise SystemExit(
            f"Cannot submit {task_id} for review: GitHub PR #{pr_number} cannot be verified."
        )

    pr_state = str(pr.get("state") or "").upper()
    is_draft = bool(pr.get("isDraft"))
    head_branch = str(pr.get("headRefName") or "").strip()
    base_name = str(pr.get("baseRefName") or "").strip()
    head_oid = str(pr.get("headRefOid") or "").strip()
    pr_url = str(pr.get("url") or "")

    if is_draft:
        raise SystemExit(
            f"Cannot submit {task_id} for review: PR #{pr_number} is a draft; mark it ready for review first."
        )
    if head_branch != branch:
        raise SystemExit(
            f"Cannot submit {task_id} for review: PR #{pr_number} head branch '{head_branch}' "
            f"does not match task branch '{branch}'."
        )
    if base_name != base_branch:
        raise SystemExit(
            f"Cannot submit {task_id} for review: PR #{pr_number} base branch '{base_name}' "
            f"does not match expected target branch '{base_branch}'."
        )
    if not head_oid or not (
        re.fullmatch(r"[0-9a-fA-F]{40}", head_oid) or re.fullmatch(r"[0-9a-fA-F]{64}", head_oid)
    ):
        raise SystemExit(
            f"Cannot submit {task_id} for review: PR #{pr_number} has invalid head commit SHA '{head_oid}'."
        )

    # The same submitted head keeps the range it was submitted with. Once the
    # integration branch has merged in part of that range, rescanning from its
    # new tip reads fewer commits and would drop their authors from the record
    # -- and from every pool a reviewer has to avoid -- with nothing in the
    # submission changed; for a head that is only a merge, it reads no commits
    # at all. Merging the unchanged head does not change it either: the first
    # merged recovery of a head submitted while open keeps that range, since
    # the merge commit's first parent may be just such a tip. So that range is
    # what is scanned again here, not merely copied after a narrower scan
    # succeeded. Only a head first submitted already merged reads the range
    # from that parent; `task_review_source_identity` re-validates either base
    # from Git before anything is recorded.
    prior = task.get("review_submission")

    def submitted_range_base(merge_commit: str = "") -> str | None:
        if not (
            isinstance(prior, dict)
            and prior.get("pr_number") == int(pr_number)
            and str(prior.get("branch") or "").strip() == branch
            and str(prior.get("remote_sha") or "").strip().lower() == head_oid.lower()
            and str(prior.get("source_head") or "").strip().lower() == head_oid.lower()
            and str(prior.get("merge_commit") or "").strip() in ("", merge_commit)
        ):
            return None
        source_base = str(prior.get("source_base") or "").strip()
        if not (re.fullmatch(r"[0-9a-fA-F]{40}", source_base) or re.fullmatch(r"[0-9a-fA-F]{64}", source_base)):
            return None
        return source_base

    if pr_state == "OPEN":
        try:
            remote_sha = resolve_task_sha(task_id, force_refresh=True)
        except RuntimeError as exc:
            raise SystemExit(
                f"Cannot submit {task_id} for review: remote branch lookup failed ({exc}). "
                "Verify network connectivity and retry."
            ) from exc
        if not remote_sha:
            raise SystemExit(
                f"Cannot submit {task_id} for review: origin/{branch} is missing. "
                "Push the task branch with delivery_toolchain/git/task_finalize.sh first."
            )
        if head_oid != remote_sha:
            raise SystemExit(
                f"Cannot submit {task_id} for review: PR #{pr_number} remote head {head_oid[:8]} "
                f"does not match origin/{branch} ({remote_sha[:8]})."
            )
        identity = inspect_delivery_identity(
            repository_root,
            task_id=task_id,
            base=submitted_range_base() or base_branch,
            head=remote_sha,
            expected_branch=branch,
            actual_branch=head_branch,
        )
        if identity.errors:
            details = "; ".join(identity.errors)
            raise SystemExit(
                f"Cannot submit {task_id} for review: delivery identity preflight failed: {details}"
            )
        scope_error = declared_owned_scope_admission_error(task, repository_root, identity)
        if scope_error:
            raise SystemExit(f"Cannot submit {task_id} for review: {scope_error}.")
        return {
            "pr_number": int(pr_number),
            "pr_url": pr_url,
            "branch": branch,
            "remote_sha": remote_sha,
            "base_branch": base_branch,
            "verified_at": iso_now(),
            **review_submission_source_evidence(identity),
        }

    if pr_state == "MERGED":
        if actor is not None:
            norm_owner = canonical_agent_name(task.get("owner"))
            norm_actor = canonical_agent_name(actor)
            if norm_actor != norm_owner:
                raise SystemExit(
                    f"Cannot submit {task_id} for review: merged PR recovery is owner-only ({task.get('owner')}); "
                    f"helper {actor} cannot submit merged PR recovery."
                )

        merged_at = str(pr.get("mergedAt") or "").strip()
        if not merged_at:
            raise SystemExit(
                f"Cannot submit {task_id} for review: PR #{pr_number} is marked MERGED but missing mergedAt timestamp."
            )
        merge_commit_raw = pr.get("mergeCommit")
        merge_commit = (
            str(merge_commit_raw.get("oid") or "").strip()
            if isinstance(merge_commit_raw, dict)
            else str(merge_commit_raw or "").strip()
        )
        if not merge_commit or not (
            re.fullmatch(r"[0-9a-fA-F]{40}", merge_commit) or re.fullmatch(r"[0-9a-fA-F]{64}", merge_commit)
        ):
            raise SystemExit(
                f"Cannot submit {task_id} for review: PR #{pr_number} is missing a valid merge commit SHA."
            )

        # Verify git object existence and merge ancestry in target branch history
        if not git_command_succeeds(["cat-file", "-e", f"{head_oid}^{{commit}}"], cwd=repository_root):
            raise SystemExit(
                f"Cannot submit {task_id} for review: immutable source commit {head_oid[:8]} is missing in repository."
            )
        if not git_command_succeeds(["cat-file", "-e", f"{merge_commit}^{{commit}}"], cwd=repository_root):
            raise SystemExit(
                f"Cannot submit {task_id} for review: merge commit {merge_commit[:8]} is missing in repository."
            )
        if not git_command_succeeds(["merge-base", "--is-ancestor", head_oid, merge_commit], cwd=repository_root):
            raise SystemExit(
                f"Cannot submit {task_id} for review: source commit {head_oid[:8]} is not an ancestor of merge commit {merge_commit[:8]}."
            )
        target_ref = f"origin/{base_branch}"
        if not git_command_succeeds(["rev-parse", "--verify", target_ref], cwd=repository_root):
            target_ref = base_branch
        if not git_command_succeeds(["merge-base", "--is-ancestor", merge_commit, target_ref], cwd=repository_root):
            raise SystemExit(
                f"Cannot submit {task_id} for review: merge commit {merge_commit[:8]} is not reachable in {target_ref} history."
            )

        # Verify all required CI checks concluded with terminal SUCCESS (excluding task-review-gate)
        checks = normalized_green_pr_checks(pr, exclude_review_gate=True)

        pre_merge_base = f"{merge_commit}^1"
        if not git_command_succeeds(["rev-parse", "--verify", f"{pre_merge_base}^{{commit}}"], cwd=repository_root):
            pre_merge_base = base_branch

        identity = inspect_delivery_identity(
            repository_root,
            task_id=task_id,
            base=submitted_range_base(merge_commit) or pre_merge_base,
            head=head_oid,
            expected_branch=branch,
            actual_branch=head_branch,
        )
        if identity.errors:
            details = "; ".join(identity.errors)
            raise SystemExit(
                f"Cannot submit {task_id} for review: delivery identity preflight failed: {details}"
            )
        scope_error = declared_owned_scope_admission_error(task, repository_root, identity)
        if scope_error:
            raise SystemExit(f"Cannot submit {task_id} for review: {scope_error}.")
        return {
            "pr_number": int(pr_number),
            "pr_url": pr_url,
            "branch": branch,
            "remote_sha": head_oid,
            "base_branch": base_branch,
            "verified_at": iso_now(),
            "merged_at": merged_at,
            "merge_commit": merge_commit,
            "ci_status": "success",
            "ci_checks": checks,
            **review_submission_source_evidence(identity),
        }

    raise SystemExit(
        f"Cannot submit {task_id} for review: PR #{pr_number} state is '{pr_state}' (must be OPEN or MERGED). "
        "Closed unmerged pull requests are rejected."
    )


def command_submit_review(state: dict[str, Any], args: list[str]) -> None:
    """Atomically publish remote PR evidence and hand a task to its reviewer.

    Usage: submit_review <task-id> <pr-number> <message>
    """
    if len(args) < 3:
        raise SystemExit("Usage: submit_review <task-id> <pr-number> <message>")
    task_id, pr_number, message = args[0], args[1], args[2]
    actor = current_actor_validated()
    task = get_task(state, task_id)
    if task is None:
        raise SystemExit(f"Unknown task: {task_id}")
    if not task_actor_may_execute(task, actor):
        raise SystemExit(f"Only the owner ({task.get('owner')}) can submit {task_id} for review")
    reviewer = canonical_agent_name(task.get("reviewer"))
    if not reviewer:
        raise SystemExit(f"{task_id} has no assigned reviewer")
    obligation_reason = task_review_gate_obligation_hold_reason(
        task, state=state, ignore_designated_review_handoff_for=reviewer
    )
    if obligation_reason:
        raise SystemExit(
            f"Cannot submit {task_id} for review: {obligation_reason}. "
            "Resolve the obligation via its authorized actor before submitting for review."
        )
    designated_review_handoffs = _designated_reviewer_submission_handoffs(
        task, state, acting_reviewer=reviewer
    )
    # Prove the old approval's delivery before replacing its candidate. Once
    # submission is overwritten it is indistinguishable from an external wait.
    replaced_finalize_handoffs = [
        handoff for handoff in state.get("handoffs", [])
        if _handoff_is_review_finalize_handoff(task, handoff, state=state)
    ]
    clear_historical_waiting_for = waiting_for_is_historical_resolved_pointer(
        task, state, ignore_designated_review_handoff_for=reviewer
    )

    submission = review_submission_for_task(task, pr_number, actor=actor)
    # Who submitted is recorded here, at the one moment it is certain. It is the
    # finalizer, kept distinct from the source authors the submission already
    # carries: the owner field can legitimately be rewritten later, and a
    # finalizer that only merged a base into another account's commits must
    # not be mistaken for their author -- nor its pool for the only one the
    # reviewer has to avoid.
    submission["submitted_by"] = actor

    existing_sub = task.get("review_submission")
    is_same_submission = (
        isinstance(existing_sub, dict)
        and existing_sub.get("pr_number") == submission["pr_number"]
        and str(existing_sub.get("remote_sha") or "").strip() == str(submission.get("remote_sha") or "").strip()
        and str(existing_sub.get("branch") or "").strip() == str(submission.get("branch") or "").strip()
    )
    if is_same_submission and "submitted_by" in existing_sub:
        submission["submitted_by"] = existing_sub["submitted_by"]
    # The owner publishing the merged PR of an owner-returned merge_group
    # recovery: the same immutable PR/head/branch, now verified merged by the
    # checks above. Its committed cause is the reviewer handoff still owed,
    # and its route is the admission record; both are kept. Any other
    # submission -- a new head, an open PR, no bound cause -- is ordinary.
    merge_group_recovery_publication = bool(
        is_same_submission
        and submission.get("merged_at")
        and submission.get("merge_commit")
        and merge_group_recovery_publication_pending(task, state.get("handoffs"))
    )

    # Every actor of the submitted work has to resolve to a registered account
    # before review can start: an unknown author is not an independent one, so
    # submission refuses rather than recording a range nobody can review.
    from dispatch_policy import task_review_source_identity

    source = task_review_source_identity(
        merged_orchestrator_config(), {**task, "review_submission": submission}
    )
    if source.error:
        raise SystemExit(
            f"Cannot submit {task_id} for review: {source.error}. No review submission was recorded."
        )

    if is_same_submission:
        # Stable submission provenance: preserve earlier verified_at, submitted_by, recovery_at, recovery_by
        if "verified_at" in existing_sub:
            submission["verified_at"] = existing_sub["verified_at"]
        if "recovery_at" in existing_sub:
            submission["recovery_at"] = existing_sub["recovery_at"]
        if "recovery_by" in existing_sub:
            submission["recovery_by"] = existing_sub["recovery_by"]

        # R4: Detect first OPEN-to-MERGED transition.  When the existing
        # submission lacks merged_at but the new one carries it, this is the
        # first post-merge recovery -- not a repeated submission.  Record
        # recovery_at / recovery_by with the actual recovery time/actor and
        # append a merged_recovery audit event.
        is_first_merged_recovery = (
            submission.get("merged_at")
            and not existing_sub.get("merged_at")
            and not existing_sub.get("recovery_at")
        )

        if is_first_merged_recovery:
            recovery_ts = iso_now()
            submission["recovery_at"] = recovery_ts
            submission["recovery_by"] = actor
            append_log(
                {
                    "ts": recovery_ts,
                    "agent": actor,
                    "type": "merged_recovery",
                    "task_id": task_id,
                    "message": f"First OPEN-to-MERGED recovery for PR #{submission['pr_number']}: {message}",
                    "submission": submission,
                }
            )

        current_status = str(task.get("status") or "").lower()
        if current_status == "review_approved" and task.get("approved_head") == submission["remote_sha"]:
            # Complete idempotent no-op: preserve review_approved state, approved_head, and handoffs
            task["review_submission"] = submission
            return

        if current_status == "review":
            # Already in review for the same head: update submission metadata without duplicate handoffs or wiping approval
            task["review_submission"] = submission
            changed = False
            if clear_historical_waiting_for and task.pop("waiting_for", None) is not None:
                changed = True
            provenance = _review_submission_handoff_provenance(task)
            if provenance:
                for handoff in designated_review_handoffs:
                    for key, value in provenance.items():
                        if key not in handoff:
                            handoff[key] = value
                            changed = True
            if message and task.get("next") != message:
                task["next"] = message
                changed = True
            if changed:
                task["last_update"] = iso_now()
            return

    timestamp = iso_now()
    for handoff in replaced_finalize_handoffs:
        handoff.update(status="done", resolved_at=timestamp)
    task["status"] = "review"
    if clear_historical_waiting_for:
        task.pop("waiting_for", None)
    task["last_update"] = timestamp
    task["next"] = message
    task["review_submission"] = submission
    for field in ("ci_pending_candidate", "ci_pending_since_ts", "ci_pending_since"):
        task.pop(field, None)
    task["branch"] = submission["branch"]
    task["pr_number"] = submission["pr_number"]
    task["pr_url"] = submission["pr_url"]
    task.pop("approved_head", None)
    task.pop("pre_review", None)
    if not merge_group_recovery_publication:
        task.pop("merge_route", None)
    task.pop("handoff_seal", None)
    task.pop("helper_execution_lease", None)
    settle_transition_worker_handoffs(state, task_id, participants={actor}, timestamp=timestamp)
    if not merge_group_recovery_publication:
        for handoff in designated_review_handoffs:
            handoff["status"] = "done"
            handoff["resolved_at"] = timestamp
        state.setdefault("handoffs", []).append(
            {
                "task_id": task_id,
                "from": actor,
                "to": reviewer,
                "message": message,
                "status": "pending",
                "created_at": timestamp,
                **_review_submission_handoff_provenance(task),
            }
        )
    append_log(
        {
            "ts": timestamp,
            "agent": actor,
            "type": "review_submission",
            "task_id": task_id,
            "message": f"Submitted PR #{submission['pr_number']} to {reviewer}: {message}",
            "submission": submission,
            **(
                {"merge_group_recovery_publication": True}
                if merge_group_recovery_publication
                else {}
            ),
        }
    )


def command_retarget_branch(state: dict[str, Any], args: list[str]) -> None:
    """Point a task at a different branch, with an audit trail.

    Usage: retarget_branch <task-id> <branch> <reason>

    Nothing else can write `task["branch"]`. The only other writer is
    `command_submit_review`, and it derives the branch from the record it is
    writing, so it can confirm a branch but never change which one a task
    means. That left no lawful path when a task's branch stops existing --
    twice on 2026-08-20 -- and hand-editing ai-status.json was the only way
    through, which is exactly the audit bypass the rest of this file refuses.

    Fails closed on a branch that is not published: retargeting onto a name
    with no remote ref would swap one unreachable branch for another.

    A reviewer-approved head cannot vouch for a different branch, so an
    approved task returns to `review` and its frozen head is cleared -- the
    same shape the dispatcher applies when a branch moves after approval.
    """
    if len(args) < 3:
        raise SystemExit("Usage: retarget_branch <task-id> <branch> <reason>")
    task_id, branch, reason = args[0], args[1].strip(), args[2]
    actor = current_actor_validated()
    task = get_task(state, task_id)
    if task is None:
        raise SystemExit(f"Unknown task: {task_id}")
    owner = canonical_agent_name(task.get("owner"))
    reviewer = canonical_agent_name(task.get("reviewer"))
    if actor not in {owner, reviewer}:
        raise SystemExit(f"Only the owner ({owner}) or reviewer ({reviewer}) can retarget {task_id}")
    if str(task.get("status") or "").lower() == "done":
        raise SystemExit(f"Cannot retarget {task_id}: it is already terminal")
    if not branch:
        raise SystemExit("Usage: retarget_branch <task-id> <branch> <reason>")

    previous = str(task.get("branch") or "")
    if branch == previous:
        raise SystemExit(f"{task_id} already names branch {branch}")

    repository_id = task_repository_id(status_runtime_config(), task) or "pantheon"
    repository_root = repository_local_path(status_runtime_config(), repository_id) or ROOT
    published = run_git_command(
        ["ls-remote", "--heads", "origin", f"refs/heads/{branch}"],
        cwd=repository_root,
        required=False,
    )
    if not (published or "").strip():
        raise SystemExit(
            f"Cannot retarget {task_id} onto {branch}: origin has no such branch. "
            "Push it first; retargeting onto an unpublished name only moves the problem."
        )

    # Capture deliveries while their old candidate is still verifiable. Only
    # that submission's native review handoffs are superseded by this branch
    # change; independent obligations (and missing evidence) stay pending.
    replaced_review_handoffs = _designated_reviewer_submission_handoffs(
        task, state, acting_reviewer=reviewer
    ) if reviewer else []
    replaced_review_handoffs.extend(
        h for h in state.get("handoffs", []) if _handoff_is_review_finalize_handoff(task, h, state=state)
    )
    # Capture legacy SHA-only grants before clearing approval during retarget.
    retain_review_gate_targets(task)
    timestamp = iso_now()
    for handoff in replaced_review_handoffs:
        handoff.update(status=HANDOFF_SUPERSEDED, superseded_at=timestamp,
                       superseded_from_branch=previous, superseded_by_branch=branch)
    task["branch"] = branch
    for field in ("ci_pending_candidate", "ci_pending_since_ts", "ci_pending_since"):
        task.pop(field, None)
    task["last_update"] = timestamp
    task["next"] = reason
    cleared_approval = False
    if task.get("approved_head") or str(task.get("status") or "").lower() == "review_approved":
        cleared_approval = True
        task.pop("approved_head", None)
        task.pop("pre_review", None)
        task.pop("review_gate_sha", None)
        task["status"] = "review"
    append_log(
        {
            "ts": timestamp,
            "agent": actor,
            "type": "branch_retargeted",
            "task_id": task_id,
            "message": reason,
            "previous_branch": previous,
            "branch": branch,
            "cleared_approved_head": cleared_approval,
        }
    )


def command_handoff(state: dict[str, Any], args: list[str]) -> None:
    if len(args) < 3:
        raise SystemExit("Usage: handoff <task-id> <to-agent> <message>")
    task_id, message = args[0], args[2]
    to_agent = resolve_actor_reference(args[1], field="handoff target")
    actor = current_actor_validated()
    task = get_task(state, task_id)
    if task is None:
        raise SystemExit(f"Unknown task: {task_id}")
    if not task_actor_may_execute(task, actor):
        raise SystemExit(f"Only the owner ({task.get('owner')}) can hand off {task_id} for review")
    if task.get("reviewer") != to_agent:
        raise SystemExit(
            f"{task_id} handoff target must match the assigned reviewer ({task.get('reviewer')}); reassign reviewer first if needed"
        )
    submission = task.get("review_submission")
    if not isinstance(submission, dict) or not submission.get("remote_sha") or not submission.get("pr_number"):
        raise SystemExit(
            f"Cannot hand off {task_id} for review without verified remote PR evidence. "
            "Run delivery_toolchain/git/task_finalize.sh, then "
            f"AI_NAME={actor} ./scripts/ai-status.sh submit_review {task_id} <pr-number> <message>."
        )
    owner = canonical_agent_name(task.get("owner"))
    reviewer = canonical_agent_name(task.get("reviewer"))
    ignore_reviewer = reviewer if (owner and reviewer and owner != reviewer) else None
    obligation_reason = task_review_gate_obligation_hold_reason(
        task, state=state, ignore_designated_review_handoff_for=ignore_reviewer
    )
    if obligation_reason:
        raise SystemExit(
            f"Cannot hand off {task_id} for review: unresolved obligation ({obligation_reason}). "
            "Resolve the obligation via its authorized actor before handing off."
        )
    designated_review_handoffs = (
        _designated_reviewer_submission_handoffs(task, state, acting_reviewer=reviewer)
        if ignore_reviewer
        else []
    )
    clear_historical_waiting_for = waiting_for_is_historical_resolved_pointer(
        task, state, ignore_designated_review_handoff_for=ignore_reviewer
    )
    timestamp = iso_now()
    task["status"] = "review"
    if clear_historical_waiting_for:
        task.pop("waiting_for", None)
    task["last_update"] = timestamp
    task["next"] = message
    task.pop("approved_head", None)
    task.pop("pre_review", None)
    task.pop("helper_execution_lease", None)
    settle_transition_worker_handoffs(state, task_id, participants={actor}, timestamp=timestamp)
    for handoff in designated_review_handoffs:
        handoff["status"] = "done"
        handoff["resolved_at"] = timestamp
    state.setdefault("handoffs", []).append(
        {
            "task_id": task_id,
            "from": actor,
            "to": to_agent,
            "message": message,
            "status": "pending",
            "created_at": timestamp,
            **_review_submission_handoff_provenance(task),
        }
    )
    append_log({"ts": timestamp, "agent": actor, "type": "handoff", "task_id": task_id, "message": f"Handoff to {to_agent}: {message}"})


def command_re_review(state: dict[str, Any], args: list[str]) -> None:
    """re_review <task-id> <message>"""
    if len(args) < 2:
        raise SystemExit("Usage: re_review <task-id> <message>")
    task_id, message = args[0], args[1]
    actor = current_actor_validated()
    task = get_task(state, task_id)
    if task is None:
        raise SystemExit(f"Unknown task: {task_id}")
    owner = canonical_agent_name(task.get("owner"))
    reviewer = canonical_agent_name(task.get("reviewer"))
    if actor not in {owner, reviewer}:
        raise SystemExit(f"Only the owner ({owner}) or reviewer ({reviewer}) can request re-review for {task_id}")
    ignore_reviewer = reviewer if (owner and reviewer and owner != reviewer) else None
    obligation_reason = task_review_gate_obligation_hold_reason(
        task, state=state, ignore_designated_review_handoff_for=ignore_reviewer
    )
    if obligation_reason:
        raise SystemExit(
            f"Cannot request re-review for {task_id}: unresolved obligation ({obligation_reason}). "
            "Resolve the obligation via its authorized actor before requesting re-review."
        )
    designated_review_handoffs = (
        _designated_reviewer_submission_handoffs(task, state, acting_reviewer=reviewer)
        if ignore_reviewer
        else []
    )
    clear_historical_waiting_for = waiting_for_is_historical_resolved_pointer(
        task, state, ignore_designated_review_handoff_for=ignore_reviewer
    )
    timestamp = iso_now()
    task["status"] = "review"
    if clear_historical_waiting_for:
        task.pop("waiting_for", None)
    task["last_update"] = timestamp
    task["next"] = message
    task.pop("approved_head", None)
    task.pop("pre_review", None)
    task.pop("merge_route", None)
    settle_transition_worker_handoffs(
        state, task_id, participants={owner, reviewer}, timestamp=timestamp
    )
    # A request made before first publication has no deliverable candidate.
    # Record the request, but only verified submissions can create a review
    # delivery (especially to a non-worker reviewer).
    provenance = _review_submission_handoff_provenance(task)
    submission = task.get("review_submission") or {}
    if owner and reviewer and owner != reviewer and provenance and submission.get("branch") == task.get("branch"):
        for handoff in designated_review_handoffs:
            handoff["status"] = "done"
            handoff["resolved_at"] = timestamp
        state.setdefault("handoffs", []).append(
            {
                "task_id": task_id,
                "from": owner,
                "to": reviewer,
                "message": message,
                "status": "pending",
                "created_at": timestamp,
                **_review_submission_handoff_provenance(task),
            }
        )
    append_log({"ts": timestamp, "agent": actor, "type": "re_review", "task_id": task_id, "message": message})


def command_blocker(state: dict[str, Any], args: list[str]) -> None:
    if len(args) < 3:
        raise SystemExit("Usage: blocker <task-id> <message> <waiting-for>")
    task_id, message = args[0], args[1]
    waiting_for = resolve_actor_reference(args[2], field="waiting-for")
    actor = current_actor_validated()
    task = get_task(state, task_id)
    if task is None:
        raise SystemExit(f"Unknown task: {task_id}")
    if not task_actor_may_execute(task, actor):
        raise SystemExit(f"Only the owner ({task.get('owner')}) can block {task_id}")
    timestamp = iso_now()
    task["status"] = "blocked"
    task["waiting_for"] = waiting_for
    task["last_update"] = timestamp
    task["next"] = message
    task.pop("helper_execution_lease", None)
    decision_event = task.get("review_churn_decision_event")
    if isinstance(decision_event, dict) and decision_event.get("wait_retained_for_undecided"):
        decision_event["wait_retained_for_undecided"] = False
    settle_transition_worker_handoffs(state, task_id, participants={actor}, timestamp=timestamp)
    event = task_command_event(
        task,
        timestamp=timestamp,
        actor=actor,
        kind="blocker",
        message=f"Blocked on {waiting_for}: {message}",
        waiting_for=waiting_for,
        blocker_message=message,
    )
    state.setdefault("blockers", []).append(
        {
            "task_id": task_id,
            "owner": actor,
            "waiting_for": waiting_for,
            "message": message,
            "status": "open",
            "created_at": timestamp,
            "event_schema_version": event["event_schema_version"],
            "event_id": event["event_id"],
            "event_version": event["event_version"],
        }
    )
    append_log(event)


def command_retarget_blocker(state: dict[str, Any], args: list[str]) -> None:
    """Repoint a blocker's waiting_for at a real agent without losing its text.

    Usage: retarget_blocker <task-id> <agent> <reason> [--index N]

    Allowed when the current waiting_for is not a usable actor reference (a
    repair), or when the caller owns the blocker (a normal reassignment). This
    keeps the command from becoming a way to silently reassign someone else's
    valid blocker. `--index N` selects a single blocker of that task by its
    position in `blockers[]` when the task has several.
    """
    positional = [arg for arg in args if not arg.startswith("--")]
    if len(positional) < 3:
        raise SystemExit("Usage: retarget_blocker <task-id> <agent> <reason> [--index N]")
    task_id, reason = positional[0], positional[2]
    new_actor = resolve_actor_reference(positional[1], field="waiting-for")
    actor = current_actor_validated()

    selected_index: int | None = None
    for arg in args:
        if arg.startswith("--index="):
            selected_index = int(arg.split("=", 1)[1])

    targets = [
        blocker
        for index, blocker in enumerate(state.get("blockers", []))
        if blocker.get("task_id") == task_id
        and (selected_index is None or index == selected_index)
    ]
    if not targets:
        raise SystemExit(f"No blocker recorded for task: {task_id}")

    timestamp = iso_now()
    changed: list[dict[str, Any]] = []
    for blocker in targets:
        previous = str(blocker.get("waiting_for") or "")
        if previous == new_actor:
            continue
        repairable = actor_reference_problem(canonical_agent_name(previous)) is not None
        if not repairable and blocker.get("owner") != actor:
            # Already a real agent and not ours to reassign — leave it untouched.
            continue
        blocker["waiting_for"] = new_actor
        blocker["original_waiting_for"] = previous
        blocker["retargeted_by"] = actor
        blocker["retargeted_at"] = timestamp
        blocker["retarget_reason"] = reason
        if repairable and previous and previous not in str(blocker.get("message") or ""):
            existing = str(blocker.get("message") or "").strip()
            blocker["message"] = (
                f"{existing}\n\nRecovered waiting_for text: {previous}" if existing else previous
            )
        changed.append(blocker)

    task = get_task(state, task_id)
    task_repaired = False
    if task is not None:
        current = str(task.get("waiting_for") or "")
        if current and actor_reference_problem(canonical_agent_name(current)) is not None:
            task["waiting_for"] = new_actor
            task["last_update"] = timestamp
            task_repaired = True

    if not changed and not task_repaired:
        print(
            f"No change for {task_id}: nothing to repair, and any valid blocker "
            f"waiting_for belongs to another owner"
        )
        return

    append_log(
        {
            "ts": timestamp,
            "agent": actor,
            "type": "actor_ref_repair",
            "task_id": task_id,
            "message": (
                f"Retargeted {len(changed)} blocker record(s)"
                f"{' and task waiting_for' if task_repaired else ''} to {new_actor}: {reason}"
            ),
        }
    )
    print(
        f"Retargeted {len(changed)} blocker record(s)"
        f"{' and task waiting_for' if task_repaired else ''} for {task_id} to {new_actor}"
    )


def synthetic_roster_entries(state: dict[str, Any]) -> list[dict[str, Any]]:
    """Classify every durable roster entry as keep-or-remove for the cleanup path.

    An entry is removable only when it is (a) not declared in the merged
    Supervisor config, (b) not an explicit non-worker actor, (c) not carrying
    live workload, and (d) not referenced by any task, blocker or handoff. A
    valid actor is never removed just for being idle.
    """
    referenced: set[str] = set()

    def mark(value: Any) -> None:
        canonical = canonical_agent_name(value)
        if canonical:
            referenced.add(canonical)

    for task in state.get("tasks", []):
        mark(task.get("owner"))
        mark(task.get("reviewer"))
        mark(task.get("waiting_for"))
    for blocker in state.get("blockers", []):
        mark(blocker.get("owner"))
        mark(blocker.get("waiting_for"))
    for handoff in state.get("handoffs", []):
        mark(handoff.get("from"))
        mark(handoff.get("to"))

    configured = configured_agent_names()
    extras = extra_actor_names()
    report: list[dict[str, Any]] = []
    for agent in state.get("agents", []) or []:
        name = canonical_agent_name(agent.get("name"))
        if name in configured:
            reason = "declared in the merged Supervisor config (config.json + config.local.json)"
        elif name in NON_WORKER_ACTORS:
            reason = "explicitly declared non-worker actor"
        elif name in extras:
            reason = "registered through AI_STATUS_EXTRA_AGENTS"
        elif name in BASELINE_KNOWN_AGENT_NAMES:
            # Not an authority for validation — resolve_actor_reference still
            # rejects these — but recompute_agents() recreates a row for every
            # static lane, so reporting them as removable would be a lie.
            reason = (
                "static KNOWN_AGENTS lane; recompute_agents recreates the row, "
                "so pruning it is a no-op (still not accepted as an actor reference)"
            )
        elif agent.get("current_task_ids") or str(agent.get("status") or "") not in ("", "idle"):
            reason = "carrying live workload; repoint its work before pruning it"
        elif name in referenced:
            reason = "still referenced by a task, blocker or handoff"
        else:
            problem = actor_reference_problem(name)
            report.append(
                {
                    "name": name,
                    "keep": False,
                    "reason": problem or "undeclared and unreferenced synthetic roster entry",
                }
            )
            continue
        report.append({"name": name, "keep": True, "reason": reason})
    return report


def command_prune_agents(state: dict[str, Any], args: list[str]) -> None:
    """Audited removal of unreferenced synthetic roster entries.

    Usage: prune_agents [--apply] [reason]

    Dry-run by default. Never removes a declared or still-referenced actor.
    """
    apply = "--apply" in args
    reason = next((arg for arg in args if not arg.startswith("--")), "actor reference cleanup")
    actor = current_actor_validated()

    report = synthetic_roster_entries(state)
    removable = [entry for entry in report if not entry["keep"]]

    for entry in report:
        verb = "KEEP  " if entry["keep"] else "REMOVE"
        preview = entry["name"] if len(entry["name"]) <= 70 else entry["name"][:67] + "..."
        print(f"{verb} {preview!r} — {entry['reason']}")

    if not removable:
        print("\nNothing to prune: every roster entry is declared or still referenced.")
        return
    if not apply:
        print(f"\nDry run: {len(removable)} entry(ies) would be removed. Re-run with --apply.")
        return

    doomed = {entry["name"] for entry in removable}
    state["agents"] = [
        agent
        for agent in state.get("agents", [])
        if canonical_agent_name(agent.get("name")) not in doomed
    ]
    for name in doomed:
        KNOWN_AGENTS.pop(name, None)
        QUARANTINED_AGENTS.discard(name)
        state.get("workload_summary", {}).pop(name, None)

    timestamp = iso_now()
    for entry in removable:
        append_log(
            {
                "ts": timestamp,
                "agent": actor,
                "type": "agent_pruned",
                "task_id": "",
                "message": f"Removed synthetic roster entry {entry['name']!r}: {entry['reason']} ({reason})",
            }
        )
    print(f"\nRemoved {len(removable)} synthetic roster entry(ies).")


def command_restore_approved(state: dict[str, Any], args: list[str]) -> None:
    """Recover a task that was incorrectly downgraded from review_approved to in_progress by the supervisor.

    Only allowed when:
    - actor is the owner
    - current status is in_progress
    - task has review_notes_zh (evidence of a prior approval)
    - the reviewer who signed `last_approved_head` is recorded and still
      independent of the submitted work
    """
    if len(args) < 2:
        raise SystemExit("Usage: restore_approved <task-id> <message>")
    task_id, message = args[0], args[1]
    actor = current_actor_validated()
    task = get_task(state, task_id)
    if task is None:
        raise SystemExit(f"Unknown task: {task_id}")
    if task.get("owner") != actor:
        raise SystemExit(f"Only the owner ({task.get('owner')}) can restore {task_id}")
    if task.get("status") != "in_progress":
        raise SystemExit(f"restore_approved is only valid when status is in_progress (current: {task.get('status')})")
    if not task.get("review_notes_zh"):
        raise SystemExit(
            "restore_approved requires review_notes_zh to be present as evidence of a prior approval. "
            "Use the normal review lifecycle if the task has not been reviewed yet."
        )

    # B21: this command is the second producer of `review_approved`, so it has to
    # re-establish the freeze or it manufactures exactly the un-frozen state the
    # freeze exists to prevent. It must NOT resolve the current head itself --
    # this is an owner-invokable command, and resolving here would let the owner
    # self-freeze a head no reviewer ever saw. It may only re-freeze the durable
    # `last_approved_head` written by `command_approve`, and only while the branch
    # still sits on it.
    last_approved_head = task.get("last_approved_head")
    if not last_approved_head:
        raise SystemExit(
            f"Cannot restore {task_id}: no durable reviewer-approved head is recorded, so the "
            "post-review freeze cannot be re-established and restoring would finalize at an "
            f"unreviewed commit. Run `re_review {task_id} <reason>` so the reviewer re-stamps "
            "the head. No restore was recorded."
        )
    reviewer = canonical_agent_name(task.get("reviewer"))
    last_reopened_by = canonical_agent_name(task.get("last_reopened_by"))
    pending_handoffs = state.get("handoffs", [])
    has_pending_reviewer_handoff = any(
        str(h.get("task_id") or "").upper() == str(task_id).upper()
        and h.get("status") == "pending"
        and canonical_agent_name(h.get("from")) == reviewer
        for h in pending_handoffs
    )
    if has_pending_reviewer_handoff or (last_reopened_by and last_reopened_by == reviewer):
        raise SystemExit(
            f"Cannot restore {task_id}: the task was reopened by the reviewer ({reviewer}). "
            "Reviewer rejections cannot be restored by the owner; run `re_review` so the "
            "reviewer can re-examine the work. No restore was recorded."
        )
    try:
        current_sha = resolve_task_sha(task_id, force_refresh=True)
    except Exception as exc:
        raise SystemExit(
            f"Cannot restore {task_id}: unable to resolve the current branch HEAD ({exc}). "
            "Integrity gate failed closed; no restore was recorded."
        ) from exc
    if not current_sha:
        raise SystemExit(
            f"Cannot restore {task_id}: the branch HEAD could not be resolved, so it cannot be "
            f"checked against the reviewer-approved head ({last_approved_head[:8]}). "
            "No restore was recorded."
        )
    if current_sha != last_approved_head:
        raise SystemExit(
            f"Cannot restore {task_id}: the branch has moved to {current_sha[:8]}, past the "
            f"reviewer-approved head ({last_approved_head[:8]}). The downgrade was not spurious. "
            f"Run `re_review {task_id} <reason>` so the reviewer stamps the new head. "
            "No restore was recorded."
        )
    # Restoring re-grants the earlier approval's authority, so that approval has
    # to pass what `approve` checks today: an approval a same-source reviewer
    # signed, or one a human gate has since overtaken, is not restored. It is
    # judged by the reviewer who signed it -- assigning a different reviewer
    # since does not make someone else's old signature independent -- and an
    # approval that does not record its signer cannot be judged at all.
    gate_reason = task_unresolved_human_or_independent_gate_reason(task)
    if gate_reason:
        raise SystemExit(f"Cannot restore {task_id}: {gate_reason}. No restore was recorded.")
    signer = canonical_agent_name(task.get("last_approved_by"))
    if not signer:
        raise SystemExit(
            f"Cannot restore {task_id}: the approval of {last_approved_head[:8]} does not record "
            "which reviewer signed it, so its independence cannot be checked. Run "
            f"`re_review {task_id} <reason>` so an independent reviewer signs the head. "
            "No restore was recorded."
        )
    source_reason = review_source_independence_block_reason(task, signer, last_approved_head)
    if source_reason:
        raise SystemExit(f"Cannot restore {task_id}: {source_reason}. No restore was recorded.")

    timestamp = iso_now()
    task["status"] = "review_approved"
    task["last_update"] = timestamp
    task["next"] = message
    task.pop("last_reopened_by", None)
    task["approved_head"] = last_approved_head
    append_log(
        {
            "ts": timestamp,
            "agent": actor,
            "type": "restore_approved",
            "task_id": task_id,
            "message": message,
            "approved_head": last_approved_head,
        }
    )


def command_restore_approved_head(state: dict[str, Any], args: list[str]) -> None:
    """restore_approved_head <task-id> <sha> <message>

    B22: `review_approved` with no `approved_head` fails closed everywhere -- in
    `command_done` and in both supervisor dispatch gates. Pre-freeze tasks and
    tasks approved by an older build sit in exactly that shape, so they need a way
    out; making it an automatic bypass is what the freeze exists to stop. This is
    that way out as an explicit, audited, reviewer-signed attestation of one exact
    commit: the reviewer names the sha, it must match the immutable PR head, and
    the restoration is written to the activity log.
    """
    if len(args) < 3:
        raise SystemExit("Usage: restore_approved_head <task-id> <sha> <message>")
    task_id, requested_sha, message = args[0], args[1].strip(), args[2]
    actor = current_actor_validated()
    task = get_task(state, task_id)
    if task is None:
        raise SystemExit(f"Unknown task: {task_id}")
    owner = canonical_agent_name(task.get("owner"))
    reviewer = canonical_agent_name(task.get("reviewer"))
    if owner and reviewer and owner == reviewer:
        raise SystemExit(
            f"Owner ({owner}) and reviewer ({reviewer}) must be separate identities for task {task_id}"
        )
    if reviewer != actor:
        raise SystemExit(
            f"Only the reviewer ({reviewer}) can attest the approved head for {task_id}; "
            "the owner cannot restore the freeze on their own work."
        )
    if task.get("status") != "review_approved":
        raise SystemExit(
            f"restore_approved_head is only valid when status is review_approved "
            f"(current: {task.get('status')}). Use `approve` for the normal review lifecycle."
        )
    existing_head = task.get("approved_head")
    if existing_head:
        raise SystemExit(
            f"Cannot restore the approved head for {task_id}: it already carries one "
            f"({existing_head[:8]}). This command only repairs the missing-head shape."
        )
    if not re.fullmatch(r"[0-9a-f]{40}", requested_sha):
        raise SystemExit(
            f"Cannot restore the approved head for {task_id}: {requested_sha!r} is not a full "
            "40-character commit sha. Name the exact reviewed commit, not an abbreviation."
        )
    try:
        current_sha = resolve_task_sha(task_id, force_refresh=True)
    except Exception as exc:
        raise SystemExit(
            f"Cannot restore the approved head for {task_id}: unable to resolve the branch HEAD "
            f"({exc}). Integrity gate failed closed; nothing was recorded."
        ) from exc
    if not current_sha:
        raise SystemExit(
            f"Cannot restore the approved head for {task_id}: the branch HEAD could not be "
            "resolved, so the attested sha cannot be corroborated. Nothing was recorded."
        )
    _head_ref_oid, merge_commit = task_pr_head_and_merge_commit(task_id)
    if merge_commit and requested_sha == merge_commit:
        raise SystemExit(
            f"Cannot restore the approved head for {task_id}: {requested_sha[:8]} is the PR merge "
            "commit, not the reviewed branch head. Attest the head the review actually read."
        )
    if requested_sha != current_sha:
        raise SystemExit(
            f"Cannot restore the approved head for {task_id}: the attested sha ({requested_sha[:8]}) "
            f"does not match the task branch head ({current_sha[:8]}). Only the exact current head "
            f"can be restored; run `re_review {task_id} <reason>` if the branch has moved."
        )
    # The attestation is a reviewer signature on one head, so it is held to the
    # same gates as `approve`.
    gate_reason = task_unresolved_human_or_independent_gate_reason(task)
    if gate_reason:
        raise SystemExit(
            f"Cannot restore the approved head for {task_id}: {gate_reason}. Nothing was recorded."
        )
    source_reason = review_source_independence_block_reason(task, actor, requested_sha)
    if source_reason:
        raise SystemExit(
            f"Cannot restore the approved head for {task_id}: {source_reason}. Nothing was recorded."
        )

    timestamp = iso_now()
    task["approved_head"] = requested_sha
    task["last_approved_head"] = requested_sha
    task["last_approved_by"] = actor
    task["last_update"] = timestamp
    task["next"] = message
    append_log(
        {
            "ts": timestamp,
            "agent": actor,
            "type": "approved_head_restored",
            "task_id": task_id,
            "message": message,
            "approved_head": requested_sha,
        }
    )


def command_done_tooling(state: dict[str, Any], args: list[str]) -> None:
    """Close an owner's merged pure-tooling delivery using CI and scope evidence.

    This records delivery, not reviewer approval. Product/mixed changes retain
    command_done's independent review requirements. Use the manifest from the
    merge's first parent so a PR cannot expand its own no-product-review scope.
    """
    if len(args) != 4:
        raise SystemExit("Usage: done_tooling <task-id> <pr-number> <source-sha> <message>")
    task_id, pr_number, expected_head, message = args
    actor = current_actor_validated()
    task = get_task(state, task_id)
    if task is None:
        snapshot = archived_task_snapshot(task_id) or {}
        archived = snapshot.get("task") or {}
        delivery = archived.get("delivery") or {}
        if (
            archived.get("owner") == actor
            and archived.get("status") == "done"
            and delivery.get("verification_mode") == "merged_tooling_scope_and_ci"
            and str((delivery.get("pull_request") or {}).get("number")) == pr_number
            and delivery.get("verified_head") == expected_head
        ):
            return
        raise SystemExit(f"Unknown active tooling task: {task_id}")
    if task.get("owner") != actor:
        raise SystemExit(f"Only the owner ({task.get('owner')}) can finalize {task_id} to done")
    if task.get("status") not in {"in_progress", "review", "review_approved"}:
        raise SystemExit(f"Cannot finalize tooling task {task_id} from {task.get('status')}")
    if not re.fullmatch(r"(?:[0-9a-f]{40}|[0-9a-f]{64})", expected_head):
        raise SystemExit("Tooling closeout requires the exact immutable source SHA")
    obligation_reason = task_review_gate_obligation_hold_reason(task, state=state)
    if obligation_reason:
        raise SystemExit(
            f"Cannot finalize {task_id} to done: unresolved obligation ({obligation_reason})."
        )

    # This validator is shared with merged recovery, but performs no review
    # transition: owner, branch/base, source/merge ancestry, identity and CI.
    submission = review_submission_for_task(task, pr_number, actor=actor)
    if not submission.get("merged_at") or not submission.get("merge_commit"):
        raise SystemExit("Tooling closeout requires a MERGED pull request")
    if submission["remote_sha"] != expected_head:
        raise SystemExit("Tooling closeout source SHA differs from the merged PR head")
    config = status_runtime_config()
    repository_id = task_repository_id(config, task) or "pantheon"
    repo_root = repository_local_path(config, repository_id) or ROOT
    merge_commit = submission["merge_commit"]
    manifest_commit = run_git_command(["rev-parse", f"{merge_commit}^1"], cwd=repo_root)
    manifest_text = run_git_command(
        ["show", f"{manifest_commit}:config/change-review-scopes.json"], cwd=repo_root,
        failure_message="Cannot finalize tooling task: trusted base scope manifest is unavailable",
    )
    try:
        manifest = json.loads(manifest_text)
        if not isinstance(manifest, dict) or not isinstance(manifest.get("development_tooling"), dict):
            raise ValueError("invalid development_tooling manifest")
        paths_raw = run_git_command(
            ["diff", "--name-only", "--no-renames", "-z", f"{manifest_commit}...{expected_head}", "--"],
            cwd=repo_root,
        )
        paths = [path for path in paths_raw.split("\0") if path]
        if any(path != path.strip() for path in paths):
            raise ValueError("ambiguous whitespace in delivery path")
        scope = classify_paths(paths, manifest)
    except (ValueError, TypeError, KeyError) as exc:
        raise SystemExit(f"Cannot verify tooling scope: {exc}") from exc
    if scope["scope"] != "development_tooling":
        raise SystemExit("Product or mixed delivery requires the assigned product reviewer and normal done flow")
    guard_cross_repo_delivery_gate(state, task)
    obligation_reason = task_review_gate_obligation_hold_reason(task, state=state)
    if obligation_reason:
        raise SystemExit(
            f"Cannot finalize {task_id} to done: unresolved obligation ({obligation_reason})."
        )

    timestamp = iso_now()
    delivery = {
        "verification_mode": "merged_tooling_scope_and_ci",
        "scope": "development_tooling",
        "repository_id": repository_id,
        "branch": submission["branch"],
        "base_branch": submission["base_branch"],
        "verified_head": expected_head,
        "pr_head_ref_oid": expected_head,
        "pr_merge_commit": merge_commit,
        "recorded_at": timestamp,
        "recorded_by": actor,
        "scope_manifest_commit": manifest_commit,
        "scope_manifest_sha256": hashlib.sha256(manifest_text.encode()).hexdigest(),
        "changed_paths": scope["paths"],
        "pull_request": {
            "number": submission["pr_number"], "url": submission["pr_url"],
            "state": "MERGED", "head_sha": expected_head,
            "merge_commit": merge_commit, "merged_at": submission["merged_at"],
            "base_branch": submission["base_branch"], "ci_checks": submission["ci_checks"],
        },
    }
    task.update(status="done", terminal_outcome="completed", last_update=timestamp, next=message, delivery=delivery)
    task.pop("waiting_for", None)
    settle_transition_worker_handoffs(
        state,
        task_id,
        participants={canonical_agent_name(task.get("owner")), canonical_agent_name(task.get("reviewer"))},
        timestamp=timestamp,
    )
    archive_terminal_task_from_state(state, task, archived_at=timestamp)
    append_log({"ts": timestamp, "agent": actor, "type": "done_tooling", "task_id": task_id,
                "message": message, "delivery": delivery})


def command_done(state: dict[str, Any], args: list[str]) -> None:
    if len(args) < 2:
        raise SystemExit("Usage: done <task-id> <message>")
    task_id, message = args[0], args[1]
    actor = current_actor_validated()
    task = get_task(state, task_id)
    if task is None:
        raise SystemExit(f"Unknown task: {task_id}")
    if task.get("owner") != actor:
        raise SystemExit(f"Only the owner ({task.get('owner')}) can finalize {task_id} to done")
    if task.get("status") != "review_approved":
        raise SystemExit(f"{task_id} must be review_approved before it can move to done")
    # B22: the freeze gate runs here, before collect_done_delivery_metadata, and
    # every branch of it raises. The delivery gates further down are real
    # defence-in-depth but they are not a backstop for this gate: they check
    # merge/commit hygiene, not "is this the commit a reviewer read".
    approved_head = task.get("approved_head")
    if not approved_head:
        raise SystemExit(
            f"Cannot finalize task {task_id}: it is review_approved but carries no "
            "reviewer-approved head, so there is nothing to verify the branch against. "
            "This is the pre-freeze (or restored) shape and it fails closed. "
            f"The reviewer must run `restore_approved_head {task_id} <sha> <reason>` to "
            f"attest the exact reviewed commit, or `re_review {task_id} <reason>` for a "
            "fresh review. No finalization was recorded."
        )
    # The parent PR is necessary but not sufficient for a cross-repository
    # delivery. Evaluate all explicitly declared child/consumer PRs before any
    # closeout metadata or terminal mutation is recorded.
    guard_cross_repo_delivery_gate(state, task)
    obligation_reason = task_review_gate_obligation_hold_reason(task, state=state)
    if obligation_reason:
        raise SystemExit(
            f"Cannot finalize {task_id} to done: unresolved obligation ({obligation_reason})."
        )
    timestamp = iso_now()
    delivery = collect_done_delivery_metadata(task, actor, approved_head=approved_head)
    # The task branch is ephemeral and GitHub may delete its remote ref as soon
    # as the PR merges.  Do not make that deleted ref a second closeout
    # authority.  The collector resolves the unique task-owned checkout and
    # verifies the immutable merged PR instead; keep both heads exact here as
    # defence in depth even when the collector is replaced by a unit-test fake.
    current_sha = str(delivery.get("verified_head") or "").strip()
    if current_sha != approved_head:
        if not delivery.get("post_merge_checkout_advanced"):
            display_sha = current_sha[:8] if current_sha else "unresolved"
            raise SystemExit(
                f"Cannot finalize task {task_id}: task-owned checkout HEAD ({display_sha}) "
                f"differs from reviewer-approved head ({approved_head[:8]}). "
                "Strict update-branch merge requires re-review."
            )

    pull_request_raw = delivery.get("pull_request")
    pull_request = pull_request_raw if isinstance(pull_request_raw, dict) else {}
    head_ref_oid = str(pull_request.get("head_sha") or "").strip()
    merge_commit = str(pull_request.get("merge_commit") or "").strip()
    if head_ref_oid != approved_head:
        display_sha = head_ref_oid[:8] if head_ref_oid else "unresolved"
        raise SystemExit(
            f"Cannot finalize task {task_id}: merged PR headRefOid ({display_sha}) "
            f"differs from reviewer-approved head ({approved_head[:8]}). "
            "Immutable approved-head PR provenance failed closed."
        )

    delivery["approved_head"] = approved_head
    delivery["verified_head"] = current_sha
    delivery["pr_head_ref_oid"] = head_ref_oid
    if merge_commit:
        delivery["pr_merge_commit"] = merge_commit
    delivery["recorded_at"] = timestamp
    task["status"] = "done"
    task["terminal_outcome"] = "completed"
    task["last_update"] = timestamp
    task["next"] = message
    task["delivery"] = delivery
    task.pop("waiting_for", None)
    settle_transition_worker_handoffs(
        state,
        task_id,
        participants={canonical_agent_name(task.get("owner")), canonical_agent_name(task.get("reviewer"))},
        timestamp=timestamp,
    )
    archive_terminal_task_from_state(state, task, archived_at=timestamp)
    append_log(
        {
            "ts": timestamp,
            "agent": actor,
            "type": "done",
            "task_id": task_id,
            "message": message,
            "delivery": delivery,
        }
    )


def command_supersede(state: dict[str, Any], args: list[str]) -> None:
    if len(args) < 2:
        raise SystemExit("Usage: supersede <task-id> <message> [replacement-task-id]")
    task_id, message = args[0], args[1]
    replacement_task_id = args[2].strip() if len(args) > 2 and args[2].strip() else ""
    actor = current_actor_validated()
    task = get_task(state, task_id)
    if task is None:
        raise SystemExit(f"Unknown task: {task_id}")
    owner = canonical_agent_name(task.get("owner"))
    reviewer = canonical_agent_name(task.get("reviewer"))
    if actor not in {owner, reviewer}:
        raise SystemExit(f"Only the owner ({owner}) or reviewer ({reviewer}) can supersede {task_id}")
    # Supersede also archives a terminal record, so it cannot erase a declared
    # required-delivery obligation.
    guard_cross_repo_delivery_gate(state, task)
    obligation_reason = task_unresolved_board_obligation_reason(
        task,
        state=state,
        allow_worker_blockers=True,
        allow_dependency_blockers=True,
    )
    if obligation_reason:
        raise SystemExit(
            f"Cannot supersede {task_id}: unresolved obligation ({obligation_reason})."
        )
    timestamp = iso_now()
    task["status"] = "done"
    task["terminal_outcome"] = TASK_TERMINAL_SUPERSEDED
    task["last_update"] = timestamp
    task["next"] = message
    if replacement_task_id:
        task["superseded_by"] = replacement_task_id
    task.pop("waiting_for", None)
    resolve_worker_only_blockers(
        state, task_id, timestamp=timestamp, allow_dependency_kind=True
    )
    settle_transition_worker_handoffs(
        state,
        task_id,
        participants={owner, reviewer},
        timestamp=timestamp,
        include_other_workers=True,
    )
    archive_terminal_task_from_state(state, task, archived_at=timestamp)
    append_log(
        {
            "ts": timestamp,
            "agent": actor,
            "type": "superseded",
            "task_id": task_id,
            "message": message,
            **({"replacement_task_id": replacement_task_id} if replacement_task_id else {}),
        }
    )


def pre_review_binding(task: dict[str, Any]) -> dict[str, Any] | None:
    """Only a verified, open submission can receive a provisional review."""
    sub = task.get("review_submission")
    if (not isinstance(sub, dict) or sub.get("merged_at") or sub.get("merge_commit")
            or task.get("approved_head") or task.get("merge_route") or task.get("status") != "review"):
        return None
    # A queue failure can revoke the earlier signature even when a legacy
    # record has no merge_route. Recovery must wait for fresh, green CI.
    if (task.get("review_gate_refresh_pending") or task.get("review_gate_revocations")
            or task.get("last_approved_head") == sub.get("remote_sha")):
        return None
    binding = {key: sub.get(key) for key in ("remote_sha", "pr_number", "verified_at")}
    binding.update(owner=task.get("owner"), reviewer=task.get("reviewer"))
    return binding if all(binding.values()) else None


def current_pre_review(task: dict[str, Any]) -> dict[str, Any] | None:
    note = task.get("pre_review")
    binding = pre_review_binding(task)
    if (binding and isinstance(note, dict) and note.get("binding") == binding
            and note.get("message") and note.get("at")):
        return note
    return None


def command_pre_review(state: dict[str, Any], args: list[str]) -> None:
    if len(args) != 3 or not args[1].strip() or not args[2].strip():
        raise SystemExit("Usage: pre_review <task-id> <submitted-sha> <findings>")
    _record_review(state, [args[0], args[2].strip()], preliminary_head=args[1])


def command_approve(state: dict[str, Any], args: list[str]) -> None:
    _record_review(state, args)


def _record_review(state: dict[str, Any], args: list[str], *, preliminary_head: str | None = None) -> None:
    if len(args) < 2:
        raise SystemExit("Usage: approve <task-id> <message>")
    task_id, message = args[0], args[1]
    actor = current_actor_validated()
    task = get_task(state, task_id)
    if task is None:
        raise SystemExit(f"Unknown task: {task_id}")
    owner = canonical_agent_name(task.get("owner"))
    reviewer = canonical_agent_name(task.get("reviewer"))
    if owner and reviewer and owner == reviewer:
        raise SystemExit(f"Owner ({owner}) and reviewer ({reviewer}) must be separate identities for task {task_id}")
    independence_reason = review_independence_block_reason(owner, reviewer)
    if independence_reason:
        raise SystemExit(
            f"Cannot approve task {task_id}: {independence_reason}。未記錄任何 approval。"
        )
    if task.get("reviewer") != actor:
        raise SystemExit(f"Only the reviewer ({task.get('reviewer')}) can approve {task_id}")
    # Same policy the dispatcher applies when it decides who may be woken for a
    # review. Without it, a reviewer the policy excludes could still land the
    # approval by hand, and the approval -- not the dispatch -- is the thing the
    # merge gate trusts.
    #
    # An approval is always a new signature, never the preservation of one, so
    # the pinned-head exemption does not apply. A task that already carries an
    # `approved_head` and was reopened is exactly where it would otherwise: the
    # freeze would let an excluded reviewer sign the *next* approval on the
    # strength of the previous one.
    reviewer_block_reason = role_provider_assignment_block_reason(
        task.get("reviewer"), role="reviewer", task=task, grants_new_authority=True
    )
    if reviewer_block_reason:
        raise SystemExit(
            f"Cannot approve task {task_id}: reviewer {task.get('reviewer')} 不符合 role/provider "
            f"審查政策（{reviewer_block_reason}）。未記錄任何 approval。"
        )
    if task.get("status") != "review":
        raise SystemExit(f"{task_id} must be in review before it can move to review_approved")
    # The same gate that refuses submission refuses the signature: a human or
    # independent gate raised while the task sat in review is not cleared by an
    # automated reviewer approving the head.
    gate_reason = task_review_gate_obligation_hold_reason(
        task, state=state, ignore_designated_review_handoff_for=actor
    )
    if gate_reason:
        raise SystemExit(f"Cannot approve task {task_id}: {gate_reason}. No approval was recorded.")
    designated_review_handoffs = _designated_reviewer_submission_handoffs(
        task, state, acting_reviewer=actor
    )
    clear_historical_waiting_for = waiting_for_is_historical_resolved_pointer(
        task, state, ignore_designated_review_handoff_for=actor
    )

    # B20: the approved head is the whole basis of the post-review freeze.
    # command_done and both supervisor dispatch gates are guarded by
    # `if approved_head:`, so approving without recording one silently disables
    # the freeze for that task instead of failing closed. Resolve it *before*
    # any mutation, so an unresolvable head aborts the approval outright rather
    # than leaving the task review_approved-but-unfrozen.
    try:
        approved_sha = resolve_task_sha(task_id, force_refresh=True)
    except Exception as exc:
        raise SystemExit(
            f"Cannot approve task {task_id}: unable to resolve the branch HEAD to freeze ({exc}). "
            "Integrity gate failed closed; no approval was recorded."
        ) from exc

    submission = task.get("review_submission")
    submitted_sha = (
        str(submission.get("remote_sha") or "").strip()
        if isinstance(submission, dict)
        else ""
    )

    if not approved_sha:
        approved_sha = resolve_immutable_merged_task_sha(task)

    if not approved_sha:
        raise SystemExit(
            f"Cannot approve task {task_id}: branch HEAD could not be resolved, so the "
            "reviewer-approved commit cannot be frozen. Push the task branch (or open its PR) "
            "and approve again. No approval was recorded."
        )

    if not submitted_sha or submitted_sha != approved_sha:
        display_submitted = submitted_sha[:8] if submitted_sha else "missing"
        raise SystemExit(
            f"Cannot approve task {task_id}: verified review submission SHA "
            f"({display_submitted}) does not match current remote task head "
            f"({approved_sha[:8]}). The owner must run task_finalize.sh again so the "
            "exact PR head is re-submitted for review. No approval was recorded."
        )

    # B20: approved_head is immutable for the lifetime of one approval. Every
    # transition back to `review` (handoff, reopen, re_review, and the
    # supervisor's head-drift demotion) pops it, so a task sitting in `review`
    # while still carrying an approved_head is inconsistent state. Refuse to
    # overwrite the earlier freeze silently.
    existing_head = task.get("approved_head")
    if existing_head and existing_head != approved_sha:
        raise SystemExit(
            f"Cannot approve task {task_id}: it still carries an uncleared approved head "
            f"({existing_head[:8]}) while the branch is now at {approved_sha[:8]}. "
            f"Run `re_review {task_id} <reason>` to clear the stale freeze first. "
            "No approval was recorded."
        )

    # Independence of the owner is not independence of the work. The reviewer
    # has to share no account pool with any source author of the exact head,
    # with its genuine submitter or with the owner, and those authors are read
    # from Git again here rather than taken from the board's record.
    source_reason = review_source_independence_block_reason(task, actor, approved_sha)
    if source_reason:
        raise SystemExit(
            f"Cannot approve task {task_id}: {source_reason}. No approval was recorded."
        )

    # Required CI terminal success check on exact head
    try:
        pr_status, ci_status = task_pr_ci_status(
            task_id, task=task, expected_head=approved_sha, max_age_seconds=0,
        )
    except Exception as exc:
        raise SystemExit(
            f"Cannot approve task {task_id}: unable to check PR CI status ({exc}). "
            "Integrity gate failed closed; no approval was recorded."
        ) from exc
    if preliminary_head is not None:
        binding = pre_review_binding(task)
        if (not binding or preliminary_head != approved_sha or pr_status != "OPEN"
                or ci_status != "pending" or current_pre_review(task)):
            raise SystemExit("Pre-review requires a fresh, verified open head with pending CI. "
                             "If CI finished, re-check the result before approve or reopen.")
        timestamp = iso_now()
        task["pre_review"] = {"binding": binding, "message": message, "at": timestamp}
        if clear_historical_waiting_for:
            task.pop("waiting_for", None)
        task["last_update"] = timestamp
        append_log({"ts": timestamp, "agent": actor, "type": "pre_review", "task_id": task_id,
                    "head": approved_sha, "message": message})
        return
    if ci_status != "success" or pr_status not in {"OPEN", "MERGED"}:
        raise SystemExit(
            f"Cannot approve task {task_id}: required CI status is '{ci_status}' "
            f"(exact head {approved_sha[:8]} must have all required CI terminal success before approval). "
            "No approval was recorded."
        )

    timestamp = iso_now()
    task["status"] = "review_approved"
    if clear_historical_waiting_for:
        task.pop("waiting_for", None)
    task["last_update"] = timestamp
    task["next"] = message
    task.pop("last_reopened_by", None)
    task["approved_head"] = approved_sha
    # B21: `approved_head` is the *live* freeze and every return-to-review pops it.
    # `last_approved_head` is the durable record of the last commit a reviewer
    # actually stamped: it is never popped, so `restore_approved` can re-freeze a
    # spurious supervisor downgrade without the owner getting to name the head.
    # The reviewer who signed it is recorded with it: a restore re-grants that
    # signature, not one from whoever is assigned to review later.
    task["last_approved_head"] = approved_sha
    task["last_approved_by"] = actor

    review_notes = parse_delimited_env("REVIEW_NOTES_ZH")
    if review_notes:
        task["review_notes_zh"] = review_notes

    review_file = os.environ.get("REVIEW_FILE", "").strip()
    if review_file:
        task["review_file"] = review_file

    settle_transition_worker_handoffs(state, task_id, participants={actor}, timestamp=timestamp)
    for handoff in designated_review_handoffs:
        handoff["status"] = "done"
        handoff["resolved_at"] = timestamp
    ensure_review_finalize_handoff(
        state,
        task,
        from_agent=actor,
        timestamp=timestamp,
        message=message,
    )
    append_log({"ts": timestamp, "agent": actor, "type": "review_approved", "task_id": task_id, "message": message})


def command_sync(state: dict[str, Any], _args: list[str]) -> None:
    if _args:
        if len(_args) != 2 or _args[0] != "--review-gate-task":
            raise SystemExit("Usage: sync [--review-gate-task <task-id>]")
        task = get_task(state, _args[1])
        if task is None:
            raise SystemExit(f"Unknown task: {_args[1]}")
        task["review_gate_reasserted_at_ts"] = datetime.now(UTC).timestamp()
        task["review_gate_reasserted_at"] = iso_now()
    # A child PR can change on GitHub without changing the board. Refreshing
    # declarations is therefore the explicit polling path; a blocked -> ready
    # transition records a supervisor wake for the owner finalize lane.
    for task in state.get("tasks", []):
        if cross_repo_delivery_requirements(status_runtime_config(), task):
            refresh_cross_repo_delivery_gate(state, task)



def command_archive_migrate(state: dict[str, Any], _args: list[str]) -> None:
    actor = current_actor_validated()
    archived_at = iso_now()
    # Evaluate all candidates before archiving any one of them, preserving
    # batch atomicity when a required consumer delivery is still unresolved.
    for task in list(state.get("tasks", [])):
        if is_terminal_task(task) and cross_repo_delivery_requirements(status_runtime_config(), task):
            guard_cross_repo_delivery_gate(state, task)
    archived_ids = archive_terminal_tasks_in_state(state, archived_at=archived_at)
    append_log(
        {
            "ts": archived_at,
            "agent": actor,
            "type": "archive_migrate",
            "message": f"Archived {len(archived_ids)} terminal tasks from ai-status.json.",
            "task_ids": archived_ids,
        }
    )


class ArchiveRecoveryPreview(SystemExit):
    """`archive_recovery_apply` without `--confirm`: plan printed, nothing written.

    Raised rather than returned so `main()` unwinds before `sync_all()`. A
    preview that still advanced `_status_write_revision` would invalidate the
    baseline of the very batch it just previewed, and the operator's next run
    with `--confirm` would fail closed on drift the preview itself caused.
    """


class ArchiveRecoveryInvalidationPreview(SystemExit):
    """`archive_recovery_invalidate` without `--confirm`: preview printed, nothing written.

    Raised rather than returned so `main()` unwinds before `sync_all()`.
    """


ARCHIVE_RECOVERY_USAGE = (
    "Usage: archive_recovery_apply --batch <file> --maintenance-hold <hold-file> "
    "[--checkpoint <file>] [--confirm]"
)

# The maintenance hold is a document, not a reference string: it has to bind a
# declared dispatch pause and the reviewer's approval to this batch's hash.
RECOVERY_MAINTENANCE_HOLD_TYPE = "task_history_recovery_maintenance_hold"


def _recovery_planner_module():
    """Import the planner that produced the batch, lazily and path-scoped.

    The planner is a tool under `scripts/orchestrator`, not part of this
    writer's import surface, and only this command needs it. Reading its
    constants instead of restating them here is the point: a second copy of
    the batch schema is exactly how an apply path drifts away from the planner
    that feeds it.
    """

    planner_dir = Path(__file__).resolve().parent / "orchestrator"
    if str(planner_dir) not in sys.path:
        sys.path.append(str(planner_dir))
    import backfill_task_archive_snapshots

    return backfill_task_archive_snapshots


def _parse_archive_recovery_args(args: list[str]) -> dict[str, Any]:
    parsed: dict[str, Any] = {
        "batch": "",
        "maintenance_hold": "",
        "checkpoint": "",
        "confirm": False,
    }
    flags = {
        "--batch": "batch",
        "--maintenance-hold": "maintenance_hold",
        "--checkpoint": "checkpoint",
    }
    index = 0
    while index < len(args):
        token = args[index]
        if token == "--confirm":
            parsed["confirm"] = True
            index += 1
            continue
        key = flags.get(token)
        if key is None or index + 1 >= len(args):
            raise SystemExit(ARCHIVE_RECOVERY_USAGE)
        parsed[key] = args[index + 1]
        index += 2
    return parsed


def _archive_recovery_git(repo: Path, *args: str) -> tuple[int, str]:
    """Run one read-only git command, returning (returncode, stdout).

    Returns a non-zero code rather than raising for every failure mode --
    missing repo, missing git, timeout -- because every one of them means the
    same thing to the caller: the pinned evidence could not be re-verified, so
    the batch is refused.
    """

    try:
        result = subprocess.run(
            ["git", "-C", str(repo), *args],
            capture_output=True,
            text=True,
            check=False,
            timeout=30,
        )
    except (OSError, subprocess.SubprocessError):
        return 1, ""
    return result.returncode, result.stdout.strip()


def _archive_recovery_hold(
    hold_value: str, *, batch_sha256: str, recovery_reviewer: str, actor: str
) -> tuple[Path, str, dict[str, Any]]:
    """Load the maintenance hold, or refuse before anything is written.

    A free-text hold reference proves nothing: it is a string the applying
    worker types. This wants a document that is bound to *this* batch by hash,
    that declares dispatch actually paused, that has not expired, and that
    carries the reviewer's approval of the same hash -- from someone other than
    the actor about to write. Without that binding a hold approved for an
    earlier, more conservative batch would authorise this one.
    """

    hold_path = Path(hold_value).expanduser()
    try:
        payload = json.loads(hold_path.read_text(encoding="utf-8"))
        raw = hold_path.read_bytes()
    except (OSError, json.JSONDecodeError) as exc:
        raise SystemExit(
            f"Maintenance hold unreadable ({hold_path}): {exc}. --maintenance-hold "
            "takes the path to a hold document, not a free-text reference. "
            "Nothing was written."
        ) from exc
    hold_sha256 = hashlib.sha256(raw).hexdigest()

    problems: list[str] = []
    if not isinstance(payload, dict):
        raise SystemExit("Maintenance hold must be a JSON object; nothing was written.")
    if str(payload.get("type") or "") != RECOVERY_MAINTENANCE_HOLD_TYPE:
        problems.append(f"type must be {RECOVERY_MAINTENANCE_HOLD_TYPE!r}")
    for field in ("hold_id", "declared_by", "declared_at", "expires_at", "scope"):
        if not str(payload.get(field) or "").strip():
            problems.append(f"missing {field}")
    if payload.get("dispatch_paused") is not True:
        problems.append(
            "dispatch_paused must be true: a hold that does not assert dispatch is "
            "paused is not a hold"
        )
    if str(payload.get("batch_sha256") or "") != batch_sha256:
        problems.append(
            f"batch_sha256 {payload.get('batch_sha256')!r} is not this batch "
            f"({batch_sha256})"
        )

    expires_at = _archive_recovery_parse_utc(payload.get("expires_at"))
    declared_at = _archive_recovery_parse_utc(payload.get("declared_at"))
    now = datetime.now(UTC)
    if str(payload.get("expires_at") or "").strip() and expires_at is None:
        problems.append(f"expires_at {payload.get('expires_at')!r} is not a UTC timestamp")
    elif expires_at is not None and expires_at <= now:
        problems.append(f"the hold expired at {payload.get('expires_at')}; it is no longer held")
    if str(payload.get("declared_at") or "").strip() and declared_at is None:
        problems.append(f"declared_at {payload.get('declared_at')!r} is not a UTC timestamp")
    elif declared_at is not None and declared_at > now:
        problems.append(f"declared_at {payload.get('declared_at')} is in the future")

    approval = payload.get("batch_approval")
    approval = approval if isinstance(approval, dict) else {}
    if not approval:
        problems.append("carries no batch_approval")
    else:
        approver = str(approval.get("reviewer") or "").strip()
        if approver != recovery_reviewer:
            problems.append(
                f"batch_approval.reviewer {approver!r} is not the batch reviewer "
                f"{recovery_reviewer!r}"
            )
        if approver and approver == actor:
            problems.append(
                f"{actor} cannot both approve and apply this batch"
            )
        if str(approval.get("approved_batch_sha256") or "") != batch_sha256:
            problems.append(
                "batch_approval.approved_batch_sha256 approves a different batch "
                f"({approval.get('approved_batch_sha256')!r})"
            )
        for field in ("approved_at", "source"):
            if not str(approval.get(field) or "").strip():
                problems.append(f"batch_approval is missing {field}")

    if problems:
        raise SystemExit(
            f"Maintenance hold refused ({hold_path}); nothing was written: "
            + "; ".join(problems)
        )
    return hold_path, hold_sha256, payload


def _archive_recovery_parse_utc(value: Any) -> datetime | None:
    raw = str(value or "").strip()
    if not raw:
        return None
    try:
        parsed = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return None
    if parsed.tzinfo is None:
        return None
    return parsed.astimezone(UTC)


def _archive_snapshot_digests() -> dict[str, str]:
    if not ARCHIVE_TASKS_DIR.exists():
        return {}
    return {
        path.stem: hashlib.sha256(path.read_bytes()).hexdigest()
        for path in sorted(ARCHIVE_TASKS_DIR.glob("*.json"))
    }


def _archive_recovery_baseline_drift(
    state: dict[str, Any], baseline: dict[str, Any]
) -> list[str]:
    """Return every way the live baseline no longer matches the planned one.

    This is the compare half of the compare-and-swap. It runs inside the
    canonical status lock against state that was loaded inside that lock, so a
    concurrent writer either finished before the load (and is seen here) or
    cannot start until this transaction commits.

    Every input the plan was derived from is re-checked, not just the ones that
    are cheap to compare. The board revision can stay put while the board bytes
    move; the evidence ref can move under a batch that still names its old
    commit; and the inventory and authorization documents that decided which
    ids are in scope can be edited after the plan was reviewed.
    """

    problems: list[str] = []

    expected_revision = str(baseline.get("board_revision") or "").strip()
    actual_revision = str(state.get("_status_write_revision") or "").strip()
    if not expected_revision:
        problems.append("batch carries no baseline board_revision")
    elif expected_revision != actual_revision:
        problems.append(
            f"board revision moved ({expected_revision} -> {actual_revision or 'unset'})"
        )

    expected_board = str(baseline.get("board_sha256") or "").strip()
    actual_board = (
        hashlib.sha256(STATUS_FILE.read_bytes()).hexdigest()
        if STATUS_FILE.exists()
        else None
    )
    if not expected_board:
        problems.append("batch carries no baseline board_sha256")
    elif expected_board != actual_board:
        problems.append(f"board bytes moved ({expected_board} -> {actual_board})")

    # Derived from ARCHIVE_TASKS_DIR rather than bound as its own module global:
    # the tests that relocate this module's archive root rebind that one name,
    # and a second root would silently keep pointing at the live archive.
    index_file = ARCHIVE_TASKS_DIR.parent / "index.json"
    expected_index = baseline.get("archive_index_sha256")
    actual_index = (
        hashlib.sha256(index_file.read_bytes()).hexdigest()
        if index_file.exists()
        else None
    )
    if expected_index != actual_index:
        problems.append(f"archive index digest moved ({expected_index} -> {actual_index})")

    expected_digests = baseline.get("archive_snapshot_digests") or {}
    actual_digests = _archive_snapshot_digests()
    if expected_digests != actual_digests:
        missing = sorted(set(expected_digests) - set(actual_digests))
        added = sorted(set(actual_digests) - set(expected_digests))
        changed = sorted(
            task_id
            for task_id in set(expected_digests) & set(actual_digests)
            if expected_digests[task_id] != actual_digests[task_id]
        )
        problems.append(
            f"archive snapshots moved (missing={missing}, added={added}, changed={changed})"
        )

    repo_raw = str(baseline.get("repo") or "").strip()
    ref = str(baseline.get("ref") or "").strip()
    expected_commit = str(baseline.get("ref_commit") or "").strip()
    if not repo_raw or not ref or not expected_commit:
        problems.append("batch carries no pinned repo/ref/ref_commit for its evidence")
    else:
        code, actual_commit = _archive_recovery_git(Path(repo_raw), "rev-parse", ref)
        if code != 0 or not actual_commit:
            problems.append(
                f"cannot resolve {ref!r} in {repo_raw}; the pinned evidence ref is "
                "no longer verifiable"
            )
        elif actual_commit != expected_commit:
            problems.append(f"evidence ref moved ({ref}: {expected_commit} -> {actual_commit})")

    for label, path_key, digest_key in (
        ("inventory", "inventory_path", "inventory_sha256"),
        ("authorization", "authorization_path", "authorization_sha256"),
    ):
        source_raw = str(baseline.get(path_key) or "").strip()
        expected_digest = str(baseline.get(digest_key) or "").strip()
        if not source_raw or not expected_digest:
            problems.append(f"batch carries no {label} provenance ({path_key}/{digest_key})")
            continue
        source = Path(source_raw)
        if not source.is_file():
            problems.append(
                f"{label} source is gone ({source_raw}); its hash can no longer be checked"
            )
            continue
        actual_digest = hashlib.sha256(source.read_bytes()).hexdigest()
        if actual_digest != expected_digest:
            problems.append(
                f"{label} source drifted ({source_raw}: {expected_digest} -> {actual_digest})"
            )
    return problems


def _archive_recovery_evidence_drift(
    archive_entries: list[dict[str, Any]], baseline: dict[str, Any]
) -> list[str]:
    """Re-verify each reconstructed-done merge against the pinned ref, in the lock.

    The planner proved these merges when it graded the batch. Between then and
    now the batch file travelled through a review, so the writer re-derives the
    one claim that turns a placeholder into terminal history: that local git,
    on the commit the baseline pins, really contains the merge this record is
    reconstructed from, that the merge commit actually delivered this task, and
    that candidate/local_merge metadata has not been tampered with.
    """

    if not archive_entries:
        return []
    repo_raw = str(baseline.get("repo") or "").strip()
    ref_commit = str(baseline.get("ref_commit") or "").strip()
    if not repo_raw or not ref_commit:
        return ["batch carries no pinned repo/ref_commit to re-verify merges against"]

    repo = Path(repo_raw)
    planner = _recovery_planner_module()
    problems: list[str] = []
    for entry in archive_entries:
        task_id = str(entry.get("task_id") or "").strip()
        evidence = (
            ((entry.get("record") or {}).get("history_recovery") or {}).get("evidence")
            or {}
        )
        local_merge = evidence.get("local_merge")
        if not isinstance(local_merge, dict):
            problems.append(f"{task_id}: record carries no local_merge evidence dict")
            continue
        merge_commit = str(local_merge.get("merge_commit") or "").strip()
        if not merge_commit:
            problems.append(f"{task_id}: no local merge commit to re-verify")
            continue

        code, _ = _archive_recovery_git(
            repo, "merge-base", "--is-ancestor", merge_commit, ref_commit
        )
        if code != 0:
            problems.append(
                f"{task_id}: merge commit {merge_commit[:12]} is not contained in the "
                f"pinned ref {ref_commit[:12]}"
            )
            continue

        code, subject = _archive_recovery_git(
            repo, "log", "-1", "--format=%s", merge_commit
        )
        code_date, commit_date = _archive_recovery_git(
            repo, "log", "-1", "--format=%cI", merge_commit
        )
        if code != 0 or not subject:
            problems.append(
                f"{task_id}: cannot read commit subject for {merge_commit[:12]}"
            )
            continue

        form = planner.subject_delivers(subject, task_id)
        if form is None:
            problems.append(
                f"{task_id}: merge commit {merge_commit[:12]} subject {subject!r} does not "
                f"deliver this task"
            )
            continue

        if local_merge.get("subject") != subject:
            problems.append(
                f"{task_id}: local_merge subject {local_merge.get('subject')!r} does not "
                f"match git commit subject {subject!r}"
            )
        if local_merge.get("delivery_form") != form:
            problems.append(
                f"{task_id}: local_merge delivery_form {local_merge.get('delivery_form')!r} "
                f"does not match git {form!r}"
            )
        if commit_date and local_merge.get("merged_at") != commit_date:
            problems.append(
                f"{task_id}: local_merge merged_at {local_merge.get('merged_at')!r} "
                f"does not match git {commit_date!r}"
            )

        candidates = evidence.get("candidates") or []
        declared = {
            c["merge_commit"]
            for c in candidates
            if isinstance(c, dict) and c.get("merge_commit")
        }
        if declared and merge_commit not in declared:
            problems.append(
                f"{task_id}: candidate merge commit mismatch ({merge_commit[:12]} not in "
                f"declared candidates)"
            )

        actual_merge = planner.find_merge_evidence(repo, task_id, ref_commit)
        if actual_merge is None:
            problems.append(
                f"{task_id}: no merge evidence found in git on {ref_commit[:12]}"
            )
        elif actual_merge.get("merge_commit") != merge_commit:
            problems.append(
                f"{task_id}: record merge commit {merge_commit[:12]} disagrees with git "
                f"merge evidence {str(actual_merge.get('merge_commit'))[:12]}"
            )

    return problems


def _is_same_or_alias(path1: Path, path2: Path) -> bool:
    try:
        if path1.exists() and path2.exists():
            if os.path.samefile(path1, path2):
                return True
        if path1.resolve() == path2.resolve():
            return True
    except (OSError, ValueError):
        pass
    return False


def _validate_checkpoint_destination(
    checkpoint_path: Path,
    *,
    batch_path: Path | None = None,
    hold_path: Path | None = None,
    baseline: dict[str, Any] | None = None,
) -> list[str]:
    problems: list[str] = []
    archive_root = ARCHIVE_TASKS_DIR.parent
    # Every directory `sync_all` owns.  A checkpoint landing anywhere in here
    # is either destroyed by the next sync or destroys a managed output; both
    # lose the receipt, so neither is allowed to reach the write stage.
    protected_dirs: list[tuple[str, Path]] = [
        ("archive directory", ARCHIVE_TASKS_DIR),
        ("docs-site mirror directory", DOCS_SITE_DIR),
    ]
    try:
        chk_res = checkpoint_path.resolve()
        archive_root_res = archive_root.resolve()
        matched_dir = False
        for label, protected_dir in protected_dirs:
            dir_res = protected_dir.resolve()
            if chk_res == dir_res or chk_res.is_relative_to(dir_res):
                problems.append(
                    f"checkpoint path {checkpoint_path} is inside {label} {protected_dir}"
                )
                matched_dir = True
        if not matched_dir and chk_res == (archive_root_res / "index.json").resolve():
            problems.append(
                f"checkpoint path {checkpoint_path} targets archive index ({archive_root / 'index.json'})"
            )
    except (OSError, ValueError) as exc:
        problems.append(f"cannot resolve checkpoint path {checkpoint_path}: {exc}")
        return problems

    protected_named: list[tuple[str, Path]] = [
        ("canonical board", STATUS_FILE),
        ("canonical lock", STATUS_FILE.with_name(f"{STATUS_FILE.name}.lock")),
        ("canonical log", LOG_FILE),
        ("canonical current-work", CURRENT_WORK_FILE),
        # `sync_all` rewrites these on every canonical transaction, including
        # this one.  Accepting either as a checkpoint means the command
        # returns having replaced a managed output and lost its own receipt.
        ("dashboard bundle", DASHBOARD_BUNDLE_FILE),
        ("orchestrator state", ORCHESTRATOR_STATE_FILE),
        ("approval queue", APPROVAL_QUEUE_FILE),
        ("planning state", PLANNING_STATE_FILE),
        ("archive index", archive_root / "index.json"),
    ]
    # The published mirrors, by name and therefore by inode. The directory
    # check above only sees paths that *spell* their way into `docs-site/`;
    # `Path.resolve()` follows symlinks but cannot follow a hard link, because
    # a hard link is not a reference to a path, it is a second directory entry
    # for the same file. A checkpoint hard-linked to a mirror from anywhere on
    # the same filesystem therefore resolves outside the directory while still
    # being the mirror, and the final receipt write truncates it.
    for source, mirror in docs_site_mirror_pairs():
        protected_named.append((f"docs-site mirror of {source.name}", mirror))
    if batch_path is not None:
        protected_named.append(("recovery batch", batch_path))
    if hold_path is not None:
        protected_named.append(("maintenance hold", hold_path))

    if baseline:
        provenance = baseline.get("provenance_sources") or {}
        if isinstance(provenance, dict):
            for label, item in provenance.items():
                if isinstance(item, dict) and item.get("path"):
                    protected_named.append(
                        (f"provenance source ({label})", Path(str(item["path"])))
                    )
        for key in ("inventory_path", "authorization_path"):
            if baseline.get(key):
                protected_named.append((f"baseline {key}", Path(str(baseline[key]))))

    for label, protected_path in protected_named:
        if _is_same_or_alias(checkpoint_path, protected_path):
            problems.append(
                f"checkpoint path {checkpoint_path} aliases protected {label} ({protected_path})"
            )

    if ARCHIVE_TASKS_DIR.is_dir():
        try:
            for snap in ARCHIVE_TASKS_DIR.glob("*.json"):
                if _is_same_or_alias(checkpoint_path, snap):
                    problems.append(
                        f"checkpoint path {checkpoint_path} aliases existing archive snapshot {snap}"
                    )
        except OSError:
            pass

    # Everything else already published under `docs-site/`, so that a mirror
    # added to the dashboard later is covered by inode from its first sync
    # rather than from whenever someone remembers this gate exists.
    already_named = {mirror for _, mirror in docs_site_mirror_pairs()}
    if DOCS_SITE_DIR.is_dir():
        try:
            for published in DOCS_SITE_DIR.rglob("*"):
                if published in already_named or not published.is_file():
                    continue
                if _is_same_or_alias(checkpoint_path, published):
                    problems.append(
                        f"checkpoint path {checkpoint_path} aliases published "
                        f"docs-site file {published}"
                    )
        except OSError:
            pass

    return problems


def command_archive_recovery_apply(state: dict[str, Any], args: list[str]) -> None:
    """Apply a reviewed task-history recovery batch inside the canonical lock.

    The batch is planned offline by
    `scripts/orchestrator/backfill_task_archive_snapshots.py`; this is its only
    writer, and it deliberately reuses the existing archive writer and the
    enclosing `status_write_transaction()` rather than opening its own. That
    also means it must never re-enter the lock: `main()` already holds it.

    Four honesty properties matter more than convenience here:

    * **Admission is re-derived, never assumed.** Between planning and applying,
      the batch is a JSON file anyone can edit, so the planner's own validator
      is re-run here on the whole document: evidence tier, gaps, attestations,
      provenance, record shape and record identity all have to hold again.
    * **All or nothing.** A batch is one reviewed unit. Any planning refusal,
      any drift, any conflicting id refuses the entire document before a single
      byte is written -- never just the entry that failed.
    * **Fail closed on drift.** The batch is valid only against the board
      revision and bytes, archive index, per-snapshot digests, evidence ref and
      source documents it was planned from, and only under a maintenance hold
      bound to this batch's hash.
    * **No rollback theatre.** Archive snapshots are separate files; the board
      is one document written by the enclosing transaction. That is not one
      atomic unit, so every checkpoint reports what was read back from disk --
      not what this function believes it staged -- and says plainly that
      nothing was rolled back.
    """

    actor = current_actor_validated()
    parsed = _parse_archive_recovery_args(args)
    if not parsed["batch"] or not str(parsed["maintenance_hold"]).strip():
        raise SystemExit(ARCHIVE_RECOVERY_USAGE)

    planner = _recovery_planner_module()
    batch_path = Path(parsed["batch"]).expanduser()
    try:
        batch_bytes = batch_path.read_bytes()
        batch = json.loads(batch_bytes.decode("utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise SystemExit(f"Recovery batch unreadable: {exc}") from exc
    batch_sha256 = hashlib.sha256(batch_bytes).hexdigest()

    baseline = batch.get("baseline") if isinstance(batch.get("baseline"), dict) else {}

    checkpoint_raw = str(parsed["checkpoint"]).strip()
    if checkpoint_raw:
        chk_dest_problems = _validate_checkpoint_destination(
            Path(checkpoint_raw).expanduser(),
            batch_path=batch_path,
            hold_path=Path(parsed["maintenance_hold"]).expanduser(),
            baseline=baseline,
        )
        if chk_dest_problems:
            raise SystemExit(
                "Recovery checkpoint refused; protected path cannot be overwritten: "
                + "; ".join(chk_dest_problems)
            )

    # The planner's validator is the admission gate, re-run here on the whole
    # document. Anything it refuses refuses the batch: there is no partial
    # admission, and no entry is examined on its own merits.
    admission = planner.validate_recovery_batch(batch, for_apply=True)
    if admission:
        raise SystemExit(
            "Recovery batch refused; nothing was written: " + "; ".join(admission)
        )

    # The recovery pair is validated the loud way, before anything is staged.
    # `ensure_agent()` further down the write path is deliberately tolerant so
    # that loading a corrupt board still works, which means an unknown name in
    # a hand-edited batch would otherwise be registered rather than refused.
    actors = batch.get("recovery_actors") if isinstance(batch.get("recovery_actors"), dict) else {}
    declared_owner = str(actors.get("owner") or "").strip()
    declared_reviewer = str(actors.get("reviewer") or "").strip()
    recovery_owner = resolve_actor_reference(declared_owner, field="recovery owner")
    recovery_reviewer = resolve_actor_reference(declared_reviewer, field="recovery reviewer")
    if (recovery_owner, recovery_reviewer) != (declared_owner, declared_reviewer):
        raise SystemExit(
            "Recovery batch must name canonical actors "
            f"({declared_owner!r}, {declared_reviewer!r} resolve to "
            f"{recovery_owner!r}, {recovery_reviewer!r}); nothing was written."
        )

    entries = [item for item in (batch.get("entries") or []) if isinstance(item, dict)]
    for entry in entries:
        t_id = str(entry.get("task_id") or "").strip()
        rec_ev = (
            ((entry.get("record") or {}).get("history_recovery") or {}).get("evidence")
            or {}
        )
        rec_atts = rec_ev.get("attestations")
        if isinstance(rec_atts, dict):
            for att_k, att_v in rec_atts.items():
                if isinstance(att_v, dict) and "verifier" in att_v:
                    v_raw = str(att_v.get("verifier") or "").strip()
                    if v_raw == planner.UNKNOWN_ACTOR:
                        raise SystemExit(
                            f"{t_id}: attestation {att_k} verifier cannot be {planner.UNKNOWN_ACTOR}; nothing was written."
                        )
                    if v_raw:
                        v_res = resolve_actor_reference(
                            v_raw, field=f"{t_id} {att_k} attestation verifier"
                        )
                        if v_res != v_raw:
                            raise SystemExit(
                                f"{t_id}: attestation {att_k} verifier {v_raw!r} resolves to {v_res!r}; nothing was written."
                            )

    hold_path, hold_sha256, hold = _archive_recovery_hold(
        parsed["maintenance_hold"],
        batch_sha256=batch_sha256,
        recovery_reviewer=recovery_reviewer,
        actor=actor,
    )

    baseline = batch.get("baseline") if isinstance(batch.get("baseline"), dict) else {}
    drift = _archive_recovery_baseline_drift(state, baseline)
    if drift:
        raise SystemExit(
            "Recovery batch baseline drifted; nothing was written. Re-plan the "
            "batch against the current baseline: " + "; ".join(drift)
        )

    entries = [item for item in (batch.get("entries") or []) if isinstance(item, dict)]
    conflicts: list[str] = []
    for entry in entries:
        task_id = str(entry.get("task_id") or "").strip()
        if get_task(state, task_id) is not None:
            conflicts.append(f"{task_id}: already on the active board")
        if archived_task_snapshot(task_id) is not None:
            conflicts.append(f"{task_id}: already has an archive snapshot")
    if conflicts:
        raise SystemExit(
            "Recovery batch refused; nothing was written: " + "; ".join(conflicts)
        )

    archive_entries = [
        entry for entry in entries if entry.get("action") == planner.ACTION_ARCHIVE_DONE
    ]
    board_entries = [
        entry
        for entry in entries
        if entry.get("action") == planner.ACTION_BLOCKED_PLACEHOLDER
    ]

    evidence_problems = _archive_recovery_evidence_drift(archive_entries, baseline)
    if evidence_problems:
        raise SystemExit(
            "Recovery batch evidence no longer verifies; nothing was written: "
            + "; ".join(evidence_problems)
        )

    if not parsed["confirm"]:
        print(
            f"PLAN ONLY ({batch_path}): {len(archive_entries)} reconstructed done "
            f"snapshot(s), {len(board_entries)} blocked placeholder(s). Baseline, "
            f"evidence and maintenance hold {hold.get('hold_id')} all match. "
            "Nothing was written; re-run with --confirm."
        )
        raise ArchiveRecoveryPreview(0)

    if not str(parsed["checkpoint"]).strip():
        raise SystemExit(
            "--confirm requires --checkpoint <file>: a multi-file apply must "
            "leave a receipt of exactly what landed. Nothing was written."
        )

    checkpoint_path = Path(parsed["checkpoint"]).expanduser()
    started_at = iso_now()
    archive_ids = [str(entry["task_id"]).strip() for entry in archive_entries]
    board_ids = [str(entry["task_id"]).strip() for entry in board_entries]
    baseline_digests = dict(baseline.get("archive_snapshot_digests") or {})
    # Flipped only by the post-commit read-back below. Until then no checkpoint
    # may claim board persistence, not even a batch with no board rows at all:
    # "nothing to persist" and "persisted" are different receipts.
    board_commit_verified = {"value": False}

    def read_archive_index() -> dict[str, Any]:
        index_path = ARCHIVE_TASKS_DIR.parent / "index.json"
        document: dict[str, Any] = {}
        raw: bytes | None = None
        if index_path.is_file():
            try:
                raw = index_path.read_bytes()
                document = json.loads(raw.decode("utf-8"))
            except (OSError, UnicodeDecodeError, json.JSONDecodeError):
                document = {}
        return {
            "path": str(index_path),
            "exists": index_path.is_file(),
            "sha256": hashlib.sha256(raw).hexdigest() if raw is not None else None,
            "counts": document.get("counts") if isinstance(document, dict) else None,
            "recent_terminal_ids": (
                list(document.get("recent_terminal_ids") or [])
                if isinstance(document, dict)
                else []
            ),
        }

    def read_archive() -> tuple[list[dict[str, Any]], list[str]]:
        """What the archive holds *right now*, read back file by file."""

        index = read_archive_index()
        listed = {str(item) for item in index["recent_terminal_ids"]}
        rows: list[dict[str, Any]] = []
        landed: list[str] = []
        for task_id in archive_ids:
            snapshot_path = ARCHIVE_TASKS_DIR / f"{task_id}.json"
            on_disk = snapshot_path.is_file()
            snapshot = load_archived_snapshot(task_id) if on_disk else None
            rows.append(
                {
                    "task_id": task_id,
                    "snapshot_on_disk": on_disk,
                    "snapshot_sha256": (
                        hashlib.sha256(snapshot_path.read_bytes()).hexdigest()
                        if on_disk
                        else None
                    ),
                    "terminal_status": str((snapshot or {}).get("terminal_status") or "") or None,
                    "listed_in_archive_index": task_id in listed,
                }
            )
            if on_disk:
                landed.append(task_id)
        return rows, landed

    def read_board() -> tuple[list[dict[str, Any]], list[str], dict[str, Any]]:
        """What the canonical board file holds right now, read back from disk."""

        document: dict[str, Any] = {}
        on_disk: dict[str, dict[str, Any]] = {}
        if STATUS_FILE.exists():
            try:
                document = json.loads(STATUS_FILE.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                document = {}
            if isinstance(document, dict):
                on_disk = {
                    str((task or {}).get("id") or "").strip(): task
                    for task in (document.get("tasks") or [])
                    if isinstance(task, dict)
                }
        rows: list[dict[str, Any]] = []
        persisted: list[str] = []
        for task_id in board_ids:
            row = on_disk.get(task_id)
            rows.append(
                {
                    "task_id": task_id,
                    "on_disk": row is not None,
                    "status": str((row or {}).get("status") or "") or None,
                    "non_dispatchable": bool((row or {}).get("non_dispatchable")) if row else None,
                    "history_recovery_present": isinstance(
                        (row or {}).get("history_recovery"), dict
                    ),
                }
            )
            if row is not None:
                persisted.append(task_id)
        return rows, persisted, document

    def write_checkpoint(status: str, detail: str) -> dict[str, Any]:
        """Write the receipt from what is on disk, never from bookkeeping.

        Every field here is a read-back. The difference matters at exactly the
        moment it is hardest to see: `archive_task_snapshot()` writes the
        snapshot file first and the index second, so a failure between them
        leaves a snapshot on disk that this function never got to record. A
        checkpoint built from an in-memory "applied" list would omit it and the
        operator would go looking for a file the receipt says is not there.
        """

        archive_rows, landed = read_archive()
        board_rows, persisted, board_doc = read_board()
        on_disk_revision = (
            str(board_doc.get("_status_write_revision") or "").strip()
            if isinstance(board_doc, dict)
            else None
        )
        expected_revision = str(state.get("_status_write_revision") or "").strip() or None
        payload = {
            "type": "task_history_recovery_checkpoint",
            "status": status,
            "actor": actor,
            "batch_path": str(batch_path),
            "batch_sha256": batch_sha256,
            "batch_generated_at": batch.get("generated_at"),
            "maintenance_hold": {
                "path": str(hold_path),
                "sha256": hold_sha256,
                "hold_id": hold.get("hold_id"),
                "declared_by": hold.get("declared_by"),
                "expires_at": hold.get("expires_at"),
                "approved_by": (hold.get("batch_approval") or {}).get("reviewer"),
                "approval_source": (hold.get("batch_approval") or {}).get("source"),
            },
            "started_at": started_at,
            "finished_at": iso_now(),
            "archive_snapshots_intended": list(archive_ids),
            "archive_readback": archive_rows,
            "applied_archive_snapshots": landed,
            "archive_index": read_archive_index(),
            "board_placeholders_intended": list(board_ids),
            "board_readback": board_rows,
            "board_placeholders_on_disk": persisted,
            "board_revision_expected": expected_revision,
            "board_revision_on_disk": on_disk_revision,
            "board_persistence_verified": (
                board_commit_verified["value"]
                and bool(expected_revision)
                and on_disk_revision == expected_revision
                and (
                    sorted(persisted) == sorted(board_ids)
                    if board_ids
                    else STATUS_FILE.is_file()
                )
            ),
            "board_persisted_by": "enclosing canonical status transaction",
            "rollback_performed": False,
            "detail": detail,
        }
        checkpoint_path.parent.mkdir(parents=True, exist_ok=True)
        checkpoint_path.write_text(
            json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
        )
        return payload

    def survivors_tampered() -> list[str]:
        surviving = _archive_snapshot_digests()
        return sorted(
            task_id
            for task_id, digest in baseline_digests.items()
            if surviving.get(task_id) != digest
        )

    for task_id, entry in zip(archive_ids, archive_entries, strict=True):
        try:
            archive_task_snapshot(
                deepcopy(entry["record"]),
                archived_at=str(entry.get("archived_at") or "").strip() or None,
                recent_limit=task_archive_recent_limit(),
            )
        except Exception as exc:
            receipt = write_checkpoint("partial", f"archive write failed at {task_id}: {exc}")
            raise SystemExit(
                f"Recovery apply stopped at {task_id}: {exc}. "
                f"{len(receipt['applied_archive_snapshots'])} archive snapshot(s) are on "
                "disk and have NOT been rolled back; no board row was committed. "
                f"Checkpoint: {checkpoint_path}"
            ) from exc

    # Read the archive back as a whole rather than trusting the writer's return
    # value: a snapshot can exist on disk while the index save that follows it
    # failed, and only the files can say which of those happened.
    archive_rows, landed = read_archive()
    incomplete = [
        row["task_id"]
        for row in archive_rows
        if not row["snapshot_on_disk"] or row["terminal_status"] != "done"
    ]
    if incomplete:
        write_checkpoint(
            "partial", f"archive read-back found no terminal snapshot for {incomplete}"
        )
        raise SystemExit(
            f"Recovery apply could not read back terminal snapshots for {incomplete}; "
            f"{len(landed)} snapshot(s) are on disk and nothing was rolled back. "
            f"No board row was committed. Checkpoint: {checkpoint_path}"
        )

    if landed:
        try:
            rebuild_archive_index(recent_limit=task_archive_recent_limit())
        except Exception as exc:
            write_checkpoint("partial", f"archive index rebuild failed: {exc}")
            raise SystemExit(
                f"Recovery apply wrote {len(landed)} archive snapshot(s) but could not "
                f"rebuild the archive index: {exc}. Nothing was rolled back and no board "
                f"row was committed. Checkpoint: {checkpoint_path}"
            ) from exc

    tampered = survivors_tampered()
    if tampered:
        write_checkpoint("partial", f"pre-existing snapshots changed: {tampered}")
        raise SystemExit(
            f"Recovery apply changed pre-existing archive snapshots {tampered}, which it "
            "must never do. No board row was committed and nothing was rolled back. "
            f"Checkpoint: {checkpoint_path}"
        )

    for entry in board_entries:
        state["tasks"].append(deepcopy(entry["record"]))

    def verify_board_persistence(
        *,
        transaction_succeeded: bool = True,
        transaction_error: BaseException | None = None,
    ) -> list[str]:
        """Read the board back after the enclosing transaction wrote it.

        Until this runs, the placeholders exist only in the state dict this
        command mutated. Calling that "applied" would be the same substitution
        the archive half avoids: a receipt has to describe the file, and the
        file does not exist yet when this command returns.
        """

        still_tampered = survivors_tampered()
        _, persisted_now, board_doc = read_board()
        missing = [task_id for task_id in board_ids if task_id not in persisted_now]
        on_disk_revision = (
            str(board_doc.get("_status_write_revision") or "").strip()
            if isinstance(board_doc, dict)
            else None
        )
        expected_revision = str(state.get("_status_write_revision") or "").strip() or None

        if not transaction_succeeded:
            board_commit_verified["value"] = False
            write_checkpoint(
                "partial",
                f"canonical status transaction failed: {transaction_error}",
            )
            return [
                f"Recovery apply failed during canonical transaction: {transaction_error}; "
                f"checkpoint: {checkpoint_path}"
            ]

        if still_tampered:
            board_commit_verified["value"] = False
            write_checkpoint(
                "partial", f"pre-existing snapshots changed after commit: {still_tampered}"
            )
            return [
                f"Recovery apply left pre-existing archive snapshots {still_tampered} "
                f"changed; nothing was rolled back. Checkpoint: {checkpoint_path}"
            ]

        if missing:
            board_commit_verified["value"] = False
            write_checkpoint(
                "partial",
                f"board placeholders missing after the canonical transaction: {missing}",
            )
            return [
                f"Recovery apply wrote {len(landed)} archive snapshot(s) but the canonical "
                f"board is missing {len(missing)} placeholder row(s) {missing}; nothing "
                f"was rolled back. Checkpoint: {checkpoint_path}"
            ]

        if not STATUS_FILE.is_file():
            board_commit_verified["value"] = False
            write_checkpoint(
                "partial",
                "canonical board file ai-status.json not found on disk after transaction",
            )
            return [
                f"Recovery apply could not verify ai-status.json persistence on disk. "
                f"Checkpoint: {checkpoint_path}"
            ]

        if not expected_revision or on_disk_revision != expected_revision:
            board_commit_verified["value"] = False
            write_checkpoint(
                "partial",
                f"canonical board on-disk revision {on_disk_revision!r} does not match "
                f"expected revision {expected_revision!r}",
            )
            return [
                f"Recovery apply could not verify ai-status.json persistence on disk "
                f"(revision mismatch: expected {expected_revision!r}, got {on_disk_revision!r}). "
                f"Checkpoint: {checkpoint_path}"
            ]

        board_commit_verified["value"] = True
        write_checkpoint(
            "applied",
            "batch applied; archive snapshots and board rows both read back from disk"
            if board_ids
            else "batch applied; archive snapshots read back from disk and board persistence verified",
        )
        return []

    register_post_commit_verifier(verify_board_persistence)
    write_checkpoint(
        "applied_pending_board_persistence",
        "archive snapshots read back from disk; board rows staged for this transaction",
    )
    append_log(
        {
            "ts": iso_now(),
            "agent": actor,
            "type": "archive_history_recovery_apply",
            "message": (
                f"Applied recovery batch {batch_path.name}: "
                f"{len(landed)} reconstructed archive snapshot(s), "
                f"{len(board_ids)} blocked recovery placeholder(s). "
                "Reconstructed records are labelled and are not original archive bytes."
            ),
            "task_ids": [*landed, *board_ids],
            "batch_sha256": batch_sha256,
            "maintenance_hold": {"path": str(hold_path), "sha256": hold_sha256},
            "checkpoint": str(checkpoint_path),
        }
    )
    print(
        f"Applied {len(landed)} archive snapshot(s) and staged {len(board_ids)} blocked "
        "recovery placeholder(s). The board rows are committed by this canonical "
        "transaction and read back into the checkpoint once it commits. Reconstructed "
        f"records are labelled history_recovery.reconstructed=true. Checkpoint: "
        f"{checkpoint_path}"
    )


ARCHIVE_RECOVERY_INVALIDATE_USAGE = (
    "Usage: archive_recovery_invalidate <task-id> "
    "--coordination-task <id> --reason <reason> --evidence-ref <ref> "
    "[--expected-sha256 <sha256>] [--confirm]"
)


def _parse_archive_recovery_invalidate_args(args: list[str]) -> dict[str, Any]:
    task_id = ""
    coord_task_id = ""
    reason = ""
    evidence_ref = ""
    expected_sha256 = ""
    confirm = False

    i = 0
    while i < len(args):
        arg = args[i]
        if arg == "--confirm":
            confirm = True
            i += 1
        elif arg in {"--task-id", "--task"} and i + 1 < len(args):
            task_id = args[i + 1]
            i += 2
        elif arg.startswith("--task-id="):
            task_id = arg.split("=", 1)[1]
            i += 1
        elif arg.startswith("--task="):
            task_id = arg.split("=", 1)[1]
            i += 1
        elif arg in {
            "--coordination-task",
            "--coordination-task-id",
            "--coordination_task",
            "--coordination_task_id",
        } and i + 1 < len(args):
            coord_task_id = args[i + 1]
            i += 2
        elif any(
            arg.startswith(prefix + "=")
            for prefix in (
                "--coordination-task",
                "--coordination-task-id",
                "--coordination_task",
                "--coordination_task_id",
            )
        ):
            coord_task_id = arg.split("=", 1)[1]
            i += 1
        elif arg in {"--reason"} and i + 1 < len(args):
            reason = args[i + 1]
            i += 2
        elif arg.startswith("--reason="):
            reason = arg.split("=", 1)[1]
            i += 1
        elif arg in {
            "--evidence-ref",
            "--evidence-reference",
            "--evidence",
            "--evidence_ref",
        } and i + 1 < len(args):
            evidence_ref = args[i + 1]
            i += 2
        elif any(
            arg.startswith(prefix + "=")
            for prefix in (
                "--evidence-ref",
                "--evidence-reference",
                "--evidence",
                "--evidence_ref",
            )
        ):
            evidence_ref = arg.split("=", 1)[1]
            i += 1
        elif arg in {
            "--expected-sha256",
            "--expected-snapshot-sha256",
            "--expected_sha256",
        } and i + 1 < len(args):
            expected_sha256 = args[i + 1]
            i += 2
        elif any(
            arg.startswith(prefix + "=")
            for prefix in (
                "--expected-sha256",
                "--expected-snapshot-sha256",
                "--expected_sha256",
            )
        ):
            expected_sha256 = arg.split("=", 1)[1]
            i += 1
        elif not arg.startswith("-") and not task_id:
            task_id = arg
            i += 1
        else:
            raise SystemExit(
                f"Unknown argument {arg!r}. {ARCHIVE_RECOVERY_INVALIDATE_USAGE}"
            )

    return {
        "task_id": str(task_id).strip(),
        "coordination_task_id": str(coord_task_id).strip(),
        "reason": str(reason).strip(),
        "evidence_ref": str(evidence_ref).strip(),
        "expected_sha256": str(expected_sha256).strip(),
        "confirm": confirm,
    }


def command_archive_recovery_invalidate(state: dict[str, Any], args: list[str]) -> None:
    """Invalidate a reconstructed archive recovery completion judgment.

    This command records an atomic, append-only per-task correction record
    within archive storage without rewriting the original historical snapshot,
    index, hold or checkpoint bytes.

    Safety constraints enforced:
    * Actor must be the verified reviewer of the specified coordination task.
    * Coordination task owner and reviewer must be independent (owner != reviewer).
    * Target task must exist in the archive and must have history_recovery.reconstructed=true.
    * Target task must not be on the active board.
    * Stale expected snapshot hash causes immediate refusal.
    * Dry-run by default; --confirm required to write.
    * Idempotent re-runs succeed safely; conflicting corrections are refused.
    """
    actor = current_actor_validated()
    parsed = _parse_archive_recovery_invalidate_args(args)

    target_id = parsed["task_id"]
    coord_task_id = parsed["coordination_task_id"]
    reason = parsed["reason"]
    evidence_ref = parsed["evidence_ref"]
    expected_sha256 = parsed["expected_sha256"]
    confirm = parsed["confirm"]

    if not target_id:
        raise SystemExit(f"Target task-id is required. {ARCHIVE_RECOVERY_INVALIDATE_USAGE}")
    if not coord_task_id:
        raise SystemExit(
            f"--coordination-task is required. {ARCHIVE_RECOVERY_INVALIDATE_USAGE}"
        )
    if not reason:
        raise SystemExit(f"--reason is required. {ARCHIVE_RECOVERY_INVALIDATE_USAGE}")
    if not evidence_ref:
        raise SystemExit(
            f"--evidence-ref is required. {ARCHIVE_RECOVERY_INVALIDATE_USAGE}"
        )

    # 1. Authorize actor via coordination task reviewer
    coord_task = get_task(state, coord_task_id)
    if coord_task is None:
        coord_task = load_archived_task(coord_task_id)
    if coord_task is None:
        raise SystemExit(
            f"Coordination task {coord_task_id!r} not found on board or archive."
        )

    raw_coord_owner = str(coord_task.get("owner") or "").strip()
    raw_coord_reviewer = str(coord_task.get("reviewer") or "").strip()
    if not raw_coord_reviewer:
        raise SystemExit(f"Coordination task {coord_task_id!r} has no assigned reviewer.")
    if not raw_coord_owner:
        raise SystemExit(f"Coordination task {coord_task_id!r} has no assigned owner.")

    resolved_owner = resolve_actor_reference(
        raw_coord_owner, field="coordination task owner"
    )
    resolved_reviewer = resolve_actor_reference(
        raw_coord_reviewer, field="coordination task reviewer"
    )
    if resolved_owner == resolved_reviewer:
        raise SystemExit(
            f"Coordination task {coord_task_id!r} owner and reviewer must be independent "
            f"({resolved_owner!r} == {resolved_reviewer!r})."
        )
    independence_reason = review_independence_block_reason(resolved_owner, resolved_reviewer)
    if independence_reason:
        raise SystemExit(
            f"Coordination task {coord_task_id!r} owner ({resolved_owner}) and reviewer ({resolved_reviewer}) "
            f"must be independent: {independence_reason}。"
        )

    resolved_actor = resolve_actor_reference(actor, field="current actor")
    if resolved_actor != resolved_reviewer:
        raise SystemExit(
            f"Unauthorized: current actor {actor!r} is not the reviewer of coordination "
            f"task {coord_task_id!r} (expected reviewer {raw_coord_reviewer!r})."
        )

    # 2. Check target task in active board and archive
    if get_task(state, target_id) is not None:
        raise SystemExit(
            f"Task {target_id!r} is currently active on the board; only archived tasks can be invalidated."
        )

    snapshot_path = archive_task_path(target_id)
    if not snapshot_path.exists():
        raise SystemExit(
            f"Archived snapshot for task {target_id!r} not found at {snapshot_path}."
        )

    try:
        snapshot_bytes = snapshot_path.read_bytes()
        snapshot = json.loads(snapshot_bytes.decode("utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise SystemExit(f"Archived snapshot for task {target_id!r} is unreadable: {exc}") from exc

    actual_sha256 = hashlib.sha256(snapshot_bytes).hexdigest()
    if expected_sha256 and expected_sha256.lower() != actual_sha256.lower():
        raise SystemExit(
            f"Stale snapshot hash for task {target_id!r}: expected {expected_sha256!r} "
            f"but found {actual_sha256!r} on disk."
        )

    # 3. Check target is reconstructed history recovery
    target_task = (
        snapshot.get("task") if isinstance(snapshot.get("task"), dict) else {}
    )
    history_rec = (
        target_task.get("history_recovery")
        if isinstance(target_task.get("history_recovery"), dict)
        else {}
    )
    if history_rec.get("reconstructed") is not True:
        raise SystemExit(
            f"Task {target_id!r} is not a reconstructed history recovery snapshot "
            "(history_recovery.reconstructed is not true); cannot invalidate."
        )

    # 4. Check existing correction / idempotency
    correction_path = archive_correction_path(target_id)
    if correction_path.exists():
        try:
            raw_corr_bytes = correction_path.read_bytes()
            existing_correction = json.loads(raw_corr_bytes.decode("utf-8"))
        except Exception as exc:
            raise SystemExit(
                f"Task {target_id!r} already has an unreadable correction record at {correction_path} ({exc}); "
                "refusing to overwrite."
            ) from exc
        if not isinstance(existing_correction, dict):
            raise SystemExit(
                f"Task {target_id!r} already has a non-object correction record at {correction_path}; "
                "refusing to overwrite."
            )

        existing_problems = validate_archive_correction_record(
            existing_correction, target_id, snapshot_bytes
        )
        if existing_problems:
            err_summary = "; ".join(existing_problems)
            raise SystemExit(
                f"Task {target_id!r} already has an invalid/corrupt correction record at {correction_path} "
                f"({err_summary}); refusing to overwrite."
            )

        is_same_op = (
            existing_correction.get("task_id") == target_id
            and str(existing_correction.get("snapshot_sha256") or "").strip().lower() == actual_sha256.lower()
            and existing_correction.get("coordination_task_id") == coord_task_id
            and existing_correction.get("reason") == reason
            and existing_correction.get("evidence_ref") == evidence_ref
        )
        if is_same_op:
            if not confirm:
                print(
                    json.dumps(
                        {
                            "status": "dry_run_already_invalidated",
                            "task_id": target_id,
                            "coordination_task_id": coord_task_id,
                            "existing_correction": existing_correction,
                            "message": "Task already invalidated with identical correction parameters.",
                        },
                        indent=2,
                        ensure_ascii=False,
                    )
                )
                raise ArchiveRecoveryInvalidationPreview(0)
            print(
                json.dumps(
                    {
                        "status": "already_invalidated",
                        "task_id": target_id,
                        "coordination_task_id": coord_task_id,
                        "correction": existing_correction,
                        "message": "Task already invalidated with identical correction parameters (idempotent retry).",
                    },
                    indent=2,
                    ensure_ascii=False,
                )
            )
            return
        else:
            raise SystemExit(
                f"Task {target_id!r} already has a different correction record at {correction_path}; "
                "cannot overwrite with conflicting invalidation."
            )

    # 5. Dry run
    if not confirm:
        dry_run_receipt = {
            "status": "dry_run",
            "action": "archive_recovery_invalidation",
            "task_id": target_id,
            "snapshot_path": archive_display_path(snapshot_path),
            "snapshot_sha256": actual_sha256,
            "actor": actor,
            "coordination_task_id": coord_task_id,
            "reason": reason,
            "evidence_ref": evidence_ref,
            "effective_status": "blocked",
            "dependency_satisfied": False,
            "message": "Dry run succeeded with zero mutations. Re-run with --confirm to write correction record.",
        }
        print(json.dumps(dry_run_receipt, indent=2, ensure_ascii=False))
        raise ArchiveRecoveryInvalidationPreview(0)

    # 6. Apply invalidation
    now_ts = iso_now()
    correction_record = {
        "schema_version": 1,
        "type": "archive_recovery_invalidation",
        "task_id": target_id,
        "snapshot_sha256": actual_sha256,
        "invalidated_at": now_ts,
        "actor": actor,
        "coordination_task_id": coord_task_id,
        "reason": reason,
        "evidence_ref": evidence_ref,
        "effective_status": "blocked",
        "dependency_satisfied": False,
    }
    save_archive_correction(correction_record)

    append_log(
        {
            "ts": now_ts,
            "agent": actor,
            "type": "archive_recovery_invalidate",
            "task_id": target_id,
            "coordination_task_id": coord_task_id,
            "snapshot_sha256": actual_sha256,
            "reason": reason,
            "evidence_ref": evidence_ref,
        }
    )

    receipt = {
        "status": "applied",
        "action": "archive_recovery_invalidation",
        "task_id": target_id,
        "correction_path": archive_display_path(correction_path),
        "correction": correction_record,
        "effective_status": "blocked",
        "dependency_satisfied": False,
    }
    print(json.dumps(receipt, indent=2, ensure_ascii=False))


def command_prompt(state: dict[str, Any], _args: list[str]) -> None:
    print(build_onboarding_prompt(state))


def command_show(state: dict[str, Any], args: list[str]) -> None:
    if len(args) < 1:
        raise SystemExit("Usage: show <task-id>")
    task_id = args[0]
    active_task = get_task(state, task_id)
    if active_task is not None:
        print(
            json.dumps(
                {
                    "source": "active",
                    "task": active_task,
                },
                indent=2,
                ensure_ascii=False,
            )
        )
        return

    snapshot = archived_task_snapshot(task_id)
    if snapshot is None:
        raise SystemExit(f"Unknown task: {task_id}")

    correction = load_archive_correction(task_id)
    if correction is not None:
        effective_task = load_archived_task(task_id)
        print(
            json.dumps(
                {
                    "source": "archive",
                    "effective_status": "blocked",
                    "effective_task": effective_task,
                    "correction": correction,
                    "snapshot_path": archive_display_path(archive_task_path(task_id)),
                    "snapshot": snapshot,
                },
                indent=2,
                ensure_ascii=False,
            )
        )
        return

    print(
        json.dumps(
            {
                "source": "archive",
                "snapshot_path": archive_display_path(archive_task_path(task_id)),
                "snapshot": snapshot,
            },
            indent=2,
            ensure_ascii=False,
        )
    )


def command_wave(state: dict[str, Any], args: list[str]) -> None:
    """wave open <wave-id> | wave close | wave freeze"""
    from wave_guards import (  # lazy: only needed for this command
        WaveGuardError,
        check_wave_close,
        check_wave_freeze,
        check_wave_open,
    )

    if not args:
        raise SystemExit("Usage: wave <open <wave-id> | close | freeze>")

    subcommand = args[0]
    actor = current_actor_validated()
    timestamp = iso_now()
    wave_state: dict[str, Any] = state.setdefault("wave_state", {})
    planning_state = load_planning_state()

    if subcommand == "open":
        if len(args) < 2:
            raise SystemExit("Usage: wave open <wave-id>")
        new_wave_id = args[1]
        try:
            check_wave_open(wave_state, new_wave_id, actor, planning_state)
        except WaveGuardError as exc:
            raise SystemExit(f"Wave guard rejected open: {exc}") from exc
        wave_state["current_wave_id"] = new_wave_id
        wave_state["status"] = "open"
        wave_state["opened_at"] = timestamp
        wave_state["frozen_at"] = None
        wave_state["closed_at"] = None
        wave_state["branch"] = f"wave/{new_wave_id}"
        wave_state.setdefault("history", []).append(
            {"ts": timestamp, "event": "open", "wave_id": new_wave_id, "actor": actor, "branch": f"wave/{new_wave_id}"}
        )
        append_log({"ts": timestamp, "agent": actor, "type": "wave_open", "wave_id": new_wave_id})

    elif subcommand == "close":
        try:
            check_wave_close(wave_state, actor, planning_state)
        except WaveGuardError as exc:
            raise SystemExit(f"Wave guard rejected close: {exc}") from exc
        current_wave_id = wave_state.get("current_wave_id", "")
        wave_state["status"] = "closed"
        wave_state["closed_at"] = timestamp
        wave_state.setdefault("history", []).append(
            {"ts": timestamp, "event": "close", "wave_id": current_wave_id, "actor": actor}
        )
        append_log({"ts": timestamp, "agent": actor, "type": "wave_close", "wave_id": current_wave_id})

    elif subcommand == "freeze":
        try:
            check_wave_freeze(wave_state, actor, planning_state)
        except WaveGuardError as exc:
            raise SystemExit(f"Wave guard rejected freeze: {exc}") from exc
        current_wave_id = wave_state.get("current_wave_id", "")
        wave_state["status"] = "frozen"
        wave_state["frozen_at"] = timestamp
        wave_state.setdefault("history", []).append(
            {"ts": timestamp, "event": "freeze", "wave_id": current_wave_id, "actor": actor}
        )
        append_log({"ts": timestamp, "agent": actor, "type": "wave_freeze", "wave_id": current_wave_id})

    else:
        raise SystemExit(f"Unknown wave subcommand: {subcommand!r}. Use: open <wave-id>, close, freeze")


def resolve_task_sha(
    task_id: str,
    max_age_seconds: float = 5.0,
    force_refresh: bool = False,
    fresh: bool = False,
    task: dict[str, Any] | None = None,
) -> str | None:
    """The task branch head on origin, or None when origin confirms it absent.

    `task` is the caller's loaded record for `task_id` (see
    `loaded_task_record`); it only spares the board reload. Origin is still
    read whenever `force_refresh`/`fresh` asks for it.
    """
    now = time.time()
    if not (force_refresh or fresh) and max_age_seconds > 0:
        if task_id in _TASK_SHA_CACHE:
            ts, cached_sha = _TASK_SHA_CACHE[task_id]
            if now - ts < max_age_seconds:
                return cached_sha

    repo_root = ROOT
    recorded_branch: str | None = None
    try:
        config = status_runtime_config()
        task = loaded_task_record(task_id, task)
        if task:
            recorded_branch = task_explicit_branch(task)
            binding = resolve_task_repository(config, task)
            if binding.resolved and binding.root:
                repo_root = binding.root
    except Exception:
        repo_root = ROOT
        recorded_branch = None

    # The record's own branch leads: a task reimported from an existing PR does
    # not follow either naming convention, and asking origin only about the
    # conventional names finds nothing and reads as "the branch is gone".
    # Once a task record names a branch, that ref is authoritative. Do not
    # also probe legacy fallbacks: an old PR branch may remain published for
    # audit while a root-created clean replacement is active. Requiring
    # exactly one match across both refs would reject the active branch even
    # though its own remote SHA is unambiguous.
    branch_names = (
        [recorded_branch]
        if recorded_branch
        else [f"task/{task_id}", f"task-{task_id}"]
    )

    remote_refs = [f"refs/heads/{branch_name}" for branch_name in branch_names]
    try:
        result = subprocess.run(
            ["git", "ls-remote", "--heads", "origin", *remote_refs],
            capture_output=True,
            text=True,
            check=False,
            cwd=repo_root,
            timeout=COMMAND_TIMEOUT_SECONDS,
        )
    except subprocess.TimeoutExpired:
        # R5: An incomplete origin response is a transport failure, not a
        # confirmed branch deletion. Invalidate the warm cache so the next
        # ordinary lookup cannot reuse either an old SHA or false absence.
        _TASK_SHA_CACHE.pop(task_id, None)
        raise RuntimeError(
            f"git ls-remote timed out after {COMMAND_TIMEOUT_SECONDS}s for {task_id}; "
            "remote branch state is unverifiable"
        ) from None
    except OSError:
        _TASK_SHA_CACHE.pop(task_id, None)
        raise RuntimeError(
            f"git ls-remote could not run for {task_id}; "
            "remote branch state is unverifiable"
        ) from None
    matches: list[str] = []
    if result.returncode != 0:
        # R5: A nonzero exit from git ls-remote (network failure, auth error,
        # etc.) is a transport failure, not a confirmed branch absence.
        _TASK_SHA_CACHE.pop(task_id, None)
        raise RuntimeError(
            f"git ls-remote failed with exit code {result.returncode} for {task_id}; "
            "remote branch state is unverifiable"
        )
    for line in result.stdout.splitlines():
        if not line.strip():
            continue
        fields = line.split()
        if not (
            len(fields) == 2
            and fields[1] in remote_refs
            and (
                re.fullmatch(r"[0-9a-fA-F]{40}", fields[0])
                or re.fullmatch(r"[0-9a-fA-F]{64}", fields[0])
            )
        ):
            _TASK_SHA_CACHE.pop(task_id, None)
            raise RuntimeError(
                f"git ls-remote returned an invalid or unexpected ref for {task_id}; "
                "remote branch state is unverifiable"
            )
        matches.append(fields[0])
    # Fail closed unless origin returns exactly one valid canonical task ref.
    # Local HEAD, local task refs, cached origin refs, and old PR heads are not
    # authoritative active-task review/freeze evidence.
    if len(matches) == 1:
        _TASK_SHA_CACHE[task_id] = (now, matches[0])
        return matches[0]
    if len(matches) > 1:
        # R5: Ambiguous refs are not a confirmed absence either.
        _TASK_SHA_CACHE.pop(task_id, None)
        raise RuntimeError(
            f"git ls-remote returned {len(matches)} matching refs for {task_id}; "
            "remote branch state is ambiguous"
        )

    # Confirmed absent: git ls-remote succeeded (rc=0) with no ref output.
    _TASK_SHA_CACHE[task_id] = (now, None)
    return None


def resolve_task_checkout_sha(
    task: dict[str, Any] | str,
    force_refresh: bool = False,
    repository_root: Path | None = None,
) -> str | None:
    """Resolve active remote task branch SHA or post-merge checkout HEAD for a task.

    Returns:
    - The remote task branch SHA from origin/task/<id> (via resolve_task_sha) if present.
    - If origin has no task branch (e.g. deleted after PR auto-merge), checks candidate
      checkout HEADs (local checkout HEAD, target branch SHA, delivery verified_head) and
      returns the first candidate that satisfies `is_approved_head_satisfied`.
    - None if no remote branch exists and no post-merge checkout HEAD satisfies approved_head.
    """
    if isinstance(task, str):
        task_id = task.strip()
        state = load_state()
        task_dict = get_task(state, task_id) or {"id": task_id}
    else:
        task_dict = task
        task_id = str(task_dict.get("id") or "").strip()

    if not task_id:
        return None

    try:
        remote_sha = resolve_task_sha(task_id, force_refresh=force_refresh, task=task_dict)
    except RuntimeError:
        remote_sha = None
    if remote_sha:
        return remote_sha

    approved_head = str(task_dict.get("approved_head") or "").strip()
    if not approved_head:
        return None

    try:
        config = status_runtime_config()
        repository_id = task_repository_id(config, task_dict) or "pantheon"
        repo_root = repository_root or repository_local_path(config, repository_id) or ROOT
        repo_root = repo_root.resolve(strict=False)

        candidates: list[str] = []

        local_head = run_git_command(["rev-parse", "HEAD"], cwd=repo_root, required=False)
        if local_head:
            candidates.append(local_head.strip())

        target_branch = delivery_merge_target_branch(config, repository_id)
        remotes_output = run_git_command(["remote"], cwd=repo_root, required=False)
        remote_names = [line.strip() for line in remotes_output.splitlines() if line.strip()]
        if remote_names:
            remote = "origin" if "origin" in remote_names else remote_names[0]
            target_ref = f"{remote}/{target_branch}"
            run_git_command(["fetch", remote, target_branch], cwd=repo_root, required=False)
            target_sha = run_git_command(["rev-parse", "--verify", target_ref], cwd=repo_root, required=False)
            if target_sha:
                candidates.append(target_sha.strip())

        delivery = task_dict.get("delivery")
        if isinstance(delivery, dict):
            v_head = str(delivery.get("verified_head") or "").strip()
            if v_head:
                candidates.append(v_head)

        seen = set()
        unique_candidates: list[str] = []
        for c in candidates:
            if c and c not in seen:
                seen.add(c)
                unique_candidates.append(c)

        for candidate in unique_candidates:
            if is_approved_head_satisfied(task_dict, candidate, approved_head, repository_root=repo_root):
                return candidate
    except Exception:
        pass

    return None



def task_pr_head_and_merge_commit(task_id: str) -> tuple[str | None, str | None]:
    """Return ``(headRefOid, mergeCommit_oid)`` for the task PR, or ``(None, None)``.

    B22-3: these are two different commits and the distinction has to be explicit.
    ``headRefOid`` is the branch tip the reviewer stamped; it is immutable once the
    PR merges, which is what makes it a usable freeze anchor after merge.
    ``mergeCommit`` is a *new* commit GitHub creates on the target branch, and it
    has never been reviewed. Finalizing against it would let an unreviewed commit
    close the task, so it is recorded as delivery evidence only -- never compared
    against ``approved_head``.
    """
    for branch_name in [f"task/{task_id}", f"task-{task_id}"]:
        result = subprocess.run(
            [get_gh_executable(), "pr", "view", branch_name, "--json", "headRefOid,mergeCommit"],
            capture_output=True,
            text=True,
            check=False,
            cwd=ROOT,
        )
        if result.returncode != 0:
            continue
        try:
            data = json.loads(result.stdout)
        except Exception:
            continue
        if not isinstance(data, dict):
            continue
        head_ref_oid = data.get("headRefOid") or None
        merge_commit = data.get("mergeCommit") or {}
        merge_oid = merge_commit.get("oid") if isinstance(merge_commit, dict) else None
        if head_ref_oid or merge_oid:
            return head_ref_oid, (merge_oid or None)
    return None, None


def get_repository_slug_safe() -> str:
    # 1. Try env variable
    env_slug = os.environ.get("GITHUB_REPOSITORY")
    if env_slug:
        return env_slug
    # 2. Try loading config
    try:
        config = status_runtime_config()
        slug = repository_slug(config, "pantheon")
        if slug:
            return slug
    except Exception:
        pass
    # 3. Try reading from git remote
    try:
        remote_url = subprocess.check_output(
            ["git", "remote", "get-url", "origin"],
            text=True,
            stderr=subprocess.DEVNULL,
            cwd=ROOT,
        ).strip()
        match = re.search(r"github\.com[:/]([^/]+/[^/.]+)(?:\.git)?", remote_url)
        if match:
            return match.group(1)
    except Exception:
        pass
    return "alfloop-dev/odayplus"


def task_repository_slug_safe(task: dict[str, Any]) -> str:
    """The repository a task's review gate belongs to.

    A GitHub status is addressed as ``repos/<slug>/statuses/<sha>``, so a
    fleet-wide slug posts one repository's commit against another and GitHub
    answers 422 "No commit found for SHA" forever. The task already names its
    repository; resolve through the same registry every other subsystem uses.
    """
    try:
        config = status_runtime_config()
        binding = resolve_task_repository(config, task)
        if binding.slug:
            return binding.slug
    except Exception:
        pass
    return get_repository_slug_safe()


_ACTIVE_STATUS_BOARD_STATE: dict[str, Any] | None = None

_SCHEDULED_PR_MERGE_QUERY = """
query($owner: String!, $name: String!, $number: Int!) {
  repository(owner: $owner, name: $name) {
    pullRequest(number: $number) {
      id
      number
      state
      merged
      headRefOid
      isInMergeQueue
      mergeQueueEntry { id position state }
      autoMergeRequest { enabledAt }
    }
  }
}
"""

_DEQUEUE_PR_MUTATION = """
mutation($id: ID!) {
  dequeuePullRequest(input: {id: $id}) {
    mergeQueueEntry { id }
  }
}
"""

_DISABLE_AUTO_MERGE_MUTATION = """
mutation($id: ID!) {
  disablePullRequestAutoMerge(input: {pullRequestId: $id}) {
    pullRequest {
      id
      autoMergeRequest { enabledAt }
    }
  }
}
"""


def _task_pr_number(task: dict[str, Any]) -> int:
    for candidate in (
        task.get("pr_number"),
        (task.get("review_submission") or {}).get("pr_number")
        if isinstance(task.get("review_submission"), dict)
        else None,
        (task.get("merge_route") or {}).get("pr_number")
        if isinstance(task.get("merge_route"), dict)
        else None,
    ):
        try:
            num = int(candidate or 0)
        except (TypeError, ValueError):
            continue
        if num > 0:
            return num
    return 0


def _run_graphql_json(args: list[str]) -> tuple[dict[str, Any] | None, str]:
    cmd = [get_gh_executable(), "api", "graphql", *args]
    try:
        result = subprocess.run(cmd, capture_output=True, text=True, check=False, cwd=ROOT)
    except Exception as exc:
        return None, f"GraphQL request failed: {exc}"
    if result.returncode != 0:
        return None, (
            f"GraphQL exited {result.returncode}: "
            f"{result.stderr.strip() or result.stdout.strip()}"
        )
    try:
        payload = json.loads(result.stdout or "{}")
    except (ValueError, TypeError) as exc:
        return None, f"GraphQL returned invalid JSON: {exc}"
    if not isinstance(payload, dict):
        return None, "GraphQL returned a non-object response"
    if payload.get("errors"):
        return None, f"GraphQL errors: {payload['errors']}"
    return payload, ""


def fetch_pr_scheduled_merge_state(repo_slug: str, pr_number: int) -> tuple[dict[str, Any] | None, str]:
    owner, sep, name = str(repo_slug or "").partition("/")
    if not owner or not sep or not name:
        return None, f"Invalid repository slug: {repo_slug!r}"
    payload, error = _run_graphql_json(
        [
            "-F", f"owner={owner}",
            "-F", f"name={name}",
            "-F", f"number={pr_number}",
            "-f", f"query={_SCHEDULED_PR_MERGE_QUERY}",
        ]
    )
    if payload is None:
        return None, error
    pr = ((payload.get("data") or {}).get("repository") or {}).get("pullRequest")
    if not isinstance(pr, dict):
        return None, f"PR #{pr_number} not found in GraphQL response"
    if (
        not pr.get("id")
        or not pr.get("state")
        or not isinstance(pr.get("merged"), bool)
        or "isInMergeQueue" not in pr
        or "autoMergeRequest" not in pr
    ):
        return None, f"PR #{pr_number} GraphQL response missing required merge fields"
    return pr, ""


def dequeue_pr_from_merge_queue(pr_node_id: str) -> tuple[bool, str]:
    payload, error = _run_graphql_json(
        [
            "-F", f"id={pr_node_id}",
            "-f", f"query={_DEQUEUE_PR_MUTATION}",
        ]
    )
    if payload is None:
        return False, f"dequeuePullRequest failed: {error}"
    return True, ""


def disable_pr_auto_merge(pr_node_id: str) -> tuple[bool, str]:
    payload, error = _run_graphql_json(
        [
            "-F", f"id={pr_node_id}",
            "-f", f"query={_DISABLE_AUTO_MERGE_MUTATION}",
        ]
    )
    if payload is None:
        return False, f"disablePullRequestAutoMerge failed: {error}"
    return True, ""


def enqueue_merge_halt_outbox(
    task: dict[str, Any],
    *,
    repo_slug: str,
    pr_number: int,
    reason: str,
    error: str,
) -> None:
    now = iso_now()
    existing = task.get("merge_halt_outbox")
    if isinstance(existing, dict) and int(existing.get("pr_number") or 0) == pr_number and existing.get("repo_slug") == repo_slug:
        existing["approved_head"] = task.get("approved_head")
        existing["reason"] = reason
        existing["last_attempt_at"] = now
        existing["attempt_count"] = int(existing.get("attempt_count", 0) or 0) + 1
        existing["last_error"] = error
        return
    task["merge_halt_outbox"] = {
        "repo_slug": repo_slug,
        "pr_number": pr_number,
        "approved_head": task.get("approved_head"),
        "reason": reason,
        "created_at": now,
        "last_attempt_at": now,
        "attempt_count": 1,
        "last_error": error,
    }


def halt_scheduled_pr_merge(task: dict[str, Any], *, reason: str) -> bool:
    """Dequeue or disable auto-merge on a PR when an obligation halts merging.

    Preserves ``approved_head`` and ``review_submission`` so a subsequent
    authorized decision can resume normal merge admission without re-review.
    """
    pr_number = _task_pr_number(task)
    if pr_number <= 0:
        task.pop("merge_halt_outbox", None)
        return True
    repo_slug = task_repository_slug_safe(task)
    pr, error = fetch_pr_scheduled_merge_state(repo_slug, pr_number)
    if pr is None:
        enqueue_merge_halt_outbox(
            task, repo_slug=repo_slug, pr_number=pr_number, reason=reason, error=error
        )
        task["review_gate_refresh_pending"] = True
        return False

    pr_state = str(pr.get("state") or "").upper()
    if pr_state in {"MERGED", "CLOSED"} or pr.get("merged") is True:
        task.pop("merge_halt_outbox", None)
        task["scheduled_merge_halt"] = {
            "repo_slug": repo_slug,
            "pr_number": pr_number,
            "approved_head": task.get("approved_head"),
            "status": "already_terminal",
            "pr_state": pr_state or "MERGED",
            "reason": reason,
            "halted_at": iso_now(),
        }
        return True

    actions: list[str] = []
    errors: list[str] = []
    if bool(pr.get("isInMergeQueue")) or isinstance(pr.get("mergeQueueEntry"), dict):
        ok, err = dequeue_pr_from_merge_queue(str(pr["id"]))
        if ok:
            actions.append("dequeued")
        else:
            errors.append(err)
    if isinstance(pr.get("autoMergeRequest"), dict):
        ok, err = disable_pr_auto_merge(str(pr["id"]))
        if ok:
            actions.append("auto_merge_disabled")
        else:
            errors.append(err)

    if errors:
        enqueue_merge_halt_outbox(
            task,
            repo_slug=repo_slug,
            pr_number=pr_number,
            reason=reason,
            error="; ".join(errors),
        )
        task["review_gate_refresh_pending"] = True
        return False

    task.pop("merge_halt_outbox", None)
    task.pop("merge_route", None)
    if actions:
        now = iso_now()
        task["scheduled_merge_halt"] = {
            "repo_slug": repo_slug,
            "pr_number": pr_number,
            "approved_head": task.get("approved_head"),
            "actions": actions,
            "reason": reason,
            "halted_at": now,
        }
        append_log(
            {
                "ts": now,
                "agent": "Orchestrator",
                "type": "scheduled_merge_halted",
                "task_id": task.get("id"),
                "pr_number": pr_number,
                "actions": actions,
                "reason": reason,
                "message": (
                    f"Halted scheduled merge for PR #{pr_number} ({', '.join(actions)}): {reason}"
                ),
            }
        )
    return True


def task_review_status_payload(
    task: dict[str, Any],
    state_status: str,
    *,
    state: dict[str, Any] | None = None,
) -> dict[str, str] | None:
    task_id = str(task.get("id") or "")
    try:
        sha = resolve_task_sha(task_id)
    except RuntimeError:
        return None
    if not sha:
        sha = resolve_immutable_merged_task_sha(task)
    if not sha:
        return None

    repo_slug = task_repository_slug_safe(task)
    context = "task-review-gate"
    effective_state = state if state is not None else _ACTIVE_STATUS_BOARD_STATE

    if state_status == "review_approved":
        approved_head = task.get("approved_head")
        hold_reason = task_review_gate_obligation_hold_reason(task, state=effective_state)
        if not approved_head:
            # B22: no frozen head means nothing corroborates that this commit is
            # the reviewed one, so the gate cannot claim success for it.
            status_state = "pending"
            description = "review_approved but no reviewer-approved head is recorded; head restoration or re-review required"
        elif not is_approved_head_satisfied(task, sha, approved_head):
            status_state = "pending"
            description = f"Branch HEAD ({sha[:8]}) differs from approved head ({approved_head[:8]}); re-review required"
        elif hold_reason:
            status_state = "pending"
            description = _truncate_status_description(f"Held pending decision: {hold_reason}")
        else:
            status_state = "success"
            description = f"Approved by assigned reviewer {task.get('reviewer', 'Codex')}"
    elif state_status == "review":
        status_state = "pending"
        description = f"Pending review by {task.get('reviewer', 'Codex')}"
    elif state_status == "done":
        status_state = "success"
        description = "Task completed"
    else:
        status_state = "failure"
        description = f"Review rejected or reopened. Task status is {state_status}"

    return {
        "repo_slug": repo_slug,
        "sha": sha,
        "state": status_state,
        "context": context,
        "description": description,
    }


def post_task_review_status_payload(payload: dict[str, str]) -> tuple[bool, str]:
    cmd = [
        get_gh_executable(), "api",
        "-X", "POST",
        f"repos/{payload['repo_slug']}/statuses/{payload['sha']}",
        "-F", f"state={payload['state']}",
        "-F", f"context={payload['context']}",
        "-F", f"description={payload['description']}",
    ]

    try:
        result = subprocess.run(cmd, capture_output=True, text=True, check=False, cwd=ROOT)
        if result.returncode == 0:
            return True, ""
        return (
            False,
            f"Failed to emit status check (code {result.returncode}): "
            f"{result.stderr.strip() or result.stdout.strip()}",
        )
    except Exception as exc:
        return False, f"Error during status emission: {exc}"


def enqueue_status_check_outbox(
    task: dict[str, Any],
    payload: dict[str, str],
    error: str,
) -> None:
    """Durably retain one exact failed payload without duplicate queue growth."""
    outbox = task.setdefault("status_check_outbox", [])
    existing = next(
        (
            item
            for item in outbox
            if isinstance(item, dict)
            and all(
                str(item.get(key) or "") == str(payload.get(key) or "")
                for key in ("repo_slug", "sha", "state", "context", "description")
            )
        ),
        None,
    )
    now = iso_now()
    if existing is not None:
        existing["last_error"] = error
        existing["last_attempt_at"] = now
        existing["attempt_count"] = int(existing.get("attempt_count", 0) or 0) + 1
        return
    outbox.append(
        {
            **payload,
            "created_at": now,
            "last_attempt_at": now,
            "attempt_count": 1,
            "last_error": error,
        }
    )



def status_check_target(payload: dict[str, Any]) -> tuple[str, str, str]:
    return tuple(str(payload.get(key) or "") for key in ("repo_slug", "sha", "context"))



def confirmed_review_gate_targets(task: dict[str, Any]) -> list[dict[str, Any]]:
    confirmed = task.get("review_gate_target")
    targets = []
    if (isinstance(confirmed, dict) and confirmed.get("repo_slug")
            and confirmed.get("context") == "task-review-gate"
            and re.fullmatch(r"[0-9a-fA-F]{40}|[0-9a-fA-F]{64}", str(confirmed.get("sha") or ""))):
        targets.append(confirmed)
    last = str(task.get("review_gate_sha") or "").strip()
    if re.fullmatch(r"[0-9a-fA-F]{40}|[0-9a-fA-F]{64}", last) and (
        not targets or last != targets[0]["sha"]
    ):
        targets.append({"repo_slug": task_repository_slug_safe(task), "sha": last,
                        "context": "task-review-gate"})
    return targets


def retain_review_gate_targets(task: dict[str, Any], replacement: dict[str, Any] | None = None) -> None:
    # A confirmed grant must survive changing branches, repositories or the
    # acknowledged target. Keep it until revoked or transferred to the outbox.
    targets = {status_check_target(p): p for p in task.get("review_gate_revocations", [])}
    for target in confirmed_review_gate_targets(task):
        if replacement is None or status_check_target(target) != status_check_target(replacement):
            targets[status_check_target(target)] = target
    if targets:
        task["review_gate_revocations"] = list(targets.values())


def remember_confirmed_review_gate(task: dict[str, Any], payload: dict[str, Any]) -> None:
    retain_review_gate_targets(task, payload)
    task["review_gate_sha"] = str(payload["sha"])
    if str(task.get("status") or "").strip().lower() == "review_approved":
        task["review_gate_state"] = str(payload["state"])
    else:
        task.pop("review_gate_state", None)
    task["review_gate_target"] = dict(zip(
        ("repo_slug", "sha", "context"), status_check_target(payload), strict=True,
    ))


def retire_review_gate_targets(task: dict[str, Any], handled: set[tuple[str, str, str]]) -> None:
    # Each handled target has either an ACK or its exact payload in the outbox.
    remaining = [p for p in task.get("review_gate_revocations", [])
                 if status_check_target(p) not in handled]
    if remaining:
        task["review_gate_revocations"] = remaining
    else:
        task.pop("review_gate_revocations", None)


def discard_superseded_status_payloads(task: dict[str, Any], payload: dict[str, Any]) -> None:
    pending = task.get("status_check_outbox")
    if not isinstance(pending, list):
        return
    remaining = [item for item in pending if not isinstance(item, dict)
                 or status_check_target(item) != status_check_target(payload)]
    if remaining:
        task["status_check_outbox"] = remaining
    else:
        task.pop("status_check_outbox", None)


def review_gate_revocation_payload(target: dict[str, Any], state_status: str) -> dict[str, str]:
    return {
        **dict(zip(("repo_slug", "sha", "context"), status_check_target(target), strict=True)),
        "state": "pending" if state_status in {"review", "review_approved", "done"} else "failure",
        "description": "Review gate revoked pending current HEAD verification",
    }

def reconcile_status_check_outbox(
    state: dict[str, Any], *, refresh_review_gates: bool = True,
) -> tuple[int, int]:
    """Retry failed payloads; a positive review gate needs fresh authority."""
    global _ACTIVE_STATUS_BOARD_STATE
    delivered = 0
    retained = 0
    previous_active_state = _ACTIVE_STATUS_BOARD_STATE
    _ACTIVE_STATUS_BOARD_STATE = state
    try:
        for task in state.get("tasks", []):
            pending = task.get("status_check_outbox")
            if isinstance(pending, list) and pending:
                remaining: list[dict[str, Any]] = []
                for item in pending:
                    if not isinstance(item, dict):
                        continue
                    payload = {
                        key: str(item.get(key) or "")
                        for key in ("repo_slug", "sha", "state", "context", "description")
                    }
                    if not all(payload.values()):
                        item["last_error"] = "Malformed status-check outbox payload"
                        remaining.append(item)
                        retained += 1
                        continue
                    if payload["context"] == "task-review-gate" and payload["state"] == "success":
                        # A formerly valid success is not authority after a reopen or
                        # branch change. Only sync may perform these queued HEAD reads;
                        # unrelated notes/assignments must stay free of remote probes.
                        if not refresh_review_gates:
                            remaining.append(item)
                            retained += 1
                            continue
                        task["review_gate_refresh_pending"] = True
                        current = task_review_status_payload(
                            task, str(task.get("status") or ""), state=state
                        )
                        # A lost response may mean this exact target already has a
                        # success at GitHub. Unknown HEAD or a different current target
                        # must revoke the original target, not silently replace it.
                        if current is None or status_check_target(current) != status_check_target(payload):
                            payload = review_gate_revocation_payload(payload, str(task.get("status") or ""))
                        else:
                            payload = current
                        # A failed revocation remains a revocation in the durable queue;
                        # never leave the superseded success available for replay.
                        item.update(payload)
                    ok, error = post_task_review_status_payload(payload)
                    if ok:
                        if payload["context"] == "task-review-gate":
                            if payload["state"] == "success":
                                remember_confirmed_review_gate(task, payload)
                            elif str(task.get("status") or "").strip().lower() == "review_approved":
                                task["review_gate_state"] = str(payload["state"])
                            else:
                                task.pop("review_gate_state", None)
                            # The canonical state may have changed since this exact
                            # payload was queued. Sync must refresh even the same SHA.
                            task["review_gate_refresh_pending"] = True
                        delivered += 1
                        task.setdefault("status_check_delivery_history", []).append(
                            {
                                **payload,
                                "created_at": item.get("created_at"),
                                "attempt_count": int(item.get("attempt_count", 0) or 0) + 1,
                                "delivered_at": iso_now(),
                            }
                        )
                        print(
                            f"Reconciled status check '{payload['context']}'="
                            f"{payload['state']} for {payload['sha'][:8]}.",
                            file=sys.stdout,
                        )
                        continue
                    item["last_error"] = error
                    item["last_attempt_at"] = iso_now()
                    item["attempt_count"] = int(item.get("attempt_count", 0) or 0) + 1
                    remaining.append(item)
                    retained += 1
                if remaining:
                    task["status_check_outbox"] = remaining
                else:
                    task.pop("status_check_outbox", None)

            if refresh_review_gates and isinstance(task.get("merge_halt_outbox"), dict):
                task_status = str(task.get("status") or "").strip().lower()
                if task_status == "done":
                    task.pop("merge_halt_outbox", None)
                elif task_status == "review_approved":
                    hold_reason = task_review_gate_obligation_hold_reason(task, state=state)
                    if hold_reason is None:
                        task.pop("merge_halt_outbox", None)
                    elif halt_scheduled_pr_merge(task, reason=hold_reason):
                        delivered += 1
                    else:
                        retained += 1
                else:
                    outbox_reason = str(
                        task["merge_halt_outbox"].get("reason") or f"task status is {task_status}"
                    )
                    if halt_scheduled_pr_merge(task, reason=outbox_reason):
                        delivered += 1
                    else:
                        retained += 1
    finally:
        _ACTIVE_STATUS_BOARD_STATE = previous_active_state
    return delivered, retained


def review_gate_head_drifted(
    task: dict[str, Any],
    *,
    state: dict[str, Any] | None = None,
) -> bool:
    """True when the branch has advanced past the commit that carries the gate.

    Emission used to fire only on a status transition, and nothing else in the
    orchestrator ever posts this check. So a branch that moved after its last
    transition -- composing the base, or recording closeout evidence -- left the
    new head with no `task-review-gate` at all. Because it is a *required* check,
    absent reads as unmergeable, and no code path would ever put it back.

    Observed live on 2026-08-04: PRs #616 and #622 both carried four green checks
    and no gate, while #628, whose head had not moved since registration, carried
    all five.
    """

    task_id = str(task.get("id") or "").strip()
    if not task_id:
        return False

    if task.get("review_gate_refresh_pending") or task.get("merge_halt_outbox"):
        # A failed HEAD lookup or pending merge halt is a durable delivery
        # intent, even when origin recovers without moving the branch.
        return True

    effective_state = state if state is not None else _ACTIVE_STATUS_BOARD_STATE
    if str(task.get("status") or "").strip().lower() == "review_approved":
        hold_reason = task_review_gate_obligation_hold_reason(task, state=effective_state)
        last_state = str(task.get("review_gate_state") or "").strip().lower()
        if hold_reason and (last_state != "pending" or bool(task.get("merge_route"))):
            return True
        if not hold_reason and last_state == "pending" and bool(task.get("approved_head")):
            return True

    last = str(task.get("review_gate_sha") or "").strip()
    if not last:
        # Never emitted, or emitted before this field existed. A status transition
        # covers the first case; re-posting here would fire on every unrelated
        # sync for the second, so stay quiet and let the transition drive it.
        return False

    try:
        current = resolve_task_sha(task_id)
    except RuntimeError:
        return False
    return bool(current) and current != last


def emit_task_review_status_check(
    task: dict[str, Any],
    state_status: str,
    *,
    state: dict[str, Any] | None = None,
) -> None:
    effective_state = state if state is not None else _ACTIVE_STATUS_BOARD_STATE
    hold_reason = (
        task_review_gate_obligation_hold_reason(task, state=effective_state)
        if state_status == "review_approved"
        else None
    )
    if state_status == "review_approved" and hold_reason is None:
        task.pop("merge_halt_outbox", None)

    payload = task_review_status_payload(task, state_status, state=effective_state)
    # Failed acknowledgements do not prove failed delivery. Preserve the exact
    # repo/SHA/context of every queued success, even before any gate SHA was
    # recorded or after the task moved to a different branch/repository.
    pending = task.get("status_check_outbox")
    targets = {
        status_check_target(item): item
        for item in (pending if isinstance(pending, list) else [])
        if isinstance(item, dict) and item.get("state") == "success"
        and item.get("context") == "task-review-gate" and item.get("repo_slug")
        and re.fullmatch(r"[0-9a-fA-F]{40}|[0-9a-fA-F]{64}", str(item.get("sha") or ""))
    }
    for target in [*task.get("review_gate_revocations", []), *confirmed_review_gate_targets(task)]:
        targets[status_check_target(target)] = target

    halt_needed_reason: str | None = None
    if state_status == "review_approved" and hold_reason is not None:
        halt_needed_reason = hold_reason
    elif state_status in {"blocked", "in_progress", "review"} and isinstance(task.get("merge_halt_outbox"), dict):
        halt_needed_reason = str(task["merge_halt_outbox"].get("reason") or f"task status is {state_status}")

    if payload is None and not (
        targets
        or task.get("review_submission")
        or state_status in {"review", "review_approved", "done"}
        or halt_needed_reason is not None
    ):
        # Unpublished assignments have no grant to revoke.
        return
    task["review_gate_refresh_pending"] = True
    for key, target in targets.items():
        if payload is not None and key == status_check_target(payload):
            # The fresh payload below supersedes this exact target, including
            # when its state is failure/pending or its delivery fails.
            continue
        revoked = review_gate_revocation_payload(target, state_status)
        ok, error = post_task_review_status_payload(revoked)
        discard_superseded_status_payloads(task, revoked)
        if not ok:
            enqueue_status_check_outbox(task, revoked, error)

    gate_ok = True
    if payload is None:
        retire_review_gate_targets(task, set(targets))
        gate_ok = False
    else:
        ok, error = post_task_review_status_payload(payload)
        discard_superseded_status_payloads(task, payload)
        if ok:
            # Only a freshly resolved target may acquire a positive gate.
            remember_confirmed_review_gate(task, payload)
            retire_review_gate_targets(task, set(targets) | {status_check_target(payload)})
            print(
                f"Successfully emitted status check '{payload['context']}'="
                f"{payload['state']} to GitHub API.",
                file=sys.stdout,
            )
        else:
            gate_ok = False
            print(error, file=sys.stderr)
            enqueue_status_check_outbox(task, payload, error)
            retire_review_gate_targets(task, set(targets) | {status_check_target(payload)})
            print(
                "Warning: Status check emission failed; exact payload recorded for reconciliation.",
                file=sys.stderr,
            )

    halt_ok = True
    if halt_needed_reason is not None:
        halt_ok = halt_scheduled_pr_merge(task, reason=halt_needed_reason)

    if gate_ok and halt_ok:
        task.pop("review_gate_refresh_pending", None)
    else:
        task["review_gate_refresh_pending"] = True


def emit_status_checks_for_changed_tasks(state_before: dict[str, Any], state_after: dict[str, Any], command: str, args: list[str]) -> None:
    global _ACTIVE_STATUS_BOARD_STATE
    before_statuses = {t["id"]: t for t in state_before.get("tasks", []) if "id" in t}
    after_tasks = {t["id"]: t for t in state_after.get("tasks", []) if "id" in t}

    target_task_id = (
        args[0]
        if (
            args
            and command
            in {
                "approve",
                "submit_review",
                "verify_automated",
                "reopen",
                "handoff",
                "progress",
                "start",
                "re_review",
                "re-review",
                "restore_approved",
                "restore_approved_head",
                "approve_continuation",
                "set_dependencies",
                "retarget_branch",
            }
        )
        else None
    )

    if command == "sync" and len(args) == 2 and args[0] == "--review-gate-task":
        target_task_id = args[1]

    previous_active_state = _ACTIVE_STATUS_BOARD_STATE
    _ACTIVE_STATUS_BOARD_STATE = state_after
    try:
        for task_id, after_task in after_tasks.items():
            before_task = before_statuses.get(task_id)
            before_status = before_task.get("status") if before_task else None
            after_status = after_task.get("status")

            before_hold = (
                task_review_gate_obligation_hold_reason(before_task, state=state_before)
                if before_task is not None and before_status == "review_approved"
                else None
            )
            after_hold = (
                task_review_gate_obligation_hold_reason(after_task, state=state_after)
                if after_status == "review_approved"
                else None
            )
            obligation_changed = (after_status == "review_approved") and (bool(before_hold) != bool(after_hold))
            leaving_approved_with_route = (
                before_status == "review_approved"
                and after_status not in {"review_approved", "done"}
                and bool((before_task or {}).get("merge_route") or after_task.get("merge_route"))
            )
            if leaving_approved_with_route and not isinstance(after_task.get("merge_halt_outbox"), dict):
                pr_number = _task_pr_number(after_task) or _task_pr_number(before_task or {})
                if pr_number > 0:
                    enqueue_merge_halt_outbox(
                        after_task,
                        repo_slug=task_repository_slug_safe(after_task),
                        pr_number=pr_number,
                        reason=f"task left review_approved for {after_status}",
                        error="pending scheduled merge halt",
                    )

            is_target = target_task_id and (str(task_id).upper() == str(target_task_id).upper())
            reviewer_changed = before_task is not None and before_task.get("reviewer") != after_task.get("reviewer")
            # Ordinary task writes hold the canonical status lock. Do not make a
            # note or assignment wait for remote HEAD probes across the whole board;
            # the explicit sync command owns reconciliation of unchanged tasks.
            # Actual status changes, review-command targets, and review_approved
            # obligation changes still emit immediately.
            if (
                after_status != before_status
                or is_target
                or reviewer_changed
                or obligation_changed
                or leaving_approved_with_route
                or (command == "sync" and review_gate_head_drifted(after_task, state=state_after))
            ):
                emit_task_review_status_check(after_task, after_status)
    finally:
        _ACTIVE_STATUS_BOARD_STATE = previous_active_state


READ_ONLY_COMMANDS = {
    "prompt": command_prompt,
    "show": command_show,
}

MUTATING_COMMANDS = {
    "assign": command_assign,
    "set_dependencies": command_set_dependencies,
    "start": command_start,
    "progress": command_progress,
    "note": command_note,
    "verify_automated": command_verify_automated,
    "reopen": command_reopen,
    "re_review": command_re_review,
    "re-review": command_re_review,
    "submit_review": command_submit_review,
    "handoff": command_handoff,
    "blocker": command_blocker,
    "retarget_blocker": command_retarget_blocker,
    "prune_agents": command_prune_agents,
    "done": command_done,
    "done_tooling": command_done_tooling,
    "restore_approved": command_restore_approved,
    "restore_approved_head": command_restore_approved_head,
    "retarget_branch": command_retarget_branch,
    "supersede": command_supersede,
    "approve": command_approve,
    "pre_review": command_pre_review,
    "approve_continuation": command_approve_continuation,
    "archive_migrate": command_archive_migrate,
    "archive_recovery_apply": command_archive_recovery_apply,
    "archive_recovery_invalidate": command_archive_recovery_invalidate,
    "sync": command_sync,
    "wave": command_wave,
}

# The one mutating command that records nothing under an agent name: `sync`
# only recomputes derived views. Every other entry in MUTATING_COMMANDS must
# read its actor through current_actor_validated() before its first mutation.
# Anything added here is a deliberate, reviewed exemption, not an oversight —
# `ActorCommandMutationGuardTests` fails if a command escapes both sets.
ACTORLESS_MUTATING_COMMANDS = frozenset({"sync"})


def main(argv: list[str]) -> int:
    command = argv[1] if len(argv) > 1 else "sync"
    args = argv[2:]

    read_only_commands = READ_ONLY_COMMANDS
    commands = MUTATING_COMMANDS

    if command in read_only_commands:
        state = load_state()
        read_only_commands[command](state, args)
        return 0

    if command not in commands:
        raise SystemExit(f"Unknown command: {command}")

    post_commit_problems: list[str] = []
    with status_write_transaction():
        # Load only after acquiring the lock. Otherwise two well-formed CLI
        # commands could serialize their writes while the second still acted
        # on a pre-lock snapshot.
        state = load_state()
        state_before = deepcopy(state)
        tx_succeeded = False
        tx_error: BaseException | None = None
        try:
            try:
                commands[command](state, args)
            except CrossRepoDeliveryBlocked:
                # A rejected terminal transition still has to persist the active
                # child-delivery blocker and the supervisor wake metadata.  Other
                # command failures retain the historical all-or-nothing behavior.
                sync_all(state)
                raise
            sync_all(state)
            # Reaching GitHub is best-effort — an unreachable API has never
            # failed a canonical transition — but persisting what the outbox
            # pass changed is not optional: this second sync is the last write
            # the command makes, so it is the state the receipt below has to
            # describe.  Only the emission is allowed to degrade to a warning.
            try:
                reconcile_status_check_outbox(state, refresh_review_gates=command == "sync")
                emit_status_checks_for_changed_tasks(state_before, state, command, args)
            except Exception as exc:
                print(f"Warning: Failed to emit status checks: {exc}", file=sys.stderr)
            sync_all(state)
            tx_succeeded = True
        except BaseException as exc:
            tx_error = exc
            raise
        finally:
            # Still inside the lock, and on the failure path too: a command that
            # wrote outside the board document has to be able to read back what
            # actually landed before another writer can touch it.  Running after
            # every required persistence step is what makes this a receipt for
            # the whole command instead of for an intermediate revision that a
            # later sync in the same lock then replaced.
            post_commit_problems = run_post_commit_verifiers(
                transaction_succeeded=tx_succeeded,
                transaction_error=tx_error,
            )
    if post_commit_problems:
        raise SystemExit("; ".join(post_commit_problems))
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
