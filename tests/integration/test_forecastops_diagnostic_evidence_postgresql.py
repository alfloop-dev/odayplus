"""Actual PG insert winner/audit; original synthetic Forecast, not real ML.

Both owners first observe an absent diagnostic record. The real persistence
boundary used by capture then interleaves two transactions, including rollback
of the first inserter. No source/capture/SQL method is replaced or mocked.
"""
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from threading import Event
from time import monotonic, sleep
from uuid import uuid4

import pytest

from modules.forecastops.application.forecasting import ForecastOpsService
from modules.forecastops.application.production_model import RegisteredEstimatorForecastEngine
from modules.forecastops.domain.forecasting import (
    ForecastInput,
    StoreDayObservation,
    default_forecast_alert_policy,
)
from modules.opsboard.application.store_ops_materializer import materialize_store_ops_state
from shared.auth import DataClassification, Principal, Role, Scope
from shared.domain import Store
from shared.governance import InMemoryDecisionPolicyRepository
from shared.infrastructure.persistence.assisted_listing_intake import apply_upgrade_to_database
from tests.integration.test_intake_registry_calendar_postgresql import _bundle, _upgrade
from tests.integration.test_store_ops_current_forecast import ORIGIN, SyntheticRecordedInference

pytestmark = pytest.mark.requires_live_env


@pytest.fixture
def owners(intake_blank_db, monkeypatch, tmp_path):
    _upgrade(intake_blank_db, "head")
    apply_upgrade_to_database(intake_blank_db.url())
    monkeypatch.setenv("ODP_AUDIT_WORM_SINK_URI", (tmp_path / "owned-diagnostic-worm").as_uri())
    first = _bundle(intake_blank_db, monkeypatch)
    second = None
    try:
        second = _bundle(intake_blank_db, monkeypatch)
        assert first.engine is not second.engine
        assert first.engine.dialect == second.engine.dialect == "postgresql"
        # Storage remains genuine PG; only the declared engineering inference
        # input lane is POC, exactly like the existing native owner controls.
        monkeypatch.setenv("ODP_REQUIRE_LIVE_DATA", "false")
        monkeypatch.setenv("ODP_PRODUCT_MODE", "poc")
        monkeypatch.setenv("ODP_DEPLOY_ENV", "test")
        tenant, brand, store, address = (str(uuid4()) for _ in range(4))
        with intake_blank_db.connect() as connection:
            connection.execute("INSERT INTO core.tenants(tenant_id,tenant_name) VALUES (%s,%s)",
                               (tenant, "Engineering diagnostic race"))
            connection.execute(
                "INSERT INTO core.brands(brand_id,tenant_id,brand_code,brand_name) VALUES (%s,%s,%s,%s)",
                (brand, tenant, brand, "Engineering diagnostic race"),
            )
            connection.execute("INSERT INTO core.address_locations(address_id,raw_address) VALUES (%s,%s)",
                               (address, "Engineering only"))
        first.store_repository.save_store(Store(store_id=store, tenant_id=tenant, brand_id=brand,
                                                address_id=address, region_code="north"))
        producer = ForecastOpsService(
            repository=first.forecastops_repository, runtime_mode="poc",
            engine=RegisteredEstimatorForecastEngine(SyntheticRecordedInference()),
            policy_repository=InMemoryDecisionPolicyRepository([default_forecast_alert_policy(tenant)]),
        )
        produced = producer.forecast([ForecastInput(
            store_id=store, tenant_id=tenant, prediction_origin_time=ORIGIN,
            observations=tuple(StoreDayObservation(
                store_id=store, business_date=(ORIGIN - timedelta(days=60 - index)).date(),
                actual_revenue=0.0, site_score_baseline_p50=100.0, data_quality_score=1.0,
                source_snapshot_ids=(f"engineering-PG-pos-{index}",),
            ) for index in range(60)),
        )], prediction_run_id="engineering-PG-run-" + str(uuid4()), scored_at=ORIGIN)
        materialize_store_ops_state(repository=first.store_ops_repository,
                                    store_repository=first.store_repository,
                                    forecastops_repository=first.forecastops_repository, tenant_id=tenant)
        principal = Principal(subject_id="engineering-first", roles=frozenset({Role.OPERATIONS_MANAGER}),
                              scope=Scope(tenant_id=tenant, brand_ids=frozenset({brand}),
                                          region_ids=frozenset({"north"}), store_ids=frozenset({store}),
                                          modules=frozenset({"operator_console"}),
                                          clearance=DataClassification.CONFIDENTIAL))
        from dataclasses import replace

        actors = (principal, replace(principal, subject_id="engineering-second"))
        readers = (first.diagnostic_evidence_reader(), second.diagnostic_evidence_reader())
        issue_id = "ISS-FC-" + produced.alerts[0].alert_id
        values = tuple(reader.read_current(principal=actor, issue_id=issue_id,
                                            correlation_id="engineering-PG-source-admission")
                       for reader, actor in zip(readers, actors, strict=True))
        assert values[0] == values[1]
        yield intake_blank_db, (first, second), readers, actors, values
    finally:
        if second is not None:
            second.engine.close()
        first.engine.close()


