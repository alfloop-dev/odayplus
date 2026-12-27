#!/usr/bin/env python3
"""Regression tests for the unified Product E2E bootstrap contract.

Verifies:
1. Unified bootstrap script exists, is executable, and locks Node, Python, Chromium,
   and OS dependencies.
2. Chromium prerequisite checker fails closed with actionable remediation when
   Node, npm, Playwright, or Chromium host shared libraries are missing.
3. run_product_e2e.sh invokes preflight before starting Docker services or writing raw receipts.
4. Makefile and CI workflow adhere to the single bootstrap contract.
"""

from __future__ import annotations

import os
import subprocess
import sys
import threading
import time
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
import yaml

from delivery_toolchain.e2e.check_chromium_prerequisites import (
    check_chromium_prerequisites,
    main,
)
from tests.support.intake_score_synthetic import _wait_for_browser_or_worker_failure

REPO_ROOT = Path(__file__).resolve().parents[2]
BOOTSTRAP_SCRIPT = REPO_ROOT / "delivery_toolchain" / "e2e" / "bootstrap_product_e2e.sh"
CHECK_SCRIPT = REPO_ROOT / "delivery_toolchain" / "e2e" / "check_chromium_prerequisites.py"
RUNNER_SCRIPT = REPO_ROOT / "delivery_toolchain" / "e2e" / "run_product_e2e.sh"
MAKEFILE_PATH = REPO_ROOT / "Makefile"
CI_WORKFLOW_PATH = REPO_ROOT / ".github" / "workflows" / "ci.yml"


def test_bootstrap_script_exists_and_executable() -> None:
    assert BOOTSTRAP_SCRIPT.is_file(), f"Missing bootstrap script: {BOOTSTRAP_SCRIPT}"
    assert os.access(BOOTSTRAP_SCRIPT, os.X_OK), f"Bootstrap script is not executable: {BOOTSTRAP_SCRIPT}"

    content = BOOTSTRAP_SCRIPT.read_text(encoding="utf-8")
    assert "set -euo pipefail" in content
    assert "uv sync --frozen" in content
    assert "npm ci" in content
    assert "npx playwright install --with-deps chromium" in content
    assert "check_chromium_prerequisites.py" in content


def test_prerequisites_check_script_exists_and_executable() -> None:
    assert CHECK_SCRIPT.is_file(), f"Missing check script: {CHECK_SCRIPT}"
    assert os.access(CHECK_SCRIPT, os.X_OK), f"Check script is not executable: {CHECK_SCRIPT}"


def test_prerequisites_check_passes_in_ready_env() -> None:
    mock_result = MagicMock(returncode=0, stdout="", stderr="")
    with patch("shutil.which", side_effect=lambda cmd: f"/usr/bin/{cmd}"):
        with patch("subprocess.run", return_value=mock_result) as mock_run:
            ok, message = check_chromium_prerequisites(REPO_ROOT)
            assert ok is True, f"Prerequisites check failed unexpectedly: {message}"
            assert "Chromium browser and Playwright dependencies verified successfully." in message
            mock_run.assert_called_once()


def test_prerequisites_fail_closed_when_node_missing() -> None:
    with patch("shutil.which", return_value=None):
        ok, message = check_chromium_prerequisites(REPO_ROOT)
        assert ok is False
        assert "Node.js ('node') executable is not installed" in message
        assert "make product-e2e-bootstrap" in message


def test_prerequisites_fail_closed_when_npm_missing() -> None:
    def fake_which(cmd: str) -> str | None:
        if cmd == "node":
            return "/usr/bin/node"
        return None

    with patch("shutil.which", side_effect=fake_which):
        ok, message = check_chromium_prerequisites(REPO_ROOT)
        assert ok is False
        assert "npm executable is not installed" in message
        assert "make product-e2e-bootstrap" in message


def test_prerequisites_fail_closed_on_missing_host_dependencies() -> None:
    mock_result = MagicMock(
        returncode=1,
        stdout="",
        stderr="error while loading shared libraries: libnspr4.so: cannot open shared object file",
    )
    with patch("shutil.which", return_value="/usr/bin/node"):
        with patch("subprocess.run", return_value=mock_result):
            ok, message = check_chromium_prerequisites(REPO_ROOT)
            assert ok is False
            assert "Chromium browser or host system dependencies check failed" in message
            assert "libnspr4.so" in message
            assert "make product-e2e-bootstrap" in message
            assert "npx playwright install --with-deps chromium" in message


def test_runner_executes_preflight_before_services_and_receipts() -> None:
    runner_content = RUNNER_SCRIPT.read_text(encoding="utf-8")

    preflight_pos = runner_content.find("check_chromium_prerequisites.py")
    assert preflight_pos != -1, "check_chromium_prerequisites.py not called in run_product_e2e.sh"

    compose_up_pos = runner_content.find("up -d --build")
    assert compose_up_pos != -1, "compose up not found in run_product_e2e.sh"
    assert preflight_pos < compose_up_pos, "Preflight check must run before docker compose up"

    playwright_record_pos = runner_content.find("record_playwright_results.py")
    assert playwright_record_pos != -1, "record_playwright_results.py not found in run_product_e2e.sh"
    assert preflight_pos < playwright_record_pos, "Preflight check must run before record_playwright_results.py"

    receipt_gen_pos = runner_content.find("generate_product_e2e_receipt.py")
    assert receipt_gen_pos != -1, "generate_product_e2e_receipt.py not found in run_product_e2e.sh"
    assert preflight_pos < receipt_gen_pos, "Preflight check must run before generate_product_e2e_receipt.py"


