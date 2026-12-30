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
        {"check": "evidence:no_surrogate_markers", "detail": "paths=['$.<key:9>[0]']"}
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
        {"check": "evidence:no_surrogate_markers", "detail": "paths=['$.<key:9>[0]']"}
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
            "detail": "paths=['$.<key:9>[0].<key:0>[0]', '$.<key:9>[0].<key:0>[1]']",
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
    assert "$.details.data.<key:6>[0]" in by_name["api:readiness:no_surrogate_markers"].detail
    assert by_name["api:readiness:status"].ok is True
    assert by_name["api:readiness:persistence"].ok is True
    assert "api:version:no_surrogate_markers" in failures
    assert "$.<key:3>[0]" in by_name["api:version:no_surrogate_markers"].detail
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
    assert "paths=['$.receipt.<key:8>[0]']" in by_name["receipt:operator:runtime_proof"].detail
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
        and item["detail"] == "paths=['$.<key:9>[0]']"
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
        and item["detail"] == "paths=['$.<key:9>[0]']"
        for item in report["blockers"]
    )
    assert "subproc-db-secret" not in report_text
    assert "subproc-db-secret" not in result.stdout
    assert "subproc-db-secret" not in result.stderr
    assert "subproc-item-secret" not in report_text
    assert "subproc-item-secret" not in result.stdout
    assert "subproc-item-secret" not in result.stderr


MARKER = "human-marker-7f3"
MARKER_URL = f"https://user:{MARKER}@["


def _run_gate(
    checker: Any,
    tmp_path: Path,
    *,
    manifest: dict[str, Any] | None = None,
    payloads: dict[str, dict[str, Any]] | None = None,
    database_client: FakeDatabase | None = None,
    **config: Any,
) -> tuple[list[Any], dict[str, Any]]:
    manifest = manifest if manifest is not None else _add_valid_checksums(evidence())
    return checker.evaluate_gate(
        checker.GateConfig(**{**gate_config(checker, tmp_path).__dict__, **config}),
        http_client=FakeHttp(payloads if payloads is not None else http_payloads(manifest)),
        database_client=database_client or FakeDatabase(database()),
        evidence_payload=manifest,
        now=NOW,
    )


def _nodes(value: Any, path: tuple[Any, ...] = ()) -> list[tuple[Any, ...]]:
    """Paths of every node below the root."""
    children = (
        list(value.items())
        if isinstance(value, dict)
        else list(enumerate(value))
        if isinstance(value, list)
        else []
    )
    return [
        found
        for key, child in children
        for found in [(*path, key), *_nodes(child, (*path, key))]
    ]


def _at(value: Any, path: tuple[Any, ...]) -> Any:
    for key in path:
        value = value[key]
    return value


def _assert_no_marker(checks: list[Any], report: dict[str, Any]) -> None:
    assert MARKER not in json.dumps(report)
    assert all(MARKER not in check.name + check.detail for check in checks)


@pytest.mark.parametrize(
    "url",
    [
        "https://example.org:badport/resource",
        "https://example.org:65536/resource",
        "https://example.org:-1/resource",
        "//example.org:badport/resource",
        "postgresql://db1.internal:5432,db2.internal:badport/oday",
    ],
)
def test_gate_rejects_unusable_port_wherever_the_scanner_runs(tmp_path: Path, url: str) -> None:
    checker = load_checker()
    manifest = _add_valid_checksums(evidence())
    payloads = http_payloads(manifest)
    manifest["items"] = [url]
    payloads["/readiness"]["links"] = [url]
    payloads["/platform/version"]["links"] = [url]
    payloads[manifest["runtime_receipts"]["operator"]["proof_path"]]["links"] = [url]

    checks, report = _run_gate(checker, tmp_path, manifest=manifest, payloads=payloads)

    assert report["ok"] is False
    assert {item["check"]: item["detail"] for item in report["blockers"]} == {
        "evidence:no_surrogate_markers": "paths=['$.<key:9>[0]']",
        "api:readiness:no_surrogate_markers": "paths=['$.<key:3>[0]']",
        "api:version:no_surrogate_markers": "paths=['$.<key:3>[0]']",
        "receipt:operator:runtime_proof": "matched=False paths=['$.<key:1>[0]']",
    }
    assert len(checks) == len(_run_gate(checker, tmp_path)[0])


