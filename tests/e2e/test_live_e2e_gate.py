"""Fail-closed behaviour of the post-deploy live E2E gate (ODP-LIVE-E2E-001).

Every test starts from a fully live, fully passing deployment and breaks exactly
one runtime fact, then asserts (a) that the gate fails and (b) that it names the
runtime dependency an operator would have to repair.
"""

from __future__ import annotations

import datetime
import hashlib
import importlib.util
import json
import shlex
import subprocess
import sys
import uuid
from collections.abc import Callable, Iterator, Sequence
from contextlib import ExitStack, contextmanager, nullcontext
from copy import deepcopy
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Thread
from typing import Any, NamedTuple
from unittest.mock import patch

import pytest

ROOT = Path(__file__).resolve().parents[2]
CHECKER = ROOT / "delivery_toolchain/e2e/check_live_e2e_gate.py"
EXPECTED_SHA = "b" * 40
API_URL = "https://oday-api.dev.alfloop.internal"
WEB_URL = "https://oday-web.dev.alfloop.internal"
CORRELATION_ID = "corr-live-e2e-bbbbbbbbbbbb-1"
JOB_ID = "job-01HZZ0000000000000000001"
WORKER_TENANT = "synthetic"
NOW = "2026-07-26T15:00:00Z"
# What `runtime_mode.deployment_mode()` reports under the dev deploy workflow:
# ODP_DEPLOY_ENV=dev. It is the deploy env, not the product mode -- a dev deploy
# is a production-*mode* runtime (ODP_PRODUCT_MODE) that reports `dev` here.
DEPLOYMENT_MODE = "dev"
TRANSPORT_TOKEN = "cloud-run-transport-token-value"


def load_checker() -> Any:
    spec = importlib.util.spec_from_file_location("check_live_e2e_gate", CHECKER)
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


gate = load_checker()


# ---------------------------------------------------------------------------
# Live deployment doubles
# ---------------------------------------------------------------------------


class FakeHttp:
    """Routes ``METHOD path`` (prefixed ``anon`` when unauthenticated)."""

    def __init__(self, routes: dict[str, Any]) -> None:
        self.routes = routes
        self.calls: list[str] = []

    def request(
        self,
        method: str,
        path: str,
        *,
        authenticated: bool = True,
        body: Any = None,
        headers: Any = None,
        follow_redirects: bool = True,
        time_remaining: float | None = None,
    ) -> Any:
        key = f"{'' if authenticated else 'anon '}{method.upper()} {path}"
        self.calls.append(key)
        route = self.routes.get(key)
        if route is None:
            raise AssertionError(f"unrouted gate request: {key}")
        if isinstance(route, list):
            route = route[0] if len(route) == 1 else route.pop(0)
        if callable(route):
            route = route(body, headers)
        return deepcopy(route)


class FakeWorkerDriver:
    def __init__(self, *, ok: bool = True, detail: str = "worker job drained") -> None:
        self.ok = ok
        self.detail = detail
        self.calls = 0

    def drain(self) -> tuple[bool, str]:
        self.calls += 1
        return self.ok, self.detail


class FakeClock:
    def __init__(self) -> None:
        self.value = 0.0

    def monotonic(self) -> float:
        return self.value

    def sleep(self, seconds: float) -> None:
        self.value += seconds


_UNSET = object()


def response(status: int, payload: dict[str, Any] | None = None, **kwargs: Any) -> Any:
    return gate.HttpResponse(status=status, payload=payload or {}, **kwargs)


# ---------------------------------------------------------------------------
# Passing live deployment fixtures
# ---------------------------------------------------------------------------


def provider_probe(provider_id: str, **overrides: Any) -> dict[str, Any]:
    probe = {
        "provider_id": provider_id,
        "configuration_valid": True,
        "connectivity_healthy": True,
        "authentication_accepted": True,
        "response_valid": True,
        "schema_valid": True,
        "checked_at": "2026-07-26T14:59:30+00:00",
        "expires_at": "2026-07-26T15:00:30+00:00",
        "latency_ms": 42,
        "http_status": 200,
        "reason_code": "ok",
    }
    probe.update(overrides)
    return probe


def provider_probe_evidence(**overrides: Any) -> dict[str, Any]:
    evidence = {
        "status": "healthy",
        "mode": "live",
        "configuration_valid": True,
        "connectivity_healthy": True,
        "correlation_id": "corr-provider-probe-20260726",
        "checked_at": "2026-07-26T14:59:30+00:00",
        "expires_at": "2026-07-26T15:00:30+00:00",
        "required_provider_ids": list(gate.DEFAULT_REQUIRED_PROVIDER_IDS),
        "probes": [
            provider_probe(provider_id)
            for provider_id in gate.DEFAULT_REQUIRED_PROVIDER_IDS
        ],
    }
    evidence.update(overrides)
    return evidence


def readiness_payload() -> dict[str, Any]:
    return {
        "status": "ok",
        "service": "oday-api",
        "details": {
            "database": "healthy",
            "requireLiveData": True,
            "deploymentMode": DEPLOYMENT_MODE,
            # What `runtime_mode.release_profile()` reports for a revision
            # deployed without ODP_RELEASE_PROFILE: the complete scope.
            "releaseProfile": {
                "name": "full",
                "valid": True,
                "modelReadinessClaimed": True,
                "error": None,
            },
            "persistence": {
                "configuredMode": "postgresql",
                "runtimeMode": "postgres",
                "durable": True,
                "reachable": True,
                "production_persistence_supported": True,
            },
            "provider": {
                "mode": "live",
                "configurationValid": True,
                "connectivityHealthy": True,
                "healthy": True,
                "live": True,
                "probeEvidence": provider_probe_evidence(),
            },
            "models": {
                "mode": "mlflow-production",
                "productionBindingsReady": True,
                "autoSeeded": False,
                "error": None,
                "requiredServices": ["avm", "forecastops", "heatzone", "sitescore"],
                "capabilities": {
                    **{
                        # ForecastOps is active: has a real approved MLflow production alias.
                        "forecastops": {
                            "service": "forecastops",
                            "available": True,
                            "reasonCode": None,
                            "governedDisabled": False,
                            "governedDisabledEvidence": None,
                            "error": None,
                        }
                    },
                    **{
                        # AVM, HeatZone, SiteScore: governed-disabled due to PG16 data immaturity.
                        # available=False, full evidence required, no production alias in MLflow.
                        service: governed_disabled_capability(service)
                        for service in ("avm", "heatzone", "sitescore")
                    },
                },
            },
            "data": {
                "mode": "live",
                "liveReady": True,
                "operatorRepositoryReady": True,
                # `/readiness` publishes `OperatorLiveRepository.data_origin`
                # verbatim, and that property spells a healthy origin
                # "authoritative" -- it is never rewritten to "live" on this
                # surface (only the operator envelope's meta.dataOrigin is).
                "origin": {"kind": "authoritative", "persistenceMode": "postgresql"},
                "operatorRepositoryProbe": {"ready": True, "persistenceMode": "postgresql"},
                "blockingReasons": [],
            },
        },
    }


def disabled_readiness_payload() -> dict[str, Any]:
    """The ``details.provider`` block a consumer-only release actually serves.

    This is not a hand-shaped guess: ``test_disabled_readiness_provider_block_\
matches_the_real_api`` builds the real FastAPI app with
    ``ODP_EXTERNAL_PROVIDER_MODE=disabled`` and asserts this dict is equal to
    what ``GET /readiness`` returns, field for field. If the API changes the
    disabled provider report, that test fails here rather than letting the gate
    pass against a fixture the deployment no longer matches.
    """

    payload = deepcopy(readiness_payload())
    provider = payload["details"]["provider"]
    provider.update(
        {
            "mode": "disabled",
            "configurationValid": True,
            "connectivityHealthy": False,
            "healthy": True,
            "live": False,
            "probeEvidence": {
                "status": "disabled",
                "mode": "disabled",
                "configuration_valid": True,
                "connectivity_healthy": False,
                "required_provider_ids": [],
                "checked_at": None,
                "expires_at": None,
                "probes": [],
                "configuration_errors": [],
            },
        }
    )
    return payload


def governed_disabled_capability(service: str) -> dict[str, Any]:
    """Return a fully-evidenced governed-disabled capability record.

    Built from the real ``GovernedDisabledBinding`` in ``production_contracts``
    (exactly what ``main.py`` emits), so the fixture cannot restate assumptions
    the deployed runtime does not satisfy: the evidence here is the
    receipt-backed record itself, zero observed counts included.
    """
    from models.shared_ml.production_contracts import PRODUCTION_MODEL_CONTRACTS

    binding = PRODUCTION_MODEL_CONTRACTS[service].governed_disabled_binding
    assert binding is not None, f"{service} is no longer governed-disabled"
    return {
        "service": service,
        "available": False,
        "reasonCode": binding.reason_code,
        "governedDisabled": True,
        "governedDisabledEvidence": binding.to_audit_dict(),
        "error": None,
    }


def models_payload() -> dict[str, Any]:
    """Return the /learninghub/models payload for a live deployment.

    Only ForecastOps has a real MLflow production alias; AVM/HeatZone/SiteScore
    are governed-disabled and must NOT have a production alias (the gate will
    block if they do).
    """
    return {
        "count": 1,
        "items": [
            {
                "model_name": "forecast_revenue_interval",
                "version": "7",
                "model_id": "forecast_revenue_interval-7",
                "artifact_uri": "gs://odp-dev-artifacts/forecast_revenue_interval/7",
                "dataset_snapshot_id": "snapshot-forecastops-20260726",
                "feature_schema_version": "3",
                "label_version": "2",
                "stage": "production",
                "aliases": ["production"],
                "approved_by": "release-officer",
                "approved_at": "2026-07-25T09:00:00+00:00",
                "created_at": "2026-07-25T08:00:00+00:00",
                "metrics": {"rmse": 0.21},
            }
        ],
    }


def history_payload() -> dict[str, Any]:
    """Retained run history: only runs from before this gate run."""

    return {
        "items": [
            {
                "run_id": "run-provider-disabled-20260726",
                "provider_id": "listing.partner_feed",
                "schedule_id": "hourly-listing",
                "trigger": "scheduled",
                "status": "FAILED",
                "data_status": "BLOCKED",
                "completed_at": "2026-07-26T14:00:00+00:00",
                "raw_snapshot_id": "",
                "canonical_snapshot_id": "",
                "source_snapshot_ids": [],
                "correlation_id": "corr-ingest-20260726",
                "alerts": [{"reason_code": "provider_mode_disabled"}],
            }
        ],
        "count": 1,
    }


def enqueue_payload(
    *, created: bool = True, status: str = "queued", job_id: str = JOB_ID,
    tenant_id: str = WORKER_TENANT,
) -> dict[str, Any]:
    """The worker probe receipt."""

    return {
        "job_id": job_id,
        "status": status,
        "correlation_id": CORRELATION_ID,
        "idempotency_key": "live-e2e-bbbbbbbbbbbb-corr",
        "created": created,
        "audit_event_id": "evt-0001",
        "job": {
            "job_id": job_id,
            "job_type": "store-ops-materialize",
            "status": status,
            "correlation_id": CORRELATION_ID,
            "attempts": 0,
            "payload": {"tenant_id": tenant_id},
        },
    }


def jobs_enqueue_route(*, tenant_id: str = WORKER_TENANT, requests: list[Any] | None = None) -> Any:
    """Model ``POST /api/v1/jobs``: one durable job per idempotency key.

    ``requests`` collects the submitted bodies. Any job other than the worker
    probe fails here, so no test can pass while the gate asks for a fetch.
    """

    issued: set[str] = set()

    def handler(body: Any, _headers: Any) -> Any:
        if requests is not None:
            requests.append(deepcopy(body))
        key = body["idempotency_key"]
        receipt = enqueue_payload(created=key not in issued, tenant_id=tenant_id)
        assert body["job_type"] == receipt["job"]["job_type"]
        assert body["payload"] == receipt["job"]["payload"]
        issued.add(key)
        return response(202, receipt)

    return handler


def principal_response(tenant_id: Any = WORKER_TENANT) -> Any:
    return response(
        200, {"account_id": "live-e2e-gate", "tenant_id": tenant_id, "roles": ["data_owner"]}
    )


def terminal_job(job_id: str, *, status: str = "succeeded", attempts: int = 1,
                 tenant_id: str = WORKER_TENANT,
                 error_message: str | None = None) -> Any:
    job = enqueue_payload(job_id=job_id, status=status, tenant_id=tenant_id)["job"]
    return response(200, {**job, "attempts": attempts, "error_message": error_message})


def audit_payload(*, integrity: bool = True) -> dict[str, Any]:
    def event(index: int, outcome: str) -> dict[str, Any]:
        payload = {
            "event_id": f"evt-000{index}",
            "event_type": "job.enqueue",
            "actor": "system",
            "action": "enqueue",
            "resource": "job/store-ops-materialize",
            "outcome": outcome,
            "result": outcome,
            "correlation_id": CORRELATION_ID,
            "job_id": JOB_ID,
            "metadata": {"created": outcome == "accepted"},
            "occurred_at": "2026-07-26T14:59:00+00:00",
        }
        if integrity:
            payload["integrity"] = {
                "sequence": index,
                "previous_hash": "0" * 64,
                "event_hash": f"{index:064d}",
                "signature_key_id": "audit-signing-1",
            }
        return payload

    return {"events": [event(1, "accepted"), event(2, "idempotent_replay")]}


def live_routes(**overrides: Any) -> dict[str, Any]:
    routes = {
        "anon GET /platform/version": response(
            200, {"release_sha": EXPECTED_SHA, "service": "oday-api"}
        ),
        "anon GET /readiness": response(200, readiness_payload()),
        "anon GET /api/v1/operator/bootstrap": response(
            401, {"error": {"code": "unauthenticated"}}
        ),
        # The real shape of the operator envelope built by
        # OperatorStateService._build_envelope: provenance lives under `meta`,
        # not at the top level.
        "GET /api/v1/operator/bootstrap": response(
            200,
            {
                "meta": {
                    "source": "operator-shell-production",
                    "dataMode": "live",
                    "dataOrigin": {
                        "kind": "live",
                        "sourceId": "operator-live-repository",
                        "persistenceMode": "postgresql",
                    },
                },
                "modules": ["today", "network"],
            },
        ),
        "GET /api/v1/learninghub/models": response(200, models_payload()),
        "GET /api/v1/external-data/ingestion-runs?limit=100": response(
            200, history_payload()
        ),
        "GET /api/v1/auth/principal": principal_response(),
        "POST /api/v1/jobs": jobs_enqueue_route(),
        f"GET /api/v1/jobs/{JOB_ID}": terminal_job(JOB_ID),
        f"GET /api/v1/audit/events?correlation_id={CORRELATION_ID}": response(
            200, audit_payload()
        ),
    }
    routes.update(overrides)
    return routes


def disabled_routes(*, tenant_id: str = WORKER_TENANT, **overrides: Any) -> dict[str, Any]:
    routes = live_routes(
        **{
            "anon GET /readiness": response(200, disabled_readiness_payload()),
            "GET /api/v1/auth/principal": principal_response(tenant_id),
            "POST /api/v1/jobs": jobs_enqueue_route(tenant_id=tenant_id),
            f"GET /api/v1/jobs/{JOB_ID}": terminal_job(JOB_ID, tenant_id=tenant_id),
        }
    )
    routes.update(overrides)
    return routes


def config(**overrides: Any) -> Any:
    values: dict[str, Any] = {
        "api_url": API_URL,
        "expected_sha": EXPECTED_SHA,
        "bearer_token": "operator-token-value",
        "operator_role": "ops_admin",
        # Cloud Run transport identity for the private API service; a separate
        # credential from the application bearer token above.
        "api_transport_token": TRANSPORT_TOKEN,
        # The web origin is part of the release contract: the gate now blocks
        # rather than silently skipping the protected-route assertion.
        "web_url": WEB_URL,
        # The deploy env this release was deployed under. The gate has no
        # default for it, because defaulting to "production" fails every
        # non-prod deploy against a perfectly healthy runtime.
        "expected_deployment": DEPLOYMENT_MODE,
        "worker_deadline_seconds": 60.0,
        "poll_interval_seconds": 5.0,
    }
    values.update(overrides)
    return gate.GateConfig(**values)


def disabled_config(**overrides: Any) -> Any:
    values = {
        "external_provider_mode": "disabled",
        "required_provider_ids": (),
    }
    values.update(overrides)
    return config(**values)


LOGIN_LANDING = "/login?returnTo=%2Foperator"


def passing_web_http() -> Any:
    return FakeHttp(
        {
            "anon GET /operator": response(302, location=f"{WEB_URL}{LOGIN_LANDING}"),
            f"anon GET {LOGIN_LANDING}": response(200),
        }
    )


def run_gate(
    routes: dict[str, Any] | None = None,
    *,
    cfg: Any = None,
    worker_driver: Any = None,
    web_http: Any = _UNSET,
) -> tuple[list[Any], dict[str, Any]]:
    clock = FakeClock()
    return gate.evaluate_gate(
        cfg or config(),
        http=FakeHttp(routes if routes is not None else live_routes()),
        worker_driver=worker_driver or FakeWorkerDriver(),
        correlation_id=CORRELATION_ID,
        now=NOW,
        web_http=passing_web_http() if web_http is _UNSET else web_http,
        monotonic=clock.monotonic,
        sleep=clock.sleep,
    )


def blocker_names(report: dict[str, Any]) -> set[str]:
    return {blocker["check"] for blocker in report["blockers"]}


# ---------------------------------------------------------------------------
# Happy path
# ---------------------------------------------------------------------------


def test_fully_live_deployment_passes() -> None:
    checks, report = run_gate()

    assert report["ok"] is True, report["blockers"]
    assert report["blockers"] == []
    assert report["blocking_dependencies"] == []
    assert all(check.ok for check in checks)
    assert report["worker"]["terminal_status"] == "succeeded"
    assert report["inputs"]["secret_values_redacted"] is True


BOTH_PROVIDER_MODES = pytest.mark.parametrize(
    ("build", "cfg_factory"),
    [(live_routes, config), (disabled_routes, disabled_config)],
    ids=["live", "disabled"],
)


@BOTH_PROVIDER_MODES
def test_the_gate_proves_the_worker_lifecycle_without_any_fetch(build, cfg_factory) -> None:
    driver = FakeWorkerDriver()
    requests: list[Any] = []
    http = FakeHttp(build(**{"POST /api/v1/jobs": jobs_enqueue_route(requests=requests)}))
    clock = FakeClock()
    checks, report = gate.evaluate_gate(
        cfg_factory(), http=http, worker_driver=driver, correlation_id=CORRELATION_ID,
        now=NOW, web_http=passing_web_http(), monotonic=clock.monotonic, sleep=clock.sleep,
    )

    assert report["ok"] is True, report["blockers"]
    assert all(check.ok for check in checks)
    assert report["worker"]["terminal_status"] == "succeeded"
    assert report["worker"]["job_type"] == "store-ops-materialize"
    assert driver.calls == 1
    # One enqueue and its replay; no external-fetch job and no manual trigger.
    probe = {
        "job_type": "store-ops-materialize",
        "payload": {"tenant_id": WORKER_TENANT},
        "idempotency_key": f"live-e2e-{EXPECTED_SHA[:12]}-{CORRELATION_ID}",
    }
    assert requests == [probe, probe]
    posts = [index for index, call in enumerate(http.calls) if call.startswith("POST ")]
    assert [http.calls[index] for index in posts] == ["POST /api/v1/jobs"] * 2
    # The history is read after the gate's own job, or it proves nothing about it.
    assert http.calls.index("GET /api/v1/external-data/ingestion-runs?limit=100") > posts[-1]
    names = {check.name for check in checks}
    assert {
        "worker:probe_tenant", "worker:enqueue", "worker:idempotent_replay",
        "worker:terminal_success", "audit:durable_receipt", "data:ingestion_runs",
        # Neither mode is an exemption from the data-binding contract.
        "data:no_surrogate_markers",
    } <= names


@pytest.mark.parametrize("cfg_factory", [config, disabled_config])
@pytest.mark.parametrize(
    ("principal", "operator_tenant", "dependency"),
    [
        (response(401, {"detail": "Authentication required"}), "", "auth"),
        (response(503), "", "api-runtime"),
        (gate.HttpResponse(status=0, error="URLError for /api/v1/auth/principal"), "", "api-runtime"),
        (principal_response(None), "", "auth"),
        (principal_response("  "), "", "auth"),
        (principal_response(["synthetic"]), "", "auth"),
        (principal_response(), "another-tenant", "auth"),
    ],
)
def test_worker_probe_without_a_matching_principal_tenant_is_never_enqueued(
    cfg_factory, principal, operator_tenant, dependency,
) -> None:
    driver = FakeWorkerDriver()
    requests: list[Any] = []
    build = disabled_routes if cfg_factory is disabled_config else live_routes
    _, report = run_gate(
        build(**{
            "GET /api/v1/auth/principal": principal,
            "POST /api/v1/jobs": jobs_enqueue_route(requests=requests),
        }),
        cfg=cfg_factory(operator_tenant=operator_tenant),
        worker_driver=driver,
    )

    blocker = next(b for b in report["blockers"] if b["check"] == "worker:probe_tenant")
    assert blocker["dependency"] == dependency
    assert report["worker"] == {"skipped": False, "dispatched": False}
    assert requests == []
    assert driver.calls == 0


def test_worker_probe_accepts_an_operator_tenant_matching_the_principal() -> None:
    _, report = run_gate(disabled_routes(), cfg=disabled_config(operator_tenant=WORKER_TENANT))

    assert report["ok"] is True, report["blockers"]


@pytest.mark.parametrize(
    "payload",
    [
        {},
        {"items": None},
        {"items": ["not-a-run"]},
        {"items": [{**history_payload()["items"][0], "correlation_id": CORRELATION_ID}]},
    ],
)
@BOTH_PROVIDER_MODES
def test_unreadable_history_or_a_run_of_this_gate_blocks(build, cfg_factory, payload) -> None:
    _, report = run_gate(
        build(**{"GET /api/v1/external-data/ingestion-runs?limit=100": response(200, payload)}),
        cfg=cfg_factory(),
    )

    assert blocker_names(report) == {"data:ingestion_runs"}
    assert report["blocking_dependencies"] == ["external-data"]


@BOTH_PROVIDER_MODES
def test_an_empty_run_history_is_accepted(build, cfg_factory) -> None:
    """Nothing writes a new run, so a fresh deployment's history is empty."""
    _, report = run_gate(
        build(
            **{
                "GET /api/v1/external-data/ingestion-runs?limit=100": response(
                    200, {"items": [], "count": 0}
                )
            }
        ),
        cfg=cfg_factory(),
    )

    assert report["ok"] is True, report["blockers"]


def _disabled_readiness_from_the_real_app(monkeypatch: Any) -> dict[str, Any]:
    """Boot the deployed API in consumer-only mode and read `/readiness` for real.

    The counterpart of `_live_readiness_details_from_the_real_app`. Nothing here
    is fabricated: the provider report is the one `provider_health` builds and
    the readiness handler publishes, so a shape change in either fails here
    instead of quietly passing against a fixture.
    """
    from fastapi.testclient import TestClient

    # Import before ODP_REQUIRE_LIVE_DATA is set: apps.api.oday_api.main builds
    # a module-level app at import time, and that build fail-closes on a
    # non-production persistence bundle.
    monkeypatch.delenv("ODP_REQUIRE_LIVE_DATA", raising=False)
    from apps.api.oday_api.main import create_app
    from shared.infrastructure.persistence.factory import _memory_bundle

    # The real switch, not an injected double: this test exists to prove the
    # deployment env var the rollout plan sets produces the disabled contract.
    monkeypatch.setenv("ODP_EXTERNAL_PROVIDER_MODE", "disabled")
    monkeypatch.delenv("ODP_PRODUCTION_PROVIDER_IDS", raising=False)
    monkeypatch.setenv("ODP_REQUIRE_LIVE_DATA", "true")

    app = create_app(persistence=_memory_bundle())
    return TestClient(app).get("/readiness").json()["details"]


