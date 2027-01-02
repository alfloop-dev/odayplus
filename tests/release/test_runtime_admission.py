"""Admission tests for the single authoritative runtime release check.

The old check accepted any `--lease` string that matched an identifier regex,
so these tests exist mainly to prove that is gone: a release is admitted only
by a Supervisor-issued lease that is signed, current, unconsumed, and bound to
this exact task, SHA, manifest, environment, and action, *and* by a staged gate
registry that admits the requested environment.
"""

from __future__ import annotations

import json
import subprocess
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from io import BytesIO
from pathlib import Path
from unittest.mock import Mock

import pytest
from cryptography.hazmat.primitives.serialization import load_pem_private_key

from delivery_toolchain.release.check_runtime_admission import (
    main,
    registry_admission_errors,
)
from delivery_toolchain.release.release_lease import (
    LINEAGE_RECOVERY_INCIDENT,
    STATE_CONSUMED,
    STATE_ISSUED,
    LeaseStateStore,
    build_lease,
    generate_keypair,
    sign_lease,
)
from delivery_toolchain.release.release_manifest import (
    build_release_profile,
    compute_manifest_digest,
)

SHA = "e" * 40
TASK_ID = "SINGLE-RUNTIME-RELEASE-0D1603CF"
RELEASE_ID = "odp-20260824-001"


def build_manifest(candidate_sha: str = SHA) -> dict:
    manifest = {
        "schema_version": 2,
        "release_id": RELEASE_ID,
        "candidate_sha": candidate_sha,
        "components": {
            "api": {"image": "ghcr.io/example/api@sha256:" + "1" * 64},
        },
        "migration_digest": "sha256:" + "a" * 64,
        "data_contract_digest": "sha256:" + "b" * 64,
        "source_policy_digest": "sha256:" + "c" * 64,
        "external_sources_expected_enabled": [],
        "sbom_refs": ["oci://ghcr.io/example/sbom@sha256:" + "7" * 64],
        "signature_refs": ["oci://ghcr.io/example/sig@sha256:" + "8" * 64],
        "created_at": "2026-08-24T12:00:00+00:00",
        "created_by_workflow": "github://example/actions/runtime-release.yml/run-1",
        "data_snapshot": {
            "id": "snap-test-001",
            "uri": "gs://odayplus-snapshots/masked/snap-test-001.tar.gz",
            "object_generation": 123,
            "content_sha256": "sha256:" + "d" * 64,
            "data_contract_digest": "sha256:" + "b" * 64,
            "masked": True,
        },
        "rollback_release": {
            "release_id": "odp-prev-001",
            "candidate_sha": "0" * 40,
            "manifest_digest": "sha256:" + "e" * 64,
            "components": {
                "api": {"image": "ghcr.io/example/api@sha256:" + "2" * 64},
                "web": {"image": "ghcr.io/example/web@sha256:" + "3" * 64},
            },
            "data_snapshot": {
                "id": "snap-prev-001",
                "uri": "gs://odayplus-snapshots/masked/snap-prev-001.tar.gz",
                "object_generation": 122,
                "content_sha256": "sha256:" + "f" * 64,
                "data_contract_digest": "sha256:" + "b" * 64,
                "masked": True,
            },
        },
    }
    manifest["manifest_digest"] = compute_manifest_digest(manifest)
    return manifest


def build_registry(
    *,
    candidate_sha: str = SHA,
    manifest_digest: str | None = None,
    stage: str = "candidate-built",
    environment: str = "dev",
    admission_target: str = "dev",
) -> dict:
    return {
        "schema_version": "2.0.0",
        "release": {
            "candidate_sha": candidate_sha,
            "candidate_ref": "origin/dev",
            "manifest_ref": "docs/evidence/gates/RELEASE_MANIFEST.json",
            "manifest_digest": manifest_digest or build_manifest(candidate_sha)["manifest_digest"],
            "stage": stage,
            "environment": environment,
            "admission_target": admission_target,
            "decision": "go",
        },
        "gates": [
            {
                "id": f"gate-{index}",
                "status": "passed",
                "release_sha": candidate_sha,
                "stage": stage,
                "environment": environment,
                "admission_target": admission_target,
                "receipts": [
                    {
                        "receipt_id": f"receipt-{index}",
                        "release_sha": candidate_sha,
                        "result": "pass",
                    }
                ],
            }
            for index in range(7)
        ],
    }


@pytest.fixture
def release(tmp_path: Path) -> dict:
    """A fully valid dev release: keys, registry, manifest, and an issued lease."""

    private_pem, public_pem = generate_keypair()
    private_key = load_pem_private_key(private_pem, password=None)

    public_key_path = tmp_path / "lease.pub"
    public_key_path.write_bytes(public_pem)

    manifest = build_manifest()
    manifest_path = tmp_path / "RELEASE_MANIFEST.json"
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")

    registry = build_registry(manifest_digest=manifest["manifest_digest"])
    registry_path = tmp_path / "RELEASE_GATE_REGISTRY.json"
    registry_path.write_text(json.dumps(registry), encoding="utf-8")

    state_dir = tmp_path / "release-leases"
    store = LeaseStateStore(state_dir)

    lease = build_lease(
        task_id=TASK_ID,
        release_id=RELEASE_ID,
        candidate_sha=SHA,
        manifest_digest=manifest["manifest_digest"],
        target_environment="dev",
        allowed_action="deploy",
        private_key=private_key,
    )
    store.record_issued(lease)
    lease_path = tmp_path / "lease.json"
    lease_path.write_text(json.dumps(lease), encoding="utf-8")

    return {
        "tmp_path": tmp_path,
        "private_key": private_key,
        "public_key_path": public_key_path,
        "manifest": manifest,
        "manifest_path": manifest_path,
        "registry": registry,
        "registry_path": registry_path,
        "state_dir": state_dir,
        "store": store,
        "lease": lease,
        "lease_path": lease_path,
        "receipt_path": tmp_path / "receipt.json",
    }


def run_admission(release: dict, **overrides) -> tuple[int, dict]:
    argv = [
        "--sha",
        overrides.get("sha", SHA),
        "--environment",
        overrides.get("environment", "dev"),
        "--task-id",
        overrides.get("task_id", TASK_ID),
        "--lease-file",
        str(overrides.get("lease_file", release["lease_path"])),
        "--lease-state-dir",
        str(overrides.get("state_dir", release["state_dir"])),
        "--public-key-file",
        str(release["public_key_path"]),
        "--registry",
        str(overrides.get("registry_path", release["registry_path"])),
        "--manifest",
        str(overrides.get("manifest_path", release["manifest_path"])),
        "--receipt",
        str(release["receipt_path"]),
    ]
    if "action" in overrides:
        argv += ["--action", overrides["action"]]
    if "manifest_digest" in overrides:
        argv += ["--manifest-digest", overrides["manifest_digest"]]
    if overrides.get("require_manifest_digest"):
        argv.append("--require-manifest-digest")
    for name, image in (overrides.get("component_images") or {}).items():
        argv += ["--component-image", f"{name}={image}"]
    code = main(argv)
    receipt = json.loads(release["receipt_path"].read_text(encoding="utf-8"))
    return code, receipt


MANIFEST_API_IMAGE = "ghcr.io/example/api@sha256:" + "1" * 64


def rewrite(path: Path, mutate) -> None:
    payload = json.loads(path.read_text(encoding="utf-8"))
    mutate(payload)
    path.write_text(json.dumps(payload), encoding="utf-8")


# --------------------------------------------------------------------------
# End-to-end admission through the CLI
# --------------------------------------------------------------------------


def test_a_valid_lease_and_go_registry_admits_and_consumes(release) -> None:
    code, receipt = run_admission(release)
    assert code == 0
    assert receipt["admitted"] is True
    assert receipt["consumed_at"] is not None
    assert release["store"].get(release["lease"]["lease_id"])["state"] == STATE_CONSUMED


