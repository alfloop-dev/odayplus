"""Upgrade and late-I/O regressions through the real Supervisor entrypoint."""

import copy
import json
from datetime import datetime, timedelta
from pathlib import Path

import pytest
import release_lease_integration as bridge
import test_release_lease_integration as integration_tests
from test_release_lease_integration import (
    _HISTORICAL_CORRUPTED,
    _PATHS,
    CANDIDATE_SHA,
    DEPENDENCY_ID,
    NOW,
    RUN_ID,
    TASK_ID,
    _approve,
    _assert_settled,
    _count_revocations,
    _interrupt_issuance,
    _lease_for,
    _read_status,
)

from delivery_toolchain.release import release_lease as native_lease
from delivery_toolchain.release.release_lease import LeaseStateStore, build_lease

# Reuse the existing entrypoint/transport fixtures; do not maintain a second
# imitation of the native stores or Supervisor's external I/O.
harness = integration_tests.harness
default_entry = integration_tests.default_entry
isolated_native_store = integration_tests.isolated_native_store
_UNKNOWN_STATE = bridge._UNKNOWN_LEASE_STATE


@pytest.fixture
def historical_writer_output(harness: dict, monkeypatch: pytest.MonkeyPatch) -> dict:
    """Frozen outputs of the real writers, not current receipts with fields deleted.

    Refs and generation provenance accompany the fixture. The key is a fixed
    synthetic test seed, unrelated to any deployed key or material.
    """
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

    fixture = json.loads((Path(__file__).resolve().parents[1] /
                          "tests/release/fixtures/historical_issuance_v1.json").read_text())
    key = Ed25519PrivateKey.from_private_bytes(bytes(range(32)))
    harness["private_key"] = key
    harness["private_pem"] = key.private_bytes(serialization.Encoding.PEM,
                                               serialization.PrivateFormat.PKCS8,
                                               serialization.NoEncryption())
    harness["public_pem"] = key.public_key().public_bytes(serialization.Encoding.PEM,
                                                        serialization.PublicFormat.SubjectPublicKeyInfo)
    monkeypatch.setenv("ODP_RELEASE_LEASE_PUBLIC_KEY", harness["public_pem"].decode())
    return fixture


@pytest.mark.parametrize("path", _PATHS)
@pytest.mark.parametrize("where", ["current", "history", "other_task", "archive"])
@pytest.mark.parametrize("shape", ["missing_nonce", "pre_lineage_empty", "pre_lineage_full"])
def test_historical_writer_receipts_survive_upgrade(
    harness: dict, default_entry: dict, isolated_native_store, historical_writer_output: dict,
    path: str, where: str, shape: str,
) -> None:
    store, _, _ = isolated_native_store
    fixture = historical_writer_output
    other_task = where in ("other_task", "archive")
    entry = fixture[("other_" if other_task else "") + shape]
    assert "reservation_not_attempted" not in entry["receipt"]
    if shape.startswith("pre_lineage"):
        assert "lineage_recovery" not in entry["receipt"]
    if shape == "pre_lineage_full":
        store.record_issued(fixture["other_lease" if other_task else "lease"], issued_by=bridge.ISSUER_NAME)
    status = _read_status(harness)
    owner = status["tasks"][1] if where in ("current", "history") else {"id": entry["task_id"]}
    owner[bridge.ISSUANCE_HISTORY_FIELD if where == "history" else bridge.ISSUANCE_FIELD] = (
        [entry] if where == "history" else entry
    )
    if where == "other_task":
        status["tasks"].append(owner)
    elif where == "archive":
        archive = harness["root"] / "ai-task-archive/tasks"
        archive.mkdir(parents=True)
        (archive / "historical.json").write_text(json.dumps({"task": owner}))
    harness["status_path"].write_text(json.dumps(status))
    later = NOW + timedelta(hours=2)
    request = _approve(harness, "after-upgrade", later)
    if path == "recovery":
        _interrupt_issuance(harness, request, later)
        _lease_for(harness, request, later)
    _assert_settled(harness, default_entry, now=later, expected=None,
                    calls=["dispatch"] if path == "recovery" else ["secret", "dispatch"])
    if where in ("current", "history"):
        assert entry in _read_status(harness)["tasks"][1][bridge.ISSUANCE_HISTORY_FIELD]


