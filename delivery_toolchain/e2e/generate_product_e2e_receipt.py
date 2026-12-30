#!/usr/bin/env python3
"""Generate a product E2E receipt from two sealed, exact-source raw artifacts."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from delivery_toolchain.e2e.product_e2e_receipt import (
    RAW_PLAYWRIGHT_PATH,
    RAW_PYTEST_PATH,
    RECEIPT_PATH,
    SCHEMA_VERSION,
    bind_scenarios,
    expected_aggregate_counts,
    iso_now,
    read_json,
    seal_normalized,
    sha256_bytes,
    validate_raw_artifact,
    validate_runner_completion,
    verify_evidence_relationship,
)


def generate_receipt(
    root: Path = ROOT, *, runner_completion: dict[str, Any] | None = None
) -> dict[str, Any]:
    """Build the receipt; only the runner itself can supply ``runner_completion``."""
    paths = {
        "playwright": root / RAW_PLAYWRIGHT_PATH,
        "pytest": root / RAW_PYTEST_PATH,
    }
    artifacts: dict[str, dict[str, Any]] = {}
    artifact_hashes: dict[str, str] = {}
    validation_errors: list[str] = []
    for runner, path in paths.items():
        if not path.is_file():
            raise FileNotFoundError(f"raw {runner} artifact missing: {path}")
        raw_bytes = path.read_bytes()
        artifact_hashes[runner] = sha256_bytes(raw_bytes)
        artifact = read_json(path)
        artifacts[runner] = artifact
        validation_errors.extend(validate_raw_artifact(artifact, runner))

    sources = [artifact.get("source") for artifact in artifacts.values()]
    tested_source = sources[0]
    if tested_source != sources[1]:
        validation_errors.append(
            "Playwright and Pytest artifacts do not share the exact source/tree"
        )
    evidence_proof: dict[str, Any] = {}
    if isinstance(tested_source, dict):
        evidence_proof, proof_errors = verify_evidence_relationship(
            root, tested_source, allow_worktree_evidence=True
        )
        validation_errors.extend(proof_errors)
    else:
        validation_errors.append("raw artifacts have no valid tested source")
        tested_source = {}

    scenario_results, binding_errors = bind_scenarios(artifacts, artifact_hashes)
    validation_errors.extend(binding_errors)
    runner_counts = {runner: artifact.get("counts") for runner, artifact in artifacts.items()}
    generated_at = iso_now()
    completion = {} if runner_completion is None else {"runner_completion": runner_completion}
    if completion:
        validation_errors.extend(
            validate_runner_completion({"generated_at": generated_at, **completion}, artifacts)
        )
    receipt: dict[str, Any] = {
        "schema_version": SCHEMA_VERSION,
        "receipt_id": "ODP-PRODUCT-E2E-RECEIPT-002",
        "task_id": "ODP-PLAN-ACCEPTANCE-REAL-EXEC-001",
        "run_id": f"product-e2e-{generated_at}",
        "generated_at": generated_at,
        **completion,
        "tested_source": tested_source,
        "evidence_proof_at_generation": evidence_proof,
        "artifacts": [
            {
                "runner": runner,
                "path": (RAW_PLAYWRIGHT_PATH if runner == "playwright" else RAW_PYTEST_PATH),
                "sha256": artifact_hashes[runner],
                "normalized_artifact_sha256": artifact.get("normalized_artifact_sha256"),
                **{
                    field: artifact.get("run", {}).get(field)
                    for field in (
                        "command",
                        "version",
                        "started_at",
                        "ended_at",
                        "exit_code",
                        "environment",
                    )
                },
            }
            for runner, artifact in artifacts.items()
        ],
        "runner_counts": runner_counts,
        "aggregate_counts": expected_aggregate_counts(artifacts),
        "scenario_results": scenario_results,
        "validation_errors": validation_errors,
        "exit_code": 0 if not validation_errors else 1,
        "status": "passed" if not validation_errors else "failed",
    }
    seal_normalized(receipt, "normalized_receipt_sha256")
    output_path = root / RECEIPT_PATH
    output_path.parent.mkdir(parents=True, exist_ok=True)
    output_path.write_text(
        json.dumps(receipt, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    print(
        f"Receipt written to {output_path} "
        f"(status={receipt['status']}, errors={len(validation_errors)})"
    )
    return receipt


def _stage(value: str) -> tuple[str, int]:
    name, _, code = value.partition("=")
    return name, int(code)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--run-id", help="ODP_E2E_RUN_ID of the runner calling this as its last step")
    parser.add_argument("--started-at", help="UTC start of that runner")
    parser.add_argument("--stage", action="append", type=_stage, default=[], metavar="NAME=EXIT_CODE")
    args = parser.parse_args(argv)
    completion = None
    if args.run_id is not None or args.started_at is not None or args.stage:
        completion = {
            "run_id": args.run_id,
            "started_at": args.started_at,
            "stage_exit_codes": dict(args.stage),
        }
    return int(generate_receipt(runner_completion=completion)["exit_code"])


if __name__ == "__main__":
    raise SystemExit(main())
