from __future__ import annotations

from datetime import UTC, date, datetime

import pytest
from fastapi.testclient import TestClient

from apps.api.oday_api.main import create_app
from modules.forecastops import (
    AlertLevel,
    ForecastInput,
    ForecastOpsError,
    ForecastOpsNotFoundError,
    ForecastOpsService,
    InMemoryForecastOpsRepository,
    StoreDayObservation,
    build_store_timeseries,
    default_forecast_alert_policy,
    run_forecastops_batch_forecast,
)
from shared.audit import AuditEvent
from shared.governance import InMemoryDecisionPolicyRepository
from tests.integration._authz import AUDIT_HEADERS, FORECASTOPS_HEADERS

PREDICTION_TIME = datetime(2026, 6, 27, 9, 0, tzinfo=UTC)
TENANT_ID = "tenant-test"


def _policy_repository() -> InMemoryDecisionPolicyRepository:
    return InMemoryDecisionPolicyRepository([default_forecast_alert_policy(TENANT_ID)])


def _app():
    return create_app(forecastops_policy_repository=_policy_repository())


# The audit read is RBAC-guarded and tenant-scoped: an auditor reads only the
# events of the tenant its principal is scoped to.
TENANT_ID = FORECASTOPS_HEADERS["x-tenant-id"]
AUDIT_READ_HEADERS = {**AUDIT_HEADERS, "x-tenant-id": TENANT_ID}
OTHER_TENANT_AUDIT_HEADERS = {**AUDIT_HEADERS, "x-tenant-id": "tenant-other"}


def _observation(day: int, revenue: float, baseline: float = 100_000.0) -> StoreDayObservation:
    return StoreDayObservation(
        store_id="store-001",
        business_date=date(2026, 6, day),
        actual_revenue=revenue,
        machine_cycles=int(revenue / 100),
        site_score_baseline_p50=baseline,
        source_snapshot_ids=(f"pos-202606{day:02d}",),
    )


def test_store_timeseries_view_groups_and_orders_observations() -> None:
    series = build_store_timeseries(
        [
            {"store_id": "store-b", "business_date": "2026-06-02", "actual_revenue": 90_000},
            {"store_id": "store-a", "business_date": "2026-06-02", "actual_revenue": 80_000},
            {"store_id": "store-a", "business_date": "2026-06-01", "actual_revenue": 70_000},
        ],
        tenant_id=TENANT_ID,
    )

    assert [item.store_id for item in series] == ["store-a", "store-b"]
    assert [point.business_date.isoformat() for point in series[0].observations] == [
        "2026-06-01",
        "2026-06-02",
    ]
    assert series[0].to_dict()["feature_version"] == "store-machine-timeseries-view-v1"


def test_forecast_job_emits_four_light_alerts_and_handoffs() -> None:
    repository = InMemoryForecastOpsRepository()
    service = ForecastOpsService(repository=repository, policy_repository=_policy_repository())
    observations = tuple(_observation(day, 80_000 - day * 2_000) for day in range(20, 27))

    result = service.forecast(
        [
            ForecastInput(
                tenant_id=TENANT_ID,
                store_id="store-001",
                observations=observations,
                prediction_origin_time=PREDICTION_TIME,
            )
        ],
        scored_at=PREDICTION_TIME,
    )

    forecast = result.forecasts[0]
    assert forecast.forecast_version == 1
    assert forecast.p10 <= forecast.p50 <= forecast.p90
    assert forecast.w4.p10 <= forecast.w4.p50 <= forecast.w4.p90
    assert forecast.w8.p10 <= forecast.w8.p50 <= forecast.w8.p90
    assert forecast.w12.p10 <= forecast.w12.p50 <= forecast.w12.p90
    assert forecast.w24.p10 <= forecast.w24.p50 <= forecast.w24.p90
    assert forecast.trajectory_class == "declining"
    assert forecast.sitescore_gap_ratio == -0.72

    alert = result.alerts[0]
    assert alert.alert_level is AlertLevel.RED
    assert alert.alert_reason_code == "sitescore_gap"
    assert alert.evidence_json["policy_version"] == "four-light-policy-v1"

    handoff = result.handoffs[0]
    assert handoff.alert_id == alert.alert_id
    assert handoff.intervention_type == "maintenance"
    assert handoff.eligibility_status == "manual_review"
    assert "inspect_machine_uptime" in handoff.action_set_json["recommended_actions"]


def test_batch_worker_persists_versions() -> None:
    repository = InMemoryForecastOpsRepository()
    inputs = [
        {
            "tenant_id": TENANT_ID,
            "store_id": "store-001",
            "prediction_origin_time": PREDICTION_TIME.isoformat(),
            "observations": [
                {
                    "business_date": "2026-06-26",
                    "actual_revenue": 88_000,
                    "site_score_baseline_p50": 100_000,
                }
            ],
        }
    ]

    first = run_forecastops_batch_forecast(
        inputs=inputs,
        job_id="forecast-job-1",
        repository=repository,
        policy_repository=_policy_repository(),
    )
    second = run_forecastops_batch_forecast(
        inputs=inputs,
        job_id="forecast-job-2",
        repository=repository,
        policy_repository=_policy_repository(),
    )

    assert first.job_id == "forecast-job-1"
    assert first.status == "succeeded"
    assert first.to_dict()["forecasts"][0]["forecast_version"] == 1
    assert set(first.to_dict()["forecasts"][0]["forecast_bands"]) == {"w4", "w8", "w12", "w24"}
    assert second.to_dict()["forecasts"][0]["forecast_version"] == 2


def test_forecastops_api_runs_alert_handoff_loop_and_is_idempotent() -> None:
    client = TestClient(_app(), headers=FORECASTOPS_HEADERS)
    payload = {
        "prediction_origin_time": PREDICTION_TIME.isoformat(),
        "inputs": [
            {
                "store_id": "store-api-001",
                "observations": [
                    {
                        "business_date": "2026-06-25",
                        "actual_revenue": 120_000,
                        "site_score_baseline_p50": 120_000,
                        "source_snapshot_ids": ["pos-20260625"],
                    },
                    {
                        "business_date": "2026-06-26",
                        "actual_revenue": 90_000,
                        "site_score_baseline_p50": 120_000,
                        "source_snapshot_ids": ["pos-20260626"],
                    },
                ],
            }
        ],
    }

    response = client.post(
        "/forecastops/forecast-jobs",
        json=payload,
        headers={"x-correlation-id": "corr-forecast-1", "Idempotency-Key": "fo-idem-1"},
    )

    assert response.status_code == 202
    body = response.json()
    assert body["created"] is True
    assert body["correlation_id"] == "corr-forecast-1"
    assert set(body["forecasts"][0]["forecast_bands"]) == {"w4", "w8", "w12", "w24"}
    assert body["alerts"][0]["alert_level"] == "orange"
    assert body["handoffs"][0]["store_id"] == "store-api-001"
    assert body["handoffs"][0]["intervention_type"] == "promotion"
    job_id = body["job_id"]

    replay = client.post(
        "/forecastops/forecast-jobs",
        json=payload,
        headers={"x-correlation-id": "corr-forecast-1", "Idempotency-Key": "fo-idem-1"},
    )
    assert replay.json()["created"] is False
    assert replay.json()["job_id"] == job_id
    assert replay.json()["forecasts"][0]["forecast_version"] == 1

    forecasts = client.get("/forecastops/forecasts")
    assert forecasts.json()["count"] == 1
    assert forecasts.json()["items"][0]["forecast_version"] == 1
    alerts = client.get("/forecastops/alerts", params={"level": "orange"})
    assert alerts.json()["count"] == 1
    handoffs = client.get("/forecastops/intervention-handoffs")
    assert handoffs.json()["count"] == 1

    audit = client.get(
        "/audit/events",
        params={"correlation_id": "corr-forecast-1"},
        headers=AUDIT_READ_HEADERS,
    )
    assert audit.status_code == 200, audit.text
    assert any(
        event["event_type"] == "forecastops.forecasted.v1" for event in audit.json()["events"]
    )


def test_forecastops_prediction_run_replay() -> None:
    client = TestClient(_app(), headers=FORECASTOPS_HEADERS)
    payload = {
        "prediction_origin_time": PREDICTION_TIME.isoformat(),
        "inputs": [
            {
                "store_id": "store-replay-001",
                "observations": [
                    {
                        "business_date": "2026-06-25",
                        "actual_revenue": 100_000,
                        "site_score_baseline_p50": 100_000,
                    }
                ],
            }
        ],
    }
    response = client.post(
        "/forecastops/forecast-jobs",
        json=payload,
    )
    assert response.status_code == 202
    body = response.json()
    forecast = body["forecasts"][0]
    forecast_output_id = forecast["forecast_output_id"]
    prediction_run_id = forecast["prediction_run_id"]
    assert prediction_run_id.startswith("pred-run-forecast-")

    # 1. Fetch prediction run by ID
    pred_run_response = client.get(f"/forecastops/prediction-runs/{prediction_run_id}")
    assert pred_run_response.status_code == 200
    pred_run_body = pred_run_response.json()
    assert pred_run_body["prediction_run"]["prediction_run_id"] == prediction_run_id
    assert len(pred_run_body["predictions"]) == 1
    assert pred_run_body["predictions"][0]["entity_id"] == "store-replay-001"

    # 2. Fetch canonical forecast output by ID
    output_response = client.get(f"/forecastops/forecast-outputs/{forecast_output_id}")
    assert output_response.status_code == 200
    output_body = output_response.json()
    assert output_body["store_id"] == "store-replay-001"
    assert output_body["prediction_run_id"] == prediction_run_id


