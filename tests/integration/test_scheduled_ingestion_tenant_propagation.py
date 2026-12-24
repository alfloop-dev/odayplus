"""Tenant identity through the scheduled path
(ODP-DEV-INGESTION-TENANT-SCHEDULER-001).

A scheduled job has no authenticated principal, so its tenant can only come from
deployment configuration. These tests pin what replaced the silent default:

1. a scheduler tick with no configured tenant enqueues nothing and says why;
2. the configured tenant reaches the job payload and its idempotency key;
3. a job left in the queue without a tenant is dead-lettered, not retried.

The job is ``store-ops-materialize``, the only recurring job the scheduler
enqueues. The ingestion runs and watermarks this module used to follow went with
the retired external fetch (ODP-LEGACY-EXTERNAL-CUTOVER-RETIRE-261221).
"""

from __future__ import annotations

from dataclasses import replace
from types import SimpleNamespace

import pytest

from apps.scheduler.oday_scheduler.main import (
    FALLBACK_TENANT_ENV_VAR,
    SCHEDULED_TENANT_ENV_VAR,
    STORE_OPS_MATERIALIZE_JOB_TYPE,
    ODayScheduler,
    SchedulerTenantConfigurationError,
    resolve_scheduled_tenant_id,
)
from apps.worker.oday_worker.main import ODayWorker
from shared.infrastructure.persistence.factory import build_persistence
from shared.jobs.queue import JobRequest, JobStatus

TENANT_A = "tenant-alpha"
TENANT_B = "tenant-beta"


@pytest.fixture()
def bundle():
    """A deployment with recurring work, so an empty queue means a refusal."""
    return replace(build_persistence(), store_ops_repository=SimpleNamespace(is_live=True))


def _jobs(bundle) -> list:
    return list(bundle.job_queue._jobs.values())


# -- 1. no silent default tenant ---------------------------------------------


def test_scheduler_tick_without_configured_tenant_enqueues_nothing(bundle) -> None:
    """A tenant-less deployment fails closed instead of scheduling an unscoped run."""
    scheduler = ODayScheduler(persistence=bundle, env={})

    with pytest.raises(SchedulerTenantConfigurationError) as excinfo:
        scheduler.run_once()

    # Actionable: it names both env vars and the constructor escape hatch.
    message = str(excinfo.value)
    assert SCHEDULED_TENANT_ENV_VAR in message
    assert FALLBACK_TENANT_ENV_VAR in message
    assert "ODayScheduler(tenant_id=...)" in message
    assert excinfo.value.code == "scheduled_ingestion_tenant_missing"

    # Fail-closed: no job was enqueued at all, so nothing downstream can guess.
    assert _jobs(bundle) == []


def test_scheduler_loop_keeps_reporting_missing_tenant_without_enqueueing(bundle) -> None:
    """``loop`` must not crash on the misconfiguration, and must not enqueue."""
    scheduler = ODayScheduler(persistence=bundle, env={})

    class _OneShot:
        def __init__(self) -> None:
            self._calls = 0

        def is_set(self) -> bool:
            self._calls += 1
            return self._calls > 1

    scheduler.loop(stop_event=_OneShot(), interval=0.0)

    assert _jobs(bundle) == []


# -- 2. the configured tenant reaches the job --------------------------------


def test_scheduled_tenant_is_read_from_environment_with_fallback() -> None:
    assert resolve_scheduled_tenant_id({SCHEDULED_TENANT_ENV_VAR: TENANT_A}) == TENANT_A
    assert resolve_scheduled_tenant_id({FALLBACK_TENANT_ENV_VAR: TENANT_B}) == TENANT_B
    # The ingestion-specific variable wins over the process-wide fallback.
    assert (
        resolve_scheduled_tenant_id(
            {SCHEDULED_TENANT_ENV_VAR: TENANT_A, FALLBACK_TENANT_ENV_VAR: TENANT_B}
        )
        == TENANT_A
    )
    assert resolve_scheduled_tenant_id({SCHEDULED_TENANT_ENV_VAR: "  "}) == ""


def test_configured_tenant_reaches_the_job_payload(bundle) -> None:
    ODayScheduler(persistence=bundle, env={SCHEDULED_TENANT_ENV_VAR: TENANT_A}).run_once()

    assert [(job.job_type, job.payload) for job in _jobs(bundle)] == [
        (STORE_OPS_MATERIALIZE_JOB_TYPE, {"tenant_id": TENANT_A})
    ]


def test_two_tenants_in_the_same_window_are_scheduled_separately(bundle) -> None:
    """The tenant is part of the queue idempotency key, so neither is dropped."""
    ODayScheduler(persistence=bundle, tenant_id=TENANT_A).run_once()
    ODayScheduler(persistence=bundle, tenant_id=TENANT_B).run_once()

    assert sorted(job.payload["tenant_id"] for job in _jobs(bundle)) == [TENANT_A, TENANT_B]


# -- 3. a queued job without a tenant ----------------------------------------


@pytest.mark.parametrize("job_type", [STORE_OPS_MATERIALIZE_JOB_TYPE, "external-fetch"])
def test_job_without_tenant_is_dead_lettered_not_retried(bundle, job_type) -> None:
    """An untenanted payload is a misconfiguration no retry can fix."""
    job, _ = bundle.job_queue.enqueue(
        JobRequest(job_type=job_type, payload={}), correlation_id="corr-missing-tenant"
    )

    assert ODayWorker(persistence=bundle).run_once() is True

    executed = bundle.job_queue.get(job.job_id)
    assert executed.status == JobStatus.FAILED
    assert executed.attempts == 1
    assert "_retry_count" not in executed.payload
    assert bundle.ingestion_run_store.list_runs() == []
