"""Runtime Release artifact and single-entrypoint contract.

The release workflow is intentionally the only deployment workflow. These tests
derive the expected receipt set from the deploy script and assert that the
workflow publishes only redacted validation reports, never raw Cloud Run
descriptions containing environment or secret selectors.
"""

from __future__ import annotations

import importlib.util
import json
import os
import re
import subprocess
import sys
from dataclasses import dataclass, field
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[2]
WORKFLOW_DIR = ROOT / ".github/workflows"
RELEASE_WORKFLOW = WORKFLOW_DIR / "deploy-dev.yml"

if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from delivery_toolchain.release.check_release_environment import (  # noqa: E402
    REQUIRED_VARIABLES,
    VPC_BINDING_MODES,
    VPC_BINDING_VARIABLES,
    declared_variables,
)

# Which GitHub environment each job binds to, and why it is that one.
#
# `staging` and `production` both carry `required_reviewers`. Binding the build
# phase to them would demand a human deploy approval before the build that
# produces the manifest that approval is granted against -- which is the
# circular dependency this workflow exists to remove, re-entered through the
# approval gate instead of the lease. The build therefore binds to a
# build-scoped twin: same variables, no deployment approval.
BUILD_ENVIRONMENT = "${{ inputs.environment }}-build"
DEPLOY_ENVIRONMENT = "${{ inputs.environment }}"

JOB_ENVIRONMENT_BINDINGS = {
    "build": (BUILD_ENVIRONMENT, "build"),
    "admission": (DEPLOY_ENVIRONMENT, "admission"),
    "deploy": (DEPLOY_ENVIRONMENT, "deploy"),
    "staging_closeout": ("staging", "staging"),
    "staging_retained_cleanup": ("staging", "staging"),
}

# The one job that must stay unbound: binding it would put a deploy approval in
# front of plain input validation, and a run that is going to be refused for a
# malformed SHA should not spend a reviewer's attention first.
UNBOUND_JOB = "release_phase"

BINDING_GATE_SCRIPT = "delivery_toolchain/release/check_release_environment.py"


def _release_jobs() -> dict:
    return yaml.safe_load(RELEASE_WORKFLOW.read_text(encoding="utf-8"))["jobs"]


def _job_steps(job: dict) -> list[dict]:
    return [step for step in job.get("steps", []) if isinstance(step, dict)]


def _binding_gate_index(job: dict) -> int:
    """Index of the step that proves this job's environment variables resolved."""

    return next(
        index
        for index, step in enumerate(_job_steps(job))
        if BINDING_GATE_SCRIPT in str(step.get("run", ""))
    )
DEPLOY_SCRIPT = ROOT / "product_ops/deployment/deploy_cloud_run_waji.sh"
VALIDATOR_PATH = ROOT / "product_ops/deployment/validate_cloud_run_live_deployment.py"

DEPLOYMENT_REPORT_DIR = ".odp_data/deployment"

# The raw gcloud dumps `capture_job_proof` / `capture_latest_execution` leave
# beside the receipts. Uploading any of them would publish the deployed
# environment and its secret selectors.
UNREDACTED_RECEIPT_SUFFIXES = ("-job.json", "-execution.json", "-execution-list.json")

# Runtime Release names its remote proof after the run, so the upload path has
# to carry the same expansion the checker step used. Only run-scoped context is
# allowed in: an expression that can be steered by workflow input or event
# payload would put path selection back outside review.
ALLOWED_PATH_EXPRESSIONS = ("github.run_id",)

# `${GITHUB_RUN_ID}` in a shell `run:` block and `${{ github.run_id }}` in a
# `with:` value are the same number at runtime; compare them as one token.
_RUN_ID_FORMS = ("${{ github.run_id }}", "${GITHUB_RUN_ID}", "$GITHUB_RUN_ID")
_RUN_ID_TOKEN = "<run-id>"


@dataclass(frozen=True)
class DeployWorkflow:
    """One environment's deploy workflow and the shape its artifact must have."""

    label: str
    filename: str
    workflow_name: str
    job_id: str
    artifact_name: str
    # Report trees outside `.odp_data/deployment` this environment may publish.
    # Each entry still has to be justified file-by-file by a `--output` in the
    # workflow's own steps (see the workflow-written-reports test), so this only
    # widens *where* a justified report may live, never *what* may be uploaded.
    extra_report_roots: tuple[str, ...] = field(default=())

    @property
    def path(self) -> Path:
        return WORKFLOW_DIR / self.filename

    @property
    def allowed_roots(self) -> tuple[str, ...]:
        return (f"{DEPLOYMENT_REPORT_DIR}/", *self.extra_report_roots)

    def __str__(self) -> str:  # readable parametrised test ids
        return self.label


DEPLOY_WORKFLOWS = (
    DeployWorkflow(
        label="runtime",
        filename="deploy-dev.yml",
        workflow_name="Runtime Release",
        job_id="deploy",
        artifact_name="runtime-release-${{ inputs.environment }}-validation",
        extra_report_roots=(
            ".odp_data/remote-staging-proof/",
            ".odp_data/staging-lifecycle/",
        ),
    ),
)

_spec = importlib.util.spec_from_file_location("odp_deploy_contract_validator", VALIDATOR_PATH)
assert _spec and _spec.loader
validator = importlib.util.module_from_spec(_spec)
sys.modules[_spec.name] = validator
_spec.loader.exec_module(validator)


def _deploy_script_text() -> str:
    return DEPLOY_SCRIPT.read_text(encoding="utf-8")


def _job_report_dir() -> str:
    """`JOB_REPORT_DIR`'s default, read out of the deploy script."""

    match = re.search(
        r'^JOB_REPORT_DIR="\$\{JOB_REPORT_DIR:-([^"}]+)\}"$',
        _deploy_script_text(),
        flags=re.MULTILINE,
    )
    assert match, "deploy script no longer declares a default JOB_REPORT_DIR"
    return match.group(1)


def _captured_job_kinds() -> tuple[str, ...]:
    """Every Cloud Run Job kind the deploy script proves, in call order.

    `execute_job` ends in `capture_job_proof`, which writes
    `${JOB_REPORT_DIR}/${kind}-validation.json`. So the literal kinds passed at
    the call sites are exactly the receipts a green deploy produces.
    """

    kinds = tuple(
        dict.fromkeys(
            re.findall(r'^\s*execute_job "([a-z]+)"', _deploy_script_text(), flags=re.MULTILINE)
        )
    )
    assert kinds, "deploy script no longer calls execute_job with literal job kinds"
    return kinds


def _top_level_report_defaults() -> dict[str, str]:
    """`NAME="${NAME:-.odp_data/deployment/...}"` defaults, keyed by shell var."""

    return {
        name: path
        for name, path in re.findall(
            r'^([A-Z0-9_]+)="\$\{\1:-(' + re.escape(DEPLOYMENT_REPORT_DIR) + r'/[^"}/]+\.json)\}"$',
            _deploy_script_text(),
            flags=re.MULTILINE,
        )
    }


def _normalize_run_id(path: str) -> str:
    for form in _RUN_ID_FORMS:
        path = path.replace(form, _RUN_ID_TOKEN)
    return path


def _parsed(workflow: DeployWorkflow) -> dict:
    return yaml.safe_load(workflow.path.read_text(encoding="utf-8"))


def _needs(job: dict) -> list[str]:
    needs = job.get("needs", [])
    return [needs] if isinstance(needs, str) else list(needs)


def _named_step(job: dict, name: str) -> dict:
    return next(
        step
        for step in job["steps"]
        if isinstance(step, dict) and step.get("name") == name
    )


@pytest.mark.parametrize("workflow", DEPLOY_WORKFLOWS, ids=str)
def test_tenant_variables_pass_through_without_placeholder_defaults(
    workflow: DeployWorkflow,
) -> None:
    """Missing tenant configuration must reach the deploy script as empty.

    ``deploy_cloud_run_waji.sh`` already fails closed when both tenant variables
    are unset. Supplying ``tenant-dev`` / ``tenant-staging`` here bypasses that
    guard and can make the worker write into a partition the smoke principal
    cannot read. The environment owner must bind both repository variables to
    that principal's tenant claim; this contract keeps the workflow as a pure
    pass-through so deployment cannot silently invent a different tenant scope.
    """

    environment = _parsed(workflow)["jobs"][workflow.job_id]["env"]
    assert environment["ODP_SCHEDULED_INGESTION_TENANT_ID"] == (
        "${{ vars.ODP_SCHEDULED_INGESTION_TENANT_ID }}"
    )
    assert environment["ODP_TENANT_ID"] == "${{ vars.ODP_TENANT_ID }}"


def _steps(workflow: DeployWorkflow) -> list[dict]:
    return [
        step
        for step in _parsed(workflow)["jobs"][workflow.job_id]["steps"]
        if isinstance(step, dict)
    ]


def _upload_step(workflow: DeployWorkflow) -> dict[str, object]:
    uploads = [
        step
        for step in _steps(workflow)
        if str(step.get("uses", "")).startswith("actions/upload-artifact@")
        and step.get("with", {}).get("name") == workflow.artifact_name
    ]
    assert len(uploads) == 1, (
        f"{workflow.filename}: expected exactly one {workflow.artifact_name} upload, got {uploads}"
    )
    return uploads[0]


def _allowlisted_paths(workflow: DeployWorkflow) -> list[str]:
    raw = _upload_step(workflow)["with"]["path"]
    assert isinstance(raw, str), "the upload path must be a literal block, not a mapping"
    return [line.strip() for line in raw.splitlines() if line.strip()]


def _workflow_written_reports(workflow: DeployWorkflow) -> list[str]:
    """Every `.odp_data` report the workflow's own `run:` steps emit.

    The deploy script's receipts are derived from the script; these are the
    reports a workflow writes directly (the fail-closed preflight in both, and
    staging's remote proof). Reading them back out of the step that produced
    them is what keeps the upload list honest without restating any path here.
    """

    written: list[str] = []
    for step in _steps(workflow):
        run = step.get("run")
        if not isinstance(run, str):
            continue
        for match in re.findall(r'(?:--output|--receipt)[= ]+"?(\.odp_data/[^"\s\\]+)"?', run):
            normalized = _normalize_run_id(match)
            if normalized not in written:
                written.append(normalized)
        if "watch_receipt=" in run:
            production_receipt = ".odp_data/release/production-watch-window-receipt.json"
            if production_receipt not in written:
                written.append(production_receipt)
    return written


@pytest.mark.parametrize("workflow", DEPLOY_WORKFLOWS, ids=str)
def test_deploy_workflow_is_valid_yaml_and_still_uploads_on_failure(
    workflow: DeployWorkflow,
) -> None:
    """A failed deploy is exactly when the receipts matter most."""

    assert _parsed(workflow)["name"] == workflow.workflow_name

    step = _upload_step(workflow)
    assert step["if"] == "always()"
    # Receipts for stages the run never reached are legitimately absent.
    assert step["with"]["if-no-files-found"] == "ignore"


def test_runtime_release_is_the_only_workflow_running_the_deploy_script() -> None:
    """Why one derivation from the deploy script is valid for both environments.

    `deploy_cloud_run_waji.sh` reads `ODP_DEPLOY_ENV` for naming and gate
    expectations, not for which reports it emits, so dev and staging produce the
    same receipt set. If an environment ever forks to its own deploy script that
    stops being true, and the shared expectations below become a fiction.
    """

    invocation = "./product_ops/deployment/deploy_cloud_run_waji.sh"
    for workflow in DEPLOY_WORKFLOWS:
        runs = [step.get("run", "") for step in _steps(workflow)]
        assert sum(invocation in run for run in runs) == 1


@pytest.mark.parametrize("workflow", DEPLOY_WORKFLOWS, ids=str)
def test_upload_allowlist_covers_every_job_receipt_the_deploy_script_writes(
    workflow: DeployWorkflow,
) -> None:
    """The regression run 30436771086 exposed: nested receipts, dropped."""

    job_report_dir = _job_report_dir()
    allowlisted = _allowlisted_paths(workflow)

    for kind in _captured_job_kinds():
        receipt = f"{job_report_dir}/{kind}-validation.json"
        assert receipt in allowlisted, (
            f"{kind} Cloud Run Job receipt {receipt} is written by the deploy script "
            f"but not uploaded by {workflow.workflow_name}"
        )

    # And the migration/scheduler/worker set is the one the incident named.
    assert set(_captured_job_kinds()) >= {"migration", "scheduler", "worker"}


@pytest.mark.parametrize("workflow", DEPLOY_WORKFLOWS, ids=str)
def test_upload_allowlist_keeps_every_top_level_report_the_glob_covered(
    workflow: DeployWorkflow,
) -> None:
    """Replacing `*.json` must not quietly narrow what was already published."""

    allowlisted = _allowlisted_paths(workflow)
    defaults = _top_level_report_defaults()

    # The reports the deploy script and the live E2E gate write at the top level.
    assert set(defaults) >= {
        "PREFLIGHT_REPORT",
        "SMOKE_REPORT",
        "MIGRATION_COMPAT_REPORT",
        "LIVE_E2E_REPORT",
    }
    for shell_var, path in defaults.items():
        assert path in allowlisted, (
            f"{workflow.workflow_name}: {shell_var} ({path}) is no longer uploaded"
        )


@pytest.mark.parametrize("workflow", DEPLOY_WORKFLOWS, ids=str)
def test_upload_allowlist_publishes_every_report_the_workflow_itself_writes(
    workflow: DeployWorkflow,
) -> None:
    """Reports the workflow emits outside the deploy script must survive too.

    Staging's remote proof is the case this exists for: it is the one report the
    old two-line glob published that a deployment-directory allowlist alone would
    have thrown away. Anchoring it to the `--output` of the step that writes it
    means renaming the proof breaks here rather than emptying the artifact.
    """

    normalized_allowlist = [_normalize_run_id(path) for path in _allowlisted_paths(workflow)]
    written = _workflow_written_reports(workflow)
    assert written, f"{workflow.filename}: no `--output .odp_data/...` step found to anchor to"

    for report in written:
        assert report in normalized_allowlist, (
            f"{workflow.workflow_name} writes {report} but does not upload it"
        )

    # And the widened roots are not a blanket allowance: anything the allowlist
    # publishes from outside the deployment report directory must be one of
    # these, produced by a step in this same workflow.
    outside = [
        path for path in normalized_allowlist if not path.startswith(f"{DEPLOYMENT_REPORT_DIR}/")
    ]
    assert set(outside) <= set(written), sorted(set(outside) - set(written))


@pytest.mark.parametrize("workflow", DEPLOY_WORKFLOWS, ids=str)
def test_upload_allowlist_excludes_raw_gcloud_dumps_and_wildcards(
    workflow: DeployWorkflow,
) -> None:
    """No unredacted describe output, and no glob that could sweep one in."""

    allowlisted = _allowlisted_paths(workflow)
    assert allowlisted, "the upload step declares no paths"

    for path in allowlisted:
        assert not path.startswith("!"), f"{path}: exclusion patterns make the set non-obvious"
        for expression in re.findall(r"\$\{\{([^}]*)\}\}", path):
            assert expression.strip() in ALLOWED_PATH_EXPRESSIONS, (
                f"{path}: {expression.strip()} can steer path selection outside review"
            )
        resolved = _normalize_run_id(path)
        # Literal files only. A glob is what shipped the original defect, and it
        # is also what would publish a future raw dump written into this tree.
        assert not set(resolved) & set("*?[]"), f"{path}: the allowlist must name literal files"
        assert resolved.startswith(workflow.allowed_roots), (
            f"{path}: {workflow.workflow_name} may only upload from {workflow.allowed_roots}"
        )
        assert resolved.endswith(".json"), f"{path}: only JSON validator reports may be uploaded"
        assert ".." not in Path(resolved).parts, f"{path}: must not escape the report directory"
        for suffix in UNREDACTED_RECEIPT_SUFFIXES:
            assert not resolved.endswith(suffix), (
                f"{path}: raw gcloud describe output restates the deployed env block "
                "and its secret selectors"
            )

    # Nothing outside the declared report trees: no env files, no SBOM, no
    # scan output, no checkout paths.
    assert len(allowlisted) == len(set(allowlisted)), "duplicate entries in the upload allowlist"


@pytest.mark.parametrize("workflow", DEPLOY_WORKFLOWS, ids=str)
def test_upload_allowlist_carries_the_dev_acceptance_prerequisite_counts(
    workflow: DeployWorkflow,
) -> None:
    """The Dev counts receipt must outlive the runner; its raw log read must not.

    The path is pinned literally because the writer can land after this entry:
    until it does the file is absent, which `if-no-files-found: ignore` allows.
    Once the deploy script names the receipt, it has to be this same file.
    """

    job_report_dir = _job_report_dir()
    allowlisted = _allowlisted_paths(workflow)
    receipt = ".odp_data/deployment/cloud-run-jobs/acceptance-prerequisite-counts.json"

    assert allowlisted.count(receipt) == 1, (
        f"{workflow.workflow_name} does not upload {receipt}; it is lost with the runner"
    )
    written = re.findall(
        r'local report="\$\{JOB_REPORT_DIR\}/(acceptance-[^"]+)"', _deploy_script_text()
    )
    assert {f"{job_report_dir}/{name}" for name in written} <= {receipt}

    # Raw gcloud output beside the receipt stays on the runner.
    raw_dumps = {
        f"{job_report_dir}/{kind}{suffix}"
        for kind in _captured_job_kinds()
        for suffix in UNREDACTED_RECEIPT_SUFFIXES
    } | {f"{job_report_dir}/acceptance-prerequisite-logs.json"}
    assert not raw_dumps & set(allowlisted)


def test_no_workflow_globs_into_the_deployment_report_directory() -> None:
    """The defect is a pattern, not two files: catch the next copy of it.

    Both deploy workflows were written from the same template, which is how one
    non-recursive glob became two. This sweeps every workflow in the repository
    — including any environment added later — rather than only the two named in
    `DEPLOY_WORKFLOWS`, because a third copy would otherwise ship unreviewed.
    """

    offenders: list[str] = []
    for path in sorted(WORKFLOW_DIR.glob("*.y*ml")):
        parsed = yaml.safe_load(path.read_text(encoding="utf-8"))
        for job_id, job in (parsed.get("jobs") or {}).items():
            for step in job.get("steps") or []:
                if not isinstance(step, dict):
                    continue
                if not str(step.get("uses", "")).startswith("actions/upload-artifact@"):
                    continue
                raw = str(step.get("with", {}).get("path", ""))
                for line in raw.splitlines():
                    entry = line.strip()
                    if not entry.startswith(DEPLOYMENT_REPORT_DIR):
                        continue
                    if set(entry) & set("*?[]"):
                        offenders.append(f"{path.name}:{job_id}: {entry}")

    assert not offenders, (
        "wildcard uploads from the deployment report directory publish whatever "
        f"lands there, including raw gcloud describe dumps: {offenders}"
    )


def test_uploaded_job_receipt_names_the_job_but_never_a_bound_value() -> None:
    """The receipt is publishable because it is a check list, not a describe.

    Built from a job description that carries plaintext env values and secret
    selectors, the emitted report must reproduce neither. `secret_values_redacted`
    is the machine-readable claim a reader can check on the artifact itself.
    Environment-independent: both workflows publish this same writer's output.
    """

    sha = "d" * 40
    plaintext_marker = "plaintext-value-that-must-not-be-published"
    job_description = {
        "name": "projects/oday/locations/asia-east1/jobs/oday-worker-r-93ae1b2e75e1",
        "labels": {"oday-release-sha": sha},
        "template": {
            "template": {
                "containers": [
                    {
                        "image": f"registry/worker:dev-{sha}",
                        "command": ["python"],
                        "args": ["product_ops/deployment/cloud_run_job_entrypoint.py", "worker"],
                        "env": [
                            {"name": "ODAY_RELEASE_SHA", "value": sha},
                            {
                                "name": "ODP_PRODUCTION_PROVIDER_IDS",
                                "value": "poi.commercial_api",
                            },
                            {"name": "ODP_INTERNAL_TUNING_KNOB", "value": plaintext_marker},
                            {
                                "name": "ODAY_DATABASE_URL",
                                "valueSource": {
                                    "secretKeyRef": {
                                        "secret": "oday-database-url",
                                        "version": "latest",
                                    }
                                },
                            },
                        ],
                    }
                ]
            }
        },
    }
    execution = {
        "metadata": {"name": "oday-worker-r-93ae1b2e75e1-6fhw5"},
        "status": {
            "succeededCount": 1,
            "failedCount": 0,
            "completionTime": "2026-07-29T09:01:00Z",
            "conditions": [{"type": "Completed", "state": "CONDITION_SUCCEEDED"}],
        },
    }

    _checks, report = validator.cloud_run_job_checks(
        kind="worker",
        job_description=job_description,
        execution=execution,
        expected_sha=sha,
    )

    assert report["secret_values_redacted"] is True
    assert report["job_kind"] == "worker"
    assert report["job_name"] == job_description["name"]
    assert report["execution_name"] == execution["metadata"]["name"]

    serialized = json.dumps(report)
    assert plaintext_marker not in serialized
    # Env-var names may be reported; the values behind them may not.
    assert "oday-database-url" not in serialized
    assert "ODAY_DATABASE_URL" in json.dumps(report.get("required_secret_env_vars", []))


@pytest.mark.parametrize(
    ("suffix", "written_by"),
    (
        ("-job.json", 'local description_file="${JOB_REPORT_DIR}/${kind}-job.json"'),
        ("-execution.json", 'local execution_file="${JOB_REPORT_DIR}/${kind}-execution.json"'),
        ("-execution-list.json", 'local list_file="${execution_file%.json}-list.json"'),
    ),
)
def test_the_excluded_dumps_are_the_files_the_deploy_script_actually_writes(
    suffix: str, written_by: str
) -> None:
    """Guard the exclusion list against drifting into a no-op.

    If `capture_job_proof` / `capture_latest_execution` stopped writing these,
    the exclusion above would still pass while proving nothing. Anchor each
    excluded suffix to the line that produces it — including the `-list.json`
    sibling, which is derived from the execution path rather than named
    outright and so is the easiest one to forget.
    """

    assert suffix in UNREDACTED_RECEIPT_SUFFIXES
    assert written_by in _deploy_script_text(), (
        f"deploy script no longer writes {suffix} dumps; revisit the upload exclusions"
    )


# ODP-RUNTIME-RELEASE-DISPATCH-CLI-INTEGRATION-001: admission is the documented
# exception to "everything checks out inputs.release_sha".
#
# The registry that records the release decision is written as evidence after the
# candidate (C) is built, on an evidence-only descendant (E). A job that checks
# out C therefore cannot see the decision at all -- it reads the registry as it
# stood before the decision existed. Admission alone checks out the dispatch
# event SHA and re-derives `check_candidate_ancestry(C, E)` on the runner, which
# is what stops E from carrying anything but evidence.
ADMISSION_EVENT_SHA_EXPRESSION = "${{ github.sha }}"
CANDIDATE_SHA_EXPRESSION = "${{ inputs.release_sha }}"
POLICY_SHA_EXPRESSION = "${{ (inputs.phase == 'auto' || inputs.phase == 'cleanup') && github.sha || inputs.release_sha }}"


def test_all_checkout_steps_bind_to_an_exact_commit_expression() -> None:
    """Bind exact commits; automatic policy runs from the trusted workflow event SHA."""
    parsed = yaml.safe_load((WORKFLOW_DIR / "deploy-dev.yml").read_text(encoding="utf-8"))
    checkout_count = 0
    for job_id, job in parsed.get("jobs", {}).items():
        for step in job.get("steps", []):
            if not isinstance(step, dict):
                continue
            if not str(step.get("uses", "")).startswith("actions/checkout@"):
                continue
            checkout_count += 1
            ref = step.get("with", {}).get("ref")
            expected = {
                "admission": ADMISSION_EVENT_SHA_EXPRESSION,
                "release_phase": POLICY_SHA_EXPRESSION,
            }.get(job_id, CANDIDATE_SHA_EXPRESSION)
            assert ref == expected, (
                f"Job {job_id} checkout binds ref to {ref!r}, expected {expected!r}"
            )
    assert checkout_count >= 3, f"Expected at least 3 checkout steps, found {checkout_count}"


def test_jobs_assert_checked_out_head_matches_the_sha_they_bound() -> None:
    """Every job must assert git rev-parse HEAD equals the SHA its checkout named."""
    parsed = yaml.safe_load((WORKFLOW_DIR / "deploy-dev.yml").read_text(encoding="utf-8"))
    for job_id, job in parsed.get("jobs", {}).items():
        steps = job.get("steps", [])
        runs = [
            step.get("run", "")
            for step in steps
            if isinstance(step, dict) and isinstance(step.get("run"), str)
        ]
        assert any("git rev-parse HEAD" in run for run in runs), (
            f"Job {job_id} does not assert that git rev-parse HEAD equals the expected release SHA"
        )


def test_admission_checks_out_the_dispatch_event_sha_and_proves_it() -> None:
    """Admission reads the registry at E, and says so out loud before trusting it."""
    jobs = _release_jobs()
    steps = _job_steps(jobs["admission"])

    # Only the checkout boundary's Git preflight may precede the checkout.
    checkout = steps[1]
    assert steps[0].get("name") == "Require sparse-capable Git before checkout"
    assert str(checkout.get("uses", "")).startswith("actions/checkout@")
    assert checkout["with"]["ref"] == ADMISSION_EVENT_SHA_EXPRESSION
    assert checkout["with"]["fetch-depth"] == 0, (
        "the ancestry check needs history reaching back to the candidate SHA"
    )

    assert_step = _named_step(jobs["admission"], "Assert the dispatch event SHA is checked out")
    assert assert_step["env"]["EVENT_SHA"] == ADMISSION_EVENT_SHA_EXPRESSION
    run = assert_step["run"]
    assert "git rev-parse HEAD" in run
    assert "${EVENT_SHA}" in run
    assert "^[0-9a-f]{40}$" in run, (
        "an event SHA that is not an exact commit must be refused, not interpolated"
    )


def test_admission_re_derives_candidate_ancestry_on_the_runner() -> None:
    """`check_candidate_ancestry(C, E)` runs here, with the arguments it actually takes."""
    jobs = _release_jobs()
    names = [step.get("name") for step in _job_steps(jobs["admission"])]
    ancestry_name = "Validate candidate ancestry against the dispatch event SHA"
    step = _named_step(jobs["admission"], ancestry_name)

    assert step["env"]["EVENT_SHA"] == ADMISSION_EVENT_SHA_EXPRESSION
    assert step["env"]["RELEASE_SHA"] == CANDIDATE_SHA_EXPRESSION

    run = step["run"]
    assert "check_candidate_ancestry" in run
    # The SHAs arrive as argv, not spliced into the Python source, and `root` is
    # supplied: calling it with two arguments raises TypeError and would have
    # failed the step on every run rather than checking anything.
    assert 'check_candidate_ancestry(candidate_sha, event_sha, Path.cwd())' in run
    assert '"${RELEASE_SHA}" "${EVENT_SHA}"' in run
    assert "sys.exit(1)" in run

    # It must gate the lease, not trail it.
    assert names.index(ancestry_name) < names.index("Validate supervisor release admission")


# The string assertions above say the step is wired up. These run it.
#
# The previous form of this step called `check_candidate_ancestry(C, E)` with two
# arguments against a three-argument function, so it raised TypeError under
# `set -euo pipefail` and failed admission on every dispatch -- while every
# structural assertion about it still passed. Executing the step is the only
# thing that would have caught that.


def _admission_ancestry_script() -> str:
    return _named_step(
        _release_jobs()["admission"],
        "Validate candidate ancestry against the dispatch event SHA",
    )["run"]


def _run_admission_ancestry(
    repo: Path, candidate_sha: str, event_sha: str
) -> subprocess.CompletedProcess[str]:
    """Run the workflow's own shell, with the env GitHub Actions would give it."""

    env = dict(os.environ)
    env["RELEASE_SHA"] = candidate_sha
    env["EVENT_SHA"] = event_sha
    # In the hosted run the checkout root *is* the working directory, so the
    # first-party import resolves from it. Here the working directory is the
    # repository whose ancestry is under test, so the import needs saying.
    env["PYTHONPATH"] = str(ROOT)
    return subprocess.run(
        ["bash", "-c", _admission_ancestry_script()],
        cwd=repo,
        capture_output=True,
        text=True,
        env=env,
        check=False,
    )


