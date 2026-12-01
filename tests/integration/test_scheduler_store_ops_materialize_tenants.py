"""Scheduler fans store-ops-materialize out to every active tenant.

ODP-STOREOPS-MATERIALIZE-ALL-TENANTS-261201: the dev scheduler's configured
tenant is the deploy smoke tenant, while operators read Store Ops for the
canonical tenants in ``core.tenants``. Each tick therefore enqueues one
materialize job per tenant in (configured tenant) UNION (active listed
tenants). ``external-fetch`` and the native intake handoff stay single-tenant.
"""

from __future__ import annotations

from dataclasses import replace
from types import SimpleNamespace
from typing import Any

import pytest

from apps.scheduler.oday_scheduler.main import (
    EXTERNAL_FETCH_JOB_TYPE,
    STORE_OPS_MATERIALIZE_JOB_TYPE,
    ODayScheduler,
    SchedulerTenantConfigurationError,
)
from modules.external_data.application.market_data_facade import (
    CUTOVER_MODE_LEGACY_ONLY,
    CUTOVER_MODE_PLATFORM_PRIMARY,
    FACADE_MODE_ENV,
)
from shared.domain.models import Tenant
from shared.infrastructure.persistence.factory import build_persistence
from shared.infrastructure.persistence.repositories import InMemoryTenantRepository

CONFIGURED = "e34f2117-de4b-478c-82fd-13c4ef428d42"
OPERATOR = "d4fe5181-da2c-5438-bd12-230036ea6f59"
SECOND = "tenant-second"
INACTIVE = "tenant-inactive"


class _RaisingTenantRepository:
    def list_tenants(self) -> list[Tenant]:
        raise RuntimeError("core.tenants unavailable")


def _tenants(*tenants: Tenant) -> InMemoryTenantRepository:
    repository = InMemoryTenantRepository()
    for tenant in tenants:
        repository.save_tenant(tenant)
    return repository


def _scheduler(
    tenant_repository: Any,
    *,
    live: bool = True,
    tenant_id: str | None = CONFIGURED,
    mode: str = CUTOVER_MODE_PLATFORM_PRIMARY,
) -> tuple[ODayScheduler, list[Any], list[dict[str, Any]]]:
    bundle = build_persistence(mode="memory")
    overrides: dict[str, Any] = {"tenant_repository": tenant_repository}
    if live:
        overrides["store_ops_repository"] = SimpleNamespace(is_live=True)
    scheduler = ODayScheduler(
        persistence=replace(bundle, **overrides),
        tenant_id=tenant_id,
        env={FACADE_MODE_ENV: mode},
    )
    enqueued: list[Any] = []
    original_enqueue = scheduler.job_queue.enqueue

    def tracking_enqueue(request: Any, **kwargs: Any) -> Any:
        enqueued.append(request)
        return original_enqueue(request, **kwargs)

    scheduler.job_queue.enqueue = tracking_enqueue
    errors: list[dict[str, Any]] = []
    original_error = scheduler.telemetry.logger.error

    def tracking_error(message: str, **kwargs: Any) -> Any:
        errors.append({"message": message, **kwargs})
        return original_error(message, **kwargs)

    scheduler.telemetry.logger.error = tracking_error
    return scheduler, enqueued, errors


def _materialize(enqueued: list[Any]) -> list[Any]:
    return [r for r in enqueued if r.job_type == STORE_OPS_MATERIALIZE_JOB_TYPE]


def test_configured_and_active_tenants_each_get_one_job() -> None:
    scheduler, enqueued, errors = _scheduler(
        _tenants(
            Tenant(tenant_id=OPERATOR, tenant_name="operator"),
            Tenant(tenant_id=INACTIVE, tenant_name="gone", status="inactive"),
            Tenant(tenant_id=SECOND, tenant_name="second"),
        )
    )

    scheduler.run_once()

    jobs = _materialize(enqueued)
    assert [job.payload for job in jobs] == [
        {"tenant_id": CONFIGURED},
        {"tenant_id": OPERATOR},
        {"tenant_id": SECOND},
    ]
    keys = [job.idempotency_key for job in jobs]
    assert len(set(keys)) == 3
    for job in jobs:
        assert job.idempotency_key.startswith(
            f"store-ops-materialize:{job.payload['tenant_id']}:"
        )
    assert len(scheduler.job_queue._jobs) == 3
    assert errors == []