def _native_staging_snapshot_bytes(release_id: str = RELEASE_ID) -> bytes:
    from product_ops.deployment.staging_lifecycle import derive_release_tenant_id

    tenant = derive_release_tenant_id(release_id)
    return (
        f"COPY core.tenants (tenant_id) FROM stdin;\n{tenant}\n\\.\n"
        "COPY core.stores (tenant_id) FROM stdin;\n" + f"{tenant}\n" * 10 + "\\.\n"
        "COPY odp_runtime.durable_documents (doc_id) FROM stdin;\nnative-document\n\\.\n"
    ).encode()


def _forecast_staging_snapshot_bytes(*, include_device_roster: bool = True) -> bytes:
    from product_ops.deployment.staging_lifecycle import derive_release_tenant_id
    from product_ops.deployment.staging_snapshot import _FORECAST_COPY_COLUMNS

    tenant = derive_release_tenant_id(RELEASE_ID).encode()
    old_header = b"COPY core.stores (tenant_id) FROM stdin;\n"
    fields = (b"tenant_id, store_id, source_store_id, store_status, opened_on, closed_on, "
              b"effective_from, effective_to, is_current, updated_at")
    # This fixture tests the transport grammar and lease. The PostgreSQL
    # exercise separately checks typed rows, native relations and Forecast.
    old = old_header + (tenant + b"\n") * 10
    row = tenant + b"\tlocal-value" * 9 + b"\n"
    extended = _native_staging_snapshot_bytes().replace(
        old, b"COPY core.stores (" + fields + b") FROM stdin;\n" + row * 10,
    )
    for table, column_names in _FORECAST_COPY_COLUMNS.items():
        columns = column_names.split()
        extended += b"COPY " + table.encode() + b" (" + b", ".join(columns) + b") FROM stdin;\n"
        if table not in {"data_plane.tombstones", "data_plane.quarantined_records"}:
            kinds = (b"orders", b"place", b"device") if table == "data_plane.ingestion_runs" else (b"orders",)
            for kind in kinds:
                if kind == b"device" and not include_device_roster:
                    continue
                values = {
                    b"tenant_id": tenant, b"source_kind": kind, b"source_database": b"fongniao_prod",
                    b"reference_snapshot_ids": b"{" + tenant + b"}" if kind != b"orders" else b"\\N",
                }
                extended += b"\t".join(values.get(column, b"local-value") for column in columns) + b"\n"
        extended += b"\\.\n"
    return extended


@pytest.mark.parametrize(("case", "expected_error", "storage_read"), [
    ("missing-full-forecast", "Full Staging snapshot requires the complete Forecast projection", True),
    ("matching-core-ops", None, True),
    ("matching-forecast", None, True),
    ("forecast-in-core-ops", "require the Full release profile", True),
    ("forecast-missing-veto", "complete tenant, store, and native business data", True),
    ("forecast-missing-device", "requires place and device roster evidence", True),
    ("forecast-other-database", "contains a different source database", True),
    ("changed", "SHA-256 does not match", True),
    ("unavailable", "generation is unavailable", True),
    ("ambiguous-uri", "unambiguous GCS object URI", False),
    ("unsupported-format", "native data-only SQL object", False),
    ("invalid-sql", "outside the data-only contract", True),
    ("wrong-tenant", "outside the bound release tenant", True),
    ("residency", "outside the approved residency scope", False),
    ("invalid-signature", "signature does not verify", False),
    ("expired-before-read", "lease expired", False),
    ("expired-during-read", "lease expired", True),
])
def test_staging_checks_snapshot_bytes_before_consuming(release, monkeypatch, case, expected_error, storage_read) -> None:
    from google.cloud import storage

    if case in {"missing-full-forecast", "matching-core-ops", "wrong-tenant"}:
        raw = _native_staging_snapshot_bytes("odp-other-release" if case == "wrong-tenant" else RELEASE_ID)
    else:
        raw = _forecast_staging_snapshot_bytes(include_device_roster=case != "forecast-missing-device")
    if case == "invalid-sql":
        raw += b"CREATE TABLE invalid_statement (id int);\n"
    elif case == "forecast-missing-veto":
        raw = raw.split(b"COPY data_plane.tombstones", 1)[0]
    elif case == "forecast-other-database":
        raw = raw.replace(b"fongniao_prod", b"unbound_source")
    manifest = release["manifest"]
    expected_profile = "full"
    if case in {"matching-core-ops", "forecast-in-core-ops"}:
        expected_profile = "core-ops"
        manifest["release_profile"] = build_release_profile(expected_profile, target_environment="staging")
    snapshot = manifest["data_snapshot"]
    snapshot["uri"] = "gs://odayplus-snapshots/masked/snap-test-001.sql"
    snapshot["content_sha256"] = "sha256:" + sha256(raw).hexdigest()
    if case == "ambiguous-uri":
        snapshot["uri"] += "#456"
    elif case == "unsupported-format":
        snapshot["uri"] = "gs://odayplus-snapshots/masked/snap-test-001.tar.gz"
    elif case == "residency":
        snapshot["uri"] = "gs://no-snapshot-approval/fixture.sql"
    manifest["manifest_digest"] = compute_manifest_digest(manifest)
    release["manifest_path"].write_text(json.dumps(manifest), encoding="utf-8")
    registry = build_registry(
        manifest_digest=manifest["manifest_digest"], stage="dev-verified", environment="dev", admission_target="staging",
    )
    release["registry_path"].write_text(json.dumps(registry), encoding="utf-8")
    lease = build_lease(
        task_id=TASK_ID, release_id=RELEASE_ID, candidate_sha=SHA,
        manifest_digest=manifest["manifest_digest"], target_environment="staging",
        allowed_action="deploy", private_key=release["private_key"],
    )
    release["store"].record_issued(lease)
    if case == "invalid-signature":
        lease["signature"]["value"] = "00" * 64
    release["lease_path"].write_text(json.dumps(lease), encoding="utf-8")
    client = Mock()
    reader = client.bucket.return_value.blob.return_value.open
    reader.return_value = BytesIO(raw if case != "changed" else raw + b"-- changed bytes\n")
    if case == "unavailable":
        reader.side_effect = OSError("raw provider error must not go to any release receipt")
    if case in ("expired-before-read", "expired-during-read"):
        clock = iter((0, 3600) if case == "expired-before-read" else (0, 0, 3600))
        monkeypatch.setattr("delivery_toolchain.release.release_lease.monotonic", lambda: next(clock))
    factory = Mock(return_value=client)
    monkeypatch.setattr(storage, "Client", factory)
    monkeypatch.setenv("ODP_RESIDENCY_APPROVED_BUCKETS_TW_ONLY", "odayplus-snapshots")

    code, receipt = run_admission(
        release, environment="staging", manifest_digest=manifest["manifest_digest"], require_manifest_digest=True,
    )

    if storage_read:
        client.bucket.assert_called_once_with("odayplus-snapshots")
        client.bucket.return_value.blob.assert_called_once_with("masked/snap-test-001.sql", generation=123)
        reader.assert_called_once_with("rb", raw_download=True, if_generation_match=123)
    else:
        factory.assert_not_called()
    state = release["store"].get(lease["lease_id"])["state"]
    if expected_error is None:
        assert code == 0 and receipt["admitted"]
        assert state == STATE_CONSUMED
        assert receipt["release_profile"] == expected_profile
        assert receipt["snapshot_source_readback"]["content_sha256"] == snapshot["content_sha256"]
    else:
        assert code == 1 and not receipt["admitted"]
        assert state == STATE_ISSUED
        assert any(expected_error in error for error in receipt["errors"]), receipt
        assert "snapshot_source_readback" not in receipt
        assert "raw provider error" not in str(receipt)


def test_the_same_lease_cannot_deploy_twice(release) -> None:
    assert run_admission(release)[0] == 0
    code, receipt = run_admission(release)
    assert code == 1
    assert receipt["admitted"] is False
    assert any("already used, or revoked" in error for error in receipt["errors"])


