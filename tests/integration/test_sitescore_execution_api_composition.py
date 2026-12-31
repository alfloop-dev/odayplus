"""Fresh execution ownership requires the actual durable PostgreSQL factory.

Historical report fixtures are saved directly; these tests never infer, admit
a model, grant a live role, or execute a business job. The live-marked cases
use a fresh migrated PostgreSQL database and the unmodified persistence factory.
"""

import json
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from uuid import UUID

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from apps.api.app.routes import operator
from apps.api.oday_api.main import create_app
from modules.listing.application.intake_score_delivery import ScoreDeliveryUnavailable
from modules.sitescore.application.score_execution import SiteScoreExecutionService
from modules.sitescore.domain.scoring import Interval, SiteScoreRecommendation, SiteScoreReport
from shared.infrastructure.persistence.factory import _durable_bundle, build_persistence
from shared.infrastructure.persistence.postgresql import PostgresEngine
from tests.intake_registry_fixture import MANAGER, TENANT
from tests.integration._authz import SITESCORE_HEADERS
from tests.integration.test_operator_canonical_wiring import _seed_candidate
from tests.integration.test_operator_intake_workflow_postgresql import (
    bridge_database as bridge_database,
)


def _capture_owner(monkeypatch):
    captured = []
    original = operator.create_operator_router

    def create_router(**kwargs):
        captured.append(kwargs["score_execution_service"])
        return original(**kwargs)

    monkeypatch.setattr(operator, "create_operator_router", create_router)
    return captured


def _unavailable_model_environment(monkeypatch):
    monkeypatch.setenv("ODP_REQUIRE_LIVE_DATA", "true")
    monkeypatch.delenv("MLFLOW_TRACKING_URI", raising=False)
    monkeypatch.delenv("ODP_E2E_MODE", raising=False)


def _historical_report():
    at = datetime(2026, 10, 13, tzinfo=UTC)
    return SiteScoreReport(
        sitescore_run_id="saved-synthetic-run", candidate_site_id="saved-synthetic-candidate",
        target_format_code="saved-format", recommendation=SiteScoreRecommendation.WAIT,
        m1=Interval(100, 200, 300), m3=Interval(200, 300, 400),
        m6=Interval(300, 400, 500), m12=Interval(400, 500, 600),
        payback_period=Interval(20, 25, 30), payback_p50_months=25,
        rent_reasonableness=0.8, cannibalization_risk=0.1, comparable_stores=4,
        key_positive_factors=(), key_negative_factors=(), confidence=0.9,
        model_version="saved-unavailable-model-v1", feature_version="saved-feature-v1",
        feature_snapshot_time=at, prediction_origin_time=at, scored_at=at,
    )


def _sqlite_business_rows(engine):
    return {
        table: engine.query(f"SELECT * FROM {table} ORDER BY 1")
        for table in ("durable_documents", "durable_jobs", "durable_outbox_events")
    }


SCORING = "/api/v1/operator/network-scoring"


def _assert_unverified_scoring_list(response, candidate, report):
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["source"] == "canonical"
    assert [row["id"] for row in body["candidates"]] == [candidate]
    assert body["candidates"][0]["currentAdmission"]["model"]["state"] == "unverified"
    assert [(card["reportId"], card["reportVersion"], card["modelVersion"]) for card in body["scorecards"]] == [
        (report.report_id, report.report_version, report.model_version)]
    assert body["scorecards"][0]["revenuePath"] == {
        key: getattr(report, key).to_dict() for key in ("m1", "m3", "m6", "m12")}
    return body


def _assert_board_commands_need_model(client, candidate, headers=None):
    """Batch and compare reach the service; only it can refuse a missing model."""
    for path in ("score", "compare"):
        refused = client.post(f"{SCORING}/{path}", headers=headers, json={"candidateIds": [candidate]})
        assert refused.status_code == 503, refused.text
        assert refused.json()["detail"]["code"] == "SITESCORE_CANONICAL_DEPENDENCY_UNAVAILABLE"
        assert "model_runtime" in refused.json()["detail"]["message"]
    reset = client.post(f"{SCORING}/reset", headers=headers)
    assert reset.status_code == 403, reset.text
    assert reset.json()["detail"]["code"] == "PRODUCTION_RESET_DENIED"