def test_makefile_has_product_e2e_bootstrap_target() -> None:
    makefile_content = MAKEFILE_PATH.read_text(encoding="utf-8")
    assert "product-e2e-bootstrap:" in makefile_content
    assert "delivery_toolchain/e2e/bootstrap_product_e2e.sh" in makefile_content


def test_ci_workflow_uses_unified_bootstrap_target() -> None:
    ci_content = CI_WORKFLOW_PATH.read_text(encoding="utf-8")
    ci_yaml = yaml.safe_load(ci_content)

    jobs = ci_yaml.get("jobs", {})
    assert "product-e2e-gate" in jobs, "product-e2e-gate job must exist in ci.yml"

    for lane in ("product-e2e-acceptance", "product-e2e-supplemental"):
        assert lane in jobs["product-e2e-gate"]["needs"], f"product-e2e-gate must await {lane}"
        steps = jobs[lane].get("steps", [])
        install_step = next((s for s in steps if s.get("name") == "Install product E2E dependencies"), None)
        assert install_step is not None, f"Install product E2E dependencies step must exist in {lane}"
        assert install_step.get("run") == "make product-e2e-bootstrap"


def test_store_visual_checks_and_business_runner_are_required_after_bootstrap() -> None:
    jobs = yaml.safe_load(CI_WORKFLOW_PATH.read_text(encoding="utf-8"))["jobs"]
    # Separate lanes: a visual regression no longer hides the business result,
    # and the required check refuses unless both lanes succeed.
    assert {"product-e2e-acceptance", "product-e2e-supplemental"} <= set(jobs["product-e2e-gate"]["needs"])
    business_steps = jobs["product-e2e-acceptance"]["steps"]
    business_names = [step.get("name") for step in business_steps]
    business = business_names.index("Run product E2E dev merge gate")
    assert business_names.index("Install product E2E dependencies") < business
    assert business_steps[business]["run"] == "make product-e2e-gate"
    assert "if" not in business_steps[business]
    assert not business_steps[business].get("continue-on-error", False)

    steps = jobs["product-e2e-supplemental"]["steps"]
    names = [step.get("name") for step in steps]
    visual = names.index("Verify Store Ops Package 10 geometry and accessibility")
    assert names.index("Install product E2E dependencies") < visual

    config = "tests/visual/operator-store-ops-parity.config.ts"
    assert steps[visual]["run"] == (
        f"npx playwright test --config {config} "
        '--output "$RUNNER_TEMP/product-e2e-supplemental/geometry45/test-results" '
        "--reporter=list,json,html"
    )
    assert "if" not in steps[visual]
    assert not steps[visual].get("continue-on-error", False)
    assert (REPO_ROOT / config).is_file()
    assert (REPO_ROOT / "tests/visual/operator-store-ops-parity.spec.ts").is_file()
    assert not (REPO_ROOT / "tests/e2e/operator-store-ops-parity.spec.ts").exists()


def test_main_succeeds_when_prerequisites_met() -> None:
    with patch("sys.argv", ["check_chromium_prerequisites.py", "--quiet"]):
        with patch(
            "delivery_toolchain.e2e.check_chromium_prerequisites.check_chromium_prerequisites",
            return_value=(True, "all good"),
        ):
            assert main() == 0


def test_main_fails_when_prerequisites_missing() -> None:
    with patch("sys.argv", ["check_chromium_prerequisites.py", "--quiet"]):
        with patch(
            "delivery_toolchain.e2e.check_chromium_prerequisites.check_chromium_prerequisites",
            return_value=(False, "missing libs"),
        ):
            assert main() == 1


def test_wait_for_browser_terminates_on_worker_failure() -> None:
    browser = subprocess.Popen(
        [sys.executable, "-c", "import time; time.sleep(60)"],
        start_new_session=True,
    )
    worker_failed = threading.Event()
    worker_thread = threading.Thread(target=lambda: (time.sleep(0.15), worker_failed.set()), daemon=True)
    worker_thread.start()
    try:
        started = time.monotonic()
        reason = _wait_for_browser_or_worker_failure(browser, worker_thread, worker_failed, timeout=30, poll_interval=0.05)
        elapsed = time.monotonic() - started
        assert reason == "worker_failed"
        assert browser.poll() is not None
        assert elapsed < 5.0
    finally:
        if browser.poll() is None:
            browser.kill()
            browser.wait(timeout=5)
        worker_thread.join(timeout=5)