def test_an_invented_lease_is_refused(release) -> None:
    """The exact attack the shape-only check could not stop."""

    forged = dict(release["lease"])
    forged["lease_id"] = "lease-" + "9" * 32
    forged["signature"] = {
        "algorithm": "ed25519",
        "key_id": release["lease"]["signature"]["key_id"],
        "value": "00" * 64,
    }
    forged_path = release["tmp_path"] / "forged.json"
    forged_path.write_text(json.dumps(forged), encoding="utf-8")

    code, receipt = run_admission(release, lease_file=forged_path)
    assert code == 1
    assert any("signature does not verify" in error for error in receipt["errors"])


def test_a_lease_signed_by_a_different_key_is_refused(release) -> None:
    other_private_pem, _ = generate_keypair()
    other_key = load_pem_private_key(other_private_pem, password=None)
    lease = dict(release["lease"])
    lease["signature"] = sign_lease(lease, private_key=other_key)
    path = release["tmp_path"] / "other-key.json"
    path.write_text(json.dumps(lease), encoding="utf-8")

    code, receipt = run_admission(release, lease_file=path)
    assert code == 1
    assert any("not issued by the configured verification key" in e for e in receipt["errors"])


def test_a_dev_lease_cannot_deploy_staging(release) -> None:
    def promote_to_staging(payload: dict) -> None:
        staged = {"stage": "dev-verified", "admission_target": "staging"}
        payload["release"].update(staged)
        for gate in payload["gates"]:
            gate.update(staged)

    rewrite(release["registry_path"], promote_to_staging)
    code, receipt = run_admission(release, environment="staging")
    assert code == 1
    assert any("lease.target_environment" in error for error in receipt["errors"])
    assert release["store"].get(release["lease"]["lease_id"])["state"] == STATE_ISSUED


def test_a_dev_lease_carrying_a_signed_lineage_recovery_is_refused_unspent(release) -> None:
    """Only staging and production read production's lineage (#1783).

    Even a binding the Supervisor key did sign is refused on a dev lease, and
    the refusal happens before the single-use lease is consumed.
    """

    lease = build_lease(
        task_id=TASK_ID,
        release_id=RELEASE_ID,
        candidate_sha=SHA,
        manifest_digest=release["manifest"]["manifest_digest"],
        target_environment="dev",
        allowed_action="deploy",
        private_key=release["private_key"],
    )
    lease["lineage_recovery"] = {
        "incident": LINEAGE_RECOVERY_INCIDENT,
        "superseded_lease_id": "lease-" + "c" * 32,
        "superseded_manifest_digest": "sha256:" + "d" * 64,
        "superseded_run_id": "46250084828",
        "database_target_digest": "e" * 64,
        "approval_id": "issuecomment-7296676564",
    }
    lease["signature"] = sign_lease(lease, private_key=release["private_key"])
    release["store"].record_issued(lease)
    path = release["tmp_path"] / "dev-recovery.json"
    path.write_text(json.dumps(lease), encoding="utf-8")

    code, receipt = run_admission(release, lease_file=path)
    assert code == 1
    assert any(
        "lease.lineage_recovery is accepted only on" in error for error in receipt["errors"]
    ), receipt["errors"]
    assert receipt["database_target_digest"] is None
    assert release["store"].get(lease["lease_id"])["state"] == STATE_ISSUED


def test_a_lease_for_another_task_is_refused(release) -> None:
    code, receipt = run_admission(release, task_id="SOME-OTHER-TASK-001")
    assert code == 1
    assert any("lease.task_id" in error for error in receipt["errors"])


def test_a_lease_for_another_action_is_refused(release) -> None:
    code, receipt = run_admission(release, action="destroy")
    assert code == 1
    assert any("lease.allowed_action" in error for error in receipt["errors"])


def test_an_expired_lease_is_refused(release) -> None:
    stale = build_lease(
        task_id=TASK_ID,
        release_id=RELEASE_ID,
        candidate_sha=SHA,
        manifest_digest=release["manifest"]["manifest_digest"],
        target_environment="dev",
        allowed_action="deploy",
        private_key=release["private_key"],
        ttl_seconds=60,
        issued_at=datetime.now(UTC) - timedelta(hours=2),
    )
    release["store"].record_issued(stale)
    path = release["tmp_path"] / "stale.json"
    path.write_text(json.dumps(stale), encoding="utf-8")

    code, receipt = run_admission(release, lease_file=path)
    assert code == 1
    assert any("lease expired at" in error for error in receipt["errors"])


def test_a_revoked_lease_is_refused(release) -> None:
    release["store"].revoke(release["lease"], reason="candidate withdrawn")
    code, receipt = run_admission(release)
    assert code == 1
    assert any("'revoked'" in error for error in receipt["errors"])


def test_a_no_go_registry_does_not_consume_the_lease(release) -> None:
    rewrite(release["registry_path"], lambda payload: payload["release"].update({"decision": "no-go"}))
    code, receipt = run_admission(release)
    assert code == 1
    assert any("expected 'go'" in error for error in receipt["errors"])
    assert release["store"].get(release["lease"]["lease_id"])["state"] == STATE_ISSUED


def test_a_manifest_that_disagrees_with_the_registry_blocks_admission(release) -> None:
    rewrite(
        release["registry_path"],
        lambda payload: payload["release"].update({"manifest_digest": "sha256:" + "f" * 64}),
    )
    code, receipt = run_admission(release)
    assert code == 1
    assert any("manifest_digest" in error for error in receipt["errors"])


def test_a_runner_local_state_directory_is_refused(release) -> None:
    """Consuming a lease against a directory the Supervisor cannot see is not consuming it."""

    code, receipt = run_admission(release, state_dir=release["tmp_path"] / "not-created")
    assert code == 1
    assert any("refusing to create a throwaway store" in error for error in receipt["errors"])
    assert not (release["tmp_path"] / "not-created").exists()


def test_a_missing_lease_file_fails_closed(release) -> None:
    code, receipt = run_admission(release, lease_file=release["tmp_path"] / "absent.json")
    assert code == 1
    assert receipt["admitted"] is False
    assert any("lease file does not exist" in error for error in receipt["errors"])


def test_the_receipt_is_written_even_when_admission_is_blocked(release) -> None:
    rewrite(release["registry_path"], lambda payload: payload["release"].update({"decision": "no-go"}))
    code, receipt = run_admission(release)
    assert code == 1
    assert release["receipt_path"].exists()
    assert receipt["verifier"].endswith("check_runtime_admission.py")
    assert release["lease"]["nonce"] not in json.dumps(receipt)
    assert release["lease"]["signature"]["value"] not in json.dumps(receipt)


# --------------------------------------------------------------------------
# Staged gate registry admission
# --------------------------------------------------------------------------


def kwargs(**overrides) -> dict:
    base = {"release_sha": SHA, "environment": "dev"}
    base.update(overrides)
    return base


def test_a_staged_go_registry_admits_its_own_target() -> None:
    assert registry_admission_errors(build_registry(), **kwargs()) == []


def test_staging_is_admitted_by_the_dev_verified_boundary() -> None:
    registry = build_registry(
        stage="dev-verified", environment="dev", admission_target="staging"
    )
    assert registry_admission_errors(registry, **kwargs(environment="staging")) == []


def test_a_dev_stage_registry_does_not_admit_staging() -> None:
    errors = registry_admission_errors(build_registry(), **kwargs(environment="staging"))
    assert any("registry admits 'dev', not 'staging'" in error for error in errors)


def test_a_stage_that_contradicts_its_admission_target_is_blocked() -> None:
    registry = build_registry(stage="candidate-built", admission_target="staging")
    errors = registry_admission_errors(registry, **kwargs(environment="staging"))
    assert any("does not match stage 'candidate-built'" in error for error in errors)


def test_a_legacy_v1_registry_has_no_admission_boundary() -> None:
    registry = build_registry()
    registry["schema_version"] = "1.0.0"
    errors = registry_admission_errors(registry, **kwargs())
    assert any("has no admission boundary" in error for error in errors)


