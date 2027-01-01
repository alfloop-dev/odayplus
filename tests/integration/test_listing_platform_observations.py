"""Integration verification test suite for ODP-LISTING-001.

Contract: `odayplus.assisted-listing-platform-bridge.v2`
Requires: `odayplus.market-data-facade.v2`, `emgi.property-observation.v1`

Acceptance criteria:
1. Keep Intake, Property, Listing, Revision, Correction, Identity, Review and Candidate Promotion in odayplus.
2. Import platform observations without creating a second listing authority.
3. Strict field precedence: Manual Correction > Normalized Intake > Platform Observation Raw.
4. Governed XLSX import matches and binds platform PropertyEntity identities (confidence >= 0.85).
5. Candidate promotion saga incorporates platform property observations and rent benchmarks with tenant isolation.
"""

from __future__ import annotations

import hashlib
from collections.abc import Iterator
from copy import deepcopy
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock

import pytest
from fastapi import FastAPI, Request
from fastapi.testclient import TestClient

from apps.api.app.routes.operator_modules.network_listings import (
    create_network_listings_sub_router,
)
from modules.external_data.application.assisted_intake import (
    RetrievalResult,
    effective_fields,
    match_listing,
    parse_snapshot,
)
from modules.external_data.application.market_data_facade import (
    MarketDataAuthorizationError,
    MarketDataFacade,
)
from modules.external_data.application.xlsx_import import (
    map_and_validate_rows,
)
from modules.external_data.infrastructure.data_platform_client import (
    DataPlatformClient,
    InMemoryDataPlatformTransport,
)
from modules.listing.application.platform_bridge import (
    BRIDGE_CONTRACT,
    BRIDGE_VERSION,
    AssistedListingPlatformBridge,
)
from modules.listing.application.promotion import PromotionService
from modules.listing.domain.identity_graph import IdentityGraph, SourceIdentity
from modules.listing.domain.intake_states import (
    Actor,
    DenialCode,
    DomainValidationError,
    PrincipalRole,
    TransitionContext,
)
from modules.listing.domain.models import (
    CandidateSiteDraft,
)
from modules.listing.infrastructure.repositories import InMemoryListingRepository
from modules.listing.tests.test_promotion_candidate_gate import _ExplicitTestDispatcher
from modules.opsboard.application import network_listings
from modules.opsboard.application.network_listings import NetworkListingService
from packages.oday_data_product_contracts_client.models.property_observation import (
    BenchmarkFallbackLevel,
    ListingStatus,
    ListingStatusHistory,
    PropertyEntity,
    PropertyListingObservation,
    PropertyObservationDocument,
    PropertyTier,
    RentBenchmark,
)
from shared.auth import DataClassification, Principal, Role, Scope
from shared.domain.models import AddressLocation, Listing
from shared.infrastructure.object_store.client import InMemoryObjectStore
from shared.infrastructure.persistence.document_store import SqliteDocumentStore
from shared.infrastructure.persistence.engine import SqliteEngine
from shared.infrastructure.persistence.operator_domains import TenantScopedDocumentStore
from shared.infrastructure.persistence.operator_network_listings import (
    DurableAssistedIntakeRepository,
)
from shared.infrastructure.persistence.repositories import DurableListingRepository

# ---------------------------------------------------------------------------
# Fixtures & Sample Platform Data
# ---------------------------------------------------------------------------

SAMPLE_PROPERTY_ENTITY = PropertyEntity(
    property_id="PROP-TPE-DAAN-001",
    county="台北市",
    district="大安區",
    normalized_address="台北市大安區復興南路二段100號",
    created_at="2026-07-01T00:00:00Z",
    updated_at="2026-07-15T00:00:00Z",
    h3_index="8928308281bffff",
    latitude=25.026,
    longitude=121.543,
    total_floors=7,
)

SAMPLE_LISTING_OBSERVATION = PropertyListingObservation(
    listing_obs_id="OBS-591-99881122",
    property_id="PROP-TPE-DAAN-001",
    source_listing_id="s591-99881122",
    channel="591",
    monthly_rent=48000.0,
    floor_area_ping=25.0,
    target_floor="1F",
    listing_status=ListingStatus.ACTIVE,
    observed_at="2026-07-15T08:00:00Z",
    first_seen_at="2026-07-01T00:00:00Z",
    last_seen_at="2026-07-15T08:00:00Z",
)

SAMPLE_RENT_BENCHMARK = RentBenchmark(
    benchmark_id="BM-DAAN-RETAIL-202607",
    period_year_month="2026-07",
    county="台北市",
    district="大安區",
    median_rent_per_ping=1920.0,
    p25_rent_per_ping=1650.0,
    p75_rent_per_ping=2200.0,
    sample_count=42,
    confidence_pct=0.92,
    fallback_level=BenchmarkFallbackLevel.CELL,
    property_tier=PropertyTier.RETAIL_STORE,
    created_at="2026-07-01T00:00:00Z",
    updated_at="2026-07-15T00:00:00Z",
)

SAMPLE_OBSERVATION_DOCUMENT = PropertyObservationDocument(
    created_at="2026-07-15T08:00:00Z",
    properties=[SAMPLE_PROPERTY_ENTITY],
    listing_observations=[SAMPLE_LISTING_OBSERVATION],
    status_histories=[
        ListingStatusHistory(
            listing_obs_id="OBS-591-99881122",
            property_id="PROP-TPE-DAAN-001",
            current_status=ListingStatus.ACTIVE,
            days_on_market=14.0,
            first_seen_at="2026-07-01T00:00:00Z",
            last_seen_at="2026-07-15T08:00:00Z",
        )
    ],
    # The facade derives ownership from the returned resource envelope.  Keep
    # this production-shaped fixture tenant-bound instead of relying on the
    # caller-supplied query tenant.
    metadata={"tenant_id": "tenant-a"},
)


def _build_transport() -> InMemoryDataPlatformTransport:
    transport = InMemoryDataPlatformTransport()
    transport.store_document(
        "emgi.property-observation.v1",
        "DOC-001",
        SAMPLE_OBSERVATION_DOCUMENT.to_dict(),
    )
    transport.store_document(
        "emgi.property-observation.v1",
        SAMPLE_PROPERTY_ENTITY.property_id,
        SAMPLE_OBSERVATION_DOCUMENT.to_dict(),
    )
    transport.store_document(
        "emgi.property-observation.v1",
        SAMPLE_LISTING_OBSERVATION.source_listing_id,
        SAMPLE_OBSERVATION_DOCUMENT.to_dict(),
    )
    transport.store_document(
        "emgi.property-observation.v1",
        SAMPLE_LISTING_OBSERVATION.listing_obs_id,
        SAMPLE_OBSERVATION_DOCUMENT.to_dict(),
    )
    return transport


