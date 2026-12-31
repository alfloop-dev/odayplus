"""The delivery-tooling suite runs as parallel shards behind one required check.

`.github/workflows/ci.yml` splits the former single `orchestrator` pytest step
into the `orchestrator-shard` matrix and keeps a job named `orchestrator` that
reports them. These tests read the workflow itself and hold that:

1. every shard keeps the runner contract of the former job (Ubuntu 24.04 pin,
   freeze-policy, the 15 minute ceiling, the sandbox setup) and the
   `not requires_live_env` filter;
2. replayed through pytest against the repository's real test file list, the
   shards select exactly what the former single command selected, and no file
   is selected by two shards;
3. the `orchestrator` job always reports, and its own verification script
   fails unless the shard matrix succeeded, so a failed, cancelled or skipped
   shard keeps both the required check and automatic-dev-release from passing.
"""

from __future__ import annotations

import json
import os
import re
import shlex
import subprocess
import sys
import tomllib
from copy import deepcopy
from pathlib import Path
from typing import Any

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[2]
CI_WORKFLOW_PATH = ROOT / ".github" / "workflows" / "ci.yml"
BRANCH_POLICY_PATH = ROOT / ".github" / "branch-protection" / "policy.json"

ORCHESTRATOR_CHECK = "orchestrator"
ORCHESTRATOR_SHARD_JOB = "orchestrator-shard"
ORCHESTRATOR_TEST_STEP = "Test orchestrator and infrastructure code"
SHARD_VERIFY_STEP = "Verify every orchestrator shard succeeded"
# The only two conditions the shards may carry: a dev push that proved a
# merge_group run already passed all of them, and the first run of a task PR,
# which reports quick checks under other names (see test_ci_product_parallel.py).
NOT_QUICK = "needs.change-scope.outputs.level != 'quick'"
SHARD_IF = "${{ needs.change-scope.outputs.reuse_run == '' && " + NOT_QUICK + " }}"
QUICK_IF = "needs.change-scope.outputs.level == 'quick'"
QUICK_ONLY = "${{ needs.change-scope.result == 'success' && needs.change-scope.outputs.level == 'quick' }}"
# A quick run gives each required check another name, so the required one stays
# missing. A `name:` could not do it: GitHub lists a skipped job by its raw text.
GATE_STRATEGY = (
    "${{ fromJSON(needs.change-scope.outputs.level == 'quick' "
    "&& '{\"matrix\":{\"level\":[\"full checks not run\"]}}' || '{\"fail-fast\":false}') }}"
)
REUSED_RUN = (
    "${{ github.event_name == 'push' && github.ref == 'refs/heads/dev' && needs.change-scope.result == 'success' "
    "&& needs.change-scope.outputs.reuse_run || '' }}"
)
GOVERNANCE_SHARD_CONDITION = "matrix.shard == 'rest'"
SANDBOX_STEP = "Install sandbox dependency"
# The one shard that drives a real browser, and the one step it alone runs.
CHROMIUM_SHARD_CONDITION = "matrix.shard == 'visual-audit-capture'"
CHROMIUM_STEP = "Install Chromium for the visual audit capture suite"
CHROMIUM_INSTALL_COMMAND = "npx playwright install --with-deps chromium"
VISUAL_AUDIT_CAPTURE_FILE = "tests/e2e/test_visual_audit_capture.py"
# The former single step was
#   uv run pytest -m "not requires_live_env" .orchestrator delivery_toolchain \
#     scripts tests/tooling infra tests/e2e/test_acceptance_coverage.py
# Its marker filter and selection roots are the contract the shards must equal.
MARKER_FILTER = ["-m", "not requires_live_env"]
ORCHESTRATOR_SELECTION = (
    ".orchestrator",
    "delivery_toolchain",
    "scripts",
    "tests/tooling",
    "infra",
    "tests/e2e/test_acceptance_coverage.py",
    "tests/e2e/test_live_business_journeys.py",
    "tests/e2e/test_live_journey_evidence_coverage.py",
    VISUAL_AUDIT_CAPTURE_FILE,
)
MAX_SHARD_TIMEOUT_MINUTES = 15
MATRIX_REFERENCE = re.compile(r"\$\{\{\s*matrix\.([A-Za-z0-9_-]+)\s*\}\}")


