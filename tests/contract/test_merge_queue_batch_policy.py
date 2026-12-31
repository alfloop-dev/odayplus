"""Contract tests for merge queue batch policy and CI/CD workflow contracts.

Implements the 6 automated verification matrix scenarios specified in
WP-35B / implementation-handoff.md §3.2 (ODP-MERGE-QUEUE-BATCH-DESIGN-001).

What these tests do and do not prove
------------------------------------
Scenarios 1, 2 and 5 assert the checked-in queue configuration and the payload
the apply script would send. Scenarios 3, 4 and 6 assert workflow behaviour,
and 3/4 do so by *executing the real shell body* of
``merge-queue-review-gate.yml`` against a stubbed ``gh``. Asserting on the
workflow text alone cannot see control flow: a ``fail()`` whose ``exit 1`` was
deleted, or a gate that consulted a stale head, still contains every string a
grep would look for. Running the script makes those changes fail here.

The superseded-group tests evaluate the ``concurrency`` expressions checked in
to ``ci.yml`` with the shared Actions evaluator, and drive the real merge_group
reconciler for what a cancelled run does to an approval.

Nothing in this file observes GitHub's live merge queue. Batch formation,
accumulation-timer start points, and live candidate ejection are WP-35C live
acceptance items and are not claimed by any test below. Neither is GitHub's own
cancellation of a superseded run.
"""

from __future__ import annotations

import importlib
import json
import os
import re
import shlex
import shutil
import subprocess
from collections.abc import Callable
from pathlib import Path
from typing import Any
from unittest import mock

import pytest
import yaml

from delivery_toolchain.github.apply_branch_protection import (
    branch_policy,
    build_payload,
    build_ruleset_payload,
    merge_queue_config,
)
from delivery_toolchain.governance.classify_change_review_scope import (
    classify_paths,
    load_manifest,
)
from tests.contract.test_runtime_release_workflow import _actions_expression

ROOT = Path(__file__).resolve().parents[2]
POLICY_PATH = ROOT / ".github/branch-protection/policy.json"
CI_WORKFLOW_PATH = ROOT / ".github/workflows/ci.yml"
REVIEW_GATE_WORKFLOW_PATH = ROOT / ".github/workflows/merge-queue-review-gate.yml"
FROZEN_REVIEW_POLICY_PATH = ROOT / ".github/workflows/frozen-review-policy.yml"
RUNBOOK_PATH = ROOT / "docs/runbooks/dev-merge-queue.md"

# The three required contexts that are GitHub Actions jobs. `task-review-gate`
# is the fourth required context but is a commit *status* posted by the review
# gate workflow, not an Actions check, so it is asserted differently.
ACTIONS_CONTEXTS = ("orchestrator", "product", "product-e2e-gate")
REQUIRED_CONTEXTS = ("orchestrator", "product", "product-e2e-gate", "task-review-gate")

GROUP_HEAD_EXPR = "${{ github.event.merge_group.head_sha }}"
TOOLING_SKIP_IF = "${{ needs.change-scope.outputs.scope != 'development_tooling' }}"
# Empty unless a dev push proved that a merge_group run already passed every job
# it needs. The proof step cannot run on a merge group, so nothing is skipped there.
REUSE_CLAUSE = "needs.change-scope.outputs.reuse_run == ''"
LANE_IF = TOOLING_SKIP_IF.replace(" }}", f" && {REUSE_CLAUSE} }}}}")
SHARD_IF = f"${{{{ {REUSE_CLAUSE} }}}}"

# Distinct, obviously-fake SHAs so an assertion failure names which one leaked.
GROUP_SHA = "b" * 40
PR_HEAD_SHA = "c" * 40
OLD_HEAD_SHA = "d" * 40
NEW_HEAD_SHA = "e" * 40
QUEUE_REF = f"refs/heads/gh-readonly-queue/dev/pr-1284-{'f' * 40}"


def _load_policy() -> dict[str, Any]:
    assert POLICY_PATH.exists(), f"Policy file not found: {POLICY_PATH}"
    return json.loads(POLICY_PATH.read_text(encoding="utf-8"))


def _load_yaml(path: Path) -> dict[str, Any]:
    assert path.exists(), f"YAML workflow file not found: {path}"
    parsed = yaml.safe_load(path.read_text(encoding="utf-8"))
    assert isinstance(parsed, dict), f"Expected dict from {path}, got {type(parsed)}"
    return parsed


def _triggers(workflow: dict[str, Any]) -> dict[str, Any]:
    # PyYAML resolves an unquoted `on:` key to the boolean True.
    triggers = workflow.get(True, workflow.get("on"))
    assert isinstance(triggers, dict), "workflow has no parsable trigger block"
    return triggers


def _review_gate_step() -> dict[str, Any]:
    """The single shell step the review gate runs, taken from the workflow."""
    job = _load_yaml(REVIEW_GATE_WORKFLOW_PATH)["jobs"]["review-gate"]
    # The checkout boundary's Git preflight and denial proof come first and are
    # contracted by tests/tooling/test_ci_product_parallel.py; they are not the gate.
    boundary = {"Require sparse-capable Git before checkout", "Prove protected path stayed out of checkout"}
    run_steps = [step for step in job["steps"] if "run" in step and step.get("name") not in boundary]
    assert len(run_steps) == 1, (
        "expected exactly one shell step in the review-gate job; the contract "
        f"harness executes it verbatim, found {len(run_steps)}"
    )
    return run_steps[0]


# ==============================================================================
# Offline `gh` stub: lets the workflow's real shell run without network access.
# ==============================================================================

