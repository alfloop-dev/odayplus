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

import json
import os
import shutil
import subprocess
import sys
import threading
import time
from datetime import UTC, datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
import yaml

from delivery_toolchain.e2e.check_chromium_prerequisites import (
    check_chromium_prerequisites,
    main,
)
from delivery_toolchain.e2e.product_e2e_receipt import (
    PRODUCT_ENVIRONMENT,
    PRODUCT_RUNNER_STAGES,
)
from tests.support.intake_score_synthetic import (
    _wait_for_browser_or_worker_failure,
    write_native_verification_result,
)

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
    # The supervisor comes first in the file; what matters is the order of the stages.
    _, runner_content = RUNNER_SCRIPT.read_text(encoding="utf-8").split("# From here on: the stages", 1)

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


_RECONCILED = {
    "web_mode": "production", "browser_returncode": 0, "worker_errors": [],
    "confirmed_intake_id": "intake-1", "resolved_listing_id": "listing-1",
    "new_url_manual_admissions": [{"job_id": "job-url", "intake_id": "intake-1", "delivery_generation": 1}],
    "pure_manual_admissions": [{"job_id": "job-manual", "intake_id": "intake-2"}],
    "new_url_parser_admissions": [{"job_id": "job-parser", "intake_id": "intake-1", "parser_run_id": "run-1"}],
    "new_url_matches": [{"match_case_id": "case-1", "intake_id": "intake-1", "outcome": "NEW", "reason": "private text"}],
    "initial_assignment": {"actor_id": "private-actor"}, "private_artifacts": "/private/path",
}
_RUN_ENVIRONMENT = {
    "ODP_E2E_RUN_ID": "@run", "ODP_E2E_TESTED_SOURCE_SHA": "@source", "ODP_E2E_TESTED_TREE_SHA": "@tree"}


def _write_result(path: Path, **changes: object) -> dict:
    write_native_verification_result(
        {**_RECONCILED, **changes}, profile="URL_MANUAL", destination=path, environ=_RUN_ENVIRONMENT)
    return json.loads(path.read_text(encoding="utf-8"))


def test_native_result_carries_only_allow_listed_reconciled_fields(tmp_path: Path) -> None:
    result = _write_result(tmp_path / "result.json")
    assert result == {
        "run_id": "@run", "source": {"commit_sha": "@source", "tree_sha": "@tree"},
        "profile": "URL_MANUAL", "web_mode": "production", "browser_returncode": 0, "worker_errors": [],
        "confirmed_intake_id": "intake-1", "resolved_listing_id": "listing-1",
        "new_url_manual_admissions": [{"job_id": "job-url", "intake_id": "intake-1"}],
        "pure_manual_admissions": [{"job_id": "job-manual", "intake_id": "intake-2"}],
        "new_url_parser_admissions": [{"job_id": "job-parser", "intake_id": "intake-1", "parser_run_id": "run-1"}],
        "new_url_matches": [{"match_case_id": "case-1", "intake_id": "intake-1", "outcome": "NEW"}],
    }


@pytest.mark.parametrize("changes", [
    {"pure_manual_admissions": []}, {"new_url_matches": [{"reason": "no identifier"}]},
    {"confirmed_intake_id": None}, {"worker_errors": ["RuntimeError"]},
])
def test_native_result_is_not_written_when_reconciliation_is_incomplete(tmp_path: Path, changes: dict) -> None:
    with pytest.raises(AssertionError):
        _write_result(tmp_path / "result.json", **changes)
    assert list(tmp_path.iterdir()) == []


