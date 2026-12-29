from __future__ import annotations

import hashlib
import importlib.util
import json
import os
import subprocess
import sys
from copy import deepcopy
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

ROOT = Path(__file__).resolve().parents[2]
CHECKER = ROOT / "delivery_toolchain/e2e/check_live_production_data.py"
NOW = datetime(2026, 7, 24, 12, 0, tzinfo=UTC)
EXPECTED_SHA = "a" * 40
API_URL = "https://oday-api.prod.alfloop.internal"


def load_checker():
    spec = importlib.util.spec_from_file_location("check_live_production_data", CHECKER)
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


class FakeHttp:
    def __init__(self, payloads: dict[str, dict[str, Any]]) -> None:
        self.payloads = payloads
        self.requested: list[str] = []

    def get_json(self, path: str) -> dict[str, Any]:
        self.requested.append(path)
        if path not in self.payloads:
            raise RuntimeError(f"missing injected HTTP payload for {path}")
        return deepcopy(self.payloads[path])


class FakeDatabase:
    def __init__(
        self,
        payload: dict[str, Any] | None = None,
        *,
        error: BaseException | None = None,
    ) -> None:
        self.payload = payload or {}
        self.error = error

    def collect(self) -> dict[str, Any]:
        if self.error is not None:
            raise self.error
        return deepcopy(self.payload)


def dataset(kind: str) -> dict[str, Any]:
    suffix = {"merchant": "1", "place": "2", "transaction": "3"}[kind]
    return {
        "source_kind": kind,
        "run_id": f"00000000-0000-4000-8000-00000000000{suffix}",
        "source_database": "fongniao_prod",
        "partition_key": "2026-07-24",
        "status": "SUCCEEDED",
        "source_count": 12,
        "valid_loaded": 11,
        "quarantined_count": 1,
        "source_checksum": f"sha256-source-{kind}",
        "raw_checksum": f"sha256-source-{kind}",
        "raw_computed_checksum": f"sha256-source-{kind}",
        "valid_computed_checksum": f"sha256-canonical-{kind}",
        "canonical_checksum": f"sha256-canonical-{kind}",
        "canonical_computed_checksum": f"sha256-canonical-{kind}",
        "started_at": "2026-07-24T10:00:00+00:00",
        "finished_at": "2026-07-24T10:05:00+00:00",
        "raw_count": 12,
        "latest_observed_at": "2026-07-24T10:04:00+00:00",
        "surrogate_marker_count": 0,
        "canonical_count": 11,
        "lineage_count": 11,
        "latest_projected_at": "2026-07-24T10:05:00+00:00",
        "active_quarantine_count": 1,
    }


def model_binding(service: str) -> dict[str, str]:
    return {
        "model_name": f"oday-{service}",
        "model_version": "2026.07.24",
        "artifact_uri": f"gs://oday-model-registry/{service}/model.bin",
        "artifact_sha256": "b" * 64,
        "registry_run_id": f"mlflow-{service}-20260724",
        "feature_schema_version": f"{service}-features-v1",
        "dataset_snapshot_id": f"snapshot-{service}-20260724",
    }


def receipt(service: str) -> dict[str, Any]:
    item: dict[str, Any] = {
        "receipt_id": f"receipt-{service}-20260724",
        "run_id": f"run-{service}-20260724",
        "status": "SUCCEEDED",
        "occurred_at": "2026-07-24T11:00:00+00:00",
        "data_origin": "live",
        "persistence": "postgresql",
        "source_snapshot_ids": [f"snapshot-source-{service}-20260724"],
        "proof_path": f"/api/v1/live-data/receipts/{service}/receipt-{service}-20260724",
    }
    if service != "operator":
        item["model_binding"] = model_binding(service)
        item["execution"] = {
            "engine": f"{service}-production-runtime",
            "library": "approved-oss-runtime",
            "actual_model_invoked": True,
            "fallback_used": False,
        }
    return item