def load_ci_workflow() -> dict[str, Any]:
    data = yaml.safe_load(CI_WORKFLOW_PATH.read_text(encoding="utf-8"))
    assert isinstance(data, dict), "ci.yml must parse to a mapping"
    return data


def matrix_entries(job: dict[str, Any]) -> list[dict[str, Any]]:
    """The runs a job's matrix expands to; a job without a matrix runs once."""
    matrix = (job.get("strategy") or {}).get("matrix")
    if matrix is None:
        return [{}]
    assert set(matrix) == {"include"}, (
        f"shard matrices list their runs under `include` only; other axes multiply them: {sorted(matrix)}"
    )
    entries = matrix["include"]
    assert isinstance(entries, list) and entries, "matrix include must list at least one run"
    return entries


def expand_matrix_run(script: str, entry: dict[str, Any]) -> str:
    """Substitute each `${{ matrix.<key> }}` the way the runner does for one run."""

    def value(match: re.Match[str]) -> str:
        key = match.group(1)
        assert key in entry, f"matrix run {entry} has no value for matrix.{key}"
        return str(entry[key])

    expanded = MATRIX_REFERENCE.sub(value, script)
    assert "${{" not in expanded, f"unexpanded expression left in {expanded!r}"
    return expanded


def job_pytest_runs(jobs: dict[str, Any], job_id: str, step_name: str | None = None) -> dict[str, str]:
    """Map each matrix run of a job to the one `uv run pytest` line it executes."""
    job = jobs[job_id]
    steps = [
        step
        for step in job.get("steps", [])
        if "uv run pytest" in str(step.get("run", "")) and (step_name is None or step.get("name") == step_name)
    ]
    assert len(steps) == 1, f"{job_id}: expected exactly one pytest step, found {len(steps)}"
    script = str(steps[0]["run"]).strip()
    assert "\n" not in script, f"{job_id}: the pytest step must be one command line: {script!r}"
    runs: dict[str, str] = {}
    for index, entry in enumerate(matrix_entries(job)):
        name = str(entry.get("shard", index))
        assert name not in runs, f"{job_id}: shard name {name!r} is repeated"
        runs[name] = expand_matrix_run(script, entry)
    return runs


def orchestrator_shard_argvs(jobs: dict[str, Any]) -> dict[str, list[str]]:
    """Map each orchestrator shard to the pytest arguments its runner executes."""
    argvs = {}
    for shard, line in job_pytest_runs(jobs, ORCHESTRATOR_SHARD_JOB, ORCHESTRATOR_TEST_STEP).items():
        tokens = shlex.split(line)
        assert tokens[:3] == ["uv", "run", "pytest"], f"{shard}: not a `uv run pytest` line: {line!r}"
        argvs[shard] = tokens[3:]
    return argvs


def _named_step(job: dict[str, Any], name: str) -> dict[str, Any]:
    step, = [step for step in job.get("steps", []) if step.get("name") == name]
    return step


# --- shard runner contract -----------------------------------------------------


@pytest.fixture(scope="module")
def ci_workflow() -> dict[str, Any]:
    return load_ci_workflow()


def test_orchestrator_tests_run_in_at_least_three_bounded_shards(ci_workflow: dict[str, Any]) -> None:
    job = ci_workflow["jobs"][ORCHESTRATOR_SHARD_JOB]
    argvs = orchestrator_shard_argvs(ci_workflow["jobs"])
    assert len(argvs) >= 3
    timeout = job.get("timeout-minutes")
    assert isinstance(timeout, int) and 0 < timeout <= MAX_SHARD_TIMEOUT_MINUTES
    # Every shard reports its own result rather than being cancelled by a sibling.
    assert job["strategy"].get("fail-fast") is False
    assert job.get("if") == SHARD_IF, "another shard condition could skip tooling tests"
    assert job.get("continue-on-error", False) is False


