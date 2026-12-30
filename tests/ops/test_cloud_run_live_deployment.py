from __future__ import annotations

import hashlib
import importlib.util
import inspect
import json
import os
import re
import shutil
import signal
import socket
import stat
import subprocess
import sys
import time
from dataclasses import asdict
from datetime import UTC, datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Thread
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parents[2]
VALIDATOR_PATH = ROOT / "product_ops/deployment/validate_cloud_run_live_deployment.py"
TRAFFIC_HELPER_PATH = ROOT / "product_ops/deployment/cloud_run_traffic.py"
TRAFFIC_SHELL_HELPER = ROOT / "product_ops/deployment/cloud_run_release_traffic.sh"
SCHEDULER_HELPER_PATH = ROOT / "product_ops/deployment/cloud_scheduler_trigger.py"
DEPLOY_SCRIPT = ROOT / "product_ops/deployment/deploy_cloud_run_waji.sh"
WORKFLOWS = (
    ROOT / ".github/workflows/deploy-dev.yml",
)
EXPECTED_SHA = "a" * 40

spec = importlib.util.spec_from_file_location("cloud_run_live_validator", VALIDATOR_PATH)
assert spec and spec.loader
validator = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = validator
spec.loader.exec_module(validator)

traffic_spec = importlib.util.spec_from_file_location("cloud_run_traffic", TRAFFIC_HELPER_PATH)
assert traffic_spec and traffic_spec.loader
traffic_helper = importlib.util.module_from_spec(traffic_spec)
sys.modules[traffic_spec.name] = traffic_helper
traffic_spec.loader.exec_module(traffic_helper)


def complete_env() -> dict[str, str]:
    env = {name: f"configured-{name.lower()}" for name in validator.REQUIRED_PUBLIC_CONFIG}
    env.update(
        {
            name: f"secret-name-{index}:latest"
            for index, name in enumerate(validator.REQUIRED_SECRET_REFERENCES)
        }
    )
    env.update(validator.REQUIRED_RUNTIME_VALUES)
    env["ODP_DEPLOY_ENV"] = "dev"
    env["ODAY_RELEASE_SHA"] = EXPECTED_SHA
    env["ODP_FORECAST_ENGINE"] = "statsforecast"
    env["ODP_FORECAST_MODEL"] = "seasonal_naive"
    env["ODP_SCHEDULED_INGESTION_TENANT_ID"] = "tenant-dev"
    env["ODP_TENANT_ID"] = "tenant-dev"
    return env


def test_preflight_does_not_require_unselected_listing_partner_config() -> None:
    env = complete_env()
    checks = validator.preflight_checks(
        env=env,
        expected_environment="dev",
        expected_sha=EXPECTED_SHA,
        root=ROOT,
    )
    by_name = {check.name: check for check in checks}

    assert all(
        check.ok
        for check in checks
        if check.name.startswith(("config:", "secret-reference:", "runtime:"))
    )
    assert "config:ODP_LISTING_PROVIDER_FEED_URL" not in by_name
    assert "config:ODP_LISTING_PROVIDER_AUTH_STATUS" not in by_name
    assert "secret-reference:ODP_LISTING_PROVIDER_API_KEY_SECRET" not in by_name


def test_preflight_rejects_invalid_first_create_scheduler_state() -> None:
    env = {**complete_env(), "ODP_NEW_SCHEDULER_STATE": "enabled"}
    checks = validator.preflight_checks(env=env, expected_environment="dev", expected_sha=EXPECTED_SHA, root=ROOT)
    assert next(check for check in checks if check.name == "config:ODP_NEW_SCHEDULER_STATE").ok is False


def test_preflight_requires_listing_config_when_listing_is_selected() -> None:
    env = {
        "ODP_PRODUCTION_PROVIDER_IDS": "listing.partner_feed",
    }
    checks = validator.selected_provider_config_checks(
        env=env,
        production_provider_ids=frozenset(["listing.partner_feed"]),
        root=ROOT,
    )
    by_name = {check.name: check for check in checks}

    assert by_name["config:ODP_LISTING_PROVIDER_FEED_URL"].ok is False
    assert by_name["config:ODP_LISTING_PROVIDER_AUTH_STATUS"].ok is False
    assert by_name["secret-reference:ODP_LISTING_PROVIDER_API_KEY_SECRET"].ok is False


def _run_deploy_config_gate(
    tmp_path: Path,
    *,
    forecast_engine: str | None,
    forecast_model: str | None,
    deploy_env: str = "staging",
    extra_env: dict[str, str] | None = None,
) -> subprocess.CompletedProcess[str]:
    for command in ("python3", "uv", "gcloud", "docker"):
        stub = tmp_path / command
        stub.write_text(
            '#!/bin/sh\necho "PREFLIGHT_REACHED" >&2\nexit 97\n',
            encoding="utf-8",
        )
        stub.chmod(0o755)

    env = {
        "PATH": str(tmp_path),
        "ODP_DEPLOY_ENV": "staging",
        "ODAY_RELEASE_SHA": EXPECTED_SHA,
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
        "ODP_EXTERNAL_PROVIDER_PROBE_TIMEOUT_SECONDS": "8",
        "ODP_SCHEDULED_INGESTION_TENANT_ID": "tenant-dev",
        "ODP_TENANT_ID": "tenant-dev",
    }
    env["ODP_DEPLOY_ENV"] = deploy_env
    if forecast_engine is not None:
        env["ODP_FORECAST_ENGINE"] = forecast_engine
    if forecast_model is not None:
        env["ODP_FORECAST_MODEL"] = forecast_model
    if extra_env:
        env.update(extra_env)
    return subprocess.run(
        ["/bin/bash", str(DEPLOY_SCRIPT)],
        cwd=ROOT,
        env={**os.environ, **env},
        check=False,
        capture_output=True,
        text=True,
    )


def test_deploy_fails_closed_before_preflight_without_forecast_binding(
    tmp_path: Path,
) -> None:
    result = _run_deploy_config_gate(
        tmp_path,
        forecast_engine=None,
        forecast_model="seasonal_naive",
    )

    assert result.returncode == 1
    assert "ODP_FORECAST_ENGINE is required for live deployments" in result.stderr
    assert "PREFLIGHT_REACHED" not in result.stderr


def test_deploy_fails_closed_before_preflight_for_unsupported_forecast_binding(
    tmp_path: Path,
) -> None:
    result = _run_deploy_config_gate(
        tmp_path,
        forecast_engine="statsforecast",
        forecast_model="invented_model",
    )

    assert result.returncode == 1
    assert "unsupported production ForecastOps binding" in result.stderr
    assert "PREFLIGHT_REACHED" not in result.stderr


def test_deploy_accepts_supported_forecast_binding_and_enters_preflight(
    tmp_path: Path,
) -> None:
    result = _run_deploy_config_gate(
        tmp_path,
        forecast_engine="statsforecast",
        forecast_model="seasonal_naive",
    )

    assert result.returncode == 97
    assert "PREFLIGHT_REACHED" in result.stderr


# --------------------------------------------------------------------------
# Cloud Run VPC binding modes (ODP-PROD-RUNTIME-RELEASE-PATH-001)
#
# Production attaches to the VPC with Direct VPC egress (`infra/terraform/
# cloud_run.tf` declares `vpc_access.network_interfaces` and creates no
# Serverless VPC Access connector), so the sources-off guard must admit
# `ODP_PROD_VPC_NETWORK` + `ODP_PROD_VPC_SUBNETWORK` as the network half of the
# binding. These run the real script with every external tool stubbed: reaching
# the stub (exit 97, PREFLIGHT_REACHED) proves the up-front guards admitted the
# configuration; exit 1 without PREFLIGHT_REACHED proves they refused it before
# any tool, and therefore any Cloud Run mutation, could run.
# --------------------------------------------------------------------------

_SOURCES_OFF_MANIFEST_DIGEST = "sha256:" + "0" * 64

_VPC_BINDING_VARIABLES = (
    "ODP_CLOUD_RUN_VPC_CONNECTOR",
    "ODP_PROD_VPC_NETWORK",
    "ODP_PROD_VPC_SUBNETWORK",
    "ODP_CLOUD_RUN_VPC_EGRESS",
)


def _direct_vpc_sources_off_env(**overrides: str) -> dict[str, str]:
    """The production shape: Direct VPC, ALL_TRAFFIC egress, providers disabled."""
    env = {
        "ODP_CLOUD_RUN_VPC_CONNECTOR": "",
        "ODP_PROD_VPC_NETWORK": "oday-prod-runtime",
        "ODP_PROD_VPC_SUBNETWORK": "oday-prod-runtime",
        "ODP_CLOUD_RUN_VPC_EGRESS": "all-traffic",
        "ODP_EXTERNAL_PROVIDER_MODE": "disabled",
        "MANIFEST_DIGEST": _SOURCES_OFF_MANIFEST_DIGEST,
    }
    env.update(overrides)
    return env


def _supported_forecast_gate(tmp_path: Path, **kwargs) -> subprocess.CompletedProcess[str]:
    return _run_deploy_config_gate(
        tmp_path,
        forecast_engine="statsforecast",
        forecast_model="seasonal_naive",
        **kwargs,
    )


def test_sources_off_deploy_admits_direct_vpc_egress_without_a_connector(
    tmp_path: Path,
) -> None:
    result = _supported_forecast_gate(tmp_path, extra_env=_direct_vpc_sources_off_env())

    assert result.returncode == 97, result.stderr
    assert "PREFLIGHT_REACHED" in result.stderr
    assert "Cloud Run VPC binding mode: direct-vpc" in result.stdout
    assert "Error" not in result.stderr


def test_sources_off_deploy_still_admits_the_connector_mode(tmp_path: Path) -> None:
    result = _supported_forecast_gate(
        tmp_path,
        extra_env=_direct_vpc_sources_off_env(
            ODP_CLOUD_RUN_VPC_CONNECTOR="projects/p/locations/l/connectors/c",
            ODP_PROD_VPC_NETWORK="",
            ODP_PROD_VPC_SUBNETWORK="",
        ),
    )

    assert result.returncode == 97, result.stderr
    assert "PREFLIGHT_REACHED" in result.stderr
    assert "Cloud Run VPC binding mode: connector" in result.stdout


@pytest.mark.parametrize(
    ("present", "missing"),
    [
        ("ODP_PROD_VPC_NETWORK", "ODP_PROD_VPC_SUBNETWORK"),
        ("ODP_PROD_VPC_SUBNETWORK", "ODP_PROD_VPC_NETWORK"),
    ],
)
def test_deploy_refuses_a_half_configured_direct_vpc_binding_before_preflight(
    tmp_path: Path, present: str, missing: str
) -> None:
    result = _supported_forecast_gate(
        tmp_path, extra_env=_direct_vpc_sources_off_env(**{missing: ""})
    )

    assert result.returncode == 1
    assert f"{missing} is required with {present}" in result.stderr
    assert "PREFLIGHT_REACHED" not in result.stderr


def test_deploy_refuses_a_connector_and_a_direct_vpc_binding_together(
    tmp_path: Path,
) -> None:
    """`--vpc-connector` and `--network` are mutually exclusive on Cloud Run."""
    result = _supported_forecast_gate(
        tmp_path,
        extra_env=_direct_vpc_sources_off_env(
            ODP_CLOUD_RUN_VPC_CONNECTOR="projects/p/locations/l/connectors/c"
        ),
    )

    assert result.returncode == 1
    assert "are mutually exclusive; configure exactly one VPC binding mode" in result.stderr
    assert "PREFLIGHT_REACHED" not in result.stderr


def test_sources_off_deploy_refuses_to_run_with_no_vpc_binding_at_all(
    tmp_path: Path,
) -> None:
    result = _supported_forecast_gate(
        tmp_path,
        extra_env=_direct_vpc_sources_off_env(
            ODP_PROD_VPC_NETWORK="",
            ODP_PROD_VPC_SUBNETWORK="",
            ODP_CLOUD_RUN_VPC_EGRESS="",
        ),
    )

    assert result.returncode == 1
    assert (
        "sources-off deploy requires a VPC binding: ODP_CLOUD_RUN_VPC_CONNECTOR or "
        "ODP_PROD_VPC_NETWORK+ODP_PROD_VPC_SUBNETWORK" in result.stderr
    )
    assert "PREFLIGHT_REACHED" not in result.stderr


def test_sources_off_deploy_refuses_direct_vpc_with_private_ranges_only_egress(
    tmp_path: Path,
) -> None:
    """Direct VPC changes how the VPC is reached, not what sources-off demands of egress."""
    result = _supported_forecast_gate(
        tmp_path,
        extra_env=_direct_vpc_sources_off_env(ODP_CLOUD_RUN_VPC_EGRESS="private-ranges-only"),
    )

    assert result.returncode == 1
    assert "sources-off deploy requires ALL_TRAFFIC VPC egress" in result.stderr
    assert "PREFLIGHT_REACHED" not in result.stderr


def test_a_direct_vpc_binding_requires_the_egress_mode_even_outside_sources_off(
    tmp_path: Path,
) -> None:
    result = _supported_forecast_gate(
        tmp_path,
        extra_env=_direct_vpc_sources_off_env(
            ODP_CLOUD_RUN_VPC_EGRESS="", ODP_EXTERNAL_PROVIDER_MODE=""
        ),
    )

    assert result.returncode == 1
    assert "ODP_CLOUD_RUN_VPC_EGRESS is required with the direct-vpc VPC binding" in result.stderr
    assert "PREFLIGHT_REACHED" not in result.stderr


# --------------------------------------------------------------------------
# Production live E2E origins (ODP-PROD-RUNTIME-RELEASE-PATH-001 AC-2)
#
# A production deploy must resolve its live E2E origins from the production
# variables and must never fall back to the dev service URL. The `:?` and HTTPS
# guards below run before the first tool invocation, so an unset or non-HTTPS
# production URL cannot reach a Cloud Run mutation.
# --------------------------------------------------------------------------


def _production_origins(**overrides: str) -> dict[str, str]:
    env = {
        "ODP_PROD_DEPLOY_URL": "https://console.oday-plus.example",
        "ODP_PROD_API_URL": "https://api.oday-plus.example",
        "ODP_INTAKE_CURSOR_SIGNING_KEY_SECRET": "oday-prod-intake-cursor-signing-key:1",
        # Bound with the origins in the production environment; production
        # refuses to deploy below two warm instances.
        "ODP_CLOUD_RUN_MIN_INSTANCES": "2",
    }
    env.update(overrides)
    return env


@pytest.mark.parametrize("missing", ["ODP_PROD_DEPLOY_URL", "ODP_PROD_API_URL"])
def test_a_production_deploy_refuses_to_start_without_its_production_origin(
    tmp_path: Path, missing: str
) -> None:
    result = _supported_forecast_gate(
        tmp_path,
        deploy_env="production",
        extra_env=_production_origins(**{missing: ""}),
    )

    assert result.returncode == 1
    assert f"{missing} is required for production live E2E" in result.stderr
    assert "PREFLIGHT_REACHED" not in result.stderr


@pytest.mark.parametrize(
    "bad_origin",
    [
        "http://console.oday-plus.example",
        "console.oday-plus.example",
        "https://console.oday-plus.example with-a-space",
    ],
)
def test_a_production_deploy_refuses_a_non_https_production_origin(
    tmp_path: Path, bad_origin: str
) -> None:
    result = _supported_forecast_gate(
        tmp_path,
        deploy_env="production",
        extra_env=_production_origins(ODP_PROD_DEPLOY_URL=bad_origin),
    )

    assert result.returncode == 1
    assert "production live E2E URLs must be HTTPS custom domains" in result.stderr
    assert "PREFLIGHT_REACHED" not in result.stderr


def test_a_production_deploy_with_https_origins_and_direct_vpc_enters_preflight(
    tmp_path: Path,
) -> None:
    result = _supported_forecast_gate(
        tmp_path,
        deploy_env="production",
        extra_env={**_production_origins(), **_direct_vpc_sources_off_env()},
    )

    assert result.returncode == 97, result.stderr
    assert "PREFLIGHT_REACHED" in result.stderr
    assert "Cloud Run VPC binding mode: direct-vpc" in result.stdout


@pytest.mark.parametrize("bad_reference", ["", "oday-prod-intake-cursor-signing-key:latest"])
def test_production_requires_a_pinned_shared_cursor_key(tmp_path: Path, bad_reference: str) -> None:
    result = _supported_forecast_gate(
        tmp_path,
        deploy_env="production",
        extra_env={**_production_origins(ODP_INTAKE_CURSOR_SIGNING_KEY_SECRET=bad_reference), **_direct_vpc_sources_off_env()},
    )
    assert result.returncode == 1
    assert "production requires ODP_INTAKE_CURSOR_SIGNING_KEY_SECRET" in result.stderr
    assert "PREFLIGHT_REACHED" not in result.stderr


def test_a_dev_deploy_does_not_require_the_production_origins(tmp_path: Path) -> None:
    """The production guard is scoped on `ODP_DEPLOY_ENV`, not a global requirement."""
    result = _supported_forecast_gate(tmp_path, deploy_env="dev")

    assert result.returncode == 97, result.stderr
    assert "PREFLIGHT_REACHED" in result.stderr


def test_live_e2e_origins_come_from_the_production_variables_with_no_dev_fallback() -> None:
    """The production branch is explicit; nothing resolves production to the dev URL.

    The earlier workflow `url:` ternary (removed by c35ffe05) resolved
    `staging ? staging : dev`, so `production` silently received the dev URL.
    The script branches on `ODP_DEPLOY_ENV == production` and reads only the
    production variables there; the non-production branch reads the Cloud Run
    service snapshot. No other environment's URL variable appears in the
    script at all, so there is nothing for production to fall back to.
    """
    text = DEPLOY_SCRIPT.read_text(encoding="utf-8")

    production_branch = text.index(
        'if [ "${ODP_DEPLOY_ENV}" = "production" ]; then\n'
        '  LIVE_E2E_API_URL="${ODP_PROD_API_URL}"\n'
        '  LIVE_E2E_WEB_URL="${ODP_PROD_DEPLOY_URL}"\n'
        "else\n"
        '  LIVE_E2E_API_URL="$(service_snapshot_url "${API_CANDIDATE_DESCRIPTION}")"\n'
        "  # The Web CSRF boundary trusts ODP_WEB_BASE_URL (and the container's own\n"
        "  # origin), not every alias Cloud Run serves the same service under, so the\n"
        "  # password journey must run against the canonical origin users sign in at.\n"
        '  LIVE_E2E_WEB_URL="${ODP_WEB_BASE_URL:-$(service_snapshot_url "${WEB_CANDIDATE_DESCRIPTION}")}"\n'
        "fi\n"
    )
    empty_guard = text.index('if [[ -z "${LIVE_E2E_API_URL}" || -z "${LIVE_E2E_WEB_URL}" ]]; then')
    gate = text.index("delivery_toolchain/e2e/check_live_e2e_gate.py")
    assert production_branch < empty_guard < gate

    # The production origins are demanded, and required to be HTTPS, before
    # the first Cloud Run call of any kind.
    first_cloud_run_call = text.index("gcloud run ")
    web_precheck = text.index(': "${ODP_PROD_DEPLOY_URL:?')
    api_precheck = text.index(': "${ODP_PROD_API_URL:?')
    https_guard = text.index("production live E2E URLs must be HTTPS custom domains")
    assert web_precheck < api_precheck < https_guard < first_cloud_run_call

    assert text.count('LIVE_E2E_WEB_URL="${ODP_PROD_DEPLOY_URL}"') == 1
    assert text.count('LIVE_E2E_API_URL="${ODP_PROD_API_URL}"') == 1
    for other in ("ODP_DEV_DEPLOY_URL", "ODP_STAGING_DEPLOY_URL", "ODP_STAGING_API_URL"):
        assert other not in text, f"{other} would be a fallback origin for production"


def test_deploy_script_runs_repository_validators_with_locked_python() -> None:
    """Every validator with repository imports must resolve from uv.lock."""
    text = DEPLOY_SCRIPT.read_text(encoding="utf-8")

    assert "for cmd in python3 uv gcloud docker; do" in text
    assert 'uv run --frozen python "$@"' in text
    for invocation in (
        "run_locked_python product_ops/deployment/validate_cloud_run_live_deployment.py preflight",
        "run_locked_python product_ops/deployment/validate_cloud_run_live_deployment.py jobs-smoke",
        "run_locked_python "
        "product_ops/deployment/validate_cloud_run_live_deployment.py compatibility-smoke",
        "run_locked_python product_ops/deployment/validate_cloud_run_live_deployment.py smoke",
        "run_locked_python delivery_toolchain/e2e/check_live_e2e_gate.py",
    ):
        assert invocation in text

    assert "python3 product_ops/deployment/validate_cloud_run_live_deployment.py" not in text
    assert "python3 delivery_toolchain/e2e/check_live_e2e_gate.py" not in text
    assert text.count("python3 - ") == 4
    # The additional fixed foreground socket hook is also stdlib-only. Pin
    # the complete import inventory rather than permitting a new bare validator.
    inline_blocks = re.findall(r"python3 -[^\n]*<<'PY'\n(.*?)\nPY", text, re.DOTALL)
    assert len(inline_blocks) == 4
    import ast

    allowed = {"json", "os", "socket", "sys"}
    for block in inline_blocks:
        for node in ast.walk(ast.parse(block)):
            if isinstance(node, ast.Import):
                assert all(alias.name in allowed for alias in node.names)
            elif isinstance(node, ast.ImportFrom):
                assert node.module in allowed
    # `python3 -c` is the same bare-interpreter hole in a different spelling.
    assert "python3 -c" not in text
    assert text.count("imports only Python's standard library") == 4


def test_deploy_preflight_imports_runtime_dependencies_via_locked_python(
    tmp_path: Path,
) -> None:
    """Reproduce run 30331484524 with bare Python blocked.

    The failing run had already synced uv.lock, but the deploy script called its
    preflight with system ``python3`` and could not import httpx or pydantic.
    This harness makes any non-inline system-Python call fail explicitly; the
    real preflight must still pass before the stubbed gcloud boundary stops the
    deployment.
    """
    python_stub = tmp_path / "python3"
    python_stub.write_text(
        "#!/bin/sh\n"
        'if [ "${1:-}" != "-" ]; then\n'
        '  echo "BARE_PYTHON_VALIDATOR_INVOKED" >&2\n'
        "  exit 86\n"
        "fi\n"
        f'exec "{sys.executable}" "$@"\n',
        encoding="utf-8",
    )
    python_stub.chmod(0o755)

    uv_stub = tmp_path / "uv"
    uv_stub.write_text(
        "#!/bin/sh\n"
        'if [ "${1:-}" = "run" ]; then\n'
        "  shift\n"
        "  while [ $# -gt 0 ]; do\n"
        '    case "$1" in\n'
        "      --frozen|--no-sync|python) shift ;;\n"
        "      *) break ;;\n"
        "    esac\n"
        "  done\n"
        f'  exec "{sys.executable}" "$@"\n'
        "fi\n"
        f'exec "{sys.executable}" "$@"\n',
        encoding="utf-8",
    )
    uv_stub.chmod(0o755)

    for command in ("gcloud", "docker"):
        stub = tmp_path / command
        stub.write_text(
            '#!/bin/sh\necho "LOCKED_PREFLIGHT_REACHED_GCLOUD" >&2\nexit 97\n',
            encoding="utf-8",
        )
        stub.chmod(0o755)

    report_path = tmp_path / "preflight.json"
    env = complete_env()
    env.update(
        {
            "PATH": f"{tmp_path}{os.pathsep}{Path.home() / '.local' / 'bin'}{os.pathsep}{ROOT / '.venv' / 'bin'}{os.pathsep}{os.environ['PATH']}",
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
            "PREFLIGHT_REPORT": str(report_path),
            "JOB_REPORT_DIR": str(tmp_path / "job-reports"),
            # complete_env() holds ODP_EXTERNAL_PROVIDER_MODE=disabled, so this
            # is a sources-off deploy and the script requires the VPC binding
            # and the admitted manifest digest that carry the default-deny
            # claim. The real deploy job supplies both (deploy-dev.yml wires
            # ODP_CLOUD_RUN_VPC_CONNECTOR and MANIFEST_DIGEST into the job that
            # runs this script); without them the fixture is not a complete
            # deploy environment.
            "ODP_CLOUD_RUN_VPC_CONNECTOR": "projects/p/locations/l/connectors/c",
            "ODP_CLOUD_RUN_VPC_EGRESS": "all",
            "MANIFEST_DIGEST": "sha256:" + "0" * 64,
        }
    )
    result = subprocess.run(
        ["/bin/bash", str(DEPLOY_SCRIPT)],
        cwd=ROOT,
        env={**os.environ, **env},
        check=False,
        capture_output=True,
        text=True,
    )

    assert result.returncode == 97
    assert "BARE_PYTHON_VALIDATOR_INVOKED" not in result.stderr
    assert "LOCKED_PREFLIGHT_REACHED_GCLOUD" in result.stderr
    report = json.loads(report_path.read_text(encoding="utf-8"))
    assert report["ok"] is True
    checks = {check["name"]: check for check in report["checks"]}
    assert "repository:provider_registry_import" not in checks
    assert checks["repository:operator_bootstrap_data_source"]["ok"] is True


def test_preflight_reports_current_repository_runtime_capabilities() -> None:
    checks = validator.preflight_checks(
        env=complete_env(),
        expected_environment="dev",
        expected_sha=EXPECTED_SHA,
        root=ROOT,
    )
    by_name = {check.name: check for check in checks}

    assert "repository:production_database_adapter" in by_name
    assert by_name["repository:worker_runtime"].ok is True
    assert by_name["repository:scheduler_runtime"].ok is True
    assert by_name["repository:migration_runtime"].ok is True
    assert by_name["repository:release_traffic"].ok is True
    assert by_name["repository:provider_allowlist_runtime"].ok is True
    # The live-required operator runtime is correctly fail-closed today: an
    # absent repository raises instead of exposing seed rows, and the real
    # production composition injects the live repository.
    bootstrap_check = by_name["repository:operator_bootstrap_data_source"]
    assert bootstrap_check.ok is True
    assert "fail-closed" in bootstrap_check.detail
    assert by_name["repository:operator_production_wiring"].ok is True
    assert by_name["repository:operator_fixture_wiring_blocked"].ok is True
    assert by_name["repository:operator_tenant_scope_fail_closed"].ok is True
    assert by_name["repository:operator_live_probe_contract"].ok is True


class _FakeRepositoryError(RuntimeError):
    pass


def _fake_operator_state_module(
    *,
    payload: dict[str, object] | None = None,
    error: Exception | None = None,
) -> SimpleNamespace:
    class _FakeOperatorStateService:
        def __init__(self, **_kwargs: object) -> None:
            pass

        @property
        def data_origin(self) -> dict[str, object]:
            return {"kind": "unavailable", "sourceId": None}

        def get_today(self, **_kwargs: object) -> dict[str, object] | None:
            if error is not None:
                raise error
            return payload

    return SimpleNamespace(
        OperatorLiveRepositoryError=_FakeRepositoryError,
        OperatorStateService=_FakeOperatorStateService,
    )


def _fake_main_module(operator_live_repository: object | None = None) -> SimpleNamespace:
    return SimpleNamespace(
        create_app=lambda **_kwargs: SimpleNamespace(
            state=SimpleNamespace(operator_live_repository=operator_live_repository)
        )
    )


def test_operator_checks_block_seed_exposure_but_allow_fail_closed_unavailable() -> None:
    seed_payload = {
        "meta": {
            "dataMode": "fixture",
            "dataOrigin": {"kind": "fixture", "sourceId": "r4-seed"},
        },
        "workQueue": [{"id": "task-seed-1"}],
        "approvals": [],
    }
    checks = validator.operator_runtime_checks(
        ROOT,
        operator_state_module=_fake_operator_state_module(payload=seed_payload),
        main_module=_fake_main_module(),
    )
    by_name = {check.name: check for check in checks}
    seed_check = by_name["repository:operator_bootstrap_data_source"]
    assert seed_check.ok is False
    assert "seed/fixture" in seed_check.detail

    unavailable_payload = {
        "meta": {
            "dataMode": "unavailable",
            "dataOrigin": {"kind": "unavailable", "sourceId": None},
        },
        "workQueue": [],
        "approvals": [],
    }
    checks = validator.operator_runtime_checks(
        ROOT,
        operator_state_module=_fake_operator_state_module(payload=unavailable_payload),
        main_module=_fake_main_module(),
    )
    by_name = {check.name: check for check in checks}
    unavailable_check = by_name["repository:operator_bootstrap_data_source"]
    assert unavailable_check.ok is True
    assert "fail-closed" in unavailable_check.detail

    raising_checks = validator.operator_runtime_checks(
        ROOT,
        operator_state_module=_fake_operator_state_module(
            error=_FakeRepositoryError("Operator live repository is not configured")
        ),
        main_module=_fake_main_module(),
    )
    raising_by_name = {check.name: check for check in raising_checks}
    raising_check = raising_by_name["repository:operator_bootstrap_data_source"]
    assert raising_check.ok is True
    assert "not seed exposure" in raising_check.detail


def test_operator_wiring_check_requires_injected_live_repository() -> None:
    checks = validator.operator_runtime_checks(ROOT, main_module=_fake_main_module())
    by_name = {check.name: check for check in checks}
    assert by_name["repository:operator_production_wiring"].ok is False
    assert "did not inject" in by_name["repository:operator_production_wiring"].detail
    assert by_name["repository:operator_fixture_wiring_blocked"].ok is True

    checks = validator.operator_runtime_checks(
        ROOT, main_module=_fake_main_module(operator_live_repository=object())
    )
    by_name = {check.name: check for check in checks}
    assert by_name["repository:operator_production_wiring"].ok is False
    assert by_name["repository:operator_fixture_wiring_blocked"].ok is False


def test_preflight_imports_every_registry_provider_adapter() -> None:
    checks = validator.provider_adapter_checks(ROOT)
    by_name = {check.name: check for check in checks}

    # Standing live-required set: geocode / poi / admin_boundary.
    assert by_name["repository:provider_adapter:geocode.primary_api"].ok is True
    assert by_name["repository:provider_adapter:poi.commercial_api"].ok is True
    assert (
        "PoiCommercialApiProvider"
        in by_name["repository:provider_adapter:poi.commercial_api"].detail
    )
    assert by_name["repository:provider_adapter:admin_boundary.official_dataset"].ok is True
    assert (
        "AdminBoundaryDatasetProvider"
        in by_name["repository:provider_adapter:admin_boundary.official_dataset"].detail
    )
    # listing.partner_feed is a ready-but-not-required bulk capability; its concrete
    # adapter must still import when a licensed partner is gated into the allowlist.
    listing_checks = validator.provider_adapter_checks(
        ROOT, production_provider_ids=frozenset({"listing.partner_feed"})
    )
    listing_by_name = {check.name: check for check in listing_checks}
    assert listing_by_name["repository:provider_adapter:listing.partner_feed"].ok is True
    assert "repository:provider_adapter:competitor.manual_source" not in by_name


def test_preflight_rejects_manual_competitor_in_production_allowlist() -> None:
    env = complete_env()
    env["ODP_PRODUCTION_PROVIDER_IDS"] = (
        ",".join(sorted(validator.REQUIRED_PRODUCT_PROVIDER_IDS)) + ",competitor.manual_source"
    )
    checks = validator.preflight_checks(
        env=env,
        expected_environment="dev",
        expected_sha=EXPECTED_SHA,
        root=ROOT,
    )
    by_name = {check.name: check for check in checks}

    assert by_name["runtime:production_provider_licenses"].ok is False
    assert "competitor.manual_source" in by_name["runtime:production_provider_licenses"].detail
    assert by_name["runtime:competitor_manual_disabled"].ok is False
    assert "repository:provider_adapter:competitor.manual_source" not in by_name


def test_preflight_requires_all_product_provider_ids_and_disabled_manual_status() -> None:
    env = complete_env()
    env["ODP_PRODUCTION_PROVIDER_IDS"] = "listing.partner_feed,geocode.primary_api"
    env["ODP_COMPETITOR_MANUAL_SOURCE_STATUS"] = "active"
    checks = validator.preflight_checks(
        env=env,
        expected_environment="dev",
        expected_sha=EXPECTED_SHA,
        root=ROOT,
    )
    by_name = {check.name: check for check in checks}

    assert by_name["runtime:required_product_providers"].ok is False
    assert "poi.commercial_api" in by_name["runtime:required_product_providers"].detail
    assert by_name["runtime:ODP_COMPETITOR_MANUAL_SOURCE_STATUS"].ok is False


def test_preflight_rejects_missing_config_memory_and_live_provider_mode() -> None:
    env = complete_env()
    env["GCP_PROJECT"] = ""
    env["ODP_PERSISTENCE"] = "memory"
    env["ODP_EXTERNAL_PROVIDER_MODE"] = "live"
    checks = validator.preflight_checks(
        env=env,
        expected_environment="dev",
        expected_sha=EXPECTED_SHA,
        root=ROOT,
    )
    by_name = {check.name: check for check in checks}

    assert by_name["config:GCP_PROJECT"].ok is False
    assert by_name["runtime:ODP_PERSISTENCE"].ok is False
    assert by_name["runtime:external_provider_mode_off"].ok is False


DATABASE_SECRET_CHECK = "secret-reference:ODAY_DATABASE_URL_SECRET"
DATABASE_SECRET_PIN_DETAILS = frozenset(
    {
        "missing or placeholder",
        "production requires <secret>:<numeric version>; no version selected (value redacted)",
        "production requires a supported Secret Manager secret name (value redacted)",
        "production refuses a mutable latest/alias version selector (value redacted)",
        "production requires a canonical positive numeric version (value redacted)",
    }
)


def _database_secret_check(reference: str, environment: str) -> object:
    env = {**complete_env(), "ODP_DEPLOY_ENV": environment, "ODAY_DATABASE_URL_SECRET": reference}
    checks = validator.preflight_checks(
        env=env,
        expected_environment=environment,
        expected_sha=EXPECTED_SHA,
        root=ROOT,
    )
    matching = [check for check in checks if check.name == DATABASE_SECRET_CHECK]
    assert len(matching) == 1
    return matching[0]


@pytest.mark.parametrize("environment", ["production", "prod"])
@pytest.mark.parametrize(
    "reference",
    [
        "oday-database-url:1",
        "oday_database_url:42",
        "projects/123456789/secrets/oday-database-url:7",
        "projects/odayplus-prod-1/secrets/oday-database-url:3",
        f"oday-database-url:{2**63 - 1}",
        "d:1",
        "a" * 255 + ":1",
    ],
)
def test_production_preflight_accepts_a_pinned_numeric_database_secret_version(
    environment: str, reference: str
) -> None:
    check = _database_secret_check(reference, environment)

    assert check.ok is True
    assert check.detail == "configured immutable numeric version (value redacted)"
    assert reference not in check.name + check.detail


@pytest.mark.parametrize("environment", ["production", "prod"])
@pytest.mark.parametrize(
    ("reference", "detail"),
    [
        ("", "missing or placeholder"),
        ("changeme", "missing or placeholder"),
        ("oday-database-url:latest", "production refuses a mutable latest/alias version selector (value redacted)"),
        ("oday-database-url:stable", "production refuses a mutable latest/alias version selector (value redacted)"),
        ("projects/123456789/secrets/oday-db:current", "production refuses a mutable latest/alias version selector (value redacted)"),
        ("oday-database-url:LATEST", "production requires a canonical positive numeric version (value redacted)"),
        ("oday-database-url:new", "production requires a canonical positive numeric version (value redacted)"),
        ("oday-database-url", "production requires <secret>:<numeric version>; no version selected (value redacted)"),
        ("oday-database-url:", "production requires a canonical positive numeric version (value redacted)"),
        ("oday-database-url:0", "production requires a canonical positive numeric version (value redacted)"),
        ("oday-database-url:007", "production requires a canonical positive numeric version (value redacted)"),
        ("oday-database-url:-3", "production requires a canonical positive numeric version (value redacted)"),
        ("oday-database-url:+3", "production requires a canonical positive numeric version (value redacted)"),
        (f"oday-database-url:{2**63}", "production requires a canonical positive numeric version (value redacted)"),
        ("oday-database-url:" + "9" * 5000, "production requires a canonical positive numeric version (value redacted)"),
        ("oday-database-url:3 ", "production requires a canonical positive numeric version (value redacted)"),
        ("oday-database-url:3\n", "production requires a canonical positive numeric version (value redacted)"),
        ("oday-database-url:3;id", "production requires a canonical positive numeric version (value redacted)"),
        ("oday-database-url:3$(id)", "production requires a canonical positive numeric version (value redacted)"),
        (" oday-database-url:3", "production requires a supported Secret Manager secret name (value redacted)"),
        (":3", "production requires a supported Secret Manager secret name (value redacted)"),
        ("oday database url:3", "production requires a supported Secret Manager secret name (value redacted)"),
        ("oday.database.url:3", "production requires a supported Secret Manager secret name (value redacted)"),
        ("a" * 256 + ":1", "production requires a supported Secret Manager secret name (value redacted)"),
        (
            "oday-database-url:3,ODP_AUTH_PRINCIPAL_MAP=other-secret:1",
            "production requires a supported Secret Manager secret name (value redacted)",
        ),
        ("oday-database-url:2:3", "production requires a supported Secret Manager secret name (value redacted)"),
        # A resource-path version is not gcloud's `--set-secrets` `<secret>:<version>` grammar.
        (
            "projects/123456789/secrets/oday-db/versions/3",
            "production requires <secret>:<numeric version>; no version selected (value redacted)",
        ),
        ("projects/123456789/secrets/oday-db/versions/3:3", "production requires a supported Secret Manager secret name (value redacted)"),
        ("projects/Prod_Project/secrets/oday-db:3", "production requires a supported Secret Manager secret name (value redacted)"),
        ("projects/0123/secrets/oday-db:3", "production requires a supported Secret Manager secret name (value redacted)"),
        (f"projects/{2**63}/secrets/oday-db:3", "production requires a supported Secret Manager secret name (value redacted)"),
        (
            "postgresql://oday_user:s3cr3t-pass@10.20.30.40:5432/oday",
            "production requires a supported Secret Manager secret name (value redacted)",
        ),
        (
            "postgresql+psycopg://oday_user:s3cr3t-pass@db.internal/oday?sslmode=require",
            "production requires a supported Secret Manager secret name (value redacted)",
        ),
    ],
)
def test_production_preflight_refuses_a_drifting_or_malformed_database_secret_reference(
    environment: str, reference: str, detail: str
) -> None:
    check = _database_secret_check(reference, environment)

    assert check.ok is False
    assert check.detail == detail
    assert check.detail in DATABASE_SECRET_PIN_DETAILS
    if reference.strip():
        assert reference not in check.name + check.detail
    assert "s3cr3t" not in check.detail
    assert "oday_user" not in check.detail


@pytest.mark.parametrize("environment", ["dev", "staging"])
@pytest.mark.parametrize(
    "reference",
    [
        "secret-name-0:latest",
        "oday-database-url:stable",
        "oday-database-url",
        "oday-database-url:3",
    ],
)
def test_non_production_preflight_keeps_accepting_configured_database_secret_references(
    environment: str, reference: str
) -> None:
    check = _database_secret_check(reference, environment)

    assert check.ok is True
    assert check.detail == "configured (value redacted)"


def test_production_pin_leaves_other_secret_references_and_job_selectors_unchanged() -> None:
    env = {
        **complete_env(),
        "ODP_DEPLOY_ENV": "production",
        "ODAY_DATABASE_URL_SECRET": "oday-database-url:5",
    }
    checks = validator.preflight_checks(
        env=env,
        expected_environment="production",
        expected_sha=EXPECTED_SHA,
        root=ROOT,
    )
    by_name = {check.name: check for check in checks}

    for name in validator.REQUIRED_SECRET_REFERENCES:
        assert by_name[f"secret-reference:{name}"].ok is True
        if name != "ODAY_DATABASE_URL_SECRET":
            assert env[name].endswith(":latest")
            assert by_name[f"secret-reference:{name}"].detail == "configured (value redacted)"
    # Job-description selectors keep the documented latest/alias semantics.
    assert validator._usable_secret_version("latest") is True
    assert validator._usable_secret_version("stable") is True
    assert validator._usable_secret_version("5") is True


@pytest.mark.parametrize(
    ("reference", "expected_ok"),
    [
        ("oday-database-url:latest", False),
        ("postgresql://oday_user:s3cr3t-pass@10.20.30.40:5432/oday", False),
        ("oday-database-url:5", True),
    ],
)
def test_production_preflight_cli_report_never_echoes_the_database_reference(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    tmp_path: Path,
    reference: str,
    expected_ok: bool,
) -> None:
    env = {**complete_env(), "ODP_DEPLOY_ENV": "production", "ODAY_DATABASE_URL_SECRET": reference}
    for name, value in env.items():
        monkeypatch.setenv(name, value)
    report_path = tmp_path / "cloud-run-preflight.json"

    exit_code = validator.main(
        [
            "preflight",
            "--environment",
            "production",
            "--release-sha",
            EXPECTED_SHA,
            "--output",
            str(report_path),
        ]
    )

    report_text = report_path.read_text(encoding="utf-8")
    report = json.loads(report_text)
    output = capsys.readouterr()
    database_check = next(
        check for check in report["checks"] if check["name"] == DATABASE_SECRET_CHECK
    )
    assert database_check["ok"] is expected_ok
    if not expected_ok:
        assert exit_code == 1
        assert report["ok"] is False
        assert f"- {DATABASE_SECRET_CHECK}: {database_check['detail']}" in output.out
    for text in (report_text, output.out, output.err):
        assert reference not in text
        assert "s3cr3t" not in text


def test_production_database_pin_runs_before_backup_build_and_every_binding() -> None:
    script = DEPLOY_SCRIPT.read_text(encoding="utf-8")
    preflight = script.index("validate_cloud_run_live_deployment.py preflight")

    assert preflight < script.index("docker build")
    assert preflight < script.index('gcloud run jobs deploy "${MIGRATION_CANDIDATE_JOB}"')
    assert preflight < script.index('gcloud run deploy "${API_SERVICE}"')
    assert preflight < script.index("--set-secrets=")
    # Every consumer reads the operator's reference verbatim through the two
    # binding strings; the preflight validates the value they will receive.
    assert re.findall(r"[^\n]*\$\{ODAY_DATABASE_URL_SECRET\}[^\n]*", script) == [
        'API_SECRET_BINDINGS="ODAY_DATABASE_URL=${ODAY_DATABASE_URL_SECRET}"',
        'WEB_SECRET_BINDINGS="ODAY_DATABASE_URL=${ODAY_DATABASE_URL_SECRET}"',
    ]
    assert script.count("ODAY_DATABASE_URL_SECRET") == 2
    assert preflight < script.index("API_SECRET_BINDINGS=")
    assert preflight < script.index("WEB_SECRET_BINDINGS=")

    workflow = (ROOT / ".github/workflows/deploy-dev.yml").read_text(encoding="utf-8")
    step = workflow.index("- name: Run the live runtime preflight")
    step_body = workflow[step : workflow.index("- name:", step + 1)]
    assert "if: ${{ inputs.environment != 'staging' }}" in step_body
    assert '--environment "${ODP_DEPLOY_ENV}"' in step_body
    assert step < workflow.index("- name: Take pre-migration production Cloud SQL backup")
    assert step < workflow.index("- name: Deploy Cloud Run by immutable digest")


class DeterministicRuntimeHandler(BaseHTTPRequestHandler):
    release_sha = EXPECTED_SHA
    data_mode = "live"
    database_mode = "postgresql"
    operator_source = "postgresql"
    operator_repository_ready = True
    operator_origin_kind = "authoritative"
    missing_provider_id = ""
    failed_provider_id = ""
    probe_age_seconds = 0
    operator_section_meta: dict[str, object] = {}
    operator_tenant_meta: dict[str, object] = {"tenantId": "tenant-live"}

    @classmethod
    def _operator_origin(cls) -> dict[str, object]:
        return {
            "kind": cls.operator_origin_kind,
            "sourceId": (
                "operator-live-repository"
                if cls.operator_origin_kind == "authoritative"
                else "r4-seed"
            ),
            "repository": "OperatorLiveRepository",
            "persistenceMode": cls.database_mode,
        }

    def do_GET(self) -> None:  # noqa: N802 - stdlib handler contract
        if self.path == "/platform/version":
            self._json({"status": "ok", "release_sha": self.release_sha})
            return
        if self.path == "/platform/health":
            checked_at = datetime.now(UTC) - timedelta(seconds=self.probe_age_seconds)
            expires_at = checked_at + timedelta(seconds=60)
            required_provider_ids = sorted(validator.REQUIRED_PRODUCT_PROVIDER_IDS)
            probes = [
                {
                    "provider_id": provider_id,
                    "configuration_valid": True,
                    "connectivity_healthy": (provider_id != self.failed_provider_id),
                    "authentication_accepted": (provider_id != self.failed_provider_id),
                    "response_valid": provider_id != self.failed_provider_id,
                    "schema_valid": provider_id != self.failed_provider_id,
                    "checked_at": checked_at.isoformat(),
                    "expires_at": expires_at.isoformat(),
                    "latency_ms": 2,
                    "http_status": (401 if provider_id == self.failed_provider_id else 200),
                    "reason_code": (
                        "unauthorized" if provider_id == self.failed_provider_id else "ok"
                    ),
                }
                for provider_id in required_provider_ids
                if provider_id != self.missing_provider_id
            ]
            connectivity_healthy = not (self.missing_provider_id or self.failed_provider_id)
            self._json(
                {
                    "status": "ok",
                    "data_mode": self.data_mode,
                    "dependencies": {
                        "database": {"status": "healthy", "mode": self.database_mode},
                        "job_queue": {"status": "healthy", "mode": "cloud-run-worker"},
                        "external_providers": {
                            "status": ("healthy" if connectivity_healthy else "unhealthy"),
                            "mode": "live",
                            "configuration_valid": True,
                            "connectivity_healthy": connectivity_healthy,
                            "checked_at": checked_at.isoformat(),
                            "expires_at": expires_at.isoformat(),
                            "required_provider_ids": required_provider_ids,
                            "probes": probes,
                        },
                    },
                }
            )
            return
        if self.path == "/readiness":
            self._json(
                {
                    "status": "ok",
                    "data_mode": self.data_mode,
                    "details": {
                        "database": {"status": "healthy", "mode": self.database_mode},
                        "data": {
                            "mode": self.data_mode,
                            "liveReady": self.operator_repository_ready,
                            "operatorRepositoryReady": self.operator_repository_ready,
                            "operatorRepositoryProbe": {
                                "ready": self.operator_repository_ready,
                                "checkedAt": datetime.now(UTC).isoformat(),
                                "repository": "OperatorLiveRepository",
                                "persistenceMode": self.database_mode,
                                "errors": (
                                    []
                                    if self.operator_repository_ready
                                    else ["OperatorLiveRepositoryError: stores: connection refused"]
                                ),
                            },
                            "origin": self._operator_origin(),
                        },
                    },
                }
            )
            return
        if self.path == "/api/v1/operator/bootstrap":
            if self.headers.get("authorization") != "Bearer smoke-token":
                self._json({"detail": "unauthorized"}, status=401)
                return
            self._json(
                {
                    "meta": {
                        "dataMode": self.data_mode,
                        "dataSource": self.operator_source,
                        "dataOrigin": self._operator_origin(),
                        "liveReadiness": {
                            "ready": self.operator_repository_ready,
                            "reasonCode": (
                                "OPERATOR_LIVE_REPOSITORY_READY"
                                if self.operator_repository_ready
                                else "OPERATOR_LIVE_REPOSITORY_UNAVAILABLE"
                            ),
                        },
                        **self.operator_tenant_meta,
                        **self.operator_section_meta,
                    },
                    "today": {"queue": []},
                }
            )
            return
        if self.path == "/operator":
            self.send_response(307)
            self.send_header(
                "location",
                f"http://{self.headers['host']}/login?returnTo=%2Foperator",
            )
            self.end_headers()
            return
        self.send_response(404)
        self.end_headers()

    def _json(self, payload: dict[str, object], *, status: int = 200) -> None:
        body = json.dumps(payload).encode()
        self.send_response(status)
        self.send_header("content-type", "application/json")
        self.send_header("content-length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, format: str, *args: object) -> None:
        return


def start_server() -> tuple[ThreadingHTTPServer, str]:
    server = ThreadingHTTPServer(
        ("127.0.0.1", 0),
        DeterministicRuntimeHandler,
    )
    Thread(target=server.serve_forever, daemon=True).start()
    host, port = server.server_address
    return server, f"http://{host}:{port}"


def run_smoke(url: str, *, operator_tenant: object = "tenant-live"):
    return validator.smoke_checks(
        api_url=url,
        web_url=url,
        expected_sha=EXPECTED_SHA,
        bearer_token="smoke-token",
        operator_role="ops-lead",
        operator_subject="smoke-operator",
        operator_tenant=operator_tenant,
        correlation_id="corr-cloud-run-test",
        timeout=2,
    )


def test_deterministic_smoke_contract_requires_fresh_provider_probe_evidence() -> None:
    server, url = start_server()
    try:
        checks, report = run_smoke(url)
    finally:
        server.shutdown()

    assert all(check.ok for check in checks)
    assert report["version"]["release_sha"] == EXPECTED_SHA
    assert report["operator_bootstrap"]["data_mode"] == "live"
    assert report["secret_values_redacted"] is True


def test_deterministic_smoke_rejects_stale_or_incomplete_provider_evidence() -> None:
    DeterministicRuntimeHandler.probe_age_seconds = 600
    DeterministicRuntimeHandler.missing_provider_id = "poi.commercial_api"
    server, url = start_server()
    try:
        checks, _ = run_smoke(url)
    finally:
        server.shutdown()
        DeterministicRuntimeHandler.probe_age_seconds = 0
        DeterministicRuntimeHandler.missing_provider_id = ""

    failed = {check.name for check in checks if not check.ok}
    assert "smoke:/platform/health:external_providers:completeness" in failed
    assert "smoke:/platform/health:external_providers:freshness" in failed
    assert "smoke:/platform/health:external_providers:poi.commercial_api" in failed


def test_is_safe_protected_redirect_contract() -> None:
    web_url = "https://candidate-93ae1b2e75e1056c---oday-web-7sxbjoeozq-de.a.run.app"

    # Absolute HTTPS safe redirect
    assert validator._is_safe_protected_redirect(
        web_url, 307, f"{web_url}/login?returnTo=%2Foperator"
    ) is True

    # Relative safe redirect
    assert validator._is_safe_protected_redirect(
        web_url, 307, "/login?returnTo=%2Foperator"
    ) is True

    # Hostile scheme downgrade rejection (HTTPS base -> HTTP target must fail)
    http_web_url = "http://candidate-93ae1b2e75e1056c---oday-web-7sxbjoeozq-de.a.run.app"
    assert validator._is_safe_protected_redirect(
        web_url, 307, f"{http_web_url}/login?returnTo=%2Foperator"
    ) is False

    # Hostile port mismatch rejection (default port 443 vs nondefault port 8443)
    assert validator._is_safe_protected_redirect(
        web_url, 307, f"{web_url}:8443/login?returnTo=%2Foperator"
    ) is False

    # Malformed non-numeric port rejection (must fail closed, not raise ValueError)
    assert validator._is_safe_protected_redirect(
        web_url, 307, f"{web_url}:bad/login?returnTo=%2Foperator"
    ) is False

    # Out-of-range port rejection (must fail closed, not raise ValueError)
    assert validator._is_safe_protected_redirect(
        web_url, 307, f"{web_url}:99999/login?returnTo=%2Foperator"
    ) is False

    # Hostile userinfo rejection
    assert validator._is_safe_protected_redirect(
        web_url, 307, "https://user:pass@candidate-93ae1b2e75e1056c---oday-web-7sxbjoeozq-de.a.run.app/login?returnTo=%2Foperator"
    ) is False

    # Hostile fragment rejection
    assert validator._is_safe_protected_redirect(
        web_url, 307, f"{web_url}/login?returnTo=%2Foperator#hostile-fragment"
    ) is False

    # Hostile external returnTo parameter rejection
    assert validator._is_safe_protected_redirect(
        web_url, 307, "/login?returnTo=https%3A%2F%2Fattacker.com"
    ) is False
    assert validator._is_safe_protected_redirect(
        web_url, 307, "/login?returnTo=%2Fevil-path"
    ) is False
    assert validator._is_safe_protected_redirect(
        web_url, 307, "/login?returnTo=%2Foperator%2Fextra"
    ) is False
    assert validator._is_safe_protected_redirect(
        web_url, 307, "/login?returnTo=%252Foperator"
    ) is False

    # Hostile external origin rejection
    assert validator._is_safe_protected_redirect(
        web_url, 307, "https://attacker.com/login?returnTo=%2Foperator"
    ) is False

    # Hostile protocol-relative origin rejection
    assert validator._is_safe_protected_redirect(
        web_url, 307, "//attacker.com/login?returnTo=%2Foperator"
    ) is False

    # Fail-closed: 200 OK (no redirect performed)
    assert validator._is_safe_protected_redirect(
        web_url, 200, None
    ) is False

    # Fail-closed: 200 OK carrying an otherwise valid login Location. Only the
    # status guard can reject this, unlike the (200, None) case above.
    assert validator._is_safe_protected_redirect(
        web_url, 200, "/login?returnTo=%2Foperator"
    ) is False

    # Hostile scheme downgrade at a matching effective port. Only the scheme
    # guard can reject this, unlike the http:// case above (port 80 vs 443).
    assert validator._is_safe_protected_redirect(
        web_url,
        307,
        "http://candidate-93ae1b2e75e1056c---oday-web-7sxbjoeozq-de.a.run.app:443"
        "/login?returnTo=%2Foperator",
    ) is False

    # Redirect to wrong target path
    assert validator._is_safe_protected_redirect(
        web_url, 307, "/dashboard?returnTo=%2Foperator"
    ) is False

    # Redirect to /login without returnTo parameter
    assert validator._is_safe_protected_redirect(
        web_url, 307, "/login"
    ) is False


def test_is_safe_protected_redirect_requires_a_redirect_status() -> None:
    """The status guard alone must reject an otherwise perfect Location.

    Mutation target: dropping ``web_status not in {302, 303, 307, 308}`` must
    fail this test. A 200 with a valid login Location means the protected page
    was rendered to an unauthenticated caller, which is exactly the fail-closed
    condition the smoke check exists to catch.
    """

    web_url = "https://candidate-93ae1b2e75e1056c---oday-web-7sxbjoeozq-de.a.run.app"
    safe_location = "/login?returnTo=%2Foperator"

    assert validator._is_safe_protected_redirect(web_url, 200, safe_location) is False
    assert validator._is_safe_protected_redirect(web_url, 301, safe_location) is False
    assert validator._is_safe_protected_redirect(web_url, 403, safe_location) is False
    for status in (302, 303, 307, 308):
        assert validator._is_safe_protected_redirect(web_url, status, safe_location) is True


def test_is_safe_protected_redirect_rejects_scheme_downgrade_at_matching_port() -> None:
    """The scheme guard alone must reject an http:// target on port 443.

    Mutation target: dropping the scheme comparison must fail this test. The
    pre-existing ``http://<host>/login`` case is killed by the effective-port
    guard (80 != 443), so it does not exercise the scheme comparison at all.
    """

    host = "candidate-93ae1b2e75e1056c---oday-web-7sxbjoeozq-de.a.run.app"
    web_url = f"https://{host}"

    assert validator._is_safe_protected_redirect(
        web_url, 307, f"http://{host}:443/login?returnTo=%2Foperator"
    ) is False
    # Control: identical URL over https is accepted, so the rejection above is
    # attributable to the scheme and nothing else.
    assert validator._is_safe_protected_redirect(
        web_url, 307, f"https://{host}:443/login?returnTo=%2Foperator"
    ) is True


def test_is_safe_protected_redirect_accepts_default_ports_and_padded_headers() -> None:
    """Correct default ports and header padding must not fail a valid redirect.

    Both assertions are false-negative guards: nothing else in this file pins
    them, so a wrong http default port or a dropped ``strip()`` would silently
    turn a healthy candidate deploy red.
    """

    host = "candidate-93ae1b2e75e1056c---oday-web-7sxbjoeozq-de.a.run.app"

    # Mutation target: _effective_port's http default. Every other case in this
    # file uses an https base, where both sides get the same default, so only an
    # http origin with an explicit :80 distinguishes 80 from any other value.
    assert validator._is_safe_protected_redirect(
        f"http://{host}:80", 307, "/login?returnTo=%2Foperator"
    ) is True
    assert validator._is_safe_protected_redirect(
        f"http://{host}", 307, f"http://{host}:80/login?returnTo=%2Foperator"
    ) is True

    # Mutation target: the location.strip() before urljoin. Surrounding
    # whitespace is legal header framing, and urlsplit does not strip a trailing
    # run inside the query, so an unstripped value loses the returnTo match.
    assert validator._is_safe_protected_redirect(
        f"https://{host}", 307, "  /login?returnTo=%2Foperator  "
    ) is True


def test_is_safe_protected_redirect_rejects_ambiguous_or_unparsable_locations() -> None:
    """Cardinality, userinfo-only, empty and unparsable Locations fail closed."""

    host = "candidate-93ae1b2e75e1056c---oday-web-7sxbjoeozq-de.a.run.app"
    web_url = f"https://{host}"

    # Duplicate returnTo: the intended target is ambiguous, so reject.
    assert validator._is_safe_protected_redirect(
        web_url, 307, "/login?returnTo=%2Foperator&returnTo=%2Foperator"
    ) is False
    assert validator._is_safe_protected_redirect(
        web_url, 307, "/login?returnTo=%2Foperator&returnTo=%2Fevil-path"
    ) is False

    # A blank first returnTo smuggles the real one past a parser that drops
    # empty values: without keep_blank_values this collapses to a single valid
    # returnTo and the ambiguity guard never fires.
    assert validator._is_safe_protected_redirect(
        web_url, 307, "/login?returnTo=&returnTo=%2Foperator"
    ) is False

    # Bare "@" delimiter with empty username/password still signals userinfo.
    assert validator._is_safe_protected_redirect(
        web_url, 307, f"https://@{host}/login?returnTo=%2Foperator"
    ) is False

    # Missing / empty / whitespace-only Location header on a redirect status.
    assert validator._is_safe_protected_redirect(web_url, 307, None) is False
    assert validator._is_safe_protected_redirect(web_url, 307, "") is False
    assert validator._is_safe_protected_redirect(web_url, 307, "   ") is False

    # Unparsable IPv6 literal must be caught, not raised.
    assert validator._is_safe_protected_redirect(
        web_url, 307, "https://[::1/login?returnTo=%2Foperator"
    ) is False

    # A base web_url without a usable origin fails closed rather than matching
    # a same-shaped relative Location.
    assert validator._is_safe_protected_redirect(
        "candidate-host-without-scheme", 307, "/login?returnTo=%2Foperator"
    ) is False
    assert validator._is_safe_protected_redirect(
        "", 307, "/login?returnTo=%2Foperator"
    ) is False

    # Only http/https origins have a defined effective port, so a non-web
    # scheme fails closed even when scheme, host and path all agree.
    assert validator._is_safe_protected_redirect(
        f"ftp://{host}", 307, f"ftp://{host}/login?returnTo=%2Foperator"
    ) is False

    # A base with a scheme but no host: base and target hostnames are both
    # empty, so only the explicit empty-host guard rejects this.
    assert validator._is_safe_protected_redirect(
        "https:", 307, "/login?returnTo=%2Foperator"
    ) is False

    # A base with a host and an explicit port but no scheme: host and effective
    # port both match, so only the explicit empty-scheme guard rejects this.
    assert validator._is_safe_protected_redirect(
        f"//{host}:8443", 307, "/login?returnTo=%2Foperator"
    ) is False


def test_redact_location_masks_credentials_and_parameter_values() -> None:
    """Reports advertise secret_values_redacted, so Location must be sanitised."""

    host = "candidate-93ae1b2e75e1056c---oday-web-7sxbjoeozq-de.a.run.app"

    # The real candidate shape stays fully readable for diagnosis.
    assert validator._redact_location("/login?returnTo=%2Foperator") == (
        "/login?returnTo=%2Foperator"
    )

    # Userinfo credentials never reach the report.
    redacted = validator._redact_location(
        f"https://svc-account:hunter2@{host}/login?returnTo=%2Foperator"
    )
    assert redacted == f"https://<redacted>@{host}/login?returnTo=%2Foperator"
    assert "hunter2" not in redacted
    assert "svc-account" not in redacted

    # Non-returnTo parameter values are masked (session/bearer material).
    redacted = validator._redact_location(
        "/login?returnTo=%2Foperator&session=super-secret-token&code=abc123"
    )
    assert redacted == "/login?returnTo=%2Foperator&session=<redacted>&code=<redacted>"
    assert "super-secret-token" not in redacted
    assert "abc123" not in redacted

    # A hostile returnTo is not echoed verbatim either.
    redacted = validator._redact_location("/login?returnTo=https%3A%2F%2Fattacker.com")
    assert redacted == "/login?returnTo=<redacted>"
    assert "attacker.com" not in redacted

    # Each _is_plain_relative_path clause is pinned separately, since only the
    # clause named in the comment rejects its case.
    # Protocol-relative: starts with "/" and carries no "://".
    redacted = validator._redact_location("/login?returnTo=%2F%2Fattacker.com")
    assert redacted == "/login?returnTo=<redacted>"
    assert "attacker.com" not in redacted
    # Embedded scheme after a leading single slash: not caught by the "//" test.
    assert validator._redact_location("/login?returnTo=%2Fa%3A%2F%2Fb") == (
        "/login?returnTo=<redacted>"
    )
    # Non-printable payload: passes both textual tests, fails only isprintable.
    assert validator._redact_location("/login?returnTo=%2Fop%0Aerator") == (
        "/login?returnTo=<redacted>"
    )

    # Fragments are dropped to a marker; their presence stays diagnosable.
    assert validator._redact_location(
        f"https://{host}/login?returnTo=%2Foperator#token=leak"
    ) == f"https://{host}/login?returnTo=%2Foperator#<redacted>"

    # Missing / malformed inputs render as markers instead of raising.
    assert validator._redact_location(None) == "<missing>"
    assert validator._redact_location("   ") == "<missing>"
    assert validator._redact_location(f"https://{host}:bad/login") == (
        f"https://{host}:<invalid-port>/login"
    )
    assert validator._redact_location("https://[::1/login") == "<unparsable>"


def test_smoke_report_never_carries_a_raw_location_header(monkeypatch) -> None:
    """smoke_checks() must publish only the redacted Location."""

    hostile_location = (
        "https://svc:hunter2@candidate-host.example/login"
        "?returnTo=%2Foperator&session=super-secret-token"
    )

    def fake_request_without_redirect(url, *, headers, timeout):
        return 307, hostile_location

    def offline_json_request(url, *, headers, timeout):
        raise OSError("network disabled in this test")

    monkeypatch.setattr(
        validator, "_request_without_redirect", fake_request_without_redirect
    )
    monkeypatch.setattr(validator, "_json_request", offline_json_request)

    checks, report = validator.smoke_checks(
        api_url="https://api.invalid",
        web_url="https://candidate-host.example",
        expected_sha=None,
        bearer_token="token",
        operator_role="operator",
        operator_subject="subject",
        operator_tenant="tenant",
        correlation_id="corr-1",
        timeout=0.01,
    )

    redirect_report = report["web_operator_redirect"]
    assert report["secret_values_redacted"] is True
    assert "location" not in redirect_report
    assert redirect_report["protected_redirect"] is False
    assert redirect_report["location_redacted"] == (
        "https://<redacted>@candidate-host.example/login"
        "?returnTo=%2Foperator&session=<redacted>"
    )

    serialized = json.dumps(
        {
            "checks": [[check.ok, check.name, check.detail] for check in checks],
            "report": report,
        }
    )
    assert "hunter2" not in serialized
    assert "super-secret-token" not in serialized


def test_deterministic_smoke_rejects_provider_specific_auth_failure() -> None:
    DeterministicRuntimeHandler.failed_provider_id = "geocode.primary_api"
    server, url = start_server()
    try:
        checks, _ = run_smoke(url)
    finally:
        server.shutdown()
        DeterministicRuntimeHandler.failed_provider_id = ""

    by_name = {check.name: check for check in checks}
    provider_check = by_name["smoke:/platform/health:external_providers:geocode.primary_api"]
    assert provider_check.ok is False
    assert provider_check.detail == ("provider probe failed: reason_code=unauthorized")


def test_migration_compatibility_smoke_only_requires_old_database_compatibility() -> None:
    DeterministicRuntimeHandler.release_sha = "b" * 40
    DeterministicRuntimeHandler.data_mode = "fixture"
    server, url = start_server()
    try:
        checks, _ = validator.compatibility_smoke_checks(
            api_url=url,
            web_url=url,
            correlation_id="corr-cloud-run-compat-test",
            timeout=2,
        )
    finally:
        server.shutdown()
        DeterministicRuntimeHandler.release_sha = EXPECTED_SHA
        DeterministicRuntimeHandler.data_mode = "live"

    assert all(check.ok for check in checks)
    names = {check.name for check in checks}
    assert "compatibility:/platform/version:http" in names
    assert "compatibility:/platform/health:database" in names
    assert not any("external_providers" in name for name in names)


# --- migration compatibility probe: bounded cold-start retry contract --------
#
# Deploy Dev run 30402570022 failed this gate because the old revision was
# scaled to zero and took 28.1s to answer a single 15.0s attempt. The retry
# contract exists to outlast that cold start and nothing else: every outcome
# the old revision actually answers is a verdict and must still fail closed on
# the first response.


def _attempt(
    *,
    status: int | None = None,
    payload: dict | None = None,
    error: str = "",
    elapsed: float = 0.0,
    provenance: str | None = None,
) -> object:
    # Convenience only: the authoritative classification of a real response is
    # exercised end-to-end through probe_json_endpoint below, never inferred.
    if provenance is None:
        if status is None:
            provenance = validator.PROBE_NO_RESPONSE
        elif payload is not None:
            provenance = validator.PROBE_JSON_OBJECT
        else:
            provenance = validator.PROBE_UNPARSEABLE_BODY
    return validator.ProbeAttempt(
        status=status,
        payload=payload,
        error=error,
        elapsed_seconds=elapsed,
        provenance=provenance,
    )


def _timeout_attempt(elapsed: float = 15.0) -> object:
    return _attempt(error="The read operation timed out", elapsed=elapsed)


def _healthy_version() -> object:
    return _attempt(status=200, payload={"status": "ok", "release_sha": EXPECTED_SHA}, elapsed=1.9)


def _health_attempt(database: object, *, status: int = 503) -> object:
    dependencies: dict[str, object] = {"job_queue": "healthy"}
    if database is not None:
        dependencies["database"] = database
    return _attempt(
        status=status, payload={"status": "unhealthy", "dependencies": dependencies}, elapsed=0.9
    )


class _ScriptedProbe:
    """Replays a scripted attempt sequence per endpoint and records timeouts."""

    def __init__(self, *, version: list, health: list) -> None:
        self._scripts = {"/platform/version": list(version), "/platform/health": list(health)}
        self.calls: list[tuple[str, float]] = []

    def __call__(self, url: str, *, headers, timeout: float):
        path = "/platform/health" if url.endswith("/platform/health") else "/platform/version"
        self.calls.append((path, timeout))
        script = self._scripts[path]
        return script.pop(0) if len(script) > 1 else script[0]

    def attempts_for(self, path: str) -> int:
        return sum(1 for called_path, _ in self.calls if called_path == path)


class _RecordingSleep:
    def __init__(self) -> None:
        self.delays: list[float] = []

    def __call__(self, seconds: float) -> None:
        self.delays.append(seconds)


class _FakeClock:
    """Monotonic clock advanced explicitly by the fake probe and fake sleep."""

    def __init__(self) -> None:
        self.now = 0.0

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


def _run_compatibility(probe: _ScriptedProbe, monkeypatch) -> tuple[list, dict, _RecordingSleep]:
    sleeper = _RecordingSleep()
    monkeypatch.setattr(validator, "probe_json_endpoint", probe)
    checks, report = validator.compatibility_smoke_checks(
        api_url="https://oday-api.example",
        web_url="https://oday-web.example",
        correlation_id="corr-cloud-run-compat-test",
        timeout=15.0,
        sleep=sleeper,
    )
    return checks, report, sleeper


def test_probe_retry_policy_backoff_is_bounded_and_exponential() -> None:
    policy = validator.ProbeRetryPolicy(
        attempts=6, timeout_seconds=15.0, backoff_seconds=2.0, max_backoff_seconds=8.0
    )
    assert [policy.backoff_for(index) for index in range(1, 7)] == [0.0, 2.0, 4.0, 8.0, 8.0, 8.0]


@pytest.mark.parametrize(
    "attempts,timeout,backoff,deadline",
    [(0, 15.0, 2.0, 120.0), (4, 0.0, 2.0, 120.0), (4, 15.0, -1.0, 120.0), (4, 15.0, 2.0, 0.0)],
)
def test_probe_retry_policy_rejects_unbounded_or_degenerate_configuration(
    attempts: int, timeout: float, backoff: float, deadline: float
) -> None:
    with pytest.raises(ValueError):
        validator.ProbeRetryPolicy(
            attempts=attempts,
            timeout_seconds=timeout,
            backoff_seconds=backoff,
            deadline_seconds=deadline,
        )


@pytest.mark.parametrize("field", ["timeout_seconds", "backoff_seconds", "deadline_seconds"])
@pytest.mark.parametrize("value", [float("nan"), float("inf"), float("-inf")])
def test_probe_retry_policy_rejects_non_finite_bounds(field: str, value: float) -> None:
    # NaN slips past every `<= 0` guard and infinity is not a deadline, so both
    # must raise here -- the one place the CLI turns into a fail-closed report.
    with pytest.raises(ValueError, match="finite"):
        validator.ProbeRetryPolicy(**{field: value})


@pytest.mark.parametrize("value", [float("nan"), float("inf"), float("-inf")])
def test_probe_retry_policy_rejects_non_finite_max_backoff_and_attempts(value: float) -> None:
    with pytest.raises(ValueError, match="finite"):
        validator.ProbeRetryPolicy(max_backoff_seconds=value)
    with pytest.raises(ValueError, match="finite"):
        validator.ProbeRetryPolicy(attempts=value)


def test_probe_failure_is_transient_only_when_no_response_was_received() -> None:
    # Nothing came back: the cold start this contract exists for.
    assert validator.probe_failure_is_transient(_timeout_attempt()) is True
    assert (
        validator.probe_failure_is_transient(
            _attempt(error="<urlopen error [Errno 104] Connection reset by peer>")
        )
        is True
    )
    # Any received response is final on attempt 1, whatever it carried. A
    # status code is not proof that the Cloud Run front end -- rather than the
    # old revision itself -- produced the response, so it never buys a retry.
    for status in (200, 404, 408, 429, 500, 502, 503, 504):
        assert validator.probe_failure_is_transient(_attempt(status=status, payload={})) is False
        assert (
            validator.probe_failure_is_transient(
                _attempt(
                    status=status,
                    error="did not return valid JSON",
                    provenance=validator.PROBE_UNPARSEABLE_BODY,
                )
            )
            is False
        ), status
        assert (
            validator.probe_failure_is_transient(
                _attempt(
                    status=status,
                    error="returned a non-object JSON payload",
                    provenance=validator.PROBE_NON_OBJECT_BODY,
                )
            )
            is False
        ), status
    # No response either, but nothing was sent: a URL urllib refuses to turn
    # into a request cannot be fixed by rebuilding the identical request.
    assert (
        validator.probe_failure_is_transient(
            _attempt(
                error="is not a requestable URL",
                provenance=validator.PROBE_INVALID_REQUEST,
            )
        )
        is False
    )


def test_probe_attempt_rejects_a_provenance_that_contradicts_the_response() -> None:
    # A received-but-unreadable response cannot be recorded as no-response.
    with pytest.raises(ValueError):
        validator.ProbeAttempt(
            status=503,
            payload=None,
            error="did not return valid JSON",
            elapsed_seconds=0.1,
            provenance=validator.PROBE_NO_RESPONSE,
        )
    with pytest.raises(ValueError):
        validator.ProbeAttempt(
            status=None,
            payload=None,
            error="timed out",
            elapsed_seconds=0.1,
            provenance=validator.PROBE_UNPARSEABLE_BODY,
        )
    with pytest.raises(ValueError):
        validator.ProbeAttempt(
            status=200,
            payload={"status": "ok"},
            error="",
            elapsed_seconds=0.1,
            provenance=validator.PROBE_UNPARSEABLE_BODY,
        )
    with pytest.raises(ValueError):
        validator.ProbeAttempt(
            status=200, payload=None, error="", elapsed_seconds=0.1, provenance="maybe"
        )
    # A request that was never built has no status to record.
    with pytest.raises(ValueError):
        validator.ProbeAttempt(
            status=503,
            payload=None,
            error="is not a requestable URL",
            elapsed_seconds=0.1,
            provenance=validator.PROBE_INVALID_REQUEST,
        )


@pytest.mark.parametrize(
    "body,expected_provenance,expected_error",
    [
        ("<html>503 Service Unavailable</html>", validator.PROBE_UNPARSEABLE_BODY, "valid JSON"),
        ("", validator.PROBE_UNPARSEABLE_BODY, "valid JSON"),
        ("[]", validator.PROBE_NON_OBJECT_BODY, "non-object"),
        ('"unavailable"', validator.PROBE_NON_OBJECT_BODY, "non-object"),
    ],
)
def test_probe_json_endpoint_classifies_a_503_body_as_a_received_response(
    body: str, expected_provenance: str, expected_error: str, monkeypatch
) -> None:
    # HTTP 503 with a body the old revision's JSON contract does not satisfy.
    # `payload is None` here as well as on a timeout -- provenance is what
    # keeps the two apart.
    monkeypatch.setattr(validator, "_request", lambda url, **_: (503, "text/html", body))
    attempt = validator.probe_json_endpoint(
        "https://oday-api.example/platform/version", headers={}, timeout=1.0
    )

    assert attempt.status == 503
    assert attempt.payload is None
    assert attempt.provenance == expected_provenance
    assert attempt.response_received is True
    assert attempt.has_verdict is False
    assert expected_error in attempt.error
    assert validator.probe_failure_is_transient(attempt) is False


@pytest.mark.parametrize(
    "body,expected_provenance",
    [
        ("<html>503 Service Unavailable</html>", validator.PROBE_UNPARSEABLE_BODY),
        ("[]", validator.PROBE_NON_OBJECT_BODY),
    ],
)
def test_compatibility_probe_rejects_a_503_unreadable_body_on_attempt_one(
    body: str, expected_provenance: str, monkeypatch
) -> None:
    """End-to-end: a 503 with an unreadable body must not spend a retry."""

    requests: list[str] = []

    def fake_request(url: str, *, headers, timeout: float):
        requests.append(url)
        return 503, "text/html", body

    sleeper = _RecordingSleep()
    monkeypatch.setattr(validator, "_request", fake_request)
    checks, report = validator.compatibility_smoke_checks(
        api_url="https://oday-api.example",
        web_url="https://oday-web.example",
        correlation_id="corr-cloud-run-compat-test",
        timeout=15.0,
        sleep=sleeper,
    )

    assert not any(check.ok for check in checks)
    assert sleeper.delays == []
    assert requests == [
        "https://oday-api.example/platform/version",
        "https://oday-api.example/platform/health",
    ]
    for probe in ("version_probe", "health_probe"):
        assert report[probe]["outcome"] == "rejected", probe
        assert report[probe]["attempt_count"] == 1, probe
        assert report[probe]["attempts"][0]["transient"] is False, probe
        assert report[probe]["attempts"][0]["provenance"] == expected_provenance, probe
        assert report[probe]["attempts"][0]["status"] == 503, probe
    # No verdict was recorded, so the gate cannot claim database compatibility.
    assert "version" not in report
    assert "health" not in report


def test_compatibility_probe_recovers_from_a_bounded_cold_start(monkeypatch) -> None:
    probe = _ScriptedProbe(
        version=[_timeout_attempt(), _timeout_attempt(), _healthy_version()],
        health=[_health_attempt("healthy")],
    )
    checks, report, sleeper = _run_compatibility(probe, monkeypatch)

    assert all(check.ok for check in checks), [c for c in checks if not c.ok]
    assert probe.attempts_for("/platform/version") == 3
    assert probe.attempts_for("/platform/health") == 1
    assert sleeper.delays == [2.0, 4.0]
    assert report["version_probe"]["attempt_count"] == 3
    assert report["version_probe"]["outcome"] == "answered"
    assert report["health_probe"]["attempt_count"] == 1
    assert report["probe_retry_policy"] == {
        "attempts": 4,
        "per_attempt_timeout_seconds": 15.0,
        "backoff_seconds": 2.0,
        "max_backoff_seconds": 8.0,
        "total_deadline_seconds": 120.0,
    }
    assert report["secret_values_redacted"] is True


def test_compatibility_probe_fails_closed_when_attempts_are_exhausted(monkeypatch) -> None:
    probe = _ScriptedProbe(version=[_timeout_attempt()], health=[_timeout_attempt()])
    checks, report, _ = _run_compatibility(probe, monkeypatch)

    assert not any(check.ok for check in checks)
    assert probe.attempts_for("/platform/version") == validator.COMPATIBILITY_PROBE_ATTEMPTS
    assert probe.attempts_for("/platform/health") == validator.COMPATIBILITY_PROBE_ATTEMPTS
    assert report["version_probe"]["outcome"] == "attempts_exhausted"
    assert report["health_probe"]["outcome"] == "attempts_exhausted"
    by_name = {check.name: check.detail for check in checks}
    assert "The read operation timed out" in by_name["compatibility:/platform/version:http"]
    assert "attempts_exhausted" in by_name["compatibility:/platform/health:database"]
    assert "version" not in report
    assert "health" not in report


@pytest.mark.parametrize(
    "version_attempt_kwargs,expected_detail,expected_outcome",
    [
        ({"status": 500, "payload": {"status": "error"}}, "status=500", "answered"),
        ({"status": 404, "payload": {"detail": "not found"}}, "status=404", "answered"),
        ({"status": 200, "error": "did not return valid JSON: line 1"}, "valid JSON", "rejected"),
        (
            {
                "status": 200,
                "error": "returned a non-object JSON payload",
                "provenance": validator.PROBE_NON_OBJECT_BODY,
            },
            "non-object",
            "rejected",
        ),
    ],
)
def test_compatibility_version_verdicts_fail_closed_without_retry(
    version_attempt_kwargs: dict, expected_detail: str, expected_outcome: str, monkeypatch
) -> None:
    probe = _ScriptedProbe(
        version=[_attempt(**version_attempt_kwargs)], health=[_health_attempt("healthy")]
    )
    checks, report, sleeper = _run_compatibility(probe, monkeypatch)

    by_name = {check.name: check for check in checks}
    version_check = by_name["compatibility:/platform/version:http"]
    assert version_check.ok is False
    assert expected_detail in version_check.detail
    assert probe.attempts_for("/platform/version") == 1
    assert sleeper.delays == []
    assert report["version_probe"]["outcome"] == expected_outcome


@pytest.mark.parametrize(
    "database",
    ["unhealthy", None, "healthy (sqlite)", "degraded", {"status": "unhealthy"}],
)
def test_compatibility_database_verdicts_fail_closed_without_retry(
    database: object, monkeypatch
) -> None:
    probe = _ScriptedProbe(version=[_healthy_version()], health=[_health_attempt(database)])
    checks, _, sleeper = _run_compatibility(probe, monkeypatch)

    by_name = {check.name: check for check in checks}
    assert by_name["compatibility:/platform/version:http"].ok is True
    database_check = by_name["compatibility:/platform/health:database"]
    assert database_check.ok is False
    assert probe.attempts_for("/platform/health") == 1
    assert sleeper.delays == []


def test_compatibility_health_non_probeable_status_fails_closed(monkeypatch) -> None:
    probe = _ScriptedProbe(
        version=[_healthy_version()],
        health=[_health_attempt("healthy", status=500)],
    )
    checks, _, _ = _run_compatibility(probe, monkeypatch)

    by_name = {check.name: check for check in checks}
    assert by_name["compatibility:/platform/health:database"].ok is False


def test_probe_retry_stops_on_the_total_deadline_before_the_attempt_cap() -> None:
    clock = _FakeClock()
    sleeper = _RecordingSleep()

    def fake_sleep(seconds: float) -> None:
        sleeper(seconds)
        clock.advance(seconds)

    def fake_probe(url: str, *, headers, timeout: float):
        clock.advance(timeout)
        return _timeout_attempt(elapsed=timeout)

    result = validator.probe_with_bounded_retry(
        "https://oday-api.example/platform/version",
        headers={},
        policy=validator.ProbeRetryPolicy(
            attempts=10,
            timeout_seconds=15.0,
            backoff_seconds=2.0,
            max_backoff_seconds=8.0,
            deadline_seconds=40.0,
        ),
        probe=fake_probe,
        monotonic=clock,
        sleep=fake_sleep,
    )

    assert result.exhausted == "deadline_exhausted"
    assert len(result.attempts) == 2
    assert clock.now <= 40.0
    assert result.final.has_verdict is False


def test_probe_retry_clamps_the_attempt_timeout_to_the_remaining_deadline() -> None:
    clock = _FakeClock()
    seen: list[float] = []

    def fake_probe(url: str, *, headers, timeout: float):
        seen.append(timeout)
        clock.advance(timeout)
        return _timeout_attempt(elapsed=timeout)

    result = validator.probe_with_bounded_retry(
        "https://oday-api.example/platform/version",
        headers={},
        policy=validator.ProbeRetryPolicy(
            attempts=3, timeout_seconds=15.0, backoff_seconds=1.0, deadline_seconds=5.0
        ),
        probe=fake_probe,
        monotonic=clock,
        sleep=lambda seconds: clock.advance(seconds),
    )

    assert seen == [5.0]
    assert result.exhausted == "deadline_exhausted"
    assert clock.now <= 5.0


def test_probe_json_endpoint_never_raises_and_classifies_the_transport(monkeypatch) -> None:
    def boom(url: str, *, headers, timeout: float):
        raise TimeoutError("The read operation timed out")

    monkeypatch.setattr(validator, "_request", boom)
    attempt = validator.probe_json_endpoint(
        "https://oday-api.example/platform/version", headers={}, timeout=1.0
    )
    assert attempt.status is None
    assert attempt.payload is None
    assert attempt.error == "The read operation timed out"
    assert validator.probe_failure_is_transient(attempt) is True


# Two malformed HTTPS URLs whose failures escape the `OSError` arm of
# `probe_json_endpoint`, from two unrelated exception families. Neither reaches
# the network: `urllib.parse` and `http.client` both refuse before any socket
# is opened, which is also why a retry could never change the outcome.
UNREQUESTABLE_URLS = [
    ("https://[::1", "Invalid IPv6 URL"),  # ValueError, raised building Request
    ("https://exa mple.invalid", "control characters"),  # http.client.InvalidURL
]


@pytest.mark.parametrize("url,expected_error", UNREQUESTABLE_URLS)
def test_probe_json_endpoint_rejects_a_url_it_cannot_request(url: str, expected_error: str) -> None:
    # Regression: a malformed --api-url used to escape probe_json_endpoint as an
    # unhandled ValueError / InvalidURL, so the gate died with a traceback and
    # wrote no compatibility report -- no verdict for the deploy script to act
    # on. It must instead be a non-retryable, received-nothing attempt.
    attempt = validator.probe_json_endpoint(f"{url}/platform/version", headers={}, timeout=15.0)

    assert attempt.provenance == validator.PROBE_INVALID_REQUEST
    assert attempt.status is None
    assert attempt.payload is None
    assert attempt.response_received is False
    assert attempt.has_verdict is False
    assert expected_error in attempt.error
    assert validator.probe_failure_is_transient(attempt) is False


@pytest.mark.parametrize("url,expected_error", UNREQUESTABLE_URLS)
def test_probe_retry_spends_one_attempt_and_no_backoff_on_an_unrequestable_url(
    url: str, expected_error: str
) -> None:
    sleeper = _RecordingSleep()
    result = validator.probe_with_bounded_retry(
        f"{url}/platform/version",
        headers={},
        policy=validator.ProbeRetryPolicy(
            attempts=4, timeout_seconds=15.0, backoff_seconds=2.0, deadline_seconds=120.0
        ),
        sleep=sleeper,
    )

    assert len(result.attempts) == 1
    assert result.exhausted == ""
    assert result.outcome == "rejected"
    assert sleeper.delays == []
    assert expected_error in result.final.error
    assert result.as_report()["attempts"][0]["transient"] is False


@pytest.mark.parametrize("url,_expected_error", UNREQUESTABLE_URLS)
def test_compatibility_smoke_fails_closed_on_an_unrequestable_api_url(
    url: str, _expected_error: str
) -> None:
    sleeper = _RecordingSleep()
    checks, report = validator.compatibility_smoke_checks(
        api_url=url,
        web_url="https://oday-web.example",
        correlation_id="corr-cloud-run-compat-badurl",
        timeout=15.0,
        sleep=sleeper,
    )

    assert [check.ok for check in checks] == [False, False]
    assert sleeper.delays == []
    for probe in ("version_probe", "health_probe"):
        assert report[probe]["outcome"] == "rejected"
        assert report[probe]["attempt_count"] == 1
        assert report[probe]["attempts"][0]["provenance"] == validator.PROBE_INVALID_REQUEST
        assert report[probe]["attempts"][0]["transient"] is False
    # No verdict was received, so none may be recorded.
    assert "version" not in report
    assert "health" not in report


def test_compatibility_database_verdict_is_not_a_substring_match() -> None:
    # "unhealthy" contains "healthy": a substring probe would pass the exact
    # verdict this gate exists to catch.
    assert validator._database_reads_healthy({"dependencies": {"database": "unhealthy"}}) is False
    assert validator._database_reads_healthy({"dependencies": {"database": "healthy"}}) is True
    assert validator._database_reads_healthy({"details": {"database": "HEALTHY "}}) is True
    assert (
        validator._database_reads_healthy({"dependencies": {"database": {"status": "healthy"}}})
        is True
    )
    assert (
        validator._database_reads_healthy({"dependencies": {"database": {"status": "unhealthy"}}})
        is False
    )
    assert validator._database_reads_healthy({"dependencies": {}}) is False
    assert validator._database_reads_healthy({}) is False
    assert (
        validator._database_reads_healthy({"dependencies": {"database": "healthy (sqlite)"}})
        is False
    )


def _api_invoker_env() -> dict[str, str]:
    """The deploy always exports a transport token for the private API."""
    return {**os.environ, "ODP_API_INVOKER_TOKEN": "api-transport-token-value"}


def test_compatibility_smoke_cli_records_the_bounded_retry_contract(tmp_path: Path) -> None:
    DeterministicRuntimeHandler.release_sha = "b" * 40
    server, url = start_server()
    report_path = tmp_path / "cloud-run-migration-compatibility.json"
    try:
        result = subprocess.run(
            [
                sys.executable,
                str(VALIDATOR_PATH),
                "compatibility-smoke",
                "--api-url",
                url,
                "--web-url",
                url,
                "--correlation-id",
                "corr-cloud-run-compat-cli-test",
                "--timeout",
                "5",
                "--compat-retry-attempts",
                "3",
                "--compat-retry-backoff-seconds",
                "1",
                "--compat-retry-max-backoff-seconds",
                "4",
                "--compat-retry-deadline-seconds",
                "30",
                "--output",
                str(report_path),
            ],
            cwd=ROOT,
            env=_api_invoker_env(),
            check=False,
            capture_output=True,
            text=True,
        )
    finally:
        server.shutdown()
        DeterministicRuntimeHandler.release_sha = EXPECTED_SHA

    assert result.returncode == 0, result.stdout + result.stderr
    report = json.loads(report_path.read_text(encoding="utf-8"))
    assert report["ok"] is True
    assert report["probe_retry_policy"] == {
        "attempts": 3,
        "per_attempt_timeout_seconds": 5.0,
        "backoff_seconds": 1.0,
        "max_backoff_seconds": 4.0,
        "total_deadline_seconds": 30.0,
    }
    assert report["version_probe"]["attempt_count"] == 1
    assert report["health_probe"]["outcome"] == "answered"
    assert report["secret_values_redacted"] is True


def test_compatibility_smoke_cli_fails_closed_on_an_unbounded_retry_policy(
    tmp_path: Path,
) -> None:
    report_path = tmp_path / "cloud-run-migration-compatibility.json"
    result = subprocess.run(
        [
            sys.executable,
            str(VALIDATOR_PATH),
            "compatibility-smoke",
            "--api-url",
            "http://127.0.0.1:1",
            "--web-url",
            "http://127.0.0.1:1",
            "--compat-retry-attempts",
            "0",
            "--output",
            str(report_path),
        ],
        cwd=ROOT,
        check=False,
        capture_output=True,
        text=True,
    )

    assert result.returncode == 1
    report = json.loads(report_path.read_text(encoding="utf-8"))
    assert report["ok"] is False
    assert report["checks"][0]["name"] == "compatibility:retry_policy"


@pytest.mark.parametrize(
    "flag",
    [
        "--timeout",
        "--compat-retry-backoff-seconds",
        "--compat-retry-max-backoff-seconds",
        "--compat-retry-deadline-seconds",
    ],
)
@pytest.mark.parametrize("value", ["nan", "inf", "-inf"])
def test_compatibility_smoke_cli_fails_closed_on_a_non_finite_bound(
    tmp_path: Path, flag: str, value: str
) -> None:
    # Regression for `--timeout nan`, which used to reach the socket layer and
    # die with an unhandled ValueError -- no report, no rollback signal, just a
    # traceback the deploy gate cannot interpret as a compatibility verdict.
    report_path = tmp_path / f"cloud-run-migration-compatibility{flag}{value}.json"
    result = subprocess.run(
        [
            sys.executable,
            str(VALIDATOR_PATH),
            "compatibility-smoke",
            "--api-url",
            "http://127.0.0.1:1",
            "--web-url",
            "http://127.0.0.1:1",
            # `=` form: bare `-inf` would be parsed as an option string.
            f"{flag}={value}",
            "--output",
            str(report_path),
        ],
        cwd=ROOT,
        check=False,
        capture_output=True,
        text=True,
    )

    assert result.returncode == 1, result.stdout + result.stderr
    assert "Traceback" not in result.stderr
    report = json.loads(report_path.read_text(encoding="utf-8"))
    assert report["ok"] is False
    assert report["checks"][0]["name"] == "compatibility:retry_policy"
    assert "finite" in report["checks"][0]["detail"]


@pytest.mark.parametrize("url,expected_error", UNREQUESTABLE_URLS)
def test_compatibility_smoke_cli_fails_closed_on_an_unrequestable_url(
    tmp_path: Path, url: str, expected_error: str
) -> None:
    # Regression for `--api-url https://[::1`, which used to die inside
    # probe_json_endpoint with an unhandled ValueError: exit 2, a traceback, and
    # no report file at all, so the deploy gate had no compatibility verdict.
    report_path = tmp_path / "cloud-run-migration-compatibility.json"
    started = time.monotonic()
    result = subprocess.run(
        [
            sys.executable,
            str(VALIDATOR_PATH),
            "compatibility-smoke",
            "--api-url",
            url,
            "--web-url",
            url,
            "--correlation-id",
            "corr-cloud-run-compat-cli-badurl",
            "--output",
            str(report_path),
        ],
        cwd=ROOT,
        env=_api_invoker_env(),
        check=False,
        capture_output=True,
        text=True,
    )
    elapsed = time.monotonic() - started

    assert result.returncode == 1, result.stdout + result.stderr
    assert "Traceback" not in result.stderr
    report = json.loads(report_path.read_text(encoding="utf-8"))
    assert report["ok"] is False
    # The default policy is in force: 4 attempts with a 2s backoff would have
    # slept at least 14s had the rejection been classified as transient.
    assert report["probe_retry_policy"]["attempts"] == 4
    assert report["probe_retry_policy"]["backoff_seconds"] == 2.0
    assert elapsed < 10.0
    for probe in ("version_probe", "health_probe"):
        assert report[probe]["outcome"] == "rejected"
        assert report[probe]["attempt_count"] == 1
        assert report[probe]["attempts"][0]["provenance"] == "invalid_request"
        assert report[probe]["attempts"][0]["transient"] is False
    assert all(expected_error in check["detail"] for check in report["checks"])
    assert {check["name"] for check in report["checks"]} == {
        "compatibility:/platform/version:http",
        "compatibility:/platform/health:database",
    }


def test_migration_compatibility_gate_wires_bounded_retry_flags() -> None:
    text = DEPLOY_SCRIPT.read_text(encoding="utf-8")
    gate = text[text.index("run_migration_compatibility_gate() {") :]
    gate = gate[: gate.index("\n}\n")]
    for flag in (
        '--timeout "${MIGRATION_COMPAT_TIMEOUT}"',
        '--compat-retry-attempts "${MIGRATION_COMPAT_RETRY_ATTEMPTS}"',
        '--compat-retry-backoff-seconds "${MIGRATION_COMPAT_RETRY_BACKOFF}"',
        '--compat-retry-max-backoff-seconds "${MIGRATION_COMPAT_RETRY_MAX_BACKOFF}"',
        '--compat-retry-deadline-seconds "${MIGRATION_COMPAT_RETRY_DEADLINE}"',
    ):
        assert flag in gate
    assert 'MIGRATION_COMPAT_RETRY_ATTEMPTS="${MIGRATION_COMPAT_RETRY_ATTEMPTS:-4}"' in text
    assert 'MIGRATION_COMPAT_RETRY_DEADLINE="${MIGRATION_COMPAT_RETRY_DEADLINE:-120}"' in text
    # The gate must still run before any candidate service is deployed.
    assert text.index("run_migration_compatibility_gate\n") < text.index(
        'gcloud run deploy "${API_SERVICE}"'
    )


def test_deterministic_smoke_rejects_wrong_sha_memory_and_seed_operator() -> None:
    DeterministicRuntimeHandler.release_sha = "b" * 40
    DeterministicRuntimeHandler.data_mode = "fixture"
    DeterministicRuntimeHandler.database_mode = "in-memory"
    DeterministicRuntimeHandler.operator_source = "canonical-r4-seed"
    DeterministicRuntimeHandler.operator_origin_kind = "fixture"
    server, url = start_server()
    try:
        checks, _ = run_smoke(url)
    finally:
        server.shutdown()
        DeterministicRuntimeHandler.release_sha = EXPECTED_SHA
        DeterministicRuntimeHandler.data_mode = "live"
        DeterministicRuntimeHandler.database_mode = "postgresql"
        DeterministicRuntimeHandler.operator_source = "postgresql"
        DeterministicRuntimeHandler.operator_origin_kind = "authoritative"

    failed = {check.name for check in checks if not check.ok}
    assert "smoke:/platform/version:release_sha" in failed
    assert "smoke:/platform/health:live_data_mode" in failed
    assert "smoke:/platform/health:database" in failed
    assert "smoke:/readiness:database" in failed
    assert "smoke:/readiness:operator_live_repository" in failed
    assert "smoke:/api/v1/operator/bootstrap:provenance" in failed
    assert "smoke:/api/v1/operator/bootstrap:read_provenance" in failed


def test_deterministic_smoke_requires_ready_operator_live_repository_probe() -> None:
    DeterministicRuntimeHandler.operator_repository_ready = False
    server, url = start_server()
    try:
        checks, _ = run_smoke(url)
    finally:
        server.shutdown()
        DeterministicRuntimeHandler.operator_repository_ready = True

    by_name = {check.name: check for check in checks}
    readiness_check = by_name["smoke:/readiness:operator_live_repository"]
    assert readiness_check.ok is False
    assert "probe" in readiness_check.detail
    provenance_check = by_name["smoke:/api/v1/operator/bootstrap:read_provenance"]
    assert provenance_check.ok is False
    # An unavailable repository blocks candidate promotion, but the failure is
    # reported as a failing probe, not as seed exposure.
    assert by_name["smoke:/api/v1/operator/bootstrap:provenance"].ok is True


def _degraded_operator_sections() -> dict[str, object]:
    # Shape emitted by OperatorStateService from OperatorLiveRepository: one
    # unavailable section degrades the whole bootstrap.
    return {
        "sections": {
            "stores": {"state": "available", "source": "postgresql", "recordCount": 3},
            "storeOpsIssues": {
                "state": "unavailable",
                "source": "store_ops_issue_repository",
                "recordCount": None,
                "reasonCode": "OPERATOR_STOREOPSISSUES_UNAVAILABLE",
                "message": (
                    "connection to postgresql://odp_app:hunter2-db-pass@10.0.0.5:5432/odp "
                    "failed: password=hunter2-db-pass api_key='sk-live-abc123' "
                    "Authorization: Bearer eyJhbGciOiJIUzI1NiJ9.payload.sig "
                )
                + "x" * 600,
            },
            "interventions": {
                "state": "degraded",
                "source": "intervention_store",
                "recordCount": 1,
                "reasonCode": "OPERATOR_INTERVENTIONS_PARTIAL",
                "message": "store s-2: timeout",
            },
        },
        "unavailableSections": ["storeOpsIssues"],
        "degradedSections": ["interventions"],
    }


def test_deterministic_smoke_records_degraded_operator_sections_and_reason_codes() -> None:
    DeterministicRuntimeHandler.data_mode = "degraded"
    DeterministicRuntimeHandler.operator_origin_kind = "degraded"
    DeterministicRuntimeHandler.operator_section_meta = _degraded_operator_sections()
    server, url = start_server()
    try:
        checks, report = run_smoke(url)
    finally:
        server.shutdown()
        DeterministicRuntimeHandler.data_mode = "live"
        DeterministicRuntimeHandler.operator_origin_kind = "authoritative"
        DeterministicRuntimeHandler.operator_section_meta = {}

    bootstrap = report["operator_bootstrap"]
    assert bootstrap["data_mode"] == "degraded"
    assert bootstrap["origin_kind"] == "degraded"
    assert bootstrap["unavailable_sections"] == ["storeOpsIssues"]
    assert bootstrap["degraded_sections"] == ["interventions"]
    sections = bootstrap["non_available_sections"]
    # Available sections are not listed; only the ones that degraded the bootstrap.
    assert set(sections) == {"storeOpsIssues", "interventions"}
    assert sections["storeOpsIssues"]["state"] == "unavailable"
    assert sections["storeOpsIssues"]["reason_code"] == "OPERATOR_STOREOPSISSUES_UNAVAILABLE"
    assert sections["interventions"] == {
        "state": "degraded",
        "reason_code": "OPERATOR_INTERVENTIONS_PARTIAL",
        "message": "store s-2: timeout",
    }

    # The pass/fail verdict is unchanged: degraded is still not live.
    by_name = {check.name: check for check in checks}
    for name in (
        "smoke:/api/v1/operator/bootstrap:provenance",
        "smoke:/api/v1/operator/bootstrap:read_provenance",
    ):
        assert by_name[name].ok is False
        assert "storeOpsIssues:OPERATOR_STOREOPSISSUES_UNAVAILABLE" in by_name[name].detail
        assert "interventions:OPERATOR_INTERVENTIONS_PARTIAL" in by_name[name].detail


def test_deterministic_smoke_masks_suspected_secrets_in_operator_section_messages() -> None:
    DeterministicRuntimeHandler.data_mode = "degraded"
    DeterministicRuntimeHandler.operator_origin_kind = "degraded"
    DeterministicRuntimeHandler.operator_section_meta = _degraded_operator_sections()
    server, url = start_server()
    try:
        _, report = run_smoke(url)
    finally:
        server.shutdown()
        DeterministicRuntimeHandler.data_mode = "live"
        DeterministicRuntimeHandler.operator_origin_kind = "authoritative"
        DeterministicRuntimeHandler.operator_section_meta = {}

    message = report["operator_bootstrap"]["non_available_sections"]["storeOpsIssues"]["message"]
    rendered = json.dumps(report)
    for leaked in ("hunter2-db-pass", "sk-live-abc123", "eyJhbGciOiJIUzI1NiJ9", "odp_app"):
        assert leaked not in rendered
    assert "postgresql://<redacted>@10.0.0.5:5432/odp" in message
    assert "password=<redacted>" in message
    assert "api_key=<redacted>" in message
    assert "Bearer <redacted>" in message
    assert len(message) <= validator.OPERATOR_SECTION_MESSAGE_MAX_CHARS
    assert message.endswith("...")


def _quoted_credential_operator_sections() -> dict[str, object]:
    # Repository errors are ``str(exc)``: a driver may print a JSON body or a dict
    # repr, and an API error may echo the invoker token near the length cap.
    return {
        "sections": {
            "survey_assignments": {
                "state": "unavailable",
                "reasonCode": "OPERATOR_SURVEY_ASSIGNMENTS_UNAVAILABLE",
                "message": 'db rejected {"password": "synthetic-db-secret", "user": "odp"}',
            },
            "providers": {
                "state": "unavailable",
                "reasonCode": "OPERATOR_PROVIDERS_UNAVAILABLE",
                "message": "provider config {'api_key': 'synthetic-provider-key'}",
            },
            "notices": {
                "state": "degraded",
                "reasonCode": "OPERATOR_NOTICES_PARTIAL",
                "message": r"upstream body {\"token\": \"synthetic-escaped-token\"}",
            },
            # The known token straddles the 240-character cap.
            "storeOpsIssues": {
                "state": "unavailable",
                "reasonCode": "OPERATOR_STOREOPSISSUES_UNAVAILABLE",
                "message": "x" * 225 + SMOKE_API_INVOKER + "y" * 20,
            },
        },
        "unavailableSections": ["survey_assignments", "providers", "storeOpsIssues"],
        "degradedSections": ["notices"],
    }


def _quoted_credential_leaks() -> tuple[str, ...]:
    return (
        "synthetic-db-secret",
        "synthetic-provider-key",
        "synthetic-escaped-token",
        SMOKE_API_INVOKER[:8],
    )


def _assert_quoted_credentials_masked(bootstrap: dict[str, object]) -> None:
    sections = bootstrap["non_available_sections"]
    assert sections["survey_assignments"]["message"] == (
        'db rejected {"password": <redacted>, "user": "odp"}'
    )
    assert sections["providers"]["message"] == "provider config {'api_key': <redacted>}"
    assert sections["notices"]["message"] == r"upstream body {\"token\": <redacted>}"
    # Known-token redaction runs before the cut, so no prefix of it survives.
    assert sections["storeOpsIssues"]["message"] == "x" * 225 + "<redacted>" + "yy..."
    assert sections["storeOpsIssues"]["reason_code"] == "OPERATOR_STOREOPSISSUES_UNAVAILABLE"


def test_deterministic_smoke_masks_quoted_and_boundary_secrets_in_operator_sections() -> None:
    DeterministicRuntimeHandler.data_mode = "degraded"
    DeterministicRuntimeHandler.operator_origin_kind = "degraded"
    DeterministicRuntimeHandler.operator_section_meta = _quoted_credential_operator_sections()
    server, url = start_server()
    try:
        checks, report = validator.smoke_checks(
            api_url=url,
            web_url=url,
            expected_sha=EXPECTED_SHA,
            bearer_token=SMOKE_BEARER,
            operator_role="ops-lead",
            operator_subject="smoke-operator",
            operator_tenant="tenant-live",
            correlation_id="corr-operator-quoted-secrets",
            timeout=2,
            api_invoker_token=SMOKE_API_INVOKER,
        )
    finally:
        server.shutdown()
        DeterministicRuntimeHandler.data_mode = "live"
        DeterministicRuntimeHandler.operator_origin_kind = "authoritative"
        DeterministicRuntimeHandler.operator_section_meta = {}

    rendered = json.dumps(report) + json.dumps([[c.name, c.detail] for c in checks])
    for leaked in _quoted_credential_leaks():
        assert leaked not in rendered
    _assert_quoted_credentials_masked(report["operator_bootstrap"])
    by_name = {check.name: check for check in checks}
    assert by_name["smoke:/api/v1/operator/bootstrap:provenance"].ok is False


def test_smoke_cli_report_masks_quoted_and_boundary_secrets_in_operator_sections(
    tmp_path: Path,
) -> None:
    DeterministicRuntimeHandler.data_mode = "degraded"
    DeterministicRuntimeHandler.operator_origin_kind = "degraded"
    DeterministicRuntimeHandler.operator_section_meta = _quoted_credential_operator_sections()
    server, url = start_server()
    report_path = tmp_path / "cloud-run-smoke.json"
    runtime_env_path = tmp_path / "api-env.json"
    runtime_env_path.write_text(
        json.dumps({"ODP_SCHEDULED_INGESTION_TENANT_ID": "tenant-live"}), encoding="utf-8"
    )
    try:
        result = subprocess.run(
            [
                sys.executable,
                str(VALIDATOR_PATH),
                "smoke",
                "--runtime-env-file",
                str(runtime_env_path),
                "--api-url",
                url,
                "--web-url",
                url,
                "--expected-sha",
                EXPECTED_SHA,
                "--smoke-retry-attempts",
                "1",
                "--output",
                str(report_path),
            ],
            cwd=ROOT,
            env=_smoke_cli_env(),
            check=False,
            capture_output=True,
            text=True,
        )
    finally:
        server.shutdown()
        DeterministicRuntimeHandler.data_mode = "live"
        DeterministicRuntimeHandler.operator_origin_kind = "authoritative"
        DeterministicRuntimeHandler.operator_section_meta = {}

    # Degraded stays fail-closed; the report says which sections and why.
    assert result.returncode == 1, result.stdout + result.stderr
    text = report_path.read_text(encoding="utf-8")
    for leaked in _quoted_credential_leaks():
        assert leaked not in text
        assert leaked not in result.stdout + result.stderr
    report = json.loads(text)
    assert report["ok"] is False
    _assert_quoted_credentials_masked(report["operator_bootstrap"])
    provenance = next(
        check
        for check in report["checks"]
        if check["name"] == "smoke:/api/v1/operator/bootstrap:provenance"
    )
    assert "providers:OPERATOR_PROVIDERS_UNAVAILABLE" in provenance["detail"]
    assert "notices:OPERATOR_NOTICES_PARTIAL" in provenance["detail"]


def test_deterministic_smoke_live_operator_bootstrap_report_is_unchanged() -> None:
    DeterministicRuntimeHandler.operator_section_meta = {
        "sections": {
            "stores": {"state": "available", "source": "postgresql", "recordCount": 3},
        },
        "unavailableSections": [],
        "degradedSections": [],
    }
    server, url = start_server()
    try:
        checks, report = run_smoke(url)
    finally:
        server.shutdown()
        DeterministicRuntimeHandler.operator_section_meta = {}

    assert all(check.ok for check in checks)
    assert set(report["operator_bootstrap"]) == {
        "status",
        "data_mode",
        "data_source",
        "origin_kind",
        "tenant_scope",
    }
    by_name = {check.name: check for check in checks}
    assert by_name["smoke:/api/v1/operator/bootstrap:provenance"].detail == (
        "data_mode=live data_source=postgresql"
    )
    assert "sections=" not in by_name["smoke:/api/v1/operator/bootstrap:read_provenance"].detail


def test_workflows_do_not_reference_secrets_in_step_if() -> None:
    for workflow in WORKFLOWS:
        text = workflow.read_text(encoding="utf-8")
        if_lines = [line for line in text.splitlines() if line.strip().startswith("if:")]
        assert all("secrets." not in line for line in if_lines)
        # Federated identity used to be asserted here as `env.HAS_WIF`, a
        # var-derived boolean that also gated the auth steps via `if:`. In a
        # job with no `environment:` binding that boolean is always false, so
        # the guard skipped authentication instead of refusing. The presence
        # check now runs as a fail-closed step inside each bound job.
        assert "delivery_toolchain/release/check_release_environment.py" in text
        assert "env.HAS_WIF" not in text
        assert "GCP_SA_KEY" not in text
        assert "ODP_OPERATOR_SMOKE_SERVICE_ACCOUNT" in text
        assert 'ODP_REQUIRE_LIVE_DATA: "true"' in text
        assert "ODP_DATA_BINDING_MODE: live" in text
        assert "ODP_PERSISTENCE: postgresql" in text
        assert "ODP_FORECAST_ENGINE: ${{ vars.ODP_FORECAST_ENGINE }}" in text
        assert "ODP_FORECAST_MODEL: ${{ vars.ODP_FORECAST_MODEL }}" in text
        assert "ODP_CLOUD_RUN_MIGRATION_JOB" in text
        assert "ODP_CLOUD_RUN_WORKER_JOB" in text
        assert "ODP_CLOUD_RUN_SCHEDULER_JOB" in text
        assert "ODP_CLOUD_SCHEDULER_SERVICE_ACCOUNT" in text
        assert "ODP_WORKER_CRON" in text
        assert "ODP_SCHEDULER_CRON" in text
        assert "ODP_PRODUCTION_PROVIDER_IDS" not in text
        assert "ODP_EXTERNAL_PROVIDER_PROBE_TIMEOUT_SECONDS" not in text
        assert "ODP_EXTERNAL_PROVIDER_MODE" in text
        assert "ODP_EXTERNAL_PROVIDER_MODE: disabled" in text
        assert "ODP_COMPETITOR_MANUAL_SOURCE_STATUS: disabled" in text
        assert "ODP_COMPETITOR_MANUAL_SOURCE_ATTESTATION_SECRET" not in text
        assert "validate_cloud_run_live_deployment.py preflight" in text
        assert "ODP_OPERATOR_SMOKE_BEARER_TOKEN" not in text
        assert "ODP_AUTH_JWKS_URI" in text
        assert "ODP_POI_PROVIDER_URL" not in text
        assert "ODP_ADMIN_BOUNDARY_PROVIDER_URL" not in text
        assert "ODP_LISTING_PROVIDER_FEED_URL" not in text
        assert "ODP_GEOCODE_PROVIDER_URL" not in text
        assert "ODP_LISTING_PROVIDER_API_KEY_SECRET" not in text
        assert "ODP_POI_PROVIDER_API_KEY_SECRET" not in text
        assert "ODP_GEOCODE_PROVIDER_API_KEY_SECRET" not in text
        assert "ODP_ADMIN_BOUNDARY_PROVIDER_TOKEN_SECRET" not in text
        assert "ODP_WEB_OIDC_CLIENT_ID" in text
        assert "ODP_WEB_OIDC_CLIENT_SECRET_SECRET" in text
        assert "ODP_WEB_SESSION_SECRET_SECRET" in text


def test_dev_workflow_bootstraps_locked_dependencies_before_preflight() -> None:
    """ODP-DEPLOY-PREFLIGHT-CONFIG-001: the preflight's repository capability
    checks import the real provider registry (httpx and friends), so the deploy
    job must materialize the locked project environment before the preflight
    runs — and must run the preflight inside that environment, not on the
    runner's bare system python3 where the import fails and the deploy dies on
    a dependency error instead of a real gate.
    """
    text = (ROOT / ".github/workflows/deploy-dev.yml").read_text(encoding="utf-8")

    sync = text.index("uv sync --frozen")
    preflight = text.index("validate_cloud_run_live_deployment.py preflight")
    assert sync < preflight
    assert (
        "uv run --frozen python "
        "product_ops/deployment/validate_cloud_run_live_deployment.py preflight" in text
    )
    assert "python3 product_ops/deployment/validate_cloud_run_live_deployment.py" not in text


def test_deploy_script_preflights_before_build_and_uses_secret_references() -> None:
    text = DEPLOY_SCRIPT.read_text(encoding="utf-8")

    assert text.index("validate_cloud_run_live_deployment.py preflight") < text.index(
        "docker build"
    )
    assert text.index('execute_job "migration" "${MIGRATION_CANDIDATE_JOB}"') < text.index(
        'gcloud run deploy "${API_SERVICE}"'
    )
    assert 'gcloud run jobs deploy "${MIGRATION_CANDIDATE_JOB}"' in text
    assert 'gcloud run jobs deploy "${WORKER_CANDIDATE_JOB}"' in text
    assert 'gcloud run jobs deploy "${SCHEDULER_CANDIDATE_JOB}"' in text
    assert 'execute_job "worker" "${WORKER_CANDIDATE_JOB}"' in text
    assert 'execute_job "scheduler" "${SCHEDULER_CANDIDATE_JOB}"' in text
    assert 'source product_ops/deployment/cloud_run_release_traffic.sh' in text
    assert "gcloud scheduler jobs" in TRAFFIC_SHELL_HELPER.read_text(encoding="utf-8")
    assert "jobs-smoke" in text
    assert "validate_cloud_run_live_deployment.py smoke" in text
    assert "validate_cloud_run_live_deployment.py compatibility-smoke" in text
    assert text.count("--no-traffic") == 2
    assert text.count('--revision-suffix="${REVISION_SUFFIX}"') == 2
    assert '--tag="${API_REVISION_TAG}"' in text
    assert '--tag="${WEB_REVISION_TAG}"' in text
    assert "handle_deployment_exit" in text
    assert "rollback_release_traffic" in text
    assert text.index('capture_service_traffic "${API_SERVICE}"') < text.index(
        'gcloud run jobs deploy "${MIGRATION_CANDIDATE_JOB}"'
    )
    migration_gate = text.rindex("run_migration_compatibility_gate")
    candidate_smoke = text.index("validate_cloud_run_live_deployment.py smoke")
    api_cut = text.index('promote_service_traffic "${API_SERVICE}"')
    web_cut = text.index('promote_service_traffic "${WEB_SERVICE}"')
    committed = text.index("DEPLOYMENT_COMMITTED=true")
    assert migration_gate < candidate_smoke < api_cut < web_cut < committed
    # One pause per trigger, after the rollback trap is armed and before the
    # migration gate (DEV-FIX-3FB6A5909C6DFD6D).
    armed = text.index("\nROLLBACK_ARMED=true\n")
    scheduler_armed = text.index("\nSCHEDULER_ROLLBACK_ARMED=true\n")
    for name in ("SCHEDULER", "WORKER"):
        pause = f'pause_scheduler_trigger "${{{name}_SCHEDULE_NAME}}"'
        assert text.count(pause) == 1
        assert armed < scheduler_armed < text.index(pause) < text.index("\nwait_for_trigger_jobs_idle ")
    assert text.index("\nwait_for_trigger_jobs_idle ") < migration_gate
    assert text.index('--output "${LIVE_E2E_REPORT}"') < text.index(
        'resume_scheduler_trigger "${SCHEDULER_SCHEDULE_NAME}"'
    ) < committed
    assert "upsert_scheduler_trigger()" not in text
    assert '--set-secrets="${API_SECRET_BINDINGS}"' in text
    assert '--set-secrets="${WEB_SECRET_BINDINGS}"' in text
    assert "ODAY_DATABASE_URL=${ODAY_DATABASE_URL_SECRET}" in text
    assert "ODP_WEB_OIDC_CLIENT_SECRET=${ODP_WEB_OIDC_CLIENT_SECRET_SECRET}" in text
    assert "ODP_WEB_SESSION_SECRET=${ODP_WEB_SESSION_SECRET_SECRET}" in text
    assert "ODP_AUTH_PRINCIPAL_MAP=${ODP_AUTH_PRINCIPAL_MAP_SECRET}" in text
    assert '--impersonate-service-account="${ODP_OPERATOR_SMOKE_SERVICE_ACCOUNT}"' in text
    assert "::add-mask::${ODP_OPERATOR_SMOKE_BEARER_TOKEN}" in text
    assert "ODAY_RELEASE_SHA" in text
    assert "ODP_REQUIRE_LIVE_DATA" in text
    assert "ODP_PERSISTENCE" in text
    assert '"ODP_POI_PROVIDER_URL"' not in text
    assert '"ODP_ADMIN_BOUNDARY_PROVIDER_URL"' not in text
    assert 'case "${provider_id}" in' not in text
    assert ': "${ODP_FORECAST_ENGINE:?' in text
    assert ': "${ODP_FORECAST_MODEL:?' in text
    assert '"ODP_FORECAST_ENGINE",' in text
    assert '"ODP_FORECAST_MODEL",' in text
    assert ('API_SERVICE_AUDIENCE="$(service_snapshot_url "${API_CANDIDATE_DESCRIPTION}")"') in text
    assert ('python3 - "${WEB_ENV_FILE}" "${API_URL}" "${API_SERVICE_AUDIENCE}" <<\'PY\'') in text
    assert '"ODP_API_BASE_URL": sys.argv[2],' in text
    assert '"ODP_API_SERVICE_AUDIENCE": sys.argv[3],' in text
    assert text.count('--env-vars-file="${API_ENV_FILE}"') == 4
    assert 'gcloud run jobs deploy "${MIGRATION_CANDIDATE_JOB}"' in text
    assert 'gcloud run jobs deploy "${SCHEDULER_CANDIDATE_JOB}"' in text
    assert 'gcloud run jobs deploy "${WORKER_CANDIDATE_JOB}"' in text
    assert text.index("validate_cloud_run_live_deployment.py smoke") < text.index(
        'upsert_scheduler_trigger \\\n  "${SCHEDULER_SCHEDULE_NAME}"'
    )
    assert "restore_scheduler_trigger" in text
    assert "ODP_PRODUCTION_PROVIDER_IDS" not in text
    assert "ODP_EXTERNAL_PROVIDER_PROBE_TIMEOUT_SECONDS" not in text
    assert '"ODP_EXTERNAL_PROVIDER_MODE",' in text
    assert "ODP_COMPETITOR_MANUAL_SOURCE_ATTESTATION" not in text
    assert "oday-local" not in text
    assert "postgresql://" not in text

    result = subprocess.run(
        ["bash", "-n", str(DEPLOY_SCRIPT)],
        cwd=ROOT,
        check=False,
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, result.stderr


REVISION_RELEASE_SHA = "4fc05643b17165d54ef841d5d1343bafed94a02f"
REVISION_NAME_PATTERN = re.compile(r"[a-z]([-a-z0-9]*[a-z0-9])?")


def _run_release_naming(
    name: str, *args: str, **env: str
) -> subprocess.CompletedProcess[str]:
    """Execute one of the deploy script's own revision-naming functions."""
    function = _extract_shell_function(DEPLOY_SCRIPT.read_text(encoding="utf-8"), name)
    environment = {
        key: value
        for key, value in os.environ.items()
        if key not in {"GITHUB_ACTIONS", "GITHUB_RUN_ID", "GITHUB_RUN_ATTEMPT"}
    }
    environment.update({"ODAY_RELEASE_SHA": REVISION_RELEASE_SHA, **env})
    return subprocess.run(
        [
            "bash",
            "-c",
            f'set -euo pipefail\n{function}{name} "$@"',
            "bash",
            *args,
        ],
        cwd=ROOT,
        env=environment,
        check=False,
        capture_output=True,
        text=True,
    )


def _run_release_revision_suffix(*services: str, **env: str) -> subprocess.CompletedProcess[str]:
    return _run_release_naming("release_revision_suffix", *services, **env)


def _run_release_revision_tag(
    suffix: str, *services: str, **env: str
) -> subprocess.CompletedProcess[str]:
    return _run_release_naming("release_revision_tag", suffix, *services, **env)


def test_revision_suffix_is_defined_once_and_shared_by_api_and_web() -> None:
    """ODP-CLOUD-RUN-REVISION-SUFFIX-PER-ATTEMPT-001: one definition, both deploys."""
    text = DEPLOY_SCRIPT.read_text(encoding="utf-8")

    assignments = re.findall(r"^\s*REVISION_SUFFIX=.*$", text, flags=re.MULTILINE)
    assert assignments == [
        'REVISION_SUFFIX="$(release_revision_suffix "${API_SERVICE}" "${WEB_SERVICE}")"'
    ]
    assert text.count('--revision-suffix="${REVISION_SUFFIX}"') == 2
    assert "--revision-suffix=" not in text.replace('--revision-suffix="${REVISION_SUFFIX}"', "")
    tags = re.findall(r"^\s*(?:API_|WEB_)?REVISION_TAG=.*$", text, flags=re.MULTILINE)
    assert tags == [
        'REVISION_TAG="$(release_revision_tag "${REVISION_SUFFIX}" "${API_SERVICE}" "${WEB_SERVICE}")"',
        'API_REVISION_TAG="${REVISION_TAG}"',
        'WEB_REVISION_TAG="${REVISION_TAG}"',
    ]
    assert text.count('--tag="${API_REVISION_TAG}"') == 1
    assert text.count('--tag="${WEB_REVISION_TAG}"') == 1
    # Both candidates are checked against the pre-deploy snapshot after it is
    # captured and before the first Cloud Run mutation (the migration job).
    guards = [
        'assert_candidate_unused "${API_TRAFFIC_SNAPSHOT}" "${API_REVISION_TAG}" '
        '"${API_SERVICE}-${REVISION_SUFFIX}"',
        'assert_candidate_unused "${WEB_TRAFFIC_SNAPSHOT}" "${WEB_REVISION_TAG}" '
        '"${WEB_SERVICE}-${REVISION_SUFFIX}"',
    ]
    for guard in guards:
        assert text.count(guard) == 1
        assert text.index('capture_service_traffic "${WEB_SERVICE}"') < text.index(guard)
        assert text.index(guard) < text.index('gcloud run jobs deploy "${MIGRATION_CANDIDATE_JOB}"')
    # Resolved after the read-only preflight and before the first Cloud Run mutation.
    assignment = text.index(assignments[0])
    assert text.index("validate_cloud_run_live_deployment.py preflight") < assignment
    assert assignment < text.index('gcloud run jobs deploy "${MIGRATION_CANDIDATE_JOB}"')
    assert assignment < text.index('gcloud run deploy "${API_SERVICE}"')


def test_revision_suffix_differs_per_github_run_attempt_for_the_same_sha() -> None:
    first = _run_release_revision_suffix(
        "oday-api",
        "oday-web",
        GITHUB_ACTIONS="true",
        GITHUB_RUN_ID="40598998837",
        GITHUB_RUN_ATTEMPT="1",
    )
    retry = _run_release_revision_suffix(
        "oday-api",
        "oday-web",
        GITHUB_ACTIONS="true",
        GITHUB_RUN_ID="40598998837",
        GITHUB_RUN_ATTEMPT="2",
    )
    rerun = _run_release_revision_suffix(
        "oday-api",
        "oday-web",
        GITHUB_ACTIONS="true",
        GITHUB_RUN_ID="40611111111",
        GITHUB_RUN_ATTEMPT="1",
    )

    assert (first.returncode, retry.returncode, rerun.returncode) == (0, 0, 0), (
        first.stderr + retry.stderr + rerun.stderr
    )
    assert first.stdout == "4fc05643b171-r40598998837-a1"
    assert retry.stdout == "4fc05643b171-r40598998837-a2"
    assert rerun.stdout == "4fc05643b171-r40611111111-a1"
    # The failed attempt-2 name from Runtime Release run 40598998837 is gone.
    assert "oday-api-release-4fc05643b171" not in {
        f"oday-api-{result.stdout}" for result in (first, retry, rerun)
    }


def test_revision_suffix_outside_github_actions_is_explicit_and_time_bound() -> None:
    before = int(time.time())
    result = _run_release_revision_suffix("oday-api", "oday-web")
    after = int(time.time())

    assert result.returncode == 0, result.stderr
    match = re.fullmatch(r"4fc05643b171-l([0-9]+)-p([0-9]+)", result.stdout)
    assert match, result.stdout
    assert before <= int(match.group(1)) <= after
    # A local name can never take the form an Actions attempt uses.
    assert "-r" not in result.stdout


def test_local_revision_suffixes_started_in_the_same_second_differ(tmp_path: Path) -> None:
    """Two local attempts in one fixed second are told apart by the deploy shell."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    fake_date = bin_dir / "date"
    fake_date.write_text("#!/bin/sh\necho 1793180000\n", encoding="utf-8")
    fake_date.chmod(0o755)
    path = f"{bin_dir}:{os.environ.get('PATH', '')}"

    first = _run_release_revision_suffix("oday-api", "oday-web", PATH=path)
    second = _run_release_revision_suffix("oday-api", "oday-web", PATH=path)

    assert (first.returncode, second.returncode) == (0, 0), first.stderr + second.stderr
    for result in (first, second):
        assert re.fullmatch(r"4fc05643b171-l1793180000-p[0-9]+", result.stdout), result.stdout
    assert first.stdout != second.stdout
    tags = [_run_release_revision_tag(r.stdout, "oday-api", "oday-web") for r in (first, second)]
    assert all(tag.returncode == 0 for tag in tags), [tag.stderr for tag in tags]


def test_candidate_tag_names_the_attempt_and_keeps_the_release_prefix() -> None:
    suffixes = [
        "4fc05643b171-r40598998837-a1",
        "4fc05643b171-r40598998837-a2",
        "4fc05643b171-r40611111111-a1",
        "4fc05643b171-l1793180000-p4242",
    ]
    tags = [_run_release_revision_tag(suffix, "oday-api", "oday-web") for suffix in suffixes]

    assert all(tag.returncode == 0 for tag in tags), [tag.stderr for tag in tags]
    for suffix, tag in zip(suffixes, tags, strict=True):
        digest = hashlib.sha256(suffix.encode()).hexdigest()[:4]
        assert tag.stdout == f"candidate-4fc05643b17165d5-{digest}"
        assert REVISION_NAME_PATTERN.fullmatch(tag.stdout)
    assert len({tag.stdout for tag in tags}) == len(suffixes)
    # Deterministic: the same attempt always names the same tag.
    again = _run_release_revision_tag(suffixes[1], "oday-api", "oday-web")
    assert again.stdout == tags[1].stdout


@pytest.mark.parametrize(
    ("service", "fits"),
    [
        ("oday-api", True),
        ("oday-prod-api", True),  # infra/terraform/cloud_run.tf, environment=prod
        ("oday-prod-web", True),
        ("s" * 15, True),
        ("s" * 16, False),
    ],
)
def test_candidate_tag_fits_the_tagged_url_host(service: str, fits: bool) -> None:
    result = _run_release_revision_tag("4fc05643b171-r40598998837-a2", "oday-api", service)

    if fits:
        assert result.returncode == 0, result.stderr
        # <tag>---<service>-<10-character hash>-<2-character region> is one DNS label.
        assert len(f"{result.stdout}---{service}-abcdefghij-de") <= 63
    else:
        assert result.returncode == 1
        assert result.stdout == ""
        assert "exceed the 46 characters" in result.stderr


@pytest.mark.parametrize(
    "env",
    [
        {"GITHUB_ACTIONS": "true"},
        {"GITHUB_ACTIONS": "true", "GITHUB_RUN_ID": "40598998837"},
        {"GITHUB_RUN_ID": "40598998837"},
        {"GITHUB_RUN_ATTEMPT": "2"},
        {"GITHUB_RUN_ID": "40598998837", "GITHUB_RUN_ATTEMPT": "0"},
        {"GITHUB_RUN_ID": "4059899883x", "GITHUB_RUN_ATTEMPT": "1"},
    ],
)
def test_revision_suffix_refuses_partial_github_attempt_identity(env: dict[str, str]) -> None:
    result = _run_release_revision_suffix("oday-api", "oday-web", **env)

    assert result.returncode == 1
    assert result.stdout == ""
    assert "GITHUB_RUN_ID and GITHUB_RUN_ATTEMPT" in result.stderr


@pytest.mark.parametrize(
    ("api_service", "web_service"),
    [
        ("oday-api", "oday-web"),  # dev (Runtime Release run 40598998837)
        ("oday-prod-api", "oday-prod-web"),  # infra/terraform/cloud_run.tf, environment=prod
    ],
)
def test_revision_names_for_deployed_services_fit_cloud_run_limit(
    api_service: str, web_service: str
) -> None:
    # A two-digit attempt and a run id one digit longer than today's leave headroom.
    result = _run_release_revision_suffix(
        api_service,
        web_service,
        GITHUB_ACTIONS="true",
        GITHUB_RUN_ID="405989988370",
        GITHUB_RUN_ATTEMPT="50",
    )

    assert result.returncode == 0, result.stderr
    for service in (api_service, web_service):
        revision = f"{service}-{result.stdout}"
        assert len(revision) <= 63, revision
        assert REVISION_NAME_PATTERN.fullmatch(revision), revision


def test_revision_suffix_refuses_a_name_cloud_run_would_reject() -> None:
    longest = "s" * 34
    attempt = {"GITHUB_RUN_ID": "40598998837", "GITHUB_RUN_ATTEMPT": "2"}

    fits = _run_release_revision_suffix("oday-api", longest, **attempt)
    too_long = _run_release_revision_suffix("oday-api", longest + "s", **attempt)
    uppercase = _run_release_revision_suffix("Oday-api", "oday-web", **attempt)

    assert fits.returncode == 0, fits.stderr
    assert len(f"{longest}-{fits.stdout}") == 63
    assert too_long.returncode == 1
    assert too_long.stdout == ""
    assert f"'{longest}s-4fc05643b171-r40598998837-a2' (64 characters)" in too_long.stderr
    assert uppercase.returncode == 1
    assert "Oday-api-4fc05643b171-r40598998837-a2" in uppercase.stderr


def test_release_traffic_check_still_accepts_the_deploy_script() -> None:
    checks = {check.name: check for check in validator.repository_capability_checks(ROOT)}

    assert checks["repository:release_traffic"].ok, checks["repository:release_traffic"].detail


def _traffic_description(
    *,
    service_url: str = "https://service.example.test",
    traffic: list[dict[str, object]] | None = None,
) -> dict[str, object]:
    return {
        "status": {
            "url": service_url,
            "traffic": traffic
            or [
                {"revisionName": "service-old-a", "percent": 80},
                {"revisionName": "service-old-b", "percent": 20},
            ],
        }
    }


def test_traffic_helper_refuses_a_candidate_the_service_already_has() -> None:
    description = _traffic_description(
        traffic=[
            {"revisionName": "oday-api-4fc05643b171-r1-a1", "percent": 100},
            {
                "revisionName": "oday-api-4fc05643b171-r1-a1",
                "tag": "candidate-4fc05643b17165d5-aaaa",
                "url": "https://candidate-4fc05643b17165d5-aaaa---oday-api.example.test",
            },
        ]
    )

    traffic_helper.assert_candidate_unused(
        description, "candidate-4fc05643b17165d5-bbbb", "oday-api-4fc05643b171-r1-a2"
    )
    traffic_helper.assert_candidate_unused(
        traffic_helper.absent_snapshot("oday-api"),
        "candidate-4fc05643b17165d5-aaaa",
        "oday-api-4fc05643b171-r1-a1",
    )
    with pytest.raises(ValueError, match="would move it off"):
        traffic_helper.assert_candidate_unused(
            description, "candidate-4fc05643b17165d5-aaaa", "oday-api-4fc05643b171-r1-a2"
        )
    with pytest.raises(ValueError, match="already exists"):
        traffic_helper.assert_candidate_unused(
            description, "candidate-4fc05643b17165d5-bbbb", "oday-api-4fc05643b171-r1-a1"
        )
    with pytest.raises(ValueError, match="missing status.traffic"):
        traffic_helper.assert_candidate_unused({"status": {}}, "tag", "revision")


def test_traffic_helper_resolves_tagged_revision_and_exact_restore_split() -> None:
    description = _traffic_description(
        traffic=[
            {"revisionName": "service-old", "percent": 100},
            {
                "revisionName": "service-release-abc123",
                "percent": 0,
                "tag": "candidate-abc123",
                "url": "https://candidate-abc123.example.test",
            },
        ]
    )

    assert traffic_helper.tagged_target(description, "candidate-abc123") == (
        "service-release-abc123",
        "https://candidate-abc123.example.test",
    )
    assert traffic_helper.restore_traffic_argument(description) == "service-old=100"


def test_traffic_helper_records_an_explicit_absent_bootstrap_snapshot() -> None:
    snapshot = traffic_helper.absent_snapshot("oday-api")

    assert snapshot == {
        "schema_version": 1,
        "kind": "cloud-run-service-traffic-snapshot",
        "exists": False,
        "service": "oday-api",
    }
    assert traffic_helper.is_present(snapshot) is False
    assert traffic_helper.service_url(snapshot) == ""
    assert traffic_helper.is_present(_traffic_description()) is True


def test_bootstrap_compatibility_cli_writes_not_applicable_receipt(tmp_path: Path) -> None:
    report_path = tmp_path / "cloud-run-bootstrap-compatibility.json"
    result = subprocess.run(
        [
            sys.executable,
            str(VALIDATOR_PATH),
            "bootstrap-compatibility",
            "--environment",
            "dev",
            "--release-sha",
            EXPECTED_SHA,
            "--output",
            str(report_path),
        ],
        cwd=ROOT,
        check=False,
        capture_output=True,
        text=True,
    )

    assert result.returncode == 0, result.stdout + result.stderr
    report = json.loads(report_path.read_text(encoding="utf-8"))
    assert report["ok"] is True
    assert report["bootstrap"] is True
    assert report["previous_services"] == {"api": "absent", "web": "absent"}
    assert report["secret_values_redacted"] is True


def test_rollback_attempts_both_services_and_returns_nonzero_on_partial_failure(
    tmp_path: Path,
) -> None:
    api_snapshot = tmp_path / "api.json"
    web_snapshot = tmp_path / "web.json"
    api_snapshot.write_text(json.dumps(_traffic_description()), encoding="utf-8")
    web_snapshot.write_text(json.dumps(_traffic_description()), encoding="utf-8")

    gcloud_log = tmp_path / "gcloud.log"
    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    fake_gcloud = fake_bin / "gcloud"
    fake_gcloud.write_text(
        """#!/usr/bin/env bash
printf '%s\n' "$*" >>"${GCLOUD_LOG}"
if [ "${4:-}" = "${FAIL_SERVICE:-}" ]; then
  exit 17
fi
""",
        encoding="utf-8",
    )
    fake_gcloud.chmod(0o755)

    command = (
        f'source "{TRAFFIC_SHELL_HELPER}"\n'
        'rollback_release_traffic "api-service" '
        f'"{api_snapshot}" "web-service" "{web_snapshot}"\n'
    )
    env = {
        **os.environ,
        "PATH": f"{fake_bin}:{os.environ['PATH']}",
        "GCLOUD_LOG": str(gcloud_log),
        "FAIL_SERVICE": "api-service",
        "GCP_PROJECT": "test-project",
        "GCP_REGION": "test-region",
        "ODP_TRAFFIC_HELPER": str(TRAFFIC_HELPER_PATH),
    }
    result = subprocess.run(
        ["bash", "-c", command],
        cwd=ROOT,
        env=env,
        check=False,
        capture_output=True,
        text=True,
    )

    assert result.returncode != 0
    calls = gcloud_log.read_text(encoding="utf-8").splitlines()
    assert any("update-traffic api-service" in call for call in calls)
    assert any("update-traffic web-service" in call for call in calls)
    assert all("--to-revisions=service-old-a=80,service-old-b=20" in call for call in calls if "update-traffic" in call)


def test_bootstrap_rollback_deletes_service_that_was_previously_absent(
    tmp_path: Path,
) -> None:
    snapshot = tmp_path / "api.json"
    snapshot.write_text(
        json.dumps(traffic_helper.absent_snapshot("api-service")),
        encoding="utf-8",
    )

    gcloud_log = tmp_path / "gcloud.log"
    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    fake_gcloud = fake_bin / "gcloud"
    fake_gcloud.write_text(
        """#!/usr/bin/env bash
printf '%s\n' "$*" >>"${GCLOUD_LOG}"
if [ "${1:-} ${2:-} ${3:-}" = "run services delete" ]; then
  touch "${GCLOUD_LOG}.deleted"
fi
if [ "${1:-} ${2:-} ${3:-}" = "run services list" ] && [ ! -e "${GCLOUD_LOG}.deleted" ]; then
  printf '%s\n' "api-service"
fi
""",
        encoding="utf-8",
    )
    fake_gcloud.chmod(0o755)

    command = (
        f'source "{TRAFFIC_SHELL_HELPER}"\n'
        f'restore_service_traffic "api-service" "{snapshot}"\n'
    )
    result = subprocess.run(
        ["bash", "-c", command],
        cwd=ROOT,
        env={
            **os.environ,
            "PATH": f"{fake_bin}:{os.environ['PATH']}",
            "GCLOUD_LOG": str(gcloud_log),
            "GCP_PROJECT": "test-project",
            "GCP_REGION": "test-region",
            "ODP_TRAFFIC_HELPER": str(TRAFFIC_HELPER_PATH),
        },
        check=False,
        capture_output=True,
        text=True,
    )

    assert result.returncode == 0, result.stdout + result.stderr
    calls = gcloud_log.read_text(encoding="utf-8").splitlines()
    assert any("run services list" in call for call in calls)
    assert any("run services delete api-service" in call for call in calls)
    assert all("update-traffic" not in call for call in calls)


def _scheduler_restore_spy(
    tmp_path: Path, snapshot: Path, *, fail_readback: bool = False,
) -> tuple[dict[str, str], Path, Path]:
    from tests.ops.test_bluegreen_release import FAKE_RELEASE_GCLOUD
    payload = json.loads(snapshot.read_text())
    trigger = payload["name"].rsplit("/", 1)[-1]
    state_path = tmp_path / "scheduler-state.json"
    state_path.write_text(json.dumps({
        "triggers": {trigger: payload}, "jobs": {}, "executions": {},
        "control": {"fail_describe_purpose": "verify_scheduler_snapshot"} if fail_readback else {},
    }))
    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    fake_gcloud = fake_bin / "gcloud"
    fake_gcloud.write_text(f"#!{sys.executable}\n" + FAKE_RELEASE_GCLOUD.split("\n", 1)[1])
    fake_gcloud.chmod(0o755)
    log = tmp_path / "gcloud.log"
    return {
        "PATH": f"{fake_bin}:{os.environ['PATH']}",
        "RELEASE_CLOUD_STATE": str(state_path), "RELEASE_CLOUD_LOG": str(log),
        "ODP_TEST_GCLOUD_BIN": str(fake_gcloud),
    }, state_path, log


_SCHEDULER_RESTORE_SPY = r'''
gcloud() {
  ODP_TEST_GCLOUD_PURPOSE="${FUNCNAME[*]}" "$ODP_TEST_GCLOUD_BIN" "$@"
}
'''


# Runs the fake gcloud but stops it while the file it is saving is open and still
# empty. Arguments: a file to create at that point, a file to wait for, the command.
_HELD_WRITE_RUNNER = r'''
import runpy, sys, time
from pathlib import Path
opened, finish = Path(sys.argv[1]), Path(sys.argv[2])
def held_write_text(self, text, *args, **kwargs):
    with self.open("w") as stream:
        opened.touch()
        while not finish.exists():
            time.sleep(0.01)
        return stream.write(text)
Path.write_text = held_write_text
sys.argv = sys.argv[3:]
runpy.run_path(sys.argv[0], run_name="__main__")
'''


def test_fake_gcloud_never_shows_another_process_a_half_saved_state(tmp_path: Path) -> None:
    """A killed release leaves a gcloud that saves while the closing step reads."""
    snapshot = tmp_path / "scheduler.json"
    snapshot.write_text(json.dumps(
        {"name": "projects/p/locations/r/jobs/worker-trigger", "state": "ENABLED"}
    ))
    cloud_env, state_path, _ = _scheduler_restore_spy(tmp_path, snapshot)
    env = {**os.environ, **cloud_env}
    gcloud = cloud_env["ODP_TEST_GCLOUD_BIN"]
    before = state_path.read_text()
    opened, finish = tmp_path / "opened", tmp_path / "finish"

    def described() -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [gcloud, "scheduler", "jobs", "describe", "worker-trigger"],
            env=env, check=False, capture_output=True, text=True,
        )

    writer = subprocess.Popen(
        [sys.executable, "-c", _HELD_WRITE_RUNNER, str(opened), str(finish),
         gcloud, "scheduler", "jobs", "pause", "worker-trigger"], env=env,
    )
    try:
        while not opened.exists():
            assert writer.poll() is None, "the fake gcloud ended without a held save"
            time.sleep(0.01)
        during, during_text = described(), state_path.read_text()
    finally:
        finish.touch()
        status = writer.wait(timeout=60)

    assert during.returncode == 0, during.stderr
    assert json.loads(during.stdout)["state"] == "ENABLED"
    assert during_text == before
    assert status == 0
    after = described()
    assert after.returncode == 0, after.stderr
    assert json.loads(after.stdout)["state"] == "PAUSED"
    assert list(tmp_path.glob(f"{state_path.name}*")) == [state_path]


def test_scheduler_trigger_restore_uses_recorded_target_and_schedule(
    tmp_path: Path,
) -> None:
    snapshot = tmp_path / "scheduler.json"
    snapshot.write_text(
        json.dumps(
            {
                "name": "projects/test-project/locations/test-region/jobs/worker-trigger",
                "schedule": "17 * * * *",
                "timeZone": "Asia/Taipei",
                "state": "PAUSED",
                "httpTarget": {
                    "uri": "https://run.googleapis.com/v2/projects/test-project/locations/test-region/jobs/old-job:run",
                    "oauthToken": {
                        "serviceAccountEmail": "scheduler@example.test",
                        "scope": "https://www.googleapis.com/auth/cloud-platform",
                    },
                },
            }
        ),
        encoding="utf-8",
    )
    cloud_env, state_path, gcloud_log = _scheduler_restore_spy(tmp_path, snapshot)
    command = (
        f'source "{TRAFFIC_SHELL_HELPER}"\n'
        + _SCHEDULER_RESTORE_SPY
        + f'restore_scheduler_trigger "worker-trigger" "{snapshot}"\n'
    )
    result = subprocess.run(
        ["bash", "-c", command],
        cwd=ROOT,
        env={
            **os.environ,
            **cloud_env,
            "GCLOUD_LOG": str(gcloud_log),
            "GCP_PROJECT": "test-project",
            "GCP_REGION": "test-region",
            "ODP_SCHEDULER_HELPER": str(SCHEDULER_HELPER_PATH),
        },
        check=False,
        capture_output=True,
        text=True,
    )

    assert result.returncode == 0, result.stderr
    call = "\n".join(" ".join(json.loads(line)) for line in gcloud_log.read_text(encoding="utf-8").splitlines())
    assert "scheduler jobs update http worker-trigger" in call
    assert "--schedule=17 * * * *" in call
    assert "/jobs/old-job:run" in call
    actual = json.loads(state_path.read_text())["triggers"]["worker-trigger"]
    assert actual["schedule"] == "17 * * * *" and actual["timeZone"] == "Asia/Taipei"
    assert actual["httpTarget"]["uri"].endswith("/jobs/old-job:run")


def test_scheduler_trigger_restore_supports_oidc_token(tmp_path: Path) -> None:
    snapshot = tmp_path / "scheduler.json"
    snapshot.write_text(
        json.dumps(
            {
                "name": "projects/test-project/locations/test-region/jobs/worker-trigger",
                "schedule": "0 * * * *",
                "timeZone": "Asia/Taipei",
                "state": "ENABLED",
                "httpTarget": {
                    "uri": "https://run.googleapis.com/v2/projects/test-project/locations/test-region/jobs/worker-job:run",
                    "httpMethod": "POST",
                    "headers": {
                        "Content-Type": "application/json",
                        "User-Agent": "Google-Cloud-Scheduler",
                    },
                    "body": "e30=",
                    "oidcToken": {
                        "serviceAccountEmail": "scheduler-sa@example.test",
                        "audience": "https://run.googleapis.com/v2/projects/test-project/locations/test-region/jobs/worker-job:run",
                    },
                },
                "retryConfig": {
                    "maxRetryAttempts": 3,
                    "maxRetryDuration": "1800s",
                    "minBackoffDuration": "10s",
                    "maxBackoffDuration": "600s",
                    "maxDoublings": 3,
                },
            }
        ),
        encoding="utf-8",
    )
    gcloud_log = tmp_path / "gcloud.log"
    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    fake_gcloud = fake_bin / "gcloud"
    fake_gcloud.write_text(
        f"""#!/usr/bin/env bash
printf '%s\\n' "$*" >>"${{GCLOUD_LOG}}"
if [[ "$*" == *"scheduler jobs list"* ]]; then
  echo "projects/test-project/locations/test-region/jobs/worker-trigger"
fi
if [[ "$*" == *"scheduler jobs pause"* ]]; then touch "${{GCLOUD_LOG}}.paused"; fi
if [[ "$*" == *"scheduler jobs resume"* ]]; then rm -f "${{GCLOUD_LOG}}.paused"; fi
if [[ "$*" == *"scheduler jobs describe"* && "$*" == *"--format=json"* ]]; then
  python3 - "{snapshot}" "${{GCLOUD_LOG}}.paused" <<'PY'
import json, os, sys
payload = json.load(open(sys.argv[1]))
if os.path.exists(sys.argv[2]):
    payload["state"] = "PAUSED"
print(json.dumps(payload))
PY
fi
""",
        encoding="utf-8",
    )
    fake_gcloud.chmod(0o755)
    command = (
        f'source "{TRAFFIC_SHELL_HELPER}"\n'
        f'restore_scheduler_trigger "worker-trigger" "{snapshot}"\n'
    )
    result = subprocess.run(
        ["bash", "-c", command],
        cwd=ROOT,
        env={
            **os.environ,
            "PATH": f"{fake_bin}:{os.environ['PATH']}",
            "GCLOUD_LOG": str(gcloud_log),
            "GCP_PROJECT": "test-project",
            "GCP_REGION": "test-region",
            "ODP_SCHEDULER_HELPER": str(SCHEDULER_HELPER_PATH),
        },
        check=False,
        capture_output=True,
        text=True,
    )

    assert result.returncode == 0, result.stderr
    call = gcloud_log.read_text(encoding="utf-8")
    assert "--oidc-service-account-email=scheduler-sa@example.test" in call
    assert "--oidc-token-audience=https://run.googleapis.com/v2/projects/test-project/locations/test-region/jobs/worker-job:run" in call
    assert "--max-retry-attempts=3" in call
    assert "--min-backoff=10s" in call
    assert "--max-backoff=600s" in call
    # gcloud keeps only the last occurrence of the header dict flag, so every
    # restored header must arrive as one comma-separated map.
    assert (
        "--update-headers=Content-Type=application/json,User-Agent=Google-Cloud-Scheduler"
        in call
    )
    assert all("--headers=" not in line for line in call.splitlines() if "scheduler jobs update" in line)


@pytest.mark.parametrize(
    ("listed", "admitted"),
    [
        ("worker-trigger", True),
        ("projects/test-project/locations/test-region/jobs/worker-trigger", True),
        ("worker-trigger\nworker-trigger-old", False),
        ("other-trigger", False),
    ],
)
def test_scheduler_trigger_capture_accepts_one_exact_job_name(
    tmp_path: Path, listed: str, admitted: bool
) -> None:
    """gcloud prints the job ID for value(name); only one exact match is admitted."""
    snapshot = tmp_path / "scheduler.json"
    snapshot.write_text(
        json.dumps(
            {
                "name": "projects/test-project/locations/test-region/jobs/worker-trigger",
                "schedule": "0 * * * *",
                "timeZone": "Asia/Taipei",
                "state": "ENABLED",
                "httpTarget": {
                    "uri": "https://run.googleapis.com/v2/projects/test-project/locations/test-region/jobs/worker-job:run",
                    "httpMethod": "POST",
                },
            }
        ),
        encoding="utf-8",
    )
    listing = tmp_path / "listing.txt"
    listing.write_text(listed + "\n", encoding="utf-8")
    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    fake_gcloud = fake_bin / "gcloud"
    fake_gcloud.write_text(
        f"""#!/usr/bin/env bash
if [[ "$*" == *"scheduler jobs list"* ]]; then cat "{listing}"; fi
if [[ "$*" == *"scheduler jobs describe"* ]]; then cat "{snapshot}"; fi
""",
        encoding="utf-8",
    )
    fake_gcloud.chmod(0o755)
    output = tmp_path / "captured.json"
    result = subprocess.run(
        [
            "bash",
            "-c",
            f'source "{TRAFFIC_SHELL_HELPER}"\n'
            f'capture_scheduler_trigger "worker-trigger" "{output}" identity-only\n',
        ],
        cwd=ROOT,
        env={
            **os.environ,
            "PATH": f"{fake_bin}:{os.environ['PATH']}",
            "GCP_PROJECT": "test-project",
            "GCP_REGION": "test-region",
            "ODP_SCHEDULER_HELPER": str(SCHEDULER_HELPER_PATH),
        },
        check=False,
        capture_output=True,
        text=True,
    )

    if admitted:
        assert result.returncode == 0, result.stderr
        assert json.loads(output.read_text(encoding="utf-8"))["name"].endswith("/jobs/worker-trigger")
    else:
        assert result.returncode != 0
        assert "ambiguous scheduler lookup for worker-trigger" in result.stderr


def test_scheduler_trigger_restore_handles_paused_state(tmp_path: Path) -> None:
    snapshot = tmp_path / "scheduler.json"
    snapshot.write_text(
        json.dumps(
            {
                "name": "projects/test-project/locations/test-region/jobs/paused-trigger",
                "schedule": "0 12 * * *",
                "timeZone": "UTC",
                "state": "PAUSED",
                "httpTarget": {
                    "uri": "https://run.googleapis.com/v2/projects/test-project/locations/test-region/jobs/scheduler-job:run",
                    "oidcToken": {
                        "serviceAccountEmail": "scheduler-sa@example.test",
                    },
                },
            }
        ),
        encoding="utf-8",
    )
    cloud_env, state_path, gcloud_log = _scheduler_restore_spy(tmp_path, snapshot)
    cloud = json.loads(state_path.read_text())
    current = cloud["triggers"]["paused-trigger"]
    current.update(schedule="5 * * * *", timeZone="Asia/Taipei")
    current["httpTarget"]["uri"] = (
        "https://run.googleapis.com/v2/projects/test-project/locations/test-region/jobs/candidate-job:run"
    )
    state_path.write_text(json.dumps(cloud))
    command = (
        f'source "{TRAFFIC_SHELL_HELPER}"\n'
        + _SCHEDULER_RESTORE_SPY
        + f'restore_scheduler_trigger "paused-trigger" "{snapshot}"\n'
    )
    result = subprocess.run(
        ["bash", "-c", command],
        cwd=ROOT,
        env={
            **os.environ,
            **cloud_env,
            "GCLOUD_LOG": str(gcloud_log),
            "GCP_PROJECT": "test-project",
            "GCP_REGION": "test-region",
            "ODP_SCHEDULER_HELPER": str(SCHEDULER_HELPER_PATH),
        },
        check=False,
        capture_output=True,
        text=True,
    )

    assert result.returncode == 0, result.stderr
    call = "\n".join(" ".join(json.loads(line)) for line in gcloud_log.read_text(encoding="utf-8").splitlines())
    assert "scheduler jobs update http paused-trigger" in call
    assert "--schedule=0 12 * * *" in call and "--time-zone=UTC" in call
    assert "scheduler jobs resume paused-trigger" not in call
    actual = json.loads(state_path.read_text())["triggers"]["paused-trigger"]
    assert actual["state"] == "PAUSED"
    assert actual["schedule"] == "0 12 * * *" and actual["timeZone"] == "UTC"
    assert actual["httpTarget"]["uri"].endswith("/jobs/scheduler-job:run")


def test_scheduler_trigger_restore_deletes_absent_pre_deploy_trigger(tmp_path: Path) -> None:
    snapshot = tmp_path / "scheduler.json"
    snapshot.write_text('{"exists": false, "name": "projects/test-project/locations/test-region/jobs/absent-trigger"}\n', encoding="utf-8")
    gcloud_log = tmp_path / "gcloud.log"
    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    fake_gcloud = fake_bin / "gcloud"
    fake_gcloud.write_text(
        '#!/usr/bin/env bash\nprintf \'%s\\n\' "$*" >>"${GCLOUD_LOG}"\n',
        encoding="utf-8",
    )
    fake_gcloud.chmod(0o755)
    command = (
        f'source "{TRAFFIC_SHELL_HELPER}"\n'
        f'restore_scheduler_trigger "absent-trigger" "{snapshot}"\n'
    )
    result = subprocess.run(
        ["bash", "-c", command],
        cwd=ROOT,
        env={
            **os.environ,
            "PATH": f"{fake_bin}:{os.environ['PATH']}",
            "GCLOUD_LOG": str(gcloud_log),
            "GCP_PROJECT": "test-project",
            "GCP_REGION": "test-region",
            "ODP_SCHEDULER_HELPER": str(SCHEDULER_HELPER_PATH),
        },
        check=False,
        capture_output=True,
        text=True,
    )

    assert result.returncode == 0, result.stderr
    call = gcloud_log.read_text(encoding="utf-8")
    # Already absent is a verified no-op, not a swallowed delete failure.
    assert "scheduler jobs list" in call
    assert "scheduler jobs delete absent-trigger" not in call


@pytest.mark.parametrize(
    ("delete_outcome", "restored", "delete_calls"),
    [
        ("aborted_then_success", True, 2),
        ("aborted_then_changed", False, 1),
        ("aborted_twice", False, 2),
        ("permission_denied", False, 1),
        ("deleted_response_lost", True, 1),
    ],
)
def test_scheduler_trigger_restore_verifies_aborted_candidate_delete(
    tmp_path: Path, delete_outcome: str, restored: bool, delete_calls: int,
) -> None:
    snapshot = tmp_path / "before.json"
    live = tmp_path / "live.json"
    name = "projects/test-project/locations/test-region/jobs/candidate-trigger"
    snapshot.write_text(json.dumps({"exists": False, "name": name}))
    live.write_text(json.dumps({
        "name": name,
        "state": "PAUSED",
        "schedule": "0 * * * *",
        "timeZone": "UTC",
        "userUpdateTime": "2026-12-04T02:02:21.702504Z",
        "httpTarget": {
            "uri": "https://run.googleapis.com/v2/projects/test-project/locations/test-region/jobs/scheduler-job:run",
            "oauthToken": {"serviceAccountEmail": "scheduler@example.test"},
        },
    }))
    cloud_env, state_path, _ = _scheduler_restore_spy(tmp_path, live)
    command = f'source "{TRAFFIC_SHELL_HELPER}"\n' + r'''
sleep() { return 0; }
gcloud() {
    if [[ "$*" != 'scheduler jobs delete candidate-trigger '* ]]; then
        "$ODP_TEST_GCLOUD_BIN" "$@"
        return
    fi
    local count=0
    if [[ -f "${RELEASE_CLOUD_LOG}.deletes" ]]; then
        read -r count <"${RELEASE_CLOUD_LOG}.deletes"
    fi
    count=$((count + 1))
    printf '%s\n' "$count" >"${RELEASE_CLOUD_LOG}.deletes"
    case "${DELETE_OUTCOME}" in
        permission_denied)
            echo 'ERROR: PERMISSION_DENIED' >&2
            return 17 ;;
        deleted_response_lost)
            "$ODP_TEST_GCLOUD_BIN" "$@"
            echo 'ERROR: response unavailable' >&2
            return 17 ;;
        aborted_then_changed)
            python3 - "$RELEASE_CLOUD_STATE" <<'PY'
import json
import sys
from pathlib import Path

path = Path(sys.argv[1])
state = json.loads(path.read_text())
state["triggers"]["candidate-trigger"]["userUpdateTime"] = "2026-12-04T02:03:21Z"
path.write_text(json.dumps(state))
PY
            ;;
        aborted_then_success)
            if [[ "$count" -eq 2 ]]; then
                "$ODP_TEST_GCLOUD_BIN" "$@"
                return
            fi ;;
    esac
    echo 'ERROR: (gcloud.scheduler.jobs.delete) ABORTED: sync mutate calls cannot be queued' >&2
    return 17
}
''' + f'restore_scheduler_trigger "candidate-trigger" "{snapshot}"\n'
    result = subprocess.run(
        ["bash", "-c", command], cwd=ROOT, check=False, capture_output=True, text=True,
        env={
            **os.environ, **cloud_env, "DELETE_OUTCOME": delete_outcome,
            "GCP_PROJECT": "test-project", "GCP_REGION": "test-region",
            "ODP_SCHEDULER_HELPER": str(SCHEDULER_HELPER_PATH),
        },
    )
    assert (result.returncode == 0) is restored, result.stdout + result.stderr
    assert Path(f"{cloud_env['RELEASE_CLOUD_LOG']}.deletes").read_text() == f"{delete_calls}\n"
    assert ("candidate-trigger" not in json.loads(state_path.read_text())["triggers"]) is restored


def test_scheduler_trigger_restore_partial_failure_continues_and_reports_diagnostics(
    tmp_path: Path,
) -> None:
    snap1 = tmp_path / "snap1.json"
    snap1.write_text(
        json.dumps(
            {
                "name": "projects/test-project/locations/test-region/jobs/trigger1",
                "schedule": "0 * * * *",
                "timeZone": "UTC",
                "state": "PAUSED",
                "httpTarget": {
                    "uri": "https://run.googleapis.com/v2/projects/test-project/locations/test-region/jobs/job1:run",
                    "oidcToken": {"serviceAccountEmail": "sa1@example.test"},
                },
            }
        ),
        encoding="utf-8",
    )
    snap2 = tmp_path / "snap2.json"
    snap2.write_text(
        json.dumps(
            {
                "name": "projects/test-project/locations/test-region/jobs/trigger2",
                "schedule": "0 * * * *",
                "timeZone": "UTC",
                "state": "PAUSED",
                "httpTarget": {
                    "uri": "https://run.googleapis.com/v2/projects/test-project/locations/test-region/jobs/job2:run",
                    "oidcToken": {"serviceAccountEmail": "sa2@example.test"},
                },
            }
        ),
        encoding="utf-8",
    )
    gcloud_log = tmp_path / "gcloud.log"
    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    fake_gcloud = fake_bin / "gcloud"
    fake_gcloud.write_text(
        '#!/usr/bin/env bash\n'
        'if [[ "$*" == *"trigger1"* && "$*" == *"update"* ]]; then\n'
        '  echo "Simulated error on trigger1" >&2\n'
        '  exit 1\n'
        'fi\n'
        'printf \'%s\\n\' "$*" >>"${GCLOUD_LOG}"\n'
        'if [[ "$*" == *"scheduler jobs describe"* && "$*" == *"--format=json"* ]]; then\n'
        '  if [[ "$*" == *"trigger2"* ]]; then\n'
        f'    cat "{snap2}"\n'
        '  else\n'
        f'    cat "{snap1}"\n'
        '  fi\n'
        'fi\n',
        encoding="utf-8",
    )
    fake_gcloud.chmod(0o755)
    command = (
        f'source "{TRAFFIC_SHELL_HELPER}"\n'
        f'rollback_status=0\n'
        f'restore_scheduler_trigger "trigger1" "{snap1}" || rollback_status=$?\n'
        f'restore_scheduler_trigger "trigger2" "{snap2}" || rollback_status=$?\n'
        f'exit "${{rollback_status}}"\n'
    )
    result = subprocess.run(
        ["bash", "-c", command],
        cwd=ROOT,
        env={
            **os.environ,
            "PATH": f"{fake_bin}:{os.environ['PATH']}",
            "GCLOUD_LOG": str(gcloud_log),
            "GCP_PROJECT": "test-project",
            "GCP_REGION": "test-region",
            "ODP_SCHEDULER_HELPER": str(SCHEDULER_HELPER_PATH),
        },
        check=False,
        capture_output=True,
        text=True,
    )

    assert result.returncode != 0
    assert "Error: failed to update Cloud Scheduler trigger 'trigger1'." in result.stderr
    call = gcloud_log.read_text(encoding="utf-8")
    assert "trigger2" in call


def test_scheduler_trigger_restore_fails_closed_when_readback_describe_fails(
    tmp_path: Path,
) -> None:
    snapshot = tmp_path / "scheduler.json"
    snapshot.write_text(
        json.dumps(
            {
                "name": "projects/test-project/locations/test-region/jobs/worker-trigger",
                "schedule": "0 * * * *",
                "timeZone": "Asia/Taipei",
                "state": "PAUSED",
                "httpTarget": {
                    "uri": "https://run.googleapis.com/v2/projects/test-project/locations/test-region/jobs/job:run",
                    "oidcToken": {"serviceAccountEmail": "sa@example.test"},
                },
            }
        ),
        encoding="utf-8",
    )
    cloud_env, state_path, gcloud_log = _scheduler_restore_spy(tmp_path, snapshot, fail_readback=True)
    command = (
        f'source "{TRAFFIC_SHELL_HELPER}"\n'
        + _SCHEDULER_RESTORE_SPY
        + f'restore_scheduler_trigger "worker-trigger" "{snapshot}"\n'
    )
    result = subprocess.run(
        ["bash", "-c", command],
        cwd=ROOT,
        env={
            **os.environ,
            **cloud_env,
            "GCLOUD_LOG": str(gcloud_log),
            "GCP_PROJECT": "test-project",
            "GCP_REGION": "test-region",
            "ODP_SCHEDULER_HELPER": str(SCHEDULER_HELPER_PATH),
        },
        check=False,
        capture_output=True,
        text=True,
    )

    assert result.returncode != 0
    assert "Error: failed to capture or validate readback snapshot for Cloud Scheduler trigger 'worker-trigger'." in result.stderr
    assert json.loads(state_path.read_text())["triggers"]["worker-trigger"]["state"] == "PAUSED"


def test_scheduler_trigger_restore_fails_closed_when_readback_drift_detected(
    tmp_path: Path,
) -> None:
    snapshot = tmp_path / "scheduler.json"
    snapshot.write_text(
        json.dumps(
            {
                "name": "projects/test-project/locations/test-region/jobs/worker-trigger",
                "schedule": "0 * * * *",
                "timeZone": "Asia/Taipei",
                "state": "PAUSED",
                "httpTarget": {
                    "uri": "https://run.googleapis.com/v2/projects/test-project/locations/test-region/jobs/job:run",
                    "oidcToken": {"serviceAccountEmail": "sa@example.test"},
                },
            }
        ),
        encoding="utf-8",
    )
    drifted_snapshot = tmp_path / "drifted.json"
    drifted_snapshot.write_text(
        json.dumps(
            {
                "name": "projects/test-project/locations/test-region/jobs/worker-trigger",
                "schedule": "0 * * * *",
                "timeZone": "UTC",  # drifted timeZone
                "state": "PAUSED",
                "httpTarget": {
                    "uri": "https://run.googleapis.com/v2/projects/test-project/locations/test-region/jobs/job:run",
                    "oidcToken": {"serviceAccountEmail": "sa@example.test"},
                },
            }
        ),
        encoding="utf-8",
    )
    gcloud_log = tmp_path / "gcloud.log"
    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    fake_gcloud = fake_bin / "gcloud"
    fake_gcloud.write_text(
        '#!/usr/bin/env bash\n'
        'if [[ "$*" == *"scheduler jobs describe"* && "$*" == *"--format=json"* ]]; then\n'
        f'  cat "{drifted_snapshot}"\n'
        '  exit 0\n'
        'fi\n'
        'printf \'%s\\n\' "$*" >>"${GCLOUD_LOG}"\n',
        encoding="utf-8",
    )
    fake_gcloud.chmod(0o755)
    command = (
        f'source "{TRAFFIC_SHELL_HELPER}"\n'
        f'restore_scheduler_trigger "worker-trigger" "{snapshot}"\n'
    )
    result = subprocess.run(
        ["bash", "-c", command],
        cwd=ROOT,
        env={
            **os.environ,
            "PATH": f"{fake_bin}:{os.environ['PATH']}",
            "GCLOUD_LOG": str(gcloud_log),
            "GCP_PROJECT": "test-project",
            "GCP_REGION": "test-region",
            "ODP_SCHEDULER_HELPER": str(SCHEDULER_HELPER_PATH),
        },
        check=False,
        capture_output=True,
        text=True,
    )

    assert result.returncode != 0
    assert "Error: trigger 'worker-trigger' readback configuration drift detected." in result.stderr



def test_scheduler_trigger_compare_verifies_redacted_equality_and_detects_drift() -> None:
    spec = importlib.util.spec_from_file_location("cloud_scheduler_trigger", SCHEDULER_HELPER_PATH)
    assert spec and spec.loader
    helper = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(helper)

    before = {
        "userUpdateTime": "2026-08-01T10:00:00Z",
        "schedule": "0 * * * *",
        "timeZone": "Asia/Taipei",
        "state": "ENABLED",
        "httpTarget": {
            "uri": "https://run.googleapis.com/v2/projects/p/locations/r/jobs/j:run",
            "httpMethod": "POST",
            "headers": {"Content-Type": "application/json"},
            "body": "e30=",
            "oidcToken": {
                "serviceAccountEmail": "sa@example.test",
                "audience": "https://run.googleapis.com/v2/projects/p/locations/r/jobs/j:run",
            },
        },
    }
    after_same = {
        "userUpdateTime": "2026-08-02T15:20:00Z",
        "schedule": "0 * * * *",
        "timeZone": "Asia/Taipei",
        "state": "ENABLED",
        "httpTarget": {
            "uri": "https://run.googleapis.com/v2/projects/p/locations/r/jobs/j:run",
            "httpMethod": "POST",
            "headers": {"Content-Type": "application/json"},
            "body": "e30=",
            "oidcToken": {
                "serviceAccountEmail": "sa@example.test",
                "audience": "https://run.googleapis.com/v2/projects/p/locations/r/jobs/j:run",
            },
        },
    }
    after_drift = {
        "userUpdateTime": "2026-08-02T15:20:00Z",
        "schedule": "0 * * * *",
        "timeZone": "Asia/Taipei",
        "state": "ENABLED",
        "httpTarget": {
            "uri": "https://run.googleapis.com/v2/projects/p/locations/r/jobs/DIFFERENT-job:run",
            "httpMethod": "POST",
            "headers": {"Content-Type": "application/json"},
            "body": "e30=",
            "oidcToken": {
                "serviceAccountEmail": "sa@example.test",
                "audience": "https://run.googleapis.com/v2/projects/p/locations/r/jobs/j:run",
            },
        },
    }

    assert helper.compare_snapshots(before, after_same) is True
    assert helper.compare_snapshots(before, after_drift) is False


def test_scheduler_describe_omitted_zero_and_default_fields_equal_explicit_defaults() -> None:
    from product_ops.deployment.cloud_scheduler_trigger import compare_snapshots
    observed = {
        "name": "projects/p/locations/r/jobs/worker-trigger", "schedule": "17 * * * *",
        "timeZone": "Asia/Taipei", "state": "PAUSED",
        "httpTarget": {"uri": "https://run.googleapis.com/v2/projects/p/locations/r/jobs/worker:run",
                       "body": "e30=", "httpMethod": "POST", "headers": {"Content-Type": "application/json"},
                       "oauthToken": {"serviceAccountEmail": "scheduler@example.test"}},
        "retryConfig": {"minBackoffDuration": "5s", "maxBackoffDuration": "3600s", "maxDoublings": 5},
    }
    explicit = json.loads(json.dumps(observed))
    explicit["retryConfig"].update(retryCount=0, maxRetryDuration="0s")
    explicit.update(attemptDeadline="180s", description="")
    assert compare_snapshots(explicit, observed)
    assert compare_snapshots(observed, explicit)
    explicit["retryConfig"]["retryCount"] = 1
    assert not compare_snapshots(explicit, observed)


def test_scheduler_first_create_readback_accepts_only_the_platform_user_agent() -> None:
    from product_ops.deployment.cloud_scheduler_trigger import (
        candidate_snapshot,
        compare_snapshots,
        verified_resume_state,
    )

    candidate = candidate_snapshot(
        {"name": "projects/p/locations/r/jobs/worker-trigger", "exists": False},
        trigger="worker-trigger", project="p", location="r", job="worker-r-c5",
        cron="*/5 * * * *", time_zone="Asia/Taipei", service_account="worker@example.test",
    )
    observed = json.loads(json.dumps(candidate))
    target = observed["httpTarget"]
    target["headers"]["User-Agent"] = "Google-Cloud-Scheduler"

    assert compare_snapshots(candidate, observed)
    assert verified_resume_state(candidate, observed, "ENABLED") == "PAUSED"
    observed["state"] = "ENABLED"
    assert verified_resume_state(candidate, observed, "ENABLED") == "ENABLED"
    assert not compare_snapshots(candidate, observed)
    for headers in (
        {"Content-Type": "application/json", "User-Agent": "custom-client"},
        {"User-Agent": "Google-Cloud-Scheduler"},
        {**target["headers"], "Content-Type": "application/octet-stream"},
        {**target["headers"], "X-Custom": "unexpected"},
    ):
        drift = {**observed, "httpTarget": {**target, "headers": headers}}
        assert not compare_snapshots(candidate, drift, expected_state="ENABLED")


def test_web_image_carries_release_and_live_binding_metadata() -> None:
    dockerfile = (ROOT / "infra/docker/web.Dockerfile").read_text(encoding="utf-8")


    for token in (
        "ARG ODAY_RELEASE_SHA",
        "ARG ODP_REQUIRE_LIVE_DATA",
        "ARG ODP_DATA_BINDING_MODE",
        "ARG ODP_PRODUCT_MODE",
        "NEXT_PUBLIC_ODAY_RELEASE_SHA",
        "NEXT_PUBLIC_ODP_DATA_BINDING_MODE",
        "NEXT_PUBLIC_ODP_PRODUCT_MODE",
    ):
        assert token in dockerfile


_PUBLIC_MAP_BUILD_VARS = (
    "NEXT_PUBLIC_ODP_MAP_TILE_URL",
    "NEXT_PUBLIC_ODP_GEOCODER_URL",
    "NEXT_PUBLIC_ODP_MAP_ATTRIBUTION",
    "NEXT_PUBLIC_ODP_MAP_TERMS_URL",
)


def test_web_dockerfile_wires_public_map_build_args_without_defaults() -> None:
    dockerfile = (ROOT / "infra/docker/web.Dockerfile").read_text(encoding="utf-8")
    builder_stage, runner_stage = dockerfile.split("FROM node:22-slim AS runner", 1)
    build_cmd_pos = builder_stage.index("RUN npm run build --workspace=@oday-plus/web")
    before_build = builder_stage[:build_cmd_pos]

    for name in _PUBLIC_MAP_BUILD_VARS:
        assert f"\nARG {name}\n" in before_build
        assert f"\nARG {name}=" not in dockerfile
        assert f'{name}="${{{name}}}"' in before_build
        assert f"\nARG {name}\n" in runner_stage
        assert f'{name}="${{{name}}}"' in runner_stage


@pytest.mark.parametrize(
    ("map_env", "expected_values"),
    [
        (
            {
                "NEXT_PUBLIC_ODP_MAP_TILE_URL": "https://tiles.example.invalid/{z}/{x}/{y}.png",
                "NEXT_PUBLIC_ODP_GEOCODER_URL": "https://geocoder.example.invalid/search",
                "NEXT_PUBLIC_ODP_MAP_ATTRIBUTION": "Synthetic Map Attribution (Test)",
                "NEXT_PUBLIC_ODP_MAP_TERMS_URL": "https://tiles.example.invalid/terms",
            },
            {
                "NEXT_PUBLIC_ODP_MAP_TILE_URL": "https://tiles.example.invalid/{z}/{x}/{y}.png",
                "NEXT_PUBLIC_ODP_GEOCODER_URL": "https://geocoder.example.invalid/search",
                "NEXT_PUBLIC_ODP_MAP_ATTRIBUTION": "Synthetic Map Attribution (Test)",
                "NEXT_PUBLIC_ODP_MAP_TERMS_URL": "https://tiles.example.invalid/terms",
            },
        ),
        (
            {},
            {name: "" for name in _PUBLIC_MAP_BUILD_VARS},
        ),
    ],
)
@pytest.mark.parametrize("reuse_mode", ["build", "deploy_by_digest", "skip_build"])
def test_deploy_script_build_publish_sign_passes_public_map_args_only_to_web(
    tmp_path: Path,
    map_env: dict[str, str],
    expected_values: dict[str, str],
    reuse_mode: str,
) -> None:
    script = DEPLOY_SCRIPT.read_text(encoding="utf-8")
    core_block = script[script.index("build_publish_sign() {") : script.index("API_SECRET_BINDINGS=")]
    web_start = script.index('build_publish_sign "Web"')
    web_block = script[web_start : script.index('echo "Deploying immutable Web candidate', web_start)]

    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    calls_file = tmp_path / "calls.jsonl"
    digest = "sha256:" + "a" * 64
    fake_python = sys.executable

    for tool, body in (
        (
            "gcloud",
            f"#!{fake_python}\nimport sys\nif sys.argv[1:5] == ['artifacts','docker','images','describe']:\n    print('{digest}')\n    sys.exit(0)\nsys.exit(2)\n",
        ),
        (
            "docker",
            f"#!{fake_python}\nimport json, os, sys\nopen(os.environ['CALLS'],'a').write(json.dumps({{'tool':'docker','args':sys.argv[1:]}})+'\\n')\n",
        ),
        (
            "cosign",
            f"#!{fake_python}\nimport json, os, sys\nopen(os.environ['CALLS'],'a').write(json.dumps({{'tool':'cosign','args':sys.argv[1:]}})+'\\n')\n",
        ),
    ):
        path = bin_dir / tool
        path.write_text(body, encoding="utf-8")
        path.chmod(0o755)

    sign_helper = tmp_path / "delivery_toolchain/security/sign_images.sh"
    sign_helper.parent.mkdir(parents=True)
    sign_helper.write_text(
        f"#!{fake_python}\nimport json, os, sys\nopen(os.environ['CALLS'],'a').write(json.dumps({{'tool':'sign_images.sh','args':sys.argv[1:]}})+'\\n')\n",
        encoding="utf-8",
    )
    sign_helper.chmod(0o755)

    env = {
        "PATH": f"{bin_dir}:/usr/bin:/bin",
        "CALLS": str(calls_file),
        "ODAY_RELEASE_SHA": "b" * 40,
        "API_URL": "https://api.example.invalid",
        "ODP_REQUIRE_LIVE_DATA": "true",
        "ODP_DATA_BINDING_MODE": "live",
        "ODP_PRODUCT_MODE": "production",
        "ODP_DEPLOY_BY_DIGEST": "true" if reuse_mode == "deploy_by_digest" else "false",
        "ODP_SKIP_BUILD": "true" if reuse_mode == "skip_build" else "false",
        "API_IMAGE": f"r/api@{digest}" if reuse_mode == "deploy_by_digest" else "r/api:tag",
        "WORKER_IMAGE": f"r/worker@{digest}" if reuse_mode == "deploy_by_digest" else "r/worker:tag",
        "SCHEDULER_IMAGE": f"r/scheduler@{digest}" if reuse_mode == "deploy_by_digest" else "r/scheduler:tag",
        "WEB_IMAGE": f"r/web@{digest}" if reuse_mode == "deploy_by_digest" else "r/web:tag",
        **map_env,
    }

    proc = subprocess.run(
        [
            "bash",
            "-euo",
            "pipefail",
            "-c",
            'source "$1"; eval "$2"; eval "$3"',
            "map-build-args-test",
            str(ROOT / "product_ops/deployment/cloud_run_release_traffic.sh"),
            core_block,
            web_block,
        ],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr

    calls = (
        [json.loads(line) for line in calls_file.read_text(encoding="utf-8").splitlines() if line.strip()]
        if calls_file.exists()
        else []
    )
    docker_builds = [c["args"] for c in calls if c["tool"] == "docker" and c["args"][:1] == ["build"]]
    cosign_signs = [c["args"] for c in calls if c["tool"] == "cosign" and c["args"][:1] == ["sign"]]
    sign_verifies = [c["args"] for c in calls if c["tool"] == "sign_images.sh" and c["args"][:1] == ["verify"]]

    if reuse_mode == "build":
        assert len(docker_builds) == 4
        assert len(cosign_signs) == 4
        assert len(sign_verifies) == 4
        for args in docker_builds:
            dockerfile = args[args.index("-f") + 1]
            build_args = [args[i + 1] for i, token in enumerate(args) if token == "--build-arg"]
            if dockerfile == "infra/docker/web.Dockerfile":
                for name, expected_val in expected_values.items():
                    assert f"{name}={expected_val}" in build_args
            else:
                assert not any(
                    item.startswith(tuple(f"{name}=" for name in _PUBLIC_MAP_BUILD_VARS))
                    for item in build_args
                )
    elif reuse_mode == "skip_build":
        assert docker_builds == []
        assert cosign_signs == []
        assert len(sign_verifies) == 4
    else:
        assert docker_builds == []
        assert cosign_signs == []
        assert sign_verifies == []


def test_worker_and_scheduler_images_use_bounded_job_entrypoint() -> None:
    worker = (ROOT / "infra/docker/worker.Dockerfile").read_text(encoding="utf-8")
    scheduler = (ROOT / "infra/docker/scheduler.Dockerfile").read_text(encoding="utf-8")

    for dockerfile in (worker, scheduler):
        assert (
            'ENTRYPOINT ["python", "product_ops/deployment/cloud_run_job_entrypoint.py"]'
            in dockerfile
        )
    assert 'CMD ["worker", "--max-jobs", "100"]' in worker
    assert 'CMD ["scheduler"]' in scheduler


def test_docker_python_runtime_images_install_from_frozen_uv_lock() -> None:
    """Contract: API, worker, scheduler runtime images only install from uv.lock frozen resolution."""
    live_dockerfiles = {
        "api": ROOT / "infra/docker/api.Dockerfile",
        "worker": ROOT / "infra/docker/worker.Dockerfile",
        "scheduler": ROOT / "infra/docker/scheduler.Dockerfile",
    }
    lightgbm_locked = '\nname = "lightgbm"\n' in (ROOT / "uv.lock").read_text(encoding="utf-8")

    # Verify canonical three live Python Dockerfiles exist
    for role, path in live_dockerfiles.items():
        assert path.is_file(), f"Missing live Dockerfile for {role}: {path}"
        content = path.read_text(encoding="utf-8")

        # Must copy uv from an immutable digest, rejecting mutable :latest
        assert "COPY --from=ghcr.io/astral-sh/uv" in content, (
            f"{role}.Dockerfile must copy uv binary from ghcr.io/astral-sh/uv"
        )
        assert ":latest" not in content, (
            f"{role}.Dockerfile must not use mutable :latest tag for uv or base images"
        )
        assert "@sha256:" in content, (
            f"{role}.Dockerfile must pin uv to an explicit immutable digest"
        )

        # Must copy both pyproject.toml and uv.lock
        assert "COPY pyproject.toml uv.lock ./" in content, (
            f"{role}.Dockerfile must copy pyproject.toml and uv.lock"
        )

        # Must use frozen export from uv.lock
        assert "uv export --frozen --no-dev --no-emit-project" in content, (
            f"{role}.Dockerfile must export dependencies with --frozen from uv.lock"
        )

        # Must use canonical locked install with require-hashes
        assert (
            "uv pip install --no-cache --system --require-hashes -r" in content
        ), (
            f"{role}.Dockerfile must install via canonical 'uv pip install --no-cache --system --require-hashes -r'"
        )

        # Must clean up temporary requirements file
        assert "rm -f /tmp/requirements.txt" in content, (
            f"{role}.Dockerfile must clean up temporary /tmp/requirements.txt"
        )

        # Must not parse pyproject.toml at build time directly or hand-pin individual packages
        assert "tomllib.load" not in content, (
            f"{role}.Dockerfile must not parse pyproject.toml dependencies dynamically"
        )
        assert '"alembic>=' not in content, (
            f"{role}.Dockerfile must not hand-pin alembic; uv.lock is authority"
        )
        assert '"psycopg[binary,pool]>=' not in content, (
            f"{role}.Dockerfile must not hand-pin psycopg; uv.lock is authority"
        )

        # LightGBM wheels need the OpenMP runtime the slim base lacks; dev deploy
        # 44028045679 crashed loading a promoted model without it.
        if lightgbm_locked:
            assert "apt-get install -y --no-install-recommends libgomp1" in content, (
                f"{role}.Dockerfile must install libgomp1 because uv.lock locks lightgbm"
            )

    # No parallel requirements files maintained in infra/docker
    docker_dir = ROOT / "infra/docker"
    parallel_reqs = list(docker_dir.glob("*requirements*.txt"))
    assert not parallel_reqs, f"Found parallel requirements files: {parallel_reqs}"


# Deploy Dev run 30376737123 selected exactly these three providers, so
# listing.partner_feed was never deployed and its API key was never bound.
RUN_30376737123_SHA = "dda726155a399487474ae148b4dc1c3294ea9463"
RUN_30376737123_PROVIDER_IDS = (
    "poi.commercial_api,geocode.primary_api,admin_boundary.official_dataset"
)
SELECTED_PROVIDER_SECRET_ENVS = (
    "ODP_POI_PROVIDER_API_KEY",
    "ODP_GEOCODE_PROVIDER_API_KEY",
    "ODP_ADMIN_BOUNDARY_PROVIDER_TOKEN",
)


def _knative_secret_env(name: str, secret: str | None = None) -> dict[str, object]:
    """Env entry in the Knative schema gcloud emits for `--set-secrets`."""

    return {
        "name": name,
        "valueFrom": {
            "secretKeyRef": {"name": secret or name.lower().replace("_", "-"), "key": "latest"}
        },
    }


def _v2_secret_env(name: str, secret: str | None = None) -> dict[str, object]:
    """Env entry in the Cloud Run v2 schema."""

    return {
        "name": name,
        "valueSource": {
            "secretKeyRef": {
                "secret": secret or name.lower().replace("_", "-"),
                "version": "latest",
            }
        },
    }


def _job_container(
    *,
    kind: str,
    sha: str,
    provider_ids: str | None,
    secret_envs: tuple[dict[str, object], ...],
    extra_envs: tuple[dict[str, object], ...] = (),
) -> dict[str, object]:
    mode = "migrate" if kind == "migration" else kind
    env: list[dict[str, object]] = [{"name": "ODAY_RELEASE_SHA", "value": sha}]
    if provider_ids is not None:
        env.append({"name": "ODP_PRODUCTION_PROVIDER_IDS", "value": provider_ids})
    env.extend(secret_envs)
    env.extend(extra_envs)
    return {
        "image": f"registry/{kind}:dev-{sha}",
        "command": ["python"],
        "args": ["product_ops/deployment/cloud_run_job_entrypoint.py", mode],
        "env": env,
    }


def _knative_job(
    *,
    kind: str = "migration",
    name: str = "oday-migration-r-dda726155a39",
    sha: str = RUN_30376737123_SHA,
    provider_ids: str | None = RUN_30376737123_PROVIDER_IDS,
    secret_envs: tuple[dict[str, object], ...] | None = None,
    extra_envs: tuple[dict[str, object], ...] = (),
) -> dict[str, object]:
    """Job description in the schema `gcloud run jobs describe` emits (v1)."""

    if secret_envs is None:
        secret_envs = tuple(
            _knative_secret_env(env_var)
            for env_var in ("ODAY_DATABASE_URL", *SELECTED_PROVIDER_SECRET_ENVS)
        )
    container = _job_container(
        kind=kind,
        sha=sha,
        provider_ids=provider_ids,
        secret_envs=secret_envs,
        extra_envs=extra_envs,
    )
    return {
        "metadata": {
            "name": name,
            "labels": {"oday-release-sha": sha, "oday-runtime": kind},
        },
        "spec": {
            "template": {"spec": {"template": {"spec": {"containers": [container]}}}},
        },
    }


def _v2_job(
    *,
    kind: str = "worker",
    sha: str = RUN_30376737123_SHA,
    provider_ids: str | None = RUN_30376737123_PROVIDER_IDS,
) -> dict[str, object]:
    container = _job_container(
        kind=kind,
        sha=sha,
        provider_ids=provider_ids,
        secret_envs=tuple(
            _v2_secret_env(env_var)
            for env_var in ("ODAY_DATABASE_URL", *SELECTED_PROVIDER_SECRET_ENVS)
        ),
    )
    return {
        "name": f"projects/oday/locations/asia-east1/jobs/oday-{kind}",
        "labels": {"oday-release-sha": sha},
        "template": {"template": {"containers": [container]}},
    }


def _v2_job_with_envs(
    *,
    provider_ids: str | None = RUN_30376737123_PROVIDER_IDS,
    secret_envs: tuple[dict[str, object], ...] | None = None,
    extra_envs: tuple[dict[str, object], ...] = (),
) -> dict[str, object]:
    """A v2 job description with the env knobs `_knative_job` exposes.

    Lets a Knative regression be mirrored onto the Cloud Run v2 container path
    without restating the description shape in every test.
    """

    if secret_envs is None:
        secret_envs = tuple(
            _v2_secret_env(env_var)
            for env_var in ("ODAY_DATABASE_URL", *SELECTED_PROVIDER_SECRET_ENVS)
        )
    job = _v2_job(provider_ids=provider_ids)
    job["template"] = {
        "template": {
            "containers": [
                _job_container(
                    kind="worker",
                    sha=RUN_30376737123_SHA,
                    provider_ids=provider_ids,
                    secret_envs=secret_envs,
                    extra_envs=extra_envs,
                )
            ]
        }
    }
    return job


def _succeeded_execution(name: str = "oday-migration-r-dda726155a39-ndb4l") -> dict[str, object]:
    return {
        "metadata": {"name": name},
        "status": {
            "succeededCount": 1,
            "failedCount": 0,
            "completionTime": "2026-07-28T16:00:00Z",
            "conditions": [{"type": "Completed", "state": "CONDITION_SUCCEEDED"}],
        },
    }


def _job_checks(job: dict[str, object], *, kind: str = "migration", **kwargs: object):
    return validator.cloud_run_job_checks(
        kind=kind,
        job_description=job,
        execution=_succeeded_execution(),
        expected_sha=kwargs.pop("expected_sha", RUN_30376737123_SHA),
        **kwargs,
    )


def _failed_names(checks) -> set[str]:
    return {check.name for check in checks if not check.ok}


def _detail(checks, name: str) -> str:
    return next(check.detail for check in checks if check.name == name)


def test_job_smoke_reproduces_run_30376737123_secret_binding_failure() -> None:
    """The exact migration receipt from run 30376737123 must now pass.

    `oday-migration-r-dda726155a39` executed successfully as
    `...-ndb4l`, but `jobs-smoke:migration:secret_bindings` failed because the
    old rule looked for `odp_listing_provider_api_key` anywhere in the job JSON
    while the release selected only three providers, none of them
    `listing.partner_feed`.
    """

    job = _knative_job()

    # The receipt genuinely has no listing key: that is what the old substring
    # rule tripped on, and it is not a deployment defect.
    assert "odp_listing_provider_api_key" not in json.dumps(job).lower()

    checks, report = _job_checks(job)

    assert all(check.ok for check in checks), _failed_names(checks)
    assert report["selected_provider_ids"] == sorted(RUN_30376737123_PROVIDER_IDS.split(","))
    assert "ODP_LISTING_PROVIDER_API_KEY" not in report["required_secret_env_vars"]
    assert report["required_secret_env_vars"] == sorted(
        ("ODAY_DATABASE_URL", *SELECTED_PROVIDER_SECRET_ENVS)
    )
    assert report["job_name"] == "oday-migration-r-dda726155a39"
    assert report["execution_name"] == "oday-migration-r-dda726155a39-ndb4l"
    assert report["secret_values_redacted"] is True


def test_job_smoke_requires_listing_secret_only_when_listing_is_selected() -> None:
    selected = f"{RUN_30376737123_PROVIDER_IDS},listing.partner_feed"

    missing_checks, missing_report = _job_checks(_knative_job(provider_ids=selected))

    assert "jobs-smoke:migration:secret_bindings" in _failed_names(missing_checks)
    assert "ODP_LISTING_PROVIDER_API_KEY" in _detail(
        missing_checks, "jobs-smoke:migration:secret_bindings"
    )
    assert "ODP_LISTING_PROVIDER_API_KEY" in missing_report["required_secret_env_vars"]

    bound_checks, bound_report = _job_checks(
        _knative_job(
            provider_ids=selected,
            secret_envs=tuple(
                _knative_secret_env(env_var)
                for env_var in (
                    "ODAY_DATABASE_URL",
                    "ODP_LISTING_PROVIDER_API_KEY",
                    *SELECTED_PROVIDER_SECRET_ENVS,
                )
            ),
        )
    )

    assert all(check.ok for check in bound_checks), _failed_names(bound_checks)
    assert "ODP_LISTING_PROVIDER_API_KEY" in bound_report["secret_bound_env_vars"]


def test_job_smoke_requires_database_secret_for_every_selection() -> None:
    job = _knative_job(
        secret_envs=tuple(_knative_secret_env(env_var) for env_var in SELECTED_PROVIDER_SECRET_ENVS)
    )

    checks, report = _job_checks(job)

    assert "jobs-smoke:migration:secret_bindings" in _failed_names(checks)
    assert "ODAY_DATABASE_URL" in _detail(checks, "jobs-smoke:migration:secret_bindings")
    assert "ODAY_DATABASE_URL" not in report["secret_bound_env_vars"]


def test_job_smoke_requires_every_selected_provider_secret() -> None:
    for dropped in SELECTED_PROVIDER_SECRET_ENVS:
        job = _knative_job(
            secret_envs=tuple(
                _knative_secret_env(env_var)
                for env_var in ("ODAY_DATABASE_URL", *SELECTED_PROVIDER_SECRET_ENVS)
                if env_var != dropped
            )
        )

        checks, _ = _job_checks(job)

        assert "jobs-smoke:migration:secret_bindings" in _failed_names(checks)
        assert dropped in _detail(checks, "jobs-smoke:migration:secret_bindings")


def test_job_smoke_rejects_plaintext_provider_secret() -> None:
    plaintext = "sk-live-real-poi-key"
    job = _knative_job(
        secret_envs=(
            _knative_secret_env("ODAY_DATABASE_URL"),
            {"name": "ODP_POI_PROVIDER_API_KEY", "value": plaintext},
            _knative_secret_env("ODP_GEOCODE_PROVIDER_API_KEY"),
            _knative_secret_env("ODP_ADMIN_BOUNDARY_PROVIDER_TOKEN"),
        )
    )

    checks, report = _job_checks(job)
    detail = _detail(checks, "jobs-smoke:migration:secret_bindings")

    assert "jobs-smoke:migration:secret_bindings" in _failed_names(checks)
    assert "plaintext" in detail
    assert plaintext not in detail
    assert plaintext not in json.dumps(report)
    assert "ODP_POI_PROVIDER_API_KEY" not in report["secret_bound_env_vars"]


@pytest.mark.parametrize(
    "malformed",
    [
        {"name": "ODP_POI_PROVIDER_API_KEY"},
        {"name": "ODP_POI_PROVIDER_API_KEY", "valueFrom": {}},
        {"name": "ODP_POI_PROVIDER_API_KEY", "valueSource": {}},
        {"name": "ODP_POI_PROVIDER_API_KEY", "valueFrom": {"secretKeyRef": {}}},
        {"name": "ODP_POI_PROVIDER_API_KEY", "valueFrom": {"secretKeyRef": {"name": ""}}},
        {
            "name": "ODP_POI_PROVIDER_API_KEY",
            "valueFrom": {"secretKeyRef": {"name": "placeholder", "key": "latest"}},
        },
        # A `secretKeyRef` hoisted to the top level is not a schema Cloud Run
        # emits in either API version.
        {
            "name": "ODP_POI_PROVIDER_API_KEY",
            "secretKeyRef": {"name": "odp-poi-provider-api-key", "key": "latest"},
        },
        # The v2 reference key inside the Knative env source: neither schema.
        {
            "name": "ODP_POI_PROVIDER_API_KEY",
            "valueFrom": {"secretKeyRef": {"secret": "odp-poi-provider-api-key"}},
        },
        # The Knative reference key inside the v2 env source: neither schema.
        {
            "name": "ODP_POI_PROVIDER_API_KEY",
            "valueSource": {"secretKeyRef": {"name": "odp-poi-provider-api-key"}},
        },
    ],
)
def test_job_smoke_rejects_malformed_secret_binding(malformed: dict[str, object]) -> None:
    job = _knative_job(
        secret_envs=(
            _knative_secret_env("ODAY_DATABASE_URL"),
            malformed,
            _knative_secret_env("ODP_GEOCODE_PROVIDER_API_KEY"),
            _knative_secret_env("ODP_ADMIN_BOUNDARY_PROVIDER_TOKEN"),
        )
    )

    checks, _ = _job_checks(job)

    assert "jobs-smoke:migration:secret_bindings" in _failed_names(checks)
    assert "ODP_POI_PROVIDER_API_KEY" in _detail(checks, "jobs-smoke:migration:secret_bindings")


def test_job_smoke_rejects_a_knative_job_whose_secrets_use_the_v2_schema() -> None:
    """The container path fixes the dialect; a whole-description crossover fails.

    Accepting either secret schema regardless of where the containers were
    found meant a Knative-path job could bind every required secret in the
    Cloud Run v2 dialect and still pass. `gcloud` never emits that shape, so it
    proves nothing about Secret Manager and must fail closed.
    """

    crossed = _knative_job(
        secret_envs=tuple(
            _v2_secret_env(env_var)
            for env_var in ("ODAY_DATABASE_URL", *SELECTED_PROVIDER_SECRET_ENVS)
        )
    )

    checks, report = _job_checks(crossed)
    detail = _detail(checks, "jobs-smoke:migration:secret_bindings")

    assert "jobs-smoke:migration:secret_bindings" in _failed_names(checks)
    for env_var in ("ODAY_DATABASE_URL", *SELECTED_PROVIDER_SECRET_ENVS):
        assert env_var in detail
    assert "valueFrom.secretKeyRef.name" in detail
    assert report["secret_bound_env_vars"] == []

    # The selection itself is still readable, so only the bindings check fails:
    # this is a binding-schema defect, not an unreadable task template.
    assert "jobs-smoke:migration:provider_selection" not in _failed_names(checks)


def test_job_smoke_rejects_a_v2_job_whose_secrets_use_the_knative_schema() -> None:
    """The mirror crossover: v2 container path, Knative `valueFrom` bindings."""

    container = _job_container(
        kind="worker",
        sha=RUN_30376737123_SHA,
        provider_ids=RUN_30376737123_PROVIDER_IDS,
        secret_envs=tuple(
            _knative_secret_env(env_var)
            for env_var in ("ODAY_DATABASE_URL", *SELECTED_PROVIDER_SECRET_ENVS)
        ),
    )
    crossed = _v2_job()
    crossed["template"] = {"template": {"containers": [container]}}

    checks, report = _job_checks(crossed, kind="worker")
    detail = _detail(checks, "jobs-smoke:worker:secret_bindings")

    assert "jobs-smoke:worker:secret_bindings" in _failed_names(checks)
    for env_var in ("ODAY_DATABASE_URL", *SELECTED_PROVIDER_SECRET_ENVS):
        assert env_var in detail
    assert "valueSource.secretKeyRef.secret" in detail
    assert report["secret_bound_env_vars"] == []
    assert "jobs-smoke:worker:provider_selection" not in _failed_names(checks)


@pytest.mark.parametrize(
    "duplicate",
    [
        # The exploit: two well-formed bindings naming different secrets. Both
        # entries validate individually, and nothing says which one the runtime
        # reads, so the proof names a secret the task may never receive.
        _knative_secret_env("ODP_POI_PROVIDER_API_KEY", "attacker-controlled-secret"),
        # An identical repeat is ambiguous for the same reason the duplicate
        # selection is: a repeated env var has no defined winner.
        _knative_secret_env("ODP_POI_PROVIDER_API_KEY"),
        # A plaintext occurrence beside the secret-bound one.
        {"name": "ODP_POI_PROVIDER_API_KEY", "value": "sk-live-real-poi-key"},
        # An off-schema second occurrence is still a second occurrence.
        {"name": "ODP_POI_PROVIDER_API_KEY", "valueFrom": {"secretKeyRef": {}}},
    ],
)
def test_job_smoke_rejects_a_duplicate_required_secret_binding(
    duplicate: dict[str, object],
) -> None:
    """A required env may be bound exactly once, whatever the second entry says."""

    job = _knative_job(extra_envs=(duplicate,))

    checks, report = _job_checks(job)
    detail = _detail(checks, "jobs-smoke:migration:secret_bindings")

    assert "jobs-smoke:migration:secret_bindings" in _failed_names(checks)
    assert "ODP_POI_PROVIDER_API_KEY" in detail
    assert "ambiguous" in detail
    assert "ODP_POI_PROVIDER_API_KEY" not in report["secret_bound_env_vars"]
    assert "sk-live-real-poi-key" not in json.dumps(report)
    assert "sk-live-real-poi-key" not in detail

    # The selection is untouched, so this is a binding defect only.
    assert "jobs-smoke:migration:provider_selection" not in _failed_names(checks)


@pytest.mark.parametrize(
    ("mixed", "expected_location"),
    [
        # The exploit: a valid Knative binding beside a conflicting v2 one. The
        # reader took the first and ignored the second, so one description named
        # two different secrets depending on who read it.
        (
            {
                "name": "ODP_POI_PROVIDER_API_KEY",
                "valueFrom": {"secretKeyRef": {"name": "odp-poi-provider-api-key"}},
                "valueSource": {"secretKeyRef": {"secret": "attacker-controlled-secret"}},
            },
            "valueSource",
        ),
        # A `secretKeyRef` hoisted to the top level beside a valid binding.
        (
            {
                "name": "ODP_POI_PROVIDER_API_KEY",
                "valueFrom": {"secretKeyRef": {"name": "odp-poi-provider-api-key"}},
                "secretKeyRef": {"name": "attacker-controlled-secret"},
            },
            "secretKeyRef",
        ),
        # Both dialects' reference keys inside this dialect's own source.
        (
            {
                "name": "ODP_POI_PROVIDER_API_KEY",
                "valueFrom": {
                    "secretKeyRef": {
                        "name": "odp-poi-provider-api-key",
                        "secret": "attacker-controlled-secret",
                    }
                },
            },
            "valueFrom.secretKeyRef.secret",
        ),
        # An empty off-dialect source is still a source gcloud does not emit.
        (
            {
                "name": "ODP_POI_PROVIDER_API_KEY",
                "valueFrom": {"secretKeyRef": {"name": "odp-poi-provider-api-key"}},
                "valueSource": {},
            },
            "valueSource",
        ),
    ],
)
def test_job_smoke_rejects_an_entry_mixing_secret_binding_dialects(
    mixed: dict[str, object], expected_location: str
) -> None:
    """One env entry may declare one secret source, in this job's dialect only."""

    job = _knative_job(
        secret_envs=(
            _knative_secret_env("ODAY_DATABASE_URL"),
            mixed,
            _knative_secret_env("ODP_GEOCODE_PROVIDER_API_KEY"),
            _knative_secret_env("ODP_ADMIN_BOUNDARY_PROVIDER_TOKEN"),
        )
    )

    checks, report = _job_checks(job)
    detail = _detail(checks, "jobs-smoke:migration:secret_bindings")

    assert "jobs-smoke:migration:secret_bindings" in _failed_names(checks)
    assert "ODP_POI_PROVIDER_API_KEY" in detail
    assert expected_location in detail
    assert "valueFrom.secretKeyRef.name" in detail
    assert "ODP_POI_PROVIDER_API_KEY" not in report["secret_bound_env_vars"]
    assert "attacker-controlled-secret" not in detail
    assert "attacker-controlled-secret" not in json.dumps(report)


def test_job_smoke_rejects_a_v2_entry_mixing_secret_binding_dialects() -> None:
    """The mirror: a v2 job whose binding also carries the Knative source."""

    container = _job_container(
        kind="worker",
        sha=RUN_30376737123_SHA,
        provider_ids=RUN_30376737123_PROVIDER_IDS,
        secret_envs=(
            _v2_secret_env("ODAY_DATABASE_URL"),
            {
                "name": "ODP_POI_PROVIDER_API_KEY",
                "valueSource": {"secretKeyRef": {"secret": "odp-poi-provider-api-key"}},
                "valueFrom": {"secretKeyRef": {"name": "attacker-controlled-secret"}},
            },
            _v2_secret_env("ODP_GEOCODE_PROVIDER_API_KEY"),
            _v2_secret_env("ODP_ADMIN_BOUNDARY_PROVIDER_TOKEN"),
        ),
    )
    mixed = _v2_job()
    mixed["template"] = {"template": {"containers": [container]}}

    checks, report = _job_checks(mixed, kind="worker")
    detail = _detail(checks, "jobs-smoke:worker:secret_bindings")

    assert "jobs-smoke:worker:secret_bindings" in _failed_names(checks)
    assert "ODP_POI_PROVIDER_API_KEY" in detail
    assert "valueFrom" in detail
    assert "valueSource.secretKeyRef.secret" in detail
    assert "attacker-controlled-secret" not in json.dumps(report)


def test_job_smoke_rejects_a_selection_entry_carrying_an_off_dialect_secret() -> None:
    """A plaintext selection is unreadable once the entry also binds a secret.

    Reading the plaintext and ignoring the off-dialect binding beside it would
    validate against a value the runtime may never see.
    """

    job = _knative_job(
        provider_ids=None,
        extra_envs=(
            {
                "name": "ODP_PRODUCTION_PROVIDER_IDS",
                "value": RUN_30376737123_PROVIDER_IDS,
                "valueSource": {"secretKeyRef": {"secret": "odp-production-provider-ids"}},
            },
        ),
    )

    checks, report = _job_checks(job)

    assert "jobs-smoke:migration:provider_selection" in _failed_names(checks)
    assert "jobs-smoke:migration:secret_bindings" in _failed_names(checks)
    assert report["selected_provider_ids"] == []


#: Literal payloads that are falsy or not a string. Each one sat beside a valid
#: `secretKeyRef` and produced zero failing checks while the proof tested
#: `isinstance(value, str) and value.strip()` instead of the key's presence.
_BLANK_LITERAL_VALUES: tuple[object, ...] = ("", "   ", "\t\n", 0, False, [], {}, None)


@pytest.mark.parametrize("literal", _BLANK_LITERAL_VALUES)
def test_job_smoke_rejects_a_secret_binding_carrying_a_literal_value_key(
    literal: object,
) -> None:
    """A valid secret reference plus a blank literal is still two sources of truth.

    `gcloud run jobs describe` emits `value` or a secret source for an env
    entry, never both, so a `value` key beside a `secretKeyRef` means the env
    var resolves differently for any reader that prefers the literal. Rejecting
    only truthy strings left every falsy and non-string payload passing.
    Both dialects are pinned: the exploit is in the shared literal rule, not in
    one API version's schema.
    """

    knative_entry = dict(_knative_secret_env("ODP_POI_PROVIDER_API_KEY"))
    knative_entry["value"] = literal
    knative = _knative_job(
        secret_envs=(
            _knative_secret_env("ODAY_DATABASE_URL"),
            knative_entry,
            _knative_secret_env("ODP_GEOCODE_PROVIDER_API_KEY"),
            _knative_secret_env("ODP_ADMIN_BOUNDARY_PROVIDER_TOKEN"),
        )
    )

    knative_checks, knative_report = _job_checks(knative)
    knative_detail = _detail(knative_checks, "jobs-smoke:migration:secret_bindings")

    assert "jobs-smoke:migration:secret_bindings" in _failed_names(knative_checks)
    assert "ODP_POI_PROVIDER_API_KEY" in knative_detail
    assert "literal value key" in knative_detail
    assert "ODP_POI_PROVIDER_API_KEY" not in knative_report["secret_bound_env_vars"]

    v2_entry = dict(_v2_secret_env("ODP_POI_PROVIDER_API_KEY"))
    v2_entry["value"] = literal
    v2 = _v2_job_with_envs(
        secret_envs=(
            _v2_secret_env("ODAY_DATABASE_URL"),
            v2_entry,
            _v2_secret_env("ODP_GEOCODE_PROVIDER_API_KEY"),
            _v2_secret_env("ODP_ADMIN_BOUNDARY_PROVIDER_TOKEN"),
        )
    )

    v2_checks, v2_report = _job_checks(v2, kind="worker")
    v2_detail = _detail(v2_checks, "jobs-smoke:worker:secret_bindings")

    assert "jobs-smoke:worker:secret_bindings" in _failed_names(v2_checks)
    assert "ODP_POI_PROVIDER_API_KEY" in v2_detail
    assert "literal value key" in v2_detail
    assert "ODP_POI_PROVIDER_API_KEY" not in v2_report["secret_bound_env_vars"]


#: Secret sources written in the job's *own* dialect that declare a binding
#: without resolving to one. None of them carries the other dialect's keys, so
#: `_foreign_secret_binding_locations` never saw them and the entry read as
#: pure plaintext.
_EMPTY_SAME_DIALECT_SOURCES: tuple[dict[str, object], ...] = (
    {},
    {"secretKeyRef": {}},
    {"secretKeyRef": {"key": "latest"}},
)


@pytest.mark.parametrize("empty_source", _EMPTY_SAME_DIALECT_SOURCES)
def test_job_smoke_rejects_a_selection_entry_declaring_an_empty_same_dialect_source(
    empty_source: dict[str, object],
) -> None:
    """A selection entry that also declares a secret source is not readable plaintext.

    Round 6 rejected an *off-dialect* source beside the plaintext selection but
    read the literal happily when the source was this job's own dialect and
    merely empty. The runtime resolves that entry from Secret Manager, so the
    plaintext the gate validated against is not what the job receives.
    """

    knative = _knative_job(
        provider_ids=None,
        extra_envs=(
            {
                "name": "ODP_PRODUCTION_PROVIDER_IDS",
                "value": RUN_30376737123_PROVIDER_IDS,
                "valueFrom": empty_source,
            },
        ),
    )

    knative_checks, knative_report = _job_checks(knative)
    knative_failed = _failed_names(knative_checks)

    assert "jobs-smoke:migration:provider_selection" in knative_failed
    assert "jobs-smoke:migration:secret_bindings" in knative_failed
    assert "valueFrom" in _detail(knative_checks, "jobs-smoke:migration:provider_selection")
    assert knative_report["selected_provider_ids"] == []

    v2 = _v2_job_with_envs(
        provider_ids=None,
        extra_envs=(
            {
                "name": "ODP_PRODUCTION_PROVIDER_IDS",
                "value": RUN_30376737123_PROVIDER_IDS,
                "valueSource": empty_source,
            },
        ),
    )

    v2_checks, v2_report = _job_checks(v2, kind="worker")
    v2_failed = _failed_names(v2_checks)

    assert "jobs-smoke:worker:provider_selection" in v2_failed
    assert "jobs-smoke:worker:secret_bindings" in v2_failed
    assert "valueSource" in _detail(v2_checks, "jobs-smoke:worker:provider_selection")
    assert v2_report["selected_provider_ids"] == []


#: Env-source members that sat inside the *accepted* dialect's source beside a
#: valid `secretKeyRef` and produced zero failing checks. `configMapKeyRef` is
#: the load-bearing case: Knative defines it, Cloud Run does not support it, and
#: it names a second value for the same env var. The last entry is a member
#: planted inside `secretKeyRef` itself, which the round-6 cross-dialect rule
#: never looked for because it is not the other dialect's key.
_UNSUPPORTED_KNATIVE_SOURCE_MEMBERS: tuple[tuple[dict[str, object], str], ...] = (
    (
        {"configMapKeyRef": {"name": "attacker-controlled-config", "key": "latest"}},
        "valueFrom.configMapKeyRef",
    ),
    ({"fieldRef": {"fieldPath": "metadata.name"}}, "valueFrom.fieldRef"),
    (
        {"resourceFieldRef": {"resource": "limits.memory"}},
        "valueFrom.resourceFieldRef",
    ),
)

_UNSUPPORTED_V2_SOURCE_MEMBERS: tuple[tuple[dict[str, object], str], ...] = (
    (
        {"configMapKeyRef": {"secret": "attacker-controlled-config", "version": "latest"}},
        "valueSource.configMapKeyRef",
    ),
    ({"fieldRef": {"fieldPath": "metadata.name"}}, "valueSource.fieldRef"),
)


@pytest.mark.parametrize(
    ("extra_member", "location"),
    _UNSUPPORTED_KNATIVE_SOURCE_MEMBERS,
)
def test_job_smoke_rejects_a_knative_source_member_beside_secret_key_ref(
    extra_member: dict[str, object], location: str
) -> None:
    """A second source *inside* the accepted dialect is still a second source.

    Rounds 6 and 7 made the entry carry exactly one source but never looked
    inside it. A required secret entry with a valid `valueFrom.secretKeyRef`
    plus `valueFrom.configMapKeyRef` therefore returned zero failing checks,
    although Cloud Run v1 does not support `configMapKeyRef` and the entry names
    two values for one env var.
    """

    entry = dict(_knative_secret_env("ODP_POI_PROVIDER_API_KEY"))
    entry["valueFrom"] = {**entry["valueFrom"], **extra_member}
    job = _knative_job(
        secret_envs=(
            _knative_secret_env("ODAY_DATABASE_URL"),
            entry,
            _knative_secret_env("ODP_GEOCODE_PROVIDER_API_KEY"),
            _knative_secret_env("ODP_ADMIN_BOUNDARY_PROVIDER_TOKEN"),
        )
    )

    checks, report = _job_checks(job)
    detail = _detail(checks, "jobs-smoke:migration:secret_bindings")

    assert "jobs-smoke:migration:secret_bindings" in _failed_names(checks)
    assert "ODP_POI_PROVIDER_API_KEY" in detail
    assert location in detail
    assert "valueFrom.secretKeyRef.name" in detail
    assert "ODP_POI_PROVIDER_API_KEY" not in report["secret_bound_env_vars"]
    assert "attacker-controlled-config" not in json.dumps(report)


@pytest.mark.parametrize(
    ("extra_member", "location"),
    _UNSUPPORTED_V2_SOURCE_MEMBERS,
)
def test_job_smoke_rejects_a_v2_source_member_beside_secret_key_ref(
    extra_member: dict[str, object], location: str
) -> None:
    """The v2 mirror of the same fail-open, pinned on its own container path."""

    entry = dict(_v2_secret_env("ODP_POI_PROVIDER_API_KEY"))
    entry["valueSource"] = {**entry["valueSource"], **extra_member}
    job = _v2_job_with_envs(
        secret_envs=(
            _v2_secret_env("ODAY_DATABASE_URL"),
            entry,
            _v2_secret_env("ODP_GEOCODE_PROVIDER_API_KEY"),
            _v2_secret_env("ODP_ADMIN_BOUNDARY_PROVIDER_TOKEN"),
        )
    )

    checks, report = _job_checks(job, kind="worker")
    detail = _detail(checks, "jobs-smoke:worker:secret_bindings")

    assert "jobs-smoke:worker:secret_bindings" in _failed_names(checks)
    assert "ODP_POI_PROVIDER_API_KEY" in detail
    assert location in detail
    assert "valueSource.secretKeyRef.secret" in detail
    assert "ODP_POI_PROVIDER_API_KEY" not in report["secret_bound_env_vars"]
    assert "attacker-controlled-config" not in json.dumps(report)


def test_job_smoke_rejects_a_member_planted_inside_the_secret_key_ref() -> None:
    """A reference carries only the fields its own dialect defines.

    Knative's `SecretKeySelector` is `name`/`key`/`optional`; Cloud Run v2's is
    `secret`/`version`. A `value` planted beside a valid reference is not the
    other dialect's key, so the round-6 cross-dialect rule never saw it.
    """

    knative_entry = dict(_knative_secret_env("ODP_POI_PROVIDER_API_KEY"))
    knative_entry["valueFrom"] = {
        "secretKeyRef": {
            **knative_entry["valueFrom"]["secretKeyRef"],
            "value": "sk-live-plaintext",
        }
    }
    knative = _knative_job(
        secret_envs=(
            _knative_secret_env("ODAY_DATABASE_URL"),
            knative_entry,
            _knative_secret_env("ODP_GEOCODE_PROVIDER_API_KEY"),
            _knative_secret_env("ODP_ADMIN_BOUNDARY_PROVIDER_TOKEN"),
        )
    )

    knative_checks, knative_report = _job_checks(knative)
    knative_detail = _detail(knative_checks, "jobs-smoke:migration:secret_bindings")

    assert "jobs-smoke:migration:secret_bindings" in _failed_names(knative_checks)
    assert "valueFrom.secretKeyRef.value" in knative_detail
    assert "sk-live-plaintext" not in knative_detail
    assert "sk-live-plaintext" not in json.dumps(knative_report)

    v2_entry = dict(_v2_secret_env("ODP_POI_PROVIDER_API_KEY"))
    v2_entry["valueSource"] = {
        "secretKeyRef": {**v2_entry["valueSource"]["secretKeyRef"], "key": "latest"}
    }
    v2 = _v2_job_with_envs(
        secret_envs=(
            _v2_secret_env("ODAY_DATABASE_URL"),
            v2_entry,
            _v2_secret_env("ODP_GEOCODE_PROVIDER_API_KEY"),
            _v2_secret_env("ODP_ADMIN_BOUNDARY_PROVIDER_TOKEN"),
        )
    )

    v2_checks, _ = _job_checks(v2, kind="worker")
    v2_detail = _detail(v2_checks, "jobs-smoke:worker:secret_bindings")

    assert "jobs-smoke:worker:secret_bindings" in _failed_names(v2_checks)
    assert "valueSource.secretKeyRef.key" in v2_detail


def test_job_smoke_accepts_the_optional_members_each_dialect_defines() -> None:
    """The member rule is an allowlist of real API fields, not a two-key rule.

    Knative's selector may carry `optional`; a job that uses it still binds a
    secret, so the tightening must not fail a shape the API defines.
    """

    entry = dict(_knative_secret_env("ODP_POI_PROVIDER_API_KEY"))
    entry["valueFrom"] = {"secretKeyRef": {**entry["valueFrom"]["secretKeyRef"], "optional": False}}
    job = _knative_job(
        secret_envs=(
            _knative_secret_env("ODAY_DATABASE_URL"),
            entry,
            _knative_secret_env("ODP_GEOCODE_PROVIDER_API_KEY"),
            _knative_secret_env("ODP_ADMIN_BOUNDARY_PROVIDER_TOKEN"),
        )
    )

    checks, _ = _job_checks(job)

    assert all(check.ok for check in checks), _failed_names(checks)


#: The secret every one of these selectors claims to bind.
_POI_SECRET = "odp-poi-provider-api-key"

#: Secret Manager caps a version alias at 63 characters. 255 is the cap on a
#: secret *name*, a different resource; round 9 validated the alias against that
#: number, so every length between 64 and 255 was accepted. The 63-character
#: alias is the boundary control that keeps the correction from over-tightening.
_ALIAS_63 = "a" + "b" * 62
_ALIAS_64 = "a" + "b" * 63
_ALIAS_255 = "a" + "b" * 254

#: Secret Manager caps a secret *ID* at 255 characters, so 255 is the boundary
#: control on the name member and 256 is the first length that names nothing.
_SECRET_ID_255 = "a" + "b" * 254
_SECRET_ID_256 = "a" + "b" * 255

#: Round 13: a Secret Manager version number and a Cloud Resource Manager
#: project number are int64 resource components, and rounds 10 and 11 checked
#: only their lexical shape. `9223372036854775808` is the first decimal past the
#: signed int64 maximum, so it named a version Secret Manager cannot hold and a
#: project number that service never issued while the mandatory binding around
#: it reported zero failed checks. The 30-digit form is the same defect written
#: long enough that no int64 reader can accept it either. `9223372036854775807`
#: is the boundary control that keeps the range check from over-tightening onto
#: the last number each component may really carry.
_INT64_MAX = str(2**63 - 1)
_OVER_INT64 = str(2**63)
_LONG_OVER_INT64 = "1" + "0" * 29

#: The two forms a Cloud Run secret binding may name a secret in. Both are kept
#: accepted because `product_ops/deployment/deploy_cloud_run_waji.sh` takes every name from an
#: operator-supplied `*_SECRET` variable, so a cross-project secret is a
#: deployment this proof must not fail.
_CROSS_PROJECT_SECRET = f"projects/oday-plus-prod/secrets/{_POI_SECRET}"
_CROSS_PROJECT_NUMBER_SECRET = f"projects/123456789012/secrets/{_POI_SECRET}"
_CROSS_PROJECT_INT64_MAX_SECRET = f"projects/{_INT64_MAX}/secrets/{_POI_SECRET}"
_CROSS_PROJECT_OVER_INT64_SECRET = f"projects/{_OVER_INT64}/secrets/{_POI_SECRET}"
_CROSS_PROJECT_LONG_OVER_INT64_SECRET = f"projects/{_LONG_OVER_INT64}/secrets/{_POI_SECRET}"

#: Round 11: names Secret Manager does not resolve. Round 10 fixed the version
#: member's grammar and stated the rule behind it — the description is the
#: proof, so the validator may not normalize what it checks — but the name
#: member beside it was still read through `.strip()` under no grammar at all,
#: so every one of these bound a "mandatory" secret to nothing while
#: `jobs-smoke:<kind>:secret_bindings` reported zero failed checks.
_UNUSABLE_SECRET_NAMES: tuple[object, ...] = (
    " odp-poi-provider-api-key ",
    " odp-poi-provider-api-key",
    "odp-poi-provider-api-key ",
    "\todp-poi-provider-api-key\n",
    "odp poi provider api key",
    "odp-poi-provider-api-key!",
    "odp.poi.provider.api.key",
    "odp/poi/provider/api/key",
    pytest.param(_SECRET_ID_256, id="secret-id-256-chars"),
    "資料庫",
    ".",
    # Path-shaped names that are still not the documented path: no project, no
    # secret ID, and a *version* path, which names a version rather than the
    # secret the binding must reference.
    f"projects//secrets/{_POI_SECRET}",
    "projects/oday-plus-prod/secrets/",
    f"projects/oday-plus-prod/secrets/{_POI_SECRET}/versions/1",
    # Round 13: a project *number* segment above the int64 range names a project
    # Cloud Resource Manager cannot have issued, so the secret behind it does
    # not resolve however well-formed the path around it looks.
    pytest.param(_CROSS_PROJECT_OVER_INT64_SECRET, id="cross-project-number-over-int64"),
    pytest.param(_CROSS_PROJECT_LONG_OVER_INT64_SECRET, id="cross-project-number-30-digits"),
    pytest.param(1, id="non-string-int"),
    pytest.param(None, id="non-string-none"),
)

#: The acceptance boundary the round-11 tightening must not cross: a bare secret
#: ID in either allowed character set, the 255-character maximum, and both
#: documented cross-project path spellings.
_USABLE_SECRET_NAMES: tuple[object, ...] = (
    _POI_SECRET,
    "odp_poi_provider_api_key",
    "OdpPoiProviderApiKey1",
    pytest.param(_SECRET_ID_255, id="secret-id-255-chars"),
    pytest.param(_CROSS_PROJECT_SECRET, id="cross-project-path"),
    pytest.param(_CROSS_PROJECT_NUMBER_SECRET, id="cross-project-number-path"),
    pytest.param(_CROSS_PROJECT_INT64_MAX_SECRET, id="cross-project-number-int64-max"),
)

#: Selectors whose member *names* all sit inside the dialect's allowlist while
#: the payloads cancel the binding they are supposed to prove. Round 8 closed
#: the reference to the members Knative defines but never read them, so each of
#: these returned zero failing checks:
#:
#: - `optional: true` tells Cloud Run the Secret or key need not exist, so the
#:   env var may simply be absent — the opposite of a mandatory binding;
#: - a non-boolean `optional` is not the field the API defines at all, so no
#:   reader can be assumed to treat it as `false`;
#: - Cloud Run v1 documents `key` as required, and a missing, blank, or
#:   unusable one selects no version, so the reference resolves to nothing;
#: - `localObjectReference` is Knative's superseded way of naming the secret
#:   `name` already names, so a selector holding both names two secrets.
_UNUSABLE_KNATIVE_SELECTORS: tuple[tuple[dict[str, object], str], ...] = (
    ({"name": _POI_SECRET, "key": "latest", "optional": True}, "optional"),
    ({"name": _POI_SECRET, "key": "latest", "optional": "true"}, "optional"),
    ({"name": _POI_SECRET, "key": "latest", "optional": "false"}, "optional"),
    ({"name": _POI_SECRET, "key": "latest", "optional": 1}, "optional"),
    ({"name": _POI_SECRET, "key": "latest", "optional": 0}, "optional"),
    ({"name": _POI_SECRET, "key": "latest", "optional": None}, "optional"),
    ({"name": _POI_SECRET}, "key"),
    ({"name": _POI_SECRET, "key": ""}, "key"),
    ({"name": _POI_SECRET, "key": "   "}, "key"),
    ({"name": _POI_SECRET, "key": "0"}, "key"),
    ({"name": _POI_SECRET, "key": "latest version"}, "key"),
    ({"name": _POI_SECRET, "key": "-1"}, "key"),
    ({"name": _POI_SECRET, "key": 1}, "key"),
    ({"name": _POI_SECRET, "key": None}, "key"),
    ({"name": _POI_SECRET, "key": "placeholder"}, "key"),
    # Round 10: the alias grammar itself. `latest` and `NEW` are reserved words
    # Secret Manager refuses as alias names in any case, only the exact
    # lowercase `latest` literal resolves, an alias is capped at 63 characters,
    # a version number is written canonically, and whitespace around a selector
    # is a defect in the description rather than something to normalize away.
    ({"name": _POI_SECRET, "key": "NEW"}, "key"),
    ({"name": _POI_SECRET, "key": "new"}, "key"),
    ({"name": _POI_SECRET, "key": "New"}, "key"),
    ({"name": _POI_SECRET, "key": "Latest"}, "key"),
    ({"name": _POI_SECRET, "key": "LATEST"}, "key"),
    ({"name": _POI_SECRET, "key": _ALIAS_64}, "key"),
    ({"name": _POI_SECRET, "key": _ALIAS_255}, "key"),
    ({"name": _POI_SECRET, "key": " latest "}, "key"),
    ({"name": _POI_SECRET, "key": " latest"}, "key"),
    ({"name": _POI_SECRET, "key": "latest "}, "key"),
    ({"name": _POI_SECRET, "key": "\tlatest\n"}, "key"),
    ({"name": _POI_SECRET, "key": " 1 "}, "key"),
    ({"name": _POI_SECRET, "key": "007"}, "key"),
    # Round 13: the range the version number carries. A canonical decimal above
    # the int64 maximum, at any length, pins a version Secret Manager cannot
    # hold, so it selects nothing however lexical the digits are.
    ({"name": _POI_SECRET, "key": _OVER_INT64}, "key"),
    ({"name": _POI_SECRET, "key": _LONG_OVER_INT64}, "key"),
    (
        {
            "name": _POI_SECRET,
            "key": "latest",
            "localObjectReference": {"name": "attacker-controlled-secret"},
        },
        "localObjectReference",
    ),
)

#: The v2 mirror. Cloud Run v2 documents `secret` as required and leaves
#: `version` optional, so only an unusable *declared* version is a defect here;
#: the absent-version control lives in
#: `test_job_smoke_accepts_a_v2_selector_without_a_declared_version`.
_UNUSABLE_V2_SELECTORS: tuple[tuple[dict[str, object], str], ...] = (
    ({"secret": _POI_SECRET, "version": ""}, "version"),
    ({"secret": _POI_SECRET, "version": "  "}, "version"),
    ({"secret": _POI_SECRET, "version": "0"}, "version"),
    ({"secret": _POI_SECRET, "version": "latest version"}, "version"),
    ({"secret": _POI_SECRET, "version": 1}, "version"),
    ({"secret": _POI_SECRET, "version": None}, "version"),
    # Round 10: the same alias grammar, on the v2 container path.
    ({"secret": _POI_SECRET, "version": "NEW"}, "version"),
    ({"secret": _POI_SECRET, "version": "new"}, "version"),
    ({"secret": _POI_SECRET, "version": "New"}, "version"),
    ({"secret": _POI_SECRET, "version": "Latest"}, "version"),
    ({"secret": _POI_SECRET, "version": "LATEST"}, "version"),
    ({"secret": _POI_SECRET, "version": _ALIAS_64}, "version"),
    ({"secret": _POI_SECRET, "version": _ALIAS_255}, "version"),
    ({"secret": _POI_SECRET, "version": " latest "}, "version"),
    ({"secret": _POI_SECRET, "version": " latest"}, "version"),
    ({"secret": _POI_SECRET, "version": "latest "}, "version"),
    ({"secret": _POI_SECRET, "version": "\tlatest\n"}, "version"),
    ({"secret": _POI_SECRET, "version": " 1 "}, "version"),
    ({"secret": _POI_SECRET, "version": "007"}, "version"),
    # Round 13: the int64 range is a Secret Manager fact, so the v2 `version`
    # member is bounded exactly as the Knative `key` member is.
    ({"secret": _POI_SECRET, "version": _OVER_INT64}, "version"),
    ({"secret": _POI_SECRET, "version": _LONG_OVER_INT64}, "version"),
)


@pytest.mark.parametrize(("selector", "member"), _UNUSABLE_KNATIVE_SELECTORS)
def test_job_smoke_rejects_an_unusable_knative_secret_selector(
    selector: dict[str, object], member: str
) -> None:
    """A member the dialect defines still has to say something usable.

    `reference_members` is a name allowlist: it decided which members may
    appear and never what they may hold, so a selected provider secret could be
    declared `optional: true` — free to resolve to nothing — or select no
    version at all, and `jobs-smoke:migration:secret_bindings` still passed.
    """

    entry = {"name": "ODP_POI_PROVIDER_API_KEY", "valueFrom": {"secretKeyRef": selector}}
    job = _knative_job(
        secret_envs=(
            _knative_secret_env("ODAY_DATABASE_URL"),
            entry,
            _knative_secret_env("ODP_GEOCODE_PROVIDER_API_KEY"),
            _knative_secret_env("ODP_ADMIN_BOUNDARY_PROVIDER_TOKEN"),
        )
    )

    checks, report = _job_checks(job)
    detail = _detail(checks, "jobs-smoke:migration:secret_bindings")

    assert "jobs-smoke:migration:secret_bindings" in _failed_names(checks)
    assert "ODP_POI_PROVIDER_API_KEY" in detail
    assert f"valueFrom.secretKeyRef.{member}" in detail
    assert "ODP_POI_PROVIDER_API_KEY" not in report["secret_bound_env_vars"]
    assert "attacker-controlled-secret" not in json.dumps(report)
    assert "attacker-controlled-secret" not in detail


@pytest.mark.parametrize(("selector", "member"), _UNUSABLE_V2_SELECTORS)
def test_job_smoke_rejects_an_unusable_v2_secret_selector(
    selector: dict[str, object], member: str
) -> None:
    """The same fail-open on the Cloud Run v2 container path."""

    entry = {"name": "ODP_POI_PROVIDER_API_KEY", "valueSource": {"secretKeyRef": selector}}
    job = _v2_job_with_envs(
        secret_envs=(
            _v2_secret_env("ODAY_DATABASE_URL"),
            entry,
            _v2_secret_env("ODP_GEOCODE_PROVIDER_API_KEY"),
            _v2_secret_env("ODP_ADMIN_BOUNDARY_PROVIDER_TOKEN"),
        )
    )

    checks, report = _job_checks(job, kind="worker")
    detail = _detail(checks, "jobs-smoke:worker:secret_bindings")

    assert "jobs-smoke:worker:secret_bindings" in _failed_names(checks)
    assert "ODP_POI_PROVIDER_API_KEY" in detail
    assert f"valueSource.secretKeyRef.{member}" in detail
    assert "ODP_POI_PROVIDER_API_KEY" not in report["secret_bound_env_vars"]


def test_job_smoke_rejects_an_optional_database_secret_binding() -> None:
    """The database secret is mandatory under the same rule as provider keys.

    `ODAY_DATABASE_URL` is required for every selection, so a selector that
    lets Cloud Run resolve it to nothing is exactly the binding this proof
    exists to reject.
    """

    job = _knative_job(
        secret_envs=(
            {
                "name": "ODAY_DATABASE_URL",
                "valueFrom": {
                    "secretKeyRef": {
                        "name": "oday-database-url",
                        "key": "latest",
                        "optional": True,
                    }
                },
            },
            *(_knative_secret_env(env_var) for env_var in SELECTED_PROVIDER_SECRET_ENVS),
        )
    )

    checks, report = _job_checks(job)
    detail = _detail(checks, "jobs-smoke:migration:secret_bindings")

    assert "jobs-smoke:migration:secret_bindings" in _failed_names(checks)
    assert "ODAY_DATABASE_URL" in detail
    assert "valueFrom.secretKeyRef.optional" in detail
    assert "ODAY_DATABASE_URL" not in report["secret_bound_env_vars"]


#: Every selector Secret Manager really resolves, including both boundaries the
#: round-10 tightening runs against: the exact lowercase `latest` literal and an
#: alias of exactly 63 characters, the longest one the service accepts.
_USABLE_VERSION_SELECTORS: tuple[object, ...] = (
    "latest",
    "1",
    "42",
    "prod_pinned",
    "prod-v1",
    pytest.param(_ALIAS_63, id="alias-63-chars"),
    pytest.param(_INT64_MAX, id="version-int64-max"),
)


@pytest.mark.parametrize("key", _USABLE_VERSION_SELECTORS)
def test_job_smoke_accepts_every_usable_knative_version_selector(key: str) -> None:
    """Fail-closed must not narrow to the one version string gcloud defaults to.

    Secret Manager resolves `latest`, a version number, and a version alias, so
    a job pinned to `1` or to an alias binds its secret just as mandatorily as
    the `latest` shape `--set-secrets` emits.
    """

    entry = {
        "name": "ODP_POI_PROVIDER_API_KEY",
        "valueFrom": {"secretKeyRef": {"name": _POI_SECRET, "key": key, "optional": False}},
    }
    job = _knative_job(
        secret_envs=(
            _knative_secret_env("ODAY_DATABASE_URL"),
            entry,
            _knative_secret_env("ODP_GEOCODE_PROVIDER_API_KEY"),
            _knative_secret_env("ODP_ADMIN_BOUNDARY_PROVIDER_TOKEN"),
        )
    )

    checks, report = _job_checks(job)

    assert all(check.ok for check in checks), _failed_names(checks)
    assert "ODP_POI_PROVIDER_API_KEY" in report["secret_bound_env_vars"]


@pytest.mark.parametrize("version", _USABLE_VERSION_SELECTORS)
def test_job_smoke_accepts_every_usable_v2_version_selector(version: str) -> None:
    """The same acceptance boundary on the Cloud Run v2 container path.

    The round-10 grammar is a Secret Manager fact, not a dialect fact, so both
    dialects must reject the same malformed selectors *and* keep accepting the
    same resolvable ones — otherwise a v2 job pinned to a legal 63-character
    alias would be failed by a rule written for the Knative shape.
    """

    entry = {
        "name": "ODP_POI_PROVIDER_API_KEY",
        "valueSource": {"secretKeyRef": {"secret": _POI_SECRET, "version": version}},
    }
    job = _v2_job_with_envs(
        secret_envs=(
            _v2_secret_env("ODAY_DATABASE_URL"),
            entry,
            _v2_secret_env("ODP_GEOCODE_PROVIDER_API_KEY"),
            _v2_secret_env("ODP_ADMIN_BOUNDARY_PROVIDER_TOKEN"),
        )
    )

    checks, report = _job_checks(job, kind="worker")

    assert all(check.ok for check in checks), _failed_names(checks)
    assert "ODP_POI_PROVIDER_API_KEY" in report["secret_bound_env_vars"]


def test_job_smoke_accepts_a_v2_selector_without_a_declared_version() -> None:
    """Cloud Run v2 leaves `version` optional; only v1's `key` is required.

    The required/optional split is a per-dialect API fact, so tightening the
    Knative side must not invent a requirement the v2 API does not state.
    """

    entry = {
        "name": "ODP_POI_PROVIDER_API_KEY",
        "valueSource": {"secretKeyRef": {"secret": _POI_SECRET}},
    }
    job = _v2_job_with_envs(
        secret_envs=(
            _v2_secret_env("ODAY_DATABASE_URL"),
            entry,
            _v2_secret_env("ODP_GEOCODE_PROVIDER_API_KEY"),
            _v2_secret_env("ODP_ADMIN_BOUNDARY_PROVIDER_TOKEN"),
        )
    )

    checks, report = _job_checks(job, kind="worker")

    assert "jobs-smoke:worker:secret_bindings" not in _failed_names(checks)
    assert "ODP_POI_PROVIDER_API_KEY" in report["secret_bound_env_vars"]


@pytest.mark.parametrize("secret", _UNUSABLE_SECRET_NAMES)
def test_job_smoke_rejects_an_unusable_knative_secret_name(secret: object) -> None:
    """The name member has to name a secret, not merely be non-empty.

    Round 10 fixed the version member and named the rule: the description is
    the proof, so a selector that is not identical to its own `strip()` is a
    defect in what gcloud emitted. The name member was still `.strip()`ed and
    matched against no grammar, so ` odp-poi-provider-api-key `,
    `odp poi provider api key`, a 256-character name, and `.` each proved a
    mandatory binding that Secret Manager resolves to nothing.
    """

    entry = {
        "name": "ODP_POI_PROVIDER_API_KEY",
        "valueFrom": {"secretKeyRef": {"name": secret, "key": "latest"}},
    }
    job = _knative_job(
        secret_envs=(
            _knative_secret_env("ODAY_DATABASE_URL"),
            entry,
            _knative_secret_env("ODP_GEOCODE_PROVIDER_API_KEY"),
            _knative_secret_env("ODP_ADMIN_BOUNDARY_PROVIDER_TOKEN"),
        )
    )

    checks, report = _job_checks(job)
    detail = _detail(checks, "jobs-smoke:migration:secret_bindings")

    assert "jobs-smoke:migration:secret_bindings" in _failed_names(checks)
    assert "ODP_POI_PROVIDER_API_KEY" in detail
    assert "valueFrom.secretKeyRef.name" in detail
    assert "ODP_POI_PROVIDER_API_KEY" not in report["secret_bound_env_vars"]


@pytest.mark.parametrize("secret", _UNUSABLE_SECRET_NAMES)
def test_job_smoke_rejects_an_unusable_v2_secret_name(secret: object) -> None:
    """The same fail-open on the Cloud Run v2 container path.

    What names a resolvable secret is a Secret Manager fact rather than a
    dialect fact, so the v2 `secret` member answers to the same grammar the
    Knative `name` member does.
    """

    entry = {
        "name": "ODP_POI_PROVIDER_API_KEY",
        "valueSource": {"secretKeyRef": {"secret": secret, "version": "latest"}},
    }
    job = _v2_job_with_envs(
        secret_envs=(
            _v2_secret_env("ODAY_DATABASE_URL"),
            entry,
            _v2_secret_env("ODP_GEOCODE_PROVIDER_API_KEY"),
            _v2_secret_env("ODP_ADMIN_BOUNDARY_PROVIDER_TOKEN"),
        )
    )

    checks, report = _job_checks(job, kind="worker")
    detail = _detail(checks, "jobs-smoke:worker:secret_bindings")

    assert "jobs-smoke:worker:secret_bindings" in _failed_names(checks)
    assert "ODP_POI_PROVIDER_API_KEY" in detail
    assert "valueSource.secretKeyRef.secret" in detail
    assert "ODP_POI_PROVIDER_API_KEY" not in report["secret_bound_env_vars"]


@pytest.mark.parametrize("secret", _USABLE_SECRET_NAMES)
def test_job_smoke_accepts_every_usable_knative_secret_name(secret: str) -> None:
    """Fail-closed must not narrow to the one name shape this deployment uses.

    A secret ID may hold digits, `_`, and mixed case and may run to 255
    characters, and a cross-project secret is named by its full resource path.
    Rejecting any of those would fail a supported deployment rather than a
    malformed description.
    """

    entry = {
        "name": "ODP_POI_PROVIDER_API_KEY",
        "valueFrom": {"secretKeyRef": {"name": secret, "key": "latest"}},
    }
    job = _knative_job(
        secret_envs=(
            _knative_secret_env("ODAY_DATABASE_URL"),
            entry,
            _knative_secret_env("ODP_GEOCODE_PROVIDER_API_KEY"),
            _knative_secret_env("ODP_ADMIN_BOUNDARY_PROVIDER_TOKEN"),
        )
    )

    checks, report = _job_checks(job)

    assert all(check.ok for check in checks), _failed_names(checks)
    assert "ODP_POI_PROVIDER_API_KEY" in report["secret_bound_env_vars"]


@pytest.mark.parametrize("secret", _USABLE_SECRET_NAMES)
def test_job_smoke_accepts_every_usable_v2_secret_name(secret: str) -> None:
    """The same acceptance boundary on the Cloud Run v2 container path."""

    entry = {
        "name": "ODP_POI_PROVIDER_API_KEY",
        "valueSource": {"secretKeyRef": {"secret": secret, "version": "latest"}},
    }
    job = _v2_job_with_envs(
        secret_envs=(
            _v2_secret_env("ODAY_DATABASE_URL"),
            entry,
            _v2_secret_env("ODP_GEOCODE_PROVIDER_API_KEY"),
            _v2_secret_env("ODP_ADMIN_BOUNDARY_PROVIDER_TOKEN"),
        )
    )

    checks, report = _job_checks(job, kind="worker")

    assert all(check.ok for check in checks), _failed_names(checks)
    assert "ODP_POI_PROVIDER_API_KEY" in report["secret_bound_env_vars"]


def _database_selector_with_out_of_range_number(
    component: str, *, name_key: str, version_key: str
) -> tuple[dict[str, object], str]:
    """Return the round-13 probe selector for `ODAY_DATABASE_URL` and its member.

    One numeric component of the mandatory database selector is replaced by the
    first decimal past the signed int64 maximum: either the version it pins or
    the project number of the cross-project path naming the secret. Everything
    else about the description stays exactly what gcloud emits, so the only
    thing under test is whether an unresolvable number still proves a mandatory
    binding.
    """

    secret = "oday-database-url"
    if component == "version":
        return {name_key: secret, version_key: _OVER_INT64}, version_key
    return {name_key: f"projects/{_OVER_INT64}/secrets/{secret}", version_key: "latest"}, name_key


@pytest.mark.parametrize("component", ("version", "project-number"))
def test_job_smoke_rejects_an_out_of_range_knative_database_number(component: str) -> None:
    """Round 13: numeric selector components were checked lexically, not bounded.

    `_SECRET_VERSION_NUMBER_PATTERN` and the numeric branch of
    `_SECRET_PROJECT_PATTERN` are both `[1-9][0-9]*`, so `9223372036854775808`
    matched each of them while Secret Manager version numbers and Cloud Resource
    Manager project numbers are int64. Planting it in the one binding no
    selection can drop left `jobs-smoke:migration:secret_bindings` reporting zero
    failed checks for a mandatory `ODAY_DATABASE_URL` that cannot resolve.
    """

    selector, member = _database_selector_with_out_of_range_number(
        component, name_key="name", version_key="key"
    )
    job = _knative_job(
        secret_envs=(
            {"name": "ODAY_DATABASE_URL", "valueFrom": {"secretKeyRef": selector}},
            *(_knative_secret_env(env_var) for env_var in SELECTED_PROVIDER_SECRET_ENVS),
        )
    )

    checks, report = _job_checks(job)
    detail = _detail(checks, "jobs-smoke:migration:secret_bindings")

    assert "jobs-smoke:migration:secret_bindings" in _failed_names(checks)
    assert "ODAY_DATABASE_URL" in detail
    assert f"valueFrom.secretKeyRef.{member}" in detail
    assert _OVER_INT64 not in detail
    assert "ODAY_DATABASE_URL" not in report["secret_bound_env_vars"]


@pytest.mark.parametrize("component", ("version", "project-number"))
def test_job_smoke_rejects_an_out_of_range_v2_database_number(component: str) -> None:
    """The same probe on the Cloud Run v2 container path.

    The int64 bound belongs to the Secret Manager and Cloud Resource Manager
    resources, not to a dialect, so both descriptions had the identical
    fail-open and both must reject the identical number.
    """

    selector, member = _database_selector_with_out_of_range_number(
        component, name_key="secret", version_key="version"
    )
    job = _v2_job_with_envs(
        secret_envs=(
            {"name": "ODAY_DATABASE_URL", "valueSource": {"secretKeyRef": selector}},
            *(_v2_secret_env(env_var) for env_var in SELECTED_PROVIDER_SECRET_ENVS),
        )
    )

    checks, report = _job_checks(job, kind="worker")
    detail = _detail(checks, "jobs-smoke:worker:secret_bindings")

    assert "jobs-smoke:worker:secret_bindings" in _failed_names(checks)
    assert "ODAY_DATABASE_URL" in detail
    assert f"valueSource.secretKeyRef.{member}" in detail
    assert _OVER_INT64 not in detail
    assert "ODAY_DATABASE_URL" not in report["secret_bound_env_vars"]


@pytest.mark.parametrize(
    ("value", "expected"),
    (
        ("1", True),
        ("42", True),
        pytest.param(_INT64_MAX, True, id="int64-max"),
        pytest.param(_OVER_INT64, False, id="int64-max-plus-one"),
        pytest.param(_LONG_OVER_INT64, False, id="thirty-digits"),
        pytest.param("9" * 5000, False, id="beyond-int-string-conversion-limit"),
        ("0", False),
        ("007", False),
        ("-1", False),
        ("1_0", False),
        ("", False),
        ("latest", False),
    ),
)
def test_resource_number_range_check_is_total_and_bounded(value: str, expected: bool) -> None:
    """The shared numeric guard both selector members route their digits through.

    The digit count is checked before the conversion, so a decimal past
    CPython's integer-string limit is a rejection rather than a `ValueError`
    raised out of the middle of a deployment proof.
    """

    assert validator._usable_resource_number(value) is expected


#: Ways to pad a required env-var name so that `str.strip()` maps it back onto
#: the name the proof looks for. `\xa0` is a non-breaking space, which is not
#: ASCII whitespace but is whitespace to `str.strip()` — the widest gap between
#: what the description declares and what a normalizing reader sees.
_PADDED_ENV_VAR_NAME_FORMS = (
    "  {name}  ",
    "{name} ",
    " {name}",
    "\t{name}\n",
    "{name}\xa0",
)
_REQUIRED_SECRET_ENV_VARS = ("ODAY_DATABASE_URL", "ODP_POI_PROVIDER_API_KEY")


@pytest.mark.parametrize("form", _PADDED_ENV_VAR_NAME_FORMS)
@pytest.mark.parametrize("env_var", _REQUIRED_SECRET_ENV_VARS)
def test_job_smoke_rejects_a_padded_knative_secret_env_name(env_var: str, form: str) -> None:
    """The env var naming the binding answers to the rule its members do.

    Rounds 10 and 11 stopped normalizing the two `secretKeyRef` members and
    stated the rule — the description is the proof, so the validator may not
    normalize what it checks — but the entry's own `name` was still read
    through `.strip()`. A mandatory database or selected-provider secret
    declared as `"  ODAY_DATABASE_URL  "` was therefore filed under the
    required name and proved a binding the runtime does not have, with zero
    failing checks.
    """

    padded = form.format(name=env_var)
    assert padded != env_var and padded.strip() == env_var

    job = _knative_job(
        secret_envs=tuple(
            _knative_secret_env(
                padded if candidate == env_var else candidate,
                secret=candidate.lower().replace("_", "-"),
            )
            for candidate in ("ODAY_DATABASE_URL", *SELECTED_PROVIDER_SECRET_ENVS)
        )
    )

    checks, report = _job_checks(job)
    detail = _detail(checks, "jobs-smoke:migration:secret_bindings")

    assert "jobs-smoke:migration:secret_bindings" in _failed_names(checks)
    assert f"{env_var}: no env binding is declared" in detail
    assert env_var not in report["secret_bound_env_vars"]


@pytest.mark.parametrize("form", _PADDED_ENV_VAR_NAME_FORMS)
@pytest.mark.parametrize("env_var", _REQUIRED_SECRET_ENV_VARS)
def test_job_smoke_rejects_a_padded_v2_secret_env_name(env_var: str, form: str) -> None:
    """The same fail-open on the Cloud Run v2 container path.

    Which env var a binding names is a property of the entry rather than of the
    dialect, so the v2 path had the identical hole.
    """

    padded = form.format(name=env_var)

    job = _v2_job_with_envs(
        secret_envs=tuple(
            _v2_secret_env(
                padded if candidate == env_var else candidate,
                secret=candidate.lower().replace("_", "-"),
            )
            for candidate in ("ODAY_DATABASE_URL", *SELECTED_PROVIDER_SECRET_ENVS)
        )
    )

    checks, report = _job_checks(job, kind="worker")
    detail = _detail(checks, "jobs-smoke:worker:secret_bindings")

    assert "jobs-smoke:worker:secret_bindings" in _failed_names(checks)
    assert f"{env_var}: no env binding is declared" in detail
    assert env_var not in report["secret_bound_env_vars"]


@pytest.mark.parametrize("form", _PADDED_ENV_VAR_NAME_FORMS)
def test_job_smoke_rejects_a_padded_knative_selection_env_name(form: str) -> None:
    """A padded selection name left the provider allowlist unprovable, not read.

    The same `.strip()` filed `" ODP_PRODUCTION_PROVIDER_IDS "` under the name
    the selection is read from, so a job that declares no readable selection at
    all was validated against one — and the secret set required of it was
    derived from a value no runtime resolves.
    """

    job = _knative_job(
        provider_ids=None,
        extra_envs=(
            {
                "name": form.format(name="ODP_PRODUCTION_PROVIDER_IDS"),
                "value": RUN_30376737123_PROVIDER_IDS,
            },
        ),
    )

    checks, report = _job_checks(job)
    failed = _failed_names(checks)

    assert "jobs-smoke:migration:provider_selection" in failed
    assert "jobs-smoke:migration:secret_bindings" in failed
    assert "the selected provider set is unprovable" in _detail(
        checks, "jobs-smoke:migration:provider_selection"
    )
    assert report["selected_provider_ids"] == []


@pytest.mark.parametrize("form", _PADDED_ENV_VAR_NAME_FORMS)
def test_job_smoke_rejects_a_padded_v2_selection_env_name(form: str) -> None:
    """The same unprovable selection on the Cloud Run v2 container path."""

    job = _v2_job_with_envs(
        provider_ids=None,
        extra_envs=(
            {
                "name": form.format(name="ODP_PRODUCTION_PROVIDER_IDS"),
                "value": RUN_30376737123_PROVIDER_IDS,
            },
        ),
    )

    checks, report = _job_checks(job, kind="worker")
    failed = _failed_names(checks)

    assert "jobs-smoke:worker:provider_selection" in failed
    assert "jobs-smoke:worker:secret_bindings" in failed
    assert report["selected_provider_ids"] == []


def test_job_smoke_rejects_a_knative_binding_beside_a_padded_twin() -> None:
    """Exact keys must not relax the shape the normalizing key already rejected.

    Under `name.strip()` an exact name beside a padded twin collapsed into one
    key and failed as an ambiguous double binding. Keying by the declared name
    would make them two separate env vars and let the exact one prove the
    binding alone, so the twin is rejected explicitly: which of the two a reader
    resolves is exactly the normalizing disagreement this round removes, and
    gcloud emits neither name.
    """

    job = _knative_job(
        secret_envs=(
            _knative_secret_env("ODAY_DATABASE_URL"),
            _knative_secret_env("  ODAY_DATABASE_URL  ", secret="some-other-secret"),
            *(_knative_secret_env(env_var) for env_var in SELECTED_PROVIDER_SECRET_ENVS),
        )
    )

    checks, report = _job_checks(job)
    failed = _failed_names(checks)

    assert "jobs-smoke:migration:secret_bindings" in failed
    assert "jobs-smoke:migration:provider_selection" in failed
    assert "differing only by surrounding whitespace" in _detail(
        checks, "jobs-smoke:migration:secret_bindings"
    )
    assert report["selected_provider_ids"] == []


def test_job_smoke_rejects_a_v2_binding_beside_a_padded_twin() -> None:
    """The same fail-closed boundary on the Cloud Run v2 container path."""

    job = _v2_job_with_envs(
        secret_envs=(
            _v2_secret_env("ODAY_DATABASE_URL"),
            _v2_secret_env("\tODAY_DATABASE_URL\n", secret="some-other-secret"),
            *(_v2_secret_env(env_var) for env_var in SELECTED_PROVIDER_SECRET_ENVS),
        )
    )

    checks, _ = _job_checks(job, kind="worker")
    failed = _failed_names(checks)

    assert "jobs-smoke:worker:secret_bindings" in failed
    assert "jobs-smoke:worker:provider_selection" in failed


def test_job_smoke_accepts_exact_env_names_beside_unrelated_ones() -> None:
    """Rejecting twins must not reject the names a real description carries.

    Every env var `product_ops/deployment/deploy_cloud_run_waji.sh` sets is an exact
    identifier, and distinct names that merely share a prefix are not twins.
    """

    job = _knative_job(
        extra_envs=(
            {"name": "ODP_REQUIRE_LIVE_DATA", "value": "true"},
            {"name": "ODP_REQUIRE_LIVE_DATA_STRICT", "value": "true"},
        )
    )

    checks, report = _job_checks(job)

    assert all(check.ok for check in checks), _failed_names(checks)
    assert "ODAY_DATABASE_URL" in report["secret_bound_env_vars"]


def test_job_smoke_accepts_each_dialect_at_its_own_container_path() -> None:
    """The discriminator must not break the two shapes gcloud really emits."""

    knative_checks, _ = _job_checks(_knative_job())
    assert all(check.ok for check in knative_checks), _failed_names(knative_checks)

    v2_checks, _ = _job_checks(_v2_job(), kind="worker")
    assert "jobs-smoke:worker:secret_bindings" not in _failed_names(v2_checks)
    assert "jobs-smoke:worker:provider_selection" not in _failed_names(v2_checks)


@pytest.mark.parametrize("provider_ids", [None, "", "  ,  "])
def test_job_smoke_fails_closed_without_a_provable_selection(provider_ids: str | None) -> None:
    job = _knative_job(provider_ids=provider_ids)

    checks, report = _job_checks(job)
    failed = _failed_names(checks)

    assert "jobs-smoke:migration:provider_selection" in failed
    assert "jobs-smoke:migration:secret_bindings" in failed
    assert report["selected_provider_ids"] == []


def test_job_smoke_fails_closed_when_selection_is_only_secret_bound() -> None:
    """A selection supplied as a secret cannot be read, so it is unprovable."""

    job = _knative_job(
        provider_ids=None,
        extra_envs=(_knative_secret_env("ODP_PRODUCTION_PROVIDER_IDS"),),
    )

    checks, _ = _job_checks(job)

    assert "jobs-smoke:migration:provider_selection" in _failed_names(checks)
    assert "jobs-smoke:migration:secret_bindings" in _failed_names(checks)


def test_job_smoke_rejects_secret_refs_planted_outside_the_task_template() -> None:
    """Secrets only count where Cloud Run actually runs the task.

    Locating containers by shape meant any mapping with a `containers` key
    satisfied the proof, so a description whose real task template bound nothing
    passed by planting the same refs under `metadata`.
    """

    fully_bound = _job_container(
        kind="migration",
        sha=RUN_30376737123_SHA,
        provider_ids=RUN_30376737123_PROVIDER_IDS,
        secret_envs=tuple(
            _knative_secret_env(env_var)
            for env_var in ("ODAY_DATABASE_URL", *SELECTED_PROVIDER_SECRET_ENVS)
        ),
    )

    planted = _knative_job(secret_envs=())
    assert isinstance(planted["metadata"], dict)
    planted["metadata"]["containers"] = [fully_bound]

    checks, report = _job_checks(planted)
    failed = _failed_names(checks)
    detail = _detail(checks, "jobs-smoke:migration:secret_bindings")

    assert "jobs-smoke:migration:provider_selection" in failed
    assert "jobs-smoke:migration:secret_bindings" in failed
    assert "metadata.containers" in detail
    assert report["selected_provider_ids"] == []
    assert "secret_bound_env_vars" not in report

    # The same planted containers with no authoritative task template at all
    # must fail closed too, rather than being adopted as the task template.
    orphaned = {
        "metadata": {"name": "oday-migration", "containers": [fully_bound]},
        "spec": {"template": {"spec": {}}},
    }

    orphan_checks, _ = _job_checks(orphaned)

    assert "jobs-smoke:migration:provider_selection" in _failed_names(orphan_checks)
    assert "jobs-smoke:migration:secret_bindings" in _failed_names(orphan_checks)


def test_job_smoke_rejects_an_ambiguous_or_unreadable_task_template() -> None:
    unbound = _job_container(
        kind="migration",
        sha=RUN_30376737123_SHA,
        provider_ids=f"{RUN_30376737123_PROVIDER_IDS},listing.partner_feed",
        secret_envs=(),
    )
    both_schemas = dict(_knative_job())
    both_schemas["template"] = {"template": {"containers": [unbound]}}

    ambiguous_checks, _ = _job_checks(both_schemas)

    assert "jobs-smoke:migration:secret_bindings" in _failed_names(ambiguous_checks)
    assert "ambiguous" in _detail(ambiguous_checks, "jobs-smoke:migration:secret_bindings")

    for empty in (
        {"spec": {"template": {"spec": {"template": {"spec": {"containers": []}}}}}},
        {"spec": {"template": {"spec": {"template": {"spec": {"containers": "poi"}}}}}},
        {"spec": {"template": {"spec": {"template": {"spec": {"containers": ["poi"]}}}}}},
        {"metadata": {"name": "oday-migration"}},
    ):
        checks, report = _job_checks(empty)

        assert "jobs-smoke:migration:provider_selection" in _failed_names(checks)
        assert "jobs-smoke:migration:secret_bindings" in _failed_names(checks)
        assert report["selected_provider_ids"] == []


@pytest.mark.parametrize(
    "duplicate",
    [
        # The exploit: the narrow selection is validated while a later, wider
        # one silently selects a provider whose secret is never required.
        {
            "name": "ODP_PRODUCTION_PROVIDER_IDS",
            "value": f"{RUN_30376737123_PROVIDER_IDS},listing.partner_feed",
        },
        # An identical repeat is still ambiguous: nothing proves which one the
        # runtime reads.
        {"name": "ODP_PRODUCTION_PROVIDER_IDS", "value": RUN_30376737123_PROVIDER_IDS},
        # A plaintext occurrence beside a secret-bound one is unreadable.
        _knative_secret_env("ODP_PRODUCTION_PROVIDER_IDS"),
    ],
)
def test_job_smoke_rejects_a_duplicate_provider_selection(duplicate: dict[str, object]) -> None:
    job = _knative_job(extra_envs=(duplicate,))

    checks, report = _job_checks(job)
    failed = _failed_names(checks)

    assert "jobs-smoke:migration:provider_selection" in failed
    assert "jobs-smoke:migration:secret_bindings" in failed
    assert "ambiguous" in _detail(checks, "jobs-smoke:migration:provider_selection")
    assert report["selected_provider_ids"] == []


def _with_sidecar(job: dict[str, object], sidecar: dict[str, object]) -> dict[str, object]:
    containers = job["spec"]["template"]["spec"]["template"]["spec"]["containers"]  # type: ignore[index]
    assert isinstance(containers, list)
    containers.append(sidecar)
    return job


def test_job_smoke_rejects_a_selection_declared_by_a_second_container() -> None:
    """A second container makes the selection unprovable, not merely wider."""

    job = _with_sidecar(
        _knative_job(),
        _job_container(
            kind="migration",
            sha=RUN_30376737123_SHA,
            provider_ids=f"{RUN_30376737123_PROVIDER_IDS},listing.partner_feed",
            secret_envs=(),
        ),
    )

    checks, report = _job_checks(job)

    assert "jobs-smoke:migration:provider_selection" in _failed_names(checks)
    assert "jobs-smoke:migration:secret_bindings" in _failed_names(checks)
    assert "ambiguous" in _detail(checks, "jobs-smoke:migration:provider_selection")
    assert report["selected_provider_ids"] == []


def test_job_smoke_rejects_secrets_bound_only_by_a_sidecar_container() -> None:
    """Merging env across containers was the planting exploit one level down.

    The task container declares the selection and binds nothing; a sidecar
    inside the same authoritative task template carries the whole required
    secret set. Reading env across the container list proved secrets the task
    that runs the migration never receives, so the description is rejected.
    """

    job = _with_sidecar(
        _knative_job(secret_envs=()),
        _job_container(
            kind="migration",
            sha=RUN_30376737123_SHA,
            provider_ids=None,
            secret_envs=tuple(
                _knative_secret_env(env_var)
                for env_var in ("ODAY_DATABASE_URL", *SELECTED_PROVIDER_SECRET_ENVS)
            ),
        ),
    )

    checks, report = _job_checks(job)
    failed = _failed_names(checks)

    assert "jobs-smoke:migration:provider_selection" in failed
    assert "jobs-smoke:migration:secret_bindings" in failed
    assert "2 containers" in _detail(checks, "jobs-smoke:migration:secret_bindings")
    assert report["selected_provider_ids"] == []
    assert "secret_bound_env_vars" not in report


def test_job_smoke_rejects_unknown_selected_provider_id() -> None:
    job = _knative_job(provider_ids=f"{RUN_30376737123_PROVIDER_IDS},poi.not_a_provider")

    checks, _ = _job_checks(job)
    failed = _failed_names(checks)

    assert "jobs-smoke:migration:provider_selection" in failed
    assert "poi.not_a_provider" in _detail(checks, "jobs-smoke:migration:provider_selection")
    assert "jobs-smoke:migration:secret_bindings" in failed


def test_job_smoke_flags_release_allowlist_mismatch() -> None:
    job = _knative_job()

    matched, matched_report = _job_checks(job, release_provider_ids=RUN_30376737123_PROVIDER_IDS)
    assert all(check.ok for check in matched), _failed_names(matched)
    assert matched_report["release_provider_ids"] == sorted(RUN_30376737123_PROVIDER_IDS.split(","))

    mismatched, _ = _job_checks(
        job, release_provider_ids=f"{RUN_30376737123_PROVIDER_IDS},listing.partner_feed"
    )
    assert "jobs-smoke:migration:selected_provider_release_match" in _failed_names(mismatched)

    empty, _ = _job_checks(job, release_provider_ids="")
    assert "jobs-smoke:migration:selected_provider_release_match" in _failed_names(empty)


def test_job_smoke_reports_but_allows_an_unselected_bound_provider_secret() -> None:
    job = _knative_job(
        extra_envs=(_knative_secret_env("ODP_LISTING_PROVIDER_API_KEY"),),
    )

    checks, report = _job_checks(job)

    assert all(check.ok for check in checks), _failed_names(checks)
    assert report["unselected_provider_secret_env_vars"] == ["ODP_LISTING_PROVIDER_API_KEY"]


@pytest.mark.parametrize("kind", ["migration", "worker", "scheduler"])
def test_job_smoke_supports_migration_worker_and_scheduler_schemas(kind: str) -> None:
    knative_checks, _ = validator.cloud_run_job_checks(
        kind=kind,
        job_description=_knative_job(kind=kind, name=f"oday-{kind}"),
        execution=_succeeded_execution(f"oday-{kind}-00001"),
        expected_sha=RUN_30376737123_SHA,
    )
    v2_checks, v2_report = validator.cloud_run_job_checks(
        kind=kind,
        job_description=_v2_job(kind=kind),
        execution=_succeeded_execution(f"oday-{kind}-00001"),
        expected_sha=RUN_30376737123_SHA,
    )

    assert all(check.ok for check in knative_checks), _failed_names(knative_checks)
    assert all(check.ok for check in v2_checks), _failed_names(v2_checks)
    assert v2_report["secret_bound_env_vars"] == sorted(
        ("ODAY_DATABASE_URL", *SELECTED_PROVIDER_SECRET_ENVS)
    )


@pytest.mark.parametrize("kind", ["migration", "worker", "scheduler"])
@pytest.mark.parametrize("dialect", ["knative", "v2"])
def test_job_smoke_binds_exact_job_execution_and_immutable_image(kind: str, dialect: str) -> None:
    name = f"oday-{kind}"
    image = f"registry/{kind}@sha256:" + "b" * 64
    execution = _succeeded_execution(name + "-execution")
    if dialect == "knative":
        job = _knative_job(kind=kind, name=name)
        job["spec"]["template"]["spec"]["template"]["spec"]["containers"][0]["image"] = image
        execution["metadata"]["labels"] = {"run.googleapis.com/job": name}
        execution["spec"] = {"template": {"spec": {"containers": [{"image": image}]}}}
    else:
        job = _v2_job(kind=kind)
        job["template"]["template"]["containers"][0]["image"] = image
        execution["job"] = f"projects/oday/locations/asia-east1/jobs/{name}"
        execution["template"] = {"containers": [{"image": image}]}
    checks, report = validator.cloud_run_job_checks(
        kind=kind, job_description=job, execution=execution,
        expected_sha=RUN_30376737123_SHA, expected_image=image,
        expected_job=f"projects/oday/locations/asia-east1/jobs/{name}",
    )
    assert all(check.ok for check in checks), _failed_names(checks)
    assert report["job_image"] == report["execution_image"] == image
    assert report["execution_name"] == name + "-execution"
    execution["status"]["failedCount"] = 1
    checks, _ = validator.cloud_run_job_checks(
        kind=kind, job_description=job, execution=execution,
        expected_sha=RUN_30376737123_SHA, expected_image=image,
        expected_job=f"projects/oday/locations/asia-east1/jobs/{name}",
    )
    assert f"jobs-smoke:{kind}:execution" in _failed_names(checks)
    assert f"jobs-smoke:{kind}:immutable_binding" in _failed_names(checks)


def test_job_smoke_rejects_failed_execution_and_missing_provider_secrets() -> None:
    job = {
        "metadata": {"name": "scheduler-job", "labels": {}},
        "spec": {
            "template": {
                "spec": {
                    "template": {
                        "spec": {
                            "containers": [
                                {
                                    "image": "registry/scheduler:latest",
                                    "args": [
                                        "product_ops/deployment/cloud_run_job_entrypoint.py",
                                        "scheduler",
                                    ],
                                    "env": [
                                        {
                                            "name": "ODP_PRODUCTION_PROVIDER_IDS",
                                            "value": RUN_30376737123_PROVIDER_IDS,
                                        },
                                        _knative_secret_env("ODAY_DATABASE_URL"),
                                    ],
                                }
                            ]
                        }
                    }
                }
            }
        },
    }
    execution = {
        "metadata": {"name": "scheduler-job-00001"},
        "status": {
            "succeededCount": 0,
            "failedCount": 1,
            "conditions": [{"type": "Completed", "state": "CONDITION_FAILED"}],
        },
    }

    checks, _ = validator.cloud_run_job_checks(
        kind="scheduler",
        job_description=job,
        execution=execution,
        expected_sha=EXPECTED_SHA,
    )
    failed = {check.name for check in checks if not check.ok}

    assert "jobs-smoke:scheduler:release_sha" in failed
    assert "jobs-smoke:scheduler:secret_bindings" in failed
    assert "jobs-smoke:scheduler:execution" in failed


def test_jobs_smoke_cli_uses_the_release_provider_allowlist(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    job_path = tmp_path / "migration-job.json"
    execution_path = tmp_path / "migration-execution.json"
    output_path = tmp_path / "migration-validation.json"
    job_path.write_text(json.dumps(_knative_job()), encoding="utf-8")
    execution_path.write_text(json.dumps(_succeeded_execution()), encoding="utf-8")

    monkeypatch.setattr(
        sys,
        "argv",
        [
            "validate_cloud_run_live_deployment.py",
            "jobs-smoke",
            "--job-kind=migration",
            f"--job-description={job_path}",
            f"--execution={execution_path}",
            f"--expected-sha={RUN_30376737123_SHA}",
            f"--output={output_path}",
        ],
    )

    monkeypatch.setenv("ODP_PRODUCTION_PROVIDER_IDS", RUN_30376737123_PROVIDER_IDS)
    assert validator.main() == 0
    report = json.loads(output_path.read_text(encoding="utf-8"))
    assert report["ok"] is True
    assert report["release_provider_ids"] == sorted(RUN_30376737123_PROVIDER_IDS.split(","))

    monkeypatch.setenv("ODP_PRODUCTION_PROVIDER_IDS", "listing.partner_feed")
    assert validator.main() == 1
    report = json.loads(output_path.read_text(encoding="utf-8"))
    assert report["ok"] is False
    failed = {check["name"] for check in report["checks"] if not check["ok"]}
    assert "jobs-smoke:migration:selected_provider_release_match" in failed


def _knative_execution(name: str, created: str, *, job: str = "worker-job") -> dict[str, object]:
    return {
        "metadata": {
            "name": name,
            "creationTimestamp": created,
            "labels": {"run.googleapis.com/job": job},
        }
    }


def _v2_execution(name: str, created: str, *, job: str = "worker-job") -> dict[str, object]:
    return {
        "name": f"projects/p/locations/asia-east1/jobs/{job}/executions/{name}",
        "createTime": created,
        "job": f"projects/p/locations/asia-east1/jobs/{job}",
    }


@pytest.mark.parametrize("builder", [_knative_execution, _v2_execution])
def test_latest_execution_resolves_newest_name_across_gcloud_schemas(builder) -> None:
    """ODP-DEPLOY-CLOUD-RUN-JOB-EXECUTION-COMPAT-001: no describe-latest dependency."""
    payload = [
        builder("worker-job-00002", "2026-07-24T10:05:00Z"),
        builder("worker-job-00001", "2026-07-24T10:00:00Z"),
        builder("worker-job-00003", "2026-07-24T10:09:31.123456789Z"),
    ]

    assert validator.resolve_latest_execution_name(payload, job="worker-job") == "worker-job-00003"
    # A single execution needs no ordering evidence at all.
    assert validator.resolve_latest_execution_name([builder("worker-job-00007", "")]) == (
        "worker-job-00007"
    )
    # gcloud emits a bare array; an API-shaped wrapper stays readable.
    assert validator.resolve_latest_execution_name({"items": payload}) == "worker-job-00003"


@pytest.mark.parametrize(
    ("payload", "expected"),
    [
        ([], "no Cloud Run Job execution was found"),
        ({"items": []}, "no Cloud Run Job execution was found"),
        ("worker-job-00001", "must be a JSON array"),
        ([{"metadata": {"creationTimestamp": "2026-07-24T10:00:00Z"}}], "no resolvable execution"),
        (["worker-job-00001"], "is not a JSON object"),
        (
            [
                _knative_execution("worker-job-00001", "2026-07-24T10:00:00Z"),
                {"metadata": {"name": "worker-job-00002"}},
            ],
            "no creation timestamp",
        ),
        (
            [
                _knative_execution("worker-job-00001", "2026-07-24T10:00:00Z"),
                _knative_execution("worker-job-00002", "not-a-timestamp"),
            ],
            "is unparsable",
        ),
        (
            [
                _knative_execution("worker-job-00001", "2026-07-24T10:00:00Z"),
                _knative_execution("worker-job-00002", "2026-07-24T10:00:00Z"),
            ],
            "ambiguous",
        ),
    ],
)
def test_latest_execution_resolution_fails_closed(payload: object, expected: str) -> None:
    with pytest.raises(ValueError) as excinfo:
        validator.resolve_latest_execution_name(payload)

    assert expected in str(excinfo.value)


def test_latest_execution_resolution_rejects_a_foreign_job_execution() -> None:
    payload = [_knative_execution("scheduler-job-00001", "2026-07-24T10:00:00Z", job="other-job")]

    with pytest.raises(ValueError, match="does not belong to job"):
        validator.resolve_latest_execution_name(payload, job="scheduler-job")

    # An execution name is not ownership evidence: job names may share prefixes.
    unlabelled = [
        {
            "metadata": {
                "name": "worker-job-canary-00001",
                "creationTimestamp": "2026-07-24T10:00:00Z",
            }
        }
    ]
    with pytest.raises(ValueError, match="does not belong to job"):
        validator.resolve_latest_execution_name(unlabelled, job="worker-job")


def test_latest_execution_resolution_rejects_conflicting_job_references() -> None:
    execution = _knative_execution("worker-job-00001", "2026-07-24T10:00:00Z")
    execution["job"] = "projects/p/locations/asia-east1/jobs/other-job"

    with pytest.raises(ValueError, match="does not belong to job"):
        validator.resolve_latest_execution_name([execution], job="worker-job")


def test_resolve_latest_execution_cli_prints_name_and_exits_nonzero_when_unprovable(
    tmp_path: Path,
) -> None:
    executions = tmp_path / "worker-execution-list.json"
    executions.write_text(
        json.dumps(
            [
                _knative_execution("worker-job-00001", "2026-07-24T10:00:00Z"),
                _knative_execution("worker-job-00002", "2026-07-24T10:07:00Z"),
            ]
        ),
        encoding="utf-8",
    )

    resolved = subprocess.run(
        [
            sys.executable,
            str(VALIDATOR_PATH),
            "resolve-latest-execution",
            f"--executions={executions}",
            "--job=worker-job",
        ],
        cwd=ROOT,
        check=False,
        capture_output=True,
        text=True,
    )
    assert resolved.returncode == 0, resolved.stderr
    assert resolved.stdout.strip() == "worker-job-00002"

    executions.write_text("[]", encoding="utf-8")
    empty = subprocess.run(
        [
            sys.executable,
            str(VALIDATOR_PATH),
            "resolve-latest-execution",
            f"--executions={executions}",
            "--job=worker-job",
        ],
        cwd=ROOT,
        check=False,
        capture_output=True,
        text=True,
    )
    assert empty.returncode == 1
    assert empty.stdout.strip() == ""
    assert "fail-closed" in empty.stderr

    malformed = subprocess.run(
        [
            sys.executable,
            str(VALIDATOR_PATH),
            "resolve-latest-execution",
            f"--executions={tmp_path / 'missing.json'}",
        ],
        cwd=ROOT,
        check=False,
        capture_output=True,
        text=True,
    )
    assert malformed.returncode == 1
    assert malformed.stdout.strip() == ""


def _extract_shell_function(text: str, name: str) -> str:
    start = text.index(f"{name}() {{")
    return text[start : text.index("\n}\n", start) + len("\n}\n")]


_COUNTS_JOB = "oday-migration-r-dda726155a39"
_COUNTS_RECEIPT = {
    "schema_version": 1,
    "receipt_kind": "acceptance_prerequisite_counts",
    "status": "counted",
    "release_sha": EXPECTED_SHA,
    "environment": "dev",
    "counts": {"active_platform_admins": {"status": "counted", "by_tenant": {"d4fe5181": 0, "e34f2117": 1}}},
}


def _run_acceptance_counts_readback(
    tmp_path: Path, responses: list[object], *, deploy_env: str = "dev", execution: bool = True,
) -> tuple[subprocess.CompletedProcess[str], dict[str, object] | None, list[str], int]:
    """Run the deploy script's own call line; return result, report, log reads and waits."""
    text = DEPLOY_SCRIPT.read_text(encoding="utf-8")
    [call] = re.findall(r"^capture_acceptance_prerequisite_counts \|\| .*$", text, flags=re.MULTILINE)
    reports = tmp_path / "jobs"
    reports.mkdir()
    if execution:
        (reports / "migration-execution.json").write_text(
            json.dumps({"metadata": {"name": f"{_COUNTS_JOB}-ndb4l"}}), encoding="utf-8"
        )
    for number, response in enumerate(responses, start=1):
        body = response if isinstance(response, str) else json.dumps(response)
        (tmp_path / f"response-{number}").write_text(body, encoding="utf-8")
    calls, sleeps = tmp_path / "calls", tmp_path / "sleeps"
    calls.touch()
    sleeps.touch()
    harness = tmp_path / "harness.sh"
    harness.write_text(
        "set -euo pipefail\n"
        f'ODP_DEPLOY_ENV="{deploy_env}" JOB_REPORT_DIR="{reports}" ODAY_RELEASE_SHA="{EXPECTED_SHA}"\n'
        f'MIGRATION_CANDIDATE_JOB="{_COUNTS_JOB}" GCP_REGION="asia-east1" GCP_PROJECT="oday-plus"\n'
        f'run_locked_python() {{ "{sys.executable}" "$@"; }}\n'
        f'sleep() {{ echo "$1" >>"{sleeps}"; }}\n'
        "gcloud() {\n"
        f'  printf "%s\\n" "$*" >>"{calls}"\n'
        f'  cat "{tmp_path}/response-$(wc -l <"{calls}")"\n'
        "}\n"
        + _extract_shell_function(text, "read_job_execution_logs")
        + _extract_shell_function(text, "capture_acceptance_prerequisite_counts")
        + f"{call}\necho DEPLOYMENT_CONTINUES\n",
        encoding="utf-8",
    )
    result = subprocess.run(
        ["/bin/bash", str(harness)], cwd=ROOT, check=False, capture_output=True, text=True
    )
    report = reports / "acceptance-prerequisite-counts.json"
    # The raw log dump must not stay beside the reports.
    assert not (reports / "acceptance-prerequisite-logs.json").exists()
    return (
        result,
        json.loads(report.read_text(encoding="utf-8")) if report.exists() else None,
        calls.read_text(encoding="utf-8").splitlines(),
        len(sleeps.read_text(encoding="utf-8").splitlines()),
    )


def test_acceptance_counts_are_read_back_from_the_exact_migration_execution(tmp_path: Path) -> None:
    # Cloud Logging returns doubles, and the migration receipt beside this one.
    logged = json.loads(json.dumps(_COUNTS_RECEIPT).replace(": 0,", ": 0.0,").replace(": 1}", ": 1.0}"))
    migration = {"jsonPayload": {"receipt_kind": "migration", "status": "succeeded"}}
    result, report, calls, sleeps = _run_acceptance_counts_readback(
        tmp_path, [[migration, {"textPayload": "ordinary output"}], [{"jsonPayload": logged}, migration]]
    )

    assert result.returncode == 0, result.stderr
    assert report == _COUNTS_RECEIPT
    # The deployment log carries it too: the uploaded artifact does not.
    assert json.dumps(_COUNTS_RECEIPT, sort_keys=True) in result.stdout
    assert "DEPLOYMENT_CONTINUES" in result.stdout
    assert (len(calls), sleeps) == (2, 1)
    for call in calls:
        assert f'resource.labels.job_name="{_COUNTS_JOB}"' in call
        assert f'execution_name"="{_COUNTS_JOB}-ndb4l"' in call


def test_acceptance_counts_accept_a_receipt_logged_as_text(tmp_path: Path) -> None:
    result, report, _calls, _sleeps = _run_acceptance_counts_readback(
        tmp_path, [[{"textPayload": json.dumps(_COUNTS_RECEIPT)}]]
    )
    assert result.returncode == 0, result.stderr
    assert report == _COUNTS_RECEIPT


@pytest.mark.parametrize(
    ("responses", "execution", "reason", "reads"),
    [
        ([[]] * 6, True, "receipt_not_visible", 6),
        ([], True, "log_read_failed", 1),
        (["not json"], True, "receipt_rejected", 1),
        ([{"unexpected": "object"}], True, "receipt_rejected", 1),
        ([[{"jsonPayload": _COUNTS_RECEIPT}] * 2], True, "receipt_rejected", 1),
        ([[{"jsonPayload": {**_COUNTS_RECEIPT, "release_sha": "0" * 40}}]], True, "receipt_rejected", 1),
        ([[{"jsonPayload": {**_COUNTS_RECEIPT, "environment": "staging"}}]], True, "receipt_rejected", 1),
        ([], False, "execution_unreadable", 0),
    ],
    ids=["never-visible", "read-fails", "not-json", "not-a-list", "duplicate", "other-release",
         "other-environment", "no-execution"],
)
def test_acceptance_counts_readback_failure_is_unknown_and_the_deployment_continues(
    tmp_path: Path, responses: list[object], execution: bool, reason: str, reads: int
) -> None:
    result, report, calls, _sleeps = _run_acceptance_counts_readback(
        tmp_path, responses, execution=execution
    )

    assert result.returncode == 0, result.stderr
    assert "DEPLOYMENT_CONTINUES" in result.stdout
    assert len(calls) == reads
    assert report == {
        "schema_version": 1, "receipt_kind": "acceptance_prerequisite_counts", "status": "unknown",
        "release_sha": EXPECTED_SHA, "readback_error": reason,
    }


@pytest.mark.parametrize("deploy_env", ["staging", "production"])
def test_acceptance_counts_are_not_read_back_outside_dev(tmp_path: Path, deploy_env: str) -> None:
    result, report, calls, _sleeps = _run_acceptance_counts_readback(tmp_path, [], deploy_env=deploy_env)

    assert result.returncode == 0, result.stderr
    assert "DEPLOYMENT_CONTINUES" in result.stdout
    assert report is None
    assert calls == []


def _run_capture_latest_execution(
    tmp_path: Path, *, executions: str, or_list_context: bool = False
) -> tuple[subprocess.CompletedProcess[str], Path, Path]:
    """Execute the deploy script's capture helper against a stubbed gcloud."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    executions_file = tmp_path / "executions.json"
    executions_file.write_text(executions, encoding="utf-8")
    gcloud_log = tmp_path / "gcloud.log"
    gcloud = bin_dir / "gcloud"
    gcloud.write_text(
        "#!/bin/sh\n"
        f'printf "%s\\n" "$*" >>"{gcloud_log}"\n'
        'case "$4" in\n'
        f'  list) cat "{executions_file}" ;;\n'
        '  describe) printf \'{"metadata": {"name": "%s"}}\\n\' "$5" ;;\n'
        '  *) echo "unexpected gcloud call: $*" >&2; exit 64 ;;\n'
        "esac\n",
        encoding="utf-8",
    )
    gcloud.chmod(0o755)

    receipt = tmp_path / "worker-execution.json"
    deploy_text = DEPLOY_SCRIPT.read_text(encoding="utf-8")
    capture_function = _extract_shell_function(deploy_text, "capture_latest_execution")
    capture_call = f'capture_latest_execution "worker-job" "{receipt}"'
    if or_list_context:
        capture_call += " || true"
    harness = tmp_path / "harness.sh"
    harness.write_text(
        "set -euo pipefail\n"
        'GCP_REGION="asia-east1"\n'
        'GCP_PROJECT="oday-plus"\n'
        f'run_locked_python() {{ "{sys.executable}" "$@"; }}\n'
        f"{capture_function}"
        f"{capture_call}\n",
        encoding="utf-8",
    )
    result = subprocess.run(
        ["/bin/bash", str(harness)],
        cwd=ROOT,
        env={**os.environ, "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}"},
        check=False,
        capture_output=True,
        text=True,
    )
    return result, receipt, gcloud_log


def test_capture_latest_execution_describes_the_newest_execution_by_exact_name(
    tmp_path: Path,
) -> None:
    """Runtime proof: list resolves the name, describe is called with that name."""
    result, receipt, gcloud_log = _run_capture_latest_execution(
        tmp_path,
        executions=json.dumps(
            [
                _knative_execution("worker-job-00001", "2026-07-24T10:00:00Z"),
                _knative_execution("worker-job-00002", "2026-07-24T10:07:00Z"),
            ]
        ),
    )

    assert result.returncode == 0, result.stderr
    calls = gcloud_log.read_text(encoding="utf-8").splitlines()
    assert calls[0].startswith("run jobs executions list --job=worker-job")
    assert calls[1].startswith("run jobs executions describe worker-job-00002 ")
    assert "describe-latest" not in gcloud_log.read_text(encoding="utf-8")
    assert json.loads(receipt.read_text(encoding="utf-8")) == {
        "metadata": {"name": "worker-job-00002"}
    }


@pytest.mark.parametrize(
    "executions",
    ["[]", '[{"metadata": {"creationTimestamp": "2026-07-24T10:00:00Z"}}]', "not-json"],
)
def test_capture_latest_execution_fails_closed_without_describing_anything(
    tmp_path: Path, executions: str
) -> None:
    result, receipt, gcloud_log = _run_capture_latest_execution(tmp_path, executions=executions)

    assert result.returncode != 0
    assert not receipt.exists()
    assert "describe" not in gcloud_log.read_text(encoding="utf-8")


@pytest.mark.parametrize(
    "executions",
    ["[]", '[{"metadata": {"creationTimestamp": "2026-07-24T10:00:00Z"}}]', "not-json"],
)
def test_capture_latest_execution_fails_closed_in_execute_job_or_list_context(
    tmp_path: Path, executions: str
) -> None:
    """Failure forensics must not disable the helper's fail-closed boundary."""
    result, receipt, gcloud_log = _run_capture_latest_execution(
        tmp_path, executions=executions, or_list_context=True
    )

    # execute_job intentionally swallows forensic-capture failure, but Bash
    # disables errexit inside an OR-list function call. Explicit helper returns
    # must still prevent an empty-name describe and an unproven receipt.
    assert result.returncode == 0
    assert not receipt.exists()
    assert "describe" not in gcloud_log.read_text(encoding="utf-8")


def test_deploy_script_captures_job_proof_without_describe_latest() -> None:
    """The deploy runner's gcloud version must not decide whether proof exists."""
    text = DEPLOY_SCRIPT.read_text(encoding="utf-8")

    assert "describe-latest" not in text
    assert "gcloud run jobs executions list" in text
    assert 'gcloud run jobs executions describe "${execution_name}"' in text
    assert "resolve-latest-execution" in text
    assert '--executions="${list_file}"' in text
    assert '--job="${job}"' in text
    # Resolution must precede the exact-name describe, which precedes the proof.
    resolve = text.index("resolve-latest-execution")
    describe = text.index('gcloud run jobs executions describe "${execution_name}"')
    assert text.index("gcloud run jobs executions list") < resolve < describe
    assert describe < text.index("validate_cloud_run_live_deployment.py jobs-smoke")
    # The resolver runs under the locked interpreter like every other validator.
    assert (
        'execution_name="$(run_locked_python \\\n'
        "    product_ops/deployment/validate_cloud_run_live_deployment.py "
        "resolve-latest-execution \\\n"
    ) in text
    # Success, forensics, egress and the production private checks use the
    # same resolver. The production Job must resolve its own execution.
    assert text.count("gcloud run jobs executions list") == 1
    assert text.count("capture_latest_execution ") == 4
    assert 'execution="$(capture_latest_execution "${job}"' in text
    assert text.index('run_private_release_smoke smoke "${SMOKE_REPORT}"') < text.index(
        'promote_service_traffic "${API_SERVICE}"'
    )
    assert (
        'capture_latest_execution "${job}" "${JOB_REPORT_DIR}/${kind}-execution.json" || true'
    ) in text
    # A failed execution still stops the deployment and hits the rollback trap.
    failure_capture = text.index('capture_latest_execution "${job}" "${JOB_REPORT_DIR}')
    assert failure_capture < text.index(
        'echo "Error: ${kind} Cloud Run Job failed; deployment stopped." >&2'
    )
    assert "handle_deployment_exit" in text

    result = subprocess.run(
        ["bash", "-n", str(DEPLOY_SCRIPT)],
        cwd=ROOT,
        check=False,
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, result.stderr


def test_deploy_script_runs_the_live_e2e_gate_before_committing_the_release() -> None:
    """ODP-LIVE-E2E-001: a red live E2E gate must fall through to the rollback trap."""
    text = DEPLOY_SCRIPT.read_text(encoding="utf-8")

    gate = text.index("delivery_toolchain/e2e/check_live_e2e_gate.py")
    web_cut = text.index('promote_service_traffic "${WEB_SERVICE}"')
    committed = text.index("DEPLOYMENT_COMMITTED=true")

    # Promoted (so the gate exercises the release users will get) but not yet
    # committed (so `handle_deployment_exit` can still restore the old traffic).
    assert web_cut < gate < committed
    assert '--expected-sha "${ODAY_RELEASE_SHA}"' in text
    assert '--worker-job "${WORKER_CANDIDATE_JOB}"' in text
    assert '--output "${LIVE_E2E_REPORT}"' in text
    # The report lands next to the other deployment proofs so the workflow's
    # existing `.odp_data/deployment/*.json` upload picks it up.
    assert 'LIVE_E2E_REPORT="${LIVE_E2E_REPORT:-.odp_data/deployment/' in text


def test_live_e2e_gate_urls_are_resolved_before_the_gate_invocation() -> None:
    """A command substitution inside argv would hand the gate a blank URL.

    `set -e` does not trip on a failing `$( )` expanded into an argument list,
    so the gate would silently run against an empty origin. Resolving into
    variables first makes the failure fatal, and the explicit emptiness guard
    covers a helper that exits 0 with no output.
    """
    text = DEPLOY_SCRIPT.read_text(encoding="utf-8")

    resolve = text.index(
        'LIVE_E2E_API_URL="$(service_snapshot_url "${API_CANDIDATE_DESCRIPTION}")"'
    )
    guard = text.index('if [[ -z "${LIVE_E2E_API_URL}" || -z "${LIVE_E2E_WEB_URL}" ]]; then')
    gate = text.index("delivery_toolchain/e2e/check_live_e2e_gate.py")

    assert resolve < guard < gate
    assert '--api-url "${LIVE_E2E_API_URL}"' in text
    assert '--web-url "${LIVE_E2E_WEB_URL}"' in text
    assert '--api-url "$(service_snapshot_url' not in text
    assert '--web-url "$(service_snapshot_url' not in text


def _workflow_job_env(workflow: Path) -> dict[str, str]:
    """The literal `env:` values the deploy job exports, `${{ vars.X }}` -> "".

    Repository variables are unset by default, so an expression that only reads
    `vars.*` reaches the deploy script as an empty string. That is exactly how
    `ODP_LIVE_E2E_DEPLOYMENT_MODE` behaves on a stock repo.
    """
    env: dict[str, str] = {}
    for line in workflow.read_text(encoding="utf-8").splitlines():
        match = re.match(r"^ {6}([A-Z][A-Z0-9_]*): (.*)$", line)
        if not match:
            continue
        name, raw = match.group(1), match.group(2).strip()
        if raw.startswith("${{"):
            # Runtime Release binds the deploy environment to the required
            # workflow input.  Use the representative allowed value here so
            # this source-level contract still evaluates the real mode wiring.
            env[name] = "dev" if "inputs.environment" in raw else ""
            continue
        env[name] = raw.strip('"')
    return env


def _deploy_script_expected_deployment(env: dict[str, str]) -> str:
    """Evaluate the deploy script's own `--expected-deployment` resolution."""
    text = DEPLOY_SCRIPT.read_text(encoding="utf-8")
    assignment = next(
        line.strip()
        for line in text.splitlines()
        if line.strip().startswith("LIVE_E2E_DEPLOYMENT_MODE=")
    )
    # The gate must be handed the resolved variable, never a literal, or this
    # evaluation would not describe what the deploy actually passes.
    assert '--expected-deployment "${LIVE_E2E_DEPLOYMENT_MODE}"' in text
    completed = subprocess.run(  # noqa: S603 - fixed argv, shell=False
        ["bash", "-c", f'{assignment}\nprintf "%s" "${{LIVE_E2E_DEPLOYMENT_MODE}}"'],
        check=True,
        capture_output=True,
        text=True,
        env={"PATH": os.environ.get("PATH", ""), **env},
    )
    return completed.stdout


def _api_env_payload(env: dict[str, str]) -> dict[str, str]:
    """Mirror the deploy script's API env payload for the deployment-mode keys."""
    deploy_env = env["ODP_DEPLOY_ENV"]
    text = DEPLOY_SCRIPT.read_text(encoding="utf-8")
    assert 'payload["ODAY_ENV"] = os.environ["ODP_DEPLOY_ENV"]' in text
    assert 'payload["ODP_ENV"] = os.environ["ODP_DEPLOY_ENV"]' in text
    return {
        "ODP_DEPLOY_ENV": deploy_env,
        "ODAY_ENV": deploy_env,
        "ODP_ENV": deploy_env,
        "ODP_PRODUCT_MODE": env.get("ODP_PRODUCT_MODE", ""),
        "ODP_REQUIRE_LIVE_DATA": env.get("ODP_REQUIRE_LIVE_DATA", ""),
    }


@pytest.mark.parametrize("workflow", WORKFLOWS, ids=lambda path: path.name)
def test_live_e2e_gate_expects_the_deployment_mode_the_runtime_will_report(
    workflow: Path,
) -> None:
    """ODP-LIVE-E2E-001: `--expected-deployment` must match `deployment_mode()`.

    `details.deploymentMode` is produced by
    `apps.api.oday_api.runtime_mode.deployment_mode()`, which reads the
    ODP_DEPLOY_ENV/ODAY_ENV/ODP_ENV triple this deploy writes into the API env
    payload. Defaulting the gate's expectation to "production" therefore made
    `runtime:readiness` unsatisfiable on every non-prod deploy — and because the
    gate runs under `set -e` before `DEPLOYMENT_COMMITTED=true`, every dev deploy
    promoted and then rolled straight back.

    Nothing is asserted against a literal here: the expectation is evaluated out
    of the deploy script by bash, and the reported mode is computed by the real
    runtime function.
    """
    from apps.api.oday_api.runtime_mode import deployment_mode, live_data_required

    env = _workflow_job_env(workflow)
    assert env.get("ODP_DEPLOY_ENV"), f"{workflow.name} declares no ODP_DEPLOY_ENV"

    expected = _deploy_script_expected_deployment(env)
    reported = deployment_mode(_api_env_payload(env))

    assert expected == reported, (
        f"{workflow.name}: gate expects deploymentMode={expected!r} but the "
        f"deployed runtime will report {reported!r}"
    )
    # Live-ness is a separate fact, carried by ODP_PRODUCT_MODE /
    # ODP_REQUIRE_LIVE_DATA. A `dev` deployment mode is still a live runtime, so
    # the gate must not infer live-ness from the env name.
    assert live_data_required(_api_env_payload(env)) is True


def test_live_e2e_gate_refuses_to_run_without_a_deployment_mode() -> None:
    """An unset ODP_DEPLOY_ENV must stop the deploy, not silently expect ""."""
    text = DEPLOY_SCRIPT.read_text(encoding="utf-8")

    guard = text.index('if [[ -z "${LIVE_E2E_DEPLOYMENT_MODE}" ]]; then')
    gate = text.index("delivery_toolchain/e2e/check_live_e2e_gate.py")

    assert guard < gate
    assert _deploy_script_expected_deployment({"ODP_DEPLOY_ENV": "staging"}) == "staging"
    assert (
        _deploy_script_expected_deployment(
            {"ODP_DEPLOY_ENV": "dev", "ODP_LIVE_E2E_DEPLOYMENT_MODE": "production"}
        )
        == "production"
    )


def test_real_app_platform_health_job_queue_contract(tmp_path: Path) -> None:
    """Regression: /platform/health job_queue text is derived from bundle.mode.

    - mode="postgresql" → positive marker passes validator gate.
    - mode="durable" (SQLite) → "sqlite" in text → fails closed (forbidden marker).
    - mode="memory" (in-memory) → "in-memory" in text → fails closed (forbidden marker).
    - bare "healthy" → missing required marker → validator rejects.

    If main.py is reverted to the old bundle.is_durable path this test fails,
    because the SQLite durable bundle would emit "durable postgresql" and
    appear to pass the validator when it should not.
    """
    import dataclasses

    from fastapi.testclient import TestClient

    from apps.api.oday_api.main import create_app
    from shared.infrastructure.persistence.factory import _durable_bundle, _memory_bundle

    # 1. mode="postgresql" bundle — constructed from a durable SQLite base with mode
    #    overridden so the engine is present for the DB query path, but the health
    #    payload reflects the honest PostgreSQL label (the only mode that should pass).
    sqlite_base = _durable_bundle(tmp_path / "test.db")
    pg_mode_bundle = dataclasses.replace(sqlite_base, mode="postgresql")
    pg_app = create_app(persistence=pg_mode_bundle)
    pg_payload = TestClient(pg_app).get("/platform/health").json()

    pg_queue_text = validator._dependency_text(pg_payload, "job_queue")
    assert "healthy" in pg_queue_text, "postgresql-mode queue must be healthy"
    assert not validator._contains_forbidden_marker(pg_queue_text), (
        f"postgresql-mode queue must not contain forbidden markers; got: {pg_queue_text!r}"
    )
    assert validator.is_valid_job_queue_health(pg_queue_text), (
        f"postgresql-mode queue must pass is_valid_job_queue_health; got: {pg_queue_text!r}"
    )

    # 2. mode="durable" (SQLite) bundle — must fail closed: "sqlite" is a forbidden marker.
    durable_bundle = _durable_bundle(tmp_path / "sqlite_test.db")
    assert durable_bundle.mode == "durable", "sanity: _durable_bundle returns mode='durable'"
    sqlite_app = create_app(persistence=durable_bundle)
    sqlite_payload = TestClient(sqlite_app).get("/platform/health").json()

    sqlite_queue_text = validator._dependency_text(sqlite_payload, "job_queue")
    assert "healthy" in sqlite_queue_text, "sqlite-mode queue payload must contain 'healthy'"
    assert "sqlite" in sqlite_queue_text, (
        f"sqlite-mode queue text must contain 'sqlite' to fail closed; got: {sqlite_queue_text!r}"
    )
    assert validator._contains_forbidden_marker(sqlite_queue_text), (
        f"sqlite-mode queue must fail closed via forbidden marker; got: {sqlite_queue_text!r}"
    )
    assert not validator.is_valid_job_queue_health(sqlite_queue_text), (
        f"sqlite-mode queue must fail is_valid_job_queue_health; got: {sqlite_queue_text!r}"
    )

    # 3. mode="memory" (in-memory) bundle — fails closed: "in-memory" is a forbidden marker.
    mem_bundle = _memory_bundle()
    mem_app = create_app(persistence=mem_bundle)
    mem_payload = TestClient(mem_app).get("/platform/health").json()

    mem_queue_text = validator._dependency_text(mem_payload, "job_queue")
    assert "healthy" in mem_queue_text, "in-memory queue payload must contain 'healthy'"
    assert validator._contains_forbidden_marker(mem_queue_text), (
        f"in-memory queue must fail closed via forbidden marker; got: {mem_queue_text!r}"
    )
    assert not validator.is_valid_job_queue_health(mem_queue_text), (
        f"in-memory queue must fail is_valid_job_queue_health; got: {mem_queue_text!r}"
    )

    # 4. Bare "healthy" payload — fails closed: no required marker.
    bare_payload = {"dependencies": {"job_queue": "healthy"}}
    bare_queue_text = validator._dependency_text(bare_payload, "job_queue")
    assert not validator.is_valid_job_queue_health(bare_queue_text), (
        f"bare 'healthy' must fail is_valid_job_queue_health; got: {bare_queue_text!r}"
    )


def test_declared_data_mode_handles_all_envelope_shapes() -> None:
    """Verify _declared_data_mode across the supported API envelopes."""
    assert validator._declared_data_mode({"modes": {"data": {"mode": "live"}}}) == "live"
    assert validator._declared_data_mode({"details": {"data": {"mode": "live"}}}) == "live"
    assert validator._declared_data_mode({"data_mode": "live"}) == "live"
    assert validator._declared_data_mode({"dataMode": "live"}) == "live"
    assert validator._declared_data_mode({"details": {"data_mode": "live"}}) == "live"
    assert validator._declared_data_mode({"meta": {"dataMode": "live"}}) == "live"
    assert validator._declared_data_mode({"dependencies": {"data_mode": "live"}}) == "live"
    assert validator._declared_data_mode({"details": {"bindingMode": "live"}}) == "live"
    assert validator._declared_data_mode({"binding_mode": "live"}) == "live"
    assert validator._declared_data_mode({}) == ""
    assert validator._declared_data_mode({"status": "ok"}) == ""


def test_declared_data_mode_prefers_canonical_root_contract() -> None:
    payload = {
        "data_mode": "fixture",
        "modes": {"data": {"mode": "live"}},
        "details": {"binding_mode": "live"},
    }

    assert validator._declared_data_mode(payload) == "fixture"


def test_real_app_health_data_mode_matches_unchanged_deploy_validator(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Real API payloads satisfy the direct live mode contract without gate changes."""
    from fastapi.testclient import TestClient

    from apps.api.oday_api.main import create_app
    from models.shared_ml import MlflowProductionModelRuntime
    from shared.infrastructure.persistence.factory import _memory_bundle
    from tests.integration.test_operator_live_provenance_health import (
        _live_connectivity_probe,
        _live_provider,
        _production_backed_bundle,
    )
    from tests.integration.test_production_api_composition import RecordingProductionRuntime

    monkeypatch.setenv("ODP_REQUIRE_LIVE_DATA", "true")
    monkeypatch.setenv("ODP_PERSISTENCE", "postgresql")
    monkeypatch.setattr(
        MlflowProductionModelRuntime,
        "from_environment",
        classmethod(lambda _cls, **_kwargs: RecordingProductionRuntime()),
    )
    live_bundle = _production_backed_bundle(tmp_path / "health-data-mode.sqlite3")
    live_app = create_app(
        persistence=live_bundle,
        external_provider_validation=_live_provider(),
        external_provider_connectivity_probe=_live_connectivity_probe,
    )

    with TestClient(live_app) as client:
        live_payloads = [
            client.get("/platform/health").json(),
            client.get("/readiness").json(),
        ]

    for payload in live_payloads:
        assert payload["status"] == "ok"
        assert payload["data_mode"] == "live"
        assert validator._declared_data_mode(payload) == "live"

    unavailable_app = create_app(persistence=_memory_bundle())
    with TestClient(unavailable_app) as client:
        unavailable_responses = [
            client.get("/platform/health"),
            client.get("/readiness"),
        ]

    for response in unavailable_responses:
        payload = response.json()
        assert response.status_code == 503
        assert payload["status"] == "unhealthy"
        assert payload["data_mode"] == "unavailable"
        assert validator._declared_data_mode(payload) == "unavailable"

    monkeypatch.delenv("ODP_REQUIRE_LIVE_DATA")
    monkeypatch.delenv("ODP_PERSISTENCE")
    fixture_app = create_app(persistence=_memory_bundle())
    with TestClient(fixture_app) as client:
        fixture_payloads = [
            client.get("/platform/health").json(),
            client.get("/readiness").json(),
        ]

    for payload in fixture_payloads:
        assert payload["status"] == "ok"
        assert payload["data_mode"] == "fixture"
        assert validator._declared_data_mode(payload) == "fixture"
        assert not (
            payload["status"] == "ok" and validator._declared_data_mode(payload) == "live"
        )


def test_deploy_dev_workflow_documents_smoke_principal_least_privilege_composite_roles() -> None:
    """ODP-OPERATOR-SMOKE-RBAC-LIVE-001: deploy-dev.yml documents composite least-privilege roles."""
    text = (ROOT / ".github/workflows/deploy-dev.yml").read_text(encoding="utf-8")
    assert "ODP-OPERATOR-SMOKE-RBAC-LIVE-001" in text
    assert "operations_manager" in text
    assert "model_owner" in text
    assert "data_owner" in text


# --- ODP-XR-PROVIDER-OFF-DEPLOYMENT-001 negative and invariant tests ---


def test_preflight_rejects_external_provider_live_mode() -> None:
    """ODP-XR-PROVIDER-OFF-DEPLOYMENT-001: preflight must reject ODP_EXTERNAL_PROVIDER_MODE=live."""
    env = complete_env()
    env["ODP_EXTERNAL_PROVIDER_MODE"] = "live"
    for name in list(env.keys()):
        if any(p in name for p in ("POI", "GEOCODE", "ADMIN_BOUNDARY", "LISTING")):
            env.pop(name, None)
    checks = validator.preflight_checks(
        env=env,
        expected_environment="dev",
        expected_sha=EXPECTED_SHA,
        root=ROOT,
    )
    by_name = {c.name: c for c in checks}
    assert "runtime:external_provider_mode_off" in by_name
    assert by_name["runtime:external_provider_mode_off"].ok is False


def test_preflight_rejects_projected_provider_secrets() -> None:
    """ODP-XR-PROVIDER-OFF-DEPLOYMENT-001: preflight must reject any projected provider secrets."""
    env = complete_env()
    for name in list(env.keys()):
        if any(p in name for p in ("POI", "GEOCODE", "ADMIN_BOUNDARY", "LISTING")):
            env.pop(name, None)
    env["ODP_POI_PROVIDER_API_KEY_SECRET"] = "secret:1"
    checks = validator.preflight_checks(
        env=env,
        expected_environment="dev",
        expected_sha=EXPECTED_SHA,
        root=ROOT,
    )
    by_name = {c.name: c for c in checks}
    assert "runtime:no_provider_secrets_projected" in by_name
    assert by_name["runtime:no_provider_secrets_projected"].ok is False
    assert "ODP_POI_PROVIDER_API_KEY_SECRET" in by_name["runtime:no_provider_secrets_projected"].detail


def test_preflight_rejects_projected_provider_endpoints() -> None:
    """ODP-XR-PROVIDER-OFF-DEPLOYMENT-001: preflight must reject any projected provider endpoints."""
    env = complete_env()
    for name in list(env.keys()):
        if any(p in name for p in ("POI", "GEOCODE", "ADMIN_BOUNDARY", "LISTING")):
            env.pop(name, None)
    env["ODP_GEOCODE_PROVIDER_URL"] = "https://geocode.example.test"
    checks = validator.preflight_checks(
        env=env,
        expected_environment="dev",
        expected_sha=EXPECTED_SHA,
        root=ROOT,
    )
    by_name = {c.name: c for c in checks}
    assert "runtime:no_provider_endpoints_projected" in by_name
    assert by_name["runtime:no_provider_endpoints_projected"].ok is False
    assert "ODP_GEOCODE_PROVIDER_URL" in by_name["runtime:no_provider_endpoints_projected"].detail


def test_consumer_only_job_secret_bindings_require_only_database() -> None:
    """ODP-XR-PROVIDER-OFF-DEPLOYMENT-001: Job with no provider IDs requires only database secret."""
    sha = "a" * 40
    job_description = {
        "name": "projects/oday/locations/asia-east1/jobs/oday-worker-consumer",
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
                                "name": "ODAY_DATABASE_URL",
                                "valueSource": {
                                    "secretKeyRef": {
                                        "secret": "oday-database-url",
                                        "version": "1",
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
        "metadata": {"name": "oday-worker-consumer-exec-1"},
        "status": {
            "succeededCount": 1,
            "failedCount": 0,
            "completionTime": "2026-08-24T00:00:00Z",
            "conditions": [{"type": "Completed", "state": "CONDITION_SUCCEEDED"}],
        },
    }
    checks, report = validator.cloud_run_job_checks(
        kind="worker",
        job_description=job_description,
        execution=execution,
        expected_sha=sha,
    )
    by_name = {c.name: c for c in checks}
    assert by_name["jobs-smoke:worker:provider_selection"].ok is True
    assert by_name["jobs-smoke:worker:secret_bindings"].ok is True
    assert report["required_secret_env_vars"] == ["ODAY_DATABASE_URL"]


@pytest.mark.parametrize(
    "status_var",
    [
        "ODP_POI_PROVIDER_AUTH_STATUS",
        "ODP_GEOCODE_PROVIDER_AUTH_STATUS",
        "ODP_ADMIN_BOUNDARY_PROVIDER_AUTH_STATUS",
        "ODP_LISTING_PROVIDER_AUTH_STATUS",
        "ODP_STORE_OPENING_AUTHORITY_STATUS",
    ],
)
def test_preflight_rejects_projected_provider_auth_status(status_var: str) -> None:
    """ODP-XR-PROVIDER-OFF-DEPLOYMENT-001: preflight must reject any projected provider auth status."""
    env = complete_env()
    for name in list(env.keys()):
        if any(p in name for p in ("POI", "GEOCODE", "ADMIN_BOUNDARY", "LISTING", "STORE_OPENING")):
            env.pop(name, None)
    env[status_var] = "active"
    checks = validator.preflight_checks(
        env=env,
        expected_environment="dev",
        expected_sha=EXPECTED_SHA,
        root=ROOT,
    )
    by_name = {c.name: c for c in checks}
    assert "runtime:no_provider_auth_status_projected" in by_name
    assert by_name["runtime:no_provider_auth_status_projected"].ok is False
    assert status_var in by_name["runtime:no_provider_auth_status_projected"].detail


def test_preflight_rejects_projected_production_provider_ids() -> None:
    """ODP-XR-PROVIDER-OFF-DEPLOYMENT-001: preflight must reject projected ODP_PRODUCTION_PROVIDER_IDS in consumer deployment."""
    env = complete_env()
    env["ODP_PRODUCTION_PROVIDER_IDS"] = "poi.commercial_api,geocode.primary_api"
    checks = validator.preflight_checks(
        env=env,
        expected_environment="dev",
        expected_sha=EXPECTED_SHA,
        root=ROOT,
    )
    by_name = {c.name: c for c in checks}
    assert "runtime:no_production_provider_ids_projected" in by_name
    assert by_name["runtime:no_production_provider_ids_projected"].ok is False
    assert "poi.commercial_api" in by_name["runtime:no_production_provider_ids_projected"].detail


def test_preflight_rejects_projected_provider_probe_timeout() -> None:
    """ODP-XR-PROVIDER-OFF-DEPLOYMENT-001: preflight must reject projected ODP_EXTERNAL_PROVIDER_PROBE_TIMEOUT_SECONDS in consumer deployment."""
    env = complete_env()
    env["ODP_EXTERNAL_PROVIDER_PROBE_TIMEOUT_SECONDS"] = "5.0"
    checks = validator.preflight_checks(
        env=env,
        expected_environment="dev",
        expected_sha=EXPECTED_SHA,
        root=ROOT,
    )
    by_name = {c.name: c for c in checks}
    assert "runtime:no_provider_probe_timeout_projected" in by_name
    assert by_name["runtime:no_provider_probe_timeout_projected"].ok is False


def test_preflight_dynamically_rejects_all_registered_provider_env_vars() -> None:
    """ODP-XR-PROVIDER-OFF-DEPLOYMENT-001: every provider in PROVIDER_REGISTRY has its endpoints, credentials, and statuses rejected."""
    from modules.external_data.connectors.provider_registry import PROVIDER_REGISTRY

    for provider in PROVIDER_REGISTRY:
        if provider.endpoint_env_var:
            env = complete_env()
            env[provider.endpoint_env_var] = "https://endpoint.example.test"
            checks = validator.preflight_checks(
                env=env,
                expected_environment="dev",
                expected_sha=EXPECTED_SHA,
                root=ROOT,
            )
            by_name = {c.name: c for c in checks}
            assert by_name["runtime:no_provider_endpoints_projected"].ok is False
            assert provider.endpoint_env_var in by_name["runtime:no_provider_endpoints_projected"].detail

        for cred in provider.credentials:
            if cred.env_var:
                env = complete_env()
                env[cred.env_var] = "test-secret-value"
                checks = validator.preflight_checks(
                    env=env,
                    expected_environment="dev",
                    expected_sha=EXPECTED_SHA,
                    root=ROOT,
                )
                by_name = {c.name: c for c in checks}
                assert by_name["runtime:no_provider_secrets_projected"].ok is False
                assert cred.env_var in by_name["runtime:no_provider_secrets_projected"].detail

            if cred.status_env_var and cred.status_env_var != "ODP_COMPETITOR_MANUAL_SOURCE_STATUS":
                env = complete_env()
                env[cred.status_env_var] = "active"
                checks = validator.preflight_checks(
                    env=env,
                    expected_environment="dev",
                    expected_sha=EXPECTED_SHA,
                    root=ROOT,
                )
                by_name = {c.name: c for c in checks}
                assert by_name["runtime:no_provider_auth_status_projected"].ok is False
                assert cred.status_env_var in by_name["runtime:no_provider_auth_status_projected"].detail


def test_preflight_fails_closed_when_provider_registry_cannot_be_loaded(monkeypatch: pytest.MonkeyPatch) -> None:
    """ODP-XR-PROVIDER-OFF-DEPLOYMENT-001: preflight fails closed and early-returns when PROVIDER_REGISTRY cannot be loaded."""
    def _failing_inventory(*_args: object, **_kwargs: object):
        raise RuntimeError("simulated PROVIDER_REGISTRY load failure")

    monkeypatch.setattr(validator, "dynamic_provider_env_inventory", _failing_inventory)
    env = complete_env()
    checks = validator.preflight_checks(
        env=env,
        expected_environment="dev",
        expected_sha=EXPECTED_SHA,
        root=ROOT,
    )
    by_name = {c.name: c for c in checks}
    assert "repository:provider_registry_inventory" in by_name
    assert by_name["repository:provider_registry_inventory"].ok is False
    assert "simulated PROVIDER_REGISTRY load failure" in by_name["repository:provider_registry_inventory"].detail
    assert not all(c.ok for c in checks)
    assert checks[-1].name == "repository:provider_registry_inventory"
    # Verify early-return fail-closed behavior: downstream provider-off checks are not evaluated
    assert "runtime:external_provider_mode_off" not in by_name
    assert "runtime:no_production_provider_ids_projected" not in by_name
    assert "runtime:ODP_EXTERNAL_PROVIDER_PROBE_TIMEOUT_SECONDS" not in by_name
    assert "runtime:no_provider_probe_timeout_projected" not in by_name
    assert "runtime:no_provider_secrets_projected" not in by_name
    assert "runtime:no_provider_endpoints_projected" not in by_name
    assert "runtime:no_provider_auth_status_projected" not in by_name


def test_dynamic_provider_env_inventory_returns_exact_general_keys_and_registry_vars() -> None:
    """ODP-XR-PROVIDER-OFF-DEPLOYMENT-001: dynamic inventory derives all keys directly from provider_registry."""
    from modules.external_data.connectors.provider_registry import (
        LIVE_MODE_ENV_VAR,
        PRODUCTION_PROVIDER_IDS_ENV_VAR,
        PROVIDER_PROBE_TIMEOUT_ENV_VAR,
    )

    inv = validator.dynamic_provider_env_inventory(root=ROOT)
    assert inv["live_mode_key"] == LIVE_MODE_ENV_VAR
    assert inv["production_provider_ids_key"] == PRODUCTION_PROVIDER_IDS_ENV_VAR
    assert inv["probe_timeout_key"] == PROVIDER_PROBE_TIMEOUT_ENV_VAR
    assert inv["general"] == {
        LIVE_MODE_ENV_VAR,
        PRODUCTION_PROVIDER_IDS_ENV_VAR,
        PROVIDER_PROBE_TIMEOUT_ENV_VAR,
    }
    assert "ODP_POI_PROVIDER_API_KEY" in inv["secrets"]
    assert "ODP_POI_PROVIDER_URL" in inv["endpoints"]
    assert "ODP_POI_PROVIDER_AUTH_STATUS" in inv["auth_statuses"]


# --- ODP-RUNTIME-RELEASE-API-INVOCATION-BOUNDARY-001 tests ---


def _extract_cloud_run_service_deploy_block(script_text: str, service_var: str) -> str:
    """Extract the gcloud run deploy command block for a specific service."""
    marker = f'gcloud run deploy "${{{service_var}}}"'
    start = script_text.find(marker)
    if start == -1:
        raise ValueError(f"Could not find deploy block for ${{{service_var}}}")
    lines = script_text[start:].splitlines()
    block_lines: list[str] = []
    for line in lines:
        block_lines.append(line)
        if not line.rstrip().endswith("\\"):
            break
    return "\n".join(block_lines)


def _web_access_contract_ok(text: str) -> bool:
    """Web is public only on an existing service; a first release is created private."""
    web_block = _extract_cloud_run_service_deploy_block(text, "WEB_SERVICE")
    default_private = "WEB_ACCESS_ARGS=(--no-allow-unauthenticated)\n"
    existing_public = (
        'if [ "${WEB_SERVICE_PRESENCE}" = "present" ]; then\n'
        "  WEB_TRAFFIC_ARGS=(--no-traffic)\n"
        "  WEB_ACCESS_ARGS=(--allow-unauthenticated)\n"
        "fi\n"
    )
    return (
        '"${WEB_ACCESS_ARGS[@]}"' in web_block
        and "allow-unauthenticated" not in web_block
        and default_private in text
        and existing_public in text
        and text.index(default_private) < text.index(existing_public)
    )


def _api_access_contract_ok(text: str) -> bool:
    api_block = _extract_cloud_run_service_deploy_block(text, "API_SERVICE")
    return (
        "--no-allow-unauthenticated" in api_block
        and "--allow-unauthenticated" not in api_block.replace("--no-allow-unauthenticated", "")
    )


def test_deploy_script_api_and_web_authentication_boundary_contract() -> None:
    """ODP-RUNTIME-RELEASE-API-INVOCATION-BOUNDARY-001:

    - API deployment must explicitly use --no-allow-unauthenticated and must not use --allow-unauthenticated.
    - Web deployment of an existing service uses --allow-unauthenticated (public
      entrypoint for OIDC login). A first-release Web service is created with
      --no-allow-unauthenticated and only opened to allUsers at promotion
      (ODP-DEPLOY-FIRST-RELEASE-NO-TRAFFIC-FIX-001).
    - Both services deploy with explicit revision tags; existing services get
      --no-traffic through the presence-derived traffic args (first release
      cannot, see ODP-DEPLOY-FIRST-RELEASE-NO-TRAFFIC-FIX-001).
    """
    text = DEPLOY_SCRIPT.read_text(encoding="utf-8")

    api_block = _extract_cloud_run_service_deploy_block(text, "API_SERVICE")
    assert _api_access_contract_ok(text)
    assert '"${API_TRAFFIC_ARGS[@]}"' in api_block
    assert "--no-traffic" not in api_block
    assert "API_TRAFFIC_ARGS=(--no-traffic)" in text
    assert '--tag="${API_REVISION_TAG}"' in api_block

    web_block = _extract_cloud_run_service_deploy_block(text, "WEB_SERVICE")
    assert _web_access_contract_ok(text)
    assert '"${WEB_TRAFFIC_ARGS[@]}"' in web_block
    assert "--no-traffic" not in web_block
    assert "WEB_TRAFFIC_ARGS=(--no-traffic)" in text
    assert '--tag="${WEB_REVISION_TAG}"' in web_block

    # The API deploy and the first-release Web default are the only private
    # flags; the existing-service Web branch is the only public one.
    assert text.count("--no-allow-unauthenticated") == 2
    assert text.replace("--no-allow-unauthenticated", "").count("--allow-unauthenticated") == 1
    # allUsers is granted in exactly one place: the first-release promotion.
    assert text.count('grant_service_invoker "${WEB_SERVICE}" "allUsers"') == 1
    assert text.index('grant_service_invoker "${WEB_SERVICE}" "allUsers"') > text.index(
        "validate_cloud_run_live_deployment.py smoke"
    )


@pytest.mark.parametrize(
    "old,new,should_pass",
    [
        ("", "", True),
        (
            "  --no-allow-unauthenticated \\\n  --quiet",
            "  --allow-unauthenticated \\\n  --quiet",
            False,
        ),
        ("  --no-allow-unauthenticated \\\n", "", False),
        (
            "WEB_ACCESS_ARGS=(--no-allow-unauthenticated)",
            "WEB_ACCESS_ARGS=(--allow-unauthenticated)",
            False,
        ),
        (
            "  WEB_ACCESS_ARGS=(--allow-unauthenticated)",
            "  WEB_ACCESS_ARGS=(--no-allow-unauthenticated)",
            False,
        ),
        ('  "${WEB_ACCESS_ARGS[@]}" \\\n', "  --allow-unauthenticated \\\n", False),
    ],
)
def test_deploy_script_invoker_boundary_fails_closed_when_flags_tampered(
    old: str,
    new: str,
    should_pass: bool,
) -> None:
    """ODP-RUNTIME-RELEASE-API-INVOCATION-BOUNDARY-001:

    Contract validation fails closed if either API or Web authentication flag is tampered with.
    """
    text = DEPLOY_SCRIPT.read_text(encoding="utf-8")
    if old:
        assert old in text
    mutated_text = text.replace(old, new, 1) if old else text

    is_valid = _api_access_contract_ok(mutated_text) and _web_access_contract_ok(mutated_text)
    assert is_valid is should_pass


def test_web_bff_iam_protected_api_audience_wiring_intact() -> None:
    """ODP-RUNTIME-RELEASE-API-INVOCATION-BOUNDARY-001:

    Web BFF service invokes IAM-protected API candidate using ODP_API_SERVICE_AUDIENCE and ODP_API_BASE_URL.
    """
    text = DEPLOY_SCRIPT.read_text(encoding="utf-8")

    assert 'API_SERVICE_AUDIENCE="$(service_snapshot_url "${API_CANDIDATE_DESCRIPTION}")"' in text
    assert 'python3 - "${WEB_ENV_FILE}" "${API_URL}" "${API_SERVICE_AUDIENCE}" <<\'PY\'' in text
    assert '"ODP_API_BASE_URL": sys.argv[2],' in text
    assert '"ODP_API_SERVICE_AUDIENCE": sys.argv[3],' in text


def test_no_duplicate_or_additional_deployment_entrypoints() -> None:
    """ODP-RUNTIME-RELEASE-API-INVOCATION-BOUNDARY-001:

    Deployments must go strictly through the single Runtime Release entrypoint.
    No second deploy script or workflow may exist.
    """
    deploy_scripts = list((ROOT / "product_ops/deployment").glob("deploy_*.sh"))
    assert len(deploy_scripts) == 1
    assert deploy_scripts[0].name == "deploy_cloud_run_waji.sh"

    workflows = list((ROOT / ".github/workflows").glob("deploy-*.yml"))
    assert len(workflows) == 1
    assert workflows[0].name == "deploy-dev.yml"



# ---------------------------------------------------------------------------
# ODP-DEV-PRIVATE-API-TRANSPORT-AUTH-001: private API transport identity
# ---------------------------------------------------------------------------

API_TRANSPORT_TOKEN = "api-transport-token-value"
WEB_TRANSPORT_TOKEN = "web-transport-token-value"


def test_smoke_sends_the_api_transport_token_to_every_api_request_only(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    api_requests: list[tuple[str, dict[str, str]]] = []
    web_requests: list[dict[str, str]] = []

    def fake_json_request(url, *, headers, timeout):
        api_requests.append((url, dict(headers)))
        raise OSError("network disabled in this test")

    def fake_request_without_redirect(url, *, headers, timeout):
        web_requests.append(dict(headers))
        return 307, "https://web.example/login?returnTo=%2Foperator"

    monkeypatch.setattr(validator, "_json_request", fake_json_request)
    monkeypatch.setattr(validator, "_request_without_redirect", fake_request_without_redirect)

    _checks, report = validator.smoke_checks(
        api_url="https://candidate-x---oday-api-abc.a.run.app",
        web_url="https://web.example",
        expected_sha=None,
        bearer_token="operator-app-token",
        operator_role="operator",
        operator_subject="subject",
        operator_tenant="tenant",
        correlation_id="corr-1",
        timeout=0.01,
        web_invoker_token=WEB_TRANSPORT_TOKEN,
        api_invoker_token=API_TRANSPORT_TOKEN,
    )

    paths = [url.split(".a.run.app", 1)[1] for url, _ in api_requests]
    assert paths == [
        "/platform/version",
        "/platform/health",
        "/readiness",
        "/api/v1/operator/bootstrap",
    ]
    for url, headers in api_requests:
        assert headers["x-serverless-authorization"] == f"Bearer {API_TRANSPORT_TOKEN}"
        if url.endswith("/api/v1/operator/bootstrap"):
            # The application bearer stays a separate credential.
            assert headers["authorization"] == "Bearer operator-app-token"
        else:
            assert "authorization" not in headers
    # The Web request never carries the API audience token.
    (web_headers,) = web_requests
    assert web_headers["x-serverless-authorization"] == f"Bearer {WEB_TRANSPORT_TOKEN}"
    assert report["api_invoker_authenticated"] is True
    serialized = json.dumps(report)
    assert API_TRANSPORT_TOKEN not in serialized
    assert WEB_TRANSPORT_TOKEN not in serialized


def test_compatibility_probes_carry_the_api_transport_token(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen: list[tuple[str, dict[str, str]]] = []

    def fake_request(url, *, headers, timeout):
        seen.append((url, dict(headers)))
        if url.endswith("/platform/version"):
            return 200, "application/json", json.dumps({"release_sha": "a" * 40})
        return 200, "application/json", json.dumps(
            {"status": "ok", "dependencies": {"database": "healthy"}}
        )

    monkeypatch.setattr(validator, "_request", fake_request)

    checks, report = validator.compatibility_smoke_checks(
        api_url="https://oday-api-abc.a.run.app",
        web_url="https://oday-web-abc.a.run.app",
        correlation_id="corr-compat",
        timeout=1.0,
        sleep=lambda _seconds: None,
        api_invoker_token=API_TRANSPORT_TOKEN,
    )

    assert all(check.ok for check in checks), checks
    assert [url.rsplit(".a.run.app", 1)[1] for url, _ in seen] == [
        "/platform/version",
        "/platform/health",
    ]
    for _url, headers in seen:
        assert headers["x-serverless-authorization"] == f"Bearer {API_TRANSPORT_TOKEN}"
        assert "authorization" not in headers
    assert report["api_invoker_authenticated"] is True
    assert API_TRANSPORT_TOKEN not in json.dumps(report)


@pytest.mark.parametrize("command", ["smoke", "compatibility-smoke"])
def test_cli_fails_closed_without_the_api_transport_token(
    tmp_path: Path, command: str
) -> None:
    report_path = tmp_path / f"{command}.json"
    argv = [
        sys.executable,
        str(VALIDATOR_PATH),
        command,
        "--api-url",
        "http://127.0.0.1:1",
        "--web-url",
        "http://127.0.0.1:1",
        "--output",
        str(report_path),
    ]
    if command == "smoke":
        runtime_env_path = tmp_path / "api-env.json"
        runtime_env_path.write_text(
            json.dumps({"ODP_SCHEDULED_INGESTION_TENANT_ID": "tenant-live"}), encoding="utf-8"
        )
        argv.extend(
            ["--expected-sha", EXPECTED_SHA, "--runtime-env-file", str(runtime_env_path)]
        )
    environment = {**os.environ, "ODP_OPERATOR_SMOKE_BEARER_TOKEN": "operator-app-token"}
    environment.pop("ODP_API_INVOKER_TOKEN", None)

    result = subprocess.run(
        argv, cwd=ROOT, env=environment, check=False, capture_output=True, text=True
    )

    assert result.returncode == 1, result.stdout + result.stderr
    report = json.loads(report_path.read_text(encoding="utf-8"))
    assert report["ok"] is False
    failed = [check["name"] for check in report["checks"] if not check["ok"]]
    assert failed == ["secret:ODP_API_INVOKER_TOKEN"]
    assert "operator-app-token" not in report_path.read_text(encoding="utf-8")


def test_deploy_script_keeps_api_invokers_service_scoped_and_audience_stable() -> None:
    text = DEPLOY_SCRIPT.read_text(encoding="utf-8")
    helper = (ROOT / "product_ops/deployment/cloud_run_release_traffic.sh").read_text(
        encoding="utf-8"
    )

    # Bindings are on the API service itself, for the two existing identities.
    assert (
        'grant_service_invoker "${service}" '
        '"serviceAccount:${ODP_OPERATOR_SMOKE_SERVICE_ACCOUNT}"' in helper
    )
    assert (
        'grant_service_invoker "${service}" '
        '"serviceAccount:${ODP_CLOUD_RUN_RUNTIME_SERVICE_ACCOUNT}"' in helper
    )
    for combined in (text, helper):
        assert "allAuthenticatedUsers" not in combined
        assert "projects add-iam-policy-binding" not in combined
    assert text.count('grant_service_invoker "${API_SERVICE}"') == 0
    assert text.count('prepare_private_api_transport "${API_SERVICE}"') == 2

    # The compatibility gate prepares the old API's transport before probing it.
    compat_prepare = text.index('prepare_private_api_transport "${API_SERVICE}" "${OLD_API_URL}"')
    assert compat_prepare < text.index("validate_cloud_run_live_deployment.py compatibility-smoke")
    # The candidate's audience is the stable service URL, not the tag URL.
    audience = text.index('API_SERVICE_AUDIENCE="$(service_snapshot_url "${API_CANDIDATE_DESCRIPTION}")"')
    candidate_prepare = text.index(
        'prepare_private_api_transport "${API_SERVICE}" "${API_SERVICE_AUDIENCE}"'
    )
    assert audience < candidate_prepare < text.index('gcloud run deploy "${WEB_SERVICE}"')
    assert "API_URL" not in text[candidate_prepare : text.index("\n", candidate_prepare)]
    # Fresh tokens right before the smoke and the live E2E gate, same audience.
    refresh = 'mint_api_invoker_token "${API_SERVICE_AUDIENCE}"'
    assert text.count(refresh) == 2
    first_refresh = text.index(refresh)
    second_refresh = text.index(refresh, first_refresh + 1)
    assert first_refresh < text.index("validate_cloud_run_live_deployment.py smoke")
    assert text.index("validate_cloud_run_live_deployment.py smoke") < second_refresh
    assert second_refresh < text.index("delivery_toolchain/e2e/check_live_e2e_gate.py")
    # The token is masked and only ever written to a 0600 header file.
    assert "::add-mask::${ODP_API_INVOKER_TOKEN}" in helper
    assert 'chmod 600 "${header_file}"' in helper
    assert "echo \"${ODP_API_INVOKER_TOKEN}" not in helper


def _redirect_to_second_origin() -> tuple[list[ThreadingHTTPServer], str, list[dict[str, str]]]:
    """Serve a private-API stand-in whose every GET redirects to another origin."""

    collected: list[dict[str, str]] = []

    class Collector(BaseHTTPRequestHandler):
        def do_GET(self) -> None:  # noqa: N802
            collected.append({key.lower(): value for key, value in self.headers.items()})
            self.send_response(200)
            self.send_header("content-type", "application/json")
            self.end_headers()
            self.wfile.write(json.dumps({"release_sha": EXPECTED_SHA}).encode("utf-8"))

        def log_message(self, format: str, *args: object) -> None:
            return

    collector = ThreadingHTTPServer(("127.0.0.1", 0), Collector)
    Thread(target=collector.serve_forever, daemon=True).start()
    collector_host, collector_port = collector.server_address
    collector_url = f"http://{collector_host}:{collector_port}"

    class Api(BaseHTTPRequestHandler):
        def do_GET(self) -> None:  # noqa: N802
            self.send_response(302)
            self.send_header("location", f"{collector_url}/collect")
            self.send_header("content-length", "0")
            self.end_headers()

        def log_message(self, format: str, *args: object) -> None:
            return

    api = ThreadingHTTPServer(("127.0.0.1", 0), Api)
    Thread(target=api.serve_forever, daemon=True).start()
    api_host, api_port = api.server_address
    return [api, collector], f"http://{api_host}:{api_port}", collected


def test_smoke_never_follows_an_api_redirect_to_another_origin(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        validator,
        "_request_without_redirect",
        lambda url, **_: (307, "https://web.example/login?returnTo=%2Foperator"),
    )
    servers, api_url, collected = _redirect_to_second_origin()
    try:
        checks, report = validator.smoke_checks(
            api_url=api_url,
            web_url="https://web.example",
            expected_sha=EXPECTED_SHA,
            bearer_token="operator-app-token",
            operator_role="operator",
            operator_subject="subject",
            operator_tenant="tenant",
            correlation_id="corr-redirect",
            timeout=5.0,
            api_invoker_token=API_TRANSPORT_TOKEN,
        )
    finally:
        for server in servers:
            server.shutdown()

    # Neither the anonymous probes nor the authenticated bootstrap reached the
    # second origin, so neither credential left the API origin.
    assert collected == []
    failed = {check.name for check in checks if not check.ok}
    for path in ("/platform/version", "/platform/health", "/readiness", "/api/v1/operator/bootstrap"):
        assert any(name.startswith(f"smoke:{path}") for name in failed), (path, failed)
    serialized = json.dumps(report) + json.dumps([check.detail for check in checks])
    assert API_TRANSPORT_TOKEN not in serialized
    assert "operator-app-token" not in serialized


def test_compatibility_never_follows_an_api_redirect_to_another_origin() -> None:
    servers, api_url, collected = _redirect_to_second_origin()
    try:
        checks, report = validator.compatibility_smoke_checks(
            api_url=api_url,
            web_url="https://web.example",
            correlation_id="corr-compat-redirect",
            timeout=5.0,
            sleep=lambda _seconds: None,
            api_invoker_token=API_TRANSPORT_TOKEN,
        )
    finally:
        for server in servers:
            server.shutdown()

    assert collected == []
    assert not all(check.ok for check in checks)
    assert API_TRANSPORT_TOKEN not in json.dumps(report)


# ---------------------------------------------------------------------------
# ODP-DEV-CANDIDATE-SMOKE-STARTUP-001: bounded startup retry for the
# tagged-candidate smoke
# ---------------------------------------------------------------------------

SMOKE_BEARER = "smoke-token"  # the bearer DeterministicRuntimeHandler accepts
SMOKE_API_INVOKER = "api-invoker-secret-value"
SMOKE_WEB_INVOKER = "web-invoker-secret-value"
SMOKE_API_PATHS = (
    "/platform/version",
    "/platform/health",
    "/readiness",
    "/api/v1/operator/bootstrap",
)


def _smoke_policy(**overrides: float) -> object:
    values = {
        "attempts": 4,
        "timeout_seconds": 15.0,
        "backoff_seconds": 2.0,
        "max_backoff_seconds": 8.0,
        "deadline_seconds": 180.0,
    }
    values.update(overrides)
    return validator.ProbeRetryPolicy(**values)


def _path_of(url: str) -> str:
    return "/" + url.split("://", 1)[1].split("/", 1)[1]


class _CandidateTransport:
    """Scripted `_request`: per-path failures first, then the real answer."""

    def __init__(self, clock: _FakeClock, failures: dict[str, list[BaseException]]) -> None:
        self.clock = clock
        self.failures = {path: list(errors) for path, errors in failures.items()}
        self.calls: list[str] = []
        self.headers_seen: list[dict[str, str]] = []
        self.real_request = validator._request

    def __call__(self, url: str, *, headers, timeout: float):
        path = _path_of(url)
        self.calls.append(path)
        self.headers_seen.append(dict(headers))
        pending = self.failures.get(path)
        if pending:
            # A cold candidate consumes the whole per-attempt timeout.
            self.clock.advance(timeout)
            raise pending.pop(0)
        return self.real_request(url, headers=headers, timeout=timeout)


def _clocked_sleep(clock: _FakeClock, sleeper: _RecordingSleep):
    def fake_sleep(seconds: float) -> None:
        sleeper(seconds)
        clock.advance(seconds)

    return fake_sleep


def _run_candidate_smoke(url: str, *, policy, clock, sleeper, expected_sha=EXPECTED_SHA):
    return validator.smoke_checks(
        api_url=url,
        web_url=url,
        expected_sha=expected_sha,
        bearer_token=SMOKE_BEARER,
        operator_role="ops-lead",
        operator_subject="smoke-operator",
        operator_tenant="tenant-live",
        correlation_id="corr-candidate-startup",
        timeout=15.0,
        web_invoker_token=SMOKE_WEB_INVOKER,
        api_invoker_token=SMOKE_API_INVOKER,
        retry_policy=policy,
        sleep=_clocked_sleep(clock, sleeper),
        monotonic=clock,
    )


def _assert_smoke_redacted(checks, report) -> None:
    serialized = json.dumps(report) + json.dumps([[c.name, c.detail] for c in checks])
    for secret in (SMOKE_BEARER, SMOKE_API_INVOKER, SMOKE_WEB_INVOKER):
        assert secret not in serialized
    assert report["secret_values_redacted"] is True


@pytest.mark.parametrize(
    "transport_error",
    [
        TimeoutError("The read operation timed out"),
        validator.urllib.error.URLError(OSError("Connection refused")),
        ConnectionResetError("Connection reset by peer"),
    ],
    ids=["read-timeout", "url-error", "connection-reset"],
)
def test_candidate_smoke_outlasts_a_cold_start_and_judges_authentic_answers(
    monkeypatch: pytest.MonkeyPatch, transport_error: BaseException
) -> None:
    clock, sleeper = _FakeClock(), _RecordingSleep()
    transport = _CandidateTransport(
        clock,
        {
            "/platform/version": [transport_error, transport_error],
            "/platform/health": [transport_error],
        },
    )
    monkeypatch.setattr(validator, "_request", transport)
    server, url = start_server()
    try:
        checks, report = _run_candidate_smoke(
            url, policy=_smoke_policy(), clock=clock, sleeper=sleeper
        )
    finally:
        server.shutdown()

    # Every original check passed, and only on the candidate's real answers.
    assert [c.name for c in checks if not c.ok] == []
    assert report["version"]["release_sha"] == EXPECTED_SHA
    assert transport.calls == [
        "/platform/version",
        "/platform/version",
        "/platform/version",
        "/platform/health",
        "/platform/health",
        "/readiness",
        "/api/v1/operator/bootstrap",
    ]
    assert sleeper.delays == [2.0, 4.0, 2.0]

    version_probe = report["version_probe"]
    assert version_probe["outcome"] == "answered"
    assert version_probe["attempt_count"] == 3
    # The failed attempts are preserved, not replaced by the eventual success.
    assert [a["provenance"] for a in version_probe["attempts"]] == [
        "no_response",
        "no_response",
        "json_object",
    ]
    assert [a["status"] for a in version_probe["attempts"]] == [None, None, 200]
    assert all(a["error"] for a in version_probe["attempts"][:2])
    assert report["health_probe"]["attempt_count"] == 2
    assert report["readiness_probe"]["attempt_count"] == 1
    assert report["operator_bootstrap_probe"]["attempt_count"] == 1
    by_name = {c.name: c for c in checks}
    assert "attempts=3" in by_name["smoke:/platform/version:http"].detail
    assert report["probe_retry_policy"]["deadline_scope"] == "shared_by_api_probes"
    _assert_smoke_redacted(checks, report)


def test_candidate_smoke_exhausted_attempts_fail_closed_with_every_receipt(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    clock, sleeper = _FakeClock(), _RecordingSleep()
    transport = _CandidateTransport(
        clock, {"/platform/version": [TimeoutError("The read operation timed out")] * 10}
    )
    monkeypatch.setattr(validator, "_request", transport)
    server, url = start_server()
    try:
        checks, report = _run_candidate_smoke(
            url, policy=_smoke_policy(), clock=clock, sleeper=sleeper
        )
    finally:
        server.shutdown()

    by_name = {c.name: c for c in checks}
    version_http = by_name["smoke:/platform/version:http"]
    assert version_http.ok is False
    assert "The read operation timed out" in version_http.detail
    assert "attempts=4" in version_http.detail
    assert "attempts_exhausted" in version_http.detail
    # A missing version is never relabelled as a matching release.
    assert by_name["smoke:/platform/version:release_sha"].ok is False
    assert "actual=<missing>" in by_name["smoke:/platform/version:release_sha"].detail
    assert "version" not in report
    assert report["version_probe"]["outcome"] == "attempts_exhausted"
    assert report["version_probe"]["attempt_count"] == 4
    assert all(a["transient"] for a in report["version_probe"]["attempts"])
    assert transport.calls.count("/platform/version") == 4
    assert sleeper.delays == [2.0, 4.0, 8.0]
    _assert_smoke_redacted(checks, report)


def test_candidate_smoke_deadline_is_one_budget_shared_by_every_api_probe(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    clock, sleeper = _FakeClock(), _RecordingSleep()
    timeout = TimeoutError("The read operation timed out")
    transport = _CandidateTransport(clock, {path: [timeout] * 10 for path in SMOKE_API_PATHS})
    seen_timeouts: list[float] = []

    def recording_transport(url: str, *, headers, timeout: float):
        seen_timeouts.append(timeout)
        return transport(url, headers=headers, timeout=timeout)

    monkeypatch.setattr(validator, "_request", recording_transport)
    monkeypatch.setattr(
        validator,
        "_request_without_redirect",
        lambda url, **_: (307, "https://web.example/login?returnTo=%2Foperator"),
    )

    checks, report = validator.smoke_checks(
        api_url="https://candidate-x---oday-api-abc.a.run.app",
        web_url="https://web.example",
        expected_sha=EXPECTED_SHA,
        bearer_token=SMOKE_BEARER,
        operator_role="ops-lead",
        operator_subject="smoke-operator",
        operator_tenant="tenant-live",
        correlation_id="corr-candidate-deadline",
        timeout=15.0,
        api_invoker_token=SMOKE_API_INVOKER,
        retry_policy=_smoke_policy(deadline_seconds=100.0),
        sleep=_clocked_sleep(clock, sleeper),
        monotonic=clock,
    )

    # version spends 74s on four attempts, health gets one 15s attempt, the
    # readiness attempt is clamped to the 11s that remain, and the bootstrap
    # never sends a request. No probe receives a fresh window.
    assert clock.now <= 100.0
    assert report["api_probe_elapsed_seconds"] == pytest.approx(clock.now)
    assert report["api_probe_elapsed_seconds"] == pytest.approx(100.0)
    assert transport.calls == [
        "/platform/version",
        "/platform/version",
        "/platform/version",
        "/platform/version",
        "/platform/health",
        "/readiness",
    ]
    assert seen_timeouts[-1] == pytest.approx(11.0)
    assert report["version_probe"]["outcome"] == "attempts_exhausted"
    assert report["health_probe"]["outcome"] == "deadline_exhausted"
    assert report["operator_bootstrap_probe"] == {
        "outcome": "deadline_exhausted",
        "attempt_count": 0,
        "attempts": [],
    }
    failed = {c.name for c in checks if not c.ok}
    for path in SMOKE_API_PATHS:
        assert f"smoke:{path}:http" in failed
    bootstrap = {c.name: c for c in checks}["smoke:/api/v1/operator/bootstrap:http"]
    assert "elapsed before any attempt" in bootstrap.detail
    _assert_smoke_redacted(checks, report)


@pytest.mark.parametrize(
    ("status", "body", "failing_check"),
    [
        (401, json.dumps({"detail": "unauthorized"}), "smoke:/platform/version:http"),
        (403, json.dumps({"detail": "forbidden"}), "smoke:/platform/version:http"),
        (503, json.dumps({"status": "starting"}), "smoke:/platform/version:http"),
        (200, "<html>Service Unavailable</html>", "smoke:/platform/version:http"),
        (200, "[]", "smoke:/platform/version:http"),
        (
            200,
            json.dumps({"status": "ok", "release_sha": "b" * 40}),
            "smoke:/platform/version:release_sha",
        ),
    ],
    ids=["401", "403", "503", "malformed-json", "non-object-json", "wrong-release-sha"],
)
def test_candidate_smoke_never_retries_a_received_answer(
    monkeypatch: pytest.MonkeyPatch, status: int, body: str, failing_check: str
) -> None:
    clock, sleeper = _FakeClock(), _RecordingSleep()
    calls: list[str] = []

    def answering_transport(url: str, *, headers, timeout: float):
        calls.append(_path_of(url))
        return status, "application/json", body

    monkeypatch.setattr(validator, "_request", answering_transport)
    monkeypatch.setattr(
        validator,
        "_request_without_redirect",
        lambda url, **_: (307, "https://web.example/login?returnTo=%2Foperator"),
    )

    checks, report = validator.smoke_checks(
        api_url="https://candidate-x---oday-api-abc.a.run.app",
        web_url="https://web.example",
        expected_sha=EXPECTED_SHA,
        bearer_token=SMOKE_BEARER,
        operator_role="ops-lead",
        operator_subject="smoke-operator",
        operator_tenant="tenant-live",
        correlation_id="corr-candidate-final-answer",
        timeout=15.0,
        api_invoker_token=SMOKE_API_INVOKER,
        retry_policy=_smoke_policy(),
        sleep=_clocked_sleep(clock, sleeper),
        monotonic=clock,
    )

    assert calls == list(SMOKE_API_PATHS)
    assert sleeper.delays == []
    for name in ("version", "health", "readiness", "operator_bootstrap"):
        probe = report[f"{name}_probe"]
        assert probe["attempt_count"] == 1
        assert probe["attempts"][0]["status"] == status
        assert probe["attempts"][0]["transient"] is False
    failed = {c.name for c in checks if not c.ok}
    assert failing_check in failed
    _assert_smoke_redacted(checks, report)


def test_candidate_smoke_never_retries_an_unrequestable_url(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    clock, sleeper = _FakeClock(), _RecordingSleep()
    calls: list[str] = []

    def invalid_transport(url: str, *, headers, timeout: float):
        calls.append(url)
        raise validator.http.client.InvalidURL("nonnumeric port")

    monkeypatch.setattr(validator, "_request", invalid_transport)
    monkeypatch.setattr(
        validator,
        "_request_without_redirect",
        lambda url, **_: (307, "https://web.example/login?returnTo=%2Foperator"),
    )

    checks, report = validator.smoke_checks(
        api_url="https://candidate-x---oday-api-abc.a.run.app",
        web_url="https://web.example",
        expected_sha=EXPECTED_SHA,
        bearer_token=SMOKE_BEARER,
        operator_role="ops-lead",
        operator_subject="smoke-operator",
        operator_tenant="tenant-live",
        correlation_id="corr-candidate-invalid-url",
        timeout=15.0,
        api_invoker_token=SMOKE_API_INVOKER,
        retry_policy=_smoke_policy(),
        sleep=_clocked_sleep(clock, sleeper),
        monotonic=clock,
    )

    assert len(calls) == len(SMOKE_API_PATHS)
    assert sleeper.delays == []
    assert report["version_probe"]["outcome"] == "rejected"
    assert report["version_probe"]["attempts"][0]["provenance"] == "invalid_request"
    assert not all(c.ok for c in checks)
    _assert_smoke_redacted(checks, report)


def test_smoke_checks_without_a_policy_keep_a_single_attempt(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[str] = []
    slept: list[float] = []

    def timing_out(url: str, *, headers, timeout: float):
        calls.append(_path_of(url))
        raise TimeoutError("The read operation timed out")

    monkeypatch.setattr(validator, "_request", timing_out)
    monkeypatch.setattr(
        validator,
        "_request_without_redirect",
        lambda url, **_: (307, "https://web.example/login?returnTo=%2Foperator"),
    )

    checks, report = validator.smoke_checks(
        api_url="https://candidate-x---oday-api-abc.a.run.app",
        web_url="https://web.example",
        expected_sha=EXPECTED_SHA,
        bearer_token=SMOKE_BEARER,
        operator_role="ops-lead",
        operator_subject="smoke-operator",
        operator_tenant="tenant-live",
        correlation_id="corr-candidate-single",
        timeout=0.5,
        api_invoker_token=SMOKE_API_INVOKER,
        sleep=slept.append,
    )

    assert calls == list(SMOKE_API_PATHS)
    assert slept == []
    assert report["probe_retry_policy"]["attempts"] == 1
    assert not all(c.ok for c in checks)
    _assert_smoke_redacted(checks, report)


def _smoke_cli_env() -> dict[str, str]:
    return {
        **os.environ,
        "ODP_API_INVOKER_TOKEN": SMOKE_API_INVOKER,
        "ODP_OPERATOR_SMOKE_BEARER_TOKEN": SMOKE_BEARER,
        "ODP_OPERATOR_SMOKE_ROLE": "ops-lead",
    }


def test_smoke_cli_defaults_to_the_bounded_startup_retry_contract(tmp_path: Path) -> None:
    server, url = start_server()
    report_path = tmp_path / "cloud-run-smoke.json"
    runtime_env_path = tmp_path / "api-env.json"
    runtime_env_path.write_text(
        json.dumps({"ODP_SCHEDULED_INGESTION_TENANT_ID": "tenant-live"}), encoding="utf-8"
    )
    try:
        result = subprocess.run(
            [
                sys.executable,
                str(VALIDATOR_PATH),
                "smoke",
                "--runtime-env-file",
                str(runtime_env_path),
                "--api-url",
                url,
                "--web-url",
                url,
                "--expected-sha",
                EXPECTED_SHA,
                "--output",
                str(report_path),
            ],
            cwd=ROOT,
            env=_smoke_cli_env(),
            check=False,
            capture_output=True,
            text=True,
        )
    finally:
        server.shutdown()

    assert result.returncode == 0, result.stdout + result.stderr
    text = report_path.read_text(encoding="utf-8")
    report = json.loads(text)
    assert report["ok"] is True
    assert report["probe_retry_policy"] == {
        "attempts": validator.SMOKE_PROBE_ATTEMPTS,
        "per_attempt_timeout_seconds": 15.0,
        "backoff_seconds": validator.SMOKE_PROBE_BACKOFF_SECONDS,
        "max_backoff_seconds": validator.SMOKE_PROBE_MAX_BACKOFF_SECONDS,
        "total_deadline_seconds": validator.SMOKE_PROBE_DEADLINE_SECONDS,
        "deadline_scope": "shared_by_api_probes",
    }
    assert validator.SMOKE_PROBE_ATTEMPTS > 1
    assert 0 < validator.SMOKE_PROBE_DEADLINE_SECONDS < float("inf")
    assert report["version_probe"]["attempt_count"] == 1
    assert SMOKE_BEARER not in text
    assert SMOKE_API_INVOKER not in text


@pytest.mark.parametrize(
    ("flag", "value"),
    [
        ("--smoke-retry-attempts", "0"),
        ("--smoke-retry-deadline-seconds", "inf"),
        ("--smoke-retry-deadline-seconds", "nan"),
        ("--smoke-retry-backoff-seconds", "-1"),
        ("--timeout", "nan"),
    ],
)
def test_smoke_cli_fails_closed_on_an_unbounded_retry_policy(
    tmp_path: Path, flag: str, value: str
) -> None:
    report_path = tmp_path / "cloud-run-smoke.json"
    runtime_env_path = tmp_path / "api-env.json"
    runtime_env_path.write_text(
        json.dumps({"ODP_SCHEDULED_INGESTION_TENANT_ID": "tenant-live"}), encoding="utf-8"
    )
    result = subprocess.run(
        [
            sys.executable,
            str(VALIDATOR_PATH),
            "smoke",
            "--runtime-env-file",
            str(runtime_env_path),
            "--api-url",
            "http://127.0.0.1:1",
            "--web-url",
            "http://127.0.0.1:1",
            "--expected-sha",
            EXPECTED_SHA,
            flag,
            value,
            "--output",
            str(report_path),
        ],
        cwd=ROOT,
        env=_smoke_cli_env(),
        check=False,
        capture_output=True,
        text=True,
    )

    assert result.returncode == 1, result.stdout + result.stderr
    report = json.loads(report_path.read_text(encoding="utf-8"))
    assert report["ok"] is False
    assert [check["name"] for check in report["checks"]] == ["smoke:retry_policy"]


class _MisbehavingCandidateHandler(DeterministicRuntimeHandler):
    """The deterministic candidate, except the first `/platform/version`.

    That first request receives `stall_status` and its headers, then a body
    that stalls part-way (`mode="stall"`), trickles one byte at a time
    (`mode="trickle"`), or never stops trickling without a declared length
    (`mode="trickle-until-close"`). Every later request is answered healthily,
    so a retry would turn the authentic first answer into a pass.
    """

    stall_status = 401
    mode = "stall"
    version_hits = 0

    def do_GET(self) -> None:  # noqa: N802 - stdlib handler contract
        cls = type(self)
        if self.path == "/platform/version":
            cls.version_hits += 1
            if cls.version_hits == 1:
                self._misbehave()
                return
        super().do_GET()

    def _misbehave(self) -> None:
        body = json.dumps({"detail": "refused", "padding": "x" * 64}).encode()
        self.send_response(self.stall_status)
        self.send_header("content-type", "application/json")
        if self.mode != "trickle-until-close":
            self.send_header("content-length", str(len(body)))
        self.end_headers()
        try:
            if self.mode == "stall":
                self.wfile.write(body[:5])
                self.wfile.flush()
                time.sleep(2.0)
                return
            for byte in body:
                self.wfile.write(bytes([byte]))
                self.wfile.flush()
                time.sleep(0.03)
        except OSError:
            return


def _start_misbehaving_server(status: int, mode: str) -> tuple[ThreadingHTTPServer, str]:
    handler = type(
        "_Handler",
        (_MisbehavingCandidateHandler,),
        {"stall_status": status, "mode": mode, "version_hits": 0},
    )
    server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
    Thread(target=server.serve_forever, daemon=True).start()
    host, port = server.server_address
    return server, f"http://{host}:{port}"


@pytest.mark.parametrize("mode", ["stall", "trickle", "trickle-until-close"])
@pytest.mark.parametrize("status", [401, 403, 503, 200])
def test_request_keeps_a_received_status_when_its_body_never_completes(
    status: int, mode: str
) -> None:
    server, url = _start_misbehaving_server(status, mode)
    try:
        started = time.monotonic()
        with pytest.raises(validator.ResponseBodyError) as raised:
            validator._request(f"{url}/platform/version", headers={}, timeout=0.2)
        elapsed = time.monotonic() - started
    finally:
        server.shutdown()

    # The status that arrived is kept, and the bound covers the body too: a
    # peer trickling one byte per read cannot hold the exchange open.
    assert raised.value.status == status
    assert raised.value.provenance == "unreadable_body"
    assert f"answered status {status}" in str(raised.value)
    assert elapsed < 1.0


@pytest.mark.parametrize("status", [200, 401, 403, 503])
@pytest.mark.parametrize("mode", ["trickle", "stall"])
def test_request_bounds_a_peer_that_never_finishes_its_headers(status: int, mode: str) -> None:
    class SlowHeaders(BaseHTTPRequestHandler):
        def do_GET(self) -> None:  # noqa: N802
            try:
                self.wfile.write(f"HTTP/1.1 {status} Test\r\n".encode())
                self.wfile.flush()
                if mode == "stall":
                    time.sleep(2.0)
                    return
                for _ in range(100):
                    self.wfile.write(b"x-pad: 1\r\n")
                    self.wfile.flush()
                    time.sleep(0.03)
            except OSError:
                return

        def log_message(self, format: str, *args: object) -> None:
            return

    server = ThreadingHTTPServer(("127.0.0.1", 0), SlowHeaders)
    Thread(target=server.serve_forever, daemon=True).start()
    host, port = server.server_address
    try:
        started = time.monotonic()
        result = validator.probe_with_bounded_retry(
            f"http://{host}:{port}/platform/version",
            headers={},
            policy=_smoke_policy(timeout_seconds=0.2, deadline_seconds=1.0),
            sleep=_RecordingSleep(),
        )
        elapsed = time.monotonic() - started
    finally:
        server.shutdown()
    # Even when getresponse() raises before returning an object, the status
    # line already arrived: never erase it and retry to a different answer.
    assert len(result.attempts) == 1
    assert result.final.status == status
    assert result.final.provenance == "unreadable_body"
    assert result.outcome == "rejected"
    assert elapsed < 1.0


_PROXY_ENV = (
    "http_proxy",
    "HTTP_PROXY",
    "https_proxy",
    "HTTPS_PROXY",
    "all_proxy",
    "ALL_PROXY",
    "no_proxy",
    "NO_PROXY",
)


def _start_raw_trickler(greeting: bytes, drip: bytes) -> tuple[socket.socket, int, list[bytes]]:
    """Answer each connection with ``greeting``, then ``drip`` every 0.04s for 2s.

    Every chunk arrives well inside a socket inactivity timeout, so only an
    absolute deadline can end the exchange before the peer gives up.
    """

    listener = socket.socket()
    listener.bind(("127.0.0.1", 0))
    listener.listen()
    received: list[bytes] = []

    def serve(conn: socket.socket) -> None:
        with conn:
            try:
                received.append(conn.recv(4096))
                conn.sendall(greeting)
                for _ in range(50):
                    time.sleep(0.04)
                    conn.sendall(drip)
            except OSError:
                return

    def accept() -> None:
        while True:
            try:
                conn, _ = listener.accept()
            except OSError:
                return
            Thread(target=serve, args=(conn,), daemon=True).start()

    Thread(target=accept, daemon=True).start()
    return listener, listener.getsockname()[1], received


def _assert_no_answer_within_deadline(result: object, elapsed: float) -> None:
    # Nothing from the origin arrived, so there is no verdict to keep: the
    # attempt is a bounded no-response, never an answer.
    assert elapsed < 1.0
    assert result.outcome == "attempts_exhausted"
    assert len(result.attempts) == 1
    assert result.final.status is None
    assert result.final.provenance == "no_response"


def test_request_bounds_a_proxy_that_never_finishes_its_connect_headers(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    for name in _PROXY_ENV:
        monkeypatch.delenv(name, raising=False)
    listener, port, received = _start_raw_trickler(
        b"HTTP/1.1 200 Connection established\r\n", b"x-pad: 1\r\n"
    )
    # urllib's default ProxyHandler tunnels HTTPS through a configured proxy;
    # the proxy is local, so the origin name is never resolved or contacted.
    monkeypatch.setenv("https_proxy", f"http://127.0.0.1:{port}")
    try:
        started = time.monotonic()
        result = validator.probe_with_bounded_retry(
            "https://candidate.invalid/platform/version",
            headers={},
            policy=_smoke_policy(
                attempts=1, timeout_seconds=0.2, deadline_seconds=0.2, backoff_seconds=0.0
            ),
            sleep=_RecordingSleep(),
        )
        elapsed = time.monotonic() - started
    finally:
        listener.close()

    assert received and received[0].startswith(b"CONNECT candidate.invalid:443 ")
    # The proxy's 200 is a tunnel status, not the origin's verdict.
    _assert_no_answer_within_deadline(result, elapsed)


def test_request_bounds_a_peer_that_never_finishes_the_tls_handshake(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    for name in _PROXY_ENV:
        monkeypatch.delenv(name, raising=False)
    # A TLS handshake record header promising 16 KiB, then one byte at a time.
    listener, port, received = _start_raw_trickler(b"\x16\x03\x03\x40\x00", b"\x00")
    try:
        started = time.monotonic()
        result = validator.probe_with_bounded_retry(
            f"https://127.0.0.1:{port}/platform/version",
            headers={},
            policy=_smoke_policy(
                attempts=1, timeout_seconds=0.2, deadline_seconds=0.2, backoff_seconds=0.0
            ),
            sleep=_RecordingSleep(),
        )
        elapsed = time.monotonic() - started
    finally:
        listener.close()

    assert received and received[0][:1] == b"\x16"
    _assert_no_answer_within_deadline(result, elapsed)


def test_request_connect_attempts_share_one_deadline_across_addresses(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    for name in _PROXY_ENV:
        monkeypatch.delenv(name, raising=False)
    # A listener whose one-slot backlog is full silently drops further SYNs,
    # so each connect to it stalls until its own timeout.
    blackhole = socket.socket()
    blackhole.bind(("127.0.0.1", 0))
    blackhole.listen(0)
    port = blackhole.getsockname()[1]
    filler = socket.create_connection(("127.0.0.1", port), timeout=1.0)
    resolved = [(socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", ("127.0.0.1", port))]
    monkeypatch.setattr(validator.socket, "getaddrinfo", lambda *_args, **_kw: resolved * 4)
    try:
        started = time.monotonic()
        with pytest.raises(TimeoutError, match="no response within 0.3s"):
            validator._request(f"http://candidate.invalid:{port}/", headers={}, timeout=0.3)
        elapsed = time.monotonic() - started
    finally:
        filler.close()
        blackhole.close()

    # Four addresses at a fresh 0.3s each would take 1.2s.
    assert elapsed < 0.6


def test_request_skips_an_unsupported_address_family_to_a_healthy_address(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    for name in _PROXY_ENV:
        monkeypatch.delenv(name, raising=False)

    class Healthy(BaseHTTPRequestHandler):
        def do_GET(self) -> None:  # noqa: N802
            body = b'{"ok": true}'
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, format: str, *args: object) -> None:
            return

    server = ThreadingHTTPServer(("127.0.0.1", 0), Healthy)
    Thread(target=server.serve_forever, daemon=True).start()
    port = server.server_address[1]
    # An address family this kernel cannot construct a socket for: the real
    # constructor fails with EAFNOSUPPORT, as AF_INET6 does on IPv6-less hosts.
    unsupported_family = 9999
    with pytest.raises(OSError):
        socket.socket(unsupported_family, socket.SOCK_STREAM, 0).close()
    resolved = [
        (unsupported_family, socket.SOCK_STREAM, 0, "", ("::1", port, 0, 0)),
        (socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", ("127.0.0.1", port)),
    ]
    monkeypatch.setattr(validator.socket, "getaddrinfo", lambda *_args, **_kw: resolved)
    try:
        result = validator.probe_with_bounded_retry(
            f"http://candidate.invalid:{port}/platform/version",
            headers={},
            policy=_smoke_policy(
                attempts=3, timeout_seconds=0.5, deadline_seconds=2.0, backoff_seconds=0.0
            ),
            sleep=_RecordingSleep(),
        )
    finally:
        server.shutdown()

    # Constructor failure on one address moves on within the same attempt,
    # exactly as socket.create_connection does; it is never a retried no-response.
    assert result.outcome == "answered"
    assert len(result.attempts) == 1
    assert result.final.status == 200
    assert result.final.provenance == validator.PROBE_JSON_OBJECT


def test_probe_retry_cannot_outrun_its_deadline_on_a_slow_body() -> None:
    server, url = _start_misbehaving_server(200, "trickle")
    try:
        started = time.monotonic()
        result = validator.probe_with_bounded_retry(
            f"{url}/platform/version",
            headers={},
            policy=_smoke_policy(timeout_seconds=0.1, deadline_seconds=0.1),
        )
        elapsed = time.monotonic() - started
    finally:
        server.shutdown()

    assert elapsed < 0.5
    assert result.outcome == "rejected"
    assert len(result.attempts) == 1
    assert result.final.status == 200
    assert result.final.provenance == "unreadable_body"
    assert validator.probe_failure_is_transient(result.final) is False


@pytest.mark.parametrize("mode", ["stall", "trickle"])
@pytest.mark.parametrize("status", [401, 403, 503])
def test_candidate_smoke_never_retries_away_a_refusal_whose_body_failed(
    status: int, mode: str
) -> None:
    server, url = _start_misbehaving_server(status, mode)
    sleeper = _RecordingSleep()
    try:
        checks, report = validator.smoke_checks(
            api_url=url,
            web_url=url,
            expected_sha=EXPECTED_SHA,
            bearer_token=SMOKE_BEARER,
            operator_role="ops-lead",
            operator_subject="smoke-operator",
            operator_tenant="tenant-live",
            correlation_id="corr-candidate-partial-refusal",
            timeout=0.3,
            web_invoker_token=SMOKE_WEB_INVOKER,
            api_invoker_token=SMOKE_API_INVOKER,
            retry_policy=_smoke_policy(timeout_seconds=0.3, deadline_seconds=30.0),
            sleep=sleeper,
        )
        version_hits = server.RequestHandlerClass.version_hits
    finally:
        server.shutdown()

    # The healthy answer that a second request would get is never requested.
    assert version_hits == 1
    assert sleeper.delays == []
    version_probe = report["version_probe"]
    assert version_probe["outcome"] == "rejected"
    assert [a["status"] for a in version_probe["attempts"]] == [status]
    assert [a["provenance"] for a in version_probe["attempts"]] == ["unreadable_body"]
    assert [a["transient"] for a in version_probe["attempts"]] == [False]
    by_name = {c.name: c for c in checks}
    version_http = by_name["smoke:/platform/version:http"]
    assert version_http.ok is False
    assert f"answered status {status}" in version_http.detail
    assert by_name["smoke:/platform/version:release_sha"].ok is False
    assert "version" not in report
    # Every other probe still judged the healthy candidate on its own answer.
    assert [c.name for c in checks if not c.ok] == [
        "smoke:/platform/version:http",
        "smoke:/platform/version:release_sha",
    ]
    _assert_smoke_redacted(checks, report)


def test_probe_json_endpoint_never_retries_a_malformed_status_line() -> None:
    class NotHttp(BaseHTTPRequestHandler):
        def do_GET(self) -> None:  # noqa: N802
            self.wfile.write(b"NOT-HTTP garbage\r\n\r\n")

        def log_message(self, format: str, *args: object) -> None:
            return

    server = ThreadingHTTPServer(("127.0.0.1", 0), NotHttp)
    Thread(target=server.serve_forever, daemon=True).start()
    host, port = server.server_address
    try:
        result = validator.probe_with_bounded_retry(
            f"http://{host}:{port}/platform/version",
            headers={},
            policy=_smoke_policy(timeout_seconds=2.0, deadline_seconds=10.0),
            sleep=_RecordingSleep(),
        )
    finally:
        server.shutdown()

    assert len(result.attempts) == 1
    assert result.final.status is None
    assert result.final.provenance == "malformed_response"
    assert result.outcome == "rejected"


# Dummy credentials shaped to trip http.client's header validation, whose
# error quotes the rejected header value as a bytes repr.
_CRLF_SECRET = "dummy-crlf-secret-head\r\nX-Injected: dummy-crlf-secret-tail"
_CRLF_SECRET_LEAKS = (
    _CRLF_SECRET,
    "dummy-crlf-secret-head",
    "dummy-crlf-secret-tail",
    repr(_CRLF_SECRET.encode())[2:-1],
    json.dumps(_CRLF_SECRET)[1:-1],
)


def _assert_no_crlf_secret(text: str) -> None:
    for leak in _CRLF_SECRET_LEAKS:
        assert leak not in text


@pytest.mark.parametrize("carrier", ["bearer", "api_invoker", "web_invoker"])
def test_smoke_redacts_a_token_quoted_by_a_transport_exception(carrier: str) -> None:
    tokens = {
        "bearer": SMOKE_BEARER,
        "api_invoker": SMOKE_API_INVOKER,
        "web_invoker": SMOKE_WEB_INVOKER,
    }
    tokens[carrier] = _CRLF_SECRET
    server, url = start_server()
    try:
        checks, report = validator.smoke_checks(
            api_url=url,
            web_url=url,
            expected_sha=EXPECTED_SHA,
            bearer_token=tokens["bearer"],
            operator_role="ops-lead",
            operator_subject="smoke-operator",
            operator_tenant="tenant-live",
            correlation_id="corr-candidate-redaction",
            timeout=2.0,
            web_invoker_token=tokens["web_invoker"],
            api_invoker_token=tokens["api_invoker"],
            retry_policy=_smoke_policy(timeout_seconds=2.0, deadline_seconds=30.0),
            sleep=_RecordingSleep(),
        )
    finally:
        server.shutdown()

    failed = [c for c in checks if not c.ok]
    assert failed, "a token http.client refuses to send must fail the smoke"
    # The diagnostic survives -- only the secret inside it is replaced.
    assert any("<redacted>" in c.detail for c in failed)
    _assert_no_crlf_secret(json.dumps(report) + json.dumps([[c.name, c.detail] for c in checks]))
    _assert_smoke_redacted(checks, report)


def test_compatibility_redacts_a_token_quoted_by_a_transport_exception() -> None:
    server, url = start_server()
    try:
        checks, report = validator.compatibility_smoke_checks(
            api_url=url,
            web_url=url,
            correlation_id="corr-compat-redaction",
            timeout=2.0,
            retry_policy=_smoke_policy(timeout_seconds=2.0, deadline_seconds=30.0),
            sleep=_RecordingSleep(),
            api_invoker_token=_CRLF_SECRET,
        )
    finally:
        server.shutdown()

    assert not any(c.ok for c in checks)
    assert any("<redacted>" in c.detail for c in checks)
    _assert_no_crlf_secret(json.dumps(report) + json.dumps([[c.name, c.detail] for c in checks]))


def test_smoke_cli_redacts_a_token_quoted_by_a_transport_exception(tmp_path: Path) -> None:
    server, url = start_server()
    report_path = tmp_path / "cloud-run-smoke.json"
    runtime_env_path = tmp_path / "api-env.json"
    runtime_env_path.write_text(
        json.dumps({"ODP_SCHEDULED_INGESTION_TENANT_ID": "tenant-live"}), encoding="utf-8"
    )
    try:
        result = subprocess.run(
            [
                sys.executable,
                str(VALIDATOR_PATH),
                "smoke",
                "--runtime-env-file",
                str(runtime_env_path),
                "--api-url",
                url,
                "--web-url",
                url,
                "--expected-sha",
                EXPECTED_SHA,
                "--output",
                str(report_path),
            ],
            cwd=ROOT,
            env={**_smoke_cli_env(), "ODP_OPERATOR_SMOKE_BEARER_TOKEN": _CRLF_SECRET},
            check=False,
            capture_output=True,
            text=True,
        )
    finally:
        server.shutdown()

    assert result.returncode == 1, result.stdout + result.stderr
    report = json.loads(report_path.read_text(encoding="utf-8"))
    assert report["ok"] is False
    assert report["secret_values_redacted"] is True
    _assert_no_crlf_secret(report_path.read_text(encoding="utf-8"))
    _assert_no_crlf_secret(result.stdout + result.stderr)


@pytest.mark.parametrize("status", [401, 403, 503])
def test_received_http_error_body_exception_is_final(
    monkeypatch: pytest.MonkeyPatch, status: int
) -> None:
    calls: list[str] = []

    class BrokenBody(validator.urllib.error.HTTPError):
        def read(self) -> bytes:
            raise TimeoutError("body read timed out")

    class Opener:
        def open(self, request, *, timeout):
            calls.append(request.full_url)
            raise BrokenBody(request.full_url, status, "refused", {}, None)

    monkeypatch.setattr(validator.urllib.request, "build_opener", lambda *_: Opener())
    result = validator.probe_with_bounded_retry(
        "https://candidate.example/platform/version",
        headers={},
        policy=_smoke_policy(),
        sleep=_RecordingSleep(),
    )
    assert len(calls) == 1
    assert result.final.status == status
    assert result.final.provenance == "unreadable_body"
    assert result.outcome == "rejected"
    assert "body read timed out" in result.final.error


def test_smoke_redacts_known_tokens_in_payload_keys_and_exception_diagnostics(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def token_echo(url, *, headers, timeout):
        if url.endswith("/platform/version"):
            return 200, {SMOKE_API_INVOKER: SMOKE_WEB_INVOKER, "release_sha": EXPECTED_SHA}
        raise TimeoutError(f"transport failed with bearer {SMOKE_BEARER!r}")

    monkeypatch.setattr(validator, "_json_request", token_echo)
    monkeypatch.setattr(
        validator, "_request_without_redirect", lambda *_, **__: (307, "/login?returnTo=%2Foperator")
    )
    clock, sleeper = _FakeClock(), _RecordingSleep()
    checks, report = _run_candidate_smoke(
        "https://candidate.example", policy=_smoke_policy(), clock=clock, sleeper=sleeper
    )
    _assert_smoke_redacted(checks, report)
    assert report["version"]["<redacted>"] == "<redacted>"
    assert all(
        "<redacted>" in attempt["error"] for attempt in report["health_probe"]["attempts"]
    )


@pytest.mark.parametrize("diagnostic", (
    '{"password": "synthetic-credential"}',
    "{'api_key': 'synthetic-credential'}",
    "driver (password=synthetic-credential)",
    "[token=synthetic-credential]",
))
def test_operator_diagnostic_mask_preserves_closing_delimiters_when_repeated(diagnostic: str) -> None:
    first = validator._bounded_diagnostic(diagnostic, 512, [])
    second = validator._bounded_diagnostic(first, 512, [])
    assert "synthetic-credential" not in first
    assert "<redacted>" in first
    assert first.endswith(diagnostic[-1])
    assert second == first


@pytest.mark.parametrize(("diagnostic", "expected"), (
    ("postgresql://<redacted>:synthetic-still-raw@db.internal/odp",
     "postgresql://<redacted>@db.internal/odp"),
    ("password=<redacted>:synthetic-still-raw", "password=<redacted>"),
    ("password=[REDACTED]:synthetic-still-raw", "password=<redacted>"),
))
def test_operator_diagnostic_masks_mixed_redacted_and_raw_credentials(
    diagnostic: str, expected: str,
) -> None:
    assert validator._bounded_diagnostic(diagnostic, 512, []) == expected


def test_smoke_report_is_compatible_with_existing_generic_receipt_redaction() -> None:
    # Component-composition contract, not a new runtime publication connection.
    from delivery_toolchain.release.release_receipts import build_receipt
    DeterministicRuntimeHandler.data_mode = "degraded"
    DeterministicRuntimeHandler.operator_origin_kind = "degraded"
    DeterministicRuntimeHandler.operator_section_meta = _quoted_credential_operator_sections()
    server, url = start_server()
    try:
        checks, report = validator.smoke_checks(
            api_url=url, web_url=url, expected_sha=EXPECTED_SHA,
            bearer_token=SMOKE_BEARER, api_invoker_token=SMOKE_API_INVOKER,
            operator_role="ops-lead", operator_subject="smoke-operator",
            operator_tenant="tenant-live", correlation_id="corr-composed-receipt", timeout=2,
        )
    finally:
        server.shutdown()
        DeterministicRuntimeHandler.data_mode = "live"
        DeterministicRuntimeHandler.operator_origin_kind = "authoritative"
        DeterministicRuntimeHandler.operator_section_meta = {}
    report["checks"] = [asdict(check) for check in checks]
    report["checks"].append({"name": "secret:ODP_API_INVOKER_TOKEN", "ok": True, "detail": "configured"})
    wrapped = build_receipt(
        receipt_id="ODP-SMOKE-DIAGNOSTICS", receipt_kind="verification",
        release_id="odp-20260824-001", manifest_ref="docs/evidence/gates/RELEASE_MANIFEST.json",
        manifest_digest="sha256:" + "b" * 64, release_sha=EXPECTED_SHA,
        environment="staging", stage="staging-verified", result="fail", recorded_by="Codex",
        artifacts=[".odp_data/deployment/cloud-run-smoke.json"], details=report,
    )
    assert wrapped["details"] == report
    for leaked in _quoted_credential_leaks():
        assert leaked not in json.dumps(wrapped)


# The tenant verdict belongs to the existing authenticated bootstrap response.
# These fixtures are synthetic; no principal/token/tenant is queried separately.
@pytest.mark.parametrize(
    ("expected_tenant", "tenant_meta", "expected_present", "actual_present", "matches"),
    [
        ("tenant-live", {"tenantId": "tenant-live"}, True, True, True),
        (" \ttenant-live\r\n", {"tenantId": "\r tenant-live\t "}, True, True, True),
        ("tenant-live", {"tenantId": "tenant-other"}, True, True, False),
        ("tenant-live", {}, True, False, False),
        ("tenant-live", {"tenantId": None}, True, False, False),
        ("tenant-live", {"tenantId": ""}, True, False, False),
        ("tenant-live", {"tenantId": " \t\r\n"}, True, False, False),
        ("tenant-live", {"tenantId": 42}, True, False, False),
        ("tenant-live", {"tenantId": True}, True, False, False),
        ("tenant-live", {"tenantId": ["tenant-live"]}, True, False, False),
        ("tenant-live", {"tenantId": {"value": "tenant-live"}}, True, False, False),
        ("", {"tenantId": "tenant-live"}, False, True, False),
        (" \t\n", {"tenantId": "tenant-live"}, False, True, False),
        (None, {"tenantId": "tenant-live"}, False, True, False),
        (42, {"tenantId": "tenant-live"}, False, True, False),
        # The namespace hashes text. UUID equivalence must not replace equality.
        (
            "aabbccdd-1234-4567-89ab-aabbccddeeff",
            {"tenantId": "AABBCCDD-1234-4567-89AB-AABBCCDDEEFF"},
            True, True, False,
        ),
        (
            "aabbccdd-1234-4567-89ab-aabbccddeeff",
            {"tenantId": "aabbccdd1234456789abaabbccddeeff"},
            True, True, False,
        ),
    ],
    ids=[
        "same-text", "trim-only", "foreign-tenant", "missing", "null", "empty",
        "whitespace", "number", "boolean", "list", "object", "expected-empty",
        "expected-whitespace", "expected-null", "expected-number", "uuid-case",
        "uuid-format",
    ],
)
def test_smoke_tenant_scope_uses_the_same_bootstrap_response_without_exposing_ids(
    monkeypatch: pytest.MonkeyPatch,
    expected_tenant: object,
    tenant_meta: dict[str, object],
    expected_present: bool,
    actual_present: bool,
    matches: bool,
) -> None:
    monkeypatch.setattr(DeterministicRuntimeHandler, "operator_tenant_meta", tenant_meta)
    requests: list[tuple[str, dict[str, str]]] = []
    original_get = DeterministicRuntimeHandler.do_GET

    def record_request(self) -> None:
        requests.append((self.path, {key.lower(): value for key, value in self.headers.items()}))
        original_get(self)

    monkeypatch.setattr(DeterministicRuntimeHandler, "do_GET", record_request)
    server, url = start_server()
    try:
        checks, report = run_smoke(url, operator_tenant=expected_tenant)
    finally:
        server.shutdown()
        server.server_close()

    by_name = {check.name: check for check in checks}
    tenant_check = by_name["smoke:/api/v1/operator/bootstrap:tenant_scope"]
    assert tenant_check.ok is matches
    assert report["operator_bootstrap"]["tenant_scope"] == {
        "expected_tenant_present": expected_present,
        "actual_tenant_present": actual_present,
        "matches_deployment": matches,
        "source": "bootstrap.meta.tenantId",
    }
    assert all(
        check.ok for check in checks
        if check.name != "smoke:/api/v1/operator/bootstrap:tenant_scope"
    )
    assert [path for path, _ in requests] == [*SMOKE_API_PATHS, "/operator"]
    assert report["operator_bootstrap_probe"]["attempt_count"] == 1
    for _, headers in requests:
        assert not {
            "x-operator-subject", "x-operator-tenant", "x-subject-id", "x-tenant-id",
        } & headers.keys()
    serialized = json.dumps(report) + json.dumps([asdict(check) for check in checks])
    for raw in (expected_tenant, tenant_meta.get("tenantId")):
        if isinstance(raw, str) and raw.strip():
            assert raw.strip() not in serialized


def test_smoke_tenant_scope_detail_does_not_change_with_identifier_text(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Two different mismatches must report the same fixed, non-identifying detail.
    details: list[str] = []
    server, url = start_server()
    try:
        for expected, actual in (("expected-one", "actual-one"), ("expected-two", "actual-two")):
            monkeypatch.setattr(
                DeterministicRuntimeHandler, "operator_tenant_meta", {"tenantId": actual}
            )
            checks, _ = run_smoke(url, operator_tenant=expected)
            tenant_check = next(
                check for check in checks
                if check.name == "smoke:/api/v1/operator/bootstrap:tenant_scope"
            )
            assert tenant_check.ok is False
            details.append(tenant_check.detail)
    finally:
        server.shutdown()
        server.server_close()
    assert details[0] == details[1]
    assert details[0]


@pytest.mark.parametrize(
    ("runtime_tenant", "expected_match"),
    [("tenant-live", True), (" \ttenant-live\n", True), ("tenant-other", False)],
    ids=["canonical", "canonical-trim", "canonical-mismatch"],
)
def test_smoke_cli_uses_only_the_runtime_file_canonical_tenant(
    tmp_path: Path, runtime_tenant: str, expected_match: bool,
) -> None:
    runtime_env_path = tmp_path / "api-env.json"
    runtime_env_path.write_text(
        json.dumps({
            "ODP_SCHEDULED_INGESTION_TENANT_ID": runtime_tenant,
            "ODP_TENANT_ID": "tenant-live",
            "ODP_OPERATOR_SMOKE_TENANT": "tenant-live",
        }),
        encoding="utf-8",
    )
    report_path = tmp_path / "cloud-run-smoke.json"
    server, url = start_server()
    try:
        result = subprocess.run(
            [
                sys.executable, str(VALIDATOR_PATH), "smoke",
                "--runtime-env-file", str(runtime_env_path),
                "--api-url", url, "--web-url", url,
                "--expected-sha", EXPECTED_SHA, "--output", str(report_path),
            ],
            cwd=ROOT,
            env={
                **_smoke_cli_env(),
                "ODP_SCHEDULED_INGESTION_TENANT_ID": "process-env-conflict",
                "ODP_TENANT_ID": "process-alias-conflict",
                "ODP_OPERATOR_SMOKE_TENANT": "process-smoke-conflict",
                "ODP_OPERATOR_SMOKE_SUBJECT": "compatibility-subject-not-authority",
            },
            check=False, capture_output=True, text=True,
        )
    finally:
        server.shutdown()
        server.server_close()
    assert result.returncode == (0 if expected_match else 1), result.stdout + result.stderr
    text = report_path.read_text(encoding="utf-8")
    report = json.loads(text)
    assert report["ok"] is expected_match
    assert report["operator_bootstrap"]["tenant_scope"] == {
        "expected_tenant_present": True,
        "actual_tenant_present": True,
        "matches_deployment": expected_match,
        "source": "bootstrap.meta.tenantId",
    }
    failed = [check["name"] for check in report["checks"] if not check["ok"]]
    assert failed == ([] if expected_match else ["smoke:/api/v1/operator/bootstrap:tenant_scope"])
    assert report["probe_retry_policy"]["attempts"] == validator.SMOKE_PROBE_ATTEMPTS
    assert report["probe_retry_policy"]["deadline_scope"] == "shared_by_api_probes"
    assert report["operator_bootstrap_probe"]["attempt_count"] == 1
    for forbidden in (
        "tenant-live", "tenant-other", "process-env-conflict", "process-alias-conflict",
        "process-smoke-conflict", "compatibility-subject-not-authority",
    ):
        assert forbidden not in text + result.stdout + result.stderr


@pytest.mark.parametrize(
    "runtime_text",
    [
        None,
        "{not-json-do-not-echo-runtime-input",
        json.dumps(["do-not-echo-root-list"]),
        json.dumps("do-not-echo-root-string"),
        json.dumps({}),
        json.dumps({"ODP_TENANT_ID": "tenant-live", "ODP_OPERATOR_SMOKE_TENANT": "tenant-live"}),
        json.dumps({"ODP_SCHEDULED_INGESTION_TENANT_ID": None}),
        json.dumps({"ODP_SCHEDULED_INGESTION_TENANT_ID": ""}),
        json.dumps({"ODP_SCHEDULED_INGESTION_TENANT_ID": " \t\n"}),
        json.dumps({"ODP_SCHEDULED_INGESTION_TENANT_ID": 4242424242}),
        json.dumps({"ODP_SCHEDULED_INGESTION_TENANT_ID": True}),
        json.dumps({"ODP_SCHEDULED_INGESTION_TENANT_ID": ["do-not-echo-list-value"]}),
        json.dumps({"ODP_SCHEDULED_INGESTION_TENANT_ID": {"tenant": "do-not-echo-object-value"}}),
    ],
    ids=[
        "file-missing", "bad-json", "root-list", "root-string", "canonical-missing",
        "alias-only", "null", "empty", "whitespace", "number", "boolean", "list", "object",
    ],
)
def test_smoke_cli_rejects_invalid_runtime_tenant_without_fallback_or_value_disclosure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, runtime_text: str | None,
) -> None:
    runtime_env_path = tmp_path / "runtime-input-do-not-echo.json"
    if runtime_text is not None:
        runtime_env_path.write_text(runtime_text, encoding="utf-8")
    report_path = tmp_path / "cloud-run-smoke.json"
    requests: list[str] = []
    original_get = DeterministicRuntimeHandler.do_GET

    def record_request(self) -> None:
        requests.append(self.path)
        original_get(self)

    monkeypatch.setattr(DeterministicRuntimeHandler, "do_GET", record_request)
    server, url = start_server()
    try:
        result = subprocess.run(
            [
                sys.executable, str(VALIDATOR_PATH), "smoke",
                "--runtime-env-file", str(runtime_env_path),
                "--api-url", url, "--web-url", url,
                "--expected-sha", EXPECTED_SHA, "--output", str(report_path),
            ],
            cwd=ROOT,
            env={
                **_smoke_cli_env(),
                "ODP_SCHEDULED_INGESTION_TENANT_ID": "tenant-live",
                "ODP_TENANT_ID": "tenant-live",
                "ODP_OPERATOR_SMOKE_TENANT": "tenant-live",
            },
            check=False, capture_output=True, text=True,
        )
    finally:
        server.shutdown()
        server.server_close()
    assert result.returncode == 1, result.stdout + result.stderr
    text = report_path.read_text(encoding="utf-8")
    report = json.loads(text)
    assert report["ok"] is False
    assert [(check["name"], check["ok"]) for check in report["checks"]] == [
        ("smoke:runtime_tenant", False)
    ]
    assert requests == []
    assert report["secret_values_redacted"] is True
    serialized = text + result.stdout + result.stderr
    for forbidden in (
        "tenant-live", "not-json-do-not-echo-runtime-input", "do-not-echo-root-list",
        "do-not-echo-root-string", "4242424242", "do-not-echo-list-value",
        "do-not-echo-object-value", str(runtime_env_path),
    ):
        assert forbidden not in serialized


def test_smoke_cli_requires_the_runtime_env_file_argument(tmp_path: Path) -> None:
    report_path = tmp_path / "cloud-run-smoke.json"
    result = subprocess.run(
        [
            sys.executable, str(VALIDATOR_PATH), "smoke",
            "--api-url", "http://127.0.0.1:1", "--web-url", "http://127.0.0.1:1",
            "--expected-sha", EXPECTED_SHA, "--output", str(report_path),
        ],
        cwd=ROOT,
        env={
            **_smoke_cli_env(),
            "ODP_SCHEDULED_INGESTION_TENANT_ID": "do-not-fallback-to-process-tenant",
            "ODP_OPERATOR_SMOKE_TENANT": "do-not-fallback-to-legacy-tenant",
        },
        check=False, capture_output=True, text=True,
    )
    assert result.returncode == 2
    assert "--runtime-env-file" in result.stderr
    assert not report_path.exists()
    assert "do-not-fallback-to-process-tenant" not in result.stdout + result.stderr
    assert "do-not-fallback-to-legacy-tenant" not in result.stdout + result.stderr


@pytest.mark.parametrize("smoke_state", ["unset", "empty", "active"])
@pytest.mark.parametrize("deploy_status", [0, 17])
def test_deployment_exit_cleans_up_optional_private_smoke_state(
    tmp_path: Path, smoke_state: str, deploy_status: int,
) -> None:
    script = (ROOT / "product_ops/deployment/deploy_cloud_run_waji.sh").read_text()
    start = script.index("cleanup() {")
    end = script.index("trap handle_deployment_exit EXIT", start)
    actual_cleanup = script[start : end + len("trap handle_deployment_exit EXIT")]
    files = {
        name: tmp_path / name
        for name in (
            "API_ENV_FILE", "WEB_ENV_FILE", "API_TRAFFIC_SNAPSHOT", "WEB_TRAFFIC_SNAPSHOT",
            "API_CANDIDATE_DESCRIPTION", "WEB_CANDIDATE_DESCRIPTION",
            "SCHEDULER_TRIGGER_SNAPSHOT", "WORKER_TRIGGER_SNAPSHOT",
        )
    }
    for path in files.values():
        path.touch()
    scratch = tmp_path / "private-smoke"
    scratch.mkdir()
    (scratch / "env.json").write_text("private smoke input")
    state = "unset ACTIVE_PRIVATE_SMOKE_JOB PRIVATE_SMOKE_SCRATCH"
    if smoke_state == "empty":
        state += '\nACTIVE_PRIVATE_SMOKE_JOB=""\nPRIVATE_SMOKE_SCRATCH=""'
    elif smoke_state == "active":
        state += '\nACTIVE_PRIVATE_SMOKE_JOB=private-smoke-job\nPRIVATE_SMOKE_SCRATCH="$TEST_SCRATCH"'
    harness = r'''set -euo pipefail
release_recovery_mode() { printf 'rollback'; }
rollback_release_traffic() { printf 'rollback\n'; }
delete_candidate_job() { printf 'delete:%s\n' "$1"; }
'''
    result = subprocess.run(
        ["bash", "-c", harness + state + "\n" + actual_cleanup + '\nexit "$TEST_STATUS"'],
        cwd=ROOT, capture_output=True, text=True, check=False,
        env={
            "PATH": os.defpath, "ROLLBACK_ARMED": "true", "DEPLOYMENT_COMMITTED": "false",
            "SCHEDULER_ROLLBACK_ARMED": "false", "API_SERVICE": "api", "WEB_SERVICE": "web",
            "TEST_STATUS": str(deploy_status), "TEST_SCRATCH": str(scratch),
            **{name: str(path) for name, path in files.items()},
        },
    )
    assert result.returncode == deploy_status, result.stderr
    assert result.stdout.splitlines() == (
        (["rollback"] if deploy_status else [])
        + (["delete:private-smoke-job"] if smoke_state == "active" else [])
    )
    assert "unbound variable" not in result.stderr
    assert all(not path.exists() for path in files.values())
    assert scratch.exists() is (smoke_state != "active")


def test_production_private_smoke_job_reuses_the_validator_and_binds_its_receipt(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], tmp_path: Path,
) -> None:
    api = "https://candidate---api-hash-uc.a.run.app"
    web = "https://candidate---web-hash-uc.a.run.app"
    api_audience = "https://api-1234.asia-east1.run.app"
    web_audience = "https://web-1234.asia-east1.run.app"
    app_audience = "https://api.oday-plus.com.tw"
    job, execution = "odp-smoke-current", "odp-smoke-current-abcd"
    digest, correlation = "sha256:" + "b" * 64, "corr-candidate"
    for name, value in {
        "ODAY_RELEASE_SHA": EXPECTED_SHA, "ODP_RELEASE_MANIFEST_DIGEST": digest,
        "ODP_AUTH_AUDIENCES": app_audience + ",https://unused.example",
        "ODP_OPERATOR_SMOKE_SUBJECT": "smoke-subject",
        "ODP_OPERATOR_SMOKE_BEARER_TOKEN": "a-sensitive-runner-token",
    }.items():
        monkeypatch.setenv(name, value)
    runtime_env, job_input = tmp_path / "runtime.json", tmp_path / "job.json"
    runtime_env.write_text(json.dumps({
        "ODP_SCHEDULED_INGESTION_TENANT_ID": "tenant-prod",
        "ODAY_DATABASE_URL": "a-sensitive-runtime-value",
    }))
    assert validator.main([
        "private-smoke-input", "--output", str(job_input), "--runtime-env-file", str(runtime_env),
        "--api-audience", api_audience, "--web-audience", web_audience, "--",
        "smoke", "--api-url", api, "--web-url", web,
        "--expected-sha", EXPECTED_SHA, "--correlation-id", correlation,
    ]) == 0
    assert "a-sensitive-" not in job_input.read_text()
    for name, value in json.loads(job_input.read_text()).items():
        monkeypatch.setenv(name, value)
    monkeypatch.setenv("CLOUD_RUN_JOB", job)
    monkeypatch.setenv("CLOUD_RUN_EXECUTION", execution)
    minted = []
    tokens = ["private-api-token", "private-web-token", "private-app-token"]

    def mint(audience: str) -> str:
        minted.append(audience)
        return tokens[len(minted) - 1]

    def transport(command, *, env, check):
        assert command[-2:] == [api, web]
        assert "wait_for_private_api_invoker" in command[2]
        assert "wait_for_private_candidate_invoker" in command[2]
        assert env["ODP_API_INVOKER_TOKEN"] == tokens[0]
        return SimpleNamespace(returncode=0)

    def smoke(**kwargs):
        assert (kwargs["api_url"], kwargs["web_url"]) == (api, web)
        assert kwargs["operator_tenant"] == "tenant-prod"
        assert kwargs["operator_subject"] == "smoke-subject"
        assert (kwargs["api_invoker_token"], kwargs["web_invoker_token"], kwargs["bearer_token"]) == tuple(tokens)
        return [validator.CheckResult(True, "smoke:test", "passed")], {
            "expected_sha": kwargs["expected_sha"], "correlation_id": kwargs["correlation_id"],
            "secret_values_redacted": True,
        }

    monkeypatch.setattr(validator, "_cloud_run_job_identity_token", mint)
    monkeypatch.setattr(validator.subprocess, "run", transport)
    monkeypatch.setattr(validator, "smoke_checks", smoke)
    assert validator.main(["private-smoke-job"]) == 0
    assert minted == [api_audience, web_audience, app_audience]
    stdout = capsys.readouterr().out
    assert not any(token in stdout for token in tokens)
    receipt = json.loads(stdout.splitlines()[-1])
    expect = {
        "job": job, "execution": execution, "release_sha": EXPECTED_SHA,
        "manifest_digest": digest, "phase": "smoke", "correlation_id": correlation,
    }
    assert validator._private_smoke_report([{"jsonPayload": receipt}], **expect)["ok"] is True
    assert validator._private_smoke_report([], **expect) is None
    for mismatch in (
        [{"jsonPayload": {**receipt, "execution": "another-execution"}}],
        [{"jsonPayload": {**receipt, "manifest_digest": "sha256:" + "c" * 64}}],
        [{"jsonPayload": {**receipt, "report": {**receipt["report"], "ok": False}}}],
        [{"jsonPayload": receipt}, {"jsonPayload": receipt}],
    ):
        with pytest.raises(ValueError, match="private smoke Job"):
            validator._private_smoke_report(mismatch, **expect)


# --------------------------------------------------------------------------
# ODP-CORE-OPS-DB-TARGET-BINDING-1783: production database_target binding
# (#1783 driver contract sections 2-4). The management plane is a recording
# fake; no test reaches a live cloud or reads a real secret.
# --------------------------------------------------------------------------

_DT_PROJECT = "odayplus-prod-20260826"
_DT_PROJECT_NUMBER = "481516234200"
_DT_REGION = "asia-east1"
_DT_INSTANCE = "oday-prod-foundation-sql"
_DT_CONNECTION = f"{_DT_PROJECT}:{_DT_REGION}:{_DT_INSTANCE}"
_DT_CREATE_TIME = "2026-08-26T03:04:05.678Z"
_DT_DATABASE = "oday_r1783"
_DT_USER = "oday_r1783"
_DT_SECRET = "oday-prod-database-url"
_DT_VERSION = "7"
_DT_PASSWORD = "Pw0rd-of-the-r1783-baseline-QzX81"
_DT_REGIONS = ("asia-east1", "europe-west1", "us-central1")
# The read-only management-plane calls the database_target check may make, and
# how a fake answers them. The same functions serve the in-process fake and
# (by source) the fake `gcloud` executable the deploy-script tests put on PATH.
# List calls are answered per `--region=`: a list fixture lives in the target
# region, a dict fixture maps region -> rows.
_DT_READ_ONLY_LABELS: dict[tuple[str, ...], str] = {
    ("projects", "describe"): "project",
    ("sql", "instances", "describe"): "instance",
    ("sql", "databases", "describe"): "database",
    ("sql", "users", "list"): "users",
    ("secrets", "versions", "describe"): "secret_version",
    ("secrets", "versions", "access"): "dsn",
    ("run", "regions", "list"): "regions",
    ("run", "services", "list"): "services",
    ("run", "jobs", "list"): "jobs",
    ("run", "jobs", "executions", "list"): "executions",
    ("run", "revisions", "list"): "revisions",
}


def _dt_read_label(args: tuple[str, ...] | list[str]) -> str | None:
    for width in (2, 3, 4):
        label = _DT_READ_ONLY_LABELS.get(tuple(args[:width]))
        if label:
            return label
    return None


def _dt_answer(responses: dict[str, object], args: tuple[str, ...] | list[str], target_region: str) -> object:
    label = _dt_read_label(args)
    value = responses[label]
    if label in ("services", "revisions", "jobs", "executions"):
        regions = [arg.split("=", 1)[1] for arg in args if arg.startswith("--region=")]
        if isinstance(value, dict):
            value = value.get(regions[0], []) if regions else []
        elif regions != [target_region]:
            value = []
    return value


def _dt_dsn(
    *,
    user: str = _DT_USER,
    password: str = _DT_PASSWORD,
    database: str = _DT_DATABASE,
    connection: str = _DT_CONNECTION,
) -> str:
    return f"postgresql://{user}:{password}@/{database}?host=/cloudsql/{connection}"


def _dt_env(**overrides: str) -> dict[str, str]:
    env = {
        "GCP_PROJECT": _DT_PROJECT,
        "GCP_REGION": _DT_REGION,
        "GCP_CLOUD_SQL_INSTANCE": _DT_CONNECTION,
        "ODAY_DATABASE_URL_SECRET": f"{_DT_SECRET}:{_DT_VERSION}",
        "ODP_DATABASE_TARGET_DATABASE": _DT_DATABASE,
        "ODP_DATABASE_TARGET_DB_USER": _DT_USER,
        # The preserved pre-#1783 application user stays on the instance.
        "ODP_DATABASE_TARGET_PERMITTED_DB_USERS": "oday",
    }
    env.update(overrides)
    return env


def _dt_service(
    name: str, *, attached: bool = True, traffic: list[dict[str, object]] | None = None
) -> dict[str, object]:
    """A v1 service whose current template attaches (or not) and whose
    observed traffic defaults to 100% on its latest ready revision."""

    annotations = {"run.googleapis.com/cloudsql-instances": _DT_CONNECTION} if attached else {}
    latest = f"{name}-00002"
    return {
        "apiVersion": "serving.knative.dev/v1",
        "kind": "Service",
        "metadata": {"name": name, "namespace": _DT_PROJECT_NUMBER},
        "spec": {"template": {"metadata": {"annotations": annotations}}},
        "status": {
            "latestCreatedRevisionName": latest,
            "latestReadyRevisionName": latest,
            "traffic": traffic
            if traffic is not None
            else [{"revisionName": latest, "percent": 100, "latestRevision": True}],
        },
    }


def _dt_revision(name: str, *, attached: bool) -> dict[str, object]:
    """A v1 revision row as `run revisions list` returns it, owned by the
    service its name is derived from."""

    annotations = {"run.googleapis.com/cloudsql-instances": _DT_CONNECTION} if attached else {}
    return {
        "apiVersion": "serving.knative.dev/v1",
        "kind": "Revision",
        "metadata": {
            "name": name,
            "labels": {"serving.knative.dev/service": name.rsplit("-", 1)[0]},
            "annotations": annotations,
        },
    }


def _dt_job(name: str, *, attached: bool = True) -> dict[str, object]:
    volumes = [{"name": "cloudsql", "cloudSqlInstance": {"instances": [_DT_CONNECTION]}}] if attached else []
    return {
        "name": f"projects/{_DT_PROJECT}/locations/{_DT_REGION}/jobs/{name}",
        "template": {"template": {"volumes": volumes}},
    }


def _dt_responses(**overrides: object) -> dict[str, object]:
    responses: dict[str, object] = {
        "project": {"projectId": _DT_PROJECT, "projectNumber": _DT_PROJECT_NUMBER},
        "instance": {
            "name": _DT_INSTANCE,
            "project": _DT_PROJECT,
            "region": _DT_REGION,
            "connectionName": _DT_CONNECTION,
            "createTime": _DT_CREATE_TIME,
            "state": "RUNNABLE",
        },
        "database": {"name": _DT_DATABASE, "instance": _DT_INSTANCE, "project": _DT_PROJECT},
        "users": [
            {"name": "postgres", "instance": _DT_INSTANCE, "project": _DT_PROJECT},
            {"name": "oday", "instance": _DT_INSTANCE, "project": _DT_PROJECT},
            {"name": _DT_USER, "instance": _DT_INSTANCE, "project": _DT_PROJECT},
        ],
        "secret_version": {
            "name": f"projects/{_DT_PROJECT_NUMBER}/secrets/{_DT_SECRET}/versions/{_DT_VERSION}",
            "state": "ENABLED",
        },
        "dsn": _dt_dsn(),
        "regions": [
            {"locationId": region, "name": f"projects/{_DT_PROJECT}/locations/{region}"}
            for region in _DT_REGIONS
        ],
        "revisions": [
            _dt_revision("oday-prod-api-00002", attached=True),
            _dt_revision("oday-prod-web-00002", attached=True),
            _dt_revision("unrelated-frontend-00002", attached=False),
        ],
        "executions": [],
        "services": [
            _dt_service("oday-prod-api"),
            _dt_service("oday-prod-web"),
            _dt_service("unrelated-frontend", attached=False),
        ],
        "jobs": [
            _dt_job("oday-prod-migrate-r-aaaaaaaaaaaa"),
            _dt_job("oday-prod-worker"),
            _dt_job("odp-smoke-smoke-a1", attached=False),
        ],
    }
    responses.update(overrides)
    return responses


class _FakeManagementPlane:
    """Answers read-only gcloud calls from fixtures and records every call."""

    def __init__(self, responses: dict[str, object]) -> None:
        self.responses = responses
        self.calls: list[tuple[str, ...]] = []

    def __call__(self, args: tuple[str, ...]) -> str:
        self.calls.append(tuple(args))
        value = _dt_answer(self.responses, tuple(args), _DT_REGION)
        if isinstance(value, Exception):
            raise value
        return value if isinstance(value, str) else json.dumps(value)

    def assert_read_only(self) -> None:
        for call in self.calls:
            assert _dt_read_label(call) is not None, call


def _dt_checks(
    *,
    env: dict[str, str] | None = None,
    responses: dict[str, object] | None = None,
    **kwargs: object,
) -> tuple[dict[str, object], dict[str, object], _FakeManagementPlane]:
    plane = _FakeManagementPlane(responses or _dt_responses())
    checks, report = validator.database_target_checks(
        env=env or _dt_env(), readback=plane, **kwargs
    )
    plane.assert_read_only()
    return {check.name: check for check in checks}, report, plane


def _dt_expected_target(**overrides: str) -> dict[str, str]:
    target = {
        "schema": "odp.database_target.v1",
        "project_id": _DT_PROJECT,
        "project_number": _DT_PROJECT_NUMBER,
        "region": _DT_REGION,
        "instance": _DT_INSTANCE,
        "connection_name": _DT_CONNECTION,
        "instance_create_time": _DT_CREATE_TIME,
        "database": _DT_DATABASE,
        "db_user": _DT_USER,
        "dsn_secret": f"projects/{_DT_PROJECT_NUMBER}/secrets/{_DT_SECRET}",
        "dsn_secret_version": _DT_VERSION,
    }
    target.update(overrides)
    return target


def test_database_target_binds_the_read_back_identity_and_a_stable_digest() -> None:
    by_name, report, plane = _dt_checks()

    assert all(check.ok for check in by_name.values()), by_name
    assert set(by_name) == {
        "database-target:identity",
        "database-target:session_bridge",
        "database-target:cloud_run_writers",
        "database-target:db_users",
    }
    target = _dt_expected_target()
    assert report["database_target"] == target
    canonical = json.dumps(target, sort_keys=True, separators=(",", ":"))
    digest = hashlib.sha256(canonical.encode("utf-8")).hexdigest()
    assert report["database_target_digest"] == digest
    assert re.fullmatch(r"[0-9a-f]{64}", digest)
    # Key order never changes the digest.
    assert validator.database_target_digest(dict(reversed(list(target.items())))) == digest
    built, built_digest = validator.build_database_target(_dt_env(), readback=_FakeManagementPlane(_dt_responses()))
    assert (built, built_digest) == (target, digest)
    assert report["cloud_run_writers"] == [
        "jobs/oday-prod-migrate-r-aaaaaaaaaaaa",
        "jobs/oday-prod-worker",
        "services/oday-prod-api",
        "services/oday-prod-web",
    ]
    # The DSN is read once, in memory; nothing else touches a payload.
    assert [call[:3] for call in plane.calls].count(("secrets", "versions", "access")) == 1
    assert ("sql", "databases", "describe", _DT_DATABASE) == plane.calls[2][:4]
    assert _DT_PASSWORD not in json.dumps(report)
    assert _dt_dsn() not in json.dumps(report)


def test_database_target_digest_requirement_passes_and_refuses_a_mismatch() -> None:
    _, report, _ = _dt_checks()
    digest = report["database_target_digest"]

    by_name, _, _ = _dt_checks(expected_digest=digest)
    assert by_name["database-target:expected_digest"].ok is True

    by_name, _, _ = _dt_checks(expected_digest="0" * 64)
    check = by_name["database-target:expected_digest"]
    assert check.ok is False
    assert f"expected={'0' * 64} actual={digest}" in check.detail

    by_name, _, plane = _dt_checks(expected_digest="not-a-digest")
    assert [check.ok for check in by_name.values()] == [False]
    assert plane.calls == []


@pytest.mark.parametrize(
    ("dsn", "fields"),
    [
        (_dt_dsn(database="oday"), "database"),
        (_dt_dsn(user="oday"), "user"),
        (_dt_dsn(connection=f"{_DT_PROJECT}:{_DT_REGION}:oday-prod-sql"), "host"),
        (_dt_dsn(connection=f"other-project:{_DT_REGION}:{_DT_INSTANCE}"), "host"),
        (_dt_dsn(password=""), "password"),
        (_dt_dsn() + "&dbname=oday", "query"),
        (_dt_dsn() + "&user=oday", "query"),
        (_dt_dsn() + "&host=/cloudsql/x:y:z", "host"),
        (f"postgresql://{_DT_USER}:{_DT_PASSWORD}@10.20.30.40:5432/{_DT_DATABASE}", "host,tcp_host"),
        (_dt_dsn() + "\n", "whitespace"),
        (" " + _dt_dsn(), "whitespace"),
        ("mysql" + _dt_dsn()[len("postgresql"):], "scheme"),
        (_dt_dsn() + "#frag", "fragment"),
        (f"{_DT_PASSWORD}-not-a-uri", "host,password,scheme,user"),
    ],
)
def test_database_target_session_bridge_refuses_a_dsn_for_another_target(
    dsn: str, fields: str
) -> None:
    by_name, report, _ = _dt_checks(responses=_dt_responses(dsn=dsn))

    check = by_name["database-target:session_bridge"]
    assert check.ok is False
    mismatched = check.detail.split("fields=", 1)[1].split(" ", 1)[0].split(",")
    assert set(fields.split(",")) <= set(mismatched), check.detail
    text = json.dumps([asdict(c) for c in by_name.values()]) + json.dumps(report)
    assert _DT_PASSWORD not in text
    assert dsn.strip() not in text


@pytest.mark.parametrize(
    ("responses", "fragment"),
    [
        # databases.get finds another database (or the old one) on the instance.
        (_dt_responses(database={"name": "oday", "instance": _DT_INSTANCE, "project": _DT_PROJECT}), "Cloud SQL database"),
        (_dt_responses(database={"name": _DT_DATABASE, "instance": "oday-prod-sql", "project": _DT_PROJECT}), "Cloud SQL database"),
        # The target user is not on the instance.
        (_dt_responses(users=[{"name": "postgres"}, {"name": "oday"}]), "Cloud SQL users"),
        # instances.get reads back a different instance / connection / no createTime.
        (
            _dt_responses(instance={**_dt_responses()["instance"], "connectionName": f"{_DT_PROJECT}:{_DT_REGION}:oday-prod-sql"}),
            "Cloud SQL instance",
        ),
        (
            _dt_responses(instance={k: v for k, v in _dt_responses()["instance"].items() if k != "createTime"}),
            "createTime",
        ),
        (_dt_responses(instance={**_dt_responses()["instance"], "createTime": "yesterday"}), "createTime"),
        (_dt_responses(project={"projectId": _DT_PROJECT, "projectNumber": "0123"}), "project"),
        # Secret Manager: disabled, destroyed, or the version is not the pinned number.
        (_dt_responses(secret_version={**_dt_responses()["secret_version"], "state": "DISABLED"}), "state"),
        (_dt_responses(secret_version={**_dt_responses()["secret_version"], "state": "DESTROYED"}), "state"),
        (
            _dt_responses(secret_version={"name": f"projects/{_DT_PROJECT_NUMBER}/secrets/{_DT_SECRET}/versions/8", "state": "ENABLED"}),
            "name",
        ),
        (
            _dt_responses(secret_version={"name": f"projects/999/secrets/{_DT_SECRET}/versions/{_DT_VERSION}", "state": "ENABLED"}),
            "name",
        ),
        # Unreadable / stale readback: gcloud failed or returned non-JSON.
        (
            _dt_responses(instance=validator.DatabaseTargetError("database-target:readback", "gcloud sql instances describe failed with exit 1")),
            "failed with exit 1",
        ),
        (_dt_responses(users="ERROR: (gcloud) not json"), "not JSON"),
        (_dt_responses(database=["not", "an", "object"]), "not a JSON object"),
    ],
)
def test_database_target_refuses_an_unbound_or_unreadable_identity(
    responses: dict[str, object], fragment: str
) -> None:
    by_name, report, plane = _dt_checks(responses=responses)

    assert not any(check.ok for check in by_name.values())
    failure = by_name.get("database-target:readback") or by_name["database-target:identity"]
    assert fragment in failure.detail
    assert "database_target" not in report
    # Nothing past the failed identity is read: no DSN payload is fetched.
    assert ("secrets", "versions", "access") not in [call[:3] for call in plane.calls]


@pytest.mark.parametrize(
    ("overrides", "fragment"),
    [
        ({"ODAY_DATABASE_URL_SECRET": f"{_DT_SECRET}:latest"}, "mutable latest/alias"),
        ({"ODAY_DATABASE_URL_SECRET": f"{_DT_SECRET}:stable"}, "mutable latest/alias"),
        ({"ODAY_DATABASE_URL_SECRET": f"{_DT_SECRET}:07"}, "canonical positive numeric version"),
        ({"ODAY_DATABASE_URL_SECRET": _DT_SECRET}, "no version selected"),
        ({"ODP_DATABASE_TARGET_DATABASE": ""}, "ODP_DATABASE_TARGET_DATABASE"),
        ({"ODP_DATABASE_TARGET_DB_USER": "Bad-User"}, "ODP_DATABASE_TARGET_DB_USER"),
        ({"ODP_DATABASE_TARGET_PERMITTED_DB_USERS": "oday,x y"}, "ODP_DATABASE_TARGET_PERMITTED_DB_USERS"),
        ({"GCP_CLOUD_SQL_INSTANCE": f"other-project:{_DT_REGION}:{_DT_INSTANCE}"}, "GCP_CLOUD_SQL_INSTANCE"),
        ({"GCP_CLOUD_SQL_INSTANCE": _DT_INSTANCE}, "GCP_CLOUD_SQL_INSTANCE"),
    ],
)
def test_database_target_refuses_an_alias_version_or_unbound_config_before_any_read(
    overrides: dict[str, str], fragment: str
) -> None:
    by_name, _, plane = _dt_checks(env=_dt_env(**overrides))

    assert not any(check.ok for check in by_name.values())
    assert fragment in by_name["database-target:config"].detail
    assert plane.calls == []
    for check in by_name.values():
        assert f"{_DT_SECRET}:" not in check.detail


def test_database_target_refuses_an_unexpected_cloud_run_consumer() -> None:
    responses = _dt_responses(
        services=[*_dt_responses()["services"], _dt_service("analytics-dashboard")],
        jobs=[*_dt_responses()["jobs"], _dt_job("manual-sql-runner")],
    )
    by_name, report, _ = _dt_checks(responses=responses)

    check = by_name["database-target:cloud_run_writers"]
    assert check.ok is False
    assert "jobs/manual-sql-runner" in check.detail
    assert "services/analytics-dashboard" in check.detail
    assert "jobs/manual-sql-runner" in report["cloud_run_writers"]
    # A resource that only names the instance inside a comma-separated list
    # still counts as attached.
    listed = _dt_service("reporting")
    listed["spec"]["template"]["metadata"]["annotations"][
        "run.googleapis.com/cloudsql-instances"
    ] = f"a:b:c, {_DT_CONNECTION}"
    by_name, _, _ = _dt_checks(responses=_dt_responses(services=[listed]))
    assert by_name["database-target:cloud_run_writers"].ok is False


def _dt_inventory_calls(plane: _FakeManagementPlane) -> list[tuple[str, ...]]:
    return [call for call in plane.calls if call[:1] == ("run",)]


def test_database_target_inventories_every_project_region() -> None:
    responses = _dt_responses(
        services={"asia-east1": _dt_responses()["services"], "us-central1": [_dt_service("analytics-dashboard")]},
        jobs={"asia-east1": _dt_responses()["jobs"], "europe-west1": [_dt_job("manual-sql-runner")]},
    )
    by_name, report, plane = _dt_checks(responses=responses)

    check = by_name["database-target:cloud_run_writers"]
    assert check.ok is False
    assert "services/analytics-dashboard" in check.detail
    assert "jobs/manual-sql-runner" in check.detail
    assert {"services/analytics-dashboard", "jobs/manual-sql-runner"} <= set(report["cloud_run_writers"])
    calls = _dt_inventory_calls(plane)
    assert calls[0] == ("run", "regions", "list", f"--project={_DT_PROJECT}", "--format=json")
    # Every region is listed by name: no list call relies on the run/region property.
    for head in (
        ("run", "services", "list"),
        ("run", "revisions", "list"),
        ("run", "jobs", "list"),
        ("run", "jobs", "executions", "list"),
    ):
        listed = sorted(
            arg for call in calls if call[: len(head)] == head for arg in call if arg.startswith("--region=")
        )
        assert listed == [f"--region={region}" for region in _DT_REGIONS], head
    assert all(f"--project={_DT_PROJECT}" in call for call in calls)
    # Nothing outside the target region: the correct inventory passes.
    by_name, _, _ = _dt_checks()
    assert by_name["database-target:cloud_run_writers"].ok is True


@pytest.mark.parametrize(
    ("override", "fragment"),
    [
        ({"regions": []}, "omits the target region"),
        ({"regions": [{"locationId": "us-central1"}]}, "omits the target region"),
        ({"regions": [{"locationId": _DT_REGION}, {"locationId": _DT_REGION}]}, "repeats a region"),
        ({"regions": [{"locationId": _DT_REGION}, {"displayName": "Iowa"}]}, "no usable location id"),
        ({"regions": validator.DatabaseTargetError("database-target:readback", "gcloud run regions list failed with exit 1")}, "run regions list failed"),
        ({"regions": "not-json"}, "Cloud Run regions readback is not JSON"),
        ({"executions": {"europe-west1": validator.DatabaseTargetError("database-target:readback", "gcloud run jobs failed with exit 1")}}, "failed with exit 1"),
        ({"jobs": {"us-central1": {"not": "a list"}}}, "Cloud Run jobs readback is not a JSON list"),
    ],
)
def test_database_target_refuses_an_incomplete_or_unreadable_inventory(
    override: dict[str, object], fragment: str
) -> None:
    responses = _dt_responses(**override)
    if isinstance(override.get("jobs"), dict):
        responses["jobs"] = {"asia-east1": _dt_responses()["jobs"], **override["jobs"]}
    by_name, report, _ = _dt_checks(responses=responses)

    assert by_name["database-target:identity"].ok is True
    check = by_name["database-target:cloud_run_writers"]
    assert check.ok is False
    assert fragment in check.detail
    assert "cloud_run_writers" not in report


def _dt_foreign_old_revision(*traffic: dict[str, object]) -> dict[str, object]:
    """A foreign service whose new revision (00002) dropped the attachment
    while its older revision (00001) still attaches the instance; `traffic` is
    the service's observed and declared traffic (default: 100% on 00001)."""

    entries = list(traffic) or [{"revisionName": "analytics-dashboard-00001", "percent": 100}]
    service = _dt_service("analytics-dashboard", attached=False, traffic=entries)
    service["spec"]["traffic"] = [dict(entry) for entry in entries]
    return _dt_responses(
        services=[*_dt_responses()["services"], service],
        revisions=[
            *_dt_responses()["revisions"],
            _dt_revision("analytics-dashboard-00001", attached=True),
            _dt_revision("analytics-dashboard-00002", attached=False),
        ],
    )


_DT_NEW_REVISION_SERVES_ALL = {"revisionName": "analytics-dashboard-00002", "percent": 100}
# Every traffic shape of the foreign service's attached old revision: serving,
# tag-addressable only, and (just after a traffic move, while in-flight
# requests and idle-instance connections may still be open) a zero share or no
# traffic entry at all. Routing is not evidence the old revision stopped
# writing, so each one must refuse.
_DT_ATTACHED_OLD_REVISION_SHAPES = [
    pytest.param(_dt_foreign_old_revision(), id="old-revision-serves-100"),
    pytest.param(
        _dt_foreign_old_revision(
            {"revisionName": "analytics-dashboard-00001", "percent": 0, "tag": "rollback"},
            _DT_NEW_REVISION_SERVES_ALL,
        ),
        id="old-revision-tag-only",
    ),
    pytest.param(
        _dt_foreign_old_revision(
            {"revisionName": "analytics-dashboard-00001", "percent": 0}, _DT_NEW_REVISION_SERVES_ALL
        ),
        id="old-revision-zero-traffic-no-tag",
    ),
    pytest.param(_dt_foreign_old_revision(_DT_NEW_REVISION_SERVES_ALL), id="old-revision-omitted-from-traffic"),
]


@pytest.mark.parametrize("responses", _DT_ATTACHED_OLD_REVISION_SHAPES)
def test_database_target_refuses_a_foreign_service_with_any_attached_revision(
    responses: dict[str, object],
) -> None:
    by_name, report, plane = _dt_checks(responses=responses)

    check = by_name["database-target:cloud_run_writers"]
    assert check.ok is False
    assert "services/analytics-dashboard" in check.detail
    assert "services/analytics-dashboard" in report["cloud_run_writers"]
    # Every revision of the region is listed; none is skipped for its routing.
    assert (
        "run", "revisions", "list", f"--project={_DT_PROJECT}", f"--region={_DT_REGION}", "--format=json",
    ) in plane.calls
    # The current template alone is never read as "no writer".
    service = responses["services"][-1]
    assert not service["spec"]["template"]["metadata"]["annotations"]


def test_database_target_reads_v2_revisions_and_ignores_unattached_ones() -> None:
    v2_revision = {
        "name": f"projects/{_DT_PROJECT}/locations/{_DT_REGION}/services/analytics-dashboard/revisions/analytics-dashboard-00001",
        "service": f"projects/{_DT_PROJECT}/locations/{_DT_REGION}/services/analytics-dashboard",
        "volumes": [{"name": "cloudsql", "cloudSqlInstance": {"instances": [_DT_CONNECTION]}}],
    }
    responses = _dt_responses(
        services={"asia-east1": _dt_responses()["services"]},
        revisions={"asia-east1": _dt_responses()["revisions"], "us-central1": [v2_revision]},
    )
    by_name, _, _ = _dt_checks(responses=responses)
    check = by_name["database-target:cloud_run_writers"]
    assert check.ok is False
    assert "services/analytics-dashboard" in check.detail

    # A foreign service whose every revision is unattached is no writer, and
    # an oday-prod-* service's own attached revisions are expected.
    detached = _dt_responses(
        revisions=[
            *_dt_responses()["revisions"],
            _dt_revision("oday-prod-api-00001", attached=True),
            _dt_revision("analytics-dashboard-00001", attached=False),
        ]
    )
    by_name, report, _ = _dt_checks(responses=detached)
    assert by_name["database-target:cloud_run_writers"].ok is True
    assert "services/oday-prod-api" in report["cloud_run_writers"]


def _dt_unnamed_revision() -> dict[str, object]:
    revision = _dt_revision("analytics-dashboard-00001", attached=True)
    revision["metadata"].pop("labels")
    return revision


@pytest.mark.parametrize(
    ("revisions", "fragment"),
    [
        ([_dt_unnamed_revision()], "an attached Cloud Run revision does not name its service"),
        (["not-an-object"], "Cloud Run revisions readback is not a JSON list"),
        ("not-json", "Cloud Run revisions readback is not JSON"),
        (
            validator.DatabaseTargetError("database-target:readback", "gcloud run revisions list failed with exit 1"),
            "run revisions list failed",
        ),
    ],
)
def test_database_target_refuses_an_unreadable_revision_inventory(revisions: object, fragment: str) -> None:
    by_name, report, _ = _dt_checks(responses=_dt_responses(revisions=revisions))

    check = by_name["database-target:cloud_run_writers"]
    assert check.ok is False
    assert fragment in check.detail
    assert "cloud_run_writers" not in report


def test_database_target_refuses_a_running_foreign_execution_of_an_attached_snapshot() -> None:
    def execution(name: str, job: str, *, completed: bool) -> dict[str, object]:
        row: dict[str, object] = {
            "metadata": {
                "name": name,
                "labels": {"run.googleapis.com/job": job},
                "annotations": {"run.googleapis.com/cloudsql-instances": _DT_CONNECTION},
            },
            "status": {"startTime": "2026-12-01T00:00:00Z"},
        }
        if completed:
            row["status"]["completionTime"] = "2026-12-01T00:05:00Z"
        return row

    # The job's current template no longer attaches, but a running execution
    # started from the attached snapshot still holds connections.
    responses = _dt_responses(
        jobs=[*_dt_responses()["jobs"], _dt_job("manual-sql-runner", attached=False)],
        executions={
            "us-central1": [
                execution("manual-sql-runner-abc", "manual-sql-runner", completed=False),
                execution("old-report-xyz", "old-report", completed=True),
            ],
            _DT_REGION: [execution("oday-prod-worker-q1", "oday-prod-worker", completed=False)],
        },
    )
    by_name, report, _ = _dt_checks(responses=responses)

    check = by_name["database-target:cloud_run_writers"]
    assert check.ok is False
    assert "jobs/manual-sql-runner/executions/manual-sql-runner-abc" in check.detail
    assert "old-report" not in check.detail
    assert "oday-prod-worker" not in check.detail
    assert "jobs/oday-prod-worker/executions/oday-prod-worker-q1" in report["cloud_run_writers"]


@pytest.mark.parametrize(
    "users",
    [
        [{"name": "postgres"}, {"name": "oday"}, {"name": _DT_USER}, {"name": "analyst"}],
        [{"name": "postgres"}, {"name": _DT_USER}, {"name": "cloudsqlsuperuser"}],
        [{"name": "postgres"}, {"name": _DT_USER}, {"type": "BUILT_IN"}],
    ],
)
def test_database_target_refuses_an_unexpected_db_user(users: list[dict[str, str]]) -> None:
    by_name, _, _ = _dt_checks(responses=_dt_responses(users=users))

    assert by_name["database-target:identity"].ok is True
    check = by_name["database-target:db_users"]
    assert check.ok is False
    assert "unexpected instance DB users" in check.detail
    assert validator.CLOUD_SQL_BUILT_IN_DB_USERS == frozenset({"postgres"})
    # Without the permitted old user the preserved `oday` account is unexpected too.
    by_name, _, _ = _dt_checks(env=_dt_env(ODP_DATABASE_TARGET_PERMITTED_DB_USERS=""))
    assert "oday" in by_name["database-target:db_users"].detail


@pytest.mark.parametrize(
    ("field", "value", "reason"),
    [
        ("instance_create_time", "2026-07-01T00:00:00.000Z", "instance recreated (createTime differs)"),
        ("dsn_secret_version", "6", "numeric secret version drift"),
        ("database", "oday", None),
    ],
)
def test_database_target_reread_refuses_drift_from_the_earlier_readback(
    field: str, value: str, reason: str | None
) -> None:
    earlier = _dt_expected_target(**{field: value})
    by_name, _, _ = _dt_checks(expected_target=earlier)

    check = by_name["database-target:unchanged"]
    assert check.ok is False
    assert f"fields={field}" in check.detail
    if reason:
        assert reason in check.detail
    by_name, _, _ = _dt_checks(expected_target=_dt_expected_target())
    assert by_name["database-target:unchanged"].ok is True


def test_database_target_recreated_instance_changes_the_digest() -> None:
    _, report, _ = _dt_checks()
    recreated = _dt_responses(instance={**_dt_responses()["instance"], "createTime": "2026-12-01T00:00:00Z"})
    by_name, _, _ = _dt_checks(responses=recreated, expected_digest=report["database_target_digest"])

    assert by_name["database-target:identity"].ok is True
    assert by_name["database-target:expected_digest"].ok is False


def _dt_cli(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    argv: list[str],
    *,
    env: dict[str, str],
    responses: dict[str, object],
) -> tuple[int, str, _FakeManagementPlane]:
    for name, value in env.items():
        monkeypatch.setenv(name, value)
    plane = _FakeManagementPlane(responses)
    monkeypatch.setattr(validator, "_gcloud_readback", plane)
    code = validator.main(argv)
    output = capsys.readouterr()
    plane.assert_read_only()
    return code, output.out + output.err, plane


@pytest.mark.parametrize("dsn_ok", [True, False])
def test_production_preflight_cli_binds_the_target_and_never_prints_the_dsn(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    tmp_path: Path,
    dsn_ok: bool,
) -> None:
    env = {**complete_env(), **_dt_env(), "ODP_DEPLOY_ENV": "production"}
    dsn = _dt_dsn() if dsn_ok else _dt_dsn(database="oday")
    report_path = tmp_path / "preflight.json"
    code, output, _ = _dt_cli(
        monkeypatch,
        capsys,
        ["preflight", "--environment", "production", "--release-sha", EXPECTED_SHA,
         "--database-target", "--output", str(report_path)],
        env=env,
        responses=_dt_responses(dsn=dsn),
    )

    report_text = report_path.read_text(encoding="utf-8")
    report = json.loads(report_text)
    checks = {check["name"]: check for check in report["checks"]}
    assert checks["database-target:session_bridge"]["ok"] is dsn_ok
    assert report["database_target"]["database"] == _DT_DATABASE
    for text in (report_text, output):
        assert _DT_PASSWORD not in text
        assert dsn not in text
    if not dsn_ok:
        assert code == 1
        assert "fields=database" in output


def test_database_target_cli_rereads_against_the_earlier_report(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    tmp_path: Path,
) -> None:
    first = tmp_path / "first.json"
    code, _, _ = _dt_cli(
        monkeypatch, capsys, ["database-target", "--output", str(first)],
        env=_dt_env(), responses=_dt_responses(),
    )
    assert code == 0
    digest = json.loads(first.read_text(encoding="utf-8"))["database_target_digest"]

    second = tmp_path / "second.json"
    code, _, _ = _dt_cli(
        monkeypatch, capsys,
        ["database-target", "--expected-database-target-report", str(first),
         "--expected-database-target-digest", digest, "--output", str(second)],
        env=_dt_env(), responses=_dt_responses(),
    )
    assert code == 0
    assert json.loads(second.read_text(encoding="utf-8"))["database_target_digest"] == digest

    drifted = _dt_responses(secret_version={"name": f"projects/{_DT_PROJECT_NUMBER}/secrets/{_DT_SECRET}/versions/8", "state": "ENABLED"})
    code, output, _ = _dt_cli(
        monkeypatch, capsys,
        ["database-target", "--expected-database-target-report", str(first), "--output", str(second)],
        env=_dt_env(ODAY_DATABASE_URL_SECRET=f"{_DT_SECRET}:8"), responses=drifted,
    )
    assert code == 1
    assert "numeric secret version drift" in output

    # A failed or tampered earlier report never becomes the reference.
    tampered = json.loads(first.read_text(encoding="utf-8"))
    tampered["database_target"]["database"] = "oday"
    (tmp_path / "tampered.json").write_text(json.dumps(tampered), encoding="utf-8")
    code, output, plane = _dt_cli(
        monkeypatch, capsys,
        ["database-target", "--expected-database-target-report", str(tmp_path / "tampered.json")],
        env=_dt_env(), responses=_dt_responses(),
    )
    assert code == 1
    assert "does not carry a verified database_target" in output
    assert plane.calls == []


def test_gcloud_readback_is_read_only_and_never_echoes_its_output(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    log = tmp_path / "gcloud.log"
    gcloud = tmp_path / "gcloud"
    gcloud.write_text(
        "#!/bin/sh\n"
        f'printf "%s\\n" "$*" >> "{log}"\n'
        f'echo "{_DT_PASSWORD}" >&2\n'
        f'echo "{_DT_PASSWORD}"\n'
        "exit 3\n",
        encoding="utf-8",
    )
    gcloud.chmod(0o755)
    monkeypatch.setenv("PATH", f"{tmp_path}{os.pathsep}{os.environ['PATH']}")

    with pytest.raises(validator.DatabaseTargetError) as raised:
        validator._gcloud_readback(("sql", "instances", "describe", _DT_INSTANCE))
    assert _DT_PASSWORD not in str(raised.value)
    assert "failed with exit 3" in raised.value.detail
    assert raised.value.location_policy_violated_for is None
    assert log.read_text(encoding="utf-8").split() == ["sql", "instances", "describe", _DT_INSTANCE, "--quiet"]


def _location_policy_stderr(
    *,
    consumer: str = f"projects/{_DT_PROJECT_NUMBER}",
    location: str = "me-central2",
    service: str = "run.googleapis.com",
    reason: str = "LOCATION_POLICY_VIOLATED",
    domain: str = "googleapis.com",
) -> str:
    return (
        f"ERROR: (gcloud.run.services.list) [{_DT_PASSWORD}] Permission denied on 'locations/{location}'.\n"
        "Access to the region is unavailable. Please contact our sales team.\n"
        "- '@type': type.googleapis.com/google.rpc.ErrorInfo\n"
        f"  domain: {domain}\n"
        "  metadata:\n"
        f"    consumer: {consumer}\n"
        f"    location: {location}\n"
        f"    service: {service}\n"
        f"  reason: {reason}\n"
    )


def test_database_target_gcloud_readback_parses_location_policy_violation_strictly(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    stderr_file = tmp_path / "stderr.txt"
    gcloud = tmp_path / "gcloud"
    gcloud.write_text(
        "#!/bin/sh\n"
        f'cat "{stderr_file}" >&2\n'
        "exit 1\n",
        encoding="utf-8",
    )
    gcloud.chmod(0o755)
    monkeypatch.setenv("PATH", f"{tmp_path}{os.pathsep}{os.environ['PATH']}")

    stderr_file.write_text(_location_policy_stderr(), encoding="utf-8")
    with pytest.raises(validator.DatabaseTargetError) as raised:
        validator._gcloud_readback(
            ("run", "services", "list", f"--project={_DT_PROJECT}", "--region=me-central2", "--format=json")
        )
    assert _DT_PASSWORD not in str(raised.value)
    assert _DT_PASSWORD not in repr(raised.value.location_policy_violated_for)
    assert raised.value.location_policy_violated_for == (
        f"projects/{_DT_PROJECT_NUMBER}",
        "me-central2",
    )

    valid = _location_policy_stderr()
    for bad_args, bad_stderr in [
        (
            ("run", "regions", "list", f"--project={_DT_PROJECT}", "--region=me-central2", "--format=json"),
            valid,
        ),
        (
            ("secrets", "versions", "access", "1", "--region=me-central2"),
            valid,
        ),
        (
            ("run", "services", "list", f"--project={_DT_PROJECT}", "--region=me-central2", "--format=json"),
            _location_policy_stderr(reason="IAM_PERMISSION_DENIED"),
        ),
        (
            ("run", "services", "list", f"--project={_DT_PROJECT}", "--region=me-central2", "--format=json"),
            _location_policy_stderr(location="us-central1"),
        ),
        (
            ("run", "services", "list", f"--project={_DT_PROJECT}", "--region=me-central2", "--format=json"),
            _location_policy_stderr(service="sqladmin.googleapis.com"),
        ),
        (
            ("run", "services", "list", f"--project={_DT_PROJECT}", "--region=me-central2", "--format=json"),
            _location_policy_stderr(consumer=f"projects/{_DT_PASSWORD}"),
        ),
        # Duplicate / conflicting reason key (Codex static counterexample).
        (
            ("run", "services", "list", f"--project={_DT_PROJECT}", "--region=me-central2", "--format=json"),
            valid.replace(
                "  reason: LOCATION_POLICY_VIOLATED\n",
                "  reason: IAM_PERMISSION_DENIED\n  reason: LOCATION_POLICY_VIOLATED\n",
            ),
        ),
        # Duplicate metadata block merging consumer/location across two blocks.
        (
            ("run", "services", "list", f"--project={_DT_PROJECT}", "--region=me-central2", "--format=json"),
            valid.replace(
                "    location: me-central2\n",
                "  metadata:\n    location: me-central2\n",
            ),
        ),
        # Duplicate metadata key overwriting foreign consumer with target consumer.
        (
            ("run", "services", "list", f"--project={_DT_PROJECT}", "--region=me-central2", "--format=json"),
            valid.replace(
                f"    consumer: projects/{_DT_PROJECT_NUMBER}\n",
                f"    consumer: projects/999999999999\n    consumer: projects/{_DT_PROJECT_NUMBER}\n",
            ),
        ),
        # Malformed line inside ErrorInfo block.
        (
            ("run", "services", "list", f"--project={_DT_PROJECT}", "--region=me-central2", "--format=json"),
            valid.replace(
                "  domain: googleapis.com\n",
                "  domain: googleapis.com\n  malformed line without colon\n",
            ),
        ),
        # Trailing unparsed line after ErrorInfo block.
        (
            ("run", "services", "list", f"--project={_DT_PROJECT}", "--region=me-central2", "--format=json"),
            valid + "trailing unexpected output\n",
        ),
        # Two ErrorInfo entries with conflicting reasons.
        (
            ("run", "services", "list", f"--project={_DT_PROJECT}", "--region=me-central2", "--format=json"),
            _location_policy_stderr(reason="IAM_PERMISSION_DENIED")
            + valid[valid.index("- '@type':") :],
        ),
        # Unexpected extra key inside ErrorInfo or metadata.
        (
            ("run", "services", "list", f"--project={_DT_PROJECT}", "--region=me-central2", "--format=json"),
            valid + "  extra: unexpected\n",
        ),
    ]:
        stderr_file.write_text(bad_stderr, encoding="utf-8")
        with pytest.raises(validator.DatabaseTargetError) as refused:
            validator._gcloud_readback(bad_args)
        assert _DT_PASSWORD not in str(refused.value)
        assert refused.value.location_policy_violated_for is None


def test_database_target_end_to_end_raw_stderr_rejects_malformed_or_conflicting_error_info(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Exercise raw stderr -> _gcloud_readback -> database_target_checks."""

    regions = [*[{"locationId": r} for r in _DT_REGIONS], {"locationId": "me-central2"}]
    responses_path = tmp_path / "responses.json"
    responses_path.write_text(json.dumps(_dt_responses(regions=regions)), encoding="utf-8")
    blocked_stderr_path = tmp_path / "me_central2_stderr.txt"
    blocked_region_path = tmp_path / "blocked_region.txt"
    fake_script = tmp_path / "fake_gcloud_loc.py"
    fake_script.write_text(
        "from __future__ import annotations\n"
        + "\n".join(
            [
                f"_DT_READ_ONLY_LABELS = {_DT_READ_ONLY_LABELS!r}",
                inspect.getsource(_dt_read_label),
                inspect.getsource(_dt_answer),
            ]
        )
        + f"""
import json, sys
from pathlib import Path
args = [a for a in sys.argv[1:] if a != "--quiet"]
blocked_region = Path({str(blocked_region_path)!r}).read_text(encoding="utf-8").strip()
if args[:3] == ["run", "services", "list"] and f"--region={{blocked_region}}" in args:
    sys.stderr.write(Path({str(blocked_stderr_path)!r}).read_text(encoding="utf-8"))
    sys.exit(1)
responses = json.loads(Path({str(responses_path)!r}).read_text(encoding="utf-8"))
value = _dt_answer(responses, args, {_DT_REGION!r})
sys.stdout.write(value if isinstance(value, str) else json.dumps(value))
""",
        encoding="utf-8",
    )
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    (bin_dir / "gcloud").write_text(
        f'#!/bin/sh\nexec "{sys.executable}" "{fake_script}" "$@"\n', encoding="utf-8"
    )
    (bin_dir / "gcloud").chmod(0o755)
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ['PATH']}")

    # Positive control: well-formed project-level LOCATION_POLICY_VIOLATED on me-central2 passes.
    blocked_region_path.write_text("me-central2", encoding="utf-8")
    valid = _location_policy_stderr()
    blocked_stderr_path.write_text(valid, encoding="utf-8")
    checks, report = validator.database_target_checks(
        env=_dt_env(), readback=validator._gcloud_readback
    )
    by_name = {c.name: c for c in checks}
    assert all(c.ok for c in checks), by_name
    assert report["cloud_run_writers"] == [
        "jobs/oday-prod-migrate-r-aaaaaaaaaaaa",
        "jobs/oday-prod-worker",
        "services/oday-prod-api",
        "services/oday-prod-web",
    ]
    assert _DT_PASSWORD not in json.dumps(report)

    # Negative controls through raw stderr -> _gcloud_readback -> database_target_checks:
    # duplicate reason, repeated metadata, malformed line, conflicting dual ErrorInfo,
    # IAM_PERMISSION_DENIED, foreign consumer, and target-region LOCATION_POLICY_VIOLATED
    # must all fail database-target:cloud_run_writers and omit cloud_run_writers.
    for region_under_test, bad_stderr in [
        (
            "me-central2",
            valid.replace(
                "  reason: LOCATION_POLICY_VIOLATED\n",
                "  reason: IAM_PERMISSION_DENIED\n  reason: LOCATION_POLICY_VIOLATED\n",
            ),
        ),
        (
            "me-central2",
            valid.replace(
                "    location: me-central2\n",
                "  metadata:\n    location: me-central2\n",
            ),
        ),
        (
            "me-central2",
            valid.replace(
                "  domain: googleapis.com\n",
                "  domain: googleapis.com\n  unparseable garbage\n",
            ),
        ),
        (
            "me-central2",
            _location_policy_stderr(reason="IAM_PERMISSION_DENIED")
            + valid[valid.index("- '@type':") :],
        ),
        ("me-central2", _location_policy_stderr(reason="IAM_PERMISSION_DENIED")),
        ("me-central2", _location_policy_stderr(consumer="projects/999999999999")),
        (_DT_REGION, _location_policy_stderr(location=_DT_REGION)),
    ]:
        blocked_region_path.write_text(region_under_test, encoding="utf-8")
        blocked_stderr_path.write_text(bad_stderr, encoding="utf-8")
        bad_checks, bad_report = validator.database_target_checks(
            env=_dt_env(), readback=validator._gcloud_readback
        )
        bad_by_name = {c.name: c for c in bad_checks}
        assert bad_by_name["database-target:cloud_run_writers"].ok is False
        assert "cloud_run_writers" not in bad_report
        serialized = json.dumps([asdict(c) for c in bad_checks]) + json.dumps(bad_report)
        assert _DT_PASSWORD not in serialized


def test_database_target_skips_location_policy_blocked_non_target_region_only() -> None:
    regions = [*[{"locationId": r} for r in _DT_REGIONS], {"locationId": "me-central2"}]
    blocked_err = validator.DatabaseTargetError(
        "database-target:readback",
        "gcloud run services list failed with exit 1",
        location_policy_violated_for=(f"projects/{_DT_PROJECT_NUMBER}", "me-central2"),
    )
    responses = _dt_responses(
        regions=regions,
        services={
            _DT_REGION: _dt_responses()["services"],
            "me-central2": blocked_err,
        },
    )
    by_name, report, plane = _dt_checks(responses=responses)
    assert all(check.ok for check in by_name.values()), by_name
    assert report["cloud_run_writers"] == [
        "jobs/oday-prod-migrate-r-aaaaaaaaaaaa",
        "jobs/oday-prod-worker",
        "services/oday-prod-api",
        "services/oday-prod-web",
    ]
    # Once run services list proves me-central2 is location-policy blocked, no
    # further regional calls need to hit it; accessible regions are still checked.
    assert (
        "run", "services", "list", f"--project={_DT_PROJECT}", "--region=me-central2", "--format=json"
    ) in plane.calls
    assert (
        "run", "jobs", "list", f"--project={_DT_PROJECT}", "--region=me-central2", "--format=json"
    ) not in plane.calls

    # Foreign writers in accessible regions are still caught alongside a blocked region.
    with_foreign = _dt_responses(
        regions=regions,
        services={
            _DT_REGION: _dt_responses()["services"],
            "us-central1": [_dt_service("analytics-dashboard")],
            "me-central2": blocked_err,
        },
    )
    by_name_foreign, _, _ = _dt_checks(responses=with_foreign)
    assert by_name_foreign["database-target:cloud_run_writers"].ok is False
    assert "services/analytics-dashboard" in by_name_foreign["database-target:cloud_run_writers"].detail

    # Target region, wrong consumer, wrong location, plain exit-1, or mid-region
    # failure after services list succeeded must all fail closed.
    for bad_responses in [
        _dt_responses(
            services={
                _DT_REGION: validator.DatabaseTargetError(
                    "database-target:readback",
                    "gcloud run services list failed with exit 1",
                    location_policy_violated_for=(f"projects/{_DT_PROJECT_NUMBER}", _DT_REGION),
                )
            }
        ),
        _dt_responses(
            regions=regions,
            services={
                _DT_REGION: _dt_responses()["services"],
                "me-central2": validator.DatabaseTargetError(
                    "database-target:readback",
                    "gcloud run services list failed with exit 1",
                    location_policy_violated_for=("projects/999999999999", "me-central2"),
                ),
            },
        ),
        _dt_responses(
            regions=regions,
            services={
                _DT_REGION: _dt_responses()["services"],
                "me-central2": validator.DatabaseTargetError(
                    "database-target:readback",
                    "gcloud run services list failed with exit 1",
                ),
            },
        ),
        _dt_responses(
            regions=regions,
            jobs={
                _DT_REGION: _dt_responses()["jobs"],
                "me-central2": validator.DatabaseTargetError(
                    "database-target:readback",
                    "gcloud run jobs list failed with exit 1",
                    location_policy_violated_for=(f"projects/{_DT_PROJECT_NUMBER}", "me-central2"),
                ),
            },
        ),
    ]:
        failed_by_name, failed_report, _ = _dt_checks(responses=bad_responses)
        assert failed_by_name["database-target:cloud_run_writers"].ok is False
        assert "cloud_run_writers" not in failed_report


# The deploy script: the same target check runs in the preflight, before the
# migration executes and before the traffic switch; the runtime receives the
# verified database/user, not a second configuration source.


def test_deploy_script_rereads_the_database_target_before_migration_and_traffic_switch() -> None:
    text = DEPLOY_SCRIPT.read_text(encoding="utf-8")

    preflight = text.index("validate_cloud_run_live_deployment.py preflight")
    assert '"${DATABASE_TARGET_ARGS[@]}"' in text[preflight : preflight + 300]
    assert text.index("DATABASE_TARGET_ARGS=(--database-target)") < preflight
    gate = text.index("run_migration_compatibility_gate() {")
    body = text[gate : text.index("\n}\n", gate)]
    assert body.index("verify_database_target before-migration") < body.index(
        'execute_job "migration" "${MIGRATION_CANDIDATE_JOB}"'
    )
    switch = text.index("verify_database_target before-traffic-switch")
    assert text.rindex("run_migration_compatibility_gate") < switch
    assert switch < text.index('upsert_scheduler_trigger \\\n  "${SCHEDULER_SCHEDULE_NAME}"')
    assert switch < text.index('promote_service_traffic "${API_SERVICE}"')
    assert switch < text.index('promote_service_traffic "${WEB_SERVICE}"')
    assert "validate_cloud_run_live_deployment.py database-target" in text
    # The runtime values come from the verified preflight report only.
    assert text.count("ODAY_EXPECTED_DATABASE") == 1
    assert text.count("ODAY_EXPECTED_DB_USER") == 1
    assert 'payload["ODAY_EXPECTED_DATABASE"] = target["database"]' in text
    assert 'payload["ODAY_EXPECTED_DB_USER"] = target["db_user"]' in text
    assert "${ODAY_EXPECTED_DATABASE" not in text
    assert "${ODP_DATABASE_TARGET_DATABASE" not in text


_DT_FAKE_GCLOUD = (
    "from __future__ import annotations\n"
    + "\n".join(
        [
            f"_DT_READ_ONLY_LABELS = {_DT_READ_ONLY_LABELS!r}",
            inspect.getsource(_dt_read_label),
            inspect.getsource(_dt_answer),
        ]
    )
) + r'''
import json, os, shutil, sys
from pathlib import Path
args = sys.argv[1:]
with open(os.environ["DT_GCLOUD_LOG"], "a", encoding="utf-8") as log:
    log.write(json.dumps(args) + "\n")
responses = json.loads(Path(os.environ["DT_GCLOUD_RESPONSES"]).read_text(encoding="utf-8"))
if _dt_read_label(args) is None:
    # The first mutation-adjacent call: keep the runtime env files the script
    # wrote so the test can read them after its cleanup trap.
    capture = Path(os.environ["DT_CAPTURE"])
    capture.mkdir(exist_ok=True)
    for path in Path(os.environ["TMPDIR"]).glob("tmp.*"):
        if path.is_file():
            shutil.copy(path, capture / path.name)
    print("DT_FAKE_GCLOUD_STOP " + " ".join(args[:3]), file=sys.stderr)
    sys.exit(97)
value = _dt_answer(responses, args, os.environ["GCP_REGION"])
sys.stdout.write(value if isinstance(value, str) else json.dumps(value))
'''


def _run_production_deploy_with_fake_cloud(
    tmp_path: Path, responses: dict[str, object], **extra: str
) -> tuple[subprocess.CompletedProcess[str], list[list[str]], Path]:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    script = tmp_path / "fake_gcloud.py"
    script.write_text(_DT_FAKE_GCLOUD, encoding="utf-8")
    (bin_dir / "gcloud").write_text(f'#!/bin/sh\nexec "{sys.executable}" "{script}" "$@"\n', encoding="utf-8")
    (bin_dir / "uv").write_text(
        "#!/bin/sh\n"
        'if [ "${1:-}" = "run" ]; then\n'
        "  shift\n"
        "  while [ $# -gt 0 ]; do\n"
        '    case "$1" in\n'
        "      --frozen|--no-sync|python) shift ;;\n"
        "      *) break ;;\n"
        "    esac\n"
        "  done\n"
        "fi\n"
        f'exec "{sys.executable}" "$@"\n',
        encoding="utf-8",
    )
    (bin_dir / "docker").write_text(
        f'#!/bin/sh\necho "DOCKER_INVOKED $*" >> "{tmp_path / "docker.log"}"\nexit 97\n', encoding="utf-8"
    )
    for name in ("gcloud", "uv", "docker"):
        (bin_dir / name).chmod(0o755)
    responses_path = tmp_path / "responses.json"
    responses_path.write_text(json.dumps(responses), encoding="utf-8")
    tmpdir = tmp_path / "tmp"
    tmpdir.mkdir()
    log = tmp_path / "gcloud.log"
    repo = f"{_DT_REGION}-docker.pkg.dev/{_DT_PROJECT}/oday-prod"
    env = {
        **complete_env(),
        **_dt_env(),
        **_production_origins(),
        **_direct_vpc_sources_off_env(),
        "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}",
        "TMPDIR": str(tmpdir),
        "DT_GCLOUD_LOG": str(log),
        "DT_GCLOUD_RESPONSES": str(responses_path),
        "DT_CAPTURE": str(tmp_path / "capture"),
        "ODP_DEPLOY_ENV": "production",
        "GCP_AR_REPO": "oday-prod",
        "API_SERVICE": "oday-prod-api",
        "WEB_SERVICE": "oday-prod-web",
        "MIGRATION_JOB": "oday-prod-migrate",
        "WORKER_JOB": "oday-prod-worker",
        "SCHEDULER_JOB": "oday-prod-scheduler",
        "WORKER_SCHEDULE_NAME": "oday-prod-worker-trigger",
        "SCHEDULER_SCHEDULE_NAME": "oday-prod-scheduler-trigger",
        "ODP_CLOUD_SCHEDULER_SERVICE_ACCOUNT": "scheduler@example.test",
        "ODP_OPERATOR_SMOKE_SERVICE_ACCOUNT": "smoke@example.test",
        "ODP_WORKER_CRON": "*/5 * * * *",
        "ODP_SCHEDULER_CRON": "0 * * * *",
        "ODP_SCHEDULER_TIME_ZONE": "Asia/Taipei",
        "ODP_AUDIT_WORM_SINK_URI": "gs://oday-prod-audit-worm/records",
        "ODP_AUDIT_WORM_WRITER_SERVICE_ACCOUNT": "audit-writer@odayplus-prod-20260826.iam.gserviceaccount.com",
        "ODP_AUDIT_WORM_RECOVERY_SERVICE_ACCOUNT": "audit-recovery@odayplus-prod-20260826.iam.gserviceaccount.com",
        "ODP_DEPLOY_BY_DIGEST": "true",
        "API_IMAGE": f"{repo}/api@sha256:{'1' * 64}",
        "WEB_IMAGE": f"{repo}/web@sha256:{'2' * 64}",
        "WORKER_IMAGE": f"{repo}/worker@sha256:{'3' * 64}",
        "SCHEDULER_IMAGE": f"{repo}/scheduler@sha256:{'4' * 64}",
        "PREFLIGHT_REPORT": str(tmp_path / "preflight.json"),
        "JOB_REPORT_DIR": str(tmp_path / "job-reports"),
        "DATABASE_TARGET_REPORT_DIR": str(tmp_path / "database-target"),
    }
    env.update(extra)
    result = subprocess.run(
        ["/bin/bash", str(DEPLOY_SCRIPT)],
        cwd=ROOT,
        env={**os.environ, **env},
        check=False,
        capture_output=True,
        text=True,
    )
    calls = [json.loads(line) for line in log.read_text(encoding="utf-8").splitlines()] if log.exists() else []
    return result, calls, tmp_path


def _dt_is_read_only(call: list[str]) -> bool:
    return _dt_read_label(call) is not None


@pytest.mark.parametrize(
    ("responses", "extra", "failed_check"),
    [
        (_dt_responses(dsn=_dt_dsn(database="oday")), {}, "database-target:session_bridge"),
        (_dt_responses(dsn=_dt_dsn(user="oday")), {}, "database-target:session_bridge"),
        (_dt_responses(jobs=[_dt_job("manual-sql-runner")]), {}, "database-target:cloud_run_writers"),
        *(
            pytest.param(shape.values[0], {}, "database-target:cloud_run_writers", id=f"preflight-{shape.id}")
            for shape in _DT_ATTACHED_OLD_REVISION_SHAPES[2:]
        ),
        (_dt_responses(users=[{"name": _DT_USER}, {"name": "analyst"}]), {}, "database-target:db_users"),
        (_dt_responses(secret_version={"name": f"projects/{_DT_PROJECT_NUMBER}/secrets/{_DT_SECRET}/versions/{_DT_VERSION}", "state": "DISABLED"}), {}, "database-target:identity"),
        (_dt_responses(), {"ODAY_DATABASE_URL_SECRET": f"{_DT_SECRET}:latest"}, "database-target:config"),
        (_dt_responses(), {"ODP_EXPECTED_DATABASE_TARGET_DIGEST": "0" * 64}, "database-target:expected_digest"),
    ],
)
def test_production_deploy_refuses_a_bad_database_target_before_any_mutation(
    tmp_path: Path, responses: dict[str, object], extra: dict[str, str], failed_check: str
) -> None:
    result, calls, root = _run_production_deploy_with_fake_cloud(tmp_path, responses, **extra)

    assert result.returncode == 1, result.stderr
    report = json.loads((root / "preflight.json").read_text(encoding="utf-8"))
    failed = {check["name"] for check in report["checks"] if not check["ok"]}
    assert failed_check in failed, failed
    # Mutation spy: only read-only management-plane calls, no build, backup,
    # migration Job, service deploy or traffic change was attempted.
    # (A refused configuration is caught before even the first readback.)
    assert all(_dt_is_read_only(call) for call in calls), calls
    assert bool(calls) is (failed_check != "database-target:config")
    assert not (root / "docker.log").exists()
    assert "DT_FAKE_GCLOUD_STOP" not in result.stderr
    for text in (result.stdout, result.stderr, json.dumps(report)):
        assert _DT_PASSWORD not in text


_DT_TRAFFIC_SWITCH_GUARD = (
    'if [ "${ODP_DEPLOY_ENV}" = "production" ]; then\n'
    "  verify_database_target before-traffic-switch\n"
    "fi\n"
)


def _run_database_target_reread(
    tmp_path: Path, stage: str, responses: dict[str, object]
) -> tuple[subprocess.CompletedProcess[str], list[str], list[list[str]]]:
    """Run the deploy script's own reread guard for one stage against a fake
    management plane, with spies standing in for the mutation that follows."""

    checks, report = validator.database_target_checks(
        env=_dt_env(), readback=_FakeManagementPlane(_dt_responses())
    )
    assert all(check.ok for check in checks)
    preflight = tmp_path / "preflight.json"
    preflight.write_text(json.dumps({**report, "ok": True}), encoding="utf-8")
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    fake = tmp_path / "fake_gcloud.py"
    fake.write_text(_DT_FAKE_GCLOUD, encoding="utf-8")
    (bin_dir / "gcloud").write_text(f'#!/bin/sh\nexec "{sys.executable}" "{fake}" "$@"\n', encoding="utf-8")
    (bin_dir / "gcloud").chmod(0o755)
    responses_path = tmp_path / "responses.json"
    responses_path.write_text(json.dumps(responses), encoding="utf-8")
    spy = tmp_path / "mutations.log"
    log = tmp_path / "gcloud.log"
    (tmp_path / "tmp").mkdir()

    text = DEPLOY_SCRIPT.read_text(encoding="utf-8")
    assert text.count(_DT_TRAFFIC_SWITCH_GUARD) == 1
    if stage == "before-migration":
        body = _extract_shell_function(text, "run_migration_compatibility_gate")
        body += "run_migration_compatibility_gate\n"
    else:
        body = _DT_TRAFFIC_SWITCH_GUARD + 'upsert_scheduler_trigger "oday-prod-scheduler-trigger"\n'
        body += 'promote_service_traffic "oday-prod-api"\n'
    harness = tmp_path / "harness.sh"
    harness.write_text(
        "set -euo pipefail\n"
        f'PREFLIGHT_REPORT="{preflight}"\n'
        f'DATABASE_TARGET_REPORT_DIR="{tmp_path / "database-target"}"\n'
        'MIGRATION_CANDIDATE_JOB="oday-prod-migrate-r-aaaaaaaaaaaa"\n'
        'OLD_API_URL=""\nOLD_WEB_URL=""\n'
        "run_locked_python() {\n"
        '  if [ "${2:-}" = "database-target" ]; then\n'
        f'    "{sys.executable}" "$@"\n'
        "  else\n"
        f'    echo "MUTATION run_locked_python $*" >> "{spy}"\n'
        "  fi\n"
        "}\n"
        f'execute_job() {{ echo "MUTATION execute_job $*" >> "{spy}"; }}\n'
        f'upsert_scheduler_trigger() {{ echo "MUTATION upsert_scheduler_trigger $*" >> "{spy}"; }}\n'
        f'promote_service_traffic() {{ echo "MUTATION promote_service_traffic $*" >> "{spy}"; }}\n'
        + _extract_shell_function(text, "verify_database_target")
        + body,
        encoding="utf-8",
    )
    result = subprocess.run(
        ["/bin/bash", str(harness)],
        cwd=ROOT,
        env={
            **os.environ,
            **_dt_env(),
            "ODP_DEPLOY_ENV": "production",
            "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}",
            "TMPDIR": str(tmp_path / "tmp"),
            "DT_GCLOUD_LOG": str(log),
            "DT_GCLOUD_RESPONSES": str(responses_path),
            "DT_CAPTURE": str(tmp_path / "capture"),
        },
        check=False,
        capture_output=True,
        text=True,
    )
    mutations = spy.read_text(encoding="utf-8").splitlines() if spy.exists() else []
    calls = [json.loads(line) for line in log.read_text(encoding="utf-8").splitlines()] if log.exists() else []
    return result, mutations, calls


def _dt_cross_region_writer() -> dict[str, object]:
    return _dt_responses(
        services={"asia-east1": _dt_responses()["services"], "europe-west1": [_dt_service("analytics-dashboard")]}
    )


@pytest.mark.parametrize("stage", ["before-migration", "before-traffic-switch"])
@pytest.mark.parametrize(
    ("responses", "fragment"),
    [
        pytest.param(_dt_cross_region_writer(), "services/analytics-dashboard", id="cross-region-writer"),
        *(
            pytest.param(shape.values[0], "services/analytics-dashboard", id=shape.id)
            for shape in _DT_ATTACHED_OLD_REVISION_SHAPES
        ),
        pytest.param(
            _dt_responses(regions=[{"locationId": "us-central1"}]), "omits the target region", id="incomplete-regions"
        ),
    ],
)
def test_deploy_reread_refuses_a_new_writer_before_migration_and_traffic_switch(
    tmp_path: Path, stage: str, responses: dict[str, object], fragment: str
) -> None:
    result, mutations, calls = _run_database_target_reread(tmp_path, stage, responses)

    assert result.returncode == 1, result.stderr
    assert "database-target:cloud_run_writers" in result.stdout
    assert fragment in result.stdout
    # Mutation spy: the migration Job / scheduler / traffic change never ran,
    # and the reread itself only read the management plane.
    assert mutations == []
    assert calls and all(_dt_is_read_only(call) for call in calls), calls
    stage_report = json.loads((tmp_path / "database-target" / f"{stage}.json").read_text(encoding="utf-8"))
    assert stage_report["ok"] is False
    for text in (result.stdout, result.stderr, json.dumps(stage_report)):
        assert _DT_PASSWORD not in text


@pytest.mark.parametrize("stage", ["before-migration", "before-traffic-switch"])
def test_deploy_reread_lets_an_unchanged_target_reach_the_mutation(tmp_path: Path, stage: str) -> None:
    result, mutations, _ = _run_database_target_reread(tmp_path, stage, _dt_responses())

    stage_report = json.loads((tmp_path / "database-target" / f"{stage}.json").read_text(encoding="utf-8"))
    assert stage_report["ok"] is True, result.stdout + result.stderr
    first = mutations[0] if mutations else ""
    assert first.startswith(
        "MUTATION execute_job migration" if stage == "before-migration" else "MUTATION upsert_scheduler_trigger"
    ), (mutations, result.stdout, result.stderr)


def test_production_deploy_forwards_the_verified_target_to_the_runtime_env(tmp_path: Path) -> None:
    _, report_probe, _ = _dt_checks()
    result, calls, root = _run_production_deploy_with_fake_cloud(
        tmp_path,
        _dt_responses(),
        ODP_EXPECTED_DATABASE_TARGET_DIGEST=report_probe["database_target_digest"],
    )

    # The fake stops the deploy at its first non-readback gcloud call.
    assert result.returncode == 97, result.stderr
    assert "DT_FAKE_GCLOUD_STOP" in result.stderr
    report = json.loads((root / "preflight.json").read_text(encoding="utf-8"))
    assert report["ok"] is True, [c for c in report["checks"] if not c["ok"]]
    assert report["database_target_digest"] == report_probe["database_target_digest"]
    assert all(_dt_is_read_only(call) for call in calls[:-1])
    runtime_envs = [
        json.loads(path.read_text(encoding="utf-8"))
        for path in (root / "capture").glob("tmp.*")
        if path.read_text(encoding="utf-8").startswith("{")
    ]
    api_env = [env for env in runtime_envs if "ODAY_RELEASE_SHA" in env]
    assert len(api_env) == 1
    assert api_env[0]["ODAY_EXPECTED_DATABASE"] == _DT_DATABASE
    assert api_env[0]["ODAY_EXPECTED_DB_USER"] == _DT_USER
    assert _DT_PASSWORD not in json.dumps(api_env[0])
    assert _DT_PASSWORD not in result.stdout + result.stderr


def test_non_production_deploy_projects_no_expected_database(tmp_path: Path) -> None:
    result, calls, root = _run_production_deploy_with_fake_cloud(
        tmp_path, _dt_responses(), ODP_DEPLOY_ENV="dev"
    )

    assert "DT_FAKE_GCLOUD_STOP" in result.stderr, result.stderr
    # Dev keeps its existing preflight: no database_target readback at all.
    assert not any(_dt_is_read_only(call) for call in calls)
    report = json.loads((root / "preflight.json").read_text(encoding="utf-8"))
    assert "database_target" not in report
    runtime_envs = [
        json.loads(path.read_text(encoding="utf-8"))
        for path in (root / "capture").glob("tmp.*")
        if path.read_text(encoding="utf-8").startswith("{")
    ]
    api_env = [env for env in runtime_envs if "ODAY_RELEASE_SHA" in env]
    assert len(api_env) == 1
    assert "ODAY_EXPECTED_DATABASE" not in api_env[0]
    assert "ODAY_EXPECTED_DB_USER" not in api_env[0]


# --------------------------------------------------------------------------
# Published data product binding (ODP-EMGI-DATA-PLATFORM-TRANSPORT-261221)
#
# The API reads the data platform's publication store from
# ODAY_PUBLISHED_PRODUCTS_ROOT. The release entrypoint has to carry that value
# to the API and mount the store there read-only, or the deployed API stays at
# MARKET_INTELLIGENCE_PRODUCTION_BINDING_REQUIRED however the platform publishes.
# --------------------------------------------------------------------------

_PUBLISHED_PRODUCTS = {
    "ODAY_PUBLISHED_PRODUCTS_BUCKET": "platform-publications",
    "ODAY_PUBLISHED_PRODUCTS_PREFIX": "emgi/published",
    "ODAY_PUBLISHED_PRODUCTS_ROOT": "/mnt/publications",
}
_NO_PUBLISHED_PRODUCTS = dict.fromkeys(_PUBLISHED_PRODUCTS, "")
_PUBLISHED_PRODUCTS_CHECK = "config:published_products_binding"

# Records the API service the way `gcloud run deploy` does: the environment file
# replaces the runtime environment, volumes and mounts carry over from the
# previous revision unless cleared, and clearing happens before adding.
_PUBLISHED_PRODUCTS_FAKE_GCLOUD = r'''
import json, os, sys
from pathlib import Path
state = Path(os.environ["FAKE_SERVICE"])
args = sys.argv[1:]
def flags(name):
    return [a.split("=", 1)[1] for a in args if a.startswith(name + "=")]
def fields(value):
    return dict(item.split("=", 1) for item in value.split(","))
service = json.loads(state.read_text())
if args[:3] == ["run", "services", "describe"]:
    print(service["metadata"]["name"] if flags("--format") != ["json"] else json.dumps(service))
elif args[:2] == ["run", "deploy"]:
    spec = service["spec"]["template"]["spec"]
    container = spec["containers"][0]
    runtime = json.loads(Path(flags("--env-vars-file")[0]).read_text())
    container["env"] = [{"name": k, "value": v} for k, v in runtime.items()]
    if "--clear-volume-mounts" in args:
        container["volumeMounts"] = []
    if "--clear-volumes" in args:
        spec["volumes"] = []
    for volume in map(fields, flags("--add-volume")):
        assert volume["type"] == "cloud-storage"
        csi = {"driver": "gcsfuse.run.googleapis.com",
               "volumeAttributes": {"bucketName": volume["bucket"],
                                    "mountOptions": volume.get("mount-options", "")}}
        if volume.get("readonly") == "true" and not os.environ.get("FAKE_DROPS_READ_ONLY"):
            csi["readOnly"] = True
        spec["volumes"].append({"name": volume["name"], "csi": csi})
    for mount in map(fields, flags("--add-volume-mount")):
        container["volumeMounts"].append({"name": mount["volume"], "mountPath": mount["mount-path"]})
    revision = service["metadata"]["name"] + "-" + flags("--revision-suffix")[0]
    service["status"]["traffic"].append(
        {"revisionName": revision, "tag": flags("--tag")[0], "url": "https://candidate.example.test"})
    state.write_text(json.dumps(service))
else:
    sys.exit("unexpected gcloud command: " + " ".join(args))
'''


def _api_service(**binding: object) -> dict[str, object]:
    """A deployed API service, by default with nothing mounted."""
    return {
        "metadata": {"name": "oday-api"},
        "spec": {
            "template": {
                "spec": {
                    "containers": [{"env": [], "volumeMounts": binding.get("mounts", [])}],
                    "volumes": binding.get("volumes", []),
                }
            }
        },
        "status": {
            "url": "https://service.example.test",
            "traffic": [{"revisionName": "oday-api-previous", "percent": 100}],
        },
    }


def _published_volume(name: str = "published-products", **csi: object) -> dict[str, object]:
    return {
        "name": name,
        "csi": {
            "driver": "gcsfuse.run.googleapis.com",
            "readOnly": True,
            "volumeAttributes": {
                "bucketName": "platform-publications",
                "mountOptions": "metadata-cache-ttl-secs=0",
            },
            **csi,
        },
    }


def _deploy_api_with_published_products(
    tmp_path: Path,
    binding: dict[str, str],
    *,
    previous: dict[str, object] | None = None,
    **extra: str,
) -> tuple[subprocess.CompletedProcess[str], dict[str, object]]:
    """Run the entrypoint's own API environment and API deploy steps."""
    text = DEPLOY_SCRIPT.read_text(encoding="utf-8")

    def segment(start_marker: str, end_marker: str) -> str:
        start = text.index(start_marker)
        return text[start : text.index(end_marker, start)]

    # Absent from a script that never mounts the store.
    mount_args = (
        segment("API_PUBLISHED_PRODUCTS_ARGS=()", "OLD_API_URL=")
        if "API_PUBLISHED_PRODUCTS_ARGS=()" in text
        else ""
    )
    steps = (
        segment('ODP_DATABASE_TARGET_REPORT="${DATABASE_TARGET_SOURCE}"', "gcloud auth configure-docker")
        + mount_args
        + segment(
            'echo "Deploying immutable API candidate',
            'echo "Deploying immutable scheduler candidate',
        )
    )
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    fake = tmp_path / "fake_gcloud.py"
    fake.write_text(_PUBLISHED_PRODUCTS_FAKE_GCLOUD, encoding="utf-8")
    (bin_dir / "gcloud").write_text(f'#!/bin/sh\nexec "{sys.executable}" "{fake}" "$@"\n')
    (bin_dir / "gcloud").chmod(0o755)
    service, snapshot = tmp_path / "service.json", tmp_path / "snapshot.json"
    for path in (service, snapshot):
        path.write_text(json.dumps(previous or _api_service()), encoding="utf-8")
    harness = f"""set -euo pipefail
source "{TRAFFIC_SHELL_HELPER}"
run_locked_python() {{ "{sys.executable}" "$@"; }}
prepare_private_api_transport() {{ :; }}
CLOUD_RUN_NETWORK_ARGS=() PROD_API_AUDIENCE_ARGS=() PROD_API_EXTRA_INVOKERS=() PROD_INGRESS_ARGS=()
DATABASE_TARGET_SOURCE=""
"""
    result = subprocess.run(
        ["bash", "-c", harness + steps + '\necho "API_STEP_PASSED"\n'],
        cwd=ROOT,
        env={
            **os.environ,
            **complete_env(),
            **binding,
            "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}",
            "FAKE_SERVICE": str(service),
            "API_TRAFFIC_SNAPSHOT": str(snapshot),
            "API_ENV_FILE": str(tmp_path / "api-env.json"),
            "API_CANDIDATE_DESCRIPTION": str(tmp_path / "candidate.json"),
            "API_SERVICE": "oday-api",
            "API_IMAGE": "registry/api@sha256:" + "a" * 64,
            "API_SERVICE_SECRET_BINDINGS": "ODAY_DATABASE_URL=db-url:latest",
            "REVISION_SUFFIX": "aaaaaaaaaaaa-r1-a1",
            "API_REVISION_TAG": "candidate-aaaaaaaaaaaaaaaa",
            **extra,
        },
        check=False,
        capture_output=True,
        text=True,
    )
    return result, json.loads(service.read_text(encoding="utf-8"))


def _api_runtime(service: dict[str, object]) -> tuple[dict[str, str], list, list]:
    spec = service["spec"]["template"]["spec"]
    container = spec["containers"][0]
    env = {item["name"]: item["value"] for item in container["env"]}
    return env, container["volumeMounts"], spec["volumes"]


def test_published_products_binding_reaches_the_api_as_a_read_only_mount(tmp_path: Path) -> None:
    from modules.external_data.infrastructure.published_product_store import (
        PublishedProductStoreTransport,
    )

    result, service = _deploy_api_with_published_products(tmp_path, _PUBLISHED_PRODUCTS)

    assert result.returncode == 0, result.stdout + result.stderr
    assert "API_STEP_PASSED" in result.stdout
    env, mounts, volumes = _api_runtime(service)
    # What the deployed API itself resolves from its environment is the mount.
    transport = PublishedProductStoreTransport.from_environment(env)
    assert transport is not None, "the deployed API has no publication root"
    assert transport.store_dir == Path("/mnt/publications/emgi/published")
    assert [mount["mountPath"] for mount in mounts] == ["/mnt/publications"]
    assert [volume["name"] for volume in volumes] == [mounts[0]["name"]]
    assert volumes[0]["csi"]["readOnly"] is True
    assert volumes[0]["csi"]["volumeAttributes"] == {
        "bucketName": "platform-publications",
        "mountOptions": "metadata-cache-ttl-secs=0",
    }
    assert "ODAY_PUBLISHED_PRODUCTS_BUCKET" not in env


def test_unset_published_products_binding_leaves_the_api_unbound(tmp_path: Path) -> None:
    from modules.external_data.infrastructure.published_product_store import (
        PublishedProductStoreTransport,
    )

    result, service = _deploy_api_with_published_products(tmp_path, _NO_PUBLISHED_PRODUCTS)

    assert result.returncode == 0, result.stdout + result.stderr
    env, mounts, volumes = _api_runtime(service)
    assert PublishedProductStoreTransport.from_environment(env) is None
    assert mounts == volumes == []


@pytest.mark.parametrize("binding", [_PUBLISHED_PRODUCTS, _NO_PUBLISHED_PRODUCTS])
def test_published_products_mount_does_not_outlive_its_configuration(
    tmp_path: Path, binding: dict[str, str]
) -> None:
    previous = _api_service(
        mounts=[{"name": "published-products", "mountPath": "/mnt/old"}],
        volumes=[_published_volume(volumeAttributes={"bucketName": "old-publications"})],
    )

    result, service = _deploy_api_with_published_products(tmp_path, binding, previous=previous)

    assert result.returncode == 0, result.stdout + result.stderr
    _, mounts, volumes = _api_runtime(service)
    root = binding["ODAY_PUBLISHED_PRODUCTS_ROOT"]
    assert [mount["mountPath"] for mount in mounts] == ([root] if root else [])
    assert len(volumes) == len(mounts)
    assert "old-publications" not in json.dumps(volumes)


def test_release_stops_when_cloud_run_records_a_writable_published_products_mount(
    tmp_path: Path,
) -> None:
    result, _ = _deploy_api_with_published_products(
        tmp_path, _PUBLISHED_PRODUCTS, FAKE_DROPS_READ_ONLY="1"
    )

    assert result.returncode == 1
    assert "API_STEP_PASSED" not in result.stdout
    assert "published-products:read_only" in result.stdout


def _partial_published_products(name: str, *, others_set: bool) -> dict[str, str]:
    if others_set:
        return {**_PUBLISHED_PRODUCTS, name: ""}
    return {**_NO_PUBLISHED_PRODUCTS, name: _PUBLISHED_PRODUCTS[name]}


@pytest.mark.parametrize("name", sorted(_PUBLISHED_PRODUCTS))
@pytest.mark.parametrize("others_set", [True, False], ids=["one-missing", "only-one-set"])
def test_preflight_names_what_a_partial_published_products_binding_lacks(
    name: str, others_set: bool
) -> None:
    binding = _partial_published_products(name, others_set=others_set)
    check = validator.published_products_config_check(binding)

    assert check.ok is False
    absent = [key for key, value in binding.items() if not value]
    assert check.detail == "partially configured; missing " + ", ".join(absent)


def test_release_entrypoint_refuses_a_partial_published_products_binding(tmp_path: Path) -> None:
    missing = "ODAY_PUBLISHED_PRODUCTS_BUCKET"
    result, calls, root = _run_production_deploy_with_fake_cloud(
        tmp_path,
        _dt_responses(),
        ODP_DEPLOY_ENV="dev",
        **_partial_published_products(missing, others_set=True),
    )

    assert result.returncode == 1, result.stderr
    assert calls == [], "refused before any gcloud call"
    report = json.loads((root / "preflight.json").read_text(encoding="utf-8"))
    failed = {check["name"]: check["detail"] for check in report["checks"] if not check["ok"]}
    assert failed == {_PUBLISHED_PRODUCTS_CHECK: f"partially configured; missing {missing}"}


@pytest.mark.parametrize("binding", [_PUBLISHED_PRODUCTS, _NO_PUBLISHED_PRODUCTS])
def test_release_entrypoint_admits_a_whole_or_absent_published_products_binding(
    tmp_path: Path, binding: dict[str, str]
) -> None:
    result, _, root = _run_production_deploy_with_fake_cloud(
        tmp_path, _dt_responses(), ODP_DEPLOY_ENV="dev", **binding
    )

    assert "DT_FAKE_GCLOUD_STOP" in result.stderr, result.stdout + result.stderr
    report = json.loads((root / "preflight.json").read_text(encoding="utf-8"))
    checks = {check["name"]: check for check in report["checks"]}
    assert checks[_PUBLISHED_PRODUCTS_CHECK]["ok"] is True


@pytest.mark.parametrize(
    ("name", "value"),
    [
        ("ODAY_PUBLISHED_PRODUCTS_BUCKET", "gs://platform-publications"),
        ("ODAY_PUBLISHED_PRODUCTS_BUCKET", "platform-publications,readonly=false"),
        ("ODAY_PUBLISHED_PRODUCTS_BUCKET", " "),
        ("ODAY_PUBLISHED_PRODUCTS_BUCKET", "changeme"),
        ("ODAY_PUBLISHED_PRODUCTS_PREFIX", "/emgi"),
        ("ODAY_PUBLISHED_PRODUCTS_PREFIX", "emgi/../other"),
        ("ODAY_PUBLISHED_PRODUCTS_ROOT", "mnt/publications"),
        ("ODAY_PUBLISHED_PRODUCTS_ROOT", "/"),
        ("ODAY_PUBLISHED_PRODUCTS_ROOT", "/mnt/publications/"),
        ("ODAY_PUBLISHED_PRODUCTS_ROOT", "/mnt/../proc"),
        ("ODAY_PUBLISHED_PRODUCTS_ROOT", "/proc/publications"),
        ("ODAY_PUBLISHED_PRODUCTS_ROOT", "/app"),
    ],
)
def test_preflight_names_an_unusable_published_products_value(name: str, value: str) -> None:
    check = validator.published_products_config_check({**_PUBLISHED_PRODUCTS, name: value})

    assert check.ok is False
    assert check.detail.startswith(f"unusable {name};")


def _bound_api_service() -> dict[str, object]:
    service = _api_service(
        mounts=[{"name": "published-products", "mountPath": "/mnt/publications"}],
        volumes=[_published_volume()],
    )
    service["spec"]["template"]["spec"]["containers"][0]["env"] = [
        {"name": name, "value": _PUBLISHED_PRODUCTS[name]}
        for name in ("ODAY_PUBLISHED_PRODUCTS_ROOT", "ODAY_PUBLISHED_PRODUCTS_PREFIX")
    ]
    return service


def _published_products_failures(
    service: dict[str, object], binding: dict[str, str] = _PUBLISHED_PRODUCTS
) -> list[str]:
    checks = validator.published_products_binding_checks(env=binding, service_description=service)
    return [check.name for check in checks if not check.ok]


def test_deployment_validator_accepts_the_requested_published_products_binding() -> None:
    assert _published_products_failures(_bound_api_service()) == []
    assert _published_products_failures(_api_service(), _NO_PUBLISHED_PRODUCTS) == []


@pytest.mark.parametrize(
    ("change", "failure"),
    [
        (lambda s, c: s["volumes"][0]["csi"].pop("readOnly"), "read_only"),
        (lambda s, c: s["volumes"][0]["csi"].update(readOnly=False), "read_only"),
        (lambda s, c: s["volumes"][0]["csi"].update(readOnly="true"), "read_only"),
        (lambda s, c: c["volumeMounts"][0].update(mountPath="/mnt/elsewhere"), "mount"),
        (lambda s, c: c["volumeMounts"].clear(), "mount"),
        (lambda s, c: c["env"][0].update(value="/mnt/elsewhere"), "env:ODAY_PUBLISHED_PRODUCTS_ROOT"),
        (lambda s, c: c["env"].pop(0), "env:ODAY_PUBLISHED_PRODUCTS_ROOT"),
        (lambda s, c: c["env"][1].update(value="other"), "env:ODAY_PUBLISHED_PRODUCTS_PREFIX"),
        (
            lambda s, c: s["volumes"][0]["csi"]["volumeAttributes"].update(bucketName="other"),
            "bucket",
        ),
        (
            lambda s, c: s["volumes"][0]["csi"]["volumeAttributes"].pop("mountOptions"),
            "metadata_ttl",
        ),
        (
            lambda s, c: s["volumes"][0]["csi"]["volumeAttributes"].update(
                mountOptions="metadata-cache-ttl-secs=60"
            ),
            "metadata_ttl",
        ),
        (lambda s, c: s["containers"].append({}), "service"),
    ],
)
def test_deployment_validator_refuses_a_drifted_published_products_binding(
    change, failure: str
) -> None:
    service = _bound_api_service()
    spec = service["spec"]["template"]["spec"]
    change(spec, spec["containers"][0])

    assert _published_products_failures(service) == [f"published-products:{failure}"]


def test_deployment_validator_refuses_an_unrequested_published_products_binding() -> None:
    assert _published_products_failures(_bound_api_service(), _NO_PUBLISHED_PRODUCTS) == [
        "published-products:env:ODAY_PUBLISHED_PRODUCTS_ROOT",
        "published-products:env:ODAY_PUBLISHED_PRODUCTS_PREFIX",
        "published-products:unmounted",
    ]


def test_deployment_validator_refuses_a_store_still_mounted_after_the_binding_is_removed() -> None:
    # The environment is cleared as requested, but the store is still attached.
    leftover = _api_service(
        mounts=[{"name": "published-products", "mountPath": "/mnt/publications"}],
        volumes=[_published_volume()],
    )
    assert _published_products_failures(leftover, _NO_PUBLISHED_PRODUCTS) == [
        "published-products:unmounted"
    ]
    # A volume without its mount is still a residue of the binding.
    leftover["spec"]["template"]["spec"]["containers"][0]["volumeMounts"] = []
    assert _published_products_failures(leftover, _NO_PUBLISHED_PRODUCTS) == [
        "published-products:unmounted"
    ]


def test_release_stops_when_cloud_run_keeps_the_store_after_the_binding_is_removed(
    tmp_path: Path,
) -> None:
    # The entrypoint only clears volumes when its snapshot shows a store; a
    # snapshot that misses one must not let the candidate through.
    previous = _api_service(
        mounts=[{"name": "published-products", "mountPath": "/mnt/old"}],
        volumes=[_published_volume()],
    )
    stale_snapshot = tmp_path / "stale-snapshot.json"
    stale_snapshot.write_text(json.dumps(_api_service()), encoding="utf-8")
    result, _ = _deploy_api_with_published_products(
        tmp_path,
        _NO_PUBLISHED_PRODUCTS,
        previous=previous,
        API_TRAFFIC_SNAPSHOT=str(stale_snapshot),
    )

    assert result.returncode == 1, result.stdout + result.stderr
    assert "API_STEP_PASSED" not in result.stdout
    assert "published-products:unmounted" in result.stdout


def test_published_products_names_are_the_ones_the_api_and_workflow_use() -> None:
    from modules.external_data.infrastructure import published_product_store as store

    assert validator.PUBLISHED_PRODUCTS_ROOT_ENV == store.PUBLISHED_PRODUCTS_ROOT_ENV
    assert validator.PUBLISHED_PRODUCTS_PREFIX_ENV == store.PUBLISHED_PRODUCTS_PREFIX_ENV
    workflow = (ROOT / ".github/workflows/deploy-dev.yml").read_text(encoding="utf-8")
    deploy_job = workflow[workflow.index("\n  deploy:\n") :]
    deploy_job_env = deploy_job[: deploy_job.index("\n    steps:\n")]
    for name in _PUBLISHED_PRODUCTS:
        # No default: the location is only ever the environment's own variable.
        assert f"\n      {name}: ${{{{ vars.{name} }}}}\n" in deploy_job_env


# --------------------------------------------------------------------------
# DEV-FIX-3FB6A5909C6DFD6D: the old scheduler and worker must be paused and
# drained before the migration Job runs. These tests execute the whole release
# script. Only the external tools are doubled: a stateful gcloud, curl, and a
# `uv` that runs the real validators except for the minute-long repository
# preflight and the probes that need a served release. `sleep` advances bash's own SECONDS clock instead of waiting.
# --------------------------------------------------------------------------

_DRAIN_FAKE_GCLOUD_COMMANDS = r'''
for block in json.loads(os.environ.get("FAKE_BLOCKS", "[]")):
    reached = Path(block["reached"])
    if " ".join(args).startswith(block["command"]) and not reached.exists():
        import time
        reached.write_text(str(os.getpid()))
        time.sleep(block["seconds"])
def job_of(row):
    return row["metadata"]["labels"]["run.googleapis.com/job"]
def absent_service(name):
    print(f"ERROR: (gcloud.run.services.describe) Cannot find service [{name}]", file=sys.stderr)
    sys.exit(1)
if args[:2] == ["auth", "configure-docker"] or "add-iam-policy-binding" in args:
    pass
elif args[:2] == ["auth", "print-identity-token"]:
    print("token-for:" + flag("audiences"))
elif args[:2] == ["logging", "read"]:
    print(json.dumps([{"textPayload": json.dumps(data["probe_receipt"])}]))
elif args[:3] == ["run", "jobs", "deploy"]:
    env = [{"name": pair.split("=", 1)[0], "valueFrom": {"secretKeyRef": {
        "name": pair.split("=", 1)[1].split(":")[0], "key": pair.rsplit(":", 1)[1]}}}
        for pair in flag("set-secrets").split(",")]
    data["jobs"][args[3]] = {
        "metadata": {"name": args[3], "labels": dict(item.split("=", 1) for item in flag("labels").split(","))},
        "spec": {"template": {
            "metadata": {"annotations": {"run.googleapis.com/vpc-access-egress": flag("vpc-egress")}},
            "spec": {"template": {"spec": {"containers": [
                {"image": flag("image"), "args": flag("args").split(","), "env": env}]}}}}},
    }
    save()
elif args[:3] == ["run", "jobs", "execute"]:
    with Path(os.environ["RELEASE_CLOUD_LOG"]).open("a") as stream:
        stream.write(json.dumps(["trigger-states", args[3],
            {name: trigger["state"] for name, trigger in data["triggers"].items()}]) + "\n")
    serial = len(data["executions"])
    name = f"{args[3]}-x{serial}"
    data["executions"][name] = {
        "metadata": {"name": name, "labels": {"run.googleapis.com/job": args[3]},
                     "creationTimestamp": f"2026-12-23T00:00:{serial:02d}Z"},
        "spec": {"template": {"spec": {"containers": [{"image":
            data["jobs"][args[3]]["spec"]["template"]["spec"]["template"]["spec"]["containers"][0]["image"]}]}}},
        "status": {"succeededCount": 1, "completionTime": "2026-12-23T00:01:00Z",
                   "conditions": [{"type": "Completed", "status": "True"}]},
    }
    save()
elif args[:4] == ["run", "jobs", "executions", "list"]:
    if flag("job") in control.get("list_fault", []):
        print("ERROR: (gcloud.run.jobs.executions.list) UNAVAILABLE", file=sys.stderr)
        sys.exit(1)
    rows = [row for row in data["executions"].values() if job_of(row) == flag("job")]
    # How many executions are running at each successive read; the last repeats.
    running = control.get("running", {}).get(flag("job"), [0])
    for index in range(running[0]):
        rows.append({"metadata": {"name": f"{flag('job')}-running{index}",
                                  "labels": {"run.googleapis.com/job": flag("job")}},
                     "status": {"runningCount": 1, "conditions": [{"type": "Completed", "status": "Unknown"}]}})
    if len(running) > 1:
        running.pop(0)
        save()
    print(json.dumps(rows))
elif args[:3] == ["run", "jobs", "list"]:
    name = flag("filter").split("metadata.name=", 1)[1]
    if name in data["jobs"]:
        print(name)
elif args[:3] == ["run", "jobs", "delete"]:
    del data["jobs"][args[3]]
    save()
elif args[:3] == ["run", "services", "describe"] and args[3] not in data["services"]:
    absent_service(args[3])
elif args[:3] == ["run", "services", "describe"] and flag("format") != "json":
    print(args[3])
elif args[:2] == ["run", "deploy"]:
    revision = args[2] + "-" + flag("revision-suffix")
    service = data["services"].setdefault(args[2], {
        "metadata": {"name": args[2]},
        "status": {"url": f"https://{args[2]}.run.app", "traffic": [{"revisionName": revision, "percent": 100}]},
    })
    service["status"]["traffic"].append(
        {"revisionName": revision, "tag": flag("tag"), "url": f"https://{flag('tag')}---{args[2]}.run.app"})
    save()
elif args[:3] == ["run", "services", "update"]:
    pass
el'''

_DRAIN_FAKE_UV = r'''
import json, os, sys
args = [arg for arg in sys.argv[1:] if arg not in ("run", "--frozen")][1:]
probe = next((name for name in ("preflight", "compatibility-smoke", "smoke", "published-products-binding",
    "delivery_toolchain/e2e/check_live_e2e_gate.py") if name in args[:2]), None)
if probe is None:
    os.execv(sys.executable, [sys.executable, *args])
with open(os.environ["RELEASE_CLOUD_LOG"], "a") as stream:
    stream.write(json.dumps(["probe", probe]) + "\n")
sys.exit(1 if os.environ.get("FAKE_FAILING_PROBE") == probe else 0)
'''

# Private services refuse anonymous callers and admit a transport token; a
# service opened to allUsers admits everyone.
_DRAIN_FAKE_CURL = r'''
import os, sys
from pathlib import Path
service = sys.argv[-1].split("://", 1)[1].split("---")[-1].split(".run.app")[0]
opened = any(f'"{service}"' in line and "--member=allUsers" in line
             for line in Path(os.environ["RELEASE_CLOUD_LOG"]).read_text().splitlines())
print("200" if opened or any(arg.startswith("@") for arg in sys.argv) else "403", end="")
'''

_DRAIN_OLD_JOBS = {"scheduler": "scheduler-old", "worker": "worker-old"}
_DRAIN_CANDIDATES = {
    kind: f"oday-{kind}-r-{EXPECTED_SHA[:12]}" for kind in ("migration", "scheduler", "worker")
}
_DRAIN_WAIT_SECONDS = 3900


def _run_release_with_fake_cloud(
    tmp_path: Path,
    *,
    states: dict[str, str] | None = None,
    first_release: bool = False,
    control: dict[str, object] | None = None,
    run=subprocess.run,
    **extra: str,
) -> tuple[subprocess.CompletedProcess[str], list[list[object]], dict[str, dict], dict[str, dict]]:
    """Run deploy_cloud_run_waji.sh; return result, call log, and the cloud before and after."""
    from product_ops.deployment.release_manifest import (
        SOURCES_OFF_RUNTIME_PROBE_REASON,
        SOURCES_OFF_RUNTIME_PROBE_RESULT,
        compute_sources_off_probe_receipt_content_digest,
    )
    from tests.ops.test_bluegreen_release import FAKE_RELEASE_GCLOUD, _job, _trigger

    states = states or {"scheduler": "ENABLED", "worker": "ENABLED"}
    cloud: dict[str, dict] = {
        "jobs": {}, "triggers": {}, "services": {}, "executions": {}, "control": control or {},
        "probe_receipt": {
            "schema_version": 1, "receipt_kind": "public_egress_probe", "secret_values_redacted": True,
            "candidate_sha": EXPECTED_SHA, "manifest_digest": _SOURCES_OFF_MANIFEST_DIGEST,
            "job": _DRAIN_CANDIDATES["worker"], "probe_url": "https://example.com/", "expected": "denied",
            "vpc_egress": "ALL_TRAFFIC", "result": SOURCES_OFF_RUNTIME_PROBE_RESULT,
            "reason": SOURCES_OFF_RUNTIME_PROBE_REASON, "execution": "succeeded",
            "recorded_at": "2026-12-23T00:00:00Z",
            "receipt_content_digest": compute_sources_off_probe_receipt_content_digest(),
        },
    }
    if not first_release:
        for kind, job in _DRAIN_OLD_JOBS.items():
            cloud["jobs"][job] = _job(kind, job, old=True)
            cloud["triggers"][f"{kind}-trigger"] = _trigger(kind, states[kind])
        for name in ("oday-api", "oday-web"):
            cloud["services"][name] = {
                "metadata": {"name": name},
                "status": {"url": f"https://{name}.run.app",
                           "traffic": [{"revisionName": f"{name}-old", "percent": 100}]},
            }
    state_path, log_path = tmp_path / "cloud.json", tmp_path / "calls.jsonl"
    state_path.write_text(json.dumps(cloud), encoding="utf-8")
    first_branch = 'if args[:4] == ["artifacts", "docker", "images", "describe"]:'
    assert FAKE_RELEASE_GCLOUD.count(first_branch) == 1
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    for name, body in (
        ("gcloud", FAKE_RELEASE_GCLOUD.replace(first_branch, _DRAIN_FAKE_GCLOUD_COMMANDS.lstrip() + first_branch)),
        ("uv", _DRAIN_FAKE_UV),
        ("curl", _DRAIN_FAKE_CURL),
        ("docker", "raise SystemExit('unexpected docker call')\n"),
    ):
        source = tmp_path / f"fake_{name}.py"
        source.write_text(body, encoding="utf-8")
        (bin_dir / name).write_text(f'#!/bin/sh\nexec "{sys.executable}" "{source}" "$@"\n', encoding="utf-8")
        (bin_dir / name).chmod(0o755)
    clock = tmp_path / "clock.sh"
    clock.write_text(
        'sleep() { local seconds=$(($1 * ${FAKE_CLOCK_SPEED:-1})); SECONDS=$((SECONDS + seconds));\n'
        '  printf \'["sleep", %s]\\n\' "${seconds}" >> "${RELEASE_CLOUD_LOG}"; }\n',
        encoding="utf-8",
    )
    reports = tmp_path / "reports"
    result = run(
        ["/bin/bash", str(DEPLOY_SCRIPT)],
        cwd=ROOT,
        env={
            **{key: value for key, value in os.environ.items() if not key.startswith("GITHUB_")},
            **complete_env(),
            **_direct_vpc_sources_off_env(),
            "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}",
            "BASH_ENV": str(clock),
            "RELEASE_CLOUD_STATE": str(state_path),
            "RELEASE_CLOUD_LOG": str(log_path),
            "GCP_PROJECT": "p",
            "GCP_REGION": "r",
            "GCP_AR_REPO": "oday",
            "API_SERVICE": "oday-api",
            "WEB_SERVICE": "oday-web",
            "ODP_WEB_BASE_URL": "https://oday-web.run.app",
            "MIGRATION_JOB": "oday-migration",
            "WORKER_JOB": "oday-worker",
            "SCHEDULER_JOB": "oday-scheduler",
            "WORKER_SCHEDULE_NAME": "worker-trigger",
            "SCHEDULER_SCHEDULE_NAME": "scheduler-trigger",
            "ODP_CLOUD_SCHEDULER_SERVICE_ACCOUNT": "scheduler@example.test",
            "ODP_OPERATOR_SMOKE_SERVICE_ACCOUNT": "smoke@example.test",
            "ODP_WORKER_CRON": "*/5 * * * *",
            "ODP_SCHEDULER_CRON": "0 * * * *",
            "ODP_SCHEDULER_TIME_ZONE": "Asia/Taipei",
            "ODP_DEPLOY_BY_DIGEST": "true",
            **{f"{name}_IMAGE": f"registry/{name.lower()}@sha256:{digit * 64}"
               for name, digit in (("API", "1"), ("WEB", "2"), ("WORKER", "3"), ("SCHEDULER", "4"))},
            "PREFLIGHT_REPORT": str(reports / "preflight.json"),
            "SMOKE_REPORT": str(reports / "smoke.json"),
            "MIGRATION_COMPAT_REPORT": str(reports / "compat.json"),
            "LIVE_E2E_REPORT": str(reports / "live.json"),
            "PUBLIC_EGRESS_PROBE_REPORT": str(reports / "egress.json"),
            "JOB_REPORT_DIR": str(reports / "jobs"),
            **extra,
        },
        check=False,
        capture_output=True,
        text=True,
    )
    calls = [json.loads(line) for line in log_path.read_text(encoding="utf-8").splitlines()]
    return result, calls, cloud, json.loads(state_path.read_text(encoding="utf-8"))


def _drain_positions(calls: list[list[object]], *prefix: object) -> list[int]:
    return [index for index, call in enumerate(calls) if call[: len(prefix)] == list(prefix)]


def _migration_executions(calls: list[list[object]]) -> list[int]:
    return _drain_positions(calls, "run", "jobs", "execute", _DRAIN_CANDIDATES["migration"])


def _assert_triggers_restored(
    calls: list[list[object]], before: dict[str, dict], after: dict[str, dict]
) -> None:
    """Targets, settings and ENABLED/PAUSED state all match the pre-release cloud."""
    assert after["triggers"] == before["triggers"]
    for name, trigger in before["triggers"].items():
        if trigger["state"] == "PAUSED":
            assert not _drain_positions(calls, "scheduler", "jobs", "resume", name)
    assert not any("cancel" in call for call in calls)


@pytest.mark.parametrize("failing_probe", ["", "smoke"], ids=["release-passes", "release-rolls-back"])
def test_unreadable_acceptance_counts_change_neither_the_release_nor_its_rollback(
    tmp_path: Path, failing_probe: str
) -> None:
    """The fake cloud never returns the counts receipt, so the readback gives up."""
    result, calls, before, after = _run_release_with_fake_cloud(
        tmp_path, FAKE_FAILING_PROBE=failing_probe
    )

    report = json.loads(
        (tmp_path / "reports/jobs/acceptance-prerequisite-counts.json").read_text(encoding="utf-8")
    )
    assert (report["status"], report["readback_error"]) == ("unknown", "receipt_not_visible")
    [migration] = _migration_executions(calls)
    reads = [
        index for index in _drain_positions(calls, "logging", "read")
        if _DRAIN_CANDIDATES["migration"] in str(calls[index])
    ]
    assert len(reads) == 6 and migration < reads[0]
    if failing_probe:
        assert result.returncode != 0
        _assert_triggers_restored(calls, before, after)
    else:
        assert result.returncode == 0, result.stdout + result.stderr


@pytest.mark.parametrize(
    ("states", "running"),
    [
        ({"scheduler": "PAUSED", "worker": "ENABLED"}, {"worker-old": [2, 1, 0], "scheduler-old": [1, 0]}),
        # The trigger fired right before its pause: the first read is still empty.
        ({"scheduler": "ENABLED", "worker": "PAUSED"}, {"scheduler-old": [0, 1, 0]}),
    ],
    ids=["scheduler-was-paused", "worker-was-paused-late-execution"],
)
def test_release_pauses_triggers_and_drains_old_jobs_before_the_migration(
    tmp_path: Path, states: dict[str, str], running: dict[str, list[int]]
) -> None:
    result, calls, _, after = _run_release_with_fake_cloud(
        tmp_path, states=states, control={"running": running},
    )

    assert result.returncode == 0, result.stdout + result.stderr
    [migration] = _migration_executions(calls)
    # The double records every trigger's state at the moment a Job executes.
    assert calls[migration + 1] == [
        "trigger-states", _DRAIN_CANDIDATES["migration"],
        {"scheduler-trigger": "PAUSED", "worker-trigger": "PAUSED"},
    ]
    pauses, drained = [], []
    for kind, state in states.items():
        trigger, old_job = f"{kind}-trigger", _DRAIN_OLD_JOBS[kind]
        paused = [i for i in _drain_positions(calls, "scheduler", "jobs", "pause", trigger) if i < migration]
        assert len(paused) == (1 if state == "ENABLED" else 0)
        described = _drain_positions(calls, "scheduler", "jobs", "describe", trigger)
        # Snapshot first; the PAUSED readback follows the pause.
        assert described[0] < min(paused, default=migration)
        reads = [i for i in _drain_positions(calls, "run", "jobs", "executions", "list", f"--job={old_job}")]
        assert max(i for i in described if i < migration) < reads[0]
        assert max(paused, default=0) < reads[0] and reads[-1] < migration
        pauses += paused
        drained.append(len(reads))
        # The release ends on the new Job in the state the trigger started in.
        assert after["triggers"][trigger]["state"] == state
        assert f"/jobs/{_DRAIN_CANDIDATES[kind]}:run" in after["triggers"][trigger]["httpTarget"]["uri"]
        assert bool(_drain_positions(calls, "scheduler", "jobs", "resume", trigger)) is (state == "ENABLED")
    # The last running execution is seen on the second read; the migration then
    # still needs two consecutive reads with both jobs idle.
    assert drained == [4, 4]
    for job, counts in running.items():
        names = ", ".join(f"{job}-running{index}" for index in range(max(counts)))
        assert f" {job}: {names};" in result.stderr
    assert not any("cancel" in call for call in calls)


def test_release_stops_before_the_migration_when_an_old_execution_outlives_the_wait(tmp_path: Path) -> None:
    result, calls, before, after = _run_release_with_fake_cloud(
        tmp_path, states={"scheduler": "PAUSED", "worker": "ENABLED"},
        control={"running": {"worker-old": [1]}}, FAKE_CLOCK_SPEED="10",
    )

    assert result.returncode != 0
    assert f"still running after {_DRAIN_WAIT_SECONDS}s: worker-old: worker-old-running0;" in result.stderr
    assert _migration_executions(calls) == []
    waited = sum(call[1] for call in calls if call[0] == "sleep")
    # At most one (here tenfold) poll interval past the bound.
    assert _DRAIN_WAIT_SECONDS - 300 <= waited <= _DRAIN_WAIT_SECONDS + 300
    _assert_triggers_restored(calls, before, after)


def test_release_stops_before_the_migration_when_old_executions_cannot_be_read(tmp_path: Path) -> None:
    result, calls, before, after = _run_release_with_fake_cloud(
        tmp_path, control={"list_fault": ["worker-old"]},
    )

    assert result.returncode != 0
    assert "cannot read the executions of previous Cloud Run Job 'worker-old'" in result.stderr
    assert _migration_executions(calls) == []
    _assert_triggers_restored(calls, before, after)


@pytest.mark.parametrize(
    ("listing", "expected"),
    [
        ([], ""),
        # v1 and v2 rows; a failed execution has stopped just like a successful one.
        ([{"metadata": {"name": "a", "labels": {"run.googleapis.com/job": "worker-old"}},
           "status": {"failedCount": 1, "completionTime": "2026-12-23T00:00:00Z"}},
          {"metadata": {"name": "b", "labels": {"run.googleapis.com/job": "worker-old"}}, "status": {}},
          {"name": "projects/p/locations/r/jobs/worker-old/executions/c", "job": "worker-old"},
          {"name": "d", "job": "worker-old", "completionTime": "2026-12-23T00:00:00Z"}], "b\nc\n"),
        ("not json", None),
        ({"items": []}, None),
        (["worker-old-x"], None),
        ([{"metadata": {"name": "x", "labels": {"run.googleapis.com/job": "another-job"}}}], None),
        ([{"job": "worker-old", "status": {}}], None),
    ],
    ids=["none", "mixed", "not-json", "not-a-list", "not-an-object", "foreign-job", "unnamed"],
)
def test_unfinished_executions_are_read_exactly_or_refused(
    tmp_path: Path, listing: object, expected: str | None
) -> None:
    payload = tmp_path / "executions.json"
    payload.write_text(listing if isinstance(listing, str) else json.dumps(listing), encoding="utf-8")
    result = subprocess.run(
        ["bash", "-c", f'source "{TRAFFIC_SHELL_HELPER}"\ngcloud() {{ cat "{payload}"; }}\n'
                       "unfinished_job_executions worker-old"],
        cwd=ROOT, env={**os.environ, "GCP_PROJECT": "p", "GCP_REGION": "r"},
        check=False, capture_output=True, text=True,
    )

    assert result.stdout == (expected or "")
    if expected is None:
        assert result.returncode != 0
        assert "worker-old" in result.stderr
    else:
        assert result.returncode == 0, result.stderr


def test_release_stops_before_the_migration_when_a_trigger_does_not_read_back_paused(tmp_path: Path) -> None:
    result, calls, before, after = _run_release_with_fake_cloud(tmp_path, control={"ignore_pause": True})

    assert result.returncode != 0
    assert _migration_executions(calls) == []
    assert after["triggers"] == before["triggers"]


@pytest.mark.parametrize(
    ("control", "extra", "reached"),
    [
        ({"fail_once": f"run jobs execute {_DRAIN_CANDIDATES['migration']}"}, {},
         ("run", "jobs", "execute", _DRAIN_CANDIDATES["migration"])),
        ({}, {"FAKE_FAILING_PROBE": "compatibility-smoke"}, ("probe", "compatibility-smoke")),
        ({"fail_once": "run deploy oday-api"}, {}, ("run", "deploy", "oday-api")),
        ({"fail_once": f"run jobs execute {_DRAIN_CANDIDATES['worker']}"}, {},
         ("run", "jobs", "execute", _DRAIN_CANDIDATES["worker"])),
    ],
    ids=["migration", "compatibility", "api-candidate", "egress-probe"],
)
def test_failure_after_the_pause_restores_the_recorded_triggers(
    tmp_path: Path, control: dict[str, object], extra: dict[str, str], reached: tuple[str, ...]
) -> None:
    result, calls, before, after = _run_release_with_fake_cloud(
        tmp_path, states={"scheduler": "PAUSED", "worker": "ENABLED"}, control=control, **extra,
    )

    assert result.returncode != 0
    # The run got to the stage under test and stopped there.
    [failed] = _drain_positions(calls, *reached)
    paused = _drain_positions(calls, "scheduler", "jobs", "pause", "worker-trigger")
    assert paused[0] < failed
    assert not _drain_positions(calls, "run", "deploy", "oday-web")
    assert "trigger restores failed" not in result.stderr
    [resumed] = _drain_positions(calls, "scheduler", "jobs", "resume", "worker-trigger")
    assert failed < resumed
    _assert_triggers_restored(calls, before, after)


def test_first_release_has_nothing_to_pause_or_drain(tmp_path: Path) -> None:
    result, calls, _, after = _run_release_with_fake_cloud(tmp_path, first_release=True)

    assert result.returncode == 0, result.stdout + result.stderr
    assert "there is no old execution to wait for" in result.stderr
    [migration] = _migration_executions(calls)
    assert not [i for i in _drain_positions(calls, "scheduler", "jobs", "pause") if i < migration]
    assert not [i for i in _drain_positions(calls, "run", "jobs", "executions", "list") if i < migration]
    # New triggers are created for the new Jobs and stay paused by default.
    assert {name: trigger["state"] for name, trigger in after["triggers"].items()} == {
        "scheduler-trigger": "PAUSED", "worker-trigger": "PAUSED",
    }


def test_old_execution_wait_covers_the_deployed_jobs_and_fits_the_workflow() -> None:
    text = DEPLOY_SCRIPT.read_text(encoding="utf-8")

    def longest_execution(job: str) -> int:
        start = text.index(f'gcloud run jobs deploy "${{{job}_CANDIDATE_JOB}}"')
        block = text[start : text.index("--quiet", start)]
        retries = int(re.search(r"--max-retries=(\d+)", block).group(1))
        return int(re.search(r"--task-timeout=(\d+)s", block).group(1)) * (1 + retries)

    worker, scheduler, migration = (longest_execution(job) for job in ("WORKER", "SCHEDULER", "MIGRATION"))
    wait = int(re.search(r"^OLD_EXECUTION_WAIT_SECONDS=(\d+)$", text, re.MULTILINE).group(1))
    assert wait == _DRAIN_WAIT_SECONDS
    assert max(worker, scheduler) < wait <= max(worker, scheduler) + 600

    # The live step's worst case: the drain, the migration, both one-shot Jobs,
    # the egress probe (which runs on the worker Job) and, in production, two
    # 20-minute private smoke Jobs. A job without its own limit gets GitHub's.
    workflow = (ROOT / ".github/workflows/deploy-dev.yml").read_text(encoding="utf-8")
    deploy_job = workflow[workflow.index("\n  deploy:\n") : workflow.index("\n  staging_closeout:\n")]
    limit = re.search(r"^    timeout-minutes: (\d+)$", deploy_job, re.MULTILINE)
    limit_seconds = int(limit.group(1)) * 60 if limit else 360 * 60
    assert wait + migration + scheduler + 2 * worker + 2 * 1200 < limit_seconds


# --------------------------------------------------------------------------
# DEV-FIX-6D87A6B140C433A0: a cancelled release must not leave the triggers
# paused. The runner signals only the step's shell and kills it after 10s, so
# these tests signal or kill the real deploy script while the fake gcloud holds
# it at a chosen command, then run the real closing step of the workflow.
# --------------------------------------------------------------------------

_AT_DRAIN = "run jobs executions list --job=worker-old"
_AT_MIGRATION = f"run jobs execute {_DRAIN_CANDIDATES['migration']}"
_CLOSING_STEP = "Restore Cloud Scheduler triggers after an interrupted release"
_MIXED_STATES = {"scheduler": "PAUSED", "worker": "ENABLED"}


def _deploy_job_step(name: str) -> dict:
    import yaml

    workflow = yaml.safe_load((ROOT / ".github/workflows/deploy-dev.yml").read_text(encoding="utf-8"))
    [step] = [step for step in workflow["jobs"]["deploy"]["steps"] if step.get("name") == name]
    return step


class _InterruptedRelease:
    """One release attempt: run it, interrupt it at a command, then close it."""

    def __init__(self, tmp_path: Path) -> None:
        self.tmp_path = tmp_path
        self.record = tmp_path / "recovery"
        self.env: dict[str, str] = {}
        self.blocks: list[dict[str, object]] = []

    def _step_command(self, name: str) -> list[str]:
        """GitHub runs a step as `bash -e <file>`."""
        script = self.tmp_path / "step.sh"
        script.write_text(_deploy_job_step(name)["run"] + "\n", encoding="utf-8")
        return ["/bin/bash", "-e", str(script)]

    def _wait_for(self, process: subprocess.Popen, index: int) -> None:
        reached = Path(str(self.blocks[index]["reached"]))
        while not reached.exists():
            assert process.poll() is None, (self.tmp_path / "stderr").read_text()
            time.sleep(0.05)

    def run(self, interrupt, *commands: tuple[str, float], as_step: bool = False, **kwargs):
        self.blocks = [
            {"command": command, "seconds": seconds, "reached": str(self.tmp_path / f"reached-{index}")}
            for index, (command, seconds) in enumerate(commands)
        ]

        def run(command, *, cwd, env, **_):
            self.env = env
            if as_step:
                command = self._step_command("Deploy Cloud Run by immutable digest")
            # Files, not pipes: a surviving child must not hold this test open.
            with (self.tmp_path / "stdout").open("w") as out, (self.tmp_path / "stderr").open("w") as err:
                process = subprocess.Popen(command, cwd=cwd, env=env, stdout=out, stderr=err)
                interrupt(process, lambda index: self._wait_for(process, index))
                status = process.wait(timeout=600)
            return subprocess.CompletedProcess(
                command, status, (self.tmp_path / "stdout").read_text(), (self.tmp_path / "stderr").read_text()
            )

        return _run_release_with_fake_cloud(
            self.tmp_path, run=run, FAKE_BLOCKS=json.dumps(self.blocks),
            ODP_SCHEDULER_RECOVERY_DIR=str(self.record), **kwargs,
        )

    def close(self) -> tuple[subprocess.CompletedProcess[str], list[list[object]]]:
        """Run the workflow's closing step; return its result and its cloud calls."""
        seen = len(self.calls())
        env = {key: value for key, value in self.env.items() if key not in ("BASH_ENV", "FAKE_BLOCKS")}
        result = subprocess.run(
            self._step_command(_CLOSING_STEP), cwd=ROOT, env=env, check=False, capture_output=True, text=True,
        )
        return result, self.calls()[seen:]

    def calls(self) -> list[list[object]]:
        return [json.loads(line) for line in (self.tmp_path / "calls.jsonl").read_text().splitlines()]

    def cloud(self) -> dict[str, dict]:
        return json.loads((self.tmp_path / "cloud.json").read_text())

    def set_control(self, **control: object) -> None:
        (self.tmp_path / "cloud.json").write_text(json.dumps({**self.cloud(), "control": control}))

    def phase(self) -> str:
        return (self.record / "phase").read_text().strip()

    def script_is_running(self) -> bool:
        pid, started = (self.record / "process").read_text().split()
        try:
            fields = Path(f"/proc/{pid}/stat").read_text().rsplit(") ", 1)[1].split()
        except (FileNotFoundError, ProcessLookupError):
            return False
        return fields[0] != "Z" and fields[19] == started


def _trigger_states(cloud: dict[str, dict]) -> dict[str, str]:
    return {name: trigger["state"] for name, trigger in cloud["triggers"].items()}


def _kill_at(index: int = 0):
    def interrupt(process, wait_for) -> None:
        wait_for(index)
        process.kill()

    return interrupt


@pytest.mark.parametrize("signum", [signal.SIGINT, signal.SIGTERM], ids=["sigint", "sigterm"])
@pytest.mark.parametrize("command", [_AT_DRAIN, _AT_MIGRATION], ids=["drain", "migration"])
def test_a_signalled_release_restores_the_triggers_and_keeps_the_signal_status(
    tmp_path: Path, command: str, signum: signal.Signals
) -> None:
    release = _InterruptedRelease(tmp_path)

    def interrupt(process, wait_for) -> None:
        wait_for(0)
        assert _trigger_states(release.cloud()) == {"scheduler-trigger": "PAUSED", "worker-trigger": "PAUSED"}
        process.send_signal(signum)

    result, calls, before, after = release.run(interrupt, (command, 1.0), states=_MIXED_STATES)

    assert result.returncode == 128 + signum, result.stderr
    _assert_triggers_restored(calls, before, after)
    assert not _drain_positions(calls, "run", "deploy")
    assert release.phase() == "restored"

    closed, more = release.close()
    assert closed.returncode == 0, closed.stderr
    assert more == []


def test_a_killed_release_is_finished_by_the_closing_step_and_closing_twice_changes_nothing(
    tmp_path: Path,
) -> None:
    release = _InterruptedRelease(tmp_path)
    update = "scheduler jobs update http worker-trigger"

    def interrupt(process, wait_for) -> None:
        wait_for(0)
        process.send_signal(signal.SIGINT)
        wait_for(1)  # The script is restoring; the runner's patience ends here.
        process.kill()

    result, _, before, cut_off = release.run(
        interrupt, (_AT_MIGRATION, 0.5), (update, 1.0), states=_MIXED_STATES,
    )
    assert result.returncode == -signal.SIGKILL
    assert _trigger_states(cut_off)["worker-trigger"] == "PAUSED"
    assert release.phase() == "pausing"

    closed, _ = release.close()
    assert closed.returncode == 0, closed.stderr
    assert release.cloud()["triggers"] == before["triggers"]
    assert not _drain_positions(release.calls(), "scheduler", "jobs", "resume", "scheduler-trigger")

    # Once settled nothing is touched; even without that mark the result is the same.
    closed, more = release.close()
    assert (closed.returncode, more) == (0, [])
    (release.record / "phase").write_text("pausing\n")
    closed, _ = release.close()
    assert closed.returncode == 0, closed.stderr
    assert release.cloud()["triggers"] == before["triggers"]


def test_the_closing_step_stops_a_script_that_outlived_its_cancelled_step(tmp_path: Path) -> None:
    release = _InterruptedRelease(tmp_path)

    def cancel(process, wait_for) -> None:
        # The runner's sequence: only the step's shell gets the signals.
        wait_for(0)
        process.send_signal(signal.SIGINT)
        time.sleep(0.5)
        assert process.poll() is None
        process.send_signal(signal.SIGTERM)

    # The command would hold the script far longer than the cancellation allows.
    result, _, before, _ = release.run(
        cancel, (_AT_MIGRATION, 300.0), as_step=True, states=_MIXED_STATES,
        ODP_RELEASE_STOP_GRACE_SECONDS="1",
    )
    assert result.returncode == -signal.SIGTERM
    assert release.script_is_running()

    closed, _ = release.close()

    assert closed.returncode == 0, closed.stderr
    assert "is still running; stopping it" in closed.stderr
    assert not release.script_is_running()
    assert release.phase() == "restored"
    after, calls = release.cloud(), release.calls()
    _assert_triggers_restored(calls, before, after)
    # The script's own handler ran, so the traffic is back as well.
    assert _drain_positions(calls, "run", "services", "update-traffic", "oday-api")
    assert not _drain_positions(calls, "run", "deploy")


@pytest.mark.parametrize(
    ("control", "reason"),
    [
        ({"running": {_DRAIN_CANDIDATES["migration"]: [1]}}, "is still running: oday-migration"),
        ({"list_fault": [_DRAIN_CANDIDATES["migration"]]}, "cannot read whether migration Job"),
    ],
    ids=["running", "unreadable"],
)
@pytest.mark.parametrize("signum", [signal.SIGTERM, signal.SIGKILL], ids=["handler", "closing-step"])
def test_triggers_stay_paused_until_the_migration_is_known_to_have_ended(
    tmp_path: Path, control: dict[str, object], reason: str, signum: signal.Signals
) -> None:
    release = _InterruptedRelease(tmp_path)

    def interrupt(process, wait_for) -> None:
        wait_for(0)
        process.send_signal(signum)

    result, _, before, _ = release.run(interrupt, (_AT_MIGRATION, 0.5), states=_MIXED_STATES, control=control)
    assert result.returncode == (143 if signum == signal.SIGTERM else -signal.SIGKILL)
    closed, _ = release.close()

    assert closed.returncode != 0
    for stderr in [closed.stderr] + ([result.stderr] if signum == signal.SIGTERM else []):
        assert reason in stderr
        for trigger in ("scheduler-trigger", "worker-trigger"):
            assert f"trigger '{trigger}' is held PAUSED and needs manual recovery" in stderr
    for kind, state in _MIXED_STATES.items():
        assert f"Recorded state: {state}, target: {before['triggers'][kind + '-trigger']['httpTarget']['uri']}." in closed.stderr
    assert "do not start another release first" in closed.stderr
    assert _trigger_states(release.cloud()) == {"scheduler-trigger": "PAUSED", "worker-trigger": "PAUSED"}
    assert not _drain_positions(release.calls(), "scheduler", "jobs", "resume")
    assert release.phase() == "pausing"

    # Once the migration has ended the same record still restores the triggers.
    release.set_control()
    closed, _ = release.close()
    assert closed.returncode == 0, closed.stderr
    assert release.cloud()["triggers"] == before["triggers"]


def test_the_closing_step_leaves_a_committed_release_on_its_new_targets(tmp_path: Path) -> None:
    release = _InterruptedRelease(tmp_path)
    result, _, _, after = release.run(lambda process, wait_for: None, states=_MIXED_STATES)
    assert result.returncode == 0, result.stderr
    assert release.phase() == "committed"

    closed, calls = release.close()

    assert (closed.returncode, calls) == (0, []), closed.stderr
    assert release.cloud() == after
    for kind, state in _MIXED_STATES.items():
        assert after["triggers"][f"{kind}-trigger"]["state"] == state
        assert _DRAIN_CANDIDATES[kind] in after["triggers"][f"{kind}-trigger"]["httpTarget"]["uri"]


def test_a_killed_first_release_leaves_no_trigger_even_while_its_migration_runs(tmp_path: Path) -> None:
    release = _InterruptedRelease(tmp_path)
    release.run(
        _kill_at(), (_AT_MIGRATION, 0.5), first_release=True,
        control={"running": {_DRAIN_CANDIDATES["migration"]: [1]}},
    )

    closed, _ = release.close()

    assert closed.returncode == 0, closed.stderr
    assert release.cloud()["triggers"] == {}


def test_the_closing_step_ignores_a_release_that_never_paused_a_trigger(tmp_path: Path) -> None:
    release = _InterruptedRelease(tmp_path)
    _, _, before, _ = release.run(_kill_at(), ("run jobs deploy oday-migration", 0.5))
    closed, calls = release.close()
    assert (closed.returncode, calls) == (0, []), closed.stderr
    assert "nothing to restore" in closed.stdout
    assert release.cloud()["triggers"] == before["triggers"]

    shutil.rmtree(release.record)
    closed, calls = release.close()
    assert (closed.returncode, calls) == (0, []), closed.stderr
    assert "never started" in closed.stdout


def test_the_recovery_record_is_private_and_holds_only_restorable_trigger_settings(tmp_path: Path) -> None:
    release = _InterruptedRelease(tmp_path)
    release.run(_kill_at(), (_AT_MIGRATION, 0.5), ODP_DEV_ADMIN_PASSWORD="not-for-the-record")

    assert stat.S_IMODE(release.record.stat().st_mode) == 0o700
    assert {path.name for path in release.record.iterdir()} == {
        "process", "phase", "migration-job", "scheduler.json", "worker.json",
    }
    for kind in ("scheduler", "worker"):
        snapshot = json.loads((release.record / f"{kind}.json").read_text())
        assert set(snapshot) <= {
            "name", "exists", "schedule", "timeZone", "state", "httpTarget", "retryConfig",
            "attemptDeadline", "description", "jobBinding",
        }
    for path in release.record.iterdir():
        text = path.read_text()
        assert "not-for-the-record" not in text and "secretKeyRef" not in text and "Bearer" not in text


def test_a_local_release_keeps_its_recovery_record_only_while_triggers_are_unsettled(tmp_path: Path) -> None:
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    result, _, _, _ = _run_release_with_fake_cloud(
        tmp_path, control={"list_fault": [_DRAIN_CANDIDATES["migration"]]},
        TMPDIR=str(scratch), ODP_SCHEDULER_RECOVERY_DIR="",
    )
    assert result.returncode != 0
    [record] = [path.parent for path in scratch.glob("*/phase")]
    assert f"the recovery record is kept in {record}" in result.stderr
