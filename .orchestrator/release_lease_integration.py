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
import hashlib
import json
import re
import subprocess
from collections.abc import Callable
from copy import deepcopy
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from common import config_path, load_status, parse_iso_timestamp, write_activity_log
from release_lease import ISSUER_NAME, issuance_errors, issue_release_lease

from delivery_toolchain.release.check_runtime_admission import check_candidate_ancestry
from delivery_toolchain.release.release_lease import (
    DEFAULT_ACTION,
    LEASE_STATES,
    LINEAGE_RECOVERY_FIELD,
    SHA256_DIGEST_PATTERN,
    SHA_PATTERN,
    STATE_CONSUMED,
    STATE_ISSUED,
    STATE_REVOKED,
    Ed25519PublicKey,
    LeaseError,
    LeaseStateStore,
    _parse_timestamp,
    _validity_window_errors,
    build_receipt,
    lineage_recovery_errors,
    load_private_key_material,
    load_public_key,
    load_public_key_material,
    signature_errors,
    verify_lease,
)
from delivery_toolchain.release.release_manifest import load_manifest

REQUEST_FIELD = "release_lease_request"
ISSUANCE_FIELD = "release_lease_issuance"
ISSUANCE_HISTORY_FIELD = "release_lease_issuance_history"
REQUEST_KIND = "runtime_release_deploy"
RUNTIME_RELEASE_WORKFLOW_PATH = ".github/workflows/deploy-dev.yml"
RUNTIME_RELEASE_WORKFLOW_ID = "deploy-dev.yml"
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
_REPOSITORY = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
_MANIFEST_RUN_ID = re.compile(r"^[1-9][0-9]{0,18}$")
_REF_PATTERN = re.compile(r"^[A-Za-z0-9_.-]+(?:/[A-Za-z0-9_.-]+)*$")
_FINAL_NO_RETRY_STATES = {"issued", "dispatched", "dispatch_unknown", "expired_before_dispatch"}
# Exact, secret-free reconciliation outcomes. Only these fixed strings may
# survive sanitization; provider text and stored payloads are never published.
_VERIFICATION_MATERIAL_UNAVAILABLE = "lease reconciliation verification material is unavailable"
_HISTORICAL_SIGNATURE_UNVERIFIABLE = "historical lease signature cannot be verified"
_HISTORICAL_TIMESTAMPS_UNCERTAIN = "historical lease timestamps cannot establish expiry"
_HISTORICAL_VALIDITY_WINDOW_INVALID = "historical lease validity window is invalid"
_HISTORICAL_RECORD_CORRUPTED = "historical durable lease record is malformed or inconsistent"
_OTHER_APPROVAL_ACTIVE = "another approval has an active durable lease"
_CURRENT_LEASE_CONFLICT = "current approval durable lease reconciliation conflict"
_UNKNOWN_LEASE_STATE = "durable lease state is unknown"
_RECONCILIATION_DIAGNOSTICS = frozenset({
    _VERIFICATION_MATERIAL_UNAVAILABLE,
    _HISTORICAL_SIGNATURE_UNVERIFIABLE,
    _HISTORICAL_TIMESTAMPS_UNCERTAIN,
    _HISTORICAL_VALIDITY_WINDOW_INVALID,
    _HISTORICAL_RECORD_CORRUPTED,
    _OTHER_APPROVAL_ACTIVE,
    _CURRENT_LEASE_CONFLICT,
    _UNKNOWN_LEASE_STATE,
})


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


def _stable_digest(payload: dict[str, Any]) -> str:
    encoded = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return "sha256:" + hashlib.sha256(encoded.encode("utf-8")).hexdigest()


def issuer_settings(config: dict[str, Any]) -> tuple[dict[str, Any] | None, list[str]]:
    """Return the public issuer settings, or only safe configuration errors."""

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
    if not _SECRET_REFERENCE.fullmatch(secret_reference):
        errors.append("secret_reference must be a Secret Manager projects/<number>/secrets/<id> reference")
    if not re.fullmatch(r"gs://[^/]+/.+", state_uri):
        errors.append("state_uri must be an existing gs://bucket/prefix CAS store")
    if not _REPOSITORY.fullmatch(repository):
        errors.append("github_repository must be an owner/repository identifier")
    if workflow != RUNTIME_RELEASE_WORKFLOW_PATH:
        errors.append("workflow must remain the existing .github/workflows/deploy-dev.yml Runtime Release")
    if not dispatch_ref:
        errors.append("dispatch_ref must not be empty")
    elif SHA_PATTERN.fullmatch(dispatch_ref):
        errors.append("dispatch_ref must be a git branch or tag reference, not a commit SHA")
    elif not _REF_PATTERN.fullmatch(dispatch_ref):
        errors.append(f"dispatch_ref {dispatch_ref!r} is not a valid git branch or tag reference")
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
        "state_uri": state_uri,
        "github_repository": repository,
        "workflow": workflow,
        "ttl_seconds": ttl_seconds,
        "dispatch_ref": dispatch_ref,
    }, []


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

    identity: dict[str, Any] = {
        "task_id": task_id,
        "approval_id": str(request.get("approval_id") or ""),
        "approval_nonce_digest": _safe_digest(request.get("nonce")),
        "candidate_sha": str(request.get("candidate_sha") or ""),
        "manifest_digest": str(request.get("manifest_digest") or ""),
        "target_environment": str(request.get("target_environment") or ""),
        "action": str(request.get("action") or ""),
        "manifest_run_id": str(request.get("manifest_run_id") or ""),
    }
    if LINEAGE_RECOVERY_FIELD in request:
        binding = request.get(LINEAGE_RECOVERY_FIELD)
        identity[LINEAGE_RECOVERY_FIELD] = (
            _stable_digest(binding) if isinstance(binding, dict) else repr(binding)
        )
    return _stable_digest(identity)