def test_configured_tenant_listed_in_core_tenants_is_enqueued_once() -> None:
    scheduler, enqueued, _ = _scheduler(
        _tenants(
            Tenant(tenant_id=OPERATOR, tenant_name="operator"),
            Tenant(tenant_id=CONFIGURED, tenant_name="smoke"),
        )
    )

    scheduler.run_once()

    assert [job.payload["tenant_id"] for job in _materialize(enqueued)] == [
        CONFIGURED,
        OPERATOR,
    ]


def test_tenant_listing_failure_still_enqueues_configured_tenant_and_logs() -> None:
    scheduler, enqueued, errors = _scheduler(_RaisingTenantRepository())

    scheduler.run_once()

    assert [job.payload["tenant_id"] for job in _materialize(enqueued)] == [CONFIGURED]
    assert len(errors) == 1
    assert errors[0]["error_code"] == "RuntimeError"
    assert errors[0]["resource"] == "scheduler/tick"
    assert "core.tenants unavailable" in errors[0]["message"]


def test_one_tenant_enqueue_failure_does_not_block_the_others() -> None:
    scheduler, enqueued, errors = _scheduler(
        _tenants(
            Tenant(tenant_id=OPERATOR, tenant_name="operator"),
            Tenant(tenant_id=SECOND, tenant_name="second"),
        )
    )
    tracking_enqueue = scheduler.job_queue.enqueue

    def failing_for_operator(request: Any, **kwargs: Any) -> Any:
        if request.payload.get("tenant_id") == OPERATOR:
            enqueued.append(request)
            raise RuntimeError("queue write failed")
        return tracking_enqueue(request, **kwargs)

    scheduler.job_queue.enqueue = failing_for_operator

    scheduler.run_once()

    assert [job.payload["tenant_id"] for job in _materialize(enqueued)] == [
        CONFIGURED,
        OPERATOR,
        SECOND,
    ]
    stored = sorted(record.payload["tenant_id"] for record in scheduler.job_queue._jobs.values())
    assert stored == sorted([CONFIGURED, SECOND])
    assert [error["error_code"] for error in errors] == ["RuntimeError"]
    assert "queue write failed" in errors[0]["message"]


def test_non_live_store_ops_repository_enqueues_no_materialize_job() -> None:
    scheduler, enqueued, _ = _scheduler(
        _tenants(Tenant(tenant_id=OPERATOR, tenant_name="operator")), live=False
    )

    scheduler.run_once()

    assert _materialize(enqueued) == []


def test_missing_configured_tenant_raises_before_enqueueing_anything() -> None:
    scheduler, enqueued, _ = _scheduler(
        _tenants(Tenant(tenant_id=OPERATOR, tenant_name="operator")), tenant_id=""
    )

    with pytest.raises(SchedulerTenantConfigurationError):
        scheduler.run_once()

    assert enqueued == []


def test_external_fetch_stays_on_the_configured_tenant_only() -> None:
    scheduler, enqueued, _ = _scheduler(
        _tenants(Tenant(tenant_id=OPERATOR, tenant_name="operator")),
        mode=CUTOVER_MODE_LEGACY_ONLY,
    )

    scheduler.run_once()

    fetches = [job for job in enqueued if job.job_type == EXTERNAL_FETCH_JOB_TYPE]
    assert [job.payload["tenant_id"] for job in fetches] == [CONFIGURED]
    assert [job.payload["tenant_id"] for job in _materialize(enqueued)] == [
        CONFIGURED,
        OPERATOR,
    ]