GH_STUB = r'''#!/usr/bin/env python3
"""Offline stand-in for `gh`, driven by a JSON fixture.

Serves only the three calls merge-queue-review-gate.yml makes, applies the
workflow's real `--jq` filter with jq, and appends every call to a log so a
test can assert which statuses were posted -- and, more importantly, which
were not.
"""
import json
import os
import subprocess
import sys

fixture = json.load(open(os.environ["GH_STUB_FIXTURE"], encoding="utf-8"))
log_path = os.environ["GH_STUB_CALLS"]
argv = sys.argv[1:]


def record(entry):
    with open(log_path, "a", encoding="utf-8") as handle:
        handle.write(json.dumps(entry) + "\n")


def jq(filter_expr, payload):
    """Apply the caller's real --jq filter, so a broken filter is visible."""
    proc = subprocess.run(
        ["jq", "-r", filter_expr],
        input=json.dumps(payload),
        capture_output=True,
        text=True,
    )
    if proc.returncode != 0:
        sys.stderr.write("gh stub: jq failed: " + proc.stderr)
        sys.exit(4)
    return proc.stdout.strip()


def flag(name):
    return argv[argv.index(name) + 1] if name in argv else None


def in_order(name, default):
    """The next answer scripted for this read; the last one repeats."""
    with open(log_path, encoding="utf-8") as handle:
        earlier = sum(json.loads(line) == {"call": "read", "name": name} for line in handle)
    record({"call": "read", "name": name})
    answers = fixture["sequences"].get(name, [default])
    return answers[min(earlier, len(answers) - 1)]


if argv[:1] == ["api"] and "/branches/" in argv[1]:
    print(json.dumps(in_order("branch", fixture["base_branch"])))
    sys.exit(0)

if argv[:1] == ["api"] and "/git/commits/" in argv[1]:
    sha = argv[1].rsplit("/", 1)[-1]
    parents = fixture["commit_parents"][sha]
    print(json.dumps({"sha": sha, "parents": [{"sha": parent} for parent in parents]}))
    sys.exit(0)

if argv[:1] == ["api"] and argv[1].split("?")[0].endswith("/pulls"):
    sha = argv[1].split("/commits/", 1)[1].split("/", 1)[0]
    print(json.dumps([in_order("pulls:" + sha, fixture["associated_prs"].get(sha, []))]))
    sys.exit(0)

if argv[:1] == ["api"] and "/pulls/" in argv[1]:
    number = argv[1].rsplit("/", 1)[-1]
    record({"call": "pr_view", "pr": number})
    head = in_order("pr:" + number, fixture["pr_heads"].get(number))
    if head is None:
        sys.stderr.write("gh stub: no such PR: %s\n" % number)
        sys.exit(1)
    print(json.dumps({
        "number": int(number),
        "base": {"repo": {"full_name": "alfloop-dev/odayplus"}, "ref": "dev"},
        "head": {"repo": {"full_name": fixture["source_repo"]}, "ref": fixture["source_branch"], "sha": head},
    }))
    sys.exit(0)

if argv[:1] == ["api"] and flag("-X") == "POST":
    record({
        "call": "post_status",
        "endpoint": argv[argv.index("-X") + 2],
        "fields": dict(
            argv[index + 1].split("=", 1)
            for index, item in enumerate(argv)
            if item == "-F"
        ),
    })
    print("{}")
    sys.exit(0)

if argv[:1] == ["api"]:
    endpoint = argv[1]
    record({"call": "get", "endpoint": endpoint})
    sha = endpoint.split("/commits/", 1)[1].split("/status", 1)[0]
    print(jq(flag("--jq"), {"statuses": fixture["statuses"].get(sha, [])}))
    sys.exit(0)

sys.stderr.write("gh stub: unhandled invocation: %r\n" % (argv,))
sys.exit(3)
'''

# The policy script reaches Python on stdin. Running it verbatim with only its
# clock replaced keeps the waits observable without spending them.
PYTHON_STUB = r'''#!/usr/bin/env bash
if [ "$*" != "-I -" ]; then exec @PYTHON@ "$@"; fi
{ cat <<'CLOCK'
import json as _json, sys as _sys, time as _time
_real_sleep = _time.sleep
def _sleep(seconds):
    # subprocess polls with short sleeps of its own; only the script's waits count.
    if _sys._getframe(1).f_globals.get("__name__") != "__main__":
        return _real_sleep(seconds)
    with open(@CALLS@, "a", encoding="utf-8") as handle:
        handle.write(_json.dumps({"call": "sleep", "seconds": seconds}) + "\n")
_time.sleep = _sleep
CLOCK
cat; } | @PYTHON@ -I -
'''