@BOTH_PROVIDER_MODES
def test_run_history_with_surrogate_markers_blocks(build, cfg_factory) -> None:
    """No provider mode may serve placeholder run history."""
    payload = history_payload()
    payload["items"][0]["schedule_id"] = "fixture-live-e2e-gate"

    _, report = run_gate(
        build(**{"GET /api/v1/external-data/ingestion-runs?limit=100": response(200, payload)}),
        cfg=cfg_factory(),
    )

    assert blocker_names(report) == {"data:no_surrogate_markers"}


def test_disabled_readiness_provider_block_matches_the_real_api(
    monkeypatch: Any,
) -> None:
    """Bind the gate's disabled assertions to the payload the API really serves.

    Every other disabled-mode test here drives the gate from a fixture. A
    fixture can drift from the deployment it stands in for -- and a drifted
    fixture makes the gate look proven while the real release is unchecked.
    """
    real_provider = _disabled_readiness_from_the_real_app(monkeypatch)["provider"]

    assert real_provider == disabled_readiness_payload()["details"]["provider"]
    # The exact fields the gate reads, spelled out so a rename fails loudly.
    assert real_provider["mode"] == "disabled"
    assert real_provider["configurationValid"] is True
    assert real_provider["connectivityHealthy"] is False
    assert real_provider["live"] is False
    assert real_provider["healthy"] is True
    assert real_provider["probeEvidence"]["status"] == "disabled"
    assert real_provider["probeEvidence"]["required_provider_ids"] == []
    assert real_provider["probeEvidence"]["probes"] == []

    assert gate._disabled_provider_runtime_confirmed(disabled_config(), real_provider)

    # Splice the real provider block into an otherwise-live deployment: the
    # whole gate must still pass, so the disabled contract is proven end to end
    # rather than only at the predicate.
    payload = readiness_payload()
    payload["details"]["provider"] = deepcopy(real_provider)
    checks, report = run_gate(
        disabled_routes(**{"anon GET /readiness": response(200, payload)}),
        cfg=disabled_config(),
    )
    assert report["ok"] is True, report["blockers"]
    assert all(check.ok for check in checks)


def test_real_api_disabled_mode_does_not_block_readiness_on_provider(
    monkeypatch: Any,
) -> None:
    """Disabled is a governed runtime state, not a provider outage.

    ``PROVIDER_NOT_LIVE`` must not appear: a consumer-only release is allowed to
    serve, and the remaining blockers must be the genuinely unmet ones.
    """
    data = _disabled_readiness_from_the_real_app(monkeypatch)["data"]

    assert "PROVIDER_NOT_LIVE" not in data["blockingReasons"]
    assert set(data["blockingReasons"]) == {
        "MEMORY_PERSISTENCE",
        "OPERATOR_LIVE_REPOSITORY_UNAVAILABLE",
    }


def test_disabled_gate_does_not_skip_when_runtime_reports_live() -> None:
    driver = FakeWorkerDriver()
    checks, report = run_gate(
        live_routes(), cfg=disabled_config(), worker_driver=driver
    )

    assert report["ok"] is False
    assert "runtime:provider_mode_alignment" in blocker_names(report)
    assert "worker:provider_mode_alignment" in blocker_names(report)
    # A mismatched runtime is fail-closed: nothing is dispatched to it.
    assert driver.calls == 0


def test_report_never_contains_the_bearer_token() -> None:
    routes = live_routes()
    routes["GET /api/v1/operator/bootstrap"] = response(
        500, {"detail": "Bearer operator-token-value rejected"}
    )
    _, report = run_gate(routes)

    serialized = json.dumps(report)
    assert "operator-token-value" not in serialized
    assert "<redacted>" in serialized


# ---------------------------------------------------------------------------
# Private API transport identity (ODP-DEV-PRIVATE-API-TRANSPORT-AUTH-001)
# ---------------------------------------------------------------------------


def test_missing_api_transport_credential_blocks_before_any_request() -> None:
    http = FakeHttp(live_routes())
    clock = FakeClock()
    _, report = gate.evaluate_gate(
        config(api_transport_token=""),
        http=http,
        worker_driver=FakeWorkerDriver(),
        correlation_id=CORRELATION_ID,
        now=NOW,
        web_http=passing_web_http(),
        monotonic=clock.monotonic,
        sleep=clock.sleep,
    )

    assert report["ok"] is False
    blocker = next(
        b for b in report["blockers"] if b["check"] == "config:api_transport_credential"
    )
    assert blocker["dependency"] == "config"
    assert gate.API_TRANSPORT_TOKEN_ENV in blocker["detail"]
    assert report["inputs"]["api_transport_credential_configured"] is False
    # A Cloud Run 403 must never stand in for the app's anonymous denial, so
    # nothing is sent without the transport identity.
    assert http.calls == []


def test_report_never_contains_the_transport_token() -> None:
    routes = live_routes()
    routes["GET /api/v1/operator/bootstrap"] = response(
        500, {"detail": f"transport {TRANSPORT_TOKEN} rejected"}
    )
    _, report = run_gate(routes)

    serialized = json.dumps(report)
    assert TRANSPORT_TOKEN not in serialized
    assert report["inputs"]["api_transport_credential_configured"] is True


def build_urllib_response(request: Any, resp: Any) -> Any:
    """Build a raw ``urllib`` HTTP response for fake HTTP(S) wire handlers."""
    import http
    import io
    import urllib.response
    from email.message import Message

    headers = Message()
    location = getattr(resp, "location", "") or ""
    if location:
        headers["Location"] = location
    for key, value in (getattr(resp, "headers", None) or {}).items():
        headers[key] = value
    for name, value in (getattr(resp, "cookies", None) or {}).items():
        headers.add_header("Set-Cookie", f"{name}={value}; Path=/; HttpOnly")
    for raw_cookie in getattr(resp, "set_cookies", None) or ():
        headers.add_header("Set-Cookie", raw_cookie)
    raw = getattr(resp, "raw", None)
    if raw is None:
        raw = json.dumps(resp.payload).encode("utf-8") if resp.payload else b""
    try:
        phrase = http.HTTPStatus(resp.status).phrase
    except ValueError:
        phrase = "OK" if 200 <= resp.status < 300 else "Error"
    wrapped = urllib.response.addinfourl(
        io.BytesIO(raw), headers, request.full_url, code=resp.status
    )
    wrapped.msg = phrase
    return wrapped


# Captured at import so an installed transport never builds on another one.
_REAL_BUILD_OPENER = gate.urllib.request.build_opener


class UrllibWireTransport:
    """Shared network-only urllib wire replacing HTTP(S) handlers and ``urlopen``.

    Routes both ``urllib.request.build_opener`` and ``urllib.request.urlopen``
    through a real ``OpenerDirector`` with fake HTTP(S) handlers and an empty
    ``ProxyHandler``, so production redirect handlers always execute and the
    module-level ``urllib.request._opener`` cache is never read or mutated.

    ``patch_urllib`` is the only place that replaces and restores urllib; every
    caller (this file, the staging lifecycle suite, the runbook preflight)
    enters it, directly or on an ``ExitStack``.
    """

    def __init__(self, sender: Callable[[Any], Any]) -> None:
        self._sender = sender
        self.handler_calls: list[tuple[Any, ...]] = []

    def build_opener(self, *handlers: Any) -> Any:
        self.handler_calls.append(handlers)
        transport = self

        class _FakeHTTPHandler(gate.urllib.request.HTTPHandler):
            def http_open(self, req: Any) -> Any:
                return transport._sender(req)

        class _FakeHTTPSHandler(gate.urllib.request.HTTPSHandler):
            def https_open(self, req: Any) -> Any:
                return transport._sender(req)

        return _REAL_BUILD_OPENER(
            *handlers,
            _FakeHTTPHandler(),
            _FakeHTTPSHandler(),
            gate.urllib.request.ProxyHandler({}),
        )

    def urlopen(
        self,
        request: Any,
        data: Any = None,
        timeout: Any = None,
        **_kwargs: Any,
    ) -> Any:
        opener = self.build_opener()
        if timeout is None:
            return opener.open(request, data)
        return opener.open(request, data, timeout)

    @contextmanager
    def patch_urllib(self) -> Iterator[UrllibWireTransport]:
        request = gate.urllib.request
        with (
            patch.object(request, "_opener", request._opener),
            patch.object(request, "urlopen", self.urlopen),
            patch.object(request, "build_opener", self.build_opener),
        ):
            yield self


@pytest.fixture
def wire_scope() -> Iterator[ExitStack]:
    """Test-long LIFO scope for entering ``UrllibWireTransport.patch_urllib``."""

    with ExitStack() as stack:
        yield stack


def _capture_requests(wire_scope: ExitStack) -> list[Any]:
    sink: list[Any] = []

    def send(request: Any) -> Any:
        sink.append(request)
        return build_urllib_response(request, response(200, {}))

    wire_scope.enter_context(UrllibWireTransport(send).patch_urllib())
    return sink


def _api_client(transport_token: str = TRANSPORT_TOKEN) -> Any:
    return gate.UrllibHttpClient(
        API_URL,
        timeout=1.0,
        bearer_token="operator-token-value",
        operator_role="ops_admin",
        operator_subject="live-e2e-gate",
        operator_tenant="",
        correlation_id=CORRELATION_ID,
        transport_token=transport_token,
    )


def test_anonymous_api_request_keeps_transport_identity_without_app_credentials(
    wire_scope: ExitStack,
) -> None:
    sent = _capture_requests(wire_scope)

    _api_client().request("GET", "/api/v1/operator/bootstrap", authenticated=False)

    (request,) = sent
    headers = {key.lower(): value for key, value in request.header_items()}
    assert headers["x-serverless-authorization"] == f"Bearer {TRANSPORT_TOKEN}"
    # authenticated=False means "no application bearer", not "no Cloud Run
    # identity": the application, not Cloud Run IAM, decides the denial.
    assert "authorization" not in headers
    assert "x-operator-role" not in headers


def test_authenticated_api_request_separates_app_and_transport_tokens(
    wire_scope: ExitStack,
) -> None:
    sent = _capture_requests(wire_scope)

    _api_client().request(
        "POST",
        "/api/v1/jobs",
        body={"job_type": "store-ops-materialize"},
        headers={"X-Serverless-Authorization": "Bearer caller-override"},
    )

    (request,) = sent
    headers = {key.lower(): value for key, value in request.header_items()}
    assert headers["authorization"] == "Bearer operator-token-value"
    assert headers["x-serverless-authorization"] == f"Bearer {TRANSPORT_TOKEN}"


def test_web_client_never_receives_the_api_transport_token(
    wire_scope: ExitStack,
) -> None:
    sent = _capture_requests(wire_scope)
    web = gate._web_client(config(), CORRELATION_ID)
    assert web is not None

    web.request("GET", "/operator", authenticated=False, follow_redirects=False)

    (request,) = sent
    headers = {key.lower(): value for key, value in request.header_items()}
    assert "x-serverless-authorization" not in headers
    assert "authorization" not in headers


def _capture_web_login(wire_scope: ExitStack, location: str) -> list[Any]:
    sink: list[Any] = []
    transport = _QueuedWebTransport(
        sink,
        {
            "/operator": [response(302, location=location)],
            LOGIN_LANDING: [response(200)],
        },
        expected_origin=WEB_URL,
    )
    wire_scope.enter_context(transport.wire.patch_urllib())
    return sink


def _transport_web_client() -> Any:
    return gate.UrllibHttpClient(
        WEB_URL,
        timeout=1.0,
        bearer_token="",
        operator_role="",
        operator_subject="",
        operator_tenant="",
        correlation_id=CORRELATION_ID,
        transport_token=TRANSPORT_TOKEN,
    )


def test_login_landing_reuses_only_the_transport_identity_on_the_approved_origin(
    wire_scope: ExitStack,
) -> None:
    sent = _capture_web_login(wire_scope, f"{WEB_URL}{LOGIN_LANDING}")
    checks: list[Any] = []

    gate._check_web_login(http=_transport_web_client(), web_url=WEB_URL, checks=checks)

    assert [check.ok for check in checks] == [True], checks
    assert [request.full_url for request in sent] == [
        f"{WEB_URL}/operator",
        f"{WEB_URL}{LOGIN_LANDING}",
    ]
    for request in sent:
        headers = {key.lower(): value for key, value in request.header_items()}
        assert headers["x-serverless-authorization"] == f"Bearer {TRANSPORT_TOKEN}"
        assert "authorization" not in headers
        assert "x-operator-role" not in headers
        assert "cookie" not in headers


def test_cross_origin_login_destination_never_receives_the_transport_identity(
    wire_scope: ExitStack,
) -> None:
    sent = _capture_web_login(
        wire_scope, "https://login.example.net/login?returnTo=%2Foperator"
    )
    checks: list[Any] = []

    gate._check_web_login(http=_transport_web_client(), web_url=WEB_URL, checks=checks)

    assert [(check.ok, check.detail) for check in checks] == [
        (False, "operator status=302 redirect=cross_origin")
    ]
    assert [request.full_url for request in sent] == [f"{WEB_URL}/operator"]


@pytest.mark.parametrize(
    ("location", "expected"),
    [
        pytest.param(f"{WEB_URL}{LOGIN_LANDING}", (True, ""), id="same-origin"),
        pytest.param(
            "https://login.example.net/login?returnTo=%2Foperator",
            (False, "operator status=302 redirect=cross_origin"),
            id="other-origin",
        ),
    ],
)
def test_staging_lifecycle_web_readback_runs_the_same_login_landing_check(
    wire_scope: ExitStack, location: str, expected: tuple[bool, str]
) -> None:
    from product_ops.deployment import staging_lifecycle as lifecycle

    sent = _capture_web_login(wire_scope, location)

    result = lifecycle._live_web_operator_requires_login(
        WEB_URL, transport_token=TRANSPORT_TOKEN, correlation_id=CORRELATION_ID
    )

    assert result == expected
    paths = [gate.urllib.parse.urlsplit(request.full_url).path for request in sent]
    assert paths == (["/operator", "/login"] if expected[0] else ["/operator"])


def test_main_wires_the_transport_token_to_the_api_client_only(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    captured: dict[str, Any] = {}

    def fake_evaluate_gate(config_value: Any, **kwargs: Any) -> Any:
        captured["config"] = config_value
        captured.update(kwargs)
        return [], {"ok": True, "blockers": [], "blocking_dependencies": []}

    monkeypatch.setattr(gate, "evaluate_gate", fake_evaluate_gate)
    monkeypatch.setenv("ODP_OPERATOR_SMOKE_BEARER_TOKEN", "operator-token-value")
    monkeypatch.setenv(gate.API_TRANSPORT_TOKEN_ENV, TRANSPORT_TOKEN)

    exit_code = gate.main(
        [
            "--api-url",
            API_URL,
            "--web-url",
            WEB_URL,
            "--expected-sha",
            EXPECTED_SHA,
            "--expected-deployment",
            DEPLOYMENT_MODE,
            "--output",
            str(tmp_path / "report.json"),
        ]
    )

    assert exit_code == 0
    assert captured["config"].api_transport_token == TRANSPORT_TOKEN
    assert captured["config"].bearer_token == "operator-token-value"
    assert captured["http"]._transport_token == TRANSPORT_TOKEN
    assert captured["web_http"]._transport_token == ""
    assert TRANSPORT_TOKEN not in (tmp_path / "report.json").read_text(encoding="utf-8")


def test_every_check_declares_a_known_runtime_dependency() -> None:
    checks, _ = run_gate()

    assert {check.dependency for check in checks} <= set(gate.DEPENDENCY_ACTIONS)


# ---------------------------------------------------------------------------
# Configuration fails closed before any request is made
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("overrides", "expected_check"),
    [
        ({"api_url": "http://oday-api.dev.alfloop.internal"}, "config:api_url"),
        ({"api_url": "https://localhost"}, "config:api_url"),
        ({"expected_sha": "not-a-sha"}, "config:expected_sha"),
        ({"bearer_token": ""}, "config:operator_credential"),
        ({"operator_role": ""}, "config:operator_role"),
        ({"required_provider_ids": ()}, "config:required_providers"),
    ],
)
def test_missing_or_unsafe_inputs_block_before_any_request(
    overrides: dict[str, Any], expected_check: str
) -> None:
    http = FakeHttp({})  # any request would raise
    clock = FakeClock()

    _, report = gate.evaluate_gate(
        config(**overrides),
        http=http,
        worker_driver=FakeWorkerDriver(),
        correlation_id=CORRELATION_ID,
        now=NOW,
        monotonic=clock.monotonic,
        sleep=clock.sleep,
    )

    assert report["ok"] is False
    assert expected_check in blocker_names(report)
    assert http.calls == []
    assert report["blocking_dependencies"] == ["config"]


# ---------------------------------------------------------------------------
# Release binding
# ---------------------------------------------------------------------------


def test_release_sha_drift_blocks() -> None:
    routes = live_routes(
        **{"anon GET /platform/version": response(200, {"release_sha": "c" * 40})}
    )
    _, report = run_gate(routes)

    assert "release:platform_version" in blocker_names(report)
    assert "release" in report["blocking_dependencies"]


def test_unreachable_version_surface_blocks() -> None:
    routes = live_routes(
        **{"anon GET /platform/version": response(0, error="URLError for /platform/version")}
    )
    _, report = run_gate(routes)

    assert "release:platform_version" in blocker_names(report)


# ---------------------------------------------------------------------------
# Runtime dependencies
# ---------------------------------------------------------------------------


def test_sqlite_persistence_blocks_with_postgresql_next_action() -> None:
    payload = readiness_payload()
    payload["details"]["persistence"]["runtimeMode"] = "sqlite"
    payload["details"]["persistence"]["production_persistence_supported"] = False
    routes = live_routes(**{"anon GET /readiness": response(200, payload)})

    _, report = run_gate(routes)

    assert "runtime:persistence" in blocker_names(report)
    blocker = next(b for b in report["blockers"] if b["check"] == "runtime:persistence")
    assert blocker["dependency"] == "postgresql"
    assert "Cloud SQL" in blocker["next_action"]


def test_provider_not_live_blocks_with_provider_dependency() -> None:
    payload = readiness_payload()
    payload["details"]["provider"]["connectivityHealthy"] = False
    payload["details"]["provider"]["live"] = False
    routes = live_routes(**{"anon GET /readiness": response(200, payload)})

    _, report = run_gate(routes)

    blocker = next(b for b in report["blockers"] if b["check"] == "runtime:provider")
    assert blocker["dependency"] == "provider"


def test_blocking_reasons_are_surfaced_verbatim() -> None:
    payload = readiness_payload()
    payload["details"]["data"]["blockingReasons"] = ["PRODUCTION_MODEL_BINDINGS_UNVERIFIED"]
    routes = live_routes(**{"anon GET /readiness": response(200, payload)})

    _, report = run_gate(routes)

    blocker = next(b for b in report["blockers"] if b["check"] == "runtime:no_blocking_reasons")
    assert "PRODUCTION_MODEL_BINDINGS_UNVERIFIED" in blocker["detail"]


def test_fixture_marker_in_readiness_blocks_as_data_binding() -> None:
    payload = readiness_payload()
    payload["details"]["data"]["origin"]["kind"] = "fixture"
    routes = live_routes(**{"anon GET /readiness": response(200, payload)})

    _, report = run_gate(routes)

    assert "runtime:no_surrogate_markers" in blocker_names(report)
    assert "data-binding" in report["blocking_dependencies"]


def test_degraded_operator_repository_origin_blocks_on_postgresql() -> None:
    """"unavailable" is the readiness spelling for a missing live repository."""
    payload = readiness_payload()
    payload["details"]["data"]["origin"] = {
        "kind": "unavailable",
        "sourceId": None,
        "persistenceMode": "postgresql",
    }
    routes = live_routes(**{"anon GET /readiness": response(200, payload)})

    _, report = run_gate(routes)

    blocker = next(b for b in report["blockers"] if b["check"] == "runtime:data_origin")
    assert blocker["dependency"] == "postgresql"


# ---------------------------------------------------------------------------
# Authentication boundary
# ---------------------------------------------------------------------------


def test_anonymous_operator_access_that_succeeds_blocks_the_release() -> None:
    routes = live_routes(
        **{
            "anon GET /api/v1/operator/bootstrap": response(
                200, {"data_mode": "live", "data_source": "postgresql://operator-live"}
            )
        }
    )
    _, report = run_gate(routes)

    blocker = next(b for b in report["blockers"] if b["check"] == "auth:anonymous_denied")
    assert blocker["dependency"] == "auth"
    assert "expected 401/403" in blocker["detail"]


def test_authenticated_operator_rejection_blocks() -> None:
    routes = live_routes(**{"GET /api/v1/operator/bootstrap": response(403, {})})
    _, report = run_gate(routes)

    assert "auth:operator_bootstrap" in blocker_names(report)


def test_operator_bootstrap_serving_seed_data_blocks() -> None:
    routes = live_routes(
        **{
            "GET /api/v1/operator/bootstrap": response(
                200, {"data_mode": "live", "data_source": "r4-seed"}
            )
        }
    )
    _, report = run_gate(routes)

    assert "auth:operator_bootstrap:provenance" in blocker_names(report)


def test_operator_envelope_declaring_fixture_mode_under_meta_blocks() -> None:
    """The envelope declares its mode at meta.dataMode, and the gate reads it.

    A gate that only knew the readiness shape would read no mode at all here
    and block every release -- including a healthy one -- on a missing field.
    """
    routes = live_routes(
        **{
            "GET /api/v1/operator/bootstrap": response(
                200,
                {
                    "meta": {
                        "source": "operator-shell-api-envelope",
                        "dataMode": "fixture",
                        "dataOrigin": {"kind": "fixture", "sourceId": "r4-seed"},
                    }
                },
            )
        }
    )
    _, report = run_gate(routes)

    blocker = next(
        b for b in report["blockers"] if b["check"] == "auth:operator_bootstrap:provenance"
    )
    assert blocker["dependency"] == "data-binding"
    assert "data_mode=fixture" in blocker["detail"]


class RecordingWebHttp(FakeHttp):
    """Web double that also records how each request was issued."""

    def __init__(self, routes: dict[str, Any]) -> None:
        super().__init__(routes)
        self.options: list[tuple[str, bool, bool]] = []

    def request(self, method: str, path: str, **kwargs: Any) -> Any:
        self.options.append(
            (
                f"{method} {path}",
                kwargs.get("authenticated", True),
                kwargs.get("follow_redirects", True),
            )
        )
        return super().request(method, path, **kwargs)


def run_gate_with_web(
    web_response: Any, *, landing: Any = None, landing_path: str = LOGIN_LANDING
) -> tuple[dict[str, Any], RecordingWebHttp]:
    web = RecordingWebHttp(
        {
            "anon GET /operator": web_response,
            f"anon GET {landing_path}": response(200) if landing is None else landing,
        }
    )
    _, report = run_gate(web_http=web)
    return report, web


def web_login_blocker(report: dict[str, Any]) -> dict[str, Any]:
    return next(
        b for b in report["blockers"] if b["check"] == "auth:web_operator_requires_login"
    )


@pytest.mark.parametrize(
    "location",
    [
        pytest.param(f"{WEB_URL}{LOGIN_LANDING}", id="absolute-same-origin"),
        pytest.param(LOGIN_LANDING, id="relative"),
    ],
)
def test_protected_web_operator_route_lands_on_a_working_login_page(
    location: str,
) -> None:
    report, web = run_gate_with_web(response(302, location=location))

    assert report["ok"] is True, report["blockers"]
    # The landing is requested on the same client, anonymously, and a further
    # redirect from it is judged rather than followed.
    assert web.options == [
        ("GET /operator", False, False),
        (f"GET {LOGIN_LANDING}", False, False),
    ]


def test_login_landing_keeps_a_legitimate_additional_query_parameter() -> None:
    landing_path = "/login?returnTo=%2Foperator&lang=zh-TW"
    report, web = run_gate_with_web(
        response(307, location=f"{WEB_URL}{landing_path}"), landing_path=landing_path
    )

    assert report["ok"] is True, report["blockers"]
    assert web.calls == ["anon GET /operator", f"anon GET {landing_path}"]


