"""Integration tests for Market Data Read Facade and Data Platform Client.

Contract: `odayplus.market-data-facade.v2`.
Task ID: `ODP-LEGACY-FACADE-001`.

Acceptance Criteria:
1. Read versioned products through generated contracts and keep product authorization in odayplus.
2. Remove provider credentials, raw fetch and source-snapshot writes from the facade path.
"""

from __future__ import annotations

import copy
import hashlib
import json
from collections.abc import Sequence
from dataclasses import fields, replace
from typing import Any

import pytest

from modules.external_data.application.market_data_facade import (
    FACADE_CONTRACT,
    FACADE_VERSION,
    MarketDataAuthorizationError,
    MarketDataFacade,
    MarketDataFacadeError,
    MarketDataNotFoundError,
    MarketDataValidationError,
)
from modules.external_data.infrastructure.data_platform_client import (
    _DOMAIN_SUPPORT_FIELDS,
    DataPlatformClient,
    DataPlatformClientError,
    DataPlatformConnectionError,
    DataPlatformDocumentNotFoundError,
    DataPlatformIntegrityError,
    DataPlatformTenantConflictError,
    DataPlatformValidationError,
    InMemoryDataPlatformTransport,
)
from modules.external_data.infrastructure.published_product_store import (
    PublishedProductStoreTransport,
)
from modules.market_intelligence_api.application.auth import (
    MarketIntelligenceNotFoundError,
    MarketIntelligenceValidationError,
)
from modules.market_intelligence_api.infrastructure.repositories import (
    DataPlatformMarketIntelligenceRepository,
)
from packages.oday_data_contracts_client.models import (
    EMGIPlatformFoundationConfig,
    OperationalStartObservation,
    StoreDailyPerformance,
    StoreDayCoverage,
    StoreReference,
)
from packages.oday_data_product_contracts_client.models.catchment_profile import (
    CatchmentProfile,
    CatchmentProfileDocument,
)
from packages.oday_data_product_contracts_client.models.market_cell_profile import (
    MarketCellProfile,
    MarketCellProfileDocument,
)
from packages.oday_data_product_contracts_client.models.property_observation import (
    ListingStatus,
    PropertyEntity,
    PropertyListingObservation,
    PropertyObservationDocument,
)
from packages.oday_data_product_contracts_client.models.site_market_context import (
    CoverageState,
    DomainStatus,
    EventStatus,
    FreshnessState,
    PeriodGrain,
    ReadinessLevel,
    SiteMarketContext,
    SiteMarketContextDocument,
)
from shared.auth import (
    ANONYMOUS,
    DataClassification,
    Principal,
    Role,
    Scope,
    TenantAccessWaiver,
    TenantAccessWaiverRegistry,
)
from shared.auth.engine import AuthorizationEngine


@pytest.fixture
def sample_site_context_payload() -> dict[str, Any]:
    return {
        "contract_version": "emgi.site-market-context.v1",
        "document_id": "smc-doc-test-001",
        "product_version": "0.4.1",
        "generated_at": "2026-08-14T00:00:00Z",
        "period_grain": "MONTHLY",
        "period_key": "2026-08",
        "tenant_id": "tenant-alpha",
        "contexts": [
            {
                "context_id": "smc-ctx-001",
                "period_grain": "MONTHLY",
                "period_key": "2026-08",
                "identity": {
                    "site_id": "site-taipei-001",
                    "site_name": "Taipei Xinyi Store #1",
                    "latitude": 25.033,
                    "longitude": 121.565,
                    "primary_h3_index": "8928308280fffff",
                    "h3_resolution": 9,
                    "district": "Xinyi",
                    "county": "Taipei City",
                },
                "catchment": {
                    "catchment_id": "cat-001",
                    "travel_mode": "pedestrian",
                    "cutoff_seconds": 600,
                    "routing_engine": "valhalla",
                    "graph_version": "v1.0",
                    "status": "available",
                    "h3_cells": ["8928308280fffff"],
                    "h3_resolution": 9,
                    "total_cells_count": 1,
                    "geom": {
                        "type": "Polygon",
                        "coordinates": [
                            [
                                [121.5, 25.0],
                                [121.6, 25.0],
                                [121.6, 25.1],
                                [121.5, 25.1],
                                [121.5, 25.0],
                            ]
                        ],
                    },
                },
                "demand": {
                    "status": "available",
                    "total_population": 50000.0,
                    "male_population": 24000.0,
                    "female_population": 26000.0,
                    "household_count": 18000.0,
                    "density_per_sq_km": 1000.0,
                    "daytime_population_ratio": 1.2,
                },
                "poi": {
                    "status": "available",
                    "total_poi_count": 500,
                    "convenience_stores_count": 20,
                    "commercial_centers_count": 5,
                    "transit_stations_count": 4,
                    "schools_count": 6,
                    "hospitals_count": 2,
                    "density_per_sq_km": 50.0,
                },
                "competitor": {
                    "status": "available",
                    "total_competitors": 10,
                    "active_competitors": 8,
                    "competitor_density_per_sq_km": 2.0,
                    "brands_present": ["BrandA"],
                },
                "rent": {
                    "status": "available",
                    "mean_rent_per_ping": 2500.0,
                    "median_rent_per_ping": 2400.0,
                    "p25_rent_per_ping": 2000.0,
                    "p75_rent_per_ping": 3000.0,
                    "sample_count": 30,
                    "confidence_pct": 95.0,
                },
                "listing": {
                    "status": "available",
                    "active_listings_count": 15,
                    "average_area_ping": 30.0,
                    "mean_asking_rent_per_ping": 2600.0,
                    "median_asking_rent_per_ping": 2500.0,
                },
                "mobility": {
                    "status": "available",
                    "activity_population": 15000,
                    "resident_population": 10000,
                    "worker_population": 8000,
                },
                "traffic": {
                    "status": "available",
                    "mean_speed_kph": 35.0,
                    "hourly_volume_vph": 1200,
                    "motorcycle_hourly_volume": 600,
                    "motorcycle_ratio": 0.5,
                    "level_of_service": "C",
                },
                "event": {
                    "status": "available",
                    "active_events_count": 0,
                    "events": [],
                },
                "coverage": {
                    "overall_readiness": "ready",
                    "domain_coverage": {"GEOGRAPHY": "complete"},
                    "has_gaps": False,
                    "readiness_reasons": [],
                },
                "source_support": {
                    "source_dataset_ids": ["ds-1"],
                    "observation_count": 100,
                    "sample_count": 100,
                    "first_observed_at": "2026-01-01T00:00:00Z",
                    "last_observed_at": "2026-08-14T00:00:00Z",
                },
            }
        ],
        "source_support": {
            "source_dataset_ids": ["ds-1"],
            "observation_count": 100,
            "sample_count": 100,
            "first_observed_at": "2026-01-01T00:00:00Z",
            "last_observed_at": "2026-08-14T00:00:00Z",
        },
    }


@pytest.fixture
def sample_cell_profile_payload() -> dict[str, Any]:
    return {
        "contract_version": "emgi.market-cell-profile.v1",
        "profile_id": "mcp-doc-001",
        "product_version": "0.4.1",
        "period_grain": "MONTHLY",
        "period_key": "2026-08",
        "h3_resolution": 9,
        "generated_at": "2026-08-14T14:40:00Z",
        "effective_as_of": "2026-08-14T00:00:00Z",
        "knowledge_as_of": "2026-08-14T14:40:00Z",
        "tenant_id": "tenant-alpha",
        "cells": [
            {
                "cell_id": "8928308280fffff",
                "h3_index": "8928308280fffff",
                "h3_resolution": 9,
                "period_grain": "MONTHLY",
                "period_key": "2026-08",
                "county": "Taipei City",
                "district": "Xinyi",
                "demographics": {
                    "total_population": 5000.0,
                    "male_population": 2400.0,
                    "female_population": 2600.0,
                    "household_count": 1800.0,
                    "daytime_population_ratio": 1.2,
                },
                "competitors": {
                    "total_competitors": 2,
                    "active_competitors": 2,
                    "competitor_density": 1.0,
                    "brands_present": ["BrandA"],
                    "stores_by_brand": {"BrandA": 2},
                    "stores_by_category": {"convenience": 2},
                },
                "rent": {
                    "mean_rent_per_ping": 2500.0,
                    "median_rent_per_ping": 2400.0,
                    "p25_rent_per_ping": 2000.0,
                    "p75_rent_per_ping": 3000.0,
                    "sample_count": 10,
                    "confidence_pct": 95.0,
                },
                "mobility": {
                    "activity_population": 3000,
                    "is_calibrated": False,
                    "resident_population": 2000,
                    "worker_population": 1500,
                },
                "coverage": {
                    "overall_readiness": "ready",
                    "domain_coverage": {"GEOGRAPHY": "complete"},
                    "has_gaps": False,
                    "readiness_reasons": [],
                },
                "source_support": {
                    "source_dataset_ids": ["ds-cell"],
                    "observation_count": 50,
                    "sample_count": 50,
                    "first_observed_at": "2026-01-01T00:00:00Z",
                    "last_observed_at": "2026-08-14T00:00:00Z",
                },
            }
        ],
        "source_support": {
            "source_dataset_ids": ["ds-cell"],
            "observation_count": 50,
            "sample_count": 50,
            "first_observed_at": "2026-01-01T00:00:00Z",
            "last_observed_at": "2026-08-14T00:00:00Z",
        },
    }


@pytest.fixture
def sample_catchment_profile_payload() -> dict[str, Any]:
    return {
        "contract_version": "emgi.catchment-profile.v1",
        "document_id": "cp-doc-001",
        "product_version": "0.4.1",
        "period_grain": "MONTHLY",
        "period_key": "2026-08",
        "generated_at": "2026-08-14T14:40:00Z",
        "effective_as_of": "2026-08-14T00:00:00Z",
        "knowledge_as_of": "2026-08-14T14:40:00Z",
        "tenant_id": "tenant-alpha",
        "profiles": [
            {
                "profile_id": "catchment-xinyi-10m",
                "period_grain": "MONTHLY",
                "period_key": "2026-08",
                "origin": {
                    "origin_id": "orig-1",
                    "latitude": 25.033,
                    "longitude": 121.565,
                    "origin_h3": "8928308280fffff",
                    "origin_geom": {"type": "Point", "coordinates": [121.565, 25.033]},
                },
                "boundary": {
                    "catchment_id": "catchment-xinyi-10m",
                    "travel_mode": "pedestrian",
                    "cutoff_seconds": 600,
                    "routing_engine": "valhalla",
                    "graph_version": "v1.0",
                    "area_sq_meters": 50000.0,
                    "estimation_status": "exact",
                    "h3_cells": ["8928308280fffff"],
                    "h3_resolution": 9,
                    "total_cells_count": 1,
                    "geom": {
                        "type": "Polygon",
                        "coordinates": [
                            [
                                [121.5, 25.0],
                                [121.6, 25.0],
                                [121.6, 25.1],
                                [121.5, 25.1],
                                [121.5, 25.0],
                            ]
                        ],
                    },
                },
                "demographics": {"status": "available"},
                "competitors": {"status": "available"},
                "rent": {"status": "available"},
                "mobility": {"status": "available"},
                "traffic": {"status": "available"},
                "coverage": {
                    "overall_readiness": "ready",
                    "domain_coverage": {"MOBILITY": "complete"},
                    "has_gaps": False,
                    "readiness_reasons": [],
                },
                "source_support": {
                    "source_dataset_ids": ["ds-cat"],
                    "observation_count": 80,
                    "sample_count": 80,
                    "first_observed_at": "2026-01-01T00:00:00Z",
                    "last_observed_at": "2026-08-14T00:00:00Z",
                },
            }
        ],
        "source_support": {
            "source_dataset_ids": ["ds-cat"],
            "observation_count": 80,
            "sample_count": 80,
            "first_observed_at": "2026-01-01T00:00:00Z",
            "last_observed_at": "2026-08-14T00:00:00Z",
        },
    }


@pytest.fixture
def sample_property_observation_payload() -> dict[str, Any]:
    return {
        "created_at": "2026-08-14T00:00:00Z",
        "contract_id": "emgi.property-observation.v1",
        "properties": [
            {
                "property_id": "prop-tw-001",
                "county": "Taipei City",
                "district": "Xinyi",
                "normalized_address": "No. 1, Sec. 5, Xinyi Rd.",
                "created_at": "2026-08-01T00:00:00Z",
                "updated_at": "2026-08-14T00:00:00Z",
            }
        ],
        "listing_observations": [
            {
                "listing_obs_id": "list-obs-001",
                "property_id": "prop-tw-001",
                "channel": "listing_portal",
                "observed_at": "2026-08-14T00:00:00Z",
                "first_seen_at": "2026-08-01T00:00:00Z",
                "last_seen_at": "2026-08-14T00:00:00Z",
                "listing_status": "ACTIVE",
                "listing_kind": "RENTAL",
                "monthly_rent": 65000,
                "floor_area_ping": 28.5,
            }
        ],
        "status_histories": [],
        "metadata": {"tenant_id": "tenant-alpha"},
    }


@pytest.fixture
def sample_store_reference_payload() -> dict[str, Any]:
    return {
        "store_id": "store-101",
        "store_name": "Taipei Xinyi Store",
        "effective_from": "2026-01-01T00:00:00+08:00",
        "registered_at": "2025-12-01T00:00:00+08:00",
        "source_row_digest": "a" * 64,
        "time_contract": {"knowledge_as_of": "2026-01-02T00:00:00+08:00"},
        "geolocation": {"latitude": 25.033, "longitude": 121.565},
    }


@pytest.fixture
def sample_store_coverage_payload() -> dict[str, Any]:
    return {
        "store_id": "store-101",
        "business_date": "2026-08-14",
        "window_start": "2026-08-14T00:00:00+08:00",
        "window_end": "2026-08-14T23:59:59+08:00",
        "raw_contract_fingerprint": "b" * 64,
        "coverage": {
            "coverage_id": "cov-101",
            "dataset_id": "ds-orders",
            "scope_principal_id": "sp-1",
            "state": "complete",
            "is_complete": True,
        },
    }


@pytest.fixture
def sample_store_performance_payload() -> dict[str, Any]:
    return {
        "store_id": "store-101",
        "business_date": "2026-08-14",
        "window_start": "2026-08-14T00:00:00+08:00",
        "window_end": "2026-08-14T23:59:59+08:00",
        "coverage_id": "cov-101",
        "coverage_state": "complete",
        "is_complete": True,
        "raw_contract_fingerprint": "c" * 64,
        "time_contract": {"knowledge_as_of": "2026-08-14T23:59:59+08:00"},
        "transaction_count": 350,
        "gross_amount": 52500.0,
        "paid_amount": 50000.0,
    }


@pytest.fixture
def sample_operational_start_payload() -> dict[str, Any]:
    return {
        "contract_id": "oday.operational-start-observation.v1",
        "contract_version": "1.0.0",
        "store_id": "store-101",
        "method": "FIRST_OBSERVED_TRANSACTION",
        "confidence": "HIGH",
        "observed_start_business_date": "2026-01-01",
        "observation_window_start": "2026-01-01T00:00:00+08:00",
        "observation_window_end": "2026-08-14T23:59:59+08:00",
        "is_left_censored": False,
        "is_operator_truth": False,
        "time_contract": {"knowledge_as_of": "2026-08-14T23:59:59+08:00"},
    }


@pytest.fixture
def sample_foundation_config_payload() -> dict[str, Any]:
    return {
        "contract_id": "emgi.platform-foundation.v1",
        "contract_version": "1.0.0",
        "default_crs": 4326,
        "taiwan_crs": 3826,
        "object_store_backend": "gcs",
    }


@pytest.fixture
def seeded_transport(
    sample_site_context_payload,
    sample_cell_profile_payload,
    sample_catchment_profile_payload,
    sample_property_observation_payload,
    sample_store_reference_payload,
    sample_store_coverage_payload,
    sample_store_performance_payload,
    sample_operational_start_payload,
    sample_foundation_config_payload,
) -> InMemoryDataPlatformTransport:
    transport = InMemoryDataPlatformTransport()
    # Store documents
    transport.store_document("emgi.site-market-context.v1", "smc-doc-test-001", sample_site_context_payload)
    transport.store_document("emgi.market-cell-profile.v1", "mcp-doc-001", sample_cell_profile_payload)
    transport.store_document("emgi.catchment-profile.v1", "cp-doc-001", sample_catchment_profile_payload)
    transport.store_document("emgi.property-observation.v1", "prop-doc-001", sample_property_observation_payload)
    transport.store_document("emgi.platform-foundation.v1", "foundation-cfg", sample_foundation_config_payload)
    transport.store_document("oday.store-reference.v1", "store-101", sample_store_reference_payload)
    transport.store_document("oday.store-coverage.v1", "store-101:2026-08-14", sample_store_coverage_payload)
    transport.store_document("oday.store-daily-performance.v1", "store-101:2026-08-14", sample_store_performance_payload)
    transport.store_document("oday.operational-start-observation.v1", "store-101", sample_operational_start_payload)
    return transport


@pytest.fixture
def client(seeded_transport) -> DataPlatformClient:
    return DataPlatformClient(transport=seeded_transport)


@pytest.fixture
def facade(client) -> MarketDataFacade:
    return MarketDataFacade(client=client, enforce_auth=True)


@pytest.fixture
def expansion_principal() -> Principal:
    return Principal(
        subject_id="user-expansion-1",
        roles=frozenset({Role.EXPANSION_USER}),
        scope=Scope(tenant_id="tenant-alpha", clearance=DataClassification.CONFIDENTIAL),
        authenticated=True,
    )


@pytest.fixture
def site_reviewer_principal() -> Principal:
    return Principal(
        subject_id="user-reviewer-1",
        roles=frozenset({Role.SITE_REVIEWER}),
        scope=Scope(tenant_id="tenant-alpha", clearance=DataClassification.CONFIDENTIAL),
        authenticated=True,
    )


@pytest.fixture
def data_owner_principal() -> Principal:
    return Principal(
        subject_id="user-dataowner-1",
        roles=frozenset({Role.DATA_OWNER}),
        scope=Scope(tenant_id="tenant-alpha", clearance=DataClassification.HIGHLY_RESTRICTED),
        authenticated=True,
    )


@pytest.fixture
def platform_admin_principal() -> Principal:
    return Principal(
        subject_id="admin-platform-1",
        roles=frozenset({Role.PLATFORM_ADMIN}),
        scope=Scope(clearance=DataClassification.HIGHLY_RESTRICTED),
        authenticated=True,
    )


@pytest.fixture
def foreign_tenant_principal() -> Principal:
    return Principal(
        subject_id="user-tenant-beta",
        roles=frozenset({Role.EXPANSION_USER}),
        scope=Scope(tenant_id="tenant-beta", clearance=DataClassification.CONFIDENTIAL),
        authenticated=True,
    )


# ===========================================================================
# 1. Contract Identity & Release Verification Tests
# ===========================================================================

def test_contract_identity_and_version(facade):
    assert FACADE_CONTRACT == "odayplus.market-data-facade.v2"
    assert FACADE_VERSION == "2.0.0"
    assert facade.contract == FACADE_CONTRACT
    assert facade.version == FACADE_VERSION


# ===========================================================================
# 2. DataPlatformClient Direct Reads & Model Parsing
# ===========================================================================

def test_client_site_market_context_reads(client):
    doc = client.get_site_market_context_document(document_id="smc-doc-test-001")
    assert isinstance(doc, SiteMarketContextDocument)
    assert doc.document_id == "smc-doc-test-001"
    assert doc.period_grain is PeriodGrain.MONTHLY
    assert len(doc.contexts) == 1

    ctx = client.get_site_market_context("site-taipei-001", period_grain=PeriodGrain.MONTHLY, period_key="2026-08")
    assert isinstance(ctx, SiteMarketContext)
    assert ctx.identity.site_id == "site-taipei-001"
    assert ctx.identity.latitude == 25.033
    assert ctx.catchment.status is DomainStatus.available
    assert ctx.demand.total_population == 50000.0
    assert ctx.poi.total_poi_count == 500
    assert ctx.rent.mean_rent_per_ping == 2500.0
    assert ctx.coverage.overall_readiness is ReadinessLevel.ready


def test_client_market_cell_profile_reads(client):
    doc = client.get_market_cell_profile_document(document_id="mcp-doc-001")
    assert isinstance(doc, MarketCellProfileDocument)
    assert doc.profile_id == "mcp-doc-001"
    assert len(doc.cells) == 1

    prof = client.get_market_cell_profile("8928308280fffff", period_grain=PeriodGrain.MONTHLY, period_key="2026-08")
    assert isinstance(prof, MarketCellProfile)
    assert prof.cell_id == "8928308280fffff"
    assert prof.demographics.total_population == 5000.0
    assert prof.competitors.total_competitors == 2


def test_client_catchment_profile_reads(client):
    doc = client.get_catchment_profile_document(document_id="cp-doc-001")
    assert isinstance(doc, CatchmentProfileDocument)
    assert doc.document_id == "cp-doc-001"
    assert len(doc.profiles) == 1

    prof = client.get_catchment_profile("catchment-xinyi-10m", period_grain=PeriodGrain.MONTHLY, period_key="2026-08")
    assert isinstance(prof, CatchmentProfile)
    assert prof.profile_id == "catchment-xinyi-10m"
    assert prof.boundary.cutoff_seconds == 600
    assert prof.boundary.catchment_id == "catchment-xinyi-10m"


def test_client_property_and_listing_reads(client):
    doc = client.get_property_observation_document(document_id="prop-doc-001")
    assert isinstance(doc, PropertyObservationDocument)
    assert len(doc.properties) == 1
    assert len(doc.listing_observations) == 1

    prop = client.get_property_entity("prop-tw-001")
    assert isinstance(prop, PropertyEntity)
    assert prop.property_id == "prop-tw-001"
    assert prop.district == "Xinyi"

    listing = client.get_listing_observation("list-obs-001")
    assert isinstance(listing, PropertyListingObservation)
    assert listing.listing_obs_id == "list-obs-001"
    assert listing.monthly_rent == 65000


def test_client_foundation_reads(client):
    cfg = client.get_platform_foundation_config()
    assert isinstance(cfg, EMGIPlatformFoundationConfig)
    assert cfg.default_crs == 4326

    store = client.get_store_reference("store-101")
    assert isinstance(store, StoreReference)
    assert store.store_id == "store-101"
    assert store.store_name == "Taipei Xinyi Store"

    cov = client.get_store_day_coverage("store-101", "2026-08-14")
    assert isinstance(cov, StoreDayCoverage)
    assert cov.coverage.is_complete is True

    perf = client.get_store_daily_performance("store-101", "2026-08-14")
    assert isinstance(perf, StoreDailyPerformance)
    assert perf.transaction_count == 350

    op_start = client.get_operational_start_observation("store-101")
    assert isinstance(op_start, OperationalStartObservation)
    assert op_start.store_id == "store-101"
    assert op_start.observed_start_business_date == "2026-01-01"


# ===========================================================================
# 3. Period Grain & Period Key Filtering (Issue C1)
# ===========================================================================

def test_client_period_grain_and_key_mismatch_raises_not_found(client):
    # Querying DAILY grain when only MONTHLY exists must raise DataPlatformDocumentNotFoundError
    with pytest.raises(DataPlatformDocumentNotFoundError):
        client.get_site_market_context(
            "site-taipei-001",
            period_grain=PeriodGrain.DAILY,
            period_key="1999-01",
        )

    # Querying mismatching period_key must raise DataPlatformDocumentNotFoundError
    with pytest.raises(DataPlatformDocumentNotFoundError):
        client.get_site_market_context(
            "site-taipei-001",
            period_grain=PeriodGrain.MONTHLY,
            period_key="1999-01",
        )

    # Market cell mismatch
    with pytest.raises(DataPlatformDocumentNotFoundError):
        client.get_market_cell_profile(
            "8928308280fffff",
            period_grain=PeriodGrain.DAILY,
            period_key="1999-01",
        )

    # Catchment mismatch
    with pytest.raises(DataPlatformDocumentNotFoundError):
        client.get_catchment_profile(
            "catchment-xinyi-10m",
            period_grain=PeriodGrain.DAILY,
            period_key="1999-01",
        )


def test_facade_period_grain_and_key_mismatch_raises_not_found(facade, expansion_principal):
    with pytest.raises(MarketDataNotFoundError):
        facade.get_site_market_context(
            "site-taipei-001",
            period_grain=PeriodGrain.DAILY,
            period_key="1999-01",
            tenant_id="tenant-alpha",
            principal=expansion_principal,
        )

    with pytest.raises(MarketDataNotFoundError):
        facade.get_market_cell_profile(
            "8928308280fffff",
            period_grain=PeriodGrain.DAILY,
            period_key="1999-01",
            tenant_id="tenant-alpha",
            principal=expansion_principal,
        )

    with pytest.raises(MarketDataNotFoundError):
        facade.get_catchment_profile(
            "catchment-xinyi-10m",
            period_grain=PeriodGrain.DAILY,
            period_key="1999-01",
            tenant_id="tenant-alpha",
            principal=expansion_principal,
        )


# ===========================================================================
# 4. Custom Transport Protocol Compatibility (Issue C2)
# ===========================================================================

def test_client_works_with_custom_transport_protocol(sample_site_context_payload):
    class CustomMockTransport:
        def fetch_document(
            self,
            contract_id: str,
            *,
            document_id: str | None = None,
            params: Any = None,
        ) -> dict[str, Any] | None:
            if contract_id == "emgi.site-market-context.v1":
                return sample_site_context_payload
            return None

        def query_records(self, contract_id: str, *, filter_params: Any = None) -> list[dict[str, Any]]:
            return []

    custom_client = DataPlatformClient(transport=CustomMockTransport())
    ctx = custom_client.get_site_market_context("site-taipei-001", period_grain=PeriodGrain.MONTHLY, period_key="2026-08")
    assert isinstance(ctx, SiteMarketContext)
    assert ctx.identity.site_id == "site-taipei-001"


# ---------------------------------------------------------------------------
# Durable publication store (platform DurableProductPublisher layout)
# ---------------------------------------------------------------------------

_SMC = "emgi.site-market-context.v1"


def _publish(
    root: Any,
    doc: dict[str, Any],
    *,
    version: int = 1,
    status: str = "active",
    tenant_id: str | None = "tenant-alpha",
    snapshot_id: str = "snap-2026-08-a",
    logical_key: str = "site-taipei-001:2026-08",
    contract_id: str = _SMC,
    period_key: str | None = "2026-08",
    raw: bytes | None = None,
    entries: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Write one version the way the platform writer lays it out on disk."""
    store = root / "published_products"
    body = raw if raw is not None else json.dumps(doc, sort_keys=True).encode("utf-8")
    sha = hashlib.sha256(body).hexdigest()
    scope = "scope.platform.public"
    doc_path = (
        store / "documents" / contract_id / f"{tenant_id}__{scope}"
        / logical_key.replace(":", "_") / f"v{version}" / f"{sha}.json"
    )
    doc_path.parent.mkdir(parents=True, exist_ok=True)
    doc_path.write_bytes(body)
    entry = {
        "contract_id": contract_id,
        "logical_key": logical_key,
        "document_id": doc.get("document_id", "doc"),
        "version": version,
        "snapshot_id": snapshot_id,
        "lineage_id": f"lineage-{snapshot_id}",
        "document_sha256": sha,
        "document_size_bytes": len(body),
        # The writer records an absolute URI of its own host.
        "document_uri": f"file:///writer-host/var/object_store/published_products/documents/"
        f"{doc_path.relative_to(store / 'documents').as_posix()}",
        "manifest_id": f"manifest-{version}",
        "manifest_digest": "0" * 64,
        "manifest_uri": "file:///writer-host/manifest.json",
        "component_count": 0,
        "published_at": "2026-08-14T00:00:00Z",
        "period_key": period_key,
        "period_grain": "MONTHLY",
        "scope_principal_id": scope,
        "tenant_id": tenant_id,
        "status": status,
    }
    index_path = store / "index" / f"{contract_id}.json"
    index_path.parent.mkdir(parents=True, exist_ok=True)
    versions = entries if entries is not None else []
    versions.append(entry)
    index_path.write_text(json.dumps({"contract_id": contract_id, "versions": versions}), encoding="utf-8")
    return entry


def _store_facade(root: Any) -> MarketDataFacade:
    # A fresh transport and client per call: nothing survives in process memory.
    return MarketDataFacade(
        client=DataPlatformClient(transport=PublishedProductStoreTransport(root)),
        enforce_auth=True,
    )


def _read_site_context(root: Any, principal: Principal) -> SiteMarketContext:
    return _store_facade(root).get_site_market_context(
        "site-taipei-001",
        period_grain=PeriodGrain.MONTHLY,
        period_key="2026-08",
        tenant_id="tenant-alpha",
        principal=principal,
    )


def test_published_store_reads_back_same_release_after_restart(
    tmp_path, sample_site_context_payload, expansion_principal
):
    entry = _publish(tmp_path, sample_site_context_payload)

    first = _read_site_context(tmp_path, expansion_principal)
    restarted = _read_site_context(tmp_path, expansion_principal)

    assert first == restarted
    assert restarted.identity.site_id == "site-taipei-001"
    served = PublishedProductStoreTransport(tmp_path).active_entries(_SMC)
    assert [(e["snapshot_id"], e["version"], e["document_sha256"]) for e in served] == [
        (entry["snapshot_id"], 1, entry["document_sha256"])
    ]
    doc = PublishedProductStoreTransport(tmp_path).fetch_document(
        _SMC, params={"site_id": "site-taipei-001", "tenant_id": "tenant-alpha"}
    )
    assert doc is not None
    assert hashlib.sha256(json.dumps(doc, sort_keys=True).encode()).hexdigest() == entry[
        "document_sha256"
    ]


def test_published_store_serves_only_the_active_version(
    tmp_path, sample_site_context_payload, expansion_principal
):
    old = copy.deepcopy(sample_site_context_payload)
    old["document_id"] = "smc-doc-old"
    entries: list[dict[str, Any]] = []
    _publish(tmp_path, old, status="superseded", snapshot_id="snap-old", entries=entries)
    _publish(tmp_path, sample_site_context_payload, version=2, entries=entries)

    served = PublishedProductStoreTransport(tmp_path).active_entries(_SMC)
    assert [(e["version"], e["snapshot_id"]) for e in served] == [(2, "snap-2026-08-a")]
    assert _read_site_context(tmp_path, expansion_principal).identity.site_id == "site-taipei-001"


@pytest.mark.parametrize("status", ["retracted", "suspended", "superseded"])
def test_published_store_rejects_withdrawn_or_expired_versions(
    tmp_path, sample_site_context_payload, expansion_principal, status
):
    _publish(tmp_path, sample_site_context_payload, status=status)
    with pytest.raises(MarketDataNotFoundError):
        _read_site_context(tmp_path, expansion_principal)


@pytest.mark.parametrize("withdraw_status", ["suspended", "retracted"])
def test_same_snapshot_gap_readiness_becomes_unavailable_after_withdraw(
    tmp_path, sample_site_context_payload, expansion_principal, withdraw_status
):
    """ODP-EMGI-PROVIDER-ACCEPTANCE-261227: compose existing consumer owners.

    Synthetic local publication, NOT a DPF capture or cross-host trace. Unlike
    the individual store and ranking tests, keep one client/service alive from
    published gap readback through ledger withdrawal, then restart it too.
    """
    from modules.market_intelligence_api.application.service import MarketIntelligenceService
    from modules.market_intelligence_api.domain.models import CandidateCompareRequest

    snapshot_id = "snap-offline-consumer-acceptance"
    doc = copy.deepcopy(sample_site_context_payload)
    doc["metadata"] = {"snapshot_id": snapshot_id}
    context = doc["contexts"][0]
    context["rent"] = {"status": "unavailable", "unavailable_reason": "SOURCE_NOT_ACQUIRED"}
    context["coverage"].update(
        overall_readiness="usable_with_gaps", has_gaps=True, domain_coverage={"RENT": "withheld"}
    )
    entry = _publish(tmp_path, doc, snapshot_id=snapshot_id)
    facade = _store_facade(tmp_path)
    scope = {"tenant_id": "tenant-alpha", "principal": expansion_principal}
    request = CandidateCompareRequest(
        site_ids=["site-taipei-001"], period_grain="MONTHLY", period_key="2026-08",
        tenant_id="tenant-alpha",
    )
    service = MarketIntelligenceService(facade=facade, enforce_auth=True)

    for reader in (facade, _store_facade(tmp_path)):
        served = reader.get_site_market_context_document("smc-doc-test-001", **scope)
        assert served.metadata["snapshot_id"] == entry["snapshot_id"] == snapshot_id
        assert served.contexts[0].source_support.source_dataset_ids == ["ds-1"]
        assert served.contexts[0].rent.unavailable_reason == "SOURCE_NOT_ACQUIRED"
    before = service.compare_candidates(request, principal=expansion_principal)
    assert before.readiness_breakdown == {"site-taipei-001": "usable_with_gaps"}
    assert before.domain_comparisons["rent"].values_by_candidate == {"site-taipei-001": None}
    assert before.best_in_class["rent"] is None

    # Model only the publisher's ledger transition, not its policy/trace owner.
    index_path = tmp_path / "published_products" / "index" / f"{_SMC}.json"
    ledger = json.loads(index_path.read_text(encoding="utf-8"))
    ledger["versions"][0]["status"] = withdraw_status
    index_path.write_text(json.dumps(ledger), encoding="utf-8")
    documents = tmp_path / "published_products" / "documents"
    document_path = documents / entry["document_uri"].split("/published_products/documents/", 1)[1]
    assert hashlib.sha256(document_path.read_bytes()).hexdigest() == entry["document_sha256"]

    for reader in (facade, _store_facade(tmp_path)):
        with pytest.raises(MarketDataNotFoundError):
            reader.get_site_market_context_document("smc-doc-test-001", **scope)
    for comparison in (service, MarketIntelligenceService(facade=_store_facade(tmp_path), enforce_auth=True)):
        after = comparison.compare_candidates(request, principal=expansion_principal)
        assert after.readiness_breakdown == {"site-taipei-001": "unavailable"}
        assert all(value is None for value in after.best_in_class.values())
        assert after.domain_comparisons["rent"].values_by_candidate == {"site-taipei-001": None}


def test_published_store_rejects_wrong_tenant(
    tmp_path, sample_site_context_payload, expansion_principal, foreign_tenant_principal
):
    _publish(tmp_path, sample_site_context_payload)
    with pytest.raises(MarketDataAuthorizationError):
        _read_site_context(tmp_path, foreign_tenant_principal)

    mislabelled = tmp_path / "mislabelled"
    _publish(mislabelled, sample_site_context_payload, tenant_id="tenant-beta")
    with pytest.raises(DataPlatformTenantConflictError) as conflict:
        PublishedProductStoreTransport(mislabelled).fetch_document(
            _SMC, params={"site_id": "site-taipei-001", "tenant_id": "tenant-beta"}
        )
    assert "tenant-alpha" not in f"{conflict.value} {conflict.value.details}"
    with pytest.raises(MarketDataNotFoundError):
        _read_site_context(mislabelled, expansion_principal)


def test_published_store_keeps_tenants_sharing_a_logical_key_apart(
    tmp_path, sample_site_context_payload, expansion_principal
):
    """The writer numbers a logical key's versions separately for every tenant."""
    entries: list[dict[str, Any]] = []
    _publish(tmp_path, sample_site_context_payload, entries=entries)
    other = copy.deepcopy(sample_site_context_payload)
    other["tenant_id"] = "tenant-beta"
    foreign = _publish(tmp_path, other, tenant_id="tenant-beta", entries=entries)

    assert _read_site_context(tmp_path, expansion_principal).identity.site_id == "site-taipei-001"
    store = PublishedProductStoreTransport(tmp_path)
    for tenant in ("tenant-alpha", "tenant-beta"):
        doc = store.fetch_document(_SMC, params={"site_id": "site-taipei-001", "tenant_id": tenant})
        assert doc is not None and doc["tenant_id"] == tenant
    assert store.fetch_document(_SMC, params={"tenant_id": "tenant-gamma"}) is None

    # Another tenant's damaged publication neither blocks nor informs this one.
    documents = tmp_path / "published_products" / "documents"
    (documents / foreign["document_uri"].split("/published_products/documents/", 1)[1]).unlink()
    assert _read_site_context(tmp_path, expansion_principal).identity.site_id == "site-taipei-001"
    with pytest.raises(DataPlatformIntegrityError):
        store.fetch_document(_SMC, params={"tenant_id": "tenant-beta"})


def test_published_store_does_not_answer_another_period(
    tmp_path, sample_site_context_payload, expansion_principal
):
    _publish(tmp_path, sample_site_context_payload)
    with pytest.raises(MarketDataNotFoundError):
        _store_facade(tmp_path).get_site_market_context(
            "site-taipei-001",
            period_grain=PeriodGrain.MONTHLY,
            period_key="2026-09",
            tenant_id="tenant-alpha",
            principal=expansion_principal,
        )


def _site_context_for(payload: dict[str, Any], period: str) -> dict[str, Any]:
    doc = copy.deepcopy(payload)
    doc.update(document_id=f"smc.{period}", period_key=period)
    doc["contexts"][0]["period_key"] = period
    return doc


def _publish_periods(root: Any, payload: dict[str, Any], *periods: tuple[str, str]) -> None:
    entries: list[dict[str, Any]] = []
    for period, status in periods:
        _publish(
            root,
            _site_context_for(payload, period),
            logical_key=f"smc.{period}",
            period_key=period,
            status=status,
            entries=entries,
        )


def _default_period(root: Any, principal: Principal) -> str:
    return _store_facade(root).get_site_market_context(
        "site-taipei-001", tenant_id="tenant-alpha", principal=principal
    ).period_key


def test_published_store_defaults_to_the_newest_period_not_the_last_published(
    tmp_path, sample_site_context_payload, expansion_principal
):
    _publish_periods(
        tmp_path,
        sample_site_context_payload,
        ("2026-06", "active"),
        ("2026-08", "active"),
        ("2026-07", "active"),
    )
    assert _default_period(tmp_path, expansion_principal) == "2026-08"

    # A withdrawn period is not served, by default or by name.
    withdrawn = tmp_path / "withdrawn"
    _publish_periods(
        withdrawn, sample_site_context_payload, ("2026-07", "active"), ("2026-08", "retracted")
    )
    assert _default_period(withdrawn, expansion_principal) == "2026-07"
    with pytest.raises(MarketDataNotFoundError):
        _read_site_context(withdrawn, expansion_principal)


def test_published_store_never_replaces_a_damaged_newest_period_with_an_older_one(
    tmp_path, sample_site_context_payload, expansion_principal
):
    _publish_periods(
        tmp_path, sample_site_context_payload, ("2026-07", "active"), ("2026-08", "active")
    )
    [newest] = (tmp_path / "published_products" / "documents").glob("**/smc.2026-08/**/*.json")
    newest.unlink()
    with pytest.raises(MarketDataFacadeError) as refused:
        _default_period(tmp_path, expansion_principal)
    assert not isinstance(refused.value, MarketDataNotFoundError)


def test_published_store_does_not_guess_between_periods_it_cannot_order(
    tmp_path, sample_site_context_payload, expansion_principal
):
    entries: list[dict[str, Any]] = []
    for period, stated in (("2026-07", "2026-07"), ("2026-08", None)):
        _publish(
            tmp_path,
            _site_context_for(sample_site_context_payload, period),
            logical_key=f"smc.{period}",
            period_key=stated,
            entries=entries,
        )
    with pytest.raises(MarketDataValidationError):
        _default_period(tmp_path, expansion_principal)
    assert _read_site_context(tmp_path, expansion_principal).period_key == "2026-08"


def _site_in_period(
    payload: dict[str, Any], site_id: str, period: str, population: float
) -> dict[str, Any]:
    doc = _site_context_for(payload, period)
    doc["document_id"] = f"smc.{site_id}.{period}"
    context = doc["contexts"][0]
    context["context_id"] = f"smc-ctx-{site_id}-{period}"
    context["identity"]["site_id"] = site_id
    context["demand"]["total_population"] = population
    return doc


def _publish_site_periods(
    root: Any, payload: dict[str, Any], *published: tuple[str, str, float]
) -> None:
    entries: list[dict[str, Any]] = []
    for site_id, period, population in published:
        _publish(
            root,
            _site_in_period(payload, site_id, period, population),
            logical_key=f"{site_id}:{period}",
            period_key=period,
            entries=entries,
        )


#: Site A is published for two periods, site B only for the older one (the
#: reviewed case: A in 2026-10 and 2026-11, B in 2026-10 only).
_A_NEWER_THAN_B = (
    ("site-a", "2026-07", 41000.0),
    ("site-a", "2026-08", 51000.0),
    ("site-b", "2026-07", 35000.0),
)


def _compare_in_store(
    root: Any, principal: Principal, site_ids: Sequence[str], *, period_key: str | None = None
):
    from modules.market_intelligence_api.application.service import MarketIntelligenceService
    from modules.market_intelligence_api.domain.models import CandidateCompareRequest

    service = MarketIntelligenceService(facade=_store_facade(root), enforce_auth=True)
    return service.compare_candidates(
        CandidateCompareRequest(
            site_ids=list(site_ids),
            period_grain="MONTHLY",
            period_key=period_key,
            tenant_id="tenant-alpha",
        ),
        principal=principal,
    )


def test_published_store_default_period_is_the_publications_not_the_items(
    tmp_path, sample_site_context_payload, expansion_principal
):
    _publish_site_periods(tmp_path, sample_site_context_payload, *_A_NEWER_THAN_B)
    facade = _store_facade(tmp_path)

    def read(site_id: str, **period: str) -> SiteMarketContext:
        return facade.get_site_market_context(
            site_id, tenant_id="tenant-alpha", principal=expansion_principal, **period
        )

    assert read("site-a").period_key == "2026-08"
    # Site B is not answered from an older month in place of the current one.
    with pytest.raises(MarketDataNotFoundError):
        read("site-b")
    # Both periods stay valid when named.
    for site_id in ("site-a", "site-b"):
        assert read(site_id, period_key="2026-07").period_key == "2026-07"


@pytest.mark.parametrize("order", [("site-a", "site-b"), ("site-b", "site-a")])
def test_compare_never_ranks_candidates_of_different_periods_together(
    tmp_path, sample_site_context_payload, expansion_principal, order
):
    _publish_site_periods(tmp_path, sample_site_context_payload, *_A_NEWER_THAN_B)

    result = _compare_in_store(tmp_path, expansion_principal, order)

    assert result.period_key == "2026-08"
    assert {c.site_id: c.period_key for c in result.candidates} == {
        "site-a": "2026-08",
        "site-b": "2026-08",
    }
    by_id = {c.site_id: c for c in result.candidates}
    assert by_id["site-a"].population == 51000.0
    assert by_id["site-b"].overall_readiness == "unavailable"
    assert by_id["site-b"].population is None
    assert by_id["site-b"].reasons == [
        "Site context not published for site_id=site-b in period 2026-08; "
        "not comparable with the other candidates"
    ]
    demand = result.domain_comparisons["demand"]
    assert demand.values_by_candidate == {"site-a": 51000.0, "site-b": None}
    assert demand.missing_candidate_ids == ["site-b"]
    assert result.best_in_class["demand"] == "site-a"
    assert result.to_dict()["period_key"] == "2026-08"


def test_compare_in_a_named_period_reads_every_candidate_in_it(
    tmp_path, sample_site_context_payload, expansion_principal
):
    _publish_site_periods(tmp_path, sample_site_context_payload, *_A_NEWER_THAN_B)

    result = _compare_in_store(
        tmp_path, expansion_principal, ["site-a", "site-b"], period_key="2026-07"
    )
    assert result.period_key == "2026-07"
    assert {c.site_id: (c.period_key, c.population) for c in result.candidates} == {
        "site-a": ("2026-07", 41000.0),
        "site-b": ("2026-07", 35000.0),
    }
    assert result.best_in_class["demand"] == "site-a"
    assert all(not c.reasons for c in result.candidates)

    # A period nobody publishes ranks nobody, and says so for each candidate.
    empty = _compare_in_store(
        tmp_path, expansion_principal, ["site-a", "site-b"], period_key="2026-09"
    )
    assert empty.period_key == "2026-09"
    assert empty.best_in_class["demand"] is None
    assert [c.reasons for c in empty.candidates] == [
        [
            f"Site context not published for site_id={site} in period 2026-09; "
            "not comparable with the other candidates"
        ]
        for site in ("site-a", "site-b")
    ]


def test_compare_with_a_single_published_period_ranks_every_candidate(
    tmp_path, sample_site_context_payload, expansion_principal
):
    _publish_site_periods(
        tmp_path,
        sample_site_context_payload,
        ("site-a", "2026-08", 51000.0),
        ("site-b", "2026-08", 35000.0),
    )

    result = _compare_in_store(tmp_path, expansion_principal, ["site-b", "site-a"])

    assert result.period_key == "2026-08"
    assert result.domain_comparisons["demand"].values_by_candidate == {
        "site-a": 51000.0,
        "site-b": 35000.0,
    }
    assert result.best_in_class["demand"] == "site-a"


def test_compare_still_refuses_two_publications_of_one_candidate_in_its_period(
    tmp_path, sample_site_context_payload, expansion_principal
):
    _publish_site_periods(
        tmp_path,
        sample_site_context_payload,
        ("site-a", "2026-08", 51000.0),
        ("site-b", "2026-08", 35000.0),
    )
    rival = _site_in_period(sample_site_context_payload, "site-a", "2026-08", 99000.0)
    rival["document_id"] = "smc.site-a.rival"
    index = json.loads(
        (tmp_path / "published_products" / "index" / f"{_SMC}.json").read_text(encoding="utf-8")
    )
    _publish(
        tmp_path, rival, logical_key="site-a:rival", period_key="2026-08", entries=index["versions"]
    )

    for period_key in (None, "2026-08"):
        with pytest.raises(MarketIntelligenceValidationError) as refused:
            _compare_in_store(
                tmp_path, expansion_principal, ["site-a", "site-b"], period_key=period_key
            )
        assert "contexts:ambiguous_target" in refused.value.details["integrity_violations"]


def test_published_store_rejects_a_ledger_period_its_document_contradicts(
    tmp_path, sample_site_context_payload
):
    _publish(tmp_path, sample_site_context_payload, period_key="2026-09")
    with pytest.raises(DataPlatformIntegrityError) as conflict:
        PublishedProductStoreTransport(tmp_path).fetch_document(_SMC)
    assert conflict.value.details["integrity_violations"] == ["period_key:conflict"]


def _gap_document(period: str, **changes: Any) -> dict[str, Any]:
    # As the platform publishes it: the contract declares no tenant field.
    return {
        "contract_version": "emgi.data-gap.v1",
        "generated_at": f"{period}-28T00:00:00Z",
        "surface_id": f"surf.platform.{period}",
        "metadata": {"period_key": period},
        "gaps": [
            {
                "contract_version": "emgi.data-gap.v1",
                "gap_id": f"gap.open_poi.{period}.stale",
                "gap_kind": "stale",
                "blocking": False,
                "dataset_id": "ds.open_poi",
                "detail": "Cell is stale",
                "detected_at": f"{period}-28T00:00:00Z",
                "domain": "platform",
                "reason_code": "stale_beyond_sla",
                "remediation": "await_scheduled_refresh",
                "scope_principal_id": "scope.platform.public",
                "surface_id": f"surf.platform.{period}",
            }
        ],
        **changes,
    }


def _store_repository(root: Any) -> DataPlatformMarketIntelligenceRepository:
    return DataPlatformMarketIntelligenceRepository(_store_facade(root))


@pytest.mark.parametrize("periods", [("2026-08",), ("2026-07", "2026-08")])
def test_published_store_lists_gaps_for_the_tenant_the_ledger_names(tmp_path, periods):
    entries: list[dict[str, Any]] = []
    for tenant in ("tenant-alpha", "tenant-beta"):
        for period in periods:
            _publish(
                tmp_path,
                _gap_document(period),
                contract_id="emgi.data-gap.v1",
                logical_key=f"gaps.platform.{period}",
                period_key=period,
                tenant_id=tenant,
                entries=entries,
            )

    repository = _store_repository(tmp_path)
    assert [gap.gap_id for gap in repository.list_data_gaps(tenant_id="tenant-alpha")] == [
        f"gap.open_poi.{period}.stale" for period in periods
    ]
    assert repository.list_data_gaps(tenant_id="tenant-gamma") == []


@pytest.mark.parametrize(
    "changes",
    [
        {"contract_version": "emgi.data-gap.v2"},
        {"generated_at": "not-a-time"},
        {"surface_id": "surf.platform.other"},
        {"gaps": [{"gap_id": "incomplete"}]},
    ],
)
def test_published_store_checks_every_gap_document_it_splits(tmp_path, changes):
    entries: list[dict[str, Any]] = []
    for period, doc in (
        ("2026-07", _gap_document("2026-07", **changes)),
        ("2026-08", _gap_document("2026-08")),
    ):
        _publish(
            tmp_path,
            doc,
            contract_id="emgi.data-gap.v1",
            logical_key=f"gaps.platform.{period}",
            period_key=period,
            entries=entries,
        )
    with pytest.raises(MarketIntelligenceValidationError):
        _store_repository(tmp_path).list_data_gaps(tenant_id="tenant-alpha")


def test_published_store_lists_every_active_acquisition_plan(tmp_path):
    entries: list[dict[str, Any]] = []
    for period, tenant, status in (
        ("2026-06", "tenant-alpha", "retracted"),
        ("2026-07", "tenant-alpha", "active"),
        ("2026-08", "tenant-alpha", "active"),
        ("2026-08", "tenant-beta", "active"),
    ):
        plan = {
            "plan_id": f"acq.plan.{period}",
            "plan_version": 1,
            "site_context_id": f"site-context.{period}",
            "coverage_surface_id": f"surf.platform.{period}",
            "effective_as_of": f"{period}-28T00:00:00Z",
            "knowledge_as_of": f"{period}-28T00:00:00Z",
            "status": "proposed",
            "experiments": [],
            "gaps": [],
            "metadata": {"tenant_id": tenant},
            "policy": {},
        }
        _publish(
            tmp_path,
            plan,
            contract_id="emgi.data-acquisition-plan.v1",
            logical_key=plan["plan_id"],
            period_key=period,
            tenant_id=tenant,
            status=status,
            entries=entries,
        )

    repository = _store_repository(tmp_path)
    plans = repository.list_acquisition_plans(tenant_id="tenant-alpha")
    assert [plan.plan_id for plan in plans] == ["acq.plan.2026-07", "acq.plan.2026-08"]
    plan = repository.get_acquisition_plan("acq.plan.2026-08", tenant_id="tenant-alpha")
    assert plan.site_context_id == "site-context.2026-08"
    with pytest.raises(MarketIntelligenceNotFoundError):
        repository.get_acquisition_plan("acq.plan.2026-06", tenant_id="tenant-alpha")


def test_published_store_rejects_wrong_contract_version(
    tmp_path, sample_site_context_payload, expansion_principal
):
    doc = copy.deepcopy(sample_site_context_payload)
    doc["contract_version"] = "emgi.site-market-context.v2"
    _publish(tmp_path, doc)
    with pytest.raises((MarketDataValidationError, MarketDataFacadeError)):
        _read_site_context(tmp_path, expansion_principal)


def test_published_store_rejects_corrupted_bytes(
    tmp_path, sample_site_context_payload, expansion_principal
):
    entry = _publish(tmp_path, sample_site_context_payload)
    store = tmp_path / "published_products" / "documents"
    doc_path = store / entry["document_uri"].split("/published_products/documents/", 1)[1]
    doc_path.write_bytes(doc_path.read_bytes().replace(b"tenant-alpha", b"tenant-alphA"))

    with pytest.raises(DataPlatformIntegrityError):
        PublishedProductStoreTransport(tmp_path).fetch_document(_SMC)
    with pytest.raises(MarketDataFacadeError):
        _read_site_context(tmp_path, expansion_principal)


def test_published_store_rejects_missing_bytes_and_unsafe_uri(
    tmp_path, sample_site_context_payload
):
    entry = _publish(tmp_path, sample_site_context_payload)
    escaped = dict(entry, document_uri="file:///x/published_products/documents/../../etc/passwd")
    index_path = tmp_path / "published_products" / "index" / f"{_SMC}.json"
    index_path.write_text(json.dumps({"contract_id": _SMC, "versions": [escaped]}))
    with pytest.raises(DataPlatformIntegrityError):
        PublishedProductStoreTransport(tmp_path).fetch_document(_SMC)

    missing = dict(entry, document_uri=entry["document_uri"].replace(".json", "-gone.json"))
    index_path.write_text(json.dumps({"contract_id": _SMC, "versions": [missing]}))
    with pytest.raises(DataPlatformIntegrityError):
        PublishedProductStoreTransport(tmp_path).fetch_document(_SMC)


def test_published_store_rejects_ambiguous_or_corrupt_ledger(
    tmp_path, sample_site_context_payload
):
    entries: list[dict[str, Any]] = []
    _publish(tmp_path, sample_site_context_payload, entries=entries)
    _publish(tmp_path, sample_site_context_payload, version=2, entries=entries)
    with pytest.raises(DataPlatformIntegrityError):
        PublishedProductStoreTransport(tmp_path).fetch_document(_SMC)

    index_path = tmp_path / "published_products" / "index" / f"{_SMC}.json"
    index_path.write_text("{not json")
    with pytest.raises(DataPlatformIntegrityError):
        PublishedProductStoreTransport(tmp_path).query_records(_SMC)


def test_published_store_unreachable_is_a_transport_failure(tmp_path, expansion_principal):
    with pytest.raises(DataPlatformConnectionError):
        PublishedProductStoreTransport(tmp_path / "unmounted").fetch_document(_SMC)
    with pytest.raises(MarketDataFacadeError):
        _read_site_context(tmp_path / "unmounted", expansion_principal)


def test_published_store_binding_comes_from_platform_publish_env(tmp_path):
    assert PublishedProductStoreTransport.from_environment({}) is None
    bound = PublishedProductStoreTransport.from_environment(
        {"ODAY_PUBLISHED_PRODUCTS_ROOT": str(tmp_path), "ODAY_PUBLISHED_PRODUCTS_PREFIX": "/p/"}
    )
    assert bound is not None and bound.store_dir == tmp_path / "p"


# ===========================================================================
# 5. MarketDataFacade Authorized Queries
# ===========================================================================

def test_facade_authorized_site_market_context(facade, expansion_principal):
    ctx = facade.get_site_market_context(
        "site-taipei-001",
        period_grain=PeriodGrain.MONTHLY,
        period_key="2026-08",
        tenant_id="tenant-alpha",
        principal=expansion_principal,
    )
    assert isinstance(ctx, SiteMarketContext)
    assert ctx.identity.site_id == "site-taipei-001"
    assert ctx.coverage.overall_readiness is ReadinessLevel.ready


def test_facade_authorized_market_cell_profile(facade, site_reviewer_principal):
    prof = facade.get_market_cell_profile(
        "8928308280fffff",
        period_grain=PeriodGrain.MONTHLY,
        period_key="2026-08",
        tenant_id="tenant-alpha",
        principal=site_reviewer_principal,
    )
    assert isinstance(prof, MarketCellProfile)
    assert prof.cell_id == "8928308280fffff"


def test_facade_authorized_catchment_profile(facade, expansion_principal):
    prof = facade.get_catchment_profile(
        "catchment-xinyi-10m",
        period_grain=PeriodGrain.MONTHLY,
        period_key="2026-08",
        tenant_id="tenant-alpha",
        principal=expansion_principal,
    )
    assert isinstance(prof, CatchmentProfile)
    assert prof.profile_id == "catchment-xinyi-10m"


def test_facade_authorized_property_and_listing(facade, site_reviewer_principal):
    prop = facade.get_property_entity("prop-tw-001", tenant_id="tenant-alpha", principal=site_reviewer_principal)
    assert isinstance(prop, PropertyEntity)
    assert prop.property_id == "prop-tw-001"

    listing = facade.get_listing_observation("list-obs-001", tenant_id="tenant-alpha", principal=site_reviewer_principal)
    assert isinstance(listing, PropertyListingObservation)
    assert listing.listing_obs_id == "list-obs-001"


def test_facade_authorized_foundation_datasets(facade, data_owner_principal):
    store = facade.get_store_reference("store-101", principal=data_owner_principal)
    assert isinstance(store, StoreReference)
    assert store.store_id == "store-101"

    cov = facade.get_store_day_coverage("store-101", "2026-08-14", principal=data_owner_principal)
    assert isinstance(cov, StoreDayCoverage)
    assert cov.coverage.is_complete is True

    perf = facade.get_store_daily_performance("store-101", "2026-08-14", principal=data_owner_principal)
    assert isinstance(perf, StoreDailyPerformance)
    assert perf.transaction_count == 350

    op_start = facade.get_operational_start_observation("store-101", principal=data_owner_principal)
    assert isinstance(op_start, OperationalStartObservation)
    assert op_start.store_id == "store-101"

    cfg = facade.get_platform_foundation_config(principal=data_owner_principal)
    assert isinstance(cfg, EMGIPlatformFoundationConfig)


# ===========================================================================
# 6. MarketDataFacade Authorization & Security Gates (Issue B1)
# ===========================================================================

def test_facade_requires_principal_when_auth_enforced(facade):
    with pytest.raises(MarketDataAuthorizationError) as exc_info:
        facade.get_site_market_context("site-taipei-001", principal=None)
    assert exc_info.value.code == "authentication_required"


def test_facade_unauthenticated_principal_denied(facade):
    with pytest.raises(MarketDataAuthorizationError) as exc_info:
        facade.get_site_market_context("site-taipei-001", principal=ANONYMOUS)
    assert exc_info.value.code == "unauthenticated_principal"


def test_facade_principal_with_zero_roles_denied(facade):
    """Authenticated principal with empty roles must be denied with role_unauthorized."""
    zero_role_principal = Principal(
        subject_id="user-no-roles",
        roles=frozenset(),
        scope=Scope(tenant_id="tenant-alpha", clearance=DataClassification.CONFIDENTIAL),
        authenticated=True,
    )
    with pytest.raises(MarketDataAuthorizationError) as exc_info:
        facade.get_site_market_context("site-taipei-001", tenant_id="tenant-alpha", principal=zero_role_principal)
    assert exc_info.value.code == "role_unauthorized"


def test_facade_unauthorized_role_rejected(facade):
    custom_role_principal = Principal(
        subject_id="unknown-role-user",
        roles=frozenset({"unknown_role"}),  # type: ignore
        scope=Scope(tenant_id="tenant-alpha", clearance=DataClassification.CONFIDENTIAL),
        authenticated=True,
    )
    with pytest.raises(MarketDataAuthorizationError) as exc_info:
        facade.get_site_market_context("site-taipei-001", tenant_id="tenant-alpha", principal=custom_role_principal)
    assert exc_info.value.code == "role_unauthorized"


def test_facade_cross_tenant_isolation_denied(facade, foreign_tenant_principal):
    # Principal from tenant-beta attempts to read resource for tenant-alpha
    with pytest.raises(MarketDataAuthorizationError) as exc_info:
        facade.get_site_market_context(
            "site-taipei-001",
            tenant_id="tenant-alpha",
            principal=foreign_tenant_principal,
        )
    assert exc_info.value.code == "cross_tenant_access_denied"


def test_facade_platform_admin_denied_cross_tenant_without_waiver(
    facade, platform_admin_principal
):
    """PLATFORM_ADMIN must fail closed on cross-tenant access without an approved waiver."""
    with pytest.raises(MarketDataAuthorizationError) as exc_info:
        facade.get_site_market_context(
            "site-taipei-001",
            tenant_id="tenant-alpha",
            principal=platform_admin_principal,
        )
    assert exc_info.value.code in {"cross_tenant_access_denied", "missing_tenant"}


def test_facade_platform_admin_allowed_cross_tenant_with_waiver(
    facade, platform_admin_principal
):
    """PLATFORM_ADMIN with a formal, time-bounded waiver is permitted and audited."""
    from datetime import UTC, datetime, timedelta

    waiver = TenantAccessWaiver(
        waiver_id="WAIVER-ADMIN-TEST",
        principal_id="admin-platform-1",
        target_tenant_id="tenant-alpha",
        approved_by="ciso",
        reason="Security audit",
        expires_at=datetime.now(UTC) + timedelta(days=1),
    )
    registry = TenantAccessWaiverRegistry()
    registry.register(waiver)
    authorized_facade = MarketDataFacade(
        client=facade.client,
        auth_engine=facade.auth_engine,
        enforce_auth=True,
        waiver_registry=registry,
    )
    ctx = authorized_facade.get_site_market_context(
        "site-taipei-001",
        tenant_id="tenant-alpha",
        principal=platform_admin_principal,
        waiver=waiver,
    )
    assert isinstance(ctx, SiteMarketContext)
    assert ctx.identity.site_id == "site-taipei-001"



def test_facade_insufficient_clearance_denied(facade):
    low_clearance_principal = Principal(
        subject_id="low-clearance-user",
        roles=frozenset({Role.EXPANSION_USER}),
        scope=Scope(tenant_id="tenant-alpha", clearance=DataClassification.PUBLIC),
        authenticated=True,
    )
    with pytest.raises(MarketDataAuthorizationError) as exc_info:
        facade.get_site_market_context(
            "site-taipei-001",
            tenant_id="tenant-alpha",
            principal=low_clearance_principal,
        )
    assert exc_info.value.code == "insufficient_clearance"


# ===========================================================================
# 7. MarketDataFacade Error Propagation
# ===========================================================================

def test_facade_not_found_raises_market_data_not_found(facade, expansion_principal):
    with pytest.raises(MarketDataNotFoundError) as exc_info:
        facade.get_site_market_context("missing-site", tenant_id="tenant-alpha", principal=expansion_principal)
    assert exc_info.value.code == "market_data_not_found"


def test_facade_validation_error_raises_market_data_validation(seeded_transport, expansion_principal):
    # Insert corrupt site context
    seeded_transport.store_document(
        "emgi.site-market-context.v1",
        "bad-doc",
        {"document_id": "bad-doc", "period_grain": "BAD_VAL"},
    )
    client = DataPlatformClient(transport=seeded_transport)
    facade = MarketDataFacade(client=client, enforce_auth=True)

    with pytest.raises(MarketDataValidationError) as exc_info:
        facade.get_site_market_context_document(document_id="bad-doc", tenant_id="tenant-alpha", principal=expansion_principal)
    assert exc_info.value.code == "market_data_validation_error"


# ===========================================================================
# 8. Architectural Invariants & Boundary Compliance
# ===========================================================================

def test_facade_strictly_read_only_no_write_or_provider_credentials():
    # Assert facade and client have zero write / mutation / credential methods
    banned_prefixes = ("save_", "insert_", "update_", "delete_", "crawl_", "fetch_raw_", "write_")
    for cls in (MarketDataFacade, DataPlatformClient):
        for attr in dir(cls):
            assert not any(attr.startswith(p) for p in banned_prefixes), f"Banned method {attr} found on {cls.__name__}"


# ===========================================================================
# 9. Rejection Findings Regression Tests (B1, C1, C2)
# ===========================================================================

def test_b1_rbac_bypass_authenticated_principal_zero_roles_rejected(facade):
    """B1: Authenticated principal with zero roles must not bypass RBAC."""
    zero_role_principal = Principal(
        subject_id="zero-role-attacker",
        roles=frozenset(),
        scope=Scope(tenant_id="tenant-alpha", clearance=DataClassification.CONFIDENTIAL),
        authenticated=True,
    )
    with pytest.raises(MarketDataAuthorizationError) as exc_info:
        facade.get_site_market_context("site-taipei-001", tenant_id="tenant-alpha", principal=zero_role_principal)
    assert exc_info.value.code == "role_unauthorized"


def test_c1_period_grain_and_period_key_filtering(client, facade, expansion_principal):
    """C1: period_grain and period_key must not be bypassed or ignored."""
    # Seeded document has period_grain=MONTHLY, period_key=2026-08
    # Exact match works
    ctx = client.get_site_market_context("site-taipei-001", period_grain=PeriodGrain.MONTHLY, period_key="2026-08")
    assert ctx.period_grain is PeriodGrain.MONTHLY
    assert ctx.period_key == "2026-08"

    # Mismatched grain (DAILY instead of MONTHLY) raises DocumentNotFound
    with pytest.raises(DataPlatformDocumentNotFoundError):
        client.get_site_market_context("site-taipei-001", period_grain=PeriodGrain.DAILY, period_key="2026-08")

    # Mismatched period_key raises DocumentNotFound
    with pytest.raises(DataPlatformDocumentNotFoundError):
        client.get_site_market_context("site-taipei-001", period_grain=PeriodGrain.MONTHLY, period_key="1999-01")

    # Facade wraps into MarketDataNotFoundError
    with pytest.raises(MarketDataNotFoundError):
        facade.get_site_market_context(
            "site-taipei-001",
            period_grain=PeriodGrain.DAILY,
            period_key="1999-01",
            tenant_id="tenant-alpha",
            principal=expansion_principal,
        )


def test_c2_polymorphic_transport_compatibility(sample_site_context_payload):
    """C2: DataPlatformClient works with custom transport protocol without isinstance branching."""
    class CustomTransport:
        def fetch_document(
            self,
            contract_id: str,
            *,
            document_id: str | None = None,
            params: Any = None,
        ) -> dict[str, Any] | None:
            if contract_id == "emgi.site-market-context.v1":
                return sample_site_context_payload
            return None

        def query_records(self, contract_id: str, *, filter_params: Any = None) -> list[dict[str, Any]]:
            return []

    client_custom = DataPlatformClient(transport=CustomTransport())
    ctx = client_custom.get_site_market_context("site-taipei-001", period_grain=PeriodGrain.MONTHLY, period_key="2026-08")
    assert ctx.identity.site_id == "site-taipei-001"


# ===========================================================================
# 10. Rejection Round 2 Regression Tests (T1, T2, T3, M1, M2)
# ===========================================================================

def test_t1_t2_two_tenant_isolation_and_default_scoping(
    sample_site_context_payload,
    sample_cell_profile_payload,
    sample_catchment_profile_payload,
    sample_property_observation_payload,
):
    """T1 & T2: Multi-tenant test verifying default tenant scoping and full property entity isolation."""
    # Build distinct payloads for tenant-beta
    site_beta_payload = dict(sample_site_context_payload)
    site_beta_payload["document_id"] = "smc-doc-beta-001"
    site_beta_payload["tenant_id"] = "tenant-beta"
    site_beta_payload["contexts"] = [
        {
            **sample_site_context_payload["contexts"][0],
            "context_id": "smc-ctx-beta-001",
            "identity": {
                **sample_site_context_payload["contexts"][0]["identity"],
                "site_id": "site-beta-001",
                "site_name": "Beta Store #1",
            },
        }
    ]

    cell_beta_payload = dict(sample_cell_profile_payload)
    cell_beta_payload["profile_id"] = "mcp-doc-beta-001"
    cell_beta_payload["tenant_id"] = "tenant-beta"
    cell_beta_payload["cells"] = [
        {
            **sample_cell_profile_payload["cells"][0],
            "cell_id": "8928308280bffff",
            "h3_index": "8928308280bffff",
        }
    ]

    cat_beta_payload = dict(sample_catchment_profile_payload)
    cat_beta_payload["document_id"] = "cp-doc-beta-001"
    cat_beta_payload["tenant_id"] = "tenant-beta"
    cat_beta_payload["profiles"] = [
        {
            **sample_catchment_profile_payload["profiles"][0],
            "profile_id": "catchment-beta-10m",
            "boundary": {
                **sample_catchment_profile_payload["profiles"][0]["boundary"],
                "catchment_id": "catchment-beta-10m",
            },
        }
    ]

    prop_beta_payload = {
        "created_at": "2026-08-14T00:00:00Z",
        "contract_id": "emgi.property-observation.v1",
        "metadata": {"tenant_id": "tenant-beta"},
        "tenant_id": "tenant-beta",
        "properties": [
            {
                "property_id": "prop-beta-001",
                "county": "Taichung City",
                "district": "Xitun",
                "normalized_address": "No. 100, Taiwan Blvd.",
                "created_at": "2026-08-01T00:00:00Z",
                "updated_at": "2026-08-14T00:00:00Z",
            }
        ],
        "listing_observations": [
            {
                "listing_obs_id": "list-beta-001",
                "property_id": "prop-beta-001",
                "channel": "listing_portal",
                "observed_at": "2026-08-14T00:00:00Z",
                "first_seen_at": "2026-08-01T00:00:00Z",
                "last_seen_at": "2026-08-14T00:00:00Z",
                "listing_status": "ACTIVE",
                "listing_kind": "RENTAL",
                "monthly_rent": 45000,
                "floor_area_ping": 22.0,
            }
        ],
        "status_histories": [],
    }

    prop_alpha_payload = {
        **sample_property_observation_payload,
        "metadata": {"tenant_id": "tenant-alpha"},
        "tenant_id": "tenant-alpha",
    }

    transport = InMemoryDataPlatformTransport()
    # Seed tenant-alpha
    transport.store_document("emgi.site-market-context.v1", "smc-doc-test-001", sample_site_context_payload)
    transport.store_document("emgi.market-cell-profile.v1", "mcp-doc-001", sample_cell_profile_payload)
    transport.store_document("emgi.catchment-profile.v1", "cp-doc-001", sample_catchment_profile_payload)
    transport.store_document("emgi.property-observation.v1", "prop-doc-001", prop_alpha_payload)

    # Seed tenant-beta
    transport.store_document("emgi.site-market-context.v1", "smc-doc-beta-001", site_beta_payload)
    transport.store_document("emgi.market-cell-profile.v1", "mcp-doc-beta-001", cell_beta_payload)
    transport.store_document("emgi.catchment-profile.v1", "cp-doc-beta-001", cat_beta_payload)
    transport.store_document("emgi.property-observation.v1", "prop-doc-beta-001", prop_beta_payload)

    client = DataPlatformClient(transport=transport)
    facade = MarketDataFacade(client=client, enforce_auth=True)

    principal_alpha = Principal(
        subject_id="user-alpha",
        roles=frozenset({Role.EXPANSION_USER}),
        scope=Scope(tenant_id="tenant-alpha", clearance=DataClassification.CONFIDENTIAL),
        authenticated=True,
    )
    principal_beta = Principal(
        subject_id="user-beta",
        roles=frozenset({Role.EXPANSION_USER}),
        scope=Scope(tenant_id="tenant-beta", clearance=DataClassification.CONFIDENTIAL),
        authenticated=True,
    )

    # T2: Missing tenant_id fails closed with missing_tenant
    with pytest.raises(MarketDataAuthorizationError) as exc_info:
        facade.get_site_market_context(
            "site-taipei-001",
            period_grain=PeriodGrain.MONTHLY,
            period_key="2026-08",
            principal=principal_alpha,
        )
    assert exc_info.value.code == "missing_tenant"

    # T2: Explicit matching tenant_id succeeds
    ctx_alpha = facade.get_site_market_context(
        "site-taipei-001",
        period_grain=PeriodGrain.MONTHLY,
        period_key="2026-08",
        tenant_id="tenant-alpha",
        principal=principal_alpha,
    )
    assert ctx_alpha.identity.site_id == "site-taipei-001"

    ctx_beta = facade.get_site_market_context(
        "site-beta-001",
        period_grain=PeriodGrain.MONTHLY,
        period_key="2026-08",
        tenant_id="tenant-beta",
        principal=principal_beta,
    )
    assert ctx_beta.identity.site_id == "site-beta-001"

    # T2: Cross-tenant read attempts with explicit foreign tenant are denied by gate
    with pytest.raises(MarketDataAuthorizationError) as exc_info:
        facade.get_site_market_context(
            "site-beta-001",
            period_grain=PeriodGrain.MONTHLY,
            period_key="2026-08",
            tenant_id="tenant-beta",
            principal=principal_alpha,
        )
    assert exc_info.value.code == "cross_tenant_access_denied"

    # T1: Property Entity and Listing Observation isolation
    prop_a = facade.get_property_entity("prop-tw-001", tenant_id="tenant-alpha", principal=principal_alpha)
    assert prop_a.property_id == "prop-tw-001"

    prop_b = facade.get_property_entity("prop-beta-001", tenant_id="tenant-beta", principal=principal_beta)
    assert prop_b.property_id == "prop-beta-001"

    # Principal Alpha querying Principal Beta's property entity with foreign tenant is denied
    with pytest.raises(MarketDataAuthorizationError) as exc_info:
        facade.get_property_entity("prop-beta-001", tenant_id="tenant-beta", principal=principal_alpha)
    assert exc_info.value.code == "cross_tenant_access_denied"

    # Principal Beta querying Principal Alpha's property entity with foreign tenant is denied
    with pytest.raises(MarketDataAuthorizationError) as exc_info:
        facade.get_property_entity("prop-tw-001", tenant_id="tenant-alpha", principal=principal_beta)
    assert exc_info.value.code == "cross_tenant_access_denied"

    # Listing observation isolation
    listing_a = facade.get_listing_observation("list-obs-001", tenant_id="tenant-alpha", principal=principal_alpha)
    assert listing_a.listing_obs_id == "list-obs-001"

    with pytest.raises(MarketDataAuthorizationError) as exc_info:
        facade.get_listing_observation("list-beta-001", tenant_id="tenant-beta", principal=principal_alpha)
    assert exc_info.value.code == "cross_tenant_access_denied"



def test_m1_m2_authorization_engine_security_audit_events(facade, foreign_tenant_principal):
    """M1 & M2: Security denials and audited reads write canonical AuditEvents to AuthorizationEngine."""
    engine = AuthorizationEngine()
    facade_with_engine = MarketDataFacade(client=facade.client, auth_engine=engine, enforce_auth=True)

    # 1. Unauthenticated denial emits audit event
    with pytest.raises(MarketDataAuthorizationError):
        facade_with_engine.get_site_market_context("site-taipei-001", principal=ANONYMOUS)

    # 2. Cross-tenant denial emits audit event
    with pytest.raises(MarketDataAuthorizationError):
        facade_with_engine.get_site_market_context(
            "site-taipei-001",
            tenant_id="tenant-alpha",
            principal=foreign_tenant_principal,
        )

    # 3. Role unauthorized denial emits audit event
    unauth_role_principal = Principal(
        subject_id="intruder-1",
        roles=frozenset(),
        scope=Scope(tenant_id="tenant-alpha", clearance=DataClassification.CONFIDENTIAL),
        authenticated=True,
    )
    with pytest.raises(MarketDataAuthorizationError):
        facade_with_engine.get_site_market_context(
            "site-taipei-001",
            tenant_id="tenant-alpha",
            principal=unauth_role_principal,
        )

    # Assert all security denial events were recorded in audit_log
    audit_events = engine.audit_log.list_events()
    assert len(audit_events) >= 3
    for ev in audit_events:
        assert ev.event_type == "security.authorization"
        assert ev.outcome == "deny"


def test_t3_transport_explicit_requirement_and_rejection_of_silent_defaults(seeded_transport, expansion_principal):
    """T3: Verify DataPlatformClient and MarketDataFacade require explicit transport and reject silent in-memory production defaults."""
    # 1. DataPlatformClient() without transport raises DataPlatformClientError(missing_transport)
    with pytest.raises(DataPlatformClientError) as exc_info:
        DataPlatformClient()
    assert exc_info.value.code == "missing_transport"

    # 2. MarketDataFacade() without client or transport raises MarketDataFacadeError(missing_client)
    with pytest.raises(MarketDataFacadeError) as exc_info:
        MarketDataFacade()
    assert exc_info.value.code == "missing_client"

    # 3. Explicit transport passed to MarketDataFacade directly constructs and works
    facade_direct_transport = MarketDataFacade(transport=seeded_transport, enforce_auth=True)
    ctx = facade_direct_transport.get_site_market_context(
        "site-taipei-001",
        period_grain=PeriodGrain.MONTHLY,
        period_key="2026-08",
        tenant_id="tenant-alpha",
        principal=expansion_principal,
    )
    assert ctx.identity.site_id == "site-taipei-001"



# ===========================================================================
# 11. Version Envelope Trust Boundary (ODP-EMGI-PAYLOAD-CONTRACT-VERSION-261024)
# ===========================================================================
#
# Generated ``from_dict`` fills a missing ``contract_version`` from its default
# and keeps any other string, so the version envelope is checked on the raw
# fetched payload. Negatives are stored raw: normalizing them through the codec
# first would hide exactly the defect under test.

_PRODUCT_READERS = {
    # contract_id: (payload fixture, document_id, client/facade reader, principal fixture)
    "emgi.site-market-context.v1": (
        "sample_site_context_payload",
        "smc-doc-test-001",
        "get_site_market_context_document",
        "expansion_principal",
    ),
    "emgi.market-cell-profile.v1": (
        "sample_cell_profile_payload",
        "mcp-doc-001",
        "get_market_cell_profile_document",
        "site_reviewer_principal",
    ),
    "emgi.catchment-profile.v1": (
        "sample_catchment_profile_payload",
        "cp-doc-001",
        "get_catchment_profile_document",
        "expansion_principal",
    ),
    "emgi.property-observation.v1": (
        "sample_property_observation_payload",
        "prop-doc-001",
        "get_property_observation_document",
        "site_reviewer_principal",
    ),
}

_MISMATCHED_VERSION_IDENTITY = {
    "emgi.site-market-context.v1": ("contract_version", "emgi.site-market-context.v2"),
    "emgi.market-cell-profile.v1": ("contract_version", "emgi.market-cell-profile.v2"),
    "emgi.catchment-profile.v1": ("contract_version", "emgi.catchment-profile.v2"),
    "emgi.property-observation.v1": ("contract_id", "emgi.property-observation.v2"),
}


def _pinned_root_schema(contract_id: str) -> dict[str, Any]:
    from packages.oday_data_product_contracts_client import load_release

    release = load_release()
    pinned = release.pin.contract(contract_id)
    schema = dict(release.schema_for(pinned))
    defs = schema.get("$defs", {})
    if pinned.root_model in defs:
        return {**defs[pinned.root_model], "$defs": defs}
    return schema


def _raw_schema_errors(contract_id: str, payload: dict[str, Any]) -> list[str]:
    from jsonschema import Draft202012Validator

    validator = Draft202012Validator(_pinned_root_schema(contract_id))
    return [
        f"{list(err.absolute_path)}:{err.validator}" for err in validator.iter_errors(payload)
    ]


def _read_raw(
    request: pytest.FixtureRequest,
    contract_id: str,
    payload: dict[str, Any],
    *,
    auth_engine: AuthorizationEngine | None = None,
) -> tuple[Any, Any]:
    """Read ``payload`` through the real client and the auth-enabled facade."""
    _, document_id, reader, principal_fixture = _PRODUCT_READERS[contract_id]
    transport = InMemoryDataPlatformTransport()
    transport.store_document(contract_id, document_id, payload)
    client = DataPlatformClient(transport=transport)
    facade = MarketDataFacade(client=client, auth_engine=auth_engine, enforce_auth=True)
    principal = request.getfixturevalue(principal_fixture)

    def client_read() -> Any:
        return getattr(client, reader)(document_id=document_id, tenant_id="tenant-alpha")

    def facade_read() -> Any:
        return getattr(facade, reader)(
            document_id=document_id, tenant_id="tenant-alpha", principal=principal
        )

    return client_read, facade_read


@pytest.mark.parametrize("contract_id", sorted(_PRODUCT_READERS))
def test_version_envelope_positive_fixtures_are_raw_schema_valid(request, contract_id):
    payload = request.getfixturevalue(_PRODUCT_READERS[contract_id][0])
    assert _raw_schema_errors(contract_id, payload) == []

    client_read, facade_read = _read_raw(request, contract_id, copy.deepcopy(payload))
    for read in (client_read, facade_read):
        doc = read()
        for field_name in ("contract_id", "contract_version", "product_version"):
            if field_name in payload:
                assert getattr(doc, field_name) == payload[field_name]


@pytest.mark.parametrize("contract_id", sorted(_PRODUCT_READERS))
def test_version_envelope_mismatched_identity_rejected_before_decode(request, contract_id):
    field_name, foreign_value = _MISMATCHED_VERSION_IDENTITY[contract_id]
    payload = copy.deepcopy(request.getfixturevalue(_PRODUCT_READERS[contract_id][0]))
    payload[field_name] = foreign_value
    assert _raw_schema_errors(contract_id, payload), "negative must be raw-schema invalid"

    engine = AuthorizationEngine()
    client_read, facade_read = _read_raw(request, contract_id, payload, auth_engine=engine)

    with pytest.raises(DataPlatformValidationError) as client_exc:
        client_read()
    assert client_exc.value.code == "contract_validation_error"
    expected_keyword = "const" if field_name == "contract_id" else "enum"
    assert client_exc.value.details == {
        "contract_id": contract_id,
        "version_envelope_violations": [f"{field_name}:{expected_keyword}"],
    }
    # Safe error context: the untrusted value never reaches public details.
    assert foreign_value not in str(client_exc.value)
    assert foreign_value not in repr(client_exc.value.details)

    with pytest.raises(MarketDataValidationError) as facade_exc:
        facade_read()
    assert facade_exc.value.code == "market_data_validation_error"
    assert foreign_value not in str(facade_exc.value)
    # A rejected document is never recorded as an authorized read.
    assert not [ev for ev in engine.audit_log.list_events() if ev.outcome == "allow"]


@pytest.mark.parametrize(
    ("contract_id", "field_name"),
    [
        ("emgi.site-market-context.v1", "contract_version"),
        ("emgi.site-market-context.v1", "product_version"),
        ("emgi.market-cell-profile.v1", "contract_version"),
        ("emgi.market-cell-profile.v1", "product_version"),
        ("emgi.catchment-profile.v1", "contract_version"),
        ("emgi.catchment-profile.v1", "product_version"),
        ("emgi.property-observation.v1", "contract_id"),
    ],
)
def test_version_envelope_missing_required_field_not_manufactured(
    request, contract_id, field_name
):
    payload = copy.deepcopy(request.getfixturevalue(_PRODUCT_READERS[contract_id][0]))
    del payload[field_name]
    assert _raw_schema_errors(contract_id, payload), "negative must be raw-schema invalid"

    client_read, facade_read = _read_raw(request, contract_id, payload)
    with pytest.raises(DataPlatformValidationError) as client_exc:
        client_read()
    assert client_exc.value.details["version_envelope_violations"] == [f"{field_name}:required"]
    with pytest.raises(MarketDataValidationError):
        facade_read()


@pytest.mark.parametrize(
    ("bad_value", "violations"),
    [
        ("", ["product_version:minLength"]),
        ("x" * 51, ["product_version:maxLength"]),
        (41, ["product_version:type"]),
        (None, ["product_version:type"]),
    ],
    ids=["empty", "too-long", "integer", "null"],
)
def test_version_envelope_invalid_product_version_rejected(
    request, sample_site_context_payload, bad_value, violations
):
    payload = copy.deepcopy(sample_site_context_payload)
    payload["product_version"] = bad_value
    contract_id = "emgi.site-market-context.v1"
    assert _raw_schema_errors(contract_id, payload), "negative must be raw-schema invalid"

    client_read, facade_read = _read_raw(request, contract_id, payload)
    with pytest.raises(DataPlatformValidationError) as client_exc:
        client_read()
    assert client_exc.value.details["version_envelope_violations"] == violations
    with pytest.raises(MarketDataValidationError):
        facade_read()


@pytest.mark.parametrize(
    "contract_id",
    ["emgi.site-market-context.v1", "emgi.market-cell-profile.v1", "emgi.catchment-profile.v1"],
)
def test_version_envelope_other_product_version_string_is_schema_allowed(request, contract_id):
    """``product_version`` is any 1..50 char string; it is not pinned to the release semver."""
    payload = copy.deepcopy(request.getfixturevalue(_PRODUCT_READERS[contract_id][0]))
    payload["product_version"] = "9.9.9"
    assert _raw_schema_errors(contract_id, payload) == []

    engine = AuthorizationEngine()
    client_read, facade_read = _read_raw(request, contract_id, payload, auth_engine=engine)
    assert client_read().product_version == "9.9.9"
    assert facade_read().product_version == "9.9.9"
    assert [ev.outcome for ev in engine.audit_log.list_events()] == ["allow"]


def test_version_envelope_property_observation_declares_no_version_fields(
    request, sample_property_observation_payload
):
    """The property schema only pins ``contract_id``; no version fields are invented for it."""
    root = _pinned_root_schema("emgi.property-observation.v1")
    assert "contract_version" not in root["properties"]
    assert "product_version" not in root["properties"]
    assert "contract_version" not in sample_property_observation_payload
    assert "product_version" not in sample_property_observation_payload

    client_read, facade_read = _read_raw(
        request, "emgi.property-observation.v1", copy.deepcopy(sample_property_observation_payload)
    )
    assert client_read().contract_id == "emgi.property-observation.v1"
    assert facade_read().contract_id == "emgi.property-observation.v1"


def test_version_envelope_check_precedes_tenant_preservation(request, sample_site_context_payload):
    """A version mismatch is reported as such even when the tenant envelope is also absent."""
    payload = copy.deepcopy(sample_site_context_payload)
    payload["contract_version"] = "emgi.site-market-context.v2"
    del payload["tenant_id"]

    client_read, _ = _read_raw(request, "emgi.site-market-context.v1", payload)
    with pytest.raises(DataPlatformValidationError) as client_exc:
        client_read()
    assert client_exc.value.details["version_envelope_violations"] == ["contract_version:enum"]

    # The missing-tenant decision itself is unchanged for a version-valid payload.
    payload["contract_version"] = "emgi.site-market-context.v1"
    client_read, facade_read = _read_raw(request, "emgi.site-market-context.v1", payload)
    assert client_read().tenant_id is None
    with pytest.raises(MarketDataAuthorizationError) as facade_exc:
        facade_read()
    assert facade_exc.value.code == "missing_tenant"


# ===========================================================================
# 12. Consumer Readback Governance: Digest, Version, Tenant, Time, Freshness,
#     Retraction & Coverage (ODP-EMGI-CONSUMER-READBACK-261213)
# ===========================================================================


def _read_foundation(
    contract_id: str,
    payload: dict[str, Any],
    data_owner_principal: Principal,
    *,
    auth_engine: AuthorizationEngine | None = None,
) -> tuple[Any, Any]:
    transport = InMemoryDataPlatformTransport()
    doc_ids = {
        "emgi.platform-foundation.v1": "foundation-cfg",
        "oday.store-reference.v1": "store-101",
        "oday.store-coverage.v1": "store-101:2026-08-14",
        "oday.store-daily-performance.v1": "store-101:2026-08-14",
        "oday.operational-start-observation.v1": "store-101",
    }
    transport.store_document(contract_id, doc_ids[contract_id], payload)
    client = DataPlatformClient(transport=transport)
    facade = MarketDataFacade(client=client, auth_engine=auth_engine, enforce_auth=True)

    readers = {
        "emgi.platform-foundation.v1": (
            lambda: client.get_platform_foundation_config(),
            lambda: facade.get_platform_foundation_config(principal=data_owner_principal),
        ),
        "oday.store-reference.v1": (
            lambda: client.get_store_reference("store-101"),
            lambda: facade.get_store_reference("store-101", principal=data_owner_principal),
        ),
        "oday.store-coverage.v1": (
            lambda: client.get_store_day_coverage("store-101", "2026-08-14"),
            lambda: facade.get_store_day_coverage(
                "store-101", "2026-08-14", principal=data_owner_principal
            ),
        ),
        "oday.store-daily-performance.v1": (
            lambda: client.get_store_daily_performance("store-101", "2026-08-14"),
            lambda: facade.get_store_daily_performance(
                "store-101", "2026-08-14", principal=data_owner_principal
            ),
        ),
        "oday.operational-start-observation.v1": (
            lambda: client.get_operational_start_observation("store-101"),
            lambda: facade.get_operational_start_observation(
                "store-101", principal=data_owner_principal
            ),
        ),
    }
    return readers[contract_id]


def test_readback_release_integrity_and_diagnostics_verified(client, facade):
    integrity = client.verify_integrity()
    assert integrity["status"] == "healthy"
    assert integrity["foundation"]["compatible"] is True
    assert integrity["foundation"]["release_id"] == "oday-data-foundation-contracts.v0.4.1"
    assert integrity["foundation"]["semantic_version"] == "0.4.1"
    assert integrity["foundation"]["contracts_checked"] > 0
    assert integrity["product"]["compatible"] is True
    assert integrity["product"]["release_id"] == "oday-data-product-contracts.v0.4.1"
    assert integrity["product"]["semantic_version"] == "0.4.1"
    assert integrity["product"]["contracts_checked"] > 0

    health = facade.check_health()
    assert health["status"] == "healthy"
    assert health["integrity"] == integrity

    diagnostics = facade.get_diagnostics()
    assert diagnostics["facade_contract"] == FACADE_CONTRACT
    assert diagnostics["client_diagnostics"]["foundation"]["foundation"]["release_id"] == (
        "oday-data-foundation-contracts.v0.4.1"
    )
    assert diagnostics["client_diagnostics"]["product"]["product"]["release_id"] == (
        "oday-data-product-contracts.v0.4.1"
    )


def test_readback_component_manifest_refs_positive(request, sample_site_context_payload):
    payload = copy.deepcopy(sample_site_context_payload)
    valid_sha = "a" * 64
    ref = {
        "component_id": "comp-geo-001",
        "component_kind": "GEOGRAPHY",
        "contract_id": "emgi.geo.v1",
        "sha256": valid_sha,
    }
    payload["component_manifest_refs"] = [dict(ref)]
    payload["contexts"][0]["component_manifest_refs"] = [dict(ref)]
    assert _raw_schema_errors("emgi.site-market-context.v1", payload) == []

    engine = AuthorizationEngine()
    client_read, facade_read = _read_raw(
        request, "emgi.site-market-context.v1", payload, auth_engine=engine
    )
    assert client_read().component_manifest_refs[0].sha256 == valid_sha
    doc = facade_read()
    assert doc.contexts[0].component_manifest_refs[0].sha256 == valid_sha
    assert [ev.outcome for ev in engine.audit_log.list_events()] == ["allow"]


@pytest.mark.parametrize(
    "contract_id",
    [
        "emgi.site-market-context.v1",
        "emgi.market-cell-profile.v1",
        "emgi.catchment-profile.v1",
    ],
)
@pytest.mark.parametrize("bad_sha", ["", "placeholder", "Z" * 64])
def test_readback_invalid_component_manifest_digest_rejected(
    request, contract_id, bad_sha
):
    payload = copy.deepcopy(request.getfixturevalue(_PRODUCT_READERS[contract_id][0]))
    payload["component_manifest_refs"] = [
        {
            "component_id": "comp-geo-001",
            "component_kind": "GEOGRAPHY",
            "contract_id": "emgi.geo.v1",
            "sha256": bad_sha,
        }
    ]
    assert _raw_schema_errors(contract_id, payload), "invalid sha256 must fail raw schema"

    engine = AuthorizationEngine()
    client_read, facade_read = _read_raw(request, contract_id, payload, auth_engine=engine)
    with pytest.raises(DataPlatformValidationError) as client_exc:
        client_read()
    assert "component_manifest_refs.sha256:pattern" in client_exc.value.details[
        "integrity_violations"
    ]
    if bad_sha:
        assert bad_sha not in str(client_exc.value)
        assert bad_sha not in repr(client_exc.value.details)

    with pytest.raises(MarketDataValidationError) as facade_exc:
        facade_read()
    assert facade_exc.value.code == "market_data_validation_error"
    assert not [ev for ev in engine.audit_log.list_events() if ev.outcome == "allow"]


def test_readback_release_digest_drift_degrades_health_and_snapshot(monkeypatch, seeded_transport):
    from packages.oday_data_product_contracts_client import IncompatibleContractError

    def _drift() -> Any:
        raise IncompatibleContractError("product release digest drift")

    monkeypatch.setattr(
        "modules.external_data.infrastructure.data_platform_client.verify_product_release",
        _drift,
    )
    client = DataPlatformClient(transport=seeded_transport)
    facade = MarketDataFacade(client=client, enforce_auth=True)

    with pytest.raises(DataPlatformIntegrityError):
        client.verify_integrity()

    health = facade.check_health()
    assert health["status"] == "degraded"
    assert "product release digest drift" in health["error"]

    snapshot = facade.get_platform_snapshot()
    assert snapshot["status"] == "degraded"
    assert snapshot["freshness"] == []
    assert snapshot["writes"] == 0


@pytest.mark.parametrize(
    ("contract_id", "fixture_name", "field_name", "bad_value"),
    [
        (
            "emgi.platform-foundation.v1",
            "sample_foundation_config_payload",
            "contract_id",
            "emgi.platform-foundation.v999",
        ),
        (
            "emgi.platform-foundation.v1",
            "sample_foundation_config_payload",
            "contract_version",
            "9.9.9",
        ),
        (
            "oday.store-reference.v1",
            "sample_store_reference_payload",
            "contract_id",
            "oday.store-reference.v999",
        ),
        (
            "oday.store-reference.v1",
            "sample_store_reference_payload",
            "contract_version",
            "9.9.9",
        ),
        (
            "oday.store-coverage.v1",
            "sample_store_coverage_payload",
            "contract_id",
            "oday.store-coverage.v999",
        ),
        (
            "oday.store-coverage.v1",
            "sample_store_coverage_payload",
            "contract_version",
            "9.9.9",
        ),
        (
            "oday.store-daily-performance.v1",
            "sample_store_performance_payload",
            "contract_id",
            "oday.store-daily-performance.v999",
        ),
        (
            "oday.store-daily-performance.v1",
            "sample_store_performance_payload",
            "contract_version",
            "9.9.9",
        ),
        (
            "oday.operational-start-observation.v1",
            "sample_operational_start_payload",
            "contract_id",
            "oday.operational-start-observation.v999",
        ),
        (
            "oday.operational-start-observation.v1",
            "sample_operational_start_payload",
            "contract_version",
            "9.9.9",
        ),
    ],
)
def test_foundation_version_envelope_mismatched_identity_rejected(
    request,
    data_owner_principal,
    contract_id,
    fixture_name,
    field_name,
    bad_value,
):
    payload = copy.deepcopy(request.getfixturevalue(fixture_name))
    payload[field_name] = bad_value
    engine = AuthorizationEngine()
    client_read, facade_read = _read_foundation(
        contract_id, payload, data_owner_principal, auth_engine=engine
    )

    with pytest.raises(DataPlatformValidationError) as client_exc:
        client_read()
    assert client_exc.value.details["version_envelope_violations"] == [f"{field_name}:const"]
    assert bad_value not in str(client_exc.value)
    assert bad_value not in repr(client_exc.value.details)

    with pytest.raises(MarketDataValidationError) as facade_exc:
        facade_read()
    assert facade_exc.value.code == "market_data_validation_error"
    assert bad_value not in str(facade_exc.value)
    assert not [ev for ev in engine.audit_log.list_events() if ev.outcome == "allow"]


def test_foundation_missing_required_envelope_and_operator_truth_const_rejected(
    sample_foundation_config_payload,
    sample_operational_start_payload,
    data_owner_principal,
):
    for field_name in ("contract_id", "contract_version"):
        cfg_payload = copy.deepcopy(sample_foundation_config_payload)
        del cfg_payload[field_name]
        client_read, facade_read = _read_foundation(
            "emgi.platform-foundation.v1", cfg_payload, data_owner_principal
        )
        with pytest.raises(DataPlatformValidationError) as exc_info:
            client_read()
        assert exc_info.value.details["version_envelope_violations"] == [f"{field_name}:required"]
        with pytest.raises(MarketDataValidationError):
            facade_read()

    op_payload = copy.deepcopy(sample_operational_start_payload)
    op_payload["is_operator_truth"] = True
    engine = AuthorizationEngine()
    client_read, facade_read = _read_foundation(
        "oday.operational-start-observation.v1",
        op_payload,
        data_owner_principal,
        auth_engine=engine,
    )
    with pytest.raises(DataPlatformValidationError) as op_exc:
        client_read()
    assert "is_operator_truth:const" in op_exc.value.details["integrity_violations"]
    with pytest.raises(MarketDataValidationError):
        facade_read()
    assert not [ev for ev in engine.audit_log.list_events() if ev.outcome == "allow"]


def test_catchment_profile_omitted_tenant_fails_closed(sample_catchment_profile_payload):
    payload = copy.deepcopy(sample_catchment_profile_payload)
    del payload["tenant_id"]

    transport = InMemoryDataPlatformTransport()
    transport.store_document("emgi.catchment-profile.v1", "cp-doc-001", payload)
    client = DataPlatformClient(transport=transport)
    engine = AuthorizationEngine()
    facade = MarketDataFacade(client=client, auth_engine=engine, enforce_auth=True)

    doc = client.get_catchment_profile_document(document_id="cp-doc-001")
    assert doc.tenant_id is None

    default_tenant_principal = Principal(
        subject_id="user-default-tenant",
        roles=frozenset({Role.EXPANSION_USER}),
        scope=Scope(tenant_id="default", clearance=DataClassification.CONFIDENTIAL),
        authenticated=True,
    )
    with pytest.raises(MarketDataAuthorizationError) as exc_info:
        facade.get_catchment_profile_document(
            document_id="cp-doc-001",
            tenant_id="default",
            principal=default_tenant_principal,
        )
    assert exc_info.value.code == "missing_tenant"
    assert [ev.outcome for ev in engine.audit_log.list_events()] == ["deny"]


def test_property_observation_metadata_tenant_isolation_and_mixed_tenant_rejection(
    sample_property_observation_payload,
):
    alpha_payload = copy.deepcopy(sample_property_observation_payload)
    beta_payload = {
        "created_at": "2026-08-14T00:00:00Z",
        "contract_id": "emgi.property-observation.v1",
        "properties": [
            {
                "property_id": "prop-beta-001",
                "county": "Taichung City",
                "district": "Xitun",
                "normalized_address": "No. 100, Taiwan Blvd.",
                "created_at": "2026-08-01T00:00:00Z",
                "updated_at": "2026-08-14T00:00:00Z",
            }
        ],
        "listing_observations": [
            {
                "listing_obs_id": "list-beta-001",
                "property_id": "prop-beta-001",
                "channel": "listing_portal",
                "observed_at": "2026-08-14T00:00:00Z",
                "first_seen_at": "2026-08-01T00:00:00Z",
                "last_seen_at": "2026-08-14T00:00:00Z",
                "listing_status": "ACTIVE",
                "listing_kind": "RENTAL",
                "monthly_rent": 45000,
                "floor_area_ping": 22.0,
            }
        ],
        "status_histories": [],
        "metadata": {"tenant_id": "tenant-beta"},
    }
    assert _raw_schema_errors("emgi.property-observation.v1", alpha_payload) == []
    assert _raw_schema_errors("emgi.property-observation.v1", beta_payload) == []

    transport = InMemoryDataPlatformTransport()
    transport.store_document("emgi.property-observation.v1", "prop-doc-alpha", alpha_payload)
    transport.store_document("emgi.property-observation.v1", "prop-doc-beta", beta_payload)
    client = DataPlatformClient(transport=transport)
    engine = AuthorizationEngine()
    facade = MarketDataFacade(client=client, auth_engine=engine, enforce_auth=True)

    principal_alpha = Principal(
        subject_id="user-alpha",
        roles=frozenset({Role.SITE_REVIEWER}),
        scope=Scope(tenant_id="tenant-alpha", clearance=DataClassification.CONFIDENTIAL),
        authenticated=True,
    )
    principal_beta = Principal(
        subject_id="user-beta",
        roles=frozenset({Role.SITE_REVIEWER}),
        scope=Scope(tenant_id="tenant-beta", clearance=DataClassification.CONFIDENTIAL),
        authenticated=True,
    )

    assert (
        facade.get_property_entity(
            "prop-tw-001", tenant_id="tenant-alpha", principal=principal_alpha
        ).property_id
        == "prop-tw-001"
    )
    assert (
        facade.get_listing_observation(
            "list-beta-001", tenant_id="tenant-beta", principal=principal_beta
        ).listing_obs_id
        == "list-beta-001"
    )

    with pytest.raises(MarketDataAuthorizationError) as cross_exc:
        facade.get_property_entity(
            "prop-beta-001", tenant_id="tenant-beta", principal=principal_alpha
        )
    assert cross_exc.value.code == "cross_tenant_access_denied"

    with pytest.raises(MarketDataNotFoundError):
        facade.get_property_entity(
            "prop-beta-001", tenant_id="tenant-alpha", principal=principal_alpha
        )

    # Mixed-tenant contamination inside one document must fail closed.
    mixed_payload = copy.deepcopy(alpha_payload)
    mixed_payload["listing_observations"][0]["metadata"] = {"tenant_id": "tenant-beta"}
    mixed_transport = InMemoryDataPlatformTransport()
    mixed_transport.store_document("emgi.property-observation.v1", "prop-doc-mixed", mixed_payload)
    mixed_engine = AuthorizationEngine()
    mixed_facade = MarketDataFacade(
        transport=mixed_transport, auth_engine=mixed_engine, enforce_auth=True
    )
    with pytest.raises(MarketDataAuthorizationError) as mixed_exc:
        mixed_facade.get_listing_observation(
            "list-obs-001", tenant_id="tenant-alpha", principal=principal_alpha
        )
    assert mixed_exc.value.code == "cross_tenant_access_denied"
    assert [ev.outcome for ev in mixed_engine.audit_log.list_events()] == ["deny"]


def test_facade_rejects_foreign_tenant_envelope_from_broken_transport(
    sample_site_context_payload, expansion_principal
):
    foreign_payload = copy.deepcopy(sample_site_context_payload)
    foreign_payload["tenant_id"] = "tenant-beta"

    class BrokenTenantTransport:
        def fetch_document(
            self,
            contract_id: str,
            *,
            document_id: str | None = None,
            params: Any = None,
        ) -> dict[str, Any] | None:
            if contract_id == "emgi.site-market-context.v1":
                return foreign_payload
            return None

        def query_records(
            self, contract_id: str, *, filter_params: Any = None
        ) -> list[dict[str, Any]]:
            return []

    engine = AuthorizationEngine()
    facade = MarketDataFacade(
        transport=BrokenTenantTransport(), auth_engine=engine, enforce_auth=True
    )
    with pytest.raises(MarketDataAuthorizationError) as exc_info:
        facade.get_site_market_context(
            "site-taipei-001", tenant_id="tenant-alpha", principal=expansion_principal
        )
    assert exc_info.value.code == "cross_tenant_access_denied"
    assert [ev.outcome for ev in engine.audit_log.list_events()] == ["deny"]


def test_readback_temporal_positive_preserves_observed_and_effective_times(
    request, sample_site_context_payload, sample_property_observation_payload
):
    site_payload = copy.deepcopy(sample_site_context_payload)
    site_payload["effective_as_of"] = "2026-08-14T00:00:00Z"
    site_payload["knowledge_as_of"] = "2026-08-15T00:00:00Z"
    site_payload["contexts"][0]["effective_as_of"] = "2026-08-14T00:00:00Z"
    site_payload["contexts"][0]["knowledge_as_of"] = "2026-08-15T00:00:00Z"
    assert _raw_schema_errors("emgi.site-market-context.v1", site_payload) == []

    prop_payload = copy.deepcopy(sample_property_observation_payload)
    prop_payload["knowledge_as_of"] = "2026-08-15T00:00:00Z"
    assert _raw_schema_errors("emgi.property-observation.v1", prop_payload) == []

    engine = AuthorizationEngine()
    _, site_facade_read = _read_raw(
        request, "emgi.site-market-context.v1", site_payload, auth_engine=engine
    )
    site_doc = site_facade_read()
    assert site_doc.effective_as_of == "2026-08-14T00:00:00Z"
    assert site_doc.knowledge_as_of == "2026-08-15T00:00:00Z"
    assert site_doc.contexts[0].source_support.last_observed_at == "2026-08-14T00:00:00Z"

    _, prop_facade_read = _read_raw(
        request, "emgi.property-observation.v1", prop_payload, auth_engine=engine
    )
    prop_doc = prop_facade_read()
    assert prop_doc.knowledge_as_of == "2026-08-15T00:00:00Z"
    assert prop_doc.listing_observations[0].observed_at == "2026-08-14T00:00:00Z"
    assert [ev.outcome for ev in engine.audit_log.list_events()] == ["allow", "allow"]


def test_readback_temporal_violations_rejected(
    request,
    sample_site_context_payload,
    sample_property_observation_payload,
    sample_store_coverage_payload,
    sample_store_reference_payload,
    data_owner_principal,
):
    bad_site_fmt = copy.deepcopy(sample_site_context_payload)
    bad_site_fmt["generated_at"] = "not-a-timestamp"

    inverted_support = copy.deepcopy(sample_site_context_payload)
    inverted_support["contexts"][0]["source_support"]["first_observed_at"] = "2026-08-20T00:00:00Z"
    inverted_support["contexts"][0]["source_support"]["last_observed_at"] = "2026-08-14T00:00:00Z"

    future_site_leak = copy.deepcopy(sample_site_context_payload)
    future_site_leak["knowledge_as_of"] = "2026-08-10T00:00:00Z"

    bad_prop_fmt = copy.deepcopy(sample_property_observation_payload)
    bad_prop_fmt["listing_observations"][0]["observed_at"] = "2026-08-14"

    inverted_prop_seen = copy.deepcopy(sample_property_observation_payload)
    inverted_prop_seen["listing_observations"][0]["first_seen_at"] = "2026-08-15T00:00:00Z"

    future_prop_leak = copy.deepcopy(sample_property_observation_payload)
    future_prop_leak["knowledge_as_of"] = "2026-08-10T00:00:00Z"

    product_cases = [
        ("emgi.site-market-context.v1", bad_site_fmt, "generated_at:format"),
        (
            "emgi.site-market-context.v1",
            inverted_support,
            "item.source_support.observed_window:inverted",
        ),
        (
            "emgi.site-market-context.v1",
            future_site_leak,
            "item.source_support.last_observed_at:after_knowledge_as_of",
        ),
        (
            "emgi.property-observation.v1",
            bad_prop_fmt,
            "listing_observations.observed_at:format",
        ),
        (
            "emgi.property-observation.v1",
            inverted_prop_seen,
            "listing_observations.seen_window:inverted",
        ),
        (
            "emgi.property-observation.v1",
            future_prop_leak,
            "listing_observations.observed_at:after_knowledge_as_of",
        ),
    ]
    for contract_id, payload, expected_violation in product_cases:
        engine = AuthorizationEngine()
        client_read, facade_read = _read_raw(
            request, contract_id, payload, auth_engine=engine
        )
        with pytest.raises(DataPlatformValidationError) as c_exc:
            client_read()
        assert expected_violation in c_exc.value.details["integrity_violations"]
        with pytest.raises(MarketDataValidationError):
            facade_read()
        assert not [ev for ev in engine.audit_log.list_events() if ev.outcome == "allow"]

    inverted_cov = copy.deepcopy(sample_store_coverage_payload)
    inverted_cov["window_start"] = "2026-08-15T00:00:00+08:00"
    inverted_cov["window_end"] = "2026-08-14T23:59:59+08:00"

    inverted_ref = copy.deepcopy(sample_store_reference_payload)
    inverted_ref["effective_to"] = "2025-12-31T00:00:00+08:00"

    for contract_id, payload, expected_violation in (
        ("oday.store-coverage.v1", inverted_cov, "window:inverted"),
        ("oday.store-reference.v1", inverted_ref, "effective_window:inverted"),
    ):
        engine = AuthorizationEngine()
        client_read, facade_read = _read_foundation(
            contract_id, payload, data_owner_principal, auth_engine=engine
        )
        with pytest.raises(DataPlatformValidationError) as c_exc:
            client_read()
        assert expected_violation in c_exc.value.details["integrity_violations"]
        with pytest.raises(MarketDataValidationError):
            facade_read()
        assert not [ev for ev in engine.audit_log.list_events() if ev.outcome == "allow"]


@pytest.mark.parametrize(
    ("contract_id", "fixture_name"),
    [
        ("oday.store-reference.v1", "sample_store_reference_payload"),
        ("oday.store-daily-performance.v1", "sample_store_performance_payload"),
        ("oday.operational-start-observation.v1", "sample_operational_start_payload"),
    ],
)
def test_readback_retracted_foundation_records_rejected(
    request, data_owner_principal, contract_id, fixture_name
):
    payload = copy.deepcopy(request.getfixturevalue(fixture_name))
    payload["time_contract"]["retracted_at"] = "2026-08-15T00:00:00+08:00"

    engine = AuthorizationEngine()
    _, facade_read = _read_foundation(
        contract_id, payload, data_owner_principal, auth_engine=engine
    )
    with pytest.raises(MarketDataValidationError) as exc_info:
        facade_read()
    assert exc_info.value.details == {
        "contract_id": contract_id,
        "reason": "record_retracted",
    }
    assert not [ev for ev in engine.audit_log.list_events() if ev.outcome == "allow"]


def test_readback_contradictory_readiness_and_completeness_rejected(
    request,
    sample_site_context_payload,
    sample_store_coverage_payload,
    sample_store_performance_payload,
    data_owner_principal,
):
    blocked_domain_site = copy.deepcopy(sample_site_context_payload)
    blocked_domain_site["contexts"][0]["coverage"]["blocked_domains"] = ["RENT"]

    blocking_reason_site = copy.deepcopy(sample_site_context_payload)
    blocking_reason_site["contexts"][0]["coverage"]["readiness_reasons"] = [
        {
            "code": "SOURCE_WITHHELD",
            "detail": "Rent source withheld",
            "severity": "blocking",
            "domain": "rent",
        }
    ]

    quarantined_domain_site = copy.deepcopy(sample_site_context_payload)
    quarantined_domain_site["contexts"][0]["coverage"]["domain_coverage"]["RENT"] = "quarantined"

    for payload, expected_violation in (
        (blocked_domain_site, "coverage.overall_readiness:blocked_domains_present"),
        (blocking_reason_site, "coverage.overall_readiness:blocking_reason_present"),
        (quarantined_domain_site, "coverage.overall_readiness:unusable_domain_coverage"),
    ):
        client_read, facade_read = _read_raw(request, "emgi.site-market-context.v1", payload)
        with pytest.raises(DataPlatformValidationError) as c_exc:
            client_read()
        assert expected_violation in c_exc.value.details["integrity_violations"]
        with pytest.raises(MarketDataValidationError):
            facade_read()

    bad_cov_state = copy.deepcopy(sample_store_coverage_payload)
    bad_cov_state["coverage"]["state"] = "source_error"

    bad_cov_quarantine = copy.deepcopy(sample_store_coverage_payload)
    bad_cov_quarantine["coverage"]["quarantine_reason"] = "schema_mismatch"

    bad_perf_state = copy.deepcopy(sample_store_performance_payload)
    bad_perf_state["coverage_state"] = "partial"

    for contract_id, payload, expected_violation in (
        ("oday.store-coverage.v1", bad_cov_state, "coverage.is_complete:state_contradiction"),
        ("oday.store-coverage.v1", bad_cov_quarantine, "coverage.is_complete:quarantined"),
        ("oday.store-daily-performance.v1", bad_perf_state, "is_complete:state_contradiction"),
    ):
        client_read, facade_read = _read_foundation(
            contract_id, payload, data_owner_principal
        )
        with pytest.raises(DataPlatformValidationError) as c_exc:
            client_read()
        assert expected_violation in c_exc.value.details["integrity_violations"]
        with pytest.raises(MarketDataValidationError):
            facade_read()


def test_readback_preserves_non_usable_states_and_sources_off_default(
    sample_site_context_payload,
    sample_property_observation_payload,
    sample_store_coverage_payload,
    expansion_principal,
    site_reviewer_principal,
    data_owner_principal,
):
    site_payload = copy.deepcopy(sample_site_context_payload)
    site_payload["contexts"][0]["rent"] = {
        "status": "unavailable",
        "unavailable_reason": "SOURCE_WITHHELD",
    }
    site_payload["contexts"][0]["coverage"] = {
        "overall_readiness": "blocked",
        "domain_coverage": {"RENT": "withheld"},
        "domain_freshness": {"RENT": "stale"},
        "blocked_domains": ["RENT"],
        "has_gaps": True,
        "readiness_reasons": [
            {
                "code": "SOURCE_WITHHELD",
                "detail": "Rent source disabled",
                "severity": "blocking",
                "domain": "rent",
            }
        ],
    }
    site_payload["contexts"][0]["event"]["events"] = [
        {
            "event_id": "evt-revoked-001",
            "title": "Revoked Store Opening",
            "event_type": "STORE_OPENING",
            "status": "REVOKED",
            "start_date": "2026-08-01",
        }
    ]

    prop_payload = copy.deepcopy(sample_property_observation_payload)
    prop_payload["listing_observations"][0]["listing_status"] = "REMOVED"

    cov_payload = copy.deepcopy(sample_store_coverage_payload)
    cov_payload["coverage"]["is_complete"] = False
    cov_payload["coverage"]["state"] = "source_error"

    transport = InMemoryDataPlatformTransport()
    transport.store_document("emgi.site-market-context.v1", "smc-doc-blocked", site_payload)
    transport.store_document("emgi.property-observation.v1", "prop-doc-removed", prop_payload)
    transport.store_document("oday.store-coverage.v1", "store-101:2026-08-14", cov_payload)

    facade = MarketDataFacade(transport=transport, enforce_auth=True)

    ctx = facade.get_site_market_context(
        "site-taipei-001",
        period_grain=PeriodGrain.MONTHLY,
        period_key="2026-08",
        tenant_id="tenant-alpha",
        principal=expansion_principal,
    )
    assert ctx.coverage.overall_readiness is ReadinessLevel.blocked
    assert ctx.coverage.domain_coverage["RENT"] == CoverageState.withheld
    assert ctx.coverage.domain_freshness["RENT"] == FreshnessState.stale
    assert ctx.rent.status is DomainStatus.unavailable
    assert ctx.event.events[0].status is EventStatus.REVOKED

    listing = facade.get_listing_observation(
        "list-obs-001", tenant_id="tenant-alpha", principal=site_reviewer_principal
    )
    assert listing.listing_status is ListingStatus.REMOVED

    cov = facade.get_store_day_coverage(
        "store-101", "2026-08-14", principal=data_owner_principal
    )
    assert cov.coverage.is_complete is False
    assert cov.coverage.state.value == "source_error"

    snapshot = facade.get_platform_snapshot()
    assert snapshot["status"] == "healthy"
    assert snapshot["writes"] == 0


def test_store_day_coverage_enforces_explicit_tenant_and_allows_global(
    sample_store_coverage_payload,
    expansion_principal,
):
    # 1. Explicit foreign tenant on StoreDayCoverage must fail closed for tenant-alpha.
    foreign_cov = copy.deepcopy(sample_store_coverage_payload)
    foreign_cov["coverage"]["tenant_id"] = "tenant-beta"
    transport = InMemoryDataPlatformTransport()
    transport.store_document("oday.store-coverage.v1", "store-101:2026-08-14", foreign_cov)
    engine = AuthorizationEngine()
    facade = MarketDataFacade(transport=transport, auth_engine=engine, enforce_auth=True)

    with pytest.raises(MarketDataAuthorizationError) as exc_info:
        facade.get_store_day_coverage(
            "store-101", "2026-08-14", principal=expansion_principal
        )
    assert exc_info.value.code == "cross_tenant_access_denied"
    assert [ev.outcome for ev in engine.audit_log.list_events()] == ["deny"]

    # 2. Matching tenant on StoreDayCoverage is allowed and audited with that tenant.
    matching_cov = copy.deepcopy(sample_store_coverage_payload)
    matching_cov["coverage"]["tenant_id"] = "tenant-alpha"
    match_transport = InMemoryDataPlatformTransport()
    match_transport.store_document("oday.store-coverage.v1", "store-101:2026-08-14", matching_cov)
    match_engine = AuthorizationEngine()
    match_facade = MarketDataFacade(
        transport=match_transport, auth_engine=match_engine, enforce_auth=True
    )
    cov_ok = match_facade.get_store_day_coverage(
        "store-101", "2026-08-14", principal=expansion_principal
    )
    assert cov_ok.coverage.is_complete is True
    assert cov_ok.coverage.tenant_id == "tenant-alpha"
    assert [ev.outcome for ev in match_engine.audit_log.list_events()] == ["allow"]

    # 3. Legitimate global StoreDayCoverage (tenant_id omitted) remains readable.
    global_transport = InMemoryDataPlatformTransport()
    global_transport.store_document(
        "oday.store-coverage.v1", "store-101:2026-08-14", sample_store_coverage_payload
    )
    global_engine = AuthorizationEngine()
    global_facade = MarketDataFacade(
        transport=global_transport, auth_engine=global_engine, enforce_auth=True
    )
    cov_global = global_facade.get_store_day_coverage(
        "store-101", "2026-08-14", principal=expansion_principal
    )
    assert cov_global.coverage.is_complete is True
    assert cov_global.coverage.tenant_id is None
    assert [ev.outcome for ev in global_engine.audit_log.list_events()] == ["allow"]

    # 4. Conflicting tenant between coverage.tenant_id and coverage.metadata fails closed.
    conflicting_cov = copy.deepcopy(sample_store_coverage_payload)
    conflicting_cov["coverage"]["tenant_id"] = "tenant-alpha"
    conflicting_cov["coverage"]["metadata"] = {"tenant_id": "tenant-beta"}
    conflict_transport = InMemoryDataPlatformTransport()
    conflict_transport.store_document(
        "oday.store-coverage.v1", "store-101:2026-08-14", conflicting_cov
    )
    conflict_engine = AuthorizationEngine()
    conflict_facade = MarketDataFacade(
        transport=conflict_transport, auth_engine=conflict_engine, enforce_auth=True
    )
    with pytest.raises(MarketDataAuthorizationError) as conflict_exc:
        conflict_facade.get_store_day_coverage(
            "store-101", "2026-08-14", principal=expansion_principal
        )
    assert conflict_exc.value.code == "cross_tenant_access_denied"
    assert [ev.outcome for ev in conflict_engine.audit_log.list_events()] == ["deny"]


def test_listing_transition_metadata_and_conflicting_tenant_keys_rejected_via_bridge(
    sample_property_observation_payload,
    site_reviewer_principal,
):
    from modules.listing.application.platform_bridge import AssistedListingPlatformBridge

    base_transition = {
        "listing_obs_id": "list-obs-001",
        "property_id": "prop-tw-001",
        "transition_id": "tr-001",
        "transition_time": "2026-08-14T00:00:00Z",
        "from_status": "ACTIVE",
        "to_status": "PRICE_CHANGED",
        "metadata": {"tenant_id": "tenant-alpha"},
    }
    base_history = {
        "listing_obs_id": "list-obs-001",
        "property_id": "prop-tw-001",
        "current_status": "ACTIVE",
        "days_on_market": 13.0,
        "first_seen_at": "2026-08-01T00:00:00Z",
        "last_seen_at": "2026-08-14T00:00:00Z",
        "transitions": [base_transition],
    }

    # Positive: matching transition metadata + consistent tenant_id/tenantId keys succeed via bridge.
    ok_payload = copy.deepcopy(sample_property_observation_payload)
    ok_payload["metadata"] = {"tenant_id": "tenant-alpha", "tenantId": "tenant-alpha"}
    ok_payload["status_histories"] = [copy.deepcopy(base_history)]
    ok_transport = InMemoryDataPlatformTransport()
    ok_transport.store_document("emgi.property-observation.v1", "prop-doc-ok", ok_payload)
    ok_engine = AuthorizationEngine()
    ok_facade = MarketDataFacade(
        transport=ok_transport, auth_engine=ok_engine, enforce_auth=True
    )
    ok_bridge = AssistedListingPlatformBridge(facade=ok_facade)
    enrichment = ok_bridge.reconcile_observation_for_listing(
        listing_id="list-obs-001",
        tenant_id="tenant-alpha",
        principal=site_reviewer_principal,
    )
    assert enrichment is not None
    assert enrichment.is_evidentiary is True
    assert [ev.outcome for ev in ok_engine.audit_log.list_events()] == ["allow"]

    # Negative 1: status_histories[].transitions[].metadata.tenant_id belongs to tenant-beta.
    foreign_tr_payload = copy.deepcopy(sample_property_observation_payload)
    foreign_tr_payload["status_histories"] = [copy.deepcopy(base_history)]
    foreign_tr_payload["status_histories"][0]["transitions"][0]["metadata"] = {
        "tenant_id": "tenant-beta"
    }

    # Negative 2a: same metadata conflicts between tenant_id and tenantId (alpha then beta).
    conflict_ab_payload = copy.deepcopy(sample_property_observation_payload)
    conflict_ab_payload["metadata"] = {
        "tenant_id": "tenant-alpha",
        "tenantId": "tenant-beta",
    }

    # Negative 2b: same metadata conflicts between tenant_id and tenantId (beta then alpha).
    conflict_ba_payload = copy.deepcopy(sample_property_observation_payload)
    conflict_ba_payload["metadata"] = {
        "tenant_id": "tenant-beta",
        "tenantId": "tenant-alpha",
    }

    for bad_payload in (foreign_tr_payload, conflict_ab_payload, conflict_ba_payload):
        bad_transport = InMemoryDataPlatformTransport()
        bad_transport.store_document(
            "emgi.property-observation.v1", "prop-doc-bad", bad_payload
        )
        bad_engine = AuthorizationEngine()
        bad_facade = MarketDataFacade(
            transport=bad_transport, auth_engine=bad_engine, enforce_auth=True
        )
        bad_bridge = AssistedListingPlatformBridge(facade=bad_facade)
        with pytest.raises(MarketDataAuthorizationError) as facade_exc:
            bad_facade.get_listing_observation(
                "list-obs-001",
                tenant_id="tenant-alpha",
                principal=site_reviewer_principal,
            )
        assert facade_exc.value.code == "cross_tenant_access_denied"
        with pytest.raises(MarketDataAuthorizationError) as bridge_exc:
            bad_bridge.reconcile_observation_for_listing(
                listing_id="list-obs-001",
                tenant_id="tenant-alpha",
                principal=site_reviewer_principal,
            )
        assert bridge_exc.value.code == "cross_tenant_access_denied"
        assert [ev.outcome for ev in bad_engine.audit_log.list_events()] == ["deny", "deny"]


def _make_compare_site_payload(
    sample_site_context_payload: dict[str, Any],
    *,
    site_id: str,
    mean_rent: float,
    coverage: dict[str, Any],
    rent_status: str = "available",
) -> dict[str, Any]:
    payload = copy.deepcopy(sample_site_context_payload)
    payload["document_id"] = f"smc-doc-{site_id}"
    ctx = payload["contexts"][0]
    ctx["context_id"] = f"smc-ctx-{site_id}"
    ctx["identity"]["site_id"] = site_id
    ctx["coverage"] = coverage
    if rent_status == "available":
        ctx["rent"]["status"] = "available"
        ctx["rent"]["mean_rent_per_ping"] = mean_rent
        ctx["rent"]["median_rent_per_ping"] = mean_rent
    else:
        ctx["rent"] = {
            "status": "unavailable",
            "unavailable_reason": "SOURCE_WITHHELD_OR_STALE",
        }
    return payload


def test_unusable_or_stale_rent_cannot_win_compare_candidates_and_preserves_gaps(
    sample_site_context_payload,
    sample_cell_profile_payload,
    expansion_principal,
):
    from modules.market_intelligence_api.application.auth import (
        MarketIntelligenceValidationError,
    )
    from modules.market_intelligence_api.application.service import (
        MarketIntelligenceService,
    )
    from modules.market_intelligence_api.domain.models import CandidateCompareRequest

    fresh_3000 = _make_compare_site_payload(
        sample_site_context_payload,
        site_id="site-fresh-3000",
        mean_rent=3000.0,
        coverage={
            "overall_readiness": "ready",
            "domain_coverage": {"GEOGRAPHY": "complete", "RENT": "complete"},
            "domain_freshness": {"RENT": "fresh"},
            "has_gaps": False,
            "readiness_reasons": [],
        },
    )

    # Negative 1: blocked/withheld+stale RENT claiming rent.status=available (2500) must be rejected.
    contradictory_blocked_2500 = _make_compare_site_payload(
        sample_site_context_payload,
        site_id="site-blocked-2500",
        mean_rent=2500.0,
        coverage={
            "overall_readiness": "blocked",
            "domain_coverage": {"RENT": "withheld"},
            "domain_freshness": {"RENT": "stale"},
            "blocked_domains": ["RENT"],
            "has_gaps": True,
            "readiness_reasons": [
                {
                    "code": "SOURCE_WITHHELD",
                    "detail": "Rent source disabled",
                    "severity": "blocking",
                    "domain": "rent",
                }
            ],
        },
    )

    # Negative 2: ready site with RENT marked stale and rent.status=available (2500) must be rejected.
    contradictory_ready_stale_2500 = _make_compare_site_payload(
        sample_site_context_payload,
        site_id="site-ready-stale-2500",
        mean_rent=2500.0,
        coverage={
            "overall_readiness": "ready",
            "domain_coverage": {"GEOGRAPHY": "complete", "RENT": "partial"},
            "domain_freshness": {"RENT": "stale"},
            "has_gaps": False,
            "readiness_reasons": [],
        },
    )

    for bad_site in (contradictory_blocked_2500, contradictory_ready_stale_2500):
        bad_id = bad_site["contexts"][0]["identity"]["site_id"]
        transport = InMemoryDataPlatformTransport()
        transport.store_document("emgi.site-market-context.v1", f"doc-{bad_id}", bad_site)
        transport.store_document("emgi.site-market-context.v1", "doc-fresh", fresh_3000)
        facade = MarketDataFacade(transport=transport, enforce_auth=True)
        service = MarketIntelligenceService(facade=facade, enforce_auth=True)
        with pytest.raises(MarketIntelligenceValidationError):
            service.compare_candidates(
                CandidateCompareRequest(
                    site_ids=[bad_id, "site-fresh-3000"],
                    period_grain="MONTHLY",
                    period_key="2026-08",
                    tenant_id="tenant-alpha",
                ),
                principal=expansion_principal,
            )

    # Positive gap handling: when RENT is unavailable and withheld/stale, gap evidence is
    # preserved without letting the unusable site participate in rent best_in_class ranking.
    honest_blocked_gap = _make_compare_site_payload(
        sample_site_context_payload,
        site_id="site-gap-blocked",
        mean_rent=2500.0,
        rent_status="unavailable",
        coverage={
            "overall_readiness": "blocked",
            "domain_coverage": {"RENT": "withheld"},
            "domain_freshness": {"RENT": "stale"},
            "blocked_domains": ["RENT"],
            "has_gaps": True,
            "readiness_reasons": [
                {
                    "code": "SOURCE_WITHHELD",
                    "detail": "Rent source disabled",
                    "severity": "blocking",
                    "domain": "rent",
                }
            ],
        },
    )
    honest_stale_gap = _make_compare_site_payload(
        sample_site_context_payload,
        site_id="site-gap-stale",
        mean_rent=2500.0,
        rent_status="unavailable",
        coverage={
            "overall_readiness": "usable_with_gaps",
            "domain_coverage": {"GEOGRAPHY": "complete", "RENT": "stale"},
            "domain_freshness": {"RENT": "stale"},
            "has_gaps": True,
            "readiness_reasons": [
                {
                    "code": "RENT_STALE",
                    "detail": "Rent observations exceed freshness SLA",
                    "severity": "degrading",
                    "domain": "rent",
                }
            ],
        },
    )

    transport_ok = InMemoryDataPlatformTransport()
    transport_ok.store_document("emgi.site-market-context.v1", "doc-blocked-gap", honest_blocked_gap)
    transport_ok.store_document("emgi.site-market-context.v1", "doc-stale-gap", honest_stale_gap)
    transport_ok.store_document("emgi.site-market-context.v1", "doc-fresh", fresh_3000)
    facade_ok = MarketDataFacade(transport=transport_ok, enforce_auth=True)
    service_ok = MarketIntelligenceService(facade=facade_ok, enforce_auth=True)

    result = service_ok.compare_candidates(
        CandidateCompareRequest(
            site_ids=["site-gap-blocked", "site-gap-stale", "site-fresh-3000"],
            period_grain="MONTHLY",
            period_key="2026-08",
            tenant_id="tenant-alpha",
        ),
        principal=expansion_principal,
    )
    assert result.best_in_class["rent"] == "site-fresh-3000"
    assert result.domain_comparisons["rent"].values_by_candidate == {
        "site-gap-blocked": None,
        "site-gap-stale": None,
        "site-fresh-3000": 3000.0,
    }
    assert result.domain_comparisons["rent"].missing_candidate_ids == [
        "site-gap-blocked",
        "site-gap-stale",
    ]
    assert result.readiness_breakdown["site-gap-blocked"] == "blocked"
    assert result.readiness_breakdown["site-gap-stale"] == "usable_with_gaps"
    blocked_summary = next(c for c in result.candidates if c.site_id == "site-gap-blocked")
    assert "Rent source disabled" in blocked_summary.reasons

    # MarketCellProfile: ready + stale or withheld RENT with populated rent must also fail closed.
    bad_cell_payload = copy.deepcopy(sample_cell_profile_payload)
    bad_cell_payload["cells"][0]["coverage"]["domain_freshness"] = {"RENT": "stale"}
    bad_cell_transport = InMemoryDataPlatformTransport()
    bad_cell_transport.store_document("emgi.market-cell-profile.v1", "mcp-bad", bad_cell_payload)
    bad_cell_client = DataPlatformClient(transport=bad_cell_transport)
    with pytest.raises(DataPlatformValidationError) as cell_exc:
        bad_cell_client.get_market_cell_profile("8928308280fffff", tenant_id="tenant-alpha")
    assert "coverage.overall_readiness:stale_domain_freshness" in cell_exc.value.details[
        "integrity_violations"
    ]
    assert "rent:populated_when_unusable" in cell_exc.value.details["integrity_violations"]


def test_readback_point_in_time_causality_and_available_at_enforcement(
    sample_site_context_payload,
    sample_property_observation_payload,
    sample_store_reference_payload,
    sample_store_coverage_payload,
    expansion_principal,
    site_reviewer_principal,
    data_owner_principal,
):
    from modules.listing.application.platform_bridge import AssistedListingPlatformBridge
    from modules.market_intelligence_api.application.auth import (
        MarketIntelligenceValidationError,
    )
    from modules.market_intelligence_api.application.service import (
        MarketIntelligenceService,
    )
    from modules.market_intelligence_api.domain.models import CandidateCompareRequest

    # 1. SiteMarketContext: rent.source_support with only first_observed_at > knowledge_as_of.
    first_obs_future = copy.deepcopy(sample_site_context_payload)
    first_obs_future["knowledge_as_of"] = "2026-08-14T00:00:00Z"
    first_obs_future["contexts"][0]["rent"]["source_support"] = {
        "observation_count": 5,
        "sample_count": 5,
        "first_observed_at": "2026-08-15T00:00:00Z",
    }

    # 2. SiteMarketContext: item context widens knowledge_as_of beyond doc knowledge_as_of.
    ctx_widened = copy.deepcopy(sample_site_context_payload)
    ctx_widened["knowledge_as_of"] = "2026-08-14T00:00:00Z"
    ctx_widened["contexts"][0]["knowledge_as_of"] = "2026-08-16T00:00:00Z"
    ctx_widened["contexts"][0]["rent"]["source_support"] = {
        "observation_count": 5,
        "sample_count": 5,
        "first_observed_at": "2026-08-14T00:00:00Z",
        "last_observed_at": "2026-08-15T00:00:00Z",
    }

    for payload, expected_violation in (
        (first_obs_future, "rent.source_support.first_observed_at:after_knowledge_as_of"),
        (ctx_widened, "item.knowledge_as_of:after_document_knowledge_as_of"),
    ):
        transport = InMemoryDataPlatformTransport()
        transport.store_document("emgi.site-market-context.v1", "smc-bad", payload)
        client = DataPlatformClient(transport=transport)
        with pytest.raises(DataPlatformValidationError) as c_exc:
            client.get_site_market_context("site-taipei-001", tenant_id="tenant-alpha")
        assert expected_violation in c_exc.value.details["integrity_violations"]

        facade = MarketDataFacade(client=client, enforce_auth=True)
        with pytest.raises(MarketDataValidationError):
            facade.get_site_market_context(
                "site-taipei-001", tenant_id="tenant-alpha", principal=expansion_principal
            )

        service = MarketIntelligenceService(facade=facade, enforce_auth=True)
        with pytest.raises(MarketIntelligenceValidationError):
            service.compare_candidates(
                CandidateCompareRequest(
                    site_ids=["site-taipei-001"],
                    period_grain="MONTHLY",
                    period_key="2026-08",
                    tenant_id="tenant-alpha",
                ),
                principal=expansion_principal,
            )

    # Positive SiteMarketContext: narrower context knowledge_as_of (8/13 <= doc 8/14) and
    # rent observed 8/10..8/13 passes client, facade, and compare_candidates.
    site_ok = copy.deepcopy(sample_site_context_payload)
    site_ok["knowledge_as_of"] = "2026-08-14T00:00:00Z"
    site_ok["contexts"][0]["knowledge_as_of"] = "2026-08-13T00:00:00Z"
    site_ok["contexts"][0]["source_support"]["last_observed_at"] = "2026-08-13T00:00:00Z"
    site_ok["contexts"][0]["rent"]["source_support"] = {
        "observation_count": 5,
        "sample_count": 5,
        "first_observed_at": "2026-08-10T00:00:00Z",
        "last_observed_at": "2026-08-13T00:00:00Z",
    }
    site_ok_transport = InMemoryDataPlatformTransport()
    site_ok_transport.store_document("emgi.site-market-context.v1", "smc-ok", site_ok)
    site_ok_facade = MarketDataFacade(transport=site_ok_transport, enforce_auth=True)
    site_ok_service = MarketIntelligenceService(facade=site_ok_facade, enforce_auth=True)
    cmp_ok = site_ok_service.compare_candidates(
        CandidateCompareRequest(
            site_ids=["site-taipei-001"],
            period_grain="MONTHLY",
            period_key="2026-08",
            tenant_id="tenant-alpha",
        ),
        principal=expansion_principal,
    )
    assert cmp_ok.best_in_class["rent"] == "site-taipei-001"

    # 3. Listing available_at > knowledge_as_of (and > created_at when knowledge_as_of omitted)
    # must fail closed before AssistedListingPlatformBridge can adopt it as is_evidentiary=True.
    prop_avail_future = copy.deepcopy(sample_property_observation_payload)
    prop_avail_future["knowledge_as_of"] = "2026-08-14T00:00:00Z"
    prop_avail_future["listing_observations"][0]["observed_at"] = "2026-08-14T00:00:00Z"
    prop_avail_future["listing_observations"][0]["available_at"] = "2026-08-15T00:00:00Z"

    prop_avail_after_created = copy.deepcopy(sample_property_observation_payload)
    prop_avail_after_created["created_at"] = "2026-08-14T00:00:00Z"
    prop_avail_after_created["listing_observations"][0]["observed_at"] = "2026-08-14T00:00:00Z"
    prop_avail_after_created["listing_observations"][0]["available_at"] = "2026-08-15T00:00:00Z"

    for bad_prop, expected_violation in (
        (prop_avail_future, "listing_observations.available_at:after_knowledge_as_of"),
        (prop_avail_after_created, "listing_observations.available_at:after_created_at"),
    ):
        prop_transport = InMemoryDataPlatformTransport()
        prop_transport.store_document("emgi.property-observation.v1", "prop-bad", bad_prop)
        prop_client = DataPlatformClient(transport=prop_transport)
        with pytest.raises(DataPlatformValidationError) as c_exc:
            prop_client.get_property_observation_document(
                listing_id="list-obs-001", tenant_id="tenant-alpha"
            )
        assert expected_violation in c_exc.value.details["integrity_violations"]

        prop_facade = MarketDataFacade(client=prop_client, enforce_auth=True)
        bridge = AssistedListingPlatformBridge(facade=prop_facade)
        with pytest.raises(MarketDataValidationError):
            bridge.reconcile_observation_for_listing(
                listing_id="list-obs-001",
                tenant_id="tenant-alpha",
                principal=site_reviewer_principal,
            )

    # Positive Listing: available_at <= knowledge_as_of is adopted as evidentiary.
    prop_ok = copy.deepcopy(sample_property_observation_payload)
    prop_ok["knowledge_as_of"] = "2026-08-14T00:00:00Z"
    prop_ok["listing_observations"][0]["observed_at"] = "2026-08-14T00:00:00Z"
    prop_ok["listing_observations"][0]["available_at"] = "2026-08-14T00:00:00Z"
    prop_ok_transport = InMemoryDataPlatformTransport()
    prop_ok_transport.store_document("emgi.property-observation.v1", "prop-ok", prop_ok)
    prop_ok_facade = MarketDataFacade(transport=prop_ok_transport, enforce_auth=True)
    ok_bridge = AssistedListingPlatformBridge(facade=prop_ok_facade)
    enrichment = ok_bridge.reconcile_observation_for_listing(
        listing_id="list-obs-001",
        tenant_id="tenant-alpha",
        principal=site_reviewer_principal,
    )
    assert enrichment is not None
    assert enrichment.is_evidentiary is True

    # 4. Foundation available_at > knowledge_as_of must also fail closed.
    bad_ref = copy.deepcopy(sample_store_reference_payload)
    bad_ref["time_contract"]["available_at"] = "2026-01-03T00:00:00+08:00"
    ref_transport = InMemoryDataPlatformTransport()
    ref_transport.store_document("oday.store-reference.v1", "store-101", bad_ref)
    ref_facade = MarketDataFacade(transport=ref_transport, enforce_auth=True)
    with pytest.raises(MarketDataValidationError):
        ref_facade.get_store_reference("store-101", principal=data_owner_principal)

    bad_cov = copy.deepcopy(sample_store_coverage_payload)
    bad_cov["coverage"]["knowledge_as_of"] = "2026-08-14T23:59:59+08:00"
    bad_cov["coverage"]["available_at"] = "2026-08-15T00:00:00+08:00"
    cov_transport = InMemoryDataPlatformTransport()
    cov_transport.store_document("oday.store-coverage.v1", "store-101:2026-08-14", bad_cov)
    cov_facade = MarketDataFacade(transport=cov_transport, enforce_auth=True)
    with pytest.raises(MarketDataValidationError):
        cov_facade.get_store_day_coverage(
            "store-101", "2026-08-14", principal=data_owner_principal
        )


def test_listing_price_history_and_dropped_top_level_tenant_conflicts_rejected(
    sample_property_observation_payload,
    sample_store_coverage_payload,
    site_reviewer_principal,
    expansion_principal,
):
    from modules.listing.application.platform_bridge import AssistedListingPlatformBridge

    base_history = {
        "listing_obs_id": "list-obs-001",
        "property_id": "prop-tw-001",
        "current_status": "ACTIVE",
        "days_on_market": 13.0,
        "first_seen_at": "2026-08-01T00:00:00Z",
        "last_seen_at": "2026-08-14T00:00:00Z",
        "price_history": [{"tenant_id": "tenant-alpha", "price": 64000}],
        "transitions": [],
    }

    # Positive: matching price_history tenant passes schema, client, facade, and bridge.
    ok_payload = copy.deepcopy(sample_property_observation_payload)
    ok_payload["status_histories"] = [copy.deepcopy(base_history)]
    assert _raw_schema_errors("emgi.property-observation.v1", ok_payload) == []
    ok_transport = InMemoryDataPlatformTransport()
    ok_transport.store_document("emgi.property-observation.v1", "prop-doc-ok", ok_payload)
    ok_engine = AuthorizationEngine()
    ok_facade = MarketDataFacade(
        transport=ok_transport, auth_engine=ok_engine, enforce_auth=True
    )
    ok_bridge = AssistedListingPlatformBridge(facade=ok_facade)
    enrichment = ok_bridge.reconcile_observation_for_listing(
        listing_id="list-obs-001",
        tenant_id="tenant-alpha",
        principal=site_reviewer_principal,
    )
    assert enrichment is not None
    assert enrichment.is_evidentiary is True
    assert enrichment.status_history is not None
    assert enrichment.status_history.price_history == [{"tenant_id": "tenant-alpha", "price": 64000}]
    assert [ev.outcome for ev in ok_engine.audit_log.list_events()] == ["allow"]

    # Negative 1: foreign tenant inside status_histories[].price_history passes pinned schema
    # and must be rejected before bridge returns foreign pricing as evidentiary.
    foreign_price_payload = copy.deepcopy(sample_property_observation_payload)
    foreign_price_payload["status_histories"] = [copy.deepcopy(base_history)]
    foreign_price_payload["status_histories"][0]["price_history"] = [
        {"tenant_id": "tenant-beta", "price": 64000}
    ]
    assert _raw_schema_errors("emgi.property-observation.v1", foreign_price_payload) == []

    # Negative 2a/2b/2c: top-level tenant_id/tenantId conflicts with metadata.tenant_id
    # before from_dict drops top-level tenant keys.
    conflict_top_beta = copy.deepcopy(sample_property_observation_payload)
    conflict_top_beta["tenant_id"] = "tenant-beta"

    conflict_top_alpha = copy.deepcopy(sample_property_observation_payload)
    conflict_top_alpha["tenant_id"] = "tenant-alpha"
    conflict_top_alpha["metadata"] = {"tenant_id": "tenant-beta"}

    conflict_camel = copy.deepcopy(sample_property_observation_payload)
    conflict_camel["tenantId"] = "tenant-beta"

    for bad_payload in (
        foreign_price_payload,
        conflict_top_beta,
        conflict_top_alpha,
        conflict_camel,
    ):
        transport = InMemoryDataPlatformTransport()
        transport.store_document("emgi.property-observation.v1", "prop-doc-bad", bad_payload)
        client = DataPlatformClient(transport=transport)
        with pytest.raises(DataPlatformTenantConflictError) as client_exc:
            client.get_property_observation_document(
                listing_id="list-obs-001", tenant_id="tenant-alpha"
            )
        assert isinstance(client_exc.value, DataPlatformValidationError)

        engine = AuthorizationEngine()
        facade = MarketDataFacade(client=client, auth_engine=engine, enforce_auth=True)
        bridge = AssistedListingPlatformBridge(facade=facade)
        with pytest.raises(MarketDataAuthorizationError) as facade_exc:
            facade.get_listing_observation(
                "list-obs-001",
                tenant_id="tenant-alpha",
                principal=site_reviewer_principal,
            )
        assert facade_exc.value.code == "cross_tenant_access_denied"
        with pytest.raises(MarketDataAuthorizationError) as bridge_exc:
            bridge.reconcile_observation_for_listing(
                listing_id="list-obs-001",
                tenant_id="tenant-alpha",
                principal=site_reviewer_principal,
            )
        assert bridge_exc.value.code == "cross_tenant_access_denied"
        assert [ev.outcome for ev in engine.audit_log.list_events()] == ["deny", "deny"]

    # Negative 3: Foundation StoreDayCoverage with top-level tenant_id dropped by from_dict
    # must fail closed instead of looking like an unscoped global foundation record.
    dropped_cov = copy.deepcopy(sample_store_coverage_payload)
    dropped_cov["tenant_id"] = "tenant-beta"
    cov_transport = InMemoryDataPlatformTransport()
    cov_transport.store_document("oday.store-coverage.v1", "store-101:2026-08-14", dropped_cov)
    cov_engine = AuthorizationEngine()
    cov_facade = MarketDataFacade(
        transport=cov_transport, auth_engine=cov_engine, enforce_auth=True
    )
    with pytest.raises(MarketDataAuthorizationError) as cov_exc:
        cov_facade.get_store_day_coverage(
            "store-101", "2026-08-14", principal=expansion_principal
        )
    assert cov_exc.value.code == "cross_tenant_access_denied"
    assert [ev.outcome for ev in cov_engine.audit_log.list_events()] == ["deny"]


def test_conflicting_domain_keys_and_numeric_bounds_rejected_across_readback(
    sample_site_context_payload,
    sample_cell_profile_payload,
    sample_property_observation_payload,
    expansion_principal,
    site_reviewer_principal,
):
    from modules.market_intelligence_api.application.auth import (
        MarketIntelligenceValidationError,
    )
    from modules.market_intelligence_api.application.service import (
        MarketIntelligenceService,
    )
    from modules.market_intelligence_api.domain.models import CandidateCompareRequest

    fresh_3000 = _make_compare_site_payload(
        sample_site_context_payload,
        site_id="site-fresh-3000",
        mean_rent=3000.0,
        coverage={
            "overall_readiness": "ready",
            "domain_coverage": {"GEOGRAPHY": "complete", "RENT": "complete"},
            "domain_freshness": {"RENT": "fresh"},
            "has_gaps": False,
            "readiness_reasons": [],
        },
    )

    # Contradictory duplicate/alias keys in domain_freshness and domain_coverage (both orders)
    contradictory_cases = [
        (
            "site-dup-fresh-sb",
            {
                "overall_readiness": "ready",
                "domain_coverage": {"GEOGRAPHY": "complete", "RENT": "partial"},
                "domain_freshness": {"RENT": "stale", "rent": "fresh"},
                "has_gaps": False,
                "readiness_reasons": [],
            },
            "coverage.domain_freshness:conflicting_keys",
        ),
        (
            "site-dup-fresh-fb",
            {
                "overall_readiness": "ready",
                "domain_coverage": {"GEOGRAPHY": "complete", "RENT": "partial"},
                "domain_freshness": {"rent": "fresh", "RENT": "stale"},
                "has_gaps": False,
                "readiness_reasons": [],
            },
            "coverage.domain_freshness:conflicting_keys",
        ),
        (
            "site-dup-cov-wc",
            {
                "overall_readiness": "ready",
                "domain_coverage": {"RENT": "withheld", "rent": "complete"},
                "domain_freshness": {"RENT": "fresh"},
                "has_gaps": False,
                "readiness_reasons": [],
            },
            "coverage.domain_coverage:conflicting_keys",
        ),
        (
            "site-dup-cov-cw",
            {
                "overall_readiness": "ready",
                "domain_coverage": {"rent": "complete", "RENT": "withheld"},
                "domain_freshness": {"RENT": "fresh"},
                "has_gaps": False,
                "readiness_reasons": [],
            },
            "coverage.domain_coverage:conflicting_keys",
        ),
        (
            "site-alias-fresh",
            {
                "overall_readiness": "ready",
                "domain_coverage": {"GEOGRAPHY": "complete", "DEMAND": "partial"},
                "domain_freshness": {"DEMOGRAPHICS": "stale", "demand": "fresh"},
                "has_gaps": False,
                "readiness_reasons": [],
            },
            "coverage.domain_freshness:conflicting_keys",
        ),
        (
            "site-alias-cov",
            {
                "overall_readiness": "ready",
                "domain_coverage": {"COMPETITOR": "withheld", "competition": "complete"},
                "domain_freshness": {"COMPETITOR": "fresh"},
                "has_gaps": False,
                "readiness_reasons": [],
            },
            "coverage.domain_coverage:conflicting_keys",
        ),
    ]

    for bad_id, bad_cov, expected_violation in contradictory_cases:
        bad_site = _make_compare_site_payload(
            sample_site_context_payload,
            site_id=bad_id,
            mean_rent=2500.0,
            coverage=bad_cov,
        )
        assert _raw_schema_errors("emgi.site-market-context.v1", bad_site) == []
        transport = InMemoryDataPlatformTransport()
        transport.store_document("emgi.site-market-context.v1", f"doc-{bad_id}", bad_site)
        transport.store_document("emgi.site-market-context.v1", "doc-fresh", fresh_3000)
        client = DataPlatformClient(transport=transport)
        with pytest.raises(DataPlatformValidationError) as c_exc:
            client.get_site_market_context(bad_id, tenant_id="tenant-alpha")
        assert expected_violation in c_exc.value.details["integrity_violations"]

        facade = MarketDataFacade(client=client, enforce_auth=True)
        with pytest.raises(MarketDataValidationError):
            facade.get_site_market_context(
                bad_id, tenant_id="tenant-alpha", principal=expansion_principal
            )
        service = MarketIntelligenceService(facade=facade, enforce_auth=True)
        with pytest.raises(MarketIntelligenceValidationError):
            service.compare_candidates(
                CandidateCompareRequest(
                    site_ids=[bad_id, "site-fresh-3000"],
                    period_grain="MONTHLY",
                    period_key="2026-08",
                    tenant_id="tenant-alpha",
                ),
                principal=expansion_principal,
            )

    # Numeric minimum/finite constraints on SiteMarketContext ranking fields
    negative_rent_site = _make_compare_site_payload(
        sample_site_context_payload,
        site_id="site-neg-rent",
        mean_rent=-1.0,
        coverage={
            "overall_readiness": "ready",
            "domain_coverage": {"GEOGRAPHY": "complete", "RENT": "complete"},
            "domain_freshness": {"RENT": "fresh"},
            "has_gaps": False,
            "readiness_reasons": [],
        },
    )
    nan_rent_site = _make_compare_site_payload(
        sample_site_context_payload,
        site_id="site-nan-rent",
        mean_rent=float("nan"),
        coverage={
            "overall_readiness": "ready",
            "domain_coverage": {"GEOGRAPHY": "complete", "RENT": "complete"},
            "domain_freshness": {"RENT": "fresh"},
            "has_gaps": False,
            "readiness_reasons": [],
        },
    )
    neg_comp_site = copy.deepcopy(fresh_3000)
    neg_comp_site["document_id"] = "smc-doc-neg-comp"
    neg_comp_site["contexts"][0]["context_id"] = "smc-ctx-neg-comp"
    neg_comp_site["contexts"][0]["identity"]["site_id"] = "site-neg-comp"
    neg_comp_site["contexts"][0]["competitor"]["active_competitors"] = -1

    neg_pop_site = copy.deepcopy(fresh_3000)
    neg_pop_site["document_id"] = "smc-doc-neg-pop"
    neg_pop_site["contexts"][0]["context_id"] = "smc-ctx-neg-pop"
    neg_pop_site["contexts"][0]["identity"]["site_id"] = "site-neg-pop"
    neg_pop_site["contexts"][0]["demand"]["total_population"] = -1.0

    neg_mob_site = copy.deepcopy(fresh_3000)
    neg_mob_site["document_id"] = "smc-doc-neg-mob"
    neg_mob_site["contexts"][0]["context_id"] = "smc-ctx-neg-mob"
    neg_mob_site["contexts"][0]["identity"]["site_id"] = "site-neg-mob"
    neg_mob_site["contexts"][0]["mobility"]["activity_population"] = -1.0

    for bad_site, expected_violation in (
        (negative_rent_site, "rent.mean_rent_per_ping:minimum"),
        (nan_rent_site, "rent.mean_rent_per_ping:finite"),
        (neg_comp_site, "competitor.active_competitors:minimum"),
        (neg_pop_site, "demand.total_population:minimum"),
        (neg_mob_site, "mobility.activity_population:minimum"),
    ):
        bad_id = bad_site["contexts"][0]["identity"]["site_id"]
        transport = InMemoryDataPlatformTransport()
        transport.store_document("emgi.site-market-context.v1", f"doc-{bad_id}", bad_site)
        transport.store_document("emgi.site-market-context.v1", "doc-fresh", fresh_3000)
        client = DataPlatformClient(transport=transport)
        with pytest.raises(DataPlatformValidationError) as c_exc:
            client.get_site_market_context(bad_id, tenant_id="tenant-alpha")
        assert expected_violation in c_exc.value.details["integrity_violations"]

        facade = MarketDataFacade(client=client, enforce_auth=True)
        service = MarketIntelligenceService(facade=facade, enforce_auth=True)
        with pytest.raises(MarketIntelligenceValidationError):
            service.compare_candidates(
                CandidateCompareRequest(
                    site_ids=[bad_id, "site-fresh-3000"],
                    period_grain="MONTHLY",
                    period_key="2026-08",
                    tenant_id="tenant-alpha",
                ),
                principal=expansion_principal,
            )

    # Numeric minimum on MarketCellProfile rent (string/number field in schema) & PropertyListingObservation
    bad_cell = copy.deepcopy(sample_cell_profile_payload)
    bad_cell["cells"][0]["rent"]["mean_rent_per_ping"] = -1.0
    cell_transport = InMemoryDataPlatformTransport()
    cell_transport.store_document("emgi.market-cell-profile.v1", "mcp-neg", bad_cell)
    cell_client = DataPlatformClient(transport=cell_transport)
    with pytest.raises(DataPlatformValidationError) as cell_exc:
        cell_client.get_market_cell_profile("8928308280fffff", tenant_id="tenant-alpha")
    assert "rent.mean_rent_per_ping:minimum" in cell_exc.value.details["integrity_violations"]

    bad_prop = copy.deepcopy(sample_property_observation_payload)
    bad_prop["listing_observations"][0]["monthly_rent"] = -1
    prop_transport = InMemoryDataPlatformTransport()
    prop_transport.store_document("emgi.property-observation.v1", "prop-neg", bad_prop)
    prop_facade = MarketDataFacade(transport=prop_transport, enforce_auth=True)
    with pytest.raises(MarketDataValidationError):
        prop_facade.get_listing_observation(
            "list-obs-001", tenant_id="tenant-alpha", principal=site_reviewer_principal
        )

    # Positive boundary: zero values at schema minimum=0 pass cleanly.
    zero_rent_site = _make_compare_site_payload(
        sample_site_context_payload,
        site_id="site-zero-rent",
        mean_rent=0.0,
        coverage={
            "overall_readiness": "ready",
            "domain_coverage": {"GEOGRAPHY": "complete", "RENT": "complete"},
            "domain_freshness": {"RENT": "fresh"},
            "has_gaps": False,
            "readiness_reasons": [],
        },
    )
    assert _raw_schema_errors("emgi.site-market-context.v1", zero_rent_site) == []
    zero_transport = InMemoryDataPlatformTransport()
    zero_transport.store_document("emgi.site-market-context.v1", "doc-zero", zero_rent_site)
    zero_facade = MarketDataFacade(transport=zero_transport, enforce_auth=True)
    zero_ctx = zero_facade.get_site_market_context(
        "site-zero-rent", tenant_id="tenant-alpha", principal=expansion_principal
    )
    assert zero_ctx.rent.mean_rent_per_ping == 0.0


def test_post_publication_observations_rejected_when_knowledge_as_of_omitted(
    sample_site_context_payload,
    sample_property_observation_payload,
    expansion_principal,
    site_reviewer_principal,
):
    from modules.listing.application.platform_bridge import AssistedListingPlatformBridge
    from modules.market_intelligence_api.application.auth import (
        MarketIntelligenceValidationError,
    )
    from modules.market_intelligence_api.application.service import (
        MarketIntelligenceService,
    )
    from modules.market_intelligence_api.domain.models import CandidateCompareRequest

    fresh_3000 = _make_compare_site_payload(
        sample_site_context_payload,
        site_id="site-fresh-3000",
        mean_rent=3000.0,
        coverage={
            "overall_readiness": "ready",
            "domain_coverage": {"GEOGRAPHY": "complete", "RENT": "complete"},
            "domain_freshness": {"RENT": "fresh"},
            "has_gaps": False,
            "readiness_reasons": [],
        },
    )

    # 1. SiteMarketContextDocument without knowledge_as_of must clamp source_support to generated_at.
    future_obs_no_kao = _make_compare_site_payload(
        sample_site_context_payload,
        site_id="site-future-2500",
        mean_rent=2500.0,
        coverage={
            "overall_readiness": "ready",
            "domain_coverage": {"GEOGRAPHY": "complete", "RENT": "complete"},
            "domain_freshness": {"RENT": "fresh"},
            "has_gaps": False,
            "readiness_reasons": [],
        },
    )
    future_obs_no_kao.pop("knowledge_as_of", None)
    future_obs_no_kao["generated_at"] = "2026-08-14T00:00:00Z"
    future_obs_no_kao["contexts"][0].pop("knowledge_as_of", None)
    future_obs_no_kao["contexts"][0]["rent"]["source_support"] = {
        "observation_count": 5,
        "sample_count": 5,
        "first_observed_at": "2026-08-15T00:00:00Z",
    }
    assert _raw_schema_errors("emgi.site-market-context.v1", future_obs_no_kao) == []

    # Context also cannot invent a knowledge_as_of after generated_at when doc knowledge_as_of is omitted.
    future_ctx_kao = copy.deepcopy(fresh_3000)
    future_ctx_kao.pop("knowledge_as_of", None)
    future_ctx_kao["generated_at"] = "2026-08-14T00:00:00Z"
    future_ctx_kao["contexts"][0]["identity"]["site_id"] = "site-future-ctx-kao"
    future_ctx_kao["contexts"][0]["knowledge_as_of"] = "2026-08-16T00:00:00Z"
    assert _raw_schema_errors("emgi.site-market-context.v1", future_ctx_kao) == []

    for bad_site, expected_violation in (
        (future_obs_no_kao, "rent.source_support.first_observed_at:after_generated_at"),
        (future_ctx_kao, "item.knowledge_as_of:after_document_generated_at"),
    ):
        bad_id = bad_site["contexts"][0]["identity"]["site_id"]
        transport = InMemoryDataPlatformTransport()
        transport.store_document("emgi.site-market-context.v1", f"doc-{bad_id}", bad_site)
        transport.store_document("emgi.site-market-context.v1", "doc-fresh", fresh_3000)
        client = DataPlatformClient(transport=transport)
        with pytest.raises(DataPlatformValidationError) as c_exc:
            client.get_site_market_context(bad_id, tenant_id="tenant-alpha")
        assert expected_violation in c_exc.value.details["integrity_violations"]

        facade = MarketDataFacade(client=client, enforce_auth=True)
        service = MarketIntelligenceService(facade=facade, enforce_auth=True)
        with pytest.raises(MarketIntelligenceValidationError):
            service.compare_candidates(
                CandidateCompareRequest(
                    site_ids=[bad_id, "site-fresh-3000"],
                    period_grain="MONTHLY",
                    period_key="2026-08",
                    tenant_id="tenant-alpha",
                ),
                principal=expansion_principal,
            )

    # Positive gap preservation: omitted knowledge_as_of + honest unavailable rent gap succeeds
    # and keeps fresh 3000 as best_in_class["rent"].
    honest_gap = _make_compare_site_payload(
        sample_site_context_payload,
        site_id="site-honest-gap",
        mean_rent=2500.0,
        rent_status="unavailable",
        coverage={
            "overall_readiness": "usable_with_gaps",
            "domain_coverage": {"GEOGRAPHY": "complete", "RENT": "missing"},
            "domain_freshness": {"RENT": "unknown"},
            "has_gaps": True,
            "readiness_reasons": [
                {
                    "code": "NO_RENT",
                    "detail": "Rent not observed yet",
                    "severity": "degrading",
                    "domain": "rent",
                }
            ],
        },
    )
    honest_gap.pop("knowledge_as_of", None)
    honest_gap["generated_at"] = "2026-08-14T00:00:00Z"
    assert _raw_schema_errors("emgi.site-market-context.v1", honest_gap) == []
    gap_transport = InMemoryDataPlatformTransport()
    gap_transport.store_document("emgi.site-market-context.v1", "doc-gap", honest_gap)
    gap_transport.store_document("emgi.site-market-context.v1", "doc-fresh", fresh_3000)
    gap_facade = MarketDataFacade(transport=gap_transport, enforce_auth=True)
    gap_service = MarketIntelligenceService(facade=gap_facade, enforce_auth=True)
    cmp_res = gap_service.compare_candidates(
        CandidateCompareRequest(
            site_ids=["site-honest-gap", "site-fresh-3000"],
            period_grain="MONTHLY",
            period_key="2026-08",
            tenant_id="tenant-alpha",
        ),
        principal=expansion_principal,
    )
    assert cmp_res.best_in_class["rent"] == "site-fresh-3000"
    assert cmp_res.readiness_breakdown["site-honest-gap"] == "usable_with_gaps"

    # 2. PropertyObservationDocument without knowledge_as_of must reject post-created_at
    # status_histories.last_seen_at and transitions.transition_time before bridge adopts them.
    future_hist_prop = copy.deepcopy(sample_property_observation_payload)
    future_hist_prop.pop("knowledge_as_of", None)
    future_hist_prop["created_at"] = "2026-08-14T00:00:00Z"
    future_hist_prop["status_histories"] = [
        {
            "listing_obs_id": "list-obs-001",
            "property_id": "prop-tw-001",
            "current_status": "PRICE_CHANGED",
            "days_on_market": 14.0,
            "first_seen_at": "2026-08-01T00:00:00Z",
            "last_seen_at": "2026-08-15T00:00:00Z",
            "transitions": [
                {
                    "listing_obs_id": "list-obs-001",
                    "property_id": "prop-tw-001",
                    "transition_id": "tr-future-001",
                    "transition_time": "2026-08-15T00:00:00Z",
                    "from_status": "ACTIVE",
                    "to_status": "PRICE_CHANGED",
                }
            ],
        }
    ]
    assert _raw_schema_errors("emgi.property-observation.v1", future_hist_prop) == []
    bad_prop_transport = InMemoryDataPlatformTransport()
    bad_prop_transport.store_document("emgi.property-observation.v1", "prop-bad", future_hist_prop)
    bad_prop_client = DataPlatformClient(transport=bad_prop_transport)
    with pytest.raises(DataPlatformValidationError) as prop_exc:
        bad_prop_client.get_property_observation_document(
            listing_id="list-obs-001", tenant_id="tenant-alpha"
        )
    violations = prop_exc.value.details["integrity_violations"]
    assert "status_histories.last_seen_at:after_created_at" in violations
    assert "status_histories.transitions.transition_time:after_created_at" in violations

    bad_prop_facade = MarketDataFacade(client=bad_prop_client, enforce_auth=True)
    bad_bridge = AssistedListingPlatformBridge(facade=bad_prop_facade)
    with pytest.raises(MarketDataValidationError):
        bad_bridge.reconcile_observation_for_listing(
            listing_id="list-obs-001",
            tenant_id="tenant-alpha",
            principal=site_reviewer_principal,
        )

    # Positive Listing: omitted knowledge_as_of with history/transition <= created_at succeeds.
    ok_hist_prop = copy.deepcopy(future_hist_prop)
    ok_hist_prop["status_histories"][0]["last_seen_at"] = "2026-08-14T00:00:00Z"
    ok_hist_prop["status_histories"][0]["transitions"][0]["transition_time"] = "2026-08-14T00:00:00Z"
    assert _raw_schema_errors("emgi.property-observation.v1", ok_hist_prop) == []
    ok_prop_transport = InMemoryDataPlatformTransport()
    ok_prop_transport.store_document("emgi.property-observation.v1", "prop-ok", ok_hist_prop)
    ok_prop_facade = MarketDataFacade(transport=ok_prop_transport, enforce_auth=True)
    ok_bridge = AssistedListingPlatformBridge(facade=ok_prop_facade)
    enrichment = ok_bridge.reconcile_observation_for_listing(
        listing_id="list-obs-001",
        tenant_id="tenant-alpha",
        principal=site_reviewer_principal,
    )
    assert enrichment is not None
    assert enrichment.is_evidentiary is True


def test_nested_historical_tenant_does_not_prove_current_ownership_via_bridge_and_facade(
    sample_property_observation_payload,
    sample_site_context_payload,
    site_reviewer_principal,
    expansion_principal,
):
    from modules.listing.application.platform_bridge import AssistedListingPlatformBridge

    # Negative 1: nested previous_owner.tenant_id alone passes schema, must fail closed as missing_tenant.
    nested_only_prop = copy.deepcopy(sample_property_observation_payload)
    nested_only_prop["metadata"] = {"previous_owner": {"tenant_id": "tenant-alpha"}}
    assert _raw_schema_errors("emgi.property-observation.v1", nested_only_prop) == []

    nested_transport = InMemoryDataPlatformTransport()
    nested_transport.store_document("emgi.property-observation.v1", "prop-nested-only", nested_only_prop)
    nested_client = DataPlatformClient(transport=nested_transport)
    doc = nested_client.get_property_observation_document(
        listing_id="list-obs-001", tenant_id="tenant-alpha"
    )
    assert doc.metadata["previous_owner"]["tenant_id"] == "tenant-alpha"

    nested_engine = AuthorizationEngine()
    nested_facade = MarketDataFacade(
        client=nested_client, auth_engine=nested_engine, enforce_auth=True
    )
    with pytest.raises(MarketDataAuthorizationError) as facade_exc:
        nested_facade.get_listing_observation(
            "list-obs-001", tenant_id="tenant-alpha", principal=site_reviewer_principal
        )
    assert facade_exc.value.code == "missing_tenant"
    assert [ev.outcome for ev in nested_engine.audit_log.list_events()] == ["deny"]

    nested_bridge = AssistedListingPlatformBridge(facade=nested_facade)
    with pytest.raises(MarketDataAuthorizationError) as bridge_exc:
        nested_bridge.reconcile_observation_for_listing(
            listing_id="list-obs-001",
            tenant_id="tenant-alpha",
            principal=site_reviewer_principal,
        )
    assert bridge_exc.value.code == "missing_tenant"

    # Negative 2: authoritative tenant + conflicting nested previous_owner still rejected.
    conflict_prop = copy.deepcopy(sample_property_observation_payload)
    conflict_prop["metadata"] = {
        "tenant_id": "tenant-alpha",
        "previous_owner": {"tenant_id": "tenant-beta"},
    }
    conflict_transport = InMemoryDataPlatformTransport()
    conflict_transport.store_document("emgi.property-observation.v1", "prop-conflict", conflict_prop)
    conflict_client = DataPlatformClient(transport=conflict_transport)
    with pytest.raises(DataPlatformTenantConflictError):
        conflict_client.get_property_observation_document(
            listing_id="list-obs-001", tenant_id="tenant-alpha"
        )
    conflict_engine = AuthorizationEngine()
    conflict_facade = MarketDataFacade(
        client=conflict_client, auth_engine=conflict_engine, enforce_auth=True
    )
    conflict_bridge = AssistedListingPlatformBridge(facade=conflict_facade)
    with pytest.raises(MarketDataAuthorizationError) as conflict_exc:
        conflict_bridge.reconcile_observation_for_listing(
            listing_id="list-obs-001",
            tenant_id="tenant-alpha",
            principal=site_reviewer_principal,
        )
    assert conflict_exc.value.code == "cross_tenant_access_denied"
    assert [ev.outcome for ev in conflict_engine.audit_log.list_events()] == ["deny"]

    # Negative 3: SiteMarketContext with top-level tenant omitted and only item-level metadata
    # tenant fails closed as missing_tenant (only authoritative fields prove ownership).
    nested_site = copy.deepcopy(sample_site_context_payload)
    nested_site.pop("tenant_id", None)
    nested_site["contexts"][0]["metadata"] = {"tenant_id": "tenant-alpha"}
    site_transport = InMemoryDataPlatformTransport()
    site_transport.store_document("emgi.site-market-context.v1", "smc-nested-only", nested_site)
    site_engine = AuthorizationEngine()
    site_facade = MarketDataFacade(
        transport=site_transport, auth_engine=site_engine, enforce_auth=True
    )
    with pytest.raises(MarketDataAuthorizationError) as site_exc:
        site_facade.get_site_market_context(
            "site-taipei-001", tenant_id="tenant-alpha", principal=expansion_principal
        )
    assert site_exc.value.code == "missing_tenant"
    assert [ev.outcome for ev in site_engine.audit_log.list_events()] == ["deny"]

    # Positive: authoritative tenant_id + matching nested previous_owner succeeds cleanly.
    ok_prop = copy.deepcopy(sample_property_observation_payload)
    ok_prop["metadata"] = {
        "tenant_id": "tenant-alpha",
        "previous_owner": {"tenant_id": "tenant-alpha"},
    }
    ok_transport = InMemoryDataPlatformTransport()
    ok_transport.store_document("emgi.property-observation.v1", "prop-ok-hist", ok_prop)
    ok_engine = AuthorizationEngine()
    ok_facade = MarketDataFacade(transport=ok_transport, auth_engine=ok_engine, enforce_auth=True)
    ok_bridge = AssistedListingPlatformBridge(facade=ok_facade)
    enrichment = ok_bridge.reconcile_observation_for_listing(
        listing_id="list-obs-001",
        tenant_id="tenant-alpha",
        principal=site_reviewer_principal,
    )
    assert enrichment is not None
    assert enrichment.is_evidentiary is True
    assert enrichment.listing_observation.monthly_rent == 65000
    assert [ev.outcome for ev in ok_engine.audit_log.list_events()] == ["allow"]


def test_domainless_whole_site_blocking_blocks_ranking_while_preserving_partial_gaps(
    sample_site_context_payload,
    expansion_principal,
):
    from modules.market_intelligence_api.application.auth import (
        MarketIntelligenceValidationError,
    )
    from modules.market_intelligence_api.application.service import (
        MarketIntelligenceService,
    )
    from modules.market_intelligence_api.domain.models import CandidateCompareRequest

    fresh_3000 = _make_compare_site_payload(
        sample_site_context_payload,
        site_id="site-fresh-3000",
        mean_rent=3000.0,
        coverage={
            "overall_readiness": "ready",
            "domain_coverage": {"GEOGRAPHY": "complete", "RENT": "complete"},
            "domain_freshness": {"RENT": "fresh"},
            "has_gaps": False,
            "readiness_reasons": [],
        },
    )

    domainless_blocking_cov = {
        "overall_readiness": "blocked",
        "domain_coverage": {},
        "has_gaps": True,
        "readiness_reasons": [
            {
                "severity": "blocking",
                "code": "SOURCES_OFF",
                "detail": "All sources disabled",
            }
        ],
    }

    # Negative: domainless whole-site blocking with rent.status=available (2500) must be rejected.
    bad_domainless_2500 = _make_compare_site_payload(
        sample_site_context_payload,
        site_id="site-domainless-2500",
        mean_rent=2500.0,
        coverage=domainless_blocking_cov,
    )
    assert _raw_schema_errors("emgi.site-market-context.v1", bad_domainless_2500) == []

    bad_transport = InMemoryDataPlatformTransport()
    bad_transport.store_document("emgi.site-market-context.v1", "doc-bad", bad_domainless_2500)
    bad_transport.store_document("emgi.site-market-context.v1", "doc-fresh", fresh_3000)
    bad_client = DataPlatformClient(transport=bad_transport)
    with pytest.raises(DataPlatformValidationError) as c_exc:
        bad_client.get_site_market_context("site-domainless-2500", tenant_id="tenant-alpha")
    assert "rent.status:available_when_unusable" in c_exc.value.details["integrity_violations"]

    bad_facade = MarketDataFacade(client=bad_client, enforce_auth=True)
    with pytest.raises(MarketDataValidationError):
        bad_facade.get_site_market_context(
            "site-domainless-2500", tenant_id="tenant-alpha", principal=expansion_principal
        )
    bad_service = MarketIntelligenceService(facade=bad_facade, enforce_auth=True)
    with pytest.raises(MarketIntelligenceValidationError):
        bad_service.compare_candidates(
            CandidateCompareRequest(
                site_ids=["site-domainless-2500", "site-fresh-3000"],
                period_grain="MONTHLY",
                period_key="2026-08",
                tenant_id="tenant-alpha",
            ),
            principal=expansion_principal,
        )

    # Positive whole-site blocked: domains that are unavailable, and so publish no measure, are
    # preserved without participating
    # in best_in_class ranking.
    honest_whole_blocked = _make_compare_site_payload(
        sample_site_context_payload,
        site_id="site-whole-blocked",
        mean_rent=2500.0,
        rent_status="unavailable",
        coverage=domainless_blocking_cov,
    )
    unavailable = {"status": "unavailable", "unavailable_reason": "SOURCES_OFF"}
    for domain_attr in ("demand", "poi", "competitor", "listing", "mobility", "traffic", "event"):
        honest_whole_blocked["contexts"][0][domain_attr] = dict(unavailable)
    honest_whole_blocked["contexts"][0]["catchment"].update(
        {**unavailable, "geom": {}, "h3_cells": [], "total_cells_count": 0}
    )
    honest_whole_blocked["contexts"][0]["catchment"].pop("area_sq_meters", None)
    assert _raw_schema_errors("emgi.site-market-context.v1", honest_whole_blocked) == []

    # Positive legitimate partial gap: domain-scoped RENT blocking preserves other available domains.
    partial_gap_site = _make_compare_site_payload(
        sample_site_context_payload,
        site_id="site-partial-gap",
        mean_rent=2500.0,
        rent_status="unavailable",
        coverage={
            "overall_readiness": "blocked",
            "domain_coverage": {"GEOGRAPHY": "complete", "RENT": "withheld"},
            "blocked_domains": ["RENT"],
            "has_gaps": True,
            "readiness_reasons": [
                {
                    "severity": "blocking",
                    "code": "SOURCE_WITHHELD",
                    "detail": "Rent source disabled",
                    "domain": "rent",
                }
            ],
        },
    )
    assert _raw_schema_errors("emgi.site-market-context.v1", partial_gap_site) == []

    ok_transport = InMemoryDataPlatformTransport()
    ok_transport.store_document("emgi.site-market-context.v1", "doc-whole", honest_whole_blocked)
    ok_transport.store_document("emgi.site-market-context.v1", "doc-partial", partial_gap_site)
    ok_transport.store_document("emgi.site-market-context.v1", "doc-fresh", fresh_3000)
    ok_facade = MarketDataFacade(transport=ok_transport, enforce_auth=True)
    ok_service = MarketIntelligenceService(facade=ok_facade, enforce_auth=True)
    result = ok_service.compare_candidates(
        CandidateCompareRequest(
            site_ids=["site-whole-blocked", "site-partial-gap", "site-fresh-3000"],
            period_grain="MONTHLY",
            period_key="2026-08",
            tenant_id="tenant-alpha",
        ),
        principal=expansion_principal,
    )
    assert result.readiness_breakdown["site-whole-blocked"] == "blocked"
    assert result.readiness_breakdown["site-partial-gap"] == "blocked"
    assert result.best_in_class["rent"] == "site-fresh-3000"
    assert result.best_in_class["demand"] in {"site-partial-gap", "site-fresh-3000"}


def test_dual_ceiling_publication_and_knowledge_as_of_enforced_including_market_cell(
    sample_site_context_payload,
    sample_cell_profile_payload,
    sample_property_observation_payload,
    expansion_principal,
    site_reviewer_principal,
):
    from modules.listing.application.platform_bridge import AssistedListingPlatformBridge
    from modules.market_intelligence_api.application.auth import (
        MarketIntelligenceValidationError,
    )
    from modules.market_intelligence_api.application.service import (
        MarketIntelligenceService,
    )
    from modules.market_intelligence_api.domain.models import CandidateCompareRequest

    fresh_3000 = _make_compare_site_payload(
        sample_site_context_payload,
        site_id="site-fresh-3000",
        mean_rent=3000.0,
        coverage={
            "overall_readiness": "ready",
            "domain_coverage": {"GEOGRAPHY": "complete", "RENT": "complete"},
            "domain_freshness": {"RENT": "fresh"},
            "has_gaps": False,
            "readiness_reasons": [],
        },
    )

    # 1. SiteMarketContext: later top-level knowledge_as_of (8/16) must not loosen generated_at (8/14).
    site_future_pub = _make_compare_site_payload(
        sample_site_context_payload,
        site_id="site-future-pub-2500",
        mean_rent=2500.0,
        coverage={
            "overall_readiness": "ready",
            "domain_coverage": {"GEOGRAPHY": "complete", "RENT": "complete"},
            "domain_freshness": {"RENT": "fresh"},
            "has_gaps": False,
            "readiness_reasons": [],
        },
    )
    site_future_pub["generated_at"] = "2026-08-14T00:00:00Z"
    site_future_pub["knowledge_as_of"] = "2026-08-16T00:00:00Z"
    site_future_pub["contexts"][0]["rent"]["source_support"] = {
        "observation_count": 5,
        "sample_count": 5,
        "first_observed_at": "2026-08-15T00:00:00Z",
    }
    assert _raw_schema_errors("emgi.site-market-context.v1", site_future_pub) == []

    site_transport = InMemoryDataPlatformTransport()
    site_transport.store_document("emgi.site-market-context.v1", "doc-future-pub", site_future_pub)
    site_transport.store_document("emgi.site-market-context.v1", "doc-fresh", fresh_3000)
    site_client = DataPlatformClient(transport=site_transport)
    with pytest.raises(DataPlatformValidationError) as site_exc:
        site_client.get_site_market_context("site-future-pub-2500", tenant_id="tenant-alpha")
    assert "rent.source_support.first_observed_at:after_generated_at" in (
        site_exc.value.details["integrity_violations"]
    )
    site_facade = MarketDataFacade(client=site_client, enforce_auth=True)
    site_service = MarketIntelligenceService(facade=site_facade, enforce_auth=True)
    with pytest.raises(MarketIntelligenceValidationError):
        site_service.compare_candidates(
            CandidateCompareRequest(
                site_ids=["site-future-pub-2500", "site-fresh-3000"],
                period_grain="MONTHLY",
                period_key="2026-08",
                tenant_id="tenant-alpha",
            ),
            principal=expansion_principal,
        )

    # 2. PropertyObservation: later knowledge_as_of (8/16) must not allow post-created_at available_at (8/15).
    prop_future_avail = copy.deepcopy(sample_property_observation_payload)
    prop_future_avail["created_at"] = "2026-08-14T00:00:00Z"
    prop_future_avail["knowledge_as_of"] = "2026-08-16T00:00:00Z"
    prop_future_avail["listing_observations"][0]["available_at"] = "2026-08-15T00:00:00Z"
    assert _raw_schema_errors("emgi.property-observation.v1", prop_future_avail) == []

    prop_transport = InMemoryDataPlatformTransport()
    prop_transport.store_document("emgi.property-observation.v1", "prop-future-avail", prop_future_avail)
    prop_client = DataPlatformClient(transport=prop_transport)
    with pytest.raises(DataPlatformValidationError) as prop_exc:
        prop_client.get_property_observation_document(
            listing_id="list-obs-001", tenant_id="tenant-alpha"
        )
    assert "listing_observations.available_at:after_created_at" in (
        prop_exc.value.details["integrity_violations"]
    )
    prop_facade = MarketDataFacade(client=prop_client, enforce_auth=True)
    prop_bridge = AssistedListingPlatformBridge(facade=prop_facade)
    with pytest.raises(MarketDataValidationError):
        prop_bridge.reconcile_observation_for_listing(
            listing_id="list-obs-001",
            tenant_id="tenant-alpha",
            principal=site_reviewer_principal,
        )

    # 3. MarketCellProfile without knowledge_as_of has no exemption for post-generated_at last_observed_at.
    fresh_cell = copy.deepcopy(sample_cell_profile_payload)
    fresh_cell["cells"][0]["cell_id"] = "cell-fresh-3000"
    fresh_cell["cells"][0]["h3_index"] = "89283082807ffff"
    fresh_cell["cells"][0]["rent"]["mean_rent_per_ping"] = 3000.0

    bad_cell_no_kao = copy.deepcopy(sample_cell_profile_payload)
    bad_cell_no_kao.pop("knowledge_as_of", None)
    bad_cell_no_kao["generated_at"] = "2026-08-14T00:00:00Z"
    bad_cell_no_kao["cells"][0]["cell_id"] = "cell-future-2500"
    bad_cell_no_kao["cells"][0]["h3_index"] = "89283082803ffff"
    bad_cell_no_kao["cells"][0]["rent"]["mean_rent_per_ping"] = 2500.0
    bad_cell_no_kao["source_support"]["last_observed_at"] = "2026-08-15T00:00:00Z"
    bad_cell_no_kao["cells"][0]["source_support"]["last_observed_at"] = "2026-08-15T00:00:00Z"
    assert _raw_schema_errors("emgi.market-cell-profile.v1", bad_cell_no_kao) == []

    cell_transport = InMemoryDataPlatformTransport()
    cell_transport.store_document("emgi.market-cell-profile.v1", "mcp-bad-no-kao", bad_cell_no_kao)
    cell_transport.store_document("emgi.market-cell-profile.v1", "mcp-fresh", fresh_cell)
    cell_client = DataPlatformClient(transport=cell_transport)
    with pytest.raises(DataPlatformValidationError) as cell_exc:
        cell_client.get_market_cell_profile("cell-future-2500", tenant_id="tenant-alpha")
    cell_violations = cell_exc.value.details["integrity_violations"]
    assert "source_support.last_observed_at:after_generated_at" in cell_violations
    assert "item.source_support.last_observed_at:after_generated_at" in cell_violations

    cell_facade = MarketDataFacade(client=cell_client, enforce_auth=True)
    cell_service = MarketIntelligenceService(facade=cell_facade, enforce_auth=True)
    with pytest.raises(MarketIntelligenceValidationError):
        cell_service.compare_candidates(
            CandidateCompareRequest(
                cell_ids=["cell-future-2500", "cell-fresh-3000"],
                period_grain="MONTHLY",
                period_key="2026-08",
                tenant_id="tenant-alpha",
            ),
            principal=expansion_principal,
        )

    # Positive: MarketCellProfile with omitted knowledge_as_of and last_observed_at <= generated_at succeeds.
    ok_cell_no_kao = copy.deepcopy(bad_cell_no_kao)
    ok_cell_no_kao["cells"][0]["cell_id"] = "cell-ok-2500"
    ok_cell_no_kao["source_support"]["last_observed_at"] = "2026-08-14T00:00:00Z"
    ok_cell_no_kao["cells"][0]["source_support"]["last_observed_at"] = "2026-08-14T00:00:00Z"
    assert _raw_schema_errors("emgi.market-cell-profile.v1", ok_cell_no_kao) == []
    ok_cell_transport = InMemoryDataPlatformTransport()
    ok_cell_transport.store_document("emgi.market-cell-profile.v1", "mcp-ok", ok_cell_no_kao)
    ok_cell_transport.store_document("emgi.market-cell-profile.v1", "mcp-fresh", fresh_cell)
    ok_cell_service = MarketIntelligenceService(
        facade=MarketDataFacade(transport=ok_cell_transport, enforce_auth=True), enforce_auth=True
    )
    cmp_cell = ok_cell_service.compare_candidates(
        CandidateCompareRequest(
            cell_ids=["cell-ok-2500", "cell-fresh-3000"],
            period_grain="MONTHLY",
            period_key="2026-08",
            tenant_id="tenant-alpha",
        ),
        principal=expansion_principal,
    )
    assert cmp_cell.best_in_class["rent"] == "cell-ok-2500"


def test_pinned_schema_integer_number_and_decimal_string_types_enforced(
    sample_site_context_payload,
    sample_cell_profile_payload,
    sample_property_observation_payload,
    sample_store_performance_payload,
    expansion_principal,
    site_reviewer_principal,
    data_owner_principal,
):
    from modules.listing.application.platform_bridge import AssistedListingPlatformBridge
    from modules.market_intelligence_api.application.auth import (
        MarketIntelligenceValidationError,
    )
    from modules.market_intelligence_api.application.service import (
        MarketIntelligenceService,
    )
    from modules.market_intelligence_api.domain.models import CandidateCompareRequest

    fresh_3000 = _make_compare_site_payload(
        sample_site_context_payload,
        site_id="site-fresh-3000",
        mean_rent=3000.0,
        coverage={
            "overall_readiness": "ready",
            "domain_coverage": {"GEOGRAPHY": "complete", "RENT": "complete"},
            "domain_freshness": {"RENT": "fresh"},
            "has_gaps": False,
            "readiness_reasons": [],
        },
    )

    # Negative 1: SiteRent.mean_rent_per_ping is strictly JSON number (not numeric string).
    str_rent_site = copy.deepcopy(fresh_3000)
    str_rent_site["contexts"][0]["identity"]["site_id"] = "site-str-rent"
    str_rent_site["contexts"][0]["rent"]["mean_rent_per_ping"] = "2500"

    # Negative 2: SiteCompetitor.active_competitors is strictly JSON integer (not 0.5).
    float_comp_site = copy.deepcopy(fresh_3000)
    float_comp_site["contexts"][0]["identity"]["site_id"] = "site-float-comp"
    float_comp_site["contexts"][0]["competitor"]["active_competitors"] = 0.5

    for bad_site, expected_violation in (
        (str_rent_site, "rent.mean_rent_per_ping:type"),
        (float_comp_site, "competitor.active_competitors:type"),
    ):
        bad_id = bad_site["contexts"][0]["identity"]["site_id"]
        assert _raw_schema_errors("emgi.site-market-context.v1", bad_site) != []
        transport = InMemoryDataPlatformTransport()
        transport.store_document("emgi.site-market-context.v1", f"doc-{bad_id}", bad_site)
        transport.store_document("emgi.site-market-context.v1", "doc-fresh", fresh_3000)
        client = DataPlatformClient(transport=transport)
        with pytest.raises(DataPlatformValidationError) as c_exc:
            client.get_site_market_context(bad_id, tenant_id="tenant-alpha")
        assert expected_violation in c_exc.value.details["integrity_violations"]

        facade = MarketDataFacade(client=client, enforce_auth=True)
        service = MarketIntelligenceService(facade=facade, enforce_auth=True)
        with pytest.raises(MarketIntelligenceValidationError):
            service.compare_candidates(
                CandidateCompareRequest(
                    site_ids=[bad_id, "site-fresh-3000"],
                    period_grain="MONTHLY",
                    period_key="2026-08",
                    tenant_id="tenant-alpha",
                ),
                principal=expansion_principal,
            )

    # Negative 3: Non-integer count on MarketCellCompetitors & StoreDailyPerformance.
    bad_cell = copy.deepcopy(sample_cell_profile_payload)
    bad_cell["cells"][0]["competitors"]["active_competitors"] = 0.5
    cell_transport = InMemoryDataPlatformTransport()
    cell_transport.store_document("emgi.market-cell-profile.v1", "mcp-float-comp", bad_cell)
    with pytest.raises(DataPlatformValidationError) as cell_exc:
        DataPlatformClient(transport=cell_transport).get_market_cell_profile(
            "8928308280fffff", tenant_id="tenant-alpha"
        )
    assert "competitors.active_competitors:type" in cell_exc.value.details["integrity_violations"]

    bad_perf = copy.deepcopy(sample_store_performance_payload)
    bad_perf["transaction_count"] = 1.5
    perf_client_read, perf_facade_read = _read_foundation(
        "oday.store-daily-performance.v1", bad_perf, data_owner_principal
    )
    with pytest.raises(DataPlatformValidationError) as perf_exc:
        perf_client_read()
    assert (
        "store_daily_performance.transaction_count:type"
        in perf_exc.value.details["integrity_violations"]
    )
    with pytest.raises(MarketDataValidationError):
        perf_facade_read()

    # Positive: contracts that explicitly permit ["number", "string"] accept valid decimal strings.
    dec_prop = copy.deepcopy(sample_property_observation_payload)
    dec_prop["listing_observations"][0]["monthly_rent"] = "65000"
    assert _raw_schema_errors("emgi.property-observation.v1", dec_prop) == []
    prop_transport = InMemoryDataPlatformTransport()
    prop_transport.store_document("emgi.property-observation.v1", "prop-dec-str", dec_prop)
    prop_facade = MarketDataFacade(transport=prop_transport, enforce_auth=True)
    enrichment = AssistedListingPlatformBridge(facade=prop_facade).reconcile_observation_for_listing(
        listing_id="list-obs-001",
        tenant_id="tenant-alpha",
        principal=site_reviewer_principal,
    )
    assert enrichment is not None
    assert enrichment.listing_observation.monthly_rent == "65000"

    dec_cell = copy.deepcopy(sample_cell_profile_payload)
    dec_cell["cells"][0]["rent"]["mean_rent_per_ping"] = "2500.0"
    assert _raw_schema_errors("emgi.market-cell-profile.v1", dec_cell) == []
    ok_cell_transport = InMemoryDataPlatformTransport()
    ok_cell_transport.store_document("emgi.market-cell-profile.v1", "mcp-dec-str", dec_cell)
    cell_res = MarketDataFacade(transport=ok_cell_transport, enforce_auth=True).get_market_cell_profile(
        "8928308280fffff", tenant_id="tenant-alpha", principal=site_reviewer_principal
    )
    assert cell_res.rent.mean_rent_per_ping == "2500.0"


def test_foundation_readback_validates_raw_source_provenance_constraints(
    sample_store_reference_payload,
    sample_store_coverage_payload,
    sample_store_performance_payload,
    data_owner_principal,
):
    bad_cov_table = copy.deepcopy(sample_store_coverage_payload)
    bad_cov_table["raw_source_table"] = "other"

    bad_perf_table = copy.deepcopy(sample_store_performance_payload)
    bad_perf_table["raw_source_table"] = "other"

    bad_cov_fp = copy.deepcopy(sample_store_coverage_payload)
    bad_cov_fp["raw_contract_fingerprint"] = ""

    bad_perf_fp = copy.deepcopy(sample_store_performance_payload)
    bad_perf_fp["raw_contract_fingerprint"] = ""

    bad_ref_digest = copy.deepcopy(sample_store_reference_payload)
    bad_ref_digest["source_row_digest"] = "bad"

    bad_ref_entity = copy.deepcopy(sample_store_reference_payload)
    bad_ref_entity["entity_type"] = "other"

    for contract_id, payload, expected_violation in (
        ("oday.store-coverage.v1", bad_cov_table, "raw_source_table:const"),
        ("oday.store-daily-performance.v1", bad_perf_table, "raw_source_table:const"),
        ("oday.store-coverage.v1", bad_cov_fp, "raw_contract_fingerprint:minLength"),
        ("oday.store-daily-performance.v1", bad_perf_fp, "raw_contract_fingerprint:minLength"),
        ("oday.store-reference.v1", bad_ref_digest, "source_row_digest:pattern"),
        ("oday.store-reference.v1", bad_ref_entity, "entity_type:const"),
    ):
        engine = AuthorizationEngine()
        client_read, facade_read = _read_foundation(
            contract_id, payload, data_owner_principal, auth_engine=engine
        )
        with pytest.raises(DataPlatformValidationError) as c_exc:
            client_read()
        assert expected_violation in c_exc.value.details["integrity_violations"]
        with pytest.raises(MarketDataValidationError):
            facade_read()
        assert not [ev for ev in engine.audit_log.list_events() if ev.outcome == "allow"]

    # Positive baseline: valid foundation provenance payloads pass client and audited facade.
    for contract_id, payload in (
        ("oday.store-reference.v1", sample_store_reference_payload),
        ("oday.store-coverage.v1", sample_store_coverage_payload),
        ("oday.store-daily-performance.v1", sample_store_performance_payload),
    ):
        engine = AuthorizationEngine()
        client_read, facade_read = _read_foundation(
            contract_id, payload, data_owner_principal, auth_engine=engine
        )
        assert client_read() is not None
        assert facade_read() is not None
        assert [ev.outcome for ev in engine.audit_log.list_events()] == ["allow"]


def test_unrelated_property_tenant_cannot_prove_target_or_document_ownership(
    sample_property_observation_payload,
    site_reviewer_principal,
):
    from modules.listing.application.platform_bridge import AssistedListingPlatformBridge

    # Negative: nested previous_owner on document + unrelated prop-other with tenant-alpha
    # passes schema, but must NOT prove ownership of target list-obs-001/prop-tw-001.
    other_prop = copy.deepcopy(sample_property_observation_payload["properties"][0])
    other_prop["property_id"] = "prop-other"
    other_prop["metadata"] = {"tenant_id": "tenant-alpha"}

    spoof_prop = copy.deepcopy(sample_property_observation_payload)
    spoof_prop["metadata"] = {"previous_owner": {"tenant_id": "tenant-alpha"}}
    spoof_prop["properties"].append(other_prop)
    assert _raw_schema_errors("emgi.property-observation.v1", spoof_prop) == []

    spoof_transport = InMemoryDataPlatformTransport()
    spoof_transport.store_document("emgi.property-observation.v1", "prop-spoof", spoof_prop)
    spoof_engine = AuthorizationEngine()
    spoof_facade = MarketDataFacade(
        transport=spoof_transport, auth_engine=spoof_engine, enforce_auth=True
    )

    with pytest.raises(MarketDataAuthorizationError) as obs_exc:
        spoof_facade.get_listing_observation(
            "list-obs-001", tenant_id="tenant-alpha", principal=site_reviewer_principal
        )
    assert obs_exc.value.code == "missing_tenant"

    with pytest.raises(MarketDataAuthorizationError) as prop_exc:
        spoof_facade.get_property_entity(
            "prop-tw-001", tenant_id="tenant-alpha", principal=site_reviewer_principal
        )
    assert prop_exc.value.code == "missing_tenant"

    with pytest.raises(MarketDataAuthorizationError) as doc_exc:
        spoof_facade.get_property_observation_document(
            listing_id="list-obs-001",
            tenant_id="tenant-alpha",
            principal=site_reviewer_principal,
        )
    assert doc_exc.value.code == "missing_tenant"

    bridge = AssistedListingPlatformBridge(facade=spoof_facade)
    with pytest.raises(MarketDataAuthorizationError) as bridge_exc:
        bridge.reconcile_observation_for_listing(
            listing_id="list-obs-001",
            tenant_id="tenant-alpha",
            principal=site_reviewer_principal,
        )
    assert bridge_exc.value.code == "missing_tenant"
    assert [ev.outcome for ev in spoof_engine.audit_log.list_events()] == [
        "deny",
        "deny",
        "deny",
        "deny",
    ]

    # Negative 2: authoritative document tenant + conflicting foreign prop-other fails closed.
    conflict_prop = copy.deepcopy(sample_property_observation_payload)
    foreign_other = copy.deepcopy(sample_property_observation_payload["properties"][0])
    foreign_other["property_id"] = "prop-other"
    foreign_other["metadata"] = {"tenant_id": "tenant-beta"}
    conflict_prop["properties"].append(foreign_other)

    conflict_transport = InMemoryDataPlatformTransport()
    conflict_transport.store_document(
        "emgi.property-observation.v1", "prop-conflict-multi", conflict_prop
    )
    conflict_engine = AuthorizationEngine()
    conflict_facade = MarketDataFacade(
        transport=conflict_transport, auth_engine=conflict_engine, enforce_auth=True
    )
    with pytest.raises(MarketDataAuthorizationError) as conflict_exc:
        AssistedListingPlatformBridge(facade=conflict_facade).reconcile_observation_for_listing(
            listing_id="list-obs-001",
            tenant_id="tenant-alpha",
            principal=site_reviewer_principal,
        )
    assert conflict_exc.value.code == "cross_tenant_access_denied"
    assert [ev.outcome for ev in conflict_engine.audit_log.list_events()] == ["deny"]

    # Positive: multi-property document with authoritative document tenant allows both facade and bridge.
    ok_prop = copy.deepcopy(sample_property_observation_payload)
    ok_other = copy.deepcopy(sample_property_observation_payload["properties"][0])
    ok_other["property_id"] = "prop-other"
    ok_prop["properties"].append(ok_other)

    ok_transport = InMemoryDataPlatformTransport()
    ok_transport.store_document("emgi.property-observation.v1", "prop-ok-multi", ok_prop)
    ok_engine = AuthorizationEngine()
    ok_facade = MarketDataFacade(transport=ok_transport, auth_engine=ok_engine, enforce_auth=True)
    obs = ok_facade.get_listing_observation(
        "list-obs-001", tenant_id="tenant-alpha", principal=site_reviewer_principal
    )
    assert obs.monthly_rent == 65000
    enrichment = AssistedListingPlatformBridge(facade=ok_facade).reconcile_observation_for_listing(
        listing_id="list-obs-001",
        tenant_id="tenant-alpha",
        principal=site_reviewer_principal,
    )
    assert enrichment is not None
    assert enrichment.listing_observation.monthly_rent == 65000
    assert enrichment.property_entity.property_id == "prop-tw-001"
    assert [ev.outcome for ev in ok_engine.audit_log.list_events()] == ["allow", "allow"]


def test_foundation_time_contract_and_coverage_versions_enforced(
    sample_store_reference_payload,
    sample_store_coverage_payload,
    sample_store_performance_payload,
    sample_operational_start_payload,
    data_owner_principal,
):
    # Negative: unsupported time_contract.contract_version and coverage.contract_version rejected.
    bad_perf = copy.deepcopy(sample_store_performance_payload)
    bad_perf["time_contract"]["contract_version"] = "emgi.time-contract.v999"

    bad_ref = copy.deepcopy(sample_store_reference_payload)
    bad_ref["time_contract"]["contract_version"] = "emgi.time-contract.v999"

    bad_op = copy.deepcopy(sample_operational_start_payload)
    bad_op["time_contract"]["contract_version"] = "emgi.time-contract.v999"

    bad_cov = copy.deepcopy(sample_store_coverage_payload)
    bad_cov["coverage"]["contract_version"] = "emgi.coverage.v999"

    for contract_id, payload, expected_violation in (
        ("oday.store-daily-performance.v1", bad_perf, "time_contract.contract_version:enum"),
        ("oday.store-reference.v1", bad_ref, "time_contract.contract_version:enum"),
        (
            "oday.operational-start-observation.v1",
            bad_op,
            "time_contract.contract_version:enum",
        ),
        ("oday.store-coverage.v1", bad_cov, "coverage.contract_version:enum"),
    ):
        engine = AuthorizationEngine()
        client_read, facade_read = _read_foundation(
            contract_id, payload, data_owner_principal, auth_engine=engine
        )
        with pytest.raises(DataPlatformValidationError) as c_exc:
            client_read()
        assert expected_violation in c_exc.value.details["version_envelope_violations"]
        with pytest.raises(MarketDataValidationError):
            facade_read()
        assert not [ev for ev in engine.audit_log.list_events() if ev.outcome == "allow"]

    # Positive: v4, v4.1, and omitted contract_version continue to pass.
    for tc_ver in ("emgi.time-contract.v4", "emgi.time-contract.v4.1"):
        for contract_id, base in (
            ("oday.store-daily-performance.v1", sample_store_performance_payload),
            ("oday.store-reference.v1", sample_store_reference_payload),
            ("oday.operational-start-observation.v1", sample_operational_start_payload),
        ):
            ok_payload = copy.deepcopy(base)
            ok_payload["time_contract"]["contract_version"] = tc_ver
            engine = AuthorizationEngine()
            client_read, facade_read = _read_foundation(
                contract_id, ok_payload, data_owner_principal, auth_engine=engine
            )
            assert client_read() is not None
            assert facade_read() is not None
            assert [ev.outcome for ev in engine.audit_log.list_events()] == ["allow"]

    for cov_ver in ("emgi.coverage.v4", "emgi.coverage.v4.1"):
        ok_cov = copy.deepcopy(sample_store_coverage_payload)
        ok_cov["coverage"]["contract_version"] = cov_ver
        engine = AuthorizationEngine()
        client_read, facade_read = _read_foundation(
            "oday.store-coverage.v1", ok_cov, data_owner_principal, auth_engine=engine
        )
        assert client_read() is not None
        assert facade_read() is not None
        assert [ev.outcome for ev in engine.audit_log.list_events()] == ["allow"]


def test_store_coverage_and_performance_scope_ids_and_empty_counts_enforced(
    sample_store_coverage_payload,
    sample_store_performance_payload,
    data_owner_principal,
):
    # Negative 1: mismatched inner coverage entity_type/entity_id/business_date rejected.
    wrong_scope_cov = copy.deepcopy(sample_store_coverage_payload)
    wrong_scope_cov["coverage"]["entity_type"] = "store"
    wrong_scope_cov["coverage"]["entity_id"] = "store-202"
    wrong_scope_cov["coverage"]["business_date"] = "2026-08-15"

    wrong_entity_type_cov = copy.deepcopy(sample_store_coverage_payload)
    wrong_entity_type_cov["coverage"]["entity_type"] = "cell"
    wrong_entity_type_cov["coverage"]["entity_id"] = "store-101"

    empty_sp_cov = copy.deepcopy(sample_store_coverage_payload)
    empty_sp_cov["coverage"]["scope_principal_id"] = ""

    empty_ds_cov = copy.deepcopy(sample_store_coverage_payload)
    empty_ds_cov["coverage"]["dataset_id"] = ""

    empty_cov_id = copy.deepcopy(sample_store_coverage_payload)
    empty_cov_id["coverage"]["coverage_id"] = ""

    empty_obs_cov = copy.deepcopy(sample_store_coverage_payload)
    empty_obs_cov["coverage"]["state"] = "empty"
    empty_obs_cov["coverage"]["observed_count"] = 350

    empty_obs_perf = copy.deepcopy(sample_store_performance_payload)
    empty_obs_perf["coverage_state"] = "empty"

    for contract_id, payload, expected_violation in (
        ("oday.store-coverage.v1", wrong_scope_cov, "coverage.entity_id:store_id_mismatch"),
        ("oday.store-coverage.v1", wrong_scope_cov, "coverage.business_date:business_date_mismatch"),
        ("oday.store-coverage.v1", wrong_entity_type_cov, "coverage.entity_type:scope_mismatch"),
        ("oday.store-coverage.v1", empty_sp_cov, "coverage.scope_principal_id:minLength"),
        ("oday.store-coverage.v1", empty_ds_cov, "coverage.dataset_id:minLength"),
        ("oday.store-coverage.v1", empty_cov_id, "coverage.coverage_id:minLength"),
        ("oday.store-coverage.v1", empty_obs_cov, "coverage.observed_count:contradicts_empty_state"),
        ("oday.store-daily-performance.v1", empty_obs_perf, "transaction_count:contradicts_empty_state"),
    ):
        engine = AuthorizationEngine()
        client_read, facade_read = _read_foundation(
            contract_id, payload, data_owner_principal, auth_engine=engine
        )
        with pytest.raises(DataPlatformValidationError) as c_exc:
            client_read()
        assert expected_violation in c_exc.value.details["integrity_violations"]
        with pytest.raises(MarketDataValidationError):
            facade_read()
        assert not [ev for ev in engine.audit_log.list_events() if ev.outcome == "allow"]

    # Positive: matching inner scope and legitimate empty/0 records pass client & facade.
    matched_scope_cov = copy.deepcopy(sample_store_coverage_payload)
    matched_scope_cov["coverage"]["entity_type"] = "store"
    matched_scope_cov["coverage"]["entity_id"] = "store-101"
    matched_scope_cov["coverage"]["business_date"] = "2026-08-14"

    valid_empty_cov = copy.deepcopy(sample_store_coverage_payload)
    valid_empty_cov["coverage"]["state"] = "empty"
    valid_empty_cov["coverage"]["observed_count"] = 0
    valid_empty_cov["coverage"]["is_complete"] = True

    valid_empty_perf = copy.deepcopy(sample_store_performance_payload)
    valid_empty_perf["coverage_state"] = "empty"
    valid_empty_perf["transaction_count"] = 0
    valid_empty_perf["gross_amount"] = 0.0
    valid_empty_perf["paid_amount"] = 0.0
    valid_empty_perf["is_complete"] = True

    for contract_id, payload in (
        ("oday.store-coverage.v1", matched_scope_cov),
        ("oday.store-coverage.v1", valid_empty_cov),
        ("oday.store-daily-performance.v1", valid_empty_perf),
    ):
        engine = AuthorizationEngine()
        client_read, facade_read = _read_foundation(
            contract_id, payload, data_owner_principal, auth_engine=engine
        )
        assert client_read() is not None
        assert facade_read() is not None
        assert [ev.outcome for ev in engine.audit_log.list_events()] == ["allow"]


def test_market_cell_decimal_strings_compare_and_bridge_selects_target_listing(
    sample_site_context_payload,
    sample_cell_profile_payload,
    sample_property_observation_payload,
    expansion_principal,
    site_reviewer_principal,
):
    from modules.listing.application.platform_bridge import AssistedListingPlatformBridge
    from modules.market_intelligence_api.application.service import MarketIntelligenceService
    from modules.market_intelligence_api.domain.models import CandidateCompareRequest

    # 1. Valid MarketCell decimal strings compare cleanly with numeric SiteMarketContext.
    site_payload = copy.deepcopy(sample_site_context_payload)
    site_payload["contexts"][0]["rent"]["mean_rent_per_ping"] = 3000.0
    site_payload["contexts"][0]["demand"]["total_population"] = 4000.0

    cell_str = copy.deepcopy(sample_cell_profile_payload)
    cell_str["cells"][0]["rent"]["mean_rent_per_ping"] = "2500.0"
    cell_str["cells"][0]["demographics"]["total_population"] = "5000"
    assert _raw_schema_errors("emgi.market-cell-profile.v1", cell_str) == []

    cmp_transport = InMemoryDataPlatformTransport()
    cmp_transport.store_document("emgi.site-market-context.v1", "smc-3000", site_payload)
    cmp_transport.store_document("emgi.market-cell-profile.v1", "mcp-str", cell_str)
    cmp_service = MarketIntelligenceService(
        facade=MarketDataFacade(transport=cmp_transport, enforce_auth=True),
        enforce_auth=True,
    )
    cmp_res = cmp_service.compare_candidates(
        CandidateCompareRequest(
            site_ids=["site-taipei-001"],
            cell_ids=["8928308280fffff"],
            period_grain="MONTHLY",
            period_key="2026-08",
            tenant_id="tenant-alpha",
        ),
        principal=expansion_principal,
    )
    assert cmp_res.best_in_class["rent"] == "8928308280fffff"
    assert cmp_res.best_in_class["demand"] == "8928308280fffff"

    # 2. Bridge selects the requested observation instead of blindly taking index 0.
    other_obs = copy.deepcopy(sample_property_observation_payload["listing_observations"][0])
    other_obs["listing_obs_id"] = "list-obs-002"
    other_obs["monthly_rent"] = 88000

    multi_obs_prop = copy.deepcopy(sample_property_observation_payload)
    multi_obs_prop["listing_observations"].insert(0, other_obs)
    assert _raw_schema_errors("emgi.property-observation.v1", multi_obs_prop) == []

    bridge_transport = InMemoryDataPlatformTransport()
    bridge_transport.store_document("emgi.property-observation.v1", "prop-multi-obs", multi_obs_prop)
    bridge_facade = MarketDataFacade(transport=bridge_transport, enforce_auth=True)
    obs = bridge_facade.get_listing_observation(
        "list-obs-001", tenant_id="tenant-alpha", principal=site_reviewer_principal
    )
    assert obs.monthly_rent == 65000

    bridge = AssistedListingPlatformBridge(facade=bridge_facade)
    enrichment = bridge.reconcile_observation_for_listing(
        listing_id="list-obs-001",
        tenant_id="tenant-alpha",
        principal=site_reviewer_principal,
    )
    assert enrichment is not None
    assert enrichment.listing_obs_id == "list-obs-001"
    assert enrichment.listing_observation.monthly_rent == 65000

    assert (
        bridge.reconcile_observation_for_listing(
            listing_id="list-obs-missing",
            tenant_id="tenant-alpha",
            principal=site_reviewer_principal,
        )
        is None
    )


def test_listing_ambiguous_target_explicit_criteria_inner_identity_and_required_strings(
    sample_property_observation_payload,
    site_reviewer_principal,
):
    """Listing target matching must reject ambiguity, enforce all criteria, and validate inner identities."""
    from modules.listing.application.platform_bridge import AssistedListingPlatformBridge

    # 1. Ambiguous match across listing_obs_id / source_listing_id fails in either order.
    obs1 = copy.deepcopy(sample_property_observation_payload["listing_observations"][0])
    obs1["source_listing_id"] = "src-1"
    obs2 = copy.deepcopy(obs1)
    obs2["listing_obs_id"] = "list-obs-002"
    obs2["source_listing_id"] = "list-obs-001"
    obs2["monthly_rent"] = 88000

    for ordered in ([obs2, obs1], [obs1, obs2]):
        ambig_payload = copy.deepcopy(sample_property_observation_payload)
        ambig_payload["listing_observations"] = ordered
        assert _raw_schema_errors("emgi.property-observation.v1", ambig_payload) == []

        transport = InMemoryDataPlatformTransport()
        transport.store_document("emgi.property-observation.v1", "prop-ambig", ambig_payload)
        engine = AuthorizationEngine()
        client_inst = DataPlatformClient(transport=transport)
        facade_inst = MarketDataFacade(client=client_inst, auth_engine=engine, enforce_auth=True)
        bridge = AssistedListingPlatformBridge(facade=facade_inst)

        with pytest.raises(DataPlatformValidationError) as c_exc:
            client_inst.get_listing_observation("list-obs-001", tenant_id="tenant-alpha")
        assert "listing_observations:ambiguous_target" in c_exc.value.details["integrity_violations"]
        with pytest.raises(MarketDataValidationError):
            facade_inst.get_listing_observation(
                "list-obs-001", tenant_id="tenant-alpha", principal=site_reviewer_principal
            )
        assert not [ev for ev in engine.audit_log.list_events() if ev.outcome == "allow"]

        with pytest.raises(MarketDataValidationError):
            bridge.reconcile_observation_for_listing(
                listing_id="list-obs-001",
                tenant_id="tenant-alpha",
                principal=site_reviewer_principal,
            )

        # Positive disambiguation when explicit source_listing_id narrows to obs1.
        disambig_engine = AuthorizationEngine()
        disambig_facade = MarketDataFacade(
            client=client_inst, auth_engine=disambig_engine, enforce_auth=True
        )
        disambig_bridge = AssistedListingPlatformBridge(facade=disambig_facade)
        enrichment = disambig_bridge.reconcile_observation_for_listing(
            listing_id="list-obs-001",
            source_listing_id="src-1",
            tenant_id="tenant-alpha",
            principal=site_reviewer_principal,
        )
        assert enrichment is not None
        assert enrichment.listing_obs_id == "list-obs-001"
        assert enrichment.listing_observation.monthly_rent == 65000

    # 2. Single observation with listing_id + mismatched source_listing_id must return None and
    #    release nothing, so no allow is recorded.
    single_payload = copy.deepcopy(sample_property_observation_payload)
    single_payload["listing_observations"][0]["source_listing_id"] = "src-1"
    single_transport = InMemoryDataPlatformTransport()
    single_transport.store_document("emgi.property-observation.v1", "prop-single", single_payload)
    single_engine = AuthorizationEngine()
    single_facade = MarketDataFacade(
        transport=single_transport, auth_engine=single_engine, enforce_auth=True
    )
    single_bridge = AssistedListingPlatformBridge(facade=single_facade)
    assert (
        single_bridge.reconcile_observation_for_listing(
            listing_id="list-obs-001",
            source_listing_id="src-2",
            tenant_id="tenant-alpha",
            principal=site_reviewer_principal,
        )
        is None
    )
    assert [ev.outcome for ev in single_engine.audit_log.list_events()] == []

    # 3. History transition inner identity mismatch (002 / prop-other) rejected across client/facade/bridge.
    bad_tr_payload = copy.deepcopy(sample_property_observation_payload)
    bad_tr_payload["status_histories"] = [
        {
            "listing_obs_id": "list-obs-001",
            "property_id": "prop-tw-001",
            "current_status": "ACTIVE",
            "days_on_market": 13.0,
            "first_seen_at": "2026-08-01T00:00:00Z",
            "last_seen_at": "2026-08-14T00:00:00Z",
            "transitions": [
                {
                    "listing_obs_id": "list-obs-002",
                    "property_id": "prop-other",
                    "transition_id": "tr-002",
                    "transition_time": "2026-08-14T00:00:00Z",
                    "from_status": "ACTIVE",
                    "to_status": "PRICE_CHANGED",
                    "price_after": 88000,
                }
            ],
        }
    ]
    bad_channel_payload = copy.deepcopy(sample_property_observation_payload)
    bad_channel_payload["listing_observations"][0]["channel"] = ""
    bad_prop_id_payload = copy.deepcopy(sample_property_observation_payload)
    bad_prop_id_payload["listing_observations"][0]["property_id"] = ""

    for bad_payload, expected_violation in (
        (bad_tr_payload, "status_histories.transitions.listing_obs_id:mismatch"),
        (bad_tr_payload, "status_histories.transitions.property_id:mismatch"),
        (bad_channel_payload, "listing_observations.channel:minLength"),
        (bad_prop_id_payload, "listing_observations.property_id:minLength"),
    ):
        t = InMemoryDataPlatformTransport()
        t.store_document("emgi.property-observation.v1", "prop-bad", bad_payload)
        eng = AuthorizationEngine()
        c = DataPlatformClient(transport=t)
        f = MarketDataFacade(client=c, auth_engine=eng, enforce_auth=True)
        b = AssistedListingPlatformBridge(facade=f)
        with pytest.raises(DataPlatformValidationError) as c_exc:
            c.get_listing_observation("list-obs-001", tenant_id="tenant-alpha")
        assert expected_violation in c_exc.value.details["integrity_violations"]
        with pytest.raises(MarketDataValidationError):
            f.get_listing_observation(
                "list-obs-001", tenant_id="tenant-alpha", principal=site_reviewer_principal
            )
        with pytest.raises(MarketDataValidationError):
            b.reconcile_observation_for_listing(
                listing_id="list-obs-001",
                tenant_id="tenant-alpha",
                principal=site_reviewer_principal,
            )
        assert not [ev for ev in eng.audit_log.list_events() if ev.outcome == "allow"]


@pytest.mark.parametrize(
    "field,value",
    [
        ("days_on_market", None), ("days_on_market", True), ("days_on_market", "13"),
        ("days_on_market", "missing"), ("days_on_market", -1),
        pytest.param("days_on_market", -(10**400), id="days-on-market-negative-huge-int"),
        ("days_on_market", float("nan")), ("days_on_market", float("inf")),
        ("listing_obs_id", []), ("listing_obs_id", {}), ("listing_obs_id", 7),
        ("listing_obs_id", None),
        ("property_id", []), ("property_id", {}), ("property_id", 7), ("property_id", None),
        ("days_on_market", 0),
    ],
)
def test_round6_listing_history_types_fail_before_evidence(
    sample_property_observation_payload, site_reviewer_principal, field, value
):
    from modules.listing.application.platform_bridge import AssistedListingPlatformBridge

    payload = copy.deepcopy(sample_property_observation_payload)
    history = {
        "listing_obs_id": "list-obs-001", "property_id": "prop-tw-001",
        "current_status": "ACTIVE", "days_on_market": 13.0,
        "first_seen_at": "2026-08-01T00:00:00Z", "last_seen_at": "2026-08-14T00:00:00Z",
    }
    history[field] = value
    if value == "missing":
        history.pop(field)
    payload["status_histories"] = [history]
    transport = InMemoryDataPlatformTransport()
    transport.store_document("emgi.property-observation.v1", "prop-round6", payload)
    engine = AuthorizationEngine()
    client = DataPlatformClient(transport=transport)
    facade = MarketDataFacade(client=client, auth_engine=engine, enforce_auth=True)
    bridge = AssistedListingPlatformBridge(facade=facade)
    def read_client():
        return client.get_listing_observation("list-obs-001", tenant_id="tenant-alpha")

    def read_facade():
        return facade.get_listing_observation(
            "list-obs-001", tenant_id="tenant-alpha", principal=site_reviewer_principal
        )

    def read_bridge():
        return bridge.reconcile_observation_for_listing(
            listing_id="list-obs-001", tenant_id="tenant-alpha", principal=site_reviewer_principal
        )
    if field == "days_on_market" and value == 0:
        assert read_client() is not None
        assert read_facade() is not None
        assert read_bridge().status_history.days_on_market == 0
    else:
        with pytest.raises(DataPlatformValidationError) as exc:
            read_client()
        if value != "missing":
            assert any(
                v.startswith(f"status_histories.{field}:")
                for v in exc.value.details["integrity_violations"]
            )
        with pytest.raises(MarketDataValidationError) as facade_exc:
            read_facade()
        with pytest.raises(MarketDataValidationError) as bridge_exc:
            read_bridge()
        if field == "days_on_market" and isinstance(value, int) and not isinstance(value, bool) and value < 0:
            for error in (exc.value, facade_exc.value, bridge_exc.value):
                assert "status_histories.days_on_market:minimum" in error.details[
                    "integrity_violations"
                ]
        assert not [ev for ev in engine.audit_log.list_events() if ev.outcome == "allow"]


def test_foundation_booleans_complete_zero_vs_empty_and_time_contract_causality(
    sample_store_coverage_payload,
    sample_store_performance_payload,
    sample_operational_start_payload,
    data_owner_principal,
):
    """Enforce JSON boolean types, explicit-zero vs empty semantics, and TimeContract causality."""
    from modules.heatzone.application.absorption_inputs import (
        assemble_absorbing_store_observations,
    )
    from shared.governance import default_heatzone_absorption_policy

    policy = default_heatzone_absorption_policy("tenant-alpha")

    op_obs = _read_foundation(
        "oday.operational-start-observation.v1",
        copy.deepcopy(sample_operational_start_payload),
        data_owner_principal,
    )[1]()

    # 1. String "false" for is_complete or is_valid_zero must fail closed before downstream adoption.
    str_complete = copy.deepcopy(sample_store_performance_payload)
    str_complete["is_complete"] = "false"

    str_valid_zero = copy.deepcopy(sample_store_performance_payload)
    str_valid_zero["coverage_state"] = "empty"
    str_valid_zero["transaction_count"] = 0
    str_valid_zero["gross_amount"] = 0
    str_valid_zero["paid_amount"] = None
    str_valid_zero["is_valid_zero"] = "false"

    # 2. Explicit zero count on "complete" contradicts schema definition; must fail closed.
    complete_zero_tx = copy.deepcopy(sample_store_performance_payload)
    complete_zero_tx["transaction_count"] = 0

    complete_zero_cov = copy.deepcopy(sample_store_coverage_payload)
    complete_zero_cov["coverage"]["observed_count"] = 0

    # 3. Causality & TimeContract conditional requirements.
    early_kao_perf = copy.deepcopy(sample_store_performance_payload)
    early_kao_perf["time_contract"]["knowledge_as_of"] = "2026-08-13T00:00:00+08:00"

    incomplete_prod_feature_perf = copy.deepcopy(sample_store_performance_payload)
    incomplete_prod_feature_perf["time_contract"] = {
        "contract_version": "emgi.time-contract.v4.1",
        "materialization_environment": "production",
        "materialization_kind": "feature",
    }

    for contract_id, payload, expected_violation in (
        ("oday.store-daily-performance.v1", str_complete, "is_complete:type"),
        ("oday.store-daily-performance.v1", str_valid_zero, "is_valid_zero:type"),
        (
            "oday.store-daily-performance.v1",
            complete_zero_tx,
            "transaction_count:contradicts_complete_state",
        ),
        (
            "oday.store-coverage.v1",
            complete_zero_cov,
            "coverage.observed_count:contradicts_complete_state",
        ),
        (
            "oday.store-daily-performance.v1",
            early_kao_perf,
            "time_contract.knowledge_as_of:before_window_start",
        ),
        (
            "oday.store-daily-performance.v1",
            incomplete_prod_feature_perf,
            "time_contract.build_at:required_for_production",
        ),
        (
            "oday.store-daily-performance.v1",
            incomplete_prod_feature_perf,
            "time_contract.available_at:required_for_feature",
        ),
    ):
        engine = AuthorizationEngine()
        client_read, facade_read = _read_foundation(
            contract_id, payload, data_owner_principal, auth_engine=engine
        )
        with pytest.raises(DataPlatformValidationError) as c_exc:
            client_read()
        assert expected_violation in c_exc.value.details["integrity_violations"]
        with pytest.raises(MarketDataValidationError):
            facade_read()
        assert not [ev for ev in engine.audit_log.list_events() if ev.outcome == "allow"]

    # Positive 1: legitimate empty valid-zero passes facade and yields 0.0 revenue downstream.
    valid_empty_zero = copy.deepcopy(sample_store_performance_payload)
    valid_empty_zero["coverage_state"] = "empty"
    valid_empty_zero["is_complete"] = True
    valid_empty_zero["transaction_count"] = 0
    valid_empty_zero["gross_amount"] = 0
    valid_empty_zero["paid_amount"] = None
    valid_empty_zero["is_valid_zero"] = True

    empty_engine = AuthorizationEngine()
    _, empty_facade_read = _read_foundation(
        "oday.store-daily-performance.v1",
        valid_empty_zero,
        data_owner_principal,
        auth_engine=empty_engine,
    )
    empty_perf = empty_facade_read()
    assert [ev.outcome for ev in empty_engine.audit_log.list_events()] == ["allow"]
    assembled_empty = assemble_absorbing_store_observations([empty_perf], [op_obs], policy=policy)
    assert len(assembled_empty) == 1
    assert assembled_empty[0].actual_revenue == 0.0

    # Positive 2: complete production+feature TimeContract with all required timestamps passes and is adopted.
    full_prod_feature = copy.deepcopy(sample_store_performance_payload)
    full_prod_feature["time_contract"] = {
        "contract_version": "emgi.time-contract.v4.1",
        "materialization_environment": "production",
        "materialization_kind": "feature",
        "knowledge_as_of": "2026-08-14T23:59:59+08:00",
        "build_at": "2026-08-14T23:59:59+08:00",
        "available_at": "2026-08-14T23:59:59+08:00",
        "prediction_origin_time": "2026-08-15T00:00:00+08:00",
    }
    full_engine = AuthorizationEngine()
    _, full_facade_read = _read_foundation(
        "oday.store-daily-performance.v1",
        full_prod_feature,
        data_owner_principal,
        auth_engine=full_engine,
    )
    full_perf = full_facade_read()
    assert [ev.outcome for ev in full_engine.audit_log.list_events()] == ["allow"]
    assembled_full = assemble_absorbing_store_observations([full_perf], [op_obs], policy=policy)
    assert len(assembled_full) == 1
    assert assembled_full[0].actual_revenue == 50000.0


def test_compare_candidates_excludes_whitespace_padded_stale_domain_and_preserves_display(
    sample_site_context_payload,
    expansion_principal,
):
    """Unified domain key normalization must disqualify whitespace-padded stale keys from ranking."""
    from modules.market_intelligence_api.application.service import MarketIntelligenceService
    from modules.market_intelligence_api.domain.models import CandidateCompareRequest

    site1 = copy.deepcopy(sample_site_context_payload)
    site1["contexts"][0]["mobility"]["activity_population"] = 15000
    site1["contexts"][0]["coverage"]["domain_freshness"] = {" TRANSPORT ": "stale"}

    site2 = copy.deepcopy(sample_site_context_payload)
    site2["document_id"] = "smc-doc-test-002"
    site2["contexts"][0]["context_id"] = "smc-ctx-002"
    site2["contexts"][0]["identity"]["site_id"] = "site-taipei-002"
    site2["contexts"][0]["mobility"]["activity_population"] = 10000
    site2["contexts"][0]["coverage"]["domain_freshness"] = {"TRANSPORT": "fresh"}

    assert _raw_schema_errors("emgi.site-market-context.v1", site1) == []
    assert _raw_schema_errors("emgi.site-market-context.v1", site2) == []

    transport = InMemoryDataPlatformTransport()
    transport.store_document("emgi.site-market-context.v1", "smc-doc-test-001", site1)
    transport.store_document("emgi.site-market-context.v1", "smc-doc-test-002", site2)

    svc = MarketIntelligenceService(
        facade=MarketDataFacade(transport=transport, enforce_auth=True),
        enforce_auth=True,
    )
    res = svc.compare_candidates(
        CandidateCompareRequest(
            site_ids=["site-taipei-001", "site-taipei-002"],
            cell_ids=[],
            period_grain="MONTHLY",
            period_key="2026-08",
            tenant_id="tenant-alpha",
        ),
        principal=expansion_principal,
    )
    assert res.best_in_class["mobility"] == "site-taipei-002"
    assert "site-taipei-001" in res.domain_comparisons["mobility"].missing_candidate_ids
    by_site = {cand.site_id: cand for cand in res.candidates}
    assert by_site["site-taipei-001"].activity_population == 15000


def test_round7_cross_doc_listing_property_cutoffs_and_ambiguity(
    sample_property_observation_payload,
    site_reviewer_principal,
):
    """Cross-document Listing/Property reconciliation must enforce observation cutoffs and unique target."""
    from modules.listing.application.platform_bridge import AssistedListingPlatformBridge

    doc_a = copy.deepcopy(sample_property_observation_payload)
    doc_a["properties"] = []
    doc_a["knowledge_as_of"] = "2026-08-14T00:00:00Z"
    assert _raw_schema_errors("emgi.property-observation.v1", doc_a) == []

    doc_b_ok = copy.deepcopy(sample_property_observation_payload)
    doc_b_ok["listing_observations"] = []
    assert _raw_schema_errors("emgi.property-observation.v1", doc_b_ok) == []

    # Positive: matching 8/14 Doc B succeeds with is_evidentiary=True and 2 allow audits.
    ok_transport = InMemoryDataPlatformTransport()
    ok_transport.store_document("emgi.property-observation.v1", "prop-doc-a", doc_a)
    ok_transport.store_document("emgi.property-observation.v1", "prop-doc-b", doc_b_ok)
    ok_engine = AuthorizationEngine()
    ok_facade = MarketDataFacade(
        client=DataPlatformClient(transport=ok_transport),
        auth_engine=ok_engine,
        enforce_auth=True,
    )
    ok_bridge = AssistedListingPlatformBridge(facade=ok_facade)
    enrichment = ok_bridge.reconcile_observation_for_listing(
        listing_id="list-obs-001",
        tenant_id="tenant-alpha",
        principal=site_reviewer_principal,
    )
    assert enrichment is not None
    assert enrichment.is_evidentiary is True
    assert enrichment.property_entity is not None
    assert enrichment.property_entity.normalized_address == "No. 1, Sec. 5, Xinyi Rd."
    assert [ev.outcome for ev in ok_engine.audit_log.list_events()] == ["allow", "allow"]

    # Negative 1a: Doc B created_at=8/15 and property.updated_at=8/15 with updated address
    # passes schema alone, but exceeds Doc A's 8/14 observation cutoff.
    doc_b_future = copy.deepcopy(doc_b_ok)
    doc_b_future["created_at"] = "2026-08-15T00:00:00Z"
    doc_b_future["properties"][0]["updated_at"] = "2026-08-15T00:00:00Z"
    doc_b_future["properties"][0]["normalized_address"] = "No. 999, Future Rd."
    assert _raw_schema_errors("emgi.property-observation.v1", doc_b_future) == []

    future_transport = InMemoryDataPlatformTransport()
    future_transport.store_document("emgi.property-observation.v1", "prop-doc-a", doc_a)
    future_transport.store_document("emgi.property-observation.v1", "prop-doc-b", doc_b_future)
    future_engine = AuthorizationEngine()
    future_facade = MarketDataFacade(
        client=DataPlatformClient(transport=future_transport),
        auth_engine=future_engine,
        enforce_auth=True,
    )
    future_bridge = AssistedListingPlatformBridge(facade=future_facade)
    with pytest.raises(MarketDataValidationError) as future_exc:
        future_bridge.reconcile_observation_for_listing(
            listing_id="list-obs-001",
            tenant_id="tenant-alpha",
            principal=site_reviewer_principal,
        )
    assert "properties.updated_at:after_created_at" in future_exc.value.details["integrity_violations"]
    assert "properties.updated_at:after_knowledge_as_of" in future_exc.value.details["integrity_violations"]
    # Evidence rejected as a whole leaves no allow, not even for Doc A.
    assert [ev.outcome for ev in future_engine.audit_log.list_events()] == []

    # Negative 1b: Doc B with two distinct addresses for the same property_id must reject ambiguity.
    doc_b_ambig = copy.deepcopy(doc_b_ok)
    dup_prop = copy.deepcopy(doc_b_ambig["properties"][0])
    dup_prop["normalized_address"] = "No. 2, Ambiguous Rd."
    doc_b_ambig["properties"].append(dup_prop)
    assert _raw_schema_errors("emgi.property-observation.v1", doc_b_ambig) == []

    ambig_transport = InMemoryDataPlatformTransport()
    ambig_transport.store_document("emgi.property-observation.v1", "prop-doc-a", doc_a)
    ambig_transport.store_document("emgi.property-observation.v1", "prop-doc-b", doc_b_ambig)
    ambig_client = DataPlatformClient(transport=ambig_transport)
    ambig_engine = AuthorizationEngine()
    ambig_facade = MarketDataFacade(
        client=ambig_client,
        auth_engine=ambig_engine,
        enforce_auth=True,
    )
    ambig_bridge = AssistedListingPlatformBridge(facade=ambig_facade)

    with pytest.raises(DataPlatformValidationError) as c_ambig_exc:
        ambig_client.get_property_entity("prop-tw-001", tenant_id="tenant-alpha")
    assert "properties:ambiguous_target" in c_ambig_exc.value.details["integrity_violations"]
    with pytest.raises(MarketDataValidationError) as f_ambig_exc:
        ambig_facade.get_property_entity(
            "prop-tw-001",
            tenant_id="tenant-alpha",
            principal=site_reviewer_principal,
        )
    assert "properties:ambiguous_target" in f_ambig_exc.value.details["integrity_violations"]
    with pytest.raises(MarketDataValidationError) as b_ambig_exc:
        ambig_bridge.reconcile_observation_for_listing(
            listing_id="list-obs-001",
            tenant_id="tenant-alpha",
            principal=site_reviewer_principal,
        )
    assert "properties:ambiguous_target" in b_ambig_exc.value.details["integrity_violations"]
    assert [ev.outcome for ev in ambig_engine.audit_log.list_events()] == []


def test_round7_market_cell_document_scope_mismatch_cannot_win_compare(
    sample_site_context_payload,
    sample_cell_profile_payload,
    expansion_principal,
):
    """MarketCellProfileDocument mismatches on h3_resolution or period_key must be rejected."""
    from modules.market_intelligence_api.application.auth import (
        MarketIntelligenceValidationError,
    )
    from modules.market_intelligence_api.application.service import MarketIntelligenceService
    from modules.market_intelligence_api.domain.models import CandidateCompareRequest

    fresh_site_3000 = copy.deepcopy(sample_site_context_payload)
    fresh_site_3000["contexts"][0]["rent"]["mean_rent_per_ping"] = 3000.0

    ok_cell_2500 = copy.deepcopy(sample_cell_profile_payload)
    ok_cell_2500["cells"][0]["rent"]["mean_rent_per_ping"] = 2500.0
    assert _raw_schema_errors("emgi.market-cell-profile.v1", ok_cell_2500) == []

    # Positive control: matching h3_resolution=9 and period_key="2026-08" succeeds and wins rent.
    ok_transport = InMemoryDataPlatformTransport()
    ok_transport.store_document("emgi.site-market-context.v1", "smc-3000", fresh_site_3000)
    ok_transport.store_document("emgi.market-cell-profile.v1", "mcp-ok", ok_cell_2500)
    ok_service = MarketIntelligenceService(
        facade=MarketDataFacade(transport=ok_transport, enforce_auth=True),
        enforce_auth=True,
    )
    ok_cmp = ok_service.compare_candidates(
        CandidateCompareRequest(
            site_ids=["site-taipei-001"],
            cell_ids=["8928308280fffff"],
            period_grain="MONTHLY",
            period_key="2026-08",
            tenant_id="tenant-alpha",
        ),
        principal=expansion_principal,
    )
    assert ok_cmp.best_in_class["rent"] == "8928308280fffff"

    # Negative cases: document h3_resolution=8 (child stays 9) OR document period_key="2026-07" (child stays 2026-08).
    res_mismatch = copy.deepcopy(ok_cell_2500)
    res_mismatch["h3_resolution"] = 8
    # Both declarations agree on 8, but the index itself is a resolution-9 cell.
    index_mismatch = copy.deepcopy(res_mismatch)
    index_mismatch["cells"][0]["h3_resolution"] = 8
    not_a_cell = copy.deepcopy(ok_cell_2500)
    not_a_cell["cells"][0]["cell_id"] = "8928308280fffff"
    not_a_cell["cells"][0]["h3_index"] = "8928308281fffff"
    period_mismatch = copy.deepcopy(ok_cell_2500)
    period_mismatch["period_key"] = "2026-07"

    for bad_cell_doc, expected_violation in (
        (res_mismatch, "cell.h3_resolution:document_mismatch"),
        (index_mismatch, "cell.h3_index:resolution_mismatch"),
        (not_a_cell, "cell.h3_index:invalid_cell"),
        (period_mismatch, "item.period_key:document_mismatch"),
    ):
        assert _raw_schema_errors("emgi.market-cell-profile.v1", bad_cell_doc) == []
        t = InMemoryDataPlatformTransport()
        t.store_document("emgi.site-market-context.v1", "smc-3000", fresh_site_3000)
        t.store_document("emgi.market-cell-profile.v1", "mcp-bad", bad_cell_doc)
        facade = MarketDataFacade(transport=t, enforce_auth=True)
        svc = MarketIntelligenceService(facade=facade, enforce_auth=True)

        with pytest.raises(MarketDataValidationError) as fac_exc:
            facade.get_market_cell_profile(
                "8928308280fffff",
                period_grain="MONTHLY",
                period_key="2026-08",
                tenant_id="tenant-alpha",
                principal=expansion_principal,
            )
        assert expected_violation in fac_exc.value.details["integrity_violations"]

        with pytest.raises(MarketIntelligenceValidationError) as cmp_exc:
            svc.compare_candidates(
                CandidateCompareRequest(
                    site_ids=["site-taipei-001"],
                    cell_ids=["8928308280fffff"],
                    period_grain="MONTHLY",
                    period_key="2026-08",
                    tenant_id="tenant-alpha",
                ),
                principal=expansion_principal,
            )
        assert expected_violation in cmp_exc.value.details["integrity_violations"]


def test_round7_source_support_type_and_required_counts_before_ranking(
    sample_site_context_payload,
    expansion_principal,
):
    """Malformed rent.source_support types or null observation_count must fail before evidence or ranking."""
    from modules.market_intelligence_api.application.auth import (
        MarketIntelligenceValidationError,
    )
    from modules.market_intelligence_api.application.service import MarketIntelligenceService
    from modules.market_intelligence_api.domain.models import CandidateCompareRequest

    ready_cov = {
        "overall_readiness": "ready",
        "domain_coverage": {"GEOGRAPHY": "complete", "RENT": "complete"},
        "domain_freshness": {"RENT": "fresh"},
        "has_gaps": False,
        "readiness_reasons": [],
    }
    site_3000 = _make_compare_site_payload(
        sample_site_context_payload,
        site_id="site-fresh-3000",
        mean_rent=3000.0,
        coverage=ready_cov,
    )
    site_2500_ok = _make_compare_site_payload(
        sample_site_context_payload,
        site_id="site-rent-2500",
        mean_rent=2500.0,
        coverage=ready_cov,
    )
    site_2500_ok["contexts"][0]["rent"]["source_support"] = {
        "observation_count": 5,
        "sample_count": 5,
        "source_manifest_ids": ["manifest-rent"],
    }

    # Positive control: valid list source_manifest_ids and integer observation_count pass evidence and win rent.
    ok_transport = InMemoryDataPlatformTransport()
    ok_transport.store_document("emgi.site-market-context.v1", "doc-3000", site_3000)
    ok_transport.store_document("emgi.site-market-context.v1", "doc-2500", site_2500_ok)
    ok_service = MarketIntelligenceService(
        facade=MarketDataFacade(transport=ok_transport, enforce_auth=True),
        enforce_auth=True,
    )
    ev_ok = ok_service.get_site_evidence(
        "site-rent-2500",
        period_grain="MONTHLY",
        period_key="2026-08",
        tenant_id="tenant-alpha",
        principal=expansion_principal,
    )
    assert ev_ok.domains["rent"].observation_count == 5
    assert ev_ok.domains["rent"].lineage_refs == ["manifest-rent"]
    cmp_ok = ok_service.compare_candidates(
        CandidateCompareRequest(
            site_ids=["site-fresh-3000", "site-rent-2500"],
            period_grain="MONTHLY",
            period_key="2026-08",
            tenant_id="tenant-alpha",
        ),
        principal=expansion_principal,
    )
    assert cmp_ok.best_in_class["rent"] == "site-rent-2500"

    # Negative 1: string source_manifest_ids="manifest-rent" (previously split into characters).
    bad_manifest_str = copy.deepcopy(site_2500_ok)
    bad_manifest_str["contexts"][0]["rent"]["source_support"]["source_manifest_ids"] = "manifest-rent"

    # Negative 2: null observation_count=None (previously silently dropped).
    bad_obs_null = copy.deepcopy(site_2500_ok)
    bad_obs_null["contexts"][0]["rent"]["source_support"]["observation_count"] = None

    for bad_payload, expected_violation in (
        (bad_manifest_str, "rent.source_support.source_manifest_ids:type"),
        (bad_obs_null, "rent.source_support.observation_count:type"),
    ):
        assert len(_raw_schema_errors("emgi.site-market-context.v1", bad_payload)) >= 1
        t = InMemoryDataPlatformTransport()
        t.store_document("emgi.site-market-context.v1", "doc-3000", site_3000)
        t.store_document("emgi.site-market-context.v1", "doc-2500", bad_payload)
        client = DataPlatformClient(transport=t)
        facade = MarketDataFacade(client=client, enforce_auth=True)
        svc = MarketIntelligenceService(facade=facade, enforce_auth=True)

        with pytest.raises(DataPlatformValidationError) as c_exc:
            client.get_site_market_context(
                "site-rent-2500",
                period_grain="MONTHLY",
                period_key="2026-08",
                tenant_id="tenant-alpha",
            )
        assert expected_violation in c_exc.value.details["integrity_violations"]

        with pytest.raises(MarketDataValidationError) as f_exc:
            facade.get_site_market_context(
                "site-rent-2500",
                period_grain="MONTHLY",
                period_key="2026-08",
                tenant_id="tenant-alpha",
                principal=expansion_principal,
            )
        assert expected_violation in f_exc.value.details["integrity_violations"]

        with pytest.raises(MarketIntelligenceValidationError) as ev_exc:
            svc.get_site_evidence(
                "site-rent-2500",
                period_grain="MONTHLY",
                period_key="2026-08",
                tenant_id="tenant-alpha",
                principal=expansion_principal,
            )
        assert expected_violation in ev_exc.value.details["integrity_violations"]

        with pytest.raises(MarketIntelligenceValidationError) as cmp_exc:
            svc.compare_candidates(
                CandidateCompareRequest(
                    site_ids=["site-fresh-3000", "site-rent-2500"],
                    period_grain="MONTHLY",
                    period_key="2026-08",
                    tenant_id="tenant-alpha",
                ),
                principal=expansion_principal,
            )
        assert expected_violation in cmp_exc.value.details["integrity_violations"]


def test_round8_listing_non_object_metadata_rejected_before_decode(
    sample_property_observation_payload,
    site_reviewer_principal,
):
    """Non-object listing metadata must fail before decode/reconciliation instead of leaking foreign content."""
    from modules.listing.application.platform_bridge import AssistedListingPlatformBridge

    # Positive control: same-tenant dict metadata succeeds and is evidentiary.
    ok_payload = copy.deepcopy(sample_property_observation_payload)
    ok_payload["listing_observations"][0]["metadata"] = {
        "tenant_id": "tenant-alpha",
        "price": 64000,
    }
    assert _raw_schema_errors("emgi.property-observation.v1", ok_payload) == []
    ok_transport = InMemoryDataPlatformTransport()
    ok_transport.store_document("emgi.property-observation.v1", "prop-ok", ok_payload)
    ok_engine = AuthorizationEngine()
    ok_bridge = AssistedListingPlatformBridge(
        facade=MarketDataFacade(transport=ok_transport, auth_engine=ok_engine, enforce_auth=True)
    )
    ok_res = ok_bridge.reconcile_observation_for_listing(
        listing_id="list-obs-001", tenant_id="tenant-alpha", principal=site_reviewer_principal
    )
    assert ok_res.is_evidentiary is True

    # Negative 1: cross-tenant dict metadata denies authorization with zero allow audits.
    beta_dict_payload = copy.deepcopy(sample_property_observation_payload)
    beta_dict_payload["listing_observations"][0]["metadata"] = {
        "tenant_id": "tenant-beta",
        "price": 64000,
    }
    beta_transport = InMemoryDataPlatformTransport()
    beta_transport.store_document("emgi.property-observation.v1", "prop-beta-dict", beta_dict_payload)
    beta_engine = AuthorizationEngine()
    beta_bridge = AssistedListingPlatformBridge(
        facade=MarketDataFacade(transport=beta_transport, auth_engine=beta_engine, enforce_auth=True)
    )
    with pytest.raises(MarketDataAuthorizationError):
        beta_bridge.reconcile_observation_for_listing(
            listing_id="list-obs-001", tenant_id="tenant-alpha", principal=site_reviewer_principal
        )
    assert not [ev for ev in beta_engine.audit_log.list_events() if ev.outcome == "allow"]

    # Negative 2: non-object list metadata containing foreign tenant data fails pre-decode validation.
    list_meta_payload = copy.deepcopy(sample_property_observation_payload)
    list_meta_payload["listing_observations"][0]["metadata"] = [
        {"tenant_id": "tenant-beta", "price": 64000}
    ]
    assert len(_raw_schema_errors("emgi.property-observation.v1", list_meta_payload)) >= 1
    bad_transport = InMemoryDataPlatformTransport()
    bad_transport.store_document("emgi.property-observation.v1", "prop-bad-list", list_meta_payload)
    bad_engine = AuthorizationEngine()
    bad_client = DataPlatformClient(transport=bad_transport)
    bad_facade = MarketDataFacade(client=bad_client, auth_engine=bad_engine, enforce_auth=True)
    bad_bridge = AssistedListingPlatformBridge(facade=bad_facade)

    with pytest.raises(DataPlatformValidationError) as c_exc:
        bad_client.get_listing_observation("list-obs-001", tenant_id="tenant-alpha")
    assert "listing_observations.metadata:type" in c_exc.value.details["integrity_violations"]

    with pytest.raises(MarketDataValidationError) as f_exc:
        bad_facade.get_listing_observation(
            "list-obs-001", tenant_id="tenant-alpha", principal=site_reviewer_principal
        )
    assert "listing_observations.metadata:type" in f_exc.value.details["integrity_violations"]

    with pytest.raises(MarketDataValidationError) as b_exc:
        bad_bridge.reconcile_observation_for_listing(
            listing_id="list-obs-001", tenant_id="tenant-alpha", principal=site_reviewer_principal
        )
    assert "listing_observations.metadata:type" in b_exc.value.details["integrity_violations"]
    assert not [ev for ev in bad_engine.audit_log.list_events() if ev.outcome == "allow"]


def test_round8_rent_ranking_malformed_coverage_maps_h3_and_null_sample_count(
    sample_site_context_payload,
    sample_cell_profile_payload,
    expansion_principal,
):
    """Non-Mapping domain coverage/freshness, invalid cell h3_index, and null rent.sample_count must fail before ranking."""
    from types import SimpleNamespace

    from modules.market_intelligence_api.application.auth import (
        MarketIntelligenceValidationError,
    )
    from modules.market_intelligence_api.application.service import (
        MarketIntelligenceService,
        _domain_is_rankable,
    )
    from modules.market_intelligence_api.domain.models import (
        CandidateCompareRequest,
        CandidateSiteSummary,
    )

    ready_cov = {
        "overall_readiness": "ready",
        "domain_coverage": {"GEOGRAPHY": "complete", "RENT": "complete"},
        "domain_freshness": {"RENT": "fresh"},
        "has_gaps": False,
        "readiness_reasons": [],
    }
    site_3000 = _make_compare_site_payload(
        sample_site_context_payload,
        site_id="site-fresh-3000",
        mean_rent=3000.0,
        coverage=ready_cov,
    )
    site_2500 = _make_compare_site_payload(
        sample_site_context_payload,
        site_id="site-rent-2500",
        mean_rent=2500.0,
        coverage=ready_cov,
    )

    # Positive control: valid 2500 site wins against 3000 site.
    ok_t = InMemoryDataPlatformTransport()
    ok_t.store_document("emgi.site-market-context.v1", "doc-3000", site_3000)
    ok_t.store_document("emgi.site-market-context.v1", "doc-2500", site_2500)
    ok_svc = MarketIntelligenceService(
        facade=MarketDataFacade(transport=ok_t, enforce_auth=True), enforce_auth=True
    )
    ok_cmp = ok_svc.compare_candidates(
        CandidateCompareRequest(
            site_ids=["site-fresh-3000", "site-rent-2500"],
            period_grain="MONTHLY",
            period_key="2026-08",
            tenant_id="tenant-alpha",
        ),
        principal=expansion_principal,
    )
    assert ok_cmp.best_in_class["rent"] == "site-rent-2500"

    # Negative site cases: list-typed domain_freshness and domain_coverage.
    bad_fresh_list = copy.deepcopy(site_2500)
    bad_fresh_list["contexts"][0]["coverage"]["domain_freshness"] = [{"RENT": "stale"}]
    bad_cov_list = copy.deepcopy(site_2500)
    bad_cov_list["contexts"][0]["coverage"]["domain_coverage"] = [{"RENT": "withheld"}]

    for bad_site, expected_violation in (
        (bad_fresh_list, "coverage.domain_freshness:type"),
        (bad_cov_list, "coverage.domain_coverage:type"),
    ):
        assert len(_raw_schema_errors("emgi.site-market-context.v1", bad_site)) >= 1
        t = InMemoryDataPlatformTransport()
        t.store_document("emgi.site-market-context.v1", "doc-3000", site_3000)
        t.store_document("emgi.site-market-context.v1", "doc-2500", bad_site)
        client = DataPlatformClient(transport=t)
        facade = MarketDataFacade(client=client, enforce_auth=True)
        svc = MarketIntelligenceService(facade=facade, enforce_auth=True)

        with pytest.raises(DataPlatformValidationError) as c_exc:
            client.get_site_market_context(
                "site-rent-2500",
                period_grain="MONTHLY",
                period_key="2026-08",
                tenant_id="tenant-alpha",
            )
        assert expected_violation in c_exc.value.details["integrity_violations"]
        with pytest.raises(MarketDataValidationError) as f_exc:
            facade.get_site_market_context(
                "site-rent-2500",
                period_grain="MONTHLY",
                period_key="2026-08",
                tenant_id="tenant-alpha",
                principal=expansion_principal,
            )
        assert expected_violation in f_exc.value.details["integrity_violations"]
        with pytest.raises(MarketIntelligenceValidationError) as cmp_exc:
            svc.compare_candidates(
                CandidateCompareRequest(
                    site_ids=["site-fresh-3000", "site-rent-2500"],
                    period_grain="MONTHLY",
                    period_key="2026-08",
                    tenant_id="tenant-alpha",
                ),
                principal=expansion_principal,
            )
        assert expected_violation in cmp_exc.value.details["integrity_violations"]

    # Defense-in-depth: _domain_is_rankable itself fails closed on non-Mapping coverage/freshness.
    for malformed_cov in (
        SimpleNamespace(domain_coverage=[{"RENT": "withheld"}], domain_freshness={}),
        SimpleNamespace(domain_coverage={"RENT": "complete"}, domain_freshness=[{"RENT": "stale"}]),
    ):
        summary = CandidateSiteSummary(
            site_id="site-malformed",
            site_name="Malformed",
            overall_readiness="ready",
            raw_context=SimpleNamespace(coverage=malformed_cov),
        )
        assert _domain_is_rankable(summary, "rent") is False

    # Negative cell cases: invalid h3_index and null rent.sample_count.
    bad_h3_cell = copy.deepcopy(sample_cell_profile_payload)
    bad_h3_cell["cells"][0]["h3_index"] = "invalid"

    bad_null_sample = copy.deepcopy(sample_cell_profile_payload)
    bad_null_sample["cells"][0]["rent"]["sample_count"] = None

    for bad_cell, expected_violation in (
        (bad_h3_cell, "cell.h3_index:pattern"),
        (bad_null_sample, "rent.sample_count:type"),
    ):
        assert len(_raw_schema_errors("emgi.market-cell-profile.v1", bad_cell)) >= 1
        t = InMemoryDataPlatformTransport()
        t.store_document("emgi.site-market-context.v1", "doc-3000", site_3000)
        t.store_document("emgi.market-cell-profile.v1", "mcp-bad", bad_cell)
        client = DataPlatformClient(transport=t)
        facade = MarketDataFacade(client=client, enforce_auth=True)
        svc = MarketIntelligenceService(facade=facade, enforce_auth=True)

        with pytest.raises(DataPlatformValidationError) as c_exc:
            client.get_market_cell_profile(
                "8928308280fffff",
                period_grain="MONTHLY",
                period_key="2026-08",
                tenant_id="tenant-alpha",
            )
        assert expected_violation in c_exc.value.details["integrity_violations"]
        with pytest.raises(MarketDataValidationError) as f_exc:
            facade.get_market_cell_profile(
                "8928308280fffff",
                period_grain="MONTHLY",
                period_key="2026-08",
                tenant_id="tenant-alpha",
                principal=expansion_principal,
            )
        assert expected_violation in f_exc.value.details["integrity_violations"]
        with pytest.raises(MarketIntelligenceValidationError) as cmp_exc:
            svc.compare_candidates(
                CandidateCompareRequest(
                    site_ids=["site-fresh-3000"],
                    cell_ids=["8928308280fffff"],
                    period_grain="MONTHLY",
                    period_key="2026-08",
                    tenant_id="tenant-alpha",
                ),
                principal=expansion_principal,
            )
        assert expected_violation in cmp_exc.value.details["integrity_violations"]


def test_round8_market_cell_ambiguous_target_order_independent(
    sample_site_context_payload,
    sample_cell_profile_payload,
    expansion_principal,
):
    """Ambiguous cell_id vs h3_index matches must fail identically regardless of list order."""
    from modules.market_intelligence_api.application.auth import (
        MarketIntelligenceValidationError,
    )
    from modules.market_intelligence_api.application.service import MarketIntelligenceService
    from modules.market_intelligence_api.domain.models import CandidateCompareRequest

    site_3000 = copy.deepcopy(sample_site_context_payload)
    site_3000["contexts"][0]["rent"]["mean_rent_per_ping"] = 3000.0

    cell_a = copy.deepcopy(sample_cell_profile_payload["cells"][0])
    cell_a["cell_id"] = "other-001"
    cell_a["h3_index"] = "8928308280fffff"
    cell_a["rent"]["mean_rent_per_ping"] = 2500.0

    cell_b = copy.deepcopy(sample_cell_profile_payload["cells"][0])
    cell_b["cell_id"] = "8928308280fffff"
    cell_b["h3_index"] = "8928308280bffff"
    cell_b["rent"]["mean_rent_per_ping"] = 4000.0

    for order_name, ordered_cells in (("A_then_B", [cell_a, cell_b]), ("B_then_A", [cell_b, cell_a])):
        doc = copy.deepcopy(sample_cell_profile_payload)
        doc["cells"] = ordered_cells
        assert _raw_schema_errors("emgi.market-cell-profile.v1", doc) == []

        t = InMemoryDataPlatformTransport()
        t.store_document("emgi.site-market-context.v1", "doc-3000", site_3000)
        t.store_document("emgi.market-cell-profile.v1", f"mcp-{order_name}", doc)
        engine = AuthorizationEngine()
        client = DataPlatformClient(transport=t)
        facade = MarketDataFacade(client=client, auth_engine=engine, enforce_auth=True)
        svc = MarketIntelligenceService(facade=facade, enforce_auth=True)

        with pytest.raises(DataPlatformValidationError) as c_exc:
            client.get_market_cell_profile(
                "8928308280fffff",
                period_grain="MONTHLY",
                period_key="2026-08",
                tenant_id="tenant-alpha",
            )
        assert "cells:ambiguous_target" in c_exc.value.details["integrity_violations"]

        with pytest.raises(MarketDataValidationError) as f_exc:
            facade.get_market_cell_profile(
                "8928308280fffff",
                period_grain="MONTHLY",
                period_key="2026-08",
                tenant_id="tenant-alpha",
                principal=expansion_principal,
            )
        assert "cells:ambiguous_target" in f_exc.value.details["integrity_violations"]
        assert not [ev for ev in engine.audit_log.list_events() if ev.outcome == "allow"]

        with pytest.raises(MarketIntelligenceValidationError) as cmp_exc:
            svc.compare_candidates(
                CandidateCompareRequest(
                    site_ids=["site-taipei-001"],
                    cell_ids=["8928308280fffff"],
                    period_grain="MONTHLY",
                    period_key="2026-08",
                    tenant_id="tenant-alpha",
                ),
                principal=expansion_principal,
            )
        assert "cells:ambiguous_target" in cmp_exc.value.details["integrity_violations"]


def test_round9_listing_non_string_fields_and_hidden_foreign_tenant_rejected(
    sample_property_observation_payload,
    site_reviewer_principal,
):
    """Non-string listing observation fields and embedded foreign tenant objects fail closed."""
    from modules.listing.application.platform_bridge import AssistedListingPlatformBridge

    for bad_field in ("target_floor", "source_entity_id", "raw_observation_id"):
        # 1. Foreign tenant embedded inside a non-string field -> 403 cross_tenant_access_denied.
        foreign_payload = copy.deepcopy(sample_property_observation_payload)
        foreign_payload["listing_observations"][0][bad_field] = {
            "tenant_id": "tenant-beta",
            "price": 64000,
        }
        ft = InMemoryDataPlatformTransport()
        ft.store_document("emgi.property-observation.v1", "prop-bad-foreign", foreign_payload)
        fe = AuthorizationEngine()
        ff = MarketDataFacade(transport=ft, auth_engine=fe, enforce_auth=True)
        fb = AssistedListingPlatformBridge(facade=ff)

        with pytest.raises(MarketDataAuthorizationError) as f_exc:
            ff.get_listing_observation(
                "list-obs-001", tenant_id="tenant-alpha", principal=site_reviewer_principal
            )
        assert f_exc.value.code == "cross_tenant_access_denied"
        with pytest.raises(MarketDataAuthorizationError) as b_exc:
            fb.reconcile_observation_for_listing(
                listing_id="list-obs-001",
                tenant_id="tenant-alpha",
                principal=site_reviewer_principal,
            )
        assert b_exc.value.code == "cross_tenant_access_denied"
        assert [ev.outcome for ev in fe.audit_log.list_events()] == ["deny", "deny"]

        # 2. Non-string object without foreign tenant -> validation error, zero allow audits.
        bad_type_payload = copy.deepcopy(sample_property_observation_payload)
        bad_type_payload["listing_observations"][0][bad_field] = {"price": 64000}
        vt = InMemoryDataPlatformTransport()
        vt.store_document("emgi.property-observation.v1", "prop-bad-type", bad_type_payload)
        ve = AuthorizationEngine()
        vf = MarketDataFacade(transport=vt, auth_engine=ve, enforce_auth=True)
        vb = AssistedListingPlatformBridge(facade=vf)

        with pytest.raises(MarketDataValidationError) as vf_exc:
            vf.get_listing_observation(
                "list-obs-001", tenant_id="tenant-alpha", principal=site_reviewer_principal
            )
        assert f"listing_observations.{bad_field}:type" in vf_exc.value.details["integrity_violations"]
        with pytest.raises(MarketDataValidationError) as vb_exc:
            vb.reconcile_observation_for_listing(
                listing_id="list-obs-001",
                tenant_id="tenant-alpha",
                principal=site_reviewer_principal,
            )
        assert f"listing_observations.{bad_field}:type" in vb_exc.value.details["integrity_violations"]
        assert not [ev for ev in ve.audit_log.list_events() if ev.outcome == "allow"]

    # 3. Direct create_evidentiary_intake_payload guard against non-string target_floor.
    direct_obs = PropertyListingObservation(
        listing_obs_id="list-obs-001",
        property_id="prop-tw-001",
        channel="listing_portal",
        observed_at="2026-08-14T00:00:00Z",
        first_seen_at="2026-08-01T00:00:00Z",
        last_seen_at="2026-08-14T00:00:00Z",
        target_floor={"tenant_id": "tenant-beta", "price": 64000},  # type: ignore[arg-type]
    )
    with pytest.raises(MarketDataValidationError) as intake_exc:
        AssistedListingPlatformBridge().create_evidentiary_intake_payload(
            direct_obs, tenant_id="tenant-alpha"
        )
    assert "listing_observations.target_floor:type" in intake_exc.value.details["integrity_violations"]


def test_round9_listing_withdrawn_or_expired_history_blocks_active_adoption(
    sample_property_observation_payload,
    site_reviewer_principal,
):
    """Same-timestamp REMOVED/EXPIRED history must preserve history while blocking active intake adoption."""
    from modules.listing.application.platform_bridge import AssistedListingPlatformBridge
    from modules.listing.domain.models import (
        AddressLocation,
        CandidateSite,
        CandidateSiteDraft,
        Listing,
    )

    for withdrawn_status in ("REMOVED", "EXPIRED"):
        payload = copy.deepcopy(sample_property_observation_payload)
        payload["listing_observations"][0]["listing_status"] = "ACTIVE"
        payload["listing_observations"][0]["monthly_rent"] = 65000
        payload["status_histories"] = [
            {
                "listing_obs_id": "list-obs-001",
                "property_id": "prop-tw-001",
                "current_status": withdrawn_status,
                "days_on_market": 13.0,
                "first_seen_at": "2026-08-01T00:00:00Z",
                "last_seen_at": "2026-08-14T00:00:00Z",
                "transitions": [
                    {
                        "listing_obs_id": "list-obs-001",
                        "property_id": "prop-tw-001",
                        "transition_id": "tr-withdrawn-001",
                        "transition_time": "2026-08-14T00:00:00Z",
                        "from_status": "ACTIVE",
                        "to_status": withdrawn_status,
                    }
                ],
            }
        ]
        assert _raw_schema_errors("emgi.property-observation.v1", payload) == []

        t = InMemoryDataPlatformTransport()
        t.store_document("emgi.property-observation.v1", "prop-withdrawn", payload)
        facade = MarketDataFacade(transport=t, enforce_auth=True)
        bridge = AssistedListingPlatformBridge(facade=facade)

        # History readback remains intact.
        doc = facade.get_property_observation_document(
            listing_id="list-obs-001",
            tenant_id="tenant-alpha",
            principal=site_reviewer_principal,
        )
        assert doc.status_histories[0].current_status.value == withdrawn_status

        enrichment = bridge.reconcile_observation_for_listing(
            listing_id="list-obs-001",
            tenant_id="tenant-alpha",
            principal=site_reviewer_principal,
        )
        assert enrichment is not None
        assert enrichment.status_history is not None
        assert enrichment.status_history.current_status.value == withdrawn_status
        assert enrichment.listing_observation is not None
        assert enrichment.listing_observation.listing_status.value == withdrawn_status
        assert enrichment.is_evidentiary is False

        with pytest.raises(MarketDataValidationError) as exc_reconciled:
            bridge.create_evidentiary_intake_payload(
                enrichment.listing_observation,
                property_entity=enrichment.property_entity,
                tenant_id="tenant-alpha",
            )
        assert "listing_status:withdrawn_or_inactive" in exc_reconciled.value.details["integrity_violations"]

        with pytest.raises(MarketDataValidationError) as exc_raw_with_hist:
            bridge.create_evidentiary_intake_payload(
                doc.listing_observations[0],
                property_entity=enrichment.property_entity,
                status_history=enrichment.status_history,
                tenant_id="tenant-alpha",
            )
        assert "listing_status:withdrawn_or_inactive" in exc_raw_with_hist.value.details["integrity_violations"]

        listing_obj = Listing(
            listing_id="list-obs-001",
            source_listing_id="list-obs-001",
            source_id="platform.property_observation",
            rent_amount=65000.0,
            area_ping=28.5,
        )
        address_obj = AddressLocation(
            address_id="addr-001",
            normalized_address="No. 1, Sec. 5, Xinyi Rd.",
        )
        draft = CandidateSiteDraft(
            listing=listing_obj,
            address=address_obj,
            candidate_site=CandidateSite(
                candidate_site_id="cand-001",
                listing_id=listing_obj.listing_id,
                address_id=address_obj.address_id,
            ),
        )
        with pytest.raises(MarketDataValidationError) as exc_enrich:
            bridge.enrich_candidate_site(draft, enrichment)
        assert "listing_status:withdrawn_or_inactive" in exc_enrich.value.details["integrity_violations"]

    # Positive control: ACTIVE history with PRICE_CHANGED remains evidentiary and produces active payload.
    ok_payload = copy.deepcopy(sample_property_observation_payload)
    ok_payload["listing_observations"][0]["listing_status"] = "ACTIVE"
    ok_payload["listing_observations"][0]["monthly_rent"] = 65000
    ok_payload["status_histories"] = [
        {
            "listing_obs_id": "list-obs-001",
            "property_id": "prop-tw-001",
            "current_status": "ACTIVE",
            "days_on_market": 13.0,
            "first_seen_at": "2026-08-01T00:00:00Z",
            "last_seen_at": "2026-08-14T00:00:00Z",
            "transitions": [
                {
                    "listing_obs_id": "list-obs-001",
                    "property_id": "prop-tw-001",
                    "transition_id": "tr-price-001",
                    "transition_time": "2026-08-14T00:00:00Z",
                    "from_status": "ACTIVE",
                    "to_status": "PRICE_CHANGED",
                }
            ],
        }
    ]
    assert _raw_schema_errors("emgi.property-observation.v1", ok_payload) == []
    ok_t = InMemoryDataPlatformTransport()
    ok_t.store_document("emgi.property-observation.v1", "prop-active", ok_payload)
    ok_bridge = AssistedListingPlatformBridge(
        facade=MarketDataFacade(transport=ok_t, enforce_auth=True)
    )
    ok_enrichment = ok_bridge.reconcile_observation_for_listing(
        listing_id="list-obs-001",
        tenant_id="tenant-alpha",
        principal=site_reviewer_principal,
    )
    assert ok_enrichment is not None
    assert ok_enrichment.is_evidentiary is True
    assert ok_enrichment.listing_observation is not None
    intake_payload = ok_bridge.create_evidentiary_intake_payload(
        ok_enrichment.listing_observation,
        property_entity=ok_enrichment.property_entity,
        status_history=ok_enrichment.status_history,
        tenant_id="tenant-alpha",
    )
    assert intake_payload["listing_status"] == "active"
    assert intake_payload["rent_amount"] == 65000.0


def test_round9_cross_document_market_cell_ambiguity_order_independent(
    sample_site_context_payload,
    sample_cell_profile_payload,
    expansion_principal,
):
    """Ambiguous MarketCellProfile targets split across two documents must fail identically in either order."""
    from modules.market_intelligence_api.application.auth import (
        MarketIntelligenceValidationError,
    )
    from modules.market_intelligence_api.application.service import MarketIntelligenceService
    from modules.market_intelligence_api.domain.models import CandidateCompareRequest

    site_3000 = copy.deepcopy(sample_site_context_payload)
    site_3000["contexts"][0]["rent"]["mean_rent_per_ping"] = 3000.0

    cell_a = copy.deepcopy(sample_cell_profile_payload["cells"][0])
    cell_a["cell_id"] = "other-001"
    cell_a["h3_index"] = "8928308280fffff"
    cell_a["rent"]["mean_rent_per_ping"] = 2500.0

    cell_b = copy.deepcopy(sample_cell_profile_payload["cells"][0])
    cell_b["cell_id"] = "8928308280fffff"
    cell_b["h3_index"] = "8928308280bffff"
    cell_b["rent"]["mean_rent_per_ping"] = 4000.0

    doc_a = copy.deepcopy(sample_cell_profile_payload)
    doc_a["cells"] = [cell_a]
    doc_b = copy.deepcopy(sample_cell_profile_payload)
    doc_b["cells"] = [cell_b]
    assert _raw_schema_errors("emgi.market-cell-profile.v1", doc_a) == []
    assert _raw_schema_errors("emgi.market-cell-profile.v1", doc_b) == []

    for docs in ((("mcp-a", doc_a), ("mcp-b", doc_b)), (("mcp-b", doc_b), ("mcp-a", doc_a))):
        t = InMemoryDataPlatformTransport()
        t.store_document("emgi.site-market-context.v1", "doc-3000", site_3000)
        for doc_id, doc in docs:
            t.store_document("emgi.market-cell-profile.v1", doc_id, doc)
        engine = AuthorizationEngine()
        client = DataPlatformClient(transport=t)
        facade = MarketDataFacade(client=client, auth_engine=engine, enforce_auth=True)
        svc = MarketIntelligenceService(facade=facade, enforce_auth=True)

        with pytest.raises(DataPlatformValidationError) as c_exc:
            client.get_market_cell_profile(
                "8928308280fffff",
                period_grain="MONTHLY",
                period_key="2026-08",
                tenant_id="tenant-alpha",
            )
        assert "cells:ambiguous_target" in c_exc.value.details["integrity_violations"]

        with pytest.raises(MarketDataValidationError) as f_exc:
            facade.get_market_cell_profile(
                "8928308280fffff",
                period_grain="MONTHLY",
                period_key="2026-08",
                tenant_id="tenant-alpha",
                principal=expansion_principal,
            )
        assert "cells:ambiguous_target" in f_exc.value.details["integrity_violations"]
        assert not [ev for ev in engine.audit_log.list_events() if ev.outcome == "allow"]

        with pytest.raises(MarketIntelligenceValidationError) as cmp_exc:
            svc.compare_candidates(
                CandidateCompareRequest(
                    site_ids=["site-taipei-001"],
                    cell_ids=["8928308280fffff"],
                    period_grain="MONTHLY",
                    period_key="2026-08",
                    tenant_id="tenant-alpha",
                ),
                principal=expansion_principal,
            )
        assert "cells:ambiguous_target" in cmp_exc.value.details["integrity_violations"]


def test_round9_ranking_non_string_reason_domain_and_invalid_cell_id(
    sample_site_context_payload,
    sample_cell_profile_payload,
    expansion_principal,
):
    """Non-string readiness_reasons.domain and invalid/empty cell_id must fail validation rather than misrank or crash."""
    from types import SimpleNamespace

    from modules.market_intelligence_api.application.auth import (
        MarketIntelligenceValidationError,
    )
    from modules.market_intelligence_api.application.service import (
        MarketIntelligenceService,
        _domain_is_rankable,
    )
    from modules.market_intelligence_api.domain.models import (
        CandidateCompareRequest,
        CandidateSiteSummary,
    )

    # 1. Direct defense-in-depth check: non-string blocking reason domain never ranks as True.
    fake_candidate = CandidateSiteSummary(
        site_id="site-2500",
        overall_readiness="usable_with_gaps",
        raw_context=SimpleNamespace(  # type: ignore[arg-type]
            coverage=SimpleNamespace(
                domain_coverage={"GEOGRAPHY": "complete"},
                domain_freshness={},
                blocked_domains=[],
                readiness_reasons=[
                    SimpleNamespace(severity="blocking", domain=["RENT"], detail="stale", code="stale")
                ],
            )
        ),
    )
    assert _domain_is_rankable(fake_candidate, "rent") is False

    # 2. End-to-end compare_candidates with readiness_reasons[0].domain=["RENT"] on 2500 site.
    site_3000 = _make_compare_site_payload(
        sample_site_context_payload,
        site_id="site-3000",
        mean_rent=3000.0,
        coverage={
            "overall_readiness": "ready",
            "domain_coverage": {"GEOGRAPHY": "complete", "RENT": "complete"},
            "domain_freshness": {"RENT": "fresh"},
            "has_gaps": False,
            "readiness_reasons": [],
        },
    )
    site_2500_bad_domain = _make_compare_site_payload(
        sample_site_context_payload,
        site_id="site-2500",
        mean_rent=2500.0,
        coverage={
            "overall_readiness": "usable_with_gaps",
            "domain_coverage": {"GEOGRAPHY": "complete"},
            "domain_freshness": {},
            "has_gaps": True,
            "readiness_reasons": [
                {"severity": "blocking", "domain": ["RENT"], "detail": "stale", "code": "stale"}
            ],
        },
    )
    t_reason = InMemoryDataPlatformTransport()
    t_reason.store_document("emgi.site-market-context.v1", "doc-3000", site_3000)
    t_reason.store_document("emgi.site-market-context.v1", "doc-2500", site_2500_bad_domain)
    c_reason = DataPlatformClient(transport=t_reason)
    f_reason = MarketDataFacade(client=c_reason, auth_engine=AuthorizationEngine(), enforce_auth=True)
    s_reason = MarketIntelligenceService(facade=f_reason, enforce_auth=True)

    with pytest.raises(DataPlatformValidationError) as cr_exc:
        c_reason.get_site_market_context("site-2500", period_grain="MONTHLY", period_key="2026-08", tenant_id="tenant-alpha")
    assert "coverage.readiness_reasons.domain:type" in cr_exc.value.details["integrity_violations"]

    with pytest.raises(MarketDataValidationError) as fr_exc:
        f_reason.get_site_market_context("site-2500", period_grain="MONTHLY", period_key="2026-08", tenant_id="tenant-alpha", principal=expansion_principal)
    assert "coverage.readiness_reasons.domain:type" in fr_exc.value.details["integrity_violations"]

    with pytest.raises(MarketIntelligenceValidationError) as cmp_reason_exc:
        s_reason.compare_candidates(
            CandidateCompareRequest(
                site_ids=["site-3000", "site-2500"],
                cell_ids=[],
                period_grain="MONTHLY",
                period_key="2026-08",
                tenant_id="tenant-alpha",
            ),
            principal=expansion_principal,
        )
    assert "coverage.readiness_reasons.domain:type" in cmp_reason_exc.value.details["integrity_violations"]

    # 3. Single-cell query by h3_index with cell_id=[] or cell_id="" fails validation cleanly.
    for bad_cell_id, expected_violation in (([], "cell.cell_id:type"), ("", "cell.cell_id:minLength")):
        cell_doc = copy.deepcopy(sample_cell_profile_payload)
        cell_doc["cells"][0]["cell_id"] = bad_cell_id
        cell_doc["cells"][0]["h3_index"] = "8928308280fffff"
        cell_doc["cells"][0]["rent"]["mean_rent_per_ping"] = 2500.0

        t_cell = InMemoryDataPlatformTransport()
        t_cell.store_document("emgi.site-market-context.v1", "doc-3000", site_3000)
        t_cell.store_document("emgi.market-cell-profile.v1", "mcp-bad-id", cell_doc)
        c_cell = DataPlatformClient(transport=t_cell)
        f_cell = MarketDataFacade(client=c_cell, auth_engine=AuthorizationEngine(), enforce_auth=True)
        s_cell = MarketIntelligenceService(facade=f_cell, enforce_auth=True)

        with pytest.raises(DataPlatformValidationError) as cc_exc:
            c_cell.get_market_cell_profile("8928308280fffff", period_grain="MONTHLY", period_key="2026-08", tenant_id="tenant-alpha")
        assert expected_violation in cc_exc.value.details["integrity_violations"]

        with pytest.raises(MarketDataValidationError) as fc_exc:
            f_cell.get_market_cell_profile("8928308280fffff", period_grain="MONTHLY", period_key="2026-08", tenant_id="tenant-alpha", principal=expansion_principal)
        assert expected_violation in fc_exc.value.details["integrity_violations"]

        with pytest.raises(MarketIntelligenceValidationError) as cmp_cell_exc:
            s_cell.compare_candidates(
                CandidateCompareRequest(
                    site_ids=["site-3000"],
                    cell_ids=["8928308280fffff"],
                    period_grain="MONTHLY",
                    period_key="2026-08",
                    tenant_id="tenant-alpha",
                ),
                principal=expansion_principal,
            )
        assert expected_violation in cmp_cell_exc.value.details["integrity_violations"]


def test_round10_split_doc_withdrawn_listing_cannot_become_active_intake(
    sample_property_observation_payload,
    site_reviewer_principal,
):
    """Split Listing/Property documents must preserve withdrawn status_histories across both query forms."""
    from modules.listing.application.platform_bridge import AssistedListingPlatformBridge

    for withdrawn_status in ("REMOVED", "EXPIRED"):
        doc_a = copy.deepcopy(sample_property_observation_payload)
        doc_a["properties"] = []
        doc_a["knowledge_as_of"] = doc_a["created_at"]
        doc_a["listing_observations"][0]["listing_status"] = "ACTIVE"
        doc_a["listing_observations"][0]["monthly_rent"] = 65000
        doc_a["status_histories"] = [
            {
                "listing_obs_id": "list-obs-001",
                "property_id": "prop-tw-001",
                "current_status": withdrawn_status,
                "days_on_market": 13.0,
                "first_seen_at": "2026-08-01T00:00:00Z",
                "last_seen_at": "2026-08-14T00:00:00Z",
                "transitions": [
                    {
                        "listing_obs_id": "list-obs-001",
                        "property_id": "prop-tw-001",
                        "transition_id": "tr-withdrawn-split-001",
                        "transition_time": "2026-08-14T00:00:00Z",
                        "from_status": "ACTIVE",
                        "to_status": withdrawn_status,
                    }
                ],
            }
        ]
        doc_b = copy.deepcopy(sample_property_observation_payload)
        doc_b["listing_observations"] = []
        assert _raw_schema_errors("emgi.property-observation.v1", doc_a) == []
        assert _raw_schema_errors("emgi.property-observation.v1", doc_b) == []

        t = InMemoryDataPlatformTransport()
        t.store_document("emgi.property-observation.v1", "prop-split-a", doc_a)
        t.store_document("emgi.property-observation.v1", "prop-split-b", doc_b)
        facade = MarketDataFacade(transport=t, enforce_auth=True)
        bridge = AssistedListingPlatformBridge(facade=facade)

        direct_obs = facade.get_listing_observation(
            "list-obs-001",
            tenant_id="tenant-alpha",
            principal=site_reviewer_principal,
        )
        assert direct_obs.listing_status.value == withdrawn_status

        for query_kwargs in (
            {"listing_id": "list-obs-001"},
            {"listing_id": "list-obs-001", "property_id": "prop-tw-001"},
        ):
            enrichment = bridge.reconcile_observation_for_listing(
                **query_kwargs,
                tenant_id="tenant-alpha",
                principal=site_reviewer_principal,
            )
            assert enrichment is not None
            assert enrichment.property_entity is not None
            assert enrichment.property_entity.property_id == "prop-tw-001"
            assert enrichment.status_history is not None
            assert enrichment.status_history.current_status.value == withdrawn_status
            assert enrichment.listing_observation is not None
            assert enrichment.listing_observation.listing_status.value == withdrawn_status
            assert enrichment.is_evidentiary is False
            with pytest.raises(MarketDataValidationError) as exc:
                bridge.create_evidentiary_intake_payload(
                    enrichment.listing_observation,
                    property_entity=enrichment.property_entity,
                    status_history=enrichment.status_history,
                    tenant_id="tenant-alpha",
                )
            assert "listing_status:withdrawn_or_inactive" in exc.value.details["integrity_violations"]

    # Positive control: split documents without withdrawn history remain evidentiary across both lookups.
    ok_a = copy.deepcopy(sample_property_observation_payload)
    ok_a["properties"] = []
    ok_a["knowledge_as_of"] = ok_a["created_at"]
    ok_a["listing_observations"][0]["listing_status"] = "ACTIVE"
    ok_a["listing_observations"][0]["monthly_rent"] = 65000
    ok_b = copy.deepcopy(sample_property_observation_payload)
    ok_b["listing_observations"] = []
    assert _raw_schema_errors("emgi.property-observation.v1", ok_a) == []
    assert _raw_schema_errors("emgi.property-observation.v1", ok_b) == []

    ok_t = InMemoryDataPlatformTransport()
    ok_t.store_document("emgi.property-observation.v1", "prop-ok-a", ok_a)
    ok_t.store_document("emgi.property-observation.v1", "prop-ok-b", ok_b)
    ok_bridge = AssistedListingPlatformBridge(facade=MarketDataFacade(transport=ok_t, enforce_auth=True))
    for query_kwargs in (
        {"listing_id": "list-obs-001"},
        {"listing_id": "list-obs-001", "property_id": "prop-tw-001"},
    ):
        enrichment = ok_bridge.reconcile_observation_for_listing(
            **query_kwargs,
            tenant_id="tenant-alpha",
            principal=site_reviewer_principal,
        )
        assert enrichment is not None
        assert enrichment.is_evidentiary is True
        assert enrichment.property_entity is not None
        intake = ok_bridge.create_evidentiary_intake_payload(
            enrichment.listing_observation,
            property_entity=enrichment.property_entity,
            status_history=enrichment.status_history,
            tenant_id="tenant-alpha",
        )
        assert intake["listing_status"] == "active"
        assert intake["rent_amount"] == 65000.0


def test_round10_conflicting_component_manifest_digest_and_cell_blocked_domains_rejected(
    sample_site_context_payload,
    sample_cell_profile_payload,
    expansion_principal,
):
    """Conflicting component_manifest_refs digests and extra MarketCellCoverage.blocked_domains must fail closed."""
    from modules.market_intelligence_api.application.auth import (
        MarketIntelligenceValidationError,
    )
    from modules.market_intelligence_api.application.service import MarketIntelligenceService
    from modules.market_intelligence_api.domain.models import CandidateCompareRequest

    complete_cov = {
        "overall_readiness": "ready",
        "domain_coverage": {"GEOGRAPHY": "complete", "RENT": "complete"},
        "domain_freshness": {"RENT": "fresh"},
        "has_gaps": False,
        "readiness_reasons": [],
    }
    site_3000 = _make_compare_site_payload(
        sample_site_context_payload,
        site_id="site-3000",
        mean_rent=3000.0,
        coverage=dict(complete_cov),
    )

    def _make_site_2500(ctx_sha: str) -> dict[str, Any]:
        payload = _make_compare_site_payload(
            sample_site_context_payload,
            site_id="site-2500",
            mean_rent=2500.0,
            coverage=dict(complete_cov),
        )
        ref_base = {
            "component_id": "rent-001",
            "component_kind": "RENT",
            "contract_id": "emgi.rent.v1",
            "source_manifest_id": "source-rent-001",
            "storage_uri": "file:///synthetic/rent-001",
            "sha256": "a" * 64,
        }
        payload["component_manifest_refs"] = [dict(ref_base)]
        payload["contexts"][0]["component_manifest_refs"] = [
            {**ref_base, "sha256": ctx_sha}
        ]
        assert _raw_schema_errors("emgi.site-market-context.v1", payload) == []
        return payload

    # Positive control: identical sha256 across doc and context succeeds and wins compare.
    ok_transport = InMemoryDataPlatformTransport()
    ok_transport.store_document("emgi.site-market-context.v1", "doc-3000", site_3000)
    ok_transport.store_document("emgi.site-market-context.v1", "doc-2500", _make_site_2500("a" * 64))
    ok_facade = MarketDataFacade(transport=ok_transport, enforce_auth=True)
    ok_svc = MarketIntelligenceService(facade=ok_facade, enforce_auth=True)
    ok_ev = ok_svc.get_site_evidence(
        "site-2500", period_grain="MONTHLY", period_key="2026-08", tenant_id="tenant-alpha", principal=expansion_principal
    )
    assert ok_ev.component_manifest_refs[0]["sha256"] == "a" * 64
    ok_cmp = ok_svc.compare_candidates(
        CandidateCompareRequest(
            site_ids=["site-3000", "site-2500"],
            cell_ids=[],
            period_grain="MONTHLY",
            period_key="2026-08",
            tenant_id="tenant-alpha",
        ),
        principal=expansion_principal,
    )
    assert ok_cmp.best_in_class["rent"] == "site-2500"

    # Negative 1: doc sha256="a"*64 vs context sha256="b"*64 fails closed everywhere.
    bad_transport = InMemoryDataPlatformTransport()
    bad_transport.store_document("emgi.site-market-context.v1", "doc-3000", site_3000)
    bad_transport.store_document("emgi.site-market-context.v1", "doc-2500", _make_site_2500("b" * 64))
    bad_client = DataPlatformClient(transport=bad_transport)
    bad_facade = MarketDataFacade(client=bad_client, enforce_auth=True)
    bad_svc = MarketIntelligenceService(facade=bad_facade, enforce_auth=True)

    with pytest.raises(DataPlatformValidationError) as c_exc:
        bad_client.get_site_market_context("site-2500", period_grain="MONTHLY", period_key="2026-08", tenant_id="tenant-alpha")
    assert "component_manifest_refs.sha256:conflict" in c_exc.value.details["integrity_violations"]
    with pytest.raises(MarketDataValidationError) as f_exc:
        bad_facade.get_site_market_context(
            "site-2500", period_grain="MONTHLY", period_key="2026-08", tenant_id="tenant-alpha", principal=expansion_principal
        )
    assert "component_manifest_refs.sha256:conflict" in f_exc.value.details["integrity_violations"]
    with pytest.raises(MarketIntelligenceValidationError) as ev_exc:
        bad_svc.get_site_evidence(
            "site-2500", period_grain="MONTHLY", period_key="2026-08", tenant_id="tenant-alpha", principal=expansion_principal
        )
    assert "component_manifest_refs.sha256:conflict" in ev_exc.value.details["integrity_violations"]
    with pytest.raises(MarketIntelligenceValidationError) as cmp_exc:
        bad_svc.compare_candidates(
            CandidateCompareRequest(
                site_ids=["site-3000", "site-2500"],
                cell_ids=[],
                period_grain="MONTHLY",
                period_key="2026-08",
                tenant_id="tenant-alpha",
            ),
            principal=expansion_principal,
        )
    assert "component_manifest_refs.sha256:conflict" in cmp_exc.value.details["integrity_violations"]

    # Negative 2: MarketCellCoverage forbids blocked_domains (additionalProperties: false); reject pre-decode.
    cell_ok = copy.deepcopy(sample_cell_profile_payload)
    cell_ok["cells"][0]["cell_id"] = "cell-2500"
    cell_ok["cells"][0]["h3_index"] = "8928308280fffff"
    cell_ok["cells"][0]["rent"]["mean_rent_per_ping"] = 2500.0
    assert _raw_schema_errors("emgi.market-cell-profile.v1", cell_ok) == []

    cell_ok_transport = InMemoryDataPlatformTransport()
    cell_ok_transport.store_document("emgi.site-market-context.v1", "doc-3000", site_3000)
    cell_ok_transport.store_document("emgi.market-cell-profile.v1", "mcp-ok", cell_ok)
    cell_ok_svc = MarketIntelligenceService(
        facade=MarketDataFacade(transport=cell_ok_transport, enforce_auth=True), enforce_auth=True
    )
    cell_ok_cmp = cell_ok_svc.compare_candidates(
        CandidateCompareRequest(
            site_ids=["site-3000"],
            cell_ids=["8928308280fffff"],
            period_grain="MONTHLY",
            period_key="2026-08",
            tenant_id="tenant-alpha",
        ),
        principal=expansion_principal,
    )
    assert cell_ok_cmp.best_in_class["rent"] == "cell-2500"

    cell_blocked = copy.deepcopy(cell_ok)
    cell_blocked["cells"][0]["coverage"]["blocked_domains"] = ["RENT"]
    assert _raw_schema_errors("emgi.market-cell-profile.v1", cell_blocked) != []

    cell_bad_transport = InMemoryDataPlatformTransport()
    cell_bad_transport.store_document("emgi.site-market-context.v1", "doc-3000", site_3000)
    cell_bad_transport.store_document("emgi.market-cell-profile.v1", "mcp-bad", cell_blocked)
    cell_bad_client = DataPlatformClient(transport=cell_bad_transport)
    cell_bad_facade = MarketDataFacade(client=cell_bad_client, enforce_auth=True)
    cell_bad_svc = MarketIntelligenceService(facade=cell_bad_facade, enforce_auth=True)

    with pytest.raises(DataPlatformValidationError) as cc_exc:
        cell_bad_client.get_market_cell_profile(
            "8928308280fffff", period_grain="MONTHLY", period_key="2026-08", tenant_id="tenant-alpha"
        )
    assert "coverage.blocked_domains:additional_property" in cc_exc.value.details["integrity_violations"]
    with pytest.raises(MarketDataValidationError) as fc_exc:
        cell_bad_facade.get_market_cell_profile(
            "8928308280fffff",
            period_grain="MONTHLY",
            period_key="2026-08",
            tenant_id="tenant-alpha",
            principal=expansion_principal,
        )
    assert "coverage.blocked_domains:additional_property" in fc_exc.value.details["integrity_violations"]
    with pytest.raises(MarketIntelligenceValidationError) as cmp_cell_exc:
        cell_bad_svc.compare_candidates(
            CandidateCompareRequest(
                site_ids=["site-3000"],
                cell_ids=["8928308280fffff"],
                period_grain="MONTHLY",
                period_key="2026-08",
                tenant_id="tenant-alpha",
            ),
            principal=expansion_principal,
        )
    assert "coverage.blocked_domains:additional_property" in cmp_cell_exc.value.details["integrity_violations"]


def test_round10_compare_candidates_rejects_ambiguous_duplicate_cell_ids(
    sample_site_context_payload,
    sample_cell_profile_payload,
    expansion_principal,
):
    """Distinct MarketCellProfiles sharing cell_id across different H3 cells must fail comparison."""
    from modules.market_intelligence_api.application.auth import (
        MarketIntelligenceValidationError,
    )
    from modules.market_intelligence_api.application.service import MarketIntelligenceService
    from modules.market_intelligence_api.domain.models import CandidateCompareRequest

    site_3000 = _make_compare_site_payload(
        sample_site_context_payload,
        site_id="site-3000",
        mean_rent=3000.0,
        coverage={
            "overall_readiness": "ready",
            "domain_coverage": {"GEOGRAPHY": "complete", "RENT": "complete"},
            "domain_freshness": {"RENT": "fresh"},
            "has_gaps": False,
            "readiness_reasons": [],
        },
    )

    def _cell_doc(cell_id: str, h3_index: str, rent: float) -> dict[str, Any]:
        doc = copy.deepcopy(sample_cell_profile_payload)
        doc["cells"][0]["cell_id"] = cell_id
        doc["cells"][0]["h3_index"] = h3_index
        doc["cells"][0]["rent"]["mean_rent_per_ping"] = rent
        assert _raw_schema_errors("emgi.market-cell-profile.v1", doc) == []
        return doc

    doc_a = _cell_doc("other-001", "8928308280fffff", 2500.0)
    doc_b_dup = _cell_doc("other-001", "8928308280bffff", 4000.0)

    t = InMemoryDataPlatformTransport()
    t.store_document("emgi.site-market-context.v1", "doc-3000", site_3000)
    t.store_document("emgi.market-cell-profile.v1", "mcp-a", doc_a)
    t.store_document("emgi.market-cell-profile.v1", "mcp-b", doc_b_dup)
    svc = MarketIntelligenceService(facade=MarketDataFacade(transport=t, enforce_auth=True), enforce_auth=True)

    for ordered_h3 in (
        ["8928308280fffff", "8928308280bffff"],
        ["8928308280bffff", "8928308280fffff"],
    ):
        with pytest.raises(MarketIntelligenceValidationError) as exc:
            svc.compare_candidates(
                CandidateCompareRequest(
                    site_ids=["site-3000"],
                    cell_ids=ordered_h3,
                    period_grain="MONTHLY",
                    period_key="2026-08",
                    tenant_id="tenant-alpha",
                ),
                principal=expansion_principal,
            )
        assert "candidates:ambiguous_target" in exc.value.details["integrity_violations"]

    # Positive control: distinct cell_ids produce order-independent results.
    doc_b_ok = _cell_doc("other-002", "8928308280bffff", 4000.0)
    ok_t = InMemoryDataPlatformTransport()
    ok_t.store_document("emgi.site-market-context.v1", "doc-3000", site_3000)
    ok_t.store_document("emgi.market-cell-profile.v1", "mcp-a", doc_a)
    ok_t.store_document("emgi.market-cell-profile.v1", "mcp-b", doc_b_ok)
    ok_svc = MarketIntelligenceService(
        facade=MarketDataFacade(transport=ok_t, enforce_auth=True), enforce_auth=True
    )
    for ordered_h3 in (
        ["8928308280fffff", "8928308280bffff"],
        ["8928308280bffff", "8928308280fffff"],
    ):
        res = ok_svc.compare_candidates(
            CandidateCompareRequest(
                site_ids=["site-3000"],
                cell_ids=ordered_h3,
                period_grain="MONTHLY",
                period_key="2026-08",
                tenant_id="tenant-alpha",
            ),
            principal=expansion_principal,
        )
        assert res.best_in_class["rent"] == "other-001"
        assert res.domain_comparisons["rent"].values_by_candidate == {
            "site-3000": 3000.0,
            "other-001": 2500.0,
            "other-002": 4000.0,
        }


def test_round11_joint_property_listing_query_rejects_withdrawn_split_ambiguity(
    sample_property_observation_payload,
    site_reviewer_principal,
):
    """Joint property_id + listing_id lookup must preserve ambiguity and withdrawn history checks."""
    from modules.listing.application.platform_bridge import AssistedListingPlatformBridge

    for withdrawn_status in ("REMOVED", "EXPIRED"):
        doc_a = copy.deepcopy(sample_property_observation_payload)
        doc_a["properties"] = []
        doc_a["knowledge_as_of"] = doc_a["created_at"]
        doc_a["listing_observations"][0]["listing_status"] = "ACTIVE"
        doc_a["listing_observations"][0]["monthly_rent"] = 65000
        doc_a["status_histories"] = [
            {
                "listing_obs_id": "list-obs-001",
                "property_id": "prop-tw-001",
                "current_status": withdrawn_status,
                "days_on_market": 13.0,
                "first_seen_at": "2026-08-01T00:00:00Z",
                "last_seen_at": "2026-08-14T00:00:00Z",
                "transitions": [
                    {
                        "listing_obs_id": "list-obs-001",
                        "property_id": "prop-tw-001",
                        "transition_id": "tr-withdrawn-r11-001",
                        "transition_time": "2026-08-14T00:00:00Z",
                        "from_status": "ACTIVE",
                        "to_status": withdrawn_status,
                    }
                ],
            }
        ]
        doc_b = copy.deepcopy(sample_property_observation_payload)
        assert _raw_schema_errors("emgi.property-observation.v1", doc_a) == []
        assert _raw_schema_errors("emgi.property-observation.v1", doc_b) == []

        t = InMemoryDataPlatformTransport()
        t.store_document("emgi.property-observation.v1", "prop-r11-a", doc_a)
        t.store_document("emgi.property-observation.v1", "prop-r11-b", doc_b)
        engine = AuthorizationEngine()
        facade = MarketDataFacade(transport=t, auth_engine=engine, enforce_auth=True)
        bridge = AssistedListingPlatformBridge(facade=facade)

        with pytest.raises(MarketDataValidationError) as doc_exc:
            facade.get_property_observation_document(
                property_id="prop-tw-001",
                listing_id="list-obs-001",
                tenant_id="tenant-alpha",
                principal=site_reviewer_principal,
            )
        assert "listing_observations:ambiguous_target" in doc_exc.value.details["integrity_violations"]

        for query_kwargs in (
            {"listing_id": "list-obs-001"},
            {"listing_id": "list-obs-001", "property_id": "prop-tw-001"},
        ):
            with pytest.raises(MarketDataValidationError) as bridge_exc:
                bridge.reconcile_observation_for_listing(
                    **query_kwargs,
                    tenant_id="tenant-alpha",
                    principal=site_reviewer_principal,
                )
            assert (
                "listing_observations:ambiguous_target"
                in bridge_exc.value.details["integrity_violations"]
            )
        assert [ev for ev in engine.audit_log.list_events() if ev.outcome == "allow"] == []

    # Positive control: cleanly split Doc A (listing only) + Doc B (property only) succeeds across both lookups.
    ok_a = copy.deepcopy(sample_property_observation_payload)
    ok_a["properties"] = []
    ok_a["knowledge_as_of"] = ok_a["created_at"]
    ok_a["listing_observations"][0]["listing_status"] = "ACTIVE"
    ok_a["listing_observations"][0]["monthly_rent"] = 65000
    ok_b = copy.deepcopy(sample_property_observation_payload)
    ok_b["listing_observations"] = []
    assert _raw_schema_errors("emgi.property-observation.v1", ok_a) == []
    assert _raw_schema_errors("emgi.property-observation.v1", ok_b) == []

    ok_t = InMemoryDataPlatformTransport()
    ok_t.store_document("emgi.property-observation.v1", "prop-r11-ok-a", ok_a)
    ok_t.store_document("emgi.property-observation.v1", "prop-r11-ok-b", ok_b)
    ok_bridge = AssistedListingPlatformBridge(
        facade=MarketDataFacade(transport=ok_t, enforce_auth=True)
    )
    for query_kwargs in (
        {"listing_id": "list-obs-001"},
        {"listing_id": "list-obs-001", "property_id": "prop-tw-001"},
    ):
        enrichment = ok_bridge.reconcile_observation_for_listing(
            **query_kwargs,
            tenant_id="tenant-alpha",
            principal=site_reviewer_principal,
        )
        assert enrichment is not None
        assert enrichment.is_evidentiary is True
        intake = ok_bridge.create_evidentiary_intake_payload(
            enrichment.listing_observation,
            property_entity=enrichment.property_entity,
            status_history=enrichment.status_history,
            tenant_id="tenant-alpha",
        )
        assert intake["listing_status"] == "active"
        assert intake["rent_amount"] == 65000.0


def test_round11_split_doc_future_status_history_cannot_override_cutoff_withdrawal(
    sample_property_observation_payload,
    site_reviewer_principal,
):
    """Split property doc status_histories and transitions must obey observation cutoffs."""
    from modules.listing.application.platform_bridge import AssistedListingPlatformBridge

    doc_a = copy.deepcopy(sample_property_observation_payload)
    doc_a["properties"] = []
    doc_a["knowledge_as_of"] = doc_a["created_at"]
    doc_a["listing_observations"][0]["listing_status"] = "ACTIVE"
    doc_a["listing_observations"][0]["monthly_rent"] = 65000
    doc_a["status_histories"] = []

    doc_b_future = copy.deepcopy(sample_property_observation_payload)
    doc_b_future["listing_observations"] = []
    doc_b_future["created_at"] = "2026-08-15T00:00:00Z"
    doc_b_future["properties"][0]["updated_at"] = "2026-08-14T00:00:00Z"
    doc_b_future["status_histories"] = [
        {
            "listing_obs_id": "list-obs-001",
            "property_id": "prop-tw-001",
            "current_status": "ACTIVE",
            "days_on_market": 14.0,
            "first_seen_at": "2026-08-01T00:00:00Z",
            "last_seen_at": "2026-08-15T00:00:00Z",
            "transitions": [
                {
                    "listing_obs_id": "list-obs-001",
                    "property_id": "prop-tw-001",
                    "transition_id": "tr-r11-removed",
                    "transition_time": "2026-08-14T00:00:00Z",
                    "from_status": "ACTIVE",
                    "to_status": "REMOVED",
                },
                {
                    "listing_obs_id": "list-obs-001",
                    "property_id": "prop-tw-001",
                    "transition_id": "tr-r11-relisted",
                    "transition_time": "2026-08-15T00:00:00Z",
                    "from_status": "REMOVED",
                    "to_status": "ACTIVE",
                },
            ],
        }
    ]
    assert _raw_schema_errors("emgi.property-observation.v1", doc_a) == []
    assert _raw_schema_errors("emgi.property-observation.v1", doc_b_future) == []

    for query_kwargs in (
        {"listing_id": "list-obs-001"},
        {"listing_id": "list-obs-001", "property_id": "prop-tw-001"},
    ):
        t = InMemoryDataPlatformTransport()
        t.store_document("emgi.property-observation.v1", "prop-fut-a", doc_a)
        t.store_document("emgi.property-observation.v1", "prop-fut-b", doc_b_future)
        engine = AuthorizationEngine()
        bridge = AssistedListingPlatformBridge(
            facade=MarketDataFacade(transport=t, auth_engine=engine, enforce_auth=True)
        )
        with pytest.raises(MarketDataValidationError) as exc:
            bridge.reconcile_observation_for_listing(
                **query_kwargs,
                tenant_id="tenant-alpha",
                principal=site_reviewer_principal,
            )
        violations = exc.value.details["integrity_violations"]
        assert "status_histories.last_seen_at:after_created_at" in violations
        assert "status_histories.last_seen_at:after_knowledge_as_of" in violations
        assert "status_histories.transitions.transition_time:after_created_at" in violations
        assert "status_histories.transitions.transition_time:after_knowledge_as_of" in violations
        assert [ev.outcome for ev in engine.audit_log.list_events()] == []

    # Control 1: 8/14 withdrawn history placed on Doc B is rejected from active intake.
    doc_b_withdrawn = copy.deepcopy(sample_property_observation_payload)
    doc_b_withdrawn["listing_observations"] = []
    doc_b_withdrawn["status_histories"] = [
        {
            "listing_obs_id": "list-obs-001",
            "property_id": "prop-tw-001",
            "current_status": "REMOVED",
            "days_on_market": 13.0,
            "first_seen_at": "2026-08-01T00:00:00Z",
            "last_seen_at": "2026-08-14T00:00:00Z",
            "transitions": [
                {
                    "listing_obs_id": "list-obs-001",
                    "property_id": "prop-tw-001",
                    "transition_id": "tr-r11-removed-814",
                    "transition_time": "2026-08-14T00:00:00Z",
                    "from_status": "ACTIVE",
                    "to_status": "REMOVED",
                }
            ],
        }
    ]
    assert _raw_schema_errors("emgi.property-observation.v1", doc_b_withdrawn) == []
    w_t = InMemoryDataPlatformTransport()
    w_t.store_document("emgi.property-observation.v1", "prop-w-a", doc_a)
    w_t.store_document("emgi.property-observation.v1", "prop-w-b", doc_b_withdrawn)
    w_bridge = AssistedListingPlatformBridge(
        facade=MarketDataFacade(transport=w_t, enforce_auth=True)
    )
    for query_kwargs in (
        {"listing_id": "list-obs-001"},
        {"listing_id": "list-obs-001", "property_id": "prop-tw-001"},
    ):
        enrichment = w_bridge.reconcile_observation_for_listing(
            **query_kwargs,
            tenant_id="tenant-alpha",
            principal=site_reviewer_principal,
        )
        assert enrichment is not None
        assert enrichment.is_evidentiary is False
        with pytest.raises(MarketDataValidationError) as w_exc:
            w_bridge.create_evidentiary_intake_payload(
                enrichment.listing_observation,
                property_entity=enrichment.property_entity,
                status_history=enrichment.status_history,
                tenant_id="tenant-alpha",
            )
        assert "listing_status:withdrawn_or_inactive" in w_exc.value.details["integrity_violations"]

    # Control 2: 8/14 active history on Doc B succeeds across both query forms.
    doc_b_active = copy.deepcopy(sample_property_observation_payload)
    doc_b_active["listing_observations"] = []
    doc_b_active["status_histories"] = [
        {
            "listing_obs_id": "list-obs-001",
            "property_id": "prop-tw-001",
            "current_status": "ACTIVE",
            "days_on_market": 13.0,
            "first_seen_at": "2026-08-01T00:00:00Z",
            "last_seen_at": "2026-08-14T00:00:00Z",
            "transitions": [],
        }
    ]
    assert _raw_schema_errors("emgi.property-observation.v1", doc_b_active) == []
    a_t = InMemoryDataPlatformTransport()
    a_t.store_document("emgi.property-observation.v1", "prop-a-a", doc_a)
    a_t.store_document("emgi.property-observation.v1", "prop-a-b", doc_b_active)
    a_bridge = AssistedListingPlatformBridge(
        facade=MarketDataFacade(transport=a_t, enforce_auth=True)
    )
    for query_kwargs in (
        {"listing_id": "list-obs-001"},
        {"listing_id": "list-obs-001", "property_id": "prop-tw-001"},
    ):
        enrichment = a_bridge.reconcile_observation_for_listing(
            **query_kwargs,
            tenant_id="tenant-alpha",
            principal=site_reviewer_principal,
        )
        assert enrichment is not None
        assert enrichment.is_evidentiary is True
        intake = a_bridge.create_evidentiary_intake_payload(
            enrichment.listing_observation,
            property_entity=enrichment.property_entity,
            status_history=enrichment.status_history,
            tenant_id="tenant-alpha",
        )
        assert intake["listing_status"] == "active"
        assert intake["rent_amount"] == 65000.0


# ===========================================================================
# Round 12: one listing resolved across every related published document
# ===========================================================================

_PROP_OBS = "emgi.property-observation.v1"
_IDENTITY_QUERIES = (
    {"listing_id": "list-obs-001"},
    {"property_id": "prop-tw-001"},
    {"listing_id": "list-obs-001", "property_id": "prop-tw-001"},
)


def _round12_history(status: str, *, at: str = "2026-08-14T00:00:00Z") -> dict[str, Any]:
    return {
        "listing_obs_id": "list-obs-001",
        "property_id": "prop-tw-001",
        "current_status": status,
        "days_on_market": 13.0,
        "first_seen_at": "2026-08-01T00:00:00Z",
        "last_seen_at": at,
        "transitions": [
            {
                "listing_obs_id": "list-obs-001",
                "property_id": "prop-tw-001",
                "transition_id": "tr-r12-001",
                "transition_time": at,
                "from_status": "ACTIVE",
                "to_status": status,
            }
        ],
    }


def _round12_doc(base: dict[str, Any], *sections: str, history: Any = None) -> dict[str, Any]:
    """Copy ``base`` keeping only the named sections of evidence."""
    doc = copy.deepcopy(base)
    for section in ("properties", "listing_observations"):
        if section not in sections:
            doc[section] = []
    doc["status_histories"] = [history] if history is not None else []
    assert _raw_schema_errors(_PROP_OBS, doc) == []
    return doc


def _round12_stack(docs, *, transport=None, records=(), enforce_auth=True):
    from modules.listing.application.platform_bridge import AssistedListingPlatformBridge

    transport = transport or InMemoryDataPlatformTransport()
    for idx, doc in enumerate(docs):
        transport.store_document(_PROP_OBS, f"prop-r12-{idx}", doc)
    for doc in records:
        transport.store_record(_PROP_OBS, doc)
    engine = AuthorizationEngine()
    facade = MarketDataFacade(transport=transport, auth_engine=engine, enforce_auth=enforce_auth)
    return facade, AssistedListingPlatformBridge(facade=facade), engine


def _round12_intake(bridge, enrichment):
    return bridge.create_evidentiary_intake_payload(
        enrichment.listing_observation,
        property_entity=enrichment.property_entity,
        status_history=enrichment.status_history,
        tenant_id="tenant-alpha",
    )


@pytest.mark.parametrize("withdrawn_status", ["REMOVED", "EXPIRED"])
@pytest.mark.parametrize("reverse", [False, True])
def test_round12_every_identity_query_rejects_the_same_split_ambiguity(
    sample_property_observation_payload, site_reviewer_principal, withdrawn_status, reverse
):
    """A property_id-only query must not skip a document that omits ``properties``."""
    doc_a = _round12_doc(
        sample_property_observation_payload,
        "listing_observations",
        history=_round12_history(withdrawn_status),
    )
    doc_a["knowledge_as_of"] = doc_a["created_at"]
    doc_b = _round12_doc(
        sample_property_observation_payload, "properties", "listing_observations"
    )
    docs = [doc_b, doc_a] if reverse else [doc_a, doc_b]
    facade, bridge, engine = _round12_stack(docs)
    scope = {"tenant_id": "tenant-alpha", "principal": site_reviewer_principal}

    reads = [lambda: facade.get_listing_observation("list-obs-001", **scope)]
    for query in _IDENTITY_QUERIES:
        reads.append(lambda q=query: bridge.reconcile_observation_for_listing(**q, **scope))
        reads.append(lambda q=query: facade.get_property_observation_document(**q, **scope))
    for read in reads:
        with pytest.raises(MarketDataValidationError) as exc:
            read()
        assert (
            "listing_observations:ambiguous_target" in exc.value.details["integrity_violations"]
        )
    assert engine.audit_log.list_events() == []

    # The same ambiguity holds when Doc A was published as a record.
    _, record_bridge, _ = _round12_stack([doc_b], records=[doc_a])
    with pytest.raises(MarketDataValidationError):
        record_bridge.reconcile_observation_for_listing(property_id="prop-tw-001", **scope)

    # Doc B alone is a valid single document.
    _, ok_bridge, ok_engine = _round12_stack([doc_b])
    for query in _IDENTITY_QUERIES:
        enrichment = ok_bridge.reconcile_observation_for_listing(**query, **scope)
        assert enrichment.is_evidentiary is True
        assert _round12_intake(ok_bridge, enrichment)["rent_amount"] == 65000.0
    assert [ev.outcome for ev in ok_engine.audit_log.list_events()] == ["allow"] * 3


@pytest.mark.parametrize("withdrawn_status", ["REMOVED", "EXPIRED"])
@pytest.mark.parametrize("reverse", [False, True])
@pytest.mark.parametrize("property_home", ["observation", "history", "own"])
def test_round12_withdrawal_in_any_related_document_blocks_active_evidence(
    sample_property_observation_payload,
    site_reviewer_principal,
    withdrawn_status,
    reverse,
    property_home,
):
    """Where the property is published must not decide whether a withdrawal is seen."""
    base = sample_property_observation_payload

    def split(history):
        docs = [
            _round12_doc(
                base,
                "listing_observations",
                *(["properties"] if property_home == "observation" else []),
            ),
            _round12_doc(
                base, *(["properties"] if property_home == "history" else []), history=history
            ),
        ]
        if property_home == "own":
            docs.append(_round12_doc(base, "properties"))
        return list(reversed(docs)) if reverse else docs

    scope = {"tenant_id": "tenant-alpha", "principal": site_reviewer_principal}
    facade, bridge, _ = _round12_stack(split(_round12_history(withdrawn_status)))

    direct = facade.get_listing_observation("list-obs-001", **scope)
    assert direct.listing_status.value == withdrawn_status
    with pytest.raises(MarketDataValidationError) as direct_exc:
        bridge.create_evidentiary_intake_payload(direct, tenant_id="tenant-alpha")
    assert direct_exc.value.details["integrity_violations"] == [
        "listing_status:withdrawn_or_inactive"
    ]
    assert (
        facade.client.get_listing_observation(
            "list-obs-001", tenant_id="tenant-alpha"
        ).listing_status.value
        == withdrawn_status
    )
    for query in _IDENTITY_QUERIES:
        enrichment = bridge.reconcile_observation_for_listing(**query, **scope)
        assert enrichment.is_evidentiary is False
        assert enrichment.property_entity.property_id == "prop-tw-001"
        assert enrichment.status_history.current_status.value == withdrawn_status
        with pytest.raises(MarketDataValidationError):
            _round12_intake(bridge, enrichment)
    # The observation document itself would still read ACTIVE, so it is refused.
    with pytest.raises(MarketDataValidationError) as doc_exc:
        facade.get_property_observation_document(listing_id="list-obs-001", **scope)
    assert doc_exc.value.details["integrity_violations"] == [
        "listing_status:withdrawn_in_related_document"
    ]

    # Control: the same split with an ACTIVE history stays usable on every path.
    active_docs = split(_round12_history("ACTIVE"))
    facade, bridge, engine = _round12_stack(active_docs)
    assert facade.get_listing_observation("list-obs-001", **scope).listing_status.value == "ACTIVE"
    assert facade.get_property_observation_document(
        listing_id="list-obs-001", **scope
    ).listing_observations
    # One allow per contributing document, plus one for the document read itself.
    assert [ev.outcome for ev in engine.audit_log.list_events()] == ["allow"] * (
        len(active_docs) + 1
    )
    for query in _IDENTITY_QUERIES:
        enrichment = bridge.reconcile_observation_for_listing(**query, **scope)
        assert enrichment.is_evidentiary is True
        payload = _round12_intake(bridge, enrichment)
        assert (payload["listing_status"], payload["rent_amount"]) == ("active", 65000.0)
        assert payload["address_raw"] == "No. 1, Sec. 5, Xinyi Rd."


def test_round12_related_documents_keep_version_time_and_identity_checks(
    sample_property_observation_payload, site_reviewer_principal
):
    """Each related document is validated on its own and against the observation's cutoff."""
    base = sample_property_observation_payload
    doc_a = _round12_doc(base, "listing_observations", "properties")

    future = _round12_doc(base, history=_round12_history("ACTIVE"))
    future["created_at"] = "2026-08-15T00:00:00Z"
    future["status_histories"] = [_round12_history("ACTIVE", at="2026-08-15T00:00:00Z")]
    late_knowledge = _round12_doc(base, history=_round12_history("ACTIVE"))
    late_knowledge["created_at"] = late_knowledge["knowledge_as_of"] = "2026-08-15T00:00:00Z"
    other_property = _round12_doc(base, history=_round12_history("ACTIVE"))
    other_property["status_histories"][0]["property_id"] = "prop-other"
    other_property["status_histories"][0]["transitions"] = []
    moved = _round12_doc(base, "properties", history=_round12_history("ACTIVE"))
    moved["properties"][0]["normalized_address"] = "No. 2, Conflicting Rd."
    for doc in (future, late_knowledge, other_property, moved):
        assert _raw_schema_errors(_PROP_OBS, doc) == []
    wrong_contract = _round12_doc(base, history=_round12_history("ACTIVE"))
    wrong_contract["contract_id"] = "emgi.property-observation.v2"

    scope = {"tenant_id": "tenant-alpha", "principal": site_reviewer_principal}
    for related, expected in (
        (future, "status_histories.last_seen_at:after_created_at"),
        (late_knowledge, "knowledge_as_of:after_created_at"),
        (other_property, "status_histories.property_id:mismatch"),
        (moved, "properties:ambiguous_target"),
        (wrong_contract, None),
    ):
        facade, bridge, engine = _round12_stack([doc_a, related])
        reads = [lambda f=facade: f.get_listing_observation("list-obs-001", **scope)]
        reads += [
            lambda b=bridge, q=query: b.reconcile_observation_for_listing(**q, **scope)
            for query in _IDENTITY_QUERIES
        ]
        for read in reads:
            with pytest.raises(MarketDataValidationError) as exc:
                read()
            if expected is not None:
                assert expected in exc.value.details["integrity_violations"]
            else:
                assert exc.value.details["version_envelope_violations"]
        assert engine.audit_log.list_events() == []


def test_round12_related_documents_stay_inside_the_tenant(
    sample_property_observation_payload, site_reviewer_principal
):
    """Another tenant's history neither withdraws nor supports this tenant's listing."""
    base = sample_property_observation_payload
    doc_a = _round12_doc(base, "listing_observations", "properties")
    foreign = _round12_doc(base, history=_round12_history("REMOVED"))
    foreign["metadata"] = {"tenant_id": "tenant-beta"}
    unowned = _round12_doc(base, history=_round12_history("REMOVED"))
    unowned["metadata"] = {}
    scope = {"tenant_id": "tenant-alpha", "principal": site_reviewer_principal}

    facade, bridge, _ = _round12_stack([doc_a, foreign])
    assert facade.get_listing_observation("list-obs-001", **scope).listing_status.value == "ACTIVE"
    for query in _IDENTITY_QUERIES:
        assert bridge.reconcile_observation_for_listing(**query, **scope).status_history is None
    # Unauthenticated local replay without a tenant must not mix the two either.
    unscoped, _, _ = _round12_stack([doc_a, foreign], enforce_auth=False)
    assert unscoped.get_listing_observation("list-obs-001").listing_status.value == "ACTIVE"

    class FilterIgnoringTransport(InMemoryDataPlatformTransport):
        def query_records(self, contract_id, *, filter_params=None):
            return list(self._documents.get(contract_id, {}).values())

    for related, transport, code in (
        (foreign, FilterIgnoringTransport(), "cross_tenant_access_denied"),
        (unowned, InMemoryDataPlatformTransport(), "missing_tenant"),
    ):
        facade, bridge, engine = _round12_stack([doc_a, related], transport=transport)
        for read in (
            lambda f=facade: f.get_listing_observation("list-obs-001", **scope),
            lambda b=bridge: b.reconcile_observation_for_listing(
                property_id="prop-tw-001", **scope
            ),
        ):
            with pytest.raises(MarketDataAuthorizationError) as exc:
                read()
            assert exc.value.code == code
        assert {ev.outcome for ev in engine.audit_log.list_events()} == {"deny"}


def test_round12_property_query_attributes_only_a_unique_listing(
    sample_property_observation_payload, site_reviewer_principal
):
    """Two different listings at one property are not ambiguous, but neither is *the* listing."""
    base = sample_property_observation_payload
    doc_a = _round12_doc(base, "listing_observations", "properties")
    doc_b = _round12_doc(base, "listing_observations")
    doc_b["listing_observations"][0]["listing_obs_id"] = "list-obs-002"
    doc_b["listing_observations"][0]["monthly_rent"] = 88000
    scope = {"tenant_id": "tenant-alpha", "principal": site_reviewer_principal}

    _, bridge, _ = _round12_stack([doc_a, doc_b])
    by_property = bridge.reconcile_observation_for_listing(property_id="prop-tw-001", **scope)
    assert by_property.property_entity.property_id == "prop-tw-001"
    assert by_property.listing_observation is None
    for listing_id, rent in (("list-obs-001", 65000), ("list-obs-002", 88000)):
        enrichment = bridge.reconcile_observation_for_listing(
            listing_id=listing_id, property_id="prop-tw-001", **scope
        )
        assert enrichment.listing_observation.monthly_rent == rent
        assert enrichment.property_entity.property_id == "prop-tw-001"
    assert (
        bridge.reconcile_observation_for_listing(
            listing_id="list-obs-001", property_id="prop-other", **scope
        )
        is None
    )


def test_round12_transport_without_related_listing_fails_closed(
    sample_property_observation_payload, site_reviewer_principal
):
    """If related documents cannot be enumerated, absence of a withdrawal is unproven."""

    class SingleDocumentTransport(InMemoryDataPlatformTransport):
        def query_records(self, contract_id, *, filter_params=None):
            return []

    facade, bridge, engine = _round12_stack(
        [sample_property_observation_payload], transport=SingleDocumentTransport()
    )
    scope = {"tenant_id": "tenant-alpha", "principal": site_reviewer_principal}
    for read in (
        lambda: facade.get_listing_observation("list-obs-001", **scope),
        lambda: bridge.reconcile_observation_for_listing(property_id="prop-tw-001", **scope),
    ):
        with pytest.raises(MarketDataValidationError) as exc:
            read()
        assert exc.value.details["integrity_violations"] == [
            "document:related_documents_unavailable"
        ]
    assert engine.audit_log.list_events() == []


# ===========================================================================
# Round 13: conflicts are judged on the queried identity, wherever published
# ===========================================================================

_STORAGE_LAYOUTS = (
    lambda a, b: {"docs": [a, b]},
    lambda a, b: {"docs": [b, a]},
    lambda a, b: {"docs": [a], "records": [b]},
    lambda a, b: {"docs": [b], "records": [a]},
    lambda a, b: {"docs": [], "records": [a, b]},
)


def _assert_listing_refused(read, expected):
    with pytest.raises(MarketDataValidationError) as exc:
        read()
    assert expected in exc.value.details["integrity_violations"]


@pytest.mark.parametrize("layout", _STORAGE_LAYOUTS)
def test_round13_shared_source_listing_id_is_ambiguous_in_every_storage_layout(
    sample_property_observation_payload, site_reviewer_principal, layout
):
    base = copy.deepcopy(sample_property_observation_payload)
    base["listing_observations"][0]["source_listing_id"] = "source-001"
    doc_a = _round12_doc(base, "properties", "listing_observations")
    doc_b = copy.deepcopy(doc_a)
    doc_b["listing_observations"][0].update(
        {"listing_obs_id": "list-obs-002", "listing_status": "REMOVED"}
    )
    assert _raw_schema_errors(_PROP_OBS, doc_b) == []
    scope = {"tenant_id": "tenant-alpha", "principal": site_reviewer_principal}

    facade, bridge, engine = _round12_stack(**layout(doc_a, doc_b))
    for read in (
        lambda: bridge.reconcile_observation_for_listing(source_listing_id="source-001", **scope),
        lambda: bridge.reconcile_observation_for_listing(listing_id="source-001", **scope),
        lambda: facade.get_listing_observation("source-001", **scope),
        lambda: facade.get_property_observation_document(listing_id="source-001", **scope),
    ):
        _assert_listing_refused(read, "listing_observations:ambiguous_target")
    assert engine.audit_log.list_events() == []

    # Naming the observation itself stays unambiguous.
    active = bridge.reconcile_observation_for_listing(listing_id="list-obs-001", **scope)
    assert _round12_intake(bridge, active)["rent_amount"] == 65000.0
    removed = bridge.reconcile_observation_for_listing(listing_id="list-obs-002", **scope)
    assert removed.is_evidentiary is False

    # Alone, the source listing ID identifies doc A.
    _, alone, _ = _round12_stack([], records=[doc_a])
    enrichment = alone.reconcile_observation_for_listing(source_listing_id="source-001", **scope)
    assert _round12_intake(alone, enrichment)["listing_status"] == "active"


def test_round13_source_listing_conflict_is_found_behind_a_first_match_transport(
    sample_property_observation_payload, site_reviewer_principal
):
    """The client checks the queried identity itself; a transport may return one match."""

    class FirstMatchTransport(InMemoryDataPlatformTransport):
        def fetch_document(self, contract_id, *, document_id=None, params=None):
            return next(iter(self._documents[contract_id].values()))

    base = copy.deepcopy(sample_property_observation_payload)
    base["listing_observations"][0]["source_listing_id"] = "source-001"
    doc_a = _round12_doc(base, "properties", "listing_observations")
    doc_b = copy.deepcopy(doc_a)
    doc_b["listing_observations"][0]["listing_obs_id"] = "list-obs-002"
    _, bridge, _ = _round12_stack([doc_a, doc_b], transport=FirstMatchTransport())
    for query in ({"source_listing_id": "source-001"}, {"listing_id": "source-001"}):
        _assert_listing_refused(
            lambda q=query: bridge.reconcile_observation_for_listing(
                **q, tenant_id="tenant-alpha", principal=site_reviewer_principal
            ),
            "listing_observations:ambiguous_target",
        )


@pytest.mark.parametrize("with_history", [True, False])
@pytest.mark.parametrize("layout", _STORAGE_LAYOUTS)
def test_round13_property_conflict_does_not_depend_on_listing_history(
    sample_property_observation_payload, site_reviewer_principal, layout, with_history
):
    base = sample_property_observation_payload
    doc_a = _round12_doc(base, "listing_observations", "properties")
    moved = _round12_doc(
        base, "properties", history=_round12_history("ACTIVE") if with_history else None
    )
    moved["properties"][0]["normalized_address"] = "No. 2, Conflicting Rd."
    assert _raw_schema_errors(_PROP_OBS, moved) == []
    scope = {"tenant_id": "tenant-alpha", "principal": site_reviewer_principal}

    facade, bridge, engine = _round12_stack(**layout(doc_a, moved))
    for query in _IDENTITY_QUERIES:
        _assert_listing_refused(
            lambda q=query: bridge.reconcile_observation_for_listing(**q, **scope),
            "properties:ambiguous_target",
        )
    _assert_listing_refused(
        lambda: facade.get_listing_observation("list-obs-001", **scope),
        "properties:ambiguous_target",
    )
    assert engine.audit_log.list_events() == []

    # The same property published again without a difference is not a conflict.
    same = _round12_doc(base, "properties")
    _, ok_bridge, _ = _round12_stack(**layout(doc_a, same))
    enrichment = ok_bridge.reconcile_observation_for_listing(listing_id="list-obs-001", **scope)
    assert _round12_intake(ok_bridge, enrichment)["address_raw"] == "No. 1, Sec. 5, Xinyi Rd."


@pytest.mark.parametrize("withdrawn_status", ["REMOVED", "EXPIRED"])
def test_round13_document_id_read_keeps_history_but_not_evidence(
    sample_property_observation_payload, site_reviewer_principal, withdrawn_status
):
    """Reading by document_id stays possible, yet cannot launder a withdrawn listing."""
    base = sample_property_observation_payload
    doc_a = _round12_doc(base, "listing_observations", "properties")
    scope = {"tenant_id": "tenant-alpha", "principal": site_reviewer_principal}

    def intake(facade, bridge, document_id="prop-r12-0", **query):
        doc = facade.get_property_observation_document(document_id, **query, **scope)
        (observation,), (entity,) = doc.listing_observations, doc.properties
        assert observation.monthly_rent == 65000
        return bridge.create_evidentiary_intake_payload(
            observation, property_entity=entity, tenant_id="tenant-alpha"
        )

    history = _round12_doc(base, history=_round12_history(withdrawn_status))
    facade, bridge, engine = _round12_stack([doc_a, history])
    _assert_listing_refused(
        lambda: intake(facade, bridge), "listing_status:withdrawn_or_inactive"
    )
    kept = facade.get_property_observation_document("prop-r12-1", **scope)
    assert kept.status_histories[0].current_status.value == withdrawn_status
    assert [ev.outcome for ev in engine.audit_log.list_events()] == ["allow"] * 2

    # A withdrawal inside the same document is honoured for either way of reading it.
    own = _round12_doc(
        base, "listing_observations", "properties", history=_round12_history(withdrawn_status)
    )
    facade, bridge, _ = _round12_stack([own])
    for query in ({}, {"listing_id": "list-obs-001"}, {"property_id": "prop-tw-001"}):
        _assert_listing_refused(
            lambda q=query: intake(facade, bridge, **q), "listing_status:withdrawn_or_inactive"
        )

    # A contradicted document is still readable, marked, and refused as evidence.
    other = copy.deepcopy(doc_a)
    other["listing_observations"][0]["listing_status"] = withdrawn_status
    facade, bridge, _ = _round12_stack([doc_a], records=[other])
    _assert_listing_refused(
        lambda: intake(facade, bridge), "listing_observations:ambiguous_target"
    )

    # Control: an ACTIVE history leaves the document usable.
    active = _round12_doc(base, history=_round12_history("ACTIVE"))
    facade, bridge, _ = _round12_stack([doc_a, active])
    payload = intake(facade, bridge)
    assert (payload["listing_status"], payload["rent_amount"]) == ("active", 65000.0)


@pytest.mark.parametrize("layout", _STORAGE_LAYOUTS)
def test_round13_product_conflicts_do_not_depend_on_storage(
    sample_site_context_payload, sample_cell_profile_payload, expansion_principal, layout
):
    """Site and cell reads share the transport lookup, so they share the conflict rule."""
    scope = {"tenant_id": "tenant-alpha", "principal": expansion_principal}
    for contract_id, payload, section, read in (
        (
            "emgi.site-market-context.v1",
            sample_site_context_payload,
            "contexts",
            lambda f: f.get_site_market_context("site-taipei-001", **scope),
        ),
        (
            "emgi.market-cell-profile.v1",
            sample_cell_profile_payload,
            "cells",
            lambda f: f.get_market_cell_profile("8928308280fffff", **scope),
        ),
    ):
        other = copy.deepcopy(payload)
        other[section][0]["rent"]["mean_rent_per_ping"] = 1.0
        assert _raw_schema_errors(contract_id, other) == []
        stored = layout(payload, other)
        transport = InMemoryDataPlatformTransport()
        for idx, doc in enumerate(stored["docs"]):
            transport.store_document(contract_id, f"doc-{idx}", doc)
        for doc in stored.get("records", ()):
            transport.store_record(contract_id, doc)
        _assert_listing_refused(
            lambda r=read, t=transport: r(MarketDataFacade(transport=t, enforce_auth=True)),
            f"{section}:ambiguous_target",
        )


def test_round13_catchment_cells_match_the_declared_h3_resolution(
    sample_site_context_payload, sample_catchment_profile_payload, expansion_principal
):
    scope = {"tenant_id": "tenant-alpha", "principal": expansion_principal}
    site = copy.deepcopy(sample_site_context_payload)
    site["contexts"][0]["identity"]["h3_resolution"] = 8
    site_cells = copy.deepcopy(sample_site_context_payload)
    site_cells["contexts"][0]["catchment"]["h3_resolution"] = 8
    catchment = copy.deepcopy(sample_catchment_profile_payload)
    catchment["profiles"][0]["boundary"]["h3_resolution"] = 8
    catchment_id = catchment["profiles"][0]["profile_id"]
    for contract_id, payload, read, expected in (
        (
            "emgi.site-market-context.v1",
            site,
            lambda f: f.get_site_market_context("site-taipei-001", **scope),
            "identity.primary_h3_index:resolution_mismatch",
        ),
        (
            "emgi.site-market-context.v1",
            site_cells,
            lambda f: f.get_site_market_context("site-taipei-001", **scope),
            "catchment.h3_cells:resolution_mismatch",
        ),
        (
            "emgi.catchment-profile.v1",
            catchment,
            lambda f: f.get_catchment_profile(catchment_id, **scope),
            "boundary.h3_cells:resolution_mismatch",
        ),
    ):
        assert _raw_schema_errors(contract_id, payload) == []
        transport = InMemoryDataPlatformTransport()
        transport.store_document(contract_id, "doc-0", payload)
        facade = MarketDataFacade(transport=transport, enforce_auth=True)
        _assert_listing_refused(lambda r=read, f=facade: r(f), expected)


# ===========================================================================
# Round 14: every document handed back, and every query spelling, agrees
# ===========================================================================


def _intake_from_document(bridge, doc, *, listing_obs_id="list-obs-001"):
    observation = next(
        obs for obs in doc.listing_observations if obs.listing_obs_id == listing_obs_id
    )
    entity = next((prop for prop in doc.properties if prop.property_id == observation.property_id), None)
    return bridge.create_evidentiary_intake_payload(
        observation, property_entity=entity, tenant_id="tenant-alpha"
    )


def _round14_listing_reads(facade, bridge, scope):
    """Every authorized entry that hands back a property observation document."""
    reads = [("document_id", lambda: facade.get_property_observation_document("prop-r12-0", **scope))]
    for query in _IDENTITY_QUERIES:
        name = "+".join(query)
        reads += [
            (
                f"evidence:{name}",
                lambda q=query: facade.get_property_listing_evidence(
                    **q, **scope
                ).observation_document,
            ),
            (
                f"documents:{name}",
                lambda q=query: facade.get_property_listing_evidence(**q, **scope).documents[0],
            ),
            (
                f"bridge:{name}",
                lambda q=query: bridge.reconcile_observation_for_listing(
                    **q, **scope
                ).observation_document,
            ),
        ]
    reads.append(
        (
            "client",
            lambda: facade.client.get_property_observation_document(
                "prop-r12-0", tenant_id="tenant-alpha"
            ),
        )
    )
    return reads


@pytest.mark.parametrize("withdrawn_status", ["REMOVED", "EXPIRED"])
def test_round14_returned_documents_carry_the_withdrawal(
    sample_property_observation_payload, site_reviewer_principal, withdrawn_status
):
    base = sample_property_observation_payload
    doc_a = _round12_doc(base, "listing_observations", "properties")
    scope = {"tenant_id": "tenant-alpha", "principal": site_reviewer_principal}

    history = _round12_doc(base, history=_round12_history(withdrawn_status))
    facade, bridge, engine = _round12_stack([doc_a, history])
    for name, read in _round14_listing_reads(facade, bridge, scope):
        doc = read()
        assert [obs.listing_status.value for obs in doc.listing_observations] == [
            withdrawn_status
        ], name
        _assert_listing_refused(
            lambda d=doc: _intake_from_document(bridge, d), "listing_status:withdrawn_or_inactive"
        )
    evidence = facade.get_property_listing_evidence(listing_id="list-obs-001", **scope)
    assert evidence.observation_document == evidence.documents[0]
    # The withdrawal itself stays available as history, and every contributing
    # document is still audited exactly once per read.
    assert evidence.status_history.current_status.value == withdrawn_status
    assert evidence.documents[1].status_histories[0] == evidence.status_history
    assert {event.outcome for event in engine.audit_log.list_events()} == {"allow"}

    # Control: an ACTIVE history leaves every entry usable.
    active = _round12_doc(base, history=_round12_history("ACTIVE"))
    facade, bridge, engine = _round12_stack([doc_a, active])
    for name, read in _round14_listing_reads(facade, bridge, scope):
        payload = _intake_from_document(bridge, read())
        assert (payload["listing_status"], payload["rent_amount"]) == ("active", 65000.0), name
    assert len(engine.audit_log.list_events()) == 1 + 2 * 3 * len(_IDENTITY_QUERIES)


@pytest.mark.parametrize("withdrawn_status", ["REMOVED", "EXPIRED"])
def test_round14_other_listings_in_a_returned_document_are_settled_too(
    sample_property_observation_payload, site_reviewer_principal, withdrawn_status
):
    """Asking for one listing must not hand out its withdrawn neighbour as active."""
    base = sample_property_observation_payload
    doc = _round12_doc(base, "listing_observations", "properties")
    neighbour = copy.deepcopy(doc["listing_observations"][0])
    neighbour["listing_obs_id"] = "list-obs-002"
    doc["listing_observations"].append(neighbour)
    history = _round12_history(withdrawn_status)
    history["listing_obs_id"] = history["transitions"][0]["listing_obs_id"] = "list-obs-002"
    scope = {"tenant_id": "tenant-alpha", "principal": site_reviewer_principal}

    facade, bridge, _ = _round12_stack([doc, _round12_doc(base, history=history)])
    for query in (
        {"listing_id": "list-obs-001"},
        # Two listings share the property, so neither is *the* listing.
        {"property_id": "prop-tw-001"},
    ):
        returned = bridge.reconcile_observation_for_listing(**query, **scope).observation_document
        assert _intake_from_document(bridge, returned)["listing_status"] == "active"
        _assert_listing_refused(
            lambda d=returned: _intake_from_document(bridge, d, listing_obs_id="list-obs-002"),
            "listing_status:withdrawn_or_inactive",
        )


_H3_LOWER = "8928308280fffff"
_H3_UPPER = "8928308280FFFFF"


def _compare_rent(documents, *, site_ids=(), cell_ids=(), principal):
    """Rank candidates by rent through the authorized comparison entry."""
    from modules.market_intelligence_api.application.service import MarketIntelligenceService
    from modules.market_intelligence_api.domain.models import CandidateCompareRequest

    transport = InMemoryDataPlatformTransport()
    for idx, (contract_id, payload) in enumerate(documents):
        assert _raw_schema_errors(contract_id, payload) == []
        transport.store_document(contract_id, f"doc-{idx}", payload)
    service = MarketIntelligenceService(
        facade=MarketDataFacade(transport=transport, enforce_auth=True), enforce_auth=True
    )
    return service.compare_candidates(
        CandidateCompareRequest(
            site_ids=list(site_ids),
            cell_ids=list(cell_ids),
            period_grain="MONTHLY",
            period_key="2026-08",
            tenant_id="tenant-alpha",
        ),
        principal=principal,
    ).best_in_class["rent"]


def _assert_compare_refused(expected, *args, **kwargs):
    from modules.market_intelligence_api.application.auth import (
        MarketIntelligenceValidationError,
    )

    with pytest.raises(MarketIntelligenceValidationError) as exc:
        _compare_rent(*args, **kwargs)
    assert expected in exc.value.details["integrity_violations"]


def _rent_site(base, site_id, rent):
    return _make_compare_site_payload(
        base,
        site_id=site_id,
        mean_rent=rent,
        coverage={
            "overall_readiness": "ready",
            "domain_coverage": {"GEOGRAPHY": "complete", "RENT": "complete"},
            "domain_freshness": {"RENT": "fresh"},
            "has_gaps": False,
            "readiness_reasons": [],
        },
    )


def _rent_cell(base, cell_id, h3_index, rent):
    doc = copy.deepcopy(base)
    doc["cells"][0].update({"cell_id": cell_id, "h3_index": h3_index})
    doc["cells"][0]["rent"]["mean_rent_per_ping"] = rent
    return doc


@pytest.mark.parametrize("indexes", [(_H3_LOWER, _H3_UPPER), (_H3_UPPER, _H3_LOWER), (_H3_LOWER, _H3_LOWER)])
@pytest.mark.parametrize("reverse", [False, True])
@pytest.mark.parametrize("same_document", [False, True])
def test_round14_h3_spelling_cannot_choose_between_conflicting_cells(
    sample_site_context_payload,
    sample_cell_profile_payload,
    expansion_principal,
    indexes,
    reverse,
    same_document,
):
    cells = [
        _rent_cell(sample_cell_profile_payload, "other-001", index, rent)
        for index, rent in zip(indexes, (2500.0, 4000.0), strict=True)
    ]
    if reverse:
        cells.reverse()
    if same_document:
        merged = copy.deepcopy(cells[0])
        merged["cells"] += cells[1]["cells"]
        cells = [merged]
    documents = [
        ("emgi.site-market-context.v1", _rent_site(sample_site_context_payload, "site-3000", 3000.0)),
        *(("emgi.market-cell-profile.v1", doc) for doc in cells),
    ]
    for query in (_H3_LOWER, _H3_UPPER, "other-001"):
        _assert_compare_refused(
            "cells:ambiguous_target",
            documents,
            site_ids=["site-3000"],
            cell_ids=[query],
            principal=expansion_principal,
        )


@pytest.mark.parametrize("published", [_H3_LOWER, _H3_UPPER])
def test_round14_either_h3_spelling_finds_the_cell_but_cell_ids_stay_exact(
    sample_cell_profile_payload, expansion_principal, published
):
    transport = InMemoryDataPlatformTransport()
    transport.store_document(
        "emgi.market-cell-profile.v1",
        "doc-0",
        _rent_cell(sample_cell_profile_payload, "other-001", published, 2500.0),
    )
    facade = MarketDataFacade(transport=transport, enforce_auth=True)
    scope = {"tenant_id": "tenant-alpha", "principal": expansion_principal}
    for query in (_H3_LOWER, _H3_UPPER, "other-001"):
        assert facade.get_market_cell_profile(query, **scope).cell_id == "other-001"
    for query in ("OTHER-001", "89283082803ffff"):
        with pytest.raises(MarketDataNotFoundError):
            facade.get_market_cell_profile(query, **scope)


def _with_component(doc, section, sha256, *, places=("document", "item"), **ref_fields):
    """Publish the same synthetic rent component on a document and/or its items."""
    ref = {
        "component_id": "rent-001",
        "component_kind": "RENT",
        "contract_id": "emgi.rent.v1",
        "source_manifest_id": "source-rent-001",
        "storage_uri": "file:///synthetic/rent-001",
        "sha256": sha256,
        **ref_fields,
    }
    doc = copy.deepcopy(doc)
    doc["component_manifest_refs"] = [dict(ref)] if "document" in places else []
    for item in doc[section]:
        item["component_manifest_refs"] = [dict(ref)] if "item" in places else []
    return doc


@pytest.mark.parametrize("reverse", [False, True])
@pytest.mark.parametrize("places", [("document", "item"), ("document",), ("item",)])
def test_round14_component_digest_conflict_is_found_across_compared_documents(
    sample_site_context_payload, sample_cell_profile_payload, expansion_principal, reverse, places
):
    site_contract, cell_contract = "emgi.site-market-context.v1", "emgi.market-cell-profile.v1"

    def site(site_id, rent, digest):
        doc = _rent_site(sample_site_context_payload, site_id, rent)
        return _with_component(doc, "contexts", digest * 64, places=places)

    def layouts(digest_a, digest_b):
        expensive, cheap = site("site-3000", 3000.0, digest_a), site("site-2500", 2500.0, digest_b)
        cell = _rent_cell(sample_cell_profile_payload, "cell-2500", _H3_LOWER, 2500.0)
        cell = _with_component(cell, "cells", digest_b * 64, places=places)
        yield [(site_contract, expensive), (site_contract, cheap)], ["site-3000", "site-2500"], []
        yield [(site_contract, expensive), (cell_contract, cell)], ["site-3000"], ["cell-2500"]
        if places == ("item",):
            merged = copy.deepcopy(expensive)
            merged["contexts"] += cheap["contexts"]
            yield [(site_contract, merged)], ["site-3000", "site-2500"], []

    for conflicting in (True, False):
        for documents, site_ids, cell_ids in layouts("a", "b" if conflicting else "a"):
            if reverse:
                documents, site_ids = documents[::-1], site_ids[::-1]
            kwargs = {
                "site_ids": site_ids,
                "cell_ids": cell_ids,
                "principal": expansion_principal,
            }
            if conflicting:
                _assert_compare_refused(
                    "component_manifest_refs.sha256:conflict", documents, **kwargs
                )
            else:
                assert _compare_rent(documents, **kwargs) in ("site-2500", "cell-2500")


# ===========================================================================
# Round 15: identity is neither widened nor narrowed by shared attributes
# ===========================================================================


@pytest.mark.parametrize("reverse", [False, True])
@pytest.mark.parametrize(
    "ref_fields,conflicting",
    [
        # Another component fed by the same source and feature manifests.
        ({"component_id": "rent-002", "storage_uri": "file:///synthetic/rent-002"}, False),
        ({"contract_id": "emgi.rent.v2", "storage_uri": "file:///synthetic/rent-002"}, False),
        # The same component, or the same stored object, under another lineage.
        ({"source_manifest_id": "source-rent-002", "storage_uri": None}, True),
        ({"component_kind": "CUSTOM", "storage_uri": None}, True),
        ({"component_id": "rent-002", "source_manifest_id": "source-rent-002"}, True),
    ],
)
def test_round15_component_digest_belongs_to_the_component_not_its_lineage(
    sample_site_context_payload, expansion_principal, reverse, ref_fields, conflicting
):
    contract = "emgi.site-market-context.v1"
    lineage = {"feature_manifest_id": "feature-rent-001"}
    expensive = _with_component(
        _rent_site(sample_site_context_payload, "site-3000", 3000.0),
        "contexts",
        "a" * 64,
        places=("item",),
        **lineage,
    )
    cheap = _with_component(
        _rent_site(sample_site_context_payload, "site-2500", 2500.0),
        "contexts",
        "b" * 64,
        places=("item",),
        **{**lineage, **ref_fields},
    )
    merged = copy.deepcopy(expensive)
    merged["contexts"] += cheap["contexts"]
    for payloads in ([expensive, cheap], [merged]):
        documents = [(contract, payload) for payload in payloads]
        site_ids = ["site-3000", "site-2500"]
        if reverse:
            documents.reverse()
            site_ids.reverse()
        kwargs = {"site_ids": site_ids, "principal": expansion_principal}
        if conflicting:
            _assert_compare_refused("component_manifest_refs.sha256:conflict", documents, **kwargs)
        else:
            assert _compare_rent(documents, **kwargs) == "site-2500"


def test_round15_cell_id_that_looks_like_an_h3_index_is_matched_exactly(
    sample_site_context_payload, sample_cell_profile_payload, expansion_principal
):
    """``cell_id`` spells one H3 cell while the profile describes another one."""
    actual = "8928308280bffff"
    documents = [
        ("emgi.site-market-context.v1", _rent_site(sample_site_context_payload, "site-3000", 3000.0)),
        (
            "emgi.market-cell-profile.v1",
            _rent_cell(sample_cell_profile_payload, _H3_LOWER, actual, 2500.0),
        ),
    ]
    transport = InMemoryDataPlatformTransport()
    transport.store_document("emgi.market-cell-profile.v1", "doc-0", documents[1][1])
    facade = MarketDataFacade(transport=transport, enforce_auth=True)
    scope = {"tenant_id": "tenant-alpha", "principal": expansion_principal}
    for query, winner in (
        (_H3_LOWER, _H3_LOWER),
        (actual, _H3_LOWER),
        (actual.upper(), _H3_LOWER),
        (_H3_UPPER, "site-3000"),
        ("89283082803ffff", "site-3000"),
    ):
        if winner == "site-3000":
            with pytest.raises(MarketDataNotFoundError):
                facade.get_market_cell_profile(query, **scope)
        else:
            assert facade.get_market_cell_profile(query, **scope).h3_index == actual
        assert (
            _compare_rent(
                documents, site_ids=["site-3000"], cell_ids=[query], principal=expansion_principal
            )
            == winner
        )


def _listing_history(listing_obs_id, status, transition_id):
    history = _round12_history(status)
    history["listing_obs_id"] = listing_obs_id
    history["transitions"][0].update(
        {"listing_obs_id": listing_obs_id, "transition_id": transition_id}
    )
    return history


@pytest.mark.parametrize("reverse", [False, True])
@pytest.mark.parametrize("split", [False, True])
def test_round15_histories_of_different_listings_do_not_conflict(
    sample_property_observation_payload, site_reviewer_principal, split, reverse
):
    base = sample_property_observation_payload
    doc = _round12_doc(base, "listing_observations", "properties")
    neighbour = copy.deepcopy(doc["listing_observations"][0])
    neighbour.update({"listing_obs_id": "list-obs-002", "monthly_rent": 88000})
    doc["listing_observations"].append(neighbour)
    histories = [
        _listing_history("list-obs-001", "ACTIVE", "tr-r12-001"),
        _listing_history("list-obs-002", "REMOVED", "tr-r12-002"),
    ]
    if reverse:
        histories.reverse()
    scope = {"tenant_id": "tenant-alpha", "principal": site_reviewer_principal}

    def stack(published):
        if split:
            return _round12_stack([doc, *(_round12_doc(base, history=h) for h in published)])
        return _round12_stack([{**copy.deepcopy(doc), "status_histories": list(published)}])

    facade, bridge, _ = stack(histories)
    by_property = bridge.reconcile_observation_for_listing(property_id="prop-tw-001", **scope)
    assert by_property.property_entity.property_id == "prop-tw-001"
    # Neither listing, and neither history, can stand for the whole property.
    assert (by_property.listing_observation, by_property.status_history) == (None, None)
    assert {
        obs.listing_obs_id: obs.listing_status.value
        for obs in by_property.observation_document.listing_observations
    } == {"list-obs-001": "ACTIVE", "list-obs-002": "REMOVED"}
    assert facade.get_property_listing_evidence(property_id="prop-tw-001", **scope)
    for listing_id, status, usable in (
        ("list-obs-001", "ACTIVE", True),
        ("list-obs-002", "REMOVED", False),
    ):
        enrichment = bridge.reconcile_observation_for_listing(listing_id=listing_id, **scope)
        assert enrichment.listing_observation.listing_status.value == status
        assert enrichment.is_evidentiary is usable

    # Two versions of one listing's history remain a conflict for the property.
    conflict = _listing_history("list-obs-002", "ACTIVE", "tr-r12-003")
    facade, bridge, _ = stack([*histories, conflict])
    for read in (
        lambda: facade.get_property_listing_evidence(property_id="prop-tw-001", **scope),
        lambda: bridge.reconcile_observation_for_listing(property_id="prop-tw-001", **scope),
    ):
        _assert_listing_refused(read, "status_histories:ambiguous_target")


# ===========================================================================
# Round 16: no entry, file layout or order may bypass a shared evidence check
# ===========================================================================


@pytest.mark.parametrize("cheap_rent_fields", [{}, {"unavailable_reason": "SOURCE_WITHHELD"}])
def test_round16_withheld_rent_is_never_ranked_even_if_marked_available(
    sample_site_context_payload, expansion_principal, cheap_rent_fields
):
    contract = "emgi.site-market-context.v1"
    expensive = _rent_site(sample_site_context_payload, "site-3000", 3000.0)
    cheap = _rent_site(sample_site_context_payload, "site-2500", 2500.0)
    cheap["contexts"][0]["rent"].update(cheap_rent_fields)
    documents = [(contract, expensive), (contract, cheap)]
    kwargs = {"site_ids": ["site-3000", "site-2500"], "principal": expansion_principal}
    if not cheap_rent_fields:
        assert _compare_rent(documents, **kwargs) == "site-2500"
        return
    _assert_compare_refused("rent.status:available_when_unusable", documents, **kwargs)
    transport = InMemoryDataPlatformTransport()
    transport.store_document(contract, "doc-0", cheap)
    facade = MarketDataFacade(transport=transport, enforce_auth=True)
    _assert_listing_refused(
        lambda: facade.get_site_market_context(
            "site-2500", tenant_id="tenant-alpha", principal=expansion_principal
        ),
        "rent.status:available_when_unusable",
    )

    # Published as the gap it is, the withheld source stays visible but unranked.
    cheap["contexts"][0]["rent"] = {"status": "unavailable", **cheap_rent_fields}
    cheap["contexts"][0]["coverage"].update(
        {"overall_readiness": "usable_with_gaps", "domain_coverage": {"RENT": "withheld"}}
    )
    assert _compare_rent(documents, **kwargs) == "site-3000"
    transport.store_document(contract, "doc-0", cheap)
    shown = facade.get_site_market_context(
        "site-2500", tenant_id="tenant-alpha", principal=expansion_principal
    )
    assert (shown.rent.status.value, shown.rent.unavailable_reason) == (
        "unavailable",
        "SOURCE_WITHHELD",
    )


@pytest.mark.parametrize("value", ["", "!bogus!", None, ...])
@pytest.mark.parametrize("kind", ["site", "cell", "catchment"])
def test_round16_documents_without_a_valid_published_identity_are_refused(
    sample_site_context_payload,
    sample_cell_profile_payload,
    sample_catchment_profile_payload,
    expansion_principal,
    kind,
    value,
):
    from modules.market_intelligence_api.application.auth import MarketIntelligenceValidationError
    from modules.market_intelligence_api.application.service import MarketIntelligenceService
    from modules.market_intelligence_api.domain.models import CandidateCompareRequest

    contract, field_name, payload = {
        "site": (
            "emgi.site-market-context.v1",
            "document_id",
            _rent_site(sample_site_context_payload, "site-2500", 2500.0),
        ),
        "cell": (
            "emgi.market-cell-profile.v1",
            "profile_id",
            _rent_cell(sample_cell_profile_payload, "cell-2500", _H3_LOWER, 2500.0),
        ),
        "catchment": (
            "emgi.catchment-profile.v1",
            "document_id",
            copy.deepcopy(sample_catchment_profile_payload),
        ),
    }[kind]
    scope = {"tenant_id": "tenant-alpha", "principal": expansion_principal}

    def read(doc):
        transport = InMemoryDataPlatformTransport()
        transport.store_document(
            "emgi.site-market-context.v1",
            "doc-3000",
            _rent_site(sample_site_context_payload, "site-3000", 3000.0),
        )
        transport.store_document(contract, "doc-0", doc)
        facade = MarketDataFacade(transport=transport, enforce_auth=True)
        if kind == "catchment":
            return facade.get_catchment_profile(doc["profiles"][0]["profile_id"], **scope)
        return (
            MarketIntelligenceService(facade=facade, enforce_auth=True)
            .compare_candidates(
                CandidateCompareRequest(
                    site_ids=["site-3000", *(["site-2500"] if kind == "site" else [])],
                    cell_ids=["cell-2500"] if kind == "cell" else [],
                    period_grain="MONTHLY",
                    period_key="2026-08",
                    tenant_id="tenant-alpha",
                ),
                principal=expansion_principal,
            )
            .best_in_class["rent"]
        )

    assert _raw_schema_errors(contract, payload) == []
    accepted = read(payload)
    if kind != "catchment":
        assert accepted == f"{kind}-2500"
    if value is ...:
        del payload[field_name]
    else:
        payload[field_name] = value
    assert _raw_schema_errors(contract, payload) != []
    with pytest.raises((MarketDataValidationError, MarketIntelligenceValidationError)) as exc:
        read(payload)
    assert any(
        violation.startswith(f"{field_name}:")
        for violation in exc.value.details["version_envelope_violations"]
    )


_FUTURE = "2026-08-15T00:00:00Z"


@pytest.mark.parametrize("listings", [1, 2])
@pytest.mark.parametrize("neighbour_history", [False, True])
@pytest.mark.parametrize("reverse", [False, True])
def test_round16_a_second_listing_does_not_admit_a_future_history(
    sample_property_observation_payload,
    site_reviewer_principal,
    listings,
    neighbour_history,
    reverse,
):
    base = sample_property_observation_payload
    doc = _round12_doc(base, "listing_observations", "properties")
    doc["knowledge_as_of"] = doc["created_at"] = "2026-08-14T00:00:00Z"
    if listings == 2:
        neighbour = copy.deepcopy(doc["listing_observations"][0])
        neighbour.update({"listing_obs_id": "list-obs-002", "monthly_rent": 88000})
        doc["listing_observations"].append(neighbour)
    scope = {"tenant_id": "tenant-alpha", "principal": site_reviewer_principal}

    def stack(at):
        related = _round12_doc(base, history=_round12_history("ACTIVE", at=at))
        related["created_at"] = related["knowledge_as_of"] = at
        docs = [doc, related]
        if neighbour_history and listings == 2:
            docs.append(
                _round12_doc(base, history=_listing_history("list-obs-002", "ACTIVE", "tr-r16"))
            )
        return _round12_stack(docs[::-1] if reverse else docs)

    facade, bridge, engine = stack(_FUTURE)
    for query in _IDENTITY_QUERIES:
        for read in (facade.get_property_listing_evidence, bridge.reconcile_observation_for_listing):
            _assert_listing_refused(
                lambda r=read, q=query: r(**q, **scope),
                "status_histories.last_seen_at:after_knowledge_as_of",
            )
    assert engine.audit_log.list_events() == []

    # Control: the same histories inside the cutoff stay readable on every path.
    facade, bridge, _ = stack("2026-08-14T00:00:00Z")
    for query in _IDENTITY_QUERIES:
        enrichment = bridge.reconcile_observation_for_listing(**query, **scope)
        assert enrichment.is_evidentiary is True
        assert enrichment.property_entity.property_id == "prop-tw-001"
        if "listing_id" in query or listings == 1:
            assert _round12_intake(bridge, enrichment)["rent_amount"] == 65000.0
        else:
            assert enrichment.listing_observation is None
            assert (enrichment.status_history is None) is neighbour_history


def test_round16_property_read_survives_a_later_listing_without_borrowing_its_history(
    sample_property_observation_payload, site_reviewer_principal
):
    """A listing published later is judged by its own document, not by the older one."""
    base = sample_property_observation_payload
    doc = _round12_doc(base, "listing_observations", "properties")
    doc["knowledge_as_of"] = doc["created_at"] = "2026-08-14T00:00:00Z"
    history = _listing_history("list-obs-002", "ACTIVE", "tr-r16")
    history["last_seen_at"] = history["transitions"][0]["transition_time"] = _FUTURE
    later = copy.deepcopy(base)
    later.update({"created_at": _FUTURE, "knowledge_as_of": _FUTURE, "properties": []})
    later["listing_observations"][0].update(
        {"listing_obs_id": "list-obs-002", "monthly_rent": 88000}
    )
    later["status_histories"] = [history]
    assert _raw_schema_errors(_PROP_OBS, later) == []
    scope = {"tenant_id": "tenant-alpha", "principal": site_reviewer_principal}

    for docs in ([doc, later], [later, doc]):
        facade, bridge, _ = _round12_stack(docs)
        evidence = facade.get_property_listing_evidence(property_id="prop-tw-001", **scope)
        assert evidence.property_entity.property_id == "prop-tw-001"
        assert (evidence.listing_observation, evidence.status_history) == (None, None)
        assert [item.created_at for item in evidence.documents] == ["2026-08-14T00:00:00Z"]
        newer = bridge.reconcile_observation_for_listing(listing_id="list-obs-002", **scope)
        assert newer.listing_observation.monthly_rent == 88000
        assert newer.status_history.last_seen_at == _FUTURE

    # A history whose listing is published nowhere has only the property's own cutoff.
    orphan = _round12_doc(base, history=_round12_history("ACTIVE", at=_FUTURE))
    orphan["created_at"] = orphan["knowledge_as_of"] = _FUTURE
    bare = copy.deepcopy(doc)
    bare["listing_observations"] = []
    facade, _, _ = _round12_stack([bare, orphan])
    _assert_listing_refused(
        lambda: facade.get_property_listing_evidence(property_id="prop-tw-001", **scope),
        "status_histories.last_seen_at:after_knowledge_as_of",
    )


class _FirstMatchTransport(InMemoryDataPlatformTransport):
    """Answers a fetch with the first stored document, however many would match."""

    def fetch_document(self, contract_id, *, document_id=None, params=None):
        return next(iter(self._documents[contract_id].values()))


@pytest.mark.parametrize("transport_type", [InMemoryDataPlatformTransport, _FirstMatchTransport])
@pytest.mark.parametrize("reverse", [False, True])
@pytest.mark.parametrize("split", [False, True])
def test_round16_crossed_listing_ids_resolve_the_same_in_every_layout(
    sample_property_observation_payload, site_reviewer_principal, split, reverse, transport_type
):
    """One listing's observation ID is the other one's source ID."""
    base = copy.deepcopy(sample_property_observation_payload)
    base["listing_observations"][0]["source_listing_id"] = "src-1"
    first = _round12_doc(base, "properties", "listing_observations")
    second = _round12_doc(base, "listing_observations")
    second["listing_observations"][0].update(
        {
            "listing_obs_id": "list-obs-002",
            "source_listing_id": "list-obs-001",
            "monthly_rent": 88000,
        }
    )
    docs = [first, second]
    if not split:
        first["listing_observations"] += second["listing_observations"]
        docs = [first]
        if reverse:
            first["listing_observations"].reverse()
    elif reverse:
        docs.reverse()
    for doc in docs:
        assert _raw_schema_errors(_PROP_OBS, doc) == []
    scope = {"tenant_id": "tenant-alpha", "principal": site_reviewer_principal}
    facade, bridge, engine = _round12_stack(docs, transport=transport_type())

    # A key that names both listings is refused by every entry that accepts it.
    for read in (
        lambda: bridge.reconcile_observation_for_listing(listing_id="list-obs-001", **scope),
        lambda: facade.get_property_listing_evidence(listing_id="list-obs-001", **scope),
        lambda: facade.get_listing_observation("list-obs-001", **scope),
        lambda: facade.get_property_observation_document(listing_id="list-obs-001", **scope),
    ):
        _assert_listing_refused(read, "listing_observations:ambiguous_target")
    assert engine.audit_log.list_events() == []

    # Both keys together, or a key only one listing carries, name exactly one.
    for query, rent in (
        ({"listing_id": "list-obs-001", "source_listing_id": "src-1"}, 65000.0),
        ({"listing_id": "src-1"}, 65000.0),
        ({"source_listing_id": "src-1"}, 65000.0),
        ({"listing_id": "list-obs-002"}, 88000.0),
        ({"listing_id": "list-obs-002", "source_listing_id": "list-obs-001"}, 88000.0),
        ({"source_listing_id": "list-obs-001"}, 88000.0),
    ):
        returned = docs[0]["listing_observations"]
        if transport_type is _FirstMatchTransport and not any(
            query.get("listing_id", query.get("source_listing_id"))
            in (obs["source_listing_id"], "listing_id" in query and obs["listing_obs_id"])
            for obs in returned
        ):
            # The transport answered with a document about something else: refused,
            # never resolved to the wrong listing.
            _assert_listing_refused(
                lambda q=query: bridge.reconcile_observation_for_listing(**q, **scope),
                "document:related_documents_unavailable",
            )
            continue
        enrichment = bridge.reconcile_observation_for_listing(**query, **scope)
        assert _round12_intake(bridge, enrichment)["rent_amount"] == rent, query
        assert enrichment.property_entity.property_id == "prop-tw-001"


def test_round16_every_explicit_listing_condition_is_matched_across_documents(
    sample_property_observation_payload, site_reviewer_principal
):
    """A shared source ID is settled by the property only together, in any layout."""
    base = copy.deepcopy(sample_property_observation_payload)
    base["listing_observations"][0]["source_listing_id"] = "source-001"
    first = _round12_doc(base, "properties", "listing_observations")
    second = _round12_doc(base, "listing_observations")
    second["listing_observations"][0].update(
        {"listing_obs_id": "list-obs-002", "property_id": "prop-other", "monthly_rent": 88000}
    )
    merged = copy.deepcopy(first)
    merged["listing_observations"] += second["listing_observations"]
    scope = {"tenant_id": "tenant-alpha", "principal": site_reviewer_principal}
    for docs in ([first, second], [second, first], [merged]):
        _, bridge, _ = _round12_stack(docs)
        for key in ("listing_id", "source_listing_id"):
            _assert_listing_refused(
                lambda b=bridge, k=key: b.reconcile_observation_for_listing(
                    **{k: "source-001"}, **scope
                ),
                "listing_observations:ambiguous_target",
            )
            for property_id, rent in (("prop-tw-001", 65000), ("prop-other", 88000)):
                enrichment = bridge.reconcile_observation_for_listing(
                    **{key: "source-001"}, property_id=property_id, **scope
                )
                assert enrichment.listing_observation.monthly_rent == rent
        assert (
            bridge.reconcile_observation_for_listing(
                listing_id="list-obs-001", source_listing_id="src-wrong", **scope
            )
            is None
        )


# ===========================================================================
# Round 17: property reads and pinned fields do not depend on the first document
# ===========================================================================


def _later_neighbour(base):
    """A later document about another listing at the same property, without the property."""
    history = _listing_history("list-obs-002", "ACTIVE", "tr-r17")
    history["last_seen_at"] = history["transitions"][0]["transition_time"] = _FUTURE
    later = _round12_doc(base, "listing_observations", history=history)
    later["created_at"] = later["knowledge_as_of"] = _FUTURE
    later["listing_observations"][0].update(
        {"listing_obs_id": "list-obs-002", "monthly_rent": 88000}
    )
    return later


@pytest.mark.parametrize("transport_type", [InMemoryDataPlatformTransport, _FirstMatchTransport])
@pytest.mark.parametrize("reverse", [False, True])
def test_round17_property_read_ignores_which_document_came_first(
    sample_property_observation_payload, site_reviewer_principal, transport_type, reverse
):
    base = sample_property_observation_payload
    doc = _round12_doc(base, "listing_observations", "properties")
    doc["knowledge_as_of"] = doc["created_at"] = "2026-08-14T00:00:00Z"
    docs = [doc, _later_neighbour(base)]
    scope = {"tenant_id": "tenant-alpha", "principal": site_reviewer_principal}
    facade, bridge, engine = _round12_stack(
        docs[::-1] if reverse else docs, transport=transport_type()
    )

    evidence = facade.get_property_listing_evidence(property_id="prop-tw-001", **scope)
    assert evidence.property_entity.property_id == "prop-tw-001"
    assert (evidence.listing_observation, evidence.status_history) == (None, None)
    assert [item.created_at for item in evidence.documents] == ["2026-08-14T00:00:00Z"]
    # Only the document that contributed is recorded as read.
    assert [event.outcome for event in engine.audit_log.list_events()] == ["allow"]

    enrichment = bridge.reconcile_observation_for_listing(property_id="prop-tw-001", **scope)
    assert (enrichment.property_id, enrichment.is_evidentiary) == ("prop-tw-001", True)
    assert enrichment.observation_document.created_at == "2026-08-14T00:00:00Z"
    entity = facade.get_property_entity("prop-tw-001", **scope)
    assert entity == evidence.property_entity
    read = facade.get_property_observation_document(property_id="prop-tw-001", **scope)
    assert [prop.property_id for prop in read.properties] == ["prop-tw-001"]
    assert read.created_at == "2026-08-14T00:00:00Z"
    assert [event.outcome for event in engine.audit_log.list_events()] == ["allow"] * 4


@pytest.mark.parametrize("transport_type", [InMemoryDataPlatformTransport, _FirstMatchTransport])
@pytest.mark.parametrize("reverse", [False, True])
def test_round17_conflicting_property_is_refused_by_every_property_read(
    sample_property_observation_payload, site_reviewer_principal, transport_type, reverse
):
    base = sample_property_observation_payload
    doc_a = _round12_doc(base, "listing_observations", "properties")
    moved = _round12_doc(base, "properties")
    moved["properties"][0]["normalized_address"] = "No. 2, Conflicting Rd."
    scope = {"tenant_id": "tenant-alpha", "principal": site_reviewer_principal}

    def reads(docs):
        facade, bridge, engine = _round12_stack(
            docs[::-1] if reverse else docs, transport=transport_type()
        )
        return engine, (
            lambda: facade.get_property_entity("prop-tw-001", **scope),
            lambda: facade.get_property_listing_evidence(property_id="prop-tw-001", **scope),
            lambda: facade.get_property_observation_document(property_id="prop-tw-001", **scope),
            lambda: bridge.reconcile_observation_for_listing(property_id="prop-tw-001", **scope),
        )

    engine, refused = reads([doc_a, moved])
    for read in refused:
        _assert_listing_refused(read, "properties:ambiguous_target")
    assert engine.audit_log.list_events() == []

    engine, accepted = reads([doc_a])
    for read in accepted:
        assert read() is not None
    assert {event.outcome for event in engine.audit_log.list_events()} == {"allow"}


def test_round17_property_read_checks_the_tenant_of_every_related_document(
    sample_property_observation_payload, site_reviewer_principal
):
    class FilterIgnoringTransport(InMemoryDataPlatformTransport):
        def query_records(self, contract_id, *, filter_params=None):
            return list(self._documents[contract_id].values())

    base = sample_property_observation_payload
    foreign = _round12_doc(base, "listing_observations")
    foreign["metadata"] = {"tenant_id": "tenant-beta"}
    facade, _, engine = _round12_stack(
        [_round12_doc(base, "properties"), foreign], transport=FilterIgnoringTransport()
    )
    for read in (
        lambda **scope: facade.get_property_entity("prop-tw-001", **scope),
        lambda **scope: facade.get_property_observation_document(
            property_id="prop-tw-001", **scope
        ),
    ):
        with pytest.raises(MarketDataAuthorizationError):
            read(tenant_id="tenant-alpha", principal=site_reviewer_principal)
    assert {event.outcome for event in engine.audit_log.list_events()} == {"deny"}


def test_round17_property_published_nowhere_is_not_found(
    sample_property_observation_payload, site_reviewer_principal
):
    """Two listings naming a property do not make a document about it."""
    base = sample_property_observation_payload
    first = _round12_doc(base, "listing_observations")
    docs = [first, _later_neighbour(base)]
    scope = {"tenant_id": "tenant-alpha", "principal": site_reviewer_principal}
    for transport_type in (InMemoryDataPlatformTransport, _FirstMatchTransport):
        for ordered in (docs, docs[::-1]):
            facade, bridge, _ = _round12_stack(ordered, transport=transport_type())
            with pytest.raises(MarketDataNotFoundError):
                facade.get_property_entity("prop-tw-001", **scope)
            with pytest.raises(MarketDataNotFoundError):
                facade.get_property_observation_document(property_id="prop-tw-001", **scope)
            assert (
                bridge.reconcile_observation_for_listing(property_id="prop-tw-001", **scope)
                is None
            )


@pytest.mark.parametrize(
    "withheld",
    [
        {"unavailable_reason": "SOURCE_WITHHELD"},
        {"status": "unavailable"},
        {"status": "unavailable", "unavailable_reason": "SOURCE_WITHHELD"},
    ],
)
def test_round17_cell_rent_declared_unavailable_outside_the_pin_is_never_ranked(
    sample_site_context_payload, sample_cell_profile_payload, expansion_principal, withheld
):
    from modules.market_intelligence_api.application.auth import MarketIntelligenceValidationError
    from modules.market_intelligence_api.application.service import MarketIntelligenceService
    from modules.market_intelligence_api.domain.models import CandidateCompareRequest

    contract = "emgi.market-cell-profile.v1"
    cell = _rent_cell(sample_cell_profile_payload, "cell-2500", _H3_LOWER, 2500.0)
    site = _rent_site(sample_site_context_payload, "site-3000", 3000.0)
    kwargs = {"site_ids": ["site-3000"], "cell_ids": ["cell-2500"], "principal": expansion_principal}
    assert _compare_rent(
        [("emgi.site-market-context.v1", site), (contract, cell)], **kwargs
    ) == "cell-2500"

    cell["cells"][0]["rent"].update(withheld)
    assert _raw_schema_errors(contract, cell) != []
    transport = InMemoryDataPlatformTransport()
    transport.store_document("emgi.site-market-context.v1", "site", site)
    transport.store_document(contract, "cell", cell)
    service = MarketIntelligenceService(
        facade=MarketDataFacade(transport=transport, enforce_auth=True), enforce_auth=True
    )
    period = {"period_grain": "MONTHLY", "period_key": "2026-08", "tenant_id": "tenant-alpha"}
    for read in (
        lambda: service.get_cell_evidence("cell-2500", **period, principal=expansion_principal),
        lambda: service.compare_candidates(
            CandidateCompareRequest(site_ids=["site-3000"], cell_ids=["cell-2500"], **period),
            principal=expansion_principal,
        ),
    ):
        with pytest.raises(MarketIntelligenceValidationError) as exc:
            read()
        assert exc.value.details["integrity_violations"] == [
            f"rent.{name}:additional_property" for name in withheld
        ]


@pytest.mark.parametrize("kind", ["site", "cell", "catchment", "property"])
def test_round17_undeclared_fields_are_refused_at_every_level_of_the_pin(
    sample_site_context_payload,
    sample_cell_profile_payload,
    sample_catchment_profile_payload,
    sample_property_observation_payload,
    kind,
):
    """Decoding drops what the pin does not declare, so it must be refused before that."""
    contract, payload, read = {
        "site": (
            "emgi.site-market-context.v1",
            sample_site_context_payload,
            lambda client: client.get_site_market_context_document(),
        ),
        "cell": (
            "emgi.market-cell-profile.v1",
            sample_cell_profile_payload,
            lambda client: client.get_market_cell_profile_document(),
        ),
        "catchment": (
            "emgi.catchment-profile.v1",
            sample_catchment_profile_payload,
            lambda client: client.get_catchment_profile_document(),
        ),
        "property": (
            _PROP_OBS,
            sample_property_observation_payload,
            lambda client: client.get_property_observation_document(),
        ),
    }[kind]

    def objects(value, path=()):
        if isinstance(value, dict):
            yield path
            for key, item in value.items():
                # Domain maps constrain their values, which have their own checks.
                if key not in ("domain_coverage", "domain_freshness"):
                    yield from objects(item, (*path, key))
        elif isinstance(value, list):
            for idx, item in enumerate(value):
                yield from objects(item, (*path, idx))

    def decode(doc):
        transport = InMemoryDataPlatformTransport()
        transport.store_document(contract, "doc-0", doc)
        return read(DataPlatformClient(transport=transport))

    assert _raw_schema_errors(contract, payload) == []
    decode(payload)
    refused = 0
    for path in objects(payload):
        doc = copy.deepcopy(payload)
        target = doc
        for key in path:
            target = target[key]
        target["withdrawn_by_source"] = True
        if not any(
            error.endswith(":additionalProperties") for error in _raw_schema_errors(contract, doc)
        ):
            continue  # Free-form or a typed map per the pin.
        refused += 1
        with pytest.raises(DataPlatformValidationError) as exc:
            decode(doc)
        assert any(
            violation.endswith("withdrawn_by_source:additional_property")
            for violation in exc.value.details["integrity_violations"]
        ), path
    assert refused > 1


# ===========================================================================
# Round 18: evidence keeps its tenant when it becomes an intake payload
# ===========================================================================


@pytest.mark.parametrize("stated_on", ["document", "observation", "property"])
@pytest.mark.parametrize("split", [False, True])
def test_round18_evidence_cannot_change_tenant_on_its_way_into_intake(
    sample_property_observation_payload, site_reviewer_principal, stated_on, split
):
    base = copy.deepcopy(sample_property_observation_payload)
    section = {"observation": "listing_observations", "property": "properties"}.get(stated_on)
    if section is not None:
        base[section][0]["metadata"] = {"tenant_id": "tenant-alpha"}
    assert _raw_schema_errors(_PROP_OBS, base) == []
    docs = (
        [_round12_doc(base, "listing_observations"), _round12_doc(base, "properties")]
        if split
        else [base]
    )
    facade, bridge, _ = _round12_stack(docs)
    scope = {"tenant_id": "tenant-alpha", "principal": site_reviewer_principal}

    evidence = []
    for query in _IDENTITY_QUERIES:
        enrichment = bridge.reconcile_observation_for_listing(**query, **scope)
        evidence.append((enrichment.listing_observation, enrichment.property_entity))
    evidence.append((facade.get_listing_observation("list-obs-001", **scope), None))
    published = facade.get_property_observation_document("prop-r12-0", **scope)
    evidence.append((published.listing_observations[0], None))

    for observation, entity in evidence:
        intake = bridge.create_evidentiary_intake_payload(
            observation, property_entity=entity, tenant_id="tenant-alpha"
        )
        assert (intake["is_evidentiary"], intake["rent_amount"]) == (True, 65000.0)
        assert intake["metadata"]["tenant_id"] == "tenant-alpha"
        # Leaving the tenant out names the default one, not the evidence's own.
        for other in ({"tenant_id": "tenant-beta"}, {"tenant_id": ""}, {}):
            with pytest.raises(MarketDataAuthorizationError) as exc:
                bridge.create_evidentiary_intake_payload(
                    observation, property_entity=entity, **other
                )
            assert exc.value.code == "cross_tenant_access_denied"
            assert "tenant-alpha" not in str(exc.value.details)


def test_round18_every_part_of_the_intake_evidence_is_held_to_the_tenant(
    sample_property_observation_payload, site_reviewer_principal
):
    _, bridge, _ = _round12_stack([sample_property_observation_payload])
    scope = {"tenant_id": "tenant-alpha", "principal": site_reviewer_principal}
    enrichment = bridge.reconcile_observation_for_listing(listing_id="list-obs-001", **scope)
    entity = enrichment.property_entity
    foreign = replace(entity, metadata={**entity.metadata, "tenant_id": "tenant-beta"})
    for tenant_id in ("tenant-alpha", "tenant-beta"):
        with pytest.raises(MarketDataAuthorizationError):
            bridge.create_evidentiary_intake_payload(
                enrichment.listing_observation, property_entity=foreign, tenant_id=tenant_id
            )

    # An observation whose publisher stated no tenant contradicts nobody.
    unowned = replace(enrichment.listing_observation, metadata={})
    for tenant_id in ("tenant-alpha", "tenant-beta"):
        payload = bridge.create_evidentiary_intake_payload(unowned, tenant_id=tenant_id)
        assert payload["metadata"]["tenant_id"] == tenant_id


# ===========================================================================
# Round 19: a property read on its own keeps its tenant and its identity
# ===========================================================================


def _round19_property_document(base, tenant_id, *, property_id="prop-tw-001"):
    doc = _round12_doc(base, "properties")
    doc["metadata"] = {"tenant_id": tenant_id}
    doc["properties"][0].update(
        {"property_id": property_id, "normalized_address": "Second address"}
    )
    assert _raw_schema_errors(_PROP_OBS, doc) == []
    return doc


@pytest.mark.parametrize("reverse", [False, True])
def test_round19_property_of_another_tenant_cannot_supply_the_intake_address(
    sample_property_observation_payload, site_reviewer_principal, foreign_tenant_principal, reverse
):
    docs = [
        sample_property_observation_payload,
        _round19_property_document(sample_property_observation_payload, "tenant-beta"),
    ]
    facade, bridge, engine = _round12_stack(docs[::-1] if reverse else docs)
    alpha = {"tenant_id": "tenant-alpha", "principal": site_reviewer_principal}
    beta = {"tenant_id": "tenant-beta", "principal": foreign_tenant_principal}

    own = bridge.reconcile_observation_for_listing(listing_id="list-obs-001", **alpha)
    document_id = "prop-r12-0" if reverse else "prop-r12-1"
    foreign_document = facade.get_property_observation_document(document_id, **beta)
    foreign_evidence = facade.get_property_listing_evidence(property_id="prop-tw-001", **beta)
    foreign = [
        facade.get_property_entity("prop-tw-001", **beta),
        foreign_evidence.property_entity,
        foreign_evidence.observation_document.properties[0],
        foreign_document.properties[0],
    ]
    for entity in foreign:
        assert entity.normalized_address == "Second address"
        for tenant_id in ("tenant-alpha", "tenant-beta"):
            with pytest.raises(MarketDataAuthorizationError) as exc:
                bridge.create_evidentiary_intake_payload(
                    own.listing_observation, property_entity=entity, tenant_id=tenant_id
                )
            assert exc.value.code == "cross_tenant_access_denied"

    # The tenant's own property, however it was read, still supplies the address.
    own_document = facade.get_property_observation_document(
        "prop-r12-1" if reverse else "prop-r12-0", **alpha
    )
    for entity in (
        own.property_entity,
        own.observation_document.properties[0],
        own_document.properties[0],
        facade.get_property_entity("prop-tw-001", **alpha),
    ):
        intake = bridge.create_evidentiary_intake_payload(
            own.listing_observation, property_entity=entity, tenant_id="tenant-alpha"
        )
        assert intake["address_raw"] == "No. 1, Sec. 5, Xinyi Rd."
        assert intake["is_evidentiary"] is True


def test_round19_property_keeps_the_fields_and_tenant_it_was_published_with(
    sample_property_observation_payload, site_reviewer_principal
):
    base = copy.deepcopy(sample_property_observation_payload)
    base["properties"][0]["metadata"] = {"survey": "2026-Q3"}
    facade, _, _ = _round12_stack([base])
    scope = {"tenant_id": "tenant-alpha", "principal": site_reviewer_principal}
    entity = facade.get_property_entity("prop-tw-001", **scope)
    assert entity.metadata == {"survey": "2026-Q3", "tenant_id": "tenant-alpha"}

    # A tenant nobody stated is not invented, even for a caller naming one.
    unowned = copy.deepcopy(base)
    unowned["metadata"] = {}
    facade, _, _ = _round12_stack([unowned], enforce_auth=False)
    assert facade.get_property_entity("prop-tw-001").metadata == {"survey": "2026-Q3"}


def test_round19_intake_and_enrichment_need_evidence_of_the_observed_listing(
    sample_property_observation_payload, site_reviewer_principal
):
    from types import SimpleNamespace

    base = copy.deepcopy(sample_property_observation_payload)
    base["status_histories"] = [_round12_history("ACTIVE")]
    other = _round19_property_document(base, "tenant-alpha", property_id="prop-other")
    facade, bridge, _ = _round12_stack([base, other])
    scope = {"tenant_id": "tenant-alpha", "principal": site_reviewer_principal}
    own = bridge.reconcile_observation_for_listing(listing_id="list-obs-001", **scope)
    elsewhere = facade.get_property_entity("prop-other", **scope)
    assert elsewhere.normalized_address == "Second address"
    assert own.status_history is not None

    mixed = {
        "properties.property_id:mismatch": {"property_entity": elsewhere},
        "status_histories.listing_obs_id:mismatch": {
            "status_history": replace(own.status_history, listing_obs_id="list-obs-002")
        },
        "status_histories.property_id:mismatch": {
            "status_history": replace(own.status_history, property_id="prop-other")
        },
    }
    for violation, part in mixed.items():
        enrichment = replace(own, **part)
        with pytest.raises(MarketDataValidationError) as exc:
            _round12_intake(bridge, enrichment)
        assert exc.value.details["integrity_violations"] == [violation]
        draft = SimpleNamespace(property_entity_id=None, listing_observation_id=None)
        with pytest.raises(MarketDataValidationError) as exc:
            bridge.enrich_candidate_site(draft, enrichment)
        assert exc.value.details["integrity_violations"] == [violation]
        assert draft == SimpleNamespace(property_entity_id=None, listing_observation_id=None)

    draft = SimpleNamespace(property_entity_id=None, listing_observation_id=None)
    bridge.enrich_candidate_site(draft, own)
    assert (draft.property_entity_id, draft.listing_observation_id) == (
        "prop-tw-001",
        "list-obs-001",
    )
    assert _round12_intake(bridge, own)["address_raw"] == "No. 1, Sec. 5, Xinyi Rd."


# ===========================================================================
# Round 20: evidence is admitted by one rule, and unusable domains carry no values
# ===========================================================================


def _round20_draft(tenant_id="", *, address_tenant_id=None):
    from modules.listing.domain.models import CandidateSiteDraft
    from shared.domain import AddressLocation, CandidateSite, Listing

    listing = Listing(listing_id="listing-001", rent_amount=65000.0, tenant_id=tenant_id)
    address = AddressLocation(
        address_id="addr-001",
        normalized_address="No. 1, Sec. 5, Xinyi Rd.",
        tenant_id=tenant_id if address_tenant_id is None else address_tenant_id,
    )
    return CandidateSiteDraft(
        listing=listing,
        address=address,
        candidate_site=CandidateSite(
            candidate_site_id="cand-001", listing_id="listing-001", address_id="addr-001"
        ),
        rent_benchmark_median=1.0,
        observation_metadata={"kept": True},
    )


def _assert_draft_refused(bridge, enrichment, draft, error, violations):
    before = copy.deepcopy(draft)
    with pytest.raises(error) as exc:
        bridge.enrich_candidate_site(draft, enrichment)
    assert exc.value.details["integrity_violations"] == violations
    assert draft == before
    assert draft.to_card_dict() == before.to_card_dict()


def test_round20_candidate_draft_only_takes_evidence_of_its_own_tenant(
    sample_property_observation_payload, site_reviewer_principal
):
    from modules.listing.application.platform_bridge import ObservationEnrichment
    from packages.oday_data_product_contracts_client.models.property_observation import (
        RentBenchmark,
    )

    base = sample_property_observation_payload
    facade, bridge, _ = _round12_stack([base])
    scope = {"tenant_id": "tenant-alpha", "principal": site_reviewer_principal}
    own = bridge.reconcile_observation_for_listing(listing_id="list-obs-001", **scope)
    benchmark = RentBenchmark(
        benchmark_id="bench-001",
        confidence_pct=90.0,
        created_at="2026-08-14T00:00:00Z",
        median_rent_per_ping=2400.0,
        p25_rent_per_ping=2000.0,
        p75_rent_per_ping=3000.0,
        period_year_month="2026-08",
        sample_count=12,
        updated_at="2026-08-14T00:00:00Z",
        metadata={"tenant_id": "tenant-alpha"},
    )
    parts = {
        "whole": own,
        "benchmark": ObservationEnrichment(
            property_entity=replace(own.property_entity, metadata={}), rent_benchmark=benchmark
        ),
        "observation": ObservationEnrichment(listing_observation=own.listing_observation),
        "property": ObservationEnrichment(
            property_entity=facade.get_property_entity("prop-tw-001", **scope)
        ),
        "document": replace(
            own,
            listing_observation=replace(own.listing_observation, metadata={}),
            property_entity=None,
        ),
    }
    for name, enrichment in parts.items():
        for draft in (
            _round20_draft("tenant-beta"),
            _round20_draft("tenant-beta", address_tenant_id=""),
            _round20_draft("", address_tenant_id="tenant-beta"),
            _round20_draft("tenant-alpha", address_tenant_id="tenant-beta"),
        ):
            _assert_draft_refused(
                bridge, enrichment, draft, MarketDataAuthorizationError, ["tenant_id:conflict"]
            )
        draft = _round20_draft("tenant-alpha")
        assert bridge.enrich_candidate_site(draft, enrichment) is draft
        assert draft.property_entity_id == "prop-tw-001", name
        assert draft.observation_metadata["is_evidentiary"] is True
    # The intake entry answers the same evidence the same way.
    with pytest.raises(MarketDataAuthorizationError) as exc:
        bridge.create_evidentiary_intake_payload(own.listing_observation, tenant_id="tenant-beta")
    assert exc.value.details["integrity_violations"] == ["tenant_id:conflict"]


def test_round20_candidate_draft_refuses_a_listing_with_conflicting_documents(
    sample_property_observation_payload, site_reviewer_principal
):
    from modules.listing.application.platform_bridge import ObservationEnrichment

    base = sample_property_observation_payload
    doc = _round12_doc(base, "listing_observations", "properties")
    doc["knowledge_as_of"] = doc["created_at"] = "2026-08-14T00:00:00Z"
    scope = {"tenant_id": "tenant-alpha", "principal": site_reviewer_principal}

    def published(at):
        related = _round12_doc(base, history=_round12_history("ACTIVE", at=at))
        related["created_at"] = related["knowledge_as_of"] = at
        _, bridge, _ = stack = _round12_stack([doc, related])
        return bridge, stack[0].get_property_observation_document("prop-r12-0", **scope)

    bridge, document = published(_FUTURE)
    observation = document.listing_observations[0]
    conflicts = observation.metadata["evidence_conflicts"]
    assert conflicts
    unmarked = replace(observation, metadata={"tenant_id": "tenant-alpha"})
    for listing_observation in (observation, unmarked):
        enrichment = ObservationEnrichment(
            property_entity=document.properties[0],
            listing_observation=listing_observation,
            observation_document=document,
        )
        _assert_draft_refused(
            bridge,
            enrichment,
            _round20_draft("tenant-alpha"),
            MarketDataValidationError,
            list(conflicts),
        )
    with pytest.raises(MarketDataValidationError) as exc:
        bridge.create_evidentiary_intake_payload(observation, tenant_id="tenant-alpha")
    assert exc.value.details["integrity_violations"] == list(conflicts)

    # The same documents without the conflict enrich the draft.
    bridge, document = published("2026-08-14T00:00:00Z")
    draft = _round20_draft("tenant-alpha")
    bridge.enrich_candidate_site(
        draft,
        ObservationEnrichment(
            property_entity=document.properties[0],
            listing_observation=document.listing_observations[0],
            observation_document=document,
        ),
    )
    assert (draft.property_entity_id, draft.listing_observation_id) == (
        "prop-tw-001",
        "list-obs-001",
    )


@pytest.mark.parametrize("told_by", ["observation", "history", "document", "document_history"])
def test_round20_candidate_draft_refuses_a_listing_withdrawn_anywhere_in_its_evidence(
    sample_property_observation_payload, site_reviewer_principal, told_by
):
    base = sample_property_observation_payload
    _, bridge, _ = _round12_stack([base])
    scope = {"tenant_id": "tenant-alpha", "principal": site_reviewer_principal}
    own = bridge.reconcile_observation_for_listing(listing_id="list-obs-001", **scope)
    history = PropertyObservationDocument.from_dict(
        _round12_doc(base, history=_round12_history("REMOVED"))
    ).status_histories[0]
    withdrawn = replace(own.listing_observation, listing_status=ListingStatus.REMOVED)
    document = own.observation_document
    enrichment = {
        "observation": replace(own, listing_observation=withdrawn),
        "history": replace(own, status_history=history),
        "document": replace(
            own, observation_document=replace(document, listing_observations=[withdrawn])
        ),
        "document_history": replace(
            own, observation_document=replace(document, status_histories=[history])
        ),
    }[told_by]
    _assert_draft_refused(
        bridge,
        enrichment,
        _round20_draft("tenant-alpha"),
        MarketDataValidationError,
        ["listing_status:withdrawn_or_inactive"],
    )
    draft = _round20_draft("tenant-alpha")
    bridge.enrich_candidate_site(draft, own)
    assert draft.listing_observation_id == "list-obs-001"


_ROUND20_RENT = {
    "mean_rent_per_ping": 2500.0,
    "median_rent_per_ping": 2400.0,
    "p25_rent_per_ping": 2000.0,
    "p75_rent_per_ping": 3000.0,
}
_ROUND20_PEOPLE = {
    "total_population": 5000.0,
    "male_population": 2400.0,
    "female_population": 2600.0,
    "household_count": 1800.0,
    "density_per_sq_km": 10.0,
    "daytime_population_ratio": 1.2,
    "age_distribution": {"20-39": 0.4},
}
_ROUND20_COMPETITORS = {
    "active_competitors": 0,
    "total_competitors": 2,
    "average_capacity": 12.0,
    "total_capacity": 24.0,
    "competitor_density_per_sq_km": 1.0,
    "brands_present": ["BrandA"],
    "stores_by_brand": {"BrandA": 2},
    "stores_by_category": {"convenience": 2},
    "price_tier_distribution": {"LOW": 2},
}
_ROUND20_MOBILITY = {
    "activity_population": 3000.0,
    "resident_population": 2000.0,
    "visitor_population": 100.0,
    "worker_population": 1500.0,
    "dwell_time_minutes": 45.0,
    "hourly_distribution": {"08": 0.2},
    "dominant_archetype": "OFFICE",
}
_ROUND20_TRAFFIC = {
    "hourly_volume_vph": 1200,
    "mean_speed_kph": 30.0,
    "speed_ratio": 0.8,
    "level_of_service": "B",
    "motorcycle_hourly_volume": 400,
    "motorcycle_ratio": 0.3,
    "scooter_density_level": "HIGH",
    "parking_facilities_count": 0,
    "total_parking_spaces": 10,
    "transit_daily_boardings": 100,
    "transit_lines_count": 1,
    "transit_stops_count": 2,
}
_ROUND20_MEASURES = {
    "site": {
        "demand": ("DEMOGRAPHICS", _ROUND20_PEOPLE),
        "poi": (
            "POI",
            {
                "total_poi_count": 0,
                "convenience_stores_count": 3,
                "commercial_centers_count": 1,
                "transit_stations_count": 1,
                "schools_count": 1,
                "hospitals_count": 1,
                "restaurants_count": 1,
                "density_per_sq_km": 5.0,
                "poi_by_category": {"school": 1},
            },
        ),
        "competitor": ("COMPETITOR", _ROUND20_COMPETITORS),
        "rent": ("RENT", _ROUND20_RENT),
        "listing": (
            "LISTING",
            {
                "active_listings_count": 0,
                "average_area_ping": 30.0,
                "mean_asking_rent_per_ping": 2600.0,
                "median_asking_rent_per_ping": 2500.0,
                "p25_asking_rent_per_ping": 2100.0,
                "p75_asking_rent_per_ping": 3100.0,
                "median_days_on_market": 12.0,
                "listings_by_property_type": {"STOREFRONT": 1},
            },
        ),
        "mobility": ("MOBILITY", _ROUND20_MOBILITY),
        "traffic": ("TRANSPORT", _ROUND20_TRAFFIC),
        "event": (
            "EVENTS",
            {
                "active_events_count": 0,
                "upcoming_events_count": 2,
                "events_by_type": {"FESTIVAL": 1},
                "events": [
                    {
                        "event_id": "ev-001",
                        "event_type": "STORE_OPENING",
                        "start_date": "2026-08-01",
                        "status": "ACTIVE",
                        "title": "Opening",
                        "confidence": 0.9,
                    }
                ],
            },
        ),
    },
    "catchment": {
        "demographics": ("DEMOGRAPHICS", _ROUND20_PEOPLE),
        "competitors": ("COMPETITOR", _ROUND20_COMPETITORS),
        "rent": ("RENT", _ROUND20_RENT),
        "mobility": ("MOBILITY", _ROUND20_MOBILITY),
        "traffic": ("TRANSPORT", _ROUND20_TRAFFIC),
    },
}


@pytest.mark.parametrize(
    "product,attr", [(product, attr) for product, attrs in _ROUND20_MEASURES.items() for attr in attrs]
)
def test_round20_unusable_domain_carries_no_measure_whatever_its_status(
    request, product, attr
):
    """A status beside the values does not turn withheld values into a gap."""
    domain, measures = _ROUND20_MEASURES[product][attr]
    fixture, contract_id, section = {
        "site": ("sample_site_context_payload", "emgi.site-market-context.v1", "contexts"),
        "catchment": ("sample_catchment_profile_payload", "emgi.catchment-profile.v1", "profiles"),
    }[product]
    base = request.getfixturevalue(fixture)

    def read(values, *, status, state="withheld"):
        payload = copy.deepcopy(base)
        item = payload[section][0]
        payload[section] = [item]
        item["coverage"] = {
            "overall_readiness": "usable_with_gaps",
            "domain_coverage": {domain: state} if state else {},
            "domain_freshness": {},
            "has_gaps": True,
            "readiness_reasons": [],
        }
        item[attr] = {"status": status, **values}
        if status != "available":
            item[attr]["unavailable_reason"] = "SOURCE_WITHHELD"
        assert _raw_schema_errors(contract_id, payload) == []
        transport = InMemoryDataPlatformTransport()
        transport.store_document(contract_id, "doc-r20", payload)
        facade = MarketDataFacade(client=DataPlatformClient(transport=transport), enforce_auth=False)
        if product == "site":
            return facade.get_site_market_context(
                item["identity"]["site_id"], period_key=item["period_key"], tenant_id="tenant-alpha"
            )
        return facade.get_catchment_profile(
            item["profile_id"], period_key=item["period_key"], tenant_id="tenant-alpha"
        )

    # Everything the pin lets this domain say about the market is covered here.
    model = type(getattr(read({}, status="unavailable"), attr))
    assert set(measures) == {item.name for item in fields(model)} - _DOMAIN_SUPPORT_FIELDS
    for name, value in measures.items():
        for status, state in (
            ("unavailable", "withheld"),
            ("partial", "withheld"),
            ("unavailable", "quarantined"),
            ("unavailable", None),
        ):
            with pytest.raises(MarketDataValidationError) as exc:
                read({name: value}, status=status, state=state)
            assert exc.value.details["integrity_violations"] == [
                f"{attr}:populated_when_unusable"
            ], (name, status, state)

    gap = getattr(read({}, status="unavailable"), attr)
    assert (gap.status.value, gap.unavailable_reason) == ("unavailable", "SOURCE_WITHHELD")
    usable = getattr(read(measures, status="partial", state="partial"), attr)
    assert all(getattr(usable, name) == value for name, value in measures.items() if name != "events")
    assert len(getattr(usable, "events", ())) == len(measures.get("events", ()))


def test_round20_unusable_zone_aggregate_carries_no_measure(sample_cell_profile_payload):
    def read(**rent):
        payload = copy.deepcopy(sample_cell_profile_payload)
        cell = payload["cells"][0]
        payload["zones"] = [
            {
                "zone_id": "zone-001",
                "zone_name": "Xinyi",
                "h3_resolution": 9,
                "h3_cells": [cell["h3_index"]],
                "total_cells_count": 1,
                "period_grain": "MONTHLY",
                "period_key": "2026-08",
                "aggregated_demographics": cell["demographics"],
                "aggregated_competitors": cell["competitors"],
                "aggregated_mobility": cell["mobility"],
                "aggregated_rent": {"sample_count": 10, **rent},
                "zone_coverage": {
                    "overall_readiness": "usable_with_gaps",
                    "domain_coverage": {"RENT": "withheld"},
                    "has_gaps": True,
                },
                "source_support": cell["source_support"],
            }
        ]
        assert _raw_schema_errors("emgi.market-cell-profile.v1", payload) == []
        transport = InMemoryDataPlatformTransport()
        transport.store_document("emgi.market-cell-profile.v1", "mcp-r20", payload)
        return DataPlatformClient(transport=transport).get_market_cell_profile_document("mcp-r20")

    for name, value in _ROUND20_RENT.items():
        with pytest.raises(DataPlatformValidationError) as exc:
            read(**{name: value})
        assert exc.value.details["integrity_violations"] == [
            "aggregated_rent:populated_when_unusable"
        ]
    assert read().zones[0].aggregated_rent.sample_count == 10


class _UnfilteredTransport(InMemoryDataPlatformTransport):
    """A transport that returns the stored document whatever the query asks for."""

    def fetch_document(self, contract_id, *, document_id=None, params=None):
        return super().fetch_document(contract_id, document_id=document_id, params=None)


@pytest.mark.parametrize("by_document_id", [False, True])
@pytest.mark.parametrize("product", ["site_market_context", "market_cell_profile", "catchment_profile"])
def test_round20_whole_documents_are_held_to_the_requested_period(
    request, expansion_principal, product, by_document_id
):
    fixture = {
        "site_market_context": "sample_site_context_payload",
        "market_cell_profile": "sample_cell_profile_payload",
        "catchment_profile": "sample_catchment_profile_payload",
    }[product]
    payload = request.getfixturevalue(fixture)
    contract_id = f"emgi.{product.replace('_', '-')}.v1"
    assert _raw_schema_errors(contract_id, payload) == []
    grain, key = payload["period_grain"], payload["period_key"]
    for transport in (_UnfilteredTransport(), InMemoryDataPlatformTransport()):
        transport.store_document(contract_id, "doc-r20", payload)
        facade = MarketDataFacade(transport=transport, enforce_auth=True)
        read = getattr(facade, f"get_{product}_document")
        scope = {"tenant_id": "tenant-alpha", "principal": expansion_principal}
        document_id = "doc-r20" if by_document_id else None
        for period in (
            {"period_grain": grain, "period_key": "1999-01"},
            {"period_grain": "NIGHT", "period_key": key},
            {"period_key": "1999-01"},
            {"period_grain": "NIGHT"},
        ):
            with pytest.raises(MarketDataNotFoundError):
                read(document_id, **period, **scope)
        for period in ({"period_grain": grain, "period_key": key}, {"period_grain": grain}, {}):
            assert read(document_id, **period, **scope).period_key == key


# ===========================================================================
# Round 21: a draft enriched in steps stays about one property of one tenant
# ===========================================================================


def _round21_two_properties(base, principal):
    """(bridge, evidence of the listing, evidence of another property), read one by one."""
    _, bridge, _ = _round12_stack(
        [base, _round19_property_document(base, "tenant-alpha", property_id="prop-other")]
    )
    scope = {"tenant_id": "tenant-alpha", "principal": principal}
    listed = bridge.reconcile_observation_for_listing(listing_id="list-obs-001", **scope)
    other = bridge.reconcile_observation_for_listing(property_id="prop-other", **scope)
    assert (listed.property_id, other.property_id) == ("prop-tw-001", "prop-other")
    assert other.listing_observation is None
    return bridge, listed, other


@pytest.mark.parametrize("tenant_id", ["tenant-alpha", ""])
def test_round21_later_evidence_cannot_move_a_draft_to_another_property(
    sample_property_observation_payload, site_reviewer_principal, tenant_id
):
    bridge, listed, other = _round21_two_properties(
        sample_property_observation_payload, site_reviewer_principal
    )
    for first, second in ((listed, other), (other, listed)):
        draft = bridge.enrich_candidate_site(_round20_draft(tenant_id), first)
        _assert_draft_refused(
            bridge, second, draft, MarketDataValidationError, ["properties.property_id:mismatch"]
        )
        assert draft.property_entity_id == first.property_id

    # A draft naming a listing but not its property cannot vouch for this one either.
    draft = _round20_draft(tenant_id)
    draft.listing_observation_id = "list-obs-001"
    _assert_draft_refused(
        bridge, other, draft, MarketDataValidationError, ["properties.property_id:mismatch"]
    )

    # Evidence of the same property may still arrive in steps, in any order.
    own_property = replace(listed, listing_observation=None, status_history=None)
    for steps in ((listed, own_property), (own_property, listed), (listed, listed)):
        draft = _round20_draft(tenant_id)
        for step in steps:
            bridge.enrich_candidate_site(draft, step)
        card = draft.to_card_dict()
        assert (card["propertyId"], card["listingObsId"]) == ("prop-tw-001", "list-obs-001")
    alone = bridge.enrich_candidate_site(_round20_draft(tenant_id), other).to_card_dict()
    assert alone["propertyId"] == "prop-other"
    assert "listingObsId" not in alone


def test_round21_evidence_of_two_tenants_is_refused_for_a_draft_stating_none(
    sample_property_observation_payload, site_reviewer_principal, foreign_tenant_principal
):
    from modules.listing.application.platform_bridge import ObservationEnrichment

    base = sample_property_observation_payload
    facade, bridge, _ = _round12_stack([base, _round19_property_document(base, "tenant-beta")])
    own = bridge.reconcile_observation_for_listing(
        listing_id="list-obs-001", tenant_id="tenant-alpha", principal=site_reviewer_principal
    )
    foreign = facade.get_property_entity(
        "prop-tw-001", tenant_id="tenant-beta", principal=foreign_tenant_principal
    )
    conflict = (MarketDataAuthorizationError, ["tenant_id:conflict"])
    for tenant_id in ("", "tenant-alpha", "tenant-beta"):
        _assert_draft_refused(
            bridge, replace(own, property_entity=foreign), _round20_draft(tenant_id), *conflict
        )

    # Nor may the second tenant follow in a step of its own.
    alone = ObservationEnrichment(property_entity=foreign)
    for first, second in ((own, alone), (alone, own)):
        draft = bridge.enrich_candidate_site(_round20_draft(), first)
        _assert_draft_refused(bridge, second, draft, *conflict)
        # Evidence stating no tenant neither conflicts nor makes the draft forget.
        unowned = ObservationEnrichment(property_entity=replace(foreign, metadata={}))
        bridge.enrich_candidate_site(draft, unowned)
        _assert_draft_refused(bridge, second, draft, *conflict)

    # One tenant's evidence enriches the draft without a tenant being written to it.
    draft = bridge.enrich_candidate_site(_round20_draft(), own)
    assert draft.observation_metadata["is_evidentiary"] is True
    assert (draft.listing.tenant_id, draft.address.tenant_id) == ("", "")


# ===========================================================================
# Round 22: evidence of a property also speaks for the listing a draft holds
# ===========================================================================


def _round22_two_listings(base, status, *, told_by="observation"):
    """Two listings at one property, the one drafts hold in ``status``."""
    document = _round12_doc(base, "properties", "listing_observations")
    held = document["listing_observations"][0]
    document["listing_observations"].append({**copy.deepcopy(held), "listing_obs_id": "list-obs-002"})
    if told_by == "observation":
        held["listing_status"] = status
    else:
        document["status_histories"] = [_round12_history(status)]
        if told_by == "history_alone":
            document["listing_observations"][0]["listing_obs_id"] = "list-obs-003"
    assert _raw_schema_errors(_PROP_OBS, document) == []
    return document


@pytest.mark.parametrize("told_by", ["observation", "history", "history_alone"])
@pytest.mark.parametrize("status", ["RENTED", "REMOVED", "EXPIRED", "DELISTED", "OFF_MARKET"])
def test_round22_property_evidence_cannot_keep_a_listing_it_withdraws(
    sample_property_observation_payload, site_reviewer_principal, status, told_by
):
    scope = {"tenant_id": "tenant-alpha", "principal": site_reviewer_principal}

    def read(document, **target):
        _, bridge, _ = _round12_stack([document])
        return bridge, bridge.reconcile_observation_for_listing(**target, **scope)

    bridge, own = read(sample_property_observation_payload, listing_id="list-obs-001")

    def held_draft():
        return bridge.enrich_candidate_site(_round20_draft("tenant-alpha"), own)

    _, later = read(
        _round22_two_listings(sample_property_observation_payload, status, told_by=told_by),
        property_id="prop-tw-001",
    )
    assert later.listing_observation is None
    _assert_draft_refused(
        bridge,
        later,
        held_draft(),
        MarketDataValidationError,
        ["listing_status:withdrawn_or_inactive"],
    )
    # A draft that holds no listing takes the property, and so does one whose
    # listing is still offered.
    empty = bridge.enrich_candidate_site(_round20_draft("tenant-alpha"), later)
    assert (empty.property_entity_id, empty.listing_observation_id) == ("prop-tw-001", None)
    _, active = read(
        _round22_two_listings(sample_property_observation_payload, "ACTIVE", told_by=told_by),
        property_id="prop-tw-001",
    )
    kept = bridge.enrich_candidate_site(held_draft(), active)
    assert kept.listing_observation_id == "list-obs-001"
    assert kept.observation_metadata["reconciled_at"] == active.reconciled_at.isoformat()


@pytest.mark.parametrize("reverse", [False, True])
@pytest.mark.parametrize("told_by", ["observation", "history"])
def test_round22_held_listing_withdrawn_in_a_document_that_is_not_handed_over(
    sample_property_observation_payload, site_reviewer_principal, told_by, reverse
):
    """The property's own document need not be the one that says its listing is gone."""
    base = sample_property_observation_payload
    scope = {"tenant_id": "tenant-alpha", "principal": site_reviewer_principal}

    def read(status):
        one = _round12_doc(base, "listing_observations")
        two = copy.deepcopy(one)
        two["listing_observations"][0]["listing_obs_id"] = "list-obs-002"
        docs = [_round12_doc(base, "properties"), one, two]
        if told_by == "observation":
            one["listing_observations"][0]["listing_status"] = status
        else:
            docs.append(_round12_doc(base, history=_round12_history(status)))
        _, bridge, _ = _round12_stack(docs[::-1] if reverse else docs)
        return bridge, bridge.reconcile_observation_for_listing(property_id="prop-tw-001", **scope)

    _, bridge, _ = _round12_stack([base])
    own = bridge.reconcile_observation_for_listing(listing_id="list-obs-001", **scope)
    bridge, gone = read("RENTED")
    assert gone.listing_observation is None
    assert gone.observation_document.listing_observations == []
    draft = bridge.enrich_candidate_site(_round20_draft("tenant-alpha"), own)
    _assert_draft_refused(
        bridge, gone, draft, MarketDataValidationError, ["listing_status:withdrawn_or_inactive"]
    )
    bridge, offered = read("ACTIVE")
    assert bridge.enrich_candidate_site(draft, offered).listing_observation_id == "list-obs-001"


def test_round22_property_evidence_cannot_contradict_the_listing_a_draft_holds(
    sample_property_observation_payload, site_reviewer_principal
):
    _, bridge, _ = _round12_stack([sample_property_observation_payload])
    own = bridge.reconcile_observation_for_listing(
        listing_id="list-obs-001", tenant_id="tenant-alpha", principal=site_reviewer_principal
    )
    document = own.observation_document
    held = document.listing_observations[0]

    def later(observation):
        return replace(
            own,
            listing_observation=None,
            status_history=None,
            observation_document=replace(document, listing_observations=[observation]),
        )

    for observation, violation in (
        (
            replace(held, metadata={**held.metadata, "evidence_conflicts": ["properties:ambiguous_target"]}),
            "properties:ambiguous_target",
        ),
        (replace(held, property_id="prop-other"), "properties.property_id:mismatch"),
    ):
        draft = bridge.enrich_candidate_site(_round20_draft("tenant-alpha"), own)
        _assert_draft_refused(
            bridge, later(observation), draft, MarketDataValidationError, [violation]
        )
    assert bridge.enrich_candidate_site(draft, later(held)).listing_observation_id == "list-obs-001"
