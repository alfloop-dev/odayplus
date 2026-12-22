from __future__ import annotations

from dataclasses import replace
from datetime import UTC, date, datetime
from pathlib import Path

import pytest
from alembic.config import Config
from alembic.script import ScriptDirectory
from fastapi.testclient import TestClient

from apps.api.oday_api.main import create_app
from modules.forecastops import (
    FeedbackStatus,
    FeedbackType,
    ForecastFeedback,
    ForecastInput,
    ForecastOpsError,
    ForecastOpsService,
    InMemoryForecastOpsRepository,
    StoreDayObservation,
    calculate_forecast_precision,
    default_forecast_alert_policy,
)
from modules.forecastops.domain.forecasting import (
    TURNING_POINT_LEGACY_UNRECORDED,
    ForecastOutput,
)
from shared.auth import Role
from shared.governance import InMemoryDecisionPolicyRepository
from shared.infrastructure.persistence.document_store import SqliteDocumentStore
from shared.infrastructure.persistence.repositories import DurableForecastOpsRepository
from tests.integration._authz import (
    FORECASTOPS_HEADERS,
    auth_headers,
)

PREDICTION_TIME = datetime(2026, 6, 27, 9, 0, tzinfo=UTC)
TENANT_ID = "tenant-test"
DATA_OWNER_HEADERS = {
    **auth_headers(Role.DATA_OWNER),
    "x-tenant-id": TENANT_ID,
}


def _policy_repository() -> InMemoryDecisionPolicyRepository:
    return InMemoryDecisionPolicyRepository([default_forecast_alert_policy(TENANT_ID)])


def _create_sample_observations(
    store_id: str = "store-001",
    base_revenue: float = 100_000.0,
    days: int = 14,
) -> tuple[StoreDayObservation, ...]:
    return tuple(
        StoreDayObservation(
            store_id=store_id,
            business_date=date(2026, 6, day + 1),
            actual_revenue=base_revenue + day * 1_000.0,
            machine_cycles=int(base_revenue / 100),
            site_score_baseline_p50=100_000.0,
            source_snapshot_ids=(f"pos-202606{day + 1:02d}",),
        )
        for day in range(days)
    )


def test_feedback_migration_is_applied_by_the_alembic_chain() -> None:
    """The feedback table is a named ODP-FR-FCT-008 deliverable, so the DDL must
    both say what the design ratified and be reachable from the Alembic head.
    A ``.sql`` file with no revision behind it is schema the release manifest
    advertises and no environment ever gets."""
    migration_path = Path("infra/db/migrations/000015_forecastops_feedback.sql").resolve()
    assert migration_path.exists(), "000015_forecastops_feedback.sql must exist"
    sql = migration_path.read_text(encoding="utf-8")

    assert "CREATE SCHEMA IF NOT EXISTS forecastops;" in sql
    assert "CREATE TABLE IF NOT EXISTS forecastops.feedback" in sql
    assert "feedback_type VARCHAR(50) NOT NULL" in sql
    assert "target_date_start DATE NOT NULL" in sql
    assert "target_date_end DATE NOT NULL" in sql
    assert "status VARCHAR(50) NOT NULL" in sql
    assert "approved_by VARCHAR(100)" in sql
    assert "disposition VARCHAR(100)" in sql

    config = Config("infra/db/migrations/alembic.ini")
    script = ScriptDirectory.from_config(config)
    heads = script.get_heads()
    assert len(heads) == 1, f"migration chain must stay linear, found heads: {heads}"
    rev7 = script.get_revision("0007")
    assert rev7 is not None
    assert rev7.down_revision == "0006"
    assert "000015_forecastops_feedback.sql" in Path(rev7.path).read_text(encoding="utf-8")