def _task_index(
    status: dict[str, Any],
    task_id: str,
    *,
    config: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    schema = (config.get("schema", {}) or {}) if isinstance(config, dict) else {}
    tasks_path = schema.get("tasks_path", "tasks")
    task_id_field = schema.get("task_id_field", "id")
    for task in status.get(tasks_path) or []:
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


def request_errors(status: dict[str, Any], task: dict[str, Any], request: Any, *, now: datetime) -> list[str]:
    """Validate the explicit Human/Ops release-admission record fail closed."""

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
    if str(request.get("status") or "").strip() != "approved":
        errors.append("release_lease_request.status must be approved")
    if str(request.get("task_id") or "").strip() != task_id:
        errors.append("release_lease_request.task_id must exactly match the task")
    if str(request.get("approved_by") or "").strip().casefold() != "human/ops":
        errors.append("release_lease_request.approved_by must be Human/Ops")
    if not str(request.get("approval_id") or "").strip():
        errors.append("release_lease_request.approval_id is required")
    nonce = str(request.get("nonce") or "").strip()
    if not nonce or len(nonce) > 256:
        errors.append("release_lease_request.nonce is required and must be at most 256 characters")
    candidate_sha = request.get("candidate_sha")
    if not isinstance(candidate_sha, str) or not SHA_PATTERN.fullmatch(candidate_sha):
        errors.append("release_lease_request.candidate_sha must be an exact 40-character lowercase SHA")
    manifest_digest = request.get("manifest_digest")
    if not isinstance(manifest_digest, str) or not SHA256_DIGEST_PATTERN.fullmatch(manifest_digest):
        errors.append("release_lease_request.manifest_digest must be a sha256:<64 lowercase hex> digest")
    if str(request.get("target_environment") or "") not in {"dev", "staging", "production"}:
        errors.append("release_lease_request.target_environment must be dev, staging, or production")
    if str(request.get("action") or "") != DEFAULT_ACTION:
        errors.append("release_lease_request.action must be deploy")
    if not _MANIFEST_RUN_ID.fullmatch(str(request.get("manifest_run_id") or "")):
        errors.append("release_lease_request.manifest_run_id must be a positive GitHub Actions run id")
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

    approved_at = parse_iso_timestamp(str(request.get("approved_at") or ""))
    expires_at = parse_iso_timestamp(str(request.get("expires_at") or ""))
    if approved_at is None:
        errors.append("release_lease_request.approved_at must be an ISO-8601 timestamp")
    if expires_at is None:
        errors.append("release_lease_request.expires_at must be an ISO-8601 timestamp")
    elif expires_at <= now:
        errors.append("release_lease_request has expired")
    elif approved_at is not None and expires_at <= approved_at:
        errors.append("release_lease_request.expires_at must be after approved_at")
    return errors


def _nonce_reuse_errors(
    status: dict[str, Any],
    task_id: str,
    fingerprint: str,
    nonce_digest: str,
    *,
    archive_dir: Path,
    config: dict[str, Any] | None = None,
) -> list[str]:
    if not nonce_digest:
        return ["release_lease_request nonce is unavailable"]

    schema = (config.get("schema", {}) or {}) if isinstance(config, dict) else {}
    tasks_path = schema.get("tasks_path", "tasks")
    task_id_field = schema.get("task_id_field", "id")

    def reused(records: list[Any], record_task_id: str) -> bool:
        for record in records:
            if not isinstance(record, dict) or record.get("approval_nonce_digest") != nonce_digest:
                continue
            if record_task_id != task_id or record.get("request_fingerprint") != fingerprint:
                return True
        return False

    for task in status.get(tasks_path) or []:
        if not isinstance(task, dict):
            continue
        records = [task.get(ISSUANCE_FIELD), *(task.get(ISSUANCE_HISTORY_FIELD) or [])]
        if reused(records, str(task.get(task_id_field, task.get("id")) or "").strip()):
            return ["release_lease_request nonce was already used by a different issuance"]

    try:
        if not archive_dir.exists():
            return []
        if not archive_dir.is_dir():
            return ["release lease archive path is not a directory"]
        snapshots = sorted(archive_dir.glob("*.json"))
    except OSError:
        return ["release lease archive cannot be scanned"]
    for snapshot in snapshots:
        try:
            envelope = json.loads(snapshot.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return ["release lease archive contains an unreadable task snapshot"]
        archived_task = envelope.get("task") if isinstance(envelope, dict) else None
        if not isinstance(archived_task, dict):
            return ["release lease archive contains a malformed task snapshot"]
        records = [
            archived_task.get(ISSUANCE_FIELD),
            *(archived_task.get(ISSUANCE_HISTORY_FIELD) or []),
        ]
        if reused(records, str(archived_task.get(task_id_field, archived_task.get("id")) or "").strip()):
            return ["release_lease_request nonce was already used by an archived issuance"]
    return []


def _archive_current_issuance(task: dict[str, Any]) -> None:
    current = task.get(ISSUANCE_FIELD)
    if not isinstance(current, dict):
        return
    history = task.get(ISSUANCE_HISTORY_FIELD)
    history = list(history) if isinstance(history, list) else []
    history.append(current)
    task[ISSUANCE_HISTORY_FIELD] = history[-20:]


def _sanitize_errors(errors: list[str]) -> list[str]:
    """Map diagnostics to fixed safe messages; never publish raw exception text."""
    _SENTINEL_MAP: list[tuple[Callable[[str], bool], str]] = [
        # Bearer / key material sentinels
        (lambda t: "BEGIN PRIVATE KEY" in t or "BEGIN ED25519 PRIVATE KEY" in t,
         "private key error"),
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
        (lambda t: "timestamps are outside the comparable range" in t.lower(),
         "lease timestamps are outside the comparable range"),
        (lambda t: "lease.expires_at must be after lease.issued_at" in t.lower(),
         "lease validity window is invalid"),
        (lambda t: "lease validity window exceeds the maximum" in t.lower(),
         "lease validity window exceeds maximum TTL"),
        (lambda t: "lease is not valid until" in t.lower(),
         "lease is not yet valid"),
        (lambda t: "durable lease release_id does not match manifest" in t.lower(),
         "durable lease release_id does not match manifest"),
        # Schema version sentinel
        (lambda t: "schema_version" in t.lower() and ("must be" in t.lower() or "does not match" in t.lower()),
         "lease schema_version does not match expected version"),
        # State store / read-error sentinels
        (lambda t: "durable" in t.lower() and ("lookup failed" in t.lower() or "unavailable" in t.lower()),
         "durable lease state lookup failed"),
        (lambda t: "permission denied" in t.lower() or "access denied" in t.lower(),
         "lease state store access denied"),
        (lambda t: "state store" in t.lower() and ("error" in t.lower() or "exception" in t.lower()),
         "lease state store error"),
        (lambda t: "archived issuance" in t.lower(),
         "release approval nonce was used by an archived issuance"),
        (lambda t: "nonce" in t.lower() and ("already used" in t.lower() or "unavailable" in t.lower()),
         "release approval nonce is unavailable or already used"),
        (lambda t: "unreadable task snapshot" in t.lower(),
         "release archive contains an unreadable task snapshot"),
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

    def _append_unique(message: str) -> None:
        if message not in sanitized:
            sanitized.append(message)

    sanitized: list[str] = []
    for err in errors:
        if not isinstance(err, str):
            continue
        text = err.strip()
        if not text:
            continue
        if text in _RECONCILIATION_DIAGNOSTICS:
            _append_unique(text)
            continue

        matched = False
        for predicate, sentinel in _SENTINEL_MAP:
            try:
                if predicate(text):
                    _append_unique(sentinel)
                    matched = True
                    break
            except Exception:
                _append_unique("error diagnostic unavailable")
                matched = True
                break

        if not matched:
            _append_unique("lease validation failed")
    return sanitized


def _receipt(
    lease: dict[str, Any] | None,
    *,
    errors: list[str],
    issued_at: datetime,
    dispatch_ref: str | None = None,
    dispatch_ref_sha: str | None = None,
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
    if dispatch_ref is not None:
        document["dispatch_ref"] = dispatch_ref
    if dispatch_ref_sha is not None:
        document["dispatch_ref_sha"] = dispatch_ref_sha
    return document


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

    return {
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
        "workflow": RUNTIME_RELEASE_WORKFLOW_PATH,
        "dispatch_ref": settings.get("dispatch_ref", DEFAULT_DISPATCH_REF),
        "dispatch_ref_sha": receipt.get("dispatch_ref_sha"),
        "updated_at": updated_at.replace(microsecond=0).isoformat(),
        "receipt": receipt,
    }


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


def _commit_result(
    config: dict[str, Any],
    status: dict[str, Any],
    task: dict[str, Any],
    record: dict[str, Any],
    *,
    commit_status: Callable[[dict[str, Any], dict[str, Any]], bool],
    expected_issuance: dict[str, Any] | None = None,
    expected_request: dict[str, Any] | None = None,
) -> bool:
    schema = config.get("schema", {}) or {} if isinstance(config, dict) else {}
    tasks_path = schema.get("tasks_path", "tasks")
    task_id_field = schema.get("task_id_field", "id")
    target_id = str(task.get(task_id_field, task.get("id")) or "").strip()

    if expected_issuance is not None:
        # The callback may have refreshed the snapshot and its CAS revision.
        # That revision does not grant this old result ownership of a newer
        # issuance, even when it belongs to the same request fingerprint.
        live_task = _task_index(status, target_id, config=config)
        if (
            not isinstance(live_task, dict)
            or live_task.get(ISSUANCE_FIELD) != expected_issuance
            or live_task.get(REQUEST_FIELD) != expected_request
        ):
            return False
        # Publish only our field on the refreshed task. Concurrent history and
        # unrelated task updates belong to their writer and must be retained.
        live_task[ISSUANCE_FIELD] = record
    else:
        task[ISSUANCE_FIELD] = record
        if target_id and isinstance(status.get(tasks_path), list):
            for live_task in status[tasks_path]:
                if isinstance(live_task, dict) and str(live_task.get(task_id_field, live_task.get("id")) or "").strip() == target_id:
                    if live_task is not task:
                        live_task[ISSUANCE_FIELD] = record
                        if ISSUANCE_HISTORY_FIELD in task:
                            live_task[ISSUANCE_HISTORY_FIELD] = list(task[ISSUANCE_HISTORY_FIELD])
                    else:
                        live_task[ISSUANCE_FIELD] = record
                    break
    if commit_status(config, status):
        return True
    # The Supervisor commit writes the revision-checked snapshot before it runs
    # the status sync, and reports False when only that sync fails. The record
    # is then already canonical, so a False here proves nothing by itself; only
    # the exact record being absent from disk means this write did not land.
    landed = _task_index(load_status(config), target_id, config=config)
    return isinstance(landed, dict) and landed.get(ISSUANCE_FIELD) == record


def _read_release_inputs(root: Path, candidate_sha: str) -> tuple[Any, dict[str, Any] | None, list[str]]:
    registry_path = root / "docs/evidence/gates/RELEASE_GATE_REGISTRY.json"
    manifest_path = root / "docs/evidence/gates/RELEASE_MANIFEST.json"
    errors: list[str] = []
    try:
        registry = json.loads(registry_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        registry = None
        errors.append("release gate registry is unavailable")
    manifest, manifest_errors = load_manifest(manifest_path, expected_candidate_sha=candidate_sha)
    errors.extend(manifest_errors)
    return registry, manifest, errors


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
) -> tuple[str | None, list[str]]:
    """Verify that dispatch_ref resolves in git and is compatible with candidate_sha.

    Returns (resolved_ref_sha, errors).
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
    ancestry_errors = check_candidate_ancestry(candidate_sha, ref_sha, root)
    return ref_sha, ancestry_errors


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
) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any]] | None:
    latest = load_status(config)
    task = _task_index(latest, task_id, config=config)
    if not isinstance(task, dict):
        return None
    request = task.get(REQUEST_FIELD)
    issuance = task.get(ISSUANCE_FIELD)
    if (
        not isinstance(request, dict)
        or request_fingerprint(task_id, request) != fingerprint
        or not isinstance(issuance, dict)
        or issuance.get("state") != expected_state
        or issuance.get("request_fingerprint") != fingerprint
        or (expected_issuance is not None and issuance != expected_issuance)
        or (expected_request is not None and request != expected_request)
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
    expected_state: str = "issuing",
    expected_issuance: dict[str, Any] | None = None,
    expected_request: dict[str, Any] | None = None,
) -> tuple[
    dict[str, Any],
    dict[str, Any],
    dict[str, Any],
    str | None,
    list[str],
    Any,
    dict[str, Any] | None,
] | None:
    """Revalidate the exact live admission after callbacks that may be slow or mutate status."""
    before = _status_still_reserved(
        config,
        task_id=task_id,
        fingerprint=fingerprint,
        expected_state=expected_state,
        expected_issuance=expected_issuance,
        expected_request=expected_request,
    )
    if before is None:
        return None
    _, _, request_before_ref = before
    ref_sha, ref_errors = check_dispatch_ref_errors(
        settings,
        str(request_before_ref.get("candidate_sha") or ""),
        root,
        ref_resolver=ref_resolver,
    )

    # The resolver may block or invoke a callback that observes a newer board.
    # Reload after it and bind all admission checks to that fresh canonical view.
    latest = _status_still_reserved(
        config,
        task_id=task_id,
        fingerprint=fingerprint,
        expected_state=expected_state,
        expected_issuance=expected_issuance,
        expected_request=expected_request,
    )
    if latest is None:
        return None
    status, task, request = latest
    # Release inputs can change independently of canonical task status. A rejected
    # receipt CAS may coincide with a gate or build update while the request
    # fingerprint and reservation remain unchanged. Never reuse invocation-time
    # registry/manifest snapshots for retry or post-sync admission.
    registry, manifest, input_errors = _read_release_inputs(
        root, str(request.get("candidate_sha") or "")
    )
    # Bind authorization to a fresh status snapshot after reading those inputs.
    latest = _status_still_reserved(
        config,
        task_id=task_id,
        fingerprint=fingerprint,
        expected_state=expected_state,
        expected_issuance=expected_issuance,
        expected_request=expected_request,
    )
    if latest is None:
        return None
    status, task, request = latest
    now = current_time()
    errors = request_errors(status, task, request, now=now)
    errors.extend(input_errors)
    errors.extend(_exact_binding_errors(request, registry, manifest))
    errors.extend(_build_run_binding_errors(request, registry))
    errors.extend(ref_errors)
    errors.extend(
        _nonce_reuse_errors(
            status,
            task_id,
            fingerprint,
            _safe_digest(request.get("nonce")),
            archive_dir=archive_dir,
            config=config,
        )
    )
    errors.extend(
        issuance_errors(
            status=status,
            registry=registry,
            manifest=manifest,
            manifest_errors=input_errors,
            task_id=task_id,
            target_environment=str(request.get("target_environment") or ""),
            release_sha=str(request.get("candidate_sha") or ""),
            archive_dir=archive_dir,
            root=root,
        )
    )
    return status, task, request, ref_sha, errors, registry, manifest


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
    dispatch_ref_sha: str | None = None,
) -> bool:
    schema = (config.get("schema", {}) or {}) if isinstance(config, dict) else {}
    task_id_field = schema.get("task_id_field", "id")
    task_id = str(task.get(task_id_field, task.get("id")) or "").strip()
    record = _issuance_record(
        state="blocked",
        task_id=task_id,
        request=request,
        fingerprint=fingerprint,
        settings=settings,
        receipt=_receipt(
            None,
            errors=errors,
            issued_at=_utc(),
            dispatch_ref=settings.get("dispatch_ref", DEFAULT_DISPATCH_REF),
            dispatch_ref_sha=dispatch_ref_sha,
        ),
        updated_at=_utc(),
    )
    if not _commit_result(config, status, task, record, commit_status=commit_status):
        return False
    _write_activity(config, "release_lease_issue_blocked", task_id=str(task["id"]), record=record)
    return True


def _resolve_public_key(
    loader: Callable[..., Any] | None,
    settings: dict[str, Any],
    private_key: Any | None = None,
) -> Any | None:
    if private_key is not None and hasattr(private_key, "public_key"):
        return private_key.public_key()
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
    if lease.get(LINEAGE_RECOVERY_FIELD) != request.get(LINEAGE_RECOVERY_FIELD):
        return False
    return True


def _trusted_history_receipts(
    task: dict[str, Any],
    task_id: str,
) -> list[tuple[str, dict[str, Any]]]:
    """Return deduplicated ``(lease_id, history_entry)`` pairs for *task_id*."""
    history = task.get(ISSUANCE_HISTORY_FIELD)
    if not isinstance(history, list):
        return []
    by_lease_id: dict[str, dict[str, Any]] = {}
    for entry in history:
        if not isinstance(entry, dict):
            continue
        entry_task_id = entry.get("task_id")
        if isinstance(entry_task_id, str) and entry_task_id.strip() and entry_task_id.strip() != task_id:
            continue
        receipt = entry.get("receipt")
        if not isinstance(receipt, dict):
            continue
        receipt_task_id = receipt.get("task_id")
        if isinstance(receipt_task_id, str) and receipt_task_id.strip() and receipt_task_id.strip() != task_id:
            continue
        lease_id = receipt.get("lease_id")
        if not isinstance(lease_id, str) or not lease_id.strip():
            continue
        normalized_id = lease_id.strip()
        by_lease_id.pop(normalized_id, None)
        by_lease_id[normalized_id] = entry
    return list(by_lease_id.items())


def _historical_record_identity_matches(
    record: dict[str, Any],
    stored_lease: dict[str, Any],
    *,
    task_id: str,
    expected_lease_id: str,
    history_entry: dict[str, Any],
) -> bool:
    """Return True when a durable historical record matches its trusted receipt."""
    if record.get("lease_id") != expected_lease_id:
        return False
    if stored_lease.get("lease_id") != expected_lease_id:
        return False
    if str(stored_lease.get("task_id") or "").strip() != task_id:
        return False
    receipt = history_entry.get("receipt") if isinstance(history_entry.get("receipt"), dict) else {}

    def _expected_str(field: str) -> str | None:
        receipt_val = receipt.get(field)
        if isinstance(receipt_val, str) and receipt_val:
            return receipt_val
        entry_val = history_entry.get(field)
        if isinstance(entry_val, str) and entry_val:
            return entry_val
        return None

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
        expected = _expected_str(field)
        if expected is not None and stored_lease.get(field) != expected:
            return False
    if LINEAGE_RECOVERY_FIELD in receipt:
        if stored_lease.get(LINEAGE_RECOVERY_FIELD) != receipt.get(LINEAGE_RECOVERY_FIELD):
            return False
    sig = stored_lease.get("signature")
    expected_key_id = _expected_str("signature_key_id")
    if expected_key_id is not None and (not isinstance(sig, dict) or sig.get("key_id") != expected_key_id):
        return False
    expected_nonce_digest = _expected_str("nonce_digest")
    if expected_nonce_digest is not None and _safe_digest(stored_lease.get("nonce")) != expected_nonce_digest:
        return False
    expected_sig_digest = _expected_str("signature_digest")
    if expected_sig_digest is not None and (
        not isinstance(sig, dict) or _safe_digest(sig.get("value")) != expected_sig_digest
    ):
        return False
    for field in ("issued_at", "expires_at", "request_fingerprint", "approval_id", "approval_nonce_digest"):
        expected = _expected_str(field)
        if expected is not None and record.get(field) != expected:
            return False
    return True


def _parse_record_timestamp(value: Any) -> datetime | None:
    try:
        return _parse_timestamp(value)
    except OverflowError:
        return None


def _terminal_transition_is_consistent(
    record: dict[str, Any],
    stored_lease: dict[str, Any],
) -> bool:
    """Verify a consumed/revoked durable record matches both native CAS backends."""
    lease_id = stored_lease.get("lease_id")
    if not isinstance(lease_id, str) or not lease_id or record.get("lease_id") != lease_id:
        return False
    issued_at = stored_lease.get("issued_at")
    if not isinstance(issued_at, str) or not issued_at or record.get("issued_at") != issued_at:
        return False
    expires_at = stored_lease.get("expires_at")
    if not isinstance(expires_at, str) or not expires_at or record.get("expires_at") != expires_at:
        return False
    parsed_issued = _parse_record_timestamp(issued_at)
    parsed_expires = _parse_record_timestamp(expires_at)
    if parsed_issued is None or parsed_expires is None or parsed_expires <= parsed_issued:
        return False
    issued_by = record.get("issued_by")
    if not isinstance(issued_by, str) or not issued_by.strip():
        return False
    for field in ("request_fingerprint", "approval_id", "approval_nonce_digest"):
        if field in stored_lease and record.get(field) != stored_lease.get(field):
            return False

    state = record.get("state")
    if state == STATE_CONSUMED:
        if _parse_record_timestamp(record.get("consumed_at")) is None:
            return False
        consumed_by = record.get("consumed_by")
        if not isinstance(consumed_by, str) or not consumed_by.strip():
            return False
        if record.get("revoked_at") is not None or record.get("revoked_reason") is not None:
            return False
        return True
    if state == STATE_REVOKED:
        if _parse_record_timestamp(record.get("revoked_at")) is None:
            return False
        revoked_reason = record.get("revoked_reason")
        if not isinstance(revoked_reason, str) or not revoked_reason.strip():
            return False
        if record.get("consumed_at") is not None or record.get("consumed_by") is not None:
            return False
        return True
    return False


def _historical_lease_conflict(
    record: dict[str, Any],
    public_key: Any | None,
    now: datetime,
    *,
    task_id: str | None = None,
    expected_history: tuple[str, dict[str, Any]] | None = None,
) -> str | None:
    """Return a safe refusal reason, or None only for provably expired history.

    This replaces the boolean expiry predicate without relaxing it: signature
    verification must precede trusting timestamps, and every uncertainty blocks.
    """
    if not isinstance(record, dict) or record.get("state") not in LEASE_STATES:
        return _UNKNOWN_LEASE_STATE
    stored_lease = record.get("lease")
    if not isinstance(stored_lease, dict):
        return _HISTORICAL_RECORD_CORRUPTED
    if public_key is None:
        return _VERIFICATION_MATERIAL_UNAVAILABLE
    try:
        if signature_errors(stored_lease, public_key=public_key):
            return _HISTORICAL_SIGNATURE_UNVERIFIABLE
    except UnicodeEncodeError:
        # Text with no UTF-8 encoding has no signed bytes to verify.
        return _HISTORICAL_SIGNATURE_UNVERIFIABLE
    if expected_history is not None and task_id is not None:
        expected_lease_id, history_entry = expected_history
        if not _historical_record_identity_matches(
            record,
            stored_lease,
            task_id=task_id,
            expected_lease_id=expected_lease_id,
            history_entry=history_entry,
        ):
            return _HISTORICAL_RECORD_CORRUPTED
    if record.get("state") != STATE_ISSUED:
        if not _terminal_transition_is_consistent(record, stored_lease):
            return _HISTORICAL_RECORD_CORRUPTED
        return None
    try:
        # Reuse canonical validity-window rules so skew and max-TTL bounds match verify_lease.
        window_errors = _validity_window_errors(stored_lease, now.astimezone(UTC))
    except OverflowError:
        return _HISTORICAL_TIMESTAMPS_UNCERTAIN
    if not window_errors:
        return _OTHER_APPROVAL_ACTIVE
    if len(window_errors) == 1 and window_errors[0].startswith("lease expired at "):
        return None
    if any(
        "must be an rfc3339 timestamp with a timezone" in err.lower()
        or "lease.expires_at must be after lease.issued_at" in err.lower()
        for err in window_errors
    ):
        return _HISTORICAL_TIMESTAMPS_UNCERTAIN
    return _HISTORICAL_VALIDITY_WINDOW_INVALID


def _current_lease_errors(
    lease: Any,
    *,
    public_key: Any,
    state_store: LeaseStateStore,
    task_id: str,
    request: dict[str, Any],
    fingerprint: str,
    now: datetime,
    manifest: dict[str, Any] | None = None,
) -> list[str]:
    """Verify this approval's own durable lease against its exact request.

    A stored value that makes the verifier raise is a refusal like any other;
    letting it escape would leave the reservation `issuing` with no receipt.
    """
    try:
        verify_errs = verify_lease(
            lease,
            public_key=public_key,
            state_store=state_store,
            expected_task_id=task_id,
            expected_candidate_sha=str(request.get("candidate_sha") or ""),
            expected_manifest_digest=str(request.get("manifest_digest") or ""),
            expected_environment=str(request.get("target_environment") or ""),
            expected_action=str(request.get("action") or DEFAULT_ACTION),
            expected_request_fingerprint=fingerprint,
            expected_approval_id=str(request.get("approval_id") or ""),
            expected_approval_nonce_digest=_safe_digest(request.get("nonce")),
            now=now,
        )
    except UnicodeEncodeError:
        return ["lease signature does not verify against the configured public key"]
    except OverflowError:
        return ["lease timestamps are outside the comparable range"]
    if not verify_errs and isinstance(manifest, dict) and lease.get("release_id") != manifest.get("release_id"):
        verify_errs.append("durable lease release_id does not match manifest")
    return verify_errs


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

    settings, settings_errors = issuer_settings(config)
    if settings is None:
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

    changed = False
    status = load_status(config)
    if not isinstance(status, dict):
        return False
    time_source = clock or (lambda: now)
    def current_time() -> datetime:
        return _utc(time_source())
    timestamp = current_time()
    root = config_path(config, "status_file").parent
    archive_dir = root / "ai-task-archive/tasks"

    schema = config.get("schema", {}) or {} if isinstance(config, dict) else {}
    tasks_path = schema.get("tasks_path", "tasks")
    task_id_field = schema.get("task_id_field", "id")

    for initial_task in list(status.get(tasks_path) or []):
        if not isinstance(initial_task, dict) or REQUEST_FIELD not in initial_task:
            continue
        task_id = str(initial_task.get(task_id_field, initial_task.get("id")) or "").strip()
        if not task_id:
            continue

        # Reacquire the full live task before archiving/reserving and after snapshot changes
        live_task = _task_index(status, task_id, config=config)
        if not isinstance(live_task, dict) or REQUEST_FIELD not in live_task:
            continue
        task = live_task
        request = task.get(REQUEST_FIELD)
        if not isinstance(request, dict):
            continue
        fingerprint = request_fingerprint(task_id, request)
        previous = task.get(ISSUANCE_FIELD)
        is_issuing_recovery = (
            isinstance(previous, dict)
            and previous.get("request_fingerprint") == fingerprint
            and previous.get("state") == "issuing"
        )
        if isinstance(previous, dict) and previous.get("request_fingerprint") == fingerprint:
            if previous.get("state") in _FINAL_NO_RETRY_STATES | {"blocked"}:
                continue

        if not is_issuing_recovery:
            errors = request_errors(status, task, request, now=timestamp)
            errors.extend(
                _nonce_reuse_errors(
                    status, task_id, fingerprint, _safe_digest(request.get("nonce")), archive_dir=archive_dir, config=config
                )
            )
            if errors:
                changed = _record_blocked(
                    config, status, task, request, fingerprint, settings, errors, commit_status=commit_status
                ) or changed
                continue

        if not is_issuing_recovery:
            # Reserve the exact approval before any secret or GCS access. A later
            # CAS conflict means the request may have changed, so it cannot issue.
            _archive_current_issuance(task)
            reservation = _issuance_record(
                state="issuing",
                task_id=task_id,
                request=request,
                fingerprint=fingerprint,
                settings=settings,
                receipt=_receipt(None, errors=[], issued_at=timestamp),
                updated_at=timestamp,
            )
            if not _commit_result(config, status, task, reservation, commit_status=commit_status):
                continue
            changed = True
            _write_activity(config, "release_lease_issuance_reserved", task_id=task_id, record=reservation)
        else:
            reservation = previous

        reserved = _status_still_reserved(config, task_id=task_id, fingerprint=fingerprint)
        if reserved is None:
            continue
        status, task, request = reserved
        registry, manifest, input_errors = _read_release_inputs(root, str(request.get("candidate_sha") or ""))
        errors = request_errors(status, task, request, now=current_time())
        errors.extend(input_errors)
        errors.extend(_exact_binding_errors(request, registry, manifest))
        errors.extend(_build_run_binding_errors(request, registry))
        ref_sha, ref_errors = check_dispatch_ref_errors(
            settings, str(request.get("candidate_sha") or ""), root, ref_resolver=ref_resolver
        )
        errors.extend(ref_errors)
        errors.extend(
            _nonce_reuse_errors(
                status, task_id, fingerprint, _safe_digest(request.get("nonce")), archive_dir=archive_dir, config=config
            )
        )
        errors.extend(
            issuance_errors(
                status=status,
                registry=registry,
                manifest=manifest,
                manifest_errors=input_errors,
                task_id=task_id,
                target_environment=str(request.get("target_environment") or ""),
                release_sha=str(request.get("candidate_sha") or ""),
                archive_dir=archive_dir,
                root=root,
            )
        )

        try:
            state_store = LeaseStateStore(settings["state_uri"], require_existing=True)
            existing_records = state_store.find_leases_for_task(task_id)
            history_records: dict[str, tuple[dict[str, Any], dict[str, Any]]] = {}
            missing_history_entries: list[tuple[str, dict[str, Any]]] = []
            for hist_lease_id, hist_entry in _trusted_history_receipts(task, task_id):
                hist_record = state_store.get(hist_lease_id)
                if hist_record is None:
                    missing_history_entries.append((hist_lease_id, hist_entry))
                else:
                    history_records[hist_lease_id] = (hist_record, hist_entry)
        except (LeaseError, Exception):
            changed = _record_blocked(
                config,
                status,
                task,
                request,
                fingerprint,
                settings,
                ["durable GCS lease state is unavailable or lookup failed"],
                commit_status=commit_status,
                dispatch_ref_sha=ref_sha,
            ) or changed
            continue

        matched_history_ids: set[str] = set()
        reconciled_records: list[tuple[dict[str, Any], tuple[str, dict[str, Any]] | None]] = []
        for record in existing_records:
            matched_history: tuple[str, dict[str, Any]] | None = None
            candidate_ids: list[str] = []
            if isinstance(record, dict):
                record_lease_id = record.get("lease_id")
                if isinstance(record_lease_id, str) and record_lease_id:
                    candidate_ids.append(record_lease_id)
                stored_lease = record.get("lease")
                if isinstance(stored_lease, dict):
                    lease_id = stored_lease.get("lease_id")
                    if isinstance(lease_id, str) and lease_id and lease_id not in candidate_ids:
                        candidate_ids.append(lease_id)
            for cid in candidate_ids:
                if cid in history_records and cid not in matched_history_ids and history_records[cid][0] == record:
                    matched_history_ids.add(cid)
                    matched_history = (cid, history_records[cid][1])
                    break
            if matched_history is None:
                for cid, (hist_record, hist_entry) in history_records.items():
                    if cid not in matched_history_ids and hist_record == record:
                        matched_history_ids.add(cid)
                        matched_history = (cid, hist_entry)
                        break
            reconciled_records.append((record, matched_history))
        for cid, (hist_record, hist_entry) in history_records.items():
            if cid not in matched_history_ids:
                reconciled_records.append((hist_record, (cid, hist_entry)))

        # A state outside the existing lifecycle is uncertainty, not evidence of
        # consumption or expiry. Do not sign, dispatch, or mutate any such record.
        if any(not isinstance(r, dict) or r.get("state") not in LEASE_STATES for r, _ in reconciled_records):
            changed = _record_blocked(
                config, status, task, request, fingerprint, settings,
                errors + [_UNKNOWN_LEASE_STATE], commit_status=commit_status,
                dispatch_ref_sha=ref_sha,
            ) or changed
            continue

        public_key = _resolve_public_key(public_key_loader, settings)
        owned_issued_records = [
            r for r, expected_history in reconciled_records
            if expected_history is None
            and r.get("state") == "issued"
            and _has_exact_lease_ownership(r.get("lease"), task_id, request)
        ]
        owned_record_ids = {id(r) for r in owned_issued_records}
        unowned_records = [
            (r, expected_history) for r, expected_history in reconciled_records
            if id(r) not in owned_record_ids
        ]
        active_unowned_records = []
        unowned_conflicts = []
        for record, expected_history in unowned_records:
            conflict = _historical_lease_conflict(
                record,
                public_key,
                current_time(),
                task_id=task_id,
                expected_history=expected_history,
            )
            if conflict is not None:
                active_unowned_records.append(record)
                if conflict not in unowned_conflicts:
                    unowned_conflicts.append(conflict)
        missing_history_conflicts = [_HISTORICAL_RECORD_CORRUPTED] if missing_history_entries else []
        for conflict in missing_history_conflicts:
            if conflict not in unowned_conflicts:
                unowned_conflicts.append(conflict)

        lease = None
        if is_issuing_recovery:
            # P1: An existing issuing reservation with no provable exact durable lease
            # (including consumed/revoked/absent) must terminate non-dispatchably without
            # loading the key or re-signing.
            if len(reconciled_records) == 0:
                changed = _record_blocked(
                    config,
                    status,
                    task,
                    request,
                    fingerprint,
                    settings,
                    [
                        "issuing reservation has no durable lease record in state store; re-signing is prohibited without a new approval request",
                        *missing_history_conflicts,
                    ],
                    commit_status=commit_status,
                    dispatch_ref_sha=ref_sha,
                ) or changed
                continue

            if len(owned_issued_records) == 0:
                if len(active_unowned_records) == 1:
                    changed = _record_blocked(
                        config,
                        status,
                        task,
                        request,
                        fingerprint,
                        settings,
                        ["durable lease payload does not match current request parameters or exact approval identity", *unowned_conflicts],
                        commit_status=commit_status,
                        dispatch_ref_sha=ref_sha,
                    ) or changed
                    continue
                if len(active_unowned_records) > 1:
                    changed = _record_blocked(
                        config,
                        status,
                        task,
                        request,
                        fingerprint,
                        settings,
                        ["multiple conflicting unconsumed leases in durable state", *unowned_conflicts],
                        commit_status=commit_status,
                        dispatch_ref_sha=ref_sha,
                    ) or changed
                    continue

                # Only lifecycle states reach here; unknown ones were refused above.
                found_states = ", ".join(sorted({r["state"] for r, _ in reconciled_records}))
                changed = _record_blocked(
                    config,
                    status,
                    task,
                    request,
                    fingerprint,
                    settings,
                    [
                        f"issuing reservation has no active issued lease in durable state (found states: {found_states}); re-signing is prohibited without a new approval request",
                        *missing_history_conflicts,
                    ],
                    commit_status=commit_status,
                    dispatch_ref_sha=ref_sha,
                ) or changed
                continue

            if len(owned_issued_records) > 1:
                for r in owned_issued_records:
                    stored_lease = r.get("lease")
                    if _has_exact_lease_ownership(stored_lease, task_id, request):
                        try:
                            state_store.revoke(stored_lease, reason="multiple conflicting unconsumed leases in durable state")
                        except Exception:
                            pass
                changed = _record_blocked(
                    config,
                    status,
                    task,
                    request,
                    fingerprint,
                    settings,
                    [
                        _CURRENT_LEASE_CONFLICT,
                        "multiple conflicting unconsumed leases in durable state",
                        *unowned_conflicts,
                    ],
                    commit_status=commit_status,
                    dispatch_ref_sha=ref_sha,
                ) or changed
                continue

            rec = owned_issued_records[0]
            stored_lease = rec.get("lease")
            if not isinstance(stored_lease, dict):
                changed = _record_blocked(
                    config,
                    status,
                    task,
                    request,
                    fingerprint,
                    settings,
                    ["durable lease record has no lease payload"],
                    commit_status=commit_status,
                    dispatch_ref_sha=ref_sha,
                ) or changed
                continue

            # Rule: never revoke task-wide/unrelated leases without exact ownership
            if not _has_exact_lease_ownership(stored_lease, task_id, request):
                changed = _record_blocked(
                    config,
                    status,
                    task,
                    request,
                    fingerprint,
                    settings,
                    ["durable lease payload does not match current request parameters or exact approval identity"],
                    commit_status=commit_status,
                    dispatch_ref_sha=ref_sha,
                ) or changed
                continue

            if public_key is None:
                combined_errors = [_VERIFICATION_MATERIAL_UNAVAILABLE]
                if len(active_unowned_records) >= 1:
                    combined_errors.append("multiple conflicting unconsumed leases in durable state")
                for conflict in unowned_conflicts:
                    if conflict not in combined_errors:
                        combined_errors.append(conflict)
                changed = _record_blocked(
                    config,
                    status,
                    task,
                    request,
                    fingerprint,
                    settings,
                    combined_errors,
                    commit_status=commit_status,
                    dispatch_ref_sha=ref_sha,
                ) or changed
                continue

            verify_errs = _current_lease_errors(
                stored_lease,
                public_key=public_key,
                state_store=state_store,
                task_id=task_id,
                request=request,
                fingerprint=fingerprint,
                now=current_time(),
                manifest=manifest,
            )

            if len(active_unowned_records) >= 1:
                combined_errors = (
                    [_CURRENT_LEASE_CONFLICT, *verify_errs] if verify_errs else []
                ) + ["multiple conflicting unconsumed leases in durable state"]
                for conflict in unowned_conflicts:
                    if conflict not in combined_errors:
                        combined_errors.append(conflict)
                try:
                    state_store.revoke(stored_lease, reason="multiple conflicting unconsumed leases in durable state")
                except Exception:
                    pass
                changed = _record_blocked(
                    config,
                    status,
                    task,
                    request,
                    fingerprint,
                    settings,
                    combined_errors,
                    commit_status=commit_status,
                    dispatch_ref_sha=ref_sha,
                ) or changed
                continue

            combined_errors = errors + ([_CURRENT_LEASE_CONFLICT] if verify_errs else []) + verify_errs
            for conflict in missing_history_conflicts:
                if conflict not in combined_errors:
                    combined_errors.append(conflict)
            # A lapsed request is not a conflict of the lease issued for it.
            req_exp_time = parse_iso_timestamp(request.get("expires_at") or "")
            if req_exp_time is None or req_exp_time <= current_time():
                combined_errors.append("release_lease_request has expired or has invalid expiry")
            if combined_errors:
                try:
                    state_store.revoke(stored_lease, reason="orphan lease expired, failed verification, or preconditions failed")
                except Exception:
                    pass
                changed = _record_blocked(
                    config,
                    status,
                    task,
                    request,
                    fingerprint,
                    settings,
                    combined_errors,
                    commit_status=commit_status,
                    dispatch_ref_sha=ref_sha,
                ) or changed
                continue

            lease = stored_lease

        else:
            if errors:
                changed = _record_blocked(
                    config,
                    status,
                    task,
                    request,
                    fingerprint,
                    settings,
                    errors,
                    commit_status=commit_status,
                    dispatch_ref_sha=ref_sha,
                ) or changed
                continue

            if unowned_conflicts or owned_issued_records:
                reconciliation_errors: list[str] = []
                if len(owned_issued_records) > 1:
                    reconciliation_errors.append(_CURRENT_LEASE_CONFLICT)
                if owned_issued_records and public_key is None:
                    reconciliation_errors.append(_VERIFICATION_MATERIAL_UNAVAILABLE)
                if len(owned_issued_records) == 1 and public_key is not None:
                    stored_lease = owned_issued_records[0].get("lease")
                    verify_errs = _current_lease_errors(
                        stored_lease,
                        public_key=public_key,
                        state_store=state_store,
                        task_id=task_id,
                        request=request,
                        fingerprint=fingerprint,
                        now=current_time(),
                        manifest=manifest,
                    )
                    if verify_errs:
                        reconciliation_errors.extend([_CURRENT_LEASE_CONFLICT, *verify_errs])
                    elif not unowned_conflicts:
                        lease = stored_lease
                for conflict in unowned_conflicts:
                    if conflict not in reconciliation_errors:
                        reconciliation_errors.append(conflict)
                if lease is None:
                    if not unowned_conflicts:
                        for r in owned_issued_records:
                            stored_lease = r.get("lease")
                            if _has_exact_lease_ownership(stored_lease, task_id, request):
                                try:
                                    state_store.revoke(
                                        stored_lease,
                                        reason="existing unconsumed lease failed reconciliation on fresh issuance",
                                    )
                                except Exception:
                                    pass
                    changed = _record_blocked(
                        config,
                        status,
                        task,
                        request,
                        fingerprint,
                        settings,
                        reconciliation_errors,
                        commit_status=commit_status,
                        dispatch_ref_sha=ref_sha,
                    ) or changed
                    continue

            if lease is None:
                try:
                    private_key = private_key_loader(settings["secret_reference"])
                except Exception:
                    changed = _record_blocked(
                        config,
                        status,
                        task,
                        request,
                        fingerprint,
                        settings,
                        ["Secret Manager signing key is unavailable"],
                        commit_status=commit_status,
                        dispatch_ref_sha=ref_sha,
                    ) or changed
                    continue

                reserved = _status_still_reserved(config, task_id=task_id, fingerprint=fingerprint)
                if reserved is None:
                    del private_key
                    continue
                status, task, request = reserved
                registry, manifest, input_errors = _read_release_inputs(root, str(request.get("candidate_sha") or ""))
                post_errors = request_errors(status, task, request, now=current_time())
                post_errors.extend(input_errors)
                post_errors.extend(_exact_binding_errors(request, registry, manifest))
                post_errors.extend(_build_run_binding_errors(request, registry))
                ref_sha, post_ref_errors = check_dispatch_ref_errors(
                    settings, str(request.get("candidate_sha") or ""), root, ref_resolver=ref_resolver
                )
                post_errors.extend(post_ref_errors)
                post_errors.extend(
                    _nonce_reuse_errors(
                        status, task_id, fingerprint, _safe_digest(request.get("nonce")), archive_dir=archive_dir, config=config
                    )
                )
                post_errors.extend(
                    issuance_errors(
                        status=status,
                        registry=registry,
                        manifest=manifest,
                        manifest_errors=input_errors,
                        task_id=task_id,
                        target_environment=str(request.get("target_environment") or ""),
                        release_sha=str(request.get("candidate_sha") or ""),
                        archive_dir=archive_dir,
                        root=root,
                    )
                )
                if post_errors:
                    del private_key
                    changed = _record_blocked(
                        config,
                        status,
                        task,
                        request,
                        fingerprint,
                        settings,
                        post_errors,
                        commit_status=commit_status,
                        dispatch_ref_sha=ref_sha,
                    ) or changed
                    continue

                try:
                    lease = issue_release_lease(
                        task_id=task_id,
                        target_environment=str(request["target_environment"]),
                        status=status,
                        registry=registry,
                        manifest=manifest,
                        manifest_errors=input_errors,
                        private_key=private_key,
                        state_store=state_store,
                        allowed_action=DEFAULT_ACTION,
                        ttl_seconds=settings["ttl_seconds"],
                        release_sha=str(request["candidate_sha"]),
                        archive_dir=archive_dir,
                        issued_at=current_time(),
                        root=root,
                        request_fingerprint=fingerprint,
                        approval_id=str(request.get("approval_id") or ""),
                        approval_nonce_digest=_safe_digest(request.get("nonce")),
                        lineage_recovery=(
                            deepcopy(request[LINEAGE_RECOVERY_FIELD])
                            if isinstance(request.get(LINEAGE_RECOVERY_FIELD), dict)
                            else request.get(LINEAGE_RECOVERY_FIELD)
                        ),
                    )
                except (LeaseError, ValueError):
                    del private_key
                    changed = _record_blocked(
                        config,
                        status,
                        task,
                        request,
                        fingerprint,
                        settings,
                        ["lease issuance or durable GCS CAS failed"],
                        commit_status=commit_status,
                        dispatch_ref_sha=ref_sha,
                    ) or changed
                    continue
                del private_key

        # Re-check status reservation and full eligibility after storage operations
        reserved = _status_still_reserved(config, task_id=task_id, fingerprint=fingerprint)
        if reserved is None:
            continue
        status, task, request = reserved

        lease_exp = parse_iso_timestamp(lease.get("expires_at") or "")
        req_exp = parse_iso_timestamp(request.get("expires_at") or "")
        if lease_exp is None or req_exp is None or lease_exp <= current_time() or req_exp <= current_time():
            if _has_exact_lease_ownership(lease, task_id, request):
                try:
                    state_store.revoke(lease, reason="lease or request expired or invalid before status receipt commit")
                except Exception:
                    pass
            changed = _record_blocked(
                config,
                status,
                task,
                request,
                fingerprint,
                settings,
                ["lease or request expired or invalid expiry timestamp before status receipt commit"],
                commit_status=commit_status,
                dispatch_ref_sha=ref_sha,
            ) or changed
            continue

        admission = _revalidate_reserved_admission(
            config,
            task_id=task_id,
            fingerprint=fingerprint,
            settings=settings,
            root=root,
            archive_dir=archive_dir,
            ref_resolver=ref_resolver,
            current_time=current_time,
        )
        if admission is None:
            if _has_exact_lease_ownership(lease, task_id, request):
                try:
                    state_store.revoke(lease, reason="canonical reservation changed during final admission validation")
                except Exception:
                    pass
            continue
        status, task, request, final_ref_sha, final_errors, registry, manifest = admission
        if final_errors:
            if _has_exact_lease_ownership(lease, task_id, request):
                try:
                    state_store.revoke(lease, reason="preconditions revoked or invalid before status receipt commit")
                except Exception:
                    pass
            changed = _record_blocked(
                config,
                status,
                task,
                request,
                fingerprint,
                settings,
                final_errors,
                commit_status=commit_status,
                dispatch_ref_sha=final_ref_sha or ref_sha,
            ) or changed
            continue
        ref_sha = final_ref_sha

        # Re-read the clock after all input and ref callbacks before committing the receipt.
        pre_commit_lease_exp = parse_iso_timestamp(lease.get("expires_at") or "")
        pre_commit_req_exp = parse_iso_timestamp(request.get("expires_at") or "")
        pre_commit_now = current_time()
        if (
            pre_commit_lease_exp is None
            or pre_commit_req_exp is None
            or pre_commit_lease_exp <= pre_commit_now
            or pre_commit_req_exp <= pre_commit_now
        ):
            if _has_exact_lease_ownership(lease, task_id, request):
                try:
                    state_store.revoke(lease, reason="lease or request expired after slow validation before receipt commit")
                except Exception:
                    pass
            changed = _record_blocked(
                config,
                status,
                task,
                request,
                fingerprint,
                settings,
                ["lease or request expired after validation before receipt commit; re-signing prohibited without new approval"],
                commit_status=commit_status,
                dispatch_ref_sha=ref_sha,
            ) or changed
            continue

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
                dispatch_ref=settings.get("dispatch_ref", DEFAULT_DISPATCH_REF),
                dispatch_ref_sha=ref_sha,
            ),
            updated_at=current_time(),
        )
        expected_issuance = deepcopy(issued_record)
        expected_request = deepcopy(request)
        if not _commit_result(config, status, task, issued_record, commit_status=commit_status):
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
                current_time=current_time,
            )
            if retry_admission is None:
                if _has_exact_lease_ownership(lease, task_id, request):
                    try:
                        state_store.revoke(lease, reason="canonical reservation changed after receipt CAS rejection")
                    except Exception:
                        pass
                continue
            status, task, request, retry_ref_sha, retry_errors, registry, manifest = retry_admission
            retry_lease_exp = parse_iso_timestamp(lease.get("expires_at") or "")
            retry_req_exp = parse_iso_timestamp(request.get("expires_at") or "")
            retry_now = current_time()
            if (
                retry_errors
                or retry_lease_exp is None
                or retry_req_exp is None
                or retry_lease_exp <= retry_now
                or retry_req_exp <= retry_now
            ):
                retry_errors = retry_errors or ["lease or request expired before receipt CAS retry"]
                if _has_exact_lease_ownership(lease, task_id, request):
                    try:
                        state_store.revoke(lease, reason="approval changed or expired after receipt CAS rejection")
                    except Exception:
                        pass
                changed = _record_blocked(
                    config,
                    status,
                    task,
                    request,
                    fingerprint,
                    settings,
                    retry_errors,
                    commit_status=commit_status,
                    dispatch_ref_sha=retry_ref_sha,
                ) or changed
                continue
            ref_sha = retry_ref_sha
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
                    dispatch_ref=settings.get("dispatch_ref", DEFAULT_DISPATCH_REF),
                    dispatch_ref_sha=ref_sha,
                ),
                updated_at=current_time(),
            )
            expected_issuance = deepcopy(issued_record)
            expected_request = deepcopy(request)
            if not _commit_result(
                config,
                status,
                task,
                issued_record,
                commit_status=commit_status,
            ):
                # A second CAS rejection is terminal for this cycle: never dispatch.
                continue
        changed = True
        _write_activity(config, "release_lease_issued", task_id=task_id, record=issued_record)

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
            current_time=current_time,
            expected_state="issued",
            expected_issuance=expected_issuance,
            expected_request=expected_request,
        )
        if post_admission is None:
            if _has_exact_lease_ownership(lease, task_id, request):
                try:
                    state_store.revoke(lease, reason="canonical approval or issuance changed before dispatch")
                except Exception:
                    pass
            continue
        status, task, request, post_ref_sha, post_errors, registry, manifest = post_admission
        post_commit_lease_exp = parse_iso_timestamp(lease.get("expires_at") or "")
        post_commit_req_exp = parse_iso_timestamp(request.get("expires_at") or "")
        post_commit_now = current_time()
        if (
            post_commit_lease_exp is None
            or post_commit_req_exp is None
            or post_commit_lease_exp <= post_commit_now
            or post_commit_req_exp <= post_commit_now
        ):
            expired_record = dict(issued_record)
            expired_record["state"] = "expired_before_dispatch"
            expired_record["updated_at"] = current_time().replace(microsecond=0).isoformat()
            expired_record["dispatch"] = "expired"
            if _commit_result(
                config, status, task, expired_record, commit_status=commit_status,
                expected_issuance=expected_issuance, expected_request=expected_request,
            ):
                _write_activity(
                    config, "release_lease_expired_before_dispatch", task_id=task_id, record=expired_record
                )
            if _has_exact_lease_ownership(lease, task_id, request):
                try:
                    state_store.revoke(lease, reason="lease or request expired after receipt commit before dispatch")
                except Exception:
                    pass
            continue

        if post_errors:
            if _has_exact_lease_ownership(lease, task_id, request):
                try:
                    state_store.revoke(lease, reason="approval or release preconditions changed before dispatch")
                except Exception:
                    pass
            blocked_record = dict(issued_record)
            blocked_record["state"] = "blocked"
            blocked_record["updated_at"] = current_time().replace(microsecond=0).isoformat()
            blocked_record["dispatch"] = "blocked"
            blocked_record["receipt"] = _receipt(
                lease,
                errors=post_errors,
                issued_at=parse_iso_timestamp(lease.get("issued_at") or "") or current_time(),
                dispatch_ref=settings.get("dispatch_ref", DEFAULT_DISPATCH_REF),
                dispatch_ref_sha=post_ref_sha,
            )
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
                _write_activity(config, "release_lease_blocked_before_dispatch", task_id=task_id, record=blocked_record)
            continue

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
            continue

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
    "issuer_settings",
    "load_private_key_from_secret_reference",
    "process_release_lease_issuance",
    "request_errors",
    "request_fingerprint",
    "resolve_ref_sha",
]
