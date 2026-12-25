from __future__ import annotations

import json
import math
import os
import subprocess
import sys
from datetime import date
from pathlib import Path
from typing import Any

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from delivery_toolchain.security import npm_audit_gate, pip_audit_gate

# --- CI and Makefile Timeout / Wiring Regressions ---


def test_ci_workflow_enforces_job_timeouts() -> None:
    ci_yml_path = ROOT / ".github/workflows/ci.yml"
    assert ci_yml_path.is_file(), "ci.yml must exist"

    content = ci_yml_path.read_text(encoding="utf-8")
    data = yaml.safe_load(content)

    jobs = data.get("jobs", {})
    assert "product" in jobs, "CI must contain product job"
    assert "orchestrator" in jobs, "CI must contain orchestrator job"
    assert "performance-gate" in jobs, "CI must contain performance-gate job"
    assert "product-e2e-gate" in jobs, "CI must contain product-e2e-gate job"

    # Verify all execution jobs have bounded timeout-minutes
    assert jobs["product"].get("timeout-minutes") is not None
    assert 45 <= jobs["product"]["timeout-minutes"] <= 60

    assert jobs["orchestrator"].get("timeout-minutes") is not None
    assert 0 < jobs["orchestrator"]["timeout-minutes"] <= 20

    assert jobs["performance-gate"].get("timeout-minutes") is not None
    assert 0 < jobs["performance-gate"]["timeout-minutes"] <= 30

    for name in ("product-e2e-gate", "product-e2e-acceptance", "product-e2e-supplemental"):
        assert jobs[name].get("timeout-minutes") is not None
        assert 0 < jobs[name]["timeout-minutes"] <= 45


def test_makefile_wires_the_python_audit_gate_without_bypass() -> None:
    """`make security` runs the bounded pip gate and nothing else audit-shaped."""
    makefile = (ROOT / "Makefile").read_text(encoding="utf-8")

    assert "dependency-audit: bootstrap" in makefile or "dependency-audit:" in makefile
    assert "delivery_toolchain/security/pip_audit_gate.py" in makefile
    assert "security: bootstrap dependency-audit" in makefile
    assert "delivery_toolchain/security/dependency_audit.py" not in makefile
    for variable in (
        "PIP_AUDIT_SOCKET_TIMEOUT_SECONDS",
        "PIP_AUDIT_PROCESS_TIMEOUT_SECONDS",
    ):
        assert variable in makefile
    assert "--socket-timeout" in makefile
    assert "--process-timeout" in makefile

    # The bare `pip-audit --local` this replaced audited the ephemeral `uv run`
    # overlay rather than the project environment, so it could report zero
    # packages and still exit 0.
    assert "pip-audit --local" not in makefile


def test_makefile_does_not_reintroduce_a_second_npm_audit_entry_point() -> None:
    """The live npm audit stays in Runtime Release; `make security` must not add a second.

    dev 5442117e (ODP-SUPPLY-CHAIN-LOCKFILE-CONSISTENCY-001) converged the live
    npm audit onto deploy-dev.yml. Re-adding it here would run a registry round
    trip on every product PR and leave two npm audit paths to keep in agreement.
    """
    makefile = (ROOT / "Makefile").read_text(encoding="utf-8")
    # Comments are allowed to explain the absence; only executable lines matter.
    executable = "\n".join(
        line for line in makefile.splitlines() if not line.lstrip().startswith("#")
    )
    assert "npm run audit:security" not in executable
    assert "npm audit" not in executable

    deploy = (ROOT / ".github/workflows/deploy-dev.yml").read_text(encoding="utf-8")
    assert "delivery_toolchain/security/npm_audit_gate.py" in deploy


def test_npm_audit_timeout_bound_lives_in_the_gate() -> None:
    """With no Makefile variables to carry it, the npm bound is the gate's own default."""
    assert math.isfinite(npm_audit_gate.DEFAULT_TIMEOUT_SECONDS)
    assert 0 < npm_audit_gate.DEFAULT_TIMEOUT_SECONDS <= 900

    source = (ROOT / "delivery_toolchain/security/npm_audit_gate.py").read_text(encoding="utf-8")
    assert "ODP_NPM_AUDIT_TIMEOUT_SECONDS" in source
    assert "timeout=timeout" in source


def test_audit_gates_have_finite_defaults() -> None:
    assert 0 < npm_audit_gate.DEFAULT_TIMEOUT_SECONDS <= 900
    assert 0 < pip_audit_gate.DEFAULT_SOCKET_TIMEOUT <= 60
    assert 0 < pip_audit_gate.DEFAULT_PROCESS_TIMEOUT <= 300
    assert npm_audit_gate.DEFAULT_ATTEMPTS > 0
    assert pip_audit_gate.DEFAULT_ATTEMPTS > 0


def test_code_boundary_inventory_tracks_audit_gates() -> None:
    inventory = (ROOT / "docs/audits/code-boundary-inventory.csv").read_text(encoding="utf-8")
    assert "delivery_toolchain/security/npm_audit_gate.py" in inventory
    assert "delivery_toolchain/security/pip_audit_gate.py" in inventory


# --- npm audit gate regressions ---


def test_npm_audit_fails_closed_on_timeout() -> None:
    mock_outcome = npm_audit_gate.AuditOutcome(
        npm_audit_gate.UNAVAILABLE, None, "npm audit timed out after 30s"
    )
    code, verdict = npm_audit_gate.evaluate(mock_outcome, "high")
    assert code == npm_audit_gate.EXIT_AUDIT_UNAVAILABLE
    assert "AUDIT UNAVAILABLE" in verdict
    assert "timed out after 30s" in verdict


