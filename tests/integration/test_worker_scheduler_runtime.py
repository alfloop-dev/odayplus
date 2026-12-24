"""Worker + scheduler runtime wiring (ODP-GAP-RUNTIME-001).

These tests exercise the runtime layer that replaced the heartbeat-only worker
and scheduler processes:

1. ``ODayWorker`` retries a failing job three times and then dead-letters it to
   ``FAILED`` (the claim -> execute -> retry -> dead-letter path).
2. A lost lease never overwrites the replacement worker's state.
3. Queue enqueue is idempotent by key.

The scheduler tick is covered by ``test_store_ops_state_materializer.py`` and
the retired ``external-fetch`` job by ``test_external_data_cutover_prep.py``.
"""

from __future__ import annotations

import threading
import time
from dataclasses import replace
from datetime import date, timedelta

import pytest

from apps.worker.oday_worker.main import ODayWorker
from modules.forecastops import (
    ForecastOpsService,
    StoreDayObservation,
    default_forecast_alert_policy,
)
from modules.forecastops.runtime import ForecastOpsRuntimeConfigurationError
from modules.forecastops.workers import ForecastOpsForecastWorker
from shared.governance import InMemoryDecisionPolicyRepository
from shared.infrastructure.persistence.factory import _durable_bundle, build_persistence
from shared.jobs.queue import JobRequest, JobStatus
from shared.jobs.registry import JobRegistry

TENANT_ID = "tenant-test"


def _forecast_policy_repository() -> InMemoryDecisionPolicyRepository:
    return InMemoryDecisionPolicyRepository(
        [default_forecast_alert_policy(TENANT_ID)]
    )


@pytest.fixture
def db_path(tmp_path) -> str:
    return str(tmp_path / "durable.sqlite3")


def _queued_of_type(bundle, job_type: str) -> list:
    return [rec for rec in bundle.job_queue._jobs.values() if rec.job_type == job_type]


def _seed_forecast_series(bundle, store_id: str) -> None:
    start = date(2026, 4, 1)
    ForecastOpsService(repository=bundle.forecastops_repository).ingest_timeseries(
        (
            StoreDayObservation(
                store_id=store_id,
                business_date=start + timedelta(days=index),
                actual_revenue=80_000 + index * 250 + (index % 7) * 900,
                source_snapshot_ids=(f"pos-{index:03d}",),
            )
            for index in range(70)
        ),
        tenant_id=TENANT_ID,
    )


def test_idle_worker_loop_exports_metrics_without_claiming_a_job(monkeypatch) -> None:
    from apps.worker.oday_worker import main as runtime

    worker = ODayWorker(persistence=build_persistence(), audit_only=True)
    stop = threading.Event()
    exports = []
    monkeypatch.setattr(worker, "export_metrics", lambda: exports.append(True))
    monkeypatch.setattr(runtime.time, "sleep", lambda seconds: stop.set())
    worker.loop(stop_event=stop)
    assert exports == [True]


def test_worker_forecast_job_claims_and_succeeds() -> None:
    """A forecast job is claimed, executed against the repository, and succeeds."""
    bundle = build_persistence()
    bundle = replace(bundle, forecastops_policy_repository=_forecast_policy_repository())
    _seed_forecast_series(bundle, "store-001")
    job, created = bundle.job_queue.enqueue(
        JobRequest(
            job_type="forecast",
            payload={"tenant_id": TENANT_ID, "store_id": "store-001"},
        ),
        correlation_id="corr-forecast",
    )
    assert created is True

    worker = ODayWorker(persistence=bundle)
    assert worker.run_once() is True
    assert bundle.job_queue.get(job.job_id).status == JobStatus.SUCCEEDED


