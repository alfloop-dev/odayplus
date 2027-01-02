"""Negative-first tests for the signed, durable Supervisor release lease.

Every test here asks the same question: can something that is not a genuine,
current, unused Supervisor authorisation get admitted? The answer has to be no
for a forged signature, a lease signed by the wrong key, an expired or
not-yet-valid window, a lease bound to a different SHA / manifest / environment
/ action / task, a lease the Supervisor never recorded, one already consumed,
and one revoked.
"""

from __future__ import annotations

import copy
import json
import os
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from cryptography.hazmat.primitives.serialization import load_pem_private_key, load_pem_public_key

from delivery_toolchain.release.release_lease import (
    LINEAGE_RECOVERY_INCIDENT,
    LINEAGE_RECOVERY_KEYS,
    MAX_TTL_SECONDS,
    NOT_BEFORE_SKEW_SECONDS,
    STATE_CONSUMED,
    STATE_ISSUED,
    STATE_REVOKED,
    LeaseIssuanceError,
    LeaseKeyError,
    LeaseStateError,
    LeaseStateStore,
    admit_and_consume,
    build_lease,
    build_receipt,
    canonical_payload,
    generate_keypair,
    json_values_equal,
    load_lease,
    load_private_key,
    load_public_key,
    public_key_id,
    sign_lease,
    verify_lease,
)

CANDIDATE_SHA = "a" * 40
MANIFEST_DIGEST = "sha256:" + "b" * 64
RELEASE_ID = "odp-20260824-001"
TASK_ID = "ODP-RELEASE-ADMISSION-AUTHORITY-001"
NOW = datetime(2026, 8, 24, 12, 0, 0, tzinfo=UTC)


@pytest.fixture
def keys() -> tuple:
    private_pem, public_pem = generate_keypair()
    return load_pem_private_key(private_pem, password=None), load_pem_public_key(public_pem)


@pytest.fixture
def store(tmp_path: Path) -> LeaseStateStore:
    return LeaseStateStore(tmp_path / "release-leases")


def make_lease(private_key, *, issued_at: datetime = NOW, **overrides) -> dict:
    kwargs = {
        "task_id": TASK_ID,
        "release_id": RELEASE_ID,
        "candidate_sha": CANDIDATE_SHA,
        "manifest_digest": MANIFEST_DIGEST,
        "target_environment": "dev",
        "allowed_action": "deploy",
        "ttl_seconds": 3600,
    }
    kwargs.update(overrides)
    return build_lease(private_key=private_key, issued_at=issued_at, **kwargs)


def issued(private_key, store: LeaseStateStore, **overrides) -> dict:
    lease = make_lease(private_key, **overrides)
    store.record_issued(lease)
    return lease


def expectations(**overrides) -> dict:
    base = {
        "expected_task_id": TASK_ID,
        "expected_candidate_sha": CANDIDATE_SHA,
        "expected_manifest_digest": MANIFEST_DIGEST,
        "expected_environment": "dev",
        "expected_action": "deploy",
        "now": NOW,
    }
    base.update(overrides)
    return base


def test_a_genuine_unused_lease_verifies(keys, store) -> None:
    private_key, public_key = keys
    lease = issued(private_key, store)
    assert verify_lease(lease, public_key=public_key, state_store=store, **expectations()) == []


@pytest.mark.parametrize("version", [True, 1.0])
def test_signed_schema_version_keeps_its_json_type(keys, store, version) -> None:
    lease = make_lease(keys[0])
    lease["schema_version"] = version
    lease["signature"] = sign_lease(lease, private_key=keys[0])
    store.record_issued(lease)
    assert any("schema_version" in error for error in verify_lease(
        lease, public_key=keys[1], state_store=store, **expectations(),
    ))


@pytest.mark.parametrize("left,right,equal", [
    (True, 1, False), (1.0, 1, False), (False, 0.0, False),
    ({"nested": [1]}, {"nested": [True]}, False),
    ({"nested": [1]}, {"nested": [1.0]}, False),
    ({"a": 1, "b": [True, None, 1.0]}, {"b": [True, None, 1.0], "a": 1}, True),
    (float("nan"), float("nan"), False), (float("inf"), float("inf"), False),
])
def test_complete_json_observation_comparison(left, right, equal) -> None:
    assert json_values_equal(left, right) is equal
    assert json_values_equal(right, left) is equal


def test_lease_binds_every_required_field(keys, store) -> None:
    private_key, _ = keys
    lease = issued(private_key, store)
    for field in (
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
    ):
        assert field in canonical_payload(lease), f"{field} is not covered by the signature"


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("task_id", "SOME-OTHER-TASK-001"),
        ("candidate_sha", "c" * 40),
        ("manifest_digest", "sha256:" + "d" * 64),
        ("target_environment", "staging"),
        ("allowed_action", "destroy"),
        ("release_id", "odp-20260824-999"),
        ("nonce", "e" * 32),
        ("lease_id", "lease-" + "f" * 32),
    ],
)
def test_tampering_with_any_signed_field_fails_verification(keys, store, field, value) -> None:
    private_key, public_key = keys
    lease = issued(private_key, store)
    lease[field] = value
    errors = verify_lease(lease, public_key=public_key, state_store=store, **expectations())
    assert any("signature does not verify" in error for error in errors)


def test_a_lease_signed_by_another_key_is_rejected(keys, store) -> None:
    _, public_key = keys
    other_private_pem, _ = generate_keypair()
    other_private = load_pem_private_key(other_private_pem, password=None)
    lease = issued(other_private, store)
    errors = verify_lease(lease, public_key=public_key, state_store=store, **expectations())
    assert any("was not issued by the configured verification key" in e for e in errors)


def test_a_re_signed_lease_still_fails_the_durable_binding(keys, store) -> None:
    """Holding the private key is the whole authority; not holding it is fatal.

    Even the Supervisor cannot swap a field after the fact: the state store
    compares the presented lease against the bytes it recorded at issuance.
    """

    private_key, public_key = keys
    lease = issued(private_key, store)
    lease["candidate_sha"] = "c" * 40
    lease["signature"] = sign_lease(lease, private_key=private_key)

    errors = verify_lease(
        lease, public_key=public_key, state_store=store, **expectations(expected_candidate_sha=None)
    )
    assert any("does not match the lease the Supervisor recorded" in e for e in errors)


