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
from collections import Counter
from collections.abc import Callable
from copy import deepcopy
from dataclasses import dataclass
from dataclasses import field as dataclass_field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from common import config_path, load_status, parse_iso_timestamp, write_activity_log
from release_lease import ISSUER_NAME, issuance_errors, issue_release_lease

from delivery_toolchain.release.check_runtime_admission import check_candidate_ancestry
from delivery_toolchain.release.release_lease import (
    DEFAULT_ACTION,
    LEASE_ID_PATTERN,
    LEASE_STATES,
    LINEAGE_RECOVERY_FIELD,
    NOT_BEFORE_SKEW_SECONDS,
    SHA256_DIGEST_PATTERN,
    SHA_PATTERN,
    STATE_CONSUMED,
    STATE_ISSUED,
    STATE_REVOKED,
    Ed25519PublicKey,
    LeaseError,
    LeaseIssuanceError,
    LeaseStateStore,
    _parse_timestamp,
    _validity_window_errors,
    build_receipt,
    json_values_equal,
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
})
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


def _parse_aware_timestamp(value: Any) -> datetime | None:
    """Apply the lease module's timestamp rule; an uncomparable value is invalid."""
    try:
        return _parse_timestamp(value)
    except OverflowError:
        return None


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

    approved_at = _parse_aware_timestamp(request.get("approved_at"))
    expires_at = _parse_aware_timestamp(request.get("expires_at"))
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
    archive_dir: Path | None,
    config: dict[str, Any] | None = None,
) -> tuple[list[str], bool]:
    """Return errors and whether native evidence proves a spent/unusable nonce.

    A damaged receipt or unreadable archive is uncertainty, not a failed
    authorization precondition that permits cleanup of a verified lease.
    """
    if not nonce_digest:
        return ["release_lease_request nonce is unavailable"], True

    schema = (config.get("schema", {}) or {}) if isinstance(config, dict) else {}
    tasks_path = schema.get("tasks_path", "tasks")
    task_id_field = schema.get("task_id_field", "id")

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
            return [_HISTORICAL_RECORD_CORRUPTED], False
        if reused(
            task.get(ISSUANCE_FIELD),
            history,
            str(task.get(task_id_field, task.get("id")) or "").strip(),
            archived=False,
        ):
            return ["release_lease_request nonce was already used by a different issuance"], True

    if archive_dir is None:
        return [], False
    try:
        if not archive_dir.exists():
            return [], False
        if not archive_dir.is_dir():
            return ["release lease archive path is not a directory"], False
        snapshots = sorted(archive_dir.glob("*.json"))
    except OSError:
        return ["release lease archive cannot be scanned"], False
    for snapshot in snapshots:
        try:
            envelope = json.loads(snapshot.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError):
            return ["release lease archive contains an unreadable task snapshot"], False
        archived_task = envelope.get("task") if isinstance(envelope, dict) else None
        if not isinstance(archived_task, dict):
            return ["release lease archive contains a malformed task snapshot"], False
        history = _issuance_history(archived_task)
        if history is None or (
            ISSUANCE_FIELD in archived_task and not _recognizable_issuance(archived_task[ISSUANCE_FIELD])
        ):
            return [_HISTORICAL_RECORD_CORRUPTED], False
        if reused(
            archived_task.get(ISSUANCE_FIELD),
            history,
            str(archived_task.get(task_id_field, archived_task.get("id")) or "").strip(),
            archived=True,
        ):
            return ["release_lease_request nonce was already used by an archived issuance"], True
    return [], False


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
    # Native request validation refuses a missing nonce before reserving. Both
    # historical writers and the current writer emitted this complete refusal;
    # the later reservation_not_attempted annotation is not its proof.
    no_reservation = (
        native and record.get("state") == "blocked"
        and isinstance(receipt, dict)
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
        # The first v1 writer predates BOTH outer dispatch-ref fields. Only
        # that complete generation is historical nonce evidence; losing one
        # field from a later generation is still corruption. Current recovery
        # separately requires the current reservation contract.
        pre_ref = early_receipt and not any(k in record for k in ("dispatch_ref", "dispatch_ref_sha"))
        if record["state"] == "issuing":
            # The reservation writer emits ONLY an empty, unadmitted receipt.
            # A dispatched/unknown receipt relabelled issuing is spent evidence,
            # not a crash reservation. Preserve it rather than dispatching twice.
            if (
                errors or "dispatch" in record
                or (not pre_ref and (
                    record.get("dispatch_ref_sha", "missing") is not None
                    or not isinstance(record.get("dispatch_ref"), str)
                    or not _REF_PATTERN.fullmatch(record["dispatch_ref"])
                    or SHA_PATTERN.fullmatch(record["dispatch_ref"])
                ))
                or not json_values_equal(
                    {k: v for k, v in receipt.items() if k not in ("related_lease_ids", "owned_lease_receipts")},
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
        if (no_reservation or record["state"] == "issuing") and (
            not all(k in record for k in (
                "task_id", "approval_id", "candidate_sha", "manifest_digest", "target_environment",
                "manifest_run_id", "secret_reference", "state_uri", "workflow", "updated_at",
                *(() if pre_ref else ("dispatch_ref", "dispatch_ref_sha")),
            ))
            or not isinstance(record["task_id"], str) or not record["task_id"]
            or not isinstance(record["approval_id"], str)
            or not isinstance(record["secret_reference"], str) or not _SECRET_REFERENCE.fullmatch(record["secret_reference"])
            or not isinstance(record["state_uri"], str) or not re.fullmatch(r"gs://[^/]+/.+", record["state_uri"])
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
        if current.get("state") == "issuing":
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
            if "request_digest" in current:
                req_digest = _request_snapshot_digest(request)
                if req_digest != current["request_digest"] and not (
                    request.get("status") != "approved"
                    and _request_snapshot_digest(dict(request, status="approved")) == current["request_digest"]
                ):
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
    if dispatch_ref is not None:
        document["dispatch_ref"] = dispatch_ref
    if dispatch_ref_sha is not None:
        document["dispatch_ref_sha"] = dispatch_ref_sha
    return document


def _required_owned_lease_ids(record: dict[str, Any], receipt: dict[str, Any]) -> list[Any] | None:
    """Return lease ids that MUST have an explicit per-original receipt row.

    Individual per-original receipts (carrying ``durable_record_digest``) are
    validated as leaf records and never embed ``owned_lease_receipts``.
    New-writer records (carrying ``request_digest``) and ``issuing`` records
    must carry a complete per-original receipt for every owned lease id.
    """
    if "durable_record_digest" in receipt:
        return None
    state = record.get("state")
    lease_id = receipt.get("lease_id")
    related = receipt.get("related_lease_ids", [])
    related_list = related if isinstance(related, list) else []
    if state == "issuing":
        return [lease_id, *related_list]
    if state in ("issued", "dispatched", "dispatch_unknown", "expired_before_dispatch"):
        if "request_digest" in record or "owned_lease_receipts" in receipt:
            return [lease_id, *related_list]
        return None
    if state == "blocked" and "request_digest" in record and isinstance(lease_id, str):
        return [lease_id]
    return None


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
    ids.discard(receipt.get("lease_id"))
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
) -> bool:
    """Commit the owned-original checkpoint and revalidate everything post-sync.

    Only returns True when the latest board authorization (without any
    withdrawal cleanup exception), reservation, history, durable store,
    release inputs, and eligibility still authorize persisting *row*.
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
        return False
    status, task, _ = reserved
    prev_receipt = expected_issuance.get("receipt") if isinstance(expected_issuance.get("receipt"), dict) else {}
    pre_checkpoint_ids = {
        value for value in [
            prev_receipt.get("lease_id"),
            *(prev_receipt.get("related_lease_ids") if isinstance(prev_receipt.get("related_lease_ids"), list) else []),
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

    post_reserved = _status_still_reserved(
        config, task_id=task_id, fingerprint=fingerprint,
        expected_state="issuing", expected_issuance=checkpoint,
        expected_request=expected_request, expected_history=expected_history,
        allow_withdrawn=False,
    )
    if post_reserved is None:
        return False
    _, post_task, post_request = post_reserved
    try:
        snapshots, records, history_uncertain = _reconciled_durable_records(
            state_store, task_id, post_task, pending_lease_id=pending_lease_id,
        )
    except Exception:
        return False
    registry, manifest, input_errors = _read_release_inputs(
        root, str(post_request.get("candidate_sha") or ""),
    )
    if input_errors or not isinstance(manifest, dict) or lease.get("release_id") != manifest.get("release_id"):
        if refusal_errors is not None and input_errors:
            refusal_errors.extend(input_errors)
        return False
    post_reserved = _status_still_reserved(
        config, task_id=task_id, fingerprint=fingerprint,
        expected_state="issuing", expected_issuance=checkpoint,
        expected_request=expected_request, expected_history=expected_history,
        allow_withdrawn=False,
    )
    if post_reserved is None:
        return False
    post_status, post_task, post_request = post_reserved
    now_post = current_time()
    try:
        reconciliation = _classify_approval_leases(
            snapshots, records, history_uncertain, task_id, post_request, fingerprint, public_key, manifest, current_time,
        )
    except Exception:
        return False
    if (
        reconciliation.owned
        or reconciliation.owned_errors
        or reconciliation.unowned_errors
        or reconciliation.history_uncertain
    ):
        return False
    lease_exp = _parse_aware_timestamp(lease.get("expires_at"))
    if lease_exp is None or lease_exp <= now_post:
        return False
    pre_write_errors = request_errors(post_status, post_task, post_request, now=now_post)
    pre_write_errors.extend(_exact_binding_errors(post_request, registry, manifest))
    pre_write_errors.extend(_build_run_binding_errors(post_request, registry))
    nonce_errors, _ = _nonce_reuse_errors(
        post_status, task_id, fingerprint, _safe_digest(post_request.get("nonce")),
        archive_dir=archive_dir, config=config,
    )
    pre_write_errors.extend(nonce_errors)
    pre_write_errors.extend(issuance_errors(
        status=post_status, registry=registry, manifest=manifest, manifest_errors=input_errors,
        task_id=task_id, target_environment=str(post_request.get("target_environment") or ""),
        release_sha=str(post_request.get("candidate_sha") or ""), archive_dir=archive_dir, root=root,
    ))
    if pre_write_errors:
        if refusal_errors is not None:
            refusal_errors.extend(pre_write_errors)
        return False

    # Final stability confirmation after the post-sync archive/eligibility reads.
    try:
        _, final_records, final_uncertain = _reconciled_durable_records(
            state_store, task_id, post_task, pending_lease_id=pending_lease_id,
        )
    except Exception:
        return False
    if final_uncertain != history_uncertain or not json_values_equal(
        {item["lease_id"]: item for item, _ in final_records},
        {item["lease_id"]: item for item, _ in records},
    ):
        return False
    final_archive_nonce_errors, _ = _nonce_reuse_errors(
        {}, task_id, fingerprint, _safe_digest(post_request.get("nonce")),
        archive_dir=archive_dir, config=config,
    )
    if final_archive_nonce_errors:
        if refusal_errors is not None:
            refusal_errors.extend(final_archive_nonce_errors)
        return False
    final_registry, final_manifest, final_input_errors = _read_release_inputs(
        root, str(post_request.get("candidate_sha") or ""),
    )
    final_reserved = _status_still_reserved(
        config, task_id=task_id, fingerprint=fingerprint,
        expected_state="issuing", expected_issuance=checkpoint,
        expected_request=expected_request, expected_history=expected_history,
        allow_withdrawn=False,
    )
    if final_reserved is None:
        return False
    final_status, final_task, final_request = final_reserved
    if not (
        json_values_equal(final_registry, registry)
        and json_values_equal(final_manifest, manifest)
        and final_input_errors == input_errors
    ):
        if refusal_errors is not None and final_input_errors:
            refusal_errors.extend(final_input_errors)
        return False
    final_now = current_time()
    if lease_exp <= final_now:
        return False
    final_errors = request_errors(final_status, final_task, final_request, now=final_now)
    final_nonce_errors, _ = _nonce_reuse_errors(
        final_status, task_id, fingerprint, _safe_digest(final_request.get("nonce")),
        archive_dir=None, config=config,
    )
    final_errors.extend(final_nonce_errors)
    final_archived_dep_states: dict[str, Any] = {}
    final_errors.extend(issuance_errors(
        status=final_status, registry=final_registry, manifest=final_manifest,
        manifest_errors=final_input_errors, task_id=task_id,
        target_environment=str(final_request.get("target_environment") or ""),
        release_sha=str(final_request.get("candidate_sha") or ""),
        archive_dir=archive_dir, root=root, archived_states=final_archived_dep_states,
    ))
    if final_errors:
        if refusal_errors is not None:
            refusal_errors.extend(final_errors)
        return False

    # Post-last-external-read confirmation with ZERO archive I/O.
    try:
        if state_store.get(pending_lease_id) is not None:
            return False
        if not all(
            json_values_equal(state_store.get(item["lease_id"]), item)
            for item, _ in records
        ):
            return False
    except Exception:
        return False
    confirmed_registry, confirmed_manifest, confirmed_input_errors = _read_release_inputs(
        root, str(final_request.get("candidate_sha") or ""),
    )
    confirmed_reserved = _status_still_reserved(
        config, task_id=task_id, fingerprint=fingerprint,
        expected_state="issuing", expected_issuance=checkpoint,
        expected_request=expected_request, expected_history=expected_history,
        allow_withdrawn=False,
    )
    if confirmed_reserved is None:
        return False
    confirmed_status, confirmed_task, confirmed_request = confirmed_reserved
    if not (
        json_values_equal(confirmed_registry, registry)
        and json_values_equal(confirmed_manifest, manifest)
        and confirmed_input_errors == input_errors
        and json_values_equal(confirmed_task.get("depends_on"), post_task.get("depends_on"))
    ):
        if refusal_errors is not None and confirmed_input_errors:
            refusal_errors.extend(confirmed_input_errors)
        return False
    confirmed_now = current_time()
    if lease_exp <= confirmed_now:
        return False
    confirmed_errors = request_errors(confirmed_status, confirmed_task, confirmed_request, now=confirmed_now)
    confirmed_nonce_errors, _ = _nonce_reuse_errors(
        confirmed_status, task_id, fingerprint, _safe_digest(confirmed_request.get("nonce")),
        archive_dir=None, config=config,
    )
    confirmed_errors.extend(confirmed_nonce_errors)
    confirmed_errors.extend(issuance_errors(
        status=confirmed_status, registry=confirmed_registry, manifest=confirmed_manifest,
        manifest_errors=confirmed_input_errors, task_id=task_id,
        target_environment=str(confirmed_request.get("target_environment") or ""),
        release_sha=str(confirmed_request.get("candidate_sha") or ""),
        archive_dir=None, root=root, archived_states=final_archived_dep_states,
    ))
    if confirmed_errors:
        if refusal_errors is not None:
            refusal_errors.extend(confirmed_errors)
        return False

    if unwritten_lease_ids is not None:
        unwritten_lease_ids.clear()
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
        "workflow": RUNTIME_RELEASE_WORKFLOW_PATH,
        "dispatch_ref": settings.get("dispatch_ref", DEFAULT_DISPATCH_REF),
        "dispatch_ref_sha": receipt.get("dispatch_ref_sha"),
        "updated_at": updated_at.replace(microsecond=0).isoformat(),
        "receipt": receipt,
    }
    digest = _request_snapshot_digest(request)
    if digest is not None:
        record["request_digest"] = digest
    return record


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
    expected_history: list[Any] | None = None,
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
    if commit_status(config, status):
        return True
    # The Supervisor commit writes the revision-checked snapshot before it runs
    # the status sync, and reports False when only that sync fails. The record
    # is then already canonical, so a False here proves nothing by itself; only
    # the exact record being absent from disk means this write did not land.
    landed = _task_index(load_status(config), target_id, config=config)
    return isinstance(landed, dict) and json_values_equal(landed.get(ISSUANCE_FIELD), record)


def _read_release_inputs(root: Path, candidate_sha: str) -> tuple[Any, dict[str, Any] | None, list[str]]:
    registry_path = root / "docs/evidence/gates/RELEASE_GATE_REGISTRY.json"
    manifest_path = root / "docs/evidence/gates/RELEASE_MANIFEST.json"
    errors: list[str] = []
    try:
        registry = json.loads(registry_path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        registry = None
        errors.append("release gate registry is unavailable")
    try:
        manifest, manifest_errors = load_manifest(manifest_path, expected_candidate_sha=candidate_sha)
    except (UnicodeDecodeError, UnicodeEncodeError):
        # A JSON escape can decode successfully yet have no canonical UTF-8
        # bytes for the native digest. Both failures mean no release binding.
        manifest, manifest_errors = None, [_MANIFEST_UNAVAILABLE]
    errors.extend(manifest_errors)
    # The loader also returns a parsed object on schema/binding failure. Such
    # an object is diagnostic input, not evidence authorizing destructive CAS.
    return registry, manifest if not manifest_errors else None, errors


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
        allow_withdrawn and expected_state == "issuing" and isinstance(expected_request, dict)
        and isinstance(request, dict) and request.get("status") != "approved"
    ):
        # Withdrawal of this exact approval permits only its existing refusal
        # and cleanup path. All other request fields, receipt and history stay
        # pinned. An issued receipt never gets this exception for dispatch.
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
    _LeaseReconciliation | None,
    bool,
] | None:
    """Revalidate exact authorization, release inputs and history after slow I/O."""
    before = _status_still_reserved(
        config,
        task_id=task_id,
        fingerprint=fingerprint,
        expected_state=expected_state,
        expected_issuance=expected_issuance,
        expected_request=expected_request,
        expected_history=expected_history,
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
        expected_history=expected_history,
    )
    if latest is None:
        return None
    status, task, request = latest
    # Archive enumeration is external I/O, just like the ref/store reads.
    # Scan it before obtaining the final live authorization, manifest and
    # originals. The SAME nonce rule checks the latest board/archive below;
    # the final stability check refuses changes during that last external read.
    archive_nonce_errors, archive_nonce_rejected = _nonce_reuse_errors(
        {}, task_id, fingerprint, _safe_digest(request.get("nonce")),
        archive_dir=archive_dir, config=config,
    )
    # Release inputs can change independently of canonical task status. A rejected
    # receipt CAS may coincide with a gate or build update while the request
    # fingerprint and reservation remain unchanged. Never reuse invocation-time
    # registry/manifest snapshots for retry or post-sync admission.
    # The final durable read is also slow external I/O. Authorization and the
    # exact issued receipt must be reloaded AFTER it, not before it.
    durable_errors = (
        _undispatchable_lease_errors(state_store, durable_record, current_time)
        if state_store is not None and durable_record is not None else []
    )
    # A competing writer may add history without replacing the current receipt.
    # Reconcile the latest history using the SAME native verifier as the initial
    # pass, not just nonce shape checks. This also detects competing durable rows
    # before the first signing operation (durable_record is then None).
    latest = _status_still_reserved(
        config, task_id=task_id, fingerprint=fingerprint, expected_state=expected_state,
        expected_issuance=expected_issuance, expected_request=expected_request,
        expected_history=expected_history,
    )
    if latest is None:
        return None
    _, reconciled_task, request = latest
    reconciled_history = deepcopy(reconciled_task.get(ISSUANCE_HISTORY_FIELD, []))
    reconciled_ids: list[str] = []
    reconciliation_errors: list[str] = []
    reconciliation = None
    history_uncertain = False
    if state_store is not None:
        try:
            snapshots, records, history_uncertain = _reconciled_durable_records(state_store, task_id, reconciled_task)
            reconciled_ids = [value for row in snapshots for value in _claimed_lease_ids(row)]
        except Exception:
            reconciliation_errors.append(_LEASE_LOOKUP_FAILED)
    if initial_admission:
        # Key resolution is external I/O too. Keep it after the two-read
        # observation and before refreshing release inputs and authorization.
        public_key = _resolve_public_key(public_key_loader, settings)
    if state_store is not None and not reconciliation_errors:
        originals = [row for row, _ in records if isinstance(row.get("lease"), dict)
                     and _record_envelope_matches(row, row["lease"])
                     and _has_exact_lease_ownership(row["lease"], task_id, request)]
        if originals and (expected_issuance is None or expected_request is None or not _checkpoint_owned_records(
            config, task_id=task_id, fingerprint=fingerprint, records=originals,
            expected_issuance=expected_issuance, expected_request=expected_request,
            expected_history=expected_history, commit_status=commit_status,
        )):
            return None
    # Registry decisions, manifests and build bindings can change during ANY
    # durable read or checkpoint above. Obtain them afterwards and reload authorization.
    registry, manifest, input_errors = _read_release_inputs(
        root, str(request.get("candidate_sha") or "")
    )
    # Bind authorization to a fresh status snapshot after all external reads.
    latest = _status_still_reserved(
        config,
        task_id=task_id,
        fingerprint=fingerprint,
        expected_state=expected_state,
        expected_issuance=expected_issuance,
        expected_request=expected_request,
        expected_history=expected_history,
    )
    if latest is None:
        return None
    status, task, request = latest
    now = current_time()
    if state_store is not None and not reconciliation_errors:
        # Judge EVERY reconciled record against the manifest read AFTER the
        # durable I/O, just like initial admission. No first-record exception.
        try:
            reconciliation = _classify_approval_leases(
                snapshots, records, history_uncertain, task_id, request, fingerprint, public_key, manifest, current_time,
            )
            reconciliation_errors.extend(reconciliation.owned_errors)
            reconciliation_errors.extend(reconciliation.unowned_errors)
            if reconciliation.owned and public_key is None:
                reconciliation_errors.append(_VERIFICATION_MATERIAL_UNAVAILABLE)
            if durable_record is None:
                if reconciliation.owned and not initial_admission:
                    reconciliation_errors.append(_CURRENT_LEASE_CONFLICT)
            elif not any(
                json_values_equal(row, durable_record) for row in reconciliation.owned
            ) and durable_record["lease_id"] not in reconciliation.confirmed_current_ids:
                reconciliation_errors.append(_HISTORICAL_RECORD_CORRUPTED)
        except Exception:
            reconciliation_errors.append(_LEASE_LOOKUP_FAILED)
    req_errors = request_errors(status, task, request, now=now)
    errors = list(req_errors)
    errors.extend(input_errors)
    errors.extend(_exact_binding_errors(request, registry, manifest))
    errors.extend(_build_run_binding_errors(request, registry))
    precondition_failed = bool(errors) or (ref_sha is not None and bool(ref_errors))
    errors.extend(ref_errors)
    errors.extend(durable_errors)
    board_nonce_errors, board_nonce_rejected = _nonce_reuse_errors(
        status, task_id, fingerprint, _safe_digest(request.get("nonce")),
        archive_dir=None, config=config,
    )
    nonce_errors = [*archive_nonce_errors, *board_nonce_errors]
    nonce_rejected = archive_nonce_rejected or board_nonce_rejected
    errors.extend(nonce_errors)
    uncertain_eligibility: list[str] = []
    eligibility_errors = issuance_errors(
        status=status,
        registry=registry,
        manifest=manifest,
        manifest_errors=input_errors,
        task_id=task_id,
        target_environment=str(request.get("target_environment") or ""),
        release_sha=str(request.get("candidate_sha") or ""),
        archive_dir=archive_dir,
        root=root,
        uncertain_errors=uncertain_eligibility,
    )
    # Native dependency checks can themselves read an archived prerequisite.
    # Confirm that their last external read did not invalidate the evidence
    # used above. A changing observation is not permission to dispatch, clean
    # up, or rebase an original. Leave the pinned receipt for the next cycle.
    originals_changed = False
    if reconciliation is not None:
        try:
            _, final_records, final_uncertain = _reconciled_durable_records(state_store, task_id, task)
            # Compare the settled originals, not the raw listing/direct-read
            # multiset or receipts enriched by our checkpoint. A native
            # transition between those first two reads is already reconciled;
            # an initial contradiction must remain a refusal, never a retry
            # that could adopt the competing row as next cycle's original.
            originals_changed = not (
                json_values_equal(
                    {row["lease_id"]: row for row, _ in final_records},
                    {row["lease_id"]: row for row, _ in records},
                )
                and final_uncertain == history_uncertain
            )
        except Exception:
            originals_changed = True
        if originals_changed and not history_uncertain:
            errors.append(_HISTORICAL_RECORD_CORRUPTED)
    final_archive_nonce_errors, final_archive_nonce_rejected = _nonce_reuse_errors(
        {}, task_id, fingerprint, _safe_digest(request.get("nonce")),
        archive_dir=archive_dir, config=config,
    )
    final_registry, final_manifest, final_input_errors = _read_release_inputs(root, str(request.get("candidate_sha") or ""))
    final_reserved = _status_still_reserved(
        config, task_id=task_id, fingerprint=fingerprint, expected_state=expected_state,
        expected_issuance=expected_issuance, expected_request=expected_request,
        expected_history=expected_history,
    )
    if final_reserved is None:
        return None
    final_status, final_task, final_request = final_reserved
    final_archived_dep_states: dict[str, Any] = {}
    final_uncertain_eligibility: list[str] = []
    final_eligibility_errors = issuance_errors(
        status=final_status,
        registry=final_registry,
        manifest=final_manifest,
        manifest_errors=final_input_errors,
        task_id=task_id,
        target_environment=str(final_request.get("target_environment") or ""),
        release_sha=str(final_request.get("candidate_sha") or ""),
        archive_dir=archive_dir,
        root=root,
        uncertain_errors=final_uncertain_eligibility,
        archived_states=final_archived_dep_states,
    )
    # Post-last-external-read confirmation with ZERO archive I/O.
    if state_store is not None and reconciliation is not None and not originals_changed:
        try:
            if not all(
                json_values_equal(state_store.get(row["lease_id"]), row)
                for row, _ in records
            ):
                originals_changed = True
        except Exception:
            originals_changed = True
        if originals_changed and not history_uncertain and _HISTORICAL_RECORD_CORRUPTED not in errors:
            errors.append(_HISTORICAL_RECORD_CORRUPTED)
    confirmed_registry, confirmed_manifest, confirmed_input_errors = _read_release_inputs(
        root, str(final_request.get("candidate_sha") or ""),
    )
    confirmed_reserved = _status_still_reserved(
        config, task_id=task_id, fingerprint=fingerprint, expected_state=expected_state,
        expected_issuance=expected_issuance, expected_request=expected_request,
        expected_history=expected_history,
    )
    if confirmed_reserved is None:
        return None
    confirmed_status, confirmed_task, confirmed_request = confirmed_reserved
    confirmed_now = current_time()
    confirmed_req_errors = request_errors(confirmed_status, confirmed_task, confirmed_request, now=confirmed_now)
    confirmed_board_nonce_errors, confirmed_board_nonce_rejected = _nonce_reuse_errors(
        confirmed_status, task_id, fingerprint, _safe_digest(confirmed_request.get("nonce")),
        archive_dir=None, config=config,
    )
    confirmed_uncertain_eligibility: list[str] = []
    confirmed_eligibility_errors = issuance_errors(
        status=confirmed_status,
        registry=confirmed_registry,
        manifest=confirmed_manifest,
        manifest_errors=confirmed_input_errors,
        task_id=task_id,
        target_environment=str(confirmed_request.get("target_environment") or ""),
        release_sha=str(confirmed_request.get("candidate_sha") or ""),
        archive_dir=None,
        root=root,
        uncertain_errors=confirmed_uncertain_eligibility,
        archived_states=final_archived_dep_states,
    )
    other_evidence_changed = not (
        json_values_equal(final_registry, registry)
        and json_values_equal(confirmed_registry, registry)
        and json_values_equal(final_manifest, manifest)
        and json_values_equal(confirmed_manifest, manifest)
        and final_input_errors == input_errors
        and confirmed_input_errors == input_errors
        and confirmed_req_errors == req_errors
        and confirmed_board_nonce_errors == board_nonce_errors
        and confirmed_board_nonce_rejected == board_nonce_rejected
        and json_values_equal(final_task.get("depends_on"), task.get("depends_on"))
        and json_values_equal(confirmed_task.get("depends_on"), task.get("depends_on"))
        and final_eligibility_errors == eligibility_errors
        and final_uncertain_eligibility == uncertain_eligibility
        and confirmed_eligibility_errors == eligibility_errors
        and confirmed_uncertain_eligibility == uncertain_eligibility
    )
    archive_nonce_changed = not (
        final_archive_nonce_errors == archive_nonce_errors
        and final_archive_nonce_rejected == archive_nonce_rejected
    )
    evidence_changed = other_evidence_changed or archive_nonce_changed
    if evidence_changed:
        # Before any lease is minted for a fresh approval, retain the explicit
        # pre-issuance refusal and any unrelated board updates instead of
        # leaving an ambiguous empty issuing reservation behind.
        if expected_state == "issuing" and not is_issuing_recovery and durable_record is None:
            merged_errors = [
                *errors,
                *final_archive_nonce_errors,
                *confirmed_req_errors,
                *confirmed_input_errors,
                *confirmed_board_nonce_errors,
                *confirmed_eligibility_errors,
            ]
            if not merged_errors:
                merged_errors.append(_HISTORICAL_RECORD_CORRUPTED)
            return (
                confirmed_status, confirmed_task, confirmed_request, ref_sha, merged_errors,
                confirmed_registry, confirmed_manifest, [], reconciled_ids, reconciliation, False,
            )
        if (
            expected_state == "issued"
            and not other_evidence_changed
            and final_archive_nonce_errors
            and not final_archive_nonce_rejected
        ):
            return (
                confirmed_status, confirmed_task, confirmed_request, ref_sha,
                [*errors, *final_archive_nonce_errors],
                confirmed_registry, confirmed_manifest, [], reconciled_ids, reconciliation, False,
            )
        return None
    status, task, request = confirmed_status, confirmed_task, confirmed_request
    errors.extend(eligibility_errors)
    precondition_failed = precondition_failed or (
        not nonce_errors and len(eligibility_errors) > len(uncertain_eligibility)
    )
    if not json_values_equal(task.get(ISSUANCE_HISTORY_FIELD, []), reconciled_history):
        history_uncertain = True
        reconciliation_errors.append(_HISTORICAL_RECORD_CORRUPTED)
    precondition_failed = precondition_failed or (nonce_rejected and not history_uncertain)
    if not initial_admission or reconciliation is None:
        errors.extend(reconciliation_errors)
    # Native verification failures belong to reconciliation, never to the
    # admission preconditions. A late unverifiable twin cannot retire the good
    # lease; confirmed duplicates use the exact same per-record CAS as initially.
    cleanup_records = reconciliation.cleanup_candidates(
        precondition_failed=precondition_failed, is_issuing_recovery=is_issuing_recovery,
        expected_record=durable_record,
    ) if (
        reconciliation is not None and not durable_errors and not originals_changed
        and not uncertain_eligibility and not (nonce_errors and not nonce_rejected)
    ) else []
    return status, task, request, ref_sha, errors, registry, manifest, cleanup_records, reconciled_ids, reconciliation, precondition_failed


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
) -> bool:
    schema = (config.get("schema", {}) or {}) if isinstance(config, dict) else {}
    task_id_field = schema.get("task_id_field", "id")
    task_id = str(task.get(task_id_field, task.get("id")) or "").strip()
    if expected_issuance is not None:
        reserved = _status_still_reserved(
            config, task_id=task_id, fingerprint=fingerprint,
            expected_issuance=expected_issuance, expected_request=expected_request,
            expected_history=expected_history, allow_withdrawn=allow_withdrawn,
        )
        if reserved is None:
            return False
        status, task, request = reserved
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
            if prev_lease_id in excluded_unwritten:
                prev_lease_id = None
            lease_id = lease_id or prev_lease_id
            previous_ids = previous_receipt.get("related_lease_ids", [])
            if isinstance(previous_ids, list):
                lease_ids = [
                    *(lease_ids or []),
                    *[value for value in previous_ids if value not in excluded_unwritten],
                ]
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
    if not _receipt_is_replaceable(task, fingerprint):
        # The refusal has nowhere to be stored without destroying the evidence
        # it is about. Leave the board alone and make the reason visible once.
        reported = (str(config_path(config, "status_file")), task_id, fingerprint)
        if reported not in _REPORTED_KEPT_EVIDENCE:
            _REPORTED_KEPT_EVIDENCE.add(reported)
            _write_activity(config, "release_lease_issue_blocked", task_id=task_id, record=record)
        return False
    if not _commit_result(
        config, status, task, record, commit_status=commit_status,
        expected_issuance=expected_issuance, expected_request=request if expected_issuance is not None else expected_request,
        expected_history=expected_history,
    ):
        # A refusal is safety evidence too. A revision-only race must not leave
        # an empty issuing receipt that can recover A' next cycle. Retry once
        # on a fresh revision, ONLY while the exact reservation/request/history
        # still belong to us; retain all unrelated competing board updates.
        if expected_issuance is None:
            return False
        reserved = _status_still_reserved(
            config, task_id=task_id, fingerprint=fingerprint,
            expected_issuance=expected_issuance, expected_request=expected_request,
            expected_history=expected_history, allow_withdrawn=allow_withdrawn,
        )
        if reserved is None:
            return False
        status, task, request = reserved
        if not _commit_result(
            config, status, task, record, commit_status=commit_status,
            expected_issuance=expected_issuance, expected_request=request,
            expected_history=expected_history,
        ):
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
    if not json_values_equal(lease.get(LINEAGE_RECOVERY_FIELD), request.get(LINEAGE_RECOVERY_FIELD)):
        return False
    return True


def _history_receipts(
    task: dict[str, Any],
) -> tuple[dict[str, list[dict[str, Any]]], list[dict[str, Any]], bool]:
    """Collect lookup pointers and approvals whose write outcome needs evidence.

    A null id is not a no-write receipt. Recognize proof of a pre-sign refusal,
    not an ever-growing list of unknown error strings: dev sanitized a lost CAS
    acknowledgement to the same generic diagnostic as request validation.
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
            # Preserve each confirmed original's own native receipt. Genuine
            # other-approval pointers require a read but inherit no attribution;
            # new-writer terminal records must never downgrade their own lease
            # to a bare lookup pointer by dropping owned_lease_receipts.
            if related_id in originals:
                pointer = dict(entry, receipt=originals[related_id])
            elif "request_digest" in entry and entry.get("state") != "issuing":
                pointer = {
                    "receipt": {"lease_id": related_id},
                    "_disallow_owner_fingerprint": entry["request_fingerprint"],
                }
            else:
                pointer = {"receipt": {"lease_id": related_id}}
            by_lease_id.setdefault(related_id, []).append(pointer)
        if isinstance(lease_id, str):
            by_lease_id.setdefault(lease_id, []).append(entry)
            if lease_id in originals:
                by_lease_id[lease_id].append(dict(entry, receipt=originals[lease_id]))
        # Full native receipts already bind a known lease, as do lookup-only
        # pointers unless the writer explicitly retained an uncertain outcome.
        if lease_id is not None and not receipt.get("lease_state_uncertain"):
            continue
        # Judge persisted generation/stage evidence BEFORE sanitizing output.
        # Pre-approval-binding writers had no recovery path and retained their
        # exact CAS failure, including the generation with inner dispatch_ref;
        # their other complete refusals precede issuance. Later dev
        # collapsed a lost write acknowledgement to 'lease validation failed'
        # with a resolved ref, which is NOT evidence of a no-write outcome.
        errors = receipt.get("errors", [])
        raw_writer = not any(k in receipt for k in (*_APPROVAL_FIELDS, LINEAGE_RECOVERY_FIELD))
        not_attempted = entry.get("state") == "blocked" and not receipt.get("lease_state_uncertain") and (
            receipt.get("issuance_not_attempted") is True
            or receipt.get("reservation_not_attempted") is True
            or entry.get("approval_nonce_digest", "missing") is None
            or errors == ["Secret Manager signing key is unavailable"]
            or (raw_writer and errors and "lease issuance or durable GCS CAS failed" not in errors)
            or (
                "dispatch_ref_sha" in entry and entry["dispatch_ref_sha"] is None
                and "dispatch_ref" in receipt and "dispatch_ref_sha" not in receipt
                and errors and all(error in {
                    "lease validation failed", "manifest_run_id format is invalid",
                    "release_lease_request.lineage_recovery is invalid",
                    "release request or lease expired",
                    "release approval nonce is unavailable or already used",
                    "release approval nonce was used by an archived issuance",
                    "release archive contains an unreadable task snapshot",
                } for error in errors)
            )
            or (
                not raw_writer
                and errors == ["existing unconsumed lease in state store could not be reconciled"]
                and not receipt.get("related_lease_ids")
                and not receipt.get("owned_lease_receipts")
                and isinstance(entry.get("dispatch_ref_sha"), str)
                and SHA_PATTERN.fullmatch(entry["dispatch_ref_sha"]) is not None
                and receipt.get("dispatch_ref_sha") == entry["dispatch_ref_sha"]
                and isinstance(entry.get("dispatch_ref"), str)
                and receipt.get("dispatch_ref") == entry["dispatch_ref"]
            )
        )
        if not not_attempted:
            unresolved.append(entry)
    return by_lease_id, unresolved, malformed


def _claimed_lease_ids(record: dict[str, Any]) -> list[str]:
    """Return the lease ids a durable record names: its own key, then its payload's."""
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


def _undispatchable_lease_errors(
    state_store: LeaseStateStore, record: dict[str, Any], current_time: Callable[[], datetime]
) -> list[str]:
    """Read the durable record once more and say why its lease may no longer be sent."""
    try:
        latest = state_store.get(record["lease_id"])
    except Exception:
        return [_LEASE_LOOKUP_FAILED]
    if json_values_equal(latest, record):
        return []
    used = (
        latest is not None
        and _is_same_or_transitioned(record, latest)
        and _terminal_transition_is_consistent(latest, latest["lease"], current_time())
    )
    return [_CURRENT_LEASE_CONFLICT, _CURRENT_LEASE_USED if used else _HISTORICAL_RECORD_CORRUPTED]


def _reconciled_durable_records(
    state_store: LeaseStateStore,
    task_id: str,
    task: dict[str, Any],
    *,
    pending_lease_id: str | None = None,
) -> tuple[list[dict[str, Any]], list[tuple[dict[str, Any], list[dict[str, Any]]]], bool]:
    """Read every durable lease of the task twice and keep what both reads support.

    Returns every snapshot seen, the reconciled records with the receipts that
    name them, and whether any evidence is contradictory or missing. One lease
    id is one lease, this approval's own included: the listing and the later
    direct read may straddle a native transition, and anything else that differs
    is a conflict. A contradictory record refuses, but it is evidence of nothing:
    it is never counted as an active lease and never justifies a revocation.
    """
    listed_records = state_store.find_leases_for_task(task_id)
    history_receipts, unresolved, uncertain = _history_receipts(task)
    claimed_ids = [_claimed_lease_ids(record) for record in listed_records]
    claims = Counter(lease_id for ids in claimed_ids for lease_id in set(ids))
    if pending_lease_id is not None and any(pending_lease_id in ids for ids in claimed_ids):
        uncertain = True
    listed: dict[str, list[dict[str, Any]]] = {lease_id: [] for lease_id in history_receipts}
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
    if pending_lease_id is not None and LEASE_ID_PATTERN.fullmatch(pending_lease_id):
        if state_store.get(pending_lease_id) is not None:
            uncertain = True
    for record, ids in zip(listed_records, claimed_ids, strict=True):
        known_id = next((lease_id for lease_id in ids if lease_id in history_receipts), None)
        if known_id is None and len(ids) == 2 and ids[0] == ids[1] and claims[ids[0]] == 1:
            known_id = ids[0]
        if known_id is None:
            uncertain = True
        else:
            listed.setdefault(known_id, []).append(record)

    snapshots = list(listed_records)
    reconciled: list[tuple[dict[str, Any], list[dict[str, Any]]]] = []
    for lease_id, rows in listed.items():
        latest = state_store.get(lease_id) if LEASE_ID_PATTERN.fullmatch(lease_id) else None
        if latest is not None:
            snapshots.append(latest)
        if latest is None or len(rows) > 1 or not all(_is_same_or_transitioned(row, latest) for row in rows):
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
            uncertain = True
        for receipts, pointer in matches:
            # Lifecycle/signature/schema validation remains in the single native
            # classification below, just as for an explicitly named original.
            receipts.append(pointer)
    return snapshots, reconciled, uncertain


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

    def _disagrees(field: str, actual: Any) -> bool:
        # Native lookup pointers carry explicit null lease placeholders. Legacy
        # receipts may omit a field, but an explicit malformed value is damage,
        # not permission to skip its identity/digest check.
        sources = (history_entry,) if native_pointer else (receipt, history_entry)
        return any(field in source and not json_values_equal(source[field], actual) for source in sources)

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
    return all(error.startswith("lease expired at ") for error in window_errors)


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
    if record.get("state") not in LEASE_STATES:
        return _UNKNOWN_LEASE_STATE, False
    stored_lease = record.get("lease")
    if not isinstance(stored_lease, dict):
        return _HISTORICAL_RECORD_CORRUPTED, False
    if public_key is None:
        return _VERIFICATION_MATERIAL_UNAVAILABLE, False
    try:
        if signature_errors(stored_lease, public_key=public_key):
            return _HISTORICAL_SIGNATURE_UNVERIFIABLE, False
    except UnicodeEncodeError:
        # Text with no UTF-8 encoding has no signed bytes to verify.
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
        return current_conflict, False
    if _has_transition_data(record):
        return _HISTORICAL_RECORD_CORRUPTED, False
    try:
        # Reuse canonical validity-window rules so skew and max-TTL bounds match verify_lease.
        window_errors = _validity_window_errors(stored_lease, now.astimezone(UTC))
    except OverflowError:
        return _HISTORICAL_TIMESTAMPS_UNCERTAIN, False
    if not window_errors:
        return current_conflict or _OTHER_APPROVAL_ACTIVE, True
    if len(window_errors) == 1 and window_errors[0].startswith("lease expired at "):
        return current_conflict, False
    if any(
        "must be an rfc3339 timestamp with a timezone" in err.lower()
        or "lease.expires_at must be after lease.issued_at" in err.lower()
        for err in window_errors
    ):
        return _HISTORICAL_TIMESTAMPS_UNCERTAIN, False
    return _HISTORICAL_VALIDITY_WINDOW_INVALID, False


def _current_lease_errors(
    record: dict[str, Any],
    *,
    public_key: Any,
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
            now=now,
        )
    except UnicodeEncodeError:
        return ["lease signature does not verify against the configured public key"]
    except OverflowError:
        return ["lease timestamps are outside the comparable range"]
    if not isinstance(manifest, dict):
        verify_errs.append(_MANIFEST_UNAVAILABLE)
    elif not verify_errs and lease.get("release_id") != manifest.get("release_id"):
        verify_errs.append("durable lease release_id does not match manifest")
    return verify_errs


@dataclass
class _LeaseReconciliation:
    """Evidence from the existing two-read reconciliation and native verifier."""

    snapshots: list[dict[str, Any]]
    history_uncertain: bool
    owned: list[dict[str, Any]] = dataclass_field(default_factory=list)
    verified: list[dict[str, Any]] = dataclass_field(default_factory=list)
    owned_errors: list[str] = dataclass_field(default_factory=list)
    unowned_errors: list[str] = dataclass_field(default_factory=list)
    active_unowned_count: int = 0
    confirmed_current_ids: list[str] = dataclass_field(default_factory=list)
    public_key: Any = None
    release_binding_available: bool = False

    def cleanup_candidates(
        self, *, precondition_failed: bool, is_issuing_recovery: bool,
        expected_record: dict[str, Any] | None = None,
    ) -> list[dict[str, Any]]:
        """The existing cleanup policy, pinned to the original full observation."""
        if self.public_key is None or not self.release_binding_available or (
            expected_record is not None
            and not any(json_values_equal(row, expected_record) for row in self.owned)
        ):
            # A later listing must never replace A with A' as the CAS baseline,
            # even if the direct read just before listing still returned A.
            return []
        # One exact owned lease's native failure concerns that lease alone.
        # A bad twin among several never condemns the verified original.
        if len(self.owned) == 1 and (
            precondition_failed or (self.owned_errors and (is_issuing_recovery or not self.unowned_errors))
        ):
            return self.owned
        if len(self.verified) > 1 and (is_issuing_recovery or not self.unowned_errors):
            return self.verified
        if is_issuing_recovery and self.verified and self.active_unowned_count:
            return self.verified
        return []


def _classify_approval_leases(
    snapshots: list[dict[str, Any]], records: list[tuple[dict[str, Any], list[dict[str, Any]]]],
    uncertain: bool, task_id: str, request: dict[str, Any], fingerprint: str, public_key: Any,
    manifest: dict[str, Any] | None, current_time: Callable[[], datetime],
) -> _LeaseReconciliation:
    """Classify the same evidence at initial, pre-sign and final admission boundaries."""
    result = _LeaseReconciliation(
        snapshots, uncertain, public_key=public_key,
        # _read_release_inputs yields an object ONLY after complete native
        # validation for the candidate. A valid new manifest digest is a known
        # admission change, unlike missing or unverifiable release evidence.
        release_binding_available=isinstance(manifest, dict),
    )
    if any(row.get("state") not in LEASE_STATES for row in snapshots):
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
                )
                result.owned_errors.extend(errors)
                if not errors:
                    result.verified.append(record)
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
        if conflict is not None:
            result.unowned_errors.append(conflict)
    if uncertain:
        result.unowned_errors.append(_HISTORICAL_RECORD_CORRUPTED)
    if result.owned_errors or len(result.verified) > 1:
        result.owned_errors.insert(0, _CURRENT_LEASE_CONFLICT)
    return result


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
        known_lease_ids: list[str] = []
        lease_public_key = None
        previous = task.get(ISSUANCE_FIELD)
        is_issuing_recovery = (
            isinstance(previous, dict)
            and previous.get("request_fingerprint") == fingerprint
            and previous.get("state") == "issuing"
        )
        if isinstance(previous, dict) and previous.get("request_fingerprint") == fingerprint:
            if previous.get("state") in _NO_RETRY_STATES:
                continue

        if _issuance_history(task) is None or not _receipt_is_replaceable(task, fingerprint):
            # Refuse before reserving: a new receipt would replace, or build on,
            # evidence that is already damaged.
            changed = _record_blocked(
                config, status, task, request, fingerprint, settings,
                [_HISTORICAL_RECORD_CORRUPTED], commit_status=commit_status,
                lease_state_uncertain=is_issuing_recovery,
            ) or changed
            continue

        if not is_issuing_recovery:
            errors = request_errors(status, task, request, now=timestamp)
            nonce_errors, _ = _nonce_reuse_errors(
                status, task_id, fingerprint, _safe_digest(request.get("nonce")), archive_dir=archive_dir, config=config
            )
            errors.extend(nonce_errors)
            if errors:
                changed = _record_blocked(
                    config, status, task, request, fingerprint, settings, errors, commit_status=commit_status,
                    reservation_not_attempted=True,
                ) or changed
                continue

        reserved_request = deepcopy(request)
        if not is_issuing_recovery:
            # Reserve the exact approval before any secret or GCS access. A later
            # CAS conflict means the request may have changed, so it cannot issue.
            reservation = _issuance_record(
                state="issuing",
                task_id=task_id,
                request=request,
                fingerprint=fingerprint,
                settings=settings,
                receipt=_receipt(None, errors=[], issued_at=timestamp),
                updated_at=timestamp,
            )
            if not _archive_replaced_issuance(task, reservation):
                continue
            task[ISSUANCE_FIELD] = deepcopy(reservation)
            reserved_history = deepcopy(task.get(ISSUANCE_HISTORY_FIELD, []))
            if not _commit_result(config, status, task, deepcopy(reservation), commit_status=commit_status):
                continue
            changed = True
            _write_activity(config, "release_lease_issuance_reserved", task_id=task_id, record=reservation)
        else:
            reservation = deepcopy(previous)
            reserved_history = deepcopy(task.get(ISSUANCE_HISTORY_FIELD, []))
        reservation_context = {
            "expected_issuance": reservation,
            "expected_request": reserved_request,
            "expected_history": reserved_history,
        }

        reserved = _status_still_reserved(config, task_id=task_id, fingerprint=fingerprint, **reservation_context)
        if reserved is None:
            continue
        status, task, request = reserved
        try:
            state_store = LeaseStateStore(settings["state_uri"], require_existing=True)
        except Exception:
            changed = _record_blocked(
                config, status, task, request, fingerprint, settings,
                [_LEASE_LOOKUP_FAILED], commit_status=commit_status,
                lease_state_uncertain=is_issuing_recovery,
                issuance_not_attempted=not is_issuing_recovery, **reservation_context,
            ) or changed
            continue
        # Initial, pre-sign, recovery and final admission use ONE read ordering
        # and precondition decision. Slow ref/store reads precede the latest
        # release inputs and board/archive dependency checks at every boundary.
        admission = _revalidate_reserved_admission(
            config, task_id=task_id, fingerprint=fingerprint, settings=settings,
            root=root, archive_dir=archive_dir, ref_resolver=ref_resolver,
            current_time=current_time, commit_status=commit_status,
            state_store=state_store, public_key_loader=public_key_loader,
            initial_admission=True, is_issuing_recovery=is_issuing_recovery,
            **reservation_context,
        )
        if admission is None:
            continue
        status, task, request, ref_sha, errors, registry, manifest, cleanup_records, known_lease_ids, reconciliation, _ = admission
        if reconciliation is None:
            changed = _record_blocked(
                config, status, task, request, fingerprint, settings, errors,
                commit_status=commit_status, dispatch_ref_sha=ref_sha,
                lease_state_uncertain=is_issuing_recovery,
                issuance_not_attempted=not is_issuing_recovery, **reservation_context,
            ) or changed
            continue
        public_key = reconciliation.public_key
        durable_records = reconciliation.snapshots
        owned_records = reconciliation.owned
        verified_owned = reconciliation.verified
        owned_errors = reconciliation.owned_errors
        unowned_conflicts = reconciliation.unowned_errors
        active_unowned_count = reconciliation.active_unowned_count
        confirmed_current_ids = reconciliation.confirmed_current_ids
        known_owned_records = list(owned_records)
        refusal_context = dict(reservation_context, owned_records=known_owned_records,
                               issuance_not_attempted=not is_issuing_recovery)
        if any(row.get("state") not in LEASE_STATES for row in durable_records):
            changed = _record_blocked(
                config, status, task, request, fingerprint, settings,
                errors + [_UNKNOWN_LEASE_STATE], lease_ids=known_lease_ids, commit_status=commit_status,
                lease_state_uncertain=is_issuing_recovery,
                issuance_not_attempted=not is_issuing_recovery,
                owned_records=known_owned_records, dispatch_ref_sha=ref_sha, **reservation_context,
            ) or changed
            continue

        recovery_uncertain = is_issuing_recovery and not owned_records and not confirmed_current_ids
        durable_record: dict[str, Any] | None = None
        if is_issuing_recovery:
            # P1: An existing issuing reservation with no provable exact durable lease
            # (including consumed/revoked/absent) must terminate non-dispatchably without
            # loading the key or re-signing.
            if not durable_records:
                changed = _record_blocked(
                    config,
                    status,
                    task,
                    request,
                    fingerprint,
                    settings,
                    [
                        "issuing reservation has no durable lease record in state store; re-signing is prohibited without a new approval request",
                        *unowned_conflicts,
                    ],
                    lease_state_uncertain=True,
                    commit_status=commit_status,
                    **reservation_context,
                    dispatch_ref_sha=ref_sha,
                ) or changed
                continue

            if not owned_records:
                if active_unowned_count == 1:
                    reason = "durable lease payload does not match current request parameters or exact approval identity"
                elif active_unowned_count > 1:
                    reason = "multiple conflicting unconsumed leases in durable state"
                else:
                    # Only lifecycle states reach here; unknown ones were refused above.
                    found_states = ", ".join(sorted({r["state"] for r in durable_records}))
                    reason = f"issuing reservation has no active issued lease in durable state (found states: {found_states}); re-signing is prohibited without a new approval request"
                changed = _record_blocked(
                    config, status, task, request, fingerprint, settings,
                    [reason, *unowned_conflicts],
                    lease_state_uncertain=recovery_uncertain,
                    lease_ids=known_lease_ids,
                    **refusal_context,
                    commit_status=commit_status,
                    dispatch_ref_sha=ref_sha,
                ) or changed
                continue

            if public_key is None:
                # Nothing could be verified, so nothing is known to conflict.
                changed = _record_blocked(
                    config,
                    status,
                    task,
                    request,
                    fingerprint,
                    settings,
                    [_VERIFICATION_MATERIAL_UNAVAILABLE, *unowned_conflicts],
                    **refusal_context,
                    lease_ids=known_lease_ids,
                    commit_status=commit_status,
                    dispatch_ref_sha=ref_sha,
                ) or changed
                continue

            if verified_owned and len(verified_owned) + active_unowned_count > 1:
                for owned_record in cleanup_records:
                    _revoke_unused_lease(state_store, owned_record, reason="multiple conflicting unconsumed leases in durable state")
                changed = _record_blocked(
                    config,
                    status,
                    task,
                    request,
                    fingerprint,
                    settings,
                    [*owned_errors, "multiple conflicting unconsumed leases in durable state", *unowned_conflicts],
                    **refusal_context,
                    lease_ids=known_lease_ids,
                    commit_status=commit_status,
                    dispatch_ref_sha=ref_sha,
                ) or changed
                continue

            # A lapsed request is not a conflict of the lease issued for it.
            precondition_errors = list(errors)
            req_exp_time = _parse_aware_timestamp(request.get("expires_at"))
            if req_exp_time is None or req_exp_time <= current_time():
                precondition_errors.append("release_lease_request has expired or has invalid expiry")
            if precondition_errors or owned_errors or unowned_conflicts:
                # Uncertainty about another record refuses dispatch, but it is
                # not a reason to revoke this approval's own verified lease.
                for owned_record in cleanup_records:
                    _revoke_unused_lease(state_store, owned_record, reason="orphan lease expired, failed verification, or preconditions failed")
                changed = _record_blocked(
                    config,
                    status,
                    task,
                    request,
                    fingerprint,
                    settings,
                    [*precondition_errors, *owned_errors, *unowned_conflicts],
                    **refusal_context,
                    lease_ids=known_lease_ids,
                    commit_status=commit_status,
                    dispatch_ref_sha=ref_sha,
                ) or changed
                continue

            durable_record = verified_owned[0]

        else:
            if errors:
                for cleanup_record in cleanup_records:
                    _revoke_unused_lease(state_store, cleanup_record, reason="existing lease preconditions failed on fresh issuance")
                changed = _record_blocked(
                    config,
                    status,
                    task,
                    request,
                    fingerprint,
                    settings,
                    errors + ([_MANIFEST_UNAVAILABLE] if owned_records and manifest is None else []),
                    lease_ids=known_lease_ids,
                    **refusal_context,
                    commit_status=commit_status,
                    dispatch_ref_sha=ref_sha,
                ) or changed
                continue

            if owned_records and public_key is None:
                owned_errors.append(_VERIFICATION_MATERIAL_UNAVAILABLE)
            if owned_errors or unowned_conflicts:
                for owned_record in cleanup_records:
                    _revoke_unused_lease(state_store, owned_record, reason="existing unconsumed lease failed reconciliation on fresh issuance")
                changed = _record_blocked(
                    config,
                    status,
                    task,
                    request,
                    fingerprint,
                    settings,
                    [*owned_errors, *unowned_conflicts],
                    **refusal_context,
                    lease_ids=known_lease_ids,
                    commit_status=commit_status,
                    dispatch_ref_sha=ref_sha,
                ) or changed
                continue
            if verified_owned:
                durable_record = verified_owned[0]

            if durable_record is None:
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
                        **refusal_context,
                        lease_ids=known_lease_ids,
                        commit_status=commit_status,
                        dispatch_ref_sha=ref_sha,
                    ) or changed
                    continue

                admission = _revalidate_reserved_admission(
                    config, task_id=task_id, fingerprint=fingerprint, settings=settings,
                    root=root, archive_dir=archive_dir, ref_resolver=ref_resolver,
                    current_time=current_time, commit_status=commit_status,
                    state_store=state_store, public_key=public_key,
                    **reservation_context,
                )
                if admission is None:
                    del private_key
                    continue
                status, task, request, ref_sha, post_errors, registry, manifest, cleanup_records, reconciled_ids, reconciliation, _ = admission
                known_lease_ids.extend(reconciled_ids)
                if reconciliation is not None:
                    known_owned_records.extend(reconciliation.owned)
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
                        commit_status=commit_status,
                        dispatch_ref_sha=ref_sha,
                    ) or changed
                    continue

                lease = None
                before_write_unwritten_ids: list[str] = []
                before_write_refusal_errors: list[str] = []
                refusal_context["issuance_not_attempted"] = False
                try:
                    durable_record = issue_release_lease(
                        before_write=lambda row, tid=task_id, fp=fingerprint, context=reservation_context, pk=public_key, store=state_store, unwritten=before_write_unwritten_ids, rerrors=before_write_refusal_errors: _checkpoint_before_write(
                            config, task_id=tid, fingerprint=fp, row=row,
                            commit_status=commit_status, state_store=store,
                            root=root, archive_dir=archive_dir, public_key=pk,
                            current_time=current_time,
                            unwritten_lease_ids=unwritten,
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
                    lease = durable_record["lease"]
                    lease_public_key = private_key.public_key()
                    known_lease_ids.append(lease["lease_id"])
                    known_owned_records.append(deepcopy(durable_record))
                    # The first write's COMPLETE snapshot owns every later read
                    # and cleanup CAS. A same-id A' cannot become our baseline.
                    latest = state_store.get(lease["lease_id"])
                    if not _is_unused_record(durable_record) or not json_values_equal(latest, durable_record):
                        raise LeaseError("durable record does not hold the issued lease")
                except Exception as exc:
                    # The native issuer/build validation contract raises this
                    # type BEFORE record_issued. All other failures, including
                    # a lost persistence acknowledgement, remain unknown. A
                    # readback failure after a returned lease is never no-write.
                    not_attempted = lease is None and isinstance(exc, LeaseIssuanceError)
                    refusal_context["issuance_not_attempted"] = not_attempted
                    del private_key
                    changed = _record_blocked(
                        config,
                        status,
                        task,
                        request,
                        fingerprint,
                        settings,
                        (before_write_refusal_errors or exc.errors) if not_attempted else ["lease issuance or durable GCS CAS failed"],
                        **refusal_context,
                        lease_id=lease["lease_id"] if lease is not None else None,
                        lease_ids=known_lease_ids,
                        lease_state_uncertain=lease is None and not not_attempted,
                        exclude_unwritten_lease_ids=before_write_unwritten_ids if not_attempted else None,
                        allow_withdrawn=not (not_attempted and before_write_unwritten_ids),
                        commit_status=commit_status,
                        dispatch_ref_sha=ref_sha,
                    ) or changed
                    continue
                del private_key

        refusal_context["issuance_not_attempted"] = False
        lease = durable_record["lease"]
        # Re-check status reservation and full eligibility after storage operations
        reserved = _status_still_reserved(config, task_id=task_id, fingerprint=fingerprint, **reservation_context)
        if reserved is None:
            continue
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
            state_store=state_store, durable_record=durable_record, public_key=public_key or lease_public_key,
            is_issuing_recovery=is_issuing_recovery,
        )
        if admission is None:
            # A competing reservation is not ours to replace or clean up.
            continue
        status, task, request, final_ref_sha, final_errors, registry, manifest, cleanup_records, reconciled_ids, reconciliation, _ = admission
        known_lease_ids.extend(reconciled_ids)
        if reconciliation is not None:
            known_owned_records.extend(reconciliation.owned)
        if final_errors:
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
                commit_status=commit_status,
                dispatch_ref_sha=final_ref_sha or ref_sha,
            ) or changed
            continue
        ref_sha = final_ref_sha

        # Re-read the clock after all input and ref callbacks before committing the receipt.
        pre_commit_lease_exp = _parse_aware_timestamp(lease.get("expires_at"))
        pre_commit_req_exp = _parse_aware_timestamp(request.get("expires_at"))
        pre_commit_now = current_time()
        if (
            pre_commit_lease_exp is None
            or pre_commit_req_exp is None
            or pre_commit_lease_exp <= pre_commit_now
            or pre_commit_req_exp <= pre_commit_now
        ):
            if _has_exact_lease_ownership(lease, task_id, request):
                _revoke_unused_lease(state_store, durable_record, reason="lease or request expired after slow validation before receipt commit")
            changed = _record_blocked(
                config,
                status,
                task,
                request,
                fingerprint,
                settings,
                ["lease or request expired after validation before receipt commit; re-signing prohibited without new approval"],
                **refusal_context,
                lease_ids=known_lease_ids,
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
        _retain_owned_receipts(issued_record["receipt"], known_owned_records)
        expected_issuance = deepcopy(issued_record)
        expected_request = deepcopy(request)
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
                state_store=state_store, durable_record=durable_record, public_key=public_key or lease_public_key,
                is_issuing_recovery=is_issuing_recovery,
            )
            if retry_admission is None:
                continue
            status, task, request, retry_ref_sha, retry_errors, registry, manifest, cleanup_records, reconciled_ids, reconciliation, _ = retry_admission
            known_lease_ids.extend(reconciled_ids)
            if reconciliation is not None:
                known_owned_records.extend(reconciliation.owned)
            retry_lease_exp = _parse_aware_timestamp(lease.get("expires_at"))
            retry_req_exp = _parse_aware_timestamp(request.get("expires_at"))
            retry_now = current_time()
            if (
                retry_errors
                or retry_lease_exp is None
                or retry_req_exp is None
                or retry_lease_exp <= retry_now
                or retry_req_exp <= retry_now
            ):
                if not retry_errors and _has_exact_lease_ownership(lease, task_id, request):
                    cleanup_records = [durable_record]
                retry_errors = retry_errors or ["lease or request expired before receipt CAS retry"]
                for cleanup_record in cleanup_records:
                    _revoke_unused_lease(state_store, cleanup_record, reason="approval changed or expired after receipt CAS rejection")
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
            _retain_owned_receipts(issued_record["receipt"], known_owned_records)
            expected_issuance = deepcopy(issued_record)
            expected_request = deepcopy(request)
            if not _commit_result(
                config,
                status,
                task,
                issued_record,
                commit_status=commit_status,
                **reservation_context,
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
            current_time=current_time, commit_status=commit_status,
            expected_state="issued",
            expected_issuance=expected_issuance,
            expected_request=expected_request,
            state_store=state_store,
            durable_record=durable_record,
            public_key=public_key or lease_public_key,
            is_issuing_recovery=is_issuing_recovery,
        )
        if post_admission is None:
            # A competing canonical writer is not a completed admission check.
            # Neither its authorization nor the latest release binding has been
            # established, so retain the original as well as its board update.
            continue
        status, task, request, post_ref_sha, post_errors, registry, manifest, cleanup_records, reconciled_ids, reconciliation, _ = post_admission
        issued_record = deepcopy(expected_issuance)
        known_lease_ids.extend(reconciled_ids)
        if reconciliation is not None:
            known_owned_records.extend(reconciliation.owned)
        post_commit_lease_exp = _parse_aware_timestamp(lease.get("expires_at"))
        post_commit_req_exp = _parse_aware_timestamp(request.get("expires_at"))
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
                # Synchronization can change authorization, dependencies,
                # release inputs or the original. A successful terminal CAS is
                # not itself cleanup authority; a rejected CAS grants none.
                expired_admission = _revalidate_reserved_admission(
                    config, task_id=task_id, fingerprint=fingerprint, settings=settings,
                    root=root, archive_dir=archive_dir, ref_resolver=ref_resolver,
                    current_time=current_time, commit_status=commit_status,
                    expected_state="expired_before_dispatch",
                    expected_issuance=deepcopy(expired_record), expected_request=expected_request,
                    state_store=state_store, durable_record=durable_record,
                    public_key=public_key or lease_public_key,
                    is_issuing_recovery=is_issuing_recovery,
                )
                if expired_admission is not None:
                    for cleanup_record in expired_admission[7]:
                        _revoke_unused_lease(state_store, cleanup_record, reason="lease or request expired after receipt commit before dispatch")
            continue

        if post_errors:
            for cleanup_record in cleanup_records:
                _revoke_unused_lease(state_store, cleanup_record, reason="approval or release preconditions changed before dispatch")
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