def evidence() -> dict[str, Any]:
    return {
        "schema_version": 1,
        "generated_at": "2026-07-24T11:30:00+00:00",
        "release_sha": EXPECTED_SHA,
        "api_url": API_URL,
        "data_mode": "live",
        "persistence": "postgresql",
        "source_database": "fongniao_prod",
        "datasets": {
            kind: {
                key: value
                for key, value in dataset(kind).items()
                if key
                in {
                    "run_id",
                    "source_count",
                    "raw_count",
                    "valid_loaded",
                    "canonical_count",
                    "quarantined_count",
                    "source_checksum",
                    "raw_checksum",
                    "valid_checksum",
                    "canonical_checksum",
                }
            }
            for kind in ("merchant", "place", "transaction")
        },
        "runtime_receipts": {
            service: receipt(service)
            for service in (
                "operator",
                "forecastops",
                "sitescore",
                "avm",
                "netplan",
                "priceops",
                "adlift",
                "learninghub",
            )
        },
    }


def readiness() -> dict[str, Any]:
    return {
        "status": "ok",
        "service": "oday-api",
        "details": {
            "requireLiveData": True,
            "deploymentMode": "production",
            "persistence": {
                "configuredMode": "postgresql",
                "runtimeMode": "postgresql",
                "durable": True,
                "reachable": True,
                "production_persistence_supported": True,
            },
            "provider": {
                "mode": "live",
                "configurationValid": True,
                "healthy": True,
                "live": True,
            },
            "models": {
                "mode": "mlflow-production",
                "productionBindingsReady": True,
                "error": None,
                "autoSeeded": False,
            },
            "data": {
                "mode": "live",
                "origin": {
                    "kind": "live",
                    "sourceId": "operator-live-repository",
                    "persistenceMode": "postgresql",
                },
                "operatorRepositoryReady": True,
                "operatorRepositoryProbe": {
                    "ready": True,
                    "repository": "OperatorLiveRepository",
                    "persistenceMode": "postgresql",
                    "errors": [],
                },
                "liveReady": True,
                "blockingReasons": [],
            },
        },
    }


def database() -> dict[str, Any]:
    return {
        "database": {
            "name": "oday_plus",
            "server_version": "16.4",
            "transaction_read_only": "on",
        },
        "datasets": {
            kind: dataset(kind) for kind in ("merchant", "place", "transaction")
        },
    }


def _add_valid_checksums(manifest: dict[str, Any]) -> dict[str, Any]:
    for kind, item in manifest["datasets"].items():
        item["valid_checksum"] = f"sha256-canonical-{kind}"
    return manifest


def http_payloads(manifest: dict[str, Any]) -> dict[str, dict[str, Any]]:
    payloads: dict[str, dict[str, Any]] = {
        "/readiness": readiness(),
        "/platform/version": {
            "status": "ok",
            "service": "oday-api",
            "release_sha": EXPECTED_SHA,
        },
    }
    for item in manifest["runtime_receipts"].values():
        payloads[item["proof_path"]] = {"receipt": deepcopy(item)}
    return payloads


def gate_config(checker: Any, tmp_path: Path) -> Any:
    evidence_path = tmp_path / "live-evidence.json"
    evidence_path.write_text("{}\n", encoding="utf-8")
    return checker.GateConfig(
        api_url=API_URL,
        postgres_dsn="postgresql://oday_app:super-secret@postgres.internal/oday_plus",
        evidence_path=evidence_path,
        expected_sha=EXPECTED_SHA,
    )


def failed_names(checks: list[Any]) -> set[str]:
    return {check.name for check in checks if not check.ok}


def test_database_checksum_stream_matches_data_plane_contract() -> None:
    checker = load_checker()

    count, digest = checker.PsycopgDatabaseEvidenceClient._query_checksum(
        [
            ("00000000-0000-4000-8000-000000000001", "alpha"),
            ("00000000-0000-4000-8000-000000000002", "beta"),
        ]
    )

    expected = hashlib.sha256(
        b"00000000-0000-4000-8000-000000000001:alpha\n"
        b"00000000-0000-4000-8000-000000000002:beta"
    ).hexdigest()
    assert count == 2
    assert digest == expected


