#!/usr/bin/env python3
"""Verify product CI parallel lane results.

This script acts as the verification gate for the required 'product' aggregator job
in GitHub Actions CI. It inspects the `needs` payload from GitHub Actions to ensure:
1. `change-scope` succeeded.
2. If scope is 'development_tooling', product lanes may be skipped.
3. If scope is 'product_or_mixed', ALL required product lanes must exist and report
   'success'. Any failure, cancellation, missing lane, or unexpected skip fails closed.
4. If a `dev` push reuses a merge_group run, every lane must be skipped instead.

It also owns the rule for that reuse: which jobs a merge_group run must show for a
later `dev` push of the same commit to stand on it (`find_queue_run`), and what a
finished push must show before the automatic dev release accepts it (`check_push_run`).
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
from collections.abc import Callable
from pathlib import Path
from typing import Any

REQUIRED_PRODUCT_LANES = (
    "product-lint-unit",
    "product-db",
    "product-api-contract",
    "product-security",
    "product-node",
)

E2E_LANES = ("product-e2e-acceptance", "product-e2e-supplemental")
# The matrix of `orchestrator-shard` in ci.yml. A test compares the two.
ORCHESTRATOR_SHARDS = (
    "supervisor", "worker-failure-policy", "dispatch-policy", "watch-events", "ai-status",
    "orchestrator-other", "tooling", "rest", "live-business-journeys",
    "live-journey-evidence-coverage", "visual-audit-capture",
)
# What tooling scope skips, and with the shards everything a reused push skips.
PRODUCT_SCOPE_LANES = (*REQUIRED_PRODUCT_LANES, "performance-gate", *E2E_LANES)
REUSABLE_LANES = ("orchestrator-shard", *PRODUCT_SCOPE_LANES)
RELEASE_JOB = "Request automatic dev release after checks"
CI_WORKFLOW = ".github/workflows/ci.yml"


def expected_queue_jobs(scope: str) -> dict[str, str]:
    """Every job, with its result, of a merge_group run that fully covers ``scope``."""
    # Imported here because ci.yml also runs this file as a plain script.
    from delivery_toolchain.governance.verify_ci_shards import PARTS

    if scope not in ("product_or_mixed", "development_tooling"):
        raise ValueError(f"Unknown change scope {scope!r}.")
    parts = [str(index) for index in range(PARTS)]
    matrices = {"product-lint-unit": ["lint", *parts], "product-db": parts}
    product = "success" if scope == "product_or_mixed" else "skipped"
    jobs = dict.fromkeys(("freeze-policy / select", "change-scope", "orchestrator", "product"), "success")
    jobs |= {f"orchestrator-shard ({shard})": "success" for shard in ORCHESTRATOR_SHARDS}
    jobs |= {"product-e2e-gate": product, RELEASE_JOB: "skipped"}
    for lane in PRODUCT_SCOPE_LANES:
        # GitHub lists a skipped matrix job once, under its job id.
        names = [lane] if product == "skipped" or lane not in matrices else [
            f"{lane} ({part})" for part in matrices[lane]]
        jobs |= dict.fromkeys(names, product)
    return jobs


def run_jobs(read: Callable[[str], Any], run: dict[str, Any]) -> dict[str, str | None]:
    """Conclusion of each job in the run's current attempt; refuse a partial or mixed list."""
    run_id, attempt = run["id"], run["run_attempt"]
    if any(type(value) is not int or value <= 0 for value in (run_id, attempt)):
        raise ValueError("CI run id or attempt is unknown.")
    page = read(f"actions/runs/{run_id}/attempts/{attempt}/jobs?per_page=100")
    jobs = page["jobs"]
    if not jobs or page["total_count"] != len(jobs):
        raise ValueError(f"CI run {run_id} job list is incomplete.")
    if any(job["run_id"] != run_id or job["run_attempt"] != attempt for job in jobs):
        raise ValueError(f"CI run {run_id} lists jobs of another run or attempt.")
    results = {job["name"]: job["conclusion"] for job in jobs}
    if len(results) != len(jobs):
        raise ValueError(f"CI run {run_id} lists a job twice.")
    return results


def _queue_run_errors(run: dict[str, Any], sha: str, repo: str) -> list[str]:
    errors = []
    if (run["event"] != "merge_group" or run["path"] != CI_WORKFLOW or run["head_sha"] != sha
            or not re.fullmatch(r"gh-readonly-queue/dev/pr-[1-9][0-9]*-[0-9a-f]{40}", run["head_branch"])
            or any(run[key]["full_name"] != repo for key in ("repository", "head_repository"))):
        errors.append("it is not this repository's dev merge queue CI for the commit")
    if run["status"] != "completed" or run["conclusion"] != "success":
        errors.append(f"it is {run['status']}/{run['conclusion']}")
    return errors


