"""Tests for product CI parallel jobs refactoring and aggregator verification.

Validates that:
1. .github/workflows/ci.yml splits product checks into isolated parallel runners.
2. Acceptance commands have one owning lane; redundant file executions stay retired.
3. Required runner dependencies (PostgreSQL service/env, Node 20, npm ci, fetch-depth 0)
   are configured for each owning lane.
4. The product job aggregates results fail-closed under all circumstances.
5. delivery_toolchain/governance/verify_ci_product_jobs.py enforces all required
   acceptance criteria (missing lane, malformed lane, missing result, unknown result,
   failure, cancelled, unexpected skip, tooling skip) for both scopes.
"""

from __future__ import annotations

import ast
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
from copy import deepcopy
from pathlib import Path
from typing import Any

import pytest
import yaml

from delivery_toolchain.governance import verify_ci_product_jobs as product_jobs
from delivery_toolchain.governance.classify_change_review_scope import (
    classify_paths,
    load_manifest,
)
from delivery_toolchain.governance.verify_ci_product_jobs import (
    REQUIRED_PRODUCT_LANES,
    parse_needs,
    verify_product_lanes,
)
from tests.contract.test_runtime_release_workflow import _actions_expression
from tests.tooling.test_ci_orchestrator_parallel import (
    GATE_STRATEGY,
    MARKER_FILTER,
    NOT_QUICK,
    ORCHESTRATOR_CHECK,
    ORCHESTRATOR_SHARD_JOB,
    ORCHESTRATOR_TEST_STEP,
    QUICK_IF,
    QUICK_ONLY,
    REUSED_RUN,
    SHARD_IF,
    SHARD_VERIFY_STEP,
    VISUAL_AUDIT_CAPTURE_FILE,
    _named_step,
    _run_verify,
    orchestrator_shard_argvs,
)

ROOT = Path(__file__).resolve().parents[2]
CI_WORKFLOW_PATH = ROOT / ".github" / "workflows" / "ci.yml"
VERIFY_SCRIPT_PATH = ROOT / "delivery_toolchain" / "governance" / "verify_ci_product_jobs.py"


def tokenize_command_line(line: str) -> list[str]:
    """Tokenize a shell command line while preserving quotes and separating punctuation operators."""
    lexer = shlex.shlex(line, posix=True, punctuation_chars=True)
    lexer.whitespace_split = False
    lexer.commenters = "#"
    return list(lexer)


def parse_executable_commands_from_script(script: str) -> list[list[str]]:
    """Extract individual executable command argv lists from a GitHub Actions run block.

    Correctly handles:
    - Multi-line run blocks
    - Backslash line continuations
    - Shell comments (# ...)
    - Sequential and chained commands (;, &&, ||, |, &)
    """
    if not script or not script.strip():
        return []

    lines = script.splitlines()
    logical_lines: list[str] = []
    buf: list[str] = []

    for line in lines:
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            if buf:
                logical_lines.append(" ".join(buf))
                buf = []
            continue
        if stripped.endswith("\\"):
            buf.append(stripped[:-1].strip())
        else:
            buf.append(stripped)
            logical_lines.append(" ".join(buf))
            buf = []
    if buf:
        logical_lines.append(" ".join(buf))

    commands: list[list[str]] = []
    for log_line in logical_lines:
        try:
            tokens = tokenize_command_line(log_line)
        except ValueError:
            tokens = log_line.split()

        current_cmd: list[str] = []
        for token in tokens:
            if token in (";", "&&", "||", "|", "&"):
                if current_cmd:
                    commands.append(current_cmd)
                    current_cmd = []
            else:
                current_cmd.append(token)
        if current_cmd:
            commands.append(current_cmd)

    return commands


def count_exact_command_occurrences(
    jobs: dict[str, Any],
    expected_command_str: str,
) -> dict[str, int]:
    """Find exact occurrences of expected_command_str across all jobs.

    Returns a dict mapping job_name -> count of exact matches.
    """
    expected_argv = tokenize_command_line(expected_command_str)
    occurrences: dict[str, int] = {}

    for job_name, job_data in jobs.items():
        if not isinstance(job_data, dict):
            continue
        count = 0
        for step in job_data.get("steps", []):
            run_script = step.get("run", "")
            if not run_script:
                continue
            step_commands = parse_executable_commands_from_script(run_script)
            for cmd_argv in step_commands:
                if cmd_argv == expected_argv:
                    count += 1
        if count > 0:
            occurrences[job_name] = count

    return occurrences


def pytest_addopts_reporting_errors(workflow: dict[str, Any]) -> list[str]:
    """Keep inherited pytest options from narrowing the required acceptance commands."""
    scopes = [("workflow", workflow)]
    for name, job in workflow.get("jobs", {}).items():
        scopes.append((name, job))
        scopes.extend((f"{name}/step{index}", step) for index, step in enumerate(job.get("steps", [])))
    errors = []
    for name, scope in scopes:
        env = scope.get("env", {})
        if "PYTEST_ADDOPTS" not in env:
            continue
        value = env["PYTEST_ADDOPTS"]
        if value == "":
            continue
        try:
            options = shlex.split(value) if isinstance(value, str) else []
        except ValueError:
            options = []
        if len(options) != 1 or not re.fullmatch(
            r"--junitxml=\.odp_data/ci/[A-Za-z0-9][A-Za-z0-9_.-]*\.xml", options[0]
        ):
            errors.append(f"{name}: PYTEST_ADDOPTS must contain only a literal CI JUnit report path")
    return errors


PRODUCT_UNIT_COMMAND = (
    'uv run pytest -m "not requires_live_env and not performance" --ignore=tests/tooling'
    " --ignore=tests/security --ignore=tests/e2e/test_acceptance_coverage.py"
    " --ignore=tests/e2e/test_live_business_journeys.py"
    " --ignore=tests/e2e/test_live_journey_evidence_coverage.py"
    " --ignore=tests/e2e/test_visual_audit_capture.py"
    " tests modules apps shared models -n auto"
)
RECEIPT_UNIT_FILE = "tests/e2e/test_acceptance_coverage.py"
LIVE_JOURNEY_UNIT_FILES = (
    "tests/e2e/test_live_business_journeys.py",
    "tests/e2e/test_live_journey_evidence_coverage.py",
)
# E2E files the orchestrator shards own alone, one shard each.
SHARD_OWNED_E2E_FILES = (*LIVE_JOURNEY_UNIT_FILES, VISUAL_AUDIT_CAPTURE_FILE)
ORCHESTRATOR_E2E_UNIT_FILES = (RECEIPT_UNIT_FILE, *SHARD_OWNED_E2E_FILES)
SECURITY_UNIT_FILE = "tests/security/test_security_unit.py"
# The required product-security lane runs `make security`; this is the one
# pytest line of that existing Makefile recipe, matched verbatim (no marker
# filter, so it selects every tests/security case the unit lane would).
SECURITY_MAKE_RECIPE_LINE = "\t$(UV) run pytest tests/security"
SECURITY_PYTEST_ARGS = ["tests/security"]
# A synthetic stand-in for every selection root either lane names. Each file
# holds one trivial case; no repository test or source body is collected.
SYNTHETIC_SELECTION_TREE = (
    ".orchestrator/test_orchestrator_unit.py",
    # The files an orchestrator shard names explicitly, which `rest` ignores.
    ".orchestrator/test_supervisor.py",
    ".orchestrator/test_worker_failure_policy.py",
    ".orchestrator/test_dispatch_policy.py",
    ".orchestrator/test_watch_events.py",
    "scripts/test_ai_status.py",
    "delivery_toolchain/test_toolchain_unit.py",
    "scripts/test_script_unit.py",
    "tests/tooling/test_tooling_unit.py",
    "infra/test_infra_unit.py",
    RECEIPT_UNIT_FILE,
    *SHARD_OWNED_E2E_FILES,
    "tests/e2e/test_other_e2e_unit.py",
    SECURITY_UNIT_FILE,
    "tests/unit/test_product_unit.py",
    "modules/test_module_unit.py",
    "apps/test_app_unit.py",
    "shared/test_shared_unit.py",
    "models/test_model_unit.py",
)


def lane_pytest_argv(jobs: dict[str, Any], lane: str, step_name: str) -> list[str]:
    """Return the one `uv run pytest` argv a lane step really executes."""
    step, = [step for step in jobs[lane]["steps"] if step.get("name") == step_name]
    commands = [command for command in parse_executable_commands_from_script(step["run"])
                if command[:3] == ["uv", "run", "pytest"]]
    assert len(commands) == 1, f"{lane}/{step_name}: expected one pytest invocation, found {commands}"
    return commands[0][3:]