def test_gate_accepts_matching_live_api_database_and_receipts(tmp_path: Path) -> None:
    checker = load_checker()
    manifest = _add_valid_checksums(evidence())
    http = FakeHttp(http_payloads(manifest))

    checks, report = checker.evaluate_gate(
        gate_config(checker, tmp_path),
        http_client=http,
        database_client=FakeDatabase(database()),
        evidence_payload=manifest,
        now=NOW,
    )

    assert all(check.ok for check in checks)
    assert report["ok"] is True
    assert report["blockers"] == []
    assert report["inputs"]["secret_values_redacted"] is True
    assert len(http.requested) == 10


def test_gate_rejects_memory_fixture_and_mock_identifiers(tmp_path: Path) -> None:
    checker = load_checker()
    manifest = _add_valid_checksums(evidence())
    manifest["persistence"] = "memory"
    manifest["runtime_receipts"]["operator"]["receipt_id"] = "mock-operator-001"
    payloads = http_payloads(manifest)
    payloads["/readiness"]["details"]["persistence"]["runtimeMode"] = "memory"
    payloads["/readiness"]["details"]["data"]["origin"]["sourceId"] = "r4-seed"

    checks, report = checker.evaluate_gate(
        gate_config(checker, tmp_path),
        http_client=FakeHttp(payloads),
        database_client=FakeDatabase(database()),
        evidence_payload=manifest,
        now=NOW,
    )

    failures = failed_names(checks)
    assert "evidence:no_surrogate_markers" in failures
    assert "evidence:live_data_contract" in failures
    assert "api:readiness:persistence" in failures
    assert "api:readiness:no_surrogate_markers" in failures
    assert "receipt:operator:no_surrogate_markers" in failures
    assert report["ok"] is False


def test_gate_rejects_empty_or_unreconciled_canonical_data(tmp_path: Path) -> None:
    checker = load_checker()
    manifest = _add_valid_checksums(evidence())
    db_payload = database()
    transaction = db_payload["datasets"]["transaction"]
    transaction.update(
        {
            "canonical_count": 0,
            "lineage_count": 0,
            "quarantined_count": 2,
            "active_quarantine_count": 1,
        }
    )

    checks, _ = checker.evaluate_gate(
        gate_config(checker, tmp_path),
        http_client=FakeHttp(http_payloads(manifest)),
        database_client=FakeDatabase(db_payload),
        evidence_payload=manifest,
        now=NOW,
    )

    failures = failed_names(checks)
    assert "database:transaction:populated" in failures
    assert "database:transaction:reconciliation_arithmetic" in failures
    assert "database:transaction:evidence_agrees" in failures


def test_gate_rejects_stale_lineage_and_missing_service_receipt(tmp_path: Path) -> None:
    checker = load_checker()
    manifest = _add_valid_checksums(evidence())
    manifest["runtime_receipts"].pop("adlift")
    db_payload = database()
    db_payload["datasets"]["place"]["latest_projected_at"] = "2026-07-20T00:00:00+00:00"

    checks, _ = checker.evaluate_gate(
        gate_config(checker, tmp_path),
        http_client=FakeHttp(http_payloads(manifest)),
        database_client=FakeDatabase(db_payload),
        evidence_payload=manifest,
        now=NOW,
    )

    failures = failed_names(checks)
    assert "database:place:freshness" in failures
    assert "receipt:adlift:identity" in failures
    assert "receipt:adlift:model_binding" in failures
    assert "receipt:adlift:runtime_proof" in failures


def test_gate_rejects_model_receipt_without_actual_oss_execution(tmp_path: Path) -> None:
    checker = load_checker()
    manifest = _add_valid_checksums(evidence())
    manifest["runtime_receipts"]["netplan"]["execution"] = {
        "engine": "heuristic",
        "library": "",
        "actual_model_invoked": False,
        "fallback_used": True,
    }

    checks, _ = checker.evaluate_gate(
        gate_config(checker, tmp_path),
        http_client=FakeHttp(http_payloads(manifest)),
        database_client=FakeDatabase(database()),
        evidence_payload=manifest,
        now=NOW,
    )

    assert "receipt:netplan:model_execution" in failed_names(checks)