def test_flagged_sqlite_keeps_stored_history_and_health_without_fresh_execution_authority(monkeypatch, tmp_path):
    _unavailable_model_environment(monkeypatch)
    bundle = _durable_bundle(tmp_path / "composition.sqlite3")
    candidate = _seed_candidate(SimpleNamespace(listing=bundle.listing_repository_for_tenant), "tenant-a")
    reports = bundle._scoped_repository("sitescore_repository", "tenant-a")
    retained = reports.save_report(replace(_historical_report(), candidate_site_id=candidate))
    # Match the existing API composition probes. The flag is deliberately not
    # a canonical transaction authority; its actual engine remains SQLite.
    bundle.engine.is_production = True
    bundle = replace(bundle, mode="postgresql", assisted_intake_store=SimpleNamespace())
    captured = _capture_owner(monkeypatch)
    try:
        app = create_app(
            persistence=bundle,
            external_provider_validation=SimpleNamespace(ok=True, errors=(), mode="live"),
        )
        assert captured == [None]
        assert app.state.model_runtime is None
        assert app.state.production_model_capabilities["sitescore"]["available"] is False
        before = _sqlite_business_rows(bundle.engine)
        with TestClient(app, headers=SITESCORE_HEADERS) as client:
            assert client.get("/healthz").status_code == 200
            historical = client.get(f"/api/v1/sitescore/reports/{retained.candidate_site_id}")
            # A SQLite probe's flags cannot admit a production native reader.
            # The genuine PostgreSQL history tests retain exact HTTP 200
            # assertions, while this unsupported producer stays unavailable.
            assert historical.status_code == 503
            assert historical.json()["detail"] == "CANONICAL_REPORT_READ_BINDING_REQUIRED"
            context = client.get(
                f"/api/v1/operator/network-scoring/candidates/{retained.candidate_site_id}/execution-context",
                headers={"x-operator-role": "expansion-manager"},
            )
            assert context.status_code == 503
            assert "SITESCORE_EXECUTION_OWNER_UNAVAILABLE" in context.json()["detail"]["code"]
            command = client.post(
                f"/api/v1/operator/network-scoring/candidates/{retained.candidate_site_id}/score",
                headers={"x-operator-role": "expansion-manager", "Idempotency-Key": "no-canonical-owner"},
                json={"expectedReportId": retained.report_id, "expectedReportVersion": 1, "reason": "synthetic refusal"},
            )
            assert command.status_code == 503
            assert command.json()["detail"]["code"] == "SITESCORE_CANONICAL_DEPENDENCY_UNAVAILABLE"
            assert "model_runtime" in command.json()["detail"]["message"]
            operator_headers = {"x-operator-role": "expansion-manager"}
            _assert_unverified_scoring_list(client.get(SCORING, headers=operator_headers), candidate, retained)
            _assert_board_commands_need_model(client, candidate, operator_headers)
        assert _sqlite_business_rows(bundle.engine) == before
        assert reports.get_report(retained.report_id).to_dict() == retained.to_dict()
        assert [report.to_dict() for report in reports.history(retained.candidate_site_id)] == [retained.to_dict()]
    finally:
        bundle.engine.close()


def test_reset_in_e2e_composition_without_model_is_a_coded_503(monkeypatch, tmp_path):
    _unavailable_model_environment(monkeypatch)
    monkeypatch.setenv("ODP_E2E_MODE", "true")  # the only composition where reset passes its own guard
    bundle = _durable_bundle(tmp_path / "reset.sqlite3")
    _seed_candidate(SimpleNamespace(listing=bundle.listing_repository_for_tenant), "tenant-a")
    bundle.engine.is_production = True
    bundle = replace(bundle, mode="postgresql", assisted_intake_store=SimpleNamespace())
    try:
        app = create_app(persistence=bundle, external_provider_validation=SimpleNamespace(ok=True, errors=(), mode="live"))
        assert app.state.model_runtime is None
        before = _sqlite_business_rows(bundle.engine)
        with TestClient(app, headers=SITESCORE_HEADERS, raise_server_exceptions=False) as client:
            reset = client.post(f"{SCORING}/reset", headers={"x-operator-role": "expansion-manager"})
        assert reset.status_code == 503, reset.text
        assert reset.json()["detail"]["code"] == "SITESCORE_CANONICAL_DEPENDENCY_UNAVAILABLE"
        assert "model_runtime" in reset.json()["detail"]["message"]
        assert _sqlite_business_rows(bundle.engine) == before
    finally:
        bundle.engine.close()


@pytest.mark.parametrize(("fault", "code"), [
    ("listing_repository", "OPERATOR_CANONICAL_DEPENDENCY_UNAVAILABLE"),
    ("sitescore_repository", "OPERATOR_CANONICAL_DEPENDENCY_UNAVAILABLE"),
    ("report_conflict", "SITESCORE_CANONICAL_REPORT_CONFLICT"),
])
def test_scoring_list_without_model_still_refuses_unusable_sources(monkeypatch, tmp_path, fault, code):
    _unavailable_model_environment(monkeypatch)
    bundle = _durable_bundle(tmp_path / "sources.sqlite3")
    candidate = _seed_candidate(SimpleNamespace(listing=bundle.listing_repository_for_tenant), "tenant-a")
    reports = bundle._scoped_repository("sitescore_repository", "tenant-a")
    retained = reports.save_report(replace(_historical_report(), candidate_site_id=candidate))
    bundle.engine.is_production = True
    bundle = replace(bundle, mode="postgresql", assisted_intake_store=SimpleNamespace())
    original, missing = operator.create_operator_router, set()

    def create_router(**kwargs):
        for name in ("listing_repository", "sitescore_repository"):
            provider = kwargs[f"{name}_for_tenant"]
            kwargs[f"{name}_for_tenant"] = lambda tenant_id, name=name, provider=provider: (
                None if name in missing else provider(tenant_id))
        return original(**kwargs)

    monkeypatch.setattr(operator, "create_operator_router", create_router)
    try:
        app = create_app(persistence=bundle, external_provider_validation=SimpleNamespace(ok=True, errors=(), mode="live"))
        assert app.state.model_runtime is None
        operator_headers = {"x-operator-role": "expansion-manager"}
        with TestClient(app, headers=SITESCORE_HEADERS) as client:
            _assert_unverified_scoring_list(client.get(SCORING, headers=operator_headers), candidate, retained)
            before = _sqlite_business_rows(bundle.engine)
            missing.add(fault)
            if fault == "report_conflict":
                monkeypatch.setattr(type(reports), "list_latest", lambda _self: [retained, retained])
            refused = client.get(SCORING, headers=operator_headers)
        assert refused.status_code == 503, refused.text
        assert refused.json()["detail"]["code"] == code
        assert refused.json()["detail"].get("dependency") == (None if fault == "report_conflict" else fault)
        assert _sqlite_business_rows(bundle.engine) == before
    finally:
        bundle.engine.close()