def _authorized_principal(tenant_id: str = "tenant-a", role: Role = Role.EXPANSION_USER) -> Principal:
    return Principal(
        subject_id="user-expansion-1",
        roles=frozenset({role}),
        scope=Scope(tenant_id=tenant_id),
        authenticated=True,
    )


# ---------------------------------------------------------------------------
# Test Cases
# ---------------------------------------------------------------------------

def test_bridge_contract_constants_and_identity() -> None:
    """Verify that AssistedListingPlatformBridge exposes the required contract."""
    bridge = AssistedListingPlatformBridge()
    assert bridge.contract == BRIDGE_CONTRACT
    assert bridge.contract == "odayplus.assisted-listing-platform-bridge.v2"
    assert bridge.version == BRIDGE_VERSION
    assert bridge.version == "2.0.0"


def test_market_data_facade_authorized_property_observation_reads() -> None:
    """Verify authorized facade read of PropertyEntity, ListingObservation, and Document."""
    client = DataPlatformClient(transport=_build_transport())
    facade = MarketDataFacade(client=client)
    principal = _authorized_principal("tenant-a", Role.EXPANSION_USER)

    # 1. Read PropertyObservationDocument
    doc = facade.get_property_observation_document(
        listing_id="s591-99881122",
        tenant_id="tenant-a",
        principal=principal,
    )
    assert isinstance(doc, PropertyObservationDocument)
    assert len(doc.properties) == 1
    assert doc.properties[0].property_id == "PROP-TPE-DAAN-001"
    assert len(doc.listing_observations) == 1
    assert doc.listing_observations[0].listing_obs_id == "OBS-591-99881122"

    # 2. Read PropertyEntity
    prop = facade.get_property_entity(
        "PROP-TPE-DAAN-001",
        tenant_id="tenant-a",
        principal=principal,
    )
    assert isinstance(prop, PropertyEntity)
    assert prop.county == "台北市"
    assert prop.district == "大安區"

    # 3. Read ListingObservation
    obs = facade.get_listing_observation(
        "s591-99881122",
        tenant_id="tenant-a",
        principal=principal,
    )
    assert isinstance(obs, PropertyListingObservation)
    assert obs.monthly_rent == 48000.0
    assert obs.floor_area_ping == 25.0


def test_market_data_facade_authorization_and_tenant_isolation() -> None:
    """Verify that unauthorized roles and cross-tenant reads fail closed."""
    client = DataPlatformClient(transport=_build_transport())
    facade = MarketDataFacade(client=client)

    # 1. Unauthenticated / None principal
    with pytest.raises(MarketDataAuthorizationError) as exc_info:
        facade.get_property_entity("PROP-TPE-DAAN-001", principal=None)
    assert "Authentication required" in str(exc_info.value)

    # 2. Cross-tenant access denied
    attacker_principal = _authorized_principal("tenant-attacker", Role.EXPANSION_USER)
    with pytest.raises(MarketDataAuthorizationError) as exc_info:
        facade.get_property_entity(
            "PROP-TPE-DAAN-001",
            tenant_id="tenant-victim",
            principal=attacker_principal,
        )
    assert "Cross-tenant access denied" in str(exc_info.value)


def test_platform_bridge_reconciliation_and_identity_binding() -> None:
    """Verify AssistedListingPlatformBridge reconciles observations and binds identities in IdentityGraph."""
    client = DataPlatformClient(transport=_build_transport())
    facade = MarketDataFacade(client=client)
    identity_graph = IdentityGraph()
    bridge = AssistedListingPlatformBridge(facade=facade, identity_graph=identity_graph)
    principal = _authorized_principal("tenant-a", Role.EXPANSION_USER)

    # 1. Reconcile observation
    enrichment = bridge.reconcile_observation_for_listing(
        source_listing_id="s591-99881122",
        tenant_id="tenant-a",
        principal=principal,
    )
    assert enrichment is not None
    assert enrichment.property_id == "PROP-TPE-DAAN-001"
    assert enrichment.listing_obs_id == "OBS-591-99881122"
    assert enrichment.is_evidentiary is True

    # 2. Bind identity in IdentityGraph
    edge = bridge.reconcile_and_bind_identity(
        tenant_id="tenant-a",
        listing_id="LST-ODAY-001",
        property_id="PROP-TPE-DAAN-001",
        source_entity_id="s591-99881122",
        match_strategy="platform_observation",
        confidence=0.95,
    )
    assert edge.property_id == "PROP-TPE-DAAN-001"
    assert edge.listing_id == "LST-ODAY-001"
    assert edge.source.source_id == "platform.property_observation"
    assert edge.confidence == 0.95

    # Verify resolution in identity graph
    lineage = identity_graph.resolve_source(
        SourceIdentity("tenant-a", "platform.property_observation", "s591-99881122")
    )
    assert lineage.effective_property_id == "PROP-TPE-DAAN-001"


def test_assisted_intake_field_precedence_with_platform_observations() -> None:
    """Verify strict field precedence: Manual Correction > Normalized Intake > Platform Observation Raw."""
    raw_snapshot = {
        "source_listing_id": "s591-99881122",
        "address_raw": "台北市大安區復興南路二段100號1F",
        "rent_amount": 48000.0,
        "area_ping": 25.0,
        "floor": "1F",
        "listing_type": "店面",
        "listing_status": "active",
        "confidence": 0.90,
        "property_id": "PROP-TPE-DAAN-001",
    }
    retrieval = RetrievalResult(
        snapshot_id="SNAP-TEST-001",
        captured_at="2026-07-15T08:00:00Z",
        raw=raw_snapshot,
    )

    # 1. Parse snapshot
    fields = parse_snapshot(retrieval)
    assert fields["address"]["normalizedValue"] == "台北市大安區復興南路二段100號"
    assert fields["rent"]["normalizedValue"] == 48000.0
    assert fields["areaPing"]["normalizedValue"] == 25.0
    assert fields["propertyId"]["normalizedValue"] == "PROP-TPE-DAAN-001"

    # Effective fields before correction -> uses normalized values
    effective_before = effective_fields(fields)
    assert effective_before["rent"] == 48000.0
    assert effective_before["address"] == "台北市大安區復興南路二段100號"

    # 2. Apply manual correction to rent (operator negotiated rent down to 45000)
    fields["rent"]["correctedValue"] = 45000.0
    fields["rent"]["correctionReason"] = "現場洽詢屋主同意降價至 45,000"

    # Effective fields after correction -> manual correction strictly wins
    effective_after = effective_fields(fields)
    assert effective_after["rent"] == 45000.0
    assert effective_after["rent"] != fields["rent"]["sourceValue"]

    # 3. Match listing with corrected values against existing corpus
    existing_listings = [
        {
            "id": "LST-EXISTING-001",
            "sourceId": "SRC-591",
            "sourceListingId": "s591-99881122",
            "canonicalUrl": "",
            "address": "台北市大安區復興南路二段100號",
            "rentPerMonth": 48000.0,
            "areaPing": 25.0,
            "floor": "1F",
            "contentFingerprint": "old_fingerprint",
        }
    ]
    match = match_listing(
        values=effective_after,
        canonical_url="",
        source_id="SRC-591",
        fingerprint="new_fingerprint_45k",
        listings=existing_listings,
    )
    # Same provider ID with changed rent is classified as REVISION, preserving single listing authority
    assert match.outcome == "REVISION"
    assert match.target_listing_id == "LST-EXISTING-001"
    assert "租金" in match.summary