def test_extra_unsigned_fields_are_not_part_of_the_attested_payload(keys, store) -> None:
    private_key, _ = keys
    lease = issued(private_key, store)
    lease["admission_override"] = True
    assert "admission_override" not in canonical_payload(lease)


@pytest.mark.parametrize(
    ("expectation", "fragment"),
    [
        ({"expected_task_id": "OTHER-TASK-001"}, "lease.task_id"),
        ({"expected_candidate_sha": "c" * 40}, "lease.candidate_sha"),
        ({"expected_manifest_digest": "sha256:" + "d" * 64}, "lease.manifest_digest"),
        ({"expected_environment": "staging"}, "lease.target_environment"),
        ({"expected_action": "destroy"}, "lease.allowed_action"),
    ],
)
def test_a_lease_for_a_different_request_is_rejected(keys, store, expectation, fragment) -> None:
    private_key, public_key = keys
    lease = issued(private_key, store)
    errors = verify_lease(
        lease, public_key=public_key, state_store=store, **expectations(**expectation)
    )
    assert any(error.startswith(fragment) for error in errors)


def test_an_expired_lease_is_rejected(keys, store) -> None:
    private_key, public_key = keys
    lease = issued(private_key, store, ttl_seconds=60)
    errors = verify_lease(
        lease,
        public_key=public_key,
        state_store=store,
        **expectations(now=NOW + timedelta(seconds=61)),
    )
    assert any("lease expired at" in error for error in errors)


@pytest.mark.parametrize("window, reason", [
    ((NOW, NOW - timedelta(seconds=1)), "must be after lease.issued_at"),
    ((NOW, NOW), "must be after lease.issued_at"),
    ((NOW - timedelta(seconds=MAX_TTL_SECONDS + 1), NOW), "window exceeds the maximum"),
])
def test_an_invalid_window_is_rejected_without_being_called_expired(keys, store, window, reason) -> None:
    private_key, public_key = keys
    lease = make_lease(private_key)
    lease["issued_at"], lease["expires_at"] = (each.isoformat() for each in window)
    lease["signature"] = sign_lease(lease, private_key=private_key)
    store.record_issued(lease)
    later = NOW + timedelta(seconds=1)
    errors = verify_lease(lease, public_key=public_key, state_store=store, **expectations(now=later))
    assert len(errors) == 1 and reason in errors[0]
    admitted, refused, _ = admit_and_consume(
        lease, public_key=public_key, state_store=store, consumed_by="test", now=later)
    assert not admitted and refused == errors and store.get(lease["lease_id"])["state"] == "issued"


def test_the_consumer_still_admits_at_the_exact_deadline(keys, store) -> None:
    """Only the issuer's reconciliation ends a lease at expires_at itself."""
    private_key, public_key = keys
    lease = issued(private_key, store, ttl_seconds=60)
    at = NOW + timedelta(seconds=60)
    assert verify_lease(lease, public_key=public_key, state_store=store, **expectations(now=at)) == []


def test_a_lease_presented_before_it_is_valid_is_rejected(keys, store) -> None:
    private_key, public_key = keys
    lease = issued(private_key, store)
    errors = verify_lease(
        lease,
        public_key=public_key,
        state_store=store,
        **expectations(now=NOW - timedelta(seconds=NOT_BEFORE_SKEW_SECONDS + 1)),
    )
    assert any("is not valid until" in error for error in errors)


def test_clock_skew_within_tolerance_does_not_reject_a_fresh_lease(keys, store) -> None:
    """A runner a few seconds behind the Supervisor is drift, not an attack."""

    private_key, public_key = keys
    lease = issued(private_key, store)
    assert verify_lease(
        lease,
        public_key=public_key,
        state_store=store,
        **expectations(now=NOW - timedelta(seconds=NOT_BEFORE_SKEW_SECONDS - 1)),
    ) == []


def test_skew_tolerance_does_not_extend_expiry(keys, store) -> None:
    private_key, public_key = keys
    lease = issued(private_key, store, ttl_seconds=60)
    errors = verify_lease(
        lease,
        public_key=public_key,
        state_store=store,
        **expectations(now=NOW + timedelta(seconds=61)),
    )
    assert any("lease expired at" in error for error in errors)


def test_ttl_beyond_the_maximum_is_refused_at_issuance(keys) -> None:
    private_key, _ = keys
    with pytest.raises(LeaseIssuanceError) as excinfo:
        make_lease(private_key, ttl_seconds=MAX_TTL_SECONDS + 1)
    assert any("exceeds the maximum" in error for error in excinfo.value.errors)


@pytest.mark.parametrize(
    ("overrides", "fragment"),
    [
        ({"candidate_sha": "not-a-sha"}, "candidate_sha"),
        ({"manifest_digest": "deadbeef"}, "manifest_digest"),
        ({"target_environment": "wherever"}, "target_environment"),
        ({"allowed_action": "NOT AN ACTION"}, "allowed_action"),
        ({"release_id": "x"}, "release_id"),
        ({"ttl_seconds": 0}, "ttl_seconds"),
    ],
)
def test_malformed_issuance_input_is_refused(keys, overrides, fragment) -> None:
    private_key, _ = keys
    with pytest.raises(LeaseIssuanceError) as excinfo:
        make_lease(private_key, **overrides)
    assert any(fragment in error for error in excinfo.value.errors)


def test_a_lease_the_supervisor_never_recorded_is_rejected(keys, store) -> None:
    private_key, public_key = keys
    lease = make_lease(private_key)  # correctly signed, never recorded
    errors = verify_lease(lease, public_key=public_key, state_store=store, **expectations())
    assert any("has no record in the durable Supervisor state store" in e for e in errors)


def test_a_missing_field_is_reported_without_pretending_to_verify(keys, store) -> None:
    private_key, public_key = keys
    lease = issued(private_key, store)
    del lease["expires_at"]
    errors = verify_lease(lease, public_key=public_key, state_store=store, **expectations())
    assert errors == ["lease missing required field: expires_at"]


