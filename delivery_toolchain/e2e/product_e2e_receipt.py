#!/usr/bin/env python3
"""Canonical product E2E registry and receipt validation primitives."""

from __future__ import annotations

import contextlib
import errno
import hashlib
import json
import math
import os
import re
import stat
import subprocess
import urllib.parse
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

SCHEMA_VERSION = "2.0.0"
EXPECTED_CANONICAL_SPEC_COUNT = 18
# Current-dev composition retains the Today/shell regressions and adds the
# four Package10 Find Areas layout cases and the contributor persona regression.
# Actual Playwright --list: 130 tests in the same 18 canonical spec files.
EXPECTED_PLAYWRIGHT_TEST_COUNT = 130
RAW_PLAYWRIGHT_PATH = "docs/evidence/e2e/raw_playwright_results.json"
RAW_PYTEST_PATH = "docs/evidence/e2e/raw_pytest_results.json"
RECEIPT_PATH = "docs/evidence/e2e/PRODUCT_E2E_EXECUTION_RECEIPT.json"
EVIDENCE_COMMIT_ALLOWLIST = frozenset(
    {
        RAW_PLAYWRIGHT_PATH,
        RAW_PYTEST_PATH,
        RECEIPT_PATH,
    }
)
WORKER_CONTEXT_PATHS = frozenset({"AI_COLLABORATION_GUIDE.md", "ai-status.json"})
SHA_RE = re.compile(r"^[0-9a-f]{40}$")
TERMINAL_STATUSES = frozenset(
    {"passed", "failed", "skipped", "timedOut", "interrupted", "flaky", "malformed"}
)
PLAYWRIGHT_DECLARED_STATUSES = frozenset({"expected", "unexpected", "flaky", "skipped"})
PLAYWRIGHT_ATTEMPT_STATUSES = frozenset(
    {"passed", "failed", "timedOut", "skipped", "interrupted"}
)
UTC_TIMESTAMP_RE = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?Z$")
_ABSOLUTE_PATH_RE = re.compile(r"^(?:/|[A-Za-z]:/)")
_ANSI_ESCAPE_RE = re.compile(
    r"[\x1b\x9b][\[\]()#?]*(?:(?:(?:[a-zA-Z\d]*(?:;[-a-zA-Z\d/#&.:=?%@~_]*)*)?\x07)|(?:(?:\d{0,4}(?:;\d{0,4})*)?[\dA-PR-TZcf-ntqry=><~]))"
)
_STACK_FRAME_RE = re.compile(
    r"^(?:\s*at )?(?:(new) )?(?:(.*?) \()?"
    r"(?:eval at ([^ ]+) \((.+?):(\d+):(\d+)\), )?"
    r"(?:(.+?):(\d+):(\d+)|(native))(\)?)$"
)
NATIVE_VERIFICATION_REQUIRED_PROFILE = "URL_MANUAL"
NATIVE_VERIFICATION_REQUIRED_WEB_MODE = "production"
# The producer accepts a match only when the confirmed URL case is a new listing.
NATIVE_VERIFICATION_REQUIRED_OUTCOME = "NEW"
# Fields the native producer always hands over for each row of a passing run.
NATIVE_VERIFICATION_REQUIRED_ROW_KEYS = {
    "new_url_manual_admissions": ("intake_id", "job_id"),
    "pure_manual_admissions": ("intake_id", "job_id"),
    "new_url_parser_admissions": ("intake_id", "job_id", "parser_run_id"),
    "new_url_matches": ("intake_id", "match_case_id", "outcome"),
}
# A passing URL_MANUAL run finishes start, identity, source policy and assisted
# entry once for each of its two Intakes, then one parser run and one match.
NATIVE_VERIFICATION_ROW_COUNTS = {
    "new_url_manual_admissions": 4,
    "pure_manual_admissions": 4,
    "new_url_parser_admissions": 1,
    "new_url_matches": 1,
}
NATIVE_VERIFICATION_ROW_KEYS = frozenset(
    {"intake_id", "job_id", "parser_run_id", "match_case_id", "outcome"}
)
NATIVE_WORKER_ERROR_KEYS = ("kind", "stage", "error_class", "error_code", "occurred_at")
NATIVE_VERIFICATION_SUCCESS_KEYS = frozenset(
    {
        "run_id",
        "source",
        "environment",
        "native_exit_code",
        "browser_returncode",
        "profile",
        "web_mode",
        "worker_errors",
        "confirmed_intake_id",
        "resolved_listing_id",
        *NATIVE_VERIFICATION_REQUIRED_ROW_KEYS,
    }
)
NATIVE_VERIFICATION_FAILURE_KEYS = frozenset(
    {
        "run_id",
        "source",
        "native_exit_code",
        "browser_returncode",
        "worker_errors",
        "failure",
    }
)
# The one group whose rows own each identity. Another group may only refer to it.
NATIVE_VERIFICATION_IDENTITY_OWNERS = {
    "parser_run_id": "new_url_parser_admissions",
    "match_case_id": "new_url_matches",
}
# Stages run_product_e2e.sh must finish before its supervisor writes the receipt.
PRODUCT_RUNNER_STAGES = ("native", "native_handoff", "playwright", "recorder", "pytest")
# The only runner starts its own disposable stack. This says what it did; a packet
# that claims anything else was not made by it and is refused.
PRODUCT_ENVIRONMENT = "isolated_stack"


@dataclass(frozen=True)
class E2EScenario:
    scenario_id: str
    priority: str
    name: str
    owner_role: str
    deterministic_dataset: str
    automation_refs: tuple[str, ...]
    route_or_surface: str
    audit_evidence: tuple[str, ...]
    closes_loop: bool

    @property
    def is_manual(self) -> bool:
        return len(self.automation_refs) == 1 and self.automation_refs[0].startswith("manual-uat:")


E2E_SCENARIOS: tuple[E2EScenario, ...] = (
    E2EScenario(
        "E2E-EXP-001",
        "P0",
        "HeatZone to SiteScore opening decision",
        "expansion_user + site_reviewer",
        "golden_sitescore_dataset:v1",
        (
            "tests/e2e/operator-network-scoring.spec.ts::SiteScore Lab renders GO/WAIT/REJECT scorecards with conditions and reasons",
        ),
        "/w/expansion/sitescore/ssr-7001",
        ("decision_id", "model_version", "feature_snapshot_time", "correlation_id"),
        True,
    ),
    E2EScenario(
        "E2E-EXP-002",
        "P0",
        "Listing import, geocode, dedup, and candidate creation",
        "expansion_user",
        "golden_listing_dataset:v1",
        (
            "tests/e2e/operator-network-listings.spec.ts::HZ-01 fixture candidate CS-1001 is selected by read-only L-2024 navigation",
        ),
        "/w/expansion/listings?selected=lst-9003&drawer=listing",
        ("field lineage", "hard_rule", "correlation_id"),
        True,
    ),
    E2EScenario(
        "E2E-EXP-003",
        "P1",
        "SiteScore return for supplement and rescore",
        "site_reviewer",
        "golden_sitescore_dataset:v1",
        ("manual-uat:UAT-SITE-003",),
        "docs/uat/UAT_ACCEPTANCE_PLAN.md#sitescore-review",
        ("report_version", "return_reason", "decision_log"),
        True,
    ),
    E2EScenario(
        "E2E-OPS-001",
        "P0",
        "Post-opening SiteScore realization",
        "ops_manager",
        "golden_forecastops_dataset:v1",
        (
            "tests/integration/test_avm_official_outcome_contract.py::test_official_outcome_migration_has_bounded_source_and_provenance_contracts",
        ),
        "/w/operations/forecast/store-001",
        ("prediction_run_id", "outcome_status", "label_registry"),
        True,
    ),
    E2EScenario(
        "E2E-OPS-002",
        "P0",
        "ForecastOps four-light alert to root cause",
        "ops_manager",
        "golden_forecastops_dataset:v1",
        (
            "tests/e2e/operator-store-ops.spec.ts::Package 10 issue detail exposes the four-light evidence without legacy filter chips",
        ),
        "/w/operations/forecast?selected=store-002",
        ("forecast_run_id", "four-light-policy-v1", "correlation_id"),
        True,
    ),
    E2EScenario(
        "E2E-INT-001",
        "P0",
        "Red alert to intervention and observation maturity",
        "field_supervisor",
        "golden_intervention_dataset:v1",
        (
            "tests/integration/test_intervention_workflow.py::test_full_lifecycle_reaches_completed_with_causal_evidence_and_label",
        ),
        "/interventions?selected=int-3002&drawer=case",
        ("decision_id", "conflict_check", "observation_window"),
        True,
    ),
    E2EScenario(
        "E2E-PRICE-001",
        "P0",
        "PriceOps plan, approval, execution, and rollback",
        "pricing_user",
        "golden_priceops_dataset:v1",
        (
            "tests/integration/test_priceops_constraints.py::test_full_pilot_lifecycle_records_complete_status_history",
        ),
        "/pricing?selected=price-5102&drawer=plan",
        ("hard_constraint", "rollback_plan", "decision_id"),
        True,
    ),
    E2EScenario(
        "E2E-AD-001",
        "P0",
        "AdLift campaign, controls, and incrementality",
        "marketing_user",
        "golden_adlift_dataset:v1",
        (
            "tests/integration/test_adlift_incrementality.py::test_difference_in_differences_isolates_ad_lift_from_market_movement",
        ),
        "/adlift?selected=adlift-8801&drawer=report",
        ("control_match", "pre_trend", "contamination"),
        True,
    ),
    E2EScenario(
        "E2E-AVM-001",
        "P0",
        "Long-term red store to AVM valuation and Data Room",
        "finance_user + legal_user",
        "golden_avm_dataset:v1",
        (
            "tests/e2e/operator-network-rebalance.spec.ts::AVM + NetPlan workflow persists selected scenario and creates Govern approval without execution",
        ),
        "/w/dealroom/cases/vc-5101",
        ("decision_id", "finance_approval", "avm.dataroom_exported.v1"),
        True,
    ),
    E2EScenario(
        "E2E-NET-001",
        "P0",
        "NetPlan scenario, solver alternatives, and approval",
        "executive_user",
        "golden_netplan_dataset:v1",
        (
            "tests/e2e/operator-network-rebalance.spec.ts::AVM + NetPlan workflow persists selected scenario and creates Govern approval without execution",
        ),
        "/w/network/scenarios/np-6201",
        ("solver_status", "binding_constraints", "approval_id"),
        True,
    ),
    E2EScenario(
        "E2E-LEARN-001",
        "P0",
        "Model training, validation, shadow, canary, production",
        "mlops_user",
        "golden_learninghub_dataset:v1",
        (
            "tests/integration/test_learninghub_release.py::test_governed_release_invokes_remote_mlflow_alias_updates",
        ),
        "/w/ai/models/sitescore-propensity/2.4.0",
        ("model_card", "release_approval", "rollback_target"),
        True,
    ),
    E2EScenario(
        "E2E-LEARN-002",
        "P0",
        "Model release rollback",
        "mlops_user",
        "golden_learninghub_dataset:v1",
        (
            "tests/integration/test_learninghub_release.py::test_learninghub_validates_releases_and_rolls_back_model_aliases",
        ),
        "/w/ai/models/sitescore-propensity/2.4.0",
        ("rollback_reason", "previous_champion", "audit_event_id"),
        True,
    ),
    E2EScenario(
        "E2E-DATA-001",
        "P0",
        "Data quality failure blocks model scoring",
        "data_scientist",
        "data_quality_fixtures:v1",
        (
            "tests/integration/test_learninghub_release.py::test_learninghub_blocks_release_without_passed_validation_or_model_card",
            "tests/data/test_pit_snapshot.py::test_point_in_time_validation_rejects_future_feature_snapshot",
        ),
        "Data Quality Center / Learning Hub release gates",
        ("data_quality_status", "blocked_model_list", "failure_history"),
        True,
    ),
    E2EScenario(
        "E2E-AUDIT-001",
        "P0",
        "Decision audit evidence export",
        "audit_user",
        "audit_snapshot:v1",
        (
            "tests/e2e/operator-governance.spec.ts::Evidence Package export produces a record and an audit event",
        ),
        "/w/audit/decisions/decision-netplan-404",
        ("decision_id", "approval_chain", "bundle_checksum"),
        True,
    ),
    E2EScenario(
        "E2E-SEC-001",
        "P0",
        "Role permissions and data isolation",
        "security_owner",
        "uat_accounts:v1",
        (
            "tests/security/test_rbac_abac.py::test_rbac_denies_action_outside_role",
        ),
        "AuthorizationEngine",
        ("403_audit", "scope.store", "rbac"),
        True,
    ),
    E2EScenario(
        "E2E-FRAN-001",
        "P1",
        "Franchisee self-store status and intervention feedback",
        "franchisee_user",
        "uat_accounts:v1",
        ("manual-uat:UAT-FRAN-001..005",),
        "docs/uat/UAT_ACCEPTANCE_PLAN.md#franchisee",
        ("store_scope", "masked_model_details", "supervisor_notification"),
        True,
    ),
)