@pytest.fixture
def canonical_bundle(intake_blank_db, monkeypatch):
    from shared.infrastructure.persistence.assisted_listing_intake import apply_upgrade_to_database
    from tests.integration.test_intake_registry_calendar_postgresql import _bundle, _upgrade

    _upgrade(intake_blank_db, "head")
    apply_upgrade_to_database(intake_blank_db.url())
    _unavailable_model_environment(monkeypatch)
    bundle = _bundle(intake_blank_db, monkeypatch)
    try:
        yield bundle
    finally:
        bundle.engine.close()


@pytest.mark.requires_live_env
def test_actual_postgresql_owner_is_wired_without_claiming_model_readiness(canonical_bundle, monkeypatch):
    captured = _capture_owner(monkeypatch)
    app = create_app(
        persistence=canonical_bundle,
        external_provider_validation=SimpleNamespace(ok=True, errors=(), mode="live"),
    )
    assert isinstance(canonical_bundle.engine, PostgresEngine)
    assert len(captured) == 1
    owner = captured[0]
    assert isinstance(owner, SiteScoreExecutionService)
    assert owner.repository.persistence is canonical_bundle
    assert owner.repository.engine is canonical_bundle.engine
    assert owner.repository.store._engine is canonical_bundle.engine
    assert owner.repository.queue._engine is canonical_bundle.engine
    assert owner.repository.outbox._engine is canonical_bundle.engine
    assert app.state.model_runtime is None
    assert app.state.production_model_capabilities["sitescore"]["available"] is False
    with TestClient(app) as client:
        assert client.get("/healthz").status_code == 200


@pytest.mark.requires_live_env
@pytest.mark.parametrize("foreign", ("assisted_intake_store", "job_queue", "outbox_repository"))
def test_actual_postgresql_foreign_engine_binding_still_refuses_app_composition(canonical_bundle, foreign):
    # Both bundles are genuine SQL repositories in this same fresh database.
    # A different pooled engine still cannot participate in the owner's atomic
    # transaction. Do not manufacture an _engine attribute or relabel a dialect.
    other = build_persistence(mode="postgresql")
    try:
        assert isinstance(other.engine, PostgresEngine)
        assert other.engine is not canonical_bundle.engine
        broken = replace(canonical_bundle, **{foreign: getattr(other, foreign)})
        with pytest.raises(ScoreDeliveryUnavailable, match="SITESCORE_TRANSACTION_BINDING_UNAVAILABLE"):
            create_app(
                persistence=broken,
                external_provider_validation=SimpleNamespace(ok=True, errors=(), mode="live"),
            )
    finally:
        other.engine.close()


READ_TENANTS = ("00000000-0000-0000-0000-000000000801", "00000000-0000-0000-0000-000000000802")
READ_ACTORS = ("00000000-0000-0000-0000-000000000811", "00000000-0000-0000-0000-000000000812")
READ_INTERVALS = {
    READ_TENANTS[0]: {"m1": Interval(100, 200, 300), "m3": Interval(200, 300, 400),
                      "m6": Interval(300, 400, 500), "m12": Interval(400, 500, 600)},
    READ_TENANTS[1]: {"m1": Interval(1100, 2200, 3300), "m3": Interval(4400, 5500, 6600),
                      "m6": Interval(7700, 8800, 9900), "m12": Interval(11000, 22000, 33000)},
}


def _assert_tenant_intervals(report_dto, tenant):
    # These are recorded synthetic fixture numbers, never model accuracy proof.
    for horizon, band in READ_INTERVALS[tenant].items():
        assert report_dto[horizon] == band.to_dict()
        other = READ_TENANTS[1] if tenant == READ_TENANTS[0] else READ_TENANTS[0]
        assert report_dto[horizon] != READ_INTERVALS[other][horizon].to_dict()


def _saved_sql_read_domain(bundle):
    records = []
    for tenant, actor in zip(READ_TENANTS, READ_ACTORS, strict=True):
        bundle.engine.execute("INSERT INTO core.tenants(tenant_id,tenant_name) VALUES(?,?)", (tenant, "isolated-read-composition"))
        bundle.engine.execute(
            "INSERT INTO identity.accounts(account_id,tenant_id,username,email,status,created_by) VALUES(?,?,?,?,'active','isolated-read-composition')",
            (actor, tenant, "read-" + actor, actor + "@example.invalid"),
        )
        bundle.engine.execute(
            "INSERT INTO identity.account_roles(account_id,role,granted_by) VALUES(?,'site_reviewer','isolated-read-composition')", (actor,),
        )
        bundle.engine.execute("INSERT INTO identity.account_scopes(account_id,modules) VALUES(?,?)", (actor, '["sitescore"]'))
        candidate = _seed_candidate(SimpleNamespace(listing=bundle.listing_repository_for_tenant), tenant)
        repository = bundle._scoped_repository("sitescore_repository", tenant)
        first = repository.save_report(replace(_historical_report(), candidate_site_id=candidate,
                                              model_version="saved-" + tenant, **READ_INTERVALS[tenant]))
        second = repository.save_report(replace(first, confidence=0.6))
        records.append((tenant, actor, candidate, first, second))
    return records