@pytest.mark.parametrize(
    "value",
    [
        "https://example.org:8443/resource",
        "https://example.org:65535",
        "https://[2001:db8::1]:8443/resource",
        "gs://oday-model-registry/avm/model.bin",
        "s3://arn:aws:s3:ap-east-1:123456789012:accesspoint/models/avm.bin",
        "postgresql://db1.internal:5432,db2.internal:5433/oday",
        "note: see [appendix] at 12:30",
    ],
)
def test_gate_keeps_accepting_ordinary_values(tmp_path: Path, value: str) -> None:
    checker = load_checker()
    manifest = _add_valid_checksums(evidence())
    manifest["items"] = [value]

    checks, report = _run_gate(checker, tmp_path, manifest=manifest)

    assert failed_names(checks) == set()
    assert report["ok"] is True


@pytest.mark.parametrize("marker", [MARKER, MARKER_URL])
@pytest.mark.parametrize("source", ["evidence", "readiness", "version", "proof", "database"])
def test_no_evidence_value_reaches_the_report(tmp_path: Path, source: str, marker: str) -> None:
    """Replace each node in turn: the gate still reports everything, without the text."""
    checker = load_checker()

    def inputs() -> tuple[dict[str, Any], dict[str, Any], dict[str, Any], Any]:
        manifest = _add_valid_checksums(evidence())
        payloads = http_payloads(manifest)
        rows = database()
        proof_path = manifest["runtime_receipts"]["forecastops"]["proof_path"]
        target = {
            "evidence": manifest,
            "readiness": payloads["/readiness"],
            "version": payloads["/platform/version"],
            "proof": payloads[proof_path],
            "database": rows,
        }[source]
        return manifest, payloads, rows, target

    # The other services and datasets run through the same loop bodies.
    repeated = {"sitescore", "avm", "netplan", "priceops", "adlift", "place", "transaction"}
    for path in _nodes(inputs()[3]):
        if repeated.intersection(path):
            continue
        manifest, payloads, rows, target = inputs()
        _at(target, path[:-1])[path[-1]] = marker
        checks, report = _run_gate(
            checker,
            tmp_path,
            manifest=manifest,
            payloads=payloads,
            database_client=FakeDatabase(rows),
        )
        _assert_no_marker(checks, report)
        names = {check.name for check in checks}
        # One bad value must not cut the report short.
        assert {"api:readiness:blockers", "api:release_sha"} <= names, path
        assert {"database:transaction:evidence_agrees"} <= names, path
        assert {"receipt:learninghub:runtime_proof"} <= names, path
        if marker == MARKER_URL and source != "database":
            assert report["ok"] is False, path


# Made-up credentials used as JSON keys. Most of them read like a field name.
UNTRUSTED_KEYS = {
    "letters": "HumanMarkerCredential",
    "snake": "human_marker_token",
    "digits": "humanmarker2026",
    "field_prefix": "status_human_marker",
    "field_case": "RELEASE_SHA",
    "hex": "c0ffee" * 6 + "c0ff",
    "uuid": "c0ffee00-0000-4000-8000-000000000009",
    "path": "x.y[0]",
    "unicode": "\u4eba\u5de5\u6a19\u8a18",
    "position": "<key:77>",
    "url": MARKER_URL,
}


def _current_inputs() -> tuple[dict[str, Any], dict[str, dict[str, Any]], dict[str, Any]]:
    """Accepted inputs whose timestamps are fresh for the CLI, which uses the real clock."""
    manifest = _add_valid_checksums(evidence())
    now = datetime.now(UTC).isoformat()
    manifest["generated_at"] = now
    for item in manifest["runtime_receipts"].values():
        item["occurred_at"] = now
    rows = database()
    for item in rows["datasets"].values():
        for field in ("finished_at", "latest_observed_at", "latest_projected_at"):
            item[field] = now
    return manifest, http_payloads(manifest), rows