def test_xlsx_import_matches_platform_property_entities() -> None:
    """Verify governed XLSX import matches and binds platform PropertyEntity when confidence >= 0.85."""
    known_properties = {
        "台北市大安區復興南路二段100號": ("PROP-TPE-DAAN-001", 1.0),
        "台北市大安區復興南路二段102號": ("PROP-TPE-DAAN-002", 0.90),
        "新北市板橋區府中路50號": ("PROP-NWT-BANQIAO-001", 0.80),  # Below 0.85 threshold
    }

    def property_resolver(norm_address: str) -> tuple[str | None, float]:
        return known_properties.get(norm_address, (None, 0.0))

    raw_rows = [
        {
            "_row_index": 1,
            "地址": "台北市大安區復興南路二段100號1F",
            "租金": "45000",
            "坪數": "25",
            "樓層": "1F",
        },
        {
            "_row_index": 2,
            "地址": "台北市大安區復興南路二段102號1F",
            "租金": "50000",
            "坪數": "20",
            "樓層": "1F",
        },
        {
            "_row_index": 3,
            "地址": "新北市板橋區府中路50號1F",
            "租金": "35000",
            "坪數": "18",
            "樓層": "1F",
        },
    ]

    mapping, valid_rows, row_errors = map_and_validate_rows(
        raw_rows,
        property_resolver=property_resolver,
    )

    assert len(row_errors) == 0
    assert len(valid_rows) == 3

    # Row 1: exact match (confidence 1.0 >= 0.85) -> bound
    assert valid_rows[0]["platform_property_id"] == "PROP-TPE-DAAN-001"
    assert valid_rows[0]["property_match_confidence"] == 1.0

    # Row 2: high confidence match (0.90 >= 0.85) -> bound
    assert valid_rows[1]["platform_property_id"] == "PROP-TPE-DAAN-002"
    assert valid_rows[1]["property_match_confidence"] == 0.90

    # Row 3: low confidence match (0.80 < 0.85) -> NOT bound
    assert "platform_property_id" not in valid_rows[2]


def test_candidate_promotion_saga_with_platform_observations_and_benchmarks() -> None:
    """Verify Candidate Promotion saga incorporates platform observation metadata and RentBenchmark."""
    # Setup in-memory repositories
    listing_repo = InMemoryListingRepository()

    intake_repo = MagicMock()
    intake_repo.get_listing_intake.return_value = {
        "intakeId": "IN-001",
        "tenantId": "tenant-a",
        "matchResult": {"targetListingId": "LST-001"},
    }

    promo_repo = MagicMock()
    promotions_store: dict[str, Any] = {}
    promo_repo.list_promotions.side_effect = lambda: list(promotions_store.values())
    promo_repo.get_promotion.side_effect = lambda pid: promotions_store.get(pid)
    promo_repo.save_promotion.side_effect = lambda p: promotions_store.update({p["promotion_decision_id"]: p})

    promotion_service = PromotionService(
        promotion_repository=promo_repo,
        listing_repository=listing_repo,
        intake_repository=intake_repo,
    )

    # Create listing with platform observation and rent benchmark metadata
    address = AddressLocation(
        address_id="ADDR-001",
        raw_address="台北市大安區復興南路二段100號",
        normalized_address="台北市大安區復興南路二段100號",
        geocode_confidence=0.95,
        h3_res_9="8928308281bffff",
    )
    listing = Listing(
        listing_id="LST-001",
        source_listing_id="s591-99881122",
        source_id="SRC-591",
        address_id="ADDR-001",
        rent_amount=45000.0,
        area_ping=25.0,
        floor="1F",
        listing_status="active",
        confidence=0.95,
        tenant_id="tenant-a",
    )

    from apps.api.app.routes.listings import ListingAdapterWrapper, V1ListingRepositoryAdapter
    from modules.listing.domain.models import ListingDedupKey

    key = ListingDedupKey(
        source_id=listing.source_id,
        source_listing_id=listing.source_listing_id,
        normalized_address=address.normalized_address,
        rent_amount=listing.rent_amount,
        area_ping=listing.area_ping,
    )
    listing_repo.save_listing(listing, address, key)

    listing_dict = {
        "id": "LST-001",
        "listing_id": "LST-001",
        "source_listing_id": "s591-99881122",
        "source_id": "SRC-591",
        "address": "台北市大安區復興南路二段100號",
        "address_id": "ADDR-001",
        "rent_amount": 45000.0,
        "rentPerMonth": 45000.0,
        "area_ping": 25.0,
        "areaPing": 25.0,
        "floor": "1F",
        "status": "active",
        "h3_index": "8928308281bffff",
        "h3Index": "8928308281bffff",
        "geocode_confidence": 0.95,
        "geocodeConfidence": 0.95,
        "hardRuleFailures": [],
        "property_id": "PROP-TPE-DAAN-001",
        "listing_obs_id": "OBS-591-99881122",
        "rent_benchmark": SAMPLE_RENT_BENCHMARK.to_dict(),
        "rent_benchmark_median": 1920.0,
        "rent_benchmark_p25": 1650.0,
        "rent_benchmark_p75": 2200.0,
        "rent_benchmark_sample_count": 42,
        "rent_benchmark_id": "BM-DAAN-RETAIL-202607",
    }

    adapted_listing_repo = V1ListingRepositoryAdapter(listing_repo)
    adapted_listing_repo.get_listing = MagicMock(return_value=ListingAdapterWrapper(listing_dict))
    promotion_service = PromotionService(
        promotion_repository=promo_repo,
        listing_repository=adapted_listing_repo,
        intake_repository=intake_repo,
        score_dispatcher=_ExplicitTestDispatcher(),
    )

    # 1. Proposer requests promotion
    proposer_actor = Actor(
        actor_id="user-proposer",
        role=PrincipalRole.EXPANSION_STAFF,
        tenant_id="tenant-a",
    )
    propose_ctx = TransitionContext(
        actor=proposer_actor,
        idempotency_key="idemp-promo-req-001",
        correlation_id="corr-promo-001",
    )

    promo = promotion_service.request_promotion(
        intake_id="IN-001",
        target_format_code="ODAY_G2",
        reason="符合 G2 標準店型且租金低於市場基準中位數",
        gate_snapshot_sha256="a" * 64,
        context=propose_ctx,
    )
    assert promo["status"] == "PENDING_REVIEW"
    promo_id = promo["promotion_decision_id"]

    # 2. Reviewer approves promotion
    reviewer_actor = Actor(
        actor_id="user-reviewer",
        role=PrincipalRole.EXPANSION_MANAGER,
        tenant_id="tenant-a",
    )
    review_ctx = TransitionContext(
        actor=reviewer_actor,
        idempotency_key="idemp-promo-rev-001",
        correlation_id="corr-promo-001",
    )

    completed_promo = promotion_service.review_promotion(
        promotion_decision_id=promo_id,
        decision="APPROVE",
        reason="審核通過：商圈效益優異，核准立案為候選點",
        risk_acknowledged=True,
        context=review_ctx,
    )
    assert completed_promo["status"] == "SCORE_QUEUED"

    # 3. Verify that CandidateSiteDraft in repo captured observation & benchmark fields
    candidates = listing_repo.list_candidates()
    assert len(candidates) == 1
    cand = candidates[0]
    assert isinstance(cand, CandidateSiteDraft)
    assert cand.property_entity_id == "PROP-TPE-DAAN-001"
    assert cand.listing_observation_id == "OBS-591-99881122"
    assert cand.rent_benchmark_median == 1920.0
    assert cand.rent_benchmark_p25 == 1650.0
    assert cand.rent_benchmark_p75 == 2200.0
    assert cand.rent_benchmark_sample_count == 42
    assert cand.rent_benchmark_id == "BM-DAAN-RETAIL-202607"

    # Verify to_card_dict contains observation fields
    card = cand.to_card_dict()
    assert card["propertyId"] == "PROP-TPE-DAAN-001"
    assert card["listingObsId"] == "OBS-591-99881122"
    assert card["rentBenchmarkMedian"] == 1920.0
    assert card["rentBenchmarkSampleCount"] == 42