def find_queue_run(read: Callable[[str], Any], *, sha: str, repo: str, scope: str) -> str:
    """``<run id>/<attempt>`` of the merge_group run that ran and passed all of ``scope``.

    ``read`` performs one GitHub API GET. Anything short of full proof raises, so a
    dev push falls back to running every check and a release is refused.
    """
    if not re.fullmatch(r"[0-9a-f]{40}", sha):
        raise ValueError("The commit must be an exact SHA.")
    expected = expected_queue_jobs(scope)
    page = read(f"actions/workflows/ci.yml/runs?event=merge_group&head_sha={sha}&per_page=100")
    if page["total_count"] != 1 or len(page["workflow_runs"]) != 1:
        raise ValueError(f"Expected one merge_group CI run for {sha}, found {page['total_count']}.")
    run = page["workflow_runs"][0]
    actual = run_jobs(read, run)
    # Read the run after its jobs: a rerun started meanwhile shows up here.
    current = read(f"actions/runs/{run['id']}")
    errors = _queue_run_errors(current, sha, repo)
    if (current["id"], current["run_attempt"]) != (run["id"], run["run_attempt"]):
        errors.append("it was rerun during the check")
    differing = sorted(name for name in expected.keys() | actual.keys()
                       if expected.get(name) != actual.get(name))
    if differing:
        errors.append(f"these jobs do not match a full {scope} run: " + ", ".join(
            f"{name}={actual.get(name, 'missing')}" for name in differing))
    if errors:
        raise ValueError(f"merge_group CI run {run['id']} cannot be reused: " + "; ".join(errors) + ".")
    return f"{run['id']}/{run['run_attempt']}"


def check_push_run(read: Callable[[str], Any], run: dict[str, Any], repo: str) -> str | None:
    """Prove a successful dev push really was checked, not just green.

    Returns None when the push ran its own checks, or the merge_group run it
    reused, looked up and verified again here. Any other mix of skips raises.
    """
    jobs = run_jobs(read, run)
    skipped = set()
    for lane in REUSABLE_LANES:
        # A skipped matrix job may be listed with its unexpanded name.
        results = {result for name, result in jobs.items() if name == lane or name.startswith(f"{lane} (")}
        if results == {"skipped"}:
            skipped.add(lane)
        elif results != {"success"}:
            raise ValueError(f"dev push CI job {lane} did not fully run.")
    if jobs.get("orchestrator") != "success" or jobs.get("product") != "success":
        raise ValueError("dev push CI lacks a required check.")
    e2e = jobs.get("product-e2e-gate")
    if e2e == "success" and not skipped or e2e == "skipped" and skipped == set(PRODUCT_SCOPE_LANES):
        return None
    if skipped != set(REUSABLE_LANES) or e2e not in ("success", "skipped"):
        raise ValueError("dev push CI skipped checks without a reason.")
    # product-e2e-gate is skipped only in tooling scope, reused or not.
    scope = "product_or_mixed" if e2e == "success" else "development_tooling"
    return find_queue_run(read, sha=run["head_sha"], repo=repo, scope=scope)


def parse_needs(raw_payload: str) -> dict[str, Any]:
    """Parse raw needs JSON into a dictionary."""
    if not raw_payload or not raw_payload.strip():
        raise ValueError("Needs payload is empty.")
    try:
        data = json.loads(raw_payload)
    except json.JSONDecodeError as exc:
        raise ValueError(f"Failed to parse needs payload as JSON: {exc}") from exc
    if not isinstance(data, dict):
        raise ValueError(f"Needs payload must be a JSON object, got {type(data).__name__}.")
    return data


VALID_TERMINAL_RESULTS = ("success", "failure", "cancelled", "skipped")


