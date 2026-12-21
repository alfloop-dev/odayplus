"""Tests for canonical Network geocode search (#1418) and adoption persistence (W11)."""

from __future__ import annotations

import uuid
from pathlib import Path
from typing import Any

import pytest
from fastapi import FastAPI, Request
from fastapi.testclient import TestClient

from apps.api.app.routes.operator_modules.network_listings import (
    create_network_listings_sub_router,
)
from modules.opsboard.application.network_listings import (
    NetworkListingConflict,
    NetworkListingGeocodeUnavailable,
    NetworkListingPolicyError,
    NetworkListingService,
)
from shared.auth import Principal, Role, Scope
from shared.infrastructure.persistence.document_store import SqliteDocumentStore
from shared.infrastructure.persistence.engine import SqliteEngine
from shared.infrastructure.persistence.operator_domains import TenantScopedDocumentStore
from shared.infrastructure.persistence.operator_network_listings import (
    DurableAssistedIntakeRepository,
)
from shared.infrastructure.persistence.repositories import DurableListingRepository

TENANT_A = str(uuid.UUID("11111111-1111-1111-1111-111111111111"))
TENANT_B = str(uuid.UUID("22222222-2222-2222-2222-222222222222"))
ACTOR_A = str(uuid.UUID("aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa"))
ACTOR_B = str(uuid.UUID("bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb"))


def _make_durable_service(db_path: Path, tenant_id: str) -> NetworkListingService:
    engine = SqliteEngine(db_path)
    store = TenantScopedDocumentStore(SqliteDocumentStore(engine), tenant_id)
    return NetworkListingService(
        listing_repository=DurableListingRepository(store),
        intake_repository=DurableAssistedIntakeRepository(store),
        seed_fixtures=False,
        tenant_id=tenant_id,
    )


def _clean_selected(provider: str = "geocode.primary_api", req_id: str = "req-1") -> dict[str, Any]:
    return {
        "latitude": 25.036,
        "longitude": 121.45,
        "precision": "rooftop",
        "confidence": 0.96,
        "provider": provider,
        "providerRequestId": req_id,
        "formattedAddress": "新北市新莊區興德路100號",
        "observedAt": "2026-12-21T00:00:00Z",
    }


def _adopt(
    svc: NetworkListingService, selected: dict[str, Any], address: str = "新北市新莊區興德路100號"
) -> dict[str, Any]:
    return svc.adopt_geocode(
        action="candidate_selected",
        address_raw=address,
        heat_zone_id="HZ-01",
        selected=selected,
        risk_summary="audited selection",
        actor_role_id="expansion_user",
        actor_name=ACTOR_A,
        idempotency_key="idem-adopt",
        correlation_id="corr-adopt",
    )


def _issue_result(svc: NetworkListingService, selected: dict[str, Any]) -> None:
    """Run the real search so ``selected`` is a result the service issued."""
    svc.search_geocode(
        address="新北市新莊區興德路100號",
        actor_role_id="expansion_user",
        actor_name=ACTOR_A,
        correlation_id="corr-issue",
        geocode_provider=lambda _address, _corr: {
            "results": [{
                "latitude": selected["latitude"],
                "longitude": selected["longitude"],
                "confidence": selected["confidence"],
                "precision": selected["precision"],
                "provider_id": selected["provider"],
                "provider_request_id": selected["providerRequestId"],
                "observed_at": selected["observedAt"],
            }],
        },
    )


