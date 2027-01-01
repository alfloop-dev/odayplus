#!/usr/bin/env python3
"""Signed, durable Supervisor release lease: schema, signature, and CAS state.

A release lease is the single credential that admits a deployment workflow to
act on one environment for one release candidate.  It replaces the shape-only
`task_id` / `release_lease` string check, which any actor with workflow write
access could satisfy by inventing a value.

The lease is deliberately asymmetric.  The Supervisor holds an Ed25519 private
key (KMS or an equivalent non-exportable store in production; a PEM file for
offline and test use) and is the only party that can mint a lease.  A workflow
receives the public key only, so possessing the verifier grants the ability to
check a lease and never the ability to issue one.  A shared HMAC secret would
have given every verifier issuing power, which is the property this control
exists to remove.

Replay is prevented by durable compare-and-set state, not by the document.  A
lease is recorded `issued` at mint time and can transition to `consumed` or
`revoked` exactly once; a second presentation of the same signed bytes finds a
non-`issued` record and fails closed.  The state store is Supervisor-owned
durable state: a verifier that cannot reach it cannot admit, because a lease
consumed against a runner-local directory is not consumed at all.

Everything fails closed.  `verify_lease` returns the complete error list rather
than raising on the first problem, so a blocked release reports every reason at
once.  Receipts are safe to publish: they carry digests of the nonce and
signature, never the values, and never key material.

Scope: this module is the Supervisor authorisation control.  GitHub environment
approval (the human production gate) and workflow `concurrency` (same-environment
mutual exclusion) remain separate responsibilities and are not replaced here.
"""

from __future__ import annotations

import contextlib
import copy
import fcntl
import hashlib
import json
import math
import os
import re
import secrets
import stat
from collections.abc import Callable
from contextlib import AbstractContextManager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from time import monotonic
from typing import Any
from urllib.parse import urlsplit

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import (
    Ed25519PrivateKey,
    Ed25519PublicKey,
)

LEASE_SCHEMA_VERSION = 1
SIGNATURE_ALGORITHM = "ed25519"

DEFAULT_TTL_SECONDS = 3600
MAX_TTL_SECONDS = 86400

# The Supervisor and the runner verifying a lease are different machines with
# independently drifting clocks. A runner whose clock is a few seconds behind
# would otherwise reject a lease that was genuinely issued a moment ago, which
# is an availability failure and not a security one. The allowance is applied
# only to the not-before edge; expiry stays strict, because that is the edge
# where being generous would extend a credential's life.
NOT_BEFORE_SKEW_SECONDS = 60

STATE_ISSUED = "issued"
STATE_CONSUMED = "consumed"
STATE_REVOKED = "revoked"
LEASE_STATES = (STATE_ISSUED, STATE_CONSUMED, STATE_REVOKED)

TARGET_ENVIRONMENTS = ("dev", "staging", "production")
DEFAULT_ACTION = "deploy"

SHA_PATTERN = re.compile(r"^[0-9a-f]{40}$")
SHA256_DIGEST_PATTERN = re.compile(r"^sha256:[0-9a-f]{64}$")
RELEASE_ID_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{2,127}$")
TASK_ID_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{2,127}$")
ACTION_PATTERN = re.compile(r"^[a-z][a-z0-9_-]{1,63}$")
LEASE_ID_PATTERN = re.compile(r"^lease-[0-9a-f]{32}$")
NONCE_PATTERN = re.compile(r"^[0-9a-f]{32}$")
HEX_KEY_PATTERN = re.compile(r"^[0-9a-f]{64}$")
RUN_ID_PATTERN = re.compile(r"^[1-9][0-9]{0,18}$")
DATABASE_TARGET_DIGEST_PATTERN = re.compile(r"^[0-9a-f]{64}$")
REPOSITORY_PATTERN = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
DISPATCH_REF_PATTERN = re.compile(r"^[A-Za-z0-9_.-]+(?:/[A-Za-z0-9_.-]+)*$")
_GCS_SCHEME_PREFIX = re.compile(r"^[gG][sS]:")
_GCS_BUCKET_PATTERN = re.compile(r"^[a-z0-9][a-z0-9._-]*$")

# A Supervisor-signed exception to the initial-release lineage rule, bound to
# one incident (alfloop-dev/odayplus#1783): production consumed a lease for a
# first release whose deploy never produced a usable baseline, so the recovery
# first release has to be admitted over exactly that one consumed record. The
# binding is signed with the rest of the lease, so a verifier can trust it only
# after the signature verifies; the lineage reader in
# ``check_runtime_admission`` decides what it skips. Only the two environments
# that read production's lineage may carry it (staging and production share one
# manifest, so the staging leg of the recovery needs the same binding).
LINEAGE_RECOVERY_FIELD = "lineage_recovery"
LINEAGE_RECOVERY_INCIDENT = "alfloop-dev/odayplus#1783"
LINEAGE_RECOVERY_KEYS = (
    "incident",
    "superseded_lease_id",
    "superseded_manifest_digest",
    "superseded_run_id",
    "database_target_digest",
    "approval_id",
)
LINEAGE_RECOVERY_SUPERSEDED_LEASES_KEY = "superseded_leases"
LINEAGE_RECOVERY_SUPERSEDED_LEASE_KEYS = (
    "lease_id",
    "manifest_digest",
    "run_id",
)
LINEAGE_RECOVERY_OPTIONAL_KEYS = (LINEAGE_RECOVERY_SUPERSEDED_LEASES_KEY,)
LINEAGE_RECOVERY_ENVIRONMENTS = ("staging", "production")

# The bound identity of a lease. Every field is signed; none may be supplied by
# the verifier at admission time.
LEASE_REQUIRED_FIELDS = (
    "schema_version",
    "lease_id",
    "task_id",
    "release_id",
    "candidate_sha",
    "manifest_digest",
    "target_environment",
    "allowed_action",
    "issued_at",
    "expires_at",
    "nonce",
)
LEASE_OPTIONAL_FIELDS = (
    "request_fingerprint",
    "approval_id",
    "approval_nonce_digest",
    "github_repository",
    "dispatch_ref",
    "dispatch_ref_sha",
    LINEAGE_RECOVERY_FIELD,
)
LEASE_FIELDS = LEASE_REQUIRED_FIELDS + LEASE_OPTIONAL_FIELDS

PRIVATE_KEY_ENV = "ODP_RELEASE_LEASE_PRIVATE_KEY"
PUBLIC_KEY_ENV = "ODP_RELEASE_LEASE_PUBLIC_KEY"


def canonical_repository(value: Any) -> str | None:
    """Return the one spelling of an owner/repository identity, or None when it is not one.

    GitHub resolves owner and repository names without regard to case, so every
    spelling names one repository. Refs and SHAs are exact and never folded.
    """

    if not isinstance(value, str) or not REPOSITORY_PATTERN.fullmatch(value):
        return None
    return value.lower()


class LeaseError(Exception):
    """Base error for lease operations. Every subclass is a fail-closed stop."""


class LeaseStateError(LeaseError):
    """A durable CAS transition was refused (replay, missing record, mismatch)."""


class LeaseKeyError(LeaseError):
    """Signing or verification key material is missing or unusable."""


class LeaseIssuanceError(LeaseError):
    """Issuance preconditions were not satisfied; the lease was not minted."""

    def __init__(self, errors: list[str]) -> None:
        self.errors = list(errors)
        super().__init__("release lease issuance blocked:\n- " + "\n- ".join(self.errors))


# ---------------------------------------------------------------------------
# Canonical bytes and signatures
# ---------------------------------------------------------------------------


def canonical_payload(lease: dict[str, Any]) -> dict[str, Any]:
    """Return the signed payload: the bound fields, and nothing else.

    Building the payload from an explicit allow-list rather than by deleting
    `signature` means an attacker cannot smuggle an unsigned field into a lease
    and have it survive verification as though it had been attested.
    """

    return {field: lease[field] for field in LEASE_FIELDS if field in lease}