def test_a_lease_is_consumed_exactly_once(keys, store) -> None:
    private_key, public_key = keys
    lease = issued(private_key, store)

    admitted, errors, receipt = admit_and_consume(
        lease, public_key=public_key, state_store=store, consumed_by="run-1", **expectations()
    )
    assert admitted is True
    assert errors == []
    assert receipt["admitted"] is True
    assert store.get(lease["lease_id"])["state"] == STATE_CONSUMED

    replayed, replay_errors, replay_receipt = admit_and_consume(
        lease, public_key=public_key, state_store=store, consumed_by="run-2", **expectations()
    )
    assert replayed is False
    assert replay_receipt["admitted"] is False
    assert any("already used, or revoked" in error for error in replay_errors)


def test_a_revoked_lease_can_never_be_consumed(keys, store) -> None:
    private_key, public_key = keys
    lease = issued(private_key, store)
    store.revoke(lease, reason="candidate withdrawn")
    assert store.get(lease["lease_id"])["state"] == STATE_REVOKED

    admitted, errors, _ = admit_and_consume(
        lease, public_key=public_key, state_store=store, consumed_by="run-1", **expectations()
    )
    assert admitted is False
    assert any(STATE_REVOKED in error for error in errors)


def test_a_revoked_lease_cannot_be_revoked_or_consumed_again(keys, store) -> None:
    private_key, _ = keys
    lease = issued(private_key, store)
    store.revoke(lease, reason="first")
    with pytest.raises(LeaseStateError):
        store.revoke(lease, reason="second")
    with pytest.raises(LeaseStateError):
        store.consume(lease, consumed_by="run-1")


def test_the_same_lease_id_cannot_be_recorded_twice(keys, store) -> None:
    private_key, _ = keys
    lease = issued(private_key, store)
    with pytest.raises(LeaseStateError) as excinfo:
        store.record_issued(lease)
    assert "already exists in the durable state store" in str(excinfo.value)


def test_the_store_refuses_to_consume_a_lease_it_did_not_record(keys, store, tmp_path) -> None:
    private_key, _ = keys
    lease = issued(private_key, store)
    other = LeaseStateStore(tmp_path / "other-store")
    with pytest.raises(LeaseStateError) as excinfo:
        other.consume(lease, consumed_by="run-1")
    assert "not present in the durable state store" in str(excinfo.value)


def test_admission_refuses_a_state_directory_that_does_not_exist(tmp_path: Path) -> None:
    with pytest.raises(LeaseStateError) as excinfo:
        LeaseStateStore(tmp_path / "absent", require_existing=True)
    assert "refusing to create a throwaway store" in str(excinfo.value)


@pytest.fixture
def gcs_store(monkeypatch):
    """An isolated GCS transport; transitions use the native generation CAS."""

    class NotFound(Exception):
        pass

    class PreconditionFailed(Exception):
        pass

    records: dict[str, tuple[str, int]] = {}

    class Blob:
        def __init__(self, name: str) -> None:
            self.name = name
            self.generation: int | None = None

        def reload(self) -> None:
            if self.name not in records:
                raise NotFound()
            self.generation = records[self.name][1]

        def download_as_text(self, *, if_generation_match: int) -> str:
            payload, generation = records[self.name]
            if generation != if_generation_match:
                raise PreconditionFailed()
            return payload

        def upload_from_string(self, payload: str, **kwargs) -> None:
            expected = kwargs["if_generation_match"]
            current = records.get(self.name)
            if expected == 0:
                if current is not None:
                    raise PreconditionFailed()
                generation = 1
            else:
                if current is None or current[1] != expected:
                    raise PreconditionFailed()
                generation = expected + 1
            records[self.name] = (payload, generation)

    class Bucket:
        def exists(self) -> bool:
            return True

        def blob(self, name: str) -> Blob:
            return Blob(name)

    class Client:
        def bucket(self, name: str) -> Bucket:
            assert name == "lease-bucket"
            return Bucket()

        def list_blobs(self, _bucket: Bucket, *, prefix: str) -> list[Blob]:
            return [Blob(name) for name in sorted(records) if name.startswith(prefix)]

    from google.cloud import storage

    # An operator's shell may export a token; the store then passes it to the client.
    monkeypatch.delenv("ODP_RELEASE_LEASE_GCS_ACCESS_TOKEN", raising=False)
    monkeypatch.setattr(storage, "Client", Client)
    return LeaseStateStore("gs://lease-bucket/release-leases"), records, Blob


def test_gcs_state_store_uses_generation_cas(gcs_store, keys) -> None:
    """Hosted admission and Supervisor share one remote, replay-safe store."""
    store, _, _ = gcs_store
    private_key, _ = keys
    lease = issued(private_key, store)
    assert store.get(lease["lease_id"])["state"] == STATE_ISSUED
    store.consume(lease, consumed_by="gha:staging")
    assert store.get(lease["lease_id"])["state"] == STATE_CONSUMED
    with pytest.raises(LeaseStateError, match="replay"):
        store.consume(lease, consumed_by="gha:staging-replay")


@pytest.mark.parametrize("backend", ["local", "gcs"])
@pytest.mark.parametrize("field", ["signature", "issued_by", "approval_id", "revoked_reason",
                                   "bool_int", "float_int", "nested_bool_int", "nested_float_int",
                                   "signed_zero", "nested_signed_zero"])