def test_npm_audit_invocation_uses_process_timeout(monkeypatch) -> None:
    calls: list[tuple[list[str], dict[str, Any]]] = []

    def fake_run(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        calls.append((cmd, kwargs))
        return subprocess.CompletedProcess(
            cmd,
            0,
            stdout=json.dumps(
                {
                    "auditReportVersion": 2,
                    "metadata": {"vulnerabilities": {"high": 0, "critical": 0}},
                }
            ),
            stderr="",
        )

    monkeypatch.setattr(npm_audit_gate.subprocess, "run", fake_run)
    outcome = npm_audit_gate.run_npm_audit(cwd=ROOT, timeout=41)

    assert outcome.has_report
    assert len(calls) == 1
    cmd, kwargs = calls[0]
    assert cmd == ["npm", "audit", "--omit=dev", "--json"]
    assert kwargs["timeout"] == 41


def test_npm_audit_accurately_attributes_404_retired_endpoint() -> None:
    # Reproduce B2: 404 on quick audit must NOT be attributed to vulnerabilities
    quick_404 = json.dumps(
        {
            "message": "404 Not Found - POST https://registry.npmjs.org/-/npm/v1/security/audits/quick",
            "method": "POST",
            "uri": "https://registry.npmjs.org/-/npm/v1/security/audits/quick",
            "statusCode": 404,
            "body": "Not Found",
        }
    )
    outcome = npm_audit_gate.classify_audit_output(quick_404, "")
    assert not outcome.has_report
    code, verdict = npm_audit_gate.evaluate(outcome, "high")
    assert code == npm_audit_gate.EXIT_AUDIT_UNAVAILABLE
    assert "statusCode=404" in verdict
    assert "VULNERABILITIES FOUND" not in verdict


def test_npm_audit_fails_closed_on_503_service_unavailable() -> None:
    registry_503 = json.dumps(
        {
            "message": "503 Service Unavailable",
            "statusCode": 503,
            "body": "Service Unavailable",
        }
    )
    outcome = npm_audit_gate.classify_audit_output(registry_503, "")
    assert not outcome.has_report
    code, verdict = npm_audit_gate.evaluate(outcome, "high")
    assert code == npm_audit_gate.EXIT_AUDIT_UNAVAILABLE
    assert "503" in verdict


def test_npm_audit_fails_closed_on_vulnerabilities() -> None:
    report = json.dumps(
        {
            "auditReportVersion": 2,
            "metadata": {
                "vulnerabilities": {"info": 0, "low": 0, "moderate": 0, "high": 2, "critical": 1, "total": 3}
            },
        }
    )
    outcome = npm_audit_gate.classify_audit_output(report, "")
    assert outcome.has_report
    code, verdict = npm_audit_gate.evaluate(outcome, "high")
    assert code == npm_audit_gate.EXIT_VULNERABLE
    assert "VULNERABILITIES FOUND" in verdict
    assert "2 high" in verdict
    assert "1 critical" in verdict


# --- pip audit gate regressions ---


def test_pip_audit_fails_closed_on_process_timeout() -> None:
    outcome = pip_audit_gate.AuditOutcome(
        pip_audit_gate.UNAVAILABLE,
        None,
        "pip-audit process timed out after 180s contacting vulnerability database",
    )
    code, verdict = pip_audit_gate.evaluate(outcome)
    assert code == pip_audit_gate.EXIT_AUDIT_UNAVAILABLE
    assert "AUDIT UNAVAILABLE" in verdict
    assert "timed out" in verdict


def test_pip_audit_fails_closed_on_socket_timeout_message() -> None:
    err_output = "pip-audit: error: HTTPSConnectionPool(host='pypi.org', port=443): Read timed out."
    outcome = pip_audit_gate.classify_pip_audit_output("", err_output)
    assert not outcome.has_report
    code, verdict = pip_audit_gate.evaluate(outcome)
    assert code == pip_audit_gate.EXIT_AUDIT_UNAVAILABLE
    assert "timeout" in verdict.lower()


def test_pip_audit_fails_closed_on_503_service_unavailable() -> None:
    err_output = "pip-audit: error: 503 Service Unavailable: Backing service temporary failure"
    outcome = pip_audit_gate.classify_pip_audit_output("", err_output)
    assert not outcome.has_report
    code, verdict = pip_audit_gate.evaluate(outcome)
    assert code == pip_audit_gate.EXIT_AUDIT_UNAVAILABLE
    assert "503" in verdict


def test_pip_audit_fails_closed_on_vulnerabilities() -> None:
    payload = json.dumps(
        {
            "dependencies": [
                {
                    "name": "requests",
                    "version": "2.20.0",
                    "vulns": [{"id": "PYSEC-2023-001", "description": "Cert verification bypass"}],
                }
            ],
            "fixes": [],
        }
    )
    outcome = pip_audit_gate.classify_pip_audit_output(payload, "")
    assert outcome.has_report
    code, verdict = pip_audit_gate.evaluate(outcome)
    assert code == pip_audit_gate.EXIT_VULNERABLE
    assert "VULNERABILITIES FOUND" in verdict
    assert "requests 2.20.0 (PYSEC-2023-001)" in verdict
    assert "all reported findings are blocking" in verdict


def test_pip_audit_passes_on_clean_report() -> None:
    payload = json.dumps(
        {
            "dependencies": [
                {"name": "fastapi", "version": "0.110.0", "vulns": []},
                {"name": "pydantic", "version": "2.6.0", "vulns": []},
            ],
            "fixes": [],
        }
    )
    outcome = pip_audit_gate.classify_pip_audit_output(payload, "")
    assert outcome.has_report
    code, verdict = pip_audit_gate.evaluate(outcome)
    assert code == pip_audit_gate.EXIT_OK
    assert "PASS" in verdict
    assert "2 dependencies audited" in verdict


def test_pip_audit_handles_prefixed_stdout() -> None:
    stdout = "No known vulnerabilities found\n" + json.dumps(
        {"dependencies": [{"name": "safe-pkg", "version": "1.0.0", "vulns": []}], "fixes": []}
    )
    outcome = pip_audit_gate.classify_pip_audit_output(stdout, "")
    assert outcome.has_report
    code, verdict = pip_audit_gate.evaluate(outcome)
    assert code == pip_audit_gate.EXIT_OK


def test_pip_audit_fails_closed_on_empty_dependency_report() -> None:
    outcome = pip_audit_gate.classify_pip_audit_output(
        json.dumps({"dependencies": [], "fixes": []}), ""
    )
    assert not outcome.has_report
    code, verdict = pip_audit_gate.evaluate(outcome)
    assert code == pip_audit_gate.EXIT_AUDIT_UNAVAILABLE
    assert "no packages were audited" in verdict


def test_pip_audit_invocation_uses_socket_and_process_timeouts() -> None:
    calls: list[tuple[list[str], dict[str, Any]]] = []

    def fake_runner(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        calls.append((cmd, kwargs))
        return subprocess.CompletedProcess(
            cmd,
            0,
            stdout=json.dumps(
                {"dependencies": [{"name": "safe-pkg", "version": "1.0.0", "vulns": []}]}
            ),
            stderr="",
        )

    outcome = pip_audit_gate.run_pip_audit(
        cwd=ROOT, socket_timeout=19, process_timeout=47, runner=fake_runner
    )

    assert outcome.has_report
    assert len(calls) == 1
    cmd, kwargs = calls[0]
    assert "--path" in cmd
    assert pip_audit_gate.DEFAULT_INSTALLATION_PATH in cmd
    assert "--timeout" in cmd
    assert "19" in cmd
    assert kwargs["timeout"] == 47


def test_pip_audit_rejects_unexpected_nonzero_execution_status() -> None:
    def fake_runner(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(
            cmd,
            3,
            stdout=json.dumps(
                {"dependencies": [{"name": "safe-pkg", "version": "1.0.0", "vulns": []}]}
            ),
            stderr="pip-audit internal error",
        )

    outcome = pip_audit_gate.run_pip_audit(cwd=ROOT, runner=fake_runner)
    code, verdict = pip_audit_gate.evaluate(outcome)
    assert code == pip_audit_gate.EXIT_AUDIT_UNAVAILABLE
    assert "status 3" in verdict


def test_pip_audit_fails_closed_on_missing_executable() -> None:
    def fake_runner(*args: Any, **kwargs: Any) -> subprocess.CompletedProcess[str]:
        raise FileNotFoundError("No such file or directory: 'uv'")

    outcome = pip_audit_gate.run_pip_audit(cwd=ROOT, runner=fake_runner)
    assert not outcome.has_report
    code, verdict = pip_audit_gate.evaluate(outcome)
    assert code == pip_audit_gate.EXIT_AUDIT_UNAVAILABLE
    assert "uv executable not found" in verdict


def test_pip_audit_fails_closed_on_invalid_timeout_args() -> None:
    res = subprocess.run(
        [sys.executable, str(ROOT / "delivery_toolchain/security/pip_audit_gate.py"), "--socket-timeout", "-5"],
        capture_output=True,
        text=True,
    )
    assert res.returncode == pip_audit_gate.EXIT_AUDIT_UNAVAILABLE
    assert "[FAIL CLOSED]" in res.stderr


def test_dynamic_installation_path_resolution() -> None:
    path_str = pip_audit_gate.get_default_installation_path()
    assert "site-packages" in path_str
    py_ver = f"python{sys.version_info.major}.{sys.version_info.minor}"
    assert py_ver in path_str or "site-packages" in path_str


def test_pip_audit_deduplicates_dependencies_and_findings() -> None:
    payload = json.dumps(
        {
            "dependencies": [
                {
                    "name": "cryptography",
                    "version": "48.0.1",
                    "vulns": [{"id": "PYSEC-2026-3554", "description": "Duplicate finding"}],
                },
                {
                    "name": "cryptography",
                    "version": "48.0.1",
                    "vulns": [{"id": "PYSEC-2026-3554", "description": "Duplicate finding"}],
                },
                {"name": "safe-pkg", "version": "1.0.0", "vulns": []},
            ],
            "fixes": [],
        }
    )
    outcome = pip_audit_gate.classify_pip_audit_output(payload, "")
    assert outcome.has_report
    assert outcome.total_dependencies == 2  # cryptography + safe-pkg (unique)
    assert [f.label for f in outcome.findings] == ["cryptography 48.0.1 (PYSEC-2026-3554)"]


def test_npm_audit_fails_closed_on_invalid_env_or_args(monkeypatch) -> None:
    monkeypatch.setenv("ODP_NPM_AUDIT_TIMEOUT_SECONDS", "not-a-number")
    code = npm_audit_gate.main([])
    assert code == npm_audit_gate.EXIT_AUDIT_UNAVAILABLE

    monkeypatch.setenv("ODP_NPM_AUDIT_TIMEOUT_SECONDS", "-10")
    code = npm_audit_gate.main([])
    assert code == npm_audit_gate.EXIT_AUDIT_UNAVAILABLE


# --- No-suppression contract regressions (ODP-CI-DEPENDENCY-AUDIT-BOUNDARY-001) ---


def test_pip_audit_gate_exposes_no_suppression_surface() -> None:
    """The gate must offer no waiver/allowlist path for silencing a finding.

    A prior revision of this gate added a recorded-waiver loader, an
    ``--ignore-vuln`` flag and an ``ODP_PIP_AUDIT_IGNORE_VULNS`` environment
    bypass. Those are AI-signed risk acceptances, which this repository already
    rejects (docs/evidence/completion/ODP-ENG-DEPENDENCY-REMEDIATION-001).

    The one sanctioned exception is the ``ACCEPTED_RISKS`` constant, which holds
    only owner decisions with an expiry date; its contents are pinned by
    ``test_pip_audit_accepted_risks_hold_only_the_two_owner_decided_entries``.
    """
    for removed in ("load_recorded_waivers", "VulnerabilityWaiver", "DEFAULT_WAIVERS_PATH"):
        assert not hasattr(pip_audit_gate, removed), (
            f"pip_audit_gate must not expose {removed}: suppression requires a human decision "
            "recorded outside this gate, not a code path inside it"
        )

    assert not (ROOT / "delivery_toolchain/security/pip_audit_waivers.json").exists()

    source = (ROOT / "delivery_toolchain/security/pip_audit_gate.py").read_text(encoding="utf-8")
    assert "--ignore-vuln" not in source
    assert "ODP_PIP_AUDIT_IGNORE_VULNS" not in source


def test_pip_audit_cli_rejects_ignore_vuln_flag() -> None:
    res = subprocess.run(
        [
            sys.executable,
            str(ROOT / "delivery_toolchain/security/pip_audit_gate.py"),
            "--ignore-vuln",
            "PYSEC-2026-3740",
        ],
        capture_output=True,
        text=True,
    )
    assert res.returncode != pip_audit_gate.EXIT_OK
    assert "unrecognized arguments" in res.stderr


def test_pip_audit_advisory_finding_fails_closed_despite_env_bypass_attempt(monkeypatch) -> None:
    """An existing advisory still fails the gate, and no ignore flag reaches pip-audit."""
    monkeypatch.setenv("ODP_PIP_AUDIT_IGNORE_VULNS", "PYSEC-2026-3740,GHSA-8mgp-746c-j5xp")
    calls: list[list[str]] = []

    def fake_runner(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        calls.append(cmd)
        return subprocess.CompletedProcess(
            cmd,
            1,
            stdout=json.dumps(
                {
                    "dependencies": [
                        {
                            "name": "nltk",
                            "version": "3.10.3",
                            "vulns": [{"id": "PYSEC-2026-3740", "description": "unpatched"}],
                        },
                        {"name": "safe-pkg", "version": "1.0.0", "vulns": []},
                    ]
                }
            ),
            stderr="",
        )

    outcome = pip_audit_gate.run_pip_audit(cwd=ROOT, runner=fake_runner)
    assert len(calls) == 1
    assert "--ignore-vuln" not in calls[0]
    assert "PYSEC-2026-3740" not in calls[0]

    code, verdict = pip_audit_gate.evaluate(outcome)
    assert code == pip_audit_gate.EXIT_VULNERABLE
    assert "nltk 3.10.3 (PYSEC-2026-3740)" in verdict


# --- Non-finite configuration regressions ---


def _run_pip_gate(args: list[str], env_overrides: dict[str, str] | None = None):
    env = dict(os.environ)
    env.pop("ODP_PIP_AUDIT_SOCKET_TIMEOUT_SECONDS", None)
    env.pop("ODP_PIP_AUDIT_PROCESS_TIMEOUT_SECONDS", None)
    env.update(env_overrides or {})
    return subprocess.run(
        [sys.executable, str(ROOT / "delivery_toolchain/security/pip_audit_gate.py"), *args],
        capture_output=True,
        text=True,
        env=env,
    )


@pytest.mark.parametrize(
    ("args", "env_overrides"),
    [
        (["--socket-timeout", "inf"], None),
        (["--socket-timeout", "nan"], None),
        (["--process-timeout", "inf"], None),
        (["--process-timeout", "nan"], None),
        (["--attempts", "0"], None),
        ([], {"ODP_PIP_AUDIT_PROCESS_TIMEOUT_SECONDS": "inf"}),
        ([], {"ODP_PIP_AUDIT_BACKOFF_SECONDS": "nan"}),
        ([], {"ODP_PIP_AUDIT_BACKOFF_SECONDS": "-1"}),
    ],
)
def test_pip_audit_rejects_non_finite_configuration(
    args: list[str], env_overrides: dict[str, str] | None
) -> None:
    """NaN/infinity parse as floats and slip past a bare ``<= 0`` check.

    Reaching ``subprocess.run(timeout=inf)`` would remove the execution bound
    this gate exists to enforce, so an unbounded audit must not look healthy.
    """
    res = _run_pip_gate(args, env_overrides)
    assert res.returncode == pip_audit_gate.EXIT_AUDIT_UNAVAILABLE
    assert "[FAIL CLOSED]" in res.stderr


@pytest.mark.parametrize(
    "argv",
    [
        ["--timeout", "inf"],
        ["--timeout", "nan"],
        ["--backoff", "inf"],
        ["--backoff", "nan"],
        ["--backoff", "-1"],
        ["--attempts", "0"],
    ],
)
def test_npm_audit_rejects_non_finite_configuration(argv: list[str]) -> None:
    assert npm_audit_gate.main(argv) == npm_audit_gate.EXIT_AUDIT_UNAVAILABLE


# --- Incomplete pip-audit reports must not read as clean (review round 8, item 1) ---


def _pip_payload(deps: list[Any]) -> str:
    return json.dumps({"dependencies": deps, "fixes": []})


def test_pip_audit_rejects_report_whose_only_entry_was_skipped() -> None:
    """`{"name": ..., "skip_reason": ...}` means "not audited", not "no vulnerabilities".

    pip-audit's JSON formatter uses this shape for a package it could not
    resolve. Counting the name as an audited dependency turned a tree that was
    never scanned into a PASS.
    """
    outcome = pip_audit_gate.classify_pip_audit_output(
        _pip_payload([{"name": "unknown", "skip_reason": "Dependency not found on PyPI"}]), ""
    )
    assert not outcome.has_report
    code, verdict = pip_audit_gate.evaluate(outcome)
    assert code == pip_audit_gate.EXIT_AUDIT_UNAVAILABLE
    assert "incomplete report" in verdict
    assert "unknown" in verdict
    assert "Dependency not found on PyPI" in verdict


def test_pip_audit_rejects_mixed_valid_and_skipped_report() -> None:
    """A partially audited tree is still an unaudited tree."""
    outcome = pip_audit_gate.classify_pip_audit_output(
        _pip_payload(
            [
                {"name": "fastapi", "version": "0.110.0", "vulns": []},
                {"name": "local-pkg", "version": "0.1.0", "skip_reason": "editable install"},
            ]
        ),
        "",
    )
    assert not outcome.has_report
    code, verdict = pip_audit_gate.evaluate(outcome)
    assert code == pip_audit_gate.EXIT_AUDIT_UNAVAILABLE
    assert "1 of 2 entries carried advisory data" in verdict
    assert "local-pkg" in verdict


def test_pip_audit_incomplete_report_still_surfaces_visible_vulnerabilities() -> None:
    """Failing closed must not throw away advisory data already in the payload."""
    outcome = pip_audit_gate.classify_pip_audit_output(
        _pip_payload(
            [
                {
                    "name": "nltk",
                    "version": "3.10.3",
                    "vulns": [{"id": "PYSEC-2026-3740", "description": "unpatched"}],
                },
                {"name": "ghost-pkg", "skip_reason": "not found"},
            ]
        ),
        "",
    )
    assert not outcome.has_report
    code, verdict = pip_audit_gate.evaluate(outcome)
    assert code == pip_audit_gate.EXIT_AUDIT_UNAVAILABLE
    assert "nltk 3.10.3 (PYSEC-2026-3740)" in verdict


@pytest.mark.parametrize(
    ("deps", "expected_fragment"),
    [
        ([{"name": "no-vulns-key", "version": "1.0.0"}], "never scanned"),
        ([{"name": "wrong-type", "version": "1.0.0", "vulns": "none"}], "never scanned"),
        (["just-a-string"], "not an object"),
        ([{"version": "1.0.0", "vulns": []}], "no usable 'name'"),
        ([{"name": "   ", "version": "1.0.0", "vulns": []}], "no usable 'name'"),
    ],
)
def test_pip_audit_rejects_malformed_dependency_entries(
    deps: list[Any], expected_fragment: str
) -> None:
    """A dependency entry the parser cannot read is not evidence of a clean scan."""
    outcome = pip_audit_gate.classify_pip_audit_output(_pip_payload(deps), "")
    assert not outcome.has_report
    code, verdict = pip_audit_gate.evaluate(outcome)
    assert code == pip_audit_gate.EXIT_AUDIT_UNAVAILABLE
    assert expected_fragment in verdict


def test_pip_audit_rejects_report_with_zero_valid_entries() -> None:
    """Every entry skipped is the same as no report at all."""
    outcome = pip_audit_gate.classify_pip_audit_output(
        _pip_payload(
            [
                {"name": "a", "skip_reason": "not found"},
                {"name": "b", "skip_reason": "not found"},
            ]
        ),
        "",
    )
    assert not outcome.has_report
    assert outcome.total_dependencies == 0
    code, verdict = pip_audit_gate.evaluate(outcome)
    assert code == pip_audit_gate.EXIT_AUDIT_UNAVAILABLE
    assert "0 of 2 entries carried advisory data" in verdict


def test_pip_audit_still_accepts_a_fully_scanned_report() -> None:
    """The stricter parser must not reject well-formed reports."""
    outcome = pip_audit_gate.classify_pip_audit_output(
        _pip_payload(
            [
                {"name": "fastapi", "version": "0.110.0", "vulns": []},
                {"name": "pydantic", "version": "2.6.0", "vulns": []},
            ]
        ),
        "",
    )
    assert outcome.has_report
    assert outcome.total_dependencies == 2
    assert pip_audit_gate.evaluate(outcome)[0] == pip_audit_gate.EXIT_OK


# --- Retry is limited to classified transient failures (review round 8, item 3) ---


def _pip_retry_runner(outcomes: list[subprocess.CompletedProcess[str]]):
    calls: list[list[str]] = []
    queue = list(outcomes)

    def runner(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        calls.append(cmd)
        return queue.pop(0) if len(queue) > 1 else queue[0]

    return runner, calls


def _completed(returncode: int, stdout: str = "", stderr: str = ""):
    return subprocess.CompletedProcess(["pip-audit"], returncode, stdout=stdout, stderr=stderr)


def test_pip_audit_retries_transient_service_errors() -> None:
    runner, calls = _pip_retry_runner(
        [_completed(2, stderr="503 Service Unavailable from pypi.org")]
    )
    outcome = pip_audit_gate.audit_with_retry(
        attempts=3, backoff=0, sleep=lambda _s: None, runner=runner
    )
    assert not outcome.has_report
    assert outcome.retryable
    assert len(calls) == 3


def test_pip_audit_recovers_when_a_transient_error_clears() -> None:
    runner, calls = _pip_retry_runner(
        [
            _completed(2, stderr="HTTPSConnectionPool(host='pypi.org'): Read timed out."),
            _completed(0, stdout=_pip_payload([{"name": "safe", "version": "1.0.0", "vulns": []}])),
        ]
    )
    outcome = pip_audit_gate.audit_with_retry(
        attempts=3, backoff=0, sleep=lambda _s: None, runner=runner
    )
    assert outcome.has_report
    assert len(calls) == 2


@pytest.mark.parametrize(
    "process",
    [
        _completed(0, stdout="not json at all"),
        _completed(0, stdout=_pip_payload([{"name": "ghost", "skip_reason": "not found"}])),
        _completed(0, stdout=_pip_payload([])),
        _completed(0, stdout=json.dumps({"dependencies": {"not": "a list"}})),
    ],
    ids=["unparsable", "incomplete-report", "empty-report", "dependencies-not-a-list"],
)
def test_pip_audit_does_not_retry_deterministic_failures(
    process: subprocess.CompletedProcess[str],
) -> None:
    """Retrying a deterministic failure only delays a verdict that cannot change."""
    runner, calls = _pip_retry_runner([process])
    outcome = pip_audit_gate.audit_with_retry(
        attempts=3, backoff=0, sleep=lambda _s: None, runner=runner
    )
    assert not outcome.has_report
    assert not outcome.retryable
    assert len(calls) == 1


def test_pip_audit_does_not_retry_a_missing_executable() -> None:
    calls: list[list[str]] = []

    def runner(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        calls.append(cmd)
        raise FileNotFoundError("No such file or directory: 'uv'")

    outcome = pip_audit_gate.audit_with_retry(
        attempts=3, backoff=0, sleep=lambda _s: None, runner=runner
    )
    assert not outcome.retryable
    assert len(calls) == 1
    assert pip_audit_gate.evaluate(outcome)[0] == pip_audit_gate.EXIT_AUDIT_UNAVAILABLE


def test_pip_audit_does_not_retry_a_vulnerability_report() -> None:
    """A real finding is a verdict, not an outage; it must not be retried to green."""
    runner, calls = _pip_retry_runner(
        [
            _completed(
                1,
                stdout=_pip_payload(
                    [{"name": "nltk", "version": "3.10.3", "vulns": [{"id": "PYSEC-2026-3740"}]}]
                ),
            )
        ]
    )
    outcome = pip_audit_gate.audit_with_retry(
        attempts=3, backoff=0, sleep=lambda _s: None, runner=runner
    )
    assert len(calls) == 1
    assert pip_audit_gate.evaluate(outcome)[0] == pip_audit_gate.EXIT_VULNERABLE


@pytest.mark.parametrize(
    ("payload", "retryable"),
    [
        ({"statusCode": 503, "message": "Service Unavailable"}, True),
        ({"statusCode": 429, "message": "Too Many Requests"}, True),
        (
            {
                "statusCode": 404,
                "message": "404 Not Found - POST "
                "https://registry.npmjs.org/-/npm/v1/security/audits/quick",
            },
            True,
        ),
        ({"message": "request to https://registry.npmjs.org failed, reason: ETIMEDOUT"}, True),
        ({"statusCode": 401, "message": "Unauthorized"}, False),
        ({"statusCode": 403, "message": "Forbidden"}, False),
    ],
)
def test_npm_audit_classifies_registry_error_retryability(
    payload: dict[str, Any], retryable: bool
) -> None:
    outcome = npm_audit_gate.classify_audit_output(json.dumps(payload), "")
    assert not outcome.has_report
    assert outcome.retryable is retryable
    assert npm_audit_gate.evaluate(outcome, "high")[0] == npm_audit_gate.EXIT_AUDIT_UNAVAILABLE


def test_npm_audit_does_not_retry_a_malformed_report(monkeypatch) -> None:
    """A report without severity counts is deterministic, so one attempt is enough."""
    calls: list[list[str]] = []

    def fake_run(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        calls.append(cmd)
        return subprocess.CompletedProcess(
            cmd, 0, stdout=json.dumps({"auditReportVersion": 2, "metadata": {}}), stderr=""
        )

    monkeypatch.setattr(npm_audit_gate.subprocess, "run", fake_run)
    outcome = npm_audit_gate.audit_with_retry(attempts=3, backoff=0, sleep=lambda _s: None)
    assert not outcome.has_report
    assert not outcome.retryable
    assert len(calls) == 1


def test_npm_audit_does_not_retry_a_missing_executable(monkeypatch) -> None:
    calls: list[list[str]] = []

    def fake_run(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        calls.append(cmd)
        raise FileNotFoundError("No such file or directory: 'npm'")

    monkeypatch.setattr(npm_audit_gate.subprocess, "run", fake_run)
    outcome = npm_audit_gate.audit_with_retry(attempts=3, backoff=0, sleep=lambda _s: None)
    assert not outcome.retryable
    assert len(calls) == 1
    assert "npm executable not found" in outcome.detail


def test_npm_audit_retries_a_transient_registry_error(monkeypatch) -> None:
    calls: list[list[str]] = []

    def fake_run(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        calls.append(cmd)
        return subprocess.CompletedProcess(
            cmd, 1, stdout=json.dumps({"statusCode": 503, "message": "Service Unavailable"}), stderr=""
        )

    monkeypatch.setattr(npm_audit_gate.subprocess, "run", fake_run)
    outcome = npm_audit_gate.audit_with_retry(attempts=3, backoff=0, sleep=lambda _s: None)
    assert not outcome.has_report
    assert len(calls) == 3


# --- Owner-decided accepted risk (DEV-FIX-B2D6F6D61EF9C61D) ---
#
# The owner accepted lightgbm 4.7.0 / CVE-2026-92786 (GHSA-fhjh-xqqj-cjf5) and,
# in a second decision, pillow 13.0.0 / CVE-2026-137940 (GHSA-rr9w-vmjp-9cg9),
# both until 2027-01-05 Asia/Taipei. Only those exact findings, before expiry,
# and only without any other finding beside them, may pass.

LIGHTGBM_DECISION_RECORD = (
    "docs/evidence/human-decisions/ODP-HUMAN-DECISION-RECORDS-001/"
    "2026-12-22-lightgbm-cve-2026-92786-risk-acceptance.md"
)
PILLOW_DECISION_RECORD = (
    "docs/evidence/human-decisions/ODP-HUMAN-DECISION-RECORDS-001/"
    "2026-12-22-pillow-cve-2026-137940-risk-acceptance.md"
)
BEFORE_EXPIRY = date(2026, 12, 22)
LAST_ACCEPTED_DAY = date(2027, 1, 5)
DAY_AFTER_EXPIRY = date(2027, 1, 6)


def _lightgbm_entry(
    name: str = "lightgbm",
    version: str = "4.7.0",
    vuln_id: str = "CVE-2026-92786",
    aliases: list[str] | None = None,
) -> dict[str, Any]:
    return {
        "name": name,
        "version": version,
        "vulns": [
            {
                "id": vuln_id,
                "fix_versions": [],
                "aliases": ["GHSA-fhjh-xqqj-cjf5"] if aliases is None else aliases,
                "description": "out-of-bounds write during SHAP prediction",
            }
        ],
    }


def _pillow_entry(
    name: str = "pillow",
    version: str = "13.0.0",
    vuln_id: str = "CVE-2026-137940",
    aliases: list[str] | None = None,
) -> dict[str, Any]:
    return {
        "name": name,
        "version": version,
        "vulns": [
            {
                "id": vuln_id,
                "fix_versions": [],
                "aliases": ["GHSA-rr9w-vmjp-9cg9"] if aliases is None else aliases,
                "description": "ImageMath integer division crash on crafted TIFF",
            }
        ],
    }


def _other_finding_entry() -> dict[str, Any]:
    return {
        "name": "requests",
        "version": "2.0.0",
        "vulns": [{"id": "CVE-2026-00002", "aliases": ["GHSA-zzzz-yyyy-xxxx"]}],
    }


def _report(*entries: dict[str, Any]) -> pip_audit_gate.AuditOutcome:
    payload = json.dumps(
        {
            "dependencies": [*entries, {"name": "safe-pkg", "version": "1.0.0", "vulns": []}],
            "fixes": [],
        }
    )
    return pip_audit_gate.classify_pip_audit_output(payload, "")


def test_pip_audit_accepted_risks_hold_only_the_two_owner_decided_entries() -> None:
    assert len(pip_audit_gate.ACCEPTED_RISKS) == 2
    lightgbm, pillow = pip_audit_gate.ACCEPTED_RISKS

    assert lightgbm.package == "lightgbm"
    assert lightgbm.version == "4.7.0"
    assert lightgbm.vulnerability_ids == frozenset({"CVE-2026-92786", "GHSA-fhjh-xqqj-cjf5"})
    assert lightgbm.expires_on == LAST_ACCEPTED_DAY
    assert lightgbm.decision_record == LIGHTGBM_DECISION_RECORD

    assert pillow.package == "pillow"
    assert pillow.version == "13.0.0"
    assert pillow.vulnerability_ids == frozenset({"CVE-2026-137940", "GHSA-rr9w-vmjp-9cg9"})
    assert pillow.expires_on == LAST_ACCEPTED_DAY
    assert pillow.decision_record == PILLOW_DECISION_RECORD

    for risk in pip_audit_gate.ACCEPTED_RISKS:
        assert (ROOT / risk.decision_record).is_file()


@pytest.mark.parametrize(
    ("record_path", "specific"),
    [
        (
            LIGHTGBM_DECISION_RECORD,
            ("lightgbm", "4.7.0", "CVE-2026-92786", "GHSA-fhjh-xqqj-cjf5", "load_model_artifact"),
        ),
        (
            PILLOW_DECISION_RECORD,
            ("pillow", "13.0.0", "CVE-2026-137940", "GHSA-rr9w-vmjp-9cg9", "ImageMath"),
        ),
    ],
    ids=["lightgbm", "pillow"],
)
def test_pip_audit_decision_record_states_scope_expiry_and_limits(
    record_path: str, specific: tuple[str, ...]
) -> None:
    record = (ROOT / record_path).read_text(encoding="utf-8")
    for required in (
        "蔡尚志",
        "2026-12-22",
        "2027-01-05",
        "已知缺口",
        "到期處理",
        "不得自行延長",
        "非數位簽署",
        "不構成正式環境 GO",
        *specific,
    ):
        assert required in record, required
    readme = (ROOT / record_path).parent.joinpath("README.md").read_text(encoding="utf-8")
    assert Path(record_path).name in readme


@pytest.mark.parametrize("today", [BEFORE_EXPIRY, LAST_ACCEPTED_DAY])
def test_pip_audit_passes_the_accepted_lightgbm_finding_and_says_so(today: date) -> None:
    outcome = _report(_lightgbm_entry())
    assert outcome.has_report
    code, verdict = pip_audit_gate.evaluate(outcome, today=today)
    assert code == pip_audit_gate.EXIT_OK
    assert "PASS WITH ACCEPTED RISK" in verdict
    assert "lightgbm 4.7.0 (CVE-2026-92786)" in verdict
    assert "accepted until 2027-01-05 (Asia/Taipei)" in verdict
    assert LIGHTGBM_DECISION_RECORD in verdict
    assert "2 dependencies audited" in verdict


@pytest.mark.parametrize(
    "entry",
    [
        _lightgbm_entry(vuln_id="GHSA-fhjh-xqqj-cjf5", aliases=["CVE-2026-92786"]),
        _lightgbm_entry(name="LightGBM"),
        _lightgbm_entry(name="LIGHTGBM", vuln_id="PYSEC-2026-9999", aliases=["CVE-2026-92786"]),
    ],
    ids=["ghsa-primary-id", "pep503-case", "matched-by-alias"],
)
def test_pip_audit_matches_the_accepted_finding_by_id_or_alias_and_normalized_name(
    entry: dict[str, Any],
) -> None:
    code, verdict = pip_audit_gate.evaluate(_report(entry), today=BEFORE_EXPIRY)
    assert code == pip_audit_gate.EXIT_OK
    assert "PASS WITH ACCEPTED RISK" in verdict


def test_pip_audit_blocks_the_accepted_finding_after_expiry() -> None:
    code, verdict = pip_audit_gate.evaluate(_report(_lightgbm_entry()), today=DAY_AFTER_EXPIRY)
    assert code == pip_audit_gate.EXIT_VULNERABLE
    assert "VULNERABILITIES FOUND" in verdict
    assert "lightgbm 4.7.0 (CVE-2026-92786)" in verdict
    assert "risk acceptance expired after 2027-01-05" in verdict
    assert "PASS" not in verdict


@pytest.mark.parametrize(
    "entry",
    [
        _lightgbm_entry(version="4.7.1"),
        _lightgbm_entry(version="4.6.0"),
        _lightgbm_entry(version="4.7"),
        _lightgbm_entry(vuln_id="CVE-2026-00001", aliases=[]),
        _lightgbm_entry(vuln_id="PYSEC-2026-0001", aliases=["GHSA-aaaa-bbbb-cccc"]),
        _lightgbm_entry(name="lightgbm-extra"),
        _lightgbm_entry(name="xgboost", version="4.7.0"),
    ],
    ids=[
        "newer-version",
        "older-version",
        "non-exact-version",
        "other-cve",
        "other-advisory-and-alias",
        "other-package",
        "same-cve-other-package",
    ],
)
def test_pip_audit_blocks_findings_outside_the_accepted_scope(entry: dict[str, Any]) -> None:
    code, verdict = pip_audit_gate.evaluate(_report(entry), today=BEFORE_EXPIRY)
    assert code == pip_audit_gate.EXIT_VULNERABLE
    assert "VULNERABILITIES FOUND" in verdict
    assert "PASS" not in verdict
    assert "accepted until" not in verdict


def test_pip_audit_accepted_finding_does_not_let_another_finding_through() -> None:
    outcome = _report(_lightgbm_entry(), _other_finding_entry())
    code, verdict = pip_audit_gate.evaluate(outcome, today=BEFORE_EXPIRY)
    assert code == pip_audit_gate.EXIT_VULNERABLE
    assert "VULNERABILITIES FOUND" in verdict
    assert "requests 2.0.0 (CVE-2026-00002)" in verdict
    assert "An accepted risk does not let other findings through" in verdict
    assert "lightgbm 4.7.0 (CVE-2026-92786) accepted until 2027-01-05" in verdict
    assert "PASS" not in verdict


# --- pillow 13.0.0 / CVE-2026-137940: same match, expiry and failure rules ---


@pytest.mark.parametrize("today", [BEFORE_EXPIRY, LAST_ACCEPTED_DAY])
def test_pip_audit_passes_the_accepted_pillow_finding_and_says_so(today: date) -> None:
    code, verdict = pip_audit_gate.evaluate(_report(_pillow_entry()), today=today)
    assert code == pip_audit_gate.EXIT_OK
    assert "PASS WITH ACCEPTED RISK" in verdict
    assert "pillow 13.0.0 (CVE-2026-137940) accepted until 2027-01-05 (Asia/Taipei)" in verdict
    assert PILLOW_DECISION_RECORD in verdict
    assert LIGHTGBM_DECISION_RECORD not in verdict


def test_pip_audit_passes_both_accepted_findings_together_and_lists_each() -> None:
    code, verdict = pip_audit_gate.evaluate(
        _report(_lightgbm_entry(), _pillow_entry()), today=BEFORE_EXPIRY
    )
    assert code == pip_audit_gate.EXIT_OK
    assert "PASS WITH ACCEPTED RISK" in verdict
    assert "3 dependencies audited" in verdict
    assert "lightgbm 4.7.0 (CVE-2026-92786) accepted until 2027-01-05" in verdict
    assert "pillow 13.0.0 (CVE-2026-137940) accepted until 2027-01-05" in verdict
    assert LIGHTGBM_DECISION_RECORD in verdict
    assert PILLOW_DECISION_RECORD in verdict


@pytest.mark.parametrize(
    "entry",
    [
        _pillow_entry(vuln_id="GHSA-rr9w-vmjp-9cg9", aliases=["CVE-2026-137940"]),
        _pillow_entry(name="Pillow"),
        _pillow_entry(name="PILLOW", vuln_id="PYSEC-2026-8888", aliases=["CVE-2026-137940"]),
    ],
    ids=["ghsa-primary-id", "pep503-case", "matched-by-alias"],
)
def test_pip_audit_matches_the_accepted_pillow_finding_by_id_or_alias(
    entry: dict[str, Any],
) -> None:
    code, verdict = pip_audit_gate.evaluate(_report(entry), today=BEFORE_EXPIRY)
    assert code == pip_audit_gate.EXIT_OK
    assert "PASS WITH ACCEPTED RISK" in verdict


def test_pip_audit_blocks_the_accepted_pillow_finding_after_expiry() -> None:
    code, verdict = pip_audit_gate.evaluate(_report(_pillow_entry()), today=DAY_AFTER_EXPIRY)
    assert code == pip_audit_gate.EXIT_VULNERABLE
    assert "pillow 13.0.0 (CVE-2026-137940)" in verdict
    assert "risk acceptance expired after 2027-01-05" in verdict
    assert "PASS" not in verdict


def test_pip_audit_blocks_both_accepted_findings_after_expiry() -> None:
    code, verdict = pip_audit_gate.evaluate(
        _report(_lightgbm_entry(), _pillow_entry()), today=DAY_AFTER_EXPIRY
    )
    assert code == pip_audit_gate.EXIT_VULNERABLE
    assert verdict.count("risk acceptance expired after 2027-01-05") == 2
    assert "PASS" not in verdict


@pytest.mark.parametrize(
    "entry",
    [
        _pillow_entry(version="13.0.1"),
        _pillow_entry(version="12.2.0"),
        _pillow_entry(version="13.0"),
        _pillow_entry(vuln_id="CVE-2026-00003", aliases=[]),
        _pillow_entry(vuln_id="PYSEC-2026-0003", aliases=["GHSA-aaaa-bbbb-dddd"]),
        _pillow_entry(name="pillow-heif"),
        _pillow_entry(name="pillow-simd"),
        _pillow_entry(name="matplotlib", version="13.0.0"),
        _lightgbm_entry(vuln_id="CVE-2026-137940", aliases=["GHSA-rr9w-vmjp-9cg9"]),
        _pillow_entry(vuln_id="CVE-2026-92786", aliases=["GHSA-fhjh-xqqj-cjf5"]),
    ],
    ids=[
        "newer-version",
        "older-version",
        "non-exact-version",
        "other-cve",
        "other-advisory-and-alias",
        "other-package-heif",
        "other-package-simd",
        "same-cve-other-package",
        "pillow-cve-on-lightgbm",
        "lightgbm-cve-on-pillow",
    ],
)
def test_pip_audit_blocks_pillow_findings_outside_the_accepted_scope(
    entry: dict[str, Any],
) -> None:
    code, verdict = pip_audit_gate.evaluate(_report(entry), today=BEFORE_EXPIRY)
    assert code == pip_audit_gate.EXIT_VULNERABLE
    assert "VULNERABILITIES FOUND" in verdict
    assert "PASS" not in verdict
    assert "accepted until" not in verdict


def test_pip_audit_both_accepted_findings_do_not_let_a_third_through() -> None:
    outcome = _report(_lightgbm_entry(), _pillow_entry(), _other_finding_entry())
    code, verdict = pip_audit_gate.evaluate(outcome, today=BEFORE_EXPIRY)
    assert code == pip_audit_gate.EXIT_VULNERABLE
    assert "requests 2.0.0 (CVE-2026-00002)" in verdict
    assert "An accepted risk does not let other findings through" in verdict
    assert "lightgbm 4.7.0 (CVE-2026-92786) accepted until 2027-01-05" in verdict
    assert "pillow 13.0.0 (CVE-2026-137940) accepted until 2027-01-05" in verdict
    assert "PASS" not in verdict


def test_pip_audit_accepted_pillow_finding_does_not_pass_an_incomplete_report() -> None:
    payload = json.dumps(
        {
            "dependencies": [
                _pillow_entry(),
                {"name": "oday-plus", "skip_reason": "editable install"},
            ],
            "fixes": [],
        }
    )
    outcome = pip_audit_gate.classify_pip_audit_output(payload, "")
    assert not outcome.has_report
    code, verdict = pip_audit_gate.evaluate(outcome, today=BEFORE_EXPIRY)
    assert code == pip_audit_gate.EXIT_AUDIT_UNAVAILABLE
    assert "AUDIT UNAVAILABLE" in verdict
    assert "accepted until" not in verdict


def test_pip_audit_accepted_finding_does_not_pass_an_incomplete_report() -> None:
    payload = json.dumps(
        {
            "dependencies": [
                _lightgbm_entry(),
                {"name": "oday-plus", "skip_reason": "editable install"},
            ],
            "fixes": [],
        }
    )
    outcome = pip_audit_gate.classify_pip_audit_output(payload, "")
    assert not outcome.has_report
    code, verdict = pip_audit_gate.evaluate(outcome, today=BEFORE_EXPIRY)
    assert code == pip_audit_gate.EXIT_AUDIT_UNAVAILABLE
    assert "AUDIT UNAVAILABLE" in verdict
    assert "lightgbm 4.7.0 (CVE-2026-92786)" in verdict


def test_pip_audit_accepted_risk_does_not_pass_an_unavailable_audit() -> None:
    outcome = pip_audit_gate.classify_pip_audit_output(
        "", "pip-audit: error: 503 Service Unavailable"
    )
    code, verdict = pip_audit_gate.evaluate(outcome, today=BEFORE_EXPIRY)
    assert code == pip_audit_gate.EXIT_AUDIT_UNAVAILABLE
    assert "accepted until" not in verdict


def test_pip_audit_defaults_the_expiry_date_to_today_in_taipei(monkeypatch) -> None:
    monkeypatch.setattr(pip_audit_gate, "taipei_today", lambda: DAY_AFTER_EXPIRY)
    code, verdict = pip_audit_gate.evaluate(_report(_lightgbm_entry()))
    assert code == pip_audit_gate.EXIT_VULNERABLE
    assert "risk acceptance expired" in verdict

    monkeypatch.setattr(pip_audit_gate, "taipei_today", lambda: LAST_ACCEPTED_DAY)
    code, verdict = pip_audit_gate.evaluate(_report(_lightgbm_entry()))
    assert code == pip_audit_gate.EXIT_OK


def test_pip_audit_cli_prints_the_accepted_risk_on_stdout_when_passing(monkeypatch, capsys) -> None:
    outcome = _report(_lightgbm_entry())
    monkeypatch.setattr(pip_audit_gate, "audit_with_retry", lambda **_: outcome)
    monkeypatch.setattr(pip_audit_gate, "taipei_today", lambda: BEFORE_EXPIRY)
    monkeypatch.setattr(sys, "argv", ["pip_audit_gate.py"])
    assert pip_audit_gate.main() == pip_audit_gate.EXIT_OK
    out = capsys.readouterr().out
    assert "PASS WITH ACCEPTED RISK" in out
    assert "lightgbm 4.7.0 (CVE-2026-92786) accepted until 2027-01-05 (Asia/Taipei)" in out