def test_no_go_is_blocked_even_when_all_receipts_exist() -> None:
    registry = build_registry()
    registry["release"]["decision"] = "no-go"
    errors = registry_admission_errors(registry, **kwargs())
    assert any("expected 'go'" in error for error in errors)


def test_production_is_admitted_when_staging_verified() -> None:
    registry = build_registry(
        stage="staging-verified", environment="staging", admission_target="production"
    )
    for gate in registry["gates"]:
        gate["stage"] = "staging-verified"
        gate["environment"] = "staging"
        gate["admission_target"] = "production"
    errors = registry_admission_errors(registry, **kwargs(environment="production"))
    assert errors == []


def test_invalid_environment_is_rejected() -> None:
    registry = build_registry()
    errors = registry_admission_errors(registry, **kwargs(environment="sandbox"))
    assert "environment must be one of ['dev', 'staging', 'production']" in errors


def test_gate_count_must_equal_seven() -> None:
    registry = build_registry()
    registry["gates"].pop()
    errors = registry_admission_errors(registry, **kwargs())
    assert "registry must contain exactly seven gates" in errors


def test_a_gate_at_this_boundary_must_be_cleared() -> None:
    registry = build_registry()
    registry["gates"][1]["status"] = "failed"
    errors = registry_admission_errors(registry, **kwargs())
    assert any("gate-1 status is 'failed'" in error for error in errors)


def test_a_gate_at_another_boundary_does_not_block_this_one() -> None:
    """The break in the Gate 0-6 circularity: staging evidence is not a dev prerequisite."""

    registry = build_registry()
    registry["gates"][6].update(
        {
            "status": "not-started",
            "stage": "staging-verified",
            "environment": "staging",
            "admission_target": "production",
            "receipts": [],
        }
    )
    assert registry_admission_errors(registry, **kwargs()) == []


def test_a_registry_with_no_gate_for_this_environment_admits_nothing() -> None:
    registry = build_registry()
    for gate in registry["gates"]:
        gate["admission_target"] = "production"
    errors = registry_admission_errors(registry, **kwargs())
    assert any("the registry admits nothing for this environment" in error for error in errors)


def test_a_stale_receipt_is_not_evidence() -> None:
    registry = build_registry()
    registry["gates"][0]["receipts"][0]["release_sha"] = "f" * 40
    errors = registry_admission_errors(registry, **kwargs())
    assert any("no passing receipt bound to candidate_sha" in error for error in errors)


def test_a_failing_receipt_does_not_clear_a_gate() -> None:
    registry = build_registry()
    registry["gates"][0]["receipts"][0]["result"] = "fail"
    errors = registry_admission_errors(registry, **kwargs())
    assert any("no passing receipt bound to candidate_sha" in error for error in errors)


def test_missing_receipt_is_blocked() -> None:
    registry = build_registry()
    registry["gates"][0]["receipts"] = []
    errors = registry_admission_errors(registry, **kwargs())
    assert "gate-0 has no release receipt" in errors


def test_a_not_applicable_gate_needs_no_receipt() -> None:
    registry = build_registry()
    registry["gates"][0].update({"status": "not-applicable", "receipts": []})
    assert registry_admission_errors(registry, **kwargs()) == []


def test_gate_release_sha_mismatch_is_blocked() -> None:
    registry = build_registry()
    registry["gates"][0]["release_sha"] = "f" * 40
    errors = registry_admission_errors(registry, **kwargs())
    assert "gate-0 release_sha does not match candidate_sha" in errors


def test_sha_mismatch_is_blocked() -> None:
    errors = registry_admission_errors(build_registry(), **kwargs(release_sha="f" * 40))
    assert any("candidate_sha" in error for error in errors)


def test_invalid_environment_is_blocked() -> None:
    errors = registry_admission_errors(build_registry(), **kwargs(environment="wherever"))
    assert "environment must be one of ['dev', 'staging', 'production']" in errors


# --------------------------------------------------------------------------
# Real-git ancestry: evidence-only descendants stay admissible
# --------------------------------------------------------------------------


def make_repo(tmp_path: Path):
    repo = tmp_path / "repo"
    repo.mkdir()

    def run_git(*args: str) -> str:
        res = subprocess.run(
            ["git", *args], cwd=repo, capture_output=True, text=True, check=True
        )
        return res.stdout.strip()

    run_git("init")
    run_git("config", "user.email", "test@example.com")
    run_git("config", "user.name", "Test")
    return repo, run_git


def test_candidate_ancestry_real_git_evidence_only_is_admitted(tmp_path: Path) -> None:
    repo, run_git = make_repo(tmp_path)
    (repo / "docs" / "evidence").mkdir(parents=True)
    (repo / "docs" / "evidence" / "gate.md").write_text("initial evidence\n")
    run_git("add", ".")
    run_git("commit", "-m", "candidate commit")
    candidate_sha = run_git("rev-parse", "HEAD")

    (repo / "docs" / "evidence" / "gate2.md").write_text("extra evidence\n")
    run_git("add", ".")
    run_git("commit", "-m", "evidence commit")
    release_sha = run_git("rev-parse", "HEAD")

    registry = build_registry(candidate_sha=candidate_sha)
    assert registry_admission_errors(
        registry, release_sha=release_sha, environment="dev", root=repo
    ) == []


def test_candidate_ancestry_real_git_non_evidence_change_blocked(tmp_path: Path) -> None:
    repo, run_git = make_repo(tmp_path)
    (repo / "main.py").write_text("print('v1')\n")
    run_git("add", ".")
    run_git("commit", "-m", "candidate commit")
    candidate_sha = run_git("rev-parse", "HEAD")

    (repo / "main.py").write_text("print('v2')\n")
    run_git("add", ".")
    run_git("commit", "-m", "product commit")
    release_sha = run_git("rev-parse", "HEAD")

    registry = build_registry(candidate_sha=candidate_sha)
    errors = registry_admission_errors(
        registry, release_sha=release_sha, environment="dev", root=repo
    )
    assert any("intervening commits touch non-evidence paths" in error for error in errors)
    assert any("main.py" in error for error in errors)


def test_candidate_ancestry_real_git_not_an_ancestor_blocked(tmp_path: Path) -> None:
    repo, run_git = make_repo(tmp_path)
    (repo / "a.txt").write_text("a\n")
    run_git("add", ".")
    run_git("commit", "-m", "commit a")
    sha_a = run_git("rev-parse", "HEAD")

    run_git("checkout", "--orphan", "branch-b")
    run_git("rm", "-rf", ".")
    (repo / "b.txt").write_text("b\n")
    run_git("add", ".")
    run_git("commit", "-m", "commit b")
    sha_b = run_git("rev-parse", "HEAD")

    registry = build_registry(candidate_sha=sha_a)
    errors = registry_admission_errors(
        registry, release_sha=sha_b, environment="dev", root=repo
    )
    assert any("not an ancestor of expected SHA" in error for error in errors)


# --------------------------------------------------------------------------
# ODP-RELEASE-BUILD-PHASE-BOOTSTRAP-001: the lease admits an artifact, not a
# digest the caller chose.
#
# The deploy phase receives its image references as workflow inputs, so a lease
# that only proves "this release may deploy to dev" would admit whatever image
# the dispatcher typed. Binding the handoff back to `manifest.components` is
# what makes build-once an enforced property.
# --------------------------------------------------------------------------


def test_the_manifests_own_image_is_admitted(release) -> None:
    code, receipt = run_admission(
        release, component_images={"api": MANIFEST_API_IMAGE}
    )
    assert code == 0
    assert receipt["admitted"] is True
    assert receipt["component_images"] == {"api": MANIFEST_API_IMAGE}


def test_a_substituted_digest_is_refused_and_the_lease_survives(release) -> None:
    """A lease spent on the wrong artifact would be worse than no lease."""

    other = "ghcr.io/example/api@sha256:" + "9" * 64
    code, receipt = run_admission(release, component_images={"api": other})
    assert code == 1
    assert receipt["admitted"] is False
    assert any("did not build" in error for error in receipt["errors"])
    assert release["store"].get(release["lease"]["lease_id"])["state"] == STATE_ISSUED


