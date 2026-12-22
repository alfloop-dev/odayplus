from __future__ import annotations

from datetime import UTC, date, datetime

import pytest
from fastapi.testclient import TestClient

from apps.api.oday_api.main import create_app
from modules.forecastops import (
    AlertLevel,
    ForecastInput,
    ForecastOpsService,
    InMemoryForecastOpsRepository,
    StoreDayObservation,
    default_forecast_alert_policy,
)
from shared.governance import InMemoryDecisionPolicyRepository
from tests.integration._authz import FORECASTOPS_HEADERS

TENANT_ID = "tenant-test"
PREDICTION_TIME = datetime(2026, 6, 1, 9, 0, tzinfo=UTC)


def _policy_repository() -> InMemoryDecisionPolicyRepository:
    return InMemoryDecisionPolicyRepository([default_forecast_alert_policy(TENANT_ID)])


def _app(repository: InMemoryForecastOpsRepository | None = None):
    return create_app(
        forecastops_repository=repository or InMemoryForecastOpsRepository(),
        forecastops_policy_repository=_policy_repository(),
    )


def test_forecastops_service_backfill_and_evaluate_alert_precision() -> None:
    repository = InMemoryForecastOpsRepository()
    service = ForecastOpsService(
        repository=repository,
        policy_repository=_policy_repository(),
    )

    # 1. Store 1: Red alert generated on June 1
    obs_store_1 = tuple(
        StoreDayObservation(
            store_id="store-prec-1",
            business_date=date(2026, 5, 25 + d),
            actual_revenue=60_000.0,
            site_score_baseline_p50=100_000.0,
        )
        for d in range(7)
    )
    result = service.forecast(
        [
            ForecastInput(
                tenant_id=TENANT_ID,
                store_id="store-prec-1",
                observations=obs_store_1,
                prediction_origin_time=PREDICTION_TIME,
            )
        ],
        scored_at=PREDICTION_TIME,
    )
    alert = result.alerts[0]
    assert alert.alert_level is AlertLevel.RED
    assert alert.disposition is None

    # 2. Ingest subsequent timeseries: on June 8, revenue drops (deterioration)
    future_obs = [
        StoreDayObservation(
            store_id="store-prec-1",
            business_date=date(2026, 6, 1),
            actual_revenue=80_000.0,
            site_score_baseline_p50=100_000.0,
        ),
        StoreDayObservation(
            store_id="store-prec-1",
            business_date=date(2026, 6, 8),
            actual_revenue=55_000.0,  # gap = -0.45 <= -0.35 (RED threshold)
            site_score_baseline_p50=100_000.0,
        ),
    ]
    service.ingest_timeseries(future_obs, tenant_id=TENANT_ID)

    # 3. Run backfill
    backfill_result = service.backfill_alert_precision(
        TENANT_ID,
        store_id="store-prec-1",
    )
    assert backfill_result["updated_count"] == 1
    metrics = backfill_result["metrics"]
    assert metrics["true_positive_count"] == 1
    assert metrics["false_positive_count"] == 0
    assert metrics["precision"] == 1.0
    assert metrics["mean_lead_time_days"] == 7.0

    # 4. Verify stored alert
    stored_alert = repository.get_alert(TENANT_ID, alert.alert_id)
    assert stored_alert is not None
    assert stored_alert.disposition == "TRUE_POSITIVE"
    assert stored_alert.lead_time_days == 7

    # 5. evaluate_alert_precision returns matching metrics
    eval_metrics = service.evaluate_alert_precision(TENANT_ID)
    assert eval_metrics["precision"] == 1.0
    assert eval_metrics["mean_lead_time_days"] == 7.0


