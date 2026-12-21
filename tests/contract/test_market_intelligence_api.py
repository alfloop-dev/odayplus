"""Contract and integration tests for Market Intelligence BFF API and Product Authorization.

Contract: `odayplus.market-intelligence-api.v2`.
Task ID: `ODP-API-001`.

Acceptance Criteria:
1. Expose market cells, site context, compare, evidence, coverage, data gaps and acquisition plans.
2. Apply product authorization and return readiness/missingness explicitly.
"""

from __future__ import annotations

import copy
import itertools
import json
import random
import shutil
import time
from dataclasses import replace
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any
from uuid import uuid4

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from jsonschema import Draft202012Validator

from apps.api.app.routes.market_intelligence import create_market_intelligence_router
from modules.external_data.application.market_data_facade import MarketDataFacade
from modules.external_data.infrastructure.data_platform_client import (
    DataPlatformClient,
    InMemoryDataPlatformTransport,
)
from modules.market_intelligence_api import (
    ALLOWED_MARKET_INTELLIGENCE_ROLES,
    CONTRACT_CATEGORY,
    CONTRACT_ID,
    CONTRACT_VERSION,
    REQUIRED_CONTRACTS,
    CandidateCellSummary,
    CandidateSiteSummary,
    CoverageFilter,
    DataPlatformMarketIntelligenceRepository,
    MarketIntelligenceNotFoundError,
    MarketIntelligenceService,
)
from packages.oday_data_product_contracts_client.models.market_cell_profile import (
    MarketCellProfile,
)
from packages.oday_data_product_contracts_client.models.site_market_context import (
    SiteMarketContext,
)
from shared.auth import (
    Role,
)
from shared.auth.engine import AuthorizationEngine

OPENAPI_PATH = (
    Path(__file__).resolve().parents[2]
    / "packages"
    / "schemas"
    / "openapi"
    / "market_intelligence"
    / "openapi.json"
)

TENANT_ALPHA = "00000000-0000-0000-0000-000000000001"
TENANT_BETA = "00000000-0000-0000-0000-000000000002"

HEADERS_EXPANSION_ALPHA = {
    "x-subject-id": "00000000-0000-0000-0000-000000000101",
    "x-tenant-id": TENANT_ALPHA,
    "x-roles": "expansion_user,site_reviewer",
    "x-operator-role": "expansion-manager",
}

HEADERS_EXPANSION_BETA = {
    "x-subject-id": "00000000-0000-0000-0000-000000000201",
    "x-tenant-id": TENANT_BETA,
    "x-roles": "expansion_user,site_reviewer",
    "x-operator-role": "expansion-manager",
}

HEADERS_ADMIN_ALPHA = {
    "x-subject-id": "00000000-0000-0000-0000-000000000001",
    "x-tenant-id": TENANT_ALPHA,
    "x-roles": "platform_admin",
    "x-operator-role": "admin",
}

HEADERS_UNAUTHORIZED_ROLE = {
    "x-subject-id": "00000000-0000-0000-0000-000000000999",
    "x-tenant-id": TENANT_ALPHA,
    "x-roles": "guest_viewer",
}