# Runs the original runner; only docker, the browser phase and the scripts owned
# by other steps are replaced. The recorder stand-in keeps what it was handed.
_NATIVE_STAND_IN = """
import json, os, sys
from pathlib import Path
plan = json.loads(Path(os.environ["PLAN_FILE"]).read_text())
if plan["unrecorded"]:
    record = Path(os.environ["ODP_E2E_RUN_DIR"], "stages")
    record.mkdir()  # no stage can append its exit to this
    if plan["unrecorded"] == "first":
        (record / "until-the-next-python").touch()
if plan["playwright"] is not None:
    Path(os.environ["ODP_E2E_PLAYWRIGHT_EXIT_FILE"]).write_text(f"{plan['playwright']}\\n")
if plan["worker_failure"]:
    Path(os.environ["ODP_NATIVE_WORKER_FAILURE_FILE"]).write_text(json.dumps(plan["worker_failure"]))
if plan["result"] is not None:
    text = json.dumps(plan["result"])
    for mark, name in (("@run", "ODP_E2E_RUN_ID"), ("@source", "ODP_E2E_TESTED_SOURCE_SHA"), ("@tree", "ODP_E2E_TESTED_TREE_SHA")):
        text = text.replace(mark, os.environ[name])
    Path(os.environ["ODP_NATIVE_VERIFICATION_RESULT_FILE"]).write_text(text)
sys.exit(plan["native"])
"""
_RECORDER_STAND_IN = """
import json, os, sys
from pathlib import Path
Path(sys.argv[sys.argv.index("--output") + 1]).write_text("browser results of this run")
Path(os.environ["RECORDER_SAW"]).write_text(Path(os.environ["ODP_E2E_NATIVE_VERIFICATION_FILE"]).read_text())
sys.exit(json.loads(Path(os.environ["PLAN_FILE"]).read_text())["recorder"])
"""
# Stands in for both uses: the Python stage is run as a program, and the last step
# of the runner imports ``generate_receipt`` to seal what it has observed.
_GENERATOR_STAND_IN = """
import json, os, signal, sys, time
from pathlib import Path
plan = json.loads(Path(os.environ["PLAN_FILE"]).read_text())
pid = int(os.environ["ODP_CALLER_PID"])


def generate_receipt(root, *, output_path, runner_completion):
    assert root == Path.cwd()
    output_path.write_text(json.dumps(runner_completion))
    if plan["receipt"] == "runner stopped":
        os.kill(pid, getattr(signal, "SIG" + os.environ["STOP_SIGNAL"]))
    if plan["receipt"] == "writer killed":
        os.kill(os.getpid(), signal.SIGKILL)
    if plan["receipt"] == "writer raises":
        raise OSError("no space left")
    refused = plan["receipt"] == 1
    return {"validation_errors": ["refused packet"] * refused, "exit_code": int(refused)}


if __name__ == "__main__":
    Path(os.environ["PYTEST_SAW"]).write_text(sys.argv[sys.argv.index("--run-id") + 1])
    Path(sys.argv[sys.argv.index("--output") + 1]).write_text("python results of this run")
    if plan["pytest"] == "wait":
        while not Path(os.environ["PLAN_FILE"]).with_name("go-on").exists():
            time.sleep(0.05)
        sys.exit(0)
    if plan["pytest"] == "stages killed":
        os.kill(pid, signal.SIGKILL)
        time.sleep(30)
    if plan["pytest"] == "runner stopped":
        os.kill(int(os.environ["ODP_CALLER_PARENT"]), getattr(signal, "SIG" + os.environ["STOP_SIGNAL"]))
        time.sleep(30)
    sys.exit(plan["pytest"])
"""
# Every command of the runner that is a shell function here goes through this. Once
# the stages are over, the one that matches FAULT_AT ends as FAULT says.
_FAULT = """() {
  if [[ -e "$PYTEST_SAW" && -n "${FAULT_AT:-}" && "$*" == $FAULT_AT ]]; then
    case "$FAULT" in
      stop) kill -"$STOP_SIGNAL" $$; "${@:2}";;
      *) return "$FAULT";;
    esac
  else
    "${@:2}"
  fi
}"""

# Stops the supervisor before its first command that reads STOP_BEFORE, or before its
# STOP_AFTER_WAITth command after the final ``wait``, in which it has just taken over
# the result of the stages. With IN_STAGES the command is one of the stages, and the
# signal goes to them ("themselves") or to their supervisor ("parent").
_STOP_AT_A_COMMAND = """
if [[ "$0" == */run_product_e2e.sh && "$*" == --stages ]]; then
  [[ -z "$NO_PAYLOAD" ]] || mkdir "$ODP_E2E_RUN_DIR/playwright-payload.json"
fi
if [[ "$0" == */run_product_e2e.sh && "$*" == "${IN_STAGES:+--stages}" ]]; then
  target=$$
  [[ "$IN_STAGES" != parent ]] || target=$PPID
  handed_over=0
  before_each_command() {
    if [[ -n "$STOP_BEFORE" ]]; then
      if [[ "$1" == "$STOP_BEFORE" ]]; then STOP_BEFORE=""; echo "stopped before: $1" >&2; kill -"$STOP_SIGNAL" "$target"; fi
    elif [[ "$handed_over" -gt 0 ]]; then
      if [[ "$handed_over" -eq "$STOP_AFTER_WAIT" ]]; then echo "stopped before: $1" >&2; kill -"$STOP_SIGNAL" $$; fi
      handed_over=$((handed_over + 1))
    elif [[ "$1" == 'wait "$stages_pid"' ]] && ! kill -0 "$stages_pid" 2>/dev/null; then
      handed_over=1
    fi
  }
  set -T
  trap '[[ "$BASH_SUBSHELL" -ne 0 || "${FUNCNAME[0]:-}" == before_each_command ]] || before_each_command "$BASH_COMMAND"' DEBUG
fi
"""

# The last step replaces the runner itself, which no shell function can stand in for.
_PUBLISHING_STAND_IN = """#!/usr/bin/env bash
if [[ "$*" == *PRODUCT_E2E_EXECUTION_RECEIPT* ]]; then
  case "$PUBLISH" in
    stop) for signal in INT TERM HUP; do kill -"$signal" $$; done;;
    wait) echo $$ >"$PLAN_FILE.renaming"; for _ in {1..400}; do [[ -e "$PLAN_FILE.go-on" ]] && break; sleep 0.05; done;;
    ?*) exit "$PUBLISH";;
  esac
fi
exec "$REAL_MV" "$@"
"""