def test_wait_for_browser_detects_unexpected_worker_exit() -> None:
    browser = subprocess.Popen(
        [sys.executable, "-c", "import time; time.sleep(60)"],
        start_new_session=True,
    )
    worker_failed = threading.Event()
    recorded: list[tuple[str, str, str]] = []
    worker_thread = threading.Thread(target=lambda: None, daemon=True)
    worker_thread.start()
    worker_thread.join(timeout=5)
    try:
        reason = _wait_for_browser_or_worker_failure(
            browser,
            worker_thread,
            worker_failed,
            timeout=30,
            on_unexpected_exit=lambda kind, stage, detail: recorded.append((kind, stage, detail)),
            poll_interval=0.05,
        )
        assert reason == "worker_exited_unexpectedly"
        assert browser.poll() is not None
        assert len(recorded) == 1
        assert recorded[0][0] == "worker_exited_unexpectedly"
        assert recorded[0][1] == "worker_thread"
    finally:
        if browser.poll() is None:
            browser.kill()
            browser.wait(timeout=5)


def test_wait_for_browser_detects_server_exit() -> None:
    browser = subprocess.Popen(
        [sys.executable, "-c", "import time; time.sleep(60)"],
        start_new_session=True,
    )
    dead_server = subprocess.Popen([sys.executable, "-c", "raise SystemExit(7)"])
    dead_server.wait(timeout=5)
    worker_failed = threading.Event()
    stop = threading.Event()
    worker_thread = threading.Thread(target=stop.wait, daemon=True)
    worker_thread.start()
    recorded: list[tuple[str, str, str]] = []
    try:
        reason = _wait_for_browser_or_worker_failure(
            browser,
            worker_thread,
            worker_failed,
            timeout=30,
            servers=(("api", dead_server),),
            on_unexpected_exit=lambda kind, stage, detail: recorded.append((kind, stage, detail)),
            poll_interval=0.05,
        )
        assert reason == "server_exited_unexpectedly"
        assert browser.poll() is not None
        assert len(recorded) == 1
        assert recorded[0][0] == "server_exited_unexpectedly"
        assert recorded[0][1] == "server:api"
        assert "7" in recorded[0][2]
    finally:
        stop.set()
        worker_thread.join(timeout=5)
        if browser.poll() is None:
            browser.kill()
            browser.wait(timeout=5)


def test_wait_for_browser_returns_on_normal_exit_and_enforces_timeout() -> None:
    ok_browser = subprocess.Popen([sys.executable, "-c", "pass"])
    worker_failed = threading.Event()
    stop = threading.Event()
    worker_thread = threading.Thread(target=stop.wait, daemon=True)
    worker_thread.start()
    hanging = subprocess.Popen(
        [sys.executable, "-c", "import time; time.sleep(60)"],
        start_new_session=True,
    )
    try:
        assert _wait_for_browser_or_worker_failure(ok_browser, worker_thread, worker_failed, timeout=30, poll_interval=0.05) == "browser_exited"
        assert ok_browser.returncode == 0
        with pytest.raises(subprocess.TimeoutExpired):
            _wait_for_browser_or_worker_failure(hanging, worker_thread, worker_failed, timeout=0.2, poll_interval=0.05)
        assert hanging.poll() is not None
    finally:
        stop.set()
        worker_thread.join(timeout=5)
        if hanging.poll() is None:
            hanging.kill()
            hanging.wait(timeout=5)


def test_runner_preserves_full_packet_flags_and_wires_diagnostics() -> None:
    runner_content = RUNNER_SCRIPT.read_text(encoding="utf-8")
    for flag in ("--workers=1", "--retries=0", "--trace=retain-on-failure", "--project=chromium", "--reporter=json"):
        assert flag in runner_content, f"Missing required Playwright flag: {flag}"
    assert "ODP_NATIVE_WORKER_FAILURE_FILE" in runner_content
    assert 'rm -f "$NATIVE_WORKER_FAILURE_FILE"' in runner_content
    assert "score-postgres-tail.log" in runner_content
    spec_lines = [line.strip() for line in runner_content.splitlines() if line.strip().startswith("tests/e2e/") and line.strip().endswith(".spec.ts")]
    assert len(spec_lines) == 18, f"Expected 18 canonical specs, found {len(spec_lines)}"


def test_intake_score_pg_helper_observes_requestfailed_without_retrying() -> None:
    helper = (REPO_ROOT / "tests" / "e2e" / "_intakeScorePg.ts").read_text(encoding="utf-8")
    assert "export function observeGet(" in helper
    assert 'page.on("requestfailed", onRequestFailed)' in helper
    assert 'page.on("response", onResponse)' in helper
    assert "issuedAfterReload.has(request)" in helper
    assert "openPgScenario.inbox" in helper
    assert "openPgScenario.intake" in helper
    assert "openNativeIntakeList" in helper
    assert "submitNativeURL.detail" in helper
    assert "await observed.response.json()" in helper
    assert "toContain(scenario.intake_id)" in helper
    assert "page.waitForResponse" in helper  # still used for POST waits
    assert "waitForResponse((candidate) => candidate.request().method() === \"GET\"" not in helper
    assert "waitForResponse((response) => response.request().method() === \"GET\"" not in helper