def test_revoke_compares_complete_observation_at_native_write_boundary(
    keys, store, gcs_store, monkeypatch, backend, field,
) -> None:
    """A mutation after reconciliation must survive both rounds unchanged."""
    if backend == "gcs":
        store = gcs_store[0]
    lease = issued(keys[0], store)
    expected = copy.deepcopy(store.get(lease["lease_id"]))
    is_signed_zero = field in ("signed_zero", "nested_signed_zero")
    if field.endswith("_int") or is_signed_zero:
        base_value = 0.0 if is_signed_zero else 1
        expected["audit_counter"] = {"count": [base_value]} if field.startswith("nested_") else base_value
        if backend == "local":
            store._path(lease["lease_id"]).write_text(json.dumps(expected))
        else:
            blob = store._remote._blob(lease["lease_id"])
            blob.reload()
            blob.upload_from_string(json.dumps(expected), if_generation_match=blob.generation)
        expected = store.get(lease["lease_id"])
    twin = copy.deepcopy(expected)
    if field.endswith("_int") or is_signed_zero:
        value = -0.0 if is_signed_zero else (True if "bool" in field else 1.0)
        twin["audit_counter"] = {"count": [value]} if field.startswith("nested_") else value
    elif field == "signature":
        twin["lease"]["signature"]["value"] = "00" * 64
    else:
        twin[field] = "concurrent-writer"
    if backend == "local":
        from delivery_toolchain.release import release_lease as native

        flock = native.fcntl.flock
        locks = []

        def lock(fd, operation):
            result = flock(fd, operation)
            if operation == native.fcntl.LOCK_EX:
                # Change only after the native transition has acquired its lock,
                # not during an integration-layer guard get.
                store._path(lease["lease_id"]).write_text(json.dumps(twin))
                locks.append(True)
            return result

        monkeypatch.setattr(native.fcntl, "flock", lock)
    else:
        read = store._remote._read

        def latest(lease_id):
            # Change just before the native transition reads its generation.
            blob = store._remote._blob(lease_id)
            blob.reload()
            blob.upload_from_string(json.dumps(twin), if_generation_match=blob.generation)
            return read(lease_id)

        monkeypatch.setattr(store._remote, "_read", latest)
    for _ in range(2):
        with pytest.raises(LeaseStateError, match="changed since reconciliation"):
            store.revoke(lease, reason="stale judgment", expected_record=expected)
        assert store.get(lease["lease_id"]) == twin
    if backend == "local":
        assert len(locks) == 2


def test_json_values_equal_distinguishes_signed_zero() -> None:
    from delivery_toolchain.release.release_lease import json_values_equal

    assert not json_values_equal(0.0, -0.0)
    assert not json_values_equal({"audit": [0.0]}, {"audit": [-0.0]})
    assert json_values_equal(-0.0, -0.0)
    assert json_values_equal(0.0, 0.0)


@pytest.mark.parametrize("encoding", ["utf-16", "utf-32", "utf-8-sig"])
@pytest.mark.parametrize("transition", ["consume", "revoke"])
def test_local_transition_preserves_non_utf8_replacement_under_lock(
    keys, store, monkeypatch, encoding, transition,
) -> None:
    from delivery_toolchain.release import release_lease as native

    lease = issued(keys[0], store)
    expected = store.get(lease["lease_id"])
    path = store._path(lease["lease_id"])
    replacement = json.dumps(expected).encode(encoding)
    flock = native.fcntl.flock
    locks = []

    def lock(fd, operation):
        result = flock(fd, operation)
        if operation == native.fcntl.LOCK_EX and not locks:
            path.write_bytes(replacement)
            locks.append(True)
        return result

    monkeypatch.setattr(native.fcntl, "flock", lock)
    for _ in range(2):
        with pytest.raises(LeaseStateError, match="unreadable"):
            if transition == "revoke":
                store.revoke(lease, reason="test-only", expected_record=expected)
            else:
                store.consume(lease, consumed_by="test-only")
        assert path.read_bytes() == replacement
        with pytest.raises(LeaseStateError, match="unreadable"):
            store.get(lease["lease_id"])
    assert locks == [True]


def test_revoke_preserves_a_gcs_write_after_the_observed_generation(keys, gcs_store, monkeypatch) -> None:
    store, records, Blob = gcs_store
    lease = issued(keys[0], store)
    expected = store.get(lease["lease_id"])
    name = store._remote._blob(lease["lease_id"]).name
    twin = dict(expected, issued_by="concurrent-writer")
    upload = Blob.upload_from_string

    def raced_upload(blob, payload, **kwargs):
        # A write AFTER the native read still must fail the original generation.
        records[name] = (json.dumps(twin), records[name][1] + 1)
        return upload(blob, payload, **kwargs)

    monkeypatch.setattr(Blob, "upload_from_string", raced_upload)
    for _ in range(2):
        with pytest.raises(LeaseStateError, match="concurrently|since reconciliation"):
            store.revoke(lease, reason="stale generation", expected_record=expected)
        assert store.get(lease["lease_id"]) == twin


@pytest.mark.parametrize("backend", ["local", "gcs"])
def test_exact_observation_can_revoke_once(keys, store, gcs_store, backend) -> None:
    if backend == "gcs":
        store = gcs_store[0]
    lease = issued(keys[0], store)
    observed = copy.deepcopy(store.get(lease["lease_id"]))
    revoked = store.revoke(lease, reason="confirmed", expected_record=observed)
    assert revoked["state"] == STATE_REVOKED
    assert observed["state"] == STATE_ISSUED
    with pytest.raises(LeaseStateError):
        store.revoke(lease, reason="again", expected_record=observed)
    assert store.get(lease["lease_id"]) == revoked


def test_gcs_state_store_fails_closed_when_bucket_is_missing(monkeypatch) -> None:
    class Bucket:
        def exists(self) -> bool:
            return False

        def blob(self, _name: str):
            raise AssertionError("missing bucket must not be used")

    class Client:
        def bucket(self, _name: str) -> Bucket:
            return Bucket()

    from google.cloud import storage

    # An operator's shell may export a token; the store then passes it to the client.
    monkeypatch.delenv("ODP_RELEASE_LEASE_GCS_ACCESS_TOKEN", raising=False)
    monkeypatch.setattr(storage, "Client", Client)
    with pytest.raises(LeaseStateError, match="bucket does not exist"):
        LeaseStateStore("gs://missing-bucket/leases", require_existing=True)


def test_directory_history_keeps_empty_complete_and_non_record_filters(keys, store) -> None:
    assert store.list_records() == []
    assert store.get("lease-" + "0" * 32) is None
    directory = Path(store.directory)
    (directory / "notes.json").write_text("not a record", encoding="utf-8")
    (directory / ("lease-" + "1" * 32 + ".txt")).write_text("ignored", encoding="utf-8")
    (directory / ("lease-" + "2" * 32 + ".json")).mkdir()
    nested = directory / "nested"
    nested.mkdir()
    (nested / ("lease-" + "3" * 32 + ".json")).write_text("ignored", encoding="utf-8")
    assert store.list_records() == []
    private_key, _ = keys
    lease = issued(private_key, store)
    assert store.list_records() == [store.get(lease["lease_id"])]