@pytest.fixture
def ancestry_repo(tmp_path: Path) -> dict[str, object]:
    repo = tmp_path / "candidate-repo"
    repo.mkdir()

    def git(*args: str) -> str:
        return subprocess.run(
            ["git", *args], cwd=repo, capture_output=True, text=True, check=True
        ).stdout.strip()

    git("init")
    git("config", "user.email", "test@example.com")
    git("config", "user.name", "Test")

    (repo / "src").mkdir()
    (repo / "src/app.py").write_text("print('candidate')\n", encoding="utf-8")
    git("add", ".")
    git("commit", "-m", "candidate code")
    candidate = git("rev-parse", "HEAD")

    (repo / "docs/evidence/gates").mkdir(parents=True)
    (repo / "docs/evidence/gates/RELEASE_GATE_REGISTRY.json").write_text("{}\n", encoding="utf-8")
    git("add", ".")
    git("commit", "-m", "record the release decision as evidence")
    evidence_descendant = git("rev-parse", "HEAD")

    (repo / "src/app.py").write_text("print('smuggled')\n", encoding="utf-8")
    git("add", ".")
    git("commit", "-m", "code that no approval covers")
    code_descendant = git("rev-parse", "HEAD")

    return {
        "repo": repo,
        "candidate": candidate,
        "evidence_descendant": evidence_descendant,
        "code_descendant": code_descendant,
    }


def test_admission_ancestry_step_admits_an_evidence_only_descendant(
    ancestry_repo: dict[str, object],
) -> None:
    result = _run_admission_ancestry(
        ancestry_repo["repo"],
        ancestry_repo["candidate"],
        ancestry_repo["evidence_descendant"],
    )
    assert result.returncode == 0, result.stdout + result.stderr


def test_admission_ancestry_step_refuses_code_smuggled_in_behind_the_approval(
    ancestry_repo: dict[str, object],
) -> None:
    result = _run_admission_ancestry(
        ancestry_repo["repo"],
        ancestry_repo["candidate"],
        ancestry_repo["code_descendant"],
    )
    assert result.returncode == 1, result.stdout + result.stderr
    assert "non-evidence paths" in result.stderr
    assert "src/app.py" in result.stderr


def test_admission_ancestry_step_accepts_an_event_sha_equal_to_the_candidate(
    ancestry_repo: dict[str, object],
) -> None:
    """A dispatch ref already sitting on the candidate is the ordinary case."""

    result = _run_admission_ancestry(
        ancestry_repo["repo"], ancestry_repo["candidate"], ancestry_repo["candidate"]
    )
    assert result.returncode == 0, result.stdout + result.stderr


def test_admission_ancestry_step_refuses_an_event_sha_behind_the_candidate(
    ancestry_repo: dict[str, object],
) -> None:
    """The registry cannot live on a commit the candidate is not built from."""

    result = _run_admission_ancestry(
        ancestry_repo["repo"],
        ancestry_repo["evidence_descendant"],
        ancestry_repo["candidate"],
    )
    assert result.returncode == 1, result.stdout + result.stderr
    assert "is not an ancestor of" in result.stderr


def test_admission_ancestry_step_refuses_a_malformed_event_sha(
    ancestry_repo: dict[str, object],
) -> None:
    result = _run_admission_ancestry(
        ancestry_repo["repo"], ancestry_repo["candidate"], "not-a-sha"
    )
    assert result.returncode == 1, result.stdout + result.stderr


def test_admission_reads_the_registry_at_e_but_binds_everything_else_to_c() -> None:
    """Widening the checkout to E must not widen what the deploy is bound to."""
    jobs = _release_jobs()

    admit = _named_step(jobs["admission"], "Validate supervisor release admission")
    assert admit["env"]["EVENT_SHA"] == ADMISSION_EVENT_SHA_EXPRESSION
    assert admit["env"]["EVENT_REPOSITORY"] == "${{ github.repository }}"
    assert admit["env"]["EVENT_REF_NAME"] == "${{ github.ref_name }}"
    assert '--sha "${EVENT_SHA}"' in admit["run"]
    assert '--dispatch-repository "${EVENT_REPOSITORY}"' in admit["run"]
    assert '--dispatch-ref "${EVENT_REF_NAME}"' in admit["run"]
    assert "--require-dispatch-binding" in admit["run"]
    assert "RELEASE_SHA" not in admit.get("env", {}), (
        "the candidate SHA is not admission's registry lookup key; the registry names it"
    )
    # No unsigned workflow_dispatch input may supply the expected dispatch SHA/ref/repo.
    parsed_workflow = yaml.safe_load((WORKFLOW_DIR / "deploy-dev.yml").read_text(encoding="utf-8"))
    trigger = parsed_workflow.get("on", parsed_workflow.get(True))
    dispatch_inputs = trigger["workflow_dispatch"]["inputs"]
    for forbidden in ("dispatch_ref", "dispatch_ref_sha", "github_repository"):
        assert forbidden not in dispatch_inputs

    # Identity that must stay on the candidate.
    manifest_download = _named_step(
        jobs["admission"], "Download the candidate release manifest from its build run"
    )
    assert CANDIDATE_SHA_EXPRESSION in str(manifest_download["with"]["name"])

    bind = _named_step(jobs["admission"], "Bind the transported manifest to the digest the lease names")
    assert bind["env"]["RELEASE_SHA"] == CANDIDATE_SHA_EXPRESSION
    assert '--expected-sha "${RELEASE_SHA}"' in bind["run"]

    probe = _named_step(jobs["admission"], "重讀部署 target 以重驗 initial-release recovery")
    assert f'--candidate-sha "{CANDIDATE_SHA_EXPRESSION}"' in probe["run"]

    for job_id in ("release_phase", "build", "deploy"):
        job = jobs.get(job_id)
        if not job:
            continue
        for step in _job_steps(job):
            if str(step.get("uses", "")).startswith("actions/checkout@"):
                expected = POLICY_SHA_EXPRESSION if job_id == "release_phase" else CANDIDATE_SHA_EXPRESSION
                assert step["with"]["ref"] == expected, (
                    f"{job_id} must deploy the candidate, not whatever the ref points at"
                )


def test_runtime_release_is_single_entrypoint() -> None:
    """deploy-staging.yml is removed; deploy-dev.yml is the sole deploy entrypoint."""
    assert not (WORKFLOW_DIR / "deploy-staging.yml").exists()
    assert (WORKFLOW_DIR / "deploy-dev.yml").exists()


def test_staging_proof_checker_gated_on_staging_environment() -> None:
    """The fail-closed remote staging proof checker runs in deploy job when environment is staging."""
    parsed = yaml.safe_load((WORKFLOW_DIR / "deploy-dev.yml").read_text(encoding="utf-8"))
    deploy_steps = parsed["jobs"]["deploy"]["steps"]
    staging_steps = [
        step
        for step in deploy_steps
        if isinstance(step, dict) and "check_remote_staging_proof.py" in str(step.get("run", ""))
    ]
    assert len(staging_steps) == 1
    step = staging_steps[0]
    assert step.get("if") == "${{ inputs.environment == 'staging' }}"
    run = str(step.get("run", ""))
    assert "STAGING_OUTPUTS_FILE" in run
    assert 'staging_web_uri' in run
    assert 'staging_api_uri' in run
    assert 'staging_runtime_service_account' in run
    assert "vars.ODP_STAGING_DEPLOY_URL" not in run
    assert "vars.ODP_STAGING_API_URL" not in run
    assert "vars.ODP_STAGING_SECRET_OWNER" not in run


def test_staging_lifecycle_invocations_gated_on_staging_environment() -> None:
    """Runtime Release directly invokes staging lifecycle create and verify in the staging deploy branch."""
    parsed = yaml.safe_load((WORKFLOW_DIR / "deploy-dev.yml").read_text(encoding="utf-8"))
    deploy_steps = parsed["jobs"]["deploy"]["steps"]

    # Static deploy script MUST NOT run when environment is staging
    static_deploy_steps = [
        step
        for step in deploy_steps
        if isinstance(step, dict) and "deploy_cloud_run_waji.sh" in str(step.get("run", ""))
    ]
    assert len(static_deploy_steps) == 1
    assert static_deploy_steps[0].get("if") == "${{ inputs.environment != 'staging' }}"

    create_steps = [
        step
        for step in deploy_steps
        if isinstance(step, dict) and "staging_lifecycle.py create" in str(step.get("run", ""))
    ]
    assert len(create_steps) == 1, "deploy job must contain exactly one staging_lifecycle.py create step"
    create_step = create_steps[0]
    assert create_step.get("if") == "${{ inputs.environment == 'staging' }}"
    create_run = str(create_step.get("run", ""))
    manifest_arg = '--manifest "${RELEASE_RECEIPT_DIR}/admitted-manifest/RELEASE_MANIFEST.json"'
    manifest_step = next(
        step for step in deploy_steps if step.get("name") == "Download the admitted manifest for ephemeral staging"
    )
    assert manifest_step.get("if") == "${{ inputs.environment == 'staging' }}"
    assert manifest_step["with"]["run-id"] == "${{ inputs.manifest_run_id }}"
    assert manifest_step["with"]["name"] == "runtime-release-manifest-${{ inputs.release_sha }}"
    assert manifest_step["with"]["path"] == "${{ env.RELEASE_RECEIPT_DIR }}/admitted-manifest"
    assert deploy_steps.index(manifest_step) < deploy_steps.index(create_step)
    assert manifest_arg in create_run
    assert "uv run --frozen python product_ops/deployment/staging_lifecycle.py create" in create_run
    assert "--release-id" in create_run
    assert "--candidate-sha" in create_run
    assert "--manifest-digest" in create_run
    assert "--api-image" in create_run
    assert "--web-image" in create_run
    assert "--worker-image" in create_run
    assert "--scheduler-image" in create_run
    assert "--owner-task-id" in create_run
    assert "--state-dir" in create_run
    assert "--outputs-out" in create_run
    assert "--kms-key-id" in create_run
    assert "--deployer-service-account-email" in create_run
    assert "--network-name" in create_run
    assert "--subnetwork-name" in create_run
    assert "--receipt" in create_run
    assert "${RELEASE_RECEIPT_DIR}/staging-lifecycle-create.json" in create_run
    assert "--dry-run" not in create_run, "Staging create must execute live without --dry-run"

    verify_steps = [
        step
        for step in deploy_steps
        if isinstance(step, dict) and "staging_lifecycle.py verify" in str(step.get("run", ""))
    ]
    assert len(verify_steps) == 1, "deploy job must contain exactly one staging_lifecycle.py verify step"
    verify_step = verify_steps[0]
    assert verify_step.get("if") == "${{ inputs.environment == 'staging' }}"
    verify_run = str(verify_step.get("run", ""))
    assert manifest_arg in verify_run
    assert deploy_steps.index(manifest_step) < deploy_steps.index(verify_step)
    admission = next(
        step for step in parsed["jobs"]["admission"]["steps"]
        if step.get("name") == "Validate supervisor release admission"
    )
    assert admission["run"].index("verify_staging_audit_foundation(") < admission["run"].index("check_runtime_admission.py")
    assert admission["env"]["CANDIDATE_SHA_INPUT"] == "${{ inputs.release_sha }}"
    assert "--release-id" in verify_run
    assert "--candidate-sha" in verify_run
    assert "--manifest-digest" in verify_run
    assert "--worker-image" in verify_run
    assert "--scheduler-image" in verify_run
    assert "--operator-identity" in verify_run
    assert "--cloud-sql-instance" in verify_run
    assert "--state-dir" in verify_run
    assert "--outputs-file" in verify_run
    assert "--receipt" in verify_run
    assert "${RELEASE_RECEIPT_DIR}/staging-rehearsal-receipt.json" in verify_run
    assert "--dry-run" not in verify_run, "Staging verify must execute live without --dry-run"

    # ODP-CORE-OPS-RELEASE-PROFILE-001: staging runs and verifies the admitted
    # manifest's profile, never a dispatch input and never an implicit full.
    assert '--release-profile "${ODP_RELEASE_PROFILE}"' in create_run
    assert '--release-profile "${ODP_RELEASE_PROFILE}"' in verify_run
    deploy_profile = parsed["jobs"]["deploy"]["env"]["ODP_RELEASE_PROFILE"]
    assert "needs.admission.outputs.release_profile" in deploy_profile
    assert "inputs.release_profile" not in deploy_profile


def test_staging_hold_on_failure_invoked_on_error() -> None:
    """Staging deploy failure triggers staging_lifecycle.py hold to retain resources for debugging."""
    parsed = yaml.safe_load((WORKFLOW_DIR / "deploy-dev.yml").read_text(encoding="utf-8"))
    deploy_steps = parsed["jobs"]["deploy"]["steps"]

    hold_steps = [
        step
        for step in deploy_steps
        if isinstance(step, dict) and "staging_lifecycle.py hold" in str(step.get("run", ""))
    ]
    assert len(hold_steps) == 1, "deploy job must contain exactly one staging_lifecycle.py hold step"
    hold_step = hold_steps[0]
    assert hold_step.get("if") == "${{ failure() && inputs.environment == 'staging' }}"
    hold_run = str(hold_step.get("run", ""))
    assert "--release-id" in hold_run
    assert "--project-id" in hold_run
    assert "--owner-task-id" in hold_run
    assert "--reason" in hold_run
    assert "--receipt" in hold_run
    assert "${RELEASE_RECEIPT_DIR}/staging-lifecycle-hold.json" in hold_run


def test_staging_failure_hold_requires_live_state_and_closeout_uses_staging_authority() -> None:
    parsed = yaml.safe_load((WORKFLOW_DIR / "deploy-dev.yml").read_text(encoding="utf-8"))
    deploy_steps = parsed["jobs"]["deploy"]["steps"]
    cleanup_steps = [
        step for step in deploy_steps
        if isinstance(step, dict) and re.search(r"staging_lifecycle\.py cleanup(?:\s|$)", str(step.get("run", "")))
    ]
    assert cleanup_steps == []

    closeout = parsed["jobs"]["staging_closeout"]
    assert closeout["needs"] == ["deploy"]
    assert closeout["if"] == "${{ always() && inputs.environment == 'production' && needs.deploy.result == 'success' }}"
    assert closeout["environment"] == {"name": "staging"}
    assert closeout["env"]["MANIFEST_DIGEST"] == "${{ needs.deploy.outputs.manifest_digest }}"
    closeout_steps = closeout["steps"]
    cleanup_steps = [
        step for step in closeout_steps
        if isinstance(step, dict) and "staging_lifecycle.py cleanup" in str(step.get("run", ""))
    ]
    assert len(cleanup_steps) == 1
    cleanup_run = str(cleanup_steps[0]["run"])
    assert "--state-dir" in cleanup_run
    assert "--terraform-backend-bucket" in cleanup_run
    assert "--terraform-backend-prefix" in cleanup_run
    assert "--allow-empty" not in cleanup_run

    hold_steps = [
        step for step in deploy_steps
        if isinstance(step, dict) and "staging_lifecycle.py hold" in str(step.get("run", ""))
    ]
    assert "--state-dir" in str(hold_steps[0]["run"])
    assert "--terraform-backend-bucket" in str(hold_steps[0]["run"])
    assert "--terraform-backend-prefix" in str(hold_steps[0]["run"])
    assert "--allow-empty" not in str(hold_steps[0]["run"])
    assert "inputs.environment == 'staging'" in str(hold_steps[0].get("if"))

    assert "verify_watch_window_receipt" in "\n".join(str(step.get("run", "")) for step in closeout_steps)
    assert "ODP_PRODUCTION_WATCH_CLOSEOUT_URI" in closeout["env"]


def test_staging_skips_static_preflight_and_uses_foundation_binding_scope() -> None:
    parsed = yaml.safe_load((WORKFLOW_DIR / "deploy-dev.yml").read_text(encoding="utf-8"))
    deploy_steps = parsed["jobs"]["deploy"]["steps"]
    preflight = next(step for step in deploy_steps if step.get("name") == "Run the live runtime preflight")
    assert preflight.get("if") == "${{ inputs.environment != 'staging' }}"
    staging_gate = next(
        step for step in deploy_steps if step.get("name") == "確認 staging foundation 已綁定 environment 且變數齊備"
    )
    assert staging_gate.get("if") == "${{ inputs.environment == 'staging' }}"
    assert "--scope staging" in str(staging_gate["run"])
    assert "ODP_STAGING_KMS_KEY_ID" in staging_gate["env"]
    assert "ODP_STAGING_DEPLOYER_SERVICE_ACCOUNT" in staging_gate["env"]
    assert "ODP_STAGING_TERRAFORM_STATE_BUCKET" in staging_gate["env"]
    assert "ODP_STAGING_RECOVERY_BUNDLE_BUCKET" in staging_gate["env"]


def test_staging_uses_release_scoped_remote_backend_and_persists_recovery_sidecars() -> None:
    parsed = yaml.safe_load((WORKFLOW_DIR / "deploy-dev.yml").read_text(encoding="utf-8"))
    deploy_steps = parsed["jobs"]["deploy"]["steps"]
    create = next(step for step in deploy_steps if "staging_lifecycle.py create" in str(step.get("run", "")))
    assert '--recovery-bundle-uri "${STAGING_BUNDLE_URI}"' in create["run"]
    assert '--run-attempt "${GITHUB_RUN_ID}-${GITHUB_RUN_ATTEMPT}"' in create["run"]
    create_run = str(create["run"])
    assert "--terraform-backend-bucket" in create_run
    assert "--terraform-backend-prefix" in create_run
    assert "${STAGING_BACKEND_PREFIX}" in create_run
    assert "${RUNNER_TEMP}" not in create_run
    persist = next(step for step in deploy_steps if step.get("name") == "Persist staging recovery bundle to protected recovery storage")
    assert "staging_lifecycle.py persist-recovery" in str(persist["run"])
    assert "STAGING_BUNDLE_URI" in str(persist["run"])

    closeout = parsed["jobs"]["staging_closeout"]
    assert closeout["environment"] == {"name": "staging"}
    assert closeout["needs"] == ["deploy"]
    closeout_run = "\n".join(str(step.get("run", "")) for step in closeout["steps"])
    assert "verify_watch_window_receipt" in closeout_run
    assert "ODP_PRODUCTION_WATCH_CLOSEOUT_URI" in closeout_run
    assert "MANIFEST_DIGEST" in closeout_run


def test_every_staging_lifecycle_job_installs_the_ci_pinned_terraform_first() -> None:
    """staging_lifecycle.py shells out to `terraform`; hosted runners do not ship it.

    Runtime Release run 41387164145 died on `FileNotFoundError: 'terraform'`
    in the staging create step because no job installed it. Every job that
    invokes the lifecycle must install the same Terraform that ci.yml tests
    the module with, before the first invocation, under the same gate, with
    the wrapper off because the lifecycle parses `terraform output -json`.
    """
    jobs = yaml.safe_load(RELEASE_WORKFLOW.read_text(encoding="utf-8"))["jobs"]
    ci_jobs = yaml.safe_load((WORKFLOW_DIR / "ci.yml").read_text(encoding="utf-8"))["jobs"]
    ci_pins = [
        str(step.get("with", {}).get("terraform_version", ""))
        for job in ci_jobs.values()
        for step in _job_steps(job)
        if str(step.get("uses", "")).startswith("hashicorp/setup-terraform")
    ]
    assert len(ci_pins) == 1 and ci_pins[0]

    lifecycle_jobs = {
        job_id: job
        for job_id, job in jobs.items()
        if any("staging_lifecycle.py" in str(step.get("run", "")) for step in _job_steps(job))
    }
    assert set(lifecycle_jobs) == {"deploy", "staging_closeout", "staging_retained_cleanup"}

    for job_id, job in lifecycle_jobs.items():
        steps = _job_steps(job)
        setups = [
            index
            for index, step in enumerate(steps)
            if str(step.get("uses", "")).startswith("hashicorp/setup-terraform")
        ]
        assert len(setups) == 1, f"{job_id} must install terraform exactly once"
        setup = steps[setups[0]]
        assert str(setup["with"]["terraform_version"]) == ci_pins[0]
        assert setup["with"]["terraform_wrapper"] is False
        first_lifecycle = next(
            index for index, step in enumerate(steps) if "staging_lifecycle.py" in str(step.get("run", ""))
        )
        assert setups[0] < first_lifecycle, f"{job_id} invokes the lifecycle before terraform exists"
        lifecycle_gate = steps[first_lifecycle].get("if")
        if lifecycle_gate == "${{ inputs.environment == 'staging' }}":
            assert setup.get("if") == lifecycle_gate
        else:
            assert setup.get("if") is None


def test_staging_recovery_bundle_storage_boundary_contract() -> None:
    """Staging recovery bundle storage must be strictly separated from Terraform state bucket across deploy and closeout."""
    parsed = yaml.safe_load((WORKFLOW_DIR / "deploy-dev.yml").read_text(encoding="utf-8"))

    # 1. deploy job environment exports and path preparation checks
    deploy_job = parsed["jobs"]["deploy"]
    assert deploy_job["env"]["ODP_STAGING_TERRAFORM_STATE_BUCKET"] == "${{ vars.ODP_STAGING_TERRAFORM_STATE_BUCKET }}"
    assert deploy_job["env"]["ODP_STAGING_RECOVERY_BUNDLE_BUCKET"] == "${{ vars.ODP_STAGING_RECOVERY_BUNDLE_BUCKET }}"

    deploy_steps = deploy_job["steps"]
    prep_handoff = next(
        step for step in deploy_steps if step.get("name") == "Prepare release-scoped staging handoff paths"
    )
    prep_handoff_run = str(prep_handoff["run"])
    assert "ODP_STAGING_TERRAFORM_STATE_BUCKET is required" in prep_handoff_run
    assert "ODP_STAGING_RECOVERY_BUNDLE_BUCKET is required" in prep_handoff_run
    assert '"${ODP_STAGING_RECOVERY_BUNDLE_BUCKET}" = "${ODP_STAGING_TERRAFORM_STATE_BUCKET}"' in prep_handoff_run
    assert 'staging_bundle_uri="gs://${ODP_STAGING_RECOVERY_BUNDLE_BUCKET}/${staging_backend_prefix}/bundle"' in prep_handoff_run

    # 2. Producer persistence steps use protected recovery storage
    persist_create = next(
        step for step in deploy_steps if step.get("name") == "Persist staging recovery bundle to protected recovery storage"
    )
    assert persist_create.get("if") == "${{ success() && inputs.environment == 'staging' }}"
    assert '--outputs-file "${STAGING_OUTPUTS_FILE}"' in str(persist_create["run"])
    assert '--receipt "${RELEASE_RECEIPT_DIR}/staging-recovery-create.json"' in str(persist_create["run"])

    persist_hold = next(
        step for step in deploy_steps if step.get("name") == "Persist staging hold state to protected recovery storage"
    )
    assert persist_hold.get("if") == "${{ always() && inputs.environment == 'staging' }}"
    # The recovery bucket's retention policy forbids overwriting the
    # create-time sidecar, so each run's hold state gets its own object name.
    assert "staging_lifecycle.py persist-recovery" in str(persist_hold["run"])
    assert '--run-attempt "${GITHUB_RUN_ID}-${GITHUB_RUN_ATTEMPT}"' in str(persist_hold["run"])
    assert '--create-receipt "${RELEASE_RECEIPT_DIR}/staging-recovery-create.json"' in str(persist_hold["run"])
    assert '--receipt "${RELEASE_RECEIPT_DIR}/staging-recovery-final.json"' in str(persist_hold["run"])
    for step in (persist_create, persist_hold):
        assert '--candidate-sha "${ODAY_RELEASE_SHA}"' in str(step["run"])
        assert '--manifest-digest "${MANIFEST_DIGEST}"' in str(step["run"])
        assert '--run-attempt "${GITHUB_RUN_ID}-${GITHUB_RUN_ATTEMPT}"' in str(step["run"])

    # 3. closeout job environment exports and path preparation checks
    closeout_job = parsed["jobs"]["staging_closeout"]
    assert closeout_job["env"]["ODP_STAGING_TERRAFORM_STATE_BUCKET"] == "${{ vars.ODP_STAGING_TERRAFORM_STATE_BUCKET }}"
    assert closeout_job["env"]["ODP_STAGING_RECOVERY_BUNDLE_BUCKET"] == "${{ vars.ODP_STAGING_RECOVERY_BUNDLE_BUCKET }}"

    closeout_steps = closeout_job["steps"]
    prep_closeout = next(
        step for step in closeout_steps if step.get("name") == "Prepare release-scoped staging closeout paths"
    )
    prep_closeout_run = str(prep_closeout["run"])
    assert "ODP_STAGING_TERRAFORM_STATE_BUCKET is required for staging closeout" in prep_closeout_run
    assert "ODP_STAGING_RECOVERY_BUNDLE_BUCKET is required for staging closeout" in prep_closeout_run
    assert '"${ODP_STAGING_RECOVERY_BUNDLE_BUCKET}" = "${ODP_STAGING_TERRAFORM_STATE_BUCKET}"' in prep_closeout_run
    assert 'staging_bundle_uri="gs://${ODP_STAGING_RECOVERY_BUNDLE_BUCKET}/${staging_backend_prefix}/bundle"' in prep_closeout_run

    # 4. Consumer reads recovery bundle from STAGING_BUNDLE_URI
    read_bundle = next(
        step for step in closeout_steps if step.get("name") == "Read staging recovery bundle with staging identity"
    )
    assert 'gcloud storage cp "${STAGING_BUNDLE_URI}/*" "${STAGING_STATE_DIR}/"' in str(read_bundle["run"])


def test_staging_identity_rejects_dev_operator_impersonation() -> None:
    """Staging verification must enforce release-scoped identity and reject dev operator impersonation."""
    from product_ops.deployment.staging_lifecycle import verify_ephemeral_staging

    receipt = verify_ephemeral_staging(
        release_id="odp-test-001",
        candidate_sha="a" * 40,
        manifest_digest="sha256:" + "b" * 64,
        project_id="oday-staging-proj",
        operator_identity="dev-smoke-operator@oday-dev-proj.iam.gserviceaccount.com",
    )
    assert not receipt.success
    assert any("dev smoke operator identity impersonation" in err for err in receipt.errors)



def test_admission_job_checkout_has_unshallow_fetch_depth() -> None:
    """The admission job must checkout with fetch-depth: 0 so git merge-base --is-ancestor can check ancestry."""
    parsed = yaml.safe_load((WORKFLOW_DIR / "deploy-dev.yml").read_text(encoding="utf-8"))
    admission_steps = parsed["jobs"]["admission"]["steps"]
    checkout_steps = [
        step
        for step in admission_steps
        if isinstance(step, dict) and str(step.get("uses", "")).startswith("actions/checkout@")
    ]
    assert len(checkout_steps) == 1
    assert checkout_steps[0].get("with", {}).get("fetch-depth") == 0


def test_admission_uses_protected_wif_and_shared_gcs_lease_state() -> None:
    """Hosted admission must not fall back to runner-local credentials/state."""
    parsed = yaml.safe_load((WORKFLOW_DIR / "deploy-dev.yml").read_text(encoding="utf-8"))
    admission = parsed["jobs"]["admission"]
    assert admission["environment"] == {"name": "${{ inputs.environment }}"}

    steps = admission["steps"]
    binding_index = _binding_gate_index(admission)
    validate_index = next(
        index
        for index, step in enumerate(steps)
        if isinstance(step, dict)
        and step.get("name") == "Validate shared lease store configuration"
    )
    auth_index = next(
        index
        for index, step in enumerate(steps)
        if isinstance(step, dict)
        and step.get("uses") == "google-github-actions/auth@v2"
        and "durable lease admission" in step.get("name", "")
    )
    admission_index = next(
        index
        for index, step in enumerate(steps)
        if isinstance(step, dict) and step.get("name") == "Validate supervisor release admission"
    )
    # Verify clean-runner dependency provisioning precedes the first Python step.
    for required in ("Install uv", "Set up Python", "Install locked project dependencies"):
        dep_index = next(
            index
            for index, step in enumerate(steps)
            if isinstance(step, dict) and step.get("name") == required
        )
        assert binding_index < dep_index < validate_index
    assert binding_index < validate_index < auth_index < admission_index

    validation = steps[validate_index]
    assert validation["env"]["RELEASE_LEASE_STATE_URI"] == "${{ vars.ODP_RELEASE_LEASE_STATE_URI }}"
    assert "uv run --frozen python -" in validation["run"]
    assert "\n          python3 -" not in validation["run"]
    assert "requires a shared gs://bucket/prefix state URI" in validation["run"]

    admission_run = steps[admission_index]["run"]
    assert "RELEASE_LEASE_STATE_URI" in admission_run
    assert "ODP_RELEASE_LEASE_STATE_DIR" not in "\n".join(
        str(step) for step in steps if isinstance(step, dict)
    )


