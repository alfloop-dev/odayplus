from __future__ import annotations

import os
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from pathlib import Path
from threading import Barrier
from types import SimpleNamespace
from uuid import uuid4

import pytest

from modules.forecastops import (
    ForecastInput,
    ForecastOpsService,
    StoreDayObservation,
    default_forecast_alert_policy,
)
from shared.governance import InMemoryDecisionPolicyRepository
from shared.infrastructure.persistence import DurableForecastOpsRepository
from shared.infrastructure.persistence.document_store import SqliteDocumentStore
from shared.infrastructure.persistence.postgresql import PostgresEngine



def _repository(database_url: str) -> tuple[PostgresEngine, DurableForecastOpsRepository]:
    engine = PostgresEngine(
        database_url,
        bootstrap=True,
        validate_schema=False,
        min_pool_size=1,
        max_pool_size=2,
    )
    return engine, DurableForecastOpsRepository(SqliteDocumentStore(engine))


@pytest.mark.skipif(
    not os.environ.get("INTAKE_TEST_DATABASE_URL"),
    reason="INTAKE_TEST_DATABASE_URL is not configured",
)
def test_postgresql_multi_instance_forecast_sequence_is_atomic() -> None:
    database_url = os.environ["INTAKE_TEST_DATABASE_URL"]
    engine_a, repository_a = _repository(database_url)
    engine_b, repository_b = _repository(database_url)
    tenant_id = f"tenant-forecast-postgres-{uuid4()}"
    store_id = f"store-forecast-postgres-{uuid4()}"
    origin = datetime(2026, 7, 24, 10, 0, tzinfo=UTC)
    start = origin.date() - timedelta(days=7)
    forecast_input = ForecastInput(
        tenant_id=tenant_id,
        store_id=store_id,
        observations=tuple(
            StoreDayObservation(
                store_id=store_id,
                business_date=start + timedelta(days=index),
                actual_revenue=100_000.0 + index * 1_000.0,
                source_snapshot_ids=(f"orders-postgres-{index}",),
            )
            for index in range(7)
        ),
        prediction_origin_time=origin,
    )
    barrier = Barrier(2)

    def forecast(repository: DurableForecastOpsRepository, run_id: str) -> int:
        barrier.wait()
        result = ForecastOpsService(repository=repository).forecast(
            [forecast_input],
            prediction_run_id=run_id,
            scored_at=origin,
            policy_repository=InMemoryDecisionPolicyRepository(
                [default_forecast_alert_policy(tenant_id)]
            ),
        )
        return result.forecasts[0].forecast_version

    try:
        with ThreadPoolExecutor(max_workers=2) as executor:
            versions = sorted(
                executor.map(
                    lambda args: forecast(*args),
                    (
                        (repository_a, "pred-run-postgres-a"),
                        (repository_b, "pred-run-postgres-b"),
                    ),
                )
            )

        assert versions == [1, 2]
        history = repository_a.history(tenant_id, store_id)
        assert [item.forecast_version for item in history] == [1, 2]
        assert len({item.forecast_output_id for item in history}) == 2
    finally:
        engine_a.execute(
            "DELETE FROM durable_documents WHERE collection LIKE ?",
            (f"%:{tenant_id}",),
        )
        engine_a.close()
        engine_b.close()


@pytest.fixture
def four_dimension_policy_db(intake_blank_db, monkeypatch):
    """Real registry and durable documents, without the PostGIS-only baseline.

    Only the registry's two baseline dependencies are stubbed; policies, worker,
    evaluator and forecast persistence use their actual implementations.
    """
    monkeypatch.setenv("ODP_REQUIRE_LIVE_DATA", "false")
    monkeypatch.delenv("ODP_FORECAST_ENGINE", raising=False)
    monkeypatch.delenv("ODP_FORECAST_MODEL", raising=False)
    tenant_id = str(uuid4())
    with intake_blank_db.connect() as conn:
        conn.execute("""
            CREATE SCHEMA core;
            CREATE SCHEMA workflow;
            CREATE TABLE core.tenants (tenant_id UUID PRIMARY KEY);
            CREATE TABLE workflow.decisions (policy_version_id VARCHAR(100) NOT NULL);
        """)
        conn.execute("INSERT INTO core.tenants VALUES (%s)", (tenant_id,))
        conn.execute(Path("infra/db/migrations/000014_decision_policy_registry.sql").read_text())
    engine, repository = _repository(intake_blank_db.url())
    from shared.infrastructure.persistence.decision_policy import SqlDecisionPolicyRepository

    policies = SqlDecisionPolicyRepository(engine)
    origin = datetime(2026, 12, 21, 12, tzinfo=UTC)
    observations = [
        StoreDayObservation(
            store_id="store-w28-pg",
            business_date=origin.date() - timedelta(days=day),
            actual_revenue=50.0,
            site_score_baseline_p50=100.0,
            source_snapshot_ids=(f"simulated-revenue-{day}",),
        )
        for day in range(7, 0, -1)
    ]
    ForecastOpsService(repository=repository, runtime_mode="local").ingest_timeseries(
        observations, tenant_id=tenant_id,
    )
    from shared.jobs.queue import JobRecord

    business_date = (origin - timedelta(days=1)).date().isoformat()
    job = JobRecord(
        job_id="w28-sql-policy-batch",
        job_type="forecast",
        created_at=origin,
        payload={
            "tenant_id": tenant_id,
            "store_id": "store-w28-pg",
            "prediction_origin_time": origin.isoformat(),
            "operational_events": {
                "unit_cost": [{
                    "event_id": "simulated-cost", "business_date": business_date,
                    "total_cost": 1500.0, "service_units": 100.0,
                    "baseline_unit_cost": 10.0,
                    "source_snapshot_ids": ["simulated-cost-snapshot"],
                }],
                "cs_topic": [{
                    "event_id": "simulated-cs", "business_date": business_date,
                    "topic": "stuck", "topic_case_count": 25, "total_service_orders": 100,
                    "source_snapshot_ids": ["simulated-cs-snapshot"],
                }],
                "equipment_downtime": [{
                    "event_id": "simulated-downtime", "business_date": business_date,
                    "machine_id": "machine-1", "downtime_minutes": 250.0,
                    "scheduled_minutes": 1000.0,
                    "source_snapshot_ids": ["simulated-downtime-snapshot"],
                }],
            },
        },
        correlation_id="w28-sql-policy-batch",
    )
    try:
        yield SimpleNamespace(
            db=intake_blank_db, engine=engine, tenant_id=tenant_id, origin=origin,
            job=job, forecastops_repository=repository, forecastops_policy_repository=policies,
        )
    finally:
        engine.close()


def test_sql_v1_worker_four_dimensions_fails_before_any_forecast_save(four_dimension_policy_db):
    from apps.worker.oday_worker.handlers import handle_forecast
    from modules.forecastops.domain.forecasting import ForecastAlertPolicyError

    case = four_dimension_policy_db
    with pytest.raises(ForecastAlertPolicyError, match="has no operational_dimensions"):
        handle_forecast(case.job, case)
    assert case.forecastops_repository.history(case.tenant_id, "store-w28-pg") == []
    assert case.forecastops_repository.list_alerts_by_store(case.tenant_id, "store-w28-pg") == []