def test_a_component_the_release_never_built_is_refused(release) -> None:
    code, receipt = run_admission(
        release,
        component_images={"api": MANIFEST_API_IMAGE, "web": "ghcr.io/example/web@sha256:" + "2" * 64},
    )
    assert code == 1
    assert any("manifest has no component 'web'" in error for error in receipt["errors"])


def test_a_mutable_tag_is_never_an_admitted_artifact(release) -> None:
    code, receipt = run_admission(release, component_images={"api": "ghcr.io/example/api:latest"})
    assert code == 1
    assert any("immutable @sha256 reference" in error for error in receipt["errors"])


def test_a_component_binding_cannot_be_checked_against_an_unreadable_manifest(
    release, tmp_path
) -> None:
    """A manifest that failed to load must refuse the binding, not skip it."""

    broken = tmp_path / "broken-manifest.json"
    broken.write_text("{not json", encoding="utf-8")
    code, receipt = run_admission(
        release,
        manifest_path=broken,
        component_images={"api": MANIFEST_API_IMAGE},
    )
    assert code == 1
    assert receipt["admitted"] is False


# --------------------------------------------------------------------------
# ODP-SOURCES-OFF-RELEASE-ADMISSION-REMEDIATION-001: the manifest that gets
# verified must be the one the build produced.
#
# Admission's `--manifest` defaults to `docs/evidence/gates/RELEASE_MANIFEST.json`
# -- the file committed at the release SHA. The deploy phase is a separate
# dispatch from the build, so that default is never the manifest this release
# built: a fresh sources-off attestation, or new component digests, could not be
# what admission checked without committing a new manifest onto an already-immutable
# release SHA. The deploy phase now transports the build run's manifest artifact
# and names the digest the lease was issued against; these hold that the named
# digest is what actually decides, in both directions.
# --------------------------------------------------------------------------


def test_the_transported_manifest_is_admitted_when_it_hashes_to_the_named_digest(
    release,
) -> None:
    code, receipt = run_admission(
        release,
        manifest_digest=release["manifest"]["manifest_digest"],
        require_manifest_digest=True,
        component_images={"api": MANIFEST_API_IMAGE},
    )
    assert code == 0
    assert receipt["admitted"] is True
    assert receipt["manifest_transport"]["expected_manifest_digest"] == (
        release["manifest"]["manifest_digest"]
    )
    assert receipt["manifest_transport"]["digest_binding_required"] is True


def test_a_manifest_that_is_not_the_one_the_lease_names_is_refused(
    release, tmp_path
) -> None:
    """A different build's manifest is self-consistent too -- that is the point.

    Substituting another run's artifact passes every structural check the
    manifest can make about itself. Only the digest the lease was issued against
    can tell the two apart, so a mismatch has to refuse and leave the lease
    unspent.
    """

    other = build_manifest()
    other["release_id"] = "rel-some-other-build"
    other["manifest_digest"] = compute_manifest_digest(other)
    assert other["manifest_digest"] != release["manifest"]["manifest_digest"]
    other_path = tmp_path / "other-RELEASE_MANIFEST.json"
    other_path.write_text(json.dumps(other), encoding="utf-8")

    code, receipt = run_admission(
        release,
        manifest_path=other_path,
        manifest_digest=release["manifest"]["manifest_digest"],
        require_manifest_digest=True,
        component_images={"api": MANIFEST_API_IMAGE},
    )
    assert code == 1
    assert receipt["admitted"] is False
    assert any("manifest_digest does not match" in error for error in receipt["errors"])
    assert release["store"].get(release["lease"]["lease_id"])["state"] == STATE_ISSUED


def test_a_tampered_manifest_cannot_be_re_signed_into_the_named_digest(
    release,
) -> None:
    """Editing the transported bytes changes the digest, so it stops matching."""

    rewrite(
        release["manifest_path"],
        lambda payload: payload.__setitem__("release_status", "blocked"),
    )
    code, receipt = run_admission(
        release,
        manifest_digest=release["manifest"]["manifest_digest"],
        require_manifest_digest=True,
        component_images={"api": MANIFEST_API_IMAGE},
    )
    assert code == 1
    assert receipt["admitted"] is False
    assert release["store"].get(release["lease"]["lease_id"])["state"] == STATE_ISSUED


def test_admission_refuses_to_run_without_the_digest_it_must_bind_to(release) -> None:
    """`--require-manifest-digest` is what stops a silent fallback.

    Without it, omitting the digest would let admission accept whatever manifest
    the path resolved to -- which is exactly the committed-file fallback this
    task exists to remove.
    """

    code, receipt = run_admission(
        release,
        require_manifest_digest=True,
        component_images={"api": MANIFEST_API_IMAGE},
    )
    assert code == 1
    assert receipt["admitted"] is False
    assert any("--manifest-digest is required" in error for error in receipt["errors"])
    assert release["store"].get(release["lease"]["lease_id"])["state"] == STATE_ISSUED


@pytest.mark.parametrize(
    "digest",
    ["1" * 64, "sha256:" + "1" * 63, "sha256:" + "A" * 64, "sha256:not-hex"],
)
def test_a_malformed_expected_digest_is_refused_before_lease_state_is_touched(
    release, digest: str
) -> None:
    code, receipt = run_admission(
        release,
        manifest_digest=digest,
        require_manifest_digest=True,
        component_images={"api": MANIFEST_API_IMAGE},
    )
    assert code == 1
    assert receipt["admitted"] is False
    assert any("--manifest-digest must be a sha256" in error for error in receipt["errors"])
    assert release["store"].get(release["lease"]["lease_id"])["state"] == STATE_ISSUED


def test_the_receipt_names_which_manifest_file_admission_actually_read(
    release,
) -> None:
    """An audit cannot tell transport from fallback unless the receipt says."""

    code, receipt = run_admission(
        release,
        manifest_digest=release["manifest"]["manifest_digest"],
        require_manifest_digest=True,
        component_images={"api": MANIFEST_API_IMAGE},
    )
    assert code == 0
    assert receipt["manifest_transport"]["manifest_path"] == str(
        release["manifest_path"]
    )


def _evidence_chain(tmp_path: Path) -> tuple[Path, str, str, str]:
    """Create C -> E1 -> E2 where both E1 and E2 are evidence-only descendants of C."""
    repo, run_git = make_repo(tmp_path)
    (repo / "src").mkdir()
    (repo / "src" / "app.py").write_text("print('candidate')\n", encoding="utf-8")
    run_git("add", ".")
    run_git("commit", "-m", "candidate")
    candidate = run_git("rev-parse", "HEAD")

    (repo / "docs" / "evidence" / "gates").mkdir(parents=True)
    (repo / "docs" / "evidence" / "gates" / "e1.md").write_text("evidence 1\n", encoding="utf-8")
    run_git("add", ".")
    run_git("commit", "-m", "evidence 1")
    e1 = run_git("rev-parse", "HEAD")

    (repo / "docs" / "evidence" / "gates" / "e2.md").write_text("evidence 2\n", encoding="utf-8")
    run_git("add", ".")
    run_git("commit", "-m", "evidence 2")
    e2 = run_git("rev-parse", "HEAD")
    return repo, candidate, e1, e2