def test_each_environment_brings_its_own_store_and_staging_brings_productions_lineage() -> None:
    """The stores the cutover instructions synchronise are the only ones admission opens."""
    admission = _release_jobs()["admission"]
    admit = _named_step(admission, "Validate supervisor release admission")
    for step in (admit, _named_step(admission, "Validate shared lease store configuration")):
        assert step["env"]["RELEASE_LEASE_STATE_URI"] == "${{ vars.ODP_RELEASE_LEASE_STATE_URI }}"
        assert step["env"]["PRODUCTION_LEASE_STATE_URI"] == "${{ vars.ODP_PRODUCTION_RELEASE_LEASE_STATE_URI }}"
    assert admit["run"].count("--lease-state-dir ") == 1
    assert '--lease-state-dir "${RELEASE_LEASE_STATE_URI}"' in admit["run"]
    # Production's history is handed to a staging admission only, and never in place of its own store.
    lineage = admit["run"].index("--lineage-state-uri")
    guard = admit["run"].rindex("if [", 0, lineage)
    assert '"${RELEASE_ENVIRONMENT}" = "staging"' in admit["run"][guard:lineage]
    assert admit["run"].count("--lineage-state-uri") == 1

    # The verifier that runs is the dispatched ref's own, so each ref is upgraded by itself.
    checkout = next(step for step in admission["steps"] if step.get("uses") == "actions/checkout@v4")
    assert checkout["with"]["ref"] == "${{ github.sha }}"


def test_cutover_instructions_name_every_store_and_never_allow_one_side_first() -> None:
    readme = (ROOT / "docs/evidence/runtime/ODP-RELEASE-BUILD-PHASE-BOOTSTRAP-001/README.md").read_text(encoding="utf-8")
    assert "先升級簽發端再切換 workflow" not in readme
    assert "停用期間 Supervisor 與 `issue` 都不簽發" not in readme
    assert "git fetch origin <該 SHA>" not in readme
    assert "不可以先單獨升級簽發端" in readme
    for required in (
        "ODP_RELEASE_LEASE_STATE_URI",
        "ODP_PRODUCTION_RELEASE_LEASE_STATE_URI",
        "ODP_RELEASE_LEASE_PUBLIC_KEY",
        "PANTHEON_STATUS_ROOT",
        "retired_state_uris",
        "non-evidence paths",
        "enabled: false",
        "required_reviewers",
        "不得把 `enabled: false` 當作舊 CLI 已停用",
        "phase=deploy",
        "refs/heads/<ref>",
        "refs/tags/<ref>",
        "refs/tags/<ref>^{}",
        "同名歧義",
        "git --no-replace-objects ls-remote",
        "git --no-replace-objects fetch --no-tags --no-write-fetch-head",
        "git --no-replace-objects grep",
        "git --no-replace-objects show",
        "實際 40 碼 commit SHA",
        "實際 40 碼 SHA",
        "RELEASE_GATE_REGISTRY.json",
        "RELEASE_MANIFEST.json",
        "--lineage-state-uri names the staging lease store itself",
        "無法驗證新版簽署租約的簽章",
        "所有在現用庫或退役庫留有新版",
        "零新增耐久租約與零派送",
        "開啟可信紀錄庫對帳或驗證簽署金鑰身分後拒絕",
        "保留 canonical `blocked` 拒絕收據",
        "凍結新增請求與舊入口",
        "在原設定下排清在途工作",
        "停用並重查",
        "提前切到 `enabled: false` 或修改設定會連恢復都不執行",
    ):
        assert required in readme, required
    # Verify safe cutover/rollback order: freeze -> drain under original config -> disable -> recheck.
    window = readme.split("#### 1. 開始暫停窗口", 1)[1].split("#### 2.", 1)[0]
    freeze_pos = window.index("凍結新增請求與舊入口")
    drain_pos = window.index("在原設定下排清在途工作")
    disable_pos = window.index("套用 `release_lease_issuer.enabled: false`")
    recheck_pos = window.index("重新核對一次")
    assert freeze_pos < drain_pos < disable_pos < recheck_pos
    commands = [
        block.split("```", 1)[0].replace("\\\n", " ") for block in readme.split("```bash\n")[1:]
    ]
    lease_commands = [
        line for block in commands for line in block.splitlines() if ".orchestrator/release_lease.py" in line
    ]
    assert {line.split("release_lease.py ")[1].split()[0] for line in lease_commands} == {"issue", "show", "revoke"}
    assert all("--state-dir gs://" in line for line in lease_commands)
    for forbidden in ("--release-sha", "--status ", "--registry ", "--manifest ", "--archive-dir "):
        assert all(forbidden not in line for line in lease_commands)

    # Confirm process-global GIT_NO_REPLACE_OBJECTS mutation helper is removed.
    for path in (
        ROOT / "delivery_toolchain/release/check_runtime_admission.py",
        ROOT / ".orchestrator/release_lease_integration.py",
    ):
        assert "without_git_replace_objects" not in path.read_text(encoding="utf-8")


