from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import Mock

import pytest
from fastapi import HTTPException, Response
from fastapi.testclient import TestClient
from starlette.requests import Request

from apps.api.app.routes.operator import _live_operator_request_context
from apps.api.oday_api.main import create_app
from apps.api.oday_api.security.dependencies import (
    OPERATOR_CONSOLE_RESOURCE,
    require_operator_permission,
)
from modules.external_data.application.market_data_facade import (
    CUTOVER_MODE_LEGACY_ONLY,
    FACADE_MODE_ENV,
)
from modules.forecastops.domain.forecasting import Alert, AlertLevel
from modules.listing.domain.models import ListingDedupKey
from modules.opsboard.application.operator_live_repository import (
    OperatorLiveRepository,
    OperatorSectionAvailability,
    OperatorTenantScopeRequiredError,
)
from modules.opsboard.application.operator_state import OperatorStateService
from shared.audit import AuditEvent
from shared.auth import Action, Role
from shared.domain import AddressLocation, Brand, Listing, Store, Tenant, Transaction
from shared.infrastructure.persistence.factory import _durable_bundle, _memory_bundle


def _alert(alert_id: str = "alert-live-1") -> Alert:
    return Alert(
        alert_id=alert_id,
        tenant_id="tenant-live-1",
        store_id="store-live-1",
        alert_level=AlertLevel.RED,
        alert_reason_code="REVENUE_DROP",
        evidence_json={"snapshot_id": "snapshot-live-1"},
        opened_at=datetime(2026, 7, 24, 8, 0, tzinfo=UTC),
        policy_id="four-light-policy",
        policy_version="four-light-policy-v1",
    )


def _route_for(app: Any, target_path: str) -> Any:
    def walk(router: Any, prefix: str = "") -> Any:
        for route in getattr(router, "routes", []):
            path = getattr(route, "path", "")
            if path and f"{prefix}{path}" == target_path:
                return route
            nested = getattr(route, "original_router", None)
            if nested is None:
                continue
            context = getattr(route, "include_context", None)
            nested_prefix = getattr(context, "prefix", "") or ""
            matched = walk(nested, f"{prefix}{nested_prefix}")
            if matched is not None:
                return matched
        return None

    route = walk(app)
    assert route is not None, f"route not found: {target_path}"
    return route


def test_empty_live_repository_is_ready_without_seed_rows() -> None:
    bundle = replace(_memory_bundle(), mode="postgresql")
    repository = OperatorLiveRepository(bundle)
    service = OperatorStateService(
        require_live_data=True,
        persistence_mode="postgresql",
        provider_mode="live",
        live_repository=repository,
    )

    envelope = service.get_today(
        role_id="ops-lead",
        tenant_id="tenant-live-1",
    )

    assert envelope["meta"]["dataMode"] == "degraded"
    assert envelope["meta"]["source"] == "operator-shell-production"
    assert envelope["meta"]["dataOrigin"]["kind"] == "degraded"
    assert envelope["meta"]["dataOrigin"]["complete"] is False
    assert envelope["meta"]["liveReadiness"]["ready"] is True
    assert envelope["meta"]["liveReadiness"]["complete"] is False
    assert (
        envelope["meta"]["liveReadiness"]["reasonCode"]
        == "OPERATOR_LIVE_REPOSITORY_DEGRADED"
    )
    assert envelope["meta"]["sections"]["stores"]["state"] == "available"
    assert envelope["meta"]["sections"]["stores"]["recordCount"] == 0
    assert envelope["meta"]["sections"]["listings"]["state"] == "unavailable"
    assert envelope["meta"]["sections"]["listings"]["recordCount"] is None
    assert envelope["meta"]["sections"]["riskRows"]["state"] == "available"
    assert envelope["meta"]["sections"]["riskRows"]["recordCount"] == 0
    assert envelope["workQueue"] == []
    assert envelope["approvals"] == []
    kpis = {item["label"]: item["value"] for item in envelope["kpis"]}
    assert kpis["高風險未指派"] is None
    assert kpis["待我核准"] is None
    assert envelope["meta"]["recordCounts"]["successfulTransactionNet"] == 0.0


def test_live_repository_projects_persisted_rows_and_real_kpis() -> None:
    bundle = replace(_memory_bundle(), mode="postgresql")
    bundle.store_repository.save_store(
        Store(
            store_id="store-live-1",
            tenant_id="tenant-live-1",
            brand_id="brand-live-1",
            store_name="Live Store",
            store_status="open",
        )
    )
    bundle.transaction_repository.save_transaction(
        Transaction(
            transaction_id="txn-live-1",
            store_id="store-live-1",
            net_amount=180.5,
            transaction_status="succeeded",
            source_system="pos-live",
        )
    )
    bundle.forecastops_repository.save_alert(_alert())
    bundle.audit_log.record(
        AuditEvent(
            event_type="forecast.alert.opened",
            actor="forecast-worker",
            action="open",
            resource="forecast-alert/alert-live-1",
            outcome="accepted",
            correlation_id="corr-live-1",
            metadata={"tenant_id": "tenant-live-1"},
        )
    )

    service = OperatorStateService(
        require_live_data=True,
        persistence_mode="postgresql",
        provider_mode="live",
        live_repository=OperatorLiveRepository(bundle),
    )
    envelope = service.get_today(
        role_id="ops-lead",
        tenant_id="tenant-live-1",
    )

    assert [item["id"] for item in envelope["workQueue"]] == ["alert-live-1"]
    assert envelope["notifications"][0]["id"] == "notification-alert-live-1"
    assert envelope["auditFeed"][0]["correlationId"] == "corr-live-1"
    kpis = {item["label"]: item["value"] for item in envelope["kpis"]}
    assert kpis["已逾期 Issue"] is None
    assert envelope["meta"]["recordCounts"]["stores"] == 1
    assert envelope["meta"]["recordCounts"]["successfulTransactionNet"] == 180.50
    assert envelope["meta"]["recordCounts"]["transactions"] == 1
    assert envelope["meta"]["source"] == "operator-shell-production"


@pytest.mark.parametrize(
    "level,reason,evidence",
    [
        (AlertLevel.GREEN, "within_expected_band", {}),
        (AlertLevel.UNKNOWN, "missing_data", {}),
        (AlertLevel.RED, "missing_denominator", {"observation_status": "unknown"}),
    ],
)
def test_non_actionable_outcomes_never_reach_active_operator_views(level, reason, evidence) -> None:
    """Retain scoring outcomes without inventing work, risk or notifications."""
    bundle = replace(_memory_bundle(), mode="postgresql")
    bundle.store_repository.save_store(
        Store(
            store_id="store-live-1",
            tenant_id="tenant-live-1",
            brand_id="brand-live-1",
            store_name="Live Store",
            store_status="open",
        )
    )
    bundle.forecastops_repository.save_alert(_alert())
    bundle.forecastops_repository.save_alert(
        replace(
            _alert("alert-green-1"),
            alert_level=level,
            alert_reason_code=reason,
            evidence_json=evidence,
        )
    )
    repository = OperatorLiveRepository(bundle)
    service = OperatorStateService(
        require_live_data=True,
        persistence_mode="postgresql",
        provider_mode="live",
        live_repository=repository,
    )

    envelope = service.get_today(role_id="ops-lead", tenant_id="tenant-live-1")

    assert [item["id"] for item in envelope["workQueue"]] == ["alert-live-1"]
    assert [item["id"] for item in envelope["notifications"]] == [
        "notification-alert-live-1"
    ]
    assert [item["id"] for item in envelope["today"]["riskRows"]] == [
        "risk-alert-live-1"
    ]
    task_ids = [
        record["taskId"]
        for record in repository.load_state(tenant_id="tenant-live-1")[
            "taskCenterRecords"
        ]["records"]
    ]
    assert "forecastops.alert:alert-live-1" in task_ids
    assert "forecastops.alert:alert-green-1" not in task_ids


