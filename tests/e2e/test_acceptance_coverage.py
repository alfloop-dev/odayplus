"""Executable acceptance registry and real-result receipt validation."""

from __future__ import annotations

import copy
import functools
import json
import os
import re
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

from delivery_toolchain.e2e import generate_product_e2e_receipt as receipt_generator
from delivery_toolchain.e2e.generate_product_e2e_receipt import main as generate_receipt_main
from delivery_toolchain.e2e.generate_product_e2e_receipt import run_pytest_stage
from delivery_toolchain.e2e.product_e2e_receipt import (
    CANONICAL_SPEC_INVENTORY,
    DELETED_SPEC_REFERENCES,
    E2E_SCENARIOS,
    EVIDENCE_COMMIT_ALLOWLIST,
    EXPECTED_PLAYWRIGHT_TEST_COUNT,
    PRODUCT_ENVIRONMENT,
    PRODUCT_RUNNER_STAGES,
    PYTEST_NODE_IDS,
    RAW_PLAYWRIGHT_PATH,
    RAW_PYTEST_PATH,
    RECEIPT_PATH,
    SCHEMA_VERSION,
    _counts_from_results,
    bind_scenarios,
    canonical_json_bytes,
    git_value,
    list_product_playwright_cases,
    normalize_repo_path,
    normalized_hash,
    parse_playwright_payload,
    parse_pytest_payload,
    read_json,
    seal_normalized,
    sha256_bytes,
    source_identity,
    validate_acceptance_scenarios_and_inventory,
    validate_evidence_proof_at_generation,
    validate_raw_artifact,
    validate_receipt_packet,
    verify_evidence_relationship,
)
from delivery_toolchain.e2e.record_playwright_results import main as record_playwright_main
from delivery_toolchain.e2e.run_python_e2e_tests import run_python_tests

ROOT = Path(__file__).resolve().parents[2]
_RENAME_BODY = "".join(f"harmless synthetic line {index}\n" for index in range(40))


def generate_receipt(repo: Path, **kwargs: Any) -> dict[str, Any]:
    """Seal a changed packet again; the generator itself never replaces a file."""
    (repo / RECEIPT_PATH).unlink(missing_ok=True)
    return receipt_generator.generate_receipt(repo, **kwargs)


def _counts(results: list[dict[str, Any]], runner: str) -> dict[str, int]:
    return _counts_from_results(results, include_specs=(runner == "playwright"))


def _artifact(
    runner: str,
    results: list[dict[str, Any]],
    *,
    source: dict[str, str] | None = None,
    payload: dict[str, Any] | None = None,
    exit_code: int = 0,
    integrity_errors: list[str] | None = None,
) -> dict[str, Any]:
    raw_payload = {"raw": runner} if payload is None else payload
    artifact: dict[str, Any] = {
        "schema_version": SCHEMA_VERSION,
        "runner": runner,
        "source": source or source_identity(ROOT),
        "run": {
            "command": f"run {runner}",
            "version": "test-version",
            "started_at": "2026-07-31T00:00:00Z",
            "ended_at": "2026-07-31T00:01:00Z",
            "exit_code": exit_code,
            "environment": {"name": "mutation", "project": "chromium"},
        },
        "payload": raw_payload,
        "payload_sha256": sha256_bytes(canonical_json_bytes(raw_payload)),
        "counts": _counts(results, runner),
        "results": results,
        "integrity_errors": integrity_errors or [],
    }
    return seal_normalized(artifact, "normalized_artifact_sha256")


def _write_packet_artifact(root: Path, runner: str, artifact: dict[str, Any]) -> str:
    relative = RAW_PLAYWRIGHT_PATH if runner == "playwright" else RAW_PYTEST_PATH
    path = root / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    raw = json.dumps(artifact, indent=2).encode()
    path.write_bytes(raw)
    return sha256_bytes(raw)


def _init_repo(path: Path) -> None:
    subprocess.run(["git", "init", "-q"], cwd=path, check=True)
    subprocess.run(
        ["git", "config", "user.email", "acceptance@example.invalid"],
        cwd=path,
        check=True,
    )
    subprocess.run(
        ["git", "config", "user.name", "Acceptance Test"],
        cwd=path,
        check=True,
    )


def _commit(path: Path, relative: str, content: str, message: str) -> None:
    target = path / relative
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(content, encoding="utf-8")
    subprocess.run(["git", "add", relative], cwd=path, check=True)
    subprocess.run(["git", "commit", "-qm", message], cwd=path, check=True)


def _clone_packet_repo(
    path: Path,
    *,
    source: Path | None = None,
    filtered_shared: bool = False,
) -> Path:
    if source is not None:
        # Local clones share immutable Git objects; each test still owns its refs,
        # index and mutable packet files without copying the full object database.
        subprocess.run(
            ["git", "clone", "-q", "--shared", str(source), str(path)],
            check=True,
        )
        return path

    origin = path / "origin" if filtered_shared else path
    origin.mkdir(parents=True, exist_ok=True)
    _init_repo(origin)
    _commit(origin, "product.py", _RENAME_BODY + "prior-only\n", "prior product revision")
    _commit(origin, "product.py", _RENAME_BODY, "tested source")
    repo = _filtered_shared_clone(origin, path) if filtered_shared else origin
    if filtered_shared:
        subprocess.run(
            ["git", "config", "user.email", "acceptance@example.invalid"],
            cwd=repo,
            check=True,
        )
        subprocess.run(
            ["git", "config", "user.name", "Acceptance Test"],
            cwd=repo,
            check=True,
        )

    tested_source = source_identity(repo)
    specs_by_file: dict[str, list[str]] = {
        spec_file: [] for spec_file in CANONICAL_SPEC_INVENTORY
    }
    for scenario in E2E_SCENARIOS:
        if scenario.is_manual:
            continue
        for ref in scenario.automation_refs:
            if ".spec.ts::" not in ref:
                continue
            spec_file, title = ref.split("::", 1)
            if title not in specs_by_file[spec_file]:
                specs_by_file[spec_file].append(title)
    for spec_file, titles in specs_by_file.items():
        if not titles:
            titles.append(f"canonical pass for {spec_file}")
    seeded = sum(len(titles) for titles in specs_by_file.values())
    first_file = CANONICAL_SPEC_INVENTORY[0]
    for index in range(EXPECTED_PLAYWRIGHT_TEST_COUNT - seeded):
        specs_by_file[first_file].append(f"synthetic pass {index}")
    pw_payload: dict[str, Any] = {
        "suites": [
            {
                "file": spec_file,
                "specs": [
                    {
                        "file": spec_file,
                        "title": title,
                        "tests": [
                            {
                                "status": "expected",
                                "expectedStatus": "passed",
                                "projectName": "chromium",
                                "results": [
                                    {
                                        "status": "passed",
                                        "duration": 1,
                                        "retry": 0,
                                    }
                                ],
                            }
                        ],
                    }
                    for title in titles
                ],
                "suites": [],
            }
            for spec_file, titles in specs_by_file.items()
        ],
        "stats": {
            "expected": EXPECTED_PLAYWRIGHT_TEST_COUNT,
            "skipped": 0,
            "unexpected": 0,
            "flaky": 0,
        },
    }
    pw_results, _pw_counts, pw_errors = parse_playwright_payload(pw_payload)
    _write_packet_artifact(
        repo,
        "playwright",
        _artifact(
            "playwright",
            pw_results,
            source=tested_source,
            payload=pw_payload,
            integrity_errors=pw_errors,
        ),
    )
    py_payload: dict[str, Any] = {
        "requested_node_ids": list(PYTEST_NODE_IDS),
        "phase_reports": {
            nodeid: [
                {"phase": phase, "outcome": "passed", "duration_seconds": 0.001}
                for phase in ("setup", "call", "teardown")
            ]
            for nodeid in PYTEST_NODE_IDS
        },
        "collection_errors": [],
        "runner_start_source": tested_source,
    }
    py_results, _py_counts, py_errors = parse_pytest_payload(
        py_payload, expected_source=tested_source
    )
    _write_packet_artifact(
        repo,
        "pytest",
        _artifact(
            "pytest",
            py_results,
            source=tested_source,
            payload=py_payload,
            integrity_errors=py_errors,
        ),
    )
    generate_receipt(repo)
    return repo


def _filtered_shared_clone(origin: Path, base: Path) -> Path:
    """Reach ``origin`` the way product CI does: blob:none partial, then --shared."""
    subprocess.run(["git", "config", "uploadpack.allowFilter", "true"], cwd=origin, check=True)
    partial = base / "partial"
    subprocess.run(
        ["git", "clone", "-q", "--filter=blob:none", f"file://{origin}", str(partial)],
        check=True,
    )
    shared = base / "shared"
    _clone_packet_repo(shared, source=partial)
    return shared


def _generation_proof(proof: dict[str, Any]) -> dict[str, Any]:
    """Extend a current-source proof with the raw paths a generation proof records."""
    return {**proof, "working_tree_paths": sorted({RAW_PLAYWRIGHT_PATH, RAW_PYTEST_PATH})}


def test_all_qa03_scenarios_are_registered_once_with_exact_refs() -> None:
    ids = [scenario.scenario_id for scenario in E2E_SCENARIOS]
    assert len(ids) == 16
    assert len(ids) == len(set(ids))
    for scenario in E2E_SCENARIOS:
        if scenario.priority == "P0":
            assert not scenario.is_manual
        for ref in scenario.automation_refs:
            assert not any(deleted in ref for deleted in DELETED_SPEC_REFERENCES)
            if not scenario.is_manual:
                assert ref.count("::") == 1
                assert ref.startswith("tests/")


def test_no_deleted_specs_referenced_and_inventory_consistent() -> None:
    assert validate_acceptance_scenarios_and_inventory(ROOT) == []


@pytest.mark.parametrize(
    "output,exit_code,expected_error",
    [
        ("Total: 130 tests in 18 files", 0, None),
        ("Total: 122 tests in 18 files", 0, "must be exactly 130 tests in 18 files"),
        ("Total: 125 tests in 18 files", 0, "must be exactly 130 tests in 18 files"),
        ("Total: 126 tests in 18 files", 0, "must be exactly 130 tests in 18 files"),
        ("Total: 128 tests in 18 files", 0, "must be exactly 130 tests in 18 files"),
        ("Total: 131 tests in 18 files", 0, "must be exactly 130 tests in 18 files"),
        ("Total: 129 tests in 17 files", 0, "must be exactly 130 tests in 18 files"),
        ("", 0, "no parseable total"),
        ("Total: 129 tests in 18 files", 1, "exited 1"),
    ],
)
def test_playwright_inventory_remains_exact_and_fail_closed(
    monkeypatch: pytest.MonkeyPatch,
    output: str,
    exit_code: int,
    expected_error: str | None,
) -> None:
    def list_tests(command: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        assert command == ["npx", "playwright", "test", "--list", "--project=chromium"]
        assert kwargs["cwd"] == ROOT
        return subprocess.CompletedProcess(command, exit_code, stdout=output, stderr="")

    monkeypatch.setattr(subprocess, "run", list_tests)
    errors = validate_acceptance_scenarios_and_inventory(ROOT)
    if expected_error is None:
        assert errors == []
    else:
        assert len(errors) == 1
        assert expected_error in errors[0]


@pytest.mark.parametrize(
    "status,exit_code",
    [
        ("failed", 1),
        ("skipped", 0),
        ("timedOut", 1),
        ("interrupted", 1),
        ("flaky", 0),
        ("malformed", 0),
    ],
)
def test_raw_runner_rejects_every_non_passing_terminal_status(status: str, exit_code: int) -> None:
    artifact = _artifact(
        "playwright",
        [
            {
                "test_id": "tests/e2e/example.spec.ts::exact title",
                "status": status,
            }
        ],
        exit_code=exit_code,
    )
    errors = validate_raw_artifact(artifact, "playwright")
    assert any("non-passing" in error for error in errors)


def test_raw_runner_rejects_zero_tests_and_contradictory_counts() -> None:
    artifact = _artifact("playwright", [])
    artifact["counts"]["passed"] = 107
    seal_normalized(artifact, "normalized_artifact_sha256")
    errors = validate_raw_artifact(artifact, "playwright")
    assert any("counts contradict" in error for error in errors)
    assert any("zero tests" in error for error in errors)


def test_playwright_payload_counts_unique_spec_files_and_exact_results() -> None:
    payload = {
        "suites": [
            {
                "file": "example.spec.ts",
                "specs": [
                    {
                        "file": "example.spec.ts",
                        "title": "first exact title",
                        "tests": [
                            {
                                "status": "expected",
                                "expectedStatus": "passed",
                                "projectName": "chromium",
                                "results": [
                                    {
                                        "status": "passed",
                                        "duration": 1,
                                        "retry": 0,
                                    }
                                ],
                            }
                        ],
                    },
                    {
                        "file": "example.spec.ts",
                        "title": "second exact title",
                        "tests": [
                            {
                                "status": "expected",
                                "expectedStatus": "passed",
                                "projectName": "chromium",
                                "results": [
                                    {
                                        "status": "passed",
                                        "duration": 1,
                                        "retry": 0,
                                    }
                                ],
                            }
                        ],
                    },
                ],
                "suites": [],
            }
        ],
        "stats": {"expected": 2, "skipped": 0, "unexpected": 0, "flaky": 0},
    }
    results, counts, errors = parse_playwright_payload(payload)
    assert errors == []
    assert counts["total_specs"] == 1
    assert counts["total_tests"] == 2
    assert results[0]["test_id"] == "tests/e2e/example.spec.ts::first exact title"


def test_playwright_payload_rejects_zero_suite_and_malformed_stats() -> None:
    _results, _counts, errors = parse_playwright_payload(
        {"suites": [], "stats": {"expected": "107"}}
    )
    assert any("zero suites" in error for error in errors)

    payload = {
        "suites": [
            {
                "file": "example.spec.ts",
                "specs": [
                    {
                        "title": "exact title",
                        "tests": [
                            {
                                "status": "expected",
                                "expectedStatus": "passed",
                                "projectName": "chromium",
                                "results": [{"status": "passed", "retry": 0}],
                            }
                        ],
                    }
                ],
                "suites": [],
            }
        ],
        "stats": {"expected": 107, "skipped": -1, "unexpected": 0, "flaky": 0},
    }
    _results, _counts, errors = parse_playwright_payload(payload)
    assert any("contradicts parsed count" in error for error in errors)
    assert any("must be a non-negative integer" in error for error in errors)


def test_raw_runner_rejects_duplicate_exact_id_and_tampered_hashes() -> None:
    result = {
        "test_id": "tests/e2e/example.spec.ts::exact title",
        "status": "passed",
    }
    artifact = _artifact("playwright", [result, result.copy()])
    artifact["payload"]["tampered"] = True
    errors = validate_raw_artifact(artifact, "playwright")
    assert any("normalized artifact hash mismatch" in error for error in errors)
    assert any("payload hash mismatch" in error for error in errors)
    assert any("duplicate normalized test ids" in error for error in errors)


def test_raw_playwright_reparses_self_consistently_resealed_payload() -> None:
    artifact = json.loads((ROOT / RAW_PLAYWRIGHT_PATH).read_text(encoding="utf-8"))
    payload = artifact["payload"]

    def fail_all_results(suite: dict[str, Any]) -> None:
        for spec in suite.get("specs", []):
            for test in spec.get("tests", []):
                for attempt in test.get("results", []):
                    attempt["status"] = "failed"
        for child in suite.get("suites", []):
            fail_all_results(child)

    for suite in payload["suites"]:
        fail_all_results(suite)
    payload["stats"].update({"expected": 0, "skipped": 0, "unexpected": 107, "flaky": 0})
    artifact["payload_sha256"] = sha256_bytes(canonical_json_bytes(payload))
    seal_normalized(artifact, "normalized_artifact_sha256")

    errors = validate_raw_artifact(artifact, "playwright")
    assert not any("hash mismatch" in error for error in errors)
    assert any("results do not exactly match parsed payload" in error for error in errors)
    assert any("counts do not exactly match parsed payload" in error for error in errors)


def test_raw_pytest_rejects_resealed_phase_outcome_contradiction() -> None:
    artifact = json.loads((ROOT / RAW_PYTEST_PATH).read_text(encoding="utf-8"))
    nodeid = PYTEST_NODE_IDS[0]
    call_report = next(
        report
        for report in artifact["payload"]["phase_reports"][nodeid]
        if report["phase"] == "call"
    )
    call_report["outcome"] = "failed"
    artifact["payload_sha256"] = sha256_bytes(
        canonical_json_bytes(artifact["payload"])
    )
    seal_normalized(artifact, "normalized_artifact_sha256")

    errors = validate_raw_artifact(artifact, "pytest")
    assert not any("hash mismatch" in error for error in errors)
    assert any("results do not exactly match parsed payload" in error for error in errors)
    assert any("counts do not exactly match parsed payload" in error for error in errors)


def test_raw_pytest_rejects_resealed_collection_error_contradiction() -> None:
    artifact = json.loads((ROOT / RAW_PYTEST_PATH).read_text(encoding="utf-8"))
    artifact["payload"]["collection_errors"].append("forged collection failure")
    artifact["payload_sha256"] = sha256_bytes(
        canonical_json_bytes(artifact["payload"])
    )
    seal_normalized(artifact, "normalized_artifact_sha256")

    errors = validate_raw_artifact(artifact, "pytest")
    assert not any("hash mismatch" in error for error in errors)
    assert any(
        "integrity_errors do not exactly match parsed payload" in error
        for error in errors
    )


def test_raw_pytest_rejects_resealed_requested_and_collected_id_drift() -> None:
    artifact = json.loads((ROOT / RAW_PYTEST_PATH).read_text(encoding="utf-8"))
    removed = next(
        nodeid
        for nodeid in reversed(artifact["payload"]["requested_node_ids"])
        if nodeid in PYTEST_NODE_IDS
    )
    artifact["payload"]["requested_node_ids"].remove(removed)
    artifact["payload"]["requested_node_ids"].append("tests/security/forged.py::test_forged")
    artifact["payload_sha256"] = sha256_bytes(
        canonical_json_bytes(artifact["payload"])
    )
    seal_normalized(artifact, "normalized_artifact_sha256")

    _results, _counts, payload_errors = parse_pytest_payload(
        artifact["payload"],
        expected_source=artifact["source"],
    )
    errors = validate_raw_artifact(artifact, "pytest")
    assert any("missing exact test ids: tests/security/forged.py::test_forged" in error for error in payload_errors)
    assert any(f"unexpected collected test ids: {removed}" in error for error in payload_errors)
    assert any(
        "integrity_errors do not exactly match parsed payload" in error
        for error in errors
    )


def test_raw_pytest_reproduces_and_rejects_three_inconsistencies_fixture() -> None:
    """Reproduce the three inconsistencies when stored summary contradicts raw payload."""
    artifact = json.loads((ROOT / RAW_PYTEST_PATH).read_text(encoding="utf-8"))
    # Tamper the stored results, counts, and integrity_errors relative to payload
    forged_results = [r for r in artifact["results"] if r["test_id"] != PYTEST_NODE_IDS[0]]
    artifact["results"] = forged_results
    artifact["counts"] = _counts(forged_results, "pytest")
    artifact["integrity_errors"] = ["forged discrepancy"]
    seal_normalized(artifact, "normalized_artifact_sha256")

    errors = validate_raw_artifact(artifact, "pytest", require_success=False)
    assert "raw pytest results do not exactly match parsed payload" in errors
    assert "raw pytest counts do not exactly match parsed payload" in errors
    assert "raw pytest integrity_errors do not exactly match parsed payload" in errors


def test_raw_pytest_positive_projection_and_validation() -> None:
    """Positive test: authentic pytest payload parses cleanly without errors."""
    artifact = json.loads((ROOT / RAW_PYTEST_PATH).read_text(encoding="utf-8"))
    results, counts, integrity_errors = parse_pytest_payload(
        artifact["payload"],
        expected_source=artifact["source"],
    )
    assert integrity_errors == []
    assert counts["total_tests"] == len(artifact["payload"]["requested_node_ids"])
    assert counts["passed"] == len(artifact["payload"]["requested_node_ids"])
    assert len(results) == len(artifact["payload"]["requested_node_ids"])
    assert all(r["status"] == "passed" for r in results)
    errors = validate_raw_artifact(artifact, "pytest", require_success=True)
    assert errors == []


@pytest.mark.parametrize(
    "started_at,ended_at,expected_error",
    [
        ("not-a-timestamp", "also-not-a-timestamp", "strict UTC timestamp"),
        (
            "2026-07-31T00:02:00Z",
            "2026-07-31T00:01:00Z",
            "precedes run.started_at",
        ),
        (
            "2026-07-31T00:00:00+00:00",
            "2026-07-31T00:01:00+00:00",
            "strict UTC timestamp",
        ),
    ],
)
def test_raw_runner_rejects_non_utc_or_reversed_run_times(
    started_at: str, ended_at: str, expected_error: str
) -> None:
    artifact = json.loads((ROOT / RAW_PYTEST_PATH).read_text(encoding="utf-8"))
    artifact["run"]["started_at"] = started_at
    artifact["run"]["ended_at"] = ended_at
    seal_normalized(artifact, "normalized_artifact_sha256")
    errors = validate_raw_artifact(artifact, "pytest")
    assert any(expected_error in error for error in errors)


def test_scenario_binding_requires_exact_id_not_substring() -> None:
    playwright = _artifact(
        "playwright",
        [
            {
                "test_id": (
                    "tests/e2e/operator-network-scoring.spec.ts::"
                    "SiteScore Lab renders GO/WAIT/REJECT scorecards with conditions and reasons EXTRA"
                ),
                "status": "passed",
            }
        ],
    )
    pytest_artifact = _artifact("pytest", [])
    _results, errors = bind_scenarios(
        {"playwright": playwright, "pytest": pytest_artifact},
        {"playwright": "a" * 64, "pytest": "b" * 64},
    )
    assert any("E2E-EXP-001 missing exact playwright result" in error for error in errors)


def test_receipt_rejects_missing_or_duplicate_scenario_results(tmp_path: Path) -> None:
    playwright = _artifact(
        "playwright",
        [
            {
                "test_id": "tests/e2e/example.spec.ts::exact title",
                "status": "passed",
            }
        ],
    )
    pytest_artifact = _artifact(
        "pytest",
        [
            {
                "test_id": "tests/security/example.py::test_exact",
                "status": "passed",
            }
        ],
    )
    pw_hash = _write_packet_artifact(tmp_path, "playwright", playwright)
    py_hash = _write_packet_artifact(tmp_path, "pytest", pytest_artifact)
    receipt: dict[str, Any] = {
        "schema_version": SCHEMA_VERSION,
        "tested_source": source_identity(ROOT),
        "artifacts": [
            {"runner": "playwright", "sha256": pw_hash},
            {"runner": "pytest", "sha256": py_hash},
        ],
        "runner_counts": {
            "playwright": playwright["counts"],
            "pytest": pytest_artifact["counts"],
        },
        "scenario_results": [
            {"scenario_id": "E2E-EXP-001"},
            {"scenario_id": "E2E-EXP-001"},
        ],
        "validation_errors": [],
        "exit_code": 0,
        "status": "passed",
    }
    seal_normalized(receipt, "normalized_receipt_sha256")
    receipt_path = tmp_path / RECEIPT_PATH
    receipt_path.write_text(json.dumps(receipt), encoding="utf-8")
    errors = validate_receipt_packet(tmp_path)
    assert any("missing or duplicate scenario results" in error for error in errors)


def test_receipt_recomputes_aggregate_counts_and_generation_proof(
    tmp_path: Path,
) -> None:
    _clone_packet_repo(tmp_path)
    assert validate_receipt_packet(tmp_path, allow_worktree_evidence=True) == []
    receipt_path = tmp_path / RECEIPT_PATH
    baseline = json.loads(receipt_path.read_text(encoding="utf-8"))

    forged_counts = copy.deepcopy(baseline)
    forged_counts["aggregate_counts"] = {
        **forged_counts["aggregate_counts"],
        "total_tests": 999,
        "passed": 999,
    }
    seal_normalized(forged_counts, "normalized_receipt_sha256")
    receipt_path.write_text(json.dumps(forged_counts), encoding="utf-8")
    errors = validate_receipt_packet(tmp_path, allow_worktree_evidence=True)
    assert any("aggregate_counts do not match" in error for error in errors)

    forged_proof = copy.deepcopy(baseline)
    forged_proof["evidence_proof_at_generation"]["relation"] = "forged"
    forged_proof["evidence_proof_at_generation"]["allowlist"] = []
    seal_normalized(forged_proof, "normalized_receipt_sha256")
    receipt_path.write_text(json.dumps(forged_proof), encoding="utf-8")
    errors = validate_receipt_packet(tmp_path, allow_worktree_evidence=True)
    assert any("does not exactly match recomputed" in error for error in errors)

    missing_raw_proof = copy.deepcopy(baseline)
    missing_raw_proof["evidence_proof_at_generation"]["working_tree_paths"] = []
    seal_normalized(missing_raw_proof, "normalized_receipt_sha256")
    receipt_path.write_text(json.dumps(missing_raw_proof), encoding="utf-8")
    errors = validate_receipt_packet(tmp_path, allow_worktree_evidence=True)
    assert any("both generated raw artifact paths" in error for error in errors)


def test_receipt_rejects_duplicate_extra_and_mispathed_reconciliations(
    tmp_path: Path,
) -> None:
    _clone_packet_repo(tmp_path)
    assert validate_receipt_packet(tmp_path, allow_worktree_evidence=True) == []
    receipt_path = tmp_path / RECEIPT_PATH
    baseline = json.loads(receipt_path.read_text(encoding="utf-8"))

    duplicate = copy.deepcopy(baseline)
    duplicate["artifacts"].append(copy.deepcopy(duplicate["artifacts"][0]))
    seal_normalized(duplicate, "normalized_receipt_sha256")
    receipt_path.write_text(json.dumps(duplicate), encoding="utf-8")
    errors = validate_receipt_packet(tmp_path, allow_worktree_evidence=True)
    assert any("each runner exactly once" in error for error in errors)

    extra = copy.deepcopy(baseline)
    extra["artifacts"].append({"runner": "extra", "path": "forged.json"})
    seal_normalized(extra, "normalized_receipt_sha256")
    receipt_path.write_text(json.dumps(extra), encoding="utf-8")
    errors = validate_receipt_packet(tmp_path, allow_worktree_evidence=True)
    assert any("each runner exactly once" in error for error in errors)

    mispathed = copy.deepcopy(baseline)
    mispathed["artifacts"][0]["path"] = RAW_PYTEST_PATH
    seal_normalized(mispathed, "normalized_receipt_sha256")
    receipt_path.write_text(json.dumps(mispathed), encoding="utf-8")
    errors = validate_receipt_packet(tmp_path, allow_worktree_evidence=True)
    assert any("playwright artifact path mismatch" in error for error in errors)


def test_evidence_only_child_is_allowed_but_source_change_is_rejected(
    tmp_path: Path,
) -> None:
    _init_repo(tmp_path)
    _commit(tmp_path, "source.py", "v1\n", "source")
    source = source_identity(tmp_path)
    _commit(
        tmp_path,
        RAW_PLAYWRIGHT_PATH,
        "{}\n",
        "evidence-only child",
    )
    proof, errors = verify_evidence_relationship(tmp_path, source, allow_worktree_evidence=False)
    assert errors == []
    assert proof["relation"] == "evidence_only_descendant"

    _commit(tmp_path, "source.py", "v2\n", "source changed after test")
    _proof, errors = verify_evidence_relationship(tmp_path, source, allow_worktree_evidence=False)
    assert any("non-evidence paths" in error for error in errors)


def test_intervening_source_change_is_rejected_even_if_reverted(tmp_path: Path) -> None:
    _init_repo(tmp_path)
    _commit(tmp_path, "source.py", "v1\n", "source")
    source = source_identity(tmp_path)
    _commit(tmp_path, "source.py", "v2\n", "intervening source change")
    _commit(tmp_path, "source.py", "v1\n", "revert source")
    _proof, errors = verify_evidence_relationship(tmp_path, source, allow_worktree_evidence=False)
    assert any("non-evidence paths" in error for error in errors)


def test_stale_or_mismatched_source_tree_is_rejected(tmp_path: Path) -> None:
    _init_repo(tmp_path)
    _commit(tmp_path, "source.py", "v1\n", "source")
    source = source_identity(tmp_path)
    source["tree_sha"] = "0" * 40
    _proof, errors = verify_evidence_relationship(tmp_path, source, allow_worktree_evidence=False)
    assert any("tested tree mismatch" in error for error in errors)


def _commit_rename(repo: Path, old: str, new: str, message: str) -> None:
    """Commit a similar-bodied move so default rename detection must read both blobs."""
    (repo / new).parent.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "mv", old, new], cwd=repo, check=True)
    (repo / new).write_text(_RENAME_BODY + "evidence revision\n", encoding="utf-8")
    subprocess.run(["git", "add", new], cwd=repo, check=True)
    subprocess.run(["git", "commit", "-qm", message], cwd=repo, check=True)