def test_every_shard_keeps_the_former_runner_contract(ci_workflow: dict[str, Any]) -> None:
    jobs = ci_workflow["jobs"]
    job = jobs[ORCHESTRATOR_SHARD_JOB]
    assert job.get("runs-on") == "ubuntu-24.04"
    assert job.get("needs") == ["freeze-policy", "change-scope"]
    assert job["env"]["ODP_FROZEN_REVIEW_PATH"] == "${{ needs.freeze-policy.outputs.path }}"
    shards = set(orchestrator_shard_argvs(jobs))
    # Steps without a condition run in every shard: the protected checkout, the
    # Bubblewrap setup and the test step among them.
    unconditional = {step.get("name") or step.get("uses") for step in job["steps"] if "if" not in step}
    for required in (
        "Require sparse-capable Git before checkout",
        "actions/checkout@v4",
        "Prove protected path stayed out of checkout",
        "Install dependencies",
        SANDBOX_STEP,
        ORCHESTRATOR_TEST_STEP,
    ):
        assert required in unconditional, f"{required!r} must run in every shard"
    for name in (SANDBOX_STEP, ORCHESTRATOR_TEST_STEP):
        assert _named_step(job, name).get("continue-on-error", False) is False
    # Repository-wide checks read the tree rather than a test file, so one
    # existing shard owns them. The Chromium install is the single exception:
    # that exact step, for that exact shard. No other condition is accepted.
    browser_steps = [step for step in job["steps"] if step.get("name") == CHROMIUM_STEP]
    assert browser_steps == [
        {"name": CHROMIUM_STEP, "if": CHROMIUM_SHARD_CONDITION, "run": CHROMIUM_INSTALL_COMMAND}
    ]
    assert orchestrator_shard_argvs(jobs).get(CHROMIUM_SHARD_CONDITION.split("'")[1]) == [
        *MARKER_FILTER, VISUAL_AUDIT_CAPTURE_FILE,
    ]
    order = [step.get("name") for step in job["steps"]]
    assert order.index("Install dependencies") < order.index(CHROMIUM_STEP) < order.index(ORCHESTRATOR_TEST_STEP)
    conditions = {step.get("if") for step in job["steps"] if "if" in step and step.get("name") != CHROMIUM_STEP}
    assert conditions == {GOVERNANCE_SHARD_CONDITION}
    assert GOVERNANCE_SHARD_CONDITION.split("'")[1] in shards
    governed = [step.get("name") for step in job["steps"] if step.get("if") == GOVERNANCE_SHARD_CONDITION]
    assert "Enforce product and development code boundaries" in governed
    assert "Lint orchestrator and infrastructure code" in governed


@pytest.mark.parametrize("damage", [
    "install dropped", "install moved to another shard", "install unconditional", "install softened",
    "install replaced", "install repeated", "install after the tests",
    "browser condition on another step", "unknown condition on another step", "test step conditional",
    "capture file moved to another shard",
])
def test_runner_contract_rejects_any_other_condition(ci_workflow: dict[str, Any], damage: str) -> None:
    """Only the Chromium step may carry the browser shard's condition, exactly as written."""
    workflow = deepcopy(ci_workflow)
    job = workflow["jobs"][ORCHESTRATOR_SHARD_JOB]
    steps = job["steps"]
    install = _named_step(job, CHROMIUM_STEP)
    if damage == "install dropped":
        steps.remove(install)
    elif damage == "install moved to another shard":
        install["if"] = GOVERNANCE_SHARD_CONDITION
    elif damage == "install unconditional":
        install.pop("if")
    elif damage == "install softened":
        install["continue-on-error"] = True
    elif damage == "install replaced":
        install["run"] = f"echo {CHROMIUM_INSTALL_COMMAND}"
    elif damage == "install repeated":
        steps.insert(steps.index(install), deepcopy(install))
    elif damage == "install after the tests":
        steps.remove(install)
        steps.append(install)
    elif damage == "browser condition on another step":
        _named_step(job, "Lint orchestrator and infrastructure code")["if"] = CHROMIUM_SHARD_CONDITION
    elif damage == "unknown condition on another step":
        _named_step(job, "Check config wiring")["if"] = "matrix.shard == 'tooling'"
    elif damage == "test step conditional":
        _named_step(job, ORCHESTRATOR_TEST_STEP)["if"] = CHROMIUM_SHARD_CONDITION
    else:
        for entry in job["strategy"]["matrix"]["include"]:
            if entry["shard"] == "visual-audit-capture":
                entry["shard"] = "browser"
    with pytest.raises(AssertionError):
        test_every_shard_keeps_the_former_runner_contract(workflow)


def test_every_shard_keeps_the_live_environment_filter(ci_workflow: dict[str, Any]) -> None:
    for shard, argv in orchestrator_shard_argvs(ci_workflow["jobs"]).items():
        assert argv[:2] == MARKER_FILTER, f"{shard}: {argv}"
        rest = argv[2:]
        for narrowing in ("-m", "-k", "--deselect", "--lf", "--last-failed", "-x", "--exitfirst"):
            assert narrowing not in rest, f"{shard} narrows its selection with {narrowing}: {argv}"
        assert not any(arg.startswith(("--deselect=", "-k=", "--maxfail")) for arg in rest), f"{shard}: {argv}"


