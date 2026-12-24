"""Cross-flow platform runtime gate (ODP-FLOW-011).

This is the capstone gate that proves the first-version deployment units
(ODP-SD-03 §4: core-api, worker, scheduler) compose against ONE durable
persistence bundle and drive a job through the shared state machine
(ODP-SD-08 §3.2) end to end, across service boundaries (ODP-AC-SD03-004),
with an audit trail (ODP-AC-SD08-003) that survives a process restart
(backup/recovery).

Flows exercised on a single migrated durable database:

1. Integration/External: an ``external-fetch`` job queued before the fetch was
   retired is claimed by the *worker* and dead-letters on its first attempt,
   without holding up the flow behind it.
2. Operations: a ``forecast`` job enqueued through the *core-api* ``/jobs``
   endpoint (crossing the API boundary + writing an audit event) is claimed and
   executed by the *worker* and a forecast is persisted.
3. Composition: domain jobs dispatch through a modular registry, not a
   monolithic switch; every enqueued ``job_type`` has a registered handler.
4. Recovery: reopening the database at the same path preserves both job states
   and the forecast.
"""

from __future__ import annotations

from datetime import date, timedelta

import pytest

from apps.api.server import SERVICE_BOUNDARIES, bootstrap_runtime, build_server, build_worker
from apps.worker.oday_worker.handlers import build_default_registry
from apps.worker.oday_worker.main import ODayWorker
from modules.forecastops import ForecastOpsService, StoreDayObservation
from shared.infrastructure.persistence.factory import _durable_bundle
from shared.jobs.queue import JobRequest, JobStatus
from tests.integration._authz import FORECASTOPS_HEADERS

TENANT_ID = FORECASTOPS_HEADERS["x-tenant-id"]
SCHEDULED_TENANT_ID = "tenant-gate"


@pytest.fixture
def db_path(tmp_path) -> str:
    return str(tmp_path / "cross-flow.sqlite3")


def _drain(worker: ODayWorker, limit: int = 25) -> int:
    """Run the worker until the queue is empty; return jobs executed."""
    executed = 0
    for _ in range(limit):
        if not worker.run_once():
            break
        executed += 1
    return executed


def _seed_forecast_series(bundle, store_id: str) -> None:
    start = date(2026, 4, 1)
    ForecastOpsService(repository=bundle.forecastops_repository).ingest_timeseries(
        (
            StoreDayObservation(
                store_id=store_id,
                business_date=start + timedelta(days=index),
                actual_revenue=90_000 + index * 150 + (index % 7) * 800,
                source_snapshot_ids=(f"pos-cross-flow-{index:03d}",),
            )
            for index in range(70)
        ),
        tenant_id=TENANT_ID,
    )


def test_registry_composes_without_monolithic_switch() -> None:
    """Acceptance 1: domain jobs compose via a registry, not an if/elif chain."""
    registry = build_default_registry()
    # More than one independently-registered handler == not a single monolith.
    assert set(registry.job_types()) >= {"forecast", "external-fetch"}
    assert registry.has("forecast")
    # A duplicate registration is rejected: two domains cannot claim one type.
    with pytest.raises(ValueError):
        registry.register("forecast", lambda job, persistence: None)


def test_service_boundaries_declare_runtime_units() -> None:
    """Acceptance 2: the runtime composes the SD-03 §4 deployment units."""
    units = {boundary.unit for boundary in SERVICE_BOUNDARIES}
    assert {"core-api", "worker", "scheduler"}.issubset(units)