def _signed_sql_headers(bundle, monkeypatch):
    from apps.api.oday_api.security import dependencies
    from modules.opsboard.auth import (
        AuthBoundaryConfig,
        AuthenticationBoundary,
        SigningKey,
        encode_compact_jwt,
    )

    key = SigningKey(kid="isolated-report-read", algorithm="HS256", secret=b"isolated-synthetic-native-read-signing-key")
    boundary = AuthenticationBoundary(AuthBoundaryConfig(
        local_issuer="urn:odp:identity:local", local_audiences=frozenset({"isolated-read-composition"}),
        local_signing_keys={key.kid: key}, identity_store=bundle.identity_store, session_service=bundle.session_service,
    ), audit_log=bundle.audit_log)
    monkeypatch.setattr(dependencies, "_default_boundary", boundary)

    def headers(tenant, actor):
        session = bundle.session_service.create_session(account_id=UUID(actor), provider="local_password")
        now = datetime.now(UTC)
        token = encode_compact_jwt({"sub": actor, "sid": str(session.session_id), "tenant_id": tenant,
            "iss": "urn:odp:identity:local", "aud": "isolated-read-composition", "iat": now.timestamp(),
            "exp": (now + timedelta(minutes=20)).timestamp()}, key)
        return {"Authorization": "Bearer " + token}
    return headers


def _pg_business_rows(bundle):
    # Score events are saved to durable_outbox_events; workflow.outbox_events is the native graph's.
    return {table: bundle.engine.query(f"SELECT * FROM {table} ORDER BY 1")
            for table in ("durable_documents", "durable_jobs", "durable_outbox_events", "workflow.jobs", "workflow.outbox_events")}


@pytest.mark.requires_live_env
def test_saved_report_history_without_model_uses_actual_sql_tenant_and_native_only_scope(canonical_bundle, monkeypatch):
    records = _saved_sql_read_domain(canonical_bundle)
    app = create_app(persistence=canonical_bundle, external_provider_validation=SimpleNamespace(ok=True, errors=(), mode="live"))
    headers = _signed_sql_headers(canonical_bundle, monkeypatch)
    signed = [headers(tenant, actor) for tenant, actor, *_ in records]
    before = _pg_business_rows(canonical_bundle)
    with TestClient(app) as client:
        assert client.get("/healthz").status_code == 200
        for (tenant, _actor, candidate, first, latest), authorization in zip(records, signed, strict=True):
            listed = client.get("/api/v1/sitescore/reports", headers=authorization)
            assert listed.status_code == 200, listed.text
            assert listed.json() == {"items": [latest.to_summary_dict()], "count": 1}
            _assert_tenant_intervals(listed.json()["items"][0], tenant)
            history = client.get(f"/api/v1/sitescore/reports/{candidate}", headers=authorization)
            assert history.status_code == 200, history.text
            assert history.json() == {"latest": latest.to_dict(), "versions": [first.to_dict(), latest.to_dict()], "version_count": 2}
            _assert_tenant_intervals(history.json()["latest"], tenant)
            for recorded in history.json()["versions"]:
                _assert_tenant_intervals(recorded, tenant)
            # Native-only scope does not grant the Operator module.
            assert client.get("/api/v1/operator/network-reviews", headers=authorization).status_code == 403
            native = client.post("/api/v1/sitescore/score-jobs", headers=authorization, json={"features": []})
            assert native.status_code == 503, native.text
            assert native.json()["detail"]["code"] == "SITESCORE_PRODUCTION_BINDING_REQUIRED"
        assert client.get("/api/v1/sitescore/reports").status_code == 401
        tenant, actor, candidate, *_ = records[0]
        for field, value in (("modules", '["operator_console"]'), ("assigned_area_ids", '["foreign-area"]'), ("clearance", "INTERNAL")):
            canonical_bundle.engine.execute(f"UPDATE identity.account_scopes SET {field}=? WHERE account_id=?", (value, actor))
            denied = client.get(f"/api/v1/sitescore/reports/{candidate}", headers=signed[0])
            assert denied.status_code == 403, denied.text
            assert "versions" not in denied.json()
            canonical_bundle.engine.execute(f"UPDATE identity.account_scopes SET {field}=? WHERE account_id=?", ('["sitescore"]' if field == "modules" else '[]' if field == "assigned_area_ids" else "CONFIDENTIAL", actor))
        foreign = client.get(f"/api/v1/sitescore/reports/{candidate}", headers={**signed[0], "x-tenant-id": READ_TENANTS[1]})
        assert foreign.status_code == 403
        missing = client.get("/api/v1/sitescore/reports/no-such-candidate", headers=signed[0])
        assert missing.status_code == 404
    assert app.state.model_runtime is None
    assert app.state.production_model_capabilities["sitescore"]["available"] is False
    assert _pg_business_rows(canonical_bundle) == before


@pytest.mark.requires_live_env
def test_operator_scoring_list_without_model_reads_own_tenant_and_refuses_commands(canonical_bundle, monkeypatch):
    records = _saved_sql_read_domain(canonical_bundle)
    for _tenant, actor, *_ in records:
        canonical_bundle.engine.execute(
            "INSERT INTO identity.account_roles(account_id,role,granted_by) VALUES(?,'expansion_manager','isolated-read-composition')", (actor,))
        canonical_bundle.engine.execute("UPDATE identity.account_scopes SET modules=? WHERE account_id=?",
                                        ('["sitescore","operator_console"]', actor))
    app = create_app(persistence=canonical_bundle, external_provider_validation=SimpleNamespace(ok=True, errors=(), mode="live"))
    assert app.state.model_runtime is None
    headers = _signed_sql_headers(canonical_bundle, monkeypatch)
    signed = [headers(tenant, actor) for tenant, actor, *_ in records]
    before = _pg_business_rows(canonical_bundle)
    with TestClient(app) as client:
        for (tenant, _actor, candidate, _first, latest), authorization in zip(records, signed, strict=True):
            body = _assert_unverified_scoring_list(client.get(SCORING, headers=authorization), candidate, latest)
            _assert_tenant_intervals(body["scorecards"][0]["revenuePath"], tenant)
        tenant, actor, candidate, _first, latest = records[0]
        assert client.get(SCORING).status_code == 401
        # The signed tenant decides the read; a foreign header cannot switch it.
        _assert_unverified_scoring_list(
            client.get(SCORING, headers={**signed[0], "x-tenant-id": READ_TENANTS[1]}), candidate, latest)
        # These saved reports have no scoring job behind them, so a single score is
        # refused for its parent, not its model. The succeeded-job case follows below.
        _assert_board_commands_need_model(client, candidate, signed[0])
        canonical_bundle.engine.execute("UPDATE identity.account_scopes SET modules=? WHERE account_id=?", ('["sitescore"]', actor))
        assert client.get(SCORING, headers=signed[0]).status_code == 403
    assert _pg_business_rows(canonical_bundle) == before


