"""Upgrade and late-I/O regressions through the real Supervisor entrypoint."""

import copy
import json
import os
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
@pytest.fixture
def harness(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> dict:
    fixture = integration_tests.harness.__wrapped__(tmp_path, monkeypatch)
    # Use the real Supervisor revision-CAS callback. Only its external status
    # synchronization is isolated; all snapshots remain under this tmp_path.
    supervisor = integration_tests.supervisor
    monkeypatch.setattr(supervisor, "sync_status_pipeline", lambda config: True)
    fixture["commit"] = supervisor.commit_canonical_task_transition
    return fixture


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
    # Captured by executing origin/dev b1a6430c and dd3bbd66's unmodified
    # integration/native writers with that same synthetic seed. Keep complete
    # old shapes: do not make them by deleting fields from current receipts.
    fixture.update(json.loads(r'''{
"early_empty":{"schema_version":1,"state":"blocked","task_id":"ODP-RELEASE-DEPLOY-001","request_fingerprint":"sha256:ea4ed9a5e7a6ec5d4e3dad22889f8d6cb6cb4f0629b64f81893daaa9cc9dc710","approval_id":"approval-20260904-001","approval_nonce_digest":"sha256:bcfc49017ae50db11060fd044d49f0e8356d388f041412f9fd77fcd5722da8a7","candidate_sha":"eeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeee","manifest_digest":"sha256:208a26e481cab14a44cbee57a65d3f31fd280e9a420e8be961f83979f14004ca","target_environment":"dev","manifest_run_id":"33003734045","secret_reference":"projects/999999999999/secrets/test-release-lease-key","state_uri":"gs://unit-test-existing-bucket/release-leases","workflow":".github/workflows/deploy-dev.yml","dispatch_ref":"dev","dispatch_ref_sha":null,"updated_at":"2026-09-04T12:00:00+00:00","receipt":{"schema_version":1,"verifier":".orchestrator/release_lease.py","verified_at":"2026-09-04T12:00:00+00:00","admitted":false,"lease_id":null,"task_id":null,"release_id":null,"candidate_sha":null,"manifest_digest":null,"target_environment":null,"allowed_action":null,"issued_at":null,"expires_at":null,"signature_key_id":null,"nonce_digest":null,"signature_digest":null,"consumed_at":null,"errors":["Secret Manager signing key is unavailable"],"event":"lease_issue_blocked"}},
"early_full":{"schema_version":1,"state":"dispatched","task_id":"ODP-RELEASE-DEPLOY-001","request_fingerprint":"sha256:ea4ed9a5e7a6ec5d4e3dad22889f8d6cb6cb4f0629b64f81893daaa9cc9dc710","approval_id":"approval-20260904-001","approval_nonce_digest":"sha256:bcfc49017ae50db11060fd044d49f0e8356d388f041412f9fd77fcd5722da8a7","candidate_sha":"eeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeee","manifest_digest":"sha256:208a26e481cab14a44cbee57a65d3f31fd280e9a420e8be961f83979f14004ca","target_environment":"dev","manifest_run_id":"33003734045","secret_reference":"projects/999999999999/secrets/test-release-lease-key","state_uri":"gs://unit-test-existing-bucket/release-leases","workflow":".github/workflows/deploy-dev.yml","dispatch_ref":"dev","dispatch_ref_sha":null,"updated_at":"2026-09-04T12:00:00+00:00","receipt":{"schema_version":1,"verifier":".orchestrator/release_lease.py","verified_at":"2026-09-04T12:00:00+00:00","admitted":true,"lease_id":"lease-22222222222222222222222222222222","task_id":"ODP-RELEASE-DEPLOY-001","release_id":"odp-20260904-001","candidate_sha":"eeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeee","manifest_digest":"sha256:208a26e481cab14a44cbee57a65d3f31fd280e9a420e8be961f83979f14004ca","target_environment":"dev","allowed_action":"deploy","issued_at":"2026-09-04T12:00:00+00:00","expires_at":"2026-09-04T12:05:00+00:00","signature_key_id":"ed25519:56475aa75463474c0285df5dbf2bcab7","nonce_digest":"sha256:8a83665f3798727f14f92ad0e6c99fdab08ee731d6cd644c131223fd2f4fed2a","signature_digest":"sha256:7d1d70ac363fe0faca12511d124ecbd96c6c509e43195640a11b3096e3018545","consumed_at":null,"errors":[],"event":"lease_issued"},"dispatch":"accepted"},
"early_record":{"lease_id":"lease-22222222222222222222222222222222","state":"issued","issued_at":"2026-09-04T12:00:00+00:00","issued_by":".orchestrator/release_lease.py","expires_at":"2026-09-04T12:05:00+00:00","consumed_at":null,"consumed_by":null,"revoked_at":null,"revoked_reason":null,"lease":{"schema_version":1,"lease_id":"lease-22222222222222222222222222222222","task_id":"ODP-RELEASE-DEPLOY-001","release_id":"odp-20260904-001","candidate_sha":"eeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeee","manifest_digest":"sha256:208a26e481cab14a44cbee57a65d3f31fd280e9a420e8be961f83979f14004ca","target_environment":"dev","allowed_action":"deploy","issued_at":"2026-09-04T12:00:00+00:00","expires_at":"2026-09-04T12:05:00+00:00","nonce":"11111111111111111111111111111111","signature":{"algorithm":"ed25519","key_id":"ed25519:56475aa75463474c0285df5dbf2bcab7","value":"1b88c9f5f38cd0a559bb515186580bb666d9ffdbf23e07fa3bbe8d8ff39d9003c0950a015ecb42abf52a2df9657de85b4c426a7634bfdba19c5aa5a20ef53204"}}},
"unknown_issuance":{"schema_version":1,"state":"blocked","task_id":"ODP-RELEASE-DEPLOY-001","request_fingerprint":"sha256:ea4ed9a5e7a6ec5d4e3dad22889f8d6cb6cb4f0629b64f81893daaa9cc9dc710","approval_id":"approval-20260904-001","approval_nonce_digest":"sha256:bcfc49017ae50db11060fd044d49f0e8356d388f041412f9fd77fcd5722da8a7","candidate_sha":"eeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeee","manifest_digest":"sha256:208a26e481cab14a44cbee57a65d3f31fd280e9a420e8be961f83979f14004ca","target_environment":"dev","manifest_run_id":"33003734045","secret_reference":"projects/999999999999/secrets/test-release-lease-key","state_uri":"gs://unit-test-existing-bucket/release-leases","workflow":".github/workflows/deploy-dev.yml","dispatch_ref":"dev","dispatch_ref_sha":"eeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeee","updated_at":"2026-09-04T12:00:00+00:00","receipt":{"schema_version":1,"verifier":".orchestrator/release_lease.py","verified_at":"2026-09-04T12:00:00+00:00","admitted":false,"lease_id":null,"task_id":null,"release_id":null,"candidate_sha":null,"manifest_digest":null,"target_environment":null,"allowed_action":null,"issued_at":null,"expires_at":null,"request_fingerprint":null,"approval_id":null,"approval_nonce_digest":null,"lineage_recovery":null,"signature_key_id":null,"nonce_digest":null,"signature_digest":null,"consumed_at":null,"errors":["issuing reservation has no durable lease record"],"event":"lease_issue_blocked","dispatch_ref":"dev","dispatch_ref_sha":"eeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeee"}}
}'''))
    # The same capture run also executed those writers for OTHER-RELEASE-TASK.
    # Share only byte-identical frozen fields; these literal deltas are captured
    # outputs too (including the different signed bytes), not current signing.
    other_identity = {"task_id": "OTHER-RELEASE-TASK", "request_fingerprint":
                      "sha256:a92311e137c3267576f259e5ccfa0148e574c5d76d681fb92a9e12234f48367f"}
    fixture["other_early_empty"] = dict(fixture["early_empty"], **other_identity)
    fixture["other_early_full"] = dict(fixture["early_full"], **other_identity, receipt=dict(
        fixture["early_full"]["receipt"], task_id="OTHER-RELEASE-TASK",
        lease_id="lease-44444444444444444444444444444444",
        nonce_digest="sha256:deb0e38ced1e41de6f92e70e80c418d2d356afaaa99e26f5939dbc7d3ef4772a",
        signature_digest="sha256:26127b43e3b652214b5d6a1cf6f4623ce56a11e099bc403f87e5f05cd646b794",
    ))
    early_lease = fixture["early_record"]["lease"]
    other_lease = dict(early_lease, task_id="OTHER-RELEASE-TASK", lease_id="lease-44444444444444444444444444444444",
                       nonce="33333333333333333333333333333333", signature=dict(early_lease["signature"], value=
                       "ba2386af73e67d9b6d194f0d3a5d5ae3a7a38895f693ed8fe0af76a895ebb6ed4ffd6ae9c166cb41ddcd32fb6b088590209087da277420a2254840a89aa21602"))
    fixture["other_early_record"] = dict(fixture["early_record"], lease_id=other_lease["lease_id"], lease=other_lease)
    return fixture


@pytest.mark.parametrize("reason", ["missing_key", "dependency", "lookup", "before_sign", "native_dependency"])
@pytest.mark.parametrize("prior", [False, True])
def test_preissuance_refusal_does_not_consume_a_future_distinct_approval(
    harness: dict, default_entry: dict, isolated_native_store, monkeypatch: pytest.MonkeyPatch,
    reason: str, prior: bool,
) -> None:
    store, _, _ = isolated_native_store
    if prior:
        assert default_entry["run"]()
    old_records = store.list_records()
    later = NOW + timedelta(minutes=6)
    _approve(harness, "b", later)
    native_list = store.list_keyed_records
    external = bridge.subprocess.run
    fired = []
    native_issue = bridge.issue_release_lease
    archive_dependency = None
    built, written = [], []
    if reason == "native_dependency":
        import release_lease as issuer
        from task_archive import archive_task_path

        status = _read_status(harness)
        status["tasks"][0] = {"id": "UNRELATED-DONE", "status": "done"}
        harness["status_path"].write_text(json.dumps(status))
        archive = harness["root"] / "ai-task-archive/tasks"
        archive.mkdir(parents=True, exist_ok=True)
        archive_dependency = archive / archive_task_path(DEPENDENCY_ID).name
        archive_dependency.write_text(json.dumps({"task": {"id": DEPENDENCY_ID, "status": "done"}}))
        build, record = issuer.build_lease, store.record_issued

        def build_lease(**kwargs):
            built.append(True)
            return build(**kwargs)

        def record_issued(*args, **kwargs):
            written.append(True)
            return record(*args, **kwargs)

        def issue(**kwargs):
            fired.append(True)
            # Both bridge admission checks saw done. Only the native issuer's
            # last dependency read sees this change, before build or persistence.
            archive_dependency.write_text(json.dumps({"task": {"id": DEPENDENCY_ID, "status": "in_progress"}}))
            return native_issue(**kwargs)

        monkeypatch.setattr(issuer, "build_lease", build_lease)
        monkeypatch.setattr(store, "record_issued", record_issued)
        monkeypatch.setattr(bridge, "issue_release_lease", issue)
    elif reason == "missing_key":
        monkeypatch.delenv("ODP_RELEASE_LEASE_PUBLIC_KEY")
    elif reason == "dependency":
        status = _read_status(harness)
        status["tasks"][0]["status"] = "in_progress"
        harness["status_path"].write_text(json.dumps(status))
    elif reason == "lookup":
        def unavailable():
            raise native_lease.LeaseStateError("test-only-read-failure")
        monkeypatch.setattr(store, "list_keyed_records", unavailable)
    else:
        def external_run(command, **kwargs):
            result = external(command, **kwargs)
            if command[:2] == ["git", "ls-remote"] and "secret" in default_entry["calls"] and not fired:
                fired.append(True)
                status = _read_status(harness)
                status["tasks"][0]["status"] = "in_progress"
                harness["status_path"].write_text(json.dumps(status))
            return result
        default_entry["calls"].clear()
        monkeypatch.setattr(bridge.subprocess, "run", external_run)
    # Missing verification material only refuses when there is history to verify.
    if not prior and reason == "missing_key":
        _lease_for(harness, dict(harness["request"], approval_id="old", nonce="old"), NOW)
        old_records = store.list_records()
    revoked = _count_revocations(harness, monkeypatch)
    assert default_entry["run"](now=later)
    refused = _read_status(harness)["tasks"][1][bridge.ISSUANCE_FIELD]
    assert refused["state"] == "blocked" and [row for _, row in native_list()] == old_records
    if reason == "native_dependency":
        assert fired == [True] and not built and not written
        assert refused["receipt"].get("issuance_not_attempted") is True
        assert "lease_state_uncertain" not in refused["receipt"]
        assert refused["receipt"]["errors"] == ["required dependency expected 'done'"]
    settled = harness["status_path"].read_bytes(), list(default_entry["calls"])
    monkeypatch.setenv("ODP_RELEASE_LEASE_PUBLIC_KEY", harness["public_pem"].decode())
    monkeypatch.setattr(store, "list_keyed_records", native_list)
    monkeypatch.setattr(bridge.subprocess, "run", external)
    monkeypatch.setattr(bridge, "issue_release_lease", native_issue)
    if archive_dependency is not None:
        archive_dependency.write_text(json.dumps({"task": {"id": DEPENDENCY_ID, "status": "done"}}))
    assert not default_entry["run"](now=later)
    assert settled == (harness["status_path"].read_bytes(), list(default_entry["calls"]))
    status = _read_status(harness)
    status["tasks"][0]["status"] = "done"
    harness["status_path"].write_text(json.dumps(status))
    _approve(harness, "c", later)
    _assert_settled(harness, default_entry, now=later, expected=None, calls=["secret", "dispatch"])
    assert refused in _read_status(harness)["tasks"][1][bridge.ISSUANCE_HISTORY_FIELD]
    assert not revoked and all(store.get(row["lease_id"]) == row for row in old_records)
    if reason == "native_dependency":
        assert built == [True] and written == [True] and fired == [True]


@pytest.mark.parametrize("path", _PATHS)
@pytest.mark.parametrize("where", ["current", "history", "other_task", "archive"])
@pytest.mark.parametrize("shape", ["early_empty", "early_full", "pre_lineage_empty", "pre_lineage_full", "v121_preflight", "v151_early_pending",
                                   "dev_missing_nonce", "dev_non_text_nonce"])
def test_historical_writer_receipts_survive_upgrade(
    harness: dict, default_entry: dict, isolated_native_store, historical_writer_output: dict,
    path: str, where: str, shape: str,
) -> None:
    store, replace, _ = isolated_native_store
    fixture = historical_writer_output
    other_task = where in ("other_task", "archive")
    if shape.startswith("dev_"):
        # Complete receipts of the writer still serving on origin/dev.
        entry = fixture["v186_dev_ddc0ceb1"][shape.removeprefix("dev_")]
        assert entry["approval_nonce_digest"] is None and "request_digest" not in entry
    else:
        entry = fixture[shape if shape.startswith("v") else ("other_" if other_task else "") + shape]
    assert "reservation_not_attempted" not in entry["receipt"]
    if shape.startswith("pre_lineage"):
        assert "lineage_recovery" not in entry["receipt"]
    if shape == "pre_lineage_full":
        store.record_issued(fixture["other_lease" if other_task else "lease"], issued_by=bridge.ISSUER_NAME)
    elif shape == "early_full":
        row = fixture["other_early_record" if other_task else "early_record"]
        replace(row["lease_id"], row)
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
    # A null id proves no write only when the approval never had a nonce to
    # reserve. Its text proves nothing, so the same card stays refused while
    # every other card continues.
    unknown = not other_task and entry["receipt"]["lease_id"] is None and entry["approval_nonce_digest"] is not None
    _assert_settled(harness, default_entry, now=later, expected=[_HISTORICAL_CORRUPTED] if unknown else None,
                    calls=[] if unknown else ["dispatch"] if path == "recovery" else ["secret", "dispatch"])
    if where in ("current", "history"):
        assert entry in _read_status(harness)["tasks"][1][bridge.ISSUANCE_HISTORY_FIELD]


@pytest.mark.parametrize("outcome", ["accepted", "not_confirmed"])
def test_issuing_cannot_replay_a_native_dispatch_receipt(
    harness: dict, default_entry: dict, isolated_native_store, monkeypatch: pytest.MonkeyPatch,
    outcome: str,
) -> None:
    store, _, _ = isolated_native_store
    original = bridge.subprocess.run

    def external_run(command, **kwargs):
        result = original(command, **kwargs)
        if command[:4] == ["gh", "api", "--method", "POST"] and outcome == "not_confirmed":
            raise bridge.RuntimeReleaseDispatchError("test-only-lost-response")
        return result

    monkeypatch.setattr(bridge.subprocess, "run", external_run)
    revoked = _count_revocations(harness, monkeypatch)
    assert default_entry["run"]()
    status = _read_status(harness)
    entry = status["tasks"][1][bridge.ISSUANCE_FIELD]
    assert entry["dispatch"] == outcome and entry["receipt"]["admitted"] is True
    entry["state"] = "issuing"
    harness["status_path"].write_text(json.dumps(status))
    evidence, durable = harness["status_path"].read_bytes(), store.list_records()
    for _ in range(2):
        assert not default_entry["run"]()
        assert harness["status_path"].read_bytes() == evidence
        assert store.list_records() == durable
        assert default_entry["calls"] == ["secret", "dispatch"] and not revoked


@pytest.mark.parametrize("change", ["approval_id", "candidate_sha", "manifest_run_id", "admitted", "dispatch", "schema", "metadata",
                                    "outer_ref_sha", "outer_ref_type", "inner_ref", "inner_ref_sha"])
def test_recovery_requires_the_exact_native_empty_reservation(
    harness: dict, default_entry: dict, isolated_native_store, monkeypatch: pytest.MonkeyPatch, change: str,
) -> None:
    store, _, _ = isolated_native_store
    request = _approve(harness, "a", NOW)
    _lease_for(harness, request, NOW)
    _interrupt_issuance(harness, request, NOW)
    status = _read_status(harness)
    entry = status["tasks"][1][bridge.ISSUANCE_FIELD]
    if change in ("approval_id", "candidate_sha", "manifest_run_id"):
        entry[change] = "contradicts-request"
    elif change == "admitted":
        entry["receipt"]["admitted"] = True
    elif change == "dispatch":
        entry["dispatch"] = "accepted"
    elif change == "metadata":
        entry.pop("state_uri")
    elif change == "outer_ref_sha":
        entry["receipt"].pop("dispatch_ref_sha", None)
        entry["dispatch_ref_sha"] = CANDIDATE_SHA
    elif change == "outer_ref_type":
        entry["dispatch_ref"] = 7
    elif change == "inner_ref":
        entry["receipt"]["dispatch_ref"] = "release/other"
    elif change == "inner_ref_sha":
        entry["dispatch_ref_sha"] = None
        entry["receipt"]["dispatch_ref_sha"] = CANDIDATE_SHA
    else:
        entry.pop("schema_version")
        entry["receipt"].pop("schema_version")
    harness["status_path"].write_text(json.dumps(status))
    evidence, durable = harness["status_path"].read_bytes(), store.list_records()
    revoked = _count_revocations(harness, monkeypatch)
    for _ in range(2):
        assert not default_entry["run"]()
        assert harness["status_path"].read_bytes() == evidence and store.list_records() == durable
        assert default_entry["calls"] == [] and not revoked


@pytest.mark.parametrize("path, where", [("fresh", "current"), ("fresh", "history"), ("recovery", "history")])
def test_relabelled_empty_reservation_does_not_prove_a_refusal(
    harness: dict, default_entry: dict, isolated_native_store, monkeypatch: pytest.MonkeyPatch,
    path: str, where: str,
) -> None:
    store, replace, _ = isolated_native_store
    _interrupt_issuance(harness, harness["request"], NOW)
    status = _read_status(harness)
    entry = status["tasks"][1].pop(bridge.ISSUANCE_FIELD)
    entry["state"] = "blocked"
    assert entry["receipt"]["errors"] == [] and entry["receipt"]["lease_id"] is None
    status["tasks"][1][bridge.ISSUANCE_HISTORY_FIELD if where == "history" else bridge.ISSUANCE_FIELD] = [entry] if where == "history" else entry
    harness["status_path"].write_text(json.dumps(status))
    hidden = _lease_for(harness, harness["request"], NOW)
    row = store.get(hidden["lease_id"])
    row["lease"] = None
    replace(hidden["lease_id"], row)
    request = _approve(harness, "next", NOW)
    if path == "recovery":
        _interrupt_issuance(harness, request, NOW)
        _lease_for(harness, request, NOW)
    durable = store.list_records()
    revoked = _count_revocations(harness, monkeypatch)
    for _ in range(2):
        default_entry["run"]()
        assert default_entry["calls"] == [] and not revoked and store.list_records() == durable
        task = _read_status(harness)["tasks"][1]
        assert entry == task[bridge.ISSUANCE_FIELD] if where == "current" and path == "fresh" else entry in task[bridge.ISSUANCE_HISTORY_FIELD]


@pytest.mark.parametrize("path", _PATHS)
@pytest.mark.parametrize("listing", ["empty"])
def test_upgrade_keeps_native_unknown_issuance_even_when_listing_is_empty(
    harness: dict, default_entry: dict, isolated_native_store, historical_writer_output: dict,
    path: str, listing: str,
) -> None:
    store, replace, _ = isolated_native_store
    old = historical_writer_output["unknown_issuance"]
    # An actual persisted row can become invisible to the task listing.
    hidden = copy.deepcopy(historical_writer_output["early_record"])
    hidden["lease"] = None
    replace(hidden["lease_id"], hidden)
    status = _read_status(harness)
    status["tasks"][1][bridge.ISSUANCE_FIELD] = old
    harness["status_path"].write_text(json.dumps(status))
    before = store.list_records()
    later = NOW + timedelta(minutes=6)
    request = _approve(harness, "new", later)
    if path == "recovery":
        _interrupt_issuance(harness, request, later)
        _lease_for(harness, request, later)
    _assert_settled(harness, default_entry, now=later, expected=[_HISTORICAL_CORRUPTED], calls=[])
    assert all(store.get(row["lease_id"]) == row for row in before)
    assert store.get(hidden["lease_id"]) == hidden
    assert old in _read_status(harness)["tasks"][1][bridge.ISSUANCE_HISTORY_FIELD]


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


@pytest.mark.parametrize("change", ["partial_inner_binding", "missing_digest", "outer_candidate", "signature", "partial_lease_binding"])
def test_early_native_evidence_cannot_be_completed_or_rebound(
    harness: dict, default_entry: dict, isolated_native_store, historical_writer_output: dict,
    monkeypatch: pytest.MonkeyPatch, change: str,
) -> None:
    store, replace, _ = isolated_native_store
    entry = copy.deepcopy(historical_writer_output["early_full"])
    row = copy.deepcopy(historical_writer_output["early_record"])
    if change == "partial_inner_binding":
        entry["receipt"]["approval_id"] = entry["approval_id"]
    elif change == "missing_digest":
        entry["receipt"].pop("signature_digest")
    elif change == "outer_candidate":
        entry["candidate_sha"] = "a" * 40
    elif change == "signature":
        row["lease"]["signature"]["value"] = "00" * 64
    else:
        row["lease"]["request_fingerprint"] = entry["request_fingerprint"]
        row["lease"]["signature"] = native_lease.sign_lease(row["lease"], private_key=harness["private_key"])
    replace(row["lease_id"], row)
    status = _read_status(harness)
    status["tasks"][1][bridge.ISSUANCE_FIELD] = entry
    harness["status_path"].write_text(json.dumps(status))
    later = NOW + timedelta(hours=2)
    _approve(harness, "after-upgrade", later)
    durable, evidence = store.list_records(), harness["status_path"].read_bytes()
    revoked = _count_revocations(harness, monkeypatch)
    changed = default_entry["run"](now=later)
    if change in ("partial_inner_binding", "missing_digest", "outer_candidate"):
        assert not changed and harness["status_path"].read_bytes() == evidence
    else:
        assert changed
        receipt = _read_status(harness)["tasks"][1][bridge.ISSUANCE_FIELD]["receipt"]
        assert receipt["errors"] == ([bridge._HISTORICAL_SIGNATURE_UNVERIFIABLE]
                                     if change == "signature" else [_HISTORICAL_CORRUPTED])
    assert not default_entry["run"](now=later)
    assert default_entry["calls"] == [] and store.list_records() == durable and not revoked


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
        res = native_issue(*args, **kwargs)
        writes.append(True)
        return res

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


@pytest.mark.parametrize("path, change", [
    (path, change) for path in _PATHS for change in (
        "unknown_history", "unknown_pointer", "unreadable_archive", "own_unknown", "own_signature", "active_history",
        "unknown_dependency", "missing_dependency_status", "null_dependency_status", "failed_dependency",
    )
] + [("recovery", "active_history_cas")])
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
    if not change.startswith("active_history"):
        prior_row["state"] = "unknown"
    entry = bridge._issuance_record(state="dispatched", task_id=TASK_ID, request=prior_request,
                                    fingerprint=bridge.request_fingerprint(TASK_ID, prior_request),
                                    settings=harness["config"]["release_lease_issuer"],
                                    receipt=bridge._receipt(prior, errors=[], issued_at=NOW), updated_at=NOW)
    if change == "unknown_pointer":
        entry["state"] = "blocked"
        entry["receipt"] = bridge._receipt(None, errors=["durable lease lookup failed"], issued_at=NOW)
        entry["receipt"]["lease_id"] = prior["lease_id"]
    else:
        bridge._retain_owned_receipts(entry["receipt"], [prior_row])
    original_get = store.get
    fired, competing, owned_ids = [], [], []
    revoked = _count_revocations(harness, monkeypatch)
    raced = []
    if change == "active_history_cas":
        revoke = store.revoke

        def racing_revoke(lease, **kwargs):
            row = original_get(lease["lease_id"])
            row["issued_by"] = "competing-writer"
            replace(lease["lease_id"], row)
            raced.append(copy.deepcopy(row))
            return revoke(lease, **kwargs)

        monkeypatch.setattr(store, "revoke", racing_revoke)

    def get(lease_id):
        row = original_get(lease_id)
        status = _read_status(harness)
        task = status["tasks"][1]
        iss = task.get(bridge.ISSUANCE_FIELD, {})
        if (
            not fired
            and iss.get("state") == "issued"
            and lease_id == iss.get("receipt", {}).get("lease_id")
            and change in ("own_unknown", "own_signature", "unknown_dependency", "missing_dependency_status", "null_dependency_status", "failed_dependency")
        ):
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
            else:
                if change == "unknown_dependency":
                    status["tasks"][0]["id"] = "OTHER-DEPENDENCY"
                elif change == "missing_dependency_status":
                    status["tasks"][0].pop("status")
                else:
                    status["tasks"][0]["status"] = None if change == "null_dependency_status" else "in_progress"
                harness["status_path"].write_text(json.dumps(status))
        return row

    orig_commit = harness["commit"]
    post_commit_changes = {"unreadable_archive", "unknown_history", "unknown_pointer", "active_history", "active_history_cas"}

    def commit_after_issued(config, cand):
        ok = orig_commit(config, cand)
        if ok and change in post_commit_changes and not fired and cand["tasks"][1][bridge.ISSUANCE_FIELD]["state"] == "issued":
            fired.append(True)
            owned_ids.append(cand["tasks"][1][bridge.ISSUANCE_FIELD]["receipt"]["lease_id"])
            if change == "unreadable_archive":
                archive = harness["root"] / "ai-task-archive/tasks"
                archive.mkdir(parents=True, exist_ok=True)
                (archive / "unreadable.json").write_bytes(b"\xff\xfe")
            else:
                status = _read_status(harness)
                status["tasks"][1].setdefault(bridge.ISSUANCE_HISTORY_FIELD, []).append(entry)
                harness["status_path"].write_text(json.dumps(status))
                if change in ("unknown_history", "active_history", "active_history_cas"):
                    replace(prior["lease_id"], prior_row)
        return ok

    monkeypatch.setattr(store, "get", get)
    assert default_entry["run"](commit=commit_after_issued if change in post_commit_changes else None)
    cleanup = path == "recovery" and change == "active_history"
    assert fired and "dispatch" not in default_entry["calls"]
    assert revoked == (owned_ids if cleanup else [])
    assert bool(raced) is (path == "recovery" and change == "active_history_cas")
    task = _read_status(harness)["tasks"][1]
    assert task[bridge.ISSUANCE_FIELD]["state"] == "blocked"
    errors = task[bridge.ISSUANCE_FIELD]["receipt"]["errors"]
    assert (bridge.ARCHIVE_UNREADABLE if change == "unreadable_archive"
            else "required dependency expected 'done'" if change in ("unknown_dependency", "missing_dependency_status", "null_dependency_status", "failed_dependency")
            else _UNKNOWN_STATE if change in ("unknown_history", "own_unknown")
            else bridge._OTHER_APPROVAL_ACTIVE if change.startswith("active_history")
            else _HISTORICAL_CORRUPTED) in errors
    if change in ("unknown_pointer", "unknown_history", "active_history", "active_history_cas"):
        assert task[bridge.ISSUANCE_HISTORY_FIELD] == [entry]
    if change in ("unknown_history", "active_history", "active_history_cas"):
        assert store.get(prior["lease_id"]) == prior_row
    own_row = store.get(owned_ids[0])
    assert own_row["state"] == ("revoked" if cleanup else "unknown" if change == "own_unknown" else "issued")
    if raced:
        assert own_row == raced[0]
    if competing:
        assert own_row == competing[0]
    settled = store.list_records(), harness["status_path"].read_bytes()
    assert not default_entry["run"]()
    assert revoked == (owned_ids if cleanup else [])
    assert (store.list_records(), harness["status_path"].read_bytes()) == settled
    assert default_entry["calls"] == (["secret"] if path == "fresh" else [])


@pytest.mark.parametrize("path, boundary, change", [
    (path, boundary, change)
    for path in _PATHS
    for boundary in ("archive_final", "native_dependency")
    for change in ("dependency", "original", "authorization", "none")
] + [
    (path, boundary, change)
    for path in _PATHS
    for boundary in ("expired_submission", "expired_cas")
    for change in ("original", "none")
] + [("recovery", "archive_initial", "dependency")])
def test_archive_and_expired_submission_cannot_authorize_stale_actions(
    harness: dict, default_entry: dict, isolated_native_store, monkeypatch: pytest.MonkeyPatch,
    path: str, boundary: str, change: str,
) -> None:
    store, replace, _ = isolated_native_store
    request = _approve(harness, "a", NOW, expires_at=(NOW + timedelta(seconds=60)).isoformat())
    if path == "recovery":
        _lease_for(harness, request, NOW)
        _interrupt_issuance(harness, request, NOW)
    other, other_row = integration_tests._record_other_task_lease(harness)
    archive = harness["root"] / "ai-task-archive/tasks"
    archive.mkdir(parents=True)
    snapshot = archive / "UNRELATED-DONE.json"
    snapshot.write_text(json.dumps({"task": {"id": "UNRELATED-DONE", "status": "done"}}))
    if boundary.startswith("archive_initial") or boundary == "native_dependency_initial_last":
        status = _read_status(harness)
        status["tasks"][0]["status"] = "in_progress"
        harness["status_path"].write_text(json.dumps(status))
    if "native_dependency" in boundary:
        import release_lease as issuer
        from task_archive import archive_task_path

        archived_id = "ARCHIVED-PREREQUISITE"
        (archive / archive_task_path(archived_id).name).write_text(json.dumps({"task": {"id": archived_id, "status": "done"}}))
        status = _read_status(harness)
        status["tasks"][1]["depends_on"].append(archived_id)
        harness["status_path"].write_text(json.dumps(status))
        read_dependency = issuer._archived_dependency_state

        def observe_dependency(*args, **kwargs):
            # Observe the native read, never replace its validation result.
            result = read_dependency(*args, **kwargs)
            state = _read_status(harness)["tasks"][1].get(bridge.ISSUANCE_FIELD, {}).get("state")
            if not fired and state == "issued":
                mutate()
            return result

        monkeypatch.setattr(issuer, "_archived_dependency_state", observe_dependency)
    read_text, commit = Path.read_text, harness["commit"]
    clock, fired, originals, changed_rows = [NOW], [], [], []
    revoked = _count_revocations(harness, monkeypatch)

    def mutate():
        assert not fired
        fired.append(True)
        status = _read_status(harness)
        row = next(row for row in store.find_leases_for_task(TASK_ID) if row["state"] == "issued")
        originals.append(copy.deepcopy(row))
        if change == "dependency":
            status["tasks"][0]["status"] = None
        elif change == "original":
            row["issued_by"] = "competing-original"
            replace(row["lease_id"], row)
            changed_rows.append(copy.deepcopy(row))
        elif change == "authorization":
            status["tasks"][1][bridge.REQUEST_FIELD]["approved_at"] = (NOW - timedelta(seconds=1)).isoformat()
        if change in ("dependency", "authorization"):
            harness["status_path"].write_text(json.dumps(status))

    # Archive read happens once per pass in step 2; adjust indices accordingly.
    def archive_read(file, *args, **kwargs):
        result = read_text(file, *args, **kwargs)
        if not fired and file == snapshot:
            state = _read_status(harness)["tasks"][1].get(bridge.ISSUANCE_FIELD, {}).get("state")
            if (boundary, state) in (("archive_initial", "issuing"), ("archive_final", "issued")):
                mutate()
        return result

    def submit(config, status):
        state = status["tasks"][1].get(bridge.ISSUANCE_FIELD, {}).get("state")
        if boundary == "expired_cas" and state == "expired_before_dispatch" and not fired:
            mutate()
            # A real competing revision rejects the terminal CAS, not a stubbed
            # return value; it must never authorize cleanup of the old result.
            latest = _read_status(harness)
            latest["tasks"][1]["concurrent_note"] = "preserve competing revision"
            assert commit(config, latest)
        landed = commit(config, status)
        if state == "expired_before_dispatch" and boundary == "expired_cas":
            assert not landed  # This invocation's stale terminal snapshot loses.
        if landed and state == "issued" and boundary.startswith("expired_"):
            clock[0] = NOW + timedelta(seconds=61)
            harness["store_clock"][0] = clock[0]
        if landed and state == "expired_before_dispatch" and boundary == "expired_submission" and not fired:
            mutate()
        return landed

    monkeypatch.setattr(Path, "read_text", archive_read)
    default_entry["run"](commit=submit, clock=lambda: clock[0])
    assert fired
    valid_dispatch = boundary in ("archive_final", "native_dependency") and change == "none"
    assert default_entry["calls"] == (["secret"] if path == "fresh" else []) + (["dispatch"] if valid_dispatch else [])
    assert not revoked
    assert store.get(other["lease_id"]) == other_row
    assert store.get(originals[0]["lease_id"]) == (changed_rows[0] if changed_rows else originals[0])
    status = _read_status(harness)
    if boundary == "expired_cas":
        assert status["tasks"][1]["concurrent_note"] == "preserve competing revision"
        assert status["tasks"][1][bridge.ISSUANCE_FIELD]["state"] == "issued"
        assert status["tasks"][1][bridge.ISSUANCE_FIELD]["dispatch"] == "pending"
    settled = store.list_records(), list(default_entry["calls"])
    # A new cycle can settle the pending checkpoint against the latest board.
    # Do not make the original one-shot competing CAS reject every later cycle.
    default_entry["run"](clock=lambda: clock[0])
    assert settled == (store.list_records(), list(default_entry["calls"]))
    assert not revoked
    if boundary == "expired_cas":
        status = _read_status(harness)
        assert status["tasks"][1]["concurrent_note"] == "preserve competing revision"
        assert status["tasks"][1][bridge.ISSUANCE_FIELD]["state"] == "expired_before_dispatch"
        assert status["tasks"][1][bridge.ISSUANCE_FIELD]["receipt"]["admitted"] is False
        terminal = harness["status_path"].read_bytes(), harness["activity_path"].read_bytes()
        assert not default_entry["run"](clock=lambda: clock[0])
        assert terminal == (harness["status_path"].read_bytes(), harness["activity_path"].read_bytes())
    terminal = harness["status_path"].read_bytes(), harness["activity_path"].read_bytes()
    assert not default_entry["run"](commit=submit, clock=lambda: clock[0])
    assert terminal == (harness["status_path"].read_bytes(), harness["activity_path"].read_bytes())
    # Once evidence is restored, only a distinct legal approval may continue.
    # An altered original remains unprovable even under a new approval.
    status = _read_status(harness)
    status["tasks"][0]["status"] = "done"
    harness["status_path"].write_text(json.dumps(status))
    later = NOW + timedelta(minutes=6)
    _approve(harness, "c", later)
    _assert_settled(harness, default_entry, now=later,
                    expected=[_HISTORICAL_CORRUPTED] if change == "original" else None,
                    calls=[] if change == "original" else ["secret", "dispatch"])
    assert store.get(other["lease_id"]) == other_row


@pytest.mark.parametrize("path", _PATHS)
@pytest.mark.parametrize("field", ["envelope", "payload", "both"])
def test_final_refusal_never_publishes_unverified_lease_ids(
    harness: dict, default_entry: dict, isolated_native_store, monkeypatch: pytest.MonkeyPatch,
    path: str, field: str,
) -> None:
    store, replace, _ = isolated_native_store
    request = _approve(harness, "a", NOW)
    if path == "recovery":
        _lease_for(harness, request, NOW)
        _interrupt_issuance(harness, request, NOW)
    original_get = store.get
    fired = []
    unsafe = "unverified-id\nPRIVATE-RAW-SENTINEL"
    revoked = _count_revocations(harness, monkeypatch)

    def get(lease_id):
        row = original_get(lease_id)
        if not fired and _read_status(harness)["tasks"][1].get(bridge.ISSUANCE_FIELD, {}).get("state") == "issued":
            fired.append(lease_id)
            if field in ("envelope", "both"):
                row["lease_id"] = unsafe
            if field in ("payload", "both"):
                row["lease"]["lease_id"] = unsafe
            replace(lease_id, row)
        return row

    monkeypatch.setattr(store, "get", get)
    assert default_entry["run"]()
    assert fired and not revoked and "dispatch" not in default_entry["calls"]
    task = _read_status(harness)["tasks"][1]
    receipt = task[bridge.ISSUANCE_FIELD]["receipt"]
    assert task[bridge.ISSUANCE_FIELD]["state"] == "blocked"
    assert receipt["lease_id"] == fired[0] and _HISTORICAL_CORRUPTED in receipt["errors"]
    assert bridge._recognizable_issuance(task[bridge.ISSUANCE_FIELD])
    durable = store.list_records()
    for _ in range(2):
        assert "PRIVATE-RAW-SENTINEL" not in json.dumps(_read_status(harness), ensure_ascii=False)
        assert "PRIVATE-RAW-SENTINEL" not in harness["activity_path"].read_text()
        assert not default_entry["run"]()
        assert store.list_records() == durable and not revoked
    assert default_entry["calls"] == (["secret"] if path == "fresh" else [])


@pytest.mark.parametrize("path", _PATHS)
@pytest.mark.parametrize("manifest_state", ["valid", "missing", "partial", "invalid", "non_utf8", "unencodable"])
@pytest.mark.parametrize("boundary", ["lost_reservation", "expired"])
def test_final_refusal_keeps_the_original_whatever_the_release_binding(
    harness: dict, default_entry: dict, isolated_native_store, monkeypatch: pytest.MonkeyPatch,
    path: str, manifest_state: str, boundary: str,
) -> None:
    store, _, _ = isolated_native_store
    request = _approve(harness, "a", NOW)
    if path == "recovery":
        _lease_for(harness, request, NOW)
        _interrupt_issuance(harness, request, NOW)
    other = _lease_for(harness, dict(request, approval_id="other", nonce="other"), NOW - timedelta(hours=1))
    before_other = store.get(other["lease_id"])
    get = store.get
    fired, originals = [], []
    clock = [NOW]
    def final_get(lease_id):
        row = get(lease_id)
        status = _read_status(harness)
        iss = status["tasks"][1].get(bridge.ISSUANCE_FIELD, {})
        if not fired and iss.get("state") == "issued" and lease_id == iss.get("receipt", {}).get("lease_id"):
            fired.append(True)
            originals.append(copy.deepcopy(row))
            manifest_path = harness["root"] / "docs/evidence/gates/RELEASE_MANIFEST.json"
            if manifest_state == "missing":
                manifest_path.unlink()
            elif manifest_state == "partial":
                manifest_path.write_text(json.dumps({"release_id": row["lease"]["release_id"]}))
            elif manifest_state == "invalid":
                manifest_path.write_text("{invalid")
            elif manifest_state == "non_utf8":
                manifest_path.write_bytes(b"\xff\xfe")
            elif manifest_state == "unencodable":
                manifest_path.write_text(json.dumps(dict(harness["manifest"], release_id="\ud800")))
            if boundary == "lost_reservation":
                # Same fingerprint, another exact authorization: a real replacement, not a withdrawal.
                status["tasks"][1][bridge.REQUEST_FIELD]["approved_at"] = (NOW - timedelta(seconds=1)).isoformat()
                status["tasks"][1]["concurrent_note"] = "preserve this writer"
                harness["status_path"].write_text(json.dumps(status))
            else:
                clock[0] = NOW + timedelta(minutes=6)
                harness["store_clock"][0] = clock[0]
        return row
    monkeypatch.setattr(store, "get", final_get)
    revoked = _count_revocations(harness, monkeypatch)
    assert default_entry["run"](clock=lambda: clock[0])
    assert fired and "dispatch" not in default_entry["calls"]
    assert not revoked and get(originals[0]["lease_id"]) == originals[0]
    assert get(other["lease_id"]) == before_other
    evidence = harness["status_path"].read_bytes(), store.list_records(), list(default_entry["calls"])
    assert not default_entry["run"](clock=lambda: clock[0])
    assert evidence == (harness["status_path"].read_bytes(), store.list_records(), list(default_entry["calls"]))


@pytest.mark.parametrize("path", _PATHS)
@pytest.mark.parametrize("status_value, company", [
    *((value, company) for value in ("withdrawn", "revoked") for company in ("alone", "note", "approved_at", "receipt", "history", "history_at_commit")),
    *(("withdrawn", company) for company in ("original", "original_cas", "original_used", "dependency", "task_removed")),
    *((value, "alone") for value in ("on-hold", "Withdrawn", None)),
])
def test_a_withdrawal_after_the_issued_receipt_is_refused_and_retires_only_its_own_original(
    harness: dict, default_entry: dict, isolated_native_store, monkeypatch: pytest.MonkeyPatch,
    path: str, status_value: str | None, company: str,
) -> None:
    """The last admission sees the same approval withdrawn, alone or together with another change."""
    store, replace, _ = isolated_native_store
    other, other_row = integration_tests._record_other_task_lease(harness)
    _approve(harness, "old", NOW - timedelta(minutes=10))
    _assert_settled(harness, default_entry, now=NOW - timedelta(minutes=10), expected=None, calls=["secret", "dispatch"])
    past = {row["lease_id"]: row for row in store.list_records()}
    request = _approve(harness, "a", NOW)
    if path == "recovery":
        _lease_for(harness, request, NOW)
        _interrupt_issuance(harness, request, NOW)
    native_get, native_revoke, board, originals, committing = store.get, store.revoke, [], [], []

    def commit(config, status):
        landed = harness["commit"](config, status)
        issued = status["tasks"][1][bridge.ISSUANCE_FIELD]
        if company == "history_at_commit" and issued["state"] == "issued" and not board:
            # Already on the board when the last admission starts, so all of its reads agree.
            committing.append(True)
            get(issued["receipt"]["lease_id"])
        return landed

    def get(lease_id):
        row = native_get(lease_id)
        if board or (company == "history_at_commit" and not committing):
            return row
        status = _read_status(harness)
        task = status["tasks"][1]
        issued = task.get(bridge.ISSUANCE_FIELD, {})
        if issued.get("state") != "issued" or issued["receipt"]["lease_id"] != lease_id:
            return row
        originals.append(copy.deepcopy(row))
        task[bridge.REQUEST_FIELD]["status"] = status_value
        if company == "note":
            task["concurrent_note"] = "preserve this writer"
        elif company == "approved_at":
            task[bridge.REQUEST_FIELD]["approved_at"] = (NOW - timedelta(seconds=1)).isoformat()
        elif company == "receipt":
            issued["operator_audit"] = "competing-writer"
        elif company.startswith("history"):
            # A complete receipt, but not the history this approval was reserved with.
            task[bridge.ISSUANCE_HISTORY_FIELD].append(copy.deepcopy(task[bridge.ISSUANCE_HISTORY_FIELD][0]))
        elif company == "task_removed":
            status["tasks"].pop(1)
        elif company == "dependency":
            status["tasks"][0]["status"] = "in_progress"
        elif company == "original":
            replace(lease_id, dict(row, issued_by="competing-writer"))
        elif company == "original_used":
            native_revoke(row["lease"], reason="retired by another writer", expected_record=row)
        harness["status_path"].write_text(json.dumps(status), encoding="utf-8")
        board.append(status)
        return native_get(lease_id)

    monkeypatch.setattr(store, "get", get)
    revoked, refused_cas = _count_revocations(harness, monkeypatch), []
    if company == "original_cas":
        counted = store.revoke

        def racing_revoke(lease, **kwargs):
            replace(lease["lease_id"], dict(native_get(lease["lease_id"]), issued_by="competing-writer"))
            refused_cas.append(lease["lease_id"])
            return counted(lease, **kwargs)
        monkeypatch.setattr(store, "revoke", racing_revoke)
    assert default_entry["run"](commit=commit)
    assert len(board) == 1 and len(originals) == 1
    own = originals[0]
    replaced = company in ("approved_at", "receipt", "task_removed")
    retired = status_value in ("withdrawn", "revoked") and company in ("alone", "note")
    assert revoked == ([own["lease_id"]] if retired else [])
    assert refused_cas == ([own["lease_id"]] if company == "original_cas" else [])
    after = {row["lease_id"]: row for row in store.list_records()}
    if retired:
        assert after[own["lease_id"]]["state"] == "revoked"
        assert bridge._immutable_record(after[own["lease_id"]]) == bridge._immutable_record(own)
    elif company in ("original", "original_cas"):
        assert after[own["lease_id"]] == dict(own, issued_by="competing-writer")
    elif company != "original_used":
        assert after[own["lease_id"]] == own
    assert {lease_id: after[lease_id] for lease_id in past} == past and after[other["lease_id"]] == other_row
    now_on_board = _read_status(harness)
    if replaced:
        # Another writer's board is not this approval's to refuse on.
        assert now_on_board == board[0]
    else:
        task, seen = now_on_board["tasks"][1], board[0]["tasks"][1]
        record = task[bridge.ISSUANCE_FIELD]
        assert record["state"] == "blocked" and record["dispatch"] == "blocked"
        assert _UNCLASSIFIED in record["receipt"]["errors"] and record["receipt"]["admitted"] is False
        assert (_HISTORICAL_CORRUPTED in record["receipt"]["errors"]) is (company in ("history", "history_at_commit", "original"))
        assert record["receipt"]["lease_id"] == own["lease_id"] and bridge._recognizable_issuance(record)
        assert {k: v for k, v in task.items() if k != bridge.ISSUANCE_FIELD} == {
            k: v for k, v in seen.items() if k != bridge.ISSUANCE_FIELD}
    calls = ["secret", "dispatch", *(["secret"] if path == "fresh" else [])]
    assert default_entry["calls"] == calls
    settled = harness["status_path"].read_bytes(), harness["activity_path"].read_bytes()
    if company == "receipt":
        # The first cycle left the other writer's snapshot untouched. A later
        # cycle may refuse that same-bound pending checkpoint, but never deliver
        # it, replace its audit metadata or clean up any other original.
        assert default_entry["run"]()
        task = _read_status(harness)["tasks"][1]
        record = task[bridge.ISSUANCE_FIELD]
        assert record["state"] == "blocked" and record["dispatch"] == "blocked"
        assert record["operator_audit"] == "competing-writer"
        assert _UNCLASSIFIED in record["receipt"]["errors"]
        assert record["receipt"]["admitted"] is False
        assert record["receipt"]["lease_id"] == own["lease_id"]
        assert revoked == [own["lease_id"]]
        after[own["lease_id"]] = store.get(own["lease_id"])
        assert after[own["lease_id"]]["state"] == "revoked"
        assert bridge._immutable_record(after[own["lease_id"]]) == bridge._immutable_record(own)
        settled = harness["status_path"].read_bytes(), harness["activity_path"].read_bytes()
    assert not default_entry["run"]()
    assert settled == (harness["status_path"].read_bytes(), harness["activity_path"].read_bytes())
    assert default_entry["calls"] == calls and len(revoked) == (retired or company == "receipt")
    assert {row["lease_id"]: row for row in store.list_records()} == after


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
    _assert_settled(harness, default_entry, now=NOW, expected=[bridge.ARCHIVE_UNREADABLE], calls=[])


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


@pytest.mark.parametrize("path", _PATHS)
@pytest.mark.parametrize("where", ["current", "history", "other_task", "archive"])
@pytest.mark.parametrize("shape", ["current_None_compound", "current_7_compound"])
def test_complete_pre_reservation_refusals_and_old_interruptions(
    harness: dict, default_entry: dict, isolated_native_store, historical_writer_output: dict,
    monkeypatch: pytest.MonkeyPatch, path: str, where: str, shape: str,
) -> None:
    store, _, _ = isolated_native_store
    valid_request = copy.deepcopy(harness["request"])
    _approve(harness, "invalid", NOW, nonce=None if "None" in shape else 7, expires_at=(NOW - timedelta(seconds=1)).isoformat(),
             manifest_run_id="bad", lineage_recovery={})
    assert default_entry["run"]()
    entry = _read_status(harness)["tasks"][1].pop(bridge.ISSUANCE_FIELD)
    assert entry["receipt"]["reservation_not_attempted"] is True
    status = _read_status(harness)
    status["tasks"][1].pop(bridge.ISSUANCE_FIELD, None)
    owner = status["tasks"][1] if where in ("current", "history") else {"id": TASK_ID}
    owner[bridge.ISSUANCE_HISTORY_FIELD if where == "history" else bridge.ISSUANCE_FIELD] = (
        [entry] if where == "history" else entry
    )
    if where == "other_task":
        # A distinct board record may retain an old task's receipt, just as the
        # archive does; nonce comparison still uses its complete native fields.
        status["tasks"].append(dict(owner, id="ARCHIVED-RELEASE-TASK"))
    elif where == "archive":
        archive = harness["root"] / "ai-task-archive/tasks"
        archive.mkdir(parents=True)
        (archive / "historical.json").write_text(json.dumps({"task": owner}))
    harness["status_path"].write_text(json.dumps(status))
    later = NOW + timedelta(minutes=6)
    harness["request"] = valid_request
    request = _approve(harness, "after-upgrade", later)
    if path == "recovery":
        _interrupt_issuance(harness, request, later)
        _lease_for(harness, request, later)
    revoked = _count_revocations(harness, monkeypatch)
    _assert_settled(harness, default_entry, now=later, expected=None,
                    calls=["dispatch"] if path == "recovery" else ["secret", "dispatch"])
    assert not revoked
    if where in ("current", "history"):
        assert entry in _read_status(harness)["tasks"][1][bridge.ISSUANCE_HISTORY_FIELD]


@pytest.mark.parametrize("path, boundary", [
    (path, boundary) for path in _PATHS for boundary in ("initial", "before_dispatch")
] + [("fresh", "before_sign")])
@pytest.mark.parametrize("second", ["invalid_signature", "wrong_release", "verified", "verified_cas_race",
                                    "missing_manifest", "invalid_manifest", "release_only_manifest", "non_utf8_manifest", "unencodable_manifest", "verified_identity_changed", "verified_record_changed"])
@pytest.mark.parametrize("reverse", [False, True])
def test_late_same_approval_duplicates_use_the_initial_cleanup_rule(
    harness: dict, default_entry: dict, isolated_native_store, monkeypatch: pytest.MonkeyPatch,
    path: str, boundary: str, second: str, reverse: bool,
) -> None:
    store, replace, _ = isolated_native_store
    request = _approve(harness, "a", NOW)
    first = _lease_for(harness, request, NOW)
    before_first = store.get(first["lease_id"])
    if path == "recovery":
        _interrupt_issuance(harness, request, NOW)
    other = _lease_for(harness, dict(request, approval_id="old", nonce="old"), NOW - timedelta(hours=1))
    other_before = store.get(other["lease_id"])
    twin = dict(first, lease_id="lease-" + "b" * 32)
    if second.startswith("wrong_release"):
        twin["release_id"] = "different-release"
    twin["signature"] = native_lease.sign_lease(twin, private_key=harness["private_key"])
    if second == "invalid_signature":
        twin["signature"]["value"] = "00" * 64
    fired, raced, revoked = [], [], []
    original_ref = bridge.subprocess.run
    original_revoke = store.revoke

    def introduce():
        if not fired:
            fired.append(True)
            if boundary == "before_sign":
                store.record_issued(first)
            store.record_issued(twin)
            manifest_path = harness["root"] / "docs/evidence/gates/RELEASE_MANIFEST.json"
            if "missing_manifest" in second:
                manifest_path.unlink()
            elif "invalid_manifest" in second:
                manifest_path.write_text("{bad-json")
            elif second == "release_only_manifest":
                manifest_path.write_text(json.dumps({"release_id": first["release_id"]}))
            elif second == "non_utf8_manifest":
                manifest_path.write_bytes(b"\xff\xfe")
            elif second == "unencodable_manifest":
                manifest_path.write_text(json.dumps(dict(harness["manifest"], release_id="\ud800")))

    if boundary == "before_sign":
        replace(first["lease_id"], None)

    def external_run(command, **kwargs):
        result = original_ref(command, **kwargs)
        if command[:5] == ["gcloud", "secrets", "versions", "access", "latest"] and boundary == "before_sign":
            introduce()
        elif command[:2] == ["git", "ls-remote"] and boundary in ("initial_ref", "before_receipt"):
            # First ref lookup is the initial admission; the second is final.
            refs.append(True)
            if len(refs) == (1 if boundary == "initial_ref" else 2):
                introduce()
        return result

    refs = []
    def commit(config, status):
        if status["tasks"][1][bridge.ISSUANCE_FIELD]["state"] == "issued" and not fired:
            introduce()
            if boundary == "receipt_retry":
                return False
        return harness["commit"](config, status)

    def revoke(lease, **kwargs):
        if second == "verified_cas_race" and lease["lease_id"] == twin["lease_id"]:
            row = store.get(twin["lease_id"])
            row["issued_by"] = "competing-writer"
            replace(twin["lease_id"], row)
            raced.append(row)
        result = original_revoke(lease, **kwargs)
        revoked.append(lease["lease_id"])
        return result

    monkeypatch.setattr(bridge.subprocess, "run", external_run)
    monkeypatch.setattr(store, "revoke", revoke)
    listing = store.list_keyed_records
    monkeypatch.setattr(store, "list_keyed_records", lambda: list(reversed(listing())) if reverse else listing())
    if boundary == "initial":
        introduce()
    assert default_entry["run"](commit=commit if boundary in ("receipt_retry", "before_dispatch") else None)
    expected_calls = ["secret"] if boundary == "before_sign" else []
    assert fired and default_entry["calls"] == expected_calls
    task = _read_status(harness)["tasks"][1]
    assert task[bridge.ISSUANCE_FIELD]["state"] == "blocked"
    errors = task[bridge.ISSUANCE_FIELD]["receipt"]["errors"]
    if not (path == "fresh" and boundary in ("initial", "initial_ref") and "manifest" in second):
        assert bridge._CURRENT_LEASE_CONFLICT in errors
    assert _HISTORICAL_CORRUPTED not in errors
    if second not in ("verified", "verified_cas_race", "verified_identity_changed", "verified_record_changed"):
        assert not revoked and store.get(first["lease_id"]) == before_first
        assert store.get(twin["lease_id"])["lease"] == twin
        assert ("release manifest is unavailable for lease reconciliation" if "manifest" in second else
                "durable lease release_id does not match manifest" if second == "wrong_release" else
                "lease signature does not verify against the configured public key") in errors
    else:
        expected = {first["lease_id"], twin["lease_id"]} - ({twin["lease_id"]} if raced else set())
        assert set(revoked) == expected and bool(raced) is (second == "verified_cas_race")
        if raced:
            assert store.get(twin["lease_id"]) == raced[0]
    assert store.get(other["lease_id"]) == other_before
    evidence = harness["status_path"].read_bytes(), store.list_records()
    assert not default_entry["run"]()
    assert (harness["status_path"].read_bytes(), store.list_records()) == evidence
    assert default_entry["calls"] == expected_calls
    changed_original = second in ("verified_identity_changed", "verified_record_changed")
    if second == "verified" or changed_original:
        if changed_original:
            damaged = store.get(twin["lease_id"])
            if second == "verified_identity_changed":
                damaged["lease"]["approval_id"] = "rebound-approval"
                damaged["approval_id"] = "rebound-approval"
                damaged["lease"]["signature"] = native_lease.sign_lease(damaged["lease"], private_key=harness["private_key"])
            else:
                damaged["issued_by"] = "rebound-writer"
            replace(twin["lease_id"], damaged)
        # The refusal points at BOTH confirmed duplicates; each native revoked
        # row must remain verifiable when the next, distinct approval arrives.
        later = NOW + timedelta(minutes=1)
        if reverse:
            # The receipt owns the direct lookup of EVERY original. A complete
            # listing without them contradicts what those lookups then find.
            ids = {first["lease_id"], twin["lease_id"]}
            monkeypatch.setattr(store, "list_keyed_records", lambda: [
                (key, row) for key, row in listing() if key not in ids
            ])
        _approve(harness, "after-duplicates", later)
        _assert_settled(harness, default_entry, now=later,
                        expected=[_HISTORICAL_CORRUPTED] if changed_original or reverse else None,
                        calls=[] if changed_original or reverse else ["secret", "dispatch"])
        assert store.get(other["lease_id"]) == other_before
        assert set(revoked) == {first["lease_id"], twin["lease_id"]}


@pytest.mark.parametrize("path", _PATHS)
def test_unencodable_signature_cleanup_preserves_the_original_record(
    harness: dict, default_entry: dict, isolated_native_store, monkeypatch: pytest.MonkeyPatch, path: str,
) -> None:
    store, replace, _ = isolated_native_store
    request = _approve(harness, "a", NOW)
    own = _lease_for(harness, request, NOW)
    other = _lease_for(harness, dict(request, approval_id="old", nonce="old"), NOW - timedelta(hours=1))
    if path == "recovery":
        _interrupt_issuance(harness, request, NOW)
    damaged = store.get(own["lease_id"])
    damaged["lease"]["signature"]["value"] = "\ud800"
    replace(own["lease_id"], damaged)
    before = store.list_records()
    raw = store._path(own["lease_id"]).read_bytes() if store._remote is None else None
    revoked = _count_revocations(harness, monkeypatch)
    assert default_entry["run"]()
    assert store.list_records() == before
    assert store.get(own["lease_id"]) == damaged and store.get(other["lease_id"]) in before
    if raw is not None:
        assert store._path(own["lease_id"]).read_bytes() == raw
    settled = harness["status_path"].read_bytes()
    assert not default_entry["run"]()
    assert store.list_records() == before and harness["status_path"].read_bytes() == settled
    assert default_entry["calls"] == [] and not revoked


@pytest.mark.parametrize("path", _PATHS)
@pytest.mark.parametrize("state", ["consumed", "revoked", "expired", "active", "unverifiable", "unencodable_signature", "unencodable_missing_key"])
@pytest.mark.parametrize("outcome", ["persist_unknown"])
def test_legacy_null_recovery_pointer_requires_its_own_verified_lifecycle(
    harness: dict, default_entry: dict, isolated_native_store, historical_writer_output: dict,
    monkeypatch: pytest.MonkeyPatch, path: str, state: str, outcome: str,
) -> None:
    store, replace, _ = isolated_native_store
    old = historical_writer_output["v121_history"][outcome]
    # That old recovery writer emitted this same null-pointer receipt for
    # terminal records too. It contains no modern uncertainty annotation.
    lease = _lease_for(harness, harness["request"], NOW)
    if state == "consumed":
        store.consume(lease, consumed_by="test-runner")
    elif state == "revoked":
        store.revoke(lease, reason="test-runner")
    elif state in ("unverifiable", "unencodable_signature", "unencodable_missing_key"):
        row = store.get(lease["lease_id"])
        row["lease"]["signature"]["value"] = "00" * 64 if state == "unverifiable" else "\ud800"
        replace(lease["lease_id"], row)
        if state == "unencodable_missing_key":
            monkeypatch.delenv("ODP_RELEASE_LEASE_PUBLIC_KEY")
    status = _read_status(harness)
    status["tasks"][1][bridge.ISSUANCE_FIELD] = old
    harness["status_path"].write_text(json.dumps(status))
    later = NOW if state == "active" else NOW + timedelta(minutes=6)
    request = _approve(harness, "new", later)
    if path == "recovery":
        _interrupt_issuance(harness, request, later)
        _lease_for(harness, request, later)
    revoked = _count_revocations(harness, monkeypatch)
    expected = ([*(["multiple conflicting durable leases were found"] if path == "recovery" else []),
                 bridge._OTHER_APPROVAL_ACTIVE] if state == "active" else
                [bridge._HISTORICAL_SIGNATURE_UNVERIFIABLE] if state in ("unverifiable", "unencodable_signature") else
                [bridge._VERIFICATION_MATERIAL_UNAVAILABLE] if state == "unencodable_missing_key" else None)
    before = store.get(lease["lease_id"])
    _assert_settled(harness, default_entry, now=later, expected=expected,
                    calls=[] if expected else ["dispatch"] if path == "recovery" else ["secret", "dispatch"],
                    revoked=({row["lease_id"] for row in store.list_records() if row["lease_id"] != lease["lease_id"]}
                             if path == "recovery" and state == "active" else set()))
    assert store.get(lease["lease_id"]) == before
    assert old in _read_status(harness)["tasks"][1][bridge.ISSUANCE_HISTORY_FIELD]
    assert set(revoked).isdisjoint({lease["lease_id"]})


@pytest.mark.parametrize("generation", ["early", "current"])
@pytest.mark.parametrize("where", ["current", "history", "archive", "other_task"])
def test_complete_native_reservations_cannot_replay_the_same_approval(
    harness: dict, default_entry: dict, isolated_native_store, historical_writer_output: dict,
    monkeypatch: pytest.MonkeyPatch, generation: str, where: str,
) -> None:
    store, _, _ = isolated_native_store
    if generation == "early":
        entry = historical_writer_output["recovery_history"]["early_issuing"]
    else:
        _interrupt_issuance(harness, harness["request"], NOW)
        entry = _read_status(harness)["tasks"][1][bridge.ISSUANCE_FIELD]
    assert entry["request_fingerprint"] == bridge.request_fingerprint(TASK_ID, harness["request"])
    status = _read_status(harness)
    task = status["tasks"][1]
    task.pop(bridge.ISSUANCE_FIELD, None)
    if where == "current":
        task[bridge.ISSUANCE_FIELD] = entry
    elif where == "history":
        task[bridge.ISSUANCE_HISTORY_FIELD] = [entry]
    elif where == "archive":
        archive = harness["root"] / "ai-task-archive/tasks"
        archive.mkdir(parents=True)
        (archive / "historical.json").write_text(json.dumps({"task": {"id": TASK_ID, bridge.ISSUANCE_FIELD: entry}}))
    else:
        status["tasks"].append({"id": "OTHER-TASK", bridge.ISSUANCE_FIELD: entry})
    harness["status_path"].write_text(json.dumps(status))
    revoked = _count_revocations(harness, monkeypatch)
    evidence = harness["status_path"].read_bytes()
    default_entry["run"]()
    assert default_entry["calls"] == [] and store.list_records() == [] and not revoked
    if generation == "early" and where == "current":
        assert harness["status_path"].read_bytes() == evidence
    else:
        assert _read_status(harness)["tasks"][1][bridge.ISSUANCE_FIELD]["state"] == "blocked"
    settled = harness["status_path"].read_bytes()
    assert not default_entry["run"]()
    assert harness["status_path"].read_bytes() == settled
    assert default_entry["calls"] == [] and store.list_records() == [] and not revoked


@pytest.mark.parametrize("path", _PATHS)
@pytest.mark.parametrize("outcome", ["persist_unknown"])
def test_dev_writer_unknown_is_not_resolved_by_another_expired_approval(
    harness: dict, default_entry: dict, isolated_native_store, historical_writer_output: dict,
    monkeypatch: pytest.MonkeyPatch, path: str, outcome: str,
) -> None:
    store, replace, _ = isolated_native_store
    hidden = _lease_for(harness, harness["request"], NOW)
    hidden_row = store.get(hidden["lease_id"])
    hidden_row["lease"] = None
    replace(hidden["lease_id"], hidden_row)
    other = _lease_for(harness, dict(harness["request"], approval_id="other", nonce="other"), NOW)
    other_before = store.get(other["lease_id"])
    status = _read_status(harness)
    old = historical_writer_output["v121_history"][outcome]
    status["tasks"][1][bridge.ISSUANCE_FIELD] = old
    harness["status_path"].write_text(json.dumps(status))
    later = NOW + timedelta(minutes=6)
    request = _approve(harness, "new", later)
    if path == "recovery":
        _interrupt_issuance(harness, request, later)
        _lease_for(harness, request, later)
    revoked = _count_revocations(harness, monkeypatch)
    _assert_settled(harness, default_entry, now=later, expected=[_HISTORICAL_CORRUPTED], calls=[])
    assert not revoked and store.get(hidden["lease_id"]) == hidden_row
    assert store.get(other["lease_id"]) == other_before
    assert old in _read_status(harness)["tasks"][1][bridge.ISSUANCE_HISTORY_FIELD]


@pytest.mark.parametrize("lifecycle", ["expired", "revoked", "hidden", "wrong_identity", "active"])
def test_lost_persistence_response_requires_the_exact_original_before_new_approval(
    harness: dict, default_entry: dict, isolated_native_store, monkeypatch: pytest.MonkeyPatch, lifecycle: str,
) -> None:
    store, replace, _ = isolated_native_store
    other = _lease_for(harness, dict(harness["request"], approval_id="other", nonce="other"), NOW - timedelta(hours=1))
    other_before = store.get(other["lease_id"])
    issued, snapshots = store.record_issued, []

    def lost_response(*args, **kwargs):
        row = issued(*args, **kwargs)
        snapshots.append(copy.deepcopy(row))
        raise native_lease.LeaseError("synthetic lost acknowledgement")

    monkeypatch.setattr(store, "record_issued", lost_response)
    revoked = _count_revocations(harness, monkeypatch)
    # v23: a lost persistence acknowledgement cannot exclude the checkpointed write,
    # so the issuing reservation stays intact instead of terminating as blocked.
    assert default_entry["run"](now=NOW)
    old = _read_status(harness)["tasks"][1][bridge.ISSUANCE_FIELD]
    assert old["state"] == "issuing" and len(snapshots) == 1
    assert snapshots[0]["lease_id"] in [r["lease_id"] for r in old["receipt"]["owned_lease_receipts"]]
    assert default_entry["calls"] == ["secret"]
    row = snapshots[0]
    if lifecycle == "revoked":
        store.revoke(row["lease"], reason="confirmed cancellation", expected_record=row)
    elif lifecycle == "hidden":
        row["lease"] = None
        replace(row["lease_id"], row)
    elif lifecycle == "wrong_identity":
        row["lease"]["approval_id"] = "different-approval"
        row["lease"]["signature"] = native_lease.sign_lease(row["lease"], private_key=harness["private_key"])
        row["approval_id"] = "different-approval"
        replace(row["lease_id"], row)
    monkeypatch.setattr(store, "record_issued", issued)
    later = NOW if lifecycle == "active" else NOW + timedelta(minutes=6)
    _approve(harness, "new", later)
    expected = ([bridge._OTHER_APPROVAL_ACTIVE] if lifecycle == "active" else
                [_HISTORICAL_CORRUPTED] if lifecycle in ("hidden", "wrong_identity") else None)
    before = store.list_records(), list(revoked)
    _assert_settled(harness, default_entry, now=later, expected=expected,
                    calls=[] if expected else ["secret", "dispatch"])
    assert revoked == before[1] and all(store.get(r["lease_id"]) == r for r in before[0])
    assert store.get(other["lease_id"]) == other_before
    assert old in _read_status(harness)["tasks"][1][bridge.ISSUANCE_HISTORY_FIELD]


@pytest.mark.parametrize("withdrawn", [False, True])
@pytest.mark.parametrize("refusal_cas", ["normal", "unrelated_update", "two_unrelated_updates", "replaced_reservation"])
def test_first_write_snapshot_cannot_be_rebased_onto_the_first_read(
    harness: dict, default_entry: dict, isolated_native_store, monkeypatch: pytest.MonkeyPatch,
    withdrawn: bool, refusal_cas: str,
) -> None:
    store, replace, _ = isolated_native_store
    other = _lease_for(harness, dict(harness["request"], approval_id="other", nonce="other"), NOW - timedelta(hours=1))
    before_other = store.get(other["lease_id"])
    issued, competing, originals = store.record_issued, [], []

    def record_issued(*args, **kwargs):
        original = issued(*args, **kwargs)
        originals.append(copy.deepcopy(original))
        row = dict(original, issued_by="competing-writer")
        replace(row["lease_id"], row)
        competing.append(copy.deepcopy(row))
        if withdrawn and refusal_cas != "two_unrelated_updates":
            status = _read_status(harness)
            status["tasks"][1][bridge.REQUEST_FIELD]["status"] = "withdrawn"
            harness["status_path"].write_text(json.dumps(status))
        return original

    monkeypatch.setattr(store, "record_issued", record_issued)
    revoked = _count_revocations(harness, monkeypatch)
    rejected = []
    def commit(config, status):
        limit = 2 if refusal_cas == "two_unrelated_updates" else 1
        if refusal_cas != "normal" and len(rejected) < limit and status["tasks"][1][bridge.ISSUANCE_FIELD]["state"] == "blocked":
            latest = _read_status(harness)
            latest["tasks"][1]["concurrent_note"] = f"retain this update {len(rejected) + 1}"
            if refusal_cas == "replaced_reservation":
                latest["tasks"][1][bridge.ISSUANCE_FIELD]["receipt"]["lease_state_uncertain"] = True
            assert harness["commit"](config, latest)
            rejected.append(copy.deepcopy(latest))
        return harness["commit"](config, status)

    assert default_entry["run"](commit=commit)
    assert len(competing) == 1 and default_entry["calls"] == ["secret"] and not revoked
    assert store.get(competing[0]["lease_id"]) == competing[0]
    assert store.get(other["lease_id"]) == before_other
    task = _read_status(harness)["tasks"][1]
    if refusal_cas == "two_unrelated_updates":
        assert len(rejected) == 2 and task[bridge.ISSUANCE_FIELD]["state"] == "issuing"
        receipt = task[bridge.ISSUANCE_FIELD]["receipt"]
        assert len(receipt["owned_lease_receipts"]) == 1
        assert receipt["owned_lease_receipts"][0]["durable_record_digest"] == bridge._stable_digest(
            bridge._immutable_record(originals[0]), ensure_ascii=True,
        )
        status = _read_status(harness)
        if withdrawn:
            status["tasks"][1][bridge.REQUEST_FIELD]["status"] = "withdrawn"
        assert harness["commit"](harness["config"], status)
        assert default_entry["run"]()
        task = _read_status(harness)["tasks"][1]
    if refusal_cas == "replaced_reservation":
        assert _read_status(harness) == rejected[0]
        default_entry["run"]()
    else:
        assert task[bridge.ISSUANCE_FIELD]["state"] == "blocked"
    if rejected:
        assert task["concurrent_note"] == f"retain this update {len(rejected)}"
    evidence = harness["status_path"].read_bytes(), store.list_records()
    assert not default_entry["run"]()
    assert (harness["status_path"].read_bytes(), store.list_records()) == evidence
    assert default_entry["calls"] == ["secret"] and not revoked
    if refusal_cas != "replaced_reservation":
        later = NOW + timedelta(minutes=6)
        _approve(harness, "after-changed-original", later)
        _assert_settled(harness, default_entry, now=later, expected=[_HISTORICAL_CORRUPTED], calls=[])
        assert not revoked and store.get(competing[0]["lease_id"]) == competing[0]
        assert store.get(other["lease_id"]) == before_other


@pytest.mark.parametrize("boundary", ["terminal", "expired_submission", "blocked_submission_race"])
@pytest.mark.parametrize("changed_original", [False, True])
def test_every_confirmed_original_survives_terminal_and_publication_paths(
    harness: dict, default_entry: dict, isolated_native_store, monkeypatch: pytest.MonkeyPatch,
    boundary: str, changed_original: bool,
) -> None:
    store, replace, _ = isolated_native_store
    request = _approve(harness, "a", NOW, expires_at=(NOW + timedelta(seconds=60)).isoformat())
    first = _lease_for(harness, request, NOW)
    other = _lease_for(harness, dict(request, approval_id="other", nonce="other"), NOW - timedelta(hours=1))
    other_before = store.get(other["lease_id"])
    originals = [store.get(first["lease_id"])]
    clock, introduced, raced = [NOW], [], []
    if boundary == "terminal":
        store.revoke(first, reason="test terminal original", expected_record=originals[0])
    twin = dict(first, lease_id="lease-" + "b" * 32)
    twin["signature"] = native_lease.sign_lease(twin, private_key=harness["private_key"])
    revoked = _count_revocations(harness, monkeypatch)

    def commit(config, status):
        issuance = status["tasks"][1][bridge.ISSUANCE_FIELD]
        landed = harness["commit"](config, status) if issuance["state"] != "blocked" else None
        if issuance["state"] == "issued" and not introduced:
            introduced.append(True)
            originals.append(copy.deepcopy(store.record_issued(twin)))
            if boundary == "expired_submission":
                clock[0] = NOW + timedelta(seconds=61)
                harness["store_clock"][0] = clock[0]
        if issuance["state"] == "blocked":
            if boundary == "blocked_submission_race" and not raced:
                latest = _read_status(harness)
                latest["tasks"][1]["concurrent_note"] = "retain after duplicate cleanup"
                assert harness["commit"](config, latest)
                raced.append(True)
            landed = harness["commit"](config, status)
        return landed

    assert default_entry["run"](commit=commit, clock=lambda: clock[0])
    task = _read_status(harness)["tasks"][1]
    state = task[bridge.ISSUANCE_FIELD]["state"]
    assert state == {"terminal": "blocked", "expired_submission": "expired_before_dispatch",
                     "blocked_submission_race": "issued"}[boundary]
    receipt = task[bridge.ISSUANCE_FIELD]["receipt"]
    pointers = {row["lease_id"]: row for row in receipt["owned_lease_receipts"]}
    assert set(pointers) == {row["lease_id"] for row in originals}
    for original in originals:
        assert pointers[original["lease_id"]]["durable_record_digest"] == bridge._stable_digest(
            bridge._immutable_record(original), ensure_ascii=True,
        )
    assert len(revoked) == (2 if boundary == "blocked_submission_race" else 0)
    assert default_entry["calls"] == [] and store.get(other["lease_id"]) == other_before
    if raced:
        assert task["concurrent_note"] == "retain after duplicate cleanup"
    if boundary == "blocked_submission_race":
        # Duplicate cleanup succeeded, while only the terminal board CAS lost.
        # Recovery settles the same pending checkpoint without signing, delivery
        # or revoking either original a second time.
        durable = store.list_records(), list(revoked)
        assert default_entry["run"](clock=lambda: clock[0])
        task = _read_status(harness)["tasks"][1]
        assert task[bridge.ISSUANCE_FIELD]["state"] == "blocked"
        assert task[bridge.ISSUANCE_FIELD]["receipt"]["owned_lease_receipts"] == receipt["owned_lease_receipts"]
        assert task["concurrent_note"] == "retain after duplicate cleanup"
        assert (store.list_records(), list(revoked)) == durable
        assert default_entry["calls"] == []
    settled = harness["status_path"].read_bytes(), store.list_records(), list(revoked)
    assert not default_entry["run"](clock=lambda: clock[0])
    assert (harness["status_path"].read_bytes(), store.list_records(), list(revoked)) == settled
    if changed_original:
        last = originals[-1]
        row = store.get(last["lease_id"])
        row["issued_by"] = "rebound-after-terminal"
        replace(row["lease_id"], row)
    later = NOW + timedelta(minutes=6)
    _approve(harness, "after-terminal-originals", later)
    _assert_settled(harness, default_entry, now=later,
                    expected=[_HISTORICAL_CORRUPTED] if changed_original else None,
                    calls=[] if changed_original else ["secret", "dispatch"])
    assert len(revoked) == (2 if boundary == "blocked_submission_race" else 0)
    assert store.get(other["lease_id"]) == other_before


@pytest.mark.parametrize("checkpoint_cas", ["unrelated_update", "replaced_request"])
def test_prewrite_checkpoint_refusal_never_attempts_native_persistence(
    harness: dict, default_entry: dict, isolated_native_store, monkeypatch: pytest.MonkeyPatch,
    checkpoint_cas: str,
) -> None:
    store, _, _ = isolated_native_store
    original_records = store.list_records()
    rejected, writes = [], []
    native_write = store.record_issued

    def commit(config, status):
        record = status["tasks"][1][bridge.ISSUANCE_FIELD]
        if record["state"] == "issuing" and record["receipt"].get("owned_lease_receipts"):
            latest = _read_status(harness)
            latest["tasks"][1]["concurrent_note"] = "retain checkpoint competitor"
            if checkpoint_cas == "replaced_request":
                latest["tasks"][1][bridge.REQUEST_FIELD].update(approval_id="approval-new", nonce="nonce-new")
            assert harness["commit"](config, latest)
            rejected.append(copy.deepcopy(latest))
        return harness["commit"](config, status)

    def record_issued(lease, **kwargs):
        before_write = kwargs["before_write"]
        def checkpoint(row):
            accepted = before_write(row)
            assert accepted is False
            assert store.get(row["lease_id"]) is None
            writes.append(False)
            return accepted
        return native_write(lease, **dict(kwargs, before_write=checkpoint))

    monkeypatch.setattr(store, "record_issued", record_issued)
    revoked = _count_revocations(harness, monkeypatch)
    assert default_entry["run"](commit=commit)
    assert writes == [False] and len(rejected) == 1
    assert store.list_records() == original_records and not revoked
    assert default_entry["calls"] == ["secret"]
    task = _read_status(harness)["tasks"][1]
    assert task["concurrent_note"] == "retain checkpoint competitor"
    refused = task[bridge.ISSUANCE_FIELD]
    assert refused["state"] == "blocked" and refused["receipt"]["issuance_not_attempted"] is True
    assert refused["receipt"]["errors"] == [bridge._AUTHORIZATION_CHANGED]
    monkeypatch.setattr(store, "record_issued", native_write)
    if checkpoint_cas == "replaced_request":
        # The newer approval is already on the board: it dispatches exactly once.
        assert task[bridge.REQUEST_FIELD] == rejected[0]["tasks"][1][bridge.REQUEST_FIELD]
        _assert_settled(harness, default_entry, now=NOW, expected=None, calls=["secret", "dispatch"])
        assert _read_status(harness)["tasks"][1][bridge.ISSUANCE_HISTORY_FIELD] == [refused]
    else:
        before = harness["status_path"].read_bytes()
        assert not default_entry["run"]()
        assert harness["status_path"].read_bytes() == before
        _approve(harness, "after-no-write", NOW)
        _assert_settled(harness, default_entry, now=NOW, expected=None, calls=["secret", "dispatch"])


@pytest.mark.parametrize("when", ["reserved", "initial", "before_sign"])
def test_authorization_replaced_before_signing_leaves_no_unknown_write(
    harness: dict, default_entry: dict, isolated_native_store, monkeypatch: pytest.MonkeyPatch, when: str,
) -> None:
    store, _, _ = isolated_native_store
    other, other_row = integration_tests._record_other_task_lease(harness)
    before, external, fired = store.list_records(), bridge.subprocess.run, []

    def replace_request():
        fired.append(True)
        status = _read_status(harness)
        task = status["tasks"][1]
        task[bridge.REQUEST_FIELD].update(approval_id="approval-new", nonce="nonce-new")
        task["concurrent_note"] = "retain competitor"
        harness["status_path"].write_text(json.dumps(status))

    def external_run(command, **kwargs):
        result = external(command, **kwargs)
        moment = command[0] == "gcloud" if when == "before_sign" else command[:2] == ["git", "ls-remote"]
        if not fired and moment:
            replace_request()
        return result

    def commit(config, status):
        landed = harness["commit"](config, status)
        if when == "reserved" and not fired:
            replace_request()
        return landed

    monkeypatch.setattr(bridge.subprocess, "run", external_run)
    revoked = _count_revocations(harness, monkeypatch)
    assert default_entry["run"](commit=commit)
    task = _read_status(harness)["tasks"][1]
    refused = task[bridge.ISSUANCE_FIELD]
    assert fired == [True] and store.list_records() == before and not revoked
    assert refused["state"] == "blocked" and refused["approval_id"] != "approval-new"
    assert refused["receipt"]["issuance_not_attempted"] is True
    assert refused["receipt"]["errors"] == [bridge._AUTHORIZATION_CHANGED]
    assert (task[bridge.REQUEST_FIELD]["approval_id"], task["concurrent_note"]) == ("approval-new", "retain competitor")
    _assert_settled(harness, default_entry, now=NOW, expected=None, calls=["secret", "dispatch"])
    task = _read_status(harness)["tasks"][1]
    assert task[bridge.ISSUANCE_HISTORY_FIELD] == [refused] and task["concurrent_note"] == "retain competitor"
    assert store.get(other["lease_id"]) == other_row and not revoked


@pytest.mark.parametrize("where", ["board", "archive_task", "archive_terminal"])
@pytest.mark.parametrize(
    "state",
    [None, True, 7, "omitted", "unknown_status", "in_progress", "done"],
)
@pytest.mark.parametrize("boundary", ["initial", "before_dispatch"])
def test_dependency_evidence_uses_the_same_status_type_at_each_boundary(
    harness: dict, default_entry: dict, isolated_native_store, monkeypatch: pytest.MonkeyPatch,
    where: str, state, boundary: str,
) -> None:
    store, _, _ = isolated_native_store
    request = _approve(harness, "a", NOW)
    lease = _lease_for(harness, request, NOW)
    before = store.get(lease["lease_id"])
    _interrupt_issuance(harness, request, NOW)
    other = _lease_for(harness, dict(request, approval_id="other", nonce="other"), NOW - timedelta(hours=1))
    other_before = store.get(other["lease_id"])
    fired = []

    def change_dependency():
        fired.append(True)
        status = _read_status(harness)
        if where == "board":
            if state == "omitted":
                status["tasks"][0].pop("status")
            else:
                status["tasks"][0]["status"] = state
        else:
            from task_archive import archive_task_path
            status["tasks"][0] = {"id": "UNRELATED-DONE", "status": "done"}
            archive = harness["root"] / "ai-task-archive/tasks"
            archive.mkdir(parents=True)
            snapshot = {"task": {"id": DEPENDENCY_ID}}
            if state != "omitted":
                if where == "archive_task":
                    snapshot["task"]["status"] = state
                else:
                    snapshot["terminal_status"] = state
            (archive / archive_task_path(DEPENDENCY_ID).name).write_text(json.dumps(snapshot))
        harness["status_path"].write_text(json.dumps(status))

    # Keep the fixture's release-task index stable for its dispatch observer.
    # An archived dependency is represented by an unrelated board row, not by
    # deleting that index altogether.
    original_get = store.get
    orig_commit = harness["commit"]

    def get(lease_id):
        row = original_get(lease_id)
        if not fired and (boundary == "initial_get" or (
            where == "board"
            and _read_status(harness)["tasks"][1].get(bridge.ISSUANCE_FIELD, {}).get("state") == "issued"
        )):
            change_dependency()
        return row

    def commit_after_issued(config, cand):
        ok = orig_commit(config, cand)
        if (
            ok
            and not fired
            and boundary == "before_dispatch"
            and where != "board"
            and cand["tasks"][1].get(bridge.ISSUANCE_FIELD, {}).get("state") == "issued"
        ):
            change_dependency()
        return ok

    if boundary == "initial":
        change_dependency()
    else:
        if boundary == "initial_get":
            status = _read_status(harness)
            status["tasks"][0]["status"] = "in_progress"
            harness["status_path"].write_text(json.dumps(status))
        monkeypatch.setattr(store, "get", get)
    revoked = _count_revocations(harness, monkeypatch)
    expected = None if state == "done" else ["required dependency expected 'done'"]
    orig_run = default_entry["run"]
    if boundary == "before_dispatch" and where != "board":
        default_entry["run"] = lambda **kw: orig_run(commit=commit_after_issued, **kw)
    try:
        _assert_settled(harness, default_entry, now=NOW, expected=expected,
                        calls=["dispatch"] if expected is None else [])
    finally:
        default_entry["run"] = orig_run
    assert fired and not revoked and store.get(lease["lease_id"]) == before
    assert store.get(other["lease_id"]) == other_before


@pytest.mark.parametrize("sync_change", ["approved_at", "new_approval", "withdrawn", "unrelated_note"])
def test_prewrite_postsync_authorization_mutations_and_recovery_binding(
    harness: dict, default_entry: dict, isolated_native_store, monkeypatch: pytest.MonkeyPatch,
    sync_change: str,
) -> None:
    store, _, _ = isolated_native_store
    other, other_row = integration_tests._record_other_task_lease(harness)
    before_records = store.list_records()
    supervisor = integration_tests.supervisor
    original_sync = supervisor.sync_status_pipeline
    native_write = store.record_issued
    synced, accepted_results, written_ids = [], [], []
    competitor_status = []

    def mutate_during_sync(config):
        ok = original_sync(config)
        current = _read_status(harness)
        issuance = current["tasks"][1].get(bridge.ISSUANCE_FIELD, {})
        if (
            not synced
            and issuance.get("state") == "issuing"
            and issuance.get("receipt", {}).get("owned_lease_receipts")
        ):
            synced.append(True)
            monkeypatch.setattr(supervisor, "sync_status_pipeline", original_sync)
            try:
                task = current["tasks"][1]
                if sync_change == "approved_at":
                    task[bridge.REQUEST_FIELD]["approved_at"] = (NOW - timedelta(seconds=1)).isoformat()
                elif sync_change == "new_approval":
                    task[bridge.REQUEST_FIELD] = dict(
                        task[bridge.REQUEST_FIELD],
                        approval_id="approval-sync-new",
                        nonce="nonce-sync-new",
                        approved_at=NOW.isoformat(),
                        expires_at=(NOW + timedelta(minutes=5)).isoformat(),
                    )
                elif sync_change == "withdrawn":
                    task[bridge.REQUEST_FIELD]["status"] = "withdrawn"
                else:
                    task["concurrent_note"] = "retain sync competitor"
                assert harness["commit"](config, current)
                competitor_status.append(copy.deepcopy(current))
            finally:
                monkeypatch.setattr(supervisor, "sync_status_pipeline", mutate_during_sync)
        return ok

    def record_issued(lease, **kwargs):
        before_write = kwargs["before_write"]

        def checkpoint(row):
            accepted = before_write(row)
            accepted_results.append(accepted)
            if accepted:
                written_ids.append(row["lease_id"])
            return accepted

        return native_write(lease, **dict(kwargs, before_write=checkpoint))

    monkeypatch.setattr(supervisor, "sync_status_pipeline", mutate_during_sync)
    monkeypatch.setattr(store, "record_issued", record_issued)
    revoked = _count_revocations(harness, monkeypatch)

    default_entry["run"]()
    assert synced == [True]
    assert len(competitor_status) == 1
    assert store.get(other["lease_id"]) == other_row

    if sync_change == "unrelated_note":
        assert accepted_results == [True]
        assert len(written_ids) == 1
        assert default_entry["calls"] == ["secret", "dispatch"]
        assert not revoked
        task = _read_status(harness)["tasks"][1]
        assert task["concurrent_note"] == "retain sync competitor"
        assert task[bridge.ISSUANCE_FIELD]["state"] == "dispatched"
        settled = harness["status_path"].read_bytes(), store.list_records()
        assert not default_entry["run"]()
        assert (harness["status_path"].read_bytes(), store.list_records()) == settled
        assert default_entry["calls"] == ["secret", "dispatch"]
    else:
        assert accepted_results == [False]
        assert written_ids == []
        assert store.list_records() == before_records
        assert default_entry["calls"] == ["secret"]
        assert not revoked
        after_first = _read_status(harness)
        assert after_first["tasks"][1][bridge.REQUEST_FIELD] == competitor_status[0]["tasks"][1][bridge.REQUEST_FIELD]
        b_rec = after_first["tasks"][1][bridge.ISSUANCE_FIELD]
        assert b_rec["state"] == "blocked"
        assert b_rec["receipt"].get("issuance_not_attempted") is True
        assert not b_rec["receipt"].get("lease_state_uncertain")
        assert not b_rec["receipt"].get("related_lease_ids")
        assert not b_rec["receipt"].get("owned_lease_receipts")
        if sync_change == "new_approval":
            # Competitor already installed a brand-new legal approval; next cycle dispatches it once.
            assert default_entry["run"]()
            assert default_entry["calls"] == ["secret", "secret", "dispatch"]
            assert not revoked
            after_second = _read_status(harness)["tasks"][1]
            assert after_second[bridge.ISSUANCE_FIELD]["state"] == "dispatched"
            assert after_second[bridge.ISSUANCE_FIELD]["approval_id"] == "approval-sync-new"
            assert b_rec in after_second[bridge.ISSUANCE_HISTORY_FIELD]
            pinned = harness["status_path"].read_bytes()
            assert not default_entry["run"]()
            assert harness["status_path"].read_bytes() == pinned
            assert store.get(other["lease_id"]) == other_row
        else:
            pinned = harness["status_path"].read_bytes()
            assert not default_entry["run"]()
            assert harness["status_path"].read_bytes() == pinned
            assert store.list_records() == before_records
            assert default_entry["calls"] == ["secret"]
            assert not revoked
            assert store.get(other["lease_id"]) == other_row
            # Brand-new legal approval C dispatches once after the confirmed no-write checkpoint.
            later = NOW + timedelta(minutes=6)
            _approve(harness, "c-after-sync-mutation", later)
            _assert_settled(harness, default_entry, now=later, expected=None, calls=["secret", "dispatch"])
            assert b_rec in _read_status(harness)["tasks"][1][bridge.ISSUANCE_HISTORY_FIELD]
            assert store.get(other["lease_id"]) == other_row


def test_recovery_rejects_modified_request_approved_at_same_fingerprint(
    harness: dict, default_entry: dict, isolated_native_store, monkeypatch: pytest.MonkeyPatch,
) -> None:
    store, _, _ = isolated_native_store
    other, other_row = integration_tests._record_other_task_lease(harness)
    request = _approve(harness, "a", NOW)
    lease = _lease_for(harness, request, NOW)
    original_row = store.get(lease["lease_id"])
    _interrupt_issuance(harness, request, NOW)
    status = _read_status(harness)
    status["tasks"][1][bridge.REQUEST_FIELD]["approved_at"] = (NOW - timedelta(seconds=1)).isoformat()
    harness["status_path"].write_text(json.dumps(status), encoding="utf-8")
    pinned = harness["status_path"].read_bytes()
    revoked = _count_revocations(harness, monkeypatch)
    for _ in range(2):
        assert not default_entry["run"]()
        assert harness["status_path"].read_bytes() == pinned
        assert store.get(lease["lease_id"]) == original_row
        assert store.get(other["lease_id"]) == other_row
        assert default_entry["calls"] == []
        assert not revoked


@pytest.mark.parametrize("withdrawn", [False, True])
@pytest.mark.parametrize("damage", ["missing_digest", "empty_object", "intact"])
def test_explicit_owned_lease_receipts_strict_validation(
    harness: dict, default_entry: dict, isolated_native_store, monkeypatch: pytest.MonkeyPatch,
    withdrawn: bool, damage: str,
) -> None:
    store, replace, _ = isolated_native_store
    other = _lease_for(harness, dict(harness["request"], approval_id="other", nonce="other"), NOW - timedelta(hours=1))
    before_other = store.get(other["lease_id"])
    issued, competing, originals = store.record_issued, [], []

    def record_issued(*args, **kwargs):
        original = issued(*args, **kwargs)
        originals.append(copy.deepcopy(original))
        row = dict(original, issued_by="competing-writer")
        replace(row["lease_id"], row)
        competing.append(copy.deepcopy(row))
        return original

    monkeypatch.setattr(store, "record_issued", record_issued)
    revoked = _count_revocations(harness, monkeypatch)
    rejected = []

    def commit(config, status):
        if len(rejected) < 2 and status["tasks"][1][bridge.ISSUANCE_FIELD]["state"] == "blocked":
            latest = _read_status(harness)
            latest["tasks"][1]["concurrent_note"] = f"retain this update {len(rejected) + 1}"
            assert harness["commit"](config, latest)
            rejected.append(copy.deepcopy(latest))
        return harness["commit"](config, status)

    assert default_entry["run"](commit=commit)
    assert len(rejected) == 2 and len(competing) == 1
    status = _read_status(harness)
    task = status["tasks"][1]
    assert task[bridge.ISSUANCE_FIELD]["state"] == "issuing"
    if withdrawn:
        status["tasks"][1][bridge.REQUEST_FIELD]["status"] = "withdrawn"
    if damage == "missing_digest":
        task[bridge.ISSUANCE_FIELD]["receipt"]["owned_lease_receipts"][0].pop("durable_record_digest")
    elif damage == "empty_object":
        task[bridge.ISSUANCE_FIELD]["receipt"]["owned_lease_receipts"][0] = {}
    assert harness["commit"](harness["config"], status)
    damaged_issuance = copy.deepcopy(task[bridge.ISSUANCE_FIELD])
    monkeypatch.setattr(store, "record_issued", issued)

    for _ in range(2):
        default_entry["run"]()
        assert default_entry["calls"] == ["secret"]
        assert not revoked
        assert store.get(competing[0]["lease_id"]) == competing[0]
        assert store.get(other["lease_id"]) == before_other
        current_task = _read_status(harness)["tasks"][1]
        assert current_task["concurrent_note"] == "retain this update 2"
        if damage in ("missing_digest", "empty_object"):
            assert current_task[bridge.ISSUANCE_FIELD] == damaged_issuance
        else:
            assert current_task[bridge.ISSUANCE_FIELD]["state"] == "blocked"
            assert current_task[bridge.ISSUANCE_FIELD]["receipt"]["errors"]

    if damage in ("missing_digest", "empty_object"):
        activity = harness["activity_path"].read_text(encoding="utf-8")
        assert "KeyError" not in activity and "Traceback" not in activity
        assert _HISTORICAL_CORRUPTED in activity

    # New approval C after expiry must still refuse when original receipt is damaged or altered.
    later = NOW + timedelta(minutes=6)
    _approve(harness, "after-explicit-check", later)
    if damage in ("missing_digest", "empty_object"):
        pinned = harness["status_path"].read_bytes()
        assert not default_entry["run"](now=later)
        assert harness["status_path"].read_bytes() == pinned
        assert _read_status(harness)["tasks"][1][bridge.ISSUANCE_FIELD] == damaged_issuance
        assert default_entry["calls"] == ["secret"]
        activity = harness["activity_path"].read_text(encoding="utf-8")
        assert "KeyError" not in activity and "Traceback" not in activity
        assert _HISTORICAL_CORRUPTED in activity
    else:
        _assert_settled(harness, default_entry, now=later, expected=[_HISTORICAL_CORRUPTED], calls=[])
    assert not revoked
    assert store.get(competing[0]["lease_id"]) == competing[0]
    assert store.get(other["lease_id"]) == before_other


@pytest.mark.parametrize(
    "terminal_state, damage",
    [
        (state, damage)
        for state in ("blocked", "dispatched", "expired_before_dispatch")
        for damage in ("missing_digest", "empty_object", "missing_field", "intact")
    ],
)
def test_terminal_owned_lease_receipts(
    harness: dict, default_entry: dict, isolated_native_store,
    monkeypatch: pytest.MonkeyPatch, terminal_state: str, damage: str,
) -> None:
    store, replace, _ = isolated_native_store
    other, other_row = integration_tests._record_other_task_lease(harness)
    request = _approve(harness, "a", NOW, expires_at=(NOW + timedelta(seconds=60)).isoformat())
    lease = _lease_for(harness, request, NOW)
    orig_row = store.get(lease["lease_id"])
    _interrupt_issuance(harness, request, NOW)
    clock = [NOW]

    def submit(config, status):
        landed = harness["commit"](config, status)
        if landed and status["tasks"][1][bridge.ISSUANCE_FIELD]["state"] == "issued" and terminal_state == "expired_before_dispatch":
            clock[0] = NOW + timedelta(seconds=61)
            harness["store_clock"][0] = clock[0]
        return landed

    if terminal_state == "blocked":
        store.revoke(lease, reason="confirmed cancellation", expected_record=orig_row)
    revoked = _count_revocations(harness, monkeypatch)
    assert default_entry["run"](commit=submit, clock=lambda: clock[0])
    status = _read_status(harness)
    issuance = status["tasks"][1][bridge.ISSUANCE_FIELD]
    assert issuance["state"] == terminal_state
    assert "request_digest" in issuance
    if damage == "missing_digest":
        issuance["receipt"]["owned_lease_receipts"][0].pop("durable_record_digest")
    elif damage == "empty_object":
        issuance["receipt"]["owned_lease_receipts"][0] = {}
    elif damage == "missing_field":
        issuance["receipt"].pop("owned_lease_receipts")
        # Mutate unsigned audit field while keeping original signature & terminal state valid.
        mutated = store.get(lease["lease_id"])
        mutated["issued_by"] = "tampered-after-missing-field"
        replace(lease["lease_id"], mutated)
    harness["status_path"].write_text(json.dumps(status), encoding="utf-8")
    preserved = copy.deepcopy(issuance)
    before_calls = list(default_entry["calls"])
    before_revoked = list(revoked)
    later = NOW + timedelta(minutes=6)
    _approve(harness, "c-after-terminal", later)
    damaged = damage in ("missing_digest", "empty_object", "missing_field")
    if damaged:
        if damage == "missing_field" and preserved["receipt"].get("lease_id") is None:
            # New-writer blocked(lease_id=None) keeps other-approval pointers legal while
            # refusing its own dropped original via _disallow_owner_fingerprint.
            _assert_settled(harness, default_entry, now=later, expected=[_HISTORICAL_CORRUPTED], calls=[])
        else:
            pinned = harness["status_path"].read_bytes()
            for _ in range(2):
                assert not default_entry["run"](now=later)
                assert harness["status_path"].read_bytes() == pinned
                assert _read_status(harness)["tasks"][1][bridge.ISSUANCE_FIELD] == preserved
            activity = harness["activity_path"].read_text(encoding="utf-8")
            assert "KeyError" not in activity and "Traceback" not in activity
            assert _HISTORICAL_CORRUPTED in activity
    else:
        _assert_settled(harness, default_entry, now=later, expected=None, calls=["secret", "dispatch"])
        assert preserved in _read_status(harness)["tasks"][1][bridge.ISSUANCE_HISTORY_FIELD]
    assert default_entry["calls"] == before_calls + ([] if damaged else ["secret", "dispatch"])
    assert revoked == before_revoked
    assert store.get(other["lease_id"]) == other_row


@pytest.mark.parametrize("read_index", [1, 2])
@pytest.mark.parametrize(
    "mode",
    ["valid_b", "preissuance_refusal", "manifest_instability", "lost_receipt_control"],
)
def test_fresh_b_unrelated_note_on_archive_read_preserves_evidence(
    harness: dict, default_entry: dict, isolated_native_store, monkeypatch: pytest.MonkeyPatch,
    read_index: int, mode: str,
) -> None:
    store, replace, _ = isolated_native_store
    other, other_row = integration_tests._record_other_task_lease(harness)
    archive = harness["root"] / "ai-task-archive/tasks"
    archive.mkdir(parents=True, exist_ok=True)
    snapshot = archive / "UNRELATED-DONE.json"
    snapshot.write_text(json.dumps({"task": {"id": "UNRELATED-DONE", "status": "done"}}), encoding="utf-8")
    manifest_path = harness["root"] / "docs/evidence/gates/RELEASE_MANIFEST.json"

    _approve(harness, "a", NOW)
    _assert_settled(harness, default_entry, now=NOW, expected=None, calls=["secret", "dispatch"])
    later = NOW + timedelta(minutes=6)
    req_b = _approve(harness, "b", later)
    b_fp = bridge.request_fingerprint(TASK_ID, req_b)

    if mode == "lost_receipt_control":
        orig_rec = store.record_issued
        written_b = []

        def lost_record(lease, **kwargs):
            rec = orig_rec(lease, **kwargs)
            written_b.append(copy.deepcopy(rec))
            raise native_lease.LeaseStateError("simulated lost receipt")

        monkeypatch.setattr(store, "record_issued", lost_record)
        revoked = _count_revocations(harness, monkeypatch)
        assert default_entry["run"](now=later)
        assert len(written_b) == 1
        b_rec = _read_status(harness)["tasks"][1][bridge.ISSUANCE_FIELD]
        assert b_rec["state"] == "issuing"
        assert written_b[0]["lease_id"] in [r["lease_id"] for r in b_rec["receipt"]["owned_lease_receipts"]]
        monkeypatch.setattr(store, "record_issued", orig_rec)
        # Hide B's persisted row to prove lost-receipt control refuses C even without listing match.
        hidden = copy.deepcopy(written_b[0])
        hidden["lease"] = None
        replace(hidden["lease_id"], hidden)
        c_later = later + timedelta(minutes=6)
        _approve(harness, "c", c_later)
        _assert_settled(harness, default_entry, now=c_later, expected=[_HISTORICAL_CORRUPTED], calls=[])
        assert not revoked and store.get(other["lease_id"]) == other_row
        return

    read_text = Path.read_text
    count = [0]
    fired = []
    before_count = len(store.list_records())

    def archive_read(file, *args, **kwargs):
        result = read_text(file, *args, **kwargs)
        if file == snapshot and not fired:
            cur = _read_status(harness)["tasks"][1].get(bridge.ISSUANCE_FIELD, {})
            if cur.get("state") == "issuing" and cur.get("request_fingerprint") == b_fp:
                count[0] += 1
                if count[0] == read_index:
                    fired.append(True)
                    latest = _read_status(harness)
                    latest["tasks"][1]["concurrent_note"] = f"note at archive read {read_index}"
                    if mode == "preissuance_refusal":
                        latest["tasks"][0]["status"] = "in_progress"
                    elif mode == "manifest_instability":
                        manifest_path.unlink()
                    assert harness["commit"](harness["config"], latest)
        return result

    monkeypatch.setattr(Path, "read_text", archive_read)
    revoked = _count_revocations(harness, monkeypatch)
    before_calls = list(default_entry["calls"])
    default_entry["run"](now=later)
    assert fired == [True]
    assert not revoked
    assert store.get(other["lease_id"]) == other_row
    task = _read_status(harness)["tasks"][1]
    assert task["concurrent_note"] == f"note at archive read {read_index}"

    if mode == "valid_b":
        assert task[bridge.ISSUANCE_FIELD]["state"] == "dispatched"
        assert default_entry["calls"] == before_calls + ["secret", "dispatch"]
        assert len(store.list_records()) == before_count + 1
        settled = harness["status_path"].read_bytes(), store.list_records()
        assert not default_entry["run"](now=later)
        assert (harness["status_path"].read_bytes(), store.list_records()) == settled
        c_later = later + timedelta(minutes=6)
        _approve(harness, "c", c_later)
        _assert_settled(harness, default_entry, now=c_later, expected=None, calls=["secret", "dispatch"])
    else:
        b_rec = task[bridge.ISSUANCE_FIELD]
        assert b_rec["state"] == "blocked"
        assert b_rec["receipt"].get("issuance_not_attempted") is True
        assert "lease_state_uncertain" not in b_rec["receipt"]
        assert len(store.list_records()) == before_count
        expected_b_calls = [] if (read_index == 1 and mode != "manifest_instability") else ["secret"]
        assert default_entry["calls"] == before_calls + expected_b_calls
        # Same B must not retry.
        settled = harness["status_path"].read_bytes(), store.list_records()
        assert not default_entry["run"](now=later)
        assert (harness["status_path"].read_bytes(), store.list_records()) == settled
        # Restore condition and allow brand new C once.
        status = _read_status(harness)
        status["tasks"][0]["status"] = "done"
        harness["status_path"].write_text(json.dumps(status), encoding="utf-8")
        manifest_path.write_text(json.dumps(harness["manifest"]), encoding="utf-8")
        c_later = later + timedelta(minutes=6)
        _approve(harness, "c", c_later)
        _assert_settled(harness, default_entry, now=c_later, expected=None, calls=["secret", "dispatch"])
        assert b_rec in _read_status(harness)["tasks"][1][bridge.ISSUANCE_HISTORY_FIELD]
    assert store.get(other["lease_id"]) == other_row


@pytest.mark.parametrize("refusal", ["b_active_a", "b_missing_key", "b_unreadable_archive", "b_lost_receipt"])
@pytest.mark.parametrize("original", ["absent", "hidden", "active", "expired", "revoked", "other_card"])
def test_earlier_writer_refusal_is_settled_only_by_its_original(
    harness: dict, default_entry: dict, isolated_native_store, historical_writer_output: dict,
    monkeypatch: pytest.MonkeyPatch, refusal: str, original: str,
) -> None:
    """One message was written both with and without an original; only the store tells."""
    store, replace, _ = isolated_native_store
    other, other_row = integration_tests._record_other_task_lease(harness)
    fixture = copy.deepcopy(historical_writer_output["v166_dev_5f5d5624"])
    a_dispatched, a_record, entry, row = (fixture[key] for key in ("a_dispatched", "a_record", refusal, "b_lost_record"))
    replace(a_record["lease_id"], a_record)
    request = _approve(harness, "b", NOW)
    assert bridge.request_fingerprint(TASK_ID, request) == entry["request_fingerprint"]
    later = NOW + timedelta(minutes=30 if original == "expired" else 6)
    if original in ("hidden", "active", "expired", "revoked"):
        replace(row["lease_id"], dict(row, lease=None) if original == "hidden" else row)
    if original == "revoked":
        harness["store_clock"][0] = later
        store.revoke(row["lease"], reason="refused by the earlier writer")
    status = _read_status(harness)
    receipts = {bridge.ISSUANCE_HISTORY_FIELD: [a_dispatched], bridge.ISSUANCE_FIELD: entry}
    if original == "other_card":
        # The staging deploy card keeps this exact receipt on the live board.
        status["tasks"].append({"id": "OTHER-DEPLOY-CARD", **receipts})
    else:
        status["tasks"][1].update(receipts)
    harness["status_path"].write_text(json.dumps(status), encoding="utf-8")
    if original != "other_card":
        # The refused approval itself never retries after the upgrade.
        assert not default_entry["run"](now=later) and _read_status(harness) == status
    durable, revoked = store.list_records(), _count_revocations(harness, monkeypatch)
    _approve(harness, "c", later)
    expected = {"absent": [_HISTORICAL_CORRUPTED], "hidden": [_HISTORICAL_CORRUPTED],
                "active": [bridge._OTHER_APPROVAL_ACTIVE]}.get(original)
    _assert_settled(harness, default_entry, now=later, expected=expected,
                    calls=["secret", "dispatch"] if expected is None else [])
    assert not revoked and all(store.get(kept["lease_id"]) == kept for kept in durable)
    assert store.get(other["lease_id"]) == other_row
    task = _read_status(harness)["tasks"][2 if original == "other_card" else 1]
    assert entry in ([task[bridge.ISSUANCE_FIELD]] if original == "other_card" else task[bridge.ISSUANCE_HISTORY_FIELD])


@pytest.mark.parametrize("change", ["withdrawn", "approved_at", "dependency_unknown", "dependency_incomplete", "none"])
def test_checkpoint_before_write_rechecks_after_last_archived_dependency_read(
    harness: dict, default_entry: dict, isolated_native_store, monkeypatch: pytest.MonkeyPatch,
    change: str,
) -> None:
    import release_lease as issuer
    from task_archive import archive_task_path

    store, _, _ = isolated_native_store
    other, other_row = integration_tests._record_other_task_lease(harness)
    before_records = store.list_records()
    archive = harness["root"] / "ai-task-archive/tasks"
    archive.mkdir(parents=True, exist_ok=True)
    archived_id = "ARCHIVED-PREREQUISITE"
    dep_snapshot = archive / archive_task_path(archived_id).name
    dep_snapshot.write_text(json.dumps({"task": {"id": archived_id, "status": "done"}}), encoding="utf-8")
    status = _read_status(harness)
    status["tasks"][1]["depends_on"].append(archived_id)
    harness["status_path"].write_text(json.dumps(status), encoding="utf-8")

    manifest_path = harness["root"] / "docs/evidence/gates/RELEASE_MANIFEST.json"
    read_dependency = issuer._archived_dependency_state
    in_before_write, dep_calls, fired, accepted_results = [], [0], [], []
    native_write = store.record_issued
    competitor_status = []

    def observe_dependency(*args, **kwargs):
        result = read_dependency(*args, **kwargs)
        if in_before_write and not fired:
            dep_calls[0] += 1
            if dep_calls[0] == 1:
                fired.append(True)
                current = _read_status(harness)
                if change == "withdrawn":
                    current["tasks"][1][bridge.REQUEST_FIELD]["status"] = "withdrawn"
                elif change == "approved_at":
                    current["tasks"][1][bridge.REQUEST_FIELD]["approved_at"] = (NOW - timedelta(seconds=1)).isoformat()
                elif change == "dependency_unknown":
                    current["tasks"][0]["status"] = None
                elif change == "dependency_incomplete":
                    current["tasks"][0]["status"] = "in_progress"
                elif change == "manifest":
                    manifest_path.unlink()
                if change != "manifest" and change != "none":
                    assert harness["commit"](harness["config"], current)
                    competitor_status.append(copy.deepcopy(current))
        return result

    def record_issued(lease, **kwargs):
        before_write = kwargs["before_write"]

        def checkpoint(row):
            in_before_write.append(True)
            try:
                accepted = before_write(row)
            finally:
                in_before_write.pop()
            accepted_results.append(accepted)
            return accepted

        return native_write(lease, **dict(kwargs, before_write=checkpoint))

    monkeypatch.setattr(issuer, "_archived_dependency_state", observe_dependency)
    monkeypatch.setattr(store, "record_issued", record_issued)
    revoked = _count_revocations(harness, monkeypatch)

    default_entry["run"]()
    assert fired == [True]
    assert not revoked
    assert store.get(other["lease_id"]) == other_row

    if change == "none":
        assert accepted_results == [True]
        assert default_entry["calls"] == ["secret", "dispatch"]
        assert _read_status(harness)["tasks"][1][bridge.ISSUANCE_FIELD]["state"] == "dispatched"
    else:
        assert accepted_results == [False]
        assert store.list_records() == before_records
        assert default_entry["calls"] == ["secret"]
        if change in ("withdrawn", "approved_at"):
            after = _read_status(harness)
            assert after["tasks"][1][bridge.REQUEST_FIELD] == competitor_status[0]["tasks"][1][bridge.REQUEST_FIELD]
            b_rec = after["tasks"][1][bridge.ISSUANCE_FIELD]
            assert b_rec["state"] == "blocked"
            assert b_rec["receipt"].get("issuance_not_attempted") is True
            assert not b_rec["receipt"].get("lease_state_uncertain")
            assert not b_rec["receipt"].get("related_lease_ids")
            assert not b_rec["receipt"].get("owned_lease_receipts")
            later = NOW + timedelta(minutes=6)
            _approve(harness, "c-after-last-dep-withdraw", later)
            _assert_settled(harness, default_entry, now=later, expected=None, calls=["secret", "dispatch"])
            assert b_rec in _read_status(harness)["tasks"][1][bridge.ISSUANCE_HISTORY_FIELD]
        else:
            b_rec = _read_status(harness)["tasks"][1][bridge.ISSUANCE_FIELD]
            assert b_rec["state"] == "blocked"
            assert b_rec["receipt"].get("issuance_not_attempted") is True
            assert not b_rec["receipt"].get("lease_state_uncertain")
            assert not b_rec["receipt"].get("related_lease_ids")
            assert not b_rec["receipt"].get("owned_lease_receipts")
            # Restore conditions and confirm brand-new legal approval C dispatches once.
            status = _read_status(harness)
            status["tasks"][0]["status"] = "done"
            harness["status_path"].write_text(json.dumps(status), encoding="utf-8")
            manifest_path.write_text(json.dumps(harness["manifest"]), encoding="utf-8")
            later = NOW + timedelta(minutes=6)
            _approve(harness, "c-after-last-dep", later)
            _assert_settled(harness, default_entry, now=later, expected=None, calls=["secret", "dispatch"])
    assert store.get(other["lease_id"]) == other_row


@pytest.mark.parametrize("stage", ["issuing", "issued"])
@pytest.mark.parametrize("change", ["nonce_reused", "none"])
def test_archived_nonce_appearing_during_final_store_query(
    harness: dict, default_entry: dict, isolated_native_store, monkeypatch: pytest.MonkeyPatch,
    stage: str, change: str,
) -> None:
    store, _, _ = isolated_native_store
    other, other_row = integration_tests._record_other_task_lease(harness)
    archive = harness["root"] / "ai-task-archive/tasks"
    archive.mkdir(parents=True, exist_ok=True)
    request = _approve(harness, "a", NOW, expires_at=(NOW + timedelta(seconds=60)).isoformat())
    lease = _lease_for(harness, request, NOW)
    _interrupt_issuance(harness, request, NOW)

    # Build a valid archived issuance carrying the same nonce digest under a different task id.
    reused_entry = copy.deepcopy(_read_status(harness)["tasks"][1][bridge.ISSUANCE_FIELD])
    reused_entry["task_id"] = "ARCHIVED-NONCE-OWNER"
    reused_entry["request_fingerprint"] = "sha256:" + "9" * 64
    reused_entry["state"] = "blocked"
    reused_entry["receipt"]["errors"] = ["Secret Manager signing key is unavailable"]

    fired = []

    def inject_archived_nonce() -> None:
        if not fired:
            fired.append(True)
            if change == "nonce_reused":
                (archive / "ARCHIVED-NONCE-OWNER.json").write_text(
                    json.dumps({"task": {"id": "ARCHIVED-NONCE-OWNER", "status": "done", bridge.ISSUANCE_FIELD: reused_entry}}),
                    encoding="utf-8",
                )

    def submit(config, cand):
        landed = harness["commit"](config, cand)
        if not landed:
            return landed
        cur_state = cand["tasks"][1][bridge.ISSUANCE_FIELD]["state"]
        if cur_state == stage:
            inject_archived_nonce()
        return landed

    if stage == "issuing":
        inject_archived_nonce()

    revoked = _count_revocations(harness, monkeypatch)
    default_entry["run"](commit=submit)
    assert fired == [True]
    assert store.get(other["lease_id"]) == other_row

    if change == "nonce_reused":
        assert default_entry["calls"] == []
        # Confirmed known nonce reuse cleans up our own unused lease (never other task).
        assert revoked == [lease["lease_id"]]
        rec = _read_status(harness)["tasks"][1][bridge.ISSUANCE_FIELD]
        assert rec["state"] == "blocked"
        assert "release approval nonce was used by an archived issuance" in rec["receipt"]["errors"]
        settled = harness["status_path"].read_bytes(), store.list_records()
        assert not default_entry["run"]()
        assert (harness["status_path"].read_bytes(), store.list_records()) == settled
    else:
        assert default_entry["calls"] == ["dispatch"] and revoked == []


@pytest.mark.parametrize("loss", ["lost_manifest", "lost_dependency", "unknown_dependency", "lost_write_ack"])
@pytest.mark.parametrize("with_note", [False, True])
def test_prewrite_postsync_transient_refusal_persists_no_write_and_allows_c(
    harness: dict, default_entry: dict, isolated_native_store, monkeypatch: pytest.MonkeyPatch,
    loss: str, with_note: bool,
) -> None:
    store, replace, _ = isolated_native_store
    other, other_row = integration_tests._record_other_task_lease(harness)
    before_records = store.list_records()
    supervisor = integration_tests.supervisor
    original_sync = supervisor.sync_status_pipeline
    native_write = store.record_issued
    manifest_path = harness["root"] / "docs/evidence/gates/RELEASE_MANIFEST.json"
    synced, accepted_results, written_rows = [], [], []

    def mutate_during_sync(config):
        ok = original_sync(config)
        current = _read_status(harness)
        issuance = current["tasks"][1].get(bridge.ISSUANCE_FIELD, {})
        if (
            not synced
            and issuance.get("state") == "issuing"
            and issuance.get("receipt", {}).get("owned_lease_receipts")
        ):
            synced.append(True)
            monkeypatch.setattr(supervisor, "sync_status_pipeline", original_sync)
            try:
                if with_note:
                    current["tasks"][1]["concurrent_note"] = "retain transient competitor"
                if loss == "lost_manifest":
                    manifest_path.unlink()
                elif loss == "lost_dependency":
                    current["tasks"][0]["status"] = "in_progress"
                elif loss == "unknown_dependency":
                    current["tasks"][0]["status"] = None
                if with_note or loss in ("lost_dependency", "unknown_dependency"):
                    assert harness["commit"](config, current)
            finally:
                monkeypatch.setattr(supervisor, "sync_status_pipeline", mutate_during_sync)
        return ok

    def record_issued(lease, **kwargs):
        before_write = kwargs["before_write"]

        def checkpoint(row):
            accepted = before_write(row)
            accepted_results.append(accepted)
            return accepted

        rec = native_write(lease, **dict(kwargs, before_write=checkpoint))
        written_rows.append(copy.deepcopy(rec))
        if loss == "lost_write_ack":
            raise native_lease.LeaseStateError("simulated lost acknowledgement")
        return rec

    monkeypatch.setattr(supervisor, "sync_status_pipeline", mutate_during_sync)
    monkeypatch.setattr(store, "record_issued", record_issued)
    revoked = _count_revocations(harness, monkeypatch)

    assert default_entry["run"]()
    assert synced == [True]
    assert not revoked
    assert store.get(other["lease_id"]) == other_row
    task = _read_status(harness)["tasks"][1]
    if with_note:
        assert task["concurrent_note"] == "retain transient competitor"
    b_rec = task[bridge.ISSUANCE_FIELD]

    if loss == "lost_write_ack":
        assert b_rec["state"] == "issuing"
        assert accepted_results == [True]
        assert len(written_rows) == 1
        assert not b_rec["receipt"].get("issuance_not_attempted")
        assert written_rows[0]["lease_id"] in [r["lease_id"] for r in b_rec["receipt"]["owned_lease_receipts"]]
        # Restore & replace with hidden damaged row to prove lost ack remains unrecoverable.
        monkeypatch.setattr(store, "record_issued", native_write)
        hidden = copy.deepcopy(written_rows[0])
        hidden["lease"] = None
        replace(hidden["lease_id"], hidden)
        later = NOW + timedelta(minutes=6)
        _approve(harness, "c-after-lost-ack", later)
        _assert_settled(harness, default_entry, now=later, expected=[_HISTORICAL_CORRUPTED], calls=[])
    else:
        assert b_rec["state"] == "blocked"
        assert accepted_results == [False]
        assert written_rows == []
        assert store.list_records() == before_records
        assert b_rec["receipt"].get("issuance_not_attempted") is True
        assert not b_rec["receipt"].get("lease_state_uncertain")
        assert not b_rec["receipt"].get("related_lease_ids")
        assert not b_rec["receipt"].get("owned_lease_receipts")
        # Same B must not retry.
        settled = harness["status_path"].read_bytes(), store.list_records()
        assert not default_entry["run"]()
        assert (harness["status_path"].read_bytes(), store.list_records()) == settled
        # Restore transient condition and verify brand-new legal approval C dispatches once.
        monkeypatch.setattr(store, "record_issued", native_write)
        status = _read_status(harness)
        status["tasks"][0]["status"] = "done"
        harness["status_path"].write_text(json.dumps(status), encoding="utf-8")
        manifest_path.write_text(json.dumps(harness["manifest"]), encoding="utf-8")
        later = NOW + timedelta(minutes=6)
        _approve(harness, "c-after-postsync-nowrite", later)
        _assert_settled(harness, default_entry, now=later, expected=None, calls=["secret", "dispatch"])
        assert b_rec in _read_status(harness)["tasks"][1][bridge.ISSUANCE_HISTORY_FIELD]
    assert store.get(other["lease_id"]) == other_row


@pytest.mark.parametrize(
    "case",
    [
        "issuing_missing_one_row",
        "terminal_dispatched_missing_one_row",
        "terminal_expired_missing_one_row",
        "terminal_blocked_missing_one_row",
        "terminal_blocked_string_id_missing_field",
        "terminal_blocked_null_id_missing_field",
        "terminal_blocked_null_id_missing_one_row",
        # The version marker is lost together with the row; what is left must not ask for less.
        "terminal_dispatched_unmarked_missing_one_row",
        "terminal_expired_unmarked_missing_one_row",
        "terminal_blocked_unmarked_missing_one_row",
        "terminal_blocked_null_id_unmarked_missing_one_row",
        # Only related_lease_ids is left, a field origin/dev's writer never wrote.
        "terminal_dispatched_unmarked_missing_field",
        "terminal_expired_unmarked_missing_field",
        "terminal_blocked_unmarked_missing_field",
        "terminal_blocked_null_id_unmarked_missing_field",
    ],
)
def test_multi_original_and_new_writer_missing_owned_lease_receipts_rejected(
    harness: dict, default_entry: dict, isolated_native_store, monkeypatch: pytest.MonkeyPatch,
    case: str,
) -> None:
    store, replace, _ = isolated_native_store
    other, other_row = integration_tests._record_other_task_lease(harness)
    request = _approve(harness, "a", NOW, expires_at=(NOW + timedelta(seconds=60)).isoformat())
    first = _lease_for(harness, request, NOW)
    twin = dict(first, lease_id="lease-" + "b" * 32)
    twin["signature"] = native_lease.sign_lease(twin, private_key=harness["private_key"])
    first_row = store.get(first["lease_id"])
    twin_row = copy.deepcopy(store.record_issued(twin))
    _interrupt_issuance(harness, request, NOW)

    if case == "issuing_missing_one_row":
        revoked = _count_revocations(harness, monkeypatch)
        # Create a valid issuing checkpoint carrying both originals, then drop twin's row & alter twin.
        status = _read_status(harness)
        issuance = status["tasks"][1][bridge.ISSUANCE_FIELD]
        bridge._retain_owned_receipts(issuance["receipt"], [first_row, twin_row])
        issuance["receipt"]["owned_lease_receipts"] = [
            row for row in issuance["receipt"]["owned_lease_receipts"] if row["lease_id"] == first["lease_id"]
        ]
        assert twin["lease_id"] in issuance["receipt"]["related_lease_ids"]
        harness["status_path"].write_text(json.dumps(status), encoding="utf-8")
        mutated = copy.deepcopy(twin_row)
        mutated["issued_by"] = "tampered-twin"
        replace(twin["lease_id"], mutated)
        preserved = copy.deepcopy(issuance)
        pinned = harness["status_path"].read_bytes()
        assert not default_entry["run"]()
        assert harness["status_path"].read_bytes() == pinned
        assert _read_status(harness)["tasks"][1][bridge.ISSUANCE_FIELD] == preserved
        assert not revoked
        assert store.get(twin["lease_id"]) == mutated
        later = NOW + timedelta(minutes=6)
        _approve(harness, "c-after-missing-row", later)
        pinned = harness["status_path"].read_bytes()
        assert not default_entry["run"](now=later)
        assert harness["status_path"].read_bytes() == pinned
        assert default_entry["calls"] == []
        assert not revoked
        assert store.get(other["lease_id"]) == other_row
        return

    # Terminal multi-original cases.
    target_state = (
        "dispatched" if "dispatched" in case
        else "expired_before_dispatch" if "expired" in case
        else "blocked"
    )
    issuance = bridge._issuance_record(
        state=target_state,
        task_id=TASK_ID,
        request=request,
        fingerprint=bridge.request_fingerprint(TASK_ID, request),
        settings=harness["config"]["release_lease_issuer"],
        receipt=bridge._receipt(
            None if "null_id" in case else first,
            errors=[] if target_state == "dispatched" else [
                "multiple conflicting durable leases were found" if target_state == "blocked" else _EXPIRED],
            issued_at=NOW,
            dispatch_ref=harness["config"]["release_lease_issuer"].get("dispatch_ref", bridge.DEFAULT_DISPATCH_REF),
            dispatch_ref_sha=CANDIDATE_SHA,
        ),
        updated_at=NOW,
    )
    bridge._retain_owned_receipts(issuance["receipt"], [first_row, twin_row])
    store.revoke(first, reason="dup", expected_record=first_row)
    store.revoke(twin, reason="dup", expected_record=twin_row)
    if target_state == "dispatched":
        issuance["dispatch"] = "accepted"
    elif target_state == "expired_before_dispatch":
        issuance["dispatch"] = "expired"
    elif "null_id" not in case:
        issuance["dispatch"] = "blocked"
    if "missing_field" in case:
        issuance["receipt"].pop("owned_lease_receipts")
    else:
        issuance["receipt"]["owned_lease_receipts"] = [
            row for row in issuance["receipt"]["owned_lease_receipts"] if row["lease_id"] == first["lease_id"]
        ]
    if "unmarked" in case:
        issuance.pop("request_digest")
    assert twin["lease_id"] in issuance["receipt"]["related_lease_ids"]
    # Mutate unsigned audit field on twin while keeping signature and terminal state valid.
    mutated = store.get(twin["lease_id"])
    mutated["issued_by"] = "tampered-after-drop"
    replace(twin["lease_id"], mutated)
    status = _read_status(harness)
    status["tasks"][1][bridge.ISSUANCE_FIELD] = issuance
    harness["status_path"].write_text(json.dumps(status), encoding="utf-8")
    revoked = _count_revocations(harness, monkeypatch)

    later = NOW + timedelta(minutes=6)
    _approve(harness, "c-after-terminal-missing", later)
    if case in (
        "terminal_blocked_missing_one_row",
        "terminal_expired_missing_one_row",
        "terminal_blocked_null_id_missing_field",
        "terminal_blocked_null_id_missing_one_row",
    ):
        # New-writer refusals (blocked or expired) allow other-approval related_lease_ids pointers
        # while refusing their own dropped originals via _disallow_owner_fingerprint.
        _assert_settled(harness, default_entry, now=later, expected=[_HISTORICAL_CORRUPTED], calls=[])
    else:
        pinned = harness["status_path"].read_bytes()
        assert not default_entry["run"](now=later)
        assert harness["status_path"].read_bytes() == pinned
        assert default_entry["calls"] == []
    assert not revoked
    assert store.get(twin["lease_id"]) == mutated
    assert store.get(other["lease_id"]) == other_row


@pytest.mark.parametrize("where", ["current", "history"])
def test_expired_receipt_of_the_dev_writer_has_none_of_the_fields_and_still_yields(
    harness: dict, default_entry: dict, isolated_native_store, historical_writer_output: dict,
    monkeypatch: pytest.MonkeyPatch, where: str,
) -> None:
    store, replace, _ = isolated_native_store
    captured = historical_writer_output["v207_dev_c5bafc08"]
    entry, row = captured["expired"], captured["expired_record"]
    assert entry["state"] == "expired_before_dispatch"
    assert "request_digest" not in entry
    assert not {"owned_lease_receipts", "related_lease_ids"} & set(entry["receipt"])
    replace(row["lease_id"], row)
    other, other_row = integration_tests._record_other_task_lease(harness)
    status = _read_status(harness)
    status["tasks"][1].update({bridge.ISSUANCE_FIELD: entry} if where == "current" else {bridge.ISSUANCE_HISTORY_FIELD: [entry]})
    harness["status_path"].write_text(json.dumps(status), encoding="utf-8")
    revoked = _count_revocations(harness, monkeypatch)
    later = NOW + timedelta(minutes=6)
    _approve(harness, "after-dev-expiry", later)
    _assert_settled(harness, default_entry, now=later, expected=None, calls=["secret", "dispatch"])
    assert entry in _read_status(harness)["tasks"][1][bridge.ISSUANCE_HISTORY_FIELD]
    assert not revoked and store.get(row["lease_id"]) == row and store.get(other["lease_id"]) == other_row


@pytest.mark.parametrize(
    "case",
    ["completed", "superseded_board", "superseded_archive", "invalidated_archive", "corrupt_correction_archive",
     "old_archive", "envelope_other_archive", "nested_other_archive", "contradictory_archive",
     "bool_correction_archive", "object_time_correction_archive"],
)
def test_v178_item3_canonical_dependency_outcomes(
    harness: dict, default_entry: dict, isolated_native_store, monkeypatch: pytest.MonkeyPatch,
    case: str,
) -> None:
    import hashlib

    from task_archive import archive_correction_path, archive_task_path

    store, _, _ = isolated_native_store
    other, other_row = integration_tests._record_other_task_lease(harness)
    archive = harness["root"] / "ai-task-archive/tasks"
    corr_dir = harness["root"] / "ai-task-archive/corrections"
    archive.mkdir(parents=True, exist_ok=True)
    corr_dir.mkdir(parents=True, exist_ok=True)

    status = _read_status(harness)
    if case == "completed":
        status["tasks"][0] = {"id": DEPENDENCY_ID, "status": "done", "terminal_outcome": "completed"}
    elif case == "superseded_board":
        status["tasks"][0] = {"id": DEPENDENCY_ID, "status": "done", "terminal_outcome": "superseded"}
    else:
        status["tasks"][0] = {"id": "UNRELATED-DONE", "status": "done"}
        snap_path = archive / archive_task_path(DEPENDENCY_ID).name
        outcome = "superseded" if case == "superseded_archive" else "completed"
        snapshot = {
            "version": 1,
            "task_id": "ANOTHER-TASK" if case == "envelope_other_archive" else DEPENDENCY_ID,
            "terminal_status": "done",
            "terminal_outcome": outcome,
            "task": {"id": "ANOTHER-TASK" if case == "nested_other_archive" else DEPENDENCY_ID,
                     "status": "in_progress" if case == "contradictory_archive" else "done", "terminal_outcome": outcome},
        }
        snap_bytes = json.dumps({"task": {"status": "done"}} if case == "old_archive" else snapshot).encode("utf-8")
        snap_path.write_bytes(snap_bytes)
        if case in ("invalidated_archive", "bool_correction_archive", "object_time_correction_archive"):
            (corr_dir / archive_correction_path(DEPENDENCY_ID).name).write_text(json.dumps({
                "schema_version": True if case == "bool_correction_archive" else 1,
                "type": "archive_recovery_invalidation",
                "task_id": DEPENDENCY_ID,
                "actor": "test-actor",
                "coordination_task_id": "COORD-001",
                "reason": "test invalidation",
                "evidence_ref": "test-ref",
                "invalidated_at": {"at": NOW.isoformat()} if case == "object_time_correction_archive" else NOW.isoformat(),
                "snapshot_sha256": hashlib.sha256(snap_bytes).hexdigest(),
            }), encoding="utf-8")
        elif case == "corrupt_correction_archive":
            (corr_dir / archive_correction_path(DEPENDENCY_ID).name).write_text("{corrupt", encoding="utf-8")
    harness["status_path"].write_text(json.dumps(status), encoding="utf-8")

    revoked = _count_revocations(harness, monkeypatch)
    if case in ("completed", "old_archive"):
        _assert_settled(harness, default_entry, now=NOW, expected=None, calls=["secret", "dispatch"])
    else:
        # A dependency refuses, and never retires the valid original of an interrupted issuance.
        req = _approve(harness, "a", NOW)
        lease = _lease_for(harness, req, NOW)
        before_own = store.get(lease["lease_id"])
        _interrupt_issuance(harness, req, NOW)
        expected = (_DEPENDENCY_REFUSED if case in ("superseded_board", "superseded_archive", "invalidated_archive")
                    else bridge.ARCHIVE_UNREADABLE)
        _assert_settled(harness, default_entry, now=NOW, expected=[expected], calls=[])
        assert store.get(lease["lease_id"]) == before_own
    assert not revoked
    assert store.get(other["lease_id"]) == other_row


_DEPENDENCY_REFUSED = "required dependency expected 'done'"
_UNCLASSIFIED = bridge._UNCLASSIFIED_DIAGNOSTIC
_NOT_ANCESTOR = "dispatch ref is not an ancestor of the candidate"
_EXPIRED = "release request or lease expired"
_REQUEST_TIME_UNCERTAIN = "release request timestamps cannot establish expiry"
# reason -> its receipt diagnostic. This is the complete fixed list that may
# revoke; every reason in _KEEPS, dependencies, registry and expiry included, revokes nothing.
_REVOKES = {
    "nonce_reused": "release approval nonce was used by an archived issuance",
    "request_withdrawn": _UNCLASSIFIED, "request_revoked": _UNCLASSIFIED,
    "own_other_release": bridge._RELEASE_ID_MISMATCH,
    "own_duplicate": bridge._CURRENT_LEASE_CONFLICT,
    "other_active": bridge._OTHER_APPROVAL_ACTIVE,
}
# What an interrupted issuance finds instead of its one original, and how that is reported.
_ORIGINALS = {
    "own_absent": "issuing reservation has no durable lease record",
    "own_used": bridge._CURRENT_LEASE_USED,
    "own_duplicate": bridge._CURRENT_LEASE_CONFLICT,
}
# Request statuses nobody recorded as a withdrawal.
_UNPROVEN_STATUS = {"request_status_null": None, "request_status_text": "on-hold", "request_status_case": "Withdrawn",
                    "request_status_padded": " approved ", "request_status_capital": "Approved",
                    "request_status_list": ["withdrawn"], "request_status_number": 0}
_KEEPS = {
    "registry_no_go": _UNCLASSIFIED,
    **dict.fromkeys(("gate_not_started", "gate_in_progress", "gate_blocked", "gate_failed"), _UNCLASSIFIED),
    "request_expired": _EXPIRED, "own_expired": _EXPIRED, "request_inverted": _REQUEST_TIME_UNCERTAIN,
    **dict.fromkeys(_UNPROVEN_STATUS, _UNCLASSIFIED), "task_blocked": _UNCLASSIFIED, "task_left_progress": _UNCLASSIFIED,
    "missing_key": bridge._VERIFICATION_MATERIAL_UNAVAILABLE,
    "own_signature": "lease signature does not verify against the configured public key",
    "history_signature": bridge._HISTORICAL_SIGNATURE_UNVERIFIABLE,
    "store_listing": bridge._LEASE_LOOKUP_FAILED,
    "archive_snapshot": bridge.ARCHIVE_UNREADABLE, "archive_names_two_tasks": bridge.ARCHIVE_UNREADABLE,
    "archive_not_a_directory": bridge.ARCHIVE_UNREADABLE, "archive_symlink_loop": bridge.ARCHIVE_UNREADABLE,
    "correction_not_a_directory": bridge.ARCHIVE_UNREADABLE, "correction_symlink_loop": bridge.ARCHIVE_UNREADABLE,
    "dependency_failed": _DEPENDENCY_REFUSED, "dependency_absent": _DEPENDENCY_REFUSED,
    "ref_unreadable": "dispatch ref does not resolve to exactly one commit",
    "git_not_ancestor": _NOT_ANCESTOR, "git_merge_base_failed": _NOT_ANCESTOR,
    "git_diff_failed": _UNCLASSIFIED, "git_log_failed": _UNCLASSIFIED,
    "git_other_paths": "release manifest contains non-evidence paths",
    "manifest_damaged": _UNCLASSIFIED,
}
_BAD_SHA = {"missing": ..., "null": None, "other": "f" * 40}
_OPEN_GATE = {"status": "blocked", "release_sha": CANDIDATE_SHA, "receipts": []}
_PASS_RECEIPT = {"receipt_id": "receipt-3", "release_sha": CANDIDATE_SHA, "result": "pass"}
# The native check is satisfied by one valid pass, so it never names these.
_BAD_RECEIPTS = {"stale": dict(_PASS_RECEIPT, release_sha="f" * 40), "text": "not-a-receipt",
                 "result_null": dict(_PASS_RECEIPT, result=None), "result_text": dict(_PASS_RECEIPT, result="maybe")}
# Damaged registries. `...` drops the field.
_REGISTRY_DAMAGE = {
    "release_list": {"release": ["bad"]}, "release_text": {"release": "bad"}, "release_number": {"release": 123},
    "rebind_list": {"candidate_rebind": ["bad"]}, "gates_text": {"gates": "bad"}, "schema_null": {"schema_version": None},
    **{f"decision_{name}": {"decision": value} for name, value in (("null", None), ("list", ["no-go"]), ("text", "hold"))},
    **{f"gate_{name}": {"gate": {"status": value}} for name, value in (("null", None), ("list", ["blocked"]), ("text", "waived"))},
    **{f"candidate_{name}": {"candidate_sha": sha} for name, sha in _BAD_SHA.items()},
    **{f"gate_sha_{name}": {"gate": {"release_sha": sha}} for name, sha in _BAD_SHA.items()},
    "open_receipts_null": {"gate": dict(_OPEN_GATE, receipts=None)},
    **{f"open_pass_and_{name}": {"gate": dict(_OPEN_GATE, receipts=[_PASS_RECEIPT, bad])} for name, bad in _BAD_RECEIPTS.items()},
    **{f"no_go_pass_and_{name}": {"decision": "no-go", "gate": {"receipts": [_PASS_RECEIPT, bad]}} for name, bad in _BAD_RECEIPTS.items()},
    "stage_text": {"stage": "bad"}, "digest_changed": {"manifest_digest": "sha256:" + "f" * 64}, "build_run": {"run_id": 7},
}
_KEEPS.update((f"registry_{name}", _UNCLASSIFIED) for name in _REGISTRY_DAMAGE)
_KEEPS.update(registry_schema_null="lease schema_version does not match expected version",
              registry_build_run="manifest_run_id does not match candidate_rebind.build_run.run_id")
# The nonce scan of a fresh request refuses these before it reserves or reads any lease.
_PRECHECKED = {"nonce_reused", "request_withdrawn", "request_revoked", "request_expired", "request_inverted", *_UNPROVEN_STATUS, "task_blocked", "task_left_progress",
               "archive_snapshot", "archive_names_two_tasks", "archive_not_a_directory", "archive_symlink_loop"}


def _drop_fields(value):
    if isinstance(value, dict):
        return {key: _drop_fields(each) for key, each in value.items() if each is not ...}
    return [_drop_fields(each) for each in value] if isinstance(value, list) else value


def _damage_registry(harness: dict, *, gate: dict | None = None, **change) -> None:
    registry = copy.deepcopy(harness["registry"])
    registry["gates"][3].update(gate or {})
    if "run_id" in change:
        registry["candidate_rebind"]["build_run"].update(change)
    else:
        target = registry if set(change) <= set(registry) else registry["release"]
        target.update(change)
    registry = _drop_fields(registry)
    (harness["root"] / "docs/evidence/gates/RELEASE_GATE_REGISTRY.json").write_text(json.dumps(registry))


def _fail_git(monkeypatch: pytest.MonkeyPatch, reason: str) -> list[str]:
    """Answer the native git commands; return the ones that actually gave the faulty answer."""
    external, completed = bridge.subprocess.run, bridge.subprocess.CompletedProcess
    fired: list[str] = []

    def run(command, **kwargs):
        if command[:2] == ["git", "ls-remote"]:
            failed = reason == "ref_unreadable"
            fired.extend(["ls-remote"] * failed)
            return completed(command, 128 if failed else 0, stdout="" if failed else f"{'d' * 40}\trefs/heads/dev\n")
        if command[0] != "git":
            return external(command, **kwargs)
        subcmd = command[2] if command[1:2] == ["--no-replace-objects"] and len(command) > 2 else command[1]
        status = {("git_not_ancestor", "merge-base"): 1, ("git_merge_base_failed", "merge-base"): 128,
                  ("git_diff_failed", "diff"): 128, ("git_log_failed", "log"): 128}.get((reason, subcmd), 0)
        if status or reason == "git_other_paths" and subcmd in ("diff", "log"):
            fired.append(subcmd)
        if status and kwargs.get("check"):
            raise bridge.subprocess.CalledProcessError(status, command, stderr="test-only-denied")
        return completed(command, status, stdout="apps/api/main.py\n" if reason == "git_other_paths" else "")
    monkeypatch.setattr(bridge.subprocess, "run", run)
    return fired


def _fail_listing(store, monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Fail the one call that enumerates this native backend; return each time it did."""
    fired: list[str] = []
    if store._remote is not None:
        native_blobs = store._remote._client.list_blobs

        def list_blobs(*args, **kwargs):
            yield from native_blobs(*args, **kwargs)[:1]
            fired.append("list_blobs")
            raise PermissionError(13, "test-only-denied")
        monkeypatch.setattr(store._remote._client, "list_blobs", list_blobs)
        return fired
    native_listdir = os.listdir

    def listdir(path=".", *args):
        if Path(path) == store.directory:
            fired.append("listdir")
            raise PermissionError(13, "test-only-denied")
        return native_listdir(path, *args)
    monkeypatch.setattr(os, "listdir", listdir)
    return fired


def _install_refusal(
    harness: dict, monkeypatch: pytest.MonkeyPatch, native_store, request: dict, own: dict, reason: str,
) -> list[str] | None:
    """Install *reason*; an injected call failure returns the record of when it fired."""
    from task_archive import archive_correction_path, archive_task_path

    store, replace, _ = native_store
    root = harness["root"] / "ai-task-archive"
    archive, corrections = root / "tasks", root / "corrections"
    status, fired = _read_status(harness), None
    task = status["tasks"][1]
    kind, _, detail = reason.partition("_")
    if reason == "dependency_failed":
        status["tasks"][0]["status"] = "in_progress"
    elif reason in ("nonce_reused", "archive_names_two_tasks"):
        # Unreadable evidence sorts after, and is read after, this proof.
        spent = bridge._issuance_record(
            state="blocked", task_id="A-SPENT", request=request, fingerprint="sha256:" + "9" * 64,
            settings=harness["config"]["release_lease_issuer"], updated_at=NOW,
            receipt=bridge._receipt(None, errors=["Secret Manager signing key is unavailable"], issued_at=NOW),
        )
        archive.mkdir(parents=True, exist_ok=True)
        envelope = {"task_id": "ANOTHER-TASK"} if reason == "archive_names_two_tasks" else {}
        (archive / "A-SPENT.json").write_text(json.dumps(dict(envelope, task={"id": "A-SPENT", bridge.ISSUANCE_FIELD: spent})))
    elif reason in ("request_withdrawn", "request_revoked", *_UNPROVEN_STATUS):
        task[bridge.REQUEST_FIELD]["status"] = _UNPROVEN_STATUS.get(reason, detail)
    elif reason == "dependency_absent":
        task["depends_on"].append("NEVER-ARCHIVED")
    elif reason == "task_blocked":
        status["blockers"] = [{"task_id": TASK_ID, "status": "open"}]
    elif reason == "task_left_progress":
        task["status"] = "review"
    elif reason == "missing_key":
        monkeypatch.delenv("ODP_RELEASE_LEASE_PUBLIC_KEY")
    elif reason == "manifest_damaged":
        (harness["root"] / "docs/evidence/gates/RELEASE_MANIFEST.json").write_text("{}")
    elif reason == "own_duplicate":
        _lease_for(harness, request, NOW)
    elif reason == "own_absent":
        replace(own["lease_id"], None)
    elif reason == "own_used":
        store.revoke(own, reason="retired before this round", expected_record=store.get(own["lease_id"]))
    elif reason == "other_active":
        _lease_for(harness, dict(request, approval_id="other", nonce="other"), NOW)
    elif reason in ("own_signature", "history_signature", "history_expired"):
        damaged = own if kind == "own" else _lease_for(
            harness, dict(request, approval_id="old", nonce="old"), NOW - timedelta(hours=1))
        if detail == "signature":
            row = store.get(damaged["lease_id"])
            row["lease"]["signature"]["value"] = "00" * 64
            replace(damaged["lease_id"], row)
    elif reason == "archive_snapshot":
        archive.mkdir(parents=True, exist_ok=True)
        (archive / "Z-UNREADABLE.json").write_bytes(b"\xff\xfe")
    elif reason == "archive_not_a_directory":
        root.mkdir()
        archive.write_text("not a directory")
    elif reason == "archive_symlink_loop":
        root.mkdir()
        archive.symlink_to(archive)
    elif kind == "correction":
        archive.mkdir(parents=True, exist_ok=True)
        task["depends_on"].append("ARCHIVED-DEP")
        (archive / archive_task_path("ARCHIVED-DEP").name).write_text(
            json.dumps({"task": {"id": "ARCHIVED-DEP", "status": "done"}}))
        if reason == "correction_not_a_directory":
            corrections.write_text("not a directory")
        else:
            corrections.mkdir()
            loop = corrections / archive_correction_path("ARCHIVED-DEP").name
            loop.symlink_to(loop)
    elif kind in ("git", "ref"):
        fired = _fail_git(monkeypatch, reason)
    elif kind == "gate":
        # An open gate names its candidate but has no receipt yet, exactly as the registry records it.
        _damage_registry(harness, gate=dict(_OPEN_GATE, status=detail.replace("_", "-")))
    elif kind == "registry":
        _damage_registry(harness, **({"decision": "no-go"} if detail == "no_go" else copy.deepcopy(_REGISTRY_DAMAGE[detail])))
    else:
        # Prepared by the caller, together with the lease or after its snapshot.
        assert reason in ("request_expired", "request_inverted", "own_expired", "own_other_release", "store_listing"), reason
    harness["status_path"].write_text(json.dumps(status), encoding="utf-8")
    return fired


# approved_at and expires_at, both past; only the first window runs forward.
_LAPSED_WINDOWS = {
    "request_expired": {"approved_at": (NOW - timedelta(minutes=5)).isoformat(), "expires_at": (NOW - timedelta(seconds=1)).isoformat()},
    "request_inverted": {"approved_at": (NOW - timedelta(seconds=1)).isoformat(), "expires_at": (NOW - timedelta(minutes=5)).isoformat()},
}


_ORIGINAL_COMPANY = (
    *_LAPSED_WINDOWS, "request_status_text", "task_blocked", "registry_no_go", "gate_blocked", "archive_snapshot",
    "ref_unreadable", "git_not_ancestor", "manifest_damaged", "dependency_absent",
)


def _interrupt_dev_writer(harness: dict) -> None:
    """Leave the reservation origin/dev's own writer leaves for approval "a": it has no request_digest."""
    fixture = json.loads((Path(__file__).resolve().parents[1] / "tests/release/fixtures/historical_issuance_v1.json").read_text())
    record = fixture["v202_dev_100ee4c2"]["issuing"]
    status = _read_status(harness)
    request = status["tasks"][1][bridge.REQUEST_FIELD]
    assert record["request_fingerprint"] == bridge.request_fingerprint(TASK_ID, request) and "request_digest" not in record
    status["tasks"][1][bridge.ISSUANCE_FIELD] = record
    harness["status_path"].write_text(json.dumps(status), encoding="utf-8")


@pytest.mark.parametrize("path", _PATHS)
@pytest.mark.parametrize("reason, known", [
    *((reason, None) for reason in [*_REVOKES, *_KEEPS]),
    # A listed reason next to another refusal: only listed company may revoke.
    *((reason, "own_duplicate") for reason in ["history_expired", *(each for each in _KEEPS if each not in _ORIGINAL_COMPANY)]),
    *((reason, "nonce_reused") for reason in ("history_expired", "archive_snapshot", "correction_symlink_loop", "own_signature")),
    # Whatever originals there are, the refusals of the request and its inputs stay on the receipt.
    *((reason, known) for known in _ORIGINALS for reason in _ORIGINAL_COMPANY),
])
def test_only_the_fixed_list_revokes_a_confirmed_original(
    harness: dict, default_entry: dict, isolated_native_store, monkeypatch: pytest.MonkeyPatch,
    path: str, reason: str, known: str | None,
) -> None:
    store, _, _ = isolated_native_store
    integration_tests._record_other_task_lease(harness)
    request = _approve(harness, "a", NOW, **_LAPSED_WINDOWS.get(reason, {}))
    own = _lease_for(harness, request, NOW - timedelta(hours=1) if reason == "own_expired" else NOW,
                     **({"release_id": "test-only-other-release"} if reason == "own_other_release" else {}))
    if path == "recovery":
        _interrupt_issuance(harness, request, NOW)
    if reason == "registry_candidate_other":
        _fail_git(monkeypatch, reason)  # Git confirms the ancestry; only the binding differs.
    fired = [_install_refusal(harness, monkeypatch, isolated_native_store, request, own, each)
             for each in (known, reason) if each is not None][-1]

    before, revoked = {row["lease_id"]: row for row in store.list_records()}, _count_revocations(harness, monkeypatch)
    if reason == "store_listing":
        fired = _fail_listing(store, monkeypatch)
    prechecked = path == "fresh" and bool({reason, known} & _PRECHECKED)
    listed = not prechecked and (reason in _REVOKES or reason == "history_expired") and (path == "recovery" or reason != "other_active")
    owned = [lease_id for lease_id, row in before.items() if row["lease"]["approval_id"] == request["approval_id"]] if listed else []

    assert default_entry["run"]()
    task = _read_status(harness)["tasks"][1]
    errors = task[bridge.ISSUANCE_FIELD]["receipt"]["errors"]
    assert task[bridge.ISSUANCE_FIELD]["state"] == "blocked"
    if not prechecked or reason in _PRECHECKED:
        assert {**_REVOKES, **_KEEPS}.get(reason, errors[0]) in errors
    if known is not None and not prechecked and (path == "recovery" or known != "own_absent") and (
        # Without the key, or the listing, nobody can know there are two.
        known != "own_duplicate" or reason not in ("missing_key", "store_listing")
    ):
        assert {**_REVOKES, **_ORIGINALS}[known] in errors
    assert fired is None or fired, "the fault was never injected"
    assert reason != "request_inverted" or _EXPIRED not in errors
    published = json.dumps(task) + harness["activity_path"].read_text()
    assert "test-only" not in published
    after = {lease_id: store.get(lease_id) for lease_id in before}
    settled = harness["status_path"].read_bytes()
    assert not default_entry["run"]()
    assert harness["status_path"].read_bytes() == settled and {lease_id: store.get(lease_id) for lease_id in before} == after
    assert default_entry["calls"] == [] and sorted(revoked) == sorted(owned)
    assert all(after[lease_id]["state"] == "revoked" if lease_id in owned else after[lease_id] == row
               for lease_id, row in before.items())


@pytest.mark.parametrize("path", _PATHS)
@pytest.mark.parametrize("reason", ["dependency_failed", "registry_no_go", "gate_blocked", *_LAPSED_WINDOWS])
def test_a_kept_original_yields_only_after_it_expires(
    harness: dict, default_entry: dict, isolated_native_store, monkeypatch: pytest.MonkeyPatch, path: str, reason: str,
) -> None:
    """Dependency, registry and expiry refusals leave the original to run out; it blocks other approvals until then."""
    store, _, _ = isolated_native_store
    other, other_row = integration_tests._record_other_task_lease(harness)
    request = _approve(harness, "a", NOW, **_LAPSED_WINDOWS.get(reason, {}))
    own = _lease_for(harness, request, NOW)
    kept, revoked = store.get(own["lease_id"]), _count_revocations(harness, monkeypatch)
    if path == "recovery":
        _interrupt_issuance(harness, request, NOW)
    _install_refusal(harness, monkeypatch, isolated_native_store, request, own, reason)
    _assert_settled(harness, default_entry, now=NOW, expected=[_KEEPS[reason]], calls=[])
    _damage_registry(harness)  # Restores the intact registry.
    status = _read_status(harness)
    status["tasks"][0]["status"] = "done"
    harness["status_path"].write_text(json.dumps(status))
    for minutes, expected in ((1, [bridge._OTHER_APPROVAL_ACTIVE]), (6, None)):
        at = NOW + timedelta(minutes=minutes)
        _approve(harness, f"next-{minutes}", at)
        _assert_settled(harness, default_entry, now=at, expected=expected, calls=["secret", "dispatch"] if expected is None else [])
        assert store.get(own["lease_id"]) == kept and store.get(other["lease_id"]) == other_row and not revoked


# Every admission whose receipt or clean-up follows it, by its position in the round.
_ADMISSIONS = {
    ("fresh", "initial"): 1, ("fresh", "pre_sign"): 2, ("fresh", "issuing"): 4, ("fresh", "issued"): 5,
    ("recovery", "initial"): 1, ("recovery", "issuing"): 2, ("recovery", "issued"): 3,
    # The board rejects the issued receipt once, and the admission runs again.
    ("fresh", "retry"): 5, ("recovery", "retry"): 3,
}


@pytest.mark.parametrize("path, stage", _ADMISSIONS)
@pytest.mark.parametrize("cause", ["dependency", "duplicate"])
@pytest.mark.parametrize("lapsed", [None, "request", "lease"])
def test_expiry_during_any_admission_keeps_its_refusal_and_the_original(
    harness: dict, default_entry: dict, isolated_native_store, monkeypatch: pytest.MonkeyPatch,
    path: str, stage: str, cause: str, lapsed: str | None,
) -> None:
    """Duplicates revoke, unless a dependency refuses too or a deadline passes while the admission still reads."""
    store, _, _ = isolated_native_store
    other, other_row = integration_tests._record_other_task_lease(harness)
    deadline, ttl = NOW + timedelta(seconds=90), 90 if lapsed == "lease" else 300
    harness["config"]["release_lease_issuer"]["ttl_seconds"] = ttl
    request = _approve(harness, "a", NOW, **({"expires_at": deadline.isoformat()} if lapsed == "request" else {}))
    if path == "recovery":
        _interrupt_issuance(harness, request, NOW)
    target, clock, admissions, fired = _ADMISSIONS[path, stage], [NOW], [], []
    revokes = cause == "duplicate" and not lapsed
    duplicated = cause == "duplicate" or stage == "pre_sign"

    def find_originals(admission):
        """Place what the listing of *admission* is to find next to the lease of this round."""
        if admission == 1 and (path == "recovery" or stage == "initial"):
            _lease_for(harness, request, NOW, ttl=ttl)
        if admission == target and duplicated:
            for _ in range(2 if stage == "pre_sign" else 1):
                _lease_for(harness, request, NOW, ttl=ttl)

    native = bridge.issuance_errors

    def evaluate(**kwargs):
        admissions.append(_read_status(harness)["tasks"][1][bridge.ISSUANCE_FIELD]["state"])
        if len(admissions) == target:
            if cause == "dependency":
                kwargs["status"]["tasks"][0]["status"] = "in_progress"
            errors = native(**kwargs)
            fired.extend(copy.deepcopy(store.find_leases_for_task(TASK_ID)))
            if lapsed:
                clock[0] = harness["store_clock"][0] = deadline
            return errors
        errors = native(**kwargs)
        find_originals(len(admissions) + 1)
        return errors

    rejected = []

    def commit(config, candidate):
        if stage == "retry" and not rejected and candidate["tasks"][1][bridge.ISSUANCE_FIELD]["state"] == "issued":
            rejected.append(True)
            return False
        return harness["commit"](config, candidate)

    find_originals(1)
    monkeypatch.setattr(bridge, "issuance_errors", evaluate)
    revoked = _count_revocations(harness, monkeypatch)
    assert default_entry["run"](commit=commit, clock=lambda: clock[0])
    assert bool(rejected) is (stage == "retry")
    assert len(admissions) == target and admissions[-1] == ("issued" if stage == "issued" else "issuing")
    assert len(fired) == 1 + duplicated
    record = _read_status(harness)["tasks"][1][bridge.ISSUANCE_FIELD]
    assert record["state"] == ("expired_before_dispatch" if lapsed and stage == "issued" else "blocked")
    assert set(record["receipt"]["errors"]) - {"multiple conflicting durable leases were found"} == {
        *([_DEPENDENCY_REFUSED] if cause == "dependency" else []),
        *([bridge._CURRENT_LEASE_CONFLICT] if duplicated else []), *([_EXPIRED] if lapsed else [])}
    assert sorted(revoked) == (sorted(row["lease_id"] for row in fired) if revokes else [])
    after = store.find_leases_for_task(TASK_ID)
    assert {row["state"] for row in after} == {"revoked"} if revokes else after == fired
    assert {row["lease_id"]: row["durable_record_digest"] for row in record["receipt"]["owned_lease_receipts"]} == {
        row["lease_id"]: bridge._stable_digest(bridge._immutable_record(row), ensure_ascii=True) for row in fired}
    assert "dispatch" not in default_entry["calls"] and store.get(other["lease_id"]) == other_row
    settled, calls = harness["status_path"].read_bytes(), list(default_entry["calls"])
    assert not default_entry["run"](clock=lambda: clock[0]) and harness["status_path"].read_bytes() == settled
    assert store.find_leases_for_task(TASK_ID) == after and default_entry["calls"] == calls


def _assert_yields_once_the_original_is_back(
    harness: dict, default_entry: dict, native_store, row: dict, at: datetime, expected: list[str] | None = None,
) -> None:
    """The approval refused over the missing *row* stays spent; only a new one may use what is readable again."""
    store, replace, _ = native_store
    refused = _read_status(harness)["tasks"][1][bridge.ISSUANCE_FIELD]
    settled, calls = harness["status_path"].read_bytes(), list(default_entry["calls"])
    replace(row["lease_id"], row)
    durable = store.list_records()
    for minutes in range(2):
        assert not default_entry["run"](now=at + timedelta(minutes=minutes))
        assert (harness["status_path"].read_bytes(), store.list_records(), default_entry["calls"]) == (settled, durable, calls)
    _approve(harness, "after-recovery", at)
    _assert_settled(harness, default_entry, now=at, expected=expected, calls=["secret", "dispatch"] if expected is None else [])
    assert refused in _read_status(harness)["tasks"][1][bridge.ISSUANCE_HISTORY_FIELD]
    assert store.get(row["lease_id"]) == row


def test_failed_native_listing_never_authorizes_over_an_active_history(
    harness: dict, default_entry: dict, isolated_native_store, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The board lost the receipt, so only the listing knows the earlier approval."""
    store, _, _ = isolated_native_store
    request = _approve(harness, "a", NOW)
    active = _lease_for(harness, dict(request, approval_id="other", nonce="other"), NOW)
    before, revoked = store.get(active["lease_id"]), _count_revocations(harness, monkeypatch)
    fired = _fail_listing(store, monkeypatch)
    assert default_entry["run"]()
    assert fired
    record = _read_status(harness)["tasks"][1][bridge.ISSUANCE_FIELD]
    assert record["state"] == "blocked"
    assert record["receipt"]["errors"] == [bridge._LEASE_LOOKUP_FAILED]
    settled = harness["status_path"].read_bytes()
    assert not default_entry["run"]() and harness["status_path"].read_bytes() == settled
    assert default_entry["calls"] == [] and not revoked and store.get(active["lease_id"]) == before


@pytest.mark.parametrize("later_state", ["missing", "expired"])
@pytest.mark.parametrize("conflict", ["other_active", "bad_signature_history", "current_conflict", "current_unread",
                                      "current_signature_format", "current_timestamp", "initial_unread",
                                      "current_absent", "initial_absent", "recovery_unread", "recovery_absent"])
def test_checkpoint_refusal_keeps_its_diagnostic_and_the_original_it_found(
    harness: dict, default_entry: dict, isolated_native_store, monkeypatch: pytest.MonkeyPatch,
    conflict: str, later_state: str,
) -> None:
    store, replace, _ = isolated_native_store
    other, other_row = integration_tests._record_other_task_lease(harness)
    supervisor = integration_tests.supervisor
    orig_sync, orig_get, orig_list = supervisor.sync_status_pipeline, store.get, store.list_keyed_records
    fired: list[dict] = []
    listing: list[bool] = []

    def unread(lease_id):
        # The listing returned the original; only its later direct read fails or finds nothing.
        if not listing and lease_id == fired[0]["lease_id"]:
            if conflict.endswith("_absent"):
                return None
            raise native_lease.LeaseStateError("test-only-denied")
        return orig_get(lease_id)

    def list_keyed_records():
        listing.append(True)
        try:
            return orig_list()
        finally:
            listing.clear()

    def introduce():
        req = _read_status(harness)["tasks"][1][bridge.REQUEST_FIELD]
        if conflict in ("other_active", "bad_signature_history"):
            found = _lease_for(harness, dict(req, approval_id="other-app", nonce="other-nonce"),
                               NOW if conflict == "other_active" else NOW - timedelta(hours=1))
        else:
            found = _lease_for(harness, req, NOW)
        fired.append(found)
        damaged = store.get(found["lease_id"])
        if conflict == "bad_signature_history":
            damaged["lease"]["signature"]["value"] = "00" * 64
        elif conflict == "current_signature_format":
            damaged["lease"]["signature"] = "test-only-raw-signature"
        elif conflict == "current_timestamp":
            naive = {"issued_at": NOW.replace(tzinfo=None).isoformat()}
            damaged["lease"].update(naive)
            damaged["lease"]["signature"] = native_lease.sign_lease(damaged["lease"], private_key=harness["private_key"])
            damaged.update(naive)
        elif conflict.endswith(("_unread", "_absent")):
            monkeypatch.setattr(store, "list_keyed_records", list_keyed_records)
            monkeypatch.setattr(store, "get", unread)
        replace(found["lease_id"], damaged)

    def sync(config):
        ok = orig_sync(config)
        issuance = _read_status(harness)["tasks"][1].get(bridge.ISSUANCE_FIELD, {})
        if not fired and issuance.get("state") == "issuing" and issuance.get("receipt", {}).get("owned_lease_receipts"):
            introduce()
        return ok

    if conflict.startswith(("initial", "recovery")):
        introduce()
    recovery = conflict.startswith("recovery")
    if recovery:
        _interrupt_issuance(harness, _read_status(harness)["tasks"][1][bridge.REQUEST_FIELD], NOW)
    monkeypatch.setattr(supervisor, "sync_status_pipeline", sync)
    revoked = _count_revocations(harness, monkeypatch)
    assert default_entry["run"]()
    assert len(fired) == 1 and not revoked
    rec = _read_status(harness)["tasks"][1][bridge.ISSUANCE_FIELD]
    assert rec["state"] == "blocked" and rec["receipt"].get("issuance_not_attempted") is (None if recovery else True)
    assert "lease validation failed" not in rec["receipt"]["errors"]
    assert {
        "other_active": bridge._OTHER_APPROVAL_ACTIVE,
        "bad_signature_history": bridge._HISTORICAL_SIGNATURE_UNVERIFIABLE,
        "current_conflict": bridge._CURRENT_LEASE_CONFLICT,
        "current_signature_format": "lease signature format is invalid",
        "current_timestamp": "lease timestamp must be RFC3339 with a timezone",
    }.get(conflict, _HISTORICAL_CORRUPTED if conflict.endswith("_absent") else bridge._LEASE_LOOKUP_FAILED) in rec["receipt"]["errors"]
    # Only the lease that exists is named: never the id that was not written.
    lease_id = fired[0]["lease_id"]
    assert rec["receipt"]["lease_id"] is None and rec["receipt"]["related_lease_ids"] == [lease_id]
    if not conflict.startswith(("other", "bad")):
        kept, = rec["receipt"]["owned_lease_receipts"]
        assert (kept["lease_id"], kept["durable_record_digest"]) == (lease_id, bridge._stable_digest(
            bridge._immutable_record(orig_get(lease_id)), ensure_ascii=True))
    monkeypatch.setattr(store, "list_keyed_records", orig_list)
    monkeypatch.setattr(store, "get", orig_get)
    pinned = harness["status_path"].read_bytes(), store.list_records()
    assert len(pinned[1]) == 2 and not default_entry["run"]()
    assert (harness["status_path"].read_bytes(), store.list_records()) == pinned

    # A different approval must account for that original before it may continue.
    kept_row = store.get(lease_id)
    if later_state == "missing":
        replace(lease_id, None)
    later = NOW + timedelta(minutes=6)
    _approve(harness, "next", later)
    default_entry["calls"].clear()
    readable = {
        "bad_signature_history": [bridge._HISTORICAL_SIGNATURE_UNVERIFIABLE],
        "current_signature_format": [bridge._HISTORICAL_SIGNATURE_UNVERIFIABLE],
        "current_timestamp": [bridge._HISTORICAL_TIMESTAMPS_UNCERTAIN],
    }.get(conflict)
    expected = readable if later_state == "expired" else [_HISTORICAL_CORRUPTED]
    _assert_settled(harness, default_entry, now=later, expected=expected,
                    calls=["secret", "dispatch"] if expected is None else [])
    if later_state == "missing":
        _assert_yields_once_the_original_is_back(harness, default_entry, isolated_native_store, kept_row, later, readable)
    assert not revoked and store.get(other["lease_id"]) == other_row


@pytest.mark.parametrize("later_state", ["missing", "expired"])
@pytest.mark.parametrize("read", ["failed", "absent"])
@pytest.mark.parametrize("path", _PATHS)
@pytest.mark.parametrize("stage, lapses", [("issuing", False), ("issued", False), ("issued", True)])
def test_final_admission_keeps_a_second_original_it_only_listed(
    harness: dict, default_entry: dict, isolated_native_store, monkeypatch: pytest.MonkeyPatch,
    path: str, read: str, later_state: str, stage: str, lapses: bool,
) -> None:
    """A duplicate appears before or after the issued receipt; its own direct read never confirms it.

    A deadline crossed in that same read names the terminal state, not the reason.
    """
    store, replace, _ = isolated_native_store
    other, other_row = integration_tests._record_other_task_lease(harness)
    request = _approve(harness, "a", NOW)
    if path == "recovery":
        first = _lease_for(harness, request, NOW)
        _interrupt_issuance(harness, request, NOW)
    native_get, native_list, twins, lookups, unread = store.get, store.list_keyed_records, [], [], []
    clock = [NOW]

    def get(lease_id):
        if twins and not lookups and lease_id == twins[0]["lease_id"]:
            unread.append(lease_id)
            if lapses:
                clock[0] = harness["store_clock"][0] = NOW + timedelta(minutes=5)
            if read == "absent":
                return None
            raise native_lease.LeaseStateError("test-only-denied")
        return native_get(lease_id)

    def list_keyed_records():
        lookups.append(True)
        try:
            rows = native_list()
            current = _read_status(harness)["tasks"][1][bridge.ISSUANCE_FIELD]
            own = native_lease.leases_for_task([row for _, row in rows], TASK_ID)
            if not twins and own and current["state"] == stage and current["receipt"].get("owned_lease_receipts"):
                twins.append(_lease_for(harness, request, NOW))
                rows = native_list()
            return rows
        finally:
            lookups.clear()

    monkeypatch.setattr(store, "get", get)
    monkeypatch.setattr(store, "list_keyed_records", list_keyed_records)
    revoked = _count_revocations(harness, monkeypatch)
    assert default_entry["run"](clock=lambda: clock[0])
    assert unread
    monkeypatch.setattr(store, "get", native_get)
    monkeypatch.setattr(store, "list_keyed_records", native_list)
    record = _read_status(harness)["tasks"][1][bridge.ISSUANCE_FIELD]
    assert record["state"] == ("expired_before_dispatch" if lapses else "blocked")
    assert "dispatch" not in default_entry["calls"] and not revoked
    errors = record["receipt"]["errors"]
    assert (bridge._LEASE_LOOKUP_FAILED if read == "failed" else _HISTORICAL_CORRUPTED) in errors
    assert (_EXPIRED in errors) == lapses
    assert twins[0]["lease_id"] in record["receipt"]["related_lease_ids"]
    originals = {row["lease_id"]: row for row in store.find_leases_for_task(TASK_ID)}
    assert len(originals) == 2 and twins[0]["lease_id"] in originals and (path == "fresh" or first["lease_id"] in originals)
    assert {row["lease_id"]: row["durable_record_digest"] for row in record["receipt"]["owned_lease_receipts"]} == {
        lease_id: bridge._stable_digest(bridge._immutable_record(row), ensure_ascii=True) for lease_id, row in originals.items()}
    settled = harness["status_path"].read_bytes()
    assert not default_entry["run"](clock=lambda: clock[0]) and harness["status_path"].read_bytes() == settled

    if later_state == "missing":
        replace(twins[0]["lease_id"], None)
    later = NOW + timedelta(minutes=6)
    _approve(harness, "next", later)
    _assert_settled(harness, default_entry, now=later, expected=None if later_state == "expired" else [_HISTORICAL_CORRUPTED],
                    calls=["secret", "dispatch"] if later_state == "expired" else [])
    if later_state == "missing":
        _assert_yields_once_the_original_is_back(
            harness, default_entry, isolated_native_store, originals[twins[0]["lease_id"]], later)
    assert not revoked and store.get(other["lease_id"]) == other_row


@pytest.mark.parametrize("damage", ["lease_id_dict", "lease_id_list", "related_dict", "related_list", "store_state_dict", "store_state_list"])
def test_v178_item6_malformed_types_safely_refuse_without_exception(
    harness: dict, default_entry: dict, isolated_native_store, monkeypatch: pytest.MonkeyPatch,
    damage: str,
) -> None:
    store, replace, _ = isolated_native_store
    other, other_row = integration_tests._record_other_task_lease(harness)
    req = _approve(harness, "a", NOW)
    if damage.startswith("store_state_"):
        lease = _lease_for(harness, req, NOW)
        row = store.get(lease["lease_id"])
        row["state"] = {"store_state_dict": {"bad": 1}, "store_state_list": ["bad"]}[damage]
        replace(lease["lease_id"], row)
    else:
        _interrupt_issuance(harness, req, NOW)
        status = _read_status(harness)
        iss = status["tasks"][1][bridge.ISSUANCE_FIELD]
        bad_val = {"bad": 1} if damage.endswith("_dict") else ["bad"]
        if damage.startswith("lease_id_"):
            iss["receipt"]["lease_id"] = bad_val
        else:
            iss["receipt"]["related_lease_ids"] = [bad_val]
        harness["status_path"].write_text(json.dumps(status), encoding="utf-8")

    revoked = _count_revocations(harness, monkeypatch)
    before_status = harness["status_path"].read_bytes()
    before_store = store.list_records()
    for _ in range(2):
        default_entry["run"]()
        assert "dispatch" not in default_entry["calls"]
        assert not revoked
        assert store.get(other["lease_id"]) == other_row
        if damage.startswith(("lease_id_", "related_")):
            assert harness["status_path"].read_bytes() == before_status
        else:
            rec = _read_status(harness)["tasks"][1][bridge.ISSUANCE_FIELD]
            assert rec["state"] == "blocked"
            assert rec["receipt"]["errors"]
            assert store.list_records() == before_store


def _at_first_admission(monkeypatch: pytest.MonkeyPatch, act) -> list[bool]:
    """Run *act* once, after the first admission's last read and before it reads the clock."""
    native, fired = bridge.issuance_errors, []

    def evaluate(**kwargs):
        errors = native(**kwargs)
        if not fired:
            fired.append(True)
            act()
        return errors
    monkeypatch.setattr(bridge, "issuance_errors", evaluate)
    return fired


_OWN_SIGNATURE = _KEEPS["own_signature"]
_OTHER_KEY = "lease signature key_id does not match configured verification key"
# Correctly signed windows the native rule calls invalid, all of them past by NOW + 90 s.
_INVALID_WINDOWS = {
    "own_inverted": (NOW, NOW - timedelta(seconds=1)), "own_empty": (NOW, NOW),
    "own_over_ttl": (NOW + timedelta(seconds=89) - timedelta(seconds=native_lease.MAX_TTL_SECONDS), NOW + timedelta(seconds=90)),
}


def _configure_another_key(monkeypatch: pytest.MonkeyPatch) -> None:
    """Verify with a key that is not the one the signing secret holds."""
    monkeypatch.setenv("ODP_RELEASE_LEASE_PUBLIC_KEY", native_lease.generate_keypair()[1].decode())


@pytest.mark.parametrize("path", _PATHS)
@pytest.mark.parametrize("original, found", [
    ("missing_key", [bridge._VERIFICATION_MATERIAL_UNAVAILABLE]),
    ("own_signature", [bridge._CURRENT_LEASE_CONFLICT, _OWN_SIGNATURE]),
    ("other_key", [bridge._CURRENT_LEASE_CONFLICT, _OTHER_KEY]),
    ("own_inverted", [bridge._CURRENT_LEASE_CONFLICT, "lease validity window is invalid"]),
    ("own_empty", [bridge._CURRENT_LEASE_CONFLICT, "lease validity window is invalid"]),
    ("own_over_ttl", [bridge._CURRENT_LEASE_CONFLICT, "lease validity window exceeds maximum TTL"]),
    ("verified", []),
])
@pytest.mark.parametrize("lapsed", ["neither", "original", "request"])
def test_only_a_verified_original_with_a_valid_window_is_ever_called_expired(
    harness: dict, default_entry: dict, isolated_native_store, monkeypatch: pytest.MonkeyPatch,
    path: str, original: str, found: list[str], lapsed: str,
) -> None:
    """Stored dates prove an expiry only under a verified signature and a valid window; the request has its own."""
    store, _, _ = isolated_native_store
    other, other_row = integration_tests._record_other_task_lease(harness)
    deadline, clock = NOW + timedelta(seconds=90), [NOW]
    request = _approve(harness, "a", NOW, **({"expires_at": deadline.isoformat()} if lapsed == "request" else {}))
    window = _INVALID_WINDOWS.get(original)
    own = _lease_for(harness, request, NOW, ttl=90 if lapsed == "original" else 300,
                     **(dict(zip(("issued_at", "expires_at"), (each.isoformat() for each in window), strict=True)) if window else {}))
    if path == "recovery":
        _interrupt_issuance(harness, request, NOW)
    if original == "other_key":
        _configure_another_key(monkeypatch)
    elif original != "verified" and not window:
        _install_refusal(harness, monkeypatch, isolated_native_store, request, own, original)
    before, revoked = store.list_records(), _count_revocations(harness, monkeypatch)

    def cross():
        if lapsed != "neither":
            clock[0] = harness["store_clock"][0] = deadline
    fired = _at_first_admission(monkeypatch, cross)
    expired = lapsed == "request" or (lapsed == "original" and original == "verified")
    if original == "verified" and not expired:
        assert default_entry["run"](clock=lambda: clock[0]) and default_entry["calls"] == ["dispatch"]
    else:
        assert default_entry["run"](clock=lambda: clock[0])
        errors = _read_status(harness)["tasks"][1][bridge.ISSUANCE_FIELD]["receipt"]["errors"]
        assert sorted(errors) == sorted([*found, *([_EXPIRED] if expired else [])])
        assert default_entry["calls"] == []
    settled = harness["status_path"].read_bytes(), store.list_records(), list(default_entry["calls"])
    assert fired and not revoked and settled[1] == before and store.get(other["lease_id"]) == other_row
    assert not default_entry["run"](clock=lambda: clock[0])
    assert settled == (harness["status_path"].read_bytes(), store.list_records(), default_entry["calls"])


def _fail_opening(store, monkeypatch: pytest.MonkeyPatch, act) -> list[str]:
    """Open the real native backend, and refuse at the check it makes of existing state."""
    fired: list[str] = []
    if store._remote is not None:
        def exists(bucket):
            fired.append("bucket.exists")
            act()
            raise PermissionError(13, "test-only-denied")
        monkeypatch.setattr(type(store._remote._bucket), "exists", exists)
        monkeypatch.setattr(bridge, "LeaseStateStore", LeaseStateStore)
        return fired
    native_is_dir = Path.is_dir

    def is_dir(path, *args, **kwargs):
        if path == store.directory:
            fired.append("is_dir")
            act()
            return False
        return native_is_dir(path, *args, **kwargs)
    monkeypatch.setattr(Path, "is_dir", is_dir)
    monkeypatch.setattr(bridge, "LeaseStateStore", lambda uri, **kwargs: LeaseStateStore(store.directory, **kwargs))
    return fired


@pytest.mark.parametrize("path, window", [
    # A fresh request whose dates are inverted is refused before it opens the store.
    ("fresh", "valid"), ("fresh", "crossed"), ("recovery", "valid"), ("recovery", "crossed"), ("recovery", "request_inverted"),
])
@pytest.mark.parametrize("dependency", ["done", "in_progress"])
def test_a_store_that_cannot_be_opened_keeps_every_other_refusal(
    harness: dict, default_entry: dict, isolated_native_store, monkeypatch: pytest.MonkeyPatch,
    path: str, window: str, dependency: str,
) -> None:
    store, _, _ = isolated_native_store
    other, other_row = integration_tests._record_other_task_lease(harness)
    deadline, clock = NOW + timedelta(seconds=90), [NOW]
    request = _approve(harness, "a", NOW, **_LAPSED_WINDOWS.get(window, {"expires_at": deadline.isoformat()}))
    if path == "recovery":
        _lease_for(harness, request, NOW)
        _interrupt_issuance(harness, request, NOW)
    status = _read_status(harness)
    status["tasks"][0]["status"] = dependency
    harness["status_path"].write_text(json.dumps(status))
    before, revoked = store.list_records(), _count_revocations(harness, monkeypatch)

    def cross():
        if window == "crossed":
            clock[0] = deadline
    with monkeypatch.context() as fault:
        fired = _fail_opening(store, fault, cross)
        assert default_entry["run"](clock=lambda: clock[0])
        assert len(fired) == 1
        settled = harness["status_path"].read_bytes()
        assert not default_entry["run"](clock=lambda: clock[0])
        assert len(fired) == 1 and harness["status_path"].read_bytes() == settled
    refused = _read_status(harness)["tasks"][1][bridge.ISSUANCE_FIELD]
    assert refused["state"] == "blocked"
    assert refused["receipt"]["errors"] == [
        *({"crossed": [_EXPIRED], "request_inverted": [_REQUEST_TIME_UNCERTAIN]}.get(window, [])),
        *([_DEPENDENCY_REFUSED] if dependency != "done" else []), bridge._LEASE_LOOKUP_FAILED]
    assert "test-only" not in json.dumps(refused) + harness["activity_path"].read_text()
    assert default_entry["calls"] == [] and not revoked and store.list_records() == before
    # The store opens again: the original it holds has run out, so a new approval goes once.
    status = _read_status(harness)
    status["tasks"][0]["status"] = "done"
    harness["status_path"].write_text(json.dumps(status))
    later = NOW + timedelta(minutes=6)
    _approve(harness, "after-outage", later)
    _assert_settled(harness, default_entry, now=later, expected=None, calls=["secret", "dispatch"])
    assert not revoked and store.get(other["lease_id"]) == other_row
    assert all(store.get(row["lease_id"]) == row for row in before)


@pytest.mark.parametrize("path", _PATHS)
@pytest.mark.parametrize("obstacle", ["unknown_state", "unread"])
@pytest.mark.parametrize("beside, owned, unowned", [
    ("history_signature", [], [bridge._HISTORICAL_SIGNATURE_UNVERIFIABLE]),
    ("own_signature", [bridge._CURRENT_LEASE_CONFLICT, _OWN_SIGNATURE], []),
    ("missing_key", [bridge._VERIFICATION_MATERIAL_UNAVAILABLE], []),
])
def test_an_unknown_or_unread_record_does_not_hide_what_the_others_refuse(
    harness: dict, default_entry: dict, isolated_native_store, monkeypatch: pytest.MonkeyPatch,
    path: str, obstacle: str, beside: str, owned: list[str], unowned: list[str],
) -> None:
    store, replace, _ = isolated_native_store
    other, other_row = integration_tests._record_other_task_lease(harness)
    request = _approve(harness, "a", NOW)
    own = _lease_for(harness, request, NOW)
    if path == "recovery":
        _interrupt_issuance(harness, request, NOW)
    _install_refusal(harness, monkeypatch, isolated_native_store, request, own, beside)
    odd = _lease_for(harness, dict(request, approval_id="odd", nonce="odd"), NOW - timedelta(hours=1))
    if obstacle == "unknown_state":
        replace(odd["lease_id"], dict(store.get(odd["lease_id"]), state="paused"))
    before, revoked = store.list_records(), _count_revocations(harness, monkeypatch)
    native_list, native_get, listing, fired = store.list_keyed_records, store.get, [], []

    def list_keyed_records():
        listing.append(True)
        try:
            return native_list()
        finally:
            listing.clear()

    def get(lease_id):
        if lease_id == odd["lease_id"] and not listing:
            fired.append(lease_id)
            raise native_lease.LeaseStateError("test-only-transient")
        return native_get(lease_id)
    with monkeypatch.context() as fault:
        if obstacle == "unread":
            fault.setattr(store, "list_keyed_records", list_keyed_records)
            fault.setattr(store, "get", get)
        assert default_entry["run"]()
        settled = harness["status_path"].read_bytes()
        assert not default_entry["run"]() and harness["status_path"].read_bytes() == settled
    record = _read_status(harness)["tasks"][1][bridge.ISSUANCE_FIELD]
    assert bool(fired) is (obstacle == "unread") and record["state"] == "blocked"
    assert record["receipt"]["errors"] == [
        *owned, _UNKNOWN_STATE if obstacle == "unknown_state" else bridge._LEASE_LOOKUP_FAILED, *unowned]
    assert record["receipt"].get("lease_state_uncertain", False) is (path == "recovery")
    assert default_entry["calls"] == [] and not revoked and store.list_records() == before
    assert store.get(other["lease_id"]) == other_row


@pytest.mark.parametrize("path", _PATHS)
@pytest.mark.parametrize("damaged", ["receipt", "history"])
@pytest.mark.parametrize("window", _LAPSED_WINDOWS)
def test_damaged_evidence_keeps_what_the_request_itself_refuses(
    harness: dict, default_entry: dict, isolated_native_store, monkeypatch: pytest.MonkeyPatch,
    path: str, damaged: str, window: str,
) -> None:
    store, _, _ = isolated_native_store
    other, other_row = integration_tests._record_other_task_lease(harness)
    request = _approve(harness, "a", NOW, **_LAPSED_WINDOWS[window])
    if path == "recovery":
        _lease_for(harness, request, NOW)
        _interrupt_issuance(harness, request, NOW)
    status = _read_status(harness)
    task = status["tasks"][1]
    if damaged == "history":
        task[bridge.ISSUANCE_HISTORY_FIELD] = None
    else:
        task.setdefault(bridge.ISSUANCE_FIELD, {})["receipt"] = "damaged"
    harness["status_path"].write_text(json.dumps(status))
    before, evidence, revoked = store.list_records(), copy.deepcopy(task), _count_revocations(harness, monkeypatch)
    default_entry["run"]()
    settled = harness["status_path"].read_bytes(), harness["activity_path"].read_bytes()
    assert not default_entry["run"]()
    assert settled == (harness["status_path"].read_bytes(), harness["activity_path"].read_bytes())
    reported = [json.loads(line) for line in settled[1].decode().splitlines()]
    assert [each["errors"] for each in reported] == [[_KEEPS[window], _HISTORICAL_CORRUPTED]]
    after = _read_status(harness)["tasks"][1]
    assert after == evidence if damaged == "receipt" else after[bridge.ISSUANCE_HISTORY_FIELD] is None
    assert default_entry["calls"] == [] and not revoked and store.list_records() == before
    assert store.get(other["lease_id"]) == other_row


@pytest.mark.parametrize("slow", ["secret", "revoke_before_receipt", "refusal_cas", "revoke_before_dispatch"])
def test_a_refusal_judges_the_request_deadline_when_it_is_written(
    harness: dict, default_entry: dict, isolated_native_store, monkeypatch: pytest.MonkeyPatch, slow: str,
) -> None:
    """The step after the last admission takes the request past its deadline."""
    store, _, _ = isolated_native_store
    other, other_row = integration_tests._record_other_task_lease(harness)
    deadline, clock, fired = NOW + timedelta(seconds=90), [NOW], []
    request = _approve(harness, "a", NOW, expires_at=deadline.isoformat())
    commit, reasons = harness["commit"], [bridge._CURRENT_LEASE_CONFLICT]

    def cross():
        fired.append(slow)
        clock[0] = harness["store_clock"][0] = deadline

    if slow == "secret":
        external, reasons = bridge.subprocess.run, ["Secret Manager signing key is unavailable"]

        def run(command, **kwargs):
            if command[0] == "gcloud":
                cross()
                raise OSError("test-only-denied")
            return external(command, **kwargs)
        monkeypatch.setattr(bridge.subprocess, "run", run)
    elif slow == "refusal_cas":
        reasons = [_DEPENDENCY_REFUSED]
        status = _read_status(harness)
        status["tasks"][0]["status"] = "in_progress"
        harness["status_path"].write_text(json.dumps(status))

        def commit(config, candidate):
            if not fired and candidate["tasks"][1][bridge.ISSUANCE_FIELD]["state"] == "blocked":
                latest = _read_status(harness)
                latest["tasks"][1]["concurrent_note"] = "keep"
                assert harness["commit"](config, latest)
                cross()
            return harness["commit"](config, candidate)
    else:
        _lease_for(harness, request, NOW)
        if slow == "revoke_before_receipt":
            _lease_for(harness, request, NOW)
            reasons = [bridge._CURRENT_LEASE_CONFLICT]
        else:
            def commit(config, candidate):
                landed = harness["commit"](config, candidate)
                if candidate["tasks"][1][bridge.ISSUANCE_FIELD]["state"] == "issued":
                    _lease_for(harness, request, NOW)
                return landed
    revoked = _count_revocations(harness, monkeypatch)
    if slow.startswith("revoke"):
        counted = store.revoke

        def revoke(*args, **kwargs):
            result = counted(*args, **kwargs)
            if not fired:
                cross()
            return result
        monkeypatch.setattr(store, "revoke", revoke)
    assert default_entry["run"](commit=commit, clock=lambda: clock[0])
    record = _read_status(harness)["tasks"][1][bridge.ISSUANCE_FIELD]
    assert fired == [slow] and record["receipt"]["errors"] == [_EXPIRED, *reasons]
    assert record["state"] == ("expired_before_dispatch" if slow == "revoke_before_dispatch" else "blocked")
    assert len(revoked) == (2 if slow.startswith("revoke") else 0) and "dispatch" not in default_entry["calls"]
    settled, calls = harness["status_path"].read_bytes(), list(default_entry["calls"])
    assert not default_entry["run"](clock=lambda: clock[0])
    assert harness["status_path"].read_bytes() == settled and default_entry["calls"] == calls
    assert store.get(other["lease_id"]) == other_row


@pytest.mark.parametrize("lookup", ["read", "failed"])
@pytest.mark.parametrize("crossed", [None, "prewrite", "issuing"])
@pytest.mark.parametrize("key, found", [("same", []), ("other", [_OTHER_KEY]), ("missing", [bridge._VERIFICATION_MATERIAL_UNAVAILABLE])])
def test_a_lease_this_round_signed_expires_only_under_a_key_that_verifies_it(
    harness: dict, default_entry: dict, isolated_native_store, monkeypatch: pytest.MonkeyPatch,
    key: str, found: list[str], crossed: str | None, lookup: str,
) -> None:
    """The deadline passes before or after the durable write; a configured key that differs proves nothing."""
    store, _, _ = isolated_native_store
    other, other_row = integration_tests._record_other_task_lease(harness)
    harness["config"]["release_lease_issuer"]["ttl_seconds"] = 90
    _approve(harness, "a", NOW)
    if key == "other":
        _configure_another_key(monkeypatch)
    elif key == "missing":
        monkeypatch.delenv("ODP_RELEASE_LEASE_PUBLIC_KEY")
    clock, admissions, native = [NOW], [], bridge.issuance_errors
    native_list, native_get, listing = store.list_keyed_records, store.get, []

    def evaluate(**kwargs):
        errors = native(**kwargs)
        admissions.append(True)
        if len(admissions) == {"prewrite": 3, "issuing": 4}.get(crossed):
            clock[0] = harness["store_clock"][0] = NOW + timedelta(seconds=90)
        return errors

    def list_keyed_records():
        # Only the admission after the write cannot read: the listing then knows the lease.
        rows = native_list()
        if lookup == "failed" and native_lease.leases_for_task([row for _, row in rows], TASK_ID) and len(admissions) == 3:
            listing.append(True)
            raise native_lease.LeaseStateError("test-only-denied")
        return rows
    monkeypatch.setattr(bridge, "issuance_errors", evaluate)
    monkeypatch.setattr(store, "list_keyed_records", list_keyed_records)
    revoked = _count_revocations(harness, monkeypatch)
    # Under v20 Item #4, a missing or mismatched independent verification key refuses
    # BEFORE secret load and durable write (zero new durable leases written).
    written = crossed != "prewrite" and key == "same"
    expired = crossed is not None and key == "same"
    failed = written and lookup == "failed"
    keep_issuing = failed and not expired and key == "same"
    changed = default_entry["run"](clock=lambda: clock[0])
    assert changed is True
    record = _read_status(harness)["tasks"][1][bridge.ISSUANCE_FIELD]
    assert bool(listing) is failed
    dispatched = key == "same" and not expired and not failed
    assert default_entry["calls"] == ([] if key == "missing" else ["secret", *(["dispatch"] if dispatched else [])])
    if keep_issuing:
        assert record["state"] == "issuing"
        durable = {row["lease_id"]: row for row in store.list_records()}
        assert len(durable) == 2 and {row["state"] for row in durable.values()} == {"issued"}
        assert not revoked and native_get(other["lease_id"]) == other_row
        # Once the transient listing fault clears, recovery delivers the original lease once without re-signing.
        monkeypatch.setattr(store, "list_keyed_records", native_list)
        assert default_entry["run"](clock=lambda: clock[0])
        recovered = _read_status(harness)["tasks"][1][bridge.ISSUANCE_FIELD]
        assert recovered["state"] == "dispatched"
        assert default_entry["calls"] == ["secret", "dispatch"]
        assert {row["lease_id"]: row for row in store.list_records()} == durable
        settled = harness["status_path"].read_bytes()
        assert not default_entry["run"](clock=lambda: clock[0])
        assert harness["status_path"].read_bytes() == settled
        return
    if dispatched:
        assert record["state"] == "dispatched"
    else:
        assert record["state"] == "blocked"
        assert set(record["receipt"]["errors"]) - {bridge._CURRENT_LEASE_CONFLICT} == {
            *([bridge._LEASE_LOOKUP_FAILED] if failed else found), *([_EXPIRED] if expired else [])}
        assert "test-only" not in json.dumps(record) + harness["activity_path"].read_text()
    durable = {row["lease_id"]: row for row in store.list_records()}
    assert len(durable) == 1 + written and {row["state"] for row in durable.values()} == {"issued"}
    settled, calls = harness["status_path"].read_bytes(), list(default_entry["calls"])
    assert not default_entry["run"](clock=lambda: clock[0])
    assert harness["status_path"].read_bytes() == settled and default_entry["calls"] == calls
    assert {row["lease_id"]: row for row in store.list_records()} == durable
    assert not revoked and native_get(other["lease_id"]) == other_row


@pytest.mark.parametrize("path, stage", [*_ADMISSIONS, ("fresh", "prewrite")])
@pytest.mark.parametrize("change", ["registry_no_go", "manifest_damaged"])
def test_eligibility_withdrawn_during_any_ref_query_is_never_dispatched(
    harness: dict, default_entry: dict, isolated_native_store, monkeypatch: pytest.MonkeyPatch,
    path: str, stage: str, change: str,
) -> None:
    """The release inputs are read after the remote ref, so no admission can rely on those from before it."""
    store, _, _ = isolated_native_store
    other, other_row = integration_tests._record_other_task_lease(harness)
    request = _approve(harness, "a", NOW)
    if path == "recovery":
        _lease_for(harness, request, NOW)
        _interrupt_issuance(harness, request, NOW)
    target = 3 if stage == "prewrite" else _ADMISSIONS[path, stage]
    external, queries, rejected = bridge.subprocess.run, [], []

    def run(command, **kwargs):
        if command[:2] == ["git", "ls-remote"]:
            queries.append(_read_status(harness)["tasks"][1][bridge.ISSUANCE_FIELD]["state"])
            if len(queries) == target:
                _install_refusal(harness, monkeypatch, isolated_native_store, request, {}, change)
        return external(command, **kwargs)

    def commit(config, candidate):
        if stage == "retry" and not rejected and candidate["tasks"][1][bridge.ISSUANCE_FIELD]["state"] == "issued":
            rejected.append(True)
            return False
        return harness["commit"](config, candidate)
    monkeypatch.setattr(bridge.subprocess, "run", run)
    revoked = _count_revocations(harness, monkeypatch)
    assert default_entry["run"](commit=commit)
    record = _read_status(harness)["tasks"][1][bridge.ISSUANCE_FIELD]
    assert len(queries) == target and queries[-1] == ("issued" if stage == "issued" else "issuing")
    assert bool(rejected) is (stage == "retry")
    assert record["state"] == "blocked" and _KEEPS[change] in record["receipt"]["errors"]
    signed = path == "fresh" and stage in ("prewrite", "issuing", "retry", "issued")
    assert default_entry["calls"] == ["secret"] * (path == "fresh" and stage != "initial")
    own = store.find_leases_for_task(TASK_ID)
    assert len(own) == (path == "recovery" or signed and stage != "prewrite")
    assert all(row["state"] == "issued" for row in own)
    settled, calls = harness["status_path"].read_bytes(), list(default_entry["calls"])
    assert not default_entry["run"](commit=commit) and harness["status_path"].read_bytes() == settled
    assert store.find_leases_for_task(TASK_ID) == own and default_entry["calls"] == calls
    assert not revoked and store.get(other["lease_id"]) == other_row


@pytest.mark.parametrize("path", _PATHS)
@pytest.mark.parametrize("seconds", [-1, 0, 1])
@pytest.mark.parametrize("prior, refusal", [
    ("dispatched", None),
    ("signature", bridge._HISTORICAL_SIGNATURE_UNVERIFIABLE),
    ("missing_key", bridge._VERIFICATION_MATERIAL_UNAVAILABLE),
    ("over_ttl", bridge._HISTORICAL_VALIDITY_WINDOW_INVALID),
    ("absent", _HISTORICAL_CORRUPTED),
])
def test_a_new_approval_continues_from_the_deadline_of_a_verified_lease(
    harness: dict, default_entry: dict, isolated_native_store, monkeypatch: pytest.MonkeyPatch,
    path: str, seconds: int, prior: str, refusal: str | None,
) -> None:
    """A is dispatched. B, first proposed around A's expires_at, goes once from that instant on, never before."""
    store, replace, _ = isolated_native_store
    other, other_row = integration_tests._record_other_task_lease(harness)
    _approve(harness, "a", NOW)
    _assert_settled(harness, default_entry, now=NOW, expected=None, calls=["secret", "dispatch"])
    lease = default_entry["dispatched"][0]
    deadline = datetime.fromisoformat(lease["expires_at"])
    row, at = store.get(lease["lease_id"]), deadline + timedelta(seconds=seconds)
    if prior == "signature":
        row["lease"]["signature"]["value"] = "00" * 64
        replace(lease["lease_id"], row)
    elif prior == "over_ttl":
        # A second earlier approval; A itself stays intact and lapses at the same instant.
        row = store.get(_lease_for(
            harness, dict(harness["request"], approval_id="old", nonce="old"), NOW,
            issued_at=(deadline - timedelta(seconds=native_lease.MAX_TTL_SECONDS + 1)).isoformat(),
            expires_at=deadline.isoformat())["lease_id"])
    elif prior == "absent":
        replace(lease["lease_id"], None)
    request = _approve(harness, "b", at)
    if path == "recovery":
        own = _lease_for(harness, request, at)
        _interrupt_issuance(harness, request, at)
    if prior == "missing_key":
        monkeypatch.delenv("ODP_RELEASE_LEASE_PUBLIC_KEY")
    going = prior == "dispatched" and seconds >= 0
    # An interrupted issuance that competes with a verified active approval retires its own lease.
    retired = {own["lease_id"]} if path == "recovery" and prior == "dispatched" and seconds < 0 else set()
    if going:
        expected = None
    else:
        active = seconds < 0 and prior in ("dispatched", "over_ttl")
        expected = [*([bridge._OTHER_APPROVAL_ACTIVE] if active else []), *([refusal] if refusal else [])]
    durable = {each["lease_id"]: each for each in store.list_records()}
    assert default_entry["run"](now=at)
    record = _read_status(harness)["tasks"][1][bridge.ISSUANCE_FIELD]
    assert record["state"] == ("dispatched" if going else "blocked")
    if expected is not None:
        assert set(expected) <= set(record["receipt"]["errors"]) and _EXPIRED not in record["receipt"]["errors"]
        assert active or bridge._OTHER_APPROVAL_ACTIVE not in record["receipt"]["errors"]
    calls = ["secret", "dispatch", *((["dispatch"] if path == "recovery" else ["secret", "dispatch"]) if going else [])]
    assert default_entry["calls"] == calls
    after = {each["lease_id"]: each for each in store.list_records()}
    assert {lease_id for lease_id, each in durable.items() if after[lease_id] != each} == retired
    assert after[other["lease_id"]] == other_row and (prior == "absent" or after[row["lease_id"]] == row)
    settled = harness["status_path"].read_bytes()
    # The same approval is spent: not in the next round, nor once the deadline has passed.
    for later in (at, deadline, deadline + timedelta(seconds=2)):
        assert not default_entry["run"](now=max(at, later))
        assert harness["status_path"].read_bytes() == settled and default_entry["calls"] == calls
    assert {each["lease_id"]: each for each in store.list_records()} == after


class _SupervisorDied(BaseException):
    """The process is gone: no handler of the integration may run after it."""


def _die_during_issuance(harness: dict, default_entry: dict, store, monkeypatch: pytest.MonkeyPatch, *, at: str) -> None:
    """Run the real entry until *at* is durable ("reserved", "checkpoint" or "written"), then kill it."""
    native_write = store.record_issued

    def commit(config, status):
        landed = harness["commit"](config, status)
        receipt = status["tasks"][1][bridge.ISSUANCE_FIELD]["receipt"]
        if landed and at == ("checkpoint" if receipt.get("owned_lease_receipts") else "reserved"):
            raise _SupervisorDied
        return landed

    def record_issued(*args, **kwargs):
        native_write(*args, **kwargs)
        raise _SupervisorDied

    with monkeypatch.context() as fault:
        if at == "written":
            fault.setattr(store, "record_issued", record_issued)
        with pytest.raises(_SupervisorDied):
            default_entry["run"](commit=commit)


# A damaged record with a known state and nothing that says whose it is. Only its key does.
_BLANK = {"state": "issued", "lease": None}


def _disturb_reads(store, monkeypatch: pytest.MonkeyPatch, kind: str, listed: dict) -> list[str]:
    """Make this round's store reads incomplete ("listing") or contradict each other (every other *kind*).

    The listing shows *listed* damaged or not at all, or only its later direct read does.
    "both_blank" is no contradiction: both agree on a record that no longer says anything.
    """
    native_list, native_get = store.list_keyed_records, store.get
    listing, fired = [], []

    def damaged(row):
        return {"unknown": dict(row, state="paused"), "nameless": dict(row, lease=None), "blank": _BLANK,
                "other_task": dict(row, lease=dict(row["lease"], task_id="ANOTHER-TASK"))}[kind.split("_", 1)[1]]

    def list_keyed_records():
        if kind == "listing":
            fired.append(kind)
            raise native_lease.LeaseStateError("test-only-transient")
        listing.append(True)
        try:
            rows = native_list()
        finally:
            listing.clear()
        if not kind.startswith(("listed_", "both_")):
            return rows
        fired.append(kind)
        rest = [(key, row) for key, row in rows if key != listed["lease_id"]]
        return rest if kind == "listed_absent" else [
            (key, damaged(row) if key == listed["lease_id"] else row) for key, row in rows]

    def get(lease_id):
        if kind.startswith(("direct_", "both_")) and not listing and lease_id == listed["lease_id"]:
            fired.append(kind)
            return None if kind == "direct_absent" else damaged(native_get(lease_id))
        return native_get(lease_id)

    for name, replacement in (("list_keyed_records", list_keyed_records), ("get", get)):
        monkeypatch.setattr(store, name, replacement)
    return fired


_CONTRADICTIONS = ("listed_unknown", "listed_nameless", "listed_blank", "listed_other_task", "listed_absent",
                   "direct_unknown", "direct_absent", "both_blank")


@pytest.mark.parametrize("order", ["b_first", "a_recovers_first"])
@pytest.mark.parametrize("died_at, evidence, refusal", [
    ("reserved", "intact", None),
    ("reserved", "lapsed", None),
    ("reserved", "twice", None),
    ("reserved", "named_by_a_damaged_record", _HISTORICAL_CORRUPTED),
    ("reserved", "listing", bridge._LEASE_LOOKUP_FAILED),
    *(("reserved", kind, _HISTORICAL_CORRUPTED) for kind in _CONTRADICTIONS),
    ("reserved_by_the_dev_writer", "intact", _HISTORICAL_CORRUPTED),
    ("checkpoint", "intact", _HISTORICAL_CORRUPTED),
    ("written", "intact", bridge._OTHER_APPROVAL_ACTIVE),
])
def test_an_interrupted_issuance_yields_only_when_it_provably_never_wrote(
    harness: dict, default_entry: dict, isolated_native_store, monkeypatch: pytest.MonkeyPatch,
    order: str, died_at: str, evidence: str, refusal: str | None,
) -> None:
    """A dies at one persistence boundary; B, another valid approval, comes before or after A's recovery."""
    store, replace, _ = isolated_native_store
    other, other_row = integration_tests._record_other_task_lease(harness)
    _approve(harness, "old", NOW - timedelta(minutes=10))
    _assert_settled(harness, default_entry, now=NOW - timedelta(minutes=10), expected=None, calls=["secret", "dispatch"])
    old = default_entry["dispatched"][0]
    if died_at == "reserved_by_the_dev_writer":
        # The captured reservation belongs to approval "a" with the harness's own release.
        request_a = _approve(harness, "a", NOW)
        status = _read_status(harness)
        status["tasks"][1][bridge.ISSUANCE_HISTORY_FIELD] = [status["tasks"][1][bridge.ISSUANCE_FIELD]]
        harness["status_path"].write_text(json.dumps(status), encoding="utf-8")
        _interrupt_dev_writer(harness)
    else:
        for name in ("a0", "a") if evidence == "twice" else ("a",):
            request_a = _approve(harness, name, NOW)
            _die_during_issuance(harness, default_entry, store, monkeypatch, at=died_at)
    reserved = _read_status(harness)["tasks"][1][bridge.ISSUANCE_FIELD]
    assert reserved["state"] == "issuing" and bool(reserved["receipt"].get("owned_lease_receipts")) is (
        died_at in ("checkpoint", "written"))
    if evidence == "named_by_a_damaged_record":
        row = store.get(_lease_for(harness, request_a, NOW)["lease_id"])
        replace(row["lease_id"], dict(row, lease=None))
    at = NOW + timedelta(minutes=6 if evidence == "lapsed" else 0)
    disturbed = evidence if evidence in ("listing", *_CONTRADICTIONS) else None
    revoked, durable = _count_revocations(harness, monkeypatch), store.list_records()
    calls, recovered = list(default_entry["calls"]), None

    def settle() -> dict:
        """One round, its store reads disturbed the first time, and a second one that changes nothing."""
        nonlocal disturbed
        with monkeypatch.context() as fault:
            fired = _disturb_reads(store, fault, disturbed, old) if disturbed else [True]
            disturbed = None
            assert default_entry["run"](now=at) and fired
        settled, made = harness["status_path"].read_bytes(), list(default_entry["calls"])
        assert not default_entry["run"](now=at)
        assert harness["status_path"].read_bytes() == settled and default_entry["calls"] == made
        return _read_status(harness)["tasks"][1][bridge.ISSUANCE_FIELD]

    if order == "a_recovers_first":
        if died_at == "reserved_by_the_dev_writer":
            # Sourceless legacy reservation has no github_repository or dispatch_ref_sha:
            # keep it untouched on the board and refuse without reading store or signing.
            kept_bytes = harness["status_path"].read_bytes()
            assert not default_entry["run"](now=at)
            assert harness["status_path"].read_bytes() == kept_bytes
            assert default_entry["calls"] == calls
            reports = [
                json.loads(line)
                for line in harness["activity_path"].read_text(encoding="utf-8").splitlines()
            ]
            assert any(bridge._ISSUER_SETTINGS_CHANGED in row.get("errors", []) for row in reports)
        else:
            recovered = settle()
            # Never signed again. Only a complete original may still go, and go once.
            calls += ["dispatch"] if died_at == "written" else []
            assert default_entry["calls"] == calls
            assert recovered["state"] == ("dispatched" if died_at == "written" else "blocked")
            if died_at != "written":
                assert recovered["receipt"].get("issuance_not_attempted", False) is (refusal is None)
                assert recovered["receipt"].get("lease_state_uncertain", False) is (refusal is not None)
            assert recovered["approval_nonce_digest"] == reserved["approval_nonce_digest"]
            if evidence == "listing":
                assert refusal in recovered["receipt"]["errors"]
                refusal = _HISTORICAL_CORRUPTED  # What could not be read then leaves A's outcome unknown for good.
    _approve(harness, "b", at)
    result = settle()
    assert result["approval_id"] == "approval-b"
    if refusal is None:
        calls += ["secret", "dispatch"]
        assert result["state"] == "dispatched" and default_entry["dispatched"][-1]["approval_id"] == "approval-b"
    else:
        assert result["state"] == "blocked" and refusal in result["receipt"]["errors"]
    assert default_entry["calls"] == calls
    history = _read_status(harness)["tasks"][1][bridge.ISSUANCE_HISTORY_FIELD]
    assert history[-1] == (recovered or reserved)
    # A comes back: its nonce is spent, in whichever order the two were settled.
    integration_tests._set_request(harness, request_a)
    returned = settle()
    assert returned["state"] == "blocked" and default_entry["calls"] == calls
    assert "release approval nonce is unavailable or already used" in returned["receipt"]["errors"]
    after = {row["lease_id"]: row for row in store.list_records()}
    assert not revoked and all(after[row["lease_id"]] == row for row in durable)
    assert len(after) == len(durable) + (refusal is None) and after[other["lease_id"]] == other_row


# What a damaged reservation may hold instead of its approval's own identity; `...` drops the field.
_DAMAGED_IDENTITY = {
    "approval_blank": {"approval_id": " "}, "approval_empty": {"approval_id": ""}, "approval_other": {"approval_id": "approval-z"},
    "candidate_null": {"candidate_sha": None}, "candidate_text": {"candidate_sha": "damaged"}, "candidate_other": {"candidate_sha": "f" * 40},
    "manifest_null": {"manifest_digest": None}, "manifest_other": {"manifest_digest": "sha256:" + "f" * 64},
    "environment_text": {"target_environment": "damaged"}, "environment_other": {"target_environment": "production"},
    "run_null": {"manifest_run_id": None}, "run_text": {"manifest_run_id": "damaged"}, "run_other": {"manifest_run_id": "7"},
    "nonce_other": {"approval_nonce_digest": "sha256:" + "f" * 64}, "fingerprint_other": {"request_fingerprint": "sha256:" + "f" * 64},
    "task_other": {"task_id": "ANOTHER-TASK"}, "store_other": {"state_uri": "gs://another-bucket/release-leases"},
    "request_digest_lost": {"request_digest": ...}, "request_digest_other": {"request_digest": "sha256:" + "f" * 64},
    "binding_lost": {"request_binding_digest": ...}, "binding_other": {"request_binding_digest": "sha256:" + "f" * 64},
    "request_digest_other_unbound": {"request_digest": "sha256:" + "f" * 64, "request_binding_digest": ...},
    "both_digests_lost": {"request_digest": ..., "request_binding_digest": ...},
    "lineage_added": {"lineage_recovery_digest": "sha256:" + "f" * 64},
}


def _damaged_identity_errors(damage: str) -> list[str]:
    """Every damage is lost evidence; a store nobody vouches for is also named as such."""
    return [_HISTORICAL_CORRUPTED, *([bridge._HISTORY_STORE_UNTRUSTED] if damage == "store_other" else [])]


@pytest.mark.parametrize("damaged", ["reserved", "recovered"])
@pytest.mark.parametrize("damage", ["none", *_DAMAGED_IDENTITY])
def test_a_reservation_that_lost_its_identity_never_proves_it_was_unwritten(
    harness: dict, default_entry: dict, isolated_native_store, monkeypatch: pytest.MonkeyPatch, damaged: str, damage: str,
) -> None:
    """A dies right after reserving. Its receipt is damaged before or after its own recovery; then B comes."""
    store, _, _ = isolated_native_store
    other, other_row = integration_tests._record_other_task_lease(harness)
    _approve(harness, "a", NOW)
    _die_during_issuance(harness, default_entry, store, monkeypatch, at="reserved")
    revoked = _count_revocations(harness, monkeypatch)
    if damaged == "recovered":
        assert default_entry["run"]()
    status = _read_status(harness)
    record = status["tasks"][1][bridge.ISSUANCE_FIELD]
    record.update(_DAMAGED_IDENTITY.get(damage, {}))
    record = status["tasks"][1][bridge.ISSUANCE_FIELD] = _drop_fields(record)
    assert record["state"] == ("issuing" if damaged == "reserved" else "blocked")
    assert bridge._recognizable_issuance(record), "the damage must reach the reconciliation, not the shape check"
    harness["status_path"].write_text(json.dumps(status), encoding="utf-8")
    request = _approve(harness, "b", NOW)
    going = damage == "none"
    _assert_settled(harness, default_entry, now=NOW, expected=None if going else _damaged_identity_errors(damage),
                    calls=["secret", "dispatch"] if going else [])
    task = _read_status(harness)["tasks"][1]
    assert task[bridge.ISSUANCE_HISTORY_FIELD] == [record]
    assert task[bridge.ISSUANCE_FIELD]["approval_id"] == request["approval_id"]
    assert not revoked and store.get(other["lease_id"]) == other_row and len(store.list_records()) == 1 + going


@pytest.mark.parametrize("damage", ["approval_blank", "candidate_other", "manifest_other", "environment_other", "run_other",
                                    "nonce_other", "task_other", "store_other", "request_digest_lost", "lineage_added",
                                    "request_digest_other", "binding_lost", "binding_other", "request_digest_other_unbound",
                                    "both_digests_lost"])
def test_a_damaged_reservation_is_neither_resumed_nor_yielded(
    harness: dict, default_entry: dict, isolated_native_store, monkeypatch: pytest.MonkeyPatch, damage: str,
) -> None:
    """The damaged A comes back first, twice, and then B: nothing is signed, sent or retired at any point."""
    store, _, _ = isolated_native_store
    _approve(harness, "a", NOW)
    _die_during_issuance(harness, default_entry, store, monkeypatch, at="reserved")
    status = _read_status(harness)
    record = status["tasks"][1][bridge.ISSUANCE_FIELD]
    record.update(_DAMAGED_IDENTITY[damage])
    record = status["tasks"][1][bridge.ISSUANCE_FIELD] = _drop_fields(record)
    harness["status_path"].write_text(json.dumps(status), encoding="utf-8")
    revoked = _count_revocations(harness, monkeypatch)
    default_entry["run"]()
    recovered = _read_status(harness)["tasks"][1][bridge.ISSUANCE_FIELD]
    assert recovered == record or recovered["receipt"]["lease_state_uncertain"] is True
    settled = harness["status_path"].read_bytes()
    assert not default_entry["run"]() and harness["status_path"].read_bytes() == settled
    _approve(harness, "b", NOW)
    _assert_settled(harness, default_entry, now=NOW, expected=_damaged_identity_errors(damage), calls=[])
    assert _read_status(harness)["tasks"][1][bridge.ISSUANCE_HISTORY_FIELD] == [recovered]
    assert default_entry["calls"] == [] and not revoked and store.list_records() == []


@pytest.mark.parametrize("damage", [None, "sha256:" + "f" * 64, ...])
def test_an_unwritten_lineage_reservation_yields_only_with_its_binding(
    harness: dict, default_entry: dict, isolated_native_store, monkeypatch: pytest.MonkeyPatch, damage,
) -> None:
    """The fingerprint covers the lineage binding, so the reservation must still name it."""
    store, _, _ = isolated_native_store
    request = _approve(harness, "a", NOW)
    integration_tests._set_request(harness, dict(request, lineage_recovery=integration_tests._lineage_recovery(),
                                                 target_environment="staging"))
    _die_during_issuance(harness, default_entry, store, monkeypatch, at="reserved")
    status = _read_status(harness)
    record = status["tasks"][1][bridge.ISSUANCE_FIELD]
    assert record["lineage_recovery_digest"] == bridge._stable_digest(integration_tests._lineage_recovery())
    if damage is not None:
        record["lineage_recovery_digest"] = damage
        status["tasks"][1][bridge.ISSUANCE_FIELD] = _drop_fields(record)
        harness["status_path"].write_text(json.dumps(status), encoding="utf-8")
    _approve(harness, "b", NOW, target_environment="dev")
    harness["request"].pop("lineage_recovery", None)
    integration_tests._set_request(harness, harness["request"])
    _assert_settled(harness, default_entry, now=NOW, expected=None if damage is None else [_HISTORICAL_CORRUPTED],
                    calls=["secret", "dispatch"] if damage is None else [])


@pytest.mark.parametrize("settled", ["dispatched", "refused_before_reserving"])
@pytest.mark.parametrize("damage", ["none", "request_digest_lost", "request_digest_other", "binding_lost", "binding_other",
                                    "both_digests_lost"])
def test_every_receipt_of_this_writer_must_keep_its_request(
    harness: dict, default_entry: dict, isolated_native_store, monkeypatch: pytest.MonkeyPatch, settled: str, damage: str,
) -> None:
    """A finished normally, signed or not. Its receipt settles A for B only while it still names A's request."""
    store, _, _ = isolated_native_store
    _approve(harness, "a", NOW, **({} if settled == "dispatched" else {"candidate_sha": "damaged"}))
    assert default_entry["run"]()
    status, later = _read_status(harness), NOW + timedelta(minutes=6)
    record = status["tasks"][1][bridge.ISSUANCE_FIELD]
    assert record["state"] == ("dispatched" if settled == "dispatched" else "blocked")
    assert record["receipt"].get("reservation_not_attempted", False) is (settled != "dispatched")
    record.update(_DAMAGED_IDENTITY.get(damage, {}))
    record = status["tasks"][1][bridge.ISSUANCE_FIELD] = _drop_fields(record)
    assert record.get("request_digest") != harness["request"]["nonce"] and harness["request"]["nonce"] not in json.dumps(record)
    harness["status_path"].write_text(json.dumps(status), encoding="utf-8")
    revoked = _count_revocations(harness, monkeypatch)
    _approve(harness, "b", later, candidate_sha=CANDIDATE_SHA)
    _assert_settled(harness, default_entry, now=later, expected=None if damage == "none" else [_HISTORICAL_CORRUPTED],
                    calls=["secret", "dispatch"] if damage == "none" else [])
    assert _read_status(harness)["tasks"][1][bridge.ISSUANCE_HISTORY_FIELD] == [record] and not revoked


# A legal store key that no lease of these tests has.
_ELSEWHERE = "lease-" + "e" * 32


def _misplace(store, monkeypatch: pytest.MonkeyPatch, replace, row: dict, fired: list, *, at: int = 1,
              stays: bool = True) -> None:
    """Let listing number *at* find *row* under another legal key only. Its own key is back before any direct read.

    The copy under the other key *stays*, or that one listing is the only thing that ever saw it.
    The records really move in the backend, so its own enumeration reports the key.
    """
    native_list, listings = store.list_keyed_records, []

    def list_keyed_records():
        listings.append(True)
        if len(listings) != at:
            return native_list()
        replace(_ELSEWHERE, row)
        replace(row["lease_id"], None)
        rows = native_list()
        replace(row["lease_id"], row)
        assert (_ELSEWHERE, row) in rows and row["lease_id"] not in [key for key, _ in rows]
        if not stays:
            replace(_ELSEWHERE, None)
        fired.append("moved")
        return rows
    monkeypatch.setattr(store, "list_keyed_records", list_keyed_records)


def _list_once(store, monkeypatch: pytest.MonkeyPatch, replace, key: str, row: dict, *, late: bool) -> None:
    """Let only the next listing find *row* under *key*, or (*late*) only the reads after that listing."""
    native_list, listings = store.list_keyed_records, []

    def list_keyed_records():
        listings.append(True)
        if len(listings) > 1:
            return native_list()
        kept = store.get(key)
        if late:
            rows = native_list()
        replace(key, row)
        if not late:
            rows = native_list()
            replace(key, kept)
        assert ((key, row) in rows) is not late and store.get(key) == (row if late else kept)
        return rows
    monkeypatch.setattr(store, "list_keyed_records", list_keyed_records)


def _remains(field: str, value, where: str) -> dict:
    """A damaged record that kept one identity, in its envelope or in its lease, and a known state."""
    return {"state": "issued", "lease": None, field: value} if where == "envelope" else {"state": "issued", "lease": {field: value}}


def _assert_two_rounds(harness: dict, default_entry: dict, store, *, now: datetime, errors: list[str] | None, calls: list[str]) -> dict:
    """One round with this outcome and a second that changes nothing. Compares the raw listing, which ids cannot key."""
    durable, made = store.list_records(), default_entry["calls"] + calls
    assert default_entry["run"](now=now)
    record = _read_status(harness)["tasks"][1][bridge.ISSUANCE_FIELD]
    assert record["state"] == ("dispatched" if errors is None else "blocked")
    assert errors is None or record["receipt"]["errors"] == errors
    after = store.list_records()
    assert all(row in after for row in durable) and len(after) == len(durable) + (errors is None and "secret" in calls)
    settled = harness["status_path"].read_bytes(), harness["activity_path"].read_bytes()
    assert not default_entry["run"](now=now)
    assert settled == (harness["status_path"].read_bytes(), harness["activity_path"].read_bytes())
    assert default_entry["calls"] == made and store.list_records() == after
    return record


@pytest.mark.parametrize("order", ["b_first", "a_recovers_first", "a_recovers_beside_it"])
@pytest.mark.parametrize("where", ["envelope", "lease"])
@pytest.mark.parametrize("field, whose", [
    *((field, whose) for field in ("request_fingerprint", "approval_nonce_digest") for whose in ("a", "b", "c")), ("lease_id", "c"),
    # Nothing that names this task: an identity nobody knows, or none at all.
    ("request_fingerprint", "nobody"), ("approval_nonce_digest", "nobody"), ("lease_id", "nobody"), ("approval_nonce_digest", "absent"),
])
def test_one_surviving_identity_makes_a_damaged_record_this_tasks_evidence(
    harness: dict, default_entry: dict, isolated_native_store, monkeypatch: pytest.MonkeyPatch,
    order: str, where: str, field: str, whose: str,
) -> None:
    """C is verified and expired under its own key, A an empty reservation, B the next approval.

    A record under another key kept one identity of theirs. C's own intact record does not outweigh it.
    """
    store, replace, _ = isolated_native_store
    other, other_row = integration_tests._record_other_task_lease(harness)
    requests = {"c": _approve(harness, "c", NOW - timedelta(minutes=10))}
    _assert_settled(harness, default_entry, now=NOW - timedelta(minutes=10), expected=None, calls=["secret", "dispatch"])
    lease_c = default_entry["dispatched"][0]
    if whose == "absent":
        # A refusal in the history has no nonce digest either. Two missing values are not a match.
        _approve(harness, "without-a-nonce", NOW, nonce=None)
        assert default_entry["run"]()
        assert _read_status(harness)["tasks"][1][bridge.ISSUANCE_FIELD]["approval_nonce_digest"] is None
    requests["a"] = _approve(harness, "a", NOW)
    _die_during_issuance(harness, default_entry, store, monkeypatch, at="reserved")
    requests["b"] = dict(requests["a"], approval_id="approval-b", nonce="nonce-b")
    if whose in requests:
        value = {"lease_id": lease_c["lease_id"], "approval_nonce_digest": bridge._safe_digest(requests[whose]["nonce"]),
                 "request_fingerprint": bridge.request_fingerprint(TASK_ID, requests[whose])}[field]
    else:
        value = None if whose == "absent" else "lease-" + "d" * 32 if field == "lease_id" else "sha256:" + "d" * 64
    remains, revoked = _remains(field, value, where), _count_revocations(harness, monkeypatch)
    refused = whose in requests
    if order != "b_first":
        # B is not on the board yet, so a record that names only B says nothing about A.
        unwritten = order == "a_recovers_first" or whose not in ("a", "c")
        if order == "a_recovers_beside_it":
            replace(_ELSEWHERE, remains)
        recovered = _assert_two_rounds(harness, default_entry, store, now=NOW, calls=[], errors=[
            "issuing reservation has no active issued lease", *([] if unwritten else [_HISTORICAL_CORRUPTED])])
        assert recovered["receipt"].get("issuance_not_attempted", False) is unwritten
        assert recovered["receipt"].get("lease_state_uncertain", False) is not unwritten
    replace(_ELSEWHERE, remains)
    assert remains in store.list_records() and store.get(lease_c["lease_id"])["lease"] == lease_c
    integration_tests._set_request(harness, requests["b"])
    record = _assert_two_rounds(harness, default_entry, store, now=NOW, errors=[_HISTORICAL_CORRUPTED] if refused else None,
                                calls=[] if refused else ["secret", "dispatch"])
    assert record["approval_id"] == "approval-b" and not revoked and store.get(other["lease_id"]) == other_row


@pytest.mark.parametrize("order", ["b_first", "a_recovers_first"])
@pytest.mark.parametrize("named, where", [
    *((named, where) for named in ("pending", "pending_nobody", "own", "own_nobody") for where in ("envelope", "lease", "key_once")),
    ("pending", "key_stays"), ("pending", "key_late"),
])
def test_a_second_record_naming_this_approvals_lease_refuses_it(
    harness: dict, default_entry: dict, isolated_native_store, monkeypatch: pytest.MonkeyPatch, order: str, where: str, named: str,
) -> None:
    """The lease about to be written, or the interrupted original, has other evidence in the listing.

    Another key names it, or its own key holds a record that says nothing: gone at the direct read, there for both
    reads, or there only for the direct one.
    An earlier approval left an empty reservation, recovered before this one or not.
    """
    store, replace, _ = isolated_native_store
    other, other_row = integration_tests._record_other_task_lease(harness)
    _approve(harness, "earlier", NOW)
    _die_during_issuance(harness, default_entry, store, monkeypatch, at="reserved")
    if order == "a_recovers_first":
        _assert_two_rounds(harness, default_entry, store, now=NOW, calls=[], errors=["issuing reservation has no durable lease record"])
    request, pending, nobody = _approve(harness, "a", NOW), named.startswith("pending"), named.endswith("nobody")
    revoked, placed, stays, calls = _count_revocations(harness, monkeypatch), [], where != "key_once", list(default_entry["calls"])

    def place(lease_id: str) -> None:
        on_key = where.startswith("key_")
        placed.append(_BLANK if on_key else _remains("lease_id", "lease-" + "d" * 32 if nobody else lease_id, where))
        key = lease_id if on_key and not nobody else _ELSEWHERE
        if where in ("key_once", "key_late"):
            _list_once(store, monkeypatch, replace, key, placed[0], late=where == "key_late")
        else:
            replace(key, placed[0])

    def commit(config, status):
        landed = harness["commit"](config, status)
        originals = status["tasks"][1][bridge.ISSUANCE_FIELD]["receipt"].get("owned_lease_receipts")
        if landed and originals and pending and not placed:
            place(originals[0]["lease_id"])
        return landed
    if not pending and not stays:
        # Only the checkpoint tells whose key this is.
        _die_during_issuance(harness, default_entry, store, monkeypatch, at="written")
        calls = list(default_entry["calls"])
    elif not pending:
        _lease_for(harness, request, NOW)
        status = _read_status(harness)
        status["tasks"][1].setdefault(bridge.ISSUANCE_HISTORY_FIELD, []).append(status["tasks"][1][bridge.ISSUANCE_FIELD])
        harness["status_path"].write_text(json.dumps(status), encoding="utf-8")
        _interrupt_dev_writer(harness)
        status = _read_status(harness)
        legacy = status["tasks"][1][bridge.ISSUANCE_FIELD]
        legacy["github_repository"] = harness["config"]["release_lease_issuer"]["github_repository"]
        legacy["dispatch_ref_sha"] = CANDIDATE_SHA
        legacy["receipt"]["dispatch_ref_sha"] = CANDIDATE_SHA
        harness["status_path"].write_text(json.dumps(status), encoding="utf-8")
    before = store.list_records()
    if not pending:
        place(next(row["lease_id"] for row in before if row["lease"]["task_id"] == TASK_ID))
    assert default_entry["run"](commit=commit)
    record, after = _read_status(harness)["tasks"][1][bridge.ISSUANCE_FIELD], store.list_records()
    assert len(placed) == 1 and (placed[0] in after) is stays and all(row in after for row in before)
    assert record["state"] == ("dispatched" if nobody else "blocked")
    assert nobody or record["receipt"]["errors"] == [
        *([] if pending else ["issuing reservation has no active issued lease"]), _HISTORICAL_CORRUPTED]
    calls += [*(["secret"] if pending else []), *(["dispatch"] if nobody else [])]
    assert default_entry["calls"] == calls
    # Refused before its write, the pending lease was never stored.
    assert len(after) == len(before) + stays + (pending and nobody)
    assert record["receipt"].get("issuance_not_attempted", False) is (pending and not nobody)
    settled = harness["status_path"].read_bytes()
    assert not default_entry["run"]() and harness["status_path"].read_bytes() == settled
    assert default_entry["calls"] == calls and store.list_records() == after
    # Everything of this approval has expired by now. In the way stands a record that still names its stored lease,
    # or that the key nothing was ever written to has been seen in use.
    later, blocked = NOW + timedelta(minutes=6), not nobody and (stays or pending)
    _approve(harness, "next", later)
    _assert_two_rounds(harness, default_entry, store, now=later, errors=[_HISTORICAL_CORRUPTED] if blocked else None,
                       calls=[] if blocked else ["secret", "dispatch"])
    assert not revoked and store.get(other["lease_id"]) == other_row


@pytest.mark.parametrize("order", ["b_first", "a_recovers_first"])
@pytest.mark.parametrize("signed, refusal", [
    ("for_its_task", None), ("under_another_key", _HISTORICAL_CORRUPTED), ("for_another_lease", bridge._HISTORICAL_SIGNATURE_UNVERIFIABLE),
    ("without_a_key", bridge._VERIFICATION_MATERIAL_UNAVAILABLE),
])
def test_only_a_verified_lease_of_another_task_may_share_a_nonce(
    harness: dict, default_entry: dict, isolated_native_store, monkeypatch: pytest.MonkeyPatch,
    order: str, signed: str, refusal: str | None,
) -> None:
    """A whole record names another task and A's nonce: that task's own lease, or what damage made of A's."""
    store, replace, _ = isolated_native_store
    request_a = _approve(harness, "a", NOW)
    _die_during_issuance(harness, default_entry, store, monkeypatch, at="reserved")
    if order == "a_recovers_first":
        assert default_entry["run"]()
    lease = _lease_for(harness, request_a, NOW, task_id="OTHER-TASK-999", request_fingerprint="sha256:" + "c" * 64)
    row = store.get(lease["lease_id"])
    if signed == "for_another_lease":
        row["lease"]["signature"]["value"] = "00" * 64
        replace(lease["lease_id"], row)
    stored_as = _ELSEWHERE if signed == "under_another_key" else lease["lease_id"]
    if signed == "under_another_key":
        replace(lease["lease_id"], None)
        replace(stored_as, row)
    revoked = _count_revocations(harness, monkeypatch)
    _approve(harness, "b", NOW)
    with monkeypatch.context() as outage:
        if signed == "without_a_key":
            outage.delenv("ODP_RELEASE_LEASE_PUBLIC_KEY")
        unresolved = [_HISTORICAL_CORRUPTED] if order == "b_first" and refusal != _HISTORICAL_CORRUPTED else []
        _assert_two_rounds(harness, default_entry, store, now=NOW, errors=[refusal, *unresolved] if refusal else None,
                           calls=[] if refusal else ["secret", "dispatch"])
    if signed == "without_a_key":
        # The key is back: the other task's lease was never this task's evidence.
        _approve(harness, "next", NOW)
        _assert_two_rounds(harness, default_entry, store, now=NOW, errors=None, calls=["secret", "dispatch"])
    assert not revoked and store.get(stored_as) == row


_LOST_BOTH = _DAMAGED_IDENTITY["both_digests_lost"]
_OTHER_DIGEST = "sha256:" + "f" * 64


@pytest.mark.parametrize("order", ["a_first", "b_first"])
@pytest.mark.parametrize("writer, damage, redated, intact", [
    ("this", {}, False, True), ("this", {}, True, False),
    ("this", _LOST_BOTH, False, False), ("this", _LOST_BOTH, True, False),
    ("dev", {}, False, True), ("dev", {}, True, False),
    ("dev", {"checkpoint_source": ...}, False, False), ("dev", {"checkpoint_source": ...}, True, False),
    ("dev", {"checkpoint_source": {"request_digest": _OTHER_DIGEST}}, False, False),
    ("dev", {"checkpoint_source": {"reservation_digest": _OTHER_DIGEST}}, False, False),
    ("dev", {"checkpoint_source": {"reservation_digest": ...}}, False, False),
    ("dev", {"updated_at": "2026-01-01T00:00:00+00:00"}, False, False),
    ("dev", {"request_digest": _OTHER_DIGEST}, False, False),
    ("dev", {"receipt": {"owned_lease_receipts": ..., "related_lease_ids": ...}}, False, False),
])
def test_a_checkpoint_is_recovered_only_while_its_writer_and_request_are_proven(
    harness: dict, default_entry: dict, isolated_native_store, monkeypatch: pytest.MonkeyPatch,
    order: str, writer: str, damage: dict, redated: bool, intact: bool,
) -> None:
    """A dies with its original stored and checkpointed, on its own reservation or on one origin/dev's writer left.

    *redated* moves the approval date, which the fingerprint does not cover. B comes once A's original has expired.
    """
    store, _, _ = isolated_native_store
    other, other_row = integration_tests._record_other_task_lease(harness)
    request = _approve(harness, "a", NOW)
    if writer == "dev":
        _lease_for(harness, request, NOW)
        _interrupt_dev_writer(harness)
        status = _read_status(harness)
        legacy = status["tasks"][1][bridge.ISSUANCE_FIELD]
        legacy["github_repository"] = harness["config"]["release_lease_issuer"]["github_repository"]
        legacy["dispatch_ref_sha"] = CANDIDATE_SHA
        legacy["receipt"]["dispatch_ref_sha"] = CANDIDATE_SHA
        harness["status_path"].write_text(json.dumps(status), encoding="utf-8")
    _die_during_issuance(harness, default_entry, store, monkeypatch, at="written" if writer == "this" else "checkpoint")
    status = _read_status(harness)
    task = status["tasks"][1]
    record = task[bridge.ISSUANCE_FIELD]
    assert record["state"] == "issuing" and record["receipt"]["owned_lease_receipts"]
    assert ("request_digest" in record, "checkpoint_source" in record) == (writer == "this", writer == "dev")
    for field, value in damage.items():
        record[field] = dict(record[field], **value) if isinstance(value, dict) else value
    record = task[bridge.ISSUANCE_FIELD] = _drop_fields(record)
    assert bridge._recognizable_issuance(record), "the damage must reach the reconciliation, not the shape check"
    if redated:
        task[bridge.REQUEST_FIELD]["approved_at"] = (NOW - timedelta(seconds=1)).isoformat()
    harness["status_path"].write_text(json.dumps(status), encoding="utf-8")
    stored, revoked, calls = store.list_records(), _count_revocations(harness, monkeypatch), list(default_entry["calls"])
    assert len(stored) == 2
    if order == "a_first":
        kept = harness["status_path"].read_bytes()
        assert default_entry["run"]() is intact
        calls += ["dispatch"] if intact else []
        settled = harness["status_path"].read_bytes()
        assert intact or settled == kept
        assert not default_entry["run"]() and harness["status_path"].read_bytes() == settled
        assert default_entry["calls"] == calls and store.list_records() == stored
        record = _read_status(harness)["tasks"][1][bridge.ISSUANCE_FIELD]
        assert record["state"] == ("dispatched" if intact else "issuing")
    # The dates belong to A's request; its record alone is whole, so the expired original settles it for B.
    settles = intact or not damage
    later = NOW + timedelta(minutes=6)
    _approve(harness, "b", later)
    _assert_two_rounds(harness, default_entry, store, now=later, errors=None if settles else [_HISTORICAL_CORRUPTED],
                       calls=["secret", "dispatch"] if settles else [])
    assert _read_status(harness)["tasks"][1][bridge.ISSUANCE_HISTORY_FIELD] == [record]
    assert not revoked and store.get(other["lease_id"]) == other_row and all(row in store.list_records() for row in stored)


@pytest.mark.parametrize("path", _PATHS)
@pytest.mark.parametrize("kind", ["intact", "listing", *_CONTRADICTIONS, "changed_between_reads", "changed_after_its_read",
                                  "second_names_c", "second_names_own", "second_names_nobody",
                                  "moved_c", "moved_own", "moved_nobody"])
def test_the_last_shared_read_refuses_every_contradiction_it_has_seen(
    harness: dict, default_entry: dict, isolated_native_store, monkeypatch: pytest.MonkeyPatch, path: str, kind: str,
) -> None:
    """C is verified and expired, A an empty reservation, and B is already on the board as issued.

    Whatever the last admission sees of C must agree. Nothing it has seen may be dropped,
    so the outcome is derived from the reads themselves, not from the injected fault.
    """
    store, replace, _ = isolated_native_store
    other, other_row = integration_tests._record_other_task_lease(harness)
    _approve(harness, "c", NOW - timedelta(minutes=10))
    _assert_settled(harness, default_entry, now=NOW - timedelta(minutes=10), expected=None, calls=["secret", "dispatch"])
    lease_c = default_entry["dispatched"][0]
    row_c = store.get(lease_c["lease_id"])
    _approve(harness, "a", NOW)
    _die_during_issuance(harness, default_entry, store, monkeypatch, at="reserved")
    request = _approve(harness, "b", NOW)
    if path == "recovery":
        _lease_for(harness, request, NOW)
        _interrupt_issuance(harness, request, NOW)
    revoked, calls, seen, fired, listing = _count_revocations(harness, monkeypatch), list(default_entry["calls"]), [], [], []
    second: list[dict] = []  # What the listing showed under another key for a lease this task knows.
    moved: list[dict] = []  # A whole original that the listing finds under another key, and only there.

    with monkeypatch.context() as fault:
        def watch() -> None:
            """From the issued receipt on, disturb the reads of C and note what each one returned."""
            fired.extend([True] if kind == "intact" else [])
            if kind.startswith("second_"):
                receipt = _read_status(harness)["tasks"][1][bridge.ISSUANCE_FIELD]["receipt"]
                named = {"c": lease_c["lease_id"], "own": receipt["lease_id"], "nobody": "lease-" + "d" * 32}[kind.split("_")[-1]]
                replace(_ELSEWHERE, _remains("lease_id", named, "envelope"))
                fired.append(kind)
            if kind.startswith("moved_"):
                own = _read_status(harness)["tasks"][1][bridge.ISSUANCE_FIELD]["receipt"]["lease_id"]
                moved.append({"c": row_c, "own": store.get(own), "nobody": other_row}[kind.split("_")[-1]])
                _misplace(store, fault, replace, moved[0], fired)
            disturbed = _disturb_reads(store, fault, kind, lease_c) if kind in ("listing", *_CONTRADICTIONS) else fired
            shown_list, shown_get = store.list_keyed_records, store.get

            def change() -> None:
                if not fired:
                    fired.append(kind)
                    replace(row_c["lease_id"], dict(row_c, state="paused"))

            def list_keyed_records():
                listing.append(True)
                try:
                    rows = shown_list()
                except native_lease.LeaseStateError:
                    seen.append(("list", "unreadable"))
                    raise
                finally:
                    listing.clear()
                    fired.extend(disturbed if disturbed is not fired else [])
                seen.append(("list", next((row for key, row in rows if key == row_c["lease_id"]), None)))
                known = {row_c["lease_id"], _read_status(harness)["tasks"][1][bridge.ISSUANCE_FIELD]["receipt"]["lease_id"]}
                second.extend(row for key, row in rows if key == _ELSEWHERE and row["lease_id"] in known)
                if kind == "changed_between_reads":
                    change()
                return rows

            def get(lease_id):
                row = shown_get(lease_id)
                if lease_id == row_c["lease_id"] and not listing:
                    seen.append(("get", row))
                    fired.extend(disturbed if disturbed is not fired else [])
                    if kind == "changed_after_its_read":
                        change()
                return row
            fault.setattr(store, "list_keyed_records", list_keyed_records)
            fault.setattr(store, "get", get)

        def commit(config, status):
            landed = harness["commit"](config, status)
            if landed and not seen and status["tasks"][1][bridge.ISSUANCE_FIELD]["state"] == "issued":
                watch()
            return landed
        assert default_entry["run"](commit=commit)
    assert fired and seen[0][0] == "list"
    assert bool(second) is (kind in ("second_names_c", "second_names_own", "moved_c", "moved_own"))
    consistent = all(row == row_c for _, row in seen) and not second
    record = _read_status(harness)["tasks"][1][bridge.ISSUANCE_FIELD]
    assert record["approval_id"] == "approval-b"
    query_failed = kind == "listing"
    assert record["state"] == ("dispatched" if consistent else "issued" if query_failed else "blocked")
    if query_failed:
        assert record["dispatch"] == "pending" and record["receipt"]["errors"] == []
    assert consistent is (kind in ("intact", "changed_after_its_read", "second_names_nobody", "moved_nobody"))
    # One listing serves every question, so a change after C's own read was not seen by anyone.
    assert [read for read, _ in seen] == (["list"] if kind == "listing" else ["list", "get"])
    if not consistent and not query_failed:
        assert {
            "listed_unknown": _UNKNOWN_STATE, "direct_unknown": _UNKNOWN_STATE,
            "changed_between_reads": _UNKNOWN_STATE,
        }.get(kind, _HISTORICAL_CORRUPTED) in record["receipt"]["errors"]
    calls += [*(["secret"] if path == "fresh" else []), *(["dispatch"] if consistent else [])]
    assert default_entry["calls"] == calls and not revoked
    if kind.startswith(("second_", "moved_")):
        assert store.get(_ELSEWHERE) == moved[0] if moved else store.get(_ELSEWHERE)["lease"] is None
        replace(_ELSEWHERE, None)
    after = {row["lease_id"]: row for row in store.list_records()}
    assert after[other["lease_id"]] == other_row and len(after) == 3
    assert after[row_c["lease_id"]] == (dict(row_c, state="paused") if kind.startswith("changed") else row_c)
    assert after[record["receipt"]["lease_id"]]["state"] == "issued"
    if query_failed:
        # The unavailable listing is not contradictory evidence. Once it is
        # readable, resume the same original through the real entrypoint once.
        assert default_entry["run"]()
        calls += ["dispatch"]
        assert default_entry["dispatched"][-1]["lease_id"] == record["receipt"]["lease_id"]
        assert _read_status(harness)["tasks"][1][bridge.ISSUANCE_FIELD]["state"] == "dispatched"
    settled = harness["status_path"].read_bytes(), harness["activity_path"].read_bytes()
    assert not default_entry["run"]()
    assert settled == (harness["status_path"].read_bytes(), harness["activity_path"].read_bytes())
    assert default_entry["calls"] == calls and not revoked and {row["lease_id"]: row for row in store.list_records()} == after


@pytest.mark.parametrize("stays", [True, False], ids=["it_stays_there", "seen_once"])
@pytest.mark.parametrize("path, at, whose", [
    *(("fresh", at, whose) for at in (1, 2, 3) for whose in ("c", "nobody")),
    *(("recovery", 1, whose) for whose in ("c", "own", "nobody")),
])
def test_an_original_listed_only_under_another_key_settles_nothing(
    harness: dict, default_entry: dict, isolated_native_store, monkeypatch: pytest.MonkeyPatch,
    path: str, at: int, whose: str, stays: bool,
) -> None:
    """Every admission before the last one: initial, before signing and before the write.

    The listing finds a whole original under another key, then the direct read finds it under its own.
    The contents agree, the sources do not. C is verified and expired, "own" is B's interrupted original.
    """
    store, replace, _ = isolated_native_store
    other, other_row = integration_tests._record_other_task_lease(harness)
    _approve(harness, "c", NOW - timedelta(minutes=10))
    _assert_settled(harness, default_entry, now=NOW - timedelta(minutes=10), expected=None, calls=["secret", "dispatch"])
    row = store.get(default_entry["dispatched"][0]["lease_id"])
    request = _approve(harness, "b", NOW)
    if path == "recovery":
        own = _lease_for(harness, request, NOW)
        _interrupt_issuance(harness, request, NOW)
        row = store.get(own["lease_id"]) if whose == "own" else row
    row = other_row if whose == "nobody" else row
    before, revoked, calls, fired = store.list_records(), _count_revocations(harness, monkeypatch), list(default_entry["calls"]), []
    with monkeypatch.context() as fault:
        _misplace(store, fault, replace, row, fired, at=at, stays=stays)
        assert default_entry["run"]()
        settled = harness["status_path"].read_bytes(), harness["activity_path"].read_bytes()
        assert not default_entry["run"]()
    assert fired and settled == (harness["status_path"].read_bytes(), harness["activity_path"].read_bytes())
    record, refused = _read_status(harness)["tasks"][1][bridge.ISSUANCE_FIELD], whose != "nobody"
    assert record["approval_id"] == "approval-b" and record["state"] == ("blocked" if refused else "dispatched")
    assert not refused or _HISTORICAL_CORRUPTED in record["receipt"]["errors"]
    calls += [*(["secret"] if path == "fresh" and (at > 1 or not refused) else []), *([] if refused else ["dispatch"])]
    assert default_entry["calls"] == calls and not revoked and store.get(_ELSEWHERE) == (row if stays else None)
    # Nothing was written for a refused approval, and every original is what it was.
    after = store.list_records()
    assert all(kept in after for kept in before)
    assert len(after) == len(before) + stays + (path == "fresh" and not refused)
    # Everything of B's has expired by now. Only the misplaced copy can still stand in the way.
    later, blocked = NOW + timedelta(minutes=6), refused and stays
    _approve(harness, "next", later)
    _assert_two_rounds(harness, default_entry, store, now=later, errors=[_HISTORICAL_CORRUPTED] if blocked else None,
                       calls=[] if blocked else ["secret", "dispatch"])
    assert not revoked and store.get(other["lease_id"]) == other_row


@pytest.fixture(params=[None, "synthetic-operator-token"], ids=["no_token", "operator_token"])
def outer_access_token(monkeypatch: pytest.MonkeyPatch, request) -> str | None:
    """What the shell that starts the tests exports. Requested before the store fixtures, which must not care."""
    name = "ODP_RELEASE_LEASE_GCS_ACCESS_TOKEN"
    monkeypatch.setenv(name, request.param) if request.param else monkeypatch.delenv(name, raising=False)
    return request.param


def test_the_isolated_stores_ignore_an_exported_access_token(
    outer_access_token: str | None, harness: dict, default_entry: dict, isolated_native_store,
) -> None:
    """The same issuance runs on both backends whether or not the shell exports a token."""
    store, _, _ = isolated_native_store
    _approve(harness, "a", NOW)
    _assert_settled(harness, default_entry, now=NOW, expected=None, calls=["secret", "dispatch"])
    assert [row["lease"] for row in store.list_records()] == default_entry["dispatched"]