@pytest.mark.parametrize("path", _PATHS)
@pytest.mark.parametrize("where", ["same_task", "other_task", "archive"])
@pytest.mark.parametrize("field", ["approval_nonce_digest", "request_fingerprint", "approval_id", "candidate_sha"])
def test_full_native_receipt_inner_and_outer_identity_cannot_disagree(
    harness: dict, default_entry: dict, isolated_native_store, historical_writer_output: dict,
    path: str, where: str, field: str,
) -> None:
    store, _, _ = isolated_native_store
    request = _approve(harness, "new", NOW)
    if path == "recovery":
        _lease_for(harness, request, NOW)
        _interrupt_issuance(harness, request, NOW)
    entry = copy.deepcopy(historical_writer_output["pre_lineage_full"])
    entry[field] = {"approval_nonce_digest": bridge._safe_digest(request["nonce"]),
                    "request_fingerprint": bridge.request_fingerprint(TASK_ID, request),
                    "approval_id": request["approval_id"], "candidate_sha": "a" * 40}[field]
    status = _read_status(harness)
    owner = status["tasks"][1] if where == "same_task" else {"id": "HISTORICAL-TASK"}
    owner[bridge.ISSUANCE_HISTORY_FIELD] = [entry]
    if where == "other_task":
        status["tasks"].append(owner)
    elif where == "archive":
        archive = harness["root"] / "ai-task-archive/tasks"
        archive.mkdir(parents=True)
        (archive / "historical.json").write_text(json.dumps({"task": owner}))
    harness["status_path"].write_text(json.dumps(status))
    before = store.list_records()
    assert default_entry["run"]()
    assert default_entry["calls"] == [] and store.list_records() == before
    assert not default_entry["run"]()
    assert store.list_records() == before
    if where == "same_task":
        assert _read_status(harness)["tasks"][1][bridge.ISSUANCE_HISTORY_FIELD] == [entry]
    else:
        assert _read_status(harness)["tasks"][1][bridge.ISSUANCE_FIELD]["receipt"]["errors"] == [_HISTORICAL_CORRUPTED]


@pytest.mark.parametrize("change", ["withdrawn", "reservation", "decision", "build", "manifest"])
def test_empty_store_first_issuance_revalidates_after_remote_ref(
    harness: dict, default_entry: dict, isolated_native_store, monkeypatch: pytest.MonkeyPatch, change: str,
) -> None:
    store, _, _ = isolated_native_store
    _approve(harness, "a", NOW)
    assert store.list_records() == []
    original_run = bridge.subprocess.run
    native_issue = store.record_issued
    writes, fired, competing = [], [], []

    def record_issued(*args, **kwargs):
        writes.append(True)
        return native_issue(*args, **kwargs)

    def external_run(command, **kwargs):
        result = original_run(command, **kwargs)
        if command[:2] == ["git", "ls-remote"] and "secret" in default_entry["calls"] and not fired:
            fired.append(True)
            assert store.list_records() == []
            status = _read_status(harness)
            if change == "withdrawn":
                status["tasks"][1][bridge.REQUEST_FIELD]["status"] = "withdrawn"
            elif change == "reservation":
                status["tasks"][1][bridge.ISSUANCE_FIELD]["receipt"]["lease_id"] = "lease-" + "9" * 32
                competing.append(copy.deepcopy(status))
            else:
                filename = "RELEASE_GATE_REGISTRY.json"
                data = copy.deepcopy(harness["registry"])
                if change == "decision":
                    data["release"]["decision"] = "no-go"
                elif change == "build":
                    data["candidate_rebind"]["build_run"]["run_id"] = int(RUN_ID) + 1
                else:
                    filename, data = "RELEASE_MANIFEST.json", dict(harness["manifest"], release_id="changed-after-ref")
                (harness["root"] / "docs/evidence/gates" / filename).write_text(json.dumps(data))
            harness["status_path"].write_text(json.dumps(status))
        return result

    monkeypatch.setattr(store, "record_issued", record_issued)
    monkeypatch.setattr(bridge.subprocess, "run", external_run)
    assert default_entry["run"]()
    assert fired and not writes and store.list_records() == []
    assert default_entry["calls"] == ["secret"]
    if competing:
        assert _read_status(harness) == competing[0]
        default_entry["run"]()
        assert _read_status(harness)["tasks"][1][bridge.ISSUANCE_FIELD]["receipt"]["lease_id"] == "lease-" + "9" * 32
    assert not default_entry["run"]()
    assert not writes and store.list_records() == [] and default_entry["calls"] == ["secret"]