# --- selection: exact cover, no repeat ------------------------------------------


def _synthetic_pytest_config() -> str:
    """The repository's own file-matching rules, without plugins or addopts."""
    options = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))["tool"]["pytest"]["ini_options"]
    return (
        "[pytest]\n"
        f"python_files = {' '.join(options['python_files'])}\n"
        f"norecursedirs = {' '.join(options['norecursedirs'])}\n"
    )


@pytest.fixture(scope="module")
def synthetic_selection_tree(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """Every tracked candidate test file under the selection roots, each one trivial case.

    The real file list keeps the selection faithful; replacing every body with a
    single passing case keeps collection independent of what the files import.
    """
    tracked = subprocess.run(
        ["git", "ls-files", "-z", "--", *ORCHESTRATOR_SELECTION],
        cwd=ROOT, capture_output=True, text=True, check=True,
    ).stdout.split("\0")
    tree = tmp_path_factory.mktemp("orchestrator-selection")
    (tree / "pytest.ini").write_text(_synthetic_pytest_config(), encoding="utf-8")
    created = 0
    for relative in filter(None, tracked):
        if not relative.endswith(".py") or not Path(relative).name.startswith("test_"):
            continue
        target = tree / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text("def test_selected():\n    pass\n", encoding="utf-8")
        created += 1
    assert created, "no candidate test files found under the selection roots"
    for root in ORCHESTRATOR_SELECTION:
        assert (tree / root).exists(), f"selection root {root} has no tracked test file"
    return tree


def collected_files(tree: Path, pytest_args: list[str]) -> list[str]:
    """Replay one argument vector through pytest and list the files it selects."""
    env = {key: value for key, value in os.environ.items() if key != "PYTEST_ADDOPTS"}
    result = subprocess.run(
        [sys.executable, "-m", "pytest", "--collect-only", "-q", "-p", "no:cacheprovider",
         "--import-mode=importlib", *pytest_args],
        cwd=tree, env=env, capture_output=True, text=True, check=False,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    files = [line.split("::", 1)[0] for line in result.stdout.splitlines() if "::" in line]
    # One trivial case per file: a file selected twice in one run would show here.
    assert len(files) == len(set(files)), f"a file was collected twice by {pytest_args}"
    return sorted(files)


def shard_selection_errors(jobs: dict[str, Any], tree: Path) -> list[str]:
    """Every way the shards differ from the former single selection."""
    expected = set(collected_files(tree, [*MARKER_FILTER, *ORCHESTRATOR_SELECTION]))
    selected = {shard: collected_files(tree, argv) for shard, argv in orchestrator_shard_argvs(jobs).items()}
    errors = []
    owners: dict[str, list[str]] = {}
    for shard, files in selected.items():
        if not files:
            errors.append(f"{shard}: selects no test file")
        for path in files:
            owners.setdefault(path, []).append(shard)
    errors.extend(f"{path}: selected by {shards}" for path, shards in sorted(owners.items()) if len(shards) > 1)
    errors.extend(f"{path}: selected by no shard" for path in sorted(expected - set(owners)))
    errors.extend(f"{path}: outside the former selection" for path in sorted(set(owners) - expected))
    return errors


def test_shards_select_every_former_file_exactly_once(
    ci_workflow: dict[str, Any], synthetic_selection_tree: Path,
) -> None:
    assert shard_selection_errors(ci_workflow["jobs"], synthetic_selection_tree) == []


def test_the_largest_files_run_alone(ci_workflow: dict[str, Any], synthetic_selection_tree: Path) -> None:
    """The measured-largest files are not queued behind the rest of the suite."""
    argvs = orchestrator_shard_argvs(ci_workflow["jobs"])
    alone = {}
    for shard, argv in argvs.items():
        files = collected_files(synthetic_selection_tree, argv)
        if len(files) == 1:
            alone[files[0]] = shard
    for path in (
        ".orchestrator/test_supervisor.py",
        ".orchestrator/test_worker_failure_policy.py",
        ".orchestrator/test_dispatch_policy.py",
        ".orchestrator/test_watch_events.py",
        "scripts/test_ai_status.py",
        "tests/e2e/test_live_business_journeys.py",
        "tests/e2e/test_live_journey_evidence_coverage.py",
        VISUAL_AUDIT_CAPTURE_FILE,
    ):
        assert path in alone, f"{path} must have a shard of its own"


def _rest_entry(jobs: dict[str, Any]) -> dict[str, Any]:
    entry, = [e for e in jobs[ORCHESTRATOR_SHARD_JOB]["strategy"]["matrix"]["include"] if e["shard"] == "rest"]
    return entry


def _drop_first_ignore(jobs: dict[str, Any]) -> None:
    entry = _rest_entry(jobs)
    first = next(token for token in entry["tests"].split() if token.startswith("--ignore="))
    entry["tests"] = entry["tests"].replace(first + " ", "", 1)


def _drop_shard(jobs: dict[str, Any]) -> None:
    include = jobs[ORCHESTRATOR_SHARD_JOB]["strategy"]["matrix"]["include"]
    include.remove(next(e for e in include if e["shard"] != "rest"))


def _drop_root(jobs: dict[str, Any]) -> None:
    entry = _rest_entry(jobs)
    entry["tests"] = entry["tests"].replace(" infra ", " ", 1)


def _repeat_file(jobs: dict[str, Any]) -> None:
    include = jobs[ORCHESTRATOR_SHARD_JOB]["strategy"]["matrix"]["include"]
    include[0]["tests"] += " .orchestrator/test_common.py"


def _widen(jobs: dict[str, Any]) -> None:
    _rest_entry(jobs)["tests"] += " tests/unit"


@pytest.mark.parametrize(("label", "mutate", "expected"), [
    ("ignore dropped, a large file runs twice", _drop_first_ignore, "selected by ["),
    ("shard removed, its file never runs", _drop_shard, "selected by no shard"),
    ("root dropped, infra never runs", _drop_root, "infra/"),
    ("file listed in a second shard", _repeat_file, ".orchestrator/test_common.py: selected by ["),
    ("selection widened past the former roots", _widen, "outside the former selection"),
])
def test_shard_selection_rejects_repeat_or_omission(
    ci_workflow: dict[str, Any], synthetic_selection_tree: Path, label: str, mutate: Any, expected: str,
) -> None:
    jobs = deepcopy(ci_workflow["jobs"])
    if mutate is _widen:
        (synthetic_selection_tree / "tests" / "unit").mkdir(parents=True, exist_ok=True)
        (synthetic_selection_tree / "tests" / "unit" / "test_product_unit.py").write_text(
            "def test_selected():\n    pass\n", encoding="utf-8")
    try:
        mutate(jobs)
        errors = shard_selection_errors(jobs, synthetic_selection_tree)
    finally:
        (synthetic_selection_tree / "tests" / "unit" / "test_product_unit.py").unlink(missing_ok=True)
    assert any(expected in error for error in errors), (label, errors)


@pytest.mark.parametrize("damage", ["filter dropped", "filter widened", "narrowed with -k"])
def test_shard_filter_check_rejects_a_changed_filter(ci_workflow: dict[str, Any], damage: str) -> None:
    workflow = deepcopy(ci_workflow)
    step = _named_step(workflow["jobs"][ORCHESTRATOR_SHARD_JOB], ORCHESTRATOR_TEST_STEP)
    if damage == "filter dropped":
        step["run"] = step["run"].replace('-m "not requires_live_env" ', "")
    elif damage == "filter widened":
        step["run"] = step["run"].replace("not requires_live_env", "requires_live_env or not requires_live_env")
    else:
        step["run"] += " -k supervisor"
    with pytest.raises(AssertionError):
        test_every_shard_keeps_the_live_environment_filter(workflow)


# --- the required check reports the shards --------------------------------------


def test_orchestrator_check_always_reports_the_shards(ci_workflow: dict[str, Any]) -> None:
    jobs = ci_workflow["jobs"]
    check = jobs[ORCHESTRATOR_CHECK]
    # A skipped required job counts as passing, so this job may never be skipped.
    assert check.get("if") == "always()"
    assert check.get("needs") == ["freeze-policy", "change-scope", ORCHESTRATOR_SHARD_JOB]
    assert check.get("continue-on-error", False) is False
    assert "name" not in check and check.get("strategy") == GATE_STRATEGY, (
        "the required check must be one job, under its own name except in a quick run")
    timeout = check.get("timeout-minutes")
    assert isinstance(timeout, int) and 0 < timeout <= MAX_SHARD_TIMEOUT_MINUTES
    verify = _named_step(check, SHARD_VERIFY_STEP)
    assert verify.get("env") == {
        "SHARD_RESULT": f"${{{{ needs.{ORCHESTRATOR_SHARD_JOB}.result }}}}", "REUSED_RUN": REUSED_RUN,
        "QUICK_ONLY": QUICK_ONLY,
    }
    assert set(verify) == {"name", "env", "run"}, "the verification may not be skipped or softened"
    assert check["steps"][-1] is verify, "nothing may run after the verdict"
    # No step of the check job runs tests; the shards are the only test owner.
    assert not any("pytest" in str(step.get("run", "")) for step in check["steps"])


def _run_verify(
    script: str, result: str | None, reused: str = "", quick: str = "false",
) -> subprocess.CompletedProcess[str]:
    env = {key: value for key, value in os.environ.items() if key != "SHARD_RESULT"} | {
        "REUSED_RUN": reused, "QUICK_ONLY": quick}
    if result is not None:
        env["SHARD_RESULT"] = result
    # GitHub runs a `run:` block with `bash -e {0}`.
    return subprocess.run(["bash", "-e", "-c", script], env=env, capture_output=True, text=True, check=False)


@pytest.mark.parametrize(("shard_result", "passes"), [
    ("success", True),
    ("failure", False),
    ("cancelled", False),
    ("skipped", False),
    ("", False),
    (None, False),
    ("Success", False),
])
def test_orchestrator_check_fails_unless_every_shard_succeeded(
    ci_workflow: dict[str, Any], shard_result: str | None, passes: bool,
) -> None:
    """Execute the check's own verdict script for every matrix result GitHub reports."""
    script = _named_step(ci_workflow["jobs"][ORCHESTRATOR_CHECK], SHARD_VERIFY_STEP)["run"]
    completed = _run_verify(script, shard_result)
    assert (completed.returncode == 0) is passes, completed.stdout + completed.stderr
    if not passes:
        assert "::error::" in completed.stdout


@pytest.mark.parametrize("shard_result", ["skipped", "success", "failure", "cancelled", "", None])
def test_reused_run_only_replaces_shards_that_were_all_skipped(
    ci_workflow: dict[str, Any], shard_result: str | None,
) -> None:
    script = _named_step(ci_workflow["jobs"][ORCHESTRATOR_CHECK], SHARD_VERIFY_STEP)["run"]
    completed = _run_verify(script, shard_result, reused="52049559613/1")
    assert (completed.returncode == 0) is (shard_result == "skipped"), completed.stdout + completed.stderr
    assert "merge_group run 52049559613/1" in completed.stdout


@pytest.mark.parametrize("shard_result", ["skipped", "success", "failure", "cancelled", "", None])
def test_quick_run_accepts_only_shards_that_were_all_skipped(
    ci_workflow: dict[str, Any], shard_result: str | None,
) -> None:
    script = _named_step(ci_workflow["jobs"][ORCHESTRATOR_CHECK], SHARD_VERIFY_STEP)["run"]
    completed = _run_verify(script, shard_result, quick="true")
    assert (completed.returncode == 0) is (shard_result == "skipped"), completed.stdout + completed.stderr
    assert "full checks have not run" in completed.stdout


# A quick run repeats these checks of a full lane, in the orchestrator check itself.
QUICK_CHECK_OWNERS = {
    "Enforce product and development code boundaries": ORCHESTRATOR_SHARD_JOB,
    "Refuse bounded scores that default to perfect": ORCHESTRATOR_SHARD_JOB,
    "Check set-valued requirements against their member lists": ORCHESTRATOR_SHARD_JOB,
    "Check governed vocabularies for drift and new forks": ORCHESTRATOR_SHARD_JOB,
    "Lint orchestrator and infrastructure code": ORCHESTRATOR_SHARD_JOB,
    "Check config wiring": ORCHESTRATOR_SHARD_JOB,
    "Lint product code": "product-lint-unit",
}
QUICK_SETUP_STEPS = ["Install uv", "Set up Python", "Install Python dependencies", "Prepare local config"]


def assert_quick_checks_are_the_full_lanes_own(jobs: dict[str, Any]) -> None:
    steps = jobs[ORCHESTRATOR_CHECK]["steps"]
    # Preflight, checkout and denial proof come first and the verdict last, in every run.
    assert [step.get("name") for step in steps[3:-1]] == [*QUICK_SETUP_STEPS, *QUICK_CHECK_OWNERS]
    for step in steps[3:-1]:
        assert step.get("if") == QUICK_IF, f"{step['name']}: a full run leaves this to its own lane"
        assert set(step) <= {"name", "if", "uses", "with", "run"}, f"{step['name']}: softened or overridden"
    assert "if" not in steps[-1]
    for name, owner in QUICK_CHECK_OWNERS.items():
        assert _named_step(jobs[ORCHESTRATOR_CHECK], name)["run"] == _named_step(jobs[owner], name)["run"], name
    assert {step["name"] for step in jobs[ORCHESTRATOR_SHARD_JOB]["steps"]
            if step.get("if") == GOVERNANCE_SHARD_CONDITION} < set(QUICK_CHECK_OWNERS)


def test_quick_checks_are_the_full_lanes_own(ci_workflow: dict[str, Any]) -> None:
    assert_quick_checks_are_the_full_lanes_own(ci_workflow["jobs"])


@pytest.mark.parametrize("damage", ["dropped", "changed", "softened", "in every run", "left out of the full lane"])
def test_quick_checks_reject_each_weakening(ci_workflow: dict[str, Any], damage: str) -> None:
    jobs = deepcopy(ci_workflow["jobs"])
    step = _named_step(jobs[ORCHESTRATOR_CHECK], "Check config wiring")
    if damage == "dropped":
        jobs[ORCHESTRATOR_CHECK]["steps"].remove(step)
    elif damage == "changed":
        step["run"] = "true"
    elif damage == "softened":
        step["continue-on-error"] = True
    elif damage == "in every run":
        step.pop("if")
    else:
        full = jobs[ORCHESTRATOR_SHARD_JOB]
        full["steps"].remove(_named_step(full, "Check config wiring"))
    with pytest.raises((AssertionError, ValueError)):
        assert_quick_checks_are_the_full_lanes_own(jobs)


def test_required_check_and_release_gate_keep_their_names(ci_workflow: dict[str, Any]) -> None:
    jobs = ci_workflow["jobs"]
    release = jobs["automatic-dev-release"]
    assert ORCHESTRATOR_CHECK in release["needs"]
    assert ORCHESTRATOR_SHARD_JOB not in release["needs"]
    conjuncts = [part.strip() for part in re.sub(r"^\$\{\{|\}\}$", "", release["if"].strip()).split("&&")]
    # The release waits for a successful check; a failed check (any shard not
    # success) or a skipped one does not satisfy this conjunct.
    assert f"needs.{ORCHESTRATOR_CHECK}.result == 'success'" in conjuncts
    policy = json.loads(BRANCH_POLICY_PATH.read_text(encoding="utf-8"))
    assert ORCHESTRATOR_CHECK in policy["required_status_checks"]
    assert not any(check.startswith(ORCHESTRATOR_SHARD_JOB) for check in policy["required_status_checks"])


@pytest.mark.parametrize("damage", [
    "condition dropped", "shards not awaited", "verdict softened", "verdict tolerates skip", "verdict skipped",
])
def test_orchestrator_check_rejects_each_weakening(ci_workflow: dict[str, Any], damage: str) -> None:
    workflow = deepcopy(ci_workflow)
    check = workflow["jobs"][ORCHESTRATOR_CHECK]
    verify = _named_step(check, SHARD_VERIFY_STEP)
    if damage == "condition dropped":
        check.pop("if")
    elif damage == "shards not awaited":
        check["needs"] = ["freeze-policy"]
    elif damage == "verdict softened":
        verify["continue-on-error"] = True
    elif damage == "verdict tolerates skip":
        verify["run"] = verify["run"].replace('!= "$expected" ]', '!= "$expected" ] && [ "$SHARD_RESULT" != skipped ]')
        assert _run_verify(verify["run"], "skipped").returncode == 0
        with pytest.raises(AssertionError):
            test_orchestrator_check_fails_unless_every_shard_succeeded(workflow, "skipped", False)
        return
    else:
        verify["if"] = "false"
    with pytest.raises(AssertionError):
        test_orchestrator_check_always_reports_the_shards(workflow)
