#!/usr/bin/env python3
"""The one Supervisor-owned bridge from release admission to Runtime Release.

The existing lease module owns the signed schema, precondition checks and CAS
store.  This bridge deliberately owns only orchestration:

* it recognises an explicit, Human/Ops-approved release task;
* it obtains the signing key from Secret Manager only for the in-memory signing
  operation, never from a file or an environment variable;
* it persists the existing GCS CAS record and a secret-free task receipt before
  it dispatches the existing Runtime Release ``deploy`` phase; and
* it treats every uncertainty (including a failed status CAS after issuance or
  a failed GitHub response) as terminal for that approval nonce.

There is no second workflow, gate registry, lease format or scheduler here.
``process_release_lease_issuance`` is called from the normal Supervisor cycle
and is disabled unless the authoritative config explicitly enables it.
"""

from __future__ import annotations

import base64
import contextlib
import fcntl
import hashlib
import json
import os
import re
import subprocess
import threading
import uuid
from collections.abc import Callable, Iterator, Mapping
from copy import deepcopy
from dataclasses import dataclass
from dataclasses import field as dataclass_field
from datetime import UTC, datetime, timedelta
from functools import cache
from pathlib import Path
from typing import Any

from common import (
    CONFIG_PATH_ENV_VAR,
    LEGACY_CONFIG_PATH_ENV_VAR,
    LEGACY_STATUS_ROOT_ENV_VAR,
    STATUS_ROOT_ENV_VAR,
    ConfigError,
    anchor_config_paths,
    config_path,
    load_config,
    load_status,
    parse_iso_timestamp,
    write_activity_log,
)
from release_lease import (
    ARCHIVE_UNREADABLE,
    ISSUER_NAME,
    archive_contradicts_itself,
    dependency_errors,
    issuance_errors,
    issue_release_lease,
    resolve_archived_dependency_states,
)
from status_transition import status_write_lock

from delivery_toolchain.release.check_runtime_admission import (
    check_candidate_ancestry,
)
from delivery_toolchain.release.release_lease import (
    DEFAULT_ACTION,
    DISPATCH_REF_PATTERN,
    LEASE_ID_PATTERN,
    LEASE_STATES,
    LINEAGE_RECOVERY_FIELD,
    NOT_BEFORE_SKEW_SECONDS,
    REPOSITORY_PATTERN,
    SHA256_DIGEST_PATTERN,
    SHA_PATTERN,
    STATE_CONSUMED,
    STATE_ISSUED,
    STATE_REVOKED,
    Ed25519PublicKey,
    LeaseError,
    LeaseIssuanceError,
    LeaseStateError,
    LeaseStateStore,
    _parse_timestamp,
    _validity_window_errors,
    build_receipt,
    canonical_repository,
    dispatch_binding_errors,
    json_values_equal,
    leases_for_task,
    lineage_recovery_errors,
    load_private_key_material,
    load_public_key,
    load_public_key_material,
    parse_gcs_state_uri,
    signature_errors,
    verify_lease,
)
from delivery_toolchain.release.release_manifest import validate_manifest

REQUEST_FIELD = "release_lease_request"
ISSUANCE_FIELD = "release_lease_issuance"
ISSUANCE_HISTORY_FIELD = "release_lease_issuance_history"
REQUEST_KIND = "runtime_release_deploy"
RUNTIME_RELEASE_WORKFLOW_PATH = ".github/workflows/deploy-dev.yml"
RUNTIME_RELEASE_WORKFLOW_ID = "deploy-dev.yml"
RELEASE_REGISTRY_RELPATH = "docs/evidence/gates/RELEASE_GATE_REGISTRY.json"
RELEASE_MANIFEST_RELPATH = "docs/evidence/gates/RELEASE_MANIFEST.json"
DEFAULT_DISPATCH_REF = "dev"
# A read-only `git ls-remote` against one repository; long enough to survive a
# slow round trip, short enough that a hung remote blocks the lease instead of
# the whole Supervisor cycle.
REMOTE_QUERY_TIMEOUT_SECONDS = 15
DEFAULT_SECRET_REFERENCE = (
    "projects/767864276141/secrets/odp-release-lease-private-key"
)
DEFAULT_TTL_SECONDS = 300
MAX_ISSUER_TTL_SECONDS = 600
MIN_ISSUER_TTL_SECONDS = 60
_SECRET_REFERENCE = re.compile(
    r"^projects/(?P<project>[0-9]+)/secrets/(?P<secret>[A-Za-z0-9_-]{1,255})$"
)
_TARGET_ENVIRONMENTS = ("dev", "staging", "production")
# What a target environment selects for itself; everything else is one value for the issuer.
_ENVIRONMENT_SETTINGS = ("state_uri", "dispatch_ref")
# What a reservation records of the settings it was made under.
_RECORDED_SETTINGS = ("secret_reference", "state_uri", "github_repository", "workflow", "dispatch_ref")
_SOURCE_RECEIPT_FIELDS = ("github_repository", "dispatch_ref", "dispatch_ref_sha")
_REPOSITORY = REPOSITORY_PATTERN
_MANIFEST_RUN_ID = re.compile(r"^[1-9][0-9]{0,18}$")
_REF_PATTERN = DISPATCH_REF_PATTERN
# The only withdrawal values Human/Ops has recorded; any other status just refuses.
_WITHDRAWN_REQUEST_STATUSES = ("revoked", "withdrawn")
_LINEAGE_DIGEST_FIELD = f"{LINEAGE_RECOVERY_FIELD}_digest"
_REQUEST_DIGEST_FIELD = "request_digest"
_REQUEST_BINDING_FIELD = "request_binding_digest"
_COMMIT_ID_FIELD = "issuance_commit_id"
_COMMIT_ID_PATTERN = re.compile(r"^[0-9a-f]{32}$")
# What this writer's checkpoint found when the reservation under it is an earlier writer's.
_CHECKPOINT_SOURCE_FIELD = "checkpoint_source"
# Only this writer emits these; the origin/dev writer it replaces emits none of them.
_WRITER_RECORD_FIELDS = (_REQUEST_DIGEST_FIELD, _REQUEST_BINDING_FIELD, _LINEAGE_DIGEST_FIELD, _CHECKPOINT_SOURCE_FIELD)
_CHECKPOINT_RECEIPT_FIELDS = ("related_lease_ids", "owned_lease_receipts")
_WRITER_RECEIPT_FIELDS = (
    "owned_lease_receipts", "related_lease_ids", "lease_state_uncertain",
    "issuance_not_attempted", "reservation_not_attempted",
)
_NO_RETRY_STATES = ("issued", "dispatched", "dispatch_unknown", "expired_before_dispatch", "blocked")
# Refusals that had no receipt to live in, so that each is logged once per process.
_REPORTED_KEPT_EVIDENCE: set[tuple[str, str, str]] = set()
# Exact, secret-free reconciliation outcomes. Only these fixed strings may
# survive sanitization; provider text and stored payloads are never published.
_VERIFICATION_MATERIAL_UNAVAILABLE = "lease reconciliation verification material is unavailable"
_HISTORICAL_SIGNATURE_UNVERIFIABLE = "historical lease signature cannot be verified"
_HISTORICAL_TIMESTAMPS_UNCERTAIN = "historical lease timestamps cannot establish expiry"
_HISTORICAL_VALIDITY_WINDOW_INVALID = "historical lease validity window is invalid"
_HISTORICAL_RECORD_CORRUPTED = "historical durable lease record is malformed or inconsistent"
_OTHER_APPROVAL_ACTIVE = "another approval has an active durable lease"
_CURRENT_LEASE_CONFLICT = "current approval durable lease reconciliation conflict"
_CURRENT_LEASE_MISMATCH = "current approval durable lease binding does not match the request"
_CURRENT_LEASE_USED = "current approval durable lease was already used or revoked"
_UNKNOWN_LEASE_STATE = "durable lease state is unknown"
_LEASE_LOOKUP_FAILED = "durable lease state lookup failed"
_MANIFEST_UNAVAILABLE = "release manifest is unavailable for lease reconciliation"
_AUTHORIZATION_CHANGED = "release authorization changed before the durable lease write"
_ENVIRONMENT_NOT_MAPPED = "release target environment has no trusted issuer mapping"
_ISSUER_SETTINGS_CHANGED = "release issuer settings do not match the interrupted issuance"
_DISPATCH_REF_MOVED = "dispatch ref moved after the release receipt was written"
_ISSUER_NOT_ENABLED = "the trusted configuration does not enable a release lease issuer"
_ISSUER_CONFIG_DRIFT = "trusted release lease issuer configuration drifted or is unavailable"
_HISTORY_STORE_UNTRUSTED = "release history names a lease store the trusted settings do not assign to this environment"
_RETIRED_LEASE_CONSUMED = "a retired lease store of this environment holds a consumed lease of this task"
_CROSS_ENVIRONMENT_LEASE = "a durable lease of this task was signed for another environment"
_STATUS_WRITE_REVISION_FIELD = "_status_write_revision"
_RECONCILIATION_DIAGNOSTICS = frozenset({
    _VERIFICATION_MATERIAL_UNAVAILABLE,
    _HISTORICAL_SIGNATURE_UNVERIFIABLE,
    _HISTORICAL_TIMESTAMPS_UNCERTAIN,
    _HISTORICAL_VALIDITY_WINDOW_INVALID,
    _HISTORICAL_RECORD_CORRUPTED,
    _OTHER_APPROVAL_ACTIVE,
    _CURRENT_LEASE_CONFLICT,
    _CURRENT_LEASE_MISMATCH,
    _CURRENT_LEASE_USED,
    _UNKNOWN_LEASE_STATE,
    _MANIFEST_UNAVAILABLE,
    _AUTHORIZATION_CHANGED,
    _ENVIRONMENT_NOT_MAPPED,
    _ISSUER_SETTINGS_CHANGED,
    _ISSUER_CONFIG_DRIFT,
    _DISPATCH_REF_MOVED,
    _HISTORY_STORE_UNTRUSTED,
    _RETIRED_LEASE_CONSUMED,
    _CROSS_ENVIRONMENT_LEASE,
})
_RELEASE_ID_MISMATCH = "durable lease release_id does not match manifest"
_REQUEST_LAPSED = "release_lease_request has expired"
_LEASE_LAPSED = "lease expired before dispatch"
_LEASE_EXPIRED_AT = "lease expired at "  # How the native window rule reports a passed deadline.


def _is_known_lease_state(value: Any) -> bool:
    return isinstance(value, str) and value in LEASE_STATES


def _validated_schema_fields(config: Any) -> tuple[str, str] | None:
    if not isinstance(config, dict):
        return None
    schema = config.get("schema")
    if schema is None:
        return "tasks", "id"
    if not isinstance(schema, dict):
        return None
    tasks_path = schema.get("tasks_path", "tasks")
    task_id_field = schema.get("task_id_field", "id")
    if (
        not isinstance(tasks_path, str)
        or not tasks_path.strip()
        or not isinstance(task_id_field, str)
        or not task_id_field.strip()
    ):
        return None
    return tasks_path, task_id_field


def _schema_fields(config: Any) -> tuple[str, str]:
    validated = _validated_schema_fields(config)
    return validated if validated is not None else ("tasks", "id")
# The only durable-record fields a native CAS transition may change.
_TRANSITION_DATA_FIELDS = ("consumed_at", "consumed_by", "revoked_at", "revoked_reason")
_APPROVAL_FIELDS = ("request_fingerprint", "approval_id", "approval_nonce_digest")


class SecretManagerAccessError(RuntimeError):
    """Secret Manager was unavailable or did not return a usable issuer key."""


class RuntimeReleaseDispatchError(RuntimeError):
    """GitHub did not conclusively accept the existing Runtime Release dispatch."""


def _utc(value: datetime | None = None) -> datetime:
    return (value or datetime.now(UTC)).astimezone(UTC)


def _safe_digest(value: Any) -> str | None:
    if not isinstance(value, str) or not value:
        return None
    return "sha256:" + hashlib.sha256(value.encode("utf-8")).hexdigest()


def _stable_digest(payload: dict[str, Any], *, ensure_ascii: bool = False) -> str:
    encoded = json.dumps(payload, ensure_ascii=ensure_ascii, sort_keys=True, separators=(",", ":"))
    return "sha256:" + hashlib.sha256(encoded.encode("utf-8")).hexdigest()


def _request_snapshot_digest(request: Any) -> str | None:
    """Hash the complete authorization object with the bearer nonce digested."""
    if not isinstance(request, dict):
        return None
    sanitized = dict(request)
    if "nonce" in sanitized:
        sanitized["nonce"] = _safe_digest(sanitized.get("nonce"))
    try:
        return _stable_digest(sanitized, ensure_ascii=True)
    except (TypeError, ValueError, UnicodeEncodeError):
        return None


def _request_binding_digest(fingerprint: Any, request_digest: Any) -> str:
    """Tie the approval's identity to the complete request it was written for.

    The fingerprint covers the card, the approval, its nonce and the release, and
    request_digest covers the rest of the authorization. Both are taken from the
    request itself when the record is written, and nothing ever rebuilds this from
    a stored record. No authorization text is kept.
    """
    return _stable_digest({"request_fingerprint": fingerprint, _REQUEST_DIGEST_FIELD: request_digest})


def _checkpoint_source(record: dict[str, Any], request_digest: Any) -> dict[str, Any]:
    """Name the earlier writer's reservation a checkpoint was added to, and the request it was added under.

    It does not claim to know the request that reservation was written for: nothing recorded that.
    """
    found = {
        key: value
        for key, value in record.items()
        if key not in (_CHECKPOINT_SOURCE_FIELD, _COMMIT_ID_FIELD)
    }
    found["receipt"] = {key: value for key, value in record["receipt"].items() if key not in _CHECKPOINT_RECEIPT_FIELDS}
    return {
        _REQUEST_DIGEST_FIELD: request_digest,
        "reservation_digest": _stable_digest({"reservation": found, _REQUEST_DIGEST_FIELD: request_digest}, ensure_ascii=True),
    }


def _keeps_its_request(record: dict[str, Any], request: dict[str, Any] | None = None) -> bool:
    """Return True when *record* still names the request it was written for.

    The one rule for the live reservation and for history. Given the live *request*,
    the record must be that request's too; only an approval withdrawn since may
    differ, and only in its status. Records of earlier writers bound no request and
    carry nothing of this writer. A checkpoint on a reservation of theirs says so
    itself: fields that are merely missing never make a record an earlier writer's.
    """
    receipt = record.get("receipt")
    if not any(field in record for field in _WRITER_RECORD_FIELDS) and not (
        isinstance(receipt, dict) and any(field in receipt for field in _WRITER_RECEIPT_FIELDS)
    ):
        return True
    if _CHECKPOINT_SOURCE_FIELD in record:
        source = record[_CHECKPOINT_SOURCE_FIELD]
        digest = source.get(_REQUEST_DIGEST_FIELD) if isinstance(source, dict) else None
        # The digest covers the whole reservation, so its state or an added field cannot differ either.
        bound = isinstance(receipt, dict) and "owned_lease_receipts" in receipt and json_values_equal(
            source, _checkpoint_source(record, digest))
    else:
        digest = record.get(_REQUEST_DIGEST_FIELD)
        bound = record.get(_REQUEST_BINDING_FIELD) == _request_binding_digest(record.get("request_fingerprint"), digest)
    if not isinstance(digest, str) or not bound:
        return False
    return request is None or digest == _request_snapshot_digest(request) or (
        request.get("status") != "approved" and digest == _request_snapshot_digest(dict(request, status="approved"))
    )


def _dispatch_ref_errors(dispatch_ref: str, label: str) -> list[str]:
    if not dispatch_ref:
        return [f"{label} must not be empty"]
    if SHA_PATTERN.fullmatch(dispatch_ref):
        return [f"{label} must be a git branch or tag reference, not a commit SHA"]
    if not _REF_PATTERN.fullmatch(dispatch_ref):
        return [f"{label} {dispatch_ref!r} is not a valid git branch or tag reference"]
    return []


def _parse_valid_state_uri(uri: Any) -> tuple[str, str] | None:
    """Return ``(bucket, prefix)`` via the native backend parser, or ``None`` if invalid."""
    try:
        return parse_gcs_state_uri(uri, require_prefix=True)
    except LeaseStateError:
        return None


def _same_store(left: Any, right: Any) -> bool:
    """Return True when two URIs open one store, however each of them is spelled."""
    store = _parse_valid_state_uri(left)
    return store is not None and store == _parse_valid_state_uri(right)


def _retired_store_settings(raw: Any) -> tuple[dict[str, list[str]], list[str]]:
    """Validate the stores each environment used before its present one.

    They are only ever read, to settle the history a card wrote there. Nothing is
    issued into, dispatched from or revoked in them. One store may be listed for
    several environments, or still serve another one: the single ``state_uri`` was
    shared by all of them.
    """
    if not isinstance(raw, dict) or not raw:
        return {}, ["retired_state_uris must be an object naming at least one target environment"]
    retired: dict[str, list[str]] = {}
    errors: list[str] = []
    for name, uris in raw.items():
        label = f"retired_state_uris.{name}"
        if name not in _TARGET_ENVIRONMENTS:
            errors.append(f"{label} is not a target environment ({', '.join(_TARGET_ENVIRONMENTS)})")
        elif not isinstance(uris, list) or not uris or any(_parse_valid_state_uri(uri) is None for uri in uris):
            errors.append(f"{label} must be a list of gs://bucket/prefix CAS stores")
        else:
            retired[name] = [uri for at, uri in enumerate(uris) if not any(_same_store(uri, seen) for seen in uris[:at])]
    return retired, errors


def _environment_settings(raw: Any) -> tuple[dict[str, dict[str, str]], list[str]]:
    """Validate the trusted target_environment mapping; nothing in it has a default."""
    if not isinstance(raw, dict) or not raw:
        return {}, ["environments must be an object naming at least one target environment; "
                    "remove it to use the single state_uri and dispatch_ref"]
    environments: dict[str, dict[str, str]] = {}
    errors: list[str] = []
    for name, entry in raw.items():
        label = f"environments.{name}"
        if name not in _TARGET_ENVIRONMENTS:
            errors.append(f"{label} is not a target environment ({', '.join(_TARGET_ENVIRONMENTS)})")
            continue
        if not isinstance(entry, dict) or not set(entry).issubset(_ENVIRONMENT_SETTINGS):
            errors.append(f"{label} must be an object holding only {' and '.join(_ENVIRONMENT_SETTINGS)}")
            continue
        values = {
            key: entry[key].strip() if isinstance(entry.get(key), str) else "" for key in _ENVIRONMENT_SETTINGS
        }
        if _parse_valid_state_uri(values["state_uri"]) is None:
            errors.append(f"{label}.state_uri must be an existing gs://bucket/prefix CAS store")
        errors.extend(_dispatch_ref_errors(values["dispatch_ref"], f"{label}.dispatch_ref"))
        environments[name] = values
    # Every explicitly mapped environment must own a distinct normalized GCS
    # store; omitting ``environments`` keeps the legacy single-value behavior.
    seen_stores: dict[tuple[str, str], str] = {}
    for name, entry in environments.items():
        store = _parse_valid_state_uri(entry["state_uri"])
        if store is None:
            continue
        owner = seen_stores.get(store)
        if owner is not None:
            errors.append(
                f"environments.{name}.state_uri must not share a store with environments.{owner}.state_uri"
            )
        else:
            seen_stores[store] = name
    return environments, errors


def _settings_for_environment(issuer: dict[str, Any], target_environment: Any) -> dict[str, Any]:
    """Return one request's own copy of the issuer settings.

    Without a mapping every environment uses the single store and source. With one,
    an environment it does not name gets neither, and never another one's. Its own
    retired stores come along for reading history; the present store is never one.
    """
    settings = {key: value for key, value in issuer.items() if key not in ("environments", "retired_state_uris")}
    if "environments" in issuer:
        selected = issuer["environments"].get(target_environment) if isinstance(target_environment, str) else None
        settings.update(selected or dict.fromkeys(_ENVIRONMENT_SETTINGS))
    retired = issuer.get("retired_state_uris", {}).get(target_environment, []) if isinstance(target_environment, str) else []
    settings["retired_state_uris"] = [uri for uri in retired if not _same_store(uri, settings["state_uri"])]
    return settings


def _resolve_status_root_env(raw: str, name: str) -> Path:
    candidate = Path(os.path.expanduser(raw))
    if not candidate.is_absolute():
        raise ConfigError(f"{name} must be an absolute path: {raw}")
    try:
        resolved = candidate.resolve(strict=True)
    except OSError as exc:
        raise ConfigError(f"{name} does not resolve to an existing directory: {raw}") from exc
    if not resolved.is_dir():
        raise ConfigError(f"{name} is not a valid canonical status root: {raw}")
    return resolved