def _run_review_gate(
    tmp_path: Path,
    *,
    head_ref: str,
    pr_heads: dict[str, str],
    statuses: dict[str, list[dict[str, str]]],
    group_head: str = GROUP_SHA,
    source_repo: str = "alfloop-dev/odayplus",
    source_branch: str = "task/example",
    earlier_branch: str | None = None,
    earlier_repo: str = "alfloop-dev/odayplus",
    event_name: str = "merge_group",
    omit_earlier_pr: bool = False,
    earlier_single_parent: bool = False,
    adjust: Callable[[dict[str, Any]], None] | None = None,
) -> tuple[subprocess.CompletedProcess[str], list[dict[str, Any]]]:
    """Execute the review gate's real shell with a stubbed `gh`.

    ``adjust`` edits the stub's fixture last; its ``sequences`` entry scripts
    successive answers to one read. Returns the finished process and the ordered
    list of `gh` calls and waits it made.
    """
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    stub = bin_dir / "gh"
    stub.write_text(GH_STUB, encoding="utf-8")
    stub.chmod(0o755)

    repo = "alfloop-dev/odayplus"
    queue_base = "f" * 40
    protected_tip = "a" * 40 if earlier_branch else queue_base
    earlier_head = "9" * 40
    last_head = pr_heads.get("1284", PR_HEAD_SHA)
    merged = event_name == "push"
    fixture = {"pr_heads": pr_heads, "statuses": statuses, "source_repo": source_repo, "source_branch": source_branch,
               "base_branch": {"name": "dev", "protected": True, "commit": {"sha": protected_tip}},
               "commit_parents": {group_head: [queue_base, last_head]}, "associated_prs": {}, "sequences": {}}
    for num, repo_name, branch, candidate, commit in [
        (1284, source_repo, source_branch, last_head, group_head),
        (1283, earlier_repo, earlier_branch, earlier_head, queue_base),
    ]:
        if branch is None or (num == 1283 and omit_earlier_pr):
            continue
        fixture["associated_prs"][commit if merged else candidate] = [{
            "number": num, "state": "closed" if merged else "open",
            "merged_at": "2026-12-03T17:39:04Z" if merged else None,
            "merge_commit_sha": commit,
            "base": {"repo": {"full_name": repo}, "ref": "dev"},
            "head": {"repo": {"full_name": repo_name}, "ref": branch, "sha": candidate},
        }]
    if earlier_branch:
        parents = [protected_tip]
        if not earlier_single_parent:
            parents.append(earlier_head)
        fixture["commit_parents"][queue_base] = parents
    if adjust:
        adjust(fixture)
    fixture_path = tmp_path / "fixture.json"
    fixture_path.write_text(json.dumps(fixture), encoding="utf-8")
    calls_path = tmp_path / "calls.jsonl"
    calls_path.write_text("", encoding="utf-8")
    python_stub = bin_dir / "python3"
    python_stub.write_text(
        PYTHON_STUB.replace("@PYTHON@", shlex.quote(shutil.which("python3") or "python3"))
        .replace("@CALLS@", repr(str(calls_path))),
        encoding="utf-8",
    )
    python_stub.chmod(0o755)

    env = dict(os.environ)
    env["PATH"] = f"{bin_dir}{os.pathsep}{env['PATH']}"
    env.update(
        {
            "GH_STUB_FIXTURE": str(fixture_path),
            "GH_STUB_CALLS": str(calls_path),
            # Supplied to the step by the workflow / the Actions runner.
            "GH_TOKEN": "stub-token",
            "GITHUB_REPOSITORY": "alfloop-dev/odayplus",
            "HEAD_SHA": group_head,
        }
    )
    event = tmp_path / "event.json"
    if merged:
        payload = {"ref": "refs/heads/dev", "before": protected_tip, "after": group_head,
                   "repository": {"full_name": repo}}
    else:
        payload = {"merge_group": {"head_ref": head_ref, "base_ref": "refs/heads/dev",
                                   "base_sha": queue_base, "head_sha": group_head}}
    event.write_text(json.dumps(payload), encoding="utf-8")
    outputs = tmp_path / "outputs"
    outputs.touch()
    env.update(GITHUB_EVENT_NAME=event_name, GITHUB_EVENT_PATH=str(event), GITHUB_OUTPUT=str(outputs),
               GITHUB_REF_PROTECTED="true", GITHUB_SHA=group_head)
    selection = _load_yaml(FROZEN_REVIEW_POLICY_PATH)["jobs"]["select"]["steps"][0]["run"]
    selected = subprocess.run(["bash", "-c", selection], env=env, cwd=tmp_path, capture_output=True, text=True)
    print(selected.stdout, selected.stderr)  # Shown by pytest when a case fails.
    values = dict(line.split("=", 1) for line in outputs.read_text().splitlines()) if selected.returncode == 0 else {}
    env.update(PR_NUMBER=values.get("pr_number", ""), PR_HEAD=values.get("pr_head", ""))

    proc = selected if merged else subprocess.run(
        ["bash", "-c", _review_gate_step()["run"]],
        env=env,
        cwd=tmp_path,
        capture_output=True,
        text=True,
    )
    calls = [
        json.loads(line)
        for line in calls_path.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    return proc, calls


def _posted(calls: list[dict[str, Any]], state: str) -> list[dict[str, Any]]:
    return [
        call
        for call in calls
        if call["call"] == "post_status" and call["fields"].get("state") == state
    ]


def test_review_gate_harness_prerequisites() -> None:
    """`jq` must exist for the scenario 3/4 harness to run the real filters.

    Asserted rather than skipped on purpose: a fail-closed test that silently
    skips is indistinguishable from one that passed.
    """
    assert shutil.which("jq"), (
        "jq is required to execute the merge queue review gate contract tests"
    )
    assert shutil.which("bash"), "bash is required to execute the review gate shell"


# ==============================================================================
# Scenario 1: Multiple qualified PRs form batch (up to max_entries_to_merge)
# ==============================================================================


def test_scenario_1_batch_formation_parameters_and_ruleset_payload() -> None:
    """Scenario 1: Policy enforces min_entries_to_merge=2 and max_entries_to_merge=5.

    Verifies the checked-in configuration and the ruleset payload the apply
    script would send. Live batch formation is a WP-35C acceptance item.
    """
    policy = _load_policy()
    dev_queue = merge_queue_config(policy, "dev")
    assert dev_queue is not None, "merge_queue config missing for dev branch"

    assert dev_queue["min_entries_to_merge"] == 2, "Option B engineering default requires min=2"
    assert dev_queue["max_entries_to_merge"] == 5, "Max entries to merge must be 5"
    assert dev_queue["max_entries_to_build"] == 5, "Max speculative entries to build must be 5"
    assert dev_queue["min_entries_to_merge"] <= dev_queue["max_entries_to_merge"]

    ruleset = build_ruleset_payload(dev_queue, "dev")
    assert ruleset["name"] == "dev-merge-queue"
    assert ruleset["target"] == "branch"
    assert ruleset["enforcement"] == "active"
    assert ruleset["conditions"]["ref_name"]["include"] == ["refs/heads/dev"]

    rules = ruleset["rules"]
    assert len(rules) == 1
    rule_params = rules[0]["parameters"]
    assert rule_params["min_entries_to_merge"] == 2
    assert rule_params["max_entries_to_merge"] == 5
    assert rule_params["max_entries_to_build"] == 5
    assert rule_params["merge_method"] == "MERGE"


# ==============================================================================
# Scenario 2: Solo-PR bounded wait timeout
# ==============================================================================


def test_scenario_2_solo_pr_bounded_wait_timeout() -> None:
    """Scenario 2: the accumulation wait is configured and bounded.

    This asserts the configured ceiling only. GitHub's timer start point and
    any resulting solo-PR hold duration are not observable offline and are
    reserved for WP-35C live verification.
    """
    policy = _load_policy()
    dev_queue = merge_queue_config(policy, "dev")
    assert dev_queue is not None

    wait_minutes = dev_queue.get("min_entries_to_merge_wait_minutes")
    assert wait_minutes == 10, "Option B engineering default requires wait_minutes=10"
    assert 0 < wait_minutes <= 360, "Wait minutes must be bounded and positive"

    timeout_minutes = dev_queue.get("check_response_timeout_minutes")
    assert timeout_minutes == 180
    assert wait_minutes < timeout_minutes, "Wait ceiling must be well within check timeout"
    product_db_timeout = _load_yaml(CI_WORKFLOW_PATH)["jobs"]["product-db"]["timeout-minutes"]
    assert timeout_minutes > product_db_timeout, "Allow the database job to finish and report"

    ruleset_params = build_ruleset_payload(dev_queue, "dev")["rules"][0]["parameters"]
    assert ruleset_params["min_entries_to_merge_wait_minutes"] == 10
    assert ruleset_params["check_response_timeout_minutes"] == timeout_minutes

    runbook_text = RUNBOOK_PATH.read_text(encoding="utf-8")
    assert "min_entries_to_merge_wait_minutes" in runbook_text
    assert "Bounded wait ceiling" in runbook_text


# ==============================================================================
# Scenario 3: Unapproved / failing PR exclusion (fail-closed)
# ==============================================================================


def test_scenario_3_required_contexts_are_configured_for_pre_admission() -> None:
    """Pre-admission: all 4 required contexts and admin enforcement stay on dev."""
    policy = _load_policy()
    required_checks = policy.get("required_status_checks", [])
    for context in REQUIRED_CONTEXTS:
        assert context in required_checks, f"required context {context} was dropped"
    assert policy.get("enforce_admins") is True

    dev_payload = build_payload(branch_policy(policy, "dev"))
    assert dev_payload["required_status_checks"]["contexts"] == list(REQUIRED_CONTEXTS)
    assert dev_payload["enforce_admins"] is True


def test_scenario_3_approved_pr_is_stamped_on_the_group_sha(tmp_path: Path) -> None:
    """Positive control: a PR whose own head carries a green gate is stamped.

    Without this, the rejection tests below could pass on a script that always
    fails, which would be a queue that blocks every merge.
    """
    proc, calls = _run_review_gate(
        tmp_path,
        head_ref=QUEUE_REF,
        pr_heads={"1284": PR_HEAD_SHA},
        statuses={PR_HEAD_SHA: [{"context": "task-review-gate", "state": "success"}]},
    )

    assert proc.returncode == 0, f"stdout={proc.stdout!r} stderr={proc.stderr!r}"
    successes = _posted(calls, "success")
    assert len(successes) == 1, f"expected exactly one success stamp, got {calls}"
    assert successes[0]["endpoint"].endswith(f"/statuses/{GROUP_SHA}"), (
        "the gate must be stamped onto the merge group SHA, not any other commit"
    )
    assert successes[0]["fields"]["context"] == "task-review-gate"
    assert _posted(calls, "failure") == []


@pytest.mark.parametrize(
    "case, head_statuses",
    [
        ("no status at all", []),
        ("gate failed", [{"context": "task-review-gate", "state": "failure"}]),
        ("gate still pending", [{"context": "task-review-gate", "state": "pending"}]),
        ("gate errored", [{"context": "task-review-gate", "state": "error"}]),
        ("only other contexts green", [{"context": "product", "state": "success"}]),
    ],
)
def test_scenario_3_unapproved_or_failing_pr_is_refused(
    tmp_path: Path, case: str, head_statuses: list[dict[str, str]]
) -> None:
    """Scenario 3: anything other than a green gate on the PR's own head fails closed.

    Executing the real shell is what gives this teeth: the run must both exit
    non-zero *and* never post a success status. A `fail()` that stamped failure
    and then fell through to the success stamp would pass a text assertion and
    fail here.
    """
    proc, calls = _run_review_gate(
        tmp_path,
        head_ref=QUEUE_REF,
        pr_heads={"1284": PR_HEAD_SHA},
        statuses={PR_HEAD_SHA: head_statuses},
    )

    assert proc.returncode == 1, f"{case}: expected refusal, stdout={proc.stdout!r}"
    assert _posted(calls, "success") == [], (
        f"{case}: an unapproved candidate must never receive a success stamp"
    )
    failures = _posted(calls, "failure")
    assert len(failures) == 1, f"{case}: expected exactly one failure stamp, got {calls}"
    assert failures[0]["endpoint"].endswith(f"/statuses/{GROUP_SHA}")
    assert failures[0]["fields"]["context"] == "task-review-gate"


def test_scenario_3_unrecognised_queue_ref_is_refused(tmp_path: Path) -> None:
    """A ref the gate cannot attribute to a PR is refused before any lookup."""
    proc, calls = _run_review_gate(
        tmp_path,
        head_ref="refs/heads/dev",
        pr_heads={"1284": PR_HEAD_SHA},
        statuses={PR_HEAD_SHA: [{"context": "task-review-gate", "state": "success"}]},
    )

    assert proc.returncode == 1
    assert _posted(calls, "success") == []
    assert len(_posted(calls, "failure")) == 1
    assert [call for call in calls if call["call"] == "pr_view"] == [], (
        "an unparsable ref must not be resolved to some other PR's approval"
    )


@pytest.mark.parametrize(
    "source_repo, source_branch, expected",
    [
        ("alfloop-dev/odayplus", "task/ODP-WORKER-SANDBOX-MOUNT-SCALE-261123", ".orchestrator/test_supervisor.py"),
        ("alfloop-dev/odayplus", "task/ODP-INT001-CDC-WAIVER-261201", ".orchestrator/test_supervisor.py"),
        ("alfloop-dev/odayplus", "task/ODP-CANONICAL-INTAKE-STORAGE-RETRY-TEST-261123", ".orchestrator/test_supervisor.py"),
        ("fork/odayplus", "task/ODP-CANONICAL-INTAKE-STORAGE-RETRY-TEST-261123", ""),
        ("alfloop-dev/odayplus", "task/ODP-STAGING-PASSWORD-JOURNEY-261121", ".orchestrator/test_supervisor.py"),
        ("alfloop-dev/odayplus", "task/ODP-SUPERVISOR-FINALIZE-APPROVED-HEAD-261201", ".orchestrator/test_supervisor.py"),
        ("alfloop-dev/odayplus", "task/ODP-CORE-OPS-PROD-IMPLEMENTATION-261121", ".orchestrator/test_supervisor.py"),
        ("alfloop-dev/odayplus", "task/ODP-LISTINGS-BULK-SUBMISSION-WRITER-261201", ".orchestrator/test_supervisor.py"),
        ("alfloop-dev/odayplus", "task/ODP-OPERATOR-ERROR-DIAGNOSTICS-261123", ".orchestrator/test_supervisor.py"),
        ("fork/odayplus", "task/ODP-OPERATOR-ERROR-DIAGNOSTICS-261123", ""),
        ("alfloop-dev/odayplus", "task/ODP-FORECAST-SOURCE-COMPLETENESS-261024", ".orchestrator/test_supervisor.py"),
        ("alfloop-dev/odayplus", "task/ODP-SHARED001-DURABLE-ATOMIC-261201", ".orchestrator/test_supervisor.py"),
        ("fork/odayplus", "task/ODP-SHARED001-DURABLE-ATOMIC-261201", ""),
        ("alfloop-dev/odayplus", "task/ODP-CI-FROZEN-FORECAST-REVIEW-261123", ".orchestrator/test_supervisor.py"),
        ("alfloop-dev/odayplus", "task/ODP-STAGING-RETAINED-CLEANUP-EXPIRED-261123", ".orchestrator/test_supervisor.py"),
        ("alfloop-dev/odayplus", "task/ODP-STAGING-RECOVERY-NOCLOBBER-261123", ".orchestrator/test_supervisor.py"),
        ("alfloop-dev/odayplus", "task/ODP-OSS-POLICY-D01-AMENDMENT-261123", ".orchestrator/test_supervisor.py"),
        ("alfloop-dev/odayplus", "task/ODP-NPM-CROSS-SPAWN-AUDIT-261201", ".orchestrator/test_supervisor.py"),
        ("alfloop-dev/odayplus", "task/ODP-MLFLOW-SECURITY-AUDIT-261201", ".orchestrator/test_supervisor.py"),
        ("alfloop-dev/odayplus", "task/ODP-NATIVE-CAPTURE-POSTGRES-CI-RETRY-261203", ".orchestrator/test_supervisor.py"),
        ("alfloop-dev/odayplus", "task/ODP-PRICEOPS-CAPTURED-PLAN-COMMAND-261203", ".orchestrator/test_supervisor.py"),
        ("fork/odayplus", "task/ODP-PRICEOPS-CAPTURED-PLAN-COMMAND-261203", ""),
        ("alfloop-dev/odayplus", "task/ODP-SITESCORE-INPUT-VALIDATION-261203", ".orchestrator/test_supervisor.py"),
        ("alfloop-dev/odayplus", "task/ODP-STRUCTURAL-REMEDIATION-CLOSEOUT-001", ".orchestrator/test_supervisor.py"),
        ("fork/odayplus", "task/ODP-STAGING-PASSWORD-JOURNEY-261121", ""),
    ],
)
def test_merge_group_resolves_release_freeze_from_pr_source(tmp_path: Path, source_repo: str, source_branch: str, expected: str) -> None:
    process, _ = _run_review_gate(
        tmp_path,
        head_ref=QUEUE_REF,
        pr_heads={"1284": PR_HEAD_SHA},
        statuses={PR_HEAD_SHA: [{"context": "task-review-gate", "state": "success"}]},
        source_repo=source_repo,
        source_branch=source_branch,
    )
    assert process.returncode == 0, process.stderr
    assert f"path={expected}" in (tmp_path / "outputs").read_text().splitlines()


# ==============================================================================
# Scenario 4: Head change re-validation
# ==============================================================================


@pytest.mark.parametrize("event_name", ["merge_group", "push"])
@pytest.mark.parametrize(("source_repo", "expected"), [
    ("alfloop-dev/odayplus", ".orchestrator/test_supervisor.py"),
    ("fork/odayplus", ""),
])
def test_batched_earlier_pr_controls_frozen_checkout(
    tmp_path: Path, event_name: str, source_repo: str, expected: str,
) -> None:
    process, _ = _run_review_gate(
        tmp_path, head_ref=QUEUE_REF, pr_heads={"1284": PR_HEAD_SHA},
        statuses={PR_HEAD_SHA: [{"context": "task-review-gate", "state": "success"}]},
        earlier_branch="task/ODP-SITESCORE-ATTEMPT-RETRY-CONVERGENCE-261203",
        earlier_repo=source_repo, event_name=event_name,
    )
    assert process.returncode == 0, process.stderr
    outputs = (tmp_path / "outputs").read_text().splitlines()
    assert f"path={expected}" in outputs
    if event_name == "merge_group":
        assert "pr_number=1284" in outputs and f"pr_head={PR_HEAD_SHA}" in outputs


@pytest.mark.parametrize("event_name", ["merge_group", "push"])
def test_batched_unverifiable_earlier_pr_refuses_checkout(tmp_path: Path, event_name: str) -> None:
    process, calls = _run_review_gate(
        tmp_path, head_ref=QUEUE_REF, pr_heads={"1284": PR_HEAD_SHA},
        statuses={PR_HEAD_SHA: [{"context": "task-review-gate", "state": "success"}]},
        earlier_branch="task/ODP-POSTGRES-INITIALIZATION-POOL-CLEANUP-261203",
        omit_earlier_pr=True, event_name=event_name,
    )
    assert process.returncode == 1
    assert (tmp_path / "outputs").read_text() == ""
    assert _posted(calls, "success") == []


def test_protected_dev_push_refuses_unattributed_single_parent(tmp_path: Path) -> None:
    process, _ = _run_review_gate(
        tmp_path, head_ref=QUEUE_REF, pr_heads={"1284": PR_HEAD_SHA}, statuses={},
        earlier_branch="task/ODP-POSTGRES-INITIALIZATION-POOL-CLEANUP-261203",
        omit_earlier_pr=True, earlier_single_parent=True, event_name="push",
    )
    assert process.returncode == 1
    assert (tmp_path / "outputs").read_text() == ""


# ----------------------------------------------------------------------------
# A group ahead merges while this group's range is being read
#
# Seen on 2026-12-26 in run 51874284381: PR #2158 merged at 01:02:09 while the
# walk for PR #2155 was under way, and the lookup matched no PR at 01:02:10.
# ----------------------------------------------------------------------------

EARLIER_HEAD = "9" * 40
EARLIER_MERGE = "f" * 40  # Also the queued group's base commit.
OLD_TIP = "a" * 40
EARLIER_READ = f"pulls:{EARLIER_HEAD}"
FROZEN_EARLIER_BRANCH = "task/ODP-SITESCORE-ATTEMPT-RETRY-CONVERGENCE-261203"
BINDING_REFUSAL = "Cannot bind every commit to a unique PR for frozen checkout"


def _earlier_pr(**changes: Any) -> dict[str, Any]:
    """PR #1283 as listed once its merge is fully recorded, plus ``changes``."""
    return {
        "number": 1283, "state": "closed", "merged_at": "2026-12-26T01:02:09Z",
        "merge_commit_sha": EARLIER_MERGE,
        "base": {"repo": {"full_name": "alfloop-dev/odayplus"}, "ref": "dev"},
        "head": {"repo": {"full_name": "alfloop-dev/odayplus"}, "ref": FROZEN_EARLIER_BRANCH, "sha": EARLIER_HEAD},
    } | changes


def _tip(sha: str, *, protected: bool = True) -> dict[str, Any]:
    return {"name": "dev", "protected": protected, "commit": {"sha": sha}}


# Every shape in which a just-merged PR can match nothing.
UNBOUND = {
    "closed-not-yet-merged": [_earlier_pr(merged_at=None, merge_commit_sha="7" * 40)],
    "merged-with-old-test-merge": [_earlier_pr(merge_commit_sha="7" * 40)],
    "not-listed": [],
}


def _run_race(
    tmp_path: Path, event_name: str = "merge_group", *,
    parents: dict[str, list[str]] | None = None, **sequences: list[Any],
) -> tuple[subprocess.CompletedProcess[str], list[dict[str, Any]], list[int], list[str]]:
    def adjust(fixture: dict[str, Any]) -> None:
        fixture["sequences"] = sequences
        fixture["commit_parents"].update(parents or {})

    process, calls = _run_review_gate(
        tmp_path, head_ref=QUEUE_REF, pr_heads={"1284": PR_HEAD_SHA},
        statuses={PR_HEAD_SHA: [{"context": "task-review-gate", "state": "success"}]},
        earlier_branch=FROZEN_EARLIER_BRANCH, event_name=event_name, adjust=adjust,
    )
    waits = [call["seconds"] for call in calls if call["call"] == "sleep"]
    reads = [call["name"] for call in calls if call["call"] == "read"]
    return process, calls, waits, reads


@pytest.mark.parametrize("unbound", UNBOUND.values(), ids=UNBOUND)
@pytest.mark.parametrize("tip_moves", [True, False], ids=["tip-moved", "tip-unchanged"])
def test_upstream_merge_during_the_walk_is_read_again(
    tmp_path: Path, unbound: list[dict[str, Any]], tip_moves: bool,
) -> None:
    process, calls, waits, reads = _run_race(tmp_path, **{
        "branch": [_tip(OLD_TIP), _tip(EARLIER_MERGE if tip_moves else OLD_TIP)],
        EARLIER_READ: [unbound, [_earlier_pr()]],
    })

    assert process.returncode == 0, process.stdout + process.stderr
    assert waits == [5]
    outputs = (tmp_path / "outputs").read_text().splitlines()
    # The range is recomputed: once the earlier PR is in dev it is out of scope.
    frozen_path = "" if tip_moves else ".orchestrator/test_supervisor.py"
    assert outputs == [f"path={frozen_path}", "pr_number=1284", f"pr_head={PR_HEAD_SHA}"]
    assert reads.count(EARLIER_READ) == (1 if tip_moves else 2)
    # Nothing carries over from the first pass, the group's own PR included.
    assert [reads.count(name) for name in ("pr:1284", "branch", f"pulls:{PR_HEAD_SHA}")] == [2, 2, 2]
    assert len(_posted(calls, "success")) == 1


@pytest.mark.parametrize("unbound", UNBOUND.values(), ids=UNBOUND)
def test_pr_that_never_binds_is_refused_after_bounded_reads(
    tmp_path: Path, unbound: list[dict[str, Any]],
) -> None:
    process, calls, waits, reads = _run_race(tmp_path, **{EARLIER_READ: [unbound]})

    assert process.returncode == 1
    assert (tmp_path / "outputs").read_text() == ""
    assert _posted(calls, "success") == []
    assert waits == [5, 10, 15]
    assert reads.count("branch") == reads.count(EARLIER_READ) == 4
    # Leaves most of the job's own timeout for the reads themselves.
    job = _load_yaml(FROZEN_REVIEW_POLICY_PATH)["jobs"]["select"]
    assert job["timeout-minutes"] == 3
    assert sum(waits) <= 30


# What must be refused on sight, whether on the first read or on a later one.
REFUSED_ON_SIGHT: dict[str, dict[str, Any]] = {
    "two-prs": {EARLIER_READ: [_earlier_pr(state="open"), _earlier_pr(number=1282, state="open")]},
    "other-head": {EARLIER_READ: [_earlier_pr(head=_earlier_pr()["head"] | {"sha": OLD_HEAD_SHA})]},
    "other-base": {EARLIER_READ: [_earlier_pr(base=_earlier_pr()["base"] | {"ref": "main"})]},
    "unprotected-tip": {"branch": _tip(OLD_TIP, protected=False)},
    "group-pr-head-moved": {"pr:1284": NEW_HEAD_SHA},
}


@pytest.mark.parametrize("after_a_reread", [False, True], ids=["first-read", "second-read"])
@pytest.mark.parametrize("bad", REFUSED_ON_SIGHT.values(), ids=REFUSED_ON_SIGHT)
def test_identity_mismatch_is_refused_without_reading_again(
    tmp_path: Path, bad: dict[str, Any], after_a_reread: bool,
) -> None:
    good = {"branch": _tip(OLD_TIP), "pr:1284": PR_HEAD_SHA, EARLIER_READ: UNBOUND["closed-not-yet-merged"]}
    # On the second pass everything else is in order, so only `bad` can refuse.
    settled = good | {EARLIER_READ: [_earlier_pr()]}
    sequences = {name: [good[name]] * after_a_reread + [(settled | bad)[name]] for name in good}

    process, calls, waits, reads = _run_race(tmp_path, **sequences)

    assert process.returncode == 1
    assert (tmp_path / "outputs").read_text() == ""
    assert _posted(calls, "success") == []
    assert waits == [5] * after_a_reread
    assert reads.count("pr:1284") == 1 + after_a_reread


@pytest.mark.parametrize("parents", [
    {GROUP_SHA: ["8" * 40, PR_HEAD_SHA]},
    {EARLIER_MERGE: [OLD_TIP]},
], ids=["other-queue-base", "single-parent"])
def test_unexpected_topology_is_refused_without_reading_again(
    tmp_path: Path, parents: dict[str, list[str]],
) -> None:
    process, _, waits, _ = _run_race(tmp_path, parents=parents)
    assert process.returncode == 1
    assert (tmp_path / "outputs").read_text() == ""
    assert waits == []


def test_push_still_refuses_an_unbound_pr_on_the_first_read(tmp_path: Path) -> None:
    process, _, waits, _ = _run_race(
        tmp_path, "push", **{f"pulls:{EARLIER_MERGE}": [UNBOUND["not-listed"], [_earlier_pr()]]},
    )
    assert process.returncode == 1
    assert BINDING_REFUSAL in process.stderr
    assert (tmp_path / "outputs").read_text() == ""
    assert waits == []


def test_scenario_4_changed_head_cannot_reuse_the_previous_approval(
    tmp_path: Path,
) -> None:
    """Scenario 4: approval on a superseded head is not honoured.

    The PR was approved at OLD_HEAD_SHA and then pushed to NEW_HEAD_SHA, which
    carries no gate. The gate must read the PR's *current* head and refuse.
    """
    proc, calls = _run_review_gate(
        tmp_path,
        head_ref=QUEUE_REF,
        pr_heads={"1284": NEW_HEAD_SHA},
        statuses={OLD_HEAD_SHA: [{"context": "task-review-gate", "state": "success"}]},
    )

    assert proc.returncode == 1, f"stdout={proc.stdout!r} stderr={proc.stderr!r}"
    assert _posted(calls, "success") == [], "stale approval was reused on a new head"

    read_endpoints = [call["endpoint"] for call in calls if call["call"] == "get"]
    assert any(NEW_HEAD_SHA in endpoint for endpoint in read_endpoints), (
        "the gate must query the status of the PR's current head"
    )
    assert not any(OLD_HEAD_SHA in endpoint for endpoint in read_endpoints), (
        "the gate must not consult the superseded head"
    )


def test_scenario_4_renewed_approval_on_the_new_head_is_accepted(
    tmp_path: Path,
) -> None:
    """Control for the test above: re-approving the new head clears the gate.

    This isolates the refusal to the head change itself rather than to the
    fixture simply being unapprovable.
    """
    proc, calls = _run_review_gate(
        tmp_path,
        head_ref=QUEUE_REF,
        pr_heads={"1284": NEW_HEAD_SHA},
        statuses={
            OLD_HEAD_SHA: [{"context": "task-review-gate", "state": "success"}],
            NEW_HEAD_SHA: [{"context": "task-review-gate", "state": "success"}],
        },
    )

    assert proc.returncode == 0, f"stdout={proc.stdout!r} stderr={proc.stderr!r}"
    assert len(_posted(calls, "success")) == 1


def test_scenario_4_ci_reruns_on_pull_request_head_updates() -> None:
    """A new head must re-trigger CI, so `synchronize` has to stay covered.

    An omitted `types:` means GitHub's default (opened, synchronize, reopened).
    Narrowing it to `[opened]` would leave pushed-to PRs with stale CI.
    """
    triggers = _triggers(_load_yaml(CI_WORKFLOW_PATH))
    assert "pull_request" in triggers
    assert "merge_group" in triggers

    pull_request = triggers["pull_request"] or {}
    types = pull_request.get("types")
    assert types is None or "synchronize" in types, (
        f"pull_request types {types!r} would not re-run CI when a PR head changes"
    )


# ==============================================================================
# Scenario 5: Failure isolation under ALLGREEN
# ==============================================================================


def test_scenario_5_failure_isolation_under_allgreen() -> None:
    """Scenario 5: grouping_strategy is strictly ALLGREEN in policy and payload."""
    policy = _load_policy()
    dev_queue = merge_queue_config(policy, "dev")
    assert dev_queue is not None
    assert dev_queue["grouping_strategy"] == "ALLGREEN"

    rule_params = build_ruleset_payload(dev_queue, "dev")["rules"][0]["parameters"]
    assert rule_params["grouping_strategy"] == "ALLGREEN"


# ==============================================================================
# Scenario 6: Actual required checks on the merge group SHA
# ==============================================================================


def test_scenario_6_required_jobs_report_under_their_required_check_names() -> None:
    """The check name GitHub reports is the job's `name:`, or the job id if unset.

    Adding a `name:` to one of these jobs renames the check, which silently
    stops satisfying the required context and holds every group until timeout.
    """
    jobs = _load_yaml(CI_WORKFLOW_PATH)["jobs"]
    for context in ACTIONS_CONTEXTS:
        assert context in jobs, f"required context {context} has no job in ci.yml"
        assert jobs[context].get("name") in (None, context), (
            f"job {context} declares name={jobs[context].get('name')!r}, so it would "
            f"report a check name that is not the required context {context!r}"
        )


def test_scenario_6_required_jobs_are_eligible_on_merge_group() -> None:
    """No required job or step may be gated on the event type.

    A condition such as `github.event_name == 'pull_request'` leaves the job
    skipped on `merge_group`, and the required context never reports on the
    group SHA.
    """
    workflow = _load_yaml(CI_WORKFLOW_PATH)
    triggers = _triggers(workflow)
    assert triggers["merge_group"].get("types") == ["checks_requested"]

    jobs = workflow["jobs"]
    for context in ACTIONS_CONTEXTS:
        job = jobs[context]
        condition = job.get("if")
        if condition is not None:
            assert "github.event" not in condition, (
                f"job {context} is gated on the event: {condition!r}"
            )
        for step in job.get("steps", []):
            step_condition = step.get("if")
            if step_condition is not None:
                assert "github.event" not in str(step_condition), (
                    f"step {step.get('name')!r} in {context} is gated on the event: "
                    f"{step_condition!r}"
                )


def test_scenario_6_tooling_skip_stays_bounded_to_tooling_only_changes() -> None:
    """Pin the pre-existing tooling-scope skip (ci.yml:145/:337) to its exact shape.

    `product` lanes and `product-e2e-gate` are skipped when every changed path is
    development tooling. That skip predates this task, and this test does not
    endorse or widen it -- it pins its blast radius so that any later change to
    the condition or to the manifest behind it has to be made deliberately here
    rather than silently altering which required checks actually execute.
    """
    jobs = _load_yaml(CI_WORKFLOW_PATH)["jobs"]

    product_lanes = (
        "product-lint-unit",
        "product-db",
        "product-api-contract",
        "product-security",
        "product-node",
    )
    e2e_lanes = ("product-e2e-acceptance", "product-e2e-supplemental")
    for context in (*product_lanes, *e2e_lanes):
        assert jobs[context].get("if") == LANE_IF, (
            f"job {context} carries an unexpected condition: {jobs[context].get('if')!r}"
        )
        assert jobs[context].get("needs") == ["freeze-policy", "change-scope"]

    # `product-e2e-gate` aggregates the E2E lanes. It keeps the same tooling-only
    # skip and otherwise always runs, because a check skipped behind a failed
    # lane would count as passing in the queue.
    assert jobs["product-e2e-gate"].get("if") == TOOLING_SKIP_IF.replace("${{ ", "${{ always() && ")
    assert jobs["product-e2e-gate"].get("needs") == ["freeze-policy", "change-scope", *e2e_lanes]

    # `product` aggregates the five parallel product lanes and always runs
    # fail-closed to verify their results.
    assert jobs["product"].get("if") == "always()", (
        f"job product carries an unexpected condition: {jobs['product'].get('if')!r}"
    )
    assert jobs["product"].get("needs") == ["freeze-policy", "change-scope", *product_lanes]

    # `orchestrator` reports the delivery-tooling shards and, like `product`,
    # always runs fail-closed; the shards stop only for a proven dev push, and
    # the step that proves it cannot start on a merge group or a pull request.
    assert jobs["orchestrator"].get("if") == "always()", "orchestrator must never be skipped"
    assert jobs["orchestrator-shard"].get("if") == SHARD_IF, "orchestrator shards must never be skipped"
    assert jobs["change-scope"]["outputs"]["reuse_run"] == (
        "${{ steps.reuse.outcome == 'success' && steps.reuse.outputs.reuse_run || '' }}")
    (reuse,) = [step for step in jobs["change-scope"]["steps"] if step.get("id") == "reuse"]
    assert reuse["if"].startswith("github.event_name == 'push' && github.ref == 'refs/heads/dev' && ")
    assert "||" not in reuse["if"]
    assert jobs["change-scope"].get("if") is None, "the scope classifier must always run"


def test_scenario_6_queue_policy_changes_keep_the_product_job_on() -> None:
    """A change to this task's deliverables must not be skippable as tooling.

    `product` is the only job that runs `tests/contract`, so if the queue
    policy, the runbook, or this test file were classified as development
    tooling, a change to the merge queue contract could land with the tests
    that cover it never executed.
    """
    manifest = load_manifest()
    deliverables = [
        ".github/branch-protection/policy.json",
        "docs/runbooks/dev-merge-queue.md",
        "tests/contract/test_merge_queue_batch_policy.py",
    ]
    classified = classify_paths(deliverables, manifest)
    assert classified["scope"] == "product_or_mixed"
    assert sorted(classified["non_tooling_paths"]) == sorted(deliverables)


def test_scenario_6_workflow_only_changes_are_tooling_scoped() -> None:
    """Record the measured edge of the skip: workflow files are tooling paths.

    `config/change-review-scopes.json` lists `.github/workflows/` as a tooling
    prefix, so a change touching only `ci.yml` or `merge-queue-review-gate.yml`
    classifies as `development_tooling` and skips `product` -- and therefore
    skips these contract tests. The always-on `orchestrator` job still runs for
    such a change, but it does not execute `tests/contract`.

    This is a pre-existing property of the shared manifest, not something this
    task introduced, and narrowing it would change CI scheduling for every
    lane, which is outside this task's scope. It is asserted here so the
    boundary stays measured and any future change to it is deliberate. See
    docs/evidence/human-decisions/ODP-MERGE-QUEUE-BATCH-IMPLEMENTATION-001/README.md
    for the recorded limitation.
    """
    manifest = load_manifest()
    workflow_only = classify_paths(
        [".github/workflows/ci.yml", ".github/workflows/merge-queue-review-gate.yml"],
        manifest,
    )
    assert workflow_only["scope"] == "development_tooling"
    assert workflow_only["non_tooling_paths"] == []

    # The orchestrator check is the coverage that does survive such a change:
    # it always reports, and its shards are never skipped on the way into dev.
    jobs = _load_yaml(CI_WORKFLOW_PATH)["jobs"]
    assert jobs["orchestrator"].get("if") == "always()"
    assert jobs["orchestrator-shard"].get("if") == SHARD_IF


def test_scenario_6_scope_classifier_resolves_the_merge_group_diff() -> None:
    """The skip decision must be computable on a merge_group event.

    `product` and `product-e2e-gate` consume `change-scope` output, so if the
    classifier had no merge_group branch it would fall through to its default
    and decide the skip from an unrelated diff.
    """
    job = _load_yaml(CI_WORKFLOW_PATH)["jobs"]["change-scope"]
    classify = [step for step in job["steps"] if step.get("id") == "classify"]
    assert len(classify) == 1, "change-scope has no single `classify` step"
    step = classify[0]

    assert step["env"]["MERGE_GROUP_BASE_SHA"] == "${{ github.event.merge_group.base_sha }}"
    assert step["env"]["MERGE_GROUP_HEAD_SHA"] == GROUP_HEAD_EXPR
    assert "merge_group)" in step["run"], "classifier has no merge_group branch"


def test_scenario_6_review_gate_builds_and_stamps_the_group_head() -> None:
    """`task-review-gate` must be posted onto the merge group head SHA.

    Switching the checkout ref or `HEAD_SHA` to `merge_group.base_sha` would
    stamp a commit the queue is not testing, leaving the group unreported.
    """
    workflow = _load_yaml(REVIEW_GATE_WORKFLOW_PATH)
    assert _triggers(workflow)["merge_group"].get("types") == ["checks_requested"]
    assert workflow.get("permissions", {}).get("statuses") == "write"

    job = workflow["jobs"]["review-gate"]
    checkouts = [
        step for step in job["steps"] if str(step.get("uses", "")).startswith("actions/checkout")
    ]
    assert len(checkouts) == 1
    assert checkouts[0]["with"]["ref"] == GROUP_HEAD_EXPR, (
        "the gate must evaluate the merge group head, not the base"
    )

    step = _review_gate_step()
    assert step["env"]["HEAD_SHA"] == GROUP_HEAD_EXPR
    assert step["env"]["PR_NUMBER"] == "${{ needs.freeze-policy.outputs.pr_number }}"
    assert step["env"]["PR_HEAD"] == "${{ needs.freeze-policy.outputs.pr_head }}"
    assert "statuses/${HEAD_SHA}" in step["run"], (
        "the status must be POSTed to the merge group head SHA"
    )


# ==============================================================================
# Protection invariants
# ==============================================================================


def test_dev_merge_queue_strict_invariants() -> None:
    """dev must set strict=false behind the queue; main (no queue) keeps strict=true."""
    policy = _load_policy()
    dev_payload = build_payload(branch_policy(policy, "dev"))
    main_payload = build_payload(branch_policy(policy, "main"))

    assert dev_payload["required_status_checks"]["strict"] is False
    assert main_payload["required_status_checks"]["strict"] is True


# ==============================================================================
# A rebuilt group cancels its PR's older CI run, and nothing else
# ==============================================================================

_STARTS_WITH = re.compile(r"startsWith\((?P<name>[\w.]+), '(?P<prefix>[^']*)'\)")


def _evaluate(expression: str, context: dict[str, str]) -> Any:
    """Resolve ``startsWith`` calls, then use the shared evaluator."""
    context = dict(context)

    def resolve(match: re.Match[str]) -> str:
        name = f"starts_with_{len(context)}"
        value = context[match["name"]].casefold()
        context[name] = value.startswith(match["prefix"].casefold())
        return name

    return _actions_expression(_STARTS_WITH.sub(resolve, expression), context)


def _concurrency(event: str, run_id: str, message: str = "") -> tuple[str, bool]:
    """(group, cancel-in-progress) the checked-in workflow gives one run."""
    context = {
        "github.event_name": event,
        "github.run_id": run_id,
        # Actions reads a field the event does not have as an empty string.
        "github.event.merge_group.head_commit.message": message,
    }
    declared = _load_yaml(CI_WORKFLOW_PATH)["concurrency"]
    template = re.fullmatch(r"([^$]*)(\$\{\{.*\}\})", declared["group"])
    assert template, declared["group"]
    group = template[1] + str(_evaluate(template[2], context))
    # GitHub compares group names without case.
    return group.casefold(), _evaluate(declared["cancel-in-progress"], context)


def _message(number: int, branch: str = "task/ODP-A", title: str = "[ReviewBus] ODP-A 標題") -> str:
    return f"Merge pull request #{number} from alfloop-dev/{branch}\n\n{title}"


def test_rebuilt_group_of_the_same_pr_cancels_the_older_run() -> None:
    older, _ = _concurrency("merge_group", "101", _message(2140))
    newer, cancels = _concurrency("merge_group", "102", _message(2140))
    assert newer == older
    assert cancels is True


@pytest.mark.parametrize(
    "other",
    [
        _message(2144),
        # One number is a prefix of the other.
        _message(21401),
        _message(214),
        # Same branch and title, for example a reopened PR.
        _message(2141),
    ],
)
def test_groups_of_different_prs_never_share_a_key(other: str) -> None:
    assert (
        _concurrency("merge_group", "101", _message(2140))[0]
        != _concurrency("merge_group", "102", other)[0]
    )


@pytest.mark.parametrize("message", ["", "[ReviewBus] same title", "Merge branch 'dev'"])
def test_group_message_that_names_no_pr_cancels_nothing(message: str) -> None:
    first, _ = _concurrency("merge_group", "101", message)
    second, _ = _concurrency("merge_group", "102", message)
    assert first != second


@pytest.mark.parametrize("event", ["push", "pull_request"])
def test_push_and_pull_request_runs_are_never_cancelled(event: str) -> None:
    # A push of a merge commit carries the very message a merge group had.
    runs = [
        _concurrency(event, "101", _message(2140)),
        _concurrency(event, "102", _message(2140)),
        _concurrency("merge_group", "103", _message(2140)),
    ]
    assert len({group for group, _ in runs}) == 3
    assert [cancels for _, cancels in runs[:2]] == [False, False]


def test_only_the_workflow_level_rule_can_cancel() -> None:
    assert [name for name, job in _load_yaml(CI_WORKFLOW_PATH)["jobs"].items() if "concurrency" in job] == []


# ----------------------------------------------------------------------------
# What the reconciler makes of the cancelled run
# ----------------------------------------------------------------------------


@pytest.fixture
def reconciler(monkeypatch: pytest.MonkeyPatch) -> Any:
    """The reconciler's own test case: its board, runs and GitHub stub."""
    monkeypatch.syspath_prepend(str(ROOT / "scripts"))
    monkeypatch.syspath_prepend(str(ROOT / ".orchestrator"))
    case = importlib.import_module("test_github_bus").MergeGroupReconciliationTests()
    case.setUp()
    return case


def _reconcile(case: Any, runs: list[dict[str, Any]], commits: dict[str, Any]) -> list[dict[str, Any]]:
    reconciliation = importlib.import_module("github_reconciliation")
    with (
        mock.patch("github_bus.gh_json", side_effect=case._gh(runs=runs, commits=commits)),
        mock.patch("github_reconciliation.write_activity_log") as log,
        mock.patch("status_transition.commit_canonical_task_transition", return_value=True),
        mock.patch("github_reconciliation.runtime_ai_status.emit_task_review_status_check"),
    ):
        reconciliation.reconcile_merge_group_runs(
            case.config, case.bus_state, case.status, "o/r", runs
        )
    return [call.args[1] for call in log.call_args_list]


# `pending` is the state concurrency holds the new run in while the old one ends.
@pytest.mark.parametrize("new_state", ["pending", "queued", "in_progress"])
def test_approval_survives_when_the_newer_group_started_first(reconciler: Any, new_state: str) -> None:
    cancelled = reconciler._failure_run(conclusion="cancelled")
    newer = reconciler._newer_run(status=new_state)
    commits = {reconciler.GROUP_HEAD_NEW: reconciler._group_enrolling_approved_head()}

    entries = _reconcile(reconciler, [cancelled, newer], commits)

    assert reconciler.task["status"] == "review_approved"
    assert reconciler.task["approved_head"] == reconciler.APPROVED_HEAD
    assert reconciler.status["handoffs"] == []
    assert [(e["type"], e["reason"]) for e in entries] == [
        ("merge_group_failure_stale", "pending_group")
    ]


def test_approval_survives_two_rebuilds_in_a_row(reconciler: Any) -> None:
    middle_head = "5ca1ab1e" + "0" * 32
    first = reconciler._failure_run(conclusion="cancelled")
    second = reconciler._failure_run(
        id=34003900000,
        conclusion="cancelled",
        head_sha=middle_head,
        created_at="2026-09-06T01:27:00Z",
        run_started_at="2026-09-06T01:27:00Z",
    )
    newest = reconciler._newer_run(status="pending")
    enrolled = reconciler._group_enrolling_approved_head()
    commits = {reconciler.GROUP_HEAD_NEW: enrolled, middle_head: enrolled}

    entries = _reconcile(reconciler, [newest, second, first], commits)

    assert reconciler.task["status"] == "review_approved"
    assert reconciler.status["handoffs"] == []
    assert [e["superseded_by_run_id"] for e in entries] == [newest["id"], newest["id"]]


def test_cancelled_group_without_a_newer_one_still_returns_to_review(reconciler: Any) -> None:
    """PR #2130 on 2026-12-25: cancelled by hand before any newer group existed."""
    _reconcile(reconciler, [reconciler._failure_run(conclusion="cancelled")], {})
    assert reconciler.task["status"] == "review"
    assert len(reconciler.status["handoffs"]) == 1