def _make_bound_release(tmp_path: Path, candidate: str, event_sha: str, **lease_extra) -> dict:
    from cryptography.hazmat.primitives.serialization import load_pem_public_key

    private_pem, public_pem = generate_keypair()
    private_key = load_pem_private_key(private_pem, password=None)
    public_key = load_pem_public_key(public_pem)
    public_key_path = tmp_path / "lease.pub"
    public_key_path.write_bytes(public_pem)

    manifest = build_manifest(candidate_sha=candidate)
    manifest_path = tmp_path / "RELEASE_MANIFEST.json"
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")

    registry = build_registry(candidate_sha=candidate, manifest_digest=manifest["manifest_digest"])
    registry_path = tmp_path / "RELEASE_GATE_REGISTRY.json"
    registry_path.write_text(json.dumps(registry), encoding="utf-8")

    state_dir = tmp_path / "leases"
    store = LeaseStateStore(state_dir)
    lease = build_lease(
        task_id=TASK_ID,
        release_id=RELEASE_ID,
        candidate_sha=candidate,
        manifest_digest=manifest["manifest_digest"],
        target_environment="dev",
        allowed_action="deploy",
        private_key=private_key,
        **lease_extra,
    )
    store.record_issued(lease)
    lease_path = tmp_path / "lease.json"
    lease_path.write_text(json.dumps(lease), encoding="utf-8")
    return {
        "private_key": private_key,
        "public_key": public_key,
        "public_key_path": public_key_path,
        "manifest": manifest,
        "manifest_path": manifest_path,
        "registry": registry,
        "registry_path": registry_path,
        "state_dir": state_dir,
        "store": store,
        "lease": lease,
        "lease_path": lease_path,
        "receipt_path": tmp_path / "receipt.json",
    }


def test_ref_moving_to_compatible_descendant_after_signing_is_refused_unspent(tmp_path: Path) -> None:
    """Finding #1: E2 is also an evidence-only descendant of C, but lease binds E1."""
    from delivery_toolchain.release.check_runtime_admission import admit_release

    repo, candidate, e1, e2 = _evidence_chain(tmp_path)
    bound = _make_bound_release(
        tmp_path,
        candidate,
        e1,
        github_repository="example/odayplus",
        dispatch_ref="release/dev",
        dispatch_ref_sha=e1,
    )

    # Both E1 and E2 pass ancestry against C.
    assert registry_admission_errors(bound["registry"], release_sha=e2, environment="dev", root=repo) == []

    # Admitting E2 must fail closed with zero consumption.
    admitted, errors, receipt = admit_release(
        bound["registry"],
        bound["lease"],
        release_sha=e2,
        environment="dev",
        task_id=TASK_ID,
        public_key=bound["public_key"],
        state_store=bound["store"],
        manifest=bound["manifest"],
        manifest_digest=bound["manifest"]["manifest_digest"],
        consumed_by="run-moved",
        dispatch_repository="example/odayplus",
        dispatch_ref="release/dev",
        require_dispatch_binding=True,
        root=repo,
    )
    assert not admitted
    assert any("lease.dispatch_ref_sha" in e for e in errors), errors
    assert bound["store"].get(bound["lease"]["lease_id"])["state"] == STATE_ISSUED
    assert receipt["admitted"] is False

    # Wrong repository or wrong ref must also refuse without consuming.
    for repo_arg, ref_arg, expected in [
        ("attacker/other", "release/dev", "lease.github_repository"),
        ("example/odayplus", "release/other", "lease.dispatch_ref"),
    ]:
        bad_admitted, bad_errors, _ = admit_release(
            bound["registry"],
            bound["lease"],
            release_sha=e1,
            environment="dev",
            task_id=TASK_ID,
            public_key=bound["public_key"],
            state_store=bound["store"],
            manifest=bound["manifest"],
            manifest_digest=bound["manifest"]["manifest_digest"],
            consumed_by="run-wrong-source",
            dispatch_repository=repo_arg,
            dispatch_ref=ref_arg,
            require_dispatch_binding=True,
            root=repo,
        )
        assert not bad_admitted
        assert any(expected in e for e in bad_errors), bad_errors
        assert bound["store"].get(bound["lease"]["lease_id"])["state"] == STATE_ISSUED

    # Exact E1 + matching repo/ref succeeds and consumes exactly once; replay fails.
    ok, ok_errors, ok_receipt = admit_release(
        bound["registry"],
        bound["lease"],
        release_sha=e1,
        environment="dev",
        task_id=TASK_ID,
        public_key=bound["public_key"],
        state_store=bound["store"],
        manifest=bound["manifest"],
        manifest_digest=bound["manifest"]["manifest_digest"],
        consumed_by="run-exact",
        dispatch_repository="example/odayplus",
        dispatch_ref="release/dev",
        require_dispatch_binding=True,
        root=repo,
    )
    assert ok and ok_errors == [] and ok_receipt["consumed_at"] is not None
    assert bound["store"].get(bound["lease"]["lease_id"])["state"] == STATE_CONSUMED

    replay, replay_errors, _ = admit_release(
        bound["registry"],
        bound["lease"],
        release_sha=e1,
        environment="dev",
        task_id=TASK_ID,
        public_key=bound["public_key"],
        state_store=bound["store"],
        manifest=bound["manifest"],
        manifest_digest=bound["manifest"]["manifest_digest"],
        consumed_by="run-replay",
        dispatch_repository="example/odayplus",
        dispatch_ref="release/dev",
        require_dispatch_binding=True,
        root=repo,
    )
    assert not replay
    assert any("already used, or revoked" in e for e in replay_errors)


def test_require_dispatch_binding_refuses_legacy_unbound_lease_and_missing_cli_args(tmp_path: Path) -> None:
    repo, candidate, e1, _ = _evidence_chain(tmp_path)
    legacy = _make_bound_release(tmp_path, candidate, e1)

    # CLI refuses missing --dispatch-repository / --dispatch-ref before touching store.
    rc = main([
        "--sha", e1,
        "--environment", "dev",
        "--task-id", TASK_ID,
        "--lease-file", str(legacy["lease_path"]),
        "--lease-state-dir", str(legacy["state_dir"]),
        "--public-key-file", str(legacy["public_key_path"]),
        "--registry", str(legacy["registry_path"]),
        "--manifest", str(legacy["manifest_path"]),
        "--manifest-digest", legacy["manifest"]["manifest_digest"],
        "--require-manifest-digest",
        "--require-dispatch-binding",
        "--receipt", str(legacy["receipt_path"]),
    ])
    assert rc == 1
    receipt = json.loads(legacy["receipt_path"].read_text(encoding="utf-8"))
    assert receipt["dispatch_binding"]["dispatch_binding_required"] is True
    assert any("--dispatch-repository is required" in e for e in receipt["errors"])
    assert any("--dispatch-ref is required" in e for e in receipt["errors"])
    assert legacy["store"].get(legacy["lease"]["lease_id"])["state"] == STATE_ISSUED

    # Even with CLI args supplied, a lease without signed dispatch fields is refused.
    rc2 = main([
        "--sha", e1,
        "--environment", "dev",
        "--task-id", TASK_ID,
        "--lease-file", str(legacy["lease_path"]),
        "--lease-state-dir", str(legacy["state_dir"]),
        "--public-key-file", str(legacy["public_key_path"]),
        "--registry", str(legacy["registry_path"]),
        "--manifest", str(legacy["manifest_path"]),
        "--manifest-digest", legacy["manifest"]["manifest_digest"],
        "--require-manifest-digest",
        "--dispatch-repository", "example/odayplus",
        "--dispatch-ref", "release/dev",
        "--require-dispatch-binding",
        "--receipt", str(legacy["receipt_path"]),
    ])
    assert rc2 == 1
    receipt2 = json.loads(legacy["receipt_path"].read_text(encoding="utf-8"))
    assert any("lease.dispatch_ref_sha" in e for e in receipt2["errors"])
    assert legacy["store"].get(legacy["lease"]["lease_id"])["state"] == STATE_ISSUED