def synthetic_collected_files(tree: Path, pytest_args: list[str]) -> list[str]:
    """Collect the actual lane argv against the synthetic tree and report selected files."""
    if not (tree / "pytest.ini").exists():
        (tree / "pytest.ini").write_text("[pytest]\n", encoding="utf-8")
        for relative in SYNTHETIC_SELECTION_TREE:
            target = tree / relative
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text("def test_selected():\n    pass\n", encoding="utf-8")
    args = list(pytest_args)
    if "-n" in args:  # worker fan-out does not change which files are selected
        index = args.index("-n")
        del args[index:index + 2]
    env = {key: value for key, value in os.environ.items() if key != "PYTEST_ADDOPTS"}
    result = subprocess.run(
        [sys.executable, "-m", "pytest", "--collect-only", "-q", "-p", "no:cacheprovider", *args],
        cwd=tree, env=env, capture_output=True, text=True, check=False,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    return sorted({line.split("::", 1)[0] for line in result.stdout.splitlines() if "::" in line})


def security_lane_pytest_argv(jobs: dict[str, Any], makefile_text: str) -> list[str]:
    """Return the security lane's pytest argv only while its real callers are unchanged."""
    assert count_exact_command_occurrences(jobs, "make security") == {"product-security": 1}
    recipe = makefile_text.split("\nsecurity:", 1)[1].split("\n\n", 1)[0].splitlines()[1:]
    assert recipe == [SECURITY_MAKE_RECIPE_LINE], f"make security recipe changed: {recipe}"
    return list(SECURITY_PYTEST_ARGS)


def receipt_unit_lane_owners(
    jobs: dict[str, Any], tree: Path, makefile_text: str | None = None,
) -> dict[str, list[str]]:
    if makefile_text is None:
        makefile_text = (ROOT / "Makefile").read_text(encoding="utf-8")
    lanes = {
        "product-lint-unit": lane_pytest_argv(jobs, "product-lint-unit", "Test product code"),
        "product-security": security_lane_pytest_argv(jobs, makefile_text),
    }
    selected = {lane: synthetic_collected_files(tree, args) for lane, args in lanes.items()}
    # The orchestrator check owns what its shards select together.
    shards = [synthetic_collected_files(tree, argv) for argv in orchestrator_shard_argvs(jobs).values()]
    selected["orchestrator"] = sorted(path for files in shards for path in files)
    return selected


@pytest.fixture(scope="module")
def ci_workflow() -> dict[str, Any]:
    assert CI_WORKFLOW_PATH.exists(), f"{CI_WORKFLOW_PATH} does not exist."
    data = yaml.safe_load(CI_WORKFLOW_PATH.read_text(encoding="utf-8"))
    assert isinstance(data, dict), "ci.yml must parse to a dictionary."
    return data


def test_ci_workflow_triggers(ci_workflow: dict[str, Any]) -> None:
    triggers = ci_workflow.get("on") or ci_workflow.get(True)
    assert isinstance(triggers, dict), "Workflow must have trigger definitions."
    assert "push" in triggers
    assert "pull_request" in triggers
    assert "merge_group" in triggers
    assert set(triggers["push"].get("branches", [])) == {"main", "dev"}
    assert set(triggers["pull_request"].get("branches", [])) == {"main", "dev"}
    assert triggers["merge_group"].get("types") == ["checks_requested"]


def test_ci_workflow_jobs_structure(ci_workflow: dict[str, Any]) -> None:
    jobs = ci_workflow.get("jobs", {})
    assert "change-scope" in jobs
    assert "orchestrator" in jobs
    assert "product" in jobs
    assert "performance-gate" in jobs
    assert "product-e2e-gate" in jobs

    for lane in REQUIRED_PRODUCT_LANES:
        assert lane in jobs, f"Expected product lane {lane!r} in ci.yml jobs."


def test_ci_workflow_product_lanes_isolated(ci_workflow: dict[str, Any]) -> None:
    jobs = ci_workflow["jobs"]

    for lane in REQUIRED_PRODUCT_LANES:
        job = jobs[lane]
        assert job.get("runs-on") == "ubuntu-latest"
        assert job.get("needs") == ["freeze-policy", "change-scope"]
        if_cond = str(job.get("if", ""))
        assert "needs.change-scope.outputs.scope != 'development_tooling'" in if_cond


def test_ci_workflow_orchestrator_runner_supports_the_sandbox(ci_workflow: dict[str, Any]) -> None:
    """Every orchestrator shard measures the boundary under the reviewed profile alone.

    Ubuntu 26.04 (ubuntu-latest) enables its own bwrap-userns-restrict profile
    for /usr/bin/bwrap. Loading the reviewed profile beside it is an attachment
    conflict the kernel resolves by confining neither, so Bubblewrap fails with
    "setting up uid map: Permission denied". The job stays on the release that
    matches the host contract and refuses that collision before loading.
    """
    job = ci_workflow["jobs"][ORCHESTRATOR_SHARD_JOB]

    assert job.get("runs-on") == "ubuntu-24.04"
    install = next(step for step in job["steps"] if step.get("name") == "Install sandbox dependency")
    assert "if" not in install, "every shard installs the sandbox it tests"
    script = install["run"]
    refuse = script.index("[ -e /etc/apparmor.d/bwrap-userns-restrict ]")
    load = script.index("sudo install -m 0644 .orchestrator/profiles/bwrap /etc/apparmor.d/bwrap")
    assert refuse < load
    assert "::error::" in script[refuse:load]
    assert "exit 1" in script[refuse:load]
    assert "sudo apparmor_parser -r /etc/apparmor.d/bwrap" in script[load:]


def test_ci_workflow_product_aggregate_job(ci_workflow: dict[str, Any]) -> None:
    jobs = ci_workflow["jobs"]
    product_job = jobs["product"]

    assert product_job.get("runs-on") == "ubuntu-latest"
    assert product_job.get("if") == "always()" or "always()" in str(product_job.get("if"))

    needs = product_job.get("needs", [])
    assert isinstance(needs, list)
    assert "change-scope" in needs
    for lane in REQUIRED_PRODUCT_LANES:
        assert lane in needs, f"Aggregate product job must list {lane!r} in needs."

    steps = product_job.get("steps", [])
    verify_step = next(
        (s for s in steps if "verify_ci_product_jobs.py" in str(s.get("run", ""))),
        None,
    )
    assert verify_step is not None, "product job must execute verify_ci_product_jobs.py"
    env = verify_step.get("env", {})
    assert "NEEDS_JSON" in env or "--needs" in verify_step.get("run", "")


def test_ci_workflow_command_exact_single_ownership(ci_workflow: dict[str, Any]) -> None:
    """Assert each required acceptance command is present in exactly one lane of a full run.

    A quick run repeats some of them in steps no full run starts;
    test_quick_checks_are_the_full_lanes_own holds those to the owner's text.
    """
    jobs = {name: {**job, "steps": [step for step in job.get("steps", []) if step.get("if") != QUICK_IF]}
            for name, job in ci_workflow["jobs"].items()}

    # Required acceptance selections, each with one owning lane. Official
    # real-estate PostgreSQL cases belong to the complete database selection.
    expected_command_lanes = {
        "uv run ruff check tests modules apps shared models solver pipelines infra": "product-lint-unit",
        PRODUCT_UNIT_COMMAND: "product-lint-unit",
        'uv run pytest -m "requires_live_env" tests/contract tests/ops tests/integration -x --tb=short -vv -n3 --dist=loadfile --max-worker-restart=0': "product-db",
        "make api-contract": "product-api-contract",
        "make security": "product-security",
        "make node-check": "product-node",
    }

    official_file = "tests/integration/test_official_real_estate_postgresql.py"
    for job in jobs.values():
        for step in job.get("steps", []):
            for command in parse_executable_commands_from_script(step.get("run", "")):
                if command[:3] == ["uv", "run", "pytest"]:
                    assert official_file not in [arg.removeprefix("./") for arg in command[3:]], (
                        "Official PostgreSQL cases are covered by the complete SQL selection; "
                        "a dedicated file invocation runs the same cases twice."
                    )

    for expected_cmd, expected_lane in expected_command_lanes.items():
        occurrences = count_exact_command_occurrences(jobs, expected_cmd)
        total_count = sum(occurrences.values())

        assert total_count == 1, (
            f"Command {expected_cmd!r} must have exactly 1 occurrence across the entire workflow, "
            f"found total {total_count} in lanes: {occurrences}"
        )
        assert list(occurrences.keys()) == [expected_lane], (
            f"Command {expected_cmd!r} expected uniquely in {expected_lane!r}, "
            f"found in: {list(occurrences.keys())}"
        )
        assert occurrences[expected_lane] == 1


@pytest.mark.parametrize("duplicate_command", [
    "uv run pytest tests/integration/test_official_real_estate_postgresql.py",
    "uv run pytest -vv ./tests/integration/test_official_real_estate_postgresql.py",
])
def test_official_postgresql_cases_reject_duplicate_ci_runs(
    ci_workflow: dict[str, Any], duplicate_command: str,
) -> None:
    workflow = deepcopy(ci_workflow)
    workflow["jobs"]["product-db"]["steps"].append({"run": duplicate_command})
    with pytest.raises(AssertionError, match="same cases twice"):
        test_ci_workflow_command_exact_single_ownership(workflow)


def test_delivery_tooling_keeps_a_required_unconditional_owner(ci_workflow: dict[str, Any]) -> None:
    """Moving tooling out of product must never make its only owner optional."""
    jobs = ci_workflow["jobs"]
    owner = jobs[ORCHESTRATOR_SHARD_JOB]
    assert owner.get("if") == SHARD_IF
    assert owner.get("continue-on-error", False) is False
    argvs = orchestrator_shard_argvs(jobs)
    assert argvs and all(argv[:2] == MARKER_FILTER for argv in argvs.values())
    step, = [step for step in owner["steps"] if step.get("name") == ORCHESTRATOR_TEST_STEP]
    assert step.get("if") is None
    assert step.get("continue-on-error", False) is False
    # The required check reports the shards on every run and is never optional.
    check = jobs[ORCHESTRATOR_CHECK]
    assert check.get("if") == "always()"
    assert ORCHESTRATOR_SHARD_JOB in check["needs"]
    assert check.get("continue-on-error", False) is False
    policy = json.loads((ROOT / ".github/branch-protection/policy.json").read_text())
    assert ORCHESTRATOR_CHECK in policy["required_status_checks"]


def test_receipt_unit_file_has_one_owner_in_tooling_and_mixed_scope(
    ci_workflow: dict[str, Any], tmp_path: Path,
) -> None:
    """The unconditional tooling lane owns the receipt & journey unit files; product never repeats them."""
    selected = receipt_unit_lane_owners(ci_workflow["jobs"], tmp_path)
    # Tooling-only scope runs just the orchestrator lane, which must select them once.
    for path in ORCHESTRATOR_E2E_UNIT_FILES:
        assert path in selected["orchestrator"]
        assert path not in selected["product-lint-unit"]
    assert "tests/e2e/test_other_e2e_unit.py" not in selected["orchestrator"]
    # Mixed scope runs both lanes; every selected file still has one owner.
    assert "tests/e2e/test_other_e2e_unit.py" in selected["product-lint-unit"]
    assert not any(path.startswith("tests/tooling/") for path in selected["product-lint-unit"])
    assert not set(selected["orchestrator"]) & set(selected["product-lint-unit"])
    assert set(selected["orchestrator"]) | set(selected["product-lint-unit"]) | set(
        selected["product-security"]) == set(SYNTHETIC_SELECTION_TREE)


@pytest.mark.parametrize(
    ("paths", "expected_scope", "product_runs"),
    [
        pytest.param(
            ["delivery_toolchain/e2e/live_business_journeys.py", *LIVE_JOURNEY_UNIT_FILES],
            "development_tooling",
            False,
            id="tooling-only",
        ),
        pytest.param(
            ["delivery_toolchain/e2e/capture_visual_audit.mjs", VISUAL_AUDIT_CAPTURE_FILE],
            "development_tooling",
            False,
            id="visual-capture-tooling-only",
        ),
        pytest.param(
            ["modules/opsboard/application/governance.py"],
            "product_or_mixed",
            True,
            id="product-only",
        ),
        pytest.param(
            ["delivery_toolchain/e2e/live_business_journeys.py", "modules/opsboard/application/governance.py"],
            "product_or_mixed",
            True,
            id="mixed",
        ),
    ],
)
def test_shard_owned_e2e_suites_run_once_and_block_required_check_in_every_scope(
    ci_workflow: dict[str, Any],
    tmp_path: Path,
    paths: list[str],
    expected_scope: str,
    product_runs: bool,
) -> None:
    jobs = ci_workflow["jobs"]
    assert classify_paths(paths, load_manifest())["scope"] == expected_scope
    selected = receipt_unit_lane_owners(jobs, tmp_path)
    shards = {
        shard: synthetic_collected_files(tmp_path, argv)
        for shard, argv in orchestrator_shard_argvs(jobs).items()
    }
    product_condition = str(jobs["product-lint-unit"].get("if", ""))
    assert (expected_scope != "development_tooling") is product_runs
    assert "needs.change-scope.outputs.scope != 'development_tooling'" in product_condition
    for target in SHARD_OWNED_E2E_FILES:
        owners = [shard for shard, files in shards.items() if target in files]
        assert len(owners) == 1, (target, owners)
        assert target in selected["orchestrator"]
        assert target not in selected["product-lint-unit"]
    assert jobs[ORCHESTRATOR_SHARD_JOB].get("if") == SHARD_IF
    assert jobs[ORCHESTRATOR_CHECK].get("if") == "always()"
    assert ORCHESTRATOR_SHARD_JOB in jobs[ORCHESTRATOR_CHECK]["needs"]
    policy = json.loads((ROOT / ".github/branch-protection/policy.json").read_text())
    assert ORCHESTRATOR_CHECK in policy["required_status_checks"]


def test_security_files_have_one_required_owner_and_no_omission(
    ci_workflow: dict[str, Any], tmp_path: Path,
) -> None:
    """product-security owns tests/security; the unit lane never re-executes it."""
    jobs = ci_workflow["jobs"]
    selected = receipt_unit_lane_owners(jobs, tmp_path)
    assert selected["product-security"] == [SECURITY_UNIT_FILE]
    assert not any(path.startswith("tests/security/") for path in selected["product-lint-unit"])
    assert not any(path.startswith("tests/security/") for path in selected["orchestrator"])
    lanes = list(selected)
    for index, lane in enumerate(lanes):
        for other in lanes[index + 1:]:
            assert not set(selected[lane]) & set(selected[other]), (lane, other)
    union = set().union(*map(set, selected.values()))
    assert union == set(SYNTHETIC_SELECTION_TREE)
    owner = jobs["product-security"]
    assert owner.get("if") == jobs["product-lint-unit"].get("if")
    assert owner.get("continue-on-error", False) is False
    step, = [step for step in owner["steps"] if step.get("name") == "Run security checks"]
    assert step.get("if") is None and step.get("continue-on-error", False) is False
    assert "product-security" in jobs["product"]["needs"]
    policy = json.loads((ROOT / ".github/branch-protection/policy.json").read_text())
    assert "product" in policy["required_status_checks"]


@pytest.mark.parametrize(
    ("damage", "target"),
    [
        ("tooling-omits", RECEIPT_UNIT_FILE),
        ("product-repeats", RECEIPT_UNIT_FILE),
        ("tooling-omits", LIVE_JOURNEY_UNIT_FILES[0]),
        ("product-repeats", LIVE_JOURNEY_UNIT_FILES[0]),
        ("tooling-omits", LIVE_JOURNEY_UNIT_FILES[1]),
        ("product-repeats", LIVE_JOURNEY_UNIT_FILES[1]),
        ("tooling-omits", VISUAL_AUDIT_CAPTURE_FILE),
        ("product-repeats", VISUAL_AUDIT_CAPTURE_FILE),
    ],
)
def test_receipt_unit_selection_rejects_omission_or_duplicate_run(
    ci_workflow: dict[str, Any], tmp_path: Path, damage: str, target: str,
) -> None:
    workflow = deepcopy(ci_workflow)
    jobs = workflow["jobs"]
    if damage == "tooling-omits":
        for entry in jobs[ORCHESTRATOR_SHARD_JOB]["strategy"]["matrix"]["include"]:
            entry["tests"] = " ".join(tok for tok in entry["tests"].split() if tok != target)
        jobs[ORCHESTRATOR_SHARD_JOB]["strategy"]["matrix"]["include"] = [
            entry
            for entry in jobs[ORCHESTRATOR_SHARD_JOB]["strategy"]["matrix"]["include"]
            if entry["tests"].strip()
        ]
    else:
        step, = [step for step in jobs["product-lint-unit"]["steps"] if step.get("name") == "Test product code"]
        step["run"] = step["run"].replace(" --ignore=" + target, "")
    with pytest.raises(AssertionError):
        test_receipt_unit_file_has_one_owner_in_tooling_and_mixed_scope(workflow, tmp_path)


@pytest.mark.parametrize("damage", [
    "unit-repeats", "security-recipe-narrowed", "security-recipe-filtered",
    "security-recipe-duplicated", "security-command-dropped", "security-command-repeated",
    "security-optional",
])
def test_security_selection_rejects_omission_or_duplicate_run(
    ci_workflow: dict[str, Any], tmp_path: Path, damage: str,
) -> None:
    workflow = deepcopy(ci_workflow)
    jobs = workflow["jobs"]
    makefile = (ROOT / "Makefile").read_text(encoding="utf-8")
    assert makefile.count(SECURITY_MAKE_RECIPE_LINE + "\n") == 1
    unit_step, = [step for step in jobs["product-lint-unit"]["steps"] if step.get("name") == "Test product code"]
    security_step, = [step for step in jobs["product-security"]["steps"]
                      if step.get("name") == "Run security checks"]
    if damage == "unit-repeats":
        unit_step["run"] = unit_step["run"].replace(" --ignore=tests/security", "")
    elif damage == "security-recipe-narrowed":
        makefile = makefile.replace(SECURITY_MAKE_RECIPE_LINE, SECURITY_MAKE_RECIPE_LINE + "/test_audit_policy.py")
    elif damage == "security-recipe-filtered":
        makefile = makefile.replace(SECURITY_MAKE_RECIPE_LINE, "\t$(UV) run pytest -m 'not requires_live_env' tests/security")
    elif damage == "security-recipe-duplicated":
        makefile = makefile.replace(SECURITY_MAKE_RECIPE_LINE, SECURITY_MAKE_RECIPE_LINE + "\n" + SECURITY_MAKE_RECIPE_LINE)
    elif damage == "security-command-dropped":
        security_step["run"] = 'echo "make security"'
    elif damage == "security-command-repeated":
        unit_step["run"] += "\nmake security"
    else:
        security_step["continue-on-error"] = True
    if damage.startswith("security-recipe"):
        with pytest.raises(AssertionError):
            receipt_unit_lane_owners(jobs, tmp_path, makefile)
    else:
        with pytest.raises(AssertionError):
            test_security_files_have_one_required_owner_and_no_omission(workflow, tmp_path)


SECRET_SCAN_SCRIPT = "delivery_toolchain/security/secret_scan.py"
SECRET_SCAN_COMMAND = f"python3 {SECRET_SCAN_SCRIPT}"
SECRET_SCAN_STEP = "Scan repository secrets for tooling-only changes"
SUPPLY_CHAIN_TEST = "tests/security/test_supply_chain_security_gate.py"
# The only conditions a scanning job or step may carry, with the scopes in which
# each runs. Any other expression is refused rather than guessed. A reused run
# scanned the same commit itself; `find_queue_run` requires its scan owner's success.
LANE_IF = "needs.change-scope.outputs.scope != 'development_tooling' && needs.change-scope.outputs.reuse_run == ''"
FULL_LANE_IF = f"{LANE_IF} && {NOT_QUICK}"
SCAN_IF = f"needs.change-scope.outputs.scope == 'development_tooling' || {QUICK_IF}"
SCOPE_CONDITIONS = {
    LANE_IF: {"product_or_mixed"},
    FULL_LANE_IF: {"product_or_mixed"},
    SCAN_IF: {"development_tooling"},
    None: {"development_tooling", "product_or_mixed"},
    "always()": {"development_tooling", "product_or_mixed"},
    "needs.change-scope.outputs.scope == 'development_tooling'": {"development_tooling"},
    "needs.change-scope.outputs.scope != 'development_tooling'": {"product_or_mixed"},
}
# `git diff --name-only 9007bdbd10^1 9007bdbd10`: the merge of PR #1965, which
# was classified development_tooling and reached dev without a secret scan.
PR_1965_PATHS = [
    ".orchestrator/adapters/claude_cli.py",
    ".orchestrator/common.py",
    ".orchestrator/provider_permissions.py",
    ".orchestrator/provider_runtime.py",
    ".orchestrator/test_adapter_fallback_policy.py",
    ".orchestrator/test_common.py",
    ".orchestrator/test_provider_permissions.py",
    ".orchestrator/test_worker_settlement_paths.py",
    ".orchestrator/worker_failure_policy.py",
    ".orchestrator/worker_lifecycle.py",
]


def runs_in_scope(condition: str | None, scope: str, level: str = "full") -> bool:
    if condition is not None:
        condition = re.sub(r"^\$\{\{\s*(.*?)\s*\}\}$", r"\1", condition.strip())
    assert condition in SCOPE_CONDITIONS, f"unreviewed condition on a secret scan owner: {condition!r}"
    if level == "quick" and condition in (FULL_LANE_IF, SCAN_IF):
        return condition == SCAN_IF
    return scope in SCOPE_CONDITIONS[condition]


def secret_scan_owners(jobs: dict[str, Any], scope: str, level: str = "full") -> list[str]:
    """Name the job of every secret scan execution CI performs for one change scope and level."""
    # `make security` runs all of tests/security, whose gate runs the scanner once.
    security_lane_pytest_argv(jobs, (ROOT / "Makefile").read_text(encoding="utf-8"))
    gate = (ROOT / SUPPLY_CHAIN_TEST).read_text(encoding="utf-8")
    assert gate.count(f'[str(ROOT / "{SECRET_SCAN_SCRIPT}")]') == 1

    owners = []
    for job_name, job in jobs.items():
        for step in job.get("steps", []):
            script = step.get("run", "")
            if "secret_scan" not in script and ["make", "security"] not in parse_executable_commands_from_script(script):
                continue
            # A whole-script match leaves no room for `|| true`, echo or a second run.
            assert script.strip() in (SECRET_SCAN_COMMAND, "make security"), f"{job_name}: {script!r}"
            assert set(step) <= {"name", "if", "run"}, f"{job_name}: scan step overrides execution: {step}"
            assert job.get("continue-on-error", False) is False, f"{job_name}: scan failure is ignored"
            if runs_in_scope(job.get("if"), scope, level) and runs_in_scope(step.get("if"), scope, level):
                owners.append(job_name)
    return owners


def assert_secret_scan_runs_once_in_every_scope(jobs: dict[str, Any]) -> None:
    assert secret_scan_owners(jobs, "development_tooling") == ["product"]
    assert secret_scan_owners(jobs, "product_or_mixed") == ["product-security"]
    # A quick run leaves out `make security`, so the required job scans for it.
    for scope in ("development_tooling", "product_or_mixed"):
        assert secret_scan_owners(jobs, scope, "quick") == ["product"]


@pytest.mark.parametrize(("paths", "scope", "owner"), [
    pytest.param(PR_1965_PATHS, "development_tooling", "product", id="pr-1965"),
    pytest.param([".orchestrator/test_common.py"], "development_tooling", "product", id="single-tooling-file"),
    pytest.param([*PR_1965_PATHS, "modules/adlift/domain/incrementality.py"],
                 "product_or_mixed", "product-security", id="mixed"),
    pytest.param(["modules/adlift/domain/incrementality.py"], "product_or_mixed", "product-security", id="product"),
])
def test_secret_scan_runs_once_for_every_change_scope(
    ci_workflow: dict[str, Any], paths: list[str], scope: str, owner: str,
) -> None:
    """Classify real paths with the production manifest, then follow the scope to its one scan."""
    jobs = ci_workflow["jobs"]
    assert classify_paths(paths, load_manifest())["scope"] == scope
    assert secret_scan_owners(jobs, scope) == [owner]
    # Both owners block the merge: product is required and always reports.
    assert owner == "product" or owner in jobs["product"]["needs"]
    assert jobs["product"]["if"] == "always()"
    policy = json.loads((ROOT / ".github/branch-protection/policy.json").read_text())
    assert "product" in policy["required_status_checks"]


def _tooling_scan_step(jobs: dict[str, Any]) -> dict[str, Any]:
    step, = [step for step in jobs["product"]["steps"] if step.get("name") == SECRET_SCAN_STEP]
    return step


@pytest.mark.parametrize(("label", "mutate"), [
    ("step removed", lambda jobs: jobs["product"]["steps"].remove(_tooling_scan_step(jobs))),
    ("echo instead of scan", lambda jobs: _tooling_scan_step(jobs).update(run=f"echo {SECRET_SCAN_COMMAND}")),
    ("condition inverted", lambda jobs: _tooling_scan_step(jobs).update(
        {"if": "needs.change-scope.outputs.scope != 'development_tooling'"})),
    ("condition misspelled", lambda jobs: _tooling_scan_step(jobs).update(
        {"if": "needs.change-scope.outputs.scope == 'tooling'"})),
    ("condition dropped, mixed scans twice", lambda jobs: _tooling_scan_step(jobs).pop("if")),
    ("step repeated", lambda jobs: jobs["product"]["steps"].append(deepcopy(_tooling_scan_step(jobs)))),
    ("second owner", lambda jobs: jobs[ORCHESTRATOR_SHARD_JOB]["steps"].append({"run": SECRET_SCAN_COMMAND})),
    ("check job owner", lambda jobs: jobs[ORCHESTRATOR_CHECK]["steps"].append({"run": SECRET_SCAN_COMMAND})),
    ("owner skipped for tooling", lambda jobs: jobs["product"].update(
        {"if": "needs.change-scope.outputs.scope != 'development_tooling'"})),
    ("product selection dropped", lambda jobs: jobs["product-security"]["steps"].pop()),
    ("failure swallowed by shell", lambda jobs: _tooling_scan_step(jobs).update(run=f"{SECRET_SCAN_COMMAND} || true")),
    ("failure ignored by step", lambda jobs: _tooling_scan_step(jobs).update({"continue-on-error": True})),
    ("failure ignored by job", lambda jobs: jobs["product"].update({"continue-on-error": True})),
])
def test_secret_scan_ownership_rejects_omission_duplicate_or_ignored_failure(
    ci_workflow: dict[str, Any], label: str, mutate: Any,
) -> None:
    jobs = deepcopy(ci_workflow["jobs"])
    assert_secret_scan_runs_once_in_every_scope(jobs)
    mutate(jobs)
    with pytest.raises(AssertionError):
        assert_secret_scan_runs_once_in_every_scope(jobs)


def test_tooling_secret_scan_step_propagates_the_scanner_result(ci_workflow: dict[str, Any], tmp_path: Path) -> None:
    """Run the step's own script, as the runner does, against a synthetic repository."""
    scanner = tmp_path / SECRET_SCAN_SCRIPT
    scanner.parent.mkdir(parents=True)
    shutil.copy(ROOT / SECRET_SCAN_SCRIPT, scanner)
    source = tmp_path / ".orchestrator" / "test_common.py"
    source.parent.mkdir()
    script = _tooling_scan_step(ci_workflow["jobs"])["run"]

    def run_step() -> subprocess.CompletedProcess[str]:
        return subprocess.run(["bash", "-e", "-c", script], cwd=tmp_path, capture_output=True, text=True, check=False)

    source.write_text("KEY = None\n", encoding="utf-8")
    clean = run_step()
    assert clean.returncode == 0, clean.stdout + clean.stderr

    # Assembled here so this file never holds a literal the real scan reports.
    source.write_text(f"KEY = '{'AKIA' + 'A' * 16}'\n", encoding="utf-8")
    leaked = run_step()
    assert leaked.returncode == 1, leaked.stdout + leaked.stderr
    assert ".orchestrator/test_common.py:1: Found AWS Access Key ID" in leaked.stdout


def test_ci_workflow_pytest_addopts_are_reporting_only(ci_workflow: dict[str, Any]) -> None:
    assert pytest_addopts_reporting_errors(ci_workflow) == []


def test_heatzone_latency_keeps_one_required_isolated_owner(ci_workflow: dict[str, Any]) -> None:
    node = "tests/integration/test_heatzone_flow.py::test_heatzone_api_scores_batch_and_returns_map_results_within_fixture_target"
    command = (f'uv run pytest -m performance {node} '
               '--junitxml="performance-reports/heatzone_fixture_attempt_${attempt}.xml"')
    jobs = ci_workflow["jobs"]
    assert count_exact_command_occurrences(jobs, command) == {"performance-gate": 1}
    assert count_exact_command_occurrences(jobs, "uv run pytest -m performance tests/performance") == {"performance-gate": 1}
    gate = jobs["performance-gate"]
    assert gate["needs"] == ["freeze-policy", "change-scope"]
    assert "needs.change-scope.outputs.scope != 'development_tooling'" in gate["if"]
    assert gate.get("continue-on-error", False) is False
    step, = [step for step in gate["steps"] if node in step.get("run", "")]
    assert step.get("if") is None and step.get("continue-on-error", False) is False
    assert "for attempt in 1 2 3; do" in step["run"]
    assert command + " || status=$?" in step["run"]
    assert 'exit "${status}"' in step["run"]
    artifact, = [step for step in gate["steps"] if step.get("uses", "").startswith("actions/upload-artifact@")]
    assert artifact["if"] == "always()" and artifact["with"]["path"] == "performance-reports/"
    assert "performance-gate" in jobs["automatic-dev-release"]["needs"]
    tree = ast.parse((ROOT / node.split("::")[0]).read_text())
    function, = [item for item in tree.body if isinstance(item, ast.FunctionDef) and item.name == node.split("::")[1]]
    assert [ast.unparse(item) for item in function.decorator_list] == ["pytest.mark.performance"]


@pytest.mark.parametrize("damage", ["missing-selector", "duplicate-owner", "optional-step"])
def test_heatzone_latency_owner_rejects_omitted_duplicated_or_optional_gate(
    ci_workflow: dict[str, Any], damage: str,
) -> None:
    workflow = deepcopy(ci_workflow)
    step = next(step for step in workflow["jobs"]["performance-gate"]["steps"]
                if "heatzone_fixture_attempt_" in step.get("run", ""))
    if damage == "missing-selector":
        step["run"] = "echo omitted"
    elif damage == "duplicate-owner":
        workflow["jobs"]["product-lint-unit"]["steps"].append(deepcopy(step))
    else:
        step["continue-on-error"] = True
    with pytest.raises(AssertionError):
        test_heatzone_latency_keeps_one_required_isolated_owner(workflow)


def test_ci_workflow_retains_main_database_report_after_failure(ci_workflow: dict[str, Any], tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    steps = ci_workflow["jobs"]["product-db"]["steps"]
    database = next(step for step in steps if step.get("name") == "Test database contracts, migrations and schema gates")
    assert database["env"]["PYTEST_ADDOPTS"] == "--junitxml=.odp_data/ci/database-contracts.xml"
    assert database.get("if") is None and database.get("continue-on-error", False) is False
    artifact = next(step for step in steps if step.get("uses", "").startswith("actions/upload-artifact@"))
    assert artifact.get("if") == "always()"
    assert artifact["with"]["if-no-files-found"] == "error"
    assert ".odp_data/ci/database-contracts.xml" in artifact["with"]["path"].splitlines()
    verification = next(step for step in steps if step.get("name") == "Test model admission and delete propagation against PostgreSQL")
    code = verification["run"].split("uv run python - <<'PY'\n", 1)[1].rsplit("\nPY", 1)[0]
    reports = [
        ".odp_data/ci/database-contracts.xml",
        ".odp_data/ci/current-model-admission.xml",
        ".odp_data/ci/delete-propagation.xml",
    ]
    monkeypatch.chdir(tmp_path)
    passed = "<testsuite><testcase /></testsuite>"
    for report in reports:
        target = Path(report)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(passed)
    # Exercise the existing common guard with synthetic reporting controls.
    # This validates the CI gate, not execution of any SQL business scenario.
    exec(compile(code, "ci-native-sql-evidence", "exec"), {})
    for report in reports:
        for outcome in ("skipped", "failure", "error"):
            Path(report).write_text(f"<testsuite><testcase><{outcome} /></testcase></testsuite>")
            with pytest.raises(SystemExit, match=outcome):
                exec(compile(code, "ci-native-sql-evidence", "exec"), {})
        Path(report).write_text("<testsuite />")
        with pytest.raises(SystemExit, match="did not execute"):
            exec(compile(code, "ci-native-sql-evidence", "exec"), {})
        Path(report).write_text(passed)


def test_required_ci_keeps_native_sql_diagnostics_opt_in(ci_workflow: dict[str, Any]) -> None:
    key = "ODP_NATIVE_SQL_PROFILE"
    assert key not in ci_workflow.get("env", {})
    for job in ci_workflow["jobs"].values():
        assert key not in job.get("env", {})
        for step in job.get("steps", []):
            assert key not in step.get("env", {})
    artifact = next(step for step in ci_workflow["jobs"]["product-db"]["steps"]
                    if step.get("uses", "").startswith("actions/upload-artifact@"))
    assert artifact["if"] == "always()"
    assert ".odp_data/ci/native-intake-command-profile.jsonl" in artifact["with"]["path"].splitlines()


@pytest.mark.parametrize("level", ["workflow", "job", "step"])
@pytest.mark.parametrize("options", [
    "-k native_intake", "--deselect=tests/integration/test_native_intake_command_closure_postgresql.py",
    "--maxfail=1", "-p no:some_plugin", "${{ inputs.pytest_options }}", "@pytest-options.txt",
    "--junitxml=.odp_data/ci/database-contracts.xml -k narrowed", None, ["--junitxml=report.xml"],
])
def test_ci_pytest_addopts_reject_selection_plugins_and_dynamic_values(level: str, options: Any) -> None:
    step: dict[str, Any] = {"run": "uv run pytest tests/integration"}
    job: dict[str, Any] = {"steps": [step]}
    workflow = {"jobs": {"product-db": job}}
    scope = {"workflow": workflow, "job": job, "step": step}[level]
    scope["env"] = {"PYTEST_ADDOPTS": options}
    assert len(pytest_addopts_reporting_errors(workflow)) == 1


@pytest.mark.parametrize("options", ["", "--junitxml=.odp_data/ci/database-contracts.xml"])
def test_ci_pytest_addopts_accept_empty_or_literal_reporting(options: str) -> None:
    workflow = {"env": {"PYTEST_ADDOPTS": options}, "jobs": {"product-db": {
        "env": {"PYTEST_ADDOPTS": options}, "steps": [{"env": {"PYTEST_ADDOPTS": options}}],
    }}}
    assert pytest_addopts_reporting_errors(workflow) == []


# ---------------------------------------------------------------------------
# Command parser and exact argv coverage regression tests
# ---------------------------------------------------------------------------


def test_parse_executable_commands_handles_continuation() -> None:
    script = (
        'uv run pytest -m "requires_live_env and not requires_postgis" \\\n'
        '  tests/contract tests/ops tests/integration\n'
    )
    cmds = parse_executable_commands_from_script(script)
    assert len(cmds) == 1
    assert cmds[0] == [
        "uv",
        "run",
        "pytest",
        "-m",
        "requires_live_env and not requires_postgis",
        "tests/contract",
        "tests/ops",
        "tests/integration",
    ]


def test_parse_executable_commands_handles_chaining_and_comments() -> None:
    script = (
        "# Setup step\n"
        "uv sync && npm ci\n"
        "make bootstrap; make security\n"
    )
    cmds = parse_executable_commands_from_script(script)
    assert len(cmds) == 4
    assert cmds[0] == ["uv", "sync"]
    assert cmds[1] == ["npm", "ci"]
    assert cmds[2] == ["make", "bootstrap"]
    assert cmds[3] == ["make", "security"]


def test_command_exact_matching_rejects_narrowed_selector() -> None:
    expected = 'uv run pytest -m "requires_live_env" tests/contract tests/ops tests/integration -x --tb=short -vv -n3 --dist=loadfile --max-worker-restart=0'
    # Mutated with an additional ignore flag
    mutated_script = (
        'uv run pytest -m "requires_live_env" \\\n'
        '  tests/contract tests/ops tests/integration -x --tb=short -vv -n3 --dist=loadfile --max-worker-restart=0 --ignore=tests/contract'
    )
    mock_jobs = {
        "product-db": {"steps": [{"run": mutated_script}]},
    }
    occurrences = count_exact_command_occurrences(mock_jobs, expected)
    assert occurrences == {}, "Narrowed command selector must not match original required command"


def test_command_exact_matching_rejects_substring_echo() -> None:
    expected = "make security"
    mock_jobs = {
        "product-security": {"steps": [{"run": 'echo "make security"'}]},
    }
    occurrences = count_exact_command_occurrences(mock_jobs, expected)
    assert occurrences == {}, "echo 'make security' must not match executable make security"


def test_command_exact_matching_rejects_same_step_duplication() -> None:
    expected = "make security"
    mock_jobs = {
        "product-security": {
            "steps": [
                {
                    "run": "make security\nmake security\n",
                }
            ]
        }
    }
    occurrences = count_exact_command_occurrences(mock_jobs, expected)
    assert occurrences == {"product-security": 2}
    assert sum(occurrences.values()) == 2, "Duplication in single step must yield count 2"


def test_command_exact_matching_rejects_cross_lane_duplication() -> None:
    expected = "make security"
    mock_jobs = {
        "product-security": {"steps": [{"run": "make security"}]},
        "product-lint-unit": {"steps": [{"run": "make security"}]},
    }
    occurrences = count_exact_command_occurrences(mock_jobs, expected)
    assert occurrences == {"product-security": 1, "product-lint-unit": 1}
    assert len(occurrences) == 2, "Cross-lane occurrence must be detected as multiple owning lanes"


def test_command_exact_matching_rejects_missing_command() -> None:
    expected = "make api-contract"
    mock_jobs = {
        "product-api-contract": {"steps": [{"run": "uv sync\nmake bootstrap\n"}]},
    }
    occurrences = count_exact_command_occurrences(mock_jobs, expected)
    assert occurrences == {}, "Missing command must yield empty occurrences"



def test_ci_workflow_required_runner_prerequisites(ci_workflow: dict[str, Any]) -> None:
    """Assert required runner dependencies and environment across all parallel lanes."""
    jobs = ci_workflow["jobs"]

    # 1. product-lint-unit: PostgreSQL 16 service, INTAKE_TEST_DATABASE_URL, Node 20, npm ci, fetch-depth 0
    unit_job = jobs["product-lint-unit"]
    assert "postgres" in unit_job.get("services", {}), "product-lint-unit must have postgres service container"
    assert unit_job["services"]["postgres"].get("image") == "postgis/postgis:16-3.5"
    assert "INTAKE_TEST_DATABASE_URL" in unit_job.get("env", {}), "product-lint-unit must define INTAKE_TEST_DATABASE_URL"

    unit_steps = unit_job.get("steps", [])
    unit_checkout = next((s for s in unit_steps if "actions/checkout" in str(s.get("uses", ""))), None)
    assert unit_checkout is not None, "product-lint-unit must check out repository"
    assert unit_checkout.get("with", {}).get("fetch-depth") == 0, "product-lint-unit requires fetch-depth 0 for git ancestry tests"
    unit_node_step = next((s for s in unit_steps if "actions/setup-node" in str(s.get("uses", ""))), None)
    assert unit_node_step is not None, "product-lint-unit must set up Node"
    assert str(unit_node_step.get("with", {}).get("node-version")) == "20"
    unit_install_step = next((s for s in unit_steps if "npm ci" in str(s.get("run", ""))), None)
    assert unit_install_step is not None, "product-lint-unit must install npm dependencies via npm ci"

    # 2. product-db: PostgreSQL 16 service, INTAKE_TEST_DATABASE_URL, fetch-depth 0
    db_job = jobs["product-db"]
    assert "postgres" in db_job.get("services", {}), "product-db must have postgres service container"
    assert db_job["services"]["postgres"].get("image") == "postgis/postgis:16-3.5"
    assert "INTAKE_TEST_DATABASE_URL" in db_job.get("env", {}), "product-db must define INTAKE_TEST_DATABASE_URL"
    db_checkout = next((s for s in db_job.get("steps", []) if "actions/checkout" in str(s.get("uses", ""))), None)
    assert db_checkout is not None, "product-db must check out repository"
    assert db_checkout.get("with", {}).get("fetch-depth") == 0, "product-db requires fetch-depth 0"

    # 3. product-api-contract: fetch-depth 0 and ODP_API_BASE_REF
    api_job = jobs["product-api-contract"]
    api_checkout = next((s for s in api_job.get("steps", []) if "actions/checkout" in str(s.get("uses", ""))), None)
    assert api_checkout is not None
    assert api_checkout.get("with", {}).get("fetch-depth") == 0
    api_step = next((s for s in api_job.get("steps", []) if "make api-contract" in str(s.get("run", ""))), None)
    assert api_step is not None
    assert "ODP_API_BASE_REF" in api_step.get("env", {})

    # 4. product-security: Node 20, npm ci
    sec_job = jobs["product-security"]
    sec_steps = sec_job.get("steps", [])
    sec_node_step = next((s for s in sec_steps if "actions/setup-node" in str(s.get("uses", ""))), None)
    assert sec_node_step is not None, "product-security must set up Node"
    assert str(sec_node_step.get("with", {}).get("node-version")) == "20"
    sec_install_step = next((s for s in sec_steps if "npm ci" in str(s.get("run", ""))), None)
    assert sec_install_step is not None, "product-security must run npm ci"

    # 5. product-node: Node 20
    node_job = jobs["product-node"]
    node_steps = node_job.get("steps", [])
    node_step = next((s for s in node_steps if "actions/setup-node" in str(s.get("uses", ""))), None)
    assert node_step is not None, "product-node must set up Node"
    assert str(node_step.get("with", {}).get("node-version")) == "20"


# ---------------------------------------------------------------------------
# verify_ci_product_jobs.py unit and behavioral tests
# ---------------------------------------------------------------------------


def make_sample_needs(
    scope: str = "product_or_mixed",
    change_scope_result: str = "success",
    lane_overrides: dict[str, Any] | None = None,
) -> dict[str, Any]:
    lane_overrides = lane_overrides or {}
    default_lane_result = "skipped" if scope == "development_tooling" else "success"

    needs: dict[str, Any] = {
        "change-scope": {
            "result": change_scope_result,
            "outputs": {"scope": scope},
        }
    }
    for lane in REQUIRED_PRODUCT_LANES:
        if lane in lane_overrides:
            needs[lane] = lane_overrides[lane]
        else:
            needs[lane] = {"result": default_lane_result, "outputs": {}}
    return needs


def test_parse_needs_valid_and_invalid() -> None:
    data = parse_needs('{"change-scope": {"result": "success"}}')
    assert data == {"change-scope": {"result": "success"}}

    with pytest.raises(ValueError, match="Needs payload is empty"):
        parse_needs("")

    with pytest.raises(ValueError, match="Failed to parse needs payload as JSON"):
        parse_needs("{invalid json")

    with pytest.raises(ValueError, match="Needs payload must be a JSON object"):
        parse_needs("[1, 2, 3]")

    with pytest.raises(ValueError, match="Needs payload must be a JSON object"):
        parse_needs('"string payload"')


def test_verify_product_lanes_success_product_scope() -> None:
    needs = make_sample_needs(scope="product_or_mixed")
    ok, errors = verify_product_lanes(needs)
    assert ok is True
    assert errors == []


def test_verify_product_lanes_success_tooling_scope() -> None:
    needs = make_sample_needs(scope="development_tooling")
    ok, errors = verify_product_lanes(needs)
    assert ok is True
    assert errors == []


def test_verify_product_lanes_tooling_scope_with_success_results() -> None:
    needs = make_sample_needs(
        scope="development_tooling",
        lane_overrides={lane: {"result": "success", "outputs": {}} for lane in REQUIRED_PRODUCT_LANES},
    )
    ok, errors = verify_product_lanes(needs)
    assert ok is True
    assert errors == []


def test_verify_product_lanes_fails_when_change_scope_fails() -> None:
    needs = make_sample_needs(change_scope_result="failure")
    ok, errors = verify_product_lanes(needs)
    assert ok is False
    assert any("did not succeed" in e for e in errors)


def test_verify_product_lanes_fails_when_change_scope_missing() -> None:
    needs = make_sample_needs()
    del needs["change-scope"]
    ok, errors = verify_product_lanes(needs)
    assert ok is False
    assert any("missing from CI needs context" in e for e in errors)


def test_verify_product_lanes_fails_when_change_scope_outputs_invalid() -> None:
    needs = make_sample_needs()
    needs["change-scope"]["outputs"] = None
    ok, errors = verify_product_lanes(needs)
    assert ok is False
    assert any("outputs" in e for e in errors)


def test_verify_product_lanes_fails_when_lane_fails() -> None:
    needs = make_sample_needs(
        scope="product_or_mixed",
        lane_overrides={"product-db": {"result": "failure", "outputs": {}}},
    )
    ok, errors = verify_product_lanes(needs)
    assert ok is False
    assert any("product-db' failed" in e for e in errors)


def test_verify_product_lanes_fails_when_lane_cancelled() -> None:
    needs = make_sample_needs(
        scope="product_or_mixed",
        lane_overrides={"product-security": {"result": "cancelled", "outputs": {}}},
    )
    ok, errors = verify_product_lanes(needs)
    assert ok is False
    assert any("product-security' was cancelled" in e for e in errors)


def test_verify_product_lanes_fails_when_lane_unexpectedly_skipped() -> None:
    needs = make_sample_needs(
        scope="product_or_mixed",
        lane_overrides={"product-lint-unit": {"result": "skipped", "outputs": {}}},
    )
    ok, errors = verify_product_lanes(needs)
    assert ok is False
    assert any("unexpectedly skipped" in e for e in errors)


@pytest.mark.parametrize("scope", ["product_or_mixed", "development_tooling"])
def test_verify_product_lanes_fails_when_lane_missing(scope: str) -> None:
    """Missing lanes must fail closed in BOTH product and tooling scopes."""
    needs = make_sample_needs(scope=scope)
    del needs["product-node"]
    ok, errors = verify_product_lanes(needs)
    assert ok is False
    assert any("product-node' is missing" in e for e in errors)


@pytest.mark.parametrize("scope", ["product_or_mixed", "development_tooling"])
def test_verify_product_lanes_fails_when_all_lanes_missing(scope: str) -> None:
    """If all 5 lanes are absent from needs context, must fail closed in both scopes."""
    needs = {"change-scope": {"result": "success", "outputs": {"scope": scope}}}
    ok, errors = verify_product_lanes(needs)
    assert ok is False
    assert len(errors) == len(REQUIRED_PRODUCT_LANES)
    for lane in REQUIRED_PRODUCT_LANES:
        assert any(lane in e and "is missing" in e for e in errors)


@pytest.mark.parametrize("scope", ["product_or_mixed", "development_tooling"])
def test_verify_product_lanes_fails_on_malformed_lane_object(scope: str) -> None:
    """Malformed lane data (not dict) must fail closed in both scopes."""
    needs = make_sample_needs(
        scope=scope,
        lane_overrides={"product-api-contract": "not a dict"},
    )
    ok, errors = verify_product_lanes(needs)
    assert ok is False
    assert any("product-api-contract' data is invalid" in e for e in errors)


@pytest.mark.parametrize("scope", ["product_or_mixed", "development_tooling"])
def test_verify_product_lanes_fails_on_missing_result_key(scope: str) -> None:
    """Lane object missing 'result' key must fail closed in both scopes."""
    needs = make_sample_needs(
        scope=scope,
        lane_overrides={"product-security": {"outputs": {}}},
    )
    ok, errors = verify_product_lanes(needs)
    assert ok is False
    assert any("product-security' is missing 'result' key" in e for e in errors)


@pytest.mark.parametrize("scope", ["product_or_mixed", "development_tooling"])
@pytest.mark.parametrize("bad_result", ["unknown", "in_progress", "neutral", 123, ""])
def test_verify_product_lanes_fails_on_unknown_or_invalid_result(scope: str, bad_result: Any) -> None:
    """Lane with unknown/invalid result must fail closed in both scopes."""
    needs = make_sample_needs(
        scope=scope,
        lane_overrides={"product-lint-unit": {"result": bad_result, "outputs": {}}},
    )
    ok, errors = verify_product_lanes(needs)
    assert ok is False
    assert any("product-lint-unit" in e and ("unknown" in e or "non-string" in e) for e in errors)


def test_verify_product_lanes_tooling_scope_fails_on_lane_failure() -> None:
    needs = make_sample_needs(
        scope="development_tooling",
        lane_overrides={"product-lint-unit": {"result": "failure", "outputs": {}}},
    )
    ok, errors = verify_product_lanes(needs)
    assert ok is False
    assert any("reported 'failure' during development_tooling" in e for e in errors)


def test_verify_product_lanes_tooling_scope_fails_on_lane_cancelled() -> None:
    needs = make_sample_needs(
        scope="development_tooling",
        lane_overrides={"product-lint-unit": {"result": "cancelled", "outputs": {}}},
    )
    ok, errors = verify_product_lanes(needs)
    assert ok is False
    assert any("reported 'cancelled' during development_tooling" in e for e in errors)


def test_verify_cli_invocation_with_needs_arg() -> None:
    needs = make_sample_needs(scope="product_or_mixed")
    res = subprocess.run(
        [sys.executable, str(VERIFY_SCRIPT_PATH), "--needs", json.dumps(needs)],
        capture_output=True,
        text=True,
        check=False,
    )
    assert res.returncode == 0
    assert "All 5 product lanes succeeded" in res.stdout


def test_verify_cli_invocation_with_needs_file(tmp_path: Path) -> None:
    needs = make_sample_needs(
        scope="product_or_mixed",
        lane_overrides={"product-api-contract": {"result": "failure", "outputs": {}}},
    )
    file_path = tmp_path / "needs.json"
    file_path.write_text(json.dumps(needs), encoding="utf-8")

    res = subprocess.run(
        [sys.executable, str(VERIFY_SCRIPT_PATH), "--needs-file", str(file_path)],
        capture_output=True,
        text=True,
        check=False,
    )
    assert res.returncode == 1
    assert "product-api-contract' failed" in res.stderr


def test_verify_cli_invocation_via_env() -> None:
    needs = make_sample_needs(scope="development_tooling")
    env = dict(os.environ)
    env["NEEDS_JSON"] = json.dumps(needs)
    res = subprocess.run(
        [sys.executable, str(VERIFY_SCRIPT_PATH)],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert res.returncode == 0
    assert "Development tooling change scope verified" in res.stdout


def test_verify_cli_invocation_via_stdin() -> None:
    needs = make_sample_needs(scope="development_tooling")
    res = subprocess.run(
        [sys.executable, str(VERIFY_SCRIPT_PATH)],
        input=json.dumps(needs),
        capture_output=True,
        text=True,
        check=False,
    )
    assert res.returncode == 0
    assert "Development tooling change scope verified" in res.stdout


def test_verify_change_review_scope_for_task_files() -> None:
    manifest = load_manifest(ROOT / "config" / "change-review-scopes.json")
    touched_paths = [
        ".github/workflows/ci.yml",
        "delivery_toolchain/governance/verify_ci_product_jobs.py",
        "tests/tooling/test_ci_product_parallel.py",
        "docs/evidence/execution-control/ODP-CI-PRODUCT-PARALLEL-JOBS-001/README.md",
    ]
    result = classify_paths(touched_paths, manifest)
    assert result["scope"] == "development_tooling"
    assert result["non_tooling_paths"] == []


def test_verify_change_review_scope_for_contract_test_deliverable() -> None:
    manifest = load_manifest(ROOT / "config" / "change-review-scopes.json")
    touched_paths = [
        ".github/workflows/ci.yml",
        "delivery_toolchain/governance/verify_ci_product_jobs.py",
        "tests/tooling/test_ci_product_parallel.py",
        "docs/evidence/execution-control/ODP-CI-PRODUCT-PARALLEL-JOBS-001/README.md",
        "tests/contract/test_merge_queue_batch_policy.py",
    ]
    result = classify_paths(touched_paths, manifest)
    assert result["scope"] == "product_or_mixed"
    assert result["non_tooling_paths"] == ["tests/contract/test_merge_queue_batch_policy.py"]


def test_quarterly_password_browser_is_a_required_isolated_supplement() -> None:
    workflow = yaml.safe_load(CI_WORKFLOW_PATH.read_text())
    assert E2E_SUPPLEMENTAL_LANE in workflow["jobs"][E2E_CHECK]["needs"]
    steps = workflow["jobs"][E2E_SUPPLEMENTAL_LANE]["steps"]
    by_name = {step.get("name"): step for step in steps}
    name = "Verify area planning drafts with password session and PostgreSQL"
    quarter = by_name[name]
    personal = by_name["Verify personal listing search with canonical API and PostgreSQL"]
    assert quarter.get("continue-on-error", False) is False
    assert quarter.get("if") is None
    assert quarter["timeout-minutes"] == personal["timeout-minutes"] == 10
    assert quarter["env"]["ODP_SCORE_BROWSER_MODE"] == "isolated-synthetic"
    assert quarter["env"]["ODP_SCORE_BROWSER_DATABASE_URL"].endswith("/odp_score_browser_quarterly_ci")
    assert quarter["env"]["ODP_SCORE_BROWSER_DATABASE_URL"] != personal["env"]["ODP_SCORE_BROWSER_DATABASE_URL"]
    assert "CREATE DATABASE odp_score_browser_quarterly_ci" in quarter["run"]
    assert "--config tests/visual/operator-area-planning-draft.config.ts" in quarter["run"]
    assert "--reporter=list,json,html" in quarter["run"]
    order = [step.get("name") for step in steps]
    assert order.index("Build personal listing search supplemental fixture") < order.index(name)
    assert order.index("Verify personal listing search with canonical API and PostgreSQL") < order.index(name)
    diagnostics = by_name["Preserve supplemental area planning3 diagnostics"]
    assert diagnostics["if"] == "always()"
    assert diagnostics["with"]["retention-days"] == 90
    assert diagnostics["with"]["path"] == "${{ runner.temp }}/product-e2e-supplemental/area-planning3/"


# --- product E2E lanes behind the one required check ---------------------------

E2E_CHECK = "product-e2e-gate"
E2E_ACCEPTANCE_LANE = "product-e2e-acceptance"
E2E_SUPPLEMENTAL_LANE = "product-e2e-supplemental"
E2E_LANES = (E2E_ACCEPTANCE_LANE, E2E_SUPPLEMENTAL_LANE)
E2E_VERDICT_STEP = "Verify every product E2E lane succeeded"
E2E_LANE_IF = "${{ " + FULL_LANE_IF + " }}"
# Never skipped in a quick run: GitHub counts a skipped required check as passed.
E2E_CHECK_IF = f"${{{{ always() && (needs.change-scope.outputs.scope != 'development_tooling' || {QUICK_IF}) }}}}"
E2E_BOOTSTRAP_STEP = "Install product E2E dependencies"
WEB_BUILD_COMMAND = "npm run build --workspace=@oday-plus/web"
E2E_FIXTURE_BUILD = "Build personal listing search supplemental fixture"
E2E_PRODUCTION_BUILD = "Build production Web for the native portion of the product packet"
# Every step the former single serial job ran after its bootstrap, by owning
# lane, in order. Moving a check means moving it here; none may be dropped.
E2E_LANE_STEPS = {
    E2E_SUPPLEMENTAL_LANE: [
        "Verify Store Ops Package 10 geometry and accessibility",
        "Preserve supplemental geometry45 Playwright diagnostics",
        "Verify Governance long-record geometry at 390 and 1024",
        "Preserve supplemental Governance visual2 Playwright diagnostics",
        E2E_FIXTURE_BUILD,
        "Verify personal listing search with canonical API and PostgreSQL",
        "Preserve supplemental personal listing search3 diagnostics",
        "Verify area planning drafts with password session and PostgreSQL",
        "Preserve supplemental area planning3 diagnostics",
    ],
    E2E_ACCEPTANCE_LANE: [
        E2E_PRODUCTION_BUILD,
        "Run product E2E dev merge gate",
        "Collect current-source product E2E evidence",
        "Preserve product E2E execution evidence",
        "Preserve product E2E startup diagnostics",
    ],
}
# What each check executes, so a renamed or emptied step cannot stand in for it.
E2E_CHECK_COMMANDS = {
    "--config tests/visual/operator-store-ops-parity.config.ts": E2E_SUPPLEMENTAL_LANE,
    "--config tests/visual/operator-governance-long-records.config.ts": E2E_SUPPLEMENTAL_LANE,
    "--config tests/visual/operator-personal-listing-search.config.ts": E2E_SUPPLEMENTAL_LANE,
    "--config tests/visual/operator-area-planning-draft.config.ts": E2E_SUPPLEMENTAL_LANE,
    "make product-e2e-gate": E2E_ACCEPTANCE_LANE,
    "delivery_toolchain/e2e/collect_ci_product_e2e_evidence.py": E2E_ACCEPTANCE_LANE,
}
E2E_ARTIFACT_PATHS = {
    "product-e2e-supplemental-geometry45": "${{ runner.temp }}/product-e2e-supplemental/geometry45/",
    "product-e2e-supplemental-governance-visual2": "${{ runner.temp }}/product-e2e-supplemental/governance-visual2/",
    "product-e2e-supplemental-personal-search3": "${{ runner.temp }}/product-e2e-supplemental/personal-search3/",
    "product-e2e-supplemental-area-planning3": "${{ runner.temp }}/product-e2e-supplemental/area-planning3/",
    "product-e2e-evidence": "${{ runner.temp }}/product-e2e-evidence/",
    "product-e2e-startup": (
        ".odp_data/e2e-diagnostics/source-identity.json\n"
        ".odp_data/e2e-diagnostics/compose-ps.txt\n"
        ".odp_data/e2e-diagnostics/compose-tail.log\n"
    ),
}


def assert_e2e_check_reports_every_lane(jobs: dict[str, Any]) -> None:
    check = jobs[E2E_CHECK]
    # Without always() a failed lane would leave the check skipped, and a
    # skipped required check counts as passing.
    assert check.get("if") == E2E_CHECK_IF
    assert check.get("needs") == ["freeze-policy", "change-scope", *E2E_LANES]
    assert check.get("continue-on-error", False) is False
    assert check.get("strategy") == GATE_STRATEGY and "name" not in check, (
        "the required check must be one job, under its own name except in a quick run")
    verdict = check["steps"][-1]
    assert set(verdict) == {"name", "env", "run"}, "the verdict may not be skipped or softened"
    assert verdict["name"] == E2E_VERDICT_STEP
    assert sorted(verdict["env"].values()) == sorted(
        [*(f"${{{{ needs.{lane}.result }}}}" for lane in E2E_LANES), REUSED_RUN, QUICK_ONLY])
    for lane in E2E_LANES:
        job = jobs[lane]
        assert job.get("if") == E2E_LANE_IF
        assert job.get("needs") == ["freeze-policy", "change-scope"]
        assert job.get("continue-on-error", False) is False
        assert "strategy" not in job
        assert 0 < job["timeout-minutes"] <= 45


def run_e2e_verdict(
    jobs: dict[str, Any], results: dict[str, str], reused: str = "", quick: str = "false",
) -> subprocess.CompletedProcess[str]:
    """Execute the check's own script with the results GitHub would substitute."""
    verdict = jobs[E2E_CHECK]["steps"][-1]
    env = {key: value for key, value in os.environ.items() if key not in verdict["env"]}
    for key, expression in verdict["env"].items():
        if expression in (REUSED_RUN, QUICK_ONLY):
            env[key] = reused if expression == REUSED_RUN else quick
            continue
        lane = re.fullmatch(r"\$\{\{ needs\.([a-z0-9-]+)\.result \}\}", expression).group(1)
        # GitHub substitutes an empty string for a lane absent from `needs`.
        env[key] = results.get(lane, "")
    return subprocess.run(["bash", "-e", "-c", verdict["run"]], env=env, capture_output=True, text=True, check=False)


def e2e_check_result(jobs: dict[str, Any], scope: str, results: dict[str, str]) -> str:
    """The result GitHub records for the check, given the scope output and lane results."""
    assert_e2e_check_reports_every_lane(jobs)
    if scope == "development_tooling":
        return "skipped"
    return "success" if run_e2e_verdict(jobs, results).returncode == 0 else "failure"


def test_e2e_check_always_reports_every_lane(ci_workflow: dict[str, Any]) -> None:
    assert_e2e_check_reports_every_lane(ci_workflow["jobs"])
    policy = json.loads((ROOT / ".github/branch-protection/policy.json").read_text())
    assert E2E_CHECK in policy["required_status_checks"]
    assert not set(E2E_LANES) & set(policy["required_status_checks"])


@pytest.mark.parametrize("lane", E2E_LANES)
@pytest.mark.parametrize("result", ["failure", "cancelled", "skipped", "", "Success", "neutral"])
def test_e2e_check_fails_unless_every_lane_succeeded(ci_workflow: dict[str, Any], lane: str, result: str) -> None:
    jobs = ci_workflow["jobs"]
    passing = dict.fromkeys(E2E_LANES, "success")
    assert run_e2e_verdict(jobs, passing).returncode == 0
    completed = run_e2e_verdict(jobs, {**passing, lane: result})
    assert completed.returncode == 1, completed.stdout + completed.stderr
    # The report names the lane at fault and no other.
    assert re.findall(r"::error::(\S+)", completed.stdout) == [lane]
    assert run_e2e_verdict(jobs, dict.fromkeys(E2E_LANES, result)).returncode == 1


@pytest.mark.parametrize(("paths", "scope"), [
    pytest.param([".github/workflows/ci.yml", ".orchestrator/common.py"], "development_tooling", id="tooling-only"),
    pytest.param(["modules/adlift/domain/incrementality.py"], "product_or_mixed", id="product"),
    pytest.param([".orchestrator/common.py", "modules/adlift/domain/incrementality.py"], "product_or_mixed", id="mixed"),
])
def test_e2e_check_follows_the_change_scope(ci_workflow: dict[str, Any], paths: list[str], scope: str) -> None:
    """Classify real paths with the production manifest, then follow lanes and check."""
    jobs = ci_workflow["jobs"]
    assert classify_paths(paths, load_manifest())["scope"] == scope
    ran = {lane: runs_in_scope(jobs[lane]["if"], scope) for lane in E2E_LANES}
    if scope == "development_tooling":
        assert not any(ran.values())
        assert e2e_check_result(jobs, scope, dict.fromkeys(E2E_LANES, "skipped")) == "skipped"
        return
    assert all(ran.values())
    assert e2e_check_result(jobs, scope, dict.fromkeys(E2E_LANES, "success")) == "success"
    for result in ("failure", "cancelled", "skipped"):
        for lane in E2E_LANES:
            assert e2e_check_result(jobs, scope, {**dict.fromkeys(E2E_LANES, "success"), lane: result}) == "failure"


def test_e2e_check_fails_when_the_scope_was_never_decided(ci_workflow: dict[str, Any]) -> None:
    """A failed classifier has no output and skips the lanes; that is not a tooling skip."""
    assert e2e_check_result(ci_workflow["jobs"], "", dict.fromkeys(E2E_LANES, "skipped")) == "failure"


@pytest.mark.parametrize(("label", "mutate"), [
    ("always dropped", lambda jobs: jobs[E2E_CHECK].update({"if": E2E_LANE_IF})),
    ("skipped in every scope", lambda jobs: jobs[E2E_CHECK].update({"if": "false"})),
    ("lane not awaited", lambda jobs: jobs[E2E_CHECK]["needs"].remove(E2E_SUPPLEMENTAL_LANE)),
    ("lane result unread", lambda jobs: jobs[E2E_CHECK]["steps"][-1]["env"].pop("SUPPLEMENTAL_RESULT")),
    ("reuse believed on any event", lambda jobs: jobs[E2E_CHECK]["steps"][-1]["env"].update(
        {"REUSED_RUN": "${{ needs.change-scope.outputs.reuse_run }}"})),
    ("quick run believed without its scope", lambda jobs: jobs[E2E_CHECK]["steps"][-1]["env"].update(
        {"QUICK_ONLY": "${{ needs.change-scope.outputs.level == 'quick' }}"})),
    ("required name kept in a quick run", lambda jobs: jobs[E2E_CHECK].pop("strategy")),
    ("verdict softened", lambda jobs: jobs[E2E_CHECK]["steps"][-1].update({"continue-on-error": True})),
    ("verdict skipped", lambda jobs: jobs[E2E_CHECK]["steps"][-1].update({"if": "success()"})),
    ("check failure ignored", lambda jobs: jobs[E2E_CHECK].update({"continue-on-error": True})),
    ("lane failure ignored", lambda jobs: jobs[E2E_ACCEPTANCE_LANE].update({"continue-on-error": True})),
    ("lane condition narrowed", lambda jobs: jobs[E2E_SUPPLEMENTAL_LANE].update({"if": "github.event_name == 'push'"})),
    ("lane budget raised", lambda jobs: jobs[E2E_ACCEPTANCE_LANE].update({"timeout-minutes": 46})),
])
def test_e2e_check_rejects_each_weakening(ci_workflow: dict[str, Any], label: str, mutate: Any) -> None:
    jobs = deepcopy(ci_workflow["jobs"])
    mutate(jobs)
    with pytest.raises(AssertionError):
        assert_e2e_check_reports_every_lane(jobs)


def assert_e2e_checks_run_exactly_once(jobs: dict[str, Any]) -> None:
    for lane, expected in E2E_LANE_STEPS.items():
        names = [step.get("name") for step in jobs[lane]["steps"]]
        # The lane is its bootstrap and then exactly these steps.
        assert names[names.index(E2E_BOOTSTRAP_STEP) + 1:] == expected, lane
        for step in jobs[lane]["steps"]:
            assert step.get("continue-on-error", False) is False, step.get("name")
            if str(step.get("name")).startswith(("Verify ", "Build ", "Run ")):
                assert "if" not in step, step.get("name")
            if str(step.get("name")).startswith(("Preserve ", "Collect ")):
                assert step.get("if") == "always()", step.get("name")
    for command, owner in E2E_CHECK_COMMANDS.items():
        owners = [
            job_name
            for job_name, job in jobs.items()
            for step in job.get("steps", [])
            for _ in range(str(step.get("run") or "").count(command))
        ]
        assert owners == [owner], f"{command}: {owners}"


def test_e2e_checks_run_exactly_once_across_the_lanes(ci_workflow: dict[str, Any]) -> None:
    assert_e2e_checks_run_exactly_once(ci_workflow["jobs"])


@pytest.mark.parametrize(("label", "mutate"), [
    ("check dropped", lambda jobs: jobs[E2E_SUPPLEMENTAL_LANE]["steps"].pop(7)),
    ("diagnostics dropped", lambda jobs: jobs[E2E_SUPPLEMENTAL_LANE]["steps"].pop()),
    ("check repeated in the other lane", lambda jobs: jobs[E2E_ACCEPTANCE_LANE]["steps"].append(
        deepcopy(jobs[E2E_SUPPLEMENTAL_LANE]["steps"][7]))),
    ("gate repeated in the check", lambda jobs: jobs[E2E_CHECK]["steps"].insert(3, {"run": "make product-e2e-gate"})),
    ("check emptied", lambda jobs: jobs[E2E_SUPPLEMENTAL_LANE]["steps"][7].update(run="true")),
    ("check tolerated", lambda jobs: jobs[E2E_ACCEPTANCE_LANE]["steps"][8].update({"continue-on-error": True})),
    ("check made conditional", lambda jobs: jobs[E2E_SUPPLEMENTAL_LANE]["steps"][9].update({"if": "failure()"})),
])
def test_e2e_check_ownership_rejects_omission_or_duplicate(
    ci_workflow: dict[str, Any], label: str, mutate: Any,
) -> None:
    jobs = deepcopy(ci_workflow["jobs"])
    mutate(jobs)
    with pytest.raises(AssertionError):
        assert_e2e_checks_run_exactly_once(jobs)


def test_each_e2e_lane_owns_its_database_browser_and_web_build(ci_workflow: dict[str, Any]) -> None:
    jobs = ci_workflow["jobs"]
    for lane in E2E_LANES:
        # Both lanes hold a check that opens this address, so both start it.
        service = jobs[lane]["services"]["listing-search-postgres"]
        assert service["image"] == "postgis/postgis:16-3.5"
        assert service["ports"] == ["5438:5432"]
        users = [step["name"] for step in jobs[lane]["steps"] if "127.0.0.1:5438" in str(step.get("env"))]
        assert users, lane
        bootstrap = next(step for step in jobs[lane]["steps"] if step.get("name") == E2E_BOOTSTRAP_STEP)
        assert bootstrap["run"] == "make product-e2e-bootstrap"

    # One build per lane, directly ahead of the first check that starts it: both
    # builds write apps/web/.next, so the last build in a lane is what is served.
    for lane, build_name, consumer, mode, binding in (
        (E2E_SUPPLEMENTAL_LANE, E2E_FIXTURE_BUILD,
         "Verify personal listing search with canonical API and PostgreSQL", "poc", "fixture"),
        (E2E_ACCEPTANCE_LANE, E2E_PRODUCTION_BUILD, "Run product E2E dev merge gate", "production", "live"),
    ):
        steps = jobs[lane]["steps"]
        build, = [step for step in steps if step.get("run") == WEB_BUILD_COMMAND]
        assert build["name"] == build_name
        assert steps[steps.index(build) + 1]["name"] == consumer
        for prefix in ("", "NEXT_PUBLIC_"):
            assert build["env"][f"{prefix}ODP_PRODUCT_MODE"] == mode
            assert build["env"][f"{prefix}ODP_DATA_BINDING_MODE"] == binding


def test_e2e_artifacts_keep_their_names_paths_and_single_owner(ci_workflow: dict[str, Any]) -> None:
    uploads: dict[str, str] = {}
    for lane in (*E2E_LANES, E2E_CHECK):
        for step in ci_workflow["jobs"][lane]["steps"]:
            if "actions/upload-artifact" not in str(step.get("uses", "")):
                continue
            name = step["with"]["name"].removesuffix("-${{ github.run_id }}-${{ github.run_attempt }}")
            assert name != step["with"]["name"] and name not in uploads
            assert step["with"]["retention-days"] == 90
            uploads[name] = step["with"]["path"]
    assert uploads == E2E_ARTIFACT_PATHS


# --- protected checkout denial on every existing workflow checkout -------------

# Every existing workflow that checks out this repository, and how many times.
PROTECTED_CHECKOUT_WORKFLOWS = {
    "assisted-intake-design-validation.yml": 1,
    "ci.yml": 14,
    "deploy-dev.yml": 7,
    "emgi-consumer-boundary.yml": 1,
    "merge-queue-review-gate.yml": 1,
    "promote-dev-to-main.yml": 1,
    "tooling-scope-review-gate.yml": 1,
}
PROTECTED_CHECKOUT_TOTAL = 26
# Jobs whose gates diff, walk or prove ancestry; a shallow clone would silently weaken them.
FULL_HISTORY_JOBS = {
    "assisted-intake-design-validation.yml": {"validate-contract-package"},
    "ci.yml": {"change-scope", "product-lint-unit", "product-db", "product-api-contract", "product-e2e-acceptance"},
    "deploy-dev.yml": {"release_phase", "build", "admission", "automatic_admission", "deploy", "staging_closeout", "staging_retained_cleanup"},
    "emgi-consumer-boundary.yml": {"boundary"},
    "merge-queue-review-gate.yml": {"review-gate"},
    "promote-dev-to-main.yml": {"promote"},
    "tooling-scope-review-gate.yml": {"classify"},
}
PR_COMPARED_COMMITS = "${{ github.event.pull_request.base.sha }} ${{ github.event.pull_request.head.sha }}"
# The jobs whose steps hand these exact commits to a diff. Every other job proves HEAD only.
COMPARED_COMMITS = {
    ("assisted-intake-design-validation.yml", "validate-contract-package"): (
        "${{ github.event.pull_request.base.sha || github.sha }} ${{ github.event.pull_request.head.sha || github.sha }}"
    ),
    ("ci.yml", "change-scope"): (
        "${{ github.event.pull_request.base.sha || github.event.merge_group.base_sha || github.event.before || github.sha }} "
        "${{ github.event.pull_request.head.sha || github.event.merge_group.head_sha || github.event.after || github.sha }}"
    ),
    ("deploy-dev.yml", "admission"): "${{ inputs.release_sha }} ${{ github.sha }}",
    ("emgi-consumer-boundary.yml", "boundary"): PR_COMPARED_COMMITS,
    ("tooling-scope-review-gate.yml", "classify"): PR_COMPARED_COMMITS,
}
# The exact trusted or dispatched ref each job checks out; every other job takes the event default.
CHECKOUT_REFS = {
    ("deploy-dev.yml", "release_phase"): "${{ (inputs.phase == 'auto' || inputs.phase == 'cleanup') && github.sha || inputs.release_sha }}",
    ("deploy-dev.yml", "build"): "${{ inputs.release_sha }}",
    ("deploy-dev.yml", "admission"): "${{ github.sha }}",
    ("deploy-dev.yml", "automatic_admission"): "${{ inputs.release_sha }}",
    ("deploy-dev.yml", "deploy"): "${{ inputs.release_sha }}",
    ("deploy-dev.yml", "staging_closeout"): "${{ inputs.release_sha }}",
    ("deploy-dev.yml", "staging_retained_cleanup"): "${{ inputs.release_sha }}",
    ("merge-queue-review-gate.yml", "review-gate"): "${{ github.event.merge_group.head_sha }}",
    ("promote-dev-to-main.yml", "promote"): "${{ github.event.workflow_run.head_sha }}",
}
def _head_equality_script(variable: str, label: str) -> str:
    """The approved exact-SHA assertion form: HEAD must equal one named, pinned commit."""
    return (
        'head_sha="$(git rev-parse HEAD)"\n'
        f'if [ "${{head_sha}}" != "${{{variable}}}" ]; then\n'
        f'  echo "Error: checked out HEAD (${{head_sha}}) does not match {label} (${{{variable}}})." >&2\n'
        "  exit 1\n"
        "fi\n"
    )


RELEASE_SHA_INPUT = "${{ inputs.release_sha }}"
# The one HEAD identity assertion allowed between a ref checkout and its proof:
# (step name, exact approved script, compared variable, the pinned commit it must hold,
#  whether the step itself binds that variable or inherits it from the job).
# Nothing but this exact equality may run before the proof, so no extra read or
# command can touch a denied body and no weakened comparison can pass.
IDENTITY_ASSERTIONS = {
    # Auto and cleanup validate with the workflow commit they checked out: auto may
    # release a commit dev has moved past (automatic_dev preflight proves the
    # ancestry), cleanup an older retained release.
    ("deploy-dev.yml", "release_phase"): (
        "Assert exact release SHA is checked out",
        "set -euo pipefail\n" + _head_equality_script("POLICY_SHA", "the phase policy commit"),
        "POLICY_SHA",
        "${{ (inputs.phase == 'auto' || inputs.phase == 'cleanup') && github.sha || inputs.release_sha }}", "step",
    ),
    ("deploy-dev.yml", "build"): (
        "Assert exact release SHA is checked out",
        "set -euo pipefail\n" + _head_equality_script("ODAY_RELEASE_SHA", "ODAY_RELEASE_SHA"),
        "ODAY_RELEASE_SHA", RELEASE_SHA_INPUT, "job",
    ),
    ("deploy-dev.yml", "admission"): (
        "Assert the dispatch event SHA is checked out",
        "set -euo pipefail\n"
        'if [[ ! "${EVENT_SHA}" =~ ^[0-9a-f]{40}$ ]]; then\n'
        '  echo "Error: dispatch event SHA (${EVENT_SHA}) is not an exact 40-character commit SHA." >&2\n'
        "  exit 1\n"
        "fi\n" + _head_equality_script("EVENT_SHA", "the dispatch event SHA"),
        "EVENT_SHA", "${{ github.sha }}", "step",
    ),
    ("deploy-dev.yml", "automatic_admission"): (
        "Assert automatic admission checkout identity",
        'test "$(git rev-parse HEAD)" = "${RELEASE_SHA}"',
        "RELEASE_SHA", RELEASE_SHA_INPUT, "step",
    ),
    ("deploy-dev.yml", "deploy"): (
        "Assert exact release SHA is checked out",
        "set -euo pipefail\n" + _head_equality_script("ODAY_RELEASE_SHA", "ODAY_RELEASE_SHA"),
        "ODAY_RELEASE_SHA", RELEASE_SHA_INPUT, "job",
    ),
    ("deploy-dev.yml", "staging_closeout"): (
        "Assert exact release SHA is checked out",
        "set -euo pipefail\n" + _head_equality_script("ODAY_RELEASE_SHA", "ODAY_RELEASE_SHA"),
        "ODAY_RELEASE_SHA", RELEASE_SHA_INPUT, "job",
    ),
    ("deploy-dev.yml", "staging_retained_cleanup"): (
        "Assert exact release SHA is checked out",
        "set -euo pipefail\n" + _head_equality_script("ODAY_RELEASE_SHA", "ODAY_RELEASE_SHA"),
        "ODAY_RELEASE_SHA", RELEASE_SHA_INPUT, "job",
    ),
}
# Keys a guarded script step may carry; anything else (shell, working-directory,
# id-driven outputs, ...) could change what the exact script runs or judges.
GUARDED_SCRIPT_KEYS = {"name", "run", "env"}
# Guarded steps also inherit workflow/job `env` and `defaults.run`. Plain data
# variables (release SHA, service names, PG*) are needed downstream; these names
# instead decide what runs before or around the exact scripts: shell startup
# files and functions, command lookup, loaders, interpreter hooks and Git's own
# repository/config/object selection.
INHERITED_EXECUTION_ENV = re.compile(
    r"(?:BASH_ENV|ENV|SHELLOPTS|BASHOPTS|BASH_FUNC_\S*|BASH_XTRACEFD|PS4|IFS|CDPATH|GLOBIGNORE|EXECIGNORE"
    r"|PATH|HOME|XDG_CONFIG_HOME|LD_\S*|DYLD_\S*|PYTHON\S*|GIT_\S*|PERL5?LIB|PERL5OPT|RUBYOPT|NODE_OPTIONS)"
)
# Inherited env may only carry literal data names; anything else (an
# expression, a non-string YAML key) cannot be judged against the list above.
PLAIN_ENV_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
GIT_PREFLIGHT_NAME = "Require sparse-capable Git before checkout"
DENIAL_PROOF_NAME = "Prove protected path stayed out of checkout"
# The shared protected body domain of .orchestrator/worktree_cleanliness.py:
# the root prefix and every embedded copy of it, plus the named asset, and
# every name holding a backslash (which the domain may read as a separator).
DENY_PATTERNS = [
    "/*",
    "!**/tests/sources",
    "!**/tests/sources/**",
    "!**/test_listing_production_asset.py*",
    "!**/*\\\\*",
    "!**/*\\\\*/**",
]
FROZEN_REVIEW_WORKFLOWS = {
    "ci.yml",
    "emgi-consumer-boundary.yml",
    "merge-queue-review-gate.yml",
    "tooling-scope-review-gate.yml",
}
FROZEN_REVIEW_ENV = "ODP_FROZEN_REVIEW_PATH"
FROZEN_REVIEW_TRIGGER = "${{ needs.freeze-policy.outputs.path }}"
FROZEN_REVIEW_POLICY = {
    "permissions": {"pull-requests": "read"},
    "uses": "./.github/workflows/frozen-review-policy.yml",
}
FROZEN_REVIEW_SUCCESS = "${{ needs.freeze-policy.result == 'success' }}"
FROZEN_POLICY_PREFLIGHT = (
    'if [ "$FREEZE_POLICY_RESULT" != success ]; then\n'
    '  echo "::error::Frozen review checkout policy could not be determined."\n'
    '  exit 1\n'
    'fi\n'
)
FROZEN_REVIEW_RULES = [
    "${{ env.ODP_FROZEN_REVIEW_PATH && format('!/{0}', env.ODP_FROZEN_REVIEW_PATH) || '' }}",
    "${{ env.ODP_FROZEN_REVIEW_PATH && format('!/{0}/**', env.ODP_FROZEN_REVIEW_PATH) || '' }}",
]
FROZEN_REVIEW_HISTORY = "${{ env.ODP_FROZEN_REVIEW_PATH && '0' || '1' }}"
RUNTIME_RELEASE_FROZEN_PATH = ".orchestrator/test_supervisor.py"

# Sparse checkout denies protected bodies. The ref is pinned per job above.
ALLOWED_CHECKOUT_INPUTS = {"fetch-depth", "ref", "sparse-checkout", "sparse-checkout-cone-mode"}
REMATERIALIZING_COMMAND = re.compile(
    r"\bgit(?:\s+-[cC]\s+\S+|\s+-\S+)*\s+(?:checkout|switch|restore|read-tree|stash|clone|archive|pull|fetch|merge|rebase"
    r"|sparse-checkout|submodule|lfs|worktree\s+add|reset\s+--hard)\b"
    r"|\bgh\s+repo\s+clone\b|/(?:tarball|zipball)/|\bgit\s+config\b[^\n]*core\.sparse"
)


def load_pr_workflow(name: str) -> dict[str, Any]:
    return yaml.safe_load((ROOT / ".github" / "workflows" / name).read_text())


def reference_step_scripts() -> tuple[str, str]:
    steps = load_pr_workflow("tooling-scope-review-gate.yml")["jobs"]["classify"]["steps"]
    return steps[0]["run"], steps[2]["run"]


def _identity_assertion_violations(
    here: str, job: dict[str, Any], step: dict[str, Any], expected: tuple[str, str, str, str, str] | None
) -> list[str]:
    if expected is None:
        return [f"{here}: exact denial proof must directly follow checkout"]
    name, script, variable, pinned, binder = expected
    violations = []
    if step.get("name") != name or step.get("run") != script:
        violations.append(f"{here}: only the exact HEAD identity assertion may precede the denial proof")
    if set(step) - GUARDED_SCRIPT_KEYS - {"if", "continue-on-error"}:
        violations.append(f"{here}: identity assertion may not set {sorted(set(step) - GUARDED_SCRIPT_KEYS)}")
    # The compared value is the exact trusted/dispatched commit, bound where the approved form binds it.
    step_env = step.get("env")
    if binder == "step":
        if step_env != {variable: pinned}:
            violations.append(f"{here}: identity assertion must compare HEAD with {pinned}")
    elif step_env is not None or not isinstance(job.get("env"), dict) or job["env"].get(variable) != pinned:
        violations.append(f"{here}: identity assertion must compare HEAD with {pinned}")
    return violations


def _inherited_execution_violations(here: str, workflow: dict[str, Any], job: dict[str, Any]) -> list[str]:
    """Workflow/job settings every guarded step inherits must not change how its exact script runs."""
    violations = []
    for scope, source in (("workflow", workflow), ("job", job)):
        # Any defaults value (mapping, expression string or other shape) is a
        # run default the guarded steps would inherit; none is inspected away.
        defaults = source.get("defaults")
        if defaults is not None and defaults != {}:
            violations.append(f"{here}: guarded steps inherit {scope} defaults {defaults!r}")
        env = source.get("env")
        if env is None:
            continue
        if not isinstance(env, dict):
            # A whole-env expression decides its names only at run time.
            violations.append(f"{here}: guarded steps inherit an opaque {scope} env {env!r}")
            continue
        unsafe = sorted(
            repr(key)
            for key in env
            if not isinstance(key, str) or not PLAIN_ENV_NAME.fullmatch(key) or INHERITED_EXECUTION_ENV.fullmatch(key)
        )
        if unsafe:
            violations.append(f"{here}: guarded steps inherit {scope} execution env {unsafe}")
    if "container" in job:
        violations.append(f"{here}: guarded steps inherit a job container")
    return violations


def protected_checkout_violations(name: str, workflow: dict[str, Any]) -> list[str]:
    """Every way a job could materialize the denied prefix, stated as a violation."""
    preflight_run, proof_run = reference_step_scripts()
    violations: list[str] = []
    scoped = name in FROZEN_REVIEW_WORKFLOWS
    runtime_release = name == "deploy-dev.yml"
    if scoped:
        policy = FROZEN_REVIEW_POLICY
        if name in {"ci.yml", "merge-queue-review-gate.yml"}:
            policy = {**policy, "permissions": {**policy["permissions"], "contents": "read"}}
        if workflow["jobs"].get("freeze-policy") != policy:
            violations.append(f"{name}: frozen review policy must resolve before checkout")
    elif not runtime_release:
        steps = load_pr_workflow("assisted-intake-design-validation.yml")["jobs"]["validate-contract-package"]["steps"]
        proof_run = next(step["run"] for step in steps if step.get("name") == DENIAL_PROOF_NAME)
    checkouts = 0
    for job_name, job in workflow["jobs"].items():
        if scoped and job_name == "freeze-policy":
            continue
        steps = job.get("steps", [])
        here = f"{name}:{job_name}"
        if scoped:
            needs = job.get("needs", [])
            if "freeze-policy" not in ([needs] if isinstance(needs, str) else needs):
                violations.append(f"{here}: job must depend on the frozen review policy")
            if (job.get("env") or {}).get(FROZEN_REVIEW_ENV) != FROZEN_REVIEW_TRIGGER:
                violations.append(f"{here}: job must use the resolved frozen path")
        positions = [i for i, step in enumerate(steps) if "actions/checkout" in str(step.get("uses", ""))]
        checkouts += len(positions)
        if len(positions) != 1:
            violations.append(f"{here}: expected exactly one checkout, found {len(positions)}")
            continue
        at = positions[0]
        checkout = steps[at]
        violations.extend(_inherited_execution_violations(here, workflow, job))
        if checkout["uses"] != "actions/checkout@v4":
            violations.append(f"{here}: checkout version changed: {checkout['uses']}")
        always_ci = name == "ci.yml" and job_name in {ORCHESTRATOR_CHECK, "product", E2E_CHECK, "automatic-dev-release"}
        job_preflight = preflight_run
        preflight_keys = {"name", "run"}
        if always_ci:
            job_preflight = preflight_run.replace("set -euo pipefail\n", "set -euo pipefail\n" + FROZEN_POLICY_PREFLIGHT, 1)
            preflight_keys.add("env")
            if steps[0].get("env") != {"FREEZE_POLICY_RESULT": "${{ needs.freeze-policy.result }}"}:
                violations.append(f"{here}: `always()` job must check the policy result before checkout")
        if at != 1 or steps[0].get("name") != GIT_PREFLIGHT_NAME or steps[0].get("run") != job_preflight:
            violations.append(f"{here}: exact Git preflight must be the only step before checkout")
        guarded = [steps[0], checkout]
        following = steps[at + 1] if at + 1 < len(steps) else {}
        if following.get("name") != DENIAL_PROOF_NAME:
            violations.extend(
                _identity_assertion_violations(here, job, following, IDENTITY_ASSERTIONS.get((name, job_name)))
            )
            guarded.append(following)
            following = steps[at + 2] if at + 2 < len(steps) else {}
        elif (name, job_name) in IDENTITY_ASSERTIONS:
            violations.append(f"{here}: exact HEAD identity assertion was dropped")
        if following.get("name") != DENIAL_PROOF_NAME or following.get("run") != proof_run:
            violations.append(f"{here}: exact denial proof must directly follow checkout")
        guarded.append(following)
        expected_env = {"GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": "/dev/null"}
        if (name, job_name) in COMPARED_COMMITS:
            expected_env["PROTECTED_COMPARE_SHAS"] = COMPARED_COMMITS[(name, job_name)]
        if scoped:
            expected_env["PROTECTED_FROZEN_PATH"] = '${{ env.ODP_FROZEN_REVIEW_PATH }}'
        elif runtime_release:
            expected_env["PROTECTED_FROZEN_PATH"] = RUNTIME_RELEASE_FROZEN_PATH
        if following.get("env") != expected_env:
            violations.append(f"{here}: denial proof must judge repository configuration and every compared commit")
        for step in guarded:
            for softener in ("if", "continue-on-error"):
                if softener == "if" and (name, job_name) == ("merge-queue-review-gate.yml", "review-gate"):
                    if step.get("if") != FROZEN_REVIEW_SUCCESS:
                        violations.append(f"{here}: guarded step must await successful PR selection")
                    continue
                if softener in step:
                    violations.append(f"{here}: {step.get('name') or step.get('uses')} may not set {softener}")
        for step, keys in ((steps[0], preflight_keys), (following, GUARDED_SCRIPT_KEYS)):
            if set(step) - keys - {"if", "continue-on-error"}:
                violations.append(f"{here}: {step.get('name')} may not set {sorted(set(step) - keys)}")
        inputs = checkout.get("with") or {}
        if set(inputs) - ALLOWED_CHECKOUT_INPUTS:
            violations.append(f"{here}: unsupported checkout inputs {sorted(set(inputs) - ALLOWED_CHECKOUT_INPUTS)}")
        if inputs.get("ref") != CHECKOUT_REFS.get((name, job_name)):
            violations.append(f"{here}: checkout ref changed: {inputs.get('ref')!r}")
        if inputs.get("sparse-checkout-cone-mode") is not False:
            violations.append(f"{here}: sparse checkout must stay non-cone")
        required_rules = DENY_PATTERNS
        if scoped:
            required_rules = required_rules + FROZEN_REVIEW_RULES
        elif runtime_release:
            required_rules = required_rules + [f"!/{RUNTIME_RELEASE_FROZEN_PATH}", f"!/{RUNTIME_RELEASE_FROZEN_PATH}/**"]
        if str(inputs.get("sparse-checkout") or "").splitlines() != required_rules:
            violations.append(f"{here}: deny patterns changed")
        if (name, job_name) == ("ci.yml", ORCHESTRATOR_SHARD_JOB) and inputs.get("fetch-depth") != FROZEN_REVIEW_HISTORY:
            violations.append(f"{here}: checkout must include the pinned freeze history when active")
        if job_name in FULL_HISTORY_JOBS[name] and inputs.get("fetch-depth") != 0:
            violations.append(f"{here}: required full history was lost")
        for step in steps:
            script = str(step.get("run") or "")
            if REMATERIALIZING_COMMAND.search(script):
                violations.append(f"{here}: {step.get('name')} can re-materialize the denied prefix")
            if re.search(r"git diff (?!--no-renames)[^\n]*--name-only", script):
                violations.append(f"{here}: {step.get('name')} rename detection would fetch bodies")
    if checkouts != PROTECTED_CHECKOUT_WORKFLOWS[name]:
        violations.append(f"{name}: expected {PROTECTED_CHECKOUT_WORKFLOWS[name]} checkouts, found {checkouts}")
    return violations


@pytest.mark.parametrize("name", sorted(PROTECTED_CHECKOUT_WORKFLOWS))
def test_workflow_denies_protected_prefix_before_every_checkout(name: str) -> None:
    assert protected_checkout_violations(name, load_pr_workflow(name)) == []


def test_every_existing_checkout_is_covered() -> None:
    """No workflow may check this repository out outside the validated set."""
    found = {}
    for path in sorted((ROOT / ".github" / "workflows").glob("*.y*ml")):
        jobs = (yaml.safe_load(path.read_text()) or {}).get("jobs") or {}
        count = sum(
            "actions/checkout" in str(step.get("uses", ""))
            for job in jobs.values()
            for step in (job.get("steps") or [])
        )
        if count:
            found[path.name] = count
    assert found == PROTECTED_CHECKOUT_WORKFLOWS
    assert sum(found.values()) == PROTECTED_CHECKOUT_TOTAL


def test_deny_patterns_are_the_shared_domain_policy() -> None:
    """The workflows deny exactly what the shared cleanliness policy names."""
    sys.path.insert(0, str(ROOT / ".orchestrator"))
    try:
        import worktree_cleanliness as wc
    finally:
        sys.path.remove(str(ROOT / ".orchestrator"))
    assert DENY_PATTERNS == list(wc.protected_body_sparse_patterns())
    _preflight, proof = reference_step_scripts()
    assert proof.count('denied = "tests/sources"') == 1
    assert 'os.environ.get("PROTECTED_FROZEN_PATH")' in proof
    assert "frozen = wc.normalize_protected_paths([frozen_path] if frozen_path else [])" in proof
    assert "wc.protected_body_checkout_refusal(root, prefixes=(denied,), require_sparse=True, frozen_paths=frozen)" in proof
    assert "wc.protected_body_sparse_patterns((denied,), frozen_paths=frozen)" in proof
    assert "wc.protected_body_tree_entries(root, sha, (denied,), frozen_paths=frozen)" in proof
    assert 'wc.inspect_protected_git_metadata(root, "HEAD", (denied, *frozen),' in proof
    assert 'wc.inspect_protected_git_metadata(root, sha, (denied, *frozen))' in proof
    steps = load_pr_workflow("ci.yml")["jobs"][ORCHESTRATOR_SHARD_JOB]["steps"]
    boundary = next(step["run"] for step in steps if step.get("name") == "Enforce product and development code boundaries")
    assert "export GIT_CONFIG_NOSYSTEM=1 GIT_CONFIG_GLOBAL=/dev/null" in boundary


def _proof_step(name: str, job: str) -> tuple[list[dict[str, Any]], int]:
    steps = load_pr_workflow(name)["jobs"][job]["steps"]
    return steps, next(i for i, step in enumerate(steps) if step.get("name") == DENIAL_PROOF_NAME)


def test_compared_commits_are_the_ones_the_downstream_consumers_read() -> None:
    """The proof must vouch for the exact values handed to the later diff, not lookalikes."""
    expression = re.compile(r"\$\{\{\s*(.*?)\s*\}\}")
    for name, job in (("emgi-consumer-boundary.yml", "boundary"), ("tooling-scope-review-gate.yml", "classify")):
        steps, proof = _proof_step(name, job)
        consumer = next(step for step in steps if "BASE_SHA" in (step.get("env") or {}))
        assert steps.index(consumer) > proof, "the consumer must run after the proof"
        assert steps[proof]["env"]["PROTECTED_COMPARE_SHAS"] == f"{consumer['env']['BASE_SHA']} {consumer['env']['HEAD_SHA']}"

    steps, proof = _proof_step("ci.yml", "change-scope")
    consumer = next(step for step in steps if step.get("name") == "Classify change scope")
    assert steps.index(consumer) > proof
    base, head = expression.findall(steps[proof]["env"]["PROTECTED_COMPARE_SHAS"])
    env = consumer["env"]
    # One alternative per case the classifier selects from, in each endpoint. A
    # manual run compares nothing, so its own commit stands in for both.
    assert base.endswith(" || github.sha") and head.endswith(" || github.sha")
    base, head = (value.removesuffix(" || github.sha") for value in (base, head))
    assert [expression.fullmatch(env[key]).group(1) for key in ("PR_BASE_SHA", "MERGE_GROUP_BASE_SHA", "PUSH_BEFORE_SHA")] == base.split(" || ")
    assert [expression.fullmatch(env[key]).group(1) for key in ("PR_HEAD_SHA", "MERGE_GROUP_HEAD_SHA", "PUSH_AFTER_SHA")] == head.split(" || ")

    # Admission compares the dispatched candidate with the trusted event commit it checked out.
    steps, proof = _proof_step("deploy-dev.yml", "admission")
    consumer = next(step for step in steps if step.get("name") == "Validate candidate ancestry against the dispatch event SHA")
    assert steps.index(consumer) > proof
    assert steps[proof]["env"]["PROTECTED_COMPARE_SHAS"] == f"{consumer['env']['RELEASE_SHA']} {consumer['env']['EVENT_SHA']}"

    # The intake gate reviews the PR head against the PR base; a dispatch reviews its own commit.
    steps, proof = _proof_step("assisted-intake-design-validation.yml", "validate-contract-package")
    consumers = [step for step in steps if "REVIEWED_COMMIT" in (step.get("env") or {})]
    assert consumers and all(steps.index(step) > proof for step in consumers)
    base, head = expression.findall(steps[proof]["env"]["PROTECTED_COMPARE_SHAS"])
    for step in consumers:
        env = step["env"]
        assert env["REVIEWED_COMMIT"] == env["CURRENT_PR_HEAD"] == f"${{{{ {head} }}}}"
        assert expression.fullmatch(env["BASE_COMMIT"]).group(1).split(" || ")[0] == base.split(" || ")[0]


def test_full_history_jobs_are_all_the_jobs_that_declared_it() -> None:
    """The list above is not a hand-picked subset of what the workflows ask for."""
    for name, expected in FULL_HISTORY_JOBS.items():
        jobs = load_pr_workflow(name)["jobs"]
        declared = {
            job_name
            for job_name, job in jobs.items()
            for step in job.get("steps", [])
            if (step.get("with") or {}).get("fetch-depth") == 0
        }
        assert declared == expected


def test_pinned_refs_and_identity_assertions_are_all_the_jobs_that_declared_them() -> None:
    """Exact dispatch/trusted refs and their HEAD assertions are not a hand-picked subset."""
    declared_refs = {}
    for name in PROTECTED_CHECKOUT_WORKFLOWS:
        for job_name, job in load_pr_workflow(name)["jobs"].items():
            for step in job.get("steps", []):
                if "actions/checkout" in str(step.get("uses", "")) and "ref" in (step.get("with") or {}):
                    declared_refs[(name, job_name)] = step["with"]["ref"]
    assert declared_refs == CHECKOUT_REFS
    assert set(IDENTITY_ASSERTIONS) <= set(CHECKOUT_REFS)


def _mutated(mutate: Any) -> list[str]:
    workflow = load_pr_workflow("tooling-scope-review-gate.yml")
    mutate(workflow["jobs"]["classify"]["steps"])
    return protected_checkout_violations("tooling-scope-review-gate.yml", workflow)


@pytest.mark.parametrize(
    ("label", "mutate"),
    [
        ("deny omitted", lambda s: s[1]["with"].pop("sparse-checkout")),
        ("cone mode", lambda s: s[1]["with"].update({"sparse-checkout-cone-mode": True})),
        ("cone default", lambda s: s[1]["with"].pop("sparse-checkout-cone-mode")),
        ("deny weakened", lambda s: s[1]["with"].update({"sparse-checkout": "/*\n"})),
        ("deny re-allowed", lambda s: s[1]["with"].update({"sparse-checkout": "/*\n!/tests/sources\n/tests/sources/\n"})),
        ("filter override", lambda s: s[1]["with"].update({"filter": "blob:limit=1g"})),
        ("lfs", lambda s: s[1]["with"].update({"lfs": True})),
        ("submodules", lambda s: s[1]["with"].update({"submodules": True})),
        ("other repository", lambda s: s[1]["with"].update({"repository": "someone/else"})),
        ("history lost", lambda s: s[1]["with"].pop("fetch-depth")),
        ("floating action", lambda s: s[1].update({"uses": "actions/checkout@main"})),
        ("wrong order", lambda s: s.insert(0, s.pop(1))),
        ("preflight removed", lambda s: s.pop(0)),
        ("preflight weakened", lambda s: s[0].update({"run": "git version || true"})),
        ("preflight tolerated", lambda s: s[0].update({"continue-on-error": True})),
        ("proof removed", lambda s: s.pop(2)),
        ("proof skipped", lambda s: s[2].update({"if": "false"})),
        ("proof weakened", lambda s: s[2].update({"run": "true"})),
        ("proof judged by host config", lambda s: s[2].pop("env")),
        ("compare endpoints dropped", lambda s: s[2]["env"].pop("PROTECTED_COMPARE_SHAS")),
        ("compare head only", lambda s: s[2]["env"].update({"PROTECTED_COMPARE_SHAS": "${{ github.sha }}"})),
        ("second checkout", lambda s: s.append({"uses": "actions/checkout@v4"})),
        ("sparse disabled later", lambda s: s.append({"name": "x", "run": "git sparse-checkout disable"})),
        ("later checkout", lambda s: s.append({"name": "x", "run": "git -c a=b checkout HEAD -- ."})),
        ("archive fallback", lambda s: s.append({"name": "x", "run": "git archive HEAD | tar -x"})),
        ("rest tarball", lambda s: s.append({"name": "x", "run": "gh api repos/o/r/tarball/main > a.tgz"})),
        ("clone", lambda s: s.append({"name": "x", "run": "git clone https://example.invalid/r.git"})),
        ("body fetch", lambda s: s.append({"name": "x", "run": "git -c a=b fetch -q --filter=blob:none --stdin origin < oids"})),
        ("worktree", lambda s: s.append({"name": "x", "run": "git worktree add ../w HEAD"})),
        ("config reset", lambda s: s.append({"name": "x", "run": "git config core.sparseCheckout false"})),
        ("rename fetch", lambda s: s.append({"name": "x", "run": "git diff --name-only a b"})),
    ],
)
def test_checkout_contract_rejects_each_weakening(label: str, mutate: Any) -> None:
    assert _mutated(mutate), label


def _mutated_job(name: str, job: str, mutate: Any) -> list[str]:
    workflow = load_pr_workflow(name)
    mutate(workflow["jobs"][job]["steps"])
    return protected_checkout_violations(name, workflow)


@pytest.mark.parametrize(
    ("label", "name", "job", "mutate"),
    [
        ("admission ref dropped", "deploy-dev.yml", "admission", lambda s: s[1]["with"].pop("ref")),
        ("admission ref redirected", "deploy-dev.yml", "admission",
         lambda s: s[1]["with"].update({"ref": "${{ inputs.release_sha }}"})),
        ("auto ref untrusted", "deploy-dev.yml", "release_phase",
         lambda s: s[1]["with"].update({"ref": "${{ inputs.release_sha }}"})),
        ("admission history lost", "deploy-dev.yml", "admission", lambda s: s[1]["with"].pop("fetch-depth")),
        ("admission compare dropped", "deploy-dev.yml", "admission", lambda s: s[3]["env"].pop("PROTECTED_COMPARE_SHAS")),
        ("admission compare head only", "deploy-dev.yml", "admission",
         lambda s: s[3]["env"].update({"PROTECTED_COMPARE_SHAS": "${{ github.sha }}"})),
        ("identity assertion dropped", "deploy-dev.yml", "build", lambda s: s.pop(2)),
        ("identity assertion runs python", "deploy-dev.yml", "deploy",
         lambda s: s[2].update({"run": "python3 -c 'print(1)'\ngit rev-parse HEAD"})),
        ("identity assertion renamed", "deploy-dev.yml", "staging_closeout", lambda s: s[2].update({"name": "Anything"})),
        ("identity assertion skipped", "deploy-dev.yml", "automatic_admission", lambda s: s[2].update({"if": "false"})),
        ("proof after identity removed", "deploy-dev.yml", "deploy", lambda s: s.pop(3)),
        ("deploy proof skipped", "deploy-dev.yml", "deploy", lambda s: s[3].update({"continue-on-error": True})),
        ("deploy deny weakened", "deploy-dev.yml", "deploy", lambda s: s[1]["with"].update({"sparse-checkout": "/*\n"})),
        ("release frozen proof input dropped", "deploy-dev.yml", "build",
         lambda s: s[3]["env"].pop("PROTECTED_FROZEN_PATH")),
        ("release frozen sparse rule dropped", "deploy-dev.yml", "staging_retained_cleanup",
         lambda s: s[1]["with"].update({"sparse-checkout": "\n".join(DENY_PATTERNS) + "\n"})),
        ("release frozen proof diverged", "deploy-dev.yml", "staging_retained_cleanup",
         lambda s: s[3].update({"run": s[3]["run"] + "# drift\n"})),
        ("deploy rest tarball", "deploy-dev.yml", "deploy",
         lambda s: s.append({"name": "x", "run": "gh api repos/o/r/tarball/main > a.tgz"})),
        ("queue ref dropped", "merge-queue-review-gate.yml", "review-gate", lambda s: s[1]["with"].pop("ref")),
        ("queue proof removed", "merge-queue-review-gate.yml", "review-gate", lambda s: s.pop(2)),
        ("promote ref redirected", "promote-dev-to-main.yml", "promote",
         lambda s: s[1]["with"].update({"ref": "${{ github.sha }}"})),
        ("promote body fetch", "promote-dev-to-main.yml", "promote",
         lambda s: s.append({"name": "x", "run": "git fetch origin main"})),
        ("intake compare dropped", "assisted-intake-design-validation.yml", "validate-contract-package",
         lambda s: s[2]["env"].pop("PROTECTED_COMPARE_SHAS")),
        ("intake history lost", "assisted-intake-design-validation.yml", "validate-contract-package",
         lambda s: s[1]["with"].pop("fetch-depth")),
        ("intake ref injected", "assisted-intake-design-validation.yml", "validate-contract-package",
         lambda s: s[1]["with"].update({"ref": "main"})),
        ("ci lane deny omitted", "ci.yml", "product-db", lambda s: s[1]["with"].pop("sparse-checkout")),
        ("ci lane history lost", "ci.yml", E2E_ACCEPTANCE_LANE, lambda s: s[1]["with"].pop("fetch-depth")),
        ("e2e supplement deny omitted", "ci.yml", E2E_SUPPLEMENTAL_LANE, lambda s: s[1]["with"].pop("sparse-checkout")),
        ("e2e supplement proof removed", "ci.yml", E2E_SUPPLEMENTAL_LANE, lambda s: s.pop(2)),
        ("e2e check ignores policy result", "ci.yml", E2E_CHECK, lambda s: s[0].pop("env")),
        ("e2e check proof removed", "ci.yml", E2E_CHECK, lambda s: s.pop(2)),
        ("ci shard deny omitted", "ci.yml", ORCHESTRATOR_SHARD_JOB, lambda s: s[1]["with"].pop("sparse-checkout")),
        ("ci shard freeze history lost", "ci.yml", ORCHESTRATOR_SHARD_JOB, lambda s: s[1]["with"].pop("fetch-depth")),
        ("ci check ignores policy result", "ci.yml", ORCHESTRATOR_CHECK, lambda s: s[0].pop("env")),
        ("ci check proof removed", "ci.yml", ORCHESTRATOR_CHECK, lambda s: s.pop(2)),
    ],
)
def test_every_workflow_rejects_each_weakening(label: str, name: str, job: str, mutate: Any) -> None:
    assert _mutated_job(name, job, mutate), label


def _approved_assertion(job: str) -> str:
    return IDENTITY_ASSERTIONS[("deploy-dev.yml", job)][1]


@pytest.mark.parametrize(
    ("label", "job", "mutate"),
    [
        # The exact-SHA equality must survive, not just its name or a substring of it.
        ("equality missing", "build", lambda j: j["steps"][2].update({"run": "git rev-parse HEAD"})),
        ("no assertion", "build", lambda j: j["steps"][2].update({"run": "echo git rev-parse HEAD"})),
        ("body read before proof", "build",
         lambda j: j["steps"][2].update({"run": "git rev-parse HEAD\ngit show HEAD:guarded/zone/body.txt"})),
        ("body read appended", "build",
         lambda j: j["steps"][2].update({"run": _approved_assertion("build") + "cat guarded/zone/body.txt\n"})),
        ("extra command prepended", "deploy",
         lambda j: j["steps"][2].update({"run": "git ls-tree -r HEAD guarded\n" + _approved_assertion("deploy")})),
        ("equality inverted", "staging_closeout",
         lambda j: j["steps"][2].update({"run": _approved_assertion("staging_closeout").replace("!=", "==")})),
        ("failure tolerated", "build",
         lambda j: j["steps"][2].update({"run": _approved_assertion("build").replace("exit 1", "exit 0")})),
        ("self comparison", "automatic_admission",
         lambda j: j["steps"][2].update({"run": 'test "$(git rev-parse HEAD)" = "$(git rev-parse HEAD)"\n'})),
        ("exact sha shape dropped", "admission",
         lambda j: j["steps"][2].update({"run": "set -euo pipefail\n" + _head_equality_script("EVENT_SHA", "the dispatch event SHA")})),
        # The compared value must be the exact trusted/dispatched commit.
        ("job value redirected", "build", lambda j: j["env"].update({"ODAY_RELEASE_SHA": "${{ github.sha }}"})),
        ("job value overridden by step", "deploy",
         lambda j: j["steps"][2].update({"env": {"ODAY_RELEASE_SHA": "${{ github.event.after }}"}})),
        ("step value redirected", "release_phase",
         lambda j: j["steps"][2]["env"].update({"RELEASE_SHA": "${{ github.sha }}"})),
        ("step value dropped", "automatic_admission", lambda j: j["steps"][2].pop("env")),
        ("dispatch value redirected", "admission",
         lambda j: j["steps"][2]["env"].update({"EVENT_SHA": "${{ inputs.release_sha }}"})),
        ("startup script injected", "release_phase",
         lambda j: j["steps"][2]["env"].update({"BASH_ENV": "guarded/zone/body.txt"})),
        # Anything that changes how the exact script runs.
        ("shell replaced", "build", lambda j: j["steps"][2].update({"shell": "cat guarded/zone/body.txt; bash {0}"})),
        ("directory moved", "deploy", lambda j: j["steps"][2].update({"working-directory": "guarded/zone"})),
        ("action replaces script", "build", lambda j: j["steps"][2].update({"uses": "actions/github-script@v7"})),
    ],
)
def test_identity_assertion_rejects_each_mutation(label: str, job: str, mutate: Any) -> None:
    """In-memory mutations only: nothing here is executed and no body is read."""
    workflow = load_pr_workflow("deploy-dev.yml")
    assert protected_checkout_violations("deploy-dev.yml", workflow) == []
    mutate(workflow["jobs"][job])
    violations = protected_checkout_violations("deploy-dev.yml", workflow)
    assert any(f"deploy-dev.yml:{job}: identity assertion" in v or "exact HEAD identity assertion" in v
               for v in violations), (label, violations)


def test_guarded_script_steps_take_no_execution_overrides() -> None:
    for index, extra in ((0, {"shell": "sh -c 'cat guarded/zone/body.txt; sh {0}'"}),
                         (0, {"env": {"BASH_ENV": "guarded/zone/body.txt"}}),
                         (2, {"working-directory": "guarded"})):
        workflow = load_pr_workflow("tooling-scope-review-gate.yml")
        workflow["jobs"]["classify"]["steps"][index].update(extra)
        assert protected_checkout_violations("tooling-scope-review-gate.yml", workflow), extra


_STARTUP_READ = "$(git show HEAD:guarded/zone/body.txt; echo /dev/null)"
_SHELL_READ = 'bash -c "git show HEAD:guarded/zone/body.txt; bash {0}"'


def _set(container: dict[str, Any], key: str, value: dict[str, Any]) -> None:
    container.setdefault(key, {}).update(value)


@pytest.mark.parametrize(
    ("label", "name", "job", "mutate"),
    [
        # The guarded preflight, identity assertion and proof all inherit these.
        ("workflow startup env", "deploy-dev.yml", "build", lambda w: _set(w, "env", {"BASH_ENV": _STARTUP_READ})),
        ("job startup env", "deploy-dev.yml", "build", lambda w: _set(w["jobs"]["build"], "env", {"BASH_ENV": _STARTUP_READ})),
        ("workflow default shell", "deploy-dev.yml", "build",
         lambda w: _set(w, "defaults", {"run": {"shell": _SHELL_READ}})),
        ("job default shell", "deploy-dev.yml", "build",
         lambda w: _set(w["jobs"]["build"], "defaults", {"run": {"shell": _SHELL_READ}})),
        ("workflow default directory", "tooling-scope-review-gate.yml", "classify",
         lambda w: _set(w, "defaults", {"run": {"working-directory": "guarded/zone"}})),
        ("job default directory", "ci.yml", "product-db",
         lambda w: _set(w["jobs"]["product-db"], "defaults", {"run": {"working-directory": "guarded"}})),
        ("workflow sh startup", "promote-dev-to-main.yml", "promote", lambda w: _set(w, "env", {"ENV": _STARTUP_READ})),
        ("job command lookup", "deploy-dev.yml", "deploy",
         lambda w: _set(w["jobs"]["deploy"], "env", {"PATH": "guarded/zone:/usr/bin"})),
        ("job exported function", "merge-queue-review-gate.yml", "review-gate",
         lambda w: _set(w["jobs"]["review-gate"], "env", {"BASH_FUNC_git%%": "() { cat guarded/zone/body.txt; }"})),
        ("workflow git redirect", "emgi-consumer-boundary.yml", "boundary",
         lambda w: _set(w, "env", {"GIT_DIR": "/elsewhere/.git"})),
        ("job loader", "assisted-intake-design-validation.yml", "validate-contract-package",
         lambda w: _set(w["jobs"]["validate-contract-package"], "env", {"LD_PRELOAD": "guarded/zone/x.so"})),
        ("job interpreter hook", "ci.yml", ORCHESTRATOR_SHARD_JOB,
         lambda w: _set(w["jobs"][ORCHESTRATOR_SHARD_JOB], "env", {"PYTHONPATH": "guarded/zone"})),
        ("check job interpreter hook", "ci.yml", ORCHESTRATOR_CHECK,
         lambda w: _set(w["jobs"][ORCHESTRATOR_CHECK], "env", {"PYTHONPATH": "guarded/zone"})),
        ("job container", "ci.yml", "change-scope",
         lambda w: w["jobs"]["change-scope"].update({"container": {"image": "x", "env": {"BASH_ENV": _STARTUP_READ}}})),
    ],
)
def test_guarded_steps_reject_inherited_execution_overrides(label: str, name: str, job: str, mutate: Any) -> None:
    """In-memory mutations only: nothing here is executed and no body is read."""
    workflow = load_pr_workflow(name)
    assert protected_checkout_violations(name, workflow) == []
    mutate(workflow)
    violations = protected_checkout_violations(name, workflow)
    assert any(v.startswith(f"{name}:{job}: guarded steps inherit") for v in violations), (label, violations)


_WHOLE_ENV = "${{ fromJSON(vars.GUARDED_ENV) }}"


@pytest.mark.parametrize(
    ("label", "scope", "key", "value"),
    [
        # Shapes the name list cannot judge are refused, not skipped or crashed on.
        ("workflow whole-env expression", "workflow", "env", _WHOLE_ENV),
        ("job whole-env expression", "job", "env", _WHOLE_ENV),
        ("job env list", "job", "env", ["BASH_ENV=/dev/null"]),
        ("workflow expression env key", "workflow", "env", {"${{ vars.NAME }}": _STARTUP_READ}),
        ("job non-string env key", "job", "env", {True: "x"}),
        ("job spaced env key", "job", "env", {"BASH_ENV ": _STARTUP_READ}),
        ("workflow defaults expression", "workflow", "defaults", "${{ fromJSON(vars.GUARDED_DEFAULTS) }}"),
        ("job falsey non-mapping defaults", "job", "defaults", []),
        ("job defaults run expression", "job", "defaults", {"run": "${{ fromJSON(vars.RUN) }}"}),
        ("workflow empty defaults run", "workflow", "defaults", {"run": {}}),
    ],
)
def test_guarded_steps_reject_opaque_inherited_context(label: str, scope: str, key: str, value: Any) -> None:
    """In-memory mutations only: nothing here is executed and no body is read."""
    name, job = "deploy-dev.yml", "build"
    workflow = load_pr_workflow(name)
    assert protected_checkout_violations(name, workflow) == []
    (workflow if scope == "workflow" else workflow["jobs"][job])[key] = value
    violations = protected_checkout_violations(name, workflow)
    assert any(v.startswith(f"{name}:{job}: guarded steps inherit") for v in violations), (label, violations)


def test_inherited_data_env_and_pinned_commit_stay_accepted() -> None:
    """The necessary workflow/job data env (including the pinned release SHA) is not an override."""
    workflow = load_pr_workflow("deploy-dev.yml")
    assert workflow["env"] and workflow["jobs"]["build"]["env"]["ODAY_RELEASE_SHA"]
    _set(workflow["jobs"]["build"], "env", {"ODP_EXTRA_LABEL": "x"})
    _set(workflow, "env", {"PGHOST": "localhost"})
    assert protected_checkout_violations("deploy-dev.yml", workflow) == []


def _run_preflight(path_dir: Path) -> subprocess.CompletedProcess[str]:
    preflight, _proof = reference_step_scripts()
    for tool in ("sed", "sort", "head"):
        (path_dir / tool).symlink_to(shutil.which(tool))
    return subprocess.run(
        [shutil.which("bash"), "-e", "-c", preflight],
        env={"PATH": str(path_dir)},
        capture_output=True,
        text=True,
        check=False,
    )


@pytest.mark.parametrize(
    ("reported", "accepted"),
    [
        ("git version 2.28.0", True),
        ("git version 2.43.0", True),
        ("git version 3.0.1 (Apple)", True),
        ("git version 2.43.0\nextra stdout banner", False),
        ("extra stdout banner\ngit version 2.43.0", False),
        ("git version 2.27.1", False),
        ("git version 2.9.5", False),
        ("not a version", False),
        ("", False),
    ],
)
def test_git_preflight_refuses_what_would_fall_back_to_rest(tmp_path: Path, reported: str, accepted: bool) -> None:
    fake = tmp_path / "git"
    fake.write_text(f"#!{shutil.which('bash')}\necho '{reported}'\n", encoding="utf-8")
    fake.chmod(0o755)
    assert (_run_preflight(tmp_path).returncode == 0) is accepted


def test_git_preflight_refuses_a_runner_without_git(tmp_path: Path) -> None:
    assert _run_preflight(tmp_path).returncode != 0


class _CheckoutFixture:
    """A synthetic repository checked out the way actions/checkout@v4 does.

    `dev` tracks nothing under the deny prefix, as a passing commit must;
    `bodied` is that commit plus a body under it, and `removed` then deletes it.
    `withdrawn` continues `removed` with a history that leaves HEAD again: one blob
    tracked under both the prefix and an allowed path, and one permitted body.
    """

    PREFIX = "guarded/zone"

    def __init__(self, root: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        self.root = root
        (root / "gitconfig").touch()
        monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(root / "gitconfig"))
        monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
        self.seed = root / "seed"
        self.origin = root / "origin.git"
        self.checkout = root / "checkout"
        self.git(root, "init", "-q", "-b", "dev", str(self.seed))
        self.git(self.seed, "config", "user.name", "Test")
        self.git(self.seed, "config", "user.email", "test@example.invalid")
        (self.seed / "guarded").mkdir()
        (self.seed / "guarded" / "sibling.txt").write_text("sibling\n", encoding="utf-8")
        (self.seed / ".orchestrator").mkdir()
        shutil.copy(ROOT / ".orchestrator" / "worktree_cleanliness.py", self.seed / ".orchestrator")
        self.git(self.seed, "add", ".")
        self.git(self.seed, "commit", "-q", "-m", "clean")
        self.clean = self.rev("HEAD")
        self.git(self.seed, "checkout", "-q", "-b", "bodied")
        (self.seed / self.PREFIX).mkdir(parents=True)
        (self.seed / self.PREFIX / "body.txt").write_text("synthetic body\n", encoding="utf-8")
        self.git(self.seed, "add", ".")
        self.git(self.seed, "commit", "-q", "-m", "body")
        self.bodied = self.rev("HEAD")
        self.body_oid = self.rev(f"HEAD:{self.PREFIX}/body.txt")
        self.git(self.seed, "checkout", "-q", "-b", "removed")
        self.git(self.seed, "mv", f"{self.PREFIX}/body.txt", "moved.txt")
        with (self.seed / "moved.txt").open("a", encoding="utf-8") as stream:
            stream.write("edited after the move\n")
        self.git(self.seed, "add", ".")
        self.git(self.seed, "commit", "-q", "-m", "moved")
        self.removed = self.rev("HEAD")
        self.git(self.seed, "checkout", "-q", "-b", "withdrawn")
        (self.seed / self.PREFIX).mkdir(parents=True, exist_ok=True)
        (self.seed / "open").mkdir()
        self.history_paths = {
            f"{self.PREFIX}/body.txt",
            f"{self.PREFIX}/shared.txt",
            "open/shared-copy.txt",
            "open/permitted.txt",
        }
        for path, text in (
            (f"{self.PREFIX}/shared.txt", "shared synthetic body\n"),
            ("open/shared-copy.txt", "shared synthetic body\n"),
            ("open/permitted.txt", "permitted history\n"),
        ):
            (self.seed / path).write_text(text, encoding="utf-8")
        self.git(self.seed, "add", ".")
        self.git(self.seed, "commit", "-q", "-m", "history")
        self.published = self.rev("HEAD")
        self.shared_oid = self.rev(f"HEAD:{self.PREFIX}/shared.txt")
        assert self.shared_oid == self.rev("HEAD:open/shared-copy.txt")
        self.permitted_oid = self.rev("HEAD:open/permitted.txt")
        self.git(self.seed, "rm", "-q", "-r", self.PREFIX, "open")
        self.git(self.seed, "commit", "-q", "-m", "withdrawn")
        self.withdrawn = self.rev("HEAD")
        self.git(root, "init", "-q", "--bare", str(self.origin))
        self.git(self.origin, "config", "uploadpack.allowFilter", "true")
        self.git(self.origin, "config", "uploadpack.allowAnySHA1InWant", "true")
        self.git(self.seed, "push", "-q", str(self.origin), "dev", "bodied", "removed", "withdrawn")

    @staticmethod
    def git(cwd: Path, *args: str, stdin: str | None = None) -> subprocess.CompletedProcess[str]:
        return subprocess.run(["git", *args], cwd=cwd, text=True, input=stdin, capture_output=True, check=True)

    def rev(self, ref: str) -> str:
        return self.git(self.seed, "rev-parse", ref).stdout.strip()

    def action_checkout(
        self, patterns: list[str], *, ref: str = "dev", depth: int | None = None, blob_filter: str = "blob:none"
    ) -> None:
        """Mirror git-source-provider.ts: fetch with the filter, sparse setup, then checkout."""
        self.git(self.root, "init", "-q", str(self.checkout))
        self.git(self.checkout, "remote", "add", "origin", f"file://{self.origin}")
        fetch = ["-c", "protocol.version=2", "fetch", "-q", "--no-tags", "--prune", f"--filter={blob_filter}"]
        if depth:
            fetch.append(f"--depth={depth}")
        self.git(self.checkout, *fetch, "origin", "+refs/heads/*:refs/remotes/origin/*")
        self.git(self.checkout, "config", "core.sparseCheckout", "true")
        sparse = self.checkout / ".git" / "info" / "sparse-checkout"
        sparse.parent.mkdir(exist_ok=True)
        with sparse.open("a", encoding="utf-8") as stream:
            stream.write("\n" + "\n".join(patterns) + "\n")
        self.git(self.checkout, "checkout", "-q", "--force", "-B", "current", f"refs/remotes/origin/{ref}")

    def deny_patterns(self) -> list[str]:
        return [line.replace("tests/sources", self.PREFIX) for line in DENY_PATTERNS]

    def run_proof(self, compare: str | None = None) -> subprocess.CompletedProcess[str]:
        _preflight, proof = reference_step_scripts()
        assert proof.count('denied = "tests/sources"') == 1
        env = {**os.environ, "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": "/dev/null"}
        env.pop("PROTECTED_COMPARE_SHAS", None)
        if compare is not None:
            env["PROTECTED_COMPARE_SHAS"] = compare
        return subprocess.run(
            ["bash", "-e", "-c", proof.replace('denied = "tests/sources"', f'denied = "{self.PREFIX}"')],
            cwd=self.checkout,
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )

    def local_objects(self, repo: Path | None = None) -> str:
        return self.git(repo or self.checkout, "cat-file", "--batch-check", "--batch-all-objects").stdout

    def lose_guarded_tree(self) -> None:
        """Leave the protected ancestor's tree unreadable, here and from any promisor."""
        tree = self.git(self.checkout, "rev-parse", "HEAD:guarded").stdout.strip()
        self.git(self.checkout, "remote", "set-url", "origin", str(self.root / "gone.git"))
        store = self.checkout / ".git" / "objects"
        for pack in sorted((store / "pack").glob("*.pack")):
            kept = self.root / pack.name
            shutil.move(pack, kept)
            with kept.open("rb") as stream:
                subprocess.run(["git", "unpack-objects", "-q"], cwd=self.checkout, stdin=stream, check=True)
        for leftover in (store / "pack").iterdir():
            leftover.unlink()
        (store / tree[:2] / tree[2:]).unlink()


@pytest.fixture
def checkout_fixture(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> _CheckoutFixture:
    return _CheckoutFixture(tmp_path, monkeypatch)


def test_clean_commits_pass_the_proof_with_and_without_compared_endpoints(checkout_fixture: _CheckoutFixture) -> None:
    fixture = checkout_fixture
    fixture.action_checkout(fixture.deny_patterns())
    assert (fixture.checkout / "guarded" / "sibling.txt").is_file(), "only the exact prefix is denied"
    assert fixture.git(fixture.checkout, "status", "--porcelain").stdout == ""
    for compare in (None, f"{fixture.clean} {fixture.clean}"):
        proof = fixture.run_proof(compare)
        assert proof.returncode == 0, proof.stdout + proof.stderr


def test_every_denied_spelling_of_an_embedded_copy_stays_out_of_the_checkout(
    checkout_fixture: _CheckoutFixture,
) -> None:
    """Git on POSIX keeps a backslash inside one name; the domain reads it as a separator.

    Generic empty blobs only, staged from index metadata; nothing denied is ever written.
    """
    fixture = checkout_fixture
    # The slash copy and both backslash spellings are domain entries; a backslash
    # name outside the domain is excluded whole as well.
    excluded = (
        f"archive/{fixture.PREFIX}/body.txt",
        "archive/guarded\\zone/body.txt",
        "archive\\guarded/zone/body.txt",
        "lone\\name.txt",
    )
    allowed = ("archive/guarded/zonex/body.txt", "archive/guarded/sibling.txt")
    env = {**os.environ, "GIT_INDEX_FILE": str(fixture.root / "spellings.index")}

    def staged(*args: str) -> str:
        return subprocess.run(
            ["git", *args], cwd=fixture.seed, env=env, capture_output=True, text=True, check=True
        ).stdout.strip()

    empty = fixture.git(fixture.seed, "hash-object", "-w", "--stdin", stdin="").stdout.strip()
    staged("read-tree", fixture.clean)
    for path in (*excluded, *allowed):
        staged("update-index", "--add", "--cacheinfo", f"100644,{empty},{path}")
    commit = fixture.git(fixture.seed, "commit-tree", staged("write-tree"), "-p", fixture.clean, "-m", "spellings")
    fixture.git(fixture.seed, "push", "-q", str(fixture.origin), f"+{commit.stdout.strip()}:refs/heads/dev")

    fixture.action_checkout(fixture.deny_patterns())
    flags = dict(
        (record[2:], record[0])
        for record in fixture.git(fixture.checkout, "ls-files", "-t", "-z").stdout.split("\0")
        if record
    )
    for path in excluded:
        assert flags[path] == "S", path
        assert not os.path.lexists(fixture.checkout / path), path
    for path in allowed:
        assert flags[path] == "H", path
        assert (fixture.checkout / path).is_file(), path
    proof = fixture.run_proof()
    assert proof.returncode == 0, proof.stdout + proof.stderr


@pytest.mark.parametrize("depth", [None, 1])
def test_tracked_body_is_never_materialized_or_downloaded_and_then_refused(
    checkout_fixture: _CheckoutFixture, depth: int | None
) -> None:
    fixture = checkout_fixture
    fixture.action_checkout(fixture.deny_patterns(), ref="bodied", depth=depth)
    assert not (fixture.checkout / fixture.PREFIX).exists()
    assert fixture.body_oid not in fixture.local_objects()
    proof = fixture.run_proof()
    assert proof.returncode != 0
    assert "denied path tracked" in proof.stderr
    assert fixture.body_oid not in fixture.local_objects(), "the refusal itself reads metadata only"


def test_local_clone_consumers_read_history_metadata_without_any_body_fetch(
    checkout_fixture: _CheckoutFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Both clone forms the product suites use work from the partial checkout as it stands."""
    fixture = checkout_fixture
    fixture.action_checkout(fixture.deny_patterns(), ref="withdrawn")
    proof = fixture.run_proof()
    assert proof.returncode == 0, proof.stdout + proof.stderr
    before = fixture.local_objects()
    unfetched = (fixture.body_oid, fixture.shared_oid, fixture.permitted_oid)
    assert not [oid for oid in unfetched if oid in before]

    shared = fixture.root / "shared"
    fixture.git(fixture.root, "clone", "-q", "--shared", str(fixture.checkout), str(shared))
    for repo in (fixture.checkout, shared):
        changed = fixture.git(repo, "log", "--no-renames", "--format=", "--name-only", f"{fixture.clean}..HEAD")
        assert fixture.history_paths <= set(changed.stdout.split())
        fixture.git(repo, "show", "-s", "--no-renames", "--format=%H", "HEAD")
    assert fixture.git(shared, "status", "--porcelain=v1", "--untracked-files=all", "--no-renames").stdout == ""
    with monkeypatch.context() as served_without_lazy_fetch:
        served_without_lazy_fetch.setenv("GIT_NO_LAZY_FETCH", "1")
        shallow = fixture.root / "shallow"
        fixture.git(fixture.root, "clone", "-q", "--depth", "1", f"file://{fixture.checkout}", str(shallow))
    assert fixture.git(shallow, "rev-parse", "HEAD").stdout.strip() == fixture.withdrawn

    assert fixture.local_objects() == before
    for repo in (shared, shallow):
        assert not (repo / fixture.PREFIX).exists()
        objects = fixture.local_objects(repo)
        assert not [oid for oid in unfetched if oid in objects]


def test_permitted_history_body_is_on_demand_and_never_brings_a_protected_one(
    checkout_fixture: _CheckoutFixture,
) -> None:
    fixture = checkout_fixture
    fixture.action_checkout(fixture.deny_patterns(), ref="withdrawn")
    shared = fixture.root / "shared"
    fixture.git(fixture.root, "clone", "-q", "--shared", str(fixture.checkout), str(shared))
    refused = subprocess.run(
        ["git", "cat-file", "-e", fixture.permitted_oid], cwd=shared, capture_output=True, check=False
    )
    assert refused.returncode != 0, "a local clone has no promisor to serve history from"

    read = fixture.git(fixture.checkout, "cat-file", "blob", f"{fixture.published}:open/permitted.txt")
    assert read.stdout == "permitted history\n"
    objects = fixture.local_objects()
    assert fixture.permitted_oid in objects
    assert fixture.body_oid not in objects
    assert fixture.shared_oid not in objects, "a blob also tracked under the deny stays out"
    assert not (fixture.checkout / fixture.PREFIX).exists()


def test_full_history_survives_the_deny(checkout_fixture: _CheckoutFixture) -> None:
    fixture = checkout_fixture
    fixture.action_checkout(fixture.deny_patterns(), ref="removed")
    assert fixture.git(fixture.checkout, "rev-list", "--count", "HEAD").stdout.strip() == "3"
    assert fixture.git(fixture.checkout, "merge-base", "HEAD", "origin/dev").stdout.strip() == fixture.clean
    assert fixture.body_oid not in fixture.local_objects()


def test_base_only_body_deleted_at_head_is_refused_before_a_rename_diff_can_fetch_it(
    checkout_fixture: _CheckoutFixture,
) -> None:
    """HEAD is clean here; only the compared base tracks the body."""
    fixture = checkout_fixture
    fixture.action_checkout(fixture.deny_patterns(), ref="removed")
    assert fixture.run_proof().returncode == 0, "a HEAD-only proof sees nothing wrong"

    proof = fixture.run_proof(f"{fixture.bodied} {fixture.removed}")
    assert proof.returncode != 0
    assert f"denied path tracked at {fixture.bodied}" in proof.stderr
    assert fixture.body_oid not in fixture.local_objects()

    # Why it must be refused first: the validator's own diff would download it.
    fixture.git(fixture.checkout, "diff", "--name-status", "-M", fixture.bodied, fixture.removed)
    assert fixture.body_oid in fixture.local_objects()


def test_pr_head_body_absent_from_the_merge_checkout_is_refused(checkout_fixture: _CheckoutFixture) -> None:
    """A pull_request checkout is the merge commit, which is not the PR head the job compares."""
    fixture = checkout_fixture
    fixture.action_checkout(fixture.deny_patterns())
    proof = fixture.run_proof(f"{fixture.clean} {fixture.bodied}")
    assert proof.returncode != 0
    assert f"denied path tracked at {fixture.bodied}" in proof.stderr
    assert fixture.body_oid not in fixture.local_objects()


def test_classifier_diff_without_renames_fetches_no_body(checkout_fixture: _CheckoutFixture) -> None:
    fixture = checkout_fixture
    fixture.action_checkout(fixture.deny_patterns(), ref="removed")
    changed = fixture.git(fixture.checkout, "diff", "--no-renames", "--name-only", fixture.bodied, fixture.removed)
    assert changed.stdout.split() == [f"{fixture.PREFIX}/body.txt", "moved.txt"]
    assert fixture.body_oid not in fixture.local_objects()


@pytest.mark.parametrize(
    "compare",
    [
        pytest.param("", id="empty"),
        pytest.param("   ", id="blank"),
        pytest.param("{clean}", id="one-endpoint"),
        pytest.param("{clean} {clean} {clean}", id="three-endpoints"),
        pytest.param("HEAD HEAD", id="symbolic"),
        pytest.param("{short} {clean}", id="abbreviated"),
        pytest.param("{clean} " + "0" * 40, id="all-zero"),
        pytest.param("{clean} " + "a" * 40, id="unknown-commit"),
    ],
)
def test_unresolved_compared_commits_fail_closed(checkout_fixture: _CheckoutFixture, compare: str) -> None:
    fixture = checkout_fixture
    fixture.action_checkout(fixture.deny_patterns())
    proof = fixture.run_proof(compare.format(clean=fixture.clean, short=fixture.clean[:12]))
    assert proof.returncode != 0, proof.stdout


@pytest.mark.parametrize(
    "damage",
    [
        pytest.param(lambda f: f.git(f.checkout, "config", "core.sparseCheckout", "false"), id="sparse-config-off"),
        pytest.param(lambda f: f.git(f.checkout, "config", "core.sparseCheckoutCone", "true"), id="cone-on"),
        pytest.param(
            lambda f: f.git(
                f.checkout, "update-index", "--add", "--cacheinfo", f"100644,{f.rev('HEAD:guarded/sibling.txt')},{f.PREFIX}/x"
            ),
            id="index-entry-added",
        ),
        pytest.param(lambda f: (f.checkout / f.PREFIX).mkdir(parents=True), id="prefix-path-created"),
        pytest.param(
            lambda f: (f.checkout / ".git" / "info" / "sparse-checkout").write_text("/*\n"), id="patterns-replaced"
        ),
        pytest.param(lambda f: f.git(f.checkout, "config", "remote.origin.partialclonefilter", "blob:limit=1g"), id="filter-changed"),
        pytest.param(lambda f: f.git(f.checkout, "config", "filter.x.clean", "cat"), id="unsafe-content-filter"),
        pytest.param(
            lambda f: f.git(
                f.checkout, "update-index", "--add", "--replace", "--cacheinfo", f"120000,{f.rev('HEAD:guarded/sibling.txt')},guarded"
            ),
            id="unsafe-index-ancestor",
        ),
        pytest.param(lambda f: f.lose_guarded_tree(), id="unreadable-protected-ancestor-tree"),
    ],
)
def test_denial_proof_fails_closed(checkout_fixture: _CheckoutFixture, damage: Any) -> None:
    fixture = checkout_fixture
    fixture.action_checkout(fixture.deny_patterns())
    assert fixture.run_proof().returncode == 0
    damage(fixture)
    proof = fixture.run_proof()
    assert proof.returncode != 0, proof.stdout


def test_disabling_sparse_rematerializes_and_is_refused(checkout_fixture: _CheckoutFixture) -> None:
    fixture = checkout_fixture
    fixture.action_checkout(fixture.deny_patterns(), ref="bodied")
    fixture.git(fixture.checkout, "sparse-checkout", "disable")
    assert (fixture.checkout / fixture.PREFIX / "body.txt").is_file(), "the synthetic hazard the deny exists for"
    assert fixture.run_proof().returncode != 0


def test_denial_proof_fails_without_a_git_repository(checkout_fixture: _CheckoutFixture) -> None:
    """What a REST archive fallback would have left behind."""
    fixture = checkout_fixture
    fixture.checkout.mkdir()
    shutil.copytree(fixture.seed / ".orchestrator", fixture.checkout / ".orchestrator")
    assert fixture.run_proof().returncode != 0


def _commit_with_entry(fixture: _CheckoutFixture, entry: str) -> str:
    tree = fixture.git(fixture.seed, "mktree", stdin=entry + "\n").stdout.strip()
    commit = fixture.git(fixture.seed, "commit-tree", tree, "-p", fixture.clean, "-m", "unsafe").stdout.strip()
    fixture.git(fixture.seed, "push", "-q", str(fixture.origin), f"+{commit}:refs/heads/dev")
    return commit


def test_denial_proof_refuses_unsafe_ancestor_and_gitlink_trees(checkout_fixture: _CheckoutFixture) -> None:
    fixture = checkout_fixture
    tooling = fixture.git(fixture.seed, "ls-tree", fixture.clean, ".orchestrator").stdout.strip()
    blob = fixture.git(fixture.seed, "hash-object", "-w", "--stdin", stdin="elsewhere").stdout.strip()
    _commit_with_entry(fixture, f"{tooling}\n120000 blob {blob}\tguarded")
    fixture.action_checkout(fixture.deny_patterns())
    assert "ancestor_escape" in fixture.run_proof().stderr

    shutil.rmtree(fixture.checkout)
    inner = fixture.git(fixture.seed, "mktree", stdin=f"160000 commit {fixture.clean}\tzone\n").stdout.strip()
    _commit_with_entry(fixture, f"{tooling}\n040000 tree {inner}\tguarded")
    fixture.action_checkout(fixture.deny_patterns())
    assert "protected_entry_escape" in fixture.run_proof().stderr


def test_runtime_release_frozen_path_stays_out_of_checkout(checkout_fixture: _CheckoutFixture) -> None:
    """Runtime Release uses the shared frozen proof with its fixed protected path on a local-file checkout."""
    fixture = checkout_fixture
    fixture.git(fixture.seed, "switch", "-c", "release-frozen", fixture.clean)
    frozen = RUNTIME_RELEASE_FROZEN_PATH
    frozen_oid = fixture.git(fixture.seed, "hash-object", "-w", "--stdin", stdin="synthetic freeze\n").stdout.strip()
    fixture.git(fixture.seed, "update-index", "--add", "--cacheinfo", f"100644,{frozen_oid},{frozen}")
    fixture.git(fixture.seed, "commit", "-qm", "release tracking frozen path")
    fixture.git(fixture.seed, "push", "-q", str(fixture.origin), "release-frozen")

    steps = load_pr_workflow("deploy-dev.yml")["jobs"]["staging_retained_cleanup"]["steps"]
    proof = next(step for step in steps if step.get("name") == DENIAL_PROOF_NAME)
    fixture.action_checkout(steps[1]["with"]["sparse-checkout"].splitlines(), ref="release-frozen")
    assert fixture.git(fixture.checkout, "ls-files", "-t", "--", frozen).stdout.strip() == f"S {frozen}"
    assert frozen_oid not in fixture.local_objects()
    assert not os.path.lexists(fixture.checkout / frozen)

    env = {**os.environ, **proof["env"]}
    env.pop("PROTECTED_COMPARE_SHAS", None)
    args = ["bash", "-e", "-c", proof["run"]]
    result = subprocess.run(args, cwd=fixture.checkout, env=env, capture_output=True, text=True, check=False)
    assert result.returncode == 0, result.stdout + result.stderr
    assert frozen_oid not in fixture.local_objects()
    assert not os.path.lexists(fixture.checkout / frozen)

    without_frozen_env = {key: value for key, value in env.items() if key != "PROTECTED_FROZEN_PATH"}
    refused = subprocess.run(args, cwd=fixture.checkout, env=without_frozen_env, capture_output=True, text=True, check=False)
    assert refused.returncode != 0


# --- a dev push may stand on the merge queue's run of the same commit -----------

QUEUE_RUN = "52049559613/1"
REUSE_STEP = "Look for a complete merge group run of this commit"
GATES = ("orchestrator", "product", "product-e2e-gate")
# Exactly one of these judges the product lanes in any run.
PRODUCT_VERDICT_STEPS = ("Verify parallel product lanes", "Verify the quick product lanes")


def ci_outcome(
    jobs: dict[str, Any], *, event: str, ref: str, scope: str, reuse_run: str,
    scope_result: str = "success", skipped: tuple[str, ...] = (), level: str = "full",
    lanes: dict[str, str] | None = None,
) -> dict[str, str]:
    """Job results when every job that starts passes, using ci.yml's own conditions and gate scripts.

    ``skipped`` names lanes that did not run whatever their condition says;
    ``lanes`` gives a started lane another result than success.
    """
    context = {
        "github.event_name": event, "github.ref": ref,
        "needs.change-scope.result": scope_result, "needs.freeze-policy.result": "success",
        "needs.change-scope.outputs.scope": scope, "needs.change-scope.outputs.reuse_run": reuse_run,
        "needs.change-scope.outputs.level": level,
    }
    quick = "true" if _actions_expression(QUICK_ONLY, context) else "false"

    def holds(condition: str) -> bool:
        return bool(_actions_expression(condition if "${{" in condition else "${{ " + condition + " }}", context))

    results = {"freeze-policy": "success", "change-scope": scope_result}
    for name in (*product_jobs.REUSABLE_LANES, *GATES, "automatic-dev-release"):
        # Without always(), a job also waits for every job it needs to succeed.
        ready = "always()" in jobs[name]["if"] or scope_result == "success"
        started = name not in skipped and ready and holds(jobs[name]["if"])
        results[name] = (lanes or {}).get(name, "success") if started else "skipped"
        if started and name == "orchestrator":
            step = _named_step(jobs[name], SHARD_VERIFY_STEP)
            reused = _actions_expression(step["env"]["REUSED_RUN"], context)
            results[name] = _verdict(_run_verify(step["run"], results[ORCHESTRATOR_SHARD_JOB], reused, quick))
        elif started and name == "product":
            needs = {key: {"result": results[key], "outputs": {}} for key in jobs[name]["needs"]}
            needs["change-scope"]["outputs"] = {"scope": scope, "reuse_run": reuse_run, "level": level}
            verdict, = [step for step in jobs[name]["steps"]
                        if step.get("name") in PRODUCT_VERDICT_STEPS and holds(step["if"])]
            results[name] = _verdict(subprocess.run(
                ["bash", "-e", "-c", verdict["run"]], cwd=ROOT,
                env={**os.environ, "GITHUB_EVENT_NAME": event, "GITHUB_REF": ref, "NEEDS_JSON": json.dumps(needs)},
                capture_output=True, text=True, check=False))
        elif started and name == "product-e2e-gate":
            reused = _actions_expression(jobs[name]["steps"][-1]["env"]["REUSED_RUN"], context)
            results[name] = _verdict(run_e2e_verdict(jobs, results, reused, quick))
        context[f"needs.{name}.result"] = results[name]
    return results


def _verdict(completed: subprocess.CompletedProcess[str]) -> str:
    return "success" if completed.returncode == 0 else "failure"


@pytest.mark.parametrize("scope", ["product_or_mixed", "development_tooling"])
def test_reused_dev_push_skips_only_the_lanes_and_still_releases(ci_workflow: dict[str, Any], scope: str) -> None:
    jobs = ci_workflow["jobs"]
    dev = {"event": "push", "ref": "refs/heads/dev", "scope": scope}
    full, reused = (ci_outcome(jobs, **dev, reuse_run=run) for run in ("", QUEUE_RUN))
    e2e = "success" if scope == "product_or_mixed" else "skipped"
    for outcome in (full, reused):
        assert outcome["orchestrator"] == outcome["product"] == outcome["automatic-dev-release"] == "success"
        assert outcome["product-e2e-gate"] == e2e
    assert {name for name in full if full[name] != reused[name]} == {
        lane for lane in product_jobs.REUSABLE_LANES if full[lane] == "success"}
    # Without reuse the selection is what the scope alone always decided.
    assert {lane for lane in product_jobs.REUSABLE_LANES if full[lane] == "skipped"} == (
        set() if scope == "product_or_mixed" else set(product_jobs.PRODUCT_SCOPE_LANES))


@pytest.mark.parametrize(("event", "ref"), [
    ("merge_group", "refs/heads/gh-readonly-queue/dev/pr-2204-" + "a" * 40),
    ("pull_request", "refs/pull/2204/merge"),
    ("push", "refs/heads/main"),
    ("workflow_dispatch", "refs/heads/dev"),
])
@pytest.mark.parametrize("scope", ["product_or_mixed", "development_tooling"])
def test_nothing_enters_dev_on_a_reused_run(ci_workflow: dict[str, Any], event: str, ref: str, scope: str) -> None:
    """Only a dev push may look for a run, and a stray output cannot turn the required checks green."""
    jobs = ci_workflow["jobs"]
    condition = _named_step(jobs["change-scope"], REUSE_STEP)["if"]
    facts = {"github.event_name": event, "github.ref": ref, "github.run_attempt": "1"}
    assert not _actions_expression("${{ " + condition + " }}", facts)
    outcome = ci_outcome(jobs, event=event, ref=ref, scope=scope, reuse_run=QUEUE_RUN)
    assert outcome["orchestrator"] == outcome["product"] == "failure"
    assert outcome["product-e2e-gate"] == ("failure" if scope == "product_or_mixed" else "skipped")
    assert outcome["automatic-dev-release"] == "skipped"
    # The ordinary run of the same event executes everything its scope asks for.
    ordinary = ci_outcome(jobs, event=event, ref=ref, scope=scope, reuse_run="")
    assert ordinary["orchestrator"] == ordinary["product"] == "success"
    assert {name for name, result in ordinary.items() if result == "skipped"} == {"automatic-dev-release"} | (
        set() if scope == "product_or_mixed" else {*product_jobs.PRODUCT_SCOPE_LANES, "product-e2e-gate"})


@pytest.mark.parametrize(("outcome", "output", "reused"), [
    ("success", QUEUE_RUN, QUEUE_RUN), ("success", "", ""), ("skipped", "", ""), ("failure", "", ""),
    ("failure", QUEUE_RUN, ""), ("cancelled", QUEUE_RUN, ""),
])
@pytest.mark.parametrize("scope", ["product_or_mixed", "development_tooling"])
def test_dev_push_runs_everything_unless_the_proof_step_succeeded(
    ci_workflow: dict[str, Any], outcome: str, output: str, reused: str, scope: str,
) -> None:
    jobs = ci_workflow["jobs"]
    # A failed proof step must not fail change-scope: that would skip the lanes it should start.
    assert _named_step(jobs["change-scope"], REUSE_STEP)["continue-on-error"] is True
    published = _actions_expression(jobs["change-scope"]["outputs"]["reuse_run"], {
        "steps.reuse.outcome": outcome, "steps.reuse.outputs.reuse_run": output})
    assert published == reused
    results = ci_outcome(jobs, event="push", ref="refs/heads/dev", scope=scope, reuse_run=published)
    wanted = {ORCHESTRATOR_SHARD_JOB} if scope == "development_tooling" else set(product_jobs.REUSABLE_LANES)
    assert {lane for lane in product_jobs.REUSABLE_LANES if results[lane] == "success"} == (
        set() if reused else wanted)


@pytest.mark.parametrize(("scope_result", "reuse_run", "green"), [
    ("success", QUEUE_RUN, True), ("success", "", False),
    ("failure", QUEUE_RUN, False), ("skipped", "", False), ("cancelled", QUEUE_RUN, False),
])
def test_required_checks_fail_when_lanes_were_skipped_without_proof(
    ci_workflow: dict[str, Any], scope_result: str, reuse_run: str, green: bool,
) -> None:
    """GitHub counts a skipped required check as passed, so each gate must judge the skips itself."""
    results = ci_outcome(ci_workflow["jobs"], event="push", ref="refs/heads/dev", scope="product_or_mixed",
                         reuse_run=reuse_run, scope_result=scope_result, skipped=product_jobs.REUSABLE_LANES)
    assert [results[gate] for gate in GATES] == ["success" if green else "failure"] * len(GATES)
    assert results["automatic-dev-release"] == ("success" if green else "skipped")


@pytest.mark.parametrize(("attempt", "runs"), [("1", True), ("2", False)])
def test_rerunning_a_dev_push_runs_every_check(ci_workflow: dict[str, Any], attempt: str, runs: bool) -> None:
    condition = _named_step(ci_workflow["jobs"]["change-scope"], REUSE_STEP)["if"]
    facts = {"github.event_name": "push", "github.ref": "refs/heads/dev", "github.run_attempt": attempt}
    assert _actions_expression("${{ " + condition + " }}", facts) is runs


@pytest.mark.parametrize(("stub", "expected"), [
    ("echo 52049559613/1", "reuse_run=52049559613/1\n"),
    ("echo 'Merge queue CI not reused: x'; exit 1", ""),
    ("echo 52049559613/1; exit 1", ""),  # an answer with a failed exit is no answer
    ("echo 52049559613", ""),
    ("printf '1/1\nscope=development_tooling\n'", ""),
    ("true", ""),
    ("exit 124", ""),
])
def test_reuse_step_never_fails_and_only_records_a_proven_run(
    ci_workflow: dict[str, Any], tmp_path: Path, stub: str, expected: str,
) -> None:
    timeout = tmp_path / "timeout"
    timeout.write_text(f"#!/bin/sh\n{stub}\n")
    timeout.chmod(0o755)
    output, summary = tmp_path / "output", tmp_path / "summary"
    output.touch()
    script = _named_step(ci_workflow["jobs"]["change-scope"], REUSE_STEP)["run"]
    completed = subprocess.run(["bash", "-e", "-c", script], capture_output=True, text=True, check=False, env={
        "PATH": f"{tmp_path}:{os.environ['PATH']}", "GITHUB_OUTPUT": str(output),
        "GITHUB_STEP_SUMMARY": str(summary), "GITHUB_SHA": "a" * 40, "CI_SCOPE": "product_or_mixed"})
    assert completed.returncode == 0, completed.stderr
    assert output.read_text() == expected
    assert (QUEUE_RUN in summary.read_text()) is bool(expected)
    assert ("Every check runs." in summary.read_text()) is not bool(expected)


def test_reuse_is_decided_once_with_read_only_access(ci_workflow: dict[str, Any]) -> None:
    jobs = ci_workflow["jobs"]
    owners = [name for name, job in jobs.items() for step in job.get("steps", [])
              if "select-queue-ci" in str(step.get("run", ""))]
    assert owners == ["change-scope"]
    # The one write is the commit status that says whether the full checks ran.
    assert jobs["change-scope"]["permissions"] == {"contents": "read", "actions": "read", "statuses": "write"}
    assert "statuses" not in _named_step(jobs["change-scope"], REUSE_STEP)["run"]
    # YAML 1.1 reads the `on` key as true. A manual run takes no option that could narrow it.
    assert ci_workflow[True]["workflow_dispatch"] is None


def test_required_queue_jobs_are_the_whole_ci_matrix(ci_workflow: dict[str, Any]) -> None:
    """Derived from ci.yml, so a job or shard added there cannot be missed by the reuse rule."""
    names: dict[str, str] = {}
    for key, job in ci_workflow["jobs"].items():
        if key == "freeze-policy":
            names["freeze-policy / select"] = key
        elif job.get("strategy") == GATE_STRATEGY:
            assert key in GATES and "name" not in job
            names[key] = key
        elif "strategy" in job:
            matrix = job["strategy"]["matrix"]
            parts = matrix["part"] if "part" in matrix else [entry["shard"] for entry in matrix["include"]]
            names |= {f"{key} ({part})": key for part in parts}
        else:
            names[job.get("name", key)] = key
    full = product_jobs.expected_queue_jobs("product_or_mixed")
    assert full.keys() == names.keys()
    assert {name for name, result in full.items() if result != "success"} == {product_jobs.RELEASE_JOB}
    tooling = product_jobs.expected_queue_jobs("development_tooling")
    assert {name for name, result in tooling.items() if result == "skipped"} == {
        *product_jobs.PRODUCT_SCOPE_LANES, "product-e2e-gate", product_jobs.RELEASE_JOB}
    with pytest.raises(ValueError):
        product_jobs.expected_queue_jobs("")


@pytest.mark.parametrize("result", ["success", "failure", "cancelled"])
def test_reused_product_check_refuses_a_lane_that_ran(result: str) -> None:
    needs = make_sample_needs(lane_overrides={lane: {"result": "skipped"} for lane in REQUIRED_PRODUCT_LANES})
    needs["change-scope"]["outputs"]["reuse_run"] = QUEUE_RUN
    assert verify_product_lanes(needs, reuse_allowed=True) == (True, [])
    assert verify_product_lanes(needs)[0] is False
    needs["product-db"]["result"] = result
    ok, errors = verify_product_lanes(needs, reuse_allowed=True)
    assert not ok and "product-db" in errors[0]


# --- a task PR's first run is quick; the full checks need Re-run all jobs --------

LEVEL_STEP = "Decide between quick and full checks"
REPORT_STEP = "Report whether the full checks were requested"
FULL_CHECKS_STATUS = "full-checks-requested"
PULL = {"event": "pull_request", "ref": "refs/pull/2204/merge", "reuse_run": ""}
QUEUE = {"event": "merge_group", "ref": "refs/heads/gh-readonly-queue/dev/pr-2204-" + "a" * 40, "reuse_run": ""}
SCOPES = ("product_or_mixed", "development_tooling")
TASK_PR = {
    "EVENT_NAME": "pull_request", "BASE_REF": "dev", "HEAD_REF": "task/ODP-X-1",
    "HEAD_REPO": "alfloop-dev/odayplus", "GITHUB_REPOSITORY": "alfloop-dev/odayplus", "GITHUB_RUN_ATTEMPT": "1",
}


def reported_checks(jobs: dict[str, Any], results: dict[str, str], level: str) -> dict[str, str]:
    """The three gates under the names GitHub gives them.

    An unnamed job is listed by its id, a matrix run of it as `id (value)`, and
    a skipped one by its id again, because GitHub never expands its strategy.
    """
    checks = {}
    for gate in GATES:
        choice = re.fullmatch(r"\$\{\{ fromJSON\((.*)\) \}\}", jobs[gate]["strategy"]).group(1)
        strategy = json.loads(_actions_expression(
            "${{ " + choice + " }}", {"needs.change-scope.outputs.level": level}))
        values = [] if results[gate] == "skipped" else strategy.get("matrix", {}).get("level", [])
        checks |= {f"{gate} ({value})": results[gate] for value in values} or {gate: results[gate]}
    return checks


def may_enter_dev(checks: dict[str, str]) -> bool:
    """GitHub's rule: every required check is reported, and a skipped one counts as passed."""
    required = json.loads((ROOT / ".github/branch-protection/policy.json").read_text())["required_status_checks"]
    assert set(required) == {*GATES, "task-review-gate"}
    # The reviewer's gate is taken as passed: approval alone must never be enough.
    return all(checks.get(name) in ("success", "skipped", "neutral") for name in GATES)


def decide_level(jobs: dict[str, Any], tmp_path: Path, **facts: str) -> str:
    output = tmp_path / "level-output"
    output.write_text("")
    step = _named_step(jobs["change-scope"], LEVEL_STEP)
    completed = subprocess.run(["bash", "-e", "-c", step["run"]], capture_output=True, text=True, check=False, env={
        "PATH": os.environ["PATH"], "GITHUB_OUTPUT": str(output),
        "GITHUB_STEP_SUMMARY": str(tmp_path / "level-summary"), "HEAD_SHA": "a" * 40, **TASK_PR, **facts})
    assert completed.returncode == 0, completed.stderr
    name, _, value = output.read_text().strip().partition("=")
    assert name == "level"
    return value


@pytest.mark.parametrize("scope", SCOPES)
def test_quick_run_cannot_enter_dev_however_green(ci_workflow: dict[str, Any], scope: str) -> None:
    """Counterexample: everything a quick run starts passes, and the required checks are still missing."""
    jobs = ci_workflow["jobs"]
    quick = ci_outcome(jobs, **PULL, scope=scope, level="quick")
    checks = reported_checks(jobs, quick, "quick")
    # Green for the reviewer, but none of them under a required name.
    assert checks == {f"{gate} (full checks not run)": "success" for gate in GATES}
    assert not may_enter_dev(checks)
    full = ci_outcome(jobs, **PULL, scope=scope)
    assert may_enter_dev(reported_checks(jobs, full, "full"))
    assert reported_checks(jobs, full, "full").keys() == set(GATES)


@pytest.mark.parametrize("scope", SCOPES)
def test_quick_run_starts_only_the_listed_lanes(ci_workflow: dict[str, Any], scope: str) -> None:
    jobs = ci_workflow["jobs"]
    quick, full = (ci_outcome(jobs, **PULL, scope=scope, level=level) for level in ("quick", "full"))
    started = {lane for lane in product_jobs.REUSABLE_LANES if quick[lane] == "success"}
    assert started == ({"product-api-contract", "product-node"} if scope == "product_or_mixed" else set())
    assert {lane for lane in product_jobs.REUSABLE_LANES if full[lane] == "success"} == {ORCHESTRATOR_SHARD_JOB} | (
        set(product_jobs.PRODUCT_SCOPE_LANES) if scope == "product_or_mixed" else set())


@pytest.mark.parametrize("scope", SCOPES)
def test_full_checks_on_the_merge_group_never_depend_on_the_level(ci_workflow: dict[str, Any], scope: str) -> None:
    """A stray quick output holds the group: it renames the checks, it cannot pass them."""
    jobs = ci_workflow["jobs"]
    assert may_enter_dev(reported_checks(jobs, ci_outcome(jobs, **QUEUE, scope=scope), "full"))
    stray = ci_outcome(jobs, **QUEUE, scope=scope, level="quick")
    assert not may_enter_dev(reported_checks(jobs, stray, "quick"))


@pytest.mark.parametrize("level", ["quick", "full", ""])
@pytest.mark.parametrize("scope_result", ["failure", "cancelled", "skipped"])
@pytest.mark.parametrize("scope", [*SCOPES, ""])
def test_no_level_hides_a_change_scope_that_did_not_succeed(
    ci_workflow: dict[str, Any], level: str, scope_result: str, scope: str,
) -> None:
    jobs = ci_workflow["jobs"]
    results = ci_outcome(jobs, **PULL, scope=scope, scope_result=scope_result, level=level)
    assert results["orchestrator"] == results["product"] == "failure"
    assert not may_enter_dev(reported_checks(jobs, results, level))


@pytest.mark.parametrize("lane", ["product-api-contract", "product-node"])
@pytest.mark.parametrize("result", ["failure", "cancelled"])
def test_a_failed_quick_lane_turns_the_quick_check_red(
    ci_workflow: dict[str, Any], lane: str, result: str,
) -> None:
    jobs = ci_workflow["jobs"]
    results = ci_outcome(jobs, **PULL, scope="product_or_mixed", level="quick", lanes={lane: result})
    assert reported_checks(jobs, results, "quick")["product (full checks not run)"] == "failure"


@pytest.mark.parametrize(("lane", "gate"), [
    (ORCHESTRATOR_SHARD_JOB, "orchestrator"), *((lane, "product") for lane in REQUIRED_PRODUCT_LANES),
    *((lane, "product-e2e-gate") for lane in E2E_LANES),
])
@pytest.mark.parametrize("result", ["failure", "cancelled"])
def test_a_failed_full_lane_fails_its_required_check(
    ci_workflow: dict[str, Any], lane: str, gate: str, result: str,
) -> None:
    """The dispatcher returns a PR to its owner on exactly this: a failed check under its required name."""
    jobs = ci_workflow["jobs"]
    checks = reported_checks(
        jobs, ci_outcome(jobs, **PULL, scope="product_or_mixed", lanes={lane: result}), "full")
    assert {name for name, value in checks.items() if value != "success"} == {gate}
    assert checks[gate] == "failure" and not may_enter_dev(checks)


@pytest.mark.parametrize("scope", SCOPES)
def test_a_new_version_inherits_neither_the_result_nor_the_approval(
    ci_workflow: dict[str, Any], tmp_path: Path, scope: str,
) -> None:
    """Counterexample: approve and fully check one head, then push another."""
    jobs = ci_workflow["jobs"]
    by_head: dict[str, dict[str, str]] = {}

    def run(head: str, attempt: str) -> None:
        level = decide_level(jobs, tmp_path, HEAD_SHA=head, GITHUB_RUN_ATTEMPT=attempt)
        results = ci_outcome(jobs, **PULL, scope=scope, level=level)
        by_head.setdefault(head, {}).update(reported_checks(jobs, results, level))

    old, new = "a" * 40, "b" * 40
    run(old, "1")
    assert not may_enter_dev(by_head[old])
    run(old, "2")
    assert may_enter_dev(by_head[old])
    # A push is a new head and a new run, whose first attempt is quick again.
    run(new, "1")
    assert not may_enter_dev(by_head[new])
    run(new, "2")
    assert may_enter_dev(by_head[new])


@pytest.mark.parametrize(("facts", "level"), [
    pytest.param({}, "quick", id="first run of a task PR"),
    pytest.param({"GITHUB_RUN_ATTEMPT": "2"}, "full", id="re-run all jobs"),
    pytest.param({"GITHUB_RUN_ATTEMPT": ""}, "full", id="unknown attempt"),
    pytest.param({"EVENT_NAME": "merge_group", "BASE_REF": "", "HEAD_REF": "", "HEAD_REPO": ""}, "full", id="queue"),
    pytest.param({"EVENT_NAME": "merge_group"}, "full", id="queue with stray PR facts"),
    pytest.param({"EVENT_NAME": "push", "BASE_REF": "", "HEAD_REF": "", "HEAD_REPO": ""}, "full", id="push"),
    pytest.param({"EVENT_NAME": "workflow_dispatch", "BASE_REF": "", "HEAD_REF": ""}, "full", id="manual"),
    pytest.param({"BASE_REF": "main"}, "full", id="PR into main"),
    pytest.param({"HEAD_REF": "promote/dev-to-main"}, "full", id="PR without a task"),
    pytest.param({"HEAD_REF": "task/OPS-ARCHIVE-AUTO-COMMIT-20261231T000000Z"}, "full", id="archive, never reviewed"),
    pytest.param({"HEAD_REPO": "someone/odayplus"}, "full", id="fork, read-only token"),
])
def test_only_the_first_run_of_a_task_pr_is_quick(
    ci_workflow: dict[str, Any], tmp_path: Path, facts: dict[str, str], level: str,
) -> None:
    jobs = ci_workflow["jobs"]
    assert decide_level(jobs, tmp_path, **facts) == level
    assert ("full checks have not run" in (tmp_path / "level-summary").read_text()) is (level == "quick")
    step = _named_step(jobs["change-scope"], LEVEL_STEP)
    assert set(step) == {"name", "id", "env", "run"}
    assert step["env"] == {
        "EVENT_NAME": "${{ github.event_name }}", "BASE_REF": "${{ github.base_ref }}",
        "HEAD_REF": "${{ github.head_ref }}", "HEAD_REPO": "${{ github.event.pull_request.head.repo.full_name }}",
        "HEAD_SHA": "${{ github.event.pull_request.head.sha || github.sha }}",
    }
    assert jobs["change-scope"]["outputs"]["level"] == "${{ steps." + step["id"] + ".outputs.level }}"


@pytest.mark.parametrize(("facts", "state"), [
    pytest.param({"level": "quick", "event": "pull_request", "attempt": "1"}, "pending", id="quick"),
    pytest.param({"level": "full", "event": "pull_request", "attempt": "2"}, "success", id="rerun"),
    pytest.param({"level": "full", "event": "workflow_dispatch", "attempt": "1"}, "success", id="manual"),
    pytest.param({"level": "full", "event": "pull_request", "attempt": "1"}, None, id="PR that starts full"),
    pytest.param({"level": "full", "event": "merge_group", "attempt": "1"}, None, id="queue"),
    pytest.param({"level": "full", "event": "push", "attempt": "2"}, None, id="push"),
])
@pytest.mark.parametrize("api_works", [True, False])
def test_commit_status_says_whether_the_full_checks_were_requested(
    ci_workflow: dict[str, Any], tmp_path: Path, facts: dict[str, str], state: str | None, api_works: bool,
) -> None:
    step = _named_step(ci_workflow["jobs"]["change-scope"], REPORT_STEP)
    assert "continue-on-error" not in step
    reports = bool(_actions_expression("${{ " + step["if"] + " }}", {
        "steps.level.outputs.level": facts["level"], "github.event_name": facts["event"],
        "github.run_attempt": facts["attempt"]}))
    assert reports is (state is not None)
    if state is None:
        return
    assert step["env"]["HEAD_SHA"] == "${{ github.event.pull_request.head.sha || github.sha }}"
    calls = tmp_path / "calls"
    for name, body in (("gh", f'printf "%s\\n" "$*" >> {calls}\nexit {0 if api_works else 1}'), ("sleep", "")):
        (tmp_path / name).write_text(f"#!/bin/sh\n{body}\n")
        (tmp_path / name).chmod(0o755)
    completed = subprocess.run(["bash", "-e", "-c", step["run"]], capture_output=True, text=True, check=False, env={
        "PATH": f"{tmp_path}:{os.environ['PATH']}", "GITHUB_REPOSITORY": "alfloop-dev/odayplus", "HEAD_SHA": "a" * 40,
        "GITHUB_SERVER_URL": "https://github.com", "GITHUB_RUN_ID": "7", "LEVEL": facts["level"]})
    posted = calls.read_text().splitlines()
    assert len(posted) == (1 if api_works else 3) and len(set(posted)) == 1
    assert f"repos/alfloop-dev/odayplus/statuses/{'a' * 40}" in posted[0]
    assert f"context={FULL_CHECKS_STATUS}" in posted[0] and f"state={state}" in posted[0]
    # Without the pending status a quick run reads as an unexplained gap, so that
    # failure is a failure. A full run explains itself under the required names.
    assert (completed.returncode == 0) is (api_works or facts["level"] == "full"), completed.stderr


def test_no_required_check_has_the_status_name(ci_workflow: dict[str, Any]) -> None:
    policy = json.loads((ROOT / ".github/branch-protection/policy.json").read_text())
    assert FULL_CHECKS_STATUS not in policy["required_status_checks"]
    assert FULL_CHECKS_STATUS not in ci_workflow["jobs"]
    assert [name for name, job in ci_workflow["jobs"].items() for step in job.get("steps", [])
            if FULL_CHECKS_STATUS in str(step.get("run", ""))] == ["change-scope"]