def test_context_annotation_feedback_auto_accepted_and_filters_training_and_precision() -> None:
    """ODP-FR-FCT-008 Path 1: CONTEXT_ANNOTATION.

    - Automatically accepted
    - Does not modify forecast values directly (ODP-BR-GOV-001)
    - Serves as exclusion interval for training dataset and precision calculations.
    """
    repository = InMemoryForecastOpsRepository()
    service = ForecastOpsService(repository=repository, policy_repository=_policy_repository())
    observations = _create_sample_observations(days=14)

    # 1. Ingest timeseries and create initial forecast
    service.ingest_timeseries(observations, tenant_id=TENANT_ID)
    forecast_result = service.forecast(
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
    initial_forecast = forecast_result.forecasts[0]
    initial_p50 = initial_forecast.p50

    # 2. Submit CONTEXT_ANNOTATION for renovation period June 5 to June 8
    feedback = service.submit_feedback(
        TENANT_ID,
        store_id="store-001",
        feedback_type=FeedbackType.CONTEXT_ANNOTATION,
        target_date_start="2026-06-05",
        target_date_end="2026-06-08",
        reason="Store remodeling and adjacent road construction",
        actor="ops-manager-alice",
    )

    # Verification 1: Feedback is auto-accepted
    assert feedback.status is FeedbackStatus.ACCEPTED
    assert feedback.feedback_type is FeedbackType.CONTEXT_ANNOTATION
    assert feedback.target_date_start == date(2026, 6, 5)
    assert feedback.target_date_end == date(2026, 6, 8)

    # Verification 2: Forecast values are NOT directly changed (ODP-BR-GOV-001)
    stored_forecast = repository.latest_forecasts(TENANT_ID)[0]
    assert stored_forecast.p50 == initial_p50

    # Verification 3: The normal forecast path excludes the annotated days
    # before model execution, rather than relying on a test-only helper.
    filtered_result = service.forecast(
        [
            ForecastInput(
                tenant_id=TENANT_ID,
                store_id="store-001",
                observations=observations,
                prediction_origin_time=PREDICTION_TIME,
            )
        ],
        prediction_run_id="pred-run-context-filtered",
        scored_at=PREDICTION_TIME,
    )
    filtered_forecast = filtered_result.forecasts[0]
    assert filtered_forecast.p50 == 109_428.57

    # Verification 4: Training series excludes the 4 annotated days (June 5 to 8)
    training_series = service.get_training_series(TENANT_ID, "store-001")
    assert training_series is not None
    assert len(training_series.observations) == 10  # 14 - 4 = 10
    excluded_dates = {obs.business_date for obs in training_series.observations}
    assert date(2026, 6, 5) not in excluded_dates
    assert date(2026, 6, 6) not in excluded_dates
    assert date(2026, 6, 7) not in excluded_dates
    assert date(2026, 6, 8) not in excluded_dates

    # Verification 5: Precision evaluation excludes the annotated days
    precision_eval = service.evaluate_precision(
        TENANT_ID, "store-001", filtered_forecast.forecast_output_id
    )
    assert precision_eval["observation_count"] == 10
    assert precision_eval["excluded_observation_count"] == 4
    assert precision_eval["is_within_p10_p90"] is True

    # Regression: precision accepts a one-shot iterable and consumes it once.
    generator_precision = calculate_forecast_precision(
        filtered_forecast,
        (observation for observation in observations),
        (item for item in (feedback,)),
    )
    assert generator_precision["observation_count"] == 10
    assert generator_precision["excluded_observation_count"] == 4


def test_outcome_correction_rejects_multi_day_ranges_at_construction() -> None:
    with pytest.raises(ForecastOpsError, match="must target exactly one date"):
        ForecastFeedback.create(
            tenant_id=TENANT_ID,
            store_id="store-001",
            feedback_type=FeedbackType.OUTCOME_CORRECTION,
            target_date_start="2026-06-05",
            target_date_end="2026-06-08",
            corrected_revenue=150_000.0,
            reason="A range must not broadcast one corrected daily value",
            created_by="data-owner-claire",
        )


def test_outcome_correction_requires_data_owner_approval_and_recalculates_forecast() -> None:
    """ODP-FR-FCT-008 Path 2: OUTCOME_CORRECTION.

    - Initial submission is pending_approval
    - Requires Data Owner approval
    - Upon approval: updates canonical data and triggers recalculation/re-forecast
    - Does NOT directly overwrite forecast or decision fields.
    """
    repository = InMemoryForecastOpsRepository()
    service = ForecastOpsService(repository=repository, policy_repository=_policy_repository())
    observations = _create_sample_observations(base_revenue=50_000.0, days=7)
    service.ingest_timeseries(observations, tenant_id=TENANT_ID)

    # Initial forecast
    initial_result = service.forecast(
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
    initial_forecast = initial_result.forecasts[0]
    assert initial_forecast.forecast_version == 1

    # 1. Submit OUTCOME_CORRECTION: actual revenue was erroneously recorded low
    feedback = service.submit_feedback(
        TENANT_ID,
        store_id="store-001",
        feedback_type=FeedbackType.OUTCOME_CORRECTION,
        target_date_start="2026-06-07",
        target_date_end="2026-06-07",
        corrected_revenue=150_000.0,
        reason="POS terminal missed credit card batch settlement",
        actor="ops-manager-bob",
    )

    # Verification 1: Pending approval
    assert feedback.status is FeedbackStatus.PENDING_APPROVAL
    assert feedback.corrected_revenue == 150_000.0

    # Verification 2: Canonical series not modified before approval
    series_before = repository.get_series(TENANT_ID, "store-001")
    june_7_obs = next(obs for obs in series_before.observations if obs.business_date == date(2026, 6, 7))
    assert june_7_obs.actual_revenue != 150_000.0

    # 2. Approve OUTCOME_CORRECTION by Data Owner
    approved_feedback, new_forecast = service.approve_outcome_correction(
        TENANT_ID,
        feedback.feedback_id,
        actor="data-owner-claire",
        note="Confirmed with merchant bank statement",
    )

    # Verification 3: Approved status & audit fields
    assert approved_feedback.status is FeedbackStatus.APPROVED
    assert approved_feedback.approved_by == "data-owner-claire"
    assert approved_feedback.approved_at is not None

    # Verification 4: Canonical data corrected
    series_after = repository.get_series(TENANT_ID, "store-001")
    corrected_obs = next(obs for obs in series_after.observations if obs.business_date == date(2026, 6, 7))
    assert corrected_obs.actual_revenue == 150_000.0

    # Verification 5: Recalculated forecast generated as version 2
    assert new_forecast is not None
    assert new_forecast.forecast_version == 2
    assert new_forecast.p50 > initial_forecast.p50


def test_outcome_correction_rejection_flow() -> None:
    """OUTCOME_CORRECTION rejection flow."""
    repository = InMemoryForecastOpsRepository()
    service = ForecastOpsService(repository=repository, policy_repository=_policy_repository())
    observations = _create_sample_observations(days=7)
    service.ingest_timeseries(observations, tenant_id=TENANT_ID)

    feedback = service.submit_feedback(
        TENANT_ID,
        store_id="store-001",
        feedback_type=FeedbackType.OUTCOME_CORRECTION,
        target_date="2026-06-05",
        corrected_revenue=999_999.0,
        reason="Suspected typo test",
        actor="ops-user",
    )
    assert feedback.status is FeedbackStatus.PENDING_APPROVAL

    rejected = service.reject_outcome_correction(
        TENANT_ID,
        feedback.feedback_id,
        actor="data-owner-claire",
        rejection_reason="Unverified claim without bank slip",
    )
    assert rejected.status is FeedbackStatus.REJECTED
    assert rejected.rejection_reason == "Unverified claim without bank slip"


def test_alert_disposition_auto_accepted_and_closes_alert() -> None:
    """ODP-FR-FCT-008 Path 3: ALERT_DISPOSITION.

    - Automatically accepted
    - Writes Alert disposition
    - Closes the alert (status='closed', closed_at set)
    - Closed alert cannot be acknowledged subsequently.
    """
    repository = InMemoryForecastOpsRepository()
    service = ForecastOpsService(repository=repository, policy_repository=_policy_repository())
    observations = tuple(
        StoreDayObservation(
            store_id="store-alert-001",
            business_date=date(2026, 6, day),
            actual_revenue=30_000.0,  # low revenue to trigger RED alert
            site_score_baseline_p50=100_000.0,
        )
        for day in range(20, 27)
    )

    # 1. Forecast generates RED alert
    result = service.forecast(
        [
            ForecastInput(
                tenant_id=TENANT_ID,
                store_id="store-alert-001",
                observations=observations,
                prediction_origin_time=PREDICTION_TIME,
            )
        ],
        scored_at=PREDICTION_TIME,
    )
    alert = result.alerts[0]
    assert alert.status == "open"
    assert alert.closed_at is None
    assert alert.disposition is None

    # 2. Submit ALERT_DISPOSITION feedback
    feedback = service.submit_feedback(
        TENANT_ID,
        store_id="store-alert-001",
        feedback_type=FeedbackType.ALERT_DISPOSITION,
        alert_id=alert.alert_id,
        disposition="Known Context",
        reason="IoT sensor offline gave zero machine cycle readings erroneously",
        actor="ops-manager-dan",
    )

    # Verification 1: Feedback auto-accepted
    assert feedback.status is FeedbackStatus.ACCEPTED
    assert feedback.disposition == "KNOWN_CONTEXT"

    # Verification 2: Alert is closed with disposition
    updated_alert = repository.get_alert(TENANT_ID, alert.alert_id)
    assert updated_alert is not None
    assert updated_alert.status == "closed"
    assert updated_alert.closed_at is not None
    assert updated_alert.disposition == "KNOWN_CONTEXT"
    assert updated_alert.disposition_set_by == "ops-manager-dan"

    # A later precision run must recognize the canonical manual outcome and
    # leave it out of automated re-evaluation.
    backfill = service.backfill_alert_precision(TENANT_ID, store_id="store-alert-001")
    assert backfill["updated_count"] == 0
    assert backfill["alerts"][0]["disposition"] == "KNOWN_CONTEXT"

    # Verification 3: Closed alert cannot be acknowledged
    with pytest.raises(ForecastOpsError, match="closed and cannot be acknowledged"):
        service.acknowledge_alert(
            TENANT_ID, alert.alert_id, actor="ops-manager-dan", note="late ack"
        )


def test_alert_disposition_rejects_noncanonical_values() -> None:
    with pytest.raises(ForecastOpsError, match="Invalid alert disposition"):
        ForecastFeedback.create(
            tenant_id=TENANT_ID,
            store_id="store-alert-001",
            feedback_type=FeedbackType.ALERT_DISPOSITION,
            alert_id="alert-001",
            disposition="false_alarm_sensor_glitch",
            reason="Disposition must be one of the precision outcomes",
            created_by="ops-manager-dan",
        )


def test_governance_rejection_of_direct_forecast_field_overrides() -> None:
    """ODP-BR-GOV-001 critical constraint:

    Feedback must NOT directly overwrite forecast values (p10, p50, p90, trajectory_class, etc.)
    or decision fields. Direct overwrite attempts are strictly rejected.
    """
    repository = InMemoryForecastOpsRepository()
    service = ForecastOpsService(repository=repository, policy_repository=_policy_repository())

    with pytest.raises(ForecastOpsError, match="ODP-BR-GOV-001 violation"):
        service.submit_feedback(
            TENANT_ID,
            store_id="store-001",
            feedback_type=FeedbackType.CONTEXT_ANNOTATION,
            reason="Illegal attempt to directly force p50 and trajectory",
            actor="attacker",
            raw_payload={
                "store_id": "store-001",
                "feedback_type": "CONTEXT_ANNOTATION",
                "reason": "bad payload",
                "p50": 999999.0,
                "trajectory_class": "growing",
            },
        )


def test_api_feedback_endpoints_and_rbac() -> None:
    """Integration test for API feedback endpoints, RBAC permissions, and security audit."""
    app = create_app(forecastops_policy_repository=_policy_repository())
    client = TestClient(app, headers=FORECASTOPS_HEADERS)

    # 1. Submit CONTEXT_ANNOTATION via POST /forecastops/feedbacks (requires forecastops:write)
    ctx_payload = {
        "store_id": "store-api-101",
        "feedback_type": "CONTEXT_ANNOTATION",
        "target_date_start": "2026-06-10",
        "target_date_end": "2026-06-12",
        "reason": "Water pipe maintenance on street",
        "actor": "ops-user-1",
    }
    ctx_response = client.post("/forecastops/feedbacks", json=ctx_payload)
    assert ctx_response.status_code == 201
    ctx_body = ctx_response.json()
    assert ctx_body["feedback_type"] == "context_annotation"
    assert ctx_body["status"] == "accepted"
    ctx_id = ctx_body["feedback_id"]

    # 2. Anonymous caller is denied (403)
    anon_client = TestClient(app)
    anon_response = anon_client.post("/forecastops/feedbacks", json=ctx_payload)
    assert anon_response.status_code == 403

    # 3. Submit OUTCOME_CORRECTION via POST /forecastops/feedbacks
    cor_payload = {
        "store_id": "store-api-101",
        "feedback_type": "OUTCOME_CORRECTION",
        "target_date": "2026-06-11",
        "corrected_revenue": 120_000.0,
        "reason": "Manual cash register reconciliation",
        "actor": "ops-user-1",
    }
    cor_response = client.post("/forecastops/feedbacks", json=cor_payload)
    assert cor_response.status_code == 201
    cor_body = cor_response.json()
    assert cor_body["status"] == "pending_approval"
    cor_id = cor_body["feedback_id"]

    range_response = client.post(
        "/forecastops/feedbacks",
        json={
            **cor_payload,
            "target_date": None,
            "target_date_start": "2026-06-10",
            "target_date_end": "2026-06-12",
        },
    )
    assert range_response.status_code == 422

    # 4. Non-Data-Owner cannot approve (OPERATIONS_MANAGER lacks data:approve)
    deny_approve = client.post(
        f"/forecastops/feedbacks/{cor_id}/approve",
        json={"actor": "ops-user-1", "note": "trying to approve my own"},
    )
    assert deny_approve.status_code == 403

    # 5. Data Owner approves OUTCOME_CORRECTION
    data_owner_client = TestClient(app, headers=DATA_OWNER_HEADERS)
    approve_response = data_owner_client.post(
        f"/forecastops/feedbacks/{cor_id}/approve",
        json={"actor": "data-owner-sally", "note": "Verified slip"},
    )
    assert approve_response.status_code == 200
    approve_body = approve_response.json()
    assert approve_body["feedback"]["status"] == "approved"
    assert approve_body["feedback"]["approved_by"] == "data-owner-sally"

    # 6. List feedbacks via GET /forecastops/feedbacks
    list_response = client.get("/forecastops/feedbacks", params={"store_id": "store-api-101"})
    assert list_response.status_code == 200
    list_body = list_response.json()
    assert list_body["count"] == 2

    # 7. Get single feedback by ID
    get_response = client.get(f"/forecastops/feedbacks/{ctx_id}")
    assert get_response.status_code == 200
    assert get_response.json()["feedback_id"] == ctx_id


def test_durable_repository_feedback_persistence(tmp_path) -> None:
    """Test DurableForecastOpsRepository feedback persistence."""
    from shared.infrastructure.persistence.engine import SqliteEngine

    engine = SqliteEngine(tmp_path / "test_forecastops.db")
    store = SqliteDocumentStore(engine)
    repo = DurableForecastOpsRepository(store)

    fb1 = ForecastFeedback.create(
        tenant_id=TENANT_ID,
        store_id="store-durable-001",
        feedback_type=FeedbackType.CONTEXT_ANNOTATION,
        target_date="2026-06-01",
        reason="Durable test annotation",
        created_by="ops-user",
    )
    repo.save_feedback(fb1)

    loaded = repo.get_feedback(TENANT_ID, fb1.feedback_id)
    assert loaded is not None
    assert loaded.feedback_id == fb1.feedback_id
    assert loaded.reason == "Durable test annotation"
    assert loaded.status is FeedbackStatus.ACCEPTED

    all_fb = repo.list_feedbacks(TENANT_ID, store_id="store-durable-001")
    assert len(all_fb) == 1
    assert all_fb[0].feedback_id == fb1.feedback_id


@pytest.mark.parametrize(
    "field_name", ["turning_point_index", "turning_point_calibrated_probability"]
)
def test_feedback_cannot_overwrite_turning_point_outputs(field_name: str) -> None:
    """ODP-BR-GOV-001 also covers both turning-point outputs (W31)."""
    service = ForecastOpsService(
        repository=InMemoryForecastOpsRepository(), policy_repository=_policy_repository()
    )
    with pytest.raises(ForecastOpsError, match=f"ODP-BR-GOV-001 violation.*{field_name}"):
        service.submit_feedback(
            TENANT_ID,
            store_id="store-001",
            feedback_type=FeedbackType.CONTEXT_ANNOTATION,
            reason="attempt to set a turning point directly",
            actor="attacker",
            raw_payload={"store_id": "store-001", field_name: {"value": 0.9}},
        )


def test_outcome_correction_reforecast_binds_turning_points_to_its_own_version() -> None:
    """W31: a corrected re-forecast carries turning points of its own output version.

    The previous version's turning point cannot be attached to the new bands,
    engine, model and dataset, and the re-forecast never reuses its value.
    """
    repository = InMemoryForecastOpsRepository()
    service = ForecastOpsService(repository=repository, policy_repository=_policy_repository())
    observations = _create_sample_observations(base_revenue=50_000.0, days=7)
    service.ingest_timeseries(observations, tenant_id=TENANT_ID)
    initial = service.forecast(
        [
            ForecastInput(
                tenant_id=TENANT_ID,
                store_id="store-001",
                observations=observations,
                prediction_origin_time=PREDICTION_TIME,
            )
        ],
        scored_at=PREDICTION_TIME,
    ).forecasts[0]
    feedback = service.submit_feedback(
        TENANT_ID,
        store_id="store-001",
        feedback_type=FeedbackType.OUTCOME_CORRECTION,
        target_date_start="2026-06-07",
        target_date_end="2026-06-07",
        corrected_revenue=150_000.0,
        reason="POS terminal missed a settlement batch",
        actor="ops-manager-bob",
    )
    _approved, corrected = service.approve_outcome_correction(
        TENANT_ID, feedback.feedback_id, actor="data-owner-claire", note="bank statement"
    )
    assert corrected is not None
    assert corrected.forecast_output_id != initial.forecast_output_id
    for output in (initial, corrected):
        assert output.turning_point_index.binding == output.output_binding
        assert output.turning_point_calibrated_probability.binding == output.output_binding
    # The correction changed the latest revenue, so the index is recomputed.
    assert corrected.turning_point_index.value != initial.turning_point_index.value

    with pytest.raises(ForecastOpsError, match="different forecast output version"):
        replace(corrected, turning_point_index=initial.turning_point_index)
    with pytest.raises(ForecastOpsError, match="different forecast output version"):
        replace(
            corrected,
            turning_point_calibrated_probability=initial.turning_point_calibrated_probability,
        )


def test_durable_forecast_reload_keeps_turning_points_and_drops_legacy_probability(
    tmp_path,
) -> None:
    """Durable reload keeps both bound outputs; a pre-W31 pickle reloads as unobserved."""
    from shared.infrastructure.persistence.engine import SqliteEngine

    repo = DurableForecastOpsRepository(SqliteDocumentStore(SqliteEngine(tmp_path / "tp.db")))
    service = ForecastOpsService(repository=repo, policy_repository=_policy_repository())
    saved = service.forecast(
        [
            ForecastInput(
                tenant_id=TENANT_ID,
                store_id="store-durable-tp",
                observations=_create_sample_observations(store_id="store-durable-tp", days=7),
                prediction_origin_time=PREDICTION_TIME,
            )
        ],
        scored_at=PREDICTION_TIME,
    ).forecasts[0]
    (reloaded,) = repo.history(TENANT_ID, "store-durable-tp")
    assert reloaded == saved
    assert reloaded.turning_point_index.binding == reloaded.output_binding

    # A payload written before the split holds only the heuristic, named as a
    # probability, with no event, window, denominator or calibration record.
    legacy_state = {
        key: value
        for key, value in saved.__dict__.items()
        if key not in ("turning_point_index", "turning_point_calibrated_probability")
    }
    legacy_state["turning_point_probability"] = 0.42
    legacy = ForecastOutput.__new__(ForecastOutput)
    legacy.__setstate__(legacy_state)
    assert not hasattr(legacy, "turning_point_probability")
    for output in (legacy.turning_point_index, legacy.turning_point_calibrated_probability):
        assert output.value is None
        assert output.unobserved_reason == TURNING_POINT_LEGACY_UNRECORDED
        assert output.binding == legacy.output_binding
    assert "turning_point_probability" not in legacy.to_dict()
