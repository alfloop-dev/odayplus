#!/usr/bin/env python3
"""Generate a product E2E receipt from two sealed, exact-source raw artifacts."""

from __future__ import annotations

import argparse
import json
import os
import sys
import tempfile
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from delivery_toolchain.e2e.product_e2e_receipt import (
    PRODUCT_ENVIRONMENT_ISOLATED,
    PRODUCT_ENVIRONMENT_LIVE,
    RAW_PLAYWRIGHT_PATH,
    RAW_PYTEST_PATH,
    RECEIPT_PATH,
    SCHEMA_VERSION,
    bind_scenarios,
    decode_strict_json_bytes,
    expected_aggregate_counts,
    iso_now,
    seal_normalized,
    sha256_bytes,
    validate_raw_artifact,
    validate_runner_completion,
    verify_evidence_relationship,
)


def _write_whole(path: Path, value: dict[str, Any]) -> None:
    """Publish a complete file atomically using a per-call temp file."""
    path.parent.mkdir(parents=True, exist_ok=True)
    encoded = (json.dumps(value, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
    fd, tmp_name = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".tmp")
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(encoded)
        os.replace(tmp_name, path)
    except BaseException:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def run_pytest_stage(
    run_id: str,
    root: Path = ROOT,
    *,
    environment: str = PRODUCT_ENVIRONMENT_ISOLATED,
) -> int:
    """Run the Python stage into a private file and seal it with this run's id.

    Only output this very call produced gets the id. A file already in ``root`` is
    never read, so an earlier run's result cannot be relabelled as this one.
    """
    if environment not in (PRODUCT_ENVIRONMENT_ISOLATED, PRODUCT_ENVIRONMENT_LIVE):
        raise ValueError(f"unrecognised pytest stage environment: {environment!r}")
    from delivery_toolchain.e2e.run_python_e2e_tests import run_python_tests

    with tempfile.TemporaryDirectory(prefix="odp-pytest-stage-") as scratch:
        private = Path(scratch) / Path(RAW_PYTEST_PATH).name
        exit_code = run_python_tests(output_path=private)
        artifact = decode_strict_json_bytes(private.read_bytes())
        if not isinstance(artifact, dict):
            raise ValueError(f"{private} must contain a JSON object")
    artifact["run_id"] = run_id
    artifact["environment"] = environment
    _write_whole(root / RAW_PYTEST_PATH, seal_normalized(artifact, "normalized_artifact_sha256"))
    return exit_code


def generate_receipt(
    root: Path = ROOT, *, runner_completion: dict[str, Any] | None = None
) -> dict[str, Any]:
    """Build the receipt; only the runner's supervisor can supply ``runner_completion``."""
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
        artifact = decode_strict_json_bytes(raw_bytes)
        if not isinstance(artifact, dict):
            raise ValueError(f"{path} must contain a JSON object")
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
    # Publishing is the last step: a closed output must fail before it, not after.
    print(
        f"Writing receipt to {output_path} "
        f"(status={receipt['status']}, errors={len(validation_errors)})",
        flush=True,
    )
    _write_whole(output_path, receipt)
    return receipt


def _stage(value: str) -> tuple[str, int]:
    name, _, code = value.partition("=")
    return name, int(code)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--run-id", help="ODP_E2E_RUN_ID of the runner calling this")
    parser.add_argument(
        "--pytest-stage", action="store_true", help="run the Python stage for --run-id and stop"
    )
    parser.add_argument("--started-at", help="UTC start of that runner")
    parser.add_argument("--environment", help="what the runner tested: its own stack or live staging")
    parser.add_argument("--runner-exit", type=int, help="observed exit of the process that ran the stages")
    parser.add_argument("--cleanup-exit", type=int, help="exit of the teardown that followed it")
    parser.add_argument("--stage", action="append", type=_stage, default=[], metavar="NAME=EXIT_CODE")
    args = parser.parse_args(argv)
    if args.pytest_stage:
        if not args.run_id:
            parser.error("--pytest-stage needs --run-id")
        env = args.environment or PRODUCT_ENVIRONMENT_ISOLATED
        if env not in (PRODUCT_ENVIRONMENT_ISOLATED, PRODUCT_ENVIRONMENT_LIVE):
            parser.error(f"unrecognised --environment: {env!r}")
        return run_pytest_stage(args.run_id, environment=env)
    completion = None
    if args.run_id is not None or args.started_at is not None or args.stage:
        completion = {
            "run_id": args.run_id,
            "started_at": args.started_at,
            "environment": args.environment,
            "stage_exit_codes": dict(args.stage),
            "runner_exit_code": args.runner_exit,
            "cleanup_exit_code": args.cleanup_exit,
        }
    return int(generate_receipt(runner_completion=completion)["exit_code"])


if __name__ == "__main__":
    raise SystemExit(main())