@pytest.fixture
def run_original_runner(tmp_path: Path):
    checkout = tmp_path / "checkout"
    scripts = checkout / "delivery_toolchain" / "e2e"
    scripts.mkdir(parents=True)
    shutil.copy2(RUNNER_SCRIPT, scripts / "run_product_e2e.sh")
    for name in ("seed_product_e2e_data", "check_chromium_prerequisites"):
        (scripts / f"{name}.py").write_text("")
    shutil.copy2(REPO_ROOT / "delivery_toolchain/e2e/product_e2e_receipt.py", scripts)
    (scripts / "generate_product_e2e_receipt.py").write_text(_GENERATOR_STAND_IN)
    # The checked-in receipt of an earlier green run.
    receipt = checkout / "docs" / "evidence" / "e2e" / "PRODUCT_E2E_EXECUTION_RECEIPT.json"
    receipt.parent.mkdir(parents=True)
    receipt.write_text('{"status": "passed"}')
    (scripts / "record_playwright_results.py").write_text(_RECORDER_STAND_IN)
    (tmp_path / "native.py").write_text(_NATIVE_STAND_IN)
    (tmp_path / "bin").mkdir()
    (tmp_path / "bin" / "mv").write_text(_PUBLISHING_STAND_IN)
    (tmp_path / "bin" / "mv").chmod(0o755)
    git = ["git", "-c", "user.name=t", "-c", "user.email=t@example.invalid", "-c", "core.hooksPath=/dev/null"]
    for arguments in (["init", "-q"], ["add", "."], ["commit", "-q", "-m", "tested source"]):
        subprocess.run([*git, *arguments], cwd=checkout, check=True, capture_output=True)

    class Ready(BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(200)
            self.end_headers()

        def log_message(self, *_args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Ready)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    diagnostics = tmp_path / "diagnostics"
    diagnostics.mkdir()
    # A previous green run's record and a previous failure are already present.
    stale = {**_write_result(tmp_path / "stale.json"), "native_exit_code": 0}
    (diagnostics / "native-verification.json").write_text(json.dumps(stale))
    (diagnostics / "native-worker-failure.json").write_text('{"first_failure": {"kind": "stale"}}')

    def run(*, native=0, playwright=0, recorder=0, pytest=0, receipt=0, result=None, worker_failure=None,
            unrecorded=False, docker=0, down=0, keep="0", fault_at="", fault="", publish="", meanwhile=None,
            stop_after_wait=0, stop_before="", in_stages="", no_payload=False, stop_signal="TERM"):
        (tmp_path / "plan.json").write_text(json.dumps({"native": native, "playwright": playwright, "recorder": recorder,
            "pytest": pytest, "receipt": receipt, "result": result, "worker_failure": worker_failure, "unrecorded": unrecorded}))
        saw = tmp_path / "recorder-saw.json"
        (tmp_path / "stop.sh").write_text(_STOP_AT_A_COMMAND)
        # A shell cannot trap a signal that whoever started these tests had ignored.
        process = subprocess.Popen(["env", "--default-signal=INT,TERM,HUP", "bash", str(scripts / "run_product_e2e.sh")], cwd=checkout, text=True,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, env={
                "PATH": f"{tmp_path / 'bin'}{os.pathsep}{os.environ['PATH']}", "REAL_MV": shutil.which("mv"), "PUBLISH": publish,
                "HOME": str(tmp_path), "TMPDIR": str(tmp_path),
                "BASH_FUNC_docker%%": '() { faulty docker docker_stand_in "$@"; }',
                "BASH_FUNC_docker_stand_in%%": '() { echo "$*" >>"$DOCKER_CALLS"; case " $* " in *" up "*) '
                    '[[ "$DOCKER_UP" != stop ]] || { kill -"$STOP_SIGNAL" $PPID; sleep 30; }; return "$DOCKER_UP";; '
                    '*" down "*) [[ ! -e "$PYTEST_SAW" ]] || return "$DOCKER_DOWN";; esac; }',
                "BASH_FUNC_mv%%": '() { faulty mv command mv "$@"; }', "BASH_FUNC_rm%%": '() { faulty rm command rm "$@"; }',
                "BASH_FUNC_faulty%%": _FAULT, "FAULT_AT": fault_at, "FAULT": str(fault),
                "BASH_FUNC_npx%%": "() { echo 'Version 1.61.1'; }",
                "BASH_FUNC_python3%%": '() { local lost="${ODP_E2E_RUN_DIR:-}/stages"; '
                    '[[ ! -e "$lost/until-the-next-python" ]] || command rm -r "$lost"; command python3 "$@"; }',
                "STOP_SIGNAL": stop_signal, "STOP_AFTER_WAIT": str(stop_after_wait), "STOP_BEFORE": stop_before,
                "IN_STAGES": in_stages, "NO_PAYLOAD": "1" if no_payload else "",
                **({"BASH_ENV": str(tmp_path / "stop.sh")} if stop_after_wait or stop_before or no_payload else {}),
                "BASH_FUNC_uv%%": '() { export ODP_CALLER_PID=$$ ODP_CALLER_PARENT=$PPID; if [[ "$4" == -m ]]; then python3 "$NATIVE_STAND_IN"; else python3 "${@:4}"; fi; }',
                "DOCKER_UP": str(docker), "DOCKER_DOWN": str(down), "DOCKER_CALLS": str(tmp_path / "docker-calls"),
                "PYTEST_SAW": str(tmp_path / "pytest-saw"), "ODP_E2E_KEEP_STACK": keep,
                "NATIVE_STAND_IN": str(tmp_path / "native.py"),
                "PLAN_FILE": str(tmp_path / "plan.json"), "RECORDER_SAW": str(saw),
                "INTAKE_TEST_DATABASE_URL": "postgresql://unused.invalid/none",
                "ODP_E2E_DIAGNOSTICS_DIR": str(diagnostics),
                **{name: str(server.server_port) for name in ("ODP_E2E_WEB_PORT", "ODP_E2E_API_PORT",
                    "ODP_SCORE_BROWSER_API_PORT", "ODP_SCORE_BROWSER_WEB_PORT")},
            })
        try:
            if meanwhile is not None:
                meanwhile(process)
            stdout, stderr = process.communicate(timeout=60)
        finally:
            process.kill()
        completed = subprocess.CompletedProcess(process.args, process.returncode, stdout, stderr)
        head = {key: subprocess.check_output(["git", "rev-parse", revision], cwd=checkout, text=True).strip()
            for key, revision in (("commit_sha", "HEAD"), ("tree_sha", "HEAD^{tree}"))}
        return completed, diagnostics / "native-verification.json", saw, head

    yield run
    server.shutdown()
    server.server_close()


def test_runner_hands_same_run_native_result_to_the_recorder(run_original_runner, tmp_path: Path) -> None:
    result = _write_result(tmp_path / "result.json")
    completed, handoff, saw, head = run_original_runner(result=result)
    assert completed.returncode == 0, completed.stderr
    record = json.loads(handoff.read_text())
    assert handoff.stat().st_mode == (tmp_path / "plan.json").stat().st_mode  # that of any new file
    assert json.loads(saw.read_text()) == record
    assert record["source"] == head and record["run_id"] != "@run"
    assert record["environment"] == PRODUCT_ENVIRONMENT
    assert record["native_exit_code"] == 0 and "failure" not in record
    assert {key: record[key] for key in result if key not in {"run_id", "source"}} == {
        key: result[key] for key in result if key not in {"run_id", "source"}}


@pytest.mark.parametrize(("case", "plan", "changes", "expected"), [
    ("browser passed, SQL failed", {"native": 1}, None, "exited 1"),
    ("result written, then native failed", {"native": 1}, {}, "exited 1"),
    ("worker stopped", {"native": 1, "playwright": 143, "worker_failure": {"first_failure": {
        "kind": "worker_exception", "stage": "worker_run_once", "error_class": "RuntimeError", "detail": "private text"}}},
        None, "exited 1"),
    ("no result", {}, None, "no readable result"),
    ("missing field", {}, {"new_url_matches": None}, "missing or unexpected fields"),
    ("empty evidence", {}, {"pure_manual_admissions": []}, "incomplete"),
    ("other source", {}, {"source": {"commit_sha": "0" * 40, "tree_sha": "@tree"}}, "another run or source"),
    ("other run", {}, {"run_id": "earlier-run"}, "another run or source"),
    ("exits disagree", {"playwright": 1}, {}, "exits disagree"),
])
def test_runner_never_infers_native_success(run_original_runner, tmp_path: Path, case, plan, changes, expected) -> None:
    result = None
    if changes is not None:
        result = {**_write_result(tmp_path / "result.json"), **changes}
        result = {key: value for key, value in result.items() if value is not None}
    completed, handoff, saw, head = run_original_runner(result=result, **plan)
    assert completed.returncode != 0, case
    record = json.loads(handoff.read_text())
    assert json.loads(saw.read_text()) == record
    assert expected in record["failure"] and expected in completed.stderr
    assert record["source"] == head and record["native_exit_code"] == plan.get("native", 0)
    assert set(record) == {"run_id", "source", "native_exit_code", "browser_returncode", "worker_errors", "failure"}
    assert record["worker_errors"] == ([{"kind": "worker_exception", "stage": "worker_run_once",
        "error_class": "RuntimeError"}] if "worker_failure" in plan else [])


def test_runner_startup_failure_leaves_no_earlier_native_outcome(run_original_runner) -> None:
    completed, handoff, saw, _ = run_original_runner(docker=7)
    assert completed.returncode == 7
    assert not saw.exists() and not handoff.exists()
    assert not (handoff.parent / "native-worker-failure.json").exists()


def _evidence(handoff: Path) -> Path:
    return handoff.parents[1] / "checkout" / "docs" / "evidence" / "e2e"


def _published(handoff: Path) -> dict | None:
    """The completion of the published receipt. Without one, nothing else may hold it either."""
    receipt = _evidence(handoff) / "PRODUCT_E2E_EXECUTION_RECEIPT.json"
    assert not list(receipt.parent.glob(".*"))
    if receipt.exists():
        return json.loads(receipt.read_text())
    for folder in (receipt.parent, handoff.parent):
        assert not [path for path in folder.iterdir() if b"runner_exit_code" in path.read_bytes()]
    return None


def _stage_codes(completed: subprocess.CompletedProcess) -> dict[str, str]:
    (line,) = [line for line in completed.stdout.splitlines() if line.startswith("Runner status: ")]
    return dict(item.split("=") for item in line.removeprefix("Runner status: ").split())


def _assert_refused(completed: subprocess.CompletedProcess, handoff: Path, **recorded: int) -> None:
    """What every run that failed or was stopped owes, in whatever order that happened.

    Which of several failures and signals gives the exit code is not part of it.
    """
    assert completed.returncode != 0, completed.stderr
    assert _published(handoff) is None
    codes = _stage_codes(completed)
    assert {stage: codes.get(stage) for stage in recorded} == {stage: str(code) for stage, code in recorded.items()}


@pytest.mark.parametrize("failed", [{}, {"pytest": 5}, {"recorder": 3}, {"native": 1}, {"playwright": 1}, {"down": 9},
    {"pytest": 5, "down": 9}])
def test_runner_records_how_the_stages_and_the_cleanup_really_ended(run_original_runner, tmp_path: Path, failed) -> None:
    before = datetime.now(UTC).replace(microsecond=0)
    completed, handoff, _, _ = run_original_runner(result=_write_result(tmp_path / "result.json"), **failed)
    # One id for the browser record, the Python stage and the receipt.
    run_id = json.loads(handoff.read_text())["run_id"]
    assert (tmp_path / "pytest-saw").read_text() == run_id
    # The raw results are in place either way: they are what a failed run leaves to look at.
    assert (_evidence(handoff) / "raw_playwright_results.json").read_text() == "browser results of this run"
    assert (_evidence(handoff) / "raw_pytest_results.json").read_text() == "python results of this run"
    stages = {stage: code for stage, code in failed.items() if stage != "down"}
    handed_over = int(bool(stages.keys() & {"native", "playwright"}))
    stages = {**dict.fromkeys(PRODUCT_RUNNER_STAGES, 0), "native_handoff": handed_over, **stages}
    runner_exit, cleanup_exit = next(filter(None, stages.values()), 0), failed.get("down", 0)
    codes = {**stages, "runner": runner_exit, "cleanup": cleanup_exit}
    assert _stage_codes(completed) == {name: str(code) for name, code in codes.items()}
    # The first failure is the exit of the whole command; a teardown error alone also fails it.
    assert completed.returncode == (runner_exit or cleanup_exit), completed.stderr
    completion = _published(handoff)
    if failed:
        assert completion is None
    else:
        assert before <= datetime.fromisoformat(completion.pop("started_at")) <= datetime.now(UTC)
        assert completion == {"run_id": run_id, "environment": PRODUCT_ENVIRONMENT, "stage_exit_codes": stages,
            "runner_exit_code": 0, "cleanup_exit_code": 0}
    assert (tmp_path / "docker-calls").read_text().splitlines()[-1].endswith("down --remove-orphans --volumes")
    assert not list(tmp_path.glob("odp-product-e2e.*"))
    assert not list((tmp_path / "checkout" / ".odp_data").iterdir())


# Everything the runner still does once its stages have ended, in order.
_STEPS_AFTER_THE_STAGES = {
    "container list": "docker * ps",
    "container logs": "docker * --tail=200",
    "database log": "docker * score-postgres",
    "container cleanup": "docker * down *",
    "browser results": "mv *raw_playwright_results.json*",
    "python results": "mv *raw_pytest_results.json*",
    "run directory": "rm *-rf */odp-product-e2e.*",
    "packet directory": "rm *-rf */product-e2e-packet.*",
}


@pytest.mark.parametrize("earlier", [0, 5])
@pytest.mark.parametrize("step", _STEPS_AFTER_THE_STAGES)
def test_runner_step_that_fails_after_the_stages_fails_the_run_but_hides_nothing(
    run_original_runner, tmp_path: Path, step: str, earlier: int
) -> None:
    completed, handoff, _, _ = run_original_runner(
        result=_write_result(tmp_path / "result.json"), pytest=earlier,
        fault_at=_STEPS_AFTER_THE_STAGES[step], fault=6)
    assert "Exit 6 after the stages: " in completed.stderr
    assert completed.returncode == (earlier or 6), completed.stderr
    assert _published(handoff) is None


@pytest.mark.parametrize(("publish", "code"), [("6", 6), ("stop", 0), ("killed", -9)])
def test_runner_becomes_the_rename_that_publishes(run_original_runner, tmp_path: Path, publish: str, code: int) -> None:
    """The exit of the rename is the exit of the run, and without the run there is no rename."""

    def kill_before_the_rename(process: subprocess.Popen) -> None:
        renaming = tmp_path / "plan.json.renaming"
        while not renaming.exists():
            assert process.poll() is None
            time.sleep(0.05)
        process.kill()
        process.wait(timeout=10)
        (tmp_path / "plan.json.go-on").touch()  # whatever is left of the run may now go on

    killed = publish == "killed"
    completed, handoff, _, _ = run_original_runner(result=_write_result(tmp_path / "result.json"),
        publish="wait" if killed else publish, meanwhile=kill_before_the_rename if killed else None)
    assert completed.returncode == code, completed.stderr
    # ``communicate`` has seen the end of every process that held the output of the run.
    receipt = _evidence(handoff) / "PRODUCT_E2E_EXECUTION_RECEIPT.json"
    assert receipt.exists() is (code == 0)
    # Nothing follows the rename: no private directory was left for later, and only a
    # rename that did not happen leaves its hidden source, which the next run deletes.
    assert not list(tmp_path.glob("odp-product-e2e.*")) and not list((tmp_path / "checkout" / ".odp_data").iterdir())
    assert len(list(receipt.parent.glob(".*"))) == (0 if code == 0 else 1)
    if code:
        assert run_original_runner(docker=7)[0].returncode == 7
        assert not receipt.exists() and not list(receipt.parent.glob(".*"))


def test_runner_starts_diagnoses_and_removes_the_same_stack(run_original_runner, tmp_path: Path) -> None:
    """Whoever reads this file gets another project; only one reading may decide."""
    (tmp_path / "checkout" / ".env.e2e").write_text(
        f'echo read >>"{tmp_path}/readings"\n'
        'ODP_E2E_PROJECT="stack-$$-$RANDOM"\n'
    )
    completed, handoff, _, _ = run_original_runner(result=_write_result(tmp_path / "result.json"))
    assert completed.returncode == 0, completed.stderr
    calls = [call.split() for call in (tmp_path / "docker-calls").read_text().splitlines()]
    assert len({call[call.index("-p") + 1] for call in calls}) == 1, calls
    commands = [call[call.index("-f") + 2] for call in calls]
    assert commands == ["down", "up", "ps", "logs", "logs", "down"]
    assert (tmp_path / "readings").read_text() == "read\n"
    assert _published(handoff)["cleanup_exit_code"] == 0


@pytest.mark.parametrize(("then", "unrecorded"), [
    ("", False), ("runner stopped", False), ("stages killed", False), ("", True), ("runner stopped", True),
    ("", "first"), ("runner stopped", "first")])
@pytest.mark.parametrize(("stage", "code"), [
    ("native", 5), ("native", 130), ("native", 137),  # its own exits, not signs of a signal
    ("playwright", 4), ("recorder", 3), (None, 0)])
def test_runner_keeps_a_recorded_failure_whatever_follows(
    run_original_runner, tmp_path: Path, stage, code: int, then: str, unrecorded: bool | str
) -> None:
    completed, handoff, _, _ = run_original_runner(result=_write_result(tmp_path / "result.json"),
        pytest=then or 0, unrecorded=unrecorded, **({stage: code} if stage else {}))
    assert ("could not be recorded" in completed.stderr) is bool(unrecorded)
    if stage or then or unrecorded:
        _assert_refused(completed, handoff, **({stage: code} if stage and not unrecorded else {}))
        if unrecorded and stage:
            assert f"Stage {stage} ended with {code}, which could not be recorded" in completed.stderr
    else:
        assert completed.returncode == 0 and _published(handoff) is not None, completed.stderr
    assert (tmp_path / "docker-calls").read_text().splitlines()[-1].endswith("down --remove-orphans --volumes")


@pytest.mark.parametrize("plan", [
    {"native": 5}, {"native": 130}, {"native": 5, "unrecorded": "first"}, {},
    {"docker": 7}, {"no_payload": True},  # the stages ended before the first of them could start
], ids=lambda plan: "-".join(plan) or "green")
@pytest.mark.parametrize("commands", [1, 3, 6, 9])
def test_runner_stopped_while_it_takes_over_the_stages_result_refuses_the_run(
    run_original_runner, tmp_path: Path, commands: int, plan: dict
) -> None:
    completed, handoff, saw, _ = run_original_runner(
        result=_write_result(tmp_path / "result.json"), stop_after_wait=commands, **plan)
    assert completed.stderr.count("stopped before: ") == 1, completed.stderr
    _assert_refused(completed, handoff, **{key: code for key, code in plan.items() if key == "native" and len(plan) == 1})
    startup_failed = not {"docker", "no_payload"}.isdisjoint(plan)
    assert saw.exists() is not startup_failed
    if "no_payload" in plan:  # the stack was never touched, so there is none to remove
        assert not (tmp_path / "docker-calls").exists() and "playwright-payload.json" in completed.stderr
    else:
        assert (tmp_path / "docker-calls").read_text().splitlines()[-1].endswith("down --remove-orphans --volumes")


@pytest.mark.parametrize("stop_signal", ["INT", "TERM", "HUP"])
@pytest.mark.parametrize("target", ["themselves", "parent"])
@pytest.mark.parametrize(("moment", "plan", "recorded"), [
    # Everything a receipt needs is there: five recorded zeros and both raw files.
    ('exit "$((failed ? failed : unrecorded))"', {}, dict.fromkeys(PRODUCT_RUNNER_STAGES, 0)),
    ('exit "$((failed ? failed : unrecorded))"', {"native": 5}, {"native": 5, "pytest": 0}),
    # The program has ended, but its exit is not recorded yet.
    ('stage_ended pytest "$pytest_status"', {}, {"native": 0, "recorder": 0}),
    ('stage_ended recorder "$playwright_record_status"', {"recorder": 3}, {"native": 0, "playwright": 0}),
    ('stage_ended native_handoff "$native_handoff_status"', {"native": 5}, {"native": 5}),
    ('stage_ended native "$native_status"', {"native": 5}, {}),
])
def test_stages_that_are_cancelled_never_complete_a_run(
    run_original_runner, tmp_path: Path, moment: str, plan: dict, recorded: dict, target: str, stop_signal: str
) -> None:
    completed, handoff, _, _ = run_original_runner(result=_write_result(tmp_path / "result.json"),
        stop_before=moment, in_stages=target, stop_signal=stop_signal, **plan)
    assert completed.stderr.count("stopped before: ") == 1, completed.stderr
    _assert_refused(completed, handoff, **recorded)
    if "pytest" in recorded:
        assert (_evidence(handoff) / "raw_playwright_results.json").exists()
        assert (_evidence(handoff) / "raw_pytest_results.json").exists()
    if target == "themselves":
        assert _stage_codes(completed)["runner"] != "0"  # they say so themselves; nobody else noticed
    assert (tmp_path / "docker-calls").read_text().splitlines()[-1].endswith("down --remove-orphans --volumes")


# From the start of the stages to the last step, in order; and whether one could end.
_MOMENTS_OF_A_STOP = {
    "before the stages are started": ({"stop_before": "set -m"}, False),
    "before their process id is known": ({"stop_before": "stages_pid=$!"}, False),
    "as soon as it is known": ({"stop_before": "set +m"}, False),
    "while the stack starts": ({"docker": "stop"}, False),
    "during a stage": ({"pytest": "runner stopped"}, True),
    "while their result is taken over": ({"stop_after_wait": 4}, True),
    "during the cleanup": ({"fault_at": "docker * down *", "fault": "stop"}, True),
    "after the receipt was written": ({"receipt": "runner stopped"}, True),
}


@pytest.mark.parametrize("stop_signal", ["INT", "TERM", "HUP"])
@pytest.mark.parametrize("moment", _MOMENTS_OF_A_STOP)
def test_runner_that_is_cancelled_at_any_moment_stops_and_leaves_no_receipt(
    run_original_runner, tmp_path: Path, moment: str, stop_signal: str
) -> None:
    how, a_stage_ended = _MOMENTS_OF_A_STOP[moment]
    completed, handoff, saw, _ = run_original_runner(
        result=_write_result(tmp_path / "result.json"), stop_signal=stop_signal, **how)
    _assert_refused(completed, handoff)
    assert (handoff.exists(), saw.exists()) == (a_stage_ended, a_stage_ended)  # the suite was not run to its end
    calls = tmp_path / "docker-calls"
    if calls.exists():
        assert calls.read_text().splitlines()[-1].endswith("down --remove-orphans --volumes")
    assert not list(tmp_path.glob("odp-product-e2e.*")) and not list((tmp_path / "checkout" / ".odp_data").iterdir())


@pytest.mark.parametrize("stop_signal", ["INT", "TERM", "HUP"])
@pytest.mark.parametrize("failed", [
    # The step has returned its exit, which the runner has not yet applied.
    {"down": 6, "stop_before": 'first_failure "$code"'},
    {"down": 6, "pytest": 5, "stop_before": 'first_failure "$code"'},
    {"receipt": 1, "stop_before": 'first_failure "$?"'},
    {"receipt": "writer killed", "stop_before": 'first_failure "$?"'},
    {"down": 6, "stop_after_wait": 4},
])
def test_runner_that_is_cancelled_after_a_failed_step_refuses_the_run(
    run_original_runner, tmp_path: Path, failed: dict, stop_signal: str
) -> None:
    completed, handoff, _, _ = run_original_runner(
        result=_write_result(tmp_path / "result.json"), stop_signal=stop_signal, **failed)
    assert completed.stderr.count("stopped before: ") == 1, completed.stderr
    _assert_refused(completed, handoff, native=0, pytest=failed.get("pytest", 0))
    if "down" in failed:
        assert "Exit 6 after the stages: " in completed.stderr and _stage_codes(completed)["cleanup"] == "6"


@pytest.mark.parametrize(("stopped", "code"), [
    ({"docker": 7}, 7),                      # startup failed
    ({"pytest": "stages killed"}, 137),      # the process running the stages disappeared
    ({"receipt": "writer killed"}, 137),     # the writer disappeared after writing it
    ({"receipt": "writer raises"}, 1),
    ({"receipt": 1}, 1),                     # the writer refused the packet
])
def test_runner_that_fails_or_disappears_leaves_no_receipt_and_no_stack(run_original_runner, tmp_path: Path, stopped, code) -> None:
    started = time.monotonic()
    completed, handoff, _, _ = run_original_runner(result=_write_result(tmp_path / "result.json"), **stopped)
    assert completed.returncode == code, completed.stderr
    assert time.monotonic() - started < 25  # the interrupted stage was stopped, not waited for
    assert _published(handoff) is None
    assert (tmp_path / "docker-calls").read_text().splitlines()[-1].endswith("down --remove-orphans --volumes")
    if stopped == {"receipt": 1}:
        assert "Receipt refused: refused packet" in completed.stderr


def test_runner_that_overlaps_another_changes_nothing(run_original_runner, tmp_path: Path) -> None:
    """B must neither remove what A will publish nor survive as the owner of A's packet."""
    result = _write_result(tmp_path / "result.json")
    finished: list = []
    first = threading.Thread(target=lambda: finished.append(run_original_runner(result=result, pytest="wait")))
    first.start()
    while not (tmp_path / "pytest-saw").exists():
        assert first.is_alive()
        time.sleep(0.05)
    calls = (tmp_path / "docker-calls").read_text()
    receipt = tmp_path / "checkout/docs/evidence/e2e/PRODUCT_E2E_EXECUTION_RECEIPT.json"
    assert not receipt.exists()
    plan = (tmp_path / "plan.json").read_bytes()
    second, handoff, _, _ = run_original_runner(result=result, docker=7)
    (tmp_path / "plan.json").write_bytes(plan)
    assert second.returncode == 75 and "Another product E2E run still owns" in second.stderr
    assert (tmp_path / "docker-calls").read_text() == calls and handoff.exists()
    (tmp_path / "go-on").touch()
    first.join(timeout=40)
    completed, handoff, _, _ = finished[0]
    assert completed.returncode == 0, completed.stderr
    run_id = json.loads(handoff.read_text())["run_id"]
    assert _published(handoff)["run_id"] == run_id

    # The lock went with the process. A next run that fails early takes A's receipt away.
    third = run_original_runner(result=result, docker=7)[0]
    assert third.returncode == 7 and not receipt.exists()


def test_runner_that_keeps_its_stack_claims_no_completion(run_original_runner, tmp_path: Path) -> None:
    completed, handoff, _, _ = run_original_runner(result=_write_result(tmp_path / "result.json"), keep="1")
    assert completed.returncode == 0, completed.stderr
    assert "(stack kept)" in completed.stdout and "No completion receipt" in completed.stderr
    assert _published(handoff) is None
    assert sum(" down " in call for call in (tmp_path / "docker-calls").read_text().splitlines()) == 1


@pytest.mark.parametrize("failure_mode", ["diagnostics_is_file", "tmpdir_is_file", "uuid_fails"])
def test_runner_early_startup_failure_invalidates_prior_receipt(
    tmp_path: Path, failure_mode: str
) -> None:
    checkout = tmp_path / "checkout"
    scripts = checkout / "delivery_toolchain" / "e2e"
    scripts.mkdir(parents=True)
    shutil.copy2(RUNNER_SCRIPT, scripts / "run_product_e2e.sh")
    receipt = checkout / "docs" / "evidence" / "e2e" / "PRODUCT_E2E_EXECUTION_RECEIPT.json"
    receipt.parent.mkdir(parents=True)
    receipt.write_text('{"status": "passed", "stale": true}', encoding="utf-8")
    # A run killed outright just before it published left this one.
    unpublished = receipt.with_name(f".{receipt.name}.earlier-run")
    unpublished.write_text('{"status": "passed", "stale": true}', encoding="utf-8")

    env = {"PATH": os.environ["PATH"], "HOME": str(tmp_path), "TMPDIR": str(tmp_path)}
    blocker = tmp_path / "regular-file"
    blocker.write_text("not a directory", encoding="utf-8")
    if failure_mode == "diagnostics_is_file":
        env["ODP_E2E_DIAGNOSTICS_DIR"] = str(blocker)
    elif failure_mode == "tmpdir_is_file":
        env["ODP_E2E_DIAGNOSTICS_DIR"] = str(tmp_path / "diag")
        env["TMPDIR"] = str(blocker)
    else:
        env["ODP_E2E_DIAGNOSTICS_DIR"] = str(tmp_path / "diag")
        bad_bin = tmp_path / "bad-bin"
        bad_bin.mkdir()
        fake_py = bad_bin / "python3"
        fake_py.write_text("#!/bin/sh\nexit 19\n", encoding="utf-8")
        fake_py.chmod(0o755)
        env["PATH"] = f"{bad_bin}{os.pathsep}{os.environ['PATH']}"

    for _attempt in range(2):
        proc = subprocess.run(
            ["bash", str(scripts / "run_product_e2e.sh")],
            cwd=checkout,
            capture_output=True,
            text=True,
            timeout=20,
            env=env,
        )
        assert proc.returncode != 0
        assert not receipt.exists() and not unpublished.exists(), (failure_mode, proc.stderr)
        # Re-entry after an earlier green receipt is restored must also remove it.
        receipt.write_text('{"status": "passed", "stale": true}', encoding="utf-8")