def verify_product_lanes(
    needs_data: dict[str, Any],
    required_lanes: tuple[str, ...] = REQUIRED_PRODUCT_LANES,
    *,
    reuse_allowed: bool = False,
) -> tuple[bool, list[str]]:
    """Verify that all required product lanes succeeded according to change scope.

    ``reuse_allowed`` is true only for a `dev` push, the one event that may
    stand on an earlier merge_group run.

    Returns (is_valid, error_messages).
    """
    errors: list[str] = []

    if not isinstance(needs_data, dict):
        errors.append(f"Needs context must be a dictionary, got {type(needs_data).__name__}.")
        return False, errors

    change_scope_data = needs_data.get("change-scope")
    if not isinstance(change_scope_data, dict):
        errors.append("Required job 'change-scope' is missing from CI needs context.")
        return False, errors

    scope_result = change_scope_data.get("result")
    if scope_result != "success":
        errors.append(
            f"Job 'change-scope' did not succeed (result: {scope_result!r})."
        )
        return False, errors

    outputs = change_scope_data.get("outputs")
    if not isinstance(outputs, dict):
        errors.append("Job 'change-scope' missing valid outputs dictionary.")
        return False, errors

    scope = outputs.get("scope")
    if not scope or not isinstance(scope, str):
        errors.append("Job 'change-scope' did not provide output 'scope'.")
        return False, errors

    is_tooling_scope = (scope == "development_tooling")
    reused_run = outputs.get("reuse_run")
    if reused_run and not reuse_allowed:
        errors.append("Only a dev push may reuse a merge_group run.")
        return False, errors

    # Under both scopes, all required lanes must exist, be well-formed dictionaries,
    # contain a valid string result key, and report recognized terminal results.
    for lane in required_lanes:
        if lane not in needs_data:
            errors.append(f"Required product lane '{lane}' is missing from needs context.")
            continue

        lane_data = needs_data[lane]
        if not isinstance(lane_data, dict):
            errors.append(f"Product lane '{lane}' data is invalid (got {type(lane_data).__name__}).")
            continue

        if "result" not in lane_data:
            errors.append(f"Product lane '{lane}' is missing 'result' key in needs context.")
            continue

        lane_result = lane_data.get("result")
        if not isinstance(lane_result, str):
            errors.append(f"Product lane '{lane}' has non-string result: {lane_result!r}.")
            continue

        if lane_result not in VALID_TERMINAL_RESULTS:
            errors.append(f"Product lane '{lane}' reported unknown or invalid result: {lane_result!r}.")
            continue

        if reused_run:
            if lane_result != "skipped":
                errors.append(f"Product lane '{lane}' reported {lane_result!r} beside a reused run.")
        elif is_tooling_scope:
            # Under development_tooling, lanes are expected to be 'skipped' or 'success'.
            if lane_result == "failure":
                errors.append(
                    f"Product lane '{lane}' reported 'failure' during development_tooling scope."
                )
            elif lane_result == "cancelled":
                errors.append(
                    f"Product lane '{lane}' reported 'cancelled' during development_tooling scope."
                )
            elif lane_result not in ("skipped", "success"):
                errors.append(
                    f"Product lane '{lane}' reported unexpected result: {lane_result!r} during development_tooling scope."
                )
        else:
            # Under product_or_mixed (or any non-tooling scope), ALL required lanes must succeed.
            if lane_result == "success":
                continue
            elif lane_result == "failure":
                errors.append(f"Product lane '{lane}' failed.")
            elif lane_result == "cancelled":
                errors.append(f"Product lane '{lane}' was cancelled.")
            elif lane_result == "skipped":
                errors.append(
                    f"Product lane '{lane}' was unexpectedly skipped for change scope '{scope}'."
                )
            else:
                errors.append(
                    f"Product lane '{lane}' reported unexpected result: {lane_result!r}."
                )

    return len(errors) == 0, errors


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--needs",
        type=str,
        default=None,
        help="JSON string containing the GitHub Actions 'needs' context.",
    )
    parser.add_argument(
        "--needs-file",
        type=Path,
        default=None,
        help="Path to a JSON file containing the GitHub Actions 'needs' context.",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    raw_payload: str | None = None

    if args.needs is not None:
        raw_payload = args.needs
    elif args.needs_file is not None:
        if not args.needs_file.exists():
            print(f"ERROR: Needs file does not exist: {args.needs_file}", file=sys.stderr)
            return 1
        raw_payload = args.needs_file.read_text(encoding="utf-8")
    elif "NEEDS_JSON" in os.environ:
        raw_payload = os.environ["NEEDS_JSON"]
    elif not sys.stdin.isatty():
        raw_payload = sys.stdin.read()

    if not raw_payload:
        print(
            "ERROR: No needs payload provided via --needs, --needs-file, NEEDS_JSON, or stdin.",
            file=sys.stderr,
        )
        return 1

    try:
        needs_data = parse_needs(raw_payload)
    except ValueError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1

    outputs = (needs_data.get("change-scope") or {}).get("outputs") or {}
    scope = outputs.get("scope", "unknown")

    ok, errors = verify_product_lanes(needs_data, reuse_allowed=(
        os.environ.get("GITHUB_EVENT_NAME") == "push" and os.environ.get("GITHUB_REF") == "refs/heads/dev"))

    print("=== Product CI Parallel Lane Verification ===")
    print(f"Detected Change Scope: {scope}")
    print(f"Required Product Lanes: {', '.join(REQUIRED_PRODUCT_LANES)}")

    if ok:
        if outputs.get("reuse_run"):
            print(f"[PASS] Reused merge_group run {outputs['reuse_run']} (run id/attempt) on this commit.")
        elif scope == "development_tooling":
            print(
                "[PASS] Development tooling change scope verified: product lanes "
                "safely bypassed."
            )
        else:
            print(
                f"[PASS] All {len(REQUIRED_PRODUCT_LANES)} product lanes succeeded "
                f"for scope '{scope}'."
            )
        return 0

    print("\n[FAIL] Product CI verification failed:", file=sys.stderr)
    for error in errors:
        print(f"  - {error}", file=sys.stderr)
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