@pytest.fixture
def scored_without_model(bridge_database, monkeypatch):
    """One really SUCCEEDED score job, then the formal app composed with no model.

    The recording runtime only writes that history; it never reaches the app.
    """
    from modules.sitescore.application.intake_score_worker import handle_intake_score
    from modules.sitescore.tests.test_sitescore_production_runtime import RecordingRuntime
    from tests.integration.test_intake_registry_calendar_postgresql import _bundle
    from tests.integration.test_intake_score_delivery_postgresql import (
        _approved_score,
        _claim,
        _physical,
    )
    from tests.integration.test_operator_intake_promotion_postgresql import _promotion_client

    _unavailable_model_environment(monkeypatch)
    # Non-secret local material and mechanism policy; the host environment must not decide the refusal.
    monkeypatch.setenv("ODP_INTAKE_SCORE_ATTEMPT_SIGNING_KEY", "synthetic-local-composition-signing-key-20261231")
    monkeypatch.setenv("ODP_INTAKE_SCORE_RETRY_POLICY_JSON", json.dumps({
        "policy_id": "synthetic-local-composition-retry-v1", "version": 1, "max_attempts": 1, "backoff_seconds": []}))
    bundle = _bundle(bridge_database, monkeypatch)
    try:
        _, _, promotion = _approved_score(bridge_database, bundle, _promotion_client(bundle))
        runtime = RecordingRuntime()
        handle_intake_score(_claim(bundle, promotion["site_score_job_id"]), bundle, model_runtime=runtime)
        assert _physical(bridge_database, promotion["site_score_job_id"])["status"] == "SUCCEEDED"
        bundle.assisted_intake_store.refresh(TENANT)
        bundle.engine.execute("INSERT INTO identity.account_roles(account_id,role,granted_by) "
                              "VALUES(?,'expansion_manager','isolated-read-composition')", (MANAGER,))
        bundle.engine.execute("UPDATE identity.account_scopes SET modules=? WHERE account_id=?",
                              ('["sitescore","operator_console"]', MANAGER))
        yield bundle, promotion["candidate_site_id"], runtime
    finally:
        bundle.engine.close()


@pytest.mark.requires_live_env
def test_single_score_without_model_is_refused_at_the_model_check_with_zero_writes(scored_without_model, monkeypatch):
    from models.shared_ml.production_runtime import ProductionModelApprovalError
    from tests.integration.test_sitescore_execution_postgresql import SyntheticModelAuthority

    bundle, candidate, runtime = scored_without_model
    captured = _capture_owner(monkeypatch)
    app = create_app(persistence=bundle, external_provider_validation=SimpleNamespace(ok=True, errors=(), mode="live"))
    assert app.state.model_runtime is None
    assert bundle.current_model_admission is None
    owner = captured[0].repository
    assert owner.model_admission.runtime is None
    headers = _signed_sql_headers(bundle, monkeypatch)(TENANT, MANAGER)
    report = bundle._scoped_repository("sitescore_repository", TENANT).latest(candidate)

    def board(client):
        body = _assert_unverified_scoring_list(client.get(SCORING, headers=headers), candidate, report)
        for row in body["candidates"]:  # each read stamps its own observation time
            assert row["currentAdmission"].pop("checkedAt")
        return body

    with TestClient(app) as client:
        context = client.get(f"{SCORING}/candidates/{candidate}/execution-context", headers=headers)
        assert context.status_code == 200, context.text
        context = context.json()
        shown, before = board(client), _pg_business_rows(bundle)

        def score():
            return client.post(
                f"{SCORING}/candidates/{candidate}/score", headers={**headers, "Idempotency-Key": "fresh-no-model"},
                json={"expectedReportId": context["reportId"], "expectedReportVersion": context["reportVersion"],
                      "expectedJobVersion": context["jobVersion"], "reason": "synthetic refusal"})

        def refused_unchanged(code):
            refused = score()
            assert refused.status_code == 503, refused.text
            assert refused.json()["detail"] == {"code": code}
            assert _pg_business_rows(bundle) == before

        # The factory always supplies the admission port, so a missing model is refused by
        # its registry reader rather than as SITESCORE_CURRENT_MODEL_UNVERIFIED (no port).
        refused_unchanged("PRODUCTION_MODEL_REGISTRY_UNAVAILABLE")
        _assert_board_commands_need_model(client, candidate, headers)
        assert _pg_business_rows(bundle) == before
        assert board(client) == shown

        # Controls: the identical request, changing only the model side. A reader with no
        # approval moves the refusal on, so the absent runtime alone caused the first one.
        def unapproved(**_kwargs):
            raise ProductionModelApprovalError("synthetic-reader-without-approval")

        with monkeypatch.context() as reader:
            reader.setattr(owner.model_admission, "runtime", SimpleNamespace(
                model_names={"sitescore": "sitescore"}, read_admission=unapproved))
            refused_unchanged("PRODUCTION_MODEL_NOT_APPROVED")
        with monkeypatch.context() as approval:
            approval.setattr(owner, "model_admission", SyntheticModelAuthority(bundle, runtime))
            accepted = score()
        assert accepted.status_code == 202, accepted.text
        assert accepted.json()["executionRequest"]["status"] == "QUEUED"
        after = _pg_business_rows(bundle)
        added = {table: len(after[table]) - len(before[table]) for table in before}
        assert added["workflow.jobs"] == 1, added
        # The compared tables are the ones an accepted request really writes.
        assert all(added[table] > 0 for table in ("durable_documents", "durable_jobs", "durable_outbox_events")), added
        assert len(runtime.calls) == 1  # only the saved history was ever inferred