def test_risk_rows_follow_the_today_rail_contract_without_a_fabricated_score() -> None:
    bundle = replace(_memory_bundle(), mode="postgresql")
    bundle.store_repository.save_store(
        Store(
            store_id="store-live-1",
            tenant_id="tenant-live-1",
            brand_id="brand-live-1",
            store_name="Live Store",
            store_status="open",
        )
    )
    bundle.forecastops_repository.save_alert(
        replace(
            _alert(),
            alert_reason_code="sitescore_gap",
            evidence_json={"sitescore_gap_ratio": -0.42},
        )
    )
    service = OperatorStateService(
        require_live_data=True,
        persistence_mode="postgresql",
        provider_mode="live",
        live_repository=OperatorLiveRepository(bundle),
    )

    rows = service.get_today(role_id="ops-lead", tenant_id="tenant-live-1")["today"]["riskRows"]

    assert rows == [
        {
            "id": "risk-alert-live-1",
            "storeId": "store-live-1",
            "label": "Live Store",
            "score": None,
            "signal": "ForecastOps 紅燈・營收較 SiteScore 基準 -42%",
            "tone": "danger",
        }
    ]


def test_risk_rows_label_interventions_by_store_and_fall_back_to_reason_and_id() -> None:
    projector = OperatorLiveRepository(SimpleNamespace(mode="memory"))
    available = OperatorSectionAvailability("available", "test", 1)
    rows, availability = projector._project_risk_rows(
        [{"store_id": "store-a", "store_name": "Store A"}],
        [{"intervention_id": "int-1", "store_id": "store-a", "kind": "PRICING",
          "status": "PENDING_APPROVAL"}],
        [{"alert_id": "alert-y", "store_id": "store-unknown", "status": "open",
          "alert_level": "yellow", "alert_reason_code": "data_quality_stale",
          "evidence_json": {}}],
        {"stores": available, "interventions": available, "forecastAlerts": available},
    )
    assert availability.state == "available"
    by_id = {row["id"]: row for row in rows}
    assert by_id["risk-alert-y"]["label"] == "store-unknown"
    assert by_id["risk-alert-y"]["signal"] == "ForecastOps 黃燈・data_quality_stale"
    assert by_id["risk-alert-y"]["tone"] == "warning"
    assert by_id["risk-int-1"]["label"] == "Store A"
    assert by_id["risk-int-1"]["signal"] == "PRICING intervention"
    assert by_id["risk-int-1"]["tone"] == "warning"
    assert all(row["score"] is None for row in rows)


def test_live_repository_reads_rows_after_process_restart(tmp_path: Any) -> None:
    db_path = tmp_path / "operator-live-restart.sqlite3"
    first = _durable_bundle(db_path)
    first.tenant_repository.save_tenant(
        Tenant(tenant_id="tenant-live-1", tenant_name="Live Tenant")
    )
    first.brand_repository.save_brand(
        Brand(
            brand_id="brand-live-1",
            tenant_id="tenant-live-1",
            brand_code="brand-live",
            brand_name="Live Brand",
        )
    )
    first.address_location_repository.save_address(
        AddressLocation(
            address_id="address-live-1",
            raw_address="Live test address",
        )
    )
    first.store_repository.save_store(
        Store(
            store_id="store-live-1",
            tenant_id="tenant-live-1",
            brand_id="brand-live-1",
            store_name="Live Store",
            store_status="open",
            address_id="address-live-1",
        )
    )
    first.forecastops_repository.save_alert(_alert("alert-restart-1"))
    first.engine.close()

    reopened = _durable_bundle(db_path)
    try:
        repository = OperatorLiveRepository(reopened)
        service = OperatorStateService(
            require_live_data=True,
            persistence_mode="durable",
            provider_mode="live",
            live_repository=repository,
        )

        envelope = service.get_today(
            role_id="ops-lead",
            tenant_id="tenant-live-1",
        )

        assert repository.probe().ready is True
        assert [item["id"] for item in envelope["workQueue"]] == [
            "alert-restart-1"
        ]
        assert envelope["meta"]["dataOrigin"]["sourceId"] == (
            "operator-live-repository"
        )
    finally:
        reopened.engine.close()


def test_create_app_rejects_sqlite_bundle_relabelled_as_postgresql(
    monkeypatch: Any,
    tmp_path: Any,
) -> None:
    monkeypatch.setenv("ODP_REQUIRE_LIVE_DATA", "true")
    monkeypatch.setenv("ODP_PERSISTENCE", "postgresql")
    bundle = replace(
        _durable_bundle(tmp_path / "postgres-composition.sqlite3"),
        mode="postgresql",
    )
    provider_validation = SimpleNamespace(ok=True, errors=(), mode="live")

    try:
        app = create_app(
            persistence=bundle,
            external_provider_validation=provider_validation,
        )
        response = Response()
        readiness = _route_for(app, "/readiness").endpoint(response)

        assert app.state.operator_live_repository is None
        assert response.status_code == 503
        assert readiness["details"]["persistence"][
            "production_persistence_supported"
        ] is False
        assert readiness["details"]["data"]["operatorRepositoryReady"] is False
        assert readiness["details"]["data"]["operatorRepositoryProbe"] is None
        assert "SQLITE_NOT_PRODUCTION_PERSISTENCE" in readiness[
            "details"
        ]["data"]["blockingReasons"]
        assert "OPERATOR_LIVE_REPOSITORY_UNAVAILABLE" in readiness[
            "details"
        ]["data"]["blockingReasons"]
        assert "/api/v1/operator/seed/reset" not in app.openapi()["paths"]
        assert "/api/v1/operator/shell/tasks" in app.openapi()["paths"]
        assert "/api/v1/operator/shell/notifications" in app.openapi()["paths"]
    finally:
        bundle.engine.close()


def test_create_app_injects_live_repository_for_production_postgresql(
    monkeypatch: Any,
) -> None:
    monkeypatch.setenv("ODP_REQUIRE_LIVE_DATA", "true")
    monkeypatch.setenv("ODP_PERSISTENCE", "postgresql")
    monkeypatch.delenv("MLFLOW_TRACKING_URI", raising=False)
    monkeypatch.delenv("ODP_E2E_MODE", raising=False)

    class _ProductionStubEngine:
        is_production = True
        dialect = "postgresql"

        def query(self, sql: str, *_args: Any, **_kwargs: Any) -> list[Any]:
            if sql == "PRAGMA table_info(durable_audit_events)":
                return [{"name": name} for name in (
                    "sequence", "previous_hash", "event_hash", "signature_key_id",
                    "signature_version", "signature_alg", "worm_sink_id",
                )]
            return []

        def query_one(self, *_args: Any, **_kwargs: Any) -> dict[str, Any]:
            return {"ready": 1}

    from shared.infrastructure.persistence.assisted_listing_intake import (
        DurableAssistedIntakeStore,
    )
    from shared.infrastructure.persistence.audit_log import DurableAuditLog
    from shared.infrastructure.persistence.job_queue import DurableJobQueue
    from shared.infrastructure.persistence.outbox import DurableOutboxRepository

    engine = _ProductionStubEngine()
    bundle = replace(
        _memory_bundle(),
        mode="postgresql",
        engine=engine,
        audit_log=DurableAuditLog(engine),
        job_queue=DurableJobQueue(engine),
        outbox_repository=DurableOutboxRepository(engine),
        assisted_intake_store=DurableAssistedIntakeStore(SimpleNamespace(engine=engine)),
    )
    app = create_app(
        persistence=bundle,
        external_provider_validation=SimpleNamespace(ok=True, errors=(), mode="live"),
    )

    repository = app.state.operator_live_repository
    assert isinstance(repository, OperatorLiveRepository)
    probe = repository.probe()
    assert probe.ready is True
    assert probe.repository == "OperatorLiveRepository"
    assert probe.persistence_mode == "postgresql"
    assert probe.errors == ()
    assert repository.data_origin["kind"] == "authoritative"
    assert repository.data_origin["persistenceMode"] == "postgresql"