def load_trusted_issuer_config(
    root: Path | None = None,
    *,
    env: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    """Load the one canonical issuer config pinned to the active status root.

    Rejects conflicting or invalid status-root env vars, config-path overrides
    pointing away from the canonical status root's ``.orchestrator/config.json``,
    and ``paths.status_file`` / ``paths.activity_log`` pointing to another board.
    """
    source = env if env is not None else os.environ
    roots: list[tuple[str, Path]] = []
    for name in (STATUS_ROOT_ENV_VAR, LEGACY_STATUS_ROOT_ENV_VAR):
        raw = str(source.get(name) or "").strip()
        if raw:
            roots.append((name, _resolve_status_root_env(raw, name)))
    if len(roots) == 2 and roots[0][1] != roots[1][1]:
        raise ConfigError(
            f"conflicting {STATUS_ROOT_ENV_VAR} ({roots[0][1]}) and "
            f"{LEGACY_STATUS_ROOT_ENV_VAR} ({roots[1][1]})"
        )
    canonical_root = roots[0][1] if roots else (root or Path(__file__).resolve().parents[1]).resolve()
    expected_config = (canonical_root / ".orchestrator" / "config.json").resolve()

    selected_configs: list[tuple[str, Path]] = []
    for name in (CONFIG_PATH_ENV_VAR, LEGACY_CONFIG_PATH_ENV_VAR):
        raw = str(source.get(name) or "").strip()
        if not raw:
            continue
        candidate = Path(os.path.expanduser(raw))
        if not candidate.is_absolute():
            candidate = canonical_root / candidate
        selected_configs.append((name, candidate.resolve()))
    if len(selected_configs) == 2 and selected_configs[0][1] != selected_configs[1][1]:
        raise ConfigError(
            f"conflicting {CONFIG_PATH_ENV_VAR} ({selected_configs[0][1]}) and "
            f"{LEGACY_CONFIG_PATH_ENV_VAR} ({selected_configs[1][1]})"
        )
    for name, resolved_cfg in selected_configs:
        if resolved_cfg != expected_config:
            raise ConfigError(
                f"{name} ({resolved_cfg}) does not match canonical status root config {expected_config}"
            )
    if not expected_config.is_file():
        raise ConfigError(f"Orchestrator config does not exist: {expected_config}")
    local_overlay = expected_config.with_name("config.local.json")
    config = anchor_config_paths(
        load_config(expected_config, overlay_paths=(local_overlay,)),
        canonical_root,
    )
    expected_status = (canonical_root / "ai-status.json").resolve()
    expected_activity = (canonical_root / "ai-activity-log.jsonl").resolve()
    try:
        resolved_status = config_path(config, "status_file", str(expected_status)).resolve()
        resolved_activity = config_path(config, "activity_log", str(expected_activity)).resolve()
    except (KeyError, OSError, ValueError, TypeError, AttributeError) as exc:
        raise ConfigError(f"configured paths.status_file/activity_log is invalid: {exc}") from exc
    if resolved_status != expected_status:
        raise ConfigError(
            f"configured paths.status_file diverges from canonical status root {expected_status}"
        )
    if resolved_activity != expected_activity:
        raise ConfigError(
            f"configured paths.activity_log diverges from canonical status root {expected_activity}"
        )
    if _validated_schema_fields(config) is None:
        raise ConfigError("configured schema.tasks_path/task_id_field is invalid")
    paths = config.setdefault("paths", {})
    if isinstance(paths, dict):
        paths.setdefault("status_file", str(expected_status))
        paths.setdefault("activity_log", str(expected_activity))
    return config


def issuer_settings(config: dict[str, Any]) -> tuple[dict[str, Any] | None, list[str]]:
    """Return the public issuer settings, or only safe configuration errors.

    With ``environments``, each request takes its store and source from there and the
    single ``state_uri`` and ``dispatch_ref`` are not used, so they are not judged.
    """

    raw = config.get("release_lease_issuer")
    if raw is None:
        return None, []
    if not isinstance(raw, dict):
        return None, ["release_lease_issuer must be an object"]
    if raw.get("enabled") is not True:
        return None, []

    secret_reference = str(raw.get("secret_reference") or "").strip()
    state_uri = str(raw.get("state_uri") or "").strip()
    repository = str(raw.get("github_repository") or "").strip()
    workflow = str(raw.get("workflow") or RUNTIME_RELEASE_WORKFLOW_PATH).strip()
    raw_ref = raw.get("dispatch_ref")
    dispatch_ref = str(raw_ref if raw_ref is not None else DEFAULT_DISPATCH_REF).strip()
    errors: list[str] = []
    if "environments" in raw:
        environments, errors = _environment_settings(raw["environments"])
        selected: dict[str, Any] = {"environments": environments}
    else:
        selected = {"state_uri": state_uri, "dispatch_ref": dispatch_ref}
        if _parse_valid_state_uri(state_uri) is None:
            errors.append("state_uri must be an existing gs://bucket/prefix CAS store")
        errors.extend(_dispatch_ref_errors(dispatch_ref, "dispatch_ref"))
    if "retired_state_uris" in raw:
        selected["retired_state_uris"], retired_errors = _retired_store_settings(raw["retired_state_uris"])
        errors.extend(retired_errors)
    if not _SECRET_REFERENCE.fullmatch(secret_reference):
        errors.append("secret_reference must be a Secret Manager projects/<number>/secrets/<id> reference")
    repository = canonical_repository(repository)
    if repository is None:
        errors.append("github_repository must be an owner/repository identifier")
    if workflow != RUNTIME_RELEASE_WORKFLOW_PATH:
        errors.append("workflow must remain the existing .github/workflows/deploy-dev.yml Runtime Release")
    try:
        ttl_seconds = int(raw.get("ttl_seconds", DEFAULT_TTL_SECONDS))
    except (TypeError, ValueError):
        ttl_seconds = 0
    if not MIN_ISSUER_TTL_SECONDS <= ttl_seconds <= MAX_ISSUER_TTL_SECONDS:
        errors.append(
            f"ttl_seconds must be between {MIN_ISSUER_TTL_SECONDS} and {MAX_ISSUER_TTL_SECONDS}"
        )
    if errors:
        return None, errors
    return {
        "secret_reference": secret_reference,
        "github_repository": repository,
        "workflow": workflow,
        "ttl_seconds": ttl_seconds,
        **selected,
    }, []


def _normalized_store_key(uri: Any) -> str | None:
    parsed = _parse_valid_state_uri(uri)
    if parsed is None:
        return None
    bucket, prefix = parsed
    return f"gs://{bucket}/{prefix}"


def _normalized_issuer_identity(issuer: dict[str, Any]) -> dict[str, Any]:
    """Build a canonical comparable representation of effective issuer settings."""
    identity: dict[str, Any] = {
        "secret_reference": issuer.get("secret_reference"),
        "github_repository": issuer.get("github_repository"),
        "workflow": issuer.get("workflow"),
        "ttl_seconds": issuer.get("ttl_seconds"),
    }
    if "environments" in issuer and isinstance(issuer["environments"], dict):
        identity["environments"] = {
            env_name: {
                "state_uri": _normalized_store_key(entry.get("state_uri")),
                "dispatch_ref": entry.get("dispatch_ref"),
            }
            for env_name, entry in sorted(issuer["environments"].items())
            if isinstance(entry, dict)
        }
    else:
        identity["state_uri"] = _normalized_store_key(issuer.get("state_uri"))
        identity["dispatch_ref"] = issuer.get("dispatch_ref")
    retired_raw = issuer.get("retired_state_uris")
    if isinstance(retired_raw, dict):
        identity["retired_state_uris"] = {
            env_name: sorted({
                key
                for uri in uris
                if (key := _normalized_store_key(uri)) is not None
            })
            for env_name, uris in sorted(retired_raw.items())
            if isinstance(uris, list)
        }
    return identity


def _effective_config_errors(
    config: dict[str, Any],
    *,
    loaded_issuer: dict[str, Any] | None = None,
) -> list[str]:
    """Verify the loaded config still matches canonical config.json + config.local.json."""
    try:
        disk_config = load_trusted_issuer_config()
        if config_path(config, "status_file").resolve() != config_path(disk_config, "status_file").resolve():
            return [_ISSUER_CONFIG_DRIFT]
        if config_path(config, "activity_log").resolve() != config_path(disk_config, "activity_log").resolve():
            return [_ISSUER_CONFIG_DRIFT]
    except (ConfigError, KeyError, OSError, ValueError, TypeError, AttributeError):
        return [_ISSUER_CONFIG_DRIFT]
    loaded_schema = _validated_schema_fields(config)
    disk_schema = _validated_schema_fields(disk_config)
    if loaded_schema is None or disk_schema is None or loaded_schema != disk_schema:
        return [_ISSUER_CONFIG_DRIFT]
    disk_issuer, disk_errors = issuer_settings(disk_config)
    current_issuer = loaded_issuer
    if current_issuer is None:
        current_issuer, current_errors = issuer_settings(config)
        if current_errors:
            return [_ISSUER_CONFIG_DRIFT]
    if (
        disk_errors
        or disk_issuer is None
        or current_issuer is None
        or not json_values_equal(
            _normalized_issuer_identity(current_issuer),
            _normalized_issuer_identity(disk_issuer),
        )
    ):
        return [_ISSUER_CONFIG_DRIFT]
    return []


def load_private_key_from_secret_reference(secret_reference: str):
    """Load a signing key from Secret Manager without persisting or logging it.

    ``gcloud`` receives only the public resource reference. Its stdout stays in
    this process' memory long enough to parse the key, then is discarded. Error
    details are intentionally not surfaced: command output could contain a
    provider diagnostic that a future implementation accidentally makes secret.
    """

    match = _SECRET_REFERENCE.fullmatch(secret_reference)
    if match is None:
        raise SecretManagerAccessError("secret_reference is invalid")
    command = [
        "gcloud",
        "secrets",
        "versions",
        "access",
        "latest",
        "--quiet",
        "--project",
        match.group("project"),
        "--secret",
        match.group("secret"),
    ]
    try:
        result = subprocess.run(
            command,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            check=False,
            timeout=15,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise SecretManagerAccessError("Secret Manager key access failed") from exc
    if result.returncode != 0 or not result.stdout:
        raise SecretManagerAccessError("Secret Manager key access failed")

    # bytearray lets us overwrite the mutable copy after parsing. Python and
    # cryptography can still keep implementation-level copies, but this bridge
    # never makes the key durable, printable, an environment variable, or a
    # child-process argument.
    material = bytearray(result.stdout)
    result.stdout = b""
    try:
        return load_private_key_material(bytes(material))
    except LeaseError as exc:
        raise SecretManagerAccessError("Secret Manager returned an unusable signing key") from exc
    finally:
        for index in range(len(material)):
            material[index] = 0


def request_fingerprint(task_id: str, request: dict[str, Any]) -> str:
    """Bind a task's one human approval nonce to its exact deploy identity.

    A request's ``lineage_recovery`` binding is part of that identity, so it
    joins the fingerprint only when the request carries one; a request without
    it keeps the fingerprint it always had.
    """

    lineage = {}
    if LINEAGE_RECOVERY_FIELD in request:
        binding = request.get(LINEAGE_RECOVERY_FIELD)
        lineage[LINEAGE_RECOVERY_FIELD] = _stable_digest(binding) if isinstance(binding, dict) else repr(binding)
    return _identity_fingerprint(task_id, request, _safe_digest(request.get("nonce")), lineage)


def _identity_fingerprint(
    task_id: str, source: dict[str, Any], nonce_digest: str | None, lineage: dict[str, Any],
) -> str:
    return _stable_digest({
        "task_id": task_id,
        "approval_id": str(source.get("approval_id") or ""),
        "approval_nonce_digest": nonce_digest,
        "candidate_sha": str(source.get("candidate_sha") or ""),
        "manifest_digest": str(source.get("manifest_digest") or ""),
        "target_environment": str(source.get("target_environment") or ""),
        "action": str(source.get("action") or ""),
        "manifest_run_id": str(source.get("manifest_run_id") or ""),
        **lineage,
    })


def _parse_aware_timestamp(value: Any) -> datetime | None:
    """Apply the lease module's timestamp rule; an uncomparable value is invalid."""
    try:
        return _parse_timestamp(value)
    except OverflowError:
        return None


def _lease_window_errors(lease: dict[str, Any], now: datetime) -> list[str]:
    """Apply the native window rule, and end a valid window at expires_at itself.

    Every lease this bridge judges, its own or another approval's, has this one
    deadline. The consumer keeps the native rule, which still admits at that instant.
    """
    errors = _validity_window_errors(lease, now)
    if not errors and _parse_timestamp(lease["expires_at"]) <= now:
        errors.append(f"{_LEASE_EXPIRED_AT}{lease['expires_at']}")
    return errors


def _has_lapsed(lease: dict[str, Any], public_key: Any, now: datetime) -> bool:
    """Return True only for a lease whose signature verifies and whose valid window has ended."""
    if public_key is None or _signature_is_unverified(lease, public_key):
        return False
    try:
        errors = _lease_window_errors(lease, now)
    except OverflowError:
        return False
    return bool(errors) and all(error.startswith(_LEASE_EXPIRED_AT) for error in errors)


def _task_index(
    status: dict[str, Any],
    task_id: str,
    *,
    config: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    if not isinstance(status, dict):
        return None
    tasks_path, task_id_field = _schema_fields(config)
    tasks = status.get(tasks_path)
    if not isinstance(tasks, list):
        return None
    for task in tasks:
        if isinstance(task, dict) and str(task.get(task_id_field, task.get("id")) or "").strip() == task_id:
            return task
    return None


def _open_task_blockers(status: dict[str, Any], task_id: str) -> bool:
    cleared = {"resolved", "closed", "done", "cancelled"}
    for blocker in status.get("blockers") or []:
        if not isinstance(blocker, dict):
            continue
        if str(blocker.get("task_id") or "").strip() != task_id:
            continue
        if str(blocker.get("status") or "open").strip().lower() not in cleared:
            return True
    return False


def request_errors(
    status: dict[str, Any], task: dict[str, Any], request: Any, *, now: datetime,
    confirmed: list[str] | None = None,
) -> list[str]:
    """Validate the explicit Human/Ops release-admission record fail closed.

    An explicit withdrawal is also added to *confirmed*.
    """

    task_id = str(task.get("id") or "").strip()
    if not isinstance(request, dict):
        return ["release_lease_request must be an object"]
    errors: list[str] = []
    if str(task.get("task_class") or "").strip() != "runtime_release":
        errors.append("task_class must be runtime_release")
    status_value = str(task.get("status") or "").strip().lower()
    if status_value != "in_progress":
        errors.append("release task status must be in_progress")
    if task.get("blocker") or task.get("blocked_by") or task.get("waiting_for") or _open_task_blockers(status, task_id):
        errors.append("release task is blocked or waiting for an unresolved prerequisite")
    if str(request.get("kind") or "").strip() != REQUEST_KIND:
        errors.append(f"release_lease_request.kind must be {REQUEST_KIND!r}")
    if request.get("status") != "approved":
        errors.append("release_lease_request.status must be approved")
        if confirmed is not None and request.get("status") in _WITHDRAWN_REQUEST_STATUSES:
            confirmed.append(errors[-1])
    if str(request.get("task_id") or "").strip() != task_id:
        errors.append("release_lease_request.task_id must exactly match the task")
    if str(request.get("approved_by") or "").strip().casefold() != "human/ops":
        errors.append("release_lease_request.approved_by must be Human/Ops")
    if not str(request.get("approval_id") or "").strip():
        errors.append("release_lease_request.approval_id is required")
    nonce = str(request.get("nonce") or "").strip()
    if not nonce or len(nonce) > 256:
        errors.append("release_lease_request.nonce is required and must be at most 256 characters")
    errors.extend(_release_identity_errors(request))
    if LINEAGE_RECOVERY_FIELD in request:
        # Shape only, by the same rule the lease itself is minted and verified
        # with; whether it matches a consumed record is decided at admission.
        errors.extend(
            lineage_recovery_errors(
                request.get(LINEAGE_RECOVERY_FIELD),
                target_environment=request.get("target_environment"),
                label=f"{REQUEST_FIELD}.{LINEAGE_RECOVERY_FIELD}",
            )
        )

    approved_at = _parse_aware_timestamp(request.get("approved_at"))
    expires_at = _parse_aware_timestamp(request.get("expires_at"))
    if approved_at is None:
        errors.append("release_lease_request.approved_at must be an ISO-8601 timestamp")
    if expires_at is None:
        errors.append("release_lease_request.expires_at must be an ISO-8601 timestamp")
    elif approved_at is not None:
        # Only a window that runs forward can be said to have expired.
        if expires_at <= approved_at:
            errors.append("release_lease_request.expires_at must be after approved_at")
        elif expires_at <= now:
            errors.append(_REQUEST_LAPSED)
    return errors


def _release_identity_errors(request: dict[str, Any]) -> list[str]:
    """Judge the exact release a request, or the reservation made from it, names."""
    errors: list[str] = []
    candidate_sha = request.get("candidate_sha")
    if not isinstance(candidate_sha, str) or not SHA_PATTERN.fullmatch(candidate_sha):
        errors.append("release_lease_request.candidate_sha must be an exact 40-character lowercase SHA")
    manifest_digest = request.get("manifest_digest")
    if not isinstance(manifest_digest, str) or not SHA256_DIGEST_PATTERN.fullmatch(manifest_digest):
        errors.append("release_lease_request.manifest_digest must be a sha256:<64 lowercase hex> digest")
    if str(request.get("target_environment") or "") not in _TARGET_ENVIRONMENTS:
        errors.append("release_lease_request.target_environment must be dev, staging, or production")
    if str(request.get("action") or "") != DEFAULT_ACTION:
        errors.append("release_lease_request.action must be deploy")
    if not _MANIFEST_RUN_ID.fullmatch(str(request.get("manifest_run_id") or "")):
        errors.append("release_lease_request.manifest_run_id must be a positive GitHub Actions run id")
    return errors


def _nonce_reuse_errors(
    status: dict[str, Any],
    task_id: str,
    fingerprint: str,
    nonce_digest: str,
    *,
    archive_dir: Path | None,
    config: dict[str, Any] | None = None,
) -> tuple[list[str], list[str]]:
    """Return ``(spent, unknown)``: proven reuse and evidence nobody could read.

    The scan never stops at the first finding. A damaged receipt or unreadable
    archive stays unknown even when another record already proves reuse.
    """
    if not nonce_digest:
        return [], ["release_lease_request nonce is unavailable"]
    spent: list[str] = []
    unknown: list[str] = []

    tasks_path, task_id_field = _schema_fields(config)

    def reused(current: Any, history: list[Any], record_task_id: str, *, archived: bool) -> bool:
        for index, record in enumerate([current, *history]):
            if record is None:
                continue
            if record_task_id == task_id and record.get("request_fingerprint") == fingerprint:
                # Only the live receipt may continue this approval. The same
                # fingerprint in history was superseded, so it is spent even
                # after its lease expired.
                if index > 0 or (archived and (
                    record.get("state") != "issuing" or "schema_version" in record
                )):
                    # The pre-schema issuing nonce audit was not a reservation.
                    # A complete native archived reservation, however, may have
                    # written a lease before interruption and is never replayed.
                    return True
            elif record.get("approval_nonce_digest") == nonce_digest:
                return True
        return False

    for task in status.get(tasks_path) or []:
        if not isinstance(task, dict):
            continue
        history = _issuance_history(task)
        if history is None or (
            ISSUANCE_FIELD in task and not _recognizable_issuance(task[ISSUANCE_FIELD])
        ):
            unknown.append(_HISTORICAL_RECORD_CORRUPTED)
        elif reused(
            task.get(ISSUANCE_FIELD),
            history,
            str(task.get(task_id_field, task.get("id")) or "").strip(),
            archived=False,
        ):
            spent.append("release_lease_request nonce was already used by a different issuance")

    snapshots: list[Path] = []
    try:
        if archive_dir is not None:
            # exists() and Path.glob() report some unreadable directories as absent or empty.
            snapshots = sorted(path for path in archive_dir.iterdir() if path.name.endswith(".json"))
    except FileNotFoundError:
        pass  # No task was archived yet.
    except OSError:
        unknown.append(ARCHIVE_UNREADABLE)
    for snapshot in snapshots:
        try:
            envelope = json.loads(snapshot.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            envelope = None
        archived_task = envelope.get("task") if isinstance(envelope, dict) else None
        if not isinstance(archived_task, dict) or archive_contradicts_itself(envelope):
            unknown.append(ARCHIVE_UNREADABLE)
            continue
        history = _issuance_history(archived_task)
        if history is None or (
            ISSUANCE_FIELD in archived_task and not _recognizable_issuance(archived_task[ISSUANCE_FIELD])
        ):
            unknown.append(_HISTORICAL_RECORD_CORRUPTED)
        elif reused(
            archived_task.get(ISSUANCE_FIELD),
            history,
            str(archived_task.get(task_id_field, archived_task.get("id")) or "").strip(),
            archived=True,
        ):
            spent.append("release_lease_request nonce was already used by an archived issuance")
    return list(dict.fromkeys(spent)), list(dict.fromkeys(unknown))


def _recognizable_issuance(record: Any) -> bool:
    """Recognize native receipts and pre-schema nonce audit records, never lost markers.

    Older nonce audits omitted schema_version/receipt (and sometimes state),
    but retained both approval digests. An explicit damaged field is not
    that legacy format. Reconciliation separately requires durable evidence.
    """
    if not isinstance(record, dict):
        return False
    legacy_nonce_only = "schema_version" not in record and "state" not in record and "receipt" not in record
    if not legacy_nonce_only and record.get("state") not in ("issuing", *_NO_RETRY_STATES):
        return False
    if not isinstance(record.get("request_fingerprint"), str) or not SHA256_DIGEST_PATTERN.fullmatch(record["request_fingerprint"]):
        return False
    receipt = record.get("receipt")
    native = "schema_version" in record or (isinstance(receipt, dict) and "schema_version" in receipt)
    if native and not json_values_equal(record.get("schema_version"), 1):
        return False
    # A missing nonce is refused before reserving. This writer flags that and
    # records request_digest; the origin/dev writer it replaces does neither.
    no_reservation = (
        native and record.get("state") == "blocked"
        and isinstance(receipt, dict)
        and (receipt.get("reservation_not_attempted") is True or (
            "reservation_not_attempted" not in receipt and "request_digest" not in record
        ))
        and record.get("dispatch_ref_sha", "missing") is None and "dispatch_ref_sha" not in receipt
        and record.get("approval_nonce_digest", "missing") is None
        and isinstance(receipt.get("errors"), list)
        and "release approval nonce is unavailable or already used" in _sanitize_errors(receipt["errors"])
    )
    if not no_reservation and not (
        isinstance(record.get("approval_nonce_digest"), str)
        and SHA256_DIGEST_PATTERN.fullmatch(record["approval_nonce_digest"])
    ):
        return False
    if "receipt" not in record:
        return "schema_version" not in record
    receipt = record["receipt"]
    if not isinstance(receipt, dict) or "lease_id" not in receipt:
        return False
    lease_id = receipt["lease_id"]
    if native:
        verified_at = _parse_aware_timestamp(receipt.get("verified_at"))
        errors = receipt.get("errors")
        if verified_at is None or not isinstance(errors, list) or not all(isinstance(e, str) and e for e in errors):
            return False
        empty = build_receipt({}, errors=errors, admitted=False, verified_at=verified_at, verifier=ISSUER_NAME)
        # v1 predates both approval bindings and lineage recovery. Recognize
        # complete writer generations, never partially lost binding fields.
        early_receipt = not any(k in receipt for k in (*_APPROVAL_FIELDS, LINEAGE_RECOVERY_FIELD))
        if early_receipt:
            for key in _APPROVAL_FIELDS:
                empty.pop(key)
        if LINEAGE_RECOVERY_FIELD not in receipt:
            empty.pop(LINEAGE_RECOVERY_FIELD)
        # A refusal may retain a known id only as a lookup pointer. Its other
        # native lease fields are all null, unlike a full signed-lease receipt.
        pointer = all(json_values_equal(receipt.get(k), v) and k in receipt
                      for k, v in empty.items() if k not in {"lease_id", "verified_at"})
        if pointer:
            if (record["state"] not in ("issuing", "blocked") or receipt.get("event") != "lease_issue_blocked"
                or (record["state"] == "blocked" and not errors)):
                return False
        else:
            if no_reservation or not all(k in receipt for k in empty):
                return False
            if not isinstance(lease_id, str) or not LEASE_ID_PATTERN.fullmatch(lease_id):
                return False
            if not json_values_equal(receipt.get("schema_version"), 1) or receipt.get("verifier") != ISSUER_NAME:
                return False
            if receipt.get("admitted") is not (not errors):
                return False
            if receipt.get("event") != ("lease_issue_blocked" if errors else "lease_issued"):
                return False
            if not all(isinstance(receipt.get(k), str) and SHA256_DIGEST_PATTERN.fullmatch(receipt[k])
                       for k in ("nonce_digest", "signature_digest")):
                return False
            # The integration writer repeats the exact approval and release
            # identity outside the full lease receipt. Conflicting, well-formed
            # digests are lost evidence too (including on other/archived tasks).
            repeated = ("task_id", "candidate_sha", "manifest_digest", "target_environment")
            if not early_receipt:
                repeated += _APPROVAL_FIELDS
            if not all(k in record and json_values_equal(record[k], receipt[k]) for k in repeated):
                return False
            if not isinstance(record.get("approval_id"), str) or not record["approval_id"]:
                return False
        if "github_repository" in record and (
            not isinstance(record["github_repository"], str)
            or not _REPOSITORY.fullmatch(record["github_repository"])
        ):
            return False
        if "github_repository" in receipt and (
            not isinstance(receipt["github_repository"], str)
            or not _REPOSITORY.fullmatch(receipt["github_repository"])
            or not json_values_equal(record.get("github_repository"), receipt["github_repository"])
        ):
            return False
        if "dispatch_ref" in receipt and not json_values_equal(
            record.get("dispatch_ref"), receipt["dispatch_ref"]
        ):
            return False
        if "dispatch_ref_sha" in record and record["dispatch_ref_sha"] is not None and (
            not isinstance(record["dispatch_ref_sha"], str)
            or not SHA_PATTERN.fullmatch(record["dispatch_ref_sha"])
        ):
            return False
        if "dispatch_ref_sha" in receipt and (
            not isinstance(receipt["dispatch_ref_sha"], str)
            or not SHA_PATTERN.fullmatch(receipt["dispatch_ref_sha"])
            or not json_values_equal(record.get("dispatch_ref_sha"), receipt["dispatch_ref_sha"])
        ):
            return False
        if (
            "durable_record_digest" not in receipt
            and record.get("dispatch_ref_sha") is not None
            and not json_values_equal(receipt.get("dispatch_ref_sha"), record["dispatch_ref_sha"])
        ):
            return False
        if record["state"] == "issuing":
            # The reservation writer emits ONLY an empty, unadmitted receipt.
            # A dispatched/unknown receipt relabelled issuing is spent evidence,
            # not a crash reservation. Preserve it rather than dispatching twice.
            if (
                errors or "dispatch" in record
                or not isinstance(record.get("dispatch_ref"), str)
                or not _REF_PATTERN.fullmatch(record["dispatch_ref"])
                or SHA_PATTERN.fullmatch(record["dispatch_ref"])
                or not json_values_equal(
                    {
                        k: v for k, v in receipt.items()
                        if k not in (*_CHECKPOINT_RECEIPT_FIELDS, *_SOURCE_RECEIPT_FIELDS)
                    },
                    dict(empty, event="lease_issue_blocked"),
                )
                or ("related_lease_ids" in receipt and "owned_lease_receipts" not in receipt)
            ):
                return False
        if "issuance_not_attempted" in receipt and not (
            receipt["issuance_not_attempted"] is True and pointer and record["state"] == "blocked"
            and errors and not receipt.get("lease_state_uncertain")
        ):
            return False
        if "reservation_not_attempted" in receipt and not (
            receipt["reservation_not_attempted"] is True and pointer and record["state"] == "blocked"
            and lease_id is None and errors and not receipt.get("related_lease_ids")
            and not receipt.get("lease_state_uncertain")
        ):
            return False
        if no_reservation and (
            not pointer or not errors or lease_id is not None
            or receipt.get("related_lease_ids") or receipt.get("lease_state_uncertain")
        ):
            return False
        unreserved_refusal = (
            no_reservation
            or (
                record["state"] == "blocked"
                and receipt.get("reservation_not_attempted") is True
                and lease_id is None
                and not receipt.get("related_lease_ids")
                and not receipt.get("owned_lease_receipts")
                and not receipt.get("lease_state_uncertain")
            )
        )
        if not unreserved_refusal and (
            "state_uri" not in record
            or not isinstance(record["state_uri"], str)
            or _parse_valid_state_uri(record["state_uri"]) is None
        ):
            return False
        if (no_reservation or record["state"] == "issuing") and (
            not all(k in record for k in (
                "task_id", "approval_id", "candidate_sha", "manifest_digest", "target_environment",
                "manifest_run_id", "secret_reference", "state_uri", "workflow", "updated_at",
                "dispatch_ref", "dispatch_ref_sha",
            ))
            or not isinstance(record["task_id"], str) or not record["task_id"]
            or not isinstance(record["approval_id"], str)
            or not isinstance(record["secret_reference"], str) or not _SECRET_REFERENCE.fullmatch(record["secret_reference"])
            or not (
                _parse_valid_state_uri(record["state_uri"]) is not None if isinstance(record["state_uri"], str)
                # Refused before reserving, an environment without a mapping has no store to name.
                else record["state_uri"] is None and record["dispatch_ref"] is None and no_reservation
                and receipt.get("reservation_not_attempted") is True
            )
            or record["workflow"] != RUNTIME_RELEASE_WORKFLOW_PATH
            or _parse_aware_timestamp(record["updated_at"]) is None
        ):
            return False
    elif isinstance(lease_id, str):
        # Pre-schema receipts and lookup-only pointers may omit bearer digests,
        # but an explicitly present digest must still be intact.
        for field in ("nonce_digest", "signature_digest"):
            if field in receipt and not (
                isinstance(receipt[field], str) and SHA256_DIGEST_PATTERN.fullmatch(receipt[field])
            ):
                return False
    if "lease_state_uncertain" in receipt and not isinstance(receipt["lease_state_uncertain"], bool):
        return False
    if "related_lease_ids" in receipt:
        ids = receipt["related_lease_ids"]
        if not isinstance(ids, list) or not ids or not all(
            isinstance(value, str) and LEASE_ID_PATTERN.fullmatch(value) for value in ids
        ):
            return False
    if "durable_record_digest" in receipt and not (
        isinstance(receipt["durable_record_digest"], str)
        and SHA256_DIGEST_PATTERN.fullmatch(receipt["durable_record_digest"])
    ):
        return False
    if "request_digest" in record and not (
        isinstance(record["request_digest"], str)
        and SHA256_DIGEST_PATTERN.fullmatch(record["request_digest"])
    ):
        return False
    if _COMMIT_ID_FIELD in record and not (
        isinstance(record[_COMMIT_ID_FIELD], str)
        and _COMMIT_ID_PATTERN.fullmatch(record[_COMMIT_ID_FIELD])
    ):
        return False
    known_ids = [lease_id, *receipt.get("related_lease_ids", [])]
    if _validated_owned_lease_receipts(
        record,
        receipt,
        known_ids=known_ids,
        required_ids=_required_owned_lease_ids(record, receipt),
    ) is None:
        return False
    return (
        isinstance(lease_id, str) and LEASE_ID_PATTERN.fullmatch(lease_id) is not None
    ) or (lease_id is None and record["state"] in ("issuing", "blocked"))


def _issuance_history(task: dict[str, Any]) -> list[Any] | None:
    """Return every superseded receipt, or None when the history is damaged.

    The writer only ever stores a list. Any other value, an explicit null
    included, is lost evidence and must never be read as an ordinary history.
    """
    history = task.get(ISSUANCE_HISTORY_FIELD, [])
    return list(history) if isinstance(history, list) and all(_recognizable_issuance(entry) for entry in history) else None


def _receipt_is_replaceable(task: dict[str, Any], fingerprint: str) -> bool:
    """Return True when writing a receipt for *fingerprint* loses no evidence.

    A receipt of the same approval may only advance from a known step. Another
    approval's receipt needs an intact history to be moved to.
    """
    current = task.get(ISSUANCE_FIELD)
    if ISSUANCE_FIELD not in task:
        return True
    if not _recognizable_issuance(current):
        return False
    if current.get("request_fingerprint") == fingerprint:
        if current.get("state") == "issuing" or _pending_issued_delivery(current):
            if "schema_version" not in current or not all(
                key in current.get("receipt", {}) for key in (*_APPROVAL_FIELDS, LINEAGE_RECOVERY_FIELD)
            ):
                # Complete early reservations are nonce evidence for other
                # approvals, not resumable reservations of the current writer.
                return False
            request = task.get(REQUEST_FIELD)
            if not isinstance(request, dict):
                return False
            expected = {
                "task_id": str(request.get("task_id") or ""),
                "approval_id": str(request.get("approval_id") or ""),
                "approval_nonce_digest": _safe_digest(request.get("nonce")),
                **{key: request.get(key) for key in (
                    "candidate_sha", "manifest_digest", "target_environment", "manifest_run_id",
                )},
            }
            if not all(key in current and json_values_equal(current[key], value) for key, value in expected.items()):
                return False
            if not _keeps_its_request(current, request):
                return False
        return current.get("state") in ("issuing", *_NO_RETRY_STATES)
    return _issuance_history(task) is not None


def _archive_replaced_issuance(task: dict[str, Any], record: dict[str, Any]) -> bool:
    """Keep the current receipt when *record* belongs to another approval.

    History is never truncated: an entry is the only evidence that a fingerprint
    is spent and the only pointer to a durable lease that enumeration may miss.
    Returns False, changing nothing, when the current receipt cannot be kept.
    """
    if not _receipt_is_replaceable(task, record["request_fingerprint"]):
        return False
    current = task.get(ISSUANCE_FIELD)
    if current is not None and not (
        isinstance(current, dict)
        and current.get("request_fingerprint") == record["request_fingerprint"]
    ):
        task[ISSUANCE_HISTORY_FIELD] = [*(_issuance_history(task) or []), current]
    return True


_SENTINEL_MAP: list[tuple[Callable[[str], bool], str]] = [
    # Bearer / key material sentinels
    (lambda t: "BEGIN PRIVATE KEY" in t or "BEGIN ED25519 PRIVATE KEY" in t,
     "private key error"),
    (lambda t: ARCHIVE_UNREADABLE in t, ARCHIVE_UNREADABLE),
    # Signature format sentinel (must precede algorithm/key_id because
    # "lease.signature must be an object with algorithm, key_id, and value"
    # mentions both words).
    (lambda t: (
        "lease.signature must be an object" in t.lower()
        or "lease.signature.value" in t.lower()
        or t.lower() == "lease missing required field: signature"
    ), "lease signature format is invalid"),
    # Signature verification sentinels
    (lambda t: "algorithm" in t.lower() and "signature" in t.lower(),
     "lease signature algorithm is invalid"),
    (lambda t: "key_id" in t.lower() and "signature" in t.lower(),
     "lease signature key_id does not match configured verification key"),
    (lambda t: "signature does not verify" in t.lower() or "invalidsignature" in t.lower(),
     "lease signature does not verify against the configured public key"),
    # Timestamp, validity-window, and attested release binding sentinels
    # (must precede the generic expired/expiry sentinel).
    (lambda t: (
        "must be an rfc3339 timestamp with a timezone" in t.lower()
        or t.lower() in {
            "lease missing required field: issued_at",
            "lease missing required field: expires_at",
        }
    ), "lease timestamp must be RFC3339 with a timezone"),
    (lambda t: t.startswith((f"{REQUEST_FIELD}.approved_at must be", f"{REQUEST_FIELD}.expires_at must be")),
     "release request timestamps cannot establish expiry"),
    (lambda t: "timestamps are outside the comparable range" in t.lower(),
     "lease timestamps are outside the comparable range"),
    (lambda t: "lease.expires_at must be after lease.issued_at" in t.lower(),
     "lease validity window is invalid"),
    (lambda t: "lease validity window exceeds the maximum" in t.lower(),
     "lease validity window exceeds maximum TTL"),
    (lambda t: "lease is not valid until" in t.lower(),
     "lease is not yet valid"),
    (lambda t: "lease.dispatch_ref_sha" in t.lower(),
     "durable lease dispatch_ref_sha does not match"),
    (lambda t: "lease.dispatch_ref" in t.lower(),
     "durable lease dispatch_ref does not match"),
    (lambda t: "lease.github_repository" in t.lower(),
     "durable lease github_repository does not match"),
    (lambda t: "durable lease release_id does not match manifest" in t.lower(),
     _RELEASE_ID_MISMATCH),
    # Schema version sentinel
    (lambda t: "schema_version" in t.lower() and ("must be" in t.lower() or "does not match" in t.lower()),
     "lease schema_version does not match expected version"),
    (lambda t: "(already used, or revoked)" in t.lower(), _CURRENT_LEASE_USED),
    # State store / read-error sentinels
    (lambda t: "durable" in t.lower() and ("lookup failed" in t.lower() or "unavailable" in t.lower()),
     _LEASE_LOOKUP_FAILED),
    (lambda t: "permission denied" in t.lower() or "access denied" in t.lower(),
     "lease state store access denied"),
    (lambda t: "state store" in t.lower() and ("error" in t.lower() or "exception" in t.lower()),
     "lease state store error"),
    (lambda t: "archived issuance" in t.lower(),
     "release approval nonce was used by an archived issuance"),
    (lambda t: "nonce" in t.lower() and ("already used" in t.lower() or "unavailable" in t.lower()),
     "release approval nonce is unavailable or already used"),
    (lambda t: "manifest_run_id does not match candidate_rebind.build_run.run_id" in t,
     "manifest_run_id does not match candidate_rebind.build_run.run_id"),
    (lambda t: "secret manager signing key is unavailable" in t.lower(),
     "Secret Manager signing key is unavailable"),
    (lambda t: "does not resolve to exactly one commit" in t.lower(),
     "dispatch ref does not resolve to exactly one commit"),
    (lambda t: "does not match current request" in t.lower(),
     "durable lease does not match current request"),
    (lambda t: "multiple conflicting" in t.lower(),
     "multiple conflicting durable leases were found"),
    (lambda t: "expected 'done'" in t.lower() or "dependency" in t.lower(),
     "required dependency expected 'done'"),
    (lambda t: "no durable lease record" in t.lower(),
     "issuing reservation has no durable lease record"),
    (lambda t: "no active issued lease" in t.lower(),
     "issuing reservation has no active issued lease"),
    (lambda t: "expired" in t.lower() or "expiry" in t.lower(),
     "release request or lease expired"),
    (lambda t: "non-evidence paths" in t.lower(),
     "release manifest contains non-evidence paths"),
    (lambda t: "not an ancestor" in t.lower(),
     "dispatch ref is not an ancestor of the candidate"),
    (lambda t: LINEAGE_RECOVERY_FIELD in t,
     "release_lease_request.lineage_recovery is invalid"),
    # Manifest format sentinel
    (lambda t: "manifest_run_id" in t.lower() and "must be" in t.lower(),
     "manifest_run_id format is invalid"),
]
_UNCLASSIFIED_DIAGNOSTIC = "lease validation failed"
_DIAGNOSTIC_UNAVAILABLE = "error diagnostic unavailable"
# A refusal can cross the sanitizer more than once (checkpoint, then receipt),
# so every fixed result must survive another pass unchanged.
_FIXED_DIAGNOSTICS = _RECONCILIATION_DIAGNOSTICS | {
    _UNCLASSIFIED_DIAGNOSTIC, _DIAGNOSTIC_UNAVAILABLE, *(sentinel for _, sentinel in _SENTINEL_MAP),
}


def _sanitize_errors(errors: list[str]) -> list[str]:
    """Map diagnostics to fixed safe messages; never publish raw exception text."""
    def classify(text: str) -> str:
        if text in _FIXED_DIAGNOSTICS:
            return text
        try:
            return next((sentinel for matches, sentinel in _SENTINEL_MAP if matches(text)), _UNCLASSIFIED_DIAGNOSTIC)
        except Exception:
            return _DIAGNOSTIC_UNAVAILABLE

    return list(dict.fromkeys(
        classify(err.strip()) for err in errors if isinstance(err, str) and err.strip()
    ))


def _receipt(
    lease: dict[str, Any] | None,
    *,
    errors: list[str],
    issued_at: datetime,
    github_repository: str | None = None,
    dispatch_ref: str | None = None,
    dispatch_ref_sha: str | None = None,
    durable_record: dict[str, Any] | None = None,
) -> dict[str, Any]:
    sanitized_errors = _sanitize_errors(errors)
    document = build_receipt(
        lease or {},
        errors=sanitized_errors,
        admitted=not sanitized_errors and lease is not None,
        verified_at=issued_at,
        verifier=ISSUER_NAME,
    )
    document["event"] = "lease_issued" if lease is not None and not sanitized_errors else "lease_issue_blocked"
    if durable_record is not None:
        lease_id = durable_record.get("lease_id")
        if not isinstance(lease_id, str) or not LEASE_ID_PATTERN.fullmatch(lease_id):
            raise LeaseError("durable record has no safe lookup identity")
        document["lease_id"] = lease_id
        document["durable_record_digest"] = _stable_digest(_immutable_record(durable_record), ensure_ascii=True)
    if github_repository is not None:
        document["github_repository"] = github_repository
    if dispatch_ref is not None:
        document["dispatch_ref"] = dispatch_ref
    if dispatch_ref_sha is not None:
        document["dispatch_ref_sha"] = dispatch_ref_sha
    return document


def _required_owned_lease_ids(record: dict[str, Any], receipt: dict[str, Any]) -> list[Any] | None:
    """Return lease ids that MUST have an explicit per-original receipt row.

    Individual per-original receipts (carrying ``durable_record_digest``) are
    validated as leaf records and never embed ``owned_lease_receipts``.
    The previous writer wrote none of ``request_digest``, ``owned_lease_receipts``
    and ``related_lease_ids``. A record with any of them comes from this writer, so
    one that lost ``request_digest`` is damaged and owes a receipt for every id.
    """
    if "durable_record_digest" in receipt:
        return None
    state = record.get("state")
    lease_id = receipt.get("lease_id")
    related = receipt.get("related_lease_ids", [])
    related_list = related if isinstance(related, list) else []
    if state != "issuing" and "request_digest" not in record and not any(
        field in receipt for field in ("owned_lease_receipts", "related_lease_ids")
    ):
        return None
    if "request_digest" not in record or state in ("issuing", "issued", "dispatched", "dispatch_unknown"):
        return [lease_id, *related_list]
    # A refusal may also name leases of other approvals; it owes no receipt for those.
    return [lease_id] if isinstance(lease_id, str) else None


def _validated_owned_lease_receipts(
    record: dict[str, Any],
    receipt: dict[str, Any],
    *,
    known_ids: list[Any] | None = None,
    required_ids: list[Any] | None = None,
) -> list[dict[str, Any]] | None:
    """Strictly validate explicit per-original receipts; never downgrade damage.

    Returns ``[]`` only when the field is absent and no ids are required
    (legacy generic pointers). An explicitly present field must carry distinct,
    digest-bound native refusal originals with no nested or uncertain wrapper
    flags, and must cover every id in ``required_ids``.
    """
    required_set = {
        value for value in (required_ids or [])
        if isinstance(value, str) and LEASE_ID_PATTERN.fullmatch(value)
    }
    if "owned_lease_receipts" not in receipt:
        return None if required_set else []
    originals = receipt["owned_lease_receipts"]
    if not isinstance(originals, list) or not originals:
        return None
    forbidden = (
        "owned_lease_receipts",
        "related_lease_ids",
        "lease_state_uncertain",
        "issuance_not_attempted",
        "reservation_not_attempted",
    )
    allowed_ids = (
        {value for value in known_ids if isinstance(value, str) and LEASE_ID_PATTERN.fullmatch(value)}
        if known_ids is not None
        else None
    )
    seen: set[str] = set()
    validated: list[dict[str, Any]] = []
    for original in originals:
        if not isinstance(original, dict):
            return None
        lease_id = original.get("lease_id")
        digest = original.get("durable_record_digest")
        if (
            not isinstance(lease_id, str)
            or not LEASE_ID_PATTERN.fullmatch(lease_id)
            or lease_id in seen
            or (allowed_ids is not None and lease_id not in allowed_ids)
            or not isinstance(digest, str)
            or not SHA256_DIGEST_PATTERN.fullmatch(digest)
            or not json_values_equal(original.get("schema_version"), 1)
            or any(flag in original for flag in forbidden)
            or not _recognizable_issuance(dict(record, state="blocked", receipt=original))
        ):
            return None
        seen.add(lease_id)
        validated.append(original)
    if not (required_set <= seen):
        return None
    return validated


def _retain_owned_receipts(receipt: dict[str, Any], records: list[dict[str, Any]]) -> None:
    """Retain the first complete original per id in the existing public receipt.

    Only lookup ids and digests leave the native store; later observations must
    never replace the original's digest, including across lifecycle transitions.
    """
    originals: dict[str, dict[str, Any]] = {}
    raw_originals = receipt.get("owned_lease_receipts", [])
    if isinstance(raw_originals, list):
        for row in raw_originals:
            if (
                isinstance(row, dict)
                and isinstance(row.get("lease_id"), str)
                and LEASE_ID_PATTERN.fullmatch(row["lease_id"])
                and isinstance(row.get("durable_record_digest"), str)
                and SHA256_DIGEST_PATTERN.fullmatch(row["durable_record_digest"])
            ):
                originals[row["lease_id"]] = row
    for row in records:
        if not isinstance(row, dict):
            continue
        lease_id = row.get("lease_id")
        if isinstance(lease_id, str) and LEASE_ID_PATTERN.fullmatch(lease_id):
            originals.setdefault(lease_id, _receipt(
                None, errors=[_CURRENT_LEASE_CONFLICT], issued_at=_utc(), durable_record=row,
            ))
    raw_related = receipt.get("related_lease_ids", [])
    ids = {
        row for row in (raw_related if isinstance(raw_related, list) else [])
        if isinstance(row, str) and LEASE_ID_PATTERN.fullmatch(row)
    } | set(originals)
    raw_lease_id = receipt.get("lease_id")
    if isinstance(raw_lease_id, str):
        ids.discard(raw_lease_id)
    if ids:
        receipt["related_lease_ids"] = sorted(ids)
    if originals:
        receipt["owned_lease_receipts"] = [originals[key] for key in sorted(originals)]


def _checkpoint_owned_records(
    config: dict[str, Any], *, task_id: str, fingerprint: str,
    records: list[dict[str, Any]], expected_issuance: dict[str, Any],
    expected_request: dict[str, Any], expected_history: list[Any] | None,
    commit_status: Callable[[dict[str, Any], dict[str, Any]], bool],
) -> bool:
    """Advance only the owned reservation CAS before any durable side effect.

    A failed checkpoint stops this cycle; it is not a retry loop or another
    journal. The original already on the board remains authoritative next time.
    """
    checkpoint = deepcopy(expected_issuance)
    _retain_owned_receipts(checkpoint["receipt"], records)
    if checkpoint["state"] == "issuing" and not any(field in checkpoint for field in _WRITER_RECORD_FIELDS):
        checkpoint[_CHECKPOINT_SOURCE_FIELD] = _checkpoint_source(
            checkpoint, _request_snapshot_digest(expected_request))
    if json_values_equal(checkpoint, expected_issuance):
        return True
    reserved = _status_still_reserved(
        config, task_id=task_id, fingerprint=fingerprint,
        expected_state=expected_issuance["state"], expected_issuance=expected_issuance,
        expected_request=expected_request, expected_history=expected_history,
    )
    if reserved is None:
        return False
    status, task, request = reserved
    if not _commit_result(
        config, status, task, checkpoint, commit_status=commit_status,
        expected_issuance=expected_issuance, expected_request=request, expected_history=expected_history,
    ):
        return False
    # Confirm sync did not swap the request, reservation, or history before
    # advancing callers to the checkpointed version.
    if _status_still_reserved(
        config, task_id=task_id, fingerprint=fingerprint,
        expected_state=expected_issuance["state"], expected_issuance=checkpoint,
        expected_request=expected_request, expected_history=expected_history,
    ) is None:
        return False
    # Keep all existing boundary callers pinned to the newly committed version,
    # never to the stale pre-checkpoint reservation.
    expected_issuance.clear()
    expected_issuance.update(deepcopy(checkpoint))
    return True


def _checkpoint_before_write(
    config: dict[str, Any],
    *,
    task_id: str,
    fingerprint: str,
    settings: dict[str, Any],
    ref_resolver: Callable[..., str | None],
    row: dict[str, Any],
    expected_issuance: dict[str, Any],
    expected_request: dict[str, Any],
    expected_history: list[Any] | None,
    commit_status: Callable[[dict[str, Any], dict[str, Any]], bool],
    state_store: LeaseStateStore,
    root: Path,
    archive_dir: Path,
    public_key: Any,
    current_time: Callable[[], datetime],
    unwritten_lease_ids: list[str] | None = None,
    refusal_errors: list[str] | None = None,
    seen_originals: list[dict[str, Any]] | None = None,
    seen_lease_ids: list[str] | None = None,
    receipt_ref_sha: str | None = None,
    state_store_factory: Callable[..., LeaseStateStore] | None = None,
    loaded_issuer: dict[str, Any] | None = None,
) -> bool:
    """Commit the owned-original checkpoint and run the single shared admission check.

    Only returns True when the latest board authorization (without any
    withdrawal cleanup exception), reservation, history, durable store,
    release inputs, and eligibility still authorize persisting *row*. Durable
    leases this check finds go to *seen_originals* and *seen_lease_ids*, so a
    refusal never forgets an original of this approval.
    """
    lease = row.get("lease")
    pending_lease_id = row.get("lease_id")
    if not isinstance(lease, dict) or not isinstance(pending_lease_id, str) or not LEASE_ID_PATTERN.fullmatch(pending_lease_id):
        return False
    reserved = _status_still_reserved(
        config, task_id=task_id, fingerprint=fingerprint,
        expected_state="issuing", expected_issuance=expected_issuance,
        expected_request=expected_request, expected_history=expected_history,
        allow_withdrawn=False,
    )
    if reserved is None:
        if refusal_errors is not None:
            refusal_errors.append(_AUTHORIZATION_CHANGED)
        return False
    status, task, _ = reserved
    prev_receipt = expected_issuance.get("receipt") if isinstance(expected_issuance.get("receipt"), dict) else {}
    raw_prev_related = prev_receipt.get("related_lease_ids", [])
    pre_checkpoint_ids = {
        value for value in [
            prev_receipt.get("lease_id"),
            *(raw_prev_related if isinstance(raw_prev_related, list) else []),
        ]
        if isinstance(value, str)
    }
    checkpoint = deepcopy(expected_issuance)
    _retain_owned_receipts(checkpoint["receipt"], [row])
    if not json_values_equal(checkpoint, expected_issuance):
        if not _commit_result(
            config, status, task, checkpoint, commit_status=commit_status,
            expected_issuance=expected_issuance, expected_request=expected_request,
            expected_history=expected_history,
        ):
            if refusal_errors is not None:
                refusal_errors.append(_AUTHORIZATION_CHANGED)
            return False
        # Advance the caller's CAS baseline as soon as the checkpoint is durable
        # so a confirmed pre-write refusal can record blocked/issuance_not_attempted
        # instead of leaving a stale pending_lease_id reservation behind.
        expected_issuance.clear()
        expected_issuance.update(deepcopy(checkpoint))
        if (
            unwritten_lease_ids is not None
            and pending_lease_id not in pre_checkpoint_ids
            and pending_lease_id not in unwritten_lease_ids
        ):
            unwritten_lease_ids.append(pending_lease_id)

    admission = _revalidate_reserved_admission(
        config,
        task_id=task_id,
        fingerprint=fingerprint,
        settings=settings,
        root=root,
        archive_dir=archive_dir,
        ref_resolver=ref_resolver,
        current_time=current_time,
        commit_status=commit_status,
        expected_state="issuing",
        expected_issuance=checkpoint,
        expected_request=expected_request,
        expected_history=expected_history,
        state_store=state_store,
        public_key=public_key,
        pending_lease_id=pending_lease_id,
        allow_withdrawn=False,
        is_prewrite=True,
        seen_originals=seen_originals,
        receipt_ref_sha=receipt_ref_sha,
        state_store_factory=state_store_factory,
        loaded_issuer=loaded_issuer,
    )
    if admission is None:
        if refusal_errors is not None:
            latest = load_status(config)
            live_task = _task_index(latest, task_id, config=config)
            live_req = live_task.get(REQUEST_FIELD) if isinstance(live_task, dict) else None
            if isinstance(live_task, dict) and isinstance(live_req, dict):
                if live_req.get("status") != "approved":
                    refusal_errors.extend(request_errors(latest, live_task, live_req, now=current_time()))
            if not refusal_errors:
                refusal_errors.append(_AUTHORIZATION_CHANGED)
        return False
    _, _, _, _, errors, _, manifest, _, reconciled_ids, _ = admission
    if seen_lease_ids is not None:
        seen_lease_ids.extend(reconciled_ids)
    reasons: list[str] = list(errors)
    if not isinstance(manifest, dict):
        reasons.append(_MANIFEST_UNAVAILABLE)
    elif lease.get("release_id") != manifest.get("release_id"):
        reasons.append(_RELEASE_ID_MISMATCH)
    for field, expected in (
        ("github_repository", settings.get("github_repository")),
        ("dispatch_ref", settings.get("dispatch_ref")),
        ("dispatch_ref_sha", receipt_ref_sha),
    ):
        if expected is not None and not json_values_equal(lease.get(field), expected):
            reasons.append(f"lease.{field} does not match the reserved source")
    sig_errors = (
        signature_errors(lease, public_key=public_key)
        if public_key is not None
        else [_VERIFICATION_MATERIAL_UNAVAILABLE]
    )
    if sig_errors:
        reasons.extend(sig_errors)
    window_errors = _lease_window_errors(lease, current_time())
    if window_errors and not sig_errors:
        # Without a signature the configured key verifies, the dates prove nothing.
        reasons.extend(window_errors)
    if reasons:
        if refusal_errors is not None:
            refusal_errors.extend(_sanitize_errors(reasons))
        return False

    return True


def _issuance_record(
    *,
    state: str,
    task_id: str,
    request: dict[str, Any],
    fingerprint: str,
    settings: dict[str, Any],
    receipt: dict[str, Any],
    updated_at: datetime,
) -> dict[str, Any]:
    """Build a durable, publishable record. Never add the lease document."""

    record = {
        "schema_version": 1,
        "state": state,
        "task_id": task_id,
        "request_fingerprint": fingerprint,
        "approval_id": str(request.get("approval_id") or ""),
        "approval_nonce_digest": _safe_digest(request.get("nonce")),
        "candidate_sha": request.get("candidate_sha"),
        "manifest_digest": request.get("manifest_digest"),
        "target_environment": request.get("target_environment"),
        "manifest_run_id": request.get("manifest_run_id"),
        "secret_reference": settings["secret_reference"],
        "state_uri": settings["state_uri"],
        "github_repository": settings["github_repository"],
        "workflow": RUNTIME_RELEASE_WORKFLOW_PATH,
        "dispatch_ref": settings.get("dispatch_ref", DEFAULT_DISPATCH_REF),
        "dispatch_ref_sha": receipt.get("dispatch_ref_sha"),
        "updated_at": updated_at.replace(microsecond=0).isoformat(),
        "receipt": receipt,
    }
    if isinstance(request.get(LINEAGE_RECOVERY_FIELD), dict):
        # The fingerprint covers this binding, so the record names it to stay verifiable.
        record[_LINEAGE_DIGEST_FIELD] = _stable_digest(request[LINEAGE_RECOVERY_FIELD])
    digest = _request_snapshot_digest(request)
    if digest is not None:
        record[_REQUEST_DIGEST_FIELD] = digest
        record[_REQUEST_BINDING_FIELD] = _request_binding_digest(fingerprint, digest)
    return record


def _settings_match_reservation(reservation: dict[str, Any], settings: dict[str, Any]) -> bool:
    """Return True when the loaded settings and pinned SHA match *reservation*.

    Its lease can only be in the store it names, and its approval is for the
    exact repository, ref, and commit it recorded. Legacy reservations missing
    ``github_repository`` or ``dispatch_ref_sha`` are refused without inventing
    values and left intact on the board. An unwritten pre-pinning reservation
    of this writer (no checkpoint, no lease id, carrying ``request_digest``)
    may still settle cleanly through reconciliation without re-signing.
    """
    if not all(
        key in reservation and (
            _same_store(reservation[key], settings[key]) if key == "state_uri"
            else canonical_repository(reservation[key]) == settings[key] if key == "github_repository"
            else json_values_equal(reservation[key], settings[key])
        )
        for key in _RECORDED_SETTINGS
    ):
        return False
    receipt = reservation.get("receipt")
    if not isinstance(receipt, dict):
        return False
    pinned_sha = reservation.get("dispatch_ref_sha")
    if pinned_sha is None:
        return (
            _REQUEST_DIGEST_FIELD in reservation
            and receipt.get("lease_id") is None
            and "owned_lease_receipts" not in receipt
            and "related_lease_ids" not in receipt
        )
    return (
        isinstance(pinned_sha, str)
        and SHA_PATTERN.fullmatch(pinned_sha) is not None
        and json_values_equal(receipt.get("dispatch_ref_sha"), pinned_sha)
    )


def _report_kept_evidence(
    config: dict[str, Any], task_id: str, fingerprint: str, record: dict[str, Any],
) -> None:
    """Log once per process a refusal that the board has no safe place for."""
    reported = (str(config_path(config, "status_file")), task_id, fingerprint)
    if reported not in _REPORTED_KEPT_EVIDENCE:
        _REPORTED_KEPT_EVIDENCE.add(reported)
        _write_activity(config, "release_lease_issue_blocked", task_id=task_id, record=record)


def _write_activity(
    config: dict[str, Any],
    event_type: str,
    *,
    task_id: str,
    record: dict[str, Any],
) -> None:
    receipt = record.get("receipt") if isinstance(record.get("receipt"), dict) else {}
    write_activity_log(
        config,
        {
            "type": event_type,
            "task_id": task_id,
            "issuance_state": record.get("state"),
            "request_fingerprint": record.get("request_fingerprint"),
            "approval_id": record.get("approval_id"),
            "approval_nonce_digest": record.get("approval_nonce_digest"),
            "candidate_sha": record.get("candidate_sha"),
            "manifest_digest": record.get("manifest_digest"),
            "target_environment": record.get("target_environment"),
            "dispatch_ref": record.get("dispatch_ref"),
            "dispatch_ref_sha": record.get("dispatch_ref_sha"),
            "lease_id": receipt.get("lease_id"),
            "signature_key_id": receipt.get("signature_key_id"),
            "errors": receipt.get("errors", []),
            "message": "Supervisor release lease decision recorded without key material or lease bearer data.",
        },
    )


def _status_revision(doc: Any) -> Any:
    if not isinstance(doc, dict):
        return None
    revision = doc.get(_STATUS_WRITE_REVISION_FIELD)
    if revision is None:
        return None
    if isinstance(revision, str) and not revision.strip():
        return None
    return revision


def _commit_result(
    config: dict[str, Any],
    status: dict[str, Any],
    task: dict[str, Any],
    record: dict[str, Any],
    *,
    commit_status: Callable[[dict[str, Any], dict[str, Any]], bool],
    expected_issuance: dict[str, Any] | None = None,
    expected_request: dict[str, Any] | None = None,
    expected_history: list[Any] | None = None,
) -> bool:
    tasks_path, task_id_field = _schema_fields(config)
    target_id = str(task.get(task_id_field, task.get("id")) or "").strip()

    with _task_issuance_lock(config):
        latest = load_status(config)
        expected_revision = _status_revision(status)
        actual_revision = _status_revision(latest)
        if expected_revision is None or actual_revision is None:
            if expected_revision != actual_revision:
                return False
            if not isinstance(latest, dict) or not json_values_equal(latest, status):
                return False

        commit_id = uuid.uuid4().hex
        record[_COMMIT_ID_FIELD] = commit_id
        if expected_issuance is not None:
            # The callback may have refreshed the snapshot and its CAS revision.
            # That revision does not grant this old result ownership of a newer
            # issuance, even when it belongs to the same request fingerprint.
            live_task = _task_index(status, target_id, config=config)
            if (
                not isinstance(live_task, dict)
                or not json_values_equal(live_task.get(ISSUANCE_FIELD), expected_issuance)
                or not json_values_equal(live_task.get(REQUEST_FIELD), expected_request)
                or (expected_history is not None and not json_values_equal(live_task.get(ISSUANCE_HISTORY_FIELD, []), expected_history))
            ):
                return False
            # Publish only our field on the refreshed task. Concurrent history and
            # unrelated task updates belong to their writer and must be retained.
            live_task[ISSUANCE_FIELD] = record
        else:
            if not _archive_replaced_issuance(task, record):
                return False
            task[ISSUANCE_FIELD] = record
            if target_id and isinstance(status.get(tasks_path), list):
                for live_task in status[tasks_path]:
                    if isinstance(live_task, dict) and str(live_task.get(task_id_field, live_task.get("id")) or "").strip() == target_id:
                        if live_task is not task:
                            live_task[ISSUANCE_FIELD] = record
                            if ISSUANCE_HISTORY_FIELD in task:
                                live_task[ISSUANCE_HISTORY_FIELD] = deepcopy(task[ISSUANCE_HISTORY_FIELD])
                        else:
                            live_task[ISSUANCE_FIELD] = record
                        break
        # The canonical writer compares even a missing expected revision under
        # its own transaction lock; there is no issuer-only version sentinel.
        if commit_status(config, status):
            return True
        # The Supervisor commit writes the revision-checked snapshot before it runs
        # the status sync, and reports False when only that sync fails. Require our
        # exact commit token to prove THIS write landed, never a same-second receipt
        # written by another attempt.
        landed = _task_index(load_status(config), target_id, config=config)
        landed_issuance = landed.get(ISSUANCE_FIELD) if isinstance(landed, dict) else None
        return (
            isinstance(landed_issuance, dict)
            and landed_issuance.get(_COMMIT_ID_FIELD) == commit_id
            and json_values_equal(landed_issuance, record)
        )


def _git_no_replace_env() -> dict[str, str]:
    env = os.environ.copy()
    env["GIT_NO_REPLACE_OBJECTS"] = "1"
    return env


def _ensure_commit_present(root: Path, repository: str | None, commit_sha: str | None) -> bool:
    """Ensure immutable commit *commit_sha* exists in *root*'s object database.

    Reads only from the trusted repository URL via ``--no-tags`` and
    ``--no-write-fetch-head`` so no local branch, tag, ``FETCH_HEAD``, or
    working-tree file is ever mutated.
    """
    repo = canonical_repository(repository)
    if repo is None or not isinstance(commit_sha, str) or not SHA_PATTERN.fullmatch(commit_sha):
        return False
    git_env = _git_no_replace_env()
    try:
        present = subprocess.run(
            ["git", "--no-replace-objects", "cat-file", "-e", f"{commit_sha}^{{commit}}"],
            cwd=root,
            env=git_env,
            capture_output=True,
            check=False,
            timeout=REMOTE_QUERY_TIMEOUT_SECONDS,
        )
        if present.returncode == 0:
            return True
        subprocess.run(
            [
                "git", "--no-replace-objects", "fetch", "--no-tags", "--no-write-fetch-head", "--",
                f"https://github.com/{repo}.git", commit_sha,
            ],
            cwd=root,
            env=git_env,
            capture_output=True,
            check=False,
            timeout=REMOTE_QUERY_TIMEOUT_SECONDS,
        )
        recheck = subprocess.run(
            ["git", "--no-replace-objects", "cat-file", "-e", f"{commit_sha}^{{commit}}"],
            cwd=root,
            env=git_env,
            capture_output=True,
            check=False,
            timeout=REMOTE_QUERY_TIMEOUT_SECONDS,
        )
        return recheck.returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        return False


def _read_commit_blob(
    root: Path, repository: str | None, commit_sha: str | None, rel_path: str,
) -> bytes | None:
    """Read a regular file blob at *rel_path* from exact commit *commit_sha*.

    Rejects symlinks, trees, submodules, missing paths, and unreadable commits.
    """
    if not _ensure_commit_present(root, repository, commit_sha):
        return None
    git_env = _git_no_replace_env()
    try:
        listed = subprocess.run(
            ["git", "--no-replace-objects", "ls-tree", "--", str(commit_sha), rel_path],
            cwd=root,
            env=git_env,
            capture_output=True,
            text=True,
            check=False,
            timeout=REMOTE_QUERY_TIMEOUT_SECONDS,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    if listed.returncode != 0:
        return None
    lines = [line for line in listed.stdout.splitlines() if line.strip()]
    if len(lines) != 1 or "\t" not in lines[0]:
        return None
    meta, found_path = lines[0].split("\t", 1)
    parts = meta.split()
    if len(parts) != 3:
        return None
    mode, obj_type, oid = parts
    if (
        mode not in ("100644", "100755")
        or obj_type != "blob"
        or found_path != rel_path
        or not SHA_PATTERN.fullmatch(oid)
    ):
        return None
    try:
        blob = subprocess.run(
            ["git", "--no-replace-objects", "cat-file", "blob", oid],
            cwd=root,
            env=git_env,
            capture_output=True,
            check=False,
            timeout=REMOTE_QUERY_TIMEOUT_SECONDS,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    if blob.returncode != 0:
        return None
    return blob.stdout


def _read_release_inputs(
    root: Path,
    candidate_sha: str,
    *,
    ref_sha: str | None = None,
    repository: str | None = None,
) -> tuple[Any, dict[str, Any] | None, list[str]]:
    """Load gate registry and release manifest committed at exact *ref_sha*.

    Never falls back to mutable working-tree files: every issuer entry point,
    revalidation pass, and workflow admission reads the evidence belonging to
    the exact commit being signed and dispatched.
    """
    if (
        not isinstance(ref_sha, str)
        or not SHA_PATTERN.fullmatch(ref_sha)
        or canonical_repository(repository) is None
    ):
        return None, None, [_MANIFEST_UNAVAILABLE]

    registry_bytes = _read_commit_blob(root, repository, ref_sha, RELEASE_REGISTRY_RELPATH)
    if registry_bytes is None:
        registry = None
    else:
        try:
            registry = json.loads(registry_bytes.decode("utf-8"))
        except (UnicodeDecodeError, ValueError):
            registry = None

    manifest_bytes = _read_commit_blob(root, repository, ref_sha, RELEASE_MANIFEST_RELPATH)
    if manifest_bytes is None:
        return registry, None, [_MANIFEST_UNAVAILABLE]
    try:
        payload = json.loads(manifest_bytes.decode("utf-8"))
        manifest_errors = validate_manifest(
            payload,
            expected_candidate_sha=candidate_sha,
        )
    except (UnicodeDecodeError, UnicodeEncodeError):
        # A JSON escape can decode successfully yet have no canonical UTF-8
        # bytes for the native digest. Both failures mean no release binding.
        return registry, None, [_MANIFEST_UNAVAILABLE]
    except ValueError as exc:
        return registry, None, [f"manifest cannot be read as JSON: {exc}"]
    # The validator may accept a parsed object while returning errors. Such an
    # object is diagnostic input, not evidence authorizing destructive CAS.
    manifest = payload if isinstance(payload, dict) and not manifest_errors else None
    return registry, manifest, manifest_errors


def _exact_binding_errors(request: dict[str, Any], registry: Any, manifest: dict[str, Any] | None) -> list[str]:
    errors: list[str] = []
    release = registry.get("release") if isinstance(registry, dict) else None
    if not isinstance(release, dict):
        return ["release gate registry has no release binding"]
    if release.get("candidate_sha") != request.get("candidate_sha"):
        errors.append("release request candidate_sha does not match the gate registry")
    if release.get("manifest_digest") != request.get("manifest_digest"):
        errors.append("release request manifest_digest does not match the gate registry")
    if not isinstance(manifest, dict):
        errors.append("release manifest is unavailable")
        return errors
    if manifest.get("candidate_sha") != request.get("candidate_sha"):
        errors.append("release request candidate_sha does not match the manifest")
    if manifest.get("manifest_digest") != request.get("manifest_digest"):
        errors.append("release request manifest_digest does not match the manifest")
    if LINEAGE_RECOVERY_FIELD in request and manifest.get("initial_release_recovery") is None:
        # The binding is an exception to the initial-release lineage rule only;
        # admission refuses it on any other manifest, so it is not signed for one.
        errors.append(
            "release_lease_request.lineage_recovery is accepted only for an "
            "initial-release manifest (initial_release_recovery)"
        )
    return errors


def _build_run_binding_errors(request: dict[str, Any], registry: Any) -> list[str]:
    """Require the deploy input to name the registry's exact build handoff."""

    candidate_rebind = registry.get("candidate_rebind") if isinstance(registry, dict) else None
    if not isinstance(candidate_rebind, dict):
        return ["release gate registry has no canonical candidate_rebind build binding"]
    if candidate_rebind.get("to_candidate_sha") != request.get("candidate_sha"):
        return ["candidate_rebind does not bind the requested candidate_sha"]
    if candidate_rebind.get("to_manifest_digest") != request.get("manifest_digest"):
        return ["candidate_rebind does not bind the requested manifest_digest"]
    build_run = candidate_rebind.get("build_run")
    if not isinstance(build_run, dict):
        return ["candidate_rebind has no canonical Runtime Release build run"]
    if str(build_run.get("run_id") or "") != str(request.get("manifest_run_id") or ""):
        return ["release_lease_request.manifest_run_id does not match candidate_rebind.build_run.run_id"]
    errors: list[str] = []
    if build_run.get("phase") != "build":
        errors.append("candidate_rebind.build_run must name the build phase")
    if build_run.get("conclusion") != "success":
        errors.append("candidate_rebind.build_run must be successful")
    if build_run.get("event") != "workflow_dispatch":
        errors.append("candidate_rebind.build_run must be a Runtime Release workflow_dispatch")
    return errors


def _runtime_release_inputs(lease: dict[str, Any], request: dict[str, Any], manifest: dict[str, Any]) -> dict[str, str]:
    components = manifest.get("components")
    if not isinstance(components, dict):
        raise RuntimeReleaseDispatchError("manifest components are unavailable")
    images: dict[str, str] = {}
    for component in ("api", "web", "worker", "scheduler"):
        value = (components.get(component) or {}).get("image") if isinstance(components.get(component), dict) else None
        if not isinstance(value, str) or "@sha256:" not in value:
            raise RuntimeReleaseDispatchError("manifest does not contain every immutable Runtime Release image")
        images[f"{component}_image"] = value
    encoded_lease = base64.b64encode(
        json.dumps(lease, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
    ).decode("ascii")
    return {
        "phase": "deploy",
        "environment": str(request["target_environment"]),
        "release_sha": str(lease["candidate_sha"]),
        "task_id": str(lease["task_id"]),
        "release_lease": encoded_lease,
        "manifest_run_id": str(request["manifest_run_id"]),
        "manifest_digest": str(lease["manifest_digest"]),
        **images,
    }


def _remote_ref_lines(root: Path, remote: str, patterns: list[str]) -> list[str] | None:
    """Return ``git ls-remote`` output lines, or ``None`` if the remote cannot be read.

    ``None`` means "unknown", never "no such ref": a network failure, an
    authentication failure, and a timeout are all indistinguishable from the
    outside, so none of them may be reported as a definitive answer.
    """
    try:
        proc = subprocess.run(
            ["git", "ls-remote", remote, *patterns],
            cwd=root,
            env=_git_no_replace_env(),
            capture_output=True,
            text=True,
            check=False,
            timeout=REMOTE_QUERY_TIMEOUT_SECONDS,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    if proc.returncode != 0:
        return None
    return proc.stdout.splitlines()


def resolve_ref_sha(root: Path, ref: str, *, repository: str | None = None) -> str | None:
    """Resolve *ref* to the exact commit the configured GitHub repository holds.

    Only the configured repository's remote is read. There is deliberately no
    fallback to ``origin``, to `refs/remotes/*`, or to local branches: the lease
    binds the deploy to the commit GitHub will actually check out, and a local
    clone is evidence of what some worktree fetched at some point, not of what
    the remote holds now. A ref that cannot be read as an exact commit -- unknown,
    ambiguous, unreachable, or unpeelable -- returns ``None`` so the caller blocks
    rather than signing a lease against a guess.

    Annotated tags are peeled: GitHub runs the commit a tag points at, so the tag
    object's own SHA is never the answer.
    """
    if repository is None or not _REPOSITORY.fullmatch(str(repository).strip()):
        return None
    if not ref or SHA_PATTERN.fullmatch(ref) or not _REF_PATTERN.fullmatch(ref):
        return None

    remote = f"https://github.com/{str(repository).strip()}.git"
    branch_ref = f"refs/heads/{ref}"
    tag_ref = f"refs/tags/{ref}"
    peeled_tag_ref = f"{tag_ref}^{{}}"

    lines = _remote_ref_lines(root, remote, [branch_ref, tag_ref, peeled_tag_ref])
    if lines is None:
        return None

    found: dict[str, str] = {}
    for line in lines:
        parts = line.split()
        if len(parts) < 2:
            continue
        sha, ref_name = parts[0].strip(), parts[1].strip()
        if ref_name in (branch_ref, tag_ref, peeled_tag_ref) and SHA_PATTERN.fullmatch(sha):
            found[ref_name] = sha

    # An annotated tag reports the tag object under `refs/tags/<ref>` and the
    # commit it points at under `refs/tags/<ref>^{}`. A lightweight tag reports
    # only the former, which is already a commit.
    tag_sha = found.get(peeled_tag_ref) or found.get(tag_ref)
    branch_sha = found.get(branch_ref)

    if branch_sha and tag_sha and branch_sha != tag_sha:
        # `workflow_dispatch` takes a bare ref name and resolves the collision
        # server-side. Which commit runs is then not something the Supervisor can
        # state, so it does not sign a lease claiming to know.
        return None
    return branch_sha or tag_sha


def check_dispatch_ref_errors(
    settings: dict[str, Any],
    candidate_sha: str,
    root: Path,
    *,
    ref_resolver: Callable[..., str | None] = resolve_ref_sha,
    expected_ref_sha: str | None = None,
    mismatch_error: str | None = None,
    stop_on_mismatch: bool = True,
) -> tuple[str | None, list[str]]:
    """Verify that dispatch_ref resolves in git and is compatible with candidate_sha.

    Returns (resolved_ref_sha, errors). When *expected_ref_sha* is supplied and
    differs from the resolved remote commit, never fetches commit objects. When
    *stop_on_mismatch* is True (default), also returns immediately before
    running ancestry checks.
    """
    dispatch_ref = str(settings.get("dispatch_ref") or DEFAULT_DISPATCH_REF).strip()
    if not dispatch_ref:
        return None, ["dispatch_ref is missing or empty"]
    if SHA_PATTERN.fullmatch(dispatch_ref):
        return None, ["dispatch_ref must be a git branch or tag reference, not a commit SHA"]
    if not _REF_PATTERN.fullmatch(dispatch_ref):
        return None, [f"dispatch_ref {dispatch_ref!r} is not a valid git branch or tag reference"]
    repository = str(settings.get("github_repository") or "").strip()
    ref_sha = ref_resolver(root, dispatch_ref, repository=repository)
    if ref_sha is None:
        return None, [
            f"dispatch_ref {dispatch_ref!r} does not resolve to exactly one commit in "
            f"{repository or 'the configured repository'}; a lease is never signed against "
            "a local ref or an unreadable remote"
        ]
    mismatch = expected_ref_sha is not None and ref_sha != expected_ref_sha
    if mismatch and stop_on_mismatch:
        return ref_sha, [mismatch_error or _DISPATCH_REF_MOVED]
    if not mismatch and candidate_sha != ref_sha:
        _ensure_commit_present(root, repository, ref_sha)
    ancestry_errors = check_candidate_ancestry(candidate_sha, ref_sha, root)
    if mismatch:
        ancestry_errors = [*ancestry_errors, mismatch_error or _DISPATCH_REF_MOVED]
    return ref_sha, ancestry_errors


def trusted_dispatch_source(
    config: dict[str, Any],
    target_environment: str,
    *,
    candidate_sha: str,
    root: Path,
    github_repository: str | None,
    dispatch_ref: str | None,
    dispatch_ref_sha: str | None,
    state_uri: str | None,
    ref_resolver: Callable[..., str | None] = resolve_ref_sha,
) -> tuple[dict[str, Any] | None, list[str]]:
    """Return the settings an operator's issuance must use, or why it may not be issued.

    What the operator names is only compared. Store, repository and ref are the ones
    this Supervisor would use for the environment, and the commit is the one the
    configured remote holds now, by the same rules as its own issuance. An unknown or
    different source is refused before the remote is asked, a store opened or a key read.
    """
    errors = dispatch_binding_errors(
        github_repository=github_repository, dispatch_ref=dispatch_ref, dispatch_ref_sha=dispatch_ref_sha, required=True,
    )
    issuer, settings_errors = issuer_settings(config)
    if issuer is None:
        return None, [*errors, *(settings_errors or [_ISSUER_NOT_ENABLED])]
    settings = _settings_for_environment(issuer, target_environment)
    if settings["state_uri"] is None:
        return None, [*errors, _ENVIRONMENT_NOT_MAPPED]
    if errors:
        return None, errors
    if canonical_repository(github_repository) != settings["github_repository"]:
        errors.append("github_repository is not the repository the trusted settings name")
    if dispatch_ref != settings["dispatch_ref"]:
        errors.append(f"dispatch_ref is not the trusted ref of {target_environment}")
    if not _same_store(state_uri, settings["state_uri"]):
        errors.append(f"state store is not the trusted store of {target_environment}")
    if errors:
        return None, errors
    ref_sha, errors = check_dispatch_ref_errors(
        settings,
        candidate_sha,
        root,
        ref_resolver=ref_resolver,
        expected_ref_sha=dispatch_ref_sha,
        mismatch_error=f"dispatch_ref_sha is not the commit {settings['github_repository']} holds at {dispatch_ref!r}",
    )
    return (None if errors else dict(settings, dispatch_ref_sha=ref_sha)), errors


def dispatch_runtime_release(
    *,
    lease: dict[str, Any],
    request: dict[str, Any],
    manifest: dict[str, Any],
    settings: dict[str, Any],
) -> None:
    """Dispatch only the reviewed Runtime Release deploy phase via stdin.

    The base64 lease is a bearer credential. It is supplied to ``gh api`` via
    stdin so it never appears in a process argument, status file, activity log,
    receipt, or captured command output.
    """
    dispatch_ref = str(settings.get("dispatch_ref") or DEFAULT_DISPATCH_REF).strip()
    if not dispatch_ref or SHA_PATTERN.fullmatch(dispatch_ref) or not _REF_PATTERN.fullmatch(dispatch_ref):
        raise RuntimeReleaseDispatchError(f"invalid dispatch_ref: {dispatch_ref!r}")

    payload = {
        "ref": dispatch_ref,
        "inputs": _runtime_release_inputs(lease, request, manifest),
    }
    command = [
        "gh",
        "api",
        "--method",
        "POST",
        f"repos/{settings['github_repository']}/actions/workflows/{RUNTIME_RELEASE_WORKFLOW_ID}/dispatches",
        "--input",
        "-",
    ]
    try:
        result = subprocess.run(
            command,
            input=json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8"),
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            check=False,
            timeout=30,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise RuntimeReleaseDispatchError("Runtime Release dispatch is not confirmed") from exc
    if result.returncode != 0:
        raise RuntimeReleaseDispatchError("Runtime Release dispatch is not confirmed")


def _status_still_reserved(
    config: dict[str, Any],
    *,
    task_id: str,
    fingerprint: str,
    expected_state: str = "issuing",
    expected_issuance: dict[str, Any] | None = None,
    expected_request: dict[str, Any] | None = None,
    expected_history: list[Any] | None = None,
    allow_withdrawn: bool = True,
) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any]] | None:
    latest = load_status(config)
    task = _task_index(latest, task_id, config=config)
    if not isinstance(task, dict):
        return None
    request = task.get(REQUEST_FIELD)
    issuance = task.get(ISSUANCE_FIELD)
    compared_request = expected_request
    if (
        allow_withdrawn and isinstance(expected_request, dict)
        and isinstance(request, dict) and request.get("status") != "approved"
    ):
        # Withdrawal of this exact approval permits only its existing refusal
        # and cleanup path, before and after the issued receipt alike. All other
        # request fields and the receipt stay pinned, and a request that is not
        # approved is always refused, so this never leads to a dispatch.
        compared_request = dict(expected_request, status=request.get("status"))
    if (
        not isinstance(request, dict)
        or request_fingerprint(task_id, request) != fingerprint
        or not isinstance(issuance, dict)
        or issuance.get("state") != expected_state
        or issuance.get("request_fingerprint") != fingerprint
        or (expected_issuance is not None and not json_values_equal(issuance, expected_issuance))
        or (expected_request is not None and not json_values_equal(request, compared_request))
        or (expected_history is not None and not json_values_equal(task.get(ISSUANCE_HISTORY_FIELD, []), expected_history))
    ):
        return None
    return latest, task, request


def _revalidate_reserved_admission(
    config: dict[str, Any],
    *,
    task_id: str,
    fingerprint: str,
    settings: dict[str, Any],
    root: Path,
    archive_dir: Path,
    ref_resolver: Callable[..., str | None],
    current_time: Callable[[], datetime],
    commit_status: Callable[[dict[str, Any], dict[str, Any]], bool],
    expected_state: str = "issuing",
    expected_issuance: dict[str, Any] | None = None,
    expected_request: dict[str, Any] | None = None,
    expected_history: list[Any] | None = None,
    state_store: LeaseStateStore | None = None,
    durable_record: dict[str, Any] | None = None,
    public_key: Any = None,
    is_issuing_recovery: bool = False,
    initial_admission: bool = False,
    public_key_loader: Callable[..., Any] | None = None,
    pending_lease_id: str | None = None,
    allow_withdrawn: bool = True,
    is_prewrite: bool = False,
    seen_originals: list[dict[str, Any]] | None = None,
    reserved_history: list[Any] | None = None,
    receipt_ref_sha: str | None = None,
    expected_dispatch_ref_sha: str | None = None,
    state_store_factory: Callable[..., LeaseStateStore] | None = None,
    loaded_issuer: dict[str, Any] | None = None,
) -> tuple[
    dict[str, Any],
    dict[str, Any],
    dict[str, Any],
    str | None,
    list[str],
    Any,
    dict[str, Any] | None,
    list[dict[str, Any]],
    list[str],
    _LeaseReconciliation,
] | None:
    """Single fixed-order revalidation shared by pre-write and pre-dispatch paths.

    Order per call (one pass):
      1. ref, then registry and manifest: the ref query is slow, and eligibility
         withdrawn while it runs must be seen
      2. archive nonce & archive dependencies
      3. enumerate & direct-read native durable store
      4. final board read, eligibility evaluation, then the clock, authorization
         and cleanup policy: a deadline passed during any read counts

    A store that cannot be opened (None) or read is one refusal among the others:
    whatever was read before the failure is still classified and reported.
    """
    before = _status_still_reserved(
        config,
        task_id=task_id,
        fingerprint=fingerprint,
        expected_state=expected_state,
        expected_issuance=expected_issuance,
        expected_request=expected_request,
        expected_history=expected_history,
        allow_withdrawn=allow_withdrawn,
    )
    if before is None:
        return None
    status_hint, _, request_before = before
    candidate_sha = str(request_before.get("candidate_sha") or "")

    # 1. Remote ref, then release inputs committed at that exact SHA.
    expected_ref = receipt_ref_sha if receipt_ref_sha is not None else expected_dispatch_ref_sha
    expected_mismatch = (
        _DISPATCH_REF_MOVED
        if receipt_ref_sha is not None
        else f"dispatch_ref_sha is not the commit {settings['github_repository']} holds at {settings['dispatch_ref']!r}"
    )
    ref_sha, ref_errors = check_dispatch_ref_errors(
        settings,
        candidate_sha,
        root,
        ref_resolver=ref_resolver,
        expected_ref_sha=expected_ref,
        mismatch_error=expected_mismatch if expected_ref is not None else None,
        stop_on_mismatch=(receipt_ref_sha is None),
    )
    if receipt_ref_sha is not None and ref_sha is not None and ref_sha != receipt_ref_sha and _DISPATCH_REF_MOVED not in ref_errors:
        # The receipt pins the commit this release runs from, a compatible newer one included.
        ref_errors = [*ref_errors, _DISPATCH_REF_MOVED]
    if expected_dispatch_ref_sha is not None and ref_sha is not None and ref_sha != expected_dispatch_ref_sha and expected_mismatch not in ref_errors:
        ref_errors = [*ref_errors, expected_mismatch]
    source_refused = bool(ref_errors) or not isinstance(ref_sha, str) or not SHA_PATTERN.fullmatch(ref_sha)
    stop_evidence_reads = source_refused and receipt_ref_sha is None
    if stop_evidence_reads:
        evidence_ref_sha: str | None = None
        registry, manifest, input_errors = None, None, []
    else:
        evidence_ref_sha = receipt_ref_sha if receipt_ref_sha is not None else ref_sha
        registry, manifest, input_errors = _read_release_inputs(
            root,
            candidate_sha,
            ref_sha=evidence_ref_sha,
            repository=settings.get("github_repository"),
        )

    # 2. Archive nonce and archive dependencies.
    archive_spent, archive_unknown = _nonce_reuse_errors(
        {}, task_id, fingerprint, _safe_digest(request_before.get("nonce")),
        archive_dir=archive_dir, config=config,
    )
    archived_dep_states = resolve_archived_dependency_states(status_hint, task_id, archive_dir)

    # 3. Enumerate and direct-read native durable store once.
    mid = _status_still_reserved(
        config,
        task_id=task_id,
        fingerprint=fingerprint,
        expected_state=expected_state,
        expected_issuance=expected_issuance,
        expected_request=expected_request,
        expected_history=expected_history,
        allow_withdrawn=allow_withdrawn,
    )
    if mid is None:
        return None
    _, reconciled_task, _ = mid
    reconciled_history = deepcopy(reconciled_task.get(ISSUANCE_HISTORY_FIELD, []))
    stored: list[tuple[str, dict[str, Any]]] = []
    snapshots: list[dict[str, Any]] = []
    records: list[tuple[dict[str, Any], list[dict[str, Any]]]] = []
    reconciled_ids: list[str] = []
    originals: list[dict[str, Any]] = []
    durable_errors: list[str] = []
    history_uncertain = pending_seen = False
    lookup_failed = state_store is None
    # Resolved once, and after the store reads unless one of them has to be verified to be placed.
    verification_key = cache(
        lambda: _resolve_public_key(public_key_loader, settings) if initial_admission else public_key)
    current_view, retired_views, history_untrusted, history_unattributed = _history_by_store(
        reconciled_task, settings
    )
    entries = [
        entry for entry in (reconciled_task.get(ISSUANCE_FIELD), *(_issuance_history(reconciled_task) or []))
        if isinstance(entry, dict)
    ]
    store_factory = state_store_factory or LeaseStateStore
    retired_snapshots: list[dict[str, Any]] = []
    retired: list[tuple[dict[str, Any], list[dict[str, Any]]]] = []
    retired_uncertain = retired_failed = False
    for retired_uri, view in retired_views:
        # Reconcile every retired store independently in its own buffers before
        # combining results: a copy in one retired store must never settle a
        # missing or unconfirmed record attributed to another store.
        store_snapshots: list[dict[str, Any]] = []
        store_records: list[tuple[dict[str, Any], list[dict[str, Any]]]] = []
        store_stored: list[tuple[str, dict[str, Any]]] = []
        try:
            uncertain, failed, _ = _reconciled_durable_records(
                store_factory(retired_uri, require_existing=True), task_id, view,
                store_snapshots, store_records,
                entries=entries, state_uri=retired_uri, stored=store_stored,
                verification_key=verification_key,
            )
        except Exception:
            uncertain, failed = False, True
        retired_snapshots.extend(store_snapshots)
        retired.extend(store_records)
        retired_uncertain, retired_failed = retired_uncertain or uncertain, retired_failed or failed
    if state_store is not None:
        try:
            history_uncertain, lookup_failed, pending_seen = _reconciled_durable_records(
                state_store,
                task_id,
                current_view,
                snapshots,
                records,
                entries=entries,
                state_uri=settings["state_uri"],
                stored=stored,
                verification_key=verification_key,
                pending_lease_id=pending_lease_id,
                expected_lease_id=durable_record["lease_id"] if durable_record is not None else None,
            )
        except Exception:
            lookup_failed = True
        # What was seen before a failed lookup is still evidence to keep.
        # A record found under the id about to be written may claim nothing: keep the id itself.
        reconciled_ids = [*([pending_lease_id] if pending_seen else []),
                          *(value for row in snapshots for value in _claimed_lease_ids(row))]
        # A listed original stays evidence whether its direct read failed or found nothing.
        originals = [
            row for row in snapshots
            if isinstance(row.get("lease"), dict)
            and _record_envelope_matches(row, row["lease"])
            and _has_exact_lease_ownership(row["lease"], task_id, request_before)
        ]
        if seen_originals is not None:
            seen_originals.extend(originals)
        if durable_record is not None and not lookup_failed:
            latest_dur = next(
                (row for row, _ in records if row.get("lease_id") == durable_record["lease_id"]),
                None,
            )
            if latest_dur is None:
                latest_dur = next(
                    (row for row in snapshots if row.get("lease_id") == durable_record["lease_id"]),
                    None,
                )
            if not json_values_equal(latest_dur, durable_record):
                used = (
                    latest_dur is not None
                    and isinstance(latest_dur.get("lease"), dict)
                    and _is_same_or_transitioned(durable_record, latest_dur)
                    and _terminal_transition_is_consistent(latest_dur, latest_dur["lease"], current_time())
                )
                durable_errors.extend([
                    _CURRENT_LEASE_CONFLICT,
                    _CURRENT_LEASE_USED if used else _HISTORICAL_RECORD_CORRUPTED,
                ])
    if initial_admission:
        public_key = verification_key()
    if not is_prewrite and not lookup_failed:
        if originals and (expected_issuance is None or expected_request is None or not _checkpoint_owned_records(
            config, task_id=task_id, fingerprint=fingerprint, records=originals,
            expected_issuance=expected_issuance, expected_request=expected_request,
            expected_history=expected_history, commit_status=commit_status,
        )):
            return None

    # 4. Final board read, authorization, nonce, eligibility, and single cleanup condition.
    latest = _status_still_reserved(
        config,
        task_id=task_id,
        fingerprint=fingerprint,
        expected_state=expected_state,
        expected_issuance=expected_issuance,
        expected_request=expected_request,
        expected_history=expected_history,
        allow_withdrawn=allow_withdrawn,
    )
    if latest is None:
        return None
    status, task, request = latest
    history = task.get(ISSUANCE_HISTORY_FIELD, [])
    if not json_values_equal(history, reconciled_history) or (
        # A withdrawal retires an original only on the exact history it was reserved with.
        reserved_history is not None and request.get("status") != "approved"
        and not json_values_equal(history, reserved_history)
    ):
        history_uncertain = True
    try:
        reconciliation = _classify_approval_leases(
            snapshots, records,
            history_uncertain or history_untrusted or history_unattributed or retired_uncertain,
            task_id, request, fingerprint, public_key, manifest, current_time,
            expected_github_repository=settings.get("github_repository"),
            expected_dispatch_ref=settings.get("dispatch_ref"),
            expected_dispatch_ref_sha=receipt_ref_sha,
            retired=retired,
            retired_snapshots=retired_snapshots,
            has_retired_stores=bool(settings["retired_state_uris"]),
            source_refused=stop_evidence_reads,
        )
    except Exception:
        reconciliation = _LeaseReconciliation(snapshots, public_key=public_key)
        lookup_failed = True
    reconciliation.stored = stored
    conflicts: list[str] = []
    if history_untrusted:
        reconciliation.unowned_errors.append(_HISTORY_STORE_UNTRUSTED)
    if retired_failed and not lookup_failed:
        reconciliation.unowned_errors.insert(0, _LEASE_LOOKUP_FAILED)
    if lookup_failed:
        reconciliation.unowned_errors.insert(0, _LEASE_LOOKUP_FAILED)
    elif durable_record is None:
        if reconciliation.owned and not initial_admission:
            conflicts.append(_CURRENT_LEASE_CONFLICT)
    elif not any(
        json_values_equal(row, durable_record) for row in reconciliation.owned
    ) and durable_record["lease_id"] not in reconciliation.confirmed_current_ids:
        conflicts.append(_HISTORICAL_RECORD_CORRUPTED)

    board_spent, board_unknown = _nonce_reuse_errors(
        status, task_id, fingerprint, _safe_digest(request.get("nonce")),
        archive_dir=None, config=config,
    )
    # Each source names only the refusals it has proved. Everything else, git
    # relationships, dependencies, the registry and expiry included, stays off this list.
    confirmed = [*archive_spent, *board_spent]
    if stop_evidence_reads:
        eligibility_errors = dependency_errors(
            status, task_id, archive_dir=None, archived_states=archived_dep_states,
        )
        binding_errors: list[str] = []
        build_errors: list[str] = []
    else:
        eligibility_errors = issuance_errors(
            status=status,
            registry=registry,
            manifest=manifest,
            manifest_errors=input_errors,
            task_id=task_id,
            target_environment=str(request.get("target_environment") or ""),
            release_sha=evidence_ref_sha or "",
            archive_dir=None,
            root=root,
            archived_states=archived_dep_states,
        )
        binding_errors = _exact_binding_errors(request, registry, manifest)
        build_errors = _build_run_binding_errors(request, registry)
    now = current_time()
    if any(_has_lapsed(row["lease"], public_key, now) for row in reconciliation.owned):
        reconciliation.owned_errors.append("an original of this approval has expired")
    config_drift_errors = _effective_config_errors(config, loaded_issuer=loaded_issuer)
    errors = [
        *config_drift_errors,
        *request_errors(status, task, request, now=now, confirmed=confirmed),
        *binding_errors,
        *build_errors,
        *input_errors, *ref_errors, *durable_errors,
        *archive_spent, *archive_unknown, *board_spent, *board_unknown, *eligibility_errors,
    ]
    if (
        public_key is None
        and _VERIFICATION_MATERIAL_UNAVAILABLE not in reconciliation.owned_errors
        and _VERIFICATION_MATERIAL_UNAVAILABLE not in reconciliation.unowned_errors
        and _VERIFICATION_MATERIAL_UNAVAILABLE not in errors
    ):
        errors.append(_VERIFICATION_MATERIAL_UNAVAILABLE)
    if not initial_admission:
        errors.extend([*reconciliation.owned_errors, *reconciliation.unowned_errors, *conflicts])
    if durable_record is not None and _has_lapsed(durable_record["lease"], public_key, now):
        errors.append(_LEASE_LAPSED)

    cleanup_records = reconciliation.cleanup_candidates(
        [*errors, *conflicts], confirmed, is_issuing_recovery=is_issuing_recovery, expected_record=durable_record,
    )
    return status, task, request, ref_sha, errors, registry, manifest, cleanup_records, reconciled_ids, reconciliation


def _refusal_errors(
    status: dict[str, Any], task: dict[str, Any], request: dict[str, Any], reasons: list[str], *, now: datetime,
) -> list[str]:
    """Assemble what every refusal receipt says, whichever branch refuses.

    The request, its dates included, is judged again at the time of writing.
    *reasons* starts with everything the last admission found (release inputs, this
    approval's originals, other leases) and adds what the branch itself refuses.
    """
    return [*request_errors(status, task, request, now=now), *reasons]


def _record_blocked(
    config: dict[str, Any],
    status: dict[str, Any],
    task: dict[str, Any],
    request: dict[str, Any],
    fingerprint: str,
    settings: dict[str, Any],
    errors: list[str],
    *,
    commit_status: Callable[[dict[str, Any], dict[str, Any]], bool],
    current_time: Callable[[], datetime],
    dispatch_ref_sha: str | None = None,
    lease_id: str | None = None,
    lease_ids: list[str] | None = None,
    lease_state_uncertain: bool = False,
    reservation_not_attempted: bool = False,
    issuance_not_attempted: bool = False,
    owned_records: list[dict[str, Any]] | None = None,
    expected_issuance: dict[str, Any] | None = None,
    expected_request: dict[str, Any] | None = None,
    expected_history: list[Any] | None = None,
    exclude_unwritten_lease_ids: list[str] | None = None,
    allow_withdrawn: bool = True,
    retire_unwritten: bool = False,
) -> bool:
    _, task_id_field = _schema_fields(config)
    task_id = str(task.get(task_id_field, task.get("id")) or "").strip()
    for _ in range(2):
        if expected_issuance is not None:
            if retire_unwritten:
                latest = load_status(config)
                live_task = _task_index(latest, task_id, config=config)
                if not isinstance(live_task, dict) or not json_values_equal(
                    live_task.get(ISSUANCE_FIELD), expected_issuance
                ):
                    return False
                status, task = latest, live_task
                request = expected_request if isinstance(expected_request, dict) else request
                commit_expected_request = live_task.get(REQUEST_FIELD)
                commit_expected_history = live_task.get(ISSUANCE_HISTORY_FIELD, [])
            else:
                reserved = _status_still_reserved(
                    config, task_id=task_id, fingerprint=fingerprint,
                    expected_issuance=expected_issuance, expected_request=expected_request,
                    expected_history=expected_history, allow_withdrawn=allow_withdrawn,
                )
                if reserved is None:
                    return False
                status, task, request = reserved
                commit_expected_request = request
                commit_expected_history = expected_history
        else:
            commit_expected_request = expected_request
            commit_expected_history = expected_history
        effective_ref_sha = dispatch_ref_sha
        if effective_ref_sha is None and isinstance(expected_issuance, dict):
            saved_ref_sha = expected_issuance.get("dispatch_ref_sha")
            if isinstance(saved_ref_sha, str) and SHA_PATTERN.fullmatch(saved_ref_sha):
                effective_ref_sha = saved_ref_sha
        record = _issuance_record(
            state="blocked",
            task_id=task_id,
            request=request,
            fingerprint=fingerprint,
            settings=settings,
            receipt=_receipt(
                None,
                errors=_refusal_errors(status, task, request, errors, now=current_time()),
                issued_at=_utc(),
                github_repository=settings.get("github_repository"),
                dispatch_ref=settings.get("dispatch_ref", DEFAULT_DISPATCH_REF),
                dispatch_ref_sha=effective_ref_sha,
            ),
            updated_at=_utc(),
        )
        owned_record_ids = {
            row.get("lease_id") for row in (owned_records or [])
            if isinstance(row, dict) and isinstance(row.get("lease_id"), str)
        }
        excluded_unwritten = (
            {
                value for value in (exclude_unwritten_lease_ids or [])
                if isinstance(value, str) and value not in owned_record_ids
            }
            if issuance_not_attempted and not lease_state_uncertain
            else set()
        )
        previous = task.get(ISSUANCE_FIELD)
        previous_originals: list[dict[str, Any]] = []
        if isinstance(previous, dict) and previous.get("request_fingerprint") == fingerprint:
            previous_receipt = previous.get("receipt")
            if isinstance(previous_receipt, dict):
                prev_lease_id = previous_receipt.get("lease_id")
                if isinstance(prev_lease_id, str) and prev_lease_id in excluded_unwritten:
                    prev_lease_id = None
                lease_id = lease_id or prev_lease_id
                previous_ids = previous_receipt.get("related_lease_ids", [])
                if isinstance(previous_ids, list):
                    safe_prev_ids: list[str] = []
                    for value in previous_ids:
                        if isinstance(value, str) and LEASE_ID_PATTERN.fullmatch(value):
                            if value not in excluded_unwritten:
                                safe_prev_ids.append(value)
                        else:
                            lease_state_uncertain = True
                    lease_ids = [*(lease_ids or []), *safe_prev_ids]
                else:
                    lease_state_uncertain = True
                lease_state_uncertain = lease_state_uncertain or previous_receipt.get("lease_state_uncertain") is True
                known_ids = [
                    previous_receipt.get("lease_id"),
                    *(previous_ids if isinstance(previous_ids, list) else []),
                ]
                validated = _validated_owned_lease_receipts(
                    previous,
                    previous_receipt,
                    known_ids=known_ids,
                    required_ids=_required_owned_lease_ids(previous, previous_receipt),
                )
                if validated is None:
                    lease_state_uncertain = True
                else:
                    previous_originals = [
                        row for row in validated if row["lease_id"] not in excluded_unwritten
                    ]
            else:
                lease_state_uncertain = True
        safe_ids = sorted({
            value for value in [lease_id, *(lease_ids or [])]
            if isinstance(value, str) and LEASE_ID_PATTERN.fullmatch(value)
        })
        if isinstance(lease_id, str) and LEASE_ID_PATTERN.fullmatch(lease_id):
            record["receipt"]["lease_id"] = lease_id
        related_ids = [value for value in safe_ids if value != record["receipt"]["lease_id"]]
        if related_ids:
            # These are lookup pointers, not claims that another approval's lease
            # has this refusal's request identity or signature/nonce digests.
            record["receipt"]["related_lease_ids"] = related_ids
        if lease_state_uncertain:
            record["receipt"]["lease_state_uncertain"] = True
        if reservation_not_attempted:
            record["receipt"]["reservation_not_attempted"] = True
        if issuance_not_attempted and not lease_state_uncertain:
            record["receipt"]["issuance_not_attempted"] = True
        if previous_originals:
            record["receipt"]["owned_lease_receipts"] = deepcopy(previous_originals)
        _retain_owned_receipts(record["receipt"], owned_records or [])
        if not retire_unwritten and not _receipt_is_replaceable(task, fingerprint):
            # The refusal has nowhere to be stored without destroying the evidence
            # it is about. Leave the board alone and make the reason visible once.
            _report_kept_evidence(config, task_id, fingerprint, record)
            return False
        if _commit_result(
            config, status, task, record, commit_status=commit_status,
            expected_issuance=expected_issuance,
            expected_request=commit_expected_request,
            expected_history=commit_expected_history,
        ):
            _write_activity(config, "release_lease_issue_blocked", task_id=str(task["id"]), record=record)
            return True
        # A refusal is safety evidence too. A revision-only race must not leave
        # an empty issuing receipt that can recover A' next cycle. Retry once
        # on a fresh revision, ONLY while the exact reservation/request/history
        # still belong to us; retain all unrelated competing board updates.
        if expected_issuance is None:
            return False
    return False


def _resolve_public_key(
    loader: Callable[..., Any] | None,
    settings: dict[str, Any],
) -> Any | None:
    if loader is not None:
        try:
            return loader(settings.get("secret_reference"))
        except TypeError:
            try:
                return loader()
            except Exception:
                return None
        except Exception:
            return None
    if "public_key" in settings and isinstance(settings["public_key"], Ed25519PublicKey):
        return settings["public_key"]
    if "public_key_pem" in settings:
        pem = settings["public_key_pem"]
        try:
            return load_public_key_material(pem if isinstance(pem, bytes) else pem.encode("utf-8"))
        except Exception:
            return None
    try:
        return load_public_key()
    except Exception:
        return None


def _has_exact_lease_ownership(
    lease: Any,
    task_id: str,
    request: dict[str, Any],
) -> bool:
    """Return True only when a lease is provably bound to this exact request."""
    if not isinstance(lease, dict):
        return False
    if str(lease.get("task_id") or "").strip() != task_id:
        return False
    if lease.get("candidate_sha") != request.get("candidate_sha"):
        return False
    if lease.get("manifest_digest") != request.get("manifest_digest"):
        return False
    if lease.get("target_environment") != request.get("target_environment"):
        return False
    if lease.get("allowed_action") != request.get("action", DEFAULT_ACTION):
        return False
    expected_fp = request_fingerprint(task_id, request)
    if lease.get("request_fingerprint") != expected_fp:
        return False
    if str(lease.get("approval_id") or "") != str(request.get("approval_id") or ""):
        return False
    if lease.get("approval_nonce_digest") != _safe_digest(request.get("nonce")):
        return False
    if not json_values_equal(lease.get(LINEAGE_RECOVERY_FIELD), request.get(LINEAGE_RECOVERY_FIELD)):
        return False
    return True


def _history_receipts(
    task: dict[str, Any], task_id: str, state_uri: Any,
) -> tuple[dict[str, list[dict[str, Any]]], list[dict[str, Any]], bool]:
    """Collect lookup pointers and approvals whose write outcome needs evidence.

    A null id is not a no-write receipt, and neither is any message: earlier
    writers used one text both with and without a durable original. Only the
    writer's own structural proof settles it; everything else goes to the
    existing reconciliation of originals.
    """
    by_lease_id: dict[str, list[dict[str, Any]]] = {}
    unresolved: list[dict[str, Any]] = []
    history = _issuance_history(task)
    malformed = history is None
    for entry in history or []:
        receipt = entry.get("receipt")
        if not isinstance(receipt, dict):
            malformed = True
            continue
        # A record that lost its request settles nothing, whatever it says happened.
        malformed = malformed or not _keeps_its_request(entry)
        lease_id = receipt.get("lease_id")
        raw_related = receipt.get("related_lease_ids", [])
        if not isinstance(raw_related, list):
            malformed = True
            related_list: list[Any] = []
        else:
            related_list = raw_related
        validated_originals = _validated_owned_lease_receipts(
            entry,
            receipt,
            known_ids=[lease_id, *related_list],
            required_ids=_required_owned_lease_ids(entry, receipt),
        )
        if validated_originals is None:
            malformed = True
            originals = {}
        else:
            originals = {original["lease_id"]: original for original in validated_originals}
        for related_id in related_list:
            if not isinstance(related_id, str):
                malformed = True
                continue
            # Preserve each confirmed original's own native receipt. Genuine
            # other-approval pointers require a read but inherit no attribution;
            # new-writer terminal records must never downgrade their own lease
            # to a bare lookup pointer by dropping owned_lease_receipts.
            if related_id in originals:
                pointer = dict(entry, receipt=originals[related_id])
            else:
                pointer = {
                    "receipt": {"lease_id": related_id},
                    "_disallow_owner_fingerprint": entry["request_fingerprint"],
                }
            by_lease_id.setdefault(related_id, []).append(pointer)
        if isinstance(lease_id, str):
            by_lease_id.setdefault(lease_id, []).append(entry)
            if lease_id in originals:
                by_lease_id[lease_id].append(dict(entry, receipt=originals[lease_id]))
        # Full native receipts already bind a known lease, as do lookup-only
        # pointers unless the writer explicitly retained an uncertain outcome.
        if lease_id is not None and not receipt.get("lease_state_uncertain"):
            continue
        # A refusal without a nonce digest never held a reservation to write for.
        if entry.get("state") != "blocked" or receipt.get("lease_state_uncertain") or not (
            (receipt.get("issuance_not_attempted") is True and _names_its_own_approval(entry, task_id, state_uri))
            or receipt.get("reservation_not_attempted") is True
            or entry.get("approval_nonce_digest", "missing") is None
        ):
            unresolved.append(entry)
    return by_lease_id, unresolved, malformed


def _history_by_store(
    task: dict[str, Any], settings: dict[str, Any],
) -> tuple[dict[str, Any], list[tuple[str, dict[str, Any]]], bool, bool]:
    """Split the card's history by the store that can vouch for each entry.

    A lease id means something only in the store it was recorded with: not finding it
    in another one proves nothing, and neither does a copy found there. Returns the
    present store's view, a view for every retired store of the requested environment,
    whether any entry names a store that is neither of them or was written for
    another environment, and whether any non-unreserved entry lost its store or
    environment attribution. Every retired store is read, whatever the history says.
    """
    history = _issuance_history(task)
    if history is None:
        return task, [], False, False  # Damaged; the present store's reading refuses it.
    request = task.get(REQUEST_FIELD)
    environment = request.get("target_environment") if isinstance(request, dict) else None
    present: list[Any] = []
    retired: list[tuple[str, list[Any]]] = [(uri, []) for uri in settings["retired_state_uris"]]
    untrusted = False
    unattributed = False
    for entry in history:
        uri = entry.get("state_uri")
        receipt = entry.get("receipt") if isinstance(entry.get("receipt"), dict) else {}
        # What was refused before reserving never had a store to write to.
        unreserved = (
            entry.get("state") == "blocked"
            and not receipt.get("lease_state_uncertain")
            and receipt.get("lease_id") is None
            and not receipt.get("related_lease_ids")
            and not receipt.get("owned_lease_receipts")
            and (
                receipt.get("reservation_not_attempted") is True
                or entry.get("approval_nonce_digest", "missing") is None
            )
        )
        if unreserved:
            present.append(entry)
            continue
        entry_env = entry.get("target_environment")
        if _parse_valid_state_uri(uri) is None or entry_env not in _TARGET_ENVIRONMENTS:
            unattributed = True
            continue
        if _same_store(uri, settings["state_uri"]):
            present.append(entry)
            continue
        vouching = (
            next((kept for known, kept in retired if _same_store(uri, known)), None)
            if entry_env == environment
            else None
        )
        if vouching is not None:
            vouching.append(entry)
        else:
            untrusted = True
    views = [(uri, {ISSUANCE_HISTORY_FIELD: kept}) for uri, kept in retired]
    return {**task, ISSUANCE_HISTORY_FIELD: present}, views, untrusted, unattributed


def _names_its_own_approval(entry: dict[str, Any], task_id: str, state_uri: Any) -> bool:
    """Return True when a receipt of this writer still names the approval it reserved.

    Only a request that passed request_errors is ever reserved, and its fingerprint
    covers the card, the approval, its nonce and the whole release. A damaged field
    breaks one or the other, and the binding covers what the fingerprint does not.
    An original could only have gone to the named store.
    """
    lineage = {LINEAGE_RECOVERY_FIELD: entry[_LINEAGE_DIGEST_FIELD]} if _LINEAGE_DIGEST_FIELD in entry else {}
    release = dict(entry, action=DEFAULT_ACTION)
    return (
        _REQUEST_DIGEST_FIELD in entry and _keeps_its_request(entry)
        and entry.get("task_id") == task_id and _same_store(entry.get("state_uri"), state_uri)
        and isinstance(entry.get("approval_id"), str) and bool(entry["approval_id"].strip())
        and not _release_identity_errors(release)
        and entry.get("request_fingerprint") == _identity_fingerprint(
            task_id, release, entry.get("approval_nonce_digest"), lineage)
    )


def _never_written(
    entries: list[dict[str, Any]], task_id: str, state_uri: Any, stored: list[tuple[str, dict[str, Any]]],
    verification_key: Callable[[], Any],
) -> bool:
    """Return True when every reservation ended before its original could be written.

    Both native backends write only after the original's id and digest were committed
    to the reservation, and a replaced reservation can no longer take that commit.
    An intact reservation of this writer without them therefore never wrote, as long
    as no record in *stored*, damaged ones included, names its approval. That is the
    complete listing this reconciliation was judged on, never a second one.
    Searching by a damaged identity finds nothing, so that search proves nothing.
    Earlier writers had no such checkpoint and recorded no request_digest.
    """
    for entry in entries:
        receipt = entry.get("receipt")
        if not (
            _recognizable_issuance(entry) and entry["state"] == "issuing"
            and _names_its_own_approval(entry, task_id, state_uri) and all(k in receipt for k in (*_APPROVAL_FIELDS, LINEAGE_RECOVERY_FIELD))
            and receipt["lease_id"] is None
            and not any(k in receipt for k in ("related_lease_ids", "owned_lease_receipts", "lease_state_uncertain"))
        ):
            return False
    return not _records_naming(stored, entries, task_id, verification_key)


def _names(row: dict[str, Any], entries: list[dict[str, Any]], *fields: str) -> bool:
    """Return True when a durable record's envelope or lease repeats one of *fields* of *entries*.

    An absent value names nobody, so two of them never match.
    """
    return any(
        isinstance(source.get(field), str) and source[field] == entry.get(field)
        for source in (row, row.get("lease")) if isinstance(source, dict)
        for entry in entries for field in fields
    )


def _is_complete_for_another_task(
    key: str, row: dict[str, Any], entries: list[dict[str, Any]], task_id: str, lease_ids: set[str],
) -> bool:
    """Return True for a whole record of another task, under its own *key*, that repeats nothing but a nonce of *entries*."""
    lease = row.get("lease")
    return (
        isinstance(lease, dict) and isinstance(lease.get("task_id"), str) and lease["task_id"].strip() not in ("", task_id)
        and _claimed_lease_ids(row) == [key, key] and all(isinstance(lease.get(field), str) for field in _APPROVAL_FIELDS)
        and _record_envelope_matches(row, lease)
        and key not in lease_ids and not _names(row, entries, "request_fingerprint")
    )


def _records_naming(
    stored: list[tuple[str, dict[str, Any]]], entries: list[dict[str, Any]], task_id: str,
    verification_key: Callable[[], Any], *, lease_ids: set[str] = frozenset(),
) -> list[tuple[str, dict[str, Any]]]:
    """Return every listed record that is evidence of *entries*: the one rule for that question.

    Any single identity is enough, in the envelope or in the lease: the fingerprint,
    the nonce digest or a known lease id. Damage may have left only one of them, or
    none: a record stored under a known lease id is evidence whatever it still says.
    Only a lease verifiably signed for another task may share a nonce: that reuse is
    judged by the nonce check, and says nothing about what this task wrote.
    """
    return [
        (key, row) for key, row in stored
        if (not lease_ids.isdisjoint((key, *_claimed_lease_ids(row))) or _names(row, entries, "request_fingerprint", "approval_nonce_digest"))
        and not (
            _is_complete_for_another_task(key, row, entries, task_id, lease_ids)
            and verification_key() is not None and not _signature_is_unverified(row["lease"], verification_key())
        )
    ]


def _claimed_lease_ids(record: dict[str, Any]) -> list[str]:
    """Return the lease ids a durable record claims: its envelope's, then its payload's. Neither is its key."""
    payload = record.get("lease")
    ids = (record.get("lease_id"), payload.get("lease_id") if isinstance(payload, dict) else None)
    return [lease_id for lease_id in ids if isinstance(lease_id, str) and LEASE_ID_PATTERN.fullmatch(lease_id)]


def _immutable_record(record: dict[str, Any]) -> dict[str, Any]:
    """The complete original, excluding only native lifecycle transition fields."""
    return {k: v for k, v in record.items() if k != "state" and k not in _TRANSITION_DATA_FIELDS}


def _is_same_or_transitioned(listed: dict[str, Any], latest: dict[str, Any]) -> bool:
    """Return True when *latest* is *listed*, unchanged or after one native CAS transition."""
    if json_values_equal(listed, latest):
        return True
    return (
        listed.get("state") == STATE_ISSUED
        and latest.get("state") in (STATE_CONSUMED, STATE_REVOKED)
        and not _has_transition_data(listed)
        and json_values_equal(_immutable_record(listed), _immutable_record(latest))
    )


def _has_transition_data(record: dict[str, Any]) -> bool:
    return any(record.get(field) is not None for field in _TRANSITION_DATA_FIELDS)


def _record_envelope_matches(record: dict[str, Any], stored_lease: dict[str, Any]) -> bool:
    """Return True when a record's own fields repeat the lease it holds, as every native writer does."""
    issued_by = record.get("issued_by")
    return isinstance(issued_by, str) and bool(issued_by.strip()) and all(
        json_values_equal(record.get(field), stored_lease.get(field))
        for field in (
            "lease_id", "issued_at", "expires_at",
            "request_fingerprint", "approval_id", "approval_nonce_digest",
        )
    )


def _is_unused_record(record: Any) -> bool:
    """Return True for a self-consistent issued record that no transition has touched."""
    return (
        isinstance(record, dict)
        and isinstance(record.get("lease"), dict)
        and record.get("state") == STATE_ISSUED
        and not _has_transition_data(record)
        and _record_envelope_matches(record, record["lease"])
    )


def _revoke_unused_lease(state_store: LeaseStateStore, record: dict[str, Any], *, reason: str) -> None:
    """Retire a lease only while its durable record is still exactly the one judged.

    The native transition checks the complete snapshot under its lock or at
    the generation it writes. A separate get cannot provide that guarantee.
    """
    try:
        state_store.revoke(record["lease"], reason=reason, expected_record=record)
    except Exception:
        pass


def _reconciled_durable_records(
    state_store: LeaseStateStore,
    task_id: str,
    task: dict[str, Any],
    snapshots: list[dict[str, Any]],
    reconciled: list[tuple[dict[str, Any], list[dict[str, Any]]]],
    *,
    entries: list[dict[str, Any]],
    state_uri: Any,
    stored: list[tuple[str, dict[str, Any]]],
    verification_key: Callable[[], Any],
    pending_lease_id: str | None = None,
    expected_lease_id: str | None = None,
) -> tuple[bool, bool, bool]:
    """Read every durable lease of the task twice and keep what both reads support.

    The store is listed once, into *stored*; every question about it, by task,
    lease id, fingerprint or nonce, is answered from that one listing. *task* carries
    the history this store can vouch for; *entries* is all of the card's, by which
    any store may hold evidence of it.
    Adds every record of the task to *snapshots* and every reconciled record, with the
    receipts that name it, to *reconciled*. Returns whether any evidence is
    contradictory or missing, whether a direct read failed (that refuses, but it
    does not hide what the other reads settled), and whether any record is stored
    under or names *pending_lease_id*, which nothing was written to yet. One lease
    id is one lease, this approval's own included, stored under that id and nowhere
    else: a record listed under another key is not the one a direct read finds, even
    when their contents agree. The listing and the later
    direct read may straddle a native transition, and anything else that differs
    is a conflict. A contradictory record refuses, but it is evidence of nothing:
    it is never counted as an active lease and never justifies a revocation.
    """
    stored.extend(state_store.list_keyed_records())
    own_records = [(key, row) for key, row in stored if leases_for_task([row], task_id)]
    snapshots.extend(row for _, row in own_records)
    history_receipts, unresolved, uncertain = _history_receipts(task, task_id, state_uri)
    listed: dict[str, list[dict[str, Any]]] = {lease_id: [] for lease_id in history_receipts}
    if (
        isinstance(expected_lease_id, str)
        and LEASE_ID_PATTERN.fullmatch(expected_lease_id)
        and expected_lease_id != pending_lease_id
    ):
        listed.setdefault(expected_lease_id, [])
    lookup_failed = False
    current = task.get(ISSUANCE_FIELD, {})
    receipt = current.get("receipt", {}) if isinstance(current, dict) else {}
    current_originals: list[dict[str, Any]] = []
    if isinstance(receipt, dict):
        raw_related = receipt.get("related_lease_ids", [])
        if not isinstance(raw_related, list):
            uncertain = True
            related_list: list[Any] = []
        else:
            related_list = raw_related
        validated_originals = _validated_owned_lease_receipts(
            current,
            receipt,
            known_ids=[receipt.get("lease_id"), *related_list],
            required_ids=_required_owned_lease_ids(current, receipt),
        )
        if validated_originals is None:
            uncertain = True
        else:
            current_originals = validated_originals
        for original in current_originals:
            if original["lease_id"] != pending_lease_id:
                listed.setdefault(original["lease_id"], [])
        if receipt.get("lease_state_uncertain") is True:
            uncertain = True
        for lease_id in [receipt.get("lease_id"), *related_list]:
            if (
                isinstance(lease_id, str)
                and LEASE_ID_PATTERN.fullmatch(lease_id)
                and lease_id != pending_lease_id
            ):
                listed.setdefault(lease_id, [])
    pending_seen = False
    if pending_lease_id is not None and LEASE_ID_PATTERN.fullmatch(pending_lease_id):
        try:
            pending_seen = state_store.get(pending_lease_id) is not None
        except Exception:
            lookup_failed = True
    # A damaged record may no longer name the task. It is still this task's evidence, and
    # it joins that lease's listing: a second row, or one its direct read contradicts.
    known_ids = {*listed, *(lease_id for _, row in own_records for lease_id in _claimed_lease_ids(row)),
                 *([pending_lease_id] if pending_lease_id is not None else [])}
    for key, row in _records_naming(stored, entries, task_id, verification_key, lease_ids=known_ids):
        if leases_for_task([row], task_id):
            continue
        if _is_complete_for_another_task(key, row, entries, task_id, known_ids):
            # Not proven to be that task's own. The native classifier says why.
            reconciled.append((row, []))
        else:
            snapshots.append(row)
            own_records.append((key, row))
    # A record belongs to the key it is stored under. One that claims another id, or claims
    # its own too little to be trusted without a receipt, settles nothing for either.
    contested: set[str] = set()
    for key, row in own_records:
        claims = _claimed_lease_ids(row)
        pending_seen = pending_seen or pending_lease_id in (key, *claims)
        if {key, *claims} == {key} and (key in history_receipts or len(claims) == 2):
            listed.setdefault(key, []).append(row)
        else:
            uncertain = True
            contested.update((key, *claims))
    uncertain = uncertain or pending_seen

    for lease_id, rows in listed.items():
        try:
            latest = state_store.get(lease_id) if LEASE_ID_PATTERN.fullmatch(lease_id) else None
        except Exception:
            lookup_failed = True
            continue
        if latest is not None:
            snapshots.append(latest)
        # The listing is complete, so a record only the later read finds contradicts it.
        if latest is None or lease_id in contested or len(rows) != 1 or not _is_same_or_transitioned(rows[0], latest):
            uncertain = True
        else:
            receipts = list(history_receipts.get(lease_id, []))
            # A current checkpoint permits recovery only while its first
            # original still matches. It is not a spent historical issuance.
            # On mismatch feed the pointer to the native historical classifier,
            # which refuses safely and cannot treat A' as an owned CAS baseline.
            for original in current_originals:
                if original["lease_id"] != lease_id:
                    continue
                pointer = dict(current, state="blocked", receipt=original)
                if not _historical_record_identity_matches(
                    latest, latest.get("lease") if isinstance(latest.get("lease"), dict) else {},
                    task_id=task_id, expected_lease_id=lease_id, history_entry=pointer,
                    require_durable_digest=True,
                ):
                    receipts.append(pointer)
            reconciled.append((latest, receipts))
    unmatched: list[dict[str, Any]] = []
    for entry in unresolved:
        receipt = entry["receipt"]
        matches = []
        for record, receipts in reconciled:
            lease = record.get("lease")
            lease_id = record.get("lease_id")
            if receipt.get("lease_id") not in (None, lease_id) or not isinstance(lease, dict):
                continue
            # Resolve only the exact original, never a terminal OTHER approval.
            # Several confirmed duplicates are several originals, not ambiguity.
            pointer = dict(entry, receipt=dict(receipt, lease_id=lease_id))
            if all(k in lease and k in entry and json_values_equal(lease[k], entry[k]) for k in (
                "task_id", "candidate_sha", "manifest_digest", "target_environment", *_APPROVAL_FIELDS,
            )) and (
                _historical_record_identity_matches(record, lease, task_id=task_id,
                    expected_lease_id=lease_id, history_entry=pointer)
            ):
                matches.append((receipts, pointer))
        if not matches:
            unmatched.append(entry)
        for receipts, pointer in matches:
            # Lifecycle/signature/schema validation remains in the single native
            # classification below, just as for an explicitly named original.
            receipts.append(pointer)
    if unmatched and not lookup_failed:
        uncertain = not _never_written(unmatched, task_id, state_uri, stored, verification_key) or uncertain
    return uncertain, lookup_failed, pending_seen


class _ReconciledRecord:
    """Let the native verifier judge the one record that reconciliation settled on."""

    def __init__(self, record: dict[str, Any]) -> None:
        self._record = record

    def get(self, lease_id: str) -> dict[str, Any] | None:
        return self._record if self._record.get("lease_id") == lease_id else None


def _is_native_lease_document(
    record: dict[str, Any], stored_lease: dict[str, Any], public_key: Any, *, task_id: str, now: datetime
) -> bool:
    """Return True when the native verifier faults at most the lease's validity window.

    The lifecycle state and the window are classified by the caller; every other
    native rule (version, required fields, formats, task) decides whether the
    signed document can be interpreted at all.
    """
    try:
        window_errors = _validity_window_errors(stored_lease, now)
        errors = verify_lease(
            stored_lease,
            public_key=public_key,
            state_store=_ReconciledRecord(dict(record, state=STATE_ISSUED)),
            expected_task_id=task_id,
            expected_action=None,
            now=now,
        )
    except OverflowError:
        return True  # The caller's window check refuses timestamps it cannot compare.
    return all(error in window_errors for error in errors)


def _historical_record_identity_matches(
    record: dict[str, Any],
    stored_lease: dict[str, Any],
    *,
    task_id: str,
    expected_lease_id: str,
    history_entry: dict[str, Any],
    require_durable_digest: bool = False,
) -> bool:
    """Return True when a durable historical record matches its trusted receipt."""
    if record.get("lease_id") != expected_lease_id:
        return False
    if stored_lease.get("lease_id") != expected_lease_id:
        return False
    if str(stored_lease.get("task_id") or "").strip() != task_id:
        return False
    disallowed_fp = history_entry.get("_disallow_owner_fingerprint")
    if disallowed_fp is not None and stored_lease.get("request_fingerprint") == disallowed_fp:
        return False
    receipt = history_entry.get("receipt") if isinstance(history_entry.get("receipt"), dict) else {}
    if require_durable_digest and "durable_record_digest" not in receipt:
        return False
    if "durable_record_digest" in receipt and receipt["durable_record_digest"] != _stable_digest(
        _immutable_record(record), ensure_ascii=True,
    ):
        return False

    native_pointer = (
        "schema_version" in history_entry
        and receipt.get("event") == "lease_issue_blocked"
        and receipt.get("nonce_digest") is None and receipt.get("signature_digest") is None
    )

    def _differs(field: str, recorded: Any, actual: Any) -> bool:
        if field == "github_repository" and canonical_repository(recorded) is not None:
            return canonical_repository(recorded) != canonical_repository(actual)
        return not json_values_equal(recorded, actual)

    def _disagrees(field: str, actual: Any) -> bool:
        # Native lookup pointers carry explicit null lease placeholders. Legacy
        # receipts may omit a field, but an explicit malformed value is damage,
        # not permission to skip its identity/digest check.
        sources = (history_entry,) if native_pointer else (receipt, history_entry)
        return any(field in source and _differs(field, source[field], actual) for source in sources)

    for field in (
        "task_id",
        "release_id",
        "candidate_sha",
        "manifest_digest",
        "target_environment",
        "allowed_action",
        "issued_at",
        "expires_at",
        "request_fingerprint",
        "approval_id",
        "approval_nonce_digest",
    ):
        if field in _APPROVAL_FIELDS and not any(k in stored_lease for k in _APPROVAL_FIELDS):
            # Early signed leases did not attest approval markers. A complete
            # early receipt binds them by signed identity and bearer digests;
            # never invent a missing marker or treat this as reusable ownership.
            if not native_pointer and not any(k in receipt for k in (*_APPROVAL_FIELDS, LINEAGE_RECOVERY_FIELD)):
                continue
        if _disagrees(field, stored_lease.get(field)):
            return False
    if not native_pointer and ("schema_version" in history_entry or LINEAGE_RECOVERY_FIELD in receipt):
        if not json_values_equal(stored_lease.get(LINEAGE_RECOVERY_FIELD), receipt.get(LINEAGE_RECOVERY_FIELD)):
            return False
    has_source_receipt = not native_pointer and "github_repository" in receipt
    for field in _SOURCE_RECEIPT_FIELDS:
        if field in stored_lease or has_source_receipt:
            if native_pointer and field == "dispatch_ref_sha" and history_entry.get(field) is None:
                continue
            if _disagrees(field, stored_lease.get(field)):
                return False
    sig = stored_lease.get("signature")
    sig = sig if isinstance(sig, dict) else {}
    if _disagrees("signature_key_id", sig.get("key_id")):
        return False
    # Lookup-only pointers have no bearer digests to compare. In particular,
    # do not encode untrusted signature text before the native verifier has
    # classified it. Present digests remain mandatory comparisons.
    sources = (history_entry,) if native_pointer else (receipt, history_entry)
    for field, value in (("nonce_digest", stored_lease.get("nonce")), ("signature_digest", sig.get("value"))):
        if any(field in source for source in sources):
            try:
                if _disagrees(field, _safe_digest(value)):
                    return False
            except UnicodeEncodeError:
                return False
    return True


def _terminal_transition_is_consistent(
    record: dict[str, Any],
    stored_lease: dict[str, Any],
    now: datetime,
) -> bool:
    """Verify a consumed/revoked durable record matches both native CAS backends."""
    if not _record_envelope_matches(record, stored_lease):
        return False
    state = record.get("state")
    own, other = (
        (("consumed_at", "consumed_by"), ("revoked_at", "revoked_reason"))
        if state == STATE_CONSUMED
        else (("revoked_at", "revoked_reason"), ("consumed_at", "consumed_by"))
    )
    actor = record.get(own[1])
    if not isinstance(actor, str) or not actor.strip():
        return False
    if any(record.get(field) is not None for field in other):
        return False
    transitioned_at = _parse_aware_timestamp(record.get(own[0]))
    # The Supervisor and the runner stamp these times on different machines, so
    # allow the lease module's own clock tolerance and nothing more.
    skew = timedelta(seconds=NOT_BEFORE_SKEW_SECONDS)
    if transitioned_at is None or transitioned_at > now + skew:
        return False
    try:
        window_errors = _validity_window_errors(stored_lease, transitioned_at)
        # Native admission verifies the window BEFORE consume acquires its
        # local lock / GCS generation. That wait has no upper time bound. Both
        # consumed and revoked may therefore be stamped after expiry; neither
        # may precede issuance or claim a future transition.
    except (OverflowError, TypeError):
        return False
    return all(error.startswith(_LEASE_EXPIRED_AT) for error in window_errors)


def _signature_is_unverified(stored_lease: dict[str, Any], public_key: Any) -> bool:
    try:
        return bool(signature_errors(stored_lease, public_key=public_key))
    except UnicodeEncodeError:
        # Text with no UTF-8 encoding has no signed bytes to verify.
        return True


def _unowned_lease_conflict(
    record: dict[str, Any],
    public_key: Any | None,
    now: datetime,
    *,
    task_id: str,
    request: dict[str, Any],
    fingerprint: str,
    history_entries: list[dict[str, Any]],
) -> tuple[str | None, bool]:
    """Return ``(refusal reason, confirmed active)`` for a lease this request cannot reuse.

    The reason is None only for another approval's provably finished lease.
    Signature verification precedes trusting any stored field, every uncertainty
    refuses, and an uncertain record is never reported as an active lease.
    """
    if not _is_known_lease_state(record.get("state")):
        return _UNKNOWN_LEASE_STATE, False
    stored_lease = record.get("lease")
    if not isinstance(stored_lease, dict):
        return _HISTORICAL_RECORD_CORRUPTED, False
    if public_key is None:
        return _VERIFICATION_MATERIAL_UNAVAILABLE, False
    if _signature_is_unverified(stored_lease, public_key):
        return _HISTORICAL_SIGNATURE_UNVERIFIABLE, False
    if not all(
        _historical_record_identity_matches(
            record,
            stored_lease,
            task_id=task_id,
            expected_lease_id=entry["receipt"]["lease_id"],
            history_entry=entry,
        )
        for entry in history_entries
    ):
        return _HISTORICAL_RECORD_CORRUPTED, False
    if not _record_envelope_matches(record, stored_lease) or not _is_native_lease_document(
        record, stored_lease, public_key, task_id=task_id, now=now
    ):
        return _HISTORICAL_RECORD_CORRUPTED, False

    # The signature is good, so the approval markers are attested. A lease signed
    # for this approval is never "another approval", whatever else it binds.
    current_conflict: str | None = None
    nonce_digest = _safe_digest(request.get("nonce"))
    if stored_lease.get("request_fingerprint") == fingerprint or (
        nonce_digest is not None and stored_lease.get("approval_nonce_digest") == nonce_digest
    ):
        current_conflict = (
            _CURRENT_LEASE_USED
            if _has_exact_lease_ownership(stored_lease, task_id, request)
            else _CURRENT_LEASE_MISMATCH
        )
    if record.get("state") != STATE_ISSUED:
        if not _terminal_transition_is_consistent(record, stored_lease, now):
            return _HISTORICAL_RECORD_CORRUPTED, False
        if current_conflict is None and stored_lease.get("target_environment") != request.get("target_environment"):
            return _CROSS_ENVIRONMENT_LEASE, False
        return current_conflict, False
    if _has_transition_data(record):
        return _HISTORICAL_RECORD_CORRUPTED, False
    try:
        # Reuse canonical validity-window rules so skew and max-TTL bounds match verify_lease.
        window_errors = _lease_window_errors(stored_lease, now.astimezone(UTC))
    except OverflowError:
        return _HISTORICAL_TIMESTAMPS_UNCERTAIN, False
    if not window_errors:
        return current_conflict or _OTHER_APPROVAL_ACTIVE, True
    if len(window_errors) == 1 and window_errors[0].startswith(_LEASE_EXPIRED_AT):
        if current_conflict is None and stored_lease.get("target_environment") != request.get("target_environment"):
            return _CROSS_ENVIRONMENT_LEASE, False
        return current_conflict, False
    if any(
        "must be an rfc3339 timestamp with a timezone" in err.lower()
        or "lease.expires_at must be after lease.issued_at" in err.lower()
        for err in window_errors
    ):
        return _HISTORICAL_TIMESTAMPS_UNCERTAIN, False
    return _HISTORICAL_VALIDITY_WINDOW_INVALID, False


_ISSUANCE_THREAD_LOCKS_GUARD = threading.Lock()
_ISSUANCE_THREAD_LOCKS: dict[Path, threading.RLock] = {}
_ISSUANCE_LOCK_DEPTH = threading.local()


@contextlib.contextmanager
def _task_issuance_lock(config: dict[str, Any]) -> Iterator[None]:
    """Serialize durable lease creation against concurrent reservation blocking.

    Ordered strictly OUTER to ``ai-status.json.lock`` (which ``commit_status``
    acquires internally) so cross-process and cross-thread writers cannot
    deadlock while ensuring a reservation cannot transition to ``blocked``
    between a fresh writer's final pre-write check and its durable create.
    Re-entrant per thread and lock path so nested ``_commit_result`` calls do
    not self-deadlock on ``flock``.
    """
    status_path = config_path(config, "status_file").resolve()
    lock_path = status_path.with_name(f"{status_path.stem}.release-issuance.json.lock")
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    with _ISSUANCE_THREAD_LOCKS_GUARD:
        thread_lock = _ISSUANCE_THREAD_LOCKS.setdefault(lock_path, threading.RLock())
    depths = getattr(_ISSUANCE_LOCK_DEPTH, "counts", None)
    if depths is None:
        depths = {}
        _ISSUANCE_LOCK_DEPTH.counts = depths
    with thread_lock:
        current_depth = depths.get(lock_path, 0)
        if current_depth == 0:
            handle = lock_path.open("a+", encoding="utf-8")
            try:
                fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
            except Exception:
                handle.close()
                raise
            handles = getattr(_ISSUANCE_LOCK_DEPTH, "handles", None)
            if handles is None:
                handles = {}
                _ISSUANCE_LOCK_DEPTH.handles = handles
            handles[lock_path] = handle
        depths[lock_path] = current_depth + 1
        try:
            yield
        finally:
            remaining = depths[lock_path] - 1
            if remaining == 0:
                depths.pop(lock_path, None)
                handle = _ISSUANCE_LOCK_DEPTH.handles.pop(lock_path, None)
                if handle is not None:
                    try:
                        fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
                    finally:
                        handle.close()
            else:
                depths[lock_path] = remaining


@contextlib.contextmanager
def _issuance_write_guard(
    config: dict[str, Any],
    *,
    task_id: str,
    fingerprint: str,
    row: dict[str, Any],
    current_time: Callable[[], datetime],
    expected_issuance: dict[str, Any],
    expected_request: dict[str, Any],
    expected_history: list[Any] | None,
    loaded_issuer: dict[str, Any] | None = None,
    refusal_errors: list[str] | None = None,
) -> Iterator[bool]:
    """Serialize final authorization and durable create with ordinary board writes.

    No canonical commit is made inside this guard: checkpointing happens before
    entry, and receipt/sync happen after exit, so the status lock is never taken
    recursively (including through a status-launcher subprocess).
    """
    with _task_issuance_lock(config), status_write_lock(config):
        reserved = _status_still_reserved(
            config,
            task_id=task_id,
            fingerprint=fingerprint,
            expected_state="issuing",
            expected_issuance=expected_issuance,
            expected_request=expected_request,
            expected_history=expected_history,
            allow_withdrawn=False,
        )
        if reserved is None:
            if refusal_errors is not None:
                latest = load_status(config)
                live_task = _task_index(latest, task_id, config=config)
                live_req = live_task.get(REQUEST_FIELD) if isinstance(live_task, dict) else None
                if isinstance(live_task, dict) and isinstance(live_req, dict) and live_req.get("status") != "approved":
                    refusal_errors.extend(_sanitize_errors(request_errors(latest, live_task, live_req, now=current_time())))
                if not refusal_errors:
                    refusal_errors.append(_AUTHORIZATION_CHANGED)
            yield False
            return
        latest_status, latest_task, latest_request = reserved
        now = current_time()
        guard_errors = list(request_errors(latest_status, latest_task, latest_request, now=now))
        lease = row.get("lease") if isinstance(row, dict) else None
        if not isinstance(lease, dict):
            guard_errors.append("lease payload is unavailable")
        else:
            guard_errors.extend(_lease_window_errors(lease, now))
        guard_errors.extend(_effective_config_errors(config, loaded_issuer=loaded_issuer))
        if guard_errors:
            if refusal_errors is not None:
                refusal_errors.extend(_sanitize_errors(guard_errors))
            yield False
            return
        yield True


def _reservation_checkpointed_lease_ids(reservation: dict[str, Any]) -> set[str]:
    """Return every valid lease id already checkpointed onto *reservation*."""
    receipt = reservation.get("receipt")
    if not isinstance(receipt, dict):
        return set()
    candidate_ids: set[str] = set()
    raw_id = receipt.get("lease_id")
    if isinstance(raw_id, str) and LEASE_ID_PATTERN.fullmatch(raw_id):
        candidate_ids.add(raw_id)
    raw_related = receipt.get("related_lease_ids")
    if isinstance(raw_related, list):
        for value in raw_related:
            if isinstance(value, str) and LEASE_ID_PATTERN.fullmatch(value):
                candidate_ids.add(value)
    raw_originals = receipt.get("owned_lease_receipts")
    if isinstance(raw_originals, list):
        for row in raw_originals:
            if isinstance(row, dict):
                value = row.get("lease_id")
                if isinstance(value, str) and LEASE_ID_PATTERN.fullmatch(value):
                    candidate_ids.add(value)
    return candidate_ids


def _reservation_write_cannot_be_excluded(
    state_store: LeaseStateStore | None,
    reservation: dict[str, Any],
    *,
    stored: list[tuple[str, dict[str, Any]]],
    lookup_failed: bool,
) -> bool:
    """Return True if a checkpointed lease on *reservation* may have been written or is unknown."""
    candidate_ids = _reservation_checkpointed_lease_ids(reservation)
    if not candidate_ids:
        return False
    if state_store is None or lookup_failed:
        return True
    seen_by_id: dict[str, list[dict[str, Any]]] = {}
    for key, row in stored:
        for lease_key in (key, *_claimed_lease_ids(row)):
            seen_by_id.setdefault(lease_key, []).append(row)
    for lease_id in sorted(candidate_ids):
        rows = seen_by_id.get(lease_id)
        if rows:
            if any(not _is_known_lease_state(row.get("state")) for row in rows):
                return True
            continue
        try:
            if state_store.get(lease_id) is not None:
                return True
        except Exception:
            return True
    return False


def _current_lease_errors(
    record: dict[str, Any],
    *,
    public_key: Any,
    task_id: str,
    request: dict[str, Any],
    fingerprint: str,
    now: datetime,
    manifest: dict[str, Any] | None = None,
    expected_github_repository: str | None = None,
    expected_dispatch_ref: str | None = None,
    expected_dispatch_ref_sha: str | None = None,
    source_refused: bool = False,
) -> list[str]:
    """Verify this approval's own durable lease against its exact request.

    A stored value that makes the verifier raise is a refusal like any other;
    letting it escape would leave the reservation `issuing` with no receipt.
    """
    lease = record["lease"]
    try:
        verify_errs = verify_lease(
            lease,
            public_key=public_key,
            state_store=_ReconciledRecord(record),
            expected_task_id=task_id,
            expected_candidate_sha=str(request.get("candidate_sha") or ""),
            expected_manifest_digest=str(request.get("manifest_digest") or ""),
            expected_environment=str(request.get("target_environment") or ""),
            expected_action=str(request.get("action") or DEFAULT_ACTION),
            expected_request_fingerprint=fingerprint,
            expected_approval_id=str(request.get("approval_id") or ""),
            expected_approval_nonce_digest=_safe_digest(request.get("nonce")),
            expected_github_repository=expected_github_repository,
            expected_dispatch_ref=expected_dispatch_ref,
            expected_dispatch_ref_sha=expected_dispatch_ref_sha,
            now=now,
        )
    except UnicodeEncodeError:
        return ["lease signature does not verify against the configured public key"]
    except OverflowError:
        return ["lease timestamps are outside the comparable range"]
    if not isinstance(manifest, dict):
        if not source_refused:
            verify_errs.append(_MANIFEST_UNAVAILABLE)
    elif not verify_errs and lease.get("release_id") != manifest.get("release_id"):
        verify_errs.append(_RELEASE_ID_MISMATCH)
    return verify_errs


@dataclass
class _LeaseReconciliation:
    """Evidence from the existing two-read reconciliation and native verifier."""

    snapshots: list[dict[str, Any]]
    owned: list[dict[str, Any]] = dataclass_field(default_factory=list)
    verified: list[dict[str, Any]] = dataclass_field(default_factory=list)
    owned_errors: list[str] = dataclass_field(default_factory=list)
    unowned_errors: list[str] = dataclass_field(default_factory=list)
    active_unowned_count: int = 0
    confirmed_current_ids: list[str] = dataclass_field(default_factory=list)
    public_key: Any = None
    # The one complete listing all of this was judged on.
    stored: list[tuple[str, dict[str, Any]]] = dataclass_field(default_factory=list)
    # The owned_errors that verified originals prove.
    confirmed: list[str] = dataclass_field(default_factory=list)

    def cleanup_candidates(
        self, refusals: list[str], confirmed: list[str], *, is_issuing_recovery: bool,
        expected_record: dict[str, Any] | None = None,
    ) -> list[dict[str, Any]]:
        """Return the originals to revoke: only when the fixed list explains every refusal.

        The list, and the only place that adds to it:
          - the approval was withdrawn (request_errors)
          - its nonce was already used (_nonce_reuse_errors)
          - the original names another release, or has verified duplicates
            (_classify_approval_leases)
          - an interrupted issuance competes with another active approval (here)
        Any other refusal, dependencies, the registry and expiry included,
        keeps the original until it expires by itself.
        """
        listed = {*confirmed, *self.confirmed, *([_OTHER_APPROVAL_ACTIVE] if is_issuing_recovery else [])}
        refusals = [*refusals, *self.owned_errors, *self.unowned_errors]
        if not refusals or not listed.issuperset(refusals) or (
            expected_record is not None
            and not any(json_values_equal(row, expected_record) for row in self.owned)
        ):
            # A later listing must never replace A with A' as the CAS baseline,
            # even if the direct read just before listing still returned A.
            return []
        return self.owned


def _classify_approval_leases(
    snapshots: list[dict[str, Any]], records: list[tuple[dict[str, Any], list[dict[str, Any]]]],
    uncertain: bool, task_id: str, request: dict[str, Any], fingerprint: str, public_key: Any,
    manifest: dict[str, Any] | None, current_time: Callable[[], datetime],
    *,
    expected_github_repository: str | None = None,
    expected_dispatch_ref: str | None = None,
    expected_dispatch_ref_sha: str | None = None,
    retired: list[tuple[dict[str, Any], list[dict[str, Any]]]],
    retired_snapshots: list[dict[str, Any]] | None = None,
    has_retired_stores: bool = False,
    source_refused: bool = False,
) -> _LeaseReconciliation:
    """Classify the same evidence at initial, pre-sign and final admission boundaries.

    A record of a *retired* store is never this approval's own. After a store change a
    new approval may only follow a lease that was revoked, or that expired unconsumed,
    and was signed for the same target environment.
    """
    result = _LeaseReconciliation(snapshots, public_key=public_key)
    if any(not _is_known_lease_state(row.get("state")) for row in (*snapshots, *(retired_snapshots or ()))):
        result.unowned_errors.append(_UNKNOWN_LEASE_STATE)
    for record, history_entries in records:
        if (
            not history_entries and _is_unused_record(record)
            and _has_exact_lease_ownership(record["lease"], task_id, request)
        ):
            result.owned.append(record)
            if public_key is not None:
                errors = _current_lease_errors(
                    record, public_key=public_key, task_id=task_id, request=request,
                    fingerprint=fingerprint, now=current_time(), manifest=manifest,
                    expected_github_repository=expected_github_repository,
                    expected_dispatch_ref=expected_dispatch_ref,
                    expected_dispatch_ref_sha=expected_dispatch_ref_sha,
                    source_refused=source_refused,
                )
                result.owned_errors.extend(errors)
                if not errors:
                    result.verified.append(record)
                elif errors == [_RELEASE_ID_MISMATCH]:
                    result.confirmed.extend(errors)
            continue
        conflict, active = _unowned_lease_conflict(
            record, public_key, current_time(), task_id=task_id, request=request,
            fingerprint=fingerprint, history_entries=history_entries,
        )
        result.active_unowned_count += active
        if conflict == _CURRENT_LEASE_USED:
            result.confirmed_current_ids.append(record["lease_id"])
        if conflict in (_CURRENT_LEASE_MISMATCH, _CURRENT_LEASE_USED):
            result.unowned_errors.append(_CURRENT_LEASE_CONFLICT)
        if conflict is None and has_retired_stores and record.get("state") == STATE_CONSUMED:
            # Reverting to a previously shared store must not allow a card that
            # already consumed a lease in that store to re-issue under a new approval.
            conflict = _RETIRED_LEASE_CONSUMED
        if conflict is not None:
            result.unowned_errors.append(conflict)
    for record, history_entries in retired:
        conflict, active = _unowned_lease_conflict(
            record, public_key, current_time(), task_id=task_id, request=request,
            fingerprint=fingerprint, history_entries=history_entries,
        )
        result.active_unowned_count += active
        if conflict is None and record.get("state") == STATE_CONSUMED:
            conflict = _RETIRED_LEASE_CONSUMED
        if conflict is not None:
            result.unowned_errors.append(conflict)
    if uncertain:
        result.unowned_errors.append(_HISTORICAL_RECORD_CORRUPTED)
    if result.owned_errors or len(result.verified) > 1:
        result.owned_errors.insert(0, _CURRENT_LEASE_CONFLICT)
        if len(result.owned) in (1, len(result.verified)):
            result.confirmed.append(_CURRENT_LEASE_CONFLICT)
    if result.owned and public_key is None:
        # Nothing could be verified, so nothing is known to conflict.
        result.owned_errors.append(_VERIFICATION_MATERIAL_UNAVAILABLE)
    return result


def _pending_issued_delivery(record: dict[str, Any]) -> bool:
    # Legacy issued receipts may already have been handed to an operator. Only
    # the explicit pre-delivery checkpoint written by this writer is resumable.
    return record.get("state") == "issued" and record.get("dispatch") == "pending"


def _should_keep_issuing_on_transient_lookup(
    errors: list[str],
    *,
    task_id: str,
    request: dict[str, Any],
    durable_record: dict[str, Any],
    reconciliation: _LeaseReconciliation,
) -> bool:
    """Keep an issuing reservation intact when post-write errors are only transient lookups.

    Confirmed authorization refusals or an observed duplicate original for this
    same approval must still follow the normal revoke/block path.
    """
    # An observed unknown lifecycle is a confirmed contradiction, not an
    # unavailable read. Only a pure query failure can keep delivery pending.
    if set(errors) != {_LEASE_LOOKUP_FAILED}:
        return False
    own_id = durable_record.get("lease_id")
    if any(
        isinstance(row, dict)
        and row.get("lease_id") != own_id
        and _has_exact_lease_ownership(row.get("lease"), task_id, request)
        for row in reconciliation.snapshots
    ):
        return False
    return True


def _process_single_release_task(
    config: dict[str, Any],
    *,
    status: dict[str, Any],
    task_id: str,
    issuer: dict[str, Any],
    root: Path,
    archive_dir: Path,
    commit_status: Callable[[dict[str, Any], dict[str, Any]], bool],
    private_key_loader: Callable[[str], Any],
    public_key_loader: Callable[..., Any] | None,
    dispatch: Callable[..., None] | None,
    ref_resolver: Callable[..., str | None],
    current_time: Callable[[], datetime],
    state_store_factory: Callable[..., LeaseStateStore] | None = None,
    expected_dispatch_ref_sha: str | None = None,
    settings_override: dict[str, Any] | None = None,
) -> tuple[bool, dict[str, Any] | None, list[str]]:
    """Execute the single canonical issuance state machine for one task.

    When *dispatch* is supplied (Supervisor), a verified ``issued`` receipt
    proceeds to ``dispatch``. When *dispatch* is ``None`` (manual CLI), it stops
    after the same canonical ``issued`` commit and post-admission check and
    returns the signed lease so neither entry point can double-issue or bypass
    any approval, nonce, retired-store, or commit-pinned evidence check.
    """
    store_factory = state_store_factory or LeaseStateStore
    timestamp = current_time()
    changed = False
    # Reacquire the full live task before archiving/reserving and after snapshot changes
    live_task = _task_index(status, task_id, config=config)
    if not isinstance(live_task, dict) or REQUEST_FIELD not in live_task:
        return False, None, ["release_lease_request is missing on the canonical task"]
    task = live_task
    request = task.get(REQUEST_FIELD)
    if not isinstance(request, dict):
        return False, None, ["release_lease_request must be an object"]
    fingerprint = request_fingerprint(task_id, request)
    known_lease_ids: list[str] = []
    previous = task.get(ISSUANCE_FIELD)
    is_pending_recovery = (
        isinstance(previous, dict)
        and previous.get("request_fingerprint") == fingerprint
        and _pending_issued_delivery(previous)
    )
    is_issuing_recovery = (
        isinstance(previous, dict)
        and previous.get("request_fingerprint") == fingerprint
        and previous.get("state") == "issuing"
    )
    if is_pending_recovery and not _keeps_its_request(previous, request):
        # A matching fingerprint does not prove the complete authorization is
        # unchanged. Do not adopt a replacement request as the retry baseline.
        return False, None, [_AUTHORIZATION_CHANGED]
    if isinstance(previous, dict) and previous.get("request_fingerprint") == fingerprint:
        if previous.get("state") in _NO_RETRY_STATES and not is_pending_recovery:
            return False, None, [
                f"release approval already reached terminal state {previous['state']!r}; "
                "a new Human/Ops approval is required"
            ]

    settings = (
        dict(settings_override)
        if settings_override is not None
        else _settings_for_environment(issuer, request.get("target_environment"))
    )
    if _issuance_history(task) is None or not _receipt_is_replaceable(task, fingerprint):
        # Refuse before reserving: a new receipt would replace, or build on,
        # evidence that is already damaged (including inner/outer source mismatch).
        changed = _record_blocked(
            config, status, task, request, fingerprint, settings,
            [_HISTORICAL_RECORD_CORRUPTED], commit_status=commit_status, current_time=current_time,
            lease_state_uncertain=is_issuing_recovery,
        ) or changed
        return changed, None, [_HISTORICAL_RECORD_CORRUPTED]

    if is_issuing_recovery and not _settings_match_reservation(previous, settings):
        # Only the recorded store and source can vouch for this approval's lease.
        # Missing repository/SHA or drifted settings keep the reservation intact.
        _report_kept_evidence(config, task_id, fingerprint, dict(
            previous, state="blocked",
            receipt=_receipt(
                None, errors=[_ISSUER_SETTINGS_CHANGED], issued_at=timestamp,
                github_repository=previous.get("github_repository") if isinstance(previous.get("github_repository"), str) else None,
                dispatch_ref=previous.get("dispatch_ref") if isinstance(previous.get("dispatch_ref"), str) else None,
                dispatch_ref_sha=previous.get("dispatch_ref_sha") if isinstance(previous.get("dispatch_ref_sha"), str) else None,
            )))
        return False, None, [_ISSUER_SETTINGS_CHANGED]

    if not is_issuing_recovery and not is_pending_recovery:
        errors = request_errors(status, task, request, now=timestamp)
        spent, unknown = _nonce_reuse_errors(
            status, task_id, fingerprint, _safe_digest(request.get("nonce")), archive_dir=archive_dir, config=config
        )
        errors.extend([*spent, *unknown])
        if settings["state_uri"] is None:
            errors.append(_ENVIRONMENT_NOT_MAPPED)
        if errors:
            changed = _record_blocked(
                config, status, task, request, fingerprint, settings, errors, commit_status=commit_status, current_time=current_time,
                reservation_not_attempted=True,
            ) or changed
            return changed, None, _sanitize_errors(errors)

    if is_pending_recovery:
        if not _settings_match_reservation(previous, settings):
            return False, None, [_ISSUER_SETTINGS_CHANGED]
        public_key = _resolve_public_key(public_key_loader, settings)
        if public_key is None:
            return False, None, [_VERIFICATION_MATERIAL_UNAVAILABLE]
        try:
            state_store = store_factory(settings["state_uri"], require_existing=True)
            durable_record = state_store.get(previous["receipt"]["lease_id"])
        except Exception:
            return False, None, [_LEASE_LOOKUP_FAILED]
        if (
            not isinstance(durable_record, dict)
            or not isinstance(durable_record.get("lease"), dict)
            or not _is_native_lease_document(
                durable_record, durable_record["lease"], public_key,
                task_id=task_id, now=current_time(),
            )
        ):
            return False, None, [_HISTORICAL_RECORD_CORRUPTED]
        return _deliver_issued_release(
            config, task_id=task_id, fingerprint=fingerprint, issuer=issuer,
            issued_record=deepcopy(previous), expected_request=deepcopy(request),
            reserved_history=deepcopy(task.get(ISSUANCE_HISTORY_FIELD, [])),
            settings=settings, root=root, archive_dir=archive_dir,
            commit_status=commit_status, ref_resolver=ref_resolver, current_time=current_time,
            state_store=state_store, durable_record=durable_record, public_key=public_key,
            dispatch=dispatch, state_store_factory=store_factory,
            expected_dispatch_ref_sha=expected_dispatch_ref_sha,
        )

    reserved_request = deepcopy(request)
    if not is_issuing_recovery:
        # Reserve the exact approval BEFORE any external I/O (git ls-remote,
        # Secret Manager, or GCS). Once the initial admission resolves the
        # source commit, we immediately checkpoint it onto this reservation
        # before any key load, signing, or store write.
        pinned_ref_sha: str | None = None
        reservation = _issuance_record(
            state="issuing",
            task_id=task_id,
            request=request,
            fingerprint=fingerprint,
            settings=settings,
            receipt=_receipt(
                None, errors=[], issued_at=timestamp,
                github_repository=settings["github_repository"],
                dispatch_ref=settings["dispatch_ref"],
            ),
            updated_at=timestamp,
        )
        if not _receipt_is_replaceable(task, fingerprint):
            return False, None, [_HISTORICAL_RECORD_CORRUPTED]
        if not _commit_result(config, status, task, reservation, commit_status=commit_status):
            return False, None, [_AUTHORIZATION_CHANGED]
        committed_task = _task_index(status, task_id, config=config) or task
        reserved_history = deepcopy(committed_task.get(ISSUANCE_HISTORY_FIELD, []))
        changed = True
        _write_activity(config, "release_lease_issuance_reserved", task_id=task_id, record=reservation)
    else:
        reservation = deepcopy(previous)
        pinned_ref_sha = reservation["dispatch_ref_sha"]
        reserved_history = deepcopy(task.get(ISSUANCE_HISTORY_FIELD, []))
    reservation_context = {
        "expected_issuance": reservation,
        "expected_request": reserved_request,
        "expected_history": reserved_history,
    }
    known_owned_records: list[dict[str, Any]] = []

    def retire_replaced(live: dict[str, Any], seen=known_owned_records, tid=task_id,
                        fp=fingerprint, req=reserved_request, cfg_settings=settings,
                        context=reservation_context,
                        dispatch_ref_sha: str | None = None) -> bool:
        """Settle our own unwritten reservation once a newer authorization displaced it.

        Nothing was signed, so this refusal is final. The CAS still names our
        exact reservation: another writer's reservation, request, history and
        notes are all kept.
        """
        saved_ref_sha = dispatch_ref_sha
        if saved_ref_sha is None:
            expected_issuance = context.get("expected_issuance")
            if isinstance(expected_issuance, dict):
                candidate_sha = expected_issuance.get("dispatch_ref_sha")
                if isinstance(candidate_sha, str) and SHA_PATTERN.fullmatch(candidate_sha):
                    saved_ref_sha = candidate_sha
        return _record_blocked(
            config, live, {"id": tid}, req, fp, cfg_settings, [_AUTHORIZATION_CHANGED],
            commit_status=commit_status, current_time=current_time, owned_records=seen,
            issuance_not_attempted=True, retire_unwritten=True,
            dispatch_ref_sha=saved_ref_sha, **context,
        )

    reserved = _status_still_reserved(config, task_id=task_id, fingerprint=fingerprint, **reservation_context)
    if reserved is None:
        changed = (not is_issuing_recovery and retire_replaced(status)) or changed
        return changed, None, [_AUTHORIZATION_CHANGED]
    status, task, request = reserved
    try:
        state_store = store_factory(settings["state_uri"], require_existing=True)
    except Exception:
        state_store = None  # The admission reports it with every other refusal.
    # Initial, pre-sign, recovery and final admission use ONE read ordering
    # and precondition decision. The slow ref query precedes the release
    # inputs, and every read precedes the final board and dependency checks.
    admission = _revalidate_reserved_admission(
        config, task_id=task_id, fingerprint=fingerprint, settings=settings,
        root=root, archive_dir=archive_dir, ref_resolver=ref_resolver,
        current_time=current_time, commit_status=commit_status,
        state_store=state_store, public_key_loader=public_key_loader,
        initial_admission=True, is_issuing_recovery=is_issuing_recovery,
        seen_originals=known_owned_records, receipt_ref_sha=pinned_ref_sha,
        expected_dispatch_ref_sha=expected_dispatch_ref_sha,
        state_store_factory=store_factory,
        loaded_issuer=issuer,
        **reservation_context,
    )
    if admission is None:
        changed = (not is_issuing_recovery and retire_replaced(status)) or changed
        return changed, None, [_AUTHORIZATION_CHANGED]
    status, task, request, ref_sha, errors, registry, manifest, cleanup_records, known_lease_ids, reconciliation = admission
    public_key = reconciliation.public_key
    durable_records = reconciliation.snapshots
    owned_records = reconciliation.owned
    verified_owned = reconciliation.verified
    owned_errors = reconciliation.owned_errors
    unowned_conflicts = reconciliation.unowned_errors
    active_unowned_count = reconciliation.active_unowned_count
    confirmed_current_ids = reconciliation.confirmed_current_ids
    # A store that was not read in full, or holds a state nobody knows, proves
    # neither a missing nor a conflicting original.
    unsettled = not {_LEASE_LOOKUP_FAILED, _UNKNOWN_LEASE_STATE}.isdisjoint(unowned_conflicts)
    unwritten = not is_issuing_recovery
    if not (unwritten or unsettled or owned_records or _HISTORICAL_RECORD_CORRUPTED in unowned_conflicts):
        # Interrupted before its checkpoint, an issuance ends like any refusal before a write.
        unwritten = _never_written(
            [reservation], task_id, settings["state_uri"], reconciliation.stored, lambda key=public_key: key)
    refusal_context = dict(reservation_context, owned_records=known_owned_records,
                           issuance_not_attempted=unwritten)
    recovery_uncertain = not unwritten and (
        unsettled or (not owned_records and not confirmed_current_ids)
    )
    # An existing issuing reservation with no provable exact durable lease
    # (including consumed/revoked/absent) must terminate non-dispatchably without
    # loading the key or re-signing.
    reasons: list[str] = []
    if is_issuing_recovery and not unsettled:
        if not durable_records:
            reasons.append("issuing reservation has no durable lease record in state store; re-signing is prohibited without a new approval request")
        elif not owned_records and active_unowned_count == 1:
            reasons.append("durable lease payload does not match current request parameters or exact approval identity")
        elif not owned_records and not active_unowned_count:
            found_states = ", ".join(sorted({r["state"] for r in durable_records}))
            reasons.append(f"issuing reservation has no active issued lease in durable state (found states: {found_states}); re-signing is prohibited without a new approval request")
        elif not owned_records or (verified_owned and len(verified_owned) + active_unowned_count > 1):
            reasons.append("multiple conflicting unconsumed leases in durable state")
    refusals = [*errors, *owned_errors, *reasons, *unowned_conflicts]
    if refusals:
        # Hold the canonical issuance lock when settling an issuing recovery so
        # we never race a fresh writer between its pre-write check and durable
        # create. If a checkpointed lease just appeared, abort without blocking
        # so the writer that owns the lock can finish issuing cleanly.
        guard = _task_issuance_lock(config) if is_issuing_recovery else contextlib.nullcontext()
        with guard:
            if is_issuing_recovery:
                still_reserved = _status_still_reserved(
                    config,
                    task_id=task_id,
                    fingerprint=fingerprint,
                    **reservation_context,
                )
                if still_reserved is None:
                    return changed, None, [_AUTHORIZATION_CHANGED]
                status, task, request = still_reserved
                lookup_failed = _LEASE_LOOKUP_FAILED in unowned_conflicts
                if _reservation_write_cannot_be_excluded(
                    state_store,
                    reservation,
                    stored=reconciliation.stored,
                    lookup_failed=lookup_failed,
                ):
                    return (
                        changed,
                        None,
                        _sanitize_errors(refusals) if (lookup_failed or state_store is None) else [_AUTHORIZATION_CHANGED],
                    )
            # Uncertainty about another record refuses dispatch, but it is
            # not a reason to revoke this approval's own verified lease.
            for owned_record in cleanup_records:
                _revoke_unused_lease(state_store, owned_record, reason="existing unconsumed lease failed reconciliation or preconditions")
            changed = _record_blocked(
                config,
                status,
                task,
                request,
                fingerprint,
                settings,
                refusals,
                **refusal_context,
                lease_state_uncertain=recovery_uncertain,
                lease_ids=known_lease_ids,
                commit_status=commit_status, current_time=current_time,
                dispatch_ref_sha=pinned_ref_sha,
            ) or changed
        return changed, None, _sanitize_errors(refusals)

    # Only a fresh issuance may go on without a verified original, and sign one.
    durable_record: dict[str, Any] | None = verified_owned[0] if verified_owned or is_issuing_recovery else None
    if is_issuing_recovery and pinned_ref_sha is None:
        # Never adopt a newly observed SHA or dispatch from an unpinned reservation.
        _report_kept_evidence(config, task_id, fingerprint, dict(
            previous, state="blocked",
            receipt=_receipt(
                None, errors=[_ISSUER_SETTINGS_CHANGED], issued_at=timestamp,
                github_repository=previous.get("github_repository") if isinstance(previous.get("github_repository"), str) else None,
                dispatch_ref=previous.get("dispatch_ref") if isinstance(previous.get("dispatch_ref"), str) else None,
            )))
        return changed, None, [_ISSUER_SETTINGS_CHANGED]
    if pinned_ref_sha is None:
        if not isinstance(ref_sha, str) or not SHA_PATTERN.fullmatch(ref_sha):
            ref_msg = (
                f"dispatch_ref {settings['dispatch_ref']!r} does not resolve to exactly one commit in "
                f"{settings['github_repository']}; a lease is never signed against "
                "a local ref or an unreadable remote"
            )
            changed = _record_blocked(
                config, status, task, request, fingerprint, settings,
                [ref_msg],
                **refusal_context,
                lease_ids=known_lease_ids,
                commit_status=commit_status, current_time=current_time,
                dispatch_ref_sha=None,
            ) or changed
            return changed, None, _sanitize_errors([ref_msg])
        pinned_ref_sha = ref_sha
        pinned_reservation = deepcopy(reservation)
        pinned_reservation["dispatch_ref_sha"] = pinned_ref_sha
        pinned_reservation["receipt"] = dict(
            pinned_reservation["receipt"],
            github_repository=settings["github_repository"],
            dispatch_ref=settings["dispatch_ref"],
            dispatch_ref_sha=pinned_ref_sha,
        )
        if not _commit_result(
            config, status, task, pinned_reservation,
            commit_status=commit_status, **reservation_context,
        ):
            changed = retire_replaced(status) or changed
            return changed, None, [_AUTHORIZATION_CHANGED]
        reservation = pinned_reservation
        reservation_context["expected_issuance"] = reservation
        refusal_context["expected_issuance"] = reservation
        # Re-sync the snapshot after checkpointing pinned_ref_sha.
        post_pin = _status_still_reserved(config, task_id=task_id, fingerprint=fingerprint, **reservation_context)
        if post_pin is None:
            changed = retire_replaced(status, dispatch_ref_sha=pinned_ref_sha) or changed
            return changed, None, [_AUTHORIZATION_CHANGED]
        status, task, request = post_pin
    if durable_record is None:
        try:
            private_key = private_key_loader(settings["secret_reference"])
        except Exception:
            key_msg = "Secret Manager signing key is unavailable"
            changed = _record_blocked(
                config,
                status,
                task,
                request,
                fingerprint,
                settings,
                [key_msg],
                **refusal_context,
                lease_ids=known_lease_ids,
                commit_status=commit_status, current_time=current_time,
                dispatch_ref_sha=pinned_ref_sha,
            ) or changed
            return changed, None, [key_msg]

        admission = _revalidate_reserved_admission(
            config, task_id=task_id, fingerprint=fingerprint, settings=settings,
            root=root, archive_dir=archive_dir, ref_resolver=ref_resolver,
            current_time=current_time, commit_status=commit_status,
            state_store=state_store, public_key=public_key,
            seen_originals=known_owned_records, receipt_ref_sha=pinned_ref_sha,
            expected_dispatch_ref_sha=expected_dispatch_ref_sha,
            state_store_factory=store_factory,
            loaded_issuer=issuer,
            **reservation_context,
        )
        if admission is None:
            del private_key
            changed = retire_replaced(status, dispatch_ref_sha=pinned_ref_sha) or changed
            return changed, None, [_AUTHORIZATION_CHANGED]
        status, task, request, ref_sha, post_errors, registry, manifest, cleanup_records, reconciled_ids, reconciliation = admission
        known_lease_ids.extend(reconciled_ids)
        if post_errors:
            del private_key
            for cleanup_record in cleanup_records:
                _revoke_unused_lease(state_store, cleanup_record, reason="existing leases failed pre-sign reconciliation")
            changed = _record_blocked(
                config,
                status,
                task,
                request,
                fingerprint,
                settings,
                post_errors,
                **refusal_context,
                lease_ids=known_lease_ids,
                commit_status=commit_status, current_time=current_time,
                dispatch_ref_sha=pinned_ref_sha,
            ) or changed
            return changed, None, _sanitize_errors(post_errors)

        lease = None
        readback_mismatch = False
        before_write_unwritten_ids: list[str] = []
        before_write_refusal_errors: list[str] = []
        refusal_context["issuance_not_attempted"] = False
        try:
            durable_record = issue_release_lease(
                before_write=lambda row, tid=task_id, fp=fingerprint, cfg_settings=settings, rr=ref_resolver, context=reservation_context, pk=public_key, store=state_store, unwritten=before_write_unwritten_ids, rerrors=before_write_refusal_errors, originals=known_owned_records, ids=known_lease_ids, pinned=pinned_ref_sha: _checkpoint_before_write(
                    config, task_id=tid, fingerprint=fp, settings=cfg_settings,
                    ref_resolver=rr, row=row,
                    commit_status=commit_status, state_store=store,
                    root=root, archive_dir=archive_dir, public_key=pk,
                    current_time=current_time,
                    unwritten_lease_ids=unwritten,
                    refusal_errors=rerrors,
                    seen_originals=originals, seen_lease_ids=ids,
                    receipt_ref_sha=pinned,
                    state_store_factory=store_factory,
                    loaded_issuer=issuer,
                    **context,
                ),
                write_guard=lambda row, tid=task_id, fp=fingerprint, context=reservation_context, rerrors=before_write_refusal_errors, loaded=issuer: _issuance_write_guard(
                    config,
                    task_id=tid,
                    fingerprint=fp,
                    row=row,
                    current_time=current_time,
                    loaded_issuer=loaded,
                    refusal_errors=rerrors,
                    **context,
                ),
                task_id=task_id,
                target_environment=str(request["target_environment"]),
                status=status,
                registry=registry,
                manifest=manifest,
                manifest_errors=[],
                private_key=private_key,
                state_store=state_store,
                allowed_action=DEFAULT_ACTION,
                ttl_seconds=settings["ttl_seconds"],
                archive_dir=archive_dir,
                issued_at=current_time(),
                root=root,
                request_fingerprint=fingerprint,
                approval_id=str(request.get("approval_id") or ""),
                approval_nonce_digest=_safe_digest(request.get("nonce")),
                github_repository=settings["github_repository"],
                dispatch_ref=settings["dispatch_ref"],
                dispatch_ref_sha=pinned_ref_sha,
                lineage_recovery=(
                    deepcopy(request[LINEAGE_RECOVERY_FIELD])
                    if isinstance(request.get(LINEAGE_RECOVERY_FIELD), dict)
                    else request.get(LINEAGE_RECOVERY_FIELD)
                ),
            )
            lease = durable_record["lease"]
            known_lease_ids.append(lease["lease_id"])
            known_owned_records.append(deepcopy(durable_record))
            # The first write's COMPLETE snapshot owns every later read
            # and cleanup CAS. A same-id A' cannot become our baseline.
            latest = state_store.get(lease["lease_id"])
            if not _is_unused_record(durable_record) or not json_values_equal(latest, durable_record):
                readback_mismatch = True
                raise LeaseError("durable record does not hold the issued lease")
        except Exception as exc:
            # The native issuer/build validation contract raises this
            # type BEFORE record_issued. A lost persistence acknowledgement
            # or transient readback error after a durable write cannot exclude
            # the original lease, so keep the checkpointed issuing reservation
            # intact for recovery instead of terminating the approval as blocked.
            not_attempted = lease is None and isinstance(exc, LeaseIssuanceError)
            refusal_context["issuance_not_attempted"] = not_attempted
            del private_key
            write_errors = (before_write_refusal_errors or exc.errors) if not_attempted else ["lease issuance or durable GCS CAS failed"]
            if not not_attempted and not readback_mismatch:
                return changed, None, _sanitize_errors(write_errors)
            changed = _record_blocked(
                config,
                status,
                task,
                request,
                fingerprint,
                settings,
                write_errors,
                **refusal_context,
                lease_id=lease["lease_id"] if lease is not None else None,
                lease_ids=known_lease_ids,
                lease_state_uncertain=lease is None and not not_attempted,
                exclude_unwritten_lease_ids=before_write_unwritten_ids if not_attempted else None,
                retire_unwritten=not_attempted,
                commit_status=commit_status, current_time=current_time,
                dispatch_ref_sha=pinned_ref_sha,
            ) or changed
            return changed, None, _sanitize_errors(write_errors)
        del private_key

    refusal_context["issuance_not_attempted"] = False
    lease = durable_record["lease"]

    # Re-check status reservation and full eligibility after storage operations
    reserved = _status_still_reserved(config, task_id=task_id, fingerprint=fingerprint, **reservation_context)
    if reserved is None:
        return changed, None, [_AUTHORIZATION_CHANGED]
    status, task, request = reserved

    admission = _revalidate_reserved_admission(
        config,
        task_id=task_id,
        fingerprint=fingerprint,
        settings=settings,
        root=root,
        archive_dir=archive_dir,
        ref_resolver=ref_resolver,
        current_time=current_time, commit_status=commit_status,
        **reservation_context,
        state_store=state_store, durable_record=durable_record, public_key=public_key,
        is_issuing_recovery=is_issuing_recovery, seen_originals=known_owned_records,
        receipt_ref_sha=pinned_ref_sha,
        expected_dispatch_ref_sha=expected_dispatch_ref_sha,
        state_store_factory=store_factory,
        loaded_issuer=issuer,
    )
    if admission is None:
        # A competing reservation is not ours to replace or clean up.
        return changed, None, [_AUTHORIZATION_CHANGED]
    status, task, request, final_ref_sha, final_errors, registry, manifest, cleanup_records, reconciled_ids, reconciliation = admission
    known_lease_ids.extend(reconciled_ids)
    if final_errors:
        if _should_keep_issuing_on_transient_lookup(
            final_errors,
            task_id=task_id,
            request=request,
            durable_record=durable_record,
            reconciliation=reconciliation,
        ):
            return changed, None, _sanitize_errors(final_errors)
        for cleanup_record in cleanup_records:
            _revoke_unused_lease(state_store, cleanup_record, reason="preconditions revoked or invalid before status receipt commit")
        changed = _record_blocked(
            config,
            status,
            task,
            request,
            fingerprint,
            settings,
            final_errors,
            **refusal_context,
            lease_ids=known_lease_ids,
            commit_status=commit_status, current_time=current_time,
            dispatch_ref_sha=pinned_ref_sha,
        ) or changed
        return changed, None, _sanitize_errors(final_errors)

    issued_record = _issuance_record(
        state="issued",
        task_id=task_id,
        request=request,
        fingerprint=fingerprint,
        settings=settings,
        receipt=_receipt(
            lease,
            errors=[],
            issued_at=parse_iso_timestamp(lease.get("issued_at") or "") or current_time(),
            github_repository=settings["github_repository"],
            dispatch_ref=settings.get("dispatch_ref", DEFAULT_DISPATCH_REF),
            dispatch_ref_sha=pinned_ref_sha,
        ),
        updated_at=current_time(),
    )
    issued_record["dispatch"] = "pending"
    _retain_owned_receipts(issued_record["receipt"], known_owned_records)
    if not _commit_result(config, status, task, issued_record, commit_status=commit_status, **reservation_context):
        # A revision conflict may also carry a revoked approval or changed blockers.
        # Re-run the full admission checks after reloading, including after ref lookup.
        retry_admission = _revalidate_reserved_admission(
            config,
            task_id=task_id,
            fingerprint=fingerprint,
            settings=settings,
            root=root,
            archive_dir=archive_dir,
            ref_resolver=ref_resolver,
            current_time=current_time, commit_status=commit_status,
            **reservation_context,
            state_store=state_store, durable_record=durable_record, public_key=public_key,
            is_issuing_recovery=is_issuing_recovery, seen_originals=known_owned_records,
            receipt_ref_sha=pinned_ref_sha,
            expected_dispatch_ref_sha=expected_dispatch_ref_sha,
            state_store_factory=store_factory,
            loaded_issuer=issuer,
        )
        if retry_admission is None:
            return changed, None, [_AUTHORIZATION_CHANGED]
        status, task, request, retry_ref_sha, retry_errors, registry, manifest, cleanup_records, reconciled_ids, reconciliation = retry_admission
        known_lease_ids.extend(reconciled_ids)
        if retry_errors:
            if _should_keep_issuing_on_transient_lookup(
                retry_errors,
                task_id=task_id,
                request=request,
                durable_record=durable_record,
                reconciliation=reconciliation,
            ):
                return changed, None, _sanitize_errors(retry_errors)
            for cleanup_record in cleanup_records:
                _revoke_unused_lease(state_store, cleanup_record, reason="approval changed after receipt CAS rejection")
            changed = _record_blocked(
                config,
                status,
                task,
                request,
                fingerprint,
                settings,
                retry_errors,
                **refusal_context,
                lease_ids=known_lease_ids,
                commit_status=commit_status, current_time=current_time,
                dispatch_ref_sha=pinned_ref_sha,
            ) or changed
            return changed, None, _sanitize_errors(retry_errors)
        issued_record = _issuance_record(
            state="issued",
            task_id=task_id,
            request=request,
            fingerprint=fingerprint,
            settings=settings,
            receipt=_receipt(
                lease,
                errors=[],
                issued_at=parse_iso_timestamp(lease.get("issued_at") or "") or current_time(),
                github_repository=settings["github_repository"],
                dispatch_ref=settings.get("dispatch_ref", DEFAULT_DISPATCH_REF),
                dispatch_ref_sha=pinned_ref_sha,
            ),
            updated_at=current_time(),
        )
        issued_record["dispatch"] = "pending"
        _retain_owned_receipts(issued_record["receipt"], known_owned_records)
        if not _commit_result(
            config,
            status,
            task,
            issued_record,
            commit_status=commit_status,
            **reservation_context,
        ):
            # A second CAS rejection is terminal for this cycle: never dispatch.
            return changed, None, [_AUTHORIZATION_CHANGED]
    changed = True
    _write_activity(config, "release_lease_issued", task_id=task_id, record=issued_record)
    delivered_change, delivered_lease, delivery_errors = _deliver_issued_release(
        config, task_id=task_id, fingerprint=fingerprint, issuer=issuer,
        issued_record=issued_record, expected_request=deepcopy(request),
        reserved_history=reserved_history, settings=settings, root=root, archive_dir=archive_dir,
        commit_status=commit_status, ref_resolver=ref_resolver, current_time=current_time,
        state_store=state_store, durable_record=durable_record, public_key=public_key,
        dispatch=dispatch, state_store_factory=store_factory,
        expected_dispatch_ref_sha=expected_dispatch_ref_sha,
        is_issuing_recovery=is_issuing_recovery,
    )
    return changed or delivered_change, delivered_lease, delivery_errors


def _deliver_issued_release(
    config: dict[str, Any], *, task_id: str, fingerprint: str, issuer: dict[str, Any],
    issued_record: dict[str, Any], expected_request: dict[str, Any],
    reserved_history: list[Any], settings: dict[str, Any], root: Path, archive_dir: Path,
    commit_status: Callable[[dict[str, Any], dict[str, Any]], bool],
    ref_resolver: Callable[..., str | None], current_time: Callable[[], datetime],
    state_store: LeaseStateStore, durable_record: dict[str, Any], public_key: Any,
    dispatch: Callable[..., None] | None, state_store_factory: Callable[..., LeaseStateStore],
    expected_dispatch_ref_sha: str | None = None, is_issuing_recovery: bool = False,
) -> tuple[bool, dict[str, Any] | None, list[str]]:
    """Resume the existing issued checkpoint, then claim its one delivery by CAS.

    Both a fresh issuer and a later retry use the same post-admission and
    dispatch path. No signing or new reservation occurs here.
    """
    changed = False
    lease = durable_record["lease"]
    pinned_ref_sha = issued_record["dispatch_ref_sha"]
    known_owned_records = [deepcopy(durable_record)]
    known_lease_ids = [lease["lease_id"]]
    expected_issuance = deepcopy(issued_record)
    # Revalidate after commit_status synchronization and the final ref callback.
    # The callback can revoke approval or advance the canonical task revision.
    post_admission = _revalidate_reserved_admission(
        config,
        task_id=task_id,
        fingerprint=fingerprint,
        settings=settings,
        root=root,
        archive_dir=archive_dir,
        ref_resolver=ref_resolver,
        current_time=current_time, commit_status=commit_status,
        expected_state="issued",
        expected_issuance=expected_issuance,
        expected_request=expected_request,
        state_store=state_store,
        durable_record=durable_record,
        public_key=public_key,
        is_issuing_recovery=is_issuing_recovery, seen_originals=known_owned_records,
        reserved_history=reserved_history, receipt_ref_sha=pinned_ref_sha,
        expected_dispatch_ref_sha=expected_dispatch_ref_sha,
        state_store_factory=state_store_factory,
        loaded_issuer=issuer,
    )
    if post_admission is None:
        # A competing canonical writer is not a completed admission check.
        # Neither its authorization nor the latest release binding has been
        # established, so retain the original as well as its board update.
        # A withdrawal of this same approval is no such writer: it is refused below.
        return changed, None, [_AUTHORIZATION_CHANGED]
    status, task, request, post_ref_sha, post_errors, registry, manifest, cleanup_records, reconciled_ids, reconciliation = post_admission
    issued_record = deepcopy(expected_issuance)
    known_lease_ids.extend(reconciled_ids)
    if post_errors:
        if _should_keep_issuing_on_transient_lookup(
            post_errors, task_id=task_id, request=request,
            durable_record=durable_record, reconciliation=reconciliation,
        ):
            # Keep the exact issued checkpoint even if the board is currently
            # unwritable. No bearer has escaped and no dispatch was attempted.
            return changed, None, _sanitize_errors(post_errors)
        for cleanup_record in cleanup_records:
            _revoke_unused_lease(state_store, cleanup_record, reason="approval or release preconditions changed before dispatch")
        post_errors = _refusal_errors(status, task, request, post_errors, now=current_time())
        # An expiry reached meanwhile only names the terminal state: whatever this
        # admission refused or found is kept by the same receipt.
        lapsed = not {_REQUEST_LAPSED, _LEASE_LAPSED}.isdisjoint(post_errors)
        blocked_record = dict(issued_record)
        blocked_record["state"] = "expired_before_dispatch" if lapsed else "blocked"
        blocked_record["updated_at"] = current_time().replace(microsecond=0).isoformat()
        blocked_record["dispatch"] = "expired" if lapsed else "blocked"
        blocked_record["receipt"] = _receipt(
            lease,
            errors=post_errors,
            issued_at=parse_iso_timestamp(lease.get("issued_at") or "") or current_time(),
            github_repository=settings["github_repository"],
            dispatch_ref=settings.get("dispatch_ref", DEFAULT_DISPATCH_REF),
            dispatch_ref_sha=pinned_ref_sha,
        )
        related_ids = sorted({value for value in known_lease_ids
                              if isinstance(value, str) and LEASE_ID_PATTERN.fullmatch(value)} - {lease["lease_id"]})
        if related_ids:
            blocked_record["receipt"]["related_lease_ids"] = related_ids
        validated_originals = _validated_owned_lease_receipts(
            issued_record,
            issued_record["receipt"],
            known_ids=[
                issued_record["receipt"].get("lease_id"),
                *(
                    issued_record["receipt"].get("related_lease_ids", [])
                    if isinstance(issued_record["receipt"].get("related_lease_ids", []), list)
                    else []
                ),
            ],
            required_ids=_required_owned_lease_ids(issued_record, issued_record["receipt"]),
        )
        if validated_originals:
            blocked_record["receipt"]["owned_lease_receipts"] = deepcopy(validated_originals)
        _retain_owned_receipts(blocked_record["receipt"], known_owned_records)
        if _commit_result(
            config,
            status,
            task,
            blocked_record,
            commit_status=commit_status,
            expected_issuance=expected_issuance,
            expected_request=request,
        ):
            changed = True
            _write_activity(
                config, f"release_lease_{blocked_record['dispatch']}_before_dispatch", task_id=task_id, record=blocked_record
            )
        return changed, None, _sanitize_errors(post_errors)

    # Claim delivery before the external side effect. A competing fresh issuer
    # or recovery must win this exact canonical CAS, not merely read back an
    # identical lease. The existing unknown-dispatch state is non-retryable even
    # when synchronization, the process, or the external acknowledgement fails.
    delivery_claim = dict(issued_record, state="dispatch_unknown", dispatch="not_confirmed")
    delivery_claim["updated_at"] = current_time().replace(microsecond=0).isoformat()
    if not _commit_result(
        config, status, task, delivery_claim, commit_status=commit_status,
        expected_issuance=expected_issuance, expected_request=expected_request,
        expected_history=reserved_history,
    ):
        return changed, None, [_AUTHORIZATION_CHANGED]
    changed = True
    expected_issuance = deepcopy(delivery_claim)
    # The canonical sync callback can withdraw or replace authorization after
    # writing the claim. Never hand off a bearer on that callback's stale view.
    claimed = _status_still_reserved(
        config, task_id=task_id, fingerprint=fingerprint,
        expected_state="dispatch_unknown", expected_issuance=expected_issuance,
        expected_request=expected_request, expected_history=reserved_history,
        allow_withdrawn=False,
    )
    if claimed is None:
        return changed, None, [_AUTHORIZATION_CHANGED]
    status, task, request = claimed
    claim_errors = request_errors(status, task, request, now=current_time())
    claim_errors.extend(_lease_window_errors(lease, current_time()))
    if claim_errors:
        return changed, None, _sanitize_errors(claim_errors)

    if dispatch is None:
        delivered = dict(issued_record, dispatch="accepted")
        # Failure to publish the acknowledgement leaves the non-retryable claim.
        _commit_result(
            config, status, task, delivered, commit_status=commit_status,
            expected_issuance=expected_issuance, expected_request=expected_request,
        )
        return changed, deepcopy(lease), []

    try:
        if not isinstance(manifest, dict):
            raise RuntimeReleaseDispatchError("manifest is unavailable")
        dispatch(lease=lease, request=request, manifest=manifest, settings=settings)
    except Exception:
        dispatch_record = dict(issued_record)
        dispatch_record["state"] = "dispatch_unknown"
        dispatch_record["updated_at"] = current_time().replace(microsecond=0).isoformat()
        dispatch_record["dispatch"] = "not_confirmed"
        if _commit_result(
            config, status, task, dispatch_record, commit_status=commit_status,
            expected_issuance=expected_issuance, expected_request=expected_request,
        ):
            changed = True
            _write_activity(
                config, "release_lease_dispatch_unknown", task_id=task_id, record=dispatch_record
            )
        return changed, None, ["Runtime Release dispatch is not confirmed"]

    dispatched_record = dict(issued_record)
    dispatched_record["state"] = "dispatched"
    dispatched_record["updated_at"] = current_time().replace(microsecond=0).isoformat()
    dispatched_record["dispatch"] = "accepted"
    if _commit_result(
        config, status, task, dispatched_record, commit_status=commit_status,
        expected_issuance=expected_issuance, expected_request=expected_request,
    ):
        changed = True
        _write_activity(
            config, "release_lease_runtime_release_dispatched", task_id=task_id, record=dispatched_record
        )
    return changed, deepcopy(lease), []


def issue_manual_release_lease(
    config: dict[str, Any],
    *,
    task_id: str,
    target_environment: str,
    github_repository: str | None,
    dispatch_ref: str | None,
    dispatch_ref_sha: str | None,
    state_uri: str | None,
    allowed_action: str = DEFAULT_ACTION,
    ttl_seconds: int | None = None,
    commit_status: Callable[[dict[str, Any], dict[str, Any]], bool],
    private_key_loader: Callable[[str], Any],
    public_key_loader: Callable[..., Any] | None = None,
    ref_resolver: Callable[..., str | None] = resolve_ref_sha,
    state_store_factory: Callable[..., LeaseStateStore] = LeaseStateStore,
    now: datetime | None = None,
    clock: Callable[[], datetime] | None = None,
) -> tuple[dict[str, Any] | None, list[str]]:
    """Issue a signed lease for the CLI through the exact canonical Supervisor path.

    Refuses any untrusted source, mismatched store, missing/used/invalid canonical
    approval, damaged history, retired-store conflict, or commit-pinned evidence
    failure BEFORE opening any lease store, loading the signing key, or writing a
    reservation. Once past preflight, delegates to ``_process_single_release_task``
    with ``dispatch=None`` so the task's canonical ``issued`` receipt prevents
    either entry point from double-issuing for the same approval.
    """
    errors = dispatch_binding_errors(
        github_repository=github_repository,
        dispatch_ref=dispatch_ref,
        dispatch_ref_sha=dispatch_ref_sha,
        required=True,
    )
    issuer, settings_errors = issuer_settings(config)
    if issuer is None:
        return None, list(dict.fromkeys([*errors, *(settings_errors or [_ISSUER_NOT_ENABLED])]))
    drift_errors = _effective_config_errors(config, loaded_issuer=issuer)
    if drift_errors:
        return None, list(dict.fromkeys([*errors, *drift_errors]))
    settings = _settings_for_environment(issuer, target_environment)
    if settings["state_uri"] is None:
        return None, list(dict.fromkeys([*errors, _ENVIRONMENT_NOT_MAPPED]))
    if allowed_action != DEFAULT_ACTION:
        errors.append(f"allowed_action must be {DEFAULT_ACTION!r}")
    if ttl_seconds is not None:
        if (
            isinstance(ttl_seconds, bool)
            or not isinstance(ttl_seconds, int)
            or not MIN_ISSUER_TTL_SECONDS <= ttl_seconds <= settings["ttl_seconds"]
        ):
            errors.append(
                f"ttl_seconds must be an integer between {MIN_ISSUER_TTL_SECONDS} "
                f"and {settings['ttl_seconds']}"
            )
    if not errors:
        if canonical_repository(github_repository) != settings["github_repository"]:
            errors.append("github_repository is not the repository the trusted settings name")
        if dispatch_ref != settings["dispatch_ref"]:
            errors.append(f"dispatch_ref is not the trusted ref of {target_environment}")
        if not _same_store(state_uri, settings["state_uri"]):
            errors.append(f"state store is not the trusted store of {target_environment}")
    if errors:
        return None, list(dict.fromkeys(errors))

    effective_settings = dict(settings, ttl_seconds=ttl_seconds) if ttl_seconds is not None else dict(settings)
    status = load_status(config)
    if not isinstance(status, dict):
        return None, ["status document must be a JSON object"]
    task = _task_index(status, task_id, config=config)
    if not isinstance(task, dict):
        return None, [f"task {task_id} is not present in the Supervisor status document"]
    request = task.get(REQUEST_FIELD)
    if not isinstance(request, dict):
        return None, ["release_lease_request must be an object"]
    if str(request.get("target_environment") or "") != target_environment:
        return None, ["release_lease_request.target_environment does not match --environment"]

    fingerprint = request_fingerprint(task_id, request)
    previous = task.get(ISSUANCE_FIELD)
    is_issuing_recovery = (
        isinstance(previous, dict)
        and previous.get("request_fingerprint") == fingerprint
        and previous.get("state") == "issuing"
    )
    if isinstance(previous, dict) and previous.get("request_fingerprint") == fingerprint:
        if previous.get("state") in _NO_RETRY_STATES and not _pending_issued_delivery(previous):
            return None, [
                f"release approval already reached terminal state {previous['state']!r}; "
                "a new Human/Ops approval is required"
            ]
    if _issuance_history(task) is None or not _receipt_is_replaceable(task, fingerprint):
        return None, [_HISTORICAL_RECORD_CORRUPTED]
    if is_issuing_recovery and not _settings_match_reservation(previous, effective_settings):
        return None, [_ISSUER_SETTINGS_CHANGED]

    time_source = clock or (lambda: now)

    def current_time() -> datetime:
        return _utc(time_source())

    root = config_path(config, "status_file").parent
    archive_dir = root / "ai-task-archive/tasks"
    if not is_issuing_recovery and not (isinstance(previous, dict) and _pending_issued_delivery(previous)):
        pre_req_errors = request_errors(status, task, request, now=current_time())
        spent, unknown = _nonce_reuse_errors(
            status, task_id, fingerprint, _safe_digest(request.get("nonce")),
            archive_dir=archive_dir, config=config,
        )
        pre_req_errors.extend([*spent, *unknown])
        if pre_req_errors:
            return None, list(dict.fromkeys(pre_req_errors))

    independent_public_key = _resolve_public_key(public_key_loader, effective_settings)
    if independent_public_key is None:
        return None, [_VERIFICATION_MATERIAL_UNAVAILABLE]

    candidate_sha = str(request.get("candidate_sha") or "")
    trusted, source_errors = trusted_dispatch_source(
        config,
        target_environment,
        candidate_sha=candidate_sha,
        root=root,
        github_repository=github_repository,
        dispatch_ref=dispatch_ref,
        dispatch_ref_sha=dispatch_ref_sha,
        state_uri=state_uri,
        ref_resolver=ref_resolver,
    )
    if trusted is None or source_errors:
        return None, list(dict.fromkeys(source_errors or [_ISSUER_NOT_ENABLED]))
    verified_ref_sha = trusted["dispatch_ref_sha"]
    registry, manifest, input_errors = _read_release_inputs(
        root, candidate_sha, ref_sha=verified_ref_sha, repository=trusted["github_repository"],
    )
    precheck_errors = [
        *_exact_binding_errors(request, registry, manifest),
        *_build_run_binding_errors(request, registry),
        *issuance_errors(
            status=status,
            registry=registry,
            manifest=manifest,
            manifest_errors=input_errors,
            task_id=task_id,
            target_environment=target_environment,
            release_sha=verified_ref_sha,
            archive_dir=archive_dir,
            root=root,
        ),
    ]
    if precheck_errors:
        return None, list(dict.fromkeys(precheck_errors))

    _, lease, refusal_errors = _process_single_release_task(
        config,
        status=status,
        task_id=task_id,
        issuer=issuer,
        root=root,
        archive_dir=archive_dir,
        commit_status=commit_status,
        private_key_loader=private_key_loader,
        public_key_loader=lambda *_: independent_public_key,
        dispatch=None,
        ref_resolver=ref_resolver,
        current_time=current_time,
        state_store_factory=state_store_factory,
        expected_dispatch_ref_sha=verified_ref_sha,
        settings_override=effective_settings,
    )
    return lease, refusal_errors


def process_release_lease_issuance(
    config: dict[str, Any],
    *,
    commit_status: Callable[[dict[str, Any], dict[str, Any]], bool],
    private_key_loader: Callable[[str], Any] = load_private_key_from_secret_reference,
    public_key_loader: Callable[..., Any] | None = None,
    dispatch: Callable[..., None] = dispatch_runtime_release,
    ref_resolver: Callable[..., str | None] = resolve_ref_sha,
    now: datetime | None = None,
    clock: Callable[[], datetime] | None = None,
) -> bool:
    """Run release issuance within the existing Supervisor cycle.

    A failed or unknown step never dispatches without a canonical issued receipt.
    A status-CAS rejection may receive one bounded retry and later exact-lease
    recovery only while the same Human/Ops request remains valid; it never signs
    a replacement lease under the old nonce.
    """

    issuer, settings_errors = issuer_settings(config)
    if issuer is None:
        if settings_errors:
            # No task is selected without valid issuer settings, therefore no
            # secret lookup or deploy dispatch can occur.
            write_activity_log(
                config,
                {
                    "type": "release_lease_issuer_configuration_blocked",
                    "errors": settings_errors,
                    "message": "Release lease issuer configuration is invalid; no lease or deployment was attempted.",
                },
            )
        return False

    drift_errors = _effective_config_errors(config, loaded_issuer=issuer)
    if drift_errors:
        write_activity_log(
            config,
            {
                "type": "release_lease_issuer_configuration_blocked",
                "errors": drift_errors,
                "message": "Release lease issuer configuration drifted from disk; no lease or deployment was attempted.",
            },
        )
        return False

    changed = False
    status = load_status(config)
    if not isinstance(status, dict):
        return False
    time_source = clock or (lambda: now)

    def current_time() -> datetime:
        return _utc(time_source())

    root = config_path(config, "status_file").parent
    archive_dir = root / "ai-task-archive/tasks"

    tasks_path, task_id_field = _schema_fields(config)
    raw_tasks = status.get(tasks_path)
    if not isinstance(raw_tasks, list):
        return False

    for initial_task in list(raw_tasks):
        if not isinstance(initial_task, dict) or REQUEST_FIELD not in initial_task:
            continue
        task_id = str(initial_task.get(task_id_field, initial_task.get("id")) or "").strip()
        if not task_id:
            continue

        live_status = load_status(config)
        if not isinstance(live_status, dict):
            break
        task_changed, _, _ = _process_single_release_task(
            config,
            status=live_status,
            task_id=task_id,
            issuer=issuer,
            root=root,
            archive_dir=archive_dir,
            commit_status=commit_status,
            private_key_loader=private_key_loader,
            public_key_loader=public_key_loader,
            dispatch=dispatch,
            ref_resolver=ref_resolver,
            current_time=current_time,
        )
        changed = task_changed or changed

    return changed


__all__ = [
    "DEFAULT_DISPATCH_REF",
    "DEFAULT_SECRET_REFERENCE",
    "ISSUANCE_FIELD",
    "REMOTE_QUERY_TIMEOUT_SECONDS",
    "REQUEST_FIELD",
    "REQUEST_KIND",
    "RUNTIME_RELEASE_WORKFLOW_ID",
    "RUNTIME_RELEASE_WORKFLOW_PATH",
    "check_dispatch_ref_errors",
    "dispatch_runtime_release",
    "issue_manual_release_lease",
    "issuer_settings",
    "load_private_key_from_secret_reference",
    "load_trusted_issuer_config",
    "process_release_lease_issuance",
    "request_errors",
    "request_fingerprint",
    "resolve_ref_sha",
    "trusted_dispatch_source",
]