CANONICAL_SPEC_INVENTORY = (
    "tests/e2e/e2e-network-find-areas-api-binding.spec.ts",
    "tests/e2e/e2e-operator-console.spec.ts",
    "tests/e2e/market_intelligence.spec.ts",
    "tests/e2e/operator-assisted-listing-intake-a11y.spec.ts",
    "tests/e2e/operator-assisted-listing-intake-mobile.spec.ts",
    "tests/e2e/operator-assisted-listing-intake.spec.ts",
    "tests/e2e/operator-governance.spec.ts",
    "tests/e2e/operator-growth.spec.ts",
    "tests/e2e/operator-network-assisted-intake.spec.ts",
    "tests/e2e/operator-network-listings.spec.ts",
    "tests/e2e/operator-network-rebalance.spec.ts",
    "tests/e2e/operator-network-review.spec.ts",
    "tests/e2e/operator-network-scoring.spec.ts",
    "tests/e2e/operator-shell-layout.spec.ts",
    "tests/e2e/operator-shell-today.spec.ts",
    "tests/e2e/operator-store-ops.spec.ts",
    "tests/e2e/product-e2e-env.spec.ts",
    "tests/e2e/shell-resource-binding.spec.ts",
)

DELETED_SPEC_REFERENCES = (
    "e2e-exp.spec.ts",
    "e2e-ops.spec.ts",
    "e2e-intervention-price-ad.spec.ts",
    "e2e-avm-netplan.spec.ts",
    "e2e-learning-audit.spec.ts",
)

PYTEST_NODE_IDS = tuple(
    dict.fromkeys(
        ref
        for scenario in E2E_SCENARIOS
        for ref in scenario.automation_refs
        if not scenario.is_manual and ".spec.ts::" not in ref
    )
)


def iso_now() -> str:
    return datetime.now(UTC).isoformat().replace("+00:00", "Z")


def _reject_json_constant(name: str) -> Any:
    raise ValueError(f"non-standard JSON constant {name}")


def _parse_finite_float(literal: str) -> float:
    value = float(literal)
    if not math.isfinite(value):
        raise ValueError(f"JSON number {literal[:40]} is outside the finite range")
    return value


def _reject_duplicate_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    # json keeps only the last value of a repeated key, which would silently drop
    # evidence such as an earlier non-empty "errors" list.
    decoded: dict[str, Any] = {}
    for key, value in pairs:
        if key in decoded:
            raise ValueError(f"duplicate JSON key {key!r}")
        decoded[key] = value
    return decoded


def decode_strict_json_bytes(raw: bytes) -> Any:
    """Decode UTF-8 JSON, rejecting duplicate keys, NaN/Infinity, and overflowed floats."""
    return json.loads(
        raw.decode("utf-8"),
        object_pairs_hook=_reject_duplicate_keys,
        parse_constant=_reject_json_constant,
        parse_float=_parse_finite_float,
    )


def read_regular_file(path: Path) -> bytes:
    """Read a regular file, or a link to one. Anything else is refused unopened.

    Opening a FIFO waits for a writer that may never come, and a device may never end.
    """
    if not stat.S_ISREG(path.stat().st_mode):
        raise OSError(errno.EINVAL, "not a regular file", str(path))
    return path.read_bytes()


def packet_files(report: Path) -> dict[str, Path]:
    """The three files of one product run, which lie in the directory of its report."""
    return {
        "playwright": report,
        "pytest": report.parent / Path(RAW_PYTEST_PATH).name,
        "receipt": report.parent / Path(RECEIPT_PATH).name,
    }


def read_json(path: Path) -> dict[str, Any]:
    """Read a JSON object from disk using the shared strict decoder."""
    value = decode_strict_json_bytes(path.read_bytes())
    if not isinstance(value, dict):
        raise ValueError(f"{path} must contain a JSON object")
    return value


def _find_non_finite_paths(
    value: Any, *, max_findings: int = 20
) -> list[tuple[str, float]]:
    """Iteratively locate non-finite floats (NaN/Infinity/-Infinity) in a Python object."""
    findings: list[tuple[str, float]] = []
    seen_containers: set[int] = set()
    stack: list[tuple[str, Any]] = [("", value)]
    while stack and len(findings) < max_findings:
        path, current = stack.pop()
        if isinstance(current, float):
            if not math.isfinite(current):
                findings.append((path or "<root>", current))
        elif isinstance(current, dict):
            obj_id = id(current)
            if obj_id in seen_containers:
                continue
            seen_containers.add(obj_id)
            for key, child in reversed(list(current.items())):
                key_label = str(key)
                child_path = f"{path}.{key_label}" if path else key_label
                stack.append((child_path, child))
        elif isinstance(current, list):
            obj_id = id(current)
            if obj_id in seen_containers:
                continue
            seen_containers.add(obj_id)
            for idx in range(len(current) - 1, -1, -1):
                child_path = f"{path}[{idx}]" if path else f"[{idx}]"
                stack.append((child_path, current[idx]))
    return findings


def canonical_json_bytes(value: Any) -> bytes:
    return json.dumps(
        value,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        allow_nan=False,
    ).encode("utf-8")


def _json_exactly_equal(actual: Any, expected: Any) -> bool:
    """Compare sealed JSON without Python's bool/int/float value coercion."""
    try:
        return canonical_json_bytes(actual) == canonical_json_bytes(expected)
    except (TypeError, ValueError, RecursionError):
        return False


def sha256_bytes(value: bytes) -> str:
    return hashlib.sha256(value).hexdigest()


def normalized_hash(value: dict[str, Any], hash_field: str) -> str:
    payload = {key: item for key, item in value.items() if key != hash_field}
    return sha256_bytes(canonical_json_bytes(payload))


def seal_normalized(value: dict[str, Any], hash_field: str) -> dict[str, Any]:
    value[hash_field] = normalized_hash(value, hash_field)
    return value


def git_value(root: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", *args],
        cwd=root,
        check=True,
        capture_output=True,
        text=True,
    )
    return proc.stdout.strip()


def source_identity(root: Path) -> dict[str, str]:
    return {
        "commit_sha": git_value(root, "rev-parse", "HEAD"),
        "tree_sha": git_value(root, "rev-parse", "HEAD^{tree}"),
    }


def normalize_repo_path(value: str) -> str:
    normalized = value.replace("\\", "/").strip()
    for marker in ("tests/e2e/", "tests/integration/", "tests/data/", "tests/security/"):
        position = normalized.find(marker)
        if position >= 0:
            return normalized[position:]
    normalized = normalized.removeprefix("./")
    if normalized.endswith(".spec.ts") and "/" not in normalized:
        return f"tests/e2e/{normalized}"
    return normalized


def normalize_reporter_path(value: str, root_dir: Any) -> str:
    """Resolve a reporter path once, against the report's own ``config.rootDir``.

    The checkout may itself live below a directory called ``tests/e2e``, so the
    first marker in an absolute path is not always the repository's.
    """
    root = root_dir.replace("\\", "/").strip() if isinstance(root_dir, str) else ""
    path = value.replace("\\", "/").strip()
    if root.endswith("/tests/e2e") and path.startswith(f"{root}/"):
        return f"tests/e2e/{path[len(root) + 1 :]}"
    return normalize_repo_path(value)


def _clean_reporter_path(value: Any) -> str:
    return value.replace("\\", "/").strip() if isinstance(value, str) else ""


def inspect_playwright_sources(
    payload: dict[str, Any], project: str
) -> tuple[str, list[str], list[tuple[dict[str, Any], str | None, bool]]]:
    """Prove which canonical spec file each row of a report or listing belongs to.

    ``parse_playwright_payload`` also accepts abbreviated and moved paths, so its ids
    alone do not say which checkout the files are from. Returns the reporter root,
    every contradiction, and per spec row the id the parser gives it (``None`` when
    it cannot be named) and whether its path, or that of a suite around it, is wrong.
    """
    config = payload.get("config")
    if not isinstance(config, dict):
        config, errors, root_dir = {}, ["Playwright payload is missing the reporter config"], ""
    else:
        errors, root_dir = [], _clean_reporter_path(config.get("rootDir"))
        if not _ABSOLUTE_PATH_RE.match(root_dir) or not root_dir.endswith("/tests/e2e"):
            errors.append(f"config.rootDir is not a checkout's tests/e2e: {config.get('rootDir')!r}")
            root_dir = ""
        checkout = root_dir.removesuffix("/tests/e2e")
        if _clean_reporter_path(config.get("configFile")) != f"{checkout}/playwright.config.ts":
            errors.append("config.configFile is not the checkout's playwright.config.ts")
        projects = config.get("projects")
        if (
            not isinstance(projects, list)
            or len(projects) != 1
            or not isinstance(projects[0], dict)
            or projects[0].get("id") != project
            or projects[0].get("name") != project
            or _clean_reporter_path(projects[0].get("testDir")) != root_dir
        ):
            errors.append(f"config.projects must be exactly {project!r} with testDir = rootDir")
    rows: list[tuple[dict[str, Any], str | None, bool]] = []

    def resolve(node: dict[str, Any], inherited: str, label: str) -> tuple[str, bool]:
        """Resolve one reporter path once: absolute under rootDir, else relative to it."""
        raw = node.get("file")
        if raw is None:
            if not inherited:
                errors.append(f"{label} names no file and no suite around it does")
            return inherited, not inherited
        relative = raw if isinstance(raw, str) else ""
        if _ABSOLUTE_PATH_RE.match(relative):
            under_root = bool(root_dir) and relative.startswith(f"{root_dir}/")
            relative = relative[len(root_dir) + 1 :] if under_root else ""
        resolved = f"tests/e2e/{relative}"
        if resolved not in CANONICAL_SPEC_INVENTORY:
            errors.append(f"{label} file {raw!r} is not a canonical spec under the reporter root")
            return resolved, True
        if inherited and resolved != inherited:
            errors.append(f"{label} file {raw!r} contradicts its parent suite {inherited!r}")
            return resolved, True
        return resolved, False

    def walk(suite: Any, inherited: str, inherited_raw: Any, parent_conflict: bool) -> None:
        if not isinstance(suite, dict):
            return
        suite_file, suite_bad = resolve(suite, inherited, "suite")
        suite_raw = suite.get("file") or inherited_raw
        suite_conflict = parent_conflict or suite_bad
        for spec in suite.get("specs") if isinstance(suite.get("specs"), list) else []:
            if not isinstance(spec, dict):
                continue
            _, spec_bad = resolve(spec, suite_file, "spec")
            title = spec.get("title")
            test_id = None
            with contextlib.suppress(AttributeError, ValueError):
                test_id = normalize_test_id(
                    normalize_reporter_path(spec.get("file") or suite_raw, root_dir),
                    title if isinstance(title, str) else "",
                )
            rows.append((spec, test_id, suite_conflict or spec_bad))
        for child in suite.get("suites") if isinstance(suite.get("suites"), list) else []:
            walk(child, suite_file, suite_raw, suite_conflict)

    for suite in payload.get("suites") if isinstance(payload.get("suites"), list) else []:
        walk(suite, "", None, False)
    return root_dir, errors, rows


def normalize_test_id(file_name: str, title: str) -> str:
    file_part = normalize_repo_path(file_name)
    clean_title = " ".join(str(title).split())
    if not file_part.startswith("tests/") or not clean_title:
        raise ValueError(f"cannot normalize test id from {file_name!r} and {title!r}")
    return f"{file_part}::{clean_title}"


def _format_playwright_error(item: Any) -> str:
    if isinstance(item, dict):
        for key in ("message", "value"):
            val = item.get(key)
            if isinstance(val, str) and val.strip():
                return " ".join(val.split())[:300]
        return repr(item)[:300]
    if isinstance(item, str) and item.strip():
        return " ".join(item.split())[:300]
    return repr(item)[:300]


def _playwright_outcome(expected: str, attempts: list[str]) -> str:
    """Apply Playwright's own ``computeTestCaseOutcome`` rule to the attempts.

    The JSON reporter writes this outcome as both ``test.status`` and the
    ``stats`` bucket. An interrupted attempt counts towards none of the outcomes,
    so a test that was only interrupted is reported as ``skipped``.
    """
    ran = [status for status in attempts if status not in {"interrupted", "skipped"}]
    matched = sum(status == expected for status in ran)
    unmatched = len(ran) - matched
    if not ran:
        return "skipped"
    if not unmatched:
        return "expected"
    if not matched and not (expected == "skipped" and "skipped" in attempts):
        return "unexpected"
    return "flaky"


def _dim_lines(text: str) -> str:
    return "\n".join(f"\x1b[2m{line}\x1b[22m" for line in text.split("\n"))