def test_gate_rejects_external_or_traversal_receipt_proof_path(tmp_path: Path) -> None:
    checker = load_checker()
    manifest = _add_valid_checksums(evidence())
    manifest["runtime_receipts"]["sitescore"]["proof_path"] = (
        "https://attacker.invalid/receipt"
    )

    checks, _ = checker.evaluate_gate(
        gate_config(checker, tmp_path),
        http_client=FakeHttp(http_payloads(manifest)),
        database_client=FakeDatabase(database()),
        evidence_payload=manifest,
        now=NOW,
    )

    assert "receipt:sitescore:runtime_proof" in failed_names(checks)


def test_gate_redacts_dsn_and_bearer_token_from_database_blocker(tmp_path: Path) -> None:
    checker = load_checker()
    manifest = _add_valid_checksums(evidence())
    config = gate_config(checker, tmp_path)
    config = checker.GateConfig(
        **{
            **config.__dict__,
            "bearer_token": "secret-bearer-value",
        }
    )
    error = RuntimeError(
        f"could not connect to {config.postgres_dsn}; Bearer secret-bearer-value"
    )

    _, report = checker.evaluate_gate(
        config,
        http_client=FakeHttp(http_payloads(manifest)),
        database_client=FakeDatabase(error=error),
        evidence_payload=manifest,
        now=NOW,
    )

    serialized = json.dumps(report)
    assert "super-secret" not in serialized
    assert "secret-bearer-value" not in serialized
    assert "<redacted>" in serialized or "<redacted-postgres-dsn>" in serialized


def test_cli_fails_closed_when_live_inputs_are_absent(tmp_path: Path) -> None:
    output = tmp_path / "report.json"
    env = os.environ.copy()
    for name in (
        "ODP_LIVE_API_URL",
        "ODP_LIVE_POSTGRES_DSN",
        "ODP_LIVE_DATA_EVIDENCE",
        "ODP_LIVE_EXPECTED_SHA",
        "ODP_LIVE_BEARER_TOKEN",
    ):
        env.pop(name, None)

    result = subprocess.run(
        [sys.executable, str(CHECKER), "--output", str(output)],
        cwd=ROOT,
        env=env,
        check=False,
        capture_output=True,
        text=True,
    )

    assert result.returncode == 1
    report = json.loads(output.read_text(encoding="utf-8"))
    assert report["ok"] is False
    assert report["inputs"]["postgres_dsn_configured"] is False
    assert {item["check"] for item in report["blockers"]} >= {
        "config:api_url",
        "config:postgres_dsn",
        "config:evidence",
        "config:expected_sha",
    }


def test_gate_rejects_malformed_nested_url_and_preserves_controls(tmp_path: Path) -> None:
    checker = load_checker()

    malformed_manifest = _add_valid_checksums(evidence())
    malformed_manifest["items"] = ["https://["]
    malformed_http = FakeHttp(http_payloads(malformed_manifest))
    checks, report = checker.evaluate_gate(
        gate_config(checker, tmp_path),
        http_client=malformed_http,
        database_client=FakeDatabase(database()),
        evidence_payload=malformed_manifest,
        now=NOW,
    )
    assert report["ok"] is False
    assert failed_names(checks) == {"evidence:no_surrogate_markers"}
    assert report["blockers"] == [
        {"check": "evidence:no_surrogate_markers", "detail": "paths=['$.items[0]']"}
    ]
    assert len(malformed_http.requested) == 10

    valid_manifest = _add_valid_checksums(evidence())
    valid_manifest["items"] = ["https://example.org"]
    valid_checks, valid_report = checker.evaluate_gate(
        gate_config(checker, tmp_path),
        http_client=FakeHttp(http_payloads(valid_manifest)),
        database_client=FakeDatabase(database()),
        evidence_payload=valid_manifest,
        now=NOW,
    )
    assert all(check.ok for check in valid_checks)
    assert valid_report["ok"] is True
    assert valid_report["blockers"] == []

    forbidden_manifest = _add_valid_checksums(evidence())
    forbidden_manifest["items"] = ["https://localhost"]
    forbidden_checks, forbidden_report = checker.evaluate_gate(
        gate_config(checker, tmp_path),
        http_client=FakeHttp(http_payloads(forbidden_manifest)),
        database_client=FakeDatabase(database()),
        evidence_payload=forbidden_manifest,
        now=NOW,
    )
    assert forbidden_report["ok"] is False
    assert failed_names(forbidden_checks) == {"evidence:no_surrogate_markers"}
    assert forbidden_report["blockers"] == [
        {"check": "evidence:no_surrogate_markers", "detail": "paths=['$.items[0]']"}
    ]