@pytest.mark.parametrize("path", _PATHS)
@pytest.mark.parametrize("change", ["unknown_history", "unknown_pointer", "unreadable_archive", "own_unknown", "own_signature"])
def test_final_durable_read_reconciles_history_without_speculative_cleanup(
    harness: dict, default_entry: dict, isolated_native_store, monkeypatch: pytest.MonkeyPatch,
    path: str, change: str,
) -> None:
    store, replace, _ = isolated_native_store
    request = _approve(harness, "a", NOW)
    if path == "recovery":
        _lease_for(harness, request, NOW)
        _interrupt_issuance(harness, request, NOW)
    prior_request = dict(request, approval_id="approval-other", nonce="nonce-other")
    prior = build_lease(task_id=TASK_ID, release_id=harness["manifest"]["release_id"],
                        candidate_sha=CANDIDATE_SHA, manifest_digest=request["manifest_digest"],
                        target_environment="dev", private_key=harness["private_key"], issued_at=NOW,
                        request_fingerprint=bridge.request_fingerprint(TASK_ID, prior_request),
                        approval_id=prior_request["approval_id"], approval_nonce_digest=bridge._safe_digest(prior_request["nonce"]))
    # Prepare native competing data off the live test store, then introduce it
    # only at the final read, AFTER the invocation's initial reconciliation.
    scratch_store = LeaseStateStore(harness["root"] / "competitor-state")
    prior_row = scratch_store.record_issued(prior, issued_by=bridge.ISSUER_NAME)
    prior_row["state"] = "unknown"
    entry = bridge._issuance_record(state="dispatched", task_id=TASK_ID, request=prior_request,
                                    fingerprint=bridge.request_fingerprint(TASK_ID, prior_request),
                                    settings=harness["config"]["release_lease_issuer"],
                                    receipt=bridge._receipt(prior, errors=[], issued_at=NOW), updated_at=NOW)
    if change == "unknown_pointer":
        entry["state"] = "blocked"
        entry["receipt"] = bridge._receipt(None, errors=["durable lease lookup failed"], issued_at=NOW)
        entry["receipt"]["lease_id"] = prior["lease_id"]
    original_get = store.get
    fired, competing, owned_ids = [], [], []
    revoked = _count_revocations(harness, monkeypatch)

    def get(lease_id):
        row = original_get(lease_id)
        status = _read_status(harness)
        task = status["tasks"][1]
        if not fired and task.get(bridge.ISSUANCE_FIELD, {}).get("state") == "issued":
            fired.append(True)
            owned_ids.append(lease_id)
            if change.startswith("own_"):
                row = copy.deepcopy(row)
                if change == "own_unknown":
                    row["state"] = "unknown"
                else:
                    row["lease"]["signature"]["value"] = "00" * 64
                replace(lease_id, row)
                competing.append(copy.deepcopy(row))
            elif change == "unreadable_archive":
                archive = harness["root"] / "ai-task-archive/tasks"
                archive.mkdir(parents=True)
                (archive / "unreadable.json").write_bytes(b"\xff\xfe")
            else:
                task.setdefault(bridge.ISSUANCE_HISTORY_FIELD, []).append(entry)
                harness["status_path"].write_text(json.dumps(status))
                if change == "unknown_history":
                    replace(prior["lease_id"], prior_row)
        return row

    monkeypatch.setattr(store, "get", get)
    assert default_entry["run"]()
    assert fired and not revoked and "dispatch" not in default_entry["calls"]
    task = _read_status(harness)["tasks"][1]
    assert task[bridge.ISSUANCE_FIELD]["state"] == "blocked"
    errors = task[bridge.ISSUANCE_FIELD]["receipt"]["errors"]
    assert ("release archive contains an unreadable task snapshot" if change == "unreadable_archive"
            else _UNKNOWN_STATE if change in ("unknown_history", "own_unknown")
            else _HISTORICAL_CORRUPTED) in errors
    if change in ("unknown_pointer", "unknown_history"):
        assert task[bridge.ISSUANCE_HISTORY_FIELD] == [entry]
    if change == "unknown_history":
        assert store.get(prior["lease_id"]) == prior_row
    own_row = store.get(owned_ids[0])
    assert own_row["state"] == ("unknown" if change == "own_unknown" else "issued")
    if competing:
        assert own_row == competing[0]
    settled = store.list_records(), harness["status_path"].read_bytes()
    assert not default_entry["run"]()
    assert not revoked and (store.list_records(), harness["status_path"].read_bytes()) == settled
    assert default_entry["calls"] == (["secret"] if path == "fresh" else [])