def _parse_playwright_error_stack(
    stack: str,
) -> tuple[str, list[str], dict[str, Any] | None]:
    """Reproduce Playwright 1.61.1 ``parseErrorStack(stack, sep, false)``."""
    lines = stack.split("\n")
    first_at = next(
        (idx for idx, line in enumerate(lines) if line.startswith("    at ")),
        len(lines),
    )
    stack_message = "\n".join(lines[:first_at])
    stack_lines = lines[first_at:]
    location: dict[str, Any] | None = None
    for line in stack_lines:
        match = _STACK_FRAME_RE.match(line)
        if not match:
            continue
        file_path = match.group(7)
        if not file_path:
            continue
        if file_path.startswith(("internal", "node:")):
            continue
        line_str = match.group(8)
        col_str = match.group(9)
        close_paren = match.group(11) == ")"
        if close_paren:
            closes = 0
            for idx in range(len(file_path) - 1, 0, -1):
                ch = file_path[idx]
                if ch == ")":
                    closes += 1
                elif ch == "(" and file_path[idx - 1] == " ":
                    closes -= 1
                    if closes == -1:
                        file_path = file_path[idx + 1 :]
                        break
        if file_path.startswith("file://"):
            parsed = urllib.parse.unquote(file_path[7:])
            if parsed.startswith("/") and re.match(r"^[a-zA-Z]:", parsed[1:]):
                parsed = parsed[1:]
            file_path = parsed.replace("/", os.sep)
        if (
            f"{os.sep}node_modules{os.sep}" in file_path
            or "/node_modules/" in file_path
            or "\\node_modules\\" in file_path
        ):
            continue
        coordinates = []
        for label, literal in (("column", col_str), ("line", line_str)):
            # JSONReporter uses JS numbers. Refuse unrepresentable coordinates
            # before int() can hit Python's digit limit or silently exceed JS precision.
            if literal and (len(literal) > 16 or int(literal) > 2**53 - 1):
                raise ValueError(f"stack {label} is outside the safe integer range")
            coordinates.append(int(literal) if literal else 0)
        location = {"file": file_path, "column": coordinates[0], "line": coordinates[1]}
        break
    return stack_message, stack_lines, location


def _is_exact_location(actual: Any, expected: dict[str, Any]) -> bool:
    return (
        isinstance(actual, dict)
        and set(actual) == {"file", "line", "column"}
        and isinstance(actual.get("file"), str)
        and _is_strict_int(actual.get("line"))
        and _is_strict_int(actual.get("column"))
        and actual == expected
    )


def _playwright_error_shape_errors(error: Any, label: str) -> list[str]:
    """Validate every error/cause/location, including non-first list members."""
    problems: list[str] = []
    pending = [(error, label)]
    seen: set[int] = set()
    while pending:
        node, path = pending.pop()
        if not isinstance(node, dict):
            problems.append(f"{path} must be an object")
            continue
        if id(node) in seen:
            problems.append(f"{path} contains a cyclic cause")
            continue
        seen.add(id(node))
        for field in ("message", "value", "stack", "snippet"):
            if field in node and not isinstance(node[field], str):
                problems.append(f"{path}.{field} must be a string")
        if "location" in node:
            loc = node["location"]
            if not (
                isinstance(loc, dict)
                and set(loc) == {"file", "line", "column"}
                and isinstance(loc.get("file"), str)
                and all(_is_strict_int(loc.get(key)) and 0 <= loc[key] <= 2**53 - 1
                        for key in ("line", "column"))
            ):
                problems.append(f"{path}.location must contain a string file and non-negative integer line/column")
        if "cause" in node:
            pending.append((node["cause"], path + ".cause"))
    return problems


def _format_playwright_error_1_61(
    error: dict[str, Any],
    *,
    colored: bool,
) -> str | None:
    """Reproduce Playwright 1.61.1 ``formatError(screen, error)`` iteratively."""
    chain: list[dict[str, Any]] = []
    seen_ids: set[int] = set()
    current: dict[str, Any] | None = error
    while current is not None:
        obj_id = id(current)
        if obj_id in seen_ids:
            return None
        seen_ids.add(obj_id)
        raw_message = current.get("message", "")
        raw_value = current.get("value", "")
        raw_stack = current.get("stack", "")
        raw_snippet = current.get("snippet", "")
        if not all(
            isinstance(text, str)
            for text in (raw_message, raw_value, raw_stack, raw_snippet)
        ):
            return None
        location = current.get("location")
        if "location" in current and location is not None and not isinstance(location, dict):
            return None
        chain.append(current)
        if not raw_stack and location is None:
            break
        if "cause" in current and current["cause"] is not None:
            next_cause = current["cause"]
            if not isinstance(next_cause, dict):
                return None
            current = next_cause
        else:
            current = None

    cause_message: str | None = None
    for node in reversed(chain):
        raw_message = node.get("message", "")
        raw_value = node.get("value", "")
        raw_stack = node.get("stack", "")
        raw_snippet = node.get("snippet", "")
        location = node.get("location")
        head = raw_message or raw_value
        if not raw_stack and location is None:
            cause_message = head
            continue
        if raw_stack:
            stack_message, stack_lines, _stack_loc = _parse_playwright_error_stack(raw_stack)
        else:
            stack_message = ""
            stack_lines = []
        tokens = [stack_message or head]
        if raw_snippet:
            tokens.append("")
            tokens.append(raw_snippet if colored else _ANSI_ESCAPE_RE.sub("", raw_snippet))
        if stack_lines:
            joined_stack = "\n".join(stack_lines)
            tokens.append(_dim_lines(joined_stack) if colored else joined_stack)
        if cause_message is not None:
            prefix = "\x1b[2m[cause]: \x1b[22m" if colored else "[cause]: "
            tokens.append(prefix + cause_message)
        cause_message = "\n".join(tokens)
    return cause_message


def _playwright_error_is_first(error: dict[str, Any], first: Any) -> bool:
    """Whether ``errors[0]`` is what Playwright 1.61.1 ``formatError`` makes of ``error``."""
    if not isinstance(first, dict):
        return False
    message = first.get("message")
    if not isinstance(message, str):
        return False
    raw_stack = error.get("stack", "")
    stack_location = (
        _parse_playwright_error_stack(raw_stack)[2]
        if isinstance(raw_stack, str) and raw_stack
        else None
    )
    if error.get("location") is not None:
        if "location" not in first or not _json_exactly_equal(first.get("location"), error["location"]):
            return False
    elif stack_location is not None:
        if "location" not in first or not _is_exact_location(first["location"], stack_location):
            return False
    elif "location" in first:
        return False
    expected_plain = _format_playwright_error_1_61(error, colored=False)
    if expected_plain is None:
        return False
    expected_colored = _format_playwright_error_1_61(error, colored=True)
    return message == expected_plain or message == expected_colored


def _is_full_playwright_report(payload: dict[str, Any]) -> bool:
    """Only the established minimal compatibility shape may omit reporter fields.

    Full reports retain many structural fields after removal of config/version
    markers. Treat any reporter-specific structure as full, rather than letting
    deleting four optional identifiers switch off integrity checks.
    """
    stats = payload.get("stats")
    if isinstance(stats, dict) and {"startTime", "duration"} & stats.keys():
        return True
    config = payload.get("config")
    if isinstance(config, dict):
        if set(config) - {"projects"}:
            return True
        projects = config.get("projects", [])
        if isinstance(projects, list) and any(
            isinstance(project, dict) and set(project) - {"name", "id"}
            for project in projects
        ):
            return True
    pending = list(payload.get("suites", [])) if isinstance(payload.get("suites"), list) else []
    while pending:
        suite = pending.pop()
        if not isinstance(suite, dict):
            continue
        if {"title", "line", "column"} & suite.keys():
            return True
        children = suite.get("suites", [])
        if isinstance(children, list):
            pending.extend(children)
        specs = suite.get("specs", [])
        if not isinstance(specs, list):
            continue
        for spec in specs:
            if not isinstance(spec, dict):
                continue
            if {"id", "tags", "line", "column"} & spec.keys():
                return True
            tests = spec.get("tests", [])
            if not isinstance(tests, list):
                continue
            for test in tests:
                if not isinstance(test, dict):
                    continue
                if {"timeout", "annotations"} & test.keys():
                    return True
                attempts = test.get("results", [])
                if isinstance(attempts, list) and any(
                    isinstance(attempt, dict)
                    and {
                        "workerIndex",
                        "parallelIndex",
                        "stdout",
                        "stderr",
                        "annotations",
                        "startTime",
                    }
                    & attempt.keys()
                    for attempt in attempts
                ):
                    return True
    return False


def _playwright_attempt_error_errors(
    attempt: dict[str, Any],
    *,
    require_errors_field: bool = False,
) -> list[str]:
    """Check ``error`` and ``errors``, which Playwright writes from one error list.

    ``error`` is the first entry and is left out when there is none, so its
    presence is what counts: a falsy value is still a value Playwright never writes.
    """
    problems: list[str] = []
    listed_present = "errors" in attempt
    if require_errors_field and not listed_present:
        problems.append("errors is missing")
        listed: Any = []
    else:
        listed = attempt.get("errors", [])
    if not isinstance(listed, list):
        problems.append(f"errors must be a list, got {type(listed).__name__}")
    elif attempt.get("status") == "passed" and listed:
        problems.append("passed with non-empty errors")
    if isinstance(listed, list):
        for index, member in enumerate(listed):
            problems.extend(_playwright_error_shape_errors(member, f"errors[{index}]"))
    if isinstance(attempt.get("error"), dict):
        problems.extend(_playwright_error_shape_errors(attempt["error"], "error"))
    if "error" not in attempt:
        if isinstance(listed, list) and listed:
            problems.append("has errors but no error")
        if "errorLocation" in attempt:
            problems.append("has an errorLocation but no error")
        return problems
    error = attempt["error"]
    if not isinstance(error, dict):
        problems.append(f"error must be an object, got {type(error).__name__}")
    elif attempt.get("status") == "passed":
        problems.append("passed with an error")
    else:
        if not (require_errors_field and not listed_present):
            if isinstance(listed, list) and not (
                listed and _playwright_error_is_first(error, listed[0])
            ):
                problems.append("error does not match the first entry of errors")
        raw_stack = error.get("stack", "")
        expected_error_location = (
            _parse_playwright_error_stack(raw_stack)[2]
            if isinstance(raw_stack, str) and raw_stack
            else None
        )
        if expected_error_location is not None:
            if "errorLocation" not in attempt:
                problems.append("errorLocation is missing")
            elif not _is_exact_location(attempt["errorLocation"], expected_error_location):
                problems.append("errorLocation does not match error stack")
        elif "errorLocation" in attempt:
            problems.append("errorLocation does not match error stack")
    return problems


def _playwright_result_status(
    test: dict[str, Any],
    *,
    require_attempt_fields: bool = False,
) -> tuple[str, list[str]]:
    errors: list[str] = []
    if "results" not in test:
        return "malformed", ["test results is missing"]
    results = test["results"]
    if not isinstance(results, list):
        return "malformed", [f"test results must be a list, got {type(results).__name__}"]

    attempt_statuses: list[str] = []
    for index, item in enumerate(results):
        if not isinstance(item, dict):
            errors.append(f"attempt {index} must be an object")
            continue
        attempt_status = item.get("status")
        if attempt_status is None:
            errors.append(f"attempt {index} status is missing")
        elif not isinstance(attempt_status, str):
            errors.append(
                f"attempt {index} status must be a string, got {type(attempt_status).__name__}"
            )
        elif attempt_status not in PLAYWRIGHT_ATTEMPT_STATUSES:
            errors.append(f"attempt {index} has unknown status {attempt_status!r}")
        else:
            attempt_statuses.append(attempt_status)
        # Playwright numbers attempts by their position in ``results``.
        if require_attempt_fields and "retry" not in item:
            errors.append(f"attempt {index} retry is missing")
        elif "retry" in item:
            retry = item["retry"]
            if isinstance(retry, bool) or not isinstance(retry, int):
                errors.append(
                    f"attempt {index} retry must be an integer, got {type(retry).__name__}"
                )
            elif retry != index:
                errors.append(f"attempt {index} has retry {retry}, expected {index}")
        try:
            error_problems = _playwright_attempt_error_errors(
                item, require_errors_field=require_attempt_fields
            )
        except ValueError as exc:
            error_problems = [f"invalid error stack: {exc}"]
        errors.extend(f"attempt {index} {problem}" for problem in error_problems)

    declared = test.get("status")
    if declared is None:
        errors.append("test status is missing")
    elif not isinstance(declared, str):
        errors.append(f"test status must be a string, got {type(declared).__name__}")
    elif declared not in PLAYWRIGHT_DECLARED_STATUSES:
        errors.append(f"test has unknown declared status {declared!r}")

    expected = test.get("expectedStatus")
    if expected is None:
        errors.append("test expectedStatus is missing")
    elif not isinstance(expected, str):
        errors.append(
            f"test expectedStatus must be a string, got {type(expected).__name__}"
        )
    elif expected not in PLAYWRIGHT_ATTEMPT_STATUSES:
        errors.append(f"test has unknown expectedStatus {expected!r}")

    if errors:
        return "malformed", errors

    if declared != _playwright_outcome(expected, attempt_statuses):
        return "malformed", [
            f"contradictory status declared={declared!r} expected={expected!r} "
            f"results={attempt_statuses!r}"
        ]
    if not attempt_statuses:
        # A test Playwright never started, e.g. after maxFailures: declared "skipped".
        return "skipped", []
    last = attempt_statuses[-1]
    if last == "interrupted":
        return "interrupted", []
    if declared == "skipped":
        return "interrupted" if "interrupted" in attempt_statuses else "skipped", []
    if declared == "unexpected":
        # An expected failure that passed is a failure, never a pass.
        return last if last in {"failed", "timedOut"} else "failed", []
    if declared == "flaky" or len(attempt_statuses) > 1:
        return "flaky", []
    # A single attempt that met its expectation: a pass, or a ``test.fail()`` failure.
    return last, []