def _declining_result(repository: InMemoryForecastOpsRepository):
    service = ForecastOpsService(repository=repository, policy_repository=_policy_repository())
    observations = tuple(_observation(day, 80_000 - day * 2_000) for day in range(20, 27))
    return service, service.forecast(
        [
            ForecastInput(
                tenant_id=TENANT_ID,
                store_id="store-001",
                observations=observations,
                prediction_origin_time=PREDICTION_TIME,
            )
        ],
        scored_at=PREDICTION_TIME,
    )


def test_acknowledge_alert_persists_and_rejects_double_ack() -> None:
    repository = InMemoryForecastOpsRepository()
    service, result = _declining_result(repository)
    alert = result.alerts[0]
    assert alert.status == "open"

    acknowledged = service.acknowledge_alert(
        TENANT_ID,
        alert.alert_id,
        actor="ops-manager-01",
        note="triaged; machine downtime suspected",
    )
    assert acknowledged.status == "acknowledged"
    assert acknowledged.acknowledged_by == "ops-manager-01"
    assert acknowledged.acknowledged_at is not None
    assert acknowledged.acknowledgement_note == "triaged; machine downtime suspected"
    # Persisted, not just returned.
    assert repository.get_alert(TENANT_ID, alert.alert_id).status == "acknowledged"

    # Acknowledgement is a once-only action.
    with pytest.raises(ForecastOpsError):
        service.acknowledge_alert(TENANT_ID, alert.alert_id, actor="ops-manager-01")
    # Empty actor is rejected.
    with pytest.raises(ForecastOpsError):
        repository2 = InMemoryForecastOpsRepository()
        service2, result2 = _declining_result(repository2)
        service2.acknowledge_alert(TENANT_ID, result2.alerts[0].alert_id, actor="  ")
    # Unknown id → not-found.
    with pytest.raises(ForecastOpsNotFoundError):
        service.acknowledge_alert(
            TENANT_ID,
            "forecast-alert-does-not-exist",
            actor="ops-manager-01",
        )


def test_execute_handoff_links_intervention_and_rejects_reexecute() -> None:
    repository = InMemoryForecastOpsRepository()
    service, result = _declining_result(repository)
    handoff = result.handoffs[0]
    assert handoff.status == "proposed"

    executed = service.execute_handoff(
        TENANT_ID,
        handoff.handoff_id,
        actor="ops-dispatcher-01",
        intervention_id="intervention-linked-001",
    )
    assert executed.status == "dispatched"
    assert executed.executed_by == "ops-dispatcher-01"
    assert executed.executed_at is not None
    assert executed.intervention_id == "intervention-linked-001"
    assert repository.get_handoff(TENANT_ID, handoff.handoff_id).status == "dispatched"

    # A handoff cannot be dispatched twice.
    with pytest.raises(ForecastOpsError):
        service.execute_handoff(TENANT_ID, handoff.handoff_id, actor="ops-dispatcher-01")
    # Unknown id → not-found.
    with pytest.raises(ForecastOpsNotFoundError):
        service.execute_handoff(
            TENANT_ID,
            "intervention-handoff-missing",
            actor="ops-dispatcher-01",
        )


def test_api_acknowledge_alert_and_execute_handoff_with_audit() -> None:
    app = _app()
    client = TestClient(app, headers=FORECASTOPS_HEADERS)
    corr = {"x-correlation-id": "corr-forecast-ack-exec"}
    payload = {
        "prediction_origin_time": PREDICTION_TIME.isoformat(),
        "inputs": [
            {
                "store_id": "store-ack-001",
                "observations": [
                    {
                        "business_date": "2026-06-25",
                        "actual_revenue": 120_000,
                        "site_score_baseline_p50": 120_000,
                    },
                    {
                        "business_date": "2026-06-26",
                        "actual_revenue": 84_000,
                        "site_score_baseline_p50": 120_000,
                    },
                ],
            }
        ],
    }
    created = client.post("/forecastops/forecast-jobs", json=payload, headers=corr)
    assert created.status_code == 202
    assert created.json()["alerts"][0]["status"] == "open"

    # Acknowledge the persisted alert.
    alert_id = client.get("/forecastops/alerts").json()["items"][0]["alert_id"]
    ack = client.post(
        f"/forecastops/alerts/{alert_id}/acknowledge",
        json={"actor": "ops-manager-api", "note": "reviewed on ops board"},
        headers=corr,
    )
    assert ack.status_code == 200
    assert ack.json()["status"] == "acknowledged"
    assert ack.json()["acknowledged_by"] == "ops-manager-api"

    # Acknowledgement persists to the collection read.
    persisted = client.get("/forecastops/alerts").json()["items"][0]
    assert persisted["status"] == "acknowledged"
    assert persisted["acknowledged_at"] is not None

    # Double acknowledge is rejected with a domain 422.
    replay = client.post(
        f"/forecastops/alerts/{alert_id}/acknowledge",
        json={"actor": "ops-manager-api"},
        headers=corr,
    )
    assert replay.status_code == 422

    # Execute the handoff — the intervention handoff is executable.
    handoff_id = client.get("/forecastops/intervention-handoffs").json()["items"][0]["handoff_id"]
    execute = client.post(
        f"/forecastops/intervention-handoffs/{handoff_id}/execute",
        json={"actor": "ops-dispatcher-api", "intervention_id": "intervention-from-alert-001"},
        headers=corr,
    )
    assert execute.status_code == 200
    assert execute.json()["status"] == "dispatched"
    assert execute.json()["intervention_id"] == "intervention-from-alert-001"
    assert (
        client.get("/forecastops/intervention-handoffs").json()["items"][0]["status"]
        == "dispatched"
    )

    # Unknown ids fail closed.
    assert (
        client.post(
            "/forecastops/alerts/missing/acknowledge",
            json={"actor": "ops-manager-api"},
            headers=corr,
        ).status_code
        == 404
    )

    # Control: an event under the same correlation that names no tenant (as
    # events written before the writers recorded one did) is not readable by
    # any tenant's auditor.
    app.state.audit_log.record(
        AuditEvent(
            event_type="forecastops.alert.acknowledged.v1",
            actor="unowned-writer",
            action="acknowledge",
            resource="forecastops/alert/unowned",
            outcome="acknowledged",
            correlation_id="corr-forecast-ack-exec",
        )
    )

    # Both lifecycle actions are audited under the correlation id, in the
    # tenant the verified principal acted in.
    audit = client.get(
        "/audit/events",
        params={"correlation_id": "corr-forecast-ack-exec"},
        headers=AUDIT_READ_HEADERS,
    )
    assert audit.status_code == 200, audit.text
    events = audit.json()["events"]
    event_types = {event["event_type"] for event in events}
    assert "forecastops.alert.acknowledged.v1" in event_types
    assert "forecastops.handoff.executed.v1" in event_types
    lifecycle = [
        event
        for event in events
        if event["event_type"]
        in {"forecastops.alert.acknowledged.v1", "forecastops.handoff.executed.v1"}
    ]
    assert {event["resource"] for event in lifecycle} == {
        f"forecastops/alert/{alert_id}",
        f"forecastops/intervention-handoff/{handoff_id}",
    }
    assert {event["metadata"]["tenant_id"] for event in lifecycle} == {TENANT_ID}

    # Another tenant's auditor sees none of them.
    foreign = client.get(
        "/audit/events",
        params={"correlation_id": "corr-forecast-ack-exec"},
        headers=OTHER_TENANT_AUDIT_HEADERS,
    )
    assert foreign.status_code == 200, foreign.text
    assert foreign.json()["events"] == []


def test_forecast_job_fails_closed_with_named_422_when_policy_cannot_be_resolved() -> None:
    """When no governing policy is in force for the tenant, the forecast-jobs route fails closed with 422."""
    empty_policy_repo = InMemoryDecisionPolicyRepository([])
    app = create_app(forecastops_policy_repository=empty_policy_repo)
    client = TestClient(app)

    response = client.post(
        "/forecastops/forecast-jobs",
        json={
            "inputs": [
                {
                    "store_id": "store-001",
                    "observations": [
                        {
                            "business_date": "2026-06-25",
                            "actual_revenue": 50_000.0,
                            "site_score_baseline_p50": 100_000.0,
                            "source_snapshot_ids": ["pos-20260625"],
                        }
                    ],
                }
            ],
            "prediction_origin_time": PREDICTION_TIME.isoformat(),
        },
        headers={**FORECASTOPS_HEADERS, "x-correlation-id": "corr-fo-policy-missing"},
    )
    assert response.status_code == 422
    body = response.json()
    assert body["detail"]["code"] == "POLICY_RESOLUTION_ERROR"
    assert "refusing to decide" in body["detail"]["message"]