def canonical_bytes(lease: dict[str, Any]) -> bytes:
    return json.dumps(
        canonical_payload(lease),
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")


def json_values_equal(left: Any, right: Any) -> bool:
    """Compare complete JSON observations without Python's bool/int/float coercion.

    Unlike canonical_bytes this includes unsigned envelope and audit fields.
    Both reconciliation and native CAS must judge the same exact observation.
    """
    if type(left) is not type(right):
        return False
    if isinstance(left, dict):
        return left.keys() == right.keys() and all(
            isinstance(key, str) and json_values_equal(value, right[key])
            for key, value in left.items()
        )
    if isinstance(left, list):
        return len(left) == len(right) and all(
            json_values_equal(a, b) for a, b in zip(left, right, strict=True)
        )
    if isinstance(left, float):
        return (
            math.isfinite(left)
            and math.isfinite(right)
            and left == right
            and math.copysign(1.0, left) == math.copysign(1.0, right)
        )
    return left == right and (left is None or type(left) in (str, bool, int))


def public_key_id(public_key: Ed25519PublicKey) -> str:
    """Return a stable, non-secret identifier for a verification key."""

    raw = public_key.public_bytes(
        encoding=serialization.Encoding.Raw,
        format=serialization.PublicFormat.Raw,
    )
    return f"{SIGNATURE_ALGORITHM}:{hashlib.sha256(raw).hexdigest()[:32]}"


def sign_lease(lease: dict[str, Any], *, private_key: Ed25519PrivateKey) -> dict[str, str]:
    """Return the detached signature block for *lease*."""

    signature = private_key.sign(canonical_bytes(lease))
    return {
        "algorithm": SIGNATURE_ALGORITHM,
        "key_id": public_key_id(private_key.public_key()),
        "value": signature.hex(),
    }


def signature_errors(lease: dict[str, Any], *, public_key: Ed25519PublicKey) -> list[str]:
    """Return why the lease signature is not valid, or an empty list."""

    block = lease.get("signature")
    if not isinstance(block, dict):
        return ["lease.signature must be an object with algorithm, key_id, and value"]

    errors: list[str] = []
    algorithm = block.get("algorithm")
    if algorithm != SIGNATURE_ALGORITHM:
        errors.append(
            f"lease.signature.algorithm must be {SIGNATURE_ALGORITHM!r}"
        )

    expected_key_id = public_key_id(public_key)
    if block.get("key_id") != expected_key_id:
        errors.append(
            f"lease.signature.key_id was not issued by the configured verification key {expected_key_id!r}"
        )

    value = block.get("value")
    if not isinstance(value, str):
        errors.append("lease.signature.value must be a hex string")
        return errors
    try:
        raw_signature = bytes.fromhex(value)
    except ValueError:
        errors.append("lease.signature.value is not valid hex")
        return errors

    if errors:
        # A signature made by a different algorithm or key cannot be verified
        # with this key; reporting the mismatch is the whole answer.
        return errors

    try:
        public_key.verify(raw_signature, canonical_bytes(lease))
    except InvalidSignature:
        errors.append("lease signature does not verify against the configured public key")
    return errors


# ---------------------------------------------------------------------------
# Key loading
# ---------------------------------------------------------------------------


def load_private_key(
    *, key_path: Path | None = None, env_var: str = PRIVATE_KEY_ENV
) -> Ed25519PrivateKey:
    """Load the Supervisor signing key from a PEM file, PEM env var, or hex seed.

    Production should back this with KMS. The file and environment paths exist
    for offline issuance and tests, and are still private-key-only: no verifier
    is ever given this material.
    """

    material = _read_key_material(key_path=key_path, env_var=env_var, kind="private")
    return load_private_key_material(material)


def load_private_key_material(material: bytes) -> Ed25519PrivateKey:
    """Parse private-key bytes that an authorised issuer kept only in memory.

    ``load_private_key`` remains the file/environment convenience API for
    offline issuance. The live Supervisor issuer obtains its key from the
    governed Secret Manager reference and must neither materialise it on disk
    nor inject it into a child environment, so it needs this bytes-only parser.
    Callers own the lifetime of ``material`` and must never log or persist it.
    """

    if HEX_KEY_PATTERN.fullmatch(material.decode("utf-8", "ignore").strip()):
        return Ed25519PrivateKey.from_private_bytes(
            bytes.fromhex(material.decode("utf-8").strip())
        )
    try:
        key = serialization.load_pem_private_key(material, password=None)
    except (TypeError, ValueError) as exc:
        raise LeaseKeyError(f"release lease private key is not a usable PEM key: {exc}") from exc
    if not isinstance(key, Ed25519PrivateKey):
        raise LeaseKeyError("release lease private key must be an Ed25519 key")
    return key


def load_public_key_material(material: bytes) -> Ed25519PublicKey:
    """Parse public-key bytes in-memory without requiring a file path."""
    text = material.decode("utf-8", "ignore").strip()
    if HEX_KEY_PATTERN.fullmatch(text):
        return Ed25519PublicKey.from_public_bytes(bytes.fromhex(text))
    try:
        key = serialization.load_pem_public_key(material)
    except (TypeError, ValueError) as exc:
        raise LeaseKeyError(f"release lease public key is not a usable PEM key: {exc}") from exc
    if not isinstance(key, Ed25519PublicKey):
        raise LeaseKeyError("release lease public key must be an Ed25519 key")
    return key


def load_public_key(
    *, key_path: Path | None = None, env_var: str = PUBLIC_KEY_ENV
) -> Ed25519PublicKey:
    """Load the verification key from a PEM file, PEM env var, or raw hex."""

    material = _read_key_material(key_path=key_path, env_var=env_var, kind="public")
    return load_public_key_material(material)


def _read_key_material(*, key_path: Path | None, env_var: str, kind: str) -> bytes:
    if key_path is not None:
        try:
            return key_path.read_bytes()
        except OSError as exc:
            raise LeaseKeyError(f"cannot read release lease {kind} key {key_path}: {exc}") from exc
    raw = os.environ.get(env_var, "").strip()
    if raw:
        return raw.encode("utf-8")
    raise LeaseKeyError(
        f"no release lease {kind} key: pass an explicit key path or set {env_var}"
    )


def generate_keypair() -> tuple[bytes, bytes]:
    """Return a `(private_pem, public_pem)` Ed25519 pair for bootstrap and tests."""

    private_key = Ed25519PrivateKey.generate()
    private_pem = private_key.private_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PrivateFormat.PKCS8,
        encryption_algorithm=serialization.NoEncryption(),
    )
    public_pem = private_key.public_key().public_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PublicFormat.SubjectPublicKeyInfo,
    )
    return private_pem, public_pem


# ---------------------------------------------------------------------------
# Durable compare-and-set state
# ---------------------------------------------------------------------------


def leases_for_task(records: list[dict[str, Any]], task_id: str) -> list[dict[str, Any]]:
    """Return the records of one complete listing whose lease names *task_id*."""
    return [
        record for record in records
        if isinstance(record.get("lease"), dict)
        and str(record["lease"].get("task_id") or "").strip() == task_id
    ]


def is_gcs_state_uri(uri: Any) -> bool:
    """Return True when *uri* attempts to address GCS (any case of ``gs:``)."""
    return isinstance(uri, str) and bool(_GCS_SCHEME_PREFIX.match(uri))


def parse_gcs_state_uri(uri: str, *, require_prefix: bool = False) -> tuple[str, str]:
    """Parse a GCS lease-store URI using the exact backend bucket/prefix semantics.

    ``urlsplit`` ignores query strings and fragments and ``strip('/')`` folds
    leading/trailing slashes around the object prefix. Both the issuer's
    isolation check and ``_GCSLeaseStateStore`` call this single parser so an
    alias URI can never bypass environment separation or fall back to local disk.
    """

    if not isinstance(uri, str) or not uri.startswith("gs://"):
        raise LeaseStateError("GCS lease state must use a gs://bucket/prefix URI")
    try:
        parsed = urlsplit(uri)
    except ValueError as exc:
        raise LeaseStateError("GCS lease state must use a gs://bucket/prefix URI") from exc
    if parsed.scheme != "gs" or not parsed.netloc or not _GCS_BUCKET_PATTERN.fullmatch(parsed.netloc):
        raise LeaseStateError("GCS lease state must use a gs://bucket/prefix URI")
    bucket = parsed.netloc
    prefix = parsed.path.strip("/")
    if require_prefix and not prefix:
        raise LeaseStateError("GCS lease state must use a gs://bucket/prefix URI")
    return bucket, prefix