def _playwright_spec_ok_errors(spec: dict[str, Any], tests: list[Any]) -> list[str]:
    """Check ``spec.ok`` against the outcomes Playwright derives it from.

    Playwright's ``TestCase.ok()`` is false only for the ``unexpected`` outcome.
    Each declared status is itself checked against its attempts, so a spec holding
    an unreadable one is already rejected and only the type of ``ok`` matters.
    """
    if "ok" not in spec:
        return []
    ok = spec["ok"]
    if not isinstance(ok, bool):
        return [f"spec ok must be a boolean, got {type(ok).__name__}"]
    declared = [test.get("status") if isinstance(test, dict) else None for test in tests]
    if any(
        not isinstance(status, str) or status not in PLAYWRIGHT_DECLARED_STATUSES
        for status in declared
    ):
        return []
    if ok != ("unexpected" not in declared):
        return [f"spec ok={ok} contradicts test statuses {declared!r}"]
    return []


def _playwright_configured_projects(
    payload: dict[str, Any], *, full_report: bool,
) -> tuple[dict[str, set[str]] | None, set[str], list[str]]:
    """Return ``({project_name: {declared_ids}}, {projects_with_explicit_id}, errors)``."""
    if "config" not in payload:
        return None, set(), ["Playwright payload config is missing"] if full_report else []
    config = payload["config"]
    projects = config.get("projects") if isinstance(config, dict) else None
    if not isinstance(projects, list) or not all(
        isinstance(project, dict) and isinstance(project.get("name"), str)
        for project in projects
    ):
        return None, set(), ["Playwright config.projects must be a list of named objects"]
    configured: dict[str, set[str]] = {}
    explicit_id_projects: set[str] = set()
    seen_ids: set[str] = set()
    errors: list[str] = []
    for index, project in enumerate(projects):
        name = project["name"]
        suffix = 0
        project_id = name
        while project_id in seen_ids:
            suffix += 1
            project_id = f"{name}{suffix}"
        expected_id = project_id
        if full_report and "id" not in project:
            errors.append(f"Playwright config.projects[{index}].id is missing")
        if "id" in project:
            project_id = project["id"]
            if not isinstance(project_id, str):
                errors.append("Playwright config.projects entries must have string ids")
                continue
            if project_id in seen_ids:
                errors.append(f"Playwright config.projects contains duplicate id {project_id!r}")
                continue
            if project_id != expected_id:
                errors.append(
                    f"Playwright config.projects id {project_id!r} does not belong to project {name!r}"
                )
                continue
            explicit_id_projects.add(name)
        seen_ids.add(project_id)
        configured.setdefault(name, set()).add(project_id)
    return configured, explicit_id_projects, errors


def _playwright_project_errors(
    test: dict[str, Any],
    expected_project: str | None,
    configured: dict[str, set[str]] | None,
    explicit_id_projects: set[str],
) -> list[str]:
    """Bind one test to the exact project name and declared id for this run."""
    if "projectName" not in test:
        return ["test projectName is missing"]
    name = test["projectName"]
    if not isinstance(name, str):
        return [f"test projectName must be a string, got {type(name).__name__}"]
    errors: list[str] = []
    if expected_project is not None and name != expected_project:
        errors.append(f"test project {name!r} is not the recorded project {expected_project!r}")
    if configured is not None and name not in configured:
        errors.append(f"test project {name!r} is not in config.projects {sorted(configured)!r}")
    if "projectId" in test:
        project_id = test["projectId"]
        if not isinstance(project_id, str):
            errors.append(f"test projectId {project_id!r} does not belong to project {name!r}")
        elif configured is not None:
            if name in configured and project_id not in configured[name]:
                errors.append(
                    f"test projectId {project_id!r} is not declared for project {name!r} "
                    f"in config.projects {sorted(configured[name])!r}"
                )
            elif name not in configured and project_id != name:
                errors.append(f"test projectId {project_id!r} does not belong to project {name!r}")
        elif project_id != name:
            errors.append(f"test projectId {project_id!r} does not belong to project {name!r}")
    elif configured is not None and name in explicit_id_projects and name in configured:
        errors.append(
            f"test projectId is missing for project {name!r} with declared "
            f"config.projects ids {sorted(configured[name])!r}"
        )
    return errors


def _is_valid_utf8_str(value: Any) -> bool:
    if not isinstance(value, str):
        return False
    try:
        value.encode("utf-8")
    except UnicodeEncodeError:
        return False
    return True


def _is_non_empty_str(value: Any) -> bool:
    return _is_valid_utf8_str(value) and bool(value.strip())


def _is_strict_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def sanitize_native_diagnostic_text(value: str, *, max_length: int = 300) -> str:
    """Collapse whitespace and replace lone surrogates with U+FFFD for UTF-8 sealing."""
    safe = "".join("\ufffd" if 0xD800 <= ord(ch) <= 0xDFFF else ch for ch in value)
    return " ".join(safe.split())[:max_length]


def sanitize_native_worker_errors(raw: Any) -> list[dict[str, str]]:
    """Keep only safe allow-listed diagnostic fields from native worker errors."""
    if not isinstance(raw, list):
        return []
    sanitized: list[dict[str, str]] = []
    for item in raw:
        if not isinstance(item, dict):
            continue
        kept: dict[str, str] = {}
        for key, value in item.items():
            if key not in NATIVE_WORKER_ERROR_KEYS:
                continue
            if not isinstance(value, str) or not value.strip():
                continue
            cleaned = sanitize_native_diagnostic_text(value, max_length=200)
            if cleaned:
                kept[key] = cleaned
        if kept:
            sanitized.append(kept)
    return sanitized


def validate_native_verification(
    native: Any,
    *,
    expected_source: dict[str, Any] | None = None,
    expected_run_id: str | None = None,
    expected_browser_returncode: int | None = None,
    require_success: bool = True,
) -> list[str]:
    """Validate a sealed same-run ``native_verification`` handoff record."""
    if not isinstance(native, dict):
        return ["native_verification must be an object"]

    errors: list[str] = []
    source = native.get("source")
    source_valid = (
        isinstance(source, dict)
        and isinstance(source.get("commit_sha"), str)
        and bool(SHA_RE.fullmatch(source["commit_sha"]))
        and isinstance(source.get("tree_sha"), str)
        and bool(SHA_RE.fullmatch(source["tree_sha"]))
    )
    if not source_valid:
        errors.append("native_verification source commit_sha/tree_sha is invalid")
    elif (
        isinstance(expected_source, dict)
        and isinstance(expected_source.get("commit_sha"), str)
        and SHA_RE.fullmatch(expected_source["commit_sha"])
        and isinstance(expected_source.get("tree_sha"), str)
        and SHA_RE.fullmatch(expected_source["tree_sha"])
        and source != expected_source
    ):
        errors.append("native_verification source/tree does not match recorded source")

    browser_rc = native.get("browser_returncode")
    if not _is_strict_int(browser_rc):
        errors.append("native_verification browser_returncode must be an integer")
    elif (
        expected_browser_returncode is not None
        and browser_rc != expected_browser_returncode
    ):
        errors.append(
            f"native_verification browser_returncode={browser_rc} "
            f"does not match recorded exit_code={expected_browser_returncode}"
        )

    worker_errors = native.get("worker_errors")
    if "failure" in native:
        if set(native) != NATIVE_VERIFICATION_FAILURE_KEYS:
            errors.append(
                "native_verification failure record has missing or unexpected fields"
            )
        run_id = native.get("run_id")
        if run_id is not None and not _is_non_empty_str(run_id):
            errors.append("native_verification run_id must be a non-empty string or null")
        elif expected_run_id is not None and run_id != expected_run_id:
            errors.append("native_verification run_id does not match ODP_E2E_RUN_ID")
        native_exit = native.get("native_exit_code")
        if native_exit is not None and not _is_strict_int(native_exit):
            errors.append("native_verification native_exit_code must be an integer or null")
        if not isinstance(worker_errors, list) or not all(
            isinstance(item, dict)
            and bool(item)
            and set(item).issubset(NATIVE_WORKER_ERROR_KEYS)
            and all(_is_non_empty_str(val) for val in item.values())
            for item in worker_errors
        ):
            errors.append(
                "native_verification failure worker_errors must contain only allow-listed string fields"
            )
        failure = native.get("failure")
        if not _is_non_empty_str(failure):
            errors.append("native_verification failure message must be a non-empty string")
        if require_success:
            msg = failure.strip() if _is_non_empty_str(failure) else "native verification failed"
            if _is_strict_int(native_exit) and native_exit != 0 and f"{native_exit}" not in msg:
                msg = f"{msg} (native_exit_code={native_exit})"
            errors.append(f"native_verification failed: {msg}")
        return errors

    # Records sealed before the runner wrote ``environment`` stay readable. A finished
    # run needs it: ``validate_runner_completion`` compares it for UAT and CI.
    if set(native) | {"environment"} != NATIVE_VERIFICATION_SUCCESS_KEYS:
        errors.append("native_verification result has missing or unexpected fields")
    run_id = native.get("run_id")
    if not _is_non_empty_str(run_id):
        errors.append("native_verification run_id must be a non-empty string")
    elif expected_run_id is not None and run_id != expected_run_id:
        errors.append("native_verification run_id does not match ODP_E2E_RUN_ID")
    if native.get("environment", PRODUCT_ENVIRONMENT) != PRODUCT_ENVIRONMENT:
        errors.append(
            f"native_verification environment is {native['environment']!r}, "
            f"expected {PRODUCT_ENVIRONMENT!r}"
        )
    native_exit = native.get("native_exit_code")
    if not _is_strict_int(native_exit) or native_exit != 0:
        errors.append(f"native_verification native_exit_code is {native_exit!r}, expected 0")
    if _is_strict_int(browser_rc) and browser_rc != 0:
        errors.append(f"native_verification browser_returncode is {browser_rc!r}, expected 0")
    if native.get("profile") != NATIVE_VERIFICATION_REQUIRED_PROFILE:
        errors.append(
            f"native_verification profile is {native.get('profile')!r}, "
            f"expected {NATIVE_VERIFICATION_REQUIRED_PROFILE!r}"
        )
    if native.get("web_mode") != NATIVE_VERIFICATION_REQUIRED_WEB_MODE:
        errors.append(
            f"native_verification web_mode is {native.get('web_mode')!r}, "
            f"expected {NATIVE_VERIFICATION_REQUIRED_WEB_MODE!r}"
        )
    for field in ("confirmed_intake_id", "resolved_listing_id"):
        if not _is_non_empty_str(native.get(field)):
            errors.append(f"native_verification {field} must be a non-empty string")
    if not isinstance(worker_errors, list) or worker_errors != []:
        errors.append("native_verification worker_errors must be empty for a passing run")
    confirmed_intake_id = native.get("confirmed_intake_id")
    # (field, value) -> (first owning row label, owning row intake_id).
    first_rows: dict[tuple[str, str], tuple[str, str | None]] = {}
    references: list[tuple[str, str, str, str | None]] = []
    for key, required in NATIVE_VERIFICATION_REQUIRED_ROW_KEYS.items():
        rows = native.get(key)
        if not isinstance(rows, list) or not rows:
            errors.append(f"native_verification {key} must be a non-empty list")
            continue
        if len(rows) != NATIVE_VERIFICATION_ROW_COUNTS[key]:
            errors.append(
                f"native_verification {key} holds {len(rows)} rows, "
                f"a complete run has {NATIVE_VERIFICATION_ROW_COUNTS[key]}"
            )
        intake_ids: set[str] = set()
        for index, row in enumerate(rows):
            if (
                not isinstance(row, dict)
                or not set(row).issubset(NATIVE_VERIFICATION_ROW_KEYS)
                or not all(_is_non_empty_str(val) for val in row.values())
            ):
                errors.append(
                    f"native_verification {key}[{index}] must contain only allow-listed non-empty string fields"
                )
                continue
            missing = [field for field in required if field not in row]
            if missing:
                errors.append(
                    f"native_verification {key}[{index}] is missing {', '.join(missing)}"
                )
            if row.get("outcome", NATIVE_VERIFICATION_REQUIRED_OUTCOME) != (
                NATIVE_VERIFICATION_REQUIRED_OUTCOME
            ):
                errors.append(
                    f"native_verification {key}[{index}] outcome is {row['outcome']!r}, "
                    f"expected {NATIVE_VERIFICATION_REQUIRED_OUTCOME!r}"
                )
            # Every admission queues its own job, every parser row is its own run and
            # every match row its own case, so no two rows can share one.
            for field in ("job_id", *NATIVE_VERIFICATION_IDENTITY_OWNERS):
                if field not in row:
                    continue
                if NATIVE_VERIFICATION_IDENTITY_OWNERS.get(field, key) != key:
                    references.append((f"{key}[{index}]", field, row[field], row.get("intake_id")))
                    continue
                first_row, _ = first_rows.setdefault(
                    (field, row[field]), (f"{key}[{index}]", row.get("intake_id"))
                )
                if first_row != f"{key}[{index}]":
                    errors.append(
                        f"native_verification {key}[{index}] {field} is already used by {first_row}"
                    )
            if "intake_id" not in row:
                continue
            intake_ids.add(row["intake_id"])
            # The URL case is the confirmed one; the no-URL case is a separate Intake.
            is_confirmed = row["intake_id"] == confirmed_intake_id
            if key == "pure_manual_admissions" and is_confirmed:
                errors.append(
                    f"native_verification {key}[{index}] intake_id must differ from confirmed_intake_id"
                )
            elif key != "pure_manual_admissions" and not is_confirmed:
                errors.append(
                    f"native_verification {key}[{index}] intake_id is not confirmed_intake_id"
                )
        if key == "pure_manual_admissions" and len(intake_ids) > 1:
            errors.append(f"native_verification {key} rows belong to more than one intake_id")
    for label, field, value, intake_id in references:
        owner = first_rows.get((field, value))
        if owner is None:
            errors.append(
                f"native_verification {label} {field} is not in {NATIVE_VERIFICATION_IDENTITY_OWNERS[field]}"
            )
        elif intake_id is not None and owner[1] is not None and owner[1] != intake_id:
            errors.append(
                f"native_verification {label} {field} belongs to another intake_id ({owner[0]})"
            )
    return errors


