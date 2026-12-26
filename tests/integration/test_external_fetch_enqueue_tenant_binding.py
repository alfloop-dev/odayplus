"""``external-fetch`` is refused for every caller, and the live gate's worker
probe runs under the authenticated tenant.

ODP-P10-LIVE-EXTDATA-DIAG-001 diagnosed a write/read tenant-partition split: the
gate's probe was enqueued under the deployment's placeholder tenant while the
readback used the smoke principal's, so a successful run was unreadable. The
fetch job it used is retired (ODP-LEGACY-EXTERNAL-CUTOVER-RETIRE-261221); the
rule it taught still binds the probe the gate runs today:

1. no credential, tenant or payload gets an ``external-fetch`` job onto the queue;
2. the gate's probe is enqueued under the tenant the API verifies for the gate's
   own credential, never one taken from the environment.
"""

from __future__ import annotations

import time

import pytest
from fastapi.testclient import TestClient

from apps.api.oday_api.main import create_app
from apps.worker.oday_worker.main import ODayWorker
from shared.infrastructure.persistence.factory import _durable_bundle
from shared.jobs.queue import JobStatus

PROVIDER_ID = "listing.partner_feed"
# The tenant the operator credential actually carries.
OPERATOR_TENANT = "a11ce505-70bc-56d9-8564-ad22efa23c9e"
# The deployment placeholder the gate used to enqueue under (deploy-dev.yml's
# `|| 'tenant-dev'` default).
DEPLOYMENT_TENANT = "tenant-dev"

# DATA_OWNER is the role the live smoke principal was granted in
# ODP-OPERATOR-SMOKE-RBAC-LIVE-002.
OPERATOR_HEADERS = {
    "x-subject-id": "live-e2e-gate",
    "x-roles": "data_owner",
    "x-tenant-id": OPERATOR_TENANT,
}


@pytest.fixture()
def bundle(tmp_path):
    """A durable bundle: only there is the run *physically* partitioned."""
    made = _durable_bundle(str(tmp_path / "extdata-tenant.sqlite3"))
    try:
        yield made
    finally:
        made.engine.close()


def _headers(
    *,
    tenant: str | None = OPERATOR_TENANT,
    roles: str = "data_owner",
    subject: str | None = "live-e2e-gate",
) -> dict[str, str]:
    headers = {"x-roles": roles}
    if subject is not None:
        headers["x-subject-id"] = subject
    if tenant is not None:
        headers["x-tenant-id"] = tenant
    return headers


# -- 1. the retired job type -------------------------------------------------


def test_external_fetch_is_gone_for_every_caller_and_enqueues_nothing(bundle) -> None:
    """A 401 or 403 would suggest that better credentials could start a fetch."""
    client = TestClient(create_app(persistence=bundle))
    callers = {
        "data_owner": OPERATOR_HEADERS,
        "auditor": _headers(roles="auditor"),
        "no-tenant": _headers(tenant=None),
        "anonymous": _headers(subject=None, tenant=None),
    }

    for caller, headers in callers.items():
        for payload_tenant in (None, OPERATOR_TENANT, DEPLOYMENT_TENANT):
            payload = {"provider_id": PROVIDER_ID, "schedule_id": "live-e2e-gate"}
            if payload_tenant is not None:
                payload["tenant_id"] = payload_tenant

            refused = client.post(
                "/api/v1/jobs",
                json={"job_type": "external-fetch", "payload": payload},
                headers={**headers, "Idempotency-Key": "gate-probe-1"},
            )

            case = (caller, payload_tenant)
            assert refused.status_code == 410, (case, refused.text)
            assert "external_fetch_decommissioned" in refused.text, case

    assert _queued_jobs(bundle) == []


# -- 2. the gate no longer guesses a tenant ----------------------------------