class _GCSLeaseStateStore:
    """GCS-backed CAS store shared by Supervisor and hosted release runners.

    The object generation is the compare-and-set token.  Issuance uses
    ``if_generation_match=0`` and transitions use the generation observed while
    reading the record, so two callers cannot both consume one lease.  The
    bucket is provisioned outside this module; this class never creates a
    bucket or silently falls back to a runner-local directory.
    """

    def __init__(self, uri: str, *, require_existing: bool) -> None:
        self._bucket_name, self._prefix = parse_gcs_state_uri(uri)
        self._uri = f"gs://{self._bucket_name}/{self._prefix}" if self._prefix else f"gs://{self._bucket_name}"
        try:
            from google.cloud import storage
        except ImportError as exc:  # pragma: no cover - dependency contract
            raise LeaseStateError(
                "google-cloud-storage is required for gs:// lease state"
            ) from exc
        try:
            # The long-lived Supervisor normally uses ADC.  A local operator
            # may instead pass a short-lived gcloud access token explicitly;
            # hosted runners never use this escape hatch and authenticate via
            # WIF before admission.
            access_token = os.environ.get("ODP_RELEASE_LEASE_GCS_ACCESS_TOKEN", "").strip()
            if access_token:
                from google.oauth2.credentials import Credentials

                self._client = storage.Client(credentials=Credentials(token=access_token))
            else:
                self._client = storage.Client()
            self._bucket = self._client.bucket(self._bucket_name)
            if require_existing and not self._bucket.exists():
                raise LeaseStateError(
                    f"durable lease state bucket does not exist: {self._bucket_name}"
                )
        except LeaseStateError:
            raise
        except Exception as exc:
            raise LeaseStateError(
                f"cannot access durable lease state bucket {self._bucket_name}: {exc}"
            ) from exc

    @property
    def directory(self) -> str:
        return self._uri

    def _blob(self, lease_id: str):
        if not LEASE_ID_PATTERN.fullmatch(lease_id):
            raise LeaseStateError(f"lease_id {lease_id!r} is not a valid lease identifier")
        name = f"{self._prefix}/{lease_id}.json" if self._prefix else f"{lease_id}.json"
        return self._bucket.blob(name)

    def _read(self, lease_id: str) -> tuple[dict[str, Any], int] | None:
        try:
            blob = self._blob(lease_id)
            blob.reload()
            generation = blob.generation
            payload = blob.download_as_text(if_generation_match=generation)
            record = json.loads(payload)
        except Exception as exc:
            if exc.__class__.__name__ == "NotFound":
                return None
            if isinstance(exc, LeaseStateError):
                raise
            raise LeaseStateError(
                f"lease state record gs://{self._bucket_name}/{lease_id}.json is unreadable: {exc}"
            ) from exc
        if not isinstance(record, dict) or not isinstance(generation, int):
            raise LeaseStateError("lease state record is malformed")
        return record, generation

    def get(self, lease_id: str) -> dict[str, Any] | None:
        result = self._read(lease_id)
        return result[0] if result else None

    def record_issued(
        self, lease: dict[str, Any], *, issued_by: str,
        before_write: Callable[[dict[str, Any]], bool] | None = None,
        write_guard: Callable[[dict[str, Any]], AbstractContextManager[bool]] | None = None,
    ) -> dict[str, Any]:
        record = {
            "lease_id": lease["lease_id"],
            "state": STATE_ISSUED,
            "issued_at": lease["issued_at"],
            "issued_by": issued_by,
            "expires_at": lease["expires_at"],
            "request_fingerprint": lease.get("request_fingerprint"),
            "approval_id": lease.get("approval_id"),
            "approval_nonce_digest": lease.get("approval_nonce_digest"),
            "consumed_at": None,
            "consumed_by": None,
            "revoked_at": None,
            "revoked_reason": None,
            "lease": lease,
        }
        payload = json.dumps(record, indent=2, ensure_ascii=False) + "\n"
        if before_write is not None and not before_write(copy.deepcopy(record)):
            raise LeaseIssuanceError(["lease issuance reservation was not committed"])
        guard = (
            write_guard(copy.deepcopy(record))
            if write_guard is not None
            else contextlib.nullcontext(True)
        )
        with guard as allowed:
            if not allowed:
                raise LeaseIssuanceError(["lease issuance reservation was not committed"])
            try:
                self._blob(lease["lease_id"]).upload_from_string(
                    payload,
                    content_type="application/json",
                    if_generation_match=0,
                )
            except Exception as exc:
                if exc.__class__.__name__ == "PreconditionFailed":
                    raise LeaseStateError(
                        f"lease {lease['lease_id']} already exists in the durable state store"
                    ) from exc
                raise LeaseStateError(
                    f"cannot record lease state in {self._uri}: {exc}"
                ) from exc
        return record

    def consume(self, lease: dict[str, Any], *, consumed_by: str) -> dict[str, Any]:
        return self._transition(lease, STATE_CONSUMED, "consumed_by", consumed_by)

    def revoke(
        self, lease: dict[str, Any], *, reason: str, expected_record: dict[str, Any] | None = None
    ) -> dict[str, Any]:
        return self._transition(lease, STATE_REVOKED, "revoked_reason", reason, expected_record=expected_record)

    def _transition(
        self, lease: dict[str, Any], to_state: str, actor_field: str, actor: str,
        *, expected_record: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        lease_id = lease.get("lease_id")
        if not isinstance(lease_id, str):
            raise LeaseStateError("lease is missing lease_id; cannot transition state")
        result = self._read(lease_id)
        if result is None:
            raise LeaseStateError(f"lease {lease_id} is not present in the durable state store")
        record, generation = result
        if expected_record is not None and not json_values_equal(record, expected_record):
            raise LeaseStateError("lease record changed since reconciliation; refusing transition")
        if record.get("state") != STATE_ISSUED:
            raise LeaseStateError(
                f"lease {lease_id} is {record.get('state')!r}, not {STATE_ISSUED!r}; "
                f"refusing to mark it {to_state!r} (replay)"
            )
        stored = record.get("lease")
        if not isinstance(stored, dict) or canonical_bytes(stored) != canonical_bytes(lease):
            raise LeaseStateError(
                f"lease {lease_id} does not match the lease recorded at issuance"
            )
        record["state"] = to_state
        record[f"{to_state}_at"] = _utc_now().isoformat()
        record[actor_field] = actor
        payload = json.dumps(record, indent=2, ensure_ascii=False) + "\n"
        try:
            self._blob(lease_id).upload_from_string(
                payload,
                content_type="application/json",
                if_generation_match=generation,
            )
        except Exception as exc:
            if exc.__class__.__name__ == "PreconditionFailed":
                raise LeaseStateError(
                    f"lease {lease_id} changed concurrently; refusing transition"
                ) from exc
            raise LeaseStateError(
                f"cannot transition lease {lease_id} in {self._uri}: {exc}"
            ) from exc
        return record

    def list_keyed_records(self) -> list[tuple[str, dict[str, Any]]]:
        prefix = f"{self._prefix}/" if self._prefix else ""
        try:
            blobs = self._client.list_blobs(self._bucket, prefix=prefix)
            records: list[tuple[str, dict[str, Any]]] = []
            for blob in blobs:
                name = blob.name[len(prefix):] if prefix and blob.name.startswith(prefix) else blob.name
                if "/" in name or not name.endswith(".json"):
                    continue
                lease_id = name[:-5]
                if not LEASE_ID_PATTERN.fullmatch(lease_id):
                    continue
                record = self.get(lease_id)
                if record is None:
                    # NotFound is legitimate for a direct get, but not after
                    # enumeration has established that this record exists.
                    raise LeaseStateError("incomplete lease history: an enumerated record is missing")
                records.append((lease_id, record))
            return records
        except Exception as exc:
            # Provider errors can carry request details; the public admission
            # receipt needs only the refusal, never payloads or credentials.
            raise LeaseStateError(
                f"cannot list lease records in {self._uri}: incomplete lease history"
            ) from exc


class LeaseStateStore:
    """Durable Supervisor-owned CAS store for lease lifecycle state.

    One JSON record per lease. Issuance uses `O_CREAT | O_EXCL` so a lease id
    can never be minted twice, and transitions hold an exclusive `flock` on the
    record for the whole read-check-write, so two workflows presenting the same
    lease concurrently cannot both observe `issued`.

    The store must be Supervisor-durable. `require_existing=True` refuses to
    create the directory, which is what a verifier wants: an admission run that
    silently creates an empty state directory on an ephemeral runner would
    "consume" a lease that stays `issued` everywhere that matters.
    """

    def __init__(self, state_dir: Path | str, *, require_existing: bool = False) -> None:
        raw_state_dir = str(state_dir)
        self._remote = (
            _GCSLeaseStateStore(raw_state_dir, require_existing=require_existing)
            if is_gcs_state_uri(raw_state_dir)
            else None
        )
        if self._remote is not None:
            self._dir = None
            return
        self._dir = Path(state_dir)
        if require_existing:
            if not self._dir.is_dir():
                raise LeaseStateError(
                    f"durable lease state directory does not exist: {self._dir}. "
                    "Admission requires the Supervisor's durable state; refusing to "
                    "create a throwaway store."
                )
        else:
            self._dir.mkdir(parents=True, exist_ok=True)

    @property
    def directory(self) -> Path | str:
        if self._remote is not None:
            return self._remote.directory
        return self._dir

    def _path(self, lease_id: str) -> Path:
        if not LEASE_ID_PATTERN.fullmatch(lease_id):
            raise LeaseStateError(f"lease_id {lease_id!r} is not a valid lease identifier")
        return self._dir / f"{lease_id}.json"

    def list_keyed_records(self) -> list[tuple[str, dict[str, Any]]]:
        """Return every record with the key it is stored under: the object or file name.

        The ids inside a record are only what it claims. The key is where it was
        found, and it is returned beside the record, never written into it.
        """
        if self._remote is not None:
            return self._remote.list_keyed_records()
        records: list[tuple[str, dict[str, Any]]] = []
        try:
            # One listing, whose errors surface. Path.glob() reports an
            # unreadable directory as an empty one.
            for name in sorted(os.listdir(self._dir)):
                lease_id = name.removesuffix(".json")
                if lease_id == name or not LEASE_ID_PATTERN.fullmatch(lease_id):
                    continue
                path = self._path(lease_id)
                # is_file() hides a disappearance between listing and stat as a
                # non-record. Keep real non-files filtered, but fail closed
                # when metadata for an enumerated eligible name is lost.
                if not stat.S_ISREG(path.stat().st_mode):
                    continue
                record = self.get(lease_id)
                if record is None:
                    raise LeaseStateError("incomplete lease history: an enumerated record is missing")
                records.append((lease_id, record))
            return records
        except OSError as exc:
            raise LeaseStateError(
                f"cannot list lease records in {self._dir}: incomplete lease history"
            ) from exc

    def list_records(self) -> list[dict[str, Any]]:
        """Return the records of the same listing, for readers that do not ask where they are stored."""
        return [record for _, record in self.list_keyed_records()]

    def find_leases_for_task(self, task_id: str) -> list[dict[str, Any]]:
        return leases_for_task(self.list_records(), task_id)

    def get(self, lease_id: str) -> dict[str, Any] | None:
        if self._remote is not None:
            return self._remote.get(lease_id)
        try:
            path = self._path(lease_id)
        except LeaseStateError:
            return None
        try:
            record = json.loads(path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return None  # Only a missing file is absence; exists() hides ENOTDIR and ELOOP too.
        except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
            # Bytes that are not UTF-8 are as unreadable as bytes that are not
            # JSON. Left unwrapped, UnicodeDecodeError escapes every caller that
            # catches LeaseStateError and the verifier dies without a receipt.
            raise LeaseStateError(f"lease state record {path} is unreadable: {exc}") from exc
        # A record that exists but is not an object (``null``, a list, a bare
        # string) is damage, not absence. Returning None here would let
        # list_records drop it and present a corrupted history as an empty one,
        # which is exactly what an initial-release lineage check must not see.
        # The GCS backend refuses the same shape in _read.
        if not isinstance(record, dict):
            raise LeaseStateError(f"lease state record {path} is malformed")
        return record

    def record_issued(
        self, lease: dict[str, Any], *, issued_by: str = "supervisor",
        before_write: Callable[[dict[str, Any]], bool] | None = None,
        write_guard: Callable[[dict[str, Any]], AbstractContextManager[bool]] | None = None,
    ) -> dict[str, Any]:
        """Persist once, after the caller has durably bound the exact first record.

        The optional checkpoint receives the native envelope before any write;
        refusal means no write was attempted. It never receives authority to
        replace an existing record or to bypass the store's creation CAS.
        """

        if self._remote is not None:
            return self._remote.record_issued(
                lease, issued_by=issued_by, before_write=before_write, write_guard=write_guard,
            )

        path = self._path(lease["lease_id"])
        record = {
            "lease_id": lease["lease_id"],
            "state": STATE_ISSUED,
            "issued_at": lease["issued_at"],
            "issued_by": issued_by,
            "expires_at": lease["expires_at"],
            "request_fingerprint": lease.get("request_fingerprint"),
            "approval_id": lease.get("approval_id"),
            "approval_nonce_digest": lease.get("approval_nonce_digest"),
            "consumed_at": None,
            "consumed_by": None,
            "revoked_at": None,
            "revoked_reason": None,
            "lease": lease,
        }
        payload = json.dumps(record, indent=2, ensure_ascii=False) + "\n"
        if before_write is not None and not before_write(copy.deepcopy(record)):
            raise LeaseIssuanceError(["lease issuance reservation was not committed"])
        guard = (
            write_guard(copy.deepcopy(record))
            if write_guard is not None
            else contextlib.nullcontext(True)
        )
        with guard as allowed:
            if not allowed:
                raise LeaseIssuanceError(["lease issuance reservation was not committed"])
            try:
                fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
            except FileExistsError as exc:
                raise LeaseStateError(
                    f"lease {lease['lease_id']} already exists in the durable state store"
                ) from exc
            except OSError as exc:
                raise LeaseStateError(f"cannot record lease state at {path}: {exc}") from exc
            try:
                with os.fdopen(fd, "w", encoding="utf-8") as handle:
                    handle.write(payload)
                    handle.flush()
                    os.fsync(handle.fileno())
            except OSError as exc:
                raise LeaseStateError(f"cannot record lease state at {path}: {exc}") from exc
        return record

    def consume(self, lease: dict[str, Any], *, consumed_by: str) -> dict[str, Any]:
        """CAS `issued` -> `consumed`, binding the presented lease to the record."""

        if self._remote is not None:
            return self._remote.consume(lease, consumed_by=consumed_by)

        return self._transition(
            lease,
            to_state=STATE_CONSUMED,
            actor_field="consumed_by",
            actor=consumed_by,
        )

    def revoke(
        self, lease: dict[str, Any], *, reason: str, expected_record: dict[str, Any] | None = None
    ) -> dict[str, Any]:
        """CAS `issued` -> `revoked`, optionally bound to a complete observed record.

        Compare inside the file lock or against the GCS generation being written,
        not in a separate get before the transition's own read.
        """

        if self._remote is not None:
            return self._remote.revoke(lease, reason=reason, expected_record=expected_record)

        return self._transition(
            lease,
            to_state=STATE_REVOKED,
            actor_field="revoked_reason",
            actor=reason,
            expected_record=expected_record,
        )

    def _transition(
        self,
        lease: dict[str, Any],
        *,
        to_state: str,
        actor_field: str,
        actor: str,
        expected_record: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        lease_id = lease.get("lease_id")
        if not isinstance(lease_id, str):
            raise LeaseStateError("lease is missing lease_id; cannot transition state")
        path = self._path(lease_id)
        if not path.exists():
            raise LeaseStateError(f"lease {lease_id} is not present in the durable state store")

        with open(path, "r+b") as handle:
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
            try:
                try:
                    record = json.loads(handle.read().decode("utf-8"))
                except (UnicodeDecodeError, json.JSONDecodeError) as exc:
                    raise LeaseStateError(f"lease state record {path} is unreadable: {exc}") from exc
                if not isinstance(record, dict):
                    raise LeaseStateError(f"lease state record {path} is malformed")

                if expected_record is not None and not json_values_equal(record, expected_record):
                    raise LeaseStateError("lease record changed since reconciliation; refusing transition")
                current = record.get("state")
                if current != STATE_ISSUED:
                    raise LeaseStateError(
                        f"lease {lease_id} is {current!r}, not {STATE_ISSUED!r}; "
                        f"refusing to mark it {to_state!r} (replay)"
                    )
                stored = record.get("lease")
                if not isinstance(stored, dict) or canonical_bytes(stored) != canonical_bytes(lease):
                    raise LeaseStateError(
                        f"lease {lease_id} does not match the lease recorded at issuance"
                    )

                record["state"] = to_state
                record[f"{to_state}_at"] = _utc_now().isoformat()
                record[actor_field] = actor
                # Validate the COMPLETE record (signature and transition data
                # included) before touching the original bytes. canonical_bytes
                # deliberately excludes the signature and cannot prove this.
                try:
                    payload = (json.dumps(record, indent=2, ensure_ascii=False) + "\n").encode("utf-8")
                except (TypeError, ValueError, UnicodeEncodeError) as exc:
                    raise LeaseStateError("lease record cannot be serialized as UTF-8") from exc
                handle.seek(0)
                handle.truncate()
                handle.write(payload)
                handle.flush()
                os.fsync(handle.fileno())
            finally:
                fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
        return record


# ---------------------------------------------------------------------------
# Issuance
# ---------------------------------------------------------------------------


def build_lease(
    *,
    task_id: str,
    release_id: str,
    candidate_sha: str,
    manifest_digest: str,
    target_environment: str,
    allowed_action: str = DEFAULT_ACTION,
    private_key: Ed25519PrivateKey,
    ttl_seconds: int = DEFAULT_TTL_SECONDS,
    issued_at: datetime | None = None,
    request_fingerprint: str | None = None,
    approval_id: str | None = None,
    approval_nonce_digest: str | None = None,
    github_repository: str | None = None,
    dispatch_ref: str | None = None,
    dispatch_ref_sha: str | None = None,
    lineage_recovery: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Mint one signed lease. Field validation only; no authorisation policy.

    Callers must not use this directly to admit a release: the Supervisor
    issuer in `.orchestrator/release_lease.py` adds the dependency and gate
    preconditions that make a lease an authorisation rather than a document.
    """

    errors = _issuance_field_errors(
        task_id=task_id,
        release_id=release_id,
        candidate_sha=candidate_sha,
        manifest_digest=manifest_digest,
        target_environment=target_environment,
        allowed_action=allowed_action,
        ttl_seconds=ttl_seconds,
        request_fingerprint=request_fingerprint,
        approval_id=approval_id,
        approval_nonce_digest=approval_nonce_digest,
        github_repository=github_repository,
        dispatch_ref=dispatch_ref,
        dispatch_ref_sha=dispatch_ref_sha,
        lineage_recovery=lineage_recovery,
    )
    if errors:
        raise LeaseIssuanceError(errors)

    now = (issued_at or _utc_now()).astimezone(UTC).replace(microsecond=0)
    nonce = secrets.token_hex(16)
    lease: dict[str, Any] = {
        "schema_version": LEASE_SCHEMA_VERSION,
        "lease_id": f"lease-{secrets.token_hex(16)}",
        "task_id": task_id,
        "release_id": release_id,
        "candidate_sha": candidate_sha,
        "manifest_digest": manifest_digest,
        "target_environment": target_environment,
        "allowed_action": allowed_action,
        "issued_at": now.isoformat(),
        "expires_at": (now + timedelta(seconds=ttl_seconds)).isoformat(),
        "nonce": nonce,
    }
    if request_fingerprint is not None:
        lease["request_fingerprint"] = request_fingerprint
    if approval_id is not None:
        lease["approval_id"] = approval_id
    if approval_nonce_digest is not None:
        lease["approval_nonce_digest"] = approval_nonce_digest
    if github_repository is not None:
        lease["github_repository"] = github_repository
    if dispatch_ref is not None:
        lease["dispatch_ref"] = dispatch_ref
    if dispatch_ref_sha is not None:
        lease["dispatch_ref_sha"] = dispatch_ref_sha
    if lineage_recovery is not None:
        lease[LINEAGE_RECOVERY_FIELD] = copy.deepcopy(lineage_recovery)
    lease["signature"] = sign_lease(lease, private_key=private_key)
    return lease


def dispatch_binding_errors(
    *,
    github_repository: Any,
    dispatch_ref: Any,
    dispatch_ref_sha: Any,
    required: bool = False,
    label: str = "",
) -> list[str]:
    """Validate the signed dispatch source binding fields as one all-or-none contract."""
    if not required and github_repository is None and dispatch_ref is None and dispatch_ref_sha is None:
        return []
    prefix = f"{label}." if label else ""
    errors: list[str] = []
    if not isinstance(github_repository, str) or not REPOSITORY_PATTERN.fullmatch(github_repository):
        errors.append(f"{prefix}github_repository must be an owner/repository identifier")
    if (
        not isinstance(dispatch_ref, str)
        or not DISPATCH_REF_PATTERN.fullmatch(dispatch_ref)
        or SHA_PATTERN.fullmatch(dispatch_ref)
    ):
        errors.append(f"{prefix}dispatch_ref must be a git branch or tag reference, not a commit SHA")
    if not isinstance(dispatch_ref_sha, str) or not SHA_PATTERN.fullmatch(dispatch_ref_sha):
        errors.append(f"{prefix}dispatch_ref_sha must be an exact 40-character lowercase git SHA")
    return errors


def _issuance_field_errors(
    *,
    task_id: str,
    release_id: str,
    candidate_sha: str,
    manifest_digest: str,
    target_environment: str,
    allowed_action: str,
    ttl_seconds: int,
    request_fingerprint: str | None = None,
    approval_id: str | None = None,
    approval_nonce_digest: str | None = None,
    github_repository: str | None = None,
    dispatch_ref: str | None = None,
    dispatch_ref_sha: str | None = None,
    lineage_recovery: Any = None,
) -> list[str]:
    errors: list[str] = []
    if not isinstance(task_id, str) or not TASK_ID_PATTERN.fullmatch(task_id):
        errors.append(f"task_id {task_id!r} is not a valid Supervisor task identifier")
    if not isinstance(release_id, str) or not RELEASE_ID_PATTERN.fullmatch(release_id):
        errors.append(f"release_id {release_id!r} is not a valid release identifier")
    if not isinstance(candidate_sha, str) or not SHA_PATTERN.fullmatch(candidate_sha):
        errors.append("candidate_sha must be an exact 40-character lowercase git SHA")
    if not isinstance(manifest_digest, str) or not SHA256_DIGEST_PATTERN.fullmatch(manifest_digest):
        errors.append("manifest_digest must be a sha256:<64 lowercase hex> digest")
    if target_environment not in TARGET_ENVIRONMENTS:
        errors.append(
            f"target_environment {target_environment!r} must be one of {list(TARGET_ENVIRONMENTS)}"
        )
    if not isinstance(allowed_action, str) or not ACTION_PATTERN.fullmatch(allowed_action):
        errors.append(f"allowed_action {allowed_action!r} is not a valid action identifier")
    if isinstance(ttl_seconds, bool) or not isinstance(ttl_seconds, int) or ttl_seconds < 1:
        errors.append("ttl_seconds must be a positive integer")
    elif ttl_seconds > MAX_TTL_SECONDS:
        errors.append(f"ttl_seconds {ttl_seconds} exceeds the maximum {MAX_TTL_SECONDS}")
    if request_fingerprint is not None and (not isinstance(request_fingerprint, str) or not SHA256_DIGEST_PATTERN.fullmatch(request_fingerprint)):
        errors.append("request_fingerprint must be a sha256:<64 lowercase hex> digest")
    if approval_id is not None and (not isinstance(approval_id, str) or not approval_id.strip()):
        errors.append("approval_id must be a non-empty string")
    if approval_nonce_digest is not None and (not isinstance(approval_nonce_digest, str) or not SHA256_DIGEST_PATTERN.fullmatch(approval_nonce_digest)):
        errors.append("approval_nonce_digest must be a sha256:<64 lowercase hex> digest")
    errors.extend(
        dispatch_binding_errors(
            github_repository=github_repository,
            dispatch_ref=dispatch_ref,
            dispatch_ref_sha=dispatch_ref_sha,
            required=False,
        )
    )
    if lineage_recovery is not None:
        errors.extend(
            lineage_recovery_errors(
                lineage_recovery,
                target_environment=target_environment,
                label=LINEAGE_RECOVERY_FIELD,
            )
        )
    return errors


def _pattern_field_errors(
    value: dict[str, Any],
    checks: tuple[tuple[str, re.Pattern[str], str], ...],
    *,
    label: str,
) -> list[str]:
    """Validate regex-constrained string fields in a dictionary."""
    errors: list[str] = []
    for key, pattern, expected in checks:
        if key not in value:
            continue
        candidate = value.get(key)
        if not isinstance(candidate, str) or not pattern.fullmatch(candidate):
            errors.append(f"{label}.{key} must be {expected}")
    return errors


def lineage_recovery_errors(
    value: Any, *, target_environment: Any, label: str = LINEAGE_RECOVERY_FIELD
) -> list[str]:
    """Return why *value* is not a well-formed lineage-recovery binding.

    Shape only: the six required keys (plus optional ``superseded_leases`` when
    multiple pre-cutover consumed records belong to #1783), the one incident
    this exception exists for, and identifiers in the formats the lease store
    and Runtime Release use. ``database_target_digest`` is opaque here (64
    lowercase hex); its meaning belongs to the database-target readback. Whether
    each bound record matches a consumed record is decided by the lineage reader
    at admission.
    """

    if not isinstance(value, dict):
        return [f"{label} must be an object with exactly {list(LINEAGE_RECOVERY_KEYS)}"]
    errors: list[str] = []
    allowed_keys = set(LINEAGE_RECOVERY_KEYS) | set(LINEAGE_RECOVERY_OPTIONAL_KEYS)
    missing = [key for key in LINEAGE_RECOVERY_KEYS if key not in value]
    unknown = sorted(str(key) for key in value if key not in allowed_keys)
    if missing:
        errors.append(f"{label} is missing {missing}")
    if unknown:
        errors.append(f"{label} carries unknown keys {unknown}")
    if target_environment not in LINEAGE_RECOVERY_ENVIRONMENTS:
        errors.append(
            f"{label} is accepted only on a {list(LINEAGE_RECOVERY_ENVIRONMENTS)} lease, "
            f"not {target_environment!r}"
        )
    if "incident" in value and value.get("incident") != LINEAGE_RECOVERY_INCIDENT:
        errors.append(f"{label}.incident must be {LINEAGE_RECOVERY_INCIDENT!r}")
    errors.extend(
        _pattern_field_errors(
            value,
            (
                ("superseded_lease_id", LEASE_ID_PATTERN, "lease-<32 lowercase hex>"),
                ("superseded_manifest_digest", SHA256_DIGEST_PATTERN, "a sha256:<64 lowercase hex> digest"),
                ("superseded_run_id", RUN_ID_PATTERN, "a positive GitHub Actions run id string"),
                ("database_target_digest", DATABASE_TARGET_DIGEST_PATTERN, "64 lowercase hex"),
            ),
            label=label,
        )
    )
    if "approval_id" in value:
        approval_id = value.get("approval_id")
        if not isinstance(approval_id, str) or not approval_id.strip():
            errors.append(f"{label}.approval_id must be a non-empty string")
    if LINEAGE_RECOVERY_SUPERSEDED_LEASES_KEY in value:
        extra = value.get(LINEAGE_RECOVERY_SUPERSEDED_LEASES_KEY)
        extra_label = f"{label}.{LINEAGE_RECOVERY_SUPERSEDED_LEASES_KEY}"
        if not isinstance(extra, list) or not extra:
            errors.append(f"{extra_label} must be a non-empty list")
        else:
            seen_ids: set[str] = set()
            primary_id = value.get("superseded_lease_id")
            if isinstance(primary_id, str) and LEASE_ID_PATTERN.fullmatch(primary_id):
                seen_ids.add(primary_id)
            for idx, entry in enumerate(extra):
                entry_label = f"{extra_label}[{idx}]"
                if not isinstance(entry, dict):
                    errors.append(
                        f"{entry_label} must be an object with exactly "
                        f"{list(LINEAGE_RECOVERY_SUPERSEDED_LEASE_KEYS)}"
                    )
                    continue
                entry_missing = [
                    key for key in LINEAGE_RECOVERY_SUPERSEDED_LEASE_KEYS if key not in entry
                ]
                entry_unknown = sorted(
                    str(key) for key in entry if key not in LINEAGE_RECOVERY_SUPERSEDED_LEASE_KEYS
                )
                if entry_missing:
                    errors.append(f"{entry_label} is missing {entry_missing}")
                if entry_unknown:
                    errors.append(f"{entry_label} carries unknown keys {entry_unknown}")
                errors.extend(
                    _pattern_field_errors(
                        entry,
                        (
                            ("lease_id", LEASE_ID_PATTERN, "lease-<32 lowercase hex>"),
                            ("manifest_digest", SHA256_DIGEST_PATTERN, "a sha256:<64 lowercase hex> digest"),
                            ("run_id", RUN_ID_PATTERN, "a positive GitHub Actions run id string"),
                        ),
                        label=entry_label,
                    )
                )
                entry_id = entry.get("lease_id")
                if isinstance(entry_id, str) and LEASE_ID_PATTERN.fullmatch(entry_id):
                    if entry_id in seen_ids:
                        errors.append(f"{entry_label}.lease_id duplicates superseded lease {entry_id!r}")
                    else:
                        seen_ids.add(entry_id)
    return errors


# ---------------------------------------------------------------------------
# Verification
# ---------------------------------------------------------------------------


def verify_lease(
    lease: Any,
    *,
    public_key: Ed25519PublicKey,
    state_store: LeaseStateStore,
    expected_task_id: str | None = None,
    expected_candidate_sha: str | None = None,
    expected_manifest_digest: str | None = None,
    expected_environment: str | None = None,
    expected_action: str | None = DEFAULT_ACTION,
    expected_request_fingerprint: str | None = None,
    expected_approval_id: str | None = None,
    expected_approval_nonce_digest: str | None = None,
    expected_github_repository: str | None = None,
    expected_dispatch_ref: str | None = None,
    expected_dispatch_ref_sha: str | None = None,
    now: datetime | None = None,
) -> list[str]:
    """Return every reason the lease is not admissible; empty means admissible.

    This is the authoritative admission predicate. It checks signature, expiry,
    target environment, candidate SHA, manifest digest, allowed action, and the
    durable `issued` state together, because any one of them alone is bypassable.
    """

    if not isinstance(lease, dict):
        return ["lease must be a JSON object"]

    errors: list[str] = []
    check_time = (now or _utc_now()).astimezone(UTC)

    if not json_values_equal(lease.get("schema_version"), LEASE_SCHEMA_VERSION):
        errors.append(
            f"lease.schema_version must be {LEASE_SCHEMA_VERSION}; "
            "actual value does not match"
        )

    missing = [field for field in (*LEASE_REQUIRED_FIELDS, "signature") if field not in lease]
    if missing:
        # Signature verification over a partial payload would be meaningless.
        return errors + [f"lease missing required field: {field}" for field in missing]

    signature_problems = signature_errors(lease, public_key=public_key)
    if signature_problems:
        # A lease whose signature does not verify has no attested content; the
        # remaining fields are attacker-controlled and must not be reported as
        # if they were facts about a real lease.
        return errors + signature_problems

    errors.extend(_field_format_errors(lease))
    errors.extend(_validity_window_errors(lease, check_time))
    errors.extend(
        _binding_errors(
            lease,
            expected_task_id=expected_task_id,
            expected_candidate_sha=expected_candidate_sha,
            expected_manifest_digest=expected_manifest_digest,
            expected_environment=expected_environment,
            expected_action=expected_action,
            expected_request_fingerprint=expected_request_fingerprint,
            expected_approval_id=expected_approval_id,
            expected_approval_nonce_digest=expected_approval_nonce_digest,
            expected_github_repository=expected_github_repository,
            expected_dispatch_ref=expected_dispatch_ref,
            expected_dispatch_ref_sha=expected_dispatch_ref_sha,
        )
    )
    errors.extend(_state_errors(lease, state_store))
    return errors


def _field_format_errors(lease: dict[str, Any]) -> list[str]:
    errors: list[str] = []
    if not LEASE_ID_PATTERN.fullmatch(str(lease.get("lease_id"))):
        errors.append("lease.lease_id must look like lease-<32 lowercase hex>")
    if not NONCE_PATTERN.fullmatch(str(lease.get("nonce"))):
        errors.append("lease.nonce must be 32 lowercase hex characters")
    if not TASK_ID_PATTERN.fullmatch(str(lease.get("task_id"))):
        errors.append("lease.task_id is not a valid Supervisor task identifier")
    if not RELEASE_ID_PATTERN.fullmatch(str(lease.get("release_id"))):
        errors.append("lease.release_id is not a valid release identifier")
    if not SHA_PATTERN.fullmatch(str(lease.get("candidate_sha"))):
        errors.append("lease.candidate_sha must be an exact 40-character lowercase git SHA")
    if not SHA256_DIGEST_PATTERN.fullmatch(str(lease.get("manifest_digest"))):
        errors.append("lease.manifest_digest must be a sha256:<64 lowercase hex> digest")
    if lease.get("target_environment") not in TARGET_ENVIRONMENTS:
        errors.append(
            f"lease.target_environment must be one of {list(TARGET_ENVIRONMENTS)}"
        )
    if not ACTION_PATTERN.fullmatch(str(lease.get("allowed_action"))):
        errors.append("lease.allowed_action is not a valid action identifier")
    if "request_fingerprint" in lease and not SHA256_DIGEST_PATTERN.fullmatch(str(lease.get("request_fingerprint"))):
        errors.append("lease.request_fingerprint must be a sha256:<64 lowercase hex> digest")
    if "approval_nonce_digest" in lease and not SHA256_DIGEST_PATTERN.fullmatch(str(lease.get("approval_nonce_digest"))):
        errors.append("lease.approval_nonce_digest must be a sha256:<64 lowercase hex> digest")
    if "approval_id" in lease and (not isinstance(lease.get("approval_id"), str) or not str(lease.get("approval_id")).strip()):
        errors.append("lease.approval_id must be a non-empty string")
    if any(field in lease for field in ("github_repository", "dispatch_ref", "dispatch_ref_sha")):
        errors.extend(
            dispatch_binding_errors(
                github_repository=lease.get("github_repository"),
                dispatch_ref=lease.get("dispatch_ref"),
                dispatch_ref_sha=lease.get("dispatch_ref_sha"),
                required=True,
                label="lease",
            )
        )
    if LINEAGE_RECOVERY_FIELD in lease:
        errors.extend(
            lineage_recovery_errors(
                lease.get(LINEAGE_RECOVERY_FIELD),
                target_environment=lease.get("target_environment"),
                label=f"lease.{LINEAGE_RECOVERY_FIELD}",
            )
        )
    return errors


def _validity_window_errors(lease: dict[str, Any], check_time: datetime) -> list[str]:
    errors: list[str] = []
    issued_at = _parse_timestamp(lease.get("issued_at"))
    expires_at = _parse_timestamp(lease.get("expires_at"))
    if issued_at is None:
        errors.append("lease.issued_at must be an RFC3339 timestamp with a timezone")
    if expires_at is None:
        errors.append("lease.expires_at must be an RFC3339 timestamp with a timezone")
    if issued_at is None or expires_at is None:
        return errors

    if expires_at <= issued_at:
        errors.append("lease.expires_at must be after lease.issued_at")
    elif expires_at - issued_at > timedelta(seconds=MAX_TTL_SECONDS):
        errors.append(
            f"lease validity window exceeds the maximum {MAX_TTL_SECONDS} seconds"
        )
    invalid = bool(errors)
    if check_time < issued_at - timedelta(seconds=NOT_BEFORE_SKEW_SECONDS):
        errors.append(
            f"lease is not valid until {lease['issued_at']}; current time is "
            f"{check_time.isoformat()}"
        )
    if not invalid and check_time > expires_at:
        # Only a window the issuer could have granted can be said to have run out.
        errors.append(
            f"lease expired at {lease['expires_at']}; current time is {check_time.isoformat()}"
        )
    return errors


def _binding_errors(
    lease: dict[str, Any],
    *,
    expected_task_id: str | None,
    expected_candidate_sha: str | None,
    expected_manifest_digest: str | None,
    expected_environment: str | None,
    expected_action: str | None,
    expected_request_fingerprint: str | None = None,
    expected_approval_id: str | None = None,
    expected_approval_nonce_digest: str | None = None,
    expected_github_repository: str | None = None,
    expected_dispatch_ref: str | None = None,
    expected_dispatch_ref_sha: str | None = None,
) -> list[str]:
    errors: list[str] = []
    expectations = (
        ("task_id", expected_task_id),
        ("candidate_sha", expected_candidate_sha),
        ("manifest_digest", expected_manifest_digest),
        ("target_environment", expected_environment),
        ("allowed_action", expected_action),
        ("request_fingerprint", expected_request_fingerprint),
        ("approval_id", expected_approval_id),
        ("approval_nonce_digest", expected_approval_nonce_digest),
        ("github_repository", expected_github_repository),
        ("dispatch_ref", expected_dispatch_ref),
        ("dispatch_ref_sha", expected_dispatch_ref_sha),
    )
    for field, expected in expectations:
        if expected is None:
            continue
        actual = lease.get(field)
        if field == "github_repository":
            matches = canonical_repository(expected) is not None and (
                canonical_repository(actual) == canonical_repository(expected)
            )
        else:
            matches = actual == expected
        if not matches:
            errors.append(
                f"lease.{field} does not match the requested {expected!r}"
            )
    return errors


def _state_errors(lease: dict[str, Any], state_store: LeaseStateStore) -> list[str]:
    lease_id = str(lease.get("lease_id"))
    try:
        record = state_store.get(lease_id)
    except LeaseStateError:
        return ["durable lease state lookup failed"]

    if record is None:
        return [
            f"lease {lease_id} has no record in the durable Supervisor state store; "
            "a lease the Supervisor never issued is not an authorisation"
        ]
    state = record.get("state")
    if state != STATE_ISSUED:
        safe_state = state if isinstance(state, str) and len(state) <= 32 and state.isalnum() else "invalid"
        return [
            f"lease {lease_id} is {safe_state!r} in durable state, expected {STATE_ISSUED!r} "
            "(already used, or revoked)"
        ]
    stored = record.get("lease")
    if not isinstance(stored, dict) or canonical_bytes(stored) != canonical_bytes(lease):
        return [
            f"lease {lease_id} does not match the lease the Supervisor recorded at issuance"
        ]
    return []


# ---------------------------------------------------------------------------
# Admission and receipts
# ---------------------------------------------------------------------------


def build_receipt(
    lease: Any,
    *,
    errors: list[str],
    admitted: bool,
    verified_at: datetime,
    verifier: str,
    consumed_at: str | None = None,
) -> dict[str, Any]:
    """Return an audit receipt that is safe to publish.

    The nonce and signature are the bearer parts of the credential, so the
    receipt carries their digests instead of their values. No key material is
    ever included.

    This is deliberately not a `delivery_toolchain.release.release_receipts`
    envelope. That contract describes evidence produced by a deployment stage
    and requires an artifact from its allow-list; an admission decision produces
    no such artifact, and inventing a path to satisfy the schema would be the
    same kind of fiction this module exists to remove. Binding the two is a
    cross-task integration call, not something to smuggle in here.
    """

    document = lease if isinstance(lease, dict) else {}
    signature = document.get("signature")
    signature_value = signature.get("value") if isinstance(signature, dict) else None
    receipt = {
        "schema_version": LEASE_SCHEMA_VERSION,
        "verifier": verifier,
        "verified_at": verified_at.astimezone(UTC).replace(microsecond=0).isoformat(),
        "admitted": admitted,
        "lease_id": document.get("lease_id"),
        "task_id": document.get("task_id"),
        "release_id": document.get("release_id"),
        "candidate_sha": document.get("candidate_sha"),
        "manifest_digest": document.get("manifest_digest"),
        "target_environment": document.get("target_environment"),
        "allowed_action": document.get("allowed_action"),
        "issued_at": document.get("issued_at"),
        "expires_at": document.get("expires_at"),
        "request_fingerprint": document.get("request_fingerprint"),
        "approval_id": document.get("approval_id"),
        "approval_nonce_digest": document.get("approval_nonce_digest"),
        LINEAGE_RECOVERY_FIELD: document.get(LINEAGE_RECOVERY_FIELD),
        "signature_key_id": (
            signature.get("key_id") if isinstance(signature, dict) else None
        ),
        "nonce_digest": _digest_or_none(document.get("nonce")),
        "signature_digest": _digest_or_none(signature_value),
        "consumed_at": consumed_at,
        "errors": list(errors),
    }
    for field in ("github_repository", "dispatch_ref", "dispatch_ref_sha"):
        if field in document:
            receipt[field] = document[field]
    return receipt


def admit_and_consume(
    lease: Any,
    *,
    public_key: Ed25519PublicKey,
    state_store: LeaseStateStore,
    consumed_by: str,
    verifier: str = "check_runtime_admission",
    extra_errors: list[str] | None = None,
    expected_task_id: str | None = None,
    expected_candidate_sha: str | None = None,
    expected_manifest_digest: str | None = None,
    expected_environment: str | None = None,
    expected_action: str | None = DEFAULT_ACTION,
    expected_github_repository: str | None = None,
    expected_dispatch_ref: str | None = None,
    expected_dispatch_ref_sha: str | None = None,
    now: datetime | None = None,
    before_consumption: Callable[[], list[str]] | None = None,
) -> tuple[bool, list[str], dict[str, Any]]:
    """Verify a lease and, only if it is fully valid, consume it exactly once.

    `extra_errors` carries admission failures found outside the lease itself
    (the staged gate registry, for example). They block consumption, so a
    single-use lease is not burned by a release that could never have been
    admitted.
    `before_consumption` runs only after the signed authorization is verified.

    Returns `(admitted, errors, receipt)`.
    """

    verified_at = (now or _utc_now()).astimezone(UTC)
    started = monotonic() if before_consumption is not None else 0.0
    errors = list(extra_errors or [])
    errors.extend(
        verify_lease(
            lease,
            public_key=public_key,
            state_store=state_store,
            expected_task_id=expected_task_id,
            expected_candidate_sha=expected_candidate_sha,
            expected_manifest_digest=expected_manifest_digest,
            expected_environment=expected_environment,
            expected_action=expected_action,
            expected_github_repository=expected_github_repository,
            expected_dispatch_ref=expected_dispatch_ref,
            expected_dispatch_ref_sha=expected_dispatch_ref_sha,
            now=verified_at,
        )
    )
    if not errors and before_consumption is not None:
        errors.extend(_validity_window_errors(lease, verified_at + timedelta(seconds=monotonic() - started)))
        if not errors:
            errors.extend(before_consumption())
            verified_at += timedelta(seconds=monotonic() - started)
            errors.extend(_validity_window_errors(lease, verified_at))
    if errors:
        return False, errors, build_receipt(
            lease,
            errors=errors,
            admitted=False,
            verified_at=verified_at,
            verifier=verifier,
        )

    try:
        record = state_store.consume(lease, consumed_by=consumed_by)
    except LeaseStateError as exc:
        # Lost the compare-and-set race against a concurrent admission.
        errors = [str(exc)]
        return False, errors, build_receipt(
            lease,
            errors=errors,
            admitted=False,
            verified_at=verified_at,
            verifier=verifier,
        )

    return True, [], build_receipt(
        lease,
        errors=[],
        admitted=True,
        verified_at=verified_at,
        verifier=verifier,
        consumed_at=record.get("consumed_at"),
    )


def load_lease(path: Path) -> tuple[dict[str, Any] | None, list[str]]:
    """Read a lease document without guessing at malformed input."""

    if not path.exists():
        return None, [f"lease file does not exist: {path}"]
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        return None, [f"lease file cannot be read as JSON: {exc}"]
    if not isinstance(payload, dict):
        return None, ["lease document must be a JSON object"]
    return payload, []


def _digest_or_none(value: Any) -> str | None:
    if not isinstance(value, str) or not value:
        return None
    return "sha256:" + hashlib.sha256(value.encode("utf-8")).hexdigest()


def _parse_timestamp(value: Any) -> datetime | None:
    if not isinstance(value, str):
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return None
    return parsed.astimezone(UTC)


def _utc_now() -> datetime:
    return datetime.now(UTC)


__all__ = [
    "DEFAULT_ACTION",
    "DEFAULT_TTL_SECONDS",
    "DISPATCH_REF_PATTERN",
    "LEASE_SCHEMA_VERSION",
    "LEASE_STATES",
    "LINEAGE_RECOVERY_ENVIRONMENTS",
    "LINEAGE_RECOVERY_FIELD",
    "LINEAGE_RECOVERY_INCIDENT",
    "LINEAGE_RECOVERY_KEYS",
    "LINEAGE_RECOVERY_OPTIONAL_KEYS",
    "LINEAGE_RECOVERY_SUPERSEDED_LEASES_KEY",
    "LINEAGE_RECOVERY_SUPERSEDED_LEASE_KEYS",
    "MAX_TTL_SECONDS",
    "NOT_BEFORE_SKEW_SECONDS",
    "REPOSITORY_PATTERN",
    "STATE_CONSUMED",
    "STATE_ISSUED",
    "STATE_REVOKED",
    "TARGET_ENVIRONMENTS",
    "LeaseError",
    "LeaseIssuanceError",
    "LeaseKeyError",
    "LeaseStateError",
    "LeaseStateStore",
    "admit_and_consume",
    "build_lease",
    "build_receipt",
    "canonical_bytes",
    "canonical_payload",
    "canonical_repository",
    "dispatch_binding_errors",
    "generate_keypair",
    "is_gcs_state_uri",
    "load_lease",
    "load_private_key",
    "load_private_key_material",
    "load_public_key",
    "lineage_recovery_errors",
    "load_public_key_material",
    "parse_gcs_state_uri",
    "public_key_id",
    "sign_lease",
    "signature_errors",
    "verify_lease",
]