def parse_playwright_payload(
    payload: Any,
    *,
    expected_project: str | None = None,
) -> tuple[list[dict[str, Any]], dict[str, int], list[str]]:
    errors: list[str] = []
    results: list[dict[str, Any]] = []
    expected_stats = {"expected": 0, "skipped": 0, "unexpected": 0, "flaky": 0}
    seen_ids: set[str] = set()
    if not isinstance(payload, dict):
        return [], _empty_counts(), ["Playwright payload must be an object"]

    for nf_path, nf_value in _find_non_finite_paths(payload):
        errors.append(
            f"Playwright payload contains non-finite number at {nf_path}: {nf_value!r}"
        )

    full_report = _is_full_playwright_report(payload)
    if full_report and "errors" not in payload:
        errors.append("Playwright payload errors is missing")
    if "errors" in payload:
        top_errors = payload.get("errors")
        if not isinstance(top_errors, list):
            errors.append(
                f"Playwright payload errors must be a list, got {type(top_errors).__name__}"
            )
        else:
            for index, item in enumerate(top_errors):
                errors.append(
                    f"Playwright top-level error [{index}]: {_format_playwright_error(item)}"
                )

    configured_projects, explicit_id_projects, config_errors = _playwright_configured_projects(
        payload, full_report=full_report
    )
    errors.extend(config_errors)

    config = payload.get("config")
    root_dir = config.get("rootDir") if isinstance(config, dict) else None
    suites = payload.get("suites")
    if not isinstance(suites, list):
        errors.append("Playwright payload suites must be a list")
        suites = []
    elif not suites:
        errors.append("Playwright payload has zero suites")

    def walk(suite: Any, inherited_file: str = "") -> None:
        if not isinstance(suite, dict):
            errors.append("Playwright suite entry must be an object")
            return
        raw_suite_file = suite.get("file")
        if raw_suite_file is None:
            suite_file = inherited_file
        elif isinstance(raw_suite_file, str):
            suite_file = raw_suite_file or inherited_file
        else:
            errors.append(
                f"Playwright suite file must be a string, got {type(raw_suite_file).__name__}"
            )
            suite_file = inherited_file
        specs = suite.get("specs", [])
        if not isinstance(specs, list):
            errors.append("Playwright suite specs must be a list")
            specs = []
        for spec in specs:
            if not isinstance(spec, dict):
                errors.append("Playwright spec entry must be an object")
                continue
            raw_spec_file = spec.get("file")
            if raw_spec_file is None:
                file_name = suite_file
            elif isinstance(raw_spec_file, str):
                file_name = raw_spec_file or suite_file
            else:
                errors.append(
                    f"Playwright spec file must be a string, got {type(raw_spec_file).__name__}"
                )
                file_name = ""
            normalized_file = normalize_reporter_path(file_name, root_dir)
            raw_title = spec.get("title")
            if isinstance(raw_title, str):
                title = raw_title
            elif raw_title is None:
                title = ""
            else:
                errors.append(
                    f"Playwright spec title must be a string, got {type(raw_title).__name__}"
                )
                title = ""
            tests = spec.get("tests")
            if not isinstance(tests, list) or not tests:
                errors.append(f"{normalized_file}::{title} has zero project results")
                continue
            if full_report and "ok" not in spec:
                errors.append(f"{normalized_file}::{title}: spec ok is missing")
            errors.extend(
                f"{normalized_file}::{title}: {item}"
                for item in _playwright_spec_ok_errors(spec, tests)
            )
            for test in tests:
                if not isinstance(test, dict):
                    errors.append(f"{normalized_file}::{title} has malformed test result")
                    continue
                try:
                    test_id = normalize_test_id(normalized_file, title)
                except ValueError as exc:
                    errors.append(str(exc))
                    continue
                if test_id in seen_ids:
                    errors.append(f"duplicate normalized Playwright test id: {test_id}")
                    continue
                seen_ids.add(test_id)
                status, status_errors = _playwright_result_status(
                    test, require_attempt_fields=full_report
                )
                errors.extend(
                    f"{test_id}: {item}"
                    for item in (
                        *_playwright_project_errors(
                            test, expected_project, configured_projects, explicit_id_projects
                        ),
                        *status_errors,
                    )
                )
                # Playwright counts each test in the bucket it declares.
                declared = test.get("status")
                readable = isinstance(declared, str) and declared in PLAYWRIGHT_DECLARED_STATUSES
                expected_stats[declared if readable else "unexpected"] += 1
                attempts = test.get("results") if isinstance(test.get("results"), list) else []
                results.append(
                    {
                        "test_id": test_id,
                        "status": status,
                        "project": test.get("projectName"),
                        "expected_status": test.get("expectedStatus"),
                        "attempts": [
                            {
                                "status": attempt.get("status"),
                                "duration_ms": attempt.get("duration"),
                                "retry": attempt.get("retry"),
                                "started_at": attempt.get("startTime"),
                            }
                            for attempt in attempts
                            if isinstance(attempt, dict)
                        ],
                    }
                )
        children = suite.get("suites", [])
        if not isinstance(children, list):
            errors.append("Playwright child suites must be a list")
            return
        for child in children:
            walk(child, suite_file)

    for suite in suites:
        walk(suite)

    counts = _counts_from_results(results, include_specs=True)
    stats = payload.get("stats")
    if not isinstance(stats, dict):
        errors.append("Playwright payload missing stats object")
    else:
        for field, expected_value in expected_stats.items():
            actual = stats.get(field)
            if isinstance(actual, bool) or not isinstance(actual, int) or actual < 0:
                errors.append(f"Playwright stats.{field} must be a non-negative integer")
            elif actual != expected_value:
                errors.append(
                    f"Playwright stats.{field}={actual} contradicts parsed count {expected_value}"
                )
    if counts["total_tests"] == 0:
        errors.append("Playwright payload has zero tests")
    return results, counts, errors


def list_product_playwright_cases(root: Path) -> frozenset[str]:
    """Ids of every case the product run selects, asked of Playwright in ``root``.

    This is the listing the acceptance inventory counts; here each case keeps its
    own id, so one case cannot stand in for another. Raises ``ValueError`` when the
    checkout cannot give the complete selection.
    """
    env = {
        key: value for key, value in os.environ.items() if not key.startswith("PLAYWRIGHT_JSON_OUTPUT")
    }
    env["ODP_OPERATOR_PRODUCT_GATE"] = "1"
    command = [
        "npx", "--no-install", "playwright", "test", *CANONICAL_SPEC_INVENTORY,
        "--list", "--project=chromium", "--reporter=json",
    ]
    try:
        proc = subprocess.run(
            command, cwd=root, env=env, check=True, capture_output=True, timeout=120
        )
        listing = decode_strict_json_bytes(proc.stdout)
        results, counts, errors = parse_playwright_payload(listing, expected_project="chromium")
    except (OSError, subprocess.SubprocessError, RecursionError) as exc:
        raise ValueError(f"Playwright --list failed ({type(exc).__name__})") from exc
    # A listing starts no test, which the parser accepts; whatever else it finds wrong
    # means that these are not reliably the selected cases, however many there are.
    if isinstance(listing, dict):
        root_dir, source_errors, _ = inspect_playwright_sources(listing, "chromium")
        errors.extend(source_errors)
        if root_dir != f"{root.resolve().as_posix()}/tests/e2e":
            errors.append(f"config.rootDir {root_dir!r} is not in the listed checkout")
    if errors:
        raise ValueError(f"Playwright --list is contradictory ({len(errors)} errors): {errors[0]}")
    if (counts["total_specs"], counts["total_tests"]) != (
        EXPECTED_CANONICAL_SPEC_COUNT,
        EXPECTED_PLAYWRIGHT_TEST_COUNT,
    ):
        raise ValueError(
            f"Playwright --list gave {counts['total_tests']} tests in {counts['total_specs']} files, "
            f"expected {EXPECTED_PLAYWRIGHT_TEST_COUNT} in {EXPECTED_CANONICAL_SPEC_COUNT}"
        )
    return frozenset(result["test_id"] for result in results)


def _empty_counts() -> dict[str, int]:
    return {
        "total_specs": 0,
        "total_tests": 0,
        "passed": 0,
        "failed": 0,
        "skipped": 0,
        "timed_out": 0,
        "interrupted": 0,
        "flaky": 0,
        "malformed": 0,
    }


def _counts_from_results(
    results: list[Any],
    *,
    include_specs: bool = False,
) -> dict[str, int]:
    counts = _empty_counts()
    counts["total_tests"] = len(results)
    status_fields = {
        "passed": "passed",
        "failed": "failed",
        "skipped": "skipped",
        "timedOut": "timed_out",
        "interrupted": "interrupted",
        "flaky": "flaky",
        "malformed": "malformed",
    }
    spec_files: set[str] = set()
    for result in results:
        if not isinstance(result, dict):
            counts["malformed"] += 1
            continue
        status = result.get("status")
        field = status_fields.get(status) if isinstance(status, str) else None
        if field:
            counts[field] += 1
        else:
            counts["malformed"] += 1
        if include_specs:
            test_id = result.get("test_id")
            if isinstance(test_id, str) and "::" in test_id:
                spec_files.add(test_id.split("::", 1)[0])
    if include_specs:
        counts["total_specs"] = len(spec_files)
    return counts