def test_api_alert_precision_endpoints() -> None:
    repository = InMemoryForecastOpsRepository()
    service = ForecastOpsService(
        repository=repository,
        policy_repository=_policy_repository(),
    )
    app = create_app(
        forecastops_repository=repository,
        forecastops_policy_repository=_policy_repository(),
    )
    client = TestClient(app, headers=FORECASTOPS_HEADERS)

    # 1. Forecast generates an alert
    obs = tuple(
        StoreDayObservation(
            store_id="store-api-prec-1",
            business_date=date(2026, 5, 25 + d),
            actual_revenue=60_000.0,
            site_score_baseline_p50=100_000.0,
        )
        for d in range(7)
    )
    service.forecast(
        [
            ForecastInput(
                tenant_id=TENANT_ID,
                store_id="store-api-prec-1",
                observations=obs,
                prediction_origin_time=PREDICTION_TIME,
            )
        ],
        scored_at=PREDICTION_TIME,
    )

    # Add 30 days of observations showing recovery (no deterioration) -> should backfill to FALSE_POSITIVE
    healthy_obs = [
        StoreDayObservation(
            store_id="store-api-prec-1",
            business_date=date(2026, 6, d),
            actual_revenue=95_000.0,
            site_score_baseline_p50=100_000.0,
        )
        for d in range(1, 31)
    ]
    service.ingest_timeseries(healthy_obs, tenant_id=TENANT_ID)

    # 2. Trigger backfill via POST /forecastops/alerts/backfill-precision
    backfill_resp = client.post(
        "/forecastops/alerts/backfill-precision",
        json={
            "store_id": "store-api-prec-1",
            "evaluation_horizon_days": 28,
            "as_of": "2026-06-30T00:00:00Z",
        },
    )
    assert backfill_resp.status_code == 200
    b_body = backfill_resp.json()
    assert b_body["updated_count"] == 1
    assert b_body["as_of"] == "2026-06-30T00:00:00+00:00"
    assert b_body["metrics"]["false_positive_count"] == 1
    assert b_body["metrics"]["precision"] == 0.0

    # The second run processes the same alert but makes no state change.
    replay_resp = client.post(
        "/forecastops/alerts/backfill-precision",
        json={
            "store_id": "store-api-prec-1",
            "evaluation_horizon_days": 28,
            "as_of": "2026-06-30T00:00:00Z",
        },
    )
    assert replay_resp.status_code == 200
    assert replay_resp.json()["updated_count"] == 0

    # 3. Query GET /forecastops/alerts/precision
    prec_resp = client.get("/forecastops/alerts/precision")
    assert prec_resp.status_code == 200
    p_body = prec_resp.json()
    assert p_body["false_positive_count"] == 1
    assert p_body["total_alerts"] == 1


def test_api_alert_precision_backfill_maps_policy_and_argument_errors() -> None:
    repository = InMemoryForecastOpsRepository()
    valid_policy = _policy_repository()
    seed_service = ForecastOpsService(
        repository=repository,
        policy_repository=valid_policy,
    )
    seed_service.forecast(
        [
            ForecastInput(
                tenant_id=TENANT_ID,
                store_id="store-api-policy-missing",
                observations=(
                    StoreDayObservation(
                        store_id="store-api-policy-missing",
                        business_date=date(2026, 5, 31),
                        actual_revenue=60_000.0,
                        site_score_baseline_p50=100_000.0,
                    ),
                ),
                prediction_origin_time=PREDICTION_TIME,
            )
        ],
        scored_at=PREDICTION_TIME,
    )

    # The alert exists, but the route's policy registry has no in-force row.
    app = create_app(
        forecastops_repository=repository,
        forecastops_policy_repository=InMemoryDecisionPolicyRepository(),
    )
    client = TestClient(app, headers=FORECASTOPS_HEADERS)
    missing_policy = client.post(
        "/forecastops/alerts/backfill-precision",
        json={"store_id": "store-api-policy-missing"},
    )
    assert missing_policy.status_code == 422
    assert missing_policy.json()["detail"]["code"] == "POLICY_RESOLUTION_ERROR"

    zero_horizon = client.post(
        "/forecastops/alerts/backfill-precision",
        json={"evaluation_horizon_days": 0},
    )
    assert zero_horizon.status_code == 422
    assert "evaluation_horizon_days" in str(zero_horizon.json()["detail"])

    zero_min_observations = client.post(
        "/forecastops/alerts/backfill-precision",
        json={"min_observations": 0},
    )
    assert zero_min_observations.status_code == 422
    assert "min_observations" in str(zero_min_observations.json()["detail"])