def test_gate_locates_nested_malformed_urls_without_leaking_secrets(tmp_path: Path) -> None:
    checker = load_checker()
    manifest = _add_valid_checksums(evidence())
    manifest["items"] = [
        {
            "nested": [
                "https://user:manifest-secret@[",
                "https://user:nfkc-secret@\uff03example.org",
            ]
        }
    ]
    http = FakeHttp(http_payloads(manifest))

    checks, report = checker.evaluate_gate(
        gate_config(checker, tmp_path),
        http_client=http,
        database_client=FakeDatabase(database()),
        evidence_payload=manifest,
        now=NOW,
    )

    serialized = json.dumps(report)
    assert report["ok"] is False
    assert failed_names(checks) == {"evidence:no_surrogate_markers"}
    assert report["blockers"] == [
        {
            "check": "evidence:no_surrogate_markers",
            "detail": "paths=['$.items[0].nested[0]', '$.items[0].nested[1]']",
        }
    ]
    assert "manifest-secret" not in serialized
    assert "nfkc-secret" not in serialized
    assert len(http.requested) == 10


def test_gate_rejects_malformed_urls_in_readiness_version_and_receipts(tmp_path: Path) -> None:
    checker = load_checker()
    manifest = _add_valid_checksums(evidence())
    manifest["runtime_receipts"]["forecastops"]["model_binding"]["artifact_uri"] = (
        "https://user:artifact-secret@["
    )
    manifest["runtime_receipts"]["sitescore"]["proof_path"] = (
        "https://user:proof-secret@\uff03example.org"
    )
    payloads = http_payloads(manifest)
    payloads["/readiness"]["details"]["data"]["nested"] = [
        "https://user:readiness-secret@["
    ]
    payloads["/platform/version"]["links"] = ["https://user:version-secret@["]
    operator_path = manifest["runtime_receipts"]["operator"]["proof_path"]
    payloads[operator_path]["receipt"]["nested"] = [
        "https://user:runtime-proof-secret@["
    ]

    checks, report = checker.evaluate_gate(
        gate_config(checker, tmp_path),
        http_client=FakeHttp(payloads),
        database_client=FakeDatabase(database()),
        evidence_payload=manifest,
        now=NOW,
    )

    serialized = json.dumps(report)
    by_name = {check.name: check for check in checks}
    failures = failed_names(checks)
    assert report["ok"] is False
    assert "api:readiness:no_surrogate_markers" in failures
    assert "$.details.data.nested[0]" in by_name["api:readiness:no_surrogate_markers"].detail
    assert by_name["api:readiness:status"].ok is True
    assert by_name["api:readiness:persistence"].ok is True
    assert "api:version:no_surrogate_markers" in failures
    assert "$.links[0]" in by_name["api:version:no_surrogate_markers"].detail
    assert by_name["api:release_sha"].ok is True
    assert "evidence:no_surrogate_markers" in failures
    assert "receipt:forecastops:no_surrogate_markers" in failures
    assert (
        "$.model_binding.artifact_uri"
        in by_name["receipt:forecastops:no_surrogate_markers"].detail
    )
    assert "receipt:forecastops:model_binding" in failures
    assert "artifactScheme=invalid" in by_name["receipt:forecastops:model_binding"].detail
    assert "receipt:sitescore:runtime_proof" in failures
    assert "receipt proof path" in by_name["receipt:sitescore:runtime_proof"].detail
    assert "receipt:operator:runtime_proof" in failures
    assert "paths=['$.receipt.nested[0]']" in by_name["receipt:operator:runtime_proof"].detail
    assert by_name["receipt:learninghub:model_binding"].ok is True
    assert by_name["receipt:learninghub:runtime_proof"].ok is True
    for secret in (
        "readiness-secret",
        "version-secret",
        "artifact-secret",
        "proof-secret",
        "runtime-proof-secret",
    ):
        assert secret not in serialized