def test_forecast_job_fails_closed_with_named_422_when_policy_is_invalid() -> None:
    """When the policy configuration is malformed or invalid, the forecast-jobs route fails closed with 422."""
    from shared.governance import DecisionPolicy

    invalid_policy = DecisionPolicy(
        policy_version_id=f"four-light-policy-v1:{TENANT_ID}",
        policy_label="four-light-policy-v1",
        policy_id="four-light-policy",
        policy_version="1.0.0",
        policy_kind="forecast_alert",
        tenant_id=TENANT_ID,
        effective_from=datetime(1970, 1, 1, tzinfo=UTC),
        parameters={"thresholds": [{"level": "GREEN", "value": -0.35}]},
        declared_inputs=("sitescore_gap_ratio",),
    )
    invalid_policy_repo = InMemoryDecisionPolicyRepository([invalid_policy])
    app = create_app(forecastops_policy_repository=invalid_policy_repo)
    client = TestClient(app)

    response = client.post(
        "/forecastops/forecast-jobs",
        json={
            "inputs": [
                {
                    "store_id": "store-001",
                    "observations": [
                        {
                            "business_date": "2026-06-25",
                            "actual_revenue": 50_000.0,
                            "site_score_baseline_p50": 100_000.0,
                            "source_snapshot_ids": ["pos-20260625"],
                        }
                    ],
                }
            ],
            "prediction_origin_time": PREDICTION_TIME.isoformat(),
        },
        headers={**FORECASTOPS_HEADERS, "x-correlation-id": "corr-fo-policy-invalid"},
    )
    assert response.status_code == 422
    body = response.json()
    assert body["detail"]["code"] == "FORECAST_ALERT_POLICY_ERROR"
    assert "cannot define GREEN" in body["detail"]["message"]


# ---------------------------------------------------------------------------
# W28: Four operational dimensions (revenue, unit_cost, cs_topic, equipment_downtime)
# ---------------------------------------------------------------------------


def _eval_dimension_case(dimension: str, scenario: str):
    from datetime import timedelta

    from modules.forecastops.domain.forecasting import (
        CustomerServiceTopicEvent,
        EquipmentDowntimeEvent,
        UnitCostEvent,
        evaluate_cs_topic_events,
        evaluate_equipment_downtime_events,
        evaluate_unit_cost_events,
        forecast_stores,
    )

    policy_repo = _policy_repository()
    as_of = datetime(2026, 10, 15, 10, 0, tzinfo=UTC)
    store_id = f"store-w28-{dimension}-{scenario}"

    if dimension == "revenue":
        if scenario == "normal":
            obs = (
                StoreDayObservation(
                    store_id=store_id,
                    business_date=as_of.date(),
                    actual_revenue=100_000.0,
                    site_score_baseline_p50=100_000.0,
                    source_snapshot_ids=("sim-rev-normal",),
                ),
            )
        elif scenario == "abnormal":
            obs = (
                StoreDayObservation(
                    store_id=store_id,
                    business_date=as_of.date(),
                    actual_revenue=60_000.0,
                    site_score_baseline_p50=100_000.0,
                    source_snapshot_ids=("sim-rev-abnormal",),
                ),
            )
        elif scenario == "missing":
            obs = ()
        elif scenario == "zero_denominator":
            obs = (
                StoreDayObservation(
                    store_id=store_id,
                    business_date=as_of.date(),
                    actual_revenue=50_000.0,
                    site_score_baseline_p50=0.0,
                    source_snapshot_ids=("sim-rev-zero",),
                ),
            )
        elif scenario == "late":
            obs = (
                StoreDayObservation(
                    store_id=store_id,
                    business_date=as_of.date() - timedelta(days=5),
                    actual_revenue=50_000.0,
                    site_score_baseline_p50=100_000.0,
                    source_snapshot_ids=("sim-rev-late",),
                ),
            )
        elif scenario == "recovery":
            obs = (
                StoreDayObservation(
                    store_id=store_id,
                    business_date=as_of.date(),
                    actual_revenue=98_000.0,
                    site_score_baseline_p50=100_000.0,
                    source_snapshot_ids=("sim-rev-recovery",),
                ),
            )
        else:
            raise ValueError(scenario)
        outputs, alerts, handoffs = forecast_stores(
            [
                ForecastInput(
                    tenant_id=TENANT_ID,
                    store_id=store_id,
                    observations=obs,
                    prediction_origin_time=as_of,
                    target_metric="revenue",
                )
            ],
            scored_at=as_of,
            policy_repository=policy_repo,
        )
        return outputs[0], alerts[0], (handoffs[0] if handoffs else None)

    # A date-only daily bucket is evidence only once its business day has
    # ended, so the current-window cases use the last closed day.
    closed_day = as_of.date() - timedelta(days=1)

    if dimension == "unit_cost":
        events = {
            "normal": [
                UnitCostEvent("ev-uc-n1", TENANT_ID, store_id, closed_day, 1020.0, 100.0, 10.0, ("sim-uc-n1",))
            ],
            "abnormal": [
                UnitCostEvent("ev-uc-a1", TENANT_ID, store_id, closed_day, 1450.0, 100.0, 10.0, ("sim-uc-a1",))
            ],
            "missing": [],
            "zero_denominator": [
                UnitCostEvent("ev-uc-z1", TENANT_ID, store_id, closed_day, 500.0, 0.0, 10.0, ("sim-uc-z1",))
            ],
            "late": [
                UnitCostEvent("ev-uc-l1", TENANT_ID, store_id, as_of.date() - timedelta(days=4), 1450.0, 100.0, 10.0, ("sim-uc-l1",))
            ],
            "recovery": [
                UnitCostEvent("ev-uc-r1", TENANT_ID, store_id, closed_day, 1010.0, 100.0, 10.0, ("sim-uc-r1",))
            ],
        }[scenario]
        alert, handoff = evaluate_unit_cost_events(
            tenant_id=TENANT_ID, store_id=store_id, events=events, as_of=as_of, policy_repository=policy_repo
        )
        return None, alert, handoff

    if dimension == "cs_topic":
        events = {
            "normal": [
                CustomerServiceTopicEvent("ev-cs-n1", TENANT_ID, store_id, closed_day, "refund", 1, 100, ("sim-cs-n1",))
            ],
            "abnormal": [
                CustomerServiceTopicEvent("ev-cs-a1", TENANT_ID, store_id, closed_day, "machine_stuck", 12, 100, ("sim-cs-a1",))
            ],
            "missing": [],
            "zero_denominator": [
                CustomerServiceTopicEvent("ev-cs-z1", TENANT_ID, store_id, closed_day, "refund", 2, 0, ("sim-cs-z1",))
            ],
            "late": [
                CustomerServiceTopicEvent("ev-cs-l1", TENANT_ID, store_id, as_of.date() - timedelta(days=4), "machine_stuck", 15, 100, ("sim-cs-l1",))
            ],
            "recovery": [
                CustomerServiceTopicEvent("ev-cs-r1", TENANT_ID, store_id, closed_day, "refund", 1, 100, ("sim-cs-r1",))
            ],
        }[scenario]
        alert, handoff = evaluate_cs_topic_events(
            tenant_id=TENANT_ID, store_id=store_id, events=events, as_of=as_of, policy_repository=policy_repo
        )
        return None, alert, handoff

    if dimension == "equipment_downtime":
        events = {
            "normal": [
                EquipmentDowntimeEvent("ev-eq-n1", TENANT_ID, store_id, closed_day, "M-1", 10.0, 1000.0, fault_code=None, source_snapshot_ids=("sim-eq-n1",))
            ],
            "abnormal": [
                EquipmentDowntimeEvent("ev-eq-a1", TENANT_ID, store_id, closed_day, "M-1", 250.0, 1000.0, fault_code="E-502", source_snapshot_ids=("sim-eq-a1",))
            ],
            "missing": [],
            "zero_denominator": [
                EquipmentDowntimeEvent("ev-eq-z1", TENANT_ID, store_id, closed_day, "M-1", 30.0, 0.0, fault_code="E-502", source_snapshot_ids=("sim-eq-z1",))
            ],
            "late": [
                EquipmentDowntimeEvent("ev-eq-l1", TENANT_ID, store_id, as_of.date() - timedelta(days=3), "M-1", 250.0, 1000.0, fault_code="E-502", source_snapshot_ids=("sim-eq-l1",))
            ],
            "recovery": [
                EquipmentDowntimeEvent("ev-eq-r1", TENANT_ID, store_id, closed_day, "M-1", 5.0, 1000.0, fault_code=None, source_snapshot_ids=("sim-eq-r1",))
            ],
        }[scenario]
        alert, handoff = evaluate_equipment_downtime_events(
            tenant_id=TENANT_ID, store_id=store_id, events=events, as_of=as_of, policy_repository=policy_repo
        )
        return None, alert, handoff

    raise ValueError(dimension)