def test_candidate_promotion_tenant_isolation_mismatch() -> None:
    """Verify that promotion request across different tenants is rejected."""
    intake_repo = MagicMock()
    intake_repo.get_listing_intake.return_value = {
        "intakeId": "IN-002",
        "tenantId": "tenant-victim",
        "matchResult": {"targetListingId": "LST-002"},
    }
    promo_repo = MagicMock()
    promo_repo.list_promotions.return_value = []

    service = PromotionService(
        promotion_repository=promo_repo,
        listing_repository=MagicMock(),
        intake_repository=intake_repo,
    )

    attacker_actor = Actor(
        actor_id="user-attacker",
        role=PrincipalRole.EXPANSION_STAFF,
        tenant_id="tenant-attacker",
    )
    ctx = TransitionContext(
        actor=attacker_actor,
        idempotency_key="idemp-attack-001",
    )

    with pytest.raises(DomainValidationError) as exc_info:
        service.request_promotion(
            intake_id="IN-002",
            target_format_code="ODAY_G2",
            reason="Illegal cross-tenant attempt",
            gate_snapshot_sha256="b" * 64,
            context=ctx,
        )
    assert exc_info.value.code == DenialCode.TENANT_SCOPE_DENIED


def test_platform_bridge_selects_matching_observation_from_multi_item_document() -> None:
    """Verify bridge selects the requested listing/property/history rather than the first item."""
    other_prop = PropertyEntity(
        property_id="PROP-TPE-OTHER-002",
        county="台北市",
        district="信義區",
        normalized_address="台北市信義區松壽路1號",
        created_at="2026-07-01T00:00:00Z",
        updated_at="2026-07-15T00:00:00Z",
        h3_index="8928308280fffff",
        latitude=25.033,
        longitude=121.565,
        total_floors=5,
    )
    other_obs = PropertyListingObservation(
        listing_obs_id="OBS-591-OTHER",
        property_id="PROP-TPE-OTHER-002",
        source_listing_id="s591-other",
        channel="591",
        monthly_rent=88000.0,
        floor_area_ping=35.0,
        target_floor="1F",
        listing_status=ListingStatus.ACTIVE,
        observed_at="2026-07-15T08:00:00Z",
        first_seen_at="2026-07-01T00:00:00Z",
        last_seen_at="2026-07-15T08:00:00Z",
    )
    other_hist = ListingStatusHistory(
        listing_obs_id="OBS-591-OTHER",
        property_id="PROP-TPE-OTHER-002",
        current_status=ListingStatus.ACTIVE,
        days_on_market=7.0,
        first_seen_at="2026-07-01T00:00:00Z",
        last_seen_at="2026-07-15T08:00:00Z",
    )
    target_hist = SAMPLE_OBSERVATION_DOCUMENT.status_histories[0]
    multi_doc = PropertyObservationDocument(
        created_at=SAMPLE_OBSERVATION_DOCUMENT.created_at,
        properties=[other_prop, SAMPLE_PROPERTY_ENTITY],
        listing_observations=[other_obs, SAMPLE_LISTING_OBSERVATION],
        status_histories=[other_hist, target_hist],
        metadata={"tenant_id": "tenant-a"},
    )
    transport = InMemoryDataPlatformTransport()
    transport.store_document("emgi.property-observation.v1", "DOC-MULTI", multi_doc.to_dict())
    facade = MarketDataFacade(client=DataPlatformClient(transport=transport), enforce_auth=True)
    bridge = AssistedListingPlatformBridge(facade=facade)
    principal = _authorized_principal("tenant-a", Role.EXPANSION_USER)

    enrichment = bridge.reconcile_observation_for_listing(
        listing_id="OBS-591-99881122",
        tenant_id="tenant-a",
        principal=principal,
    )
    assert enrichment is not None
    assert enrichment.listing_obs_id == "OBS-591-99881122"
    assert enrichment.listing_observation.monthly_rent == 48000.0
    assert enrichment.property_id == "PROP-TPE-DAAN-001"
    assert enrichment.status_history is not None
    assert enrichment.status_history.listing_obs_id == "OBS-591-99881122"

    by_source = bridge.reconcile_observation_for_listing(
        source_listing_id="s591-99881122",
        tenant_id="tenant-a",
        principal=principal,
    )
    assert by_source is not None
    assert by_source.listing_obs_id == "OBS-591-99881122"

    missing = bridge.reconcile_observation_for_listing(
        listing_id="OBS-DOES-NOT-EXIST",
        tenant_id="tenant-a",
        principal=principal,
    )
    assert missing is None