@pytest.mark.parametrize(
    ("environment", "active_uri", "prod_uri", "expected_rc", "expected_err"),
    [
        ("dev", "gs://bkt/dev-leases", "", 0, ""),
        ("staging", "gs://bkt/staging-leases", "gs://bkt/prod-leases", 0, ""),
        ("staging", "gs://bkt/staging-leases", "", 0, ""),
        # Single-value rollback may point both staging vars at the same store;
        # the shape step allows it so ordinary staging releases still reach
        # check_runtime_admission.py (which refuses initial releases unspent).
        ("staging", "gs://bkt/shared", "gs://bkt//shared///?env=prod#frag", 0, ""),
        ("dev", "gs://bkt", "", 1, "requires a shared gs://bucket/prefix state URI"),
        ("dev", "gs://bkt/", "", 1, "requires a shared gs://bucket/prefix state URI"),
        ("dev", "gs://bkt///", "", 1, "requires a shared gs://bucket/prefix state URI"),
        ("dev", "gs://bkt/?env=dev", "", 1, "requires a shared gs://bucket/prefix state URI"),
        ("dev", "gs://bkt/#dev", "", 1, "requires a shared gs://bucket/prefix state URI"),
        ("dev", "GS://bkt/dev-leases", "", 1, "requires a shared gs://bucket/prefix state URI"),
        ("staging", "gs://bkt/staging-leases", "gs://bkt///", 1, "ODP_PRODUCTION_RELEASE_LEASE_STATE_URI"),
        ("staging", "gs://bkt/staging-leases", "gs://bkt/?env=prod", 1, "ODP_PRODUCTION_RELEASE_LEASE_STATE_URI"),
    ],
)
def test_validate_shared_lease_store_step_uses_canonical_parser(
    environment: str, active_uri: str, prod_uri: str, expected_rc: int, expected_err: str,
) -> None:
    import shutil

    # Confirm a bare isolated Python without installed third-party packages fails to
    # import the parser, proving this step genuinely requires the uv-synced venv.
    bare_proc = subprocess.run(
        [
            "/usr/bin/python3",
            "-I",
            "-S",
            "-c",
            "import sys; sys.path.insert(0, '.'); from delivery_toolchain.release.release_lease import parse_gcs_state_uri",
        ],
        cwd=ROOT,
        env={"PATH": "/usr/bin:/bin"},
        capture_output=True,
        text=True,
        check=False,
    )
    assert bare_proc.returncode != 0
    assert "ModuleNotFoundError" in bare_proc.stderr

    uv_bin = shutil.which("uv") or str(Path.home() / ".local" / "bin" / "uv")
    assert Path(uv_bin).is_file(), "uv binary is required to run workflow step cleanly"
    clean_path = f"{Path(uv_bin).parent}:/usr/bin:/bin"
    admission = _release_jobs()["admission"]
    step = _named_step(admission, "Validate shared lease store configuration")
    env = {
        "PATH": clean_path,
        "HOME": str(Path.home()),
        "RELEASE_ENVIRONMENT": environment if environment in ("dev", "staging", "production") else "dev",
        "RELEASE_LEASE_STATE_URI": active_uri,
        "PRODUCTION_LEASE_STATE_URI": prod_uri,
    }
    proc = subprocess.run(
        ["bash", "-c", step["run"]],
        cwd=ROOT,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == expected_rc, proc.stdout + proc.stderr
    if expected_err:
        assert expected_err in proc.stderr, proc.stderr


def test_environment_inputs_support_dev_staging_production() -> None:
    """The unified Runtime Release workflow must support dev, staging, and production."""
    parsed = yaml.safe_load((WORKFLOW_DIR / "deploy-dev.yml").read_text(encoding="utf-8"))
    on_block = parsed.get("on") or parsed.get(True)
    env_input = on_block["workflow_dispatch"]["inputs"]["environment"]
    assert env_input["type"] == "choice"
    assert set(env_input["options"]) == {"dev", "staging", "production"}


def test_build_once_job_exists_and_precedes_deploy() -> None:
    """A first dispatch builds once; later dispatches reuse immutable refs."""
    parsed = yaml.safe_load((WORKFLOW_DIR / "deploy-dev.yml").read_text(encoding="utf-8"))
    jobs = parsed["jobs"]
    assert "build" in jobs
    assert "deploy" in jobs
    assert "build" in _needs(jobs["deploy"])

    # Build job must perform secret scan, SAST scan, SBOM, and E2E operational proof
    build_steps = jobs["build"]["steps"]
    build_runs = [
        step.get("run", "")
        for step in build_steps
        if isinstance(step, dict) and isinstance(step.get("run"), str)
    ]
    assert any("secret_scan.py" in run for run in build_runs)
    assert any("sast_scan.py" in run for run in build_runs)
    assert any("generate_sbom.py" in run for run in build_runs)
    assert any("verify_deployment_health_backup_rollback.py" in run for run in build_runs)

    build_if = jobs["build"].get("if", "")
    assert all(
        f"inputs.{name} == ''" in build_if
        for name in ("api_image", "web_image", "worker_image", "scheduler_image")
    )
    build_text = "\n".join(build_runs)
    assert "source product_ops/deployment/cloud_run_release_traffic.sh" in build_text
    assert "resolve_image_digest()" not in build_text
    assert "resolve_image_digest" in build_text
    assert "gcloud artifacts docker images describe" in (
        ROOT / "product_ops/deployment/cloud_run_release_traffic.sh"
    ).read_text(encoding="utf-8")
    assert "GITHUB_OUTPUT" in "\n".join(build_runs)
    assert set(jobs["build"]["outputs"]) == {
        "api_image",
        "web_image",
        "worker_image",
        "scheduler_image",
        # The manifest the Supervisor issues a lease against is a build output,
        # because nothing before the build can know it.
        "manifest_digest",
        "release_id",
    }

    deploy_if = jobs["deploy"].get("if", "")
    assert "needs.build.result == 'skipped'" in deploy_if


def test_deploy_job_configures_deploy_by_digest() -> None:
    """Deploy job must pass the build output or handoff input to the script."""
    parsed = yaml.safe_load((WORKFLOW_DIR / "deploy-dev.yml").read_text(encoding="utf-8"))
    deploy_env = parsed["jobs"]["deploy"]["env"]
    assert deploy_env.get("ODP_DEPLOY_BY_DIGEST") == "true"
    for name in ("API_IMAGE", "WEB_IMAGE", "WORKER_IMAGE", "SCHEDULER_IMAGE"):
        lower = name.lower()
        expected = "${{ needs.build.outputs." + lower + " || inputs." + lower + " }}"
        assert deploy_env[name] == expected

    deploy_runs = [
        step.get("run", "")
        for step in parsed["jobs"]["deploy"]["steps"]
        if isinstance(step, dict) and isinstance(step.get("run"), str)
    ]
    assert not any("docker build" in run for run in deploy_runs)


def test_image_handoff_inputs_are_all_or_none_immutable_refs() -> None:
    """The cross-environment handoff cannot mix tags, blanks, or components."""
    parsed = yaml.safe_load((WORKFLOW_DIR / "deploy-dev.yml").read_text(encoding="utf-8"))
    inputs = parsed.get("on", parsed.get(True))["workflow_dispatch"]["inputs"]
    image_names = {"api_image", "web_image", "worker_image", "scheduler_image"}
    assert image_names <= set(inputs)
    for name in image_names:
        assert inputs[name]["required"] is False
        assert inputs[name]["default"] == ""

    validation_step = next(
        step
        for step in parsed["jobs"]["admission"]["steps"]
        if isinstance(step, dict) and step.get("name") == "Validate immutable image handoff"
    )
    validation = validation_step["run"]
    assert "must be supplied together" in validation
    assert "@sha256:[0-9a-f]{64}" in validation


def test_deploy_script_uses_digest_refs_for_every_cloud_run_target() -> None:
    """The deploy script's immutable path cannot silently turn refs into tags."""
    script = _deploy_script_text()
    assert "@sha256:[0-9a-f]{64}" in script
    assert 'ODP_DEPLOY_BY_DIGEST:-false' in script
    assert '--image="${API_IMAGE}"' in script
    assert '--image="${WEB_IMAGE}"' in script
    assert '--image="${WORKER_IMAGE}"' in script
    assert '--image="${SCHEDULER_IMAGE}"' in script
    assert "deploy-by-digest requires immutable image reference" in script


OWN_REGISTRY_ERROR = (
    "production deploys only images in its own registry "
    "asia-east1-docker.pkg.dev/project-under-test/runtime;"
)


@pytest.mark.parametrize("deploy_environment", ["prod", "production", "dev"])
@pytest.mark.parametrize(
    ("deploy_by_digest", "skip_build", "image_override", "image_error"),
    [
        pytest.param(None, False, None, None, id="unset-mode"),
        pytest.param("false", False, None, None, id="false-mode"),
        pytest.param(None, True, None, None, id="skip-build-with-tags"),
        pytest.param("true", False, None, None, id="four-digests"),
        pytest.param(
            "true", False, ("API_IMAGE", None),
            "API_IMAGE is required for deploy-by-digest", id="missing-image",
        ),
        pytest.param(
            "true", True, ("SCHEDULER_IMAGE", "registry.invalid/scheduler:mutable"),
            "deploy-by-digest requires immutable image reference", id="mutable-image",
        ),
        # ODP-PROD-IMAGE-PROMOTION-001: production deploys only from its own
        # registry; dev keeps accepting whatever digest reference it is handed.
        pytest.param(
            "true", False,
            ("WEB_IMAGE", "asia-east1-docker.pkg.dev/staging-project/oday-plus-dev/web@sha256:" + "b" * 64),
            OWN_REGISTRY_ERROR, id="staging-registry-image",
        ),
        pytest.param(
            "true", False,
            ("WORKER_IMAGE", "asia-east1-docker.pkg.dev/project-under-test/runtime-other/worker@sha256:" + "b" * 64),
            OWN_REGISTRY_ERROR, id="lookalike-repository-image",
        ),
    ],
)
def test_deploy_script_production_refuses_the_tag_build_path(
    tmp_path: Path,
    deploy_environment: str,
    deploy_by_digest: str | None,
    skip_build: bool,
    image_override: tuple[str, str | None] | None,
    image_error: str | None,
) -> None:
    # Run the complete existing shell, as the deployment config-gate tests do.
    # Only its preflight stub succeeds. Stop at the first subsequent mktemp,
    # after the real mode/image branch but before any build or cloud command.
    trace = tmp_path / "deployment-tool-calls.txt"
    for command in ("python3", "uv", "gcloud", "docker", "mktemp"):
        stub = tmp_path / command
        stub.write_text(
            '#!/bin/sh\n'
            f'printf "%s\\n" "{command}" >> "$DEPLOY_GUARD_TOOL_TRACE"\n'
            f'exit {0 if command == "uv" else 97}\n',
            encoding="utf-8",
        )
        stub.chmod(0o755)

    # Do not inherit credentials, mode flags or shell startup hooks from the
    # test runner; every executable reachable through PATH is a recording stub.
    env = {
        "PATH": str(tmp_path),
        "DEPLOY_GUARD_TOOL_TRACE": str(trace),
        "ODP_DEPLOY_ENV": deploy_environment,
        "ODAY_RELEASE_SHA": "a" * 40,
        "ODP_RELEASE_PROFILE": "full",
        "API_SERVICE": "oday-api",
        "WEB_SERVICE": "oday-web",
        "MIGRATION_JOB": "oday-migrate",
        "WORKER_JOB": "oday-worker",
        "SCHEDULER_JOB": "oday-scheduler",
        "WORKER_SCHEDULE_NAME": "oday-worker-trigger",
        "SCHEDULER_SCHEDULE_NAME": "oday-scheduler-trigger",
        "ODP_CLOUD_SCHEDULER_SERVICE_ACCOUNT": "scheduler@example.test",
        "ODP_OPERATOR_SMOKE_SERVICE_ACCOUNT": "smoke@example.test",
        "ODP_WORKER_CRON": "*/5 * * * *",
        "ODP_SCHEDULER_CRON": "0 * * * *",
        "ODP_SCHEDULER_TIME_ZONE": "Asia/Taipei",
        "ODP_FORECAST_ENGINE": "statsforecast",
        "ODP_FORECAST_MODEL": "seasonal_naive",
        "ODP_TENANT_ID": "tenant-test",
        "ODP_AUTH_MODE": "local",
        "ODP_PROD_DEPLOY_URL": "https://web.example.test",
        "ODP_PROD_API_URL": "https://api.example.test",
        "ODP_INTAKE_CURSOR_SIGNING_KEY_SECRET": "oday-prod-intake-cursor-signing-key:1",
        # Production refuses to deploy below two warm instances.
        "ODP_CLOUD_RUN_MIN_INSTANCES": "2",
        "GCP_PROJECT": "project-under-test",
        "GCP_REGION": "asia-east1",
        "GCP_AR_REPO": "runtime",
    }
    if deploy_environment in {"prod", "production"}:
        env.update(
            ODP_PROD_VPC_NETWORK="oday-prod-vpc",
            ODP_PROD_VPC_SUBNETWORK="oday-prod-asia-east1",
            ODP_CLOUD_RUN_VPC_EGRESS="all-traffic",
        )
    for name in ("API_IMAGE", "WEB_IMAGE", "WORKER_IMAGE", "SCHEDULER_IMAGE"):
        # The environment's own registry: production refuses any other one.
        image = f"asia-east1-docker.pkg.dev/project-under-test/runtime/{name.lower()}"
        suffix = "@sha256:" + "b" * 64 if deploy_by_digest == "true" else ":mutable"
        env[name] = image + suffix
    if deploy_by_digest is not None:
        env["ODP_DEPLOY_BY_DIGEST"] = deploy_by_digest
    if skip_build:
        env["ODP_SKIP_BUILD"] = "true"
    if image_override is not None:
        name, value = image_override
        if value is None:
            env.pop(name)
        else:
            env[name] = value

    result = subprocess.run(
        ["/bin/bash", str(DEPLOY_SCRIPT)],
        cwd=ROOT, env=env, capture_output=True, text=True, check=False, timeout=10,
    )
    expected_error = image_error
    if image_error == OWN_REGISTRY_ERROR and deploy_environment not in {"prod", "production"}:
        expected_error = None
    if deploy_environment in {"prod", "production"} and deploy_by_digest != "true":
        expected_error = "production deployment requires ODP_DEPLOY_BY_DIGEST=true"
    calls = trace.read_text(encoding="utf-8").splitlines()
    if expected_error is not None:
        assert result.returncode == 1, result.stdout + result.stderr
        assert expected_error in result.stderr
        assert calls == ["uv"]
    else:
        assert result.returncode == 97, result.stdout + result.stderr
        assert "Deployment details:" in result.stdout
        assert calls == ["uv", "mktemp"]


def test_deploy_script_applies_optional_vpc_network_args_to_every_cloud_run_target() -> None:
    """Every service/job must share the release entrypoint's VPC binding."""
    script = _deploy_script_text()
    network_args = '"${CLOUD_RUN_NETWORK_ARGS[@]}"'
    targets = (
        'gcloud run jobs create "${job}"',
        'gcloud run jobs deploy "${MIGRATION_CANDIDATE_JOB}"',
        'gcloud run deploy "${API_SERVICE}"',
        'gcloud run jobs deploy "${SCHEDULER_CANDIDATE_JOB}"',
        'gcloud run jobs deploy "${WORKER_CANDIDATE_JOB}"',
        'gcloud run deploy "${WEB_SERVICE}"',
    )

    assert script.count(network_args) == len(targets)
    for target in targets:
        start = script.index(target)
        end = script.index("\n\n", start)
        assert network_args in script[start:end], target


def test_deploy_script_rejects_partial_or_invalid_vpc_config_before_cloud_run() -> None:
    """Binding mistakes must fail before any Cloud Run mutation is possible.

    Two mutually exclusive modes share the entrypoint: a Serverless VPC Access
    connector, or Direct VPC egress through `ODP_PROD_VPC_NETWORK` +
    `ODP_PROD_VPC_SUBNETWORK` (the shape `infra/terraform/cloud_run.tf`
    declares for production, which creates no connector). A half of either, both
    at once, an egress mode with no binding, or a binding with no egress mode all
    have to be refused up front, where the message names the variable.
    """
    script = _deploy_script_text()
    first_cloud_run_call = script.index("gcloud run ")
    guard_end = script.index("CLOUD_RUN_NETWORK_ARGS=()")
    assembly_end = script.index("esac", guard_end)

    assert "ODP_PROD_VPC_SUBNETWORK is required with ODP_PROD_VPC_NETWORK" in script
    assert "ODP_PROD_VPC_NETWORK is required with ODP_PROD_VPC_SUBNETWORK" in script
    assert (
        "ODP_CLOUD_RUN_VPC_CONNECTOR and ODP_PROD_VPC_NETWORK/ODP_PROD_VPC_SUBNETWORK "
        "are mutually exclusive" in script
    )
    assert "ODP_CLOUD_RUN_VPC_EGRESS is required with the ${CLOUD_RUN_VPC_MODE} VPC binding" in script
    assert (
        "ODP_CLOUD_RUN_VPC_CONNECTOR or ODP_PROD_VPC_NETWORK+ODP_PROD_VPC_SUBNETWORK "
        "is required with ODP_CLOUD_RUN_VPC_EGRESS" in script
    )
    assert "all|all-traffic|private-ranges-only" in script
    assert (
        "sources-off deploy requires a VPC binding: ODP_CLOUD_RUN_VPC_CONNECTOR or "
        "ODP_PROD_VPC_NETWORK+ODP_PROD_VPC_SUBNETWORK" in script
    )
    assert "sources-off deploy requires ALL_TRAFFIC VPC egress" in script
    # The hard `:?` demand for a connector is gone; a Direct VPC deploy has none.
    assert "sources-off deploy requires ODP_CLOUD_RUN_VPC_CONNECTOR" not in script
    assert guard_end < assembly_end < first_cloud_run_call


def test_deploy_script_assembles_direct_vpc_egress_args_without_a_connector() -> None:
    """Production reaches the VPC by `--network/--subnet`, never by a connector name.

    Filling the network name into `ODP_CLOUD_RUN_VPC_CONNECTOR` would make gcloud
    send `--vpc-connector=<network>` and be rejected by the Cloud Run API, so the
    two modes must assemble disjoint flag sets from disjoint variables.
    """
    script = _deploy_script_text()
    case_start = script.index('case "${CLOUD_RUN_VPC_MODE}" in')
    case_end = script.index("esac", case_start)
    assembly = script[case_start:case_end]
    connector_branch = assembly[assembly.index("connector)") : assembly.index("direct-vpc)")]
    direct_branch = assembly[assembly.index("direct-vpc)") :]

    assert '"--vpc-connector=${ODP_CLOUD_RUN_VPC_CONNECTOR}"' in connector_branch
    assert '"--vpc-egress=${ODP_CLOUD_RUN_VPC_EGRESS}"' in connector_branch
    assert "--network=" not in connector_branch
    assert "--subnet=" not in connector_branch

    assert '"--network=${ODP_PROD_VPC_NETWORK}"' in direct_branch
    assert '"--subnet=${ODP_PROD_VPC_SUBNETWORK}"' in direct_branch
    assert '"--vpc-egress=${ODP_CLOUD_RUN_VPC_EGRESS}"' in direct_branch
    assert "--vpc-connector" not in direct_branch

    # The mode is decided from the same variable names the binding gate checks,
    # so gate, script and GitHub environment agree on one vocabulary.
    for name in VPC_BINDING_VARIABLES:
        assert f"${{{name}:-}}" in script, name
    assert set(VPC_BINDING_MODES["direct_vpc"]) == {"ODP_PROD_VPC_NETWORK", "ODP_PROD_VPC_SUBNETWORK"}
    # No network name is hard-coded; it always comes from the bound environment.
    assert "oday-prod-runtime" not in script


def test_deploy_job_passes_optional_vpc_config_through_environment() -> None:
    """The single Runtime Release entrypoint receives environment-scoped vars.

    Both binding modes are wired from `vars.*` so the bound environment, not the
    workflow, decides which one resolves. The build phase never opens a network
    and wires no binding at all; it keeps only the egress mode, which the
    sources-off handoff records.
    """
    parsed = yaml.safe_load((WORKFLOW_DIR / "deploy-dev.yml").read_text(encoding="utf-8"))
    deploy_env = parsed["jobs"]["deploy"]["env"]
    build_env = parsed["jobs"]["build"]["env"]

    for name in (*VPC_BINDING_VARIABLES, "ODP_CLOUD_RUN_VPC_EGRESS"):
        assert deploy_env[name] == "${{ vars." + name + " }}", name
    for name in VPC_BINDING_VARIABLES:
        assert name not in build_env, f"the build phase has no use for {name}"
    assert build_env["ODP_CLOUD_RUN_VPC_EGRESS"] == "${{ vars.ODP_CLOUD_RUN_VPC_EGRESS }}"


def test_deploy_job_passes_the_production_live_e2e_origins_from_the_bound_environment() -> None:
    """`ODP_PROD_DEPLOY_URL` reaches the deploy script only via the `production` binding.

    The script selects the production live E2E origins on `ODP_DEPLOY_ENV`, and
    that value is the workflow input itself, so there is no expression here that
    could resolve `production` to another environment's URL.
    """
    parsed = yaml.safe_load((WORKFLOW_DIR / "deploy-dev.yml").read_text(encoding="utf-8"))
    deploy_job = parsed["jobs"]["deploy"]
    deploy_env = deploy_job["env"]

    assert deploy_job["environment"]["name"] == "${{ inputs.environment }}"
    assert deploy_env["ODP_DEPLOY_ENV"] == "${{ inputs.environment }}"
    assert deploy_env["ODP_PROD_DEPLOY_URL"] == "${{ vars.ODP_PROD_DEPLOY_URL }}"
    assert deploy_env["ODP_PROD_API_URL"] == "${{ vars.ODP_PROD_API_URL }}"
    assert deploy_env["ODP_PROD_API_INVOKER_GROUP"] == "${{ vars.ODP_PROD_API_INVOKER_GROUP }}"
    assert deploy_env["ODP_INTAKE_CURSOR_SIGNING_KEY_SECRET"] == "${{ vars.ODP_INTAKE_CURSOR_SIGNING_KEY_SECRET }}"
    for name in ("ODP_DEV_DEPLOY_URL", "ODP_STAGING_DEPLOY_URL", "ODP_STAGING_API_URL"):
        assert name not in deploy_env, f"{name} must not be a fallback origin for the deploy script"


def test_deploy_job_passes_the_warm_minimum_from_the_bound_environment() -> None:
    """Production owns its Cloud Run services in the deploy path (owner decision
    2026-11-20), so the warm minimum must reach the deploy script from the bound
    environment, and the script must refuse production below two."""
    parsed = yaml.safe_load((WORKFLOW_DIR / "deploy-dev.yml").read_text(encoding="utf-8"))
    deploy_job = parsed["jobs"]["deploy"]
    assert deploy_job["environment"]["name"] == "${{ inputs.environment }}"
    assert deploy_job["env"]["ODP_CLOUD_RUN_MIN_INSTANCES"] == "${{ vars.ODP_CLOUD_RUN_MIN_INSTANCES }}"
    deploy_step = _named_step(deploy_job, "Deploy Cloud Run by immutable digest")
    assert deploy_step["run"] == "./product_ops/deployment/deploy_cloud_run_waji.sh"
    assert "ODP_CLOUD_RUN_MIN_INSTANCES" not in deploy_step.get("env", {}), "one source: the job env"

    script = _deploy_script_text()
    guard = script.index("production requires ODP_CLOUD_RUN_MIN_INSTANCES of at least 2")
    block = script[script.rindex("case \"${ODP_DEPLOY_ENV}\" in", 0, guard) : guard]
    assert "prod|production)" in block
    assert '[ -z "${CLOUD_RUN_MIN_INSTANCES}" ]' in block
    assert "-lt 2" in block
    # The dev default of one warm instance is unchanged.
    assert (
        'if [ -z "${CLOUD_RUN_MIN_INSTANCES}" ] && [ "${ODP_DEPLOY_ENV}" = "dev" ]; then\n'
        "  CLOUD_RUN_MIN_INSTANCES=1\n"
    ) in script


def test_sources_off_probe_persists_and_validates_the_runtime_receipt() -> None:
    """A successful probe must be the observed container receipt, not a local claim."""
    script = _deploy_script_text()

    assert "capture_public_egress_probe_receipt" in script
    assert "gcloud logging read" in script
    assert "validate_sources_off_probe_receipt" in script
    assert script.index("capture_public_egress_probe_receipt") < script.index(
        "upsert_scheduler_trigger"
    )


# --------------------------------------------------------------------------
# ODP-PROD-DEPLOY-SAFETY-001: production pre-switch state, pre-migration
# backup, and a staging closeout that defers instead of failing the release.
#
# The step scripts are executed against a fake `gcloud` on PATH, so the tests
# exercise the shell the hosted runner would run, not a restatement of it.
# --------------------------------------------------------------------------

PROD_RELEASE_SHA = "a" * 40
PROD_STATE_STEP = "Capture pre-switch production blue-green state"
PROD_STATE_UPLOAD = "Publish pre-switch production blue-green state"
PROD_BACKUP_STEP = "Take pre-migration production Cloud SQL backup"
PROD_BACKUP_UPLOAD = "Publish production pre-migration Cloud SQL backup record"
DEPLOY_SCRIPT_STEP = "Deploy Cloud Run by immutable digest"
WATCH_STEP = "Read and verify production watch receipt with staging identity"
CLOSEOUT_CLEANUP_STEP = "Cleanup staging after verified production watch closeout"

FAKE_GCLOUD = r"""#!/usr/bin/env bash
# Records every call; behaviour comes from FAKE_* variables set by the test.
printf '%s\n' "$*" >> "${FAKE_GCLOUD_LOG}"
case "$1 $2 $3" in
  "run services list")
    for arg in "$@"; do
      case "${arg}" in
        --filter=metadata.name=*)
          name="${arg#--filter=metadata.name=}"
          [ -n "${FAKE_LIST_FAIL:-}" ] && { echo "permission denied" >&2; exit 1; }
          case " ${FAKE_PRESENT_SERVICES:-} " in *" ${name} "*) echo "${name}" ;; esac
          ;;
      esac
    done
    exit 0 ;;
  "run services describe")
    cat "${FAKE_DESCRIBE_DIR}/$4.json"; exit 0 ;;
  "scheduler jobs list")
    exit 0 ;;
  "sql backups create")
    [ -n "${FAKE_BACKUP_CREATE_FAIL:-}" ] && { echo "operation failed" >&2; exit 1; }
    for arg in "$@"; do
      case "${arg}" in --description=*) printf '%s' "${arg#--description=}" > "${FAKE_DESCRIPTION_FILE}" ;; esac
    done
    exit 0 ;;
  "sql backups list")
    [ -n "${FAKE_BACKUP_LIST_FAIL:-}" ] && { echo "listing failed" >&2; exit 1; }
    python3 - <<'PY'
import json, os
description = open(os.environ["FAKE_DESCRIPTION_FILE"]).read() if os.path.exists(os.environ["FAKE_DESCRIPTION_FILE"]) else ""
rows = [{"id": "1700000000000", "status": "SUCCESSFUL", "type": "AUTOMATED", "description": ""}]
if description:
    rows.append({
        "id": "1729760000000",
        "status": os.environ.get("FAKE_BACKUP_STATUS", "SUCCESSFUL"),
        "type": os.environ.get("FAKE_BACKUP_TYPE", "ON_DEMAND"),
        "instance": json.loads(os.environ.get("FAKE_BACKUP_INSTANCE_JSON", '"oday-prod-sql"')),
        "description": description,
        "windowStartTime": "2026-10-24T00:00:00Z",
        "endTime": "2026-10-24T00:01:00Z",
        "selfLink": "https://private-provider-row-never-publish.invalid/backup",
    })
    if os.environ.get("FAKE_BACKUP_INSTANCE_MISSING"):
        del rows[-1]["instance"]
    if os.environ.get("FAKE_BACKUP_ID_MISSING"):
        del rows[-1]["id"]
    if os.environ.get("FAKE_BACKUP_DUPLICATE"):
        contradictory = dict(rows[-1], instance="private-contradictory-instance-never-publish")
        rows.insert(1 if os.environ["FAKE_BACKUP_DUPLICATE"] == "first" else len(rows), contradictory)
print(json.dumps(rows))
PY
    exit 0 ;;
  "storage objects describe")
    case "${FAKE_WATCH_RECEIPT:-absent}" in
      absent) echo "ERROR: (gcloud.storage.objects.describe) gs://watch/receipt.json not found: 404." >&2; exit 1 ;;
      forbidden) echo "ERROR: HTTPError 403: caller does not have storage.objects.get access" >&2; exit 1 ;;
      *) echo "receipt.json"; exit 0 ;;
    esac ;;
esac
if [ "$1 $2" = "storage cp" ]; then
  cp "${FAKE_WATCH_RECEIPT}" "$4"; exit 0
fi
echo "unexpected gcloud call: $*" >&2
exit 2
"""

FAKE_UV = """#!/usr/bin/env bash
# `uv run --frozen python ...` -> the test interpreter, from the repository root.
[ "$1" = run ] && shift
[ "$1" = --frozen ] && shift
[ "$1" = python ] && shift
exec "${FAKE_PYTHON}" "$@"
"""


def _deploy_job() -> dict:
    return _release_jobs()["deploy"]


def _step_index(job: dict, name: str) -> int:
    return next(index for index, step in enumerate(_job_steps(job)) if step.get("name") == name)


@pytest.fixture
def fake_cloud(tmp_path: Path) -> dict[str, object]:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    (bin_dir / "gcloud").write_text(FAKE_GCLOUD, encoding="utf-8")
    (bin_dir / "gcloud").chmod(0o755)
    (bin_dir / "uv").write_text(FAKE_UV, encoding="utf-8")
    (bin_dir / "uv").chmod(0o755)
    runner_temp = tmp_path / "runner-temp"
    runner_temp.mkdir()
    receipts = tmp_path / "receipts"
    describe_dir = tmp_path / "describe"
    describe_dir.mkdir()
    env = {
        "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}",
        "HOME": str(tmp_path),
        "PYTHONPATH": str(ROOT),
        "FAKE_PYTHON": sys.executable,
        "FAKE_GCLOUD_LOG": str(tmp_path / "gcloud.log"),
        "FAKE_DESCRIBE_DIR": str(describe_dir),
        "FAKE_DESCRIPTION_FILE": str(tmp_path / "backup-description"),
        "RUNNER_TEMP": str(runner_temp),
        "RELEASE_RECEIPT_DIR": str(receipts),
        "GITHUB_OUTPUT": str(tmp_path / "github-output"),
        "GITHUB_STEP_SUMMARY": str(tmp_path / "step-summary"),
        "GITHUB_RUN_ID": "4242",
        "GITHUB_RUN_ATTEMPT": "1",
        "ODAY_RELEASE_SHA": PROD_RELEASE_SHA,
        "MANIFEST_DIGEST": "sha256:" + "b" * 64,
        "GCP_PROJECT": "oday-prod",
        "GCP_REGION": "asia-east1",
        "GCP_CLOUD_SQL_INSTANCE": "oday-prod:asia-east1:oday-prod-sql",
        "API_SERVICE": "odp-api",
        "WEB_SERVICE": "odp-web",
        "WORKER_SCHEDULE_NAME": "worker-trigger",
        "SCHEDULER_SCHEDULE_NAME": "scheduler-trigger",
    }
    return {"env": env, "tmp": tmp_path, "receipts": receipts, "describe_dir": describe_dir}


def _run_step(job: dict, name: str, env: dict[str, str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["bash", "-c", str(_named_step(job, name)["run"])],
        cwd=ROOT,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )


def _outputs(fake: dict[str, object]) -> dict[str, str]:
    path = Path(fake["env"]["GITHUB_OUTPUT"])  # type: ignore[index]
    if not path.exists():
        return {}
    return dict(line.split("=", 1) for line in path.read_text(encoding="utf-8").splitlines() if "=" in line)


def _gcloud_calls(fake: dict[str, object]) -> list[str]:
    log = Path(fake["env"]["FAKE_GCLOUD_LOG"])  # type: ignore[index]
    return log.read_text(encoding="utf-8").splitlines() if log.exists() else []


def _describe(fake: dict[str, object], service: str, traffic: list[dict[str, object]]) -> None:
    description = {
        "metadata": {"name": service},
        "spec": {"template": {"spec": {"containers": [{"env": [{"name": "ODP_TENANT_ID", "value": "tenant-secret-value"}]}]}}},
        "status": {"url": f"https://{service}.run.app", "traffic": traffic},
    }
    (fake["describe_dir"] / f"{service}.json").write_text(json.dumps(description), encoding="utf-8")  # type: ignore[operator]


def test_production_pre_switch_state_is_captured_and_published_before_the_cutover() -> None:
    job = _deploy_job()
    steps = _job_steps(job)
    capture = _named_step(job, PROD_STATE_STEP)
    upload = _named_step(job, PROD_STATE_UPLOAD)
    deploy_index = _step_index(job, DEPLOY_SCRIPT_STEP)

    assert capture.get("if") == "${{ inputs.environment == 'production' }}"
    assert upload.get("if") == "${{ inputs.environment == 'production' }}"
    assert _step_index(job, PROD_STATE_STEP) < _step_index(job, PROD_STATE_UPLOAD) < deploy_index
    # Nothing re-captures "blue" after the switch: that recorded green.
    after_deploy = [step for step in steps[deploy_index + 1 :] if "bluegreen_release.py" in str(step.get("run", ""))]
    assert after_deploy == []
    assert sum("bluegreen_release.py" in str(step.get("run", "")) for step in steps) == 1
    # A capture failure must stop the deploy: no continue-on-error, no always().
    assert "continue-on-error" not in capture
    assert "always()" not in str(capture.get("if"))

    run = str(capture["run"])
    assert '--output-dir "${state_dir}"' in run
    assert 'state_dir="${RELEASE_RECEIPT_DIR}/production-bluegreen-state"' in run
    assert "RUNNER_TEMP" not in run
    # Top-level options precede the subcommand, or argparse refuses the call.
    assert run.index('--project "${GCP_PROJECT}"') < run.index("capture-state")

    assert upload["uses"] == "actions/upload-artifact@v4"
    assert upload["with"]["name"] == (
        "production-bluegreen-prerelease-state-${{ inputs.release_sha }}-${{ github.run_attempt }}"
    )
    assert upload["with"]["path"] == ".odp_data/release/production-bluegreen-state/"
    assert upload["with"]["if-no-files-found"] == "error"
    assert upload["with"]["retention-days"] == 90


def test_pre_switch_capture_step_writes_a_redacted_relocatable_rollback_input(
    fake_cloud: dict[str, object],
) -> None:
    env = dict(fake_cloud["env"])  # type: ignore[arg-type]
    env["FAKE_PRESENT_SERVICES"] = "odp-api odp-web"
    _describe(fake_cloud, "odp-api", [{"revisionName": "odp-api-00007", "percent": 100}])
    _describe(fake_cloud, "odp-web", [{"revisionName": "odp-web-00007", "percent": 100}])

    result = _run_step(_deploy_job(), PROD_STATE_STEP, env)

    assert result.returncode == 0, result.stderr
    state_dir = fake_cloud["receipts"] / "production-bluegreen-state"  # type: ignore[operator]
    state = json.loads((state_dir / "release-state.json").read_text(encoding="utf-8"))
    assert state["release_id"] == "odp-" + PROD_RELEASE_SHA[:12]
    assert state["api_traffic_snapshot_path"] == "api-traffic.json"
    for name in ("api-traffic.json", "web-traffic.json", "release-state.json"):
        assert "tenant-secret-value" not in (state_dir / name).read_text(encoding="utf-8")
    assert _outputs(fake_cloud)["previous_release_present"] == "true"
    # Read-only: the capture never mutates production.
    assert all(" list " in f" {call} " or " describe " in f" {call} " for call in _gcloud_calls(fake_cloud))


def test_pre_switch_capture_step_admits_a_first_release_with_no_blue(
    fake_cloud: dict[str, object],
) -> None:
    env = dict(fake_cloud["env"])  # type: ignore[arg-type]
    env["FAKE_PRESENT_SERVICES"] = ""

    result = _run_step(_deploy_job(), PROD_STATE_STEP, env)

    assert result.returncode == 0, result.stderr
    state_dir = fake_cloud["receipts"] / "production-bluegreen-state"  # type: ignore[operator]
    api = json.loads((state_dir / "api-traffic.json").read_text(encoding="utf-8"))
    assert api["exists"] is False
    assert _outputs(fake_cloud)["previous_release_present"] == "false"


@pytest.mark.parametrize(
    ("present", "api_traffic", "list_fail"),
    [
        pytest.param("odp-api", [{"revisionName": "odp-api-1", "percent": 100}], "", id="half-present-target"),
        pytest.param(
            "odp-api odp-web",
            [{"revisionName": "odp-api-1", "percent": 60}],
            "",
            id="unrestorable-traffic-split",
        ),
        pytest.param("odp-api odp-web", [{"revisionName": "odp-api-1", "percent": 100}], "1", id="lookup-error"),
    ],
)
def test_pre_switch_capture_step_fails_closed(
    fake_cloud: dict[str, object], present: str, api_traffic: list[dict[str, object]], list_fail: str
) -> None:
    env = dict(fake_cloud["env"])  # type: ignore[arg-type]
    env["FAKE_PRESENT_SERVICES"] = present
    env["FAKE_LIST_FAIL"] = list_fail
    _describe(fake_cloud, "odp-api", api_traffic)
    _describe(fake_cloud, "odp-web", [{"revisionName": "odp-web-1", "percent": 100}])

    result = _run_step(_deploy_job(), PROD_STATE_STEP, env)

    assert result.returncode != 0
    assert "previous_release_present" not in _outputs(fake_cloud)


def test_production_backup_precedes_migrations_and_is_published() -> None:
    job = _deploy_job()
    backup = _named_step(job, PROD_BACKUP_STEP)
    upload = _named_step(job, PROD_BACKUP_UPLOAD)

    assert backup.get("id") == "prod-sql-backup"
    assert backup.get("if") == "${{ inputs.environment == 'production' }}"
    assert "continue-on-error" not in backup
    # The deploy script runs the migration job; the backup must exist first.
    assert _step_index(job, PROD_STATE_UPLOAD) < _step_index(job, PROD_BACKUP_STEP)
    assert _step_index(job, PROD_BACKUP_STEP) < _step_index(job, DEPLOY_SCRIPT_STEP)
    run = str(backup["run"])
    assert "gcloud sql backups create" in run
    assert '--instance="${sql_instance}"' in run
    assert "gcloud sql backups list" in run
    assert '"SUCCESSFUL"' in run

    assert upload["with"]["name"] == (
        "production-predeploy-cloud-sql-backup-${{ inputs.release_sha }}-${{ github.run_attempt }}"
    )
    assert upload["with"]["path"] == ".odp_data/release/production-predeploy-cloud-sql-backup.json"
    assert upload["with"]["if-no-files-found"] == "error"
    assert "steps.prod-sql-backup.outcome == 'success'" in upload["if"]
    assert job["outputs"]["production_backup_id"] == "${{ steps.prod-sql-backup.outputs.backup_id }}"


def test_backup_is_production_only_and_dev_auto_deploy_is_unchanged() -> None:
    job = _deploy_job()
    for name in (PROD_STATE_STEP, PROD_STATE_UPLOAD, PROD_BACKUP_STEP, PROD_BACKUP_UPLOAD):
        assert "inputs.environment == 'production'" in str(_named_step(job, name).get("if"))
    backups = [step for step in _job_steps(job) if "gcloud sql backups create" in str(step.get("run", ""))]
    assert len(backups) == 1


def test_backup_step_records_the_confirmed_backup_id(fake_cloud: dict[str, object]) -> None:
    env = dict(fake_cloud["env"])  # type: ignore[arg-type]

    result = _run_step(_deploy_job(), PROD_BACKUP_STEP, env)

    assert result.returncode == 0, result.stderr
    assert _outputs(fake_cloud)["backup_id"] == "1729760000000"
    receipt = json.loads(
        (fake_cloud["receipts"] / "production-predeploy-cloud-sql-backup.json").read_text(encoding="utf-8")  # type: ignore[operator]
    )
    assert receipt == {
        "kind": "production-predeploy-cloud-sql-backup",
        "environment": "production",
        "release_sha": PROD_RELEASE_SHA,
        "manifest_digest": env["MANIFEST_DIGEST"],
        "cloud_sql_instance": "oday-prod:asia-east1:oday-prod-sql",
        "instance": "oday-prod-sql",
        "backup_id": "1729760000000",
        "status": "SUCCESSFUL",
        "type": "ON_DEMAND",
        "description": f"odp-predeploy-{PROD_RELEASE_SHA[:12]}-run-4242-1",
        "window_start_time": "2026-10-24T00:00:00Z",
        "end_time": "2026-10-24T00:01:00Z",
        "github_run_id": "4242",
        "github_run_attempt": "1",
    }
    assert _gcloud_calls(fake_cloud) == [
        "sql backups create --instance=oday-prod-sql --project=oday-prod "
        f"--description={receipt['description']} --quiet",
        "sql backups list --instance=oday-prod-sql --project=oday-prod --format=json",
    ]
    assert "private-provider-row-never-publish" not in result.stdout + result.stderr


@pytest.mark.parametrize(
    "override",
    [
        pytest.param({"FAKE_BACKUP_CREATE_FAIL": "1"}, id="create-fails"),
        pytest.param({"FAKE_BACKUP_LIST_FAIL": "1"}, id="list-fails"),
        pytest.param({"FAKE_BACKUP_STATUS": "FAILED"}, id="backup-not-successful"),
        pytest.param({"FAKE_BACKUP_STATUS": "RUNNING"}, id="backup-not-finished"),
        pytest.param({"FAKE_BACKUP_TYPE": "AUTOMATED"}, id="not-on-demand"),
        pytest.param({"FAKE_BACKUP_ID_MISSING": "1"}, id="missing-backup-id"),
        pytest.param({"FAKE_BACKUP_INSTANCE_JSON": '"private-wrong-instance-never-publish"'}, id="wrong-instance"),
        pytest.param({"FAKE_BACKUP_INSTANCE_MISSING": "1"}, id="missing-instance"),
        pytest.param({"FAKE_BACKUP_INSTANCE_JSON": '""'}, id="empty-instance"),
        pytest.param({"FAKE_BACKUP_INSTANCE_JSON": '" oday-prod-sql "'}, id="untrimmed-instance"),
        pytest.param({"FAKE_BACKUP_INSTANCE_JSON": '"ODAY-PROD-SQL"'}, id="case-sensitive-instance"),
        pytest.param({"FAKE_BACKUP_INSTANCE_JSON": '"oday-prod:asia-east1:oday-prod-sql"'}, id="full-binding-not-name"),
        pytest.param({"FAKE_BACKUP_INSTANCE_JSON": "null"}, id="null-instance"),
        pytest.param({"FAKE_BACKUP_INSTANCE_JSON": "true"}, id="boolean-instance"),
        pytest.param({"FAKE_BACKUP_INSTANCE_JSON": "123"}, id="numeric-instance"),
        pytest.param({"FAKE_BACKUP_INSTANCE_JSON": '["oday-prod-sql"]'}, id="array-instance"),
        pytest.param({"FAKE_BACKUP_INSTANCE_JSON": '{"name": "oday-prod-sql"}'}, id="object-instance"),
        pytest.param({"FAKE_BACKUP_DUPLICATE": "first"}, id="contradictory-duplicate-first"),
        pytest.param({"FAKE_BACKUP_DUPLICATE": "last"}, id="contradictory-duplicate-last"),
        pytest.param({"GCP_CLOUD_SQL_INSTANCE": "other-project:asia-east1:oday-prod-sql"}, id="foreign-instance"),
        pytest.param({"GCP_CLOUD_SQL_INSTANCE": "oday-prod:other-region:oday-prod-sql"}, id="foreign-region"),
        pytest.param({"GCP_CLOUD_SQL_INSTANCE": "oday-prod-sql"}, id="bare-instance-name"),
        pytest.param({"GCP_CLOUD_SQL_INSTANCE": ""}, id="unbound-instance"),
    ],
)
def test_backup_step_fails_closed_without_a_confirmed_backup(
    fake_cloud: dict[str, object], override: dict[str, str]
) -> None:
    env = dict(fake_cloud["env"])  # type: ignore[arg-type]
    env.update(override)

    result = _run_step(_deploy_job(), PROD_BACKUP_STEP, env)

    assert result.returncode != 0
    assert "backup_id" not in _outputs(fake_cloud)
    assert not (fake_cloud["receipts"] / "production-predeploy-cloud-sql-backup.json").exists()  # type: ignore[operator]
    summary = Path(env["GITHUB_STEP_SUMMARY"])
    assert not summary.exists() or not summary.read_text(encoding="utf-8")
    for private in (
        "private-provider-row-never-publish",
        "private-wrong-instance-never-publish",
        "private-contradictory-instance-never-publish",
    ):
        assert private not in result.stdout + result.stderr
    calls = _gcloud_calls(fake_cloud)
    if "GCP_CLOUD_SQL_INSTANCE" in override:
        assert calls == []
    else:
        # Refusing the readback does not undo the already-requested backup.
        assert len(calls) == (1 if "FAKE_BACKUP_CREATE_FAIL" in override else 2)
        assert calls[0].startswith("sql backups create --instance=oday-prod-sql --project=oday-prod ")
        if len(calls) == 2:
            assert calls[1] == "sql backups list --instance=oday-prod-sql --project=oday-prod --format=json"


def test_staging_closeout_defers_cleanup_until_a_watch_receipt_exists() -> None:
    closeout = _release_jobs()["staging_closeout"]
    watch = _named_step(closeout, WATCH_STEP)
    cleanup = _named_step(closeout, CLOSEOUT_CLEANUP_STEP)

    assert watch.get("id") == "watch-receipt"
    assert "continue-on-error" not in watch
    assert cleanup.get("if") == "${{ steps.watch-receipt.outputs.verified == 'true' }}"
    assert closeout["outputs"]["watch_verified"] == "${{ steps.watch-receipt.outputs.verified }}"
    # The staging-digest == production-digest binding runs on every attempt,
    # including one that defers, and before anything is deleted.
    bundle_index = _step_index(closeout, "Read staging recovery bundle with staging identity")
    assert bundle_index < _step_index(closeout, WATCH_STEP) < _step_index(closeout, CLOSEOUT_CLEANUP_STEP)
    bundle = _named_step(closeout, "Read staging recovery bundle with staging identity")
    assert 'tf["manifest_digest"] == os.environ["MANIFEST_DIGEST"]' in str(bundle["run"])
    assert "if" not in bundle
    upload = _named_step(closeout, "Upload staging closeout receipts")
    assert upload["with"]["name"].endswith("-${{ github.run_attempt }}")


def test_staging_closeout_absent_watch_receipt_defers_without_deleting(
    fake_cloud: dict[str, object],
) -> None:
    env = dict(fake_cloud["env"])  # type: ignore[arg-type]
    env.update(
        ODP_PRODUCTION_WATCH_CLOSEOUT_URI="gs://watch/receipt.json",
        STAGING_WATCH_RECEIPT=str(fake_cloud["tmp"] / "watch.json"),  # type: ignore[operator]
        STAGING_RELEASE_ID="odp-" + PROD_RELEASE_SHA[:12],
        FAKE_WATCH_RECEIPT="absent",
    )

    result = _run_step(_release_jobs()["staging_closeout"], WATCH_STEP, env)

    assert result.returncode == 0, result.stderr
    assert _outputs(fake_cloud)["verified"] == "false"
    assert "Staging closeout deferred" in result.stdout
    assert not any(call.startswith("storage cp") for call in _gcloud_calls(fake_cloud))


def test_staging_closeout_storage_errors_still_fail_closed(fake_cloud: dict[str, object]) -> None:
    env = dict(fake_cloud["env"])  # type: ignore[arg-type]
    env.update(
        ODP_PRODUCTION_WATCH_CLOSEOUT_URI="gs://watch/receipt.json",
        STAGING_WATCH_RECEIPT=str(fake_cloud["tmp"] / "watch.json"),  # type: ignore[operator]
        STAGING_RELEASE_ID="odp-" + PROD_RELEASE_SHA[:12],
        FAKE_WATCH_RECEIPT="forbidden",
    )

    result = _run_step(_release_jobs()["staging_closeout"], WATCH_STEP, env)

    assert result.returncode != 0
    assert "verified" not in _outputs(fake_cloud)


def test_staging_closeout_present_but_invalid_watch_receipt_fails(fake_cloud: dict[str, object]) -> None:
    receipt = fake_cloud["tmp"] / "stored-receipt.json"  # type: ignore[operator]
    receipt.write_text(
        json.dumps({"release_sha": "c" * 40, "status": "WATCH_PASSED", "status_code": 1}),
        encoding="utf-8",
    )
    env = dict(fake_cloud["env"])  # type: ignore[arg-type]
    env.update(
        ODP_PRODUCTION_WATCH_CLOSEOUT_URI="gs://watch/receipt.json",
        STAGING_WATCH_RECEIPT=str(fake_cloud["tmp"] / "watch.json"),  # type: ignore[operator]
        STAGING_RELEASE_ID="odp-" + PROD_RELEASE_SHA[:12],
        FAKE_WATCH_RECEIPT=str(receipt),
    )

    result = _run_step(_release_jobs()["staging_closeout"], WATCH_STEP, env)

    assert result.returncode != 0
    assert "Release SHA mismatch" in result.stderr
    assert "verified" not in _outputs(fake_cloud)


def test_staging_closeout_accepts_valid_real_metrics_watch_receipt_without_provider_secret(
    fake_cloud: dict[str, object],
) -> None:
    from datetime import UTC, datetime, timedelta

    from shared.observability.watch_window import record_deployment_watch_window_status

    tmp = fake_cloud["tmp"]  # type: ignore[assignment]
    api_digest = "sha256:" + "1" * 64
    web_digest = "sha256:" + "2" * 64
    manifest = tmp / "manifest.json"
    manifest.write_text(
        json.dumps(
            {
                "schema_version": 2,
                "release_id": "odp-" + PROD_RELEASE_SHA[:12],
                "candidate_sha": PROD_RELEASE_SHA,
                "manifest_digest": "sha256:" + "a" * 64,
                "components": {
                    "api": {"image": f"asia-east1-docker.pkg.dev/oday-prod/r/api@{api_digest}"},
                    "web": {"image": f"asia-east1-docker.pkg.dev/oday-prod/r/web@{web_digest}"},
                },
            }
        ),
        encoding="utf-8",
    )
    end_dt = datetime(2026, 11, 27, 6, 30, 0, tzinfo=UTC)
    start_dt = end_dt - timedelta(minutes=30)
    pts = [start_dt + timedelta(seconds=30), end_dt - timedelta(seconds=30)]

    def fake_gcp_transport(method: str, url: str, params=None, payload=None, headers=None):
        pr = params or {}
        if url.endswith("/services/oday-prod-api"):
            return 200, {"trafficStatuses": [{"revision": "oday-prod-api-00001-a", "percent": 100}]}
        if url.endswith("/services/oday-prod-web"):
            return 200, {"trafficStatuses": [{"revision": "oday-prod-web-00001-b", "percent": 100}]}
        if url.endswith("/revisions/oday-prod-api-00001-a"):
            return 200, {"containers": [{"image": f"asia-east1-docker.pkg.dev/oday-prod/r/api@{api_digest}"}]}
        if url.endswith("/revisions/oday-prod-web-00001-b"):
            return 200, {"containers": [{"image": f"asia-east1-docker.pkg.dev/oday-prod/r/web@{web_digest}"}]}
        flt = str(pr.get("filter") or "")
        svc = "oday-prod-api" if "oday-prod-api" in flt else "oday-prod-web"
        rev = "oday-prod-api-00001-a" if svc == "oday-prod-api" else "oday-prod-web-00001-b"
        if "request_count" in flt:
            return 200, {
                "timeSeries": [
                    {
                        "metric": {"type": "run.googleapis.com/request_count", "labels": {"response_code_class": "2xx"}},
                        "resource": {
                            "type": "cloud_run_revision",
                            "labels": {"project_id": "oday-prod", "location": "asia-east1", "service_name": svc, "revision_name": rev},
                        },
                        "points": [{"interval": {"endTime": ts.isoformat()}, "value": {"int64Value": "50"}} for ts in pts],
                    }
                ]
            }
        return 200, {
            "timeSeries": [
                {
                    "metric": {"type": "run.googleapis.com/request_latencies", "labels": {}},
                    "resource": {
                        "type": "cloud_run_revision",
                        "labels": {"project_id": "oday-prod", "location": "asia-east1", "service_name": svc, "revision_name": rev},
                    },
                    "points": [
                        {
                            "interval": {"endTime": ts.isoformat()},
                            "value": {
                                "distributionValue": {
                                    "count": "50",
                                    "bucketOptions": {"explicitBuckets": {"bounds": [100.0, 500.0, 5000.0]}},
                                    "bucketCounts": ["10", "40", "0", "0"],
                                }
                            },
                        }
                        for ts in pts
                    ],
                }
            ]
        }

    receipt = tmp / "stored-valid-receipt.json"
    record_deployment_watch_window_status(
        release_sha=PROD_RELEASE_SHA,
        start_time=start_dt,
        end_time=end_dt,
        gcp_project="oday-prod",
        gcp_region="asia-east1",
        api_service="oday-prod-api",
        web_service="oday-prod-web",
        manifest_path=manifest,
        receipt_path=receipt,
        query_transport=fake_gcp_transport,
    )

    env = dict(fake_cloud["env"])  # type: ignore[arg-type]
    env.pop("MONITORING_PROVIDER_SECRET", None)
    env.pop("ONCALL_PROVIDER_SECRET", None)
    env.update(
        ODP_PRODUCTION_WATCH_CLOSEOUT_URI="gs://watch/receipt.json",
        STAGING_WATCH_RECEIPT=str(tmp / "watch.json"),
        STAGING_RELEASE_ID="odp-" + PROD_RELEASE_SHA[:12],
        FAKE_WATCH_RECEIPT=str(receipt),
    )

    result = _run_step(_release_jobs()["staging_closeout"], WATCH_STEP, env)

    assert result.returncode == 0, result.stderr
    assert _outputs(fake_cloud)["verified"] == "true"


# --------------------------------------------------------------------------
# ODP-STAGING-RETAINED-CLEANUP-261117: operator cleanup of a held staging release
#
# A failed staging verification holds the release-scoped staging for forensics,
# and the only other cleanup caller runs after a production deploy. The
# `cleanup` phase destroys one held release through the same lifecycle command,
# under the staging environment's reviewers, and only when the protected
# recovery bundle and the hold receipt prove it was retained after a failed
# verification.
# --------------------------------------------------------------------------

RETAINED_CLEANUP_JOB = "staging_retained_cleanup"
RETAINED_HOLD_STEP = "Require a held failed staging release in the recovery bundle"
RETAINED_RECEIPT_STEP = "Require the hold receipt to record a failed verification"
RETAINED_CLEANUP_STEP = "Cleanup held staging release after failed verification"
RETAINED_SHA = "60cf786952c78e498372fa1ffb58d2c40860708c"
RETAINED_RELEASE_ID = "odp-" + RETAINED_SHA[:12]
RETAINED_STEM = RETAINED_RELEASE_ID + "-d1182418"


class _Inputs:
    def __init__(self, **values: str) -> None:
        self.__dict__.update(values)

    def __getattr__(self, name: str) -> str:  # undeclared/empty dispatch inputs
        return ""


class _Need:
    def __init__(self, result: str) -> None:
        self.result = result
        self.outputs = _Inputs(proceed="true")


def _jobs_that_run(phase: str, environment: str) -> list[str]:
    """Evaluate every job `if:` the way Actions would for one dispatch.

    `release_phase` is assumed to admit the inputs, so this isolates what the
    job conditions alone allow; a refusal there only removes more jobs.
    """

    inputs = _Inputs(phase=phase, environment=environment)
    results: dict[str, str] = {}
    for job_id, job in _release_jobs().items():
        needs = _needs(job)
        condition = str(job.get("if", "success()")).strip()
        if condition.startswith("${{"):
            condition = condition[3:-2]
        if "always()" not in condition and any(results[need] != "success" for need in needs):
            results[job_id] = "skipped"
            continue
        expression = (
            condition.replace("&&", " and ").replace("||", " or ")
            .replace("always()", "True").replace("success()", "True")
        )
        namespace = {
            "inputs": inputs,
            "needs": _Inputs(**{need: _Need(results[need]) for need in needs}),
        }
        results[job_id] = "success" if eval(expression, {}, namespace) else "skipped"  # noqa: S307
    return [job_id for job_id, result in results.items() if result == "success"]


def test_the_cleanup_phase_runs_only_the_retained_cleanup_job_and_only_for_staging() -> None:
    assert _jobs_that_run("cleanup", "staging") == ["release_phase", RETAINED_CLEANUP_JOB]
    assert _jobs_that_run("cleanup", "dev") == ["release_phase"]
    assert _jobs_that_run("cleanup", "production") == ["release_phase"]
    # And no other phase reaches it.
    assert RETAINED_CLEANUP_JOB not in _jobs_that_run("build", "staging")
    assert RETAINED_CLEANUP_JOB not in _jobs_that_run("deploy", "staging")
    assert RETAINED_CLEANUP_JOB not in _jobs_that_run("deploy", "production")
    assert RETAINED_CLEANUP_JOB not in _jobs_that_run("auto", "dev")
    # The evaluator itself still sees the existing lanes.
    assert _jobs_that_run("deploy", "production") == [
        "release_phase", "admission", "deploy", "staging_closeout",
    ]


def test_cleanup_shares_the_staging_deploy_concurrency_lane() -> None:
    workflow = yaml.safe_load(RELEASE_WORKFLOW.read_text(encoding="utf-8"))
    assert workflow["concurrency"]["group"] == (
        "runtime-release-${{ inputs.environment }}-${{ inputs.phase == 'build' && 'build' || 'deploy' }}"
    )
    assert workflow["concurrency"]["cancel-in-progress"] is False


def test_the_phase_gate_sees_every_input_cleanup_must_keep_at_its_default() -> None:
    from delivery_toolchain.release.check_release_phase import CLEANUP_INPUT_DEFAULTS

    workflow = yaml.safe_load(RELEASE_WORKFLOW.read_text(encoding="utf-8"))
    inputs = workflow.get("on", workflow.get(True))["workflow_dispatch"]["inputs"]
    # Everything a cleanup dispatch may not set is either a dedicated gate
    # argument or one of the defaults it checks; a new input must join one.
    dedicated = {
        "phase", "environment", "release_sha", "task_id", "release_lease",
        "manifest_run_id", "manifest_digest", "release_profile",
        "api_image", "web_image", "worker_image", "scheduler_image",
    }
    assert set(inputs) == dedicated | set(CLEANUP_INPUT_DEFAULTS)
    for name, default in CLEANUP_INPUT_DEFAULTS.items():
        assert str(inputs[name]["default"]).lower() == default

    step = _named_step(_release_jobs()["release_phase"], "Validate phase and artifact handoff preconditions")
    for name in CLEANUP_INPUT_DEFAULTS:
        variable = f"{name.upper()}_INPUT"
        assert step["env"][variable] == "${{ inputs." + name + " }}"
        assert f'--dispatch-input "{name}=${{{variable}}}"' in step["run"]


def test_retained_cleanup_binds_staging_authority_and_reuses_the_closeout_cleanup() -> None:
    jobs = _release_jobs()
    job = jobs[RETAINED_CLEANUP_JOB]
    closeout = jobs["staging_closeout"]

    assert job["environment"] == {"name": "staging"}
    assert job["needs"] == ["release_phase"]
    assert job["env"]["ODAY_RELEASE_SHA"] == CANDIDATE_SHA_EXPRESSION
    checkout = next(step for step in _job_steps(job) if str(step.get("uses", "")).startswith("actions/checkout@"))
    assert checkout["with"]["ref"] == CANDIDATE_SHA_EXPRESSION, (
        "the destroy must plan with the module version that created the state"
    )
    auth = next(step for step in _job_steps(job) if str(step.get("uses", "")).startswith("google-github-actions/auth@"))
    closeout_auth = next(
        step for step in _job_steps(closeout) if str(step.get("uses", "")).startswith("google-github-actions/auth@")
    )
    assert auth["with"] == closeout_auth["with"]
    assert auth["with"]["workload_identity_provider"] == "${{ vars.GCP_WORKLOAD_IDENTITY_PROVIDER }}"

    # Same release-scoped paths and bucket separation as the closeout.
    prepare = str(_named_step(job, "Prepare release-scoped staging retained cleanup paths")["run"])
    for line in (
        'staging_release_id="odp-${ODAY_RELEASE_SHA:0:12}"',
        'staging_backend_prefix="oday-plus/ephemeral-staging/${staging_release_id}"',
        'staging_bundle_uri="gs://${ODP_STAGING_RECOVERY_BUNDLE_BUCKET}/${staging_backend_prefix}/bundle"',
        '"${ODP_STAGING_RECOVERY_BUNDLE_BUCKET}" = "${ODP_STAGING_TERRAFORM_STATE_BUCKET}"',
    ):
        assert line in prepare

    # The destroy is the closeout's existing command, byte for byte.
    cleanup = _named_step(job, RETAINED_CLEANUP_STEP)
    assert cleanup["run"] == _named_step(closeout, CLOSEOUT_CLEANUP_STEP)["run"]
    assert "staging_lifecycle.py cleanup" in cleanup["run"]
    assert "--dry-run" not in cleanup["run"] and "--allow-empty" not in cleanup["run"]
    lifecycle_steps = [step for step in _job_steps(job) if "staging_lifecycle.py" in str(step.get("run", ""))]
    assert lifecycle_steps == [cleanup]
    assert "gcloud" not in cleanup["run"], "deletion goes through the lifecycle, never gcloud"

    order = [
        _step_index(job, "Read staging recovery bundle with staging identity"),
        _step_index(job, RETAINED_HOLD_STEP),
        _step_index(job, "Download the hold receipt of the run that retained the release"),
        _step_index(job, RETAINED_RECEIPT_STEP),
        _step_index(job, RETAINED_CLEANUP_STEP),
    ]
    assert order == sorted(order)
    for name in (RETAINED_HOLD_STEP, RETAINED_RECEIPT_STEP, RETAINED_CLEANUP_STEP):
        step = _named_step(job, name)
        assert "if" not in step and "continue-on-error" not in step

    download = _named_step(job, "Download the hold receipt of the run that retained the release")
    assert download["with"]["name"] == "runtime-release-staging-lifecycle-receipts"
    assert download["with"]["run-id"] == "${{ steps.retained-hold.outputs.hold_run_id }}"
    assert _named_step(job, RETAINED_HOLD_STEP)["id"] == "retained-hold"
    # The receipt it reads is the one the staging deploy's hold step writes.
    deploy_upload = _named_step(jobs["deploy"], "Upload staging lifecycle receipts")
    assert deploy_upload["with"]["name"] == download["with"]["name"]
    assert ".odp_data/release/staging-lifecycle-hold.json" in deploy_upload["with"]["path"]
    receipt_step = _named_step(job, RETAINED_RECEIPT_STEP)
    assert receipt_step["env"]["HOLD_RECEIPT"] == (
        download["with"]["path"] + "/staging-lifecycle-hold.json"
    )

    upload = _named_step(job, "Upload staging retained cleanup receipts")
    assert upload["if"] == "always()"
    assert ".odp_data/release/staging-lifecycle-cleanup.json" in upload["with"]["path"]


def _retained_bundle(fake: dict[str, object], *, hold: dict | None = None, **tfvars_overrides: str) -> Path:
    state_dir = fake["tmp"] / "state"  # type: ignore[operator]
    state_dir.mkdir()
    tfvars = {
        "release_id": RETAINED_RELEASE_ID,
        "candidate_sha": RETAINED_SHA,
        "created_at": "2026-11-15T09:32:33Z",
        "owner_task_id": "ODP-EPHEMERAL-STAGING-ROLLOUT-001",
    }
    tfvars.update(tfvars_overrides)
    files = {
        f"{RETAINED_STEM}.tfvars.json": tfvars,
        f"{RETAINED_STEM}.inventory.json": [{"raw_release_id": RETAINED_RELEASE_ID}],
        f"{RETAINED_STEM}.lifecycle.json": {
            "release_id": RETAINED_RELEASE_ID,
            "status": "created",
            "identity": {"release_id": RETAINED_RELEASE_ID, "candidate_sha": RETAINED_SHA},
        },
        "staging-terraform-outputs.json": {"release_id": RETAINED_RELEASE_ID, "staging_project_id": "odp-staging"},
    }
    if hold is not None:
        files[f"hold-43699516874-1-{RETAINED_STEM}.lifecycle.json"] = hold
    for name, value in files.items():
        (state_dir / name).write_text(json.dumps(value), encoding="utf-8")
    return state_dir


def _held(**overrides: object) -> dict:
    hold = {
        "release_id": RETAINED_RELEASE_ID,
        "status": "held",
        "identity": {
            "release_id": RETAINED_RELEASE_ID,
            "owner_task_id": "ODP-EPHEMERAL-STAGING-ROLLOUT-001",
            "created_at": "2026-11-15T09:32:33Z",
        },
    }
    hold.update(overrides)
    return hold


def _retained_env(fake: dict[str, object], state_dir: Path) -> dict[str, str]:
    env = dict(fake["env"])  # type: ignore[arg-type]
    env.update(
        STAGING_STATE_DIR=str(state_dir),
        STAGING_RELEASE_ID=RETAINED_RELEASE_ID,
        ODAY_RELEASE_SHA=RETAINED_SHA,
    )
    return env


def test_retained_cleanup_admits_a_bundle_held_by_a_failed_run(fake_cloud: dict[str, object]) -> None:
    state_dir = _retained_bundle(fake_cloud, hold=_held())
    result = _run_step(_release_jobs()[RETAINED_CLEANUP_JOB], RETAINED_HOLD_STEP, _retained_env(fake_cloud, state_dir))

    assert result.returncode == 0, result.stderr
    assert _outputs(fake_cloud) == {
        "hold_run_id": "43699516874",
        "hold_run_attempt": "1",
        "hold_owner_task_id": "ODP-EPHEMERAL-STAGING-ROLLOUT-001",
        "hold_sidecar_status": "held",
    }


def _verified_sidecar(**identity: str) -> dict:
    """The verify-time state the always() persist copies when hold was refused."""

    return {
        "release_id": RETAINED_RELEASE_ID,
        "status": "verified",
        "identity": {
            "release_id": RETAINED_RELEASE_ID,
            "candidate_sha": RETAINED_SHA,
            "owner_task_id": "odp-ephemeral-staging-rollout-001",
            **identity,
        },
    }


def test_retained_cleanup_admits_the_verified_state_a_refused_hold_left(fake_cloud: dict[str, object]) -> None:
    """Staging deploy 44261935709: failed after verify, hold refused 'verified'."""

    state_dir = _retained_bundle(fake_cloud, hold=_verified_sidecar())
    result = _run_step(_release_jobs()[RETAINED_CLEANUP_JOB], RETAINED_HOLD_STEP, _retained_env(fake_cloud, state_dir))

    assert result.returncode == 0, result.stderr
    assert _outputs(fake_cloud) == {
        "hold_run_id": "43699516874",
        "hold_run_attempt": "1",
        "hold_owner_task_id": "odp-ephemeral-staging-rollout-001",
        "hold_sidecar_status": "verified",
        "hold_expires_at_json": "null",
    }


@pytest.mark.parametrize(
    ("hold", "tfvars", "reason"),
    [
        (None, {}, "no hold sidecar"),
        # The always() hold persist copies whatever state the run left.
        (_verified_sidecar(candidate_sha="b" * 40), {}, "does not bind the release to release_sha"),
        (_held(status="created"), {}, "not 'held'"),
        (_held(status="verification_failed"), {}, "not 'held'"),
        (_held(release_id="odp-000000000000"), {}, "names a different release"),
        (_held(identity={"release_id": RETAINED_RELEASE_ID, "created_at": "2026-11-16T00:00:00Z"}), {}, "creation time"),
        (_held(), {"candidate_sha": "b" * 40}, "candidate_sha does not match"),
        (_held(), {"release_id": "odp-bbbbbbbbbbbb"}, "tfvars release_id"),
    ],
)
def test_retained_cleanup_refuses_without_a_held_bundle_for_this_release(
    fake_cloud: dict[str, object], hold: dict | None, tfvars: dict, reason: str
) -> None:
    state_dir = _retained_bundle(fake_cloud, hold=hold, **tfvars)
    result = _run_step(_release_jobs()[RETAINED_CLEANUP_JOB], RETAINED_HOLD_STEP, _retained_env(fake_cloud, state_dir))

    assert result.returncode != 0
    assert "Refusing cleanup" in result.stderr and reason in result.stderr
    assert "hold_run_id" not in _outputs(fake_cloud)


def test_retained_cleanup_refuses_a_hold_sidecar_of_another_release_stem(fake_cloud: dict[str, object]) -> None:
    state_dir = _retained_bundle(fake_cloud, hold=_held())
    (state_dir / "hold-43699516875-1-odp-bbbbbbbbbbbb-00000000.lifecycle.json").write_text(
        json.dumps(_held()), encoding="utf-8"
    )
    result = _run_step(_release_jobs()[RETAINED_CLEANUP_JOB], RETAINED_HOLD_STEP, _retained_env(fake_cloud, state_dir))
    assert result.returncode != 0
    assert "unexpected hold sidecar" in result.stderr


def _hold_receipt(fake: dict[str, object], **overrides: object) -> Path:
    receipt = {
        "action": "hold",
        "release_id": RETAINED_RELEASE_ID,
        "success": True,
        "resources": [{"release_id": RETAINED_RELEASE_ID, "status": "retained_for_debugging"}],
        "metadata": {"state_status": "verification_failed", "owner_task_id": "ODP-EPHEMERAL-STAGING-ROLLOUT-001"},
    }
    receipt.update(overrides)
    path = fake["tmp"] / "staging-lifecycle-hold.json"  # type: ignore[operator]
    path.write_text(json.dumps(receipt), encoding="utf-8")
    return path


def _receipt_env(
    fake: dict[str, object],
    receipt: Path,
    *,
    sidecar_status: str = "held",
    owner: str = "ODP-EPHEMERAL-STAGING-ROLLOUT-001",
) -> dict[str, str]:
    env = dict(fake["env"])  # type: ignore[arg-type]
    env.update(
        STAGING_RELEASE_ID=RETAINED_RELEASE_ID,
        HOLD_RECEIPT=str(receipt),
        HOLD_OWNER_TASK_ID=owner,
        HOLD_SIDECAR_STATUS=sidecar_status,
    )
    return env


_VERIFIED_HOLD_REFUSAL = (
    f"release '{RETAINED_RELEASE_ID}' has lifecycle status 'verified'; "
    "expected one of ['created', 'held', 'verification_failed']"
)
_VERIFIED_METADATA = {"state_status": "verified", "owner_task_id": "ODP-EPHEMERAL-STAGING-ROLLOUT-001"}


def test_retained_cleanup_admits_a_hold_of_a_release_that_failed_after_verification(
    fake_cloud: dict[str, object],
) -> None:
    result = _run_step(
        _release_jobs()[RETAINED_CLEANUP_JOB],
        RETAINED_RECEIPT_STEP,
        _receipt_env(fake_cloud, _hold_receipt(fake_cloud, metadata=_VERIFIED_METADATA)),
    )
    assert result.returncode == 0, result.stderr


def _refused_hold_env(fake: dict[str, object], **overrides: object) -> dict[str, str]:
    receipt = {"success": False, "errors": [_VERIFIED_HOLD_REFUSAL], "metadata": _VERIFIED_METADATA}
    receipt.update(overrides)
    return _receipt_env(
        fake,
        _hold_receipt(fake, **receipt),
        sidecar_status="verified",
        owner="odp-ephemeral-staging-rollout-001",
    )


def test_retained_cleanup_admits_the_refused_hold_of_a_verified_release(fake_cloud: dict[str, object]) -> None:
    """The receipt staging deploy 44261935709 left: hold refused only for the verified status."""

    result = _run_step(_release_jobs()[RETAINED_CLEANUP_JOB], RETAINED_RECEIPT_STEP, _refused_hold_env(fake_cloud))
    assert result.returncode == 0, result.stderr


@pytest.mark.parametrize(
    ("overrides", "reason"),
    [
        # A hold that succeeded would have left a `held` sidecar, not `verified`.
        ({"success": True, "errors": []}, "refused only because the release was verified"),
        ({"errors": [_VERIFIED_HOLD_REFUSAL, "Invalid project_id format: 'x'"]}, "refused only because"),
        ({"errors": ["hold requires a non-empty verified release ownership inventory"]}, "refused only because"),
        (
            {"metadata": {"state_status": "verification_failed", "owner_task_id": "ODP-EPHEMERAL-STAGING-ROLLOUT-001"}},
            "refused only because",
        ),
        ({"metadata": {"state_status": "verified", "owner_task_id": "OTHER-TASK"}}, "owner task"),
        ({"release_id": "odp-bbbbbbbbbbbb"}, "different release"),
        ({"resources": []}, "only this release"),
    ],
)
def test_retained_cleanup_refuses_a_verified_sidecar_without_that_refused_hold(
    fake_cloud: dict[str, object], overrides: dict, reason: str
) -> None:
    result = _run_step(
        _release_jobs()[RETAINED_CLEANUP_JOB], RETAINED_RECEIPT_STEP, _refused_hold_env(fake_cloud, **overrides)
    )
    assert result.returncode != 0
    assert "Refusing cleanup" in result.stderr and reason in result.stderr


def test_retained_cleanup_admits_a_hold_receipt_of_a_failed_verification(fake_cloud: dict[str, object]) -> None:
    result = _run_step(
        _release_jobs()[RETAINED_CLEANUP_JOB], RETAINED_RECEIPT_STEP, _receipt_env(fake_cloud, _hold_receipt(fake_cloud))
    )
    assert result.returncode == 0, result.stderr


@pytest.mark.parametrize(
    ("overrides", "reason"),
    [
        ({"metadata": {"state_status": "created", "owner_task_id": "ODP-EPHEMERAL-STAGING-ROLLOUT-001"}}, "not 'verification_failed'"),
        ({"metadata": {"state_status": "held", "owner_task_id": "ODP-EPHEMERAL-STAGING-ROLLOUT-001"}}, "not 'verification_failed'"),
        ({"success": False}, "successful hold"),
        ({"release_id": "odp-bbbbbbbbbbbb"}, "different release"),
        ({"metadata": {"state_status": "verification_failed", "owner_task_id": "OTHER-TASK"}}, "owner task"),
        ({"resources": []}, "only this release"),
    ],
)
def test_retained_cleanup_refuses_a_hold_receipt_without_a_failed_verification(
    fake_cloud: dict[str, object], overrides: dict, reason: str
) -> None:
    result = _run_step(
        _release_jobs()[RETAINED_CLEANUP_JOB],
        RETAINED_RECEIPT_STEP,
        _receipt_env(fake_cloud, _hold_receipt(fake_cloud, **overrides)),
    )
    assert result.returncode != 0
    assert "Refusing cleanup" in result.stderr and reason in result.stderr


def test_retained_cleanup_refuses_when_the_hold_receipt_is_missing(fake_cloud: dict[str, object]) -> None:
    result = _run_step(
        _release_jobs()[RETAINED_CLEANUP_JOB],
        RETAINED_RECEIPT_STEP,
        _receipt_env(fake_cloud, fake_cloud["tmp"] / "absent.json"),  # type: ignore[operator]
    )
    assert result.returncode != 0
    assert "hold receipt unreadable" in result.stderr


@pytest.fixture
def expired_verified(fake_cloud: dict[str, object]) -> dict[str, str]:
    """Execute the bundle gate and hand its actual expiry output to the receipt gate."""

    sidecar = _verified_sidecar()
    sidecar["outputs"] = {"expires_at": "2000-01-01T00:00:00Z"}
    state_dir = _retained_bundle(fake_cloud, hold=sidecar)
    result = _run_step(
        _release_jobs()[RETAINED_CLEANUP_JOB], RETAINED_HOLD_STEP,
        _retained_env(fake_cloud, state_dir),
    )
    assert result.returncode == 0, result.stderr
    tmp = fake_cloud["tmp"]
    hold_path = tmp / "staging-lifecycle-hold.json"
    proof = {"success": True, "release_id": RETAINED_RELEASE_ID, "candidate_sha": RETAINED_SHA}
    for name in ("staging-lifecycle-create.json", "staging-rehearsal-receipt.json"):
        (tmp / name).write_text(json.dumps(proof), encoding="utf-8")
    registry = tmp / "dispatch-registry.json"
    registry.write_text(json.dumps({"release": {"candidate_sha": "b" * 40}}), encoding="utf-8")
    gh = tmp / "bin/gh"
    gh.write_text(
        "#!/usr/bin/env python3\n"
        "import json, os, pathlib, sys\n"
        "pathlib.Path(os.environ['FAKE_GH_LOG']).write_text(json.dumps(sys.argv[1:]))\n"
        "print(pathlib.Path(os.environ['FAKE_REGISTRY']).read_text())\n"
        "sys.exit(int(os.environ.get('FAKE_GH_RETURN_CODE', '0')))\n",
        encoding="utf-8",
    )
    gh.chmod(0o755)
    env = _receipt_env(fake_cloud, hold_path, sidecar_status="verified")
    env.update(
        HOLD_EXPIRES_AT_JSON=_outputs(fake_cloud)["hold_expires_at_json"],
        ODAY_RELEASE_SHA=RETAINED_SHA,
        GITHUB_REPOSITORY="example/odayplus",
        GITHUB_REF_NAME="task/dispatch-policy",
        FAKE_REGISTRY=str(registry),
        FAKE_GH_LOG=str(tmp / "gh.log"),
    )
    return env


@pytest.mark.parametrize("expiry", ["2000-01-01T00:00:00Z", "2000-01-01T00:00:00.123+00:00"])
def test_retained_cleanup_admits_expired_superseded_verified_without_a_hold(
    expired_verified: dict[str, str], expiry: str,
) -> None:
    expired_verified["HOLD_EXPIRES_AT_JSON"] = json.dumps(expiry)
    result = _run_step(_release_jobs()[RETAINED_CLEANUP_JOB], RETAINED_RECEIPT_STEP, expired_verified)
    assert result.returncode == 0, result.stderr
    assert "expired at" in result.stdout and "superseded by" in result.stdout
    assert json.loads(Path(expired_verified["FAKE_GH_LOG"]).read_text()) == [
        "api", "-H", "Accept: application/vnd.github.raw+json",
        "repos/example/odayplus/contents/docs/evidence/gates/RELEASE_GATE_REGISTRY.json?ref=task/dispatch-policy",
    ]
    step = _named_step(_release_jobs()[RETAINED_CLEANUP_JOB], RETAINED_RECEIPT_STEP)
    assert step["env"]["GH_TOKEN"] == "${{ github.token }}"
    assert step["env"]["HOLD_EXPIRES_AT_JSON"] == "${{ steps.retained-hold.outputs.hold_expires_at_json }}"


@pytest.mark.parametrize(
    "expiry",
    [
        "2999-01-01T00:00:00Z",  # not yet expired
        None, "", 123, {},
        "2000-01-01T00:00:00",  # naive timestamps are not UTC proof
        "2000-01-01T00:00:00+01:00",
        "2000-02-30T00:00:00Z",  # shape alone does not prove a valid date
        "not-a-date", "2000-01-01T00:00:00Z\nextra-output=true",
    ],
)
def test_retained_cleanup_refuses_unexpired_or_invalid_verified_expiry(
    expired_verified: dict[str, str], expiry: object,
) -> None:
    expired_verified["HOLD_EXPIRES_AT_JSON"] = json.dumps(expiry)
    result = _run_step(_release_jobs()[RETAINED_CLEANUP_JOB], RETAINED_RECEIPT_STEP, expired_verified)
    assert result.returncode != 0
    assert "expired verified admission failed" in result.stderr
    assert not Path(expired_verified["FAKE_GH_LOG"]).exists()


@pytest.mark.parametrize("name", ["staging-lifecycle-create.json", "staging-rehearsal-receipt.json"])
@pytest.mark.parametrize(
    "defect",
    ["missing", "malformed", "not-an-object", "unsuccessful", "numeric-success", "wrong-release", "wrong-sha"],
)
def test_retained_cleanup_refuses_missing_or_invalid_successful_staging_receipts(
    expired_verified: dict[str, str], name: str, defect: str,
) -> None:
    path = Path(expired_verified["HOLD_RECEIPT"]).with_name(name)
    proof = json.loads(path.read_text())
    if defect == "missing":
        path.unlink()
    elif defect == "malformed":
        path.write_text("{broken")
    else:
        if defect == "not-an-object":
            proof = []
        elif defect == "unsuccessful":
            proof["success"] = False
        elif defect == "numeric-success":
            proof["success"] = 1
        elif defect == "wrong-release":
            proof["release_id"] = "odp-bbbbbbbbbbbb"
        else:
            proof["candidate_sha"] = "b" * 40
        path.write_text(json.dumps(proof))
    result = _run_step(_release_jobs()[RETAINED_CLEANUP_JOB], RETAINED_RECEIPT_STEP, expired_verified)
    assert result.returncode != 0
    assert "expired verified admission failed" in result.stderr
    assert not Path(expired_verified["FAKE_GH_LOG"]).exists()


@pytest.mark.parametrize(
    "registry",
    [
        {"release": {"candidate_sha": RETAINED_SHA}},  # active staging candidate
        {}, {"release": {}}, {"release": []}, [], None,
        {"release": {"candidate_sha": ""}},
        {"release": {"candidate_sha": "not-a-sha"}},
    ],
)
def test_retained_cleanup_refuses_active_or_unidentified_registry_candidate(
    expired_verified: dict[str, str], registry: object,
) -> None:
    Path(expired_verified["FAKE_REGISTRY"]).write_text(json.dumps(registry))
    result = _run_step(_release_jobs()[RETAINED_CLEANUP_JOB], RETAINED_RECEIPT_STEP, expired_verified)
    assert result.returncode != 0
    assert "dispatch-ref registry" in result.stderr


@pytest.mark.parametrize("defect", ["malformed", "api-error"])
def test_retained_cleanup_refuses_unreadable_dispatch_registry(
    expired_verified: dict[str, str], defect: str,
) -> None:
    if defect == "malformed":
        Path(expired_verified["FAKE_REGISTRY"]).write_text("{broken")
    else:
        # Even a valid superseding response body must not override API failure.
        expired_verified["FAKE_GH_RETURN_CODE"] = "1"
    result = _run_step(_release_jobs()[RETAINED_CLEANUP_JOB], RETAINED_RECEIPT_STEP, expired_verified)
    assert result.returncode != 0
    assert "expired verified admission failed" in result.stderr


@pytest.mark.parametrize("defect", ["malformed", "invalid", "refused-hold"])
def test_retained_cleanup_never_bypasses_a_present_hold_receipt_for_expiry(
    expired_verified: dict[str, str], defect: str,
) -> None:
    path = Path(expired_verified["HOLD_RECEIPT"])
    if defect == "malformed":
        path.write_text("{broken")
    elif defect == "invalid":
        path.write_text("{}")
    else:
        path.write_text(json.dumps({
            "action": "hold", "release_id": RETAINED_RELEASE_ID, "success": False,
            "errors": [_VERIFIED_HOLD_REFUSAL], "metadata": _VERIFIED_METADATA,
            "resources": [{"release_id": RETAINED_RELEASE_ID, "status": "retained_for_debugging"}],
        }))
    result = _run_step(_release_jobs()[RETAINED_CLEANUP_JOB], RETAINED_RECEIPT_STEP, expired_verified)
    assert result.returncode == (0 if defect == "refused-hold" else 1), result.stderr
    assert not Path(expired_verified["FAKE_GH_LOG"]).exists()


def test_retained_cleanup_admits_unpersisted_created_hold_only_when_flagged(
    fake_cloud: dict[str, object],
) -> None:
    state_dir = _retained_bundle(fake_cloud, hold=_held(recovery_bundle_absent=True))
    hold_res = _run_step(
        _release_jobs()[RETAINED_CLEANUP_JOB],
        RETAINED_HOLD_STEP,
        _retained_env(fake_cloud, state_dir),
    )
    assert hold_res.returncode == 0, hold_res.stderr
    assert _outputs(fake_cloud)["hold_recovery_bundle_absent"] == "true"

    created_meta = {"state_status": "created", "owner_task_id": "ODP-EPHEMERAL-STAGING-ROLLOUT-001"}
    env = _receipt_env(fake_cloud, _hold_receipt(fake_cloud, metadata=created_meta))
    env["HOLD_RECOVERY_BUNDLE_ABSENT"] = "true"
    receipt_res = _run_step(_release_jobs()[RETAINED_CLEANUP_JOB], RETAINED_RECEIPT_STEP, env)
    assert receipt_res.returncode == 0, receipt_res.stderr

    # With recovery_bundle_absent=true, non-'created' states must be refused.
    bad_env = _receipt_env(fake_cloud, _hold_receipt(fake_cloud))
    bad_env["HOLD_RECOVERY_BUNDLE_ABSENT"] = "true"
    refused = _run_step(_release_jobs()[RETAINED_CLEANUP_JOB], RETAINED_RECEIPT_STEP, bad_env)
    assert refused.returncode != 0
    assert "unpersisted hold state" in refused.stderr


def test_retained_cleanup_reconstructs_unpersisted_bundle_from_failed_deploy_run(
    fake_cloud: dict[str, object],
) -> None:
    """Staging deploy 45104336909 (e9ef7b5159b1): create+hold succeeded, GCS bundle upload failed."""
    import hashlib

    tmp: Path = fake_cloud["tmp"]  # type: ignore[assignment]
    bin_dir = tmp / "unpersisted-bin"
    bin_dir.mkdir(parents=True, exist_ok=True)
    state_dir = tmp / "unpersisted-state"
    state_dir.mkdir(parents=True, exist_ok=True)
    artifacts_src = tmp / "unpersisted-artifacts"
    (artifacts_src / "runtime-release-staging-lifecycle-receipts").mkdir(parents=True)
    (artifacts_src / "release-admission-receipt-staging").mkdir(parents=True)

    rhash = hashlib.sha256(RETAINED_RELEASE_ID.encode("utf-8")).hexdigest()[:8]
    stem = f"{RETAINED_RELEASE_ID}-{rhash}"
    manifest_digest = "sha256:" + "d" * 64
    img_base = "asia-east1-docker.pkg.dev/odayplus-runtime-20260825/oday-plus-dev"

    def write_artifacts(*, expires_at: str = "2000-01-01T00:00:00Z", active_sha: str = "b" * 40) -> None:
        (artifacts_src / "runs.json").write_text(
            json.dumps({
                "workflow_runs": [{
                    "id": 45104336909,
                    "run_attempt": 1,
                    "display_title": f"Runtime Release staging deploy {RETAINED_SHA}",
                    "status": "completed",
                    "conclusion": "failure",
                }]
            }),
            encoding="utf-8",
        )
        (artifacts_src / "registry.json").write_text(
            json.dumps({"release": {"candidate_sha": active_sha}}), encoding="utf-8"
        )
        (artifacts_src / "runtime-release-staging-lifecycle-receipts/staging-lifecycle-create.json").write_text(
            json.dumps({
                "action": "create",
                "release_id": RETAINED_RELEASE_ID,
                "candidate_sha": RETAINED_SHA,
                "manifest_digest_prefix": "d" * 16,
                "success": True,
                "resources": [{
                    "id": "db-1",
                    "type": "google_sql_database",
                    "name": "stg_db",
                    "created_at": "2000-01-01T00:00:00Z",
                    "expires_at": expires_at,
                    "labels": {"release_id": stem, "tenant": "tenant-123"},
                }],
            }),
            encoding="utf-8",
        )
        (artifacts_src / "runtime-release-staging-lifecycle-receipts/staging-lifecycle-hold.json").write_text(
            json.dumps({
                "action": "hold",
                "release_id": RETAINED_RELEASE_ID,
                "success": True,
                "metadata": {"state_status": "created", "owner_task_id": "ODP-EPHEMERAL-STAGING-ROLLOUT-001", "ttl_hours": 24},
                "resources": [{
                    "id": "db-1",
                    "release_id": RETAINED_RELEASE_ID,
                    "status": "retained_for_debugging",
                    "created_at": "2000-01-01T00:00:00Z",
                    "expires_at": expires_at,
                }],
            }),
            encoding="utf-8",
        )
        (artifacts_src / "release-admission-receipt-staging/release-admission-receipt.json").write_text(
            json.dumps({
                "admitted": True,
                "target_environment": "staging",
                "allowed_action": "deploy",
                "release_id": RETAINED_RELEASE_ID,
                "candidate_sha": RETAINED_SHA,
                "task_id": "ODP-EPHEMERAL-STAGING-ROLLOUT-001",
                "manifest_digest": manifest_digest,
                "release_profile": "core-ops",
                "component_images": {
                    key: f"{img_base}/oday-staging-{key}@sha256:" + "e" * 64
                    for key in ("api", "web", "worker", "scheduler")
                },
            }),
            encoding="utf-8",
        )

    gcloud_stub = bin_dir / "gcloud"
    gcloud_stub.write_text(
        "#!/usr/bin/env bash\n"
        "echo 'CommandException: One or more URLs matched no objects.' >&2\n"
        "exit 1\n",
        encoding="utf-8",
    )
    gcloud_stub.chmod(0o755)
    gh_stub = bin_dir / "gh"
    gh_stub.write_text(
        "#!/usr/bin/env python3\n"
        "import os, pathlib, shutil, sys\n"
        "src = pathlib.Path(os.environ['FAKE_UNPERSISTED_SRC'])\n"
        "if sys.argv[1] == 'api':\n"
        "    endpoint = sys.argv[-1]\n"
        "    if 'runs?' in endpoint:\n"
        "        print((src / 'runs.json').read_text())\n"
        "    else:\n"
        "        print((src / 'registry.json').read_text())\n"
        "elif sys.argv[1:3] == ['run', 'download']:\n"
        "    dest = pathlib.Path(sys.argv[sys.argv.index('-D') + 1])\n"
        "    for sub in ('runtime-release-staging-lifecycle-receipts', 'release-admission-receipt-staging'):\n"
        "        shutil.copytree(src / sub, dest / sub, dirs_exist_ok=True)\n",
        encoding="utf-8",
    )
    gh_stub.chmod(0o755)

    base_env = _retained_env(fake_cloud, state_dir)
    base_env.update(
        PATH=f"{bin_dir}:{os.environ['PATH']}",
        FAKE_UNPERSISTED_SRC=str(artifacts_src),
        STAGING_BUNDLE_URI="gs://recovery-bucket/oday-plus/ephemeral-staging/odp-aaaaaaaaaaaa/bundle",
        RELEASE_TASK_ID="ODP-EPHEMERAL-STAGING-ROLLOUT-001",
        GITHUB_REPOSITORY="example/odayplus",
        GITHUB_REF_NAME="dev",
        GCP_PROJECT_ID="odayplus-runtime-20260825",
        GCP_REGION="asia-east1",
        GCP_CLOUD_SQL_INSTANCE="odayplus-runtime-20260825:asia-east1:oday-staging-foundation-sql",
        ODP_STAGING_VPC_NETWORK="oday-staging-vpc",
        ODP_STAGING_VPC_SUBNETWORK="oday-staging-subnet",
        ODP_STAGING_KMS_KEY_ID="projects/odayplus-runtime-20260825/locations/asia-east1/keyRings/kr/cryptoKeys/k",
        ODP_STAGING_DEPLOYER_SERVICE_ACCOUNT="github-deployer@odayplus-runtime-20260825.iam.gserviceaccount.com",
    )

    # Unexpired release is refused during bundle reconstruction.
    write_artifacts(expires_at="2999-01-01T00:00:00Z")
    unexpired = _run_step(_release_jobs()[RETAINED_CLEANUP_JOB], "Read staging recovery bundle with staging identity", base_env)
    assert unexpired.returncode != 0
    assert "has not yet expired" in unexpired.stderr

    # Active registry candidate is refused during bundle reconstruction.
    write_artifacts(active_sha=RETAINED_SHA)
    active_refused = _run_step(_release_jobs()[RETAINED_CLEANUP_JOB], "Read staging recovery bundle with staging identity", base_env)
    assert active_refused.returncode != 0
    assert "active staging candidate" in active_refused.stderr

    # Expired, superseded pre-persist hold reconstructs cleanly with admitted release_profile='core-ops'.
    write_artifacts()
    reconstructed = _run_step(_release_jobs()[RETAINED_CLEANUP_JOB], "Read staging recovery bundle with staging identity", base_env)
    assert reconstructed.returncode == 0, reconstructed.stderr
    tfvars = json.loads((state_dir / f"{stem}.tfvars.json").read_text(encoding="utf-8"))
    assert tfvars["release_profile"] == "core-ops"
    assert tfvars["manifest_digest"] == manifest_digest
    hold_res = _run_step(_release_jobs()[RETAINED_CLEANUP_JOB], RETAINED_HOLD_STEP, base_env)
    assert hold_res.returncode == 0, hold_res.stderr
    assert _outputs(fake_cloud)["hold_run_id"] == "45104336909"
    assert _outputs(fake_cloud)["hold_recovery_bundle_absent"] == "true"


def test_retained_cleanup_never_uses_expiry_for_a_held_sidecar_without_a_hold_receipt(
    expired_verified: dict[str, str],
) -> None:
    expired_verified["HOLD_SIDECAR_STATUS"] = "held"
    result = _run_step(_release_jobs()[RETAINED_CLEANUP_JOB], RETAINED_RECEIPT_STEP, expired_verified)
    assert result.returncode != 0
    assert "hold receipt unreadable" in result.stderr
    assert not Path(expired_verified["FAKE_GH_LOG"]).exists()


# --------------------------------------------------------------------------
# ODP-RELEASE-BUILD-PHASE-BOOTSTRAP-001: build-once and admission ordering
#
# `admission` used to be `build`'s parent. Because the lease is bound to a
# `manifest_digest`, and the manifest names image digests, SBOM refs, and Cosign
# signature refs that only a build produces, that ordering made the release
# unable to build without a lease and unable to earn a lease without building.
# These tests hold the ordering that removes the cycle, and the bindings that
# keep the split from turning "build once" into "deploy anything".
# --------------------------------------------------------------------------


def test_the_lease_is_verified_after_the_build_not_before() -> None:
    """Admission must never be a precondition of producing its own evidence."""

    jobs = yaml.safe_load((WORKFLOW_DIR / "deploy-dev.yml").read_text(encoding="utf-8"))["jobs"]

    assert "admission" not in _needs(jobs["build"]), (
        "the build phase must not depend on lease admission; requiring a lease to "
        "produce the manifest the lease is bound to is the circular dependency"
    )
    assert "build" in _needs(jobs["admission"]), (
        "admission must be ordered after the build phase that publishes the "
        "manifest it verifies"
    )
    assert "admission" in _needs(jobs["deploy"])

    # Admission is deploy authority, so it runs in the deploy phase only.
    admission_if = jobs["admission"].get("if", "")
    assert "inputs.phase == 'deploy'" in admission_if
    assert "needs.build.result == 'skipped'" in admission_if

    # And the build phase runs only when asked to build.
    assert "inputs.phase == 'build'" in jobs["build"].get("if", "")


def test_every_job_is_gated_on_the_fail_closed_phase_check() -> None:
    """One precheck, ahead of every build, credential, and deployment step."""

    jobs = yaml.safe_load((WORKFLOW_DIR / "deploy-dev.yml").read_text(encoding="utf-8"))["jobs"]

    assert "release_phase" in jobs
    assert _needs(jobs["release_phase"]) == [], "the phase check must run first"
    for job_id in ("build", "admission", "deploy", "staging_retained_cleanup"):
        assert "release_phase" in _needs(jobs[job_id]), f"{job_id} bypasses the phase check"

    check = _named_step(jobs["release_phase"], "Validate phase and artifact handoff preconditions")
    run = check["run"]
    assert "delivery_toolchain/release/check_release_phase.py" in run
    # Lease presence is an input to the refusal, not an assumption. OIDC is
    # not: this job is unbound, so it cannot observe `vars.*` and anything it
    # concluded from them would describe the binding, not the configuration.
    # `test_the_binding_gate_runs_before_the_job_touches_google_cloud` holds
    # that half, inside the jobs that are bound.
    assert "--oidc-configured" not in run
    assert "--lease-supplied" in run
    assert "--receipt" in run
    # The lease reaches the precheck as a presence bit. Everything after the
    # script name is argv, and a signed lease in argv is readable from the
    # process table, so the document itself must not appear there.
    invocation = run.split("check_release_phase.py", 1)[1]
    assert "RELEASE_LEASE" not in invocation
    assert "--lease-file" not in invocation


def test_the_lease_input_is_optional_so_the_build_phase_can_run_without_one() -> None:
    """A required lease input would re-impose the cycle at the form level."""

    parsed = yaml.safe_load((WORKFLOW_DIR / "deploy-dev.yml").read_text(encoding="utf-8"))
    inputs = parsed.get("on", parsed.get(True))["workflow_dispatch"]["inputs"]

    assert inputs["release_lease"]["required"] is False
    assert inputs["release_lease"]["default"] == ""

    phase = inputs["phase"]
    assert phase["type"] == "choice"
    assert set(phase["options"]) == {"build", "deploy", "auto", "cleanup"}


def test_workflow_dispatch_declares_masked_snapshot_and_rollback_inputs() -> None:
    """The build phase accepts approved masked snapshot and rollback manifest inputs."""
    parsed = yaml.safe_load((WORKFLOW_DIR / "deploy-dev.yml").read_text(encoding="utf-8"))
    inputs = parsed.get("on", parsed.get(True))["workflow_dispatch"]["inputs"]

    expected_inputs = {
        "data_snapshot_id",
        "data_snapshot_uri",
        "data_snapshot_object_generation",
        "data_snapshot_content_sha",
        "data_snapshot_file",
        "rollback_manifest",
    }
    for name in expected_inputs:
        assert name in inputs, f"deploy-dev.yml missing {name} input"
        assert inputs[name]["required"] is False
        assert inputs[name]["default"] == ""


def test_the_build_phase_declares_expected_enabled_sources_but_never_the_posture() -> None:
    """Sources-off is derived from what is deployed, not supplied by the dispatcher.

    ODP-SOURCES-OFF-RELEASE-ADMISSION-REMEDIATION-001: an operator may declare
    which sources this release expects to be *enabled* -- that is what makes the
    approved masked snapshot mandatory. The sources-off posture itself, and the
    digest binding it to this candidate, must have no dispatch channel at all;
    otherwise the evidence would be whatever the dispatcher typed.
    """

    workflow_text = (WORKFLOW_DIR / "deploy-dev.yml").read_text(encoding="utf-8")
    parsed = yaml.safe_load(workflow_text)
    inputs = parsed.get("on", parsed.get(True))["workflow_dispatch"]["inputs"]

    assert "external_sources_enabled" in inputs
    assert inputs["external_sources_enabled"]["required"] is False
    assert inputs["external_sources_enabled"]["default"] == ""

    assert "--external-source" in workflow_text
    for forbidden in (
        "--sources-off-binding-digest",
        "--sources-off-attestation",
        "--sources-off-file",
        "sources_off_binding_digest",
        "ODP_SOURCES_OFF_ATTESTATION",
    ):
        assert forbidden not in workflow_text, (
            f"deploy-dev.yml must not offer {forbidden}: a sources-off posture that "
            "can be handed in is not evidence"
        )


def test_dispatch_input_descriptions_do_not_name_files_that_do_not_exist() -> None:
    """An example path is an instruction, and a wrong one sends operators nowhere.

    `rollback_manifest` once pointed at `docs/evidence/gates/PREV_RELEASE_MANIFEST.json`,
    which has never existed in this repository.
    """

    parsed = yaml.safe_load((WORKFLOW_DIR / "deploy-dev.yml").read_text(encoding="utf-8"))
    inputs = parsed.get("on", parsed.get(True))["workflow_dispatch"]["inputs"]
    repo_path = re.compile(r"\b[A-Za-z0-9_.-]+(?:/[A-Za-z0-9_.-]+)+\.(?:json|ya?ml|py|md|sh)\b")

    missing = [
        (name, candidate)
        for name, spec in inputs.items()
        for candidate in repo_path.findall(spec.get("description") or "")
        if not (ROOT / candidate).exists()
    ]
    assert not missing, f"deploy-dev.yml inputs cite files that do not exist: {missing}"


def test_admission_binds_the_handoff_images_to_the_manifest() -> None:
    """A lease admits this release's artifacts, not any digest presented."""

    jobs = yaml.safe_load((WORKFLOW_DIR / "deploy-dev.yml").read_text(encoding="utf-8"))["jobs"]
    step = _named_step(jobs["admission"], "Validate supervisor release admission")
    run = step["run"]

    assert "--action deploy" in run, "the lease must authorise the deploy action explicitly"
    for component in ("api", "web", "worker", "scheduler"):
        assert f'--component-image "{component}=${{{component.upper()}_IMAGE_INPUT}}"' in run, (
            f"{component}'s handoff image is not bound back to manifest.components"
        )


def test_the_build_phase_publishes_the_artifact_handoff_it_hands_forward() -> None:
    """The handoff is an artifact of the build, not a promise about it."""

    jobs = yaml.safe_load((WORKFLOW_DIR / "deploy-dev.yml").read_text(encoding="utf-8"))["jobs"]
    steps = jobs["build"]["steps"]

    handoff = _named_step(jobs["build"], "Write the build-once artifact handoff")
    run = handoff["run"]
    env = handoff.get("env", {})
    assert "delivery_toolchain/release/build_release_handoff.py" in run
    for component in ("api", "web", "worker", "scheduler"):
        assert f'--component "{component}=' in run
    assert "--sbom-ref" in run
    assert "--signature-ref" in run
    assert "--manifest-output" in run
    assert "--images-output" in run

    assert "DATA_SNAPSHOT_FILE" in env
    assert "DATA_SNAPSHOT_ID" in env
    assert "DATA_SNAPSHOT_URI" in env
    assert "DATA_SNAPSHOT_CONTENT_SHA" in env
    assert "ROLLBACK_MANIFEST" in env
    assert "--data-snapshot-file" in run
    assert "--data-snapshot-id" in run
    assert "--data-snapshot-uri" in run
    assert "--data-snapshot-content-sha256" in run
    assert "--rollback-manifest" in run

    # Both halves of the handoff leave the run, or a later deploy phase has
    # nothing to be dispatched with.
    uploaded = [
        str(step.get("with", {}).get("path", ""))
        for step in steps
        if isinstance(step, dict) and str(step.get("uses", "")).startswith("actions/upload-artifact@")
    ]
    assert any("runtime-release-images.json" in path for path in uploaded)
    assert any("RELEASE_MANIFEST.json" in path for path in uploaded)


def test_the_build_phase_signs_and_attests_every_published_image() -> None:
    """`sbom_refs` / `signature_refs` must name artifacts that were published.

    ODP-RELEASE-MANIFEST-COSIGN-001 and ODP-RELEASE-MANIFEST-SBOM-001 were
    raised because the manifest claimed supply-chain evidence that had never
    been pushed anywhere. The build resolves both back through the registry, so
    an unresolvable reference fails the build instead of reaching the manifest.
    """

    jobs = yaml.safe_load((WORKFLOW_DIR / "deploy-dev.yml").read_text(encoding="utf-8"))["jobs"]
    run = _named_step(
        jobs["build"], "Build, publish, sign, and attest immutable container images"
    )["run"]

    assert 'sign_images.sh sign "${digest_ref}"' in run
    assert 'sign_images.sh attest "${digest_ref}" "${SBOM_PATH}"' in run
    helper = (ROOT / "delivery_toolchain/security/sign_images.sh").read_text(encoding="utf-8")
    assert 'cosign_with_oidc_retry sign --yes "${IMAGE}"' in helper
    assert 'cosign_with_oidc_retry attest --yes --type cyclonedx --predicate "$3" "$2"' in helper
    assert "resolve_supply_chain_ref" in run
    assert 'resolve_supply_chain_ref "${digest_ref}" sig' in run
    assert 'resolve_supply_chain_ref "${digest_ref}" att' in run
    assert "no Cosign signature artifact resolves" in run
    assert "no SBOM attestation artifact resolves" in run


# --------------------------------------------------------------------------
# GitHub environment binding
#
# This repository has zero repository-level Actions variables: `GCP_PROJECT_ID`,
# `GCP_AR_REPO` and the WIF pair exist only under the `dev` / `staging` /
# `production` environments. GitHub injects those into `vars.*` only for a job
# that carries an `environment:` binding, and an unbound job does not fail --
# `vars.X` expands to the empty string. So a missing binding is invisible in the
# YAML and produces a job that authenticates with nothing and publishes to
# `-docker.pkg.dev//`.
# --------------------------------------------------------------------------


def test_every_job_that_reads_environment_variables_binds_an_environment() -> None:
    unbound = []
    for job_id, job in _release_jobs().items():
        if "vars." not in yaml.safe_dump(job, allow_unicode=True):
            continue
        if not job.get("environment"):
            unbound.append(job_id)
    assert unbound == [], (
        f"{unbound} read `vars.*` with no `environment:` binding; those expand to "
        "the empty string rather than failing"
    )


def test_the_input_shape_gate_stays_unbound_and_reads_no_variables() -> None:
    """Input validation must be reachable without spending a deploy approval."""

    job = _release_jobs()[UNBOUND_JOB]
    assert "environment" not in job
    assert "vars." not in yaml.safe_dump(job, allow_unicode=True)


@pytest.mark.parametrize(
    ("job_id", "expected_environment"),
    [(job_id, binding) for job_id, (binding, _) in JOB_ENVIRONMENT_BINDINGS.items()],
)
def test_each_phase_binds_to_its_own_authority_environment(
    job_id: str, expected_environment: str
) -> None:
    job = _release_jobs()[job_id]
    assert job["environment"]["name"] == expected_environment


def test_the_build_phase_does_not_bind_to_the_deploy_environment() -> None:
    """Otherwise a staging/production build waits on a `required_reviewers` gate."""

    jobs = _release_jobs()
    assert jobs["build"]["environment"]["name"] != jobs["deploy"]["environment"]["name"]
    assert jobs["build"]["environment"]["name"].endswith("-build")


@pytest.mark.parametrize(
    ("job_id", "scope"),
    [(job_id, scope) for job_id, (_, scope) in JOB_ENVIRONMENT_BINDINGS.items()],
)
def test_the_binding_gate_exposes_exactly_the_variables_its_scope_requires(
    job_id: str, scope: str
) -> None:
    """The gate reads `os.environ`, so a variable the step forgets reads as missing.

    Tying the step's `env:` block to the module's own required set is what keeps
    a newly required variable from silently passing the gate it was added to.
    """

    job = _release_jobs()[job_id]
    step = _job_steps(job)[_binding_gate_index(job)]
    # `declared_variables` is the unconditional set plus the either/or VPC
    # binding names a deploying scope reads; a mode whose variable the step
    # forgot to expose could never resolve, however the environment is set.
    assert set(step["env"]) == set(declared_variables(scope))
    for name in REQUIRED_VARIABLES[scope]:
        assert name in step["env"]
    for name in declared_variables(scope):
        assert step["env"][name] == "${{ vars." + name + " }}"


@pytest.mark.parametrize(
    ("job_id", "scope"),
    [(job_id, scope) for job_id, (_, scope) in JOB_ENVIRONMENT_BINDINGS.items()],
)
def test_the_binding_gate_declares_the_environment_the_job_binds_to(
    job_id: str, scope: str
) -> None:
    job = _release_jobs()[job_id]
    step = _job_steps(job)[_binding_gate_index(job)]
    run = step["run"]
    assert f"--scope {scope}" in run
    binding = JOB_ENVIRONMENT_BINDINGS[job_id][0]
    assert f'--github-environment "{binding}"' in run
    assert "--receipt" in run, "a refusal with no receipt is not evidence"


@pytest.mark.parametrize("job_id", sorted(JOB_ENVIRONMENT_BINDINGS))
def test_the_binding_gate_runs_before_the_job_touches_google_cloud(
    job_id: str,
) -> None:
    job = _release_jobs()[job_id]
    steps = _job_steps(job)
    gate_index = _binding_gate_index(job)
    cloud_indexes = [
        index
        for index, step in enumerate(steps)
        if str(step.get("uses", "")).startswith("google-github-actions/")
    ]
    assert cloud_indexes, f"{job_id} was expected to authenticate to Google Cloud"
    assert gate_index < min(cloud_indexes)


def test_no_step_is_skipped_on_a_variable_derived_condition() -> None:
    """A `vars.`-derived `if:` turns a missing binding into a silent success.

    The old shape guarded the auth and gcloud steps on `env.HAS_WIF == 'true'`,
    which was itself derived from `vars.*`. In an unbound job that condition is
    always false, so the build would skip authentication and carry on rather
    than refuse.
    """

    offenders = []
    for job_id, job in _release_jobs().items():
        for step in _job_steps(job):
            condition = str(step.get("if", ""))
            if "HAS_WIF" in condition or "vars." in condition:
                offenders.append(f"{job_id}:{step.get('name', step.get('uses'))}")
    assert offenders == []


def test_the_build_phase_publishes_its_binding_receipt() -> None:
    """The refusal has to leave the runner, or it is not auditable evidence."""

    job = _release_jobs()["build"]
    upload = next(
        step
        for step in _job_steps(job)
        if str(step.get("uses", "")).startswith("actions/upload-artifact")
        and "environment" in str(step.get("with", {}).get("name", ""))
    )
    assert upload["if"] == "always()", "a receipt only kept on success proves nothing"
    assert "release-environment-receipt" in upload["with"]["name"]


# --------------------------------------------------------------------------
# ODP-SOURCES-OFF-RELEASE-ADMISSION-REMEDIATION-001: the build/deploy manifest
# handoff has to be a transport, not a shared checkout.
#
# `build` and `deploy` are separate `workflow_dispatch` runs -- `admission` only
# runs when `needs.build.result == 'skipped'`. So the deploy checkout carries
# exactly one manifest: the one committed at the release SHA. Admission's
# `--manifest` default resolves to that committed file, which meant the
# sources-off attestation and `manifest_digest` a build had just produced were
# never the thing verified; the only way to change admission's input was to
# commit a different manifest onto an immutable release SHA.
#
# These hold the transport that replaces it: the build run's manifest artifact
# is downloaded by run id, admitted only against the digest the Supervisor lease
# names, and handed to admission explicitly.
# --------------------------------------------------------------------------

_ADMITTED_MANIFEST_PATH = ".odp_data/release/admitted-manifest/RELEASE_MANIFEST.json"


def _release_workflow() -> dict:
    return yaml.safe_load((WORKFLOW_DIR / "deploy-dev.yml").read_text(encoding="utf-8"))


def _dispatch_inputs() -> dict:
    # YAML resolves a bare `on:` key to the boolean True, so both spellings have
    # to be tried -- the same accessor the older dispatch tests here use.
    parsed = _release_workflow()
    return parsed.get("on", parsed.get(True))["workflow_dispatch"]["inputs"]


def test_the_deploy_phase_downloads_the_manifest_from_the_build_run_that_made_it() -> None:
    jobs = _release_workflow()["jobs"]
    download = _named_step(
        jobs["admission"], "Download the candidate release manifest from its build run"
    )

    assert str(download["uses"]).startswith("actions/download-artifact@")
    with_ = download["with"]
    # The artifact name has to be the one the build phase publishes, keyed by the
    # same release SHA, or the transport silently resolves to nothing.
    published = _named_step(jobs["build"], "Publish candidate release manifest")
    assert with_["name"] == published["with"]["name"]
    assert "${{ inputs.release_sha }}" in str(with_["name"])
    # Cross-run download needs the run id and a token; without `run-id` the
    # action looks only inside the current run, where no build ever happened.
    assert with_["run-id"] == "${{ inputs.manifest_run_id }}"
    assert "github-token" in with_


def test_the_workflow_may_read_other_runs_artifacts_but_not_write_them() -> None:
    """`actions: read` is the whole permission the transport needs."""

    permissions = _release_workflow()["permissions"]
    assert permissions["actions"] == "read"


def test_admission_verifies_the_transported_manifest_not_the_committed_one() -> None:
    jobs = _release_workflow()["jobs"]
    step = _named_step(jobs["admission"], "Validate supervisor release admission")
    run = step["run"]

    assert '--manifest "${RELEASE_RECEIPT_DIR}/admitted-manifest/RELEASE_MANIFEST.json"' in run, (
        "admission must be handed the downloaded artifact; its default resolves "
        "to the manifest committed at the release SHA, which no build produced"
    )
    assert '--manifest-digest "${MANIFEST_DIGEST_INPUT}"' in run
    assert "--require-manifest-digest" in run, (
        "without this, omitting the digest would silently re-enable the fallback"
    )
    assert step["env"]["MANIFEST_DIGEST_INPUT"] == "${{ inputs.manifest_digest }}"
    assert "docs/evidence/gates/RELEASE_MANIFEST.json" not in run


def test_the_transported_manifest_is_bound_before_the_lease_is_read() -> None:
    """A mismatched artifact must fail before anything touches lease state."""

    jobs = _release_workflow()["jobs"]
    steps = _job_steps(jobs["admission"])
    names = [str(step.get("name", "")) for step in steps]
    bind_index = names.index("Bind the transported manifest to the digest the lease names")
    admit_index = names.index("Validate supervisor release admission")
    download_index = names.index(
        "Download the candidate release manifest from its build run"
    )
    assert download_index < bind_index < admit_index

    run = steps[bind_index]["run"]
    assert "delivery_toolchain/release/release_manifest.py" in run
    assert '--expected-digest "${MANIFEST_DIGEST_INPUT}"' in run
    assert '--expected-sha "${RELEASE_SHA}"' in run
    # This step proves transport, not deployability; the release verdict is
    # admission's to make, and duplicating it here would let the two disagree.
    assert "--structure-only" in run
    # An artifact that never arrived must refuse rather than skip the binding.
    assert "published no candidate release manifest" in run


def test_the_manifest_transport_inputs_are_declared_and_never_defaulted() -> None:
    inputs = _dispatch_inputs()
    for name in ("manifest_run_id", "manifest_digest"):
        assert name in inputs, f"the deploy phase cannot transport a manifest without {name}"
        assert inputs[name]["type"] == "string"
        # Empty is the build phase's value; a non-empty default would let a
        # deploy inherit a manifest coordinate nobody dispatched.
        assert inputs[name].get("default", "") == ""


def test_the_phase_gate_refuses_a_deploy_that_names_no_manifest() -> None:
    """The shape gate is where a missing coordinate is caught, before approval."""

    jobs = _release_workflow()["jobs"]
    step = _named_step(jobs["release_phase"], "Validate phase and artifact handoff preconditions")
    run = step["run"]
    env = step["env"]

    assert env["MANIFEST_RUN_ID_INPUT"] == "${{ inputs.manifest_run_id }}"
    assert env["MANIFEST_DIGEST_INPUT"] == "${{ inputs.manifest_digest }}"
    assert '--manifest-run-id "${MANIFEST_RUN_ID_INPUT}"' in run
    assert '--manifest-digest "${MANIFEST_DIGEST_INPUT}"' in run


def test_no_manifest_coordinate_is_sourced_from_a_repository_variable() -> None:
    """`vars.*` are mutable between the build and the deploy that consumes it.

    Every other input the deploy phase binds to is an exact, dispatch-supplied
    value. Falling back to a variable would make the manifest a release deploys
    depend on configuration edited after the lease was issued.
    """

    jobs = _release_workflow()["jobs"]
    for job_id in ("release_phase", "admission"):
        for step in _job_steps(jobs[job_id]):
            for key, value in (step.get("env") or {}).items():
                if "MANIFEST" in key:
                    assert "vars." not in str(value), f"{job_id}:{key}"
            for key, value in (step.get("with") or {}).items():
                if key in ("run-id",):
                    assert "vars." not in str(value), f"{job_id}:{key}"


# --------------------------------------------------------------------------
# ODP-FIRST-RELEASE-ROLLBACK-RECOVERY-001: the first release into a target.
#
# Schema v2 requires every release to bind the previous approved release, which
# the first release into a target cannot do. The branch that resolves it is
# admissible only because the workflow *reads the target back* rather than
# offering the claim as a dispatch input, and because it reads it again before
# the lease is spent. These hold that wiring: what produces the claim, what is
# not allowed to produce it, and where it is re-checked.
# --------------------------------------------------------------------------

_FIRST_RELEASE_DEPLOY_TARGETS = ("api", "web", "migration", "worker", "scheduler")


def _step_names(job: dict) -> list[str]:
    return [str(step.get("name", step.get("uses", ""))) for step in _job_steps(job)]


def _step_index(job: dict, needle: str) -> int:
    for index, name in enumerate(_step_names(job)):
        if needle in name:
            return index
    raise AssertionError(f"no step matching {needle!r} in {_step_names(job)}")


def test_the_first_release_claim_is_a_flag_and_never_its_own_evidence() -> None:
    """An operator may say "this is the first deploy"; they may not say it is empty.

    The dispatch input selects the branch. The evidence for it -- what is in the
    target -- has no dispatch channel and no repository-variable fallback at
    all, because a readback that can be handed in is a declaration.
    """

    workflow_text = RELEASE_WORKFLOW.read_text(encoding="utf-8")
    inputs = _dispatch_inputs()

    assert inputs["initial_release_recovery"]["type"] == "boolean"
    assert inputs["initial_release_recovery"]["required"] is False
    assert inputs["initial_release_recovery"]["default"] is False

    for forbidden in (
        "--initial-release-binding-digest",
        "--prior-release-absent",
        "--rollback-target-available",
        "vars.ODP_INITIAL_RELEASE",
        "initial_release_readback:",
        "absence_readback:",
    ):
        assert forbidden not in workflow_text, (
            f"deploy-dev.yml must not offer {forbidden}: a first-release claim that "
            "can be handed in is not a readback"
        )


def test_the_build_phase_reads_the_target_back_before_the_handoff_binds_it() -> None:
    """The receipt has to exist, and be produced by this build, before it is bound."""

    job = _release_jobs()["build"]
    probe = _step_index(job, "讀回部署 target")
    handoff = _step_index(job, "Write the build-once artifact handoff")
    cloud_sdk = _step_index(job, "Set up Cloud SDK")

    assert cloud_sdk < probe < handoff

    probe_step = _job_steps(job)[probe]
    assert "probe_release_target_absence.py" in probe_step["run"]
    assert '--candidate-sha "${ODAY_RELEASE_SHA}"' in probe_step["run"]
    for component in _FIRST_RELEASE_DEPLOY_TARGETS:
        assert f'--target "{component}=' in probe_step["run"], (
            f"the readback must cover the {component} deploy target; a partial "
            "readback does not prove an empty environment"
        )

    handoff_step = _job_steps(job)[handoff]
    assert "--initial-release-readback" in handoff_step["run"]
    assert "--target-environment" in handoff_step["run"]


def test_admission_re_reads_the_target_before_the_lease_is_consumed() -> None:
    """Build-time truth is not deploy-time truth, and a spent lease is spent.

    The re-read is unconditional on purpose: gating it on the dispatch input
    would let a forged first-release manifest skip the only check it cannot
    satisfy by simply not setting the input.
    """

    job = _release_jobs()["admission"]
    reprobe = _step_index(job, "重讀部署 target")
    lease = _step_index(job, "Validate supervisor release admission")
    transport = _step_index(job, "Bind the transported manifest")

    assert transport < reprobe < lease

    step = _job_steps(job)[reprobe]
    assert "if" not in step, (
        "a conditional re-read is one a forged manifest can dispatch around"
    )
    assert "probe_release_target_absence.py" in step["run"]
    assert "--manifest" in step["run"]
    assert '--candidate-sha "${{ inputs.release_sha }}"' in step["run"]
    for component in _FIRST_RELEASE_DEPLOY_TARGETS:
        assert f'--target "{component}=' in step["run"]


def test_the_first_release_evidence_leaves_the_runner() -> None:
    """A refusal or an admission nobody can fetch afterwards is not auditable."""

    build_uploads = [
        step
        for step in _job_steps(_release_jobs()["build"])
        if "initial-release-absence-readback" in str(step.get("with", {}).get("name", ""))
    ]
    admission_uploads = [
        step
        for step in _job_steps(_release_jobs()["admission"])
        if "initial-release-recovery-receipt" in str(step.get("with", {}).get("name", ""))
    ]

    assert len(build_uploads) == 1
    assert len(admission_uploads) == 1
    assert admission_uploads[0]["if"] == "always()"


def test_first_release_and_dev_policy_keep_one_deploy_and_manual_lease_check() -> None:
    """Dev standing authority never becomes a staging/production bypass."""

    jobs = _release_jobs()
    assert sorted(jobs) == [
        "admission",
        "automatic_admission",
        "build",
        "deploy",
        "release_phase",
        "staging_closeout",
        "staging_retained_cleanup",
    ]
    assert len(list(WORKFLOW_DIR.glob("*deploy*.yml"))) == 1

    lease_checks = [
        step
        for job in jobs.values()
        for step in _job_steps(job)
        if "check_runtime_admission.py" in str(step.get("run", ""))
    ]
    assert len(lease_checks) == 1
    assert "inputs.phase == 'deploy'" in jobs["admission"]["if"]
    assert "inputs.environment == 'dev'" in jobs["automatic_admission"]["if"]
    assert jobs["automatic_admission"]["environment"]["name"] == "dev"
    assert "needs.admission.result == 'success'" in jobs["deploy"]["if"]


def test_a_failed_first_deploy_does_not_claim_a_rollback_it_cannot_do() -> None:
    """The failure path is where an operator learns whether the old version is back.

    For a first release there is no old version, so the recovery is deleting the
    candidate and holding zero traffic -- and the log has to say that, because
    "restoring the recorded traffic split" would describe a rollback to a
    version that has never existed.
    """

    deploy_script = (ROOT / "product_ops/deployment/deploy_cloud_run_waji.sh").read_text(
        encoding="utf-8"
    )
    traffic_helpers = (
        ROOT / "product_ops/deployment/cloud_run_release_traffic.sh"
    ).read_text(encoding="utf-8")

    assert "release_recovery_mode()" in traffic_helpers
    assert "initial-release-cleanup" in traffic_helpers
    assert "release_recovery_mode " in deploy_script
    assert "There is no previous release to roll back to" in deploy_script
    assert "cleanup_initial_release_candidates" in deploy_script
    for candidate in (
        '"${MIGRATION_CANDIDATE_JOB}"',
        '"${WORKER_CANDIDATE_JOB}"',
        '"${SCHEDULER_CANDIDATE_JOB}"',
    ):
        assert candidate in deploy_script
    assert "delete_candidate_job" in traffic_helpers
    assert "Error: one or more Cloud Run recovery actions failed." in deploy_script
    # The pre-existing honest branch stays: an absent snapshot deletes the
    # bootstrap candidate rather than restoring traffic that was never there.
    assert "Deleting bootstrap candidate service" in traffic_helpers


# ODP-RELEASE-ADMISSION-JOB-DEPS-001: the admission job used to call the runner's
# bare `python3`, which carries no project dependencies. `check_runtime_admission`
# reads the durable lease state through google-cloud-storage whenever the state
# URI is a gs:// bucket, so every hosted admission failed with
# "google-cloud-storage is required for gs:// lease state" before it could verify
# a signature. Run 36027737089 (2026-09-24) is the first dispatch that reached
# this step and therefore the first to show it. The build and deploy jobs already
# provision the locked environment; admission has to do the same.


def test_admission_provisions_the_locked_environment_before_admitting() -> None:
    job = _release_jobs()["admission"]
    names = [step.get("name") for step in _job_steps(job)]
    admit = names.index("Validate supervisor release admission")

    for required in ("Install uv", "Set up Python", "Install locked project dependencies"):
        assert required in names, f"admission job is missing the {required!r} step"
        assert names.index(required) < admit, (
            f"{required!r} must run before the admission check that needs it"
        )


def test_admission_runs_the_check_inside_the_locked_environment() -> None:
    """`uv sync` is pointless if the check then runs outside the venv it created."""

    step = _named_step(_release_jobs()["admission"], "Validate supervisor release admission")
    run = step["run"]
    assert "uv run python delivery_toolchain/release/check_runtime_admission.py" in run
    assert "\n          python3 delivery_toolchain/release/check_runtime_admission.py" not in run


def test_deploy_job_already_binds_the_private_api_transport_identities() -> None:
    """ODP-DEV-PRIVATE-API-TRANSPORT-AUTH-001: the API invoker bindings and the
    transport token reuse identities the deploy job already receives. The token
    itself is minted at deploy time and is never a stored workflow credential."""

    parsed = yaml.safe_load(RELEASE_WORKFLOW.read_text(encoding="utf-8"))
    env = parsed["jobs"]["deploy"]["env"]
    assert env["ODP_OPERATOR_SMOKE_SERVICE_ACCOUNT"] == (
        "${{ vars.ODP_OPERATOR_SMOKE_SERVICE_ACCOUNT }}"
    )
    assert env["ODP_CLOUD_RUN_RUNTIME_SERVICE_ACCOUNT"] == (
        "${{ vars.ODP_CLOUD_RUN_RUNTIME_SERVICE_ACCOUNT }}"
    )
    assert "ODP_API_INVOKER_TOKEN" not in RELEASE_WORKFLOW.read_text(encoding="utf-8")


def _docker_build_commands(text: str) -> list[str]:
    """Every `docker build` invocation, joined across its continuation lines."""

    commands = []
    lines = text.splitlines()
    for index, line in enumerate(lines):
        if re.search(r"\bdocker build\b", line) and not line.lstrip().startswith("#"):
            command = [line]
            while command[-1].rstrip().endswith("\\") and index + len(command) < len(lines):
                command.append(lines[index + len(command)])
            commands.append(" ".join(part.strip().rstrip("\\") for part in command))
    return commands


def test_release_images_are_built_as_single_platform_manifests() -> None:
    """Cloud Run records the platform manifest digest on revisions and executions.

    On the ubuntu-26.04 runner image docker build pushes an OCI index with a
    provenance attestation by default, so the built digest no longer equals the
    digest of the running image and the immutable binding checks fail (dev deploy
    44448038532). Every release image build must opt out explicitly.
    """

    sources = {
        RELEASE_WORKFLOW.name: RELEASE_WORKFLOW.read_text(encoding="utf-8"),
        DEPLOY_SCRIPT.name: _deploy_script_text(),
    }
    for name, text in sources.items():
        commands = _docker_build_commands(text)
        assert commands, f"{name} no longer builds images; update this contract"
        for command in commands:
            assert "--platform linux/amd64" in command, (name, command)
            assert "--provenance=false" in command, (name, command)


def test_recovery_wiring_passes_database_target_digest_before_backup_and_keeps_absent_recovery_unchanged(
    fake_cloud: dict[str, object],
) -> None:
    """#1783 W4: admission forwards verified database_target_digest to deploy, which checks W1 before backup."""

    jobs = _release_jobs()
    admission = jobs["admission"]
    deploy = jobs["deploy"]

    assert admission["outputs"]["database_target_digest"] == (
        "${{ steps.extract-admitted-manifest.outputs.database_target_digest }}"
    )
    assert deploy["env"]["ODP_EXPECTED_DATABASE_TARGET_DIGEST"] == (
        "${{ needs.admission.outputs.database_target_digest }}"
    )
    assert deploy["env"]["ODP_DATABASE_TARGET_DATABASE"] == "${{ vars.ODP_DATABASE_TARGET_DATABASE }}"
    assert deploy["env"]["ODP_DATABASE_TARGET_DB_USER"] == "${{ vars.ODP_DATABASE_TARGET_DB_USER }}"
    assert deploy["env"]["ODP_DATABASE_TARGET_PERMITTED_DB_USERS"] == (
        "${{ vars.ODP_DATABASE_TARGET_PERMITTED_DB_USERS }}"
    )

    # Ordering: WIF + Cloud SDK -> W1 database_target preflight -> pre-migration backup -> deploy script.
    wif_idx = _step_index(deploy, "Authenticate to Google Cloud (WIF)")
    sdk_idx = _step_index(deploy, "Set up Cloud SDK")
    w1_idx = _step_index(deploy, "Verify production database_target before pre-migration backup")
    backup_idx = _step_index(deploy, "Take pre-migration production Cloud SQL backup")
    deploy_idx = _step_index(deploy, "Deploy Cloud Run by immutable digest")
    assert wif_idx < sdk_idx < w1_idx < backup_idx < deploy_idx

    w1_step = _named_step(deploy, "Verify production database_target before pre-migration backup")
    assert w1_step["if"] == "${{ inputs.environment == 'production' }}"
    assert "--database-target" in w1_step["run"]
    assert "--expected-database-target-digest" in w1_step["run"]
    assert 'if [ -n "${ODP_EXPECTED_DATABASE_TARGET_DIGEST:-}" ]; then' in w1_step["run"]

    # READBACK backup step semantics remain intact.
    backup_step = _named_step(deploy, "Take pre-migration production Cloud SQL backup")
    assert 'mine[0]["instance"] == os.environ["SQL_INSTANCE"]' in backup_step["run"]

    # Extract step forwards None as "" (absent recovery unchanged) and 64-hex digest verbatim; rejects malformed.
    receipt_dir = Path(fake_cloud["tmp"]) / ".odp_data/release"  # type: ignore[arg-type]
    receipt_dir.mkdir(parents=True, exist_ok=True)
    receipt_path = receipt_dir / "release-admission-receipt.json"
    digest = "a" * 64
    for raw_digest, expected_out, ok in (
        (None, "", True),
        (digest, digest, True),
        ("not-a-digest", "", False),
    ):
        receipt_path.write_text(
            json.dumps(
                {
                    "manifest_digest": "sha256:" + "b" * 64,
                    "release_profile": "core-ops",
                    "database_target_digest": raw_digest,
                }
            ),
            encoding="utf-8",
        )
        out_file = Path(fake_cloud["tmp"]) / "gh-out.txt"  # type: ignore[arg-type]
        out_file.write_text("", encoding="utf-8")
        env = dict(fake_cloud["env"])  # type: ignore[arg-type]
        env["GITHUB_OUTPUT"] = str(out_file)
        result = subprocess.run(
            ["bash", "-c", _named_step(admission, "Extract admitted manifest digest")["run"]],
            cwd=fake_cloud["tmp"],  # type: ignore[arg-type]
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )
        assert (result.returncode == 0) is ok, result.stderr
        if ok:
            lines = dict(line.split("=", 1) for line in out_file.read_text(encoding="utf-8").splitlines() if "=" in line)
            assert lines["database_target_digest"] == expected_out


def test_staging_restore_ab_input_is_optional_and_binds_cleanup_to_the_verify_receipt() -> None:
    """#1783 W3/W4: optional restore_ab_alembic_revision passes to create/verify and binds cleanup-restore-ab."""

    workflow = yaml.safe_load(RELEASE_WORKFLOW.read_text(encoding="utf-8"))
    inputs = workflow.get("on", workflow.get(True))["workflow_dispatch"]["inputs"]
    assert inputs["restore_ab_alembic_revision"]["required"] is False
    assert inputs["restore_ab_alembic_revision"]["default"] == ""

    deploy = _release_jobs()["deploy"]
    create_step = _named_step(deploy, "Execute ephemeral staging lifecycle create")
    verify_step = _named_step(deploy, "Execute ephemeral staging rehearsal verification")
    cleanup_ab_step = _named_step(deploy, "Retire isolated A/B staging restore rehearsal resources")
    upload_step = _named_step(deploy, "Upload staging lifecycle receipts")

    for step in (create_step, verify_step):
        assert step["env"]["RESTORE_AB_ALEMBIC_REVISION"] == "${{ inputs.restore_ab_alembic_revision }}"
        assert 'if [ -n "${RESTORE_AB_ALEMBIC_REVISION:-}" ]; then' in step["run"]
        assert '--restore-ab-alembic-revision "${RESTORE_AB_ALEMBIC_REVISION}"' in step["run"]

    assert cleanup_ab_step["if"] == (
        "${{ always() && inputs.environment == 'staging' && inputs.restore_ab_alembic_revision != '' }}"
    )
    assert "staging_lifecycle.py cleanup-restore-ab" in cleanup_ab_step["run"]
    assert '--verify-receipt "${RELEASE_RECEIPT_DIR}/staging-rehearsal-receipt.json"' in cleanup_ab_step["run"]
    assert '--receipt "${RELEASE_RECEIPT_DIR}/staging-cleanup-restore-ab.json"' in cleanup_ab_step["run"]
    assert ".odp_data/release/staging-cleanup-restore-ab.json" in upload_step["with"]["path"]

    assert (
        _step_index(deploy, "Execute ephemeral staging rehearsal verification")
        < _step_index(deploy, "Retire isolated A/B staging restore rehearsal resources")
        < _step_index(deploy, "Upload staging lifecycle receipts")
    )


def test_an_interrupted_release_closes_its_scheduler_triggers_from_the_same_attempt() -> None:
    steps = _job_steps(_deploy_job())
    names = [step.get("name") for step in steps]
    live = names.index("Deploy Cloud Run by immutable digest")
    closing = names.index("Restore Cloud Scheduler triggers after an interrupted release")
    # Right after the release, so a repaired restore is what the read-back sees.
    assert closing == live + 1 < names.index("Read back dev live state after a failed live step")

    condition = steps[closing]["if"]
    assert "always()" in condition  # failure() and success() are both false after a cancellation
    assert "inputs.environment != 'staging'" in condition
    for settled in ("success", "skipped"):
        assert f"steps.live-deploy.outcome != '{settled}'" in condition

    record = steps[closing]["env"]["ODP_SCHEDULER_RECOVERY_DIR"]
    assert record == steps[live]["env"]["ODP_SCHEDULER_RECOVERY_DIR"]
    assert record.startswith("${{ runner.temp }}/")
    assert "github.run_id" in record and "github.run_attempt" in record
    # The shared release functions do the work; the step has no logic of its own.
    assert steps[closing]["run"].split("\n")[:2] == [
        "source product_ops/deployment/cloud_run_release_traffic.sh",
        'finalize_release_scheduler_triggers "${ODP_SCHEDULER_RECOVERY_DIR}"',
    ]


def test_no_release_artifact_can_contain_the_scheduler_recovery_record() -> None:
    for job in _release_jobs().values():
        for step in _job_steps(job):
            if not str(step.get("uses", "")).startswith("actions/upload-artifact@"):
                continue
            paths = str(step["with"]["path"])
            assert "runner.temp" not in paths and "RUNNER_TEMP" not in paths
            assert "cloud-scheduler-recovery" not in paths
            for path in paths.split():
                assert not path.startswith(("/", "~", "..")), path


# ---------------------------------------------------------------------------
# DEV-FIX-5A92EA56F4C2C8D2: image-tag-lookup-error-masking regression suite.
# Exercises the verbatim `existing-images` and `publish-images` steps, in workflow
# order and joined by the workflow's own `env` wiring, from `.github/workflows/deploy-dev.yml`
# and `build_publish_sign()` from `deploy_cloud_run_waji.sh` against the real
# `product_ops/deployment/cloud_run_release_traffic.sh` helper with offline
# fake `gcloud`, fake `docker`, and stub `sign_images.sh`.
# ---------------------------------------------------------------------------

_TAG_LOOKUP_REPO = "asia-east1-docker.pkg.dev/project/repo"
_TAG_LOOKUP_SHA = "e" * 40
_TAG_LOOKUP_TAG = f"release-{_TAG_LOOKUP_SHA}"
_TAG_LOOKUP_DIGEST = "sha256:" + "1" * 64
_TAG_LOOKUP_SIG_DIGEST = "sha256:" + "2" * 64
_TAG_LOOKUP_ATT_DIGEST = "sha256:" + "3" * 64
_TAG_LOOKUP_NOT_FOUND_STDERR = (
    "ERROR: (gcloud.artifacts.docker.images.describe) Image not found.\n\n"
    "A valid container image can be referenced by tag or digest, has the format of\n"
    "  LOCATION-docker.pkg.dev/PROJECT-ID/REPOSITORY-ID/IMAGE:tag\n"
    "  LOCATION-docker.pkg.dev/PROJECT-ID/REPOSITORY-ID/IMAGE@sha256:digest\n"
)

_TAG_LOOKUP_FAKE_GCLOUD = r"""
import json, os, pathlib, sys

args = sys.argv[1:]
calls_path = pathlib.Path(os.environ["CALLS"])
state_path = pathlib.Path(os.environ["STATE"])
state = json.loads(state_path.read_text(encoding="utf-8"))
with calls_path.open("a", encoding="utf-8") as handle:
    handle.write(json.dumps({"tool": "gcloud", "args": args}) + "\n")

if args[:2] == ["auth", "configure-docker"]:
    sys.exit(0)

if args[:4] == ["artifacts", "docker", "images", "describe"]:
    ref = args[4]
    faults = state.get("faults", {})
    if ref in faults:
        fault = faults[ref]
        if fault.get("stdout"):
            sys.stdout.write(fault["stdout"])
        if fault.get("stderr"):
            sys.stderr.write(fault["stderr"])
        sys.exit(fault.get("rc", 1))
    refs = state.get("refs", {})
    if ref in refs:
        print(refs[ref])
        sys.exit(0)
    sys.stderr.write(os.environ["NOT_FOUND_STDERR"])
    sys.exit(1)

sys.stderr.write(f"unexpected gcloud call: {args!r}\n")
sys.exit(2)
"""

_TAG_LOOKUP_FAKE_DOCKER = r"""
import json, os, pathlib, sys

args = sys.argv[1:]
calls_path = pathlib.Path(os.environ["CALLS"])
state_path = pathlib.Path(os.environ["STATE"])
state = json.loads(state_path.read_text(encoding="utf-8"))
with calls_path.open("a", encoding="utf-8") as handle:
    handle.write(json.dumps({"tool": "docker", "args": args}) + "\n")

if args and args[0] == "push":
    state.setdefault("refs", {})[args[1]] = os.environ["DIGEST"]
    state_path.write_text(json.dumps(state), encoding="utf-8")
sys.exit(0)
"""

_TAG_LOOKUP_FAKE_SIGN = r"""#!/usr/bin/env python3
import json, os, pathlib, sys

args = sys.argv[1:]
calls_path = pathlib.Path(os.environ["CALLS"])
state_path = pathlib.Path(os.environ["STATE"])
state = json.loads(state_path.read_text(encoding="utf-8"))
with calls_path.open("a", encoding="utf-8") as handle:
    handle.write(json.dumps({"tool": "sign_images.sh", "args": args}) + "\n")

if args and args[0] in ("sign", "attest"):
    image = args[1]
    repo = image.split("@", 1)[0]
    digest_hex = os.environ["DIGEST"].split(":", 1)[1]
    suffix = "sig" if args[0] == "sign" else "att"
    ref = f"{repo}:sha256-{digest_hex}.{suffix}"
    state.setdefault("refs", {})[ref] = (
        os.environ["SIG_DIGEST"] if suffix == "sig" else os.environ["ATT_DIGEST"]
    )
    state_path.write_text(json.dumps(state), encoding="utf-8")
sys.exit(0)
"""


def _publication_steps() -> tuple[dict[str, object], dict[str, object]]:
    steps = {s.get("id"): s for s in _release_jobs()["build"]["steps"]}
    assert "existing-images" in steps, "the tag lookup is not a step of its own"
    return steps["existing-images"], steps["publish-images"]


def _step_env(step: dict[str, object], outputs: dict[str, str]) -> dict[str, str]:
    """Resolve a step's `env` the way Actions does: an unset output is empty."""

    resolved = {}
    for name, expression in step.get("env", {}).items():
        match = re.fullmatch(
            r"\$\{\{ steps\.existing-images\.outputs\.(\w+) \}\}", expression
        )
        assert match, f"unmodelled step env {name}={expression!r}"
        resolved[name] = outputs.get(match.group(1), "")
    return resolved


def _setup_publish_images_harness(tmp_path: Path):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    for tool, body in (
        ("gcloud", f"#!{sys.executable}\n" + _TAG_LOOKUP_FAKE_GCLOUD),
        ("docker", f"#!{sys.executable}\n" + _TAG_LOOKUP_FAKE_DOCKER),
        ("cosign", f"#!{sys.executable}\nimport json, os, sys\nopen(os.environ['CALLS'],'a').write(json.dumps({{'tool':'cosign','args':sys.argv[1:]}})+'\\n')\n"),
    ):
        path = bin_dir / tool
        path.write_text(body, encoding="utf-8")
        path.chmod(0o755)
    sign_helper = tmp_path / "delivery_toolchain/security/sign_images.sh"
    sign_helper.parent.mkdir(parents=True)
    sign_helper.write_text(_TAG_LOOKUP_FAKE_SIGN, encoding="utf-8")
    sign_helper.chmod(0o755)
    traffic_helper = tmp_path / "product_ops/deployment/cloud_run_release_traffic.sh"
    traffic_helper.parent.mkdir(parents=True)
    traffic_helper.symlink_to(ROOT / "product_ops/deployment/cloud_run_release_traffic.sh")
    sbom = tmp_path / "sbom.json"
    sbom.write_text("{}\n", encoding="utf-8")
    state_path = tmp_path / "state.json"
    calls_path = tmp_path / "calls.jsonl"
    output_path = tmp_path / "github-output.txt"
    base_env = {
        **os.environ,
        "PATH": f"{bin_dir}:{os.environ['PATH']}",
        "GCP_REGION": "asia-east1",
        "GCP_PROJECT": "project",
        "GCP_AR_REPO": "repo",
        "API_SERVICE": "api",
        "WEB_SERVICE": "web",
        "WORKER_JOB": "worker",
        "SCHEDULER_JOB": "scheduler",
        "ODAY_RELEASE_SHA": _TAG_LOOKUP_SHA,
        "IMAGE_TAG": _TAG_LOOKUP_TAG,
        "SBOM_PATH": str(sbom),
        "GITHUB_OUTPUT": str(output_path),
        "STATE": str(state_path),
        "CALLS": str(calls_path),
        "DIGEST": _TAG_LOOKUP_DIGEST,
        "SIG_DIGEST": _TAG_LOOKUP_SIG_DIGEST,
        "ATT_DIGEST": _TAG_LOOKUP_ATT_DIGEST,
        "NOT_FOUND_STDERR": _TAG_LOOKUP_NOT_FOUND_STDERR,
    }

    def run_step(
        *,
        existing_components: tuple[str, ...] = (),
        faults: dict[str, dict[str, object]] | None = None,
        handoff: dict[str, str] | None = None,
        extra_env: dict[str, str] | None = None,
    ) -> tuple[subprocess.CompletedProcess[str], list[dict[str, object]], str]:
        refs: dict[str, str] = {}
        digest_hex = _TAG_LOOKUP_DIGEST.split(":", 1)[1]
        for component in existing_components:
            repo = f"{_TAG_LOOKUP_REPO}/{component}"
            refs[f"{repo}:{_TAG_LOOKUP_TAG}"] = _TAG_LOOKUP_DIGEST
            refs[f"{repo}:sha256-{digest_hex}.sig"] = _TAG_LOOKUP_SIG_DIGEST
            refs[f"{repo}:sha256-{digest_hex}.att"] = _TAG_LOOKUP_ATT_DIGEST
        state_path.write_text(
            json.dumps({"refs": refs, "faults": faults or {}}), encoding="utf-8"
        )
        calls_path.write_text("", encoding="utf-8")
        outputs: dict[str, str] = {}
        for step in _publication_steps():
            with calls_path.open("a", encoding="utf-8") as handle:
                handle.write(json.dumps({"tool": "step", "args": [step["id"]]}) + "\n")
            output_path.write_text("", encoding="utf-8")
            proc = subprocess.run(
                ["/bin/bash", "-c", step["run"]],
                cwd=tmp_path,
                env={**base_env, **(extra_env or {}), **_step_env(step, outputs)},
                capture_output=True,
                text=True,
                timeout=30,
                check=False,
            )
            if proc.returncode != 0:
                break
            outputs = dict(
                line.split("=", 1)
                for line in output_path.read_text(encoding="utf-8").splitlines()
            )
            outputs.update(handoff or {})
        calls = [
            json.loads(line)
            for line in calls_path.read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]
        return proc, calls, output_path.read_text(encoding="utf-8")

    return run_step


def _steps_run(calls: list[dict[str, object]]) -> list[str]:
    return [c["args"][0] for c in calls if c["tool"] == "step"]


def _release_tag_lookups(calls: list[dict[str, object]]) -> list[str]:
    return [
        c["args"][4]
        for c in calls
        if c["tool"] == "gcloud"
        and c["args"][:4] == ["artifacts", "docker", "images", "describe"]
        and c["args"][4].endswith(f":{_TAG_LOOKUP_TAG}")
    ]


def test_tag_lookup_step_removes_error_swallowing() -> None:
    for step in _publication_steps():
        assert 'resolve_image_digest "${tagged}" || true' not in step["run"]


def test_tag_lookup_is_a_named_step_directly_before_the_build() -> None:
    """A refused lookup must be readable from the failed step's name alone.

    Run 51598991962 failed on `category=billing_disabled` during the lookup and
    was reported as a failure of "Build, publish, sign, and attest".
    """

    lookup, publish = _publication_steps()
    steps = _release_jobs()["build"]["steps"]
    assert steps.index(publish) == steps.index(lookup) + 1
    assert lookup["name"] == "Look up existing release image tags in Artifact Registry"
    for step in (lookup, publish):
        # Either key would let the build run after a refused lookup.
        assert "if" not in step and "continue-on-error" not in step
    for command in ("docker build", "docker push", "sign_images.sh"):
        assert command not in lookup["run"]
    assert "refusing to rebuild or move an existing tag" in lookup["run"]
    assert "refusing to rebuild or move an existing tag" not in publish["run"]


def test_tag_lookup_all_absent_explicitly_builds_pushes_signs_and_attests(
    tmp_path: Path,
) -> None:
    run_step = _setup_publish_images_harness(tmp_path)
    proc, calls, output = run_step()
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert _steps_run(calls) == ["existing-images", "publish-images"]
    # One lookup before anything is built, then one readback after each push.
    first_build = next(i for i, c in enumerate(calls) if c["tool"] == "docker")
    assert len(_release_tag_lookups(calls[:first_build])) == 4
    assert len(_release_tag_lookups(calls)) == 8
    assert len([c for c in calls if c["tool"] == "docker" and c["args"][0] == "build"]) == 4
    assert len([c for c in calls if c["tool"] == "docker" and c["args"][0] == "push"]) == 4
    for op in ("sign", "verify", "attest"):
        assert len([c for c in calls if c["tool"] == "sign_images.sh" and c["args"][0] == op]) == 4
    for component in ("api", "web", "worker", "scheduler"):
        assert f"{component}_image={_TAG_LOOKUP_REPO}/{component}@{_TAG_LOOKUP_DIGEST}" in output
    assert "signature_refs=" in output
    assert "sbom_refs=" in output


@pytest.mark.parametrize(
    ("fault", "expected_category", "secrets"),
    (
        pytest.param(
            {
                "rc": 1,
                "stderr": (
                    "ERROR: (gcloud.artifacts.docker.images.describe) PERMISSION_DENIED: "
                    "This API method requires billing to be enabled.\n"
                ),
            },
            "billing_disabled",
            (),
            id="billing_disabled",
        ),
        pytest.param(
            {
                "rc": 1,
                "stderr": (
                    "ERROR: (gcloud.artifacts.docker.images.describe) PERMISSION_DENIED: "
                    "Permission 'artifactregistry.repositories.get' denied\n"
                ),
            },
            "permission_denied",
            (),
            id="permission_denied",
        ),
        pytest.param(
            {
                "rc": 1,
                "stderr": (
                    "ERROR: (gcloud.artifacts.docker.images.describe) UNAUTHENTICATED: "
                    'invalid_grant {"access_token":"ya29.fake-secret-token-value"} '
                    "Authorization: Bearer ya29.second-secret\n"
                ),
            },
            "authentication_failed",
            (
                "ya29.fake-secret-token-value",
                "ya29.second-secret",
                "access_token",
                "Authorization: Bearer",
            ),
            id="authentication_failed",
        ),
        pytest.param(
            {
                "rc": 1,
                "stderr": (
                    "ERROR: (gcloud.artifacts.docker.images.describe) HTTPError: "
                    "Failed to connect: Name or service not known\n"
                ),
            },
            "network_error",
            (),
            id="network_error",
        ),
        pytest.param(
            {
                "rc": 1,
                "stderr": (
                    "ERROR: (gcloud.artifacts.docker.images.describe) NOT_FOUND: "
                    'Repository "projects/p/locations/r/repositories/repo" was not found\n'
                ),
            },
            "repository_not_found",
            (),
            id="repository_not_found",
        ),
        pytest.param(
            {
                "rc": 1,
                "stderr": (
                    "ERROR: (gcloud.artifacts.docker.images.describe) NOT_FOUND: "
                    'Repository "projects/p/locations/asia-east1/repositories/repo" was not found. '
                    "This command is authenticated as deployer@example.com which is the active "
                    "account specified by the [core/account] property.\n"
                ),
            },
            "repository_not_found",
            (),
            id="repository_not_found_with_active_account_footer",
        ),
        pytest.param(
            {
                "rc": 1,
                "stderr": (
                    "ERROR: (gcloud.artifacts.docker.images.describe) NOT_FOUND: "
                    'Repository "projects/p/locations/asia-east1/repositories/repo" was not found. '
                    "This command is authenticated as deployer@example.com using the credentials "
                    "in /tmp/cred.json, specified by the [auth/credential_file_override] property.\n"
                ),
            },
            "repository_not_found",
            (),
            id="repository_not_found_with_credential_file_override_footer",
        ),
        pytest.param(
            {
                "rc": 1,
                "stderr": (
                    "ERROR: (gcloud.artifacts.docker.images.describe) There was a problem refreshing "
                    'your current auth tokens: HTTPSConnectionPool(host="oauth2.googleapis.com", '
                    'port=443): Max retries exceeded with url: /token (Caused by NewConnectionError('
                    '"<urllib3.connection.HTTPSConnection object>: Failed to establish a new '
                    'connection: [Errno -3] Temporary failure in name resolution"))\n'
                    "Please run:\n\n"
                    "  $ gcloud auth login\n\n"
                    "to obtain new credentials.\n\n"
                    "If you have already logged in with a different account, run:\n\n"
                    "  $ gcloud config set account ACCOUNT\n\n"
                    "to select an already authenticated account to use.\n"
                ),
            },
            "network_error",
            (),
            id="token_refresh_network_error",
        ),
        pytest.param(
            {
                "rc": 1,
                "stderr": (
                    "ERROR: (gcloud.artifacts.docker.images.describe) There was a problem refreshing "
                    'your current auth tokens: ("invalid_grant: Token has been expired or revoked.", '
                    '{"error": "invalid_grant"})\n'
                    "Please run:\n\n"
                    "  $ gcloud auth login\n\n"
                    "to obtain new credentials.\n"
                ),
            },
            "authentication_failed",
            (),
            id="token_refresh_invalid_grant",
        ),
        pytest.param(
            {
                "rc": 1,
                "stderr": (
                    "ERROR: (gcloud.artifacts.docker.images.describe) You do not currently have an "
                    "active account selected.\n"
                    "Please run:\n\n"
                    "  $ gcloud auth login\n\n"
                    "to obtain new credentials.\n"
                ),
            },
            "authentication_failed",
            (),
            id="no_active_account",
        ),
        pytest.param(
            {"rc": 1, "stderr": ""},
            "unrecognized_lookup_error",
            (),
            id="unrecognized_empty_stderr",
        ),
        pytest.param(
            {
                "rc": 1,
                "stderr": (
                    "ERROR: (gcloud.artifacts.docker.images.describe) INTERNAL: "
                    "transient backend failure\n"
                ),
            },
            "unrecognized_lookup_error",
            (),
            id="unrecognized_internal_error",
        ),
        pytest.param(
            {
                "rc": 1,
                "stderr": (
                    "ERROR: (gcloud.artifacts.docker.images.describe) INTERNAL: "
                    "transient backend failure. This command is authenticated as "
                    "deployer@example.com which is the active account specified by the "
                    "[core/account] property.\n"
                ),
            },
            "unrecognized_lookup_error",
            (),
            id="unrecognized_internal_error_with_active_account_footer",
        ),
        pytest.param(
            {
                "rc": 1,
                "stderr": (
                    _TAG_LOOKUP_NOT_FOUND_STDERR
                    + "ERROR: (gcloud.artifacts.docker.images.describe) INTERNAL: "
                    "secondary failure\n"
                ),
            },
            "unrecognized_lookup_error",
            (),
            id="not_found_with_other_error_line",
        ),
        pytest.param(
            {
                "rc": 1,
                "stdout": "unexpected-output\n",
                "stderr": _TAG_LOOKUP_NOT_FOUND_STDERR,
            },
            "unrecognized_lookup_error",
            (),
            id="not_found_with_nonempty_stdout",
        ),
        pytest.param(
            {
                "rc": 1,
                "stderr": (
                    "ERROR: (gcloud.artifacts.docker.images.describe) PERMISSION_DENIED: "
                    "Image not found.\n"
                ),
            },
            "permission_denied",
            (),
            id="unrecognized_spoofed_not_found",
        ),
        pytest.param(
            {"rc": 0, "stdout": ""},
            "malformed_output",
            (),
            id="malformed_empty_stdout",
        ),
        pytest.param(
            {"rc": 0, "stdout": "not-a-digest\n"},
            "malformed_output",
            (),
            id="malformed_invalid_digest",
        ),
        pytest.param(
            {"rc": 0, "stdout": f"{_TAG_LOOKUP_DIGEST}\n{_TAG_LOOKUP_SIG_DIGEST}\n"},
            "malformed_output",
            (),
            id="malformed_two_digests",
        ),
        pytest.param(
            {"rc": 0, "stdout": "Bearer ya29.stdout-secret-token\n"},
            "malformed_output",
            ("ya29.stdout-secret-token",),
            id="malformed_stdout_secret",
        ),
    ),
)
def test_tag_lookup_failure_stops_without_building_or_leaking_credentials(
    tmp_path: Path,
    fault: dict[str, object],
    expected_category: str,
    secrets: tuple[str, ...],
) -> None:
    run_step = _setup_publish_images_harness(tmp_path)
    api_tagged = f"{_TAG_LOOKUP_REPO}/api:{_TAG_LOOKUP_TAG}"
    proc, calls, output = run_step(faults={api_tagged: fault})
    combined = proc.stdout + proc.stderr
    assert proc.returncode != 0, (
        f"expected non-zero stop on {expected_category}, got rc=0; "
        f"docker calls={[c for c in calls if c['tool'] == 'docker']}"
    )
    assert _steps_run(calls) == ["existing-images"]
    assert not any(c["tool"] in ("docker", "sign_images.sh") for c in calls), calls
    assert api_tagged in proc.stderr, combined
    assert f"category={expected_category}" in proc.stderr, combined
    assert output == ""
    for secret in secrets:
        assert secret not in combined, f"leaked sensitive string {secret!r}"


def test_tag_lookup_complete_set_reuses_digests_and_verifies_only(tmp_path: Path) -> None:
    run_step = _setup_publish_images_harness(tmp_path)
    proc, calls, output = run_step(
        existing_components=("api", "web", "worker", "scheduler")
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert len(_release_tag_lookups(calls)) == 4
    assert not any(c["tool"] == "docker" for c in calls)
    assert [c["args"][0] for c in calls if c["tool"] == "sign_images.sh"] == ["verify"] * 4
    for component in ("api", "web", "worker", "scheduler"):
        assert f"{component}_image={_TAG_LOOKUP_REPO}/{component}@{_TAG_LOOKUP_DIGEST}" in output
    assert "signature_refs=" in output
    assert "sbom_refs=" in output


@pytest.mark.parametrize(
    "existing_components",
    (
        ("api",),
        ("api", "web"),
        ("api", "web", "worker"),
    ),
)
def test_tag_lookup_partial_set_refuses_rebuild(
    tmp_path: Path, existing_components: tuple[str, ...]
) -> None:
    run_step = _setup_publish_images_harness(tmp_path)
    proc, calls, output = run_step(existing_components=existing_components)
    assert proc.returncode != 0
    assert _steps_run(calls) == ["existing-images"]
    assert "refusing to rebuild or move an existing tag" in proc.stderr
    assert not any(c["tool"] in ("docker", "sign_images.sh") for c in calls)
    assert output == ""


@pytest.mark.parametrize("existing_count", ("", "3"))
def test_publish_refuses_a_handoff_that_is_neither_absent_nor_complete(
    tmp_path: Path, existing_count: str
) -> None:
    """A lost lookup output expands to empty; that must not read as "build"."""

    run_step = _setup_publish_images_harness(tmp_path)
    proc, calls, output = run_step(handoff={"existing_count": existing_count})
    assert proc.returncode != 0
    assert "refusing to build" in proc.stderr
    assert _steps_run(calls) == ["existing-images", "publish-images"]
    assert not any(c["tool"] in ("docker", "sign_images.sh") for c in calls)
    assert output == ""


def test_tag_lookup_existing_then_lookup_error_stops_with_error_not_incomplete(
    tmp_path: Path,
) -> None:
    run_step = _setup_publish_images_harness(tmp_path)
    web_tagged = f"{_TAG_LOOKUP_REPO}/web:{_TAG_LOOKUP_TAG}"
    proc, calls, output = run_step(
        existing_components=("api",),
        faults={
            web_tagged: {
                "rc": 1,
                "stderr": (
                    "ERROR: (gcloud.artifacts.docker.images.describe) PERMISSION_DENIED: "
                    "This API method requires billing to be enabled.\n"
                ),
            }
        },
    )
    assert proc.returncode != 0
    assert _steps_run(calls) == ["existing-images"]
    assert web_tagged in proc.stderr
    assert "category=billing_disabled" in proc.stderr
    assert "incomplete" not in proc.stderr
    assert not any(c["tool"] in ("docker", "sign_images.sh") for c in calls)
    assert output == ""


@pytest.mark.parametrize("mode_env", ({"ODP_DEPLOY_BY_DIGEST": "true"}, {"ODP_SKIP_BUILD": "true"}))
@pytest.mark.parametrize(
    ("fault", "expected_category"),
    (
        (
            {
                "rc": 1,
                "stderr": (
                    "ERROR: (gcloud.artifacts.docker.images.describe) PERMISSION_DENIED: "
                    "This API method requires billing to be enabled.\n"
                ),
            },
            "billing_disabled",
        ),
        (
            {
                "rc": 1,
                "stderr": (
                    "ERROR: (gcloud.artifacts.docker.images.describe) PERMISSION_DENIED: "
                    "Permission 'artifactregistry.repositories.get' denied\n"
                ),
            },
            "permission_denied",
        ),
        (
            {
                "rc": 1,
                "stderr": (
                    "ERROR: (gcloud.artifacts.docker.images.describe) HTTPError: "
                    "Failed to connect: Name or service not known\n"
                ),
            },
            "network_error",
        ),
        (
            {"rc": 0, "stdout": "not-a-digest\n"},
            "malformed_output",
        ),
    ),
)
def test_tag_lookup_deploy_script_build_publish_sign_stops_on_lookup_error(
    tmp_path: Path,
    mode_env: dict[str, str],
    fault: dict[str, object],
    expected_category: str,
) -> None:
    _setup_publish_images_harness(tmp_path)
    script_text = _deploy_script_text()
    start = script_text.index("build_publish_sign() {")
    end = script_text.index('\nbuild_publish_sign "API"', start)
    func_src = script_text[start:end]

    image = f"{_TAG_LOOKUP_REPO}/api:{_TAG_LOOKUP_TAG}"
    state_path = tmp_path / "state.json"
    calls_path = tmp_path / "calls.jsonl"
    state_path.write_text(json.dumps({"refs": {}, "faults": {image: fault}}), encoding="utf-8")
    calls_path.write_text("", encoding="utf-8")

    env = {
        **os.environ,
        **mode_env,
        "PATH": f"{tmp_path / 'bin'}:{os.environ['PATH']}",
        "STATE": str(state_path),
        "CALLS": str(calls_path),
        "NOT_FOUND_STDERR": _TAG_LOOKUP_NOT_FOUND_STDERR,
        "API_IMAGE": image,
    }
    proc = subprocess.run(
        [
            "/bin/bash",
            "-euo",
            "pipefail",
            "-c",
            f'source product_ops/deployment/cloud_run_release_traffic.sh\n{func_src}\nbuild_publish_sign "API" API_IMAGE "infra/docker/api.Dockerfile"\n',
        ],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    calls = [
        json.loads(line)
        for line in calls_path.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    assert proc.returncode != 0
    assert image in proc.stderr
    assert f"category={expected_category}" in proc.stderr
    assert not any(c["tool"] in ("cosign", "sign_images.sh", "docker") for c in calls), calls


_PUBLIC_MAP_BUILD_VARS = (
    "NEXT_PUBLIC_ODP_MAP_TILE_URL",
    "NEXT_PUBLIC_ODP_GEOCODER_URL",
    "NEXT_PUBLIC_ODP_MAP_ATTRIBUTION",
    "NEXT_PUBLIC_ODP_MAP_TERMS_URL",
)


def test_build_job_wires_public_map_vars_from_environment_only() -> None:
    jobs = _release_jobs()
    build_env = jobs["build"]["env"]
    for name in _PUBLIC_MAP_BUILD_VARS:
        assert build_env[name] == "${{ vars." + name + " }}"
        assert name not in REQUIRED_VARIABLES["build"]
        assert "secrets." not in build_env[name]


@pytest.mark.parametrize(
    ("extra_env", "expected_values"),
    [
        (
            {
                "NEXT_PUBLIC_ODP_MAP_TILE_URL": "https://tiles.example.invalid/{z}/{x}/{y}.png",
                "NEXT_PUBLIC_ODP_GEOCODER_URL": "https://geocoder.example.invalid/search",
                "NEXT_PUBLIC_ODP_MAP_ATTRIBUTION": "Synthetic Map Tiles (Test)",
                "NEXT_PUBLIC_ODP_MAP_TERMS_URL": "https://tiles.example.invalid/terms",
            },
            {
                "NEXT_PUBLIC_ODP_MAP_TILE_URL": "https://tiles.example.invalid/{z}/{x}/{y}.png",
                "NEXT_PUBLIC_ODP_GEOCODER_URL": "https://geocoder.example.invalid/search",
                "NEXT_PUBLIC_ODP_MAP_ATTRIBUTION": "Synthetic Map Tiles (Test)",
                "NEXT_PUBLIC_ODP_MAP_TERMS_URL": "https://tiles.example.invalid/terms",
            },
        ),
        (
            {},
            {name: "" for name in _PUBLIC_MAP_BUILD_VARS},
        ),
    ],
)
def test_publish_images_passes_public_map_build_args_only_to_web(
    tmp_path: Path,
    extra_env: dict[str, str],
    expected_values: dict[str, str],
) -> None:
    run_step = _setup_publish_images_harness(tmp_path)
    proc, calls, _output = run_step(extra_env=extra_env)
    assert proc.returncode == 0, proc.stderr
    assert _steps_run(calls) == ["existing-images", "publish-images"]

    docker_builds = [c["args"] for c in calls if c["tool"] == "docker" and c["args"][:1] == ["build"]]
    assert len(docker_builds) == 4
    for args in docker_builds:
        dockerfile = args[args.index("-f") + 1]
        build_args = [args[i + 1] for i, token in enumerate(args) if token == "--build-arg"]
        if dockerfile == "infra/docker/web.Dockerfile":
            for name, expected_val in expected_values.items():
                assert f"{name}={expected_val}" in build_args
        else:
            assert build_args == []

    for action in ("sign", "verify", "attest"):
        seen = [c for c in calls if c["tool"] == "sign_images.sh" and c["args"][:1] == [action]]
        assert len(seen) == 4


def test_publish_images_reuse_skips_build_and_preserves_verify_with_map_vars_set(
    tmp_path: Path,
) -> None:
    run_step = _setup_publish_images_harness(tmp_path)
    proc, calls, _output = run_step(
        existing_components=("api", "web", "worker", "scheduler"),
        extra_env={
            "NEXT_PUBLIC_ODP_MAP_TILE_URL": "https://tiles.example.invalid/{z}/{x}/{y}.png",
            "NEXT_PUBLIC_ODP_GEOCODER_URL": "https://geocoder.example.invalid/search",
            "NEXT_PUBLIC_ODP_MAP_ATTRIBUTION": "Synthetic Map Tiles (Test)",
            "NEXT_PUBLIC_ODP_MAP_TERMS_URL": "https://tiles.example.invalid/terms",
        },
    )
    assert proc.returncode == 0, proc.stderr
    assert _steps_run(calls) == ["existing-images", "publish-images"]
    assert not any(c["tool"] == "docker" for c in calls)
    assert not any(c["tool"] == "sign_images.sh" and c["args"][:1] in (["sign"], ["attest"]) for c in calls)
    verifies = [c for c in calls if c["tool"] == "sign_images.sh" and c["args"][:1] == ["verify"]]
    assert len(verifies) == 4