def _run_cli(
    checker: Any,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    manifest: dict[str, Any],
    payloads: dict[str, dict[str, Any]],
    rows: dict[str, Any],
) -> tuple[int, str, str]:
    """Run the CLI offline; return its exit code, report text and console text."""
    evidence_path = tmp_path / "evidence.json"
    evidence_path.write_text(json.dumps(manifest), encoding="utf-8")
    output = tmp_path / "report.json"
    monkeypatch.setattr(
        checker, "UrllibHttpEvidenceClient", lambda *args, **kwargs: FakeHttp(payloads)
    )
    monkeypatch.setattr(
        checker, "PsycopgDatabaseEvidenceClient", lambda *args, **kwargs: FakeDatabase(rows)
    )
    monkeypatch.setenv("ODP_LIVE_POSTGRES_DSN", "postgresql://app:pw@db1:5432,db2:5433/oday")
    argv = ["--api-url", API_URL, "--evidence", str(evidence_path)]
    argv += ["--expected-sha", EXPECTED_SHA, "--output", str(output)]
    code = checker.main(argv)
    captured = capsys.readouterr()
    return code, output.read_text(encoding="utf-8"), captured.out + captured.err


@pytest.mark.parametrize("key", UNTRUSTED_KEYS.values(), ids=UNTRUSTED_KEYS.keys())
@pytest.mark.parametrize(
    ("source", "path", "located"),
    [
        ("evidence", (), {"evidence:no_surrogate_markers": "$"}),
        ("evidence", ("datasets",), {"evidence:no_surrogate_markers": "$.datasets"}),
        (
            "evidence",
            ("runtime_receipts", "avm", "model_binding"),
            {
                "evidence:no_surrogate_markers": "$.runtime_receipts.avm.model_binding",
                "receipt:avm:no_surrogate_markers": "$.model_binding",
            },
        ),
        ("readiness", (), {"api:readiness:no_surrogate_markers": "$"}),
        (
            "readiness",
            ("details", "data", "origin"),
            {"api:readiness:no_surrogate_markers": "$.details.data.origin"},
        ),
        ("version", (), {"api:version:no_surrogate_markers": "$"}),
        ("proof", (), {"receipt:operator:runtime_proof": "$"}),
        ("proof", ("receipt",), {"receipt:operator:runtime_proof": "$.receipt"}),
    ],
)
def test_untrusted_keys_are_located_by_position(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    source: str,
    path: tuple[str, ...],
    located: dict[str, str],
    key: str,
) -> None:
    """The object, the serialized report and the console name the position, never the key."""
    checker = load_checker()
    baseline = [check.name for check in _run_gate(checker, tmp_path)[0]]
    manifest, payloads, rows = _current_inputs()
    target = _at(
        {
            "evidence": manifest,
            "readiness": payloads["/readiness"],
            "version": payloads["/platform/version"],
            "proof": payloads[manifest["runtime_receipts"]["operator"]["proof_path"]],
        }[source],
        path,
    )
    position = len(target)
    target[key] = [{key: ["https://example.org", "https://["]}]
    expected = {
        name: f"paths=['{prefix}.<key:{position}>[0].<key:0>[1]']"
        for name, prefix in located.items()
    }

    checks, report = checker.evaluate_gate(
        gate_config(checker, tmp_path),
        http_client=FakeHttp(payloads),
        database_client=FakeDatabase(rows),
        evidence_payload=manifest,
    )
    code, text, console = _run_cli(
        checker, tmp_path, monkeypatch, capsys, manifest, payloads, rows
    )

    assert code == 1
    # Every later check still runs.
    assert [check.name for check in checks] == baseline
    for blockers in (report["blockers"], json.loads(text)["blockers"]):
        assert {item["check"] for item in blockers} == set(expected)
        for item in blockers:
            assert item["detail"].endswith(expected[item["check"]])
            assert f"- {item['check']}: {item['detail']}" in console
    shown = [part for check in checks for part in (check.name, check.detail)]
    for output in (*shown, json.dumps(report, ensure_ascii=False), text, console):
        assert key not in output
        assert json.dumps(key)[1:-1] not in output