def test_repository_probe_reports_real_dependency_failure() -> None:
    class BrokenStoreRepository:
        def list_stores(self, **_: Any) -> list[Any]:
            raise ConnectionError("database unavailable")

    bundle = replace(
        _memory_bundle(),
        mode="postgresql",
        store_repository=BrokenStoreRepository(),
    )

    probe = OperatorLiveRepository(bundle).probe()

    assert probe.ready is False
    assert probe.errors == (
        "OperatorLiveRepositoryError: stores: ConnectionError: database unavailable",
    )


@pytest.mark.parametrize("endpoint", ["bootstrap", "today"])
@pytest.mark.parametrize(
    ("failure", "section_name", "reason_code", "state"),
    [
        ("stores", "stores", "OPERATOR_STORES_UNAVAILABLE", "unavailable"),
        ("tenant_factory", "listings", "OPERATOR_TENANT_LISTINGS_UNAVAILABLE", "unavailable"),
        ("issues", "storeOpsIssues", "OPERATOR_STORE_OPS_ISSUES_UNAVAILABLE", "unavailable"),
        ("jobs", "activeJobs", "OPERATOR_ACTIVE_JOBS_UNAVAILABLE", "unavailable"),
        ("interventions", "interventions", "OPERATOR_INTERVENTIONS_PARTIAL", "degraded"),
        ("forecast", "forecastAlerts", "OPERATOR_FORECAST_ALERTS_PARTIAL", "degraded"),
    ],
)
def test_live_http_section_failures_keep_codes_without_exception_text(
    tmp_path: Path,
    monkeypatch: Any,
    endpoint: str,
    failure: str,
    section_name: str,
    reason_code: str,
    state: str,
) -> None:
    # Deliberately include an opaque value that no credential pattern can identify.
    opaque = "synthetic-unclassified-section-value-4721"

    def fail(*_args: Any, **_kwargs: Any) -> Any:
        raise ConnectionError(f"database unavailable: password=synthetic-db-only; {opaque}")

    monkeypatch.setenv("ODP_REQUIRE_LIVE_DATA", "false")
    bundle = _durable_bundle(tmp_path / "public-section-error.sqlite3")
    tenant = "tenant-public-error"
    bundle.tenant_repository.save_tenant(Tenant(tenant_id=tenant, tenant_name="Public error test"))
    bundle.brand_repository.save_brand(
        Brand(brand_id="brand-public-error", tenant_id=tenant, brand_code="test", brand_name="Test")
    )
    bundle.address_location_repository.save_address(
        AddressLocation(address_id="address-public-error", raw_address="Synthetic public error test")
    )
    bundle.store_repository.save_store(
        Store(store_id="store-public-error", tenant_id=tenant, brand_id="brand-public-error",
              address_id="address-public-error", store_name="Public error test", store_status="open")
    )
    if failure == "issues":
        bundle = replace(bundle, store_ops_repository=SimpleNamespace(
            tenant_id=tenant, is_live=True, get_state=fail,
        ))
    try:
        repository = OperatorLiveRepository(bundle)
        app = create_app(persistence=bundle, operator_live_repository=repository)
        if failure == "stores":
            monkeypatch.setattr(bundle.store_repository, "list_stores", fail)
        elif failure == "tenant_factory":
            monkeypatch.setattr(type(bundle), "listing_repository_for_tenant", fail)
        elif failure == "jobs":
            monkeypatch.setattr(bundle.job_queue, "count_active_jobs", fail)
        elif failure == "interventions":
            monkeypatch.setattr(bundle.intervention_repository, "list_by_store", fail)
        elif failure == "forecast":
            monkeypatch.setattr(bundle.forecastops_repository, "list_alerts_by_store", fail)
        with TestClient(app) as client:
            response = client.get(f"/api/v1/operator/{endpoint}", headers={
                "x-subject-id": "operator-ops-lead", "x-roles": "operations_manager",
                "x-operator-role": "ops-lead", "x-tenant-id": tenant,
                "x-correlation-id": "corr-public-section-error",
            })
        if failure in {"stores", "interventions"}:
            # The actual HTTP composition refuses unavailable pending-review
            # owners before returning a partial envelope. Preserve that fence;
            # check this section's public service projection separately.
            assert response.status_code == 503, response.text
            assert response.json()["detail"]["code"] == "OPERATOR_PENDING_OWNER_UNAVAILABLE"
            meta = OperatorStateService(live_repository=repository).get_today(
                role_id="ops-lead", tenant_id=tenant, correlation_id="corr-public-section-error",
            )["meta"]
        else:
            assert response.status_code == 200, response.text
            meta = response.json()["meta"]
        assert opaque not in response.text
        assert "synthetic-db-only" not in response.text
        assert opaque not in str(meta)
        assert "synthetic-db-only" not in str(meta)
        assert meta["dataMode"] == "degraded"
        assert meta["correlationId"] == "corr-public-section-error"
        section = meta["sections"][section_name]
        assert section == meta["liveReadiness"]["sections"][section_name]
        assert section["state"] == state
        assert section["reasonCode"] == reason_code
        assert section["source"]
        assert section["recordCount"] == (0 if state == "degraded" else None)
        assert section["complete"] is False
        assert section["available"] is (state == "degraded")
        assert section["message"] == "Operator data is temporarily unavailable. Please try again later."
    finally:
        bundle.engine.close()


def test_platform_health_probe_does_not_publish_raw_dependency_errors(monkeypatch: Any) -> None:
    opaque = "synthetic-unclassified-probe-value-8891"

    class BrokenEngine:
        def query_one(self, _query: str) -> Any:
            raise ConnectionError(opaque)

    monkeypatch.setenv("ODP_REQUIRE_LIVE_DATA", "false")
    repository = OperatorLiveRepository(SimpleNamespace(mode="postgresql", engine=BrokenEngine()))
    with TestClient(create_app(operator_live_repository=repository)) as client:
        response = client.get("/platform/health")

    assert response.status_code == 200, response.text
    probe = response.json()["modes"]["data"]["operatorRepositoryProbe"]
    assert probe["ready"] is False
    assert probe["repository"] == "OperatorLiveRepository"
    assert probe["errors"] == ["Operator data is temporarily unavailable. Please try again later."]
    assert opaque not in response.text
    # Keep internal diagnostic information separate from public serialization.
    assert repository.probe().errors == (f"ConnectionError: {opaque}",)


def test_live_readiness_does_not_publish_raw_repository_failure() -> None:
    opaque = "synthetic-unclassified-readiness-value-1248"

    class BrokenRepository:
        def load_state(self, **_kwargs: Any) -> Any:
            raise ConnectionError(opaque)

    service = OperatorStateService(live_repository=BrokenRepository())
    with pytest.raises(RuntimeError, match=opaque):
        service.get_today(tenant_id="tenant-public-error")
    readiness = service.live_readiness
    assert readiness["ready"] is False
    assert readiness["reasonCode"] == "OPERATOR_LIVE_REPOSITORY_UNAVAILABLE"
    assert readiness["error"] == "Operator data is temporarily unavailable. Please try again later."
    assert opaque not in str(readiness)