def test_a_blocked_release_does_not_burn_the_lease(keys, store) -> None:
    """Gate failures must not consume a lease that could never have admitted."""

    private_key, public_key = keys
    lease = issued(private_key, store)
    admitted, errors, receipt = admit_and_consume(
        lease,
        public_key=public_key,
        state_store=store,
        consumed_by="run-1",
        extra_errors=["registry decision is 'no-go', expected 'go'"],
        **expectations(),
    )
    assert admitted is False
    assert "registry decision is 'no-go', expected 'go'" in errors
    assert receipt["consumed_at"] is None
    assert store.get(lease["lease_id"])["state"] == STATE_ISSUED


def test_the_receipt_never_carries_the_bearer_parts_of_the_lease(keys, store) -> None:
    private_key, public_key = keys
    lease = issued(private_key, store)
    _, _, receipt = admit_and_consume(
        lease, public_key=public_key, state_store=store, consumed_by="run-1", **expectations()
    )

    serialised = str(receipt)
    assert lease["nonce"] not in serialised
    assert lease["signature"]["value"] not in serialised
    assert receipt["nonce_digest"].startswith("sha256:")
    assert receipt["signature_digest"].startswith("sha256:")
    assert receipt["signature_key_id"] == public_key_id(public_key)
    assert receipt["consumed_at"] is not None


def test_a_failed_receipt_names_every_reason(keys, store) -> None:
    private_key, public_key = keys
    lease = issued(private_key, store, ttl_seconds=60)
    _, _, receipt = admit_and_consume(
        lease,
        public_key=public_key,
        state_store=store,
        consumed_by="run-1",
        **expectations(now=NOW + timedelta(seconds=61), expected_environment="staging"),
    )
    assert receipt["admitted"] is False
    assert any("lease expired at" in error for error in receipt["errors"])
    assert any("lease.target_environment" in error for error in receipt["errors"])


def test_keys_load_from_pem_files_and_the_public_key_cannot_sign(tmp_path: Path) -> None:
    private_pem, public_pem = generate_keypair()
    private_path = tmp_path / "lease.key"
    public_path = tmp_path / "lease.pub"
    private_path.write_bytes(private_pem)
    public_path.write_bytes(public_pem)

    private_key = load_private_key(key_path=private_path)
    public_key = load_public_key(key_path=public_path)
    assert public_key_id(private_key.public_key()) == public_key_id(public_key)
    assert not hasattr(public_key, "sign")


def test_a_public_key_is_not_accepted_as_a_signing_key(tmp_path: Path) -> None:
    _, public_pem = generate_keypair()
    public_path = tmp_path / "lease.pub"
    public_path.write_bytes(public_pem)
    with pytest.raises(LeaseKeyError):
        load_private_key(key_path=public_path)


def test_missing_key_material_fails_closed(monkeypatch) -> None:
    monkeypatch.delenv("ODP_RELEASE_LEASE_PUBLIC_KEY", raising=False)
    with pytest.raises(LeaseKeyError) as excinfo:
        load_public_key()
    assert "ODP_RELEASE_LEASE_PUBLIC_KEY" in str(excinfo.value)


def test_an_unreadable_lease_document_is_reported_not_guessed(tmp_path: Path) -> None:
    missing = tmp_path / "absent.json"
    assert load_lease(missing) == (None, [f"lease file does not exist: {missing}"])

    malformed = tmp_path / "lease.json"
    malformed.write_text("{not json", encoding="utf-8")
    lease, errors = load_lease(malformed)
    assert lease is None
    assert any("cannot be read as JSON" in error for error in errors)

    wrong_type = tmp_path / "list.json"
    wrong_type.write_text("[]", encoding="utf-8")
    assert load_lease(wrong_type) == (None, ["lease document must be a JSON object"])


def test_a_non_object_lease_is_rejected(keys, store) -> None:
    _, public_key = keys
    assert verify_lease(
        "lease-0001", public_key=public_key, state_store=store, **expectations()
    ) == ["lease must be a JSON object"]


# --------------------------------------------------------------------------
# lineage_recovery (alfloop-dev/odayplus#1783): signed, shape-checked, and
# accepted only on the leases that read production's lineage
# --------------------------------------------------------------------------


def recovery_binding(**overrides) -> dict:
    binding = {
        "incident": LINEAGE_RECOVERY_INCIDENT,
        "superseded_lease_id": "lease-" + "c" * 32,
        "superseded_manifest_digest": "sha256:" + "d" * 64,
        "superseded_run_id": "46250084828",
        "database_target_digest": "e" * 64,
        "approval_id": "issuecomment-7296676564",
    }
    binding.update(overrides)
    return binding


def production_expectations(**overrides) -> dict:
    return expectations(expected_environment="production", **overrides)


@pytest.mark.parametrize("environment", ["staging", "production"])
def test_a_lineage_recovery_binding_is_signed_into_the_lease(keys, store, environment) -> None:
    private_key, public_key = keys
    lease = issued(
        private_key, store, target_environment=environment,
        lineage_recovery=recovery_binding(),
    )

    assert lease["lineage_recovery"] == recovery_binding()
    assert canonical_payload(lease)["lineage_recovery"] == recovery_binding()
    assert store.get(lease["lease_id"])["lease"]["lineage_recovery"] == recovery_binding()
    assert verify_lease(
        lease, public_key=public_key, state_store=store,
        **expectations(expected_environment=environment),
    ) == []


@pytest.mark.parametrize("key", LINEAGE_RECOVERY_KEYS)
def test_tampering_with_any_lineage_recovery_key_fails_the_signature(keys, store, key) -> None:
    private_key, public_key = keys
    lease = issued(
        private_key, store, target_environment="production",
        lineage_recovery=recovery_binding(),
    )
    lease["lineage_recovery"][key] = recovery_binding(
        superseded_lease_id="lease-" + "f" * 32,
        superseded_manifest_digest="sha256:" + "f" * 64,
        superseded_run_id="1",
        database_target_digest="f" * 64,
        approval_id="another-approval",
        incident="alfloop-dev/odayplus#1",
    )[key]

    errors = verify_lease(lease, public_key=public_key, state_store=store, **production_expectations())
    assert any("signature does not verify" in error for error in errors), errors


def test_a_binding_added_to_a_lease_after_signing_is_not_attested(keys, store) -> None:
    private_key, public_key = keys
    lease = issued(private_key, store, target_environment="production")
    lease["lineage_recovery"] = recovery_binding()

    errors = verify_lease(lease, public_key=public_key, state_store=store, **production_expectations())
    assert any("signature does not verify" in error for error in errors), errors