# ---------------------------------------------------------------------------
# Listing Radar photo and update history over HTTP and a reopened database
# (ODP-LISTING-RADAR-PHOTOS-HISTORY-261221). Photos and sources are synthetic:
# no current source parser emits a photo field.
# ---------------------------------------------------------------------------

RADAR_TENANT = "00000000-0000-0000-0000-000000000001"
RADAR_OTHER_TENANT = "00000000-0000-0000-0000-000000000002"
RADAR_REVIEWER = "00000000-0000-0000-0000-000000000101"
RADAR_STAFF = "00000000-0000-0000-0000-000000000102"
RADAR_SUBMITTER = "00000000-0000-0000-0000-000000000103"
JPEG_A, JPEG_B, JPEG_C = (b"\xff\xd8\xff" + mark * 64 for mark in (b"a", b"b", b"c"))


def _digest(content: bytes) -> str:
    return hashlib.sha256(content).hexdigest()


def _radar_principal(
    subject: str = RADAR_REVIEWER,
    role: Role = Role.SITE_REVIEWER,
    tenant: str = RADAR_TENANT,
    clearance: DataClassification = DataClassification.CONFIDENTIAL,
    *,
    roles: frozenset[Role] | None = None,
    region_ids: frozenset[str] = frozenset(),
    brand_ids: frozenset[str] = frozenset(),
    heat_zone_ids: frozenset[str] = frozenset(),
) -> Principal:
    return Principal(
        subject_id=subject,
        roles=roles if roles is not None else frozenset({role}),
        authenticated=True,
        scope=Scope(
            tenant_id=tenant,
            region_ids=region_ids,
            brand_ids=brand_ids,
            heat_zone_ids=heat_zone_ids,
            clearance=clearance,
        ),
    )