def test_gate_rejects_artifact_uri_with_invalid_port(tmp_path: Path) -> None:
    checker = load_checker()
    manifest = _add_valid_checksums(evidence())
    manifest["runtime_receipts"]["forecastops"]["model_binding"]["artifact_uri"] = (
        "https://registry.internal:badport/model.bin"
    )

    checks, report = checker.evaluate_gate(
        gate_config(checker, tmp_path),
        http_client=FakeHttp(http_payloads(manifest)),
        database_client=FakeDatabase(database()),
        evidence_payload=manifest,
        now=NOW,
    )

    by_name = {check.name: check for check in checks}
    assert report["ok"] is False
    assert by_name["receipt:forecastops:model_binding"].ok is False
    assert "artifactScheme=invalid" in by_name["receipt:forecastops:model_binding"].detail
    assert by_name["receipt:learninghub:model_binding"].ok is True


@pytest.mark.parametrize(
    "bad_api_url",
    [
        "https://[",
        "https://user:cfg-api-secret@\uff03example.org",
        "https://oday-api.prod.alfloop.internal:badport",
    ],
)
def test_validate_config_rejects_malformed_api_url_without_leaking(
    tmp_path: Path, bad_api_url: str
) -> None:
    checker = load_checker()
    base = gate_config(checker, tmp_path)
    config = checker.GateConfig(**{**base.__dict__, "api_url": bad_api_url})

    checks = checker.validate_config(config)
    api_check = next(check for check in checks if check.name == "config:api_url")
    assert api_check.ok is False
    assert "cfg-api-secret" not in api_check.detail
    assert "API URL must be a credential-free HTTPS origin" == api_check.detail


@pytest.mark.parametrize(
    "bad_dsn",
    [
        "postgresql://oday_app:cfg-db-secret@[",
        "postgresql://oday_app:cfg-db-secret@\uff03postgres.internal/oday_plus",
        "postgresql://oday_app:cfg-db-secret@postgres.internal:badport/oday_plus",
    ],
)
def test_validate_config_rejects_malformed_postgres_dsn_without_leaking(
    tmp_path: Path, bad_dsn: str
) -> None:
    checker = load_checker()
    base = gate_config(checker, tmp_path)
    config = checker.GateConfig(**{**base.__dict__, "postgres_dsn": bad_dsn})

    checks = checker.validate_config(config)
    dsn_check = next(check for check in checks if check.name == "config:postgres_dsn")
    assert dsn_check.ok is False
    assert "cfg-db-secret" not in dsn_check.detail
    assert "live PostgreSQL DSN must use postgres:// or postgresql://" == dsn_check.detail