def test_contract_fields_keep_their_names_in_paths() -> None:
    checker = load_checker()
    manifest = _add_valid_checksums(evidence())
    payloads = http_payloads(manifest)

    for payload in (manifest, *payloads.values()):
        for path in _nodes(payload):
            changed = deepcopy(payload)
            _at(changed, path[:-1])[path[-1]] = "https://["
            named = "".join(f"[{key}]" if isinstance(key, int) else f".{key}" for key in path)
            assert checker.find_surrogate_values(changed) == [f"${named}"]


def test_well_formed_identifiers_are_compared_not_repeated(tmp_path: Path) -> None:
    """A credential can have the shape of a commit SHA or a run UUID."""
    checker = load_checker()
    manifest = _add_valid_checksums(evidence())
    payloads = http_payloads(manifest)
    rows = database()
    manifest["release_sha"] = UNTRUSTED_KEYS["hex"]
    payloads["/platform/version"]["release_sha"] = UNTRUSTED_KEYS["hex"]
    rows["datasets"]["place"]["run_id"] = UNTRUSTED_KEYS["uuid"]

    checks, report = _run_gate(
        checker,
        tmp_path,
        manifest=manifest,
        payloads=payloads,
        database_client=FakeDatabase(rows),
    )

    assert {item["check"]: item["detail"] for item in report["blockers"]} == {
        "evidence:release_sha": "mismatch",
        "api:release_sha": "mismatch",
        "database:place:evidence_agrees": "mismatches=['run_id']",
    }
    assert "c0ffee" not in json.dumps(report)
    assert all("c0ffee" not in check.detail for check in checks)


def test_live_e2e_gate_checks_share_the_key_rule() -> None:
    name = "check_live_e2e_gate_key_rule"
    spec = importlib.util.spec_from_file_location(name, CHECKER.with_name("check_live_e2e_gate.py"))
    assert spec is not None and spec.loader is not None
    gate = importlib.util.module_from_spec(spec)
    sys.modules[name] = gate
    spec.loader.exec_module(gate)

    for key in UNTRUSTED_KEYS.values():
        checks: list[Any] = []
        payload = {"status": "ok", key: [{key: "https://["}]}
        gate._check_no_surrogate_markers(
            gate.HttpResponse(status=200, payload=payload), checks=checks
        )
        assert [(check.ok, check.detail) for check in checks] == [
            (False, "paths=['$.<key:1>[0].<key:0>']")
        ]


def test_exceptions_are_reported_without_credentials_or_proof_path(tmp_path: Path) -> None:
    checker = load_checker()
    manifest = _add_valid_checksums(evidence())
    payloads = http_payloads(manifest)
    manifest["runtime_receipts"]["operator"]["proof_path"] = f"/api/{MARKER}"
    del payloads["/readiness"]

    checks, report = _run_gate(
        checker,
        tmp_path,
        manifest=manifest,
        payloads=payloads,
        database_client=FakeDatabase(
            error=RuntimeError(f"password p%40{MARKER} / p@{MARKER} refused, see {MARKER_URL}")
        ),
        postgres_dsn=f"postgresql://app:p%40{MARKER}@postgres.internal/oday",
    )

    _assert_no_marker(checks, report)
    details = {item["check"]: item["detail"] for item in report["blockers"]}
    assert details["database:collect"].startswith("RuntimeError: password <redacted>")
    assert details["api:readiness"].endswith("for /readiness")
    assert details["receipt:operator:runtime_proof"].endswith("for <proof_path>")


def test_http_client_reports_a_path_the_transport_refuses() -> None:
    checker = load_checker()
    client = checker.UrllibHttpEvidenceClient(
        "http://127.0.0.1:1", timeout=1, correlation_id="corr-test"
    )

    with pytest.raises(RuntimeError, match="InvalidURL"):
        client.get_json("/api/not a path")