@pytest.mark.requires_live_env
def test_actual_postgresql_poc_mode_keeps_scoped_read_and_refuses_native_inline_fresh(canonical_bundle, monkeypatch):
    from apps.api.app.routes.sitescore import create_sitescore_router

    records = _saved_sql_read_domain(canonical_bundle)
    monkeypatch.setenv("ODP_REQUIRE_LIVE_DATA", "false")
    monkeypatch.setenv("ODP_PRODUCT_MODE", "poc")
    monkeypatch.setenv("ODAY_ENV", "test")
    # Bind the actual router directly: whole-app POC setup additionally requires
    # a configured Learning Hub registry. This control reads saved SQL reports
    # and must not seed or override any current model to satisfy that setup.
    app = FastAPI()
    app.include_router(create_sitescore_router(
        repository=canonical_bundle.sitescore_repository,
        sitescore_repository_for_tenant=lambda tenant: canonical_bundle._scoped_repository("sitescore_repository", tenant),
        review_service_resolver=canonical_bundle.network_review_resolver(),
        audit_log=canonical_bundle.audit_log, runtime_mode="poc",
    ), prefix="/api/v1")
    headers = _signed_sql_headers(canonical_bundle, monkeypatch)
    signed = [headers(tenant, actor) for tenant, actor, *_ in records]
    before = _pg_business_rows(canonical_bundle)
    with TestClient(app) as client:
        for (tenant, _, candidate, first, latest), authorization in zip(records, signed, strict=True):
            listed = client.get("/api/v1/sitescore/reports", headers=authorization)
            assert listed.status_code == 200, listed.text
            assert listed.json() == {"items": [latest.to_summary_dict()], "count": 1}
            _assert_tenant_intervals(listed.json()["items"][0], tenant)
            history = client.get(f"/api/v1/sitescore/reports/{candidate}", headers=authorization)
            assert history.status_code == 200, history.text
            assert history.json() == {"latest": latest.to_dict(), "versions": [first.to_dict(), latest.to_dict()], "version_count": 2}
            _assert_tenant_intervals(history.json()["latest"], tenant)
            for recorded in history.json()["versions"]:
                _assert_tenant_intervals(recorded, tenant)
            for path in ("/api/v1/sitescore/reports", "/api/v1/sitescore/score-jobs"):
                fresh = client.post(path, headers=authorization, json={"features": []})
                assert fresh.status_code == 503, fresh.text
                assert fresh.json()["detail"]["code"] == "SITESCORE_EXECUTION_CONTEXT_REQUIRED"
        assert client.get("/api/v1/sitescore/reports", headers={**signed[0], "x-tenant-id": READ_TENANTS[1]}).status_code == 403
    assert _pg_business_rows(canonical_bundle) == before


@pytest.mark.requires_live_env
def test_foreign_sql_report_reader_with_coincident_candidate_id_is_unavailable(canonical_bundle, monkeypatch):
    records = _saved_sql_read_domain(canonical_bundle)
    other = build_persistence(mode="postgresql")
    try:
        tenant, actor, candidate, *_ = records[0]
        injected = other._scoped_repository("sitescore_repository", tenant)
        app = create_app(persistence=canonical_bundle, sitescore_repository=injected,
                         external_provider_validation=SimpleNamespace(ok=True, errors=(), mode="live"))
        headers = _signed_sql_headers(canonical_bundle, monkeypatch)(tenant, actor)
        before = _pg_business_rows(canonical_bundle)
        with TestClient(app) as client:
            for path in ("/api/v1/sitescore/reports", f"/api/v1/sitescore/reports/{candidate}"):
                response = client.get(path, headers=headers)
                assert response.status_code == 503, response.text
                assert "items" not in response.json() and "versions" not in response.json()
        assert _pg_business_rows(canonical_bundle) == before
    finally:
        other.engine.close()