class _Radar:
    """The actual routes and service over one SQLite file that can be reopened."""

    def __init__(self, path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        self.path, self.engine = path, SqliteEngine(path)
        self.objects = InMemoryObjectStore()
        self.principal = _radar_principal()
        self.writes = 0
        clock = iter(f"2026-12-01T00:00:{second:02d}Z" for second in range(60))
        monkeypatch.setattr(network_listings, "_now", lambda: next(clock))
        monkeypatch.setattr(NetworkListingService, "_get_snapshot_service",
                            lambda _self: SimpleNamespace(object_store=self.objects))
        app = FastAPI()

        @app.middleware("http")
        async def bind(request: Request, call_next: Any) -> Any:
            request.state.operator_principal = self.principal
            return await call_next(request)

        app.include_router(create_network_listings_sub_router(
            None, require_view_permission_fn=lambda: None, require_write_permission_fn=lambda: None,
            service_resolver=lambda _request: self.service(self.principal.tenant_id)))
        self.client = TestClient(app)

    def service(self, tenant: str) -> NetworkListingService:
        store = TenantScopedDocumentStore(SqliteDocumentStore(self.engine), tenant)
        return NetworkListingService(listing_repository=DurableListingRepository(store),
                                     intake_repository=DurableAssistedIntakeRepository(store),
                                     seed_fixtures=False, tenant_id=tenant)

    def reopen(self) -> None:
        self.engine.close()
        self.engine = SqliteEngine(self.path)

    def photo(self, content: bytes, *, tenant: str = RADAR_TENANT, **extra: Any) -> dict[str, Any]:
        key = f"tenants/{tenant}/listing-photos/{_digest(content)}.jpg"
        uri = f"gs://taiwan-snapshots/{key}"
        if key not in self.objects._objects.get("taiwan-snapshots", {}):
            self.objects.upload_object(tenant, "taiwan-snapshots", key, content, "image/jpeg")
        return {"object_uri": uri, "content_sha256": _digest(content), **extra}

    def submit(self, number: int, photos: Any = None, *, target: str | None = None, rent: float = 58000,
               tenant: str = RADAR_TENANT, address: str = "台北市信義區松仁路96號", source: str = "a") -> str:
        """Persist one parsed source update as the intake worker leaves it."""
        url = f"https://example.invalid/listing/{source}"
        values = {"providerListingId": f"provider-listing-{source}", "address": address, "rent": rent,
                  "areaPing": 23.25, "floor": "1F", "listingStatus": "active"}
        if photos is not None:
            values["photos"] = photos
        store = TenantScopedDocumentStore(SqliteDocumentStore(self.engine), tenant)
        intake_id = f"00000000-0000-0000-0000-00000000020{number}"
        DurableAssistedIntakeRepository(store).save_intake({
            "id": intake_id, "tenantId": tenant, "sourceId": f"provider-{source}", "heatZoneId": None,
            "originalUrl": url, "canonicalUrl": url,
            "snapshotId": f"snapshot-{number}", "stage": "NEEDS_REVIEW", "auditEvents": [], "version": 1,
            "submitter": RADAR_SUBMITTER, "owner": RADAR_SUBMITTER,
            "matchResult": {"outcome": "REVISION", "targetListingId": target} if target else None,
            "parsedFields": {key: {"normalizedValue": value, "correctedValue": None} for key, value in values.items()},
        })
        return intake_id

    def write(self, intake_id: str, command: str, **body: Any) -> dict[str, Any]:
        self.writes += 1
        version = self.service(self.principal.tenant_id).get_intake(intake_id)["version"]
        response = self.client.post(f"/network-listings/intake/{intake_id}/{command}", json={
            "reason": "Recorded source evidence reviewed", "riskSummary": "Listing values will change",
            "riskAcknowledged": True, **body,
        }, headers={"Idempotency-Key": f"radar-{self.writes}", "X-Correlation-Id": f"radar-{self.writes}",
                    "If-Match": f'W/"{version}"'})
        assert response.status_code == 200, response.text
        return response.json()

    def create(self, number: int, photos: Any = None, **values: Any) -> str:
        decided = self.write(self.submit(number, photos, **values), "decide", action="create")
        return decided["matchResult"]["targetListingId"]

    def history(self, listing_id: str) -> dict[str, Any]:
        response = self.client.get(f"/network-listings/listings/{listing_id}/history")
        assert response.status_code == 200, response.text
        return response.json()

    def content(self, listing_id: str, content: bytes) -> Any:
        return self.client.get(f"/network-listings/listings/{listing_id}/photos/{_digest(content)}")


@pytest.fixture
def radar(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[_Radar]:
    value = _Radar(tmp_path / "radar.sqlite3", monkeypatch)
    try:
        yield value
    finally:
        value.engine.close()


def test_radar_history_reads_back_source_updates_and_manual_photo_after_reopen(radar: _Radar) -> None:
    listing_id = radar.create(1, [radar.photo(JPEG_A)])
    radar.write(radar.submit(2, [radar.photo(JPEG_B)], target=listing_id, rent=61000), "decide", action="revise")
    supplement = radar.submit(3, None, target=listing_id, rent=61000)
    corrected = radar.write(supplement, "correct", fields={"photos": [radar.photo(JPEG_C)]})
    # A saved supplement is not published until a reviewer decides on it.
    assert radar.history(listing_id)["photos"]["current"]["photos"][0]["contentSha256"] == _digest(JPEG_B)
    # The correction re-ran matching; the reviewer names the listing it belongs to.
    radar.write(supplement, "decide", action="revise", targetListingId=listing_id)
    before = radar.history(listing_id)

    radar.reopen()
    after = radar.history(listing_id)

    assert after == before
    assert [(row["version"]["kind"], row["version"]["sourceSnapshotId"], row["photos"][0]["contentSha256"])
            for row in after["photos"]["history"]] == [
        ("PUBLISHED_REVISION", "snapshot-1", _digest(JPEG_A)),
        ("PUBLISHED_REVISION", "snapshot-2", _digest(JPEG_B)),
        ("PUBLISHED_REVISION", "snapshot-3", _digest(JPEG_C)),
        ("MANUAL_CORRECTION", "snapshot-3", _digest(JPEG_C)),
    ]
    assert after["photos"]["current"]["version"]["auditEventId"] == corrected["auditEvents"][-1]["id"]
    assert [(row["changeKind"], [(item["field"], item["before"], item["after"]) for item in row["changes"]])
            for row in after["versions"]] == [
        ("CREATED", [("address", None, "台北市信義區松仁路96號"), ("rent", None, 58000), ("areaPing", None, 23.25),
                     ("floor", None, "1F"), ("listingStatus", None, "active")]),
        ("CONTENT_CHANGED", [("rent", 58000, 61000)]),
        ("CONTENT_CHANGED", []),
    ]
    # Three source updates of one object stay one listing, not three.
    assert [row["id"] for row in radar.client.get("/network-listings").json()["listings"]] == [listing_id]
    served = radar.content(listing_id, JPEG_C)
    assert (served.status_code, served.content, served.headers["content-type"]) == (200, JPEG_C, "image/jpeg")
    assert served.headers["x-content-sha256"] == _digest(JPEG_C)
    assert (served.headers["cache-control"], served.headers["x-content-type-options"]) == ("private, no-store", "nosniff")
    # Only the current photo is served; superseded ones stay in the history.
    assert radar.content(listing_id, JPEG_A).status_code == 404


@pytest.mark.parametrize(("disposition", "status", "label", "content_status"), [
    ("USABLE", "HAS_PHOTO", "有圖", 200),
    (None, "NO_PHOTO", "無圖", 404),
    ("REJECTED", "REJECTED", "拒用", 404),
    ("INVALIDATED", "INVALIDATED", "失效", 404),
])
def test_radar_shows_four_photo_states_and_serves_only_a_usable_photo(
    radar: _Radar, disposition: str | None, status: str, label: str, content_status: int,
) -> None:
    listing_id = radar.create(1, [radar.photo(JPEG_A, disposition=disposition)] if disposition else None)

    current = radar.history(listing_id)["photos"]["current"]

    assert (current["status"], current["label"]) == (status, label)
    assert current["version"]["sourceSnapshotId"] == "snapshot-1"
    assert radar.content(listing_id, JPEG_A).status_code == content_status


def test_radar_stops_serving_a_photo_once_its_source_is_quarantined(radar: _Radar) -> None:
    intake_id = radar.submit(1, [radar.photo(JPEG_A)])
    listing_id = radar.write(intake_id, "decide", action="create")["matchResult"]["targetListingId"]
    assert radar.content(listing_id, JPEG_A).status_code == 200

    radar.write(intake_id, "decide", action="quarantine")
    radar.reopen()

    history = radar.history(listing_id)
    assert [row["status"] for row in history["photos"]["history"]] == ["HAS_PHOTO", "INVALIDATED"]
    assert history["photos"]["current"]["reason"] == "PHOTO_SOURCE_WITHDRAWN"
    assert [row["changeKind"] for row in history["versions"]] == ["CREATED", "SOURCE_WITHDRAWN"]
    assert radar.content(listing_id, JPEG_A).status_code == 404


@pytest.mark.parametrize("action", ["quarantine", "reject"])
@pytest.mark.parametrize("rematched", [False, True], ids=["matches-nothing", "matches-another-listing"])
def test_radar_withdraws_the_photo_of_a_source_that_was_corrected_away_from_the_listing(
    radar: _Radar, action: str, rematched: bool,
) -> None:
    elsewhere = {"address": "高雄市左營區博愛二路777號", "rent": 91000}
    listing_id = radar.create(1, [radar.photo(JPEG_A)])
    other_id = radar.create(3, [radar.photo(JPEG_C)], source="c", **elsewhere) if rematched else None
    intake_id = radar.submit(2, [radar.photo(JPEG_B)], source="b", address="信義松仁路九十六號店面")
    radar.write(intake_id, "decide", action="revise", targetListingId=listing_id)
    assert radar.content(listing_id, JPEG_B).status_code == 200
    other_before = radar.history(other_id) if other_id else None

    corrected = radar.write(intake_id, "correct", fields={**elsewhere, "floor": "1F" if rematched else "9F"})
    # A correction alone publishes nothing and withdraws nothing.
    assert corrected["matchResult"]["targetListingId"] == other_id
    assert radar.content(listing_id, JPEG_B).status_code == 200
    withdrawn = radar.write(intake_id, "decide", action=action)
    radar.reopen()

    assert withdrawn["auditEvents"][-1]["metadata"]["targetListingId"] == other_id
    history = radar.history(listing_id)
    assert [row["status"] for row in history["photos"]["history"]] == ["HAS_PHOTO", "HAS_PHOTO", "INVALIDATED"]
    current = history["photos"]["current"]
    assert (current["reason"], current["version"]["sourceSnapshotId"], current["version"]["auditEventId"]) == (
        "PHOTO_SOURCE_WITHDRAWN", "snapshot-2", withdrawn["auditEvents"][-1]["id"])
    assert [row["changeKind"] for row in history["versions"]] == ["CREATED", "CONTENT_CHANGED", "SOURCE_WITHDRAWN"]
    assert [radar.content(listing_id, photo).status_code for photo in (JPEG_A, JPEG_B)] == [404, 404]
    if other_id:
        # The listing it was last matched to never used this source.
        assert radar.history(other_id) == other_before
        assert radar.content(other_id, JPEG_C).status_code == 200


@pytest.mark.parametrize("published_by", ["revise", "duplicate"])
def test_radar_withdraws_the_photo_when_a_retry_is_quarantined_by_source_policy(
    radar: _Radar, published_by: str,
) -> None:
    listing_id = radar.create(1, [radar.photo(JPEG_A)])
    intake_id = radar.submit(2, [radar.photo(JPEG_B)], target=listing_id)
    radar.write(intake_id, "decide", action=published_by)
    assert radar.content(listing_id, JPEG_B).status_code == 200

    # The host of this synthetic source is not registered, so policy fails closed.
    retried = radar.write(intake_id, "retry")
    radar.reopen()

    assert (retried["stage"], retried["auditEvents"][-1]["action"]) == ("QUARANTINED", "intake.retry")
    photos = radar.history(listing_id)["photos"]
    assert [row["status"] for row in photos["history"]] == ["HAS_PHOTO", "HAS_PHOTO", "INVALIDATED"]
    assert (photos["current"]["reason"], photos["current"]["version"]["auditEventId"]) == (
        "PHOTO_SOURCE_WITHDRAWN", retried["auditEvents"][-1]["id"])
    assert [radar.content(listing_id, photo).status_code for photo in (JPEG_A, JPEG_B)] == [404, 404]


def test_radar_photo_and_history_of_another_tenant_are_not_readable(radar: _Radar) -> None:
    listing_id = radar.create(1, [radar.photo(JPEG_A)])
    own_missing = radar.client.get(f"/network-listings/listings/{RADAR_STAFF}/history")

    radar.principal = _radar_principal(tenant=RADAR_OTHER_TENANT)
    foreign = radar.client.get(f"/network-listings/listings/{listing_id}/history")
    assert foreign.status_code == own_missing.status_code == 404
    assert foreign.json()["detail"] == own_missing.json()["detail"].replace(RADAR_STAFF, listing_id)
    assert radar.content(listing_id, JPEG_A).status_code == 404

    # Naming another tenant's object from an own listing does not open it either.
    borrowed = radar.create(2, [radar.photo(JPEG_A)], tenant=RADAR_OTHER_TENANT)
    assert radar.history(borrowed)["photos"]["current"]["status"] == "HAS_PHOTO"
    refused = radar.content(borrowed, JPEG_A)
    assert (refused.status_code, refused.json()["detail"]) == (404, "LISTING_PHOTO_NOT_FOUND")


def test_radar_history_follows_the_list_visibility_and_clearance(
    radar: _Radar, monkeypatch: pytest.MonkeyPatch,
) -> None:
    listing_id = radar.create(1, [radar.photo(JPEG_A)])
    snapshot_calls = 0
    orig_snapshot = NetworkListingService.snapshot

    def spy_snapshot(self: NetworkListingService, *args: Any, **kwargs: Any) -> dict[str, Any]:
        nonlocal snapshot_calls
        snapshot_calls += 1
        return orig_snapshot(self, *args, **kwargs)

    monkeypatch.setattr(NetworkListingService, "snapshot", spy_snapshot)

    # Non-owner staff: absent from list, denied on history and photo, zero snapshots for single reads
    radar.principal = _radar_principal(RADAR_STAFF, Role.EXPANSION_USER)
    assert radar.client.get("/network-listings").json()["listings"] == []
    assert snapshot_calls == 1
    snapshot_calls = 0
    assert radar.client.get(f"/network-listings/listings/{listing_id}/history").status_code == 404
    assert radar.content(listing_id, JPEG_A).status_code == 404
    assert snapshot_calls == 0

    # Owner staff: visible in list, allowed on history and photo, zero snapshots for single reads
    scoped_service = radar.service(RADAR_TENANT)
    meta = scoped_service._intakes.get_listing_metadata(listing_id)
    meta["owner"] = RADAR_SUBMITTER
    meta["submitter"] = RADAR_SUBMITTER
    scoped_service._intakes.save_listing_metadata(listing_id, meta)
    radar.principal = _radar_principal(RADAR_SUBMITTER, Role.EXPANSION_USER)
    assert [row["id"] for row in radar.client.get("/network-listings").json()["listings"]] == [listing_id]
    assert snapshot_calls == 1
    snapshot_calls = 0
    assert radar.client.get(f"/network-listings/listings/{listing_id}/history").status_code == 200
    assert radar.content(listing_id, JPEG_A).status_code == 200
    assert snapshot_calls == 0

    # PUBLIC clearance: masks photo source and confidential fields, denies photo bytes
    radar.principal = _radar_principal(clearance=DataClassification.PUBLIC)
    masked = radar.history(listing_id)
    assert masked["photos"]["current"]["photos"][0]["objectUri"] is None
    assert {row["field"]: (row["after"], row["masked"]) for row in masked["versions"][0]["changes"]} == {
        "address": (None, True), "rent": (None, True), "areaPing": (None, True), "floor": (None, True),
        "listingStatus": ("active", False)}
    assert radar.content(listing_id, JPEG_A).status_code == 403
    assert snapshot_calls == 0

    # INTERNAL clearance: masks photo source and denies photo bytes, keeps non-confidential diffs
    radar.principal = _radar_principal(clearance=DataClassification.INTERNAL)
    internal = radar.history(listing_id)
    assert internal["photos"]["current"]["photos"][0]["objectUri"] is None
    assert {row["field"]: (row["after"], row["masked"]) for row in internal["versions"][0]["changes"]} == {
        "address": ("台北市信義區松仁路96號", False), "rent": (58000, False),
        "areaPing": (23.25, False), "floor": ("1F", False), "listingStatus": ("active", False)}
    assert radar.content(listing_id, JPEG_A).status_code == 403
    assert snapshot_calls == 0


def test_radar_history_and_photo_avoid_full_snapshots_and_preserve_tenant_scope_and_immutability(
    radar: _Radar, monkeypatch: pytest.MonkeyPatch,
) -> None:
    listing_id = radar.create(1, [radar.photo(JPEG_A)])
    scoped_service = radar.service(RADAR_TENANT)
    meta = scoped_service._intakes.get_listing_metadata(listing_id)
    meta["regionId"] = "north"
    meta["brandId"] = "brand-a"
    scoped_service._intakes.save_listing_metadata(listing_id, meta)

    missing_tenant_id = radar.create(2, [radar.photo(JPEG_B)], source="b",
                                     address="台北市大安區仁愛路10號", rent=62000)

    snapshot_calls = 0
    orig_snapshot = NetworkListingService.snapshot
    orig_get_listing = NetworkListingService.get_listing
    recorded_raw_before: list[dict[str, Any]] = []
    recorded_raw_refs: list[dict[str, Any]] = []

    def spy_snapshot(self: NetworkListingService, *args: Any, **kwargs: Any) -> dict[str, Any]:
        nonlocal snapshot_calls
        snapshot_calls += 1
        return orig_snapshot(self, *args, **kwargs)

    def spy_get_listing(self: NetworkListingService, target_id: str) -> dict[str, Any] | None:
        raw = orig_get_listing(self, target_id)
        if raw is not None and target_id == missing_tenant_id:
            # Strip tenantId only on the returned record while service._tenant_id remains RADAR_TENANT
            # to prove single-listing visibility does not fall back to _listing_photos's self._tenant_id.
            stripped = {k: v for k, v in raw.items() if k != "tenantId"}
            return stripped
        if raw is not None:
            recorded_raw_before.append(deepcopy(raw))
            recorded_raw_refs.append(raw)
        return raw

    monkeypatch.setattr(NetworkListingService, "snapshot", spy_snapshot)
    monkeypatch.setattr(NetworkListingService, "get_listing", spy_get_listing)

    # Matching region + brand scope viewer: allowed on list, history, and photo with 0 snapshots
    radar.principal = _radar_principal(
        roles=frozenset({Role.SITE_REVIEWER, Role.OPERATOR_VIEWER}),
        region_ids=frozenset({"north"}),
        brand_ids=frozenset({"brand-a"}),
    )
    assert [row["id"] for row in radar.client.get("/network-listings").json()["listings"]] == [listing_id]
    assert snapshot_calls == 1
    snapshot_calls = 0
    assert radar.client.get(f"/network-listings/listings/{listing_id}/history").status_code == 200
    assert radar.content(listing_id, JPEG_A).status_code == 200
    assert snapshot_calls == 0
    assert recorded_raw_before and recorded_raw_refs == recorded_raw_before

    # Mismatched region restriction: absent from list, 404 on history and photo, 0 snapshots
    radar.principal = _radar_principal(
        roles=frozenset({Role.SITE_REVIEWER, Role.OPERATOR_VIEWER}),
        region_ids=frozenset({"south"}),
        brand_ids=frozenset({"brand-a"}),
    )
    assert radar.client.get("/network-listings").json()["listings"] == []
    assert snapshot_calls == 1
    snapshot_calls = 0
    assert radar.client.get(f"/network-listings/listings/{listing_id}/history").status_code == 404
    assert radar.content(listing_id, JPEG_A).status_code == 404
    assert snapshot_calls == 0

    # Mismatched brand restriction: absent from list, 404 on history and photo, 0 snapshots
    radar.principal = _radar_principal(
        roles=frozenset({Role.SITE_REVIEWER, Role.OPERATOR_VIEWER}),
        region_ids=frozenset({"north"}),
        brand_ids=frozenset({"brand-b"}),
    )
    assert radar.client.get("/network-listings").json()["listings"] == []
    assert snapshot_calls == 1
    snapshot_calls = 0
    assert radar.client.get(f"/network-listings/listings/{listing_id}/history").status_code == 404
    assert radar.content(listing_id, JPEG_A).status_code == 404
    assert snapshot_calls == 0

    # Missing region/brand metadata on a restricted viewer: denied on list, history, and photo
    radar.principal = _radar_principal(
        roles=frozenset({Role.SITE_REVIEWER, Role.OPERATOR_VIEWER}),
        region_ids=frozenset({"north"}),
        brand_ids=frozenset({"brand-a"}),
    )
    assert radar.client.get(f"/network-listings/listings/{missing_tenant_id}/history").status_code == 404
    assert radar.content(missing_tenant_id, JPEG_B).status_code == 404
    assert snapshot_calls == 0

    # Missing tenantId on stored record must be denied even for unrestricted manager in same tenant
    radar.principal = _radar_principal()
    assert radar.client.get(f"/network-listings/listings/{missing_tenant_id}/history").status_code == 404
    assert radar.content(missing_tenant_id, JPEG_B).status_code == 404
    assert snapshot_calls == 0

    # Version unavailable error semantics preserved with 0 snapshots
    def raise_unavailable(self: NetworkListingService, **_kwargs: Any) -> dict[str, Any]:
        raise network_listings.NetworkListingVersionUnavailable("LISTING_HISTORY_UNAVAILABLE")

    monkeypatch.setattr(NetworkListingService, "listing_history", raise_unavailable)
    monkeypatch.setattr(NetworkListingService, "listing_photo_content", raise_unavailable)
    h_resp = radar.client.get(f"/network-listings/listings/{listing_id}/history")
    p_resp = radar.content(listing_id, JPEG_A)
    assert (h_resp.status_code, h_resp.json()["detail"]) == (503, "LISTING_HISTORY_UNAVAILABLE")
    assert (p_resp.status_code, p_resp.json()["detail"]) == (503, "LISTING_HISTORY_UNAVAILABLE")
    assert snapshot_calls == 0


def test_radar_cross_tenant_history_uses_zero_snapshots(
    radar: _Radar, monkeypatch: pytest.MonkeyPatch,
) -> None:
    listing_id = radar.create(1, [radar.photo(JPEG_A)])
    snapshot_calls = 0
    orig_snapshot = NetworkListingService.snapshot

    def spy_snapshot(self: NetworkListingService, *args: Any, **kwargs: Any) -> dict[str, Any]:
        nonlocal snapshot_calls
        snapshot_calls += 1
        return orig_snapshot(self, *args, **kwargs)

    monkeypatch.setattr(NetworkListingService, "snapshot", spy_snapshot)
    radar.principal = _radar_principal(tenant=RADAR_OTHER_TENANT)
    assert radar.client.get(f"/network-listings/listings/{listing_id}/history").status_code == 404
    assert radar.content(listing_id, JPEG_A).status_code == 404
    assert snapshot_calls == 0


def test_radar_photo_that_no_longer_matches_its_record_is_refused(radar: _Radar) -> None:
    altered, page, removed = radar.photo(JPEG_A), radar.photo(b"<html>not an image</html>"), radar.photo(JPEG_C)
    listing_id = radar.create(1, [altered, page, removed])
    stored = radar.objects._objects["taiwan-snapshots"]
    stored[altered["object_uri"].split("/", 3)[3]]["data"] = JPEG_B
    radar.objects.delete_object(RADAR_TENANT, removed["object_uri"])

    assert [(response.status_code, response.json()["detail"]) for response in (
        radar.content(listing_id, JPEG_A), radar.content(listing_id, b"<html>not an image</html>"),
        radar.content(listing_id, JPEG_C))] == [
        (502, "LISTING_PHOTO_CONTENT_MISMATCH"), (502, "LISTING_PHOTO_TYPE_UNSUPPORTED"),
        (404, "LISTING_PHOTO_NOT_FOUND")]