def _wait_for_owned_backend_lock(database, pid):
    deadline = monotonic() + 5
    with database.connect() as connection:
        while monotonic() < deadline:
            row = connection.execute("SELECT wait_event_type FROM pg_stat_activity WHERE pid = %s", (pid,)).fetchone()
            if row is not None and row[0] == "Lock":
                return True
            sleep(0.01)
    return False


@pytest.mark.parametrize("rollback_first", [False, True])
def test_two_PG_initially_absent_writers_audit_only_actual_committed_insert_winner(owners, rollback_first):
    database, (first, second), (left, right), (actor_left, actor_right), (value_left, value_right) = owners
    assert left.evidence.get(value_left.tenant_id, value_left.evidence_id) is None
    assert right.evidence.get(value_right.tenant_id, value_right.evidence_id) is None
    started = Event()
    observed = {}

    def competing_capture_write():
        with second.engine.transaction():
            observed["pid"] = second.engine.query_one("SELECT pg_backend_pid() AS pid")["pid"]
            started.set()
            # This is the actual write/audit boundary used by capture after
            # actual current-source admission above, not a mirrored algorithm.
            return right._retain(value_right, principal=actor_right, correlation_id="engineering-PG-right")

    with ThreadPoolExecutor(max_workers=1) as executor:
        try:
            with first.engine.transaction():
                left._retain(value_left, principal=actor_left, correlation_id="engineering-PG-left")
                pending = executor.submit(competing_capture_write)
                assert started.wait(5)
                assert _wait_for_owned_backend_lock(database, observed["pid"])
                assert not pending.done()
                if rollback_first:
                    raise RuntimeError("engineering rollback of first inserter")
        except RuntimeError as exc:
            assert rollback_first and str(exc) == "engineering rollback of first inserter"
        result = pending.result(timeout=20)
    assert result == value_left
    assert left.evidence.get(value_left.tenant_id, value_left.evidence_id) == value_left
    events = [event for event in first.audit_log.list_events(tenant_id=value_left.tenant_id)
              if event.event_type == "forecastops.diagnostic_evidence.recorded"]
    assert len(events) == 1
    assert events[0].actor == (actor_right.subject_id if rollback_first else actor_left.subject_id)
    assert events[0].metadata["source_sha256"] == value_left.source_sha256
    assert first.engine.query_one(
        "SELECT COUNT(*) AS count FROM durable_documents WHERE collection = ? AND doc_id = ?",
        (left.evidence._collection(value_left.tenant_id), value_left.evidence_id),
    )["count"] == 1