def test_cross_flow_gate_migrations_seed_api_worker_scheduler(db_path, monkeypatch) -> None:
    """Acceptance 2-4: migrations + seed + api + worker + scheduler run together."""
    monkeypatch.setenv("ODP_SCHEDULED_INGESTION_TENANT_ID", SCHEDULED_TENANT_ID)
    fastapi = pytest.importorskip("fastapi")  # noqa: F841
    from fastapi.testclient import TestClient

    # --- migrations + seed: durable bundle applies schema on bootstrap, and the
    # scheduler primes the baseline recurring job. api/worker/scheduler all bind
    # to this ONE bundle.
    bundle = bootstrap_runtime(persistence=_durable_bundle(db_path), prime_scheduled_jobs=True)
    try:
        app = build_server(persistence=bundle)
        worker = build_worker(bundle)

        # Flow 1 (Integration/External): priming runs a scheduler tick. SQLite has
        # no live Store Ops, so it enqueues nothing -- and never a fetch. The
        # fetch job below is one an earlier release left behind.
        assert bundle.job_queue.count_active_jobs() == 0
        old_fetch, _ = bundle.job_queue.enqueue(
            JobRequest(
                job_type="external-fetch",
                payload={
                    "tenant_id": SCHEDULED_TENANT_ID,
                    "provider_id": "listing.partner_feed",
                },
            ),
            correlation_id="corr-queued-before-retirement",
        )

        # Flow 2 (Operations): enqueue a forecast job through the core-api
        # boundary. This crosses the API service boundary and writes an audit
        # event (ODP-AC-SD08-003).
        client = TestClient(app)
        _seed_forecast_series(bundle, "store-gate-001")
        response = client.post(
            "/jobs",
            json={
                "job_type": "forecast",
                "payload": {
                    "tenant_id": TENANT_ID,
                    "store_id": "store-gate-001",
                },
            },
            headers={
                **FORECASTOPS_HEADERS,
                "Idempotency-Key": "cross-flow-forecast-1",
            },
        )
        assert response.status_code == 202, response.text
        body = response.json()
        forecast_job_id = body["job_id"]
        correlation_id = body["correlation_id"]
        assert body["status"] == JobStatus.QUEUED.value

        # The worker drains BOTH jobs across BOTH flows (external-fetch + forecast).
        assert _drain(worker) == 2

        # Job state machine reached the terminal success state for the forecast.
        assert bundle.job_queue.get(forecast_job_id).status == JobStatus.SUCCEEDED

        # Durable side effects: the old fetch ended on its first attempt and left
        # no run; a forecast persisted.
        refused = bundle.job_queue.get(old_fetch.job_id)
        assert (refused.status, refused.attempts) == (JobStatus.FAILED, 1)
        assert "external_fetch_decommissioned" in refused.error_message
        assert bundle.ingestion_run_store_for_tenant(SCHEDULED_TENANT_ID).list_runs() == []
        assert bundle.forecastops_repository.latest_forecasts(TENANT_ID)

        # Audit trail: the API job enqueue recorded an audit event under the
        # request's correlation id.
        events = bundle.audit_log.list_events(correlation_id=correlation_id)
        assert any(event.event_type == "job.enqueue" for event in events)

        # Idempotency: re-posting the same key does not create a second job.
        replay = client.post(
            "/jobs",
            json={
                "job_type": "forecast",
                "payload": {
                    "tenant_id": TENANT_ID,
                    "store_id": "store-gate-001",
                },
            },
            headers={
                **FORECASTOPS_HEADERS,
                "Idempotency-Key": "cross-flow-forecast-1",
            },
        )
        assert replay.status_code == 202
        assert replay.json()["job_id"] == forecast_job_id
    finally:
        bundle.engine.close()

    # --- Recovery: a fresh process (new bundle, same on-disk DB) sees the same
    # terminal states and has nothing left to retry.
    reopened = _durable_bundle(db_path)
    try:
        assert reopened.job_queue.get(old_fetch.job_id).status == JobStatus.FAILED
        assert reopened.job_queue.get(forecast_job_id).status == JobStatus.SUCCEEDED
        assert reopened.forecastops_repository.latest_forecasts(TENANT_ID)
        assert _drain(build_worker(reopened)) == 0
    finally:
        reopened.engine.close()