def test_live_dependency_explanations_survive_public_projection() -> None:
    def fail(**_kwargs: Any) -> Any:
        raise ConnectionError("synthetic-unclassified-dependency-value-1919")

    repository = OperatorLiveRepository(replace(
        _memory_bundle(), store_repository=SimpleNamespace(list_stores=fail),
    ))
    sections = repository.load_state(tenant_id="tenant-public-error")["_meta"]["sections"]
    assert sections["stores"]["message"] == "Operator data is temporarily unavailable. Please try again later."
    for name, label in [("transactions", "transactions"), ("interventions", "interventions"),
                        ("forecastAlerts", "forecast alerts")]:
        section = sections[name]
        assert section["state"] == "unavailable"
        assert section["recordCount"] is None
        assert section["reasonCode"] == "OPERATOR_STORES_DEPENDENCY_UNAVAILABLE"
        assert section["message"] == f"{label} require an available tenant-scoped store set"
    assert "synthetic-unclassified-dependency-value-1919" not in str(sections)


def test_live_readiness_keeps_static_configuration_explanations() -> None:
    service = OperatorStateService(require_live_data=True)
    with pytest.raises(RuntimeError, match="not configured"):
        service.get_today(tenant_id="tenant-public-error")
    assert service.live_readiness["error"] == "Operator live repository is not configured"

    state = {"_meta": {"dataMode": "unavailable"}, "workQueue": [], "decisions": [],
             "riskRows": [], "auditFeed": [], "notifications": [], "kpis": []}
    repository = SimpleNamespace(data_origin={"kind": "unavailable"}, load_state=lambda **_: state)
    service = OperatorStateService(live_repository=repository)
    service.get_today(tenant_id="tenant-public-error")
    assert service.live_readiness["ready"] is False
    assert service.live_readiness["error"] == "all Operator read-model sections are unavailable"


def test_live_repository_requires_tenant_scope() -> None:
    service = OperatorStateService(
        require_live_data=True,
        persistence_mode="postgresql",
        provider_mode="live",
        live_repository=OperatorLiveRepository(
            replace(_memory_bundle(), mode="postgresql")
        ),
    )

    with pytest.raises(
        OperatorTenantScopeRequiredError,
        match="authorized tenant_id is required",
    ):
        service.get_today(role_id="ops-lead")


def test_live_operator_http_context_applies_verified_tenant_and_store_scope() -> None:
    bundle = replace(_memory_bundle(), mode="postgresql")
    for store in (
        Store(
            store_id="store-a-visible",
            tenant_id="tenant-a",
            brand_id="brand-a",
            store_name="Tenant A Visible",
            store_status="open",
            region_code="north",
        ),
        Store(
            store_id="store-a-hidden-by-scope",
            tenant_id="tenant-a",
            brand_id="brand-a",
            store_name="Tenant A Hidden",
            store_status="open",
            region_code="south",
        ),
        Store(
            store_id="store-b-secret",
            tenant_id="tenant-b",
            brand_id="brand-b",
            store_name="Tenant B Secret",
            store_status="open",
            region_code="north",
        ),
    ):
        bundle.store_repository.save_store(store)
        bundle.transaction_repository.save_transaction(
            Transaction(
                transaction_id=f"txn-{store.store_id}",
                store_id=store.store_id,
                net_amount=100,
                transaction_status="succeeded",
                source_system="pos",
            )
        )

    service = OperatorStateService(
        require_live_data=True,
        persistence_mode="postgresql",
        provider_mode="live",
        live_repository=OperatorLiveRepository(bundle),
    )
    request = _operator_request(
        subject_id="operator-ops-lead",
        roles=Role.OPERATIONS_MANAGER.value,
        tenant_id="tenant-a",
        store_ids="store-a-visible",
    )
    guard = require_operator_permission(
        OPERATOR_CONSOLE_RESOURCE,
        Action.VIEW,
    )
    guard(request)
    context = _live_operator_request_context(request)
    payload = service.get_today(**context)

    assert payload["meta"]["tenantId"] == "tenant-a"
    assert payload["meta"]["recordCounts"]["stores"] == 1
    assert payload["meta"]["recordCounts"]["transactions"] == 1
    kpis = {item["label"]: item["value"] for item in payload["kpis"]}
    assert kpis["已逾期 Issue"] is None
    assert payload["meta"]["recordCounts"]["successfulTransactionNet"] == 100.0
    assert "Tenant B Secret" not in str(payload)

    missing_tenant = _operator_request(
        subject_id="operator-ops-lead",
        roles=Role.OPERATIONS_MANAGER.value,
    )
    with pytest.raises(HTTPException) as denied:
        guard(missing_tenant)
    assert denied.value.status_code == 403
    assert denied.value.detail == "Operator Console tenant scope is required"


def _operator_request(
    *,
    subject_id: str,
    roles: str,
    tenant_id: str | None = None,
    store_ids: str | None = None,
) -> Request:
    headers = {
        "x-subject-id": subject_id,
        "x-roles": roles,
    }
    if tenant_id is not None:
        headers["x-tenant-id"] = tenant_id
    if store_ids is not None:
        headers["x-store-ids"] = store_ids
    return Request(
        {
            "type": "http",
            "method": "GET",
            "scheme": "https",
            "path": "/api/v1/operator/today",
            "raw_path": b"/api/v1/operator/today",
            "query_string": b"",
            "headers": [
                (name.encode("latin-1"), value.encode("latin-1"))
                for name, value in headers.items()
            ],
            "client": ("127.0.0.1", 1234),
            "server": ("testserver", 443),
        }
    )