def _pytest_result_for_node(
    nodeid: str, phase_reports: Any
) -> tuple[dict[str, Any], list[str]]:
    errors: list[str] = []
    if not isinstance(phase_reports, list) or not phase_reports:
        return (
            {
                "test_id": nodeid,
                "status": "malformed",
                "duration_ms": 0.0,
                "phases": phase_reports if isinstance(phase_reports, list) else [],
            },
            [f"{nodeid}: missing or malformed phase reports"],
        )

    phases: list[str] = []
    outcomes: list[str] = []
    duration_seconds = 0.0
    malformed = False
    phase_order = {"setup": 0, "call": 1, "teardown": 2}
    for index, report in enumerate(phase_reports):
        if not isinstance(report, dict):
            errors.append(f"{nodeid}: phase report {index} must be an object")
            malformed = True
            continue
        phase = report.get("phase")
        outcome = report.get("outcome")
        duration = report.get("duration_seconds")
        if not isinstance(phase, str) or phase not in phase_order:
            errors.append(f"{nodeid}: phase report {index} has invalid phase {phase!r}")
            malformed = True
        else:
            phases.append(phase)
        if not isinstance(outcome, str) or outcome not in {"passed", "failed", "skipped"}:
            errors.append(f"{nodeid}: phase report {index} has invalid outcome {outcome!r}")
            malformed = True
        else:
            outcomes.append(outcome)
        if (
            not isinstance(duration, (int, float))
            or isinstance(duration, bool)
            or not math.isfinite(float(duration))
            or float(duration) < 0
        ):
            errors.append(f"{nodeid}: phase report {index} has invalid duration_seconds")
            malformed = True
        else:
            duration_seconds += float(duration)

    if len(phases) != len(set(phases)):
        errors.append(f"{nodeid}: contains duplicate pytest phases")
        malformed = True
    if phases != sorted(phases, key=phase_order.__getitem__):
        errors.append(f"{nodeid}: pytest phases are out of order")
        malformed = True

    if malformed:
        status = "malformed"
    elif "failed" in outcomes:
        status = "failed"
    elif "skipped" in outcomes:
        status = "skipped"
    elif phases == ["setup", "call", "teardown"] and outcomes == [
        "passed",
        "passed",
        "passed",
    ]:
        status = "passed"
    else:
        status = "malformed"
        errors.append(f"{nodeid}: passing pytest result requires setup/call/teardown")

    return (
        {
            "test_id": nodeid,
            "status": status,
            "duration_ms": round(duration_seconds * 1000, 3),
            "phases": phase_reports,
        },
        errors,
    )


def parse_pytest_payload(
    payload: Any,
    *,
    expected_source: Any = None,
) -> tuple[list[dict[str, Any]], dict[str, int], list[str]]:
    """Recompute the complete pytest artifact projection from its raw payload."""
    errors: list[str] = []
    if not isinstance(payload, dict):
        return [], _empty_counts(), ["Pytest payload must be an object"]

    requested_ids = payload.get("requested_node_ids")
    if not isinstance(requested_ids, list) or any(
        not isinstance(nodeid, str) or not nodeid for nodeid in requested_ids
    ):
        errors.append("Pytest requested_node_ids must be a list of strings")
        requested_ids = []
    elif len(requested_ids) != len(set(requested_ids)):
        errors.append("Pytest requested_node_ids contains duplicates")

    requested_id_set = set(requested_ids)

    phase_reports = payload.get("phase_reports")
    if not isinstance(phase_reports, dict) or any(
        not isinstance(nodeid, str) for nodeid in phase_reports
    ):
        errors.append("Pytest phase_reports must be an object keyed by test id")
        phase_reports = {}
    collected_ids = set(phase_reports)
    unexpected_ids = sorted(collected_ids - requested_id_set)
    missing_ids = sorted(requested_id_set - collected_ids)
    if unexpected_ids:
        errors.append("unexpected collected test ids: " + ", ".join(unexpected_ids))
    if missing_ids:
        errors.append("missing exact test ids: " + ", ".join(missing_ids))

    collection_errors = payload.get("collection_errors")
    if not isinstance(collection_errors, list) or any(
        not isinstance(item, str) for item in collection_errors
    ):
        errors.append("Pytest collection_errors must be a list of strings")
    else:
        errors.extend(collection_errors)

    runner_start_source = payload.get("runner_start_source")
    if not isinstance(runner_start_source, dict):
        errors.append("Pytest payload missing runner_start_source")
    else:
        observed_commit = runner_start_source.get("commit_sha")
        observed_tree = runner_start_source.get("tree_sha")
        if not isinstance(observed_commit, str) or not SHA_RE.fullmatch(observed_commit):
            errors.append("Pytest runner_start_source commit_sha is invalid")
        if not isinstance(observed_tree, str) or not SHA_RE.fullmatch(observed_tree):
            errors.append("Pytest runner_start_source tree_sha is invalid")
        if isinstance(expected_source, dict):
            if observed_commit != expected_source.get("commit_sha"):
                errors.append(
                    "runner-start source SHA does not match declared tested source"
                )
            if observed_tree != expected_source.get("tree_sha"):
                errors.append(
                    "runner-start tree SHA does not match declared tested tree"
                )

    results: list[dict[str, Any]] = []
    for nodeid in requested_ids:
        result, result_errors = _pytest_result_for_node(
            nodeid, phase_reports.get(nodeid, [])
        )
        results.append(result)
        errors.extend(result_errors)
    return results, _counts_from_results(results), errors


def _strict_utc_timestamp(value: Any) -> datetime | None:
    if not isinstance(value, str) or not UTC_TIMESTAMP_RE.fullmatch(value):
        return None
    try:
        parsed = datetime.fromisoformat(value.removesuffix("Z") + "+00:00")
    except ValueError:
        return None
    return parsed if parsed.tzinfo == UTC else None


def validate_raw_artifact(
    artifact: Any,
    expected_runner: str,
    *,
    require_success: bool = True,
) -> list[str]:
    errors: list[str] = []
    label = f"raw {expected_runner}"
    if not isinstance(artifact, dict):
        return [f"{label} artifact must be an object"]
    for nf_path, nf_value in _find_non_finite_paths(artifact):
        errors.append(f"{label} contains non-finite number at {nf_path}: {nf_value!r}")
    if artifact.get("schema_version") != SCHEMA_VERSION:
        errors.append(f"{label} schema_version must be {SCHEMA_VERSION}")
    if artifact.get("runner") != expected_runner:
        errors.append(f"{label} runner identity mismatch")
    stored_hash = artifact.get("normalized_artifact_sha256")
    try:
        computed_hash = normalized_hash(artifact, "normalized_artifact_sha256")
    except (TypeError, ValueError) as exc:
        errors.append(f"{label} cannot be canonically serialized: {exc}")
    else:
        if stored_hash != computed_hash:
            errors.append(f"{label} normalized artifact hash mismatch")

    source = artifact.get("source")
    if not isinstance(source, dict):
        errors.append(f"{label} missing source identity")
    else:
        commit_sha = source.get("commit_sha")
        tree_sha = source.get("tree_sha")
        if not isinstance(commit_sha, str) or not SHA_RE.fullmatch(commit_sha):
            errors.append(f"{label} source commit_sha is invalid")
        if not isinstance(tree_sha, str) or not SHA_RE.fullmatch(tree_sha):
            errors.append(f"{label} source tree_sha is invalid")

    run = artifact.get("run")
    if not isinstance(run, dict):
        errors.append(f"{label} missing run metadata")
        run = {}
    for field in ("command", "version", "started_at", "ended_at"):
        value = run.get(field)
        if not isinstance(value, str) or not value:
            errors.append(f"{label} missing run.{field}")
    environment = run.get("environment")
    if not isinstance(environment, dict) or not environment:
        errors.append(f"{label} missing run.environment")
    started_at = _strict_utc_timestamp(run.get("started_at"))
    ended_at = _strict_utc_timestamp(run.get("ended_at"))
    if started_at is None:
        errors.append(f"{label} run.started_at must be a strict UTC timestamp ending in Z")
    if ended_at is None:
        errors.append(f"{label} run.ended_at must be a strict UTC timestamp ending in Z")
    if started_at is not None and ended_at is not None and ended_at < started_at:
        errors.append(f"{label} run.ended_at precedes run.started_at")
    exit_code = run.get("exit_code")
    if not isinstance(exit_code, int) or isinstance(exit_code, bool):
        errors.append(f"{label} run.exit_code must be an integer")

    payload = artifact.get("payload")
    try:
        computed_payload_hash = sha256_bytes(canonical_json_bytes(payload))
    except (TypeError, ValueError) as exc:
        errors.append(f"{label} payload cannot be canonically serialized: {exc}")
    else:
        if artifact.get("payload_sha256") != computed_payload_hash:
            errors.append(f"{label} payload hash mismatch")

    results = artifact.get("results")
    if not isinstance(results, list):
        errors.append(f"{label} results must be a list")
        results = []
    ids = [
        item.get("test_id")
        for item in results
        if isinstance(item, dict) and isinstance(item.get("test_id"), str)
    ]
    if len(ids) != len(results):
        errors.append(f"{label} contains malformed result entries")
    if len(ids) != len(set(ids)):
        errors.append(f"{label} contains duplicate normalized test ids")
    if any(
        not isinstance(item, dict)
        or not isinstance(item.get("status"), str)
        or item.get("status") not in TERMINAL_STATUSES
        or not isinstance(item.get("test_id"), str)
        or "::" not in item.get("test_id", "")
        for item in results
    ):
        errors.append(f"{label} contains invalid normalized result")

    counts = artifact.get("counts")
    parsed_counts = _counts_from_results(
        results,
        include_specs=(expected_runner == "playwright"),
    )
    if not _json_exactly_equal(counts, parsed_counts):
        errors.append(f"{label} counts contradict exact result list")
    integrity_errors = artifact.get("integrity_errors")
    if not isinstance(integrity_errors, list) or any(
        not isinstance(item, str) for item in integrity_errors
    ):
        errors.append(f"{label} integrity_errors must be a list of strings")
        integrity_errors = ["malformed integrity_errors"]
    if expected_runner == "playwright":
        project = environment.get("project") if isinstance(environment, dict) else None
        if not isinstance(project, str):
            errors.append(f"{label} run.environment.project must be a string")
            project = None
        payload_results, payload_counts, payload_errors = parse_playwright_payload(
            payload, expected_project=project
        )
        if "native_verification" in artifact:
            native_errors = validate_native_verification(
                artifact["native_verification"],
                expected_source=source if isinstance(source, dict) else None,
                expected_browser_returncode=(
                    exit_code
                    if isinstance(exit_code, int) and not isinstance(exit_code, bool)
                    else None
                ),
                require_success=require_success,
            )
            errors.extend(f"{label} {item}" for item in native_errors)
    elif expected_runner == "pytest":
        payload_results, payload_counts, payload_errors = parse_pytest_payload(
            payload,
            expected_source=source,
        )
    if expected_runner in {"playwright", "pytest"}:
        if not _json_exactly_equal(results, payload_results):
            errors.append(f"{label} results do not exactly match parsed payload")
        if not _json_exactly_equal(counts, payload_counts):
            errors.append(f"{label} counts do not exactly match parsed payload")
        if not _json_exactly_equal(integrity_errors, payload_errors):
            errors.append(f"{label} integrity_errors do not exactly match parsed payload")
    if require_success:
        if exit_code != 0:
            errors.append(f"{label} runner exited {exit_code}")
        if integrity_errors:
            errors.append(f"{label} carries integrity errors")
        if not results:
            errors.append(f"{label} has zero tests")
        if any(item.get("status") != "passed" for item in results if isinstance(item, dict)):
            errors.append(f"{label} contains non-passing, skipped, flaky, or malformed results")
    return errors


def _status_paths(root: Path) -> list[str]:
    proc = subprocess.run(
        ["git", "status", "-z", "--porcelain=v1", "--untracked-files=all", "--no-renames"],
        cwd=root,
        check=True,
        capture_output=True,
        text=True,
    )
    paths: list[str] = []
    for entry in proc.stdout.split("\0"):
        value = entry[3:]
        if value in WORKER_CONTEXT_PATHS or value.startswith(".orchestrator/task-briefs/"):
            continue
        if value:
            paths.append(value)
    return sorted(set(paths))


def _commit_field(root: Path, field: str, commit_sha: str) -> str:
    """Read one commit field; ``show -s`` still runs rename detection unless disabled."""
    return git_value(
        root, "show", "-s", "--no-renames", f"--format={field}", f"{commit_sha}^{{commit}}"
    )


def _intervening_touched_paths(root: Path, source_sha: str, head_sha: str) -> list[str]:
    """Return every literal path changed in ``source_sha..head_sha``.

    Only tree metadata is compared. Rename detection would read blob bodies a
    filtered clone does not hold, and would report only the destination of a
    rename, hiding the non-evidence path it moved away from. Each commit in
    ``source_sha..head_sha`` is diffed against its parents, except merges that
    join a ``source_sha``-descendant parent with an older pre-source branch are
    diffed against their ``source_sha``-descendant parent(s) so already-tested
    source changes are not misreported while merge-only changes still are.
    """
    rev_list = subprocess.run(
        [
            "git",
            "rev-list",
            "--topo-order",
            "--reverse",
            "--parents",
            f"{source_sha}..{head_sha}",
        ],
        cwd=root,
        check=True,
        capture_output=True,
        text=True,
    )
    source_descendants = {source_sha}
    diff_lines: list[str] = []
    for raw_line in rev_list.stdout.splitlines():
        parts = raw_line.split()
        if not parts:
            continue
        commit_sha, parents = parts[0], parts[1:]
        source_parents = [parent for parent in parents if parent in source_descendants]
        if source_parents:
            source_descendants.add(commit_sha)
            compare_parents = source_parents
        else:
            compare_parents = parents
        diff_lines.append(" ".join([commit_sha, *compare_parents]))
    if not diff_lines:
        return []
    proc = subprocess.run(
        [
            "git",
            "diff-tree",
            "--stdin",
            "-r",
            "-z",
            "-m",
            "--root",
            "--name-only",
            "--no-commit-id",
            "--no-renames",
        ],
        cwd=root,
        input="\n".join(diff_lines) + "\n",
        check=True,
        capture_output=True,
        text=True,
    )
    return sorted({path for path in proc.stdout.split("\0") if path})


