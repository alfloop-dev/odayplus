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


def _upgrade_operational_policy(db, monkeypatch):
    """Execute the ordered Alembic revision, not a test-local policy seed."""
    import runpy

    revision = runpy.run_path(
        "infra/db/migrations/versions/0034_forecast_operational_dimensions.py"
    )
    assert revision["revision"] == "0034" and revision["down_revision"] == "0033"
    with db.connect() as conn, monkeypatch.context() as patch:
        patch.setattr(
            revision["op"], "get_bind",
            lambda: SimpleNamespace(connection=SimpleNamespace(driver_connection=conn)),
        )
        revision["upgrade"]()


def test_sql_v2_worker_persists_four_independent_dimensions_and_reopens(
    four_dimension_policy_db, monkeypatch,
):
    from apps.worker.oday_worker.handlers import handle_forecast
    from modules.forecastops.domain.forecasting import OPERATIONAL_DIMENSIONS, AlertLevel

    case = four_dimension_policy_db
    _upgrade_operational_policy(case.db, monkeypatch)
    policy = case.forecastops_policy_repository.find_effective(
        policy_kind="forecast_alert", tenant_id=case.tenant_id, at=case.origin,
    )
    assert policy.policy_label == "four-light-policy-v2"
    assert policy.declared_inputs == (
        "sitescore_gap_ratio", "unit_cost", "cs_topic", "equipment_downtime",
    )
    for metric, spec in OPERATIONAL_DIMENSIONS.items():
        config = policy.parameters["operational_dimensions"][metric]
        expected = spec.to_dict()
        for key in ("unit", "window", "max_staleness_days", "thresholds"):
            assert config[key] == expected[key]

    handle_forecast(case.job, case)
    # Read from a second engine/repository, not the producer's object graph.
    engine, reloaded = _repository(case.db.url())
    try:
        forecasts = reloaded.history(case.tenant_id, "store-w28-pg")
        assert {row.target_metric for row in forecasts} == set(OPERATIONAL_DIMENSIONS)
        assert len({row.forecast_output_id for row in forecasts}) == 4
        # Versions count per store and dimension, and every dimension of the
        # same batch is current (the store group keeps a unique storage seq).
        assert {row.target_metric: row.forecast_version for row in forecasts} == {
            metric: 1 for metric in OPERATIONAL_DIMENSIONS
        }
        current = [row for row in reloaded.latest_forecasts(case.tenant_id) if row.store_id == "store-w28-pg"]
        assert sorted(row.forecast_output_id for row in current) == sorted(
            row.forecast_output_id for row in forecasts
        )
        predictions = reloaded.get_predictions(case.tenant_id, "pred-run-forecast-" + case.job.job_id)
        assert len(predictions) == 4
        assert {row.target_name: row.unit for row in predictions} == {
            metric: spec.unit for metric, spec in OPERATIONAL_DIMENSIONS.items()
        }
        alerts = reloaded.list_alerts_by_store(case.tenant_id, "store-w28-pg")
        assert len(alerts) == 4
        assert all(alert.policy_version_id == policy.policy_version_id for alert in alerts)
        assert all(alert.alert_level is AlertLevel.RED for alert in alerts)
        by_metric = {row.evidence_json["target_metric"]: row for row in alerts}
        for metric in ("unit_cost", "cs_topic", "equipment_downtime"):
            assert by_metric[metric].evidence_json["source_event_ids"]
        cost_alert = by_metric["unit_cost"]
        reloaded.save_alert(cost_alert.close_with_disposition(
            disposition="TRUE_POSITIVE", actor="simulated-operator", now=case.origin,
        ))
        handle_forecast(case.job, case)
        assert len(reloaded.history(case.tenant_id, "store-w28-pg")) == 4
        closed = reloaded.get_alert(case.tenant_id, cost_alert.alert_id)
        assert closed.status == "closed" and closed.disposition == "TRUE_POSITIVE"
    finally:
        engine.close()