def test_evidence_git_reads_are_metadata_only_in_filtered_shared_clone(
    tmp_path: Path,
) -> None:
    origin = tmp_path / "origin"
    origin.mkdir()
    _init_repo(origin)
    _commit(origin, RAW_PLAYWRIGHT_PATH, _RENAME_BODY, "prior evidence")
    _commit(origin, "old_source.py", _RENAME_BODY, "prior source")
    old_blob = git_value(origin, "rev-parse", f"HEAD:{RAW_PLAYWRIGHT_PATH}")
    # The tested commit itself also moves a file, so reading it must stay metadata-only.
    _commit_rename(origin, "old_source.py", "source.py", "tested source")
    source = source_identity(origin)
    _commit_rename(origin, RAW_PLAYWRIGHT_PATH, RAW_PYTEST_PATH, "evidence-only rename")

    clone = _filtered_shared_clone(origin, tmp_path)

    # The fixture must really be the failing context, not a complete clone.
    missing_blob = subprocess.run(
        ["git", "cat-file", "-e", old_blob], cwd=clone, capture_output=True, check=False
    )
    assert missing_blob.returncode != 0
    rename_detecting_log = subprocess.run(
        ["git", "log", "--format=", "--name-only", f"{source['commit_sha']}..HEAD"],
        cwd=clone,
        capture_output=True,
        text=True,
        check=False,
    )
    assert rename_detecting_log.returncode == 128

    # Both literal names are read, and both readers agree on the same metadata.
    proof, errors = verify_evidence_relationship(clone, source, allow_worktree_evidence=False)
    assert errors == []
    assert proof["relation"] == "evidence_only_descendant"
    assert proof["intervening_touched_paths"] == sorted({RAW_PLAYWRIGHT_PATH, RAW_PYTEST_PATH})
    generation_proof = _generation_proof(proof)
    assert validate_evidence_proof_at_generation(clone, source, generation_proof) == []

    # Metadata-only reads keep the literal proof comparison exact.
    forged = copy.deepcopy(generation_proof)
    forged["intervening_touched_paths"] = [RAW_PYTEST_PATH]
    assert any(
        "does not exactly match recomputed" in error
        for error in validate_evidence_proof_at_generation(clone, source, forged)
    )

    # The separate tree and ancestry boundaries still hold in the same clone.
    wrong_tree = {**source, "tree_sha": "0" * 40}
    _proof, errors = verify_evidence_relationship(clone, wrong_tree, allow_worktree_evidence=False)
    assert any("tested tree mismatch" in error for error in errors)
    assert any(
        "tested source tree does not match" in error
        for error in validate_evidence_proof_at_generation(clone, wrong_tree, generation_proof)
    )
    head_before_source = {**generation_proof, "evidence_head_sha": source["commit_sha"]}
    assert any(
        "not an ancestor of evidence head" in error
        for error in validate_evidence_proof_at_generation(
            clone, source_identity(clone), head_before_source
        )
    )


def test_intervening_non_evidence_change_is_rejected_in_filtered_shared_clone(
    tmp_path: Path,
) -> None:
    origin = tmp_path / "origin"
    origin.mkdir()
    _init_repo(origin)
    _commit(origin, "source.py", _RENAME_BODY, "source")
    source = source_identity(origin)
    _commit(origin, "source.py", "changed after test\n", "intervening source change")
    _commit(origin, "source.py", _RENAME_BODY, "revert source")

    clone = _filtered_shared_clone(origin, tmp_path)

    proof, errors = verify_evidence_relationship(clone, source, allow_worktree_evidence=False)
    assert any("non-evidence paths: source.py" in error for error in errors)
    generation_proof = _generation_proof(proof)
    assert any(
        "intervening commits touch non-evidence paths: source.py" in error
        for error in validate_evidence_proof_at_generation(clone, source, generation_proof)
    )


@pytest.mark.parametrize("filtered_shared", [False, True], ids=["complete", "filtered-shared"])
def test_source_renamed_into_evidence_path_is_rejected_by_both_readers(
    tmp_path: Path,
    filtered_shared: bool,
) -> None:
    origin = tmp_path / "origin"
    origin.mkdir()
    _init_repo(origin)
    _commit(origin, "source.py", _RENAME_BODY, "source")
    source = source_identity(origin)
    _commit_rename(origin, "source.py", RAW_PYTEST_PATH, "hide source as evidence")

    repo = _filtered_shared_clone(origin, tmp_path) if filtered_shared else origin

    proof, errors = verify_evidence_relationship(repo, source, allow_worktree_evidence=False)
    assert proof["intervening_touched_paths"] == sorted({RAW_PYTEST_PATH, "source.py"})
    assert any("non-evidence paths: source.py" in error for error in errors)
    assert any(
        "intervening commits touch non-evidence paths: source.py" in error
        for error in validate_evidence_proof_at_generation(repo, source, _generation_proof(proof))
    )


def test_staged_source_rename_into_evidence_path_is_rejected(tmp_path: Path) -> None:
    _init_repo(tmp_path)
    _commit(tmp_path, "source.py", _RENAME_BODY, "source")
    source = source_identity(tmp_path)
    (tmp_path / RAW_PYTEST_PATH).parent.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "mv", "source.py", RAW_PYTEST_PATH], cwd=tmp_path, check=True)

    proof, errors = verify_evidence_relationship(tmp_path, source, allow_worktree_evidence=True)

    assert proof["working_tree_paths"] == sorted({RAW_PYTEST_PATH, "source.py"})
    assert any("working tree contains non-evidence changes: source.py" in e for e in errors)


def _create_two_evidence_branches(
    repo: Path, *, source: dict[str, str] | None = None
) -> dict[str, str]:
    if source is None:
        _commit(repo, "product.py", _RENAME_BODY, "tested source")
        source = source_identity(repo)
    subprocess.run(["git", "checkout", "-qb", "playwright-evidence", source["commit_sha"]], cwd=repo, check=True)
    _commit(repo, RAW_PLAYWRIGHT_PATH, _RENAME_BODY + "pw\n", "playwright evidence")
    subprocess.run(["git", "checkout", "-qb", "pytest-evidence", source["commit_sha"]], cwd=repo, check=True)
    _commit(repo, RAW_PYTEST_PATH, _RENAME_BODY + "py\n", "pytest evidence")
    return source


@pytest.mark.parametrize("filtered_shared", [False, True], ids=["complete", "filtered-shared"])
@pytest.mark.parametrize(
    "first_branch,second_branch",
    [
        ("playwright-evidence", "pytest-evidence"),
        ("pytest-evidence", "playwright-evidence"),
    ],
)
def test_ordinary_permitted_evidence_only_merge_is_accepted_by_both_validators(
    tmp_path: Path,
    filtered_shared: bool,
    first_branch: str,
    second_branch: str,
) -> None:
    origin = tmp_path / "origin"
    origin.mkdir()
    _init_repo(origin)
    _commit(
        origin,
        RAW_PLAYWRIGHT_PATH,
        _RENAME_BODY + "prior-only\n",
        "prior playwright evidence",
    )
    old_blob = git_value(origin, "rev-parse", f"HEAD:{RAW_PLAYWRIGHT_PATH}")
    source = _create_two_evidence_branches(origin)
    subprocess.run(["git", "checkout", "-q", first_branch], cwd=origin, check=True)
    subprocess.run(
        ["git", "merge", "--no-ff", "-qm", "clean evidence merge", second_branch],
        cwd=origin,
        check=True,
    )

    repo = _filtered_shared_clone(origin, tmp_path) if filtered_shared else origin
    if filtered_shared:
        missing_blob = subprocess.run(
            ["git", "cat-file", "-e", old_blob], cwd=repo, capture_output=True, check=False
        )
        assert missing_blob.returncode != 0

    proof, errors = verify_evidence_relationship(repo, source, allow_worktree_evidence=False)
    assert errors == []
    assert proof["relation"] == "evidence_only_descendant"
    assert proof["intervening_touched_paths"] == sorted({RAW_PLAYWRIGHT_PATH, RAW_PYTEST_PATH})
    assert validate_evidence_proof_at_generation(repo, source, _generation_proof(proof)) == []


@pytest.mark.parametrize("filtered_shared", [False, True], ids=["complete", "filtered-shared"])
@pytest.mark.parametrize(
    "source_is_second_parent",
    [False, True],
    ids=["source-first-parent", "source-second-parent"],
)
def test_tested_source_merged_as_either_parent_with_common_base_evidence_branch_is_accepted(
    tmp_path: Path,
    filtered_shared: bool,
    source_is_second_parent: bool,
) -> None:
    origin = tmp_path / "origin"
    origin.mkdir()
    _init_repo(origin)
    _commit(origin, "product.py", _RENAME_BODY + "v0\n", "common source")
    common = source_identity(origin)
    old_blob = git_value(origin, "rev-parse", "HEAD:product.py")

    subprocess.run(["git", "checkout", "-qb", "tested", common["commit_sha"]], cwd=origin, check=True)
    _commit(origin, "product.py", _RENAME_BODY + "v1\n", "tested product revision")
    source = source_identity(origin)

    subprocess.run(
        ["git", "checkout", "-qb", "evidence", common["commit_sha"]], cwd=origin, check=True
    )
    _commit(origin, RAW_PLAYWRIGHT_PATH, _RENAME_BODY + "pw\n", "allowed evidence")

    if source_is_second_parent:
        subprocess.run(
            ["git", "merge", "--no-ff", "-qm", "import tested source as second parent", "tested"],
            cwd=origin,
            check=True,
        )
    else:
        subprocess.run(["git", "checkout", "-q", "tested"], cwd=origin, check=True)
        subprocess.run(
            ["git", "merge", "--no-ff", "-qm", "merge allowed evidence as second parent", "evidence"],
            cwd=origin,
            check=True,
        )

    net_diff = git_value(origin, "diff", "--name-only", source["commit_sha"], "HEAD").splitlines()
    assert net_diff == [RAW_PLAYWRIGHT_PATH]

    repo = _filtered_shared_clone(origin, tmp_path) if filtered_shared else origin
    if filtered_shared:
        missing_blob = subprocess.run(
            ["git", "cat-file", "-e", old_blob], cwd=repo, capture_output=True, check=False
        )
        assert missing_blob.returncode != 0

    proof, errors = verify_evidence_relationship(repo, source, allow_worktree_evidence=False)
    assert errors == []
    assert proof["relation"] == "evidence_only_descendant"
    assert proof["intervening_touched_paths"] == [RAW_PLAYWRIGHT_PATH]
    assert validate_evidence_proof_at_generation(repo, source, _generation_proof(proof)) == []


@pytest.mark.parametrize(
    "source_is_second_parent",
    [False, True],
    ids=["source-first-parent", "source-second-parent"],
)
@pytest.mark.parametrize(
    "mutation_kind",
    [
        "non-source-side-edit",
        "merge-only-edit",
        "merge-reverts-to-common-base",
    ],
)
def test_common_base_merge_rejects_side_branch_and_merge_product_mutations(
    tmp_path: Path,
    source_is_second_parent: bool,
    mutation_kind: str,
) -> None:
    origin = tmp_path / "origin"
    origin.mkdir()
    _init_repo(origin)
    _commit(origin, "product.py", _RENAME_BODY + "v0\n", "common source")
    common = source_identity(origin)

    subprocess.run(["git", "checkout", "-qb", "tested", common["commit_sha"]], cwd=origin, check=True)
    _commit(origin, "product.py", _RENAME_BODY + "v1\n", "tested product revision")
    source = source_identity(origin)

    subprocess.run(
        ["git", "checkout", "-qb", "evidence", common["commit_sha"]], cwd=origin, check=True
    )
    _commit(origin, RAW_PLAYWRIGHT_PATH, _RENAME_BODY + "pw\n", "allowed evidence")
    if mutation_kind == "non-source-side-edit":
        _commit(origin, "product.py", "side branch product edit\n", "side branch product edit")

    first_branch = "evidence" if source_is_second_parent else "tested"
    second_branch = "tested" if source_is_second_parent else "evidence"
    subprocess.run(["git", "checkout", "-q", first_branch], cwd=origin, check=True)
    subprocess.run(
        ["git", "merge", "--no-commit", "--no-ff", second_branch],
        cwd=origin,
        check=mutation_kind != "non-source-side-edit",
    )
    if mutation_kind == "non-source-side-edit":
        # Even if the merge resolves product.py to the exact tested v1 tree,
        # the non-source side-branch product edit must still be rejected.
        (origin / "product.py").write_text(_RENAME_BODY + "v1\n", encoding="utf-8")
    elif mutation_kind == "merge-only-edit":
        (origin / "product.py").write_text("merge-only product edit\n", encoding="utf-8")
    else:
        (origin / "product.py").write_text(_RENAME_BODY + "v0\n", encoding="utf-8")
    subprocess.run(["git", "add", "product.py"], cwd=origin, check=True)
    subprocess.run(["git", "commit", "-qm", f"merge ({mutation_kind})"], cwd=origin, check=True)

    if mutation_kind == "non-source-side-edit":
        net_diff = git_value(
            origin, "diff", "--name-only", source["commit_sha"], "HEAD"
        ).splitlines()
        assert net_diff == [RAW_PLAYWRIGHT_PATH]

    repo = _filtered_shared_clone(origin, tmp_path)
    proof, errors = verify_evidence_relationship(repo, source, allow_worktree_evidence=False)
    assert proof["intervening_touched_paths"] == sorted({RAW_PLAYWRIGHT_PATH, "product.py"})
    assert any(
        "intervening commits touch non-evidence paths: product.py" in error for error in errors
    )
    generation_errors = validate_evidence_proof_at_generation(
        repo, source, _generation_proof(proof)
    )
    assert any(
        "intervening commits touch non-evidence paths: product.py" in error
        for error in generation_errors
    )


@pytest.mark.parametrize("filtered_shared", [False, True], ids=["complete", "filtered-shared"])
@pytest.mark.parametrize(
    "first_branch,second_branch",
    [
        ("playwright-evidence", "pytest-evidence"),
        ("pytest-evidence", "playwright-evidence"),
    ],
)
def test_merge_only_product_change_is_rejected_by_both_validators(
    tmp_path: Path,
    filtered_shared: bool,
    first_branch: str,
    second_branch: str,
) -> None:
    origin = tmp_path / "origin"
    origin.mkdir()
    _init_repo(origin)
    source = _create_two_evidence_branches(origin)
    subprocess.run(["git", "checkout", "-q", first_branch], cwd=origin, check=True)
    subprocess.run(
        ["git", "merge", "--no-commit", "--no-ff", second_branch],
        cwd=origin,
        check=True,
    )
    (origin / "product.py").write_text("mutated only in merge commit\n", encoding="utf-8")
    subprocess.run(["git", "add", "product.py"], cwd=origin, check=True)
    subprocess.run(["git", "commit", "-qm", "merge with product mutation"], cwd=origin, check=True)

    repo = _filtered_shared_clone(origin, tmp_path) if filtered_shared else origin

    proof, errors = verify_evidence_relationship(repo, source, allow_worktree_evidence=False)
    assert proof["intervening_touched_paths"] == sorted(
        {RAW_PLAYWRIGHT_PATH, RAW_PYTEST_PATH, "product.py"}
    )
    assert any(
        "intervening commits touch non-evidence paths: product.py" in error for error in errors
    )

    generation_proof = _generation_proof(proof)
    generation_errors = validate_evidence_proof_at_generation(repo, source, generation_proof)
    assert any(
        "intervening commits touch non-evidence paths: product.py" in error
        for error in generation_errors
    )

    # A forged generation proof that omits the merge-only product path is rejected on both counts.
    forged_generation_proof = {
        **generation_proof,
        "intervening_touched_paths": sorted({RAW_PLAYWRIGHT_PATH, RAW_PYTEST_PATH}),
    }
    forged_errors = validate_evidence_proof_at_generation(repo, source, forged_generation_proof)
    assert any(
        "intervening commits touch non-evidence paths: product.py" in error
        for error in forged_errors
    )
    assert any(
        "does not exactly match recomputed Git relationship" in error for error in forged_errors
    )


@pytest.mark.parametrize("filtered_shared", [False, True], ids=["complete", "filtered-shared"])
def test_receipt_packet_rejects_merge_only_product_mutation(
    tmp_path: Path,
    filtered_shared: bool,
) -> None:
    repo = _clone_packet_repo(tmp_path, filtered_shared=filtered_shared)
    if filtered_shared:
        old_blob = git_value(tmp_path / "origin", "rev-parse", "HEAD~1:product.py")
        missing_blob = subprocess.run(
            ["git", "cat-file", "-e", old_blob], cwd=repo, capture_output=True, check=False
        )
        assert missing_blob.returncode != 0
    assert validate_receipt_packet(repo, allow_worktree_evidence=True) == []

    receipt_path = repo / RECEIPT_PATH
    pw_bytes = (repo / RAW_PLAYWRIGHT_PATH).read_bytes()
    py_bytes = (repo / RAW_PYTEST_PATH).read_bytes()
    baseline = json.loads(receipt_path.read_text(encoding="utf-8"))

    _create_two_evidence_branches(repo, source=baseline["tested_source"])

    subprocess.run(["git", "checkout", "-q", "playwright-evidence"], cwd=repo, check=True)
    subprocess.run(
        ["git", "merge", "--no-commit", "--no-ff", "pytest-evidence"],
        cwd=repo,
        check=True,
    )
    (repo / RAW_PLAYWRIGHT_PATH).write_bytes(pw_bytes)
    (repo / RAW_PYTEST_PATH).write_bytes(py_bytes)
    (repo / "product.py").write_text("merge-only product change\n", encoding="utf-8")
    subprocess.run(
        ["git", "add", RAW_PLAYWRIGHT_PATH, RAW_PYTEST_PATH, "product.py"],
        cwd=repo,
        check=True,
    )
    subprocess.run(["git", "commit", "-qm", "merge adds product.py"], cwd=repo, check=True)

    forged = copy.deepcopy(baseline)
    forged["evidence_proof_at_generation"] = {
        **forged["evidence_proof_at_generation"],
        "evidence_head_sha": git_value(repo, "rev-parse", "HEAD"),
        "relation": "evidence_only_descendant",
        "intervening_touched_paths": sorted({RAW_PLAYWRIGHT_PATH, RAW_PYTEST_PATH}),
    }
    seal_normalized(forged, "normalized_receipt_sha256")
    receipt_path.write_text(json.dumps(forged, indent=2) + "\n", encoding="utf-8")

    errors = validate_receipt_packet(repo, allow_worktree_evidence=True)
    assert any("intervening commits touch non-evidence paths: product.py" in e for e in errors)
    assert any(
        "receipt evidence_proof_at_generation intervening commits touch non-evidence paths: product.py"
        in e
        for e in errors
    )
    assert any(
        "receipt evidence_proof_at_generation does not exactly match recomputed Git relationship"
        in e
        for e in errors
    )


@pytest.mark.parametrize("revert_in_merge", [False, True], ids=["revert-after-merge", "revert-in-merge"])
def test_merge_product_mutation_reverted_later_remains_rejected(
    tmp_path: Path,
    revert_in_merge: bool,
) -> None:
    origin = tmp_path / "origin"
    origin.mkdir()
    _init_repo(origin)
    source = _create_two_evidence_branches(origin)
    if revert_in_merge:
        _commit(origin, "product.py", "branch product mutation\n", "mutate product on branch")
        subprocess.run(["git", "checkout", "-q", "playwright-evidence"], cwd=origin, check=True)
        subprocess.run(
            ["git", "merge", "--no-commit", "--no-ff", "pytest-evidence"],
            cwd=origin,
            check=True,
        )
        (origin / "product.py").write_text(_RENAME_BODY, encoding="utf-8")
        subprocess.run(["git", "add", "product.py"], cwd=origin, check=True)
        subprocess.run(["git", "commit", "-qm", "merge reverts product.py"], cwd=origin, check=True)
    else:
        subprocess.run(["git", "checkout", "-q", "playwright-evidence"], cwd=origin, check=True)
        subprocess.run(
            ["git", "merge", "--no-commit", "--no-ff", "pytest-evidence"],
            cwd=origin,
            check=True,
        )
        (origin / "product.py").write_text("merge product mutation\n", encoding="utf-8")
        subprocess.run(["git", "add", "product.py"], cwd=origin, check=True)
        subprocess.run(["git", "commit", "-qm", "merge mutates product.py"], cwd=origin, check=True)
        _commit(origin, "product.py", _RENAME_BODY, "revert merge product mutation")

    # Net tree difference between tested source and HEAD has only the two evidence files.
    net_diff = git_value(origin, "diff", "--name-only", source["commit_sha"], "HEAD").splitlines()
    assert sorted(net_diff) == sorted({RAW_PLAYWRIGHT_PATH, RAW_PYTEST_PATH})

    clone = _filtered_shared_clone(origin, tmp_path)
    proof, errors = verify_evidence_relationship(clone, source, allow_worktree_evidence=False)
    assert "product.py" in proof["intervening_touched_paths"]
    assert any("intervening commits touch non-evidence paths: product.py" in e for e in errors)
    generation_errors = validate_evidence_proof_at_generation(
        clone, source, _generation_proof(proof)
    )
    assert any(
        "intervening commits touch non-evidence paths: product.py" in e
        for e in generation_errors
    )