def verify_evidence_relationship(
    root: Path,
    source: dict[str, Any],
    *,
    allow_worktree_evidence: bool,
) -> tuple[dict[str, Any], list[str]]:
    errors: list[str] = []
    if not isinstance(source, dict):
        return {}, ["tested source SHA/tree is malformed"]
    source_sha = source.get("commit_sha")
    source_tree = source.get("tree_sha")
    if (
        not isinstance(source_sha, str)
        or not isinstance(source_tree, str)
        or not SHA_RE.fullmatch(source_sha)
        or not SHA_RE.fullmatch(source_tree)
    ):
        return {}, ["tested source SHA/tree is malformed"]
    try:
        recorded_tree = _commit_field(root, "%T", source_sha)
        head_sha = git_value(root, "rev-parse", "HEAD")
    except subprocess.CalledProcessError as exc:
        return {}, [f"tested source commit cannot be resolved: {exc}"]
    if recorded_tree != source_tree:
        errors.append(
            f"tested tree mismatch: source commit has {recorded_tree}, artifact records {source_tree}"
        )

    relation = "exact_source_head"
    touched_paths: list[str] = []
    if head_sha != source_sha:
        ancestor = subprocess.run(
            ["git", "merge-base", "--is-ancestor", source_sha, head_sha],
            cwd=root,
            check=False,
        )
        if ancestor.returncode != 0:
            errors.append("tested source is not an ancestor of evidence HEAD")
        else:
            relation = "evidence_only_descendant"
            try:
                touched_paths = _intervening_touched_paths(root, source_sha, head_sha)
            except subprocess.CalledProcessError as exc:
                return {}, [f"intervening git history cannot be resolved: {exc}"]
            disallowed = sorted(set(touched_paths) - EVIDENCE_COMMIT_ALLOWLIST)
            if disallowed:
                errors.append(
                    "intervening commits touch non-evidence paths: " + ", ".join(disallowed)
                )
    try:
        worktree_paths = _status_paths(root)
    except subprocess.CalledProcessError as exc:
        return {}, [f"working tree status cannot be resolved: {exc}"]
    if worktree_paths:
        disallowed_worktree = sorted(set(worktree_paths) - EVIDENCE_COMMIT_ALLOWLIST)
        if disallowed_worktree:
            errors.append(
                "working tree contains non-evidence changes: " + ", ".join(disallowed_worktree)
            )
        elif not allow_worktree_evidence:
            errors.append("evidence validation requires a clean working tree")
    return (
        {
            "tested_source_sha": source_sha,
            "tested_tree_sha": source_tree,
            "evidence_head_sha": head_sha,
            "relation": relation,
            "intervening_touched_paths": touched_paths,
            "working_tree_paths": worktree_paths,
            "allowlist": sorted(EVIDENCE_COMMIT_ALLOWLIST),
        },
        errors,
    )


def validate_evidence_proof_at_generation(
    root: Path,
    source: dict[str, Any],
    proof: Any,
) -> list[str]:
    """Recompute every durable part of the generation-time Git proof."""
    label = "receipt evidence_proof_at_generation"
    if not isinstance(proof, dict):
        return [f"{label} must be an object"]
    if not isinstance(source, dict):
        return [f"{label} tested source SHA/tree is malformed"]

    source_sha = source.get("commit_sha")
    source_tree = source.get("tree_sha")
    evidence_head_sha = proof.get("evidence_head_sha")
    working_tree_paths = proof.get("working_tree_paths")
    errors: list[str] = []
    if (
        not isinstance(source_sha, str)
        or not isinstance(source_tree, str)
        or not SHA_RE.fullmatch(source_sha)
        or not SHA_RE.fullmatch(source_tree)
    ):
        return [f"{label} tested source SHA/tree is malformed"]
    if not isinstance(evidence_head_sha, str) or not SHA_RE.fullmatch(evidence_head_sha):
        return [f"{label} evidence_head_sha is invalid"]
    if not isinstance(working_tree_paths, list) or any(
        not isinstance(path, str) or not path for path in working_tree_paths
    ):
        errors.append(f"{label} working_tree_paths must be a list of paths")
        working_tree_paths = []
    if working_tree_paths != sorted(set(working_tree_paths)):
        errors.append(f"{label} working_tree_paths must be sorted and unique")
    disallowed_worktree = sorted(set(working_tree_paths) - EVIDENCE_COMMIT_ALLOWLIST)
    if disallowed_worktree:
        errors.append(
            f"{label} records non-evidence working tree paths: " + ", ".join(disallowed_worktree)
        )
    required_raw_paths = {RAW_PLAYWRIGHT_PATH, RAW_PYTEST_PATH}
    if not required_raw_paths.issubset(working_tree_paths):
        errors.append(f"{label} does not record both generated raw artifact paths")

    try:
        recorded_tree = _commit_field(root, "%T", source_sha)
        _commit_field(root, "%H", evidence_head_sha)
    except subprocess.CalledProcessError as exc:
        return errors + [f"{label} commit cannot be resolved: {exc}"]
    if recorded_tree != source_tree:
        errors.append(f"{label} tested source tree does not match its commit")

    relation = "exact_source_head"
    touched_paths: list[str] = []
    if evidence_head_sha != source_sha:
        ancestor = subprocess.run(
            ["git", "merge-base", "--is-ancestor", source_sha, evidence_head_sha],
            cwd=root,
            check=False,
        )
        if ancestor.returncode != 0:
            errors.append(f"{label} tested source is not an ancestor of evidence head")
        else:
            relation = "evidence_only_descendant"
            try:
                touched_paths = _intervening_touched_paths(root, source_sha, evidence_head_sha)
            except subprocess.CalledProcessError as exc:
                return errors + [f"{label} intervening git history cannot be resolved: {exc}"]
            disallowed = sorted(set(touched_paths) - EVIDENCE_COMMIT_ALLOWLIST)
            if disallowed:
                errors.append(
                    f"{label} intervening commits touch non-evidence paths: "
                    + ", ".join(disallowed)
                )

    expected = {
        "tested_source_sha": source_sha,
        "tested_tree_sha": source_tree,
        "evidence_head_sha": evidence_head_sha,
        "relation": relation,
        "intervening_touched_paths": touched_paths,
        "working_tree_paths": working_tree_paths,
        "allowlist": sorted(EVIDENCE_COMMIT_ALLOWLIST),
    }
    if proof != expected:
        errors.append(f"{label} does not exactly match recomputed Git relationship")
    return errors


def expected_aggregate_counts(
    artifacts: dict[str, dict[str, Any]],
) -> dict[str, int]:
    runner_counts = [
        artifact.get("counts")
        for artifact in artifacts.values()
        if isinstance(artifact.get("counts"), dict)
    ]

    def count_value(counts: dict[str, Any], field: str) -> int:
        value = counts.get(field)
        return value if isinstance(value, int) and not isinstance(value, bool) and value >= 0 else 0

    total_tests = sum(count_value(counts, "total_tests") for counts in runner_counts)
    passed = sum(count_value(counts, "passed") for counts in runner_counts)
    return {
        "total_tests": total_tests,
        "passed": passed,
        "non_passing": total_tests - passed,
        "total_scenarios": len(E2E_SCENARIOS),
        "automated_scenarios": sum(1 for scenario in E2E_SCENARIOS if not scenario.is_manual),
        "manual_pending_scenarios": sum(1 for scenario in E2E_SCENARIOS if scenario.is_manual),
    }


def bind_scenarios(
    artifacts: dict[str, dict[str, Any]],
    artifact_hashes: dict[str, str],
) -> tuple[list[dict[str, Any]], list[str]]:
    errors: list[str] = []
    indexes: dict[str, dict[str, dict[str, Any]]] = {}
    for runner, artifact in artifacts.items():
        index: dict[str, dict[str, Any]] = {}
        raw_results = artifact.get("results")
        if not isinstance(raw_results, list):
            errors.append(f"{runner} results must be a list")
            indexes[runner] = index
            continue
        for result in raw_results:
            if not isinstance(result, dict) or not isinstance(result.get("test_id"), str):
                continue
            test_id = result["test_id"]
            if test_id in index:
                errors.append(f"duplicate {runner} result for exact test id {test_id}")
            index[test_id] = result
        indexes[runner] = index

    scenario_results: list[dict[str, Any]] = []
    seen_scenarios: set[str] = set()
    for scenario in E2E_SCENARIOS:
        if scenario.scenario_id in seen_scenarios:
            errors.append(f"duplicate scenario id {scenario.scenario_id}")
            continue
        seen_scenarios.add(scenario.scenario_id)
        if scenario.is_manual:
            scenario_results.append(
                {
                    "scenario_id": scenario.scenario_id,
                    "priority": scenario.priority,
                    "name": scenario.name,
                    "automation_refs": list(scenario.automation_refs),
                    "status": "pending",
                    "route": "ODP-PLAN-UAT-SIGNOFF-001",
                }
            )
            continue

        bindings: list[dict[str, Any]] = []
        scenario_ok = True
        for test_id in scenario.automation_refs:
            runner = "playwright" if ".spec.ts::" in test_id else "pytest"
            result = indexes.get(runner, {}).get(test_id)
            if result is None:
                errors.append(f"{scenario.scenario_id} missing exact {runner} result for {test_id}")
                scenario_ok = False
                continue
            if result.get("status") != "passed":
                errors.append(
                    f"{scenario.scenario_id} exact result {test_id} is {result.get('status')}"
                )
                scenario_ok = False
            bindings.append(
                {
                    "runner": runner,
                    "test_id": test_id,
                    "raw_result": result,
                    "artifact_path": (
                        RAW_PLAYWRIGHT_PATH if runner == "playwright" else RAW_PYTEST_PATH
                    ),
                    "artifact_sha256": artifact_hashes[runner],
                }
            )
        scenario_results.append(
            {
                "scenario_id": scenario.scenario_id,
                "priority": scenario.priority,
                "name": scenario.name,
                "automation_refs": list(scenario.automation_refs),
                "status": "passed" if scenario_ok else "failed",
                "bindings": bindings,
            }
        )
    return scenario_results, errors


def validate_aggregate_receipt(receipt: dict[str, Any], *, require_success: bool = True) -> list[str]:
    """Shared aggregate envelope checks for packet verification and CI archival."""
    errors: list[str] = []
    if receipt.get("schema_version") != SCHEMA_VERSION:
        errors.append(f"receipt schema_version must be {SCHEMA_VERSION}")
    try:
        computed_hash = normalized_hash(receipt, "normalized_receipt_sha256")
    except (TypeError, ValueError, RecursionError) as exc:
        errors.append(f"execution receipt cannot be canonically serialized: {exc}")
    else:
        if receipt.get("normalized_receipt_sha256") != computed_hash:
            errors.append("receipt normalized hash mismatch")
    exit_code = receipt.get("exit_code")
    if not _is_strict_int(exit_code):
        errors.append("receipt exit_code must be an integer")
    validation_errors = receipt.get("validation_errors")
    if not isinstance(validation_errors, list) or any(not isinstance(item, str) for item in validation_errors):
        errors.append("receipt validation_errors must be a list of strings")
    if require_success:
        if receipt.get("status") != "passed" or not _is_strict_int(exit_code) or exit_code != 0:
            errors.append("receipt does not record a passing aggregate execution")
        if validation_errors:
            errors.append("receipt carries validation errors")
    elif receipt.get("status") not in ("passed", "failed"):
        errors.append("receipt status must be passed or failed")
    # These are non-negative integer counters even in an incomplete/failed packet.
    for field in ("runner_counts", "aggregate_counts"):
        counts = receipt.get(field)
        groups = list(counts.values()) if field == "runner_counts" and isinstance(counts, dict) else [counts]
        if not groups or any(not isinstance(group, dict) or not group
                             or any(not _is_strict_int(value) or value < 0 for value in group.values())
                             for group in groups):
            errors.append(f"receipt {field} must contain non-negative integer counts")
    return errors