def test_two_tenant_isolation_prevents_foreign_record_leakage_and_false_completeness(
    tmp_path: Any,
    monkeypatch: Any,
) -> None:
    db_path = tmp_path / "two_tenant_isolation.sqlite3"
    bundle = _durable_bundle(db_path)

    try:
        bundle.tenant_repository.save_tenant(
            Tenant(tenant_id="tenant-a", tenant_name="Tenant A")
        )
        bundle.tenant_repository.save_tenant(
            Tenant(tenant_id="tenant-b", tenant_name="Tenant B")
        )
        bundle.brand_repository.save_brand(
            Brand(
                brand_id="brand-a",
                tenant_id="tenant-a",
                brand_code="brand-a",
                brand_name="Brand A",
            )
        )
        bundle.brand_repository.save_brand(
            Brand(
                brand_id="brand-b",
                tenant_id="tenant-b",
                brand_code="brand-b",
                brand_name="Brand B",
            )
        )
        address_a = AddressLocation(address_id="addr-a", raw_address="Address A")
        address_b = AddressLocation(address_id="addr-b", raw_address="Address B")
        bundle.address_location_repository.save_address(address_a)
        bundle.address_location_repository.save_address(address_b)

        bundle.store_repository.save_store(
            Store(
                store_id="store-tenant-a",
                tenant_id="tenant-a",
                brand_id="brand-a",
                store_name="Tenant A Store",
                store_status="open",
                address_id="addr-a",
            )
        )
        bundle.store_repository.save_store(
            Store(
                store_id="store-tenant-b",
                tenant_id="tenant-b",
                brand_id="brand-b",
                store_name="Tenant B Store",
                store_status="open",
                address_id="addr-b",
            )
        )

        from modules.external_data.application.ingestion_store import IngestionRunRecord
        from modules.heatzone.domain import HeatZoneScoreResult
        from modules.heatzone.workers import HeatZoneBatchScoreResult
        from modules.listing.domain.models import ListingDedupKey
        from shared.workflow.sitescore import SiteScoreDecision

        listing_a = Listing(
            listing_id="listing-tenant-a",
            address_id="addr-a",
        )
        key_a = ListingDedupKey(
            source_id="src-a",
            source_listing_id="list-a",
            normalized_address="addr-a",
            rent_amount=1000.0,
            area_ping=30.0,
        )
        repo_a = bundle.listing_repository_for_tenant("tenant-a")
        assert repo_a is not None
        repo_a.save_listing(listing_a, address_a, key_a)

        from shared.workflow.sitescore import DecisionStatus, SiteScoreRecommendation

        decision_a = SiteScoreDecision(
            decision_id="dec-tenant-a",
            candidate_site_id="cand-a",
            report_id="rep-a",
            report_version=1,
            recommendation=SiteScoreRecommendation.GO,
            status=DecisionStatus.APPROVED,
            policy_version="v1",
            model_version="v1",
            created_by="user-a",
            created_at=datetime.now(UTC),
        )
        decision_store_a = bundle.sitescore_decision_store_for_tenant("tenant-a")
        assert decision_store_a is not None
        decision_store_a.save_decision(decision_a)

        from modules.external_data.workers.scheduled_fetch import SourceFreshnessEvidence

        now = datetime.now(UTC)
        ingestion_a = IngestionRunRecord(
            run_id="run-tenant-a",
            provider_id="prov-a",
            schedule_id="sched-a",
            trigger="scheduled",
            idempotency_key="key-a",
            status="completed",
            data_status="fresh",
            window_start=now,
            window_end=now,
            started_at=now,
            completed_at=now,
            raw_snapshot_id="raw-a",
            canonical_snapshot_id="can-a",
            source_snapshot_id="src-a",
            provider_observed_at=now,
            ingested_at=now,
            last_success_watermark_before=now,
            last_success_watermark_after=now,
            correlation_id="corr-a",
            accepted_count=10,
            quarantined_count=0,
            total_count=10,
            freshness=SourceFreshnessEvidence(
                provider_id="prov-a",
                source_snapshot_id="src-a",
                data_status="fresh",
                provider_observed_at=now,
                ingested_at=now,
                freshness_sla_seconds=86400,
                correlation_id="corr-a",
            ),
        )
        ingestion_store_a = bundle.ingestion_run_store_for_tenant("tenant-a")
        assert ingestion_store_a is not None
        ingestion_store_a.save(ingestion_a)

        from modules.heatzone.domain import HeatZoneState

        hz_result_a = HeatZoneBatchScoreResult(
            job_id="job-tenant-a",
            status="completed",
            scores=(
                HeatZoneScoreResult(
                    heat_zone_id="hz-a",
                    h3_index="8928308280fffff",
                    h3_resolution=9,
                    score=0.9,
                    priority_rank=1,
                    unmet_demand_score=0.9,
                    format_fit_score=0.9,
                    cannibalization_risk_score=0.1,
                    rent_feasibility_score=0.8,
                    listing_availability_score=0.9,
                    confidence=0.95,
                    state=HeatZoneState.UNTOUCHED,
                    feature_snapshot_time=now,
                    prediction_origin_time=now,
                    last_scored_at=now,
                    model_version="v1",
                    feature_version="v1",
                    source_snapshot_ids=("src-a",),
                    reasons=("high_density",),
                ),
            ),
            completed_at=now,
        )
        heatzone_store_a = bundle.heatzone_store_for_tenant("tenant-a")
        assert heatzone_store_a is not None
        heatzone_store_a.put(hz_result_a)

        bundle.transaction_repository.save_transaction(
            Transaction(
                transaction_id="txn-tenant-a",
                store_id="store-tenant-a",
                net_amount=123.45,
                transaction_status="succeeded",
            )
        )

        live_repo = OperatorLiveRepository(bundle)

        state_a = live_repo.load_state(
            tenant_id="tenant-a",
            store_ids=("store-tenant-a",),
        )
        sections_a = state_a["_meta"]["sections"]
        assert sections_a["listings"]["state"] == "available"
        assert sections_a["listings"]["recordCount"] == 1
        assert sections_a["siteScoreDecisions"]["state"] == "available"
        assert sections_a["siteScoreDecisions"]["recordCount"] == 1
        assert sections_a["ingestionRuns"]["state"] == "available"
        assert sections_a["ingestionRuns"]["recordCount"] == 1
        assert sections_a["heatZones"]["state"] == "available"
        assert sections_a["heatZones"]["recordCount"] == 1

        state_b = live_repo.load_state(
            tenant_id="tenant-b",
            store_ids=("store-tenant-b",),
        )
        sections_b = state_b["_meta"]["sections"]
        assert sections_b["listings"]["recordCount"] == 0
        assert sections_b["siteScoreDecisions"]["recordCount"] == 0
        assert sections_b["ingestionRuns"]["recordCount"] == 0
        assert sections_b["heatZones"]["recordCount"] == 0

        assert "listing-tenant-a" not in str(state_b)
        assert "dec-tenant-a" not in str(state_b)
        assert "run-tenant-a" not in str(state_b)
        assert "job-tenant-a" not in str(state_b)

        # Confirm tenant-a data remains intact after tenant-b read
        state_a_again = live_repo.load_state(
            tenant_id="tenant-a",
            store_ids=("store-tenant-a",),
        )
        sections_a_again = state_a_again["_meta"]["sections"]
        assert sections_a_again["listings"]["recordCount"] == 1
        assert sections_a_again["siteScoreDecisions"]["recordCount"] == 1
        assert sections_a_again["ingestionRuns"]["recordCount"] == 1
        assert sections_a_again["heatZones"]["recordCount"] == 1

        # This role is allowed to read the tenant but its effective store set
        # can resolve to empty. In that case transaction scope is also empty.
        monkeypatch.setenv("ODP_REQUIRE_LIVE_DATA", "false")
        summarize_transactions = Mock(
            wraps=bundle.transaction_repository.summarize_transactions
        )
        list_transactions = Mock(wraps=bundle.transaction_repository.list_transactions)
        monkeypatch.setattr(
            bundle.transaction_repository,
            "summarize_transactions",
            summarize_transactions,
        )
        monkeypatch.setattr(
            bundle.transaction_repository,
            "list_transactions",
            list_transactions,
        )
        service = OperatorStateService(live_repository=live_repo)
        guard = require_operator_permission(OPERATOR_CONSOLE_RESOURCE, Action.VIEW)
        allowed = _operator_request(
            subject_id="operator-ops-lead", roles=Role.OPERATIONS_MANAGER.value,
            tenant_id="tenant-a", store_ids="store-tenant-a",
        )
        empty = _operator_request(
            subject_id="operator-ops-lead", roles=Role.OPERATIONS_MANAGER.value,
            tenant_id="tenant-a", store_ids="store-tenant-b",
        )
        guard(allowed)
        guard(empty)
        allowed_counts = service.get_today(**_live_operator_request_context(allowed))["meta"]["recordCounts"]
        assert (allowed_counts["stores"], allowed_counts["transactions"]) == (1, 1)
        assert allowed_counts["successfulTransactionNet"] == 123.45
        assert type(allowed_counts["successfulTransactionNet"]) is float
        empty_meta = service.get_today(**_live_operator_request_context(empty))["meta"]
        empty_counts = empty_meta["recordCounts"]
        assert (empty_counts["stores"], empty_counts["transactions"]) == (0, 0)
        assert empty_counts["successfulTransactionNet"] == 0.0
        assert type(empty_counts["successfulTransactionNet"]) is float
        assert empty_meta["sections"]["transactions"]["state"] == "available"
        summarize_transactions.assert_called_once_with(
            tenant_id="tenant-a", store_ids=("store-tenant-a",)
        )
        list_transactions.assert_not_called()
    finally:
        bundle.engine.close()