def test_out_of_range_timestamp_is_stale_not_fatal(tmp_path: Path) -> None:
    checker = load_checker()
    manifest = _add_valid_checksums(evidence())
    manifest["generated_at"] = "0001-01-01T00:00:00+14:00"

    checks, _ = _run_gate(checker, tmp_path, manifest=manifest)

    assert failed_names(checks) == {"evidence:freshness"}


MULTI_HOST_DSNS = [
    f"postgresql://app:pw@{hosts}/oday"
    for hosts in (
        "db1.internal:5432,db2.internal:5433",
        "db1.internal,db2.internal:5433",
        "db1.internal:,db2.internal",
        "[fd00::1]:5432,[fd00::2]:5433",
    )
]


def test_multi_host_dsn_samples_are_valid_libpq() -> None:
    conninfo = pytest.importorskip("psycopg.conninfo")
    for dsn in MULTI_HOST_DSNS:
        assert conninfo.conninfo_to_dict(dsn)["host"].count(",") == 1


@pytest.mark.parametrize("dsn", MULTI_HOST_DSNS)
def test_gate_accepts_multi_host_dsn(tmp_path: Path, dsn: str) -> None:
    checker = load_checker()

    checks, report = _run_gate(checker, tmp_path, postgres_dsn=dsn)

    assert failed_names(checks) == set()
    assert report["ok"] is True


@pytest.mark.parametrize(
    "hosts",
    [
        "db1.internal:5432,db2.internal:badport",
        "db1.internal:70000,db2.internal:5432",
        "db1.internal:0",
        "db1.internal:5432,",
        "db1.internal:5432,mock-db.internal:5432",
    ],
)
def test_multi_host_dsn_still_rejects_invalid_hosts(tmp_path: Path, hosts: str) -> None:
    checker = load_checker()

    checks, report = _run_gate(
        checker, tmp_path, postgres_dsn=f"postgresql://app:{MARKER}@{hosts}/oday"
    )

    assert failed_names(checks) == {"config:postgres_dsn"}
    _assert_no_marker(checks, report)


@pytest.mark.parametrize(
    ("artifact_uri", "label"),
    [
        ("\u00a0https://registry.internal/model.bin", "missing"),
        ("file:///models/model.bin", "file"),
        ("humanmarker:model.bin", "unsupported"),
    ],
)
def test_model_binding_rejects_unapproved_artifact_scheme(
    tmp_path: Path, artifact_uri: str, label: str
) -> None:
    checker = load_checker()
    manifest = _add_valid_checksums(evidence())
    manifest["runtime_receipts"]["avm"]["model_binding"]["artifact_uri"] = artifact_uri

    checks, report = _run_gate(checker, tmp_path, manifest=manifest)

    assert failed_names(checks) == {"receipt:avm:model_binding"}
    assert f"artifactScheme={label} " in report["blockers"][0]["detail"]


def test_cli_prints_and_writes_every_blocker_without_evidence_text(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    checker = load_checker()
    manifest, payloads, rows = _current_inputs()

    code, text, _ = _run_cli(checker, tmp_path, monkeypatch, capsys, manifest, payloads, rows)
    assert code == 0
    assert json.loads(text)["ok"] is True

    manifest["items"] = ["https://example.org:badport/resource"]
    manifest["runtime_receipts"]["forecastops"]["execution"]["engine"] = MARKER_URL
    payloads["/readiness"]["status"] = MARKER_URL
    payloads[manifest["runtime_receipts"]["operator"]["proof_path"]][MARKER_URL] = ["https://["]
    code, text, console = _run_cli(
        checker, tmp_path, monkeypatch, capsys, manifest, payloads, rows
    )
    assert code == 1

    report = json.loads(text)
    assert MARKER not in text + console
    assert {item["check"] for item in report["blockers"]} == {
        "evidence:no_surrogate_markers",
        "api:readiness:status",
        "api:readiness:no_surrogate_markers",
        "receipt:operator:runtime_proof",
        "receipt:forecastops:no_surrogate_markers",
    }
    for item in report["blockers"]:
        assert f"- {item['check']}: {item['detail']}" in console