def reconcile_receipt(
    receipt: dict[str, Any],
    artifacts: dict[str, dict[str, Any]],
    artifact_hashes: dict[str, str],
) -> list[str]:
    """Compare an aggregate receipt with the two raw artifacts it was built from."""
    errors: list[str] = []
    sources = [artifact.get("source") for artifact in artifacts.values()]
    if sources[0] != sources[1]:
        errors.append("raw runner artifacts do not share the exact tested source/tree")
    if receipt.get("tested_source") != sources[0]:
        errors.append("receipt tested_source does not match both raw runner artifacts")
    receipt_artifacts = receipt.get("artifacts")
    if not isinstance(receipt_artifacts, list):
        errors.append("receipt artifacts must be a list")
    else:
        expected_runners = set(artifacts)
        artifact_runners = [
            item.get("runner")
            for item in receipt_artifacts
            if isinstance(item, dict) and isinstance(item.get("runner"), str)
        ]
        if len(artifact_runners) != len(receipt_artifacts):
            errors.append("receipt artifact reconciliation entries must be objects")
        if (
            len(artifact_runners) != len(expected_runners)
            or len(artifact_runners) != len(set(artifact_runners))
            or set(artifact_runners) != expected_runners
        ):
            errors.append(
                "receipt artifact reconciliations must contain each runner exactly once"
            )
        receipt_index = {
            item["runner"]: item
            for item in receipt_artifacts
            if isinstance(item, dict)
            and isinstance(item.get("runner"), str)
            and item.get("runner") in expected_runners
        }
        for runner, artifact in artifacts.items():
            entry = receipt_index.get(runner)
            if not isinstance(entry, dict):
                errors.append(f"receipt missing {runner} artifact reconciliation")
                continue
            expected_path = RAW_PLAYWRIGHT_PATH if runner == "playwright" else RAW_PYTEST_PATH
            if entry.get("path") != expected_path:
                errors.append(f"receipt {runner} artifact path mismatch")
            if entry.get("sha256") != artifact_hashes[runner]:
                errors.append(f"receipt {runner} artifact hash mismatch")
            if entry.get("normalized_artifact_sha256") != artifact.get(
                "normalized_artifact_sha256"
            ):
                errors.append(f"receipt {runner} normalized artifact hash mismatch")
            raw_run = artifact.get("run")
            run = raw_run if isinstance(raw_run, dict) else {}
            for field in (
                "command",
                "version",
                "started_at",
                "ended_at",
                "exit_code",
                "environment",
            ):
                if not _json_exactly_equal(entry.get(field), run.get(field)):
                    errors.append(f"receipt {runner} metadata mismatch for {field}")

    expected_results, binding_errors = bind_scenarios(artifacts, artifact_hashes)
    errors.extend(binding_errors)
    actual_results = receipt.get("scenario_results")
    if not _json_exactly_equal(actual_results, expected_results):
        errors.append("receipt scenario bindings do not exactly match raw results")
    ids = (
        [
            item.get("scenario_id")
            for item in actual_results
            if isinstance(item, dict) and isinstance(item.get("scenario_id"), str)
        ]
        if isinstance(actual_results, list)
        else []
    )
    if len(ids) != len(E2E_SCENARIOS) or len(ids) != len(set(ids)):
        errors.append("receipt has missing or duplicate scenario results")

    raw_playwright_counts = artifacts["playwright"].get("counts")
    playwright_counts = (
        raw_playwright_counts if isinstance(raw_playwright_counts, dict) else {}
    )
    if (
        playwright_counts.get("total_specs") != EXPECTED_CANONICAL_SPEC_COUNT
        or playwright_counts.get("total_tests") != EXPECTED_PLAYWRIGHT_TEST_COUNT
        or playwright_counts.get("passed") != EXPECTED_PLAYWRIGHT_TEST_COUNT
    ):
        errors.append(
            "Playwright receipt counts do not prove "
            f"{EXPECTED_CANONICAL_SPEC_COUNT} specs / "
            f"{EXPECTED_PLAYWRIGHT_TEST_COUNT} passes"
        )
    raw_pytest_counts = artifacts["pytest"].get("counts")
    pytest_counts = raw_pytest_counts if isinstance(raw_pytest_counts, dict) else {}
    expected_pytest_count = len(PYTEST_NODE_IDS)
    if (
        pytest_counts.get("total_tests") != expected_pytest_count
        or pytest_counts.get("passed") != expected_pytest_count
    ):
        errors.append(
            f"Pytest receipt counts do not prove {expected_pytest_count} passes"
        )
    if not _json_exactly_equal(receipt.get("runner_counts"), {
        runner: artifact.get("counts") for runner, artifact in artifacts.items()
    }):
        errors.append("receipt runner_counts do not match raw artifacts")
    if not _json_exactly_equal(receipt.get("aggregate_counts"), expected_aggregate_counts(artifacts)):
        errors.append("receipt aggregate_counts do not match raw artifacts")
    return errors


def validate_runner_completion(
    receipt: dict[str, Any], artifacts: dict[str, dict[str, Any]]
) -> list[str]:
    """Prove one ``run_product_e2e.sh`` execution produced this packet and ended well.

    The process that ran the stages cannot say how it ended. Its supervisor can: it
    waits for that process, removes the stack, and only then writes the receipt, so
    ``generated_at`` is when the whole packet was finished.
    """
    label = "receipt runner_completion"
    completion = receipt.get("runner_completion")
    if not isinstance(completion, dict) or set(completion) != {
        "run_id",
        "started_at",
        "environment",
        "stage_exit_codes",
        "runner_exit_code",
        "cleanup_exit_code",
    }:
        return [f"{label} is missing or malformed: the product runner did not finish"]
    errors: list[str] = []
    native = artifacts["playwright"].get("native_verification")
    run_id = completion["run_id"]
    for owner, observed in (
        ("native_verification", native.get("run_id") if isinstance(native, dict) else None),
        ("pytest artifact", artifacts["pytest"].get("run_id")),
    ):
        if not _is_non_empty_str(run_id) or run_id != observed:
            errors.append(f"{label} run_id {run_id!r} is not the {owner} run_id {observed!r}")
    for owner, observed in (
        (label, completion["environment"]),
        ("native_verification", native.get("environment") if isinstance(native, dict) else None),
        ("pytest artifact", artifacts["pytest"].get("environment")),
    ):
        if observed != PRODUCT_ENVIRONMENT:
            errors.append(f"{owner} environment is {observed!r}, expected {PRODUCT_ENVIRONMENT!r}")
    for field in ("runner_exit_code", "cleanup_exit_code"):
        if not _is_strict_int(completion[field]) or completion[field] != 0:
            errors.append(f"{label} {field} is {completion[field]!r}, expected 0")
    codes = completion["stage_exit_codes"]
    if not isinstance(codes, dict) or set(codes) != set(PRODUCT_RUNNER_STAGES):
        errors.append(f"{label} must hold exactly the stages {', '.join(PRODUCT_RUNNER_STAGES)}")
    else:
        errors.extend(
            f"{label} stage {stage} exited {codes[stage]!r}"
            for stage in PRODUCT_RUNNER_STAGES
            if not _is_strict_int(codes[stage]) or codes[stage] != 0
        )
    moments: list[tuple[str, Any]] = [("runner start", completion["started_at"])]
    for runner in ("playwright", "pytest"):
        run = artifacts[runner].get("run")
        run = run if isinstance(run, dict) else {}
        moments += [(f"{runner} {field}", run.get(field)) for field in ("started_at", "ended_at")]
    moments.append(("receipt generated_at", receipt.get("generated_at")))
    previous: tuple[str, datetime] | None = None
    now = datetime.now(UTC)
    for name, value in moments:
        moment = _strict_utc_timestamp(value)
        if moment is None:
            errors.append(f"{label} {name} must be a strict UTC timestamp, got {value!r}")
            continue
        if moment > now:
            errors.append(f"{label} {name} is in the future: {value!r}")
        if previous is not None and moment < previous[1]:
            errors.append(f"{label} {name} precedes {previous[0]}: artifacts of different runs")
        previous = (name, moment)
    return errors


def validate_receipt_packet(
    root: Path,
    *,
    allow_worktree_evidence: bool = False,
    require_completion: bool = False,
    packet_dir: Path | None = None,
) -> list[str]:
    """Check the packet of ``root`` and the working tree it lies in, or a copy of it.

    A copy in ``packet_dir`` is judged by itself: by its three files, the generation
    proof among them, and the immutable commits that proof names. What the checkout
    holds by then, for example the files of the next run, says nothing about it.
    """
    errors: list[str] = []

    def located(relative: str) -> Path:
        return root / relative if packet_dir is None else packet_dir / Path(relative).name

    paths = {"playwright": RAW_PLAYWRIGHT_PATH, "pytest": RAW_PYTEST_PATH}
    artifacts: dict[str, dict[str, Any]] = {}
    artifact_hashes: dict[str, str] = {}
    for runner, relative in paths.items():
        path = located(relative)
        if not path.is_file():
            errors.append(f"missing raw {runner} artifact: {relative}")
            continue
        try:
            raw_bytes = path.read_bytes()
            artifact_hashes[runner] = sha256_bytes(raw_bytes)
            artifact = decode_strict_json_bytes(raw_bytes)
            errors.extend(validate_raw_artifact(artifact, runner))
            if isinstance(artifact, dict):
                artifacts[runner] = artifact
        except (OSError, json.JSONDecodeError, ValueError, RecursionError) as exc:
            errors.append(f"raw {runner} artifact is malformed: {exc}")
    receipt_path = located(RECEIPT_PATH)
    if not receipt_path.is_file():
        errors.append(f"missing execution receipt: {RECEIPT_PATH}")
        return errors
    try:
        receipt = read_json(receipt_path)
    except (OSError, json.JSONDecodeError, ValueError, RecursionError) as exc:
        errors.append(f"execution receipt is malformed: {exc}")
        return errors

    errors.extend(validate_aggregate_receipt(receipt))

    if len(artifacts) == 2:
        source = receipt.get("tested_source")
        if isinstance(source, dict):
            if packet_dir is None:
                _proof, proof_errors = verify_evidence_relationship(
                    root, source, allow_worktree_evidence=allow_worktree_evidence
                )
                errors.extend(proof_errors)
            errors.extend(
                validate_evidence_proof_at_generation(
                    root, source, receipt.get("evidence_proof_at_generation")
                )
            )
        errors.extend(reconcile_receipt(receipt, artifacts, artifact_hashes))
        # Historical receipts have none. The packet of a run that just succeeded must.
        if require_completion or "runner_completion" in receipt:
            errors.extend(validate_runner_completion(receipt, artifacts))
    return errors


def validate_acceptance_scenarios_and_inventory(root: Path) -> list[str]:
    """Validate the executable registry and canonical test inventory.

    The checked-in execution packet is intentionally validated separately by
    :func:`validate_receipt_packet`.  A receipt proves one exact tested source;
    ordinary commits after that source are expected to make it stale until the
    product E2E runner emits a fresh packet.  Treating that expected staleness as
    a generic product-unit-test failure deadlocks every reviewed dev merge.
    """
    errors: list[str] = []
    scenario_ids = [scenario.scenario_id for scenario in E2E_SCENARIOS]
    if len(scenario_ids) != len(set(scenario_ids)):
        errors.append("acceptance registry contains duplicate scenario ids")

    for scenario in E2E_SCENARIOS:
        for ref in scenario.automation_refs:
            if any(deleted in ref for deleted in DELETED_SPEC_REFERENCES):
                errors.append(f"{scenario.scenario_id} cites a deleted spec reference: {ref}")
            if scenario.is_manual:
                continue
            if ref.count("::") != 1:
                errors.append(
                    f"{scenario.scenario_id} must use one exact normalized test id: {ref}"
                )
                continue
            file_name, exact_title = ref.split("::", 1)
            target = root / file_name
            if not target.is_file():
                errors.append(f"{scenario.scenario_id} exact test file is missing: {file_name}")
            elif exact_title not in target.read_text(encoding="utf-8"):
                errors.append(f"{scenario.scenario_id} exact test title is missing: {ref}")

    actual_inventory = tuple(
        sorted(
            str(path.relative_to(root)).replace(os.sep, "/")
            for path in (root / "tests/e2e").glob("*.spec.ts")
            if path.is_file()
        )
    )
    if actual_inventory != tuple(sorted(CANONICAL_SPEC_INVENTORY)):
        errors.append(
            "canonical Playwright spec inventory differs from the explicit "
            f"{EXPECTED_CANONICAL_SPEC_COUNT}-file registry"
        )

    proc = subprocess.run(
        ["npx", "playwright", "test", "--list", "--project=chromium"],
        cwd=root,
        check=False,
        capture_output=True,
        text=True,
    )
    if proc.returncode != 0:
        errors.append(f"Playwright --list exited {proc.returncode}: {proc.stderr.strip()}")
    else:
        match = re.search(r"Total:\s*(\d+)\s*tests\s*in\s*(\d+)\s*files", proc.stdout)
        if not match:
            errors.append("Playwright --list output has no parseable total")
        elif (
            int(match.group(1)) != EXPECTED_PLAYWRIGHT_TEST_COUNT
            or int(match.group(2)) != EXPECTED_CANONICAL_SPEC_COUNT
        ):
            errors.append(
                "Playwright inventory must be exactly "
                f"{EXPECTED_PLAYWRIGHT_TEST_COUNT} tests in "
                f"{EXPECTED_CANONICAL_SPEC_COUNT} files"
            )

    return errors