@pytest.mark.requires_live_env
@pytest.mark.parametrize("binding", ("missing", "disabled"))
def test_missing_or_disabled_native_read_binding_is_not_an_empty_ready_module(canonical_bundle, monkeypatch, binding):
    from apps.api.app.routes.sitescore import create_sitescore_router

    records = _saved_sql_read_domain(canonical_bundle)
    app = create_app(persistence=canonical_bundle, external_provider_validation=SimpleNamespace(ok=True, errors=(), mode="live"))
    app.include_router(create_sitescore_router(
        repository=canonical_bundle.sitescore_repository if binding == "missing" else None,
        audit_log=canonical_bundle.audit_log, runtime_mode="production",
        sitescore_repository_for_tenant=(lambda tenant: canonical_bundle._scoped_repository("sitescore_repository", tenant)) if binding == "disabled" else None,
        review_service_resolver=canonical_bundle.network_review_resolver(),
    ), prefix="/isolated")
    tenant, actor, candidate, *_ = records[0]
    headers = _signed_sql_headers(canonical_bundle, monkeypatch)(tenant, actor)
    before = _pg_business_rows(canonical_bundle)
    with TestClient(app) as client:
        for path in ("/isolated/sitescore/reports", f"/isolated/sitescore/reports/{candidate}"):
            response = client.get(path, headers=headers)
            assert response.status_code == 503, response.text
            assert "items" not in response.json() and "versions" not in response.json()
    assert _pg_business_rows(canonical_bundle) == before


@pytest.mark.requires_live_env
@pytest.mark.parametrize("fault", ("model", "candidate_key"))
def test_retained_report_unknown_identity_does_not_release_numeric_rows(canonical_bundle, monkeypatch, fault):
    tenant, actor, candidate, _, latest = _saved_sql_read_domain(canonical_bundle)[0]
    repository = canonical_bundle._scoped_repository("sitescore_repository", tenant)
    if fault == "model":
        malformed = repository.save_report(replace(latest, model_version=""))
        assert malformed.report_version == 3
        expected = "CANONICAL_RETAINED_REPORT_IDENTITY_UNAVAILABLE"
    else:
        listing = canonical_bundle.listing_repository_for_tenant(tenant)
        actual = listing._store.get(listing._CANDIDATES, candidate)
        candidate = "misbound-synthetic-candidate-key"
        listing._store.put(listing._CANDIDATES, candidate, actual)
        repository.save_report(replace(latest, candidate_site_id=candidate))
        expected = "CANONICAL_REPORT_READ_BINDING_REQUIRED"
    app = create_app(persistence=canonical_bundle, external_provider_validation=SimpleNamespace(ok=True, errors=(), mode="live"))
    headers = _signed_sql_headers(canonical_bundle, monkeypatch)(tenant, actor)
    before = _pg_business_rows(canonical_bundle)
    with TestClient(app) as client:
        for path in ("/api/v1/sitescore/reports", f"/api/v1/sitescore/reports/{candidate}"):
            response = client.get(path, headers=headers)
            assert response.status_code == 503, response.text
            assert response.json()["detail"] == expected
            assert "items" not in response.json() and "versions" not in response.json()
    assert _pg_business_rows(canonical_bundle) == before


@pytest.mark.requires_live_env
def test_saved_wired_report_exposes_v3_feasibility_economics_via_sitescore_get_endpoints(canonical_bundle, monkeypatch):
    tenant, actor, candidate, _, _ = _saved_sql_read_domain(canonical_bundle)[0]
    repository = canonical_bundle._scoped_repository("sitescore_repository", tenant)
    legacy = repository.latest(candidate)
    wired = repository.save_report(
        replace(
            legacy,
            feasibility_assessment={
                "contract_id": "odayplus.physical-feasibility.v1",
                "contract_version": "1.0.0",
                "document_id": "feas-doc-api-1",
                "site_id": candidate,
                "decision": {"recommendation": "FEASIBLE", "reasons": []},
                "metadata": {
                    "policy_version": "physical-feasibility-gate-v3",
                    "approved_survey_ids": ["survey-api-1"],
                    "binding_recommendation_allowed": True,
                    "source_market_context_id": "ctx-api-1",
                    "source_market_context_sha256": "a" * 64,
                },
            },
            economics_assessment={
                "contract_id": "odayplus.site-economics.v1",
                "contract_version": "1.0.0",
                "engine_version": "site-economics-simulator-v1.2.0",
                "document_id": "econ-doc-api-1",
                "status": "available",
                "format_code": "ODAY_G2",
                "format_version": "2.0.0-engineering",
                "assumption_version": "ODAY_G2@2.0.0-engineering:synthetic",
                "decision": {"recommendation": "GO", "reasons": ["positive_npv"], "risk_flags": []},
                "metrics": {
                    "levered_npv": 1_250_000.0,
                    "unlevered_npv": 950_000.0,
                    "levered_irr": 0.24,
                    "simple_payback": {"payback_months": 24.5, "is_censored": False},
                    "average_monthly_ebitda": 120_000.0,
                    "total_initial_cash_outlay": 2_900_000.0,
                },
            },
            sitescore_v3_assessment={
                "contract_id": "odayplus.sitescore-v3.v1",
                "contract_version": "1.0.0",
                "document_id": "v3-doc-api-1",
                "manifest_id": "mf-api-1",
                "source_market_context_sha256": "a" * 64,
                "assessment": {
                    "availability": "AVAILABLE",
                    "readiness": "READY",
                    "decision": "GO",
                    "components": {
                        "demand_score": 0.8,
                        "format_score": 0.9,
                        "ramp_score": 0.85,
                        "cannibalization_score": 0.1,
                        "economics_score": 0.95,
                        "policy_score": 1.0,
                    },
                    "reasons": [],
                },
            },
            decision_provenance={
                "tenant_id": tenant,
                "manifest_id": "mf-api-1",
                "market_context_sha256": "a" * 64,
                "approved_survey_ids": ["survey-api-1"],
                "assumption_version": "ODAY_G2@2.0.0-engineering:synthetic",
            },
            missing_data_reasons=(),
        )
    )
    app = create_app(persistence=canonical_bundle, external_provider_validation=SimpleNamespace(ok=True, errors=(), mode="live"))
    headers = _signed_sql_headers(canonical_bundle, monkeypatch)(tenant, actor)
    with TestClient(app) as client:
        listed = client.get("/api/v1/sitescore/reports", headers=headers)
        assert listed.status_code == 200, listed.text
        item = listed.json()["items"][0]
        assert item["sitescoreV3"]["decision"] == "GO"
        assert item["feasibility"]["recommendation"] == "FEASIBLE"
        assert item["economics"]["status"] == "available"
        assert item["decisionProvenance"]["manifest_id"] == "mf-api-1"
        assert item["missingDataReasons"] == []

        history = client.get(f"/api/v1/sitescore/reports/{candidate}", headers=headers)
        assert history.status_code == 200, history.text
        versions = history.json()["versions"]
        assert len(versions) == 3
        assert "sitescore_v3_assessment" not in versions[0]
        assert versions[-1] == wired.to_dict()
        assert versions[-1]["sitescore_v3_assessment"]["document_id"] == "v3-doc-api-1"
        assert versions[-1]["economics_assessment"]["metrics"]["levered_npv"] == 1_250_000.0
        assert versions[-1]["feasibility_assessment"]["metadata"]["approved_survey_ids"] == ["survey-api-1"]


