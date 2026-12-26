"""Tests for canonical Network geocode search (#1418) and adoption persistence (W11)."""

from __future__ import annotations

import json
import uuid
from pathlib import Path
from typing import Any

import pytest
from fastapi import FastAPI, Request
from fastapi.testclient import TestClient

from apps.api.app.routes.operator_modules.network_listings import (
    approved_geocode_provider,
    create_network_listings_sub_router,
)
from modules.external_data.providers.live import (
    GeocodeProviderAuthError,
    GeocodeProviderTimeoutError,
)
from modules.opsboard.application.network_listings import (
    NetworkListingConflict,
    NetworkListingGeocodeUnavailable,
    NetworkListingPolicyError,
    NetworkListingService,
    search_geocode,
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
    search_geocode(
        svc,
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
        search_geocode(
        svc,
            address="新北市新莊區興德路100號",
            actor_role_id="expansion_user",
            actor_name=ACTOR_A,
            correlation_id="corr-unconf",
            geocode_provider=None,
        )

    # Create triggers provider and drops invalid/untrusted rows.
    res = search_geocode(
        svc,
        address="新北市新莊區興德路100號",
        actor_role_id="expansion_user",
        actor_name=ACTOR_A,
        correlation_id="corr-create",
        geocode_provider=provider,
    )
    assert len(res["results"]) == 1
    assert res["rejectedRowCount"] == 2
    assert len(calls) == 1

    # The canonical #1418 guard is covered by
    # test_search_billing_guard_compares_canonical_saved_address.

    # Unauthorized role denied before calling provider.
    with pytest.raises(PermissionError):
        search_geocode(
        svc,
            address="新北市新莊區興德路200號",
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


# --- W11 rework: approved provider wiring, server-side #1418, stable adoption ---


def _adopt_with(
    svc: NetworkListingService,
    selected: dict[str, Any],
    *,
    key: str,
    address: str = "新北市新莊區興德路100號",
) -> dict[str, Any]:
    return svc.adopt_geocode(
        action="candidate_selected",
        address_raw=address,
        heat_zone_id="HZ-01",
        selected=selected,
        risk_summary="audited selection",
        actor_role_id="expansion_user",
        actor_name=ACTOR_A,
        idempotency_key=key,
        correlation_id=f"corr-{key}",
    )


def test_retry_after_lost_response_replays_saved_candidate_not_409(tmp_path: Path) -> None:
    db_path = tmp_path / "lost-response.db"
    _issue_result(_make_durable_service(db_path, TENANT_A), _clean_selected())
    first = _adopt_with(
        _make_durable_service(db_path, TENANT_A),
        {**_clean_selected(), "observedAt": "2026-12-21T01:00:00.000Z"},
        key="idem-lost",
    )
    assert first["created"] is True

    # The browser never saw the response. The operator confirms again: the
    # audit event is rebuilt, so its timestamp differs, but the adoption is
    # the same one and must read back the saved candidate.
    retried = _adopt_with(
        _make_durable_service(db_path, TENANT_A),
        {**_clean_selected(), "observedAt": "2026-12-21T01:00:07.000Z"},
        key="idem-lost",
    )
    assert retried["replayed"] is True
    assert retried["candidate"]["id"] == first["candidate"]["id"]

    reloaded = _make_durable_service(db_path, TENANT_A)
    reloaded._load_candidates()
    assert [c["id"] for c in reloaded.snapshot(tenant_id=TENANT_A)["candidates"]] == [
        first["candidate"]["id"]
    ]


def test_search_billing_guard_compares_canonical_saved_address(tmp_path: Path) -> None:
    db_path = tmp_path / "billing.db"
    _issue_result(_make_durable_service(db_path, TENANT_A), _clean_selected())
    _adopt_with(_make_durable_service(db_path, TENANT_A), _clean_selected(), key="idem-saved")
    calls: list[str] = []

    def provider(address: str, corr_id: str) -> dict[str, Any]:
        calls.append(address)
        return {"results": [], "request_id": "req-x"}

    svc = _make_durable_service(db_path, TENANT_A)
    # The caller cannot claim a create (or omit the old address) to buy a
    # lookup for an address the tenant already saved.
    with pytest.raises(NetworkListingPolicyError, match="GEOCODE_BILLING_GUARD_UNCHANGED_ADDRESS"):
        search_geocode(
        svc,
            address="新北市新莊區興德路100號",
            actor_role_id="expansion_user",
            actor_name=ACTOR_A,
            correlation_id="corr-forged-create",
            geocode_provider=provider,
        )
    assert calls == []

    # A genuinely new address is billable; another tenant's saved address is
    # not this tenant's canonical state.
    search_geocode(
        svc,
        address="新北市新莊區興德路200號",
        actor_role_id="expansion_user",
        actor_name=ACTOR_A,
        correlation_id="corr-new",
        geocode_provider=provider,
    )
    search_geocode(
        _make_durable_service(db_path, TENANT_B),
        address="新北市新莊區興德路100號",
        actor_role_id="expansion_user",
        actor_name=ACTOR_B,
        correlation_id="corr-other-tenant",
        geocode_provider=provider,
    )
    assert calls == ["新北市新莊區興德路200號", "新北市新莊區興德路100號"]


def test_search_route_ignores_caller_change_kind_and_previous_address(tmp_path: Path) -> None:
    db_path = tmp_path / "route-billing.db"
    _issue_result(_make_durable_service(db_path, TENANT_A), _clean_selected())
    _adopt_with(_make_durable_service(db_path, TENANT_A), _clean_selected(), key="idem-route")
    calls: list[str] = []

    def provider(address: str, corr_id: str) -> dict[str, Any]:
        calls.append(address)
        return {"results": []}

    app = FastAPI()

    @app.middleware("http")
    async def attach_principal(request: Request, call_next: Any) -> Any:
        request.state.operator_principal = Principal(
            subject_id=ACTOR_A,
            roles=frozenset({Role.EXPANSION_USER}),
            scope=Scope(tenant_id=TENANT_A),
            authenticated=True,
        )
        return await call_next(request)

    app.include_router(
        create_network_listings_sub_router(
            _make_durable_service(db_path, TENANT_A),
            require_view_permission_fn=lambda: None,
            require_write_permission_fn=lambda: None,
            service_resolver=lambda _request: _make_durable_service(db_path, TENANT_A),
            geocode_provider=provider,
        )
    )
    client = TestClient(app)
    forged = client.post(
        "/network-listings/geocode/search",
        json={
            "address": "新北市新莊區興德路100號",
            "addressChangeKind": "modify",
            "previousAddress": "新北市新莊區興德路1號",
        },
        headers={"X-Correlation-Id": "corr-route-forged"},
    )
    assert forged.status_code == 422
    assert "GEOCODE_BILLING_GUARD_UNCHANGED_ADDRESS" in forged.json()["detail"]
    assert calls == []

    claimed_unchanged = client.post(
        "/network-listings/geocode/search",
        json={"address": "新北市新莊區興德路300號", "addressChangeKind": "unchanged"},
        headers={"X-Correlation-Id": "corr-route-new"},
    )
    assert claimed_unchanged.status_code == 200
    assert calls == ["新北市新莊區興德路300號"]


GEOCODE_ADDRESS = "新北市新莊區興德路100號"


class _RecordingGeocodeClient:
    def __init__(self, payload: dict[str, Any] | Exception) -> None:
        self.payload = payload
        self.addresses: list[str] = []

    def geocode(
        self,
        *,
        provider: Any,
        credential: Any,
        normalized_address: Any,
        correlation_id: str,
        retry_budget: int,
    ) -> dict[str, Any]:
        assert credential is not None and credential.value == "live-test-key"
        self.addresses.append(normalized_address.normalized_address)
        if isinstance(self.payload, Exception):
            raise self.payload
        return self.payload


_LIVE_ENV = {
    "ODP_EXTERNAL_PROVIDER_MODE": "live",
    "ODP_PRODUCTION_PROVIDER_IDS": "geocode.primary_api",
    "ODP_GEOCODE_PROVIDER_URL": "https://geocode.synthetic.invalid/v1",
    "ODP_GEOCODE_PROVIDER_API_KEY": "live-test-key",
}


def _adapter_payload(
    *,
    request_id: str = "req-live-mount",
    observed_at: str = "2026-12-21T00:00:00Z",
    **result_changes: Any,
) -> dict[str, Any]:
    return {
        "result": {
            "latitude": 25.036,
            "longitude": 121.45,
            "confidence": 0.96,
            "precision": "rooftop",
            "provider_id": "geocode.primary_api",
            "city": "新北市",
            "district": "新莊區",
            "formatted_address": GEOCODE_ADDRESS,
            **result_changes,
        },
        "request_id": request_id,
        "observed_at": observed_at,
    }


def _assert_no_config_leaked(text: str, *, allow_env_var_names: bool = False) -> None:
    assert "live-test-key" not in text
    assert "geocode.synthetic.invalid" not in text
    if not allow_env_var_names:
        assert "ODP_GEOCODE_PROVIDER_API_KEY" not in text
        assert "ODP_GEOCODE_PROVIDER_URL" not in text


def test_approved_geocode_provider_adapts_primary_geocode_provider() -> None:
    client = _RecordingGeocodeClient(_adapter_payload(request_id="req-live-1", confidence=0.95))
    payload = approved_geocode_provider(env=_LIVE_ENV, client=client)(
        "新北市新莊區興德路100號", "corr-live-1"
    )
    assert len(client.addresses) == 1
    [row] = payload["results"]
    assert row["latitude"] == 25.036 and row["longitude"] == 121.45
    assert row["provider_id"] == "geocode.primary_api"
    assert row["provider_request_id"] == "req-live-1"
    assert row["precision"] == "rooftop" and row["confidence"] == 0.95
    assert row["observed_at"].startswith("2026-12-21T00:00:00")

    # An empty or malformed upstream body yields no coordinates at all.
    assert approved_geocode_provider(env=_LIVE_ENV, client=_RecordingGeocodeClient({}))(
        "新北市新莊區興德路100號", "corr-live-2"
    )["results"] == []
    assert approved_geocode_provider(
        env=_LIVE_ENV, client=_RecordingGeocodeClient({"result": {"latitude": "x"}})
    )("新北市新莊區興德路100號", "corr-live-3")["results"] == []


@pytest.mark.parametrize(
    ("env", "code"),
    [
        ({}, "ODP-GEOCODER-UNCONFIGURED"),
        ({"ODP_EXTERNAL_PROVIDER_MODE": "fixture"}, "ODP-GEOCODER-UNCONFIGURED"),
        ({"ODP_EXTERNAL_PROVIDER_MODE": "disabled"}, "ODP-GEOCODER-UNCONFIGURED"),
        ({**_LIVE_ENV, "ODP_GEOCODE_PROVIDER_API_KEY": ""}, "ODP-GEOCODER-UNCONFIGURED"),
        ({**_LIVE_ENV, "ODP_GEOCODE_PROVIDER_AUTH_STATUS": "revoked"}, "ODP-GEOCODER-UNCONFIGURED"),
        ({**_LIVE_ENV, "ODP_GEOCODE_PROVIDER_URL": ""}, "ODP-GEOCODER-UNCONFIGURED"),
        ({**_LIVE_ENV, "ODP_GEOCODE_PROVIDER_URL": "http://geocode.synthetic.invalid/v1"},
         "ODP-GEOCODER-UNCONFIGURED"),
        ({**_LIVE_ENV, "ODP_PRODUCTION_PROVIDER_IDS": "poi.commercial_api"}, "ODP-GEOCODER-UNCONFIGURED"),
    ],
)
def test_approved_geocode_provider_refuses_without_live_source(
    env: dict[str, str], code: str
) -> None:
    # No fixture replay is ever served as product coordinates.
    with pytest.raises(NetworkListingGeocodeUnavailable, match=code):
        approved_geocode_provider(env=env)("新北市新莊區興德路100號", "corr-unconfigured")


def test_approved_geocode_provider_maps_upstream_failure_to_unavailable() -> None:
    client = _RecordingGeocodeClient(
        GeocodeProviderAuthError(
            "refused",
            provider_id="geocode.primary_api",
            correlation_id="corr-refused",
            code="unauthorized",
        )
    )
    with pytest.raises(NetworkListingGeocodeUnavailable, match="ODP-GEOCODER-UNAVAILABLE"):
        approved_geocode_provider(env=_LIVE_ENV, client=client)(
            "新北市新莊區興德路100號", "corr-refused"
        )
    assert len(client.addresses) == 1


def test_both_operator_network_listing_mounts_inject_approved_geocode_provider(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import apps.api.app.routes.operator_modules.network_listings as network_routes
    from apps.api.app.routes.operator import create_operator_router
    from modules.listing.infrastructure.repositories import InMemoryListingRepository

    captured: list[Any] = []
    original = network_routes.create_network_listings_sub_router

    def capture(*args: Any, **kwargs: Any) -> Any:
        captured.append(kwargs.get("geocode_provider"))
        return original(*args, **kwargs)

    monkeypatch.setattr(network_routes, "create_network_listings_sub_router", capture)
    create_operator_router()
    create_operator_router(listing_repository_for_tenant=lambda _tenant: InMemoryListingRepository())
    assert len(captured) == 2
    for provider in captured:
        assert getattr(provider, "approved_provider_id", None) == "geocode.primary_api"


def test_product_geocode_wiring_keeps_the_emgi_consumer_boundary() -> None:
    """Product consumers reach the provider only through the factory composition."""
    import json

    policy = json.loads(
        (Path(__file__).resolve().parents[2]
         / "delivery_toolchain/governance/emgi-consumer-boundary.json").read_text(encoding="utf-8")
    )
    root = Path(__file__).resolve().parents[2]
    for path in (
        "apps/api/app/routes/operator.py",
        "apps/api/app/routes/operator_modules/network_listings.py",
        "modules/opsboard/application/network_listings.py",
    ):
        text = (root / path).read_text(encoding="utf-8")
        for pattern in policy["forbidden_direct_reference_patterns"]:
            assert pattern not in text, f"{path} references {pattern}"


# --- Live mount: durable search/adopt through listing_resolver ---

LIVE_BASE = "/api/v1/operator/network-listings"


def _provider_row(**changes: Any) -> dict[str, Any]:
    return {
        "latitude": 25.036,
        "longitude": 121.45,
        "confidence": 0.96,
        "precision": "rooftop",
        "provider_id": "geocode.primary_api",
        "provider_request_id": "req-live-mount",
        "observed_at": "2026-12-21T00:00:00Z",
        **changes,
    }


def _live_client(
    db_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    provider: Any = None,
    *,
    geocode_client: Any | None = None,
    env: dict[str, str] | None = None,
) -> TestClient:
    """The real live router composition and its own ``listing_resolver``."""
    import apps.api.app.routes.operator_modules.network_listings as network_routes
    from apps.api.app.routes.operator import create_operator_router
    from shared.infrastructure.persistence.repositories import DurableDecisionStore

    if provider is None:
        provider = approved_geocode_provider(
            env=_LIVE_ENV if env is None else env,
            client=geocode_client,
        )
    monkeypatch.setattr(network_routes, "approved_geocode_provider", lambda: provider)
    store = SqliteDocumentStore(SqliteEngine(db_path))
    app = FastAPI()
    app.include_router(
        create_operator_router(
            document_store=store,
            require_live_data=True,
            allow_test_reset=True,
            listing_repository_for_tenant=lambda tenant: DurableListingRepository(
                TenantScopedDocumentStore(store, tenant)
            ),
            sitescore_decision_repository_for_tenant=lambda tenant: DurableDecisionStore(
                TenantScopedDocumentStore(store, tenant)
            ),
        ),
        prefix="/api/v1",
    )
    return TestClient(app)


def _live_headers(key: str | None = None, *, tenant: str = TENANT_A) -> dict[str, str]:
    headers = {
        "x-subject-id": ACTOR_A,
        "x-roles": "expansion_user,site_reviewer",
        "x-operator-role": "expansion-manager",
        "x-tenant-id": tenant,
        "x-correlation-id": f"corr-{key or 'read'}",
    }
    return {**headers, "Idempotency-Key": key} if key else headers


def _live_adopt_body(**changes: Any) -> dict[str, Any]:
    return {
        "action": "candidate_selected",
        "addressRaw": GEOCODE_ADDRESS,
        "heatZoneId": "HZ-01",
        "selected": _clean_selected(req_id="req-live-mount"),
        "riskSummary": "audited",
        **changes,
    }


def _geocode_audits(client: TestClient, *, tenant: str = TENANT_A) -> list[dict[str, Any]]:
    response = client.get(LIVE_BASE, headers=_live_headers(tenant=tenant))
    assert response.status_code == 200, response.text
    return [
        event for event in response.json()["auditEvents"] if event["action"].startswith("geocode.")
    ]


def test_live_mount_search_and_adopt_audits_survive_a_restart(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db_path = tmp_path / "live-mount.db"
    geo_client = _RecordingGeocodeClient(
        _adapter_payload(request_id="req-live-mount", confidence=0.96, precision="rooftop")
    )

    client = _live_client(db_path, monkeypatch, geocode_client=geo_client)
    searched = client.post(
        f"{LIVE_BASE}/geocode/search",
        json={"address": GEOCODE_ADDRESS},
        headers=_live_headers("live-search"),
    )
    assert searched.status_code == 200, searched.text
    [row] = searched.json()["results"]
    assert row["confidence"] == 0.96
    assert row["precision"] == "rooftop"
    assert row["provider_id"] == "geocode.primary_api"
    assert row["provider_request_id"] == "req-live-mount"
    assert len(geo_client.addresses) == 1
    _assert_no_config_leaked(searched.text)

    adopting = _live_client(db_path, monkeypatch, geocode_client=geo_client)
    cross_tenant = adopting.post(
        f"{LIVE_BASE}/geocode/adopt",
        json=_live_adopt_body(),
        headers=_live_headers("live-cross-tenant", tenant=TENANT_B),
    )
    assert cross_tenant.status_code == 422, cross_tenant.text
    assert "not issued by a geocode search" in cross_tenant.json()["detail"]
    assert adopting.get(LIVE_BASE, headers=_live_headers(tenant=TENANT_B)).json()["candidates"] == []
    assert _geocode_audits(adopting, tenant=TENANT_B) == []
    assert len(geo_client.addresses) == 1

    adopted = adopting.post(
        f"{LIVE_BASE}/geocode/adopt", json=_live_adopt_body(), headers=_live_headers("live-adopt")
    )
    assert adopted.status_code == 200, adopted.text
    adopted_body = adopted.json()
    assert adopted_body["status"] == "adopted"
    assert adopted_body["candidate"]["geocodeConfidence"] == 0.96
    assert adopted_body["candidate"]["geocodePrecision"] == "rooftop"
    assert adopted_body["geocodeReceipt"]["manualOverride"] is False
    assert adopted_body["geocodeReceipt"]["requirement"] == "auto_selectable"
    _assert_no_config_leaked(adopted.text)

    rejected = adopting.post(
        f"{LIVE_BASE}/geocode/adopt",
        json=_live_adopt_body(
            action="search_rejected",
            addressRaw="新北市新莊區興德路999號",
            selected=None,
            reviewReason="新開發區尚未編定門牌，改由人工地段核對。",
            reviewAcknowledged=True,
        ),
        headers=_live_headers("live-reject"),
    )
    assert rejected.status_code == 200, rejected.text

    reopened = _live_client(db_path, monkeypatch, geocode_client=geo_client)
    audits = _geocode_audits(reopened)
    assert [event["action"] for event in audits] == [
        "geocode.search_rejected",
        "geocode.adopt",
        "geocode.search",
    ]
    adopt_audit = audits[1]["metadata"]
    assert adopt_audit["confidence"] == 0.96
    assert adopt_audit["precision"] == "rooftop"
    assert adopt_audit["manualOverride"] is False
    assert adopt_audit["providerRequestId"] == "req-live-mount"
    assert _geocode_audits(reopened, tenant=TENANT_B) == []
    assert reopened.get(LIVE_BASE, headers=_live_headers(tenant=TENANT_B)).json()["candidates"] == []
    candidates = reopened.get(LIVE_BASE, headers=_live_headers()).json()["candidates"]
    [saved] = [row for row in candidates if row["id"] == adopted_body["candidate"]["id"]]
    assert (saved["latitude"], saved["longitude"]) == (25.036, 121.45)
    assert saved["geocodeConfidence"] == 0.96
    assert saved["geocodePrecision"] == "rooftop"
    assert saved["geocodeProvenance"]["confidence"] == 0.96
    assert saved["geocodeProvenance"]["provider"] == "geocode.primary_api"
    assert saved["geocodeProvenance"]["providerRequestId"] == "req-live-mount"
    assert saved["geocodeProvenance"]["manualOverride"] is False
    assert saved["geocodeProvenance"]["adminCheck"] == "matched"
    assert len(geo_client.addresses) == 1

    # A replay reads the receipt back; it neither duplicates the candidate nor the audit.
    replayed = reopened.post(
        f"{LIVE_BASE}/geocode/adopt", json=_live_adopt_body(), headers=_live_headers("live-adopt")
    )
    assert replayed.json()["replayed"] is True
    assert len(_geocode_audits(reopened)) == 3
    assert len(geo_client.addresses) == 1


def test_live_mount_low_confidence_adapter_enforces_server_quality_and_review_after_restart(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db_path = tmp_path / "live-low-confidence.db"
    geo_client = _RecordingGeocodeClient(
        _adapter_payload(request_id="req-live-low", confidence=0.4, precision="rooftop")
    )

    client = _live_client(db_path, monkeypatch, geocode_client=geo_client)
    searched = client.post(
        f"{LIVE_BASE}/geocode/search",
        json={"address": GEOCODE_ADDRESS},
        headers=_live_headers("live-low-search"),
    )
    assert searched.status_code == 200, searched.text
    [row] = searched.json()["results"]
    assert row["confidence"] == 0.4
    assert row["precision"] == "rooftop"
    assert row["provider_request_id"] == "req-live-low"
    assert len(geo_client.addresses) == 1
    _assert_no_config_leaked(searched.text)

    restarted = _live_client(db_path, monkeypatch, geocode_client=geo_client)
    spoofed_selected = _clean_selected(req_id="req-live-low")  # claims confidence 0.96
    review_reason = "已與現地門牌及地籍資料人工核對，確認為同一地點。"
    risk_summary = "low confidence 0.4 verified on site"

    rejected_cases = [
        ("live-low-spoofed", _live_adopt_body(selected=spoofed_selected)),
        (
            "live-low-no-ack",
            _live_adopt_body(
                action="low_confidence_override",
                selected=spoofed_selected,
                reviewAcknowledged=False,
                reviewReason="已與現地門牌及地籍資料核對完成。",
                riskSummary="low confidence reviewed",
            ),
        ),
        (
            "live-low-no-reason",
            _live_adopt_body(
                action="low_confidence_override",
                selected=spoofed_selected,
                reviewAcknowledged=True,
                reviewReason="",
                riskSummary="low confidence reviewed",
            ),
        ),
        (
            "live-low-short-reason",
            _live_adopt_body(
                action="low_confidence_override",
                selected=spoofed_selected,
                reviewAcknowledged=True,
                reviewReason="too short",
                riskSummary="low confidence reviewed",
            ),
        ),
        (
            "live-low-no-risk",
            _live_adopt_body(
                action="low_confidence_override",
                selected=spoofed_selected,
                reviewAcknowledged=True,
                reviewReason="已與現地門牌及地籍資料核對完成。",
                riskSummary="",
            ),
        ),
    ]
    for key, body in rejected_cases:
        resp = restarted.post(
            f"{LIVE_BASE}/geocode/adopt", json=body, headers=_live_headers(key)
        )
        assert resp.status_code == 422, f"{key}: {resp.status_code} {resp.text}"
        assert "GEOCODE_REVIEW_REQUIRED" in resp.json()["detail"]

    assert restarted.get(LIVE_BASE, headers=_live_headers()).json()["candidates"] == []
    assert [event["action"] for event in _geocode_audits(restarted)] == ["geocode.search"]
    assert len(geo_client.addresses) == 1

    # Cross-tenant adoption is rejected even with complete review fields.
    complete_review_body = _live_adopt_body(
        action="low_confidence_override",
        selected=spoofed_selected,
        reviewAcknowledged=True,
        reviewReason=review_reason,
        riskSummary=risk_summary,
    )
    cross_tenant = restarted.post(
        f"{LIVE_BASE}/geocode/adopt",
        json=complete_review_body,
        headers=_live_headers("live-low-cross-tenant", tenant=TENANT_B),
    )
    assert cross_tenant.status_code == 422, cross_tenant.text
    assert "not issued by a geocode search" in cross_tenant.json()["detail"]
    assert restarted.get(LIVE_BASE, headers=_live_headers(tenant=TENANT_B)).json()["candidates"] == []
    assert len(geo_client.addresses) == 1

    adopted = restarted.post(
        f"{LIVE_BASE}/geocode/adopt",
        json=complete_review_body,
        headers=_live_headers("live-low-approved"),
    )
    assert adopted.status_code == 200, adopted.text
    adopted_body = adopted.json()
    assert adopted_body["status"] == "adopted"
    assert adopted_body["created"] is True
    assert adopted_body["candidate"]["geocodeConfidence"] == 0.4
    receipt = adopted_body["geocodeReceipt"]
    assert receipt["confidence"] == 0.4
    assert receipt["manualOverride"] is True
    assert receipt["requirement"] == "explicit_review_required"
    assert receipt["reviewAcknowledged"] is True
    assert receipt["reviewReason"] == review_reason
    assert receipt["riskSummary"] == risk_summary
    _assert_no_config_leaked(adopted.text)

    reopened = _live_client(db_path, monkeypatch, geocode_client=geo_client)
    snapshot = reopened.get(LIVE_BASE, headers=_live_headers()).json()
    _assert_no_config_leaked(json.dumps(snapshot, ensure_ascii=False))
    [saved] = snapshot["candidates"]
    assert saved["geocodeConfidence"] == 0.4
    assert saved["geocodePrecision"] == "rooftop"
    prov = saved["geocodeProvenance"]
    assert prov["confidence"] == 0.4
    assert prov["manualOverride"] is True
    assert prov["requirement"] == "explicit_review_required"
    assert prov["reviewAcknowledged"] is True
    assert prov["reviewReason"] == review_reason
    assert prov["riskSummary"] == risk_summary
    assert prov["provider"] == "geocode.primary_api"
    assert prov["providerRequestId"] == "req-live-low"

    audits = _geocode_audits(reopened)
    assert [event["action"] for event in audits] == ["geocode.adopt", "geocode.search"]
    adopt_audit = audits[0]["metadata"]
    assert adopt_audit["confidence"] == 0.4
    assert adopt_audit["precision"] == "rooftop"
    assert adopt_audit["manualOverride"] is True
    assert adopt_audit["provider"] == "geocode.primary_api"
    assert adopt_audit["providerRequestId"] == "req-live-low"
    assert _geocode_audits(reopened, tenant=TENANT_B) == []
    assert reopened.get(LIVE_BASE, headers=_live_headers(tenant=TENANT_B)).json()["candidates"] == []

    # #1418 billing guard still blocks re-search after restart with zero extra queries.
    researched = reopened.post(
        f"{LIVE_BASE}/geocode/search",
        json={"address": GEOCODE_ADDRESS},
        headers=_live_headers("live-low-research"),
    )
    assert researched.status_code == 422, researched.text
    assert "GEOCODE_BILLING_GUARD_UNCHANGED_ADDRESS" in researched.json()["detail"]
    assert len(geo_client.addresses) == 1


def test_live_mount_looks_up_outside_the_tenant_lock_and_transaction(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from concurrent.futures import ThreadPoolExecutor

    db_path = tmp_path / "live-lock.db"
    other_writes: list[int] = []

    def provider(_address: str, _corr: str) -> dict[str, Any]:
        # While the provider answers, another request of the same tenant must
        # be able to take the tenant lock and commit its own write.
        with ThreadPoolExecutor(max_workers=1) as pool:
            response = pool.submit(
                client.post,
                f"{LIVE_BASE}/geocode/adopt",
                json=_live_adopt_body(
                    action="search_rejected",
                    addressRaw="新北市新莊區興德路999號",
                    selected=None,
                    reviewReason="新開發區尚未編定門牌，改由人工地段核對。",
                    reviewAcknowledged=True,
                ),
                headers=_live_headers("live-concurrent"),
            ).result(timeout=20)
        other_writes.append(response.status_code)
        return {"results": [_provider_row()]}

    client = _live_client(db_path, monkeypatch, provider)
    searched = client.post(
        f"{LIVE_BASE}/geocode/search",
        json={"address": GEOCODE_ADDRESS},
        headers=_live_headers("live-search"),
    )
    assert searched.status_code == 200, searched.text
    assert other_writes == [200]
    assert [event["action"] for event in _geocode_audits(client)] == [
        "geocode.search",
        "geocode.search_rejected",
    ]


@pytest.mark.parametrize(
    ("response", "env", "expected_calls", "expected_prefix", "expected_fragment", "allow_env_var_names"),
    [
        pytest.param(
            GeocodeProviderAuthError(
                "refused live-test-key https://geocode.synthetic.invalid/v1",
                provider_id="geocode.primary_api",
                correlation_id="corr-auth",
                code="unauthorized",
            ),
            _LIVE_ENV,
            1,
            "ODP-GEOCODER-UNAVAILABLE",
            "(unauthorized)",
            False,
            id="auth_refused",
        ),
        pytest.param(
            GeocodeProviderTimeoutError(
                "timeout https://geocode.synthetic.invalid/v1",
                provider_id="geocode.primary_api",
                correlation_id="corr-timeout",
                code="timeout",
            ),
            _LIVE_ENV,
            1,
            "ODP-GEOCODER-UNAVAILABLE",
            "(timeout)",
            False,
            id="timeout",
        ),
        pytest.param(
            _adapter_payload(),
            {**_LIVE_ENV, "ODP_GEOCODE_PROVIDER_AUTH_STATUS": "revoked"},
            0,
            "ODP-GEOCODER-UNCONFIGURED",
            "NATIVE_GEO_PROVIDER_VALIDATION_REFUSED",
            True,
            id="revoked_credential",
        ),
    ],
)
def test_live_mount_records_failed_and_refused_searches(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    response: dict[str, Any] | Exception,
    env: dict[str, str],
    expected_calls: int,
    expected_prefix: str,
    expected_fragment: str,
    allow_env_var_names: bool,
) -> None:
    db_path = tmp_path / "live-rejected.db"
    geo_client = _RecordingGeocodeClient(response)

    client = _live_client(db_path, monkeypatch, geocode_client=geo_client, env=env)
    failed = client.post(
        f"{LIVE_BASE}/geocode/search",
        json={"address": GEOCODE_ADDRESS},
        headers=_live_headers("live-failed"),
    )
    assert failed.status_code == 503, failed.text
    detail = failed.json()["detail"]
    assert expected_prefix in detail
    assert expected_fragment in detail
    assert len(geo_client.addresses) == expected_calls
    _assert_no_config_leaked(failed.text, allow_env_var_names=allow_env_var_names)

    reopened = _live_client(db_path, monkeypatch, geocode_client=geo_client, env=env)
    [event] = _geocode_audits(reopened)
    assert event["action"] == "geocode.search_rejected"
    assert expected_prefix in event["metadata"]["reason"]
    assert expected_fragment in event["metadata"]["reason"]
    _assert_no_config_leaked(
        json.dumps(event, ensure_ascii=False), allow_env_var_names=allow_env_var_names
    )
    assert _geocode_audits(reopened, tenant=TENANT_B) == []

    # Nothing was issued, so neither tenant can adopt.
    for tenant, key in ((TENANT_A, "live-none"), (TENANT_B, "live-none-other")):
        adopted = reopened.post(
            f"{LIVE_BASE}/geocode/adopt",
            json=_live_adopt_body(),
            headers=_live_headers(key, tenant=tenant),
        )
        assert adopted.status_code == 422, adopted.text
        assert "not issued by a geocode search" in adopted.json()["detail"]
        assert reopened.get(LIVE_BASE, headers=_live_headers(tenant=tenant)).json()["candidates"] == []
    assert len(geo_client.addresses) == expected_calls


def test_live_mount_failed_adoption_save_rolls_back_every_row(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from shared.infrastructure.persistence.operator_domains import (
        DurableOperatorDomainStateRepository,
    )

    db_path = tmp_path / "live-rollback.db"
    client = _live_client(db_path, monkeypatch, lambda *_: {"results": [_provider_row()]})
    client.post(
        f"{LIVE_BASE}/geocode/search",
        json={"address": GEOCODE_ADDRESS},
        headers=_live_headers("live-search"),
    )
    with monkeypatch.context() as patch:
        def refuse(*_args: Any, **_kwargs: Any) -> None:
            raise RuntimeError("synthetic aggregate failure")

        patch.setattr(DurableOperatorDomainStateRepository, "save", refuse)
        failed = client.post(
            f"{LIVE_BASE}/geocode/adopt", json=_live_adopt_body(), headers=_live_headers("live-adopt")
        )
    assert failed.status_code == 503
    snapshot = client.get(LIVE_BASE, headers=_live_headers()).json()
    assert not [row for row in snapshot["candidates"] if row["id"].startswith("CS-GEO-")]
    assert [event["action"] for event in _geocode_audits(client)] == ["geocode.search"]


# --- Server-side admin level check ---


@pytest.mark.parametrize(
    ("stated", "check"),
    [
        # Cross-city and cross-district coordinates, high confidence, rooftop.
        ({"admin_city": "桃園市", "admin_district": "桃園區"}, "mismatch"),
        ({"city": "新北市", "district": "板橋區"}, "mismatch"),
        # No admin fields, but the provider's own address names another place.
        ({"formatted_address": "330桃園市桃園區興德路100號"}, "mismatch"),
        ({"admin_city": "新北市", "admin_district": "新莊區"}, "matched"),
        ({"formatted_address": "242台灣新北市新莊區興德路100號"}, "matched"),
        # Nothing stated: not a mismatch (the ingestion pipeline's rule), and
        # never reported as a match either.
        ({}, "unverified"),
    ],
)
def test_adoption_checks_admin_levels_on_the_server(
    tmp_path: Path, stated: dict[str, str], check: str
) -> None:
    row = {key: value for key, value in _provider_row().items() if key != "observed_at"}
    # Through the real provider adapter, whose candidate fills an unstated
    # admin level from the searched address.
    provider = approved_geocode_provider(
        env=_LIVE_ENV,
        client=_RecordingGeocodeClient({
            "result": {**row, **stated}, "request_id": "req-1", "observed_at": "2026-12-21T00:00:00Z",
        }),
    )
    db_path = tmp_path / "admin.db"
    searched = search_geocode(
        _make_durable_service(db_path, TENANT_A),
        address=GEOCODE_ADDRESS,
        actor_role_id="expansion_user",
        actor_name=ACTOR_A,
        correlation_id="corr-admin",
        geocode_provider=provider,
    )
    svc = _make_durable_service(db_path, TENANT_A)
    if check == "mismatch":
        # The browser claims a clean result; the server still demands review.
        with pytest.raises(NetworkListingPolicyError, match="GEOCODE_REVIEW_REQUIRED"):
            _adopt(svc, _clean_selected())
        assert svc.snapshot(tenant_id=TENANT_A)["candidates"] == []
        adopted = svc.adopt_geocode(
            action="low_confidence_override",
            address_raw=GEOCODE_ADDRESS,
            heat_zone_id="HZ-01",
            selected=_clean_selected(),
            review_reason="已與地政資料人工核對為同一地點。",
            review_acknowledged=True,
            risk_summary="admin mismatch reviewed",
            actor_role_id="expansion_user",
            actor_name=ACTOR_A,
            idempotency_key="idem-reviewed",
            correlation_id="corr-reviewed",
        )
    else:
        adopted = _adopt(svc, _clean_selected())
    receipt = adopted["geocodeReceipt"]
    assert receipt["adminCheck"] == check
    assert ("admin_mismatch" in receipt["flags"]) is (check == "mismatch")
    assert receipt["manualOverride"] is (check == "mismatch")
    # The console assesses exactly the levels the server compared.
    [result] = searched["results"]
    assert (receipt["adminCity"], receipt["adminDistrict"]) == (
        result["admin_city"], result["admin_district"],
    )
    reloaded = _make_durable_service(db_path, TENANT_A)
    [saved] = reloaded.snapshot(tenant_id=TENANT_A)["candidates"]
    assert saved["geocodeProvenance"]["adminCheck"] == check


def test_adoption_saves_the_providers_address_not_the_browsers(tmp_path: Path) -> None:
    svc = _make_durable_service(tmp_path / "formatted.db", TENANT_A)
    search_geocode(
        svc,
        address=GEOCODE_ADDRESS,
        actor_role_id="expansion_user",
        actor_name=ACTOR_A,
        correlation_id="corr-formatted",
        geocode_provider=lambda *_: {"results": [_provider_row(
            provider_request_id="req-1", formatted_address="新北市新莊區興德路100號1樓",
        )]},
    )
    adopted = _adopt(svc, {**_clean_selected(), "formattedAddress": "台北市信義區松仁路1號"})
    assert adopted["candidate"]["address"] == "新北市新莊區興德路100號1樓"