def test_search_geocode_enforces_1418_billing_guard_and_filters_invalid_rows(tmp_path: Path) -> None:
    svc = _make_durable_service(tmp_path / "geocode.db", TENANT_A)
    calls: list[str] = []

    def provider(address: str, corr_id: str) -> dict[str, Any]:
        calls.append(address)
        return {
            "results": [
                {
                    "latitude": 25.036,
                    "longitude": 121.45,
                    "confidence": 0.95,
                    "precision": "rooftop",
                    "provider_id": "geocode.primary_api",
                },
                {"latitude": None, "longitude": 121.45, "provider_id": "geocode.primary_api"},
                {"latitude": 25.036, "longitude": 121.45, "provider_id": "mock"},
            ],
            "request_id": "req-search-1",
            "observed_at": "2026-12-21T00:00:00Z",
        }

    # Unconfigured provider raises 503-equivalent without fabricating coordinates.
    with pytest.raises(NetworkListingGeocodeUnavailable):
        svc.search_geocode(
            address="新北市新莊區興德路100號",
            actor_role_id="expansion_user",
            actor_name=ACTOR_A,
            correlation_id="corr-unconf",
            geocode_provider=None,
        )

    # Create triggers provider and drops invalid/untrusted rows.
    res = svc.search_geocode(
        address="新北市新莊區興德路100號",
        address_change_kind="create",
        actor_role_id="expansion_user",
        actor_name=ACTOR_A,
        correlation_id="corr-create",
        geocode_provider=provider,
    )
    assert len(res["results"]) == 1
    assert res["rejectedRowCount"] == 2
    assert len(calls) == 1

    # Unchanged normalized address (#1418) must NOT invoke provider.
    with pytest.raises(NetworkListingPolicyError, match="GEOCODE_BILLING_GUARD_UNCHANGED_ADDRESS"):
        svc.search_geocode(
            address="臺北市信義區松仁路96號1F",
            address_change_kind="modify",
            previous_address="台北市信義區松仁路96號",
            actor_role_id="expansion_user",
            actor_name=ACTOR_A,
            correlation_id="corr-unchanged",
            geocode_provider=provider,
        )
    assert len(calls) == 1

    # Unauthorized role denied before calling provider.
    with pytest.raises(PermissionError):
        svc.search_geocode(
            address="新北市新莊區興德路200號",
            address_change_kind="modify",
            previous_address="新北市新莊區興德路100號",
            actor_role_id="operations_manager",
            actor_name=ACTOR_A,
            correlation_id="corr-denied",
            geocode_provider=provider,
        )
    assert len(calls) == 1