@pytest.mark.parametrize(
    "dimension,light,reason_code",
    [
        ("revenue", "demand", "sitescore_gap"),
        ("unit_cost", "margin", "unit_cost_deviation"),
        ("cs_topic", "staffing", "cs_topic_spike"),
        ("equipment_downtime", "operations", "equipment_downtime_excess"),
    ],
)
def test_four_operational_dimensions_cover_all_six_scenarios_independently(
    dimension: str, light: str, reason_code: str
) -> None:
    _o_n, normal, h_normal = _eval_dimension_case(dimension, "normal")
    assert normal.alert_level is AlertLevel.GREEN
    assert normal.alert_reason_code == "within_expected_band"
    assert normal.evidence_json["operational_dimension"] == dimension
    assert normal.evidence_json["light_dimension"] == light
    assert normal.evidence_json["observation_status"] == "observed"
    assert h_normal is None

    _o_a, abnormal, h_abnormal = _eval_dimension_case(dimension, "abnormal")
    assert abnormal.alert_level is AlertLevel.RED
    assert abnormal.alert_reason_code == reason_code
    assert abnormal.evidence_json["operational_dimension"] == dimension
    assert abnormal.evidence_json["light_dimension"] == light
    assert abnormal.evidence_json["metric_definition"]["unit"]
    assert abnormal.evidence_json["metric_definition"]["window"]
    assert abnormal.evidence_json["source_snapshot_ids"]
    assert h_abnormal is not None
    assert h_abnormal.alert_id == abnormal.alert_id
    if dimension != "revenue":
        assert abnormal.evidence_json["data_provenance"] == "SIMULATED"
        assert abnormal.evidence_json["model_trained"] is False
        assert abnormal.evidence_json["source_event_ids"]
        assert "91%" not in str(abnormal.evidence_json)

    _o_m, missing, h_missing = _eval_dimension_case(dimension, "missing")
    assert missing.alert_level is AlertLevel.UNKNOWN
    assert missing.alert_reason_code == "missing_data"
    assert missing.evidence_json["observation_status"] == "unknown"
    assert h_missing is None

    _o_z, zero_den, h_zero = _eval_dimension_case(dimension, "zero_denominator")
    assert zero_den.alert_level is AlertLevel.UNKNOWN
    assert zero_den.alert_reason_code == "zero_denominator"
    assert zero_den.evidence_json["observation_status"] == "unknown"
    assert h_zero is None

    _o_l, late, h_late = _eval_dimension_case(dimension, "late")
    assert late.alert_level is AlertLevel.ORANGE
    assert late.alert_reason_code == "data_quality_stale"
    assert late.evidence_json["data_quality_guard"]["violated"] is True
    assert late.evidence_json["threshold_alert_level"] == "red"
    assert h_late is not None

    _o_r, recovery, h_recovery = _eval_dimension_case(dimension, "recovery")
    assert recovery.alert_level is AlertLevel.GREEN
    assert recovery.alert_reason_code == "within_expected_band"
    assert h_recovery is None


def test_dimension_event_producers_reject_cross_tenant_and_cross_store_events() -> None:
    from modules.forecastops.domain.forecasting import (
        CustomerServiceTopicEvent,
        EquipmentDowntimeEvent,
        UnitCostEvent,
        evaluate_cs_topic_events,
        evaluate_equipment_downtime_events,
        evaluate_unit_cost_events,
    )

    policy_repo = _policy_repository()
    as_of = datetime(2026, 10, 15, tzinfo=UTC)

    with pytest.raises(ForecastOpsError, match="tenant"):
        evaluate_unit_cost_events(
            tenant_id=TENANT_ID,
            store_id="store-1",
            events=[UnitCostEvent("e1", "other-tenant", "store-1", as_of.date(), 100.0, 10.0, 10.0, ("sim-e1",))],
            as_of=as_of,
            policy_repository=policy_repo,
        )
    with pytest.raises(ForecastOpsError, match="store"):
        evaluate_cs_topic_events(
            tenant_id=TENANT_ID,
            store_id="store-1",
            events=[CustomerServiceTopicEvent("e2", TENANT_ID, "other-store", as_of.date(), "refund", 1, 10, ("sim-e2",))],
            as_of=as_of,
            policy_repository=policy_repo,
        )
    with pytest.raises(ForecastOpsError, match="store"):
        evaluate_equipment_downtime_events(
            tenant_id=TENANT_ID,
            store_id="store-1",
            events=[EquipmentDowntimeEvent("e3", TENANT_ID, "other-store", as_of.date(), "M-1", 10.0, 100.0, source_snapshot_ids=("sim-e3",))],
            as_of=as_of,
            policy_repository=policy_repo,
        )


def test_equipment_downtime_staleness_override_matches_between_event_and_policy_paths() -> None:
    from datetime import timedelta

    from modules.forecastops.domain.forecasting import (
        TURNING_POINT_NOT_APPLICABLE,
        EquipmentDowntimeEvent,
        ForecastBand,
        ForecastOutput,
        ForecastOutputBinding,
        build_turning_point_outputs,
        evaluate_equipment_downtime_events,
        evaluate_forecast_alert_policy,
    )

    policy_repo = _policy_repository()
    policy = default_forecast_alert_policy(TENANT_ID)
    as_of = datetime(2026, 10, 15, 10, 0, tzinfo=UTC)
    two_days_old = as_of.date() - timedelta(days=2)

    event_alert, _handoff = evaluate_equipment_downtime_events(
        tenant_id=TENANT_ID,
        store_id="store-eq-stale-2d",
        events=[
            EquipmentDowntimeEvent(
                "ev-eq-2d", TENANT_ID, "store-eq-stale-2d", two_days_old,
                "M-1", 250.0, 1000.0, fault_code="E-502", source_snapshot_ids=("sim-eq-2d",),
            )
        ],
        as_of=as_of,
        policy_repository=policy_repo,
    )
    band = ForecastBand(p10=0.25, p50=0.25, p90=0.25)
    turning_index, turning_probability = build_turning_point_outputs(
        ForecastOutputBinding.for_output(
            forecast_output_id="out-eq-2d",
            prediction_run_id="run-eq-2d",
            target_metric="equipment_downtime",
            horizon_days=28,
            engine_name="baseline",
            model_name="trailing_average",
            model_version="operational-event-producer-equipment_downtime-v1",
            feature_version="v1",
            model_metadata={},
            source_snapshot_ids=(),
            prediction_origin_time=as_of,
        ),
        index_unobserved_reason=TURNING_POINT_NOT_APPLICABLE,
        calibrated_unobserved_reason=TURNING_POINT_NOT_APPLICABLE,
    )
    direct_output = ForecastOutput(
        forecast_output_id="out-eq-2d",
        tenant_id=TENANT_ID,
        store_id="store-eq-stale-2d",
        prediction_run_id="run-eq-2d",
        horizon_days=28,
        target_metric="equipment_downtime",
        p10=0.25, p50=0.25, p90=0.25,
        w4=band, w8=band, w12=band, w24=band,
        trajectory_class="plateau",
        turning_point_index=turning_index,
        turning_point_calibrated_probability=turning_probability,
        sitescore_gap_ratio=0.25,
        actual_revenue=250.0,
        sitescore_baseline_p50=1000.0,
        model_version="operational-event-producer-equipment_downtime-v1",
        feature_version="v1",
        policy_version=policy.policy_label,
        prediction_origin_time=as_of,
        scored_at=as_of,
        data_staleness_days=2,
        observation_count=1,
        metric_numerator=250.0,
        metric_denominator=1000.0,
        metric_value=0.25,
    )
    direct_eval = evaluate_forecast_alert_policy(policy, direct_output)
    assert event_alert.alert_level is AlertLevel.ORANGE
    assert event_alert.alert_reason_code == "data_quality_stale"
    assert event_alert.evidence_json["data_quality_guard"] == {
        "max_staleness_days": 1,
        "staleness_days": 2,
        "violated": True,
        "on_violation": "SUPPRESS_HIGH_CONFIDENCE",
    }
    assert direct_eval.alert_level is event_alert.alert_level
    assert direct_eval.alert_reason_code == event_alert.alert_reason_code
    assert direct_eval.quality_guard == event_alert.evidence_json["data_quality_guard"]


def test_same_batch_four_dimensions_persist_isolated_predictions_in_durable_repo(tmp_path) -> None:
    from datetime import timedelta

    from modules.forecastops.domain.forecasting import (
        CustomerServiceTopicEvent,
        EquipmentDowntimeEvent,
        UnitCostEvent,
    )
    from shared.infrastructure.persistence.document_store import SqliteDocumentStore
    from shared.infrastructure.persistence.engine import SqliteEngine
    from shared.infrastructure.persistence.repositories import DurableForecastOpsRepository

    engine = SqliteEngine(tmp_path / "four-dim-durable.sqlite")
    try:
        repo = DurableForecastOpsRepository(SqliteDocumentStore(engine))
        service = ForecastOpsService(
            repository=repo,
            runtime_mode="local",
            policy_repository=_policy_repository(),
        )
        as_of = datetime(2026, 10, 15, 0, 0, tzinfo=UTC)
        store_id = "store-4d-durable"
        run_id = "run-4d-durable"
        result = service.forecast(
            [
                ForecastInput(
                    tenant_id=TENANT_ID,
                    store_id=store_id,
                    target_metric="revenue",
                    prediction_origin_time=as_of,
                    observations=(
                        StoreDayObservation(
                            store_id=store_id,
                            business_date=(as_of - timedelta(days=1)).date(),
                            actual_revenue=60_000.0,
                            site_score_baseline_p50=100_000.0,
                            source_snapshot_ids=("sim-rev",),
                        ),
                    ),
                ),
                ForecastInput(
                    tenant_id=TENANT_ID,
                    store_id=store_id,
                    target_metric="unit_cost",
                    prediction_origin_time=as_of,
                    operational_events=(
                        UnitCostEvent("uc-d1", TENANT_ID, store_id, (as_of - timedelta(days=1)).date(), 1500.0, 100.0, 10.0, ("sim-uc",)),
                    ),
                ),
                ForecastInput(
                    tenant_id=TENANT_ID,
                    store_id=store_id,
                    target_metric="cs_topic",
                    prediction_origin_time=as_of,
                    operational_events=(
                        CustomerServiceTopicEvent("cs-d1", TENANT_ID, store_id, (as_of - timedelta(days=1)).date(), "refund", 25, 100, ("sim-cs",)),
                    ),
                ),
                ForecastInput(
                    tenant_id=TENANT_ID,
                    store_id=store_id,
                    target_metric="equipment_downtime",
                    prediction_origin_time=as_of,
                    operational_events=(
                        EquipmentDowntimeEvent("eq-d1", TENANT_ID, store_id, (as_of - timedelta(days=1)).date(), "M-1", 250.0, 1000.0, source_snapshot_ids=("sim-eq",)),
                    ),
                ),
            ],
            prediction_origin_time=as_of,
            prediction_run_id=run_id,
            scored_at=as_of,
        )
        assert len(result.forecasts) == 4
        preds = repo.get_predictions(TENANT_ID, run_id)
        assert len(preds) == 4
        assert {(p.target_name, p.unit) for p in preds} == {
            ("revenue", "TWD"),
            ("unit_cost", "TWD/unit"),
            ("cs_topic", "ratio"),
            ("equipment_downtime", "ratio"),
        }
    finally:
        engine.close()