def test_non_ancestor_and_invalid_sources_fail_closed_in_both_validators(
    tmp_path: Path,
) -> None:
    _init_repo(tmp_path)
    _commit(tmp_path, "product.py", "v1\n", "base")
    base = source_identity(tmp_path)

    subprocess.run(["git", "checkout", "-qb", "sibling", base["commit_sha"]], cwd=tmp_path, check=True)
    _commit(tmp_path, RAW_PLAYWRIGHT_PATH, "{}\n", "sibling commit")
    sibling = source_identity(tmp_path)

    subprocess.run(["git", "checkout", "-qb", "mainline", base["commit_sha"]], cwd=tmp_path, check=True)
    _commit(tmp_path, RAW_PYTEST_PATH, "{}\n", "mainline commit")
    head = source_identity(tmp_path)

    # Non-ancestor sibling source
    sibling_proof, sibling_errors = verify_evidence_relationship(
        tmp_path, sibling, allow_worktree_evidence=False
    )
    assert any("tested source is not an ancestor of evidence HEAD" in e for e in sibling_errors)
    assert any(
        "tested source is not an ancestor of evidence head" in e
        for e in validate_evidence_proof_at_generation(
            tmp_path, sibling, _generation_proof(sibling_proof)
        )
    )

    valid_proof, valid_errors = verify_evidence_relationship(
        tmp_path, base, allow_worktree_evidence=False
    )
    assert valid_errors == []
    valid_gen_proof = _generation_proof(valid_proof)

    # Malformed source identities (including ref name "HEAD" instead of a 40-hex SHA)
    for malformed_source in (
        {"commit_sha": "HEAD", "tree_sha": head["tree_sha"]},
        {"commit_sha": "not-a-sha", "tree_sha": head["tree_sha"]},
        {"commit_sha": head["commit_sha"], "tree_sha": "not-a-tree"},
    ):
        _p, rel_errors = verify_evidence_relationship(
            tmp_path, malformed_source, allow_worktree_evidence=False
        )
        assert rel_errors == ["tested source SHA/tree is malformed"]
        gen_errors = validate_evidence_proof_at_generation(
            tmp_path, malformed_source, valid_gen_proof
        )
        assert gen_errors == [
            "receipt evidence_proof_at_generation tested source SHA/tree is malformed"
        ]

    # Missing commit SHA and non-commit (tree) SHA passed as commit SHA
    for unresolvable_commit in ("f" * 40, head["tree_sha"]):
        unresolvable_source = {
            "commit_sha": unresolvable_commit,
            "tree_sha": head["tree_sha"],
        }
        _p, rel_errors = verify_evidence_relationship(
            tmp_path, unresolvable_source, allow_worktree_evidence=False
        )
        assert any("tested source commit cannot be resolved" in e for e in rel_errors)
        gen_errors = validate_evidence_proof_at_generation(
            tmp_path, unresolvable_source, valid_gen_proof
        )
        assert any("commit cannot be resolved" in e for e in gen_errors)


def test_dangerous_path_names_preserve_exact_literal_contract_in_merge_and_worktree(
    tmp_path: Path,
) -> None:
    _init_repo(tmp_path)
    source = _create_two_evidence_branches(tmp_path)
    trailing_space_spoof = f"{RAW_PLAYWRIGHT_PATH} "
    quoted_spoof = f'"{RAW_PYTEST_PATH}"'
    tab_and_quote_path = 'spaced\tand "quoted" product.py'

    subprocess.run(["git", "checkout", "-q", "playwright-evidence"], cwd=tmp_path, check=True)
    subprocess.run(
        ["git", "merge", "--no-commit", "--no-ff", "pytest-evidence"],
        cwd=tmp_path,
        check=True,
    )
    for dangerous in (trailing_space_spoof, quoted_spoof, tab_and_quote_path):
        target = tmp_path / dangerous
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text("spoof\n", encoding="utf-8")
        subprocess.run(["git", "add", "--", dangerous], cwd=tmp_path, check=True)
    subprocess.run(
        ["git", "commit", "-qm", "merge with dangerous literal paths"],
        cwd=tmp_path,
        check=True,
    )

    proof, errors = verify_evidence_relationship(
        tmp_path, source, allow_worktree_evidence=False
    )
    expected_touched = sorted(
        {
            RAW_PLAYWRIGHT_PATH,
            RAW_PYTEST_PATH,
            trailing_space_spoof,
            quoted_spoof,
            tab_and_quote_path,
        }
    )
    assert proof["intervening_touched_paths"] == expected_touched
    for dangerous in (trailing_space_spoof, quoted_spoof, tab_and_quote_path):
        assert any(dangerous in e for e in errors)

    generation_errors = validate_evidence_proof_at_generation(
        tmp_path, source, _generation_proof(proof)
    )
    for dangerous in (trailing_space_spoof, quoted_spoof, tab_and_quote_path):
        assert any(dangerous in e for e in generation_errors)

    # Also verify working-tree status preserves trailing-space and quoted paths literally.
    worktree_spoof = f"{RECEIPT_PATH} "
    worktree_target = tmp_path / worktree_spoof
    worktree_target.parent.mkdir(parents=True, exist_ok=True)
    worktree_target.write_text("untracked spoof\n", encoding="utf-8")
    wt_proof, wt_errors = verify_evidence_relationship(
        tmp_path, source_identity(tmp_path), allow_worktree_evidence=True
    )
    assert wt_proof["working_tree_paths"] == [worktree_spoof]
    assert any(
        f"working tree contains non-evidence changes: {worktree_spoof}" in e
        for e in wt_errors
    )