@pytest.mark.parametrize(
    ("landing", "expected"),
    [
        pytest.param(response(500), "login=status=500 (expected 200)", id="server-error"),
        pytest.param(
            response(302, location=f"{WEB_URL}/login?returnTo=%2Foperator"),
            "login=status=302 (expected 200)",
            id="login-redirects-again",
        ),
        pytest.param(
            response(0, error="URLError for /login?returnTo=%2Foperator"),
            "login=transport_failed (expected 200)",
            id="transport-failure",
        ),
    ],
)
def test_unavailable_login_landing_blocks(landing: Any, expected: str) -> None:
    report, web = run_gate_with_web(
        response(302, location=f"{WEB_URL}{LOGIN_LANDING}"), landing=landing
    )

    blocker = web_login_blocker(report)
    assert blocker["dependency"] == "auth"
    assert blocker["detail"] == f"operator status=302 {expected}"
    assert web.calls == ["anon GET /operator", f"anon GET {LOGIN_LANDING}"]


@pytest.mark.parametrize(
    ("location", "reason"),
    [
        pytest.param(
            "https://login.example.net/login?returnTo=%2Foperator",
            "cross_origin",
            id="other-host",
        ),
        pytest.param(
            "//login.example.net/login?returnTo=%2Foperator",
            "cross_origin",
            id="protocol-relative-other-host",
        ),
        pytest.param(
            f"{WEB_URL.replace('https://', 'http://')}/login?returnTo=%2Foperator",
            "cross_origin",
            id="downgraded-scheme",
        ),
        pytest.param(
            f"{WEB_URL}:8443/login?returnTo=%2Foperator",
            "cross_origin",
            id="other-port",
        ),
        pytest.param(
            f"https://user:pw@{WEB_URL.removeprefix('https://')}/login?returnTo=%2Foperator",
            "credentials_in_location",
            id="userinfo",
        ),
        pytest.param(
            f"{WEB_URL}/signin?returnTo=%2Foperator", "wrong_login_path", id="other-page"
        ),
        pytest.param(
            f"{WEB_URL}/login/?returnTo=%2Foperator", "wrong_login_path", id="trailing-slash"
        ),
        pytest.param(f"{WEB_URL}/login", "wrong_returnTo", id="missing-returnTo"),
        pytest.param(
            f"{WEB_URL}/login?returnTo=%2Foperator%3Fview%3Dadmin",
            "wrong_returnTo",
            id="other-returnTo",
        ),
        pytest.param(
            f"{WEB_URL}/login?returnTo=%2Foperator&returnTo=%2Foperator",
            "wrong_returnTo",
            id="duplicate-returnTo",
        ),
        pytest.param("", "missing_location", id="missing-location"),
    ],
)
def test_rejected_login_destination_blocks_without_another_request(
    location: str, reason: str
) -> None:
    report, web = run_gate_with_web(response(302, location=location))

    blocker = web_login_blocker(report)
    assert blocker["dependency"] == "auth"
    assert blocker["detail"] == f"operator status=302 redirect={reason}"
    assert web.calls == ["anon GET /operator"]


def test_rejected_login_destination_detail_never_echoes_the_location() -> None:
    report, _ = run_gate_with_web(
        response(302, location="https://login.example.net/login?returnTo=%2Fop&t=secret-value")
    )

    detail = web_login_blocker(report)["detail"]
    assert "example.net" not in detail
    assert "secret-value" not in detail


@pytest.mark.parametrize("status", [200, 401, 403, 404, 429, 500, 501, 505])
def test_web_operator_route_served_without_login_redirect_blocks(status: int) -> None:
    report, web = run_gate_with_web(response(status))

    blocker = web_login_blocker(report)
    assert blocker["dependency"] == "auth"
    assert blocker["detail"] == (
        f"operator status={status} (expected redirect to /login)"
    )
    assert web.calls == ["anon GET /operator"]


# ---------------------------------------------------------------------------
# Staging public origin login verification & no-retry regressions
# ---------------------------------------------------------------------------


class _QueuedWebTransport:
    """Network-only urllib transport returning queued raw HTTP responses.

    Delegates HTTP(S) wire interception to :class:`UrllibWireTransport` so
    Python's real ``OpenerDirector``, ``HTTPErrorProcessor``, and production
    redirect handlers (``_NoRedirect``, ``_SameOriginRedirect``) process every
    3xx/4xx/5xx response and ``urllib.request.urlopen`` is always intercepted.
    """

    def __init__(
        self,
        sink: list[Any],
        routes: dict[str, list[Any]],
        *,
        forbidden_origin: str = "",
        expected_origin: str = "",
    ) -> None:
        self.sink = sink
        self.routes = {key: list(values) for key, values in routes.items()}
        self.forbidden_origin = forbidden_origin.rstrip("/")
        self.expected_origin = expected_origin.rstrip("/")
        self.wire = UrllibWireTransport(self._send)
        self.exchanges: list[tuple[str, str, int, str]] = []

    def _send(self, request: Any) -> Any:
        self.sink.append(request)
        if self.forbidden_origin and request.full_url.startswith(self.forbidden_origin):
            raise AssertionError(f"unexpected direct-service request: {request.full_url}")
        parts = gate.urllib.parse.urlsplit(request.full_url)
        origin = f"{parts.scheme}://{parts.netloc}"
        if self.expected_origin and origin != self.expected_origin:
            raise AssertionError(f"unexpected origin request: {request.full_url}")
        key = parts.path + (f"?{parts.query}" if parts.query else "")
        queue = self.routes.get(key)
        if not queue:
            raise AssertionError(f"unrouted web request: {request.full_url}")
        item = queue.pop(0) if len(queue) > 1 else queue[0]
        if isinstance(item, Exception):
            raise item
        self.exchanges.append(
            (request.get_method().upper(), request.full_url, item.status, item.location)
        )
        return build_urllib_response(request, item)


def _staging_public_origin_clients(direct_web_uri: str) -> tuple[Any, Any, Any]:
    from product_ops.deployment import staging_lifecycle as lifecycle

    outputs = {
        "staging_api_uri": API_URL,
        "staging_web_uri": direct_web_uri,
        "staging_tenant_id": WORKER_TENANT,
        "resource_labels": {"candidate_sha": EXPECTED_SHA},
        "staging_admin_account": {"username": "staging.admin"},
    }
    cfg = lifecycle.staging_live_gate_config(
        outputs,
        release_profile="core-ops",
        manifest_digest="sha256:" + "a" * 64,
        bearer_token="operator-token-value",
        api_transport_token=TRANSPORT_TOKEN,
    )
    api_client, web_client = lifecycle._live_gate_clients(
        cfg, correlation_id=CORRELATION_ID
    )
    return cfg, api_client, web_client


def test_staging_public_origin_502_without_an_attempt_record_is_never_retried(
    wire_scope: ExitStack,
) -> None:
    from product_ops.deployment import staging_lifecycle as lifecycle

    direct_web_uri = "https://stg-odp-d00527660d7a-web.a.run.app"
    public_origin = lifecycle.STAGING_WEB_PUBLIC_ORIGIN
    cfg, _api_client, web_client = _staging_public_origin_clients(direct_web_uri)

    assert cfg.web_url == public_origin
    assert cfg.web_url != direct_web_uri
    assert web_client._base_url == public_origin
    assert web_client._transport_token == ""
    assert web_client._bearer_token == ""

    no_redirect_type = lifecycle._live_e2e_gate()._NoRedirect
    sent: list[Any] = []
    transport = _QueuedWebTransport(
        sent,
        {
            "/operator": [
                response(502),
                response(307, location=f"{public_origin}{LOGIN_LANDING}"),
            ],
            LOGIN_LANDING: [response(200)],
        },
        forbidden_origin=direct_web_uri,
        expected_origin=public_origin,
    )
    wire_scope.enter_context(transport.wire.patch_urllib())

    checks: list[Any] = []
    gate._check_web_login(http=web_client, web_url=cfg.web_url, checks=checks)

    assert transport.wire.handler_calls == [(no_redirect_type,)]
    assert transport.exchanges == [("GET", f"{public_origin}/operator", 502, "")]
    assert len(checks) == 1
    check = checks[0]
    assert check.name == "auth:web_operator_requires_login"
    assert check.ok is False
    assert check.dependency == "auth"
    assert check.detail == "operator status=502 (expected redirect to /login)"
    assert [req.full_url for req in sent] == [f"{public_origin}/operator"]
    headers = {key.lower(): value for key, value in sent[0].header_items()}
    assert "authorization" not in headers
    assert "x-serverless-authorization" not in headers
    assert "cookie" not in headers


@pytest.mark.parametrize(
    ("location", "landing", "expected_ok", "expected_detail", "expected_paths", "forbidden"),
    [
        pytest.param(
            "https://console-staging.oday-plus.com.tw/login?returnTo=%2Foperator",
            response(200),
            True,
            "operator status=307 login=status=200",
            ["/operator", LOGIN_LANDING],
            (),
            id="absolute-same-origin-200",
        ),
        pytest.param(
            LOGIN_LANDING,
            response(200),
            True,
            "operator status=307 login=status=200",
            ["/operator", LOGIN_LANDING],
            (),
            id="relative-same-origin-200",
        ),
        pytest.param(
            "https://console-staging.oday-plus.com.tw/login?returnTo=%2Foperator",
            response(502),
            False,
            "operator status=307 login=status=502 (expected 200)",
            ["/operator", LOGIN_LANDING],
            (),
            id="landing-502",
        ),
        pytest.param(
            "https://console-staging.oday-plus.com.tw/login?returnTo=%2Foperator",
            response(503),
            False,
            "operator status=307 login=status=503 (expected 200)",
            ["/operator", LOGIN_LANDING],
            (),
            id="landing-503",
        ),
        pytest.param(
            "https://console-staging.oday-plus.com.tw/login?returnTo=%2Foperator",
            response(404),
            False,
            "operator status=307 login=status=404 (expected 200)",
            ["/operator", LOGIN_LANDING],
            (),
            id="landing-404",
        ),
        pytest.param(
            "https://console-staging.oday-plus.com.tw/login?returnTo=%2Foperator",
            response(307, location="https://console-staging.oday-plus.com.tw/login?returnTo=%2Foperator"),
            False,
            "operator status=307 login=status=307 (expected 200)",
            ["/operator", LOGIN_LANDING],
            (),
            id="landing-307-loop",
        ),
        pytest.param(
            "https://console-staging.oday-plus.com.tw/login?returnTo=%2Foperator",
            response(307, location="https://console-staging.oday-plus.com.tw/login"),
            False,
            "operator status=307 login=status=307 (expected 200)",
            ["/operator", LOGIN_LANDING],
            (),
            id="landing-307-to-login-200",
        ),
        pytest.param(
            "https://console-staging.oday-plus.com.tw/login?returnTo=%2Foperator",
            gate.urllib.error.URLError("connection reset"),
            False,
            "operator status=307 login=transport_failed (expected 200)",
            ["/operator", LOGIN_LANDING],
            (),
            id="landing-urlerror",
        ),
        pytest.param(
            "https://stg-odp-d00527660d7a-web.a.run.app/login?returnTo=%2Foperator&secret=direct-leak",
            response(200),
            False,
            "operator status=307 redirect=cross_origin",
            ["/operator"],
            ("stg-odp-d00527660d7a-web.a.run.app", "direct-leak"),
            id="redirect-direct-cloud-run-origin",
        ),
        pytest.param(
            "https://login.example.net/login?returnTo=%2Foperator&secret=ext-leak",
            response(200),
            False,
            "operator status=307 redirect=cross_origin",
            ["/operator"],
            ("login.example.net", "ext-leak"),
            id="redirect-external-origin",
        ),
        pytest.param(
            "http://console-staging.oday-plus.com.tw/login?returnTo=%2Foperator",
            response(200),
            False,
            "operator status=307 redirect=cross_origin",
            ["/operator"],
            (),
            id="redirect-downgraded-http",
        ),
        pytest.param(
            "https://console-staging.oday-plus.com.tw/signin?returnTo=%2Foperator",
            response(200),
            False,
            "operator status=307 redirect=wrong_login_path",
            ["/operator"],
            (),
            id="redirect-wrong-path",
        ),
        pytest.param(
            "https://console-staging.oday-plus.com.tw/login",
            response(200),
            False,
            "operator status=307 redirect=wrong_returnTo",
            ["/operator"],
            (),
            id="redirect-missing-returnTo",
        ),
        pytest.param(
            "https://console-staging.oday-plus.com.tw/login?returnTo=%2Fadmin&secret=rt-leak",
            response(200),
            False,
            "operator status=307 redirect=wrong_returnTo",
            ["/operator"],
            ("rt-leak",),
            id="redirect-wrong-returnTo",
        ),
    ],
)
def test_staging_public_origin_307_login_landing_positive_and_negative_contrasts(
    wire_scope: ExitStack,
    location: str,
    landing: Any,
    expected_ok: bool,
    expected_detail: str,
    expected_paths: list[str],
    forbidden: tuple[str, ...],
) -> None:
    from product_ops.deployment import staging_lifecycle as lifecycle

    direct_web_uri = "https://stg-odp-d00527660d7a-web.a.run.app"
    public_origin = lifecycle.STAGING_WEB_PUBLIC_ORIGIN
    cfg, _api_client, web_client = _staging_public_origin_clients(direct_web_uri)

    no_redirect_type = lifecycle._live_e2e_gate()._NoRedirect
    sent: list[Any] = []
    transport = _QueuedWebTransport(
        sent,
        {
            "/operator": [response(307, location=location)],
            LOGIN_LANDING: [landing],
            "/login": [response(200)],
        },
        forbidden_origin=direct_web_uri,
        expected_origin=public_origin,
    )
    wire_scope.enter_context(transport.wire.patch_urllib())

    checks: list[Any] = []
    gate._check_web_login(http=web_client, web_url=cfg.web_url, checks=checks)

    assert len(checks) == 1
    check = checks[0]
    assert check.name == "auth:web_operator_requires_login"
    assert check.ok is expected_ok
    assert check.dependency == "auth"
    assert check.detail == expected_detail
    for token in forbidden:
        assert token not in check.detail
    assert [req.full_url for req in sent] == [f"{public_origin}{p}" for p in expected_paths]
    if len(expected_paths) == 1:
        assert transport.exchanges == [("GET", f"{public_origin}/operator", 307, location)]
    elif isinstance(landing, Exception):
        assert transport.exchanges == [("GET", f"{public_origin}/operator", 307, location)]
    else:
        assert transport.exchanges == [
            ("GET", f"{public_origin}/operator", 307, location),
            ("GET", f"{public_origin}{LOGIN_LANDING}", landing.status, landing.location),
        ]
    assert transport.wire.handler_calls == [(no_redirect_type,)] * len(sent)
    for req in sent:
        headers = {key.lower(): value for key, value in req.header_items()}
        assert "authorization" not in headers
        assert "x-serverless-authorization" not in headers
        assert "cookie" not in headers