def test_worker_handle_forecast_rejects_cross_tenant_and_cross_store_operational_events() -> None:
    from types import SimpleNamespace

    from apps.worker.oday_worker.handlers import handle_forecast
    from shared.jobs.queue import JobRecord

    repo = InMemoryForecastOpsRepository()
    persistence = SimpleNamespace(
        forecastops_repository=repo,
        forecastops_policy_repository=_policy_repository(),
    )
    with pytest.raises(ForecastOpsError, match="tenant"):
        handle_forecast(
            JobRecord(
                job_id="bad-tenant-ev",
                job_type="forecast",
                payload={
                    "store_id": "store-1",
                    "tenant_id": TENANT_ID,
                    "unit_cost_events": [
                        {
                            "event_id": "e-bad-tenant",
                            "tenant_id": "other-tenant",
                            "store_id": "store-1",
                            "business_date": "2026-10-14",
                            "total_cost": 100.0,
                            "service_units": 10.0,
                            "baseline_unit_cost": 8.0,
                        }
                    ],
                },
                correlation_id="corr-bad-tenant",
                created_at=datetime(2026, 10, 15, tzinfo=UTC),
            ),
            persistence,
        )
    with pytest.raises(ForecastOpsError, match="store"):
        handle_forecast(
            JobRecord(
                job_id="bad-store-ev",
                job_type="forecast",
                payload={
                    "store_id": "store-1",
                    "tenant_id": TENANT_ID,
                    "operational_events": {
                        "cs_topic": [
                            {
                                "event_id": "e-bad-store",
                                "tenant_id": TENANT_ID,
                                "store_id": "other-store",
                                "business_date": "2026-10-14",
                                "topic": "refund",
                                "topic_case_count": 5,
                                "total_service_orders": 100,
                            }
                        ]
                    },
                },
                correlation_id="corr-bad-store",
                created_at=datetime(2026, 10, 15, tzinfo=UTC),
            ),
            persistence,
        )


@pytest.mark.parametrize(
    "dimension,denominator",
    [
        ("unit_cost", "service_units"),
        ("cs_topic", "total_service_orders"),
        ("equipment_downtime", "scheduled_minutes"),
    ],
)
@pytest.mark.parametrize("missing_kind", ["absent", "null"])
def test_missing_event_denominator_is_unknown_without_aborting_other_dimensions(
    dimension, denominator, missing_kind,
) -> None:
    from types import SimpleNamespace

    from apps.worker.oday_worker.handlers import handle_forecast
    from modules.forecastops.domain.forecasting import coerce_operational_events
    from modules.opsboard.application.store_ops_materializer import project_store_ops_state
    from shared.domain import Store
    from shared.jobs.queue import JobRecord

    repo = InMemoryForecastOpsRepository()
    origin = datetime(2026, 10, 15, tzinfo=UTC)
    store = "store-denominator"
    events = {
        "unit_cost": {"total_cost": 1500, "service_units": 100, "baseline_unit_cost": 10},
        "cs_topic": {"topic": "refund", "topic_case_count": 25, "total_service_orders": 100},
        "equipment_downtime": {"machine_id": "M1", "downtime_minutes": 250, "scheduled_minutes": 1000},
    }
    for key, event in events.items():
        event.update(
            event_id=f"event-{key}", business_date="2026-10-14", data_quality_score=1.0,
            source_snapshot_ids=[f"sim-{key}"],
        )
    if missing_kind == "absent":
        del events[dimension][denominator]
    else:
        events[dimension][denominator] = None
    # A partial denominator must not be summed as if the window were complete.
    complete_event = {
        **events[dimension], "event_id": "complete-event", denominator: 100,
    }
    batch = {key: [value] for key, value in events.items()}
    batch[dimension].append(complete_event)
    ForecastOpsService(repository=repo, policy_repository=_policy_repository()).ingest_timeseries(
        [{"store_id": store, "business_date": "2026-10-14", "actual_revenue": 50,
          "site_score_baseline_p50": 100}],
        tenant_id=TENANT_ID,
    )
    handle_forecast(
        JobRecord(
            job_id=f"missing-{dimension}-{missing_kind}", job_type="forecast",
            payload={"store_id": store, "tenant_id": TENANT_ID,
                     "prediction_origin_time": origin.isoformat(), "operational_events": batch},
            correlation_id="corr-missing-denominator", created_at=origin,
        ),
        SimpleNamespace(forecastops_repository=repo, forecastops_policy_repository=_policy_repository()),
    )
    alerts = {alert.evidence_json["target_metric"]: alert for alert in repo.list_alerts(TENANT_ID)}
    assert len(alerts) == 4
    missing = alerts[dimension]
    assert missing.alert_level is AlertLevel.UNKNOWN
    assert missing.alert_reason_code == "missing_denominator"
    assert missing.evidence_json["observation_status"] == "unknown"
    assert missing.evidence_json["denominator"] is None
    assert set(missing.evidence_json["source_event_ids"]) == {f"event-{dimension}", "complete-event"}
    assert all(alert.alert_level is AlertLevel.RED for key, alert in alerts.items() if key != dimension)
    assert {handoff.alert_id for handoff in repo.list_handoffs(TENANT_ID)} == {
        alert.alert_id for key, alert in alerts.items() if key != dimension
    }
    state = project_store_ops_state(
        stores=[Store(store_id=store, tenant_id=TENANT_ID, brand_id="brand", store_name="Test", store_status="open")],
        alerts_by_store={store: list(alerts.values())},
        existing_state=None,
    )
    assert {issue["sourceRef"]["id"] for issue in state["issues"]} == {
        alert.alert_id for key, alert in alerts.items() if key != dimension
    }
    # Serialization preserves an unknown denominator, never turns it into zero.
    event = coerce_operational_events(dimension, batch[dimension], default_tenant_id=TENANT_ID, default_store_id=store)[0]
    restored = coerce_operational_events(dimension, [event.to_dict()], default_tenant_id=TENANT_ID, default_store_id=store)[0]
    assert getattr(restored, denominator) is None


def _operational_input_events() -> dict[str, dict]:
    """One SIMULATED, same-store source record per non-revenue dimension."""
    return {
        dimension: {
            "event_id": f"source-{dimension}",
            "business_date": "2026-06-26",
            "source_snapshot_ids": [f"simulated-{dimension}"],
            "data_quality_score": 1.0,
            **values,
        }
        for dimension, values in {
            "unit_cost": {"total_cost": 1500, "service_units": 100, "baseline_unit_cost": 10},
            "cs_topic": {"topic": "refund", "topic_case_count": 25, "total_service_orders": 100},
            "equipment_downtime": {"machine_id": "M1", "downtime_minutes": 250, "scheduled_minutes": 1000},
        }.items()
    }


@pytest.mark.parametrize("dimension", ["unit_cost", "cs_topic", "equipment_downtime"])
@pytest.mark.parametrize("source_key", ["observations", "series"])
@pytest.mark.parametrize("include_events", [False, True])
def test_non_revenue_input_rejects_revenue_history_before_any_batch_write(
    dimension, source_key, include_events, monkeypatch,
) -> None:
    from unittest.mock import Mock

    repo = InMemoryForecastOpsRepository()
    writes = Mock(side_effect=AssertionError("invalid batch reached persistence"))
    for name in (
        "save_forecast", "save_prediction_run", "save_canonical_forecast",
        "save_prediction", "save_alert", "save_handoff",
    ):
        monkeypatch.setattr(repo, name, writes)
    invalid = {
        "tenant_id": TENANT_ID, "store_id": "store-001", "target_metric": dimension,
        "prediction_origin_time": PREDICTION_TIME,
        source_key: [_observation(26, 25, 100).to_dict()],
    }
    if include_events:
        invalid["operational_events"] = [_operational_input_events()[dimension]]
    # A valid first item must not be partially saved when the second item has
    # revenue/SiteScore evidence masquerading as an operational dimension.
    with pytest.raises(ForecastOpsError, match="revenue/SiteScore observations"):
        run_forecastops_batch_forecast(
            inputs=[
                ForecastInput(
                    tenant_id=TENANT_ID, store_id="store-001",
                    observations=(_observation(26, 50, 100),),
                    prediction_origin_time=PREDICTION_TIME,
                ),
                invalid,
            ],
            job_id="invalid-source-batch", repository=repo,
            policy_repository=_policy_repository(), runtime_mode="local",
        )
    writes.assert_not_called()
    assert repo.history(TENANT_ID, "store-001") == []
    assert repo.list_alerts(TENANT_ID) == []
    assert repo.list_handoffs(TENANT_ID) == []
    assert repo.get_prediction_run(TENANT_ID, "pred-run-forecast-invalid-source-batch") is None
    assert repo.get_predictions(TENANT_ID, "pred-run-forecast-invalid-source-batch") == []