def test_python_runner_propagates_pytest_failure(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(pytest, "main", lambda *args, **kwargs: 1)
    status = run_python_tests(output_path=tmp_path / "raw_pytest_results.json")
    assert status != 0
    artifact = json.loads((tmp_path / "raw_pytest_results.json").read_text(encoding="utf-8"))
    assert artifact["run"]["exit_code"] == 1


def test_receipt_rejects_insufficient_or_mismatched_pytest_counts(
    tmp_path: Path,
) -> None:
    _clone_packet_repo(tmp_path)
    assert validate_receipt_packet(tmp_path, allow_worktree_evidence=True) == []
    py_path = tmp_path / RAW_PYTEST_PATH
    py_artifact = json.loads(py_path.read_text(encoding="utf-8"))
    # Forge pytest counts to not prove exact passes
    py_artifact["counts"]["total_tests"] = len(PYTEST_NODE_IDS) - 1
    py_artifact["counts"]["passed"] = len(PYTEST_NODE_IDS) - 1
    # Adjust results to match counts so validate_raw_artifact passes
    py_artifact["results"] = py_artifact["results"][:-1]
    py_artifact["payload"]["requested_node_ids"] = py_artifact["payload"]["requested_node_ids"][:-1]
    dropped_id = list(py_artifact["payload"]["phase_reports"].keys())[-1]
    del py_artifact["payload"]["phase_reports"][dropped_id]
    py_artifact["payload_sha256"] = sha256_bytes(canonical_json_bytes(py_artifact["payload"]))
    seal_normalized(py_artifact, "normalized_artifact_sha256")
    py_path.write_text(json.dumps(py_artifact, indent=2), encoding="utf-8")

    errors = validate_receipt_packet(tmp_path, allow_worktree_evidence=True)
    assert any("Pytest receipt counts do not prove" in error for error in errors)


def test_evidence_allowlist_is_explicit_and_narrow() -> None:
    assert EVIDENCE_COMMIT_ALLOWLIST == {
        RAW_PLAYWRIGHT_PATH,
        RAW_PYTEST_PATH,
        RECEIPT_PATH,
    }


def _single_playwright_payload(
    *,
    declared: Any = "expected",
    expected: Any = "passed",
    attempts: Any = None,
    project_name: Any = "chromium",
    stats: dict[str, Any] | None = None,
    top_errors: Any = None,
    include_errors: bool = False,
) -> dict[str, Any]:
    if attempts is None:
        attempts = [{"status": "passed", "duration": 1, "retry": 0}]
    payload: dict[str, Any] = {
        "suites": [
            {
                "file": "example.spec.ts",
                "specs": [
                    {
                        "file": "example.spec.ts",
                        "title": "single case",
                        "tests": [
                            {
                                "status": declared,
                                "expectedStatus": expected,
                                "projectName": project_name,
                                "results": attempts,
                            }
                        ],
                    }
                ],
                "suites": [],
            }
        ],
        "stats": stats or {"expected": 1, "skipped": 0, "unexpected": 0, "flaky": 0},
    }
    if include_errors or top_errors is not None:
        payload["errors"] = top_errors
    return payload


def _recorder_argv(
    payload_path: Path,
    output_path: Path,
    *,
    exit_code: int = 0,
    source: dict[str, str] | None = None,
) -> list[str]:
    identity = source or source_identity(ROOT)
    return [
        "--payload",
        str(payload_path),
        "--output",
        str(output_path),
        "--source-sha",
        identity["commit_sha"],
        "--tree-sha",
        identity["tree_sha"],
        "--command",
        "npx playwright test --project=chromium",
        "--version",
        "1.61.1",
        "--started-at",
        "2026-12-28T00:00:00Z",
        "--ended-at",
        "2026-12-28T00:00:05Z",
        "--exit-code",
        str(exit_code),
    ]


@pytest.mark.parametrize(
    "attempt_status,expected_fragment",
    [
        ({"status": "passed"}, "attempt 0 status must be a string, got dict"),
        (["passed"], "attempt 0 status must be a string, got list"),
        (None, "attempt 0 status is missing"),
        (True, "attempt 0 status must be a string, got bool"),
        (1, "attempt 0 status must be a string, got int"),
        ("unknown", "attempt 0 has unknown status 'unknown'"),
    ],
)
def test_playwright_payload_rejects_non_string_and_unknown_attempt_status(
    attempt_status: Any,
    expected_fragment: str,
) -> None:
    payload = _single_playwright_payload(
        attempts=[{"status": attempt_status, "duration": 1, "retry": 0}],
        stats={"expected": 0, "skipped": 0, "unexpected": 1, "flaky": 0},
    )
    results, counts, errors = parse_playwright_payload(payload)
    assert len(results) == 1
    assert results[0]["status"] == "malformed"
    assert counts["malformed"] == 1
    assert counts["passed"] == 0
    assert any(
        "tests/e2e/example.spec.ts::single case" in error and expected_fragment in error
        for error in errors
    )


def test_playwright_payload_rejects_malformed_second_attempt_status() -> None:
    for bad_status, expected_type in (({"nested": "passed"}, "dict"), (["passed"], "list")):
        payload = _single_playwright_payload(
            declared="flaky",
            expected="passed",
            attempts=[
                {"status": "failed", "duration": 1, "retry": 0},
                {"status": bad_status, "duration": 1, "retry": 1},
            ],
            stats={"expected": 0, "skipped": 0, "unexpected": 1, "flaky": 0},
        )
        results, counts, errors = parse_playwright_payload(payload)
        assert results[0]["status"] == "malformed"
        assert counts["malformed"] == 1
        assert any(
            f"attempt 1 status must be a string, got {expected_type}" in error
            for error in errors
        )


@pytest.mark.parametrize(
    "field,value,expected_fragment",
    [
        ("status", {"x": 1}, "test status must be a string, got dict"),
        ("status", ["expected"], "test status must be a string, got list"),
        ("status", None, "test status is missing"),
        ("status", "weird", "test has unknown declared status 'weird'"),
        ("expectedStatus", {"x": 1}, "test expectedStatus must be a string, got dict"),
        ("expectedStatus", ["passed"], "test expectedStatus must be a string, got list"),
        ("expectedStatus", None, "test expectedStatus is missing"),
        ("expectedStatus", "weird", "test has unknown expectedStatus 'weird'"),
    ],
)
def test_playwright_payload_rejects_malformed_declared_and_expected_status(
    field: str,
    value: Any,
    expected_fragment: str,
) -> None:
    kwargs: dict[str, Any] = {
        "stats": {"expected": 0, "skipped": 0, "unexpected": 1, "flaky": 0}
    }
    if field == "status":
        kwargs["declared"] = value
    else:
        kwargs["expected"] = value
    payload = _single_playwright_payload(**kwargs)
    results, counts, errors = parse_playwright_payload(payload)
    assert results[0]["status"] == "malformed"
    assert counts["malformed"] == 1
    assert any(
        "tests/e2e/example.spec.ts::single case" in error and expected_fragment in error
        for error in errors
    )


@pytest.mark.parametrize(
    "attempt_errors,expected_fragment",
    [
        ([{"message": "late assertion"}], "attempt 0 passed with non-empty errors"),
        ({"message": "not a list"}, "attempt 0 errors must be a list, got dict"),
    ],
)
def test_playwright_payload_rejects_passed_attempt_with_errors(
    attempt_errors: Any,
    expected_fragment: str,
) -> None:
    payload = _single_playwright_payload(
        attempts=[{"status": "passed", "duration": 1, "retry": 0, "errors": attempt_errors}],
        stats={"expected": 0, "skipped": 0, "unexpected": 1, "flaky": 0},
    )
    results, counts, errors = parse_playwright_payload(payload)
    assert results[0]["status"] == "malformed"
    assert counts["malformed"] == 1
    assert any(expected_fragment in error for error in errors)


@pytest.mark.parametrize(
    "declared,expected,attempt_statuses",
    [
        ("expected", "passed", ["failed"]),
        ("expected", "passed", ["skipped"]),
        ("expected", "passed", ["failed", "passed"]),
        ("skipped", "skipped", ["passed"]),
        ("unexpected", "passed", ["passed"]),
        ("flaky", "passed", ["passed"]),
        ("flaky", "passed", ["failed", "failed"]),
        ("unexpected", "passed", ["interrupted"]),
        ("expected", "passed", ["interrupted"]),
    ],
)
def test_playwright_payload_rejects_contradictory_status_combinations(
    declared: str,
    expected: str,
    attempt_statuses: list[str],
) -> None:
    payload = _single_playwright_payload(
        declared=declared,
        expected=expected,
        attempts=[
            {"status": status, "duration": 1, "retry": idx}
            for idx, status in enumerate(attempt_statuses)
        ],
        stats={"expected": 0, "skipped": 0, "unexpected": 1, "flaky": 0},
    )
    results, counts, errors = parse_playwright_payload(payload)
    assert results[0]["status"] == "malformed"
    assert counts["malformed"] == 1
    assert any("contradictory status" in error for error in errors)


def test_playwright_payload_rejects_non_string_metadata_and_bool_stats() -> None:
    payload: dict[str, Any] = {
        "suites": [
            {
                "file": ["bad-suite-file"],
                "specs": [
                    {
                        "file": {"bad": "spec-file"},
                        "title": ["bad-title"],
                        "tests": [
                            {
                                "status": "expected",
                                "expectedStatus": "passed",
                                "projectName": "chromium",
                                "results": [{"status": "passed", "retry": 0}],
                            }
                        ],
                    }
                ],
                "suites": [],
            }
        ],
        "stats": {"expected": True, "skipped": False, "unexpected": 0, "flaky": 0},
    }
    _results, _counts, errors = parse_playwright_payload(payload)
    assert any("Playwright suite file must be a string, got list" in e for e in errors)
    assert any("Playwright spec file must be a string, got dict" in e for e in errors)
    assert any("Playwright spec title must be a string, got list" in e for e in errors)
    assert any("Playwright stats.expected must be a non-negative integer" in e for e in errors)
    assert any("Playwright stats.skipped must be a non-negative integer" in e for e in errors)

    bad_project = _single_playwright_payload(project_name={"name": "chromium"})
    _r2, _c2, errors2 = parse_playwright_payload(bad_project)
    assert any("test projectName must be a string, got dict" in e for e in errors2)


def test_playwright_top_level_errors_block_valid_passing_receipt(tmp_path: Path) -> None:
    payload = _single_playwright_payload(
        top_errors=[{"message": "globalTeardown failed"}],
        include_errors=True,
    )
    results, counts, errors = parse_playwright_payload(payload)
    assert counts["passed"] == 1
    assert any("Playwright top-level error [0]: globalTeardown failed" in e for e in errors)
    artifact = _artifact("playwright", results, payload=payload, integrity_errors=errors)
    assert any("carries integrity errors" in e for e in validate_raw_artifact(artifact, "playwright"))

    # Full packet test: even when integrity_errors is stripped and resealed, receipt fails.
    repo = _clone_packet_repo(tmp_path)
    pw_path = repo / RAW_PLAYWRIGHT_PATH
    pw_artifact = json.loads(pw_path.read_text(encoding="utf-8"))
    pw_artifact["payload"]["errors"] = [{"message": "globalTeardown failed"}]
    pw_artifact["payload_sha256"] = sha256_bytes(canonical_json_bytes(pw_artifact["payload"]))
    pw_artifact["integrity_errors"] = []
    seal_normalized(pw_artifact, "normalized_artifact_sha256")
    pw_path.write_text(json.dumps(pw_artifact, indent=2) + "\n", encoding="utf-8")

    receipt = generate_receipt(repo)
    assert receipt["status"] == "failed"
    assert receipt["exit_code"] == 1
    packet_errors = validate_receipt_packet(repo, allow_worktree_evidence=True)
    assert any(
        "integrity_errors do not exactly match parsed payload" in e for e in packet_errors
    )

    # Now store the real integrity_errors: still cannot produce a passing receipt.
    pw_results, pw_counts, pw_errors = parse_playwright_payload(pw_artifact["payload"])
    pw_artifact["results"] = pw_results
    pw_artifact["counts"] = pw_counts
    pw_artifact["integrity_errors"] = pw_errors
    seal_normalized(pw_artifact, "normalized_artifact_sha256")
    pw_path.write_text(json.dumps(pw_artifact, indent=2) + "\n", encoding="utf-8")

    receipt2 = generate_receipt(repo)
    assert receipt2["status"] == "failed"
    assert receipt2["exit_code"] == 1
    packet_errors2 = validate_receipt_packet(repo, allow_worktree_evidence=True)
    assert any("carries integrity errors" in e for e in packet_errors2)


@pytest.mark.parametrize("bad_errors,expected_type", [({"msg": "boom"}, "dict"), ("boom", "str"), (42, "int")])
def test_playwright_top_level_non_list_errors_rejected(
    bad_errors: Any, expected_type: str
) -> None:
    payload = _single_playwright_payload(top_errors=bad_errors, include_errors=True)
    _results, _counts, errors = parse_playwright_payload(payload)
    assert any(
        f"Playwright payload errors must be a list, got {expected_type}" in e
        for e in errors
    )


def test_playwright_empty_suites_still_reports_top_level_errors() -> None:
    payload = {
        "suites": [],
        "errors": [{"value": "globalSetup crashed"}],
        "stats": {"expected": 0, "skipped": 0, "unexpected": 0, "flaky": 0},
    }
    _results, _counts, errors = parse_playwright_payload(payload)
    assert any("zero suites" in e for e in errors)
    assert any("Playwright top-level error [0]: globalSetup crashed" in e for e in errors)


@pytest.mark.parametrize(
    "declared,expected,attempt_statuses,expected_result,expected_stats",
    [
        ("expected", "passed", ["passed"], "passed", {"expected": 1, "skipped": 0, "unexpected": 0, "flaky": 0}),
        ("skipped", "skipped", ["skipped"], "skipped", {"expected": 0, "skipped": 1, "unexpected": 0, "flaky": 0}),
        ("skipped", "passed", ["skipped"], "skipped", {"expected": 0, "skipped": 1, "unexpected": 0, "flaky": 0}),
        ("flaky", "passed", ["failed", "passed"], "flaky", {"expected": 0, "skipped": 0, "unexpected": 0, "flaky": 1}),
        ("unexpected", "passed", ["failed"], "failed", {"expected": 0, "skipped": 0, "unexpected": 1, "flaky": 0}),
        ("unexpected", "passed", ["failed", "failed"], "failed", {"expected": 0, "skipped": 0, "unexpected": 1, "flaky": 0}),
        ("unexpected", "passed", ["timedOut"], "timedOut", {"expected": 0, "skipped": 0, "unexpected": 1, "flaky": 0}),
        ("unexpected", "passed", ["failed", "timedOut"], "timedOut", {"expected": 0, "skipped": 0, "unexpected": 1, "flaky": 0}),
        # Shapes below are what Playwright 1.61.1 itself writes: an interrupted test is
        # declared "skipped", and test.fail() / serial-group retries are "expected".
        ("skipped", "passed", ["interrupted"], "interrupted", {"expected": 0, "skipped": 1, "unexpected": 0, "flaky": 0}),
        ("unexpected", "passed", ["failed", "interrupted"], "interrupted", {"expected": 0, "skipped": 0, "unexpected": 1, "flaky": 0}),
        ("expected", "failed", ["failed"], "failed", {"expected": 1, "skipped": 0, "unexpected": 0, "flaky": 0}),
        ("unexpected", "failed", ["passed"], "failed", {"expected": 0, "skipped": 0, "unexpected": 1, "flaky": 0}),
        ("expected", "passed", ["passed", "passed"], "flaky", {"expected": 1, "skipped": 0, "unexpected": 0, "flaky": 0}),
        ("flaky", "skipped", ["failed", "skipped"], "flaky", {"expected": 0, "skipped": 0, "unexpected": 0, "flaky": 1}),
    ],
)
def test_playwright_payload_valid_status_matrix(
    tmp_path: Path,
    declared: str,
    expected: str,
    attempt_statuses: list[str],
    expected_result: str,
    expected_stats: dict[str, int],
) -> None:
    payload = _single_playwright_payload(
        declared=declared,
        expected=expected,
        attempts=[
            {"status": status, "duration": 1, "retry": idx}
            for idx, status in enumerate(attempt_statuses)
        ],
        stats=expected_stats,
    )
    spec = payload["suites"][0]["specs"][0]
    # Playwright writes ok=false only for "unexpected"; older inputs omit the field.
    real_ok = declared != "unexpected"
    for ok_field in ({}, {"ok": real_ok}):
        spec.pop("ok", None)
        spec.update(ok_field)
        results, counts, errors = parse_playwright_payload(payload)
        assert errors == []
        assert len(results) == 1
        assert results[0]["status"] == expected_result
        assert counts["total_tests"] == 1

    # The recorder applies the same reading over an earlier green artifact, even
    # when the runner itself claims exit 0.
    source = {"commit_sha": "a" * 40, "tree_sha": "b" * 40}
    payload_path = tmp_path / "payload.json"
    output_path = tmp_path / "raw_playwright_results.json"
    argv = _recorder_argv(payload_path, output_path, source=source)
    payload_path.write_text(json.dumps(_single_playwright_payload()), encoding="utf-8")
    assert record_playwright_main(argv) == 0
    payload_path.write_text(json.dumps(payload), encoding="utf-8")
    assert record_playwright_main(argv) == (0 if expected_result == "passed" else 1)
    artifact = json.loads(output_path.read_text(encoding="utf-8"))
    assert [item["status"] for item in artifact["results"]] == [expected_result]
    assert artifact["integrity_errors"] == []

    spec["ok"] = not real_ok
    assert parse_playwright_payload(payload)[2] == [
        "tests/e2e/example.spec.ts::single case: "
        f"spec ok={not real_ok} contradicts test statuses [{declared!r}]"
    ]


@pytest.mark.parametrize(
    "bad_ok,expected_type",
    [(None, "NoneType"), ("true", "str"), (1, "int"), (0, "int"), ([True], "list"), ({}, "dict")],
)
def test_playwright_payload_rejects_non_boolean_spec_ok(bad_ok: Any, expected_type: str) -> None:
    payload = _single_playwright_payload()
    payload["suites"][0]["specs"][0]["ok"] = bad_ok
    assert parse_playwright_payload(payload)[2] == [
        "tests/e2e/example.spec.ts::single case: "
        f"spec ok must be a boolean, got {expected_type}"
    ]


def test_playwright_spec_ok_is_checked_against_every_test_in_the_spec() -> None:
    payload = _single_playwright_payload(
        stats={"expected": 1, "skipped": 0, "unexpected": 0, "flaky": 0}
    )
    spec = payload["suites"][0]["specs"][0]
    second = copy.deepcopy(spec["tests"][0])
    second.update(status="unexpected", projectName="firefox")
    second["results"][0]["status"] = "failed"
    spec["tests"].append(second)

    contradiction = "contradicts test statuses ['expected', 'unexpected']"
    spec["ok"] = True
    assert any(f"spec ok=True {contradiction}" in e for e in parse_playwright_payload(payload)[2])
    spec["ok"] = False
    errors = parse_playwright_payload(payload)[2]
    assert not any("spec ok" in e for e in errors)
    # A second project result for one test id stays rejected on its own.
    assert any("duplicate normalized Playwright test id" in e for e in errors)

    # An unreadable status is reported once, by the status check itself.
    second["status"] = ["unexpected"]
    spec["tests"] = [second]
    errors = parse_playwright_payload(payload)[2]
    assert any("test status must be a string, got list" in e for e in errors)
    assert not any("spec ok" in e for e in errors)


def test_sibling_validators_handle_unhashable_types_without_crashing(tmp_path: Path) -> None:
    # _counts_from_results with non-dict and unhashable fields
    counts = _counts_from_results(
        [
            "not-a-dict",
            {"test_id": ["unhashable"], "status": {"unhashable": True}},
            {"test_id": "tests/e2e/a.spec.ts::ok", "status": "passed"},
        ],
        include_specs=True,
    )
    assert counts["total_tests"] == 3
    assert counts["total_specs"] == 1
    assert counts["passed"] == 1
    assert counts["malformed"] == 2

    # parse_pytest_payload with unhashable phase and outcome
    nodeid = PYTEST_NODE_IDS[0]
    py_payload = {
        "requested_node_ids": [nodeid],
        "phase_reports": {
            nodeid: [
                {"phase": {"bad": "phase"}, "outcome": ["bad"], "duration_seconds": 0.01}
            ]
        },
        "collection_errors": [],
        "runner_start_source": source_identity(ROOT),
    }
    py_results, py_counts, py_errors = parse_pytest_payload(py_payload)
    assert py_results[0]["status"] == "malformed"
    assert py_counts["malformed"] == 1
    assert any("invalid phase" in e for e in py_errors)
    assert any("invalid outcome" in e for e in py_errors)

    # validate_raw_artifact with unhashable result test_id / status
    bad_raw = _artifact(
        "playwright",
        [{"test_id": {"bad": 1}, "status": ["bad"]}],
    )
    raw_errors = validate_raw_artifact(bad_raw, "playwright", require_success=False)
    assert any("contains malformed result entries" in e for e in raw_errors)
    assert any("contains invalid normalized result" in e for e in raw_errors)

    # validate_receipt_packet with unhashable runner / scenario_id, non-dict raw artifact, bool exit_code
    (tmp_path / RAW_PLAYWRIGHT_PATH).parent.mkdir(parents=True, exist_ok=True)
    (tmp_path / RAW_PLAYWRIGHT_PATH).write_text("[]", encoding="utf-8")
    py_artifact = _artifact("pytest", [])
    _write_packet_artifact(tmp_path, "pytest", py_artifact)
    receipt = {
        "schema_version": SCHEMA_VERSION,
        "tested_source": source_identity(ROOT),
        "artifacts": [{"runner": ["bad"]}],
        "scenario_results": [{"scenario_id": {"bad": 1}}],
        "validation_errors": [],
        "exit_code": False,
        "status": "passed",
    }
    seal_normalized(receipt, "normalized_receipt_sha256")
    (tmp_path / RECEIPT_PATH).write_text(json.dumps(receipt), encoding="utf-8")
    pkt_errors = validate_receipt_packet(tmp_path)
    assert any("raw playwright artifact must be an object" in e for e in pkt_errors)
    assert any("does not record a passing aggregate execution" in e for e in pkt_errors)


def test_record_playwright_results_consecutive_runs_never_reuse_stale_green(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    payload_path = tmp_path / "payload.json"
    output_path = tmp_path / "out" / "raw_playwright_results.json"

    def seed_green() -> None:
        payload_path.write_text(
            json.dumps(_single_playwright_payload()), encoding="utf-8"
        )
        rc = record_playwright_main(_recorder_argv(payload_path, output_path, exit_code=0))
        assert rc == 0
        assert output_path.is_file()
        artifact = json.loads(output_path.read_text(encoding="utf-8"))
        assert validate_raw_artifact(artifact, "playwright", require_success=True) == []

    # 1. Invalid UTF-8 removes stale green artifact and exits non-zero
    seed_green()
    payload_path.write_bytes(b"\xff\xfe\x80")
    rc = record_playwright_main(_recorder_argv(payload_path, output_path, exit_code=0))
    assert rc != 0
    assert not output_path.exists()
    assert "missing or malformed" in capsys.readouterr().err

    # 2. Corrupt JSON removes stale green artifact and exits non-zero
    seed_green()
    payload_path.write_text("{truncated", encoding="utf-8")
    rc = record_playwright_main(_recorder_argv(payload_path, output_path, exit_code=0))
    assert rc != 0
    assert not output_path.exists()
    assert "missing or malformed" in capsys.readouterr().err

    # 3. Missing payload removes stale green artifact and preserves non-zero exit code
    seed_green()
    payload_path.unlink()
    rc = record_playwright_main(_recorder_argv(payload_path, output_path, exit_code=2))
    assert rc == 2
    assert not output_path.exists()
    assert "missing or malformed" in capsys.readouterr().err

    # 4. Valid passing payload with non-zero exit code overwrites stale green artifact
    seed_green()
    payload_path.write_text(json.dumps(_single_playwright_payload()), encoding="utf-8")
    rc = record_playwright_main(_recorder_argv(payload_path, output_path, exit_code=1))
    assert rc == 1
    artifact = json.loads(output_path.read_text(encoding="utf-8"))
    assert artifact["run"]["exit_code"] == 1
    assert validate_raw_artifact(artifact, "playwright", require_success=False) == []
    assert any("runner exited 1" in e for e in validate_raw_artifact(artifact, "playwright"))

    # 5. Valid passing payload with top-level errors overwrites stale green artifact
    seed_green()
    payload_path.write_text(
        json.dumps(
            _single_playwright_payload(
                top_errors=[{"message": "globalTeardown failed"}],
                include_errors=True,
            )
        ),
        encoding="utf-8",
    )
    rc = record_playwright_main(_recorder_argv(payload_path, output_path, exit_code=0))
    assert rc == 1
    artifact = json.loads(output_path.read_text(encoding="utf-8"))
    assert any("globalTeardown failed" in e for e in artifact["integrity_errors"])
    assert any(
        "carries integrity errors" in e
        for e in validate_raw_artifact(artifact, "playwright")
    )

    # 6. Skipped and flaky payloads with exit_code=0 overwrite stale green and exit non-zero
    for declared, expected, attempts, stats in (
        ("skipped", "skipped", [{"status": "skipped", "duration": 1, "retry": 0}], {"expected": 0, "skipped": 1, "unexpected": 0, "flaky": 0}),
        ("flaky", "passed", [{"status": "failed", "duration": 1, "retry": 0}, {"status": "passed", "duration": 1, "retry": 1}], {"expected": 0, "skipped": 0, "unexpected": 0, "flaky": 1}),
    ):
        seed_green()
        payload_path.write_text(
            json.dumps(
                _single_playwright_payload(
                    declared=declared,
                    expected=expected,
                    attempts=attempts,
                    stats=stats,
                )
            ),
            encoding="utf-8",
        )
        rc = record_playwright_main(_recorder_argv(payload_path, output_path, exit_code=0))
        assert rc == 1
        artifact = json.loads(output_path.read_text(encoding="utf-8"))
        assert any(
            "non-passing" in e for e in validate_raw_artifact(artifact, "playwright")
        )

    # 7. Dict/list attempt.status overwrites stale green with sealed malformed artifact
    for bad_status in ({"status": "passed"}, ["passed"]):
        seed_green()
        payload_path.write_text(
            json.dumps(
                _single_playwright_payload(
                    attempts=[{"status": bad_status, "duration": 1, "retry": 0}],
                    stats={"expected": 0, "skipped": 0, "unexpected": 1, "flaky": 0},
                )
            ),
            encoding="utf-8",
        )
        rc = record_playwright_main(_recorder_argv(payload_path, output_path, exit_code=0))
        assert rc == 1
        artifact = json.loads(output_path.read_text(encoding="utf-8"))
        assert artifact["results"][0]["status"] == "malformed"
        assert artifact["counts"]["malformed"] == 1
        assert validate_raw_artifact(artifact, "playwright", require_success=False) == []


@pytest.mark.parametrize(
    "bad_payload",
    [
        pytest.param(b"[" * 200_000, id="nested-too-deeply"),
        pytest.param(b'{"suites":' + b"9" * 5_000 + b"}", id="oversized-integer"),
        pytest.param(b'{"suites": [], "note": "\\ud800"}', id="lone-surrogate"),
        pytest.param(b'{"suites": [], "note": NaN}', id="non-standard-constant"),
    ],
)
def test_record_playwright_results_unprocessable_payload_removes_stale_green(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    bad_payload: bytes,
) -> None:
    source = {"commit_sha": "a" * 40, "tree_sha": "b" * 40}
    payload_path = tmp_path / "payload.json"
    output_path = tmp_path / "raw_playwright_results.json"
    payload_path.write_text(json.dumps(_single_playwright_payload()), encoding="utf-8")
    assert record_playwright_main(_recorder_argv(payload_path, output_path, source=source)) == 0
    # The artifact keeps ordinary permissions so other CI users can read it.
    assert output_path.stat().st_mode & 0o777 == payload_path.stat().st_mode & 0o777

    payload_path.write_bytes(bad_payload)
    assert record_playwright_main(_recorder_argv(payload_path, output_path, source=source)) == 1
    assert not output_path.exists()
    assert "missing or malformed" in capsys.readouterr().err


def _checked_in_playwright_report() -> str:
    """A complete report Playwright 1.61.1 wrote, as the recorder first received it."""
    artifact = json.loads((ROOT / RAW_PLAYWRIGHT_PATH).read_text(encoding="utf-8"))
    return json.dumps(artifact["payload"], ensure_ascii=False)


@pytest.mark.parametrize(
    "original,replacement,expected_error",
    [
        pytest.param(
            '"errors": [], "stats"',
            '"errors": [{"message": "globalTeardown failed"}], "errors": [], "stats"',
            "duplicate JSON key 'errors'",
            id="teardown-error-then-empty-errors",
        ),
        pytest.param(
            '"stats": {',
            '"stats": {"unexpected": 1, ',
            "duplicate JSON key 'unexpected'",
            id="stats",
        ),
        pytest.param(
            '"status": "passed"',
            '"status": "failed", "status": "passed"',
            "duplicate JSON key 'status'",
            id="attempt-status",
        ),
        pytest.param(
            '"ok": true',
            '"ok": false, "\\u006fk": true',
            "duplicate JSON key 'ok'",
            id="spec-ok-escaped",
        ),
        pytest.param(
            '"duration": 2931',
            '"duration": 1e400',
            "JSON number 1e400 is outside the finite range",
            id="overflow",
        ),
        pytest.param(
            '"duration": 2931',
            '"duration": -1e400',
            "JSON number -1e400 is outside the finite range",
            id="negative-overflow",
        ),
        pytest.param(
            '"duration": 2931',
            '"duration": -Infinity',
            "non-standard JSON constant -Infinity",
            id="negative-infinity",
        ),
    ],
)
def test_record_playwright_results_refuses_reports_that_lose_evidence_when_decoded(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    original: str,
    replacement: str,
    expected_error: str,
) -> None:
    source = {"commit_sha": "a" * 40, "tree_sha": "b" * 40}
    payload_path = tmp_path / "payload.json"
    output_path = tmp_path / "raw_playwright_results.json"
    argv = _recorder_argv(payload_path, output_path, source=source)
    report = _checked_in_playwright_report()
    payload_path.write_text(report, encoding="utf-8")
    assert record_playwright_main(argv) == 0
    artifact = json.loads(output_path.read_text(encoding="utf-8"))
    assert validate_raw_artifact(artifact, "playwright", require_success=True) == []

    assert original in report
    payload_path.write_text(report.replace(original, replacement, 1), encoding="utf-8")
    assert record_playwright_main(argv) == 1
    assert not output_path.exists()
    assert expected_error in capsys.readouterr().err


def test_record_playwright_results_rejects_contradictory_spec_ok_in_real_report(
    tmp_path: Path,
) -> None:
    source = {"commit_sha": "a" * 40, "tree_sha": "b" * 40}
    payload_path = tmp_path / "payload.json"
    output_path = tmp_path / "raw_playwright_results.json"
    argv = _recorder_argv(payload_path, output_path, source=source)
    report = _checked_in_playwright_report()
    payload_path.write_text(report, encoding="utf-8")
    assert record_playwright_main(argv) == 0

    payload_path.write_text(report.replace('"ok": true', '"ok": false', 1), encoding="utf-8")
    assert record_playwright_main(argv) == 1
    # The refused run stays readable, and names the spec that contradicts itself.
    artifact = json.loads(output_path.read_text(encoding="utf-8"))
    assert artifact["integrity_errors"] == [
        f"{artifact['results'][0]['test_id']}: "
        "spec ok=False contradicts test statuses ['expected']"
    ]
    assert validate_raw_artifact(artifact, "playwright", require_success=False) == []
    assert validate_raw_artifact(artifact, "playwright", require_success=True) == [
        "raw playwright carries integrity errors"
    ]


SINGLE_CASE = "tests/e2e/example.spec.ts::single case"


def _single_test(payload: dict[str, Any]) -> dict[str, Any]:
    return payload["suites"][0]["specs"][0]["tests"][0]


def _record_over_green(tmp_path: Path, payload: dict[str, Any]) -> tuple[int, dict[str, Any]]:
    """Record a green run, then ``payload``, through the recorder at one output path."""
    source = {"commit_sha": "a" * 40, "tree_sha": "b" * 40}
    payload_path = tmp_path / "payload.json"
    output_path = tmp_path / "raw_playwright_results.json"
    argv = _recorder_argv(payload_path, output_path, source=source)
    payload_path.write_text(json.dumps(_single_playwright_payload()), encoding="utf-8")
    assert record_playwright_main(argv) == 0
    green = json.loads(output_path.read_text(encoding="utf-8"))
    assert validate_raw_artifact(green, "playwright", require_success=True) == []

    payload_path.write_text(json.dumps(payload), encoding="utf-8")
    exit_code = record_playwright_main(argv)
    return exit_code, json.loads(output_path.read_text(encoding="utf-8"))


def _assert_refused_with(tmp_path: Path, payload: dict[str, Any], *problems: str) -> None:
    """The recorder names exactly ``problems``, and resealing cannot hide them."""
    expected = [f"{SINGLE_CASE}: {problem}" for problem in problems]
    exit_code, artifact = _record_over_green(tmp_path, payload)
    assert exit_code == 1
    assert artifact["integrity_errors"] == expected
    assert validate_raw_artifact(artifact, "playwright", require_success=False) == []
    assert "raw playwright carries integrity errors" in validate_raw_artifact(
        artifact, "playwright"
    )

    # Rewrite the artifact as the old green reading and reseal it.
    artifact["integrity_errors"] = []
    for result in artifact["results"]:
        result["status"] = "passed"
    artifact["counts"] = _counts(artifact["results"], "playwright")
    seal_normalized(artifact, "normalized_artifact_sha256")
    assert "raw playwright integrity_errors do not exactly match parsed payload" in (
        validate_raw_artifact(artifact, "playwright")
    )


@pytest.mark.parametrize(
    "retry,problem",
    [
        (1, "attempt 0 has retry 1, expected 0"),
        (-1, "attempt 0 has retry -1, expected 0"),
        (True, "attempt 0 retry must be an integer, got bool"),
        (False, "attempt 0 retry must be an integer, got bool"),
        (0.0, "attempt 0 retry must be an integer, got float"),
        ("0", "attempt 0 retry must be an integer, got str"),
        (None, "attempt 0 retry must be an integer, got NoneType"),
        ([0], "attempt 0 retry must be an integer, got list"),
    ],
)
def test_playwright_single_attempt_must_be_retry_zero(
    tmp_path: Path, retry: Any, problem: str
) -> None:
    payload = _single_playwright_payload(
        attempts=[{"status": "passed", "duration": 1, "retry": retry}]
    )
    _assert_refused_with(tmp_path, payload, problem)


@pytest.mark.parametrize(
    "retries,problems",
    [
        ((0, 1, 2), []),
        ((None, None, None), []),
        (
            (1, 0, 2),
            ["attempt 0 has retry 1, expected 0", "attempt 1 has retry 0, expected 1"],
        ),
        ((0, 0, 1), ["attempt 1 has retry 0, expected 1", "attempt 2 has retry 1, expected 2"]),
        ((0, 2, 3), ["attempt 1 has retry 2, expected 1", "attempt 2 has retry 3, expected 2"]),
        ((None, None, 1), ["attempt 2 has retry 1, expected 2"]),
    ],
    ids=["ordered", "absent", "swapped", "repeated", "gap", "partly-absent"],
)
def test_playwright_retry_sequence_is_consecutive_from_zero(
    tmp_path: Path, retries: tuple[int | None, ...], problems: list[str]
) -> None:
    attempts: list[dict[str, Any]] = [
        {"status": status, "duration": 1} for status in ("failed", "failed", "passed")
    ]
    for attempt, retry in zip(attempts, retries, strict=True):
        if retry is not None:
            attempt["retry"] = retry
    payload = _single_playwright_payload(
        declared="flaky",
        attempts=attempts,
        stats={"expected": 0, "skipped": 0, "unexpected": 0, "flaky": 1},
    )
    if problems:
        _assert_refused_with(tmp_path, payload, *problems)
        return
    exit_code, artifact = _record_over_green(tmp_path, payload)
    assert exit_code == 1
    assert artifact["integrity_errors"] == []
    assert artifact["results"][0]["status"] == "flaky"


@pytest.mark.parametrize("error", [{}, {"message": "boom"}, {"value": "'boom'"}])
@pytest.mark.parametrize("listed", [{}, {"errors": []}], ids=["errors-absent", "errors-empty"])
def test_playwright_passed_attempt_rejects_any_error_object(
    tmp_path: Path, error: dict[str, Any], listed: dict[str, Any]
) -> None:
    payload = _single_playwright_payload(
        attempts=[{"status": "passed", "duration": 1, "retry": 0, "error": error, **listed}]
    )
    _assert_refused_with(tmp_path, payload, "attempt 0 passed with an error")


@pytest.mark.parametrize(
    "error,type_name",
    [(False, "bool"), (None, "NoneType"), ("", "str"), ("boom", "str"), (0, "int"), ([], "list")],
)
@pytest.mark.parametrize(
    "status,declared,bucket",
    [("passed", "expected", "expected"), ("failed", "unexpected", "unexpected")],
)
def test_playwright_present_error_must_be_an_object(
    tmp_path: Path, error: Any, type_name: str, status: str, declared: str, bucket: str
) -> None:
    payload = _single_playwright_payload(
        declared=declared,
        attempts=[
            {"status": status, "duration": 1, "retry": 0, "errors": [], "error": error}
        ],
        stats={"expected": 0, "skipped": 0, "unexpected": 0, "flaky": 0, bucket: 1},
    )
    _assert_refused_with(
        tmp_path, payload, f"attempt 0 error must be an object, got {type_name}"
    )


_STACK = "Error: boom\n    at /repo/tests/e2e/example.spec.ts:5:47"
_STACK_FRAME = "    at /repo/tests/e2e/example.spec.ts:5:47"
_LOC = {"file": "/repo/tests/e2e/example.spec.ts", "line": 5, "column": 47}
_MISMATCH = "attempt 0 error does not match the first entry of errors"


@pytest.mark.parametrize(
    "fields,problem",
    [
        # Shapes Playwright 1.61.1 writes.
        ({"errors": []}, None),
        ({"error": {"message": "stopped"}, "errors": [{"message": "stopped"}]}, None),
        ({"error": {"value": "'text'"}, "errors": [{"message": "'text'"}]}, None),
        ({"error": {"message": ""}, "errors": [{"message": ""}]}, None),
        (
            {
                "error": {"message": "Error: boom", "stack": _STACK, "snippet": "> 5 |"},
                "errors": [
                    {
                        "message": f"Error: boom\n\n> 5 |\n{_STACK_FRAME}",
                        "location": _LOC,
                    },
                    {"message": "later"},
                ],
                "errorLocation": _LOC,
            },
            None,
        ),
        (
            {
                "error": {
                    "message": "Error: boom",
                    "stack": _STACK,
                    "snippet": "\x1b[31m> 5 |\x1b[39m",
                },
                "errors": [
                    {
                        "message": (
                            f"Error: boom\n\n\x1b[31m> 5 |\x1b[39m\n"
                            f"\x1b[2m{_STACK_FRAME}\x1b[22m"
                        ),
                        "location": _LOC,
                    }
                ],
                "errorLocation": _LOC,
            },
            None,
        ),
        (
            {
                "error": {
                    "message": "Error: boom",
                    "stack": _STACK,
                    "snippet": "\x1b[31m> 5 |\x1b[39m",
                },
                "errors": [
                    {
                        "message": f"Error: boom\n\n> 5 |\n{_STACK_FRAME}",
                        "location": _LOC,
                    }
                ],
                "errorLocation": _LOC,
            },
            None,
        ),
        (
            {
                "error": {"message": "Error: boom", "location": _LOC},
                "errors": [{"message": "Error: boom", "location": _LOC}],
            },
            None,
        ),
        (
            {
                "error": {"message": "Error: boom", "location": _LOC, "snippet": "> 5 |"},
                "errors": [{"message": "Error: boom\n\n> 5 |", "location": _LOC}],
            },
            None,
        ),
        (
            {
                "error": {
                    "message": "Error: outer",
                    "stack": "Error: outer\n    at a.ts:1:1",
                    "cause": {"message": "Error: inner"},
                },
                "errors": [
                    {
                        "message": "Error: outer\n    at a.ts:1:1\n[cause]: Error: inner",
                        "location": {"file": "a.ts", "line": 1, "column": 1},
                    }
                ],
                "errorLocation": {"file": "a.ts", "line": 1, "column": 1},
            },
            None,
        ),
        # Shapes it cannot write.
        ({"error": {"message": "boom"}, "errors": []}, _MISMATCH),
        ({"error": {"message": "boom"}}, _MISMATCH),
        ({"error": {}, "errors": [{"message": "boom"}]}, _MISMATCH),
        ({"error": {"message": "boom"}, "errors": [{"message": "boom and more"}]}, _MISMATCH),
        (
            {"error": {"message": "boom"}, "errors": ["boom"]},
            ("attempt 0 errors[0] must be an object", _MISMATCH),
        ),
        (
            {"error": {"message": ["boom"]}, "errors": [{"message": "boom"}]},
            ("attempt 0 error.message must be a string", _MISMATCH),
        ),
        (
            {
                "error": {"message": "Error: boom", "stack": _STACK},
                "errors": [{"message": "x", "location": _LOC}],
                "errorLocation": _LOC,
            },
            _MISMATCH,
        ),
        (
            {
                "error": {"message": "Error: boom", "stack": _STACK},
                "errors": [{"message": "Error: boom DIFFERENT", "location": _LOC}],
                "errorLocation": _LOC,
            },
            _MISMATCH,
        ),
        (
            {
                "error": {"message": "Error: boom", "stack": _STACK},
                "errors": [{"message": "Error: boom", "location": _LOC}],
                "errorLocation": _LOC,
            },
            _MISMATCH,
        ),
        (
            {
                "error": {"message": "Error: boom", "stack": _STACK},
                "errors": [
                    {
                        "message": "Error: boom\n    at /repo/tests/e2e/other.spec.ts:9:1",
                        "location": _LOC,
                    }
                ],
                "errorLocation": _LOC,
            },
            _MISMATCH,
        ),
        (
            {
                "error": {"message": "Error: boom", "location": _LOC},
                "errors": [{"message": "Error: boom DIFFERENT", "location": _LOC}],
            },
            _MISMATCH,
        ),
        (
            {
                "error": {"message": "Error: boom", "location": _LOC},
                "errors": [
                    {"message": "Error: boom", "location": {**_LOC, "line": 99}}
                ],
            },
            _MISMATCH,
        ),
        (
            {"error": {"message": "b"}, "errors": [{"message": "a"}, {"message": "b"}]},
            _MISMATCH,
        ),
        ({"errors": [{"message": "boom"}]}, "attempt 0 has errors but no error"),
        ({"errors": None}, "attempt 0 errors must be a list, got NoneType"),
        ({"errorLocation": {}}, "attempt 0 has an errorLocation but no error"),
    ],
)
def test_playwright_error_is_the_first_of_errors(
    tmp_path: Path, fields: dict[str, Any], problem: str | tuple[str, ...] | None
) -> None:
    payload = _single_playwright_payload(
        declared="unexpected",
        attempts=[{"status": "failed", "duration": 1, "retry": 0, **fields}],
        stats={"expected": 0, "skipped": 0, "unexpected": 1, "flaky": 0},
    )
    if problem:
        problems = (problem,) if isinstance(problem, str) else problem
        _assert_refused_with(tmp_path, payload, *problems)
        return
    exit_code, artifact = _record_over_green(tmp_path, payload)
    assert exit_code == 1
    assert artifact["integrity_errors"] == []
    assert artifact["results"][0]["status"] == "failed"


def test_playwright_step_error_a_passing_test_caught_is_not_an_attempt_error(
    tmp_path: Path,
) -> None:
    payload = _single_playwright_payload(
        attempts=[
            {
                "status": "passed",
                "duration": 1,
                "retry": 0,
                "errors": [],
                "steps": [{"title": "caught", "duration": 1, "error": {"message": "caught"}}],
            }
        ]
    )
    assert _record_over_green(tmp_path, payload)[0] == 0


@pytest.mark.parametrize("expected_status", ["passed", "skipped", "failed"])
def test_playwright_test_that_never_ran_is_skipped_not_malformed(
    tmp_path: Path, expected_status: str
) -> None:
    payload = _single_playwright_payload(
        declared="skipped",
        expected=expected_status,
        attempts=[],
        stats={"expected": 0, "skipped": 1, "unexpected": 0, "flaky": 0},
    )
    payload["suites"][0]["specs"][0]["ok"] = True
    exit_code, artifact = _record_over_green(tmp_path, payload)
    assert exit_code == 1
    assert artifact["integrity_errors"] == []
    assert artifact["results"][0]["status"] == "skipped"
    assert artifact["results"][0]["attempts"] == []
    assert (artifact["counts"]["skipped"], artifact["counts"]["malformed"]) == (1, 0)
    assert validate_raw_artifact(artifact, "playwright") == [
        "raw playwright contains non-passing, skipped, flaky, or malformed results"
    ]


@pytest.mark.parametrize("declared", ["expected", "unexpected", "flaky"])
def test_playwright_other_outcomes_need_an_attempt(tmp_path: Path, declared: str) -> None:
    payload = _single_playwright_payload(
        declared=declared,
        attempts=[],
        stats={"expected": 0, "skipped": 0, "unexpected": 0, "flaky": 0, declared: 1},
    )
    _assert_refused_with(
        tmp_path,
        payload,
        f"contradictory status declared={declared!r} expected='passed' results=[]",
    )


@pytest.mark.parametrize("declared", ["expected", "skipped"])
@pytest.mark.parametrize(
    "results,problem",
    [
        ("absent", "test results is missing"),
        (None, "test results must be a list, got NoneType"),
        ({}, "test results must be a list, got dict"),
        ("", "test results must be a list, got str"),
        (False, "test results must be a list, got bool"),
    ],
)
def test_playwright_results_field_must_be_a_present_list(
    tmp_path: Path, declared: str, results: Any, problem: str
) -> None:
    payload = _single_playwright_payload(
        declared=declared,
        stats={"expected": 0, "skipped": 0, "unexpected": 0, "flaky": 0, declared: 1},
    )
    if results == "absent":
        del _single_test(payload)["results"]
    else:
        _single_test(payload)["results"] = results
    _assert_refused_with(tmp_path, payload, problem)


@pytest.mark.parametrize(
    "fields,configured,problems",
    [
        # Named projects matching --project chromium and declared config.projects ids.
        ({"projectName": "chromium"}, None, []),
        ({"projectName": "chromium", "projectId": "chromium"}, None, []),
        ({"projectName": "chromium"}, [{"name": "chromium"}], []),
        (
            {"projectName": "chromium"},
            [{"name": "chromium", "id": "chromium"}],
            [
                "test projectId is missing for project 'chromium' with declared "
                "config.projects ids ['chromium']"
            ],
        ),
        (
            {"projectName": "chromium", "projectId": "chromium"},
            [{"name": "chromium", "id": "chromium"}, {"name": "firefox", "id": "firefox"}],
            [],
        ),
        (
            {"projectName": "chromium", "projectId": "chromium1"},
            [{"name": "chromium"}, {"name": "chromium"}],
            [],
        ),
        (
            {"projectName": "chromium", "projectId": "chromium1"},
            [{"name": "chromium", "id": "chromium"}, {"name": "chromium", "id": "chromium1"}],
            [],
        ),
        # Unnamed project is rejected when recorded for --project chromium.
        (
            {"projectName": ""},
            None,
            ["test project '' is not the recorded project 'chromium'"],
        ),
        (
            {"projectName": "", "projectId": ""},
            [{"name": "", "id": ""}],
            ["test project '' is not the recorded project 'chromium'"],
        ),
        (
            {"projectName": ""},
            [{"name": "chromium", "id": "chromium"}],
            [
                "test project '' is not the recorded project 'chromium'",
                "test project '' is not in config.projects ['chromium']",
            ],
        ),
        # Undeclared numeric suffix ids must be rejected.
        (
            {"projectName": "chromium", "projectId": "chromium1"},
            [{"name": "chromium", "id": "chromium"}],
            [
                "test projectId 'chromium1' is not declared for project 'chromium' "
                "in config.projects ['chromium']"
            ],
        ),
        (
            {"projectName": "chromium", "projectId": "chromium1"},
            None,
            ["test projectId 'chromium1' does not belong to project 'chromium'"],
        ),
        (
            {"projectName": "chromium", "projectId": "chromium2"},
            [{"name": "chromium", "id": "chromium"}, {"name": "chromium", "id": "chromium1"}],
            [
                "test projectId 'chromium2' is not declared for project 'chromium' "
                "in config.projects ['chromium', 'chromium1']"
            ],
        ),
        (
            {"projectName": "firefox"},
            None,
            ["test project 'firefox' is not the recorded project 'chromium'"],
        ),
        (
            {"projectName": "firefox", "projectId": "firefox"},
            [{"name": "chromium", "id": "chromium"}],
            [
                "test project 'firefox' is not the recorded project 'chromium'",
                "test project 'firefox' is not in config.projects ['chromium']",
            ],
        ),
        (
            {"projectName": "chromium", "projectId": "firefox"},
            [{"name": "chromium", "id": "chromium"}, {"name": "firefox", "id": "firefox"}],
            [
                "test projectId 'firefox' is not declared for project 'chromium' "
                "in config.projects ['chromium']"
            ],
        ),
        (
            {"projectName": "chromium", "projectId": None},
            None,
            ["test projectId None does not belong to project 'chromium'"],
        ),
        ({"projectName": None}, None, ["test projectName must be a string, got NoneType"]),
        ({}, None, ["test projectName is missing"]),
    ],
)
def test_playwright_results_belong_to_the_recorded_project(
    tmp_path: Path,
    fields: dict[str, Any],
    configured: list[dict[str, Any]] | None,
    problems: list[str],
) -> None:
    payload = _single_playwright_payload()
    test = _single_test(payload)
    del test["projectName"]
    test.update(fields)
    if configured is not None:
        payload["config"] = {"projects": configured}
    if problems:
        _assert_refused_with(tmp_path, payload, *problems)
        return
    exit_code, artifact = _record_over_green(tmp_path, payload)
    assert exit_code == 0
    assert validate_raw_artifact(artifact, "playwright", require_success=True) == []

    # The verifier applies the same binding to a resealed environment.
    artifact["run"]["environment"]["project"] = "webkit"
    seal_normalized(artifact, "normalized_artifact_sha256")
    rebound = validate_raw_artifact(artifact, "playwright")
    assert "raw playwright integrity_errors do not exactly match parsed payload" in rebound
    del artifact["run"]["environment"]["project"]
    seal_normalized(artifact, "normalized_artifact_sha256")
    assert validate_raw_artifact(artifact, "playwright") == [
        "raw playwright run.environment.project must be a string"
    ]


@pytest.mark.parametrize(
    "configured",
    [None, [{"name": "", "id": ""}]],
    ids=["no-config", "explicit-unnamed-config"],
)
def test_playwright_unnamed_project_accepted_only_when_unscoped(
    tmp_path: Path, configured: list[dict[str, Any]] | None
) -> None:
    source = {"commit_sha": "a" * 40, "tree_sha": "b" * 40}
    payload_path = tmp_path / "payload.json"
    output_path = tmp_path / "raw_playwright_results.json"
    payload = _single_playwright_payload(project_name="")
    if configured is not None:
        _single_test(payload)["projectId"] = ""
        payload["config"] = {"projects": configured}
    payload_path.write_text(json.dumps(payload), encoding="utf-8")
    argv = [*_recorder_argv(payload_path, output_path, source=source), "--project", ""]
    assert record_playwright_main(argv) == 0
    artifact = json.loads(output_path.read_text(encoding="utf-8"))
    assert validate_raw_artifact(artifact, "playwright", require_success=True) == []

    # Resealing an unnamed run as webkit must fail.
    artifact["run"]["environment"]["project"] = "webkit"
    seal_normalized(artifact, "normalized_artifact_sha256")
    assert "raw playwright integrity_errors do not exactly match parsed payload" in (
        validate_raw_artifact(artifact, "playwright", require_success=True)
    )

    # A named result under --project "" must also fail.
    named_payload = _single_playwright_payload(project_name="chromium")
    payload_path.write_text(json.dumps(named_payload), encoding="utf-8")
    assert record_playwright_main(argv) == 1
    refused = json.loads(output_path.read_text(encoding="utf-8"))
    assert refused["integrity_errors"] == [
        f"{SINGLE_CASE}: test project 'chromium' is not the recorded project ''"
    ]


@pytest.mark.parametrize(
    "config,expected",
    [
        (None, "Playwright config.projects must be a list of named objects"),
        ([], "Playwright config.projects must be a list of named objects"),
        ({}, "Playwright config.projects must be a list of named objects"),
        ({"projects": None}, "Playwright config.projects must be a list of named objects"),
        ({"projects": ["chromium"]}, "Playwright config.projects must be a list of named objects"),
        ({"projects": [{}]}, "Playwright config.projects must be a list of named objects"),
        (
            {"projects": [{"name": "chromium", "id": 123}]},
            "Playwright config.projects entries must have string ids",
        ),
        (
            {"projects": [{"name": "chromium", "id": "firefox"}]},
            "Playwright config.projects id 'firefox' does not belong to project 'chromium'",
        ),
        (
            {
                "projects": [
                    {"name": "chromium", "id": "chromium"},
                    {"name": "chromium", "id": "chromium"},
                ]
            },
            "Playwright config.projects contains duplicate id 'chromium'",
        ),
    ],
)
def test_playwright_config_projects_must_be_readable(
    tmp_path: Path, config: Any, expected: str
) -> None:
    payload = _single_playwright_payload()
    payload["config"] = config
    exit_code, artifact = _record_over_green(tmp_path, payload)
    assert exit_code == 1
    assert expected in artifact["integrity_errors"]


@pytest.mark.parametrize(
    "mutate,problem",
    [
        pytest.param(
            lambda test: test["results"][0].update(retry=1),
            "attempt 0 has retry 1, expected 0",
            id="retry",
        ),
        pytest.param(
            lambda test: test.update(projectName="firefox", projectId="firefox"),
            "test project 'firefox' is not the recorded project 'chromium'",
            id="project",
        ),
        pytest.param(
            lambda test: test["results"][0].update(error={}),
            "attempt 0 passed with an error",
            id="error-empty-object",
        ),
        pytest.param(
            lambda test: test["results"][0].update(error=False),
            "attempt 0 error must be an object, got bool",
            id="error-false",
        ),
    ],
)
def test_resealed_receipt_packet_rejects_results_playwright_cannot_write(
    tmp_path: Path, mutate: Any, problem: str
) -> None:
    repo = _clone_packet_repo(tmp_path)
    path = repo / RAW_PLAYWRIGHT_PATH
    artifact = json.loads(path.read_text(encoding="utf-8"))
    assert validate_receipt_packet(repo, allow_worktree_evidence=True) == []

    mutate(_single_test(artifact["payload"]))
    artifact["payload_sha256"] = sha256_bytes(canonical_json_bytes(artifact["payload"]))
    seal_normalized(artifact, "normalized_artifact_sha256")
    path.write_text(json.dumps(artifact), encoding="utf-8")
    assert generate_receipt(repo)["status"] == "failed"
    assert any(
        "integrity_errors do not exactly match parsed payload" in error
        for error in validate_receipt_packet(repo, allow_worktree_evidence=True)
    )

    results, _counts_unused, integrity_errors = parse_playwright_payload(
        artifact["payload"], expected_project="chromium"
    )
    assert any(problem in error for error in integrity_errors)
    artifact.update(
        results=results,
        counts=_counts(results, "playwright"),
        integrity_errors=integrity_errors,
    )
    seal_normalized(artifact, "normalized_artifact_sha256")
    path.write_text(json.dumps(artifact), encoding="utf-8")
    assert generate_receipt(repo)["status"] == "failed"
    assert any(
        "carries integrity errors" in error
        for error in validate_receipt_packet(repo, allow_worktree_evidence=True)
    )


def test_record_playwright_results_cli_removes_stale_output_on_bad_utf8(tmp_path: Path) -> None:
    script = ROOT / "delivery_toolchain/e2e/record_playwright_results.py"
    payload_path = tmp_path / "payload.json"
    output_path = tmp_path / "raw_playwright_results.json"

    payload_path.write_text(json.dumps(_single_playwright_payload()), encoding="utf-8")
    first = subprocess.run(
        [sys.executable, str(script), *_recorder_argv(payload_path, output_path, exit_code=0)],
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=False,
    )
    assert first.returncode == 0
    assert output_path.is_file()

    payload_path.write_bytes(b"\xff\xfe\x80")
    second = subprocess.run(
        [sys.executable, str(script), *_recorder_argv(payload_path, output_path, exit_code=0)],
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=False,
    )
    assert second.returncode != 0
    assert not output_path.exists()
    assert "missing or malformed" in second.stderr


def test_checked_in_raw_playwright_artifact_remains_valid() -> None:
    artifact = json.loads((ROOT / RAW_PLAYWRIGHT_PATH).read_text(encoding="utf-8"))
    assert validate_raw_artifact(artifact, "playwright", require_success=True) == []


@pytest.mark.parametrize(
    "bad_exit_code",
    [
        "not-an-exit",
        "",
        "1.5",
        "1_0",
        "-1e400",
        "--not-an-exit",
        "-abc",
        "-",
    ],
)
def test_record_playwright_results_cli_removes_stale_output_on_invalid_exit_code(
    tmp_path: Path, bad_exit_code: str
) -> None:
    script = ROOT / "delivery_toolchain/e2e/record_playwright_results.py"
    payload_path = tmp_path / "payload.json"
    output_path = tmp_path / "raw_playwright_results.json"
    sibling_path = tmp_path / "unrelated.json"
    sibling_path.write_text('{"keep": true}\n', encoding="utf-8")

    payload_path.write_text(_checked_in_playwright_report(), encoding="utf-8")
    first = subprocess.run(
        [sys.executable, str(script), *_recorder_argv(payload_path, output_path, exit_code=0)],
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=False,
    )
    assert first.returncode == 0
    assert output_path.is_file()

    argv = _recorder_argv(payload_path, output_path, exit_code=0)
    argv[argv.index("--exit-code") + 1] = bad_exit_code
    second = subprocess.run(
        [sys.executable, str(script), *argv],
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=False,
    )
    assert second.returncode != 0
    assert not output_path.exists()
    assert sibling_path.read_text(encoding="utf-8") == '{"keep": true}\n'
    assert "invalid --exit-code" in second.stderr


def test_record_playwright_results_cli_exit_code_option_name_and_path_safety(
    tmp_path: Path,
) -> None:
    script = ROOT / "delivery_toolchain/e2e/record_playwright_results.py"
    payload_path = tmp_path / "payload.json"
    output_a = tmp_path / "out_a.json"
    output_b = tmp_path / "out_b.json"
    payload_path.write_text(_checked_in_playwright_report(), encoding="utf-8")

    def seed(path: Path) -> bytes:
        res = subprocess.run(
            [sys.executable, str(script), *_recorder_argv(payload_path, path, exit_code=0)],
            cwd=ROOT,
            capture_output=True,
            text=True,
            check=False,
        )
        assert res.returncode == 0
        return path.read_bytes()

    # --exit-code --project followed by real --project chromium removes stale output
    seed(output_a)
    argv = _recorder_argv(payload_path, output_a, exit_code=0)
    argv[argv.index("--exit-code") + 1] = "--project"
    argv.extend(["--project", "chromium"])
    r_proj = subprocess.run(
        [sys.executable, str(script), *argv],
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=False,
    )
    assert r_proj.returncode == 1
    assert "invalid --exit-code '--project'" in r_proj.stderr
    assert not output_a.exists()

    # Trailing --exit-code with no value removes stale output
    seed(output_a)
    argv_tail = _recorder_argv(payload_path, output_a, exit_code=0)
    idx = argv_tail.index("--exit-code")
    argv_tail = argv_tail[:idx] + argv_tail[idx + 2 :] + ["--exit-code"]
    r_tail = subprocess.run(
        [sys.executable, str(script), *argv_tail],
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=False,
    )
    assert r_tail.returncode == 2
    assert not output_a.exists()

    # --output <green> --exit-code --output (corrupt value at end) removes stale output
    seed(output_a)
    argv_out_val = _recorder_argv(payload_path, output_a, exit_code=0)
    idx = argv_out_val.index("--exit-code")
    argv_out_val = argv_out_val[:idx] + argv_out_val[idx + 2 :] + ["--exit-code", "--output"]
    r_out_val = subprocess.run(
        [sys.executable, str(script), *argv_out_val],
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=False,
    )
    assert r_out_val.returncode == 1
    assert "invalid --exit-code '--output'" in r_out_val.stderr
    assert not output_a.exists()

    # --unknown-flag without --output exits 2 and touches nothing
    bytes_a = seed(output_a)
    r_unknown = subprocess.run(
        [sys.executable, str(script), "--unknown-flag"],
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=False,
    )
    assert r_unknown.returncode == 2
    assert output_a.read_bytes() == bytes_a

    # --command --output --unknown-flag does not treat --unknown-flag as output or delete anything
    bytes_b = seed(output_b)
    r_cmd = subprocess.run(
        [sys.executable, str(script), "--command", "--output", "--unknown-flag"],
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=False,
    )
    assert r_cmd.returncode == 2
    assert output_a.read_bytes() == bytes_a
    assert output_b.read_bytes() == bytes_b


def _valid_native_verification(
    *,
    run_id: str = "run-1234",
    source: dict[str, str] | None = None,
) -> dict[str, Any]:
    """The complete set the URL_MANUAL producer hands over after a passing run."""
    src = source or {"commit_sha": "a" * 40, "tree_sha": "b" * 40}
    return {
        "run_id": run_id,
        "source": src,
        "environment": PRODUCT_ENVIRONMENT,
        "native_exit_code": 0,
        "browser_returncode": 0,
        "profile": "URL_MANUAL",
        "web_mode": "production",
        "worker_errors": [],
        "confirmed_intake_id": "intake-1",
        "resolved_listing_id": "listing-1",
        "new_url_manual_admissions": [
            {"job_id": f"job-url-{n}", "intake_id": "intake-1"} for n in range(4)
        ],
        "pure_manual_admissions": [
            {"job_id": f"job-manual-{n}", "intake_id": "intake-2"} for n in range(4)
        ],
        "new_url_parser_admissions": [
            {"job_id": "job-parser", "intake_id": "intake-1", "parser_run_id": "run-1"}
        ],
        "new_url_matches": [
            {"match_case_id": "case-1", "intake_id": "intake-1", "outcome": "NEW"}
        ],
    }


def _clean_env(**extra: str) -> dict[str, str]:
    base = {
        key: value
        for key, value in os.environ.items()
        if key not in ("ODP_E2E_NATIVE_VERIFICATION_FILE", "ODP_E2E_RUN_ID")
    }
    base.update(extra)
    return base


def test_record_playwright_results_seals_same_run_native_verification(tmp_path: Path) -> None:
    script = ROOT / "delivery_toolchain/e2e/record_playwright_results.py"
    source = {"commit_sha": "a" * 40, "tree_sha": "b" * 40}
    payload_path = tmp_path / "payload.json"
    output_path = tmp_path / "raw_playwright_results.json"
    native_path = tmp_path / "native-verification.json"
    expected_native = _valid_native_verification(run_id="run-ok", source=source)

    payload_path.write_text(json.dumps(_single_playwright_payload()), encoding="utf-8")
    native_path.write_text(json.dumps(expected_native), encoding="utf-8")

    proc = subprocess.run(
        [
            sys.executable,
            str(script),
            *_recorder_argv(payload_path, output_path, exit_code=0, source=source),
        ],
        cwd=ROOT,
        env=_clean_env(
            ODP_E2E_RUN_ID="run-ok",
            ODP_E2E_NATIVE_VERIFICATION_FILE=str(native_path),
        ),
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    artifact = json.loads(output_path.read_text(encoding="utf-8"))
    assert artifact["native_verification"] == expected_native
    assert validate_raw_artifact(artifact, "playwright", require_success=True) == []

    # Tampering native_verification breaks the sealed hash.
    tampered = copy.deepcopy(artifact)
    tampered["native_verification"]["confirmed_intake_id"] = "intake-tampered"
    assert "raw playwright normalized artifact hash mismatch" in validate_raw_artifact(
        tampered, "playwright", require_success=True
    )

    # Resealing with an invalid native_verification is still rejected.
    tampered["native_verification"]["native_exit_code"] = 1
    seal_normalized(tampered, "normalized_artifact_sha256")
    assert any(
        "native_exit_code" in err
        for err in validate_raw_artifact(tampered, "playwright", require_success=True)
    )


@pytest.mark.parametrize(
    "case",
    [
        "missing-file",
        "corrupt-json",
        "invalid-utf8",
        "duplicate-keys",
        "nan-constant",
        "missing-run-id-env",
        "empty-file-env",
        "wrong-run-id",
        "wrong-commit-sha",
        "wrong-tree-sha",
        "nonzero-failure-shape",
        "nonzero-tampered-success-shape",
        "worker-error-strips-detail",
        "foreign-worker-error-dropped",
        "incomplete-evidence",
        "extra-field",
        "disallowed-row-key",
        "browser-returncode-mismatch",
        "wrong-profile",
        "wrong-web-mode",
        "lone-surrogate-failure",
        "lone-surrogate-only-failure",
        "lone-surrogate-success-shape",
        "foreign-lone-surrogate",
    ],
)
def test_record_playwright_results_refuses_bad_native_verification_over_green(
    tmp_path: Path, case: str
) -> None:
    script = ROOT / "delivery_toolchain/e2e/record_playwright_results.py"
    source = {"commit_sha": "a" * 40, "tree_sha": "b" * 40}
    payload_path = tmp_path / "payload.json"
    output_path = tmp_path / "raw_playwright_results.json"
    native_path = tmp_path / "native-verification.json"
    argv = _recorder_argv(payload_path, output_path, exit_code=0, source=source)

    payload_path.write_text(json.dumps(_single_playwright_payload()), encoding="utf-8")
    first = subprocess.run(
        [sys.executable, str(script), *argv],
        cwd=ROOT,
        env=_clean_env(),
        capture_output=True,
        text=True,
        check=False,
    )
    assert first.returncode == 0
    assert output_path.is_file()

    env_extra: dict[str, str] = {
        "ODP_E2E_RUN_ID": "run-expected",
        "ODP_E2E_NATIVE_VERIFICATION_FILE": str(native_path),
    }
    valid = _valid_native_verification(run_id="run-expected", source=source)
    if case == "missing-file":
        pass
    elif case == "corrupt-json":
        native_path.write_text("{broken", encoding="utf-8")
    elif case == "invalid-utf8":
        native_path.write_bytes(b"\xff\xfe\x80")
    elif case == "duplicate-keys":
        raw = json.dumps(valid)[:-1] + ', "native_exit_code": 1}'
        native_path.write_text(raw, encoding="utf-8")
    elif case == "nan-constant":
        raw = json.dumps(valid).replace('"native_exit_code": 0', '"native_exit_code": NaN')
        native_path.write_text(raw, encoding="utf-8")
    elif case == "missing-run-id-env":
        env_extra.pop("ODP_E2E_RUN_ID")
        native_path.write_text(json.dumps(valid), encoding="utf-8")
    elif case == "empty-file-env":
        env_extra["ODP_E2E_NATIVE_VERIFICATION_FILE"] = ""
    elif case == "wrong-run-id":
        valid["run_id"] = "other-run"
        native_path.write_text(json.dumps(valid), encoding="utf-8")
    elif case == "wrong-commit-sha":
        valid["source"] = {"commit_sha": "0" * 40, "tree_sha": source["tree_sha"]}
        native_path.write_text(json.dumps(valid), encoding="utf-8")
    elif case == "wrong-tree-sha":
        valid["source"] = {"commit_sha": source["commit_sha"], "tree_sha": "0" * 40}
        native_path.write_text(json.dumps(valid), encoding="utf-8")
    elif case == "nonzero-failure-shape":
        native_path.write_text(
            json.dumps(
                {
                    "run_id": "run-expected",
                    "source": source,
                    "native_exit_code": 1,
                    "browser_returncode": 0,
                    "worker_errors": [],
                    "failure": "native verification exited 1",
                }
            ),
            encoding="utf-8",
        )
    elif case == "nonzero-tampered-success-shape":
        valid["native_exit_code"] = 1
        native_path.write_text(json.dumps(valid), encoding="utf-8")
    elif case == "worker-error-strips-detail":
        native_path.write_text(
            json.dumps(
                {
                    "run_id": "run-expected",
                    "source": source,
                    "native_exit_code": 1,
                    "browser_returncode": 0,
                    "worker_errors": [
                        {
                            "kind": "worker_exception",
                            "stage": "worker_run_once",
                            "error_class": "RuntimeError",
                            "detail": "private secret detail",
                        }
                    ],
                    "failure": "native worker failure was recorded",
                }
            ),
            encoding="utf-8",
        )
    elif case == "foreign-worker-error-dropped":
        native_path.write_text(
            json.dumps(
                {
                    "run_id": "foreign-run",
                    "source": source,
                    "native_exit_code": 9,
                    "browser_returncode": 0,
                    "worker_errors": [{"kind": "foreign_error", "stage": "other"}],
                    "failure": "foreign failure",
                }
            ),
            encoding="utf-8",
        )
    elif case == "incomplete-evidence":
        valid["pure_manual_admissions"] = []
        native_path.write_text(json.dumps(valid), encoding="utf-8")
    elif case == "extra-field":
        valid["unexpected"] = "extra"
        native_path.write_text(json.dumps(valid), encoding="utf-8")
    elif case == "disallowed-row-key":
        # Every required field stays valid, so only the row allow-list can refuse this.
        valid["new_url_matches"][0]["reason"] = "private text"
        native_path.write_text(json.dumps(valid), encoding="utf-8")
    elif case == "browser-returncode-mismatch":
        valid["browser_returncode"] = 1
        native_path.write_text(json.dumps(valid), encoding="utf-8")
    elif case == "wrong-profile":
        valid["profile"] = "SOURCE_ONLY"
        native_path.write_text(json.dumps(valid), encoding="utf-8")
    elif case == "wrong-web-mode":
        valid["web_mode"] = "development"
        native_path.write_text(json.dumps(valid), encoding="utf-8")
    elif case == "lone-surrogate-failure":
        native_path.write_text(
            json.dumps(
                {
                    "run_id": "run-expected",
                    "source": source,
                    "native_exit_code": 1,
                    "browser_returncode": 0,
                    "worker_errors": [
                        {
                            "kind": "worker_exception",
                            "stage": "stage-\ud800",
                            "error_class": "RuntimeError",
                            "detail": "private secret detail",
                        }
                    ],
                    "failure": "boom-\ud800-and-\udfff",
                },
                ensure_ascii=True,
            ),
            encoding="utf-8",
        )
    elif case == "lone-surrogate-only-failure":
        native_path.write_text(
            json.dumps(
                {
                    "run_id": "run-expected",
                    "source": source,
                    "native_exit_code": 1,
                    "browser_returncode": 0,
                    "worker_errors": [{"kind": "\ud800"}],
                    "failure": "\ud800",
                },
                ensure_ascii=True,
            ),
            encoding="utf-8",
        )
    elif case == "lone-surrogate-success-shape":
        valid["confirmed_intake_id"] = "intake-\ud800"
        native_path.write_text(json.dumps(valid, ensure_ascii=True), encoding="utf-8")
    elif case == "foreign-lone-surrogate":
        native_path.write_text(
            json.dumps(
                {
                    "run_id": "foreign-\ud800",
                    "source": source,
                    "native_exit_code": 9,
                    "browser_returncode": 0,
                    "worker_errors": [{"kind": "foreign-\ud800"}],
                    "failure": "foreign-\ud800",
                },
                ensure_ascii=True,
            ),
            encoding="utf-8",
        )

    second = subprocess.run(
        [sys.executable, str(script), *argv],
        cwd=ROOT,
        env=_clean_env(**env_extra),
        capture_output=True,
        text=True,
        check=False,
    )
    assert second.returncode == 1, case
    artifact = json.loads(output_path.read_text(encoding="utf-8"))
    native = artifact["native_verification"]
    assert set(native) == {
        "run_id",
        "source",
        "native_exit_code",
        "browser_returncode",
        "worker_errors",
        "failure",
    }, case
    assert native["source"] == source
    assert validate_raw_artifact(artifact, "playwright", require_success=False) == [], case
    assert any(
        "native_verification" in err
        for err in validate_raw_artifact(artifact, "playwright", require_success=True)
    ), case
    if case == "disallowed-row-key":
        assert native["run_id"] == "run-expected"
        assert native["native_exit_code"] == 0
        assert "new_url_matches[0] must contain only allow-listed" in native["failure"]
        assert "private text" not in json.dumps(artifact)
    if case == "worker-error-strips-detail":
        assert native["worker_errors"] == [
            {
                "kind": "worker_exception",
                "stage": "worker_run_once",
                "error_class": "RuntimeError",
            }
        ]
        assert "private secret detail" not in json.dumps(native)
    if case == "foreign-worker-error-dropped":
        assert native["worker_errors"] == []
        assert native["native_exit_code"] is None
        assert "foreign" not in native["failure"]
    if case == "lone-surrogate-failure":
        assert native["run_id"] == "run-expected"
        assert native["native_exit_code"] == 1
        assert "\ufffd" in native["failure"]
        assert "boom-" in native["failure"]
        assert native["worker_errors"] == [
            {
                "kind": "worker_exception",
                "stage": "stage-\ufffd",
                "error_class": "RuntimeError",
            }
        ]
        assert "private secret detail" not in json.dumps(native)
    if case == "lone-surrogate-only-failure":
        assert native["run_id"] == "run-expected"
        assert native["worker_errors"] == [{"kind": "\ufffd"}]
        assert "\ufffd" in native["failure"]
    if case == "lone-surrogate-success-shape":
        assert native["run_id"] == "run-expected"
        assert "confirmed_intake_id" not in native
        assert "invalid" in native["failure"].lower() or "non-empty" in native["failure"].lower()
    if case == "foreign-lone-surrogate":
        assert native["run_id"] == "run-expected"
        assert native["worker_errors"] == []
        assert native["native_exit_code"] is None
        assert "foreign" not in native["failure"]


def test_record_playwright_results_sanitizes_surrogate_run_id_env(
    tmp_path: Path,
) -> None:
    source = {"commit_sha": "a" * 40, "tree_sha": "b" * 40}
    payload_path = tmp_path / "payload.json"
    output_path = tmp_path / "raw_playwright_results.json"
    native_path = tmp_path / "native-verification.json"
    payload_path.write_text(json.dumps(_single_playwright_payload()), encoding="utf-8")
    native_path.write_text("{}", encoding="utf-8")
    env = {
        "ODP_E2E_RUN_ID": "run-\ud800",
        "ODP_E2E_NATIVE_VERIFICATION_FILE": str(native_path),
    }
    rc = record_playwright_main(
        _recorder_argv(payload_path, output_path, exit_code=0, source=source),
        environ=env,
    )
    assert rc == 1
    artifact = json.loads(output_path.read_text(encoding="utf-8"))
    native = artifact["native_verification"]
    assert native["run_id"] is None
    assert native["source"] == source
    assert native["worker_errors"] == []
    assert "surrogate" in native["failure"]
    assert validate_raw_artifact(artifact, "playwright", require_success=False) == []
    assert any(
        "native_verification" in err
        for err in validate_raw_artifact(artifact, "playwright", require_success=True)
    )


@pytest.mark.parametrize(
    "field,bad_value,expected_error",
    [
        ("profile", "SOURCE_ONLY", "expected 'URL_MANUAL'"),
        ("web_mode", "development", "expected 'production'"),
    ],
)
def test_validate_raw_artifact_rejects_wrong_native_profile_or_web_mode(
    field: str, bad_value: str, expected_error: str
) -> None:
    artifact = json.loads((ROOT / RAW_PLAYWRIGHT_PATH).read_text(encoding="utf-8"))
    native = _valid_native_verification(run_id="run-1", source=artifact["source"])
    native[field] = bad_value
    artifact["native_verification"] = native
    seal_normalized(artifact, "normalized_artifact_sha256")
    errors = validate_raw_artifact(artifact, "playwright", require_success=True)
    assert any(field in err and expected_error in err for err in errors)


def _seal_and_revalidate_native(
    tmp_path: Path, native: dict[str, Any], source: dict[str, str]
) -> tuple[int, dict[str, Any], dict[bool, list[str]]]:
    """Give one record to both formal consumers: the recorder and the raw artifact check."""
    payload_path = tmp_path / "payload.json"
    output_path = tmp_path / "raw_playwright_results.json"
    native_path = tmp_path / "native-verification.json"
    payload_path.write_text(json.dumps(_single_playwright_payload()), encoding="utf-8")
    native_path.write_text(json.dumps(native), encoding="utf-8")
    returncode = record_playwright_main(
        _recorder_argv(payload_path, output_path, source=source),
        environ={
            "ODP_E2E_RUN_ID": native["run_id"],
            "ODP_E2E_NATIVE_VERIFICATION_FILE": str(native_path),
        },
    )
    recorded = json.loads(output_path.read_text(encoding="utf-8"))
    # A record placed in an artifact and resealed never went through the recorder.
    resealed = {**recorded, "native_verification": native}
    seal_normalized(resealed, "normalized_artifact_sha256")
    return returncode, recorded, {
        require_success: validate_raw_artifact(
            resealed, "playwright", require_success=require_success
        )
        for require_success in (True, False)
    }


def test_native_rows_of_one_url_case_and_one_manual_case_are_accepted(tmp_path: Path) -> None:
    source = {"commit_sha": "a" * 40, "tree_sha": "b" * 40}
    native = _valid_native_verification(run_id="run-ok", source=source)
    returncode, recorded, errors = _seal_and_revalidate_native(tmp_path, native, source)
    assert returncode == 0
    assert recorded["native_verification"] == native
    assert errors == {True: [], False: []}


_NATIVE_ROW_FIELDS = [
    ("new_url_manual_admissions", "intake_id"),
    ("new_url_manual_admissions", "job_id"),
    ("pure_manual_admissions", "intake_id"),
    ("pure_manual_admissions", "job_id"),
    ("new_url_parser_admissions", "intake_id"),
    ("new_url_parser_admissions", "job_id"),
    ("new_url_parser_admissions", "parser_run_id"),
    ("new_url_matches", "intake_id"),
    ("new_url_matches", "match_case_id"),
    ("new_url_matches", "outcome"),
]


def _assert_native_refused(
    tmp_path: Path, native: dict[str, Any], source: dict[str, str], *expected: str
) -> None:
    returncode, recorded, errors = _seal_and_revalidate_native(tmp_path, native, source)
    assert returncode == 1
    # The recorder keeps the normal failure diagnostic, never the refused rows.
    failure = recorded["native_verification"]
    assert set(failure) == {
        "run_id",
        "source",
        "native_exit_code",
        "browser_returncode",
        "worker_errors",
        "failure",
    }
    assert failure["run_id"] == native["run_id"]
    assert failure["source"] == source
    assert failure["native_exit_code"] == 0
    assert validate_raw_artifact(recorded, "playwright", require_success=False) == []
    assert validate_raw_artifact(recorded, "playwright", require_success=True) != []
    for fragment in expected:
        assert fragment in failure["failure"]
        for reported in errors.values():
            assert any(fragment in err for err in reported), (fragment, reported)


@pytest.mark.parametrize("group,field", _NATIVE_ROW_FIELDS)
def test_native_row_without_a_required_field_is_refused(
    tmp_path: Path, group: str, field: str
) -> None:
    source = {"commit_sha": "a" * 40, "tree_sha": "b" * 40}
    native = _valid_native_verification(run_id="run-missing", source=source)
    del native[group][-1][field]
    index = len(native[group]) - 1
    _assert_native_refused(
        tmp_path, native, source, f"native_verification {group}[{index}] is missing {field}"
    )


@pytest.mark.parametrize("bad_value", ["", "  ", None, 7])
@pytest.mark.parametrize("group,field", _NATIVE_ROW_FIELDS)
def test_native_row_with_an_unusable_required_field_is_refused(
    tmp_path: Path, group: str, field: str, bad_value: Any
) -> None:
    source = {"commit_sha": "a" * 40, "tree_sha": "b" * 40}
    native = _valid_native_verification(run_id="run-unusable", source=source)
    native[group][0][field] = bad_value
    _assert_native_refused(
        tmp_path, native, source, f"native_verification {group}[0] must contain only allow-listed"
    )


@pytest.mark.parametrize("group", list(dict.fromkeys(group for group, _ in _NATIVE_ROW_FIELDS)))
def test_native_row_with_only_a_disallowed_field_added_is_refused_by_the_allow_list(
    tmp_path: Path, group: str
) -> None:
    source = {"commit_sha": "a" * 40, "tree_sha": "b" * 40}
    native = _valid_native_verification(run_id="run-disallowed", source=source)
    returncode, recorded, errors = _seal_and_revalidate_native(tmp_path, native, source)
    assert returncode == 0
    assert recorded["native_verification"] == native
    assert errors == {True: [], False: []}

    native[group][-1]["reason"] = "private text"
    index = len(native[group]) - 1
    refusal = (
        f"native_verification {group}[{index}] must contain only allow-listed "
        "non-empty string fields"
    )
    _assert_native_refused(tmp_path, native, source, refusal)
    _, recorded, errors = _seal_and_revalidate_native(tmp_path, native, source)
    # The allow-list is the only reason: no missing field and no case mismatch.
    assert errors == {True: [f"raw playwright {refusal}"], False: [f"raw playwright {refusal}"]}
    assert "private text" not in json.dumps(recorded)


@pytest.mark.parametrize(
    "group,other_case,scope",
    [
        (group, other_case, scope)
        for group, other_cases in (
            ("new_url_manual_admissions", ("intake-2", "intake-3")),
            ("new_url_parser_admissions", ("intake-2", "intake-3")),
            ("new_url_matches", ("intake-2", "intake-3")),
            ("pure_manual_admissions", ("intake-1", "intake-3")),
        )
        for other_case in other_cases
        for scope in ("first", "last", "appended", "all")
        # Every manual row in one other separate case is still a valid record.
        if (group, other_case, scope) != ("pure_manual_admissions", "intake-3", "all")
    ],
)
def test_native_rows_of_another_case_are_refused(
    tmp_path: Path, group: str, other_case: str, scope: str
) -> None:
    source = {"commit_sha": "a" * 40, "tree_sha": "b" * 40}
    native = _valid_native_verification(run_id="run-mixed", source=source)
    rows = native[group]
    if scope == "appended":
        rows.append({**rows[0], "intake_id": other_case})
    else:
        for row in {"first": rows[:1], "last": rows[-1:], "all": rows}[scope]:
            row["intake_id"] = other_case
    _assert_native_refused(tmp_path, native, source, f"native_verification {group}")


@pytest.mark.parametrize("outcome", ["SAME", "CONFLICT", "new"])
def test_native_match_that_is_not_a_new_listing_is_refused(tmp_path: Path, outcome: str) -> None:
    source = {"commit_sha": "a" * 40, "tree_sha": "b" * 40}
    native = _valid_native_verification(run_id="run-outcome", source=source)
    native["new_url_matches"][0]["outcome"] = outcome
    _assert_native_refused(tmp_path, native, source, f"outcome is {outcome!r}, expected 'NEW'")


@pytest.mark.parametrize(
    "group,other,position",
    [
        ("new_url_manual_admissions", "pure_manual_admissions", 0),
        ("new_url_manual_admissions", "new_url_parser_admissions", 0),
        ("pure_manual_admissions", "new_url_parser_admissions", 0),
        ("new_url_manual_admissions", "pure_manual_admissions", -1),
        ("new_url_manual_admissions", "new_url_manual_admissions", -1),
    ],
)
def test_native_rows_that_claim_the_same_job_are_refused(
    tmp_path: Path, group: str, other: str, position: int
) -> None:
    source = {"commit_sha": "a" * 40, "tree_sha": "b" * 40}
    native = _valid_native_verification(run_id="run-jobs", source=source)
    native[other][position]["job_id"] = native[group][0]["job_id"]
    _assert_native_refused(tmp_path, native, source, "job_id is already used by")


_NATIVE_ROW_TOTALS = {
    "new_url_manual_admissions": 4, "pure_manual_admissions": 4,
    "new_url_parser_admissions": 1, "new_url_matches": 1,
}


@pytest.mark.parametrize("group,rows", [
    (group, rows) for group, total in _NATIVE_ROW_TOTALS.items() for rows in (*range(1, total), total + 1)
])
def test_native_record_without_the_complete_set_of_a_run_is_refused(tmp_path: Path, group: str, rows: int) -> None:
    """Every row kept or added here is valid by itself; only the set is not the producer's."""
    source = {"commit_sha": "a" * 40, "tree_sha": "b" * 40}
    native = _valid_native_verification(run_id="run-set", source=source)
    first = native[group][0]
    extra = {key: value if key in ("intake_id", "outcome") else f"{value}-extra" for key, value in first.items()}
    native[group] = [*native[group], extra][:rows] if rows < _NATIVE_ROW_TOTALS[group] else [*native[group], extra]
    refusal = f"native_verification {group} holds {rows} rows, a complete run has {_NATIVE_ROW_TOTALS[group]}"
    _assert_native_refused(tmp_path, native, source, refusal)
    assert _seal_and_revalidate_native(tmp_path, native, source)[2][True] == [f"raw playwright {refusal}"]


@pytest.mark.parametrize("group,field", [
    ("new_url_parser_admissions", "parser_run_id"), ("new_url_matches", "match_case_id"),
])
def test_native_rows_that_claim_one_identity_twice_are_refused(tmp_path: Path, group: str, field: str) -> None:
    source = {"commit_sha": "a" * 40, "tree_sha": "b" * 40}
    native = _valid_native_verification(run_id="run-twice", source=source)
    again = dict(native[group][0])
    if "job_id" in again:
        again["job_id"] = "job-another"
    native[group].append(again)
    _assert_native_refused(tmp_path, native, source, f"{group}[1] {field} is already used by {group}[0]")


@pytest.mark.parametrize("group,field,owner", [
    ("new_url_manual_admissions", "parser_run_id", "new_url_parser_admissions"),
    ("new_url_matches", "parser_run_id", "new_url_parser_admissions"),
    ("new_url_parser_admissions", "match_case_id", "new_url_matches"),
])
def test_native_rows_may_refer_to_one_identity_but_not_contradict_it(
    tmp_path: Path, group: str, field: str, owner: str
) -> None:
    source = {"commit_sha": "a" * 40, "tree_sha": "b" * 40}
    native = _valid_native_verification(run_id="run-refer", source=source)
    native[group][0][field] = native[owner][0][field]
    assert _seal_and_revalidate_native(tmp_path, native, source)[2] == {True: [], False: []}
    native[group][0][field] = "another"
    _assert_native_refused(tmp_path, native, source, f"{group}[0] {field} is not in {owner}")


@pytest.mark.parametrize("field,owner", [
    ("parser_run_id", "new_url_parser_admissions"),
    ("match_case_id", "new_url_matches"),
])
def test_native_cross_intake_references_are_refused(
    tmp_path: Path, field: str, owner: str
) -> None:
    source = {"commit_sha": "a" * 40, "tree_sha": "b" * 40}
    native = _valid_native_verification(run_id="run-cross", source=source)
    native["pure_manual_admissions"][0][field] = native[owner][0][field]
    _assert_native_refused(
        tmp_path,
        native,
        source,
        f"pure_manual_admissions[0] {field} belongs to another intake_id ({owner}[0])",
    )


@pytest.mark.parametrize("confirmed", ["intake-2", "intake-3"])
def test_native_confirmed_intake_of_another_case_is_refused(
    tmp_path: Path, confirmed: str
) -> None:
    source = {"commit_sha": "a" * 40, "tree_sha": "b" * 40}
    native = _valid_native_verification(run_id="run-confirmed", source=source)
    native["confirmed_intake_id"] = confirmed
    _assert_native_refused(
        tmp_path, native, source, "new_url_manual_admissions[0] intake_id is not confirmed_intake_id"
    )


@pytest.mark.parametrize("bad_float", [float("inf"), float("-inf"), float("nan")])
def test_canonical_json_and_verifiers_reject_direct_non_finite_floats(
    bad_float: float,
) -> None:
    with pytest.raises(ValueError):
        canonical_json_bytes({"duration": bad_float})

    payload = _single_playwright_payload()
    payload["stats"]["duration"] = bad_float
    _results, _counts, payload_errors = parse_playwright_payload(payload)
    assert any("non-finite number at stats.duration" in err for err in payload_errors)

    artifact = json.loads((ROOT / RAW_PLAYWRIGHT_PATH).read_text(encoding="utf-8"))
    artifact["payload"]["stats"]["duration"] = bad_float
    for require_success in (False, True):
        errors = validate_raw_artifact(
            artifact, "playwright", require_success=require_success
        )
        assert any(
            "non-finite number at payload.stats.duration" in err for err in errors
        )
        assert any("cannot be canonically serialized" in err for err in errors)


@pytest.mark.parametrize(
    "json_literal,expected_fragment",
    [
        ("1e400", "outside the finite range"),
        ("-1e400", "outside the finite range"),
        ("NaN", "non-standard JSON constant NaN"),
        ("Infinity", "non-standard JSON constant Infinity"),
    ],
)
def test_downstream_readers_reject_non_finite_numbers_in_raw_artifact(
    tmp_path: Path, json_literal: str, expected_fragment: str
) -> None:
    repo = _clone_packet_repo(tmp_path)
    pw_path = repo / RAW_PLAYWRIGHT_PATH
    raw_text = pw_path.read_text(encoding="utf-8")
    mutated = raw_text.replace(
        '"expected": 130,', f'"duration": {json_literal},\n      "expected": 130,', 1
    )
    assert mutated != raw_text
    pw_path.write_text(mutated, encoding="utf-8")

    with pytest.raises(ValueError, match=expected_fragment):
        read_json(pw_path)
    with pytest.raises(ValueError, match=expected_fragment):
        generate_receipt(repo)
    packet_errors = validate_receipt_packet(repo, allow_worktree_evidence=True)
    assert any(
        "raw playwright artifact is malformed" in err and expected_fragment in err
        for err in packet_errors
    )


def test_downstream_readers_reject_duplicate_errors_keys(tmp_path: Path) -> None:
    repo_raw = _clone_packet_repo(tmp_path / "raw")
    pw_path = repo_raw / RAW_PLAYWRIGHT_PATH
    pw_text = pw_path.read_text(encoding="utf-8")
    pw_dup = pw_text.replace(
        '"stats": {',
        '"errors": [{"message": "globalTeardown failed"}], "errors": [],\n    "stats": {',
        1,
    )
    assert pw_dup != pw_text
    pw_path.write_text(pw_dup, encoding="utf-8")

    with pytest.raises(ValueError, match="duplicate JSON key 'errors'"):
        read_json(pw_path)
    with pytest.raises(ValueError, match="duplicate JSON key 'errors'"):
        generate_receipt(repo_raw)
    assert any(
        "raw playwright artifact is malformed" in err and "duplicate JSON key 'errors'" in err
        for err in validate_receipt_packet(repo_raw, allow_worktree_evidence=True)
    )

    repo_rcpt = _clone_packet_repo(tmp_path / "rcpt")
    rcpt_path = repo_rcpt / RECEIPT_PATH
    rcpt_text = rcpt_path.read_text(encoding="utf-8")
    rcpt_dup = rcpt_text.replace(
        '"validation_errors": [],',
        '"validation_errors": ["globalTeardown failed"], "validation_errors": [],',
        1,
    )
    assert rcpt_dup != rcpt_text
    rcpt_path.write_text(rcpt_dup, encoding="utf-8")

    with pytest.raises(ValueError, match="duplicate JSON key 'validation_errors'"):
        read_json(rcpt_path)
    assert any(
        "execution receipt is malformed" in err
        and "duplicate JSON key 'validation_errors'" in err
        for err in validate_receipt_packet(repo_rcpt, allow_worktree_evidence=True)
    )


def test_checked_in_playwright_161_report_rejects_removed_project_id(tmp_path: Path) -> None:
    report = json.loads(_checked_in_playwright_report())
    removed_from: list[str] = []

    def strip_first(suite: dict[str, Any]) -> bool:
        for spec in suite.get("specs", []):
            for test in spec.get("tests", []):
                if "projectId" in test:
                    del test["projectId"]
                    removed_from.append(spec["title"])
                    return True
        for child in suite.get("suites", []):
            if strip_first(child):
                return True
        return False

    assert any(strip_first(suite) for suite in report["suites"])
    assert removed_from

    source = {"commit_sha": "a" * 40, "tree_sha": "b" * 40}
    payload_path = tmp_path / "payload.json"
    output_path = tmp_path / "raw_playwright_results.json"
    payload_path.write_text(json.dumps(report, ensure_ascii=False), encoding="utf-8")
    assert record_playwright_main(_recorder_argv(payload_path, output_path, source=source)) == 1
    artifact = json.loads(output_path.read_text(encoding="utf-8"))
    assert len(artifact["integrity_errors"]) == 1
    assert "test projectId is missing for project 'chromium'" in artifact["integrity_errors"][0]
    assert validate_raw_artifact(artifact, "playwright", require_success=False) == []
    assert "raw playwright carries integrity errors" in validate_raw_artifact(
        artifact, "playwright", require_success=True
    )

    # Resealing without integrity_errors is rejected by the verifier.
    artifact["integrity_errors"] = []
    seal_normalized(artifact, "normalized_artifact_sha256")
    assert "raw playwright integrity_errors do not exactly match parsed payload" in (
        validate_raw_artifact(artifact, "playwright", require_success=True)
    )


def test_playwright_unnamed_project_with_explicit_id_rejects_missing_project_id(
    tmp_path: Path,
) -> None:
    source = {"commit_sha": "a" * 40, "tree_sha": "b" * 40}
    payload_path = tmp_path / "payload.json"
    output_path = tmp_path / "raw_playwright_results.json"
    payload = _single_playwright_payload(project_name="")
    payload["config"] = {"projects": [{"name": "", "id": ""}]}
    payload_path.write_text(json.dumps(payload), encoding="utf-8")
    argv = [*_recorder_argv(payload_path, output_path, source=source), "--project", ""]
    assert record_playwright_main(argv) == 1
    artifact = json.loads(output_path.read_text(encoding="utf-8"))
    assert artifact["integrity_errors"] == [
        f"{SINGLE_CASE}: test projectId is missing for project '' with declared "
        "config.projects ids ['']"
    ]


def _build_cause_chain(levels: int, *, colored: bool = False) -> tuple[dict[str, Any], str]:
    inner_stack = f"Error: cause-{levels}\n    at /repo/tests/e2e/example.spec.ts:{levels}:1"
    error: dict[str, Any] = {"message": f"Error: cause-{levels}", "stack": inner_stack}
    frame = f"    at /repo/tests/e2e/example.spec.ts:{levels}:1"
    formatted = f"Error: cause-{levels}\n" + (f"\x1b[2m{frame}\x1b[22m" if colored else frame)
    for lvl in range(levels - 1, 0, -1):
        stack = f"Error: cause-{lvl}\n    at /repo/tests/e2e/example.spec.ts:{lvl}:1"
        error = {"message": f"Error: cause-{lvl}", "stack": stack, "cause": error}
        frame = f"    at /repo/tests/e2e/example.spec.ts:{lvl}:1"
        prefix = "\x1b[2m[cause]: \x1b[22m" if colored else "[cause]: "
        formatted = (
            f"Error: cause-{lvl}\n"
            + (f"\x1b[2m{frame}\x1b[22m" if colored else frame)
            + f"\n{prefix}{formatted}"
        )
    return error, formatted


@pytest.mark.parametrize("levels", [17, 18, 20])
@pytest.mark.parametrize("colored", [False, True])
def test_playwright_deep_error_cause_chain_matches_without_false_malformed(
    levels: int, colored: bool
) -> None:
    error_obj, formatted = _build_cause_chain(levels, colored=colored)
    loc = {"file": "/repo/tests/e2e/example.spec.ts", "line": 1, "column": 1}
    payload = _single_playwright_payload(
        declared="unexpected",
        attempts=[
            {
                "status": "failed",
                "duration": 1,
                "retry": 0,
                "error": error_obj,
                "errors": [{"message": formatted, "location": loc}],
                "errorLocation": loc,
            }
        ],
        stats={"expected": 0, "skipped": 0, "unexpected": 1, "flaky": 0},
    )
    results, _counts_out, errors = parse_playwright_payload(payload)
    assert errors == []
    assert results[0]["status"] == "failed"

    # Mutating the deepest cause message must be caught.
    tampered_payload = copy.deepcopy(payload)
    node = tampered_payload["suites"][0]["specs"][0]["tests"][0]["results"][0]["error"]
    while "cause" in node:
        node = node["cause"]
    node["stack"] = node["stack"].replace(f"cause-{levels}", f"cause-{levels}-tampered")
    bad_results, _bad_counts, bad_errors = parse_playwright_payload(tampered_payload)
    assert bad_results[0]["status"] == "malformed"
    assert any("error does not match the first entry of errors" in e for e in bad_errors)


def test_playwright_error_location_and_errors_location_consistency() -> None:
    stack = (
        "Error: boom\n"
        "    at expect (/repo/node_modules/playwright/lib/matchers.js:10:5)\n"
        "    at helper (/repo/tests/e2e/example.spec.ts:5:47)"
    )
    expected_loc = {"file": "/repo/tests/e2e/example.spec.ts", "line": 5, "column": 47}

    def make_payload(
        *,
        error_obj: dict[str, Any],
        first_error: dict[str, Any],
        error_location: Any,
        include_error_location: bool = True,
    ) -> dict[str, Any]:
        attempt: dict[str, Any] = {
            "status": "failed",
            "duration": 1,
            "retry": 0,
            "error": error_obj,
            "errors": [first_error],
        }
        if include_error_location:
            attempt["errorLocation"] = error_location
        return _single_playwright_payload(
            declared="unexpected",
            attempts=[attempt],
            stats={"expected": 0, "skipped": 0, "unexpected": 1, "flaky": 0},
        )

    # Valid node_modules-skipped frame + matching fn (file:line:col) location
    ok_results, _c, ok_errors = parse_playwright_payload(
        make_payload(
            error_obj={"message": "Error: boom", "stack": stack},
            first_error={"message": stack, "location": expected_loc},
            error_location=expected_loc,
        )
    )
    assert ok_errors == []
    assert ok_results[0]["status"] == "failed"

    # Tampered errorLocation mutations
    for bad_loc in (
        {**expected_loc, "line": expected_loc["line"] + 20},
        {**expected_loc, "column": expected_loc["column"] + 1},
        {**expected_loc, "file": "/repo/tests/e2e/other.spec.ts"},
        {**expected_loc, "line": True},
        "not-a-dict",
    ):
        r, _c, errs = parse_playwright_payload(
            make_payload(
                error_obj={"message": "Error: boom", "stack": stack},
                first_error={"message": stack, "location": expected_loc},
                error_location=bad_loc,
            )
        )
        assert r[0]["status"] == "malformed"
        assert errs == [f"{SINGLE_CASE}: attempt 0 errorLocation does not match error stack"]

    # errorLocation present when error has no stack must be diagnosed
    r_nostack, _c, errs_nostack = parse_playwright_payload(
        make_payload(
            error_obj={"message": "Error: boom"},
            first_error={"message": "Error: boom"},
            error_location=expected_loc,
        )
    )
    assert r_nostack[0]["status"] == "malformed"
    assert errs_nostack == [f"{SINGLE_CASE}: attempt 0 errorLocation does not match error stack"]

    # Tampered errors[0].location.line += 20 must be diagnosed
    r_eloc, _c, errs_eloc = parse_playwright_payload(
        make_payload(
            error_obj={"message": "Error: boom", "stack": stack},
            first_error={"message": stack, "location": {**expected_loc, "line": 25}},
            error_location=expected_loc,
        )
    )
    assert r_eloc[0]["status"] == "malformed"
    assert errs_eloc == [f"{SINGLE_CASE}: attempt 0 error does not match the first entry of errors"]

    # Omitting attempt.errorLocation when error.stack yields a location must be diagnosed
    r_missing_eloc, _c, errs_missing_eloc = parse_playwright_payload(
        make_payload(
            error_obj={"message": "Error: boom", "stack": stack},
            first_error={"message": stack, "location": expected_loc},
            error_location=None,
            include_error_location=False,
        )
    )
    assert r_missing_eloc[0]["status"] == "malformed"
    assert errs_missing_eloc == [f"{SINGLE_CASE}: attempt 0 errorLocation is missing"]

    # Omitting both error.location and errors[0].location when error.stack yields a location
    r_missing_both, _c, errs_missing_both = parse_playwright_payload(
        make_payload(
            error_obj={"message": "Error: boom", "stack": stack},
            first_error={"message": stack},
            error_location=expected_loc,
        )
    )
    assert r_missing_both[0]["status"] == "malformed"
    assert errs_missing_both == [
        f"{SINGLE_CASE}: attempt 0 error does not match the first entry of errors"
    ]

    # Stack containing only node_modules / node: frames has no derived location:
    # omitting both errorLocation and errors[0].location is valid; adding either fails.
    internal_stack = (
        "Error: boom\n"
        "    at expect (/repo/node_modules/playwright/lib/matchers.js:10:5)\n"
        "    at processTicksAndRejections (node:internal/process/task_queues:95:5)"
    )
    r_internal_ok, _c, errs_internal_ok = parse_playwright_payload(
        make_payload(
            error_obj={"message": "Error: boom", "stack": internal_stack},
            first_error={"message": internal_stack},
            error_location=None,
            include_error_location=False,
        )
    )
    assert r_internal_ok[0]["status"] == "failed"
    assert errs_internal_ok == []

    r_internal_extra_eloc, _c, errs_internal_extra_eloc = parse_playwright_payload(
        make_payload(
            error_obj={"message": "Error: boom", "stack": internal_stack},
            first_error={"message": internal_stack},
            error_location=expected_loc,
        )
    )
    assert r_internal_extra_eloc[0]["status"] == "malformed"
    assert errs_internal_extra_eloc == [
        f"{SINGLE_CASE}: attempt 0 errorLocation does not match error stack"
    ]

    r_internal_extra_first, _c, errs_internal_extra_first = parse_playwright_payload(
        make_payload(
            error_obj={"message": "Error: boom", "stack": internal_stack},
            first_error={"message": internal_stack, "location": expected_loc},
            error_location=None,
            include_error_location=False,
        )
    )
    assert r_internal_extra_first[0]["status"] == "malformed"
    assert errs_internal_extra_first == [
        f"{SINGLE_CASE}: attempt 0 error does not match the first entry of errors"
    ]

    # Explicit error.location differing from stack frame: errors[0].location follows
    # error.location while attempt.errorLocation follows prepareErrorStack(error.stack).
    explicit_loc = {"file": "/repo/tests/e2e/declared.spec.ts", "line": 99, "column": 3}
    r_split_ok, _c, errs_split_ok = parse_playwright_payload(
        make_payload(
            error_obj={"message": "Error: boom", "stack": stack, "location": explicit_loc},
            first_error={"message": stack, "location": explicit_loc},
            error_location=expected_loc,
        )
    )
    assert r_split_ok[0]["status"] == "failed"
    assert errs_split_ok == []

    r_split_bad, _c, errs_split_bad = parse_playwright_payload(
        make_payload(
            error_obj={"message": "Error: boom", "stack": stack, "location": explicit_loc},
            first_error={"message": stack, "location": expected_loc},
            error_location=explicit_loc,
        )
    )
    assert r_split_bad[0]["status"] == "malformed"
    assert errs_split_bad == [
        f"{SINGLE_CASE}: attempt 0 error does not match the first entry of errors",
        f"{SINGLE_CASE}: attempt 0 errorLocation does not match error stack",
    ]


@pytest.mark.parametrize("corrupt_exit", ["--output=b", "--out=b", "--help", "-h"])
def test_record_playwright_results_cli_corrupt_exit_code_never_keeps_green_or_touches_other(
    tmp_path: Path, corrupt_exit: str
) -> None:
    script = ROOT / "delivery_toolchain/e2e/record_playwright_results.py"
    payload_path = tmp_path / "payload.json"
    output_a = tmp_path / "a.json"
    output_b = tmp_path / "b"
    output_b.write_text('{"unrelated": true}\n', encoding="utf-8")
    bytes_b = output_b.read_bytes()
    payload_path.write_text(_checked_in_playwright_report(), encoding="utf-8")

    seed = subprocess.run(
        [sys.executable, str(script), *_recorder_argv(payload_path, output_a, exit_code=0)],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        check=False,
    )
    assert seed.returncode == 0
    assert output_a.is_file()

    # Exact separated argv shape from run_product_e2e.sh:313-326
    argv = [
        "--payload",
        str(payload_path),
        "--output",
        str(output_a),
        "--source-sha",
        "a" * 40,
        "--tree-sha",
        "b" * 40,
        "--command",
        "npx playwright test --project=chromium",
        "--version",
        "1.61.1",
        "--started-at",
        "2026-12-29T00:00:00Z",
        "--ended-at",
        "2026-12-29T00:00:05Z",
        "--exit-code",
        corrupt_exit,
        "--project",
        "chromium",
        "--workers",
        "1",
        "--retries",
        "0",
    ]
    res = subprocess.run(
        [sys.executable, str(script), *argv],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        check=False,
    )
    assert res.returncode == 1
    assert f"invalid --exit-code {corrupt_exit!r}" in res.stderr
    assert not output_a.exists()
    assert output_b.read_bytes() == bytes_b


def test_record_playwright_results_cli_unified_output_reconciliation(
    tmp_path: Path,
) -> None:
    script = ROOT / "delivery_toolchain/e2e/record_playwright_results.py"
    payload_path = tmp_path / "payload.json"
    bad_utf8_path = tmp_path / "bad_utf8.json"
    output_a = tmp_path / "a.json"
    output_b = tmp_path / "b.json"
    payload_path.write_text(_checked_in_playwright_report(), encoding="utf-8")
    bad_utf8_path.write_bytes(b"\xff\xfe")

    def seed(path: Path) -> bytes:
        res = subprocess.run(
            [sys.executable, str(script), *_recorder_argv(payload_path, path, exit_code=0)],
            cwd=tmp_path,
            capture_output=True,
            text=True,
            check=False,
        )
        assert res.returncode == 0
        return path.read_bytes()

    def run_cli(argv: list[str]) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [sys.executable, str(script), *argv],
            cwd=tmp_path,
            capture_output=True,
            text=True,
            check=False,
        )

    # Conflicting --output/--out paths must exit 2 and preserve both A and B
    # across valid payload, invalid exit code, bad UTF-8, and unknown flags.
    bytes_a = seed(output_a)
    output_b.write_text('{"unrelated": true}\n', encoding="utf-8")
    bytes_b = output_b.read_bytes()
    conflict_cases = [
        [*_recorder_argv(payload_path, output_a, exit_code=0), "--output", str(output_b)],
        [
            *_recorder_argv(payload_path, output_a, exit_code=0)[:-2],
            "--exit-code",
            "--not-an-exit",
            "--output",
            str(output_b),
        ],
        [*_recorder_argv(bad_utf8_path, output_a, exit_code=0), "--output", str(output_b)],
        ["--output", str(output_a), "--out", str(output_b), "--unknown-flag"],
        [f"--output={output_a}", f"--out={output_b}", "--unknown-flag"],
        [
            *_recorder_argv(payload_path, output_a, exit_code=0)[:-2],
            "--exit-code",
            "--output",
            str(output_b),
        ],
    ]
    for argv in conflict_cases:
        res = run_cli(argv)
        assert res.returncode == 2, f"expected rc=2 for {argv}, got {res.returncode}: {res.stderr}"
        assert "conflicting --output paths" in res.stderr
        assert output_a.read_bytes() == bytes_a
        assert output_b.read_bytes() == bytes_b

    # Missing/empty --output value makes the destination ambiguous -> preserve A
    for bad_out_args in (
        ["--output", str(output_a), "--output"],
        ["--output", str(output_a), "--output="],
        ["--output", str(output_a), "--out"],
    ):
        res = run_cli(bad_out_args)
        assert res.returncode == 2
        assert output_a.read_bytes() == bytes_a

    # Help (including unambiguous abbreviation) exits 0 and preserves A byte-for-byte
    for help_flag in ("--help", "-h", "--he"):
        res = run_cli(["--output", str(output_a), help_flag])
        assert res.returncode == 0
        assert output_a.read_bytes() == bytes_a

    # Duplicate same path (including normalized ./sub/../a.json and --out=) behaves as one destination
    (tmp_path / "sub").mkdir()
    equiv_a = str(tmp_path / "sub" / ".." / "a.json")
    for dup_args in (
        ["--output", str(output_a), "--output", str(output_a)],
        ["--output", str(output_a), f"--out={output_a}"],
        ["--output", str(output_a), "--output", equiv_a],
    ):
        seed(output_a)
        res_ok = run_cli([*_recorder_argv(payload_path, output_a, exit_code=0), *dup_args[2:]])
        assert res_ok.returncode == 0
        assert output_a.is_file()

        res_bad = run_cli([*dup_args, "--unknown-flag"])
        assert res_bad.returncode == 2
        assert not output_a.exists()

    # Negative filename (--output -1 and --out -1) is a valid path and cleaned up on failure
    neg_path = tmp_path / "-1"
    for opt_name in ("--output", "--out"):
        res_seed = run_cli(
            [
                "--payload",
                str(payload_path),
                opt_name,
                "-1",
                "--source-sha",
                "a" * 40,
                "--tree-sha",
                "b" * 40,
                "--command",
                "pw",
                "--version",
                "1.61.1",
                "--started-at",
                "2026-12-29T00:00:00Z",
                "--ended-at",
                "2026-12-29T00:00:05Z",
                "--exit-code",
                "0",
            ]
        )
        assert res_seed.returncode == 0
        assert neg_path.is_file()

        res_missing_exit = run_cli(
            [
                "--payload",
                str(payload_path),
                opt_name,
                "-1",
                "--source-sha",
                "a" * 40,
                "--tree-sha",
                "b" * 40,
                "--command",
                "pw",
                "--version",
                "1.61.1",
                "--started-at",
                "2026-12-29T00:00:00Z",
                "--ended-at",
                "2026-12-29T00:00:05Z",
                "--exit-code",
            ]
        )
        assert res_missing_exit.returncode == 2
        assert not neg_path.exists()


@pytest.mark.parametrize(
    "missing_field,expected_fragment",
    [
        ("retry", "attempt 0 retry is missing"),
        ("errors", "attempt 0 errors is missing"),
    ],
)
def test_checked_in_playwright_161_report_rejects_missing_retry_or_errors(
    tmp_path: Path, missing_field: str, expected_fragment: str
) -> None:
    report = json.loads(_checked_in_playwright_report())
    stripped_titles: list[str] = []

    def strip_first(suite: dict[str, Any]) -> bool:
        for spec in suite.get("specs", []):
            for test in spec.get("tests", []):
                for result in test.get("results", []):
                    if result.get("status") == "passed" and missing_field in result:
                        del result[missing_field]
                        stripped_titles.append(spec["title"])
                        return True
        for child in suite.get("suites", []):
            if strip_first(child):
                return True
        return False

    assert any(strip_first(suite) for suite in report["suites"])
    assert stripped_titles

    source = {"commit_sha": "a" * 40, "tree_sha": "b" * 40}
    payload_path = tmp_path / "payload.json"
    output_path = tmp_path / "raw_playwright_results.json"
    payload_path.write_text(json.dumps(report, ensure_ascii=False), encoding="utf-8")
    assert record_playwright_main(_recorder_argv(payload_path, output_path, source=source)) == 1
    artifact = json.loads(output_path.read_text(encoding="utf-8"))
    assert len(artifact["integrity_errors"]) == 1
    assert expected_fragment in artifact["integrity_errors"][0]
    assert validate_raw_artifact(artifact, "playwright", require_success=False) == []
    assert "raw playwright carries integrity errors" in validate_raw_artifact(
        artifact, "playwright", require_success=True
    )

    # Resealing without integrity_errors is rejected.
    artifact["integrity_errors"] = []
    seal_normalized(artifact, "normalized_artifact_sha256")
    assert "raw playwright integrity_errors do not exactly match parsed payload" in (
        validate_raw_artifact(artifact, "playwright", require_success=True)
    )


def test_full_playwright_report_checks_retry_and_errors_on_later_attempts_and_keeps_legacy() -> None:
    full_flaky = _single_playwright_payload(
        declared="flaky",
        attempts=[
            {"status": "failed", "duration": 1, "retry": 0, "errors": []},
            {"status": "passed", "duration": 1},
        ],
        stats={"expected": 0, "skipped": 0, "unexpected": 0, "flaky": 1},
    )
    full_flaky["config"] = {"version": "1.61.1", "projects": [{"name": "chromium", "id": "chromium"}]}
    full_flaky["errors"] = []
    full_flaky["suites"][0]["specs"][0]["ok"] = True
    _single_test(full_flaky)["projectId"] = "chromium"
    results, _counts_out, errors = parse_playwright_payload(full_flaky)
    assert results[0]["status"] == "malformed"
    assert errors == [
        f"{SINGLE_CASE}: attempt 1 retry is missing",
        f"{SINGLE_CASE}: attempt 1 errors is missing",
    ]

    # Legacy minimal format (no config metadata) omitting retry and errors stays accepted.
    legacy = _single_playwright_payload(
        declared="expected",
        attempts=[{"status": "passed", "duration": 1}],
    )
    legacy_results, _lc, legacy_errors = parse_playwright_payload(legacy)
    assert legacy_errors == []
    assert legacy_results[0]["status"] == "passed"

    legacy_projects_only = _single_playwright_payload(
        declared="expected",
        attempts=[{"status": "passed", "duration": 1}],
    )
    legacy_projects_only["config"] = {"projects": [{"name": "chromium"}]}
    lp_results, _lpc, lp_errors = parse_playwright_payload(legacy_projects_only)
    assert lp_errors == []
    assert lp_results[0]["status"] == "passed"


def _report_tests(report: dict[str, Any]) -> list[dict[str, Any]]:
    """Visit the actual reporter's nested suites, not just a synthetic first suite."""
    pending = list(report["suites"])
    tests = []
    while pending:
        suite = pending.pop(0)
        pending.extend(suite.get("suites", []))
        for spec in suite.get("specs", []):
            tests.extend(spec["tests"])
    return tests


@pytest.mark.parametrize("mutation", [
    "top-errors", "config-id", "both-ids", "invented-id", "downgrade-retry",
    "downgrade-errors", "retry-bool", "retry-float", "spec-ok",
])
def test_review_matrix_full_report_cannot_downgrade_or_change_identity(
    tmp_path: Path, mutation: str
) -> None:
    report = json.loads(_checked_in_playwright_report())
    test = _report_tests(report)[0]
    if mutation == "top-errors":
        report.pop("errors")
    elif mutation in {"config-id", "both-ids"}:
        report["config"]["projects"][0].pop("id")
        if mutation == "both-ids":
            for item in _report_tests(report):
                item.pop("projectId")
    elif mutation == "invented-id":
        report["config"]["projects"][0]["id"] = "chromium999"
        for item in _report_tests(report):
            item["projectId"] = "chromium999"
    elif mutation.startswith("downgrade-"):
        for key in ("version", "rootDir", "configFile", "reporter"):
            report["config"].pop(key, None)
        test["results"][0].pop(mutation.removeprefix("downgrade-"))
    elif mutation.startswith("retry-"):
        test["results"][0]["retry"] = False if mutation.endswith("bool") else 0.0
    else:
        pending = list(report["suites"])
        while pending:
            suite = pending.pop()
            pending.extend(suite.get("suites", []))
            if suite.get("specs"):
                suite["specs"][0]["ok"] = False
                break
    _r, _c, errors = parse_playwright_payload(report, expected_project="chromium")
    assert errors, mutation
    path, output = tmp_path / "payload.json", tmp_path / "a.json"
    path.write_text(_checked_in_playwright_report(), encoding="utf-8")
    argv = _recorder_argv(path, output)
    assert record_playwright_main(argv) == 0
    path.write_text(json.dumps(report), encoding="utf-8")
    assert record_playwright_main(argv) != 0
    assert validate_raw_artifact(read_json(output), "playwright", require_success=True)


@pytest.mark.parametrize("missing_field", ["config", "spec.ok"])
def test_full_report_missing_structure_has_exact_diagnostics(
    tmp_path: Path, missing_field: str
) -> None:
    report = json.loads(_checked_in_playwright_report())
    if missing_field == "config":
        del report["config"]
        expected = ["Playwright payload config is missing"]
    else:
        pending = list(report["suites"])
        while pending:
            suite = pending.pop(0)
            pending.extend(suite.get("suites", []))
            if suite.get("specs"):
                spec = suite["specs"][0]
                del spec["ok"]
                expected = [
                    f"{normalize_repo_path(spec['file'])}::{spec['title']}: spec ok is missing"
                ]
                break
        else:
            pytest.fail("complete reporter fixture has no specs")
    _results, _counts_out, errors = parse_playwright_payload(report, expected_project="chromium")
    assert errors == expected
    exit_code, artifact = _record_over_green(tmp_path, report)
    assert exit_code == 1
    assert artifact["integrity_errors"] == expected
    assert validate_raw_artifact(artifact, "playwright", require_success=False) == []
    assert validate_raw_artifact(artifact, "playwright", require_success=True) == [
        "raw playwright carries integrity errors"
    ]
    artifact["integrity_errors"] = []
    seal_normalized(artifact, "normalized_artifact_sha256")
    assert validate_raw_artifact(artifact, "playwright", require_success=False) == [
        "raw playwright integrity_errors do not exactly match parsed payload"
    ]


@pytest.mark.parametrize("terminal", ["bad", "1", "--output=b", "--out=b", "-1e400"])
def test_review_matrix_cli_later_zero_cannot_replace_bad_terminal(
    tmp_path: Path, terminal: str
) -> None:
    path, output, other = tmp_path / "payload.json", tmp_path / "a.json", tmp_path / "b"
    path.write_text(_checked_in_playwright_report(), encoding="utf-8")
    argv = _recorder_argv(path, output)
    other.write_bytes(b"unrelated B\n")
    assert record_playwright_main(argv) == 0
    assert record_playwright_main([*argv[:-2], "--exit-code", terminal, "--exit-code", "0"]) != 0
    assert not output.exists() or validate_raw_artifact(read_json(output), "playwright")
    assert other.read_bytes() == b"unrelated B\n"


def test_review_matrix_cli_default_and_physical_destinations(tmp_path: Path, monkeypatch) -> None:
    from delivery_toolchain.e2e import record_playwright_results as recorder

    monkeypatch.setattr(recorder, "ROOT", tmp_path)
    path = tmp_path / "payload.json"
    path.write_text(_checked_in_playwright_report(), encoding="utf-8")
    default = tmp_path / RAW_PLAYWRIGHT_PATH
    argv = _recorder_argv(path, default)
    del argv[2:4]  # default destination must also be identified on parse failure
    assert recorder.main(argv) == 0
    assert recorder.main(argv[:-1]) != 0
    assert not default.exists()


@pytest.mark.parametrize(
    "case",
    [
        "leaf-symlink",
        "absent-parent",
        "symlink-parent-dotdot",
        "parent-dir-alias",
        "existing-sub-dotdot",
    ],
)
@pytest.mark.parametrize("reversed_order", [False, True])
@pytest.mark.parametrize("mode", ["valid", "bad_utf8", "bad_flag"])
def test_record_playwright_results_cli_destination_identity_matrix(
    tmp_path: Path, case: str, reversed_order: bool, mode: str
) -> None:
    script = ROOT / "delivery_toolchain/e2e/record_playwright_results.py"
    payload_path = tmp_path / "payload.json"
    bad_utf8_path = tmp_path / "bad_utf8.json"
    payload_path.write_text(_checked_in_playwright_report(), encoding="utf-8")
    bad_utf8_path.write_bytes(b"\xff\xfe")

    def seed(path: Path) -> bytes:
        res = subprocess.run(
            [sys.executable, str(script), *_recorder_argv(payload_path, path, exit_code=0)],
            cwd=tmp_path,
            capture_output=True,
            text=True,
            check=False,
        )
        assert res.returncode == 0
        return path.read_bytes()

    expect_conflict = case in {"leaf-symlink", "absent-parent", "symlink-parent-dotdot"}
    if case == "leaf-symlink":
        target = tmp_path / "a.json"
        target_bytes = seed(target)
        leaf = tmp_path / "leaf.json"
        leaf.symlink_to(target)
        pair = ("leaf.json", "a.json")
        extra_paths = [leaf]
    elif case == "absent-parent":
        target = tmp_path / "a.json"
        target_bytes = seed(target)
        absent_dir = tmp_path / "absent"
        pair = ("absent/../a.json", "a.json")
        extra_paths = []
    elif case == "symlink-parent-dotdot":
        (tmp_path / "physical" / "child").mkdir(parents=True)
        (tmp_path / "link").symlink_to(
            tmp_path / "physical" / "child", target_is_directory=True
        )
        physical = tmp_path / "physical" / "a.json"
        other = tmp_path / "a.json"
        physical_bytes = seed(physical)
        other.write_bytes(b"unrelated B\n")
        pair = ("link/../a.json", "a.json")
        extra_paths = []
    elif case == "parent-dir-alias":
        real_dir = tmp_path / "real_dir"
        real_dir.mkdir()
        (tmp_path / "parent_link").symlink_to(real_dir, target_is_directory=True)
        target = real_dir / "a.json"
        seed(target)
        pair = ("parent_link/a.json", "real_dir/a.json")
        extra_paths = []
    else:
        (tmp_path / "sub").mkdir()
        target = tmp_path / "a.json"
        seed(target)
        pair = ("sub/../a.json", "a.json")
        extra_paths = []

    first_out, second_out = (pair[1], pair[0]) if reversed_order else pair
    if mode == "valid":
        argv = [
            *_recorder_argv(payload_path, Path(first_out), exit_code=0),
            f"--out={second_out}",
        ]
    elif mode == "bad_utf8":
        argv = [
            *_recorder_argv(bad_utf8_path, Path(first_out), exit_code=0),
            f"--out={second_out}",
        ]
    else:
        argv = ["--output", first_out, f"--out={second_out}", "--unknown-flag"]

    res = subprocess.run(
        [sys.executable, str(script), *argv],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        check=False,
    )
    if expect_conflict:
        assert res.returncode == 2, f"{case} rev={reversed_order} mode={mode}: {res.stderr}"
        assert "conflicting --output paths" in res.stderr
        if case == "leaf-symlink":
            assert target.read_bytes() == target_bytes
            assert extra_paths[0].is_symlink()
            assert extra_paths[0].resolve() == target.resolve()
        elif case == "absent-parent":
            assert target.read_bytes() == target_bytes
            assert not absent_dir.exists()
        else:
            assert physical.read_bytes() == physical_bytes
            assert other.read_bytes() == b"unrelated B\n"
    elif mode == "valid":
        assert res.returncode == 0, res.stderr
        assert target.is_file()
        assert validate_raw_artifact(read_json(target), "playwright", require_success=True) == []
    else:
        assert res.returncode != 0
        assert not target.exists()


@pytest.mark.parametrize(
    "keep_signal",
    ["stats.startTime", "stats.duration", "stats.both", "attempt.startTime"],
)
@pytest.mark.parametrize("teardown_errors", [False, True])
def test_full_report_native_stats_and_start_time_cannot_downgrade(
    tmp_path: Path, keep_signal: str, teardown_errors: bool
) -> None:
    report = json.loads(_checked_in_playwright_report())
    report.pop("config", None)
    report.pop("errors", None)
    if keep_signal == "stats.startTime":
        report["stats"].pop("duration", None)
    elif keep_signal == "stats.duration":
        report["stats"].pop("startTime", None)
    elif keep_signal == "attempt.startTime":
        report["stats"].pop("startTime", None)
        report["stats"].pop("duration", None)

    def strip_markers(suite: dict[str, Any]) -> None:
        for key in ("title", "line", "column"):
            suite.pop(key, None)
        for spec in suite.get("specs", []):
            for key in ("id", "tags", "line", "column", "ok"):
                spec.pop(key, None)
            for test in spec.get("tests", []):
                for key in ("timeout", "annotations", "projectId"):
                    test.pop(key, None)
                for attempt in test.get("results", []):
                    drop_keys = (
                        "workerIndex",
                        "parallelIndex",
                        "stdout",
                        "stderr",
                        "annotations",
                    )
                    for key in drop_keys:
                        attempt.pop(key, None)
                    if keep_signal != "attempt.startTime":
                        attempt.pop("startTime", None)
        for child in suite.get("suites", []):
            strip_markers(child)

    for suite in report["suites"]:
        strip_markers(suite)

    if teardown_errors:
        report["errors"] = [{"message": "globalTeardown failed"}]

    _results, _counts_out, errors = parse_playwright_payload(
        report, expected_project="chromium"
    )
    if teardown_errors:
        assert any("globalTeardown failed" in e for e in errors)
    else:
        assert "Playwright payload errors is missing" in errors

    exit_code, artifact = _record_over_green(tmp_path, report)
    assert exit_code == 1
    assert validate_raw_artifact(artifact, "playwright", require_success=False) == []
    assert "raw playwright carries integrity errors" in validate_raw_artifact(
        artifact, "playwright", require_success=True
    )

    # Resealing without integrity_errors must remain rejected.
    artifact["integrity_errors"] = []
    seal_normalized(artifact, "normalized_artifact_sha256")
    assert validate_raw_artifact(artifact, "playwright", require_success=False) == [
        "raw playwright integrity_errors do not exactly match parsed payload"
    ]

    # Repackaging into a full packet must fail validation too.
    repo = _clone_packet_repo(tmp_path / "packet")
    source = source_identity(repo)
    pw_payload_path = tmp_path / "pw_packet_payload.json"
    pw_payload_path.write_text(json.dumps(report), encoding="utf-8")
    assert (
        record_playwright_main(
            _recorder_argv(
                pw_payload_path,
                repo / RAW_PLAYWRIGHT_PATH,
                exit_code=0,
                source=source,
            )
        )
        == 1
    )
    generate_receipt(repo)
    packet_errors = validate_receipt_packet(repo, allow_worktree_evidence=True)
    assert any("raw playwright carries integrity errors" in e for e in packet_errors)


@pytest.mark.parametrize("mutation", ["file-array", "line-negative-float", "column-missing", "null-member", "long-line"])
def test_review_matrix_error_members_and_locations_are_validated(mutation: str) -> None:
    loc = {"file": "/repo/tests/e2e/example.spec.ts", "line": 5, "column": 1}
    stack = "Error: boom\n    at /repo/tests/e2e/example.spec.ts:5:1"
    attempt = {"status": "failed", "retry": 0, "error": {"message": "Error: boom", "location": copy.deepcopy(loc)},
               "errors": [{"message": "Error: boom", "location": copy.deepcopy(loc)}]}
    if mutation == "null-member":
        attempt["errors"].append(None)
    elif mutation == "long-line":
        stack = stack.replace(":5:1", ":" + "9" * 4500 + ":1")
        attempt["error"]["stack"] = stack
        attempt["errors"][0]["message"] = stack
    else:
        for location in (attempt["error"]["location"], attempt["errors"][0]["location"]):
            if mutation == "file-array":
                location["file"] = []
            elif mutation == "line-negative-float":
                location["line"] = -1.0
            else:
                location.pop("column")
    payload = _single_playwright_payload(declared="unexpected", attempts=[attempt],
        stats={"expected": 0, "unexpected": 1, "flaky": 0, "skipped": 0})
    _r, _c, errors = parse_playwright_payload(payload)
    assert errors and any("attempt 0" in error for error in errors)


@pytest.mark.parametrize("checkout", ["/work/repo", "/srv/tests/e2e/checkout"])
def test_reporter_paths_resolve_against_the_reports_own_root(checkout: str) -> None:
    payload = _single_playwright_payload()
    payload["config"] = {"rootDir": f"{checkout}/tests/e2e"}
    spec = payload["suites"][0]["specs"][0]
    spec["file"] = f"{checkout}/tests/e2e/nested/example.spec.ts"
    results, _counts, _errors = parse_playwright_payload(payload)
    assert [item["test_id"] for item in results] == [
        "tests/e2e/nested/example.spec.ts::single case"
    ]


def _packet_of_one_runner(path: Path) -> tuple[Path, dict[str, Any]]:
    """A packet whose browser artifact carries the runner's native record."""
    repo = _clone_packet_repo(path)
    raw = repo / RAW_PLAYWRIGHT_PATH
    artifact = json.loads(raw.read_text(encoding="utf-8"))
    artifact["native_verification"] = _valid_native_verification(
        run_id="run-1", source=artifact["source"]
    )
    seal_normalized(artifact, "normalized_artifact_sha256")
    _write_packet_artifact(repo, "playwright", artifact)
    return repo, {
        "run_id": "run-1",
        "started_at": "2026-07-31T00:00:00Z",
        "environment": PRODUCT_ENVIRONMENT,
        "stage_exit_codes": dict.fromkeys(PRODUCT_RUNNER_STAGES, 0),
        "runner_exit_code": 0,
        "cleanup_exit_code": 0,
    }


def test_receipt_records_that_its_own_runner_finished(tmp_path: Path) -> None:
    repo, completion = _packet_of_one_runner(tmp_path)
    # Both artifacts of the synthetic packet hold the same minute; a real runner
    # starts the Python stage after the browser stage ended.
    pytest_artifact = json.loads((repo / RAW_PYTEST_PATH).read_text(encoding="utf-8"))
    pytest_artifact["run_id"] = "run-1"
    pytest_artifact["environment"] = PRODUCT_ENVIRONMENT
    pytest_artifact["run"].update(
        started_at="2026-07-31T00:01:00Z", ended_at="2026-07-31T00:02:00Z"
    )
    seal_normalized(pytest_artifact, "normalized_artifact_sha256")
    _write_packet_artifact(repo, "pytest", pytest_artifact)
    receipt = generate_receipt(repo, runner_completion=completion)
    assert receipt["status"] == "passed", receipt["validation_errors"]
    assert receipt["runner_completion"] == completion
    assert validate_receipt_packet(repo, allow_worktree_evidence=True) == []

    for label, change, expected in (
        ("other run", {"run_id": "run-0"}, "is not the native_verification run_id"),
        ("claims staging", {"environment": "live_staging"},
         "receipt runner_completion environment is 'live_staging', expected 'isolated_stack'"),
        ("late start", {"started_at": "2026-07-31T00:00:30Z"}, "precedes runner start"),
        ("no start", {"started_at": None}, "must be a strict UTC timestamp"),
        ("no environment", {"environment": None}, "environment is None, expected 'isolated_stack'"),
        *(
            (f"{field} {code!r}", {field: code}, f"{field} is {code!r}, expected 0")
            for field in ("runner_exit_code", "cleanup_exit_code") for code in (1, 143, None, False)
        ),
        ("lost stage", {"stage_exit_codes": {"playwright": 0}}, "must hold exactly the stages"),
        *(
            (f"{stage} {code!r}", {"stage_exit_codes": {**completion["stage_exit_codes"], stage: code}},
             f"stage {stage} exited {code!r}")
            for stage, code in (*((stage, 1) for stage in PRODUCT_RUNNER_STAGES), ("pytest", False))
        ),
    ):
        receipt = generate_receipt(repo, runner_completion={**completion, **change})
        assert receipt["status"] == "failed" and receipt["exit_code"] == 1, label
        assert any(expected in error for error in receipt["validation_errors"]), label
        assert any(
            expected in error
            for error in validate_receipt_packet(repo, allow_worktree_evidence=True)
        ), label


def test_receipt_of_mixed_artifacts_is_not_one_finished_run(tmp_path: Path) -> None:
    # The Python artifact of an earlier minute was left beside a newer browser one.
    repo, completion = _packet_of_one_runner(tmp_path)
    receipt = generate_receipt(repo, runner_completion=completion)
    assert receipt["status"] == "failed"
    assert any("artifacts of different runs" in error for error in receipt["validation_errors"])


@pytest.mark.parametrize("run_id,expected", [("run-0", "'run-0'"), (None, "None")])
def test_python_results_of_another_execution_do_not_complete_a_run(
    tmp_path: Path, run_id: str | None, expected: str
) -> None:
    repo, completion = _packet_of_one_runner(tmp_path)
    artifact = json.loads((repo / RAW_PYTEST_PATH).read_text(encoding="utf-8"))
    # Its times fit the browser stage; only the execution id tells it apart.
    artifact["environment"] = PRODUCT_ENVIRONMENT
    artifact["run"].update(started_at="2026-07-31T00:01:00Z", ended_at="2026-07-31T00:02:00Z")
    if run_id is not None:
        artifact["run_id"] = run_id
    seal_normalized(artifact, "normalized_artifact_sha256")
    _write_packet_artifact(repo, "pytest", artifact)
    receipt = generate_receipt(repo, runner_completion=completion)
    assert receipt["status"] == "failed"
    assert receipt["validation_errors"] == [
        f"receipt runner_completion run_id 'run-1' is not the pytest artifact run_id {expected}"
    ]


@pytest.mark.parametrize("exit_code", [0, 1])
def test_pytest_stage_seals_only_what_it_ran_itself(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, exit_code: int
) -> None:
    published = tmp_path / RAW_PYTEST_PATH

    def stage(*, output_path: Path) -> int:
        assert output_path != published
        output_path.write_text(json.dumps({"runner": "pytest", "marker": "this run"}), encoding="utf-8")
        return exit_code

    monkeypatch.setattr("delivery_toolchain.e2e.run_python_e2e_tests.run_python_tests", stage)
    assert run_pytest_stage("run-7", published) == exit_code
    artifact = json.loads(published.read_text(encoding="utf-8"))
    assert (artifact["run_id"], artifact["environment"], artifact["marker"]) == (
        "run-7",
        PRODUCT_ENVIRONMENT,
        "this run",
    )
    assert artifact["normalized_artifact_sha256"] == normalized_hash(artifact, "normalized_artifact_sha256")
    assert [path.name for path in published.parent.iterdir()] == [published.name]

    # Neither a later stage nor one that produced nothing touches what is there.
    earlier = published.read_bytes()
    published.unlink()
    for run_id, refusal in (("run-8", FileExistsError), ("run-9", FileNotFoundError)):
        published.write_bytes(earlier)
        with pytest.raises(refusal):
            run_pytest_stage(run_id, published)
        assert published.read_bytes() == earlier
        assert [path.name for path in published.parent.iterdir()] == [published.name]
        monkeypatch.setattr("delivery_toolchain.e2e.run_python_e2e_tests.run_python_tests", lambda *, output_path: 0)


def test_receipt_command_line_only_diagnoses_and_never_completes_a_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    repo, _ = _packet_of_one_runner(tmp_path / "repo")
    monkeypatch.setattr("delivery_toolchain.e2e.generate_product_e2e_receipt.ROOT", repo)
    published = (repo / RECEIPT_PATH).read_bytes()
    private = tmp_path / "diagnosis.json"
    monkeypatch.setattr(
        "delivery_toolchain.e2e.generate_product_e2e_receipt.generate_receipt",
        functools.partial(receipt_generator.generate_receipt, repo),
    )
    assert generate_receipt_main(["--output", str(private)]) == 0
    assert "Diagnosis only" in capsys.readouterr().out
    receipt = json.loads(private.read_text(encoding="utf-8"))
    assert receipt["status"] == "passed" and "runner_completion" not in receipt

    # It only creates: whatever a name already stands for, a dangling link included, stays.
    diagnosed = private.read_bytes()
    (tmp_path / "link.json").symlink_to(private)
    (tmp_path / "hard.json").hardlink_to(private)
    (tmp_path / "nowhere.json").symlink_to(tmp_path / "missing.json")
    for taken in ("diagnosis.json", "link.json", "hard.json", "nowhere.json", "../" + tmp_path.name + "/diagnosis.json"):
        for stage in ([], ["--pytest-stage", "--run-id", "run-1"]):
            with pytest.raises(SystemExit) as stopped:
                generate_receipt_main(["--output", str(tmp_path / taken), *stage])
            assert stopped.value.code == 2 and "already exists" in capsys.readouterr().err, taken
    assert private.read_bytes() == diagnosed and not (tmp_path / "missing.json").exists()
    (tmp_path / "hard.json").unlink()
    private.unlink()

    # How a run ended is not something a caller may state, nor may it choose a public file.
    for refused in (
        [],
        ["--run-id", "run-1"],
        ["--output", str(private), "--run-id", "run-1"],
        ["--output", str(private), "--pytest-stage"],
        *(["--output", str(private), *claim] for claim in (
            ["--started-at", "2026-07-31T00:00:00Z"], ["--runner-exit", "0"], ["--cleanup-exit", "0"],
            ["--stage", "pytest=0"], ["--environment", "live_staging"],
        )),
        *(["--output", str(repo / name), *stage] for name in (RAW_PLAYWRIGHT_PATH, RAW_PYTEST_PATH, RECEIPT_PATH)
          for stage in ([], ["--pytest-stage", "--run-id", "run-1"])),
        ["--output", str(repo / "docs/../docs/evidence/e2e/../e2e" / Path(RECEIPT_PATH).name)],
    ):
        with pytest.raises(SystemExit) as stopped:
            generate_receipt_main(refused)
        assert stopped.value.code == 2, refused
    assert not private.exists() and (repo / RECEIPT_PATH).read_bytes() == published
    capsys.readouterr()


@pytest.mark.parametrize("claimed", [("native",), ("pytest",), ("completion",), ("native", "pytest", "completion")])
def test_packet_that_claims_staging_is_refused_however_consistent(tmp_path: Path, claimed: tuple[str, ...]) -> None:
    repo, completion = _packet_of_one_runner(tmp_path)
    for name, path in (("native", RAW_PLAYWRIGHT_PATH), ("pytest", RAW_PYTEST_PATH)):
        artifact = json.loads((repo / path).read_text(encoding="utf-8"))
        if name == "pytest":
            artifact.update(run_id="run-1", environment=PRODUCT_ENVIRONMENT)
            artifact["run"].update(started_at="2026-07-31T00:01:00Z", ended_at="2026-07-31T00:02:00Z")
        if name in claimed:
            (artifact["native_verification"] if name == "native" else artifact)["environment"] = "live_staging"
        seal_normalized(artifact, "normalized_artifact_sha256")
        _write_packet_artifact(repo, "playwright" if name == "native" else name, artifact)
    if "completion" in claimed:
        completion["environment"] = "live_staging"
    receipt = generate_receipt(repo, runner_completion=completion)
    assert receipt["status"] == "failed"
    assert any("'live_staging', expected 'isolated_stack'" in error for error in receipt["validation_errors"])
    assert validate_receipt_packet(repo, allow_worktree_evidence=True) != []


def test_product_case_listing_names_each_selected_case_or_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    real, listings = subprocess.run, []
    monkeypatch.setattr(subprocess, "run", lambda *args, **kwargs: listings.append(real(*args, **kwargs)) or listings[-1])
    listed = list_product_playwright_cases(ROOT)
    assert len(listed) == 130 and {ref.split("::")[0] for ref in listed} == set(CANONICAL_SPEC_INVENTORY)
    assert {ref for scenario in E2E_SCENARIOS for ref in scenario.automation_refs if ".spec.ts::" in ref} <= listed
    with pytest.raises(ValueError, match="--list failed"):  # no Playwright there
        list_product_playwright_cases(tmp_path)

    # The real output again, with one contradiction each. No case has an attempt, and that
    # is not one of them; except for the lost case the totals stay 130 in 18.
    original = listings[0].stdout

    def specs(node: dict[str, Any]) -> list[dict[str, Any]]:
        return node.get("specs", []) + [spec for child in node.get("suites", []) for spec in specs(child)]

    def lose_a_case(listing: dict[str, Any]) -> None:
        next(suite for suite in listing["suites"] if len(suite["specs"]) > 1)["specs"].pop()
        listing["stats"]["skipped"] -= 1

    for change, expected in (
        (lambda listing: None, None),
        (lambda listing: specs(listing)[0]["tests"][0].update(projectId="firefox"), "is not declared for project"),
        (lambda listing: specs(listing)[0]["tests"][0].update(projectName="firefox"), "is not the recorded project"),
        (lambda listing: listing["config"]["projects"][0].update(id="firefox"), "does not belong to project"),
        (lambda listing: listing["config"].update(projects=[]), "is not in config.projects"),
        (lambda listing: listing["errors"].append({"message": "no tests found"}), "top-level error"),
        (lambda listing: listing["stats"].update(skipped=129), "contradicts parsed count 130"),
        (lambda listing: specs(listing)[0].update(ok=False), "contradicts test statuses"),
        (lambda listing: listing["suites"][0].pop("file"), "suite names no file and no suite around it does"),
        (lambda listing: specs(listing)[0]["tests"][0].pop("results"), "test results is missing"),
        (lose_a_case, "gave 129 tests in 18 files, expected 130 in 18"),
    ):
        listing = json.loads(original)
        change(listing)
        changed = subprocess.CompletedProcess([], 0, stdout=json.dumps(listing).encode())
        monkeypatch.setattr(subprocess, "run", lambda *args, changed=changed, **kwargs: changed)
        if expected is None:
            assert list_product_playwright_cases(ROOT) == listed
            continue
        with pytest.raises(ValueError, match=re.escape(expected)):
            list_product_playwright_cases(ROOT)


def test_write_whole_concurrent_writers_and_single_read_generation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import concurrent.futures
    import threading

    from delivery_toolchain.e2e import generate_product_e2e_receipt as generator

    pub_dir = tmp_path / "pub"
    pub_dir.mkdir()
    target = pub_dir / "receipt.json"
    corrupt: list[str] = []
    written: list[int] = []
    stop = threading.Event()

    def reader() -> None:
        while not stop.is_set():
            if target.exists():
                try:
                    data = json.loads(target.read_text(encoding="utf-8"))
                    assert "writer" in data and len(data["pad"]) == 2048
                except Exception as exc:  # pragma: no cover - captured for assertion
                    corrupt.append(f"{type(exc).__name__}: {exc}")

    def writer(wid: int) -> None:
        for index in range(30):
            try:
                generator._write_whole(target, {"writer": wid, "index": index, "pad": "x" * 2048})
                written.append(wid)
            except FileExistsError:
                continue

    thread = threading.Thread(target=reader)
    thread.start()
    try:
        with concurrent.futures.ThreadPoolExecutor(max_workers=4) as executor:
            for future in [executor.submit(writer, wid) for wid in range(4)]:
                future.result()
    finally:
        stop.set()
        thread.join()
    assert corrupt == []
    # The first one created the file; none of the other 119 replaced it.
    assert written == [json.loads(target.read_text(encoding="utf-8"))["writer"]]
    assert [path.name for path in pub_dir.iterdir()] == ["receipt.json"]

    # Swapping the raw file after the single read cannot mismatch digest and parsed content.
    repo = _clone_packet_repo(tmp_path / "swap")
    pw_path = repo / RAW_PLAYWRIGHT_PATH
    original_bytes = pw_path.read_bytes()
    swapped = json.loads(original_bytes.decode("utf-8"))
    swapped["run"]["version"] = "Version 9.9.9"
    seal_normalized(swapped, "normalized_artifact_sha256")
    swapped_bytes = json.dumps(swapped, ensure_ascii=False, indent=2).encode("utf-8")
    real_read_bytes = Path.read_bytes
    reads = 0

    def read_once_then_swap(self: Path) -> bytes:
        nonlocal reads
        data = real_read_bytes(self)
        if self == pw_path:
            reads += 1
            self.write_bytes(swapped_bytes)
        return data

    monkeypatch.setattr(Path, "read_bytes", read_once_then_swap)
    receipt = generate_receipt(repo)
    assert reads == 1
    pw_entry = next(entry for entry in receipt["artifacts"] if entry["runner"] == "playwright")
    assert pw_entry["sha256"] == sha256_bytes(original_bytes)
    assert pw_entry["version"] == json.loads(original_bytes.decode("utf-8"))["run"]["version"]