def test_adopt_geocode_persists_across_reload_and_enforces_idempotency_and_tenant_isolation(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "adopt.db"
    _issue_result(_make_durable_service(db_path, TENANT_A), _clean_selected())
    # A separate instance adopts: the issued result must survive the request.
    svc = _make_durable_service(db_path, TENANT_A)

    created = svc.adopt_geocode(
        action="candidate_selected",
        address_raw="新北市新莊區興德路100號",
        heat_zone_id="HZ-01",
        selected=_clean_selected(),
        flags=[],
        requirement="auto_selectable",
        review_reason=None,
        review_acknowledged=False,
        risk_summary="audited selection",
        actor_role_id="expansion_user",
        actor_name=ACTOR_A,
        idempotency_key="idem-adopt-1",
        correlation_id="corr-adopt-1",
    )
    assert created["status"] == "adopted"
    assert created["created"] is True
    assert created["replayed"] is False
    cand_id = created["candidate"]["id"]
    assert created["candidate"]["score"] is None
    assert created["candidate"]["recommendation"] is None
    assert created["candidate"]["status"] == "missingdata"
    assert created["listing"]["hardRuleFailures"] is None

    # Replay with exact same key & payload does not create a second candidate.
    replayed = svc.adopt_geocode(
        action="candidate_selected",
        address_raw="新北市新莊區興德路100號",
        heat_zone_id="HZ-01",
        selected=_clean_selected(),
        flags=[],
        requirement="auto_selectable",
        review_reason=None,
        review_acknowledged=False,
        risk_summary="audited selection",
        actor_role_id="expansion_user",
        actor_name=ACTOR_A,
        idempotency_key="idem-adopt-1",
        correlation_id="corr-adopt-retry",
    )
    assert replayed["replayed"] is True
    assert replayed["candidate"]["id"] == cand_id

    # Same key with different payload raises conflict.
    with pytest.raises(NetworkListingConflict, match="IDEMPOTENCY_CONFLICT"):
        svc.adopt_geocode(
            action="candidate_selected",
            address_raw="新北市新莊區興德路200號",
            heat_zone_id="HZ-01",
            selected=_clean_selected(req_id="req-2"),
            flags=[],
            requirement="auto_selectable",
            review_reason=None,
            review_acknowledged=False,
            risk_summary="audited selection",
            actor_role_id="expansion_user",
            actor_name=ACTOR_A,
            idempotency_key="idem-adopt-1",
            correlation_id="corr-adopt-conflict",
        )

    # Reload service from disk and verify coordinates + provenance survive restart.
    reloaded = _make_durable_service(db_path, TENANT_A)
    reloaded._load_listings()
    reloaded._load_candidates()
    snap = reloaded.snapshot(tenant_id=TENANT_A)
    assert len(snap["candidates"]) == 1
    persisted = snap["candidates"][0]
    assert persisted["id"] == cand_id
    assert persisted["latitude"] == 25.036
    assert persisted["longitude"] == 121.45
    assert persisted["geocodePrecision"] == "rooftop"
    assert persisted["geocodeVersion"] == 1
    assert persisted["geocodeProvenance"]["provider"] == "geocode.primary_api"
    assert persisted["geocodeProvenance"]["providerRequestId"] == "req-1"

    # Cross-tenant snapshot must NOT see tenant A's candidate.
    other = _make_durable_service(db_path, TENANT_B)
    other._load_listings()
    other._load_candidates()
    assert other.snapshot(tenant_id=TENANT_B)["candidates"] == []


def test_adopt_geocode_rejects_untrusted_source_unauthorized_role_and_missing_review(
    tmp_path: Path,
) -> None:
    svc = _make_durable_service(tmp_path / "guards.db", TENANT_A)

    # Read-only auditor cannot adopt.
    with pytest.raises(PermissionError):
        svc.adopt_geocode(
            action="candidate_selected",
            address_raw="新北市新莊區興德路100號",
            heat_zone_id="HZ-01",
            selected=_clean_selected(),
            actor_role_id="auditor",
            actor_name=ACTOR_A,
            idempotency_key="idem-auditor",
            correlation_id="corr-auditor",
        )

    # Untrusted provider rejected without saving.
    with pytest.raises(NetworkListingPolicyError, match="GEOCODE_SOURCE_REQUIRED"):
        svc.adopt_geocode(
            action="candidate_selected",
            address_raw="新北市新莊區興德路100號",
            heat_zone_id="HZ-01",
            selected=_clean_selected(provider="mock"),
            actor_role_id="expansion_user",
            actor_name=ACTOR_A,
            idempotency_key="idem-mock",
            correlation_id="corr-mock",
        )

    # Low-confidence candidate requires explicit acknowledgement & reason.
    low = _clean_selected()
    low["confidence"] = 0.4
    _issue_result(svc, low)
    with pytest.raises(NetworkListingPolicyError, match="GEOCODE_REVIEW_REQUIRED"):
        svc.adopt_geocode(
            action="low_confidence_override",
            address_raw="新北市新莊區興德路100號",
            heat_zone_id="HZ-01",
            selected=low,
            flags=["low_geocode_confidence"],
            requirement="explicit_review_required",
            review_reason="short",
            review_acknowledged=True,
            risk_summary="override",
            actor_role_id="expansion_user",
            actor_name=ACTOR_A,
            idempotency_key="idem-low",
            correlation_id="corr-low",
        )

    # Rejection records audit only with zero candidates created.
    rejected = svc.adopt_geocode(
        action="search_rejected",
        address_raw="新北市新莊區興德路999號",
        heat_zone_id="HZ-01",
        selected=None,
        review_reason="新開發區尚未編定門牌，改由人工地段核對。",
        review_acknowledged=True,
        risk_summary="no coordinate persisted",
        actor_role_id="expansion_user",
        actor_name=ACTOR_A,
        idempotency_key="idem-reject",
        correlation_id="corr-reject",
    )
    assert rejected["status"] == "rejected"
    assert rejected["candidate"] is None
    assert svc.snapshot(tenant_id=TENANT_A)["candidates"] == []


@pytest.mark.parametrize(
    "change",
    [
        {"provider": "invented.provider"},
        {"providerRequestId": "never-issued"},
        {"latitude": 25.05},
        {"longitude": 121.5},
    ],
)
def test_adopt_geocode_refuses_coordinates_no_search_issued(
    tmp_path: Path, change: dict[str, Any]
) -> None:
    svc = _make_durable_service(tmp_path / "unissued.db", TENANT_A)
    _issue_result(svc, _clean_selected())
    with pytest.raises(NetworkListingPolicyError, match="not issued by a geocode search"):
        _adopt(svc, {**_clean_selected(), **change})
    assert svc.snapshot(tenant_id=TENANT_A)["candidates"] == []


def test_adopt_geocode_refuses_another_address_or_tenant(tmp_path: Path) -> None:
    db_path = tmp_path / "scope.db"
    svc = _make_durable_service(db_path, TENANT_A)
    _issue_result(svc, _clean_selected())
    with pytest.raises(NetworkListingPolicyError, match="not issued by a geocode search"):
        _adopt(svc, _clean_selected(), address="新北市新莊區興德路200號")
    with pytest.raises(NetworkListingPolicyError, match="not issued by a geocode search"):
        _adopt(_make_durable_service(db_path, TENANT_B), _clean_selected())
    for tenant in (TENANT_A, TENANT_B):
        reloaded = _make_durable_service(db_path, tenant)
        reloaded._load_candidates()
        assert reloaded.snapshot(tenant_id=tenant)["candidates"] == []


def test_adopt_geocode_reads_quality_from_the_issued_result(tmp_path: Path) -> None:
    svc = _make_durable_service(tmp_path / "quality.db", TENANT_A)
    _issue_result(svc, {**_clean_selected(), "confidence": 0.4})
    # The caller claims 0.96; the search recorded 0.4, so review stays required.
    with pytest.raises(NetworkListingPolicyError, match="GEOCODE_REVIEW_REQUIRED"):
        _adopt(svc, _clean_selected())


def test_geocode_http_routes_integration(tmp_path: Path) -> None:
    svc = _make_durable_service(tmp_path / "routes.db", TENANT_A)
    app = FastAPI()

    def noop_guard() -> None:
        return None

    @app.middleware("http")
    async def attach_principal(request: Request, call_next: Any) -> Any:
        role_hdr = request.headers.get("X-Test-Role", "expansion_user")
        role_map = {
            "expansion_user": Role.EXPANSION_USER,
            "auditor": Role.AUDITOR,
        }
        request.state.operator_principal = Principal(
            subject_id=ACTOR_A,
            roles=frozenset({role_map[role_hdr]}),
            scope=Scope(tenant_id=TENANT_A),
            authenticated=True,
        )
        return await call_next(request)

    def provider(address: str, corr_id: str) -> dict[str, Any]:
        return {
            "results": [
                {
                    "latitude": 25.036,
                    "longitude": 121.45,
                    "confidence": 0.96,
                    "precision": "rooftop",
                    "provider_id": "geocode.primary_api",
                    "provider_request_id": "req-http-1",
                }
            ],
            "request_id": "req-http-1",
            "observed_at": "2026-12-21T00:00:00Z",
        }

    app.include_router(
        create_network_listings_sub_router(
            svc,
            require_view_permission_fn=noop_guard,
            require_write_permission_fn=noop_guard,
            geocode_provider=provider,
        )
    )
    client = TestClient(app)

    # Auditor can search but cannot adopt.
    search_resp = client.post(
        "/network-listings/geocode/search",
        json={"address": "新北市新莊區興德路100號", "addressChangeKind": "create"},
        headers={"X-Test-Role": "auditor", "X-Correlation-Id": "corr-http-search"},
    )
    assert search_resp.status_code == 200
    assert len(search_resp.json()["results"]) == 1

    denied_adopt = client.post(
        "/network-listings/geocode/adopt",
        json={
            "action": "candidate_selected",
            "addressRaw": "新北市新莊區興德路100號",
            "heatZoneId": "HZ-01",
            "selected": _clean_selected(req_id="req-http-1"),
            "riskSummary": "audited",
        },
        headers={
            "X-Test-Role": "auditor",
            "Idempotency-Key": "idem-http-denied",
            "X-Correlation-Id": "corr-http-denied",
        },
    )
    assert denied_adopt.status_code == 403

    # Expansion user adopts and reads back the same candidate.
    adopt_resp = client.post(
        "/network-listings/geocode/adopt",
        json={
            "action": "candidate_selected",
            "addressRaw": "新北市新莊區興德路100號",
            "heatZoneId": "HZ-01",
            "selected": _clean_selected(req_id="req-http-1"),
            "riskSummary": "audited",
        },
        headers={
            "X-Test-Role": "expansion_user",
            "Idempotency-Key": "idem-http-1",
            "X-Correlation-Id": "corr-http-1",
        },
    )
    assert adopt_resp.status_code == 200
    payload = adopt_resp.json()
    assert payload["status"] == "adopted"
    assert payload["candidate"]["latitude"] == 25.036
    assert payload["candidate"]["geocodeProvenance"]["provider"] == "geocode.primary_api"
