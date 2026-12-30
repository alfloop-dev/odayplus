#!/usr/bin/env python3
"""Diagnose the two raw product E2E artifacts of this checkout.

This command writes a receipt without ``runner_completion`` to a private file: it
says what the two files hold, not that a run ended well. ``run_product_e2e.sh``
alone observes that, and publishes the completed receipt itself.
"""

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
    PRODUCT_ENVIRONMENT,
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


def run_pytest_stage(run_id: str, output_path: Path) -> int:
    """Run the Python stage into a private file and seal it with this run's id.

    Only output this very call produced gets the id. An earlier file at
    ``output_path`` is never read, so its result cannot be relabelled as this one.
    """
    from delivery_toolchain.e2e.run_python_e2e_tests import run_python_tests

    with tempfile.TemporaryDirectory(prefix="odp-pytest-stage-") as scratch:
        private = Path(scratch) / Path(RAW_PYTEST_PATH).name
        exit_code = run_python_tests(output_path=private)
        artifact = decode_strict_json_bytes(private.read_bytes())
        if not isinstance(artifact, dict):
            raise ValueError(f"{private} must contain a JSON object")
    artifact["run_id"] = run_id
    artifact["environment"] = PRODUCT_ENVIRONMENT
    _write_whole(output_path, seal_normalized(artifact, "normalized_artifact_sha256"))
    return exit_code


def generate_receipt(
    root: Path = ROOT,
    *,
    runner_completion: dict[str, Any] | None = None,
    output_path: Path | None = None,
) -> dict[str, Any]:
    """Build the receipt of the two raw artifacts in ``root``.

    Only the last step of ``run_product_e2e.sh`` supplies ``runner_completion``; the
    command line below cannot. That runner also publishes the file itself.
    """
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
    output_path = output_path or root / RECEIPT_PATH
    # Publishing is the last step: a closed output must fail before it, not after.
    print(
        f"Writing receipt to {output_path} "
        f"(status={receipt['status']}, errors={len(validation_errors)})",
        flush=True,
    )
    _write_whole(output_path, receipt)
    return receipt


def _is_public_receipt(output: Path) -> bool:
    """Whether ``output``, however it is spelled, is one of the three files a runner publishes."""
    named = {output.resolve(), output.parent.resolve() / output.name}
    for public in (ROOT / RAW_PLAYWRIGHT_PATH, ROOT / RAW_PYTEST_PATH, ROOT / RECEIPT_PATH):
        if named & {public.resolve(), public.parent.resolve() / public.name}:
            return True
        if output.exists() and public.exists() and output.samefile(public):
            return True
    return False


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, required=True, help="private file to write")
    parser.add_argument(
        "--pytest-stage", action="store_true", help="run the Python stage for --run-id and stop"
    )
    parser.add_argument("--run-id", help="with --pytest-stage: ODP_E2E_RUN_ID of the runner calling this")
    args = parser.parse_args(argv)
    if args.pytest_stage != bool(args.run_id):
        parser.error("--pytest-stage and --run-id belong together")
    if _is_public_receipt(args.output):
        parser.error("--output is a public receipt file: only run_product_e2e.sh publishes those")
    if args.pytest_stage:
        return run_pytest_stage(args.run_id, args.output)
    receipt = generate_receipt(output_path=args.output)
    print("Diagnosis only: without runner_completion this is no evidence of a finished run")
    return int(receipt["exit_code"])


if __name__ == "__main__":
    raise SystemExit(main())