def _simulate_outage_and_promotion(first, value):
    """A recorded equipment outage and an executed promotion before the origin."""
    from modules.forecastops.domain.forecasting import EquipmentDowntimeEvent
    from modules.intervention.domain.lifecycle import (
        ExecutionRecord,
        Intervention,
        InterventionKind,
        InterventionStatus,
        ObservationWindow,
        ObservationWindowSpec,
    )

    tenant, store = value.tenant_id, value.store_id
    day = timedelta(days=1)
    ForecastOpsService(
        repository=first.forecastops_repository, runtime_mode="poc",
        policy_repository=InMemoryDecisionPolicyRepository([default_forecast_alert_policy(tenant)]),
    ).forecast([ForecastInput(
        store_id=store, tenant_id=tenant, target_metric="equipment_downtime",
        prediction_origin_time=ORIGIN, operational_events=(EquipmentDowntimeEvent(
            "engineering-PG-outage", tenant, store, (ORIGIN - day).date(), "M-PG", 250.0, 1000.0,
            started_at=ORIGIN - day + timedelta(hours=8),
            ended_at=ORIGIN - day + timedelta(hours=12, minutes=10),
            fault_code="E-PG", source_snapshot_ids=("engineering-PG-outage-snap",),
            data_quality_score=1.0),),
    )], prediction_run_id="engineering-PG-outage-run-" + str(uuid4()), scored_at=ORIGIN)
    promotion = "intervention-" + str(uuid4())
    first.intervention_repository.save(Intervention(
        intervention_id=promotion, store_id=store, kind=InterventionKind.PROMOTION,
        status=InterventionStatus.OBSERVING, trigger_ref="engineering-PG", expected_outcome="engineering",
        planned_start=ORIGIN - 3 * day, planned_end=ORIGIN + day, window_spec=ObservationWindowSpec(7, 7),
        created_by="engineering", created_at=ORIGIN - 5 * day,
        execution=ExecutionRecord("engineering-PG-exec", "engineering", ORIGIN - 3 * day, "executed", "cid"),
        observation_window=ObservationWindow(ORIGIN - 3 * day, 7, 7),
    ))
    return promotion


def test_two_PG_owners_reproduce_the_same_stage_c_judgement_from_actual_sources(owners):
    """Simulated outage and promotion on real PG owners; judgement on read only."""
    from dataclasses import replace

    _, (first, _second), readers, actors, (value, _) = owners
    promotion = _simulate_outage_and_promotion(first, value)
    day = timedelta(days=1)
    issue_id = value.issue_id
    assessments = tuple(reader.assess_current(principal=actor, issue_id=issue_id,
                                              correlation_id="engineering-PG-stage-c")
                        for reader, actor in zip(readers, actors, strict=True))
    assert assessments[0] == assessments[1]
    judged = {row.category: row for row in assessments[0].judgements}
    assert judged["Equipment Availability"].state == "supported"
    assert any(row.source_id == "engineering-PG-outage" and row.observed_start == ORIGIN - day
               + timedelta(hours=8) for row in judged["Equipment Availability"].evidence)
    assert judged["Promotion"].state == "supported"
    cited = next(row for row in judged["Promotion"].evidence if row.role == "supporting")
    assert (cited.source_id, cited.source_version) == (promotion, "engineering-PG-exec")
    assert judged["Seasonality"].state == judged["Competitor"].state == "unknown"
    retained = readers[0].capture(principal=actors[0], issue_id=issue_id, correlation_id="engineering-PG-capture")
    assert readers[1].assess_retained(principal=replace(actors[1]), evidence_id=retained.evidence_id,
                                      correlation_id="engineering-PG-retained") == assessments[0]