def test_staging_public_origin_real_opener_runs_production_redirect_handlers(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from product_ops.deployment import staging_lifecycle as lifecycle

    direct_web_uri = "https://stg-odp-d00527660d7a-web.a.run.app"
    public_origin = lifecycle.STAGING_WEB_PUBLIC_ORIGIN
    cfg, _api_client, web_client = _staging_public_origin_clients(direct_web_uri)
    no_redirect_type = lifecycle._live_e2e_gate()._NoRedirect
    orig_redirect_request = no_redirect_type.redirect_request

    def _run_with_transport(
        routes: dict[str, list[Any]],
        fn: Any,
    ) -> tuple[Any, _QueuedWebTransport]:
        sent: list[Any] = []
        transport = _QueuedWebTransport(
            sent,
            routes,
            forbidden_origin=direct_web_uri,
            expected_origin=public_origin,
        )
        with transport.wire.patch_urllib():
            result = fn()
        return result, transport

    same_origin_routes = {
        "/operator": [response(307, location=f"{public_origin}{LOGIN_LANDING}")],
        LOGIN_LANDING: [response(200)],
    }

    # 1. follow_redirects=False stops at 307 via real _NoRedirect.
    res_no_follow, t_no_follow = _run_with_transport(
        same_origin_routes,
        lambda: web_client.request("GET", "/operator", authenticated=False, follow_redirects=False),
    )
    assert res_no_follow.status == 307
    assert res_no_follow.location == f"{public_origin}{LOGIN_LANDING}"
    assert t_no_follow.exchanges == [
        ("GET", f"{public_origin}/operator", 307, f"{public_origin}{LOGIN_LANDING}")
    ]

    # 2. follow_redirects=True follows same-origin 307 via real _SameOriginRedirect.
    res_follow, t_follow = _run_with_transport(
        same_origin_routes,
        lambda: web_client.request("GET", "/operator", authenticated=False, follow_redirects=True),
    )
    assert res_follow.status == 200
    assert t_follow.exchanges == [
        ("GET", f"{public_origin}/operator", 307, f"{public_origin}{LOGIN_LANDING}"),
        ("GET", f"{public_origin}{LOGIN_LANDING}", 200, ""),
    ]

    # 3. follow_redirects=True refuses cross-origin redirect without contacting it.
    cross_location = "https://login.example.net/login?returnTo=%2Foperator"
    res_cross, t_cross = _run_with_transport(
        {"/operator": [response(307, location=cross_location)]},
        lambda: web_client.request("GET", "/operator", authenticated=False, follow_redirects=True),
    )
    assert res_cross.status == 0
    assert res_cross.error == "refused cross-origin redirect for /operator"
    assert t_cross.exchanges == [("GET", f"{public_origin}/operator", 307, cross_location)]

    # 4. Mutating _NoRedirect.redirect_request to urllib's default MUST be caught.
    mutated_checks: list[Any] = []
    with monkeypatch.context() as mp:
        mp.setattr(
            no_redirect_type,
            "redirect_request",
            gate.urllib.request.HTTPRedirectHandler.redirect_request,
        )
        _, t_mutated = _run_with_transport(
            same_origin_routes,
            lambda: gate._check_web_login(
                http=web_client, web_url=cfg.web_url, checks=mutated_checks
            ),
        )
    assert no_redirect_type.redirect_request is orig_redirect_request
    assert len(mutated_checks) == 1
    assert mutated_checks[0].ok is False
    assert mutated_checks[0].detail == "operator status=200 (expected redirect to /login)"
    assert t_mutated.exchanges == [
        ("GET", f"{public_origin}/operator", 307, f"{public_origin}{LOGIN_LANDING}"),
        ("GET", f"{public_origin}{LOGIN_LANDING}", 200, ""),
    ]


def _capture_public_origin_login(wire_scope: ExitStack) -> list[Any]:
    from product_ops.deployment import staging_lifecycle as lifecycle

    public_origin = lifecycle.STAGING_WEB_PUBLIC_ORIGIN
    sink: list[Any] = []
    transport = _QueuedWebTransport(
        sink,
        {
            "/operator": [response(307, location=f"{public_origin}{LOGIN_LANDING}")],
            LOGIN_LANDING: [response(200)],
        },
        expected_origin=public_origin,
    )
    wire_scope.enter_context(transport.wire.patch_urllib())
    return sink


@pytest.mark.parametrize("exit_mode", ["normal", "exception"])
@pytest.mark.parametrize("opener_mode", ["populated", "empty"])
@pytest.mark.parametrize(
    ("install", "url", "expected_paths"),
    [
        pytest.param(
            _capture_requests, f"{API_URL}/readiness", ["/readiness"], id="capture-requests"
        ),
        pytest.param(
            lambda scope: _capture_web_login(scope, f"{WEB_URL}{LOGIN_LANDING}"),
            f"{WEB_URL}/operator",
            ["/operator", "/login"],
            id="capture-web-login",
        ),
        pytest.param(
            _capture_public_origin_login,
            "https://console-staging.oday-plus.com.tw/operator",
            ["/operator", "/login"],
            id="staging-public-origin",
        ),
    ],
)
def test_every_wire_caller_blocks_network_and_restores_urllib_layer_by_layer(
    monkeypatch: pytest.MonkeyPatch,
    install: Callable[[ExitStack], list[Any]],
    url: str,
    expected_paths: list[str],
    opener_mode: str,
    exit_mode: str,
) -> None:
    import socket

    class _SentinelOpener:
        def open(self, *_args: Any, **_kwargs: Any) -> Any:
            raise AssertionError("cached global _opener must never be called")

    def no_network(*_args: Any, **_kwargs: Any) -> Any:
        raise AssertionError("the wire must never reach the network")

    request = gate.urllib.request
    sentinel: Any = _SentinelOpener() if opener_mode == "populated" else None
    monkeypatch.setattr(request, "_opener", sentinel)
    monkeypatch.setattr(socket, "getaddrinfo", no_network)
    monkeypatch.setattr(socket, "create_connection", no_network)

    def installed() -> tuple[Any, Any, Any]:
        return request.urlopen, request.build_opener, request._opener

    def assert_layer(expected: tuple[Any, Any, Any]) -> None:
        assert all(now is then for now, then in zip(installed(), expected, strict=True))

    original = installed()
    outer_sent: list[Any] = []

    def outer_send(req: Any) -> Any:
        outer_sent.append(req)
        return build_urllib_response(req, response(204))

    with UrllibWireTransport(outer_send).patch_urllib():
        outer = installed()
        with pytest.raises(RuntimeError, match="wire boom") if exit_mode == "exception" else nullcontext():
            with ExitStack() as scope:
                sent = install(scope)
                assert request.urlopen is not outer[0]
                assert request.build_opener is not outer[1]
                # A direct urlopen follows redirects through urllib's own handler.
                with request.urlopen(url, timeout=1.0) as resp:
                    assert resp.status == 200
                assert request._opener is sentinel
                if exit_mode == "exception":
                    raise RuntimeError("wire boom")
        assert [gate.urllib.parse.urlsplit(req.full_url).path for req in sent] == expected_paths
        assert outer_sent == []
        assert_layer(outer)
        with request.urlopen(url, timeout=1.0) as resp:
            assert resp.status == 204
        assert len(outer_sent) == 1
    assert_layer(original)


def test_capture_web_login_runs_real_production_no_redirect_handler(
    wire_scope: ExitStack,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sent = _capture_web_login(wire_scope, f"{WEB_URL}{LOGIN_LANDING}")
    monkeypatch.setattr(
        gate._NoRedirect,
        "redirect_request",
        gate.urllib.request.HTTPRedirectHandler.redirect_request,
    )
    checks: list[Any] = []

    gate._check_web_login(http=_transport_web_client(), web_url=WEB_URL, checks=checks)

    assert len(checks) == 1
    assert checks[0].ok is False
    assert checks[0].detail == "operator status=200 (expected redirect to /login)"
    assert [req.full_url for req in sent] == [
        f"{WEB_URL}/operator",
        f"{WEB_URL}{LOGIN_LANDING}",
    ]


def test_evaluate_gate_persistent_502_on_public_origin_blocks_and_redacts_report() -> None:
    from product_ops.deployment import staging_lifecycle as lifecycle

    public_origin = lifecycle.STAGING_WEB_PUBLIC_ORIGIN
    failing_web = RecordingWebHttp(
        {
            "anon GET /operator": response(502),
            f"anon GET {LOGIN_LANDING}": response(200),
        }
    )
    _, report = run_gate(cfg=config(web_url=public_origin), web_http=failing_web)

    assert report["ok"] is False
    assert blocker_names(report) == {"auth:web_operator_requires_login"}
    assert report["blocking_dependencies"] == ["auth"]
    assert web_login_blocker(report)["detail"] == (
        "operator status=502 (expected redirect to /login) attempts: /operator=4"
    )
    assert report["full_acceptance"]["status"] == "BLOCKED"
    assert failing_web.calls == ["anon GET /operator"] * 4
    assert failing_web.options == [("GET /operator", False, False)] * 4

    assert report["inputs"]["secret_values_redacted"] is True
    assert report["inputs"]["web_url_configured"] is True
    serialized = json.dumps(report)
    assert "operator-token-value" not in serialized
    assert TRANSPORT_TOKEN not in serialized
    assert public_origin not in json.dumps(report["inputs"])

    passing_web = RecordingWebHttp(
        {
            "anon GET /operator": response(307, location=f"{public_origin}{LOGIN_LANDING}"),
            f"anon GET {LOGIN_LANDING}": response(200),
        }
    )
    _, passing_report = run_gate(cfg=config(web_url=public_origin), web_http=passing_web)

    assert passing_report["ok"] is True, passing_report["blockers"]
    assert passing_web.calls == ["anon GET /operator", f"anon GET {LOGIN_LANDING}"]
    assert passing_web.options == [
        ("GET /operator", False, False),
        (f"GET {LOGIN_LANDING}", False, False),
    ]


# ---------------------------------------------------------------------------
# Bounded 502/503/504 retry of the anonymous Web pages
# (ODP-STAGING-LIVE-GATE-TRANSIENT-RETRY-261229)
# ---------------------------------------------------------------------------

GOOD_REDIRECT = response(307, location=f"{WEB_URL}{LOGIN_LANDING}")


class TimedWebHttp(FakeHttp):
    """Web double on the injected clock; every answer takes ``latency`` seconds."""

    def __init__(self, routes: dict[str, Any], clock: FakeClock, *, latency: float = 0.0) -> None:
        super().__init__(routes)
        self.clock = clock
        self.latency = latency
        self.sent: list[tuple[float, float]] = []

    def request(self, method: str, path: str, **kwargs: Any) -> Any:
        self.sent.append((self.clock.value, kwargs["time_remaining"]))
        self.clock.value += self.latency
        return super().request(method, path, **kwargs)


def web_login_run(
    operator: Any, landing: Any = None, *, latency: float = 0.0
) -> tuple[Any, list[dict[str, Any]], TimedWebHttp]:
    clock = FakeClock()
    web = TimedWebHttp(
        {
            "anon GET /operator": operator,
            f"anon GET {LOGIN_LANDING}": response(200) if landing is None else landing,
        },
        clock,
        latency=latency,
    )
    checks: list[Any] = []
    attempts: list[dict[str, Any]] = []
    gate._check_web_login(
        http=web, web_url=WEB_URL, checks=checks, attempts=attempts,
        monotonic=clock.monotonic, sleep=clock.sleep,
    )
    (check,) = checks
    assert check.name == "auth:web_operator_requires_login"
    assert len(attempts) == len(web.calls)
    return check, attempts, web


def tried(attempts: list[dict[str, Any]]) -> list[tuple[str, int, int]]:
    return [(item["path"], item["attempt"], item["status"]) for item in attempts]


@pytest.mark.parametrize("status", [502, 503, 504])
def test_one_gateway_error_on_operator_is_retried_and_stays_visible(status: int) -> None:
    # The sequence of run 52387924212: one 502, then the normal redirect. It
    # failed the whole gate while each page was requested only once.
    clock = FakeClock()
    web = TimedWebHttp(
        {
            "anon GET /operator": [response(status), GOOD_REDIRECT],
            f"anon GET {LOGIN_LANDING}": response(200),
        },
        clock,
    )
    checks, report = gate.evaluate_gate(
        config(), http=FakeHttp(live_routes()), worker_driver=FakeWorkerDriver(),
        correlation_id=CORRELATION_ID, now=NOW, web_http=web,
        monotonic=clock.monotonic, sleep=clock.sleep,
    )

    assert report["ok"] is True, report["blockers"]
    detail = next(c.detail for c in checks if c.name == "auth:web_operator_requires_login")
    assert detail == "operator status=307 login=status=200 attempts: /operator=2 /login=1"
    assert tried(report["web_login_attempts"]) == [
        ("/operator", 1, status), ("/operator", 2, 307), ("/login", 1, 200),
    ]
    assert [item["elapsed_seconds"] for item in report["web_login_attempts"]] == [0, 5, 5]
    for item in report["web_login_attempts"]:
        assert gate.datetime.fromisoformat(item["at"]).utcoffset().total_seconds() == 0
    assert "returnTo" not in json.dumps(report)


def test_one_gateway_error_on_the_login_page_is_retried() -> None:
    check, attempts, _ = web_login_run(GOOD_REDIRECT, [response(503), response(200)])

    assert check.ok is True
    assert check.detail == "operator status=307 login=status=200 attempts: /operator=1 /login=2"
    assert tried(attempts) == [("/operator", 1, 307), ("/login", 1, 503), ("/login", 2, 200)]


def test_an_unretried_login_check_records_its_attempts_and_keeps_its_detail() -> None:
    check, attempts, _ = web_login_run(GOOD_REDIRECT)

    assert (check.ok, check.detail) == (True, "operator status=307 login=status=200")
    assert tried(attempts) == [("/operator", 1, 307), ("/login", 1, 200)]


@pytest.mark.parametrize("status", [502, 503, 504])
@pytest.mark.parametrize("page", ["/operator", "/login"])
def test_a_persistent_gateway_error_blocks_and_names_the_attempts(page: str, status: int) -> None:
    if page == "/operator":
        check, attempts, web = web_login_run(response(status))
        expected = (
            f"operator status={status} (expected redirect to /login) attempts: /operator=4"
        )
    else:
        check, attempts, web = web_login_run(GOOD_REDIRECT, response(status))
        expected = (
            f"operator status=307 login=status={status} (expected 200)"
            " attempts: /operator=1 /login=4"
        )

    assert (check.ok, check.detail) == (False, expected)
    failing = [item for item in attempts if item["path"] == page]
    assert [item["attempt"] for item in failing] == [1, 2, 3, 4]
    assert web.clock.value == 15.0


@pytest.mark.parametrize(
    ("second", "expected"),
    [
        pytest.param(response(500), "status=500 (expected redirect to /login)", id="500"),
        pytest.param(response(403), "status=403 (expected redirect to /login)", id="403"),
        pytest.param(response(200), "status=200 (expected redirect to /login)", id="200"),
        pytest.param(
            response(307, location="https://login.example.net/login?returnTo=%2Foperator"),
            "status=307 redirect=cross_origin",
            id="cross-origin",
        ),
        pytest.param(
            response(307, location=f"{WEB_URL}/login?returnTo=%2Fadmin"),
            "status=307 redirect=wrong_returnTo",
            id="wrong-returnTo",
        ),
        pytest.param(
            response(307, location=f"{WEB_URL}/signin?returnTo=%2Foperator"),
            "status=307 redirect=wrong_login_path",
            id="wrong-path",
        ),
    ],
)
def test_any_other_second_answer_is_judged_at_once(second: Any, expected: str) -> None:
    # A third request would find the good redirect; it must never be sent.
    check, attempts, web = web_login_run([response(502), second, GOOD_REDIRECT])

    assert (check.ok, check.detail) == (False, f"operator {expected} attempts: /operator=2")
    assert len(attempts) == 2
    assert web.calls == ["anon GET /operator"] * 2


@pytest.mark.parametrize("status", [500, 403, 404, 302])
def test_any_other_second_login_answer_is_judged_at_once(status: int) -> None:
    check, attempts, _ = web_login_run(
        GOOD_REDIRECT, [response(504), response(status), response(200)]
    )

    assert check.ok is False
    assert check.detail == (
        f"operator status=307 login=status={status} (expected 200)"
        " attempts: /operator=1 /login=2"
    )
    assert len(attempts) == 3


def test_a_transport_failure_is_never_retried() -> None:
    lost = response(0, error="URLError for /operator")
    check, attempts, _ = web_login_run([lost, GOOD_REDIRECT])
    assert (check.ok, check.detail) == (False, "URLError for /operator")
    assert [item["transport_failed"] for item in attempts] == [True]

    check, attempts, _ = web_login_run([response(502), lost, GOOD_REDIRECT])
    assert check.ok is False
    assert check.detail == "URLError for /operator attempts: /operator=2"
    assert [item["transport_failed"] for item in attempts] == [False, True]

    lost_login = response(0, error=f"URLError for {LOGIN_LANDING}")
    check, attempts, _ = web_login_run(GOOD_REDIRECT, [lost_login, response(200)])
    assert check.ok is False
    assert check.detail == "operator status=307 login=transport_failed (expected 200)"
    assert tried(attempts) == [("/operator", 1, 307), ("/login", 1, 0)]
    assert "returnTo" not in json.dumps(attempts)


def test_the_overall_deadline_stops_the_retry_before_the_attempt_limit() -> None:
    # 18 s answers: tries start at 0, 23 and 46 s; a fourth would start at 69 s.
    check, attempts, web = web_login_run(response(502), latency=18.0)

    assert check.ok is False
    assert check.detail == "operator status=502 (expected redirect to /login) attempts: /operator=3"
    assert [item["elapsed_seconds"] for item in attempts] == [0, 23, 46]
    assert [remaining for _, remaining in web.sent] == [60, 37, 14]


def test_both_pages_share_one_deadline() -> None:
    # The redirect takes 28 s and the login 502 another 28; no room for a retry.
    check, attempts, web = web_login_run(GOOD_REDIRECT, [response(502), response(200)], latency=28.0)
    assert (check.ok, check.detail) == (
        False,
        "operator status=307 login=status=502 (expected 200) attempts: /operator=1 /login=1",
    )
    assert tried(attempts) == [("/operator", 1, 307), ("/login", 1, 502)]
    assert web.sent == [(0, 60), (28, 32)]

    # No time left at all: the login page is not requested and the gate blocks.
    check, attempts, _ = web_login_run(GOOD_REDIRECT, latency=60.0)
    assert check.ok is False
    assert check.detail == (
        "operator status=307 login=not_requested_deadline_reached (expected 200)"
    )
    assert tried(attempts) == [("/operator", 1, 307)]


@pytest.mark.parametrize(
    ("latency", "ok", "detail"),
    [
        pytest.param(29.9, True, "operator status=307 login=status=200", id="in-time"),
        pytest.param(
            30.0, False, "operator status=307 login=status=200 answered_after_deadline", id="at-limit"
        ),
        pytest.param(
            58.0, False, "operator status=307 login=status=200 answered_after_deadline", id="crossed"
        ),
    ],
)
def test_a_good_answer_that_crosses_the_deadline_never_passes(
    latency: float, ok: bool, detail: str
) -> None:
    check, attempts, _ = web_login_run(GOOD_REDIRECT, latency=latency)

    assert (check.ok, check.detail) == (ok, detail)
    assert tried(attempts) == [("/operator", 1, 307), ("/login", 1, 200)]


def test_an_overslept_wait_sends_nothing_and_keeps_the_last_answer() -> None:
    clock = FakeClock()
    web = TimedWebHttp({"anon GET /operator": [response(502), GOOD_REDIRECT]}, clock)
    checks: list[Any] = []
    attempts: list[dict[str, Any]] = []
    gate._check_web_login(
        http=web, web_url=WEB_URL, checks=checks, attempts=attempts,
        monotonic=clock.monotonic, sleep=lambda _seconds: clock.sleep(60.0),
    )

    assert (checks[0].ok, checks[0].detail) == (
        False, "operator status=502 (expected redirect to /login) attempts: /operator=1"
    )
    assert web.calls == ["anon GET /operator"]


@pytest.mark.parametrize("status", [502, 503, 504])
def test_a_job_enqueue_answered_with_a_gateway_error_is_sent_once(status: int) -> None:
    http = FakeHttp(live_routes(**{"POST /api/v1/jobs": response(status)}))
    clock = FakeClock()
    _, report = gate.evaluate_gate(
        config(), http=http, worker_driver=FakeWorkerDriver(), correlation_id=CORRELATION_ID,
        now=NOW, web_http=passing_web_http(), monotonic=clock.monotonic, sleep=clock.sleep,
    )

    assert report["ok"] is False
    assert "worker:enqueue" in blocker_names(report)
    assert http.calls.count("POST /api/v1/jobs") == 1
    assert {item["path"] for item in report["web_login_attempts"]} == {"/operator", "/login"}


# ---------------------------------------------------------------------------
# Remote visual audit runbook: the documented command block, run as written
# ---------------------------------------------------------------------------

VISUAL_AUDIT_RUNBOOK = ROOT / "docs/runbooks/remote-visual-audit-capture.md"
RUNBOOK_ORIGIN = "https://console-staging.oday-plus.com.tw"
RUNBOOK_SHA = "a" * 40
RUNBOOK_OTHER_SHA = "c" * 40
RUNBOOK_USERNAME = "synthetic.viewer"
RUNBOOK_PASSWORD = "synthetic-password-value"
RUNBOOK_COOKIE = "synthetic-session-value"
RUNBOOK_COOKIE_NAME = "__Host-oday_web_session"
RUNBOOK_VALID_SET_COOKIE = (
    f"{RUNBOOK_COOKIE_NAME}={RUNBOOK_COOKIE}; Path=/; Max-Age=28800; HttpOnly; Secure; SameSite=Lax"
)
RUNBOOK_CANARY = "unverified-body-canary"
RUNBOOK_LOGIN = "POST /login"
RUNBOOK_IDENTITY = "GET /api/v1/platform/release-identity"
RUNBOOK_LOGOUT = "POST /auth/logout"
RUNBOOK_REPLAY = "GET /auth/session"
RUNBOOK_ACCOUNT_ID = "synthetic-account-id"
RUNBOOK_FULL_PREFLIGHT = [
    RUNBOOK_LOGIN, RUNBOOK_REPLAY, RUNBOOK_IDENTITY, RUNBOOK_REPLAY, RUNBOOK_LOGOUT, RUNBOOK_REPLAY,
]
RUNBOOK_CAPTURE_ROUTE_ORDER = (
    ("operator", "/operator"),
    ("store", "/operator?ws=store"),
    ("growth", "/operator?ws=growth"),
    ("network-radar", "/operator?ws=network&tab=radar"),
    ("network-listings", "/operator?ws=network&tab=listings"),
    ("govern", "/operator?ws=govern"),
)
RUNBOOK_CAPTURE_VIEWPORTS = (390, 1024, 1440)


class _RunbookRun(NamedTuple):
    result: subprocess.CompletedProcess[str]
    calls: list[str]
    invocations: list[dict[str, Any]]
    sent: list[dict[str, Any]]
    out_dir: Path
    run_token: str


def _runbook_reply(
    status: int,
    body: Any = None,
    *,
    cookie: bool = False,
    set_cookies: Sequence[str] | None = None,
) -> dict[str, Any]:
    """One queued Web answer; every body carries a canary that must stay unprinted."""

    if body is None:
        body = {"error": RUNBOOK_CANARY}
    raw = body if isinstance(body, str) else json.dumps(body)
    if set_cookies is not None:
        raw_set_cookies = list(set_cookies)
    elif cookie:
        raw_set_cookies = [RUNBOOK_VALID_SET_COOKIE]
    else:
        raw_set_cookies = []
    return {"status": status, "raw": raw, "cookie": False, "set_cookies": raw_set_cookies}


def _runbook_identity(**overrides: Any) -> dict[str, Any]:
    body = {"release_sha": RUNBOOK_SHA, "web_release_sha": RUNBOOK_SHA, "note": RUNBOOK_CANARY}
    body.update(overrides)
    return {key: value for key, value in body.items() if value is not ...}


def _runbook_session(subject: Any = RUNBOOK_ACCOUNT_ID) -> dict[str, Any]:
    return _runbook_reply(200, {"subject": subject, "expiresAt": 9999999999, "note": RUNBOOK_CANARY})


RUNBOOK_PASSING_REPLIES: dict[str, Any] = {
    RUNBOOK_LOGIN: _runbook_reply(200, {"ok": True, "subject": RUNBOOK_USERNAME}, cookie=True),
    RUNBOOK_IDENTITY: _runbook_reply(200, _runbook_identity()),
    RUNBOOK_LOGOUT: _runbook_reply(200, {"ok": True, "summary": RUNBOOK_CANARY}),
    RUNBOOK_REPLAY: [_runbook_session(), _runbook_session(), _runbook_reply(401)],
}
RUNBOOK_TRANSPORT_ERROR = {"status": 0, "raw": "", "cookie": False, "set_cookies": []}


def _runbook_preflight_child(replies_path: str, requests_path: str) -> None:
    """Run the runbook's stdin program over the shared wire (child process entry)."""

    from types import SimpleNamespace

    replies = json.loads(Path(replies_path).read_text(encoding="utf-8"))

    def send(request: Any) -> Any:
        parts = gate.urllib.parse.urlsplit(request.full_url)
        key = f"{request.get_method()} {parts.path}"
        record = {
            "call": key,
            "origin": f"{parts.scheme}://{parts.netloc}",
            "headers": {name.lower(): value for name, value in request.header_items()},
        }
        record["body"] = json.loads(request.data) if request.data else None
        # Only synthetic credentials; retain them for the injection assertion, not stdout.
        with Path(requests_path).open("a", encoding="utf-8") as log:
            log.write(json.dumps(record) + "\n")
        reply = replies[key]
        if isinstance(reply, list):
            reply = reply.pop(0)
        if not reply["status"]:
            raise gate.urllib.error.URLError(RUNBOOK_CANARY)
        legacy_cookies = reply["cookie"] if isinstance(reply.get("cookie"), dict) else {}
        return build_urllib_response(
            request,
            SimpleNamespace(
                status=reply["status"],
                raw=reply["raw"].encode("utf-8"),
                location="https://login.example.net/" if 300 <= reply["status"] < 400 else "",
                cookies=legacy_cookies,
                set_cookies=reply.get("set_cookies") or (),
            ),
        )

    program = compile(sys.stdin.read(), "<runbook>", "exec")
    with (
        UrllibWireTransport(send).patch_urllib(),
        patch("socket.create_connection", side_effect=AssertionError("network forbidden")),
    ):
        exec(program, {"__name__": "__main__"})  # noqa: S102 - the documented program itself


def _runbook_write_capture_fixture(
    out_dir: Path,
    audit_file: str,
    *,
    base_url: str,
    expected_sha: str,
    environment: str,
    spec: dict[str, Any],
) -> None:
    """Emit schema-valid PNGs and raw audit JSON mirroring capture_visual_audit.mjs."""

    from PIL import Image

    out_dir.mkdir(parents=True, exist_ok=True)
    slots = []
    for route_index, (key, route) in enumerate(RUNBOOK_CAPTURE_ROUTE_ORDER):
        for viewport_index, viewport in enumerate(RUNBOOK_CAPTURE_VIEWPORTS):
            file_name = f"{key}_{viewport}px.png"
            png_path = out_dir / file_name
            Image.new(
                "RGB", (viewport, 4), (route_index * 30 + viewport_index * 9 + 1, 180, 90)
            ).save(png_path, format="PNG")
            digest = hashlib.sha256(png_path.read_bytes()).hexdigest()
            slots.append(
                {
                    "route_key": key,
                    "route_path": route,
                    "width_px": viewport,
                    "png_width": viewport,
                    "file_name": file_name,
                    "sha256": digest,
                    "final_url": f"{base_url}{route}",
                    "scroll_width": viewport,
                    "inner_width": viewport,
                    "overflow_px": 0,
                    "has_horizontal_overflow": False,
                    "console_errors": [],
                    "http_errors": [],
                }
            )
    audit = {
        "recorded_at_utc": "2026-12-29T18:00:00.000Z",
        "environment": environment,
        "base_url": base_url,
        "expected_release_sha": expected_sha,
        "release_identity": spec["release_identity"],
        "business_account": {
            "ok": True,
            "username": "synthetic-viewer-id",
            "roles": ["operations_manager"],
        },
        "bootstrap_check": {"status": 200},
        "production_fixture_count": 0,
        "fixture_marker_hits": [],
        "discovered_intake_case": {"links": []},
        "slots": slots,
        "vdc": {"vdc_005_version_check": spec["vdc_005_version_check"]},
    }
    (out_dir / audit_file).write_text(json.dumps(audit, ensure_ascii=False, indent=2), encoding="utf-8")


def _runbook_command_block() -> str:
    text = VISUAL_AUDIT_RUNBOOK.read_text(encoding="utf-8")
    section = text.split("\n## 執行指令\n", 1)[1].split("\n## ", 1)[0]
    return section.split("```bash\n", 1)[1].split("\n```", 1)[0]


def _run_runbook_detailed(
    tmp_path: Path,
    *,
    block: str | None = None,
    replies: dict[str, Any] | None = None,
    expected_sha: str = RUNBOOK_SHA,
    base_url: str = RUNBOOK_ORIGIN,
    capture_exit: int = 0,
    receipt_exit: int = 0,
    credentials: dict[str, str] | None = None,
    capture_audit_spec: dict[str, Any] | None = None,
    run_real_receipt: bool = False,
) -> _RunbookRun:
    """Paste the whole block into a plain Bash whose ``uv`` and ``node`` are stand-ins."""

    out_dir = tmp_path / "out"
    run_token = f"run-{uuid.uuid4().hex}"
    block = _runbook_command_block() if block is None else block
    for placeholder, value in {
        "<40碼小寫commit-sha>": expected_sha,
        "<輸出目錄>": str(out_dir),
    }.items():
        assert placeholder in block
        block = block.replace(placeholder, value)
    assignment = f'export BASE_URL="{RUNBOOK_ORIGIN}"'
    assert block.count(assignment) == 1
    block = block.replace(assignment, f"export BASE_URL={shlex.quote(base_url)}")

    calls, invocations, requests, replies_path = (
        tmp_path / "calls",
        tmp_path / "invocations.jsonl",
        tmp_path / "requests",
        tmp_path / "replies.json",
    )
    spec_path = tmp_path / "capture_spec.json"
    calls.touch()
    invocations.touch()
    requests.touch()
    answers = {**RUNBOOK_PASSING_REPLIES, **(replies or {})}
    if isinstance(answers[RUNBOOK_REPLAY], dict):
        answers[RUNBOOK_REPLAY] = [_runbook_session(), _runbook_session(), answers[RUNBOOK_REPLAY]]
    replies_path.write_text(json.dumps(answers), encoding="utf-8")
    if capture_audit_spec is not None:
        spec_path.write_text(json.dumps(capture_audit_spec), encoding="utf-8")
    real_receipt_script = str(ROOT / "delivery_toolchain/e2e/build_visual_approval_receipt.py")
    child = (
        "import importlib.util, sys; "
        f"spec = importlib.util.spec_from_file_location('runbook_wire', {str(Path(__file__))!r}); "
        "module = importlib.util.module_from_spec(spec); sys.modules[spec.name] = module; "
        "spec.loader.exec_module(module); "
        f"module._runbook_preflight_child({str(replies_path)!r}, {str(requests)!r})"
    )
    capture_fixture_code = (
        "import importlib.util, json, sys; from pathlib import Path; "
        f"spec = importlib.util.spec_from_file_location('runbook_wire', {str(Path(__file__))!r}); "
        "module = importlib.util.module_from_spec(spec); sys.modules[spec.name] = module; "
        "spec.loader.exec_module(module); "
        "cfg = json.loads(sys.argv[1]); "
        "module._runbook_write_capture_fixture("
        "Path(cfg['out_dir']), cfg['audit_file'], base_url=cfg['base_url'], "
        "expected_sha=cfg['expected_sha'], environment=cfg['environment'], spec=cfg['spec'])"
    )
    stand_in = f"""#!{sys.executable}
import hashlib, json, os, subprocess, sys
from pathlib import Path
name, args = os.path.basename(sys.argv[0]), sys.argv[1:]
def log(step, **extra):
    with open({str(calls)!r}, "a", encoding="utf-8") as handle:
        handle.write(step + "\\n")
    with open({str(invocations)!r}, "a", encoding="utf-8") as handle:
        handle.write(json.dumps({{"step": step, "exe": name, "args": args, **extra}}) + "\\n")
def flag(items, flag_name):
    if flag_name in items:
        idx = items.index(flag_name)
        if idx + 1 < len(items):
            return items[idx + 1]
    return None
if name == "uv" and args == ["run", "python", "-"]:
    log("preflight")
    os.execv({sys.executable!r}, [{sys.executable!r}, "-c", {child!r}])
if name == "node" and args[:1] == ["delivery_toolchain/e2e/capture_visual_audit.mjs"]:
    out_dir_arg = flag(args, "--output-dir")
    base_url_arg = flag(args, "--base-url")
    expected_sha_arg = flag(args, "--expected-sha")
    env_arg = flag(args, "--environment")
    audit_file_arg = flag(args, "--audit-file") or "staging-business-visual-audit.json"
    audit_path = str(Path(out_dir_arg) / audit_file_arg) if out_dir_arg else None
    log("capture", output_dir=out_dir_arg, audit_path=audit_path)
    if {capture_exit} == 0 and out_dir_arg:
        Path(out_dir_arg).mkdir(parents=True, exist_ok=True)
        if {capture_audit_spec is not None!r}:
            spec = json.loads(Path({str(spec_path)!r}).read_text(encoding="utf-8"))
            cfg = {{
                "out_dir": out_dir_arg,
                "audit_file": audit_file_arg,
                "base_url": base_url_arg or "",
                "expected_sha": expected_sha_arg or "",
                "environment": env_arg or "",
                "spec": spec,
            }}
            rc = subprocess.call([{sys.executable!r}, "-c", {capture_fixture_code!r}, json.dumps(cfg)])
            if rc != 0:
                sys.exit(rc)
        else:
            Path(audit_path).write_text(
                json.dumps({{
                    "run_token": {run_token!r},
                    "base_url": base_url_arg,
                    "expected_sha": expected_sha_arg,
                    "environment": env_arg,
                }}),
                encoding="utf-8",
            )
    sys.exit({capture_exit})
if args[:3] == ["run", "python", "delivery_toolchain/e2e/build_visual_approval_receipt.py"]:
    if {run_real_receipt!r}:
        log("receipt")
        os.execv({sys.executable!r}, [{sys.executable!r}, {real_receipt_script!r}, *args[3:]])
    audit_arg = flag(args[3:], "--audit")
    output_arg = flag(args[3:], "--output")
    audit_exists = bool(audit_arg and Path(audit_arg).is_file())
    audit_sha = None
    audit_payload = None
    if audit_exists:
        raw = Path(audit_arg).read_bytes()
        audit_sha = hashlib.sha256(raw).hexdigest()
        try:
            audit_payload = json.loads(raw.decode("utf-8"))
        except Exception:
            audit_payload = None
    log(
        "receipt",
        audit_path=audit_arg,
        output_path=output_arg,
        audit_exists=audit_exists,
        audit_sha256=audit_sha,
        audit_payload=audit_payload,
    )
    if {receipt_exit} == 0 and output_arg:
        Path(output_arg).parent.mkdir(parents=True, exist_ok=True)
        Path(output_arg).write_text(json.dumps({{"audit_sha256": audit_sha}}), encoding="utf-8")
    sys.exit({receipt_exit})
log("unexpected")
sys.exit(97)
"""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    for name in ("uv", "node"):
        path = bin_dir / name
        path.write_text(stand_in, encoding="utf-8")
        path.chmod(0o755)
    result = subprocess.run(
        ["bash", "--noprofile", "--norc"],
        input=block,
        cwd=tmp_path,
        env={
            "PATH": f"{bin_dir}:/usr/bin:/bin", "HOME": str(tmp_path), "LANG": "C.UTF-8",
            **({"ODP_VISUAL_AUDIT_USERNAME": RUNBOOK_USERNAME,
                "ODP_VISUAL_AUDIT_PASSWORD": RUNBOOK_PASSWORD} if credentials is None else credentials),
        },
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    sent = [json.loads(line) for line in requests.read_text(encoding="utf-8").splitlines()]
    parsed_invocations = [
        json.loads(line) for line in invocations.read_text(encoding="utf-8").splitlines()
    ]
    return _RunbookRun(
        result=result,
        calls=calls.read_text(encoding="utf-8").splitlines(),
        invocations=parsed_invocations,
        sent=sent,
        out_dir=out_dir,
        run_token=run_token,
    )


def _run_runbook(
    tmp_path: Path,
    **kwargs: Any,
) -> tuple[subprocess.CompletedProcess[str], list[str], list[dict[str, Any]]]:
    run = _run_runbook_detailed(tmp_path, **kwargs)
    return run.result, run.calls, run.sent


def _assert_runbook_end_to_end_handoff(
    run: _RunbookRun, *, expected_sha: str = RUNBOOK_SHA
) -> None:
    from product_ops.deployment.staging_lifecycle import STAGING_WEB_PUBLIC_ORIGIN

    assert run.result.returncode == 0, run.result.stderr
    assert run.calls == ["preflight", "capture", "receipt"]
    assert len(run.invocations) == 3
    preflight_inv, capture_inv, receipt_inv = run.invocations
    assert preflight_inv["exe"] == "uv"
    assert preflight_inv["args"] == ["run", "python", "-"]
    assert {row["origin"] for row in run.sent} == {STAGING_WEB_PUBLIC_ORIGIN}

    expected_audit = run.out_dir / "staging-business-visual-audit.json"
    expected_receipt = run.out_dir / "tier1-visual-approval-receipt.json"
    assert capture_inv["exe"] == "node"
    assert capture_inv["args"] == [
        "delivery_toolchain/e2e/capture_visual_audit.mjs",
        "--base-url",
        STAGING_WEB_PUBLIC_ORIGIN,
        "--expected-sha",
        expected_sha,
        "--output-dir",
        str(run.out_dir),
        "--environment",
        "staging",
    ]
    assert expected_audit.is_file()
    expected_audit_sha = hashlib.sha256(expected_audit.read_bytes()).hexdigest()

    assert receipt_inv["exe"] == "uv"
    assert receipt_inv["args"] == [
        "run",
        "python",
        "delivery_toolchain/e2e/build_visual_approval_receipt.py",
        "--audit",
        str(expected_audit),
        "--output",
        str(expected_receipt),
    ]
    assert receipt_inv["audit_exists"] is True
    assert receipt_inv["audit_sha256"] == expected_audit_sha
    assert receipt_inv["audit_payload"] == {
        "run_token": run.run_token,
        "base_url": STAGING_WEB_PUBLIC_ORIGIN,
        "expected_sha": expected_sha,
        "environment": "staging",
    }
    assert expected_receipt.is_file()


def _assert_runbook_output_is_deidentified(result: subprocess.CompletedProcess[str]) -> None:
    output = result.stdout + result.stderr
    for forbidden in (
        RUNBOOK_USERNAME,
        RUNBOOK_PASSWORD,
        RUNBOOK_COOKIE,
        RUNBOOK_CANARY,
        RUNBOOK_OTHER_SHA,
        RUNBOOK_ACCOUNT_ID,
        "synthetic-other-account",
        "synthetic-rotated-session",
        "Traceback",
    ):
        assert forbidden not in output, output


def test_visual_audit_runbook_preserves_injected_credentials(tmp_path: Path) -> None:
    text = VISUAL_AUDIT_RUNBOOK.read_text(encoding="utf-8")
    for name in ("ODP_VISUAL_AUDIT_USERNAME", "ODP_VISUAL_AUDIT_PASSWORD"):
        # Check the entire manual, not only the extracted executable section.
        assert f"export {name}=" not in text
        assert f"{name}=\"<" not in text
    _result, _calls, sent = _run_runbook(tmp_path)
    assert sent[0]["body"] == {"username": RUNBOOK_USERNAME, "password": RUNBOOK_PASSWORD}


def test_visual_audit_runbook_unrelated_cookie_is_not_a_session(tmp_path: Path) -> None:
    reply = _runbook_reply(
        200,
        {"ok": True, "subject": RUNBOOK_USERNAME},
        set_cookies=["unrelated=synthetic-unrelated; Path=/; HttpOnly; Secure; SameSite=Lax"],
    )
    result, calls, sent = _run_runbook(tmp_path, replies={RUNBOOK_LOGIN: reply})
    assert result.returncode == 1
    assert calls == ["preflight"]
    assert [row["call"] for row in sent] == [RUNBOOK_LOGIN]
    _assert_runbook_output_is_deidentified(result)


def test_visual_audit_runbook_runs_each_step_only_after_the_previous_succeeds(
    tmp_path: Path,
) -> None:
    run = _run_runbook_detailed(tmp_path)
    _assert_runbook_end_to_end_handoff(run)

    assert [row["call"] for row in run.sent] == RUNBOOK_FULL_PREFLIGHT
    from product_ops.deployment.staging_lifecycle import STAGING_WEB_PUBLIC_ORIGIN

    assert RUNBOOK_ORIGIN == STAGING_WEB_PUBLIC_ORIGIN
    assert {row["origin"] for row in run.sent} == {STAGING_WEB_PUBLIC_ORIGIN}
    cookie = f"{RUNBOOK_COOKIE_NAME}={RUNBOOK_COOKIE}"
    assert [row["headers"].get("cookie") for row in run.sent] == [
        None, cookie, cookie, cookie, cookie, cookie,
    ]
    for row in run.sent:
        assert "authorization" not in row["headers"]
        assert "x-serverless-authorization" not in row["headers"]
    assert run.result.stdout.strip() == (
        "OK: release_identity(status=200) api=match web=match session_revocation=confirmed"
    )
    _assert_runbook_output_is_deidentified(run.result)


@pytest.mark.parametrize(
    ("target", "replacement", "stale_audit"),
    [
        pytest.param(
            '--base-url "${BASE_URL}"',
            '--base-url "https://stg-web.example.a.run.app"',
            False,
            id="direct-service-origin",
        ),
        pytest.param(
            '--base-url "${BASE_URL}"',
            '--base-url "https://other.example.invalid"',
            False,
            id="other-origin",
        ),
        pytest.param(
            '--expected-sha "${EXPECTED_SHA}"',
            f'--expected-sha "{RUNBOOK_OTHER_SHA}"',
            False,
            id="different-sha",
        ),
        pytest.param(
            '--environment "staging"',
            '--environment "local-synthetic"',
            False,
            id="wrong-env-local-synthetic",
        ),
        pytest.param(
            '--environment "staging"',
            '--environment "production"',
            False,
            id="wrong-env-production",
        ),
        pytest.param(
            '--audit "<輸出目錄>/staging-business-visual-audit.json"',
            '--audit "{other_audit}"',
            False,
            id="other-missing-audit-path",
        ),
        pytest.param(
            '--audit "<輸出目錄>/staging-business-visual-audit.json"',
            '--audit "{other_audit}"',
            True,
            id="other-stale-audit-path",
        ),
        pytest.param(
            '--output "<輸出目錄>/tier1-visual-approval-receipt.json"',
            '--output "{other_receipt}"',
            False,
            id="other-receipt-output-path",
        ),
    ],
)
def test_visual_audit_runbook_handoff_assertion_rejects_mismatched_cli_or_output(
    tmp_path: Path,
    target: str,
    replacement: str,
    stale_audit: bool,
) -> None:
    other_dir = tmp_path / "other"
    other_audit = other_dir / "other-audit.json"
    other_receipt = other_dir / "other-receipt.json"
    if stale_audit:
        other_dir.mkdir(parents=True, exist_ok=True)
        other_audit.write_text(
            json.dumps(
                {
                    "run_token": "stale-run-token",
                    "base_url": RUNBOOK_ORIGIN,
                    "expected_sha": RUNBOOK_SHA,
                    "environment": "staging",
                }
            ),
            encoding="utf-8",
        )
    block = _runbook_command_block()
    assert block.count(target) == 1
    mutated = block.replace(
        target,
        replacement.format(other_audit=other_audit, other_receipt=other_receipt),
    )
    run = _run_runbook_detailed(tmp_path, block=mutated)
    assert run.result.returncode == 0
    with pytest.raises(AssertionError):
        _assert_runbook_end_to_end_handoff(run)


@pytest.mark.parametrize(
    ("spec", "expected_exit", "expected_status", "expected_defect_substr", "expected_screenshot_sha"),
    [
        pytest.param(
            {
                "release_identity": {
                    "status": 200,
                    "body": {"release_sha": RUNBOOK_SHA, "web_release_sha": RUNBOOK_SHA},
                },
                "vdc_005_version_check": {
                    "api_release_sha": RUNBOOK_SHA,
                    "web_release_sha": RUNBOOK_SHA,
                },
            },
            0,
            "automated_approved",
            None,
            RUNBOOK_SHA,
            id="matching-control",
        ),
        pytest.param(
            {
                "release_identity": {
                    "status": 200,
                    "body": {"release_sha": RUNBOOK_OTHER_SHA, "web_release_sha": RUNBOOK_SHA},
                },
                "vdc_005_version_check": {
                    "api_release_sha": RUNBOOK_OTHER_SHA,
                    "web_release_sha": RUNBOOK_SHA,
                },
            },
            1,
            "automated_rejected",
            "api_release_sha differs from the audited release candidate",
            None,
            id="api-version-drifted",
        ),
        pytest.param(
            {
                "release_identity": {
                    "status": 200,
                    "body": {"release_sha": RUNBOOK_SHA, "web_release_sha": RUNBOOK_OTHER_SHA},
                },
                "vdc_005_version_check": {
                    "api_release_sha": RUNBOOK_SHA,
                    "web_release_sha": RUNBOOK_OTHER_SHA,
                },
            },
            1,
            "automated_rejected",
            "web_release_sha differs from the audited release candidate",
            None,
            id="web-version-drifted",
        ),
        pytest.param(
            {
                "release_identity": {
                    "status": 200,
                    "body": {"release_sha": RUNBOOK_OTHER_SHA, "web_release_sha": RUNBOOK_OTHER_SHA},
                },
                "vdc_005_version_check": {
                    "api_release_sha": RUNBOOK_OTHER_SHA,
                    "web_release_sha": RUNBOOK_OTHER_SHA,
                },
            },
            1,
            "automated_rejected",
            "api_release_sha differs from the audited release candidate",
            RUNBOOK_OTHER_SHA,
            id="both-versions-drifted",
        ),
        pytest.param(
            {
                "release_identity": {
                    "status": 503,
                    "body": {"error": {"code": "UPSTREAM_UNAVAILABLE"}},
                },
                "vdc_005_version_check": {
                    "api_release_sha": None,
                    "web_release_sha": None,
                },
            },
            1,
            "automated_rejected",
            "api_release_sha is unobserved in the release-identity response",
            None,
            id="capture-readback-503-unknown",
        ),
        pytest.param(
            {
                "release_identity": {
                    "status": 200,
                    "body": {"release_sha": RUNBOOK_SHA},
                },
                "vdc_005_version_check": {
                    "api_release_sha": RUNBOOK_SHA,
                    "web_release_sha": None,
                },
            },
            1,
            "automated_rejected",
            "web_release_sha is unobserved in the release-identity response",
            None,
            id="capture-readback-web-missing-unknown",
        ),
    ],
)
def test_visual_audit_runbook_real_receipt_builder_rejects_capture_version_drift_or_unknown(
    tmp_path: Path,
    spec: dict[str, Any],
    expected_exit: int,
    expected_status: str,
    expected_defect_substr: str | None,
    expected_screenshot_sha: str | None,
) -> None:
    from delivery_toolchain.e2e.check_product_grade_ci_gates import validate_remote_visual_approval
    from product_ops.deployment.staging_lifecycle import STAGING_WEB_PUBLIC_ORIGIN

    run = _run_runbook_detailed(
        tmp_path,
        capture_audit_spec=spec,
        run_real_receipt=True,
    )
    assert run.result.returncode == expected_exit
    assert run.calls == ["preflight", "capture", "receipt"]
    assert [row["call"] for row in run.sent] == RUNBOOK_FULL_PREFLIGHT
    _assert_runbook_output_is_deidentified(run.result)

    audit_path = run.out_dir / "staging-business-visual-audit.json"
    receipt_path = run.out_dir / "tier1-visual-approval-receipt.json"
    # Even when capture sees drift/unknown, it writes 18 PNGs + raw audit JSON;
    # Step 2 is what rejects the untrustworthy bundle.
    assert audit_path.is_file()
    assert len(list(run.out_dir.glob("*.png"))) == 18
    assert receipt_path.is_file()

    receipt = json.loads(receipt_path.read_text(encoding="utf-8"))
    assert receipt["status"] == expected_status
    assert receipt["audit_base_url"] == STAGING_WEB_PUBLIC_ORIGIN
    assert receipt["audit_environment"] == "staging"
    assert receipt["inputs"]["audit"]["path"] == str(audit_path.resolve())
    assert receipt["inputs"]["audit"]["sha256"] == hashlib.sha256(audit_path.read_bytes()).hexdigest()
    assert all(shot["release_sha"] == expected_screenshot_sha for shot in receipt["screenshots"])

    gate_errors = validate_remote_visual_approval(
        receipt_path, expected_release_sha=RUNBOOK_SHA, tier="tier1"
    )
    if expected_defect_substr is None:
        assert receipt["defects"] == []
        assert gate_errors == []
    else:
        assert expected_defect_substr in receipt["defects"]
        assert gate_errors
        if spec["release_identity"]["status"] == 503:
            assert receipt["api_release_sha"] is None
            assert receipt["web_release_sha"] is None
            assert receipt["release_identity_observation"]["api_release_sha"] == "unobserved"
            assert receipt["release_identity_observation"]["web_release_sha"] == "unobserved"
            assert "web_release_sha is unobserved in the release-identity response" in receipt["defects"]
        elif spec["vdc_005_version_check"]["api_release_sha"] == RUNBOOK_OTHER_SHA and (
            spec["vdc_005_version_check"]["web_release_sha"] == RUNBOOK_OTHER_SHA
        ):
            assert "web_release_sha differs from the audited release candidate" in receipt["defects"]
        elif spec["vdc_005_version_check"]["web_release_sha"] is None:
            assert receipt["web_release_sha"] is None


@pytest.mark.parametrize(
    ("replies", "expected_calls", "expected_error"),
    [
        *(
            pytest.param(
                {RUNBOOK_IDENTITY: reply},
                RUNBOOK_FULL_PREFLIGHT,
                f"release_identity(status={status}) api={api} web={web} session_revocation=confirmed",
                id=f"identity-{label}",
            )
            for label, reply, status, api, web in (
                ("api-mismatch", _runbook_reply(200, _runbook_identity(release_sha=RUNBOOK_OTHER_SHA)), 200, "mismatch", "match"),
                ("web-mismatch", _runbook_reply(200, _runbook_identity(web_release_sha=RUNBOOK_OTHER_SHA)), 200, "match", "mismatch"),
                ("api-missing", _runbook_reply(200, _runbook_identity(release_sha=...)), 200, "missing", "match"),
                ("web-null", _runbook_reply(200, _runbook_identity(web_release_sha=None)), 200, "match", "missing"),
                ("not-an-object", _runbook_reply(200, [RUNBOOK_CANARY]), 200, "missing", "missing"),
                ("unreadable", _runbook_reply(200, f"<html>{RUNBOOK_CANARY}"), 200, "missing", "missing"),
                ("503-with-matching-body", _runbook_reply(503, _runbook_identity()), 503, "match", "match"),
                ("201-with-matching-body", _runbook_reply(201, _runbook_identity()), 201, "match", "match"),
                ("redirect", _runbook_reply(307), 307, "missing", "missing"),
                ("transport-error", RUNBOOK_TRANSPORT_ERROR, 0, "missing", "missing"),
            )
        ),
        pytest.param(
            {RUNBOOK_LOGIN: _runbook_reply(401)},
            [RUNBOOK_LOGIN],
            "login=failed(status=401) session_revocation=not_needed",
            id="login-refused",
        ),
        pytest.param(
            {RUNBOOK_LOGIN: _runbook_reply(503)},
            [RUNBOOK_LOGIN],
            "login=failed(status=503) session_revocation=unconfirmed",
            id="login-503",
        ),
        pytest.param(
            {RUNBOOK_LOGIN: RUNBOOK_TRANSPORT_ERROR},
            [RUNBOOK_LOGIN],
            "login=failed(status=0) session_revocation=unconfirmed",
            id="login-transport-error",
        ),
        pytest.param(
            {RUNBOOK_LOGIN: _runbook_reply(200)},
            [RUNBOOK_LOGIN],
            "login=failed(status=200) session_revocation=unconfirmed",
            id="login-without-session",
        ),
        pytest.param(
            {RUNBOOK_LOGIN: _runbook_reply(303, cookie=True),
             RUNBOOK_REPLAY: [_runbook_session(), _runbook_reply(401)]},
            [RUNBOOK_LOGIN, RUNBOOK_REPLAY, RUNBOOK_LOGOUT, RUNBOOK_REPLAY],
            "login=failed(status=303) session_revocation=unconfirmed(before=200,logout=200,replay=401)",
            id="login-redirect-still-revokes",
        ),
        *(
            pytest.param(
                {call: reply},
                RUNBOOK_FULL_PREFLIGHT,
                "release_identity(status=200) api=match web=match "
                f"session_revocation=unconfirmed(before=200,logout={logout},replay={replay})",
                id=f"revocation-{label}",
            )
            for label, call, reply, logout, replay in (
                ("logout-503", RUNBOOK_LOGOUT, _runbook_reply(503), 503, 401),
                ("logout-403", RUNBOOK_LOGOUT, _runbook_reply(403), 403, 401),
                ("logout-redirect", RUNBOOK_LOGOUT, _runbook_reply(307), 307, 401),
                ("logout-not-ok", RUNBOOK_LOGOUT, _runbook_reply(200, {"ok": False}), 200, 401),
                ("logout-transport-error", RUNBOOK_LOGOUT, RUNBOOK_TRANSPORT_ERROR, 0, 401),
                ("session-still-alive", RUNBOOK_REPLAY, _runbook_reply(200), 200, 200),
                ("replay-503", RUNBOOK_REPLAY, _runbook_reply(503), 200, 503),
                ("replay-transport-error", RUNBOOK_REPLAY, RUNBOOK_TRANSPORT_ERROR, 200, 0),
            )
        ),
    ],
)
def test_visual_audit_runbook_preflight_failure_never_captures_or_builds_a_receipt(
    tmp_path: Path,
    replies: dict[str, Any],
    expected_calls: list[str],
    expected_error: str,
) -> None:
    result, calls, sent = _run_runbook(tmp_path, replies=replies)

    assert calls == ["preflight"]
    assert result.returncode == 1
    assert [row["call"] for row in sent] == expected_calls
    assert result.stdout == ""
    assert result.stderr.strip() == f"STOP: {expected_error}"
    _assert_runbook_output_is_deidentified(result)


@pytest.mark.parametrize("login_body", [
    {"ok": False, "subject": RUNBOOK_USERNAME},
    {"ok": True, "subject": "synthetic-other-account"},
    {"ok": True},
])
def test_visual_audit_runbook_rejects_unconfirmed_login_but_still_cleans_up(
    tmp_path: Path, login_body: dict[str, Any],
) -> None:
    result, calls, sent = _run_runbook(tmp_path, replies={
        RUNBOOK_LOGIN: _runbook_reply(200, login_body, cookie=True),
        RUNBOOK_REPLAY: [_runbook_session(), _runbook_reply(401)],
    })
    assert result.returncode == 1
    assert calls == ["preflight"]
    assert [row["call"] for row in sent] == [
        RUNBOOK_LOGIN, RUNBOOK_REPLAY, RUNBOOK_LOGOUT, RUNBOOK_REPLAY,
    ]
    assert result.stderr.strip() == (
        "STOP: login=failed(status=200) "
        "session_revocation=unconfirmed(before=200,logout=200,replay=401)"
    )
    _assert_runbook_output_is_deidentified(result)


@pytest.mark.parametrize("field", ["ODP_VISUAL_AUDIT_USERNAME", "ODP_VISUAL_AUDIT_PASSWORD"])
@pytest.mark.parametrize("value", [None, ""], ids=["missing", "empty"])
def test_visual_audit_runbook_missing_credentials_make_zero_requests(
    tmp_path: Path, field: str, value: str | None,
) -> None:
    credentials = {"ODP_VISUAL_AUDIT_USERNAME": RUNBOOK_USERNAME,
                   "ODP_VISUAL_AUDIT_PASSWORD": RUNBOOK_PASSWORD}
    credentials.pop(field)
    if value is not None:
        credentials[field] = value
    result, calls, sent = _run_runbook(tmp_path, credentials=credentials)
    assert (result.returncode, calls, sent) == (1, ["preflight"], [])
    assert result.stderr.strip() == "STOP: input=missing_or_invalid"
    _assert_runbook_output_is_deidentified(result)


@pytest.mark.parametrize(
    ("sessions", "error", "version_read"),
    [
        pytest.param([_runbook_reply(401)] * 3, "session=invalid(status=401)", False,
                     id="invalid-from-login-logout-noop-and-401"),
        pytest.param([_runbook_reply(503), _runbook_reply(401), _runbook_reply(401)],
                     "session=invalid(status=503)", False, id="initial-unavailable"),
        pytest.param([RUNBOOK_TRANSPORT_ERROR, _runbook_reply(401), _runbook_reply(401)],
                     "session=invalid(status=0)", False, id="initial-transport-error"),
        *[pytest.param([_runbook_session(value), _runbook_session(), _runbook_reply(401)],
                       "session=invalid(status=200)", False, id=f"invalid-subject-{label}")
          for label, value in (("missing", None), ("empty", ""), ("blank", " "), ("type", 5))],
        pytest.param([_runbook_session(), _runbook_reply(401), _runbook_reply(401)],
                     "session_revocation=unconfirmed(before=401,logout=200,replay=401)", True,
                     id="expired-before-logout-noop-and-401"),
        pytest.param([_runbook_session(), _runbook_session("synthetic-other-account"), _runbook_reply(401)],
                     "session_revocation=unconfirmed(before=200,logout=200,replay=401)", True,
                     id="subject-changed-before-logout"),
        pytest.param([_runbook_session(), RUNBOOK_TRANSPORT_ERROR, _runbook_reply(401)],
                     "session_revocation=unconfirmed(before=0,logout=200,replay=401)", True,
                     id="unavailable-before-logout"),
    ],
)
def test_visual_audit_runbook_requires_the_same_valid_session_before_revocation(
    tmp_path: Path, sessions: list[dict[str, Any]], error: str, version_read: bool,
) -> None:
    result, calls, sent = _run_runbook(tmp_path, replies={RUNBOOK_REPLAY: sessions})
    assert result.returncode == 1
    assert calls == ["preflight"]
    expected = RUNBOOK_FULL_PREFLIGHT if version_read else [
        RUNBOOK_LOGIN, RUNBOOK_REPLAY, RUNBOOK_REPLAY, RUNBOOK_LOGOUT, RUNBOOK_REPLAY,
    ]
    assert [row["call"] for row in sent] == expected
    assert error in result.stderr
    assert "session_revocation=unconfirmed" in result.stderr
    _assert_runbook_output_is_deidentified(result)


@pytest.mark.parametrize(
    ("set_cookies", "expected_prefix"),
    [
        # Out-of-scope Path / Domain
        pytest.param([f"{RUNBOOK_COOKIE_NAME}={RUNBOOK_COOKIE}; Path=/auth; HttpOnly; Secure; SameSite=Lax"], "cookie=invalid", id="path-auth"),
        pytest.param([f"{RUNBOOK_COOKIE_NAME}={RUNBOOK_COOKIE}; Path=/login; HttpOnly; Secure; SameSite=Lax"], "cookie=invalid", id="path-login"),
        pytest.param([f"{RUNBOOK_COOKIE_NAME}={RUNBOOK_COOKIE}; HttpOnly; Secure; SameSite=Lax"], "cookie=invalid", id="missing-path"),
        pytest.param([f"{RUNBOOK_COOKIE_NAME}={RUNBOOK_COOKIE}; Path=/; Domain=console-staging.oday-plus.com.tw; HttpOnly; Secure; SameSite=Lax"], "cookie=invalid", id="domain-exact"),
        pytest.param([f"{RUNBOOK_COOKIE_NAME}={RUNBOOK_COOKIE}; Path=/; Domain=.oday-plus.com.tw; HttpOnly; Secure; SameSite=Lax"], "cookie=invalid", id="domain-wildcard"),
        pytest.param([f"{RUNBOOK_COOKIE_NAME}={RUNBOOK_COOKIE}; Path=/; Domain; HttpOnly; Secure; SameSite=Lax"], "cookie=invalid", id="domain-flag"),
        # Missing or invalid required attributes
        pytest.param([f"{RUNBOOK_COOKIE_NAME}={RUNBOOK_COOKIE}; Path=/; HttpOnly; SameSite=Lax"], "cookie=invalid", id="missing-secure"),
        pytest.param([f"{RUNBOOK_COOKIE_NAME}={RUNBOOK_COOKIE}; Path=/; HttpOnly; Secure=false; SameSite=Lax"], "cookie=invalid", id="valued-secure"),
        pytest.param([f"{RUNBOOK_COOKIE_NAME}={RUNBOOK_COOKIE}; Path=/; Secure; SameSite=Lax"], "cookie=invalid", id="missing-httponly"),
        pytest.param([f"{RUNBOOK_COOKIE_NAME}={RUNBOOK_COOKIE}; Path=/; HttpOnly=false; Secure; SameSite=Lax"], "cookie=invalid", id="valued-httponly"),
        pytest.param([f"{RUNBOOK_COOKIE_NAME}={RUNBOOK_COOKIE}; Path=/; HttpOnly; Secure"], "cookie=invalid", id="missing-samesite"),
        pytest.param([f"{RUNBOOK_COOKIE_NAME}={RUNBOOK_COOKIE}; Path=/; HttpOnly; Secure; SameSite=None"], "cookie=invalid", id="samesite-none"),
        pytest.param([f"{RUNBOOK_COOKIE_NAME}={RUNBOOK_COOKIE}; Path=/; HttpOnly; Secure; SameSite=Strict"], "cookie=invalid", id="samesite-strict"),
        pytest.param([f"{RUNBOOK_COOKIE_NAME}=; Path=/; HttpOnly; Secure; SameSite=Lax"], "cookie=invalid", id="empty-value"),
        pytest.param([f"{RUNBOOK_COOKIE_NAME}={RUNBOOK_COOKIE}; Path=/; Max-Age=0; HttpOnly; Secure; SameSite=Lax"], "cookie=invalid", id="max-age-zero"),
        pytest.param([f"{RUNBOOK_COOKIE_NAME}={RUNBOOK_COOKIE}; Path=/; Max-Age=-1; HttpOnly; Secure; SameSite=Lax"], "cookie=invalid", id="max-age-negative"),
        pytest.param([f"{RUNBOOK_COOKIE_NAME}={RUNBOOK_COOKIE}; Path=/; Max-Age=abc; HttpOnly; Secure; SameSite=Lax"], "cookie=invalid", id="max-age-non-numeric"),
        pytest.param([f"{RUNBOOK_COOKIE_NAME}={RUNBOOK_COOKIE}; Path=/; Expires=Thu, 01 Jan 1970 00:00:00 GMT; HttpOnly; Secure; SameSite=Lax"], "cookie=invalid", id="expires-past"),
        pytest.param([f"{RUNBOOK_COOKIE_NAME}={RUNBOOK_COOKIE}; Path=/; Path=/auth; HttpOnly; Secure; SameSite=Lax"], "cookie=invalid", id="duplicate-path-attr"),
        pytest.param([f"{RUNBOOK_COOKIE_NAME}={RUNBOOK_COOKIE}; Path=/; HttpOnly; Secure; SameSite=Lax; SameSite=None"], "cookie=invalid", id="duplicate-samesite-attr"),
        pytest.param([f"{RUNBOOK_COOKIE_NAME}={RUNBOOK_COOKIE}; Path=/; HttpOnly; Secure; Secure; SameSite=Lax"], "cookie=invalid", id="duplicate-secure-flag"),
        pytest.param([f"__host-oday_web_session={RUNBOOK_COOKIE}; Path=/; HttpOnly; Secure; SameSite=Lax"], "login=failed", id="case-mismatch-name"),
        # Duplicate __Host-oday_web_session headers / comma-folded duplicate
        pytest.param([RUNBOOK_VALID_SET_COOKIE, RUNBOOK_VALID_SET_COOKIE], "cookie=duplicate", id="duplicate-identical"),
        pytest.param(
            [
                RUNBOOK_VALID_SET_COOKIE,
                f"{RUNBOOK_COOKIE_NAME}=synthetic-rotated-session; Path=/; Max-Age=28800; HttpOnly; Secure; SameSite=Lax",
            ],
            "cookie=duplicate",
            id="duplicate-different-values",
        ),
        pytest.param(
            [
                RUNBOOK_VALID_SET_COOKIE,
                f"{RUNBOOK_COOKIE_NAME}={RUNBOOK_COOKIE}; Path=/auth; HttpOnly; Secure; SameSite=Lax",
            ],
            "cookie=duplicate",
            id="duplicate-valid-and-invalid",
        ),
        pytest.param(
            [f"{RUNBOOK_VALID_SET_COOKIE}, {RUNBOOK_COOKIE_NAME}=synthetic-rotated-session; Path=/; HttpOnly; Secure; SameSite=Lax"],
            "cookie=invalid",
            id="comma-folded-duplicate",
        ),
    ],
)
def test_visual_audit_runbook_rejects_non_contract_or_duplicate_web_session_cookies(
    tmp_path: Path, set_cookies: list[str], expected_prefix: str,
) -> None:
    login = _runbook_reply(
        200, {"ok": True, "subject": RUNBOOK_USERNAME}, set_cookies=set_cookies
    )
    result, calls, sent = _run_runbook(tmp_path, replies={RUNBOOK_LOGIN: login})
    assert result.returncode == 1
    assert calls == ["preflight"]
    assert [row["call"] for row in sent] == [RUNBOOK_LOGIN]
    assert result.stdout == ""
    assert f"STOP: {expected_prefix}(status=200) session_revocation=unconfirmed" == result.stderr.strip()
    _assert_runbook_output_is_deidentified(result)


@pytest.mark.parametrize(
    ("set_cookies", "expected_prefix"),
    [
        pytest.param(
            [f"{RUNBOOK_COOKIE_NAME}={RUNBOOK_COOKIE}; Path=/auth; HttpOnly; Secure; SameSite=Lax"],
            "cookie=invalid",
            id="401-with-invalid-cookie",
        ),
        pytest.param(
            [RUNBOOK_VALID_SET_COOKIE, RUNBOOK_VALID_SET_COOKIE],
            "cookie=duplicate",
            id="401-with-duplicate-cookie",
        ),
    ],
)
def test_visual_audit_runbook_401_with_invalid_or_duplicate_cookie_is_unconfirmed(
    tmp_path: Path, set_cookies: list[str], expected_prefix: str,
) -> None:
    login = _runbook_reply(401, set_cookies=set_cookies)
    result, calls, sent = _run_runbook(tmp_path, replies={RUNBOOK_LOGIN: login})
    assert result.returncode == 1
    assert calls == ["preflight"]
    assert [row["call"] for row in sent] == [RUNBOOK_LOGIN]
    assert result.stdout == ""
    assert result.stderr.strip() == f"STOP: {expected_prefix}(status=401) session_revocation=unconfirmed"
    _assert_runbook_output_is_deidentified(result)


def test_visual_audit_runbook_accepts_valid_contract_cookie_variants(tmp_path: Path) -> None:
    future_expires = (
        datetime.datetime.now(datetime.UTC) + datetime.timedelta(hours=8)
    ).strftime("%a, %d %b %Y %H:%M:%S GMT")
    login = _runbook_reply(
        200,
        {"ok": True, "subject": RUNBOOK_USERNAME},
        set_cookies=[
            f"{RUNBOOK_COOKIE_NAME}={RUNBOOK_COOKIE}; path=/; max-age=28800; expires={future_expires}; httponly; secure; samesite=lax",
            "unrelated=synthetic-unrelated; Path=/; HttpOnly; Secure; SameSite=Lax",
        ],
    )
    result, calls, sent = _run_runbook(tmp_path, replies={RUNBOOK_LOGIN: login})
    assert result.returncode == 0, result.stderr
    assert calls == ["preflight", "capture", "receipt"]
    assert [row["call"] for row in sent] == RUNBOOK_FULL_PREFLIGHT
    assert all(
        row["headers"].get("cookie") == f"{RUNBOOK_COOKIE_NAME}={RUNBOOK_COOKIE}"
        for row in sent[1:]
    )
    assert result.stdout.strip() == (
        "OK: release_identity(status=200) api=match web=match session_revocation=confirmed"
    )
    _assert_runbook_output_is_deidentified(result)


@pytest.mark.parametrize("call", [RUNBOOK_IDENTITY, RUNBOOK_LOGOUT, RUNBOOK_REPLAY])
def test_visual_audit_runbook_never_switches_cookie_during_version_or_revocation(
    tmp_path: Path, call: str,
) -> None:
    # The login also sets an unrelated cookie. Later answers attempt to replace or
    # delete the Web cookie; every request must still replay the original one.
    login = _runbook_reply(
        200,
        {"ok": True, "subject": RUNBOOK_USERNAME},
        set_cookies=[
            RUNBOOK_VALID_SET_COOKIE,
            "unrelated=synthetic-unrelated; Path=/; HttpOnly; Secure; SameSite=Lax",
        ],
    )
    replacement = [
        f"{RUNBOOK_COOKIE_NAME}=synthetic-rotated-session; Path=/; Max-Age=28800; HttpOnly; Secure; SameSite=Lax"
    ]
    answers = json.loads(json.dumps(RUNBOOK_PASSING_REPLIES))
    target = answers[call][0] if call == RUNBOOK_REPLAY else answers[call]
    target["set_cookies"] = replacement
    answers[RUNBOOK_LOGIN] = login
    result, calls, sent = _run_runbook(tmp_path, replies=answers)
    assert result.returncode == 0, result.stderr
    assert calls == ["preflight", "capture", "receipt"]
    assert [row["call"] for row in sent] == RUNBOOK_FULL_PREFLIGHT
    assert all(row["headers"].get("cookie") == f"{RUNBOOK_COOKIE_NAME}={RUNBOOK_COOKIE}"
               for row in sent[1:])
    _assert_runbook_output_is_deidentified(result)


@pytest.mark.parametrize(("field", "old_value"), [
    pytest.param("EXPECTED_SHA", RUNBOOK_SHA, id="readonly-sha-same"),
    pytest.param("EXPECTED_SHA", RUNBOOK_OTHER_SHA, id="readonly-sha-stale"),
    pytest.param("BASE_URL", RUNBOOK_ORIGIN, id="readonly-origin-same"),
    pytest.param("BASE_URL", "https://other.example.invalid", id="readonly-origin-wrong"),
])
def test_visual_audit_runbook_setting_failure_makes_zero_calls(
    tmp_path: Path, field: str, old_value: str,
) -> None:
    # A real pre-existing exported readonly variable, not an emulated export result.
    block = (f"export {field}={shlex.quote(old_value)}\nreadonly {field}\n"
             f"{_runbook_command_block()}")
    result, calls, sent = _run_runbook(tmp_path, block=block)
    assert result.returncode != 0
    assert calls == []
    assert sent == []
    assert "readonly variable" in result.stderr
    _assert_runbook_output_is_deidentified(result)


@pytest.mark.parametrize("base_url", [
    "https://other.example.invalid",
    "https://stg-web.example.a.run.app",
    RUNBOOK_ORIGIN + ":443",
    RUNBOOK_ORIGIN + ":8443",
    RUNBOOK_ORIGIN + "/",
    RUNBOOK_ORIGIN + "/operator",
    RUNBOOK_ORIGIN + "?query=1",
    RUNBOOK_ORIGIN + "#fragment",
    RUNBOOK_ORIGIN.replace("https://", "https://user:pass@"),
    RUNBOOK_ORIGIN + "@other.example.invalid",
    RUNBOOK_ORIGIN + ".other.example.invalid",
    RUNBOOK_ORIGIN.replace(".tw", ".tw."),
    RUNBOOK_ORIGIN.replace("https://", "http://"),
    " " + RUNBOOK_ORIGIN,
    RUNBOOK_ORIGIN + "\n",
    "",
])
def test_visual_audit_runbook_wrong_origin_makes_zero_requests(
    tmp_path: Path, base_url: str,
) -> None:
    result, calls, sent = _run_runbook(tmp_path, base_url=base_url)
    assert (result.returncode, calls, sent) == (1, ["preflight"], [])
    assert result.stderr.strip() == "STOP: input=missing_or_invalid"
    _assert_runbook_output_is_deidentified(result)


@pytest.mark.parametrize(("username", "stored_username"), [
    (RUNBOOK_USERNAME.upper(), RUNBOOK_USERNAME),
    (" \t" + RUNBOOK_USERNAME + "\r\n", RUNBOOK_USERNAME),
    ("ｓｙｎｔｈｅｔｉｃ．ｖｉｅｗｅｒ", RUNBOOK_USERNAME),
    ("\ufeff\u00a0ＳＹＮＴＨＥＴＩＣ．ＶＩＥＷＥＲ\u3000", RUNBOOK_USERNAME),
    (RUNBOOK_USERNAME, RUNBOOK_USERNAME.upper()),
    (" \tＳＹＮＴＨＥＴＩＣ．ＶＩＥＷＥＲ\n", "Synthetic.Viewer"),
])
def test_visual_audit_runbook_accepts_official_equivalent_username_spellings(
    tmp_path: Path, username: str, stored_username: str,
) -> None:
    result, calls, sent = _run_runbook(tmp_path, credentials={
        "ODP_VISUAL_AUDIT_USERNAME": username, "ODP_VISUAL_AUDIT_PASSWORD": RUNBOOK_PASSWORD,
    }, replies={RUNBOOK_LOGIN: _runbook_reply(200, {"ok": True, "subject": stored_username}, cookie=True)})
    assert result.returncode == 0, result.stderr
    assert calls == ["preflight", "capture", "receipt"]
    assert [row["call"] for row in sent] == RUNBOOK_FULL_PREFLIGHT
    # Do not change what the official login receives; normalize only for comparison.
    assert sent[0]["body"] == {"username": username, "password": RUNBOOK_PASSWORD}
    assert all(row["headers"].get("cookie") == f"{RUNBOOK_COOKIE_NAME}={RUNBOOK_COOKIE}"
               for row in sent[1:])
    assert username not in result.stdout + result.stderr
    assert stored_username not in result.stdout + result.stderr
    _assert_runbook_output_is_deidentified(result)


@pytest.mark.parametrize(("username", "stored_username"), [
    (RUNBOOK_USERNAME, "synthetic-other-account"),
    ("strasse", "straße"),  # casefold would equate these; lower() must not.
    (RUNBOOK_USERNAME, "ｓｙｎｔｈｅｔｉｃ．ｖｉｅｗｅｒ"),  # No NFKC on the stored name.
    (RUNBOOK_USERNAME, " " + RUNBOOK_USERNAME),  # No trim on the stored name.
    ("\u0085" + RUNBOOK_USERNAME, RUNBOOK_USERNAME),  # Python-only strip whitespace.
    ("\u001c" + RUNBOOK_USERNAME, RUNBOOK_USERNAME),
])
def test_visual_audit_runbook_does_not_broaden_official_username_equivalence(
    tmp_path: Path, username: str, stored_username: str,
) -> None:
    result, calls, sent = _run_runbook(tmp_path, credentials={
        "ODP_VISUAL_AUDIT_USERNAME": username, "ODP_VISUAL_AUDIT_PASSWORD": RUNBOOK_PASSWORD,
    }, replies={
        RUNBOOK_LOGIN: _runbook_reply(200, {"ok": True, "subject": stored_username}, cookie=True),
        RUNBOOK_REPLAY: [_runbook_session(), _runbook_reply(401)],
    })
    assert (result.returncode, calls) == (1, ["preflight"])
    assert [row["call"] for row in sent] == [
        RUNBOOK_LOGIN, RUNBOOK_REPLAY, RUNBOOK_LOGOUT, RUNBOOK_REPLAY,
    ]
    assert "STOP: login=failed" in result.stderr
    assert "session_revocation=unconfirmed" in result.stderr
    assert all(row["headers"].get("cookie") == f"{RUNBOOK_COOKIE_NAME}={RUNBOOK_COOKIE}"
               for row in sent[1:])
    assert username not in result.stdout + result.stderr
    assert stored_username not in result.stdout + result.stderr
    _assert_runbook_output_is_deidentified(result)


@pytest.mark.parametrize(("replies", "error", "expected_calls"), [
    pytest.param({RUNBOOK_REPLAY: [_runbook_reply(401)] * 3}, "session=invalid(status=401)",
                 [RUNBOOK_LOGIN, RUNBOOK_REPLAY, RUNBOOK_REPLAY, RUNBOOK_LOGOUT, RUNBOOK_REPLAY],
                 id="invalid-session"),
    pytest.param({RUNBOOK_LOGOUT: _runbook_reply(503)},
                 "session_revocation=unconfirmed(before=200,logout=503,replay=401)",
                 RUNBOOK_FULL_PREFLIGHT, id="revocation-failed"),
])
def test_visual_audit_runbook_equivalent_username_does_not_bypass_session_checks(
    tmp_path: Path, replies: dict[str, Any], error: str, expected_calls: list[str],
) -> None:
    result, calls, sent = _run_runbook(tmp_path, credentials={
        "ODP_VISUAL_AUDIT_USERNAME": " ＳＹＮＴＨＥＴＩＣ．ＶＩＥＷＥＲ ",
        "ODP_VISUAL_AUDIT_PASSWORD": RUNBOOK_PASSWORD,
    }, replies=replies)
    assert (result.returncode, calls) == (1, ["preflight"])
    assert [row["call"] for row in sent] == expected_calls
    assert error in result.stderr
    assert "session_revocation=unconfirmed" in result.stderr
    assert all(row["headers"].get("cookie") == f"{RUNBOOK_COOKIE_NAME}={RUNBOOK_COOKIE}"
               for row in sent[1:])
    _assert_runbook_output_is_deidentified(result)


@pytest.mark.parametrize("username", [" \t\r\n", "\ufeff", "\u3000\u00a0"])
def test_visual_audit_runbook_normalized_empty_username_makes_zero_requests(
    tmp_path: Path, username: str,
) -> None:
    result, calls, sent = _run_runbook(tmp_path, credentials={
        "ODP_VISUAL_AUDIT_USERNAME": username, "ODP_VISUAL_AUDIT_PASSWORD": RUNBOOK_PASSWORD,
    })
    assert (result.returncode, calls, sent) == (1, ["preflight"], [])
    assert result.stderr.strip() == "STOP: input=missing_or_invalid"
    _assert_runbook_output_is_deidentified(result)


@pytest.mark.parametrize("expected_sha", [RUNBOOK_OTHER_SHA.upper(), "", "a" * 39, "a" * 41, " " * 40])
def test_visual_audit_runbook_refuses_an_invalid_candidate_before_signing_in(
    tmp_path: Path, expected_sha: str,
) -> None:
    result, calls, sent = _run_runbook(tmp_path, expected_sha=expected_sha)

    assert (result.returncode, calls, sent) == (1, ["preflight"], [])
    assert result.stderr.strip() == "STOP: expected_sha=invalid"


@pytest.mark.parametrize(
    ("capture_exit", "receipt_exit", "expected_calls", "expected_exit"),
    [
        pytest.param(3, 0, ["preflight", "capture"], 3, id="capture-failed"),
        pytest.param(4, 0, ["preflight", "capture"], 4, id="capture-refused-admin"),
        pytest.param(0, 1, ["preflight", "capture", "receipt"], 1, id="receipt-rejected"),
    ],
)
def test_visual_audit_runbook_later_failures_stop_the_chain_and_surface_their_exit_code(
    tmp_path: Path, capture_exit: int, receipt_exit: int, expected_calls: list[str], expected_exit: int
) -> None:
    result, calls, _sent = _run_runbook(
        tmp_path, capture_exit=capture_exit, receipt_exit=receipt_exit
    )

    assert calls == expected_calls
    assert result.returncode == expected_exit


@pytest.mark.parametrize(
    ("chained", "unchained", "scenario", "expected_calls"),
    [
        pytest.param(
            "<<'PY' &&",
            "<<'PY'",
            {"replies": {RUNBOOK_IDENTITY: _runbook_reply(503)}},
            ["preflight", "capture", "receipt"],
            id="preflight-unchained",
        ),
        pytest.param(
            '--environment "staging" &&',
            '--environment "staging"',
            {"capture_exit": 3},
            ["preflight", "capture", "receipt"],
            id="capture-unchained",
        ),
    ],
)
def test_visual_audit_runbook_harness_exposes_a_block_that_keeps_going_after_failure(
    tmp_path: Path, chained: str, unchained: str, scenario: dict[str, Any], expected_calls: list[str]
) -> None:
    block = _runbook_command_block()
    assert block.count(chained) == 1

    result, calls, _sent = _run_runbook(
        tmp_path, block=block.replace(chained, unchained), **scenario
    )

    # Without the chain the block runs on and even reports overall success.
    assert calls == expected_calls
    assert result.returncode == 0


# ---------------------------------------------------------------------------
# Model lineage / MLflow aliases
# ---------------------------------------------------------------------------


def test_missing_forecastops_production_alias_blocks() -> None:
    """ForecastOps must always have a real approved production alias."""
    payload = models_payload()
    payload["items"][0]["aliases"] = ["challenger"]  # remove production
    routes = live_routes(**{"GET /api/v1/learninghub/models": response(200, payload)})

    _, report = run_gate(routes)

    assert "models:forecastops:production_alias" in blocker_names(report)
    blocker = next(
        b for b in report["blockers"] if b["check"] == "models:forecastops:production_alias"
    )
    assert blocker["dependency"] == "mlflow"


def test_ambiguous_forecastops_production_alias_blocks() -> None:
    """Exactly one forecastops production alias version is required."""
    payload = models_payload()
    duplicate = deepcopy(payload["items"][0])
    duplicate["version"] = "8"
    payload["items"].append(duplicate)
    routes = live_routes(**{"GET /api/v1/learninghub/models": response(200, payload)})

    _, report = run_gate(routes)

    assert "models:forecastops:production_alias" in blocker_names(report)


def test_fabricated_alias_for_governed_disabled_service_blocks() -> None:
    """Publishing a production alias for a governed-disabled service is forbidden.

    AVM/HeatZone/SiteScore must not have a production alias while they are
    governed-disabled; such an alias would be fabricated and constitutes a
    violation of the no-fake-alias acceptance criterion.
    """
    payload = models_payload()
    # Inject a fabricated AVM production alias into the registry payload.
    payload["items"].append(
        {
            "model_name": "dealroom_avm",
            "version": "1",
            "model_id": "dealroom_avm-1",
            "artifact_uri": "gs://odp-dev-artifacts/dealroom_avm/1",
            "dataset_snapshot_id": "snapshot-avm-FABRICATED",
            "feature_schema_version": "3",
            "label_version": "2",
            "stage": "production",
            "aliases": ["production"],
            "approved_by": "release-officer",
            "approved_at": "2026-07-25T09:00:00+00:00",
            "created_at": "2026-07-25T08:00:00+00:00",
            "metrics": {"rmse": 0.21},
        }
    )
    routes = live_routes(**{"GET /api/v1/learninghub/models": response(200, payload)})

    _, report = run_gate(routes)

    assert "models:avm:no_fabricated_alias" in blocker_names(report)
    blocker = next(
        b for b in report["blockers"] if b["check"] == "models:avm:no_fabricated_alias"
    )
    assert blocker["dependency"] == "mlflow"


def test_non_object_store_artifact_uri_blocks() -> None:
    payload = models_payload()
    payload["items"][0]["artifact_uri"] = "/var/local/models/forecast_revenue_interval/7"
    routes = live_routes(**{"GET /api/v1/learninghub/models": response(200, payload)})

    _, report = run_gate(routes)

    blocker = next(
        b for b in report["blockers"] if b["check"] == "models:forecastops:artifact_store"
    )
    assert blocker["dependency"] == "object-store"


def test_unapproved_forecastops_model_version_blocks_lineage() -> None:
    payload = models_payload()
    payload["items"][0]["approved_by"] = None
    payload["items"][0]["approved_at"] = None
    routes = live_routes(**{"GET /api/v1/learninghub/models": response(200, payload)})

    _, report = run_gate(routes)

    assert "models:forecastops:lineage" in blocker_names(report)


# ---------------------------------------------------------------------------
# Provider liveness
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("provider_id", gate.DEFAULT_REQUIRED_PROVIDER_IDS)
@pytest.mark.parametrize(
    "broken",
    [
        {"connectivity_healthy": False},
        {"authentication_accepted": False},
        {"response_valid": False},
        {"schema_valid": False},
        {"reason_code": "timeout"},
    ],
    ids=lambda broken: next(iter(broken)),
)
def test_each_required_provider_blocks_on_its_own_probe(provider_id, broken) -> None:
    """The probe is the only liveness evidence, so every provider needs its own.

    A good run in the retained history says nothing about the provider now.
    """
    readiness = readiness_payload()
    readiness["details"]["provider"]["probeEvidence"]["probes"] = [
        provider_probe(other, **(broken if other == provider_id else {}))
        for other in gate.DEFAULT_REQUIRED_PROVIDER_IDS
    ]
    history = history_payload()
    history["items"].append(
        {**history["items"][0], "provider_id": provider_id, "status": "SUCCEEDED",
         "data_status": "FRESH", "alerts": []}
    )

    _, report = run_gate(live_routes(**{
        "anon GET /readiness": response(200, readiness),
        "GET /api/v1/external-data/ingestion-runs?limit=100": response(200, history),
    }))

    assert blocker_names(report) == {f"runtime:provider_probe:{provider_id}"}
    assert report["blocking_dependencies"] == ["provider"]


def test_unhealthy_geocode_probe_blocks_on_provider() -> None:
    """Geocode liveness is proven by the surface that actually calls it."""
    readiness = readiness_payload()
    readiness["details"]["provider"]["probeEvidence"]["probes"] = [
        provider_probe(provider_id)
        if provider_id != "geocode.primary_api"
        else provider_probe(
            provider_id,
            connectivity_healthy=False,
            schema_valid=False,
            reason_code="schema_invalid",
        )
        for provider_id in gate.DEFAULT_REQUIRED_PROVIDER_IDS
    ]

    _, report = run_gate(live_routes(**{"anon GET /readiness": response(200, readiness)}))

    blocker = next(
        b
        for b in report["blockers"]
        if b["check"] == "runtime:provider_probe:geocode.primary_api"
    )
    assert blocker["dependency"] == "provider"
    assert "schema_invalid" in blocker["detail"]


def test_readiness_without_probe_evidence_for_a_required_provider_blocks() -> None:
    readiness = readiness_payload()
    readiness["details"]["provider"]["probeEvidence"]["probes"] = [
        probe
        for probe in readiness["details"]["provider"]["probeEvidence"]["probes"]
        if probe["provider_id"] != "geocode.primary_api"
    ]

    _, report = run_gate(live_routes(**{"anon GET /readiness": response(200, readiness)}))

    assert "runtime:provider_probe:geocode.primary_api" in blocker_names(report)
    assert "provider" in report["blocking_dependencies"]


def test_provider_aggregate_health_alone_cannot_carry_a_broken_provider() -> None:
    """The aggregate booleans stay green; only the per-provider probe fails."""
    readiness = readiness_payload()
    readiness["details"]["provider"]["probeEvidence"] = {}

    _, report = run_gate(live_routes(**{"anon GET /readiness": response(200, readiness)}))

    assert "runtime:provider" not in blocker_names(report)
    assert {
        f"runtime:provider_probe:{provider_id}"
        for provider_id in gate.DEFAULT_REQUIRED_PROVIDER_IDS
    } <= blocker_names(report)


def test_required_set_without_any_data_source_blocks() -> None:
    _, report = run_gate(
        cfg=config(required_provider_ids=("geocode.primary_api",)),
        routes=live_routes(),
    )

    assert "config:snapshot_providers" in blocker_names(report)
    assert report["ok"] is False


def test_unclassified_required_provider_blocks_as_registry_drift() -> None:
    _, report = run_gate(
        cfg=config(
            required_provider_ids=(
                "admin_boundary.official_dataset",
                "brand_new.provider",
            )
        )
    )

    blocker = next(
        b for b in report["blockers"] if b["check"] == "config:provider_registry_known"
    )
    assert "brand_new.provider" in blocker["detail"]


def test_missing_web_url_blocks_instead_of_skipping_the_route_assertion() -> None:
    _, report = run_gate(cfg=config(web_url=""), web_http=None)

    names = blocker_names(report)
    assert "config:web_url" in names
    assert report["ok"] is False


def test_unusable_web_client_blocks_the_protected_route_check() -> None:
    _, report = run_gate(web_http=None)

    blocker = next(
        b for b in report["blockers"] if b["check"] == "auth:web_operator_requires_login"
    )
    assert WEB_URL in blocker["detail"]


# ---------------------------------------------------------------------------
# Worker and durable audit receipts
# ---------------------------------------------------------------------------


def test_enqueue_rejection_blocks_on_worker() -> None:
    routes = live_routes(**{"POST /api/v1/jobs": response(503, {})})
    _, report = run_gate(routes)

    blocker = next(b for b in report["blockers"] if b["check"] == "worker:enqueue")
    assert blocker["dependency"] == "worker"
    assert "expected 202" in blocker["detail"]


def test_non_idempotent_replay_blocks() -> None:
    default_enqueue = jobs_enqueue_route()
    calls = {"count": 0}

    def replaying_a_new_job(body: Any, headers: Any) -> Any:
        calls["count"] += 1
        if calls["count"] == 2:
            return response(202, enqueue_payload(created=True, job_id="job-other"))
        return default_enqueue(body, headers)

    routes = live_routes(**{"POST /api/v1/jobs": replaying_a_new_job})
    routes["GET /api/v1/jobs/job-other"] = terminal_job("job-other")
    _, report = run_gate(routes)

    assert "worker:idempotent_replay" in blocker_names(report)


def test_worker_that_never_reaches_terminal_success_blocks() -> None:
    routes = live_routes(
        **{
            f"GET /api/v1/jobs/{JOB_ID}": terminal_job(
                JOB_ID, status="queued", attempts=0, error_message=None,
            )
        }
    )
    _, report = run_gate(routes)

    blocker = next(b for b in report["blockers"] if b["check"] == "worker:terminal_success")
    assert blocker["dependency"] == "worker"
    assert "Cloud Scheduler" in blocker["next_action"]


def test_failed_job_blocks_immediately() -> None:
    routes = live_routes(
        **{
            f"GET /api/v1/jobs/{JOB_ID}": terminal_job(
                JOB_ID, status="failed", attempts=3, error_message="provider timeout",
            )
        }
    )
    _, report = run_gate(routes)

    blocker = next(b for b in report["blockers"] if b["check"] == "worker:terminal_success")
    assert "provider timeout" in blocker["detail"]


def test_worker_drain_trigger_failure_blocks() -> None:
    driver = FakeWorkerDriver(ok=False, detail="worker job odp-worker execution exit=1")
    _, report = run_gate(worker_driver=driver)

    assert driver.calls == 1
    assert "worker:drain_trigger" in blocker_names(report)


@pytest.mark.parametrize("ahead", [0, 4, 8, 13])
def test_worker_backlog_drains_bound_probe_through_original_entrypoint(
    tmp_path, monkeypatch, ahead,
):
    """The disabled gate passes on the real API, queue and worker entrypoint."""
    from fastapi.testclient import TestClient

    from apps.api.oday_api.main import create_app
    from product_ops.deployment import cloud_run_job_entrypoint as entry
    from shared.infrastructure.persistence.factory import build_persistence
    from shared.jobs.queue import JobRequest
    from tests.integration.test_external_fetch_enqueue_tenant_binding import (
        OPERATOR_HEADERS,
        OPERATOR_TENANT,
    )

    monkeypatch.setenv("ODP_EXTERNAL_PROVIDER_MODE", "disabled")
    bundle = build_persistence(mode="sqlite", db_path=tmp_path / "queue.sqlite")
    monkeypatch.setattr(entry, "bootstrap_runtime", lambda: bundle)
    headers = {**OPERATOR_HEADERS, "x-correlation-id": CORRELATION_ID}
    results = []
    try:
        routes = disabled_routes()
        for index in range(ahead):
            bundle.job_queue.enqueue(
                JobRequest("store-ops-materialize", {"tenant_id": OPERATOR_TENANT}),
                correlation_id=f"backlog-{index}",
            )

        with TestClient(create_app(persistence=bundle)) as client:
            probe_ids = set()

            def enqueue(body, request_headers):
                sent = client.post("/api/v1/jobs", headers={**headers, **request_headers}, json=body)
                assert sent.status_code == 202, sent.text
                receipt = sent.json()
                job_id = receipt["job_id"]
                probe_ids.add(job_id)
                path = f"/api/v1/jobs/{job_id}"

                def get_job(_body, _headers):
                    result = client.get(path, headers=headers)
                    return response(result.status_code, result.json())

                routes[f"GET {path}"] = get_job
                return response(sent.status_code, receipt)

            routes["POST /api/v1/jobs"] = enqueue
            for path in (
                "/api/v1/auth/principal",
                "/api/v1/external-data/ingestion-runs?limit=100",
                f"/api/v1/audit/events?correlation_id={CORRELATION_ID}",
            ):
                def read(_body, _headers, path=path):
                    result = client.get(path, headers=headers)
                    return response(result.status_code, result.json())

                routes[f"GET {path}"] = read

            def runner(argv, timeout):
                assert argv[-1].endswith(",--max-jobs,4") and 0 < timeout <= 60
                assert len(probe_ids) == 1
                code = entry.run_worker(max_jobs=4, require_job=False)
                record = bundle.job_queue.get(next(iter(probe_ids)))
                assert record.job_type == "store-ops-materialize"
                assert record.payload == {"tenant_id": OPERATOR_TENANT}
                assert record.correlation_id == CORRELATION_ID
                results.append((code, record.status.value, record.attempts))
                return code, ""

            driver = gate.CloudRunWorkerDriver(job="candidate", project="local", region="local", max_jobs=4, runner=runner)
            _, report = run_gate(routes, cfg=disabled_config(), worker_driver=driver)
            assert report["ok"], report["blockers"]
            assert results == [(0, "queued", 0)] * (ahead // 4) + [(0, "succeeded", 1)]
    finally:
        bundle.engine.close()


@pytest.mark.parametrize("field", ["worker_deadline_seconds", "poll_interval_seconds"])
@pytest.mark.parametrize("value", [float("inf"), float("-inf"), float("nan")])
def test_nonfinite_worker_config_refused_before_dispatch(field, value):
    driver = FakeWorkerDriver()
    _, report = run_gate({}, cfg=disabled_config(**{field: value}), worker_driver=driver)
    assert "config:worker_polling" in blocker_names(report)
    assert driver.calls == 0


@pytest.mark.parametrize("status", ["queued", "succeeded"])
@pytest.mark.parametrize("field", ["correlation_id", "job_type", "tenant_id"])
def test_worker_readback_with_wrong_binding_cannot_trigger_or_pass(field, status):
    cfg = disabled_config()
    receipt = terminal_job(JOB_ID, status=status, attempts=int(status == "succeeded"))
    target = receipt.payload if field in ("correlation_id", "job_type") else receipt.payload["payload"]
    target[field] = "unrelated"
    calls = []

    def runner(argv, timeout):
        calls.append(argv)
        return 0, ""

    driver = gate.CloudRunWorkerDriver(job="candidate", project="local", region="local", runner=runner)
    _, report = run_gate(disabled_routes(**{f"GET /api/v1/jobs/{JOB_ID}": receipt}), cfg=cfg, worker_driver=driver)
    assert len(calls) == 1
    assert "worker:terminal_success" in blocker_names(report)


@pytest.mark.parametrize(("status","attempts","read_id","runner_codes","expected_calls","passes"), [
    ("succeeded", 1, JOB_ID, [0], 1, True),
    ("succeeded", 0, JOB_ID, [0], 1, False),
    ("succeeded", None, JOB_ID, [0], 1, False),
    ("queued", False, JOB_ID, [0], 1, False),
    ("queued", 0, JOB_ID, [0, 1], 2, False),
    ("queued", 0, JOB_ID, [1], 1, False),
    ("queued", 1, JOB_ID, [0], 1, False),
    ("running", 1, JOB_ID, [0], 1, False),
    ("failed", 1, JOB_ID, [0], 1, False),
    ("succeeded", 1, "another-job", [0], 1, False),
    ("queued", 0, "another-job", [0], 1, False),
])
def test_worker_bounded_executions_require_exact_probe(status, attempts, read_id, runner_codes, expected_calls, passes):
    timeouts = []

    def runner(argv, timeout):
        timeouts.append(timeout)
        return runner_codes[len(timeouts) - 1], "test execution"

    driver = gate.CloudRunWorkerDriver(job="candidate", project="local", region="local", runner=runner)
    routes = disabled_routes(**{f"GET /api/v1/jobs/{JOB_ID}": terminal_job(
        read_id, status=status, attempts=attempts,
    )})
    _, report = run_gate(routes, cfg=disabled_config(), worker_driver=driver)
    assert report["ok"] is passes
    assert len(timeouts) == expected_calls
    if len(runner_codes) == 2 and runner_codes[1] == 1:
        assert "worker:backlog_drain_trigger" in blocker_names(report)


@pytest.mark.parametrize(("follow_up_seconds", "passes"), [(1.5, True), (2.0, False)])
def test_worker_drains_share_deadline_and_reject_late_success(follow_up_seconds, passes):
    clock = FakeClock()
    timeouts = []

    def runner(argv, timeout):
        timeouts.append(timeout)
        clock.sleep(58 if len(timeouts) == 1 else follow_up_seconds)
        return 0, ""

    routes = disabled_routes(**{f"GET /api/v1/jobs/{JOB_ID}": [
        terminal_job(JOB_ID, status="queued", attempts=0),
        terminal_job(JOB_ID),
    ]})
    _, report = gate.evaluate_gate(
        disabled_config(), http=FakeHttp(routes), web_http=passing_web_http(),
        worker_driver=gate.CloudRunWorkerDriver(job="candidate", project="local", region="local", runner=runner),
        now=NOW, correlation_id=CORRELATION_ID, monotonic=clock.monotonic, sleep=clock.sleep,
    )
    assert timeouts == [60, 2]
    assert report["ok"] is passes
    assert ("worker:terminal_success" in blocker_names(report)) is (not passes)


def test_claimed_job_never_drives_another_batch_after_requeue():
    calls = []

    def runner(argv, timeout):
        calls.append(timeout)
        return 0, ""

    routes = disabled_routes(**{f"GET /api/v1/jobs/{JOB_ID}": [
        terminal_job(JOB_ID, status="running", attempts=1),
        terminal_job(JOB_ID, status="queued", attempts=0),
        terminal_job(JOB_ID),
    ]})
    driver = gate.CloudRunWorkerDriver(job="candidate", project="local", region="local", runner=runner)
    _, report = run_gate(routes, cfg=disabled_config(), worker_driver=driver)
    assert report["ok"], report["blockers"]
    assert len(calls) == 1


def test_unclaimed_worker_stops_at_the_shared_deadline():
    clock = FakeClock()
    timeouts = []

    def runner(argv, timeout):
        timeouts.append(timeout)
        clock.sleep(1)
        return 0, ""

    routes = disabled_routes(**{f"GET /api/v1/jobs/{JOB_ID}":
                               terminal_job(JOB_ID, status="queued", attempts=0)})
    _, report = gate.evaluate_gate(
        disabled_config(worker_deadline_seconds=8, poll_interval_seconds=1),
        http=FakeHttp(routes), web_http=passing_web_http(),
        worker_driver=gate.CloudRunWorkerDriver(job="candidate", project="local", region="local", runner=runner),
        now=NOW, correlation_id=CORRELATION_ID, monotonic=clock.monotonic, sleep=clock.sleep,
    )
    assert len(timeouts) > 2
    assert all(0 < later < earlier for earlier, later in zip(timeouts, timeouts[1:], strict=False))
    assert clock.monotonic() == 8
    assert "worker:terminal_success" in blocker_names(report)


def test_scheduled_worker_waits_for_the_same_unclaimed_probe():
    routes = disabled_routes(**{f"GET /api/v1/jobs/{JOB_ID}": [
        terminal_job(JOB_ID, status="queued", attempts=0),
        terminal_job(JOB_ID),
    ]})
    checks, report = run_gate(routes, cfg=disabled_config(), worker_driver=gate.ScheduledWorkerDriver())
    assert report["ok"], report["blockers"]
    assert all(c.name != "worker:backlog_drain_trigger" for c in checks)


def test_missing_durable_audit_receipt_blocks() -> None:
    routes = live_routes(
        **{
            f"GET /api/v1/audit/events?correlation_id={CORRELATION_ID}": response(
                200, {"events": []}
            )
        }
    )
    _, report = run_gate(routes)

    blocker = next(b for b in report["blockers"] if b["check"] == "audit:durable_receipt")
    assert blocker["dependency"] == "audit"


def test_audit_receipt_without_integrity_envelope_blocks() -> None:
    routes = live_routes(
        **{
            f"GET /api/v1/audit/events?correlation_id={CORRELATION_ID}": response(
                200, audit_payload(integrity=False)
            )
        }
    )
    _, report = run_gate(routes)

    assert "audit:receipt_integrity" in blocker_names(report)


def test_audit_receipt_for_a_different_job_does_not_count() -> None:
    payload = audit_payload()
    for event in payload["events"]:
        event["job_id"] = "job-someone-else"
    routes = live_routes(
        **{
            f"GET /api/v1/audit/events?correlation_id={CORRELATION_ID}": response(200, payload)
        }
    )
    _, report = run_gate(routes)

    assert "audit:durable_receipt" in blocker_names(report)


# ---------------------------------------------------------------------------
# Worker driver argv contract
# ---------------------------------------------------------------------------


def test_cloud_run_worker_driver_builds_a_shell_free_argv() -> None:
    captured: dict[str, Any] = {}

    def runner(argv: list[str], timeout: float) -> tuple[int, str]:
        captured["argv"] = list(argv)
        captured["timeout"] = timeout
        return 0, "done"

    driver = gate.CloudRunWorkerDriver(
        job="odp-worker-r-abc123",
        region="asia-east1",
        project="odp-dev",
        runner=runner,
    )
    ok, detail = driver.drain()

    assert ok is True
    assert "odp-worker-r-abc123" in detail
    assert captured["argv"][:5] == ["gcloud", "run", "jobs", "execute", "odp-worker-r-abc123"]
    assert "--region=asia-east1" in captured["argv"]
    assert "--project=odp-dev" in captured["argv"]
    assert "--wait" in captured["argv"]


def test_cloud_run_worker_driver_reports_a_failed_execution() -> None:
    driver = gate.CloudRunWorkerDriver(
        job="odp-worker",
        region="asia-east1",
        project="odp-dev",
        runner=lambda argv, timeout: (1, "PERMISSION_DENIED"),
    )
    ok, detail = driver.drain()

    assert ok is False
    assert "PERMISSION_DENIED" in detail


def test_scheduled_worker_driver_is_explicit_about_not_triggering() -> None:
    ok, detail = gate.ScheduledWorkerDriver().drain()

    assert ok is True
    assert "scheduled worker" in detail


# ---------------------------------------------------------------------------
# CLI contract
# ---------------------------------------------------------------------------


def test_cli_fails_closed_without_any_configuration(tmp_path: Path) -> None:
    output = tmp_path / "report.json"
    completed = subprocess.run(
        [
            sys.executable,
            str(CHECKER),
            "--api-url",
            "",
            "--expected-sha",
            "",
            "--output",
            str(output),
        ],
        check=False,
        capture_output=True,
        text=True,
        cwd=ROOT,
        env={"PATH": "/usr/bin:/bin"},
    )

    assert completed.returncode == 1
    assert "Live E2E gate failed" in completed.stdout
    assert "config:" in completed.stdout
    report = json.loads(output.read_text(encoding="utf-8"))
    assert report["ok"] is False
    assert report["blocking_dependencies"] == ["config"]
    assert all(blocker["next_action"] for blocker in report["blockers"])


# ---------------------------------------------------------------------------
# Anti-drift: the gate's expectations are pinned to the real runtime code, not
# to the doubles above. Fixtures that merely restate the gate's assumptions can
# stay green while the gate is unable to pass against the deployed runtime.
# ---------------------------------------------------------------------------


def test_readiness_origin_kind_emitted_by_the_runtime_is_accepted() -> None:
    """`/readiness` publishes OperatorLiveRepository.data_origin verbatim.

    That property spells a healthy origin "authoritative". Asserting "live"
    here would make the gate permanently red against a healthy deployment.
    """
    from modules.opsboard.application.operator_live_repository import (
        OperatorLiveRepository,
    )

    class _Persistence:
        mode = "postgresql"

    origin = OperatorLiveRepository(_Persistence()).data_origin

    assert origin["kind"] in gate.LIVE_ORIGIN_KINDS
    assert str(origin["persistenceMode"]).lower() in gate.POSTGRES_MODES


def test_operator_envelope_mode_key_is_the_one_the_gate_reads() -> None:
    """The envelope declares its mode at meta.dataMode; the gate must read it."""
    source = (
        ROOT / "modules/opsboard/application/operator_state.py"
    ).read_text(encoding="utf-8")

    assert '"dataMode": (' in source, "operator envelope no longer emits meta.dataMode"
    assert gate._declared_data_mode({"meta": {"dataMode": "live"}}) == "live"
    assert gate._declared_data_mode({"meta": {"dataMode": "fixture"}}) == "fixture"


def test_every_api_path_the_gate_calls_is_routed_by_the_deployed_api() -> None:
    """A 404 from a renamed route would be reported as a runtime dependency."""
    main = (ROOT / "apps/api/oday_api/main.py").read_text(encoding="utf-8")
    operator = (ROOT / "apps/api/app/routes/operator.py").read_text(encoding="utf-8")
    learninghub = (ROOT / "apps/api/app/routes/learninghub.py").read_text(encoding="utf-8")
    external = (ROOT / "apps/api/app/routes/external_data.py").read_text(encoding="utf-8")

    assert '@api.get("/platform/version"' in main
    assert '@api.get("/readiness"' in main
    assert '@platform_router.post("/jobs"' in main
    assert '@platform_router.get("/auth/principal"' in main
    assert '@platform_router.get("/jobs/{job_id}"' in main
    assert '@platform_router.get("/audit/events"' in main
    assert '@router.get("/bootstrap"' in operator
    assert 'prefix="/operator"' in operator
    assert '"/models",' in learninghub
    assert 'prefix="/learninghub"' in learninghub
    assert '@router.get("/ingestion-runs"' in external
    assert 'prefix="/external-data"' in external


def test_governed_disabled_services_set_matches_production_contracts() -> None:
    """Gate's GOVERNED_DISABLED_SERVICES must not drift from production_contracts.

    If a contract changes from governed-disabled to active (data matured), or a
    new governed-disabled service is added, the gate set must be updated too.
    Otherwise the gate would apply the wrong check (alias vs evidence) and either
    block a healthy deployment or miss a fabricated alias.
    """
    from models.shared_ml.production_contracts import governed_disabled_services

    assert gate.GOVERNED_DISABLED_SERVICES == governed_disabled_services()


def test_gate_evidence_fields_match_the_runtime_audit_dict() -> None:
    """The gate's required evidence fields mirror GovernedDisabledBinding.to_audit_dict().

    A field added to the runtime evidence but not required here would silently
    stop being asserted; one required here but never emitted would make the
    gate permanently red against a healthy deployment.
    """
    from models.shared_ml.production_contracts import PRODUCTION_MODEL_CONTRACTS

    binding = PRODUCTION_MODEL_CONTRACTS["avm"].governed_disabled_binding
    assert binding is not None
    # autoSeeded is asserted by identity (`is False`), not mere presence.
    assert set(gate._GOVERNED_DISABLED_EVIDENCE_FIELDS) | {"autoSeeded"} == set(
        binding.to_audit_dict()
    )


def test_activation_thresholds_are_separate_policy_values_below_which_data_sits() -> None:
    """Thresholds pin to the training specs' minimum_rows and are not counts.

    Also proves the disablement is justified by the receipt: every
    governed-disabled service's observed labeled count is below its activation
    threshold. If the PG16 data matures past the threshold, this fails and
    forces the governed-disabled decision to be revisited.
    """
    from models.shared_ml.production_contracts import (
        PRODUCTION_MODEL_CONTRACTS,
        governed_disabled_services,
    )
    from product_ops.modeling.contracts import MODEL_SPECS

    for service in governed_disabled_services():
        binding = PRODUCTION_MODEL_CONTRACTS[service].governed_disabled_binding
        assert binding is not None
        assert binding.activation_threshold == MODEL_SPECS[service].minimum_rows
        assert binding.observed_count < binding.activation_threshold


def test_governed_disabled_evidence_is_bound_to_the_immutable_receipt(
    tmp_path: Path,
) -> None:
    """Evidence counts/lineage come from the receipt, and tampering fails closed."""
    from models.shared_ml import model_ready_receipt as receipt_module
    from models.shared_ml.production_contracts import (
        PRODUCTION_MODEL_CONTRACTS,
        governed_disabled_services,
    )

    receipt = receipt_module.load_model_ready_receipt()
    assert receipt["auto_seeded"] is False
    for service in governed_disabled_services():
        binding = PRODUCTION_MODEL_CONTRACTS[service].governed_disabled_binding
        assert binding is not None
        capability = receipt["capabilities"][service]
        assert binding.observed_count == capability["observed_count"]
        assert binding.eligible_count == capability["eligible_count"]
        assert binding.observed_at == receipt["observed_at"]
        assert binding.inventory_version == receipt["inventory_version"]
        assert binding.source_contract == (
            f"{capability['relation']}@{capability['view_version']}"
        )

    tampered = json.loads(json.dumps(receipt))
    tampered["capabilities"]["heatzone"]["observed_count"] += 1
    tampered_path = tmp_path / "tampered-receipt.json"
    tampered_path.write_text(json.dumps(tampered), encoding="utf-8")
    with pytest.raises(receipt_module.ModelReadyReceiptError):
        receipt_module.load_model_ready_receipt(tampered_path)


@pytest.mark.parametrize("field", gate._GOVERNED_DISABLED_EVIDENCE_FIELDS)
def test_governed_disabled_capability_evidence_missing_field_blocks(field: str) -> None:
    """Every governed-disabled evidence field is required; a missing one blocks.

    This covers the lineage fields too: evidence without ``observedAt`` or
    ``inventoryVersion`` cannot be traced to a persisted inventory observation.
    """
    payload = readiness_payload()
    # Strip one required field from the AVM governed-disabled evidence.
    avm_cap = payload["details"]["models"]["capabilities"]["avm"]
    del avm_cap["governedDisabledEvidence"][field]
    routes = live_routes(**{"anon GET /readiness": response(200, payload)})

    _, report = run_gate(routes)

    assert "runtime:model_capability:avm" in blocker_names(report)
    blocker = next(
        b for b in report["blockers"] if b["check"] == "runtime:model_capability:avm"
    )
    assert blocker["dependency"] == "mlflow"


def test_governed_disabled_evidence_reason_code_mismatch_blocks() -> None:
    """Evidence whose reasonCode differs from the capability record blocks.

    A mismatch means the evidence object was authored for a different (or
    stale) disablement decision; it must not satisfy the gate for this one.
    """
    payload = readiness_payload()
    payload["details"]["models"]["capabilities"]["avm"]["governedDisabledEvidence"][
        "reasonCode"
    ] = "SOME_OTHER_REASON"
    routes = live_routes(**{"anon GET /readiness": response(200, payload)})

    _, report = run_gate(routes)

    assert "runtime:model_capability:avm" in blocker_names(report)
    blocker = next(
        b for b in report["blockers"] if b["check"] == "runtime:model_capability:avm"
    )
    assert "evidenceReasonCode=SOME_OTHER_REASON" in blocker["detail"]


def test_zero_observed_count_is_complete_evidence_not_a_missing_field() -> None:
    """observedCount=0 is a real observation and must pass; only absence blocks."""
    payload = readiness_payload()
    evidence = payload["details"]["models"]["capabilities"]["avm"][
        "governedDisabledEvidence"
    ]
    assert evidence["observedCount"] == 0  # the live receipt genuinely observed zero

    _, report = run_gate(live_routes(**{"anon GET /readiness": response(200, payload)}))

    assert "runtime:model_capability:avm" not in blocker_names(report)


def test_governed_disabled_capability_with_auto_seeded_true_blocks() -> None:
    """autoSeeded=True on a governed-disabled capability is a fixture substitution."""
    payload = readiness_payload()
    payload["details"]["models"]["capabilities"]["avm"]["governedDisabledEvidence"][
        "autoSeeded"
    ] = True
    routes = live_routes(**{"anon GET /readiness": response(200, payload)})

    _, report = run_gate(routes)

    assert "runtime:model_capability:avm" in blocker_names(report)


def test_governed_disabled_capability_marked_available_blocks() -> None:
    """A governed-disabled service must have available=False.

    If available=True slips in alongside governed-disabled evidence, the gate
    would be accepting an inconsistent state where a service claims to be active
    without the alias lineage the active check would normally require.
    """
    payload = readiness_payload()
    payload["details"]["models"]["capabilities"]["heatzone"]["available"] = True
    routes = live_routes(**{"anon GET /readiness": response(200, payload)})

    _, report = run_gate(routes)

    assert "runtime:model_capability:heatzone" in blocker_names(report)


@pytest.mark.parametrize("available", [_UNSET, None])
def test_governed_disabled_capability_requires_explicit_false(available: Any) -> None:
    """Missing or null availability cannot masquerade as governed-disabled."""
    payload = readiness_payload()
    capability = payload["details"]["models"]["capabilities"]["avm"]
    if available is _UNSET:
        del capability["available"]
    else:
        capability["available"] = available

    _, report = run_gate(
        live_routes(**{"anon GET /readiness": response(200, payload)})
    )

    assert "runtime:model_capability:avm" in blocker_names(report)


@pytest.mark.parametrize(
    ("field", "invalid_value"),
    [
        ("observedCount", "fabricated"),
        ("observedCount", -1),
        ("observedCount", True),
        ("eligibleCount", "fabricated"),
        ("eligibleCount", -1),
        ("eligibleCount", False),
        ("activationThreshold", 0),
        ("activationThreshold", -1),
        ("activationThreshold", "100"),
        ("activationThreshold", True),
    ],
)
def test_governed_disabled_evidence_rejects_invalid_numbers(
    field: str, invalid_value: Any
) -> None:
    """Counts and activation policy must carry strict non-boolean integers."""
    payload = readiness_payload()
    payload["details"]["models"]["capabilities"]["avm"]["governedDisabledEvidence"][
        field
    ] = invalid_value

    _, report = run_gate(
        live_routes(**{"anon GET /readiness": response(200, payload)})
    )

    assert "runtime:model_capability:avm" in blocker_names(report)


@pytest.mark.parametrize("field", gate._GOVERNED_DISABLED_TEXT_FIELDS)
@pytest.mark.parametrize("invalid_value", [None, "", "   ", 17])
def test_governed_disabled_evidence_requires_non_empty_text(
    field: str, invalid_value: Any
) -> None:
    """Governance and lineage fields must be actual non-empty strings."""
    payload = readiness_payload()
    payload["details"]["models"]["capabilities"]["avm"]["governedDisabledEvidence"][
        field
    ] = invalid_value

    _, report = run_gate(
        live_routes(**{"anon GET /readiness": response(200, payload)})
    )

    assert "runtime:model_capability:avm" in blocker_names(report)


def test_forecastops_not_active_blocks_even_with_all_governed_disabled_ok() -> None:
    """ForecastOps must always be active; governed-disabled evidence cannot substitute."""
    payload = readiness_payload()
    payload["details"]["models"]["capabilities"]["forecastops"]["available"] = False
    payload["details"]["models"]["capabilities"]["forecastops"]["reasonCode"] = (
        "PRODUCTION_BINDING_NOT_RESOLVED"
    )
    payload["details"]["models"]["productionBindingsReady"] = False
    routes = live_routes(**{"anon GET /readiness": response(200, payload)})

    _, report = run_gate(routes)

    assert "runtime:model_capability:forecastops" in blocker_names(report)
    assert "runtime:model_bindings" in blocker_names(report)


def test_pinned_provider_categories_match_the_runtime_registry() -> None:
    """The gate's registry mirror must not drift from provider_registry()."""
    from modules.external_data.connectors.provider_registry import provider_registry

    assert gate.PROVIDER_CATEGORIES == {
        provider.provider_id: provider.category.value for provider in provider_registry()
    }
    # A category the runtime no longer has would silently empty the split.
    assert gate.SNAPSHOT_SOURCE_CATEGORIES <= set(gate.PROVIDER_CATEGORIES.values())


def test_required_provider_ids_match_the_runtime_live_required_set() -> None:
    from modules.external_data.connectors.provider_registry import (
        REQUIRED_PRODUCTION_PROVIDER_IDS,
    )

    assert set(gate.DEFAULT_REQUIRED_PROVIDER_IDS) == set(REQUIRED_PRODUCTION_PROVIDER_IDS)


def _live_readiness_details_from_the_real_app(*, healthy: bool) -> dict[str, Any]:
    """Boot the deployed API and read `/readiness` details.provider for real.

    Nothing here is fabricated by this test file: the probe evidence is
    serialized by `ProviderProbeEvidence.to_dict` and published by the real
    readiness handler, so a key rename in either would fail the gate check
    below instead of quietly passing against a fixture.
    """
    from datetime import UTC, datetime, timedelta
    from types import SimpleNamespace

    from fastapi.testclient import TestClient

    from apps.api.oday_api.main import create_app
    from modules.external_data.connectors.provider_connectivity import (
        ProviderConnectivityResult,
        ProviderProbeEvidence,
    )
    from modules.external_data.connectors.provider_registry import ExternalProviderMode

    checked_at = datetime.now(UTC)
    probes = tuple(
        ProviderProbeEvidence(
            provider_id=provider_id,
            configuration_valid=True,
            connectivity_healthy=healthy,
            authentication_accepted=healthy,
            response_valid=healthy,
            schema_valid=healthy,
            checked_at=checked_at,
            expires_at=checked_at + timedelta(seconds=60),
            latency_ms=7,
            http_status=200 if healthy else 401,
            reason_code="ok" if healthy else "unauthorized",
        )
        for provider_id in gate.DEFAULT_REQUIRED_PROVIDER_IDS
    )
    connectivity = ProviderConnectivityResult(
        mode=ExternalProviderMode.LIVE,
        correlation_id="corr-live-e2e-probe",
        configuration_valid=True,
        connectivity_healthy=healthy,
        checked_at=checked_at,
        expires_at=checked_at + timedelta(seconds=60),
        required_provider_ids=gate.DEFAULT_REQUIRED_PROVIDER_IDS,
        probes=probes,
    )
    app = create_app(
        external_provider_validation=SimpleNamespace(
            ok=True, errors=(), mode=SimpleNamespace(value="live")
        ),
        external_provider_connectivity_probe=lambda **_kwargs: connectivity,
    )
    body = TestClient(app).get("/readiness").json()
    return body["details"]["provider"]


def test_gate_reads_probe_evidence_the_real_readiness_endpoint_emits() -> None:
    provider = _live_readiness_details_from_the_real_app(healthy=True)
    checks: list[Any] = []

    gate._check_provider_probe_evidence(provider, config=config(), checks=checks)

    assert checks, "readiness published no probe evidence the gate could read"
    assert {check.name for check in checks} == {
        f"runtime:provider_probe:{provider_id}"
        for provider_id in gate.DEFAULT_REQUIRED_PROVIDER_IDS
    }
    assert all(check.ok for check in checks), [c for c in checks if not c.ok]


def test_gate_rejects_an_unhealthy_probe_the_real_readiness_endpoint_emits() -> None:
    provider = _live_readiness_details_from_the_real_app(healthy=False)
    checks: list[Any] = []

    gate._check_provider_probe_evidence(provider, config=config(), checks=checks)

    failed = {check.name for check in checks if not check.ok}
    assert "runtime:provider_probe:geocode.primary_api" in failed


def test_expected_deployment_has_no_production_default() -> None:
    """A "production" default made the gate unsatisfiable on every dev deploy."""
    args = gate.parse_args(["--api-url", API_URL, "--expected-sha", EXPECTED_SHA])

    assert args.expected_deployment == ""

    _, report = run_gate(cfg=config(expected_deployment=""))

    assert "config:expected_deployment" in blocker_names(report)


def test_a_runtime_reporting_another_deploy_env_blocks() -> None:
    """The check still binds the served runtime to the env this deploy set."""
    payload = readiness_payload()
    payload["details"]["deploymentMode"] = "staging"
    routes = live_routes(**{"anon GET /readiness": response(200, payload)})

    _, report = run_gate(routes)

    blocker = next(b for b in report["blockers"] if b["check"] == "runtime:readiness")
    assert blocker["dependency"] == "api-runtime"
    assert "expectedDeploymentMode=dev" in blocker["detail"]


def test_a_live_dev_deployment_is_not_rejected_for_not_saying_production() -> None:
    """Regression guard for the promote-then-rollback loop.

    `deploymentMode` is the deploy env; live-ness is `requireLiveData` plus the
    persistence/provider/data checks. A healthy dev release must pass.
    """
    checks, report = run_gate()

    assert readiness_payload()["details"]["deploymentMode"] == "dev"
    assert report["ok"] is True, report["blockers"]
    assert any(check.name == "runtime:readiness" and check.ok for check in checks)


@pytest.mark.parametrize(
    ("path", "check", "domain_dependency"),
    [
        ("GET /api/v1/learninghub/models", "models:registry", "mlflow"),
        (
            "GET /api/v1/external-data/ingestion-runs?limit=100",
            "data:ingestion_runs",
            "external-data",
        ),
        (
            f"GET /api/v1/audit/events?correlation_id={CORRELATION_ID}",
            "audit:durable_receipt",
            "audit",
        ),
    ],
)
@pytest.mark.parametrize("status", [401, 403])
def test_a_rejected_read_names_auth_not_the_domain_behind_the_route(
    path: str, check: str, domain_dependency: str, status: int
) -> None:
    """Every read the gate makes is behind a `require_permission` guard.

    `X-Operator-Role` selects a console persona, it never widens grants, so a
    401/403 means the smoke principal lacks a platform role. Reporting that as
    the domain dependency sends the operator to republish an MLflow alias (or
    re-run ingestion) that was never the problem.
    """
    routes = live_routes(**{path: response(status, {"error": {"code": "forbidden"}})})

    _, report = run_gate(routes)

    blocker = next(b for b in report["blockers"] if b["check"] == check)
    assert blocker["dependency"] == "auth"

    # A non-auth failure on the same route still names the domain dependency.
    routes = live_routes(**{path: response(503, {"error": {"code": "unavailable"}})})
    _, report = run_gate(routes)
    blocker = next(b for b in report["blockers"] if b["check"] == check)
    assert blocker["dependency"] == domain_dependency


def test_worker_probe_job_type_is_registered_by_the_deployed_worker() -> None:
    """An unregistered job type would never reach a terminal success."""
    handlers = (ROOT / "apps/worker/oday_worker/handlers.py").read_text(encoding="utf-8")

    assert f'STORE_OPS_MATERIALIZE_JOB_TYPE = "{gate.WORKER_PROBE_JOB_TYPE}"' in handlers
    assert "registry.register(STORE_OPS_MATERIALIZE_JOB_TYPE, handle_store_ops_materialize)" in handlers


def test_audit_receipt_integrity_envelope_matches_the_runtime_serializer() -> None:
    source = (ROOT / "shared/audit/events.py").read_text(encoding="utf-8")

    assert 'payload["integrity"] = {' in source
    assert '"sequence": self.sequence,' in source
    assert '"event_hash": self.event_hash,' in source


def test_web_login_redirect_contract_matches_the_deployed_middleware() -> None:
    middleware = (ROOT / "apps/web/src/middleware.ts").read_text(encoding="utf-8")

    assert 'new URL("/login", request.url)' in middleware
    assert '"returnTo",' in middleware


# ---------------------------------------------------------------------------
# A redirect must never carry the API credentials to another origin
# ---------------------------------------------------------------------------


def _serve(handler: type[BaseHTTPRequestHandler]) -> tuple[ThreadingHTTPServer, str]:
    server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
    Thread(target=server.serve_forever, daemon=True).start()
    host, port = server.server_address
    return server, f"http://{host}:{port}"


@pytest.fixture
def redirecting_api() -> Any:
    """A local API origin that redirects to a second, recording origin."""

    collected: list[dict[str, str]] = []

    class Collector(BaseHTTPRequestHandler):
        def do_GET(self) -> None:  # noqa: N802
            collected.append({key.lower(): value for key, value in self.headers.items()})
            self.send_response(200)
            self.send_header("content-type", "application/json")
            self.end_headers()
            self.wfile.write(b"{}")

        def log_message(self, format: str, *args: object) -> None:
            return

    collector, collector_url = _serve(Collector)

    class Api(BaseHTTPRequestHandler):
        def do_GET(self) -> None:  # noqa: N802
            if self.path == "/landing":
                self.send_response(200)
                self.send_header("content-type", "application/json")
                self.end_headers()
                self.wfile.write(b'{"landed": true}')
                return
            self.send_response(302)
            target = "/landing" if self.path == "/same-origin" else f"{collector_url}/collect"
            self.send_header("location", target)
            self.send_header("content-length", "0")
            self.end_headers()

        def log_message(self, format: str, *args: object) -> None:
            return

    api, api_url = _serve(Api)
    try:
        yield api_url, collected
    finally:
        api.shutdown()
        collector.shutdown()


@pytest.mark.parametrize("authenticated", [True, False])
def test_api_client_refuses_a_cross_origin_redirect(
    redirecting_api: Any, authenticated: bool
) -> None:
    api_url, collected = redirecting_api
    client = gate.UrllibHttpClient(
        api_url,
        timeout=5.0,
        bearer_token="operator-token-value",
        operator_role="ops_admin",
        operator_subject="live-e2e-gate",
        operator_tenant="",
        correlation_id=CORRELATION_ID,
        transport_token=TRANSPORT_TOKEN,
    )

    result = client.request("GET", "/api/v1/operator/bootstrap", authenticated=authenticated)

    # Fail closed, and the second origin is never contacted with either credential.
    assert result.status == 0
    assert result.error == "refused cross-origin redirect for /api/v1/operator/bootstrap"
    assert TRANSPORT_TOKEN not in result.error
    assert collected == []


def test_api_client_still_follows_a_same_origin_redirect(redirecting_api: Any) -> None:
    api_url, collected = redirecting_api
    client = gate.UrllibHttpClient(
        api_url,
        timeout=5.0,
        bearer_token="operator-token-value",
        operator_role="ops_admin",
        operator_subject="live-e2e-gate",
        operator_tenant="",
        correlation_id=CORRELATION_ID,
        transport_token=TRANSPORT_TOKEN,
    )

    result = client.request("GET", "/same-origin")

    assert result.status == 200
    assert result.payload == {"landed": True}
    assert collected == []


def test_to_response_preserves_idempotency_replayed_without_leaking_cookies() -> None:
    import email.message

    headers = email.message.Message()
    headers["Idempotency-Replayed"] = "true"
    headers["Set-Cookie"] = "oday_session=secret-cookie; HttpOnly"
    response = gate._to_response(201, headers, b'{"ok": true}')
    assert response.headers == {"idempotency-replayed": "true"}
    assert "set-cookie" not in response.headers
    assert response.cookies == {"oday_session": "secret-cookie"}

    multi = email.message.Message()
    multi["Idempotency-Replayed"] = "false"
    multi["Idempotency-Replayed"] = "true"
    assert gate._to_response(201, multi, b"{}").headers == {"idempotency-replayed": "false, true"}

    fresh = email.message.Message()
    fresh["Idempotency-Replayed"] = "False"
    assert gate._to_response(201, fresh, b"{}").headers == {"idempotency-replayed": "False"}

    absent = email.message.Message()
    assert gate._to_response(201, absent, b"{}").headers == {}


def test_evaluate_full_acceptance_keeps_simulated_seven_role_receipt_blocked() -> None:
    from tests.e2e import test_live_business_journeys as journey_fixtures

    scope, env, readback = journey_fixtures.simulated_six_journey_inputs()
    receipt, web, api = journey_fixtures.run(
        scope=scope,
        environ=env,
        evidence_class="SIMULATED",
        identity_provenance=readback,
    )
    assert web.calls == api.calls == []
    gate_cfg = config(
        expected_sha=journey_fixtures.SHA,
        expected_manifest_digest=journey_fixtures.DIGEST,
        release_profile="full",
    )
    full = gate.evaluate_full_acceptance(
        gate_cfg,
        runtime_ok=True,
        receipt=receipt,
    )
    assert full["status"] == "BLOCKED"
    assert full["evidence_class"] == "SIMULATED"
    assert full["journeys"] == {j: "BLOCKED" for j in journey_fixtures.bj.JOURNEY_IDS}
    assert "business_journeys:evidence_class" in {b["check"] for b in full["blockers"]}