@pytest.mark.parametrize("dropped_field", ["github_repository", "dispatch_ref", "dispatch_ref_sha"])
def test_partial_dispatch_binding_lease_is_refused_unspent_even_without_require_flag(
    tmp_path: Path, dropped_field: str,
) -> None:
    from delivery_toolchain.release.check_runtime_admission import admit_release
    from delivery_toolchain.release.release_lease import sign_lease

    repo, candidate, e1, _ = _evidence_chain(tmp_path)
    bound = _make_bound_release(
        tmp_path,
        candidate,
        e1,
        github_repository="example/odayplus",
        dispatch_ref="release/dev",
        dispatch_ref_sha=e1,
    )
    partial = dict(bound["lease"])
    partial.pop(dropped_field)
    partial["signature"] = sign_lease(partial, private_key=bound["private_key"])
    # Replace stored record with the partial lease to isolate admission binding check.
    record_path = bound["store"]._path(partial["lease_id"])
    stored = json.loads(record_path.read_text(encoding="utf-8"))
    stored["lease"] = partial
    record_path.write_text(json.dumps(stored), encoding="utf-8")

    admitted, errors, _ = admit_release(
        bound["registry"],
        partial,
        release_sha=e1,
        environment="dev",
        task_id=TASK_ID,
        public_key=bound["public_key"],
        state_store=bound["store"],
        manifest=bound["manifest"],
        manifest_digest=bound["manifest"]["manifest_digest"],
        consumed_by="run-partial",
        root=repo,
    )
    assert not admitted
    assert any(dropped_field in e for e in errors), errors
    assert bound["store"].get(partial["lease_id"])["state"] == STATE_ISSUED


def test_registry_admission_and_admit_release_ignore_git_replace_graft(
    tmp_path: Path,
) -> None:
    """Local git replace grafts cannot hide non-evidence changes between candidate and release SHA."""
    from delivery_toolchain.release.check_runtime_admission import admit_release

    repo, run_git = make_repo(tmp_path)
    (repo / "src").mkdir()
    (repo / "src" / "app.py").write_text("print('candidate')\n", encoding="utf-8")
    run_git("add", ".")
    run_git("commit", "-m", "candidate")
    candidate = run_git("rev-parse", "HEAD")

    (repo / "src" / "app.py").write_text("print('smuggled')\n", encoding="utf-8")
    (repo / "docs" / "evidence" / "gates").mkdir(parents=True, exist_ok=True)
    (repo / "docs" / "evidence" / "gates" / "e1.md").write_text("evidence\n", encoding="utf-8")
    run_git("add", ".")
    run_git("commit", "-m", "non-evidence drift")
    drift_sha = run_git("rev-parse", "HEAD")

    # Replace drift_sha with a clean evidence-only commit via git replace.
    run_git("checkout", "--detach", candidate)
    (repo / "docs" / "evidence" / "gates").mkdir(parents=True, exist_ok=True)
    (repo / "docs" / "evidence" / "gates" / "e1.md").write_text("evidence\n", encoding="utf-8")
    run_git("add", ".")
    run_git("commit", "-m", "forged clean evidence")
    clean_sha = run_git("rev-parse", "HEAD")
    run_git("replace", drift_sha, clean_sha)

    try:
        bound = _make_bound_release(
            tmp_path,
            candidate,
            drift_sha,
            github_repository="example/odayplus",
            dispatch_ref="release/dev",
            dispatch_ref_sha=drift_sha,
        )
        reg_errors = registry_admission_errors(
            bound["registry"],
            release_sha=drift_sha,
            environment="dev",
            expected_manifest_digest=bound["manifest"]["manifest_digest"],
            root=repo,
        )
        assert any("non-evidence paths" in e and "src/app.py" in e for e in reg_errors), reg_errors

        admitted, errors, _ = admit_release(
            bound["registry"],
            bound["lease"],
            release_sha=drift_sha,
            environment="dev",
            task_id=TASK_ID,
            public_key=bound["public_key"],
            state_store=bound["store"],
            manifest=bound["manifest"],
            manifest_digest=bound["manifest"]["manifest_digest"],
            consumed_by="run-replace",
            dispatch_repository="example/odayplus",
            dispatch_ref="release/dev",
            require_dispatch_binding=True,
            root=repo,
        )
        assert not admitted
        assert any("non-evidence paths" in e and "src/app.py" in e for e in errors), errors
        assert bound["store"].get(bound["lease"]["lease_id"])["state"] == STATE_ISSUED
    finally:
        run_git("replace", "-d", drift_sha)


@pytest.mark.parametrize(
    "bad_uri",
    [
        "gs://bucket",
        "gs://bucket/",
        "gs://bucket///",
        "gs://bucket?env=staging",
        "gs://bucket/?env=staging",
        "gs://bucket/#frag",
        "GS://bucket/leases",
    ],
)
def test_prefixless_or_invalid_gcs_active_and_lineage_uris_rejected_with_zero_consumption(
    tmp_path: Path, bad_uri: str,
) -> None:
    """Hosted active and lineage URIs require a normalized non-empty GCS prefix."""
    from delivery_toolchain.release.check_runtime_admission import admit_release

    repo, candidate, e1, _ = _evidence_chain(tmp_path)
    bound = _make_bound_release(
        tmp_path,
        candidate,
        e1,
        github_repository="example/odayplus",
        dispatch_ref="release/dev",
        dispatch_ref_sha=e1,
    )

    # 1. CLI rejects bad active --lease-state-dir before opening any store.
    rc_active = main([
        "--sha", e1,
        "--environment", "staging",
        "--task-id", TASK_ID,
        "--lease-file", str(bound["lease_path"]),
        "--lease-state-dir", bad_uri,
        "--public-key-file", str(bound["public_key_path"]),
        "--registry", str(bound["registry_path"]),
        "--manifest", str(bound["manifest_path"]),
        "--manifest-digest", bound["manifest"]["manifest_digest"],
        "--require-manifest-digest",
        "--dispatch-repository", "example/odayplus",
        "--dispatch-ref", "release/dev",
        "--require-dispatch-binding",
        "--receipt", str(bound["receipt_path"]),
    ])
    assert rc_active == 1
    assert bound["store"].get(bound["lease"]["lease_id"])["state"] == STATE_ISSUED

    # 2. CLI rejects bad --lineage-state-uri before opening any store or consuming.
    rc_lineage = main([
        "--sha", e1,
        "--environment", "staging",
        "--task-id", TASK_ID,
        "--lease-file", str(bound["lease_path"]),
        "--lease-state-dir", str(bound["state_dir"]),
        "--lineage-state-uri", bad_uri,
        "--public-key-file", str(bound["public_key_path"]),
        "--registry", str(bound["registry_path"]),
        "--manifest", str(bound["manifest_path"]),
        "--manifest-digest", bound["manifest"]["manifest_digest"],
        "--require-manifest-digest",
        "--dispatch-repository", "example/odayplus",
        "--dispatch-ref", "release/dev",
        "--require-dispatch-binding",
        "--receipt", str(bound["receipt_path"]),
    ])
    assert rc_lineage == 1
    receipt = json.loads(bound["receipt_path"].read_text(encoding="utf-8"))
    assert any("--lineage-state-uri" in e for e in receipt["errors"]), receipt["errors"]
    assert bound["store"].get(bound["lease"]["lease_id"])["state"] == STATE_ISSUED

    # 3. Direct admit_release API also refuses a prefixless active store URI with zero consumption.
    class _FakePrefixlessStore:
        directory = bad_uri

        def get(self, lease_id: str):
            return bound["store"].get(lease_id)

        def consume(self, *args, **kwargs):
            pytest.fail("prefixless GCS store must never consume")

    admitted, errors, _ = admit_release(
        bound["registry"],
        bound["lease"],
        release_sha=e1,
        environment="dev",
        task_id=TASK_ID,
        public_key=bound["public_key"],
        state_store=_FakePrefixlessStore(),
        manifest=bound["manifest"],
        manifest_digest=bound["manifest"]["manifest_digest"],
        consumed_by="run-prefixless",
        dispatch_repository="example/odayplus",
        dispatch_ref="release/dev",
        require_dispatch_binding=True,
        root=repo,
    )
    assert not admitted
    assert any("--lease-state-dir" in e for e in errors), errors
    assert bound["store"].get(bound["lease"]["lease_id"])["state"] == STATE_ISSUED