def test_store_ops_evidence_route_shows_the_readers_PG_stage_c_judgement(owners, monkeypatch):
    """Signed HTTP through the original Store Ops route and factory reader on PG."""
    from fastapi import FastAPI, Request
    from fastapi.testclient import TestClient

    from apps.api.app.routes.operator_modules.store_ops import create_operator_store_ops_router
    from apps.api.oday_api.security import dependencies
    from modules.opsboard.auth import AuthBoundaryConfig, AuthenticationBoundary
    from shared.api.errors import install_error_handlers
    from tests.security.test_feature_flag_admin_authorization import ISSUER, SIGNING_KEY, _headers

    _, (first, _second), readers, actors, (value, _) = owners
    promotion = _simulate_outage_and_promotion(first, value)
    tenant, store = value.tenant_id, value.store_id
    brand = first.store_repository.get_store(store).brand_id
    boundary = AuthenticationBoundary(AuthBoundaryConfig(
        issuer=ISSUER, audiences=frozenset({"unit-feature-api"}),
        signing_keys={SIGNING_KEY.kid: SIGNING_KEY}, principal_mappings={
            name: {"roles": ["operations_manager"], "scope": {
                "tenant_id": tenant, "store_ids": [store], "brand_ids": [brand_id],
                "region_ids": ["north"], "modules": ["operator_console"], "clearance": "confidential",
            }} for name, brand_id in (("engineering-PG-ops", brand), ("engineering-PG-other-brand", str(uuid4())))
        },
    ), audit_log=first.audit_log)
    monkeypatch.setattr(dependencies, "default_boundary", lambda: boundary)
    app = FastAPI()
    install_error_handlers(app)

    @app.middleware("http")
    async def correlation(request: Request, call_next):
        request.state.correlation_id = request.headers.get("x-correlation-id", "engineering-PG-cid")
        return await call_next(request)

    app.include_router(create_operator_store_ops_router(
        repository=first.store_ops_repository, store_repository=first.store_repository,
        forecastops_repository=first.forecastops_repository,
        diagnostic_evidence_reader_factory=first.diagnostic_evidence_reader,
        audit_log=first.audit_log, require_live_data=True,
    ), prefix="/api/v1")
    url = f"/api/v1/operator/store-ops/issues/{value.issue_id}/evidence"
    with TestClient(app, raise_server_exceptions=False) as client:
        response = client.get(url, headers=_headers("engineering-PG-ops", correlation_id="engineering-PG-route"))
        denied = client.get(url, headers=_headers("engineering-PG-other-brand",
                                                  correlation_id="engineering-PG-route-denied"))
    assert response.status_code == 200, response.text
    forecast = response.json()["forecast"]
    assert forecast["status"] == "recorded"
    root = forecast["data"]["rootCause"]
    direct = readers[1].assess_current(principal=actors[1], issue_id=value.issue_id,
                                       correlation_id="engineering-PG-direct")
    assert (root["state"], root["assessmentId"], root["sourceSha256"]) == (
        "assessed", direct.assessment_id, direct.source_sha256)
    assert root["causalEffectEstimated"] is False and root["accuracyValidated"] is False
    shown = {row["category"]: row for row in root["judgements"]}
    assert [row["category"] for row in root["judgements"]] == [row.category for row in direct.judgements]
    assert {category: row["state"] for category, row in shown.items()} == {
        row.category: row.state for row in direct.judgements}
    assert any(ref["sourceId"] == "engineering-PG-outage" and ref["recordedAt"]
               for ref in shown["Equipment Availability"]["evidence"])
    assert any((ref["role"], ref["sourceId"], ref["sourceVersion"]) == (
        "supporting", promotion, "engineering-PG-exec") for ref in shown["Promotion"]["evidence"])
    assert shown["Seasonality"]["state"] == "unknown" and shown["Seasonality"]["evidence"] == []
    # Judged on read only: the route retains no diagnostic evidence.
    assert first.engine.query_one(
        "SELECT COUNT(*) AS count FROM durable_documents WHERE collection = ?",
        (first.diagnostic_evidence_repository._collection(tenant),),
    )["count"] == 0
    assert denied.status_code == 404 and value.forecast_output_id not in denied.text