def test_dropping_a_signed_binding_from_the_lease_fails_the_signature(keys, store) -> None:
    private_key, public_key = keys
    lease = issued(
        private_key, store, target_environment="production",
        lineage_recovery=recovery_binding(),
    )
    del lease["lineage_recovery"]

    errors = verify_lease(lease, public_key=public_key, state_store=store, **production_expectations())
    assert any("signature does not verify" in error for error in errors), errors


def _malformed_bindings() -> list[tuple[str, object, str]]:
    missing = recovery_binding()
    del missing["superseded_run_id"]
    return [
        ("not-object", ["lease-x"], "must be an object"),
        ("unknown-key", recovery_binding(note="extra"), "unknown keys ['note']"),
        ("missing-key", missing, "is missing ['superseded_run_id']"),
        ("incident", recovery_binding(incident="alfloop-dev/odayplus#1"), "incident must be"),
        ("lease-id", recovery_binding(superseded_lease_id="lease-x"), "superseded_lease_id must be"),
        (
            "manifest-digest",
            recovery_binding(superseded_manifest_digest="d" * 64),
            "superseded_manifest_digest must be",
        ),
        ("run-id-int", recovery_binding(superseded_run_id=46250084828), "superseded_run_id must be"),
        ("run-id-zero", recovery_binding(superseded_run_id="0"), "superseded_run_id must be"),
        (
            "target-digest-prefixed",
            recovery_binding(database_target_digest="sha256:" + "e" * 64),
            "database_target_digest must be",
        ),
        (
            "target-digest-upper",
            recovery_binding(database_target_digest="E" * 64),
            "database_target_digest must be",
        ),
        ("approval-empty", recovery_binding(approval_id=" "), "approval_id must be"),
    ]


@pytest.mark.parametrize(
    "case", range(len(_malformed_bindings())), ids=[name for name, _, _ in _malformed_bindings()]
)
def test_a_malformed_binding_refuses_issuance(keys, case) -> None:
    private_key, _ = keys
    _name, binding, fragment = _malformed_bindings()[case]
    with pytest.raises(LeaseIssuanceError) as excinfo:
        make_lease(private_key, target_environment="production", lineage_recovery=binding)
    assert any(fragment in error for error in excinfo.value.errors), excinfo.value.errors


def test_a_dev_lease_cannot_be_issued_a_binding(keys) -> None:
    private_key, _ = keys
    with pytest.raises(LeaseIssuanceError) as excinfo:
        make_lease(private_key, target_environment="dev", lineage_recovery=recovery_binding())
    assert any("not 'dev'" in error for error in excinfo.value.errors), excinfo.value.errors


def test_a_dev_lease_signed_with_a_binding_anyway_is_refused(keys, store) -> None:
    """The verifier enforces the environment rule even for a validly signed lease."""

    private_key, public_key = keys
    lease = make_lease(private_key, target_environment="dev")
    lease["lineage_recovery"] = recovery_binding()
    lease["signature"] = sign_lease(lease, private_key=private_key)
    store.record_issued(lease)

    errors = verify_lease(lease, public_key=public_key, state_store=store, **expectations())
    assert any("lease.lineage_recovery is accepted only on" in error for error in errors), errors


def test_the_receipt_states_the_lease_s_binding(keys, store) -> None:
    private_key, _ = keys
    lease = issued(
        private_key, store, target_environment="production",
        lineage_recovery=recovery_binding(),
    )
    receipt = build_receipt(lease, errors=[], admitted=False, verified_at=NOW, verifier="test")
    assert receipt["lineage_recovery"] == recovery_binding()
    ordinary = issued(private_key, store, target_environment="production")
    assert build_receipt(
        ordinary, errors=[], admitted=False, verified_at=NOW, verifier="test"
    )["lineage_recovery"] is None


@pytest.mark.parametrize("environment", ["staging", "production"])
def test_a_multi_lease_recovery_binding_is_signed_and_verified(keys, store, environment) -> None:
    private_key, public_key = keys
    binding = recovery_binding(
        superseded_leases=[
            {
                "lease_id": "lease-" + "a" * 32,
                "manifest_digest": "sha256:" + "1" * 64,
                "run_id": "46250084829",
            },
            {
                "lease_id": "lease-" + "b" * 32,
                "manifest_digest": "sha256:" + "1" * 64,
                "run_id": "46250084830",
            },
        ]
    )
    lease = issued(
        private_key, store, target_environment=environment, lineage_recovery=binding
    )
    assert lease["lineage_recovery"] == binding
    assert verify_lease(
        lease, public_key=public_key, state_store=store,
        **expectations(expected_environment=environment),
    ) == []

    lease["lineage_recovery"]["superseded_leases"][0]["run_id"] = "999"
    errors = verify_lease(
        lease, public_key=public_key, state_store=store,
        **expectations(expected_environment=environment),
    )
    assert any("signature does not verify" in error for error in errors), errors


def _malformed_multi_lease_bindings() -> list[tuple[str, object, str]]:
    valid_extra = {
        "lease_id": "lease-" + "a" * 32,
        "manifest_digest": "sha256:" + "1" * 64,
        "run_id": "46250084829",
    }
    return [
        ("empty-list", recovery_binding(superseded_leases=[]), "superseded_leases must be a non-empty list"),
        ("not-list", recovery_binding(superseded_leases="lease-x"), "superseded_leases must be a non-empty list"),
        ("item-not-object", recovery_binding(superseded_leases=["lease-x"]), "superseded_leases[0] must be an object"),
        (
            "item-missing-key",
            recovery_binding(superseded_leases=[{"lease_id": valid_extra["lease_id"], "manifest_digest": valid_extra["manifest_digest"]}]),
            "superseded_leases[0] is missing ['run_id']",
        ),
        (
            "item-unknown-key",
            recovery_binding(superseded_leases=[{**valid_extra, "note": "extra"}]),
            "superseded_leases[0] carries unknown keys ['note']",
        ),
        (
            "item-bad-lease-id",
            recovery_binding(superseded_leases=[{**valid_extra, "lease_id": "lease-bad"}]),
            "superseded_leases[0].lease_id must be",
        ),
        (
            "item-bad-digest",
            recovery_binding(superseded_leases=[{**valid_extra, "manifest_digest": "1" * 64}]),
            "superseded_leases[0].manifest_digest must be",
        ),
        (
            "item-bad-run-id",
            recovery_binding(superseded_leases=[{**valid_extra, "run_id": "0"}]),
            "superseded_leases[0].run_id must be",
        ),
        (
            "duplicate-primary",
            recovery_binding(superseded_leases=[{**valid_extra, "lease_id": "lease-" + "c" * 32}]),
            "duplicates superseded lease",
        ),
        (
            "duplicate-extra",
            recovery_binding(superseded_leases=[valid_extra, dict(valid_extra, run_id="46250084830")]),
            "duplicates superseded lease",
        ),
    ]