class _ApiClient:
    """The gate's HTTP client contract, served by the real app for one caller."""

    def __init__(self, client: TestClient, headers: dict[str, str]) -> None:
        self._client = client
        self._headers = headers

    def request(self, method, path, *, body=None, headers=None, **_kwargs):
        from delivery_toolchain.e2e import check_live_e2e_gate as gate

        sent = self._client.request(
            method, path, json=body, headers={**self._headers, **(headers or {})}
        )
        return gate.HttpResponse(status=sent.status_code, payload=sent.json())


class _DrainWithRealWorker:
    def __init__(self, bundle) -> None:
        self._bundle = bundle
        self.calls = 0

    def drain(self) -> tuple[bool, str]:
        self.calls += 1
        while ODayWorker(persistence=self._bundle).run_once():
            pass
        return True, "drained"


def _queued_jobs(bundle) -> list:
    rows = bundle.engine.query("SELECT job_id FROM durable_jobs ORDER BY created_at")
    return [bundle.job_queue.get(row["job_id"]) for row in rows]


def _run_worker_probe(bundle, *, headers: dict[str, str], operator_tenant: str = ""):
    from delivery_toolchain.e2e import check_live_e2e_gate as gate

    checks: list = []
    driver = _DrainWithRealWorker(bundle)
    gate._check_worker_and_audit(
        http=_ApiClient(
            TestClient(create_app(persistence=bundle)),
            {**headers, "x-correlation-id": "corr-gate-probe"},
        ),
        config=gate.GateConfig(
            api_url="https://api.example.invalid",
            expected_sha="0" * 40,
            bearer_token="unused",
            operator_role="data_owner",
            operator_tenant=operator_tenant,
            required_provider_ids=(),
            external_provider_mode="disabled",
            worker_deadline_seconds=5.0,
            poll_interval_seconds=0.01,
        ),
        worker_driver=driver,
        correlation_id="corr-gate-probe",
        checks=checks,
        report={},
        provider={
            "mode": "disabled",
            "configurationValid": True,
            "connectivityHealthy": False,
            "live": False,
        },
        monotonic=time.monotonic,
        sleep=time.sleep,
    )
    return {check.name: check.ok for check in checks}, driver


@pytest.mark.parametrize("operator_tenant", ["", OPERATOR_TENANT])
def test_gate_probe_runs_under_the_authenticated_tenant_not_the_environment(
    bundle, monkeypatch, operator_tenant
) -> None:
    """Item 4 of the T11 handoff: no environment fallback chain.

    With the deployment variables set to a tenant the operator credential
    cannot read, the probe must still run under the tenant the API verifies for
    that same credential rather than reintroducing the split.
    """
    monkeypatch.setenv("ODP_SCHEDULED_INGESTION_TENANT_ID", DEPLOYMENT_TENANT)
    monkeypatch.setenv("ODP_TENANT_ID", DEPLOYMENT_TENANT)

    checks, driver = _run_worker_probe(
        bundle, headers=OPERATOR_HEADERS, operator_tenant=operator_tenant
    )

    assert checks and all(checks.values()), checks
    assert driver.calls == 1
    jobs = _queued_jobs(bundle)
    assert [(job.job_type, job.payload) for job in jobs] == [
        ("store-ops-materialize", {"tenant_id": OPERATOR_TENANT})
    ]
    assert jobs[0].status is JobStatus.SUCCEEDED


@pytest.mark.parametrize(
    ("headers", "operator_tenant"),
    [
        (OPERATOR_HEADERS, DEPLOYMENT_TENANT),
        (_headers(tenant=None), ""),
        ({}, ""),
    ],
)
def test_gate_probe_is_refused_before_enqueue_without_a_matching_tenant(
    bundle, headers, operator_tenant
) -> None:
    """A stale ``--operator-tenant`` or an unscoped credential never enqueues."""
    checks, driver = _run_worker_probe(
        bundle, headers=headers, operator_tenant=operator_tenant
    )

    assert checks == {"worker:probe_tenant": False}
    assert driver.calls == 0
    assert _queued_jobs(bundle) == []