def test_canonical_writer_restart_provenance(tmp_path: Path, monkeypatch: Any) -> None:
    # Step 3 below writes its canonical record through the legacy manual
    # ingestion trigger, which the post-cutover default answers with 410.
    monkeypatch.setenv(FACADE_MODE_ENV, CUTOVER_MODE_LEGACY_ONLY)
    db_path = tmp_path / "test_canonical_writer_restart.sqlite3"
    bundle1 = _durable_bundle(db_path)
    try:
        bundle1.tenant_repository.save_tenant(
            Tenant(tenant_id="tenant-canonical", tenant_name="Canonical Tenant")
        )
        bundle1.tenant_repository.save_tenant(
            Tenant(tenant_id="tenant-b", tenant_name="Tenant B")
        )
        bundle1.brand_repository.save_brand(
            Brand(
                brand_id="brand-canonical",
                tenant_id="tenant-canonical",
                brand_code="brand-canonical",
                brand_name="Canonical Brand",
            )
        )
        bundle1.brand_repository.save_brand(
            Brand(
                brand_id="brand-b",
                tenant_id="tenant-b",
                brand_code="brand-b",
                brand_name="Brand B",
            )
        )
        address_a = AddressLocation(
            address_id="addr-canonical",
            raw_address="123 Canonical St",
            city="Taipei",
        )
        bundle1.address_location_repository.save_address(address_a)
        bundle1.store_repository.save_store(
            Store(
                store_id="store-canonical",
                tenant_id="tenant-canonical",
                brand_id="brand-canonical",
                store_name="Canonical Store",
                store_status="open",
                address_id="addr-canonical",
            )
        )
        bundle1.store_repository.save_store(
            Store(
                store_id="store-b",
                tenant_id="tenant-b",
                brand_id="brand-b",
                store_name="Tenant B Store",
                store_status="open",
                address_id="addr-canonical",
            )
        )

        # Write canonical records through actual API / canonical writer paths with tenant header
        # The legacy local batch producer must write the same durable tenant
        # namespace read by the canonical owner, using the actual report service.
        app1 = create_app(persistence=bundle1, sitescore_repository=
            bundle1._scoped_repository("sitescore_repository", "tenant-canonical"))
        with TestClient(app1) as client1:
            headers = {
                "x-tenant-id": "tenant-canonical",
                "x-subject-id": "user-canonical",
                "x-roles": "data_owner,expansion_user,operations_manager",
            }
            # 1. Listing import
            res_list = client1.post(
                "/api/v1/listings/import",
                headers=headers,
                json={
                    "records": [
                        {
                            "source_id": "src-canonical",
                            "source_listing_id": "list-canonical-api",
                            "address_raw": "123 Canonical St",
                            "raw_address": "123 Canonical St",
                            "listing_status": "active",
                            "snapshot_id": "snap-canonical",
                            "rent_amount": 2000.0,
                            "area_ping": 50.0,
                            "latitude": 25.026,
                            "longitude": 121.543,
                            "floor": "1F",
                        }
                    ],
                    "source_id": "src-canonical",
                },
            )
            assert res_list.status_code == 202, res_list.text
            candidate_id = res_list.json()["candidates"][0]["candidateSiteId"]

            # 2. HeatZone batch score job
            res_hz = client1.post(
                "/api/v1/heatzones/score-jobs",
                headers=headers,
                json={
                    "features": [
                        {
                            "h3_index": "8928308280fffff",
                            "h3_resolution": 9,
                            "unmet_demand_score": 0.8,
                            "format_fit_score": 0.8,
                            "cannibalization_risk_score": 0.2,
                            "rent_feasibility_score": 0.7,
                            "listing_availability_score": 0.8,
                            "confidence": 0.9,
                        }
                    ]
                },
            )
            assert res_hz.status_code == 202, res_hz.text

            # 3. External data ingestion run
            res_ing = client1.post(
                "/api/v1/external-data/ingestion-runs",
                headers=headers,
                json={
                    "provider_id": "listing.partner_feed",
                    "schedule_id": "manual",
                },
            )
            assert res_ing.status_code == 202, res_ing.text

            # 4. SiteScore score job & decision open
            res_ss = client1.post(
                "/api/v1/sitescore/score-jobs",
                headers=headers,
                json={
                    "features": [
                        {
                            "candidate_site_id": candidate_id,
                            "heat_zone_score": 80.0,
                            "monthly_rent": 50000.0,
                            "area_ping": 30.0,
                            "source_snapshot_ids": ["snap-canonical"],
                        }
                    ]
                },
            )
            assert res_ss.status_code == 202, res_ss.text
            report_id = res_ss.json()["reports"][0]["report_id"]

            res_dec = client1.post(
                "/api/v1/sitescore/decisions",
                headers={**headers, "If-Actor-Match": headers["x-subject-id"],
                         "Idempotency-Key": "canonical-writer-submit"},
                json={
                    "report_id": report_id,
                    "created_by": "user-canonical",
                    "expected_actor_subject_id": headers["x-subject-id"],
                    "expected_tenant_id": headers["x-tenant-id"],
                    "submission_summary": "Review the imported canonical candidate and saved report.",
                    "reviewer_group_id": "site_reviewer",
                },
            )
            assert res_dec.status_code == 201, res_dec.text

        # Write ownership-less records directly to unscoped base stores
        listing_ownership_less = Listing(
            listing_id="listing-ownership-less",
            address_id="addr-canonical",
            listing_status="manual_review",
        )
        key_ownership_less = ListingDedupKey(
            source_id="src-unscoped",
            source_listing_id="list-unscoped",
            normalized_address="addr-unscoped",
            rent_amount=1500.0,
            area_ping=40.0,
        )
        bundle1.listing_repository.save_listing(
            listing_ownership_less, address_a, key_ownership_less
        )

        from modules.heatzone.domain import HeatZoneScoreResult, HeatZoneState
        from modules.heatzone.workers import HeatZoneBatchScoreResult
        now = datetime.now(UTC)
        unscoped_hz = HeatZoneBatchScoreResult(
            job_id="job-unscoped",
            status="completed",
            scores=(
                HeatZoneScoreResult(
                    heat_zone_id="hz-unscoped",
                    h3_index="8928308280ffff1",
                    h3_resolution=9,
                    score=0.5,
                    priority_rank=2,
                    unmet_demand_score=0.5,
                    format_fit_score=0.5,
                    cannibalization_risk_score=0.5,
                    rent_feasibility_score=0.5,
                    listing_availability_score=0.5,
                    confidence=0.5,
                    state=HeatZoneState.UNTOUCHED,
                    feature_snapshot_time=now,
                    prediction_origin_time=now,
                    last_scored_at=now,
                    model_version="v1",
                    feature_version="v1",
                    source_snapshot_ids=("snap-u",),
                ),
            ),
            completed_at=now,
            tenant_id="",
        )
        bundle1.heatzone_store.put(unscoped_hz)

        from modules.external_data.application.ingestion_store import IngestionRunRecord
        from modules.external_data.workers.scheduled_fetch import SourceFreshnessEvidence
        unscoped_ing = IngestionRunRecord(
            run_id="run-unscoped",
            provider_id="prov-unscoped",
            schedule_id="manual",
            trigger="manual",
            idempotency_key="key-unscoped",
            status="completed",
            data_status="fresh",
            window_start=now,
            window_end=now,
            started_at=now,
            completed_at=now,
            raw_snapshot_id="raw-u",
            canonical_snapshot_id="can-u",
            source_snapshot_id="src-u",
            provider_observed_at=now,
            ingested_at=now,
            last_success_watermark_before=now,
            last_success_watermark_after=now,
            correlation_id="corr-u",
            accepted_count=5,
            quarantined_count=0,
            total_count=5,
            tenant_id="",
            freshness=SourceFreshnessEvidence(
                provider_id="prov-unscoped",
                source_snapshot_id="src-u",
                data_status="fresh",
                provider_observed_at=now,
                ingested_at=now,
                freshness_sla_seconds=86400,
                correlation_id="corr-u",
            ),
        )
        bundle1.ingestion_run_store.save(unscoped_ing)

        from shared.workflow.sitescore import (
            DecisionStatus,
            SiteScoreDecision,
            SiteScoreRecommendation,
        )
        unscoped_dec = SiteScoreDecision(
            decision_id="dec-unscoped",
            candidate_site_id="cand-unscoped",
            report_id="rep-unscoped",
            report_version=1,
            recommendation=SiteScoreRecommendation.GO,
            status=DecisionStatus.APPROVED,
            policy_version="v1",
            model_version="v1",
            created_by="user-unscoped",
            created_at=now,
            tenant_id="",
        )
        bundle1.sitescore_decision_store.save_decision(unscoped_dec)
    finally:
        bundle1.engine.close()

    bundle2 = _durable_bundle(db_path)
    try:
        repo_canonical2 = bundle2.listing_repository_for_tenant("tenant-canonical")
        assert repo_canonical2 is not None
        listings_saved = repo_canonical2.list_listings()
        assert len(listings_saved) == 1

        live_repo = OperatorLiveRepository(bundle2)
        state_canonical = live_repo.load_state(
            tenant_id="tenant-canonical",
            store_ids=("store-canonical",),
        )
        meta_canonical = state_canonical["_meta"]
        sections_canonical = meta_canonical["sections"]

        assert sections_canonical["listings"]["state"] == "available"
        assert sections_canonical["listings"]["recordCount"] == 1
        assert sections_canonical["heatZones"]["state"] == "available"
        assert sections_canonical["heatZones"]["recordCount"] == 1
        assert sections_canonical["ingestionRuns"]["state"] == "available"
        assert sections_canonical["ingestionRuns"]["recordCount"] == 1
        assert sections_canonical["siteScoreDecisions"]["state"] == "available"
        assert sections_canonical["siteScoreDecisions"]["recordCount"] == 1

        assert sections_canonical["storeOpsIssues"]["state"] == "unavailable"
        assert meta_canonical["dataMode"] == "degraded"
        assert meta_canonical["dataOrigin"]["complete"] is False
        assert "listing-ownership-less" not in str(state_canonical)
        assert "job-unscoped" not in str(state_canonical)
        assert "run-unscoped" not in str(state_canonical)
        assert "dec-unscoped" not in str(state_canonical)

        # Prove tenant-b cannot read tenant-canonical's writes nor ownership-less records
        state_b = live_repo.load_state(
            tenant_id="tenant-b",
            store_ids=("store-b",),
        )
        sections_b = state_b["_meta"]["sections"]
        assert sections_b["listings"]["recordCount"] == 0
        assert sections_b["heatZones"]["recordCount"] == 0
        assert sections_b["ingestionRuns"]["recordCount"] == 0
        assert sections_b["siteScoreDecisions"]["recordCount"] == 0

        assert "listing-ownership-less" not in str(state_b)
        assert "job-unscoped" not in str(state_b)
        assert "run-unscoped" not in str(state_b)
        assert "dec-unscoped" not in str(state_b)
        assert "list-canonical-api" not in str(state_b)

        # Verify restart recovery and multi-tenant isolation through a second create_app / TestClient calling /api/v1/operator/bootstrap
        app2 = create_app(persistence=bundle2, operator_live_repository=OperatorLiveRepository(bundle2))
        with TestClient(app2) as client2:
            h_canonical = {
                "x-tenant-id": "tenant-canonical",
                "x-subject-id": "user-canonical",
                "x-roles": "operations_manager",
            }
            h_b = {
                "x-tenant-id": "tenant-b",
                "x-subject-id": "user-b",
                "x-roles": "operations_manager",
            }
            res_canonical = client2.get(
                "/api/v1/operator/bootstrap",
                headers=h_canonical,
            )
            assert res_canonical.status_code == 200, res_canonical.text
            data_c = res_canonical.json()
            assert data_c["meta"]["dataMode"] == "degraded"
            assert data_c["meta"]["sections"]["storeOpsIssues"]["state"] == "unavailable"
            assert data_c["meta"]["sections"]["listings"]["recordCount"] == 1
            assert data_c["meta"]["sections"]["heatZones"]["recordCount"] == 1
            assert data_c["meta"]["sections"]["ingestionRuns"]["recordCount"] == 1
            assert data_c["meta"]["sections"]["siteScoreDecisions"]["recordCount"] == 1

            res_b = client2.get(
                "/api/v1/operator/bootstrap",
                headers=h_b,
            )
            assert res_b.status_code == 200, res_b.text
            data_b = res_b.json()
            assert data_b["meta"]["sections"]["listings"]["recordCount"] == 0
            assert data_b["meta"]["sections"]["heatZones"]["recordCount"] == 0
            assert data_b["meta"]["sections"]["ingestionRuns"]["recordCount"] == 0
            assert data_b["meta"]["sections"]["siteScoreDecisions"]["recordCount"] == 0
            assert "list-canonical-api" not in res_b.text
            assert "listing-ownership-less" not in res_b.text
    finally:
        bundle2.engine.close()