@pytest.mark.parametrize(
    "case",
    range(len(_malformed_multi_lease_bindings())),
    ids=[name for name, _, _ in _malformed_multi_lease_bindings()],
)
def test_malformed_superseded_leases_refuses_issuance(keys, case) -> None:
    private_key, _ = keys
    _name, binding, fragment = _malformed_multi_lease_bindings()[case]
    with pytest.raises(LeaseIssuanceError) as excinfo:
        make_lease(private_key, target_environment="production", lineage_recovery=binding)
    assert any(fragment in error for error in excinfo.value.errors), excinfo.value.errors


@pytest.mark.parametrize("call", ["listdir", "scandir"])
def test_a_failed_listing_is_never_an_empty_history(tmp_path, keys, monkeypatch, call) -> None:
    """Whichever call really enumerates the store, its failure must not read as no leases."""
    store = LeaseStateStore(tmp_path)
    store.record_issued(make_lease(keys[0]))
    complete, native, failed = store.list_records(), getattr(os, call), []

    def denied(path=".", *args):
        if Path(path) != tmp_path:
            return native(path, *args)
        failed.append(path)
        raise PermissionError(13, "test-only-denied")

    monkeypatch.setattr(os, call, denied)
    try:
        assert store.list_records() == complete and not failed
    except LeaseStateError as exc:
        assert failed and "incomplete lease history" in str(exc) and "test-only-denied" not in str(exc)


@pytest.mark.parametrize("backend", ["local", "gcs"])
def test_a_listing_reports_the_key_a_record_is_stored_under(keys, store, gcs_store, backend) -> None:
    """Not the id the record claims, and nothing of it reaches the record itself."""
    if backend == "gcs":
        store = gcs_store[0]
    lease = issued(keys[0], store)
    record, elsewhere = store.get(lease["lease_id"]), "lease-" + "e" * 32
    if backend == "local":
        store._path(elsewhere).write_text(json.dumps(record), encoding="utf-8")
    else:
        store._remote._blob(elsewhere).upload_from_string(json.dumps(record), if_generation_match=0)
    assert sorted(store.list_keyed_records(), key=lambda row: row[0]) == sorted(
        [(lease["lease_id"], record), (elsewhere, record)], key=lambda row: row[0])
    assert store.list_records() == [record, record] == store.find_leases_for_task(lease["task_id"])


@pytest.mark.parametrize("damage", ["not_a_directory", "symlink_loop"])
def test_a_direct_read_failure_is_not_a_missing_record(tmp_path, damage) -> None:
    lease_id = "lease-" + "a" * 32
    store = LeaseStateStore(tmp_path / "state")
    assert store.get(lease_id) is None
    if damage == "symlink_loop":
        store._path(lease_id).symlink_to(store._path(lease_id))
    else:
        (tmp_path / "state").rmdir()
        (tmp_path / "state").write_text("not a directory")
    with pytest.raises(LeaseStateError, match="unreadable"):
        store.get(lease_id)


@pytest.mark.parametrize(
    ("uri", "require_prefix", "expected"),
    [
        ("gs://bucket/leases", True, ("bucket", "leases")),
        ("gs://bucket/leases/", True, ("bucket", "leases")),
        ("gs://bucket//leases///", True, ("bucket", "leases")),
        ("gs://bucket/leases?env=staging", True, ("bucket", "leases")),
        ("gs://bucket/leases#staging", True, ("bucket", "leases")),
        ("gs://bucket/leases?env=staging#frag", True, ("bucket", "leases")),
        ("gs://bucket", False, ("bucket", "")),
        ("gs://bucket/", False, ("bucket", "")),
        ("gs://bucket/?env=staging", False, ("bucket", "")),
        ("gs://bucket/#staging", False, ("bucket", "")),
    ],
)
def test_parse_gcs_state_uri_matches_backend_semantics(uri, require_prefix, expected) -> None:
    from delivery_toolchain.release.release_lease import parse_gcs_state_uri

    assert parse_gcs_state_uri(uri, require_prefix=require_prefix) == expected


@pytest.mark.parametrize(
    "uri",
    [
        "gs://bucket",
        "gs://bucket/",
        "gs://bucket///",
        "gs://bucket?env=staging",
        "gs://bucket/#staging",
        "gs:///leases",
        "https://bucket/leases",
        "/tmp/local/leases",
        "",
        "GS://bucket/leases",
        "Gs://bucket/leases",
        "gs:bucket/leases",
        "GS:bucket/leases",
        "gs://[bad/leases",
        "GS://[bad/leases",
        "gs://[::1]/leases",
        "gs://user@bucket/leases",
        "gs://bucket:443/leases",
        "gs://BADBUCKET/leases",
    ],
)
def test_parse_gcs_state_uri_rejects_invalid_or_prefixless_uri(uri) -> None:
    from delivery_toolchain.release.release_lease import parse_gcs_state_uri

    with pytest.raises(LeaseStateError):
        parse_gcs_state_uri(uri, require_prefix=True)


@pytest.mark.parametrize(
    "uri",
    [
        "GS://bucket/leases",
        "Gs://bucket/leases",
        "gs:bucket/leases",
        "GS:bucket/leases",
        "gs://[bad/leases",
        "GS://[bad/leases",
        "gs://[::1]/leases",
        "gs://user@bucket/leases",
        "gs://bucket:443/leases",
        "gs://BADBUCKET/leases",
    ],
)
def test_lease_state_store_never_falls_back_to_local_for_invalid_or_uppercase_gcs_uri(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, uri: str,
) -> None:
    monkeypatch.chdir(tmp_path)
    with pytest.raises(LeaseStateError):
        LeaseStateStore(uri, require_existing=False)
    assert list(tmp_path.iterdir()) == []