def test_build_persistence_shares_env_wired_facade_and_format_registry(tmp_path, monkeypatch):
    import json

    from apps.api.oday_api.main import create_app
    from shared.infrastructure.persistence.factory import (
        MARKET_DATA_DOCUMENTS_PATH_ENV,
        TARGET_FORMAT_REGISTRY_PATH_ENV,
        build_persistence,
    )
    from tests.site_economics_fixtures import synthetic_g2_format

    # Unconfigured env leaves market_data_facade None (preserves fail-closed readiness gate).
    monkeypatch.delenv(MARKET_DATA_DOCUMENTS_PATH_ENV, raising=False)
    monkeypatch.delenv(TARGET_FORMAT_REGISTRY_PATH_ENV, raising=False)
    unconfigured = build_persistence(mode="memory")
    assert unconfigured.market_data_facade is None
    assert unconfigured.target_format_registry is None

    # Configured env wires shared MarketDataFacade and TargetFormatRegistry through build_persistence.
    docs_dir = tmp_path / "market_data"
    docs_dir.mkdir()
    formats_path = tmp_path / "formats.json"
    formats_path.write_text(
        json.dumps([synthetic_g2_format().to_dict()]),
        encoding="utf-8",
    )
    monkeypatch.setenv(MARKET_DATA_DOCUMENTS_PATH_ENV, str(docs_dir))
    monkeypatch.setenv(TARGET_FORMAT_REGISTRY_PATH_ENV, str(formats_path))
    monkeypatch.delenv("ODP_REQUIRE_LIVE_DATA", raising=False)

    bundle = build_persistence(mode="durable", db_path=tmp_path / "env-wired.sqlite3")
    try:
        assert bundle.market_data_facade is not None
        assert bundle.market_data_facade.auth_engine.audit_log is bundle.audit_log
        assert bundle.target_format_registry is not None
        assert bundle.format_registry().get("ODAY_G2").format_version == "2.0.0-engineering"

        app = create_app(
            persistence=bundle,
            external_provider_validation=SimpleNamespace(ok=True, errors=(), mode="live"),
        )
        assert app.state.market_intelligence_service is not None
        assert app.state.market_intelligence_service.repository.facade is bundle.market_data_facade
    finally:
        bundle.engine.close()


@pytest.mark.parametrize("file_order", ["original_first", "rerelease_first"])
def test_file_backed_market_documents_reject_conflicting_duplicate_ids_in_any_order(tmp_path, file_order):
    """File order never chooses between two releases sharing contract and document ID."""
    import json
    from copy import deepcopy

    from modules.external_data.infrastructure.data_platform_client import (
        DataPlatformClient,
        DataPlatformValidationError,
    )
    from shared.infrastructure.persistence.factory import _FileBackedDataPlatformTransport
    from tests.integration.test_sitescore_execution_postgresql import _released_market_context_doc

    site, tenant = "site-duplicate-release", "tenant-duplicate-release"
    original = _released_market_context_doc(site, tenant, manifest_id="mf-duplicate")
    rereleased = deepcopy(original)
    rereleased["generated_at"] = "2026-12-22T00:00:00Z"
    rereleased["contexts"][0]["identity"]["metadata"]["zoning"] = "residential_only"
    assert rereleased["document_id"] == original["document_id"]
    first, second = (original, rereleased) if file_order == "original_first" else (rereleased, original)

    identical = tmp_path / "identical"
    identical.mkdir()
    (identical / "a.json").write_text(json.dumps(original), encoding="utf-8")
    (identical / "b.json").write_text(json.dumps({"documents": [original]}), encoding="utf-8")
    same = DataPlatformClient(transport=_FileBackedDataPlatformTransport(identical))
    assert same.get_site_market_context_document(site_id=site, tenant_id=tenant).document_id == original["document_id"]

    conflicting = tmp_path / "conflicting"
    conflicting.mkdir()
    (conflicting / "a.json").write_text(json.dumps(first), encoding="utf-8")
    (conflicting / "b.json").write_text(json.dumps(second), encoding="utf-8")
    client = DataPlatformClient(transport=_FileBackedDataPlatformTransport(conflicting))
    for lookup in ({"site_id": site, "tenant_id": tenant}, {"document_id": original["document_id"]}):
        with pytest.raises(DataPlatformValidationError) as denied:
            client.get_site_market_context_document(**lookup)
        assert "document:ambiguous_target" in denied.value.details["integrity_violations"]