@pytest.mark.parametrize("dimension", ["unit_cost", "cs_topic", "equipment_downtime"])
def test_typed_non_revenue_input_rejects_revenue_history_at_construction(dimension) -> None:
    # Typed worker/service inputs must enforce the same rule as mappings,
    # before approved revenue feedback could remove their observations.
    with pytest.raises(ForecastOpsError, match="revenue/SiteScore observations"):
        ForecastInput(
            tenant_id=TENANT_ID, store_id="store-001", target_metric=dimension,
            observations=(_observation(26, 25, 100),),
        )


@pytest.mark.parametrize("dimension", ["unit_cost", "cs_topic", "equipment_downtime"])
def test_revenue_input_rejects_operational_event_sources(dimension) -> None:
    from modules.forecastops.domain.forecasting import coerce_operational_events

    event = _operational_input_events()[dimension]
    for key in ("operational_events", f"{dimension}_events"):
        with pytest.raises(ForecastOpsError, match="not supported|cannot be used"):
            ForecastInput.from_mapping(
                {"tenant_id": TENANT_ID, "store_id": "store-001", key: [event]}
            )
    typed_events = coerce_operational_events(
        dimension, [event], default_tenant_id=TENANT_ID, default_store_id="store-001",
    )
    with pytest.raises(ForecastOpsError, match="revenue inputs cannot contain operational events"):
        ForecastInput(tenant_id=TENANT_ID, store_id="store-001", operational_events=typed_events)


@pytest.mark.parametrize("dimension", ["unit_cost", "cs_topic", "equipment_downtime"])
def test_operational_input_rejects_wrong_dimension_and_ambiguous_event_fields(dimension) -> None:
    events = _operational_input_events()
    base = {"tenant_id": TENANT_ID, "store_id": "store-001", "target_metric": dimension}
    for other_dimension, event in events.items():
        if other_dimension == dimension:
            continue
        with pytest.raises(ForecastOpsError, match="cannot be used"):
            ForecastInput.from_mapping({**base, f"{other_dimension}_events": [event]})
        with pytest.raises(ForecastOpsError, match="invalid event fields"):
            ForecastInput.from_mapping({**base, "operational_events": [event]})
    with pytest.raises(ForecastOpsError, match="not both"):
        ForecastInput.from_mapping(
            {**base, "operational_events": [], f"{dimension}_events": [events[dimension]]}
        )


def test_forecastops_api_accepts_same_dimension_events_and_preserves_missing_data() -> None:
    client = TestClient(_app(), headers=FORECASTOPS_HEADERS)
    events = _operational_input_events()
    inputs = [
        {"store_id": "store-sources", "target_metric": "revenue",
         "observations": [{"business_date": "2026-06-26", "actual_revenue": 50,
                           "site_score_baseline_p50": 100}]},
        *[
            {"store_id": "store-sources", "target_metric": dimension,
             f"{dimension}_events": [event]}
            for dimension, event in events.items()
        ],
        {"store_id": "store-missing", "target_metric": "cs_topic", "operational_events": []},
    ]
    response = client.post(
        "/forecastops/forecast-jobs",
        json={"inputs": inputs, "prediction_origin_time": PREDICTION_TIME.isoformat()},
    )
    assert response.status_code == 202, response.text
    body = response.json()
    assert len(body["forecasts"]) == len(body["alerts"]) == 5
    observed = [alert for alert in body["alerts"] if alert["store_id"] == "store-sources"]
    assert {alert["evidence_json"]["target_metric"] for alert in observed} == {"revenue", *events}
    assert all(alert["alert_level"] == "red" for alert in observed)
    for alert in observed:
        evidence = alert["evidence_json"]
        dimension = evidence["target_metric"]
        if dimension != "revenue":
            assert evidence["source_event_ids"] == [f"source-{dimension}"]
            assert evidence["source_snapshot_ids"] == [f"simulated-{dimension}"]
            assert evidence["model_trained"] is False
    missing = next(alert for alert in body["alerts"] if alert["store_id"] == "store-missing")
    assert missing["alert_level"] == "unknown"
    assert missing["alert_reason_code"] == "missing_data"
    assert missing["evidence_json"]["source_event_ids"] == []
    assert all(handoff["store_id"] != "store-missing" for handoff in body["handoffs"])
    predictions = client.get(f"/forecastops/prediction-runs/{body['forecasts'][0]['prediction_run_id']}")
    assert predictions.status_code == 200
    assert len(predictions.json()["predictions"]) == 5



# ---------------------------------------------------------------------------
# W28 round-2 minimal repros: policy coverage, real 24h window, observed values
# ---------------------------------------------------------------------------


def _policy_without_dimension(dimension: str):
    """A governed policy that simply lacks one dimension's thresholds."""
    from dataclasses import replace as dataclass_replace

    base = default_forecast_alert_policy(TENANT_ID)
    parameters = dict(base.parameters)
    parameters["operational_dimensions"] = {
        key: value
        for key, value in dict(base.parameters["operational_dimensions"]).items()
        if key != dimension
    }
    return dataclass_replace(base, parameters=parameters)


def test_policy_missing_cost_thresholds_rejects_whole_batch_before_scoring_or_writes(monkeypatch) -> None:
    """Repro 1: a policy without unit_cost thresholds is refused up front.

    The uncovered dimension is not the first input, so a mid-batch failure
    would already have scored revenue and cs_topic. The service must refuse
    before scoring, with nothing persisted and no threshold defaulted.
    """
    from unittest.mock import Mock

    import modules.forecastops.application.forecasting as service_module
    from modules.forecastops.domain.forecasting import ForecastAlertPolicyError

    repo = InMemoryForecastOpsRepository()
    writes = Mock(side_effect=AssertionError("uncovered batch reached persistence"))
    for name in (
        "save_forecast", "save_prediction_run", "save_canonical_forecast",
        "save_prediction", "save_alert", "save_handoff",
    ):
        monkeypatch.setattr(repo, name, writes)
    scoring = Mock(side_effect=AssertionError("uncovered batch reached scoring"))
    monkeypatch.setattr(service_module, "forecast_stores", scoring)
    events = _operational_input_events()
    service = ForecastOpsService(
        repository=repo,
        runtime_mode="local",
        policy_repository=InMemoryDecisionPolicyRepository([_policy_without_dimension("unit_cost")]),
    )
    with pytest.raises(ForecastAlertPolicyError, match="missing operational dimension 'unit_cost'"):
        service.forecast(
            [
                ForecastInput(
                    tenant_id=TENANT_ID, store_id="store-001",
                    observations=(_observation(26, 50, 100),),
                    prediction_origin_time=PREDICTION_TIME,
                ),
                {"tenant_id": TENANT_ID, "store_id": "store-001", "target_metric": "cs_topic",
                 "prediction_origin_time": PREDICTION_TIME, "cs_topic_events": [events["cs_topic"]]},
                {"tenant_id": TENANT_ID, "store_id": "store-001", "target_metric": "unit_cost",
                 "prediction_origin_time": PREDICTION_TIME, "unit_cost_events": [events["unit_cost"]]},
            ],
            scored_at=PREDICTION_TIME,
        )
    scoring.assert_not_called()
    writes.assert_not_called()
    assert repo.history(TENANT_ID, "store-001") == []
    assert repo.list_alerts(TENANT_ID) == []
    assert repo.list_handoffs(TENANT_ID) == []


def test_policy_missing_cost_thresholds_returns_422_and_writes_nothing_over_http() -> None:
    policy_repo = InMemoryDecisionPolicyRepository([_policy_without_dimension("unit_cost")])
    client = TestClient(create_app(forecastops_policy_repository=policy_repo), headers=FORECASTOPS_HEADERS)
    events = _operational_input_events()
    inputs = [
        {"store_id": "store-cost-gap", "target_metric": "revenue",
         "observations": [{"business_date": "2026-06-26", "actual_revenue": 50,
                           "site_score_baseline_p50": 100}]},
        {"store_id": "store-cost-gap", "target_metric": "equipment_downtime",
         "equipment_downtime_events": [events["equipment_downtime"]]},
        {"store_id": "store-cost-gap", "target_metric": "unit_cost",
         "unit_cost_events": [events["unit_cost"]]},
    ]
    response = client.post(
        "/forecastops/forecast-jobs",
        json={"inputs": inputs, "prediction_origin_time": PREDICTION_TIME.isoformat()},
    )
    assert response.status_code == 422, response.text
    detail = response.json()["detail"]
    assert detail["code"] == "FORECAST_ALERT_POLICY_ERROR"
    assert "unit_cost" in detail["message"]
    assert client.get("/forecastops/forecasts").json()["count"] == 0
    assert client.get("/forecastops/alerts").json()["count"] == 0

    # The same policy still serves the dimensions it does cover.
    covered = client.post(
        "/forecastops/forecast-jobs",
        json={"inputs": inputs[:2], "prediction_origin_time": PREDICTION_TIME.isoformat()},
    )
    assert covered.status_code == 202, covered.text
    assert {
        alert["evidence_json"]["target_metric"] for alert in covered.json()["alerts"]
    } == {"revenue", "equipment_downtime"}