def test_gcs_store_directory_uses_canonical_parsed_uri(monkeypatch) -> None:
    from unittest.mock import Mock

    from google.cloud import storage

    client = Mock()
    monkeypatch.setattr(storage, "Client", Mock(return_value=client))
    store = LeaseStateStore("gs://unit-test//leases///?env=staging#frag")
    assert store.directory == "gs://unit-test/leases"
    assert store._remote._bucket_name == "unit-test"
    assert store._remote._prefix == "leases"


def test_signed_dispatch_binding_fields_verify_and_resist_tampering(keys, store) -> None:
    private_key, public_key = keys
    dispatch_sha = "d" * 40
    lease = issued(
        private_key,
        store,
        github_repository="example/odayplus",
        dispatch_ref="release/staging",
        dispatch_ref_sha=dispatch_sha,
    )
    for field in ("github_repository", "dispatch_ref", "dispatch_ref_sha"):
        assert field in canonical_payload(lease)

    # Exact match verifies and consumes once; replay fails.
    admitted, errors, receipt = admit_and_consume(
        lease,
        public_key=public_key,
        state_store=store,
        consumed_by="run-1",
        expected_github_repository="example/odayplus",
        expected_dispatch_ref="release/staging",
        expected_dispatch_ref_sha=dispatch_sha,
        **expectations(),
    )
    assert admitted and errors == []
    assert receipt["github_repository"] == "example/odayplus"
    assert receipt["dispatch_ref"] == "release/staging"
    assert receipt["dispatch_ref_sha"] == dispatch_sha
    replayed, _, _ = admit_and_consume(
        lease,
        public_key=public_key,
        state_store=store,
        consumed_by="run-2",
        expected_github_repository="example/odayplus",
        expected_dispatch_ref="release/staging",
        expected_dispatch_ref_sha=dispatch_sha,
        **expectations(),
    )
    assert not replayed


@pytest.mark.parametrize(
    ("override", "fragment"),
    [
        ({"expected_github_repository": "other/repo"}, "lease.github_repository"),
        ({"expected_dispatch_ref": "release/production"}, "lease.dispatch_ref"),
        ({"expected_dispatch_ref_sha": "f" * 40}, "lease.dispatch_ref_sha"),
    ],
)
def test_dispatch_binding_mismatch_fails_closed_without_consumption(
    keys, store, override, fragment
) -> None:
    private_key, public_key = keys
    dispatch_sha = "d" * 40
    lease = issued(
        private_key,
        store,
        github_repository="example/odayplus",
        dispatch_ref="release/staging",
        dispatch_ref_sha=dispatch_sha,
    )
    base = {
        "expected_github_repository": "example/odayplus",
        "expected_dispatch_ref": "release/staging",
        "expected_dispatch_ref_sha": dispatch_sha,
        **override,
    }
    admitted, errors, _ = admit_and_consume(
        lease,
        public_key=public_key,
        state_store=store,
        consumed_by="run-1",
        **base,
        **expectations(),
    )
    assert not admitted
    assert any(fragment in error for error in errors), errors
    assert store.get(lease["lease_id"])["state"] == STATE_ISSUED


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("github_repository", "other/repo"),
        ("dispatch_ref", "release/other"),
        ("dispatch_ref_sha", "f" * 40),
    ],
)
def test_tampering_with_dispatch_binding_fails_signature(keys, store, field, value) -> None:
    private_key, public_key = keys
    lease = issued(
        private_key,
        store,
        github_repository="example/odayplus",
        dispatch_ref="release/staging",
        dispatch_ref_sha="d" * 40,
    )
    tampered = dict(lease, **{field: value})
    errors = verify_lease(tampered, public_key=public_key, state_store=store, **expectations())
    assert any("signature does not verify" in error for error in errors)


@pytest.mark.parametrize(
    ("kwargs", "fragment"),
    [
        ({"github_repository": "invalid-repo"}, "github_repository"),
        ({"dispatch_ref": "a" * 40}, "dispatch_ref"),
        ({"dispatch_ref": "bad ref"}, "dispatch_ref"),
        ({"dispatch_ref_sha": "not-a-sha"}, "dispatch_ref_sha"),
    ],
)
def test_malformed_dispatch_binding_refused_at_issuance(keys, kwargs, fragment) -> None:
    private_key, _ = keys
    with pytest.raises(LeaseIssuanceError) as excinfo:
        make_lease(private_key, **kwargs)
    assert any(fragment in error for error in excinfo.value.errors), excinfo.value.errors


def test_build_receipt_omits_dispatch_binding_keys_for_legacy_leases() -> None:
    receipt = build_receipt(
        {},
        errors=[],
        admitted=False,
        verified_at=NOW,
        verifier="test",
    )
    for field in ("github_repository", "dispatch_ref", "dispatch_ref_sha"):
        assert field not in receipt


@pytest.mark.parametrize(
    "kwargs",
    [
        {"github_repository": "example/odayplus"},
        {"dispatch_ref": "release/staging"},
        {"dispatch_ref_sha": "d" * 40},
        {"github_repository": "example/odayplus", "dispatch_ref": "release/staging"},
        {"github_repository": "example/odayplus", "dispatch_ref_sha": "d" * 40},
        {"dispatch_ref": "release/staging", "dispatch_ref_sha": "d" * 40},
    ],
)
def test_partial_dispatch_binding_is_refused_at_build_and_verify(keys, store, kwargs) -> None:
    private_key, public_key = keys
    with pytest.raises(LeaseIssuanceError):
        make_lease(private_key, **kwargs)

    # Also verify a partial lease signed directly bypasses nothing at verify time.
    from delivery_toolchain.release.release_lease import sign_lease

    lease = make_lease(private_key)
    lease.update(kwargs)
    lease["signature"] = sign_lease(lease, private_key=private_key)
    store.record_issued(lease)
    errors = verify_lease(lease, public_key=public_key, state_store=store, **expectations())
    assert any(
        field in error
        for error in errors
        for field in ("lease.github_repository", "lease.dispatch_ref", "lease.dispatch_ref_sha")
    ), errors
