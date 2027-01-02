"""Focused contract tests for the Supervisor Runtime Release lease bridge."""

from __future__ import annotations

import base64
import copy
import json
import subprocess
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
import release_lease as issuer_cli
import release_lease_integration as bridge
import supervisor
from common import validate_config

from delivery_toolchain.release import release_lease as native_lease
from delivery_toolchain.release.release_lease import (
    MAX_TTL_SECONDS,
    NOT_BEFORE_SKEW_SECONDS,
    LeaseStateError,
    LeaseStateStore,
    build_lease,
    generate_keypair,
    load_private_key,
    sign_lease,
)
from delivery_toolchain.release.release_manifest import compute_manifest_digest

NOW = datetime(2026, 9, 4, 12, 0, 0, tzinfo=UTC)
CANDIDATE_SHA = "e" * 40
TASK_ID = "ODP-RELEASE-DEPLOY-001"
DEPENDENCY_ID = "ODP-RELEASE-MANIFEST-GATES-001"
RUN_ID = "33003734045"
_REAL_ENSURE_COMMIT_PRESENT = bridge._ensure_commit_present
_REAL_READ_COMMIT_BLOB = bridge._read_commit_blob


def _manifest() -> dict:
    manifest = {
        "schema_version": 1,
        "release_id": "odp-20260904-001",
        "candidate_sha": CANDIDATE_SHA,
        "components": {
            component: {
                "image": f"ghcr.io/example/{component}@sha256:" + digest * 64,
            }
            for component, digest in {
                "api": "1",
                "web": "2",
                "worker": "3",
                "scheduler": "4",
            }.items()
        },
        "migration_digest": "sha256:" + "a" * 64,
        "data_contract_digest": "sha256:" + "b" * 64,
        "source_policy_digest": "sha256:" + "c" * 64,
        "external_sources_expected_enabled": [],
        "sbom_refs": ["oci://ghcr.io/example/sbom@sha256:" + "7" * 64],
        "signature_refs": ["oci://ghcr.io/example/sig@sha256:" + "8" * 64],
        "created_at": "2026-09-04T11:00:00+00:00",
        "created_by_workflow": "github://example/actions/runtime-release.yml/run-33003734045",
    }
    manifest["manifest_digest"] = compute_manifest_digest(manifest)
    return manifest


def _registry(manifest: dict) -> dict:
    cand_sha = manifest.get("candidate_sha") or CANDIDATE_SHA
    return {
        "schema_version": "2.0.0",
        "release": {
            "candidate_sha": cand_sha,
            "manifest_digest": manifest["manifest_digest"],
            "stage": "candidate-built",
            "environment": "dev",
            "admission_target": "dev",
            "decision": "go",
        },
        "candidate_rebind": {
            "to_candidate_sha": cand_sha,
            "to_manifest_digest": manifest["manifest_digest"],
            "build_run": {
                "run_id": int(RUN_ID),
                "event": "workflow_dispatch",
                "phase": "build",
                "conclusion": "success",
            },
        },
        "gates": [
            {
                "id": f"gate-{index}",
                "status": "passed",
                "release_sha": cand_sha,
                "stage": "candidate-built",
                "environment": "dev",
                "admission_target": "dev",
                "receipts": [
                    {
                        "receipt_id": f"receipt-{index}",
                        "release_sha": cand_sha,
                        "result": "pass",
                    }
                ],
            }
            for index in range(7)
        ],
    }


def _request(manifest: dict, *, nonce: str = "one-time-human-approval") -> dict:
    return {
        "kind": "runtime_release_deploy",
        "status": "approved",
        "task_id": TASK_ID,
        "approved_by": "Human/Ops",
        "approval_id": "approval-20260904-001",
        "nonce": nonce,
        "candidate_sha": CANDIDATE_SHA,
        "manifest_digest": manifest["manifest_digest"],
        "target_environment": "dev",
        "action": "deploy",
        "manifest_run_id": RUN_ID,
        "approved_at": "2026-09-04T11:59:00+00:00",
        "expires_at": "2026-09-04T12:05:00+00:00",
    }


def _status(request: dict) -> dict:
    return {
        "tasks": [
            {"id": DEPENDENCY_ID, "status": "done"},
            {
                "id": TASK_ID,
                "task_class": "runtime_release",
                "status": "in_progress",
                "depends_on": [DEPENDENCY_ID],
                bridge.REQUEST_FIELD: request,
            },
        ],
        "blockers": [],
    }


@pytest.fixture
def harness(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> dict:
    manifest = _manifest()
    registry = _registry(manifest)
    request = _request(manifest)
    status = _status(request)
    evidence = tmp_path / "docs/evidence/gates"
    evidence.mkdir(parents=True)
    (evidence / "RELEASE_MANIFEST.json").write_text(json.dumps(manifest), encoding="utf-8")
    (evidence / "RELEASE_GATE_REGISTRY.json").write_text(json.dumps(registry), encoding="utf-8")
    status_path = tmp_path / "ai-status.json"
    status_path.write_text(json.dumps(status), encoding="utf-8")
    activity_path = tmp_path / "ai-activity-log.jsonl"
    state_dir = tmp_path / "durable-state"
    state_dir.mkdir()
    store = LeaseStateStore(state_dir, require_existing=True)
    key_path = tmp_path / "test-only-private-key.pem"
    private_pem, public_pem = generate_keypair()
    key_path.write_bytes(private_pem)
    private_key = load_private_key(key_path=key_path)
    key_path.unlink()
    config = {
        "paths": {
            "status_file": str(status_path),
            "activity_log": str(activity_path),
        },
        "release_lease_issuer": {
            "enabled": True,
            # Deliberately not the production project: the reference is public
            # config and the validator must permit an authorised replacement.
            "secret_reference": "projects/999999999999/secrets/test-release-lease-key",
            "state_uri": "gs://unit-test-existing-bucket/release-leases",
            "github_repository": "example/odayplus",
            "workflow": ".github/workflows/deploy-dev.yml",
            "ttl_seconds": 300,
        },
    }

    def commit(_: dict, candidate: dict) -> bool:
        status_path.write_text(json.dumps(candidate), encoding="utf-8")
        return True

    monkeypatch.setattr(
        bridge,
        "LeaseStateStore",
        lambda uri, *, require_existing: store,
    )
    # Synthetic reconciliation fixtures mutate harness["root"] evidence files
    # with placeholder SHAs; real-commit tests restore the production readers.
    monkeypatch.setattr(
        bridge,
        "_ensure_commit_present",
        lambda root, repo, sha: isinstance(sha, str) and bridge.SHA_PATTERN.fullmatch(sha) is not None,
    )
    monkeypatch.setattr(
        bridge,
        "_read_commit_blob",
        lambda root, repo, sha, rel_path: (
            (root / rel_path).read_bytes()
            if isinstance(sha, str)
            and bridge.SHA_PATTERN.fullmatch(sha) is not None
            and (root / rel_path).is_file()
            else None
        ),
    )
    # One simulated clock: the native store stamps CAS transitions with its own
    # "now", which must agree with the time the bridge is run at.
    store_clock = [NOW]
    monkeypatch.setattr(native_lease, "_utc_now", lambda: store_clock[0])
    _write_canonical_config(config)
    _pin_board_root(monkeypatch, tmp_path)
    return {
        "store_clock": store_clock,
        "root": tmp_path,
        "manifest": manifest,
        "registry": registry,
        "request": request,
        "status_path": status_path,
        "activity_path": activity_path,
        "store": store,
        "private_key": private_key,
        "private_pem": private_pem,
        "public_pem": public_pem,
        "config": config,
        "commit": commit,
    }


def _pin_board_root(monkeypatch: pytest.MonkeyPatch, board_root: Path) -> None:
    """Pin trusted canonical root env vars to an isolated test board."""
    monkeypatch.setenv("PANTHEON_STATUS_ROOT", str(board_root.resolve()))
    for env_name in ("ORCH_STATUS_ROOT", "ORCH_CONFIG_PATH", "PANTHEON_CONFIG_PATH"):
        monkeypatch.delenv(env_name, raising=False)


def _write_canonical_config(config: dict) -> Path:
    """Persist *config* as the board root's canonical .orchestrator/config.json."""
    board_root = Path(config["paths"]["status_file"]).resolve().parent
    config_path = board_root / ".orchestrator" / "config.json"
    config_path.parent.mkdir(parents=True, exist_ok=True)
    config_path.write_text(json.dumps(config), encoding="utf-8")
    return config_path


def _read_status(harness: dict) -> dict:
    return json.loads(harness["status_path"].read_text(encoding="utf-8"))


def _set_task_status(harness: dict, task_id: str, status: str) -> None:
    current = _read_status(harness)
    for task in current["tasks"]:
        if task["id"] == task_id:
            task["status"] = status
            harness["status_path"].write_text(json.dumps(current), encoding="utf-8")
            return
    raise AssertionError(f"missing task {task_id}")


def _withdraw(harness: dict) -> None:
    """Record the Human/Ops withdrawal, the refusal that retires this approval's own lease."""
    current = _read_status(harness)
    current["tasks"][1][bridge.REQUEST_FIELD]["status"] = "withdrawn"
    harness["status_path"].write_text(json.dumps(current), encoding="utf-8")


def _run(harness: dict, dispatch, *, loader=None, public_loader=None, ref_resolver=None, now=NOW, clock=None, sync_config: bool = True) -> bool:
    harness["store_clock"][0] = now
    if sync_config:
        _write_canonical_config(harness["config"])
    return bridge.process_release_lease_issuance(
        harness["config"],
        commit_status=harness["commit"],
        private_key_loader=loader or (lambda _: harness["private_key"]),
        public_key_loader=public_loader or (lambda *_: harness["private_key"].public_key()),
        dispatch=dispatch,
        ref_resolver=ref_resolver
        or (lambda root, ref, *, repository=None: harness["request"]["candidate_sha"]),
        now=now,
        clock=clock,
    )


@pytest.fixture
def default_entry(harness: dict, monkeypatch: pytest.MonkeyPatch) -> dict:
    """Exercise Supervisor's defaults; replace only external I/O with test material."""
    monkeypatch.setenv("ODP_RELEASE_LEASE_PUBLIC_KEY", harness["public_pem"].decode())
    calls: list[str] = []
    dispatched: list[dict] = []

    def external_run(command, **kwargs):
        if command[:5] == ["gcloud", "secrets", "versions", "access", "latest"]:
            calls.append("secret")
            return subprocess.CompletedProcess(command, 0, stdout=harness["private_pem"])
        if command[:2] == ["git", "ls-remote"]:
            return subprocess.CompletedProcess(command, 0, stdout=f"{CANDIDATE_SHA}\trefs/heads/dev\n")
        if command[:4] == ["gh", "api", "--method", "POST"]:
            payload = json.loads(kwargs["input"])
            lease = json.loads(base64.b64decode(payload["inputs"]["release_lease"]))
            record = _read_status(harness)["tasks"][1][bridge.ISSUANCE_FIELD]
            assert record["state"] == "dispatch_unknown"
            assert record["dispatch"] == "not_confirmed"
            assert record["receipt"]["lease_id"] == lease["lease_id"]
            assert harness["store"].get(lease["lease_id"])["state"] == "issued"
            calls.append("dispatch")
            dispatched.append(lease)
            return subprocess.CompletedProcess(command, 0)
        pytest.fail(f"unexpected external command: {command[0]}")

    monkeypatch.setattr(bridge.subprocess, "run", external_run)

    def run(*, now=NOW, commit=None, clock=None, sync_config: bool = True):
        harness["store_clock"][0] = now
        if sync_config:
            _write_canonical_config(harness["config"])
        return bridge.process_release_lease_issuance(
            harness["config"], commit_status=commit or harness["commit"], now=now, clock=clock
        )

    def interrupt_receipt(config, status):
        if status["tasks"][1].get(bridge.ISSUANCE_FIELD, {}).get("state") == "issued":
            return False
        return harness["commit"](config, status)

    return {
        "run": run, "calls": calls, "dispatched": dispatched,
        "interrupt_receipt": interrupt_receipt,
    }


def _damage_current_lease(harness: dict, lease: dict, condition: str) -> None:
    """Put this approval's own durable lease into one refused shape."""
    if condition == "duplicate":
        duplicate = dict(lease, lease_id="lease-" + "a" * 32)
        duplicate["signature"] = sign_lease(duplicate, private_key=harness["private_key"])
        harness["store"].record_issued(duplicate)
        return
    record = harness["store"].get(lease["lease_id"])
    if condition == "bad_signature":
        record["lease"]["signature"]["value"] = "00" * 64
    elif condition == "non_hex_signature_value":
        record["lease"]["signature"]["value"] = "test-only-not-hex-zzz"
    elif condition == "non_string_signature_value":
        record["lease"]["signature"]["value"] = 12345
    elif condition == "non_object_signature":
        record["lease"]["signature"] = "test-only-raw-sig-block"
    elif condition == "missing_signature":
        record["lease"].pop("signature")
    elif condition == "unencodable_field":
        record["lease"]["release_id"] = _UNENCODABLE
    elif condition == "reversed_window":
        record["lease"].update({"issued_at": NOW.isoformat(), "expires_at": NOW.isoformat()})
        record["lease"]["signature"] = sign_lease(record["lease"], private_key=harness["private_key"])
    elif condition == "not_before_exceeded":
        record["lease"].update({
            "issued_at": (NOW + timedelta(seconds=NOT_BEFORE_SKEW_SECONDS, microseconds=1)).isoformat(),
            "expires_at": (NOW + timedelta(minutes=5)).isoformat(),
        })
        record["lease"]["signature"] = sign_lease(record["lease"], private_key=harness["private_key"])
    elif condition == "max_ttl_exceeded":
        record["lease"].update({
            "issued_at": NOW.isoformat(),
            "expires_at": (NOW + timedelta(seconds=MAX_TTL_SECONDS, microseconds=1)).isoformat(),
        })
        record["lease"]["signature"] = sign_lease(record["lease"], private_key=harness["private_key"])
    elif condition == "release_id_mismatch":
        record["lease"]["release_id"] = "rel-test-only-wrong-manifest"
        record["lease"]["signature"] = sign_lease(record["lease"], private_key=harness["private_key"])
    elif condition == "release_id_mismatch_bad_signature":
        record["lease"]["release_id"] = "rel-test-only-wrong-manifest"
    else:
        record["lease"].update(_SIGNED_BAD_WINDOWS[condition])
        record["lease"]["signature"] = sign_lease(record["lease"], private_key=harness["private_key"])
    # Native writers copy the window into the record, so a coherent one repeats it.
    record.update({k: record["lease"][k] for k in ("issued_at", "expires_at")})
    harness["store"]._path(lease["lease_id"]).write_text(json.dumps(record), encoding="utf-8")


def _record_other_task_lease(harness: dict, *, issued_at: datetime = NOW) -> tuple[dict, dict]:
    """Persist an unrelated task's valid durable lease that must never be touched."""
    lease = build_lease(
        task_id="OTHER-TASK-999",
        release_id=str(harness["manifest"]["release_id"]),
        candidate_sha=CANDIDATE_SHA,
        manifest_digest=harness["manifest"]["manifest_digest"],
        target_environment="dev",
        allowed_action="deploy",
        private_key=harness["private_key"],
        ttl_seconds=300,
        issued_at=issued_at,
        request_fingerprint="sha256:" + "c" * 64,
        approval_id="other-task-approval",
        approval_nonce_digest="sha256:" + "b" * 64,
    )
    record = harness["store"].record_issued(lease)
    return lease, copy.deepcopy(record)


def _sync_prior_issuance_receipt(
    harness: dict, prior_lease: dict, *, prior_record: dict | None = None
) -> dict:
    """Update the simulated prior issuance receipt after intentionally re-signing its window."""
    status = _read_status(harness)
    task = status["tasks"][1]
    updated_receipt = bridge._receipt(
        prior_lease,
        errors=[],
        issued_at=bridge._parse_aware_timestamp(prior_lease.get("issued_at")) or NOW,
    )
    if prior_record is not None:
        bridge._retain_owned_receipts(updated_receipt, [prior_record])
    updated_entry: dict | None = None
    issuance = task.get(bridge.ISSUANCE_FIELD)
    if isinstance(issuance, dict) and (issuance.get("receipt") or {}).get("lease_id") == prior_lease["lease_id"]:
        issuance["receipt"] = copy.deepcopy(updated_receipt)
        updated_entry = copy.deepcopy(issuance)
    for entry in task.get(bridge.ISSUANCE_HISTORY_FIELD) or []:
        if isinstance(entry, dict) and (entry.get("receipt") or {}).get("lease_id") == prior_lease["lease_id"]:
            entry["receipt"] = copy.deepcopy(updated_receipt)
            updated_entry = copy.deepcopy(entry)
    harness["status_path"].write_text(json.dumps(status), encoding="utf-8")
    assert updated_entry is not None
    return updated_entry


def _mutate_historical_record(harness: dict, old_lease: dict, condition: str) -> dict | None:
    """Apply a historical-record damage or boundary mutation to *old_lease*."""
    if condition == "missing_record":
        harness["store"]._path(old_lease["lease_id"]).unlink()
        return None
    if condition in {"consumed_intact", "consumed_missing_key", "consumed_wrong_key"}:
        return harness["store"].consume(old_lease, consumed_by="test-runner")
    if condition in {"revoked_intact", "revoked_missing_key", "revoked_wrong_key"}:
        return harness["store"].revoke(old_lease, reason="test-revoke")
    if condition == "consumed_missing_lease":
        prior = harness["store"].consume(old_lease, consumed_by="test-runner")
        prior.pop("lease", None)
    elif condition.startswith("consumed_") and condition != "consumed_only_state_flipped":
        prior = harness["store"].consume(old_lease, consumed_by="test-runner")
        if condition == "consumed_bad_signature":
            prior["lease"]["signature"]["value"] = "00" * 64
        elif condition == "consumed_non_hex_signature":
            prior["lease"]["signature"]["value"] = "test-only-not-hex-zzz"
        elif condition == "consumed_non_object_signature":
            prior["lease"]["signature"] = "test-only-raw-sig-block"
        elif condition == "consumed_resigned_nonce_mismatch":
            prior["lease"]["nonce"] = "1" * 32
            prior["lease"]["signature"] = sign_lease(prior["lease"], private_key=harness["private_key"])
        elif condition == "consumed_null_at":
            prior["consumed_at"] = None
        elif condition == "consumed_missing_at":
            prior.pop("consumed_at", None)
        elif condition == "consumed_naive_at":
            prior["consumed_at"] = NOW.replace(tzinfo=None).isoformat()
        elif condition == "consumed_invalid_at":
            prior["consumed_at"] = "test-only-invalid-consumed-at"
        elif condition == "consumed_overflow_at":
            prior["consumed_at"] = "9999-12-31T23:59:59-14:00"
        elif condition == "consumed_null_by":
            prior["consumed_by"] = None
        elif condition == "consumed_blank_by":
            prior["consumed_by"] = "   "
        elif condition == "consumed_missing_by":
            prior.pop("consumed_by", None)
        elif condition == "consumed_with_revoked_fields":
            prior["revoked_at"] = NOW.isoformat()
            prior["revoked_reason"] = "test-only-conflicting-revoke"
        elif condition == "consumed_missing_issued_by":
            prior.pop("issued_by", None)
        elif condition == "consumed_missing_record_approval_id":
            prior.pop("approval_id", None)
        else:
            raise AssertionError(f"unexpected historical condition: {condition}")
    elif condition.startswith("revoked_") and condition != "revoked_only_state_flipped":
        prior = harness["store"].revoke(old_lease, reason="test-revoke")
        if condition == "revoked_bad_signature":
            prior["lease"]["signature"]["value"] = "00" * 64
        elif condition == "revoked_non_hex_signature":
            prior["lease"]["signature"]["value"] = "test-only-not-hex-zzz"
        elif condition == "revoked_non_object_signature":
            prior["lease"]["signature"] = "test-only-raw-sig-block"
        elif condition == "revoked_resigned_nonce_mismatch":
            prior["lease"]["nonce"] = "2" * 32
            prior["lease"]["signature"] = sign_lease(prior["lease"], private_key=harness["private_key"])
        elif condition == "revoked_null_at":
            prior["revoked_at"] = None
        elif condition == "revoked_missing_at":
            prior.pop("revoked_at", None)
        elif condition == "revoked_naive_at":
            prior["revoked_at"] = NOW.replace(tzinfo=None).isoformat()
        elif condition == "revoked_invalid_at":
            prior["revoked_at"] = "test-only-invalid-revoked-at"
        elif condition == "revoked_overflow_at":
            prior["revoked_at"] = "0001-01-01T00:00:00+14:00"
        elif condition == "revoked_null_reason":
            prior["revoked_reason"] = None
        elif condition == "revoked_blank_reason":
            prior["revoked_reason"] = "   "
        elif condition == "revoked_missing_reason":
            prior.pop("revoked_reason", None)
        elif condition == "revoked_with_consumed_fields":
            prior["consumed_at"] = NOW.isoformat()
            prior["consumed_by"] = "test-only-conflicting-consumer"
        else:
            raise AssertionError(f"unexpected historical condition: {condition}")
    else:
        prior = harness["store"].get(old_lease["lease_id"])
        if condition == "issued_resigned_expiry_mismatch":
            new_expiry = (datetime.fromisoformat(old_lease["issued_at"]) + timedelta(seconds=60)).isoformat()
            prior["lease"]["expires_at"] = new_expiry
            prior["expires_at"] = new_expiry
            prior["lease"]["signature"] = sign_lease(prior["lease"], private_key=harness["private_key"])
        elif condition == "consumed_only_state_flipped":
            prior["state"] = "consumed"
        elif condition == "revoked_only_state_flipped":
            prior["state"] = "revoked"
        elif condition == "missing_lease":
            prior.pop("lease", None)
        elif condition == "non_object_lease_str":
            prior["lease"] = "test-only-not-an-object"
        elif condition == "non_object_lease_list":
            prior["lease"] = ["test-only"]
        elif condition == "non_object_lease_none":
            prior["lease"] = None
        elif condition == "identity_mismatch_task_id_unsigned":
            prior["lease"]["task_id"] = "OTHER-TASK-999"
        elif condition in {"identity_mismatch_task_id_signed", "identity_mismatch_task_id_missing_key"}:
            prior["lease"]["task_id"] = "OTHER-TASK-999"
            prior["lease"]["signature"] = sign_lease(prior["lease"], private_key=harness["private_key"])
        elif condition == "identity_mismatch_lease_id_signed":
            prior["lease"]["lease_id"] = "lease-" + "f" * 32
            prior["lease"]["signature"] = sign_lease(prior["lease"], private_key=harness["private_key"])
        elif condition == "identity_mismatch_record_lease_id":
            prior["lease_id"] = "lease-" + "f" * 32
        elif condition == "identity_mismatch_approval_signed":
            prior["lease"]["approval_id"] = "test-only-other-approval"
            prior["lease"]["signature"] = sign_lease(prior["lease"], private_key=harness["private_key"])
        elif condition == "unknown_state_missing_lease":
            prior["state"] = "test-only-unknown-state"
            prior.pop("lease", None)
        else:
            raise AssertionError(f"unexpected historical condition: {condition}")
    harness["store"]._path(old_lease["lease_id"]).write_text(json.dumps(prior), encoding="utf-8")
    return prior


def test_disabled_config_is_inert_without_secret_gcs_or_dispatch(harness: dict) -> None:
    harness["config"]["release_lease_issuer"]["enabled"] = False
    calls: list[str] = []

    assert not _run(
        harness,
        lambda **_: calls.append("dispatch"),
        loader=lambda _: pytest.fail("disabled issuer must not load a signing key"),
    )
    assert calls == []
    assert _read_status(harness)["tasks"][1].get(bridge.ISSUANCE_FIELD) is None


def test_issues_cas_receipt_then_dispatches_existing_runtime_release(harness: dict) -> None:
    calls: list[dict] = []

    assert _run(harness, lambda **kwargs: calls.append(kwargs))
    assert len(calls) == 1
    lease = calls[0]["lease"]
    assert lease["candidate_sha"] == CANDIDATE_SHA
    assert calls[0]["request"]["manifest_run_id"] == RUN_ID
    assert harness["store"].get(lease["lease_id"])["state"] == "issued"

    record = _read_status(harness)["tasks"][1][bridge.ISSUANCE_FIELD]
    assert record["state"] == "dispatched"
    assert record["dispatch"] == "accepted"
    serialized = json.dumps(record, sort_keys=True)
    assert harness["request"]["nonce"] not in serialized
    assert lease["signature"]["value"] not in serialized
    assert record["receipt"]["lease_id"] == lease["lease_id"]
    assert record["receipt"]["nonce_digest"].startswith("sha256:")

    activity = harness["activity_path"].read_text(encoding="utf-8")
    assert harness["request"]["nonce"] not in activity
    assert lease["signature"]["value"] not in activity
    assert "release_lease_runtime_release_dispatched" in activity


@pytest.mark.parametrize(
    "mutate, loader_error, expected",
    [
        (
            lambda harness: harness["registry"]["candidate_rebind"]["build_run"].update({"run_id": 123}),
            False,
            "manifest_run_id does not match candidate_rebind.build_run.run_id",
        ),
        (
            lambda harness: _set_task_status(harness, DEPENDENCY_ID, "in_progress"),
            False,
            "required dependency expected 'done'",
        ),
        (lambda harness: None, True, "Secret Manager signing key is unavailable"),
    ],
)
def test_precondition_or_secret_failure_records_secret_free_block_and_never_dispatches(
    harness: dict, mutate, loader_error: bool, expected: str
) -> None:
    mutate(harness)
    if "run_id" in harness["registry"]["candidate_rebind"]["build_run"]:
        evidence = harness["root"] / "docs/evidence/gates/RELEASE_GATE_REGISTRY.json"
        evidence.write_text(json.dumps(harness["registry"]), encoding="utf-8")

    dispatched: list[dict] = []
    loader = (lambda _: (_ for _ in ()).throw(RuntimeError("do not expose secrets"))) if loader_error else None
    assert _run(harness, lambda **kwargs: dispatched.append(kwargs), loader=loader)
    assert dispatched == []
    record = _read_status(harness)["tasks"][1][bridge.ISSUANCE_FIELD]
    assert record["state"] == "blocked"
    assert any(expected in error for error in record["receipt"]["errors"])
    serialized = json.dumps(record, sort_keys=True)
    assert harness["request"]["nonce"] not in serialized
    assert "do not expose secrets" not in serialized


def test_archived_nonce_replay_blocks_before_key_or_dispatch(harness: dict) -> None:
    archive = harness["root"] / "ai-task-archive/tasks"
    archive.mkdir(parents=True)
    reused = {
        "id": "ODP-ARCHIVED-RELEASE-001",
        bridge.ISSUANCE_FIELD: {
            "approval_nonce_digest": bridge._safe_digest(harness["request"]["nonce"]),
            "request_fingerprint": "sha256:" + "0" * 64,
        },
    }
    (archive / "ODP-ARCHIVED-RELEASE-001.json").write_text(
        json.dumps({"task": reused, "terminal_status": "done"}), encoding="utf-8"
    )
    dispatched: list[dict] = []

    assert _run(
        harness,
        lambda **kwargs: dispatched.append(kwargs),
        loader=lambda _: pytest.fail("archived nonce replay must stop before Secret Manager"),
    )
    assert dispatched == []
    record = _read_status(harness)["tasks"][1][bridge.ISSUANCE_FIELD]
    assert record["state"] == "blocked"
    assert any("archived issuance" in error for error in record["receipt"]["errors"])


def test_same_fingerprint_block_is_not_written_or_logged_again(harness: dict) -> None:
    _set_task_status(harness, TASK_ID, "blocked")
    assert _run(harness, lambda **_: pytest.fail("blocked task cannot dispatch"))
    first_status = harness["status_path"].read_text(encoding="utf-8")
    first_activity = harness["activity_path"].read_text(encoding="utf-8")

    assert not _run(harness, lambda **_: pytest.fail("same blocked fingerprint cannot dispatch"))
    assert harness["status_path"].read_text(encoding="utf-8") == first_status
    assert harness["activity_path"].read_text(encoding="utf-8") == first_activity


def test_dispatch_failure_is_terminal_for_the_issued_nonce(harness: dict) -> None:
    key_loads: list[str] = []
    dispatches: list[str] = []

    def loader(reference: str):
        key_loads.append(reference)
        return harness["private_key"]

    def failing_dispatch(**_: object) -> None:
        dispatches.append("attempted")
        raise bridge.RuntimeReleaseDispatchError("unconfirmed")

    assert _run(harness, failing_dispatch, loader=loader)
    record = _read_status(harness)["tasks"][1][bridge.ISSUANCE_FIELD]
    assert record["state"] == "dispatch_unknown"
    assert record["dispatch"] == "not_confirmed"
    assert len(key_loads) == 1
    assert dispatches == ["attempted"]
    assert harness["store"].get(record["receipt"]["lease_id"])["state"] == "issued"

    assert not _run(
        harness,
        lambda **_: pytest.fail("dispatch_unknown approval must never dispatch again"),
        loader=lambda _: pytest.fail("dispatch_unknown approval must never reload the key"),
    )
    assert len(key_loads) == 1
    assert dispatches == ["attempted"]


def test_malformed_archive_blocks_before_key_or_dispatch(harness: dict) -> None:
    archive = harness["root"] / "ai-task-archive/tasks"
    archive.mkdir(parents=True)
    (archive / "broken-snapshot.json").write_text("{not-json", encoding="utf-8")
    dispatched: list[dict] = []

    assert _run(
        harness,
        lambda **kwargs: dispatched.append(kwargs),
        loader=lambda _: pytest.fail("archive failure must stop before Secret Manager"),
    )
    assert dispatched == []
    record = _read_status(harness)["tasks"][1][bridge.ISSUANCE_FIELD]
    assert record["state"] == "blocked"
    assert bridge.ARCHIVE_UNREADABLE in record["receipt"]["errors"]


def test_gh_dispatch_uses_stdin_json_and_static_workflow_identifier(monkeypatch: pytest.MonkeyPatch) -> None:
    manifest = _manifest()
    request = _request(manifest)
    lease = {
        "candidate_sha": CANDIDATE_SHA,
        "manifest_digest": manifest["manifest_digest"],
        "task_id": TASK_ID,
    }
    captured: dict = {}

    class Result:
        returncode = 0

    def fake_run(command, **kwargs):
        captured["command"] = command
        captured["kwargs"] = kwargs
        return Result()

    monkeypatch.setattr(bridge.subprocess, "run", fake_run)
    bridge.dispatch_runtime_release(
        lease=lease,
        request=request,
        manifest=manifest,
        settings={"github_repository": "example/odayplus", "dispatch_ref": "dev"},
    )
    command = captured["command"]
    assert command[-2:] == ["--input", "-"]
    assert command[4] == "repos/example/odayplus/actions/workflows/deploy-dev.yml/dispatches"
    assert "release_lease" not in " ".join(command)
    assert "stdin" not in captured["kwargs"]
    payload = json.loads(captured["kwargs"]["input"].decode("utf-8"))
    assert payload["ref"] == "dev"
    assert payload["inputs"]["phase"] == "deploy"
    assert payload["inputs"]["environment"] == "dev"
    assert payload["inputs"]["release_sha"] == CANDIDATE_SHA
    assert payload["inputs"]["task_id"] == TASK_ID
    assert payload["inputs"]["manifest_run_id"] == RUN_ID
    assert payload["inputs"]["manifest_digest"] == manifest["manifest_digest"]
    for comp in ("api", "web", "worker", "scheduler"):
        assert f"{comp}_image" in payload["inputs"]
        assert payload["inputs"][f"{comp}_image"] == manifest["components"][comp]["image"]
    assert json.loads(base64.b64decode(payload["inputs"]["release_lease"])) == lease


def test_dispatch_ref_raw_sha_is_rejected_in_settings_and_never_dispatches(harness: dict, caplog) -> None:
    harness["config"]["release_lease_issuer"]["dispatch_ref"] = "a" * 40
    settings, errors = bridge.issuer_settings(harness["config"])
    assert settings is None
    assert any("not a commit SHA" in err for err in errors)

    assert not _run(
        harness,
        lambda **_: pytest.fail("raw SHA dispatch_ref must not dispatch"),
        loader=lambda _: pytest.fail("raw SHA dispatch_ref must not load key"),
    )
    assert _activity(harness) == []
    assert "Release lease issuer configuration is invalid" in caplog.text


def test_dispatch_ref_invalid_characters_rejected(harness: dict) -> None:
    harness["config"]["release_lease_issuer"]["dispatch_ref"] = "bad ref with spaces"
    settings, errors = bridge.issuer_settings(harness["config"])
    assert settings is None
    assert any("not a valid git branch or tag reference" in err for err in errors)


def test_dispatch_ref_custom_branch_is_used_in_payload(monkeypatch: pytest.MonkeyPatch) -> None:
    manifest = _manifest()
    request = _request(manifest)
    lease = {
        "candidate_sha": CANDIDATE_SHA,
        "manifest_digest": manifest["manifest_digest"],
        "task_id": TASK_ID,
    }
    captured: dict = {}

    class Result:
        returncode = 0

    def fake_run(command, **kwargs):
        captured["command"] = command
        captured["kwargs"] = kwargs
        return Result()

    monkeypatch.setattr(bridge.subprocess, "run", fake_run)
    bridge.dispatch_runtime_release(
        lease=lease,
        request=request,
        manifest=manifest,
        settings={"github_repository": "example/odayplus", "dispatch_ref": "release/v1.0"},
    )
    payload = json.loads(captured["kwargs"]["input"].decode("utf-8"))
    assert payload["ref"] == "release/v1.0"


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


def test_dispatch_ref_ancestry_real_git_evidence_only_passes(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repo, run_git = make_repo(tmp_path)
    (repo / "docs/evidence/gates").mkdir(parents=True)
    (repo / "src").mkdir()
    (repo / "src/app.py").write_text("print('app')\n")
    run_git("add", ".")
    run_git("commit", "-m", "candidate base commit")
    cand_sha = run_git("rev-parse", "HEAD")

    manifest = _manifest()
    manifest["candidate_sha"] = cand_sha
    manifest["manifest_digest"] = compute_manifest_digest(manifest)
    registry = _registry(manifest)
    (repo / "docs/evidence/gates/RELEASE_MANIFEST.json").write_text(json.dumps(manifest), encoding="utf-8")
    (repo / "docs/evidence/gates/RELEASE_GATE_REGISTRY.json").write_text(json.dumps(registry), encoding="utf-8")
    run_git("add", ".")
    run_git("commit", "-m", "record evidence for candidate")
    dev_sha = run_git("rev-parse", "HEAD")

    request = _request(manifest)
    request["candidate_sha"] = cand_sha
    request["manifest_digest"] = manifest["manifest_digest"]
    status = _status(request)
    status_path = repo / "ai-status.json"
    status_path.write_text(json.dumps(status), encoding="utf-8")
    activity_path = repo / "ai-activity-log.jsonl"
    state_dir = repo / "durable-state"
    state_dir.mkdir()
    store = LeaseStateStore(state_dir, require_existing=True)
    private_pem, _ = generate_keypair()
    key_path = repo / "test-key.pem"
    key_path.write_bytes(private_pem)
    private_key = load_private_key(key_path=key_path)
    key_path.unlink()

    monkeypatch.setattr(bridge, "LeaseStateStore", lambda uri, *, require_existing: store)

    config = {
        "paths": {
            "status_file": str(status_path),
            "activity_log": str(activity_path),
        },
        "release_lease_issuer": {
            "enabled": True,
            "secret_reference": "projects/999999999999/secrets/test-release-lease-key",
            "state_uri": "gs://unit-test-existing-bucket/release-leases",
            "github_repository": "example/odayplus",
            "workflow": ".github/workflows/deploy-dev.yml",
            "ttl_seconds": 300,
            "dispatch_ref": "dev",
        },
    }
    _write_canonical_config(config)
    _pin_board_root(monkeypatch, status_path.parent)

    dispatched: list[dict] = []
    assert bridge.process_release_lease_issuance(
        config,
        commit_status=lambda _, cand: status_path.write_text(json.dumps(cand), encoding="utf-8") or True,
        private_key_loader=lambda _: private_key,
        public_key_loader=lambda *_: private_key.public_key(),
        dispatch=lambda **kwargs: dispatched.append(kwargs),
        ref_resolver=lambda root, ref, *, repository=None: dev_sha,
        now=NOW,
    )
    assert len(dispatched) == 1
    assert dispatched[0]["lease"]["candidate_sha"] == cand_sha

    record = json.loads(status_path.read_text(encoding="utf-8"))["tasks"][1][bridge.ISSUANCE_FIELD]
    assert record["state"] == "dispatched"
    assert record["dispatch_ref"] == "dev"
    assert record["dispatch_ref_sha"] == dev_sha
    assert record["receipt"]["dispatch_ref"] == "dev"
    assert record["receipt"]["dispatch_ref_sha"] == dev_sha


# ---------------------------------------------------------------------------
# ODP-RUNTIME-RELEASE-DISPATCH-CLI-INTEGRATION-001: `resolve_ref_sha` reads one
# remote and nothing else.
#
# These exercise real `git ls-remote` against a real repository. The configured
# repository's HTTPS URL is redirected with git's own `url.<base>.insteadOf`, so
# production code builds and runs exactly the command it runs in the Supervisor
# -- no network, no patched `subprocess`, and no test-only branch inside
# `resolve_ref_sha` for the tests to accidentally certify.

CONFIGURED_REPOSITORY = "example/odayplus"
CONFIGURED_REMOTE_URL = f"https://github.com/{CONFIGURED_REPOSITORY}.git"


def make_repo_with_remote(tmp_path: Path, *, remote_path: Path | None = None):
    """A work repo whose configured-repository URL points at a local bare repo."""

    repo, run_git = make_repo(tmp_path)
    remote = remote_path if remote_path is not None else tmp_path / "configured-remote.git"
    if remote_path is None:
        subprocess.run(
            ["git", "init", "--bare", str(remote)], capture_output=True, text=True, check=True
        )
    run_git("config", f"url.{remote}.insteadOf", CONFIGURED_REMOTE_URL)
    run_git("remote", "add", "configured", str(remote))
    return repo, run_git, remote


def test_resolve_ref_sha_reads_the_configured_remote_not_the_local_tip(tmp_path: Path) -> None:
    """A local branch that has drifted from the remote is not the answer."""

    repo, run_git, _remote = make_repo_with_remote(tmp_path)
    (repo / "file.txt").write_text("remote tip\n")
    run_git("add", ".")
    run_git("commit", "-m", "remote tip")
    run_git("branch", "-M", "dev")
    run_git("push", "configured", "dev")
    remote_sha = run_git("rev-parse", "HEAD")

    # Local `dev` and the local `origin/dev` mirror both move ahead of the
    # remote. Before this fix either one would have been signed for.
    (repo / "file.txt").write_text("local only\n")
    run_git("add", ".")
    run_git("commit", "-m", "local drift the remote never saw")
    local_sha = run_git("rev-parse", "HEAD")
    run_git("update-ref", "refs/remotes/origin/dev", local_sha)
    assert local_sha != remote_sha

    assert (
        bridge.resolve_ref_sha(repo, "dev", repository=CONFIGURED_REPOSITORY) == remote_sha
    )


def test_resolve_ref_sha_refuses_when_the_configured_remote_cannot_be_read(tmp_path: Path) -> None:
    """An unreadable remote is unknown, and unknown is not "use whatever is local"."""

    repo, run_git, _remote = make_repo_with_remote(
        tmp_path, remote_path=tmp_path / "this-remote-does-not-exist.git"
    )
    (repo / "file.txt").write_text("hello\n")
    run_git("add", ".")
    run_git("commit", "-m", "init")
    run_git("branch", "-M", "dev")
    local_sha = run_git("rev-parse", "HEAD")
    run_git("update-ref", "refs/remotes/origin/dev", local_sha)

    assert bridge.resolve_ref_sha(repo, "dev", repository=CONFIGURED_REPOSITORY) is None


def test_resolve_ref_sha_refuses_an_unknown_ref_on_a_readable_remote(tmp_path: Path) -> None:
    repo, run_git, _remote = make_repo_with_remote(tmp_path)
    (repo / "file.txt").write_text("hello\n")
    run_git("add", ".")
    run_git("commit", "-m", "init")
    run_git("branch", "-M", "dev")
    run_git("push", "configured", "dev")

    assert bridge.resolve_ref_sha(repo, "no-such-branch", repository=CONFIGURED_REPOSITORY) is None


def test_resolve_ref_sha_refuses_without_a_configured_repository(tmp_path: Path) -> None:
    """No repository means no remote to be definitive about; local is not a substitute."""

    repo, run_git, _remote = make_repo_with_remote(tmp_path)
    (repo / "file.txt").write_text("hello\n")
    run_git("add", ".")
    run_git("commit", "-m", "init")
    run_git("branch", "-M", "dev")
    run_git("push", "configured", "dev")

    assert bridge.resolve_ref_sha(repo, "dev") is None
    assert bridge.resolve_ref_sha(repo, "dev", repository="") is None
    assert bridge.resolve_ref_sha(repo, "dev", repository="not-an-owner-slash-repo") is None


def test_resolve_ref_sha_peels_an_annotated_tag_to_its_commit(tmp_path: Path) -> None:
    """GitHub runs the commit a tag points at, never the tag object."""

    repo, run_git, _remote = make_repo_with_remote(tmp_path)
    (repo / "file.txt").write_text("hello\n")
    run_git("add", ".")
    run_git("commit", "-m", "init")
    commit_sha = run_git("rev-parse", "HEAD")
    run_git("tag", "-a", "release-1", "-m", "annotated release tag")
    run_git("push", "configured", "release-1")
    tag_object_sha = run_git("rev-parse", "release-1")
    assert tag_object_sha != commit_sha

    resolved = bridge.resolve_ref_sha(repo, "release-1", repository=CONFIGURED_REPOSITORY)
    assert resolved == commit_sha


def test_resolve_ref_sha_resolves_a_lightweight_tag(tmp_path: Path) -> None:
    repo, run_git, _remote = make_repo_with_remote(tmp_path)
    (repo / "file.txt").write_text("hello\n")
    run_git("add", ".")
    run_git("commit", "-m", "init")
    commit_sha = run_git("rev-parse", "HEAD")
    run_git("tag", "release-2")
    run_git("push", "configured", "release-2")

    assert bridge.resolve_ref_sha(repo, "release-2", repository=CONFIGURED_REPOSITORY) == commit_sha


def test_resolve_ref_sha_refuses_a_branch_and_tag_of_the_same_name(tmp_path: Path) -> None:
    """`workflow_dispatch` takes a bare name; a collision has no single answer."""

    repo, run_git, _remote = make_repo_with_remote(tmp_path)
    (repo / "file.txt").write_text("one\n")
    run_git("add", ".")
    run_git("commit", "-m", "one")
    run_git("branch", "-M", "dev")
    run_git("tag", "shared-name")
    run_git("push", "configured", "shared-name")

    (repo / "file.txt").write_text("two\n")
    run_git("add", ".")
    run_git("commit", "-m", "two")
    run_git("branch", "shared-name")
    run_git("push", "configured", "refs/heads/shared-name:refs/heads/shared-name")

    assert bridge.resolve_ref_sha(repo, "shared-name", repository=CONFIGURED_REPOSITORY) is None


def test_resolve_ref_sha_accepts_a_branch_and_tag_that_agree(tmp_path: Path) -> None:
    repo, run_git, _remote = make_repo_with_remote(tmp_path)
    (repo / "file.txt").write_text("one\n")
    run_git("add", ".")
    run_git("commit", "-m", "one")
    run_git("branch", "-M", "agreeing-name")
    run_git("tag", "agreeing-name")
    commit_sha = run_git("rev-parse", "HEAD")
    run_git("push", "configured", "refs/heads/agreeing-name:refs/heads/agreeing-name")
    run_git("push", "configured", "refs/tags/agreeing-name:refs/tags/agreeing-name")

    assert (
        bridge.resolve_ref_sha(repo, "agreeing-name", repository=CONFIGURED_REPOSITORY)
        == commit_sha
    )


def test_resolve_ref_sha_refuses_a_raw_sha_as_a_ref(tmp_path: Path) -> None:
    repo, run_git, _remote = make_repo_with_remote(tmp_path)
    (repo / "file.txt").write_text("hello\n")
    run_git("add", ".")
    run_git("commit", "-m", "init")
    head_sha = run_git("rev-parse", "HEAD")

    assert bridge.resolve_ref_sha(repo, head_sha, repository=CONFIGURED_REPOSITORY) is None


def test_unreadable_remote_blocks_issuance_even_with_a_matching_local_ref(
    tmp_path: Path,
) -> None:
    """The end of the chain: an unknown remote blocks, it does not sign locally."""

    repo, run_git, _remote = make_repo_with_remote(
        tmp_path, remote_path=tmp_path / "unreachable.git"
    )
    (repo / "file.txt").write_text("hello\n")
    run_git("add", ".")
    run_git("commit", "-m", "init")
    run_git("branch", "-M", "dev")
    candidate_sha = run_git("rev-parse", "HEAD")

    settings = {
        "dispatch_ref": "dev",
        "github_repository": CONFIGURED_REPOSITORY,
    }
    ref_sha, errors = bridge.check_dispatch_ref_errors(settings, candidate_sha, repo)
    assert ref_sha is None
    assert errors
    assert any("does not resolve to exactly one commit" in error for error in errors)
    assert any(CONFIGURED_REPOSITORY in error for error in errors)


def test_dispatch_ref_ancestry_real_git_non_evidence_drift_blocks(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repo, run_git = make_repo(tmp_path)
    (repo / "docs/evidence/gates").mkdir(parents=True)
    (repo / "src").mkdir()
    (repo / "src/app.py").write_text("print('app')\n")
    run_git("add", ".")
    run_git("commit", "-m", "candidate base commit")
    cand_sha = run_git("rev-parse", "HEAD")

    manifest = _manifest()
    manifest["candidate_sha"] = cand_sha
    manifest["manifest_digest"] = compute_manifest_digest(manifest)
    registry = _registry(manifest)
    (repo / "docs/evidence/gates/RELEASE_MANIFEST.json").write_text(json.dumps(manifest), encoding="utf-8")
    (repo / "docs/evidence/gates/RELEASE_GATE_REGISTRY.json").write_text(json.dumps(registry), encoding="utf-8")
    run_git("add", ".")
    run_git("commit", "-m", "record evidence for candidate")

    # Advance dev with product code changes (non-evidence)
    (repo / "product_feature.py").write_text("print('drift')\n")
    run_git("add", ".")
    run_git("commit", "-m", "product code drift")
    dev_sha = run_git("rev-parse", "HEAD")

    request = _request(manifest)
    request["candidate_sha"] = cand_sha
    request["manifest_digest"] = manifest["manifest_digest"]
    status = _status(request)
    status_path = repo / "ai-status.json"
    status_path.write_text(json.dumps(status), encoding="utf-8")
    activity_path = repo / "ai-activity-log.jsonl"
    state_dir = repo / "durable-state"
    state_dir.mkdir()
    store = LeaseStateStore(state_dir, require_existing=True)

    monkeypatch.setattr(bridge, "LeaseStateStore", lambda uri, *, require_existing: store)

    config = {
        "paths": {
            "status_file": str(status_path),
            "activity_log": str(activity_path),
        },
        "release_lease_issuer": {
            "enabled": True,
            "secret_reference": "projects/999999999999/secrets/test-release-lease-key",
            "state_uri": "gs://unit-test-existing-bucket/release-leases",
            "github_repository": "example/odayplus",
            "workflow": ".github/workflows/deploy-dev.yml",
            "ttl_seconds": 300,
            "dispatch_ref": "dev",
        },
    }
    _write_canonical_config(config)
    _pin_board_root(monkeypatch, status_path.parent)

    dispatched: list[dict] = []
    assert bridge.process_release_lease_issuance(
        config,
        commit_status=lambda _, cand: status_path.write_text(json.dumps(cand), encoding="utf-8") or True,
        private_key_loader=lambda _: pytest.fail("non-evidence drift must not load signing key"),
        public_key_loader=lambda *_: generate_keypair()[1] and None,
        dispatch=lambda **kwargs: dispatched.append(kwargs),
        ref_resolver=lambda root, ref, *, repository=None: dev_sha,
        now=NOW,
    )
    assert dispatched == []
    record = json.loads(status_path.read_text(encoding="utf-8"))["tasks"][1][bridge.ISSUANCE_FIELD]
    assert record["state"] == "blocked"
    assert any("release manifest contains non-evidence paths" in error for error in record["receipt"]["errors"])



def test_dispatch_ref_non_ancestor_blocks(harness: dict) -> None:
    dispatched: list[dict] = []
    assert _run(
        harness,
        lambda **kwargs: dispatched.append(kwargs),
        ref_resolver=lambda root, ref, *, repository=None: "f" * 40,
        loader=lambda _: pytest.fail("non-ancestor ref must stop before Secret Manager"),
    )
    assert dispatched == []
    record = _read_status(harness)["tasks"][1][bridge.ISSUANCE_FIELD]
    assert record["state"] == "blocked"
    assert any("not an ancestor" in error for error in record["receipt"]["errors"])


def test_dispatch_ref_unresolvable_blocks(harness: dict) -> None:
    dispatched: list[dict] = []
    assert _run(
        harness,
        lambda **kwargs: dispatched.append(kwargs),
        ref_resolver=lambda root, ref, *, repository=None: None,
        loader=lambda _: pytest.fail("unresolvable ref must stop before Secret Manager"),
    )
    assert dispatched == []
    record = _read_status(harness)["tasks"][1][bridge.ISSUANCE_FIELD]
    assert record["state"] == "blocked"
    assert any(
        "does not resolve to exactly one commit" in error
        for error in record["receipt"]["errors"]
    )


def test_runtime_release_inputs_missing_components_raises_dispatch_error() -> None:
    manifest = _manifest()
    request = _request(manifest)
    lease = {
        "candidate_sha": CANDIDATE_SHA,
        "manifest_digest": manifest["manifest_digest"],
        "task_id": TASK_ID,
    }
    broken_manifest = dict(manifest)
    broken_manifest["components"] = {"api": {"image": "invalid-image-without-digest"}}

    with pytest.raises(bridge.RuntimeReleaseDispatchError, match="every immutable Runtime Release image"):
        bridge.dispatch_runtime_release(
            lease=lease,
            request=request,
            manifest=broken_manifest,
            settings={"github_repository": "example/odayplus", "dispatch_ref": "dev"},
        )


def test_public_example_stays_disabled_and_workflow_has_no_issuer_secret() -> None:
    root = Path(__file__).resolve().parents[1]
    config = json.loads((root / ".orchestrator/config.example.json").read_text(encoding="utf-8"))
    assert config["release_lease_issuer"]["enabled"] is False
    assert config["release_lease_issuer"]["secret_reference"] == bridge.DEFAULT_SECRET_REFERENCE
    assert config["release_lease_issuer"]["dispatch_ref"] == "dev"
    assert validate_config(config, source="focused test public example") == config
    workflow = (root / ".github/workflows/deploy-dev.yml").read_text(encoding="utf-8")
    assert bridge.DEFAULT_SECRET_REFERENCE not in workflow
    assert "odp-release-lease-private-key" not in workflow


@pytest.mark.parametrize("callback_kind,revision_sync", [
    ("legacy", False),
    ("current", False),
    ("current", True),
])
@pytest.mark.parametrize("dispatch_fails", [False, True])
def test_release_terminal_receipt_survives_commit_reload(
    harness: dict, monkeypatch: pytest.MonkeyPatch, callback_kind: str, revision_sync: bool, dispatch_fails: bool
) -> None:
    """Exercise the actual bridge/CAS callback, with local-only fixture lease store."""
    sync_calls = []

    def local_sync(config):
        sync_calls.append(config)
        if revision_sync:
            snapshot = json.loads(harness["status_path"].read_text())
            snapshot[supervisor.STATUS_WRITE_REVISION_FIELD] = uuid.uuid4().hex
            harness["status_path"].write_text(json.dumps(snapshot))
        return True

    monkeypatch.setattr(supervisor, "sync_status_pipeline", local_sync)

    def legacy_commit(config, status):
        return supervisor.write_status_snapshot_if_current(config, status) and supervisor.sync_status_pipeline(config)

    harness["commit"] = legacy_commit if callback_kind == "legacy" else supervisor.commit_canonical_task_transition
    dispatch_attempts = []

    def dispatch(**kwargs):
        dispatch_attempts.append(True)
        if dispatch_fails:
            raise bridge.RuntimeReleaseDispatchError("isolated unconfirmed dispatch")

    assert _run(harness, dispatch)
    assert len(dispatch_attempts) == 1
    # Reservation, source checkpoint, original checkpoint, issued receipt,
    # unique pre-dispatch claim, terminal result.
    assert len(sync_calls) == 6
    expected = "dispatch_unknown" if dispatch_fails else "dispatched"
    snapshot = json.loads(harness["status_path"].read_text())
    record = snapshot["tasks"][1][bridge.ISSUANCE_FIELD]
    activity = harness["activity_path"].read_text()
    event_type = "release_lease_dispatch_unknown" if dispatch_fails else "release_lease_runtime_release_dispatched"
    assert event_type in activity
    assert record["state"] == expected, (
        f"canonical state {record['state']!r} disagrees with emitted {event_type!r}; "
        f"callback={callback_kind}, revision_sync={revision_sync}"
    )


def test_two_release_requests_preserve_history_and_nonce_audit(
    harness: dict, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Two valid release requests in sequence preserve prior issuance history on the second task."""
    second_id = "ODP-RELEASE-DEPLOY-002"
    old_nonce = "synthetic-prior-approval-nonce"
    old_fingerprint = bridge._safe_digest("synthetic-prior-fingerprint")
    prior_lease = build_lease(
        task_id=second_id,
        release_id=str(harness["manifest"]["release_id"]),
        candidate_sha=CANDIDATE_SHA,
        manifest_digest=harness["manifest"]["manifest_digest"],
        target_environment="dev",
        allowed_action="deploy",
        private_key=harness["private_key"],
        ttl_seconds=300,
        issued_at=NOW - timedelta(hours=2),
        request_fingerprint=old_fingerprint,
        approval_id="synthetic-prior-approval",
        approval_nonce_digest=bridge._safe_digest(old_nonce),
    )
    harness["store"].record_issued(prior_lease)
    harness["store_clock"][0] = NOW - timedelta(hours=2)
    harness["store"].consume(prior_lease, consumed_by="test-runner")
    old_record = {
        "state": "dispatched",
        "request_fingerprint": old_fingerprint,
        "approval_id": "synthetic-prior-approval",
        "approval_nonce_digest": bridge._safe_digest(old_nonce),
        "state_uri": harness["config"]["release_lease_issuer"]["state_uri"],
        "target_environment": "dev",
        "receipt": {"lease_id": prior_lease["lease_id"]},
    }

    status = _read_status(harness)
    status[supervisor.STATUS_WRITE_REVISION_FIELD] = "initial-revision"
    second = copy.deepcopy(status["tasks"][1])
    second["id"] = second_id
    second[bridge.REQUEST_FIELD].update({
        "task_id": second_id,
        "nonce": "synthetic-new-second-approval",
        "approval_id": "synthetic-new-second-approval-id",
    })
    second[bridge.ISSUANCE_FIELD] = copy.deepcopy(old_record)
    status["tasks"].append(second)
    harness["status_path"].write_text(json.dumps(status))

    def local_sync(config):
        snapshot = _read_status(harness)
        snapshot[supervisor.STATUS_WRITE_REVISION_FIELD] = uuid.uuid4().hex
        harness["status_path"].write_text(json.dumps(snapshot))
        return True

    monkeypatch.setattr(supervisor, "sync_status_pipeline", local_sync)
    harness["commit"] = supervisor.commit_canonical_task_transition

    dispatches = []
    assert _run(harness, lambda **kwargs: dispatches.append(kwargs["request"]["task_id"]))
    assert dispatches == ["ODP-RELEASE-DEPLOY-001", second_id]

    snapshot = _read_status(harness)
    second_live = next(t for t in snapshot["tasks"] if t["id"] == second_id)
    history = second_live.get(bridge.ISSUANCE_HISTORY_FIELD, [])
    assert len(history) == 1
    assert history[0] == old_record
    assert second_live.get(bridge.ISSUANCE_FIELD, {}).get("state") == "dispatched"

    # Nonce reuse of the old nonce must be rejected
    spent, unknown = bridge._nonce_reuse_errors(
        snapshot,
        "ODP-RELEASE-DEPLOY-003",
        "different-fingerprint",
        bridge._safe_digest(old_nonce),
        archive_dir=harness["root"] / "ai-task-archive/tasks",
        config=harness["config"],
    )
    assert spent == ["release_lease_request nonce was already used by a different issuance"]
    assert unknown == []


@pytest.mark.parametrize("callback_kind", ["legacy", "current"])
@pytest.mark.parametrize("dispatch_fails", [False, True])
@pytest.mark.parametrize("external_change", ["receipt", "replacement_request", "request_only", "removed_task", "history_only"])
def test_terminal_publication_preserves_external_issuance_after_refresh(
    harness: dict, monkeypatch: pytest.MonkeyPatch,
    callback_kind: str, dispatch_fails: bool, external_change: str,
) -> None:
    """An actual canonical CAS reload must not authorize a stale release result."""
    sync_states = []
    expected_task = None
    external_history = {
        "state": "blocked", "operator_audit": "concurrent-history",
        "request_fingerprint": "sha256:" + "1" * 64,
        "approval_nonce_digest": "sha256:" + "2" * 64,
        "receipt": {"lease_id": None},
    }

    def local_sync(config):
        nonlocal expected_task
        snapshot = _read_status(harness)
        task = next(t for t in snapshot["tasks"] if t["id"] == TASK_ID)
        sync_states.append(task[bridge.ISSUANCE_FIELD]["state"])
        if sync_states[-1] == "issued" and expected_task is None:
            task.setdefault(bridge.ISSUANCE_HISTORY_FIELD, []).append(external_history)
            task["external_writer_marker"] = "must-survive"
            if external_change in {"receipt", "replacement_request"}:
                task[bridge.ISSUANCE_FIELD].update(
                    state="dispatch_unknown", dispatch="not_confirmed",
                    operator_receipt={"id": "external-writer-reconciliation"},
                )
            if external_change in {"replacement_request", "request_only"}:
                task[bridge.REQUEST_FIELD].update(
                    approval_id="external-approval", nonce="external-nonce",
                )
            if external_change == "replacement_request":
                task[bridge.ISSUANCE_FIELD].update(
                    request_fingerprint=bridge.request_fingerprint(TASK_ID, task[bridge.REQUEST_FIELD]),
                    approval_id="external-approval",
                    approval_nonce_digest=bridge._safe_digest("external-nonce"),
                )
            expected_task = copy.deepcopy(task)
            if external_change == "removed_task":
                snapshot["tasks"].remove(task)
        snapshot[supervisor.STATUS_WRITE_REVISION_FIELD] = uuid.uuid4().hex
        harness["status_path"].write_text(json.dumps(snapshot))
        return True

    monkeypatch.setattr(supervisor, "sync_status_pipeline", local_sync)

    def legacy_commit(config, status):
        return supervisor.write_status_snapshot_if_current(config, status) and supervisor.sync_status_pipeline(config)

    harness["commit"] = legacy_commit if callback_kind == "legacy" else supervisor.commit_canonical_task_transition
    dispatch_attempts = []

    def dispatch(**kwargs):
        dispatch_attempts.append(True)
        if dispatch_fails:
            raise bridge.RuntimeReleaseDispatchError("fixture dispatch outcome unknown")

    assert _run(harness, dispatch)
    # A null legacy pointer with no refusal/stage evidence is an unknown
    # issuance, not proof that the concurrent history never wrote a lease.
    dispatch_expected = False
    assert dispatch_attempts == []
    assert expected_task is not None
    snapshot = _read_status(harness)
    task = next((t for t in snapshot["tasks"] if t["id"] == TASK_ID), None)
    if external_change == "removed_task":
        assert task is None
    else:
        assert task[bridge.ISSUANCE_HISTORY_FIELD] == expected_task[bridge.ISSUANCE_HISTORY_FIELD]
        assert task["external_writer_marker"] == "must-survive"
        assert task[bridge.REQUEST_FIELD] == expected_task[bridge.REQUEST_FIELD]
        if external_change == "history_only":
            assert task[bridge.ISSUANCE_FIELD]["state"] == "blocked"
            assert bridge._HISTORICAL_RECORD_CORRUPTED in task[bridge.ISSUANCE_FIELD]["receipt"]["errors"]
            assert harness["store"].list_records()[0]["state"] == "issued"
        else:
            assert task[bridge.ISSUANCE_FIELD] == expected_task[bridge.ISSUANCE_FIELD]
    activity = harness["activity_path"].read_text()
    terminal_event = '"type": "release_lease_dispatch_unknown"' if dispatch_fails else '"type": "release_lease_runtime_release_dispatched"'
    assert (terminal_event in activity) is dispatch_expected


# ---------------------------------------------------------------------------
# ODP-SUPERVISOR-LEASE-ISSUANCE-RECOVERY-001: stale-CAS safe recovery tests
# ---------------------------------------------------------------------------


def test_stale_cas_issuing_recovery_reconciles_gcs_lease_and_dispatches(
    harness: dict, monkeypatch: pytest.MonkeyPatch
) -> None:
    """When GCS write succeeded but task CAS failed, bounded retry reconciles and dispatches in the same cycle."""
    first_commit = True
    key_loader_calls = []

    def failing_commit(config, candidate):
        nonlocal first_commit
        task = candidate["tasks"][1]
        issuance = task.get(bridge.ISSUANCE_FIELD)
        if issuance and issuance.get("state") == "issued" and first_commit:
            first_commit = False
            # Simulate stale CAS rejection: task on disk stays in 'issuing' reservation
            return False
        harness["status_path"].write_text(json.dumps(candidate), encoding="utf-8")
        return True

    def tracking_loader(ref):
        key_loader_calls.append(ref)
        return harness["private_key"]

    harness["commit"] = failing_commit
    dispatches: list[dict] = []

    # Single cycle: GCS lease is minted, first 'issued' CAS fails, bounded
    # retry re-reads status and succeeds, then dispatches within the same cycle.
    assert _run(harness, lambda **kwargs: dispatches.append(kwargs), loader=tracking_loader)
    assert len(dispatches) == 1
    assert len(key_loader_calls) == 1

    # Confirm GCS state store has exactly one unconsumed issued lease
    leases = harness["store"].find_leases_for_task(TASK_ID)
    assert len(leases) == 1
    assert leases[0]["state"] == "issued"
    lease_id = leases[0]["lease_id"]
    assert dispatches[0]["lease"]["lease_id"] == lease_id
    assert dispatches[0]["lease"]["candidate_sha"] == CANDIDATE_SHA

    status_after = _read_status(harness)
    record = status_after["tasks"][1][bridge.ISSUANCE_FIELD]
    assert record["state"] == "dispatched"
    assert record["dispatch"] == "accepted"
    assert record["receipt"]["lease_id"] == lease_id
    assert harness["request"]["nonce"] not in json.dumps(record)

    activity = harness["activity_path"].read_text(encoding="utf-8")
    assert "release_lease_issued" in activity
    assert "release_lease_runtime_release_dispatched" in activity
    assert harness["request"]["nonce"] not in activity


def test_stale_cas_issuing_recovery_with_expired_lease_keeps_it_and_blocks(harness: dict) -> None:
    """When an orphan lease in GCS has expired, recovery keeps it as it is and marks task blocked."""
    # Pre-populate an issued lease in state store with expired timestamp
    expired_time = datetime(2026, 9, 4, 11, 0, 0, tzinfo=UTC)
    expired_lease = build_lease(
        task_id=TASK_ID,
        release_id=str(harness["manifest"]["release_id"]),
        candidate_sha=CANDIDATE_SHA,
        manifest_digest=harness["manifest"]["manifest_digest"],
        target_environment="dev",
        allowed_action="deploy",
        private_key=harness["private_key"],
        ttl_seconds=60,
        issued_at=expired_time,
        request_fingerprint=bridge.request_fingerprint(TASK_ID, harness["request"]),
        approval_id=str(harness["request"].get("approval_id") or ""),
        approval_nonce_digest=bridge._safe_digest(harness["request"].get("nonce")),
    )
    original = harness["store"].record_issued(expired_lease)

    # Set task to issuing state with current request fingerprint
    current_status = _read_status(harness)
    task = current_status["tasks"][1]
    task[bridge.ISSUANCE_FIELD] = bridge._issuance_record(
        state="issuing",
        task_id=TASK_ID,
        request=harness["request"],
        fingerprint=bridge.request_fingerprint(TASK_ID, harness["request"]),
        settings=harness["config"]["release_lease_issuer"],
        receipt=bridge._receipt(
            None, errors=[], issued_at=NOW,
            github_repository=harness["config"]["release_lease_issuer"]["github_repository"],
            dispatch_ref=harness["config"]["release_lease_issuer"].get("dispatch_ref", bridge.DEFAULT_DISPATCH_REF),
            dispatch_ref_sha=CANDIDATE_SHA,
        ),
        updated_at=NOW,
    )
    harness["status_path"].write_text(json.dumps(current_status), encoding="utf-8")

    dispatches: list[dict] = []
    assert _run(
        harness,
        lambda **kwargs: dispatches.append(kwargs),
        loader=lambda _: pytest.fail("expired lease recovery must not load signing key"),
    )
    assert dispatches == []

    # Expiry already ends the lease; nothing is written to GCS.
    assert harness["store"].get(expired_lease["lease_id"]) == original

    # Verify task board state is blocked
    task_after = _read_status(harness)["tasks"][1]
    assert task_after[bridge.ISSUANCE_FIELD]["state"] == "blocked"
    assert any("expired" in err for err in task_after[bridge.ISSUANCE_FIELD]["receipt"]["errors"])


def test_stale_cas_issuing_recovery_with_mismatched_payload_leaves_unrelated_lease_and_blocks(harness: dict) -> None:
    """When an orphan lease in GCS has mismatched candidate_sha, recovery does not revoke unrelated lease and blocks."""
    mismatched_lease = build_lease(
        task_id=TASK_ID,
        release_id=str(harness["manifest"]["release_id"]),
        candidate_sha="f" * 40,  # Different SHA
        manifest_digest=harness["manifest"]["manifest_digest"],
        target_environment="dev",
        allowed_action="deploy",
        private_key=harness["private_key"],
        ttl_seconds=300,
        issued_at=NOW,
        request_fingerprint="sha256:" + "f" * 64,
        approval_id="other-approval",
        approval_nonce_digest="sha256:" + "0" * 64,
    )
    harness["store"].record_issued(mismatched_lease)

    current_status = _read_status(harness)
    task = current_status["tasks"][1]
    task[bridge.ISSUANCE_FIELD] = bridge._issuance_record(
        state="issuing",
        task_id=TASK_ID,
        request=harness["request"],
        fingerprint=bridge.request_fingerprint(TASK_ID, harness["request"]),
        settings=harness["config"]["release_lease_issuer"],
        receipt=bridge._receipt(
            None, errors=[], issued_at=NOW,
            github_repository=harness["config"]["release_lease_issuer"]["github_repository"],
            dispatch_ref=harness["config"]["release_lease_issuer"].get("dispatch_ref", bridge.DEFAULT_DISPATCH_REF),
            dispatch_ref_sha=CANDIDATE_SHA,
        ),
        updated_at=NOW,
    )
    harness["status_path"].write_text(json.dumps(current_status), encoding="utf-8")

    dispatches: list[dict] = []
    assert _run(
        harness,
        lambda **kwargs: dispatches.append(kwargs),
        loader=lambda _: pytest.fail("mismatched lease recovery must not load signing key"),
    )
    assert dispatches == []

    # Verify unrelated lease was NOT revoked in GCS (exact ownership rule)
    record = harness["store"].get(mismatched_lease["lease_id"])
    assert record["state"] == "issued"

    # Verify task board state is blocked
    task_after = _read_status(harness)["tasks"][1]
    assert task_after[bridge.ISSUANCE_FIELD]["state"] == "blocked"
    assert any("does not match current request" in err for err in task_after[bridge.ISSUANCE_FIELD]["receipt"]["errors"])


def test_stale_cas_issuing_recovery_with_multiple_issued_leases_revokes_matching_and_blocks(harness: dict) -> None:
    """When multiple issued leases exist in GCS for a task, recovery revokes matching leases and blocks."""
    fp = bridge.request_fingerprint(TASK_ID, harness["request"])
    app_id = str(harness["request"].get("approval_id") or "")
    nonce_digest = bridge._safe_digest(harness["request"].get("nonce"))
    lease1 = build_lease(
        task_id=TASK_ID,
        release_id=str(harness["manifest"]["release_id"]),
        candidate_sha=CANDIDATE_SHA,
        manifest_digest=harness["manifest"]["manifest_digest"],
        target_environment="dev",
        allowed_action="deploy",
        private_key=harness["private_key"],
        ttl_seconds=300,
        issued_at=NOW,
        request_fingerprint=fp,
        approval_id=app_id,
        approval_nonce_digest=nonce_digest,
        github_repository=harness["config"]["release_lease_issuer"]["github_repository"],
        dispatch_ref=harness["config"]["release_lease_issuer"].get("dispatch_ref", bridge.DEFAULT_DISPATCH_REF),
        dispatch_ref_sha=CANDIDATE_SHA,
    )
    lease2 = build_lease(
        task_id=TASK_ID,
        release_id=str(harness["manifest"]["release_id"]),
        candidate_sha=CANDIDATE_SHA,
        manifest_digest=harness["manifest"]["manifest_digest"],
        target_environment="dev",
        allowed_action="deploy",
        private_key=harness["private_key"],
        ttl_seconds=300,
        issued_at=NOW,
        request_fingerprint=fp,
        approval_id=app_id,
        approval_nonce_digest=nonce_digest,
        github_repository=harness["config"]["release_lease_issuer"]["github_repository"],
        dispatch_ref=harness["config"]["release_lease_issuer"].get("dispatch_ref", bridge.DEFAULT_DISPATCH_REF),
        dispatch_ref_sha=CANDIDATE_SHA,
    )
    harness["store"].record_issued(lease1)
    harness["store"].record_issued(lease2)

    current_status = _read_status(harness)
    task = current_status["tasks"][1]
    task[bridge.ISSUANCE_FIELD] = bridge._issuance_record(
        state="issuing",
        task_id=TASK_ID,
        request=harness["request"],
        fingerprint=bridge.request_fingerprint(TASK_ID, harness["request"]),
        settings=harness["config"]["release_lease_issuer"],
        receipt=bridge._receipt(
            None, errors=[], issued_at=NOW,
            github_repository=harness["config"]["release_lease_issuer"]["github_repository"],
            dispatch_ref=harness["config"]["release_lease_issuer"].get("dispatch_ref", bridge.DEFAULT_DISPATCH_REF),
            dispatch_ref_sha=CANDIDATE_SHA,
        ),
        updated_at=NOW,
    )
    harness["status_path"].write_text(json.dumps(current_status), encoding="utf-8")

    dispatches: list[dict] = []
    assert _run(
        harness,
        lambda **kwargs: dispatches.append(kwargs),
        loader=lambda _: pytest.fail("multiple lease recovery must not load signing key"),
    )
    assert dispatches == []

    assert harness["store"].get(lease1["lease_id"])["state"] == "revoked"
    assert harness["store"].get(lease2["lease_id"])["state"] == "revoked"
    task_after = _read_status(harness)["tasks"][1]
    assert task_after[bridge.ISSUANCE_FIELD]["state"] == "blocked"
    assert any("multiple conflicting" in err for err in task_after[bridge.ISSUANCE_FIELD]["receipt"]["errors"])


def test_stale_cas_issuing_recovery_with_a_failed_dependency_keeps_the_lease_and_blocks(harness: dict) -> None:
    """When an issuing task's dependencies become incomplete, recovery blocks and leaves the lease to expire."""
    lease = build_lease(
        task_id=TASK_ID,
        release_id=str(harness["manifest"]["release_id"]),
        candidate_sha=CANDIDATE_SHA,
        manifest_digest=harness["manifest"]["manifest_digest"],
        target_environment="dev",
        allowed_action="deploy",
        private_key=harness["private_key"],
        ttl_seconds=300,
        issued_at=NOW,
        request_fingerprint=bridge.request_fingerprint(TASK_ID, harness["request"]),
        approval_id=str(harness["request"].get("approval_id") or ""),
        approval_nonce_digest=bridge._safe_digest(harness["request"].get("nonce")),
    )
    before = harness["store"].record_issued(lease)

    # Set dependency to in_progress (not done)
    _set_task_status(harness, DEPENDENCY_ID, "in_progress")
    current_status = _read_status(harness)
    task = current_status["tasks"][1]
    task[bridge.ISSUANCE_FIELD] = bridge._issuance_record(
        state="issuing",
        task_id=TASK_ID,
        request=harness["request"],
        fingerprint=bridge.request_fingerprint(TASK_ID, harness["request"]),
        settings=harness["config"]["release_lease_issuer"],
        receipt=bridge._receipt(
            None, errors=[], issued_at=NOW,
            github_repository=harness["config"]["release_lease_issuer"]["github_repository"],
            dispatch_ref=harness["config"]["release_lease_issuer"].get("dispatch_ref", bridge.DEFAULT_DISPATCH_REF),
            dispatch_ref_sha=CANDIDATE_SHA,
        ),
        updated_at=NOW,
    )
    harness["status_path"].write_text(json.dumps(current_status), encoding="utf-8")

    dispatches: list[dict] = []
    assert _run(
        harness,
        lambda **kwargs: dispatches.append(kwargs),
        loader=lambda _: pytest.fail("failed precondition recovery must not load signing key"),
    )
    assert dispatches == []

    assert harness["store"].get(lease["lease_id"]) == before
    task_after = _read_status(harness)["tasks"][1]
    assert task_after[bridge.ISSUANCE_FIELD]["state"] == "blocked"
    assert any("required dependency expected 'done'" in err for err in task_after[bridge.ISSUANCE_FIELD]["receipt"]["errors"])


def test_issuing_without_gcs_lease_terminates_blocked_without_loading_key(harness: dict) -> None:
    """When a task is in issuing state but no GCS lease exists, recovery terminates blocked without re-signing."""
    current_status = _read_status(harness)
    task = current_status["tasks"][1]
    task[bridge.ISSUANCE_FIELD] = bridge._issuance_record(
        state="issuing",
        task_id=TASK_ID,
        request=harness["request"],
        fingerprint=bridge.request_fingerprint(TASK_ID, harness["request"]),
        settings=harness["config"]["release_lease_issuer"],
        receipt=bridge._receipt(
            None, errors=[], issued_at=NOW,
            github_repository=harness["config"]["release_lease_issuer"]["github_repository"],
            dispatch_ref=harness["config"]["release_lease_issuer"].get("dispatch_ref", bridge.DEFAULT_DISPATCH_REF),
            dispatch_ref_sha=CANDIDATE_SHA,
        ),
        updated_at=NOW,
    )
    harness["status_path"].write_text(json.dumps(current_status), encoding="utf-8")

    dispatches: list[dict] = []
    assert _run(
        harness,
        lambda **kwargs: dispatches.append(kwargs),
        loader=lambda _: pytest.fail("absent GCS lease recovery must NOT load signing key"),
    )
    assert dispatches == []

    record = _read_status(harness)["tasks"][1][bridge.ISSUANCE_FIELD]
    assert record["state"] == "blocked"
    assert any("issuing reservation has no durable lease" in err for err in record["receipt"]["errors"])


def test_issuing_with_consumed_or_revoked_gcs_lease_terminates_blocked_without_loading_key(harness: dict) -> None:
    """When a task is in issuing state but the durable lease is consumed or revoked, recovery blocks without re-signing."""
    lease = build_lease(
        task_id=TASK_ID,
        release_id=str(harness["manifest"]["release_id"]),
        candidate_sha=CANDIDATE_SHA,
        manifest_digest=harness["manifest"]["manifest_digest"],
        target_environment="dev",
        allowed_action="deploy",
        private_key=harness["private_key"],
        ttl_seconds=300,
        issued_at=NOW,
        request_fingerprint=bridge.request_fingerprint(TASK_ID, harness["request"]),
        approval_id=str(harness["request"].get("approval_id") or ""),
        approval_nonce_digest=bridge._safe_digest(harness["request"].get("nonce")),
    )
    harness["store"].record_issued(lease)
    harness["store"].consume(lease, consumed_by="previous_runner")

    current_status = _read_status(harness)
    task = current_status["tasks"][1]
    task[bridge.ISSUANCE_FIELD] = bridge._issuance_record(
        state="issuing",
        task_id=TASK_ID,
        request=harness["request"],
        fingerprint=bridge.request_fingerprint(TASK_ID, harness["request"]),
        settings=harness["config"]["release_lease_issuer"],
        receipt=bridge._receipt(
            None, errors=[], issued_at=NOW,
            github_repository=harness["config"]["release_lease_issuer"]["github_repository"],
            dispatch_ref=harness["config"]["release_lease_issuer"].get("dispatch_ref", bridge.DEFAULT_DISPATCH_REF),
            dispatch_ref_sha=CANDIDATE_SHA,
        ),
        updated_at=NOW,
    )
    harness["status_path"].write_text(json.dumps(current_status), encoding="utf-8")

    dispatches: list[dict] = []
    assert _run(
        harness,
        lambda **kwargs: dispatches.append(kwargs),
        loader=lambda _: pytest.fail("consumed GCS lease recovery must NOT load signing key"),
    )
    assert dispatches == []

    record = _read_status(harness)["tasks"][1][bridge.ISSUANCE_FIELD]
    assert record["state"] == "blocked"
    assert any("issuing reservation has no active issued lease" in err for err in record["receipt"]["errors"])


def test_issuing_recovery_with_invalid_signature_blocks_and_does_not_dispatch(harness: dict) -> None:
    """An unverifiable signature blocks, and the unconfirmed lease is kept, not revoked."""
    lease = build_lease(
        task_id=TASK_ID,
        release_id=str(harness["manifest"]["release_id"]),
        candidate_sha=CANDIDATE_SHA,
        manifest_digest=harness["manifest"]["manifest_digest"],
        target_environment="dev",
        allowed_action="deploy",
        private_key=harness["private_key"],
        ttl_seconds=300,
        issued_at=NOW,
        request_fingerprint=bridge.request_fingerprint(TASK_ID, harness["request"]),
        approval_id=str(harness["request"].get("approval_id") or ""),
        approval_nonce_digest=bridge._safe_digest(harness["request"].get("nonce")),
    )
    # Corrupt signature value
    lease["signature"]["value"] = "0" * 128
    harness["store"].record_issued(lease)

    current_status = _read_status(harness)
    task = current_status["tasks"][1]
    task[bridge.ISSUANCE_FIELD] = bridge._issuance_record(
        state="issuing",
        task_id=TASK_ID,
        request=harness["request"],
        fingerprint=bridge.request_fingerprint(TASK_ID, harness["request"]),
        settings=harness["config"]["release_lease_issuer"],
        receipt=bridge._receipt(
            None, errors=[], issued_at=NOW,
            github_repository=harness["config"]["release_lease_issuer"]["github_repository"],
            dispatch_ref=harness["config"]["release_lease_issuer"].get("dispatch_ref", bridge.DEFAULT_DISPATCH_REF),
            dispatch_ref_sha=CANDIDATE_SHA,
        ),
        updated_at=NOW,
    )
    harness["status_path"].write_text(json.dumps(current_status), encoding="utf-8")

    dispatches: list[dict] = []
    assert _run(
        harness,
        lambda **kwargs: dispatches.append(kwargs),
        loader=lambda _: pytest.fail("invalid signature recovery must NOT load signing key"),
    )
    assert dispatches == []
    assert harness["store"].get(lease["lease_id"])["state"] == "issued"

    record = _read_status(harness)["tasks"][1][bridge.ISSUANCE_FIELD]
    assert record["state"] == "blocked"
    assert any("signature" in err for err in record["receipt"]["errors"])


def test_issuing_recovery_with_changed_approval_blocks_and_does_not_dispatch(harness: dict) -> None:
    """When a new approval ID/nonce is issued for the same deploy, recovery does not adopt or revoke the old lease."""
    old_request = copy.deepcopy(harness["request"])
    old_request["approval_id"] = "approval-old-001"
    old_request["nonce"] = "old-human-nonce-001"
    old_fp = bridge.request_fingerprint(TASK_ID, old_request)

    old_lease = build_lease(
        task_id=TASK_ID,
        release_id=str(harness["manifest"]["release_id"]),
        candidate_sha=CANDIDATE_SHA,
        manifest_digest=harness["manifest"]["manifest_digest"],
        target_environment="dev",
        allowed_action="deploy",
        private_key=harness["private_key"],
        ttl_seconds=300,
        issued_at=NOW,
        request_fingerprint=old_fp,
        approval_id="approval-old-001",
        approval_nonce_digest=bridge._safe_digest("old-human-nonce-001"),
    )
    harness["store"].record_issued(old_lease)

    # New approval request on identical deployment fields (same candidate_sha, manifest, env, action)
    new_request = copy.deepcopy(harness["request"])
    new_request["approval_id"] = "approval-new-002"
    new_request["nonce"] = "new-human-nonce-002"
    new_fp = bridge.request_fingerprint(TASK_ID, new_request)

    current_status = _read_status(harness)
    task = current_status["tasks"][1]
    task[bridge.REQUEST_FIELD] = new_request
    task[bridge.ISSUANCE_FIELD] = bridge._issuance_record(
        state="issuing",
        task_id=TASK_ID,
        request=new_request,
        fingerprint=new_fp,
        settings=harness["config"]["release_lease_issuer"],
        receipt=bridge._receipt(
            None, errors=[], issued_at=NOW,
            github_repository=harness["config"]["release_lease_issuer"]["github_repository"],
            dispatch_ref=harness["config"]["release_lease_issuer"].get("dispatch_ref", bridge.DEFAULT_DISPATCH_REF),
            dispatch_ref_sha=CANDIDATE_SHA,
        ),
        updated_at=NOW,
    )
    harness["status_path"].write_text(json.dumps(current_status), encoding="utf-8")

    dispatches: list[dict] = []
    assert _run(
        harness,
        lambda **kwargs: dispatches.append(kwargs),
        loader=lambda _: pytest.fail("changed approval must not load key for old lease"),
    )
    assert dispatches == []

    # Old lease must remain unmodified in store (not adopted, not revoked)
    stored_rec = harness["store"].get(old_lease["lease_id"])
    assert stored_rec["state"] == "issued"

    record = _read_status(harness)["tasks"][1][bridge.ISSUANCE_FIELD]
    assert record["state"] == "blocked"
    assert any("does not match current request" in err for err in record["receipt"]["errors"])


def test_issuing_recovery_with_ttl_delay_blocks_and_does_not_dispatch(harness: dict) -> None:
    """When TTL elapses between issuance and recovery, task is blocked without dispatch.

    Uses a 60-second lease issued at NOW. Recovery runs at NOW+120s (well past
    lease expiry). The pre-receipt-commit expiry recheck catches this and records
    a terminal blocked outcome. No signing key is loaded.
    """
    lease = build_lease(
        task_id=TASK_ID,
        release_id=str(harness["manifest"]["release_id"]),
        candidate_sha=CANDIDATE_SHA,
        manifest_digest=harness["manifest"]["manifest_digest"],
        target_environment="dev",
        allowed_action="deploy",
        private_key=harness["private_key"],
        ttl_seconds=60,
        issued_at=NOW,
        request_fingerprint=bridge.request_fingerprint(TASK_ID, harness["request"]),
        approval_id=str(harness["request"].get("approval_id") or ""),
        approval_nonce_digest=bridge._safe_digest(harness["request"].get("nonce")),
    )
    original = harness["store"].record_issued(lease)

    current_status = _read_status(harness)
    task = current_status["tasks"][1]
    task[bridge.ISSUANCE_FIELD] = bridge._issuance_record(
        state="issuing",
        task_id=TASK_ID,
        request=harness["request"],
        fingerprint=bridge.request_fingerprint(TASK_ID, harness["request"]),
        settings=harness["config"]["release_lease_issuer"],
        receipt=bridge._receipt(
            None, errors=[], issued_at=NOW,
            github_repository=harness["config"]["release_lease_issuer"]["github_repository"],
            dispatch_ref=harness["config"]["release_lease_issuer"].get("dispatch_ref", bridge.DEFAULT_DISPATCH_REF),
            dispatch_ref_sha=CANDIDATE_SHA,
        ),
        updated_at=NOW,
    )
    harness["status_path"].write_text(json.dumps(current_status), encoding="utf-8")

    later_now = NOW + timedelta(seconds=120)
    dispatches: list[dict] = []
    assert _run(
        harness,
        lambda **kwargs: dispatches.append(kwargs),
        loader=lambda _: pytest.fail("delayed TTL recovery must not load signing key"),
        now=later_now,
    )
    assert dispatches == []

    record = _read_status(harness)["tasks"][1][bridge.ISSUANCE_FIELD]
    assert record["state"] == "blocked"
    assert any("expired" in err for err in record["receipt"]["errors"])
    # The expired lease is left exactly as it was.
    assert harness["store"].get(lease["lease_id"]) == original


def test_revision_checking_writer_preserves_newer_status_on_bounded_retry(harness: dict) -> None:
    """A genuine revision CAS reload preserves a concurrent update on retry."""
    initial_status = _read_status(harness)
    initial_status["_status_write_revision"] = "revision-before-race"
    harness["status_path"].write_text(json.dumps(initial_status), encoding="utf-8")
    issued_attempts = 0
    concurrent_writer_ran = False
    dispatches: list[dict] = []

    def revision_checking_commit(config, candidate):
        nonlocal issued_attempts, concurrent_writer_ran
        disk = _read_status(harness)
        # A real CAS writer never repairs or merges a stale candidate.
        if candidate.get("_status_write_revision") != disk.get("_status_write_revision"):
            return False
        candidate_task = next(task for task in candidate["tasks"] if task["id"] == TASK_ID)
        issuance = candidate_task.get(bridge.ISSUANCE_FIELD, {})
        if issuance.get("state") == "issued" and issued_attempts == 0:
            issued_attempts += 1
            disk["_status_write_revision"] = "revision-after-concurrent-update"
            disk["tasks"][0]["notes"] = ["concurrent writer updated dependency"]
            disk["updated_at"] = "2026-09-28T04:00:00Z"
            harness["status_path"].write_text(json.dumps(disk), encoding="utf-8")
            concurrent_writer_ran = True
            # The candidate revision is now stale; reject it without repair.
            return False
        next_revision = f"revision-{uuid.uuid4().hex}"
        candidate["_status_write_revision"] = next_revision
        harness["status_path"].write_text(json.dumps(candidate), encoding="utf-8")
        return True

    harness["commit"] = revision_checking_commit
    assert _run(harness, lambda **kwargs: dispatches.append(kwargs))
    assert len(dispatches) == 1
    assert issued_attempts == 1
    assert concurrent_writer_ran

    status_final = _read_status(harness)
    assert status_final["tasks"][0]["notes"] == ["concurrent writer updated dependency"]
    assert status_final["tasks"][1][bridge.ISSUANCE_FIELD]["state"] == "dispatched"
    assert status_final["_status_write_revision"].startswith("revision-")


def test_second_cas_rejection_during_recovery_does_not_dispatch(harness: dict) -> None:
    """When recovery encounters a second CAS rejection on status commit, dispatch is prevented."""
    lease = build_lease(
        task_id=TASK_ID,
        release_id=str(harness["manifest"]["release_id"]),
        candidate_sha=CANDIDATE_SHA,
        manifest_digest=harness["manifest"]["manifest_digest"],
        target_environment="dev",
        allowed_action="deploy",
        private_key=harness["private_key"],
        ttl_seconds=300,
        issued_at=NOW,
        request_fingerprint=bridge.request_fingerprint(TASK_ID, harness["request"]),
        approval_id=str(harness["request"].get("approval_id") or ""),
        approval_nonce_digest=bridge._safe_digest(harness["request"].get("nonce")),
    )
    harness["store"].record_issued(lease)

    current_status = _read_status(harness)
    task = current_status["tasks"][1]
    task[bridge.ISSUANCE_FIELD] = bridge._issuance_record(
        state="issuing",
        task_id=TASK_ID,
        request=harness["request"],
        fingerprint=bridge.request_fingerprint(TASK_ID, harness["request"]),
        settings=harness["config"]["release_lease_issuer"],
        receipt=bridge._receipt(
            None, errors=[], issued_at=NOW,
            github_repository=harness["config"]["release_lease_issuer"]["github_repository"],
            dispatch_ref=harness["config"]["release_lease_issuer"].get("dispatch_ref", bridge.DEFAULT_DISPATCH_REF),
            dispatch_ref_sha=CANDIDATE_SHA,
        ),
        updated_at=NOW,
    )
    harness["status_path"].write_text(json.dumps(current_status), encoding="utf-8")

    def rejecting_commit(config, candidate):
        return False

    harness["commit"] = rejecting_commit
    dispatches: list[dict] = []
    assert not _run(harness, lambda **kwargs: dispatches.append(kwargs))
    assert dispatches == []

    # Durable lease in store must stay issued for future cycle retry
    assert harness["store"].get(lease["lease_id"])["state"] == "issued"


def test_eligibility_revoked_during_storage_revokes_lease_and_blocks(harness: dict) -> None:
    """When task eligibility is revoked during storage/ref-resolution, lease is revoked and task blocked.

    A ref-resolver callback simulates a concurrent writer changing the request
    status to 'revoked' on disk during the ref lookup. The post-storage
    precondition recheck reads the updated status and catches the revocation.
    """
    fp = bridge.request_fingerprint(TASK_ID, harness["request"])
    app_id = str(harness["request"].get("approval_id") or "")
    nonce_digest = bridge._safe_digest(harness["request"].get("nonce"))

    lease = build_lease(
        task_id=TASK_ID,
        release_id=str(harness["manifest"]["release_id"]),
        candidate_sha=CANDIDATE_SHA,
        manifest_digest=harness["manifest"]["manifest_digest"],
        target_environment="dev",
        allowed_action="deploy",
        private_key=harness["private_key"],
        ttl_seconds=300,
        issued_at=NOW,
        request_fingerprint=fp,
        approval_id=app_id,
        approval_nonce_digest=nonce_digest,
        github_repository=harness["config"]["release_lease_issuer"]["github_repository"],
        dispatch_ref=harness["config"]["release_lease_issuer"].get("dispatch_ref", bridge.DEFAULT_DISPATCH_REF),
        dispatch_ref_sha=CANDIDATE_SHA,
    )
    harness["store"].record_issued(lease)

    current_status = _read_status(harness)
    task = current_status["tasks"][1]
    task[bridge.ISSUANCE_FIELD] = bridge._issuance_record(
        state="issuing",
        task_id=TASK_ID,
        request=harness["request"],
        fingerprint=fp,
        settings=harness["config"]["release_lease_issuer"],
        receipt=bridge._receipt(
            None, errors=[], issued_at=NOW,
            github_repository=harness["config"]["release_lease_issuer"]["github_repository"],
            dispatch_ref=harness["config"]["release_lease_issuer"].get("dispatch_ref", bridge.DEFAULT_DISPATCH_REF),
            dispatch_ref_sha=CANDIDATE_SHA,
        ),
        updated_at=NOW,
    )
    # Request status is 'approved' at start — valid
    harness["status_path"].write_text(json.dumps(current_status), encoding="utf-8")

    resolver_calls = 0
    revocation_happened = False

    def revoking_ref_resolver(root, ref, *, repository=None):
        nonlocal resolver_calls, revocation_happened
        resolver_calls += 1
        if resolver_calls == 2:
            # Revoke after the first admission check, during final ref resolution.
            disk = json.loads(harness["status_path"].read_text(encoding="utf-8"))
            disk["tasks"][1][bridge.REQUEST_FIELD]["status"] = "revoked"
            disk["_status_write_revision"] = "concurrent-revocation"
            disk["tasks"][0]["notes"] = ["preserve concurrent update"]
            harness["status_path"].write_text(json.dumps(disk), encoding="utf-8")
            revocation_happened = True
        return harness["request"]["candidate_sha"]

    dispatches: list[dict] = []
    assert _run(
        harness,
        lambda **kwargs: dispatches.append(kwargs),
        ref_resolver=revoking_ref_resolver,
    )
    assert dispatches == []
    assert revocation_happened
    assert resolver_calls >= 2

    final_status = _read_status(harness)
    assert final_status["tasks"][0]["notes"] == ["preserve concurrent update"]
    assert final_status["tasks"][1][bridge.REQUEST_FIELD]["status"] == "revoked"
    record = final_status["tasks"][1][bridge.ISSUANCE_FIELD]
    assert record["state"] == "blocked"
    assert harness["store"].get(lease["lease_id"])["state"] == "revoked"


@pytest.mark.parametrize("changed_to, lease_state", [("revoked", "revoked"), ("withdrawn", "revoked"), ("on-hold", "issued"), (None, "issued")])
def test_cas_retry_revalidates_changed_approval_and_preserves_newer_state(
    harness: dict, changed_to: str | None, lease_state: str,
) -> None:
    """A CAS rejection cannot reach retry dispatch, and only a recorded withdrawal retires the lease."""
    initial = _read_status(harness)
    initial["_status_write_revision"] = "revision-before-race"
    harness["status_path"].write_text(json.dumps(initial), encoding="utf-8")
    issued_attempts = 0
    current_revision = {"value": "revision-before-race"}

    def revision_checking_commit(config, candidate):
        nonlocal issued_attempts
        disk = _read_status(harness)
        if candidate.get("_status_write_revision") != current_revision["value"]:
            return False
        candidate_task = next(task for task in candidate["tasks"] if task["id"] == TASK_ID)
        candidate_issuance = candidate_task.get(bridge.ISSUANCE_FIELD, {})
        if candidate_issuance.get("state") == "issued" and issued_attempts == 0:
            issued_attempts += 1
            disk["tasks"][1][bridge.REQUEST_FIELD]["status"] = changed_to
            disk["tasks"][0]["notes"] = ["concurrent canonical update"]
            disk["_status_write_revision"] = "revision-after-revocation"
            harness["status_path"].write_text(json.dumps(disk), encoding="utf-8")
            current_revision["value"] = "revision-after-revocation"
            return False
        next_revision = f"revision-{uuid.uuid4().hex}"
        candidate["_status_write_revision"] = next_revision
        harness["status_path"].write_text(json.dumps(candidate), encoding="utf-8")
        current_revision["value"] = next_revision
        return True

    harness["commit"] = revision_checking_commit
    dispatches: list[dict] = []
    loader_calls: list[str] = []

    def loader(reference: str):
        loader_calls.append(reference)
        return harness["private_key"]

    assert _run(harness, lambda **kwargs: dispatches.append(kwargs), loader=loader)
    final_status = _read_status(harness)
    record = final_status["tasks"][1][bridge.ISSUANCE_FIELD]
    assert dispatches == []
    assert issued_attempts == 1
    assert len(loader_calls) == 1
    assert final_status["tasks"][1][bridge.REQUEST_FIELD]["status"] == changed_to
    assert final_status["tasks"][0]["notes"] == ["concurrent canonical update"]
    assert final_status["_status_write_revision"] == current_revision["value"]
    assert record["state"] == "blocked"
    leases = harness["store"].find_leases_for_task(TASK_ID)
    assert len(leases) == 1
    assert leases[0]["state"] == lease_state


def test_state_store_list_or_read_failure_records_blocked_without_crashing_or_signing(
    harness: dict, monkeypatch: pytest.MonkeyPatch
) -> None:
    """When state store list/read raises LeaseStateError, process catches it and marks task blocked."""
    current_status = _read_status(harness)
    task = current_status["tasks"][1]
    task[bridge.ISSUANCE_FIELD] = bridge._issuance_record(
        state="issuing",
        task_id=TASK_ID,
        request=harness["request"],
        fingerprint=bridge.request_fingerprint(TASK_ID, harness["request"]),
        settings=harness["config"]["release_lease_issuer"],
        receipt=bridge._receipt(
            None, errors=[], issued_at=NOW,
            github_repository=harness["config"]["release_lease_issuer"]["github_repository"],
            dispatch_ref=harness["config"]["release_lease_issuer"].get("dispatch_ref", bridge.DEFAULT_DISPATCH_REF),
            dispatch_ref_sha=CANDIDATE_SHA,
        ),
        updated_at=NOW,
    )
    harness["status_path"].write_text(json.dumps(current_status), encoding="utf-8")

    def failing_list():
        raise LeaseStateError("GCS list_blobs permission denied")

    monkeypatch.setattr(harness["store"], "list_keyed_records", failing_list)

    dispatches: list[dict] = []
    assert _run(
        harness,
        lambda **kwargs: dispatches.append(kwargs),
        loader=lambda _: pytest.fail("storage lookup failure must not load signing key"),
    )
    assert dispatches == []

    record = _read_status(harness)["tasks"][1][bridge.ISSUANCE_FIELD]
    assert record["state"] == "blocked"
    assert any("durable lease state lookup failed" in err for err in record["receipt"]["errors"])


def test_malformed_verifier_errors_with_bearer_sentinels_never_leak_secrets(harness: dict) -> None:
    """Malformed verifier errors containing bearer sentinels are sanitized and never leak into status or activity log."""
    sentinel_algo = "BEARER_ALGO_TOKEN_SECRET_12345"
    sentinel_key = "BEARER_KEY_ID_SECRET_67890"

    lease = build_lease(
        task_id=TASK_ID,
        release_id=str(harness["manifest"]["release_id"]),
        candidate_sha=CANDIDATE_SHA,
        manifest_digest=harness["manifest"]["manifest_digest"],
        target_environment="dev",
        allowed_action="deploy",
        private_key=harness["private_key"],
        ttl_seconds=300,
        issued_at=NOW,
        request_fingerprint=bridge.request_fingerprint(TASK_ID, harness["request"]),
        approval_id=str(harness["request"].get("approval_id") or ""),
        approval_nonce_digest=bridge._safe_digest(harness["request"].get("nonce")),
    )
    # Inject bearer sentinels into signature block
    lease["signature"]["algorithm"] = sentinel_algo
    lease["signature"]["key_id"] = sentinel_key
    harness["store"].record_issued(lease)

    current_status = _read_status(harness)
    task = current_status["tasks"][1]
    task[bridge.ISSUANCE_FIELD] = bridge._issuance_record(
        state="issuing",
        task_id=TASK_ID,
        request=harness["request"],
        fingerprint=bridge.request_fingerprint(TASK_ID, harness["request"]),
        settings=harness["config"]["release_lease_issuer"],
        receipt=bridge._receipt(
            None, errors=[], issued_at=NOW,
            github_repository=harness["config"]["release_lease_issuer"]["github_repository"],
            dispatch_ref=harness["config"]["release_lease_issuer"].get("dispatch_ref", bridge.DEFAULT_DISPATCH_REF),
            dispatch_ref_sha=CANDIDATE_SHA,
        ),
        updated_at=NOW,
    )
    harness["status_path"].write_text(json.dumps(current_status), encoding="utf-8")

    dispatches: list[dict] = []
    assert _run(harness, lambda **kwargs: dispatches.append(kwargs))
    assert dispatches == []

    status_text = harness["status_path"].read_text(encoding="utf-8")
    activity_text = harness["activity_path"].read_text(encoding="utf-8")

    assert sentinel_algo not in status_text
    assert sentinel_algo not in activity_text
    assert sentinel_key not in status_text
    assert sentinel_key not in activity_text


def test_no_duplicate_sign_or_dispatch_on_recovery(harness: dict) -> None:
    """Reconciliation after a stale CAS never duplicates private key signing or dispatches twice."""
    key_loader_calls: list[str] = []
    dispatches: list[dict] = []
    attempt = 0

    def flaky_commit(config, candidate):
        nonlocal attempt
        if candidate["tasks"][1].get(bridge.ISSUANCE_FIELD, {}).get("state") == "issued":
            attempt += 1
            if attempt == 1:
                return False
        harness["status_path"].write_text(json.dumps(candidate), encoding="utf-8")
        return True

    harness["commit"] = flaky_commit

    def loader(ref):
        key_loader_calls.append(ref)
        return harness["private_key"]

    # Single cycle: signs key once, writes GCS, first 'issued' CAS fails,
    # bounded retry succeeds, dispatches within the same cycle.
    assert _run(harness, lambda **kwargs: dispatches.append(kwargs), loader=loader)
    assert len(key_loader_calls) == 1
    assert len(dispatches) == 1


def test_written_snapshot_with_failed_status_sync_still_issues_once(harness: dict) -> None:
    """The Supervisor commit returns False when only its status sync fails after the write landed."""
    key_loader_calls: list[str] = []
    dispatches: list[dict] = []

    def write_then_sync_timeout(config, candidate):
        harness["status_path"].write_text(json.dumps(candidate), encoding="utf-8")
        return False

    def loader(ref):
        key_loader_calls.append(ref)
        return harness["private_key"]

    harness["commit"] = write_then_sync_timeout
    assert _run(harness, lambda **kwargs: dispatches.append(kwargs), loader=loader)
    assert len(key_loader_calls) == 1
    assert len(dispatches) == 1
    record = _read_status(harness)["tasks"][1][bridge.ISSUANCE_FIELD]
    assert record["state"] == "dispatched"
    assert len(harness["store"].find_leases_for_task(TASK_ID)) == 1


def test_no_secret_or_bearer_material_in_logs_or_status(harness: dict) -> None:
    """Neither private key material nor raw bearer tokens/signatures appear in issuance receipts or logs."""
    dispatches: list[dict] = []
    assert _run(harness, lambda **kwargs: dispatches.append(kwargs))
    assert len(dispatches) == 1

    lease = dispatches[0]["lease"]
    sig_value = lease["signature"]["value"]
    raw_nonce = harness["request"]["nonce"]

    issuance_record = _read_status(harness)["tasks"][1][bridge.ISSUANCE_FIELD]
    serialized_issuance = json.dumps(issuance_record, sort_keys=True)
    activity_text = harness["activity_path"].read_text(encoding="utf-8")

    # Raw signature value must never appear in issuance record or activity log
    assert sig_value not in serialized_issuance
    assert sig_value not in activity_text

    # Raw human nonce must not appear in issuance record or activity log (only digest)
    assert raw_nonce not in serialized_issuance
    assert raw_nonce not in activity_text

    # Private key markers must never appear in status or activity log
    status_text = harness["status_path"].read_text(encoding="utf-8")
    assert "BEGIN PRIVATE KEY" not in status_text
    assert "BEGIN PRIVATE KEY" not in activity_text
    assert "BEGIN ED25519 PRIVATE KEY" not in status_text
    assert "BEGIN ED25519 PRIVATE KEY" not in activity_text



def test_revision_checking_writer_recovers_after_two_issued_cas_rejections(
    harness: dict,
) -> None:
    """Two true CAS rejections preserve newer data; recovery never re-signs."""
    key_loader_calls: list[str] = []
    dispatches: list[dict] = []
    issued_attempts = 0

    initial_status = _read_status(harness)
    initial_status["_status_write_revision"] = "revision-initial"
    harness["status_path"].write_text(json.dumps(initial_status), encoding="utf-8")

    def revision_checking_commit(config, candidate):
        nonlocal issued_attempts
        disk = _read_status(harness)
        # The writer accepts only the exact revision read by the caller and
        # never repairs or merges a stale candidate snapshot.
        if candidate.get("_status_write_revision") != disk.get("_status_write_revision"):
            return False
        candidate_task = next(task for task in candidate["tasks"] if task["id"] == TASK_ID)
        issuance = candidate_task.get(bridge.ISSUANCE_FIELD, {})
        if issuance.get("state") == "issued" and issued_attempts < 2:
            issued_attempts += 1
            disk["_status_write_revision"] = f"revision-concurrent-{issued_attempts}"
            disk["tasks"][0]["notes"] = [f"concurrent update {issued_attempts}"]
            disk["updated_at"] = f"2026-09-28T04:00:0{issued_attempts}Z"
            harness["status_path"].write_text(json.dumps(disk), encoding="utf-8")
            # This is the concurrent writer's commit. The candidate passed
            # the earlier compare but is now stale, so reject it.
            return False
        candidate["_status_write_revision"] = f"revision-accepted-{uuid.uuid4().hex}"
        harness["status_path"].write_text(json.dumps(candidate), encoding="utf-8")
        return True

    harness["commit"] = revision_checking_commit

    def tracking_loader(ref):
        key_loader_calls.append(ref)
        return harness["private_key"]

    # Cycle 1: one signature is durable, while both receipt CAS attempts lose
    # to newer canonical revisions.
    assert _run(harness, lambda **kwargs: dispatches.append(kwargs), loader=tracking_loader)
    assert len(key_loader_calls) == 1
    assert dispatches == []
    assert issued_attempts == 2

    leases = harness["store"].find_leases_for_task(TASK_ID)
    assert len(leases) == 1
    assert leases[0]["state"] == "issued"
    lease_id = leases[0]["lease_id"]

    # Cycle 2 proves exact-lease recovery without loading the signing key again.
    assert _run(
        harness,
        lambda **kwargs: dispatches.append(kwargs),
        loader=lambda _: pytest.fail("recovery must not reload the signing key"),
    )
    assert len(dispatches) == 1
    assert len(key_loader_calls) == 1
    assert dispatches[0]["lease"]["lease_id"] == lease_id

    status_final = _read_status(harness)
    record = status_final["tasks"][1][bridge.ISSUANCE_FIELD]
    assert record["state"] == "dispatched"
    assert record["dispatch"] == "accepted"
    assert status_final["tasks"][0]["notes"] == ["concurrent update 2"]
    assert status_final["_status_write_revision"].startswith("revision-accepted-")

    serialized_record = json.dumps(record)
    activity_text = harness["activity_path"].read_text(encoding="utf-8")
    status_text = harness["status_path"].read_text(encoding="utf-8")
    assert harness["request"]["nonce"] not in serialized_record
    assert harness["request"]["nonce"] not in activity_text
    assert "BEGIN PRIVATE KEY" not in status_text
    assert "BEGIN PRIVATE KEY" not in activity_text


@pytest.mark.parametrize("phase", ["cas", "post_sync"])
@pytest.mark.parametrize("input_change", ["no_go", "manifest", "build_binding"])
def test_release_inputs_are_reloaded_after_cas_and_sync_callbacks(
    harness: dict, phase: str, input_change: str
) -> None:
    """Fresh inputs refuse stale retry/dispatch admission; none of them revokes the lease."""
    initial_status = _read_status(harness)
    initial_status["_status_write_revision"] = "revision-before-input-change"
    harness["status_path"].write_text(json.dumps(initial_status), encoding="utf-8")
    issued_attempts = 0
    dispatches: list[dict] = []
    key_loader_calls: list[str] = []

    def mutate_release_inputs() -> None:
        registry_path = harness["root"] / "docs/evidence/gates/RELEASE_GATE_REGISTRY.json"
        manifest_path = harness["root"] / "docs/evidence/gates/RELEASE_MANIFEST.json"
        registry = json.loads(registry_path.read_text(encoding="utf-8"))
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        if input_change == "no_go":
            registry["release"]["decision"] = "no-go"
        elif input_change == "manifest":
            manifest["components"]["api"]["image"] = "ghcr.io/example/api@sha256:" + "f" * 64
            manifest["manifest_digest"] = compute_manifest_digest(manifest)
        else:
            registry["candidate_rebind"]["build_run"]["run_id"] = int(RUN_ID) + 1
        registry_path.write_text(json.dumps(registry), encoding="utf-8")
        manifest_path.write_text(json.dumps(manifest), encoding="utf-8")

    def revision_checking_commit(config, candidate):
        nonlocal issued_attempts
        disk = _read_status(harness)
        if candidate.get("_status_write_revision") != disk.get("_status_write_revision"):
            return False
        candidate_task = next(task for task in candidate["tasks"] if task["id"] == TASK_ID)
        issuance = candidate_task.get(bridge.ISSUANCE_FIELD, {})
        if issuance.get("state") == "issued":
            issued_attempts += 1
            if phase == "cas" and issued_attempts == 1:
                disk["_status_write_revision"] = "revision-after-issued-cas-race"
                disk["tasks"][0]["notes"] = ["preserve concurrent writer"]
                harness["status_path"].write_text(json.dumps(disk), encoding="utf-8")
                mutate_release_inputs()
                return False
        candidate["_status_write_revision"] = f"revision-accepted-{uuid.uuid4().hex}"
        harness["status_path"].write_text(json.dumps(candidate), encoding="utf-8")
        if phase == "post_sync" and issuance.get("state") == "issued" and issued_attempts == 1:
            mutate_release_inputs()
        return True

    harness["commit"] = revision_checking_commit

    def tracking_loader(ref):
        key_loader_calls.append(ref)
        return harness["private_key"]

    assert _run(harness, lambda **kwargs: dispatches.append(kwargs), loader=tracking_loader)
    assert dispatches == []
    assert len(key_loader_calls) == 1
    assert issued_attempts == 1

    final_status = _read_status(harness)
    record = final_status["tasks"][1][bridge.ISSUANCE_FIELD]
    assert record["state"] == "blocked"
    assert harness["store"].find_leases_for_task(TASK_ID)[0]["state"] == "issued"
    if phase == "cas":
        assert final_status["tasks"][0]["notes"] == ["preserve concurrent writer"]
        assert final_status["_status_write_revision"].startswith("revision-accepted-")
    else:
        assert "_status_write_revision" in final_status


def test_request_expiry_during_final_ref_validation_blocks_without_dispatch(
    harness: dict,
) -> None:
    """A live clock catches request expiry caused by the final ref callback."""
    fingerprint = bridge.request_fingerprint(TASK_ID, harness["request"])
    lease = build_lease(
        task_id=TASK_ID,
        release_id=str(harness["manifest"]["release_id"]),
        candidate_sha=CANDIDATE_SHA,
        manifest_digest=harness["manifest"]["manifest_digest"],
        target_environment="dev",
        allowed_action="deploy",
        private_key=harness["private_key"],
        ttl_seconds=300,
        issued_at=NOW,
        request_fingerprint=fingerprint,
        approval_id=str(harness["request"]["approval_id"]),
        approval_nonce_digest=bridge._safe_digest(harness["request"]["nonce"]),
        github_repository=harness["config"]["release_lease_issuer"]["github_repository"],
        dispatch_ref=harness["config"]["release_lease_issuer"].get("dispatch_ref", bridge.DEFAULT_DISPATCH_REF),
        dispatch_ref_sha=CANDIDATE_SHA,
    )
    original = harness["store"].record_issued(lease)
    status = _read_status(harness)
    status["tasks"][1][bridge.ISSUANCE_FIELD] = bridge._issuance_record(
        state="issuing",
        task_id=TASK_ID,
        request=harness["request"],
        fingerprint=fingerprint,
        settings=harness["config"]["release_lease_issuer"],
        receipt=bridge._receipt(
            None, errors=[], issued_at=NOW,
            github_repository=harness["config"]["release_lease_issuer"]["github_repository"],
            dispatch_ref=harness["config"]["release_lease_issuer"].get("dispatch_ref", bridge.DEFAULT_DISPATCH_REF),
            dispatch_ref_sha=CANDIDATE_SHA,
        ),
        updated_at=NOW,
    )
    harness["status_path"].write_text(json.dumps(status), encoding="utf-8")

    clock_now = [NOW]
    resolver_calls = 0

    def advancing_ref_resolver(root, ref, *, repository=None):
        nonlocal resolver_calls
        resolver_calls += 1
        if resolver_calls == 2:
            clock_now[0] = NOW + timedelta(minutes=5, seconds=1)
        return CANDIDATE_SHA

    dispatches: list[dict] = []
    assert _run(
        harness,
        lambda **kwargs: dispatches.append(kwargs),
        ref_resolver=advancing_ref_resolver,
        clock=lambda: clock_now[0],
    )
    assert resolver_calls >= 2
    assert dispatches == []
    record = _read_status(harness)["tasks"][1][bridge.ISSUANCE_FIELD]
    assert record["state"] == "blocked"
    assert any("expired" in error for error in record["receipt"]["errors"])
    assert harness["store"].get(lease["lease_id"]) == original


def test_request_expiry_during_commit_sync_blocks_dispatch(harness: dict) -> None:
    """A slow canonical sync that crosses request expiry cannot dispatch."""
    clock_now = [NOW]
    base_commit = harness["commit"]

    def expiring_commit(config, candidate):
        result = base_commit(config, candidate)
        task = next(task for task in candidate["tasks"] if task["id"] == TASK_ID)
        issuance = task.get(bridge.ISSUANCE_FIELD, {})
        if issuance.get("state") == "issued" and result:
            clock_now[0] = NOW + timedelta(minutes=5, seconds=1)
        return result

    harness["commit"] = expiring_commit
    dispatches: list[dict] = []
    assert _run(harness, lambda **kwargs: dispatches.append(kwargs), clock=lambda: clock_now[0])
    assert dispatches == []
    record = _read_status(harness)["tasks"][1][bridge.ISSUANCE_FIELD]
    assert record["state"] == "expired_before_dispatch"
    assert record["receipt"]["admitted"] is False and "release request or lease expired" in record["receipt"]["errors"]
    assert harness["store"].get(record["receipt"]["lease_id"])["state"] == "issued"


def test_unknown_diagnostic_maps_to_fixed_safe_message() -> None:
    """Unrecognized non-hex bearer text is never copied or truncated into a receipt."""
    sentinel = "Bearer.NonHexSecret!_short"
    sanitized = bridge._sanitize_errors([f"provider response contained {sentinel}"])
    assert sanitized == ["lease validation failed"]
    assert sentinel not in json.dumps(bridge._receipt(None, errors=[f"error {sentinel}"], issued_at=NOW))


def test_schema_version_bearing_signature_value_is_sanitized(
    harness: dict,
) -> None:
    """A stored lease with schema_version set to a 128-char hex signature value has its error sanitized.

    The raw hex value must never appear in status or activity logs.
    """
    fp = bridge.request_fingerprint(TASK_ID, harness["request"])
    fake_sig_value = "a1" * 64  # 128-char hex, looks like a signature value

    lease = build_lease(
        task_id=TASK_ID,
        release_id=str(harness["manifest"]["release_id"]),
        candidate_sha=CANDIDATE_SHA,
        manifest_digest=harness["manifest"]["manifest_digest"],
        target_environment="dev",
        allowed_action="deploy",
        private_key=harness["private_key"],
        ttl_seconds=300,
        issued_at=NOW,
        request_fingerprint=fp,
        approval_id=str(harness["request"].get("approval_id") or ""),
        approval_nonce_digest=bridge._safe_digest(harness["request"].get("nonce")),
    )
    # Tamper: set schema_version to the signature value
    lease["schema_version"] = fake_sig_value
    harness["store"].record_issued(lease)

    current_status = _read_status(harness)
    task = current_status["tasks"][1]
    task[bridge.ISSUANCE_FIELD] = bridge._issuance_record(
        state="issuing",
        task_id=TASK_ID,
        request=harness["request"],
        fingerprint=fp,
        settings=harness["config"]["release_lease_issuer"],
        receipt=bridge._receipt(
            None, errors=[], issued_at=NOW,
            github_repository=harness["config"]["release_lease_issuer"]["github_repository"],
            dispatch_ref=harness["config"]["release_lease_issuer"].get("dispatch_ref", bridge.DEFAULT_DISPATCH_REF),
            dispatch_ref_sha=CANDIDATE_SHA,
        ),
        updated_at=NOW,
    )
    harness["status_path"].write_text(json.dumps(current_status), encoding="utf-8")

    dispatches: list[dict] = []
    assert _run(harness, lambda **kwargs: dispatches.append(kwargs))
    assert dispatches == []

    status_text = harness["status_path"].read_text(encoding="utf-8")
    activity_text = harness["activity_path"].read_text(encoding="utf-8")

    # The 128-char hex signature value must not appear in status or activity
    assert fake_sig_value not in status_text
    assert fake_sig_value not in activity_text

    record = _read_status(harness)["tasks"][1][bridge.ISSUANCE_FIELD]
    assert record["state"] == "blocked"


def test_durable_state_lookup_error_uses_safe_sentinel_not_raw_exception(
    harness: dict, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """When _state_errors catches a LeaseStateError, the error message is a safe sentinel.

    The raw exception text (which could contain storage paths, credentials, or
    infrastructure details) must never appear in the receipt errors.
    """
    secret_path = "gs://secret-bucket-name/secret-prefix/lease-data"
    raw_exception_text = f"Permission denied reading {secret_path}: IAM role missing"

    current_status = _read_status(harness)
    task = current_status["tasks"][1]
    task[bridge.ISSUANCE_FIELD] = bridge._issuance_record(
        state="issuing",
        task_id=TASK_ID,
        request=harness["request"],
        fingerprint=bridge.request_fingerprint(TASK_ID, harness["request"]),
        settings=harness["config"]["release_lease_issuer"],
        receipt=bridge._receipt(
            None, errors=[], issued_at=NOW,
            github_repository=harness["config"]["release_lease_issuer"]["github_repository"],
            dispatch_ref=harness["config"]["release_lease_issuer"].get("dispatch_ref", bridge.DEFAULT_DISPATCH_REF),
            dispatch_ref_sha=CANDIDATE_SHA,
        ),
        updated_at=NOW,
    )
    harness["status_path"].write_text(json.dumps(current_status), encoding="utf-8")

    def failing_list():
        raise LeaseStateError(raw_exception_text)

    monkeypatch.setattr(harness["store"], "list_keyed_records", failing_list)

    dispatches: list[dict] = []
    assert _run(
        harness,
        lambda **kwargs: dispatches.append(kwargs),
        loader=lambda _: pytest.fail("storage failure must not load signing key"),
    )
    assert dispatches == []

    status_text = harness["status_path"].read_text(encoding="utf-8")
    activity_text = harness["activity_path"].read_text(encoding="utf-8")

    # Raw exception details must not appear
    assert secret_path not in status_text
    assert secret_path not in activity_text
    assert "IAM role missing" not in status_text
    assert "IAM role missing" not in activity_text

    record = _read_status(harness)["tasks"][1][bridge.ISSUANCE_FIELD]
    assert record["state"] == "blocked"
    # Should use safe sentinel message
    assert any("durable lease state lookup failed" in err for err in record["receipt"]["errors"])


# JSON can carry a lone surrogate that has no UTF-8 encoding, so a stored lease
# holding one has no canonical signed bytes at all.
_UNENCODABLE = "test-only-unencodable-\ud800"
_EXPIRY_BOUNDARY = {
    "before_expiry": timedelta(microseconds=-1),
    "at_expiry": timedelta(0),
    "after_expiry": timedelta(microseconds=1),
}
# Correctly signed windows that the canonical lease rules cannot place in time.
_SIGNED_BAD_WINDOWS = {
    "naive_issued": {"issued_at": NOW.replace(tzinfo=None).isoformat()},
    "naive_expires": {"expires_at": (NOW + timedelta(minutes=5)).replace(tzinfo=None).isoformat()},
    "naive_window": {
        "issued_at": NOW.replace(tzinfo=None).isoformat(),
        "expires_at": (NOW + timedelta(minutes=5)).replace(tzinfo=None).isoformat(),
    },
    "numeric_expires": {"expires_at": 1},
    "overflow_issued": {"issued_at": "0001-01-01T00:00:00+14:00"},
    "overflow_expires": {"expires_at": "9999-12-31T23:59:59-14:00"},
}


@pytest.mark.parametrize(
    "condition, expected",
    [
        ("expired", None),
        ("expired_recovery", None),
        ("missing_key", "lease reconciliation verification material is unavailable"),
        ("invalid_key", "lease reconciliation verification material is unavailable"),
        ("wrong_key", "historical lease signature cannot be verified"),
        ("bad_signature", "historical lease signature cannot be verified"),
        ("bad_timestamp", "historical lease timestamps cannot establish expiry"),
        ("reversed_window", "historical lease timestamps cannot establish expiry"),
        ("active", "another approval has an active durable lease"),
        ("unknown_state", "durable lease state is unknown"),
        ("malformed_state", "durable lease state is unknown"),
        ("missing_state", "durable lease state is unknown"),
        ("noncanonical_expired_state", "durable lease state is unknown"),
        ("noncanonical_expired_state_active", "durable lease state is unknown"),
        ("before_expiry", "another approval has an active durable lease"),
        ("at_expiry", None),
        ("after_expiry", None),
        ("naive_issued", "historical lease timestamps cannot establish expiry"),
        ("naive_expires", "historical lease timestamps cannot establish expiry"),
        ("naive_window", "historical lease timestamps cannot establish expiry"),
        ("numeric_expires", "historical lease timestamps cannot establish expiry"),
        ("overflow_issued", "historical lease timestamps cannot establish expiry"),
        ("overflow_expires", "historical lease timestamps cannot establish expiry"),
        ("unencodable_field", "historical lease signature cannot be verified"),
        ("non_hex_signature_value", "historical lease signature cannot be verified"),
        ("non_object_signature", "historical lease signature cannot be verified"),
        ("not_before_within", "another approval has an active durable lease"),
        ("not_before_equal", "another approval has an active durable lease"),
        ("not_before_exceeded", "historical lease validity window is invalid"),
        ("max_ttl_within_active", "another approval has an active durable lease"),
        ("max_ttl_equal_active", "another approval has an active durable lease"),
        ("max_ttl_exceeded_active", "historical lease validity window is invalid"),
        ("max_ttl_within_expired", None),
        ("max_ttl_equal_expired", None),
        ("max_ttl_exceeded_expired", "historical lease validity window is invalid"),
        ("missing_lease", "historical durable lease record is malformed or inconsistent"),
        ("non_object_lease_str", "historical durable lease record is malformed or inconsistent"),
        ("non_object_lease_list", "historical durable lease record is malformed or inconsistent"),
        ("non_object_lease_none", "historical durable lease record is malformed or inconsistent"),
        ("identity_mismatch_task_id_unsigned", "historical lease signature cannot be verified"),
        ("identity_mismatch_task_id_signed", "historical durable lease record is malformed or inconsistent"),
        ("identity_mismatch_lease_id_signed", "historical durable lease record is malformed or inconsistent"),
        ("identity_mismatch_record_lease_id", "historical durable lease record is malformed or inconsistent"),
        ("identity_mismatch_approval_signed", "historical durable lease record is malformed or inconsistent"),
        ("identity_mismatch_task_id_missing_key", "lease reconciliation verification material is unavailable"),
        ("unknown_state_missing_lease", "durable lease state is unknown"),
        ("consumed_intact", None),
        ("revoked_intact", None),
        ("consumed_bad_signature", "historical lease signature cannot be verified"),
        ("revoked_bad_signature", "historical lease signature cannot be verified"),
        ("consumed_non_hex_signature", "historical lease signature cannot be verified"),
        ("revoked_non_hex_signature", "historical lease signature cannot be verified"),
        ("consumed_non_object_signature", "historical lease signature cannot be verified"),
        ("revoked_non_object_signature", "historical lease signature cannot be verified"),
        ("consumed_missing_key", "lease reconciliation verification material is unavailable"),
        ("revoked_missing_key", "lease reconciliation verification material is unavailable"),
        ("consumed_wrong_key", "historical lease signature cannot be verified"),
        ("revoked_wrong_key", "historical lease signature cannot be verified"),
        ("consumed_resigned_nonce_mismatch", "historical durable lease record is malformed or inconsistent"),
        ("revoked_resigned_nonce_mismatch", "historical durable lease record is malformed or inconsistent"),
        ("issued_resigned_expiry_mismatch", "historical durable lease record is malformed or inconsistent"),
        ("consumed_missing_lease", "historical durable lease record is malformed or inconsistent"),
        ("missing_record", "historical durable lease record is malformed or inconsistent"),
        ("consumed_only_state_flipped", "historical durable lease record is malformed or inconsistent"),
        ("consumed_null_at", "historical durable lease record is malformed or inconsistent"),
        ("consumed_missing_at", "historical durable lease record is malformed or inconsistent"),
        ("consumed_naive_at", "historical durable lease record is malformed or inconsistent"),
        ("consumed_invalid_at", "historical durable lease record is malformed or inconsistent"),
        ("consumed_overflow_at", "historical durable lease record is malformed or inconsistent"),
        ("consumed_null_by", "historical durable lease record is malformed or inconsistent"),
        ("consumed_blank_by", "historical durable lease record is malformed or inconsistent"),
        ("consumed_missing_by", "historical durable lease record is malformed or inconsistent"),
        ("consumed_with_revoked_fields", "historical durable lease record is malformed or inconsistent"),
        ("consumed_missing_issued_by", "historical durable lease record is malformed or inconsistent"),
        ("consumed_missing_record_approval_id", "historical durable lease record is malformed or inconsistent"),
        ("revoked_only_state_flipped", "historical durable lease record is malformed or inconsistent"),
        ("revoked_null_at", "historical durable lease record is malformed or inconsistent"),
        ("revoked_missing_at", "historical durable lease record is malformed or inconsistent"),
        ("revoked_naive_at", "historical durable lease record is malformed or inconsistent"),
        ("revoked_invalid_at", "historical durable lease record is malformed or inconsistent"),
        ("revoked_overflow_at", "historical durable lease record is malformed or inconsistent"),
        ("revoked_null_reason", "historical durable lease record is malformed or inconsistent"),
        ("revoked_blank_reason", "historical durable lease record is malformed or inconsistent"),
        ("revoked_missing_reason", "historical durable lease record is malformed or inconsistent"),
        ("revoked_with_consumed_fields", "historical durable lease record is malformed or inconsistent"),
    ],
)
def test_default_entry_new_approval_after_dispatched_history(
    harness: dict, default_entry: dict, monkeypatch: pytest.MonkeyPatch,
    condition: str, expected: str | None,
) -> None:
    """No injected verifier: the configured public-key source must work across cycles."""
    run = default_entry["run"]
    assert run()
    old_lease = default_entry["dispatched"][0]
    old_issuance = _read_status(harness)["tasks"][1][bridge.ISSUANCE_FIELD]
    assert old_issuance["state"] == "dispatched"
    assert not run()
    assert default_entry["calls"] == ["secret", "dispatch"]

    later = NOW + timedelta(minutes=6)
    old_issued = datetime.fromisoformat(old_lease["issued_at"])
    old_expiry = datetime.fromisoformat(old_lease["expires_at"])
    if condition in {"active", "noncanonical_expired_state_active"}:
        later = NOW + timedelta(minutes=1)
    elif condition in _EXPIRY_BOUNDARY:
        later = old_expiry + _EXPIRY_BOUNDARY[condition]
    elif condition in {
        "max_ttl_within_active", "max_ttl_equal_active", "max_ttl_exceeded_active",
        "max_ttl_within_expired", "max_ttl_equal_expired", "max_ttl_exceeded_expired",
    }:
        ttl_offset = (
            timedelta(microseconds=-1) if "_within_" in condition
            else timedelta(0) if "_equal_" in condition
            else timedelta(microseconds=1)
        )
        old_expiry = old_issued + timedelta(seconds=MAX_TTL_SECONDS) + ttl_offset
        # A window ends at its expires_at, so the last active instant is just before it.
        later = old_expiry + timedelta(microseconds=1 if condition.endswith("_expired") else -1)
    if condition in {"missing_key", "identity_mismatch_task_id_missing_key", "consumed_missing_key", "revoked_missing_key"}:
        monkeypatch.delenv("ODP_RELEASE_LEASE_PUBLIC_KEY")
    elif condition == "invalid_key":
        monkeypatch.setenv("ODP_RELEASE_LEASE_PUBLIC_KEY", "invalid-test-public-key")
    elif condition in {"wrong_key", "consumed_wrong_key", "revoked_wrong_key"}:
        _, other_public = generate_keypair()
        monkeypatch.setenv("ODP_RELEASE_LEASE_PUBLIC_KEY", other_public.decode())

    other_task_lease, other_task_snapshot = _record_other_task_lease(harness, issued_at=later)
    v20_conditions = {
        "missing_lease", "non_object_lease_str", "non_object_lease_list", "non_object_lease_none",
        "identity_mismatch_task_id_unsigned", "identity_mismatch_task_id_signed",
        "identity_mismatch_lease_id_signed", "identity_mismatch_record_lease_id",
        "identity_mismatch_approval_signed", "identity_mismatch_task_id_missing_key",
        "unknown_state_missing_lease", "consumed_intact", "revoked_intact", "consumed_missing_lease",
        "consumed_bad_signature", "revoked_bad_signature",
        "consumed_non_hex_signature", "revoked_non_hex_signature",
        "consumed_non_object_signature", "revoked_non_object_signature",
        "consumed_missing_key", "revoked_missing_key",
        "consumed_wrong_key", "revoked_wrong_key",
        "consumed_resigned_nonce_mismatch", "revoked_resigned_nonce_mismatch",
        "issued_resigned_expiry_mismatch",
        "missing_record",
        "consumed_only_state_flipped", "consumed_null_at", "consumed_missing_at",
        "consumed_naive_at", "consumed_invalid_at", "consumed_overflow_at",
        "consumed_null_by", "consumed_blank_by", "consumed_missing_by",
        "consumed_with_revoked_fields", "consumed_missing_issued_by",
        "consumed_missing_record_approval_id",
        "revoked_only_state_flipped", "revoked_null_at", "revoked_missing_at",
        "revoked_naive_at", "revoked_invalid_at", "revoked_overflow_at",
        "revoked_null_reason", "revoked_blank_reason", "revoked_missing_reason",
        "revoked_with_consumed_fields",
    }
    resigned_window_conditions = {
        "bad_timestamp", "reversed_window",
        "not_before_within", "not_before_equal", "not_before_exceeded",
        "max_ttl_within_active", "max_ttl_equal_active", "max_ttl_exceeded_active",
        "max_ttl_within_expired", "max_ttl_equal_expired", "max_ttl_exceeded_expired",
    } | set(_SIGNED_BAD_WINDOWS)
    if condition in v20_conditions:
        prior = _mutate_historical_record(harness, old_lease, condition)
        prior_snapshot = copy.deepcopy(prior)
    else:
        prior = harness["store"].get(old_lease["lease_id"])
        if condition == "bad_signature":
            prior["lease"]["signature"]["value"] = "00" * 64
        elif condition == "non_hex_signature_value":
            prior["lease"]["signature"]["value"] = "test-only-not-hex-zzz"
        elif condition == "non_object_signature":
            prior["lease"]["signature"] = "test-only-raw-sig-block"
        elif condition in {"bad_timestamp", "reversed_window"}:
            prior["lease"]["expires_at"] = (
                "test-only-invalid-time" if condition == "bad_timestamp" else old_lease["issued_at"]
            )
            # Sign deliberately malformed test timestamps so this reaches the time
            # check rather than being rejected earlier by signature verification.
            prior["lease"]["signature"] = sign_lease(prior["lease"], private_key=harness["private_key"])
        elif condition in {"not_before_within", "not_before_equal", "not_before_exceeded"}:
            skew_offset = (
                timedelta(microseconds=-1) if condition.endswith("_within")
                else timedelta(0) if condition.endswith("_equal")
                else timedelta(microseconds=1)
            )
            prior["lease"]["issued_at"] = (
                later + timedelta(seconds=NOT_BEFORE_SKEW_SECONDS) + skew_offset
            ).isoformat()
            prior["lease"]["expires_at"] = (later + timedelta(minutes=5)).isoformat()
            prior["lease"]["signature"] = sign_lease(prior["lease"], private_key=harness["private_key"])
        elif condition in {
            "max_ttl_within_active", "max_ttl_equal_active", "max_ttl_exceeded_active",
            "max_ttl_within_expired", "max_ttl_equal_expired", "max_ttl_exceeded_expired",
        }:
            prior["lease"]["expires_at"] = old_expiry.isoformat()
            prior["lease"]["signature"] = sign_lease(prior["lease"], private_key=harness["private_key"])
        elif condition in _SIGNED_BAD_WINDOWS:
            prior["lease"].update(_SIGNED_BAD_WINDOWS[condition])
            prior["lease"]["signature"] = sign_lease(prior["lease"], private_key=harness["private_key"])
        elif condition == "unencodable_field":
            prior["lease"]["release_id"] = _UNENCODABLE
        elif condition.startswith("noncanonical_expired_state"):
            prior["state"] = "expired"
        elif condition == "unknown_state":
            prior["state"] = "test-only-unknown-state"
        elif condition == "malformed_state":
            prior["state"] = {"test-only-unknown-state": True}
        elif condition == "missing_state":
            prior.pop("state")
        if condition in resigned_window_conditions:
            prior["issued_at"] = prior["lease"]["issued_at"]
            prior["expires_at"] = prior["lease"]["expires_at"]
            old_issuance = _sync_prior_issuance_receipt(harness, prior["lease"], prior_record=prior)
        harness["store"]._path(old_lease["lease_id"]).write_text(json.dumps(prior), encoding="utf-8")
        prior_snapshot = copy.deepcopy(prior)

    fresh = dict(
        harness["request"], approval_id="approval-second-cycle", nonce="second-cycle-nonce",
        approved_at=later.isoformat(), expires_at=(later + timedelta(minutes=5)).isoformat(),
    )
    _set_request(harness, fresh)
    if condition == "expired_recovery":
        assert run(now=later, commit=default_entry["interrupt_receipt"])
        assert _read_status(harness)["tasks"][1][bridge.ISSUANCE_FIELD]["state"] == "issuing"
        assert default_entry["calls"] == ["secret", "dispatch", "secret"]
    assert run(now=later)
    task = _read_status(harness)["tasks"][1]
    record = task[bridge.ISSUANCE_FIELD]
    assert task[bridge.ISSUANCE_HISTORY_FIELD] == [old_issuance]
    assert harness["store"].get(old_lease["lease_id"]) == prior_snapshot
    assert harness["store"].get(other_task_lease["lease_id"]) == other_task_snapshot
    if expected is None:
        assert record["state"] == "dispatched"
        assert record["approval_id"] == "approval-second-cycle"
        assert len(default_entry["dispatched"]) == 2
        assert default_entry["dispatched"][1]["lease_id"] != old_lease["lease_id"]
        assert default_entry["calls"] == ["secret", "dispatch", "secret", "dispatch"]
    else:
        assert record["state"] == "blocked"
        assert record["receipt"]["errors"] == [expected]
        assert default_entry["calls"] == ["secret", "dispatch"]
        assert len(harness["store"].list_records()) == (1 if condition == "missing_record" else 2)
        public_output = json.dumps(record) + harness["activity_path"].read_text()
        assert old_lease["signature"]["value"] not in public_output
        assert "test-only-" not in public_output
    before = harness["status_path"].read_bytes(), harness["activity_path"].read_bytes()
    # Even restoring material does not retry a blocked fingerprint.
    monkeypatch.setenv("ODP_RELEASE_LEASE_PUBLIC_KEY", harness["public_pem"].decode())
    assert not run(now=later)
    assert before == (harness["status_path"].read_bytes(), harness["activity_path"].read_bytes())
    assert harness["store"].get(other_task_lease["lease_id"]) == other_task_snapshot


_CONFLICT = "current approval durable lease reconciliation conflict"
_BAD_SIGNATURE = "lease signature does not verify against the configured public key"
_BAD_SIGNATURE_FORMAT = "lease signature format is invalid"
_BAD_TIMESTAMP_FORMAT = "lease timestamp must be RFC3339 with a timezone"
_TIMESTAMP_OVERFLOW = "lease timestamps are outside the comparable range"
_INVALID_WINDOW = "lease validity window is invalid"
_MAX_TTL_EXCEEDED = "lease validity window exceeds maximum TTL"
_NOT_YET_VALID = "lease is not yet valid"
_HISTORICAL_INVALID_WINDOW = "historical lease validity window is invalid"
_HISTORICAL_CORRUPTED = "historical durable lease record is malformed or inconsistent"
_RELEASE_ID_MISMATCH = "durable lease release_id does not match manifest"


@pytest.mark.parametrize(
    "condition, expected",
    [
        ("valid", None),
        ("missing_key", ["lease reconciliation verification material is unavailable"]),
        ("bad_signature", [_CONFLICT, _BAD_SIGNATURE]),
        ("non_hex_signature_value", [_CONFLICT, _BAD_SIGNATURE_FORMAT]),
        ("non_string_signature_value", [_CONFLICT, _BAD_SIGNATURE_FORMAT]),
        ("non_object_signature", [_CONFLICT, _BAD_SIGNATURE_FORMAT]),
        ("missing_signature", [_CONFLICT, _BAD_SIGNATURE_FORMAT]),
        ("unencodable_field", [_CONFLICT, _BAD_SIGNATURE]),
        ("naive_issued", [_CONFLICT, _BAD_TIMESTAMP_FORMAT]),
        ("naive_expires", [_CONFLICT, _BAD_TIMESTAMP_FORMAT]),
        ("naive_window", [_CONFLICT, _BAD_TIMESTAMP_FORMAT]),
        ("overflow_issued", [_CONFLICT, _TIMESTAMP_OVERFLOW]),
        ("overflow_expires", [_CONFLICT, _TIMESTAMP_OVERFLOW]),
        ("reversed_window", [_CONFLICT, _INVALID_WINDOW]),
        ("not_before_exceeded", [_CONFLICT, _NOT_YET_VALID]),
        ("max_ttl_exceeded", [_CONFLICT, _MAX_TTL_EXCEEDED]),
        ("release_id_mismatch", [_CONFLICT, _RELEASE_ID_MISMATCH]),
        ("release_id_mismatch_bad_signature", [_CONFLICT, _BAD_SIGNATURE]),
        ("duplicate", [_CONFLICT, "multiple conflicting durable leases were found"]),
    ],
)
def test_default_entry_interrupted_issuance_recovery(
    harness: dict, default_entry: dict, monkeypatch: pytest.MonkeyPatch,
    condition: str, expected: list[str] | None,
) -> None:
    run = default_entry["run"]
    assert run(commit=default_entry["interrupt_receipt"])
    assert _read_status(harness)["tasks"][1][bridge.ISSUANCE_FIELD]["state"] == "issuing"
    assert default_entry["calls"] == ["secret"]
    lease = harness["store"].list_records()[0]["lease"]
    other_task_lease, other_task_snapshot = _record_other_task_lease(harness)
    tampered_times: list[str] = []
    if condition == "missing_key":
        monkeypatch.delenv("ODP_RELEASE_LEASE_PUBLIC_KEY")
    elif condition != "valid":
        _damage_current_lease(harness, lease, condition)
        if condition in {
            "naive_issued", "naive_expires", "naive_window",
            "overflow_issued", "overflow_expires",
            "not_before_exceeded", "max_ttl_exceeded",
        }:
            damaged = harness["store"].get(lease["lease_id"])["lease"]
            tampered_times = [
                v for k in ("issued_at", "expires_at")
                if isinstance((v := damaged.get(k)), str) and v != lease.get(k)
            ]
    before_recovery = harness["store"].get(lease["lease_id"])
    assert run()
    record = _read_status(harness)["tasks"][1][bridge.ISSUANCE_FIELD]
    assert harness["store"].get(other_task_lease["lease_id"]) == other_task_snapshot
    if condition == "valid":
        assert record["state"] == "dispatched"
        assert default_entry["dispatched"][0]["lease_id"] == lease["lease_id"]
        assert default_entry["calls"] == ["secret", "dispatch"]
    else:
        assert record["state"] == "blocked"
        if condition in {"missing_key", "duplicate"}:
            assert record["receipt"]["errors"] == expected
        else:
            # The real first cycle now checkpointed A before persistence.
            # Damage between cycles is A', not a new cleanup baseline. Native
            # malformed-recovery tests with old empty reservations remain below.
            reason = (bridge._HISTORICAL_SIGNATURE_UNVERIFIABLE if condition in {
                "bad_signature", "non_hex_signature_value", "non_string_signature_value",
                "non_object_signature", "missing_signature", "unencodable_field", "release_id_mismatch_bad_signature",
            } else _HISTORICAL_CORRUPTED)
            assert record["receipt"]["errors"] == ["issuing reservation has no active issued lease", reason]
        assert "lease validation failed" not in record["receipt"]["errors"]
        assert default_entry["calls"] == ["secret"]
        if condition == "duplicate":
            assert harness["store"].get(lease["lease_id"])["state"] == "revoked"
        else:
            assert harness["store"].get(lease["lease_id"]) == before_recovery
        public_output = json.dumps(record) + harness["activity_path"].read_text()
        assert "test-only-" not in public_output
        assert "rel-test-only-wrong-manifest" not in public_output
        for raw_ts in tampered_times:
            assert raw_ts not in public_output
    before = harness["status_path"].read_bytes(), harness["activity_path"].read_bytes()
    assert not run()
    assert before == (harness["status_path"].read_bytes(), harness["activity_path"].read_bytes())
    assert harness["store"].get(other_task_lease["lease_id"]) == other_task_snapshot
    assert default_entry["calls"] == (["secret", "dispatch"] if condition == "valid" else ["secret"])


def test_default_entry_expired_request_is_not_a_current_lease_conflict(
    harness: dict, default_entry: dict,
) -> None:
    """The request lapsed; its own durable lease is still valid and not in conflict."""
    _set_request(harness, dict(harness["request"], expires_at=(NOW + timedelta(minutes=2)).isoformat()))
    assert default_entry["run"](commit=default_entry["interrupt_receipt"])
    later = NOW + timedelta(minutes=3)
    assert default_entry["run"](now=later)
    record = _read_status(harness)["tasks"][1][bridge.ISSUANCE_FIELD]
    assert record["state"] == "blocked"
    assert set(record["receipt"]["errors"]) == {"release request or lease expired"}
    assert [r["state"] for r in harness["store"].list_records()] == ["issued"]
    assert not default_entry["run"](now=later)
    assert default_entry["calls"] == ["secret"]


_OTHER_ACTIVE = "another approval has an active durable lease"
_MULTIPLE = "multiple conflicting durable leases were found"


@pytest.mark.parametrize(
    "condition, expected",
    [
        ("active", [_MULTIPLE, _OTHER_ACTIVE]),
        ("active_and_single_bad_sig_owned", [_CONFLICT, _BAD_SIGNATURE, _OTHER_ACTIVE]),
        ("active_and_single_release_id_mismatch_bad_sig_owned", [_CONFLICT, _BAD_SIGNATURE, _OTHER_ACTIVE]),
        ("naive_expires", ["historical lease timestamps cannot establish expiry"]),
        ("unencodable_field", ["historical lease signature cannot be verified"]),
        ("not_before_exceeded", [_HISTORICAL_INVALID_WINDOW]),
        ("max_ttl_exceeded_active", [_HISTORICAL_INVALID_WINDOW]),
        ("max_ttl_exceeded_expired", [_HISTORICAL_INVALID_WINDOW]),
        # Two leases for this approval are a conflict of its own, and are named so.
        ("active_and_duplicate", [_CONFLICT, _MULTIPLE, _OTHER_ACTIVE]),
        ("unknown_state", ["durable lease state is unknown"]),
        ("noncanonical_expired_state", ["durable lease state is unknown"]),
        ("missing_lease", [_HISTORICAL_CORRUPTED]),
        ("non_object_lease_str", [_HISTORICAL_CORRUPTED]),
        ("non_object_lease_list", [_HISTORICAL_CORRUPTED]),
        ("non_object_lease_none", [_HISTORICAL_CORRUPTED]),
        ("identity_mismatch_task_id_unsigned", ["historical lease signature cannot be verified"]),
        ("identity_mismatch_task_id_signed", [_HISTORICAL_CORRUPTED]),
        ("identity_mismatch_lease_id_signed", [_HISTORICAL_CORRUPTED]),
        ("identity_mismatch_record_lease_id", [_HISTORICAL_CORRUPTED]),
        ("identity_mismatch_approval_signed", [_HISTORICAL_CORRUPTED]),
        ("unknown_state_missing_lease", ["durable lease state is unknown"]),
        ("consumed_bad_signature", ["historical lease signature cannot be verified"]),
        ("revoked_bad_signature", ["historical lease signature cannot be verified"]),
        ("consumed_non_hex_signature", ["historical lease signature cannot be verified"]),
        ("revoked_non_hex_signature", ["historical lease signature cannot be verified"]),
        ("consumed_missing_key", ["lease reconciliation verification material is unavailable"]),
        ("revoked_missing_key", ["lease reconciliation verification material is unavailable"]),
        ("consumed_wrong_key", [_CONFLICT, "lease signature key_id does not match configured verification key", "historical lease signature cannot be verified"]),
        ("revoked_wrong_key", [_CONFLICT, "lease signature key_id does not match configured verification key", "historical lease signature cannot be verified"]),
        ("consumed_resigned_nonce_mismatch", [_HISTORICAL_CORRUPTED]),
        ("revoked_resigned_nonce_mismatch", [_HISTORICAL_CORRUPTED]),
        ("consumed_missing_lease", [_HISTORICAL_CORRUPTED]),
        ("missing_record", [_HISTORICAL_CORRUPTED]),
        ("missing_record_and_single_bad_sig_owned", [_CONFLICT, _BAD_SIGNATURE, _HISTORICAL_CORRUPTED]),
        ("missing_record_and_duplicate", [_CONFLICT, _MULTIPLE, _HISTORICAL_CORRUPTED]),
        ("consumed_only_state_flipped", [_HISTORICAL_CORRUPTED]),
        ("consumed_null_at", [_HISTORICAL_CORRUPTED]),
        ("consumed_blank_by", [_HISTORICAL_CORRUPTED]),
        ("consumed_overflow_at", [_HISTORICAL_CORRUPTED]),
        ("consumed_with_revoked_fields", [_HISTORICAL_CORRUPTED]),
        ("consumed_missing_issued_by", [_HISTORICAL_CORRUPTED]),
        ("revoked_only_state_flipped", [_HISTORICAL_CORRUPTED]),
        ("revoked_null_at", [_HISTORICAL_CORRUPTED]),
        ("revoked_blank_reason", [_HISTORICAL_CORRUPTED]),
        ("revoked_overflow_at", [_HISTORICAL_CORRUPTED]),
        ("revoked_with_consumed_fields", [_HISTORICAL_CORRUPTED]),
    ],
)
def test_default_entry_interrupted_recovery_refuses_other_approval_conflict(
    harness: dict, default_entry: dict, monkeypatch: pytest.MonkeyPatch,
    condition: str, expected: list[str],
) -> None:
    """A signed but undispatched lease must not be sent past another approval's record."""
    run = default_entry["run"]
    assert run()
    old_lease = default_entry["dispatched"][0]
    later = NOW + timedelta(minutes=6)
    _set_request(harness, dict(
        harness["request"], approval_id="approval-second-cycle", nonce="second-cycle-nonce",
        approved_at=later.isoformat(), expires_at=(later + timedelta(minutes=5)).isoformat(),
    ))
    assert run(now=later, commit=default_entry["interrupt_receipt"])
    assert _read_status(harness)["tasks"][1][bridge.ISSUANCE_FIELD]["state"] == "issuing"
    assert default_entry["calls"] == ["secret", "dispatch", "secret"]

    current = next(
        r["lease"] for r in harness["store"].list_records() if r["lease"]["lease_id"] != old_lease["lease_id"]
    )
    other_task_lease, other_task_snapshot = _record_other_task_lease(harness, issued_at=later)
    if condition in {"consumed_missing_key", "revoked_missing_key"}:
        monkeypatch.delenv("ODP_RELEASE_LEASE_PUBLIC_KEY")
    elif condition in {"consumed_wrong_key", "revoked_wrong_key"}:
        _, other_public = generate_keypair()
        monkeypatch.setenv("ODP_RELEASE_LEASE_PUBLIC_KEY", other_public.decode())
    v20_conditions = {
        "missing_lease", "non_object_lease_str", "non_object_lease_list", "non_object_lease_none",
        "identity_mismatch_task_id_unsigned", "identity_mismatch_task_id_signed",
        "identity_mismatch_lease_id_signed", "identity_mismatch_record_lease_id",
        "identity_mismatch_approval_signed", "unknown_state_missing_lease", "consumed_missing_lease",
        "consumed_bad_signature", "revoked_bad_signature",
        "consumed_non_hex_signature", "revoked_non_hex_signature",
        "consumed_missing_key", "revoked_missing_key",
        "consumed_wrong_key", "revoked_wrong_key",
        "consumed_resigned_nonce_mismatch", "revoked_resigned_nonce_mismatch",
        "missing_record", "missing_record_and_single_bad_sig_owned", "missing_record_and_duplicate",
        "consumed_only_state_flipped", "consumed_null_at", "consumed_blank_by",
        "consumed_overflow_at", "consumed_with_revoked_fields", "consumed_missing_issued_by",
        "revoked_only_state_flipped", "revoked_null_at", "revoked_blank_reason",
        "revoked_overflow_at", "revoked_with_consumed_fields",
    }
    resigned_window_conditions = {
        "active", "active_and_single_bad_sig_owned",
        "active_and_single_release_id_mismatch_bad_sig_owned",
        "active_and_duplicate",
        "not_before_exceeded", "max_ttl_exceeded_active", "max_ttl_exceeded_expired",
    } | set(_SIGNED_BAD_WINDOWS)
    if condition in v20_conditions:
        base_condition = "missing_record" if condition.startswith("missing_record_") else condition
        other = _mutate_historical_record(harness, old_lease, base_condition)
        if condition == "missing_record_and_single_bad_sig_owned":
            _damage_current_lease(harness, current, "bad_signature")
        elif condition == "missing_record_and_duplicate":
            _damage_current_lease(harness, current, "duplicate")
    else:
        other = harness["store"].get(old_lease["lease_id"])
        if condition in {
            "active", "active_and_duplicate",
            "active_and_single_bad_sig_owned", "active_and_single_release_id_mismatch_bad_sig_owned",
        }:
            other["lease"]["expires_at"] = (later + timedelta(minutes=4)).isoformat()
            other["lease"]["signature"] = sign_lease(other["lease"], private_key=harness["private_key"])
            if condition == "active_and_duplicate":
                _damage_current_lease(harness, current, "duplicate")
            elif condition == "active_and_single_bad_sig_owned":
                _damage_current_lease(harness, current, "bad_signature")
            elif condition == "active_and_single_release_id_mismatch_bad_sig_owned":
                _damage_current_lease(harness, current, "release_id_mismatch_bad_signature")
        elif condition == "not_before_exceeded":
            other["lease"]["issued_at"] = (later + timedelta(seconds=NOT_BEFORE_SKEW_SECONDS, microseconds=1)).isoformat()
            other["lease"]["expires_at"] = (later + timedelta(minutes=5)).isoformat()
            other["lease"]["signature"] = sign_lease(other["lease"], private_key=harness["private_key"])
        elif condition == "max_ttl_exceeded_active":
            other["lease"]["issued_at"] = (later - timedelta(seconds=MAX_TTL_SECONDS, microseconds=1)).isoformat()
            other["lease"]["expires_at"] = later.isoformat()
            other["lease"]["signature"] = sign_lease(other["lease"], private_key=harness["private_key"])
        elif condition == "max_ttl_exceeded_expired":
            other["lease"]["issued_at"] = (later - timedelta(seconds=MAX_TTL_SECONDS, microseconds=2)).isoformat()
            other["lease"]["expires_at"] = (later - timedelta(microseconds=1)).isoformat()
            other["lease"]["signature"] = sign_lease(other["lease"], private_key=harness["private_key"])
        elif condition in _SIGNED_BAD_WINDOWS:
            other["lease"].update(_SIGNED_BAD_WINDOWS[condition])
            other["lease"]["signature"] = sign_lease(other["lease"], private_key=harness["private_key"])
        elif condition == "unencodable_field":
            other["lease"]["release_id"] = _UNENCODABLE
        else:
            other["state"] = "expired" if condition == "noncanonical_expired_state" else "test-only-unknown-state"
        if condition in resigned_window_conditions:
            other["issued_at"] = other["lease"]["issued_at"]
            other["expires_at"] = other["lease"]["expires_at"]
            _sync_prior_issuance_receipt(harness, other["lease"], prior_record=other)
        harness["store"]._path(old_lease["lease_id"]).write_text(json.dumps(other), encoding="utf-8")

    current_before = harness["store"].get(current["lease_id"])
    assert run(now=later)
    record = _read_status(harness)["tasks"][1][bridge.ISSUANCE_FIELD]
    assert record["state"] == "blocked"
    changed_original = condition in {
        "active_and_single_bad_sig_owned", "active_and_single_release_id_mismatch_bad_sig_owned",
        "missing_record_and_single_bad_sig_owned",
    }
    if changed_original:
        active = condition.startswith("active_")
        assert set(record["receipt"]["errors"]) == {
            "durable lease does not match current request" if active else _NO_ACTIVE_LEASE,
            bridge._HISTORICAL_SIGNATURE_UNVERIFIABLE,
            _OTHER_ACTIVE if active else _HISTORICAL_CORRUPTED,
        }
        assert harness["store"].get(current["lease_id"]) == current_before
    else:
        assert record["receipt"]["errors"] == expected
    assert "test-only-" not in json.dumps(record) + harness["activity_path"].read_text()
    assert "rel-test-only-wrong-manifest" not in json.dumps(record) + harness["activity_path"].read_text()
    assert harness["store"].get(old_lease["lease_id"]) == other
    assert harness["store"].get(other_task_lease["lease_id"]) == other_task_snapshot
    # Only lifecycle states reach here; unknown ones were refused above.
    # Unknown historical evidence vetoes revocation even beside a confirmed failure.
    revoke_current = condition in {"active", "active_and_duplicate"}
    assert harness["store"].get(current["lease_id"])["state"] == ("revoked" if revoke_current else "issued")
    expected_records = (
        4 if condition == "active_and_duplicate"
        else 2 if condition in {"missing_record", "missing_record_and_single_bad_sig_owned"}
        else 3
    )
    assert len(harness["store"].list_records()) == expected_records
    before = harness["status_path"].read_bytes(), harness["activity_path"].read_bytes()
    monkeypatch.setenv("ODP_RELEASE_LEASE_PUBLIC_KEY", harness["public_pem"].decode())
    assert not run(now=later)
    assert before == (harness["status_path"].read_bytes(), harness["activity_path"].read_bytes())
    assert harness["store"].get(other_task_lease["lease_id"]) == other_task_snapshot
    assert default_entry["calls"] == ["secret", "dispatch", "secret"]


@pytest.mark.parametrize("condition", ["consumed_intact", "revoked_intact"])
def test_default_entry_interrupted_recovery_succeeds_with_intact_terminal_history(
    harness: dict, default_entry: dict, condition: str,
) -> None:
    """An intact consumed/revoked prior lease lets a valid interrupted issuance dispatch once."""
    run = default_entry["run"]
    assert run()
    old_lease = default_entry["dispatched"][0]
    later = NOW + timedelta(minutes=6)
    fresh = dict(
        harness["request"], approval_id="approval-second-cycle", nonce="second-cycle-nonce",
        approved_at=later.isoformat(), expires_at=(later + timedelta(minutes=5)).isoformat(),
    )
    _set_request(harness, fresh)
    assert run(now=later, commit=default_entry["interrupt_receipt"])
    assert _read_status(harness)["tasks"][1][bridge.ISSUANCE_FIELD]["state"] == "issuing"
    current = next(
        r["lease"] for r in harness["store"].list_records() if r["lease"]["lease_id"] != old_lease["lease_id"]
    )
    other_task_lease, other_task_snapshot = _record_other_task_lease(harness, issued_at=later)
    prior_snapshot = copy.deepcopy(_mutate_historical_record(harness, old_lease, condition))

    assert run(now=later)
    record = _read_status(harness)["tasks"][1][bridge.ISSUANCE_FIELD]
    assert record["state"] == "dispatched"
    assert [item["lease_id"] for item in default_entry["dispatched"]] == [old_lease["lease_id"], current["lease_id"]]
    assert harness["store"].get(old_lease["lease_id"]) == prior_snapshot
    assert harness["store"].get(other_task_lease["lease_id"]) == other_task_snapshot
    assert default_entry["calls"] == ["secret", "dispatch", "secret", "dispatch"]
    before = harness["status_path"].read_bytes(), harness["activity_path"].read_bytes()
    assert not run(now=later)
    assert before == (harness["status_path"].read_bytes(), harness["activity_path"].read_bytes())
    assert harness["store"].get(old_lease["lease_id"]) == prior_snapshot
    assert harness["store"].get(other_task_lease["lease_id"]) == other_task_snapshot
    assert default_entry["calls"] == ["secret", "dispatch", "secret", "dispatch"]


@pytest.mark.parametrize(
    "condition, expected",
    [
        ("missing_lease", ["issuing reservation has no active issued lease", _HISTORICAL_CORRUPTED]),
        ("non_object_lease_str", ["issuing reservation has no active issued lease", _HISTORICAL_CORRUPTED]),
        ("identity_mismatch_task_id_signed", ["issuing reservation has no active issued lease", _HISTORICAL_CORRUPTED]),
        ("missing_record", ["issuing reservation has no durable lease record", _HISTORICAL_CORRUPTED]),
        ("consumed_bad_signature", ["issuing reservation has no active issued lease", "historical lease signature cannot be verified"]),
        ("revoked_bad_signature", ["issuing reservation has no active issued lease", "historical lease signature cannot be verified"]),
        ("consumed_only_state_flipped", ["issuing reservation has no active issued lease", _HISTORICAL_CORRUPTED]),
        ("revoked_only_state_flipped", ["issuing reservation has no active issued lease", _HISTORICAL_CORRUPTED]),
    ],
)
def test_default_entry_recovery_without_current_lease_refuses_damaged_history(
    harness: dict, default_entry: dict, condition: str, expected: list[str],
) -> None:
    """An issuing reservation with no current lease still sees damaged trusted history."""
    run = default_entry["run"]
    assert run()
    old_lease = default_entry["dispatched"][0]
    later = NOW + timedelta(minutes=6)
    fresh = dict(
        harness["request"], approval_id="approval-second-cycle", nonce="second-cycle-nonce",
        approved_at=later.isoformat(), expires_at=(later + timedelta(minutes=5)).isoformat(),
    )
    _set_request(harness, fresh)
    status = _read_status(harness)
    task = status["tasks"][1]
    old_issuance = task[bridge.ISSUANCE_FIELD]
    task[bridge.ISSUANCE_HISTORY_FIELD] = [old_issuance]
    task[bridge.ISSUANCE_FIELD] = bridge._issuance_record(
        state="issuing",
        task_id=TASK_ID,
        request=fresh,
        fingerprint=bridge.request_fingerprint(TASK_ID, fresh),
        settings=harness["config"]["release_lease_issuer"],
        receipt=bridge._receipt(
            None, errors=[], issued_at=later,
            github_repository=harness["config"]["release_lease_issuer"]["github_repository"],
            dispatch_ref=harness["config"]["release_lease_issuer"].get("dispatch_ref", bridge.DEFAULT_DISPATCH_REF),
            dispatch_ref_sha=CANDIDATE_SHA,
        ),
        updated_at=later,
    )
    harness["status_path"].write_text(json.dumps(status), encoding="utf-8")

    other_task_lease, other_task_snapshot = _record_other_task_lease(harness, issued_at=later)
    damaged = _mutate_historical_record(harness, old_lease, condition)
    assert run(now=later)
    record = _read_status(harness)["tasks"][1][bridge.ISSUANCE_FIELD]
    assert record["state"] == "blocked"
    assert record["receipt"]["errors"] == expected
    assert "test-only-" not in json.dumps(record) + harness["activity_path"].read_text()
    assert harness["store"].get(old_lease["lease_id"]) == damaged
    assert harness["store"].get(other_task_lease["lease_id"]) == other_task_snapshot
    assert default_entry["calls"] == ["secret", "dispatch"]
    before = harness["status_path"].read_bytes(), harness["activity_path"].read_bytes()
    assert not run(now=later)
    assert before == (harness["status_path"].read_bytes(), harness["activity_path"].read_bytes())
    assert harness["store"].get(other_task_lease["lease_id"]) == other_task_snapshot
    assert default_entry["calls"] == ["secret", "dispatch"]


def test_default_entry_recovery_intact_terminal_and_missing_history_reports_missing(
    harness: dict, default_entry: dict,
) -> None:
    """An intact consumed history record does not hide another missing history entry."""
    run = default_entry["run"]
    assert run()
    old_lease = default_entry["dispatched"][0]
    intact_consumed = copy.deepcopy(harness["store"].consume(old_lease, consumed_by="test-runner"))
    later = NOW + timedelta(minutes=6)
    fresh = dict(
        harness["request"], approval_id="approval-second-cycle", nonce="second-cycle-nonce",
        approved_at=later.isoformat(), expires_at=(later + timedelta(minutes=5)).isoformat(),
    )
    _set_request(harness, fresh)
    status = _read_status(harness)
    task = status["tasks"][1]
    old_issuance = task[bridge.ISSUANCE_FIELD]
    missing_lease_id = "lease-" + "9" * 32
    missing_entry = {
        "state": "dispatched",
        "task_id": TASK_ID,
        "request_fingerprint": "sha256:" + "1" * 64,
        "approval_nonce_digest": "sha256:" + "2" * 64,
        "receipt": {"lease_id": missing_lease_id, "task_id": TASK_ID},
    }
    task[bridge.ISSUANCE_HISTORY_FIELD] = [old_issuance, missing_entry]
    task[bridge.ISSUANCE_FIELD] = bridge._issuance_record(
        state="issuing",
        task_id=TASK_ID,
        request=fresh,
        fingerprint=bridge.request_fingerprint(TASK_ID, fresh),
        settings=harness["config"]["release_lease_issuer"],
        receipt=bridge._receipt(
            None, errors=[], issued_at=later,
            github_repository=harness["config"]["release_lease_issuer"]["github_repository"],
            dispatch_ref=harness["config"]["release_lease_issuer"].get("dispatch_ref", bridge.DEFAULT_DISPATCH_REF),
            dispatch_ref_sha=CANDIDATE_SHA,
        ),
        updated_at=later,
    )
    harness["status_path"].write_text(json.dumps(status), encoding="utf-8")
    other_task_lease, other_task_snapshot = _record_other_task_lease(harness, issued_at=later)

    assert run(now=later)
    record = _read_status(harness)["tasks"][1][bridge.ISSUANCE_FIELD]
    assert record["state"] == "blocked"
    assert record["receipt"]["errors"] == [
        "issuing reservation has no active issued lease",
        _HISTORICAL_CORRUPTED,
    ]
    assert harness["store"].get(old_lease["lease_id"]) == intact_consumed
    assert harness["store"].get(missing_lease_id) is None
    assert harness["store"].get(other_task_lease["lease_id"]) == other_task_snapshot
    assert default_entry["calls"] == ["secret", "dispatch"]
    before = harness["status_path"].read_bytes(), harness["activity_path"].read_bytes()
    assert not run(now=later)
    assert before == (harness["status_path"].read_bytes(), harness["activity_path"].read_bytes())
    assert harness["store"].get(other_task_lease["lease_id"]) == other_task_snapshot
    assert default_entry["calls"] == ["secret", "dispatch"]


@pytest.mark.parametrize(
    "condition, expected",
    [
        ("active_and_duplicate", [_CONFLICT, _OTHER_ACTIVE]),
        ("active_and_single_valid_owned", [_OTHER_ACTIVE]),
        ("active_and_single_bad_sig_owned", [_CONFLICT, _BAD_SIGNATURE, _OTHER_ACTIVE]),
        ("missing_record_and_single_valid_owned", [_HISTORICAL_CORRUPTED]),
        ("missing_record_and_single_bad_sig_owned", [_CONFLICT, _BAD_SIGNATURE, _HISTORICAL_CORRUPTED]),
        ("missing_record_and_duplicate", [_CONFLICT, _HISTORICAL_CORRUPTED]),
        ("consumed_bad_signature_and_single_valid_owned", ["historical lease signature cannot be verified"]),
        ("consumed_null_at_and_duplicate", [_CONFLICT, _HISTORICAL_CORRUPTED]),
        ("revoked_only_state_flipped_and_duplicate", [_CONFLICT, _HISTORICAL_CORRUPTED]),
    ],
)
def test_default_entry_fresh_issuance_refuses_other_approval_with_owned_leases(
    harness: dict, default_entry: dict, condition: str, expected: list[str],
) -> None:
    """Fresh issuance preserves both classifications without revoking owned leases beside unowned conflicts."""
    run = default_entry["run"]
    assert run()
    old_lease = default_entry["dispatched"][0]
    old_issuance = _read_status(harness)["tasks"][1][bridge.ISSUANCE_FIELD]
    assert old_issuance["state"] == "dispatched"
    assert default_entry["calls"] == ["secret", "dispatch"]

    later = NOW + timedelta(minutes=1) if condition.startswith("active_") else NOW + timedelta(minutes=6)
    other_task_lease, other_task_snapshot = _record_other_task_lease(harness, issued_at=later)

    if condition.startswith("missing_record_"):
        _mutate_historical_record(harness, old_lease, "missing_record")
    elif condition == "consumed_bad_signature_and_single_valid_owned":
        _mutate_historical_record(harness, old_lease, "consumed_bad_signature")
    elif condition == "consumed_null_at_and_duplicate":
        _mutate_historical_record(harness, old_lease, "consumed_null_at")
    elif condition == "revoked_only_state_flipped_and_duplicate":
        _mutate_historical_record(harness, old_lease, "revoked_only_state_flipped")
    other_snapshot = copy.deepcopy(harness["store"].get(old_lease["lease_id"]))

    fresh = dict(
        harness["request"], approval_id="approval-second-cycle", nonce="second-cycle-nonce",
        approved_at=later.isoformat(), expires_at=(later + timedelta(minutes=5)).isoformat(),
    )
    _set_request(harness, fresh)
    fresh_fp = bridge.request_fingerprint(TASK_ID, fresh)

    owned_count = 2 if condition.endswith("_and_duplicate") else 1
    owned_ids: list[str] = []
    for _ in range(owned_count):
        owned_lease = build_lease(
            task_id=TASK_ID,
            release_id=str(harness["manifest"]["release_id"]),
            candidate_sha=CANDIDATE_SHA,
            manifest_digest=harness["manifest"]["manifest_digest"],
            target_environment="dev",
            allowed_action="deploy",
            private_key=harness["private_key"],
            ttl_seconds=300,
            issued_at=later,
            request_fingerprint=fresh_fp,
            approval_id=fresh["approval_id"],
            approval_nonce_digest=bridge._safe_digest(fresh["nonce"]),
            github_repository=harness["config"]["release_lease_issuer"]["github_repository"],
            dispatch_ref=harness["config"]["release_lease_issuer"].get("dispatch_ref", bridge.DEFAULT_DISPATCH_REF),
            dispatch_ref_sha=CANDIDATE_SHA,
        )
        harness["store"].record_issued(owned_lease)
        owned_ids.append(owned_lease["lease_id"])
        if condition.endswith("_and_single_bad_sig_owned"):
            _damage_current_lease(harness, owned_lease, "bad_signature")
    owned_snapshots = {lid: copy.deepcopy(harness["store"].get(lid)) for lid in owned_ids}

    assert run(now=later)
    task = _read_status(harness)["tasks"][1]
    record = task[bridge.ISSUANCE_FIELD]
    assert task[bridge.ISSUANCE_HISTORY_FIELD] == [old_issuance]
    assert record["state"] == "blocked"
    assert record["receipt"]["errors"] == expected
    assert "lease validation failed" not in record["receipt"]["errors"]
    assert "test-only-" not in json.dumps(record) + harness["activity_path"].read_text()
    for lid in owned_ids:
        assert harness["store"].get(lid) == owned_snapshots[lid]
        assert harness["store"].get(lid)["state"] == "issued"
    assert harness["store"].get(old_lease["lease_id"]) == other_snapshot
    assert harness["store"].get(other_task_lease["lease_id"]) == other_task_snapshot
    assert default_entry["calls"] == ["secret", "dispatch"]

    before = harness["status_path"].read_bytes(), harness["activity_path"].read_bytes()
    assert not run(now=later)
    assert before == (harness["status_path"].read_bytes(), harness["activity_path"].read_bytes())
    for lid in owned_ids:
        assert harness["store"].get(lid) == owned_snapshots[lid]
    assert harness["store"].get(old_lease["lease_id"]) == other_snapshot
    assert harness["store"].get(other_task_lease["lease_id"]) == other_task_snapshot
    assert default_entry["calls"] == ["secret", "dispatch"]


def test_default_entry_new_request_without_history_needs_no_verification_key(
    harness: dict, default_entry: dict, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Under v20 Item #4, Supervisor refuses fresh empty-store issuance without an independent public key."""
    monkeypatch.delenv("ODP_RELEASE_LEASE_PUBLIC_KEY")
    assert default_entry["run"]()
    record = _read_status(harness)["tasks"][1][bridge.ISSUANCE_FIELD]
    assert record["state"] == "blocked"
    assert record["receipt"]["errors"] == [bridge._VERIFICATION_MATERIAL_UNAVAILABLE]
    assert default_entry["calls"] == []
    assert harness["store"].list_records() == []
    assert not default_entry["run"]()


@pytest.mark.parametrize(
    "condition, expected",
    [
        ("missing_key", ["lease reconciliation verification material is unavailable"]),
        ("bad_signature", [_CONFLICT, _BAD_SIGNATURE]),
        ("non_hex_signature_value", [_CONFLICT, _BAD_SIGNATURE_FORMAT]),
        ("non_string_signature_value", [_CONFLICT, _BAD_SIGNATURE_FORMAT]),
        ("non_object_signature", [_CONFLICT, _BAD_SIGNATURE_FORMAT]),
        ("missing_signature", [_CONFLICT, _BAD_SIGNATURE_FORMAT]),
        ("unencodable_field", [_CONFLICT, _BAD_SIGNATURE]),
        ("naive_issued", [_CONFLICT, _BAD_TIMESTAMP_FORMAT]),
        ("naive_expires", [_CONFLICT, _BAD_TIMESTAMP_FORMAT]),
        ("naive_window", [_CONFLICT, _BAD_TIMESTAMP_FORMAT]),
        ("overflow_issued", [_CONFLICT, _TIMESTAMP_OVERFLOW]),
        ("overflow_expires", [_CONFLICT, _TIMESTAMP_OVERFLOW]),
        ("reversed_window", [_CONFLICT, _INVALID_WINDOW]),
        ("not_before_exceeded", [_CONFLICT, _NOT_YET_VALID]),
        ("max_ttl_exceeded", [_CONFLICT, _MAX_TTL_EXCEEDED]),
        ("release_id_mismatch", [_CONFLICT, _RELEASE_ID_MISMATCH]),
        ("release_id_mismatch_bad_signature", [_CONFLICT, _BAD_SIGNATURE]),
        ("duplicate", [_CONFLICT]),
    ],
)
def test_default_entry_fresh_current_lease_conflict(
    harness: dict, default_entry: dict, monkeypatch: pytest.MonkeyPatch,
    condition: str, expected: list[str],
) -> None:
    assert default_entry["run"]()
    task_status = _read_status(harness)
    task_status["tasks"][1].pop(bridge.ISSUANCE_FIELD)
    harness["status_path"].write_text(json.dumps(task_status), encoding="utf-8")
    lease = harness["store"].list_records()[0]["lease"]
    other_task_lease, other_task_snapshot = _record_other_task_lease(harness)
    tampered_times: list[str] = []
    if condition == "missing_key":
        monkeypatch.delenv("ODP_RELEASE_LEASE_PUBLIC_KEY")
    else:
        _damage_current_lease(harness, lease, condition)
        if condition in {
            "naive_issued", "naive_expires", "naive_window",
            "overflow_issued", "overflow_expires",
            "not_before_exceeded", "max_ttl_exceeded",
        }:
            damaged = harness["store"].get(lease["lease_id"])["lease"]
            tampered_times = [
                v for k in ("issued_at", "expires_at")
                if isinstance((v := damaged.get(k)), str) and v != lease.get(k)
            ]
    assert default_entry["run"]()
    result = _read_status(harness)["tasks"][1][bridge.ISSUANCE_FIELD]
    assert result["state"] == "blocked"
    assert result["receipt"]["errors"] == expected
    assert "lease validation failed" not in result["receipt"]["errors"]
    # Only a verified original refused for a listed reason is revoked.
    assert harness["store"].get(lease["lease_id"])["state"] == (
        "revoked" if condition in ("release_id_mismatch", "duplicate") else "issued"
    )
    assert harness["store"].get(other_task_lease["lease_id"]) == other_task_snapshot
    public_output = json.dumps(result) + harness["activity_path"].read_text()
    assert "test-only-" not in public_output
    assert "rel-test-only-wrong-manifest" not in public_output
    for raw_ts in tampered_times:
        assert raw_ts not in public_output
    assert default_entry["calls"] == ["secret", "dispatch"]
    before = harness["status_path"].read_bytes(), harness["activity_path"].read_bytes()
    assert not default_entry["run"]()
    assert before == (harness["status_path"].read_bytes(), harness["activity_path"].read_bytes())
    assert harness["store"].get(other_task_lease["lease_id"]) == other_task_snapshot
    assert default_entry["calls"] == ["secret", "dispatch"]


_MATERIAL_UNAVAILABLE = "lease reconciliation verification material is unavailable"
_HISTORICAL_BAD_SIGNATURE = "historical lease signature cannot be verified"
_BINDING_MISMATCH = "current approval durable lease binding does not match the request"
_ALREADY_USED = "current approval durable lease was already used or revoked"
_NONCE_USED = "release approval nonce is unavailable or already used"
_NO_ACTIVE_LEASE = "issuing reservation has no active issued lease"
_REQUEST_MISMATCH = "durable lease does not match current request"


def _approve(harness: dict, name: str, at: datetime, **overrides) -> dict:
    """Install one complete Human/Ops approval; the same *name* is the same approval."""
    request = dict(
        harness["request"], approval_id=f"approval-{name}", nonce=f"nonce-{name}",
        approved_at=at.isoformat(), expires_at=(at + timedelta(minutes=5)).isoformat(),
        status="approved",
    )
    request.update(overrides)
    _set_request(harness, request)
    return request


def _lease_for(harness: dict, request: dict, at: datetime, *, ttl: int = 300, **changes) -> dict:
    """Persist a correctly signed durable lease for *request*, optionally rebound."""
    lease = build_lease(
        task_id=TASK_ID,
        release_id=str(harness["manifest"]["release_id"]),
        candidate_sha=request["candidate_sha"],
        manifest_digest=request["manifest_digest"],
        target_environment=request["target_environment"],
        private_key=harness["private_key"],
        ttl_seconds=ttl,
        issued_at=at,
        request_fingerprint=bridge.request_fingerprint(TASK_ID, request),
        approval_id=request["approval_id"],
        approval_nonce_digest=bridge._safe_digest(request["nonce"]),
        github_repository=harness["config"]["release_lease_issuer"]["github_repository"],
        dispatch_ref=harness["config"]["release_lease_issuer"].get("dispatch_ref", bridge.DEFAULT_DISPATCH_REF),
        dispatch_ref_sha=CANDIDATE_SHA,
    )
    if changes:
        lease.update(changes)
        lease["signature"] = sign_lease(lease, private_key=harness["private_key"])
    harness["store"].record_issued(lease)
    return lease


def _interrupt_issuance(harness: dict, request: dict, at: datetime) -> None:
    """Leave the reservation a Supervisor crash after signing would leave."""
    status = _read_status(harness)
    task = status["tasks"][1]
    record = bridge._issuance_record(
        state="issuing", task_id=TASK_ID, request=request,
        fingerprint=bridge.request_fingerprint(TASK_ID, request),
        settings=harness["config"]["release_lease_issuer"],
        receipt=bridge._receipt(
            None, errors=[], issued_at=at,
            github_repository=harness["config"]["release_lease_issuer"]["github_repository"],
            dispatch_ref=harness["config"]["release_lease_issuer"].get("dispatch_ref", bridge.DEFAULT_DISPATCH_REF),
            dispatch_ref_sha=CANDIDATE_SHA,
        ), updated_at=at,
    )
    bridge._archive_replaced_issuance(task, record)
    task[bridge.ISSUANCE_FIELD] = record
    harness["status_path"].write_text(json.dumps(status), encoding="utf-8")


def _rewrite_record(harness: dict, lease_id: str, **changes) -> None:
    record = dict(harness["store"].get(lease_id), **changes)
    harness["store"]._path(lease_id).write_text(json.dumps(record), encoding="utf-8")


def _store_snapshot(harness: dict) -> dict:
    return {record["lease_id"]: record for record in copy.deepcopy(harness["store"].list_records())}


def _assert_settled(
    harness: dict, default_entry: dict, *, now: datetime, expected: list[str] | None,
    calls: list[str], revoked: set[str] = frozenset(),
) -> None:
    """Run twice: one durable outcome, then nothing at all."""
    durable = _store_snapshot(harness)
    before_calls = list(default_entry["calls"])
    assert default_entry["run"](now=now)
    record = _read_status(harness)["tasks"][1][bridge.ISSUANCE_FIELD]
    assert record["state"] == ("dispatched" if expected is None else "blocked")
    if expected is not None:
        assert record["receipt"]["errors"] == expected
    assert default_entry["calls"] == before_calls + calls
    after = _store_snapshot(harness)
    assert {lease_id for lease_id, old in durable.items() if after.get(lease_id) != old} == set(revoked)
    assert all(after[lease_id]["state"] == "revoked" for lease_id in revoked)
    assert len(after) == len(durable) + calls.count("secret")
    settled = harness["status_path"].read_bytes(), harness["activity_path"].read_bytes()
    write_count = len(harness.get("native_writes", []))
    assert not default_entry["run"](now=now)
    assert len(harness.get("native_writes", [])) == write_count
    assert settled == (harness["status_path"].read_bytes(), harness["activity_path"].read_bytes())
    assert _store_snapshot(harness) == after
    assert default_entry["calls"] == before_calls + calls


def _history_lease_ids(harness: dict) -> list[str | None]:
    history = _read_status(harness)["tasks"][1].get(bridge.ISSUANCE_HISTORY_FIELD) or []
    return [entry["receipt"]["lease_id"] for entry in history]


@pytest.mark.parametrize("between", ["dispatched", "reconciliation_blocked", "preflight_blocked"])
def test_default_entry_returning_approval_is_never_issued_again(
    harness: dict, default_entry: dict, between: str,
) -> None:
    """A dispatched, B intervened, A returned: A is spent even after its lease expired."""
    _record_other_task_lease(harness)
    _approve(harness, "a", NOW)
    _assert_settled(harness, default_entry, now=NOW, expected=None, calls=["secret", "dispatch"])
    lease_a = default_entry["dispatched"][0]["lease_id"]
    if between == "dispatched":
        middle = NOW + timedelta(minutes=6)
        _approve(harness, "b", middle)
        _assert_settled(harness, default_entry, now=middle, expected=None, calls=["secret", "dispatch"])
    elif between == "reconciliation_blocked":
        middle = NOW + timedelta(minutes=1)
        _approve(harness, "b", middle)
        _assert_settled(harness, default_entry, now=middle, expected=[_OTHER_ACTIVE], calls=[])
    else:
        middle = NOW + timedelta(minutes=1)
        _approve(harness, "b", middle, status="pending")
        _assert_settled(harness, default_entry, now=middle, expected=["lease validation failed"], calls=[])

    later = NOW + timedelta(minutes=20)
    for name in ("a", "b", "a"):
        _approve(harness, name, later)
        _assert_settled(harness, default_entry, now=later, expected=[_NONCE_USED], calls=[])
        assert lease_a in _history_lease_ids(harness)
    # A genuinely different approval still continues past the finished history.
    _approve(harness, "c", later)
    _assert_settled(harness, default_entry, now=later, expected=None, calls=["secret", "dispatch"])


@pytest.mark.parametrize("current_lease", [False, True])
def test_default_entry_recovery_refuses_a_fingerprint_already_in_history(
    harness: dict, default_entry: dict, current_lease: bool,
) -> None:
    """An issuing reservation for a spent approval, as an older version could leave it."""
    request = _approve(harness, "a", NOW)
    assert default_entry["run"]()
    later = NOW + timedelta(minutes=6)
    request = _approve(harness, "a", later)
    status = _read_status(harness)
    task = status["tasks"][1]
    task[bridge.ISSUANCE_HISTORY_FIELD] = [task.pop(bridge.ISSUANCE_FIELD)]
    harness["status_path"].write_text(json.dumps(status), encoding="utf-8")
    _interrupt_issuance(harness, request, later)
    if current_lease:
        _lease_for(harness, request, later)
    _assert_settled(
        harness, default_entry, now=later, calls=[],
        expected=[_NONCE_USED, *([] if current_lease else [_NO_ACTIVE_LEASE]), _CONFLICT, _ALREADY_USED],
    )


@pytest.mark.parametrize("archived_state, expected", [
    ("dispatched", ["release approval nonce was used by an archived issuance"]),
    ("blocked", ["release approval nonce was used by an archived issuance"]),
    ("issuing", None),
])
def test_default_entry_archived_receipt_of_the_same_approval_is_spent(
    harness: dict, default_entry: dict, archived_state: str, expected: list[str] | None,
) -> None:
    request = _approve(harness, "a", NOW)
    archive = harness["root"] / "ai-task-archive/tasks"
    archive.mkdir(parents=True)
    (archive / f"{TASK_ID}.json").write_text(json.dumps({"task": {"id": TASK_ID, bridge.ISSUANCE_FIELD: {
        "state": archived_state,
        "request_fingerprint": bridge.request_fingerprint(TASK_ID, request),
        "approval_nonce_digest": bridge._safe_digest(request["nonce"]),
    }}}), encoding="utf-8")
    _assert_settled(
        harness, default_entry, now=NOW, expected=expected,
        calls=["secret", "dispatch"] if expected is None else [],
    )


@pytest.mark.parametrize("recovery", [False, True])
@pytest.mark.parametrize("rejections", [1, 25])
@pytest.mark.parametrize("damage, expected", [
    (None, None),
    ("consumed_intact", None),
    ("revoked_intact", None),
    ("missing_record", [_HISTORICAL_CORRUPTED]),
    ("missing_lease", [_HISTORICAL_CORRUPTED]),
    ("identity_mismatch_task_id_signed", [_HISTORICAL_CORRUPTED]),
])
def test_default_entry_rejected_request_keeps_the_previous_receipt(
    harness: dict, default_entry: dict, recovery: bool, rejections: int,
    damage: str | None, expected: list[str] | None,
) -> None:
    """A dispatched, B refused before any lease lookup, C must still reconcile A."""
    _record_other_task_lease(harness)
    _approve(harness, "a", NOW)
    assert default_entry["run"]()
    lease_a = default_entry["dispatched"][0]
    receipt_a = _read_status(harness)["tasks"][1][bridge.ISSUANCE_FIELD]
    for index in range(rejections):
        _approve(harness, f"b{index}", NOW, status="pending")
        assert default_entry["run"]()
        assert not default_entry["run"]()
    history = _read_status(harness)["tasks"][1][bridge.ISSUANCE_HISTORY_FIELD]
    assert history[0] == receipt_a and len(history) == rejections
    if damage is not None:
        _mutate_historical_record(harness, lease_a, damage)
    later = NOW + timedelta(minutes=6)
    request = _approve(harness, "c", later)
    calls = ["secret", "dispatch"]
    if recovery:
        _interrupt_issuance(harness, request, later)
        _lease_for(harness, request, later)
        calls = ["dispatch"]
    _assert_settled(
        harness, default_entry, now=later, expected=expected, calls=calls if expected is None else [],
    )
    assert _read_status(harness)["tasks"][1][bridge.ISSUANCE_HISTORY_FIELD][0] == receipt_a


@pytest.mark.parametrize("path", ["fresh", "recovery_without_lease", "recovery_with_lease"])
@pytest.mark.parametrize("own_first", [False, True])
@pytest.mark.parametrize("change, expected", [
    ("consumed", None),
    ("revoked", None),
    ("consumed_other_issuer", [_HISTORICAL_CORRUPTED]),
    ("consumed_resigned", [_HISTORICAL_CORRUPTED]),
    ("rolled_back", [_HISTORICAL_CORRUPTED]),
    ("deleted", [_HISTORICAL_CORRUPTED]),
    ("listed_twice", [_HISTORICAL_CORRUPTED]),
])
def test_default_entry_listing_and_direct_read_straddle_a_transition(
    harness: dict, default_entry: dict, monkeypatch: pytest.MonkeyPatch,
    path: str, own_first: bool, change: str, expected: list[str] | None,
) -> None:
    """Two reads of one durable lease id are one lease, and only a native transition may separate them."""
    _record_other_task_lease(harness)
    _approve(harness, "a", NOW)
    assert default_entry["run"]()
    lease_a = default_entry["dispatched"][0]
    # Still inside A's validity window: a stale issued snapshot would look active.
    later = NOW + timedelta(minutes=1)
    request = _approve(harness, "c", later)
    if path != "fresh":
        _interrupt_issuance(harness, request, later)
    if path == "recovery_with_lease":
        _lease_for(harness, request, later, lease_id="lease-" + ("0" if own_first else "f") * 32)
    elif path == "recovery_without_lease" and expected is None:
        expected = []
    store = harness["store"]
    harness["store_clock"][0] = later
    issued_a = store.get(lease_a["lease_id"])
    if change in {"rolled_back", "listed_twice"}:
        store.consume(lease_a, consumed_by="test-runner")
    native_list = store.list_keyed_records
    fired: list[str] = []

    def list_then_change():
        listed = native_list()
        if fired:
            return listed
        fired.append(change)
        if change == "revoked":
            store.revoke(lease_a, reason="test-revoke")
        elif change == "rolled_back":
            store._path(lease_a["lease_id"]).write_text(json.dumps(issued_a), encoding="utf-8")
        elif change == "deleted":
            store._path(lease_a["lease_id"]).unlink()
        elif change == "listed_twice":
            listed.append((lease_a["lease_id"], issued_a))
        else:
            store.consume(lease_a, consumed_by="test-runner")
            if change == "consumed_other_issuer":
                _rewrite_record(harness, lease_a["lease_id"], issued_by="test-only-other-issuer")
            elif change == "consumed_resigned":
                resigned = dict(lease_a, nonce="3" * 32)
                resigned["signature"] = sign_lease(resigned, private_key=harness["private_key"])
                _rewrite_record(harness, lease_a["lease_id"], lease=resigned)
        return listed

    before = _store_snapshot(harness)
    monkeypatch.setattr(store, "list_keyed_records", list_then_change)
    assert default_entry["run"](now=later)
    record = _read_status(harness)["tasks"][1][bridge.ISSUANCE_FIELD]
    after = _store_snapshot(harness)
    # Everything but A, whose change the test itself makes, is exactly as it was
    # before the first round: this approval's own lease included.
    assert {k: after[k] for k in before if k != lease_a["lease_id"]} == {
        k: v for k, v in before.items() if k != lease_a["lease_id"]
    }
    if change == "rolled_back":
        assert after[lease_a["lease_id"]] == issued_a
    if expected is None:
        assert record["state"] == "dispatched"
        assert len(default_entry["dispatched"]) == 2
    else:
        assert record["state"] == "blocked"
        assert record["receipt"]["errors"] == [
            *([_NO_ACTIVE_LEASE] if path == "recovery_without_lease" else []), *expected,
        ]
        assert len(default_entry["dispatched"]) == 1
        assert set(after) <= set(before)
    settled = harness["status_path"].read_bytes(), harness["activity_path"].read_bytes(), after
    assert not default_entry["run"](now=later)
    assert settled == (
        harness["status_path"].read_bytes(), harness["activity_path"].read_bytes(), _store_snapshot(harness),
    )


@pytest.mark.parametrize("path", ["fresh", "recovery_without_lease", "recovery_with_lease"])
@pytest.mark.parametrize("expired", [False, True])
@pytest.mark.parametrize("binding", [
    {"candidate_sha": "f" * 40},
    {"manifest_digest": "sha256:" + "f" * 64},
    {"target_environment": "staging"},
    {"approval_id": "test-only-other-approval"},
    {"approval_nonce_digest": "sha256:" + "f" * 64},
    {"request_fingerprint": "sha256:" + "f" * 64},
])
def test_default_entry_current_approval_binding_mismatch_is_not_another_approval(
    harness: dict, default_entry: dict, path: str, expired: bool, binding: dict,
) -> None:
    """A lease signed for this approval but bound elsewhere is neither reused nor revoked."""
    _record_other_task_lease(harness)
    request = _approve(harness, "a", NOW)
    mismatched_at = NOW - timedelta(hours=1) if expired else NOW
    _lease_for(harness, request, mismatched_at, **binding)
    expected = [_CONFLICT, _BINDING_MISMATCH]
    if path != "fresh":
        _interrupt_issuance(harness, request, NOW)
    if path == "recovery_without_lease":
        expected = [_NO_ACTIVE_LEASE if expired else _REQUEST_MISMATCH, *expected]
    elif path == "recovery_with_lease":
        _lease_for(harness, request, NOW)
        if not expired:
            expected = [_MULTIPLE, *expected]
    _assert_settled(harness, default_entry, now=NOW, expected=expected, calls=[])
    assert "test-only-" not in harness["status_path"].read_text() + harness["activity_path"].read_text()


@pytest.mark.parametrize("recovery", [False, True])
def test_default_entry_unverified_binding_mismatch_is_only_unverifiable(
    harness: dict, default_entry: dict, recovery: bool,
) -> None:
    request = _approve(harness, "a", NOW)
    lease = _lease_for(harness, request, NOW)
    _rewrite_record(harness, lease["lease_id"], lease=dict(lease, candidate_sha="f" * 40))
    if recovery:
        _interrupt_issuance(harness, request, NOW)
    _assert_settled(
        harness, default_entry, now=NOW, calls=[],
        expected=[*([_NO_ACTIVE_LEASE] if recovery else []), _HISTORICAL_BAD_SIGNATURE],
    )


@pytest.mark.parametrize("path", ["fresh", "recovery_without_lease", "recovery_with_lease"])
@pytest.mark.parametrize("state", ["consumed", "revoked"])
def test_default_entry_finished_lease_of_this_approval_is_spent(
    harness: dict, default_entry: dict, path: str, state: str,
) -> None:
    """The durable store alone proves the approval was used, even with its receipt lost."""
    request = _approve(harness, "a", NOW)
    used = _lease_for(harness, request, NOW)
    if state == "consumed":
        harness["store"].consume(used, consumed_by="test-runner")
    else:
        harness["store"].revoke(used, reason="test-revoke")
    if path != "fresh":
        _interrupt_issuance(harness, request, NOW)
    if path == "recovery_with_lease":
        _lease_for(harness, request, NOW)
    _assert_settled(
        harness, default_entry, now=NOW, calls=[],
        expected=[*([_NO_ACTIVE_LEASE] if path == "recovery_without_lease" else []), _CONFLICT, _ALREADY_USED],
    )


_SKEW = timedelta(seconds=NOT_BEFORE_SKEW_SECONDS)
_TICK = timedelta(microseconds=1)


@pytest.mark.parametrize("recovery", [False, True])
@pytest.mark.parametrize("state, anchor, offset, accepted", [
    ("consumed", "issued", -_SKEW, True),
    ("consumed", "issued", -_SKEW - _TICK, False),
    ("revoked", "issued", -_SKEW, True),
    ("revoked", "issued", -_SKEW - _TICK, False),
    ("consumed", "expires", timedelta(0), True),
    ("consumed", "expires", _SKEW, True),
    ("consumed", "expires", _SKEW + _TICK, True),
    ("revoked", "expires", _SKEW + _TICK, True),
    ("revoked", "now", timedelta(0), True),
    ("revoked", "now", _SKEW, True),
    ("revoked", "now", _SKEW + _TICK, False),
    ("consumed", "now", _SKEW + _TICK, False),
])
def test_default_entry_terminal_transition_must_fit_the_lease_lifecycle(
    harness: dict, default_entry: dict, recovery: bool,
    state: str, anchor: str, offset: timedelta, accepted: bool,
) -> None:
    _record_other_task_lease(harness)
    _approve(harness, "a", NOW)
    assert default_entry["run"]()
    lease_a = default_entry["dispatched"][0]
    later = NOW + timedelta(minutes=10)
    if state == "consumed":
        harness["store"].consume(lease_a, consumed_by="test-runner")
    else:
        harness["store"].revoke(lease_a, reason="test-revoke")
    base = {"issued": NOW, "expires": NOW + timedelta(minutes=5), "now": later}[anchor]
    _rewrite_record(harness, lease_a["lease_id"], **{f"{state}_at": (base + offset).isoformat()})
    request = _approve(harness, "c", later)
    calls = ["secret", "dispatch"]
    if recovery:
        _interrupt_issuance(harness, request, later)
        _lease_for(harness, request, later)
        calls = ["dispatch"]
    _assert_settled(
        harness, default_entry, now=later,
        expected=None if accepted else [_HISTORICAL_CORRUPTED], calls=calls if accepted else [],
    )


@pytest.mark.parametrize("recovery", [False, True])
@pytest.mark.parametrize("changes", [
    {"consumed_at": NOW.isoformat()},
    {"revoked_reason": "test-only-reason"},
])
def test_default_entry_issued_record_with_transition_data_is_inconsistent(
    harness: dict, default_entry: dict, recovery: bool, changes: dict,
) -> None:
    request = _approve(harness, "a", NOW)
    lease = _lease_for(harness, request, NOW)
    _rewrite_record(harness, lease["lease_id"], **changes)
    if recovery:
        _interrupt_issuance(harness, request, NOW)
    _assert_settled(
        harness, default_entry, now=NOW, calls=[],
        expected=[*([_NO_ACTIVE_LEASE] if recovery else []), _HISTORICAL_CORRUPTED],
    )


@pytest.mark.parametrize("others, own, expected, revoke", [
    ((), 0, ["issuing reservation has no durable lease record"], False),
    ((), 1, None, False),
    (("finished", "finished"), 1, None, False),
    (("finished",), 0, [_NO_ACTIVE_LEASE], False),
    (("active",), 0, [_REQUEST_MISMATCH, _OTHER_ACTIVE], False),
    (("active",), 1, [_MULTIPLE, _OTHER_ACTIVE], True),
    (("active", "active"), 0, [_MULTIPLE, _OTHER_ACTIVE], False),
    (("active", "damaged"), 0, [_REQUEST_MISMATCH, _OTHER_ACTIVE, _HISTORICAL_BAD_SIGNATURE], False),
    (("damaged", "damaged"), 0, [_NO_ACTIVE_LEASE, _HISTORICAL_BAD_SIGNATURE], False),
    (("damaged",), 1, [_HISTORICAL_BAD_SIGNATURE], False),
    (("damaged", "damaged"), 1, [_HISTORICAL_BAD_SIGNATURE], False),
    (("active", "damaged"), 1, [_MULTIPLE, _OTHER_ACTIVE, _HISTORICAL_BAD_SIGNATURE], False),
    (("damaged",), 2, [_CONFLICT, _MULTIPLE, _HISTORICAL_BAD_SIGNATURE], False),
])
def test_default_entry_recovery_counts_only_confirmed_leases(
    harness: dict, default_entry: dict, others: tuple[str, ...], own: int,
    expected: list[str] | None, revoke: bool,
) -> None:
    _record_other_task_lease(harness)
    request = _approve(harness, "current", NOW)
    _interrupt_issuance(harness, request, NOW)
    # Create in one order, then name the files so enumeration follows *others*.
    for index, kind in enumerate(others):
        prior = dict(request, approval_id=f"approval-old-{index}", nonce=f"nonce-old-{index}")
        lease = _lease_for(
            harness, prior, NOW - timedelta(hours=1) if kind == "finished" else NOW,
            lease_id=f"lease-{index:032x}",
        )
        if kind == "damaged":
            lease["signature"]["value"] = "00" * 64
            _rewrite_record(harness, lease["lease_id"], lease=lease)
    own_ids = {_lease_for(harness, request, NOW)["lease_id"] for _ in range(own)}
    _assert_settled(
        harness, default_entry, now=NOW, expected=expected,
        calls=["dispatch"] if expected is None else [], revoked=own_ids if revoke else set(),
    )


_OWN_KINDS = {
    "valid": [],
    "bad_signature": [_BAD_SIGNATURE],
    "naive_expires": [_BAD_TIMESTAMP_FORMAT],
    "overflow_expires": [_TIMESTAMP_OVERFLOW],
    "reversed_window": [_INVALID_WINDOW],
    "not_before_exceeded": [_NOT_YET_VALID],
    "max_ttl_exceeded": [_MAX_TTL_EXCEEDED],
    "release_id_mismatch": [_RELEASE_ID_MISMATCH],
    "expired": ["release request or lease expired"],
}


def _own_leases(harness: dict, request: dict, kinds: tuple[str, ...]) -> list[str]:
    """Persist one lease per kind for *request*; ids fix the enumeration order."""
    ids = []
    for index, kind in enumerate(kinds):
        at = NOW - timedelta(hours=1) if kind == "expired" else NOW
        lease = _lease_for(harness, request, at, lease_id=f"lease-{index:032x}")
        if kind not in {"valid", "expired"}:
            _damage_current_lease(harness, lease, kind)
        ids.append(lease["lease_id"])
    return ids


@pytest.mark.parametrize("recovery", [False, True])
@pytest.mark.parametrize("reverse", [False, True])
@pytest.mark.parametrize("kinds", [
    *(("valid", kind) for kind in _OWN_KINDS if kind != "valid"),
    ("bad_signature", "bad_signature"),
    ("bad_signature", "naive_expires"),
])
def test_default_entry_unconfirmed_duplicate_revokes_nothing(
    harness: dict, default_entry: dict, recovery: bool, reverse: bool, kinds: tuple[str, ...],
) -> None:
    """Records that merely claim this approval are not confirmed duplicates."""
    _record_other_task_lease(harness)
    request = _approve(harness, "a", NOW)
    kinds = tuple(reversed(kinds)) if reverse else kinds
    _own_leases(harness, request, kinds)
    if recovery:
        _interrupt_issuance(harness, request, NOW)
    reasons = list(dict.fromkeys(reason for kind in kinds for reason in _OWN_KINDS[kind]))
    _assert_settled(harness, default_entry, now=NOW, expected=[_CONFLICT, *reasons], calls=[])


@pytest.mark.parametrize("recovery", [False, True])
@pytest.mark.parametrize("kinds", [("valid",), ("valid", "valid"), ("valid", "bad_signature")])
@pytest.mark.parametrize("material", [None, "test-only-invalid-public-key"])
def test_default_entry_unverifiable_current_leases_are_kept(
    harness: dict, default_entry: dict, monkeypatch: pytest.MonkeyPatch,
    recovery: bool, kinds: tuple[str, ...], material: str | None,
) -> None:
    """Without verification material no conflict is known, so nothing is revoked."""
    _record_other_task_lease(harness)
    request = _approve(harness, "a", NOW)
    _own_leases(harness, request, kinds)
    if recovery:
        _interrupt_issuance(harness, request, NOW)
    if material is None:
        monkeypatch.delenv("ODP_RELEASE_LEASE_PUBLIC_KEY")
    else:
        monkeypatch.setenv("ODP_RELEASE_LEASE_PUBLIC_KEY", material)
    _assert_settled(harness, default_entry, now=NOW, expected=[_MATERIAL_UNAVAILABLE], calls=[])
    monkeypatch.setenv("ODP_RELEASE_LEASE_PUBLIC_KEY", harness["public_pem"].decode())
    settled = harness["status_path"].read_bytes(), _store_snapshot(harness)
    assert not default_entry["run"]()
    assert settled == (harness["status_path"].read_bytes(), _store_snapshot(harness))


@pytest.mark.parametrize("recovery", [False, True])
@pytest.mark.parametrize("damaged_at", [None, 0, 1, 2])
def test_default_entry_confirmed_duplicates_are_revoked_and_only_those(
    harness: dict, default_entry: dict, recovery: bool, damaged_at: int | None,
) -> None:
    _record_other_task_lease(harness)
    request = _approve(harness, "a", NOW)
    kinds = ["valid", "valid"]
    if damaged_at is not None:
        kinds.insert(damaged_at, "bad_signature")
    ids = _own_leases(harness, request, tuple(kinds))
    if recovery:
        _interrupt_issuance(harness, request, NOW)
    _assert_settled(
        harness, default_entry, now=NOW, calls=[],
        expected=[
            _CONFLICT, *([] if damaged_at is None else [_BAD_SIGNATURE]), *([_MULTIPLE] if recovery else []),
        ],
        revoked=set(ids) if damaged_at is None else set(),
    )


@pytest.mark.parametrize("recovery", [False, True])
@pytest.mark.parametrize("shape", ["listed_twice", "copied_record"])
def test_default_entry_one_current_lease_seen_twice_is_not_a_duplicate(
    harness: dict, default_entry: dict, monkeypatch: pytest.MonkeyPatch, recovery: bool, shape: str,
) -> None:
    """Two rows naming one durable lease id prove no second lease to clean up."""
    request = _approve(harness, "a", NOW)
    lease_id = _lease_for(harness, request, NOW)["lease_id"]
    if recovery:
        _interrupt_issuance(harness, request, NOW)
    store = harness["store"]
    if shape == "listed_twice":
        native_list = store.list_keyed_records
        monkeypatch.setattr(store, "list_keyed_records", lambda: native_list() * 2)
    else:
        copy_id = "lease-" + "f" * 32
        store._path(copy_id).write_text(json.dumps(dict(store.get(lease_id), lease_id=copy_id)), encoding="utf-8")
    _assert_settled(
        harness, default_entry, now=NOW, calls=[],
        expected=[*([_NO_ACTIVE_LEASE] if recovery else []), _HISTORICAL_CORRUPTED],
    )


@pytest.mark.parametrize("recovery", [False, True])
@pytest.mark.parametrize("malformed", [
    ["test-only-entry"], [None],
    [{"state": "dispatched", "receipt": {}}],
    [{"state": "issued"}],
    [{"state": "blocked", "receipt": {"lease_id": 7}}],
    [{"state": "blocked"}],
    [{"state": "issuing", "receipt": None}],
    [{"state": "blocked", "receipt": {}}],
])
def test_default_entry_unusable_history_refuses_and_is_kept(
    harness: dict, default_entry: dict, recovery: bool, malformed: object,
) -> None:
    status = _read_status(harness)
    status["tasks"][1][bridge.ISSUANCE_HISTORY_FIELD] = malformed
    harness["status_path"].write_text(json.dumps(status), encoding="utf-8")
    request = _approve(harness, "a", NOW)
    if recovery:
        _interrupt_issuance(harness, request, NOW)
        _lease_for(harness, request, NOW)
    _assert_settled(harness, default_entry, now=NOW, expected=[_HISTORICAL_CORRUPTED], calls=[])
    # A later approval has nowhere trustworthy to archive the previous receipt.
    # Preserve both it and the damaged evidence instead of normalizing damage.
    previous = _read_status(harness)["tasks"][1][bridge.ISSUANCE_FIELD]
    _approve(harness, "b", NOW, status="pending")
    assert not default_entry["run"]()
    task = _read_status(harness)["tasks"][1]
    assert task[bridge.ISSUANCE_HISTORY_FIELD] == malformed
    assert task[bridge.ISSUANCE_FIELD] == previous
    assert not default_entry["run"]()


_LOOKUP_FAILED = "durable lease state lookup failed"
_PATHS = ("fresh", "recovery")


def _unread_twin(harness: dict, lease: dict, change: str) -> dict | None:
    """Return this approval's durable record after *change*, always from the intact one."""
    record = copy.deepcopy(harness["store"].get(lease["lease_id"]))
    if change in {"consumed", "revoked"}:
        actor = "consumed_by" if change == "consumed" else "revoked_reason"
        record.update({"state": change, f"{change}_at": NOW.isoformat(), actor: "test-only-actor"})
    elif change == "bad_signature":
        record["lease"]["signature"]["value"] = "00" * 64
    elif change == "missing_signature":
        record["lease"].pop("signature")
    elif change == "resigned_payload":
        record["lease"]["nonce"] = "3" * 32
        record["lease"]["signature"] = sign_lease(record["lease"], private_key=harness["private_key"])
    elif change == "missing_lease":
        record["lease"] = None
    elif change == "deleted":
        return None
    elif change == "unknown_state":
        record["state"] = "test-only-unknown-state"
    else:
        field, value = change.split("=", 1)
        record[field] = value
    return record


_SNAPSHOT_CONTRADICTIONS = [
    "bad_signature", "missing_signature", "resigned_payload", "missing_lease",
    "lease_id=lease-" + "9" * 32,
    "issued_at=2026-09-04T11:58:00+00:00",
    "expires_at=2026-09-04T13:00:00+00:00",
    "request_fingerprint=sha256:" + "9" * 64,
    "approval_id=test-only-other-approval",
    "approval_nonce_digest=sha256:" + "9" * 64,
    "issued_by=test-only-other-issuer",
    "consumed_at=2026-09-04T12:00:00+00:00",
    "consumed_by=test-only-actor",
    "revoked_at=2026-09-04T12:00:00+00:00",
    "revoked_reason=test-only-actor",
]


def _write_record(harness: dict, lease_id: str, record: dict | None) -> None:
    path = harness["store"]._path(lease_id)
    if record is None:
        path.unlink()
    else:
        path.write_text(json.dumps(record), encoding="utf-8")


@pytest.mark.parametrize("path", _PATHS)
@pytest.mark.parametrize("damaged_side", ["direct", "listed"])
@pytest.mark.parametrize("change", _SNAPSHOT_CONTRADICTIONS)
def test_default_entry_current_lease_snapshots_must_agree(
    harness: dict, default_entry: dict, monkeypatch: pytest.MonkeyPatch,
    path: str, damaged_side: str, change: str,
) -> None:
    """The listing and the direct read disagree on this approval's own lease: do nothing to it."""
    _record_other_task_lease(harness)
    request = _approve(harness, "a", NOW)
    lease = _lease_for(harness, request, NOW)
    if path == "recovery":
        _interrupt_issuance(harness, request, NOW)
    store = harness["store"]
    intact, twin = copy.deepcopy(store.get(lease["lease_id"])), _unread_twin(harness, lease, change)
    listed, direct = (intact, twin) if damaged_side == "direct" else (twin, intact)
    native_list = store.list_keyed_records
    fired: list[str] = []

    def list_keyed_records():
        rows = native_list()
        if fired:
            return rows
        fired.append(change)
        _write_record(harness, lease["lease_id"], direct)
        return [(key, copy.deepcopy(listed) if key == lease["lease_id"] else row) for key, row in rows]

    monkeypatch.setattr(store, "list_keyed_records", list_keyed_records)
    revocations = _count_revocations(harness, monkeypatch)
    assert default_entry["run"]()
    record = _read_status(harness)["tasks"][1][bridge.ISSUANCE_FIELD]
    assert record["state"] == "blocked"
    assert record["receipt"]["errors"] == [
        *([_NO_ACTIVE_LEASE] if path == "recovery" else []), _HISTORICAL_CORRUPTED,
    ]
    assert json.loads(store._path(lease["lease_id"]).read_text()) == direct
    assert "test-only-" not in harness["status_path"].read_text() + harness["activity_path"].read_text()
    settled = harness["status_path"].read_bytes(), harness["activity_path"].read_bytes(), _store_snapshot(harness)
    assert not default_entry["run"]()
    assert settled == (
        harness["status_path"].read_bytes(), harness["activity_path"].read_bytes(), _store_snapshot(harness),
    )
    assert default_entry["calls"] == [] and revocations == []


def _count_revocations(harness: dict, monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Record successful native revocations, not CAS refusals of changed records."""
    asked: list[str] = []
    native_revoke = harness["store"].revoke

    def revoke(lease, *, reason, expected_record=None):
        result = native_revoke(lease, reason=reason, expected_record=expected_record)
        asked.append(lease["lease_id"])
        return result

    monkeypatch.setattr(harness["store"], "revoke", revoke)
    return asked


@pytest.mark.parametrize("path", _PATHS)
@pytest.mark.parametrize("change, expected", [
    ("consumed", [_CONFLICT, _ALREADY_USED]),
    ("revoked", [_CONFLICT, _ALREADY_USED]),
    ("deleted", [_HISTORICAL_CORRUPTED]),
    ("unknown_state", ["durable lease state is unknown", _HISTORICAL_CORRUPTED]),
    ("lookup_failed", [_LOOKUP_FAILED]),
])
def test_default_entry_current_lease_leaves_issued_between_reads(
    harness: dict, default_entry: dict, monkeypatch: pytest.MonkeyPatch,
    path: str, change: str, expected: list[str],
) -> None:
    _record_other_task_lease(harness)
    request = _approve(harness, "a", NOW)
    lease = _lease_for(harness, request, NOW)
    if path == "recovery":
        _interrupt_issuance(harness, request, NOW)
        if change in {"consumed", "revoked", "deleted"}:
            expected = [_NO_ACTIVE_LEASE, *expected]
    store = harness["store"]
    native_list, native_get = store.list_keyed_records, store.get
    twin = None if change == "lookup_failed" else _unread_twin(harness, lease, change)
    armed: list[str] = []

    def list_keyed_records():
        rows = native_list()
        if change == "lookup_failed":
            armed.append(change)
        else:
            _write_record(harness, lease["lease_id"], twin)
        return rows

    def get(lease_id):
        if armed:
            armed.clear()
            raise LeaseStateError("test-only-transient")
        return native_get(lease_id)

    monkeypatch.setattr(store, "list_keyed_records", list_keyed_records)
    monkeypatch.setattr(store, "get", get)
    revocations = _count_revocations(harness, monkeypatch)
    assert default_entry["run"]()
    monkeypatch.setattr(store, "list_keyed_records", native_list)
    monkeypatch.setattr(store, "get", native_get)
    record = _read_status(harness)["tasks"][1][bridge.ISSUANCE_FIELD]
    assert record["state"] == "blocked"
    assert record["receipt"]["errors"] == expected
    settled = harness["status_path"].read_bytes(), harness["activity_path"].read_bytes(), _store_snapshot(harness)
    assert not default_entry["run"]()
    assert settled == (
        harness["status_path"].read_bytes(), harness["activity_path"].read_bytes(), _store_snapshot(harness),
    )
    assert default_entry["calls"] == [] and revocations == []
    assert "test-only-" not in harness["status_path"].read_text() + harness["activity_path"].read_text()


@pytest.mark.parametrize("path", _PATHS)
@pytest.mark.parametrize("change", [
    "consumed", "revoked", "deleted", "lookup_failed", *_SNAPSHOT_CONTRADICTIONS,
])
def test_default_entry_lease_is_read_again_before_dispatch(
    harness: dict, default_entry: dict, monkeypatch: pytest.MonkeyPatch, path: str, change: str,
) -> None:
    """Whatever happened to the durable lease after reconciliation, a stale one is not sent."""
    request = _approve(harness, "a", NOW)
    if path == "recovery":
        _lease_for(harness, request, NOW)
        _interrupt_issuance(harness, request, NOW)
    store = harness["store"]
    native_get = store.get
    broken: list[str] = []
    changed: list[tuple[str, dict | None]] = []

    def get(lease_id):
        if broken:
            raise LeaseStateError("test-only-transient")
        return native_get(lease_id)

    def commit(config, status):
        # The receipt commit is the last slow step before dispatch.
        landed = harness["commit"](config, status)
        issuance = status["tasks"][1][bridge.ISSUANCE_FIELD]
        if issuance["state"] == "issued" and not changed:
            lease = native_get(issuance["receipt"]["lease_id"])["lease"]
            twin = native_get(lease["lease_id"])
            if change == "lookup_failed":
                broken.append(change)
            else:
                twin = _unread_twin(harness, lease, change)
                _write_record(harness, lease["lease_id"], twin)
            changed.append((lease["lease_id"], twin))
        return landed

    monkeypatch.setattr(store, "get", get)
    revocations = _count_revocations(harness, monkeypatch)
    assert default_entry["run"](commit=commit)
    record = _read_status(harness)["tasks"][1][bridge.ISSUANCE_FIELD]
    if change == "lookup_failed":
        assert record["state"] == "issued" and record["dispatch"] == "pending"
        assert record["receipt"]["errors"] == []
        assert "dispatch" not in default_entry["calls"] and revocations == []
        settled = harness["status_path"].read_bytes(), harness["activity_path"].read_bytes()
        assert not default_entry["run"]()
        assert settled == (harness["status_path"].read_bytes(), harness["activity_path"].read_bytes())
        broken.clear()
        assert default_entry["run"]()
        assert len(default_entry["dispatched"]) == 1
        assert default_entry["dispatched"][0]["lease_id"] == changed[0][0]
        assert default_entry["calls"].count("secret") == (path == "fresh")
        assert not default_entry["run"]() and revocations == []
        assert len(default_entry["dispatched"]) == 1
        return
    assert record["state"] == "blocked"
    expected = [_CONFLICT, _ALREADY_USED if change in {"consumed", "revoked"} else _HISTORICAL_CORRUPTED]
    # The final history pass uses the native verifier too, retaining its safe
    # signature classification rather than collapsing it into a generic fault.
    if change in {"bad_signature", "missing_signature"}:
        expected.append(bridge._HISTORICAL_SIGNATURE_UNVERIFIABLE)
    assert record["receipt"]["errors"] == expected
    lease_id, twin = changed[0]
    assert record["receipt"]["lease_id"] == lease_id
    file = store._path(lease_id)
    assert (json.loads(file.read_text()) if file.exists() else None) == twin
    settled = harness["status_path"].read_bytes(), harness["activity_path"].read_bytes()
    assert not default_entry["run"]()
    assert settled == (harness["status_path"].read_bytes(), harness["activity_path"].read_bytes())
    assert "dispatch" not in default_entry["calls"] and revocations == []


@pytest.fixture(params=["local", "gcs"])
def isolated_native_store(harness: dict, monkeypatch: pytest.MonkeyPatch, request):
    """Run the real native backends; only the GCS transport is in memory."""
    writes = []
    if request.param == "local":
        store = harness["store"]

        def replace(lease_id, record):
            _write_record(harness, lease_id, record)
    else:
        from google.cloud import storage

        class NotFound(Exception):
            pass

        class PreconditionFailed(Exception):
            pass

        records = {}

        class Blob:
            def __init__(self, name):
                self.name = name
                self.generation = None

            def reload(self):
                if self.name not in records:
                    raise NotFound()
                self.generation = records[self.name][1]

            def download_as_text(self, *, if_generation_match):
                payload, generation = records[self.name]
                if generation != if_generation_match:
                    raise PreconditionFailed()
                return payload

            def upload_from_string(self, payload, *, content_type, if_generation_match):
                # Real GCS encodes text before attempting the generation CAS.
                payload.encode("utf-8")
                current = records.get(self.name)
                if (current[1] if current else 0) != if_generation_match:
                    raise PreconditionFailed()
                records[self.name] = (payload, if_generation_match + 1)
                writes.append(json.loads(payload))

        class Bucket:
            def exists(self):
                return True

            def blob(self, name):
                return Blob(name)

        class Client:
            def bucket(self, name):
                assert name == "unit-test-existing-bucket"
                return Bucket()

            def list_blobs(self, bucket, *, prefix):
                return [Blob(name) for name in sorted(records) if name.startswith(prefix)]

        # An operator's shell may export a token; the store then passes it to the client.
        monkeypatch.delenv("ODP_RELEASE_LEASE_GCS_ACCESS_TOKEN", raising=False)
        monkeypatch.setattr(storage, "Client", Client)
        store = LeaseStateStore(harness["config"]["release_lease_issuer"]["state_uri"], require_existing=True)
        harness["store"] = store
        monkeypatch.setattr(bridge, "LeaseStateStore", lambda *a, **kw: store)

        def replace(lease_id, record):
            blob = store._remote._blob(lease_id)
            if record is None:
                records.pop(blob.name, None)
            else:
                generation = records.get(blob.name, (None, 0))[1]
                blob.upload_from_string(json.dumps(record), content_type="application/json", if_generation_match=generation)

    harness["native_writes"] = writes
    return store, replace, writes


@pytest.mark.parametrize("path", _PATHS)
@pytest.mark.parametrize("change", ["request_replaced", "receipt_replaced", "task_removed"])
def test_default_entry_final_durable_read_reloads_exact_authorization(
    harness: dict, default_entry: dict, isolated_native_store, monkeypatch: pytest.MonkeyPatch,
    path: str, change: str,
) -> None:
    store, _, _ = isolated_native_store
    request = _approve(harness, "a", NOW)
    if path == "recovery":
        _lease_for(harness, request, NOW)
        _interrupt_issuance(harness, request, NOW)
    native_get = store.get
    competing = []

    def get(lease_id):
        row = native_get(lease_id)
        status = _read_status(harness)
        task = status["tasks"][1]
        if not competing and task.get(bridge.ISSUANCE_FIELD, {}).get("state") == "issued":
            if change == "request_replaced":
                # Same fingerprint, different exact authorization.
                task[bridge.REQUEST_FIELD]["approved_at"] = (NOW - timedelta(seconds=1)).isoformat()
            elif change == "receipt_replaced":
                task[bridge.ISSUANCE_FIELD]["operator_audit"] = "competing-writer"
            else:
                status["tasks"].pop(1)
            harness["status_path"].write_text(json.dumps(status), encoding="utf-8")
            competing.append(copy.deepcopy(status))
        return row

    monkeypatch.setattr(store, "get", get)
    assert default_entry["run"]()
    assert competing and _read_status(harness) == competing[0]
    assert "dispatch" not in default_entry["calls"]
    if change == "receipt_replaced":
        # This cycle cannot overwrite the competing receipt. On a later cycle
        # its explicit pending checkpoint may resume the same valid original,
        # retaining the competing writer's audit field and never re-signing.
        original_id = competing[0]["tasks"][1][bridge.ISSUANCE_FIELD]["receipt"]["lease_id"]
        assert default_entry["run"]()
        record = _read_status(harness)["tasks"][1][bridge.ISSUANCE_FIELD]
        assert record["operator_audit"] == "competing-writer"
        assert len(default_entry["dispatched"]) == 1
        assert default_entry["dispatched"][0]["lease_id"] == original_id
        assert not default_entry["run"]()
        assert len(default_entry["dispatched"]) == 1
    else:
        assert not default_entry["run"]()
        assert _read_status(harness) == competing[0]
        assert "dispatch" not in default_entry["calls"]
    assert default_entry["calls"].count("secret") == (path == "fresh")


@pytest.mark.parametrize("path", _PATHS)
@pytest.mark.parametrize("change", ["signature", "issued_by", "revoked_reason", "approval_id"])
def test_default_entry_cleanup_compares_the_complete_record_inside_native_transition(
    harness: dict, default_entry: dict, isolated_native_store, monkeypatch: pytest.MonkeyPatch,
    path: str, change: str,
) -> None:
    store, replace, _ = isolated_native_store
    request = _approve(harness, "a", NOW)
    lease = _lease_for(harness, request, NOW)
    # A verified lease of a withdrawn approval is eligible for cleanup on
    # recovery. Fresh issuance reaches the same cleanup after final admission.
    if path == "recovery":
        _interrupt_issuance(harness, request, NOW)
        _withdraw(harness)
    else:
        # Withdraw after lease reconciliation but before final admission.
        native_key = bridge._resolve_public_key

        def key(*args, **kwargs):
            result = native_key(*args, **kwargs)
            _withdraw(harness)
            return result

        monkeypatch.setattr(bridge, "_resolve_public_key", key)
    original = store.revoke
    competitors = []

    def revoke(presented, *, reason, **kwargs):
        twin = store.get(presented["lease_id"])
        if change == "signature":
            twin["lease"]["signature"]["value"] = "00" * 64
        else:
            twin[change] = "competing-writer"
        replace(presented["lease_id"], twin)
        competitors.append(copy.deepcopy(twin))
        return original(presented, reason=reason, **kwargs)

    monkeypatch.setattr(store, "revoke", revoke)
    assert default_entry["run"]()
    assert competitors and store.get(lease["lease_id"]) == competitors[0]
    assert _read_status(harness)["tasks"][1][bridge.ISSUANCE_FIELD]["state"] == "blocked"
    assert not default_entry["run"]()
    assert store.get(lease["lease_id"]) == competitors[0]
    assert default_entry["calls"] == []


@pytest.mark.parametrize("path", _PATHS)
@pytest.mark.parametrize("where", ["same_task", "other_task", "archive"])
@pytest.mark.parametrize("element", [
    None, 7, {}, {"state": "blocked", "receipt": {"lease_id": None}},
    {"state": "issuing", "receipt": {"lease_id": None}},
    {"state": "blocked", "request_fingerprint": "sha256:" + "1" * 64, "receipt": {"lease_id": None}},
    {"state": "issuing", "approval_nonce_digest": "sha256:" + "2" * 64, "receipt": {"lease_id": None}},
])
def test_default_entry_every_history_element_needs_nonce_evidence(
    harness: dict, default_entry: dict, isolated_native_store, path: str, where: str, element,
) -> None:
    store, _, _ = isolated_native_store
    request = _approve(harness, "a", NOW)
    if path == "recovery":
        _lease_for(harness, request, NOW)
        _interrupt_issuance(harness, request, NOW)
    status = _read_status(harness)
    owner = status["tasks"][1] if where == "same_task" else {"id": "OTHER-TASK-999"}
    owner[bridge.ISSUANCE_HISTORY_FIELD] = [element]
    if where == "other_task":
        status["tasks"].append(owner)
    elif where == "archive":
        archive = harness["root"] / "ai-task-archive/tasks"
        archive.mkdir(parents=True)
        (archive / "other.json").write_text(json.dumps({"task": owner}), encoding="utf-8")
    harness["status_path"].write_text(json.dumps(status), encoding="utf-8")
    durable = store.list_records()
    assert default_entry["run"]()
    task = _read_status(harness)["tasks"][1]
    assert task[bridge.ISSUANCE_FIELD]["state"] == "blocked"
    assert _HISTORICAL_CORRUPTED in task[bridge.ISSUANCE_FIELD]["receipt"]["errors"]
    assert store.list_records() == durable
    assert not default_entry["run"]()
    assert store.list_records() == durable and default_entry["calls"] == []
    if where == "same_task":
        assert task[bridge.ISSUANCE_HISTORY_FIELD] == [element]
    elif where == "other_task":
        assert _read_status(harness)["tasks"][2] == owner


@pytest.mark.parametrize("path", _PATHS)
def test_default_entry_refusal_preserves_other_known_lease_lookup_pointers(
    harness: dict, default_entry: dict, isolated_native_store, path: str,
) -> None:
    store, replace, _ = isolated_native_store
    request = _approve(harness, "a", NOW)
    prior = _lease_for(harness, dict(request, approval_id="old", nonce="old"), NOW)
    if path == "recovery":
        _interrupt_issuance(harness, request, NOW)
    assert default_entry["run"]()
    receipt = _read_status(harness)["tasks"][1][bridge.ISSUANCE_FIELD]["receipt"]
    assert prior["lease_id"] in receipt["related_lease_ids"]
    assert not default_entry["run"]()
    row = store.get(prior["lease_id"])
    row["lease"] = None
    replace(prior["lease_id"], row)
    later = NOW + timedelta(minutes=6)
    _approve(harness, "b", later)
    assert default_entry["run"](now=later)
    assert _HISTORICAL_CORRUPTED in _read_status(harness)["tasks"][1][bridge.ISSUANCE_FIELD]["receipt"]["errors"]
    assert not default_entry["run"](now=later)
    assert store.get(prior["lease_id"]) == row
    assert default_entry["calls"] == []


@pytest.mark.parametrize("path", _PATHS)
@pytest.mark.parametrize("condition", ["normal", "expired_prior", "legacy_expired_prior"])
def test_default_entry_native_backends_continue_only_once(
    harness: dict, default_entry: dict, isolated_native_store, path: str, condition: str,
) -> None:
    store, _, _ = isolated_native_store
    request = _approve(harness, "a", NOW)
    if condition == "expired_prior":
        _lease_for(harness, dict(request, approval_id="approval-old", nonce="nonce-old"), NOW - timedelta(hours=1))
    elif condition == "legacy_expired_prior":
        store.record_issued(build_lease(
            task_id=TASK_ID, release_id=harness["manifest"]["release_id"],
            candidate_sha=CANDIDATE_SHA, manifest_digest=harness["manifest"]["manifest_digest"],
            target_environment="dev", private_key=harness["private_key"],
            issued_at=NOW - timedelta(hours=1), ttl_seconds=300,
        ))
    if path == "recovery":
        _lease_for(harness, request, NOW)
        _interrupt_issuance(harness, request, NOW)
    _assert_settled(
        harness, default_entry, now=NOW, expected=None,
        calls=["dispatch"] if path == "recovery" else ["secret", "dispatch"],
    )


@pytest.mark.parametrize("path", _PATHS)
@pytest.mark.parametrize("condition", ["expired", "blocked"])
def test_default_entry_final_durable_read_rechecks_time_and_blockers(
    harness: dict, default_entry: dict, isolated_native_store, monkeypatch: pytest.MonkeyPatch,
    path: str, condition: str,
) -> None:
    store, _, _ = isolated_native_store
    request = _approve(harness, "a", NOW)
    if path == "recovery":
        _lease_for(harness, request, NOW)
        _interrupt_issuance(harness, request, NOW)
    original = store.get
    clock = [NOW]
    fired = []

    def get(lease_id):
        row = original(lease_id)
        status = _read_status(harness)
        if not fired and status["tasks"][1].get(bridge.ISSUANCE_FIELD, {}).get("state") == "issued":
            fired.append(True)
            if condition == "expired":
                clock[0] = NOW + timedelta(minutes=6)
            else:
                status["blockers"].append({"task_id": TASK_ID, "status": "open"})
                harness["status_path"].write_text(json.dumps(status), encoding="utf-8")
        return row

    monkeypatch.setattr(store, "get", get)
    assert default_entry["run"](clock=lambda: clock[0])
    receipt = _read_status(harness)["tasks"][1][bridge.ISSUANCE_FIELD]
    assert receipt["state"] == ("expired_before_dispatch" if condition == "expired" else "blocked")
    assert receipt["receipt"]["lease_id"] is not None
    assert not default_entry["run"](clock=lambda: clock[0])
    assert "dispatch" not in default_entry["calls"]


@pytest.mark.parametrize("path", _PATHS)
@pytest.mark.parametrize("where", ["other_task", "archive"])
@pytest.mark.parametrize("legacy", ["nonce_only", "blocked", "issuing"])
def test_default_entry_recognizes_intact_legacy_nonce_audits(
    harness: dict, default_entry: dict, isolated_native_store, path: str, where: str, legacy: str,
) -> None:
    _approve(harness, "a", NOW)
    entry = {"request_fingerprint": "sha256:" + "1" * 64, "approval_nonce_digest": "sha256:" + "2" * 64}
    if legacy != "nonce_only":
        entry.update(state=legacy, receipt={"lease_id": None})
    owner = {"id": "OTHER-TASK-999", bridge.ISSUANCE_HISTORY_FIELD: [entry]}
    status = _read_status(harness)
    if where == "other_task":
        status["tasks"].append(owner)
        harness["status_path"].write_text(json.dumps(status), encoding="utf-8")
    else:
        archive = harness["root"] / "ai-task-archive/tasks"
        archive.mkdir(parents=True)
        (archive / "other.json").write_text(json.dumps({"task": owner}), encoding="utf-8")
    if path == "recovery":
        current = _read_status(harness)["tasks"][1][bridge.REQUEST_FIELD]
        _lease_for(harness, current, NOW)
        _interrupt_issuance(harness, current, NOW)
    _assert_settled(
        harness, default_entry, now=NOW, expected=None,
        calls=["dispatch"] if path == "recovery" else ["secret", "dispatch"],
    )


@pytest.mark.parametrize("path", _PATHS)
def test_default_entry_replaced_reservation_cannot_erase_unknown_issuance(
    harness: dict, default_entry: dict, isolated_native_store, monkeypatch: pytest.MonkeyPatch, path: str,
) -> None:
    store, replace, _ = isolated_native_store
    request = _approve(harness, "a", NOW)
    known = []
    if path == "recovery":
        known.append(_lease_for(harness, request, NOW)["lease_id"])
        _interrupt_issuance(harness, request, NOW)
        resolve = bridge._resolve_public_key

        def key(*args, **kwargs):
            result = resolve(*args, **kwargs)
            _approve(harness, "b", NOW)
            return result

        monkeypatch.setattr(bridge, "_resolve_public_key", key)
    else:
        persist = store.record_issued

        def issue(lease, **kwargs):
            result = persist(lease, **kwargs)
            known.append(lease["lease_id"])
            _approve(harness, "b", NOW)
            return result

        monkeypatch.setattr(store, "record_issued", issue)
    assert default_entry["run"]() is (path == "fresh")
    task = _read_status(harness)["tasks"][1]
    assert task[bridge.REQUEST_FIELD]["approval_id"] == "approval-b"
    assert task[bridge.ISSUANCE_FIELD]["state"] == "issuing"
    row = store.get(known[0])
    row["lease"] = None  # No longer discoverable through task enumeration.
    replace(known[0], row)
    # Disable the fault injection, not the native issuer or verification path.
    if path == "recovery":
        monkeypatch.setattr(bridge, "_resolve_public_key", resolve)
    else:
        monkeypatch.setattr(store, "record_issued", persist)
    assert default_entry["run"]()
    task = _read_status(harness)["tasks"][1]
    assert task[bridge.ISSUANCE_FIELD]["state"] == "blocked"
    assert _HISTORICAL_CORRUPTED in task[bridge.ISSUANCE_FIELD]["receipt"]["errors"]
    assert task[bridge.ISSUANCE_HISTORY_FIELD][0]["state"] == "issuing"
    assert not default_entry["run"]()
    assert store.get(known[0]) == row
    assert default_entry["calls"] == (["secret"] if path == "fresh" else [])


@pytest.mark.parametrize("failure", ["readback", "persist_unknown"])
def test_default_entry_failed_issuance_keeps_a_pointer_or_uncertainty(
    harness: dict, default_entry: dict, isolated_native_store, monkeypatch: pytest.MonkeyPatch, failure: str,
) -> None:
    store, replace, _ = isolated_native_store
    _approve(harness, "a", NOW)
    original_issue = store.record_issued
    ids = []
    original_get = store.get

    def issue(lease, **kwargs):
        result = original_issue(lease, **kwargs)
        ids.append(lease["lease_id"])
        if failure == "persist_unknown":
            raise LeaseStateError("test-only-lost-write-ack")
        return result

    def get(lease_id):
        if ids:
            raise LeaseStateError("test-only-readback-failed")
        return original_get(lease_id)

    monkeypatch.setattr(store, "record_issued", issue)
    monkeypatch.setattr(store, "get", get)
    # v23: lost write ack and transient readback failure cannot exclude the
    # checkpointed original lease, so both retain `issuing` without blocking.
    assert default_entry["run"]()
    task = _read_status(harness)["tasks"][1]
    assert task[bridge.ISSUANCE_FIELD]["state"] == "issuing"
    receipt = task[bridge.ISSUANCE_FIELD]["receipt"]
    assert ids[0] in [r["lease_id"] for r in receipt["owned_lease_receipts"]]
    assert not default_entry["run"]()
    assert _read_status(harness)["tasks"][1][bridge.ISSUANCE_FIELD]["state"] == "issuing"
    assert len(ids) == 1 and default_entry["calls"] == ["secret"]
    monkeypatch.setattr(store, "get", original_get)

    # Recovery path (a): when the fault clears and the original is intact,
    # the same approval recovers and delivers that exact lease once without re-signing.
    snapshot_ok = copy.deepcopy(original_get(ids[0]))
    saved_status = harness["status_path"].read_bytes()
    assert default_entry["run"]()
    recovered = _read_status(harness)["tasks"][1][bridge.ISSUANCE_FIELD]
    assert recovered["state"] == "dispatched"
    assert recovered["receipt"]["lease_id"] == ids[0]
    assert default_entry["calls"] == ["secret", "dispatch"]
    assert len(ids) == 1

    # Recovery path (b): restore the issuing reservation and corrupt the record;
    # a subsequent approval must still be refused with _HISTORICAL_CORRUPTED.
    harness["status_path"].write_bytes(saved_status)
    row = copy.deepcopy(snapshot_ok)
    row["lease"] = None
    replace(ids[0], row)
    later = NOW + timedelta(minutes=6)
    _approve(harness, "b", later)
    assert default_entry["run"](now=later)
    assert _HISTORICAL_CORRUPTED in _read_status(harness)["tasks"][1][bridge.ISSUANCE_FIELD]["receipt"]["errors"]
    assert not default_entry["run"](now=later)
    assert original_get(ids[0]) == row
    assert len(ids) == 1 and default_entry["calls"] == ["secret", "dispatch"]


@pytest.mark.parametrize("change", _SNAPSHOT_CONTRADICTIONS)
def test_default_entry_cleanup_reads_the_lease_again(
    harness: dict, default_entry: dict, monkeypatch: pytest.MonkeyPatch, change: str,
) -> None:
    """A withdrawal retires this approval's lease only while its record is still the same."""
    request = _approve(harness, "a", NOW)
    lease = _lease_for(harness, request, NOW)
    _interrupt_issuance(harness, request, NOW)
    _withdraw(harness)
    twin = _unread_twin(harness, lease, change)
    native_resolve = bridge._resolve_public_key

    def resolve(*args, **kwargs):
        # Runs after both reconciliation reads and before any cleanup.
        _write_record(harness, lease["lease_id"], twin)
        return native_resolve(*args, **kwargs)

    monkeypatch.setattr(bridge, "_resolve_public_key", resolve)
    revocations, asked = _count_revocations(harness, monkeypatch), []
    counted = harness["store"].revoke

    def revoke(presented, **kwargs):
        asked.append(presented["lease_id"])
        return counted(presented, **kwargs)

    monkeypatch.setattr(harness["store"], "revoke", revoke)
    assert default_entry["run"]()
    assert _read_status(harness)["tasks"][1][bridge.ISSUANCE_FIELD]["state"] == "blocked"
    assert json.loads(harness["store"]._path(lease["lease_id"]).read_text()) == twin
    assert not default_entry["run"]()
    assert default_entry["calls"] == [] and revocations == [] and asked == [lease["lease_id"]]


@pytest.mark.parametrize("path", _PATHS)
@pytest.mark.parametrize("field", ["issued_at", "expires_at", "request_fingerprint", "approval_id",
                                   "approval_nonce_digest", "issued_by"])
def test_default_entry_current_record_must_match_its_signed_lease(
    harness: dict, default_entry: dict, monkeypatch: pytest.MonkeyPatch, path: str, field: str,
) -> None:
    """Both reads agree, but the record's own fields contradict the lease it holds."""
    request = _approve(harness, "a", NOW)
    lease = _lease_for(harness, request, NOW)
    _rewrite_record(harness, lease["lease_id"], **{field: None})
    if path == "recovery":
        _interrupt_issuance(harness, request, NOW)
    revocations = _count_revocations(harness, monkeypatch)
    _assert_settled(
        harness, default_entry, now=NOW, calls=[],
        expected=[*([_NO_ACTIVE_LEASE] if path == "recovery" else []), _HISTORICAL_CORRUPTED],
    )
    assert revocations == []


# Every shape is signed with the configured key and inside its validity window;
# only the native document rules can tell that it was never a usable lease.
_NATIVE_INVALID = [
    {"schema_version": 2}, {"schema_version": None}, {"schema_version": "1"},
    {"schema_version": True}, {"schema_version": 1.0},
    {"nonce": "test-only-nonce"}, {"release_id": ""}, {"candidate_sha": "test-only-sha"},
    {"manifest_digest": "test-only-digest"}, {"target_environment": "test-only-env"},
    {"allowed_action": "TEST-ONLY"}, {"request_fingerprint": "test-only-fp"},
    {"approval_id": " "}, {"approval_nonce_digest": "test-only-digest"},
    {"lineage_recovery": {"test-only": 1}},
    *({"-": field} for field in ("schema_version", "release_id", "candidate_sha", "manifest_digest",
                                 "target_environment", "allowed_action", "nonce")),
]


def _native_invalid_lease(harness: dict, prior: dict, at: datetime, shape: dict) -> dict:
    lease = _lease_for(harness, prior, at)
    changes = {k: v for k, v in shape.items() if k != "-"}
    lease.update(changes)
    if "-" in shape:
        lease.pop(shape["-"])
    lease["signature"] = sign_lease(lease, private_key=harness["private_key"])
    _rewrite_record(harness, lease["lease_id"], lease=lease, **{
        k: v for k, v in changes.items()
        if k in {"request_fingerprint", "approval_id", "approval_nonce_digest"}
    })
    return lease


@pytest.mark.parametrize("path", ["fresh", "recovery_without_lease", "recovery_with_lease"])
@pytest.mark.parametrize("state", ["issued", "expired", "consumed", "revoked"])
@pytest.mark.parametrize("shape", _NATIVE_INVALID, ids=lambda shape: "-".join(map(str, *shape.items())))
def test_default_entry_other_lease_must_pass_the_native_rules(
    harness: dict, default_entry: dict, monkeypatch: pytest.MonkeyPatch,
    path: str, state: str, shape: dict,
) -> None:
    """A signed, timely record the native verifier refuses is unknown, never an active lease."""
    _record_other_task_lease(harness)
    request = _approve(harness, "a", NOW)
    prior = dict(request, approval_id="approval-old", nonce="nonce-old")
    lease = _native_invalid_lease(harness, prior, NOW - timedelta(hours=1) if state == "expired" else NOW, shape)
    if state in {"consumed", "revoked"}:
        actor = {"consumed": "consumed_by", "revoked": "revoked_reason"}[state]
        _rewrite_record(harness, lease["lease_id"], **{
            "state": state, f"{state}_at": NOW.isoformat(), actor: "test-runner",
        })
    if path != "fresh":
        _interrupt_issuance(harness, request, NOW)
    if path == "recovery_with_lease":
        _lease_for(harness, request, NOW)
    revocations = _count_revocations(harness, monkeypatch)
    _assert_settled(
        harness, default_entry, now=NOW, calls=[],
        expected=[*([_NO_ACTIVE_LEASE] if path == "recovery_without_lease" else []), _HISTORICAL_CORRUPTED],
    )
    assert revocations == []
    assert "test-only-" not in harness["status_path"].read_text() + harness["activity_path"].read_text()


@pytest.mark.parametrize("path", ["fresh", "recovery_with_lease"])
@pytest.mark.parametrize("second", ["active", "unsupported"])
def test_default_entry_active_count_keeps_confirmed_and_unknown_apart(
    harness: dict, default_entry: dict, path: str, second: str,
) -> None:
    request = _approve(harness, "a", NOW)
    _lease_for(harness, dict(request, approval_id="approval-old-0", nonce="nonce-old-0"), NOW)
    other = dict(request, approval_id="approval-old-1", nonce="nonce-old-1")
    if second == "active":
        _lease_for(harness, other, NOW)
    else:
        _native_invalid_lease(harness, other, NOW, {"schema_version": 2})
    own = None
    if path != "fresh":
        _interrupt_issuance(harness, request, NOW)
        own = _lease_for(harness, request, NOW)
    record_errors = _OTHER_ACTIVE, *([_HISTORICAL_CORRUPTED] if second == "unsupported" else [])
    durable = _store_snapshot(harness)
    assert default_entry["run"]()
    errors = _read_status(harness)["tasks"][1][bridge.ISSUANCE_FIELD]["receipt"]["errors"]
    assert sorted(errors) == sorted([*([_MULTIPLE] if own else []), *record_errors])
    after = _store_snapshot(harness)
    assert {k for k in durable if durable[k] != after[k]} == ({own["lease_id"]} if (own and second == "active") else set())
    assert not default_entry["run"]()
    assert _store_snapshot(harness) == after and default_entry["calls"] == []


_DAMAGED_CONTAINERS = [
    {"state": "blocked"}, {"state": "issuing"}, {"state": "blocked", "receipt": {"lease_id": None}},
    {"state": "dispatched", "receipt": {"lease_id": "lease-" + "9" * 32}},
    {}, "", "test-only-not-a-list", 0, 7, False, True, None,
]


@pytest.mark.parametrize("current", ["none", "other_approval", "other_blocked", "issuing", "issuing_with_lease"])
@pytest.mark.parametrize("container", _DAMAGED_CONTAINERS, ids=lambda value: json.dumps(value)[:40])
def test_default_entry_history_that_is_not_a_list_is_refused_and_kept(
    harness: dict, default_entry: dict, monkeypatch: pytest.MonkeyPatch, current: str, container: object,
) -> None:
    """The writer only ever stores a list; anything else is damage that no receipt may replace."""
    _record_other_task_lease(harness)
    later = NOW
    if current.startswith("other"):
        _approve(harness, "old", NOW, **({"status": "pending"} if current == "other_blocked" else {}))
        assert default_entry["run"]()
        later = NOW + timedelta(minutes=6)
    request = _approve(harness, "a", later)
    if current.startswith("issuing"):
        _interrupt_issuance(harness, request, later)
    if current == "issuing_with_lease":
        _lease_for(harness, request, later)
    status = _read_status(harness)
    status["tasks"][1][bridge.ISSUANCE_HISTORY_FIELD] = copy.deepcopy(container)
    harness["status_path"].write_text(json.dumps(status), encoding="utf-8")
    receipt = status["tasks"][1].get(bridge.ISSUANCE_FIELD)
    calls, durable = list(default_entry["calls"]), _store_snapshot(harness)
    logged = harness["activity_path"].read_text() if harness["activity_path"].exists() else ""
    revocations = _count_revocations(harness, monkeypatch)

    for cycle in range(3):
        changed = default_entry["run"](now=later)
        task = _read_status(harness)["tasks"][1]
        assert task[bridge.ISSUANCE_HISTORY_FIELD] == container
        assert type(task[bridge.ISSUANCE_HISTORY_FIELD]) is type(container)
        if current.startswith("other"):
            # The earlier approval's receipt has nowhere to go, so it stays.
            assert not changed and task[bridge.ISSUANCE_FIELD] == receipt
        else:
            assert changed is (cycle == 0)
            assert task[bridge.ISSUANCE_FIELD]["state"] == "blocked"
            assert task[bridge.ISSUANCE_FIELD]["receipt"]["errors"] == [_HISTORICAL_CORRUPTED]
        added = [json.loads(line) for line in harness["activity_path"].read_text()[len(logged):].splitlines()]
        assert [(e["type"], e["approval_id"], e["errors"]) for e in added] == [
            ("release_lease_issue_blocked", "approval-a", [_HISTORICAL_CORRUPTED])
        ]
    assert default_entry["calls"] == calls and revocations == []
    assert _store_snapshot(harness) == durable
    assert "test-only-" not in harness["activity_path"].read_text()


@pytest.mark.parametrize("where", ["other_task", "archived_task"])
@pytest.mark.parametrize("container", [{"state": "blocked"}, "test-only-not-a-list", None])
def test_default_entry_nonce_check_refuses_an_unreadable_history(
    harness: dict, default_entry: dict, where: str, container: object,
) -> None:
    """A spent nonce cannot be ruled out where the history cannot be read."""
    _approve(harness, "a", NOW)
    owner = {"id": "OTHER-TASK-999", bridge.ISSUANCE_HISTORY_FIELD: container}
    if where == "other_task":
        status = _read_status(harness)
        status["tasks"].append(owner)
        harness["status_path"].write_text(json.dumps(status), encoding="utf-8")
    else:
        archive = harness["root"] / "ai-task-archive/tasks"
        archive.mkdir(parents=True)
        (archive / "OTHER-TASK-999.json").write_text(json.dumps({"task": owner}), encoding="utf-8")
    _assert_settled(harness, default_entry, now=NOW, expected=[_HISTORICAL_CORRUPTED], calls=[])
    if where == "other_task":
        assert _read_status(harness)["tasks"][2] == owner


@pytest.mark.parametrize("state", ["test-only-state", "", None, 7, {"test-only": 1}, ["issued"]])
@pytest.mark.parametrize("lease", [False, True])
def test_default_entry_current_receipt_in_an_unknown_state_is_kept(
    harness: dict, default_entry: dict, monkeypatch: pytest.MonkeyPatch, state: object, lease: bool,
) -> None:
    """A receipt of this approval that names no known step may already have been dispatched."""
    request = _approve(harness, "a", NOW)
    _interrupt_issuance(harness, request, NOW)
    if lease:
        _lease_for(harness, request, NOW)
    status = _read_status(harness)
    status["tasks"][1][bridge.ISSUANCE_FIELD]["state"] = state
    harness["status_path"].write_text(json.dumps(status), encoding="utf-8")
    before, durable = harness["status_path"].read_bytes(), _store_snapshot(harness)
    revocations = _count_revocations(harness, monkeypatch)
    for _ in range(2):
        assert not default_entry["run"]()
        entries = [json.loads(line) for line in harness["activity_path"].read_text().splitlines()]
        assert [e["errors"] for e in entries] == [[_HISTORICAL_CORRUPTED]]
    assert harness["status_path"].read_bytes() == before and _store_snapshot(harness) == durable
    assert default_entry["calls"] == [] and revocations == []


@pytest.mark.parametrize("recovery", [False, True])
@pytest.mark.parametrize("expires_at", [
    (NOW + timedelta(minutes=5)).replace(tzinfo=None).isoformat(),
    "9999-12-31T23:59:59-14:00",
    1,
])
def test_default_entry_uncomparable_request_expiry_is_refused(
    harness: dict, default_entry: dict, recovery: bool, expires_at: object,
) -> None:
    request = dict(_approve(harness, "a", NOW), expires_at=expires_at)
    _set_request(harness, request)
    if recovery:
        _interrupt_issuance(harness, request, NOW)
        _lease_for(harness, request, NOW)
    _assert_settled(
        harness, default_entry, now=NOW, calls=[],
        expected=["release request timestamps cannot establish expiry"],
    )


@pytest.mark.parametrize("message", sorted(bridge._FIXED_DIAGNOSTICS))
def test_sanitize_categories_are_stable_exact_and_payload_free(message: str) -> None:
    assert bridge._sanitize_errors([message]) == [message]
    if message not in bridge._RECONCILIATION_DIAGNOSTICS:
        return
    extended = bridge._sanitize_errors([message + " test-only-provider-payload"])
    assert extended != [message]
    assert "test-only-provider-payload" not in json.dumps(extended)
    assert bridge._sanitize_errors([
        "existing unconsumed lease in state store could not be reconciled"
    ]) == ["lease validation failed"]


def test_sanitize_errors_unknown_text_maps_to_fixed_message() -> None:
    """Unknown diagnostics are replaced, not truncated or redacted in place."""
    fake_sig = "abcdef0123456789" * 8
    sanitized = bridge._sanitize_errors([f"verification failed for value {fake_sig} in store"])
    assert sanitized == ["lease validation failed"]
    assert fake_sig not in sanitized[0]


def test_sanitize_errors_state_store_sentinel_mapping() -> None:
    """_sanitize_errors maps known diagnostic categories to safe sentinel codes."""
    test_cases = [
        ("BEGIN PRIVATE KEY\nMIIEvAIBAD...", "private key error"),
        ("lease.signature must be an object with algorithm, key_id, and value", "lease signature format is invalid"),
        ("lease.signature.value is not valid hex", "lease signature format is invalid"),
        ("lease.signature.value must be a hex string", "lease signature format is invalid"),
        ("lease missing required field: signature", "lease signature format is invalid"),
        ("algorithm Ed25519 does not match signature expectation", "lease signature algorithm is invalid"),
        ("key_id abc123 does not match expected signature key", "lease signature key_id does not match configured verification key"),
        ("InvalidSignature: hash mismatch", "lease signature does not verify against the configured public key"),
        ("lease.issued_at must be an RFC3339 timestamp with a timezone", "lease timestamp must be RFC3339 with a timezone"),
        ("lease.expires_at must be an RFC3339 timestamp with a timezone", "lease timestamp must be RFC3339 with a timezone"),
        ("lease missing required field: issued_at", "lease timestamp must be RFC3339 with a timezone"),
        ("lease missing required field: expires_at", "lease timestamp must be RFC3339 with a timezone"),
        ("lease timestamps are outside the comparable range", "lease timestamps are outside the comparable range"),
        ("lease.expires_at must be after lease.issued_at", "lease validity window is invalid"),
        ("lease validity window exceeds the maximum 86400 seconds", "lease validity window exceeds maximum TTL"),
        ("lease is not valid until 2099-01-01T00:00:00+00:00; current time is 2026-09-04T12:00:00+00:00", "lease is not yet valid"),
        ("durable lease release_id does not match manifest", "durable lease release_id does not match manifest"),
        ("lease.schema_version must be 1; actual value does not match", "lease schema_version does not match expected version"),
        ("durable lease state lookup failed", "durable lease state lookup failed"),
        ("permission denied reading gs://bucket/prefix", "lease state store access denied"),
    ]
    for raw, expected_sentinel in test_cases:
        result = bridge._sanitize_errors([raw])
        assert len(result) == 1, f"Expected 1 result for {raw!r}, got {result}"
        assert result[0] == expected_sentinel, f"For {raw!r}: expected {expected_sentinel!r}, got {result[0]!r}"
        assert bridge._sanitize_errors(result) == result
        assert "2099-01-01T00:00:00+00:00" not in result[0]
    assert bridge._sanitize_errors([
        "lease.issued_at must be an RFC3339 timestamp with a timezone",
        "lease.expires_at must be an RFC3339 timestamp with a timezone",
    ]) == ["lease timestamp must be RFC3339 with a timezone"]


def test_fresh_issuance_succeeds_when_historical_prior_approval_lease_is_expired(harness: dict) -> None:
    """Historical expired prior-approval lease in state=issued does not block a fresh valid Human/Ops approval.

    The expired historical lease remains unmodified in durable state store; exactly one newly
    bound lease is issued and dispatched after its canonical receipt commits.
    """
    prior_request = copy.deepcopy(harness["request"])
    prior_request["approval_id"] = "approval-prior-20260904-000"
    prior_request["nonce"] = "prior-one-time-nonce-000"
    prior_fp = bridge.request_fingerprint(TASK_ID, prior_request)

    expired_time = NOW - timedelta(hours=2)
    prior_lease = build_lease(
        task_id=TASK_ID,
        release_id=str(harness["manifest"]["release_id"]),
        candidate_sha=CANDIDATE_SHA,
        manifest_digest=harness["manifest"]["manifest_digest"],
        target_environment="dev",
        allowed_action="deploy",
        private_key=harness["private_key"],
        ttl_seconds=300,
        issued_at=expired_time,
        request_fingerprint=prior_fp,
        approval_id="approval-prior-20260904-000",
        approval_nonce_digest=bridge._safe_digest("prior-one-time-nonce-000"),
    )
    harness["store"].record_issued(prior_lease)

    # Install fresh valid Human/Ops request for the same task with a new nonce and approval ID
    fresh_request = copy.deepcopy(harness["request"])
    fresh_request["approval_id"] = "approval-fresh-20260904-002"
    fresh_request["nonce"] = "fresh-one-time-nonce-002"
    current_status = _read_status(harness)
    current_status["tasks"][1][bridge.REQUEST_FIELD] = fresh_request
    current_status["tasks"][1].pop(bridge.ISSUANCE_FIELD, None)
    harness["status_path"].write_text(json.dumps(current_status), encoding="utf-8")

    dispatches: list[dict] = []
    assert _run(harness, lambda **kwargs: dispatches.append(kwargs))
    assert len(dispatches) == 1
    new_lease = dispatches[0]["lease"]
    assert new_lease["lease_id"] != prior_lease["lease_id"]
    assert new_lease["approval_id"] == "approval-fresh-20260904-002"
    assert dispatches[0]["request"]["nonce"] == "fresh-one-time-nonce-002"

    # Prove historical lease remains completely unmodified in durable store (state=issued)
    prior_record = harness["store"].get(prior_lease["lease_id"])
    assert prior_record is not None
    assert prior_record["state"] == "issued"
    assert prior_record["lease"]["lease_id"] == prior_lease["lease_id"]

    # Prove newly bound lease is persisted as issued
    new_record = harness["store"].get(new_lease["lease_id"])
    assert new_record is not None
    assert new_record["state"] == "issued"
    assert new_record["approval_id"] == "approval-fresh-20260904-002"

    # Prove canonical receipt committed before dispatch
    task_after = _read_status(harness)["tasks"][1]
    assert task_after[bridge.ISSUANCE_FIELD]["state"] == "dispatched"
    assert task_after[bridge.ISSUANCE_FIELD]["receipt"]["lease_id"] == new_lease["lease_id"]
    assert task_after[bridge.ISSUANCE_FIELD]["approval_id"] == "approval-fresh-20260904-002"


def test_fresh_issuance_succeeds_when_historical_legacy_lease_lacking_binding_metadata_is_expired(
    harness: dict,
) -> None:
    """Historical signed legacy lease lacking new binding metadata does not block a fresh valid Human/Ops approval.

    The legacy lease (which has valid signature over legacy fields but no request_fingerprint,
    approval_id, or approval_nonce_digest) is demonstrably expired and remains unmodified in
    durable store.
    """
    expired_time = NOW - timedelta(hours=3)
    legacy_lease = build_lease(
        task_id=TASK_ID,
        release_id=str(harness["manifest"]["release_id"]),
        candidate_sha=CANDIDATE_SHA,
        manifest_digest=harness["manifest"]["manifest_digest"],
        target_environment="dev",
        allowed_action="deploy",
        private_key=harness["private_key"],
        ttl_seconds=300,
        issued_at=expired_time,
    )
    assert "request_fingerprint" not in legacy_lease
    assert "approval_id" not in legacy_lease
    assert "approval_nonce_digest" not in legacy_lease
    harness["store"].record_issued(legacy_lease)

    # Fresh valid Human/Ops request
    fresh_request = copy.deepcopy(harness["request"])
    fresh_request["approval_id"] = "approval-fresh-legacy-test-001"
    fresh_request["nonce"] = "fresh-legacy-test-nonce-001"
    current_status = _read_status(harness)
    current_status["tasks"][1][bridge.REQUEST_FIELD] = fresh_request
    current_status["tasks"][1].pop(bridge.ISSUANCE_FIELD, None)
    harness["status_path"].write_text(json.dumps(current_status), encoding="utf-8")

    dispatches: list[dict] = []
    assert _run(harness, lambda **kwargs: dispatches.append(kwargs))
    assert len(dispatches) == 1
    new_lease = dispatches[0]["lease"]
    assert new_lease["lease_id"] != legacy_lease["lease_id"]
    assert new_lease["approval_id"] == "approval-fresh-legacy-test-001"

    # Legacy lease remains unmodified in durable state
    legacy_record = harness["store"].get(legacy_lease["lease_id"])
    assert legacy_record is not None
    assert legacy_record["state"] == "issued"
    assert "request_fingerprint" not in legacy_record["lease"]

    # Canonical status records the newly bound lease
    task_after = _read_status(harness)["tasks"][1]
    assert task_after[bridge.ISSUANCE_FIELD]["state"] == "dispatched"
    assert task_after[bridge.ISSUANCE_FIELD]["receipt"]["lease_id"] == new_lease["lease_id"]


def test_issuing_recovery_succeeds_with_expired_historical_record_alongside_current_recoverable_lease(
    harness: dict,
) -> None:
    """An expired historical lease in durable store does not prevent recovery of the exact current recoverable lease.

    The historical record is left unmodified; the exact current lease is recovered and dispatched
    without re-signing.
    """
    # Expired historical lease
    prior_lease = build_lease(
        task_id=TASK_ID,
        release_id=str(harness["manifest"]["release_id"]),
        candidate_sha=CANDIDATE_SHA,
        manifest_digest=harness["manifest"]["manifest_digest"],
        target_environment="dev",
        allowed_action="deploy",
        private_key=harness["private_key"],
        ttl_seconds=300,
        issued_at=NOW - timedelta(hours=2),
        request_fingerprint="sha256:" + "a" * 64,
        approval_id="approval-prior-hist-001",
        approval_nonce_digest="sha256:" + "b" * 64,
    )
    harness["store"].record_issued(prior_lease)

    # Current exact recoverable lease
    fp = bridge.request_fingerprint(TASK_ID, harness["request"])
    current_lease = build_lease(
        task_id=TASK_ID,
        release_id=str(harness["manifest"]["release_id"]),
        candidate_sha=CANDIDATE_SHA,
        manifest_digest=harness["manifest"]["manifest_digest"],
        target_environment="dev",
        allowed_action="deploy",
        private_key=harness["private_key"],
        ttl_seconds=300,
        issued_at=NOW,
        request_fingerprint=fp,
        approval_id=str(harness["request"].get("approval_id") or ""),
        approval_nonce_digest=bridge._safe_digest(harness["request"].get("nonce")),
        github_repository=harness["config"]["release_lease_issuer"]["github_repository"],
        dispatch_ref=harness["config"]["release_lease_issuer"].get("dispatch_ref", bridge.DEFAULT_DISPATCH_REF),
        dispatch_ref_sha=CANDIDATE_SHA,
    )
    harness["store"].record_issued(current_lease)

    # Set task to issuing reservation matching current request
    current_status = _read_status(harness)
    task = current_status["tasks"][1]
    task[bridge.ISSUANCE_FIELD] = bridge._issuance_record(
        state="issuing",
        task_id=TASK_ID,
        request=harness["request"],
        fingerprint=fp,
        settings=harness["config"]["release_lease_issuer"],
        receipt=bridge._receipt(
            None, errors=[], issued_at=NOW,
            github_repository=harness["config"]["release_lease_issuer"]["github_repository"],
            dispatch_ref=harness["config"]["release_lease_issuer"].get("dispatch_ref", bridge.DEFAULT_DISPATCH_REF),
            dispatch_ref_sha=CANDIDATE_SHA,
        ),
        updated_at=NOW,
    )
    harness["status_path"].write_text(json.dumps(current_status), encoding="utf-8")

    dispatches: list[dict] = []
    assert _run(
        harness,
        lambda **kwargs: dispatches.append(kwargs),
        loader=lambda _: pytest.fail("recovery must not reload signing key"),
    )
    assert len(dispatches) == 1
    assert dispatches[0]["lease"]["lease_id"] == current_lease["lease_id"]

    # Historical lease is untouched
    prior_record = harness["store"].get(prior_lease["lease_id"])
    assert prior_record is not None
    assert prior_record["state"] == "issued"

    # Current lease is still issued and status updated
    current_record = harness["store"].get(current_lease["lease_id"])
    assert current_record is not None
    assert current_record["state"] == "issued"

    task_after = _read_status(harness)["tasks"][1]
    assert task_after[bridge.ISSUANCE_FIELD]["state"] == "dispatched"
    assert task_after[bridge.ISSUANCE_FIELD]["receipt"]["lease_id"] == current_lease["lease_id"]


def test_fresh_issuance_blocks_when_unrelated_lease_is_genuinely_active(harness: dict) -> None:
    """A genuinely active unexpired lease for a different approval blocks fresh issuance fail-closed without revoking."""
    active_unrelated = build_lease(
        task_id=TASK_ID,
        release_id=str(harness["manifest"]["release_id"]),
        candidate_sha=CANDIDATE_SHA,
        manifest_digest=harness["manifest"]["manifest_digest"],
        target_environment="dev",
        allowed_action="deploy",
        private_key=harness["private_key"],
        ttl_seconds=300,
        issued_at=NOW,
        request_fingerprint="sha256:" + "d" * 64,
        approval_id="other-active-approval",
        approval_nonce_digest="sha256:" + "e" * 64,
    )
    harness["store"].record_issued(active_unrelated)

    dispatches: list[dict] = []
    assert _run(
        harness,
        lambda **kwargs: dispatches.append(kwargs),
        loader=lambda _: pytest.fail("active conflict must not load signing key"),
    )
    assert dispatches == []

    # Unrelated active lease must NOT be revoked
    unrelated_record = harness["store"].get(active_unrelated["lease_id"])
    assert unrelated_record is not None
    assert unrelated_record["state"] == "issued"

    task_after = _read_status(harness)["tasks"][1]
    assert task_after[bridge.ISSUANCE_FIELD]["state"] == "blocked"
    assert task_after[bridge.ISSUANCE_FIELD]["receipt"]["errors"] == [
        "another approval has an active durable lease"
    ]


def test_fresh_issuance_blocks_when_historical_lease_has_unprovable_expiry_due_to_invalid_signature(
    harness: dict,
) -> None:
    """A historical lease whose signature does not verify cannot prove expiry and blocks fail-closed."""
    tampered_lease = build_lease(
        task_id=TASK_ID,
        release_id=str(harness["manifest"]["release_id"]),
        candidate_sha=CANDIDATE_SHA,
        manifest_digest=harness["manifest"]["manifest_digest"],
        target_environment="dev",
        allowed_action="deploy",
        private_key=harness["private_key"],
        ttl_seconds=300,
        issued_at=NOW - timedelta(hours=2),
    )
    tampered_lease["signature"]["value"] = "f" * 128  # corrupt signature
    harness["store"].record_issued(tampered_lease)

    dispatches: list[dict] = []
    assert _run(
        harness,
        lambda **kwargs: dispatches.append(kwargs),
        loader=lambda _: pytest.fail("unprovable expiry must not load signing key"),
    )
    assert dispatches == []

    # Tampered lease is not revoked (exact ownership not proven)
    tampered_record = harness["store"].get(tampered_lease["lease_id"])
    assert tampered_record is not None
    assert tampered_record["state"] == "issued"

    task_after = _read_status(harness)["tasks"][1]
    assert task_after[bridge.ISSUANCE_FIELD]["state"] == "blocked"


def test_fresh_issuance_blocks_when_historical_lease_has_malformed_expiry_timestamp(
    harness: dict,
) -> None:
    """A lease with malformed/unparseable expiry timestamp cannot prove expiry and blocks fail-closed."""
    malformed_lease = build_lease(
        task_id=TASK_ID,
        release_id=str(harness["manifest"]["release_id"]),
        candidate_sha=CANDIDATE_SHA,
        manifest_digest=harness["manifest"]["manifest_digest"],
        target_environment="dev",
        allowed_action="deploy",
        private_key=harness["private_key"],
        ttl_seconds=300,
        issued_at=NOW - timedelta(hours=2),
    )
    malformed_lease["expires_at"] = "invalid-iso-date"
    # Note: re-recording directly in store
    path = harness["store"]._path(malformed_lease["lease_id"])
    record = {
        "lease_id": malformed_lease["lease_id"],
        "state": "issued",
        "issued_at": malformed_lease["issued_at"],
        "issued_by": "supervisor",
        "expires_at": "invalid-iso-date",
        "lease": malformed_lease,
    }
    path.write_text(json.dumps(record), encoding="utf-8")

    dispatches: list[dict] = []
    assert _run(
        harness,
        lambda **kwargs: dispatches.append(kwargs),
        loader=lambda _: pytest.fail("malformed expiry must not load signing key"),
    )
    assert dispatches == []

    task_after = _read_status(harness)["tasks"][1]
    assert task_after[bridge.ISSUANCE_FIELD]["state"] == "blocked"


def test_issuing_recovery_blocks_when_unrelated_active_lease_exists_alongside_current_recoverable_lease(
    harness: dict,
) -> None:
    """An unrelated genuinely active lease alongside a recoverable current lease blocks recovery as a conflict."""
    # Unrelated active lease
    active_unrelated = build_lease(
        task_id=TASK_ID,
        release_id=str(harness["manifest"]["release_id"]),
        candidate_sha=CANDIDATE_SHA,
        manifest_digest=harness["manifest"]["manifest_digest"],
        target_environment="dev",
        allowed_action="deploy",
        private_key=harness["private_key"],
        ttl_seconds=300,
        issued_at=NOW,
        request_fingerprint="sha256:" + "d" * 64,
        approval_id="other-active-approval",
        approval_nonce_digest="sha256:" + "e" * 64,
    )
    harness["store"].record_issued(active_unrelated)

    # Current recoverable lease
    fp = bridge.request_fingerprint(TASK_ID, harness["request"])
    current_lease = build_lease(
        task_id=TASK_ID,
        release_id=str(harness["manifest"]["release_id"]),
        candidate_sha=CANDIDATE_SHA,
        manifest_digest=harness["manifest"]["manifest_digest"],
        target_environment="dev",
        allowed_action="deploy",
        private_key=harness["private_key"],
        ttl_seconds=300,
        issued_at=NOW,
        request_fingerprint=fp,
        approval_id=str(harness["request"].get("approval_id") or ""),
        approval_nonce_digest=bridge._safe_digest(harness["request"].get("nonce")),
        github_repository=harness["config"]["release_lease_issuer"]["github_repository"],
        dispatch_ref=harness["config"]["release_lease_issuer"].get("dispatch_ref", bridge.DEFAULT_DISPATCH_REF),
        dispatch_ref_sha=CANDIDATE_SHA,
    )
    harness["store"].record_issued(current_lease)

    current_status = _read_status(harness)
    task = current_status["tasks"][1]
    task[bridge.ISSUANCE_FIELD] = bridge._issuance_record(
        state="issuing",
        task_id=TASK_ID,
        request=harness["request"],
        fingerprint=fp,
        settings=harness["config"]["release_lease_issuer"],
        receipt=bridge._receipt(
            None, errors=[], issued_at=NOW,
            github_repository=harness["config"]["release_lease_issuer"]["github_repository"],
            dispatch_ref=harness["config"]["release_lease_issuer"].get("dispatch_ref", bridge.DEFAULT_DISPATCH_REF),
            dispatch_ref_sha=CANDIDATE_SHA,
        ),
        updated_at=NOW,
    )
    harness["status_path"].write_text(json.dumps(current_status), encoding="utf-8")

    dispatches: list[dict] = []
    assert _run(
        harness,
        lambda **kwargs: dispatches.append(kwargs),
        loader=lambda _: pytest.fail("conflicting recovery must not load signing key"),
    )
    assert dispatches == []

    # Current owned lease was revoked due to conflict; unrelated active lease was not revoked
    assert harness["store"].get(current_lease["lease_id"])["state"] == "revoked"
    assert harness["store"].get(active_unrelated["lease_id"])["state"] == "issued"

    task_after = _read_status(harness)["tasks"][1]
    assert task_after[bridge.ISSUANCE_FIELD]["state"] == "blocked"
    assert task_after[bridge.ISSUANCE_FIELD]["receipt"]["errors"] == [
        "multiple conflicting durable leases were found",
        "another approval has an active durable lease",
    ]



# --------------------------------------------------------------------------
# lineage_recovery (alfloop-dev/odayplus#1783): the Supervisor signs the
# Human/Ops request's binding into the lease; it validates shape only.
# --------------------------------------------------------------------------


def _lineage_recovery(**overrides) -> dict:
    binding = {
        "incident": "alfloop-dev/odayplus#1783",
        "superseded_lease_id": "lease-" + "a" * 32,
        "superseded_manifest_digest": "sha256:" + "d" * 64,
        "superseded_run_id": "33003734001",
        "database_target_digest": "f" * 64,
        "approval_id": "approval-20261201-1783",
    }
    binding.update(overrides)
    return binding


def _use_first_release(harness: dict, monkeypatch: pytest.MonkeyPatch, environment: str) -> None:
    """Point the harness at a real sealed first-release manifest for *environment*."""

    from tests.release.test_first_release_staging_production import SHA, first_release

    monkeypatch.setenv("ODP_CLOUD_RUN_VPC_EGRESS", "ALL_TRAFFIC")
    manifest = first_release()
    stage, registry_env = {
        "staging": ("dev-verified", "dev"),
        "production": ("staging-verified", "staging"),
    }[environment]
    registry = _registry(manifest)
    registry["release"].update(stage=stage, environment=registry_env, admission_target=environment)
    for gate in registry["gates"]:
        gate.update(stage=stage, environment=registry_env, admission_target=environment)
    evidence = harness["root"] / "docs/evidence/gates"
    (evidence / "RELEASE_MANIFEST.json").write_text(json.dumps(manifest), encoding="utf-8")
    (evidence / "RELEASE_GATE_REGISTRY.json").write_text(json.dumps(registry), encoding="utf-8")
    harness["manifest"] = manifest
    harness["registry"] = registry
    harness["request"].update(
        candidate_sha=SHA,
        manifest_digest=manifest["manifest_digest"],
        target_environment=environment,
    )


def _set_request(harness: dict, request: dict) -> None:
    current = _read_status(harness)
    current["tasks"][1][bridge.REQUEST_FIELD] = request
    harness["status_path"].write_text(json.dumps(current), encoding="utf-8")
    harness["request"] = request


@pytest.mark.parametrize("environment", ["staging", "production"])
def test_lineage_recovery_is_signed_into_the_issued_lease(
    harness: dict, monkeypatch: pytest.MonkeyPatch, environment: str
) -> None:
    from delivery_toolchain.release.release_lease import signature_errors, verify_lease

    _use_first_release(harness, monkeypatch, environment)
    request = dict(harness["request"], lineage_recovery=_lineage_recovery())
    _set_request(harness, request)
    calls: list[dict] = []

    assert _run(harness, lambda **kwargs: calls.append(kwargs))

    record = _read_status(harness)["tasks"][1][bridge.ISSUANCE_FIELD]
    assert record["state"] == "dispatched", record["receipt"].get("errors")
    assert len(calls) == 1
    lease = calls[0]["lease"]
    assert lease["lineage_recovery"] == _lineage_recovery()
    assert lease["target_environment"] == environment
    public_key = harness["private_key"].public_key()
    assert signature_errors(lease, public_key=public_key) == []
    assert harness["store"].get(lease["lease_id"])["lease"]["lineage_recovery"] == _lineage_recovery()
    # The binding is part of the request identity the lease is bound to.
    without = {k: v for k, v in request.items() if k != "lineage_recovery"}
    assert lease["request_fingerprint"] == bridge.request_fingerprint(TASK_ID, request)
    assert lease["request_fingerprint"] != bridge.request_fingerprint(TASK_ID, without)
    assert verify_lease(
        lease,
        public_key=public_key,
        state_store=harness["store"],
        expected_task_id=TASK_ID,
        expected_candidate_sha=request["candidate_sha"],
        expected_manifest_digest=request["manifest_digest"],
        expected_environment=environment,
        now=NOW + timedelta(seconds=1),
    ) == []
    # Tampering with the signed binding breaks the Supervisor signature.
    tampered = copy.deepcopy(lease)
    tampered["lineage_recovery"]["database_target_digest"] = "0" * 64
    assert signature_errors(tampered, public_key=public_key) != []


def test_a_first_release_request_without_lineage_recovery_issues_no_binding(
    harness: dict, monkeypatch: pytest.MonkeyPatch
) -> None:
    _use_first_release(harness, monkeypatch, "production")
    _set_request(harness, dict(harness["request"]))
    calls: list[dict] = []

    assert _run(harness, lambda **kwargs: calls.append(kwargs))
    assert len(calls) == 1
    assert "lineage_recovery" not in calls[0]["lease"]


@pytest.mark.parametrize(
    "binding, environment",
    [
        pytest.param(_lineage_recovery(extra="x"), "production", id="unknown-key"),
        pytest.param(
            {k: v for k, v in _lineage_recovery().items() if k != "approval_id"},
            "production",
            id="missing-key",
        ),
        pytest.param(_lineage_recovery(incident="alfloop-dev/odayplus#1"), "production", id="wrong-incident"),
        pytest.param(_lineage_recovery(superseded_lease_id="lease-1"), "production", id="bad-lease-id"),
        pytest.param(
            _lineage_recovery(superseded_manifest_digest="d" * 64), "production", id="bad-manifest-digest"
        ),
        pytest.param(_lineage_recovery(superseded_run_id="0"), "production", id="bad-run-id"),
        pytest.param(
            _lineage_recovery(database_target_digest="F" * 64), "production", id="uppercase-db-digest"
        ),
        pytest.param(_lineage_recovery(approval_id=" "), "production", id="blank-approval"),
        pytest.param(_lineage_recovery(), "dev", id="dev-environment"),
        pytest.param("not-an-object", "production", id="not-an-object"),
        pytest.param(None, "staging", id="null"),
    ],
)
def test_malformed_lineage_recovery_blocks_before_key_or_dispatch(
    harness: dict, binding, environment: str
) -> None:
    request = dict(harness["request"], target_environment=environment, lineage_recovery=binding)
    _set_request(harness, request)

    assert _run(
        harness,
        lambda **_: pytest.fail("a malformed lineage_recovery must never dispatch"),
        loader=lambda _: pytest.fail("a malformed lineage_recovery must stop before Secret Manager"),
    )
    record = _read_status(harness)["tasks"][1][bridge.ISSUANCE_FIELD]
    assert record["state"] == "blocked"
    assert "release_lease_request.lineage_recovery is invalid" in record["receipt"]["errors"]
    assert harness["store"].list_records() == []


def test_lineage_recovery_is_refused_for_a_manifest_that_is_not_a_first_release(harness: dict) -> None:
    request = dict(harness["request"], target_environment="staging", lineage_recovery=_lineage_recovery())

    errors = bridge._exact_binding_errors(request, harness["registry"], harness["manifest"])

    assert any("initial-release manifest" in error for error in errors)
    assert bridge._sanitize_errors(errors) == ["release_lease_request.lineage_recovery is invalid"]
    plain = {k: v for k, v in request.items() if k != "lineage_recovery"}
    assert bridge._exact_binding_errors(plain, harness["registry"], harness["manifest"]) == []


def test_lease_ownership_requires_the_identical_lineage_recovery(harness: dict) -> None:
    request = dict(harness["request"], target_environment="staging", lineage_recovery=_lineage_recovery())
    fingerprint = bridge.request_fingerprint(TASK_ID, request)

    def lease_with(binding) -> dict:
        return build_lease(
            task_id=TASK_ID,
            release_id=harness["manifest"]["release_id"],
            candidate_sha=request["candidate_sha"],
            manifest_digest=request["manifest_digest"],
            target_environment="staging",
            allowed_action="deploy",
            private_key=harness["private_key"],
            issued_at=NOW,
            request_fingerprint=fingerprint,
            approval_id=request["approval_id"],
            approval_nonce_digest=bridge._safe_digest(request["nonce"]),
            lineage_recovery=binding,
        )

    assert bridge._has_exact_lease_ownership(lease_with(_lineage_recovery()), TASK_ID, request)
    assert not bridge._has_exact_lease_ownership(
        lease_with(_lineage_recovery(database_target_digest="0" * 64)), TASK_ID, request
    )
    assert not bridge._has_exact_lease_ownership(lease_with(None), TASK_ID, request)


def test_request_fingerprint_is_unchanged_without_lineage_recovery(harness: dict) -> None:
    request = harness["request"]
    legacy = bridge._stable_digest(
        {
            "task_id": TASK_ID,
            "approval_id": request["approval_id"],
            "approval_nonce_digest": bridge._safe_digest(request["nonce"]),
            "candidate_sha": request["candidate_sha"],
            "manifest_digest": request["manifest_digest"],
            "target_environment": request["target_environment"],
            "action": request["action"],
            "manifest_run_id": request["manifest_run_id"],
        }
    )
    assert bridge.request_fingerprint(TASK_ID, request) == legacy
    bound = dict(request, lineage_recovery=_lineage_recovery())
    other = dict(request, lineage_recovery=_lineage_recovery(superseded_run_id="33003734002"))
    assert len({legacy, bridge.request_fingerprint(TASK_ID, bound), bridge.request_fingerprint(TASK_ID, other)}) == 3


def test_multi_lease_lineage_recovery_is_signed(
    harness: dict, monkeypatch: pytest.MonkeyPatch
) -> None:
    from delivery_toolchain.release.release_lease import verify_lease

    _use_first_release(harness, monkeypatch, "production")
    extra = [
        {
            "lease_id": "lease-" + "b" * 32,
            "manifest_digest": "sha256:" + "e" * 64,
            "run_id": "33003734002",
        }
    ]
    valid_binding = _lineage_recovery(superseded_leases=extra)
    request = dict(harness["request"], lineage_recovery=valid_binding)
    _set_request(harness, request)

    dispatched: list[dict] = []
    assert _run(
        harness,
        lambda **kwargs: dispatched.append(kwargs) or "https://github.com/org/repo/actions/runs/9",
    )
    assert len(dispatched) == 1
    leases = harness["store"].list_records()
    assert len(leases) == 1
    lease = leases[0]["lease"]
    assert lease["lineage_recovery"] == valid_binding
    assert verify_lease(
        lease,
        public_key=harness["private_key"].public_key(),
        state_store=harness["store"],
        expected_task_id=TASK_ID,
        expected_candidate_sha=request["candidate_sha"],
        expected_manifest_digest=request["manifest_digest"],
        expected_environment=request["target_environment"],
        now=NOW,
    ) == []


def test_malformed_superseded_leases_blocks_before_key_or_dispatch(
    harness: dict, monkeypatch: pytest.MonkeyPatch
) -> None:
    _use_first_release(harness, monkeypatch, "production")
    bad_req = dict(
        harness["request"],
        lineage_recovery=_lineage_recovery(superseded_leases=[]),
    )
    _set_request(harness, bad_req)
    assert _run(
        harness,
        lambda **_: pytest.fail("malformed superseded_leases must never dispatch"),
        loader=lambda _: pytest.fail("malformed superseded_leases must stop before Secret Manager"),
    )
    record = _read_status(harness)["tasks"][1][bridge.ISSUANCE_FIELD]
    assert record["state"] == "blocked"
    assert "release_lease_request.lineage_recovery is invalid" in record["receipt"]["errors"]
    assert harness["store"].list_records() == []


@pytest.mark.parametrize("prior_state", ["expired", "active", "unknown"])
@pytest.mark.parametrize("known", [False, True])
def test_v63_recovery_keeps_own_uncertainty_when_only_other_leases_are_listed(
    harness: dict, default_entry: dict, isolated_native_store, prior_state: str, known: bool,
) -> None:
    store, replace, _ = isolated_native_store
    request = _approve(harness, "a", NOW)
    prior = _lease_for(harness, dict(request, approval_id="old", nonce="old"),
                       NOW - timedelta(hours=1) if prior_state == "expired" else NOW)
    original_prior = store.get(prior["lease_id"])
    if prior_state == "unknown":
        replace(prior["lease_id"], dict(original_prior, state="unknown"))
    own = _lease_for(harness, request, NOW)
    _interrupt_issuance(harness, request, NOW)
    hidden = dict(store.get(own["lease_id"]), lease=None)
    replace(own["lease_id"], hidden)
    if known:
        status = _read_status(harness)
        status["tasks"][1][bridge.ISSUANCE_FIELD]["receipt"]["lease_id"] = own["lease_id"]
        harness["status_path"].write_text(json.dumps(status))
    before = store.list_records()
    evidence = harness["status_path"].read_bytes()
    assert default_entry["run"]() is (not known)
    receipt = _read_status(harness)["tasks"][1][bridge.ISSUANCE_FIELD]["receipt"]
    assert receipt.get("lease_state_uncertain") is True or receipt.get("lease_id") == own["lease_id"]
    if known:
        # This hand-mutated issuing pointer is not a native empty reservation.
        # Keep it verbatim instead of adopting it as a recovery attempt.
        assert harness["status_path"].read_bytes() == evidence
    assert not default_entry["run"]()
    assert store.list_records() == before
    replace(prior["lease_id"], original_prior)
    later = NOW + timedelta(minutes=6)
    _approve(harness, "b", later)
    if known:
        evidence = harness["status_path"].read_bytes()
        assert not default_entry["run"](now=later)
        assert not default_entry["run"](now=later)
        assert harness["status_path"].read_bytes() == evidence and default_entry["calls"] == []
    else:
        _assert_settled(harness, default_entry, now=later, expected=[_HISTORICAL_CORRUPTED], calls=[])
    assert store.get(own["lease_id"]) == hidden


@pytest.mark.parametrize("where", ["same_task", "other_task", "archive"])
@pytest.mark.parametrize("path", _PATHS)
@pytest.mark.parametrize("nonce", [None, 7])
def test_v63_missing_nonce_refusal_does_not_poison_later_approvals(
    harness: dict, default_entry: dict, isolated_native_store, where: str, path: str, nonce: object,
) -> None:
    _approve(harness, "bad", NOW, nonce=nonce)
    assert default_entry["run"]()
    refused = copy.deepcopy(_read_status(harness)["tasks"][1][bridge.ISSUANCE_FIELD])
    assert refused["state"] == "blocked" and refused["approval_nonce_digest"] is None
    assert not default_entry["run"]()
    if where != "same_task":
        status = _read_status(harness)
        status["tasks"][1].pop(bridge.ISSUANCE_FIELD)
        owner = {"id": "OTHER-TASK-999", bridge.ISSUANCE_FIELD: refused}
        if where == "other_task":
            status["tasks"].append(owner)
        else:
            archive = harness["root"] / "ai-task-archive/tasks"
            archive.mkdir(parents=True)
            (archive / "other.json").write_text(json.dumps({"task": owner}))
        harness["status_path"].write_text(json.dumps(status))
    request = _approve(harness, "good", NOW)
    if path == "recovery":
        _lease_for(harness, request, NOW)
        _interrupt_issuance(harness, request, NOW)
    _assert_settled(harness, default_entry, now=NOW, expected=None,
                    calls=["dispatch"] if path == "recovery" else ["secret", "dispatch"])
    if where == "same_task":
        assert _read_status(harness)["tasks"][1][bridge.ISSUANCE_HISTORY_FIELD] == [refused]


@pytest.mark.parametrize("path", _PATHS)
@pytest.mark.parametrize("change", ["decision", "build", "manifest"])
def test_v63_final_durable_read_reloads_release_inputs(
    harness: dict, default_entry: dict, isolated_native_store, monkeypatch: pytest.MonkeyPatch,
    path: str, change: str,
) -> None:
    store, _, _ = isolated_native_store
    request = _approve(harness, "a", NOW)
    if path == "recovery":
        _lease_for(harness, request, NOW)
        _interrupt_issuance(harness, request, NOW)
    original_commit = harness["commit"]
    fired = []

    def commit_after_issued(config, cand):
        ok = original_commit(config, cand)
        if ok and not fired and cand["tasks"][1].get(bridge.ISSUANCE_FIELD, {}).get("state") == "issued":
            fired.append(True)
            if change == "manifest":
                filename, data = "RELEASE_MANIFEST.json", dict(harness["manifest"], release_id="changed-after-read")
            else:
                data = copy.deepcopy(harness["registry"])
                if change == "decision":
                    data["release"]["decision"] = "no-go"
                else:
                    data["candidate_rebind"]["build_run"]["run_id"] = int(RUN_ID) + 1
                filename = "RELEASE_GATE_REGISTRY.json"
            (harness["root"] / "docs/evidence/gates" / filename).write_text(json.dumps(data))
        return ok

    assert default_entry["run"](commit=commit_after_issued)
    assert fired and "dispatch" not in default_entry["calls"]
    assert _read_status(harness)["tasks"][1][bridge.ISSUANCE_FIELD]["state"] == "blocked"
    assert not default_entry["run"]()


@pytest.mark.parametrize("path", _PATHS)
@pytest.mark.parametrize("value", [True, 1.0])
@pytest.mark.parametrize("at", ["reconciliation", "dispatch", "cleanup"])
def test_v63_complete_snapshots_preserve_json_types(
    harness: dict, default_entry: dict, isolated_native_store, monkeypatch: pytest.MonkeyPatch,
    path: str, value: object, at: str,
) -> None:
    store, replace, _ = isolated_native_store
    request = _approve(harness, "a", NOW)
    own = _lease_for(harness, request, NOW)
    if path == "recovery":
        _interrupt_issuance(harness, request, NOW)
    row = store.get(own["lease_id"])
    row["audit_version"] = 1
    replace(own["lease_id"], row)
    changed = copy.deepcopy(row)
    if at == "cleanup":
        changed["audit_version"] = value
        if path == "recovery":
            _withdraw(harness)
        original_resolve = bridge._resolve_public_key

        def resolve(*args, **kwargs):
            result = original_resolve(*args, **kwargs)
            if path == "fresh":
                _withdraw(harness)
            return result

        monkeypatch.setattr(bridge, "_resolve_public_key", resolve)
        revoke, raced = store.revoke, []

        def racing_revoke(lease, **kwargs):
            raced.append(lease["lease_id"])
            replace(lease["lease_id"], changed)
            return revoke(lease, **kwargs)

        monkeypatch.setattr(store, "revoke", racing_revoke)
    else:
        changed["lease"]["schema_version"] = value
        original_get = store.get
        reads = []

        def get(lease_id):
            if lease_id == own["lease_id"]:
                reads.append(True)
                issued = _read_status(harness)["tasks"][1].get(bridge.ISSUANCE_FIELD, {}).get("state") == "issued"
                if (at == "reconciliation" and len(reads) == 2) or (at == "dispatch" and issued):
                    replace(lease_id, changed)
            return original_get(lease_id)

        monkeypatch.setattr(store, "get", get)
    assert default_entry["run"]()
    assert default_entry["calls"] == []
    assert at != "cleanup" or raced == [own["lease_id"]]
    assert store.get(own["lease_id"]) == changed
    assert store.get(own["lease_id"])["state"] == "issued"
    assert not default_entry["run"]()


@pytest.mark.parametrize("path", _PATHS)
@pytest.mark.parametrize("field", ["nonce_digest", "signature_digest", "lease_id", "schema_version", "signature_key_id"])
@pytest.mark.parametrize("value", [None, 7, False, [], "", "not-a-digest", "missing"])
def test_v63_native_history_requires_its_bearer_digests(
    harness: dict, default_entry: dict, isolated_native_store, path: str, field: str, value: object,
) -> None:
    store, _, _ = isolated_native_store
    assert default_entry["run"]()
    old = default_entry["dispatched"][0]
    store.consume(old, consumed_by="test-runner")
    later = NOW + timedelta(minutes=6)
    request = _approve(harness, "b", later)
    if path == "recovery":
        _lease_for(harness, request, later)
        _interrupt_issuance(harness, request, later)
    status = _read_status(harness)
    task = status["tasks"][1]
    old_entry = task[bridge.ISSUANCE_HISTORY_FIELD][0] if path == "recovery" else task[bridge.ISSUANCE_FIELD]
    receipt = old_entry["receipt"]
    if value == "missing":
        receipt.pop(field)
    else:
        receipt[field] = value
    harness["status_path"].write_text(json.dumps(status))
    durable, calls = store.list_records(), list(default_entry["calls"])
    default_entry["run"](now=later)
    assert default_entry["calls"] == calls and store.list_records() == durable
    task = _read_status(harness)["tasks"][1]
    assert task[bridge.ISSUANCE_FIELD]["state"] != "dispatched" or task[bridge.ISSUANCE_FIELD]["receipt"] == receipt
    assert not default_entry["run"](now=later)
    assert store.list_records() == durable


@pytest.mark.parametrize("path", _PATHS)
def test_v63_non_utf8_archive_is_a_safe_refusal(
    harness: dict, default_entry: dict, isolated_native_store, path: str,
) -> None:
    request = _approve(harness, "a", NOW)
    if path == "recovery":
        _lease_for(harness, request, NOW)
        _interrupt_issuance(harness, request, NOW)
    archive = harness["root"] / "ai-task-archive/tasks"
    archive.mkdir(parents=True)
    (archive / "unreadable.json").write_bytes(b"\xff\xfe")
    _assert_settled(harness, default_entry, now=NOW,
                    expected=[bridge.ARCHIVE_UNREADABLE], calls=[])


@pytest.mark.parametrize("path", _PATHS)
@pytest.mark.parametrize("change", ["lease_id", "uncertain", "history", "request"])
@pytest.mark.parametrize("during", ["reconciliation", "issued_cas"])
def test_v63_original_reservation_preserves_competing_writer(
    harness: dict, default_entry: dict, isolated_native_store, monkeypatch: pytest.MonkeyPatch,
    path: str, change: str, during: str,
) -> None:
    store, _, _ = isolated_native_store
    request = _approve(harness, "a", NOW)
    _lease_for(harness, request, NOW)
    if path == "recovery":
        _interrupt_issuance(harness, request, NOW)
    before = store.list_records()
    competing = []

    def replace_reservation():
        status = _read_status(harness)
        task = status["tasks"][1]
        if change == "lease_id":
            task[bridge.ISSUANCE_FIELD]["receipt"]["lease_id"] = "lease-" + "9" * 32
        elif change == "uncertain":
            task[bridge.ISSUANCE_FIELD]["receipt"]["lease_state_uncertain"] = True
        elif change == "history":
            task.setdefault(bridge.ISSUANCE_HISTORY_FIELD, []).append(copy.deepcopy(task[bridge.ISSUANCE_FIELD]))
        else:
            task[bridge.REQUEST_FIELD]["approved_at"] = (NOW - timedelta(seconds=1)).isoformat()
        harness["status_path"].write_text(json.dumps(status))
        competing.append(copy.deepcopy(status))
        return status

    if during == "reconciliation":
        original = store.get

        def get(lease_id):
            row = original(lease_id)
            if not competing:
                replace_reservation()
            return row

        monkeypatch.setattr(store, "get", get)
        commit = harness["commit"]
    else:
        def commit(config, status):
            if status["tasks"][1].get(bridge.ISSUANCE_FIELD, {}).get("state") == "issued" and not competing:
                latest = replace_reservation()
                status.clear()
                status.update(latest)
                return False
            return harness["commit"](config, status)

    default_entry["run"](commit=commit)
    settled_own = path == "fresh" and during == "reconciliation" and change in ("history", "request")
    after = _read_status(harness)
    if settled_own:
        # Our reservation is untouched and nothing was signed for it. Settle it
        # without losing the original, the newer request or the newer history.
        own = after["tasks"][1][bridge.ISSUANCE_FIELD]
        assert own["state"] == "blocked" and own["receipt"]["issuance_not_attempted"] is True
        assert own["receipt"]["errors"] == [bridge._AUTHORIZATION_CHANGED]
        assert [row["lease_id"] for row in own["receipt"]["owned_lease_receipts"]] == [before[0]["lease_id"]]
        after["tasks"][1][bridge.ISSUANCE_FIELD] = competing[0]["tasks"][1][bridge.ISSUANCE_FIELD]
        after.pop(supervisor.STATUS_WRITE_REVISION_FIELD, None)
        competing[0].pop(supervisor.STATUS_WRITE_REVISION_FIELD, None)
    assert competing and after == competing[0]
    assert default_entry["calls"] == []
    assert store.list_records() == before
    if settled_own:
        assert not default_entry["run"]()
    elif change != "request":
        # An uncertain competing issuing record can be refused next round,
        # never silently adopted for a dispatch.
        default_entry["run"](commit=commit)
        assert default_entry["calls"] == [] and store.list_records() == before
        assert not default_entry["run"](commit=commit)


@pytest.mark.parametrize("where", ["same_task", "other_task", "archive"])
@pytest.mark.parametrize("damage", ["nonce_evidence", "top_field", "timestamp", "receipt_field", "errors",
                                    "non_string_error", "uncertain", "related", "schema", "nonce_field"])
def test_v63_missing_nonce_exception_needs_complete_native_proof(
    harness: dict, default_entry: dict, isolated_native_store, where: str, damage: str,
) -> None:
    _approve(harness, "bad", NOW, nonce=None)
    assert default_entry["run"]()
    status = _read_status(harness)
    entry = status["tasks"][1][bridge.ISSUANCE_FIELD]
    if damage == "nonce_evidence":
        entry["receipt"]["errors"] = ["lease validation failed"]
    elif damage == "top_field":
        entry.pop("task_id")
    elif damage == "timestamp":
        entry["updated_at"] = None
    elif damage == "receipt_field":
        entry["receipt"].pop("signature_digest")
    elif damage == "errors":
        entry["receipt"]["errors"] = []
    elif damage == "non_string_error":
        entry["receipt"]["errors"].append({"untrusted": []})
    elif damage == "uncertain":
        entry["receipt"]["lease_state_uncertain"] = True
    elif damage == "related":
        entry["receipt"]["related_lease_ids"] = ["lease-" + "9" * 32]
    elif damage == "schema":
        entry["schema_version"] = True
    else:
        entry.pop("approval_nonce_digest")
    if where != "same_task":
        status["tasks"][1].pop(bridge.ISSUANCE_FIELD)
        owner = {"id": "OTHER-TASK-999", bridge.ISSUANCE_FIELD: entry}
        if where == "other_task":
            status["tasks"].append(owner)
        else:
            archive = harness["root"] / "ai-task-archive/tasks"
            archive.mkdir(parents=True)
            (archive / "other.json").write_text(json.dumps({"task": owner}))
    harness["status_path"].write_text(json.dumps(status))
    _approve(harness, "good", NOW)
    default_entry["run"]()
    assert default_entry["calls"] == [] and harness["store"].list_records() == []
    assert not default_entry["run"]()
    task = _read_status(harness)["tasks"][1]
    if where == "same_task":
        assert task[bridge.ISSUANCE_FIELD] == entry
    else:
        assert task[bridge.ISSUANCE_FIELD]["receipt"]["errors"] == [_HISTORICAL_CORRUPTED]


@pytest.mark.parametrize("state", ["consumed", "revoked", "expired"])
def test_v63_known_finished_recovery_is_not_permanent_uncertainty(
    harness: dict, default_entry: dict, isolated_native_store, state: str,
) -> None:
    store, _, _ = isolated_native_store
    request = _approve(harness, "a", NOW)
    lease = _lease_for(harness, request, NOW - timedelta(hours=1) if state == "expired" else NOW)
    _interrupt_issuance(harness, request, NOW)
    if state == "consumed":
        store.consume(lease, consumed_by="test-runner")
    elif state == "revoked":
        store.revoke(lease, reason="test-runner")
    assert default_entry["run"]()
    assert default_entry["calls"] == []
    receipt = _read_status(harness)["tasks"][1][bridge.ISSUANCE_FIELD]["receipt"]
    assert not receipt.get("lease_state_uncertain")
    assert lease["lease_id"] in [receipt.get("lease_id"), *receipt.get("related_lease_ids", [])]
    assert not default_entry["run"]()
    later = NOW + timedelta(minutes=6)
    _approve(harness, "b", later)
    _assert_settled(harness, default_entry, now=later, expected=None, calls=["secret", "dispatch"])


@pytest.mark.parametrize("path", _PATHS)
@pytest.mark.parametrize("failure", ["bad_signature", "duplicate"])
def test_v63_refusal_cannot_cleanup_a_competing_reservation(
    harness: dict, default_entry: dict, isolated_native_store, monkeypatch: pytest.MonkeyPatch,
    path: str, failure: str,
) -> None:
    store, replace, _ = isolated_native_store
    request = _approve(harness, "a", NOW)
    own = _lease_for(harness, request, NOW)
    if path == "recovery":
        _interrupt_issuance(harness, request, NOW)
    if failure == "bad_signature":
        row = store.get(own["lease_id"])
        row["lease"]["signature"]["value"] = "00" * 64
        replace(own["lease_id"], row)
    else:
        _lease_for(harness, request, NOW)
    before = store.list_records()
    original = bridge._resolve_public_key
    competing = []

    def resolve(*args, **kwargs):
        result = original(*args, **kwargs)
        status = _read_status(harness)
        status["tasks"][1][bridge.ISSUANCE_FIELD]["receipt"]["lease_state_uncertain"] = True
        harness["status_path"].write_text(json.dumps(status))
        competing.append(status)
        return result

    monkeypatch.setattr(bridge, "_resolve_public_key", resolve)
    default_entry["run"]()
    assert competing and _read_status(harness) == competing[0]
    assert default_entry["calls"] == [] and store.list_records() == before


# --------------------------------------------------------------------------
# ODP-RELEASE-DISPATCH-ISOLATION-261230: one process and one loaded config
# serve several environments, each from its own trusted store and source.
# --------------------------------------------------------------------------

_PROD_TASK_ID = "ODP-RELEASE-DEPLOY-PROD-001"
_ENVIRONMENTS = {
    "staging": {"state_uri": "gs://unit-test-staging/release-leases", "dispatch_ref": "release/staging"},
    "production": {"state_uri": "gs://unit-test-production/release-leases", "dispatch_ref": "release/production"},
}
_ENVIRONMENT_TASKS = {"staging": TASK_ID, "production": _PROD_TASK_ID}


class _ProcessDied(BaseException):
    """The Supervisor is gone: nothing after this point runs."""


def _commit_env_evidence(
    repo: Path,
    run_git,
    *,
    environment: str,
    stage: str,
    seen_in: str,
    base_sha: str,
    branch: str,
    tag_text: str,
) -> tuple[str, str, dict, dict]:
    """Create a real candidate commit and an evidence-only descendant on a branch."""
    run_git("checkout", "-B", f"build/{branch}", base_sha)
    (repo / "src").mkdir(exist_ok=True)
    (repo / f"src/{tag_text}.py").write_text(f"RELEASE = {tag_text!r}\n", encoding="utf-8")
    run_git("add", f"src/{tag_text}.py")
    run_git("commit", "-m", f"candidate {tag_text}")
    candidate_sha = run_git("rev-parse", "HEAD")

    manifest = _manifest()
    manifest["release_id"] = f"odp-{tag_text}"
    manifest["candidate_sha"] = candidate_sha
    manifest["manifest_digest"] = compute_manifest_digest(manifest)
    registry = _registry(manifest)
    for row in (registry["release"], *registry["gates"]):
        row.update(stage=stage, environment=seen_in, admission_target=environment)

    ev_dir = repo / "docs/evidence/gates"
    ev_dir.mkdir(parents=True, exist_ok=True)
    (ev_dir / "RELEASE_MANIFEST.json").write_text(json.dumps(manifest), encoding="utf-8")
    (ev_dir / "RELEASE_GATE_REGISTRY.json").write_text(json.dumps(registry), encoding="utf-8")
    run_git("add", "docs/evidence/gates/RELEASE_MANIFEST.json", "docs/evidence/gates/RELEASE_GATE_REGISTRY.json")
    run_git("commit", "-m", f"evidence {tag_text}")
    evidence_sha = run_git("rev-parse", "HEAD")
    return candidate_sha, evidence_sha, manifest, registry


@pytest.fixture
def two_environments(harness: dict, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> dict:
    """Two approved requests, staging then production, backed by real distinct Git commits.

    The working tree stays pinned to a conflicting no-go commit ``W`` throughout every
    test: production code reads registry/manifest strictly from each ref's resolved
    commit SHA via the real ``_ensure_commit_present`` and ``_read_commit_blob`` helpers.
    """
    monkeypatch.setattr(bridge, "_ensure_commit_present", _REAL_ENSURE_COMMIT_PRESENT)
    monkeypatch.setattr(bridge, "_read_commit_blob", _REAL_READ_COMMIT_BLOB)

    repo_parent = tmp_path / "isolated-git"
    repo_parent.mkdir()
    repo, run_git, remote = make_repo_with_remote(repo_parent)

    # Seed base commit and conflicting no-go working-tree evidence commit W.
    (repo / "src").mkdir(exist_ok=True)
    (repo / "src/base.py").write_text("BASE = True\n", encoding="utf-8")
    ev_dir = repo / "docs/evidence/gates"
    ev_dir.mkdir(parents=True, exist_ok=True)
    dummy_manifest = _manifest()
    dummy_manifest["release_id"] = "odp-working-tree-nogo"
    dummy_manifest["manifest_digest"] = compute_manifest_digest(dummy_manifest)
    dummy_registry = _registry(dummy_manifest)
    dummy_registry["release"]["decision"] = "no-go"
    (ev_dir / "RELEASE_MANIFEST.json").write_text(json.dumps(dummy_manifest), encoding="utf-8")
    (ev_dir / "RELEASE_GATE_REGISTRY.json").write_text(json.dumps(dummy_registry), encoding="utf-8")
    run_git("add", ".")
    run_git("commit", "-m", "working tree no-go baseline")
    working_sha = run_git("rev-parse", "HEAD")

    c_staging, e_staging, m_staging, r_staging = _commit_env_evidence(
        repo, run_git,
        environment="staging", stage="dev-verified", seen_in="dev",
        base_sha=working_sha, branch="staging", tag_text="staging",
    )
    # Second evidence-only descendant of c_staging (for ref-move tests).
    (ev_dir / "staging-note.md").write_text("moved\n", encoding="utf-8")
    run_git("add", "docs/evidence/gates/staging-note.md")
    run_git("commit", "-m", "staging evidence 2")
    e_staging_2 = run_git("rev-parse", "HEAD")

    # Non-evidence descendant of c_staging (for ancestry refusal tests).
    run_git("checkout", "-B", "build/staging-drift", e_staging)
    (repo / "src/drift.py").write_text("DRIFT = True\n", encoding="utf-8")
    run_git("add", "src/drift.py")
    run_git("commit", "-m", "staging non-evidence drift")
    e_staging_drift = run_git("rev-parse", "HEAD")

    # Symlinked registry commit (for _read_commit_blob regular-file check).
    run_git("checkout", "-B", "build/staging-symlink", c_staging)
    ev_dir.mkdir(parents=True, exist_ok=True)
    (ev_dir / "RELEASE_MANIFEST.json").write_text(json.dumps(m_staging), encoding="utf-8")
    reg_target = ev_dir / "REAL_REG.json"
    reg_target.write_text(json.dumps(r_staging), encoding="utf-8")
    reg_link = ev_dir / "RELEASE_GATE_REGISTRY.json"
    if reg_link.exists() or reg_link.is_symlink():
        reg_link.unlink()
    reg_link.symlink_to("REAL_REG.json")
    run_git("add", "docs/evidence/gates/RELEASE_MANIFEST.json", "docs/evidence/gates/REAL_REG.json", "docs/evidence/gates/RELEASE_GATE_REGISTRY.json")
    run_git("commit", "-m", "staging symlinked registry")
    e_staging_symlink = run_git("rev-parse", "HEAD")

    c_production, e_production, m_production, r_production = _commit_env_evidence(
        repo, run_git,
        environment="production", stage="staging-verified", seen_in="staging",
        base_sha=working_sha, branch="production", tag_text="production",
    )
    (ev_dir / "production-note.md").write_text("moved\n", encoding="utf-8")
    run_git("add", "docs/evidence/gates/production-note.md")
    run_git("commit", "-m", "production evidence 2")
    e_production_2 = run_git("rev-parse", "HEAD")

    # Return working tree to conflicting no-go baseline commit W and never touch it again.
    run_git("checkout", "--detach", working_sha)
    assert len({working_sha, c_staging, e_staging, e_staging_2, c_production, e_production, e_production_2}) == 7

    def push_ref(ref: str, sha: str) -> None:
        run_git("push", "--force", "configured", f"{sha}:refs/heads/{ref}")

    push_ref("release/staging", e_staging)
    push_ref("release/production", e_production)
    push_ref("release/global", e_staging)

    # Point harness state paths into the isolated repo root (gitignored/untracked metadata only).
    status_path = repo / "ai-status.json"
    activity_path = repo / "ai-activity-log.jsonl"
    harness["root"] = repo
    harness["status_path"] = status_path
    harness["activity_path"] = activity_path
    harness["commit"] = lambda _, candidate: (status_path.write_text(json.dumps(candidate), encoding="utf-8") or True)
    harness["config"]["paths"]["status_file"] = str(status_path)
    harness["config"]["paths"]["activity_log"] = str(activity_path)
    _pin_board_root(monkeypatch, repo)
    harness["manifest"] = m_staging
    harness["registry"] = r_staging

    manifests = {"staging": m_staging, "production": m_production}
    registries = {"staging": r_staging, "production": r_production}
    requests = {
        environment: dict(
            harness["request"],
            task_id=task_id,
            target_environment=environment,
            candidate_sha=manifests[environment]["candidate_sha"],
            manifest_digest=manifests[environment]["manifest_digest"],
            approval_id=f"approval-{environment}",
            nonce=f"nonce-{environment}",
        )
        for environment, task_id in _ENVIRONMENT_TASKS.items()
    }
    harness["request"] = copy.deepcopy(requests["staging"])
    status = _status(requests["staging"])
    status["tasks"].append(dict(
        copy.deepcopy(status["tasks"][1]),
        id=_PROD_TASK_ID,
        **{bridge.REQUEST_FIELD: requests["production"]},
    ))
    status_path.write_text(json.dumps(status), encoding="utf-8")

    stores, opened = {}, []
    for name in ("unit-test-existing-bucket", "unit-test-staging", "unit-test-production"):
        directory = tmp_path / name
        directory.mkdir(exist_ok=True)
        stores[f"gs://{name}/release-leases"] = LeaseStateStore(directory, require_existing=True)

    def open_store(uri, *, require_existing):
        assert require_existing
        opened.append(uri)
        return stores[uri]

    monkeypatch.setattr(bridge, "LeaseStateStore", open_store)
    issuer = harness["config"]["release_lease_issuer"]
    issuer["dispatch_ref"] = "release/global"
    issuer["environments"] = copy.deepcopy(_ENVIRONMENTS)
    _write_canonical_config(harness["config"])
    dispatched: list[dict] = []
    resolved: list[str] = []

    def working_tree_snapshot() -> tuple[bytes, bytes]:
        return (
            (repo / "docs/evidence/gates/RELEASE_GATE_REGISTRY.json").read_bytes(),
            (repo / "docs/evidence/gates/RELEASE_MANIFEST.json").read_bytes(),
        )

    initial_wt = working_tree_snapshot()

    def real_resolve(root_arg, ref, *, repository=None):
        resolved.append(ref)
        return bridge.resolve_ref_sha(root_arg, ref, repository=repository)

    def dispatch(*, lease, request, manifest, settings):
        dispatched.append({"environment": request["target_environment"], "lease": lease, "settings": dict(settings)})
        # A request's settings are its own copy: nothing done to them reaches the next one.
        settings.update(state_uri="gs://unit-test-leaked/release-leases", dispatch_ref="release/leaked")

    def save(config, candidate) -> bool:
        """Write like the Supervisor: a snapshot read before someone else's write is rejected."""
        actual = _read_status(harness).get("_status_write_revision")
        if actual is not None and candidate.get("_status_write_revision") != actual:
            return False
        candidate["_status_write_revision"] = uuid.uuid4().hex
        return harness["commit"](config, candidate)

    def run(*, commit=None, loader=None, now=NOW, ref_resolver=real_resolve, dispatch=dispatch, sync_config: bool = True) -> bool:
        before = copy.deepcopy(harness["config"])
        config = harness["config"]
        harness["store_clock"][0] = now
        if sync_config:
            _write_canonical_config(config)
        try:
            return bridge.process_release_lease_issuance(
                config, commit_status=commit or save,
                private_key_loader=loader or (lambda _: harness["private_key"]),
                public_key_loader=lambda *_: harness["private_key"].public_key(),
                dispatch=dispatch, ref_resolver=ref_resolver, now=now,
            )
        finally:
            assert config == before, "the process-wide config must never be written"
            assert working_tree_snapshot() == initial_wt, "working-tree evidence must remain untouched"

    def settle(**options) -> bool:
        """Run Supervisor cycles until one has nothing left to do."""
        for cycle in range(5):
            if not run(**options):
                return cycle > 0
        pytest.fail("the issuer never settles")

    def record(environment: str) -> dict | None:
        task_id = _ENVIRONMENT_TASKS[environment]
        task = next(task for task in _read_status(harness)["tasks"] if task["id"] == task_id)
        return task.get(bridge.ISSUANCE_FIELD)

    def interrupt(environment: str) -> None:
        """Settle the other environment, then die with *environment*'s lease durable and its receipt not."""
        task_id = _ENVIRONMENT_TASKS[environment]
        env_ref = _ENVIRONMENTS[environment]["dispatch_ref"]
        other = {"staging": "production", "production": "staging"}[environment]
        push_ref(env_ref, {"staging": e_production, "production": e_staging}[environment])
        assert settle() and len(dispatched) == 1 and record(environment)["state"] == "blocked"
        assert record(other)["state"] == "dispatched"
        _edit_task(harness, task_id, bridge.REQUEST_FIELD, approval_id="approval-again", nonce="nonce-again")
        push_ref(env_ref, {"staging": e_staging, "production": e_production}[environment])

        def commit(config, candidate):
            task = next(task for task in candidate["tasks"] if task["id"] == task_id)
            if task[bridge.ISSUANCE_FIELD]["state"] == "issued":
                raise _ProcessDied
            return save(config, candidate)

        with pytest.raises(_ProcessDied):
            run(commit=commit)
        assert record(environment)["state"] == "issuing"
        for seen in (dispatched, opened, resolved):
            seen.clear()

    return {
        "issuer": issuer, "repo": repo, "remote": remote, "git": run_git, "push_ref": push_ref,
        "commits": {
            "working": working_sha,
            "c_staging": c_staging, "e_staging": e_staging, "e_staging_2": e_staging_2,
            "e_staging_drift": e_staging_drift, "e_staging_symlink": e_staging_symlink,
            "c_production": c_production, "e_production": e_production, "e_production_2": e_production_2,
        },
        "manifests": manifests, "registries": registries,
        "working_tree_snapshot": working_tree_snapshot, "initial_wt": initial_wt,
        "run": run, "settle": settle, "record": record, "interrupt": interrupt,
        "dispatched": dispatched, "opened": opened, "resolved": resolved,
        "ids": lambda environment: sorted(
            row["lease_id"] for row in stores[_ENVIRONMENTS[environment]["state_uri"]].list_records()),
        "shared_ids": lambda: [
            row["lease_id"] for row in stores["gs://unit-test-existing-bucket/release-leases"].list_records()],
        "requests": requests, "stores": stores,
    }


def _edit_task(harness: dict, task_id: str, field: str, **changes) -> None:
    current = _read_status(harness)
    next(task for task in current["tasks"] if task["id"] == task_id)[field].update(changes)
    harness["status_path"].write_text(json.dumps(current), encoding="utf-8")


def _activity(harness: dict) -> list[dict]:
    path = harness["activity_path"]
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()] if path.exists() else []


def test_interleaved_environments_use_their_own_store_and_source(two_environments: dict) -> None:
    env = two_environments
    assert env["run"]()

    assert [call["environment"] for call in env["dispatched"]] == ["staging", "production"]
    for call in env["dispatched"]:
        name = call["environment"]
        expected = _ENVIRONMENTS[name]
        record = env["record"](name)
        assert record["state"] == "dispatched"
        assert {key: record[key] for key in expected} == expected
        assert {key: call["settings"][key] for key in expected} == expected
        assert record["receipt"]["dispatch_ref"] == expected["dispatch_ref"]
        assert call["lease"]["target_environment"] == name
        assert env["ids"](name) == [call["lease"]["lease_id"]]
    assert env["shared_ids"]() == []
    assert env["opened"] == [_ENVIRONMENTS[name]["state_uri"] for name in ("staging", "production")]
    assert set(env["resolved"]) == {"release/staging", "release/production"}

    # Nothing is dispatched twice, even when each environment's ref advances to another compatible commit.
    for name in ("staging", "production"):
        env["push_ref"](_ENVIRONMENTS[name]["dispatch_ref"], env["commits"][f"e_{name}_2"])
        assert not env["run"]()
    assert len(env["dispatched"]) == 2
    assert env["record"]("staging")["dispatch_ref_sha"] == env["commits"]["e_staging"]
    assert env["record"]("production")["dispatch_ref_sha"] == env["commits"]["e_production"]
    assert env["commits"]["e_staging"] != env["commits"]["e_production"]
    assert env["working_tree_snapshot"]() == env["initial_wt"]


def test_without_a_mapping_every_environment_keeps_the_single_store_and_source(
    harness: dict, two_environments: dict,
) -> None:
    """The behaviour the mapping replaces: one store and one source for whatever is requested."""
    env = two_environments
    del env["issuer"]["environments"]
    env["push_ref"]("release/global", env["commits"]["e_staging"])
    assert env["run"]()
    assert [call["environment"] for call in env["dispatched"]] == ["staging"]
    assert env["record"]("production")["state"] == "blocked"
    # Second request needs a new approval once global ref advances to production's commit.
    env["push_ref"]("release/global", env["commits"]["e_production"])
    _edit_task(harness, _PROD_TASK_ID, bridge.REQUEST_FIELD, approval_id="approval-prod-2", nonce="nonce-prod-2")
    env["settle"]()
    assert [call["environment"] for call in env["dispatched"]] == ["staging", "production"]
    assert set(env["opened"]) == {"gs://unit-test-existing-bucket/release-leases"}
    assert set(env["resolved"]) == {"release/global"}
    assert len(env["shared_ids"]()) == 2 and env["ids"]("staging") == env["ids"]("production") == []


def test_retries_in_two_environments_leave_each_other_alone(harness: dict, two_environments: dict) -> None:
    """Two rounds: staging is refused (misplaced commit), retried under a new approval, and production follows."""
    env = two_environments
    # Point staging's ref at production's commit so staging fails while production succeeds.
    env["push_ref"]("release/staging", env["commits"]["e_production"])
    assert env["settle"]()
    assert [call["environment"] for call in env["dispatched"]] == ["production"]
    refused, production = env["record"]("staging"), env["record"]("production")
    assert refused["state"] == "blocked" and refused["state_uri"] == _ENVIRONMENTS["staging"]["state_uri"]
    assert env["ids"]("staging") == []
    production_ids = env["ids"]("production")

    env["push_ref"]("release/staging", env["commits"]["e_staging"])
    assert not env["run"]()  # The refused approval is spent.
    _edit_task(harness, TASK_ID, bridge.REQUEST_FIELD, approval_id="approval-staging-2", nonce="nonce-staging-2")
    assert env["run"]()
    assert [call["environment"] for call in env["dispatched"]] == ["production", "staging"]
    assert env["ids"]("staging") == [env["dispatched"][1]["lease"]["lease_id"]]
    assert env["record"]("production") == production and env["ids"]("production") == production_ids


@pytest.mark.parametrize("environment", ["staging", "production"])
def test_an_interrupted_issuance_resumes_in_its_own_environment(
    harness: dict, two_environments: dict, environment: str,
) -> None:
    env = two_environments
    other = {"staging": "production", "production": "staging"}[environment]
    env["interrupt"](environment)
    lease_ids, other_record, other_ids = env["ids"](environment), env["record"](other), env["ids"](other)
    assert len(lease_ids) == len(other_ids) == 1

    assert env["run"](loader=lambda _: pytest.fail("a recovery never signs again"))
    assert [call["lease"]["lease_id"] for call in env["dispatched"]] == lease_ids
    assert env["record"](environment)["state"] == "dispatched"
    assert env["opened"] == [_ENVIRONMENTS[environment]["state_uri"]]
    assert set(env["resolved"]) == {_ENVIRONMENTS[environment]["dispatch_ref"]}
    assert env["record"](other) == other_record and env["ids"](other) == other_ids
    assert not env["run"]()
    assert len(env["dispatched"]) == 1


_DRIFTS = {
    "store": lambda issuer: issuer["environments"]["staging"].update(state_uri="gs://unit-test-existing-bucket/release-leases"),
    "source": lambda issuer: issuer["environments"]["staging"].update(dispatch_ref="release/other"),
    "repository": lambda issuer: issuer.update(github_repository="example/another"),
    "secret": lambda issuer: issuer.update(secret_reference="projects/999999999999/secrets/another-key"),
    "environment_unmapped": lambda issuer: issuer["environments"].pop("staging"),
    "mapping_removed": lambda issuer: issuer.pop("environments"),
}


@pytest.mark.parametrize("drift", _DRIFTS)
def test_a_recovery_refuses_settings_its_receipt_does_not_record(
    harness: dict, two_environments: dict, drift: str,
) -> None:
    env = two_environments
    env["interrupt"]("staging")
    reservation, lease_ids = env["record"]("staging"), env["ids"]("staging")
    production = env["record"]("production"), env["ids"]("production")
    assert len(lease_ids) == 1
    trusted = copy.deepcopy(env["issuer"])
    _DRIFTS[drift](env["issuer"])

    for _ in range(2):
        assert not env["run"](loader=lambda _: pytest.fail("a drifted recovery must not load a key"))
    assert env["dispatched"] == [] and env["opened"] == [] and env["resolved"] == []
    # The reservation is the only pointer to the store that holds its lease: it is kept as it was.
    assert env["record"]("staging") == reservation and env["ids"]("staging") == lease_ids
    assert (env["record"]("production"), env["ids"]("production")) == production
    reports = [row for row in _activity(harness) if bridge._ISSUER_SETTINGS_CHANGED in row.get("errors", [])]
    assert [row["task_id"] for row in reports] == [TASK_ID]

    # Loading the recorded settings again resumes the same lease, once.
    env["issuer"].clear()
    env["issuer"].update(trusted)
    assert env["run"]()
    assert [call["lease"]["lease_id"] for call in env["dispatched"]] == lease_ids
    assert not env["run"]()


@pytest.mark.parametrize("nonce", ["nonce-staging", ""])
def test_an_environment_without_a_mapping_is_refused_and_never_borrows_another(
    harness: dict, two_environments: dict, nonce: str,
) -> None:
    env = two_environments
    del env["issuer"]["environments"]["staging"]
    _edit_task(harness, TASK_ID, bridge.REQUEST_FIELD, nonce=nonce)
    key_calls: list[str] = []

    def track_loader(ref: str):
        # Only production (which remains mapped) may load the signing key.
        assert env["record"]("staging") is not None
        key_calls.append(ref)
        return harness["private_key"]

    env["settle"](loader=track_loader)
    record = env["record"]("staging")
    assert record["state"] == "blocked" and bridge._ENVIRONMENT_NOT_MAPPED in record["receipt"]["errors"]
    assert record["state_uri"] is None and record["dispatch_ref"] is None
    assert [c["environment"] for c in env["dispatched"]] == ["production"]
    assert set(env["resolved"]) == {"release/production"}
    assert env["opened"] == [_ENVIRONMENTS["production"]["state_uri"]] and env["shared_ids"]() == []
    assert env["ids"]("staging") == [] and len(key_calls) == 1

    # The refusal is evidence of no write, so a new approval works once the mapping is loaded.
    env["issuer"]["environments"] = copy.deepcopy(_ENVIRONMENTS)
    _edit_task(harness, TASK_ID, bridge.REQUEST_FIELD, approval_id="approval-staging-2", nonce="nonce-staging-2")
    assert env["run"]()
    assert [call["environment"] for call in env["dispatched"]] == ["production", "staging"]


def test_an_unknown_environment_is_refused(harness: dict, two_environments: dict) -> None:
    env = two_environments
    _edit_task(harness, TASK_ID, bridge.REQUEST_FIELD, target_environment="qa")
    env["settle"]()
    assert bridge._ENVIRONMENT_NOT_MAPPED in env["record"]("staging")["receipt"]["errors"]
    assert [c["environment"] for c in env["dispatched"]] == ["production"]
    assert env["opened"] == [_ENVIRONMENTS["production"]["state_uri"]]


def test_a_request_cannot_name_its_own_store_or_source(harness: dict, two_environments: dict) -> None:
    env = two_environments
    attempt = {"state_uri": "gs://unit-test-existing-bucket/release-leases", "dispatch_ref": "release/global",
               "environments": {"staging": {"state_uri": "gs://x/y", "dispatch_ref": "z"}}}
    _edit_task(harness, TASK_ID, bridge.REQUEST_FIELD, **attempt)
    env["settle"]()
    assert {key: env["record"]("staging")[key] for key in _ENVIRONMENTS["staging"]} == _ENVIRONMENTS["staging"]
    assert env["shared_ids"]() == [] and "release/global" not in env["resolved"]


@pytest.mark.parametrize("change, expected", [
    ({"expires_at": "2026-09-04T11:59:30+00:00"}, "release request or lease expired"),
    ({"candidate_sha": "d" * 40}, None),
])
def test_an_expired_or_mismatched_release_is_refused_in_its_own_environment(
    harness: dict, two_environments: dict, change: dict, expected: str | None,
) -> None:
    env = two_environments
    current = _read_status(harness)
    current["tasks"].pop()
    harness["status_path"].write_text(json.dumps(current), encoding="utf-8")
    _edit_task(harness, TASK_ID, bridge.REQUEST_FIELD, **change)
    env["settle"](loader=lambda _: pytest.fail("a refused release must not load a key"))
    record = env["record"]("staging")
    assert record["state"] == "blocked" and record["receipt"]["errors"]
    assert expected is None or expected in record["receipt"]["errors"]
    assert record["state_uri"] == _ENVIRONMENTS["staging"]["state_uri"]
    assert env["dispatched"] == [] and env["ids"]("staging") == env["ids"]("production") == []


@pytest.mark.parametrize("tip_kind", ["moved_descendant", "unresolvable"])
def test_a_source_that_moves_after_the_receipt_is_not_dispatched(
    harness: dict, two_environments: dict, tip_kind: str,
) -> None:
    """The receipt pins one commit. A later tip is refused even when its ancestry would pass."""
    env = two_environments
    e1 = env["commits"]["e_staging"]
    tip = env["commits"]["e_staging_2"] if tip_kind == "moved_descendant" else None

    def resolve(root, ref, *, repository=None):
        record = env["record"]("staging") or {}
        if ref == "release/staging" and record.get("state") == "issued":
            return tip
        return bridge.resolve_ref_sha(root, ref, repository=repository)

    env["settle"](ref_resolver=resolve)
    record = env["record"]("staging")
    assert env["dispatched"] == [] or all(c["environment"] != "staging" for c in env["dispatched"])
    assert record["state"] == "blocked"
    assert record["dispatch_ref_sha"] == e1
    expected = bridge._DISPATCH_REF_MOVED if tip else "dispatch ref does not resolve to exactly one commit"
    assert expected in record["receipt"]["errors"]
    # Not one of the fixed reasons to revoke: the unused lease expires by itself.
    assert [env["stores"][_ENVIRONMENTS["staging"]["state_uri"]].get(i)["state"] for i in env["ids"]("staging")] == ["issued"]


def test_history_kept_in_another_environments_store_is_refused_unread(
    harness: dict, two_environments: dict,
) -> None:
    """One card that deployed to staging cannot vouch for that lease in production's store."""
    env = two_environments
    current = _read_status(harness)
    current["tasks"].pop()
    harness["status_path"].write_text(json.dumps(current), encoding="utf-8")
    assert env["run"]() and len(env["dispatched"]) == 1
    staging_ids = env["ids"]("staging")
    _edit_task(harness, TASK_ID, bridge.REQUEST_FIELD,
               target_environment="production", approval_id="approval-moved", nonce="nonce-moved")
    env["opened"].clear()
    env["settle"](loader=lambda _: pytest.fail("unproven history must not load a key"))
    record = env["record"]("staging")
    assert record["state"] == "blocked" and bridge._HISTORICAL_RECORD_CORRUPTED in record["receipt"]["errors"]
    assert env["opened"] == [_ENVIRONMENTS["production"]["state_uri"]]
    assert len(env["dispatched"]) == 1 and env["ids"]("staging") == staging_ids and env["ids"]("production") == []


_BAD_MAPPINGS = {
    "not_an_object": (lambda m: None, "environments must be"),
    "empty": (lambda m: {}, "environments must be"),
    "unknown_environment": (lambda m: {**m, "qa": m["staging"]}, "environments.qa"),
    "entry_not_an_object": (lambda m: {**m, "staging": "release/staging"}, "environments.staging"),
    "store_missing": (lambda m: {**m, "staging": {"dispatch_ref": "dev"}}, "environments.staging.state_uri"),
    "store_not_shared": (lambda m: {**m, "staging": {**m["staging"], "state_uri": "/tmp/x"}}, "environments.staging.state_uri"),
    "source_missing": (lambda m: {**m, "staging": {"state_uri": "gs://a/b"}}, "environments.staging.dispatch_ref"),
    "source_is_a_sha": (lambda m: {**m, "staging": {**m["staging"], "dispatch_ref": "a" * 40}}, "environments.staging.dispatch_ref"),
    "source_is_not_text": (lambda m: {**m, "staging": {**m["staging"], "dispatch_ref": 7}}, "environments.staging.dispatch_ref"),
    "unknown_field": (lambda m: {**m, "staging": {**m["staging"], "github_repository": "a/b"}}, "environments.staging"),
    "environments_share_store": (
        lambda m: {**m, "staging": {**m["staging"], "state_uri": m["production"]["state_uri"] + "/"}},
        "must not share a store with"),
}


@pytest.mark.parametrize("case", _BAD_MAPPINGS)
def test_an_unusable_mapping_disables_the_issuer(harness: dict, two_environments: dict, case: str, caplog) -> None:
    env = two_environments
    change, expected = _BAD_MAPPINGS[case]
    env["issuer"]["environments"] = change(copy.deepcopy(_ENVIRONMENTS))
    settings, errors = bridge.issuer_settings(harness["config"])
    assert settings is None and any(expected in error for error in errors), errors
    before = harness["status_path"].read_bytes()
    assert not env["run"](loader=lambda _: pytest.fail("no key under an invalid mapping"))
    assert harness["status_path"].read_bytes() == before and env["opened"] == env["dispatched"] == []
    assert _activity(harness) == []
    assert "Release lease issuer configuration is invalid" in caplog.text


def test_distinct_mapped_environments_succeed_while_single_values_are_unused(
    harness: dict, two_environments: dict,
) -> None:
    issuer = two_environments["issuer"]
    issuer["environments"] = {
        "dev": {"state_uri": "gs://unit-test-dev/release-leases", "dispatch_ref": "dev"},
        "staging": {"state_uri": "gs://unit-test-staging/release-leases", "dispatch_ref": "release/staging"},
        "production": {"state_uri": "gs://unit-test-production/release-leases", "dispatch_ref": "release/production"},
    }
    issuer.update(state_uri="", dispatch_ref="")
    settings, errors = bridge.issuer_settings(harness["config"])
    assert errors == [] and settings["environments"] == issuer["environments"]
    assert validate_config({"release_lease_issuer": issuer}, source="focused test") is not None


# --------------------------------------------------------------------------
# Codex v3/v6 regression coverage
# --------------------------------------------------------------------------


def test_store_identity_helper_is_removed_and_uses_shared_gcs_parser() -> None:
    assert not hasattr(bridge, "_store_identity")
    assert not hasattr(bridge, "_STATE_URI")


@pytest.mark.parametrize(
    ("env_a", "env_b"),
    [
        ("dev", "staging"),
        ("dev", "production"),
        ("staging", "production"),
    ],
)
@pytest.mark.parametrize(
    "alias_suffix",
    [
        "",
        "/",
        "//",
        "?env=other",
        "#other",
        "///?env=other#frag",
    ],
)
def test_all_explicit_environment_pairs_reject_shared_or_aliased_stores(
    harness: dict, default_entry: dict, monkeypatch: pytest.MonkeyPatch,
    env_a: str, env_b: str, alias_suffix: str, caplog,
) -> None:
    # Invalid settings must stop before source/store access. Building the real
    # multi-commit fixture here would only hide that boundary and repeat its cost.
    monkeypatch.setattr(bridge, "LeaseStateStore", lambda *a, **kw: pytest.fail("invalid settings must not open a store"))
    issuer = harness["config"]["release_lease_issuer"]
    shared_base = "gs://unit-test-shared/release-leases"
    alias_uri = (
        f"gs://unit-test-shared//release-leases{alias_suffix}"
        if alias_suffix.startswith("/")
        else f"{shared_base}{alias_suffix}"
    )
    issuer["environments"] = {
        env_a: {"state_uri": shared_base, "dispatch_ref": f"release/{env_a}"},
        env_b: {"state_uri": alias_uri, "dispatch_ref": f"release/{env_b}"},
    }
    settings, errors = bridge.issuer_settings(harness["config"])
    assert settings is None
    assert any("must not share a store with" in e for e in errors), errors
    before = harness["status_path"].read_bytes()
    config_before = copy.deepcopy(harness["config"])
    evidence_dir = harness["root"] / "docs/evidence/gates"
    evidence_before = {p: p.read_bytes() for p in evidence_dir.iterdir()}
    assert not default_entry["run"]()
    assert harness["status_path"].read_bytes() == before
    assert harness["config"] == config_before
    assert {p: p.read_bytes() for p in evidence_dir.iterdir()} == evidence_before
    assert default_entry["calls"] == [] and default_entry["dispatched"] == []
    assert harness["store"].list_records() == []
    assert _activity(harness) == []
    assert "Release lease issuer configuration is invalid" in caplog.text


@pytest.mark.parametrize(
    "bad_uri",
    [
        "GS://unit-test/leases",
        "Gs://unit-test/leases",
        "gs:unit-test/leases",
        "GS:unit-test/leases",
        "gs://[bad/leases",
        "GS://[bad/leases",
        "gs://[::1]/leases",
        "gs://user@unit-test/leases",
        "gs://unit-test:443/leases",
        "gs://BADBUCKET/leases",
    ],
)
@pytest.mark.parametrize("mode", ["single", "mapped"])
def test_invalid_gcs_uris_including_uppercase_and_bracket_authority_are_safely_rejected(
    harness: dict, default_entry: dict, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    bad_uri: str, mode: str, caplog,
) -> None:
    monkeypatch.setattr(bridge, "LeaseStateStore", lambda *a, **kw: pytest.fail("invalid URI must not open a store"))
    issuer = harness["config"]["release_lease_issuer"]
    issuer["environments"] = copy.deepcopy(_ENVIRONMENTS)
    cwd = tmp_path / "isolated-cwd"
    cwd.mkdir(exist_ok=True)
    monkeypatch.chdir(cwd)
    if mode == "single":
        issuer.pop("environments", None)
        issuer["state_uri"] = bad_uri
    else:
        issuer["environments"]["staging"]["state_uri"] = bad_uri

    # Never raises ValueError; always returns safe configuration errors.
    settings, errors = bridge.issuer_settings(harness["config"])
    assert settings is None and errors
    before = harness["status_path"].read_bytes()
    # Returns False cleanly so the Supervisor continues subsequent dispatch work.
    config_before = copy.deepcopy(harness["config"])
    evidence_dir = harness["root"] / "docs/evidence/gates"
    evidence_before = {p: p.read_bytes() for p in evidence_dir.iterdir()}
    assert default_entry["run"]() is False
    assert harness["status_path"].read_bytes() == before
    assert harness["config"] == config_before
    assert {p: p.read_bytes() for p in evidence_dir.iterdir()} == evidence_before
    assert default_entry["calls"] == [] and default_entry["dispatched"] == []
    assert harness["store"].list_records() == []
    assert list(cwd.iterdir()) == []
    assert _activity(harness) == []
    assert "Release lease issuer configuration is invalid" in caplog.text


def test_approval_replaced_after_pin_before_readback_retires_with_pinned_sha_and_zero_side_effects(
    harness: dict, two_environments: dict,
) -> None:
    """Finding ②: replacement between pinning SHA and post_pin keeps SHA in refusal receipts."""
    env = two_environments
    current = _read_status(harness)
    current["tasks"].pop()
    harness["status_path"].write_text(json.dumps(current), encoding="utf-8")
    pinned = env["commits"]["e_staging"]
    injected = []

    def commit(config, candidate):
        actual = _read_status(harness).get("_status_write_revision")
        if actual is not None and candidate.get("_status_write_revision") != actual:
            return False
        candidate["_status_write_revision"] = uuid.uuid4().hex
        result = harness["commit"](config, candidate)
        if not injected and result:
            task = next(t for t in candidate["tasks"] if t["id"] == TASK_ID)
            issuance = task.get(bridge.ISSUANCE_FIELD) or {}
            if issuance.get("state") == "issuing" and issuance.get("dispatch_ref_sha") == pinned:
                injected.append(True)
                on_disk = _read_status(harness)
                live = next(t for t in on_disk["tasks"] if t["id"] == TASK_ID)
                live[bridge.REQUEST_FIELD] = dict(
                    live[bridge.REQUEST_FIELD],
                    approval_id="approval-new",
                    nonce="nonce-new",
                )
                on_disk["_status_write_revision"] = uuid.uuid4().hex
                harness["status_path"].write_text(json.dumps(on_disk), encoding="utf-8")
        return result

    assert env["run"](
        commit=commit,
        loader=lambda _: pytest.fail("replaced approval after pin must not load key or sign"),
    )
    assert injected
    after = _read_status(harness)
    live = next(t for t in after["tasks"] if t["id"] == TASK_ID)
    record = live[bridge.ISSUANCE_FIELD]
    assert record["state"] == "blocked"
    assert record["dispatch_ref_sha"] == pinned
    assert record["receipt"]["dispatch_ref_sha"] == pinned
    assert record["receipt"]["issuance_not_attempted"] is True
    assert bridge._AUTHORIZATION_CHANGED in record["receipt"]["errors"]
    assert live[bridge.REQUEST_FIELD]["approval_id"] == "approval-new"
    assert live[bridge.REQUEST_FIELD]["nonce"] == "nonce-new"
    assert env["ids"]("staging") == []
    blocked_events = [row for row in _activity(harness) if row["type"] == "release_lease_issue_blocked"]
    assert blocked_events and blocked_events[-1]["dispatch_ref_sha"] == pinned

    assert env["settle"]()
    staging_dispatches = [c for c in env["dispatched"] if c["environment"] == "staging"]
    assert len(staging_dispatches) == 1
    assert staging_dispatches[0]["lease"]["approval_id"] == "approval-new"


def test_approval_replaced_before_presign_admission_retires_with_pinned_sha_and_zero_side_effects(
    harness: dict, two_environments: dict,
) -> None:
    """Finding ②: replacement right after key load before pre-sign admission preserves pinned SHA."""
    env = two_environments
    pinned = env["commits"]["e_staging"]

    def loader(_secret_ref):
        on_disk = _read_status(harness)
        live = next(t for t in on_disk["tasks"] if t["id"] == TASK_ID)
        live[bridge.REQUEST_FIELD] = dict(
            live[bridge.REQUEST_FIELD],
            approval_id="approval-after-key",
            nonce="nonce-after-key",
        )
        harness["status_path"].write_text(json.dumps(on_disk), encoding="utf-8")
        return harness["private_key"]

    assert env["run"](loader=loader)
    after = _read_status(harness)
    live = next(t for t in after["tasks"] if t["id"] == TASK_ID)
    record = live[bridge.ISSUANCE_FIELD]
    assert record["state"] == "blocked"
    assert record["dispatch_ref_sha"] == pinned
    assert record["receipt"]["dispatch_ref_sha"] == pinned
    assert record["receipt"]["issuance_not_attempted"] is True
    assert bridge._AUTHORIZATION_CHANGED in record["receipt"]["errors"]
    assert live[bridge.REQUEST_FIELD]["approval_id"] == "approval-after-key"
    assert env["ids"]("staging") == []


@pytest.mark.parametrize(
    "prefixless_uri",
    [
        "gs://unit-test-staging",
        "gs://unit-test-staging/",
        "gs://unit-test-staging///",
        "gs://unit-test-staging?env=staging",
        "gs://unit-test-staging/#staging",
    ],
)
def test_prefixless_gcs_uris_are_rejected(
    harness: dict, prefixless_uri: str,
) -> None:
    issuer = harness["config"]["release_lease_issuer"]
    issuer["environments"] = copy.deepcopy(_ENVIRONMENTS)
    issuer["environments"]["staging"]["state_uri"] = prefixless_uri
    settings, errors = bridge.issuer_settings(harness["config"])
    assert settings is None
    assert any("environments.staging.state_uri" in e for e in errors), errors


def test_distinct_prefixes_in_same_bucket_remain_isolated(
    harness: dict,
) -> None:
    harness["config"]["release_lease_issuer"]["environments"] = {
        "staging": {"state_uri": "gs://shared-bucket/staging-leases", "dispatch_ref": "release/staging"},
        "production": {"state_uri": "gs://shared-bucket/production-leases", "dispatch_ref": "release/production"},
    }
    settings, errors = bridge.issuer_settings(harness["config"])
    assert errors == [] and settings is not None


def test_end_to_end_issuer_to_admission_refuses_moved_compatible_descendant(
    harness: dict, two_environments: dict,
) -> None:
    """Finding #1: Supervisor pins E1 in signed lease; admission refuses E2 (still real descendant of C)."""
    from delivery_toolchain.release.check_runtime_admission import admit_release

    env = two_environments
    e1, e2 = env["commits"]["e_production"], env["commits"]["e_production_2"]
    assert env["settle"]()
    prod_call = next(c for c in env["dispatched"] if c["environment"] == "production")
    lease = prod_call["lease"]
    assert lease["github_repository"] == harness["config"]["release_lease_issuer"]["github_repository"]
    assert lease["dispatch_ref"] == _ENVIRONMENTS["production"]["dispatch_ref"]
    assert lease["dispatch_ref_sha"] == e1

    prod_store = env["stores"][_ENVIRONMENTS["production"]["state_uri"]]
    registry = env["registries"]["production"]
    manifest = env["manifests"]["production"]

    # Ref moves to real compatible descendant E2 after Supervisor's last query: refused with zero consumption.
    admitted, errors, _ = admit_release(
        registry, lease,
        release_sha=e2, environment="production", task_id=_PROD_TASK_ID,
        public_key=harness["private_key"].public_key(), state_store=prod_store,
        manifest=manifest, manifest_digest=manifest["manifest_digest"],
        consumed_by="run-moved",
        dispatch_repository=lease["github_repository"],
        dispatch_ref=lease["dispatch_ref"],
        require_dispatch_binding=True,
        root=env["repo"], now=NOW,
    )
    assert not admitted
    assert any("lease.dispatch_ref_sha" in e for e in errors), errors
    assert prod_store.get(lease["lease_id"])["state"] == "issued"

    # Exact E1 succeeds and consumes once.
    ok, ok_errors, _ = admit_release(
        registry, lease,
        release_sha=e1, environment="production", task_id=_PROD_TASK_ID,
        public_key=harness["private_key"].public_key(), state_store=prod_store,
        manifest=manifest, manifest_digest=manifest["manifest_digest"],
        consumed_by="run-exact",
        dispatch_repository=lease["github_repository"],
        dispatch_ref=lease["dispatch_ref"],
        require_dispatch_binding=True,
        root=env["repo"], now=NOW,
    )
    assert ok and ok_errors == [], ok_errors
    assert prod_store.get(lease["lease_id"])["state"] == "consumed"

    replay, _, _ = admit_release(
        registry, lease,
        release_sha=e1, environment="production", task_id=_PROD_TASK_ID,
        public_key=harness["private_key"].public_key(), state_store=prod_store,
        manifest=manifest, manifest_digest=manifest["manifest_digest"],
        consumed_by="run-replay",
        dispatch_repository=lease["github_repository"],
        dispatch_ref=lease["dispatch_ref"],
        require_dispatch_binding=True,
        root=env["repo"], now=NOW,
    )
    assert not replay


def test_ref_move_after_interruption_is_refused_and_keeps_original_sha(
    harness: dict, two_environments: dict,
) -> None:
    """Finding #2: crash recovery refuses real compatible tip E2 and preserves inner/outer E1."""
    env = two_environments
    env["interrupt"]("staging")
    reservation = env["record"]("staging")
    pinned = env["commits"]["e_staging"]
    assert reservation["dispatch_ref_sha"] == pinned
    assert reservation["receipt"]["dispatch_ref_sha"] == pinned

    env["push_ref"]("release/staging", env["commits"]["e_staging_2"])
    assert env["run"](loader=lambda _: pytest.fail("recovery must not re-sign"))
    record = env["record"]("staging")
    assert env["dispatched"] == [] and record["state"] == "blocked"
    assert bridge._DISPATCH_REF_MOVED in record["receipt"]["errors"]
    assert record["dispatch_ref_sha"] == pinned
    assert record["receipt"]["dispatch_ref_sha"] == pinned


def test_ref_move_after_receipt_cas_conflict_is_refused_and_keeps_original_sha(
    harness: dict, two_environments: dict,
) -> None:
    """Finding #2: CAS conflict retry refuses real compatible tip E2 and preserves inner/outer E1."""
    env = two_environments
    pinned = env["commits"]["e_staging"]
    moved = env["commits"]["e_staging_2"]
    rejected = []

    def commit(config, candidate):
        task = next(t for t in candidate["tasks"] if t["id"] == TASK_ID)
        if not rejected and task.get(bridge.ISSUANCE_FIELD, {}).get("state") == "issued":
            rejected.append(True)
            env["push_ref"]("release/staging", moved)
            return False
        return harness["commit"](config, candidate)

    env["settle"](commit=commit)
    assert rejected
    record = env["record"]("staging")
    assert all(c["environment"] != "staging" for c in env["dispatched"])
    assert record["state"] == "blocked"
    assert bridge._DISPATCH_REF_MOVED in record["receipt"]["errors"]
    assert record["dispatch_ref_sha"] == pinned
    assert record["receipt"]["dispatch_ref_sha"] == pinned


def test_post_admission_refusal_on_moved_ref_never_overwrites_inner_receipt_sha(
    harness: dict, two_environments: dict,
) -> None:
    """Finding #2: post-admission refusal keeps inner receipt SHA equal to outer pinned SHA."""
    env = two_environments
    pinned = env["commits"]["e_staging"]
    moved = env["commits"]["e_staging_2"]

    def resolve(root, ref, *, repository=None):
        record = env["record"]("staging") or {}
        if ref == "release/staging" and record.get("state") == "issued":
            return moved
        return bridge.resolve_ref_sha(root, ref, repository=repository)

    env["settle"](ref_resolver=resolve)
    record = env["record"]("staging")
    assert all(c["environment"] != "staging" for c in env["dispatched"])
    assert record["state"] == "blocked"
    assert bridge._DISPATCH_REF_MOVED in record["receipt"]["errors"]
    assert record["dispatch_ref_sha"] == pinned
    assert record["receipt"]["dispatch_ref_sha"] == pinned


@pytest.mark.parametrize("missing_field", ["github_repository", "dispatch_ref_sha"])
def test_legacy_reservation_missing_source_is_kept_and_refused_even_if_repo_switches(
    harness: dict, two_environments: dict, missing_field: str,
) -> None:
    """Finding #2: old reservation without repository or SHA is never resumed or overwritten."""
    env = two_environments
    env["interrupt"]("staging")
    current = _read_status(harness)
    task = next(t for t in current["tasks"] if t["id"] == TASK_ID)
    legacy = copy.deepcopy(task[bridge.ISSUANCE_FIELD])
    legacy.pop(missing_field, None)
    if missing_field == "github_repository":
        legacy["receipt"].pop("github_repository", None)
    elif missing_field == "dispatch_ref_sha":
        legacy["receipt"].pop("dispatch_ref_sha", None)
        legacy["dispatch_ref_sha"] = None
    task[bridge.ISSUANCE_FIELD] = legacy
    harness["status_path"].write_text(json.dumps(current), encoding="utf-8")

    # Switch repository too: missing github_repository must NEVER match another repo.
    env["issuer"]["github_repository"] = "attacker/other-repo"
    before = harness["status_path"].read_bytes()
    assert not env["run"](loader=lambda _: pytest.fail("legacy sourceless reservation must not load key"))
    assert harness["status_path"].read_bytes() == before
    assert env["dispatched"] == [] and env["opened"] == [] and env["resolved"] == []
    reports = [row for row in _activity(harness) if bridge._ISSUER_SETTINGS_CHANGED in row.get("errors", [])]
    assert reports


@pytest.mark.parametrize("field", ["github_repository", "dispatch_ref", "dispatch_ref_sha"])
def test_inner_outer_source_mismatch_is_refused_and_preserved(
    harness: dict, two_environments: dict, field: str,
) -> None:
    """Finding #2: inconsistent inner/outer source fields are rejected as corrupted evidence."""
    env = two_environments
    env["interrupt"]("staging")
    current = _read_status(harness)
    task = next(t for t in current["tasks"] if t["id"] == TASK_ID)
    damaged = copy.deepcopy(task[bridge.ISSUANCE_FIELD])
    bad_value = {
        "github_repository": "attacker/other-repo",
        "dispatch_ref": "release/other",
        "dispatch_ref_sha": "f" * 40,
    }[field]
    damaged["receipt"][field] = bad_value
    assert not bridge._recognizable_issuance(damaged)
    task[bridge.ISSUANCE_FIELD] = damaged
    harness["status_path"].write_text(json.dumps(current), encoding="utf-8")

    before = harness["status_path"].read_bytes()
    assert not env["run"](loader=lambda _: pytest.fail("corrupted reservation must not load key"))
    assert harness["status_path"].read_bytes() == before
    assert env["dispatched"] == [] and env["opened"] == [] and env["resolved"] == []
    reports = [row for row in _activity(harness) if bridge._HISTORICAL_RECORD_CORRUPTED in row.get("errors", [])]
    assert reports


@pytest.mark.parametrize("with_lease", [False, True])
def test_unwritten_pre_pinning_reservation_settles_safely_and_never_dispatches(
    harness: dict, two_environments: dict, with_lease: bool,
) -> None:
    """Our writer's pre-pinning reservation (dispatch_ref_sha=None, no checkpoint) settles safely."""
    env = two_environments
    current = _read_status(harness)
    current["tasks"].pop()
    task = next(t for t in current["tasks"] if t["id"] == TASK_ID)
    request = task[bridge.REQUEST_FIELD]
    settings = bridge._settings_for_environment(
        bridge.issuer_settings(harness["config"])[0], request["target_environment"],
    )
    task[bridge.ISSUANCE_FIELD] = bridge._issuance_record(
        state="issuing",
        task_id=TASK_ID,
        request=request,
        fingerprint=bridge.request_fingerprint(TASK_ID, request),
        settings=settings,
        receipt=bridge._receipt(
            None, errors=[], issued_at=NOW,
            github_repository=settings["github_repository"],
            dispatch_ref=settings["dispatch_ref"],
        ),
        updated_at=NOW,
    )
    harness["status_path"].write_text(json.dumps(current), encoding="utf-8")
    if with_lease:
        lease = build_lease(
            task_id=TASK_ID,
            release_id=str(harness["manifest"]["release_id"]),
            candidate_sha=request["candidate_sha"],
            manifest_digest=request["manifest_digest"],
            target_environment="staging",
            private_key=harness["private_key"],
            ttl_seconds=300,
            issued_at=NOW,
            request_fingerprint=bridge.request_fingerprint(TASK_ID, request),
            approval_id=request["approval_id"],
            approval_nonce_digest=bridge._safe_digest(request["nonce"]),
            github_repository=settings["github_repository"],
            dispatch_ref=settings["dispatch_ref"],
            dispatch_ref_sha=request["candidate_sha"],
        )
        env["stores"][settings["state_uri"]].record_issued(lease)
        env["run"](loader=lambda _: pytest.fail("unpinned recovery with durable lease must not load key"))
        after = env["record"]("staging")
        assert after["state"] == "issuing" and after["dispatch_ref_sha"] is None
        assert [r["lease_id"] for r in after["receipt"]["owned_lease_receipts"]] == [lease["lease_id"]]
        assert env["dispatched"] == []
        reports = [row for row in _activity(harness) if bridge._ISSUER_SETTINGS_CHANGED in row.get("errors", [])]
        assert reports
        # Subsequent cycles leave the checkpointed unpinned record untouched.
        assert not env["run"](loader=lambda _: pytest.fail("unpinned recovery must stay blocked"))
        assert env["record"]("staging") == after
        return

    # Without any durable lease, the unwritten pre-pinning reservation settles blocked.
    assert env["run"](loader=lambda _: pytest.fail("pre-pinning recovery must not load signing key"))
    settled = env["record"]("staging")
    assert settled["state"] == "blocked"
    assert settled["receipt"].get("issuance_not_attempted") is True
    assert env["dispatched"] == []


def test_config_example_bootstrap_enables_single_value_and_reverts_cleanly(
    harness: dict, two_environments: dict,
) -> None:
    """Finding #4: config.example.json ships single-value defaults with no empty environments."""
    example = json.loads((Path(__file__).resolve().parents[1] / ".orchestrator/config.example.json").read_text(encoding="utf-8"))
    assert "environments" not in example["release_lease_issuer"]
    example["release_lease_issuer"].update(
        enabled=True,
        state_uri="gs://unit-test-existing-bucket/release-leases",
        github_repository="example/odayplus",
        dispatch_ref="dev",
    )
    settings, errors = bridge.issuer_settings(example)
    assert errors == [] and settings is not None
    assert settings["state_uri"] == "gs://unit-test-existing-bucket/release-leases"
    assert settings["dispatch_ref"] == "dev"

    # Adding explicit mapping activates isolation; removing it reverts cleanly.
    example["release_lease_issuer"]["environments"] = copy.deepcopy(_ENVIRONMENTS)
    mapped, mapped_errors = bridge.issuer_settings(example)
    assert mapped_errors == [] and mapped is not None and "environments" in mapped
    example["release_lease_issuer"].pop("environments")
    reverted, revert_errors = bridge.issuer_settings(example)
    assert revert_errors == [] and reverted is not None and reverted["dispatch_ref"] == "dev"


# --------------------------------------------------------------------------
# One environment changes its store (ruling v9): single value <-> mapping
# --------------------------------------------------------------------------

_SINGLE_STORE = "gs://unit-test-existing-bucket/release-leases"
_MAPPED_STORE = _ENVIRONMENTS["staging"]["state_uri"]


@pytest.fixture
def store_change(harness: dict, two_environments: dict, monkeypatch: pytest.MonkeyPatch) -> dict:
    """One staging card that deployed once, before its environment changes store."""
    env = two_environments
    current = _read_status(harness)
    current["tasks"].pop()
    harness["status_path"].write_text(json.dumps(current), encoding="utf-8")
    monkeypatch.setattr(issuer_cli, "LeaseStateStore", bridge.LeaseStateStore)

    def deploy_first(direction: str) -> dict:
        old, new = {"to_mapping": (_SINGLE_STORE, _MAPPED_STORE), "to_single": (_MAPPED_STORE, _SINGLE_STORE)}[direction]
        mapping = env["issuer"].pop("environments")
        if direction == "to_single":
            env["issuer"]["environments"] = mapping
        assert env["run"]() and len(env["dispatched"]) == 1
        lease = env["dispatched"][0]["lease"]
        assert env["stores"][old].get(lease["lease_id"])["state"] == "issued"
        # The one normal load of a changed configuration: a new object, the same process.
        env["issuer"].pop("environments", None)
        if direction == "to_mapping":
            env["issuer"]["environments"] = mapping
        env["issuer"]["retired_state_uris"] = {"staging": [old]}
        env["opened"].clear()
        return {"old": old, "new": new, "lease": lease, "old_store": env["stores"][old], "new_store": env["stores"][new]}

    def approve(name: str, now: datetime = NOW, **changes) -> dict:
        _edit_task(harness, TASK_ID, bridge.REQUEST_FIELD, approval_id=f"approval-{name}", nonce=f"nonce-{name}",
                   approved_at=now.isoformat(), expires_at=(now + timedelta(minutes=5)).isoformat(), **changes)
        env["run"](now=now)
        return env["record"]("staging")

    return {**env, "deploy_first": deploy_first, "approve": approve}


@pytest.mark.parametrize("direction", ["to_mapping", "to_single"])
@pytest.mark.parametrize("ending", ["revoked", "expired"])
def test_after_a_store_change_the_same_card_takes_a_new_approval_once_its_lease_ended(
    harness: dict, store_change: dict, capsys, direction: str, ending: str,
) -> None:
    env = store_change
    moved = env["deploy_first"](direction)
    lease_id = moved["lease"]["lease_id"]

    # Still usable in the store it was issued in: refused, and never revoked on the card's behalf.
    active = env["approve"]("too-early")
    assert active["state"] == "blocked" and bridge._OTHER_APPROVAL_ACTIVE in active["receipt"]["errors"]
    assert moved["old_store"].get(lease_id)["state"] == "issued" and moved["new_store"].list_records() == []
    assert len(env["dispatched"]) == 1

    now = NOW
    if ending == "revoked":
        # The README's command, naming the store the lease was issued in.
        assert issuer_cli.main(["revoke", lease_id, "--reason", "store change", "--state-dir", moved["old"]]) == 0
        capsys.readouterr()
    else:
        now = NOW + timedelta(minutes=10)
    ended = moved["old_store"].list_records()

    record = env["approve"]("after", now)
    assert record["state"] == "dispatched", record["receipt"]["errors"]
    assert record["state_uri"] == moved["new"]
    assert len(env["dispatched"]) == 2
    sent = env["dispatched"][1]["lease"]
    assert [row["lease_id"] for row in moved["new_store"].list_records()] == [sent["lease_id"]] != [lease_id]
    # The old store was only read, and its lease never became a pointer into the new one.
    assert moved["old_store"].list_records() == ended
    assert lease_id not in json.dumps(record["receipt"])
    assert set(env["opened"]) == {moved["old"], moved["new"]}
    assert not env["run"](now=now) and len(env["dispatched"]) == 2

    # Changing back later needs no other declaration: a store may be both listed and present.
    env["issuer"]["retired_state_uris"] = {"staging": [_SINGLE_STORE, _MAPPED_STORE]}
    settings = bridge._settings_for_environment(bridge.issuer_settings(harness["config"])[0], "staging")
    assert settings["retired_state_uris"] == [moved["old"]]


def _consume(env: dict, moved: dict) -> None:
    moved["old_store"].consume(moved["lease"], consumed_by="run-1")


def _copy_to_the_new_store(env: dict, moved: dict) -> None:
    """A snapshot taken before the lease was consumed says nothing about what happened to it since."""
    moved["new_store"].record_issued(moved["lease"], issued_by=bridge.ISSUER_NAME)
    _consume(env, moved)
    env["issuer"].pop("retired_state_uris")


def _lose_the_record(env: dict, moved: dict) -> None:
    _write_old(moved, None)


def _change_the_record(env: dict, moved: dict) -> None:
    record = moved["old_store"].get(moved["lease"]["lease_id"])
    record["lease"]["expires_at"] = (NOW - timedelta(hours=1)).isoformat()
    _write_old(moved, record)


def _write_old(moved: dict, record: dict | None) -> None:
    path = moved["old_store"].directory / f"{moved['lease']['lease_id']}.json"
    path.unlink()
    if record is not None:
        path.write_text(json.dumps(record), encoding="utf-8")


_UNSETTLED_STORES = {
    "consumed": (_consume, bridge._RETIRED_LEASE_CONSUMED),
    "not_declared": (lambda env, moved: env["issuer"].pop("retired_state_uris"), bridge._HISTORY_STORE_UNTRUSTED),
    "declared_for_another_environment": (
        lambda env, moved: env["issuer"].update(retired_state_uris={"dev": [moved["old"]]}), bridge._HISTORY_STORE_UNTRUSTED),
    "copied_to_the_new_store": (_copy_to_the_new_store, bridge._HISTORY_STORE_UNTRUSTED),
    "record_missing": (_lose_the_record, bridge._HISTORICAL_RECORD_CORRUPTED),
    "record_changed": (_change_the_record, bridge._HISTORICAL_SIGNATURE_UNVERIFIABLE),
    "store_cannot_be_opened": (lambda env, moved: env["stores"].pop(moved["old"]), bridge._LEASE_LOOKUP_FAILED),
}


@pytest.mark.parametrize("direction", ["to_mapping", "to_single"])
@pytest.mark.parametrize("case", _UNSETTLED_STORES)
def test_after_a_store_change_anything_but_a_proven_end_keeps_refusing(
    harness: dict, store_change: dict, direction: str, case: str,
) -> None:
    """Long after expiry, so only what the old store can prove is left to decide."""
    env = store_change
    moved = env["deploy_first"](direction)
    change, expected = _UNSETTLED_STORES[case]
    change(env, moved)
    old, new = moved["old_store"].list_records(), moved["new_store"].list_records()
    config = copy.deepcopy(harness["config"])
    for attempt in range(2):
        record = env["approve"](f"again-{attempt}", NOW + timedelta(minutes=10 * (attempt + 1)))
        assert record["state"] == "blocked" and expected in record["receipt"]["errors"], record["receipt"]["errors"]
        assert record["receipt"]["issuance_not_attempted"] is True
    assert len(env["dispatched"]) == 1 and harness["config"] == config
    assert moved["old_store"].list_records() == old and moved["new_store"].list_records() == new


def test_a_lease_the_card_has_no_receipt_for_is_still_found_in_a_retired_store(
    harness: dict, store_change: dict,
) -> None:
    env = store_change
    moved = env["deploy_first"]("to_mapping")
    current = _read_status(harness)
    del current["tasks"][1][bridge.ISSUANCE_FIELD]
    harness["status_path"].write_text(json.dumps(current), encoding="utf-8")
    record = env["approve"]("unaware")
    assert record["state"] == "blocked" and bridge._OTHER_APPROVAL_ACTIVE in record["receipt"]["errors"]
    assert moved["old_store"].list_records()[0]["state"] == "issued" and moved["new_store"].list_records() == []


def test_a_retired_lease_of_this_very_approval_is_never_dispatched_or_revoked(
    harness: dict, store_change: dict,
) -> None:
    """Its receipt is gone and the approval is live again: it still is not the present store's lease."""
    env = store_change
    moved = env["deploy_first"]("to_mapping")
    current = _read_status(harness)
    del current["tasks"][1][bridge.ISSUANCE_FIELD]
    harness["status_path"].write_text(json.dumps(current), encoding="utf-8")
    assert env["run"]()
    record = env["record"]("staging")
    assert record["state"] == "blocked" and bridge._CURRENT_LEASE_USED in record["receipt"]["errors"]
    assert len(env["dispatched"]) == 1 and moved["old_store"].list_records()[0]["state"] == "issued"
    assert moved["new_store"].list_records() == []


@pytest.mark.parametrize("died", ["before_the_write", "after_the_write"])
def test_an_interrupted_issuance_survives_a_store_change(
    harness: dict, store_change: dict, died: str,
) -> None:
    """Its reservation waits untouched; a new approval follows once the old store settles it."""
    env = store_change
    mapping = env["issuer"].pop("environments")

    def die(config, candidate):
        receipt = candidate["tasks"][1][bridge.ISSUANCE_FIELD]
        if receipt["state"] == "issued":
            raise _ProcessDied
        return harness["commit"](config, candidate)

    def no_key(_):
        raise _ProcessDied

    with pytest.raises(_ProcessDied):
        env["run"](commit=die, loader=no_key if died == "before_the_write" else None)
    reservation = env["record"]("staging")
    assert reservation["state"] == "issuing" and reservation["state_uri"] == _SINGLE_STORE
    env["issuer"].update(environments=mapping, retired_state_uris={"staging": [_SINGLE_STORE]})
    assert not env["run"](loader=lambda _: pytest.fail("a reservation never continues in another store"))
    assert env["record"]("staging") == reservation and env["dispatched"] == []

    if died == "after_the_write":
        early = env["approve"]("early")
        assert early["state"] == "blocked" and bridge._OTHER_APPROVAL_ACTIVE in early["receipt"]["errors"]
    record = env["approve"]("next", NOW + timedelta(minutes=10))
    assert record["state"] == "dispatched", record["receipt"]["errors"]
    assert [call["lease"]["approval_id"] for call in env["dispatched"]] == ["approval-next"]
    assert record["state_uri"] == _MAPPED_STORE


def test_a_reservation_resumes_under_another_spelling_of_its_store_and_repository(
    harness: dict, two_environments: dict,
) -> None:
    env = two_environments
    env["interrupt"]("staging")
    lease_ids = env["ids"]("staging")
    spelled = _MAPPED_STORE + "/"
    env["stores"][spelled] = env["stores"][_MAPPED_STORE]
    env["issuer"]["environments"]["staging"]["state_uri"] = spelled
    env["issuer"]["github_repository"] = "Example/ODayPlus"
    assert env["run"](loader=lambda _: pytest.fail("a recovery never signs again"))
    assert [call["lease"]["lease_id"] for call in env["dispatched"]] == lease_ids
    assert env["dispatched"][0]["settings"]["github_repository"] == "example/odayplus"


@pytest.mark.parametrize("retired", [
    None, {}, [], "gs://a/b", {"qa": ["gs://a/b"]}, {"staging": []}, {"staging": "gs://a/b"}, {"staging": ["/tmp/leases"]},
    {"staging": ["GS://a/b"]}, {"staging": ["gs://a"]}, {"staging": ["gs://[bad/leases"]}, {"staging": [7]},
])
def test_unusable_retired_stores_disable_the_issuer(harness: dict, two_environments: dict, retired) -> None:
    env = two_environments
    env["issuer"]["retired_state_uris"] = retired
    settings, errors = bridge.issuer_settings(harness["config"])
    assert settings is None and any("retired_state_uris" in error for error in errors), errors
    before = harness["status_path"].read_bytes()
    assert not env["run"](loader=lambda _: pytest.fail("no key under invalid settings"))
    assert harness["status_path"].read_bytes() == before and env["opened"] == env["dispatched"] == []


def test_the_signed_commit_is_judged_by_the_registry_in_the_supervisor_too(
    harness: dict, two_environments: dict, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The bridge and the shared issuer judge one SHA: the resolved commit, never the candidate in its place."""
    from delivery_toolchain.e2e.check_release_gate_registry import (
        check_candidate_ancestry as real_ancestry,
    )

    judged: list[str] = []

    def ancestry(candidate_sha, release_sha, root):
        judged.append(release_sha)
        return real_ancestry(candidate_sha, release_sha, root)

    monkeypatch.setattr("delivery_toolchain.release.check_runtime_admission.check_candidate_ancestry", ancestry)
    signing: list[str] = []
    issue = bridge.issue_release_lease

    def observed(**kwargs):
        judged.clear()
        try:
            return issue(**dict(kwargs, before_write=lambda row: signing.extend(judged) or kwargs["before_write"](row)))
        finally:
            assert "release_sha" not in kwargs

    monkeypatch.setattr(bridge, "issue_release_lease", observed)
    env = two_environments
    assert env["run"]()
    assert signing == [env["commits"]["e_staging"], env["commits"]["e_production"]]
    assert {call["lease"]["dispatch_ref_sha"] for call in env["dispatched"]} == {
        env["commits"]["e_staging"], env["commits"]["e_production"],
    }


# --------------------------------------------------------------------------
# Ruling v12 regressions: unified CLI/Supervisor, independent retired stores,
# cross-environment attribution, commit-pinned evidence, and rollback safety.
# --------------------------------------------------------------------------


def _cli_manual_issue(
    harness: dict,
    env: dict,
    monkeypatch: pytest.MonkeyPatch,
    *,
    task_id: str = TASK_ID,
    environment: str = "staging",
    state_uri: str | None = None,
    dispatch_ref: str | None = None,
    dispatch_ref_sha: str | None = None,
    now: datetime = NOW,
    private_key_loader=None,
    sync_config: bool = True,
) -> tuple[dict | None, list[str]]:
    harness["store_clock"][0] = now
    if sync_config:
        _write_canonical_config(harness["config"])
    monkeypatch.setattr(issuer_cli, "LeaseStateStore", bridge.LeaseStateStore)
    expected = _ENVIRONMENTS.get(environment, {})
    return bridge.issue_manual_release_lease(
        harness["config"],
        task_id=task_id,
        target_environment=environment,
        github_repository=harness["config"]["release_lease_issuer"]["github_repository"],
        dispatch_ref=dispatch_ref if dispatch_ref is not None else expected.get("dispatch_ref"),
        dispatch_ref_sha=(
            dispatch_ref_sha if dispatch_ref_sha is not None else env["commits"].get(f"e_{environment}")
        ),
        state_uri=state_uri if state_uri is not None else expected.get("state_uri"),
        commit_status=harness["commit"],
        private_key_loader=private_key_loader or (lambda _: harness["private_key"]),
        public_key_loader=lambda *_: harness["private_key"].public_key(),
        state_store_factory=bridge.LeaseStateStore,
        now=now,
    )


def test_v12_group1_cli_and_supervisor_interleave_on_same_card_at_most_once(
    harness: dict, two_environments: dict, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Group 1: CLI and Supervisor share canonical approval, nonce, receipt, and store checks."""
    env = two_environments
    current = _read_status(harness)
    current["tasks"].pop()
    harness["status_path"].write_text(json.dumps(current), encoding="utf-8")

    # 1. CLI issues first; second CLI call and Supervisor both produce zero new leases/dispatches.
    lease, errors = _cli_manual_issue(harness, env, monkeypatch)
    assert lease is not None and errors == []
    assert env["record"]("staging")["state"] == "issued"
    assert env["ids"]("staging") == [lease["lease_id"]]

    second_lease, second_errors = _cli_manual_issue(harness, env, monkeypatch)
    assert second_lease is None and any("already reached terminal state" in e for e in second_errors)
    assert env["ids"]("staging") == [lease["lease_id"]]
    assert not env["run"]() and env["dispatched"] == []

    # 2. Same card with new approval while original lease is still active: BOTH CLI and Supervisor refuse.
    _edit_task(harness, TASK_ID, bridge.REQUEST_FIELD, approval_id="approval-early", nonce="nonce-early")
    blocked_lease, blocked_errors = _cli_manual_issue(harness, env, monkeypatch)
    assert blocked_lease is None and bridge._OTHER_APPROVAL_ACTIVE in blocked_errors
    assert env["ids"]("staging") == [lease["lease_id"]]
    assert not env["run"]() and env["dispatched"] == []

    # 3. Once original is revoked and a new valid approval exists, CLI succeeds once and Supervisor skips.
    env["stores"][_ENVIRONMENTS["staging"]["state_uri"]].revoke(lease, reason="superseded")
    _edit_task(harness, TASK_ID, bridge.REQUEST_FIELD, approval_id="approval-retry", nonce="nonce-retry")
    retried_lease, retried_errors = _cli_manual_issue(harness, env, monkeypatch)
    assert retried_lease is not None and retried_errors == []
    assert retried_lease["lease_id"] != lease["lease_id"]
    assert env["record"]("staging")["state"] == "issued"
    assert len(env["ids"]("staging")) == 2
    assert not env["run"]() and env["dispatched"] == []

    # 4. Supervisor dispatches first on a fresh approval -> CLI refuses with zero new leases.
    later = NOW + timedelta(minutes=10)
    _edit_task(
        harness, TASK_ID, bridge.REQUEST_FIELD,
        approval_id="approval-sv", nonce="nonce-sv",
        approved_at=later.isoformat(), expires_at=(later + timedelta(minutes=5)).isoformat(),
    )
    assert env["run"](now=later) and len(env["dispatched"]) == 1
    sv_ids = env["ids"]("staging")
    after_sv, after_sv_errors = _cli_manual_issue(harness, env, monkeypatch, now=later)
    assert after_sv is None and any("already reached terminal state" in e for e in after_sv_errors)
    assert env["ids"]("staging") == sv_ids

    # 5. Missing approval on a card -> CLI refuses before opening any store or loading key.
    current = _read_status(harness)
    del current["tasks"][1][bridge.REQUEST_FIELD]
    harness["status_path"].write_text(json.dumps(current), encoding="utf-8")
    env["opened"].clear()
    no_req, no_req_errors = _cli_manual_issue(
        harness, env, monkeypatch, now=later,
        private_key_loader=lambda _: pytest.fail("missing approval must not load key"),
    )
    assert no_req is None and no_req_errors
    assert env["opened"] == [] and env["ids"]("staging") == sv_ids


def test_v12_group1_cli_refuses_when_retired_store_blocks_same_card(
    harness: dict, two_environments: dict, monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    """Group 1: when a retired store has a consumed lease, CLI refuses identically to Supervisor."""
    env = two_environments
    current = _read_status(harness)
    current["tasks"].pop()
    harness["status_path"].write_text(json.dumps(current), encoding="utf-8")
    old_uri = "gs://unit-test-existing-bucket/release-leases"
    old_store = env["stores"][old_uri]
    old_req = dict(env["requests"]["staging"], approval_id="approval-consumed", nonce="nonce-consumed")
    old_lease = build_lease(
        task_id=TASK_ID, release_id=env["manifests"]["staging"]["release_id"],
        candidate_sha=env["commits"]["c_staging"],
        manifest_digest=env["manifests"]["staging"]["manifest_digest"],
        target_environment="staging", private_key=harness["private_key"],
        ttl_seconds=300, issued_at=NOW,
        request_fingerprint=bridge.request_fingerprint(TASK_ID, old_req),
        approval_id="approval-consumed",
        approval_nonce_digest=bridge._safe_digest("nonce-consumed"),
        github_repository="example/odayplus",
        dispatch_ref="release/staging",
        dispatch_ref_sha=env["commits"]["e_staging"],
    )
    old_store.record_issued(old_lease, issued_by=bridge.ISSUER_NAME)
    old_store.consume(old_lease, consumed_by="run-consumed")
    env["issuer"]["retired_state_uris"] = {"staging": [old_uri]}
    later = NOW + timedelta(minutes=10)
    _edit_task(
        harness, TASK_ID, bridge.REQUEST_FIELD,
        approval_id="approval-new", nonce="nonce-new",
        approved_at=later.isoformat(), expires_at=(later + timedelta(minutes=5)).isoformat(),
    )

    lease, errors = _cli_manual_issue(harness, env, monkeypatch, now=later)
    assert lease is None and bridge._RETIRED_LEASE_CONSUMED in errors
    assert env["ids"]("staging") == [] and env["dispatched"] == []

    # Same refusal via Supervisor with zero new leases or dispatches.
    _edit_task(
        harness, TASK_ID, bridge.REQUEST_FIELD,
        approval_id="approval-new-2", nonce="nonce-new-2",
        approved_at=later.isoformat(), expires_at=(later + timedelta(minutes=5)).isoformat(),
    )
    assert env["run"](now=later) and env["dispatched"] == []
    assert bridge._RETIRED_LEASE_CONSUMED in env["record"]("staging")["receipt"]["errors"]
    assert env["ids"]("staging") == []


def test_v12_group1_cli_refuses_when_approval_replaced_before_write(
    harness: dict, two_environments: dict, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Group 1: approval replaced during CLI key load stops before writing a lease."""
    env = two_environments
    current = _read_status(harness)
    current["tasks"].pop()
    harness["status_path"].write_text(json.dumps(current), encoding="utf-8")

    def swap_and_load(_):
        on_disk = _read_status(harness)
        on_disk["tasks"][1][bridge.REQUEST_FIELD].update(approval_id="approval-swapped", nonce="nonce-swapped")
        harness["status_path"].write_text(json.dumps(on_disk), encoding="utf-8")
        return harness["private_key"]

    lease, errors = _cli_manual_issue(harness, env, monkeypatch, private_key_loader=swap_and_load)
    assert lease is None and bridge._AUTHORIZATION_CHANGED in errors
    assert env["ids"]("staging") == [] and env["dispatched"] == []


@pytest.mark.parametrize("order", [("a", "b"), ("b", "a")])
@pytest.mark.parametrize("ending", ["revoked", "expired"])
@pytest.mark.parametrize("pointer", ["null_id", "explicit_id"])
def test_v12_group2_two_retired_stores_never_let_a_copy_settle_a_missing_original(
    harness: dict, two_environments: dict, tmp_path: Path,
    order: tuple[str, str], ending: str, pointer: str,
) -> None:
    """Group 2: both retired-store orders refuse when store B lost its original and store A has a copy."""
    env = two_environments
    current = _read_status(harness)
    current["tasks"].pop()
    harness["status_path"].write_text(json.dumps(current), encoding="utf-8")

    uris = {"a": "gs://unit-test-retired-a/leases", "b": "gs://unit-test-retired-b/leases"}
    for key, uri in uris.items():
        d = tmp_path / f"retired-{key}"
        d.mkdir()
        env["stores"][uri] = LeaseStateStore(d, require_existing=True)

    old_req = dict(
        env["requests"]["staging"], approval_id="approval-old", nonce="nonce-old",
        approved_at=(NOW - timedelta(minutes=10)).isoformat(),
        expires_at=(NOW - timedelta(minutes=5)).isoformat(),
    )
    old_fp = bridge.request_fingerprint(TASK_ID, old_req)
    old_lease = build_lease(
        task_id=TASK_ID, release_id=env["manifests"]["staging"]["release_id"],
        candidate_sha=env["commits"]["c_staging"],
        manifest_digest=env["manifests"]["staging"]["manifest_digest"],
        target_environment="staging", private_key=harness["private_key"],
        ttl_seconds=300, issued_at=NOW - timedelta(minutes=10),
        request_fingerprint=old_fp, approval_id="approval-old",
        approval_nonce_digest=bridge._safe_digest("nonce-old"),
        github_repository="example/odayplus",
        dispatch_ref="release/staging",
        dispatch_ref_sha=env["commits"]["e_staging"],
    )
    # Revoked or expired copy lives ONLY in store A; store B (the original store) is empty.
    harness["store_clock"][0] = NOW - timedelta(minutes=9)
    env["stores"][uris["a"]].record_issued(old_lease, issued_by=bridge.ISSUER_NAME)
    if ending == "revoked":
        env["stores"][uris["a"]].revoke(old_lease, reason="copy-in-other-store")
    harness["store_clock"][0] = NOW

    history_entry = bridge._issuance_record(
        state="blocked", task_id=TASK_ID, request=old_req, fingerprint=old_fp,
        settings={
            "secret_reference": harness["config"]["release_lease_issuer"]["secret_reference"],
            "state_uri": uris["b"],
            "github_repository": "example/odayplus",
            "dispatch_ref": "release/staging",
        },
        receipt=bridge._receipt(
            None if pointer == "null_id" else old_lease,
            errors=["issuing reservation has no durable lease record"],
            issued_at=NOW - timedelta(minutes=9),
            github_repository="example/odayplus",
            dispatch_ref="release/staging",
            dispatch_ref_sha=env["commits"]["e_staging"],
        ),
        updated_at=NOW - timedelta(minutes=9),
    )
    if pointer == "explicit_id":
        history_entry["receipt"]["lease_id"] = old_lease["lease_id"]
    status = _read_status(harness)
    status["tasks"][1][bridge.ISSUANCE_HISTORY_FIELD] = [history_entry]
    status["tasks"][1][bridge.REQUEST_FIELD] = dict(
        env["requests"]["staging"], approval_id="approval-new", nonce="nonce-new",
        approved_at=NOW.isoformat(), expires_at=(NOW + timedelta(minutes=5)).isoformat(),
    )
    harness["status_path"].write_text(json.dumps(status), encoding="utf-8")
    env["issuer"]["retired_state_uris"] = {"staging": [uris[order[0]], uris[order[1]]]}

    assert env["run"](now=NOW)
    record = env["record"]("staging")
    assert record["state"] == "blocked"
    assert bridge._HISTORICAL_RECORD_CORRUPTED in record["receipt"]["errors"]
    assert env["dispatched"] == [] and env["ids"]("staging") == []


@pytest.mark.parametrize("order", [("a", "b"), ("b", "a")])
def test_v12_group2_two_retired_stores_with_unknown_state_refuse_in_both_orders(
    harness: dict, two_environments: dict, tmp_path: Path, order: tuple[str, str],
) -> None:
    """Group 2: an unknown lease state in either retired store refuses in both orders."""
    env = two_environments
    current = _read_status(harness)
    current["tasks"].pop()
    harness["status_path"].write_text(json.dumps(current), encoding="utf-8")
    uris = {"a": "gs://unit-test-retired-a/leases", "b": "gs://unit-test-retired-b/leases"}
    for key, uri in uris.items():
        d = tmp_path / f"unk-{key}"
        d.mkdir()
        env["stores"][uri] = LeaseStateStore(d, require_existing=True)
    # Write a lease with an unknown state into store B.
    weird = build_lease(
        task_id=TASK_ID, release_id=env["manifests"]["staging"]["release_id"],
        candidate_sha=env["commits"]["c_staging"],
        manifest_digest=env["manifests"]["staging"]["manifest_digest"],
        target_environment="staging", private_key=harness["private_key"],
        ttl_seconds=300, issued_at=NOW - timedelta(minutes=10),
        request_fingerprint=bridge._safe_digest("old-fp"),
        approval_id="approval-unk",
        approval_nonce_digest=bridge._safe_digest("nonce-unk"),
        github_repository="example/odayplus",
        dispatch_ref="release/staging",
        dispatch_ref_sha=env["commits"]["e_staging"],
    )
    row = env["stores"][uris["b"]].record_issued(weird, issued_by=bridge.ISSUER_NAME)
    row["state"] = "corrupted_unknown_state"
    (env["stores"][uris["b"]].directory / f"{weird['lease_id']}.json").write_text(json.dumps(row), encoding="utf-8")
    env["issuer"]["retired_state_uris"] = {"staging": [uris[order[0]], uris[order[1]]]}

    assert env["run"](now=NOW)
    record = env["record"]("staging")
    assert record["state"] == "blocked"
    assert bridge._UNKNOWN_LEASE_STATE in record["receipt"]["errors"]
    assert env["dispatched"] == [] and env["ids"]("staging") == []


@pytest.mark.parametrize("direction", ["to_mapping", "to_single"])
@pytest.mark.parametrize("ending", ["revoked", "expired"])
def test_v12_group2_cross_environment_signed_lease_with_lost_receipt_is_refused(
    harness: dict, two_environments: dict, direction: str, ending: str,
) -> None:
    """Group 2: even with a lost card receipt, another environment's ended lease refuses both directions."""
    env = two_environments
    current = _read_status(harness)
    current["tasks"].pop()
    harness["status_path"].write_text(json.dumps(current), encoding="utf-8")
    shared_uri = "gs://unit-test-existing-bucket/release-leases"
    mapped_uri = _ENVIRONMENTS["staging"]["state_uri"]
    prod_req = dict(
        env["requests"]["production"], approval_id="prod-old", nonce="prod-old-nonce",
        approved_at=(NOW - timedelta(minutes=10)).isoformat(),
        expires_at=(NOW - timedelta(minutes=5)).isoformat(),
    )
    prod_lease = build_lease(
        task_id=TASK_ID, release_id=env["manifests"]["production"]["release_id"],
        candidate_sha=env["commits"]["c_production"],
        manifest_digest=env["manifests"]["production"]["manifest_digest"],
        target_environment="production", private_key=harness["private_key"],
        ttl_seconds=300, issued_at=NOW - timedelta(minutes=10),
        request_fingerprint=bridge.request_fingerprint(TASK_ID, prod_req),
        approval_id="prod-old",
        approval_nonce_digest=bridge._safe_digest("prod-old-nonce"),
        github_repository="example/odayplus",
        dispatch_ref="release/production",
        dispatch_ref_sha=env["commits"]["e_production"],
    )
    harness["store_clock"][0] = NOW - timedelta(minutes=9)
    # Place the production lease in the shared store (retired in to_mapping, present in to_single).
    env["stores"][shared_uri].record_issued(prod_lease, issued_by=bridge.ISSUER_NAME)
    if ending == "revoked":
        env["stores"][shared_uri].revoke(prod_lease, reason="prod-cancelled")
    harness["store_clock"][0] = NOW

    if direction == "to_mapping":
        env["issuer"]["retired_state_uris"] = {"staging": [shared_uri]}
    else:
        env["issuer"].pop("environments", None)
        env["issuer"]["retired_state_uris"] = {"staging": [mapped_uri]}
        env["push_ref"]("release/global", env["commits"]["e_staging"])

    assert env["run"](now=NOW)
    record = env["record"]("staging")
    assert record["state"] == "blocked"
    assert bridge._CROSS_ENVIRONMENT_LEASE in record["receipt"]["errors"]
    assert env["dispatched"] == []


def test_v12_group2_revert_to_shared_store_refuses_consumed_lease_already_in_shared_store(
    harness: dict, two_environments: dict,
) -> None:
    """Group 2: reverting to a shared store still refuses a card whose lease there was consumed."""
    env = two_environments
    current = _read_status(harness)
    current["tasks"].pop()
    harness["status_path"].write_text(json.dumps(current), encoding="utf-8")
    shared_uri = "gs://unit-test-existing-bucket/release-leases"
    mapped_uri = _ENVIRONMENTS["staging"]["state_uri"]
    old_req = dict(env["requests"]["staging"], approval_id="st-shared", nonce="st-shared-nonce")
    old_lease = build_lease(
        task_id=TASK_ID, release_id=env["manifests"]["staging"]["release_id"],
        candidate_sha=env["commits"]["c_staging"],
        manifest_digest=env["manifests"]["staging"]["manifest_digest"],
        target_environment="staging", private_key=harness["private_key"],
        ttl_seconds=300, issued_at=NOW - timedelta(minutes=10),
        request_fingerprint=bridge.request_fingerprint(TASK_ID, old_req),
        approval_id="st-shared",
        approval_nonce_digest=bridge._safe_digest("st-shared-nonce"),
        github_repository="example/odayplus",
        dispatch_ref="release/global",
        dispatch_ref_sha=env["commits"]["e_staging"],
    )
    harness["store_clock"][0] = NOW - timedelta(minutes=9)
    env["stores"][shared_uri].record_issued(old_lease, issued_by=bridge.ISSUER_NAME)
    env["stores"][shared_uri].consume(old_lease, consumed_by="run-earlier")
    harness["store_clock"][0] = NOW

    env["issuer"].pop("environments", None)
    env["issuer"]["retired_state_uris"] = {"staging": [mapped_uri]}
    env["push_ref"]("release/global", env["commits"]["e_staging"])
    assert env["run"](now=NOW)
    record = env["record"]("staging")
    assert record["state"] == "blocked"
    assert bridge._RETIRED_LEASE_CONSUMED in record["receipt"]["errors"]
    assert env["dispatched"] == []


@pytest.mark.parametrize("bad_kind", ["misplaced_env", "symlink_registry", "non_evidence_drift"])
def test_v12_group3_commit_pinned_evidence_refuses_bad_commits_and_keeps_working_tree_clean(
    harness: dict, two_environments: dict, monkeypatch: pytest.MonkeyPatch, bad_kind: str,
) -> None:
    """Group 3: misplaced, symlinked, or non-evidence commits are refused by both CLI and Supervisor."""
    env = two_environments
    current = _read_status(harness)
    current["tasks"].pop()
    harness["status_path"].write_text(json.dumps(current), encoding="utf-8")
    bad_sha = {
        "misplaced_env": env["commits"]["e_production"],
        "symlink_registry": env["commits"]["e_staging_symlink"],
        "non_evidence_drift": env["commits"]["e_staging_drift"],
    }[bad_kind]
    env["push_ref"]("release/staging", bad_sha)

    cli_lease, cli_errors = _cli_manual_issue(harness, env, monkeypatch, dispatch_ref_sha=bad_sha)
    assert cli_lease is None and cli_errors
    assert env["ids"]("staging") == [] and env["dispatched"] == []

    assert env["run"]()
    record = env["record"]("staging")
    assert record["state"] == "blocked"
    assert env["ids"]("staging") == [] and env["dispatched"] == []
    assert env["working_tree_snapshot"]() == env["initial_wt"]


@pytest.mark.parametrize("ref_kind", ["branch", "lightweight_tag", "annotated_tag", "ambiguous_collision"])
def test_v12_group4_branch_tag_peeled_tag_and_collision_through_supervisor_and_cli(
    harness: dict, two_environments: dict, monkeypatch: pytest.MonkeyPatch, ref_kind: str,
) -> None:
    """Group 4: real git branch/tag/peeled tag resolution and ambiguous collision refusal."""
    env = two_environments
    current = _read_status(harness)
    current["tasks"].pop()
    harness["status_path"].write_text(json.dumps(current), encoding="utf-8")
    ref_name = f"cutover-{ref_kind.replace('_', '-')}"
    e_sha = env["commits"]["e_staging"]
    other_sha = env["commits"]["e_staging_2"]
    run_git = env["git"]
    if ref_kind == "branch":
        run_git("push", "--force", "configured", f"{e_sha}:refs/heads/{ref_name}")
    elif ref_kind == "lightweight_tag":
        run_git("tag", "-f", ref_name, e_sha)
        run_git("push", "--force", "configured", f"refs/tags/{ref_name}:refs/tags/{ref_name}")
    elif ref_kind == "annotated_tag":
        run_git("tag", "-f", "-a", ref_name, "-m", "annotated release", e_sha)
        run_git("push", "--force", "configured", f"refs/tags/{ref_name}:refs/tags/{ref_name}")
    elif ref_kind == "ambiguous_collision":
        run_git("push", "--force", "configured", f"{e_sha}:refs/heads/{ref_name}")
        run_git("tag", "-f", "-a", ref_name, "-m", "conflicting tag", other_sha)
        run_git("push", "--force", "configured", f"refs/tags/{ref_name}:refs/tags/{ref_name}")
    env["issuer"]["environments"]["staging"]["dispatch_ref"] = ref_name

    if ref_kind == "ambiguous_collision":
        cli_lease, cli_errors = _cli_manual_issue(harness, env, monkeypatch, dispatch_ref=ref_name, dispatch_ref_sha=e_sha)
        assert cli_lease is None and any("does not resolve to exactly one commit" in e for e in cli_errors)
        assert env["run"]() and env["dispatched"] == []
        assert env["record"]("staging")["state"] == "blocked"
        assert env["ids"]("staging") == []
    else:
        assert env["run"]() and len(env["dispatched"]) == 1
        assert env["dispatched"][0]["lease"]["dispatch_ref"] == ref_name
        assert env["dispatched"][0]["lease"]["dispatch_ref_sha"] == e_sha


def test_v12_group4_single_value_rollback_blocks_staging_initial_release_same_store_lineage(
    harness: dict, two_environments: dict,
) -> None:
    """Group 4: single-value rollback cannot satisfy staging initial-release lineage with the same store."""
    from delivery_toolchain.release.check_runtime_admission import (
        initial_release_admission_errors,
    )

    shared_store = two_environments["stores"]["gs://unit-test-existing-bucket/release-leases"]
    prod_lease = build_lease(
        task_id=_PROD_TASK_ID, release_id="odp-prod-existing",
        candidate_sha=two_environments["commits"]["c_production"],
        manifest_digest=two_environments["manifests"]["production"]["manifest_digest"],
        target_environment="production", private_key=harness["private_key"],
        ttl_seconds=300, issued_at=NOW,
    )
    shared_store.record_issued(prod_lease, issued_by=bridge.ISSUER_NAME)
    before = shared_store.list_records()
    manifest = dict(
        two_environments["manifests"]["staging"],
        initial_release_recovery={"environment": "staging", "recovery_method": "hold"},
    )
    errors = initial_release_admission_errors(
        manifest,
        environment="staging",
        receipt={},
        state_store=shared_store,
        lineage_state_store=shared_store,
        now=NOW,
    )
    assert any("--lineage-state-uri names the staging lease store itself" in e for e in errors), errors
    assert shared_store.list_records() == before


@pytest.mark.parametrize("ending", ["revoked", "expired"])
def test_v12_group4_full_rollback_old_verifier_refuses_new_signed_leases_and_preserves_evidence(
    harness: dict, two_environments: dict, monkeypatch: pytest.MonkeyPatch, ending: str,
) -> None:
    """Group 4: pre-cutover verifier cannot verify new signed leases (even revoked/expired) and keeps them intact."""
    env = two_environments
    current = _read_status(harness)
    current["tasks"].pop()
    harness["status_path"].write_text(json.dumps(current), encoding="utf-8")
    assert env["run"]() and len(env["dispatched"]) == 1
    new_lease = env["dispatched"][0]["lease"]
    store = env["stores"][_ENVIRONMENTS["staging"]["state_uri"]]
    harness["store_clock"][0] = NOW
    if ending == "revoked":
        store.revoke(new_lease, reason="rollback-pause")
        check_now = NOW
    else:
        check_now = NOW + timedelta(minutes=10)
    before_records = store.list_records()

    # Simulate pre-cutover origin/dev verifier whose LEASE_FIELDS lack dispatch binding fields.
    with monkeypatch.context() as old_verifier:
        old_verifier.setattr(
            native_lease,
            "LEASE_FIELDS",
            tuple(
                field for field in native_lease.LEASE_FIELDS
                if field not in ("github_repository", "dispatch_ref", "dispatch_ref_sha")
            ),
        )
        _edit_task(
            harness, TASK_ID, bridge.REQUEST_FIELD,
            approval_id="approval-after-rollback", nonce="nonce-after-rollback",
            approved_at=check_now.isoformat(), expires_at=(check_now + timedelta(minutes=5)).isoformat(),
        )
        assert env["run"](now=check_now)
    record = env["record"]("staging")
    assert record["state"] == "blocked"
    assert bridge._HISTORICAL_SIGNATURE_UNVERIFIABLE in record["receipt"]["errors"]
    assert store.list_records() == before_records
    assert len(env["dispatched"]) == 1


# --------------------------------------------------------------------------
# Ruling v15 regressions: true concurrent recovery & pre-write mutual
# exclusion, store/env attribution, git replace & early stop, cutover drain.
# --------------------------------------------------------------------------


@pytest.mark.parametrize("mode", ["normal_cas", "winner_sync_failure"])
def test_v15_concurrent_recovery_issued_cas_and_sync_failure_single_owner(
    harness: dict, two_environments: dict, monkeypatch: pytest.MonkeyPatch, mode: str,
) -> None:
    """Race A: concurrent Supervisor & CLI recovering via real Supervisor writer yield exactly 1 delivery."""
    import threading

    env = two_environments
    current = _read_status(harness)
    current["tasks"].pop()
    harness["status_path"].write_text(json.dumps(current), encoding="utf-8")

    # Seed an issuing reservation with a pinned SHA and an existing verified durable lease.
    req = _read_status(harness)["tasks"][1][bridge.REQUEST_FIELD]
    fp = bridge.request_fingerprint(TASK_ID, req)
    settings = {
        "secret_reference": harness["config"]["release_lease_issuer"]["secret_reference"],
        "state_uri": _ENVIRONMENTS["staging"]["state_uri"],
        "github_repository": "example/odayplus",
        "dispatch_ref": "release/staging",
    }
    store = env["stores"][settings["state_uri"]]
    lease = build_lease(
        task_id=TASK_ID, release_id=env["manifests"]["staging"]["release_id"],
        candidate_sha=env["commits"]["c_staging"],
        manifest_digest=env["manifests"]["staging"]["manifest_digest"],
        target_environment="staging", private_key=harness["private_key"],
        ttl_seconds=300, issued_at=NOW,
        request_fingerprint=fp, approval_id=req["approval_id"],
        approval_nonce_digest=bridge._safe_digest(req["nonce"]),
        github_repository="example/odayplus",
        dispatch_ref="release/staging",
        dispatch_ref_sha=env["commits"]["e_staging"],
    )
    row = store.record_issued(lease, issued_by=bridge.ISSUER_NAME)
    reservation = bridge._issuance_record(
        state="issuing", task_id=TASK_ID, request=req, fingerprint=fp, settings=settings,
        receipt=bridge._receipt(
            None, errors=[], issued_at=NOW,
            github_repository="example/odayplus", dispatch_ref="release/staging",
            dispatch_ref_sha=env["commits"]["e_staging"],
        ),
        updated_at=NOW,
    )
    bridge._retain_owned_receipts(reservation["receipt"], [row])
    status = _read_status(harness)
    status["tasks"][1][bridge.ISSUANCE_FIELD] = reservation
    status["_status_write_revision"] = "rev-initial"
    harness["status_path"].write_text(json.dumps(status), encoding="utf-8")
    _write_canonical_config(harness["config"])

    barrier = threading.Barrier(2, timeout=10)
    sync_lock = threading.Lock()
    sync_failed_once = {"done": False}
    dispatched: list[dict] = []
    cli_result: list[tuple[dict | None, list[str]]] = []

    orig_commit_result = bridge._commit_result

    def barrier_commit_result(config, st, task, record, **kwargs):
        # Synchronize BEFORE acquiring _task_issuance_lock inside _commit_result.
        if isinstance(record, dict) and record.get("state") == "issued" and record.get("dispatch") == "pending":
            barrier.wait()
        return orig_commit_result(config, st, task, record, **kwargs)

    def sync_hook(config):
        with sync_lock:
            latest = _read_status(harness)
            issuance = latest["tasks"][1].get(bridge.ISSUANCE_FIELD)
            if (
                mode == "winner_sync_failure"
                and isinstance(issuance, dict)
                and issuance.get("state") == "issued"
                and not sync_failed_once["done"]
            ):
                sync_failed_once["done"] = True
                return False  # Snapshot landed; only post-write sync failed!
        return True

    monkeypatch.setattr(bridge, "_commit_result", barrier_commit_result)
    monkeypatch.setattr(supervisor, "sync_status_pipeline", sync_hook)

    def sv_worker() -> None:
        bridge.process_release_lease_issuance(
            harness["config"],
            commit_status=supervisor.commit_canonical_task_transition,
            private_key_loader=lambda _: harness["private_key"],
            public_key_loader=lambda *_: harness["private_key"].public_key(),
            dispatch=lambda **kw: dispatched.append(kw),
            ref_resolver=lambda r, ref, *, repository=None: bridge.resolve_ref_sha(r, ref, repository=repository),
            now=NOW,
        )

    def cli_worker() -> None:
        res = bridge.issue_manual_release_lease(
            harness["config"],
            task_id=TASK_ID,
            target_environment="staging",
            github_repository="example/odayplus",
            dispatch_ref="release/staging",
            dispatch_ref_sha=env["commits"]["e_staging"],
            state_uri=settings["state_uri"],
            commit_status=supervisor.commit_canonical_task_transition,
            private_key_loader=lambda _: harness["private_key"],
            public_key_loader=lambda *_: harness["private_key"].public_key(),
            ref_resolver=lambda r, ref, *, repository=None: bridge.resolve_ref_sha(r, ref, repository=repository),
            state_store_factory=bridge.LeaseStateStore,
            now=NOW,
        )
        cli_result.append(res)

    t1 = threading.Thread(target=sv_worker)
    t2 = threading.Thread(target=cli_worker)
    t1.start()
    t2.start()
    t1.join(timeout=20)
    t2.join(timeout=20)
    assert not t1.is_alive() and not t2.is_alive()

    cli_lease = cli_result[0][0]
    deliveries = len(dispatched) + (1 if cli_lease is not None else 0)
    assert deliveries == 1, f"mode={mode}: dispatched={len(dispatched)} cli_lease={cli_lease is not None} cli_err={cli_result[0][1]}"
    assert len(env["ids"]("staging")) == 1
    if mode == "winner_sync_failure":
        assert sync_failed_once["done"]


@pytest.mark.parametrize("pair", ["supervisor_fresh_cli_recovery", "cli_fresh_supervisor_recovery"])
@pytest.mark.parametrize("winner", ["recovery_blocks_first", "fresh_creates_first"])
def test_v15_concurrent_fresh_vs_recovery_prewrite_exclusion(
    harness: dict, two_environments: dict, monkeypatch: pytest.MonkeyPatch, pair: str, winner: str,
) -> None:
    """Race B: pre-write mutual exclusion via real Supervisor writer and deterministic events."""
    import threading

    env = two_environments
    current = _read_status(harness)
    current["tasks"].pop()
    harness["status_path"].write_text(json.dumps(current), encoding="utf-8")
    _write_canonical_config(harness["config"])

    settings_uri = _ENVIRONMENTS["staging"]["state_uri"]
    store = env["stores"][settings_uri]
    orig_record_issued = store.record_issued
    orig_get = store.get
    orig_list = store.list_keyed_records
    orig_revoke = store.revoke

    checkpoint_ready = threading.Event()
    recovery_empty_seen = threading.Event()
    let_recovery_block = threading.Event()
    let_fresh_create = threading.Event()
    fresh_created = threading.Event()
    dispatched: list[dict] = []
    cli_fresh_res: list[tuple[dict | None, list[str]]] = []
    cli_rec_res: list[tuple[dict | None, list[str]]] = []
    revoked_calls: list[str] = []

    monkeypatch.setattr(supervisor, "sync_status_pipeline", lambda *a, **kw: True)
    monkeypatch.setattr(store, "revoke", lambda *a, **kw: (revoked_calls.append("revoke"), orig_revoke(*a, **kw))[1])

    fresh_tid: list[int] = []
    recovery_tid: list[int] = []

    def gated_record_issued(lease, *, issued_by="supervisor", before_write=None, write_guard=None):
        def wrapped_before_write(row):
            ok = before_write(row) if before_write is not None else True
            if ok:
                checkpoint_ready.set()
                assert recovery_empty_seen.wait(timeout=10)
                if winner == "recovery_blocks_first":
                    let_recovery_block.set()
                    assert let_fresh_create.wait(timeout=10)
                else:
                    let_fresh_create.set()
            return ok

        result = orig_record_issued(
            lease, issued_by=issued_by, before_write=wrapped_before_write, write_guard=write_guard,
        )
        fresh_created.set()
        return result

    def gated_list_keyed_records():
        rows = orig_list()
        if threading.get_ident() == (recovery_tid[0] if recovery_tid else -1):
            recovery_empty_seen.set()
            if winner == "recovery_blocks_first":
                assert let_recovery_block.wait(timeout=10)
            else:
                assert let_fresh_create.wait(timeout=10)
                assert fresh_created.wait(timeout=10)
        return rows

    monkeypatch.setattr(store, "record_issued", gated_record_issued)
    monkeypatch.setattr(store, "list_keyed_records", gated_list_keyed_records)
    monkeypatch.setattr(store, "get", orig_get)

    def run_sv(is_fresh: bool) -> None:
        if is_fresh:
            fresh_tid.append(threading.get_ident())
        else:
            recovery_tid.append(threading.get_ident())
            assert checkpoint_ready.wait(timeout=10)
        bridge.process_release_lease_issuance(
            harness["config"],
            commit_status=supervisor.commit_canonical_task_transition,
            private_key_loader=lambda _: harness["private_key"],
            public_key_loader=lambda *_: harness["private_key"].public_key(),
            dispatch=lambda **kw: dispatched.append(kw),
            ref_resolver=lambda r, ref, *, repository=None: bridge.resolve_ref_sha(r, ref, repository=repository),
            now=NOW,
        )
        if not is_fresh and winner == "recovery_blocks_first":
            let_fresh_create.set()

    def run_cli(is_fresh: bool) -> None:
        if is_fresh:
            fresh_tid.append(threading.get_ident())
        else:
            recovery_tid.append(threading.get_ident())
            assert checkpoint_ready.wait(timeout=10)
        res = bridge.issue_manual_release_lease(
            harness["config"],
            task_id=TASK_ID,
            target_environment="staging",
            github_repository="example/odayplus",
            dispatch_ref="release/staging",
            dispatch_ref_sha=env["commits"]["e_staging"],
            state_uri=settings_uri,
            commit_status=supervisor.commit_canonical_task_transition,
            private_key_loader=lambda _: harness["private_key"],
            public_key_loader=lambda *_: harness["private_key"].public_key(),
            ref_resolver=lambda r, ref, *, repository=None: bridge.resolve_ref_sha(r, ref, repository=repository),
            state_store_factory=bridge.LeaseStateStore,
            now=NOW,
        )
        (cli_fresh_res if is_fresh else cli_rec_res).append(res)
        if not is_fresh and winner == "recovery_blocks_first":
            let_fresh_create.set()

    sv_fresh = pair == "supervisor_fresh_cli_recovery"
    t_fresh = threading.Thread(target=run_sv if sv_fresh else run_cli, args=(True,))
    t_rec = threading.Thread(target=run_cli if sv_fresh else run_sv, args=(False,))
    t_fresh.start()
    t_rec.start()
    t_fresh.join(timeout=20)
    t_rec.join(timeout=20)
    assert not t_fresh.is_alive() and not t_rec.is_alive()

    cli_fresh_lease = cli_fresh_res[0][0] if cli_fresh_res else None
    cli_rec_lease = cli_rec_res[0][0] if cli_rec_res else None
    deliveries = len(dispatched) + (1 if cli_fresh_lease is not None else 0) + (1 if cli_rec_lease is not None else 0)
    assert revoked_calls == [], "must use pre-write mutual exclusion, not post-hoc revocation"
    if winner == "recovery_blocks_first":
        assert env["ids"]("staging") == []
        assert deliveries == 0
        assert env["record"]("staging")["state"] == "blocked"
    else:
        assert len(env["ids"]("staging")) == 1
        assert deliveries == 1
        assert env["record"]("staging")["state"] in ("issued", "dispatched")


@pytest.mark.parametrize("damage", ["missing_state_uri", "null_state_uri", "missing_target_env", "null_target_env"])
@pytest.mark.parametrize("order", [("a", "b"), ("b", "a")])
def test_v15_missing_or_null_store_attribution_never_settled_by_copy(
    harness: dict, two_environments: dict, tmp_path: Path, damage: str, order: tuple[str, str],
) -> None:
    """Missing/null state_uri or target_environment cannot be attributed to active store or settled by a copy."""
    env = two_environments
    current = _read_status(harness)
    current["tasks"].pop()
    harness["status_path"].write_text(json.dumps(current), encoding="utf-8")

    uris = {"a": "gs://unit-test-retired-a/leases", "b": "gs://unit-test-retired-b/leases"}
    for key, uri in uris.items():
        d = tmp_path / f"v15-ret-{key}"
        d.mkdir(exist_ok=True)
        env["stores"][uri] = LeaseStateStore(d, require_existing=True)

    old_req = dict(
        env["requests"]["staging"], approval_id="approval-old", nonce="nonce-old",
        approved_at=(NOW - timedelta(minutes=10)).isoformat(),
        expires_at=(NOW - timedelta(minutes=5)).isoformat(),
    )
    old_fp = bridge.request_fingerprint(TASK_ID, old_req)
    old_lease = build_lease(
        task_id=TASK_ID, release_id=env["manifests"]["staging"]["release_id"],
        candidate_sha=env["commits"]["c_staging"],
        manifest_digest=env["manifests"]["staging"]["manifest_digest"],
        target_environment="staging", private_key=harness["private_key"],
        ttl_seconds=300, issued_at=NOW - timedelta(minutes=10),
        request_fingerprint=old_fp, approval_id="approval-old",
        approval_nonce_digest=bridge._safe_digest("nonce-old"),
        github_repository="example/odayplus",
        dispatch_ref="release/staging",
        dispatch_ref_sha=env["commits"]["e_staging"],
    )
    harness["store_clock"][0] = NOW - timedelta(minutes=9)
    # Place revoked copy in active store AND retired store A, leaving store B empty.
    for target_uri in (_ENVIRONMENTS["staging"]["state_uri"], uris["a"]):
        env["stores"][target_uri].record_issued(old_lease, issued_by=bridge.ISSUER_NAME)
        env["stores"][target_uri].revoke(old_lease, reason="copy")
    harness["store_clock"][0] = NOW

    history_entry = bridge._issuance_record(
        state="blocked", task_id=TASK_ID, request=old_req, fingerprint=old_fp,
        settings={
            "secret_reference": harness["config"]["release_lease_issuer"]["secret_reference"],
            "state_uri": uris["b"],
            "github_repository": "example/odayplus",
            "dispatch_ref": "release/staging",
        },
        receipt=bridge._receipt(
            old_lease,
            errors=["old refusal"],
            issued_at=NOW - timedelta(minutes=9),
            github_repository="example/odayplus",
            dispatch_ref="release/staging",
            dispatch_ref_sha=env["commits"]["e_staging"],
        ),
        updated_at=NOW - timedelta(minutes=9),
    )
    if damage == "missing_state_uri":
        history_entry.pop("state_uri", None)
    elif damage == "null_state_uri":
        history_entry["state_uri"] = None
    elif damage == "missing_target_env":
        history_entry.pop("target_environment", None)
    elif damage == "null_target_env":
        history_entry["target_environment"] = None

    status = _read_status(harness)
    status["tasks"][1][bridge.ISSUANCE_HISTORY_FIELD] = [history_entry]
    status["tasks"][1][bridge.REQUEST_FIELD] = dict(
        env["requests"]["staging"], approval_id="approval-new", nonce="nonce-new",
        approved_at=NOW.isoformat(), expires_at=(NOW + timedelta(minutes=5)).isoformat(),
    )
    harness["status_path"].write_text(json.dumps(status), encoding="utf-8")
    env["issuer"]["retired_state_uris"] = {"staging": [uris[order[0]], uris[order[1]]]}

    assert env["run"](now=NOW)
    record = env["record"]("staging")
    assert record["state"] == "blocked"
    assert bridge._HISTORICAL_RECORD_CORRUPTED in record["receipt"]["errors"]
    assert env["dispatched"] == []
    assert env["ids"]("staging") == [old_lease["lease_id"]]


def test_v15_unreserved_refusal_without_store_still_allows_new_valid_approval(
    harness: dict, two_environments: dict,
) -> None:
    """Preserved exception: a genuine unreserved refusal (state_uri=None) does not block a new valid approval."""
    env = two_environments
    current = _read_status(harness)
    current["tasks"].pop()
    harness["status_path"].write_text(json.dumps(current), encoding="utf-8")

    old_req = dict(
        env["requests"]["staging"], approval_id="approval-unres", nonce="nonce-unres",
        approved_at=(NOW - timedelta(minutes=10)).isoformat(),
        expires_at=(NOW - timedelta(minutes=5)).isoformat(),
    )
    unreserved = bridge._issuance_record(
        state="blocked", task_id=TASK_ID, request=old_req,
        fingerprint=bridge.request_fingerprint(TASK_ID, old_req),
        settings={
            "secret_reference": harness["config"]["release_lease_issuer"]["secret_reference"],
            "state_uri": None,
            "github_repository": "example/odayplus",
            "dispatch_ref": None,
        },
        receipt=bridge._receipt(
            None, errors=[bridge._ENVIRONMENT_NOT_MAPPED],
            issued_at=NOW - timedelta(minutes=9),
            github_repository="example/odayplus",
        ),
        updated_at=NOW - timedelta(minutes=9),
    )
    unreserved["receipt"]["reservation_not_attempted"] = True
    status = _read_status(harness)
    status["tasks"][1][bridge.ISSUANCE_HISTORY_FIELD] = [unreserved]
    harness["status_path"].write_text(json.dumps(status), encoding="utf-8")

    assert env["run"](now=NOW)
    assert len(env["dispatched"]) == 1
    assert env["record"]("staging")["state"] == "dispatched"


def test_v15_git_replace_refused_and_source_mismatch_stops_reads(
    harness: dict, two_environments: dict, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Local git replace cannot forge a go commit or hide non-evidence drift; source mismatch stops reads."""
    env = two_environments
    current = _read_status(harness)
    current["tasks"].pop()
    harness["status_path"].write_text(json.dumps(current), encoding="utf-8")
    run_git = env["git"]

    # 1. Replace drift commit parent with candidate so naive git ancestry hides src/app.py change.
    drift_sha = env["commits"]["e_staging_drift"]
    cand_sha = env["commits"]["c_staging"]
    run_git("replace", "--graft", drift_sha, cand_sha)
    try:
        env["push_ref"]("release/staging", drift_sha)
        cli_lease, cli_errors = _cli_manual_issue(harness, env, monkeypatch, dispatch_ref_sha=drift_sha)
        assert cli_lease is None and cli_errors
        assert env["run"]() and env["dispatched"] == [] and env["ids"]("staging") == []
    finally:
        run_git("replace", "-d", drift_sha)

    # 2. Source mismatch stops before _ensure_commit_present / _read_release_inputs (fresh approval).
    _edit_task(harness, TASK_ID, bridge.REQUEST_FIELD, approval_id="approval-src-check", nonce="nonce-src-check")
    monkeypatch.setattr(
        bridge, "_ensure_commit_present",
        lambda *a, **kw: pytest.fail("must not fetch after source refusal"),
    )
    monkeypatch.setattr(
        bridge, "_read_release_inputs",
        lambda *a, **kw: pytest.fail("must not read commit evidence after source refusal"),
    )
    env["push_ref"]("release/staging", env["commits"]["e_staging"])
    cli_lease, cli_errors = _cli_manual_issue(harness, env, monkeypatch, dispatch_ref_sha="f" * 40)
    assert cli_lease is None and any("not the commit example/odayplus holds" in e for e in cli_errors)
    assert env["ids"]("staging") == [] and env["dispatched"] == []


def test_v15_cutover_freeze_drain_disable_recheck(
    harness: dict, two_environments: dict, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Disabling early blocks in-flight issuing recovery; draining under original config succeeds cleanly."""
    env = two_environments
    current = _read_status(harness)
    current["tasks"].pop()
    harness["status_path"].write_text(json.dumps(current), encoding="utf-8")

    req = _read_status(harness)["tasks"][1][bridge.REQUEST_FIELD]
    fp = bridge.request_fingerprint(TASK_ID, req)
    settings = {
        "secret_reference": harness["config"]["release_lease_issuer"]["secret_reference"],
        "state_uri": _ENVIRONMENTS["staging"]["state_uri"],
        "github_repository": "example/odayplus",
        "dispatch_ref": "release/staging",
    }
    store = env["stores"][settings["state_uri"]]
    lease = build_lease(
        task_id=TASK_ID, release_id=env["manifests"]["staging"]["release_id"],
        candidate_sha=env["commits"]["c_staging"],
        manifest_digest=env["manifests"]["staging"]["manifest_digest"],
        target_environment="staging", private_key=harness["private_key"],
        ttl_seconds=300, issued_at=NOW,
        request_fingerprint=fp, approval_id=req["approval_id"],
        approval_nonce_digest=bridge._safe_digest(req["nonce"]),
        github_repository="example/odayplus",
        dispatch_ref="release/staging",
        dispatch_ref_sha=env["commits"]["e_staging"],
    )
    row = store.record_issued(lease, issued_by=bridge.ISSUER_NAME)
    reservation = bridge._issuance_record(
        state="issuing", task_id=TASK_ID, request=req, fingerprint=fp, settings=settings,
        receipt=bridge._receipt(
            None, errors=[], issued_at=NOW,
            github_repository="example/odayplus", dispatch_ref="release/staging",
            dispatch_ref_sha=env["commits"]["e_staging"],
        ),
        updated_at=NOW,
    )
    bridge._retain_owned_receipts(reservation["receipt"], [row])
    status = _read_status(harness)
    status["tasks"][1][bridge.ISSUANCE_FIELD] = reservation
    harness["status_path"].write_text(json.dumps(status), encoding="utf-8")

    # Premature enabled=false strands the issuing reservation in BOTH Supervisor and CLI.
    env["issuer"]["enabled"] = False
    assert not env["run"]()
    assert env["record"]("staging")["state"] == "issuing"
    cli_lease, cli_errors = _cli_manual_issue(harness, env, monkeypatch)
    assert cli_lease is None and cli_errors
    assert env["record"]("staging")["state"] == "issuing"

    # Drain under original enabled=true config -> reservation settles cleanly.
    env["issuer"]["enabled"] = True
    assert env["run"]()
    assert env["record"]("staging")["state"] == "dispatched"
    assert len(env["dispatched"]) == 1

    # Now disable and recheck: zero issuing reservations remain.
    env["issuer"]["enabled"] = False
    assert not env["run"]()
    assert all(
        t.get(bridge.ISSUANCE_FIELD, {}).get("state") != "issuing"
        for t in _read_status(harness)["tasks"]
    )


# --------------------------------------------------------------------------
# Ruling v20 regressions: incomplete-lookup Race B preservation, lock-wait
# re-validation, unversioned legacy board CAS, config drift & key parity.
# --------------------------------------------------------------------------


@pytest.mark.parametrize("pair", ["supervisor_fresh_cli_recovery", "cli_fresh_supervisor_recovery"])
@pytest.mark.parametrize("fault_kind", ["list", "get"])
@pytest.mark.parametrize("timing", ["before_create", "after_create"])
def test_v20_race_b_incomplete_lookup_preserves_issuing_and_delivers_once(
    harness: dict, two_environments: dict, monkeypatch: pytest.MonkeyPatch,
    pair: str, fault_kind: str, timing: str,
) -> None:
    """Item 1: transient list/get failures on checkpointed issuing keep it issuing until settled."""
    import threading

    env = two_environments
    current = _read_status(harness)
    current["tasks"].pop()
    harness["status_path"].write_text(json.dumps(current), encoding="utf-8")
    _write_canonical_config(harness["config"])

    settings_uri = _ENVIRONMENTS["staging"]["state_uri"]
    store = env["stores"][settings_uri]
    orig_record_issued = store.record_issued
    orig_list = store.list_keyed_records
    orig_get = store.get

    checkpoint_ready = threading.Event()
    recovery_faulted = threading.Event()
    fresh_created = threading.Event()
    let_recovery_finish = threading.Event()
    fault_active = {"on": True}
    fresh_tid: list[int] = []
    recovery_tid: list[int] = []
    dispatched: list[dict] = []
    cli_results: list[tuple[dict | None, list[str]]] = []

    monkeypatch.setattr(supervisor, "sync_status_pipeline", lambda *a, **kw: True)

    def gated_record_issued(lease, *, issued_by="supervisor", before_write=None, write_guard=None):
        def wrapped_before_write(row):
            ok = before_write(row) if before_write is not None else True
            if ok:
                checkpoint_ready.set()
                if timing == "before_create":
                    assert recovery_faulted.wait(timeout=10)
            return ok

        result = orig_record_issued(
            lease, issued_by=issued_by, before_write=wrapped_before_write, write_guard=write_guard,
        )
        fresh_created.set()
        if timing == "after_create":
            assert recovery_faulted.wait(timeout=10)
        return result

    def gated_list():
        if fault_active["on"] and fault_kind == "list" and threading.get_ident() == (recovery_tid[0] if recovery_tid else -1):
            if timing == "after_create":
                assert fresh_created.wait(timeout=10)
            recovery_faulted.set()
            assert let_recovery_finish.wait(timeout=10)
            raise LeaseStateError("transient-list-failure")
        return orig_list()

    def gated_get(lease_id):
        if fault_active["on"] and fault_kind == "get" and threading.get_ident() == (recovery_tid[0] if recovery_tid else -1):
            if timing == "after_create":
                assert fresh_created.wait(timeout=10)
            recovery_faulted.set()
            assert let_recovery_finish.wait(timeout=10)
            raise LeaseStateError("transient-get-failure")
        return orig_get(lease_id)

    monkeypatch.setattr(store, "record_issued", gated_record_issued)
    monkeypatch.setattr(store, "list_keyed_records", gated_list)
    monkeypatch.setattr(store, "get", gated_get)

    def run_sv(is_fresh: bool) -> None:
        if is_fresh:
            fresh_tid.append(threading.get_ident())
        else:
            recovery_tid.append(threading.get_ident())
            assert checkpoint_ready.wait(timeout=10)
            if timing == "after_create":
                assert fresh_created.wait(timeout=10)
        bridge.process_release_lease_issuance(
            harness["config"],
            commit_status=supervisor.commit_canonical_task_transition,
            private_key_loader=lambda _: harness["private_key"],
            public_key_loader=lambda *_: harness["private_key"].public_key(),
            dispatch=lambda **kw: dispatched.append(kw),
            ref_resolver=lambda r, ref, *, repository=None: bridge.resolve_ref_sha(r, ref, repository=repository),
            now=NOW,
        )

    def run_cli(is_fresh: bool) -> None:
        if is_fresh:
            fresh_tid.append(threading.get_ident())
        else:
            recovery_tid.append(threading.get_ident())
            assert checkpoint_ready.wait(timeout=10)
            if timing == "after_create":
                assert fresh_created.wait(timeout=10)
        res = bridge.issue_manual_release_lease(
            harness["config"],
            task_id=TASK_ID,
            target_environment="staging",
            github_repository="example/odayplus",
            dispatch_ref="release/staging",
            dispatch_ref_sha=env["commits"]["e_staging"],
            state_uri=settings_uri,
            commit_status=supervisor.commit_canonical_task_transition,
            private_key_loader=lambda _: harness["private_key"],
            public_key_loader=lambda *_: harness["private_key"].public_key(),
            ref_resolver=lambda r, ref, *, repository=None: bridge.resolve_ref_sha(r, ref, repository=repository),
            state_store_factory=bridge.LeaseStateStore,
            now=NOW,
        )
        cli_results.append(res)

    sv_fresh = pair == "supervisor_fresh_cli_recovery"
    t_fresh = threading.Thread(target=run_sv if sv_fresh else run_cli, args=(True,))
    t_rec = threading.Thread(target=run_cli if sv_fresh else run_sv, args=(False,))
    t_fresh.start()
    t_rec.start()
    assert recovery_faulted.wait(timeout=10)
    let_recovery_finish.set()
    t_fresh.join(timeout=20)
    t_rec.join(timeout=20)
    assert not t_fresh.is_alive() and not t_rec.is_alive()

    # After the transient read fault clears, ensure the board never transitioned to blocked.
    state_after_race = env["record"]("staging")["state"]
    assert state_after_race in ("issuing", "issued", "dispatched"), state_after_race
    assert len(env["ids"]("staging")) == 1

    fault_active["on"] = False
    cli_deliveries = sum(1 for lease, _ in cli_results if lease is not None)
    deliveries = len(dispatched) + cli_deliveries
    if deliveries == 0:
        assert env["run"](commit=supervisor.commit_canonical_task_transition)
        deliveries = len(dispatched) + len(env["dispatched"])
    assert deliveries == 1
    assert len(env["ids"]("staging")) == 1
    assert env["record"]("staging")["state"] in ("issued", "dispatched")


@pytest.mark.parametrize("entry", ["supervisor", "cli"])
@pytest.mark.parametrize(
    "mutation",
    [
        "approval_expired",
        "lease_expired",
        "task_paused",
        "task_blocker_field",
        "board_open_blocker",
        "request_withdrawn",
    ],
)
def test_v20_issuance_write_guard_revalidates_after_lock_wait(
    harness: dict, two_environments: dict, monkeypatch: pytest.MonkeyPatch,
    entry: str, mutation: str,
) -> None:
    """Item 2: authorization/clock changes occurring while waiting on _task_issuance_lock yield zero leases."""
    import threading

    env = two_environments
    current = _read_status(harness)
    current["tasks"].pop()
    harness["status_path"].write_text(json.dumps(current), encoding="utf-8")
    _write_canonical_config(harness["config"])
    monkeypatch.setattr(supervisor, "sync_status_pipeline", lambda *a, **kw: True)

    clock_val = [NOW]
    if mutation == "lease_expired":
        # Keep the approval window valid well past the 300s lease TTL so the
        # guard specifically catches lease expiry rather than approval expiry.
        cur = _read_status(harness)
        cur["tasks"][1][bridge.REQUEST_FIELD]["expires_at"] = (NOW + timedelta(minutes=30)).isoformat()
        harness["status_path"].write_text(json.dumps(cur), encoding="utf-8")

    settings_uri = _ENVIRONMENTS["staging"]["state_uri"]
    store = env["stores"][settings_uri]
    orig_record_issued = store.record_issued
    holder_acquired = threading.Event()
    writer_ready = threading.Event()
    release_holder = threading.Event()
    holder_holder: list[threading.Thread] = []
    orig_guard = bridge._issuance_write_guard

    def lock_holder() -> None:
        with bridge._task_issuance_lock(harness["config"]):
            holder_acquired.set()
            assert writer_ready.wait(timeout=10)
            # Mutate state/clock while holding the outer issuance lock (simulating another env's write).
            if mutation == "approval_expired":
                clock_val[0] = NOW + timedelta(minutes=6)
            elif mutation == "lease_expired":
                clock_val[0] = NOW + timedelta(seconds=301)
            elif mutation == "task_paused":
                cur = _read_status(harness)
                cur["tasks"][1]["status"] = "paused"
                harness["status_path"].write_text(json.dumps(cur), encoding="utf-8")
            elif mutation == "task_blocker_field":
                cur = _read_status(harness)
                cur["tasks"][1]["blocker"] = "ops-hold"
                harness["status_path"].write_text(json.dumps(cur), encoding="utf-8")
            elif mutation == "board_open_blocker":
                cur = _read_status(harness)
                cur.setdefault("blockers", []).append({"task_id": TASK_ID, "status": "open"})
                harness["status_path"].write_text(json.dumps(cur), encoding="utf-8")
            elif mutation == "request_withdrawn":
                cur = _read_status(harness)
                cur["tasks"][1][bridge.REQUEST_FIELD]["status"] = "withdrawn"
                harness["status_path"].write_text(json.dumps(cur), encoding="utf-8")
            release_holder.set()

    def gated_record_issued(lease, *, issued_by="supervisor", before_write=None, write_guard=None):
        def wrapped_before_write(row):
            ok = before_write(row) if before_write is not None else True
            if ok:
                t = threading.Thread(target=lock_holder)
                holder_holder.append(t)
                t.start()
                assert holder_acquired.wait(timeout=10)
            return ok

        return orig_record_issued(
            lease, issued_by=issued_by, before_write=wrapped_before_write, write_guard=write_guard,
        )

    def signaling_guard(config, **kwargs):
        writer_ready.set()
        return orig_guard(config, **kwargs)

    monkeypatch.setattr(store, "record_issued", gated_record_issued)
    monkeypatch.setattr(bridge, "_issuance_write_guard", signaling_guard)

    dispatched: list[dict] = []
    cli_out: list[tuple[dict | None, list[str]]] = []

    if entry == "supervisor":
        bridge.process_release_lease_issuance(
            harness["config"],
            commit_status=supervisor.commit_canonical_task_transition,
            private_key_loader=lambda _: harness["private_key"],
            public_key_loader=lambda *_: harness["private_key"].public_key(),
            dispatch=lambda **kw: dispatched.append(kw),
            ref_resolver=lambda r, ref, *, repository=None: bridge.resolve_ref_sha(r, ref, repository=repository),
            clock=lambda: clock_val[0],
        )
    else:
        res = bridge.issue_manual_release_lease(
            harness["config"],
            task_id=TASK_ID,
            target_environment="staging",
            github_repository="example/odayplus",
            dispatch_ref="release/staging",
            dispatch_ref_sha=env["commits"]["e_staging"],
            state_uri=settings_uri,
            commit_status=supervisor.commit_canonical_task_transition,
            private_key_loader=lambda _: harness["private_key"],
            public_key_loader=lambda *_: harness["private_key"].public_key(),
            ref_resolver=lambda r, ref, *, repository=None: bridge.resolve_ref_sha(r, ref, repository=repository),
            state_store_factory=bridge.LeaseStateStore,
            clock=lambda: clock_val[0],
        )
        cli_out.append(res)

    assert holder_holder and release_holder.wait(timeout=10)
    holder_holder[0].join(timeout=10)
    assert not holder_holder[0].is_alive()

    assert env["ids"]("staging") == []
    assert dispatched == []
    assert not cli_out or cli_out[0][0] is None
    record = env["record"]("staging")
    assert record["state"] == "blocked"
    assert record["receipt"].get("issuance_not_attempted") is True


@pytest.mark.parametrize("order", ["supervisor_first", "cli_first", "single_writer_init"])
def test_v20_unversioned_legacy_board_rejects_stale_snapshot_with_real_writer(
    harness: dict, two_environments: dict, monkeypatch: pytest.MonkeyPatch, order: str,
) -> None:
    """Item 3: legacy board missing _status_write_revision rejects stale overwrite via real writer."""
    env = two_environments
    current = _read_status(harness)
    current["tasks"].pop()
    current.pop("_status_write_revision", None)
    harness["status_path"].write_text(json.dumps(current), encoding="utf-8")
    _write_canonical_config(harness["config"])
    monkeypatch.setattr(supervisor, "sync_status_pipeline", lambda *a, **kw: True)

    if order == "single_writer_init":
        assert env["run"](commit=supervisor.commit_canonical_task_transition)
        assert env["record"]("staging")["state"] == "dispatched"
        assert _read_status(harness).get("_status_write_revision")
        assert len(env["ids"]("staging")) == 1
        assert len(env["dispatched"]) == 1
        return

    stale_snapshot = _read_status(harness)
    assert "_status_write_revision" not in stale_snapshot

    if order == "supervisor_first":
        assert env["run"](commit=supervisor.commit_canonical_task_transition)
        winner = _read_status(harness)
        assert winner["tasks"][1][bridge.ISSUANCE_FIELD]["state"] == "dispatched"
        deliveries = len(env["dispatched"])
    else:
        cli_lease, cli_errors = bridge.issue_manual_release_lease(
            harness["config"],
            task_id=TASK_ID,
            target_environment="staging",
            github_repository="example/odayplus",
            dispatch_ref="release/staging",
            dispatch_ref_sha=env["commits"]["e_staging"],
            state_uri=_ENVIRONMENTS["staging"]["state_uri"],
            commit_status=supervisor.commit_canonical_task_transition,
            private_key_loader=lambda _: harness["private_key"],
            public_key_loader=lambda *_: harness["private_key"].public_key(),
            ref_resolver=lambda r, ref, *, repository=None: bridge.resolve_ref_sha(r, ref, repository=repository),
            state_store_factory=bridge.LeaseStateStore,
            now=NOW,
        )
        assert cli_lease is not None and cli_errors == []
        winner = _read_status(harness)
        assert winner["tasks"][1][bridge.ISSUANCE_FIELD]["state"] == "issued"
        deliveries = 1

    stale_req = stale_snapshot["tasks"][1][bridge.REQUEST_FIELD]
    stale_fp = bridge.request_fingerprint(TASK_ID, stale_req)
    stale_record = bridge._issuance_record(
        state="issuing", task_id=TASK_ID, request=stale_req, fingerprint=stale_fp,
        settings={
            "secret_reference": harness["config"]["release_lease_issuer"]["secret_reference"],
            "state_uri": _ENVIRONMENTS["staging"]["state_uri"],
            "github_repository": "example/odayplus",
            "dispatch_ref": "release/staging",
        },
        receipt=bridge._receipt(
            None, errors=[], issued_at=NOW,
            github_repository="example/odayplus", dispatch_ref="release/staging",
        ),
        updated_at=NOW,
    )
    assert not bridge._commit_result(
        harness["config"], stale_snapshot, stale_snapshot["tasks"][1], stale_record,
        commit_status=supervisor.commit_canonical_task_transition,
    )
    assert _read_status(harness)["tasks"][1][bridge.ISSUANCE_FIELD] == winner["tasks"][1][bridge.ISSUANCE_FIELD]
    assert deliveries == 1
    assert len(env["ids"]("staging")) == 1


@pytest.mark.parametrize("entry", ["supervisor", "cli"])
@pytest.mark.parametrize(
    "case",
    [
        "config_json_drift",
        "local_overlay_drift",
        "missing_config",
        "corrupt_config",
        "missing_public_key",
        "mismatched_public_key",
    ],
)
def test_v20_config_drift_overlay_and_missing_verification_key_yield_zero_leases(
    harness: dict, two_environments: dict, monkeypatch: pytest.MonkeyPatch,
    entry: str, case: str,
) -> None:
    """Item 4: both entries enforce identical canonical config+overlay parity and independent public key."""
    env = two_environments
    current = _read_status(harness)
    current["tasks"].pop()
    harness["status_path"].write_text(json.dumps(current), encoding="utf-8")
    cfg_path = _write_canonical_config(harness["config"])
    overlay_path = cfg_path.with_name("config.local.json")
    monkeypatch.setattr(supervisor, "sync_status_pipeline", lambda *a, **kw: True)
    monkeypatch.delenv("ODP_RELEASE_LEASE_PUBLIC_KEY", raising=False)

    def _default_pub_loader(*_):
        return harness["private_key"].public_key()

    public_key_loader = _default_pub_loader
    if case == "config_json_drift":
        drifted = copy.deepcopy(harness["config"])
        drifted["release_lease_issuer"]["environments"]["staging"]["dispatch_ref"] = "release/drifted"
        cfg_path.write_text(json.dumps(drifted), encoding="utf-8")
    elif case == "local_overlay_drift":
        overlay_path.write_text(
            json.dumps({"release_lease_issuer": {"ttl_seconds": 120}}),
            encoding="utf-8",
        )
    elif case == "missing_config":
        cfg_path.unlink()
    elif case == "corrupt_config":
        cfg_path.write_text("{broken json", encoding="utf-8")
    elif case == "missing_public_key":
        public_key_loader = None
    elif case == "mismatched_public_key":
        _, other_pub_pem = generate_keypair()
        from cryptography.hazmat.primitives.serialization import load_pem_public_key
        other_pub = load_pem_public_key(other_pub_pem)

        def _other_pub_loader(*_):
            return other_pub

        public_key_loader = _other_pub_loader

    dispatched: list[dict] = []
    if entry == "supervisor":
        bridge.process_release_lease_issuance(
            harness["config"],
            commit_status=supervisor.commit_canonical_task_transition,
            private_key_loader=lambda _: harness["private_key"],
            public_key_loader=public_key_loader,
            dispatch=lambda **kw: dispatched.append(kw),
            ref_resolver=lambda r, ref, *, repository=None: bridge.resolve_ref_sha(r, ref, repository=repository),
            now=NOW,
        )
        assert dispatched == []
    else:
        lease, errors = bridge.issue_manual_release_lease(
            harness["config"],
            task_id=TASK_ID,
            target_environment="staging",
            github_repository="example/odayplus",
            dispatch_ref="release/staging",
            dispatch_ref_sha=env["commits"]["e_staging"],
            state_uri=_ENVIRONMENTS["staging"]["state_uri"],
            commit_status=supervisor.commit_canonical_task_transition,
            private_key_loader=lambda _: harness["private_key"],
            public_key_loader=public_key_loader,
            ref_resolver=lambda r, ref, *, repository=None: bridge.resolve_ref_sha(r, ref, repository=repository),
            state_store_factory=bridge.LeaseStateStore,
            now=NOW,
        )
        assert lease is None and errors

    assert env["ids"]("staging") == []
    assert env["ids"]("production") == []


@pytest.mark.parametrize("entry", ["supervisor", "cli"])
def test_v20_mid_cycle_overlay_drift_refused_and_matching_overlay_succeeds(
    harness: dict, two_environments: dict, monkeypatch: pytest.MonkeyPatch, entry: str,
) -> None:
    """Item 4: overlay drift introduced mid-cycle during lock wait refuses with zero durable leases."""
    import threading

    env = two_environments
    current = _read_status(harness)
    current["tasks"].pop()
    harness["status_path"].write_text(json.dumps(current), encoding="utf-8")
    cfg_path = _write_canonical_config(harness["config"])
    overlay_path = cfg_path.with_name("config.local.json")
    monkeypatch.setattr(supervisor, "sync_status_pipeline", lambda *a, **kw: True)

    settings_uri = _ENVIRONMENTS["staging"]["state_uri"]
    store = env["stores"][settings_uri]
    orig_record_issued = store.record_issued
    holder_acquired = threading.Event()
    writer_ready = threading.Event()
    release_holder = threading.Event()
    holder_holder: list[threading.Thread] = []
    orig_guard = bridge._issuance_write_guard

    def lock_holder() -> None:
        with bridge._task_issuance_lock(harness["config"]):
            holder_acquired.set()
            assert writer_ready.wait(timeout=10)
            overlay_path.write_text(
                json.dumps({"release_lease_issuer": {"ttl_seconds": 120}}),
                encoding="utf-8",
            )
            release_holder.set()

    def gated_record_issued(lease, *, issued_by="supervisor", before_write=None, write_guard=None):
        def wrapped_before_write(row):
            ok = before_write(row) if before_write is not None else True
            if ok:
                t = threading.Thread(target=lock_holder)
                holder_holder.append(t)
                t.start()
                assert holder_acquired.wait(timeout=10)
            return ok

        return orig_record_issued(
            lease, issued_by=issued_by, before_write=wrapped_before_write, write_guard=write_guard,
        )

    def signaling_guard(config, **kwargs):
        writer_ready.set()
        return orig_guard(config, **kwargs)

    monkeypatch.setattr(store, "record_issued", gated_record_issued)
    monkeypatch.setattr(bridge, "_issuance_write_guard", signaling_guard)

    dispatched: list[dict] = []
    cli_out: list[tuple[dict | None, list[str]]] = []

    if entry == "supervisor":
        bridge.process_release_lease_issuance(
            harness["config"],
            commit_status=supervisor.commit_canonical_task_transition,
            private_key_loader=lambda _: harness["private_key"],
            public_key_loader=lambda *_: harness["private_key"].public_key(),
            dispatch=lambda **kw: dispatched.append(kw),
            ref_resolver=lambda r, ref, *, repository=None: bridge.resolve_ref_sha(r, ref, repository=repository),
            now=NOW,
        )
    else:
        res = bridge.issue_manual_release_lease(
            harness["config"],
            task_id=TASK_ID,
            target_environment="staging",
            github_repository="example/odayplus",
            dispatch_ref="release/staging",
            dispatch_ref_sha=env["commits"]["e_staging"],
            state_uri=settings_uri,
            commit_status=supervisor.commit_canonical_task_transition,
            private_key_loader=lambda _: harness["private_key"],
            public_key_loader=lambda *_: harness["private_key"].public_key(),
            ref_resolver=lambda r, ref, *, repository=None: bridge.resolve_ref_sha(r, ref, repository=repository),
            state_store_factory=bridge.LeaseStateStore,
            now=NOW,
        )
        cli_out.append(res)

    assert holder_holder and release_holder.wait(timeout=10)
    holder_holder[0].join(timeout=10)
    assert not holder_holder[0].is_alive()

    assert env["ids"]("staging") == []
    assert dispatched == []
    assert not cli_out or cli_out[0][0] is None
    assert env["record"]("staging")["state"] == "blocked"
    assert bridge._ISSUER_CONFIG_DRIFT in env["record"]("staging")["receipt"]["errors"]

    # When loaded config matches canonical config.json + config.local.json overlay, a fresh approval succeeds.
    monkeypatch.setattr(store, "record_issued", orig_record_issued)
    monkeypatch.setattr(bridge, "_issuance_write_guard", orig_guard)
    loaded = bridge.load_trusted_issuer_config()
    fresh_status = _read_status(harness)
    fresh_status["tasks"][1][bridge.REQUEST_FIELD]["approval_id"] = "approval-overlay-ok"
    fresh_status["tasks"][1][bridge.REQUEST_FIELD]["nonce"] = "nonce-overlay-ok"
    harness["status_path"].write_text(json.dumps(fresh_status), encoding="utf-8")
    if entry == "supervisor":
        assert bridge.process_release_lease_issuance(
            loaded,
            commit_status=supervisor.commit_canonical_task_transition,
            private_key_loader=lambda _: harness["private_key"],
            public_key_loader=lambda *_: harness["private_key"].public_key(),
            dispatch=lambda **kw: dispatched.append(kw),
            ref_resolver=lambda r, ref, *, repository=None: bridge.resolve_ref_sha(r, ref, repository=repository),
            now=NOW,
        )
        assert len(dispatched) == 1
    else:
        lease, errors = bridge.issue_manual_release_lease(
            loaded,
            task_id=TASK_ID,
            target_environment="staging",
            github_repository="example/odayplus",
            dispatch_ref="release/staging",
            dispatch_ref_sha=env["commits"]["e_staging"],
            state_uri=_ENVIRONMENTS["staging"]["state_uri"],
            commit_status=supervisor.commit_canonical_task_transition,
            private_key_loader=lambda _: harness["private_key"],
            public_key_loader=lambda *_: harness["private_key"].public_key(),
            ref_resolver=lambda r, ref, *, repository=None: bridge.resolve_ref_sha(r, ref, repository=repository),
            state_store_factory=bridge.LeaseStateStore,
            now=NOW,
        )
        assert lease is not None and errors == []
    assert len(env["ids"]("staging")) == 1


@pytest.mark.parametrize(
    "fault",
    [
        "lost_write_ack",
        "readback_failure",
        "post_write_revalidation_list_failure",
        "post_write_revalidation_get_failure",
        "retry_revalidation_failure",
        "post_issued_list_failure",
        "post_issued_get_failure",
    ],
)
@pytest.mark.parametrize(
    "pair",
    ["supervisor_only", "cli_only", "supervisor_then_cli", "cli_then_supervisor"],
)
def test_v23_writer_transient_faults_keep_issuing_and_recover_once(
    harness: dict, two_environments: dict, monkeypatch: pytest.MonkeyPatch,
    fault: str, pair: str,
) -> None:
    """v23 Item 2: writer's own transient write/readback/revalidation faults keep issuing and deliver once."""
    env = two_environments
    current = _read_status(harness)
    current["tasks"].pop()
    harness["status_path"].write_text(json.dumps(current), encoding="utf-8")
    _write_canonical_config(harness["config"])
    monkeypatch.setattr(supervisor, "sync_status_pipeline", lambda *a, **kw: True)

    settings_uri = _ENVIRONMENTS["staging"]["state_uri"]
    store = env["stores"][settings_uri]
    orig_record_issued = store.record_issued
    orig_get = store.get
    orig_list = store.list_keyed_records
    orig_commit = supervisor.commit_canonical_task_transition

    state = {"fault_active": True, "wrote": False, "injected": False, "rejected_once": False, "issued_committed": False}

    def record_issued(lease, **kwargs):
        row = orig_record_issued(lease, **kwargs)
        state["wrote"] = True
        if state["fault_active"] and fault == "lost_write_ack":
            state["injected"] = True
            raise LeaseStateError("synthetic-lost-write-ack")
        return row

    def gated_get(lease_id):
        if state["fault_active"] and state["wrote"]:
            if fault == "readback_failure" and not state["injected"]:
                state["injected"] = True
                raise LeaseStateError("synthetic-readback-failure")
            if fault == "post_write_revalidation_get_failure" or (
                fault == "post_issued_get_failure" and state["issued_committed"]
            ):
                state["injected"] = True
                raise LeaseStateError("synthetic-post-reval-get-failure")
        return orig_get(lease_id)

    def gated_list():
        if state["fault_active"] and state["wrote"]:
            if fault == "post_write_revalidation_list_failure" or (
                fault == "post_issued_list_failure" and state["issued_committed"]
            ):
                state["injected"] = True
                raise LeaseStateError("synthetic-post-reval-list-failure")
            if fault == "retry_revalidation_failure" and state["rejected_once"]:
                state["injected"] = True
                raise LeaseStateError("synthetic-retry-reval-list-failure")
        return orig_list()

    def gated_commit(cfg, candidate):
        if fault == "retry_revalidation_failure" and state["wrote"] and not state["rejected_once"]:
            live = _task_on_disk(candidate, TASK_ID)
            if isinstance(live, dict) and (live.get(bridge.ISSUANCE_FIELD) or {}).get("state") == "issued":
                state["rejected_once"] = True
                return False
        result = orig_commit(cfg, candidate)
        live = _task_on_disk(_read_status(harness), TASK_ID)
        if result and (live.get(bridge.ISSUANCE_FIELD) or {}).get("state") == "issued":
            state["issued_committed"] = True
        return result

    def _task_on_disk(doc, tid):
        return next((t for t in doc.get("tasks", []) if t.get("id") == tid), None)

    monkeypatch.setattr(store, "record_issued", record_issued)
    monkeypatch.setattr(store, "get", gated_get)
    monkeypatch.setattr(store, "list_keyed_records", gated_list)

    dispatched: list[dict] = []
    cli_deliveries: list[dict] = []
    secret_calls: list[str] = []

    def load_key(_):
        secret_calls.append("secret")
        return harness["private_key"]

    def invoke(who: str, commit_fn=None) -> None:
        if who == "supervisor":
            bridge.process_release_lease_issuance(
                harness["config"],
                commit_status=commit_fn or orig_commit,
                private_key_loader=load_key,
                public_key_loader=lambda *_: harness["private_key"].public_key(),
                dispatch=lambda **kw: dispatched.append(kw),
                ref_resolver=lambda r, ref, *, repository=None: bridge.resolve_ref_sha(r, ref, repository=repository),
                now=NOW,
            )
        else:
            lease, _ = bridge.issue_manual_release_lease(
                harness["config"],
                task_id=TASK_ID,
                target_environment="staging",
                github_repository="example/odayplus",
                dispatch_ref="release/staging",
                dispatch_ref_sha=env["commits"]["e_staging"],
                state_uri=settings_uri,
                commit_status=commit_fn or orig_commit,
                private_key_loader=load_key,
                public_key_loader=lambda *_: harness["private_key"].public_key(),
                ref_resolver=lambda r, ref, *, repository=None: bridge.resolve_ref_sha(r, ref, repository=repository),
                state_store_factory=bridge.LeaseStateStore,
                now=NOW,
            )
            if lease is not None:
                cli_deliveries.append(lease)

    first, second = {
        "supervisor_only": ("supervisor", "supervisor"),
        "cli_only": ("cli", "cli"),
        "supervisor_then_cli": ("supervisor", "cli"),
        "cli_then_supervisor": ("cli", "supervisor"),
    }[pair]

    def _count_rows() -> int:
        prev = state["fault_active"]
        state["fault_active"] = False
        try:
            return len(orig_list())
        finally:
            state["fault_active"] = prev

    invoke(first, commit_fn=gated_commit)
    assert state["injected"], f"fault {fault} was not injected"
    expected_state = "issued" if fault.startswith("post_issued_") else "issuing"
    assert env["record"]("staging")["state"] == expected_state
    if expected_state == "issued":
        assert state["issued_committed"]
        assert env["record"]("staging")["dispatch"] == "pending"
    assert _count_rows() == 1
    assert dispatched == [] and cli_deliveries == []
    assert secret_calls == ["secret"]

    # While the transient fault persists, a retry never blocks or re-signs.
    if fault != "lost_write_ack" and fault != "readback_failure":
        invoke(second)
        assert env["record"]("staging")["state"] == expected_state
        assert _count_rows() == 1
        assert secret_calls == ["secret"]

    # Clear the fault: recovery delivers the exact original lease ONCE without re-signing.
    state["fault_active"] = False
    invoke(second)
    assert env["record"]("staging")["state"] in ("issued", "dispatched")
    assert len(env["ids"]("staging")) == 1
    assert len(dispatched) + len(cli_deliveries) == 1
    assert secret_calls == ["secret"]

    # Further call from the other entry delivers nothing more.
    invoke(first)
    assert len(dispatched) + len(cli_deliveries) == 1
    assert secret_calls == ["secret"]


def test_v23_confirmed_refusal_after_write_still_blocks_and_revokes(
    harness: dict, two_environments: dict, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """v23 Item 2: confirmed withdrawal after durable write still revokes and blocks."""
    env = two_environments
    current = _read_status(harness)
    current["tasks"].pop()
    harness["status_path"].write_text(json.dumps(current), encoding="utf-8")
    _write_canonical_config(harness["config"])
    monkeypatch.setattr(supervisor, "sync_status_pipeline", lambda *a, **kw: True)

    settings_uri = _ENVIRONMENTS["staging"]["state_uri"]
    store = env["stores"][settings_uri]
    orig_record_issued = store.record_issued

    def withdraw_after_write(lease, **kwargs):
        row = orig_record_issued(lease, **kwargs)
        disk = _read_status(harness)
        disk["tasks"][1][bridge.REQUEST_FIELD]["status"] = "withdrawn"
        assert supervisor.commit_canonical_task_transition(harness["config"], disk)
        return row

    monkeypatch.setattr(store, "record_issued", withdraw_after_write)
    assert env["run"](commit=supervisor.commit_canonical_task_transition)
    assert env["dispatched"] == []
    assert env["record"]("staging")["state"] == "blocked"
    ids = env["ids"]("staging")
    assert len(ids) == 1 and store.get(ids[0])["state"] == "revoked"


@pytest.mark.parametrize("entry", ["supervisor", "cli"])
@pytest.mark.parametrize("concurrent_update", ["withdrawal", "blocker", "ai_status_sync_revision"])
def test_v23_unversioned_board_real_writer_barrier_preserves_concurrent_update(
    harness: dict, two_environments: dict, monkeypatch: pytest.MonkeyPatch,
    entry: str, concurrent_update: str,
) -> None:
    """v23 Item 3: barrier between _task_issuance_lock precheck and real supervisor lock preserves updates."""
    import threading

    env = two_environments
    current = _read_status(harness)
    current["tasks"].pop()
    current.pop("_status_write_revision", None)
    harness["status_path"].write_text(json.dumps(current), encoding="utf-8")
    _write_canonical_config(harness["config"])
    monkeypatch.setattr(supervisor, "sync_status_pipeline", lambda *a, **kw: True)

    orig_commit = supervisor.commit_canonical_task_transition
    barrier_hit = threading.Event()
    writer_done = threading.Event()
    observed_writer_rev: list[str] = []
    injected = {"done": False}

    def barrier_commit(cfg, candidate):
        if not injected["done"] and not threading.current_thread().name.startswith("concurrent-writer"):
            injected["done"] = True
            barrier_hit.set()
            assert writer_done.wait(timeout=10)
        return orig_commit(cfg, candidate)

    def concurrent_canonical_write() -> None:
        assert barrier_hit.wait(timeout=10)
        live = _read_status(harness)
        if concurrent_update == "withdrawal":
            live["tasks"][1][bridge.REQUEST_FIELD]["status"] = "withdrawn"
        elif concurrent_update == "blocker":
            live.setdefault("blockers", []).append({"task_id": TASK_ID, "status": "open"})
        else:
            live["tasks"][1]["concurrent_note"] = "normal-writer-update"
        assert orig_commit(harness["config"], live)
        observed_writer_rev.append(live["_status_write_revision"])
        writer_done.set()

    writer = threading.Thread(target=concurrent_canonical_write, name="concurrent-writer")
    writer.start()

    dispatched: list[dict] = []
    cli_out: list[tuple[dict | None, list[str]]] = []
    if entry == "supervisor":
        bridge.process_release_lease_issuance(
            harness["config"],
            commit_status=barrier_commit,
            private_key_loader=lambda _: harness["private_key"],
            public_key_loader=lambda *_: harness["private_key"].public_key(),
            dispatch=lambda **kw: dispatched.append(kw),
            ref_resolver=lambda r, ref, *, repository=None: bridge.resolve_ref_sha(r, ref, repository=repository),
            now=NOW,
        )
    else:
        cli_out.append(
            bridge.issue_manual_release_lease(
                harness["config"],
                task_id=TASK_ID,
                target_environment="staging",
                github_repository="example/odayplus",
                dispatch_ref="release/staging",
                dispatch_ref_sha=env["commits"]["e_staging"],
                state_uri=_ENVIRONMENTS["staging"]["state_uri"],
                commit_status=barrier_commit,
                private_key_loader=lambda _: harness["private_key"],
                public_key_loader=lambda *_: harness["private_key"].public_key(),
                ref_resolver=lambda r, ref, *, repository=None: bridge.resolve_ref_sha(r, ref, repository=repository),
                state_store_factory=bridge.LeaseStateStore,
                now=NOW,
            )
        )
    writer.join(timeout=10)
    assert not writer.is_alive() and injected["done"] and observed_writer_rev

    disk = _read_status(harness)
    assert disk["_status_write_revision"] == observed_writer_rev[0]
    assert bridge.ISSUANCE_FIELD not in disk["tasks"][1]
    if concurrent_update == "withdrawal":
        assert disk["tasks"][1][bridge.REQUEST_FIELD]["status"] == "withdrawn"
    elif concurrent_update == "blocker":
        assert {"task_id": TASK_ID, "status": "open"} in disk["blockers"]
    else:
        assert disk["tasks"][1]["concurrent_note"] == "normal-writer-update"
    assert env["ids"]("staging") == []
    assert dispatched == []
    assert not cli_out or cli_out[0][0] is None
    activity = harness["activity_path"].read_text(encoding="utf-8")
    assert "stale_status_write_rejected" in activity


@pytest.mark.parametrize("entry", ["supervisor", "cli"])
@pytest.mark.parametrize(
    "drift_case",
    [
        "conflicting_status_root_env",
        "config_path_pin_mismatch",
        "absolute_status_file_other_valid_board",
        "absolute_activity_log_other_valid_board",
        "overlay_tasks_path_drift",
        "overlay_task_id_field_drift",
        "overlay_invalid_schema",
    ],
)
def test_v23_trusted_config_root_absolute_path_and_schema_drift_refused(
    harness: dict, two_environments: dict, monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path, entry: str, drift_case: str,
) -> None:
    """v23 Item 4: both entries reject root/pin conflicts, other-board absolute paths, and schema drift."""
    env = two_environments
    current = _read_status(harness)
    current["tasks"].pop()
    harness["status_path"].write_text(json.dumps(current), encoding="utf-8")
    cfg_path = _write_canonical_config(harness["config"])
    overlay_path = cfg_path.with_name("config.local.json")
    monkeypatch.setattr(supervisor, "sync_status_pipeline", lambda *a, **kw: True)

    loaded_cfg = copy.deepcopy(harness["config"])
    other_board = tmp_path / "other-valid-board"
    (other_board / ".orchestrator").mkdir(parents=True, exist_ok=True)
    other_status = other_board / "ai-status.json"
    other_activity = other_board / "ai-activity-log.jsonl"
    other_status.write_text(json.dumps(current), encoding="utf-8")
    other_cfg = copy.deepcopy(harness["config"])
    other_cfg["paths"]["status_file"] = str(other_status)
    other_cfg["paths"]["activity_log"] = str(other_activity)
    other_cfg_path = other_board / ".orchestrator" / "config.json"
    other_cfg_path.write_text(json.dumps(other_cfg), encoding="utf-8")

    if drift_case == "conflicting_status_root_env":
        monkeypatch.setenv("ORCH_STATUS_ROOT", str(other_board))
    elif drift_case == "config_path_pin_mismatch":
        monkeypatch.setenv("ORCH_CONFIG_PATH", str(other_cfg_path))
    elif drift_case == "absolute_status_file_other_valid_board":
        loaded_cfg = other_cfg
    elif drift_case == "absolute_activity_log_other_valid_board":
        loaded_cfg["paths"]["activity_log"] = str(other_activity)
    elif drift_case == "overlay_tasks_path_drift":
        overlay_path.write_text(json.dumps({"schema": {"tasks_path": "items"}}), encoding="utf-8")
    elif drift_case == "overlay_task_id_field_drift":
        overlay_path.write_text(json.dumps({"schema": {"task_id_field": "key"}}), encoding="utf-8")
    elif drift_case == "overlay_invalid_schema":
        overlay_path.write_text(json.dumps({"schema": {"tasks_path": ""}}), encoding="utf-8")

    board_paths = [harness["status_path"], harness["activity_path"], other_status, other_activity]
    before = {path: path.read_bytes() if path.exists() else None for path in board_paths}
    dispatched: list[dict] = []
    if entry == "supervisor":
        assert not bridge.process_release_lease_issuance(
            loaded_cfg,
            commit_status=supervisor.commit_canonical_task_transition,
            private_key_loader=lambda _: pytest.fail("config drift must not load signing key"),
            public_key_loader=lambda *_: harness["private_key"].public_key(),
            dispatch=lambda **kw: dispatched.append(kw),
            ref_resolver=lambda r, ref, *, repository=None: bridge.resolve_ref_sha(r, ref, repository=repository),
            now=NOW,
        )
        assert dispatched == []
    else:
        lease, errors = bridge.issue_manual_release_lease(
            loaded_cfg,
            task_id=TASK_ID,
            target_environment="staging",
            github_repository="example/odayplus",
            dispatch_ref="release/staging",
            dispatch_ref_sha=env["commits"]["e_staging"],
            state_uri=_ENVIRONMENTS["staging"]["state_uri"],
            commit_status=supervisor.commit_canonical_task_transition,
            private_key_loader=lambda _: pytest.fail("config drift must not load signing key"),
            public_key_loader=lambda *_: harness["private_key"].public_key(),
            ref_resolver=lambda r, ref, *, repository=None: bridge.resolve_ref_sha(r, ref, repository=repository),
            state_store_factory=bridge.LeaseStateStore,
            now=NOW,
        )
        assert lease is None and bridge._ISSUER_CONFIG_DRIFT in errors

    assert env["ids"]("staging") == []
    assert env["ids"]("production") == []
    assert {path: path.read_bytes() if path.exists() else None for path in board_paths} == before


@pytest.mark.parametrize(
    "pair",
    ["supervisor_fresh_cli_recovery", "cli_fresh_supervisor_recovery"],
)
@pytest.mark.parametrize("fault", ["lost_write_ack", "readback_failure"])
def test_v23_overlapping_writer_fault_and_recovery_deliver_once(
    harness: dict, two_environments: dict, monkeypatch: pytest.MonkeyPatch,
    pair: str, fault: str,
) -> None:
    """v23 Item 2: fresh writer write/readback fault overlapping recovery keeps issuing and delivers once."""
    import threading

    env = two_environments
    current = _read_status(harness)
    current["tasks"].pop()
    harness["status_path"].write_text(json.dumps(current), encoding="utf-8")
    _write_canonical_config(harness["config"])
    monkeypatch.setattr(supervisor, "sync_status_pipeline", lambda *a, **kw: True)

    settings_uri = _ENVIRONMENTS["staging"]["state_uri"]
    store = env["stores"][settings_uri]
    orig_record_issued = store.record_issued
    orig_get = store.get
    orig_list = store.list_keyed_records

    fault_active = {"on": True}
    wrote = threading.Event()
    fresh_fault_hit = threading.Event()
    recovery_done = threading.Event()
    fresh_tid: list[int] = []
    recovery_tid: list[int] = []
    secret_calls: list[str] = []
    dispatched: list[dict] = []
    cli_deliveries: list[dict] = []

    def _load_key(_):
        secret_calls.append("secret")
        return harness["private_key"]

    def gated_record_issued(lease, **kwargs):
        row = orig_record_issued(lease, **kwargs)
        wrote.set()
        if fault_active["on"] and fault == "lost_write_ack":
            fresh_fault_hit.set()
            assert recovery_done.wait(timeout=10)
            raise LeaseStateError("synthetic-overlap-lost-ack")
        return row

    def gated_get(lease_id):
        if fault_active["on"] and wrote.is_set():
            tid = threading.get_ident()
            if fault == "readback_failure" and tid == (fresh_tid[0] if fresh_tid else -1):
                fresh_fault_hit.set()
                assert recovery_done.wait(timeout=10)
                raise LeaseStateError("synthetic-overlap-readback-fault")
            if tid == (recovery_tid[0] if recovery_tid else -1):
                raise LeaseStateError("synthetic-overlap-recovery-get-fault")
        return orig_get(lease_id)

    def gated_list():
        if fault_active["on"] and wrote.is_set() and threading.get_ident() == (recovery_tid[0] if recovery_tid else -1):
            raise LeaseStateError("synthetic-overlap-recovery-list-fault")
        return orig_list()

    monkeypatch.setattr(store, "record_issued", gated_record_issued)
    monkeypatch.setattr(store, "get", gated_get)
    monkeypatch.setattr(store, "list_keyed_records", gated_list)

    def run_sv(is_fresh: bool) -> None:
        if is_fresh:
            fresh_tid.append(threading.get_ident())
        else:
            recovery_tid.append(threading.get_ident())
            assert fresh_fault_hit.wait(timeout=10)
        try:
            bridge.process_release_lease_issuance(
                harness["config"],
                commit_status=supervisor.commit_canonical_task_transition,
                private_key_loader=_load_key,
                public_key_loader=lambda *_: harness["private_key"].public_key(),
                dispatch=lambda **kw: dispatched.append(kw),
                ref_resolver=lambda r, ref, *, repository=None: bridge.resolve_ref_sha(r, ref, repository=repository),
                now=NOW,
            )
        finally:
            if not is_fresh:
                recovery_done.set()

    def run_cli(is_fresh: bool) -> None:
        if is_fresh:
            fresh_tid.append(threading.get_ident())
        else:
            recovery_tid.append(threading.get_ident())
            assert fresh_fault_hit.wait(timeout=10)
        try:
            lease, _ = bridge.issue_manual_release_lease(
                harness["config"],
                task_id=TASK_ID,
                target_environment="staging",
                github_repository="example/odayplus",
                dispatch_ref="release/staging",
                dispatch_ref_sha=env["commits"]["e_staging"],
                state_uri=settings_uri,
                commit_status=supervisor.commit_canonical_task_transition,
                private_key_loader=_load_key,
                public_key_loader=lambda *_: harness["private_key"].public_key(),
                ref_resolver=lambda r, ref, *, repository=None: bridge.resolve_ref_sha(r, ref, repository=repository),
                state_store_factory=bridge.LeaseStateStore,
                now=NOW,
            )
            if lease is not None:
                cli_deliveries.append(lease)
        finally:
            if not is_fresh:
                recovery_done.set()

    sv_fresh = pair == "supervisor_fresh_cli_recovery"
    t_fresh = threading.Thread(target=run_sv if sv_fresh else run_cli, args=(True,))
    t_rec = threading.Thread(target=run_cli if sv_fresh else run_sv, args=(False,))
    t_fresh.start()
    t_rec.start()
    t_fresh.join(timeout=20)
    t_rec.join(timeout=20)
    assert not t_fresh.is_alive() and not t_rec.is_alive()

    fault_active["on"] = False
    assert env["record"]("staging")["state"] == "issuing"
    assert len(env["ids"]("staging")) == 1
    assert secret_calls == ["secret"]
    assert dispatched == [] and cli_deliveries == []

    # After the transient faults clear, recovery delivers the original lease exactly once.
    if sv_fresh:
        run_cli(False)
        assert len(cli_deliveries) == 1
    else:
        run_sv(False)
        assert len(dispatched) == 1
    assert env["record"]("staging")["state"] in ("issued", "dispatched")
    assert len(env["ids"]("staging")) == 1
    assert secret_calls == ["secret"]
    assert len(dispatched) + len(cli_deliveries) == 1


@pytest.mark.parametrize("entry", ["supervisor", "cli"])
def test_v26_delayed_normal_writer_preserves_first_release_revision(
    harness: dict, two_environments: dict, monkeypatch: pytest.MonkeyPatch, entry: str,
) -> None:
    """A normal writer reads the legacy board BEFORE the release entry commits."""
    import concurrent.futures
    import threading

    env = two_environments
    current = _read_status(harness)
    current["tasks"].pop()
    current.pop("_status_write_revision", None)
    harness["status_path"].write_text(json.dumps(current), encoding="utf-8")
    monkeypatch.setattr(supervisor, "sync_status_pipeline", lambda *a, **kw: True)
    commit = supervisor.commit_canonical_task_transition
    harness["commit"] = commit
    read_done = threading.Event()
    release_done = threading.Event()

    def delayed_normal_writer():
        snapshot = supervisor.load_status(harness["config"])
        assert "_status_write_revision" not in snapshot
        snapshot["tasks"][1]["next"] = "stale ordinary update"
        read_done.set()
        assert release_done.wait(timeout=10)
        return commit(harness["config"], snapshot), snapshot

    with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
        writer = pool.submit(delayed_normal_writer)
        try:
            assert read_done.wait(timeout=10)
            if entry == "supervisor":
                assert env["run"](commit=commit)
            else:
                lease, errors = _cli_manual_issue(harness, env, monkeypatch)
                assert lease is not None and errors == []
            winner = _read_status(harness)
        finally:
            release_done.set()
        accepted, refreshed = writer.result(timeout=10)

    assert not accepted
    assert refreshed == winner == _read_status(harness)
    assert winner["tasks"][1][bridge.ISSUANCE_FIELD]["state"] in ("issued", "dispatched")
    assert len(env["ids"]("staging")) == 1
    deliveries = len(env["dispatched"])
    assert not env["run"](commit=commit)
    assert len(env["dispatched"]) == deliveries
    lease, errors = _cli_manual_issue(harness, env, monkeypatch)
    assert lease is None and errors
    assert len(env["ids"]("staging")) == 1


@pytest.mark.parametrize("entry", ["supervisor", "cli"])
@pytest.mark.parametrize("writer_wins", [True, False])
def test_v26_final_authorization_and_create_share_canonical_lock(
    harness: dict, two_environments: dict, monkeypatch: pytest.MonkeyPatch,
    entry: str, writer_wins: bool,
) -> None:
    """The ordinary writer either replaces approval before admission or waits for CAS."""
    import concurrent.futures
    import contextlib
    import fcntl
    import threading

    env = two_environments
    current = _read_status(harness)
    current["tasks"].pop()
    harness["status_path"].write_text(json.dumps(current), encoding="utf-8")
    monkeypatch.setattr(supervisor, "sync_status_pipeline", lambda *a, **kw: True)
    commit = supervisor.commit_canonical_task_transition
    harness["commit"] = commit
    original_guard = bridge._issuance_write_guard
    original_flock = fcntl.flock
    lock_attempted = threading.Event()
    cas_finished = threading.Event()
    observed: list[bool] = []
    lock_path = harness["status_path"].with_name("ai-status.json.lock")

    def replace_approval():
        snapshot = supervisor.load_status(harness["config"])
        snapshot["tasks"][1][bridge.REQUEST_FIELD]["approval_id"] = "replacement-approval"
        snapshot["tasks"][1][bridge.REQUEST_FIELD]["nonce"] = "replacement-nonce"
        accepted = commit(harness["config"], snapshot)
        observed.append(cas_finished.is_set())
        return accepted

    def signaling_flock(fd, operation):
        if threading.current_thread().name.startswith("canonical-replacement") and operation == fcntl.LOCK_EX:
            lock_attempted.set()
        return original_flock(fd, operation)

    monkeypatch.setattr(fcntl, "flock", signaling_flock)

    @contextlib.contextmanager
    def guard(config, **kwargs):
        if writer_wins:
            assert replace_approval()
        with original_guard(config, **kwargs) as allowed:
            if allowed:
                # A distinct open description cannot acquire the ordinary writer's
                # lock while the final check and store CAS are in progress.
                with lock_path.open("a+") as probe:
                    try:
                        original_flock(probe.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                    except BlockingIOError:
                        pass
                    else:
                        original_flock(probe.fileno(), fcntl.LOCK_UN)
                        pytest.fail("durable creation is outside the canonical status transaction")
                replacement = pool.submit(replace_approval)
                pending.append(replacement)
                assert lock_attempted.wait(timeout=10)
                assert not replacement.done()
                yield True
                cas_finished.set()
            else:
                yield False

    # Join outside the guard, after it has released the canonical lock.
    pending: list = []
    monkeypatch.setattr(bridge, "_issuance_write_guard", guard)
    with concurrent.futures.ThreadPoolExecutor(
        max_workers=1, thread_name_prefix="canonical-replacement",
    ) as pool:
        if entry == "supervisor":
            env["run"](commit=commit)
        else:
            lease, errors = _cli_manual_issue(harness, env, monkeypatch)
            if writer_wins:
                assert lease is None and errors
        for replacement in pending:
            assert replacement.result(timeout=10)
    if writer_wins:
        assert observed == [False]
        assert env["ids"]("staging") == []
        assert env["dispatched"] == []
    else:
        assert cas_finished.is_set() and observed == [True]
        assert len(env["ids"]("staging")) == 1


@pytest.mark.parametrize("first_entry", ["supervisor", "cli"])
@pytest.mark.parametrize("recovery", ["overlap", "withdrawn", "expired", "wrong_key", "blocked", "approved_at"])
def test_v30_post_issued_fault_resumes_original_with_one_delivery_claim(
    harness: dict, two_environments: dict, monkeypatch: pytest.MonkeyPatch,
    first_entry: str, recovery: str,
) -> None:
    """Fault only AFTER the real issued CAS; recover through the two formal entries."""
    import concurrent.futures
    import threading

    env = two_environments
    current = _read_status(harness)
    current["tasks"].pop()
    harness["status_path"].write_text(json.dumps(current), encoding="utf-8")
    _write_canonical_config(harness["config"])
    monkeypatch.setattr(supervisor, "sync_status_pipeline", lambda *a, **kw: True)
    commit = supervisor.commit_canonical_task_transition
    store = env["stores"][_ENVIRONMENTS["staging"]["state_uri"]]
    original_list = store.list_keyed_records
    state = {"fault": True, "issued": False}
    signing_calls: list[str] = []
    deliveries: list[dict] = []

    def committing(cfg, doc):
        accepted = commit(cfg, doc)
        record = env["record"]("staging")
        if accepted and record and record["state"] == "issued":
            state["issued"] = True
        return accepted

    def listing():
        if state["issued"] and state["fault"]:
            raise LeaseStateError("post-issued-only-lookup-fault")
        return original_list()

    monkeypatch.setattr(store, "list_keyed_records", listing)

    def load_key(_):
        signing_calls.append("sign")
        return harness["private_key"]

    def invoke(entry):
        public_key = (
            native_lease.Ed25519PrivateKey.generate().public_key()
            if recovery == "wrong_key" and not state["fault"]
            else harness["private_key"].public_key()
        )
        options = dict(
            commit_status=committing, private_key_loader=load_key,
            public_key_loader=lambda *_: public_key,
            ref_resolver=bridge.resolve_ref_sha, now=NOW,
        )
        if entry == "cli":
            lease, _ = bridge.issue_manual_release_lease(
                harness["config"], task_id=TASK_ID, target_environment="staging",
                github_repository="example/odayplus", dispatch_ref="release/staging",
                dispatch_ref_sha=env["commits"]["e_staging"],
                state_uri=_ENVIRONMENTS["staging"]["state_uri"],
                state_store_factory=bridge.LeaseStateStore, **options,
            )
            if lease is not None:
                deliveries.append(lease)
        else:
            bridge.process_release_lease_issuance(
                harness["config"], dispatch=lambda **kw: deliveries.append(kw["lease"]), **options,
            )

    invoke(first_entry)
    pending = env["record"]("staging")
    assert state["issued"] and pending["state"] == "issued" and pending["dispatch"] == "pending"
    assert signing_calls == ["sign"] and deliveries == []
    original_id = pending["receipt"]["lease_id"]
    assert len(original_list()) == 1
    state["fault"] = False

    if recovery == "overlap":
        rendezvous = threading.Barrier(2)
        original_admission = bridge._revalidate_reserved_admission

        def admission(*args, **kwargs):
            result = original_admission(*args, **kwargs)
            if kwargs.get("expected_state") == "issued":
                assert result is not None and not result[4]
                rendezvous.wait(timeout=20)
            return result

        monkeypatch.setattr(bridge, "_revalidate_reserved_admission", admission)
        with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
            futures = [pool.submit(invoke, entry) for entry in ("cli", "supervisor")]
            for future in futures:
                future.result(timeout=60)
        monkeypatch.setattr(bridge, "_revalidate_reserved_admission", original_admission)
        assert len(deliveries) == 1 and deliveries[0]["lease_id"] == original_id
    else:
        live = _read_status(harness)
        task = live["tasks"][1]
        if recovery == "withdrawn":
            task[bridge.REQUEST_FIELD]["status"] = "withdrawn"
        elif recovery == "expired":
            task[bridge.REQUEST_FIELD]["expires_at"] = (NOW - timedelta(seconds=1)).isoformat()
        elif recovery == "blocked":
            live.setdefault("blockers", []).append({"task_id": TASK_ID, "status": "open"})
        elif recovery == "approved_at":
            # The fingerprint stays equal, but this is not the authorization
            # which owns the pending checkpoint. It cannot be adopted on retry.
            task[bridge.REQUEST_FIELD]["approved_at"] = (NOW - timedelta(seconds=1)).isoformat()
        assert commit(harness["config"], live)
        evidence = harness["status_path"].read_bytes(), harness["activity_path"].read_bytes()
        invoke("cli")
        invoke("supervisor")
        if recovery == "approved_at":
            assert evidence == (harness["status_path"].read_bytes(), harness["activity_path"].read_bytes())
            assert env["record"]("staging") == pending
        assert deliveries == []
        if recovery == "withdrawn":
            assert store.get(original_id)["state"] == "revoked"

    # Terminal delivery claims and confirmed refusals never sign a replacement.
    invoke("cli")
    invoke("supervisor")
    assert signing_calls == ["sign"]
    assert len(original_list()) == 1
    assert len(deliveries) == (1 if recovery == "overlap" else 0)


@pytest.mark.parametrize(
    "conflict",
    [
        "primary_config_pin", "legacy_config_pin", "cli_other_config",
        "primary_root_relative", "primary_root_missing", "primary_root_file",
        "legacy_root_relative", "legacy_root_missing", "roots_disagree", "no_root_other_config",
        "status_path", "activity_path", "overlay_activity_path",
    ],
)
def test_startup_preserves_original_declarations_and_refuses_without_board_writes(
    harness: dict, monkeypatch: pytest.MonkeyPatch, conflict: str,
) -> None:
    """Use main's real selection/loading, before locks, runtime writes or issuance."""
    import os
    import sys

    cfg = _write_canonical_config(harness["config"])
    other = harness["root"] / "other-board"
    other.mkdir()
    other_cfg = copy.deepcopy(harness["config"])
    other_cfg["paths"] = {
        "status_file": str(other / "ai-status.json"),
        "activity_log": str(other / "ai-activity-log.jsonl"),
    }
    other_config = _write_canonical_config(other_cfg)
    paths = [harness["status_path"], harness["activity_path"], *(Path(p) for p in other_cfg["paths"].values())]
    paths[1].write_text("{\"type\":\"original-board\"}\n", encoding="utf-8")
    paths[2].write_bytes(harness["status_path"].read_bytes())
    paths[3].write_text("{\"type\":\"other-board\"}\n", encoding="utf-8")
    selected = cfg
    if conflict == "primary_config_pin":
        monkeypatch.setenv("ORCH_CONFIG_PATH", str(other_config))
    elif conflict == "legacy_config_pin":
        monkeypatch.setenv("PANTHEON_CONFIG_PATH", str(other_config))
    elif conflict == "cli_other_config":
        selected = other_config
    elif conflict.startswith("primary_root_") or conflict.startswith("legacy_root_"):
        name = "ORCH_STATUS_ROOT" if conflict.startswith("primary") else "PANTHEON_STATUS_ROOT"
        kind = conflict.rsplit("_", 1)[1]
        value = {"relative": "relative-board", "missing": str(other / "missing"), "file": str(paths[2])}[kind]
        monkeypatch.setenv(name, value)
    elif conflict == "roots_disagree":
        monkeypatch.setenv("ORCH_STATUS_ROOT", str(other))
    elif conflict == "no_root_other_config":
        selected = other_config
        monkeypatch.delenv("PANTHEON_STATUS_ROOT")
        monkeypatch.setattr(bridge, "__file__", str(cfg.parent / "release_lease_integration.py"))
    elif conflict in ("status_path", "activity_path"):
        key = "status_file" if conflict == "status_path" else "activity_log"
        harness["config"]["paths"][key] = other_cfg["paths"][key]
        cfg.write_text(json.dumps(harness["config"]), encoding="utf-8")
    else:
        cfg.with_name("config.local.json").write_text(
            json.dumps({"paths": {"activity_log": other_cfg["paths"]["activity_log"]}}), encoding="utf-8",
        )

    def forbidden(*_args, **_kwargs):
        pytest.fail("untrusted startup must stop before touching either fleet")

    for name in (
        "acquire_singleton_lock", "terminate_other_supervisors", "write_supervisor_pid",
        "install_termination_logging", "bootstrap_supervisor_runtime_state", "run_once",
    ):
        monkeypatch.setattr(supervisor, name, forbidden)
    monkeypatch.setattr(sys, "argv", ["supervisor.py", "--config", str(selected), "--once", "--no-watch"])
    names = ("ORCH_STATUS_ROOT", "PANTHEON_STATUS_ROOT", "ORCH_CONFIG_PATH", "PANTHEON_CONFIG_PATH")
    declarations = {name: os.environ.get(name) for name in names}
    before = {path: path.read_bytes() for path in paths}
    assert supervisor.main() == os.EX_CONFIG
    assert {name: os.environ.get(name) for name in names} == declarations
    assert {path: path.read_bytes() for path in paths} == before
    assert harness["store"].list_records() == []


@pytest.mark.parametrize("selection", ["cli", "root_default", "no_declared_root", "no_declared_root_default", "disabled_external"])
def test_startup_trusted_selection_and_disabled_issuer_keep_existing_flow(
    harness: dict, monkeypatch: pytest.MonkeyPatch, selection: str,
) -> None:
    import os
    import sys
    from unittest.mock import patch

    import common

    config = harness["config"]
    cfg = _write_canonical_config(config)
    argv = ["supervisor.py", "--once", "--no-watch"]
    if selection not in ("root_default", "no_declared_root_default"):
        argv.extend(["--config", str(cfg)])
    if selection.startswith("no_declared_root"):
        monkeypatch.delenv("PANTHEON_STATUS_ROOT")
        # Simulate the code checkout's documented default, not an inferred board.
        monkeypatch.setattr(bridge, "__file__", str(cfg.parent / "release_lease_integration.py"))
    elif selection == "disabled_external":
        config["release_lease_issuer"]["enabled"] = False
        _write_canonical_config(config)
        monkeypatch.setenv("ORCH_STATUS_ROOT", "invalid-but-ordinary-disabled-startup")
        monkeypatch.delenv("PANTHEON_STATUS_ROOT")
    # The real resolve_path/load_config must operate solely on the synthetic checkout.
    code_root = harness["root"] / "separate-code-checkout" if selection == "root_default" else harness["root"]
    monkeypatch.setattr(common, "ROOT", code_root)
    monkeypatch.setattr(sys, "argv", argv)
    monkeypatch.setattr(supervisor, "acquire_singleton_lock", lambda _: True)
    monkeypatch.setattr(supervisor, "runtime_selection_refusal", lambda: None)
    for name in (
        "terminate_other_supervisors", "write_supervisor_pid", "install_termination_logging",
        "bootstrap_supervisor_runtime_state",
    ):
        monkeypatch.setattr(supervisor, name, lambda *_a, **_kw: None)
    monkeypatch.setattr(supervisor.atexit, "register", lambda *_a: None)
    delivered = []
    cycles = []

    def once(loaded, **_kwargs):
        cycles.append(loaded)
        return bridge.process_release_lease_issuance(
            loaded, commit_status=harness["commit"], now=NOW,
            private_key_loader=lambda _: harness["private_key"],
            public_key_loader=lambda *_: harness["private_key"].public_key(),
            dispatch=lambda **kw: delivered.append(kw),
            ref_resolver=lambda *_a, **_kw: CANDIDATE_SHA,
        )

    monkeypatch.setattr(supervisor, "run_once", once)
    declarations = dict(os.environ)
    # main exports selected paths for its workers. In a clean CI process the
    # fixture's delenv(..., raising=False) has no old value to restore, so those
    # direct exports must stay inside this invocation rather than later tests.
    with patch.dict(os.environ):
        assert supervisor.main() == 0
        assert len(cycles) == 1
        assert os.environ["ORCH_CONFIG_PATH"] == str(cfg)
        assert len(delivered) == (0 if selection == "disabled_external" else 1)
        assert len(harness["store"].list_records()) == len(delivered)
    assert dict(os.environ) == declarations


@pytest.mark.parametrize("entry", ["supervisor", "cli"])
@pytest.mark.parametrize("tasks_path", ["tasks", "items"])
@pytest.mark.parametrize("condition", [
    "valid", "dependency_blocked", "blocker_open", "archive_done", "archive_blocked",
    "archive_nonce_audit", "archive_nonce_spent",
])
def test_configured_schema_controls_request_blocker_dependency_and_archive(
    harness: dict, monkeypatch: pytest.MonkeyPatch, entry: str, tasks_path: str, condition: str,
) -> None:
    """Loaded/disk schema agree; literal id/tasks decoys never authorize or deny."""
    config = harness["config"]
    config["schema"] = {"tasks_path": tasks_path, "task_id_field": "key"}
    status = _read_status(harness)
    selected = copy.deepcopy(status["tasks"])
    for task in selected:
        task["key"] = task["id"]
        task["id"] = "literal-id-is-not-the-configured-identity"
    status["tasks"][0]["status"] = "blocked" if condition in ("valid", "archive_done") else "done"
    status[tasks_path] = selected
    if condition == "dependency_blocked":
        selected[0]["status"] = "blocked"
    if condition == "blocker_open":
        status["blockers"] = [{"task_id": TASK_ID, "status": "open"}]
    if condition in ("archive_done", "archive_blocked"):
        selected.pop(0)
        archive = harness["root"] / "ai-task-archive/tasks"
        archive.mkdir(parents=True)
        # The archive's envelope/snapshot identity contract is canonical id,
        # independent of the configurable live-list schema.
        from task_archive import archive_task_path

        (archive / archive_task_path(DEPENDENCY_ID).name).write_text(json.dumps({
            "task_id": DEPENDENCY_ID,
            "terminal_status": "done" if condition == "archive_done" else "blocked",
            "task": {"id": DEPENDENCY_ID, "status": "done" if condition == "archive_done" else "blocked"},
        }), encoding="utf-8")
    if condition.startswith("archive_nonce_"):
        from task_archive import archive_task_path

        archive = harness["root"] / "ai-task-archive/tasks"
        archive.mkdir(parents=True)
        (archive / archive_task_path(TASK_ID).name).write_text(json.dumps({
            "task_id": TASK_ID,
            "terminal_status": "done",
            "task": {
                "id": TASK_ID, "key": "not-the-archive-identity", "status": "done",
                bridge.ISSUANCE_FIELD: {
                    "state": "issuing" if condition == "archive_nonce_audit" else "issued",
                    "request_fingerprint": bridge.request_fingerprint(TASK_ID, harness["request"]),
                    "approval_nonce_digest": bridge._safe_digest(harness["request"]["nonce"]),
                },
            },
        }), encoding="utf-8")
    harness["status_path"].write_text(json.dumps(status), encoding="utf-8")
    _write_canonical_config(config)
    monkeypatch.setattr(supervisor, "sync_status_pipeline", lambda *_a, **_kw: True)
    delivered = []
    errors = []
    observed_request_errors = []
    validate_request = bridge.request_errors

    def observe_request(*args, **kwargs):
        result = validate_request(*args, **kwargs)
        observed_request_errors.extend(result)
        return result

    monkeypatch.setattr(bridge, "request_errors", observe_request)
    if entry == "supervisor":
        bridge.process_release_lease_issuance(
            config, commit_status=supervisor.commit_canonical_task_transition,
            private_key_loader=lambda _: harness["private_key"],
            public_key_loader=lambda *_: harness["private_key"].public_key(),
            dispatch=lambda **kw: delivered.append(kw),
            ref_resolver=lambda *_a, **_kw: CANDIDATE_SHA, now=NOW,
        )
    else:
        lease, errors = bridge.issue_manual_release_lease(
            config, task_id=TASK_ID, target_environment="dev",
            github_repository="example/odayplus", dispatch_ref="dev",
            dispatch_ref_sha=CANDIDATE_SHA,
            state_uri=config["release_lease_issuer"]["state_uri"],
            commit_status=supervisor.commit_canonical_task_transition,
            private_key_loader=lambda _: harness["private_key"],
            public_key_loader=lambda *_: harness["private_key"].public_key(),
            ref_resolver=lambda *_a, **_kw: CANDIDATE_SHA,
            state_store_factory=bridge.LeaseStateStore, now=NOW,
        )
        if lease is not None:
            delivered.append(lease)
    allowed = condition in ("valid", "archive_done", "archive_nonce_audit")
    assert len(delivered) == int(allowed), errors
    assert len(harness["store"].list_records()) == int(allowed)
    disk = _read_status(harness)
    if tasks_path != "tasks":
        assert disk["tasks"] == status["tasks"]
    target = disk[tasks_path][-1]
    assert target["key"] == TASK_ID and target["id"] == "literal-id-is-not-the-configured-identity"
    if allowed:
        assert target[bridge.ISSUANCE_FIELD]["state"] in ("issued", "dispatched")
    elif entry == "supervisor":
        assert target[bridge.ISSUANCE_FIELD]["state"] == "blocked"
        errors = target[bridge.ISSUANCE_FIELD]["receipt"]["errors"]
    if not allowed:
        expected = "blocked or waiting" if condition == "blocker_open" else (
            "nonce" if condition == "archive_nonce_spent" else "expected 'done'"
        )
        reasons = observed_request_errors if condition == "blocker_open" else errors
        assert any(expected in error for error in reasons), reasons
        assert not any("exactly match the task" in error or "not present" in error for error in errors)