def test_production_forecast_worker_rejects_unregistered_baseline_configuration(
    db_path: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("ODP_REQUIRE_LIVE_DATA", "true")
    monkeypatch.setenv("ODP_PRODUCT_MODE", "production")
    monkeypatch.setenv("ODP_FORECAST_ENGINE", "statsforecast")
    monkeypatch.setenv("ODP_FORECAST_MODEL", "seasonal_naive")
    bundle = _durable_bundle(db_path)
    try:
        with pytest.raises(
            ForecastOpsRuntimeConfigurationError,
            match="registered MLflow estimator runtime",
        ):
            ForecastOpsForecastWorker(repository=bundle.forecastops_repository)
    finally:
        bundle.engine.close()


def test_worker_renews_lease_and_completes_with_latest_version() -> None:
    bundle = build_persistence()
    registry = JobRegistry()

    def slow_handler(_job, _persistence) -> None:
        time.sleep(0.06)

    registry.register("slow-success", slow_handler)
    job, _ = bundle.job_queue.enqueue(
        JobRequest(job_type="slow-success", payload={}),
        correlation_id="corr-slow-success",
    )
    worker = ODayWorker(
        persistence=bundle,
        registry=registry,
        heartbeat_interval_seconds=0.01,
    )

    assert worker.run_once() is True
    persisted = bundle.job_queue.get(job.job_id)
    assert persisted is not None
    assert persisted.status == JobStatus.SUCCEEDED
    assert persisted.version >= 4
    assert persisted.locked_by is None
    assert persisted.lease_expires_at is None


def test_stale_worker_cannot_overwrite_replacement_worker(tmp_path) -> None:
    bundle = _durable_bundle(str(tmp_path / "stale-worker.sqlite3"))
    registry = JobRegistry()
    started = threading.Event()
    release = threading.Event()

    def blocked_handler(_job, _persistence) -> None:
        started.set()
        assert release.wait(timeout=5)

    registry.register("lease-stolen", blocked_handler)
    job, _ = bundle.job_queue.enqueue(
        JobRequest(job_type="lease-stolen", payload={}),
        correlation_id="corr-lease-stolen",
    )
    worker = ODayWorker(
        persistence=bundle,
        registry=registry,
        heartbeat_interval_seconds=0.01,
    )
    thread = threading.Thread(target=worker.run_once)
    try:
        thread.start()
        assert started.wait(timeout=5)
        time.sleep(0.03)
        current = bundle.job_queue.get(job.job_id)
        assert current is not None
        bundle.engine.execute(
            "UPDATE durable_jobs SET fence_token = ?, version = ?, locked_by = ? WHERE job_id = ?",
            (
                current.fence_token + 1,
                current.version + 1,
                "replacement-worker",
                job.job_id,
            ),
        )
        release.set()
        thread.join(timeout=5)
        assert not thread.is_alive()

        persisted = bundle.job_queue.get(job.job_id)
        assert persisted is not None
        assert persisted.status == JobStatus.RUNNING
        assert persisted.locked_by == "replacement-worker"
        assert persisted.fence_token == current.fence_token + 1
    finally:
        release.set()
        thread.join(timeout=5)
        bundle.engine.close()


def test_worker_retries_three_times_then_dead_letters() -> None:
    """A permanently failing job requeues 3 times, then is marked FAILED."""
    bundle = build_persistence()
    job, _ = bundle.job_queue.enqueue(
        JobRequest(job_type="does-not-exist", payload={}),
        correlation_id="corr-fail",
    )

    worker = ODayWorker(persistence=bundle)

    # Attempts 1-3 requeue with an incrementing retry counter.
    for expected_retry in (1, 2, 3):
        assert worker.run_once() is True
        record = bundle.job_queue.get(job.job_id)
        assert record.status == JobStatus.QUEUED
        assert record.payload["_retry_count"] == expected_retry

    # Fourth attempt exhausts retries and dead-letters the job.
    assert worker.run_once() is True
    assert bundle.job_queue.get(job.job_id).status == JobStatus.FAILED

    # Dead-lettered job is no longer claimable.
    assert worker.run_once() is False


def test_queue_enqueue_is_idempotent_by_key() -> None:
    """Deterministic queue-level idempotency: same key never duplicates a job."""
    bundle = build_persistence()
    request = JobRequest(
        job_type="store-ops-materialize",
        payload={"tenant_id": TENANT_ID},
        idempotency_key="store-ops-materialize:fixed-window",
    )

    first, created_first = bundle.job_queue.enqueue(request, correlation_id="c1")
    second, created_second = bundle.job_queue.enqueue(request, correlation_id="c2")

    assert created_first is True
    assert created_second is False
    assert first.job_id == second.job_id
    assert len(_queued_of_type(bundle, "store-ops-materialize")) == 1