def test_rolling_24h_downtime_uses_real_window_bounds_across_midnight() -> None:
    """Repro 2: the 24h window spans two business days, not the latest one.

    M-1 is down 06:00-08:00 on 10-14 and 03:00-05:00 on 10-15 (120 min each),
    both machine-days schedule 1,000 minutes. The window ends at the last
    outage end (10-15 05:00) and starts 24h earlier, so it holds both outages
    and 19h + 5h of the two schedules. Taking only the latest business day
    would report 120 / 1,000 = 12% (ORANGE) instead of 240 / 1,000 = 24%.
    """
    from modules.forecastops.domain.forecasting import (
        EquipmentDowntimeEvent,
        evaluate_equipment_downtime_events,
    )

    store_id = "store-eq-24h"
    as_of = datetime(2026, 10, 15, 6, 0, tzinfo=UTC)
    events = [
        EquipmentDowntimeEvent(
            "eq-d1", TENANT_ID, store_id, date(2026, 10, 14), "M-1", 120.0, 1000.0,
            started_at=datetime(2026, 10, 14, 6, 0, tzinfo=UTC),
            ended_at=datetime(2026, 10, 14, 8, 0, tzinfo=UTC),
            source_snapshot_ids=("sim-eq-d1",),
        ),
        EquipmentDowntimeEvent(
            "eq-d2", TENANT_ID, store_id, date(2026, 10, 15), "M-1", 120.0, 1000.0,
            started_at=datetime(2026, 10, 15, 3, 0, tzinfo=UTC),
            ended_at=datetime(2026, 10, 15, 5, 0, tzinfo=UTC),
            source_snapshot_ids=("sim-eq-d2",),
        ),
        # Outside the window: ended before 10-14 05:00.
        EquipmentDowntimeEvent(
            "eq-old", TENANT_ID, store_id, date(2026, 10, 14), "M-1", 60.0, 1000.0,
            started_at=datetime(2026, 10, 14, 1, 0, tzinfo=UTC),
            ended_at=datetime(2026, 10, 14, 2, 0, tzinfo=UTC),
            source_snapshot_ids=("sim-eq-old",),
        ),
    ]
    alert, handoff = evaluate_equipment_downtime_events(
        tenant_id=TENANT_ID, store_id=store_id, events=events, as_of=as_of,
        policy_repository=_policy_repository(),
    )
    evidence = alert.evidence_json
    assert evidence["window"] == "rolling_24h"
    assert evidence["window_start"] == "2026-10-14T05:00:00+00:00"
    assert evidence["window_end"] == "2026-10-15T05:00:00+00:00"
    assert evidence["source_event_ids"] == ["eq-d1", "eq-d2"]
    assert evidence["numerator"] == 240.0
    assert evidence["denominator"] == 1000.0
    assert evidence["metric_value"] == 0.24
    assert evidence["value_kind"] == "observed_window"
    assert alert.alert_level is AlertLevel.RED
    assert handoff is not None

    # An outage crossing midnight is attributed by its overlap with the window.
    straddle = [
        EquipmentDowntimeEvent(
            "eq-x", TENANT_ID, store_id, date(2026, 10, 14), "M-1", 120.0, 1000.0,
            started_at=datetime(2026, 10, 14, 23, 0, tzinfo=UTC),
            ended_at=datetime(2026, 10, 15, 1, 0, tzinfo=UTC),
            source_snapshot_ids=("sim-eq-x",),
        ),
    ]
    crossing, _ = evaluate_equipment_downtime_events(
        tenant_id=TENANT_ID, store_id=store_id, events=straddle, as_of=as_of,
        policy_repository=_policy_repository(),
    )
    assert crossing.evidence_json["window_start"] == "2026-10-14T01:00:00+00:00"
    assert crossing.evidence_json["window_end"] == "2026-10-15T01:00:00+00:00"
    assert crossing.evidence_json["numerator"] == 120.0
    # 10-14 machine-day overlaps the window for 23h of its 24h schedule.
    assert crossing.evidence_json["denominator"] == round(1000.0 * 23 / 24, 2)


@pytest.mark.parametrize(
    "fields,match",
    [
        ({"started_at": datetime(2026, 10, 14, 6, 0, tzinfo=UTC)}, "both started_at and ended_at"),
        (
            {"started_at": datetime(2026, 10, 14, 8, 0, tzinfo=UTC),
             "ended_at": datetime(2026, 10, 14, 6, 0, tzinfo=UTC)},
            "ends before it starts",
        ),
        (
            {"started_at": datetime(2026, 10, 14, 6, 0, tzinfo=UTC),
             "ended_at": datetime(2026, 10, 14, 7, 0, tzinfo=UTC)},
            "exceeds its started_at/ended_at span",
        ),
    ],
)
def test_downtime_event_bounds_are_validated_at_construction(fields, match) -> None:
    from modules.forecastops.domain.forecasting import EquipmentDowntimeEvent

    with pytest.raises(ForecastOpsError, match=match):
        EquipmentDowntimeEvent(
            "eq-bad", TENANT_ID, "store-1", date(2026, 10, 14), "M-1", 120.0, 1000.0,
            source_snapshot_ids=("sim-eq-bad",), **fields,
        )


# ---------------------------------------------------------------------------
# W28 round-3 minimal repros: event time bound, per-dimension currency,
# observed-window read semantics and required event source snapshots
# ---------------------------------------------------------------------------

ROUND3_AS_OF = datetime(2026, 10, 15, 6, 0, tzinfo=UTC)


def _round3_downtime(event_id: str, day: int, start_hour: int, end_hour: int, minutes: float):
    from modules.forecastops.domain.forecasting import EquipmentDowntimeEvent

    return EquipmentDowntimeEvent(
        event_id, TENANT_ID, "store-r3", date(2026, 10, day), "M-1", minutes, 1000.0,
        started_at=datetime(2026, 10, day, start_hour, 0, tzinfo=UTC),
        ended_at=datetime(2026, 10, day, end_hour, 0, tzinfo=UTC),
        fault_code="E-502", source_snapshot_ids=(f"sim-{event_id}",),
    )


def test_same_day_future_outage_is_not_evidence_at_an_earlier_evaluation() -> None:
    from modules.forecastops.domain.forecasting import evaluate_equipment_downtime_events

    future = _round3_downtime("eq-future", 15, 20, 22, 120.0)
    alone, handoff = evaluate_equipment_downtime_events(
        tenant_id=TENANT_ID, store_id="store-r3", events=[future], as_of=ROUND3_AS_OF,
        policy_repository=_policy_repository(),
    )
    # 10/15 06:00Z cannot know the 20:00-22:00Z outage: no orange, no handoff.
    assert alone.alert_level is AlertLevel.UNKNOWN
    assert alone.alert_reason_code == "missing_data"
    assert alone.evidence_json["source_event_ids"] == []
    assert handoff is None

    past = _round3_downtime("eq-past", 14, 20, 22, 30.0)
    mixed, _ = evaluate_equipment_downtime_events(
        tenant_id=TENANT_ID, store_id="store-r3", events=[past, future], as_of=ROUND3_AS_OF,
        policy_repository=_policy_repository(),
    )
    assert mixed.evidence_json["source_event_ids"] == ["eq-past"]
    assert mixed.evidence_json["numerator"] == 30.0
    assert mixed.evidence_json["window_end"] == "2026-10-14T22:00:00+00:00"
    assert mixed.evidence_json["window_start"] == "2026-10-13T22:00:00+00:00"
    assert mixed.alert_level is not AlertLevel.ORANGE


@pytest.mark.parametrize("dimension", ["unit_cost", "cs_topic"])
def test_date_only_daily_bucket_never_moves_the_window_past_the_evaluation(dimension) -> None:
    from modules.forecastops.domain.forecasting import (
        CustomerServiceTopicEvent,
        UnitCostEvent,
        evaluate_cs_topic_events,
        evaluate_unit_cost_events,
    )

    def bucket(event_id: str, day: int):
        if dimension == "unit_cost":
            return UnitCostEvent(event_id, TENANT_ID, "store-r3", date(2026, 10, day), 1500.0, 100.0, 10.0,
                                 (f"sim-{event_id}",))
        return CustomerServiceTopicEvent(event_id, TENANT_ID, "store-r3", date(2026, 10, day), "refund", 25, 100,
                                         (f"sim-{event_id}",))

    evaluate = evaluate_unit_cost_events if dimension == "unit_cost" else evaluate_cs_topic_events
    # The 10/15 bucket is still open at 06:00Z: it is not yet evidence.
    open_day, _ = evaluate(tenant_id=TENANT_ID, store_id="store-r3", events=[bucket("open", 15)],
                           as_of=ROUND3_AS_OF, policy_repository=_policy_repository())
    assert open_day.alert_level is AlertLevel.UNKNOWN
    assert open_day.evidence_json["source_event_ids"] == []
    closed, _ = evaluate(tenant_id=TENANT_ID, store_id="store-r3",
                         events=[bucket("closed", 14), bucket("open", 15)],
                         as_of=ROUND3_AS_OF, policy_repository=_policy_repository())
    assert closed.evidence_json["source_event_ids"] == ["closed"]
    # The closed 10/14 bucket ends at 10/15 00:00Z, never on the next day.
    assert closed.evidence_json["window_end"] == "2026-10-15T00:00:00+00:00"
    assert closed.evidence_json["staleness_days"] == 1