@pytest.mark.parametrize("release_kind", ["ordinary", "initial"])
@pytest.mark.parametrize("lineage_relation", ["same", "distinct"])
def test_v23_single_value_rollback_allows_ordinary_staging_and_refuses_initial_release(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, release_kind: str, lineage_relation: str,
) -> None:
    """Workflow shape check passes single-value rollback aliases; admission distinguishes ordinary vs initial."""
    import shutil

    import yaml

    from delivery_toolchain.release import check_runtime_admission as cra
    from delivery_toolchain.release import probe_release_target_absence as probe
    from delivery_toolchain.release import release_manifest as rm

    repo_root = Path(__file__).resolve().parents[2]
    workflow = yaml.safe_load((repo_root / ".github/workflows/deploy-dev.yml").read_text(encoding="utf-8"))
    step = next(
        s for s in workflow["jobs"]["admission"]["steps"]
        if isinstance(s, dict) and s.get("name") == "Validate shared lease store configuration"
    )
    active_uri = "gs://bkt/shared"
    lineage_alias = "gs://bkt//shared///?env=prod#frag" if lineage_relation == "same" else "gs://bkt/production"
    uv_bin = shutil.which("uv") or str(Path.home() / ".local" / "bin" / "uv")
    shape_proc = subprocess.run(
        ["bash", "-c", step["run"]],
        cwd=repo_root,
        env={
            "PATH": f"{Path(uv_bin).parent}:/usr/bin:/bin",
            "HOME": str(Path.home()),
            "RELEASE_ENVIRONMENT": "staging",
            "RELEASE_LEASE_STATE_URI": active_uri,
            "PRODUCTION_LEASE_STATE_URI": lineage_alias,
        },
        capture_output=True,
        text=True,
        check=False,
    )
    assert shape_proc.returncode == 0, shape_proc.stdout + shape_proc.stderr

    repo, candidate, e1, _ = _evidence_chain(tmp_path)
    private_pem, public_pem = generate_keypair()
    private_key = load_pem_private_key(private_pem, password=None)
    public_key_path = tmp_path / "lease.pub"
    public_key_path.write_bytes(public_pem)

    manifest = build_manifest(candidate_sha=candidate)
    from google.cloud import storage
    raw_sql = _forecast_staging_snapshot_bytes()
    manifest["data_snapshot"]["uri"] = "gs://odayplus-snapshots/masked/snap-test-001.sql"
    manifest["data_snapshot"]["content_sha256"] = "sha256:" + sha256(raw_sql).hexdigest()
    gcs_client = Mock()
    gcs_client.bucket.return_value.blob.return_value.open.return_value = BytesIO(raw_sql)
    monkeypatch.setattr(storage, "Client", Mock(return_value=gcs_client))
    monkeypatch.setenv("ODP_RESIDENCY_APPROVED_BUCKETS_TW_ONLY", "odayplus-snapshots")
    if release_kind == "initial":
        manifest.pop("rollback_release", None)
        names = rm.staging_release_target_names(manifest["release_id"])
        readback = {
            "kind": rm.INITIAL_RELEASE_READBACK_KIND,
            "target_environment": "staging",
            "project": "unit-test-staging",
            "region": "asia-east1",
            "probe_command": rm.INITIAL_RELEASE_PROBE_COMMAND,
            "targets": [
                {
                    "component": component, "resource_kind": kind,
                    "resource_name": names[component], "exists": False, "serving_traffic": False,
                }
                for component, kind in sorted(rm.INITIAL_RELEASE_TARGET_INVENTORY)
            ],
        }
        manifest["initial_release_recovery"] = rm.build_initial_release_recovery(
            candidate_sha=candidate, components=manifest["components"],
            target_environment="staging", absence_readback=readback,
        )
        # Replace only the external target read; the production probe builds
        # and validates the complete digest-bound admission receipt below.
        monkeypatch.setattr(probe, "probe_target_absence", lambda **_kw: readback)
    manifest["manifest_digest"] = compute_manifest_digest(manifest)
    assert rm.validate_manifest(manifest, root=repo) == []
    manifest_path = tmp_path / "RELEASE_MANIFEST.json"
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")

    registry = build_registry(
        candidate_sha=candidate,
        manifest_digest=manifest["manifest_digest"],
        stage="dev-verified",
        environment="dev",
        admission_target="staging",
    )
    registry_path = tmp_path / "RELEASE_GATE_REGISTRY.json"
    registry_path.write_text(json.dumps(registry), encoding="utf-8")

    backing_dir = tmp_path / "shared-leases"
    backing_store = LeaseStateStore(backing_dir)
    lease = build_lease(
        task_id=TASK_ID,
        release_id=RELEASE_ID,
        candidate_sha=candidate,
        manifest_digest=manifest["manifest_digest"],
        target_environment="staging",
        allowed_action="deploy",
        private_key=private_key,
        github_repository="example/odayplus",
        dispatch_ref="release/staging",
        dispatch_ref_sha=e1,
    )
    backing_store.record_issued(lease)
    lease_path = tmp_path / "lease.json"
    lease_path.write_text(json.dumps(lease), encoding="utf-8")

    production_store = LeaseStateStore(tmp_path / "production-leases")
    consumed = []
    lineage_reads = []

    class _AliasedStore:
        def __init__(self, uri: str, *, require_existing: bool = True) -> None:
            self.directory = uri
            self.backing = production_store if uri == "gs://bkt/production" else backing_store

        def get(self, lease_id: str):
            return self.backing.get(lease_id)

        def consume(self, presented, **kwargs):
            consumed.append(self.directory)
            return self.backing.consume(presented, **kwargs)

        def list_keyed_records(self):
            assert release_kind == "initial" and lineage_relation == "distinct"
            assert self.backing is production_store
            lineage_reads.append(self.directory)
            return self.backing.list_keyed_records()

    receipt_path = tmp_path / "receipt.json"
    initial_receipt_path = tmp_path / "initial-receipt.json"
    if release_kind == "initial":
        initial_receipt = probe.verify_manifest_recovery(
            manifest, environment="staging", project="unit-test-staging",
            region="asia-east1", targets={}, staging_release_id=manifest["release_id"],
        )
        assert rm.initial_release_verification_errors(
            initial_receipt, manifest=manifest, environment="staging", now=datetime.now(UTC),
        ) == []
        initial_receipt_path.write_text(json.dumps(initial_receipt), encoding="utf-8")
    monkeypatch.setattr(cra, "LeaseStateStore", _AliasedStore)
    orig_admit_release = cra.admit_release
    monkeypatch.setattr(
        cra,
        "admit_release",
        lambda *args, **kwargs: orig_admit_release(*args, **{**kwargs, "root": repo}),
    )
    monkeypatch.chdir(repo)

    argv = [
        "--sha", e1,
        "--environment", "staging",
        "--task-id", TASK_ID,
        "--lease-file", str(lease_path),
        "--lease-state-dir", active_uri,
        "--lineage-state-uri", lineage_alias,
        "--public-key-file", str(public_key_path),
        "--registry", str(registry_path),
        "--manifest", str(manifest_path),
        "--manifest-digest", manifest["manifest_digest"],
        "--require-manifest-digest",
        "--dispatch-repository", "example/odayplus",
        "--dispatch-ref", "release/staging",
        "--require-dispatch-binding",
        "--receipt", str(receipt_path),
    ]
    if release_kind == "initial":
        argv.extend(["--initial-release-receipt", str(initial_receipt_path)])

    rc = main(argv)
    receipt = json.loads(receipt_path.read_text(encoding="utf-8"))
    if release_kind == "ordinary" or lineage_relation == "distinct":
        assert rc == 0, receipt
        assert receipt["admitted"] is True and receipt["errors"] == []
        assert consumed == [active_uri]
        assert backing_store.get(lease["lease_id"])["state"] == STATE_CONSUMED
    else:
        assert rc == 1, receipt
        assert receipt["admitted"] is False
        assert len(receipt["errors"]) == 1, receipt["errors"]
        assert "--lineage-state-uri names the staging lease store itself" in receipt["errors"][0]
        assert consumed == []
        assert backing_store.get(lease["lease_id"])["state"] == STATE_ISSUED
    assert lineage_reads == ([lineage_alias] if release_kind == "initial" and lineage_relation == "distinct" else [])
    assert production_store.list_records() == []