def test_unpartitioned_in_memory_stores_remain_unavailable() -> None:
    bundle = _memory_bundle()
    live_repo = OperatorLiveRepository(bundle)

    state = live_repo.load_state(tenant_id="tenant-test")
    sections = state["_meta"]["sections"]
    for section_name in (
        "listings",
        "candidates",
        "siteScoreDecisions",
        "ingestionRuns",
        "heatZones",
    ):
        assert sections[section_name]["state"] == "unavailable"
        assert "OPERATOR_TENANT_" in sections[section_name]["reasonCode"]

    assert state["_meta"]["dataOrigin"]["complete"] is False


@pytest.mark.parametrize("padded_status", ["Succeeded ", "\t\r\nSucceeded\u00a0\u3000"])
def test_operator_transaction_summary_aggregates_mixed_statuses_and_enforces_scope(
    tmp_path: Path,
    monkeypatch: Any,
    padded_status: str,
) -> None:
    def _seed_and_verify(bundle: Any) -> None:
        bundle.tenant_repository.save_tenant(
            Tenant(tenant_id="tenant-a", tenant_name="Tenant A")
        )
        bundle.tenant_repository.save_tenant(
            Tenant(tenant_id="tenant-b", tenant_name="Tenant B")
        )
        bundle.brand_repository.save_brand(
            Brand(
                brand_id="brand-a",
                tenant_id="tenant-a",
                brand_code="brand-a",
                brand_name="Brand A",
            )
        )
        bundle.brand_repository.save_brand(
            Brand(
                brand_id="brand-b",
                tenant_id="tenant-b",
                brand_code="brand-b",
                brand_name="Brand B",
            )
        )
        bundle.address_location_repository.save_address(
            AddressLocation(
                address_id="addr-shared",
                raw_address="100 Summary Rd",
                city="Taipei",
            )
        )
        for store in (
            Store(
                store_id="store-a1",
                tenant_id="tenant-a",
                brand_id="brand-a",
                store_name="Store A1",
                store_status="open",
                address_id="addr-shared",
            ),
            Store(
                store_id="store-a2",
                tenant_id="tenant-a",
                brand_id="brand-a",
                store_name="Store A2",
                store_status="open",
                address_id="addr-shared",
            ),
            Store(
                store_id="store-b1",
                tenant_id="tenant-b",
                brand_id="brand-b",
                store_name="Store B1",
                store_status="open",
                address_id="addr-shared",
            ),
        ):
            bundle.store_repository.save_store(store)

        for txn in (
            Transaction(
                transaction_id="txn-a1-ok",
                store_id="store-a1",
                net_amount=100.5,
                transaction_status="succeeded",
                source_system="pos",
            ),
            Transaction(
                transaction_id="txn-a1-padded",
                store_id="store-a1",
                net_amount=49.25,
                transaction_status=padded_status,
                source_system="pos",
            ),
            Transaction(
                transaction_id="txn-a1-failed",
                store_id="store-a1",
                net_amount=999.0,
                transaction_status="failed",
                source_system="pos",
            ),
            Transaction(
                transaction_id="txn-a1-refunded",
                store_id="store-a1",
                net_amount=500.0,
                transaction_status="refunded",
                source_system="pos",
            ),
            Transaction(
                transaction_id="txn-a2-ok",
                store_id="store-a2",
                net_amount=75.0,
                transaction_status="succeeded",
                source_system="pos",
            ),
            Transaction(
                transaction_id="txn-b1-ok",
                store_id="store-b1",
                net_amount=888.0,
                transaction_status="succeeded",
                source_system="pos",
            ),
        ):
            bundle.transaction_repository.save_transaction(txn)

        list_transactions = Mock(wraps=bundle.transaction_repository.list_transactions)
        monkeypatch.setattr(
            bundle.transaction_repository,
            "list_transactions",
            list_transactions,
        )
        live_repo = OperatorLiveRepository(bundle)

        state_a_all = live_repo.load_state(tenant_id="tenant-a")
        counts_a_all = state_a_all["_meta"]["recordCounts"]
        assert state_a_all["_meta"]["sections"]["transactions"]["state"] == "available"
        assert counts_a_all["transactions"] == 5
        assert counts_a_all["successfulTransactionNet"] == pytest.approx(224.75)
        assert type(counts_a_all["successfulTransactionNet"]) is float

        state_a1 = live_repo.load_state(tenant_id="tenant-a", store_ids=("store-a1",))
        counts_a1 = state_a1["_meta"]["recordCounts"]
        assert counts_a1["transactions"] == 4
        assert counts_a1["successfulTransactionNet"] == pytest.approx(149.75)
        assert type(counts_a1["successfulTransactionNet"]) is float

        state_b = live_repo.load_state(tenant_id="tenant-b")
        counts_b = state_b["_meta"]["recordCounts"]
        assert counts_b["transactions"] == 1
        assert counts_b["successfulTransactionNet"] == pytest.approx(888.0)
        assert type(counts_b["successfulTransactionNet"]) is float

        list_transactions.assert_not_called()

    durable = _durable_bundle(tmp_path / "txn_summary.sqlite3")
    try:
        _seed_and_verify(durable)
    finally:
        durable.engine.close()

    memory = _memory_bundle()
    _seed_and_verify(memory)
    # In-memory tenant-scoped reads without store_ids must return empty.
    assert memory.transaction_repository.summarize_transactions(tenant_id="tenant-a") == (
        0,
        0.0,
    )