def test_sql_v2_seed_preserves_history_and_is_shared_by_onboarding(
    four_dimension_policy_db, monkeypatch,
):
    case = four_dimension_policy_db
    with case.db.connect() as conn:
        before = conn.execute(
            "SELECT row_to_json(p) FROM workflow.decision_policies p "
            "WHERE tenant_id = %s ORDER BY policy_version_id", (case.tenant_id,),
        ).fetchall()
    _upgrade_operational_policy(case.db, monkeypatch)
    with case.db.connect() as conn:
        after = conn.execute(
            "SELECT row_to_json(p) FROM workflow.decision_policies p "
            "WHERE tenant_id = %s ORDER BY policy_version_id", (case.tenant_id,),
        ).fetchall()
        by_id = {row[0]["policy_version_id"]: row[0] for row in after}
        for (old,) in before:
            current = by_id[old["policy_version_id"]].copy()
            if old["policy_label"] == "four-light-policy-v1":
                assert datetime.fromisoformat(current["effective_to"]) == datetime(2026, 12, 21, tzinfo=UTC)
                current["effective_to"] = old["effective_to"]
            assert current == old
        new_tenant = str(uuid4())
        conn.execute("INSERT INTO core.tenants VALUES (%s)", (new_tenant,))
        for tenant in (case.tenant_id, new_tenant):
            resolved = conn.execute("""
                SELECT (
                    SELECT policy_label FROM workflow.decision_policies
                    WHERE tenant_id = %s AND policy_kind = 'forecast_alert'
                      AND effective_from <= at AND (effective_to IS NULL OR at < effective_to)
                ) FROM (VALUES
                    (TIMESTAMPTZ '2026-08-31 00:00:00+00'),
                    (TIMESTAMPTZ '2026-12-20 23:59:59.999999+00'),
                    (TIMESTAMPTZ '2026-12-21 00:00:00+00')
                ) AS instants(at) ORDER BY at
            """, (tenant,)).fetchall()
            assert [row[0] for row in resolved] == [
                "four-light-policy-0.0.0-retrofit", "four-light-policy-v1", "four-light-policy-v2",
            ]
        snapshot = conn.execute(
            "SELECT row_to_json(p) FROM workflow.decision_policies p ORDER BY policy_version_id"
        ).fetchall()
    _upgrade_operational_policy(case.db, monkeypatch)
    with case.db.connect() as conn:
        conn.execute("SELECT workflow.seed_forecast_alert_policy(%s)", (case.tenant_id,))
        conn.execute("SELECT workflow.seed_forecast_alert_policy(%s)", (new_tenant,))
        assert conn.execute(
            "SELECT row_to_json(p) FROM workflow.decision_policies p ORDER BY policy_version_id"
        ).fetchall() == snapshot


@pytest.mark.parametrize("customization", ["thresholds", "declared_inputs", "approval", "custom_version", "retired"])
def test_sql_v2_seed_never_overwrites_or_reactivates_custom_policies(
    four_dimension_policy_db, monkeypatch, customization,
):
    case = four_dimension_policy_db
    with case.db.connect() as conn:
        if customization == "thresholds":
            conn.execute("""
                UPDATE workflow.decision_policies
                SET parameters = jsonb_set(parameters, '{thresholds,0,value}', '-0.99')
                WHERE tenant_id = %s AND policy_label = 'four-light-policy-v1'
            """, (case.tenant_id,))
        elif customization == "declared_inputs":
            conn.execute("""
                UPDATE workflow.decision_policies SET declared_inputs = ARRAY['custom-input']
                WHERE tenant_id = %s AND policy_label = 'four-light-policy-v1'
            """, (case.tenant_id,))
        elif customization == "approval":
            conn.execute("""
                UPDATE workflow.decision_policies SET approved_by = 'tenant-policy-owner'
                WHERE tenant_id = %s AND policy_label = 'four-light-policy-v1'
            """, (case.tenant_id,))
        elif customization == "custom_version":
            conn.execute("""
                UPDATE workflow.decision_policies
                SET policy_version_id = 'four-light-policy-custom:' || tenant_id::text,
                    policy_label = 'four-light-policy-custom', policy_version = '1.1.0'
                WHERE tenant_id = %s AND policy_label = 'four-light-policy-v1'
            """, (case.tenant_id,))
        else:
            conn.execute("""
                UPDATE workflow.decision_policies SET effective_to = '2026-12-01 00:00:00+00'
                WHERE tenant_id = %s AND policy_label = 'four-light-policy-v1'
            """, (case.tenant_id,))
        snapshot = conn.execute(
            "SELECT row_to_json(p) FROM workflow.decision_policies p ORDER BY policy_version_id"
        ).fetchall()
    _upgrade_operational_policy(case.db, monkeypatch)
    with case.db.connect() as conn:
        conn.execute("SELECT workflow.seed_forecast_alert_policy(%s)", (case.tenant_id,))
        assert conn.execute(
            "SELECT row_to_json(p) FROM workflow.decision_policies p ORDER BY policy_version_id"
        ).fetchall() == snapshot