@pytest.fixture
def sample_site_context_payload() -> dict[str, Any]:
    return {
        "contract_version": "emgi.site-market-context.v1",
        "document_id": "smc-doc-001",
        "product_version": "0.4.1",
        "generated_at": "2026-08-14T00:00:00Z",
        "period_grain": "MONTHLY",
        "period_key": "2026-08",
        "tenant_id": TENANT_ALPHA,
        "source_support": {
            "source_dataset_ids": ["ds-1"],
            "observation_count": 100,
            "sample_count": 100,
            "first_observed_at": "2026-01-01T00:00:00Z",
            "last_observed_at": "2026-08-14T00:00:00Z",
        },
        "contexts": [
            {
                "context_id": "smc-ctx-001",
                "period_grain": "MONTHLY",
                "period_key": "2026-08",
                "identity": {
                    "site_id": "site-taipei-001",
                    "site_name": "Taipei Xinyi Flagship #1",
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
                    "source_support": {
                        "observation_count": 50000,
                        "sample_count": 50000,
                        "source_dataset_ids": ["ds-demand"],
                        "uncertainty_pct": 5.0,
                    },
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
                    "brands_present": ["BrandA", "BrandB"],
                    "stores_by_brand": {"BrandA": 5, "BrandB": 3},
                    "stores_by_category": {"laundromat": 8},
                    "source_support": {
                        "observation_count": 8,
                        "sample_count": 8,
                        "source_dataset_ids": ["ds-competitor"],
                        "uncertainty_pct": 10.0,
                    },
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
                    "mean_asking_rent_per_ping": 2600.0,
                    "median_asking_rent_per_ping": 2500.0,
                    "average_area_ping": 30.0,
                },
                "mobility": {
                    "status": "available",
                    "activity_population": 15000,
                },
                "traffic": {
                    "status": "available",
                    "hourly_volume_vph": 1200,
                },
                "event": {
                    "status": "available",
                    "active_events_count": 3,
                    "events": [],
                },
                "coverage": {
                    "overall_readiness": "ready",
                    "domain_coverage": {
                        "DEMOGRAPHICS": "complete",
                        "RENT": "complete",
                        "POI": "complete",
                        "COMPETITOR": "complete",
                    },
                    "domain_freshness": {
                        "DEMOGRAPHICS": "fresh",
                        "TRANSPORT": "stale",
                        "EVENTS": "unknown",
                    },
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
                "component_manifest_refs": [
                    {
                        "component_id": "comp-geo-001",
                        "component_kind": "GEOGRAPHY",
                        "contract_id": "emgi.geo.v1",
                        "sha256": "e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855",
                    }
                ],
            },
            {
                "context_id": "smc-ctx-002",
                "period_grain": "MONTHLY",
                "period_key": "2026-08",
                "identity": {
                    "site_id": "site-taipei-002",
                    "site_name": "Taipei Daan Candidate #2",
                    "latitude": 25.026,
                    "longitude": 121.543,
                    "primary_h3_index": "89283082813ffff",
                    "h3_resolution": 9,
                    "district": "Daan",
                    "county": "Taipei City",
                },
                "catchment": {
                    "catchment_id": "cat-002",
                    "travel_mode": "pedestrian",
                    "cutoff_seconds": 600,
                    "routing_engine": "valhalla",
                    "graph_version": "v1.0",
                    "status": "available",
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
                    "total_population": 35000.0,
                    "male_population": 17000.0,
                    "female_population": 18000.0,
                    "household_count": 12000.0,
                    "density_per_sq_km": 800.0,
                    "daytime_population_ratio": 1.1,
                },
                "poi": {
                    "status": "available",
                    "total_poi_count": 300,
                    "convenience_stores_count": 12,
                    "commercial_centers_count": 2,
                    "transit_stations_count": 2,
                    "schools_count": 4,
                    "hospitals_count": 1,
                    "density_per_sq_km": 30.0,
                },
                "competitor": {
                    "status": "available",
                    "total_competitors": 4,
                    "active_competitors": 3,
                    "competitor_density_per_sq_km": 0.8,
                    "brands_present": ["BrandC"],
                    "stores_by_brand": {"BrandC": 3},
                    "stores_by_category": {"laundromat": 3},
                },
                "rent": {
                    "status": "unavailable",
                    "mean_rent_per_ping": None,
                    "median_rent_per_ping": None,
                    "p25_rent_per_ping": None,
                    "p75_rent_per_ping": None,
                    "sample_count": 0,
                    "confidence_pct": None,
                    "unavailable_reason": "NO_RENT_TRANSACTIONS_IN_RADIUS",
                },
                "listing": {
                    "status": "available",
                    "active_listings_count": 5,
                    "mean_asking_rent_per_ping": 2100.0,
                    "average_area_ping": 25.0,
                },
                "mobility": {
                    "status": "available",
                    "activity_population": 10000,
                },
                "traffic": {
                    "status": "available",
                    "hourly_volume_vph": 800,
                },
                "event": {
                    "status": "available",
                    "active_events_count": 1,
                    "events": [],
                },
                "coverage": {
                    "overall_readiness": "usable_with_gaps",
                    "domain_coverage": {"DEMOGRAPHICS": "complete", "RENT": "missing"},
                    "domain_freshness": {
                        "DEMOGRAPHICS": "fresh",
                        "TRANSPORT": "fresh",
                        "EVENTS": "stale",
                    },
                    "has_gaps": True,
                    "readiness_reasons": [
                        {
                            "code": "MISSING_RENT_OBSERVATIONS",
                            "detail": "No commercial rent transactions observed within catchment",
                            "severity": "degrading",
                            "domain": "rent",
                        }
                    ],
                },
                "source_support": {
                    "source_dataset_ids": ["ds-1"],
                    "observation_count": 50,
                    "sample_count": 50,
                    "first_observed_at": "2026-01-01T00:00:00Z",
                    "last_observed_at": "2026-08-14T00:00:00Z",
                },
                "component_manifest_refs": [],
            },
        ],
    }


@pytest.fixture
def sample_market_cell_payload() -> dict[str, Any]:
    return {
        "contract_version": "emgi.market-cell-profile.v1",
        "profile_id": "mcp-doc-001",
        "product_version": "0.4.1",
        "generated_at": "2026-08-14T00:00:00Z",
        "period_grain": "MONTHLY",
        "period_key": "2026-08",
        "tenant_id": TENANT_ALPHA,
        "h3_resolution": 9,
        "source_support": {
            "source_dataset_ids": ["ds-cell"],
            "observation_count": 50,
            "sample_count": 50,
            "first_observed_at": "2026-01-01T00:00:00Z",
            "last_observed_at": "2026-08-14T00:00:00Z",
        },
        "cells": [
            {
                "cell_id": "8928308280fffff",
                "h3_index": "8928308280fffff",
                "h3_resolution": 9,
                "period_grain": "MONTHLY",
                "period_key": "2026-08",
                "admin_code": "63000010",
                "county": "Taipei City",
                "district": "Xinyi",
                "demographics": {
                    "total_population": 12000.0,
                    "household_count": 4500.0,
                },
                "competitors": {
                    "total_competitors": 3,
                    "active_competitors": 2,
                    "brands_present": ["BrandA"],
                    "stores_by_brand": {"BrandA": 2},
                    "stores_by_category": {"laundromat": 2},
                },
                "rent": {
                    "mean_rent_per_ping": 2800.0,
                    "median_rent_per_ping": 2700.0,
                    "sample_count": 10,
                    "confidence_pct": 95.0,
                },
                "mobility": {
                    "activity_population": 3000,
                },
                "coverage": {
                    "overall_readiness": "ready",
                    "domain_coverage": {"GEOGRAPHY": "complete"},
                    "domain_freshness": {
                        "DEMOGRAPHICS": "fresh",
                        "TRANSPORT": "stale",
                        "EVENTS": "unknown",
                    },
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
    }


@pytest.fixture
def sample_coverage_surface_payload() -> dict[str, Any]:
    return {
        "contract_version": "emgi.coverage-surface.v1",
        "surface_id": "cov-surface-001",
        "tenant_id": TENANT_ALPHA,
        "domain": "GEOGRAPHY",
        "dataset_ids": ["ds-geo-1"],
        "generated_at": "2026-08-14T00:00:00Z",
        "product_version": "0.4.1",
        "readiness": "ready",
        "readiness_reasons": [
            {"code": "complete_coverage", "severity": "informational", "detail": "complete"}
        ],
        "scope_principal_id": "principal-sys",
        "spatial_grain": "h3_cell",
        "temporal_grain": "month",
        "store_timezone": "Asia/Taipei",
        "cells": [
            {
                "cell_id": "8928308280fffff",
                "h3_index": "8928308280fffff",
                "state": "complete",
                "readiness": "ready",
                "is_complete": True,
                "negative_evidence_valid": True,
                "observed_count": 150,
                "expected_count": 160,
                "freshness_state": "fresh",
                "admin_code": "63000010",
                "reasons": [],
            }
        ],
        "state_breakdown": {
            "complete": 12,
            "empty": 0,
            "partial": 0,
            "saturated": 0,
            "source_error": 0,
            "truncated": 0,
            "unknown": 0,
        },
        "freshness": {
            "evaluated_at": "2026-08-14T00:00:00Z",
            "state": "fresh",
            "stale_cell_count": 0,
            "unknown_cell_count": 0,
        },
        "search_completeness": {
            "complete": 12,
            "partial": 0,
            "refinement_required": False,
            "saturated": 0,
            "saturated_partition_keys": [],
            "source_error": 0,
            "truncated": 0,
            "truncated_partition_keys": [],
            "unknown": 0,
        },
        "blockers": [],
    }


@pytest.fixture
def sample_data_gap_payload() -> dict[str, Any]:
    return {
        "contract_version": "emgi.data-gap.v1",
        "tenant_id": TENANT_ALPHA,
        "generated_at": "2026-08-14T00:00:00Z",
        "surface_id": "cov-surface-001",
        "gaps": [
            {
                "contract_version": "emgi.data-gap.v1",
                "blocking": False,
                "dataset_id": "ds-rent-1",
                "detail": "Sample count below statistical threshold in sub-district",
                "detected_at": "2026-08-14T00:00:00Z",
                "domain": "rent",
                "gap_id": "gap-rent-xinyi-01",
                "gap_kind": "missingness",
                "reason_code": "LOW_SAMPLE_COUNT",
                "remediation": "field_survey_expansion",
                "scope_principal_id": "principal-sys",
                "cell_id": "89283082813ffff",
            }
        ],
    }


@pytest.fixture
def sample_acquisition_plan_payload() -> dict[str, Any]:
    return {
        "plan_id": "plan-acq-001",
        "tenant_id": TENANT_ALPHA,
        "site_context_id": "site-taipei-002",
        "coverage_surface_id": "cov-surface-001",
        "status": "proposed",
        "plan_version": 1,
        "effective_as_of": "2026-08-14T00:00:00Z",
        "knowledge_as_of": "2026-08-14T00:00:00Z",
        "gaps": [
            {
                "gap_id": "gap-rent-xinyi-01",
                "domain": "rent",
                "measure": "mean_rent_per_ping",
                "priority_rank": 1,
                "current_uncertainty_pct": 65.0,
                "expected_uncertainty_reduction_pct": 40.0,
                "decision_sensitivity": 0.85,
                "estimated_cost_units": 500.0,
                "estimated_latency_hours": 48.0,
                "survey_effort_hours": 6.0,
                "quota_units": 10.0,
                "rationale": "Conduct targeted broker survey for commercial leases",
                "recommended_source_ids": ["field_survey_v1"],
            }
        ],
        "experiments": [
            {
                "baseline_uncertainty_pct": 65.0,
                "expected_uplift_pct": 40.0,
                "experiment_id": "exp-001",
                "gap_ids": ["gap-rent-xinyi-01"],
                "hypothesis": "Field survey reduces rental estimate uncertainty",
                "max_cost_units": 500.0,
                "max_latency_hours": 48.0,
                "max_quota_units": 10.0,
                "paid_source": True,
                "prior_value_evidence": True,
                "sample_size": 15,
                "scope": "site",
                "source_id": "field_survey_v1",
                "status": "planned",
                "success_criteria": ["uncertainty_below_30"],
                "survey_effort_hours": 6.0,
            }
        ],
        "policy": {"max_budget_units": 2000.0},
        "metadata": {"created_by": "expansion_team"},
    }


@pytest.fixture
def test_setup(
    sample_site_context_payload: dict[str, Any],
    sample_market_cell_payload: dict[str, Any],
    sample_coverage_surface_payload: dict[str, Any],
    sample_data_gap_payload: dict[str, Any],
    sample_acquisition_plan_payload: dict[str, Any],
) -> tuple[TestClient, MarketIntelligenceService, InMemoryDataPlatformTransport]:
    transport = InMemoryDataPlatformTransport()
    transport.store_document(
        "emgi.site-market-context.v1", "smc-doc-001", sample_site_context_payload
    )
    transport.store_document(
        "emgi.market-cell-profile.v1", "mcp-doc-001", sample_market_cell_payload
    )
    transport.store_document(
        "emgi.coverage-surface.v1", "cov-surface-001", sample_coverage_surface_payload
    )
    transport.store_document("emgi.data-gap.v1", "gap-doc-001", sample_data_gap_payload)
    transport.store_document(
        "emgi.data-acquisition-plan.v1", "plan-acq-001", sample_acquisition_plan_payload
    )

    client = DataPlatformClient(transport=transport)
    auth_engine = AuthorizationEngine()
    facade = MarketDataFacade(client=client, auth_engine=auth_engine)
    service = MarketIntelligenceService(facade=facade, auth_engine=auth_engine)

    app = FastAPI(title="Market Intelligence Test App")
    router = create_market_intelligence_router(service=service)
    app.include_router(router, prefix="/api/v1")

    test_client = TestClient(app)
    return test_client, service, transport


# ===========================================================================
# 1. Contract Constants and OpenAPI Verification Tests
# ===========================================================================


def test_contract_metadata_and_invariants() -> None:
    assert CONTRACT_ID == "odayplus.market-intelligence-api.v2"
    assert CONTRACT_VERSION == "2.0.0"
    assert CONTRACT_CATEGORY == "bff_api"
    assert "odayplus.market-data-facade.v2" in REQUIRED_CONTRACTS
    assert "emgi.site-market-context.v1" in REQUIRED_CONTRACTS
    assert "emgi.coverage-surface.v1" in REQUIRED_CONTRACTS
    assert "emgi.data-acquisition-plan.v1" in REQUIRED_CONTRACTS
    assert Role.EXPANSION_USER in ALLOWED_MARKET_INTELLIGENCE_ROLES
    assert Role.PLATFORM_ADMIN in ALLOWED_MARKET_INTELLIGENCE_ROLES


def test_openapi_specification_file_validity() -> None:
    assert OPENAPI_PATH.exists(), f"OpenAPI spec missing at {OPENAPI_PATH}"
    spec = json.loads(OPENAPI_PATH.read_text(encoding="utf-8"))
    assert spec["openapi"] == "3.0.3"
    assert spec["info"]["version"] == "2.0.0"
    paths = spec["paths"]
    assert "/market-intelligence/health" in paths
    assert "/market-intelligence/diagnostics" in paths
    assert "/market-intelligence/cells/{cell_id}" in paths
    assert "/market-intelligence/cells" in paths
    assert "/market-intelligence/sites/{site_id}/context" in paths
    assert "/market-intelligence/sites/context/batch" in paths
    assert "/market-intelligence/compare" in paths
    assert "/market-intelligence/evidence/{site_id}" in paths
    assert "/market-intelligence/evidence/cells/{cell_id}" in paths
    assert "/market-intelligence/coverage" in paths
    assert "/market-intelligence/data-gaps" in paths
    assert "/market-intelligence/data-gaps/{gap_id}" in paths
    assert "/market-intelligence/acquisition-plans" in paths
    assert "/market-intelligence/acquisition-plans/{plan_id}" in paths


def test_openapi_documents_fail_closed_health_and_unavailable_routes() -> None:
    """The canonical contract must describe the unbound production runtime."""
    spec = json.loads(OPENAPI_PATH.read_text(encoding="utf-8"))
    paths = spec["paths"]
    health_response_schema = spec["paths"]["/market-intelligence/health"]["get"]["responses"][
        "200"
    ]["content"]["application/json"]["schema"]
    assert health_response_schema == {"$ref": "#/components/schemas/MarketIntelligenceHealth"}
    health_schema = spec["components"]["schemas"]["MarketIntelligenceHealth"]

    assert set(health_schema["properties"]["status"]["enum"]) == {
        "healthy",
        "degraded",
        "unavailable",
    }
    assert "version" not in health_schema["required"]
    for field in ("ready", "available", "reasonCode", "missing"):
        assert field in health_schema["properties"]

    unavailable_health = {
        "status": "unavailable",
        "ready": False,
        "available": False,
        "service": "market_intelligence_bff",
        "contract": CONTRACT_ID,
        "reasonCode": "MARKET_INTELLIGENCE_PRODUCTION_BINDING_REQUIRED",
        "missing": ["data_platform_binding"],
    }
    assert not list(Draft202012Validator(health_schema).iter_errors(unavailable_health))

    for path, path_item in paths.items():
        if path == "/market-intelligence/health":
            continue
        for operation in path_item.values():
            assert operation["responses"]["503"] == {
                "$ref": "#/components/responses/ServiceUnavailableError"
            }, f"missing fail-closed response for {path}"

    unavailable_response = spec["components"]["responses"]["ServiceUnavailableError"]
    assert (
        unavailable_response["content"]["application/json"]["schema"]["properties"]["detail"][
            "$ref"
        ]
        == "#/components/schemas/MarketIntelligenceUnavailableError"
    )


# ===========================================================================
# 2. Product Authorization and Tenant Isolation Tests
# ===========================================================================


def test_unauthenticated_request_rejected_with_401(
    test_setup: tuple[TestClient, MarketIntelligenceService, InMemoryDataPlatformTransport],
) -> None:
    client, _, _ = test_setup
    resp = client.get("/api/v1/market-intelligence/sites/site-taipei-001/context")
    assert resp.status_code in {401, 403}


def test_unauthorized_role_rejected_with_403(
    test_setup: tuple[TestClient, MarketIntelligenceService, InMemoryDataPlatformTransport],
) -> None:
    client, _, _ = test_setup
    resp = client.get(
        "/api/v1/market-intelligence/sites/site-taipei-001/context",
        headers=HEADERS_UNAUTHORIZED_ROLE,
    )
    assert resp.status_code == 403


def test_diagnostics_requires_market_intelligence_authorization(
    test_setup: tuple[TestClient, MarketIntelligenceService, InMemoryDataPlatformTransport],
) -> None:
    client, _, _ = test_setup
    resp = client.get(
        "/api/v1/market-intelligence/diagnostics",
        headers=HEADERS_UNAUTHORIZED_ROLE,
    )
    assert resp.status_code == 403
    assert resp.json()["detail"]["code"] == "role_unauthorized"


def test_cross_tenant_access_denied_without_admin(
    test_setup: tuple[TestClient, MarketIntelligenceService, InMemoryDataPlatformTransport],
) -> None:
    client, _, _ = test_setup
    headers_beta = {
        "x-subject-id": "00000000-0000-0000-0000-000000000201",
        "x-tenant-id": TENANT_BETA,
        "x-roles": "expansion_user",
    }
    resp = client.get(
        "/api/v1/market-intelligence/sites/site-taipei-001/context",
        headers=headers_beta,
    )
    assert resp.status_code in {403, 404}


def test_admin_cross_tenant_access_allowed(
    test_setup: tuple[TestClient, MarketIntelligenceService, InMemoryDataPlatformTransport],
) -> None:
    client, _, _ = test_setup
    resp = client.get(
        "/api/v1/market-intelligence/sites/site-taipei-001/context",
        headers=HEADERS_ADMIN_ALPHA,
    )
    assert resp.status_code == 200
    data = resp.json()
    assert data["identity"]["site_id"] == "site-taipei-001"


# ===========================================================================
# 3. Site Market Context Endpoints
# ===========================================================================


def test_get_site_market_context_success(
    test_setup: tuple[TestClient, MarketIntelligenceService, InMemoryDataPlatformTransport],
) -> None:
    client, _, _ = test_setup
    resp = client.get(
        "/api/v1/market-intelligence/sites/site-taipei-001/context",
        headers=HEADERS_EXPANSION_ALPHA,
    )
    assert resp.status_code == 200
    data = resp.json()
    assert data["identity"]["site_id"] == "site-taipei-001"
    assert data["identity"]["district"] == "Xinyi"
    assert data["demand"]["total_population"] == 50000.0
    assert data["competitor"]["active_competitors"] == 8
    assert data["rent"]["mean_rent_per_ping"] == 2500.0
    assert data["poi"]["total_poi_count"] == 500
    assert data["coverage"]["overall_readiness"] == "ready"


def test_unscoped_site_context_is_hidden_from_every_tenant(
    test_setup: tuple[TestClient, MarketIntelligenceService, InMemoryDataPlatformTransport],
) -> None:
    client, _, transport = test_setup
    raw = transport.fetch_document("emgi.site-market-context.v1", document_id="smc-doc-001")
    assert raw is not None
    raw.pop("tenant_id", None)

    for headers in (HEADERS_EXPANSION_ALPHA, HEADERS_EXPANSION_BETA):
        response = client.get(
            "/api/v1/market-intelligence/sites/site-taipei-001/context",
            headers=headers,
        )
        assert response.status_code == 404


def test_get_site_market_context_not_found(
    test_setup: tuple[TestClient, MarketIntelligenceService, InMemoryDataPlatformTransport],
) -> None:
    client, _, _ = test_setup
    resp = client.get(
        "/api/v1/market-intelligence/sites/nonexistent-site/context",
        headers=HEADERS_EXPANSION_ALPHA,
    )
    assert resp.status_code == 404


def test_batch_get_site_contexts(
    test_setup: tuple[TestClient, MarketIntelligenceService, InMemoryDataPlatformTransport],
) -> None:
    client, _, _ = test_setup
    resp = client.post(
        "/api/v1/market-intelligence/sites/context/batch",
        json={"site_ids": ["site-taipei-001", "site-taipei-002", "site-missing"]},
        headers=HEADERS_EXPANSION_ALPHA,
    )
    assert resp.status_code == 200
    data = resp.json()
    assert data["count"] == 2
    assert len(data["items"]) == 2


# ===========================================================================
# 4. Market Cell Endpoints
# ===========================================================================


def test_get_market_cell_profile_success(
    test_setup: tuple[TestClient, MarketIntelligenceService, InMemoryDataPlatformTransport],
) -> None:
    client, _, _ = test_setup
    resp = client.get(
        "/api/v1/market-intelligence/cells/8928308280fffff",
        headers=HEADERS_EXPANSION_ALPHA,
    )
    assert resp.status_code == 200
    data = resp.json()
    assert data["cell_id"] == "8928308280fffff"
    assert data["demographics"]["total_population"] == 12000.0
    assert data["competitors"]["active_competitors"] == 2


def test_unscoped_market_cell_profile_is_hidden_from_every_tenant(
    test_setup: tuple[TestClient, MarketIntelligenceService, InMemoryDataPlatformTransport],
) -> None:
    client, _, transport = test_setup
    raw = transport.fetch_document("emgi.market-cell-profile.v1", document_id="mcp-doc-001")
    assert raw is not None
    raw.pop("tenant_id", None)

    for headers in (HEADERS_EXPANSION_ALPHA, HEADERS_EXPANSION_BETA):
        response = client.get(
            "/api/v1/market-intelligence/cells/8928308280fffff",
            headers=headers,
        )
        assert response.status_code == 404


def test_list_market_cells_success(
    test_setup: tuple[TestClient, MarketIntelligenceService, InMemoryDataPlatformTransport],
) -> None:
    client, _, _ = test_setup
    resp = client.get(
        "/api/v1/market-intelligence/cells",
        params={"cell_ids": "8928308280fffff"},
        headers=HEADERS_EXPANSION_ALPHA,
    )
    assert resp.status_code == 200
    data = resp.json()
    assert data["count"] == 1
    assert data["items"][0]["cell_id"] == "8928308280fffff"


# ===========================================================================
# 5. Candidate Compare Endpoints & Explicit Missingness
# ===========================================================================


def test_candidate_compare_post_success(
    test_setup: tuple[TestClient, MarketIntelligenceService, InMemoryDataPlatformTransport],
) -> None:
    client, _, _ = test_setup
    resp = client.post(
        "/api/v1/market-intelligence/compare",
        json={
            "site_ids": ["site-taipei-001", "site-taipei-002"],
            "period_grain": "MONTHLY",
            "period_key": "2026-08",
        },
        headers={**HEADERS_EXPANSION_ALPHA, "Idempotency-Key": f"idem-cmp-{uuid4()}"},
    )
    assert resp.status_code == 200
    data = resp.json()
    assert data["total_candidates"] == 2
    assert "domain_comparisons" in data
    assert "demand" in data["domain_comparisons"]
    assert "competitor" in data["domain_comparisons"]
    assert "rent" in data["domain_comparisons"]

    # Invariant: site-taipei-001 has population 50000, site-taipei-002 has 35000
    assert data["domain_comparisons"]["demand"]["best_candidate_id"] == "site-taipei-001"
    assert data["domain_comparisons"]["demand"]["values_by_candidate"]["site-taipei-001"] == 50000.0

    # Invariant: site-taipei-002 has 3 active competitors, site-taipei-001 has 8 -> 002 is least competitive
    assert data["domain_comparisons"]["competitor"]["best_candidate_id"] == "site-taipei-002"

    # Invariant: Explicit Missingness on Rent!
    # site-taipei-002 has NO rent transactions. Value MUST NOT be rendered as 0.0!
    assert data["domain_comparisons"]["rent"]["values_by_candidate"]["site-taipei-002"] is None
    assert "site-taipei-002" in data["domain_comparisons"]["rent"]["missing_candidate_ids"]
    assert "rent" in data["missing_domains_by_candidate"]["site-taipei-002"]

    first_candidate = next(c for c in data["candidates"] if c["site_id"] == "site-taipei-001")
    assert first_candidate["traffic"]["hourly_volume_vph"] == 1200
    assert "daily_traffic_volume" not in first_candidate["traffic"]
    assert first_candidate["mobility"]["activity_population"] == 15000
    assert first_candidate["mobility"]["resident_population"] is None
    assert "unique_visitors_daily" not in first_candidate["mobility"]

    # TRANSPORT:stale keeps display/evidence intact but excludes site-taipei-001 from mobility ranking.
    assert data["best_in_class"]["mobility"] == "site-taipei-002"
    assert data["domain_comparisons"]["mobility"]["best_candidate_id"] == "site-taipei-002"
    assert data["domain_comparisons"]["mobility"]["values_by_candidate"]["site-taipei-001"] is None
    assert data["domain_comparisons"]["mobility"]["values_by_candidate"]["site-taipei-002"] == 10000
    assert "site-taipei-001" in data["domain_comparisons"]["mobility"]["missing_candidate_ids"]


def test_candidate_compare_get_success(
    test_setup: tuple[TestClient, MarketIntelligenceService, InMemoryDataPlatformTransport],
) -> None:
    client, _, _ = test_setup
    resp = client.get(
        "/api/v1/market-intelligence/compare",
        params={"site_ids": "site-taipei-001,site-taipei-002"},
        headers=HEADERS_EXPANSION_ALPHA,
    )
    assert resp.status_code == 200
    data = resp.json()
    assert data["total_candidates"] == 2


def test_candidate_compare_market_cell_uses_only_canonical_components(
    test_setup: tuple[TestClient, MarketIntelligenceService, InMemoryDataPlatformTransport],
) -> None:
    client, _, _ = test_setup
    resp = client.get(
        "/api/v1/market-intelligence/compare",
        params={"cell_ids": "8928308280fffff"},
        headers=HEADERS_EXPANSION_ALPHA,
    )
    assert resp.status_code == 200
    candidate = resp.json()["candidates"][0]
    assert candidate["competitor"]["status"] == "available"
    assert "poi" in candidate["missing_domains"]
    assert "listing" in candidate["missing_domains"]
    assert "event" in candidate["missing_domains"]
    assert candidate["mobility"]["activity_population"] == 3000
    assert "total_foot_traffic" not in candidate["mobility"]


def test_canonical_mobility_fields_do_not_fallback_to_other_populations(
    test_setup: tuple[TestClient, MarketIntelligenceService, InMemoryDataPlatformTransport],
) -> None:
    _, _, transport = test_setup
    raw_context = transport.fetch_document("emgi.site-market-context.v1", document_id="smc-doc-001")
    assert raw_context is not None
    context = SiteMarketContext.from_dict(raw_context["contexts"][0])
    zero_summary = CandidateSiteSummary.from_site_context(
        replace(
            context,
            mobility=replace(
                context.mobility,
                activity_population=0.0,
                resident_population=111.0,
                visitor_population=222.0,
            ),
        )
    )
    assert zero_summary.activity_population == 0.0

    summary = CandidateSiteSummary.from_site_context(
        replace(
            context,
            mobility=replace(
                context.mobility,
                activity_population=None,
                resident_population=111.0,
                visitor_population=222.0,
            ),
        )
    )
    assert summary.activity_population is None
    assert summary.resident_population == 111.0
    assert summary.visitor_population == 222.0


def test_zero_competitors_remain_an_observed_cell_domain(
    test_setup: tuple[TestClient, MarketIntelligenceService, InMemoryDataPlatformTransport],
) -> None:
    _, _, transport = test_setup
    raw_cell = transport.fetch_document("emgi.market-cell-profile.v1", document_id="mcp-doc-001")
    assert raw_cell is not None
    cell = MarketCellProfile.from_dict(raw_cell["cells"][0])
    empty_competitor_cell = replace(
        cell,
        competitors=replace(cell.competitors, active_competitors=0, total_competitors=0),
    )
    summary = CandidateCellSummary.from_cell_profile(empty_competitor_cell)
    assert summary.competitor_status == "available"
    assert summary.active_competitors == 0
    assert "competitor" not in summary.missing_domains


# ===========================================================================
# 6. Evidence and Lineage Endpoints
# ===========================================================================


def test_get_site_evidence_chain_success(
    test_setup: tuple[TestClient, MarketIntelligenceService, InMemoryDataPlatformTransport],
) -> None:
    client, _, _ = test_setup
    resp = client.get(
        "/api/v1/market-intelligence/evidence/site-taipei-001",
        headers=HEADERS_EXPANSION_ALPHA,
    )
    assert resp.status_code == 200
    data = resp.json()
    assert data["site_id"] == "site-taipei-001"
    assert "domains" in data
    assert "demand" in data["domains"]
    assert data["domains"]["demand"]["observation_count"] == 50000
    assert data["domains"]["demand"]["sources"] == ["ds-demand"]
    assert data["domains"]["demand"]["freshness_state"] == "fresh"
    assert data["domains"]["demand"]["confidence_pct"] == 95.0
    assert "age_seconds" not in data["domains"]["demand"]
    assert "competitor" in data["domains"]
    assert data["domains"]["competitor"]["sources"] == ["ds-competitor"]
    assert data["domains"]["competitor"]["negative_evidence_valid"] is None
    assert data["domains"]["event"]["negative_evidence_valid"] is None
    assert data["domains"]["traffic"]["freshness_state"] == "stale"
    assert data["domains"]["mobility"]["freshness_state"] == "stale"
    assert data["domains"]["event"]["freshness_state"] == "unknown"
    assert data["overall_confidence_pct"] is None
    assert len(data["component_manifest_refs"]) >= 1


def test_get_cell_evidence_chain_success(
    test_setup: tuple[TestClient, MarketIntelligenceService, InMemoryDataPlatformTransport],
) -> None:
    client, _, _ = test_setup
    resp = client.get(
        "/api/v1/market-intelligence/evidence/cells/8928308280fffff",
        headers=HEADERS_EXPANSION_ALPHA,
    )
    assert resp.status_code == 200
    data = resp.json()
    assert data["cell_id"] == "8928308280fffff"
    assert "demand" in data["domains"]


# ===========================================================================
# 7. Coverage Surface and Data Gaps Endpoints
# ===========================================================================


def test_get_coverage_surface_success(
    test_setup: tuple[TestClient, MarketIntelligenceService, InMemoryDataPlatformTransport],
) -> None:
    client, _, _ = test_setup
    resp = client.get(
        "/api/v1/market-intelligence/coverage",
        params={"surface_id": "cov-surface-001"},
        headers=HEADERS_EXPANSION_ALPHA,
    )
    assert resp.status_code == 200
    data = resp.json()
    assert data["surface_id"] == "cov-surface-001"
    assert data["readiness"] == "ready"
    assert len(data["cells"]) == 1


def test_unscoped_coverage_surface_is_hidden_from_every_tenant(
    test_setup: tuple[TestClient, MarketIntelligenceService, InMemoryDataPlatformTransport],
) -> None:
    client, _, transport = test_setup
    raw = transport.fetch_document("emgi.coverage-surface.v1", document_id="cov-surface-001")
    assert raw is not None
    raw.pop("tenant_id", None)

    for headers in (HEADERS_EXPANSION_ALPHA, HEADERS_EXPANSION_BETA):
        response = client.get(
            "/api/v1/market-intelligence/coverage",
            params={"surface_id": "cov-surface-001"},
            headers=headers,
        )
        assert response.status_code == 404


# ===========================================================================
# 7b. Coverage Query Filter Semantics
# ===========================================================================
#
# admin_code, h3_index, business_date, readiness and state name CoverageCell
# fields, so they select which cells a surface reports. A surface must never
# be served for a query whose predicates none of its cells satisfy.


def _coverage_cell(
    cell_id: str,
    *,
    state: str = "complete",
    readiness: str = "ready",
    admin_code: str = "63000010",
    business_date: str | None = None,
) -> dict[str, Any]:
    cell: dict[str, Any] = {
        "cell_id": cell_id,
        "h3_index": cell_id,
        "state": state,
        "readiness": readiness,
        "is_complete": state == "complete",
        "negative_evidence_valid": state == "complete",
        "observed_count": 0 if state == "empty" else 10,
        "expected_count": 10,
        "freshness_state": "fresh",
        "admin_code": admin_code,
        "reasons": [],
    }
    if business_date is not None:
        cell["business_date"] = business_date
    return cell


def _coverage_surface_with(
    base: dict[str, Any],
    *,
    surface_id: str,
    cells: list[dict[str, Any]],
    tenant_id: str = TENANT_ALPHA,
    readiness: str = "ready",
) -> dict[str, Any]:
    payload = json.loads(json.dumps(base))
    payload["surface_id"] = surface_id
    payload["tenant_id"] = tenant_id
    payload["readiness"] = readiness
    payload["cells"] = cells
    # The surface counts at least the cells it lists.
    for cell in cells:
        payload["state_breakdown"][cell["state"]] += 1
    return payload


class _ParamsIgnoringTransport(InMemoryDataPlatformTransport):
    """Transport that returns the stored document regardless of query filters.

    A remote transport may ignore filters it does not implement, so the BFF
    must enforce coverage query semantics itself rather than trusting them
    to have been applied upstream.
    """

    def fetch_document(
        self,
        contract_id: str,
        *,
        document_id: str | None = None,
        params: Any = None,
    ) -> Any:
        return super().fetch_document(contract_id, document_id=document_id, params=None)


@pytest.mark.parametrize(
    "query",
    [
        {"surface_id": "cov-surface-001", "readiness": "blocked"},
        {"surface_id": "cov-surface-001", "admin_code": "does-not-exist"},
        {"surface_id": "cov-surface-001", "h3_index": "does-not-exist"},
        {"surface_id": "cov-surface-001", "state": "blocked"},
        {"surface_id": "cov-surface-001", "business_date": "1999-01-01"},
        {"readiness": "blocked"},
        {"admin_code": "does-not-exist"},
    ],
)
def test_coverage_query_filters_are_applied_not_ignored(
    test_setup: tuple[TestClient, MarketIntelligenceService, InMemoryDataPlatformTransport],
    query: dict[str, str],
) -> None:
    client, _, _ = test_setup
    resp = client.get(
        "/api/v1/market-intelligence/coverage",
        params=query,
        headers=HEADERS_EXPANSION_ALPHA,
    )
    assert resp.status_code == 404, (
        f"query {query} must not be served the ready surface: {resp.json()}"
    )


def test_coverage_query_filters_that_match_return_the_cell(
    test_setup: tuple[TestClient, MarketIntelligenceService, InMemoryDataPlatformTransport],
) -> None:
    client, _, _ = test_setup
    resp = client.get(
        "/api/v1/market-intelligence/coverage",
        params={
            "surface_id": "cov-surface-001",
            "admin_code": "63000010",
            "h3_index": "8928308280fffff",
            "readiness": "ready",
            "state": "complete",
        },
        headers=HEADERS_EXPANSION_ALPHA,
    )
    assert resp.status_code == 200
    data = resp.json()
    assert data["surface_id"] == "cov-surface-001"
    assert [cell["cell_id"] for cell in data["cells"]] == ["8928308280fffff"]


def test_coverage_filter_selects_the_surface_whose_cells_match(
    test_setup: tuple[TestClient, MarketIntelligenceService, InMemoryDataPlatformTransport],
    sample_coverage_surface_payload: dict[str, Any],
) -> None:
    client, _, transport = test_setup
    transport.store_document(
        "emgi.coverage-surface.v1",
        "cov-surface-blocked",
        _coverage_surface_with(
            sample_coverage_surface_payload,
            surface_id="cov-surface-blocked",
            readiness="blocked",
            cells=[
                _coverage_cell("89283082807ffff", state="empty", readiness="blocked"),
            ],
        ),
    )

    resp = client.get(
        "/api/v1/market-intelligence/coverage",
        params={"readiness": "blocked"},
        headers=HEADERS_EXPANSION_ALPHA,
    )
    assert resp.status_code == 200
    data = resp.json()
    assert data["surface_id"] == "cov-surface-blocked"
    assert [cell["cell_id"] for cell in data["cells"]] == ["89283082807ffff"]


def test_coverage_filter_narrows_cells_to_the_matching_subset(
    test_setup: tuple[TestClient, MarketIntelligenceService, InMemoryDataPlatformTransport],
    sample_coverage_surface_payload: dict[str, Any],
) -> None:
    client, _, transport = test_setup
    transport.store_document(
        "emgi.coverage-surface.v1",
        "cov-surface-multi",
        _coverage_surface_with(
            sample_coverage_surface_payload,
            surface_id="cov-surface-multi",
            cells=[
                _coverage_cell("8928308280fffff", admin_code="63000010"),
                _coverage_cell("89283082803ffff", admin_code="63000020"),
                _coverage_cell("8928308280bffff", admin_code="63000010"),
            ],
        ),
    )

    resp = client.get(
        "/api/v1/market-intelligence/coverage",
        params={"surface_id": "cov-surface-multi", "admin_code": "63000010"},
        headers=HEADERS_EXPANSION_ALPHA,
    )
    assert resp.status_code == 200
    data = resp.json()
    assert [cell["cell_id"] for cell in data["cells"]] == [
        "8928308280fffff",
        "8928308280bffff",
    ]
    assert {cell["admin_code"] for cell in data["cells"]} == {"63000010"}

    query = data["metadata"]["cell_query"]
    assert query["filters"] == {"admin_code": "63000010"}
    assert query["cell_count_published"] == 3
    assert query["cell_count_matched"] == 2
    assert query["cell_count_returned"] == 2
    assert query["truncated_by_limit"] is False


def test_coverage_limit_truncates_cells_and_reports_truncation(
    test_setup: tuple[TestClient, MarketIntelligenceService, InMemoryDataPlatformTransport],
    sample_coverage_surface_payload: dict[str, Any],
) -> None:
    client, _, transport = test_setup
    transport.store_document(
        "emgi.coverage-surface.v1",
        "cov-surface-multi",
        _coverage_surface_with(
            sample_coverage_surface_payload,
            surface_id="cov-surface-multi",
            cells=[
                _coverage_cell("8928308280fffff"),
                _coverage_cell("89283082803ffff"),
                _coverage_cell("8928308280bffff"),
            ],
        ),
    )

    resp = client.get(
        "/api/v1/market-intelligence/coverage",
        params={"surface_id": "cov-surface-multi", "limit": 2},
        headers=HEADERS_EXPANSION_ALPHA,
    )
    assert resp.status_code == 200
    data = resp.json()
    assert len(data["cells"]) == 2

    query = data["metadata"]["cell_query"]
    assert query["limit"] == 2
    assert query["cell_count_published"] == 3
    assert query["cell_count_matched"] == 3
    assert query["cell_count_returned"] == 2
    assert query["truncated_by_limit"] is True


def test_unfiltered_coverage_query_returns_the_published_surface_unannotated(
    test_setup: tuple[TestClient, MarketIntelligenceService, InMemoryDataPlatformTransport],
) -> None:
    client, _, _ = test_setup
    resp = client.get(
        "/api/v1/market-intelligence/coverage",
        params={"surface_id": "cov-surface-001"},
        headers=HEADERS_EXPANSION_ALPHA,
    )
    assert resp.status_code == 200
    data = resp.json()
    assert len(data["cells"]) == 1
    # Nothing was narrowed, so the surface is passed through untouched.
    assert "cell_query" not in data["metadata"]
    assert data["state_breakdown"]["complete"] == 12


def test_coverage_filter_cannot_reach_another_tenants_cells(
    test_setup: tuple[TestClient, MarketIntelligenceService, InMemoryDataPlatformTransport],
) -> None:
    client, _, _ = test_setup
    resp = client.get(
        "/api/v1/market-intelligence/coverage",
        params={"admin_code": "63000010", "readiness": "ready"},
        headers=HEADERS_EXPANSION_BETA,
    )
    assert resp.status_code == 404


def test_coverage_filters_hold_when_the_transport_ignores_query_params(
    sample_coverage_surface_payload: dict[str, Any],
) -> None:
    transport = _ParamsIgnoringTransport()
    transport.store_document(
        "emgi.coverage-surface.v1", "cov-surface-001", sample_coverage_surface_payload
    )
    facade = MarketDataFacade(
        client=DataPlatformClient(transport=transport), auth_engine=AuthorizationEngine()
    )
    repo = DataPlatformMarketIntelligenceRepository(facade, transport=transport)

    with pytest.raises(MarketIntelligenceNotFoundError):
        repo.get_coverage_surface(
            "cov-surface-001",
            filters=CoverageFilter(readiness="blocked", tenant_id=TENANT_ALPHA),
            tenant_id=TENANT_ALPHA,
        )

    surface = repo.get_coverage_surface(
        "cov-surface-001",
        filters=CoverageFilter(readiness="ready", tenant_id=TENANT_ALPHA),
        tenant_id=TENANT_ALPHA,
    )
    assert [cell.cell_id for cell in surface.cells] == ["8928308280fffff"]


def test_list_data_gaps_success(
    test_setup: tuple[TestClient, MarketIntelligenceService, InMemoryDataPlatformTransport],
) -> None:
    client, _, _ = test_setup
    resp = client.get(
        "/api/v1/market-intelligence/data-gaps",
        headers=HEADERS_EXPANSION_ALPHA,
    )
    assert resp.status_code == 200
    data = resp.json()
    assert data["count"] == 1
    assert data["items"][0]["gap_id"] == "gap-rent-xinyi-01"


def test_unscoped_data_gaps_are_hidden_from_every_tenant(
    test_setup: tuple[TestClient, MarketIntelligenceService, InMemoryDataPlatformTransport],
) -> None:
    client, _, transport = test_setup
    raw = transport.fetch_document("emgi.data-gap.v1", document_id="gap-doc-001")
    assert raw is not None
    raw.pop("tenant_id", None)

    for headers in (HEADERS_EXPANSION_ALPHA, HEADERS_EXPANSION_BETA):
        list_response = client.get(
            "/api/v1/market-intelligence/data-gaps",
            headers=headers,
        )
        assert list_response.status_code == 200
        assert list_response.json()["count"] == 0

        get_response = client.get(
            "/api/v1/market-intelligence/data-gaps/gap-rent-xinyi-01",
            headers=headers,
        )
        assert get_response.status_code == 404


def test_get_data_gap_by_id_success(
    test_setup: tuple[TestClient, MarketIntelligenceService, InMemoryDataPlatformTransport],
) -> None:
    client, _, _ = test_setup
    resp = client.get(
        "/api/v1/market-intelligence/data-gaps/gap-rent-xinyi-01",
        headers=HEADERS_EXPANSION_ALPHA,
    )
    assert resp.status_code == 200
    data = resp.json()
    assert data["gap_id"] == "gap-rent-xinyi-01"
    assert data["domain"] == "rent"


# ===========================================================================
# 8. Data Acquisition Plan Endpoints
# ===========================================================================


def test_list_and_get_acquisition_plans(
    test_setup: tuple[TestClient, MarketIntelligenceService, InMemoryDataPlatformTransport],
) -> None:
    client, _, _ = test_setup
    resp = client.get(
        "/api/v1/market-intelligence/acquisition-plans",
        headers=HEADERS_EXPANSION_ALPHA,
    )
    assert resp.status_code == 200
    data = resp.json()
    assert data["count"] == 1
    assert data["items"][0]["plan_id"] == "plan-acq-001"

    resp_single = client.get(
        "/api/v1/market-intelligence/acquisition-plans/plan-acq-001",
        headers=HEADERS_EXPANSION_ALPHA,
    )
    assert resp_single.status_code == 200
    plan_data = resp_single.json()
    assert plan_data["plan_id"] == "plan-acq-001"
    assert plan_data["status"] == "proposed"
    assert len(plan_data["gaps"]) == 1
    assert len(plan_data["experiments"]) == 1


def test_unscoped_remote_acquisition_plans_are_hidden_from_every_tenant(
    test_setup: tuple[TestClient, MarketIntelligenceService, InMemoryDataPlatformTransport],
) -> None:
    client, _, transport = test_setup
    raw = transport.fetch_document("emgi.data-acquisition-plan.v1", document_id="plan-acq-001")
    assert raw is not None
    raw.pop("tenant_id", None)

    for headers in (HEADERS_EXPANSION_ALPHA, HEADERS_EXPANSION_BETA):
        list_response = client.get(
            "/api/v1/market-intelligence/acquisition-plans",
            headers=headers,
        )
        assert list_response.status_code == 200
        assert list_response.json()["count"] == 0

        get_response = client.get(
            "/api/v1/market-intelligence/acquisition-plans/plan-acq-001",
            headers=headers,
        )
        assert get_response.status_code == 404


def test_create_acquisition_plan_success(
    test_setup: tuple[TestClient, MarketIntelligenceService, InMemoryDataPlatformTransport],
) -> None:
    client, _, _ = test_setup
    new_plan_id = f"plan-new-{uuid4()}"
    resp = client.post(
        "/api/v1/market-intelligence/acquisition-plans",
        json={
            "plan_id": new_plan_id,
            "site_context_id": "site-taipei-001",
            "coverage_surface_id": "cov-surface-001",
            "status": "ready",
            "plan_version": 1,
            "gaps": [
                {
                    "gap_id": "gap-poi-01",
                    "domain": "poi",
                    "measure": "poi_density",
                    "priority_rank": 1,
                    "current_uncertainty_pct": 40.0,
                    "expected_uncertainty_reduction_pct": 25.0,
                    "decision_sensitivity": 0.9,
                    "estimated_cost_units": 300.0,
                    "estimated_latency_hours": 12.0,
                    "survey_effort_hours": 3.0,
                    "quota_units": 5.0,
                    "rationale": "High density corridor survey",
                }
            ],
            "experiments": [],
            "policy": {"max_budget": 1000.0},
            "metadata": {"creator": "expansion_lead"},
        },
        headers={**HEADERS_EXPANSION_ALPHA, "Idempotency-Key": f"idem-acq-{uuid4()}"},
    )
    assert resp.status_code == 201
    created = resp.json()
    assert created["plan_id"] == new_plan_id
    assert created["status"] == "ready"


# ===========================================================================
# 9. Health & Diagnostics Endpoints
# ===========================================================================


def test_health_and_diagnostics_endpoints(
    test_setup: tuple[TestClient, MarketIntelligenceService, InMemoryDataPlatformTransport],
) -> None:
    client, _, _ = test_setup
    resp_health = client.get("/api/v1/market-intelligence/health")
    assert resp_health.status_code == 200
    assert resp_health.json()["status"] == "healthy"
    assert resp_health.json()["contract"] == CONTRACT_ID

    resp_diag = client.get(
        "/api/v1/market-intelligence/diagnostics",
        headers=HEADERS_EXPANSION_ALPHA,
    )
    assert resp_diag.status_code == 200
    diag_data = resp_diag.json()
    assert diag_data["contract"] == CONTRACT_ID
    assert diag_data["version"] == CONTRACT_VERSION


def test_create_acquisition_plan_with_canonical_experiments_success(
    test_setup: tuple[TestClient, MarketIntelligenceService, InMemoryDataPlatformTransport],
) -> None:
    """Validate that POST acquisition-plans correctly constructs canonical SourceValueExperiment models."""
    client, _, _ = test_setup
    new_plan_id = f"plan-exp-{uuid4()}"
    exp_id = f"exp-001-{uuid4()}"
    payload = {
        "plan_id": new_plan_id,
        "site_context_id": "site-taipei-001",
        "coverage_surface_id": "cov-surface-001",
        "status": "proposed",
        "plan_version": 1,
        "effective_as_of": "2026-08-14T00:00:00Z",
        "knowledge_as_of": "2026-08-14T00:00:00Z",
        "gaps": [
            {
                "gap_id": "gap-poi-01",
                "domain": "poi",
                "measure": "poi_density",
                "priority_rank": 1,
                "current_uncertainty_pct": 40.0,
                "expected_uncertainty_reduction_pct": 25.0,
                "decision_sensitivity": 0.9,
                "estimated_cost_units": 300.0,
                "estimated_latency_hours": 12.0,
                "survey_effort_hours": 3.0,
                "quota_units": 5.0,
                "rationale": "High density corridor survey",
                "recommended_source_ids": ["src-survey-01"],
            }
        ],
        "experiments": [
            {
                "experiment_id": exp_id,
                "source_id": "src-survey-01",
                "scope": "site",
                "status": "planned",
                "sample_size": 25,
                "hypothesis": "Field survey reduces foot-traffic uncertainty by 20%",
                "baseline_uncertainty_pct": 45.0,
                "expected_uplift_pct": 20.0,
                "max_cost_units": 500.0,
                "max_latency_hours": 48.0,
                "max_quota_units": 15.0,
                "survey_effort_hours": 6.0,
                "paid_source": True,
                "prior_value_evidence": False,
                "gap_ids": ["gap-poi-01"],
                "success_criteria": ["uncertainty_reduction_gte_15pct"],
            }
        ],
        "policy": {"max_budget": 2000.0, "risk_tolerance": "moderate"},
        "metadata": {"author": "expansion_planner"},
    }

    resp = client.post(
        "/api/v1/market-intelligence/acquisition-plans",
        json=payload,
        headers={**HEADERS_EXPANSION_ALPHA, "Idempotency-Key": f"idem-acq-exp-{uuid4()}"},
    )
    assert resp.status_code == 201, resp.text
    created = resp.json()
    assert created["plan_id"] == new_plan_id
    assert created["status"] == "proposed"
    assert len(created["experiments"]) == 1

    exp = created["experiments"][0]
    assert exp["experiment_id"] == exp_id
    assert exp["source_id"] == "src-survey-01"
    assert exp["scope"] == "site"
    assert exp["status"] == "planned"
    assert exp["sample_size"] == 25
    assert exp["hypothesis"] == "Field survey reduces foot-traffic uncertainty by 20%"
    assert exp["baseline_uncertainty_pct"] == 45.0
    assert exp["expected_uplift_pct"] == 20.0
    assert exp["max_cost_units"] == 500.0
    assert exp["paid_source"] is True
    assert exp["gap_ids"] == ["gap-poi-01"]
    assert exp["success_criteria"] == ["uncertainty_reduction_gte_15pct"]

    # Verify retrieval by plan_id
    resp_get = client.get(
        f"/api/v1/market-intelligence/acquisition-plans/{new_plan_id}",
        headers=HEADERS_EXPANSION_ALPHA,
    )
    assert resp_get.status_code == 200
    retrieved = resp_get.json()
    assert retrieved["plan_id"] == new_plan_id
    assert len(retrieved["experiments"]) == 1
    assert retrieved["experiments"][0]["experiment_id"] == exp_id


def test_acquisition_plan_tenant_isolation(
    test_setup: tuple[TestClient, MarketIntelligenceService, InMemoryDataPlatformTransport],
) -> None:
    """Verify that locally saved acquisition plans are isolated by tenant and cross-tenant access returns 404."""
    client, _, _ = test_setup
    plan_id = f"plan-isolated-{uuid4()}"
    payload = {
        "plan_id": plan_id,
        "site_context_id": "site-taipei-001",
        "coverage_surface_id": "cov-surface-001",
        "status": "ready",
        "plan_version": 1,
        "gaps": [],
        "experiments": [],
        "policy": {"tenant": TENANT_ALPHA},
        "metadata": {"creator": "alpha_user"},
    }

    # Create plan under Tenant Alpha
    resp_create = client.post(
        "/api/v1/market-intelligence/acquisition-plans",
        json=payload,
        headers={**HEADERS_EXPANSION_ALPHA, "Idempotency-Key": f"idem-{uuid4()}"},
    )
    assert resp_create.status_code == 201

    # Tenant Alpha can get the plan
    resp_alpha = client.get(
        f"/api/v1/market-intelligence/acquisition-plans/{plan_id}",
        headers=HEADERS_EXPANSION_ALPHA,
    )
    assert resp_alpha.status_code == 200
    assert resp_alpha.json()["plan_id"] == plan_id

    # Tenant Beta attempting to get Tenant Alpha's plan gets 404
    resp_beta = client.get(
        f"/api/v1/market-intelligence/acquisition-plans/{plan_id}",
        headers=HEADERS_EXPANSION_BETA,
    )
    assert resp_beta.status_code == 404

    # Tenant Beta listing acquisition plans does not see Tenant Alpha's plan
    resp_list_beta = client.get(
        "/api/v1/market-intelligence/acquisition-plans",
        headers=HEADERS_EXPANSION_BETA,
    )
    assert resp_list_beta.status_code == 200
    beta_plan_ids = [p["plan_id"] for p in resp_list_beta.json().get("items", [])]
    assert plan_id not in beta_plan_ids


def test_create_acquisition_plan_invalid_enum_returns_422(
    test_setup: tuple[TestClient, MarketIntelligenceService, InMemoryDataPlatformTransport],
) -> None:
    """Verify that invalid enum values for plan status, experiment scope, and experiment status return HTTP 422."""
    client, _, _ = test_setup

    # 1. Invalid plan status
    resp_invalid_status = client.post(
        "/api/v1/market-intelligence/acquisition-plans",
        json={
            "plan_id": f"plan-err-{uuid4()}",
            "site_context_id": "site-taipei-001",
            "coverage_surface_id": "cov-surface-001",
            "status": "not_a_valid_plan_status",
            "gaps": [],
            "experiments": [],
        },
        headers={**HEADERS_EXPANSION_ALPHA, "Idempotency-Key": f"idem-{uuid4()}"},
    )
    assert resp_invalid_status.status_code == 422
    err_body = resp_invalid_status.json()
    assert (
        err_body["detail"]["code"] == "market_intelligence_validation_error" or "detail" in err_body
    )

    # 2. Invalid experiment scope
    resp_invalid_scope = client.post(
        "/api/v1/market-intelligence/acquisition-plans",
        json={
            "plan_id": f"plan-err-{uuid4()}",
            "site_context_id": "site-taipei-001",
            "coverage_surface_id": "cov-surface-001",
            "status": "proposed",
            "gaps": [],
            "experiments": [
                {
                    "experiment_id": "exp-invalid-scope",
                    "source_id": "src-01",
                    "scope": "invalid_scope_value",
                    "status": "planned",
                }
            ],
        },
        headers={**HEADERS_EXPANSION_ALPHA, "Idempotency-Key": f"idem-{uuid4()}"},
    )
    assert resp_invalid_scope.status_code == 422

    # 3. Invalid experiment status
    resp_invalid_exp_status = client.post(
        "/api/v1/market-intelligence/acquisition-plans",
        json={
            "plan_id": f"plan-err-{uuid4()}",
            "site_context_id": "site-taipei-001",
            "coverage_surface_id": "cov-surface-001",
            "status": "proposed",
            "gaps": [],
            "experiments": [
                {
                    "experiment_id": "exp-invalid-status",
                    "source_id": "src-01",
                    "scope": "site",
                    "status": "invalid_experiment_status_value",
                }
            ],
        },
        headers={**HEADERS_EXPANSION_ALPHA, "Idempotency-Key": f"idem-{uuid4()}"},
    )
    assert resp_invalid_exp_status.status_code == 422


def test_production_create_app_mounts_market_intelligence_router() -> None:
    """Ensure production create_app mounts Market Intelligence router on /api/v1 and legacy alias."""
    from apps.api.oday_api.main import create_app

    app = create_app()
    with TestClient(app) as test_client:
        resp_v1 = test_client.get("/api/v1/market-intelligence/health")
        assert resp_v1.status_code == 200
        assert resp_v1.json()["status"] == "healthy"
        assert resp_v1.json()["contract"] == CONTRACT_ID

        resp_alias = test_client.get("/market-intelligence/health")
        assert resp_alias.status_code == 200
        assert resp_alias.headers.get("Deprecation") == "true"
        assert resp_alias.json()["status"] == "healthy"


def test_create_app_wires_injected_market_data_facade() -> None:
    """App composition must pass an injected platform facade into the BFF."""
    from apps.api.oday_api.main import create_app

    facade = MarketDataFacade(
        transport=InMemoryDataPlatformTransport(),
    )
    app = create_app(market_intelligence_facade=facade)

    assert app.state.market_intelligence_facade is facade
    assert app.state.market_intelligence_service is not None
    with TestClient(app) as test_client:
        response = test_client.get("/api/v1/market-intelligence/health")
    assert response.status_code == 200
    assert response.json()["contract"] == CONTRACT_ID


def test_market_intelligence_router_requires_explicit_data_dependency() -> None:
    with pytest.raises(RuntimeError, match="requires an injected"):
        create_market_intelligence_router()


def test_list_data_gaps_with_filters(
    test_setup: tuple[TestClient, MarketIntelligenceService, InMemoryDataPlatformTransport],
) -> None:
    client, _, _ = test_setup
    resp = client.get(
        "/api/v1/market-intelligence/data-gaps",
        params={"domain": "rent", "gap_kind": "missingness", "reason_code": "LOW_SAMPLE_COUNT"},
        headers=HEADERS_EXPANSION_ALPHA,
    )
    assert resp.status_code == 200
    data = resp.json()
    assert data["count"] == 1
    assert data["items"][0]["gap_id"] == "gap-rent-xinyi-01"


def test_list_data_gaps_with_no_match_filters(
    test_setup: tuple[TestClient, MarketIntelligenceService, InMemoryDataPlatformTransport],
) -> None:
    client, _, _ = test_setup
    resp = client.get(
        "/api/v1/market-intelligence/data-gaps",
        params={"reason_code": "WRONG_REASON"},
        headers=HEADERS_EXPANSION_ALPHA,
    )
    assert resp.status_code == 200
    data = resp.json()
    assert data["count"] == 0


def test_unavailable_router_reports_readiness_and_missingness_explicitly() -> None:
    """An unbacked BFF must declare its own missingness instead of serving empty data."""
    router = create_market_intelligence_router(
        unavailable_reason="MARKET_INTELLIGENCE_PRODUCTION_BINDING_REQUIRED",
    )
    app = FastAPI()
    app.include_router(router, prefix="/api/v1")

    with TestClient(app) as client:
        health = client.get("/api/v1/market-intelligence/health")
        assert health.status_code == 200
        body = health.json()
        assert body["ready"] is False
        assert body["available"] is False
        assert body["status"] == "unavailable"
        assert body["contract"] == CONTRACT_ID
        assert body["reasonCode"] == "MARKET_INTELLIGENCE_PRODUCTION_BINDING_REQUIRED"
        assert body["missing"] == ["data_platform_binding"]

        spec = json.loads(OPENAPI_PATH.read_text(encoding="utf-8"))
        health_schema = spec["components"]["schemas"]["MarketIntelligenceHealth"]
        assert not list(Draft202012Validator(health_schema).iter_errors(body))

        for path in (
            "/api/v1/market-intelligence/cells",
            "/api/v1/market-intelligence/coverage",
            "/api/v1/market-intelligence/data-gaps",
            "/api/v1/market-intelligence/acquisition-plans",
            "/api/v1/market-intelligence/evidence/site-001",
            "/api/v1/market-intelligence/sites/site-001/context",
        ):
            response = client.get(path, headers=HEADERS_EXPANSION_ALPHA)
            assert response.status_code == 503, (path, response.text)
            assert "BINDING_REQUIRED" in response.text, path
            error_detail = response.json()["detail"]
            assert error_detail["details"]["ready"] is False
            assert error_detail["details"]["missing"] == ["data_platform_binding"]

        # Writes must fail closed too; an unbacked BFF accepts no plans.
        write = client.post(
            "/api/v1/market-intelligence/acquisition-plans",
            headers=HEADERS_EXPANSION_ALPHA,
            json={"plan_id": "plan-1", "site_context_id": "s", "coverage_surface_id": "c"},
        )
        assert write.status_code == 503, write.text


def test_production_create_app_gates_only_market_intelligence_without_binding(
    monkeypatch: Any,
    tmp_path: Path,
) -> None:
    """A missing platform binding must not take down production app composition."""

    from apps.api.oday_api.main import create_app
    from shared.infrastructure.persistence.factory import _durable_bundle
    from tests.production_composition_binding import bind_offline_score_participants

    monkeypatch.setenv("ODP_REQUIRE_LIVE_DATA", "true")
    monkeypatch.delenv("MLFLOW_TRACKING_URI", raising=False)

    durable = _durable_bundle(tmp_path / "market-intelligence-gate.sqlite3")
    bundle = bind_offline_score_participants(durable)

    try:
        # Composition succeeds: the binding gates only the routes that consume it.
        app = create_app(persistence=bundle)
        assert app.state.market_intelligence_service is None

        with TestClient(app) as client:
            health = client.get("/api/v1/market-intelligence/health")
            assert health.status_code == 200
            assert health.json()["ready"] is False
            assert health.json()["reasonCode"] == "MARKET_INTELLIGENCE_PRODUCTION_BINDING_REQUIRED"

            cells = client.get(
                "/api/v1/market-intelligence/cells",
                headers=HEADERS_EXPANSION_ALPHA,
            )
            assert cells.status_code == 503, cells.text
            assert "MARKET_INTELLIGENCE_PRODUCTION_BINDING_REQUIRED" in cells.text
    finally:
        bundle.engine.close()


def _publish_ledger(
    root: Path, contract_id: str, documents: list[tuple[str, str, dict[str, Any]]]
) -> list[Path]:
    """Lay out ``(logical_key, period_key, document)`` as the platform writer does."""

    import hashlib

    store = root / "published_products"
    versions: list[dict[str, Any]] = []
    paths: list[Path] = []
    for logical_key, period_key, document in documents:
        body = json.dumps(document, sort_keys=True).encode("utf-8")
        sha = hashlib.sha256(body).hexdigest()
        relative = f"{contract_id}/{logical_key}/v1/{sha}.json"
        path = store / "documents" / relative
        path.parent.mkdir(parents=True)
        path.write_bytes(body)
        paths.append(path)
        versions.append(
            {
                "contract_id": contract_id,
                "logical_key": logical_key,
                "document_id": document.get("document_id") or document["surface_id"],
                "version": 1,
                "snapshot_id": f"snap-{period_key}",
                "document_sha256": sha,
                "document_size_bytes": len(body),
                "document_uri": f"gs://platform-bucket/published_products/documents/{relative}",
                "period_key": period_key,
                "period_grain": "MONTHLY",
                "tenant_id": TENANT_ALPHA,
                "status": "active",
            }
        )
    index = store / "index" / f"{contract_id}.json"
    index.parent.mkdir(parents=True, exist_ok=True)
    index.write_text(
        json.dumps({"contract_id": contract_id, "versions": versions}), encoding="utf-8"
    )
    return paths


def test_production_create_app_reads_platform_publication_store_across_restart(
    monkeypatch: Any,
    tmp_path: Path,
    sample_site_context_payload: dict[str, Any],
) -> None:
    """The publish-store binding serves the released document after a rebuild."""

    from apps.api.oday_api.main import create_app
    from shared.infrastructure.persistence.factory import _durable_bundle
    from tests.production_composition_binding import bind_offline_score_participants

    [document_path] = _publish_ledger(
        tmp_path / "published",
        "emgi.site-market-context.v1",
        [("site-taipei-001_2026-08", "2026-08", sample_site_context_payload)],
    )
    body = document_path.read_bytes()

    monkeypatch.setenv("ODP_REQUIRE_LIVE_DATA", "true")
    monkeypatch.setenv("ODAY_PUBLISHED_PRODUCTS_ROOT", str(tmp_path / "published"))
    monkeypatch.delenv("ODAY_PUBLISHED_PRODUCTS_PREFIX", raising=False)
    monkeypatch.delenv("MLFLOW_TRACKING_URI", raising=False)

    durable = _durable_bundle(tmp_path / "market-intelligence-store.sqlite3")
    bundle = bind_offline_score_participants(durable)
    try:
        bodies = []
        for _ in range(2):  # the second app is a fresh process-level composition
            app = create_app(persistence=bundle)
            assert app.state.market_intelligence_service is not None
            with TestClient(app) as client:
                resp = client.get(
                    "/api/v1/market-intelligence/sites/site-taipei-001/context",
                    headers=HEADERS_EXPANSION_ALPHA,
                )
                assert resp.status_code == 200, resp.text
                bodies.append(resp.json())
        assert bodies[0] == bodies[1]
        assert bodies[0]["identity"]["site_id"] == "site-taipei-001"

        # A corrupted published byte is refused, never served.
        document_path.write_bytes(body.replace(b"Xinyi", b"Xinyy"))
        app = create_app(persistence=bundle)
        with TestClient(app) as client:
            resp = client.get(
                "/api/v1/market-intelligence/sites/site-taipei-001/context",
                headers=HEADERS_EXPANSION_ALPHA,
            )
            assert resp.status_code >= 500, resp.text
            assert "Xinyy" not in resp.text
    finally:
        bundle.engine.close()


def test_web_client_requests_read_the_newest_of_several_published_periods(
    monkeypatch: Any,
    tmp_path: Path,
    sample_site_context_payload: dict[str, Any],
    sample_coverage_surface_payload: dict[str, Any],
) -> None:
    """The Web client names no period (apps/web/src/features/market-intelligence/api.ts)."""

    from modules.external_data.infrastructure.published_product_store import (
        PublishedProductStoreTransport,
    )

    def site_context(period: str, population: float) -> dict[str, Any]:
        doc = copy.deepcopy(sample_site_context_payload)
        doc.update(document_id=f"smc.{period}", period_key=period)
        for context in doc["contexts"]:
            context["period_key"] = period
        doc["contexts"][0]["demand"]["total_population"] = population
        return doc

    def surface(period: str) -> dict[str, Any]:
        doc = copy.deepcopy(sample_coverage_surface_payload)
        doc["surface_id"] = f"surf.platform.{period}"
        for blocker in doc.get("blockers", []):
            if blocker.get("surface_id"):
                blocker["surface_id"] = doc["surface_id"]
        return doc

    # The older period is published last, as a correction of it would be.
    contexts = [
        (f"smc.{period}", period, site_context(period, population))
        for period, population in (("2026-08", 51000.0), ("2026-07", 41000.0))
    ]
    _publish_ledger(tmp_path, "emgi.site-market-context.v1", contexts)
    _publish_ledger(
        tmp_path,
        "emgi.coverage-surface.v1",
        [(f"surf.platform.{p}", p, surface(p)) for p in ("2026-08", "2026-07")],
    )
    monkeypatch.setenv("ODAY_PUBLISHED_PRODUCTS_ROOT", str(tmp_path))
    monkeypatch.delenv("ODAY_PUBLISHED_PRODUCTS_PREFIX", raising=False)

    app = FastAPI()
    app.include_router(
        create_market_intelligence_router(
            facade=MarketDataFacade(transport=PublishedProductStoreTransport.from_environment())
        ),
        prefix="/api/v1",
    )
    client = TestClient(app)

    def read(path: str, status_code: int = 200) -> dict[str, Any]:
        resp = client.get(f"/api/v1/market-intelligence{path}", headers=HEADERS_EXPANSION_ALPHA)
        assert resp.status_code == status_code, resp.text
        return resp.json()

    assert read("/evidence/site-taipei-001")["period_key"] == "2026-08"
    [candidate] = read("/compare?site_ids=site-taipei-001")["candidates"]
    assert candidate["period_key"] == "2026-08"
    assert read("/coverage")["surface_id"] == "surf.platform.2026-08"

    # The same document answers when its period is named, and so do the others.
    for period, population in (("2026-08", 51000.0), ("2026-07", 41000.0)):
        named = read(f"/sites/site-taipei-001/context?period_key={period}")
        assert (named["period_key"], named["demand"]["total_population"]) == (period, population)
    assert read("/sites/site-taipei-001/context") == read(
        "/sites/site-taipei-001/context?period_key=2026-08"
    )
    assert read("/coverage?surface_id=surf.platform.2026-07")["surface_id"].endswith("2026-07")

    # Two documents claiming one site in one period stay a refused conflict.
    rival = site_context("2026-08", 99000.0)
    rival["document_id"] = "smc.rival"
    ledger = tmp_path / "published_products"
    shutil.rmtree(ledger / "documents" / "emgi.site-market-context.v1")
    _publish_ledger(
        tmp_path, "emgi.site-market-context.v1", [*contexts, ("smc.rival", "2026-08", rival)]
    )
    refused = read("/evidence/site-taipei-001", status_code=422)
    assert "contexts:ambiguous_target" in json.dumps(refused)


def test_compare_ranks_candidates_only_within_one_published_period(
    monkeypatch: Any,
    tmp_path: Path,
    sample_site_context_payload: dict[str, Any],
) -> None:
    """Site 001 is published for two periods, site 002 for the older one only.

    The reviewed case (001 in 2026-10 and 2026-11, 002 in 2026-10 only): read
    one by one, each site's newest month was ranked against the other's.
    """

    from modules.external_data.infrastructure.published_product_store import (
        PublishedProductStoreTransport,
    )

    def period_document(period: str, sites: set[str], population: float) -> dict[str, Any]:
        doc = copy.deepcopy(sample_site_context_payload)
        doc.update(document_id=f"smc.{period}", period_key=period)
        doc["contexts"] = [c for c in doc["contexts"] if c["identity"]["site_id"] in sites]
        for context in doc["contexts"]:
            context["period_key"] = period
        doc["contexts"][0]["demand"]["total_population"] = population
        return doc

    both = {"site-taipei-001", "site-taipei-002"}
    _publish_ledger(
        tmp_path,
        "emgi.site-market-context.v1",
        [
            ("smc.2026-08", "2026-08", period_document("2026-08", {"site-taipei-001"}, 99000.0)),
            ("smc.2026-07", "2026-07", period_document("2026-07", both, 50000.0)),
        ],
    )
    monkeypatch.setenv("ODAY_PUBLISHED_PRODUCTS_ROOT", str(tmp_path))
    monkeypatch.delenv("ODAY_PUBLISHED_PRODUCTS_PREFIX", raising=False)
    app = FastAPI()
    app.include_router(
        create_market_intelligence_router(
            facade=MarketDataFacade(transport=PublishedProductStoreTransport.from_environment())
        ),
        prefix="/api/v1",
    )
    client = TestClient(app)

    def compare(**params: str) -> dict[str, Any]:
        resp = client.get(
            "/api/v1/market-intelligence/compare",
            params={"site_ids": "site-taipei-002,site-taipei-001", **params},
            headers=HEADERS_EXPANSION_ALPHA,
        )
        assert resp.status_code == 200, resp.text
        return resp.json()

    # Unnamed: the publication's current period, for both sites.
    current = compare()
    assert current["period_key"] == "2026-08"
    assert {c["site_id"]: c["period_key"] for c in current["candidates"]} == dict.fromkeys(
        both, "2026-08"
    )
    [missing] = [c for c in current["candidates"] if c["site_id"] == "site-taipei-002"]
    assert missing["overall_readiness"] == "unavailable"
    assert missing["reasons"] == [
        "Site context not published for site_id=site-taipei-002 in period 2026-08; "
        "not comparable with the other candidates"
    ]
    demand = current["domain_comparisons"]["demand"]
    assert demand["values_by_candidate"] == {"site-taipei-001": 99000.0, "site-taipei-002": None}
    assert demand["missing_candidate_ids"] == ["site-taipei-002"]

    # Named: both sites in that period, ranked together.
    older = compare(period_key="2026-07")
    assert older["period_key"] == "2026-07"
    assert {c["site_id"]: c["period_key"] for c in older["candidates"]} == dict.fromkeys(
        both, "2026-07"
    )
    assert older["domain_comparisons"]["demand"]["values_by_candidate"] == {
        "site-taipei-001": 50000.0,
        "site-taipei-002": 35000.0,
    }
    assert older["best_in_class"]["demand"] == "site-taipei-001"


@pytest.mark.parametrize(
    ("route", "contract_id", "fixture_name", "malformed_field"),
    [
        (
            "/sites/site-taipei-001/context",
            "emgi.site-market-context.v1",
            "sample_site_context_payload",
            "period_grain",
        ),
        (
            "/cells/8928308280fffff",
            "emgi.market-cell-profile.v1",
            "sample_market_cell_payload",
            "period_grain",
        ),
        ("/coverage", "emgi.coverage-surface.v1", "sample_coverage_surface_payload", "cells"),
        ("/data-gaps/gap-rent-xinyi-01", "emgi.data-gap.v1", "sample_data_gap_payload", "gaps"),
        (
            "/acquisition-plans/plan-acq-001",
            "emgi.data-acquisition-plan.v1",
            "sample_acquisition_plan_payload",
            "status",
        ),
    ],
)
@pytest.mark.parametrize("owner", ["same", "foreign", "missing"])
def test_malformed_upstream_document_never_returns_unvalidated_payload(
    request: pytest.FixtureRequest,
    route: str,
    contract_id: str,
    fixture_name: str,
    malformed_field: str,
    owner: str,
) -> None:
    payload = request.getfixturevalue(fixture_name)
    private_marker = "PRIVATE_UPSTREAM_PAYLOAD_R43"
    parser_marker = "PRIVATE_UPSTREAM_ENUM_R43"
    payload["metadata"] = {"private_contact": private_marker}
    payload[malformed_field] = None if malformed_field in {"cells", "gaps"} else parser_marker
    if owner == "missing":
        payload.pop("tenant_id", None)
    else:
        payload["tenant_id"] = TENANT_ALPHA if owner == "same" else TENANT_BETA

    # Reuse the existing transport that models an upstream ignoring filters.
    transport = _ParamsIgnoringTransport()
    transport.store_document(contract_id, payload.get("plan_id", "untrusted"), payload)
    app = FastAPI()
    app.include_router(
        create_market_intelligence_router(facade=MarketDataFacade(transport=transport)),
        prefix="/api/v1",
    )
    with TestClient(app) as client:
        response = client.get("/api/v1/market-intelligence" + route, headers=HEADERS_EXPANSION_ALPHA)

    if owner == "same":
        assert response.status_code == 422
    else:
        assert response.status_code in (403, 404, 422)
    assert private_marker not in response.text
    assert parser_marker not in response.text
    if response.status_code == 422:
        detail = response.json()["detail"]
        assert detail["code"] == "market_intelligence_validation_error"
        expected_details = {"contract_id": contract_id}
        if contract_id == "emgi.data-gap.v1":
            expected_details["version_envelope_violations"] = ["gaps:type"]
        elif contract_id == "emgi.coverage-surface.v1":
            expected_details["version_envelope_violations"] = ["cells:type"]
        assert detail["details"] == expected_details
        assert TENANT_BETA not in response.text


@pytest.mark.parametrize(
    ("route", "contract_id", "fixture_name", "foreign_version"),
    [
        (
            "/sites/site-taipei-001/context",
            "emgi.site-market-context.v1",
            "sample_site_context_payload",
            "emgi.site-market-context.v2",
        ),
        (
            "/cells/8928308280fffff",
            "emgi.market-cell-profile.v1",
            "sample_market_cell_payload",
            "emgi.market-cell-profile.v2",
        ),
        (
            "/coverage",
            "emgi.coverage-surface.v1",
            "sample_coverage_surface_payload",
            "emgi.coverage-surface.v2",
        ),
    ],
)
def test_mismatched_contract_version_upstream_document_is_rejected(
    request: pytest.FixtureRequest,
    route: str,
    contract_id: str,
    fixture_name: str,
    foreign_version: str,
) -> None:
    """A same-tenant document on another contract version never reaches the response."""
    payload = request.getfixturevalue(fixture_name)
    payload["contract_version"] = foreign_version
    payload["tenant_id"] = TENANT_ALPHA

    transport = _ParamsIgnoringTransport()
    transport.store_document(contract_id, "untrusted", payload)
    app = FastAPI()
    app.include_router(
        create_market_intelligence_router(facade=MarketDataFacade(transport=transport)),
        prefix="/api/v1",
    )
    with TestClient(app) as client:
        response = client.get("/api/v1/market-intelligence" + route, headers=HEADERS_EXPANSION_ALPHA)

    assert response.status_code == 422, response.text
    detail = response.json()["detail"]
    assert detail["code"] == "market_intelligence_validation_error"
    assert detail["details"] == {
        "contract_id": contract_id,
        "version_envelope_violations": ["contract_version:enum"],
    }
    assert foreign_version not in response.text


def test_missing_contract_version_on_coverage_surface_is_rejected(
    sample_coverage_surface_payload: dict[str, Any],
) -> None:
    payload = json.loads(json.dumps(sample_coverage_surface_payload))
    payload.pop("contract_version", None)
    payload["tenant_id"] = TENANT_ALPHA

    transport = _ParamsIgnoringTransport()
    transport.store_document("emgi.coverage-surface.v1", "cov-surface-001", payload)
    app = FastAPI()
    app.include_router(
        create_market_intelligence_router(facade=MarketDataFacade(transport=transport)),
        prefix="/api/v1",
    )
    with TestClient(app) as client:
        response = client.get(
            "/api/v1/market-intelligence/coverage",
            params={"surface_id": "cov-surface-001"},
            headers=HEADERS_EXPANSION_ALPHA,
        )

    assert response.status_code == 422, response.text
    detail = response.json()["detail"]
    assert detail["code"] == "market_intelligence_validation_error"
    assert detail["details"] == {
        "contract_id": "emgi.coverage-surface.v1",
        "version_envelope_violations": ["contract_version:required"],
    }


def test_candidate_compare_accepts_pinned_decimal_strings_on_market_cell(
    sample_site_context_payload: dict[str, Any],
    sample_market_cell_payload: dict[str, Any],
) -> None:
    site_payload = json.loads(json.dumps(sample_site_context_payload))
    site_payload["contexts"] = [site_payload["contexts"][0]]
    site_payload["contexts"][0]["rent"]["mean_rent_per_ping"] = 3000.0
    site_payload["contexts"][0]["demand"]["total_population"] = 4000.0

    cell_payload = json.loads(json.dumps(sample_market_cell_payload))
    cell_payload["cells"][0]["rent"]["mean_rent_per_ping"] = "2500.0"
    cell_payload["cells"][0]["demographics"]["total_population"] = "5000"

    transport = InMemoryDataPlatformTransport()
    transport.store_document("emgi.site-market-context.v1", "smc-doc-001", site_payload)
    transport.store_document("emgi.market-cell-profile.v1", "mcp-doc-001", cell_payload)
    app = FastAPI()
    app.include_router(
        create_market_intelligence_router(facade=MarketDataFacade(transport=transport)),
        prefix="/api/v1",
    )
    with TestClient(app) as client:
        resp = client.post(
            "/api/v1/market-intelligence/compare",
            json={
                "site_ids": ["site-taipei-001"],
                "cell_ids": ["8928308280fffff"],
                "period_grain": "MONTHLY",
                "period_key": "2026-08",
            },
            headers={**HEADERS_EXPANSION_ALPHA, "Idempotency-Key": f"idem-cmp-str-{uuid4()}"},
        )

    assert resp.status_code == 200, resp.text
    data = resp.json()
    assert data["best_in_class"]["rent"] == "8928308280fffff"
    assert data["best_in_class"]["demand"] == "8928308280fffff"
    assert data["domain_comparisons"]["rent"]["values_by_candidate"]["8928308280fffff"] == 2500.0
    assert data["domain_comparisons"]["demand"]["values_by_candidate"]["8928308280fffff"] == 5000.0


def test_coverage_surface_blocker_tenant_version_target_and_cell_cutoff_enforced(
    sample_coverage_surface_payload: dict[str, Any],
    sample_data_gap_payload: dict[str, Any],
) -> None:
    """Reject cross-tenant/wrong-version blockers, mismatched target surface_id, and future cell cutoffs."""
    from packages.oday_data_product_contracts_client import load_release

    release = load_release()
    cov_pinned = release.pin.contract("emgi.coverage-surface.v1")
    cov_schema = dict(release.schema_for(cov_pinned))
    cov_defs = cov_schema.get("$defs", {})
    cov_validator = Draft202012Validator(
        {**cov_defs[cov_pinned.root_model], "$defs": cov_defs}
    )

    def _blocked_surface(*, blocker_tenant: str, blocker_version: str) -> dict[str, Any]:
        surf = json.loads(json.dumps(sample_coverage_surface_payload))
        surf.pop("coverage_percentage", None)
        surf.pop("overall_state", None)
        surf["store_timezone"] = "Asia/Taipei"
        surf["spatial_grain"] = "h3_cell"
        surf["temporal_grain"] = "month"
        surf["readiness"] = "blocked"
        surf["readiness_reasons"] = [
            {"code": "stale_beyond_sla", "severity": "blocking", "detail": "stale"}
        ]
        # A surface that declares itself stale is published as stale throughout.
        surf["freshness"].update({"state": "stale", "stale_cell_count": 1})
        surf["cells"][0].update({"freshness_state": "stale", "readiness": "blocked"})
        gap = json.loads(json.dumps(sample_data_gap_payload["gaps"][0]))
        gap["domain"] = surf["domain"]
        gap["dataset_id"] = surf["dataset_ids"][0]
        gap["cell_id"] = surf["cells"][0]["cell_id"]
        gap["contract_version"] = blocker_version
        gap["gap_kind"] = "stale"
        gap["reason_code"] = "stale_beyond_sla"
        gap["remediation"] = "await_scheduled_refresh"
        gap["blocking"] = True
        gap["metadata"] = {"tenant_id": blocker_tenant}
        surf["blockers"] = [gap]
        return surf

    # 1. Cross-tenant blocker must fail closed with 403 and leak no foreign tenant id.
    cross_tenant_surf = _blocked_surface(
        blocker_tenant=TENANT_BETA, blocker_version="emgi.data-gap.v1"
    )
    assert list(cov_validator.iter_errors(cross_tenant_surf)) == []
    cross_transport = InMemoryDataPlatformTransport()
    cross_transport.store_document("emgi.coverage-surface.v1", "cov-surface-001", cross_tenant_surf)
    cross_app = FastAPI()
    cross_app.include_router(
        create_market_intelligence_router(facade=MarketDataFacade(transport=cross_transport)),
        prefix="/api/v1",
    )
    with TestClient(cross_app) as client:
        resp = client.get(
            "/api/v1/market-intelligence/coverage",
            params={"surface_id": "cov-surface-001"},
            headers=HEADERS_EXPANSION_ALPHA,
        )
    assert resp.status_code == 403, resp.text
    assert resp.json()["detail"]["code"] == "cross_tenant_access_denied"
    assert TENANT_BETA not in resp.text

    # 2. Wrong contract_version on nested blocker must fail closed with 422.
    bad_ver_surf = _blocked_surface(
        blocker_tenant=TENANT_ALPHA, blocker_version="emgi.data-gap.v2"
    )
    bad_ver_transport = InMemoryDataPlatformTransport()
    bad_ver_transport.store_document("emgi.coverage-surface.v1", "cov-surface-001", bad_ver_surf)
    bad_ver_app = FastAPI()
    bad_ver_app.include_router(
        create_market_intelligence_router(facade=MarketDataFacade(transport=bad_ver_transport)),
        prefix="/api/v1",
    )
    with TestClient(bad_ver_app) as client:
        resp = client.get(
            "/api/v1/market-intelligence/coverage",
            params={"surface_id": "cov-surface-001"},
            headers=HEADERS_EXPANSION_ALPHA,
        )
    assert resp.status_code == 422, resp.text
    detail = resp.json()["detail"]
    assert detail["code"] == "market_intelligence_validation_error"
    assert "blockers.contract_version:enum" in detail["details"]["version_envelope_violations"]
    assert "emgi.data-gap.v2" not in resp.text

    # Positive: same-tenant v1 blocker returns 200.
    ok_blocked_surf = _blocked_surface(
        blocker_tenant=TENANT_ALPHA, blocker_version="emgi.data-gap.v1"
    )
    ok_blocked_transport = InMemoryDataPlatformTransport()
    ok_blocked_transport.store_document(
        "emgi.coverage-surface.v1", "cov-surface-001", ok_blocked_surf
    )
    ok_blocked_app = FastAPI()
    ok_blocked_app.include_router(
        create_market_intelligence_router(facade=MarketDataFacade(transport=ok_blocked_transport)),
        prefix="/api/v1",
    )
    with TestClient(ok_blocked_app) as client:
        resp = client.get(
            "/api/v1/market-intelligence/coverage",
            params={"surface_id": "cov-surface-001"},
            headers=HEADERS_EXPANSION_ALPHA,
        )
    assert resp.status_code == 200, resp.text
    assert resp.json()["blockers"][0]["contract_version"] == "emgi.data-gap.v1"

    # 3. Mismatched surface_id and future cell.knowledge_as_of beyond surface cutoff rejected.
    def _ready_surface(*, surface_id: str, cell_knowledge_as_of: str) -> dict[str, Any]:
        surf = json.loads(json.dumps(sample_coverage_surface_payload))
        surf.pop("coverage_percentage", None)
        surf.pop("overall_state", None)
        surf["store_timezone"] = "Asia/Taipei"
        surf["spatial_grain"] = "h3_cell"
        surf["temporal_grain"] = "month"
        surf["surface_id"] = surface_id
        surf["readiness"] = "ready"
        surf["readiness_reasons"] = [
            {"code": "complete_coverage", "severity": "informational", "detail": "complete"}
        ]
        surf["knowledge_as_of"] = "2026-08-14T00:00:00Z"
        surf["cells"][0]["knowledge_as_of"] = cell_knowledge_as_of
        surf["blockers"] = []
        return surf

    mismatched_id_surf = _ready_surface(
        surface_id="cov-surface-002", cell_knowledge_as_of="2026-08-14T00:00:00Z"
    )
    future_cell_surf = _ready_surface(
        surface_id="cov-surface-001", cell_knowledge_as_of="2026-08-15T00:00:00Z"
    )
    assert list(cov_validator.iter_errors(mismatched_id_surf)) == []
    assert list(cov_validator.iter_errors(future_cell_surf)) == []

    for key_id, bad_payload, expected_violation in (
        ("cov-surface-001", mismatched_id_surf, "surface_id:query_mismatch"),
        ("cov-surface-001", future_cell_surf, "cells.knowledge_as_of:after_surface_knowledge_as_of"),
    ):
        t = InMemoryDataPlatformTransport()
        t.store_document("emgi.coverage-surface.v1", key_id, bad_payload)
        app = FastAPI()
        app.include_router(
            create_market_intelligence_router(facade=MarketDataFacade(transport=t)),
            prefix="/api/v1",
        )
        with TestClient(app) as client:
            resp = client.get(
                "/api/v1/market-intelligence/coverage",
                params={"surface_id": "cov-surface-001"},
                headers=HEADERS_EXPANSION_ALPHA,
            )
        assert resp.status_code == 422, resp.text
        assert expected_violation in resp.json()["detail"]["details"]["integrity_violations"]

    # Positive ready surface with matching surface_id and 8/14 cell cutoff returns 200.
    ok_ready_surf = _ready_surface(
        surface_id="cov-surface-001", cell_knowledge_as_of="2026-08-14T00:00:00Z"
    )
    ok_ready_transport = InMemoryDataPlatformTransport()
    ok_ready_transport.store_document("emgi.coverage-surface.v1", "cov-surface-001", ok_ready_surf)
    ok_ready_app = FastAPI()
    ok_ready_app.include_router(
        create_market_intelligence_router(facade=MarketDataFacade(transport=ok_ready_transport)),
        prefix="/api/v1",
    )
    with TestClient(ok_ready_app) as client:
        resp = client.get(
            "/api/v1/market-intelligence/coverage",
            params={"surface_id": "cov-surface-001"},
            headers=HEADERS_EXPANSION_ALPHA,
        )
    assert resp.status_code == 200, resp.text
    assert resp.json()["surface_id"] == "cov-surface-001"


@pytest.mark.parametrize(
    "entry,invalid",
    [
        (entry, invalid)
        for entry in ("document", "records")
        for invalid in ("root_version", "gap_version", "missing_root", "missing_gap", "malformed", None)
        if entry == "document" or invalid not in ("root_version", "missing_root")
    ],
)
def test_round6_data_gap_version_envelopes(
    test_setup, sample_data_gap_payload, entry, invalid
):
    client, _, transport = test_setup
    payload = json.loads(json.dumps(sample_data_gap_payload))
    gap = payload["gaps"][0]
    gap.update(
        contract_version="emgi.data-gap.v1", gap_kind="partial",
        reason_code="partial_partition_coverage", remediation="manual_review",
    )
    if invalid == "root_version":
        payload["contract_version"] = "emgi.data-gap.v2"
    elif invalid == "gap_version":
        gap["contract_version"] = "emgi.data-gap.v2"
    elif invalid == "missing_root":
        payload.pop("contract_version")
    elif invalid == "missing_gap":
        gap.pop("contract_version")
    elif invalid == "malformed":
        gap.pop("dataset_id")

    if entry == "records":
        transport._documents.pop("emgi.data-gap.v1", None)
        record = {**gap, "tenant_id": TENANT_ALPHA}
        if invalid:
            valid_record = {
                **record, "contract_version": "emgi.data-gap.v1", "dataset_id": "ds-rent-1",
                "gap_id": "gap-valid-before-invalid",
            }
            transport.store_record("emgi.data-gap.v1", valid_record)
        transport.store_record("emgi.data-gap.v1", record)
    else:
        transport.store_document("emgi.data-gap.v1", "gap-doc-001", payload)

    for path in ("/data-gaps", "/data-gaps/gap-rent-xinyi-01"):
        response = client.get(
            "/api/v1/market-intelligence" + path, headers=HEADERS_EXPANSION_ALPHA
        )
        assert response.status_code == (422 if invalid else 200), response.text
        if invalid:
            detail = response.json()["detail"]
            assert detail["code"] == "market_intelligence_validation_error"
            if invalid != "malformed":
                field = "gaps.contract_version" if entry == "document" and "gap" in invalid else "contract_version"
                keyword = "required" if invalid.startswith("missing") else "enum"
                assert f"{field}:{keyword}" in detail["details"]["version_envelope_violations"]
            assert "emgi.data-gap.v2" not in response.text
        else:
            data = response.json()
            item = data["items"][0] if path == "/data-gaps" else data
            assert item["contract_version"] == "emgi.data-gap.v1"
        foreign = client.get(
            "/api/v1/market-intelligence" + path, headers=HEADERS_EXPANSION_BETA
        )
        assert foreign.status_code == (200 if path == "/data-gaps" else 404)
        if path == "/data-gaps":
            assert foreign.json()["count"] == 0


@pytest.mark.parametrize(
    "invalid",
    ["reason", "cell_reason", "blocker", "surface_id", "blocked_surface_id", "blocked", None],
)
def test_round6_coverage_ready_conflicts_are_structured_errors(
    test_setup, sample_data_gap_payload, invalid
):
    client, _, transport = test_setup
    surface = transport.fetch_document("emgi.coverage-surface.v1", document_id="cov-surface-001")
    assert surface is not None
    surface.pop("coverage_percentage", None)
    surface.pop("overall_state", None)
    surface.update(store_timezone="Asia/Taipei", spatial_grain="h3_cell", temporal_grain="month")
    surface["readiness_reasons"] = [
        {"code": "complete_coverage", "severity": "informational", "detail": "complete"}
    ]
    blocker = dict(sample_data_gap_payload["gaps"][0])
    blocker.update(
        contract_version="emgi.data-gap.v1", blocking=True, surface_id=surface["surface_id"],
        gap_kind="partial", reason_code="partial_partition_coverage", remediation="manual_review",
    )
    if invalid == "reason":
        surface["readiness_reasons"] = [
            {"code": "source_error", "severity": "blocking", "detail": "unavailable"}
        ]
    elif invalid == "cell_reason":
        surface["cells"][0]["reasons"] = [
            {"code": "source_error", "severity": "blocking", "detail": "unavailable"}
        ]
    elif invalid is not None:
        if invalid == "surface_id":
            blocker["surface_id"] = 7
            blocker["blocking"] = False
        elif invalid == "blocked_surface_id":
            surface["readiness"] = "blocked"
            surface["readiness_reasons"][0]["severity"] = "blocking"
            blocker["surface_id"] = 123
        elif invalid == "blocked":
            surface["readiness"] = "blocked"
            surface["readiness_reasons"][0]["severity"] = "blocking"
        surface["blockers"] = [blocker]
    response = client.get(
        "/api/v1/market-intelligence/coverage",
        params={"surface_id": "cov-surface-001"}, headers=HEADERS_EXPANSION_ALPHA,
    )
    if invalid in (None, "blocked"):
        assert response.status_code == 200, response.text
        assert response.json()["readiness"] == ("blocked" if invalid else "ready")
        if invalid == "blocked":
            assert response.json()["blockers"][0]["blocking"] is True
    else:
        assert response.status_code == 422, response.text
        detail = response.json()["detail"]
        assert detail["code"] == "market_intelligence_validation_error"
        assert detail["details"]["integrity_violations"]
        if invalid == "blocked_surface_id":
            assert "blockers.surface_id:type" in detail["details"]["integrity_violations"]


@pytest.mark.parametrize("entry", ["document", "records"])
@pytest.mark.parametrize("owner", ["conflicting", "missing", "foreign"])
def test_round6_data_gap_scope_precedes_decode(test_setup, entry, owner):
    client, _, transport = test_setup
    payload = transport.fetch_document("emgi.data-gap.v1", document_id="gap-doc-001")
    assert payload is not None
    if entry == "records":
        payload = {**payload["gaps"][0], "tenant_id": TENANT_ALPHA}
        transport._documents.pop("emgi.data-gap.v1", None)
        transport.store_record("emgi.data-gap.v1", payload)
    if owner == "conflicting":
        payload["metadata"] = {"tenant_id": TENANT_BETA}
    elif owner == "missing":
        payload.pop("tenant_id")
    else:
        payload["tenant_id"] = TENANT_BETA
    # A foreign/unscoped wrong-version payload must not leak validation details.
    payload["contract_version"] = "emgi.data-gap.private-marker"
    response = client.get(
        "/api/v1/market-intelligence/data-gaps", headers=HEADERS_EXPANSION_ALPHA
    )
    if owner == "conflicting":
        assert response.status_code == 403, response.text
        assert response.json()["detail"]["code"] == "cross_tenant_access_denied"
    else:
        assert response.status_code == 200, response.text
        assert response.json()["count"] == 0
    assert TENANT_BETA not in response.text
    assert "private-marker" not in response.text


@pytest.mark.parametrize("gaps_field", ["missing", "empty", "populated"])
def test_data_gap_document_required_gaps_and_priority(sample_data_gap_payload, gaps_field):
    payload = json.loads(json.dumps(sample_data_gap_payload))
    gap = payload["gaps"][0]
    gap.update(
        gap_kind="partial", reason_code="partial_partition_coverage", remediation="manual_review",
    )
    if gaps_field == "missing":
        payload.pop("gaps")
    elif gaps_field == "empty":
        payload["gaps"] = []
    transport = InMemoryDataPlatformTransport()
    transport.store_document("emgi.data-gap.v1", "gap-doc-001", payload)
    # Neither an invalid document nor an explicitly empty one may fall back to records.
    transport.store_record(
        "emgi.data-gap.v1",
        {**gap, "tenant_id": TENANT_ALPHA, "gap_id": "record-must-not-shadow-document"},
    )
    app = FastAPI()
    app.include_router(
        create_market_intelligence_router(facade=MarketDataFacade(transport=transport)),
        prefix="/api/v1",
    )
    with TestClient(app) as client:
        for path in ("/data-gaps", "/data-gaps/gap-rent-xinyi-01"):
            response = client.get(
                "/api/v1/market-intelligence" + path, headers=HEADERS_EXPANSION_ALPHA,
            )
            if gaps_field == "missing":
                assert response.status_code == 422, response.text
                detail = response.json()["detail"]
                assert detail["code"] == "market_intelligence_validation_error"
                assert "gaps:required" in detail["details"]["version_envelope_violations"]
            elif gaps_field == "empty":
                assert response.status_code == (200 if path == "/data-gaps" else 404)
                if path == "/data-gaps":
                    assert response.json()["count"] == 0
            else:
                assert response.status_code == 200, response.text
                if path == "/data-gaps":
                    assert response.json()["count"] == 1
            foreign = client.get(
                "/api/v1/market-intelligence" + path, headers=HEADERS_EXPANSION_BETA,
            )
            assert foreign.status_code == (200 if path == "/data-gaps" else 404)
            if path == "/data-gaps":
                assert foreign.json()["count"] == 0


def test_compare_excludes_whitespace_padded_stale_domain_from_ranking_while_preserving_display(
    sample_site_context_payload: dict[str, Any],
) -> None:
    """Whitespace-padded domain_freshness keys must disqualify stale domains from ranking."""
    site1 = json.loads(json.dumps(sample_site_context_payload))
    site1["contexts"] = [site1["contexts"][0]]
    site1["contexts"][0]["mobility"]["activity_population"] = 15000
    site1["contexts"][0]["coverage"]["domain_freshness"] = {" TRANSPORT ": "stale"}

    site2 = json.loads(json.dumps(sample_site_context_payload))
    site2["document_id"] = "smc-doc-002"
    site2["contexts"] = [site2["contexts"][0]]
    site2["contexts"][0]["context_id"] = "smc-ctx-002"
    site2["contexts"][0]["identity"]["site_id"] = "site-taipei-002"
    site2["contexts"][0]["mobility"]["activity_population"] = 10000
    site2["contexts"][0]["coverage"]["domain_freshness"] = {"TRANSPORT": "fresh"}

    transport = InMemoryDataPlatformTransport()
    transport.store_document("emgi.site-market-context.v1", "smc-doc-001", site1)
    transport.store_document("emgi.site-market-context.v1", "smc-doc-002", site2)

    app = FastAPI()
    app.include_router(
        create_market_intelligence_router(facade=MarketDataFacade(transport=transport)),
        prefix="/api/v1",
    )
    with TestClient(app) as client:
        resp = client.post(
            "/api/v1/market-intelligence/compare",
            json={
                "site_ids": ["site-taipei-001", "site-taipei-002"],
                "cell_ids": [],
                "period_grain": "MONTHLY",
                "period_key": "2026-08",
            },
            headers={**HEADERS_EXPANSION_ALPHA, "Idempotency-Key": f"idem-cmp-stale-{uuid4()}"},
        )

    assert resp.status_code == 200, resp.text
    data = resp.json()
    assert data["best_in_class"]["mobility"] == "site-taipei-002"
    assert "site-taipei-001" in data["domain_comparisons"]["mobility"]["missing_candidate_ids"]
    by_site = {cand["site_id"]: cand for cand in data["candidates"]}
    assert by_site["site-taipei-001"]["mobility"]["activity_population"] == 15000


def test_round7_data_gap_records_entry_required_gaps_and_future_detected_at(
    sample_data_gap_payload: dict[str, Any],
) -> None:
    """Unpatched transport records entry must work, while missing gaps or future detected_at fail 422."""
    valid_gap = json.loads(json.dumps(sample_data_gap_payload["gaps"][0]))
    valid_gap.update(
        contract_version="emgi.data-gap.v1",
        gap_kind="partial",
        reason_code="partial_partition_coverage",
        remediation="manual_review",
    )

    # 1. Fresh empty transport with ONLY store_record (no monkeypatch) works for top-level & metadata tenant_id.
    for scoped_record in (
        {**valid_gap, "tenant_id": TENANT_ALPHA},
        {**valid_gap, "metadata": {"tenant_id": TENANT_ALPHA}},
    ):
        rec_transport = InMemoryDataPlatformTransport()
        rec_transport.store_record("emgi.data-gap.v1", scoped_record)
        rec_app = FastAPI()
        rec_app.include_router(
            create_market_intelligence_router(facade=MarketDataFacade(transport=rec_transport)),
            prefix="/api/v1",
        )
        with TestClient(rec_app) as client:
            list_resp = client.get("/api/v1/market-intelligence/data-gaps", headers=HEADERS_EXPANSION_ALPHA)
            assert list_resp.status_code == 200, list_resp.text
            assert list_resp.json()["count"] == 1
            assert list_resp.json()["items"][0]["gap_id"] == "gap-rent-xinyi-01"

            item_resp = client.get(
                "/api/v1/market-intelligence/data-gaps/gap-rent-xinyi-01",
                headers=HEADERS_EXPANSION_ALPHA,
            )
            assert item_resp.status_code == 200, item_resp.text
            assert item_resp.json()["gap_id"] == "gap-rent-xinyi-01"

            foreign_list = client.get("/api/v1/market-intelligence/data-gaps", headers=HEADERS_EXPANSION_BETA)
            assert foreign_list.status_code == 200
            assert foreign_list.json()["count"] == 0
            foreign_item = client.get(
                "/api/v1/market-intelligence/data-gaps/gap-rent-xinyi-01",
                headers=HEADERS_EXPANSION_BETA,
            )
            assert foreign_item.status_code == 404

    # Conflicting tenant identifiers in a stored record must still fail 403 cross_tenant_access_denied.
    conflict_transport = InMemoryDataPlatformTransport()
    conflict_transport.store_record(
        "emgi.data-gap.v1",
        {**valid_gap, "tenant_id": TENANT_ALPHA, "metadata": {"tenant_id": TENANT_BETA}},
    )
    conflict_app = FastAPI()
    conflict_app.include_router(
        create_market_intelligence_router(facade=MarketDataFacade(transport=conflict_transport)),
        prefix="/api/v1",
    )
    with TestClient(conflict_app) as client:
        conflict_resp = client.get("/api/v1/market-intelligence/data-gaps", headers=HEADERS_EXPANSION_ALPHA)
        assert conflict_resp.status_code == 403, conflict_resp.text
        assert conflict_resp.json()["detail"]["code"] == "cross_tenant_access_denied"

    # 2. Missing required `gaps` fails 422 (gaps:required), whereas explicit valid `gaps=[]` returns 200 count=0.
    missing_gaps_doc = json.loads(json.dumps(sample_data_gap_payload))
    missing_gaps_doc.pop("gaps")
    empty_gaps_doc = json.loads(json.dumps(sample_data_gap_payload))
    empty_gaps_doc["gaps"] = []

    for doc_payload, expect_status in ((missing_gaps_doc, 422), (empty_gaps_doc, 200)):
        t = InMemoryDataPlatformTransport()
        t.store_document("emgi.data-gap.v1", "gap-doc-001", doc_payload)
        app = FastAPI()
        app.include_router(
            create_market_intelligence_router(facade=MarketDataFacade(transport=t)),
            prefix="/api/v1",
        )
        with TestClient(app) as client:
            resp = client.get("/api/v1/market-intelligence/data-gaps", headers=HEADERS_EXPANSION_ALPHA)
            assert resp.status_code == expect_status, resp.text
            if expect_status == 422:
                assert "gaps:required" in resp.json()["detail"]["details"]["version_envelope_violations"]
            else:
                assert resp.json()["count"] == 0

    # 3. Gap with detected_at after document generated_at must be rejected 422.
    future_gap_doc = json.loads(json.dumps(sample_data_gap_payload))
    future_gap_doc["generated_at"] = "2026-08-14T00:00:00Z"
    future_gap_doc["gaps"][0].update(valid_gap, detected_at="2026-08-15T00:00:00Z")
    future_transport = InMemoryDataPlatformTransport()
    future_transport.store_document("emgi.data-gap.v1", "gap-doc-001", future_gap_doc)
    future_app = FastAPI()
    future_app.include_router(
        create_market_intelligence_router(facade=MarketDataFacade(transport=future_transport)),
        prefix="/api/v1",
    )
    with TestClient(future_app) as client:
        resp = client.get("/api/v1/market-intelligence/data-gaps", headers=HEADERS_EXPANSION_ALPHA)
        assert resp.status_code == 422, resp.text
        assert "gaps.detected_at:after_generated_at" in resp.json()["detail"]["details"]["integrity_violations"]


def test_round7_coverage_cell_completeness_and_freshness_evaluated_at(
    sample_coverage_surface_payload: dict[str, Any],
) -> None:
    """Contradictory CoverageCell states/counts and future freshness.evaluated_at must fail 422 while preserving valid gaps."""
    def _base_ready_surface() -> dict[str, Any]:
        surf = json.loads(json.dumps(sample_coverage_surface_payload))
        surf.pop("coverage_percentage", None)
        surf.pop("overall_state", None)
        surf["store_timezone"] = "Asia/Taipei"
        surf["spatial_grain"] = "h3_cell"
        surf["temporal_grain"] = "month"
        surf["readiness"] = "ready"
        surf["readiness_reasons"] = [
            {"code": "complete_coverage", "severity": "informational", "detail": "complete"}
        ]
        surf["knowledge_as_of"] = "2026-08-14T00:00:00Z"
        surf["cells"][0]["knowledge_as_of"] = "2026-08-14T00:00:00Z"
        surf["blockers"] = []
        return surf

    from packages.oday_data_product_contracts_client import load_release

    cov_schema = load_release().schema_for(load_release().pin.contract("emgi.coverage-surface.v1"))
    cov_validator = Draft202012Validator(cov_schema)

    bad_source_err = _base_ready_surface()
    bad_source_err["cells"][0]["state"] = "source_error"

    bad_empty_nonzero = _base_ready_surface()
    bad_empty_nonzero["cells"][0]["state"] = "empty"

    bad_future_eval = _base_ready_surface()
    bad_future_eval["freshness"]["evaluated_at"] = "2026-08-15T00:00:00Z"

    for payload, expected_violations in (
        (bad_source_err, ("cells.is_complete:contradicts_state", "cells.readiness:contradicts_state")),
        (bad_empty_nonzero, ("cells.state:empty_with_observations",)),
        (bad_future_eval, ("freshness.evaluated_at:after_surface_generated_at",)),
    ):
        assert list(cov_validator.iter_errors(payload)) == []
        t = InMemoryDataPlatformTransport()
        t.store_document("emgi.coverage-surface.v1", "cov-surface-001", payload)
        app = FastAPI()
        app.include_router(
            create_market_intelligence_router(facade=MarketDataFacade(transport=t)),
            prefix="/api/v1",
        )
        with TestClient(app) as client:
            resp = client.get(
                "/api/v1/market-intelligence/coverage",
                params={"surface_id": "cov-surface-001"},
                headers=HEADERS_EXPANSION_ALPHA,
            )
        assert resp.status_code == 422, resp.text
        violations = resp.json()["detail"]["details"]["integrity_violations"]
        for expected in expected_violations:
            assert expected in violations

    # Positive 1: affirmatively empty ready cell (observed_count=0, is_complete=True, negative_evidence_valid=True) returns 200.
    valid_empty_ready = _base_ready_surface()
    valid_empty_ready["cells"][0]["state"] = "empty"
    valid_empty_ready["cells"][0]["observed_count"] = 0
    valid_empty_ready["cells"][0]["expected_count"] = 0
    valid_empty_ready["cells"][0]["is_complete"] = True
    valid_empty_ready["cells"][0]["negative_evidence_valid"] = True
    valid_empty_ready["cells"][0]["readiness"] = "ready"
    valid_empty_ready["state_breakdown"]["empty"] = 1

    # Positive 2: legitimate blocked surface with source_error cell (is_complete=False, negative_evidence_valid=False, readiness=blocked) returns 200.
    valid_blocked_gap = _base_ready_surface()
    valid_blocked_gap["readiness"] = "blocked"
    valid_blocked_gap["readiness_reasons"] = [
        {"code": "source_error", "severity": "blocking", "detail": "upstream source error"}
    ]
    valid_blocked_gap["cells"][0]["state"] = "source_error"
    valid_blocked_gap["state_breakdown"]["source_error"] = 1
    valid_blocked_gap["cells"][0]["observed_count"] = 0
    valid_blocked_gap["cells"][0]["is_complete"] = False
    valid_blocked_gap["cells"][0]["negative_evidence_valid"] = False
    valid_blocked_gap["cells"][0]["readiness"] = "blocked"

    for ok_payload, expect_readiness in ((valid_empty_ready, "ready"), (valid_blocked_gap, "blocked")):
        assert list(cov_validator.iter_errors(ok_payload)) == []
        t = InMemoryDataPlatformTransport()
        t.store_document("emgi.coverage-surface.v1", "cov-surface-001", ok_payload)
        app = FastAPI()
        app.include_router(
            create_market_intelligence_router(facade=MarketDataFacade(transport=t)),
            prefix="/api/v1",
        )
        with TestClient(app) as client:
            resp = client.get(
                "/api/v1/market-intelligence/coverage",
                params={"surface_id": "cov-surface-001"},
                headers=HEADERS_EXPANSION_ALPHA,
            )
        assert resp.status_code == 200, resp.text
        assert resp.json()["readiness"] == expect_readiness


def test_round8_acquisition_plan_record_lookup_and_tenant_conflict(
    sample_acquisition_plan_payload: dict[str, Any],
) -> None:
    """Acquisition plan record reads enforce authoritative tenant scope and reject conflicting envelopes."""
    beta_plan = json.loads(json.dumps(sample_acquisition_plan_payload))
    beta_plan["tenant_id"] = TENANT_BETA

    transport = InMemoryDataPlatformTransport()
    transport.store_record("emgi.data-acquisition-plan.v1", beta_plan)
    app = FastAPI()
    app.include_router(
        create_market_intelligence_router(facade=MarketDataFacade(transport=transport)),
        prefix="/api/v1",
    )
    with TestClient(app) as client:
        alpha_list = client.get(
            "/api/v1/market-intelligence/acquisition-plans",
            headers=HEADERS_EXPANSION_ALPHA,
        )
        assert alpha_list.status_code == 200, alpha_list.text
        assert alpha_list.json()["count"] == 0

        alpha_get = client.get(
            "/api/v1/market-intelligence/acquisition-plans/plan-acq-001",
            headers=HEADERS_EXPANSION_ALPHA,
        )
        assert alpha_get.status_code == 404, alpha_get.text

        beta_list = client.get(
            "/api/v1/market-intelligence/acquisition-plans",
            headers=HEADERS_EXPANSION_BETA,
        )
        assert beta_list.status_code == 200, beta_list.text
        assert beta_list.json()["count"] == 1
        assert beta_list.json()["items"][0]["plan_id"] == "plan-acq-001"

        beta_get = client.get(
            "/api/v1/market-intelligence/acquisition-plans/plan-acq-001",
            headers=HEADERS_EXPANSION_BETA,
        )
        assert beta_get.status_code == 200, beta_get.text
        assert beta_get.json()["plan_id"] == "plan-acq-001"

        # Conflicting metadata.tenant_id must fail closed 403 for both tenants on list and get-by-id.
        beta_plan["metadata"]["tenant_id"] = TENANT_ALPHA
        for headers in (HEADERS_EXPANSION_ALPHA, HEADERS_EXPANSION_BETA):
            for path in (
                "/api/v1/market-intelligence/acquisition-plans",
                "/api/v1/market-intelligence/acquisition-plans/plan-acq-001",
            ):
                conflict_resp = client.get(path, headers=headers)
                assert conflict_resp.status_code == 403, (headers, path, conflict_resp.text)
                assert conflict_resp.json()["detail"]["code"] == "cross_tenant_access_denied"
                assert "plan-acq-001" not in conflict_resp.text
                assert "site-taipei-002" not in conflict_resp.text

    # Malformed non-object metadata on an authorized acquisition plan record must return 422.
    bad_meta_plan = json.loads(json.dumps(sample_acquisition_plan_payload))
    bad_meta_plan["metadata"] = ["not-an-object"]
    bad_transport = InMemoryDataPlatformTransport()
    bad_transport.store_record("emgi.data-acquisition-plan.v1", bad_meta_plan)
    bad_app = FastAPI()
    bad_app.include_router(
        create_market_intelligence_router(facade=MarketDataFacade(transport=bad_transport)),
        prefix="/api/v1",
    )
    with TestClient(bad_app) as bad_client:
        for path in (
            "/api/v1/market-intelligence/acquisition-plans",
            "/api/v1/market-intelligence/acquisition-plans/plan-acq-001",
        ):
            bad_resp = bad_client.get(path, headers=HEADERS_EXPANSION_ALPHA)
            assert bad_resp.status_code == 422, (path, bad_resp.text)
            detail = bad_resp.json()["detail"]
            assert detail["code"] == "market_intelligence_validation_error"
            assert "metadata:type" in detail["details"]["integrity_violations"]


def test_round8_coverage_surface_stale_freshness_oldest_cutoff_dataset_ids_and_age_seconds(
    sample_coverage_surface_payload: dict[str, Any],
) -> None:
    """Reject stale ready cells, future oldest_knowledge_as_of, empty dataset_ids, and negative age_seconds while preserving valid gaps."""
    from packages.oday_data_product_contracts_client import load_release

    def _single_cell_ready_surface() -> dict[str, Any]:
        surf = json.loads(json.dumps(sample_coverage_surface_payload))
        surf.pop("coverage_percentage", None)
        surf.pop("overall_state", None)
        surf["store_timezone"] = "Asia/Taipei"
        surf["spatial_grain"] = "h3_cell"
        surf["temporal_grain"] = "month"
        surf["readiness"] = "ready"
        surf["readiness_reasons"] = [
            {"code": "complete_coverage", "severity": "informational", "detail": "complete"}
        ]
        surf["knowledge_as_of"] = "2026-08-14T00:00:00Z"
        surf["cells"][0]["expected_count"] = 150
        surf["cells"][0]["knowledge_as_of"] = "2026-08-14T00:00:00Z"
        surf["state_breakdown"].update({"complete": 1, "partial": 0})
        surf["search_completeness"].update({"complete": 1, "partial": 0})
        surf["blockers"] = []
        return surf

    cov_schema = load_release().schema_for(load_release().pin.contract("emgi.coverage-surface.v1"))
    cov_validator = Draft202012Validator(cov_schema)

    def _get_cov(payload: dict[str, Any]) -> Any:
        t = InMemoryDataPlatformTransport()
        t.store_document("emgi.coverage-surface.v1", "cov-surface-001", payload)
        app = FastAPI()
        app.include_router(
            create_market_intelligence_router(facade=MarketDataFacade(transport=t)),
            prefix="/api/v1",
        )
        with TestClient(app) as client:
            return client.get(
                "/api/v1/market-intelligence/coverage",
                params={"surface_id": "cov-surface-001"},
                headers=HEADERS_EXPANSION_ALPHA,
            )

    # Positive control: single-cell ready surface returns 200.
    ok_ready = _single_cell_ready_surface()
    assert list(cov_validator.iter_errors(ok_ready)) == []
    ok_resp = _get_cov(ok_ready)
    assert ok_resp.status_code == 200, ok_resp.text
    assert ok_resp.json()["readiness"] == "ready"

    # Negative 1 & 2: schema-valid contradictory stale cell or future oldest_knowledge_as_of.
    stale_cell_ready = _single_cell_ready_surface()
    stale_cell_ready["cells"][0]["freshness_state"] = "stale"

    future_oldest = _single_cell_ready_surface()
    future_oldest["freshness"]["oldest_knowledge_as_of"] = "2026-08-15T00:00:00Z"
    future_oldest["freshness"]["newest_knowledge_as_of"] = None

    for schema_valid_bad, expected_violations in (
        (
            stale_cell_ready,
            (
                "cells.freshness_state:stale_when_ready",
                "freshness.state:contradicts_stale_cells",
                "freshness.stale_cell_count:understates_stale_cells",
            ),
        ),
        (
            future_oldest,
            (
                "freshness.oldest_knowledge_as_of:after_surface_knowledge_as_of",
                "freshness.oldest_knowledge_as_of:after_surface_generated_at",
                "freshness.oldest_knowledge_as_of:after_evaluated_at",
            ),
        ),
    ):
        assert list(cov_validator.iter_errors(schema_valid_bad)) == []
        resp = _get_cov(schema_valid_bad)
        assert resp.status_code == 422, resp.text
        violations = resp.json()["detail"]["details"]["integrity_violations"]
        for expected in expected_violations:
            assert expected in violations

    # Negative 3: dataset_ids=[] violates pinned minItems: 1.
    empty_datasets = _single_cell_ready_surface()
    empty_datasets["dataset_ids"] = []
    assert len(list(cov_validator.iter_errors(empty_datasets))) >= 1
    empty_ds_resp = _get_cov(empty_datasets)
    assert empty_ds_resp.status_code == 422, empty_ds_resp.text
    assert "dataset_ids:minItems" in empty_ds_resp.json()["detail"]["details"]["version_envelope_violations"]

    # Negative 4: cells[0].age_seconds=-1 violates pinned minimum: 0.
    neg_age = _single_cell_ready_surface()
    neg_age["cells"][0]["age_seconds"] = -1
    assert len(list(cov_validator.iter_errors(neg_age))) >= 1
    neg_age_resp = _get_cov(neg_age)
    assert neg_age_resp.status_code == 422, neg_age_resp.text
    assert "cells.age_seconds:minimum" in neg_age_resp.json()["detail"]["details"]["integrity_violations"]

    # Positive gap preservation: usable_with_gaps surface accurately reporting a stale cell returns 200.
    valid_stale_gap = _single_cell_ready_surface()
    valid_stale_gap["readiness"] = "usable_with_gaps"
    valid_stale_gap["readiness_reasons"] = [
        {"code": "stale_beyond_sla", "severity": "degrading", "detail": "cell stale"}
    ]
    valid_stale_gap["cells"][0]["readiness"] = "usable_with_gaps"
    valid_stale_gap["cells"][0]["freshness_state"] = "stale"
    valid_stale_gap["freshness"]["state"] = "stale"
    valid_stale_gap["freshness"]["stale_cell_count"] = 1
    assert list(cov_validator.iter_errors(valid_stale_gap)) == []
    gap_resp = _get_cov(valid_stale_gap)
    assert gap_resp.status_code == 200, gap_resp.text
    assert gap_resp.json()["readiness"] == "usable_with_gaps"


def test_round9_coverage_sla_quarantine_required_fields_and_types(
    sample_coverage_surface_payload: dict[str, Any],
) -> None:
    """Reject SLA-breached/quarantined ready cells and missing/malformed coverage fields pre-decode."""
    from packages.oday_data_product_contracts_client import load_release

    def _ready_sla_surface() -> dict[str, Any]:
        surf = json.loads(json.dumps(sample_coverage_surface_payload))
        surf.pop("coverage_percentage", None)
        surf.pop("overall_state", None)
        surf["store_timezone"] = "Asia/Taipei"
        surf["spatial_grain"] = "h3_cell"
        surf["temporal_grain"] = "month"
        surf["readiness"] = "ready"
        surf["readiness_reasons"] = [
            {"code": "complete_coverage", "severity": "informational", "detail": "complete"}
        ]
        surf["knowledge_as_of"] = "2026-08-14T00:00:00Z"
        surf["freshness"].update(
            {
                "evaluated_at": "2026-08-14T00:00:00Z",
                "max_age_seconds": 3600,
                "sla_seconds": 4000,
                "stale_cell_count": 0,
                "unknown_cell_count": 0,
            }
        )
        surf["cells"][0]["expected_count"] = 150
        surf["cells"][0]["knowledge_as_of"] = "2026-08-13T23:00:00Z"
        surf["cells"][0]["age_seconds"] = 3600
        surf["state_breakdown"].update({"complete": 1, "partial": 0})
        surf["search_completeness"].update({"complete": 1, "partial": 0})
        surf["blockers"] = []
        return surf

    cov_schema = load_release().schema_for(load_release().pin.contract("emgi.coverage-surface.v1"))
    cov_validator = Draft202012Validator(cov_schema)

    def _get_cov(payload: dict[str, Any]) -> Any:
        t = InMemoryDataPlatformTransport()
        t.store_document("emgi.coverage-surface.v1", "cov-surface-001", payload)
        app = FastAPI()
        app.include_router(
            create_market_intelligence_router(facade=MarketDataFacade(transport=t)),
            prefix="/api/v1",
        )
        with TestClient(app) as client:
            return client.get(
                "/api/v1/market-intelligence/coverage",
                params={"surface_id": "cov-surface-001"},
                headers=HEADERS_EXPANSION_ALPHA,
            )

    # Positive control: within SLA (3600 <= 4000) returns 200 ready.
    ok_ready = _ready_sla_surface()
    assert list(cov_validator.iter_errors(ok_ready)) == []
    ok_resp = _get_cov(ok_ready)
    assert ok_resp.status_code == 200, ok_resp.text
    assert ok_resp.json()["readiness"] == "ready"

    # Negative 1 & 2: schema-valid SLA breach and quarantined cell marked ready/complete -> 422.
    sla_breach_ready = _ready_sla_surface()
    sla_breach_ready["freshness"]["sla_seconds"] = 60

    quarantined_ready = _ready_sla_surface()
    quarantined_ready["cells"][0]["quarantine_reason"] = "authorization revoked"

    for schema_valid_bad in (sla_breach_ready, quarantined_ready):
        assert list(cov_validator.iter_errors(schema_valid_bad)) == []
        resp = _get_cov(schema_valid_bad)
        assert resp.status_code == 422, resp.text
        assert resp.json()["detail"]["code"] == "market_intelligence_validation_error"

    # Negative 3..6: deleting required CoverageCell / FreshnessSummary fields fails 422 pre-decode.
    missing_cell_fresh = _ready_sla_surface()
    del missing_cell_fresh["cells"][0]["freshness_state"]

    missing_cell_obs = _ready_sla_surface()
    del missing_cell_obs["cells"][0]["observed_count"]

    missing_stale_cnt = _ready_sla_surface()
    del missing_stale_cnt["freshness"]["stale_cell_count"]

    missing_unknown_cnt = _ready_sla_surface()
    del missing_unknown_cnt["freshness"]["unknown_cell_count"]

    for missing_payload, expected_violation in (
        (missing_cell_fresh, "cells.freshness_state:required"),
        (missing_cell_obs, "cells.observed_count:required"),
        (missing_stale_cnt, "freshness.stale_cell_count:required"),
        (missing_unknown_cnt, "freshness.unknown_cell_count:required"),
    ):
        resp = _get_cov(missing_payload)
        assert resp.status_code == 422, resp.text
        detail = resp.json()["detail"]
        assert detail["code"] == "market_intelligence_validation_error"
        assert expected_violation in detail["details"]["version_envelope_violations"]

    # Negative 7..9: list values in state/readiness return 422 (never 500 unhashable list).
    bad_cell_state = _ready_sla_surface()
    bad_cell_state["cells"][0]["state"] = []

    bad_cell_readiness = _ready_sla_surface()
    bad_cell_readiness["cells"][0]["readiness"] = []

    bad_surf_readiness = _ready_sla_surface()
    bad_surf_readiness["readiness"] = []

    for list_payload, expected_violation in (
        (bad_cell_state, "cells.state:type"),
        (bad_cell_readiness, "cells.readiness:type"),
        (bad_surf_readiness, "readiness:type"),
    ):
        resp = _get_cov(list_payload)
        assert resp.status_code == 422, resp.text
        detail = resp.json()["detail"]
        assert detail["code"] == "market_intelligence_validation_error"
        assert expected_violation in detail["details"]["version_envelope_violations"]

    # Positive gap controls: accurate SLA-stale and quarantined blocked surfaces return 200.
    valid_sla_gap = _ready_sla_surface()
    valid_sla_gap["readiness"] = "blocked"
    valid_sla_gap["readiness_reasons"] = [
        {"code": "stale_beyond_sla", "severity": "blocking", "detail": "beyond SLA"}
    ]
    valid_sla_gap["freshness"].update({"sla_seconds": 60, "state": "stale", "stale_cell_count": 1})
    valid_sla_gap["cells"][0].update({"freshness_state": "stale", "readiness": "blocked"})
    assert list(cov_validator.iter_errors(valid_sla_gap)) == []
    sla_gap_resp = _get_cov(valid_sla_gap)
    assert sla_gap_resp.status_code == 200, sla_gap_resp.text
    assert sla_gap_resp.json()["readiness"] == "blocked"

    valid_quarantine_gap = _ready_sla_surface()
    valid_quarantine_gap["readiness"] = "blocked"
    valid_quarantine_gap["readiness_reasons"] = [
        {"code": "quarantined_partition", "severity": "blocking", "detail": "authorization revoked"}
    ]
    valid_quarantine_gap["cells"][0].update(
        {
            "state": "source_error",
            "is_complete": False,
            "negative_evidence_valid": False,
            "readiness": "blocked",
            "quarantine_reason": "authorization revoked",
        }
    )
    valid_quarantine_gap["state_breakdown"].update({"complete": 0, "source_error": 1})
    valid_quarantine_gap["search_completeness"].update({"complete": 0, "source_error": 1})
    assert list(cov_validator.iter_errors(valid_quarantine_gap)) == []
    q_gap_resp = _get_cov(valid_quarantine_gap)
    assert q_gap_resp.status_code == 200, q_gap_resp.text
    assert q_gap_resp.json()["readiness"] == "blocked"


def test_round9_acquisition_plan_nested_policy_tenant_conflict(
    sample_acquisition_plan_payload: dict[str, Any],
) -> None:
    """Nested policy.tenant_id conflicting with metadata.tenant_id must fail 403 across list and get-by-id."""
    from packages.oday_data_product_contracts_client import load_release

    plan_schema = load_release().schema_for(
        load_release().pin.contract("emgi.data-acquisition-plan.v1")
    )
    plan_validator = Draft202012Validator(plan_schema)

    def _make_plan(*, policy_tenant: str) -> dict[str, Any]:
        plan = json.loads(json.dumps(sample_acquisition_plan_payload))
        plan.pop("tenant_id", None)
        plan["metadata"] = {"created_by": "expansion_team", "tenant_id": TENANT_ALPHA}
        plan["policy"] = {"tenant_id": policy_tenant, "max_budget_units": 345}
        return plan

    bad_plan = _make_plan(policy_tenant=TENANT_BETA)
    assert list(plan_validator.iter_errors(bad_plan)) == []

    bad_transport = InMemoryDataPlatformTransport()
    bad_transport.store_record("emgi.data-acquisition-plan.v1", bad_plan)
    bad_app = FastAPI()
    bad_app.include_router(
        create_market_intelligence_router(facade=MarketDataFacade(transport=bad_transport)),
        prefix="/api/v1",
    )
    with TestClient(bad_app) as client:
        for path in (
            "/api/v1/market-intelligence/acquisition-plans",
            "/api/v1/market-intelligence/acquisition-plans/plan-acq-001",
        ):
            resp = client.get(path, headers=HEADERS_EXPANSION_ALPHA)
            assert resp.status_code == 403, (path, resp.text)
            assert resp.json()["detail"]["code"] == "cross_tenant_access_denied"
            assert TENANT_BETA not in resp.text
            assert "345" not in resp.text

    ok_plan = _make_plan(policy_tenant=TENANT_ALPHA)
    assert list(plan_validator.iter_errors(ok_plan)) == []
    ok_transport = InMemoryDataPlatformTransport()
    ok_transport.store_record("emgi.data-acquisition-plan.v1", ok_plan)
    ok_app = FastAPI()
    ok_app.include_router(
        create_market_intelligence_router(facade=MarketDataFacade(transport=ok_transport)),
        prefix="/api/v1",
    )
    with TestClient(ok_app) as client:
        ok_list = client.get(
            "/api/v1/market-intelligence/acquisition-plans",
            headers=HEADERS_EXPANSION_ALPHA,
        )
        assert ok_list.status_code == 200, ok_list.text
        assert ok_list.json()["count"] == 1
        ok_get = client.get(
            "/api/v1/market-intelligence/acquisition-plans/plan-acq-001",
            headers=HEADERS_EXPANSION_ALPHA,
        )
        assert ok_get.status_code == 200, ok_get.text
        assert ok_get.json()["policy"]["max_budget_units"] == 345


def test_round9_data_gap_ambiguous_duplicate_records_rejected_order_independent(
    sample_data_gap_payload: dict[str, Any],
) -> None:
    """Conflicting DataGap records sharing gap_id must fail 422 regardless of insertion order."""
    from packages.oday_data_product_contracts_client import load_release

    cov_schema = load_release().schema_for(load_release().pin.contract("emgi.coverage-surface.v1"))
    cov_defs = cov_schema.get("$defs", {})
    gap_validator = Draft202012Validator({**cov_defs["DataGap"], "$defs": cov_defs})

    gap_false = json.loads(json.dumps(sample_data_gap_payload["gaps"][0]))
    gap_false.update(
        metadata={"tenant_id": TENANT_ALPHA},
        gap_kind="stale",
        reason_code="stale_beyond_sla",
        remediation="await_scheduled_refresh",
        blocking=False,
    )
    gap_true = json.loads(json.dumps(gap_false))
    gap_true.update(blocking=True, detail="blocking")

    assert list(gap_validator.iter_errors(gap_false)) == []
    assert list(gap_validator.iter_errors(gap_true)) == []

    gap_false_top = {
        k: v for k, v in gap_false.items() if k != "metadata"
    } | {"tenant_id": TENANT_ALPHA}
    gap_true_top = {
        k: v for k, v in gap_true.items() if k != "metadata"
    } | {"tenant_id": TENANT_ALPHA}

    for ordered_records in (
        [gap_false, gap_true],
        [gap_true, gap_false],
        [gap_false_top, gap_true_top],
        [gap_true_top, gap_false_top],
    ):
        t = InMemoryDataPlatformTransport()
        for rec in ordered_records:
            t.store_record("emgi.data-gap.v1", rec)
        app = FastAPI()
        app.include_router(
            create_market_intelligence_router(facade=MarketDataFacade(transport=t)),
            prefix="/api/v1",
        )
        with TestClient(app) as client:
            for path in (
                "/api/v1/market-intelligence/data-gaps/gap-rent-xinyi-01",
                "/api/v1/market-intelligence/data-gaps",
            ):
                resp = client.get(path, headers=HEADERS_EXPANSION_ALPHA)
                assert resp.status_code == 422, (path, resp.text)
                detail = resp.json()["detail"]
                assert detail["code"] == "market_intelligence_validation_error"
                assert "gaps:ambiguous_target" in detail["details"]["integrity_violations"]


def test_round10_coverage_evaluated_at_upper_bound_and_naive_timestamps(
    sample_coverage_surface_payload: dict[str, Any],
) -> None:
    """Coverage evaluation timestamps must reject cells newer than evaluated_at and naive ISO timestamps with 422."""
    from packages.oday_data_product_contracts_client import load_release

    cov_schema = load_release().schema_for(load_release().pin.contract("emgi.coverage-surface.v1"))
    cov_validator = Draft202012Validator(cov_schema)

    def _ready_surface() -> dict[str, Any]:
        surf = json.loads(json.dumps(sample_coverage_surface_payload))
        surf.pop("coverage_percentage", None)
        surf.pop("overall_state", None)
        surf["store_timezone"] = "Asia/Taipei"
        surf["spatial_grain"] = "h3_cell"
        surf["temporal_grain"] = "month"
        surf["readiness"] = "ready"
        surf["readiness_reasons"] = [
            {"code": "complete_coverage", "severity": "informational", "detail": "complete"}
        ]
        surf["knowledge_as_of"] = "2026-08-14T00:00:00Z"
        surf["freshness"].update(
            {
                "evaluated_at": "2026-08-14T00:00:00Z",
                "max_age_seconds": 3600,
                "sla_seconds": 4000,
                "stale_cell_count": 0,
                "unknown_cell_count": 0,
            }
        )
        surf["cells"][0]["expected_count"] = 150
        surf["cells"][0]["knowledge_as_of"] = "2026-08-13T23:00:00Z"
        surf["cells"][0]["age_seconds"] = 3600
        surf["state_breakdown"].update({"complete": 1, "partial": 0})
        surf["search_completeness"].update({"complete": 1, "partial": 0})
        surf["blockers"] = []
        return surf

    def _get_cov(payload: dict[str, Any]) -> Any:
        t = InMemoryDataPlatformTransport()
        t.store_document("emgi.coverage-surface.v1", "cov-surface-001", payload)
        app = FastAPI()
        app.include_router(
            create_market_intelligence_router(facade=MarketDataFacade(transport=t)),
            prefix="/api/v1",
        )
        with TestClient(app) as client:
            return client.get(
                "/api/v1/market-intelligence/coverage",
                params={"surface_id": "cov-surface-001"},
                headers=HEADERS_EXPANSION_ALPHA,
            )

    ok_surf = _ready_surface()
    assert list(cov_validator.iter_errors(ok_surf)) == []
    ok_resp = _get_cov(ok_surf)
    assert ok_resp.status_code == 200, ok_resp.text
    assert ok_resp.json()["readiness"] == "ready"

    # Negative 1: evaluated_at earlier than cell knowledge_as_of even without newest_knowledge_as_of -> 422.
    early_eval = _ready_surface()
    early_eval["freshness"]["evaluated_at"] = "2026-08-13T22:00:00Z"
    assert list(cov_validator.iter_errors(early_eval)) == []
    early_resp = _get_cov(early_eval)
    assert early_resp.status_code == 422, early_resp.text
    assert "cells.knowledge_as_of:after_evaluated_at" in (
        early_resp.json()["detail"]["details"]["integrity_violations"]
    )

    # Negative 2 & 3: timezone-naive cell or summary knowledge_as_of -> controlled 422 (never 500).
    naive_cell = _ready_surface()
    naive_cell["cells"][0]["knowledge_as_of"] = "2026-08-13T23:00:00"
    naive_cell_resp = _get_cov(naive_cell)
    assert naive_cell_resp.status_code == 422, naive_cell_resp.text
    assert "cells.knowledge_as_of:format" in (
        naive_cell_resp.json()["detail"]["details"]["integrity_violations"]
    )

    naive_oldest = _ready_surface()
    naive_oldest["freshness"]["oldest_knowledge_as_of"] = "2026-08-13T23:00:00"
    naive_oldest_resp = _get_cov(naive_oldest)
    assert naive_oldest_resp.status_code == 422, naive_oldest_resp.text
    assert "freshness.oldest_knowledge_as_of:format" in (
        naive_oldest_resp.json()["detail"]["details"]["integrity_violations"]
    )


def test_round10_acquisition_plan_document_and_record_conflict_consistent(
    sample_acquisition_plan_payload: dict[str, Any],
) -> None:
    """List and get-by-id acquisition-plan reads must share document+record conflict detection."""
    from packages.oday_data_product_contracts_client import load_release

    plan_schema = load_release().schema_for(
        load_release().pin.contract("emgi.data-acquisition-plan.v1")
    )
    plan_validator = Draft202012Validator(plan_schema)

    def _make_plan(status_value: str) -> dict[str, Any]:
        plan = json.loads(json.dumps(sample_acquisition_plan_payload))
        plan.pop("tenant_id", None)
        plan["status"] = status_value
        plan["metadata"] = {"created_by": "expansion_team", "tenant_id": TENANT_ALPHA}
        plan["policy"] = {"tenant_id": TENANT_ALPHA, "max_budget_units": 345}
        assert list(plan_validator.iter_errors(plan)) == []
        return plan

    plan_proposed = _make_plan("proposed")
    plan_cancelled = _make_plan("cancelled")

    for doc_payload, rec_payload in (
        (plan_proposed, plan_cancelled),
        (plan_cancelled, plan_proposed),
    ):
        t = InMemoryDataPlatformTransport()
        t.store_document("emgi.data-acquisition-plan.v1", "doc-acq-001", doc_payload)
        t.store_record("emgi.data-acquisition-plan.v1", rec_payload)
        app = FastAPI()
        app.include_router(
            create_market_intelligence_router(facade=MarketDataFacade(transport=t)),
            prefix="/api/v1",
        )
        with TestClient(app) as client:
            for path in (
                "/api/v1/market-intelligence/acquisition-plans",
                "/api/v1/market-intelligence/acquisition-plans/plan-acq-001",
            ):
                resp = client.get(path, headers=HEADERS_EXPANSION_ALPHA)
                assert resp.status_code == 422, (path, resp.text)
                detail = resp.json()["detail"]
                assert detail["code"] == "market_intelligence_validation_error"
                assert "plans:ambiguous_target" in detail["details"]["integrity_violations"]

    # Positive control: identical plan in both document and record succeeds consistently.
    ok_t = InMemoryDataPlatformTransport()
    ok_t.store_document("emgi.data-acquisition-plan.v1", "doc-acq-001", plan_proposed)
    ok_t.store_record("emgi.data-acquisition-plan.v1", json.loads(json.dumps(plan_proposed)))
    ok_app = FastAPI()
    ok_app.include_router(
        create_market_intelligence_router(facade=MarketDataFacade(transport=ok_t)),
        prefix="/api/v1",
    )
    with TestClient(ok_app) as client:
        resp_list = client.get(
            "/api/v1/market-intelligence/acquisition-plans",
            headers=HEADERS_EXPANSION_ALPHA,
        )
        assert resp_list.status_code == 200, resp_list.text
        assert resp_list.json()["count"] == 1
        resp_get = client.get(
            "/api/v1/market-intelligence/acquisition-plans/plan-acq-001",
            headers=HEADERS_EXPANSION_ALPHA,
        )
        assert resp_get.status_code == 200, resp_get.text
        assert resp_get.json()["status"] == "proposed"


def _ready_coverage_surface(
    base: dict[str, Any], *, keep_optional_ages: bool = False
) -> dict[str, Any]:
    surf = json.loads(json.dumps(base))
    surf["knowledge_as_of"] = "2026-08-14T00:00:00Z"
    surf["freshness"].update(
        {
            "evaluated_at": "2026-08-14T00:00:00Z",
            "sla_seconds": 4000,
            "stale_cell_count": 0,
            "unknown_cell_count": 0,
            "newest_knowledge_as_of": "2026-08-13T23:00:00Z",
        }
    )
    surf["cells"][0]["expected_count"] = 150
    if not keep_optional_ages:
        surf["freshness"].pop("max_age_seconds", None)
        surf["cells"][0].pop("knowledge_as_of", None)
        surf["cells"][0].pop("age_seconds", None)
    else:
        surf["freshness"]["max_age_seconds"] = 3600
        surf["cells"][0]["knowledge_as_of"] = "2026-08-13T23:00:00Z"
        surf["cells"][0]["age_seconds"] = 3600
    surf["state_breakdown"].update({"complete": 1, "partial": 0})
    surf["search_completeness"].update({"complete": 1, "partial": 0})
    surf["blockers"] = []
    return surf


def test_round11_coverage_newest_knowledge_as_of_exceeds_sla_and_undeclared_coverage_tenant(
    sample_coverage_surface_payload: dict[str, Any],
) -> None:
    """CoverageSurface must fail closed when newest_knowledge_as_of exceeds SLA or tenant comes from undeclared fields."""
    from modules.market_intelligence_api.application.auth import (
        MarketIntelligenceAuthorizationError,
    )
    from packages.oday_data_product_contracts_client import load_release
    from shared.auth import Principal, Scope

    cov_schema = load_release().schema_for(load_release().pin.contract("emgi.coverage-surface.v1"))
    cov_validator = Draft202012Validator(cov_schema)

    def _ready_surface(*, keep_optional_ages: bool = False) -> dict[str, Any]:
        return _ready_coverage_surface(
            sample_coverage_surface_payload, keep_optional_ages=keep_optional_ages
        )

    def _get_cov(payload: dict[str, Any]) -> Any:
        t = InMemoryDataPlatformTransport()
        t.store_document("emgi.coverage-surface.v1", "cov-surface-001", payload)
        app = FastAPI()
        app.include_router(
            create_market_intelligence_router(facade=MarketDataFacade(transport=t)),
            prefix="/api/v1",
        )
        with TestClient(app) as client:
            return client.get(
                "/api/v1/market-intelligence/coverage",
                params={"surface_id": "cov-surface-001"},
                headers=HEADERS_EXPANSION_ALPHA,
            )

    # Finding 3a: newest_knowledge_as_of within SLA (3600s <= 4000s) -> passes pin and returns 200 ready/fresh.
    ok_surf = _ready_surface()
    assert list(cov_validator.iter_errors(ok_surf)) == []
    ok_resp = _get_cov(ok_surf)
    assert ok_resp.status_code == 200, ok_resp.text
    assert ok_resp.json()["readiness"] == "ready"
    assert ok_resp.json()["freshness"]["state"] == "fresh"

    # Finding 3b: newest_knowledge_as_of exceeds SLA (7200s > 4000s) without oldest_knowledge_as_of -> 422 exceeds_sla.
    expired_newest = _ready_surface()
    expired_newest["freshness"]["newest_knowledge_as_of"] = "2026-08-13T22:00:00Z"
    assert list(cov_validator.iter_errors(expired_newest)) == []
    expired_resp = _get_cov(expired_newest)
    assert expired_resp.status_code == 422, expired_resp.text
    expired_violations = expired_resp.json()["detail"]["details"]["integrity_violations"]
    assert "freshness.state:exceeds_sla" in expired_violations
    assert "readiness:exceeds_sla" in expired_violations
    assert "cells.freshness_state:exceeds_sla" in expired_violations
    assert "cells.readiness:exceeds_sla" in expired_violations
    assert "freshness.stale_cell_count:understates_stale_cells" in expired_violations

    # Finding 3c: newest + oldest both 22:00Z -> also 422 exceeds_sla.
    expired_both = _ready_surface()
    expired_both["freshness"]["newest_knowledge_as_of"] = "2026-08-13T22:00:00Z"
    expired_both["freshness"]["oldest_knowledge_as_of"] = "2026-08-13T22:00:00Z"
    assert list(cov_validator.iter_errors(expired_both)) == []
    both_resp = _get_cov(expired_both)
    assert both_resp.status_code == 422, both_resp.text
    assert "readiness:exceeds_sla" in both_resp.json()["detail"]["details"]["integrity_violations"]

    # Finding 3d: stale control marked stale/usable_with_gaps passes pin and returns 200.
    stale_ok = _ready_surface()
    stale_ok["readiness"] = "usable_with_gaps"
    stale_ok["freshness"]["newest_knowledge_as_of"] = "2026-08-13T22:00:00Z"
    stale_ok["freshness"]["state"] = "stale"
    stale_ok["freshness"]["stale_cell_count"] = 1
    stale_ok["cells"][0]["freshness_state"] = "stale"
    stale_ok["cells"][0]["readiness"] = "usable_with_gaps"
    assert list(cov_validator.iter_errors(stale_ok)) == []
    stale_resp = _get_cov(stale_ok)
    assert stale_resp.status_code == 200, stale_resp.text
    assert stale_resp.json()["readiness"] == "usable_with_gaps"

    # Finding 4: CoverageSurface tenant ownership must rely only on contract-declared tenant fields.
    full_ok = _ready_surface(keep_optional_ages=True)
    assert list(cov_validator.iter_errors(full_ok)) == []
    full_ok_resp = _get_cov(full_ok)
    assert full_ok_resp.status_code == 200, full_ok_resp.text
    assert full_ok_resp.json()["tenant_id"] == TENANT_ALPHA

    unscoped = _ready_surface(keep_optional_ages=True)
    unscoped.pop("tenant_id", None)
    assert _get_cov(unscoped).status_code == 404

    undeclared_cov_tenant = _ready_surface(keep_optional_ages=True)
    undeclared_cov_tenant.pop("tenant_id", None)
    undeclared_cov_tenant["coverage"] = {"tenant_id": TENANT_ALPHA}
    assert list(cov_validator.iter_errors(undeclared_cov_tenant)) != []
    assert _get_cov(undeclared_cov_tenant).status_code == 404

    admin_t = InMemoryDataPlatformTransport()
    admin_t.store_document("emgi.coverage-surface.v1", "cov-surface-001", undeclared_cov_tenant)
    admin_repo = DataPlatformMarketIntelligenceRepository(facade=MarketDataFacade(transport=admin_t))
    platform_admin = Principal(
        subject_id="platform-admin-1",
        roles=frozenset({Role.PLATFORM_ADMIN}),
        scope=Scope(),
        authenticated=True,
    )
    with pytest.raises(MarketIntelligenceAuthorizationError) as admin_exc:
        admin_repo.get_coverage_surface("cov-surface-001", principal=platform_admin)
    assert admin_exc.value.code == "cross_tenant_access_denied"

    undeclared_camel = _ready_surface(keep_optional_ages=True)
    undeclared_camel.pop("tenant_id", None)
    undeclared_camel["tenantId"] = TENANT_ALPHA
    assert _get_cov(undeclared_camel).status_code == 404

    conflicting_cov_tenant = _ready_surface(keep_optional_ages=True)
    conflicting_cov_tenant["coverage"] = {"tenant_id": TENANT_BETA}
    conflict_resp = _get_cov(conflicting_cov_tenant)
    assert conflict_resp.status_code == 403, conflict_resp.text
    assert conflict_resp.json()["detail"]["code"] == "cross_tenant_access_denied"


def _get_coverage(
    *, documents: tuple[dict[str, Any], ...] = (), records: tuple[dict[str, Any], ...] = (), **query: str
) -> Any:
    transport = InMemoryDataPlatformTransport()
    for idx, payload in enumerate(documents):
        transport.store_document("emgi.coverage-surface.v1", f"cov-doc-{idx}", payload)
    for payload in records:
        transport.store_record("emgi.coverage-surface.v1", payload)
    app = FastAPI()
    app.include_router(
        create_market_intelligence_router(facade=MarketDataFacade(transport=transport)),
        prefix="/api/v1",
    )
    with TestClient(app) as client:
        return client.get(
            "/api/v1/market-intelligence/coverage", params=query, headers=HEADERS_EXPANSION_ALPHA
        )


def _assert_coverage_schema_valid(*payloads: dict[str, Any]) -> None:
    from packages.oday_data_product_contracts_client import load_release

    release = load_release()
    validator = Draft202012Validator(
        release.schema_for(release.pin.contract("emgi.coverage-surface.v1"))
    )
    for payload in payloads:
        assert list(validator.iter_errors(payload)) == []


# What a summary that calls everything current also fails once a cell is declared stale.
_SUMMARY_DENIES_STALE_CELLS = {
    "freshness.state:contradicts_stale_cells",
    "freshness.stale_cell_count:understates_stale_cells",
}


def _declared_violations(resp: Any, code: str) -> list[str]:
    """The violations of a declaration itself, for a surface whose summary reads fresh."""
    violations = _coverage_violations(resp)
    if code == "stale_beyond_sla":
        assert "freshness.state:contradicts_stale_cells" in violations
    return [name for name in violations if name not in _SUMMARY_DENIES_STALE_CELLS]


def _block_for(surf: dict[str, Any], code: str, index: int = 0) -> None:
    """Show one cell as blocked, labelled for what is declared about it."""
    surf["cells"][index]["readiness"] = "blocked"
    state = {"stale_beyond_sla": "stale", "freshness_unknown": "unknown"}.get(code)
    if state is not None:
        surf["cells"][index]["freshness_state"] = state
        surf["freshness"].update({"state": state, f"{state}_cell_count": 1})


def _stale_coverage_surface(base: dict[str, Any]) -> dict[str, Any]:
    surf = _ready_coverage_surface(base)
    surf["readiness"] = surf["cells"][0]["readiness"] = "usable_with_gaps"
    surf["freshness"].update({"state": "stale", "stale_cell_count": 1})
    surf["freshness"].pop("newest_knowledge_as_of")
    surf["knowledge_as_of"] = "2026-08-13T22:00:00Z"
    surf["cells"][0]["freshness_state"] = "stale"
    return surf


def test_round13_coverage_envelope_cutoff_bounds_freshness(
    sample_coverage_surface_payload: dict[str, Any],
) -> None:
    """The surface's own knowledge cutoff alone must be enough to expire it."""
    fresh = _ready_coverage_surface(sample_coverage_surface_payload)
    fresh["freshness"].pop("newest_knowledge_as_of")
    fresh["knowledge_as_of"] = "2026-08-13T23:00:00Z"
    expired = json.loads(json.dumps(fresh))
    expired["knowledge_as_of"] = "2026-08-13T22:00:00Z"
    stale = _stale_coverage_surface(sample_coverage_surface_payload)
    _assert_coverage_schema_valid(fresh, expired, stale)

    ok = _get_coverage(documents=(fresh,), surface_id="cov-surface-001")
    assert (ok.status_code, ok.json()["readiness"]) == (200, "ready")

    rejected = _get_coverage(documents=(expired,), surface_id="cov-surface-001")
    assert rejected.status_code == 422, rejected.text
    violations = rejected.json()["detail"]["details"]["integrity_violations"]
    assert "readiness:exceeds_sla" in violations
    assert "cells.freshness_state:exceeds_sla" in violations
    assert "freshness.stale_cell_count:understates_stale_cells" in violations

    # The same expired evidence stays displayable when it is honestly labelled.
    shown = _get_coverage(documents=(stale,), surface_id="cov-surface-001")
    assert (shown.status_code, shown.json()["freshness"]["state"]) == (200, "stale")


def test_round13_coverage_conflict_is_independent_of_storage_and_cell_filters(
    sample_coverage_surface_payload: dict[str, Any],
) -> None:
    """Neither the storage bucket nor a cell filter may pick a side of a conflict."""
    ready = _ready_coverage_surface(sample_coverage_surface_payload)
    stale = _stale_coverage_surface(sample_coverage_surface_payload)
    _assert_coverage_schema_valid(ready, stale)

    for query in (
        {"surface_id": "cov-surface-001"},
        {},
        {"surface_id": "cov-surface-001", "readiness": "ready"},
        {"readiness": "ready"},
    ):
        for layout in (
            {"documents": (ready, stale)},
            {"records": (ready, stale)},
            {"documents": (ready,), "records": (stale,)},
            {"documents": (stale,), "records": (ready,)},
        ):
            resp = _get_coverage(**layout, **query)
            assert resp.status_code == 422, (query, resp.text)
            assert (
                "document:ambiguous_target"
                in resp.json()["detail"]["details"]["integrity_violations"]
            )
        # One surface, or the same payload published twice, is not a conflict.
        for layout in (
            {"documents": (ready,)},
            {"records": (ready,)},
            {"documents": (ready,), "records": (json.loads(json.dumps(ready)),)},
        ):
            resp = _get_coverage(**layout, **query)
            assert (resp.status_code, resp.json()["readiness"]) == (200, "ready")

    # A cell filter still selects between genuinely different surfaces.
    other = json.loads(json.dumps(stale))
    other["surface_id"] = "cov-surface-002"
    resp = _get_coverage(documents=(ready,), records=(other,), readiness="ready")
    assert (resp.status_code, resp.json()["surface_id"]) == (200, "cov-surface-001")


def test_round13_coverage_cells_match_the_declared_h3_resolution(
    sample_coverage_surface_payload: dict[str, Any],
) -> None:
    for resolution, status in ((9, 200), (8, 422)):
        surf = _ready_coverage_surface(sample_coverage_surface_payload)
        surf["h3_resolution"] = resolution
        surf["cells"][0]["h3_index"] = "8928308280fffff"
        _assert_coverage_schema_valid(surf)
        resp = _get_coverage(documents=(surf,), surface_id="cov-surface-001")
        assert resp.status_code == status, resp.text
        if status == 422:
            assert (
                "cells.h3_index:resolution_mismatch"
                in resp.json()["detail"]["details"]["integrity_violations"]
            )


def _coverage_violations(resp: Any) -> list[str]:
    assert resp.status_code == 422, resp.text
    details = resp.json()["detail"]["details"]
    return [
        *details.get("integrity_violations", ()),
        *details.get("version_envelope_violations", ()),
    ]


def _two_cell_surface(base: dict[str, Any], **second_cell: Any) -> dict[str, Any]:
    """A ready surface with 150 records in one cell and a valid zero in another."""
    surf = _ready_coverage_surface(base, keep_optional_ages=True)
    empty = json.loads(json.dumps(surf["cells"][0]))
    empty.update({"state": "empty", "observed_count": 0, "expected_count": 0, **second_cell})
    surf["cells"].append(empty)
    surf["state_breakdown"].update({"complete": 1, "empty": 1})
    surf["search_completeness"].update({"complete": 2})
    return surf


_COVERAGE_CELL_QUERIES = ({}, {"limit": "1"}, {"state": "complete"}, {"state": "empty"})


@pytest.mark.parametrize(
    "second_cell,violation",
    [
        ({}, "cells.cell_id:duplicate"),
        ({"cell_id": "another-name"}, "cells:ambiguous_target"),
        ({"cell_id": "another-name", "h3_index": "8928308280FFFFF"}, "cells:ambiguous_target"),
        ({"cell_id": "another-name", "admin_code": None}, "cells:ambiguous_target"),
    ],
)
def test_round14_coverage_never_answers_one_cell_two_ways(
    sample_coverage_surface_payload: dict[str, Any], second_cell: dict[str, Any], violation: str
) -> None:
    """The whole surface is checked before a filter, the order or a page hides a conflict."""
    surf = _two_cell_surface(sample_coverage_surface_payload, **second_cell)
    reversed_surf = json.loads(json.dumps(surf))
    reversed_surf["cells"].reverse()
    _assert_coverage_schema_valid(surf, reversed_surf)
    for payload in (surf, reversed_surf):
        for query in _COVERAGE_CELL_QUERIES:
            for lookup in ({"surface_id": "cov-surface-001"}, {}):
                resp = _get_coverage(documents=(payload,), **query, **lookup)
                assert violation in _coverage_violations(resp)


@pytest.mark.parametrize(
    "second_cell",
    [
        {"cell_id": "89283082803ffff", "h3_index": "89283082803ffff"},
        # One H3 cell may be published per entity and per period.
        {"cell_id": "store-2", "entity_type": "store", "entity_id": "store-2"},
        {"cell_id": "next-day", "business_date": "2026-08-02"},
        {
            "cell_id": "window",
            "time_window": {
                "window_start": "2026-08-01T00:00:00Z",
                "window_end": "2026-08-02T00:00:00Z",
            },
        },
    ],
)
def test_round14_coverage_keeps_genuinely_different_cells(
    sample_coverage_surface_payload: dict[str, Any], second_cell: dict[str, Any]
) -> None:
    surf = _two_cell_surface(sample_coverage_surface_payload, **second_cell)
    _assert_coverage_schema_valid(surf)
    for query, counts in (
        ({}, [150, 0]),
        ({"limit": "1"}, [150]),
        ({"state": "complete"}, [150]),
        ({"state": "empty"}, [0]),
    ):
        resp = _get_coverage(documents=(surf,), surface_id="cov-surface-001", **query)
        assert resp.status_code == 200, resp.text
        assert [cell["observed_count"] for cell in resp.json()["cells"]] == counts


def test_round14_coverage_h3_filter_ignores_letter_case(
    sample_coverage_surface_payload: dict[str, Any],
) -> None:
    surf = _ready_coverage_surface(sample_coverage_surface_payload)
    for published in ("8928308280fffff", "8928308280FFFFF"):
        surf["cells"][0]["h3_index"] = published
        for requested in ("8928308280fffff", "8928308280FFFFF"):
            resp = _get_coverage(documents=(surf,), h3_index=requested)
            assert (resp.status_code, resp.json()["readiness"]) == (200, "ready")
        assert _get_coverage(documents=(surf,), h3_index="89283082803ffff").status_code == 404


@pytest.mark.parametrize(
    "path,value,violation",
    [
        (("scope_principal_id",), "", "scope_principal_id:minLength"),
        (("scope_principal_id",), "  ", "scope_principal_id:minLength"),
        (("scope_principal_id",), None, "scope_principal_id:type"),
        (("scope_principal_id",), ..., "scope_principal_id:required"),
        (("surface_id",), "!bogus!", "surface_id:pattern"),
        (("domain",), "", "domain:minLength"),
        (("spatial_grain",), "bogus", "spatial_grain:enum"),
        (("temporal_grain",), "bogus", "temporal_grain:enum"),
        (("store_timezone",), ..., "store_timezone:required"),
        (("readiness_reasons",), [], "readiness_reasons:minItems"),
        (("readiness_reasons", 0, "code"), "STALE_BEYOND_SLA", "readiness_reasons.code:enum"),
        (("readiness_reasons", 0, "severity"), "Blocking", "readiness_reasons.severity:enum"),
        (("cells", 0, "cell_id"), "", "cells.cell_id:minLength"),
        (("state_breakdown", "complete"), -1, "state_breakdown.complete:minimum"),
        (("state_breakdown", "unknown"), ..., "state_breakdown.unknown:required"),
        (("search_completeness", "complete"), None, "search_completeness.complete:type"),
    ],
)
def test_round14_coverage_identity_scope_and_summaries_follow_the_pinned_schema(
    sample_coverage_surface_payload: dict[str, Any],
    path: tuple[Any, ...],
    value: Any,
    violation: str,
) -> None:
    surf = _ready_coverage_surface(sample_coverage_surface_payload, keep_optional_ages=True)
    _assert_coverage_schema_valid(surf)
    assert _get_coverage(documents=(surf,)).status_code == 200
    target: Any = surf
    for key in path[:-1]:
        target = target[key]
    if value is ...:
        del target[path[-1]]
    else:
        target[path[-1]] = value
    assert violation in _coverage_violations(_get_coverage(documents=(surf,)))


def _without_newest(base: dict[str, Any]) -> dict[str, Any]:
    surf = _ready_coverage_surface(base)
    surf["freshness"].pop("newest_knowledge_as_of")
    return surf


@pytest.mark.parametrize("severity", ["degrading", "blocking", "informational"])
@pytest.mark.parametrize("places", [("cell", "surface"), ("cell",), ("surface",)])
def test_round14_declared_staleness_is_never_served_as_ready_or_fresh(
    sample_coverage_surface_payload: dict[str, Any], severity: str, places: tuple[str, ...]
) -> None:
    """An explicit stale reason counts even when no timestamp is left to prove it."""
    reason = {
        "code": "stale_beyond_sla",
        "severity": severity,
        "affected_cell_count": 1,
        "detail": "expired",
    }
    surf = _without_newest(sample_coverage_surface_payload)
    if "cell" in places:
        surf["cells"][0]["reasons"] = [reason]
    if "surface" in places:
        surf["readiness_reasons"] = [reason]
    _assert_coverage_schema_valid(surf)
    violations = _coverage_violations(_get_coverage(documents=(surf,)))
    assert "readiness:exceeds_sla" in violations
    if "cell" in places:
        assert "cells.readiness:contradicts_declared_reason" in violations
    assert "freshness.state:contradicts_stale_cells" in violations
    assert "freshness.stale_cell_count:understates_stale_cells" in violations

    # Lowering the readiness alone does not make the evidence fresh.
    surf["readiness"] = surf["cells"][0]["readiness"] = "usable_with_gaps"
    violations = _coverage_violations(_get_coverage(documents=(surf,)))
    assert "freshness.state:contradicts_stale_cells" in violations

    # Nor may the summary admit staleness while the only cell still reads as fresh.
    surf["freshness"].update({"state": "stale", "stale_cell_count": 1})
    violations = _coverage_violations(_get_coverage(documents=(surf,)))
    assert (
        "cells.readiness:contradicts_declared_reason" in violations
        if "cell" in places
        else "freshness.stale_cell_count:unattributed_stale_cells" in violations
    )

    # Labelled as stale throughout, the same gap stays displayable.
    surf["cells"][0]["freshness_state"] = "stale"
    _assert_coverage_schema_valid(surf)
    shown = _get_coverage(documents=(surf,))
    assert shown.status_code == 200, shown.text
    assert (shown.json()["readiness"], shown.json()["freshness"]["state"]) == (
        "usable_with_gaps",
        "stale",
    )


@pytest.mark.parametrize("place", ["cell", "surface"])
def test_round14_degraded_or_undated_evidence_is_never_served_as_ready(
    sample_coverage_surface_payload: dict[str, Any], place: str
) -> None:
    reason = {"code": "quarantined_partition", "severity": "degrading", "detail": "quarantined"}
    degraded = _without_newest(sample_coverage_surface_payload)
    undated = _without_newest(sample_coverage_surface_payload)
    if place == "cell":
        degraded["cells"][0]["reasons"] = [reason]
        undated["cells"][0]["freshness_state"] = "unknown"
        expected = ("cells.readiness:contradicts_declared_reason", "cells.freshness_state:unknown_when_ready")
    else:
        degraded["readiness_reasons"] = [reason]
        undated["freshness"]["state"] = "unknown"
        expected = ("readiness:contradicts_degrading_reason", "freshness.state:unknown_when_ready")
    _assert_coverage_schema_valid(degraded, undated)
    for surf, violation in zip((degraded, undated), expected, strict=True):
        assert violation in _coverage_violations(_get_coverage(documents=(surf,)))
        surf["readiness"] = surf["cells"][0]["readiness"] = "usable_with_gaps"
        shown = _get_coverage(documents=(surf,))
        assert (shown.status_code, shown.json()["readiness"]) == (200, "usable_with_gaps")


def test_round14_quarantined_complete_cell_is_shown_as_blocked_never_ready(
    sample_coverage_surface_payload: dict[str, Any],
) -> None:
    """Quarantine withdraws readiness; it does not rewrite what was observed."""
    surf = _ready_coverage_surface(sample_coverage_surface_payload, keep_optional_ages=True)
    surf["cells"][0]["quarantine_reason"] = "authorization revoked"
    _assert_coverage_schema_valid(surf)
    violations = _coverage_violations(_get_coverage(documents=(surf,)))
    assert violations == ["cells.quarantine_reason:quarantined_when_ready"]

    surf["readiness"] = surf["cells"][0]["readiness"] = "blocked"
    surf["readiness_reasons"] = surf["cells"][0]["reasons"] = [
        {"code": "quarantined_partition", "severity": "blocking", "detail": "quarantined"}
    ]
    _assert_coverage_schema_valid(surf)
    shown = _get_coverage(documents=(surf,))
    assert shown.status_code == 200, shown.text
    (cell,) = shown.json()["cells"]
    assert (cell["readiness"], cell["quarantine_reason"]) == ("blocked", "authorization revoked")


# ---------------------------------------------------------------------------
# Round 15: the declared spatial unit and every declared verdict are honoured
# ---------------------------------------------------------------------------


def _point(longitude: float, **extra: Any) -> dict[str, Any]:
    return {
        "geometry_type": "POINT",
        "coordinates": [longitude, 25.03],
        "srid": 4326,
        **extra,
    }


_OTHER_H3 = "89283082803ffff"


@pytest.mark.parametrize(
    "grain,first,second",
    [
        # Auxiliary H3 indexes must not split one administrative area.
        ("admin_code", {}, {"h3_index": _OTHER_H3}),
        ("admin_code", {}, {"h3_index": None}),
        ("admin_code", {"query_geometry": _point(121.56)}, {"query_geometry": _point(121.57)}),
        # Nor may an auxiliary admin code split one H3 cell or one geometry.
        ("h3_cell", {}, {"admin_code": "63000020"}),
        (
            "geometry",
            {"query_geometry": _point(121.0)},
            {"query_geometry": _point(121), "admin_code": "63000020", "h3_index": _OTHER_H3},
        ),
        (
            "entity",
            {"entity_type": "store", "entity_id": "store-1"},
            {"entity_type": "store", "entity_id": "store-1", "h3_index": _OTHER_H3},
        ),
        ("global", {}, {"h3_index": _OTHER_H3, "admin_code": "63000020"}),
        # The declared unit is missing and nothing else tells the two apart.
        ("geometry", {}, {}),
    ],
)
def test_round15_coverage_conflict_follows_the_declared_spatial_grain(
    sample_coverage_surface_payload: dict[str, Any],
    grain: str,
    first: dict[str, Any],
    second: dict[str, Any],
) -> None:
    surf = _two_cell_surface(sample_coverage_surface_payload, cell_id="area-1", **second)
    surf["spatial_grain"] = grain
    surf["cells"][0].update({"cell_id": "area-0", **first})
    _assert_coverage_schema_valid(surf)
    for _ in range(2):
        for query in _COVERAGE_CELL_QUERIES:
            resp = _get_coverage(documents=(surf,), surface_id="cov-surface-001", **query)
            assert "cells:ambiguous_target" in _coverage_violations(resp)
        surf["cells"].reverse()


@pytest.mark.parametrize(
    "grain,first,second",
    [
        (
            "geometry",
            {"h3_index": None, "query_geometry": _point(121.56)},
            {"h3_index": None, "query_geometry": _point(121.561)},
        ),
        ("geometry", {"query_geometry": _point(121.56)}, {"query_geometry": _point(121.561)}),
        ("admin_code", {}, {"admin_code": "63000020"}),
        ("h3_cell", {}, {"h3_index": _OTHER_H3}),
        (
            "entity",
            {"entity_type": "store", "entity_id": "store-1"},
            {"entity_type": "store", "entity_id": "store-2"},
        ),
        ("global", {}, {"business_date": "2026-08-02"}),
    ],
)
def test_round15_coverage_keeps_distinct_places_in_the_declared_spatial_grain(
    sample_coverage_surface_payload: dict[str, Any],
    grain: str,
    first: dict[str, Any],
    second: dict[str, Any],
) -> None:
    surf = _two_cell_surface(sample_coverage_surface_payload, cell_id="area-1", **second)
    surf["spatial_grain"] = grain
    surf["cells"][0].update({"cell_id": "area-0", **first})
    _assert_coverage_schema_valid(surf)
    resp = _get_coverage(documents=(surf,), surface_id="cov-surface-001")
    assert resp.status_code == 200, resp.text
    assert [cell["observed_count"] for cell in resp.json()["cells"]] == [150, 0]


def _reason(code: str, severity: str = "informational") -> dict[str, Any]:
    return {"code": code, "severity": severity, "affected_cell_count": 1, "detail": "declared"}


@pytest.mark.parametrize("severity", ["informational", "degrading", "blocking"])
@pytest.mark.parametrize("places", [("cell", "surface"), ("cell",), ("surface",)])
@pytest.mark.parametrize(
    "code", ["quarantined_partition", "freshness_unknown", "source_error", "no_coverage_evidence"]
)
def test_round15_a_declared_defect_is_never_served_as_ready(
    sample_coverage_surface_payload: dict[str, Any],
    code: str,
    places: tuple[str, ...],
    severity: str,
) -> None:
    surf = _without_newest(sample_coverage_surface_payload)
    expected = set()
    if "cell" in places:
        surf["cells"][0]["reasons"] = [_reason(code, severity)]
        expected.add("cells.readiness:contradicts_declared_reason")
    if "surface" in places:
        surf["readiness_reasons"] = [_reason(code, severity)]
        expected.add("readiness:contradicts_reason_code")
    _assert_coverage_schema_valid(surf)
    assert expected <= set(_coverage_violations(_get_coverage(documents=(surf,))))

    # A gap surface may not leave its only cell looking usable either.
    surf["readiness"] = "usable_with_gaps"
    _coverage_violations(_get_coverage(documents=(surf,)))

    # Labelled for what it is, the same gap stays displayable.
    surf["readiness"] = surf["cells"][0]["readiness"] = "blocked"
    if code == "freshness_unknown":
        surf["cells"][0]["freshness_state"] = surf["freshness"]["state"] = "unknown"
        surf["freshness"]["unknown_cell_count"] = 1
    _assert_coverage_schema_valid(surf)
    shown = _get_coverage(documents=(surf,))
    assert shown.status_code == 200, shown.text
    assert shown.json()["readiness"] == shown.json()["cells"][0]["readiness"] == "blocked"


def test_round15_unknown_cell_count_contradicts_ready(
    sample_coverage_surface_payload: dict[str, Any],
) -> None:
    surf = _without_newest(sample_coverage_surface_payload)
    surf["freshness"]["unknown_cell_count"] = 1
    _assert_coverage_schema_valid(surf)
    violations = _coverage_violations(_get_coverage(documents=(surf,)))
    assert "freshness.unknown_cell_count:nonzero_when_ready" in violations
    # Every cell is published, so the undated one must be recognisable.
    surf["readiness"] = surf["cells"][0]["readiness"] = "usable_with_gaps"
    violations = _coverage_violations(_get_coverage(documents=(surf,)))
    assert violations == ["freshness.unknown_cell_count:unattributed_unknown_cells"]
    surf["cells"][0]["freshness_state"] = "unknown"
    assert _get_coverage(documents=(surf,)).status_code == 200


def test_round15_one_quarantined_cell_does_not_hide_the_usable_one(
    sample_coverage_surface_payload: dict[str, Any],
) -> None:
    surf = _two_cell_surface(
        sample_coverage_surface_payload, cell_id=_OTHER_H3, h3_index=_OTHER_H3
    )
    surf["readiness"] = "usable_with_gaps"
    surf["readiness_reasons"] = [_reason("quarantined_partition")]
    violations = _coverage_violations(_get_coverage(documents=(surf,)))
    assert violations == ["cells.readiness:unattributed_quarantined_cells"]

    surf["cells"][1].update(
        {"readiness": "blocked", "reasons": [_reason("quarantined_partition")]}
    )
    _assert_coverage_schema_valid(surf)
    shown = _get_coverage(documents=(surf,))
    assert shown.status_code == 200, shown.text
    assert [cell["readiness"] for cell in shown.json()["cells"]] == ["ready", "blocked"]


@pytest.mark.parametrize("code", ["complete_coverage", "valid_zero_evidence", "point_in_time_withheld"])
def test_round15_reasons_that_explain_ready_stay_ready(
    sample_coverage_surface_payload: dict[str, Any], code: str
) -> None:
    surf = _without_newest(sample_coverage_surface_payload)
    surf["readiness_reasons"] = surf["cells"][0]["reasons"] = [_reason(code)]
    _assert_coverage_schema_valid(surf)
    resp = _get_coverage(documents=(surf,))
    assert (resp.status_code, resp.json()["readiness"]) == (200, "ready")


@pytest.mark.parametrize(
    "reason_code,gap_kind,contradicts",
    [
        ("quarantined_partition", "quarantined", True),
        ("stale_beyond_sla", "stale", True),
        ("freshness_unknown", "partial", True),
        # A gap the producer says does not block, about evidence that still stands.
        ("partial_partition_coverage", "partial", False),
    ],
)
def test_round15_non_blocking_gap_that_invalidates_evidence_contradicts_ready(
    sample_coverage_surface_payload: dict[str, Any],
    sample_data_gap_payload: dict[str, Any],
    reason_code: str,
    gap_kind: str,
    contradicts: bool,
) -> None:
    surf = _without_newest(sample_coverage_surface_payload)
    gap = json.loads(json.dumps(sample_data_gap_payload["gaps"][0]))
    gap.update(
        {
            "reason_code": reason_code,
            "gap_kind": gap_kind,
            "blocking": False,
            "surface_id": "cov-surface-001",
            "cell_id": surf["cells"][0]["cell_id"],
            "remediation": "manual_review",
        }
    )
    surf["blockers"] = [gap]
    _assert_coverage_schema_valid(surf)
    resp = _get_coverage(documents=(surf,))
    if contradicts:
        violations = _declared_violations(resp, reason_code)
        assert set(violations) - {"readiness:exceeds_sla"} == {
            "readiness:contradicts_declared_gap",
            "cells.readiness:contradicts_declared_gap",
        }
        surf["readiness"] = "blocked"
        _block_for(surf, reason_code)
        resp = _get_coverage(documents=(surf,))
    assert resp.status_code == 200, resp.text


# ---------------------------------------------------------------------------
# Round 16: gaps bind the proof they name; periods follow the temporal grain
# ---------------------------------------------------------------------------


def _invalidating_gap(base: dict[str, Any], code: str, kind: str, **scope: Any) -> dict[str, Any]:
    gap = {
        **json.loads(json.dumps(base["gaps"][0])),
        "reason_code": code,
        "gap_kind": kind,
        "blocking": True,
        "surface_id": "cov-surface-001",
        "dataset_id": "ds-geo-1",
        "domain": "GEOGRAPHY",
        "remediation": "manual_review",
        **scope,
    }
    if scope.get("cell_id", ...) is ...:
        gap.pop("cell_id", None)
    return gap


@pytest.mark.parametrize(
    "code,kind",
    [
        ("quarantined_partition", "quarantined"),
        ("stale_beyond_sla", "stale"),
        ("freshness_unknown", "partial"),
    ],
)
@pytest.mark.parametrize("blocking", [True, False])
def test_round16_gap_withdraws_the_coverage_proof_it_names(
    sample_coverage_surface_payload: dict[str, Any],
    sample_data_gap_payload: dict[str, Any],
    code: str,
    kind: str,
    blocking: bool,
) -> None:
    def gap(**scope: Any) -> dict[str, Any]:
        return _invalidating_gap(sample_data_gap_payload, code, kind, blocking=blocking, **scope)

    surf = _without_newest(sample_coverage_surface_payload)
    surf["readiness"] = "usable_with_gaps"
    surf["cells"][0]["coverage_ids"] = ["coverage-1"]
    other = json.loads(json.dumps(surf["cells"][0]))
    other.update({"cell_id": _OTHER_H3, "h3_index": _OTHER_H3, "coverage_ids": ["coverage-2"]})

    for scope in (
        {"cell_id": surf["cells"][0]["cell_id"]},
        {"coverage_ids": ["coverage-1"]},
        {"coverage_ids": ["coverage-9", "coverage-1"]},
        {"cell_id": surf["cells"][0]["cell_id"], "coverage_ids": ["coverage-1"]},
        # Named by nothing at all, it can only be about the one cell published.
        {},
    ):
        surf["blockers"] = [gap(**scope)]
        surf["cells"] = surf["cells"][:1]
        surf["state_breakdown"]["complete"] = 1
        surf["cells"][0].update({"readiness": "ready", "freshness_state": "fresh"})
        surf["freshness"].update({"state": "fresh", "stale_cell_count": 0, "unknown_cell_count": 0})
        _assert_coverage_schema_valid(surf)
        for query in ({}, {"readiness": "ready"}, {"limit": "1"}):
            resp = _get_coverage(documents=(surf,), surface_id="cov-surface-001", **query)
            assert _declared_violations(resp, code) == [
                f"cells.readiness:{'contradicts' if scope else 'unattributed'}_declared_gap"
            ]

        # The blocked cell stays visible beside one the gap does not concern.
        _block_for(surf, code)
        surf["cells"].append(json.loads(json.dumps(other)))
        surf["state_breakdown"]["complete"] = 2
        _assert_coverage_schema_valid(surf)
        shown = _get_coverage(documents=(surf,), surface_id="cov-surface-001")
        assert shown.status_code == 200, shown.text
        assert [cell["readiness"] for cell in shown.json()["cells"]] == ["blocked", "ready"]

    # A gap about another proof or another cell leaves this one usable.
    surf["cells"] = surf["cells"][:1]
    surf["state_breakdown"]["complete"] = 1
    surf["cells"][0].update({"readiness": "ready", "freshness_state": "fresh"})
    surf["freshness"].update({"state": "fresh", "stale_cell_count": 0, "unknown_cell_count": 0})
    for scope in ({"coverage_ids": ["coverage-9"]}, {"cell_id": _OTHER_H3}):
        surf["blockers"] = [gap(**scope)]
        _assert_coverage_schema_valid(surf)
        resp = _get_coverage(documents=(surf,), surface_id="cov-surface-001", readiness="ready")
        assert resp.status_code == 200, resp.text


def _window(start: str, end: str) -> dict[str, Any]:
    return {"time_window": {"window_start": start, "window_end": end}}


_AUG_13 = {"business_date": "2026-08-13"}
_AUG_13_WINDOW = _window("2026-08-13T00:00:00+08:00", "2026-08-14T00:00:00+08:00")


def _admin_surface(
    base: dict[str, Any], grain: str, first: dict[str, Any], second: dict[str, Any]
) -> dict[str, Any]:
    surf = _two_cell_surface(base, cell_id="area-1", h3_index=_OTHER_H3, **second)
    surf.update({"spatial_grain": "admin_code", "temporal_grain": grain})
    surf["cells"][0].update({"cell_id": "area-0", **first})
    _assert_coverage_schema_valid(surf)
    return surf


@pytest.mark.parametrize(
    "grain,first,second",
    [
        ("business_date", {**_AUG_13, **_AUG_13_WINDOW}, _AUG_13),
        ("business_date", _AUG_13_WINDOW, _AUG_13),
        # The same instants written in UTC.
        ("business_date", _window("2026-08-12T16:00:00Z", "2026-08-13T16:00:00Z"), _AUG_13),
        ("day", _AUG_13_WINDOW, _AUG_13),
        ("window", _AUG_13_WINDOW, _AUG_13),
        ("window", {**_AUG_13, **_AUG_13_WINDOW}, _AUG_13_WINDOW),
        ("week", _AUG_13, _window("2026-08-10T00:00:00+08:00", "2026-08-17T00:00:00+08:00")),
        ("month", _AUG_13, _window("2026-08-01T00:00:00+08:00", "2026-09-01T00:00:00+08:00")),
        # No temporal unit is declared, so a date cannot tell two answers apart.
        ("none", _AUG_13, {"business_date": "2026-08-12"}),
    ],
)
def test_round16_coverage_conflict_follows_the_declared_temporal_grain(
    sample_coverage_surface_payload: dict[str, Any],
    grain: str,
    first: dict[str, Any],
    second: dict[str, Any],
) -> None:
    surf = _admin_surface(sample_coverage_surface_payload, grain, first, second)
    for _ in range(2):
        for query in (*_COVERAGE_CELL_QUERIES, {"limit": "1", "business_date": "2026-08-13"}):
            resp = _get_coverage(documents=(surf,), surface_id="cov-surface-001", **query)
            assert "cells:ambiguous_target" in _coverage_violations(resp)
        surf["cells"].reverse()


@pytest.mark.parametrize(
    "grain,first,second",
    [
        ("business_date", {**_AUG_13, **_AUG_13_WINDOW}, {"business_date": "2026-08-12"}),
        (
            "business_date",
            _AUG_13_WINDOW,
            _window("2026-08-12T00:00:00+08:00", "2026-08-13T00:00:00+08:00"),
        ),
        (
            "window",
            {**_AUG_13, **_window("2026-08-13T00:00:00+08:00", "2026-08-13T12:00:00+08:00")},
            {**_AUG_13, **_window("2026-08-13T12:00:00+08:00", "2026-08-14T00:00:00+08:00")},
        ),
        ("week", {"business_date": "2026-08-10"}, {"business_date": "2026-08-17"}),
        ("month", {"business_date": "2026-08-01"}, {"business_date": "2026-07-01"}),
    ],
)
def test_round16_coverage_keeps_distinct_periods_in_the_declared_temporal_grain(
    sample_coverage_surface_payload: dict[str, Any],
    grain: str,
    first: dict[str, Any],
    second: dict[str, Any],
) -> None:
    surf = _admin_surface(sample_coverage_surface_payload, grain, first, second)
    resp = _get_coverage(documents=(surf,), surface_id="cov-surface-001")
    assert resp.status_code == 200, resp.text
    assert [cell["observed_count"] for cell in resp.json()["cells"]] == [150, 0]
    if "business_date" in first and first["business_date"] != second.get("business_date"):
        dated = _get_coverage(
            documents=(surf,), surface_id="cov-surface-001", business_date=first["business_date"]
        )
        assert [cell["observed_count"] for cell in dated.json()["cells"]] == [150]


def test_round16_coverage_periods_need_a_real_store_timezone(
    sample_coverage_surface_payload: dict[str, Any],
) -> None:
    surf = _ready_coverage_surface(sample_coverage_surface_payload)
    surf["store_timezone"] = "Mars/Olympus"
    assert "store_timezone:unknown" in _coverage_violations(_get_coverage(documents=(surf,)))

    # A period outside the representable calendar is refused, not a server error.
    surf = _ready_coverage_surface(sample_coverage_surface_payload)
    surf["temporal_grain"] = "window"
    surf["cells"][0]["business_date"] = "9999-12-31"
    assert "cells.time_window:range" in _coverage_violations(_get_coverage(documents=(surf,)))


# ---------------------------------------------------------------------------
# Round 17: every way a producer names withdrawn evidence binds the cells on it
# ---------------------------------------------------------------------------


def _scoped_surface(base: dict[str, Any], **cell: Any) -> dict[str, Any]:
    """One ready cell publishing everything by which a gap may name it."""
    surf = _without_newest(base)
    surf.update({"readiness": "usable_with_gaps", "temporal_grain": "business_date"})
    surf["cells"][0].update(
        {
            "coverage_ids": ["proof-1"],
            "search_execution_ids": ["search-1"],
            "entity_type": "store",
            "entity_id": "store-101",
            **_AUG_13,
            **cell,
        }
    )
    return surf


def _read_ready(surf: dict[str, Any], **query: str) -> Any:
    _assert_coverage_schema_valid(surf)
    return _get_coverage(
        documents=(surf,), surface_id="cov-surface-001", readiness="ready", limit="1", **query
    )


@pytest.mark.parametrize(
    "code,kind", [("quarantined_partition", "quarantined"), ("stale_beyond_sla", "stale")]
)
@pytest.mark.parametrize(
    "named,other",
    [
        ({"search_execution_ids": ["search-1"]}, {"search_execution_ids": ["search-2"]}),
        ({"coverage_ids": ["proof-1"]}, {"coverage_ids": ["proof-2"]}),
        (
            {"entity_type": "store", "entity_id": "store-101"},
            {"entity_type": "store", "entity_id": "store-202"},
        ),
        (_AUG_13, {"business_date": "2026-08-12"}),
        (_AUG_13_WINDOW, _window("2026-08-12T00:00:00+08:00", "2026-08-13T00:00:00+08:00")),
        (
            {"query_geometry": {"geometry_type": "H3_CELL", "h3_index": "8928308280fffff"}},
            {"query_geometry": {"geometry_type": "H3_CELL", "h3_index": "89283082803ffff"}},
        ),
        (
            {"query_geometry": {"geometry_type": "ADMIN_CODE", "admin_code": "63000010"}},
            {"query_geometry": {"geometry_type": "ADMIN_CODE", "admin_code": "65000010"}},
        ),
        # The evidence it names decides, even when the rest of the scope is broader.
        (
            {"search_execution_ids": ["search-1"], **_AUG_13},
            {"search_execution_ids": ["search-2"], **_AUG_13},
        ),
    ],
)
def test_round17_gap_withdraws_the_cells_in_every_scope_it_can_name(
    sample_coverage_surface_payload: dict[str, Any],
    sample_data_gap_payload: dict[str, Any],
    code: str,
    kind: str,
    named: dict[str, Any],
    other: dict[str, Any],
) -> None:
    surf = _scoped_surface(sample_coverage_surface_payload)
    surf["blockers"] = [_invalidating_gap(sample_data_gap_payload, code, kind, **named)]
    violations = _declared_violations(_read_ready(surf), code)
    assert len(violations) == 1
    assert violations[0] in (
        "cells.readiness:contradicts_declared_gap",
        "cells.readiness:unattributed_declared_gap",
    )

    # Blocked, the withdrawn cell stays on display.
    usable = json.loads(json.dumps(surf))
    _block_for(surf, code)
    shown = _get_coverage(documents=(surf,), surface_id="cov-surface-001")
    assert (shown.status_code, shown.json()["cells"][0]["readiness"]) == (200, "blocked")

    # A gap about anything else leaves the cell usable.
    surf = usable
    surf["blockers"] = [_invalidating_gap(sample_data_gap_payload, code, kind, **other)]
    ok = _read_ready(surf)
    assert ok.status_code == 200, ok.text
    assert ok.json()["cells"][0]["observed_count"] == 150


def test_round17_unlinkable_gap_needs_some_cell_to_be_withdrawn(
    sample_coverage_surface_payload: dict[str, Any], sample_data_gap_payload: dict[str, Any]
) -> None:
    """A cell that does not say which search it rests on cannot rule the gap out."""
    surf = _scoped_surface(sample_coverage_surface_payload)
    del surf["cells"][0]["search_execution_ids"]
    surf["blockers"] = [
        _invalidating_gap(
            sample_data_gap_payload,
            "quarantined_partition",
            "quarantined",
            search_execution_ids=["search-1"],
        )
    ]
    assert _coverage_violations(_read_ready(surf)) == ["cells.readiness:unattributed_declared_gap"]
    blocked = json.loads(json.dumps(surf["cells"][0]))
    blocked.update(
        {"cell_id": _OTHER_H3, "h3_index": _OTHER_H3, "entity_id": "store-2", "readiness": "blocked"}
    )
    surf["cells"].append(blocked)
    surf["state_breakdown"]["complete"] = 2
    assert _read_ready(surf).status_code == 200


def _two_proof_surface(base: dict[str, Any]) -> dict[str, Any]:
    """A ready cell on proof-1 beside a blocked one on proof-2."""
    surf = _two_cell_surface(
        base, cell_id=_OTHER_H3, h3_index=_OTHER_H3, coverage_ids=["proof-2"], readiness="blocked"
    )
    surf["readiness"] = "usable_with_gaps"
    surf["cells"][0]["coverage_ids"] = ["proof-1"]
    return surf


@pytest.mark.parametrize("severity", ["blocking", "degrading", "informational"])
@pytest.mark.parametrize("via", ["coverage_ids", "gap_ids", "other_cell"])
def test_round17_reason_withdraws_the_proof_it_names_not_a_number_of_cells(
    sample_coverage_surface_payload: dict[str, Any],
    sample_data_gap_payload: dict[str, Any],
    severity: str,
    via: str,
) -> None:
    def surface(proof: str) -> dict[str, Any]:
        surf = _two_proof_surface(sample_coverage_surface_payload)
        reason = _reason("quarantined_partition", severity)
        if via == "gap_ids":
            # The gap itself does not invalidate evidence; the reason citing it does.
            surf["blockers"] = [
                _invalidating_gap(
                    sample_data_gap_payload,
                    "partial_partition_coverage",
                    "partial",
                    gap_id="gap-cited",
                    blocking=False,
                    coverage_ids=[proof],
                )
            ]
            reason["gap_ids"] = ["gap-cited"]
        else:
            reason["coverage_ids"] = [proof]
        if via == "other_cell":
            surf["cells"][1]["reasons"] = [reason]
        else:
            surf["readiness_reasons"] = [reason]
        return surf

    # The other cell being blocked does not account for proof-1.
    for reverse in (False, True):
        surf = surface("proof-1")
        if reverse:
            surf["cells"].reverse()
        assert _coverage_violations(_read_ready(surf)) == [
            "cells.readiness:contradicts_declared_reason"
        ]
    ok = _read_ready(surface("proof-2"))
    assert ok.status_code == 200, ok.text
    assert [cell["observed_count"] for cell in ok.json()["cells"]] == [150]


@pytest.mark.parametrize(
    "code,state", [("stale_beyond_sla", "stale"), ("freshness_unknown", "unknown")]
)
def test_round17_freshness_reason_binds_the_proof_it_names(
    sample_coverage_surface_payload: dict[str, Any], code: str, state: str
) -> None:
    for proof, status in (("proof-1", 422), ("proof-2", 200)):
        surf = _two_proof_surface(sample_coverage_surface_payload)
        surf["cells"][1]["freshness_state"] = state
        surf["freshness"].update({"state": state, f"{state}_cell_count": 1})
        surf["readiness_reasons"] = [{**_reason(code), "coverage_ids": [proof]}]
        resp = _read_ready(surf)
        assert resp.status_code == status, resp.text
        if status == 422:
            violations = set(_coverage_violations(resp)) - _SUMMARY_DENIES_STALE_CELLS
            assert violations == {"cells.readiness:contradicts_declared_reason"}


@pytest.mark.parametrize("nested", [False, True])
@pytest.mark.parametrize("resolution,status", [(9, 200), (8, 422)])
def test_round17_h3_index_is_checked_and_queried_wherever_the_cell_publishes_it(
    sample_coverage_surface_payload: dict[str, Any], nested: bool, resolution: int, status: int
) -> None:
    surf = _ready_coverage_surface(sample_coverage_surface_payload)
    surf["h3_resolution"] = resolution
    cell = surf["cells"][0]
    cell["cell_id"] = "area-0"
    if nested:
        cell["query_geometry"] = {"geometry_type": "H3_CELL", "h3_index": cell.pop("h3_index")}
    for query in ({}, {"h3_index": "8928308280fffff"}, {"h3_index": "8928308280FFFFF"}):
        resp = _read_ready(surf, **query)
        assert resp.status_code == status, resp.text
        if status == 422:
            assert _coverage_violations(resp) == ["cells.h3_index:resolution_mismatch"]
        else:
            assert resp.json()["cells"][0]["observed_count"] == 150
    if status == 200:
        assert _read_ready(surf, h3_index=_OTHER_H3).status_code == 404


@pytest.mark.parametrize(
    "geometry,violation",
    [
        ({"geometry_type": "H3_CELL", "h3_index": "8928308280FFFFF"}, None),
        # A query envelope may be a wider cell or region around the reported one.
        ({"geometry_type": "H3_CELL", "h3_index": "8828308281fffff"}, None),
        ({"geometry_type": "ADMIN_CODE", "admin_code": "63000"}, None),
        (
            {"geometry_type": "H3_CELL", "h3_index": "89283082803ffff"},
            "cells.query_geometry.h3_index:mismatch",
        ),
        (
            {"geometry_type": "H3_CELL", "h3_index": "ffffffffffffff0"},
            "cells.h3_index:invalid_cell",
        ),
        (
            {"geometry_type": "ADMIN_CODE", "admin_code": "65000010"},
            "cells.query_geometry.admin_code:mismatch",
        ),
    ],
)
def test_round17_cell_cannot_name_two_places(
    sample_coverage_surface_payload: dict[str, Any], geometry: dict[str, Any], violation: str | None
) -> None:
    surf = _ready_coverage_surface(sample_coverage_surface_payload)
    surf["h3_resolution"] = 9
    surf["cells"][0]["query_geometry"] = geometry
    resp = _read_ready(surf)
    if violation is None:
        assert resp.status_code == 200, resp.text
    else:
        assert violation in _coverage_violations(resp)


_JULY = _window("2026-07-01T00:00:00+08:00", "2026-08-01T00:00:00+08:00")
# A month that rolls over the calendar boundary.
_ROLLING = _window("2026-07-15T00:00:00+08:00", "2026-08-14T00:00:00+08:00")


@pytest.mark.parametrize("grain", ["business_date", "day", "week", "month", "window", "none"])
def test_round17_cell_date_outside_its_own_window_is_refused(
    sample_coverage_surface_payload: dict[str, Any], grain: str
) -> None:
    surf = _admin_surface(sample_coverage_surface_payload, grain, {**_AUG_13, **_JULY}, _AUG_13)
    for _ in range(2):
        for query in ({}, {"limit": "1"}, {"limit": "1", "business_date": "2026-08-13"}):
            resp = _get_coverage(documents=(surf,), surface_id="cov-surface-001", **query)
            assert "cells.time_window:contradicts_business_date" in _coverage_violations(resp)
        surf["cells"].reverse()


@pytest.mark.parametrize(
    "first,second",
    [
        ({**_AUG_13, **_ROLLING}, _AUG_13),
        ({**_AUG_13, **_ROLLING}, _ROLLING),
    ],
)
def test_round17_one_date_or_one_window_is_one_period(
    sample_coverage_surface_payload: dict[str, Any], first: dict[str, Any], second: dict[str, Any]
) -> None:
    surf = _admin_surface(sample_coverage_surface_payload, "month", first, second)
    for _ in range(2):
        resp = _get_coverage(documents=(surf,), surface_id="cov-surface-001", limit="1")
        assert "cells:ambiguous_target" in _coverage_violations(resp)
        surf["cells"].reverse()

    # The next rolling month, and daily cells sharing one wider window, stay apart.
    for grain, a, b in (
        (
            "month",
            {**_AUG_13, **_ROLLING},
            {
                "business_date": "2026-09-13",
                **_window("2026-08-14T00:00:00+08:00", "2026-09-14T00:00:00+08:00"),
            },
        ),
        ("day", {**_AUG_13, **_ROLLING}, {"business_date": "2026-08-12", **_ROLLING}),
    ):
        apart = _admin_surface(sample_coverage_surface_payload, grain, a, b)
        resp = _get_coverage(documents=(apart,), surface_id="cov-surface-001")
        assert resp.status_code == 200, resp.text


def test_round17_coverage_fields_outside_the_pin_are_refused(
    sample_coverage_surface_payload: dict[str, Any],
) -> None:
    surf = _ready_coverage_surface(sample_coverage_surface_payload)
    surf["cells"][0]["unavailable_reason"] = "SOURCE_WITHHELD"
    resp = _get_coverage(documents=(surf,), surface_id="cov-surface-001")
    assert _coverage_violations(resp) == ["cells.unavailable_reason:additional_property"]


def test_round17_undeclared_source_support_never_reaches_the_evidence_response(
    sample_site_context_payload: dict[str, Any],
) -> None:
    """A verdict outside the canonical summary is refused, not dropped or passed on."""

    def evidence(payload: dict[str, Any]) -> Any:
        transport = InMemoryDataPlatformTransport()
        transport.store_document("emgi.site-market-context.v1", "smc-doc-001", payload)
        app = FastAPI()
        app.include_router(
            create_market_intelligence_router(facade=MarketDataFacade(transport=transport)),
            prefix="/api/v1",
        )
        with TestClient(app) as client:
            return client.get(
                "/api/v1/market-intelligence/evidence/site-taipei-001",
                headers=HEADERS_EXPANSION_ALPHA,
            )

    ok = evidence(sample_site_context_payload)
    assert ok.status_code == 200, ok.text
    assert ok.json()["domains"]["competitor"]["negative_evidence_valid"] is None
    sample_site_context_payload["contexts"][0]["competitor"]["source_support"][
        "negative_evidence_valid"
    ] = True
    assert _coverage_violations(evidence(sample_site_context_payload)) == [
        "competitor.source_support.negative_evidence_valid:additional_property"
    ]


# ---------------------------------------------------------------------------
# Round 18: neither order, spelling nor file layout decides what is refused
# ---------------------------------------------------------------------------


def _cited_gap(base: dict[str, Any], proof: str, **fields: Any) -> dict[str, Any]:
    return _invalidating_gap(
        base,
        "partial_partition_coverage",
        "partial",
        **{"gap_id": "gap-cited", "coverage_ids": [proof], "blocking": False, **fields},
    )


@pytest.mark.parametrize("reverse", [False, True])
def test_round18_one_gap_id_cannot_name_two_proofs(
    sample_coverage_surface_payload: dict[str, Any],
    sample_data_gap_payload: dict[str, Any],
    reverse: bool,
) -> None:
    def read(*gaps: dict[str, Any], cite: bool = True) -> Any:
        surf = _two_proof_surface(sample_coverage_surface_payload)
        surf["blockers"] = list(reversed(gaps)) if reverse else list(gaps)
        if cite:
            surf["readiness_reasons"] = [
                {**_reason("quarantined_partition", "blocking"), "gap_ids": ["gap-cited"]}
            ]
        return _read_ready(surf)

    first, second = (_cited_gap(sample_data_gap_payload, p) for p in ("proof-1", "proof-2"))
    for cite in (True, False):
        assert "blockers:ambiguous_target" in _coverage_violations(read(first, second, cite=cite))
    # Even two versions agreeing on the proof are not one gap.
    reworded = {**second, "detail": "another account of the same gap"}
    assert "blockers:ambiguous_target" in _coverage_violations(read(second, reworded))

    # Repeating one gap adds nothing, and another ID is another gap.
    assert _coverage_violations(read(first, dict(first))) == [
        "cells.readiness:contradicts_declared_reason"
    ]
    other = _cited_gap(sample_data_gap_payload, "proof-1", gap_id="gap-other")
    for gaps in ((second, dict(second)), (second, other)):
        resp = read(*gaps)
        assert resp.status_code == 200, resp.text
        assert [cell["observed_count"] for cell in resp.json()["cells"]] == [150]


@pytest.mark.parametrize(
    "code,kind", [("quarantined_partition", "quarantined"), ("stale_beyond_sla", "stale")]
)
def test_round18_gap_date_outside_its_own_window_is_refused(
    sample_coverage_surface_payload: dict[str, Any],
    sample_data_gap_payload: dict[str, Any],
    code: str,
    kind: str,
) -> None:
    store = {"entity_type": "store", "entity_id": "store-101"}

    def read(grain: str = "business_date", *, cell: dict[str, Any] | None = None, **gap: Any) -> Any:
        surf = _scoped_surface(sample_coverage_surface_payload, **(cell or {}))
        surf["temporal_grain"] = grain
        surf["blockers"] = [_invalidating_gap(sample_data_gap_payload, code, kind, **store, **gap)]
        return _read_ready(surf, business_date="2026-08-13")

    for grain in ("business_date", "day", "week", "month", "window", "none"):
        for window in (_JULY, _window("2026-06-30T16:00:00Z", "2026-07-31T16:00:00Z")):
            assert "blockers.time_window:contradicts_business_date" in _coverage_violations(
                read(grain, **_AUG_13, **window)
            )
    for period in (_AUG_13, {**_AUG_13, **_AUG_13_WINDOW}, _AUG_13_WINDOW):
        assert _declared_violations(read(**period), code) == [
            "cells.readiness:contradicts_declared_gap"
        ]
    assert "blockers.time_window:range" in _coverage_violations(read(business_date="9999-12-31"))

    # Both name the day, so two halves of it do not make two business dates ...
    halves = (
        _window("2026-08-13T00:00:00+08:00", "2026-08-13T12:00:00+08:00"),
        _window("2026-08-13T12:00:00+08:00", "2026-08-14T00:00:00+08:00"),
    )
    half_day = {"cell": halves[0], **_AUG_13, **halves[1]}
    assert _declared_violations(read(**half_day), code) == [
        "cells.readiness:contradicts_declared_gap"
    ]
    # ... unless the surface reports by window. Other periods stay apart.
    ok = [
        read("window", **half_day),
        read(**_JULY),
        read(business_date="2026-07-15", **_JULY),
        read(
            business_date="2026-08-12",
            **_window("2026-08-12T00:00:00+08:00", "2026-08-13T00:00:00+08:00"),
        ),
    ]
    for resp in ok:
        assert resp.status_code == 200, resp.text
        assert resp.json()["cells"][0]["observed_count"] == 150


_BATCH_READS = {
    "sites": ("emgi.site-market-context.v1", "contexts", ("site-a", "site-b")),
    "cells": ("emgi.market-cell-profile.v1", "cells", ("cell-a", "cell-b")),
}


def _batch_document(
    base: dict[str, Any], kind: str, index: int, digest: str, *, place: str
) -> dict[str, Any]:
    """One document publishing the shared rent component with the given digest."""
    _, section, names = _BATCH_READS[kind]
    doc = json.loads(json.dumps(base))
    doc["document_id" if kind == "sites" else "profile_id"] = f"doc-{index}"
    item = doc[section][0]
    doc[section] = [item]
    if kind == "sites":
        item["context_id"] = f"ctx-{index}"
        item["identity"]["site_id"] = names[index]
    else:
        item.update(
            {
                "cell_id": names[index],
                "h3_index": ("8928308280fffff", "89283082803ffff")[index],
            }
        )
    ref = {
        "component_id": "rent-001",
        "component_kind": "RENT",
        "contract_id": "emgi.rent.v1",
        "source_manifest_id": "source-rent-001",
        "storage_uri": "file:///synthetic/rent-001",
        "sha256": digest * 64,
    }
    doc["component_manifest_refs"] = [ref] if place == "document" else []
    item["component_manifest_refs"] = [ref] if place == "item" else []
    return doc


def _read_batch(kind: str, documents: list[dict[str, Any]], names: Any, **query: str) -> Any:
    contract, _, _ = _BATCH_READS[kind]
    transport = InMemoryDataPlatformTransport()
    for idx, doc in enumerate(documents):
        transport.store_document(contract, f"doc-{idx}", doc)
    app = FastAPI()
    app.include_router(
        create_market_intelligence_router(facade=MarketDataFacade(transport=transport)),
        prefix="/api/v1",
    )
    period = {"period_grain": "MONTHLY", "period_key": "2026-08"}
    with TestClient(app) as client:
        if kind == "sites":
            return client.post(
                "/api/v1/market-intelligence/sites/context/batch",
                json={"site_ids": list(names), **period},
                headers=HEADERS_EXPANSION_ALPHA,
            )
        return client.get(
            "/api/v1/market-intelligence/cells",
            params={"cell_ids": ",".join(names), **period, **query},
            headers=HEADERS_EXPANSION_ALPHA,
        )


def _served(resp: Any) -> list[str]:
    assert resp.status_code == 200, resp.text
    return [
        item["cell_id"] if "cell_id" in item else item["identity"]["site_id"]
        for item in resp.json()["items"]
    ]


@pytest.mark.parametrize("reverse", [False, True])
@pytest.mark.parametrize("layout", ["split", "merged"])
@pytest.mark.parametrize("places", [("item", "item"), ("document", "item"), ("document", "document")])
@pytest.mark.parametrize("kind", ["sites", "cells"])
def test_round18_one_batch_cannot_serve_two_digests_of_a_component(
    sample_site_context_payload: dict[str, Any],
    sample_market_cell_payload: dict[str, Any],
    kind: str,
    places: tuple[str, str],
    layout: str,
    reverse: bool,
) -> None:
    base = sample_site_context_payload if kind == "sites" else sample_market_cell_payload
    _, section, names = _BATCH_READS[kind]
    order = list(reversed(names)) if reverse else list(names)

    def documents(*digests: str) -> list[dict[str, Any]]:
        docs = [
            _batch_document(base, kind, idx, digest, place=place)
            for idx, (digest, place) in enumerate(zip(digests, places, strict=True))
        ]
        if layout == "merged":
            docs[0][section] += docs[1][section]
            docs[0]["component_manifest_refs"] += docs[1]["component_manifest_refs"]
            docs = docs[:1]
        return list(reversed(docs)) if reverse else docs

    conflicting = documents("a", "b")
    assert "component_manifest_refs.sha256:conflict" in _coverage_violations(
        _read_batch(kind, conflicting, order)
    )
    if kind == "cells":
        # A row the filter leaves out was still read as part of this batch.
        assert "component_manifest_refs.sha256:conflict" in _coverage_violations(
            _read_batch(kind, conflicting, order, admin_code="nowhere")
        )
    assert _served(_read_batch(kind, documents("a", "a"), order)) == order
    if layout == "split":
        # Nothing carries over to another read, and an unknown ID is still left out.
        for name in names:
            assert _served(_read_batch(kind, conflicting, [name, "unknown"])) == [name]


@pytest.mark.parametrize("kind", ["sites", "cells"])
def test_round18_batch_still_scopes_each_document_to_the_tenant(
    sample_site_context_payload: dict[str, Any],
    sample_market_cell_payload: dict[str, Any],
    kind: str,
) -> None:
    """Another tenant's row is neither served nor lets its digest affect this batch."""
    base = sample_site_context_payload if kind == "sites" else sample_market_cell_payload
    _, _, names = _BATCH_READS[kind]
    own = _batch_document(base, kind, 0, "a", place="item")
    foreign = _batch_document(base, kind, 1, "b", place="item")
    foreign["tenant_id"] = TENANT_BETA
    for documents in ([own, foreign], [foreign, own]):
        for order in (names, names[::-1]):
            assert _served(_read_batch(kind, documents, order)) == [names[0]]


# ---------------------------------------------------------------------------
# Round 19: totals bound what may be unseen; a batch names each cell once
# ---------------------------------------------------------------------------


def _counted_surface(
    base: dict[str, Any], total: int, code: str, declared: int, *, by: str = "both"
) -> dict[str, Any]:
    """One ready cell of ``total``, of which ``declared`` are reported as unusable."""
    surf = _scoped_surface(base)
    surf["state_breakdown"]["complete"] = surf["search_completeness"]["complete"] = total
    if by in ("both", "count"):
        if code == "stale_beyond_sla":
            surf["freshness"].update({"state": "stale", "stale_cell_count": declared})
        elif code == "freshness_unknown":
            surf["freshness"].update({"state": "unknown", "unknown_cell_count": declared})
    if by in ("both", "reason"):
        surf["readiness_reasons"] = [
            {**_reason(code, "blocking"), "affected_cell_count": declared}
        ]
        if code == "stale_beyond_sla":
            surf["freshness"].update({"state": "stale", "stale_cell_count": declared})
    return surf


@pytest.mark.parametrize(
    "code,by",
    [
        *((code, by) for code in ("stale_beyond_sla", "freshness_unknown") for by in ("both", "count", "reason")),
        ("quarantined_partition", "reason"),  # The surface has no count of its own for these.
    ],
)
def test_round19_unpublished_cells_bound_what_may_be_unusable_elsewhere(
    sample_coverage_surface_payload: dict[str, Any], code: str, by: str
) -> None:
    unattributed = {
        "stale_beyond_sla": "freshness.stale_cell_count:unattributed_stale_cells",
        "freshness_unknown": "freshness.unknown_cell_count:unattributed_unknown_cells",
        "quarantined_partition": "cells.readiness:unattributed_quarantined_cells",
    }[code]
    for total, declared in ((1, 1), (2, 2), (2, 3), (5, 5), (5, 9)):
        surf = _counted_surface(sample_coverage_surface_payload, total, code, declared, by=by)
        assert _coverage_violations(_read_ready(surf)) == [unattributed], (total, declared)
    # As long as the cells left out can account for all of them, this one is usable.
    for total, declared in ((2, 1), (5, 1), (5, 4)):
        surf = _counted_surface(sample_coverage_surface_payload, total, code, declared, by=by)
        resp = _read_ready(surf)
        assert resp.status_code == 200, resp.text
        assert [cell["observed_count"] for cell in resp.json()["cells"]] == [150]


@pytest.mark.parametrize("state", ["stale", "unknown"])
def test_round19_surface_freshness_needs_a_cell_that_may_account_for_it(
    sample_coverage_surface_payload: dict[str, Any], state: str
) -> None:
    """A surface calling itself stale or undated cannot list only cells offered as fresh."""
    for total, status in ((1, 422), (2, 200)):
        surf = _scoped_surface(sample_coverage_surface_payload)
        surf["state_breakdown"]["complete"] = surf["search_completeness"]["complete"] = total
        surf["freshness"]["state"] = state
        assert _read_ready(surf).status_code == status


def test_round19_one_unseen_cell_is_not_both_stale_and_of_unknown_age(
    sample_coverage_surface_payload: dict[str, Any],
) -> None:
    for total, usable in ((2, False), (3, True)):
        surf = _counted_surface(sample_coverage_surface_payload, total, "stale_beyond_sla", 1)
        surf["freshness"]["unknown_cell_count"] = 1
        resp = _read_ready(surf)
        assert (resp.status_code == 200) is usable, resp.text
    # Evidence that expired may also be quarantined: one unseen cell can bear both.
    surf = _counted_surface(sample_coverage_surface_payload, 2, "stale_beyond_sla", 1)
    surf["readiness_reasons"].append(_reason("quarantined_partition", "blocking"))
    assert _read_ready(surf).status_code == 200


def test_round19_affected_count_is_not_borne_by_cells_the_reason_rules_out(
    sample_coverage_surface_payload: dict[str, Any],
) -> None:
    """A cell blocked over other evidence cannot stand in for one still offered."""
    surf = _two_proof_surface(sample_coverage_surface_payload)
    third = json.loads(json.dumps(surf["cells"][1]))
    third.update({"cell_id": "89283082807ffff", "h3_index": "89283082807ffff"})
    third["coverage_ids"] = ["proof-3"]
    surf["cells"].append(third)
    surf["cells"][0].pop("coverage_ids")  # It may rest on proof-2 too.
    states = [cell["state"] for cell in surf["cells"]]
    for name in surf["state_breakdown"]:
        surf["state_breakdown"][name] = states.count(name)
    for affected, usable in ((1, True), (2, False)):
        surf["readiness_reasons"] = [
            {
                **_reason("quarantined_partition", "blocking"),
                "affected_cell_count": affected,
                "coverage_ids": ["proof-2"],
            }
        ]
        resp = _read_ready(surf)
        assert (resp.status_code == 200) is usable, resp.text


def test_round19_state_counts_cover_every_published_cell(
    sample_coverage_surface_payload: dict[str, Any],
) -> None:
    for counts in ({"complete": 0}, {"complete": 0, "empty": 1}, {"complete": 0, "unknown": 7}):
        surf = _scoped_surface(sample_coverage_surface_payload)
        surf["state_breakdown"].update(counts)
        assert _coverage_violations(_read_ready(surf)) == [
            "state_breakdown.complete:understates_published_cells"
        ]
    surf["state_breakdown"].update({"complete": 1, "unknown": 7})
    assert _read_ready(surf).status_code == 200


_HALF_DAYS = (
    _window("2026-08-13T00:00:00+08:00", "2026-08-13T12:00:00+08:00"),
    _window("2026-08-13T12:00:00+08:00", "2026-08-14T00:00:00+08:00"),
)


@pytest.mark.parametrize("gap_dated", [True, False])
@pytest.mark.parametrize("cell_dated", [True, False])
@pytest.mark.parametrize(
    "code,kind", [("quarantined_partition", "quarantined"), ("stale_beyond_sla", "stale")]
)
def test_round19_gap_period_follows_the_grain_not_the_optional_date(
    sample_coverage_surface_payload: dict[str, Any],
    sample_data_gap_payload: dict[str, Any],
    code: str,
    kind: str,
    cell_dated: bool,
    gap_dated: bool,
) -> None:
    def read(grain: str, cell: dict[str, Any], gap: dict[str, Any]) -> Any:
        surf = _scoped_surface(sample_coverage_surface_payload)
        surf["temporal_grain"] = grain
        for entry_period in ("business_date", "time_window"):
            surf["cells"][0].pop(entry_period, None)
        surf["cells"][0].update(cell)
        surf["blockers"] = [
            _invalidating_gap(
                sample_data_gap_payload,
                code,
                kind,
                **{"entity_type": "store", "entity_id": "store-101", **gap},
            )
        ]
        return _read_ready(surf)

    def dated(window: dict[str, Any], on: bool, day: str = "2026-08-13") -> dict[str, Any]:
        return {**window, **({"business_date": day} if on else {})}

    refused = ["cells.readiness:contradicts_declared_gap"]
    utc_morning = _window("2026-08-12T16:00:00Z", "2026-08-13T04:00:00Z")
    overnight = _window("2026-08-12T18:00:00+08:00", "2026-08-13T06:00:00+08:00")
    for first, second in (_HALF_DAYS, _HALF_DAYS[::-1], (utc_morning, _HALF_DAYS[1])):
        cell, gap = dated(first, cell_dated), dated(second, gap_dated)
        for grain in ("business_date", "day", "week", "month", "none"):
            assert _declared_violations(read(grain, cell, gap), code) == refused, grain
        resp = read("window", cell, gap)
        assert resp.status_code == 200, resp.text

    # A gap reaching into the day concerns it, also where the cell's own hours end.
    cell = dated(_HALF_DAYS[1], cell_dated)
    assert _declared_violations(read("business_date", cell, overnight), code) == refused

    # A neighbouring day is another period, unless the surface reports by week or month.
    day_before = dated(
        _window("2026-08-12T12:00:00+08:00", "2026-08-13T00:00:00+08:00"), gap_dated, "2026-08-12"
    )
    cell = dated(_HALF_DAYS[0], cell_dated)
    for grain, usable in (("business_date", True), ("day", True), ("week", False), ("month", False)):
        assert (read(grain, cell, day_before).status_code == 200) is usable, grain
    for grain in ("business_date", "day", "week", "month", "window", "none"):
        resp = read(grain, cell, dated(_JULY, gap_dated, "2026-07-15"))
        assert resp.status_code == 200, resp.text


@pytest.mark.parametrize("reverse", [False, True])
@pytest.mark.parametrize("layout", ["split", "merged"])
def test_round19_one_batch_cannot_serve_two_cells_under_one_id(
    sample_market_cell_payload: dict[str, Any], layout: str, reverse: bool
) -> None:
    h3_indexes = ["8928308280fffff", "89283082803ffff"]
    order = h3_indexes[::-1] if reverse else h3_indexes

    def documents(*cell_ids: str) -> list[dict[str, Any]]:
        docs = [
            _batch_document(sample_market_cell_payload, "cells", idx, "a", place="item")
            for idx in range(2)
        ]
        for doc, cell_id, rent in zip(docs, cell_ids, (2500.0, 4000.0), strict=True):
            doc["cells"][0]["cell_id"] = cell_id
            doc["cells"][0]["rent"]["mean_rent_per_ping"] = rent
        if layout == "merged":
            docs[0]["cells"] += docs[1]["cells"]
            docs = docs[:1]
        return docs[::-1] if reverse else docs

    for query in ({}, {"admin_code": "nowhere"}):
        assert "cells:ambiguous_target" in _coverage_violations(
            _read_batch("cells", documents("other-001", "other-001"), order, **query)
        )
    # Each is readable by its own place, and other IDs or aliases stay one batch.
    if layout == "split":
        for h3_index in order:
            same_id = documents("other-001", "other-001")
            assert _served(_read_batch("cells", same_id, [h3_index])) == ["other-001"]
    distinct = documents("other-001", "other-002")
    assert sorted(_served(_read_batch("cells", distinct, order))) == ["other-001", "other-002"]
    assert _served(_read_batch("cells", distinct, ["other-001", h3_indexes[0]])) == [
        "other-001",
        "other-001",
    ]


def test_round19_listing_one_document_refuses_two_cells_under_one_id(
    sample_market_cell_payload: dict[str, Any],
) -> None:
    """Reading a whole document is held to the same identity as reading by ID."""

    def read(**second: Any) -> Any:
        docs = [
            _batch_document(sample_market_cell_payload, "cells", idx, "a", place="item")
            for idx in range(2)
        ]
        docs[1]["cells"][0].update(second)
        docs[0]["cells"] += docs[1]["cells"]
        return _read_batch("cells", docs[:1], [])

    conflict = read(cell_id="cell-a")
    assert _coverage_violations(conflict) == ["cells:ambiguous_target"]
    assert _served(read()) == ["cell-a", "cell-b"]


# ---------------------------------------------------------------------------
# Round 20: one verdict for one fact, whichever field, entry or time zone says it
# ---------------------------------------------------------------------------


def _assert_cells_schema_valid(doc: dict[str, Any]) -> None:
    from packages.oday_data_product_contracts_client import load_release

    release = load_release()
    validator = Draft202012Validator(
        release.schema_for(release.pin.contract("emgi.market-cell-profile.v1"))
    )
    assert [f"{list(err.absolute_path)}:{err.validator}" for err in validator.iter_errors(doc)] == []


def _gapped_cell(
    base: dict[str, Any],
    domain: str,
    values: dict[str, Any],
    *,
    state: str = "withheld",
    said_by: str = "coverage",
) -> dict[str, Any]:
    """A cell document declaring one domain unusable while it publishes ``values``."""
    doc = json.loads(json.dumps(base))
    cell = doc["cells"][0]
    cell["mobility"] = {"activity_population": 3000, "is_calibrated": False}
    cell["coverage"].update(
        {"overall_readiness": "usable_with_gaps", "has_gaps": True, "domain_freshness": {}}
    )
    if said_by == "coverage":
        cell["coverage"]["domain_coverage"] = {domain: state}
    elif said_by == "reason":
        cell["coverage"]["readiness_reasons"] = [
            {"code": "SOURCE_OFF", "detail": "off", "severity": "blocking", "domain": domain}
        ]
    else:
        cell["coverage"]["domain_freshness"] = {domain: "stale"}
    cell[domain.lower()] = values
    _assert_cells_schema_valid(doc)
    return doc


def _read_cells(entry: str, doc: dict[str, Any], *, transport: Any = None, **query: str) -> Any:
    """Read one cell document through the list, or the comparison, entry."""
    transport = transport or InMemoryDataPlatformTransport()
    transport.store_document("emgi.market-cell-profile.v1", doc["profile_id"], doc)
    app = FastAPI()
    app.include_router(
        create_market_intelligence_router(facade=MarketDataFacade(transport=transport)),
        prefix="/api/v1",
    )
    params = {"period_grain": "MONTHLY", "period_key": "2026-08", **query}
    with TestClient(app) as client:
        return client.get(
            f"/api/v1/market-intelligence/{entry}", params=params, headers=HEADERS_EXPANSION_ALPHA
        )


@pytest.mark.parametrize("entry", ["cells", "compare"])
@pytest.mark.parametrize(
    "domain,support,measures",
    [
        (
            "RENT",
            {
                "sample_count": 10,
                "weighted_sample_count": 8.5,
                "confidence_pct": 20.0,
                "uncertainty_pct": 80.0,
                "fallback_level": "COUNTY",
                "property_tier": "GROUND_FLOOR",
            },
            {
                "mean_rent_per_ping": 2500.0,
                "median_rent_per_ping": "2400.5",
                "p25_rent_per_ping": 2000.0,
                "p75_rent_per_ping": 3000.0,
            },
        ),
        (
            "MOBILITY",
            {"is_calibrated": False, "uncertainty_pct": 80.0},
            {
                "activity_population": 0,
                "resident_population": 2000.0,
                "visitor_population": 1.0,
                "worker_population": 1500.0,
                "dwell_time_minutes": 45.0,
                "hourly_distribution": {"08": 0.2},
            },
        ),
    ],
)
def test_round20_unusable_cell_domain_delivers_none_of_its_measures(
    sample_market_cell_payload: dict[str, Any],
    domain: str,
    support: dict[str, Any],
    measures: dict[str, Any],
    entry: str,
) -> None:
    cell_id = "8928308280fffff"

    def read(values: dict[str, Any], **kwargs: Any) -> Any:
        doc = _gapped_cell(sample_market_cell_payload, domain, values, **kwargs)
        return _read_cells(entry, doc, cell_ids=cell_id)

    refused = f"{domain.lower()}:populated_when_unusable"
    for name, value in measures.items():
        assert refused in _coverage_violations(read({**support, name: value})), name
    everything = {**support, **measures}
    for state in ("missing", "quarantined", "stale", "unobserved"):
        assert refused in _coverage_violations(read({**everything}, state=state)), state
    for said_by in ("reason", "freshness"):
        one_measure = {**support, list(measures)[-1]: list(measures.values())[-1]}
        assert refused in _coverage_violations(read(one_measure, said_by=said_by)), said_by

    # How much evidence there was, and how good, describes the gap itself.
    for state in ("withheld", "missing", "quarantined"):
        ok = read(support, state=state)
        assert ok.status_code == 200, ok.text
        if entry == "cells":
            assert ok.json()["items"][0][domain.lower()].items() >= support.items()
        else:
            candidate = ok.json()["candidates"][0]
            assert candidate[domain.lower()]["status"] == "unavailable"
            assert domain.lower() in candidate["missing_domains"]
    # A usable domain still delivers every measure.
    for state in ("complete", "partial", "degraded"):
        ok = read(everything, state=state)
        assert ok.status_code == 200, ok.text
        if entry == "cells":
            assert ok.json()["items"][0][domain.lower()].items() >= measures.items()


_AFFECTED_PLACES = ("cell", "surface")


@pytest.mark.parametrize("severity", ["blocking", "degrading", "informational"])
@pytest.mark.parametrize("reverse", [False, True])
@pytest.mark.parametrize(
    "code,state",
    [
        ("quarantined_partition", "fresh"),
        ("stale_beyond_sla", "stale"),
        ("freshness_unknown", "unknown"),
    ],
)
def test_round20_affected_count_means_the_same_on_a_cell_and_on_the_surface(
    sample_coverage_surface_payload: dict[str, Any],
    code: str,
    state: str,
    reverse: bool,
    severity: str,
) -> None:
    def read(place: str, affected: int, *, unlisted: int = 0, counted: int = 1) -> Any:
        surf = _two_proof_surface(sample_coverage_surface_payload)
        blocked = surf["cells"][1]
        blocked["freshness_state"] = state
        if state != "fresh":
            surf["freshness"].update({"state": state, f"{state}_cell_count": counted})
        reason = {**_reason(code, severity), "affected_cell_count": affected}
        if place == "cell":
            blocked["reasons"] = [reason]
        else:
            surf["readiness_reasons"] = [reason]
        surf["state_breakdown"]["complete"] += unlisted
        if reverse:
            surf["cells"].reverse()
        return _read_ready(surf)

    for place in _AFFECTED_PLACES:
        # One of the two is affected: the other stays a legitimate partial result.
        ok = read(place, 1)
        assert ok.status_code == 200, (place, ok.text)
        assert [cell["observed_count"] for cell in ok.json()["cells"]] == [150]
        # Both are affected, so neither may be offered, whatever the surface counts.
        for counted in (1, 2):
            assert read(place, 2, counted=counted).status_code == 422, (place, counted)
        # A cell left out of the list may be the second one.
        assert read(place, 2, unlisted=1, counted=2).status_code == 200, place
        assert read(place, 3, unlisted=1, counted=3).status_code == 422, place


def test_round20_blocked_cells_may_each_state_how_many_are_affected(
    sample_coverage_surface_payload: dict[str, Any],
) -> None:
    """Two withdrawn cells both reporting "two cells" agree with each other."""
    surf = _two_proof_surface(sample_coverage_surface_payload)
    third = json.loads(json.dumps(surf["cells"][1]))
    third.update({"cell_id": "89283082807ffff", "h3_index": "89283082807ffff"})
    surf["cells"].append(third)
    states = [cell["state"] for cell in surf["cells"]]
    for name in surf["state_breakdown"]:
        surf["state_breakdown"][name] = states.count(name)
    for affected, status in ((1, 200), (2, 200), (3, 422)):
        for cell in surf["cells"][1:]:
            cell["reasons"] = [
                {**_reason("quarantined_partition", "blocking"), "affected_cell_count": affected}
            ]
        assert _read_ready(surf).status_code == status, affected


_SLA_PROOFS = {
    "max_age_seconds": ("freshness", {"max_age_seconds": 7200}),
    "oldest": ("freshness", {"oldest_knowledge_as_of": "2026-08-13T22:00:00Z"}),
    "newest": ("freshness", {"newest_knowledge_as_of": "2026-08-13T22:00:00Z"}),
    "surface": ("surface", {"knowledge_as_of": "2026-08-13T22:00:00Z"}),
}


@pytest.mark.parametrize("unlisted", [0, 1])
@pytest.mark.parametrize("proof", [*_SLA_PROOFS, "max_age_and_oldest"])
def test_round20_no_freshness_label_hides_evidence_proven_past_its_sla(
    sample_coverage_surface_payload: dict[str, Any], proof: str, unlisted: int
) -> None:
    def read(state: str, *, cell_state: str = "fresh", expired: bool = True) -> Any:
        surf = _scoped_surface(sample_coverage_surface_payload)
        surf["state_breakdown"]["complete"] += unlisted
        surf["freshness"]["state"] = state
        surf["cells"][0]["freshness_state"] = cell_state
        if expired:
            names = ("max_age_seconds", "oldest") if proof == "max_age_and_oldest" else (proof,)
            for name in names:
                section, fields = _SLA_PROOFS[name]
                (surf if section == "surface" else surf["freshness"]).update(fields)
        return _read_ready(surf)

    for state in ("fresh", "not_applicable"):
        assert "freshness.state:exceeds_sla" in _coverage_violations(read(state)), state
        assert read(state, expired=False).status_code == 200
        # Nor can the label on the cell itself.
        assert read(state, cell_state="not_applicable").status_code == 422, state
    # Only evidence that some cell left out of the list may account for is usable.
    all_expired = proof in ("newest", "surface")
    usable = 200 if unlisted and not all_expired else 422
    assert read("stale").status_code == usable
    assert read("unknown").status_code == 422


def test_round20_surface_cannot_count_expired_cells_and_call_itself_current(
    sample_coverage_surface_payload: dict[str, Any],
) -> None:
    for state, status in (("fresh", 422), ("not_applicable", 422), ("stale", 200)):
        surf = _scoped_surface(sample_coverage_surface_payload)
        surf["state_breakdown"]["complete"] = 2
        surf["freshness"].update({"state": state, "stale_cell_count": 1})
        resp = _read_ready(surf)
        assert resp.status_code == status, state
        if status == 422:
            assert _coverage_violations(resp) == ["freshness.state:contradicts_stale_cells"]


_FALL_BACK = ("2025-11-02T05:15:00Z", "2025-11-02T06:30:00Z")


@pytest.mark.parametrize("dated", [True, False])
@pytest.mark.parametrize("timezone", ["UTC", "America/New_York", "Asia/Taipei"])
@pytest.mark.parametrize(
    "gap,usable",
    [
        (("2025-11-02T05:40:00Z", "2025-11-02T05:50:00Z"), False),  # inside, before the change
        (("2025-11-02T06:05:00Z", "2025-11-02T06:10:00Z"), False),  # inside, the repeated hour
        (("2025-11-02T05:00:00Z", "2025-11-02T05:16:00Z"), False),  # across the start
        (("2025-11-02T06:29:00Z", "2025-11-02T07:00:00Z"), False),  # across the end
        (("2025-11-02T05:15:00Z", "2025-11-02T05:15:00Z"), False),  # an instant at the start
        (("2025-11-02T05:00:00Z", "2025-11-02T05:15:00Z"), True),  # ends where it starts
        (("2025-11-02T06:30:00Z", "2025-11-02T06:45:00Z"), True),  # starts where it ends
        # These read like 01:20-01:25 and 01:16-01:29 on the local clock, an hour off.
        (("2025-11-02T06:40:00Z", "2025-11-02T06:50:00Z"), True),
        (("2025-11-02T04:20:00Z", "2025-11-02T04:25:00Z"), True),
    ],
)
def test_round20_windows_overlap_by_instant_not_by_the_local_clock(
    sample_coverage_surface_payload: dict[str, Any],
    sample_data_gap_payload: dict[str, Any],
    gap: tuple[str, str],
    usable: bool,
    timezone: str,
    dated: bool,
) -> None:
    day = {"business_date": "2025-11-02"} if dated else {}
    surf = _scoped_surface(sample_coverage_surface_payload, **_window(*_FALL_BACK))
    surf["cells"][0].pop("business_date")
    surf["cells"][0].update(day)
    surf.update({"temporal_grain": "window", "store_timezone": timezone})
    surf["blockers"] = [
        _invalidating_gap(
            sample_data_gap_payload,
            "quarantined_partition",
            "quarantined",
            entity_type="store",
            entity_id="store-101",
            **_window(*gap),
            **day,
        )
    ]
    resp = _read_ready(surf)
    if usable:
        assert resp.status_code == 200, resp.text
    else:
        assert _coverage_violations(resp) == ["cells.readiness:contradicts_declared_gap"]


@pytest.mark.parametrize("change", ["2025-11-02", "2025-03-09"])
def test_round20_business_dates_stay_store_local_across_a_clock_change(
    sample_coverage_surface_payload: dict[str, Any],
    sample_data_gap_payload: dict[str, Any],
    change: str,
) -> None:
    """The store's own midnight bounds its day, 23, 24 or 25 hours later."""
    first, last = {
        "2025-11-02": ("2025-11-02T04:00:00Z", "2025-11-03T05:00:00Z"),
        "2025-03-09": ("2025-03-09T05:00:00Z", "2025-03-10T04:00:00Z"),
    }[change]

    def at(stamp: str, minutes: int) -> str:
        moved = datetime.fromisoformat(stamp) + timedelta(minutes=minutes)
        return moved.isoformat().replace("+00:00", "Z")

    def read(start: str, end: str) -> Any:
        surf = _scoped_surface(sample_coverage_surface_payload, business_date=change)
        surf["store_timezone"] = "America/New_York"
        surf["blockers"] = [
            _invalidating_gap(
                sample_data_gap_payload,
                "quarantined_partition",
                "quarantined",
                entity_type="store",
                entity_id="store-101",
                **_window(start, end),
            )
        ]
        return _read_ready(surf)

    for start, end in ((first, at(first, 30)), (at(last, -30), last)):
        assert read(start, end).status_code == 422
    for start, end in ((at(first, -30), first), (last, at(last, 30))):
        resp = read(start, end)
        assert resp.status_code == 200, resp.text


@pytest.mark.parametrize("by_id", [False, True])
@pytest.mark.parametrize("transport_type", [_ParamsIgnoringTransport, InMemoryDataPlatformTransport])
def test_round20_cells_of_another_period_are_never_served(
    sample_market_cell_payload: dict[str, Any], transport_type: Any, by_id: bool
) -> None:
    doc = json.loads(json.dumps(sample_market_cell_payload))
    doc["cells"][0]["mobility"]["is_calibrated"] = False
    _assert_cells_schema_valid(doc)
    ids = {"cell_ids": "8928308280fffff"} if by_id else {}

    def read(**period: str) -> Any:
        return _read_cells("cells", doc, transport=transport_type(), **ids, **period)

    for period in (
        {"period_key": "2026-07"},
        {"period_grain": "DAILY"},
        {"period_grain": "QUARTERLY", "period_key": "2026-Q3"},
    ):
        resp = read(**period)
        assert (resp.status_code, resp.json()["items"]) == (200, []), period
    ok = read()
    assert ok.status_code == 200, ok.text
    assert [(c["period_key"], c["rent"]["mean_rent_per_ping"]) for c in ok.json()["items"]] == [
        ("2026-08", 2800.0)
    ]


# ---------------------------------------------------------------------------
# Round 21: one derivation of how many cells can be fresh, stale or undated
# ---------------------------------------------------------------------------

_AGED_AT = {3600: "2026-08-13T23:00:00Z", 5400: "2026-08-13T22:30:00Z", 7200: "2026-08-13T22:00:00Z"}


def _age_cell(cell: dict[str, Any], age: int | None) -> None:
    for name in ("knowledge_as_of", "age_seconds"):
        cell.pop(name, None)
    if age is not None:
        cell.update({"knowledge_as_of": _AGED_AT[age], "age_seconds": age})


def _aged_surface(
    base: dict[str, Any],
    *,
    oldest: int | None = 7200,
    state: str = "unknown",
    stale: int = 0,
    unknown: int = 1,
    other: tuple[str, int | None] | None = ("unknown", None),
    own_age: int | None = None,
    unlisted: int = 0,
) -> dict[str, Any]:
    """A ready, fresh cell, perhaps beside a blocked ``other`` (freshness, age), SLA 4000 s."""
    surf = _two_proof_surface(base)
    freshness = surf["freshness"]
    freshness.pop("newest_knowledge_as_of")
    freshness.update({"state": state, "stale_cell_count": stale, "unknown_cell_count": unknown})
    freshness.pop("max_age_seconds")
    if oldest is not None:
        freshness.update({"max_age_seconds": oldest, "oldest_knowledge_as_of": _AGED_AT[oldest]})
    _age_cell(surf["cells"][0], own_age)
    if other is None:
        surf["cells"].pop()
        surf["state_breakdown"]["empty"] = 0
    else:
        surf["cells"][1]["freshness_state"] = other[0]
        _age_cell(surf["cells"][1], other[1])
    surf["state_breakdown"]["complete"] += unlisted
    return surf


@pytest.mark.parametrize("proof", ["both", "max_age_seconds", "oldest_knowledge_as_of"])
def test_round21_undated_cell_does_not_stand_in_for_one_proven_expired(
    sample_coverage_surface_payload: dict[str, Any], proof: str
) -> None:
    def read(**options: Any) -> Any:
        surf = _aged_surface(sample_coverage_surface_payload, **options)
        for name in ("max_age_seconds", "oldest_knowledge_as_of"):
            if proof not in ("both", name):
                surf["freshness"].pop(name, None)
        return _read_ready(surf)

    refused = ["freshness.stale_cell_count:unattributed_stale_cells"]
    assert _coverage_violations(read()) == refused
    # Counting the expired cell, or leaving the undated one out, changes nothing.
    assert _coverage_violations(read(stale=1)) == refused
    assert read(other=None).status_code == 422
    # Within the SLA, or with a cell left out that may be the expired one, it is usable.
    for options in ({"oldest": 3600}, {"unlisted": 1}, {"unlisted": 1, "stale": 1}):
        resp = read(**options)
        assert resp.status_code == 200, resp.text
        assert [cell["observed_count"] for cell in resp.json()["cells"]] == [150]
    # So it is beside a cell labelled as the expired one.
    expired = read(other=("stale", None), state="stale", stale=1, unknown=0)
    assert expired.status_code == 200, expired.text


def test_round21_expired_cell_of_another_age_does_not_explain_the_oldest(
    sample_coverage_surface_payload: dict[str, Any],
) -> None:
    for age, unlisted, status in ((5400, 0, 422), (5400, 1, 200), (7200, 0, 200), (None, 0, 200)):
        surf = _aged_surface(
            sample_coverage_surface_payload,
            state="stale",
            stale=1,
            unknown=0,
            other=("stale", age),
            unlisted=unlisted,
        )
        assert _read_ready(surf).status_code == status, (age, unlisted)


def _fresh_cell_is_possible(
    *,
    oldest: int | None,
    state: str,
    stale: int,
    unknown: int,
    listed: list[tuple[str, int | None]],
    unlisted: int,
) -> bool:
    """Search every way to fill in the cells for one the published summary describes."""
    for rest in itertools.product(
        [("fresh", None), ("fresh", 3600), ("stale", None), ("stale", 7200), ("unknown", None)],
        repeat=unlisted,
    ):
        for undated in itertools.product([None, 3600, 7200], repeat=len(listed)):
            cells = [
                (label, age if age is not None else guess)
                for (label, age), guess in zip(listed, undated, strict=True)
            ] + list(rest)
            labels = [label for label, _ in cells]
            ages = [age for _, age in cells if age is not None]
            if (
                all(label == "stale" for label, age in cells if age is not None and age > 4000)
                and all(age is None for label, age in cells if label == "unknown")
                and (oldest is None or (ages and max(ages) == oldest))
                and stale <= labels.count("stale")
                and unknown <= labels.count("unknown")
                and (state not in ("stale", "unknown") or state in labels)
            ):
                return True
    return False


def test_round21_small_surfaces_agree_with_an_exhaustive_search(
    sample_coverage_surface_payload: dict[str, Any],
) -> None:
    """Usable exactly when some set of cells fits everything the surface states."""
    from modules.external_data.infrastructure.data_platform_client import (
        DataPlatformValidationError,
    )
    from packages.oday_data_product_contracts_client.models.coverage_surface import (
        CoverageSurface,
    )

    client = MarketDataFacade(transport=InMemoryDataPlatformTransport()).client

    def accepted(options: dict[str, Any]) -> bool:
        surf = _aged_surface(sample_coverage_surface_payload, **options)
        try:
            client.validate_coverage_surface(CoverageSurface.from_dict(surf))
        except DataPlatformValidationError:
            return False
        return True

    others = [
        None,
        ("fresh", None),
        ("fresh", 3600),
        ("stale", None),
        ("stale", 3600),
        ("stale", 5400),
        ("stale", 7200),
        ("unknown", None),
    ]
    verdicts: dict[bool, int] = {True: 0, False: 0}
    for other, own_age, unlisted, oldest, state, stale, unknown in itertools.product(
        others, (None, 3600), (0, 1), (None, 3600, 7200), ("fresh", "stale", "unknown"), (0, 1), (0, 1)
    ):
        if oldest is not None and other is not None and (other[1] or 0) > oldest:
            continue  # Refused for a cell older than the oldest.
        options = {
            "other": other,
            "own_age": own_age,
            "unlisted": unlisted,
            "oldest": oldest,
            "state": state,
            "stale": stale,
            "unknown": unknown,
        }
        listed = [("fresh", own_age), *([other] if other is not None else [])]
        labels = [label for label, _ in listed]
        expected = (
            _fresh_cell_is_possible(
                oldest=oldest,
                state=state,
                stale=stale,
                unknown=unknown,
                listed=listed,
                unlisted=unlisted,
            )
            # The count includes at least the cells listed, and "fresh" admits none expired.
            and stale >= labels.count("stale")
            and not (state == "fresh" and (stale or (oldest or 0) > 4000))
        )
        assert accepted(options) is expected, options
        verdicts[expected] += 1

        # Evidence proven expired stays refused when its cell is relabelled as undated.
        if not expected and other is not None and oldest == 7200 and not unlisted:
            assert not accepted({**options, "other": ("unknown", None), "unknown": 1}), options
    assert min(verdicts.values()) > 50


@pytest.mark.parametrize(
    "told_by", ["reason_on_other_proof", "reason_on_unlisted_proof", "unattributed_gap"]
)
def test_round21_one_unseen_cell_is_shared_by_everything_that_needs_it(
    sample_coverage_surface_payload: dict[str, Any],
    sample_data_gap_payload: dict[str, Any],
    told_by: str,
) -> None:
    """An expired cell told of by a reason or gap leaves no room for an undated one."""
    for unlisted, undated, status in ((1, 0, 200), (1, 1, 422), (2, 1, 200)):
        surf = _aged_surface(
            sample_coverage_surface_payload,
            oldest=None,
            state="stale",
            stale=1,
            unknown=undated,
            other=("stale", None),
            unlisted=unlisted,
        )
        if told_by == "unattributed_gap":
            surf["cells"][0].pop("search_execution_ids", None)
            surf["cells"][1]["search_execution_ids"] = ["search-2"]
            surf["blockers"] = [
                _invalidating_gap(
                    sample_data_gap_payload,
                    "stale_beyond_sla",
                    "stale",
                    search_execution_ids=["search-3"],
                )
            ]
        else:
            if told_by == "reason_on_other_proof":
                surf["cells"][0].pop("coverage_ids")  # It may be the one on proof-3.
            surf["readiness_reasons"] = [
                {**_reason("stale_beyond_sla"), "coverage_ids": ["proof-3"]}
            ]
        resp = _read_ready(surf)
        assert resp.status_code == status, (unlisted, undated, resp.text)


def test_round21_gap_only_surfaces_stay_displayable(
    sample_coverage_surface_payload: dict[str, Any],
) -> None:
    """Nothing observed yet leaves the surface undated without any cell of unknown age."""
    surf = _scoped_surface(sample_coverage_surface_payload)
    surf["readiness"] = surf["cells"][0]["readiness"] = "blocked"
    surf["cells"][0]["freshness_state"] = "not_applicable"
    surf["freshness"]["state"] = "unknown"
    empty = json.loads(json.dumps(surf))
    empty["cells"] = []
    empty["state_breakdown"]["complete"] = 0
    surf["knowledge_as_of"] = "2026-08-13T22:00:00Z"
    _assert_coverage_schema_valid(surf, empty)
    for payload in (surf, empty):
        resp = _get_coverage(documents=(payload,), surface_id="cov-surface-001")
        assert resp.status_code == 200, resp.text


# ---------------------------------------------------------------------------
# Round 22: every statement about expired, undated or withdrawn cells needs a
# cell that may bear it, whichever field of the surface makes the statement
# ---------------------------------------------------------------------------


def _blocked_beside_fresh(
    base: dict[str, Any], *, label: str, state: str, unlisted: int = 0, **counts: int
) -> dict[str, Any]:
    """A ready, fresh cell naming no evidence beside a blocked one, all within the SLA."""
    surf = _two_proof_surface(base)
    surf["freshness"].update(
        {
            "state": state,
            "max_age_seconds": 100,
            "oldest_knowledge_as_of": "2026-08-13T23:58:20Z",
            "newest_knowledge_as_of": "2026-08-13T23:58:20Z",
            **counts,
        }
    )
    for cell in surf["cells"]:
        cell.pop("coverage_ids")
        cell.update({"knowledge_as_of": "2026-08-13T23:58:20Z", "age_seconds": 100})
    if label != "fresh":
        _age_cell(surf["cells"][1], None)
    surf["cells"][1]["freshness_state"] = label
    surf["state_breakdown"]["complete"] += unlisted
    return surf


@pytest.mark.parametrize("named", [{"search_execution_ids": ["search-3"]}, {"coverage_ids": ["proof-3"]}])
@pytest.mark.parametrize(
    "code,kind,label,state,counts",
    [
        ("stale_beyond_sla", "stale", "unknown", "unknown", {"unknown_cell_count": 1}),
        ("stale_beyond_sla", "stale", "fresh", "fresh", {}),
        ("freshness_unknown", "partial", "fresh", "fresh", {}),
    ],
)
def test_round22_blocker_is_not_borne_by_a_cell_with_another_freshness(
    sample_coverage_surface_payload: dict[str, Any],
    sample_data_gap_payload: dict[str, Any],
    code: str,
    kind: str,
    label: str,
    state: str,
    counts: dict[str, int],
    named: dict[str, Any],
) -> None:
    def read(label: str = label, state: str = state, counts: Any = counts, **options: Any) -> Any:
        surf = _blocked_beside_fresh(
            sample_coverage_surface_payload, label=label, state=state, **counts, **options
        )
        surf["blockers"] = [_invalidating_gap(sample_data_gap_payload, code, kind, **named)]
        return _read_ready(surf)

    assert "cells.readiness:unattributed_declared_gap" in _coverage_violations(read())
    # Honestly labelled, the blocked cell may be the one meant ...
    honest = "stale" if kind == "stale" else "unknown"
    usable = [read(honest, honest, {f"{honest}_cell_count": 1})]
    # ... and so may a cell left out of the list, if the surface does not deny it.
    if (kind, state) != ("stale", "fresh"):
        usable.append(read(unlisted=1))
    for resp in usable:
        assert resp.status_code == 200, resp.text
        assert [cell["observed_count"] for cell in resp.json()["cells"]] == [150]


_AGES = {"fresh": 100, "expired": 7200}
_H3_CELLS = ("8928308280fffff", "89283082803ffff", "89283082807ffff", "8928308280bffff")


@pytest.mark.parametrize("told_by", ["age_seconds", "knowledge_as_of"])
def test_round22_gap_dates_the_evidence_it_is_about(
    sample_coverage_surface_payload: dict[str, Any],
    sample_data_gap_payload: dict[str, Any],
    told_by: str,
) -> None:
    """Whatever kind of gap it is, evidence older than the SLA is expired."""

    def read(age: str, proof: str = "proof-1", *, silent: bool = False, unlisted: int = 0) -> Any:
        surf = _two_proof_surface(sample_coverage_surface_payload)
        stamp = {"fresh": "2026-08-13T23:58:20Z", "expired": "2026-08-13T22:00:00Z"}[age]
        surf["blockers"] = [
            _cited_gap(
                sample_data_gap_payload,
                proof,
                **{told_by: _AGES[age] if told_by == "age_seconds" else stamp},
            )
        ]
        if silent:
            surf["cells"][0].pop("coverage_ids")
        if unlisted:
            surf["state_breakdown"]["complete"] += unlisted
            surf["freshness"].update({"state": "stale", "stale_cell_count": 1})
        return _read_ready(surf)

    assert "cells.readiness:contradicts_declared_gap" in _coverage_violations(read("expired"))
    assert "cells.readiness:unattributed_declared_gap" in _coverage_violations(
        read("expired", "proof-3", silent=True)
    )
    # Recent evidence, evidence no cell rests on, or a cell left out may explain the gap.
    for resp in (
        read("fresh"),
        read("expired", "proof-3"),
        read("expired", "proof-3", silent=True, unlisted=1),
    ):
        assert resp.status_code == 200, resp.text
        assert [cell["observed_count"] for cell in resp.json()["cells"]] == [150]


@pytest.mark.parametrize(
    "code,kind",
    [
        ("source_error", "source_error"),
        ("unobserved_partition", "unobserved"),
        ("partial_partition_coverage", "partial"),
    ],
)
def test_round22_blocking_gap_and_missing_coverage_need_a_cell_that_is_not_ready(
    sample_coverage_surface_payload: dict[str, Any],
    sample_data_gap_payload: dict[str, Any],
    code: str,
    kind: str,
) -> None:
    def read(*, gap: dict[str, Any] | None = None, reason: Any = None, alone: bool = False) -> Any:
        surf = _two_proof_surface(sample_coverage_surface_payload)
        if alone:
            surf["cells"].pop()
            surf["state_breakdown"]["empty"] = 0
        if gap is not None:
            surf["blockers"] = [_invalidating_gap(sample_data_gap_payload, code, kind, **gap)]
        if reason is not None:
            surf["readiness_reasons"] = [{**_reason(code, "degrading"), **reason}]
        return _read_ready(surf)

    refused = [
        read(gap={"coverage_ids": ["proof-1"]}),
        read(gap={"search_execution_ids": ["search-3"]}, alone=True),
        read(reason={"coverage_ids": ["proof-1"]}),
        read(reason={}, alone=True),
    ]
    for resp in refused:
        assert _coverage_violations(resp)[0].startswith("cells.readiness:"), resp.text
    for resp in (
        read(gap={"coverage_ids": ["proof-2"]}),
        read(gap={"search_execution_ids": ["search-3"]}),
        read(gap={"coverage_ids": ["proof-1"], "blocking": False}),
        read(reason={"coverage_ids": ["proof-2"]}),
        read(reason={}),
    ):
        assert resp.status_code == 200, resp.text
        assert [cell["observed_count"] for cell in resp.json()["cells"]] == [150]


def test_round22_counts_that_are_not_cells_do_not_withdraw_cells(
    sample_coverage_surface_payload: dict[str, Any],
) -> None:
    """As the pinned producer publishes them: searches, proofs, and cells counted twice."""

    def read(code: str, severity: str = "degrading", *, alone: bool = False, **fields: Any) -> Any:
        surf = _two_proof_surface(sample_coverage_surface_payload)
        if alone:
            surf["cells"].pop()
            surf["state_breakdown"]["empty"] = 0
        surf["readiness_reasons"] = [{**_reason(code, severity), **fields}]
        return _read_ready(surf)

    # One cell both missing and quarantined is counted once for each.
    assert read("source_error", affected_cell_count=2).status_code == 200
    for code, severity in (
        ("search_incomplete", "degrading"),
        ("point_in_time_withheld", "informational"),
    ):
        assert read(code, severity, alone=True, affected_cell_count=3).status_code == 200
        # A search or proof that blocks something blocks some cell, however many it counts.
        assert read(code, "blocking", alone=True, affected_cell_count=3).status_code == 422
        assert read(code, "blocking", affected_cell_count=3).status_code == 200
        # Naming the proof a cell rests on is about that cell after all.
        for fields, status in (
            ({"coverage_ids": ["proof-1"]}, 422),
            ({"coverage_ids": ["proof-9"]}, 200),
        ):
            assert read(code, severity, alone=True, **fields).status_code == status, (code, fields)
    # These do count cells.
    assert read("partial_partition_coverage", affected_cell_count=2).status_code == 422


def test_round22_cell_without_an_age_may_stay_undated_beside_expired_ones(
    sample_coverage_surface_payload: dict[str, Any],
) -> None:
    """The newest observation is past the SLA; a cell stating no age is not dated by it."""

    def read(readiness: str, label: str) -> Any:
        surf = _two_proof_surface(sample_coverage_surface_payload)
        surf["freshness"].update(
            {"state": "stale", "stale_cell_count": 1, "unknown_cell_count": int(label == "unknown")}
        )
        surf["freshness"].update(dict.fromkeys(("oldest_knowledge_as_of", "newest_knowledge_as_of"), _AGED_AT[7200]))
        surf["freshness"]["max_age_seconds"] = 7200
        _age_cell(surf["cells"][0], None)
        surf["cells"][0].update({"readiness": readiness, "freshness_state": label})
        _age_cell(surf["cells"][1], 7200)
        surf["cells"][1]["freshness_state"] = "stale"
        _assert_coverage_schema_valid(surf)
        return _get_coverage(documents=(surf,), surface_id="cov-surface-001")

    assert read("usable_with_gaps", "unknown").status_code == 200
    for readiness, label in (("ready", "unknown"), ("ready", "fresh"), ("blocked", "fresh")):
        assert read(readiness, label).status_code == 422, (readiness, label)


def test_round22_surface_verdict_and_totals_bind_its_cells(
    sample_coverage_surface_payload: dict[str, Any],
) -> None:
    for readiness, unlisted, status in (
        ("usable_with_gaps", 0, 200),
        ("blocked", 0, 422),
        ("blocked", 1, 200),
        # No admissible evidence at all leaves no cell to offer.
        ("unknown", 1, 422),
    ):
        surf = _scoped_surface(sample_coverage_surface_payload)
        surf["readiness"] = readiness
        surf["state_breakdown"]["unknown"] = unlisted
        resp = _read_ready(surf)
        assert resp.status_code == status, (readiness, unlisted, resp.text)
        if status == 422:
            assert _coverage_violations(resp) == ["cells.readiness:contradicts_surface_readiness"]

    for section, violation in (
        ("state_breakdown", "readiness:contradicts_state_breakdown"),
        ("search_completeness", "readiness:contradicts_search_completeness"),
    ):
        surf = _without_newest(sample_coverage_surface_payload)
        assert _read_ready(surf).status_code == 200
        surf[section]["partial"] = 1
        assert _coverage_violations(_read_ready(surf)) == [violation]
        surf["readiness"] = "usable_with_gaps"
        assert _read_ready(surf).status_code == 200


@pytest.mark.parametrize("silent", [False, True])
@pytest.mark.parametrize("told_by", ["gap", "two_gaps", "reason", "cited_gap", "two_cited_gaps"])
def test_round22_each_piece_of_evidence_named_needs_a_cell(
    sample_coverage_surface_payload: dict[str, Any],
    sample_data_gap_payload: dict[str, Any],
    told_by: str,
    silent: bool,
) -> None:
    """A blocked cell on proof-2 says nothing about proof-3, named in the same breath."""

    def read(*, unlisted: int = 0) -> Any:
        surf = _two_proof_surface(sample_coverage_surface_payload)
        surf["state_breakdown"]["complete"] += unlisted
        if silent:
            surf["cells"][0].pop("coverage_ids")
        split = told_by.startswith("two")
        cites = told_by.endswith(("cited_gap", "cited_gaps"))
        reason = _reason("quarantined_partition")
        if told_by == "reason":
            surf["readiness_reasons"] = [{**reason, "coverage_ids": ["proof-2", "proof-3"]}]
            return _read_ready(surf)
        surf["blockers"] = [
            _invalidating_gap(
                sample_data_gap_payload,
                "partial_partition_coverage" if cites else "quarantined_partition",
                "partial" if cites else "quarantined",
                gap_id=f"gap-{number}",
                blocking=not cites,
                coverage_ids=proofs,
            )
            for number, proofs in enumerate(
                [["proof-2"], ["proof-3"]] if split else [["proof-2", "proof-3"]]
            )
        ]
        if cites:
            gap_ids = [gap["gap_id"] for gap in surf["blockers"]]
            surf["readiness_reasons"] = [{**reason, "gap_ids": gap_ids}]
        return _read_ready(surf)

    # Only a ready cell that does not say what it rests on can be the one on proof-3.
    assert read().status_code == (422 if silent else 200)
    assert read(unlisted=1).status_code == 200


@pytest.mark.parametrize("cite", [False, True])
@pytest.mark.parametrize(
    "first,second,distinct",
    [
        ({"entity_id": "store-1"}, {"entity_id": "store-2"}, True),
        ({"entity_id": "store-1"}, {"entity_id": "store-1"}, False),
        ({"business_date": "2026-08-13"}, {"business_date": "2026-08-12"}, True),
        ({"business_date": "2026-08-13"}, _AUG_13_WINDOW, False),
        (_AUG_13_WINDOW, {"business_date": "2026-08-12"}, True),
        # Nothing says that one cell cannot rest on both searches.
        ({}, {}, False),
        ({"entity_id": "store-1"}, {"business_date": "2026-08-13"}, False),
    ],
)
def test_round22_one_cell_does_not_bear_gaps_about_two_places_or_days(
    sample_coverage_surface_payload: dict[str, Any],
    sample_data_gap_payload: dict[str, Any],
    first: dict[str, Any],
    second: dict[str, Any],
    distinct: bool,
    cite: bool,
) -> None:
    def read(blocked: int, *, unlisted: int = 0, reverse: bool = False) -> Any:
        surf = _two_proof_surface(sample_coverage_surface_payload)
        surf["temporal_grain"] = "business_date"
        for cell in surf["cells"]:
            cell.pop("coverage_ids")
        for number in range(1, blocked):
            extra = json.loads(json.dumps(surf["cells"][1]))
            extra.update(dict.fromkeys(("cell_id", "h3_index"), _H3_CELLS[number + 1]))
            surf["cells"].append(extra)
        surf["state_breakdown"].update({"complete": 1 + unlisted, "empty": blocked})
        gaps = [
            _invalidating_gap(
                sample_data_gap_payload,
                "partial_partition_coverage" if cite else "quarantined_partition",
                "partial" if cite else "quarantined",
                gap_id=f"gap-{number}",
                blocking=not cite,
                search_execution_ids=[f"search-{number}"],
                **scope,
            )
            for number, scope in ((3, first), (4, second))
        ]
        surf["blockers"] = gaps[::-1] if reverse else gaps
        if cite:
            surf["readiness_reasons"] = [
                {**_reason("quarantined_partition"), "gap_ids": [gap["gap_id"]]} for gap in gaps
            ]
        return _read_ready(surf)

    for reverse in (False, True):
        resp = read(1, reverse=reverse)
        if distinct:
            assert _coverage_violations(resp) == ["cells.readiness:unattributed_declared_gap"]
        else:
            assert resp.status_code == 200, resp.text
        for enough in (read(2, reverse=reverse), read(1, unlisted=1, reverse=reverse)):
            assert enough.status_code == 200, enough.text


# -- Every small surface against a separately written rule -------------------
#
# A cell is (look, proof): what it is labelled as, and whether it names evidence
# of its own, the evidence the statement names ("flagged"), or none ("silent").
# A statement is (source, fact, count of cells). The rule below never calls product code:
# it searches all ways the unstated parts could be filled in.

_LOOKS = {
    "ready": ("ready", "fresh"),
    "blocked": ("blocked", "fresh"),
    "stale": ("usable_with_gaps", "stale"),
    "undated": ("usable_with_gaps", "unknown"),
}
_FACT_CODES = {
    "stale": ("stale_beyond_sla", "stale"),
    "undated": ("freshness_unknown", "partial"),
    "withdrawn": ("quarantined_partition", "quarantined"),
}
_STATEMENTS = [
    *((source, fact, 1) for source in ("gap_on_proof", "gap_on_search") for fact in _FACT_CODES),
    *(("gap_on_surface", fact, 1) for fact in _FACT_CODES),
    *(("gap_on_two_proofs", fact, 1) for fact in _FACT_CODES),
    *(("reason_on_proof", fact, 1) for fact in _FACT_CODES),
    *(("reason_citing_gap", fact, 1) for fact in _FACT_CODES),
    *(("reason", fact, count) for fact in _FACT_CODES for count in (1, 2)),
    *(("cell_reason", fact, count) for fact in _FACT_CODES for count in (1, 2)),
    ("aged_gap", "stale", 1),
    ("blocking_gap", "withdrawn", 1),
    ("oldest_age", "stale", 1),
]


def _shows(look: str, fact: str) -> bool:
    return look != "ready" if fact == "withdrawn" else look == fact


_NAMING_PROOF = (
    "gap_on_proof", "gap_on_two_proofs", "gap_on_search", "reason_on_proof", "reason_citing_gap", "aged_gap", "blocking_gap"
)  # fmt: skip


def _statement_can_be_true(
    world: list[str], proofs: list[str], statement: tuple[str, str, int]
) -> bool:
    """Whether a statement holds where cells look like ``world``, the first ones listed."""
    source, fact, count = statement
    if source not in _NAMING_PROOF:
        # It is about some cells of the surface, and about the one it is on.
        return sum(_shows(look, fact) for look in world) >= count and (
            source != "cell_reason" or _shows(world[len(proofs) - 1], fact)
        )
    if set(proofs) == {"own"} and not source.startswith("reason"):
        return True  # A gap that no listed cell can be about concerns other evidence.
    # Some cells rest on the evidence it names, and each of them must show the fact.
    hidden = ["silent"] * (len(world) - len(proofs))
    for rests in itertools.product((False, True), repeat=len(world)):
        told = all(
            proof == "silent" or chosen is (proof == "flagged")
            for chosen, proof in zip(rests, proofs + hidden, strict=True)
        )
        shown = all(_shows(look, fact) for look, chosen in zip(world, rests, strict=True) if chosen)
        if told and any(rests) and shown:
            return True
    return False


def _statements_can_all_be_true(
    cells: list[tuple[str, str]],
    unlisted: int,
    state: str,
    counts: dict[str, int],
    *statements: tuple[str, str, int],
) -> bool:
    looks = [look for look, _ in cells]
    told_stale = [
        count for source, fact, count in statements if fact == "stale" and "reason" in source
    ]
    if counts["stale"] < max([looks.count("stale"), *told_stale]):
        return False
    for hidden in itertools.product(_LOOKS, repeat=unlisted):
        world = looks + list(hidden)
        if (
            world.count("stale") >= max(counts["stale"], int(state == "stale"))
            and world.count("undated")
            >= max(counts["undated"], int(state == "unknown" and "ready" in looks))
            and not (state == "fresh" and "stale" in world)
            and all(
                _statement_can_be_true(
                    world,
                    # The evidence each statement names is its own: a cell resting on
                    # what the first one names has said that it rests on no other.
                    ["own" if number and proof == "flagged" else proof for _, proof in cells],
                    statement,
                )
                for number, statement in [
                    *enumerate(statements),
                    # The second proof is one that no listed cell names.
                    *((1, one) for one in statements if one[0] == "gap_on_two_proofs"),
                ]
            )
        ):
            return True
    return False


def _render_statements(
    base: dict[str, Any],
    gap_base: dict[str, Any],
    cells: list[tuple[str, str]],
    unlisted: int,
    state: str,
    counts: dict[str, int],
    *statements: tuple[str, str, int],
) -> dict[str, Any]:
    surf = _without_newest(base)
    surf["readiness"] = "usable_with_gaps"
    surf["freshness"].update(
        {"state": state, "stale_cell_count": counts["stale"], "unknown_cell_count": counts["undated"]}
    )
    surf["state_breakdown"]["complete"] = len(cells) + unlisted
    template = surf["cells"][0]
    surf["cells"] = []
    for number, (look, proof) in enumerate(cells):
        readiness, freshness = _LOOKS[look]
        name = _H3_CELLS[number]
        cell = {**template, "cell_id": name, "h3_index": name, "reasons": []}
        cell.update({"readiness": readiness, "freshness_state": freshness})
        if proof != "silent":
            proofs = ["flagged-0" if proof == "flagged" else f"own-{number}"]
            cell.update({"coverage_ids": proofs, "search_execution_ids": proofs})
        surf["cells"].append(cell)
    reasons = []
    for number, (source, fact, count) in enumerate(statements):
        code, kind = _FACT_CODES[fact]
        reason = {**_reason(code), "affected_cell_count": count}
        if source == "oldest_age":
            surf["freshness"]["max_age_seconds"] = 7200
        elif source == "cell_reason":
            surf["cells"][-1]["reasons"].append(reason)
        elif source == "reason":
            reasons.append(reason)
        elif source == "reason_on_proof":
            reasons.append({**reason, "coverage_ids": [f"flagged-{number}"]})
        else:
            field = "search_execution_ids" if source == "gap_on_search" else "coverage_ids"
            scope: dict[str, Any] = (
                {} if source == "gap_on_surface" else {field: [f"flagged-{number}"]}
            )
            if source == "gap_on_two_proofs":
                scope[field].append(f"another-{number}")
            if source in ("reason_citing_gap", "aged_gap", "blocking_gap"):
                code, kind = "partial_partition_coverage", "partial"
            if source == "aged_gap":
                scope["age_seconds"] = 7200
            if source == "reason_citing_gap":
                reasons.append({**reason, "gap_ids": [f"gap-{number}"]})
            scope.update({"gap_id": f"gap-{number}", "blocking": source == "blocking_gap"})
            surf["blockers"].append(_invalidating_gap(gap_base, code, kind, **scope))
    if reasons:
        surf["readiness_reasons"] = reasons
    return surf


def _assert_small_surfaces_agree(
    base: dict[str, Any],
    gap_base: dict[str, Any],
    others: int,
    summaries: list[tuple[str, int]],
    *statement_lists: tuple[tuple[str, str, int], ...],
) -> None:
    from modules.external_data.infrastructure.data_platform_client import (
        DataPlatformValidationError,
    )
    from packages.oday_data_product_contracts_client.models.coverage_surface import (
        CoverageSurface,
    )

    client = MarketDataFacade(transport=InMemoryDataPlatformTransport()).client
    kinds = list(itertools.product(_LOOKS, ("own", "flagged", "silent")))
    layouts = [
        [("ready", proof), *rest]
        for proof in ("own", "flagged", "silent")
        for size in range(others + 1)
        for rest in itertools.combinations_with_replacement(kinds, size)
    ]
    verdicts = {True: 0, False: 0}
    for statements, cells, unlisted, (state, extra) in itertools.product(
        statement_lists, layouts, (0, 1), summaries
    ):
        looks = [look for look, _ in cells]
        counts = {"stale": looks.count("stale") + extra, "undated": looks.count("undated")}
        case = (cells, unlisted, state, counts, *statements)
        surf = _render_statements(base, gap_base, *case)
        expected = _statements_can_all_be_true(*case)
        try:
            client.validate_coverage_surface(CoverageSurface.from_dict(surf))
            accepted = True
        except DataPlatformValidationError:
            accepted = False
        assert accepted is expected, case
        # The first few of each verdict are also read back through the API.
        if verdicts[expected] < 2:
            assert _read_ready(surf).status_code == (200 if expected else 422), case
        verdicts[expected] += 1
    assert min(verdicts.values()) > 30, verdicts


@pytest.mark.parametrize("statement", [None, *_STATEMENTS], ids=str)
def test_round22_every_small_surface_agrees_with_a_separate_rule(
    sample_coverage_surface_payload: dict[str, Any],
    sample_data_gap_payload: dict[str, Any],
    statement: tuple[str, str, int] | None,
) -> None:
    """One to three cells, one more left out or not, under every source of statements."""
    _assert_small_surfaces_agree(
        sample_coverage_surface_payload,
        sample_data_gap_payload,
        2,
        list(itertools.product(("fresh", "stale", "unknown"), (0, 1))),
        () if statement is None else (statement,),
    )


@pytest.mark.parametrize("first", _STATEMENTS, ids=str)
def test_round22_two_statements_at_once_agree_with_a_separate_rule(
    sample_coverage_surface_payload: dict[str, Any],
    sample_data_gap_payload: dict[str, Any],
    first: tuple[str, str, int],
) -> None:
    """Statements that each have a cell to bear them may still not have one together."""
    _assert_small_surfaces_agree(
        sample_coverage_surface_payload,
        sample_data_gap_payload,
        1,
        [("stale", 0), ("stale", 1), ("unknown", 0)],
        *((first, second) for second in _STATEMENTS[_STATEMENTS.index(first) :]),
    )


# ---------------------------------------------------------------------------
# Round 23: a severity is part of what a reason says, one cell is one place at
# one time whatever is declared about it, and silence on one kind of evidence
# is not an answer about it
# ---------------------------------------------------------------------------


def _severity_surface(base: dict[str, Any], place: str, readiness: str, **reason: Any) -> Any:
    surf = _without_newest(base)
    surf["readiness"] = readiness
    reasons = [{**_reason(reason.pop("code"), reason.pop("severity")), **reason}]
    if place == "cell":
        surf["cells"][0]["reasons"] = reasons
    else:
        surf["readiness_reasons"] = reasons
    return surf


@pytest.mark.parametrize("severity", ["blocking", "degrading", "informational"])
@pytest.mark.parametrize("readiness", ["ready", "usable_with_gaps"])
@pytest.mark.parametrize("place", ["cell", "surface"])
@pytest.mark.parametrize(
    "code", ["point_in_time_withheld", "complete_coverage", "valid_zero_evidence"]
)
def test_round23_only_an_informational_reason_explains_a_ready_cell(
    sample_coverage_surface_payload: dict[str, Any],
    code: str,
    place: str,
    readiness: str,
    severity: str,
) -> None:
    def build() -> dict[str, Any]:
        return _severity_surface(
            sample_coverage_surface_payload, place, readiness, code=code, severity=severity
        )

    resp = _read_ready(build())
    if severity == "informational":
        assert resp.status_code == 200, resp.text
        assert [cell["observed_count"] for cell in resp.json()["cells"]] == [150]
        return
    violations = _coverage_violations(resp)
    if place == "cell":
        assert "cells.readiness:contradicts_declared_reason" in violations
    elif readiness == "ready":
        assert f"readiness:contradicts_{severity}_reason" in violations
    else:
        assert violations == ["cells.readiness:unattributed_declared_reason"]

    # As the pinned producer publishes it: on a blocked surface with a blocked cell.
    surf = build()
    surf["readiness"] = surf["cells"][0]["readiness"] = "blocked"
    _assert_coverage_schema_valid(surf)
    assert _get_coverage(documents=(surf,), surface_id="cov-surface-001").status_code == 200
    if place == "surface" and readiness == "usable_with_gaps":
        # Or the cell it is about is counted and left out of the list.
        surf = build()
        surf["state_breakdown"]["complete"] += 1
        assert _read_ready(surf).status_code == 200


_STALE_GAP = {"reason_code": "stale_beyond_sla", "gap_kind": "stale", "blocking": False}
_UNDATED_GAP = {"reason_code": "freshness_unknown", "gap_kind": "partial", "blocking": False}
_QUARANTINED_GAP = {"reason_code": "quarantined_partition", "gap_kind": "quarantined", "blocking": True}
_SOURCE_GAP = {"reason_code": "source_error", "gap_kind": "source_error", "blocking": True}


def _gaps_beside_fresh(
    base: dict[str, Any],
    gap_base: dict[str, Any],
    *gaps: dict[str, Any],
    unlisted: int = 0,
    alone: bool = False,
    cite: bool = False,
    cell: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """A ready cell naming nothing, perhaps beside a blocked one, under gaps on other searches."""
    label = "unknown" if gaps[0]["reason_code"] == "freshness_unknown" else "stale"
    surf = _blocked_beside_fresh(
        base, label=label, state=label, unlisted=unlisted, **{f"{label}_cell_count": 1}
    )
    surf["temporal_grain"] = "business_date"
    for listed in surf["cells"]:
        listed.pop("admin_code", None)
    if alone:
        surf["cells"].pop()
        surf["state_breakdown"]["empty"] = 0
    else:
        surf["cells"][1].update(cell or {})
    surf["blockers"] = []
    for number, scope in enumerate(gaps, 1):
        fields = {
            "gap_id": f"gap-{number}",
            "search_execution_ids": [f"search-{number + 2}"],
            **scope,
        }
        surf["blockers"].append(
            _invalidating_gap(gap_base, fields.pop("reason_code"), fields.pop("gap_kind"), **fields)
        )
    if cite:
        surf["readiness_reasons"] = [
            {**_reason(gap["reason_code"]), "gap_ids": [gap["gap_id"]]} for gap in surf["blockers"]
        ]
    return surf


def _read_gaps(*args: Any, **options: Any) -> int:
    resp = _read_ready(_gaps_beside_fresh(*args, **options))
    if resp.status_code == 422:
        assert "cells.readiness:unattributed_declared_gap" in _coverage_violations(resp)
    else:
        assert [cell["observed_count"] for cell in resp.json()["cells"]] == [150]
    return resp.status_code


@pytest.mark.parametrize("reverse", [False, True])
@pytest.mark.parametrize("cite", [False, True])
@pytest.mark.parametrize("first", [_STALE_GAP, _UNDATED_GAP], ids=["stale", "undated"])
@pytest.mark.parametrize("second", [_QUARANTINED_GAP, _SOURCE_GAP], ids=["quarantined", "source"])
@pytest.mark.parametrize(
    "here,there",
    [
        ({"entity_id": "store-1"}, {"entity_id": "store-2"}),
        ({"entity_type": "store"}, {"entity_type": "warehouse"}),
        ({"business_date": "2026-08-13"}, {"business_date": "2026-08-12"}),
        (_AUG_13_WINDOW, {"business_date": "2026-08-12"}),
        (
            {"query_geometry": {"geometry_type": "ADMIN_CODE", "admin_code": "63000010"}},
            {"query_geometry": {"geometry_type": "ADMIN_CODE", "admin_code": "65000010"}},
        ),
    ],
)
def test_round23_one_cell_does_not_bear_different_facts_about_two_places_or_days(
    sample_coverage_surface_payload: dict[str, Any],
    sample_data_gap_payload: dict[str, Any],
    here: dict[str, Any],
    there: dict[str, Any],
    first: dict[str, Any],
    second: dict[str, Any],
    cite: bool,
    reverse: bool,
) -> None:
    def read(other: dict[str, Any], **options: Any) -> int:
        gaps = [{**first, **here}, {**second, **other}]
        surf_args = (sample_coverage_surface_payload, sample_data_gap_payload)
        if reverse:
            # The label of the blocked cell follows the gap that says how fresh it is.
            surf = _gaps_beside_fresh(*surf_args, *gaps, cite=cite, **options)
            surf["blockers"].reverse()
            return _read_ready(surf).status_code
        return _read_gaps(*surf_args, *gaps, cite=cite, **options)

    assert read(there) == 422  # One blocked cell, or ...
    assert read(there, alone=True, unlisted=1) == 422  # ... one left out, is not both.
    assert read(there, unlisted=1) == read(there, alone=True, unlisted=2) == 200
    assert read(here) == read(here, alone=True, unlisted=1) == 200


def test_round23_silence_on_one_kind_of_evidence_is_not_an_answer(
    sample_coverage_surface_payload: dict[str, Any], sample_data_gap_payload: dict[str, Any]
) -> None:
    """The ready cell says which proof it rests on, not which search; the gap names both."""

    def read(
        ready: dict[str, Any], blocked: dict[str, Any], *, unlisted: int = 0, **gap: Any
    ) -> Any:
        surf = _gaps_beside_fresh(
            sample_coverage_surface_payload,
            sample_data_gap_payload,
            {**_STALE_GAP, "coverage_ids": ["proof-2"], "search_execution_ids": ["search-3"], **gap},
            cell={"coverage_ids": ["proof-2"], "search_execution_ids": ["search-2"], **blocked},
            unlisted=unlisted,
        )
        surf["cells"][0].update(ready)
        return _read_ready(surf)

    proof = {"coverage_ids": ["proof-1"]}
    for resp in (
        read({**proof, "search_execution_ids": []}, {}),
        read({}, {}),
        read({"search_execution_ids": ["search-1"]}, {}, coverage_ids=["proof-3"], search_execution_ids=["search-2"]),
    ):
        assert _coverage_violations(resp) == ["cells.readiness:unattributed_declared_gap"]
    assert "cells.readiness:contradicts_declared_gap" in _coverage_violations(
        read({**proof, "search_execution_ids": ["search-3"]}, {})
    )
    for resp in (
        read({**proof, "search_execution_ids": ["search-1"]}, {}),
        read(proof, {"search_execution_ids": ["search-3"]}),
        read(proof, {}, unlisted=1),
    ):
        assert resp.status_code == 200, resp.text
        assert [cell["observed_count"] for cell in resp.json()["cells"]] == [150]


def test_round23_what_a_gap_says_about_a_cell_is_known_of_that_cell(
    sample_coverage_surface_payload: dict[str, Any], sample_data_gap_payload: dict[str, Any]
) -> None:
    """The blocked cell leaves out its store, but a gap naming that cell tells it."""
    gap = {**_STALE_GAP, "entity_id": "store-1"}

    def read(other: str, *, unlisted: int = 0, **cell: Any) -> int:
        named = {**_QUARANTINED_GAP, "entity_id": other, "cell_id": _OTHER_H3}
        args = (sample_coverage_surface_payload, sample_data_gap_payload, gap, named)
        return _read_gaps(*args, unlisted=unlisted, cell=cell)

    assert read("store-2") == 422
    assert read("store-1") == read("store-2", unlisted=1) == 200
    # A cell that says which store it is needs nobody to tell it.
    assert read("store-2", entity_id="store-1") == 200


@pytest.mark.parametrize(
    "cell,gaps",
    [
        # One store on two days: the blocked cell says which store, but not which day.
        (
            {"entity_id": "store-2"},
            [
                {"entity_id": "store-2", "business_date": "2026-08-13"},
                {"entity_id": "store-2", "business_date": "2026-08-12"},
            ],
        ),
        # Two stores on one search: holding it settles only which search.
        (
            {"search_execution_ids": ["search-3"]},
            [
                {"entity_id": "store-1"},
                {"entity_id": "store-2", "search_execution_ids": ["search-3"]},
            ],
        ),
        # The proof is held by a cell of another day.
        (
            {"coverage_ids": ["proof-2"], "business_date": "2026-08-13"},
            [{"business_date": "2026-08-12", "coverage_ids": ["proof-2"]}],
        ),
        # A cell on another search is no witness for the proof it leaves out.
        ({"search_execution_ids": ["search-1"]}, [{"coverage_ids": ["proof-3"]}]),
    ],
    ids=["two_days", "shared_search", "proof_of_another_day", "other_search"],
)
def test_round23_matching_in_part_does_not_settle_the_rest(
    sample_coverage_surface_payload: dict[str, Any],
    sample_data_gap_payload: dict[str, Any],
    cell: dict[str, Any],
    gaps: list[dict[str, Any]],
) -> None:
    facts = [_STALE_GAP, _QUARANTINED_GAP]
    args = (
        sample_coverage_surface_payload,
        sample_data_gap_payload,
        *({**fact, **gap} for fact, gap in zip(facts, gaps, strict=False)),
    )
    assert _read_gaps(*args, cell=cell) == 422
    assert _read_gaps(*args, cell=cell, unlisted=1) == 200
    # A ready cell that says what it rests on, and is not it, stays usable.
    surf = _gaps_beside_fresh(*args, cell=cell)
    surf["cells"][0].update({"coverage_ids": ["proof-1"], "search_execution_ids": ["search-9"]})
    assert _read_ready(surf).status_code == 200


def test_round23_reason_on_a_cell_may_name_the_proof_of_another(
    sample_coverage_surface_payload: dict[str, Any],
) -> None:
    """The blocked cell rests on proof-2, so the proof-3 it complains of is elsewhere."""

    def read(*, ready: list[str], blocked: list[str], unlisted: int = 0) -> int:
        surf = _two_proof_surface(sample_coverage_surface_payload)
        surf["cells"][0]["coverage_ids"] = ready
        surf["cells"][1]["coverage_ids"] = blocked
        reason = {**_reason("quarantined_partition"), "coverage_ids": ["proof-3"]}
        surf["cells"][1]["reasons"] = [reason]
        surf["state_breakdown"]["complete"] += unlisted
        return _read_ready(surf).status_code

    assert read(ready=[], blocked=["proof-2"]) == 422
    assert read(ready=[], blocked=["proof-2"], unlisted=1) == 200
    assert read(ready=[], blocked=["proof-3"]) == read(ready=[], blocked=[]) == 200


@pytest.mark.parametrize("told_by", ["two_gaps", "gap_and_reason", "one_gap"])
def test_round23_evidence_said_to_be_both_expired_and_undated_has_no_cell(
    sample_coverage_surface_payload: dict[str, Any],
    sample_data_gap_payload: dict[str, Any],
    told_by: str,
) -> None:
    def read(second: str, *, ready: str | None = None) -> int:
        gaps = [{**_STALE_GAP, "search_execution_ids": ["search-3"]}]
        if told_by == "two_gaps":
            gaps.append({**_UNDATED_GAP, "search_execution_ids": [second]})
        elif told_by == "one_gap" and second == "search-3":
            gaps[0]["reason_code"] = "freshness_unknown"
        elif told_by == "gap_and_reason":
            gaps.append(
                {
                    **_QUARANTINED_GAP,
                    "reason_code": "partial_partition_coverage",
                    "gap_kind": "partial",
                    "blocking": False,
                    "search_execution_ids": [second],
                }
            )
        surf = _gaps_beside_fresh(
            sample_coverage_surface_payload, sample_data_gap_payload, *gaps, unlisted=1
        )
        # One blocked cell of each kind, so that each statement alone has a cell.
        surf["cells"][1]["freshness_state"] = "stale"
        surf["freshness"].update({"state": "stale", "stale_cell_count": 1, "unknown_cell_count": 1})
        if told_by == "gap_and_reason":
            surf["readiness_reasons"] = [{**_reason("freshness_unknown"), "gap_ids": ["gap-2"]}]
        if ready:
            surf["cells"][0]["search_execution_ids"] = [ready]
        return _read_ready(surf).status_code

    assert read("search-3") == 422
    assert read("search-4") == read("search-3", ready="search-9") == 200


def test_round23_cells_a_reason_counts_are_the_cells_its_gap_is_about(
    sample_coverage_surface_payload: dict[str, Any], sample_data_gap_payload: dict[str, Any]
) -> None:
    def read(reason: dict[str, Any], *gaps: dict[str, Any], **options: Any) -> int:
        surf = _gaps_beside_fresh(
            sample_coverage_surface_payload, sample_data_gap_payload, *gaps, **options
        )
        for cell in surf["cells"]:
            cell["business_date"] = "2026-08-13"
        surf["readiness_reasons"] = [{**_reason("partial_partition_coverage"), **reason}]
        return _read_ready(surf).status_code

    # The reason needs a cell of the 12th, so the one left out is not the stale one.
    partial = {"reason_code": "partial_partition_coverage", "gap_kind": "partial", "blocking": False}
    gaps = [
        {**_STALE_GAP, "business_date": "2026-08-13"},
        {**partial, "business_date": "2026-08-12"},
    ]
    cites = {"gap_ids": ["gap-2"]}
    assert read(cites, *gaps, alone=True, unlisted=1) == 422
    assert read(cites, *gaps, alone=True, unlisted=2) == 200

    # Two cells share the undated search; the stale cell is not one of them.
    def count(unlisted: int) -> int:
        surf = _blocked_beside_fresh(
            sample_coverage_surface_payload,
            label="stale",
            state="stale",
            unlisted=unlisted,
            stale_cell_count=1,
        )
        surf["blockers"] = [
            _invalidating_gap(
                sample_data_gap_payload,
                "freshness_unknown",
                "partial",
                gap_id="gap-1",
                blocking=False,
                search_execution_ids=["search-3"],
            )
        ]
        surf["readiness_reasons"] = [
            {**_reason("partial_partition_coverage"), "affected_cell_count": 2, "gap_ids": ["gap-1"]}
        ]
        return _read_ready(surf).status_code

    assert (count(1), count(2)) == (422, 200)


def test_round23_many_gaps_are_decided_in_bounded_time(
    sample_coverage_surface_payload: dict[str, Any], sample_data_gap_payload: dict[str, Any]
) -> None:
    """Hundreds of gaps about stores of their own take as many cells, and no search explodes."""
    gaps = [
        {**(_STALE_GAP if number % 2 else _QUARANTINED_GAP), "entity_id": f"store-{number}"}
        for number in range(300)
    ]
    args = (sample_coverage_surface_payload, sample_data_gap_payload, *gaps)
    started = time.monotonic()
    assert _read_gaps(*args, unlisted=299) == 200
    assert _read_gaps(*args, unlisted=298) == 422
    assert time.monotonic() - started < 60


# -- Gaps about stores and days against a separately written rule -----------
#
# A cell is (look, store, day), None where it does not say. Every way of filling
# in what is left out, and what the unlisted cells are, is a world. The surface is
# usable when in some world each gap is about a cell that shows what the gap says,
# except a gap no listed cell can be about: that one concerns other evidence.

def _passes_validation(surf: dict[str, Any]) -> bool:
    """What the facade's own client decides, without building an app for each case."""
    from modules.external_data.infrastructure.data_platform_client import (
        DataPlatformValidationError,
    )
    from packages.oday_data_product_contracts_client.models.coverage_surface import (
        CoverageSurface,
    )

    client = MarketDataFacade(transport=InMemoryDataPlatformTransport()).client
    try:
        client.validate_coverage_surface(CoverageSurface.from_dict(surf))
    except DataPlatformValidationError:
        return False
    return True


_STORES, _DAYS = ("store-1", "store-2"), ("2026-08-12", "2026-08-13")
_WORLD_CELLS = list(itertools.product(_LOOKS, _STORES, _DAYS))


def _gaps_can_all_be_true(
    cells: list[tuple[str, str | None, str | None]],
    unlisted: int,
    gaps: list[tuple[str, str | None, str | None]],
) -> bool:
    def fits(stated: tuple[Any, ...], actual: tuple[Any, ...]) -> bool:
        return all(one is None or one == other for one, other in zip(stated, actual, strict=True))

    def may_meet(gap: tuple[Any, ...], cell: tuple[Any, ...]) -> bool:
        return all(
            None in pair or pair[0] == pair[1] for pair in zip(gap[1:], cell[1:], strict=True)
        )

    bound = [gap for gap in gaps if any(may_meet(gap, cell) for cell in cells)]
    filled = [
        [actual for actual in _WORLD_CELLS if actual[0] == cell[0] and fits(cell[1:], actual[1:])]
        for cell in cells
    ]
    for listed in itertools.product(*filled):
        for hidden in itertools.combinations_with_replacement(_WORLD_CELLS, unlisted):
            world = (*listed, *hidden)
            if all(
                any(_shows(cell[0], gap[0]) and fits(gap[1:], cell[1:]) for cell in world)
                for gap in bound
            ):
                return True
    return False


@pytest.mark.parametrize("others", [0, 1, 2])
@pytest.mark.parametrize("size", [1, 2, 3])
def test_round23_gaps_about_stores_and_days_agree_with_a_separate_rule(
    sample_coverage_surface_payload: dict[str, Any],
    sample_data_gap_payload: dict[str, Any],
    size: int,
    others: int,
) -> None:
    """One to three cells, up to two more left out, under one to three gaps at once."""
    silent = [(look, None, None) for look in ("blocked", "stale", "undated")]
    telling = [("stale", "store-1", None), ("undated", None, "2026-08-12")]
    scopes = [("store-1", None), ("store-2", None), (None, "2026-08-12"), ("store-1", "2026-08-13")]
    gaps = [(fact, *scope) for fact in _FACT_CODES for scope in scopes]
    cases = [
        ([("ready", None, None), *rest], unlisted, list(declared))
        for rest in itertools.combinations_with_replacement(silent + telling, others)
        for unlisted in (0, 1, 2)
        for declared in itertools.combinations(gaps, size)
    ]
    if size == 3:
        cases = random.Random(23).sample(cases, 400)
    verdicts = {True: 0, False: 0}
    for cells, unlisted, declared in cases:
        surf = _without_newest(sample_coverage_surface_payload)
        surf.update({"readiness": "usable_with_gaps", "temporal_grain": "business_date"})
        template = surf["cells"][0]
        surf["cells"] = []
        for number, (look, store, day) in enumerate(cells):
            readiness, freshness = _LOOKS[look]
            cell = {**template, "cell_id": _H3_CELLS[number], "h3_index": _H3_CELLS[number]}
            cell.update({"readiness": readiness, "freshness_state": freshness})
            cell.update({"entity_id": store, "business_date": day})
            surf["cells"].append(cell)
        looks = [look for look, *_ in cells]
        # As the rulings allow, the summary need not count what the gaps alone tell of.
        surf["freshness"].update(
            {
                "state": "stale" if "stale" in looks else "unknown",
                "stale_cell_count": looks.count("stale"),
                "unknown_cell_count": looks.count("undated"),
            }
        )
        if surf["freshness"]["state"] == "unknown" and "undated" not in looks:
            surf["freshness"].update({"state": "stale", "stale_cell_count": 1})
        surf["state_breakdown"]["complete"] = len(cells) + unlisted
        for number, (fact, store, day) in enumerate(declared):
            code, kind = _FACT_CODES[fact]
            # Each names a search of its own, which no listed cell says it rests on.
            scope = {"entity_id": store, "business_date": day, "gap_id": f"gap-{number}"}
            scope.update({"blocking": False, "search_execution_ids": [f"search-{number}"]})
            surf["blockers"].append(_invalidating_gap(sample_data_gap_payload, code, kind, **scope))
        counted = [] if "stale" in looks or "undated" in looks else [("stale", None, None)]
        expected = _gaps_can_all_be_true(cells, unlisted, [*declared, *counted])
        assert _passes_validation(surf) is expected, (cells, unlisted, declared)
        if verdicts[expected] < 2:
            assert _read_ready(surf).status_code == (200 if expected else 422)
        verdicts[expected] += 1
    assert min(verdicts.values()) >= 10, verdicts


# -- Every code and severity against a separately written rule --------------


def _pinned_reason_codes() -> list[str]:
    from packages.oday_data_product_contracts_client import load_release

    release = load_release()
    schema = release.schema_for(release.pin.contract("emgi.coverage-surface.v1"))
    return schema["$defs"]["ReadinessReason"]["properties"]["code"]["enum"]


@pytest.mark.parametrize("severity", ["blocking", "degrading", "informational"])
@pytest.mark.parametrize("code", _pinned_reason_codes())
def test_round23_every_code_and_severity_agrees_with_a_separate_rule(
    sample_coverage_surface_payload: dict[str, Any],
    sample_data_gap_payload: dict[str, Any],
    code: str,
    severity: str,
) -> None:
    """Wherever the reason is, with one to three cells, one more left out or not."""
    fact = {"stale_beyond_sla": "stale", "freshness_unknown": "undated"}.get(code, "withdrawn")
    explains_ready = severity == "informational" and code in (
        "complete_coverage",
        "valid_zero_evidence",
        "point_in_time_withheld",
    )
    # An unsettled search leaves what was found standing unless it is said to block.
    asks_for_a_cell = not explains_ready and (code, severity) not in (
        ("search_incomplete", "degrading"),
        ("search_incomplete", "informational"),
    )
    seen: set[bool] = set()
    for rest, unlisted, place in itertools.product(
        [looks for size in (0, 1, 2) for looks in itertools.combinations(list(_LOOKS)[1:], size)],
        (0, 1),
        ("surface", "ready_cell", "other_cell"),
    ):
        if place == "other_cell" and not rest:
            continue
        cells = [("ready", "silent"), *((look, "silent") for look in rest)]
        state = "stale" if fact == "stale" or "stale" in rest else "fresh"
        counts = {
            "stale": max(rest.count("stale"), int(fact == "stale" and not explains_ready)),
            "undated": rest.count("undated"),
        }
        if state == "fresh" and "undated" in rest:
            state = "unknown"
        surf = _render_statements(
            sample_coverage_surface_payload, sample_data_gap_payload, cells, unlisted, state, counts
        )
        reasons = [_reason(code, severity)]
        if place == "surface":
            surf["readiness_reasons"] = reasons
            bears = [_shows(look, fact) for look in rest] + [True] * unlisted
            expected = not asks_for_a_cell or any(bears)
        else:
            surf["cells"][0 if place == "ready_cell" else 1]["reasons"] = reasons
            carrier = "ready" if place == "ready_cell" else rest[0]
            expected = explains_ready or _shows(carrier, fact)
        if counts["stale"] > rest.count("stale") and not unlisted:
            expected = False  # The summary counts one that is nowhere.
        assert _passes_validation(surf) is expected, (rest, unlisted, place)
        # The first of each verdict is also read back through the API.
        if expected not in seen:
            assert _read_ready(surf).status_code == (200 if expected else 422)
        seen.add(expected)
    assert seen == ({True} if explains_ready else {True, False})