def _round3_service():
    repo = InMemoryForecastOpsRepository()
    return repo, ForecastOpsService(repository=repo, policy_repository=_policy_repository())


def _round3_inputs(store_id: str, origin: datetime, downtime_events: list[dict]) -> list[dict]:
    return [
        {"tenant_id": TENANT_ID, "store_id": store_id, "target_metric": "revenue",
         "prediction_origin_time": origin.isoformat(),
         "observations": [{"business_date": "2026-10-13", "actual_revenue": 60_000,
                           "site_score_baseline_p50": 100_000, "source_snapshot_ids": ["pos-1013"]}]},
        {"tenant_id": TENANT_ID, "store_id": store_id, "target_metric": "equipment_downtime",
         "prediction_origin_time": origin.isoformat(), "operational_events": downtime_events},
    ]


def _downtime_mapping(event_id: str, start: str, end: str, minutes: float) -> dict:
    return {"event_id": event_id, "business_date": start[:10], "machine_id": "M-1",
            "downtime_minutes": minutes, "scheduled_minutes": 1000, "started_at": start, "ended_at": end,
            "fault_code": "E-502", "source_snapshot_ids": [f"sim-{event_id}"], "data_quality_score": 1.0}


def test_feature_snapshot_time_is_the_end_of_the_evidence_actually_included() -> None:
    repo, service = _round3_service()
    result = service.forecast(
        _round3_inputs("store-r3", ROUND3_AS_OF, [
            _downtime_mapping("eq-past", "2026-10-14T20:00:00+00:00", "2026-10-14T22:00:00+00:00", 30),
            _downtime_mapping("eq-future", "2026-10-15T20:00:00+00:00", "2026-10-15T22:00:00+00:00", 120),
        ]),
        prediction_origin_time=ROUND3_AS_OF, prediction_run_id="run-r3-snapshot", scored_at=ROUND3_AS_OF,
    )
    observed = next(f for f in result.forecasts if f.target_metric == "equipment_downtime")
    assert observed.source_event_ids == ("eq-past",)
    assert observed.calculation_details["unobserved_event_ids"] == ["eq-future"]
    # The raw included events are retained with the output for detail/export.
    assert [row["event_id"] for row in observed.calculation_details["source_events"]] == ["eq-past"]
    run = repo.get_prediction_run(TENANT_ID, "run-r3-snapshot")
    # Revenue evidence ends 10/14 00:00Z, the outage 10/14 22:00Z; nothing
    # from after the 06:00Z origin is claimed as known.
    assert run.feature_snapshot_time == datetime(2026, 10, 14, 22, 0, tzinfo=UTC)
    assert run.feature_snapshot_time <= ROUND3_AS_OF


def _round3_durable_or_memory(kind: str, tmp_path):
    if kind == "memory":
        return InMemoryForecastOpsRepository(), None
    from shared.infrastructure.persistence.document_store import SqliteDocumentStore
    from shared.infrastructure.persistence.engine import SqliteEngine
    from shared.infrastructure.persistence.repositories import DurableForecastOpsRepository

    engine = SqliteEngine(tmp_path / "round3.sqlite")
    return DurableForecastOpsRepository(SqliteDocumentStore(engine)), engine


@pytest.mark.parametrize("kind", ["memory", "durable"])
def test_same_store_revenue_and_observation_are_each_current_per_dimension(kind, tmp_path) -> None:
    repo, engine = _round3_durable_or_memory(kind, tmp_path)
    try:
        service = ForecastOpsService(repository=repo, policy_repository=_policy_repository())
        events = [_downtime_mapping("eq-past", "2026-10-14T20:00:00+00:00", "2026-10-14T22:00:00+00:00", 30)]
        first = service.forecast(_round3_inputs("store-r3", ROUND3_AS_OF, events),
                                 prediction_origin_time=ROUND3_AS_OF, prediction_run_id="run-r3-a",
                                 scored_at=ROUND3_AS_OF)
        # Revenue is saved first, the observation last, in the same batch.
        assert [(f.target_metric, f.forecast_version) for f in first.forecasts] == [
            ("revenue", 1), ("equipment_downtime", 1),
        ]
        latest = {f.target_metric: f for f in repo.latest_forecasts(TENANT_ID)}
        assert set(latest) == {"revenue", "equipment_downtime"}
        revenue_id = latest["revenue"].forecast_output_id
        assert service.evaluate_precision(TENANT_ID, "store-r3", revenue_id)
        with pytest.raises(ForecastOpsError, match="store_id does not match"):
            service.evaluate_precision(TENANT_ID, "store-other", revenue_id)
        with pytest.raises(ForecastOpsNotFoundError):
            service.evaluate_precision(TENANT_ID, "store-r3", "missing-output")

        later = datetime(2026, 10, 16, 6, 0, tzinfo=UTC)
        second = service.forecast(_round3_inputs("store-r3", later, events),
                                  prediction_origin_time=later, prediction_run_id="run-r3-b", scored_at=later)
        assert [(f.target_metric, f.forecast_version) for f in second.forecasts] == [
            ("revenue", 2), ("equipment_downtime", 2),
        ]
        assert {(f.target_metric, f.prediction_run_id) for f in repo.latest_forecasts(TENANT_ID)} == {
            ("revenue", "run-r3-b"), ("equipment_downtime", "run-r3-b"),
        }
        # The earlier revenue output stays addressable by identity.
        assert service.evaluate_precision(TENANT_ID, "store-r3", revenue_id)
    finally:
        if engine is not None:
            engine.close()


def test_api_lists_every_dimension_and_reads_observations_as_observed_windows() -> None:
    client = TestClient(_app(), headers=FORECASTOPS_HEADERS)
    events = [_downtime_mapping("eq-past", "2026-10-14T20:00:00+00:00", "2026-10-14T22:00:00+00:00", 30)]
    response = client.post("/forecastops/forecast-jobs", json={
        "inputs": _round3_inputs("store-r3-api", ROUND3_AS_OF, events),
        "prediction_origin_time": ROUND3_AS_OF.isoformat(),
    })
    assert response.status_code == 202, response.text
    created = {f["target_metric"]: f for f in response.json()["forecasts"]}

    listed = client.get("/forecastops/forecasts").json()["items"]
    assert {f["target_metric"] for f in listed if f["store_id"] == "store-r3-api"} == {
        "revenue", "equipment_downtime",
    }

    observed = client.get(
        f"/forecastops/forecast-outputs/{created['equipment_downtime']['forecast_output_id']}"
    )
    assert observed.status_code == 200, observed.text
    body = observed.json()
    assert body["value_kind"] == "observed_window"
    assert not {"p10", "p50", "p90"} & set(body)
    assert body["window"] == "rolling_24h"
    assert body["window_start"] == "2026-10-13T22:00:00+00:00"
    assert body["window_end"] == "2026-10-14T22:00:00+00:00"
    assert body["metric_numerator"] == 30.0
    assert body["metric_value"] == created["equipment_downtime"]["metric_value"]
    assert body["source_event_ids"] == ["eq-past"]
    assert body["model_trained"] is False

    revenue = client.get(f"/forecastops/forecast-outputs/{created['revenue']['forecast_output_id']}").json()
    assert revenue["value_kind"] == "forecast"
    assert {"p10", "p50", "p90"} <= set(revenue)

    run = client.get(f"/forecastops/prediction-runs/{created['revenue']['prediction_run_id']}").json()
    by_target = {p["target_name"]: p for p in run["predictions"]}
    assert by_target["revenue"]["value_kind"] == "forecast"
    assert by_target["revenue"]["p50_value"] == created["revenue"]["p50"]
    eq = by_target["equipment_downtime"]
    assert eq["value_kind"] == "observed_window"
    assert not {"p10_value", "p50_value", "p90_value"} & set(eq)
    assert eq["forecast_output_id"] == created["equipment_downtime"]["forecast_output_id"]
    assert eq["window_end"] == body["window_end"]
    assert eq["metric_value"] == body["metric_value"]


@pytest.mark.parametrize("dimension", ["unit_cost", "cs_topic", "equipment_downtime"])
@pytest.mark.parametrize("snapshots", ["absent", [], [""], "sim-not-a-list"])
def test_operational_event_without_source_snapshot_is_refused_before_scoring(dimension, snapshots) -> None:
    from modules.forecastops.domain.forecasting import coerce_operational_events

    event = {key: value for key, value in _operational_input_events()[dimension].items()
             if key != "source_snapshot_ids"}
    if snapshots != "absent":
        event["source_snapshot_ids"] = snapshots
    with pytest.raises(ForecastOpsError, match="source_snapshot"):
        coerce_operational_events(dimension, [event], default_tenant_id=TENANT_ID, default_store_id="store-r3")
    repo, service = _round3_service()
    with pytest.raises(ForecastOpsError, match="source_snapshot"):
        service.forecast(
            [{"tenant_id": TENANT_ID, "store_id": "store-r3", "target_metric": dimension,
              "prediction_origin_time": PREDICTION_TIME.isoformat(), "operational_events": [event]}],
            prediction_origin_time=PREDICTION_TIME, scored_at=PREDICTION_TIME,
        )
    assert repo.list_alerts(TENANT_ID) == []
    assert repo.latest_forecasts(TENANT_ID) == []