@pytest.mark.parametrize("path", _PATHS)
def test_non_utf8_required_archived_dependency_is_terminally_refused(
    harness: dict, default_entry: dict, isolated_native_store, path: str,
) -> None:
    request = _approve(harness, "a", NOW)
    if path == "recovery":
        _lease_for(harness, request, NOW)
        _interrupt_issuance(harness, request, NOW)
    status = _read_status(harness)
    status["tasks"][0] = {"id": "UNRELATED-DONE-TASK", "status": "done"}
    harness["status_path"].write_text(json.dumps(status))
    from task_archive import archive_task_path
    archive = harness["root"] / "ai-task-archive/tasks"
    archive.mkdir(parents=True)
    (archive / archive_task_path(DEPENDENCY_ID).name).write_bytes(b"\xff\xfe")
    expected = ["release archive contains an unreadable task snapshot"]
    if path == "recovery":
        expected.append("required dependency expected 'done'")
    _assert_settled(harness, default_entry, now=NOW, expected=expected, calls=[])


@pytest.mark.parametrize("path", _PATHS)
def test_native_consumption_wait_can_cross_expiry_before_terminal_stamp(
    harness: dict, default_entry: dict, isolated_native_store, monkeypatch: pytest.MonkeyPatch, path: str,
) -> None:
    store, _, _ = isolated_native_store
    _approve(harness, "a", NOW)
    assert default_entry["run"]()
    lease = default_entry["dispatched"][0]
    delayed = NOW + timedelta(minutes=8)
    armed, fired = [], []
    consume = store.consume

    def begin_consumption(*args, **kwargs):
        armed.append(True)
        return consume(*args, **kwargs)

    monkeypatch.setattr(store, "consume", begin_consumption)
    if store._remote is None:
        flock = native_lease.fcntl.flock

        def delayed_lock(fd, operation):
            result = flock(fd, operation)
            if armed and not fired and operation == native_lease.fcntl.LOCK_EX:
                fired.append(True)
                harness["store_clock"][0] = delayed
            return result

        monkeypatch.setattr(native_lease.fcntl, "flock", delayed_lock)
    else:
        read = store._remote._read

        def delayed_read(lease_id):
            row = read(lease_id)
            if armed and not fired:
                fired.append(True)
                harness["store_clock"][0] = delayed
            return row

        monkeypatch.setattr(store._remote, "_read", delayed_read)
    admitted, errors, receipt = native_lease.admit_and_consume(
        lease, public_key=harness["private_key"].public_key(), state_store=store,
        consumed_by="test-runner", now=NOW,
    )
    assert fired and admitted and errors == []
    assert datetime.fromisoformat(receipt["consumed_at"]) == delayed
    assert datetime.fromisoformat(receipt["verified_at"]) == NOW
    # The actual verification deadline is NOT relaxed by recognizing this
    # native terminal stamp: an already-expired authorization still refuses.
    assert any(error.startswith("lease expired at ") for error in native_lease.verify_lease(
        lease, public_key=harness["private_key"].public_key(), state_store=store, now=delayed,
    ))
    request = _approve(harness, "after-consumption", delayed)
    if path == "recovery":
        _interrupt_issuance(harness, request, delayed)
        _lease_for(harness, request, delayed)
    _assert_settled(harness, default_entry, now=delayed, expected=None,
                    calls=["dispatch"] if path == "recovery" else ["secret", "dispatch"])