def test_cli_main_writes_full_report_and_exits_nonzero_on_malformed_nested_url(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    checker = load_checker()
    manifest = _add_valid_checksums(evidence())
    manifest["generated_at"] = datetime.now(UTC).isoformat()
    manifest["items"] = ["https://user:cli-secret@["]
    evidence_path = tmp_path / "evidence.json"
    evidence_path.write_text(json.dumps(manifest), encoding="utf-8")
    output_path = tmp_path / "report.json"

    class _PatchedHttp(FakeHttp):
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            super().__init__(http_payloads(manifest))

    class _PatchedDatabase(FakeDatabase):
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            super().__init__(database())

    monkeypatch.setattr(checker, "UrllibHttpEvidenceClient", _PatchedHttp)
    monkeypatch.setattr(checker, "PsycopgDatabaseEvidenceClient", _PatchedDatabase)
    monkeypatch.setenv(
        "ODP_LIVE_POSTGRES_DSN",
        "postgresql://oday_app:cli-db-secret@postgres.internal/oday_plus",
    )

    rc = checker.main(
        [
            "--api-url",
            API_URL,
            "--evidence",
            str(evidence_path),
            "--expected-sha",
            EXPECTED_SHA,
            "--output",
            str(output_path),
        ]
    )

    captured = capsys.readouterr()
    report_text = output_path.read_text(encoding="utf-8")
    report = json.loads(report_text)
    assert rc == 1
    assert report["ok"] is False
    assert "evidence:no_surrogate_markers" in {
        item["check"] for item in report["blockers"]
    }
    assert any(
        item["check"] == "evidence:no_surrogate_markers"
        and item["detail"] == "paths=['$.items[0]']"
        for item in report["blockers"]
    )
    assert "cli-secret" not in report_text
    assert "cli-secret" not in captured.out
    assert "cli-secret" not in captured.err
    assert "cli-db-secret" not in report_text


def test_cli_subprocess_rejects_malformed_config_urls_without_leaking(tmp_path: Path) -> None:
    evidence_path = tmp_path / "evidence.json"
    evidence_path.write_text("{}\n", encoding="utf-8")
    output = tmp_path / "report.json"
    env = os.environ.copy()
    env["ODP_LIVE_API_URL"] = "https://user:subproc-api-secret@\uff03example.org"
    env["ODP_LIVE_POSTGRES_DSN"] = "postgresql://oday_app:subproc-db-secret@["
    env["ODP_LIVE_DATA_EVIDENCE"] = str(evidence_path)
    env["ODP_LIVE_EXPECTED_SHA"] = EXPECTED_SHA

    result = subprocess.run(
        [sys.executable, str(CHECKER), "--output", str(output)],
        cwd=ROOT,
        env=env,
        check=False,
        capture_output=True,
        text=True,
    )

    report_text = output.read_text(encoding="utf-8")
    report = json.loads(report_text)
    assert result.returncode == 1
    assert "Traceback" not in result.stderr
    assert report["ok"] is False
    assert {item["check"] for item in report["blockers"]} >= {
        "config:api_url",
        "config:postgres_dsn",
    }
    assert "subproc-api-secret" not in report_text
    assert "subproc-api-secret" not in result.stdout
    assert "subproc-api-secret" not in result.stderr
    assert "subproc-db-secret" not in report_text
    assert "subproc-db-secret" not in result.stdout
    assert "subproc-db-secret" not in result.stderr


def test_cli_subprocess_reports_malformed_evidence_url_without_traceback(tmp_path: Path) -> None:
    manifest = _add_valid_checksums(evidence())
    manifest["items"] = ["https://user:subproc-item-secret@["]
    evidence_path = tmp_path / "evidence.json"
    evidence_path.write_text(json.dumps(manifest), encoding="utf-8")
    output = tmp_path / "report.json"
    env = os.environ.copy()
    env["ODP_LIVE_POSTGRES_DSN"] = (
        "postgresql://oday_app:subproc-db-secret@127.0.0.1:1/oday_plus?connect_timeout=1"
    )
    env["ODP_LIVE_EXPECTED_SHA"] = EXPECTED_SHA

    result = subprocess.run(
        [
            sys.executable,
            str(CHECKER),
            "--allow-http",
            "--api-url",
            "http://127.0.0.1:1",
            "--timeout",
            "1",
            "--evidence",
            str(evidence_path),
            "--output",
            str(output),
        ],
        cwd=ROOT,
        env=env,
        check=False,
        capture_output=True,
        text=True,
    )

    report_text = output.read_text(encoding="utf-8")
    report = json.loads(report_text)
    assert result.returncode == 1
    assert "Traceback" not in result.stderr
    assert report["ok"] is False
    assert any(
        item["check"] == "evidence:no_surrogate_markers"
        and item["detail"] == "paths=['$.items[0]']"
        for item in report["blockers"]
    )
    assert "subproc-db-secret" not in report_text
    assert "subproc-db-secret" not in result.stdout
    assert "subproc-db-secret" not in result.stderr
    assert "subproc-item-secret" not in report_text
    assert "subproc-item-secret" not in result.stdout
    assert "subproc-item-secret" not in result.stderr