@pytest.mark.parametrize("revenue", [50, 100])
def test_api_revenue_backfill_never_adjudicates_non_revenue_alerts(revenue) -> None:
    """Neither falling nor recovered revenue is a CS/cost/downtime outcome."""
    from dataclasses import replace

    repo = InMemoryForecastOpsRepository()
    service = ForecastOpsService(repository=repo, policy_repository=_policy_repository())
    events = {
        "unit_cost": {"total_cost": 1500, "service_units": 100, "baseline_unit_cost": 10},
        "cs_topic": {"topic": "refund", "topic_case_count": 25, "total_service_orders": 100},
        "equipment_downtime": {"machine_id": "M1", "downtime_minutes": 250, "scheduled_minutes": 1000},
    }
    results = service.forecast(
        [
            {"tenant_id": TENANT_ID, "store_id": "store-precision-dimensions", "target_metric": key,
             "prediction_origin_time": PREDICTION_TIME.isoformat(),
             "operational_events": [{**value, "event_id": f"event-{key}", "business_date": "2026-05-31",
                                     "source_snapshot_ids": [f"sim-{key}"]}]}
            for key, value in events.items()
        ] + [
            {"tenant_id": TENANT_ID, "store_id": "store-precision-dimensions", "target_metric": "cs_topic",
             "prediction_origin_time": PREDICTION_TIME.isoformat(), "horizon_days": 56}
        ],
        scored_at=PREDICTION_TIME,
    )
    assert [a.alert_level for a in results.alerts] == [AlertLevel.RED] * 3 + [AlertLevel.UNKNOWN]
    manual = results.alerts[0].close_with_disposition(
        disposition="TRUE_POSITIVE", actor="ops-lead", now=PREDICTION_TIME,
    )
    repo.save_alert(manual)
    # An explicit unrecognized dimension is not implicitly revenue either.
    unrecognized = replace(
        results.alerts[1], alert_id="unsupported-dimension",
        evidence_json={"operational_dimension": "unsupported"},
    )
    repo.save_alert(unrecognized)
    service.ingest_timeseries(
        [{"store_id": "store-precision-dimensions", "business_date": f"2026-06-{day:02d}",
          "actual_revenue": revenue, "site_score_baseline_p50": 100}
         for day in range(1, 31)],
        tenant_id=TENANT_ID,
    )
    before = repo.list_alerts(TENANT_ID)
    client = TestClient(_app(repo), headers=FORECASTOPS_HEADERS)
    for _ in range(2):
        response = client.post(
            "/forecastops/alerts/backfill-precision",
            json={"as_of": "2026-06-30T00:00:00Z", "evaluation_horizon_days": 28},
        )
        assert response.status_code == 200, response.text
        assert response.json()["updated_count"] == 0
        assert repo.list_alerts(TENANT_ID) == before
        metrics = response.json()["metrics"]
        assert metrics["total_alerts"] == 4  # UNKNOWN is not work or an alert denominator.
        assert metrics["true_positive_count"] == 1  # Only the manual adjudication.
        assert metrics["false_positive_count"] == 0
        assert metrics["unresolved_count"] == 3


@pytest.mark.parametrize("dimension", ["unit_cost", "cs_topic", "equipment_downtime"])
def test_feedback_rejects_revenue_correction_for_non_revenue_alert(dimension) -> None:
    from modules.forecastops.domain.forecasting import ForecastOpsError

    repo = InMemoryForecastOpsRepository()
    service = ForecastOpsService(repository=repo, policy_repository=_policy_repository())
    result = service.forecast(
        [{"tenant_id": TENANT_ID, "store_id": "store-feedback-dimension", "target_metric": dimension,
          "prediction_origin_time": PREDICTION_TIME.isoformat()}],
        scored_at=PREDICTION_TIME,
    )
    alert = result.alerts[0]
    client = TestClient(_app(repo), headers=FORECASTOPS_HEADERS)
    response = client.post(
        "/forecastops/feedbacks",
        json={"store_id": alert.store_id, "feedback_type": "outcome_correction",
              "corrected_revenue": 50, "target_date": "2026-06-01",
              "alert_id": alert.alert_id, "reason": "Revenue is not a dimension result"},
    )
    assert response.status_code == 422, response.text
    assert "non-revenue" in response.json()["detail"]
    assert repo.list_feedbacks(TENANT_ID) == []
    assert repo.get_alert(TENANT_ID, alert.alert_id) == alert
    with pytest.raises(ForecastOpsError, match="non-revenue output"):
        service.evaluate_precision(TENANT_ID, alert.store_id, result.forecasts[0].forecast_output_id)


@pytest.mark.parametrize("marker", ["target_metric", "operational_dimension", "light_dimension"])
def test_feedback_cannot_label_corrected_revenue_as_another_dimension(marker) -> None:
    repo = InMemoryForecastOpsRepository()
    client = TestClient(_app(repo), headers=FORECASTOPS_HEADERS)
    response = client.post(
        "/forecastops/feedbacks",
        json={"store_id": "store-feedback-dimension", "feedback_type": "outcome_correction",
              "corrected_revenue": 50, "target_date": "2026-06-01", "reason": "wrong dimension",
              "metadata": {marker: "equipment_downtime"}},
    )
    assert response.status_code == 422, response.text
    assert "revenue dimension" in response.json()["detail"]
    assert repo.list_feedbacks(TENANT_ID) == []


def test_feedback_alert_store_binding_precedes_any_state_change() -> None:
    repo = InMemoryForecastOpsRepository()
    service = ForecastOpsService(repository=repo, policy_repository=_policy_repository())
    alert = service.forecast(
        [{"tenant_id": TENANT_ID, "store_id": "store-a", "target_metric": "cs_topic",
          "prediction_origin_time": PREDICTION_TIME.isoformat()}],
        scored_at=PREDICTION_TIME,
    ).alerts[0]
    client = TestClient(_app(repo), headers=FORECASTOPS_HEADERS)
    response = client.post(
        "/forecastops/feedbacks",
        json={"store_id": "store-b", "feedback_type": "alert_disposition", "alert_id": alert.alert_id,
              "disposition": "FALSE_POSITIVE", "reason": "Wrong store"},
    )
    assert response.status_code == 422, response.text
    assert "store_id" in response.json()["detail"]
    assert repo.get_alert(TENANT_ID, alert.alert_id) == alert
    assert repo.list_feedbacks(TENANT_ID) == []