def test_operator_transaction_summary_unavailable_semantics(monkeypatch: Any) -> None:
    bundle = _memory_bundle()
    bundle.store_repository.save_store(
        Store(
            store_id="store-err-1",
            tenant_id="tenant-err",
            brand_id="brand-err",
            store_name="Store Err",
            store_status="open",
        )
    )
    live_repo = OperatorLiveRepository(bundle)

    # 1. Repository error during summarize_transactions -> OPERATOR_TRANSACTIONS_UNAVAILABLE.
    def _boom(**_kwargs: Any) -> tuple[int, float]:
        raise RuntimeError("db timeout")

    monkeypatch.setattr(bundle.transaction_repository, "summarize_transactions", _boom)
    state_tx_err = live_repo.load_state(tenant_id="tenant-err")
    tx_section = state_tx_err["_meta"]["sections"]["transactions"]
    assert tx_section["state"] == "unavailable"
    assert tx_section["available"] is False
    assert tx_section["recordCount"] is None
    assert tx_section["reasonCode"] == "OPERATOR_TRANSACTIONS_UNAVAILABLE"
    assert state_tx_err["_meta"]["recordCounts"]["transactions"] is None
    assert state_tx_err["_meta"]["recordCounts"]["successfulTransactionNet"] == 0.0
    assert type(state_tx_err["_meta"]["recordCounts"]["successfulTransactionNet"]) is float

    # 2. Unavailable stores -> transactions unavailable without querying transaction_repository.
    summarize_spy = Mock(return_value=(1, 10.0))
    monkeypatch.setattr(bundle.transaction_repository, "summarize_transactions", summarize_spy)

    def _stores_boom(**_kwargs: Any) -> list[Any]:
        raise RuntimeError("stores down")

    monkeypatch.setattr(bundle.store_repository, "list_stores", _stores_boom)
    state_store_err = live_repo.load_state(tenant_id="tenant-err")
    tx_store_section = state_store_err["_meta"]["sections"]["transactions"]
    assert tx_store_section["state"] == "unavailable"
    assert tx_store_section["available"] is False
    assert tx_store_section["recordCount"] is None
    assert tx_store_section["reasonCode"] == "OPERATOR_STORES_DEPENDENCY_UNAVAILABLE"
    assert state_store_err["_meta"]["recordCounts"]["successfulTransactionNet"] == 0.0
    assert (
        type(state_store_err["_meta"]["recordCounts"]["successfulTransactionNet"])
        is float
    )
    summarize_spy.assert_not_called()


def test_operator_transaction_summary_matches_python_sum_for_large_repeated_decimals(
    tmp_path: Path,
    monkeypatch: Any,
) -> None:
    """Many repeated decimal amounts must not drift from the old Python sum().

    A running ``+=`` (or a per-row float8 SUM on PostgreSQL) accumulates
    rounding error: 50,000 x 123.45 gives 6172500.000005591 instead of the
    6172500.0 the operator read model produced from list_transactions.
    """

    succeeded_count = 50_000
    amount = 123.45

    def _seed_and_verify(bundle: Any) -> None:
        bundle.tenant_repository.save_tenant(
            Tenant(tenant_id="tenant-bulk", tenant_name="Tenant Bulk")
        )
        bundle.brand_repository.save_brand(
            Brand(
                brand_id="brand-bulk",
                tenant_id="tenant-bulk",
                brand_code="brand-bulk",
                brand_name="Brand Bulk",
            )
        )
        bundle.address_location_repository.save_address(
            AddressLocation(
                address_id="addr-bulk",
                raw_address="1 Bulk Rd",
                city="Taipei",
            )
        )
        bundle.store_repository.save_store(
            Store(
                store_id="store-bulk",
                tenant_id="tenant-bulk",
                brand_id="brand-bulk",
                store_name="Store Bulk",
                store_status="open",
                address_id="addr-bulk",
            )
        )
        rows = [
            Transaction(
                transaction_id=f"txn-bulk-{index:06d}",
                store_id="store-bulk",
                net_amount=amount,
                transaction_status="succeeded",
                source_system="pos",
            )
            for index in range(succeeded_count)
        ]
        rows.append(
            Transaction(
                transaction_id="txn-bulk-failed",
                store_id="store-bulk",
                net_amount=999.99,
                transaction_status="failed",
                source_system="pos",
            )
        )
        engine = getattr(bundle, "engine", None)
        if engine is not None:
            with engine.transaction():
                for txn in rows:
                    bundle.transaction_repository.save_transaction(txn)
        else:
            for txn in rows:
                bundle.transaction_repository.save_transaction(txn)

        scope = {"tenant_id": "tenant-bulk", "store_ids": ("store-bulk",)}
        # Oracle: the summation load_state performed over list_transactions.
        expected_net = float(
            sum(
                float(item.net_amount or 0.0)
                for item in bundle.transaction_repository.list_transactions(**scope)
                if str(item.transaction_status or "").strip().lower() == "succeeded"
            )
        )
        assert expected_net == 6172500.0

        count, net = bundle.transaction_repository.summarize_transactions(**scope)
        assert count == succeeded_count + 1
        assert net == expected_net
        assert type(net) is float

        list_transactions = Mock(wraps=bundle.transaction_repository.list_transactions)
        monkeypatch.setattr(
            bundle.transaction_repository,
            "list_transactions",
            list_transactions,
        )
        counts = OperatorLiveRepository(bundle).load_state(tenant_id="tenant-bulk")["_meta"][
            "recordCounts"
        ]
        assert counts["transactions"] == succeeded_count + 1
        assert counts["successfulTransactionNet"] == expected_net
        assert type(counts["successfulTransactionNet"]) is float
        list_transactions.assert_not_called()

    durable = _durable_bundle(tmp_path / "txn_bulk.sqlite3")
    try:
        _seed_and_verify(durable)
    finally:
        durable.engine.close()

    _seed_and_verify(_memory_bundle())
